"""adaptive_bench --join-burst B,B,...: what a burst of joining viewers does
to those watching, and --join-cached; through the relay over raw QUIC and
WebTransport with three tracks on each session."""
import asyncio
import json
import queue
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from aiomoqt.tools import adaptive_bench as ab
from aiomoqt.types import ObjectStatus
from aiomoqt.utils import cli, join_burst, workers
from aiomoqt.utils.stats import TrackStats

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._procs import free_udp_port, spawn, stop, wait_for
from aiomoqt.tests.test_adaptive_bench_av_viewers import _interrupt
from aiomoqt.tests.test_adaptive_bench_joinrate import (
    FakeRelay, _actuator, _Array, _on_virtual_time)

LOC_TIMESTAMP = 0x10


def _obj(gid, oid, send_us=None, status=None):
    return SimpleNamespace(
        group_id=gid, object_id=oid, status=status, subgroup_id=0, payload=b'x',
        extensions=None if send_us is None else {LOC_TIMESTAMP: int(send_us)})


# -- the watchers' log ------------------------------------------------------

def _log(watchers, objects, t):
    """A WatchLog fed (watcher, seconds after t sent, delay ms, oid)."""
    log = join_burst.WatchLog(watchers, 'video')
    start_us = (time.time() - (time.monotonic() - t)) * 1e6
    for w, at, delay_ms, oid in objects:
        send = start_us + at * 1e6
        log.add(w, 'video', _obj(7, oid, send), int(send + delay_ms * 1000))
    return log


def _result(*reports, b=1, joins=()):
    t = reports[0]['t']
    res = join_burst.BurstResult(b, t, 2.0, True, set(range(len(reports))), {99})
    for i, r in enumerate(reports):
        res.take({'kind': 'burst_watch', 'worker_id': i, 'sessions_lost': 0, **r})
    res.take({'kind': 'burst_joins', 'worker_id': 99, 't': t, 'joins': list(joins)})
    return res


def _joined(**kw):
    return {'sub_ms': 5.0, 'first_ms': 6.0, 'key_ms': 9.0, 'error': None, 'lost': 0,
            'cached': 45, 'cached_bytes': 1000, 'behind_ms': 10.0, **kw}


def test_delays_are_sorted_by_send_time_into_before_and_after():
    t = time.monotonic()
    log = _log(1, [(0, -31, 900, 0), (0, -29, 10, 1), (0, -1, 30, 2), (0, 0.5, 80, 3),
                   # Sent in the burst's slice, received well after it.
                   (0, 4.9, 7000, 4), (0, 6, 20, 5), (0, 11, 900, 6)], t)
    res = _result({'t': t, **log.take(t)}, joins=[_joined()])
    assert res.complete and res.invalid() is None
    assert (res.before['objects'], res.before['worst_ms']) == (2, 30.0)
    assert (res.after['objects'], res.after['worst_ms']) == (2, 7000.0)
    assert res.window(1, 2)['worst_ms'] == 20.0
    assert res.added_ms == 6970.0


def test_p99_covers_every_watcher():
    t = time.monotonic()
    log = _log(2, [(w, i / 100, 1 + (w and i == 199) * 99, i)
                   for w in (0, 1) for i in range(200)], t)
    res = _result({'t': t, **log.take(t)})
    assert (res.after['p99_ms'], res.after['worst_ms']) == (1.0, 100.0)


def test_what_one_watcher_got_and_another_did_not_is_missing():
    t = time.monotonic()
    every = [(0, 1 + i / 10, 5, i) for i in range(10)]
    stalled = [(1, 1 + i / 10, 5, i) for i in range(4)]
    full, silent = _log(2, every + stalled, t), _log(3, [], t)
    res = _result({'t': t, **full.take(t)}, {'t': t, **silent.take(t)})
    assert res.after['missing'] == 6 + 3 * 10
    assert res.after['objects'] == 14


def test_a_repeated_object_and_a_status_object_do_not_count():
    t = time.monotonic()
    log = _log(1, [(0, 1, 5, 0), (0, 1, 50, 0)], t)
    log.add(0, 'video', _obj(7, 1, status=ObjectStatus.END_OF_GROUP), 0)
    assert _result({'t': t, **log.take(t)}).after['objects'] == 1


def test_a_process_that_does_not_report_makes_the_burst_invalid():
    t = time.monotonic()
    res = join_burst.BurstResult(1, t, None, False, {0, 1}, {2})
    res.take({'kind': 'burst_watch', 'worker_id': 0, 't': t - 1})
    assert not res.complete and res.invalid() == '3 load processes did not report'


@pytest.mark.parametrize('objects, joins, why', [
    ([], [_joined()], 'the watchers received no timed objects'),
    ([(0, -1, 5, 0)], [_joined()], 'the watchers received no timed objects'),
    ([(0, -1, 5, 0), (0, 1, 5, 1)], [_joined(first_ms=None, error='connect: no')],
     'no joiner received an object'),
])
def test_nothing_received_is_invalid(objects, joins, why):
    t = time.monotonic()
    res = _result({'t': t, **_log(1, objects, t).take(t)}, joins=joins)
    assert res.invalid() == why
    assert why in res.lines()[0]


def test_a_burst_starts_three_quarters_into_a_group():
    assert join_burst.next_start(None, 100.0) == 100.5
    assert join_burst.next_start((99.0, 2.0), 100.0) == 100.5
    assert join_burst.next_start((99.0, 2.0), 100.1) == 102.5
    assert join_burst.next_start((90.0, 2.0), 100.0) == 101.5


def test_the_group_start_is_known_after_two_groups():
    log, now_us = join_burst.WatchLog(1, 'video'), time.time() * 1e6
    log.add(0, 'audio', _obj(8, 0, now_us - 3e6), int(now_us - 3e6))
    log.add(0, 'video', _obj(4, 0, now_us - 5e6), int(now_us - 4.9e6))
    assert log.head() is None
    log.add(0, 'video', _obj(5, 0, now_us - 3e6), int(now_us - 2.9e6))
    log.add(0, 'video', _obj(5, 1, now_us - 2e6), int(now_us - 1.9e6))
    at, group_s = log.head()
    assert group_s == pytest.approx(2.0)
    assert time.monotonic() - at == pytest.approx(2.9, abs=0.2)


# -- one joiner -------------------------------------------------------------

def _joiner(cached=True):
    return join_burst.Joiner('video', {n: TrackStats(group_loss=True)
                                       for n in ('video', 'audio')},
                             time.monotonic(), cached)


def _live(j, track, gid, oids):
    for oid in oids:
        j.live(track, _obj(gid, oid, time.time() * 1e6), 10, int(time.time() * 1e6), gid, 0)


def test_the_key_frame_is_the_main_tracks_first_object_of_a_group():
    j = _joiner()
    _live(j, 'audio', 3, [0])
    _live(j, 'video', 3, [45, 46])
    assert j.first_ms is not None and j.key_ms is None
    j.from_cache('video', _obj(3, 0), 800)
    assert j.key_ms is not None
    assert (j.record()['cached'], j.record()['cached_bytes']) == (1, 800)


@pytest.mark.parametrize('cached, held, lost', [
    (True, range(45), 0), (True, range(44), 1), (True, (), 45), (False, (), 0)])
def test_a_hole_in_the_joined_group_is_lost(cached, held, lost):
    j = _joiner(cached)
    for oid in held:
        j.from_cache('video', _obj(3, oid), 10)
    _live(j, 'video', 3, range(45, 60))
    _live(j, 'audio', 9, [0])
    assert j.record()['lost'] == lost


def test_live_loss_counts_too():
    j = _joiner()
    _live(j, 'video', 3, [0, 1, 2, 5])
    assert j.record()['lost'] == 2


def test_a_joiner_without_live_media_failed():
    j = _joiner()
    j.from_cache('video', _obj(3, 0), 10)
    assert j.record()['error'] == 'no live media'


def test_every_failed_join_and_missing_key_frame_is_counted():
    t = time.monotonic()
    report = {'t': t, **_log(1, [(0, -1, 5, 0), (0, 1, 9, 1)], t).take(t)}
    r = _result(report, b=5, joins=[
        _joined(), _joined(key_ms=None), _joined(lost=2),
        _joined(sub_ms=None, first_ms=None, key_ms=None, error='setup: refused')]).record()
    # The fifth never reported.
    assert (r['joined'], r['failed'], r['no_key_frame'], r['lost']) == (3, 2, 3, 2)
    assert r['errors'] == {'setup: refused': 1}
    assert json.loads(json.dumps(r)) == r


# -- controller and actuator ------------------------------------------------

class FakeBursts(FakeRelay):
    def __init__(self, invalid=None, **kw):
        super().__init__(**kw)
        self.started, self.joiners, self._invalid = [], 0, invalid

    def start_joiners(self):
        self.joiners += 1

    def start_burst(self, b):
        self.tried.append(b)
        self.ticks = 0
        self.started.append(self.clock())
        t = self.clock() + 1
        relay = self

        class Result(SimpleNamespace):
            @property
            def complete(self):
                return relay.clock() >= t + join_burst.COLLECT_S
        return Result(t=t, b=b, fault=None, lines=lambda: [f'  Burst: {b}'],
                      invalid=lambda: self._invalid)


def _ctl(relay, sizes, **kw):
    state = ab.BenchState()
    ctl = ab.JoinBurstController(relay, state, sizes=sizes, trial_gap_s=5, base_s=10,
                                 interval_s=1.0, latency_threshold_ms=500,
                                 clock=relay.clock, **kw)
    _on_virtual_time(ctl, relay.clock)
    ctl._emit = lambda sig, action, force=False: None
    return ctl, state


async def test_each_size_is_measured_once_in_order(capsys):
    relay = FakeBursts()
    ctl, state = _ctl(relay, (50, 25, 100))
    await ctl.run()
    assert relay.tried == [50, 25, 100] and relay.joiners == 1
    assert not state.failed and state.ceiling_reason == '3 bursts measured'
    # Each burst has its 30 s before, clear of the last one's joiners.
    assert relay.started[0] >= join_burst.BEFORE_S
    for a, b in zip(relay.started, relay.started[1:]):
        assert b - a >= join_burst.COLLECT_S + join_burst.BEFORE_S
    ab._print_summary(state, ctl, 5, None)
    out = capsys.readouterr().out
    assert out.count('  Burst: 25\n') == 1 and '  Measured:    3 of 3 bursts\n' in out


async def test_a_fault_is_noted_and_the_next_size_still_runs():
    relay = FakeBursts(p90=lambda b, ticks: 900.0 if b == 50 and ticks < 5 else 20.0)
    ctl, state = _ctl(relay, (50, 25))
    await ctl.run()
    assert [b.fault for b in ctl.bursts] == ['p90 over', None]
    assert not state.failed


async def test_an_audience_that_does_not_recover_fails_the_run():
    relay = FakeBursts(p90=lambda b, ticks: 900.0 if b else 20.0)
    ctl, state = _ctl(relay, (50, 25))
    await ctl.run()
    assert relay.tried == [50] and state.failed
    assert state.ceiling_reason == 'not demonstrated: relay did not recover after B=50'


async def test_a_burst_that_measured_nothing_fails_the_run():
    ctl, state = _ctl(FakeBursts(invalid='no joiner received an object'), (5, 5))
    await ctl.run()
    assert state.failed


async def test_joiners_run_apart_from_the_watchers(monkeypatch):
    act = _actuator(monkeypatch, step_subs=4, max_subs=8)
    act.join_sizes, act.join_cached = (3, 10), True
    act.start_joiners()
    await act.apply(4)
    await act.apply(8)
    assert len(act._joiners) == 3 and len(act._workers) == 2
    assert all(p.cfg['watch_bursts'] and 'watchers' not in p.cfg
               for p, _ in act._workers.values())
    assert all(j[0].cfg['join_cached'] for j in act._joiners.values())
    now = time.monotonic()
    act._latest_batch = {3: {'head': (now, 2.0)}, 4: {'head': None}}
    res = act.start_burst(10)
    assert res.t == pytest.approx(now + 1.5) and res.group_s == 2.0
    assert [list(a) for a in act._trial_arrays.values()] == [[res.t, 0, 0.0]] * 2
    assert sorted(j[2][1] for j in act._joiners.values()) == [3, 3, 4]
    for wid in act._joiners:
        act._events_q.put({'kind': 'burst_joins', 'worker_id': wid, 't': res.t,
                           'joins': [_joined()]})
    act._drain_events()
    assert len(res.joins) == 3 and res.unreported == 2
    procs = [j[0] for j in act._joiners.values()]
    await act.shutdown()
    assert not any(p.is_alive() for p in procs)


# -- command line -----------------------------------------------------------

def _parse(monkeypatch, *extra):
    monkeypatch.setattr(sys, 'argv', ['moq-adaptive-bench', 'moqt://127.0.0.1:4433',
                                      '--mode', 'subs', *extra])
    return ab.parse_args()


def test_one_size_still_searches(monkeypatch):
    args = _parse(monkeypatch, '--join-burst', '5')
    assert (args.join_burst, args.join_sizes, args.join_cached) == (5, (), False)


def test_a_list_of_sizes_measures(monkeypatch, capsys):
    args = _parse(monkeypatch, '--join-burst', '25,50,200', '--max-subs', '200',
                  '--join-cached')
    assert args.join_sizes == (25, 50, 200)
    ab._print_banner(args)
    assert ('  join bursts:        25, 50, 200 joining 200 watching, with cached media'
            in capsys.readouterr().out)


@pytest.mark.parametrize('extra, why', [
    (['--join-cached'], 'needs --join-burst'),
    (['--join-burst', '5', '--join-cached', '--sub-filter', 'next-group-start'],
     'drop --sub-filter'),
    (['--join-burst', '5,0'], 'at least 1'),
    (['--join-burst', '5,x'], 'invalid'),
    (['--join-burst', '5,9', '--join-max', '9'], 'drop it with a list'),
])
def test_refuses(monkeypatch, capsys, extra, why):
    with pytest.raises(SystemExit):
        _parse(monkeypatch, *extra)
    assert why in capsys.readouterr().err


# -- through the relay ------------------------------------------------------

class _Broadcast:
    """A relay and a publisher of video, audio and catalog, 1 s groups."""

    def __init__(self, tmp_path, use_quic, *relay_args):
        self.tmp, self.relay_args = tmp_path, relay_args
        self.port = free_udp_port()
        self.url = (f"moqt://127.0.0.1:{self.port}" if use_quic
                    else f"https://127.0.0.1:{self.port}/")
        self.rlog, self.pub = tmp_path / 'relay.log', None

    def __enter__(self):
        self.relay = spawn("moq_interop_relay", "--bind", "127.0.0.1", "--port", self.port,
                           "--dual", "--cert", CERT, "--key", KEY, *self.relay_args,
                           log=self.rlog)
        plog = self.tmp / 'pub.log'
        try:
            wait_for(self.rlog, "Listening on", self.relay)
            self.pub = spawn("adaptive_bench", self.url, "-k", "--role", "pub", "--mode",
                             "subs", "--video", "240p", "-g", 30, "--audio", "--catalog",
                             "-N", "aiomoqt", "-t", 60, log=plog)
            wait_for(plog, "role=pub", self.pub)
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *exc):
        if self.pub is not None:
            _interrupt(self.pub)
        stop(self.relay)

    def config(self, draft, **kw):
        return dict(relay_url=self.url, namespace="aiomoqt", trackname="video",
                    insecure=True, draft=draft, trial=_Array('d', 2), **kw,
                    side_tracks=[("catalog", cli.CATALOG_OBJECT_SIZE, cli.CATALOG_RATE, False),
                                 ("audio", cli.AUDIO_OBJECT_SIZE, cli.AUDIO_RATE, False)])


async def _burst(monkeypatch, cast, draft, cached, watching=2, joining=3):
    """One burst measured by the real worker tasks, on shortened times."""
    for name, v in dict(SLICE_S=1.0, LEAVE_S=3.0, COLLECT_S=3.5).items():
        monkeypatch.setattr(join_burst, name, v)
    reports, stop_ev = queue.Queue(), threading.Event()
    watch = cast.config(draft, worker_id=0, batch_size=watching, watch_bursts=True)
    join = cast.config(draft, worker_id=1, batch_size=joining, join_cached=cached)
    tasks = [asyncio.create_task(workers._subscriber_batch_task(watch, stop_ev, reports)),
             asyncio.create_task(workers._joiner_batch_task(join, stop_ev, reports))]
    result = head = None
    try:
        async with asyncio.timeout(40):
            while result is None or not result.complete:
                await asyncio.sleep(0.05)
                for task in tasks:
                    assert not task.done(), task.exception()
                while not reports.empty():
                    msg = reports.get()
                    if msg['kind'] != 'batch_stats':
                        result.take(msg)
                    elif msg['active'] == watching:
                        head = msg['head'] or head
                if result is None and head is not None:
                    t = join_burst.next_start(head, time.monotonic())
                    result = join_burst.BurstResult(joining, t, head[1], cached, {0}, {1})
                    join['trial'][:] = [t, joining]
                    watch['trial'][:] = [t, 0]
    finally:
        stop_ev.set()
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 20)
    return result


@requires_certs
@pytest.mark.parametrize("use_quic, draft, cached", [
    *((q, d, True) for q in (True, False) for d in (18, 20, 22)),
    (True, 18, False), (False, 22, False)])
async def test_a_burst_through_the_relay(tmp_path, monkeypatch, use_quic, draft, cached):
    with _Broadcast(tmp_path, use_quic) as cast:
        result = await _burst(monkeypatch, cast, draft, cached)
    r = result.record()
    assert r['invalid'] is None, r
    assert (r['joined'], r['failed'], r['no_key_frame'], r['lost']) == (3, 0, 0, 0), r
    assert set(r['tracks']) == {'video', 'audio', 'catalog'}
    assert all(w['before']['objects'] and w['after']['objects']
               for w in r['tracks'].values()), r['tracks']
    # 2 watchers, 30 + 47 + 1 objects/s.
    assert r['after']['objects'] > 100 and r['after']['missing'] == 0, r
    assert r['sessions_lost'] == 0 and r['added_worst_ms'] is not None
    if cached:
        # The key frame and something of each other track, per joiner.
        assert r['cached_objects'] >= 3 * 3 and r['cached_bytes'] > 3 * 8000, r
    else:
        assert r['cached_objects'] == 0
        # The next group starts a quarter of a second after the burst.
        assert r['key_ms']['p50'] > 100, r


@requires_certs
async def test_refused_joins_are_counted(tmp_path, monkeypatch):
    with _Broadcast(tmp_path, True, "--max-subscribers", 2) as cast:
        result = await _burst(monkeypatch, cast, 22, True)
    r = result.record()
    assert (r['joined'], r['failed'], r['no_key_frame']) == (0, 3, 3), r
    assert list(r['errors'].values()) == [3] and 'overloaded' in next(iter(r['errors']))
    assert r['after']['missing'] == 0 and r['invalid'] == 'no joiner received an object'


@requires_certs
@pytest.mark.parametrize("use_quic, draft", [(True, 18), (False, 22)], ids=["quic-18", "wt-22"])
async def test_a_searchs_joiners_ask_for_cached_media_too(tmp_path, use_quic, draft):
    """--join-cached with one size: joiners, not watchers."""
    with _Broadcast(tmp_path, use_quic) as cast:
        endpoint = SimpleNamespace(host="127.0.0.1", port=cast.port, path="",
                                   use_quic=use_quic)
        config = cast.config(draft, join_cached=True)
        tally, stop_ev = workers.new_join_tally(), asyncio.Event()

        async def view(watcher, seconds):
            state = workers.new_slot_state(tally, watcher)
            slot = asyncio.create_task(workers._slot_supervisor(
                config, endpoint, stop_ev, workers.new_viewer_stats(config), state, 0))
            await asyncio.sleep(seconds)
            return slot
        # The second watcher finds the tracks flowing and cached.
        slots = [await view(True, 2.5), await view(True, 1.0)]
        assert 'object(s)' not in cast.rlog.read_text()
        slots.append(await view(False, 1.5))
        stop_ev.set()
        await asyncio.wait_for(asyncio.gather(*slots), 10)
        log = cast.rlog.read_text()
    assert tally['joins'] == 3 and tally['join_failed'] == 0
    served = [ln for ln in log.splitlines() if 'object(s)' in ln and 'served' in ln]
    assert len(served) == 3, served
