"""aiomoqt-relay's session and request events, for --otlp.

Each is an OpenTelemetry log record named by its event: SETUP, GOAWAY and
SESSION_END; a request with its result and latency once answered (SUBSCRIBE,
PUBLISH, FETCH, ...), and how it ended (UNSUBSCRIBE, PUBLISH_DONE, ...); and
each subscription's counters every few seconds, SUB_STATS where the relay
sends its objects and PUB_STATS where it receives them. docs/otlp.md lists
the attributes.

A session's `_observer` feeds them from its control messages. Nothing runs
per object: the counters are those the relay keeps anyway.
"""
import asyncio
import contextlib
import copy
import datetime
import functools
import hashlib
import logging
import secrets
import socket
import time
import weakref
from contextvars import ContextVar
from typing import Any, Callable, Dict, Iterator, Optional, Tuple

from aiomoqt.context import canonical_request_error
from aiomoqt.messages import (
    ClientSetup, Fetch, FetchOk, GoAway, Publish, PublishNamespace,
    PublishNamespaceCancel, PublishNamespaceDone, PublishOk, RequestError,
    RequestOk, RequestUpdate, ServerSetup, Subscribe, SubscribeDone,
    SubscribeNamespace, SubscribeOk, SubscribeTracks, TrackStatus)
from aiomoqt.messages.d18 import Setup as D18Setup
from aiomoqt.messages.d20 import Setup as D20Setup
from aiomoqt.types import (FetchType, ParamType, RequestErrorCode,
                           SessionCloseCode, SetupParamType,
                           SubscribeDoneCode)
from aiomoqt.utils.logger import get_category_logger
from aiomoqt.utils.otlp import (LogExporter, LogHandler, Record, Settings, cut,
                                resource_attributes, scrubber, severity,
                                truncate_address)

logger = get_category_logger("relay")

# Version of the attributes' names and meanings.
SCHEMA = "aiomoqt.v2"
SERVICE_NAME = "aiomoqt-relay"
STATS_INTERVAL_S = 5.0
# Longest the stats sweep holds the event loop at a time.
SWEEP_SLICE_S = 0.0005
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
_HAS_STATS = frozenset(("SUBSCRIBE", "PUBLISH"))
# PUBLISH_DONE codes as drafts from 18 number them.
_DONE_CODES = {SubscribeDoneCode.EXPIRED: 6,
               SubscribeDoneCode.TOO_FAR_BEHIND: 5}
_FETCH_TYPES = {FetchType.STANDALONE: "standalone",
                FetchType.RELATIVE_JOINING: "relative",
                FetchType.ABSOLUTE_JOINING: "absolute"}
_GROUP_ORDERS = {1: "oldest", 2: "newest"}
_MESSAGE_COUNTS = ("namespace_msgs", "namespace_done_msgs")
# Counters the stats records also give the growth of, as d_*.
_DELTAS = ("objects", "bytes", "groups", "subgroups", "bytes_queued",
           "bytes_written", "shed_objects", "lane_expired")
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


def _iso(at: float) -> str:
    return (datetime.datetime.fromtimestamp(at, datetime.timezone.utc)
            .isoformat(timespec="milliseconds").replace("+00:00", "Z"))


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
                 "established", "messages", "sub", "last", "last_at")

    def __init__(self, event: str, rx: bool, req: int):
        self.event = event
        # Sent by the peer, not the relay.
        self.rx = rx
        self.req = req
        # (namespace, track name) of a subscription.
        self.key: Any = None
        # On all its records, and on all but the stats records.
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
        # Counters at the last stats record, and when (monotonic, wall clock).
        self.last: Optional[Dict[str, int]] = None
        self.last_at = (0.0, 0.0)

    @property
    def sending(self) -> bool:
        """The relay sends its objects."""
        return self.rx == (self.event in _SUBSCRIBER_ASKS)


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
        for r in list(self.requests.values()):
            event, _ = self._ended_by(r, peer=not shutdown)
            self._end(session, r, event,
                      "shutdown" if shutdown else "session_closed")
        self.read_path(session)
        code = int(code or 0)
        if code == _H3_NO_ERROR and session._is_wt and kind != "transport":
            code = 0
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
                          _DONE_CODES.get(code, code), msg.reason)
        elif kind in (PublishNamespaceDone, PublishNamespaceCancel):
            r = self.requests.get(msg.request_id)
            if r is not None:
                self._end(session, r, *_ENDS["PUBLISH_NAMESPACE"][
                    kind is PublishNamespaceDone])
        elif kind is GoAway:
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
        if event in _HAS_STATS:
            p["forward"] = msg.forward is None or bool(msg.forward)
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
        self._trace(r)
        self.requests[r.req] = r

    def _answered(self, r: _Request, msg: Any) -> None:
        r.latency_ms = _ms(r.started)
        r.established = time.monotonic()
        r.last_at = (r.established, time.time())
        if type(msg) is SubscribeOk:
            r.attributes["alias"] = msg.track_alias
            r.params["largest"] = _largest(msg)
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
             **counts: Any) -> None:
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
        if r.event in _HAS_STATS:
            self.read_path(session)
            out.update(self._counters(session, r))
        if r.event in ("SUBSCRIBE_NAMESPACE", "SUBSCRIBE_TRACKS"):
            out.update({n: r.messages.get(n, 0) for n in _MESSAGE_COUNTS})
        out["age_ms"] = _ms(r.established)
        self._write_request(r, out, event)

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

    @_guarded
    def stats(self, session: Any, r: _Request) -> None:
        """Write a subscription's SUB_STATS, or PUB_STATS where the relay
        receives its objects."""
        counts = self._counters(session, r)
        now = time.monotonic()
        out: Dict[str, Any] = {
            "interval_start": _iso(r.last_at[1]),
            "interval_ms": int((now - r.last_at[0]) * 1000)}
        for name in _DELTAS:
            if name in counts:
                # One missing last time, as from a standby, starts here.
                base = 0 if r.last is None else r.last.get(name, counts[name])
                out[f"d_{name}"] = max(counts[name] - base, 0)
        r.last, r.last_at = counts, (now, time.time())
        out.update(counts)
        out["age_ms"] = _ms(r.established or now)
        out.update(self.path)
        self._write_request(r, out, "SUB_STATS" if r.sending else "PUB_STATS",
                            "periodic")

    # -- records

    def _text(self, value: Any, url: bool = False) -> Optional[str]:
        """A peer's free text without tokens or URL queries, its addresses
        as --otlp-client-address asks; a backslash and bytes outside
        printable ASCII as \\xHH. `url`: cut at the query."""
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
        text = self.events.scrub(cut(text, READ_TEXT))
        return "".join(
            c if " " <= c <= "~" and c != "\\" else f"\\x{ord(c):02x}"
            for c in text[:MAX_TEXT])

    def _write(self, event: str, cls: str, attributes: Dict[str, Any],
               r: Optional[_Request] = None) -> None:
        attributes["class"] = cls
        if cls == "session":
            attributes["moqt_impl"] = self.impl
        self.events.exporter.put(Record(
            time.time_ns(), _SEVERITY.get(attributes.get("status", ""), _INFO),
            attributes, event=event, common=self.attributes,
            trace_id=None if r is None else r.trace_id,
            span_id=None if r is None else r.span_id))

    def _write_request(self, r: _Request, attributes: Dict[str, Any],
                       event: Optional[str] = None,
                       cls: str = "request") -> None:
        self._write(event or r.event, cls, {
            **r.attributes, **(r.params if cls == "request" else {}),
            **attributes}, r)


class RelayEvents:
    """The relay's OTLP export: an exporter, the observers of its sessions
    and the stats sweep.

    `ids` numbers the sessions. `counters(session, request_id, key, sending,
    sub)` returns the relay's record of a subscription, `sub` on later calls,
    and its counters. `client_address` is "full", "prefix" or "none";
    `session_uid` puts each session's SESSION_UID on its events."""

    def __init__(self, to: Settings, *, port: int, version: str,
                 ids: Iterator[int], counters: Callable,
                 client_address: str = "prefix", session_uid: bool = False,
                 interval: float = STATS_INTERVAL_S):
        self.boot_id = secrets.token_hex(8)
        self.started = time.time()
        self.ids = ids
        self.counters = counters
        self.client_address = client_address
        self.session_uid = session_uid
        self.interval = interval
        # The relay is shutting down.
        self.stopping = False
        # Session ID -> observer, until the session closes.
        self.sessions: Dict[int, _Observer] = {}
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
        self.exporter = LogExporter(
            to, resource, scope="aiomoqt.relay", version=version, log=logger,
            scrub=self.scrub)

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
    def count(session: Any, request_id: int, name: str) -> None:
        """Count a message within a SUBSCRIBE_NAMESPACE."""
        o = getattr(session, "_observer", None)
        r = None if o is None else o.requests.get(request_id)
        if r is not None:
            r.messages[name] = r.messages.get(name, 0) + 1

    def failed(self) -> None:
        """Log the exception being handled, the first as a warning."""
        self._failures += 1
        logger.log(logging.WARNING if self._failures == 1 else logging.DEBUG,
                   "relay: otlp: an event failed", exc_info=True)

    async def run(self) -> None:
        """Sweep at each wall-clock multiple of the interval."""
        while True:
            wait = self.interval - time.time() % self.interval
            if wait < self.interval / 10:
                # The timer fired a little early.
                wait += self.interval
            await asyncio.sleep(wait)
            try:
                await self.sweep()
            except Exception:
                self.failed()

    async def sweep(self) -> None:
        """Write every subscription's stats record, a few per loop turn."""
        until = time.monotonic() + SWEEP_SLICE_S
        for o in list(self.sessions.values()):
            for r in (None, *o.requests.values()):
                if time.monotonic() > until:
                    await asyncio.sleep(0)
                    until = time.monotonic() + SWEEP_SLICE_S
                session = o.session()
                if session is None:
                    self.sessions.pop(o.id, None)
                if session is None or session._observer is not o:
                    break
                if r is None:
                    o.read_path(session)
                elif (r.established is not None and r.event in _HAS_STATS
                        and o.requests.get(r.req) is r):
                    o.stats(session, r)
