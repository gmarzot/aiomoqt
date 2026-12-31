"""Track statistics — one implementation for every aiomoqt tool.

`TrackStats` serves both consumers that previously had their own copy:

  live snapshots  — `snapshot()` returns per-call DELTAS plus a windowed
                    latency view, for controllers aggregating across
                    worker processes (adaptive_bench, load_sim).
  console reports — `interval_row()` / `summary()` return the cumulative
                    view with reservoir-sampled percentiles, for tools
                    printing a table (sub_bench, loopback_bench).

Both views come from the same counters, so identical traffic reports
identical numbers regardless of which tool observed it.

Receivers get latency and jitter (they need the peer's send timestamp,
resolved by utils.timing from frindell, LOC TIMESTAMP or bench 0x20
properties, and a local receive clock).
Publishers use `SenderStats`, which shares the rate/group accounting but
has no latency view — there is no round trip to measure.

Memory is bounded regardless of run length: latency percentiles come
from fixed-size reservoirs (Algorithm L), never a full history, and
per-group loss state is kept only for groups within KEY_HORIZON of the
newest (KEY_REORDER_SLACK of reorder tolerance); an object older than
that is counted, but not checked for loss.

on_object runs per received object, so its cost shows up directly in
every throughput number the tools report. `minimal=True` reduces it to
integer counters — exact bytes and rates, no latency/jitter/loss — for
measuring a delivery ceiling without the measurement in the way.
`tables=False` keeps every snapshot() figure and drops the work only the
console views read.
"""
import math
import random
import sys
import time
from collections import deque
from typing import Optional

from .format import fmt_bps, fmt_ms, fmt_ms_signed, fmt_rate
from .timing import (
    BENCH_TIMESTAMP as MOQT_TIMESTAMP_EXT, LOC_TIMESCALE, LOC_TIMESTAMP,
    SOURCE_LOC, TimestampMalformed, TrackTiming, capture_time_us,
)
from ..context import canonical_stream_reset
from ..types import ObjectStatus, StreamResetCode

# Per-group state spans at most KEY_HORIZON groups: every
# KEY_PRUNE_EVERY new groups, keys over KEY_REORDER_SLACK behind the
# newest are dropped.
KEY_REORDER_SLACK = 64
KEY_PRUNE_EVERY = 16
KEY_HORIZON = KEY_REORDER_SLACK + KEY_PRUNE_EVERY

__all__ = ['MOQT_TIMESTAMP_EXT', 'LOC_TIMESCALE', 'LOC_TIMESTAMP',
           'SenderStats', 'TrackStats', 'follow_shed', 'send_time_us']


def send_time_us(exts, timing: Optional[TrackTiming] = None,
                 group_id: Optional[int] = None,
                 object_id: Optional[int] = None) -> Optional[int]:
    """Sender wall-clock µs of an object (utils.timing precedence); None
    when it has none or its timing properties are malformed."""
    if ((timing is None or timing.plain) and exts
            and LOC_TIMESCALE not in exts):
        ts = exts.get(LOC_TIMESTAMP)
        if ts is not None:
            return ts
    try:
        return capture_time_us(timing, group_id, object_id, exts)[0]
    except TimestampMalformed:
        return None

# Latency sanity window: reject clock-skew / deframer garbage. Real
# under-load latency can be seconds, so the ceiling is generous; the
# floor allows small negative skew before discarding.
_LAT_MIN_US = -1_000_000
_LAT_MAX_US = 600_000_000

# Statuses of objects that carry data.
_DATA_STATUS = (None, ObjectStatus.NORMAL)

# Marks a latency figure that is negative, so skewed by the clocks.
CLOCK_OFFSET_MARK = "(clock offset)"
# Latency above this is rounding on one clock, not an offset (ms).
CLOCK_OFFSET_MIN_MS = -1.0
# An offset shifts every sample; a wall-clock step shifts only objects in
# flight across it (at most step/interval of them). The offset test reads
# this low percentile, not the minimum, so a step is not an offset.
CLOCK_OFFSET_PCT = 1
_clock_warned = False


def _offset_figure(sorted_lat: list) -> Optional[float]:
    """The CLOCK_OFFSET_PCT latency when it is below CLOCK_OFFSET_MIN_MS,
    else None."""
    if not sorted_lat:
        return None
    v = _pct(sorted_lat, CLOCK_OFFSET_PCT)
    return v if v < CLOCK_OFFSET_MIN_MS else None


def note_clock_offset(lat_ms: float) -> None:
    """Warn once per process that a sender-stamped latency figure came
    out below CLOCK_OFFSET_MIN_MS. The figures are kept: they still compare
    relatively."""
    global _clock_warned
    if lat_ms < CLOCK_OFFSET_MIN_MS and not _clock_warned:
        _clock_warned = True
        print(f"warning: latency < 0: sender and receiver clocks differ by "
              f"at least {-lat_ms:.0f} ms; sync clocks (chrony/NTP) for "
              f"absolute latency", file=sys.stderr, flush=True)


def _pct(sorted_data: list, p: float) -> float:
    if not sorted_data:
        return 0.0
    return sorted_data[min(int(len(sorted_data) * p / 100),
                           len(sorted_data) - 1)]


class _Reservoir:
    """Fixed-size uniform sample (Algorithm L) — unbiased percentiles
    from a stream of unknown length at constant memory.

    Algorithm R draws a random number for every item once full;
    Algorithm L draws a geometric skip and then ignores that many items
    without touching the RNG, so draws fall from O(n) to O(k log(n/k)).
    Same distribution, and on a per-object receive path the RNG was
    costing more than the rest of the accounting.
    """

    def __init__(self, cap: int):
        self.cap = cap
        self.items: list = []
        self.seen = 0
        self._w = 1.0
        self._next = 0      # index (1-based) of the next item to accept

    def _reskip(self, i: int) -> None:
        u = random.random() or 1e-12
        self._w *= math.exp(math.log(u) / self.cap)
        u = random.random() or 1e-12
        # log1p(-w) < 0 and log(u) < 0, so the skip is positive.
        self._next = i + int(math.log(u) / math.log1p(-self._w)) + 1

    def add(self, v: float) -> None:
        self.seen += 1
        i = self.seen
        if len(self.items) < self.cap:
            self.items.append(v)
            if len(self.items) == self.cap:
                self._w = 1.0
                self._reskip(i)
            return
        if i < self._next:
            return
        self.items[int(random.random() * self.cap)] = v
        self._reskip(i)

    def clear(self) -> None:
        self.items = []
        self.seen = 0
        self._w = 1.0
        self._next = 0

    def percentiles(self, *ps) -> tuple:
        s = sorted(self.items)
        return tuple(_pct(s, p) for p in ps)


class SenderStats:
    """Publisher-side accounting: objects, bytes, groups, and the rates
    derived from them. No latency/jitter — a sender has no receive
    clock for the objects it emits."""

    def __init__(self):
        self.start_time = 0.0
        self.total_objects = 0
        self.total_bytes = 0
        self.total_groups = 0
        self._iv_objects = 0
        self._iv_bytes = 0
        self._iv_groups = 0
        self._iv_start = 0.0

    def on_group(self) -> None:
        self.total_groups += 1
        self._iv_groups += 1

    def on_object(self, size_bytes: int) -> None:
        now = time.monotonic()
        if self.start_time == 0.0:
            self.start_time = now
            self._iv_start = now
        self.total_objects += 1
        self.total_bytes += size_bytes
        self._iv_objects += 1
        self._iv_bytes += size_bytes

    @staticmethod
    def header() -> str:
        return (f"  {'Interval':<10}{'Grps':<7}{'GrpRate':<10}{'Objs':<10}"
                f"{'ObjRate':<10}{'Bitrate':<10}")

    def interval_row(self, now: Optional[float] = None) -> str:
        now = now or time.monotonic()
        dt = now - self._iv_start
        if dt <= 0:
            return ""
        elapsed = now - self.start_time
        row = (f"  {f'{elapsed - dt:.0f}-{elapsed:.0f}s':<10}"
               f"{self.total_groups:<7}"
               f"{fmt_rate(self._iv_groups / dt):<10}"
               f"{self.total_objects:<10}"
               f"{fmt_rate(self._iv_objects / dt):<10}"
               f"{fmt_bps(self._iv_bytes * 8 / dt):<10}")
        self._iv_objects = self._iv_bytes = self._iv_groups = 0
        self._iv_start = now
        return row


class TrackStats:
    """Receiver-side accounting: everything SenderStats tracks, plus
    latency, jitter, loss, out-of-order and duplicate detection.

    Loss is stride-aware: objects striped across N parallel subgroups
    arrive with object_id skipping by N, so the stride is learned per
    (group, subgroup) rather than assumed to be 1. Datagrams have no
    subgroup, so they key on group alone.

    group_loss=True also counts objects missing from whole groups, which
    in-stream gaps cannot see (a lost subgroup, a stream's head or tail).
    It assumes a fixed group size, learned as the largest object id + 1,
    and contiguous group ids: a group id skipped over counts as a whole
    group lost (until a late arrival reverses it). A group is settled
    once a group two ahead arrives; the first group (joined mid-way) and
    the newest two are never settled.

    shed=True (with group_loss) counts what a delivery timeout dropped
    apart from loss: whole groups skipped over, and what a group lacks
    once note_shed() says a stream of it was reset with DELIVERY_TIMEOUT.

    A duplicate, an id already received on its subgroup, counts only in
    dups, not in objects, bytes or its group. It is recognized from the
    subgroup's first id, stride and recorded gaps; on a subgroup whose ids
    leave the stride, or whose gaps were too large to record, an older
    repeat counts as out-of-order.
    """

    # Shed counts, and the groups shed (True while skipped whole), set
    # per instance only when shed is counted. _rejoin_gap: the next
    # group-id jump follows a rejoin, so it is lost, not shed.
    total_shed = 0
    groups_shed = 0
    streams_shed = 0
    _shed: Optional[dict] = None
    _rejoin_gap = False

    def __init__(self, window_s: float = 5.0,
                 reservoir: int = 10000,
                 iv_reservoir: int = 16384,
                 windowed: bool = True,
                 tables: bool = True,
                 minimal: bool = False,
                 latency_every: int = 1,
                 group_loss: bool = False,
                 lat_min_us: int = _LAT_MIN_US,
                 shed: bool = False):
        # windowed=False skips the rolling-window upkeep that only
        # snapshot() reads — table-printing consumers (interval_row /
        # summary) never touch it, and this runs per object on the
        # receive callback.
        self.windowed = windowed
        # tables=False skips what only interval_row() and summary() read
        # (reservoirs, latency moments, object times, a clock read per
        # object): for snapshot() consumers.
        self.tables = tables
        # minimal=True: integer counters only. Bytes and rates stay
        # exact; latency, jitter, loss and group counts are not
        # collected and report n/a.
        self.minimal = minimal
        # Sample 1-in-N objects for latency/jitter. Loss needs every
        # object (gaps require contiguity) but latency does not — at
        # 30k obj/s even N=16 leaves ~2k samples/s for a percentile.
        self.latency_every = max(1, int(latency_every))
        self._lat_tick = 0
        # Most negative latency kept (us); lower one to keep a known clock
        # offset that a baseline cancels.
        self.lat_min_us = lat_min_us
        self.window_s = window_s
        self.start_time = 0.0
        self.first_object_time = 0.0
        self.last_object_time = 0.0

        self.total_objects = 0
        self.total_bytes = 0
        self.total_lost = 0
        self.total_ooo = 0
        self.total_dups = 0
        # Group count, and the ids within the key horizon already counted.
        self.total_groups = 0
        self._recent_groups: set = set()
        self._cur_gid = None
        self._newest_gid = -1
        self._key_floor = -1
        self._prune_at = 0

        # Cumulative latency: running moments + bounded reservoir.
        self.lat_count = 0
        self.lat_sum = 0.0
        self.lat_sum_sq = 0.0
        self.lat_min = float('inf')
        self.lat_max = float('-inf')
        self._lat_res = _Reservoir(reservoir)
        self._iv_lat_res = _Reservoir(iv_reservoir)

        # Rolling window for snapshot() latency percentiles: sample times
        # and latencies (ms), kept apart so snapshot() sorts no tuples.
        self._win_t: deque = deque()
        self._win_v: deque = deque()
        self._win_stride = 1
        self._win_n = 0

        # RFC 3550 interarrival jitter (skew-immune: difference of
        # differences, so a constant clock offset cancels).
        self.jitter = 0.0
        self._last_recv_us = 0
        self._last_send_us = 0

        # Datagram delivery has no subgroup stream, so a "group" is not
        # something we observe opening — it is inferred from group_ids
        # that happen to arrive. Under loss (expected for datagrams) a
        # fully-lost group is never counted at all, making the total a
        # lower bound rather than a measurement. Report n/a instead of a
        # number that looks authoritative.
        self._saw_datagram = False

        # Loss bookkeeping, keyed by (group, subgroup).
        self._expected: dict = {}
        self._stride: dict = {}
        # Ids counted lost, per key, so a late arrival reverses the
        # loss. Oldest keys are dropped past _MISSING_CAP ids.
        self._missing: dict = {}
        self._missing_n = 0
        # First id per key, and keys whose received ids are no longer
        # known exactly from first, stride and _missing.
        self._first: dict = {}
        self._untracked: set = set()
        # Consecutive objects almost always continue the same subgroup
        # stream, so the live key's state is held in slots and only
        # written back to the dicts when the key changes. The group and
        # subgroup are compared as scalars, so the hot path builds no
        # tuple and touches no dict. A miss costs what the dict path
        # always cost; a hit costs nothing.
        self._lk_g = -1
        self._lk_s = None
        self._lk_prev = None
        self._lk_stride = None

        # Whole-group loss: objects received per open group, gap losses
        # already counted per group, and the shortfall of settled groups
        # so a late arrival reverses it.
        self._grp_rx: Optional[dict] = {} if group_loss else None
        self._grp_gap: dict = {}
        self._grp_short: dict = {}
        self._grp_size = 0
        self._grp_first = None
        self._grp_max = -1
        self._grp_floor = -1
        if shed:
            self._shed = {}

        # Interval + snapshot deltas
        # (objects, bytes, groups) at the interval's start.
        self._iv_base = (0, 0, 0)
        self._iv_start = 0.0
        self._snap_objects = 0
        self._snap_bytes = 0
        self._snap_lost = 0
        self._snap_dups = 0
        self._snap_t = time.monotonic()

        # Track timing context; a subscriber shares its SubscribedTrack's.
        self.timing = TrackTiming()
        self.ts_sources: set = set()
        self._last_src: Optional[str] = None
        self._saw_loc = False
        self.ts_malformed = 0

    def _send_us(self, msg, group_id) -> Optional[int]:
        try:
            us, src = capture_time_us(
                self.timing, getattr(msg, 'group_id', group_id),
                getattr(msg, 'object_id', None),
                getattr(msg, 'extensions', None))
        except TimestampMalformed:
            self.ts_malformed += 1
            return None
        if src is not self._last_src and src is not None:
            self._last_src = src
            self.ts_sources.add(src)
        return us

    @property
    def ts_source(self) -> Optional[str]:
        """Timestamp source(s) latency was measured from."""
        srcs = self.ts_sources | ({SOURCE_LOC} if self._saw_loc else set())
        return '+'.join(sorted(srcs)) or None

    # -- ingest ------------------------------------------------------

    def on_object(self, msg, size_bytes: int, recv_time_us: int,
                  group_id: int = None, subgroup_id: int = None) -> None:
        # Delivery markers are not objects: counting them would inflate
        # object counts and goodput.
        if getattr(msg, "status", None) not in _DATA_STATUS:
            return
        if self.minimal:
            # Counters only. The clock is read on the first object and
            # then 1-in-1024, which bounds the reported duration error
            # to well under a millisecond at any rate worth measuring.
            n = self.total_objects + 1
            self.total_objects = n
            self.total_bytes += size_bytes
            if n == 1 or (n & 1023) == 0:
                now = time.monotonic()
                if self.start_time == 0.0:
                    self.start_time = now
                    self._iv_start = now
                    self.first_object_time = now
                self.last_object_time = now
            return

        tables = self.tables
        if tables:
            now = time.monotonic()
            if self.start_time == 0.0:
                self.start_time = now
                self._iv_start = now
            if self.first_object_time == 0.0:
                self.first_object_time = now
            self.last_object_time = now

        every = self.latency_every
        sample = True
        if every > 1:
            self._lat_tick += 1
            if self._lat_tick < every:
                sample = False
            else:
                self._lat_tick = 0
        send_us = None
        if sample:
            # A track without frindell or LOC timescale reads LOC
            # TIMESTAMP directly; anything else goes to the resolver,
            # which finds nothing on a plain track's object without
            # properties.
            exts = getattr(msg, 'extensions', None)
            plain = self.timing.plain
            if (plain and exts and LOC_TIMESCALE not in exts
                    and (send_us := exts.get(LOC_TIMESTAMP)) is not None):
                if not self._saw_loc:
                    self._saw_loc = True
            elif exts or not plain:
                send_us = self._send_us(msg, group_id)
        if send_us is not None and recv_time_us is not None:
            raw = recv_time_us - send_us
            if self.lat_min_us <= raw <= _LAT_MAX_US:
                lat = raw / 1000.0
                self.lat_count += 1
                if tables:
                    self.lat_sum += lat
                    self.lat_sum_sq += lat * lat
                    if lat < self.lat_min:
                        self.lat_min = lat
                    if lat > self.lat_max:
                        self.lat_max = lat
                    self._lat_res.add(lat)
                    self._iv_lat_res.add(lat)
                if self.windowed:
                    n = self._win_n + 1
                    self._win_n = n
                    if n % self._win_stride == 0:
                        self._win_t.append(now if tables else time.monotonic())
                        self._win_v.append(lat)
                last_recv = self._last_recv_us
                if last_recv and self._last_send_us:
                    d = abs((recv_time_us - last_recv)
                            - (send_us - self._last_send_us)) / 1000.0
                    self.jitter += (d - self.jitter) / 16.0
                self._last_recv_us = recv_time_us
                self._last_send_us = send_us

        self.total_objects += 1
        self.total_bytes += size_bytes

        gid = getattr(msg, 'group_id', group_id)
        # Objects of one group arrive together: only a change of group
        # can count a new one.
        if gid != self._cur_gid:
            self._cur_gid = gid
            if (gid is not None and gid not in self._recent_groups
                    and gid >= self._key_floor):
                self._recent_groups.add(gid)
                self.total_groups += 1
                if gid > self._newest_gid:
                    self._newest_gid = gid
                    if gid >= self._prune_at:
                        self._prune_keys(gid - KEY_REORDER_SLACK)
                        self._prune_at = gid + KEY_PRUNE_EVERY

        oid = getattr(msg, 'object_id', None)
        if oid is None or gid is None:
            return
        # Datagrams carry no subgroup; streams key per subgroup.
        has_sg = subgroup_id is not None or hasattr(msg, 'subgroup_id')
        if not has_sg:
            self._saw_datagram = True
        sg = (getattr(msg, 'subgroup_id', None)
              if subgroup_id is None else subgroup_id) if has_sg else None
        pruned = gid < self._key_floor     # counted, no loss keys
        if pruned:
            prev = None
        elif gid == self._lk_g and sg == self._lk_s:
            prev = self._lk_prev
        else:
            self._flush_key()
            self._lk_g, self._lk_s = gid, sg
            key = (gid, sg if sg is not None else 0)
            prev = self._expected.get(key)
            self._lk_stride = self._stride.get(key)
            if prev is None:
                self._first[key] = oid
        # Anything but the next id on the stride (None until learned).
        irregular = prev is not None and oid - prev != self._lk_stride
        # A duplicate is caught before the group tally it would inflate.
        if irregular and oid <= prev and self._repeat(oid, prev):
            self._count_repeat(size_bytes)
            return
        grp_rx = self._grp_rx
        if grp_rx is not None:
            n = grp_rx.get(gid)
            if n is not None and oid < self._grp_size:
                grp_rx[gid] = n + 1
            else:
                self._group_object(gid, oid, sg)
        if pruned:
            return
        if prev is None:
            self._lk_prev = oid
        elif irregular:
            self._irregular(gid, oid, prev)
        else:
            self._lk_prev = oid

    _MISSING_CAP = 65536
    _SETTLED_CAP = 1024

    # A slot per attribute __init__ sets: on_object reads each at a fixed
    # offset (past 30 dict attributes CPython drops inline values).
    # __dict__ holds any other, such as a class default set per instance.
    __slots__ = (
        'windowed', 'tables', 'minimal', 'latency_every', '_lat_tick',
        'lat_min_us', 'window_s', 'start_time', 'first_object_time',
        'last_object_time', 'total_objects', 'total_bytes', 'total_lost',
        'total_ooo', 'total_dups', 'total_groups', '_recent_groups',
        '_cur_gid', '_newest_gid', '_key_floor', '_prune_at', 'lat_count',
        'lat_sum', 'lat_sum_sq', 'lat_min', 'lat_max', '_lat_res',
        '_iv_lat_res', '_win_t', '_win_v', '_win_stride', '_win_n', 'jitter',
        '_last_recv_us', '_last_send_us', '_saw_datagram', '_expected',
        '_stride', '_missing', '_missing_n', '_first', '_untracked', '_lk_g',
        '_lk_s', '_lk_prev', '_lk_stride', '_grp_rx', '_grp_gap',
        '_grp_short', '_grp_size', '_grp_first', '_grp_max', '_grp_floor',
        '_iv_base', '_iv_start', '_snap_objects', '_snap_bytes', '_snap_lost',
        '_snap_dups', '_snap_t', 'timing', 'ts_sources', '_last_src',
        '_saw_loc', 'ts_malformed', '__dict__')

    def _irregular(self, gid: int, oid: int, prev: int) -> None:
        """Stride learning, loss and reorder for an id other than the
        live key's next."""
        stride = self._lk_stride
        if stride is None:
            if oid > prev:
                self._lk_stride = oid - prev
                self._lk_prev = oid
            return
        if oid < prev:
            self.total_ooo += 1
            self._recover(oid)
            return
        gap = oid - prev
        if gap % stride:
            self._untracked.add(self._live_key())
        if gap > stride:
            lost = (gap - stride) // stride
            self.total_lost += lost
            if self._grp_rx is not None:
                self._grp_gap[gid] = self._grp_gap.get(gid, 0) + lost
            self._note_missing(prev + stride, oid, stride)
        self._lk_prev = oid

    def _repeat(self, oid: int, prev: int) -> bool:
        """Whether oid, at or behind the live key's newest id, was
        already received."""
        if oid == prev:
            return True
        stride = self._lk_stride
        key = self._live_key()
        first = self._first.get(key)
        if (not stride or first is None or oid < first
                or (oid - first) % stride or key in self._untracked):
            return False
        ms = self._missing.get(key)
        return ms is None or oid not in ms

    def _count_repeat(self, size_bytes: int) -> None:
        """Move a duplicate out of the counters on_object already
        added it to."""
        self.total_dups += 1
        self.total_objects -= 1
        self.total_bytes -= size_bytes

    def _group_object(self, gid: int, oid: int, sg) -> None:
        """Whole-group accounting off the fast path: a new group, a
        larger object id, or a late arrival in a settled group."""
        if oid >= self._grp_size:
            self._grp_size = oid + 1
        grp_rx = self._grp_rx
        n = grp_rx.get(gid)
        if n is not None:
            grp_rx[gid] = n + 1
            return
        short = self._grp_short.get(gid)
        if short is not None:
            in_gap = oid in self._missing.get(
                (gid, sg if sg is not None else 0), ())
            if short > 0 and not in_gap:
                self._grp_short[gid] = short - 1
                shed = self._shed
                if shed is not None and gid in shed:
                    self.total_shed -= 1
                    if shed[gid]:
                        shed[gid] = False
                        self.groups_shed -= 1
                else:
                    self.total_lost -= 1
            return
        if gid <= self._grp_floor:
            return
        if self._grp_first is None:
            self._grp_first = gid
        elif gid < self._grp_first:
            return
        grp_rx[gid] = 1
        if gid > self._grp_max:
            if 0 <= self._grp_max < gid - 1 and self._grp_size:
                self._settle_skipped(self._grp_max + 1, gid)
            self._grp_max = gid
            for g in [g for g in grp_rx if g <= gid - 2]:
                self._settle_group(g)
        if self._rejoin_gap:
            self._rejoin_gap = False

    def _settle_skipped(self, lo: int, hi: int) -> None:
        """Groups lo..hi-1 never arrived: each is a whole group short.
        A gap wider than the settled record is a group-id jump, not
        loss."""
        if hi - lo > self._SETTLED_CAP:
            return
        settled = self._grp_short
        shed = None if self._rejoin_gap else self._shed
        for g in range(lo, hi):
            settled[g] = self._grp_size
            if shed is None:
                self.total_lost += self._grp_size
            else:
                shed[g] = True
                self.total_shed += self._grp_size
                self.groups_shed += 1
        while len(settled) > self._SETTLED_CAP:
            settled.pop(next(iter(settled)))
        if shed is not None:
            self._cap_shed()

    def _settle_group(self, gid: int) -> None:
        n = self._grp_rx.pop(gid)
        gap = self._grp_gap.pop(gid, 0)
        short = (0 if gid == self._grp_first
                 else max(0, self._grp_size - n - gap))
        if self._shed is not None and gid in self._shed:
            self.total_shed += short
        else:
            self.total_lost += short
        settled = self._grp_short
        settled[gid] = short
        while len(settled) > self._SETTLED_CAP:
            settled.pop(next(iter(settled)))
        if gid > self._grp_floor:
            self._grp_floor = gid

    def note_shed(self, gid: int) -> None:
        """A subgroup stream of group `gid` was reset with
        DELIVERY_TIMEOUT: what the group lacks is shed, not lost."""
        self.streams_shed += 1
        shed = self._shed
        if shed is None or gid in shed:
            return
        shed[gid] = None
        self._cap_shed()
        # Settled before the reset came in: move its shortfall.
        short = self._grp_short.get(gid)
        if short:
            self.total_lost -= short
            self.total_shed += short

    def mark_rejoin(self) -> None:
        """The subscription starts again: groups skipped before its first
        object are lost, not shed."""
        if self._shed is not None:
            self._rejoin_gap = True

    def _cap_shed(self) -> None:
        shed = self._shed
        while len(shed) > self._SETTLED_CAP:
            shed.pop(next(iter(shed)))

    def _prune_keys(self, floor: int) -> None:
        """Drop per-group state for groups below floor."""
        if floor <= self._key_floor:
            return
        self._key_floor = floor
        self._flush_key()
        for d in (self._expected, self._stride, self._first):
            for k in [k for k in d if k[0] < floor]:
                del d[k]
        self._untracked = {k for k in self._untracked if k[0] >= floor}
        for k in [k for k in self._missing if k[0] < floor]:
            self._missing_n -= len(self._missing.pop(k))
        self._recent_groups = {g for g in self._recent_groups if g >= floor}

    def _live_key(self) -> tuple:
        return (self._lk_g, self._lk_s if self._lk_s is not None else 0)

    def _note_missing(self, lo: int, hi: int, stride: int) -> None:
        ids = range(lo, hi, stride)
        if len(ids) > self._MISSING_CAP:
            self._untracked.add(self._live_key())
            return                  # too large to track: stays lost
        ms = self._missing.setdefault(self._live_key(), set())
        before = len(ms)
        ms.update(ids)
        self._missing_n += len(ms) - before
        while self._missing_n > self._MISSING_CAP:
            oldest = next(iter(self._missing))
            self._missing_n -= len(self._missing.pop(oldest))
            self._untracked.add(oldest)

    def _recover(self, oid: int) -> None:
        """A late object that fills a counted gap is a reorder, not a
        loss."""
        ms = self._missing.get(self._live_key())
        if ms is not None and oid in ms:
            ms.discard(oid)
            self._missing_n -= 1
            self.total_lost -= 1
            gid = self._lk_g
            if gid in self._grp_gap:
                self._grp_gap[gid] -= 1

    def _flush_key(self) -> None:
        """Write the cached subgroup state back to the dicts."""
        if self._lk_g != -1:
            key = (self._lk_g, self._lk_s if self._lk_s is not None else 0)
            self._expected[key] = self._lk_prev
            if self._lk_stride is not None:
                self._stride[key] = self._lk_stride
        # Empty the cache so the next object reloads its key's state.
        self._lk_g = -1
        self._lk_s = None
        self._lk_prev = None
        self._lk_stride = None

    # -- views -------------------------------------------------------

    def snapshot(self) -> dict:
        """Per-call deltas over `dt` seconds + windowed latency from
        `lat_n` samples (0 = none; the latency fields are then 0.0, not
        a measurement). For controllers summing across workers without
        double-counting."""
        self._flush_key()
        now = time.monotonic()
        cutoff = now - self.window_s
        win_t, win_v = self._win_t, self._win_v
        while win_t and win_t[0] < cutoff:
            win_t.popleft()
            win_v.popleft()
        # Adaptive thinning keeps the percentile sort bounded so a
        # high-rate snapshot can't stall the receive loop.
        if len(win_v) > 24576:
            self._win_t = deque(list(win_t)[::2])
            self._win_v = win_v = deque(list(win_v)[::2])
            self._win_stride *= 2
        lats = sorted(win_v)
        off = _offset_figure(lats)
        if off is not None:
            note_clock_offset(off)
        iv_objs = self.total_objects - self._snap_objects
        iv_bytes = self.total_bytes - self._snap_bytes
        iv_lost = self.total_lost - self._snap_lost
        self._snap_objects = self.total_objects
        self._snap_bytes = self.total_bytes
        self._snap_lost = self.total_lost
        iv_dups = self.total_dups - self._snap_dups
        self._snap_dups = self.total_dups
        dt = now - self._snap_t
        self._snap_t = now
        return dict(
            t=now, dt=dt, rx_objs=iv_objs, rx_bytes=iv_bytes, iv_lost=iv_lost,
            lat_n=len(lats), lat_mean_ms=(sum(lats) / len(lats)) if lats else 0.0,
            lat_p90_ms=_pct(lats, 90), lat_p99_ms=_pct(lats, 99),
            jitter_ms=self.jitter, loss=self.total_lost,
            shed=self.total_shed, shed_groups=self.groups_shed,
            shed_streams=self.streams_shed,
            iv_dups=iv_dups, dups=self.total_dups,
            groups=self.total_groups,
            total_objs=self.total_objects, total_bytes=self.total_bytes,
            ts_source=self.ts_source,
        )

    @staticmethod
    def header(shed: bool = False) -> str:
        """Column titles of interval_row(); `shed` adds its Shed column."""
        return (f"  {'Interval':<10}{'Grps':<7}{'GrpRate':<10}{'Objs':<10}"
                f"{'ObjRate':<10}{'Bitrate':<10}{'Latency':<21}"
                f"{'Jitter':<9}{'Loss':<16}" + (f"{'Shed':<16}" if shed else ""))

    @property
    def counts_shed(self) -> bool:
        return self._shed is not None

    def interval_row(self, now: Optional[float] = None) -> str:
        now = now or time.monotonic()
        dt = now - self._iv_start
        if dt <= 0:
            return ""
        elapsed = now - self.start_time
        base_objs, base_bytes, base_groups = self._iv_base
        skewed = False
        if self._iv_lat_res.items:
            avg = sum(self._iv_lat_res.items) / len(self._iv_lat_res.items)
            p99, = self._iv_lat_res.percentiles(99)
            lat_s = f"{fmt_ms_signed(avg)} p99:{fmt_ms_signed(p99)}"
            off = _offset_figure(sorted(self._iv_lat_res.items))
            if off is not None:
                skewed = True
                note_clock_offset(off)
        else:
            lat_s = "--"
        expected = self.total_objects + self.total_lost + self.total_shed
        loss_pct = (100 * self.total_lost / expected) if expected else 0
        blind = self._saw_datagram or self.minimal
        grps = 'n/a' if blind else str(self.total_groups)
        grp_rate = ('n/a' if blind
                    else fmt_rate((self.total_groups - base_groups) / dt))
        jit_s = 'n/a' if self.minimal else fmt_ms(self.jitter)
        loss_s = ('n/a' if self.minimal
                  else f'{loss_pct:.2f}% ({self.total_lost})')
        if self._shed is not None:
            shed_pct = (100 * self.total_shed / expected) if expected else 0
            loss_s = f"{loss_s:<16}" + ('n/a' if self.minimal else
                                        f'{shed_pct:.2f}% ({self.total_shed})')
        row = (f"  {f'{elapsed - dt:.0f}-{elapsed:.0f}s':<10}"
               f"{grps:<7}"
               f"{grp_rate:<10}"
               f"{self.total_objects:<10}"
               f"{fmt_rate((self.total_objects - base_objs) / dt):<10}"
               f"{fmt_bps((self.total_bytes - base_bytes) * 8 / dt):<10}"
               f"{lat_s:<21}{jit_s:<9}"
               f"{loss_s:<16}"
               + (CLOCK_OFFSET_MARK if skewed else ""))
        self._iv_base = (self.total_objects, self.total_bytes,
                         self.total_groups)
        self._iv_start = now
        self._iv_lat_res.clear()
        return row

    def summary(self) -> dict:
        """Cumulative view for the end-of-run report. Rates use the
        active window (first→last object) so idle tail time doesn't
        dilute them."""
        if self.start_time == 0.0:
            return {}
        self._flush_key()
        dur = time.monotonic() - self.start_time
        active = (self.last_object_time - self.first_object_time
                  if self.first_object_time else 0) or dur
        mean = self.lat_sum / self.lat_count if self.lat_count else 0.0
        var = ((self.lat_sum_sq / self.lat_count) - mean * mean
               if self.lat_count else 0.0)
        p50, p95, p99 = self._lat_res.percentiles(50, 95, 99)
        off = _offset_figure(sorted(self._lat_res.items))
        if off is not None:
            note_clock_offset(off)
        expected = self.total_objects + self.total_lost + self.total_shed
        return dict(
            duration_s=dur, active_s=active,
            datagram=self._saw_datagram,
            minimal=self.minimal,
            groups=self.total_groups,
            objects=self.total_objects, bytes=self.total_bytes,
            obj_rate=self.total_objects / active,
            grp_rate=self.total_groups / active,
            mbps=(self.total_bytes * 8) / (active * 1e6),
            lat_min=self.lat_min if self.lat_count else 0.0,
            lat_max=self.lat_max if self.lat_count else 0.0,
            lat_mean=mean, lat_sd=var ** 0.5 if var > 0 else 0.0,
            lat_p50=p50, lat_p95=p95, lat_p99=p99,
            clock_offset=off is not None,
            jitter_ms=self.jitter,
            lost=self.total_lost, ooo=self.total_ooo, dups=self.total_dups,
            ts_source=self.ts_source, ts_malformed=self.ts_malformed,
            loss_pct=(self.total_lost / expected * 100) if expected else 0.0,
            shed=self.total_shed, shed_groups=self.groups_shed,
            shed_streams=self.streams_shed,
            shed_pct=(self.total_shed / expected * 100) if expected else 0.0,
        )


class ViewerStats:
    """One viewer's TrackStats per track, merged for the slot checks:
    bytes, objects and loss sum; latency is the worst track's. 'tracks'
    holds each track's cumulative (objects, bytes)."""

    _SUMMED = ('rx_objs', 'rx_bytes', 'iv_lost', 'lat_n', 'loss', 'groups',
               'total_objs', 'total_bytes', 'iv_dups', 'dups')
    _SHED = ('shed', 'shed_groups', 'shed_streams')

    def __init__(self, names, **kwargs):
        self.tracks = {name: TrackStats(**kwargs) for name in names}

    @property
    def total_lost(self) -> int:
        return sum(t.total_lost for t in self.tracks.values())

    @property
    def total_bytes(self) -> int:
        return sum(t.total_bytes for t in self.tracks.values())

    @property
    def counts_shed(self) -> bool:
        return any(t.counts_shed for t in self.tracks.values())

    @property
    def total_shed(self) -> int:
        return sum(t.total_shed for t in self.tracks.values())

    @property
    def groups_shed(self) -> int:
        return sum(t.groups_shed for t in self.tracks.values())

    @property
    def streams_shed(self) -> int:
        return sum(t.streams_shed for t in self.tracks.values())

    def mark_rejoin(self) -> None:
        for t in self.tracks.values():
            t.mark_rejoin()

    @property
    def total_objects(self) -> int:
        return sum(t.total_objects for t in self.tracks.values())

    def snapshot(self) -> dict:
        snaps = [t.snapshot() for t in self.tracks.values()]
        merged = dict(snaps[0])
        for key in self._SUMMED:
            merged[key] = sum(s[key] for s in snaps)
        for key in self._SHED:
            merged[key] = sum(s.get(key, 0) for s in snaps)
        timed = [s for s in snaps if s['lat_n']]
        merged['lat_p90_ms'] = max((s['lat_p90_ms'] for s in timed), default=0.0)
        merged['lat_p99_ms'] = max((s['lat_p99_ms'] for s in timed), default=0.0)
        merged['lat_mean_ms'] = (sum(s['lat_mean_ms'] * s['lat_n'] for s in timed)
                                 / merged['lat_n']) if merged['lat_n'] else 0.0
        merged['jitter_ms'] = max(s['jitter_ms'] for s in snaps)
        merged['tracks'] = {name: (s['total_objs'], s['total_bytes'])
                            for name, s in zip(self.tracks, snaps)}
        return merged


def follow_shed(track, stats) -> None:
    """stats.note_shed() for each subgroup stream of subscribed `track`
    reset with DELIVERY_TIMEOUT, from its session's stream-end handler:
    per stream, nothing per object."""
    session = track.session
    profile = session._profile

    def _ended(group_id, subgroup_id, clean=True, reset_code=0):
        if (not clean and canonical_stream_reset(reset_code, profile)
                == StreamResetCode.DELIVERY_TIMEOUT):
            stats.note_shed(group_id)
    session.register_stream_end_handler(track.track_alias, _ended)
