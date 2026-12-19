"""What a burst of joining viewers does to those already watching, for
adaptive_bench --join-burst B,B,...

The watchers' objects are sorted by send time into SLICE_S slices around the
burst: BEFORE_SLICES before it, the burst's own, and one with the joiners
watching too. An object one watcher got and another did not counts as
missing, so a viewer that stalls shows up as well as one that loses objects.
"""
from __future__ import annotations

import datetime
import math
import time
from collections import Counter, deque
from typing import Any, Optional

from aiomoqt.types import ObjectStatus
from aiomoqt.utils.stats import send_time_us

SLICE_S = 5.0
BEFORE_SLICES = 6
AFTER_SLICES = 2
BEFORE_S = BEFORE_SLICES * SLICE_S
# Joiners leave this long after the burst starts.
LEAVE_S = AFTER_SLICES * SLICE_S + 1.0
# The watchers' figures are taken this long after it, late objects included.
COLLECT_S = LEAVE_S + 4.0
# A process that has not reported by then is given up on.
REPORT_BY_S = COLLECT_S + 10.0
# A burst starts this far into a group, and is set at least this far ahead.
INTO_GROUP = 0.75
LEAD_S = 0.5

_KEEP_US = int((BEFORE_S + COLLECT_S + 5.0) * 1e6)
# Delays are counted in bins of this many microseconds.
_BIN_US = 100
_NORMAL = (None, ObjectStatus.NORMAL)


def percentile(values: list, p: float) -> Optional[float]:
    """Nearest-rank percentile; None when empty."""
    if not values:
        return None
    s = sorted(values)
    return s[min(len(s) - 1, max(0, math.ceil(len(s) * p / 100) - 1))]


def _hist_percentile(hist: Counter, p: float) -> Optional[float]:
    """Nearest-rank percentile of binned delays, in ms; None when empty."""
    rank = math.ceil(hist.total() * p / 100)
    for b in sorted(hist):
        rank -= hist[b]
        if rank <= 0:
            return b * _BIN_US / 1000
    return None


def next_start(head: Optional[tuple], now: float) -> float:
    """When a burst asked for at `now` starts: INTO_GROUP of a group in, at
    least LEAD_S ahead. `head` is WatchLog.head(); without one, LEAD_S ahead."""
    soonest = now + LEAD_S
    if head is None:
        return soonest
    at, group_s = head
    start = at + INTO_GROUP * group_s
    return start + max(0, math.ceil((soonest - start) / group_s)) * group_s


class WatchLog:
    """Every object a worker's watchers got lately, how late its event loop
    ran, and when the main track's groups start."""

    def __init__(self, watchers: int, main: str) -> None:
        self.rows: list[deque] = [deque() for _ in range(watchers)]
        self.lag: deque = deque(maxlen=20_000)
        self.main = main
        self._head: Optional[tuple] = None
        self._group_s = 0.0

    def add(self, watcher: int, track: str, msg: Any, recv_us: int,
            group_id: Optional[int] = None) -> None:
        if getattr(msg, 'status', None) not in _NORMAL:
            return
        gid = getattr(msg, 'group_id', group_id)
        oid = msg.object_id
        send_us = send_time_us(getattr(msg, 'extensions', None), None, gid, oid)
        if send_us is None:
            return
        rows = self.rows[watcher]
        rows.append((send_us, recv_us - send_us, track, gid, oid))
        while rows[0][0] < send_us - _KEEP_US:
            rows.popleft()
        if oid == 0 and track == self.main:
            self._note_head(gid, recv_us, send_us)

    def _note_head(self, gid: int, recv_us: int, send_us: int) -> None:
        last = self._head
        if last is not None and gid <= last[0]:
            return
        if last is not None:
            self._group_s = (send_us - last[2]) / 1e6 / (gid - last[0])
        self._head = (gid, recv_us, send_us)

    def head(self) -> Optional[tuple]:
        """(time.monotonic() the newest group's first object came, seconds
        per group), or None until two groups have started."""
        if self._head is None or self._group_s <= 0:
            return None
        age = time.time() - self._head[1] / 1e6
        return time.monotonic() - age, self._group_s

    def take(self, t: float) -> dict:
        """The slices around a burst at time.monotonic() `t`: per (slice,
        track) the objects any watcher got, those each got, and the delays;
        per slice the loop's worst lag in ms."""
        start_us = (time.time() - (time.monotonic() - t)) * 1e6
        ids: dict = {}
        hists: dict = {}
        for i, rows in enumerate(self.rows):
            for send_us, delay, track, gid, oid in rows:
                k = math.floor((send_us - start_us) / (SLICE_S * 1e6))
                if not -BEFORE_SLICES <= k < AFTER_SLICES:
                    continue
                got = ids.setdefault((k, track), [set() for _ in self.rows])[i]
                if (gid, oid) not in got:
                    got.add((gid, oid))
                    hists.setdefault((k, track), Counter())[delay // _BIN_US] += 1
        lag: dict = {}
        for at, late in self.lag:
            k = math.floor((at - t) / SLICE_S)
            if -BEFORE_SLICES <= k < AFTER_SLICES:
                lag[k] = max(lag.get(k, 0.0), late * 1000)
        return {'watchers': len(self.rows), 'lag_ms': lag,
                'cells': {key: (len(set().union(*got)), [len(g) for g in got], hists[key])
                          for key, got in ids.items()}}


class Joiner:
    """One joining viewer's record, timed from the burst's start `t`."""

    def __init__(self, main: str, stats: dict, t: float, cached: bool) -> None:
        self.main, self.stats, self.t, self.cached = main, stats, t, cached
        self.sub_ms: Optional[float] = None
        self.first_ms: Optional[float] = None
        self.key_ms: Optional[float] = None
        self.error: Optional[str] = None
        self.cached_bytes = 0
        # First live Location and cached Locations, per track.
        self._live: dict = {}
        self._cached: dict = {name: set() for name in stats}
        self._newest_us = 0

    def since_ms(self) -> float:
        return (time.monotonic() - self.t) * 1000

    def _got(self, track: str, msg: Any, at: tuple) -> None:
        if self.first_ms is None:
            self.first_ms = self.since_ms()
        if track == self.main:
            if self.key_ms is None and at[1] == 0:
                self.key_ms = self.since_ms()
            self._newest_us = max(self._newest_us, send_time_us(
                getattr(msg, 'extensions', None), None, *at) or 0)

    def live(self, track: str, msg: Any, size: int, recv_us: int,
             group_id: Optional[int] = None, subgroup_id: Optional[int] = None) -> None:
        self.stats[track].on_object(msg, size, recv_us, group_id, subgroup_id)
        if getattr(msg, 'status', None) not in _NORMAL:
            return
        at = (getattr(msg, 'group_id', group_id), msg.object_id)
        first = self._live.get(track)
        if first is None or at < first:
            self._live[track] = at
        self._got(track, msg, at)

    def from_cache(self, track: str, msg: Any, size: int, *_: Any) -> None:
        if msg.status not in _NORMAL:
            return
        at = (msg.group_id, msg.object_id)
        self._cached[track].add(at)
        self.cached_bytes += size
        self._got(track, msg, at)

    def _lost(self) -> int:
        """Objects lost live, and those of the joined group neither the
        cache nor the subscription brought."""
        lost = sum(s.total_lost for s in self.stats.values())
        if self.cached:
            for track, (gid, oid) in self._live.items():
                held = {o for g, o in self._cached[track] if g == gid and o < oid}
                lost += oid - len(held)
        return lost

    def record(self) -> dict:
        if self.error is None and self.main not in self._live:
            self.error = 'no live media'
        return {'sub_ms': self.sub_ms, 'first_ms': self.first_ms,
                'key_ms': self.key_ms, 'error': self.error, 'lost': self._lost(),
                'cached': sum(map(len, self._cached.values())),
                'cached_bytes': self.cached_bytes,
                'behind_ms': (time.time() * 1000 - self._newest_us / 1000
                              if self._newest_us else None)}


def _ms(v: Optional[float]) -> str:
    return 'n/a' if v is None else f'{v:.1f}'


class BurstResult:
    """One burst of `b` joins at time.monotonic() `t`, filled from the
    processes' reports."""

    def __init__(self, b: int, t: float, group_s: Optional[float], cached: bool,
                 watching: set, joining: set) -> None:
        self.b, self.t, self.group_s, self.cached = b, t, group_s, cached
        self.start = time.time() + (t - time.monotonic())
        self.fault: Optional[str] = None
        self.sessions_lost = 0
        self.joins: list = []
        self._waiting = {('burst_watch', w) for w in watching} | {
            ('burst_joins', w) for w in joining}
        self._watch: list = []

    def take(self, msg: dict) -> None:
        key = (msg['kind'], msg['worker_id'])
        if msg['t'] != self.t or key not in self._waiting:
            return
        self._waiting.discard(key)
        if msg['kind'] == 'burst_joins':
            self.joins += msg['joins']
        else:
            self._watch.append(msg)
            self.sessions_lost += msg['sessions_lost']

    @property
    def complete(self) -> bool:
        return not self._waiting

    @property
    def unreported(self) -> int:
        return len(self._waiting)

    def window(self, lo: int, hi: int, track: Optional[str] = None) -> dict:
        """The watchers' figures over slices lo to hi (exclusive), on one
        track or all."""
        keys = {k for m in self._watch for k in m['cells']
                if lo <= k[0] < hi and track in (None, k[1])}
        hist: Counter = Counter()
        missing = 0
        for key in keys:
            sent = max(m['cells'][key][0] for m in self._watch if key in m['cells'])
            for m in self._watch:
                _, got, h = m['cells'].get(key, (0, [0] * m['watchers'], {}))
                missing += sum(sent - n for n in got)
                hist.update(h)
        lag = [v for m in self._watch for k, v in m['lag_ms'].items() if lo <= k < hi]
        return {'from_s': lo * SLICE_S, 'to_s': hi * SLICE_S, 'objects': hist.total(),
                'missing': missing, 'worst_ms': _hist_percentile(hist, 100),
                'p99_ms': _hist_percentile(hist, 99), 'load_lag_ms': max(lag, default=None)}

    @property
    def before(self) -> dict:
        return self.window(-BEFORE_SLICES, 0)

    @property
    def after(self) -> dict:
        return self.window(0, 1)

    @property
    def added_ms(self) -> Optional[float]:
        """What the burst added to the watchers' worst delay."""
        a, b = self.after['worst_ms'], self.before['worst_ms']
        return None if a is None or b is None else a - b

    def invalid(self) -> Optional[str]:
        """Why the burst measured nothing, else None."""
        if self.unreported:
            return f'{self.unreported} load processes did not report'
        if not self.before['objects'] or not self.after['objects']:
            return 'the watchers received no timed objects'
        if all(j['first_ms'] is None for j in self.joins):
            return 'no joiner received an object'
        return None

    def record(self) -> dict:
        """The result as JSON-ready figures."""
        tracks = sorted({k[1] for m in self._watch for k in m['cells']})
        times = {key: [j[key] for j in self.joins if j[key] is not None]
                 for key in ('sub_ms', 'first_ms', 'key_ms', 'behind_ms')}
        return {
            'b': self.b, 'start_unix': round(self.start, 3), 'cached': self.cached,
            'group_s': self.group_s, 'fault': self.fault, 'invalid': self.invalid(),
            'watchers': sum(m['watchers'] for m in self._watch),
            'before': self.before, 'after': self.after,
            'later': self.window(1, AFTER_SLICES), 'added_worst_ms': self.added_ms,
            'slices': [self.window(k, k + 1) for k in range(-BEFORE_SLICES, AFTER_SLICES)],
            'tracks': {n: {'before': self.window(-BEFORE_SLICES, 0, n),
                           'after': self.window(0, 1, n)} for n in tracks},
            'sessions_lost': self.sessions_lost,
            'joined': sum(j['error'] is None for j in self.joins),
            'failed': self.b - sum(j['error'] is None for j in self.joins),
            'errors': dict(Counter(j['error'] for j in self.joins if j['error'])),
            'no_key_frame': self.b - len(times['key_ms']),
            **{key: {'p50': percentile(v, 50), 'p99': percentile(v, 99),
                     'max': max(v, default=None)} for key, v in times.items()},
            'lost': sum(j['lost'] for j in self.joins),
            'cached_objects': sum(j['cached'] for j in self.joins),
            'cached_bytes': sum(j['cached_bytes'] for j in self.joins),
        }

    def lines(self) -> list:
        """The result as printed."""
        r = self.record()
        b, a, later = r['before'], r['after'], r['later']
        when = datetime.datetime.fromtimestamp(
            self.start, datetime.timezone.utc).strftime('%H:%M:%S.%f')[:-3] + ' UTC'
        into = (f", {INTO_GROUP * self.group_s:.2f} s into a {self.group_s:.2f} s group"
                if self.group_s else '')
        bad = r['invalid'] or self.fault
        key, sub = r['key_ms'], r['sub_ms']
        out = [
            f"  Burst:       {self.b} joining at {when}{into}, "
            f"{'with' if self.cached else 'without'} cached media"
            + (f" ({bad})" if bad else ''),
            f"    Watching:  {r['watchers']} viewers, worst/p99 delay "
            f"{_ms(b['worst_ms'])}/{_ms(b['p99_ms'])} ms in the {BEFORE_S:.0f} s before, "
            f"{_ms(a['worst_ms'])}/{_ms(a['p99_ms'])} ms in the {SLICE_S:.0f} s after "
            f"(worst {'n/a' if self.added_ms is None else f'{self.added_ms:+.1f}'} ms), "
            f"{_ms(later['worst_ms'])}/{_ms(later['p99_ms'])} ms in the next {SLICE_S:.0f} s",
            f"               missing objects {b['missing']} before, "
            f"{a['missing'] + later['missing']} after; {r['sessions_lost']} sessions lost; "
            f"load host's loop lag {_ms(b['load_lag_ms'])} ms before, "
            f"{_ms(a['load_lag_ms'])} ms after",
            f"    Joining:   {r['joined']} joined, {r['failed']} failed; first key frame "
            f"p50/p99/max {_ms(key['p50'])}/{_ms(key['p99'])}/{_ms(key['max'])} ms, "
            f"{r['no_key_frame']} never got one; SUBSCRIBE_OK p50/p99 "
            f"{_ms(sub['p50'])}/{_ms(sub['p99'])} ms",
            f"               {r['cached_objects']} cached objects, "
            f"{r['cached_bytes'] / 1e6:.1f} MB; {r['lost']} objects lost; at most "
            f"{_ms(r['behind_ms']['max'])} ms behind live when leaving",
        ]
        out += [f"               {n} x {why}" for why, n in sorted(r['errors'].items())]
        return out
