"""sub_media --ts-playout through a join, on a simulated clock: the receiver
(MsftsTrackSubscriber with a fill) and the playout (TsPlayout), fed objects
at given arrival times. Whatever the join, the link or the source does, the
output settles at the set delay behind what arrives, and no packet that can
be played is dropped."""
import io
import json
import random
import struct

import pytest

from aiomoqt.media import msfts
from aiomoqt.media.tsplayout import TsPlayout
from aiomoqt.tests.test_msfts import ts
from aiomoqt.tests.test_msfts_fill import _FillSession, _obj, _ok, _settle

_PCR_S = 27_000_000
_T0 = 1000.0
_PID, _PID2, _DATA = 0x100, 0x200, 0x1F0
_STEP = 0.01                        # media per object
_PACKETS = 7


def _payload(k, pcrs):
    """Object k: a PCR of each (PID, ticks) in `pcrs`, then packets that
    name it."""
    out = [ts(pid, b'\x11' * 176, cc=k & 15, pcr=t % (300 << 33))
           for pid, t in pcrs]
    return b''.join(out + [
        ts(_DATA, struct.pack('!I', k) + b'\x22' * 180, cc=0)
        for _ in range(_PACKETS - len(out))])


class _Run:
    """`head` objects of the open group are out when SUBSCRIBE_OK comes at
    _T0. `fill(k)` and `live(k)` are when fill and live object k arrive, in
    seconds after it, None for never; `edge(k)` is when a viewer at the live
    edge gets it. `out[k]` is when object k was put out."""

    def __init__(self, monkeypatch, *, delay=0.3, head=50, seconds=12.0,
                 fill=lambda k: 0.01 + k * 1e-4, live=None, pcrs=None,
                 pcr_pid=None, log=None):
        self.now, self.head = _T0, head
        monkeypatch.setattr(msfts, '_loop_time', lambda: self.now)
        p = self.player = TsPlayout(
            None if delay is None else int(delay * 1000), pcr_pid=pcr_pid,
            arrival_log=log)
        self.out, self.pushed = {}, 0
        s = _FillSession(18)

        def on_frame(f, _g, _o):
            self.pushed += 1
            p.push(f.payload, int(self.now * 1e9), _g, _o,
                   wall_ns=int(self.now * 1e9), rx_ns=f.rx_ns, src=f.src,
                   at=f.at_ns)
        sub = self.sub = msfts.MsftsTrackSubscriber(s, 'ns', 't', fill=True,
                                                    on_frame=on_frame)
        sub.playout, sub.fill_limit_s = delay is not None, delay or 0.5
        p.live_pcr = lambda: sub.live_pcr
        live = live or self.edge
        pcrs = pcrs or (lambda k: [(_PID, round(k * _STEP * _PCR_S))])
        sub._fill_start(_ok(3, head - 1))
        rid, cb = next(iter(s.handlers.items()))
        events = sorted(
            (at, k) for k in range(head + round(seconds / _STEP))
            for at in [fill(k) if k < head else live(k)] if at is not None)
        left = sum(k < head for _, k in events)
        first_live = min(at for at, k in events if k >= head)
        for at, k in events:
            # The timers the event loop would run before this arrival.
            while True:
                due = [(t, f) for t, f in (
                    (first_live + sub.fill_limit_s if not sub._fill_over
                     and first_live < at else None, sub._give_up_fill),
                    (None if sub._due is None else sub._due - _T0,
                     sub._on_timer)) if t is not None and t < at]
                if not due:
                    break
                t, f = min(due, key=lambda x: x[0])
                self._play(t)
                f()
            self._play(at)
            msg = _obj(3, k, _payload(k, pcrs(k)))
            us = int(self.now * 1e6)
            if k >= head:
                sub._on_object(msg, 1316, us, 3, 0)
            else:
                cb(msg, 1316, us, rid)
                left -= 1
                if not left and fill(head - 1) is not None \
                        and sub._fill_rid is not None:
                    sub._fill_rid = None            # its stream ended
                    sub._end_fill()
        self._play(1e6)
        p.flush_log()

    def edge(self, k):
        return (k + 1 - self.head) * _STEP

    def _play(self, until):
        p = self.player
        while p.due() is not None and p.due() / 1e9 - _T0 <= until:
            at = max(p.due() / 1e9, self.now)
            data = p.pop(int(at * 1e9) + 1)
            for i in range(0, len(data), 188):
                if (data[i + 1] & 0x1F) << 8 | data[i + 2] == _DATA:
                    k = struct.unpack('!I', data[i + 4:i + 8])[0]
                    assert k >= max(self.out, default=0)
                    self.out[k] = at - _T0
        if until < 1e6:
            self.now = max(self.now, _T0 + until)

    def behind(self, first=8.0, last=1e6, edge=None):
        """Least and most that objects at the edge in [first, last) s went
        out after it."""
        edge = edge or self.edge
        late = [at - edge(k) for k, at in self.out.items()
                if first <= self.edge(k) < last]
        assert late
        return min(late), max(late)

    def missing(self, first):
        """Objects from `first` that never went out."""
        return [k for k in range(first, max(self.out)) if k not in self.out]


def _check(run, delay, *, first=0, tolerance=0.02):
    """All from object `first` went out, and the delay is the set one."""
    assert min(run.out) == first and not run.missing(first)
    assert run.player.dropped == 0 and run.player._join is None
    lo, hi = run.behind()
    assert delay - 0.02 <= lo and hi <= delay + tolerance, (lo, hi)
    _settle()


async def test_nothing_of_the_fill_comes(monkeypatch):
    """Live waits for it as long as it may, which is not added to the
    delay."""
    run = _Run(monkeypatch, fill=lambda k: None)
    assert run.behind(0, 2)[1] <= 0.32
    _check(run, 0.3, first=50)


@pytest.mark.parametrize('delay', [0.05, 0.12, 0.3, 1.0, 3.0])
async def test_the_whole_start_comes_first(monkeypatch, delay):
    run = _Run(monkeypatch, delay=delay, seconds=20)
    assert run.out[0] <= max(0.05, delay - 0.45)
    assert not run.missing(0) and run.player.dropped == 0
    lo, hi = run.behind(15)
    assert delay - 0.02 <= lo and hi <= delay + 0.02, (lo, hi)
    _settle()


@pytest.mark.parametrize('held', [0.1, 0.45, 0.9])
@pytest.mark.parametrize('rate', [1.25, 5.0])
@pytest.mark.parametrize('slow_fill', [False, True])
async def test_live_held_up_by_the_join_catches_up(monkeypatch, held, rate,
                                                   slow_fill):
    """The fill takes `held` s, live follows it `rate` times as fast as it
    was sent until it has caught up. The fill is used, however long."""
    def live(k):
        edge = (k - 49) * _STEP
        return max(edge, held + edge / rate)
    run = _Run(monkeypatch, live=live, seconds=16, fill=(
        lambda k: (k + 1) * held / 50) if slow_fill else
        lambda k: 0.01 + k * 1e-4)
    assert not run.missing(0) and run.player.dropped == 0
    lo, hi = run.behind(12)
    assert 0.28 <= lo and hi <= 0.32, (lo, hi)
    _settle()


@pytest.mark.parametrize('peak', [0.2, 0.45, 0.9])
async def test_live_falls_behind_before_it_catches_up(monkeypatch, peak):
    """As a connection speeds up: the first live object comes at once, those
    after it up to `peak` late, then on time again."""
    def live(k):
        edge = (k - 49) * _STEP
        return max(edge, edge + peak * min(1.0, edge / 0.3)
                   - max(0.0, edge - 0.3) * 0.8)
    _check(_Run(monkeypatch, live=live), 0.3)


@pytest.mark.parametrize('peak', [0.5, 1.0])
@pytest.mark.parametrize('over', [0.5, 1.0, 1.5, 2.5])
@pytest.mark.parametrize('back', [0.2, 1.0, 100.0])
async def test_live_falls_behind_slowly(monkeypatch, peak, over, back):
    """`peak` s over `over` s, then `back` s less each second: the delay
    does not stay longer."""
    def live(k):
        edge = (k - 49) * _STEP
        return edge + max(0.0, peak * min(1.0, edge / over)
                          - max(0.0, edge - over) * back)
    last = [0.0]

    def in_order(k):
        last[0] = max(last[0], live(k))
        return last[0]
    _check(_Run(monkeypatch, live=in_order, seconds=16), 0.3)


def _freeze(run, after=0.5):
    """The longest pause in the output from `after` s on."""
    at = sorted(t for t in run.out.values() if t >= after)
    return max(b - a for a, b in zip(at, at[1:]))


@pytest.mark.parametrize('pause', [0.1, 0.25, 0.4, 0.9, 3.0])
@pytest.mark.parametrize('after', [0.0, 1.0, 1.7, 1.95, 2.1])
async def test_the_source_pauses_during_the_join(monkeypatch, pause, after):
    """Its media goes on where it stopped. A pause the delay covers changes
    nothing; a longer one costs one re-buffer and no packet."""
    def live(k):
        edge = (k - 49) * _STEP
        return edge + (pause if edge > after else 0)
    run = _Run(monkeypatch, live=live, seconds=16)
    p = run.player
    if after > 2 and pause > 0.3:
        return _settle()            # the join was over: as at any time
    assert not run.missing(0) and p.dropped == 0
    lo, hi = run.behind(12)
    if after == 0.0:                # it has the clock start later
        assert pause + 0.28 <= lo and hi <= pause + 0.32
    elif pause < 0.3:
        assert 0.28 <= lo and hi <= 0.32 and p.model.rebuffers == 0
        assert _freeze(run) < 0.05
    else:
        assert pause + 0.28 <= lo and hi <= pause + 0.34, (lo, hi)
        assert p.model.rebuffers == 1
        # One while nothing comes, one for the buffer.
        assert p.model.breaks == 2 if pause >= 0.5 else p.model.breaks >= 1
    _settle()


@pytest.mark.parametrize('delay, outage, at', [
    (3.0, 2.5, 6.0), (3.0, 2.5, 8.5), (3.0, 4.0, 4.0), (3.0, 4.0, 7.5),
    (1.0, 4.0, 2.5), (0.3, 0.5, 0.5), (0.3, 2.0, 1.0), (0.3, 0.25, 1.5)])
async def test_an_outage_does_not_lengthen_the_delay(monkeypatch, delay,
                                                     outage, at):
    """Live stops for `outage` s, then comes all at once and on time."""
    def live(k):
        edge = (k - 49) * _STEP
        return at + outage if at <= edge < at + outage else edge
    run = _Run(monkeypatch, delay=delay, live=live, seconds=22)
    lo, hi = run.behind(18)
    assert delay - 0.02 <= lo and hi <= delay + 0.02, (lo, hi)
    assert run.player.model.rebuffers == 0
    if outage < delay:
        assert not run.missing(0) and _freeze(run) < 0.05
    _settle()


@pytest.mark.parametrize('seed', range(8))
async def test_random_outages_do_not_lengthen_the_delay(monkeypatch, seed):
    rnd = random.Random(seed)
    delay = rnd.choice((0.1, 0.3, 1.0, 3.0))
    outs = [(t, t + rnd.uniform(0.1, 3)) for t in
            (rnd.uniform(0.2, 11) for _ in range(rnd.randint(2, 5)))]

    def live(k):
        at = (k - 49) * _STEP
        while any(a <= at < b for a, b in outs):
            at = max(b for a, b in outs if a <= at < b)
        return at
    run = _Run(monkeypatch, delay=delay, live=live, seconds=26)
    lo, hi = run.behind(22)
    assert delay - 0.02 <= lo and hi <= delay + 0.05, (delay, outs, lo, hi)
    _settle()


@pytest.mark.parametrize('burst, delay', [(0.18, 0.15), (0.2, 0.3),
                                          (0.36, 0.3), (0.5, 0.3)])
@pytest.mark.parametrize('phase', [0.1, 0.9])
@pytest.mark.parametrize('cut', [0.0, 0.5, 0.9])
async def test_a_source_that_sends_in_bursts(monkeypatch, burst, delay, phase,
                                             cut):
    """Every `burst` s all that is new since. The join falls at `phase` of
    it, and live starts `cut` into a burst."""
    per = round(burst / _STEP)

    def live(k):
        return (1 - phase) * burst + (k - 50 + round(cut * per)) // per * burst
    run = _Run(monkeypatch, delay=delay, live=live, seconds=16)
    assert not run.missing(0) and run.player.dropped == 0
    if burst < delay:
        assert run.player.model.rebuffers == 0 and _freeze(run) < 0.05
    _settle()


@pytest.mark.parametrize('jitter', [0.02, 0.1, 0.25])
@pytest.mark.parametrize('seed', range(4))
async def test_jitter_within_the_delay(monkeypatch, jitter, seed):
    """Nothing is dropped, and the output does not stop."""
    rnd, at = random.Random(seed), 0.0
    arrivals = []
    for k in range(1600):
        at = max(at, (k + 1) * _STEP + rnd.uniform(0, jitter))
        arrivals.append(at)
    run = _Run(monkeypatch, live=lambda k: arrivals[k - 50], seconds=16)
    assert _freeze(run) < 0.05 and run.player.model.rebuffers == 0
    _check(run, 0.3, tolerance=jitter + 0.02)


@pytest.mark.parametrize('offset', [0, 5 * _PCR_S, 3600 * _PCR_S,
                                    (300 << 33) - _PCR_S])
@pytest.mark.parametrize('turn', [0, 1])
@pytest.mark.parametrize('pcr_pid', [None, _PID2])
@pytest.mark.parametrize('fill_at', [0.001, 0.1])
async def test_several_programs(monkeypatch, offset, turn, pcr_pid, fill_at):
    """Two programs, the second's timebase `offset` ahead, PCRs in turn; the
    join falls 2 s into a group, the fill comes before or after live."""
    def pcrs(k):
        t = round(k * _STEP * _PCR_S)
        return [(_PID, t)] if (k + turn) % 2 == 0 else [(_PID2, t + offset)]
    run = _Run(monkeypatch, head=200, pcrs=pcrs, pcr_pid=pcr_pid,
               fill=lambda k: fill_at + k * 1e-5)
    _check(run, 0.3, tolerance=0.03)


@pytest.mark.parametrize('offset', [-1.0, 0.1, 1.0, 5.0, 9.0, 3600.0])
@pytest.mark.parametrize('fill_at', [0.001, 0.02])
async def test_another_program_s_clock_does_not_hold_the_start(
        monkeypatch, offset, fill_at):
    """Both have a PCR in every object, the clock's the second."""
    def pcrs(k):
        t = k * 270_000 + _PCR_S
        return [(_PID, t + round(offset * _PCR_S)), (_PID2, t)]
    run = _Run(monkeypatch, head=200, pcrs=pcrs, pcr_pid=_PID2,
               fill=lambda k: fill_at + k * 1e-5)
    assert run.out[0] < 0.05
    _check(run, 0.3)


@pytest.mark.parametrize('gone', [0, 100, 199])
async def test_a_program_that_ends_within_the_fill(monkeypatch, gone):
    """The second program's PCRs stop before live: the fill still counts."""
    def pcrs(k):
        t = round(k * _STEP * _PCR_S)
        return [(_PID, t)] + ([(_PID2, t)] if k <= gone else [])
    run = _Run(monkeypatch, head=200, pcrs=pcrs)
    assert run.out[0] < 0.05
    _check(run, 0.3)


@pytest.mark.parametrize('fill_at', [0.001, 0.02])
async def test_the_clock_s_program_ends_within_the_fill(monkeypatch, fill_at):
    """PCRs go on in another PID, on the same timebase."""
    run = _Run(monkeypatch, head=200, fill=lambda k: fill_at + k * 1e-5,
               pcrs=lambda k: [(_PID if k < 100 else _PID2,
                                round(k * _STEP * _PCR_S))])
    assert run.out[0] < 0.05 and not run.missing(0)
    lo, hi = run.behind()
    assert 0.28 <= lo and hi <= 0.32, (lo, hi)
    _settle()


async def test_the_clock_s_program_ends_and_another_is_elsewhere(monkeypatch):
    """The other program's timebase is an hour ahead: it says nothing, and
    the fill's arrival counts."""
    run = _Run(monkeypatch, head=200, fill=lambda k: 0.02 + k * 1e-5,
               pcrs=lambda k: [(_PID, k * 270_000) if k < 100 else
                               (_PID2, (k + 360_000) * 270_000)])
    assert not run.missing(0)
    lo, hi = run.behind()
    assert 2.2 <= lo and hi <= 2.4, (lo, hi)
    _settle()


@pytest.mark.parametrize('fill_at', [0.001, 0.1])
@pytest.mark.parametrize('pcr_pid', [None, _PID2])
async def test_the_analysis_alone_counts_from_live(monkeypatch, fill_at,
                                                   pcr_pid):
    """No playout; every tenth live object 250 ms late."""
    def live(k):
        return max((j - 49) * _STEP + (0.25 if j % 10 == 5 else 0)
                   for j in range(max(50, k - 30), k + 1))
    run = _Run(monkeypatch, delay=None, live=live, head=50, seconds=5,
               fill=lambda k: fill_at + k * 1e-5, pcr_pid=pcr_pid,
               pcrs=lambda k: [(_PID, k * 270_000), (_PID2, k * 270_000)])
    out = run.player.summary()
    assert 200 <= out['delay_ms']['p50'] <= 260, out['delay_ms']
    assert 240 <= out['cushion_ms']['p100'] <= 260
    assert out['buffers']['100']['late'] > 2000
    assert out['buffers']['300']['late'] == 0
    _settle()


async def test_a_stalled_fill_that_comes_in_time_is_used(monkeypatch):
    run = _Run(monkeypatch, fill=lambda k: 0.02 if k < 8 else 0.25)
    _check(run, 0.3)


async def test_sparse_pcrs(monkeypatch):
    run = _Run(monkeypatch, delay=0.12, pcrs=lambda k: [
        (_PID, round(k * _STEP * _PCR_S))] if k % 10 == 0 else [])
    _check(run, 0.12, tolerance=0.1)


async def test_a_link_slower_than_the_stream_ends_the_join(monkeypatch):
    run = _Run(monkeypatch, live=lambda k: (k - 49) * 0.0125, seconds=20)
    assert run.player._join is None and run.player.dropped > 0
    _settle()


async def test_peaks_within_the_delay_after_the_join(monkeypatch):
    """250 ms late once a second, on a delay of 300."""
    def live(k):
        edge = (k - 49) * _STEP
        return max(edge, edge // 1 + 0.25)
    _check(_Run(monkeypatch, live=live, seconds=20), 0.3, tolerance=0.27)


async def test_the_reports_do_not_depend_on_the_set_delay(monkeypatch):
    """Live held up by the join, then a 150 ms spike every 0.5 s: the other
    buffer sizes and the delay read the same at every set delay."""
    def live(k):
        edge = (k - 49) * _STEP
        spike = 0.15 if edge % 0.5 < 0.05 else 0.0
        return max(edge + spike, 0.45 + edge / 5)
    seen = []
    for delay in (0.3, 1.0, 3.0):
        run = _Run(monkeypatch, delay=delay, live=live, seconds=8)
        p = run.player
        seen.append(({ms: (m.late, m.breaks) for ms, m in p.models.items()},
                     p.interval()['delay_ms']))
        _settle()
    assert seen[0] == seen[1] == seen[2]
    assert seen[0][1] is not None


async def test_a_rebuffer_is_a_break(monkeypatch):
    """Live peaks at 450 ms late every second, so packets are queued when
    the clock moves back."""
    last = [0.0]

    def live(k):
        edge = (k - 49) * _STEP
        last[0] = max(last[0], edge + max(0, 0.45 - (edge + 0.5) % 1 * 0.8))
        return last[0]
    run = _Run(monkeypatch, live=live, seconds=12)
    at = sorted(run.out.values())
    gaps = [b - a for a, b in zip(at, at[1:]) if b - a >= 0.2]
    out = run.player.summary()['playout']
    assert out['rebuffers'] == out['breaks'] == len(gaps) == 1
    assert len(out['break_list']) == 1
    assert out['break_ms'] / 1000 == pytest.approx(gaps[0], abs=0.02)
    _settle()


async def test_late_packets_of_the_join_go_out_and_count(monkeypatch):
    run = _Run(monkeypatch, live=lambda k: (k - 49) * _STEP + (
        0.45 if 0.2 < (k - 49) * _STEP < 1 else 0), seconds=6)
    p = run.player
    assert p.dropped == 0 and not run.missing(0) and p.model.late > 300
    _settle()


@pytest.mark.parametrize('lost', range(80, 200, 5))
async def test_missing_media_is_one_break(monkeypatch, lost):
    """Live 450 ms late at first, then on time; 300 ms of it never come, at
    times around the clock's moves. It counts also where a move shortens
    the pause in the output."""
    def live(k):
        edge = (k - 49) * _STEP
        return (None if lost <= k < lost + 30
                else max(edge, 0.45 + edge / 5))
    run = _Run(monkeypatch, live=live, seconds=5)
    assert run.player.model.breaks == 1
    _settle()


@pytest.mark.parametrize('live', [
    lambda edge: max(edge, 0.45 + edge / 5),
    lambda edge: edge + (0.45 if 0.2 < edge < 1 else 0),
    lambda edge: edge + (0.9 if edge > 1 else 0)],
    ids=['catching up', 'late for a while', 'a pause'])
async def test_the_arrival_log_has_the_final_release(monkeypatch, live):
    """Also of what the clock moved while it was queued, and of what was
    late."""
    log = io.StringIO()
    run = _Run(monkeypatch, seconds=6, log=log,
               live=lambda k: live((k - 49) * _STEP))
    recs = [json.loads(ln) for ln in log.getvalue().splitlines()]
    assert len(recs) == run.pushed
    for k, rec in enumerate(recs):
        assert rec['pcr'] == round(k * _STEP * _PCR_S)
        assert rec['release_ns'] / 1e9 - _T0 == pytest.approx(
            run.out[k], abs=0.012), k
    _settle()


async def test_a_pause_after_the_clock_moved(monkeypatch):
    """Live catches up by 400 ms, then the source pauses for 500."""
    def live(k):
        edge = (k - 49) * _STEP
        return max(edge, 0.4 + edge / 5) + (0.5 if edge > 1.6 else 0)
    run = _Run(monkeypatch, live=live, seconds=14)
    assert not run.missing(0) and run.player.dropped == 0
    assert run.player.model.rebuffers == 1
    _settle()


async def test_rebuilt_objects_do_not_hold_the_clock():
    """Every tenth is rebuilt from FEC, 250 ms after the others."""
    p, base = TsPlayout(300), 10 ** 12
    p.live_pcr = lambda: None
    for k in range(400):
        fec = k % 10 == 5
        at = base + (k * 10 + max(0, 200 - k) + 250 * fec) * 1_000_000
        p.push(_payload(k, [(_PID, k * 270_000)]), at, 3, k,
               src='fec' if fec else 'live', at=at)
    assert base <= p._anchor < base + 20_000_000


async def test_a_wall_clock_step_does_not_move_the_playout():
    """Arrival counts on the monotonic clock."""
    p = TsPlayout(300)
    p.live_pcr = lambda: None
    for k in range(600):
        at = 10 ** 12 + k * 10_000_000
        wall = at + (200_000_000 if k > 100 else 0)
        p.push(_payload(k, [(_PID, k * 270_000)]), at + 5_000_000, 3, k,
               wall_ns=wall, rx_ns=wall - 200_000_000, src='live', at=at)
    assert p._anchor == 10 ** 12 and p.dropped == 0


async def test_the_first_object_loses_nothing():
    """It carries two PCRs, so it is not held, and comes late."""
    p = TsPlayout(300)
    at = 10 ** 12
    p.live_pcr = lambda: (0, at, _PID)
    first = _payload(0, [(_PID, 0), (_PID, 27_000)])
    p.push(first, at + 303_000_000, 3, 0, src='live', at=at)
    assert p.dropped == 0
    assert b''.join(d for _, d in p.queue) == first


async def test_a_publisher_restart_after_a_join_starts_the_clock_over():
    """The join's clock does not carry over to a stream started again: its
    packets are on time at every buffer, as the first stream's were."""
    p, base = TsPlayout(300), 10 ** 12
    p.live_pcr = lambda: (0, base, _PID)

    def feed(t0, n):
        for k in range(n):
            at = t0 + k * 10_000_000
            p.push(_payload(k, [(_PID, k * 270_000)]), at, k // 100, k % 100,
                   src='live', at=at)
            p.pop(at)
    feed(base, 300)
    p.restart()
    feed(base + 60 * 10 ** 9, 300)
    s = p.summary()
    assert {c['late'] for c in s['buffers'].values()} == {0}
    assert s['playout']['late'] == 0 and p.dropped == 0
    assert s['delay_ms']['p100'] < 1
