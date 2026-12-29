"""aiomoqt-relay's session and request events, and its Metric Reports, for
--otlp.

Each event is an OpenTelemetry log record named by its event: SETUP, GOAWAY
and SESSION_END; a request with its result and latency once answered
(SUBSCRIBE, PUBLISH, FETCH, ...), and how it ended (UNSUBSCRIBE,
PUBLISH_DONE, ...). Every few seconds a Metric Report
(draft-marzot-moq-relay-analytics) of the relay, its tracks, links and
sessions follows, one record per part; clients' own reports are one record
each (client_report()). docs/otlp.md has them all.

A session's `_observer` feeds them from its control messages. Nothing runs
per object: the counters are those the relay keeps anyway.
"""
import asyncio
import bisect
import contextlib
import copy
import functools
import hashlib
import itertools
import json
import logging
import re
import secrets
import socket
import time
import unicodedata
import weakref
from contextvars import ContextVar
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from aiomoqt.context import canonical_request_error
from aiomoqt.delivery import default_group_order
from aiomoqt.media.analytics import (EXT_PREFIX, REPORT_VERSION,
                                     SessionSets, label, metric_set,
                                     request_sets)
from aiomoqt.messages import (
    ClientSetup, Fetch, FetchOk, GoAway, Publish, PublishNamespace,
    PublishNamespaceCancel, PublishNamespaceDone, PublishOk, RequestError,
    RequestOk, RequestUpdate, ServerSetup, Subscribe, SubscribeDone,
    SubscribeNamespace, SubscribeOk, SubscribeTracks, TrackStatus)
from aiomoqt.messages.d18 import Setup as D18Setup
from aiomoqt.messages.d20 import Setup as D20Setup
from aiomoqt.request_stats import RESPONSE_TIME_BOUNDS
from aiomoqt.session_metrics import refresh_path_stats
from aiomoqt.types import (FetchType, GroupOrder, ParamType,
                           RequestErrorCode, SessionCloseCode,
                           SetupParamType, SubscribeDoneCode)
from aiomoqt.utils.logger import get_category_logger
from aiomoqt.utils.otlp import (LogExporter, LogHandler, Record, Settings, cut,
                                resource_attributes, scrubber, severity,
                                truncate_address)

logger = get_category_logger("relay")

# Version of the events' names and attributes.
SCHEMA = "aiomoqt.v3"
SERVICE_NAME = "aiomoqt-relay"
REPORT_INTERVAL_S = 5.0
# Longest a report holds the event loop at a time.
SWEEP_SLICE_S = 0.0005
# Metric Reports: the scope and event name of their records, and the most
# JSON a part holds unless one session's sets take more.
REPORT_SCOPE = "moq.analytics"
REPORT_EVENT = "moq.metric_report"
MAX_REPORT_BYTES = 256 << 10
# Per analytics level (RelayEvents.level): the report interval's multiple.
# From SESSIONS_OFF_LEVEL reports hold no session or subscription sets.
LEVEL_INTERVALS = (1, 2, 4, 4)
SESSIONS_OFF_LEVEL = 3
LEVEL_MEMBER = EXT_PREFIX + "analyticsLevel"
# Longest text from a peer, how much is read for it, and longest name.
MAX_TEXT = 256
READ_TEXT = 512
MAX_NAME = 1024

_OK, _ERROR, _ABORTED, _REJECTED = "ok", "error", "aborted", "rejected"
_INFO = severity(logging.INFO)
_SEVERITY = {_OK: _INFO, _REJECTED: severity(logging.WARNING),
             _ERROR: severity(logging.ERROR),
             _ABORTED: severity(logging.ERROR)}

_OPENERS = {
    Subscribe: "SUBSCRIBE", Publish: "PUBLISH", Fetch: "FETCH",
    TrackStatus: "TRACK_STATUS", PublishNamespace: "PUBLISH_NAMESPACE",
    SubscribeNamespace: "SUBSCRIBE_NAMESPACE",
    SubscribeTracks: "SUBSCRIBE_TRACKS"}
# Requests the subscriber makes; the publisher makes the others.
_SUBSCRIBER_ASKS = frozenset(("SUBSCRIBE", "FETCH", "TRACK_STATUS",
                              "SUBSCRIBE_NAMESPACE", "SUBSCRIBE_TRACKS"))
# Request -> (event, reason) when the subscriber's side ends it, and when
# the publisher's does.
_ENDS = {
    "SUBSCRIBE": (("UNSUBSCRIBE", "unsubscribed"), ("PUBLISH_DONE", "reset")),
    "PUBLISH": (("UNSUBSCRIBE", "unsubscribed"), ("PUBLISH_DONE", "reset")),
    "FETCH": (("FETCH", "cancelled"), ("FETCH", "reset")),
    "PUBLISH_NAMESPACE": (("PUBLISH_NAMESPACE_CANCEL", "cancelled"),
                          ("PUBLISH_NAMESPACE_DONE", "done")),
    "SUBSCRIBE_NAMESPACE": (("UNSUBSCRIBE_NAMESPACE", "unsubscribed"),
                            ("SUBSCRIBE_NAMESPACE_DONE", "reset")),
    "SUBSCRIBE_TRACKS": (("UNSUBSCRIBE_TRACKS", "unsubscribed"),
                         ("SUBSCRIBE_TRACKS_DONE", "reset"))}
# Requests that make a subscription.
_SUBSCRIPTIONS = frozenset(("SUBSCRIBE", "PUBLISH"))
# PUBLISH_DONE codes in events, as drafts from 18 number them.
_DONE_CODES = {SubscribeDoneCode.EXPIRED: 6,
               SubscribeDoneCode.TOO_FAR_BEHIND: 5}
# End reasons of a subscription in state `error`; a session's close also
# when it has an error.
_ERROR_ENDS = frozenset(
    ("request_error", "?", *(c.name.lower() for c in SubscribeDoneCode
                             if c not in (SubscribeDoneCode.TRACK_ENDED,
                                          SubscribeDoneCode.SUBSCRIPTION_ENDED,
                                          SubscribeDoneCode.GOING_AWAY))))
_CLOSED = frozenset(("session_closed", "shutdown"))
_ORDERS = {1: "ascending", 2: "descending"}
_FETCH_TYPES = {FetchType.STANDALONE: "standalone",
                FetchType.RELATIVE_JOINING: "relative",
                FetchType.ABSOLUTE_JOINING: "absolute"}
_GROUP_ORDERS = {1: "oldest", 2: "newest"}
_MESSAGE_COUNTS = ("namespace_msgs", "namespace_done_msgs")
# Close code of a WebTransport client that just leaves.
_H3_NO_ERROR = 0x100

_SAFE = frozenset(b"abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
                  b"0123456789_")


def safe_name(field: bytes) -> str:
    """A namespace field or track name: bytes other than letters, digits
    and `_` as .hh."""
    return "".join(chr(b) if b in _SAFE else f".{b:02x}"
                   for b in field[:MAX_NAME])[:MAX_NAME]


def safe_namespace(ns: Tuple[bytes, ...]) -> str:
    """Its fields' safe_name()s joined by `-`."""
    out = ""
    for i, field in enumerate(ns):
        if len(out) >= MAX_NAME:
            break
        out += f"-{safe_name(field)}" if i else safe_name(field)
    return out[:MAX_NAME]


def _hash(text: str, size: int) -> str:
    return hashlib.blake2b(text.encode(), digest_size=size).hexdigest()


def _ms(since: float) -> int:
    return int((time.monotonic() - since) * 1000)


def _code_name(kind: Any, code: Any) -> Optional[str]:
    try:
        return kind(code).name.lower()
    except ValueError:
        return None


def _location(group: Any, obj: Any) -> Optional[str]:
    return None if group is None or obj is None else f"{group}:{obj}"


def _largest(msg: Any) -> Optional[str]:
    return (_location(msg.largest_group_id, msg.largest_object_id)
            if msg.content_exists else None)


def _address(addr: Any) -> str:
    host, port = addr[0], addr[1]
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


_NOT_ID = re.compile(r"[^A-Za-z0-9._-]")


def reporter_id(name: str, boot_id: str) -> str:
    """`name`.`boot_id` as a reporter id: other characters of `name` as
    `_`, and `name` cut to fit 64 characters."""
    return f"{_NOT_ID.sub('_', name)[:63 - len(boot_id)]}.{boot_id}"


# Longest reporter displayName, in UTF-8 bytes.
MAX_DISPLAY_NAME = 128


def display_name(name: str) -> Optional[str]:
    """`name` as a reporter's displayName: NFC, without control or format
    characters, cut to MAX_DISPLAY_NAME bytes; None when nothing is
    left."""
    text = "".join(c for c in unicodedata.normalize("NFC", name)
                   if unicodedata.category(c) not in ("Cc", "Cf", "Cs"))
    cut = text.encode()[:MAX_DISPLAY_NAME].decode(errors="ignore")
    return unicodedata.normalize("NFC", cut) or None


def track_names(key: Tuple[Tuple[bytes, ...], Any]) -> Tuple[List[str], str]:
    """A track's namespace fields and name as text, bytes that are not
    UTF-8 as \\xhh."""
    ns, name = key
    return ([f.decode("utf-8", "backslashreplace") for f in ns],
            name if isinstance(name, str)
            else bytes(name).decode("utf-8", "backslashreplace"))


def _fragments(sets: List[Dict[str, Any]]) -> List[str]:
    return [json.dumps(s, separators=(",", ":"), allow_nan=False)
            for s in sets]


class _Scope:
    """The request a handler serves, or that a task works for. Tasks inherit
    it and may outlive both, so it holds no session."""

    __slots__ = ("ended", "session", "req", "trace_id", "span_id",
                 "attributes")

    def __init__(self, session: int, r: "_Request"):
        # When the handler returned; None while it runs, and for a task
        # that works for the request.
        self.ended: Optional[float] = None
        self.session, self.req = session, r.req
        self.trace_id, self.span_id = r.trace_id, r.span_id
        self.attributes = {
            "session": session, "req": r.req,
            **{k: r.attributes[k] for k in ("namespace", "track")
               if k in r.attributes}}

    def pinned(self) -> "_Scope":
        """The same request, for a task that works for it."""
        pin = copy.copy(self)
        pin.ended = None
        return pin


_scope: ContextVar[Optional[_Scope]] = ContextVar("aiomoqt_relay_request",
                                                  default=None)


def _current() -> Optional[_Scope]:
    s = _scope.get()
    return None if s is None or s.ended is not None else s


def current_request() -> Optional[tuple]:
    """Attributes, trace and span ID of the request being handled."""
    s = _current()
    return None if s is None else (s.attributes, s.trace_id, s.span_id)


class _Request:
    """A request until it ends."""

    __slots__ = ("event", "rx", "req", "key", "attributes", "params",
                 "trace_id", "span_id", "started", "latency_ms",
                 "established", "messages", "sub", "paused", "paused_at",
                 "paused_s", "prio", "order", "first_at")

    def __init__(self, event: str, rx: bool, req: int):
        self.event = event
        # Sent by the peer, not the relay.
        self.rx = rx
        self.req = req
        # (namespace, track name) of a subscription.
        self.key: Any = None
        # On all its records.
        self.attributes: Dict[str, Any] = {"dir": "rx" if rx else "tx",
                                           "req": req}
        self.params: Dict[str, Any] = {}
        self.trace_id = self.span_id = ""
        self.started = time.monotonic()
        self.latency_ms: Optional[int] = None
        # When it was answered; None while it waits.
        self.established: Optional[float] = None
        self.messages: Dict[str, int] = {}
        # The relay's record of the subscription, once found.
        self.sub: Any = None
        # A subscription's Forward State is 0; since when, once answered;
        # seconds paused before that.
        self.paused = False
        self.paused_at: Optional[float] = None
        self.paused_s = 0.0
        # SUBSCRIBER_PRIORITY and group order (1 ascending, 2 descending)
        # in effect.
        self.prio: Optional[int] = None
        self.order: Optional[int] = None
        # When the relay sent its first object.
        self.first_at: Optional[float] = None

    @property
    def sending(self) -> bool:
        """The relay sends its objects."""
        return self.rx == (self.event in _SUBSCRIBER_ASKS)


def _publisher_order(msg: Any) -> int:
    """The DEFAULT_PUBLISHER_GROUP_ORDER a PUBLISH or SUBSCRIBE_OK carries:
    in group_order once decoded, in the Track Properties of one the relay
    builds."""
    if msg.group_order == GroupOrder.DESCENDING:
        return int(GroupOrder.DESCENDING)
    return default_group_order(msg.track_extensions)


def _guarded(fn: Callable) -> Callable:
    """An event that fails costs only itself."""
    @functools.wraps(fn)
    def run(self, *args: Any, **kw: Any) -> Any:
        try:
            return fn(self, *args, **kw)
        except Exception:
            self.events.failed()
    return run


class _Observer:
    """One session's events."""

    def __init__(self, events: "RelayEvents", session: Any, session_id: int,
                 attributes: Dict[str, Any]):
        self.events = events
        self.id = session_id
        # On every record of the session; replaced, never changed, as the
        # exporter's thread reads it.
        self.attributes = attributes
        self.session = weakref.ref(session)
        self.opened = time.monotonic()
        self.ready = False
        # The peer's MOQT_IMPLEMENTATION.
        self.impl: Optional[str] = None
        self.requests: Dict[int, _Request] = {}
        self.count = 0
        # Transport figures as last read: a closed connection has none.
        self.path: Dict[str, int] = {}
        # For reports: when setup completed (ms since the epoch) and how
        # long it took; GOAWAYs received, and whether one passed either
        # way; the session's sets and its last transport set with
        # counters; whether it closed with an error.
        self.started_ms: Optional[int] = None
        self.setup_s: Optional[float] = None
        self.goaways = 0
        self.draining = False
        self.sets: Optional[SessionSets] = None
        self.transport: Optional[Dict[str, Any]] = None
        # Transport sets of paths gone, ended, for the next report.
        self.paths_gone: List[Dict[str, Any]] = []
        self.close_error = False
        # The client's reporter id, once read from its reports.
        self.peer_id: Optional[str] = None

    # -- from the session

    @_guarded
    def received(self, session: Any, msg: Any) -> None:
        if isinstance(msg, (ClientSetup, ServerSetup, D18Setup, D20Setup)):
            self._setup(session, msg)
        else:
            self._message(session, msg, rx=True)

    @_guarded
    def sent(self, session: Any, msg: Any) -> None:
        self._message(session, msg, rx=False)

    @_guarded
    def cancelled(self, session: Any, request_id: int) -> None:
        """The peer cancelled a request, its own or ours."""
        r = self.requests.get(request_id)
        if r is not None:
            self._end(session, r, *self._ended_by(r, peer=True))

    @_guarded
    def withdrew(self, session: Any, request_id: int) -> None:
        """The relay cancelled one."""
        r = self.requests.get(request_id)
        if r is not None:
            self._end(session, r, *self._ended_by(r, peer=False))

    @_guarded
    def closed(self, session: Any, code: Any, reason: Any, ours: bool,
               kind: Optional[str], cause: Optional[str]) -> None:
        """The session's first close: `ours` sends it, `kind` is None for a
        MoQT close, `cause` names one the transport made itself."""
        session._observer = None
        self.events.sessions.pop(self.id, None)
        shutdown = self.events.stopping
        code = int(code or 0)
        if code == _H3_NO_ERROR and session._is_wt and kind != "transport":
            code = 0
        self.close_error = bool(code or cause)
        for r in list(self.requests.values()):
            event, _ = self._ended_by(r, peer=not shutdown)
            self._end(session, r, event,
                      "shutdown" if shutdown else "session_closed")
        self.read_path(session)
        if cause:
            error = cause.replace(" ", "_")
        else:
            error = kind or _code_name(SessionCloseCode, code) if code else None
        why = {"error_code": code, "error_class": error,
               "reason": self._text(reason)}
        if not self.ready:
            self._identify(session)
            self._write("SETUP", "session", {
                "status": _REJECTED if ours else _ABORTED,
                "latency_ms": _ms(self.opened), **why})
        self._write("SESSION_END", "session", {
            "status": _ERROR if code else _OK, **why,
            "dir": None if cause else "tx" if ours else "rx",
            "duration_ms": _ms(self.opened), "requests": self.count,
            **self.path})
        if self.ready and self.events.session_sets:
            # A MoQT close's code; a WebTransport one that ends cleanly is 0.
            moqt = not cause and (kind is None
                                  or (kind == "connection" and not code))
            self._report_end(session, code if moqt else None, reason)
        on_close = self.events.on_close
        if on_close is not None:
            on_close(session, code, why["reason"])

    # -- sessions

    def _setup(self, session: Any, msg: Any) -> None:
        if session._log_quiet:
            # The watchdog's.
            session._observer = None
            self.events.sessions.pop(self.id, None)
            return
        options = getattr(msg, "options", None) or getattr(
            msg, "parameters", None) or {}
        self.impl = self._text(options.get(SetupParamType.IMPLEMENTATION))
        place = {}
        if not session._is_wt and not session._is_client:
            place = {"authority": options.get(SetupParamType.AUTHORITY),
                     "path": options.get(SetupParamType.PATH)}
        self._identify(session, **{k: self._text(v, url=True)
                                   for k, v in place.items()})

    @_guarded
    def set_up(self, fut: Any) -> None:
        session = self.session()
        if (session is None or session._observer is not self
                or fut.cancelled() or fut.result() is not True):
            return
        self.ready = True
        self.started_ms = int(time.time() * 1000)
        self.setup_s = round(time.monotonic() - self.opened, 6)
        self._identify(session)
        self._write("SETUP", "session", {"status": _OK,
                                         "latency_ms": _ms(self.opened)})

    def _identify(self, session: Any, **found: Any) -> None:
        """Add to the session's attributes what is known of it by now."""
        found["version"] = session.negotiated_draft
        found["transport"] = "webtransport" if session._is_wt else "quic"
        if self.events.session_uid and session.session_uid is not None:
            found["session_uid"] = f"{session.session_uid:016x}"
        session._note_peer_address()
        addr = session._peer_addr
        if addr and self.events.client_address != "none":
            if self.events.client_address == "full":
                found["peer"] = _address(addr)
            found["peer_trunc"] = truncate_address(addr[0])
        self.attributes = {**self.attributes, **found}

    @_guarded
    def read_path(self, session: Any) -> None:
        pq = session._path_stats()
        if pq.get("rtt"):
            self.path = {
                "srtt_us": pq["rtt"], "min_rtt_us": pq.get("rtt_min"),
                "cwnd": pq.get("cwin"), "inflight": pq.get("bytes_in_transit"),
                "pkts_sent": pq.get("sent"), "pkts_lost": pq.get("lost")}

    # -- requests

    @_guarded
    def scope(self, msg: Any) -> Optional[_Scope]:
        """The scope of the request `msg` makes, if it is one."""
        r = self.requests.get(getattr(msg, "request_id", -1))
        return None if r is None else _Scope(self.id, r)

    def _message(self, session: Any, msg: Any, rx: bool) -> None:
        kind = type(msg)
        if (kind is Subscribe and not rx
                and (msg.track_namespace or ("",))[0][:1] in (b".", ".")):
            # The relay's own ask for a client's session-level track: a
            # client that serves none is not an error to report.
            return
        if kind in _OPENERS:
            self._open(msg, _OPENERS[kind], rx)
        elif kind is RequestUpdate:
            self._open_update(msg, rx)
        elif kind in (SubscribeOk, PublishOk, RequestOk, FetchOk):
            r = self.requests.get(msg.request_id)
            if r is not None and r.established is None:
                self.read_path(session)
                self._answered(r, msg)
        elif kind is RequestError:
            r = self.requests.get(msg.request_id)
            if r is not None:
                code = canonical_request_error(msg.error_code,
                                               session._profile)
                if r.established is None:
                    self._refused(r, code, msg.reason)
                else:
                    self._end(session, r, r.event, "request_error", code,
                              msg.reason)
        elif kind is SubscribeDone:
            r = self.requests.get(msg.request_id)
            if r is not None:
                code = msg.status_code
                self._end(session, r, "PUBLISH_DONE",
                          _code_name(SubscribeDoneCode, code) or "?",
                          _DONE_CODES.get(code, code), msg.reason,
                          wire=int(SubscribeDone.wire_code(
                              code, session._profile)),
                          stream_count=msg.stream_count)
        elif kind in (PublishNamespaceDone, PublishNamespaceCancel):
            r = self.requests.get(msg.request_id)
            if r is not None:
                self._end(session, r, *_ENDS["PUBLISH_NAMESPACE"][
                    kind is PublishNamespaceDone])
        elif kind is GoAway:
            if rx:
                self.goaways += 1
            self.draining = True
            self._write("GOAWAY", "session", {
                "dir": "rx" if rx else "tx",
                "goaway_uri": self._text(msg.new_session_uri, url=True)})

    def _open(self, msg: Any, event: str, rx: bool) -> None:
        r = _Request(event, rx, msg.request_id)
        a = r.attributes
        joins = msg.joining_request_id if event == "FETCH" else None
        joined = None if joins is None else self.requests.get(joins)
        if joined is not None:
            a.update({k: joined.attributes.get(k)
                      for k in ("namespace", "track", "ftn")})
        else:
            self._name(r, msg)
        p = r.params
        if event in ("SUBSCRIBE", "FETCH"):
            priority = getattr(msg, "priority" if event == "SUBSCRIBE"
                               else "subscriber_priority")
            p["priority"] = 128 if priority is None else priority
        p["group_order"] = _GROUP_ORDERS.get(getattr(msg, "group_order", 0))
        if event in _SUBSCRIPTIONS:
            p["forward"] = msg.forward is None or bool(msg.forward)
            r.paused = not p["forward"]
            if event == "SUBSCRIBE":
                r.prio = p["priority"]
                order = msg.group_order
            else:
                # From d20 a PUBLISH may carry the subscription's;
                # else 128 and the publisher's order.
                params = msg.parameters or {}
                prio = params.get(ParamType.SUBSCRIBER_PRIORITY)
                r.prio = 128 if prio is None else prio
                order = params.get(ParamType.GROUP_ORDER)
                if order not in _ORDERS:
                    order = _publisher_order(msg)
            r.order = order if order in _ORDERS else None
        if event == "PUBLISH":
            a["alias"] = msg.track_alias
            p["largest"] = _largest(msg)
        elif event == "FETCH":
            p["fetch_type"] = _FETCH_TYPES.get(msg.fetch_type)
            where = msg.location_filter or msg
            p["start"] = _location(where.start_group, where.start_object)
            end = where.end_object
            if where is not msg and where.end_group is not None:
                # Inclusive in a Location Filter.
                end = 0 if end is None else end + 1
            p["end"] = _location(where.end_group, end)
        self._trace(r)
        self.requests[r.req] = r
        self.count += 1

    @staticmethod
    def _name(r: _Request, msg: Any) -> None:
        a = r.attributes
        ns = next((v for v in (getattr(msg, n, None) for n in (
            "track_namespace", "namespace", "namespace_prefix"))
            if v is not None), ())
        a["namespace"] = safe_namespace(ns)
        name = getattr(msg, "track_name", None)
        if name is None:
            r.params["ns_prefix"] = a["ftn"] = a["namespace"]
            return
        a["track"] = safe_name(name)
        a["ftn"] = f"{a['namespace']}--{a['track']}"
        r.key = (tuple(ns), name)

    def _trace(self, r: _Request) -> None:
        """Every record of a request has one span. One the relay sends while
        it handles a peer's request is in that request's trace."""
        key = f"{self.events.boot_id}/{self.id}/{r.req}"
        r.span_id = _hash(key, 8)
        scope = None if r.rx else _current()
        if scope is None:
            r.trace_id = _hash(key, 16)
            return
        r.trace_id = scope.trace_id
        r.attributes["parent_session"] = scope.session
        r.attributes["parent_req"] = scope.req

    def _open_update(self, msg: Any, rx: bool) -> None:
        of = self.requests.get(msg.existing_request_id)
        if of is None or msg.request_id is None:
            return
        r = _Request("REQUEST_UPDATE", rx, msg.request_id)
        params = msg.parameters or {}
        forward = params.get(ParamType.FORWARD)
        for k in ("namespace", "track", "ftn", "alias"):
            r.attributes[k] = of.attributes.get(k)
        r.params = {"priority": params.get(ParamType.SUBSCRIBER_PRIORITY),
                    "forward": None if forward is None else bool(forward)}
        if of.event in _SUBSCRIPTIONS:
            if forward is not None:
                self._pause(of, not forward)
            if r.params["priority"] is not None:
                of.prio = r.params["priority"]
        self._trace(r)
        self.requests[r.req] = r

    def _answered(self, r: _Request, msg: Any) -> None:
        r.latency_ms = _ms(r.started)
        r.established = time.monotonic()
        if type(msg) is SubscribeOk:
            r.attributes["alias"] = msg.track_alias
            r.params["largest"] = _largest(msg)
        if r.event in _SUBSCRIPTIONS:
            self._took(r, msg)
        if r.event == "FETCH":
            # Written once its objects are through.
            return
        self._write_request(r, {"status": _OK, "latency_ms": r.latency_ms})
        if r.event in ("TRACK_STATUS", "REQUEST_UPDATE"):
            del self.requests[r.req]

    def _refused(self, r: _Request, code: int, reason: Any) -> None:
        del self.requests[r.req]
        out = {"status": _ERROR, "latency_ms": _ms(r.started),
               "error_code": code,
               "error_class": _code_name(RequestErrorCode, code),
               "reason": self._text(reason)}
        if r.event == "FETCH":
            out["end_reason"] = "request_error"
            out["fetch_ms"] = out["latency_ms"]
        self._write_request(r, out)

    @staticmethod
    def _ended_by(r: _Request, peer: bool) -> Tuple[str, Optional[str]]:
        """The event and reason of a request that the peer, or the relay,
        ended without a message."""
        if r.event not in _ENDS:
            return r.event, None
        subscriber = peer == r.sending
        return _ENDS[r.event][0 if subscriber else 1]

    def _end(self, session: Any, r: _Request, event: str,
             why: Optional[str], code: Any = None, reason: Any = None,
             wire: Optional[int] = None, **counts: Any) -> None:
        """`wire`: the code as the session's draft numbers it, for the
        reports, where it differs from the event's."""
        self.requests.pop(r.req, None)
        if r.established is None:
            # Never answered.
            waited = _ms(r.started)
            self._write_request(r, {
                "status": _ABORTED, "latency_ms": waited,
                **({"end_reason": why, "fetch_ms": waited}
                   if r.event == "FETCH" else {})})
            return
        out = {"end_reason": why, "error_code": code,
               "reason": self._text(reason)}
        if r.event == "FETCH":
            ok = why in ("fin", "cancelled", "session_closed", "shutdown")
            self._write_request(r, {
                "status": _OK if ok else _ERROR, "latency_ms": r.latency_ms,
                "fetch_ms": _ms(r.started), **out, **counts})
            return
        if r.event in _SUBSCRIPTIONS:
            self.read_path(session)
            out.update(self._counters(session, r))
        if r.event in ("SUBSCRIBE_NAMESPACE", "SUBSCRIBE_TRACKS"):
            out.update({n: r.messages.get(n, 0) for n in _MESSAGE_COUNTS})
        out.update({k: v for k, v in counts.items() if v is not None})
        out["age_ms"] = _ms(r.established)
        self._write_request(r, out, event)
        if (r.event in _SUBSCRIPTIONS and r.key is not None
                and self.events.session_sets):
            self._report_ended(session, r, why,
                               code if wire is None else wire, reason)

    @_guarded
    def fetched(self, session: Any, request_id: int, objects: int,
                size: int, clean: bool) -> None:
        """A FETCH's data stream has ended."""
        r = self.requests.get(request_id)
        if r is not None:
            self._end(session, r, "FETCH", "fin" if clean else "reset",
                      objects=objects, bytes=size)

    # -- counters

    def _counters(self, session: Any, r: _Request) -> Dict[str, Any]:
        r.sub, counts = self.events.counters(session, r.req, r.key, r.sending,
                                             r.sub)
        return counts

    # -- reports

    @staticmethod
    def _pause(r: _Request, paused: bool) -> None:
        if r.established is not None:
            now = time.monotonic()
            if paused and r.paused_at is None:
                r.paused_at = now
            elif not paused and r.paused_at is not None:
                r.paused_s += now - r.paused_at
                r.paused_at = None
        r.paused = paused

    @staticmethod
    def _took(r: _Request, msg: Any) -> None:
        """What the answer to a SUBSCRIBE or PUBLISH sets."""
        if type(msg) is PublishOk:
            if msg.forward is not None:
                r.paused = not msg.forward
            if msg.priority is not None:
                r.prio = msg.priority
            if msg.group_order in _ORDERS:
                r.order = msg.group_order
        elif type(msg) is SubscribeOk and r.order is None:
            r.order = _publisher_order(msg)
        if r.paused:
            r.paused_at = r.established

    def _session_sets(self, session: Any,
                      now_ms: int) -> List[Dict[str, Any]]:
        """The session's `session` and `transport` sets."""
        if self.sets is None:
            self.sets = SessionSets(session, self.id, self.setup_s)
        s, transport = self.sets(now_ms)
        if not self.events.session_uid:
            s.pop("sessionUid", None)
        if self.draining and s.get("state") == "established":
            s["state"] = "draining"
        if self.started_ms is not None:
            s["startedAt"] = self.started_ms
        s["goawayCount"] = self.goaways
        if self.peer_id is None and self.events.peer_reporter_id is not None:
            self.peer_id = self.events.peer_reporter_id(session)
        if self.peer_id is not None:
            s["peerReporterId"] = self.peer_id
        if "bytesSent" in transport:
            last = self.transport
            if last is not None and last["id"] != transport["id"]:
                # A new path: the one before, once more with its last
                # values.
                self.paths_gone.append(dict(last, ended=True))
            self.transport = transport
        return [s, transport]

    def _subscription_sets(self, session: Any, r: _Request, now_ms: int,
                           end: Optional[tuple] = None
                           ) -> List[Dict[str, Any]]:
        """A subscription's `outbound-track` or `inbound-track` set and its
        `subscription` set; ended with `end`, (state, error code,
        reason). Each is stamped with its measured members' time, and the
        pause time is taken at the subscription set's."""
        n = self.id
        kind = "outbound-track" if r.sending else "inbound-track"
        track_id = label(kind, n, r.req)
        r.sub, track, sub = self.events.members(session, r.req, r.key,
                                                r.sending, r.sub)
        track_at = min(now_ms, track.pop("timestamp", now_ms))
        sub_at = min(now_ms, sub.pop("timestamp", now_ms))
        ns, name = track_names(r.key)
        where = {"namespace": ns, "trackName": name,
                 "sessionId": label("session", n)}
        if r.sending:
            track = {**track, "subscriptions": 0 if end else 1}
        paused_s = r.paused_s
        if r.paused_at is not None:
            paused_s += max(0.0, time.monotonic() - (now_ms - sub_at) / 1000
                            - r.paused_at)
        first = (None if r.first_at is None or r.established is None
                 else round(max(r.first_at - r.established, 0.0), 6))
        # Only of a request the relay sent.
        response = (None if r.rx or r.established is None
                    else _response_time(r.established - r.started))
        out = [metric_set(kind, track_id, track_at, **where, **track),
               metric_set("subscription", label("subscription", n, r.req),
                          sub_at, **where, trackId=track_id, requestId=r.req,
                          state="active" if end is None else end[0],
                          paused=r.paused, priority=r.prio,
                          groupOrder=_ORDERS.get(r.order),
                          responseTime=response, firstObjectTime=first,
                          totalPauseTime=round(paused_s, 3), **sub)]
        if end is not None:
            for s in out:
                s["ended"] = True
            out[1].update((k, v) for k, v in zip(("errorCode", "reason"),
                                                 end[1:]) if v is not None)
        return out

    def _report_ended(self, session: Any, r: _Request, why: Optional[str],
                      code: Any, reason: Any) -> None:
        """Queue the final sets of a subscription that ended."""
        try:
            error = why in _ERROR_ENDS or (why in _CLOSED and self.close_error)
            end = ("error" if error else "done",
                   code if isinstance(code, int) else None,
                   self._text(reason, scrub=self.events.report_scrub))
            self.events.reports.ended.setdefault(self.id, []).extend(
                self._subscription_sets(session, r, int(time.time() * 1000),
                                        end))
        except Exception:
            self.events.failed()

    @_guarded
    def final(self, session: Any) -> None:
        """The relay shuts down with the session open: queue its final
        sets and its subscriptions' for the last report, which then has
        none of its live ones."""
        self.events.sessions.pop(self.id, None)
        for r in list(self.requests.values()):
            if (r.event in _SUBSCRIPTIONS and r.established is not None
                    and r.key is not None):
                self._report_ended(session, r, "shutdown", None, None)
        self._report_end(session, None, "shutdown")

    def _report_end(self, session: Any, code: Optional[int],
                    reason: Any) -> None:
        """Queue the final sets of the session and its requests, ahead of
        its subscriptions'."""
        now_ms = int(time.time() * 1000)
        s, transport = self._session_sets(session, now_ms)
        s["state"] = "closed"
        s["ended"] = True
        if code is not None:
            s["errorCode"] = code
        text = self._text(reason, scrub=self.events.report_scrub)
        if text is not None:
            s["reason"] = text
        if "bytesSent" not in transport and self.transport is not None:
            # The connection's counters are gone: those last read.
            transport = dict(self.transport)
        transport["ended"] = True
        gone, self.paths_gone = self.paths_gone, []
        self.events.reports.ended.setdefault(self.id, [])[0:0] = [
            s, transport, *gone,
            *request_sets(session, self.id, now_ms, ended=True)]

    # -- records

    def _text(self, value: Any, url: bool = False,
              scrub: Optional[Callable[[str], str]] = None) -> Optional[str]:
        """A peer's free text without tokens or URL queries, its addresses
        as --otlp-client-address asks, or as `scrub` leaves them; a
        backslash and bytes outside printable ASCII as \\xHH. `url`: cut
        at the query."""
        if not value:
            return None
        # One character more shows cut() that there is more.
        head = value[:READ_TEXT + 1]
        if isinstance(head, str):
            head = head.encode("utf-8", "replace")
        text = bytes(head).decode("latin-1")
        if url:
            text = text.partition("?")[0]
        # Cut before the patterns run: this is the event loop.
        text = (scrub or self.events.scrub)(cut(text, READ_TEXT))
        return "".join(
            c if " " <= c <= "~" and c != "\\" else f"\\x{ord(c):02x}"
            for c in text[:MAX_TEXT])

    def _write(self, event: str, cls: str, attributes: Dict[str, Any],
               r: Optional[_Request] = None) -> None:
        attributes["class"] = cls
        if cls == "session":
            attributes["moqt_impl"] = self.impl
        record = Record(
            time.time_ns(), _SEVERITY.get(attributes.get("status", ""), _INFO),
            attributes, event=event, common=self.attributes,
            trace_id=None if r is None else r.trace_id,
            span_id=None if r is None else r.span_id)
        events = self.events
        if events.exporter is not None:
            events.exporter.put(record)
        if events.records is not None:
            events.records.put(record)

    def _write_request(self, r: _Request, attributes: Dict[str, Any],
                       event: Optional[str] = None,
                       cls: str = "request") -> None:
        self._write(event or r.event, cls, {
            **r.attributes, **(r.params if cls == "request" else {}),
            **attributes}, r)


def _response_time(seconds: float) -> Dict[str, Any]:
    """A responseTime histogram of one response."""
    t = round(max(seconds, 0.0), 6)
    counts = [0] * (len(RESPONSE_TIME_BOUNDS) + 1)
    counts[bisect.bisect_left(RESPONSE_TIME_BOUNDS, t)] = 1
    return {"count": 1, "sum": t, "min": t, "max": t,
            "bounds": list(RESPONSE_TIME_BOUNDS), "counts": counts}


def _no_members(session: Any, request_id: int, key: Any, sending: bool,
                sub: Any) -> tuple:
    return sub, {}, {}


async def _no_relay_sets(now_ms: int, served: Dict[Any, set],
                         turn: Callable, dropped: Dict[Any, list],
                         final: bool = False) -> tuple:
    return {}, []


class RelayEvents:
    """The relay's OTLP export: an exporter, the observers of its sessions,
    and a Metric Report every `interval` seconds (none for 0). Without `to`
    there is no exporter and no report: the events and clients' reports go
    only to `records` (relay_recorder.Recorder), as they do with one.

    `ids` numbers the sessions. `counters(session, request_id, key, sending,
    sub)` returns the relay's record of a subscription, `sub` on later calls,
    and its counters; `members(session, request_id, key, sending, sub)` the
    same record and the members the relay measures of the subscription's
    track set and `subscription` set. `await relay_sets(now_ms, served,
    turn, dropped)` returns the members of the `relay` set the relay
    measures and its other relay-wide sets; `served` maps a track's key to
    the sessions it is sent to, other relays' aside, `dropped` to the
    objects its live subscriptions dropped and of them expired, then their
    payload bytes, and `turn()` is awaited between its steps. Its
    `queuedBytes` is what waits toward sessions other than those observed
    here, which the report adds. For the last report it is called with
    `final=True`, and its sets are final. Members read before the report
    carry their time in ms as `timestamp`: their set's.
    `client_address` is "full", "prefix" or "none"; `session_uid` puts each
    session's SESSION_UID on its events and in its `session` set. `level`,
    the relay's analytics level, spaces and trims the reports.
    `on_close(session, code, reason)`, if set, is called at each observed
    session's first close with its SESSION_END's `error_code` and
    `reason`. `peer_reporter_id(session)`, if set, gives the reporter id
    of the client's own reports on a session, None before one is read."""

    def __init__(self, to: Optional[Settings], *, port: int, version: str,
                 ids: Iterator[int], counters: Callable,
                 members: Callable = _no_members,
                 relay_sets: Callable = _no_relay_sets,
                 client_address: str = "prefix", session_uid: bool = False,
                 interval: float = REPORT_INTERVAL_S, records: Any = None):
        self.boot_id = secrets.token_hex(8)
        self.started = time.time()
        self.version = version
        self.ids = ids
        self.counters = counters
        self.members = members
        self.relay_sets = relay_sets
        self.client_address = client_address
        self.session_uid = session_uid
        self.interval = interval
        self.level = 0
        # The relay is shutting down.
        self.stopping = False
        # Session ID -> observer, until the session closes.
        self.sessions: Dict[int, _Observer] = {}
        self.on_close: Optional[Callable[[Any, int, Optional[str]],
                                         None]] = None
        self.peer_reporter_id: Optional[Callable[[Any],
                                                 Optional[str]]] = None
        self._failures = 0
        self.scrub = scrubber(client_address)
        resource = resource_attributes({
            "service.name": SERVICE_NAME, "service.instance.id": None,
            "service.version": version, "host.name": socket.gethostname(),
            "relay.boot_id": self.boot_id, "relay.schema": SCHEMA,
            "relay.started": int(self.started * 1000)})
        if resource["service.instance.id"] is None:
            resource["service.instance.id"] = (f"{resource['host.name']}:"
                                               f"{port}")
        self.resource = resource
        self.records = records
        self.exporter = None if to is None else LogExporter(
            to, resource, scope="aiomoqt.relay", version=version, log=logger,
            scrub=self.scrub)
        self.name = str(resource["service.instance.id"])
        # Where the operator says the relay runs, if it does.
        region = resource.get("cloud.region")
        self.region = None if region is None else str(region)
        # No address of any kind goes in a report.
        self.report_scrub = scrubber("none")
        self.reports = (RelayReports(
            self.exporter, reporter_id(self.name, self.boot_id[:8]),
            display_name=display_name(self.name))
            if interval > 0 and self.exporter is not None else None)
        self._until = 0.0
        # The last report, at shutdown, has gone: no other follows.
        self.finished = False
        self._reporting = asyncio.Lock()

    def log_handler(self, level: int,
                    then: Optional[logging.Handler] = None) -> LogHandler:
        """A handler for log lines from `level` up; those of a request
        being handled carry it. `then` gets every record first."""
        return LogHandler(self.exporter, level, then, current_request)

    def attach(self, session: Any, local: Optional[str] = None,
               upstream: Optional[str] = None) -> None:
        """Observe a new session: one accepted at `local`, or one the relay
        opens to `upstream`."""
        try:
            self._attach(session, local, upstream)
        except Exception:
            session._observer = None
            self.failed()

    def _attach(self, session: Any, local: Optional[str],
                upstream: Optional[str]) -> None:
        sid = next(self.ids)
        o = _Observer(self, session, sid, {
            "session": sid, "opened": "connected" if upstream else "accepted",
            "peer_class": "relay-peer" if upstream else "participant",
            "local": local})
        if upstream:
            o.attributes["upstream"] = o._text(upstream, url=True)
        if upstream or session._is_wt:
            o.attributes["path"] = o._text(session._session.path or "/",
                                           url=True)
        session._observer = o
        self.sessions[sid] = o
        session._moqt_session_setup.add_done_callback(o.set_up)

    @staticmethod
    def session_id(session: Any) -> Optional[int]:
        o = getattr(session, "_observer", None)
        return None if o is None else o.id

    @property
    def session_sets(self) -> bool:
        """Reports carry session and subscription sets."""
        return self.reports is not None and self.level < SESSIONS_OFF_LEVEL

    def handling(self, handler: Callable) -> Callable:
        """`handler` with its request in context: its log lines carry the
        request, and requests it sends name it as their parent."""
        @functools.wraps(handler)
        async def run(session: Any, msg: Any) -> None:
            o = getattr(session, "_observer", None)
            scope = None if o is None else o.scope(msg)
            if scope is None:
                await handler(session, msg)
                return
            token = _scope.set(scope)
            try:
                await handler(session, msg)
            finally:
                scope.ended = time.monotonic()
                _scope.reset(token)
        return run

    def caused(self, coro: Any) -> Any:
        """`coro`, to run as a task: the requests it sends name the request
        being handled now as their cause."""
        scope = _current()
        if scope is None:
            return coro
        pinned = scope.pinned()

        async def run() -> Any:
            _scope.set(pinned)
            return await coro
        return run()

    @staticmethod
    @contextlib.contextmanager
    def uncaused() -> Iterator[None]:
        """Within it, no request being handled causes what is sent."""
        token = _scope.set(None)
        try:
            yield
        finally:
            _scope.reset(token)

    def fetched(self, session: Any, request_id: int, objects: int, size: int,
                clean: bool = True) -> None:
        """A FETCH's data stream ended after `objects` of `size` payload
        bytes, with a FIN if `clean`."""
        o = getattr(session, "_observer", None)
        if o is not None:
            o.fetched(session, request_id, objects, size, clean)

    @staticmethod
    def first_object(session: Any, request_id: int) -> None:
        """The relay has sent the first object of a subscription."""
        o = getattr(session, "_observer", None)
        r = None if o is None else o.requests.get(request_id)
        if r is not None and r.first_at is None:
            r.first_at = time.monotonic()

    @staticmethod
    def count(session: Any, request_id: int, name: str) -> None:
        """Count a message within a SUBSCRIBE_NAMESPACE."""
        o = getattr(session, "_observer", None)
        r = None if o is None else o.requests.get(request_id)
        if r is not None:
            r.messages[name] = r.messages.get(name, 0) + 1

    def client_report(self, body: bytes, session_id: int,
                      session_uid: Optional[int]) -> None:
        """relay_client_reports.ReportSink: queue a client's report as one
        record, its text as received."""
        if self.records is not None:
            self.records.client_report(body, session_id, session_uid)
        if self.exporter is None:
            return
        attributes: Dict[str, Any] = {"report.relay": False,
                                      "relay.session.id": session_id}
        if self.session_uid and session_uid is not None:
            attributes["session_uid"] = f"{session_uid:016x}"
        self.exporter.put(Record(
            time.time_ns(), _INFO, attributes,
            body=body.decode("utf-8", "replace"), event=REPORT_EVENT,
            scope=REPORT_SCOPE))

    def failed(self) -> None:
        """Log the exception being handled, the first as a warning."""
        self._failures += 1
        logger.log(logging.WARNING if self._failures == 1 else logging.DEBUG,
                   "RELAY otlp: an event failed", exc_info=True)

    async def run(self) -> None:
        """Report at each wall-clock multiple of the interval, times
        LEVEL_INTERVALS at the level, until the last report."""
        while not self.finished:
            interval = self.interval * LEVEL_INTERVALS[self.level]
            wait = interval - time.time() % interval
            if wait < interval / 10:
                # The timer fired a little early.
                wait += interval
            await asyncio.sleep(wait)
            try:
                await self.report()
            except Exception:
                self.failed()

    async def turn(self, now: bool = False) -> None:
        """Let the event loop in once SWEEP_SLICE_S of it has been used, or
        `now`."""
        if now or time.monotonic() > self._until:
            await asyncio.sleep(0)
            self._until = time.monotonic() + SWEEP_SLICE_S

    async def report(self, final: bool = False) -> None:
        """Send one Metric Report: each session's sets with those of its
        subscriptions, the final sets of what ended since the last, and the
        relay-wide sets, letting the event loop in between subscriptions,
        sets and parts. From SESSIONS_OFF_LEVEL only the relay-wide sets,
        and final sets queued before. `final`, at shutdown: the last
        report, every set in it final."""
        async with self._reporting:
            if not self.finished:
                await self._report(final)
                self.finished = final

    async def _report(self, final: bool) -> None:
        reports = self.reports
        detail = self.level < SESSIONS_OFF_LEVEL
        observers = list(self.sessions.values())
        await refresh_path_stats(
            s for o in observers
            if (s := o.session()) is not None and s._observer is o)
        if final and detail:
            # Their final sets read the figures just taken.
            for o in observers:
                session = o.session()
                if (session is not None and session._observer is o
                        and o.ready):
                    o.final(session)
            observers = list(self.sessions.values())
        generated = int(time.time() * 1000)
        self._until = time.monotonic() + SWEEP_SLICE_S
        ended, reports.ended = reports.ended, {}
        groups: List[Tuple[List[str], int]] = []
        # Track key -> sessions it is sent to, other relays' aside, and all
        # those sessions; payload queued toward any session, None when not
        # known.
        served: Dict[Any, set] = {}
        dropped: Dict[Any, list] = {}
        viewers: set = set()
        queued: Optional[int] = 0
        sessions = 0
        for o in observers:
            await self.turn()
            session = o.session()
            if session is None:
                self.sessions.pop(o.id, None)
                continue
            if session._observer is not o:
                continue
            o.read_path(session)
            if not o.ready:
                continue
            sessions += 1
            relay_peer = o.attributes.get("peer_class") == "relay-peer"
            if not detail:
                queued = None
                if not relay_peer:
                    _count_served(o, served, viewers)
                continue
            late = ended.pop(o.id, [])
            try:
                now_ms = int(time.time() * 1000)
                group = _Group(o._session_sets(session, now_ms))
                if o.paths_gone:
                    group.add(o.paths_gone)
                    o.paths_gone = []
                group.add(request_sets(session, o.id, now_ms))
                for r in list(o.requests.values()):
                    if (r.event not in _SUBSCRIPTIONS or r.established is None
                            or r.key is None):
                        continue
                    await self.turn()
                    if session._observer is not o:
                        break
                    if o.requests.get(r.req) is not r:
                        continue
                    track, sub = o._subscription_sets(session, r, now_ms)
                    group.add((track, sub))
                    if not r.sending:
                        continue
                    if not relay_peer:
                        served.setdefault(r.key, set()).add(o.id)
                        viewers.add(o.id)
                    if "objectsDropped" in sub:
                        n = dropped.setdefault(r.key, [0, 0, 0, 0])
                        n[0] += sub["objectsDropped"]
                        n[1] += sub.get("objectsExpired", 0)
                        n[2] += sub.get("bytesDropped", 0)
                        n[3] += sub.get("bytesExpired", 0)
                    if queued is not None and "queuedObjects" in sub:
                        q = sub.get("queuedBytes")
                        queued = None if q is None else queued + q
                for x in late:
                    await self.turn()
                    group.add((x,))
            except Exception:
                self.failed()
                ended[o.id] = late
                continue
            groups.append((group.sets, group.size))
        for sets in ended.values():
            try:
                group = _Group(())
                for x in sets:
                    await self.turn()
                    group.add((x,))
            except Exception:
                self.failed()
                continue
            groups.append((group.sets, group.size))
        now_ms = int(time.time() * 1000)
        try:
            members, relay_sets = await (
                self.relay_sets(now_ms, served, self.turn, dropped,
                                final=True) if final
                else self.relay_sets(now_ms, served, self.turn, dropped))
        except Exception:
            self.failed()
            members, relay_sets = {}, []
        await self.turn()
        # The relay's sets give what is queued toward moq-fabric sessions.
        fabric = members.pop("queuedBytes", 0)
        if queued is not None:
            queued = None if fabric is None else queued + fabric
        relay = _Group((metric_set(
            "relay", "relay:1", min(now_ms, members.pop("timestamp", now_ms)),
            name=self.name,
            software=f"{SERVICE_NAME} {self.version}",
            region=self.region, startedAt=int(self.started * 1000),
            sessions=sessions, subscribers=len(viewers), queuedBytes=queued,
            **members,
            **{LEVEL_MEMBER: self.level or None},
            ended=True if final else None),))
        for x in relay_sets:
            await self.turn()
            relay.add((x,))
        await reports.send(generated, relay.sets, groups, self.turn)


def _count_served(o: _Observer, served: Dict[Any, set],
                  viewers: set) -> None:
    """Add the tracks the relay sends on `o`'s session to `served`."""
    for r in o.requests.values():
        if (r.event in _SUBSCRIPTIONS and r.sending
                and r.established is not None and r.key is not None):
            served.setdefault(r.key, set()).add(o.id)
            viewers.add(o.id)


class _Group:
    """Sets as JSON, and their length with commas."""

    __slots__ = ("sets", "size")

    def __init__(self, sets):
        self.sets: List[str] = []
        self.size = 0
        self.add(sets)

    def add(self, sets) -> None:
        for f in _fragments(list(sets)):
            self.sets.append(f)
            self.size += len(f) + 1


async def _no_turn(now: bool = False) -> None:
    pass


class RelayReports:
    """The relay's Metric Reports, each part one record on `exporter`, as
    `reporter_id`, with `display_name` if given. `sequence` numbers the
    parts; `ended` holds, by session ID, the final sets of what ended
    since the last report."""

    def __init__(self, exporter: LogExporter, reporter_id: str,
                 limit: int = MAX_REPORT_BYTES,
                 display_name: Optional[str] = None):
        self.exporter = exporter
        self.reporter_id = reporter_id
        self.limit = limit
        self.sequence = 0
        self.ended: Dict[int, List[Dict[str, Any]]] = {}
        reporter: Dict[str, Any] = {"id": reporter_id, "relay": True}
        if display_name:
            reporter["displayName"] = display_name
        self._head = ('{"version":' + json.dumps(REPORT_VERSION)
                      + ',"reporter":' + json.dumps(
                          reporter, separators=(",", ":"))
                      + ',"generatedAt":')

    async def parts(self, relay: List[str],
                    groups: List[Tuple[List[str], int]],
                    turn: Callable = _no_turn) -> List[List[List[str]]]:
        """The groups of sets' JSON in each part: `relay` in the first,
        each group whole in one, a new part where the next group, (sets,
        their length with commas), would take one past `limit` bytes.
        Awaits `turn()` before each group."""
        # The head with the longest generatedAt and sequence, and the end.
        base = len(self._head) + 64
        parts = [[relay]]
        size = base + sum(len(f) + 1 for f in relay)
        for sets, n in groups:
            await turn()
            if size + n > self.limit and any(parts[-1]):
                parts.append([])
                size = base
            parts[-1].append(sets)
            size += n
        return parts

    async def send(self, generated: int, relay: List[str],
                   groups: List[Tuple[List[str], int]],
                   turn: Callable = _no_turn) -> List[str]:
        """Put the parts of the sample at `generated` on the exporter,
        letting the event loop in before each; returns the reports. Empties
        the lists of sets, so that each part's are freed in its turn."""
        parts = await self.parts(relay, groups, turn)
        out = []
        for i, part in enumerate(parts, 1):
            await turn(True)
            # Taken before the put: no number is sent twice.
            sequence, self.sequence = self.sequence, self.sequence + 1
            sets = ",".join(itertools.chain.from_iterable(part))
            for group in part:
                group.clear()
            body = (f'{self._head}{generated},"sequence":{sequence},'
                    f'"sets":[{sets}]}}')
            self.exporter.put(Record(
                generated * 1_000_000, _INFO, {
                    "reporter.id": self.reporter_id, "report.relay": True,
                    "report.version": REPORT_VERSION,
                    "report.sequence": sequence, "report.part": i,
                    "report.parts": len(parts)},
                body=body, event=REPORT_EVENT, scope=REPORT_SCOPE))
            out.append(body)
        return out
