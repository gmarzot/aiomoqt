"""adaptive_bench --join-rate: the most new sessions per second a relay
sustains while an audience watches."""
import asyncio
import queue
import random
import sys
import threading
import time

import pytest

from aiomoqt.tools import adaptive_bench as ab
from aiomoqt.utils import workers

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._procs import free_udp_port, spawn, stop, wait_for
from aiomoqt.tests.test_adaptive_bench_joinrate import (
    FakeRelay, _Array, _actuator, _on_virtual_time, _report)
from aiomoqt.tests.test_adaptive_bench_join_sizes import _Broadcast


class FakeRateRelay(FakeRelay):
    """FakeRelay with rate trials: R x window joiners picked (short per
    picked(r)), joins per ok(r, i)."""

    def __init__(self, picked=None, **kw):
        super().__init__(**kw)
        self.picked = picked or (lambda r, window: round(r * window))

    def start_rate_trial(self, r, window_s):
        self.window_s = window_s
        return self.start_trial(r)

    def trial_view(self):
        r = self.tried[-1]
        n = self.picked(r, self.window_s)
        first = self.first_ms(r) if self.ok(r, len(self.tried) - 1) else 5000.0
        return dict(picked=n, joins=[(10.0, first)] * n, failed=0, resolved=self.resolves)


def _ctl(relay, r0=4, join_max=None, window_s=2.0):
    state = ab.BenchState()
    ctl = ab.JoinRateController(relay, state, b0=r0, join_max=join_max, join_bound_ms=1000,
                                trial_gap_s=0.003, base_s=0.005, window_s=window_s,
                                interval_s=0.001, latency_threshold_ms=500,
                                duration_s=30, clock=relay.clock)
    _on_virtual_time(ctl, relay.clock)
    ctl.RESET_TIMEOUT_S = 0.05
    ctl._emit = lambda sig, action, force=False: None
    return ctl, state


async def test_grows_by_half_then_bisects_then_confirms_three_times(capsys):
    relay = FakeRateRelay(ok=lambda r, i: r <= 20)
    ctl, state = _ctl(relay)
    await ctl.run()
    assert relay.tried == [4, 6, 9, 14, 21, 17, 19, 19, 19, 19]
    assert relay.window_s == 2.0
    assert (ctl.burst, ctl.confirmed, ctl.cap_flag) == (19, 3, '')
    assert state.ceiling_reason == 'join rate of 19/s confirmed'
    ab._print_summary(state, ctl, 5, None)
    out = capsys.readouterr().out
    assert ('  Join trial:  R=21/s for 2 s failed (joins late or failed), 0/42 joined '
            'within 1000 ms, 42 of 42 picked,') in out
    assert ('  Join rate:   19/s sustained for 2 s over 20 viewers, 114 new sessions, '
            'first object p50/p99 100/100 ms (confirmed 3x)\n') in out


async def test_too_few_joiners_picked_fails_the_trial():
    relay = FakeRateRelay(picked=lambda r, w: round(r * w * (0.9 if r > 6 else 1.0)))
    ctl, _ = _ctl(relay)
    await ctl.run()
    nine = next(t for t in ctl.trials if t.b == 9)
    assert nine.fault == 'joiners short' and nine.picked == 16 and nine.planned == 18
    assert ctl.burst == 6


@pytest.mark.parametrize('join_max, pool, cap, flag', [(10, 1000, 10, ' (at --join-max)'),
                                                       (None, 30, 15, ' (pool-limited)')])
async def test_the_pool_caps_the_rate_at_what_it_sustains(join_max, pool, cap, flag):
    """30 eligible joiners, each out 1 s dwell + up to 1 s joining: 15/s."""
    relay = FakeRateRelay(pool=pool)
    ctl, state = _ctl(relay, join_max=join_max)
    await ctl.run()
    assert relay.tried[-3:] == [cap] * 3 and ctl.burst == cap and ctl.cap_flag == flag
    assert state.ceiling_reason == f'join rate of {cap}/s confirmed{flag}'


async def test_a_failing_first_rate_halves_down_and_names_the_rate():
    relay = FakeRateRelay(ok=lambda r, i: False)
    ctl, _ = _ctl(relay, r0=4)
    await ctl.run()
    assert relay.tried == [4, 2, 1]
    assert ctl.not_demonstrated == 'R=1/s failed: joins late or failed'


async def test_a_watcher_fault_fails_the_rate():
    relay = FakeRateRelay(p90=lambda r, ticks: 600.0 if r >= 9 and ticks == 1 else 20.0)
    ctl, _ = _ctl(relay, join_max=12)
    await ctl.run()
    nine = next(t for t in ctl.trials if t.b == 9)
    assert nine.fault == 'p90 over' and not nine.passed
    assert ctl.burst == 8


async def test_a_rate_trial_waits_out_its_window(monkeypatch):
    """Joins started late in the window still count before judging."""
    monkeypatch.setattr(workers, 'JOIN_TIMEOUT_S', 0.0)
    relay = FakeRateRelay(resolves=False)
    ctl, _ = _ctl(relay, window_s=0.5)
    ctl.RESOLVE_SLACK_S = 0.0
    tr = await ctl._trial(4)
    assert relay.clock.t >= 0.5 and tr.picked == 2


def test_paced_trial_judging():
    tr = ab.JoinTrial(10, 1000.0, window_s=3.0)
    tr.judge([(5.0, 200.0)] * 30, 0.99, picked=30, pick_share=0.95)
    assert tr.passed and tr.planned == 30
    tr = ab.JoinTrial(10, 1000.0, window_s=3.0)
    tr.judge([(5.0, 200.0)] * 28, 0.99, picked=28, pick_share=0.95)
    assert tr.fault == 'joiners short'
    tr = ab.JoinTrial(10, 1000.0, window_s=3.0)
    tr.judge([(5.0, 200.0)] * 29, 0.99, picked=30, pick_share=0.95)
    assert tr.fault == 'joins late or failed', 'an unresolved join counts as late'


# -- workers ----------------------------------------------------------------

def _slots(n, now):
    tally = workers.new_join_tally()
    states = []
    for _ in range(n):
        s = workers.new_slot_state(tally, watcher=False)
        s.update(active=True, joined_at=now - 10.0)
        states.append(s)
    return states, tally


def test_paced_picks_spread_evenly_over_the_window():
    states, tally = _slots(100, 0.0)
    paced = workers.PacedPicks(t=0.0, n=20, window_s=2.0)
    counts, now = {}, 0.0
    while not paced.step(states, now, tally, random.Random(1)):
        counts[round(now, 2)] = paced.picked
        now += workers.TRIAL_POLL_S
    assert counts[0.5] == 5 and counts[1.0] == 10 and counts[1.5] == 15
    assert paced.picked == 20 and tally['trial_done'] == [0.0]
    assert sum(k for _, k in tally['trial_picked']) == 20
    cycled = [s for s in states if s['cycle']]
    assert len(cycled) == 20 and all(s['trial_t'] == 0.0 for s in cycled)
    assert sorted(s['pick_t'] for s in cycled)[-1] >= 1.9, 'each timed from its own pick'


def test_paced_picks_owe_what_the_pool_cannot_fill():
    states, tally = _slots(3, 0.0)
    paced = workers.PacedPicks(t=0.0, n=6, window_s=1.0)
    for now in (0.2, 0.6, 0.9):
        paced.step(states, now, tally, random.Random(1))
    assert paced.picked == 3, 'only three were eligible'
    for s in states:     # they rejoin and dwell
        s.update(cycle=False, joined_at=-5.0)
    assert paced.step(states, 0.99, tally, random.Random(1)) is False
    assert paced.picked == 5
    assert paced.step(states, 1.0, tally, random.Random(1)) is True
    assert paced.picked == 6


def test_a_paced_join_is_timed_from_its_pick():
    tally = workers.new_join_tally()
    s = workers.new_slot_state(tally, watcher=False)
    s.update(trial_t=10.0, pick_t=12.0)
    workers.join_begin(s, 12.1)
    workers.join_mark(s, 'join_sub_ms', 12.3)
    workers.join_first_object(s, 12.5)
    (t, sub_ms, first_ms), = tally['trial_joins']
    assert t == 10.0 and sub_ms == pytest.approx(300.0) and first_ms == pytest.approx(500.0)
    assert s['pick_t'] is None and s['trial_t'] is None


# -- actuator ---------------------------------------------------------------

def test_a_rate_is_apportioned_beyond_the_pool():
    assert ab._apportion(50, {0: 4, 1: 1}, capped=False) == {0: 40, 1: 10}
    assert ab._apportion(5, {0: 0}, capped=False) == {}


async def test_a_rate_trial_resolves_once_every_window_ended(monkeypatch):
    act = _actuator(monkeypatch, step_subs=4, max_subs=8)
    await act.apply(4)
    await act.apply(8)
    act._latest_batch = {0: {'eligible': 3}, 1: {'eligible': 1}}
    t = act.start_rate_trial(10, 2.0)
    assert [list(act._trial_arrays[w]) for w in (0, 1)] == [[t, 15, 2.0], [t, 5, 2.0]]
    act._events_q.put(_report(0, trial_picked=[(t, 15)], trial_joins=[(t, 5.0, 9.0)] * 15,
                              trial_done=[t]))
    act._events_q.put(_report(1, trial_picked=[(t, 5)], trial_joins=[(t, 5.0, 9.0)] * 5))
    act._drain_events()
    view = act.trial_view()
    assert view['picked'] == 20 and len(view['joins']) == 20
    assert not view['resolved'], "worker 1's window has not ended"
    act._events_q.put(_report(1, trial_done=[t]))
    act._drain_events()
    assert act.trial_view()['resolved']
    await act.shutdown()


# -- arguments --------------------------------------------------------------

def _parse(monkeypatch, *extra):
    monkeypatch.setattr(sys, 'argv', ['moq-adaptive-bench', 'moqt://127.0.0.1:4433', *extra])
    return ab.parse_args()


def test_join_rate_takes_cached_media(monkeypatch):
    args = _parse(monkeypatch, '--mode', 'subs', '--join-rate', '50', '--join-rate-s', '20')
    assert (args.join_rate, args.join_rate_s, args.join_cached) == (50, 20.0, True)
    assert args.join_burst is None


@pytest.mark.parametrize('extra, why', [
    (['--join-rate', '5'], 'subs-mode only'),
    (['--join-rate', '5', '--mode', 'subs', '--join-burst', '5'], 'one search per run'),
    (['--join-rate', '5', '--mode', 'subs', '--hold', '30'], 'drop --hold'),
    (['--join-rate', '5', '--mode', 'subs', '--exit', 'max'], 'drop --exit'),
    (['--join-rate', '5', '--mode', 'subs', '--too-far-behind', '2'], 'drop --too-far-behind'),
    (['--join-rate', '0', '--mode', 'subs'], 'at least 1 per second'),
    (['--join-rate', '5', '--mode', 'subs', '--join-rate-s', '0'], 'at least 1 per second'),
    (['--join-rate', '5', '--mode', 'subs', '--join-max', '4'], 'at least --join-rate'),
    (['--join-rate', '5', '--mode', 'subs', '--sub-filter', 'next-group-start'],
     'joins at the latest object'),
])
def test_join_rate_refuses(monkeypatch, capsys, extra, why):
    with pytest.raises(SystemExit):
        _parse(monkeypatch, *extra)
    assert why in capsys.readouterr().err


def test_the_banner_names_the_rate_search(monkeypatch, capsys):
    ab._print_banner(_parse(monkeypatch, '--mode', 'subs', '--join-rate', '20',
                            '--join-max', '400', '--max-subs', '800'))
    assert ('  join rate:          800 subs (--start-subs ignored) held 30 s, then 30 s '
            'per rate from R=20/s to R=400/s, bound 1000 ms, gap 5 s, 25% watchers, '
            'cached media' in capsys.readouterr().out)


# -- through the relay ------------------------------------------------------

@requires_certs
@pytest.mark.parametrize("use_quic, draft", [(True, 18), (False, 22)], ids=["quic-18", "wt-22"])
async def test_paced_joins_through_the_relay(tmp_path, use_quic, draft):
    """Six joiners redial twelve times over 3 s beside two watchers."""
    with _Broadcast(tmp_path, use_quic) as cast:
        config = cast.config(draft, worker_id=0, batch_size=8, watchers=0.25,
                             join_cached=True)
        config['trial'] = _Array('d', 3)
        reports, stop_ev = queue.Queue(), threading.Event()
        task = asyncio.create_task(workers._subscriber_batch_task(config, stop_ev, reports))
        t, picked, joins, failed, done, watched = None, 0, [], 0, False, []
        try:
            async with asyncio.timeout(40):
                while not done or len(joins) + failed < picked:
                    await asyncio.sleep(0.05)
                    assert not task.done(), task.exception()
                    while not reports.empty():
                        msg = reports.get()
                        if t is None and msg.get('eligible', 0) >= 6:
                            t = time.monotonic()
                            config['trial'][:] = [t, 12, 3.0]
                        if t is None:
                            continue
                        picked += sum(n for pt, n in msg['trial_picked'] if pt == t)
                        joins += [f for jt, _, f in msg['trial_joins'] if jt == t]
                        failed += sum(ft == t for ft in msg['trial_failed'])
                        done |= t in msg['trial_done']
                        if msg['t'] > t:
                            watched.append((msg['judged'], msg['lossy']))
        finally:
            stop_ev.set()
            await asyncio.wait_for(task, 20)
    assert (picked, len(joins), failed) == (12, 12, 0)
    assert max(joins) < 1000, joins
    assert all(j == 2 and lossy == 0 for j, lossy in watched), watched


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
def test_a_join_rate_search_through_the_relay(tmp_path, use_quic):
    """Six joiners sustain 3/s (pool-limited) beside two watchers."""
    port = free_udp_port()
    rlog, blog = tmp_path / "relay.log", tmp_path / "bench.log"
    relay = spawn("moq_interop_relay", "--bind", "127.0.0.1", "--port", port,
                  "--dual", "--cert", CERT, "--key", KEY, log=rlog)
    url = f"moqt://127.0.0.1:{port}" if use_quic else f"https://127.0.0.1:{port}/"
    try:
        wait_for(rlog, "Listening on", relay)
        bench = spawn("adaptive_bench", url, "-k", "--mode", "subs", "--video", "240p",
                      "-g", 30, "-N", "aiomoqt", "--max-subs", 8, "--step-subs", 8,
                      "-j", 0.5, "--join-rate", 4, "--join-rate-s", 2, "--base-s", 2,
                      "--trial-gap", 1, "-t", 90, log=blog)
        try:
            bench.wait(timeout=120)
        finally:
            stop(bench)
    finally:
        stop(relay)
    out = blog.read_text()
    assert bench.returncode == 0, out
    assert out.count("  Join trial:  R=3/s for 2 s passed, 6/6 joined within 1000 ms") == 4, out
    assert "  Join rate:   3/s sustained for 2 s over 8 viewers, 18 new sessions" in out, out
    assert "(confirmed 3x) (pool-limited)" in out, out
