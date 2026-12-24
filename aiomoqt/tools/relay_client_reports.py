"""aiomoqt-relay --collect-session-analytics: the Metric Reports each client
makes about its session (draft-marzot-moq-client-analytics, "Client reports
on the session"), handed on as received.

ClientReports takes one `.session/analytics` track at a time from each
client session of draft 18 or later and passes each object's payload to a
ReportSink. In publish mode the relay's reports ask the client for its
reports and the client PUBLISHes the track (published()); in subscribe
mode the relay SUBSCRIBEs; publish-then-subscribe asks, and SUBSCRIBEs if
no PUBLISH has come FALLBACK_INTERVALS report intervals later. A PUBLISH
that crosses a pending SUBSCRIBE, or follows the fallback one, is taken
and the SUBSCRIBE dropped. It keeps nothing per report and parses only a
report's `reportRequest`, which it hands to the session, and the reporter
id of the session's first report that has one: formatting, batching and
sending are the sink's. set_forward(0) pauses every collection with
REQUEST_UPDATE, and 1 resumes.
"""
import asyncio
import json
import math
import re
import time
from typing import Any, Callable, Dict, Optional, Protocol, Tuple

from aiomoqt.session_analytics import (
    ANALYTICS_NAME, NO_REQUEST, REPORT_INTERVAL_S, report_request,
)
from aiomoqt.types import MOQTRequestError
from aiomoqt.utils.logger import get_category_logger

logger = get_category_logger("relay")

PUBLISH, SUBSCRIBE = "publish", "subscribe"
PUBLISH_THEN_SUBSCRIBE = "publish-then-subscribe"
MODES = (PUBLISH, SUBSCRIBE, PUBLISH_THEN_SUBSCRIBE)
# publish-then-subscribe: report intervals after the request without a
# PUBLISH before the relay SUBSCRIBEs.
FALLBACK_INTERVALS = 2

# Largest report object handed on; larger ones are dropped and counted.
MAX_REPORT_BYTES = 256 << 10
# Reports on a PUBLISH taken back to back, one more each half interval
# asked; a client's final sets often follow its last report closely.
REPORT_BURST = 4
_NO_DROPS = (None, None, None)
# Longest reporter id taken.
MAX_REPORTER_ID = 256
_REPORTER_KEY = b'"reporter"'
_TO_VALUE = re.compile(rb"[ \t\r\n]*:[ \t\r\n]*")
_decode = json.JSONDecoder().raw_decode


def reporter_id(body: bytes) -> Optional[str]:
    """The `id` of a report's `reporter`, read without parsing the rest;
    None without one, or past MAX_REPORTER_ID characters."""
    at = body.find(_REPORTER_KEY)
    if at < 0:
        return None
    to = _TO_VALUE.match(body, at + len(_REPORTER_KEY))
    if to is None:
        return None
    try:
        value = _decode(body[to.end():].decode("utf-8", "replace"))[0]
    except ValueError:
        return None
    rid = value.get("id") if isinstance(value, dict) else None
    if isinstance(rid, str) and 0 < len(rid) <= MAX_REPORTER_ID:
        return rid
    return None


class ReportSink(Protocol):
    """Where clients' reports go. Called on the event loop: must not block."""

    def client_report(self, body: bytes, session_id: int,
                      session_uid: Optional[int]) -> None:
        """`body` as the client sent it, on the relay's session
        `session_id`, whose SESSION_UID is `session_uid`."""


class _Collection:
    """One session's collection, until it ends."""

    __slots__ = ("session_id", "session_uid", "request_id", "subscribed",
                 "published", "forward", "task", "timer", "stopped", "last",
                 "tokens", "dropped", "bad_requests", "too_fast", "paused",
                 "reporter_id")

    def __init__(self, session_id: int, session_uid: Optional[int] = None):
        self.session_id = session_id
        self.session_uid = session_uid
        # The relay's SUBSCRIBE while it stands; `subscribed` once accepted.
        self.request_id: Optional[int] = None
        self.subscribed = False
        # The client's PUBLISH taken, while it stands.
        self.published: Optional[int] = None
        # Forward State last asked of the track taken, None before one is.
        self.forward: Optional[int] = None
        self.task: Optional[asyncio.Future] = None
        # publish-then-subscribe: the SUBSCRIBE due if no PUBLISH comes.
        self.timer: Optional[asyncio.TimerHandle] = None
        # stop(): the relay's request is withdrawn.
        self.stopped = False
        # Reports on the PUBLISH that may come now, as of `last`.
        self.last = -math.inf
        self.tokens = 0.0
        self.dropped = 0
        self.bad_requests = 0
        self.too_fast = 0
        self.paused = 0
        # The client's reporter id, from its first report that has one.
        self.reporter_id: Optional[str] = None


class ClientReports:
    """Collects clients' session reports into `sink`, in direction `mode`
    (one of MODES). ask(session) starts the relay's reports to the session
    asking for the client's: as it is attached, in subscribe mode once the
    client accepts the SUBSCRIBE instead, and as a client's PUBLISH is
    taken. Each report's `reportRequest` goes to the session's
    set_peer_report_request(); `bad_requests` counts those that are not a
    JSON map. `forward` is the Forward State every collection is asked
    for.

    Dropped and counted: `dropped`, objects over `max_bytes`; on a
    PUBLISH, `too_fast`, reports past REPORT_BURST back to back and one
    each half the interval the relay asks for, and `paused`, reports while
    `forward` is 0; each also per session, in `drops(session)`."""

    def __init__(self, sink: ReportSink, max_bytes: int = MAX_REPORT_BYTES,
                 mode: str = PUBLISH,
                 ask: Optional[Callable[[Any], None]] = None,
                 clock: Callable[[], float] = time.monotonic):
        if mode not in MODES:
            raise ValueError(f"mode {mode!r}")
        self.sink = sink
        self.max_bytes = max_bytes
        self.mode = mode
        self.ask = ask
        self.clock = clock
        self.dropped = 0
        self.bad_requests = 0
        self.too_fast = 0
        self.paused = 0
        self.forward = 1
        # Session -> its collection, from attach() until it ends.
        self.sessions: Dict[Any, _Collection] = {}

    def set_forward(self, forward: int) -> None:
        """Ask every collection for Forward State `forward`: 0 pauses the
        clients' reports, 1 resumes them. Later SUBSCRIBEs and PUBLISH_OKs
        carry it."""
        if forward == self.forward:
            return
        self.forward = forward
        for session, c in list(self.sessions.items()):
            self._update(session, c)

    def drops(self, session: Any) -> Tuple[Optional[int], Optional[int],
                                           Optional[int]]:
        """`session`'s reports dropped as too fast, too big and paused; all
        None while it has no collection."""
        c = self.sessions.get(session)
        if c is None:
            return _NO_DROPS
        return c.too_fast, c.dropped, c.paused

    def reporter_id(self, session: Any) -> Optional[str]:
        """The reporter id of the client's reports on `session`; None
        before one is read, or without a collection."""
        c = self.sessions.get(session)
        return None if c is None else c.reporter_id

    def _update(self, session: Any, c: _Collection) -> None:
        """REQUEST_UPDATE the track taken to `forward`."""
        rid = (c.published if c.published is not None
               else c.request_id if c.subscribed else None)
        if (rid is None or c.forward is None or c.forward == self.forward
                or session._moqt_session_closed.done()):
            return
        try:
            session.request_update(rid, forward=self.forward)
        except Exception as e:
            logger.debug(f"relay: session {c.session_id}: session analytics "
                         f"forward {self.forward} not sent: {e!r}")
            return
        c.forward = self.forward

    def attach(self, session: Any, session_id: int,
               session_uid: Optional[int]) -> bool:
        """Collect from `session`: ask it to PUBLISH, or SUBSCRIBE. False,
        and nothing asked, for a session the relay dialled, a moq-fabric
        one, one before draft 18 or one already attached."""
        if (session in self.sessions
                or getattr(session, "_is_client", True)
                or not session._profile.reserved_period_namespaces):
            return False
        c = _Collection(session_id, session_uid)
        self.sessions[session] = c
        if self.mode == SUBSCRIBE:
            c.task = asyncio.ensure_future(self._subscribe(session, c))
            return True
        self._ask(session)
        if self.mode == PUBLISH_THEN_SUBSCRIBE:
            c.timer = asyncio.get_running_loop().call_later(
                FALLBACK_INTERVALS * _interval(session), self._fallback,
                session, c)
        return True

    def _fallback(self, session: Any, c: _Collection) -> None:
        """No PUBLISH came in time: SUBSCRIBE."""
        c.timer = None
        if (self.sessions.get(session) is not c or c.published is not None
                or c.stopped or c.task is not None
                or session._moqt_session_closed.done()):
            return
        logger.debug(f"relay: session {c.session_id}: no session analytics "
                     f"PUBLISH, subscribing")
        c.task = asyncio.ensure_future(self._subscribe(session, c))

    def detach(self, session: Any) -> None:
        """Stop collecting from `session` and forget it."""
        c = self.sessions.pop(session, None)
        if c is None:
            return
        if c.timer is not None:
            c.timer.cancel()
        if c.task is not None and not c.task.done():
            c.task.cancel()
        if (c.request_id is not None
                and not session._moqt_session_closed.done()):
            session.unsubscribe(c.request_id)

    def stop(self, session: Any) -> None:
        """Stop collecting from `session` by PUBLISH: the relay's next
        report carries `reportRequest: {}`, which asks the client to end
        it; the reports it sends meanwhile are still taken, a later
        PUBLISH is refused. A collection by SUBSCRIBE goes on."""
        c = self.sessions.get(session)
        if (c is None or c.stopped
                or (self.mode == SUBSCRIBE and c.published is None)):
            return
        c.stopped = True
        if c.timer is not None:
            c.timer.cancel()
            c.timer = None
        session.report_request = {}

    def published(self, session: Any,
                  msg: Any) -> Optional[Tuple[Callable, int]]:
        """session_analytics.ReportCollector: take the client's PUBLISH,
        unless the relay's SUBSCRIBE holds the track in subscribe mode, the
        session is not collected or stop() withdrew the request."""
        c = self.sessions.get(session)
        if (c is None or c.stopped
                or (c.subscribed and self.mode == SUBSCRIBE)):
            why = ("not collected" if c is None else "stopped"
                   if c.stopped else "the relay's SUBSCRIBE holds it")
            sid = "" if c is None else f"session {c.session_id}: "
            logger.debug(f"relay: {sid}session analytics PUBLISH refused: "
                         f"{why}")
            return None
        if c.timer is not None:
            c.timer.cancel()
            c.timer = None
        if c.subscribed:
            # The fallback SUBSCRIBE gives way.
            if not session._moqt_session_closed.done():
                session.unsubscribe(c.request_id)
            c.request_id = None
            c.subscribed = False
        c.published = msg.request_id
        c.forward = self.forward
        c.last = -math.inf
        self._ask(session)
        return (self._on_object(session, c, c.session_uid, published=True),
                self.forward)

    def unpublished(self, session: Any, request_id: int, why: str) -> None:
        """session_analytics.ReportCollector: the client's PUBLISH ended.
        In publish mode a later one is taken; in subscribe mode the
        collection ends unless the relay's SUBSCRIBE still stands."""
        c = self.sessions.get(session)
        if c is None or c.published != request_id:
            return
        c.published = None
        c.forward = None
        if self.mode == SUBSCRIBE and c.request_id is None:
            self._ended(session, c, why)
        else:
            self._log_end(c, why)

    def _ask(self, session: Any) -> None:
        if self.ask is not None:
            self.ask(session)

    async def _subscribe(self, session: Any, c: _Collection) -> None:
        ns, name = ANALYTICS_NAME

        def sent(request_id: int) -> None:
            c.request_id = request_id

        forward = self.forward
        try:
            # Lowest priority: reports yield to the client's media.
            await session.subscribe(
                ns, name, wait_response=True, priority=255,
                forward=None if forward else 0,
                on_object=self._on_object(session, c, c.session_uid),
                on_done=lambda msg: self._unsubscribed(
                    session, c, f"PUBLISH_DONE {msg.status_code}"),
                on_sent=sent)
        except MOQTRequestError as e:
            self._unsubscribed(session, c, str(e))
            return
        except Exception as e:
            self._unsubscribed(session, c, repr(e))
            return
        if c.published is not None:
            # The client's PUBLISH crossed it and holds the track.
            if (c.request_id is not None
                    and not session._moqt_session_closed.done()):
                session.unsubscribe(c.request_id)
            c.request_id = None
            return
        c.subscribed = True
        c.forward = forward
        # set_forward() while the SUBSCRIBE waited.
        self._update(session, c)
        self._ask(session)

    def _unsubscribed(self, session: Any, c: _Collection, why: str) -> None:
        """The relay's SUBSCRIBE was refused or ended. Only in subscribe
        mode does that end the collection: elsewhere a PUBLISH may come."""
        c.request_id = None
        c.subscribed = False
        if c.published is not None:
            return
        if self.mode == SUBSCRIBE:
            self._ended(session, c, why)
        else:
            self._log_end(c, why)

    def _on_object(self, session: Any, c: _Collection,
                   session_uid: Optional[int],
                   published: bool = False) -> Callable:
        put, sid, cap = self.sink.client_report, c.session_id, self.max_bytes
        clock = self.clock

        def on_object(msg: Any, *_: Any) -> None:
            body = msg.payload
            if not body:
                return
            if published:
                if not self.forward:
                    self.paused += 1
                    c.paused += 1
                    return
            elif c.published is not None:
                # The client's PUBLISH holds the track.
                return
            if len(body) > cap:
                self._too_big(c, len(body))
                return
            if body.__class__ is not bytes:
                body = bytes(body)
            if c.reporter_id is None:
                c.reporter_id = reporter_id(body)
            # Applied even from a report dropped below: a withdrawal is sent
            # once.
            request = report_request(body)
            if request is not NO_REQUEST:
                self._request(session, c, request)
            if published:
                now = clock()
                tokens = min(REPORT_BURST, c.tokens
                             + (now - c.last) / _min_gap(session))
                c.last = now
                if tokens < 1:
                    c.tokens = tokens
                    self._too_fast(c)
                    return
                c.tokens = tokens - 1
            put(body, sid, session_uid)
        return on_object

    def _request(self, session: Any, c: _Collection, request: Any) -> None:
        """Hand `session` a report's request."""
        if session.set_peer_report_request(request):
            return
        self.bad_requests += 1
        c.bad_requests += 1
        if c.bad_requests == 1:
            logger.debug(f"relay: session {c.session_id}: session analytics "
                         f"reportRequest ignored: not a JSON map")

    def _too_big(self, c: _Collection, size: int) -> None:
        self.dropped += 1
        c.dropped += 1
        if c.dropped == 1:
            logger.info(f"relay: session {c.session_id}: session analytics "
                        f"object of {size} bytes dropped, over "
                        f"{self.max_bytes}")

    def _too_fast(self, c: _Collection) -> None:
        self.too_fast += 1
        c.too_fast += 1
        if c.too_fast == 1:
            logger.info(f"relay: session {c.session_id}: session analytics "
                        f"report dropped, more than one each half the "
                        f"interval asked for")

    def _ended(self, session: Any, c: _Collection, why: str) -> None:
        if self.sessions.get(session) is c:
            del self.sessions[session]
        self._log_end(c, why)

    @staticmethod
    def _log_end(c: _Collection, why: str) -> None:
        logger.debug(f"relay: session {c.session_id}: session analytics "
                     f"ended: {why}")


def _interval(session: Any) -> float:
    """Seconds between reports the relay asks the session for."""
    asked = session.report_request
    ms = asked.get("reportInterval") if asked else None
    if ms.__class__ is not int or ms <= 0:
        return REPORT_INTERVAL_S
    return ms / 1000


def _min_gap(session: Any) -> float:
    """Seconds in which one more report on a PUBLISH may come."""
    return _interval(session) / 2
