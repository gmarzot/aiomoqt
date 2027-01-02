"""Session-level metrics track (experimental).

Each end of a session can serve its own view of that session on a track
in the reserved `.session` namespace (d22 §6.5, §2.4.3, §16.10; d18
§3.2.1-2): the implementation manages it, applications cannot publish
under `.session`, and relays do not forward it. No `.session` names are
registered yet, so the name below is provisional.

One object per group, one group per second, at publisher priority 255,
while the peer is subscribed; nothing is sent, and nothing is scheduled,
otherwise. The payload is compact JSON (SNAPSHOT_FIELDS, then the app
hook's keys). A field whose source reports nothing is left out.

The session-level tracks of one peer object, server or client, share one
ReportScheduler: one task sends every report as it falls due.
"""
import asyncio
import heapq
import itertools
import json
import math
import time
import weakref
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from .track import PublishedTrack
from .utils.logger import get_logger

logger = get_logger(__name__)

FullTrackName = Tuple[Tuple[bytes, ...], bytes]

# The namespace of session-level tracks.
SESSION_NAMESPACE: Tuple[bytes, ...] = (b".session",)
# Provisional Full Track Name.
METRICS_NAME: FullTrackName = (SESSION_NAMESPACE, b"metrics")

INTERVAL_S = 1.0
PRIORITY = 255

# (snapshot field, aiopquic path_quality key)
_PATH_FIELDS = (
    ("rtt_us", "rtt"),
    ("rtt_min_us", "rtt_min"),
    ("rtt_var_us", "rtt_variant"),
    ("cwnd_bytes", "cwin"),
    ("bytes_in_flight", "bytes_in_transit"),
    ("send_mtu", "send_mtu"),
)
_PATH_COUNTERS = (
    ("packets_sent", "sent"),
    ("packets_lost", "lost"),
    ("timer_losses", "timer_losses"),
    ("spurious_losses", "spurious_losses"),
    ("bytes_sent", "bytes_sent"),
    ("bytes_received", "bytes_received"),
)
_SEND_COUNTERS = ("objects_sent", "objects_shed", "objects_expired",
                  "streams_expired")

# The session's own fields, in payload order.
SNAPSHOT_FIELDS = (
    "t_ms", "draft", "transport",
    *(f for f, _ in _PATH_FIELDS),
    "pacing_rate_bps", "send_rate_bps", "recv_rate_bps",
    *(f for f, _ in _PATH_COUNTERS),
    *_SEND_COUNTERS,
)


def _name_str(full_name: FullTrackName = METRICS_NAME) -> Tuple[str, str]:
    ns, name = full_name
    return "/".join(f.decode() for f in ns), name.decode()


def _subscriptions(session):
    """The publisher-side subscriptions `session` holds: those its
    requests are bound to and those of the tracks attached to it, the
    session-level tracks excluded."""
    own = (session._metrics_track, session._analytics_track)
    subs = {}
    for entry in list(session._requests.values()):
        if entry.sub is not None and entry.track not in own:
            subs[id(entry.sub)] = entry.sub
    for track in list(session._published_tracks.values()):
        for sub in getattr(track, "_subs", ()):
            if sub.session is session:
                subs[id(sub)] = sub
    return subs.values()


def send_counters(session) -> Dict[str, int]:
    """Objects sent, shed and expired and subgroup streams expired over
    the deliveries of the tracks `session` serves; empty when none has
    one."""
    out = dict.fromkeys(_SEND_COUNTERS, 0)
    seen = False
    for sub in _subscriptions(session):
        d = sub.delivery
        if d is None:
            continue
        seen = True
        out["objects_sent"] += d.objects_sent
        lane = d.lane
        if lane is not None:
            out["objects_shed"] += lane.shed
            out["objects_expired"] += lane.expired
        timer = d._subgroups
        if timer is not None:
            out["streams_expired"] += timer.expired
    return out if seen else {}


class _Rates:
    """Byte counters at the previous sample, for rates over the interval."""

    __slots__ = ("t", "sent", "received")

    def __init__(self):
        self.t: Optional[float] = None
        self.sent: Optional[int] = None
        self.received: Optional[int] = None


def snapshot(session, rates: _Rates,
             source: Optional[Callable[[], Dict[str, Any]]] = None
             ) -> Dict[str, Any]:
    """This end's view of `session`. `rates` holds the previous sample of
    the caller's series; `source` adds app keys that do not collide."""
    pq = session._path_stats()
    snap: Dict[str, Any] = {
        "t_ms": int(time.time() * 1000),
        "draft": session.negotiated_draft,
        "transport": "webtransport" if session._is_wt else "quic",
    }
    for field, key in _PATH_FIELDS:
        if pq.get(key) is not None:
            snap[field] = int(pq[key])
    if pq.get("pacing_rate") is not None:
        snap["pacing_rate_bps"] = int(pq["pacing_rate"]) * 8
    now = time.monotonic()
    sent, received = pq.get("bytes_sent"), pq.get("bytes_received")
    dt = None if rates.t is None else now - rates.t
    if dt:
        if sent is not None and rates.sent is not None:
            snap["send_rate_bps"] = int((sent - rates.sent) * 8 / dt)
        if received is not None and rates.received is not None:
            snap["recv_rate_bps"] = int((received - rates.received) * 8 / dt)
    rates.t, rates.sent, rates.received = now, sent, received
    for field, key in _PATH_COUNTERS:
        if pq.get(key) is not None:
            snap[field] = int(pq[key])
    snap.update(send_counters(session))
    if source is not None:
        try:
            app = source()
        except Exception:
            logger.debug("ANALYTICS: session metrics source raised", exc_info=True)
            app = None
        if isinstance(app, dict):
            for k, v in app.items():
                snap.setdefault(k, v)
    return snap


# aiopquic's worker answers a snapshot request within a loop turn or two;
# a reader waits no longer than this for it.
PATH_REFRESH_S = 0.02
# Sessions asked at once: the requests share aiopquic's TX event ring.
PATH_REFRESH_BATCH = 128


async def refresh_path_stats(sessions: Iterable[Any],
                             bound: float = PATH_REFRESH_S
                             ) -> Dict[int, Dict[str, Any]]:
    """Ask aiopquic for a new path snapshot of each session and wait, at
    most `bound` s a batch, until it replaces the one held; a session
    whose snapshot does not come keeps the one held. Returns id(session)
    -> the newest snapshot read."""
    fresh: Dict[int, Dict[str, Any]] = {}
    batch: List[Any] = []
    for s in sessions:
        batch.append(s)
        if len(batch) == PATH_REFRESH_BATCH:
            await _refresh_batch(batch, bound, fresh)
            batch = []
    if batch:
        await _refresh_batch(batch, bound, fresh)
    return fresh


# id(session) -> the one-session poll in flight, which its callers share.
_polls: Dict[int, "asyncio.Future"] = {}


async def refresh_path(session: Any) -> Optional[Dict[str, Any]]:
    """refresh_path_stats() for one session, its snapshot or None;
    callers at the same time share one poll."""
    key = id(session)
    poll = _polls.get(key)
    if poll is None:
        poll = _polls[key] = asyncio.ensure_future(
            refresh_path_stats((session,)))
        poll.add_done_callback(
            lambda done, k=key: _polls.get(k) is done and _polls.pop(k))
    return (await asyncio.shield(poll)).get(key)


def _read_path(session: Any) -> Optional[Dict[str, Any]]:
    """`session`'s path snapshot; None when reading it fails."""
    try:
        return session._path_stats()
    except Exception:
        return None


async def _refresh_batch(batch: List[Any], bound: float,
                         fresh: Dict[int, Dict[str, Any]]) -> None:
    # path_quality() returns the snapshot held and asks for a new one.
    held = []
    for s in batch:
        pq = _read_path(s)
        if pq is not None:
            fresh[id(s)] = pq
            held.append((s, pq.get("time_us")))
    loop = asyncio.get_running_loop()
    end = loop.time() + bound
    wait = 0.0005
    while held:
        await asyncio.sleep(wait)
        left = []
        for s, at in held:
            pq = _read_path(s) or {}
            t = pq.get("time_us")
            if t is not None and t != at:
                fresh[id(s)] = pq
            elif pq or at is None:
                left.append((s, at))
        held = left
        if loop.time() >= end:
            return
        wait = min(2 * wait, 0.004)


def _wake(fut) -> None:
    if not fut.done():
        fut.set_result(None)


class ReportScheduler:
    """Sends the due reports of every session-level track of one peer from
    one task: a heap of (due loop time, track) it sleeps on until the
    earliest falls due. An entry a track has since replaced is skipped;
    the task ends when the heap is empty."""

    def __init__(self) -> None:
        self._heap: list = []
        self._seq = itertools.count()
        self._task: Optional[asyncio.Task] = None
        self._loop: Any = None
        self._wake: Optional[asyncio.Future] = None
        self._wake_at = math.inf

    @classmethod
    def of(cls, peer) -> "ReportScheduler":
        """The scheduler of `peer`, made on first use."""
        sched = getattr(peer, "_report_scheduler", None)
        if sched is None:
            sched = cls()
            if peer is not None:
                peer._report_scheduler = sched
        return sched

    def add(self, track: "MetricsTrack", due: float) -> None:
        """Send `track`'s next report at loop time `due`."""
        loop = asyncio.get_running_loop()
        if loop is not self._loop:
            self._loop, self._heap, self._task = loop, [], None
            self._wake, self._wake_at = None, math.inf
        heapq.heappush(self._heap, (due, next(self._seq), weakref.ref(track),
                                    track._report_epoch))
        if self._task is None or self._task.done():
            self._task = loop.create_task(self._run())
        elif self._wake is not None and due < self._wake_at:
            _wake(self._wake)

    async def _run(self) -> None:
        loop, heap = self._loop, self._heap
        while heap:
            due = heap[0][0]
            if due > loop.time():
                wake = self._wake = loop.create_future()
                self._wake_at = due
                timer = loop.call_at(due, _wake, wake)
                try:
                    await wake
                finally:
                    timer.cancel()
                    self._wake, self._wake_at = None, math.inf
                continue
            _, _, ref, epoch = heapq.heappop(heap)
            track = ref()
            if track is not None and track._report_epoch == epoch:
                await track._report_due()
            # Not kept alive through the next sleep.
            track = None


class MetricsTrack(PublishedTrack):
    """The session's metrics track, served only to its own peer."""

    full_name = METRICS_NAME
    # Whether a resumed or new subscription waits out the interval since
    # the last object, or is sent one at once.
    paced = False

    def __init__(self, session, interval: float = INTERVAL_S):
        ns, name = _name_str(self.full_name)
        super().__init__(session, namespace=ns, trackname=name,
                         priority=PRIORITY)
        self._quiet = True
        self.interval = interval
        self.ticking = False
        self.sent = 0
        self._due = 0.0
        self._rates = _Rates()
        self._peer = getattr(session, "_session", None)
        # Bumped at each (re)scheduling: older heap entries are stale.
        self._report_epoch = 0
        # While produce() runs: what it awaits, and where reports go.
        self._report_park: Optional[asyncio.Future] = None
        self._report_out: Any = None

    def payload(self) -> bytes:
        session = self._subs[0].session
        snap = snapshot(session, self._rates, session._metrics_source)
        return json.dumps(snap, separators=(",", ":"), default=str).encode()

    def _next_group(self) -> int:
        return self.sent

    def _next_interval(self) -> float:
        return self.interval

    async def _before_report(self) -> None:
        """Runs just before each report is built."""

    def _takes_object(self, out) -> bool:
        """False skips this interval's object."""
        return True

    async def produce(self, out) -> None:
        """Park while the peer's scheduler sends the reports; an error in
        a report ends production with it."""
        self._report_out = out
        self._report_park = asyncio.get_running_loop().create_future()
        self._schedule()
        try:
            await self._report_park
        finally:
            self._report_park = self._report_out = None
            self._report_epoch += 1
            self.ticking = False

    def _schedule(self) -> None:
        """Follow demand: while a peer takes objects the next report is due
        at `_due`, else none is scheduled."""
        if self._report_park is None:
            return
        self._report_epoch += 1
        if not self.producing:
            self.ticking = False
            if not self.paced:
                self._due = 0.0
            return
        self.ticking = True
        ReportScheduler.of(self._peer).add(self, self._due)

    async def _report_due(self) -> None:
        """The scheduler's call at `_due`."""
        try:
            out = self._report_out
            if out is not None and self.producing:
                if self._takes_object(out):
                    await self._before_report()
                    # Asked again: a final report may have gone meanwhile.
                    if self._takes_object(out):
                        payload = self.payload()
                        await self._write_report(out, payload)
                        self.sent += 1
                self._due = (asyncio.get_running_loop().time()
                             + self._next_interval())
            self._schedule()
        except Exception as e:
            park = self._report_park
            if park is not None and not park.done():
                park.set_exception(e)

    async def _write_report(self, out, payload: bytes) -> None:
        """One report, a group of its own."""
        await out.write(self._next_group(), 0, payload,
                        group_start=True, end_of_group=True)

    async def _start_generating(self, session, trigger: str, sub=None):
        await super()._start_generating(session, trigger, sub=sub)
        self._schedule()

    def _stop_producing(self, sub=None) -> None:
        super()._stop_producing(sub)
        self._schedule()

    def close(self) -> None:
        """Stop the reports at session close and let go of the session."""
        self.ticking = False
        self._report_epoch += 1
        prod = self._production
        if prod is not None and not prod.done():
            prod.cancel()
        self._unlink()
