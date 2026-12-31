"""Session-level analytics track (experimental).

The server end of a session serves its peer Metric Reports
(draft-marzot-moq-client-analytics) about that session alone, on a track
in the reserved `.session` namespace, as MOQTPeer.session_analytics, a
SessionAnalytics, sets out. The reporter is a relay. A report holds the
`session` set with the session UID; a full one also the `transport` set
(media.analytics.SessionSets), the `requests` sets of the session's
`request_stats` and the sets SessionAnalytics.sets adds. The
peer's report request (`session.peer_report_request`) picks among those
and can lengthen the interval. Set ids carry the session's number N. The
name is provisional.

It runs as the metrics track does (session_metrics), with these
differences: on streams a subscription's reports are the objects of one
group, on one stream, until that stream cannot go on; a group's ID is its
first report's `generatedAt`. Streams sit below every media stream
whatever the subscriber priority, reports keep their distance across a
pause or a new subscription, and with `datagrams` a report that fits a
datagram goes as one, a group of its own.

A server with a ReportCollector (MOQTPeer.session_analytics_collector)
takes each peer's PUBLISH of its own `.session/analytics`. A client that
serves the track and follows the server's reports PUBLISHes it, as an
AnalyticsOffer, when they ask for its reports without a connectionURI,
and takes the server's reporter id and session UID from them. Before
this end closes the session, session.end_analytics() sends a final
report, its sets ended.
"""
import asyncio
import contextlib
import functools
import json
import logging
import random
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Protocol, Tuple

from .delivery import StreamMapping
from .media.analytics import (REPORT_VERSION, AnalyticsReporter, SessionSets,
                              end_moved, final_sets, follow_move,
                              new_reporter_id, redirect_move,
                              report_interval_ms, request_sets, session_role,
                              session_set)
from .session_metrics import SESSION_NAMESPACE, FullTrackName, MetricsTrack
from .types import STREAM_BAND_PADDING, MOQTRequestError, RequestErrorCode

logger = logging.getLogger(__name__)

# Provisional Full Track Name.
ANALYTICS_NAME: FullTrackName = (SESSION_NAMESPACE, b"analytics")

REPORT_INTERVAL_S = 2.0
# Past this many metric sets a report's interval grows in proportion.
SETS_PER_INTERVAL = 100
# The most an OBJECT_DATAGRAM header without properties takes: type,
# alias, group and object varints and the priority.
_DATAGRAM_HEADER = 26

_encode = json.JSONEncoder(separators=(",", ":"), check_circular=False).encode

_REQUEST_KEY = b'"reportRequest"'
# From the end of the key to its value.
_TO_VALUE = re.compile(rb"[ \t\r\n]*:[ \t\r\n]*")
_decode = json.JSONDecoder().raw_decode
# report_request(): the report asks nothing.
NO_REQUEST = object()


def report_request(body: bytes) -> Any:
    """The value of a report's `reportRequest`, read without parsing the
    rest: NO_REQUEST when it has none, None when it does not parse."""
    at = body.find(_REQUEST_KEY)
    if at < 0:
        return NO_REQUEST
    to = _TO_VALUE.match(body, at + len(_REQUEST_KEY))
    if to is None:
        # Not a key.
        return NO_REQUEST
    try:
        return _decode(body[to.end():].decode())[0]
    except ValueError:
        return None


_REPORTER_KEY = b'"reporter"'
_REPORTER_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
_SESSION_UID = re.compile(
    rb'"sessionUid"[ \t\r\n]*:[ \t\r\n]*"([0-9a-f]{16})"')


def report_reporter_id(body: bytes) -> Optional[str]:
    """The `id` of a report's `reporter`, read without parsing the rest;
    None without a valid one."""
    at = body.find(_REPORTER_KEY)
    to = None if at < 0 else _TO_VALUE.match(body, at + len(_REPORTER_KEY))
    if to is None:
        return None
    try:
        value = _decode(body[to.end():].decode("utf-8", "replace"))[0]
    except ValueError:
        return None
    rid = value.get("id") if value.__class__ is dict else None
    if rid.__class__ is str and _REPORTER_ID.fullmatch(rid):
        return rid
    return None


def report_session_uid(body: bytes) -> Optional[int]:
    """The first `sessionUid` in a report, read without parsing it."""
    m = _SESSION_UID.search(body)
    return None if m is None else int(m.group(1), 16)


# Sets a report builds itself; any other asked for comes from `sets`.
_OWN_SETS = frozenset(("session", "transport", "requests"))
# All a relay's reports to a session may hold: sets of that session
# alone (draft-marzot-moq-relay-analytics, The Relay's View of a Session).
RELAY_VIEW_SETS = frozenset(("session", "transport", "requests",
                             "outbound-track", "inbound-track",
                             "subscription"))


class SessionNumbers:
    """One reporter's session numbers N, from 1 in the order asked. Each
    session keeps its own (`analytics_number`), so that all its tracks and
    reports share it."""

    def __init__(self) -> None:
        self.count = 0

    def __call__(self, session: Any) -> int:
        n = getattr(session, "analytics_number", None)
        if n is None:
            self.count += 1
            n = session.analytics_number = self.count
        return n


@dataclass
class SessionAnalytics:
    """What a server's `.session/analytics` track carries, and how. A
    client's sessions are one reporter only when they share one, or its
    `reporter_id` and `session_number`."""
    # sets(session, n, now_ms): the sets a full report adds for session n.
    sets: Optional[Callable[[Any, int, int], List[Dict[str, Any]]]] = None
    # The transport and requests sets and `sets` too; else the session set
    # alone.
    full: bool = False
    interval: float = REPORT_INTERVAL_S
    # A report that fits a datagram goes as one, the rest on streams.
    datagrams: bool = False
    # None makes one, for all the sessions this serves.
    reporter_id: Optional[str] = None
    # The reporter is a relay: its reports say so (`reporter.relay`).
    relay: bool = False
    # session_number(session): the session's N; None, or a None result,
    # numbers the session with `numbers`.
    session_number: Optional[Callable[[Any], Optional[int]]] = None
    numbers: SessionNumbers = field(default_factory=SessionNumbers,
                                    repr=False, compare=False)
    # Set by a server under load, read at each report: intervals times
    # `scale` and at least `floor` seconds; `minimal` sends the session set
    # alone, whatever the peer asks for.
    scale: float = 1.0
    floor: float = 0.0
    minimal: bool = False
    # session_members(session): members the server adds to the session
    # set; one that is None is left out.
    session_members: Optional[Callable[[Any], Dict[str, Any]]] = None
    # The reporter's displayName; None for none.
    display_name: Optional[str] = None
    # Client: collector(uri, auth_info) -> (session, the stack that gives
    # it back) at a collection point a server's report request names; it
    # raises where the client's configuration forbids it. None: such a
    # request is not followed.
    collector: Optional[Callable[[str, Any], Any]] = None

    def __post_init__(self) -> None:
        # Its reports' PUBLISH carries it in whole ms.
        report_interval_ms(self.interval)


class ReportCollector(Protocol):
    """Takes a peer's PUBLISH of its `.session/analytics`, at most one at a
    time per session. Called on the event loop."""

    def published(self, session: Any,
                  msg: Any) -> Optional[Tuple[Callable, int]]:
        """(object handler, Forward State) to accept `session`'s PUBLISH
        `msg`; None refuses it."""

    def unpublished(self, session: Any, request_id: int, why: str) -> None:
        """The accepted PUBLISH ended: PUBLISH_DONE or a reset."""


class AnalyticsTrack(MetricsTrack):
    """The session's analytics track, served only to its own peer."""

    full_name = ANALYTICS_NAME
    paced = True
    # finish()'s (error code, reason): no report follows the final one.
    _final: Optional[Tuple[Any, Any]] = None

    def __init__(self, session):
        serve = session._session.session_analytics
        super().__init__(session, serve.interval)
        self.stream_priority = STREAM_BAND_PADDING - 1
        if serve.reporter_id is None:
            serve.reporter_id = new_reporter_id()
        self.reporter: Dict[str, Any] = {"id": serve.reporter_id}
        if serve.relay:
            self.reporter["relay"] = True
        if serve.display_name:
            self.reporter["displayName"] = serve.display_name
        number = serve.session_number
        self.n = ((number(session) if number is not None else None)
                  or serve.numbers(session))
        self._serve = serve
        self._served = session
        self._id = f"session:{self.n}"
        # The session and transport sets from one path read, made on
        # first use.
        self.sessions: Optional[SessionSets] = None
        self._transport = self._requests = False
        self._more: Optional[Callable] = None
        # The set types the peer's request names; None: all we give.
        self._wanted: Optional[frozenset] = None
        # The peer's request last applied.
        self._request: Optional[Dict[str, Any]] = None
        self._apply(None)
        # Datagram payload limit, 0 for streams only.
        self._datagram_max = (session.datagram_max_payload()
                              if serve.datagrams else 0)
        if self._datagram_max:
            self.mapping = StreamMapping.DATAGRAM
        self._group = -1
        self._sets = 0
        # Group of the reports on streams, None to start a new one, and
        # the Object ID of the last report in it.
        self._stream_group: Optional[int] = None
        self._object = 0

    def _apply(self, request: Optional[Dict[str, Any]]) -> None:
        """Follow the peer's report request: the `session` set, and of the
        others only the types it names, else SessionAnalytics.full's; the
        longer of its interval and ours."""
        serve = self._serve
        self._request = request
        asked = interval = None
        if request is not None:
            asked = request.get("metricSets")
            interval = request.get("reportInterval")
        if (asked.__class__ is list and asked
                and all(name.__class__ is str for name in asked)):
            wanted = frozenset(asked)
            transport = "transport" in wanted
            requests = "requests" in wanted
            more = not wanted <= _OWN_SETS
        else:
            wanted = None
            transport = requests = more = serve.full
        if transport and self.sessions is None:
            self.sessions = SessionSets(self._served, self.n)
        self._transport = transport
        self._requests = requests
        self._more = serve.sets if more else None
        self._wanted = wanted
        self.interval = serve.interval
        if interval.__class__ is int and interval > 0:
            self.interval = max(serve.interval, interval / 1000)

    def _hold_priority(self, sub, release: bool = False) -> None:
        """Its fixed band takes no part in ranking the session's
        subscriber priorities."""

    def _set_forward(self, sub, forward) -> None:
        if forward is not None and bool(forward) != sub.forward:
            # A pause resets the stream: reports resume in a new group.
            self._stream_group = None
        super()._set_forward(sub, forward)
        # A pause unschedules the next report at once, a resume schedules it.
        self._schedule()

    def _add_delivery(self, sub) -> None:
        super()._add_delivery(sub)
        # A new delivery joins at the next group.
        self._stream_group = None

    def _takes_object(self, out) -> bool:
        # One unsent report at a time: on a full link the next would only
        # queue behind it. None after the final one.
        return self._final is None and all(
            lane.idle and not lane.writer.tx_queued() for lane in out.lanes)

    async def finish(self, error_code: Any = 0, reason: Any = None) -> bool:
        """Before this end closes the session: a final report while the
        peer takes them, its sets ended and the session set with the
        close's `error_code` and `reason`, then PUBLISH_DONE. True when
        the report was written."""
        if self._final is not None:
            return False
        self._final = (error_code, reason)
        out = self._report_out
        sent = False
        if out is not None and self.producing:
            try:
                await self._before_report()
                await self._write_report(out, self.payload())
                self.sent += 1
                sent = True
            except Exception as e:
                logger.debug(f"ANALYTICS: final report not sent: {e}")
        self.end()
        return sent

    def _next_group(self) -> int:
        return self._group

    async def _write_report(self, out, payload: bytes) -> None:
        """On streams, the next object of the current group, or object 0
        of a new one when that group cannot go on; as a datagram, a group
        of its own."""
        if self.mapping is StreamMapping.DATAGRAM:
            self._stream_group = None
            await super()._write_report(out, payload)
            return
        group = self._stream_group
        if group is None or self._stream_lost(out, group):
            self._stream_group, self._object = self._group, 0
            await out.write(self._group, 0, payload, group_start=True)
        else:
            self._object += 1
            await out.write(group, self._object, payload)

    @staticmethod
    def _stream_lost(out, group: int) -> bool:
        """True when a lane taking objects would drop the next of `group`:
        its stream was stopped or reset, or the lane skips the group."""
        for lane in out.lanes:
            if not lane.gate:
                continue
            floor = lane.floor
            if floor is not None and floor > group:
                return True
            stopped = getattr(lane.writer, "stopped", None)
            if stopped is not None and stopped(group):
                return True
        return False

    def _next_interval(self) -> float:
        serve = self._serve
        interval = max(self.interval * serve.scale, serve.floor)
        wait = interval * max(1.0, self._sets / SETS_PER_INTERVAL)
        if self.sent == 1:
            # Sessions that subscribed together spread over the interval.
            wait += random.uniform(0, interval)
        return wait

    async def _before_report(self) -> None:
        session = self._served
        if session.peer_report_request is not self._request:
            self._apply(session.peer_report_request)
        if self._transport and not self._serve.minimal:
            await self.sessions.refresh()

    def payload(self) -> bytes:
        data = _encode(self.report(int(time.time() * 1000))).encode()
        if self._datagram_max:
            self._deliver(len(data))
        return data

    def _deliver(self, size: int) -> None:
        """Deliver the next report as a datagram if `size` bytes fit one,
        else on a stream. A peer given a new delivery joins at a new
        group."""
        if size + _DATAGRAM_HEADER <= self._datagram_max:
            mapping = StreamMapping.DATAGRAM
        else:
            mapping = StreamMapping.PER_GROUP
        if mapping is self.mapping:
            return
        self.mapping = mapping
        for sub in self._subs:
            if sub.delivery is not None:
                # Its lane is idle: the open group ends whole, not reset.
                sub.delivery.end_group()
                self._add_delivery(sub)

    def report(self, now_ms: int) -> Dict[str, Any]:
        session = self._served
        if session.peer_report_request is not self._request:
            self._apply(session.peer_report_request)
        sets = self._measure(session, now_ms)
        self._sets = len(sets)
        self._group = max(now_ms, self._group + 1)
        if self._final is not None:
            final_sets(sets, *self._final)
        # One sequence for the session's reports, whichever track carries
        # them; a report built and not sent leaves a gap.
        seq = self.sent = max(self.sent, getattr(session, "_analytics_next",
                                                 0))
        session._analytics_next = seq + 1
        report = {"version": REPORT_VERSION, "reporter": self.reporter,
                  "generatedAt": now_ms, "sequence": seq}
        # Every report is complete, so each carries the request.
        if session.report_request is not None:
            report["reportRequest"] = session.report_request
        report["sets"] = sets
        return report

    def _measure(self, session: Any, now_ms: int) -> List[Dict[str, Any]]:
        """The report's metric sets, as the peer's request last applied
        picks them."""
        minimal = self._serve.minimal
        if self._transport and not minimal:
            # One path read for both sets.
            own, transport = self.sessions(now_ms)
            sets: List[Dict[str, Any]] = [own, transport,
                                          *self.sessions.ended()]
        else:
            own = session_set(session, now_ms, id_=self._id,
                              transport_id=None, role=session_role(session),
                              session_uid=session.session_uid,
                              lifetime=True)
            sets = [own]
        extra = self._serve.session_members
        if extra is not None:
            own.update((k, v) for k, v in extra(session).items()
                       if v is not None)
        if self._requests and not minimal:
            sets += request_sets(session, self.n, now_ms)
        if self._more is not None and not minimal:
            more = self._more(session, self.n, now_ms)
            wanted = self._wanted
            if wanted is not None:
                more = [s for s in more if s["type"] in wanted]
            sets += more
        if self._serve.relay:
            # The client's own reporter id, echoed.
            own.pop("peerReporterId", None)
            sets = [s for s in sets if s["type"] in RELAY_VIEW_SETS]
        return sets


class AnalyticsOffer(AnalyticsTrack):
    """A client's own `.session/analytics`, PUBLISHed to the server that
    asked for its reports. Not routed by name: the server's SUBSCRIBEs go
    to the served AnalyticsTrack. Once the server withdraws its request,
    it goes on only to carry the client's own (`report_request`), in
    reports without metric sets. A GOAWAY on its request stream PUBLISHes
    it again, or ends it when the GOAWAY names a URI."""

    def _measure(self, session: Any, now_ms: int) -> List[Dict[str, Any]]:
        # Made only once asked: no request now is a withdrawn one. While
        # the reports go to a collection point it carries only our request.
        if (self._request is None
                or getattr(session, "_analytics_remote", None) is not None):
            return []
        return super()._measure(session, now_ms)

    async def _before_report(self) -> None:
        if self._served.peer_report_request is not None:
            await super()._before_report()

    def attach(self, session: Any = None) -> None:
        """Replies and updates reach it by request; SUBSCRIBEs do not."""

    def _on_goaway(self, session: Any, msg: Any, request_id: int) -> None:
        session._analytics_offer_moved(self, msg.new_session_uri or "")

    def end(self) -> None:
        """PUBLISH_DONE; one no longer the session's offer then closes
        once that is sent, freed without a GC pass while the session stays
        up. The session's close closes the one in its slot."""
        super().end()
        if self._served._analytics_offer is self:
            return
        tasks = self._served._tasks
        task = asyncio.ensure_future(self._close_ended())
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    async def _close_ended(self) -> None:
        await self.wait_done()
        self.close()

    async def offer(self) -> None:
        """PUBLISH; the session hears of a refusal."""
        session = self._served
        try:
            await self.publish()
            await self.answered(session, timeout=OFFER_ANSWER_S)
        except MOQTRequestError as e:
            if e.error_code == RequestErrorCode.TIMEOUT and e.response is None:
                logger.debug(f"ANALYTICS: session analytics PUBLISH unanswered: {e}")
                return
            redirect = getattr(e.response, "redirect", None)
            if (redirect is not None
                    and session._analytics_offer_redirected(self, redirect)):
                return
            session._analytics_offer_refused(self, e)
        except Exception as e:
            session._analytics_offer_refused(self, e)


# How long an AnalyticsOffer waits for the server's answer.
OFFER_ANSWER_S = 30.0


def collector_target(request: Dict[str, Any]
                     ) -> Optional[Tuple[str, str, str]]:
    """(connectionURI, namespace, trackName) of a report request that
    names a collection point, the namespace's fields '/'-joined, a '/'
    in one escaped; None when one is missing or malformed."""
    uri = request.get("connectionURI") or request.get("connectionUri")
    ns, name = request.get("namespace"), request.get("trackName")
    if not (uri.__class__ is str and uri and name.__class__ is str and name
            and ns.__class__ is list and ns
            and all(f.__class__ is str and f for f in ns)):
        return None
    return uri, "/".join(f.replace("/", "\\/") for f in ns), name


def redirect_target(redirect) -> Optional[Tuple[str, str, str]]:
    """The target a REDIRECT to a client's `.session/analytics` names, as
    collector_target() gives one; None for the same name, which only this
    session can take."""
    move = redirect_move(redirect)
    if move is None or move.namespace is None or move.track is None:
        return None
    if move.namespace.split("/", 1)[0] == SESSION_NAMESPACE[0].decode():
        return None
    return move.uri, move.namespace, move.track


class ClientSets:
    """A client's metric sets about its session, as its own
    `.session/analytics` carries them with every set it has."""

    def __init__(self, session: Any):
        serve = session._session.session_analytics
        number = serve.session_number
        self.n = (number(session) if number is not None else None) or 1
        self.session = session
        self.sessions = SessionSets(session, self.n, lifetime=True)
        self.more = serve.sets

    async def refresh(self) -> None:
        await self.sessions.refresh()

    def __call__(self, now_ms: int) -> List[Dict[str, Any]]:
        session = self.session
        sets = self.sessions(now_ms)
        sets += request_sets(session, self.n, now_ms)
        if self.more is not None:
            sets += self.more(session, self.n, now_ms)
        return sets


def _no_sets(now_ms: int) -> List[Dict[str, Any]]:
    return []


# CollectorReports' ending and release tasks, held until done.
_ending: set = set()


class CollectorReports:
    """A client's reports about its session at a collection point
    (draft-marzot-moq-client-analytics, "Report Requests"): an
    AnalyticsReporter on `target` (URI, namespace, track name), at the
    session SessionAnalytics.collector gives or, with no URI, on this
    session, `sequence` going on; it follows that collection point's
    REDIRECT and GOAWAY. `request` is the report request it answers;
    `redirected`: it came from a REDIRECT to the client's PUBLISH."""

    def __init__(self, session: Any, target: Tuple[str, str, str],
                 request: Dict[str, Any], sequence: int = 0,
                 redirected: bool = False):
        self.session = session
        self.target = target
        self.request = request
        self.sequence = sequence
        self.redirected = redirected
        self.reporter: Optional[AnalyticsReporter] = None
        self._stack: Optional[contextlib.AsyncExitStack] = None
        self._task: Optional[asyncio.Task] = None
        self._watch: Optional[asyncio.Task] = None

    def start(self) -> None:
        self._task = asyncio.ensure_future(self._start())
        self._watch = asyncio.ensure_future(self._end_with_session())

    async def _end_with_session(self) -> None:
        """End with this client's session, however it closes."""
        session = self.session
        await session.async_closed()
        self._watch = None
        if session._analytics_remote is self:
            session._end_remote_reports(None)

    def _interval_ms(self) -> int:
        serve = self.session._session.session_analytics
        own = round(serve.interval * 1000)
        asked = self.request.get("reportInterval")
        return (max(own, asked) if asked.__class__ is int and asked > 0
                else own)

    def _metric_sets(self) -> Optional[Tuple[str, ...]]:
        asked = self.request.get("metricSets")
        if (asked.__class__ is list and asked
                and all(t.__class__ is str for t in asked)):
            return tuple(dict.fromkeys(["session", *asked]))
        return None

    async def _connect(self, uri: str):
        session = self.session
        hook = session._session.session_analytics.collector
        if hook is None or not session._verified_server():
            raise PermissionError("the server is not verified")
        return await hook(uri, self.request.get("authInfo"))

    async def _start(self) -> None:
        session = self.session
        serve = session._session.session_analytics
        uri, namespace, track = self.target
        on = session
        if uri:
            try:
                on, self._stack = await self._connect(uri)
            except Exception as e:
                logger.info(f"ANALYTICS: session analytics not reported at "
                            f"{uri}: {str(e) or type(e).__name__}")
                return
        if serve.reporter_id is None:
            serve.reporter_id = new_reporter_id()
        r = self.reporter = AnalyticsReporter(
            on, namespace, "client", ClientSets(session), track=track,
            interval_ms=self._interval_ms(), metric_sets=self._metric_sets(),
            reporter_id=serve.reporter_id, sequence=self.sequence)
        r.on_moved = self._moved
        try:
            await r.start()
        except Exception as e:
            logger.info(f"ANALYTICS: session analytics not reported at "
                        f"{uri or 'this session'}: "
                        f"{str(e) or type(e).__name__}")
            r.close()

    def answer(self, request: Dict[str, Any]) -> None:
        """Take a changed request for the same track: its sets and
        interval."""
        self.request = request
        r = self.reporter
        if r is not None:
            r.metric_sets = self._metric_sets()
            r.interval_ms = max(r.interval_ms, self._interval_ms())
            r.interval = r.interval_ms / 1000

    def _moved(self, r: AnalyticsReporter) -> None:
        self._task = asyncio.ensure_future(self._follow(r))

    async def _follow(self, r: AnalyticsReporter) -> None:
        got = await follow_move(r, self._connect)
        old = self._stack
        if got is None:
            self.reporter, self._stack = None, None
        else:
            new, stack = got
            new.on_moved = self._moved
            self.reporter = new
            if stack is None:
                return
            self._stack = stack
        if old is not None:
            await old.aclose()

    def _take(self) -> Tuple[Optional[AnalyticsReporter],
                             Optional[contextlib.AsyncExitStack]]:
        """Stop its tasks and let go of the session; (reporter, stack)."""
        for task in (self._task, self._watch):
            if task is not None and not task.done():
                task.cancel()
        self._task = self._watch = None
        r, self.reporter = self.reporter, None
        stack, self._stack = self._stack, None
        self.session = None
        return r, stack

    def end(self) -> int:
        """Stop: PUBLISH_DONE at the collection point, then give its
        session back. Returns the next report's sequence."""
        r, stack = self._take()
        sequence = self.sequence if r is None else r.sequence
        _spawn(self._finish(r, stack))
        return sequence

    async def finish(self, error_code: Any, reason: Any,
                     delivery: "FinalDelivery") -> None:
        """Before this end closes its session: the final report at the
        collection point, every set ended and the session set with the
        close's `error_code` and `reason`, then PUBLISH_DONE. `delivery`
        waits for it on that session, then gives the session back."""
        r, stack = self._take()
        try:
            if r is not None and r.refused is None:
                try:
                    await r.finish(error_code, reason)
                    delivery.add(r.session)
                except Exception as e:
                    logger.debug(f"ANALYTICS: final report at the "
                                 f"collection point not sent: {e}")
        finally:
            delivery.then(functools.partial(self._release, r, stack))

    @classmethod
    async def _finish(cls, r: Optional[AnalyticsReporter],
                      stack: Optional[contextlib.AsyncExitStack]) -> None:
        if r is not None:
            with contextlib.suppress(Exception):
                await end_moved(r)
        await cls._release(r, stack)

    @staticmethod
    async def _release(r: Optional[AnalyticsReporter],
                       stack: Optional[contextlib.AsyncExitStack]) -> None:
        if r is not None:
            # Free it without a GC pass: ended while producing, it keeps
            # its priority hold and delivery links; it may stay in its
            # session's tables, so it lets go of ours.
            for sub in r.subscriptions:
                r._hold_priority(sub, release=True)
            r._unlink()
            r.collect = _no_sets
            r.session._detach_track(r)
        if stack is not None:
            await stack.aclose()


def _spawn(coro) -> asyncio.Future:
    """Run `coro` held in _ending until done."""
    done = asyncio.ensure_future(coro)
    _ending.add(done)
    done.add_done_callback(_ending.discard)
    return done


class FinalDelivery:
    """What one exit's final reports wait on: each session they were
    written on, waited on once and all at once, then the releases queued
    behind that wait. As an async context it waits as the block ends. A
    wait cut short leaves the releases to run on their own."""

    def __init__(self):
        self._sessions: Dict[int, Any] = {}
        self._after: List[Callable[[], Any]] = []

    def add(self, session: Any) -> None:
        """Wait for what was written on `session`."""
        self._sessions.setdefault(id(session), session)

    def then(self, release: Callable[[], Any]) -> None:
        """Await `release()` once the sessions have delivered."""
        self._after.append(release)

    async def wait(self) -> None:
        """Wait on every session added, all at once, then on the
        releases."""
        sessions, self._sessions = list(self._sessions.values()), {}
        delivered = False
        try:
            await asyncio.gather(*(s.wait_delivered() for s in sessions),
                                 return_exceptions=True)
            delivered = True
        finally:
            releases = self._run_releases()
            if delivered and releases:
                await asyncio.shield(asyncio.gather(
                    *releases, return_exceptions=True))

    def _run_releases(self) -> List[asyncio.Future]:
        after, self._after = self._after, []
        return [_spawn(release()) for release in after]

    async def __aenter__(self) -> "FinalDelivery":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if exc_type is None:
            await self.wait()
        else:
            self._sessions = {}
            self._run_releases()
