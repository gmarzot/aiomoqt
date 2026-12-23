"""aiomoqt-relay --collect-session-analytics: the Metric Reports each client
serves about its session (draft-marzot-moq-client-analytics, "Client reports
on the session"), handed on as received.

ClientReports SUBSCRIBEs to `.session/analytics` on each client session of
draft 18 or later and passes each object's payload to a ReportSink. It
keeps nothing per report and parses only a report's `reportRequest`, which
it hands to the session: formatting, batching and sending are the sink's.
set_forward(0) pauses every collection with REQUEST_UPDATE, and 1 resumes.
"""
import asyncio
import json
import re
from typing import Any, Callable, Dict, Optional, Protocol

from aiomoqt.session_analytics import ANALYTICS_NAME
from aiomoqt.types import MOQTRequestError
from aiomoqt.utils.logger import get_category_logger

logger = get_category_logger("relay")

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
    """One session's subscription, until it ends."""

    __slots__ = ("session_id", "request_id", "forward", "task", "dropped",
                 "bad_requests")

    def __init__(self, session_id: int):
        self.session_id = session_id
        self.request_id: Optional[int] = None
        # Forward State last asked, None until the SUBSCRIBE is accepted.
        self.forward: Optional[int] = None
        self.task: Optional[asyncio.Future] = None
        self.dropped = 0
        self.bad_requests = 0


class ClientReports:
    """Collects clients' session reports into `sink`. Objects over
    `max_bytes` are dropped; `dropped` counts them. Each report's
    `reportRequest` goes to the session's set_peer_report_request();
    `bad_requests` counts those that are not a JSON map. `on_subscribed`
    is called with each session whose SUBSCRIBE was accepted. `forward` is
    the Forward State every collection is asked for."""

    def __init__(self, sink: ReportSink, max_bytes: int = MAX_REPORT_BYTES,
                 on_subscribed: Optional[Callable[[Any], None]] = None):
        self.sink = sink
        self.max_bytes = max_bytes
        self.on_subscribed = on_subscribed
        self.dropped = 0
        self.bad_requests = 0
        self.forward = 1
        # Session -> its collection, from attach() until it ends.
        self.sessions: Dict[Any, _Collection] = {}

    def set_forward(self, forward: int) -> None:
        """Ask every collection for Forward State `forward`: 0 pauses the
        clients' reports, 1 resumes them. Later SUBSCRIBEs carry it."""
        if forward == self.forward:
            return
        self.forward = forward
        for session, c in list(self.sessions.items()):
            self._update(session, c)

    def _update(self, session: Any, c: _Collection) -> None:
        """REQUEST_UPDATE an accepted collection to `forward`."""
        if (c.forward is None or c.forward == self.forward
                or session._moqt_session_closed.done()):
            return
        try:
            session.request_update(c.request_id, forward=self.forward)
        except Exception as e:
            logger.debug(f"relay: session {c.session_id}: session analytics "
                         f"forward {self.forward} not sent: {e!r}")
            return
        c.forward = self.forward

    def attach(self, session: Any, session_id: int,
               session_uid: Optional[int]) -> bool:
        """SUBSCRIBE to `session`'s `.session/analytics`. False, and nothing
        asked, for a session the relay dialled, a moq-fabric one, one before
        draft 18 or one already attached."""
        if (session in self.sessions
                or getattr(session, "_is_client", True)
                or not session._profile.reserved_period_namespaces):
            return False
        c = _Collection(session_id)
        self.sessions[session] = c
        c.task = asyncio.ensure_future(self._subscribe(session, c,
                                                       session_uid))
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

    async def _subscribe(self, session: Any, c: _Collection,
                         session_uid: Optional[int]) -> None:
        ns, name = ANALYTICS_NAME

        def sent(request_id: int) -> None:
            c.request_id = request_id

        forward = self.forward
        try:
            # Lowest priority: reports yield to the client's media.
            await session.subscribe(
                ns, name, wait_response=True, priority=255,
                forward=None if forward else 0,
                on_object=self._on_object(session, c, session_uid),
                on_done=lambda msg: self._ended(
                    session, c, f"PUBLISH_DONE {msg.status_code}"),
                on_sent=sent)
        except MOQTRequestError as e:
            self._ended(session, c, str(e))
            return
        except Exception as e:
            self._ended(session, c, repr(e))
            return
        c.forward = forward
        # set_forward() while the SUBSCRIBE waited.
        self._update(session, c)
        if self.on_subscribed is not None:
            self.on_subscribed(session)

    def _on_object(self, session: Any, c: _Collection,
                   session_uid: Optional[int]) -> Callable:
        put, sid, cap = self.sink.client_report, c.session_id, self.max_bytes

        def on_object(msg: Any, *_: Any) -> None:
            body = msg.payload
            if not body:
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

    def _ended(self, session: Any, c: _Collection, why: str) -> None:
        if self.sessions.get(session) is c:
            del self.sessions[session]
        logger.debug(f"relay: session {c.session_id}: session analytics "
                     f"ended: {why}")
