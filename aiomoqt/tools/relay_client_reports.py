"""aiomoqt-relay --collect-session-analytics: the Metric Reports each client
makes about its session (draft-marzot-moq-client-analytics, "Client reports
on the session"), handed on as received.

ClientReports takes one `.session/analytics` track at a time from each
client session of draft 18 or later and passes each object's payload to a
ReportSink. In publish mode the relay's reports ask the client for its
reports and the client PUBLISHes the track (published()); in subscribe
mode the relay SUBSCRIBEs. A PUBLISH that crosses a pending SUBSCRIBE is
taken and the SUBSCRIBE dropped. It keeps nothing per report and parses
only a report's `reportRequest`, which it hands to the session:
formatting, batching and sending are the sink's. set_forward(0) pauses
every collection with REQUEST_UPDATE, and 1 resumes.
"""
import asyncio
import json
import math
import re
import time
from typing import Any, Callable, Dict, Optional, Protocol, Tuple

from aiomoqt.session_analytics import ANALYTICS_NAME, REPORT_INTERVAL_S
from aiomoqt.types import MOQTRequestError
from aiomoqt.utils.logger import get_category_logger

logger = get_category_logger("relay")

PUBLISH, SUBSCRIBE = "publish", "subscribe"
MODES = (PUBLISH, SUBSCRIBE)

# Largest report object handed on; larger ones are dropped and counted.
MAX_REPORT_BYTES = 256 << 10

_REQUEST_KEY = b'"reportRequest"'
# From the end of the key to its value.
_TO_VALUE = re.compile(rb"[ \t\r\n]*:[ \t\r\n]*")
_decode = json.JSONDecoder().raw_decode


class ReportSink(Protocol):
    """Where clients' reports go. Called on the event loop: must not block."""

    def client_report(self, body: bytes, session_id: int,
                      session_uid: Optional[int]) -> None:
        """`body` as the client sent it, on the relay's session
        `session_id`, whose SESSION_UID is `session_uid`."""


class _Collection:
    """One session's collection, until it ends."""

    __slots__ = ("session_id", "session_uid", "request_id", "subscribed",
                 "published", "forward", "task", "stopped", "last",
                 "dropped", "bad_requests", "too_fast")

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
        # stop(): the relay's request is withdrawn.
        self.stopped = False
        # When the last report on the PUBLISH was taken, on the clock.
        self.last = -math.inf
        self.dropped = 0
        self.bad_requests = 0
        self.too_fast = 0


class ClientReports:
    """Collects clients' session reports into `sink`, in direction `mode`
    (PUBLISH or SUBSCRIBE). ask(session) starts the relay's reports to the
    session asking for the client's: in publish mode as it is attached,
    in subscribe mode once the client accepts the SUBSCRIBE, and as a
    client's PUBLISH is taken. Each report's `reportRequest` goes to the
    session's set_peer_report_request(); `bad_requests` counts those that
    are not a JSON map. `forward` is the Forward State every collection is
    asked for.

    Dropped and counted: `dropped`, objects over `max_bytes`; on a
    PUBLISH, `too_fast`, reports less than half the interval the relay
    asks for after the last, and `paused`, reports while `forward` is 0."""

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
        if self.mode == PUBLISH:
            self._ask(session)
        else:
            c.task = asyncio.ensure_future(self._subscribe(session, c))
        return True

    def detach(self, session: Any) -> None:
        """Stop collecting from `session` and forget it."""
        c = self.sessions.pop(session, None)
        if c is None:
            return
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
        session.report_request = {}

    def published(self, session: Any,
                  msg: Any) -> Optional[Tuple[Callable, int]]:
        """session_analytics.ReportCollector: take the client's PUBLISH,
        unless the relay's SUBSCRIBE holds the track, the session is not
        collected or stop() withdrew the request."""
        c = self.sessions.get(session)
        if c is None or c.stopped or c.subscribed:
            why = ("not collected" if c is None else "stopped"
                   if c.stopped else "the relay's SUBSCRIBE holds it")
            sid = "" if c is None else f"session {c.session_id}: "
            logger.debug(f"relay: {sid}session analytics PUBLISH refused: "
                         f"{why}")
            return None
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
        """The relay's SUBSCRIBE was refused or ended."""
        c.request_id = None
        c.subscribed = False
        if c.published is None:
            self._ended(session, c, why)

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
                    return
                now = clock()
                if now - c.last < _min_gap(session):
                    self._too_fast(c)
                    return
                c.last = now
            elif c.published is not None:
                # The client's PUBLISH holds the track.
                return
            if len(body) > cap:
                self._too_big(c, len(body))
                return
            if body.__class__ is not bytes:
                body = bytes(body)
            at = body.find(_REQUEST_KEY)
            if at >= 0:
                self._request(session, c, body, at + len(_REQUEST_KEY))
            put(body, sid, session_uid)
        return on_object

    def _request(self, session: Any, c: _Collection, body: bytes,
                 end: int) -> None:
        """Hand `session` the value of the key that ends at `end`."""
        to = _TO_VALUE.match(body, end)
        if to is None:
            # Not a key.
            return
        try:
            request, _ = _decode(body[to.end():].decode())
        except ValueError:
            request = None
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
                        f"report dropped, under half the interval asked for "
                        f"after the last")

    def _ended(self, session: Any, c: _Collection, why: str) -> None:
        if self.sessions.get(session) is c:
            del self.sessions[session]
        self._log_end(c, why)

    @staticmethod
    def _log_end(c: _Collection, why: str) -> None:
        logger.debug(f"relay: session {c.session_id}: session analytics "
                     f"ended: {why}")


def _min_gap(session: Any) -> float:
    """Seconds under which a report on a PUBLISH follows the last too
    soon: half the `reportInterval` the relay asks the session for."""
    asked = session.report_request
    ms = asked.get("reportInterval") if asked else None
    if ms.__class__ is not int or ms <= 0:
        ms = REPORT_INTERVAL_S * 1000
    return ms / 2000
