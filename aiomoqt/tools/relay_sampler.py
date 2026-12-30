"""aiomoqt-relay telemetry sample: one walk of the relay's tracks, their
downstreams and lanes, sessions, namespaces, upstream and moq-fabric links
per tick, sliced, into flat fixed records. status.json, sessions.json, the
--otlp Metric Reports, the `.session/analytics` track and subscription
sets, the analytics load guard and --records-file's metrics are built from
the latest sample.

Records are tuples of plain numbers. Sessions are keyed by id(session), each
record carrying the relay's session number (None for one it does not list,
such as an upstream feed); subscriptions by (session, request ID) and tracks
by track key. Text names are taken once per new id. Counters are as read:
rates and deltas are taken against the previous sample. A listed session
that closes gets one final record, read at its close, in the next sample's
`ended`.
"""
import asyncio
import itertools
import time
import weakref
from typing import (Any, Awaitable, Callable, Dict, Iterator, List,
                    NamedTuple, Optional, Tuple)

from aiomoqt.session_metrics import refresh_path_stats
from aiomoqt.utils.logger import get_logger

logger = get_logger(__name__)

# Loop time a tick runs before it lets the event loop in.
SLICE_S = 0.0005
# A track gone from the relay's table is read while it lives, this long at
# most, for the final sets of the reports.
GONE_KEEP_S = 60.0

# path_quality() keys a session record carries, in order.
PATH_KEYS = ("rtt", "rtt_min", "rtt_max", "cwin", "bytes_in_transit",
             "pacing_rate", "sent", "lost", "timer_losses", "spurious_losses",
             "bytes_sent", "bytes_received", "time_us", "cc_state",
             "cc_param")
# A feed row's fields, as status.json names them.
FEED_KEYS = ("session", "addr", "serving", "won", "copies", "lag_ms")

_new = tuple.__new__
_NO_PATH = (None,) * len(PATH_KEYS)
_NO_DROPS = (None, None, None)
_LIVE = (False, None, None)


class SessionRec(NamedTuple):
    """A session the walk met: listed (live, not the watchdog's) or at the
    other end of a track, a downstream or a namespace."""
    sid: int = 0                    # id(session)
    n: Optional[int] = None         # the relay's number, None unlisted
    report_n: Optional[int] = None  # its number in --otlp records
    listed: bool = False
    since: Optional[float] = None
    transport: str = "quic"
    draft: Optional[int] = None
    addr: Optional[str] = None      # display address
    uid: Optional[int] = None       # SESSION_UID
    relay_peer: bool = False
    namespaces: int = 0
    subscribing: int = 0            # SUBSCRIBEs in flight
    dgram_drops: int = 0
    # Clients' reports dropped, None without a collection.
    reports_too_fast: Optional[int] = None
    reports_too_big: Optional[int] = None
    reports_paused: Optional[int] = None
    # A final record: the close's code and scrubbed reason.
    ended: bool = False
    error_code: Optional[int] = None
    reason: Optional[str] = None
    # path_quality(), None where absent or not read.
    rtt: Optional[int] = None
    rtt_min: Optional[int] = None
    rtt_max: Optional[int] = None
    cwin: Optional[int] = None
    bytes_in_transit: Optional[int] = None
    pacing_rate: Optional[int] = None
    sent: Optional[int] = None
    lost: Optional[int] = None
    timer_losses: Optional[int] = None
    spurious_losses: Optional[int] = None
    bytes_sent: Optional[int] = None
    bytes_received: Optional[int] = None
    time_us: Optional[int] = None
    cc_state: Optional[int] = None
    cc_param: Optional[int] = None


# Where the path figures start in a SessionRec.
_PATH_AT = len(SessionRec._fields) - len(PATH_KEYS)


class DownRec(NamedTuple):
    """One downstream subscription and its lane; lane counters 0 without a
    lane."""
    key: tuple = ()
    sid: int = 0
    n: Optional[int] = None
    request_id: int = 0
    forward: bool = True
    priority: int = 128
    group_order: Any = None
    lane: bool = False
    bytes: int = 0
    replay_bytes: int = 0
    tx_bytes: int = 0
    objects: int = 0
    shed: int = 0
    sheds: int = 0
    expired: int = 0
    stalls: int = 0
    stalled_s: float = 0
    shed_bytes: int = 0
    # Payload queued, None past the scan limit or not read.
    queued: Optional[int] = None
    # Objects and payload sent, fanout included.
    sent_objects: int = 0
    sent_bytes: int = 0
    # Its own counts, kept with --trace-subscribers.
    objects_sent: int = 0
    bytes_sent: int = 0
    largest_sent: Optional[tuple] = None
    # Payload of the objects dropped, and of them expired; seconds in
    # stalls that ended.
    dropped_payload: int = 0
    expired_payload: int = 0
    stall_time: float = 0.0
    # Subgroup streams opened to it, and reset.
    streams_opened: int = 0
    streams_reset: int = 0
    # The track's publisher priority, None for several or with datagrams;
    # whether any of its objects arrived as datagrams, and any group on
    # several subgroup streams.
    publisher_priority: Optional[int] = None
    datagrams: bool = False
    subgroups: bool = False
    # Its `.session/analytics` set id and fixed members.
    fixed: Optional[tuple] = None


class TrackRec(NamedTuple):
    """One track; its downstreams are subs[first:first + subscribers]."""
    key: tuple = ()
    ident: int = 0                  # id(track): a new one starts over
    # (namespace, name) as status.json and as reports write them.
    names: tuple = ("", "", [], "")
    created: float = 0.0
    bytes_in: int = 0
    bytes_out: int = 0
    objects_in: int = 0
    objects_out: int = 0
    groups_in: int = 0
    drops: int = 0
    shed_bytes: int = 0             # ended lanes' included
    lost: int = 0                   # objects dropped or expired, likewise
    dropped_done: int = 0
    expired_done: int = 0
    # Payload of the objects ended lanes dropped, and of them expired.
    dropped_payload_done: int = 0
    expired_payload_done: int = 0
    relay_bytes_out: int = 0        # payload sent to other relays
    groups_seen: int = 0            # distinct groups received
    groups_done: int = 0            # received from Object 0 to their end
    resets_in: int = 0              # upstream streams reset
    duplicates: int = 0             # copies of objects taken
    repairs: int = 0                # gap FETCHes after a failover
    streamed: bool = False          # objects arrived on subgroup streams
    datagrams: bool = False         # and as datagrams
    cache_payload: int = 0
    stalled: int = 0                # lanes in a delivery stall
    first: int = 0
    subscribers: int = 0
    forwarding: int = 0
    owner: Optional[int] = None     # sid of the session objects arrive on
    fabric_fed: bool = False
    feed_sid: Optional[int] = None  # the request feeding it
    feed_rid: Optional[int] = None
    finished: bool = False
    held: bool = False
    paused: bool = False
    active: bool = False
    # Read for status.json only.
    peak: int = 0
    fetches: int = 0
    fetch_cache_bytes: int = 0
    fetch_upstream_bytes: int = 0
    largest: Optional[tuple] = None
    cache_groups: int = 0
    cache_seconds: float = 0.0
    cache_bytes: int = 0
    feeds: tuple = ()               # FEED_KEYS rows


class NsRec(NamedTuple):
    """A namespace on the dashboard: announced, or carrying a track."""
    ns: tuple = ()
    text: str = ""
    holders: tuple = ()             # sids of its live announcers, in order
    format: Optional[str] = None


class LinkRec(NamedTuple):
    """An --upstream (`ref` its 1-based index) or a moq-fabric session
    (`ref` its fabric session)."""
    kind: str = "upstream"
    ref: Any = None
    n: Optional[int] = None
    state: Optional[str] = None
    rtt: Optional[float] = None     # seconds
    # Payload sent over it, and received (--upstream only).
    bytes_sent: int = 0
    bytes_received: Optional[int] = None


class RelayRec(NamedTuple):
    lane_bytes: int = 0
    fetches: int = 0
    fetch_cache_bytes: int = 0
    fetch_upstream_bytes: int = 0
    cache_efficiency: Optional[float] = None
    cache_bytes: int = 0
    cache_evictions: int = 0
    cache_truncations: int = 0
    admission_open: bool = True
    admission_refused: int = 0
    # Objects, status objects aside, served from the cache (FETCH, fill,
    # replay), and from upstream.
    cache_hits: int = 0
    cache_misses: int = 0


class HealthRec(NamedTuple):
    """The load guard's inputs: running totals, and shares over the time
    since the previous sample."""
    t: float = 0.0
    thread_cpu: float = 0.0
    process_cpu: float = 0.0
    main_cpu: Optional[float] = None
    proc_cpu: Optional[float] = None
    host_busy: Optional[int] = None     # jiffies
    host_total: Optional[int] = None
    host_cpu: Optional[float] = None
    late_checks: Optional[int] = None
    late_us: Optional[int] = None
    send_late_ms: Optional[float] = None
    lag_p99_ms: Optional[float] = None  # over ANALYTICS_WINDOW_S
    lag_max_ms: Optional[float] = None
    # Since the start; None when not known.
    objects_sent: Optional[int] = None
    objects_dropped: Optional[int] = None
    bytes_delivered: Optional[int] = None
    bytes_shed: Optional[int] = None
    stalled: Optional[float] = None     # share of subscriptions stalled
    dropped_share: Optional[float] = None
    shed_share: Optional[float] = None


class Sample:
    """One tick's records."""

    __slots__ = ("seq", "t", "wall", "sessions", "tracks", "subs", "held",
                 "index", "by_session", "fed", "spaces", "links", "gone",
                 "ended", "relay", "health", "fabric_queued")

    def __init__(self, t: float = 0.0, wall: float = 0.0) -> None:
        self.seq = 0
        self.t = t
        self.wall = wall
        self.sessions: Dict[int, SessionRec] = {}
        self.tracks: Dict[tuple, TrackRec] = {}
        self.subs: List[DownRec] = []
        # sid -> downstreams on every track, the watchdog's included.
        self.held: Dict[int, int] = {}
        # (sid, request ID) -> downstream.
        self.index: Dict[Tuple[int, int], DownRec] = {}
        # sid -> its downstreams in its own order, for sessions served
        # `.session/analytics`.
        self.by_session: Dict[int, List[DownRec]] = {}
        # sid -> the tracks fed by its requests, for those sessions.
        self.fed: Dict[int, List[TrackRec]] = {}
        self.spaces: List[NsRec] = []
        self.links: List[LinkRec] = []
        # ident -> a track gone from the table that still lives.
        self.gone: Dict[int, TrackRec] = {}
        # sid -> the final record of a session closed since the previous
        # sample.
        self.ended: Dict[int, SessionRec] = {}
        self.relay = RelayRec()
        self.health = HealthRec()
        # Payload queued toward moq-fabric sessions; None past a lane's
        # scan limit or not read.
        self.fabric_queued: Optional[int] = 0


class _Want(NamedTuple):
    paths: bool        # path figures and track detail (status.json)
    reports: bool      # index, feeds, gone tracks, links (Metric Reports)
    analytics: bool    # per-session lists and fixed members
    queued: bool       # queued payload and sent counts per subscription
    guard: bool        # each session's bytes noted for --guard


_ALL = _Want(True, True, True, True, True)


def _ns_str(ns) -> str:
    return "/".join(p.decode(errors="replace") for p in ns)


def names_of(key) -> tuple:
    """A track's (namespace, name) as status.json writes them, then as its
    reports do."""
    ns, name = key
    text = (name.decode(errors="replace") if isinstance(name, bytes)
            else str(name))
    return (_ns_str(ns), text,
            [f.decode("utf-8", "backslashreplace") for f in ns],
            name.decode("utf-8", "backslashreplace")
            if isinstance(name, bytes) else str(name))


def _share(num: float, den: float) -> Optional[float]:
    return max(0.0, num) / den if den > 0 else None


class RelaySampler:
    """Samples `relay`, the relay's module. `clock`, `cpu` and
    `process_cpu` time the health record."""

    def __init__(self, relay: Any, clock: Callable[[], float] = time.monotonic,
                 cpu: Callable[[], float] = time.thread_time,
                 process_cpu: Callable[[], float] = time.process_time
                 ) -> None:
        self.relay = relay
        self.clock = clock
        self.cpu = cpu
        self.process_cpu = process_cpu
        self.latest: Optional[Sample] = None
        self.seq = 0
        # run() loops driving ticks, on _loop.
        self.running = 0
        self._loop: Any = None
        # The LoopLag the health record reads; the relay's when None.
        self.lag: Any = None
        self._names: Dict[tuple, tuple] = {}
        # Tracks walked last tick, and those gone since: ident -> (weak
        # reference, key[, when it went]).
        self._seen: Dict[int, Any] = {}
        self._gone: Dict[int, tuple] = {}
        # ident -> (bytes out, objects out, lost, shed bytes, bytes in)
        # last tick.
        self._prev: Dict[int, tuple] = {}
        # Relay-link key -> payload received over it, by the tracks it fed
        # from tick to tick; and this tick's payload sent over it by lanes
        # still running.
        self._link_rx: Dict[Any, int] = {}
        self._link_tx: Dict[Any, int] = {}
        # Objects sent, dropped or expired, bytes delivered and shed.
        self._totals = [0, 0, 0, 0]
        # sid -> (bytes sent, received) at the last path read, for --guard.
        self._bytes: Dict[int, tuple] = {}
        self._health: Optional[HealthRec] = None
        # Final records for the next sample, by sid.
        self._ended: Dict[int, SessionRec] = {}
        # Awaited with each sample run() takes, after `after`.
        self.hooks: List[Callable[[Sample], Awaitable[None]]] = []

    # -- taking a sample ------------------------------------------------

    def live(self) -> Optional[Sample]:
        """The latest sample while run() drives ticks on this loop."""
        if not self.running or self.latest is None:
            return None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        return self.latest if loop is self._loop else None

    def current(self, full: bool = True) -> Sample:
        """The live sample, else one taken now."""
        return self.live() or self.take(full=full)

    def take(self, now: Optional[float] = None, wall: Optional[float] = None,
             full: bool = True) -> Sample:
        """A sample at once, unsliced; `full` reads everything, else what
        the relay's outputs use."""
        want = _ALL if full else self._want()
        s = self._begin(now, wall)
        for _ in self._walk(s, want):
            pass
        return self._finish(s, want)

    async def tick(self, now: Optional[float] = None,
                   wall: Optional[float] = None, full: bool = False) -> Sample:
        """A sample, letting the loop in every SLICE_S."""
        want = _ALL if full else self._want()
        if want.paths:
            await refresh_path_stats(self._path_sessions())
        s = self._begin(now, wall)
        clock = time.monotonic
        until = clock() + SLICE_S
        for _ in self._walk(s, want):
            if clock() >= until:
                await asyncio.sleep(0)
                until = clock() + SLICE_S
        return self._finish(s, want)

    def _path_sessions(self) -> Iterator[Any]:
        """The sessions whose path figures a sample reads."""
        R = self.relay
        for info in list(R._sessions.values()):
            sess = info["session"]
            if R._session_live(sess) and not R._internal_session(info):
                yield sess
        for x in list(R._upstreams):
            if R._session_live(x):
                yield x

    async def run(self, after: Optional[Callable] = None) -> None:
        """Tick every STATUS_INTERVAL_S, awaiting after(sample), then each
        of `hooks`, with each sample."""
        self._loop = asyncio.get_running_loop()
        self.running += 1
        try:
            while True:
                try:
                    sample = await self.tick()
                    if after is not None:
                        await after(sample)
                    for hook in self.hooks:
                        await hook(sample)
                except Exception:
                    logger.warning("RELAY: telemetry sample failed",
                                   exc_info=True)
                await asyncio.sleep(self.relay.STATUS_INTERVAL_S)
        finally:
            self.running -= 1

    def _want(self) -> _Want:
        R = self.relay
        events = R._events
        reports = events is not None and events.reports is not None
        analytics = bool(R._session_analytics)
        records = R._records is not None
        status = R._status is not None
        return _Want(status or records, reports or records, analytics,
                     reports or analytics or records, status)

    def _begin(self, now, wall) -> Sample:
        self._link_tx = {}
        return Sample(self.clock() if now is None else now,
                      time.time() if wall is None else wall)

    # -- records --------------------------------------------------------

    def _session(self, sess, info, listed: bool, paths: bool,
                 end: tuple = _LIVE) -> SessionRec:
        R = self.relay
        sid = id(sess)
        names = None if info is None else info.get("names")
        if names is None:
            addr = R._addr_of(sess)
            draft = R._draft(sess)
            names = (R._transport(sess), draft,
                     R.relay_status.display_addr(addr))
            if info is not None and addr and draft is not None:
                info["names"] = names
        path = (tuple(map(R._path_quality(sess).get, PATH_KEYS)) if paths
                else _NO_PATH)
        reports = R._client_reports
        drops = _NO_DROPS if reports is None else reports.drops(sess)
        return _new(SessionRec, (
            sid, None if info is None else info["id"],
            R._report_session_id(sess), listed,
            None if info is None else info["since"], *names,
            getattr(sess, "session_uid", None), R._relay_peer(sess),
            R._session_namespaces(sess), R._subscribing[sid],
            R._dgram_drops.get(sid, 0), *drops, *end, *path))

    def session_ended(self, sess: Any, code: Optional[int],
                      reason: Optional[str]) -> None:
        """At `sess`'s first close, its final record for the next sample:
        `code` and `reason` as its SESSION_END event has them, and path
        figures as last read if the connection has none left. Nothing for
        a session the relay does not list or the watchdog's."""
        R = self.relay
        info = R._sessions.get(id(sess))
        if info is None or R._internal_session(info):
            return
        rec = self._session(sess, info, True, True, (True, code, reason))
        last = (None if self.latest is None
                else self.latest.sessions.get(id(sess)))
        if last is not None and all(v is None for v in rec[_PATH_AT:]):
            # The connection closed first: its figures as last read.
            rec = _new(SessionRec, (*rec[:_PATH_AT], *last[_PATH_AT:]))
        self._ended[id(sess)] = rec

    def _met(self, s: Sample, sess, paths: bool) -> SessionRec:
        """`sess`'s record in `s`, made if the walk had not met it."""
        rec = s.sessions.get(id(sess))
        if rec is None:
            rec = s.sessions[id(sess)] = self._session(
                sess, self.relay._sessions.get(id(sess)), False, paths)
        return rec

    def _fixed(self, d, key, n: int) -> tuple:
        ns, name = self.relay._text_name(key)
        members = {"namespace": ns, "trackName": name,
                   "sessionId": f"session:{n}", "requestId": d.request_id}
        d.report_fixed = fixed = (
            f"subscription:{n}:{d.request_id}",
            {k: v for k, v in members.items() if v is not None})
        return fixed

    def down(self, d, t, key, n: Optional[int], fixed_n: Optional[int] = None,
             queued: bool = True, now: Optional[float] = None) -> DownRec:
        """A downstream's record: `t` its track or None, `n` its session's
        number; `fixed_n` makes its `.session/analytics` members if it has
        none."""
        fixed = d.report_fixed
        if fixed is None and fixed_n is not None:
            fixed = self._fixed(d, key, fixed_n)
        if queued:
            sent = (t.sent(d) if t is not None
                    else (d.objects_sent, d.bytes_sent))
        else:
            sent = (0, 0)
        opened, resets = 0, d.streams_reset
        prio, dgrams, several = None, False, False
        if t is not None:
            opened = max(0, t._sent_streams.get(id(d.session), 0)
                         - d.streams_before - d.fill_streams)
            dgrams, several = t._datagrams, t._subgroups
            if not dgrams and t._prio_in != -1:
                prio = t._prio_in
        lane = d.lane
        if lane is None:
            return _new(DownRec, (
                key, id(d.session), n, d.request_id, d.forward, d.priority,
                d.group_order, False, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
                0 if queued else None, sent[0], sent[1], d.objects_sent,
                d.bytes_sent, d.largest_sent, 0, 0, 0.0, opened, resets,
                prio, dgrams, several, fixed))
        return _new(DownRec, (
            key, id(d.session), n, d.request_id, d.forward, d.priority,
            d.group_order, True, lane.bytes, lane.replay_bytes,
            lane.tx_bytes, lane.objects, lane.shed, lane.sheds, lane.expired,
            lane.stalls,
            lane.stalled_s(time.monotonic() if now is None else now),
            lane.shed_bytes,
            self.relay._queued_payload(lane) if queued else None, sent[0],
            sent[1], d.objects_sent, d.bytes_sent, d.largest_sent,
            lane.dropped_payload, lane.expired_payload, lane.stall_time,
            opened, resets, prio, dgrams, several, fixed))

    def _track(self, s: Sample, t, key, names, first: int, count: int,
               forwarding: int, want: _Want, now: float,
               gone: bool = False) -> TrackRec:
        R = self.relay
        shed, lost, stalled = t._shed_done, t._dropped_done, 0
        relay_out = t._relay_out_done
        link_tx = self._link_tx
        for ln in t._lanes:
            shed += ln.shed_bytes
            lost += ln.shed + ln.expired
            if ln.stalled_s(now):
                stalled += 1
            if ln.link is not None and ln.d is not None:
                b = t.sent(ln.d)[1]
                relay_out += b
                link_tx[ln.link] = link_tx.get(ln.link, 0) + b
                if ln.link[0] == "fabric":
                    q = R._queued_payload(ln) if want.queued else None
                    s.fabric_queued = (None if q is None
                                       or s.fabric_queued is None
                                       else s.fabric_queued + q)
        owner = R._track_owner(t)
        osid = None
        if owner is not None:
            osid = self._met(s, owner, want.paths).sid
            link = None if gone else R._link_of(owner)
            if link is not None:
                p = self._prev.get(id(t))
                self._link_rx[link] = (self._link_rx.get(link, 0)
                                       + t._bytes_in - (p[4] if p else 0))
        fed = feed_sid = feed_rid = None
        if want.reports or want.analytics:
            fed = R._fabric_fed(t)
            feed = R._upstream_request(t)
            if feed is not None:
                feed_sid, feed_rid = id(feed[0]), feed[1]
        if want.paths:
            fetched = t._fetch_bytes
            detail = (t._peak_subs, t._fetches, fetched["cache"],
                      fetched["upstream"], t.largest, len(t._cache.groups()),
                      t.cache_span_s(), t._cache_bytes,
                      tuple(tuple(r[k] for k in FEED_KEYS)
                            for r in R._feed_rows(t)))
        else:
            detail = (0, 0, 0, 0, t.largest, 0, 0.0, 0, ())
        return _new(TrackRec, (
            key, id(t), names, t.created, t._bytes_in, t._bytes_out,
            t._objects_in, t._objects_out, t._groups_in, t._drops, shed, lost,
            t._dropped_done, t._expired_done, t._dropped_payload_done,
            t._expired_payload_done, relay_out, t._groups_seen,
            t._groups_done, t._resets_in, t._copies_done + t.merge.copies,
            t._repairs, t._streamed, t._datagrams, t._cache.payload, stalled,
            first, count, forwarding, osid, bool(fed), feed_sid, feed_rid,
            t.finished, t.pending_publish is not None, t.paused, t.active,
            *detail))

    # -- the walk -------------------------------------------------------

    def _walk(self, s: Sample, want: _Want):
        """Fill `s`, yielding at each step where the loop may run."""
        R = self.relay
        paths = want.paths
        sessions = s.sessions
        served = []
        # sid -> N of its `.session/analytics` set ids.
        served_n: Dict[int, Any] = {}
        for info in list(R._sessions.values()):
            sess = info["session"]
            if R._session_live(sess) and not R._internal_session(info):
                sessions[id(sess)] = self._session(sess, info, True, paths)
                track = (getattr(sess, "_analytics_track", None)
                         if want.analytics else None)
                if track is not None:
                    served.append(sess)
                    served_n[id(sess)] = track.n
            yield
        held, subs = s.held, s.subs
        index = s.index if want.reports else None
        by_obj: Optional[dict] = {} if served else None
        queued = want.queued
        names, known = {}, self._names
        seen: Optional[dict] = {} if want.reports else None
        for key, t in list(R._tracks.items()):
            downs = list(t.downstream)
            if R._internal_ns(key[0]):
                for d in downs:
                    sid = id(d.session)
                    held[sid] = held.get(sid, 0) + 1
                continue
            now = time.monotonic()
            first, forwarding = len(subs), 0
            for i, d in enumerate(downs):
                sess = d.session
                sid = id(sess)
                held[sid] = held.get(sid, 0) + 1
                srec = sessions.get(sid) or self._met(s, sess, paths)
                rec = self.down(d, t, key, srec.n, served_n.get(sid),
                                queued, now)
                if rec.forward:
                    forwarding += 1
                subs.append(rec)
                if index is not None:
                    index[(sid, rec.request_id)] = rec
                if by_obj is not None:
                    by_obj[id(d)] = rec
                if i & 63 == 63:
                    yield
            nm = names[key] = known.get(key) or names_of(key)
            rec = s.tracks[key] = self._track(s, t, key, nm, first,
                                              len(downs), forwarding, want,
                                              now)
            if rec.feed_sid in served_n:
                s.fed.setdefault(rec.feed_sid, []).append(rec)
            if seen is not None:
                seen[id(t)] = (weakref.ref(t), key)
            yield
        self._names = names
        for sess in served:
            srec = sessions[id(sess)]
            own = []
            for d in list(sess._prio_holders or ()):
                if d.__class__ is not R._Downstream:
                    continue
                rec = by_obj.get(id(d))
                if rec is None:
                    rec = self.down(d, R._tracks.get(d.key), d.key, srec.n,
                                    served_n[id(sess)])
                own.append(rec)
            s.by_session[id(sess)] = own
            yield
        for ns in R._status_namespaces():
            holders = tuple(self._met(s, a, paths).sid
                            for a in list(R._announced.get(ns, ()))
                            if R._session_live(a))
            s.spaces.append(_new(NsRec, (ns, _ns_str(ns), holders,
                                         R._catalogs.get(ns))))
        yield
        if seen is not None:
            self._gone_tracks(s, seen, want)
            s.links = self._links()
            self._seen = seen
        budget = R._budget
        fetched = R._fetch_bytes
        cap = R.MAX_SUBSCRIBERS
        admits = (not cap or len({d.sid for d in subs}.union(R._subscribing))
                  < cap)
        objects = R._fetch_objects
        s.relay = _new(RelayRec, (
            R._lane_bytes, R._fetch_count, fetched["cache"],
            fetched["upstream"], R._cache_efficiency(), budget.bytes,
            budget.evictions, budget.truncations, admits,
            R._admission_refused, objects["cache"] + R._replayed,
            objects["upstream"]))

    def _links(self) -> List[LinkRec]:
        """After the tracks' walk, which counts their payload by link."""
        R = self.relay
        out = []
        done, tx = R._link_out_done, self._link_tx
        for k, url in enumerate(R._upstream_urls, 1):
            live = [x for x in R._upstreams
                    if R._upstream_url.get(id(x)) == url
                    and R._session_live(x)]
            x = live[-1] if live else None
            n = rtt = None
            if x is not None:
                n = R._report_session_id(x)
                pq = x._path_stats()
                if pq.get("rtt_sample"):
                    rtt = pq["rtt"] / 1e6
            key = ("upstream", k)
            out.append(_new(LinkRec, (
                "upstream", k, n,
                "connected" if x is not None else "down", rtt,
                done.get(key, 0) + tx.get(key, 0),
                self._link_rx.get(key, 0))))
        if R._fabric is not None:
            for row in R._fabric.node.peer_table():
                if row["session"] is None:
                    continue
                srtt = row["srtt_us"]
                key = ("fabric", row["session"])
                out.append(_new(LinkRec, (
                    "fabric", row["session"], None,
                    row["status"] if row["status"] in (
                        "connecting", "connected") else None,
                    srtt / 1e6 if srtt else None,
                    done.get(key, 0) + tx.get(key, 0), None)))
        return out

    def _gone_tracks(self, s: Sample, seen: dict, want: _Want) -> None:
        """Read each track gone from the table while it lives."""
        gone = self._gone
        want = want._replace(paths=False)
        for ident, (ref, key) in self._seen.items():
            if ident not in seen and ident not in gone:
                gone[ident] = (ref, key, s.t)
        for ident, (ref, key, since) in list(gone.items()):
            t = ref()
            if t is None or ident in seen or s.t - since > GONE_KEEP_S:
                del gone[ident]
                continue
            s.gone[ident] = self._track(s, t, key, names_of(key), len(s.subs),
                                        0, 0, want, time.monotonic(), True)

    # -- the health record ----------------------------------------------

    def _finish(self, s: Sample, want: _Want) -> Sample:
        R = self.relay
        prev, cur = self._prev, {}
        tot = self._totals
        stalled = subscriptions = 0
        zero = (0, 0, 0, 0)
        for rec in s.tracks.values():
            p = prev.get(rec.ident, zero)
            cur[rec.ident] = (rec.bytes_out, rec.objects_out, rec.lost,
                              rec.shed_bytes, rec.bytes_in)
            tot[0] += rec.objects_out - p[1]
            tot[1] += rec.lost - p[2]
            tot[2] += rec.bytes_out - p[0]
            tot[3] += rec.shed_bytes - p[3]
            stalled += rec.stalled
            subscriptions += rec.subscribers
        self._prev = cur
        if want.guard and R._guard is not None:
            self._note_bytes(s)
        status = R._status
        host = (R.relay_status.cpu_jiffies() if status is None
                else status.host.cpu_jiffies())
        late = R._late_totals(R._listeners)
        lag = self.lag if self.lag is not None else R._loop_lag
        p99 = top = None
        if lag is not None:
            n = max(1, round(R.ANALYTICS_WINDOW_S / lag.interval))
            recent = list(itertools.islice(reversed(lag.samples), n))
            if recent:
                p99 = round(R.relay_status.percentile(recent, 99) * 1000, 2)
                top = round(max(recent) * 1000, 2)
        t, cpu, proc = self.clock(), self.cpu(), self.process_cpu()
        h = self._health
        busy, total = host if host is not None else (None, None)
        checks, late_us = late if late is not None else (None, None)
        main_share = proc_share = host_share = late_ms = None
        dropped_share = shed_share = None
        if h is not None:
            if t > h.t:
                main_share = _share(cpu - h.thread_cpu, t - h.t)
                proc_share = _share(proc - h.process_cpu, t - h.t)
            if busy is not None and h.host_busy is not None:
                host_share = _share(busy - h.host_busy, total - h.host_total)
            if checks is not None and h.late_checks is not None:
                late_ms = _share((late_us - h.late_us) / 1000,
                                 checks - h.late_checks)
            sent = tot[0] - h.objects_sent
            dropped = tot[1] - h.objects_dropped
            dropped_share = _share(dropped, sent + dropped)
            shed = tot[3] - h.bytes_shed
            shed_share = _share(shed, tot[2] - h.bytes_delivered + shed)
        s.health = self._health = _new(HealthRec, (
            t, cpu, proc, main_share, proc_share, busy, total, host_share,
            checks, late_us, late_ms, p99, top, tot[0], tot[1], tot[2],
            tot[3], stalled / subscriptions if subscriptions else None,
            dropped_share, shed_share))
        if self._ended:
            s.ended, self._ended = self._ended, {}
        self.seq += 1
        s.seq = self.seq
        self.latest = s
        return s

    def _note_bytes(self, s: Sample) -> None:
        """--guard: each listed session's bytes since the last path read."""
        R = self.relay
        note = R._guard.note_bytes
        last, cur = self._bytes, {}
        for rec in s.sessions.values():
            info = R._sessions.get(rec.sid) if rec.listed else None
            if info is None:
                continue
            now = cur[rec.sid] = (rec.bytes_sent or 0,
                                  rec.bytes_received or 0)
            was = last.get(rec.sid)
            if was is None:
                note(info["session"], *now)
            else:
                note(info["session"], max(0, now[0] - was[0]),
                     max(0, now[1] - was[1]))
        self._bytes = cur
