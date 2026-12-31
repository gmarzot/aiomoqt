"""PCR-locked playout and delivery analysis of an MPEG-TS stream received
over MSFTS (sub_media --ts-playout, and --analyze on an mpeg2ts track).

Each TS packet is due at first_PCR_arrival + buffer + (PCR - PCR0) /
27 MHz. PCRs come from one PID, unwrapped and rebased across
discontinuities; packets between them are placed at the rate of the
last two PCRs, which is exact for a constant-rate mux. A packet that
becomes available after it is due is late: dropped, or emitted at once.
A gap of `break_ms` or more in the released media is an output break.
A model late for RESYNC_MS with no packet on time re-buffers from the
next object, as a player re-syncs (`rebuffers`).

In a join (`live_pcr`) the first live PCR's arrival sets the clock, however
long it waited for fetched objects. Those of them already due go out at
once, for a decoder to catch up with, and are not late. For JOIN_MS to
RESYNC_MS the clock then follows live (_Join): forward as live catches up
with what the join held up, and back, a re-buffer, when all of it stays
later than the buffer. Packets that are late in that time go out at once,
also with 'drop'. Media missing for `break_ms` is a break even where a move
shortens the pause.

The model runs for the configured buffer and for each of BUFFERS_MS at
once, so one run answers every buffer size. The latter, and the delay
reported, count from the first live PCR's arrival throughout. Times are
monotonic ns; each object's arrival on the wall clock dates the arrival log,
the breaks and the end-to-end delay against a publisher's wall clock (a wall
clock can step against the monotonic one).
"""
from __future__ import annotations

import bisect
import collections
import json
import time
from typing import IO, Any, Callable, Deque, Dict, List, Optional, Tuple

from .msfts import Psi

TS_PACKET = 188
BUFFERS_MS = (100, 200, 300, 500, 1000)
BREAK_MS = 200
RESYNC_MS = 10_000
# The shortest time a join's clock follows live; RESYNC_MS is the longest.
JOIN_MS = 2_000
_NULL_PID = 0x1FFF
_WRAP = (1 << 33) * 300
# The first live PCR (27 MHz), its arrival and its PID.
_LivePcr = Callable[[], Optional[Tuple[int, int, int]]]
# A PCR that goes back, or ahead by this much more than the time since
# the last one arrived, is a discontinuity; a jump the arrival time
# explains is lost media. Over objects known missing, a jump that keeps
# the media within this much of the wall clock since the anchor is lost
# media too (a catch-up burst shortens the arrival time).
_JUMP_NS = 1_000_000_000
# Histogram bin: 0.1 ms.
_BIN_NS = 100_000
# Group arrivals kept to match media timeline records.
_TIMELINE_GROUPS = 256


def _ns(ticks) -> int:
    """27 MHz ticks as ns."""
    return int(ticks * 1000 // 27)


class ObjectLog:
    """JSON lines of what became of each object of an mpeg2ts track:
    `event` "received", before ordering, then "output" or "discarded",
    with track, group, subgroup, object, size (payload bytes), rx_ns (its
    network arrival) and src as a LocFrame has them; the last two also
    with at_ns, and "discarded" with a `reason`: "late" (the order had
    passed it), "early" (before the start), "rejected" (not whole TS
    packets) or "duplicate" (another copy took its place). Times are wall-clock ns.
    An object rebuilt by FEC has src "fec" and no subgroup."""

    def __init__(self, out: IO[str]):
        self._out: Optional[IO[str]] = out
        # Received, neither output nor discarded yet.
        self._open: Dict[Tuple[str, int, int], Dict[str, Any]] = {}

    def received(self, track: str, group: int, subgroup: Optional[int],
                 obj: int, size: int, rx_us: Optional[int],
                 src: str) -> None:
        key = (track, group, obj)
        if key in self._open:
            self.discarded(track, group, obj, "duplicate")
        row = self._open[key] = {
            "track": track, "group": group, "subgroup": subgroup,
            "object": obj, "size": size,
            "rx_ns": None if rx_us is None else rx_us * 1000, "src": src}
        self._write({"event": "received", **row})

    def output(self, track: str, group: int, obj: int) -> None:
        self._end("output", track, group, obj)

    def discarded(self, track: str, group: int, obj: int,
                  reason: str) -> None:
        self._end("discarded", track, group, obj, reason=reason)

    def _end(self, event: str, track: str, group: int, obj: int,
             **more) -> None:
        row = self._open.pop((track, group, obj), None)
        if row is not None:
            self._write({"event": event, **row, "at_ns": time.time_ns(),
                         **more})

    def _write(self, row: Dict[str, Any]) -> None:
        if self._out is not None:
            self._out.write(json.dumps(row, separators=(',', ':')) + '\n')

    def close(self) -> None:
        """Write no more; the file is the caller's."""
        self._out = None


class _Hist:
    """A sparse histogram of ms values in 0.1 ms bins."""
    __slots__ = ('bins', 'n')

    def __init__(self):
        self.bins: Dict[int, int] = collections.Counter()
        self.n = 0

    def add(self, ns: int) -> None:
        self.bins[ns // _BIN_NS] += 1
        self.n += 1

    def merge(self, other: '_Hist') -> None:
        self.bins.update(other.bins)
        self.n += other.n

    def pct(self, p: float) -> Optional[float]:
        """The p-th percentile in ms, the top of its bin (p = 0: the
        bottom of the minimum's)."""
        if not self.n:
            return None
        rank = max(1, -(-self.n * p // 100))
        seen = 0
        for b in sorted(self.bins):
            seen += self.bins[b]
            if seen >= rank:
                return round((b + 1) * _BIN_NS / 1e6, 1) if p else round(
                    b * _BIN_NS / 1e6, 1)
        return None

    def summary(self, *ps) -> Optional[Dict[str, Optional[float]]]:
        if not self.n:
            return None
        return {f"p{str(p).replace('.', '')}": self.pct(p) for p in ps}


class _Model:
    """The playout model at one buffer size: late packets, output breaks
    and re-syncs, the latest released packet's due time in `last`."""
    __slots__ = ('ns', 'late', 'breaks', 'break_ns', 'rebuffers', 'shift',
                 'late_since', 'last', 'keep', 'log')

    def __init__(self, ms: int, keep: bool = False):
        self.ns = ms * 1_000_000
        self.late = 0
        self.breaks = 0
        self.break_ns = 0
        self.rebuffers = 0
        self.shift = 0
        self.late_since: Optional[int] = None
        self.last: Optional[int] = None
        self.keep = keep
        self.log: List[Tuple[int, int]] = []

    def take(self, avail: int, due0: int, taus: List[int], emit: bool,
             break_ns: int, catch_up: bool = False) -> int:
        """Release one object whose packets are due at due0 + buffer +
        taus; the late ones, a prefix, are counted and with `emit`
        released at `avail`. Returns how many were late. With `catch_up`
        the late ones leave no trace in the model."""
        due0 += self.ns + self.shift
        k = bisect.bisect_left(taus, avail - due0)
        if catch_up:
            pass
        elif k < len(taus):
            self.late_since = None
        elif self.late_since is None:
            self.late_since = avail
        elif avail - self.late_since >= RESYNC_MS * 1_000_000:
            shift = avail + self.ns - taus[0] - due0
            self.shift += shift
            due0 += shift
            self.rebuffers += 1
            self.late_since = None
            k = 0
        if not catch_up:
            self.late += k
            if emit and k:
                self._out(avail, break_ns)
        if k < len(taus):
            if taus[-1] - taus[k] >= break_ns:
                for t in taus[k:]:
                    self._out(due0 + t, break_ns)
            else:
                self._out(due0 + taus[k], break_ns)
                self.last = max(self.last or 0, due0 + taus[-1])
        return k

    def _out(self, at: int, break_ns: int) -> None:
        last = self.last
        if last is not None and at - last >= break_ns:
            self.breaks += 1
            self.break_ns += at - last
            if self.keep:
                self.log.append((last, at - last))
        if last is None or at > last:
            self.last = at


class _Join:
    """A join's clock against the arrival of live PCRs, in ns. Each window
    has a latest PCR; a window whose latest came before the clock has it
    move forward to that one, as live catches up with what the join held
    up. A window is the buffer, or if longer twice the longest gap between
    PCRs, up to GAP_MS: it holds a whole burst of a source that sends in
    bursts.

    Three windows in a row that neither moved the clock, nor were falling
    behind or catching up, end the join, JOIN_MS at the earliest. If all of
    them came later than the buffer, the source paused or sends in longer
    bursts, or the link has no more room: the clock moves back by the
    soonest of them instead, a re-buffer, and the join goes on for at least
    JOIN_MS more, as live may still catch up. It is over after RESYNC_MS in
    any case."""
    __slots__ = ('buffer', 'first', 'since', 'start', 'last', 'worst', 'gap',
                 'prev', 'low', 'idle', 'over')

    WINDOWS = 3
    GAP_MS = 500

    def __init__(self, buffer: int):
        self.buffer = buffer
        self.first: Optional[int] = None
        self.since = self.start = self.last = self.worst = self.gap = 0
        # How late the window before was, and the soonest since the last
        # that fell behind; how late those were that brought nothing, in a
        # row.
        self.prev = self.low = 0
        self.idle: List[int] = []
        self.over = False

    def add(self, at: int, behind: int) -> int:
        """A live PCR arrived at `at`, `behind` the clock. Returns how far
        the clock moves, forward below 0."""
        if self.first is None:
            self.first = self.since = self.start = self.last = at
            self.worst = behind
            return 0
        self.gap = min(max(self.gap, at - self.last),
                       self.GAP_MS * 1_000_000)
        self.last = at
        if at - self.first >= RESYNC_MS * 1_000_000:
            self.over = True
            return 0
        if at - self.start < max(self.buffer, 2 * self.gap):
            self.worst = max(self.worst, behind)
            return 0
        worst, half, step = self.worst, self.buffer // 2, self.buffer // 20
        by = min(0, worst)
        falls = worst > max(half, self.prev + self.buffer // 8)
        if -by > step or falls or half < worst < self.low - step:
            self.idle = []
        else:
            self.idle.append(worst)
        self.low = worst if falls else min(self.low, worst)
        if (len(self.idle) >= self.WINDOWS
                and at - self.since >= JOIN_MS * 1_000_000
                and behind <= self.idle[-1] + half):
            late = min(self.idle[-self.WINDOWS:])
            if late > self.buffer:
                by, self.since, self.idle = late, at, []
            else:
                self.over = True
        self.prev = worst - by
        self.start, self.worst = at, behind - by
        return by


class _Window:
    """What one interval, or the whole run, counts."""

    def __init__(self, buffers):
        self.packets = 0
        self.cc_errors: Dict[int, int] = collections.Counter()
        self.cc_dups = 0
        self.pcrs = 0
        self.pcr_gaps = 0
        self.pcr_gap_sum = 0
        self.pcr_gap_max = 0
        self.discontinuities = 0
        self.delay = _Hist()
        self.e2e = _Hist()
        self.depth_min: Optional[int] = None
        self.depth_max: Optional[int] = None
        self.depth_sum = 0
        self.depth_n = 0
        self.objects = 0
        self.lost = 0
        self.groups = 0
        self.groups_missing = 0
        self.base = {ms: (0, 0, 0, 0) for ms in buffers}
        self.late0 = 0
        self.cut_short0 = 0
        self.switches0 = 0
        self.breaks: List[Tuple[int, int]] = []


class TsPlayout:
    """Playout and analysis of one mpeg2ts track. push() takes each
    object in Group and Object order with when it became available;
    with `buffer_ms` and `release`, due() / pop() give the packets to
    release.

    `packet_size` is the track's (188, or 192 for M2TS source packets,
    read after their prefix and released whole). `pcr_pid` (the catalog's
    mpeg2tsPcrPid) holds until the stream's PMT names one, which takes
    precedence (msfts-02 §6); `init` (the catalog's initialization data)
    gives the PAT and PMT before the stream repeats them (§6.12). None
    takes the first PID seen carrying a PCR. A PCR PID change is a
    discontinuity.
    `late` is 'drop' or 'emit'. switch() moves on to the next track of
    the stream (`switches`); restart() takes it up again from a
    publisher that started it over. `arrival_log` gets a JSON line per
    PCR: the PCR, its arrival and its release time, wall-clock ns, then
    its object's `src` and `rx_ns` as push() was given them (null if
    not). Without an object's wall clock, `wall_offset_ns` from monotonic
    stands in."""

    def __init__(self, buffer_ms: Optional[int] = None, *,
                 late: str = 'drop', break_ms: int = BREAK_MS,
                 buffers=BUFFERS_MS, pcr_pid: Optional[int] = None,
                 wall_offset_ns: int = 0,
                 arrival_log: Optional[IO[str]] = None,
                 release: bool = True, packet_size: int = TS_PACKET,
                 init: Optional[bytes] = None):
        if late not in ('drop', 'emit'):
            raise ValueError(f"late {late!r}")
        if packet_size not in (TS_PACKET, TS_PACKET + 4):
            raise ValueError(f"packet_size {packet_size}")
        self.packet_size = packet_size
        self.buffer_ms = buffer_ms
        self.release = release and buffer_ms is not None
        self.emit_late = late == 'emit'
        self.break_ns = break_ms * 1_000_000
        self.buffers = tuple(sorted(set(buffers)))
        self.models = {ms: _Model(ms) for ms in self.buffers}
        self.model = (None if buffer_ms is None
                      else _Model(buffer_ms, keep=True))
        self.pcr_pid = pcr_pid
        self.wall_offset_ns = wall_offset_ns
        self.arrival_log = arrival_log
        self.queue: Deque[Tuple[int, bytes]] = collections.deque()
        self.dropped = 0
        self.reconnects = 0
        self.switches = 0
        self._psi = Psi()
        self._init = init
        self._feed_init()
        self._repcr = False
        self.late = 0
        self.cut_short = 0
        self.e2e_source: Optional[str] = None
        self._cc: Dict[int, int] = {}
        self._idx = 0
        self._anchor: Optional[int] = None
        self._last: Optional[Tuple[int, int, int]] = None
        self._rate: Optional[float] = None
        self._offset = 0
        self._tau = 0
        self._wall = 0
        self._off = wall_offset_ns
        self._rx_ns: Optional[int] = None
        self._src: Optional[str] = None
        self._live_pcr: Optional[_LivePcr] = None
        # The object's arrival, as `avail`; a live PCR has set the clock;
        # the join, until its clock is settled; the arrival log's lines
        # that it may still move.
        self._at = 0
        self._live_clock = False
        self._join: Optional[_Join] = None
        self._joining = False
        # `_anchor` for the models of BUFFERS_MS and the delay: a join does
        # not move it once live has set it.
        self._fixed: Optional[int] = None
        self._unlogged: List[Dict[str, Any]] = []
        # A live object has come; the object at hand is fetched, before it.
        self._live = False
        self._catch_up = False
        self._jitter = 0.0
        # Objects whose packets wait for a PCR to place them: until two
        # give the rate, and after missing media (`_lost`), which no
        # rate spans; each with its `_catch_up`.
        self._held: List[Tuple[Any, int, List, bool]] = []
        self._hold = True
        self._lost = False
        self._loc: Optional[Tuple[int, int]] = None
        self._groups: 'collections.OrderedDict[int, int]' = (
            collections.OrderedDict())
        self._timeline: Dict[Tuple[int, int], int] = {}
        self._timeline_floor = 0
        self.total = _Window(self.buffers)
        self._win = _Window(self.buffers)

    # -- input --

    def push(self, payload, avail: int, group: Optional[int] = None,
             obj: Optional[int] = None, wall_us: Optional[int] = None,
             wall_ns: Optional[int] = None, rx_ns: Optional[int] = None,
             src: Optional[str] = None, at: Optional[int] = None) -> None:
        """One object of whole TS packets, available at `avail`, at
        `wall_ns` on the wall clock; `wall_us` is the publisher's wall
        clock for it (its draft-frindell timestamp), if known. `rx_ns`
        (its network arrival, wall clock) and `src` ("live" or "fetch")
        go to the arrival log. `at` is when it arrived, as `avail`, if it
        was held since."""
        self._wall = avail + self.wall_offset_ns if wall_ns is None else wall_ns
        self._rx_ns, self._src = rx_ns, src
        self._at = avail if at is None else at
        if self._unlogged:
            self.flush_log(avail)
        self._live = self._live or src != 'fetch'
        self._catch_up = not self._live
        self._off = self._wall - avail
        w = self._win
        if group is not None and obj is not None and self._location(
                group, obj, avail, w):
            self._hold = self._lost = True
        if wall_us is not None:
            self.e2e_source = 'frindell'
            self._e2e(self._wall - wall_us * 1000)
        taus = self._packets(payload, avail, w)
        if self._hold:
            self._held.append((payload, avail, taus, self._catch_up))
            return
        for held in self._held:
            self._release(*held)
        self._held = []
        self._release(payload, avail, taus, self._catch_up)

    def switch(self, init: Optional[bytes] = None) -> None:
        """The stream goes on in the next track, whose initialization
        data is `init`: its groups start over, and the packets the
        publisher dropped before its first random access point are no CC
        error."""
        self.switches += 1
        self._loc = None
        self._cc = {}
        self._psi = Psi()
        self._init = init
        self._feed_init()
        self._hold = self._lost = True
        self._groups.clear()
        self._timeline.clear()
        self._timeline_floor = 0

    def restart(self) -> None:
        """The publisher started the stream again: its groups, CCs and
        PSI start over, and its next PCR sets the clock again at its
        arrival, as the first did (one discontinuity). Packets still
        waiting for a PCR to place them are dropped. Counts go on, and
        the gap in the output is a break."""
        self._held = []
        self._loc = None
        self._cc = {}
        self._psi = Psi()
        self._feed_init()
        self._repcr = False
        self._last = None
        self._rate = None
        self._offset = 0
        self._tau = 0
        self._anchor = None
        self._hold = True
        self._lost = False
        self._groups.clear()
        self._timeline.clear()
        self._timeline_floor = 0
        for m in [*self.models.values(), self.model]:
            if m is not None:
                m.shift = 0
                m.late_since = None
        # A join's clock does not carry over.
        self._join = self._fixed = None
        self._set_joining()
        self.flush_log()
        self._win.discontinuities += 1

    def _feed_init(self) -> None:
        """The PAT and PMT of the initialization data into the PSI."""
        init, size = self._init, self.packet_size
        if not init or len(init) % size:
            return
        pre = size - TS_PACKET
        for i in range(pre, len(init), size):
            pid = ((init[i + 1] & 0x1F) << 8) | init[i + 2]
            if init[i] == 0x47 and (pid == 0 or pid == self._psi.pmt_pid):
                self._psi.feed(init, i, pid, init[i + 1] & 0x40)
        if self._psi.pcr_pid is not None:
            self.pcr_pid = self._psi.pcr_pid

    def timeline(self, records) -> None:
        """MSF media timeline records [media ms, [group, object], wall
        ms] (msf-01 §7.1.1): the publisher's wall clock per Location."""
        known, floor = self._timeline, self._timeline_floor
        for rec in records:
            try:
                (g, o), wall = rec[1], int(rec[2])
                g, o = int(g), int(o)
            except (TypeError, ValueError, IndexError):
                continue
            if not wall or g < floor or (g, o) in known:
                continue
            known[(g, o)] = wall
            if self.e2e_source != 'frindell' and o == 0:
                at = self._groups.get(g)
                if at is not None:
                    self.e2e_source = 'media-timeline'
                    self._e2e(at - wall * 1_000_000)
        if len(known) > _TIMELINE_GROUPS:
            # Keep the newest Locations; older records are skipped after.
            keep = sorted(known)[-_TIMELINE_GROUPS:]
            self._timeline = {k: known[k] for k in keep}
            self._timeline_floor = keep[0][0]

    def _e2e(self, ns: int) -> None:
        self._win.e2e.add(ns)

    def _location(self, g: int, o: int, avail: int, w: _Window) -> bool:
        """Count the object; True when objects before it are missing."""
        w.objects += 1
        last = self._loc
        self._loc = (g, o)
        missing = False
        if last is None or g > last[0]:
            w.groups += 1
            if last is not None:
                w.lost += o
                w.groups_missing += max(0, g - last[0] - 1)
                missing = o > 0 or g > last[0] + 1
            if o == 0:
                self._groups[g] = self._wall
                while len(self._groups) > _TIMELINE_GROUPS:
                    self._groups.popitem(last=False)
                wall = self._timeline.get((g, 0))
                if wall is not None and self.e2e_source != 'frindell':
                    self.e2e_source = 'media-timeline'
                    self._e2e(self._wall - wall * 1_000_000)
        elif g == last[0] and o > last[1] + 1:
            w.lost += o - last[1] - 1
            missing = True
        return missing

    def _packets(self, payload, avail: int, w: _Window) -> List:
        """CC, PCR and each packet's time since PCR0 in ns: None for one
        a later PCR places."""
        taus: List = []
        cc_map = self._cc
        n = len(payload)
        idx = self._idx
        size = self.packet_size
        for i in range(size - TS_PACKET, n - TS_PACKET + 1, size):
            b1 = payload[i + 1]
            pid = ((b1 & 0x1F) << 8) | payload[i + 2]
            b3 = payload[i + 3]
            af = b3 & 0x20 and payload[i + 4]
            disc = af and payload[i + 5] & 0x80
            if (pid == 0 or pid == self._psi.pmt_pid) and self._psi.feed(
                    payload, i, pid, b1 & 0x40):
                pcr_pid = self._psi.pcr_pid
                if pcr_pid is not None and pcr_pid != self.pcr_pid:
                    self._repcr = self._last is not None
                    self.pcr_pid = pcr_pid
            if b3 & 0x10 and pid != _NULL_PID:
                cc = b3 & 0x0F
                last = cc_map.get(pid)
                if last is not None and not disc:
                    if cc == last:
                        w.cc_dups += 1
                    elif cc != (last + 1) & 0x0F:
                        w.cc_errors[pid] += 1
                cc_map[pid] = cc
            if (af and af >= 7 and payload[i + 5] & 0x10
                    and (self.pcr_pid is None or pid == self.pcr_pid)):
                self.pcr_pid = pid
                tau = max(self._tau,
                          self._pcr(payload, i, idx, avail, bool(disc), w))
                if self._hold:
                    self._place_back(taus, tau)
                    self._hold = self._rate is None
                    self._lost = False
            elif self._hold:
                tau = None
            else:
                tau = self._tau
                rate, last_pcr = self._rate, self._last
                if rate is not None and last_pcr is not None:
                    tau = max(tau, _ns(last_pcr[0] + (idx - last_pcr[1])
                                       * rate))
            if tau is not None:
                self._tau = tau
            taus.append(tau)
            idx += 1
        w.packets += idx - self._idx
        self._idx = idx
        return taus

    def _place_back(self, taus: List, tau: int) -> None:
        """Place the packets held for this PCR (`taus` before it, then
        the held objects) back from it at the last known rate, no
        earlier than the last packet placed."""
        step = 0.0 if self._rate is None else self._rate * 1000 / 27
        floor = self._tau
        d = 0
        for lst in [taus] + [h[2] for h in reversed(self._held)]:
            for j in range(len(lst) - 1, -1, -1):
                if lst[j] is not None:
                    return
                d += 1
                lst[j] = max(floor, int(tau - d * step))

    def _pcr(self, b, i: int, idx: int, avail: int, disc: bool,
             w: _Window) -> int:
        raw = ((b[i + 6] << 25 | b[i + 7] << 17 | b[i + 8] << 9
                | b[i + 9] << 1 | b[i + 10] >> 7) * 300
               + ((b[i + 10] & 1) << 8 | b[i + 11]))
        w.pcrs += 1
        last = self._last
        if last is None:
            self._offset = -raw
            self._last = (0, idx, avail)
            self._anchor = avail
            live = self._live_pcr() if self._catch_up and self._live_pcr else None
            if live is not None:
                # Another PID's only if it can be of the same timebase.
                ahead = _ns((live[0] - raw) % _WRAP)
                if ahead < (_ns(_WRAP // 2) if live[2] == self.pcr_pid
                            else RESYNC_MS * 1_000_000):
                    self._anchor = live[1] - ahead
            if self._joining:
                self._follow(avail, 0)
            self._log(raw, avail, 0)
            return 0
        prev, at, prev_avail = last
        adj = raw + self._offset
        if adj < prev - _WRAP // 2:
            self._offset += _WRAP
            adj += _WRAP
        repcr, self._repcr = self._repcr, False
        ahead = _ns(adj - prev) > avail - prev_avail + _JUMP_NS
        if ahead and self._lost:
            ahead = _ns(adj) > avail - (self._anchor or 0) + _JUMP_NS
        if disc or repcr or adj < prev or ahead:
            w.discontinuities += 1
            expect = prev + int((idx - at) * (self._rate or 0))
            self._offset += expect - adj
            adj = expect
        else:
            gap = adj - prev
            w.pcr_gaps += 1
            w.pcr_gap_sum += gap
            w.pcr_gap_max = max(w.pcr_gap_max, gap)
            if idx > at and gap > 0 and not self._lost:
                self._rate = gap / (idx - at)
            d = (avail - prev_avail) - _ns(gap)
            self._jitter += (abs(d) - self._jitter) / 16
        self._last = (adj, idx, avail)
        tau = _ns(adj)
        if self._joining:
            self._follow(avail, tau)
        self._log(raw, avail, tau)
        return tau

    @property
    def live_pcr(self) -> Optional[_LivePcr]:
        """The first live PCR (27 MHz), its arrival, as `avail`, and PID,
        or None: the clock while a join's fetched objects come first."""
        return self._live_pcr

    @live_pcr.setter
    def live_pcr(self, fn: Optional[_LivePcr]) -> None:
        self._live_pcr = fn
        self._set_joining()

    def _set_joining(self) -> None:
        """Set `_joining`: the clock may still move, as no live PCR has set
        it yet, or _Join runs."""
        self._joining = self._join is not None or (
            self._live_pcr is not None and not self._live_clock)

    def _follow(self, avail: int, tau: int) -> None:
        """In a join, set the clock by the first live PCR, then have the
        playout's follow them."""
        if self._live_pcr is None or self._src not in (None, 'live'):
            return
        m = self.model
        behind = self._at - (self._anchor or 0) - tau
        if not self._live_clock:
            self._live_clock = True
            self._move(behind, avail)
            self._fixed = self._anchor
            behind = 0
            if m is not None:
                self._join = _Join(m.ns)
            self._set_joining()
        join = self._join
        if join is None or m is None:
            return
        by = join.add(self._at, behind)
        if by > 0:
            m.rebuffers += 1
            if m.last is not None and m.last > avail and by >= self.break_ns:
                # The output pauses before what it has queued.
                m.breaks += 1
                m.break_ns += by
                self._win.breaks.append((avail + self._off, by))
        self._move(by, avail)
        if join.over:
            self._join = None
            self._set_joining()

    def _move(self, by: int, now: int) -> None:
        """Move the clock by `by` ns, forward below 0, with what is queued
        and not yet due."""
        if not by:
            return
        self._anchor = (self._anchor or 0) + by
        self.queue = collections.deque(
            (due if due <= now else max(now, due + by), packet)
            for due, packet in self.queue)
        m = self.model
        if m is not None and m.last is not None and m.last > now:
            m.last = max(now, m.last + by)
        wall = now + self._off
        for rec in self._unlogged:
            if rec["release_ns"] > wall:
                rec["release_ns"] = max(wall, rec["release_ns"] + by)

    def pcr_wall_ns(self, raw: int) -> Optional[int]:
        """When the playout clock puts PCR `raw` (27 MHz), on the clock
        `avail` is read on, ns: the first PCR's arrival, or where a join
        moved it, plus the media time since it, without the playout buffer;
        None before a PCR.
        The PCRs seen so far set the timebase; nothing changes."""
        last = self._last
        if last is None:
            return None
        adj = raw + self._offset
        if adj < last[0] - _WRAP // 2:
            adj += _WRAP
        elif adj > last[0] + _WRAP // 2:
            adj -= _WRAP
        m = self.model
        return (self._anchor or 0) + _ns(adj) + (m.shift if m else 0)

    def _log(self, raw: int, avail: int, tau: int) -> None:
        if self.arrival_log is None:
            return
        m = self.model
        release = (None if m is None else
                   (self._anchor or 0) + m.ns + m.shift + tau + self._off)
        if release is not None and (self._catch_up or self._joining):
            release = max(release, avail + self._off)
        rec = {"pcr": raw, "arrival_ns": avail + self._off,
               "release_ns": release, "src": self._src, "rx_ns": self._rx_ns}
        if release is not None and self._joining:
            self._unlogged.append(rec)
            return
        self.flush_log()
        self._write_log(rec)

    def _write_log(self, rec: Dict[str, Any]) -> None:
        if self.arrival_log is not None:
            self.arrival_log.write(json.dumps(rec, separators=(',', ':'))
                                   + '\n')

    def flush_log(self, now: Optional[int] = None) -> None:
        """Write the arrival log's lines held back while a join may move
        their release: those released by `now`, or all."""
        n = 0
        for rec in self._unlogged:
            if now is not None and rec["release_ns"] > now + self._off:
                break
            self._write_log(rec)
            n += 1
        del self._unlogged[:n]

    # -- the model --

    def _release(self, payload, avail: int, taus: List[int],
                 catch_up: bool) -> None:
        if not taus:
            return
        w = self._win
        due0 = self._anchor or 0
        fixed = due0 if self._fixed is None else self._fixed
        if not catch_up:
            w.delay.add(avail - fixed - taus[0])
        for m in self.models.values():
            m.take(avail, fixed, taus, self.emit_late, self.break_ns, catch_up)
        m = self.model
        if m is None:
            return
        breaks = len(m.log)
        emit = self.emit_late or self._joining
        k = m.take(avail, due0, taus, emit, self.break_ns, catch_up)
        w.breaks.extend((at + self._off, d) for at, d in m.log[breaks:])
        depth = due0 + m.ns + m.shift + taus[-1] - avail
        lo, hi = w.depth_min, w.depth_max
        w.depth_min = depth if lo is None else min(lo, depth)
        w.depth_max = depth if hi is None else max(hi, depth)
        w.depth_sum += depth
        w.depth_n += 1
        emit = emit or catch_up
        if k and not emit:
            self.dropped += k
        if not self.release:
            return
        q = self.queue
        size = self.packet_size
        due0 += m.ns + m.shift
        for j, tau in enumerate(taus):
            if j < k:
                if not emit:
                    continue
                at = avail
            else:
                at = due0 + tau
            if q and at < q[-1][0]:
                at = q[-1][0]
            q.append((at, payload[j * size:(j + 1) * size]))

    # -- output --

    def due(self) -> Optional[int]:
        """When the next packet is due; None when none is queued."""
        return self.queue[0][0] if self.queue else None

    def pop(self, now: int) -> bytes:
        """The packets due by `now`, in order."""
        q = self.queue
        out = []
        while q and q[0][0] <= now:
            out.append(q.popleft()[1])
        return b''.join(out)

    # -- reports --

    def interval(self) -> Dict[str, Any]:
        """The counts since the last call, which start the next."""
        w = self._win
        out = self._report(w)
        t = self.total
        t.packets += w.packets
        t.cc_errors.update(w.cc_errors)
        t.cc_dups += w.cc_dups
        t.pcrs += w.pcrs
        t.pcr_gaps += w.pcr_gaps
        t.pcr_gap_sum += w.pcr_gap_sum
        t.pcr_gap_max = max(t.pcr_gap_max, w.pcr_gap_max)
        t.discontinuities += w.discontinuities
        t.delay.merge(w.delay)
        t.e2e.merge(w.e2e)
        if w.depth_min is not None and w.depth_max is not None:
            lo, hi = t.depth_min, t.depth_max
            t.depth_min = w.depth_min if lo is None else min(lo, w.depth_min)
            t.depth_max = w.depth_max if hi is None else max(hi, w.depth_max)
            t.depth_sum += w.depth_sum
            t.depth_n += w.depth_n
        for key in ('objects', 'lost', 'groups', 'groups_missing'):
            setattr(t, key, getattr(t, key) + getattr(w, key))
        t.breaks.extend(w.breaks)
        nxt = _Window(self.buffers)
        nxt.base = {ms: self._counts(ms) for ms in self.buffers}
        if self.model is not None:
            nxt.base[None] = self._counts(None)
        nxt.late0 = self.late
        nxt.cut_short0 = self.cut_short
        nxt.switches0 = self.switches
        self._win = nxt
        return out

    def summary(self) -> Dict[str, Any]:
        """The whole run; the open interval is folded in unreported."""
        self.interval()
        return self.totals()

    def totals(self) -> Dict[str, Any]:
        """The run up to the last interval."""
        t = self.total
        t.base = {ms: (0, 0, 0, 0) for ms in self.buffers}
        t.base[None] = (0, 0, 0, 0)
        return self._report(t)

    def _counts(self, ms) -> Tuple[int, int, int, int]:
        m = self.model if ms is None else self.models[ms]
        return ((0, 0, 0, 0) if m is None
                else (m.late, m.breaks, m.break_ns, m.rebuffers))

    def _delta(self, w: _Window, ms) -> Dict[str, Any]:
        late, breaks, bns, rebuffers = self._counts(ms)
        b = w.base.get(ms, (0, 0, 0, 0))
        return {"late": late - b[0], "breaks": breaks - b[1],
                "break_ms": round((bns - b[2]) / 1e6, 1),
                "rebuffers": rebuffers - b[3]}

    def _report(self, w: _Window) -> Dict[str, Any]:
        delay = w.delay.summary(0, 50, 99, 99.9, 100)
        playout = None
        if self.model is not None:
            playout = {"buffer_ms": self.buffer_ms,
                       "late_policy": 'emit' if self.emit_late else 'drop',
                       **self._delta(w, None),
                       "break_list": [
                           {"start_ns": s, "duration_ms": round(d / 1e6, 1)}
                           for s, d in w.breaks],
                       "depth_ms": None if not w.depth_n else {
                           "min": round((w.depth_min or 0) / 1e6, 1),
                           "mean": round(w.depth_sum / w.depth_n / 1e6, 1),
                           "max": round((w.depth_max or 0) / 1e6, 1)}}
        e2e = w.e2e.summary(50, 99, 100)
        return {
            "ts_packets": w.packets,
            "cc_errors": {str(pid): n for pid, n in sorted(w.cc_errors.items())},
            "cc_errors_total": sum(w.cc_errors.values()),
            "cc_dups": w.cc_dups,
            "pcr": {"pid": self.pcr_pid, "count": w.pcrs,
                    "interval_ms": None if not w.pcr_gaps else {
                        "mean": round(w.pcr_gap_sum / w.pcr_gaps / 27_000, 2),
                        "max": round(w.pcr_gap_max / 27_000, 2)},
                    "jitter_ms": round(self._jitter / 1e6, 3),
                    "discontinuities": w.discontinuities},
            "delay_ms": delay,
            "cushion_ms": None if delay is None else {
                "p999": max(0.0, delay["p999"] or 0.0),
                "p100": max(0.0, delay["p100"] or 0.0)},
            "playout": playout,
            "buffers": {str(ms): self._delta(w, ms) for ms in self.buffers},
            "objects": {"received": w.objects, "lost": w.lost,
                        "late": self.late - w.late0, "groups": w.groups,
                        "groups_missing": w.groups_missing,
                        "groups_cut_short": self.cut_short - w.cut_short0},
            "switches": self.switches - w.switches0,
            "reconnects": self.reconnects,
            "e2e_ms": None if e2e is None else {
                "source": self.e2e_source, "samples": w.e2e.n, **e2e},
        }
