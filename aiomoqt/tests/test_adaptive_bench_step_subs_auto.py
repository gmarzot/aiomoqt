"""adaptive_bench --step-subs auto: the tool sizes its worker processes."""
import asyncio
import queue
import re
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from aiomoqt.tools import adaptive_bench as ab
from aiomoqt.utils import workers

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._procs import free_udp_port, spawn, stop, wait_for
from aiomoqt.tests.test_adaptive_bench_workers import _processes


@pytest.mark.parametrize('rate, size, max_subs, side, expected', [
    (30, 1200, 1000, (), 345),          # 48.3 us an object
    (30, 1200, 200, (), 200),           # capped at --max-subs
    (60, 50_000, 1000, (), 45),         # 42 packets an object
    (1e6, 1200, 1000, (), 1),           # never under one subscriber
    (0, 1200, 300, (), 300),
    (30, 1200, 1000, (('audio', 300, 50, False),), 129),
])
def test_estimate_follows_object_rate_and_size(rate, size, max_subs, side, expected):
    assert ab.step_subs_estimate(rate, size, max_subs, side) == expected


@pytest.mark.parametrize('k, max_subs, cpus, expected', [
    (47, 1000, 64, (47, False)),
    (54, 1000, 64, (50, False)),
    (55, 1000, 64, (60, False)),
    (500, 200, 64, (200, False)),       # at most --max-subs
    (20, 1000, 8, (125, True)),         # 8 workers at most on 8 CPUs
    (40, 2000, 48, (42, True)),
    (40, 1200, 48, (40, False)),
    (20, 1000, 1, (1000, True)),
    (0, 10, 64, (1, False)),
])
def test_size_is_rounded_then_bounded(k, max_subs, cpus, expected):
    assert ab.bound_step_subs(k, max_subs, cpus) == expected


@pytest.mark.parametrize('subs, share, expected', [
    (100, 0.25, (200, False)),
    (100, 1.0, (50, False)),
    (40, 0.42, (48, False)),
    (8, 0.004, (1000, False)),
])
def test_probe_share_scales_the_size_to_half_a_core(subs, share, expected):
    assert ab.step_subs_from_probe(subs, share, 1000, 64) == expected


def test_usable_cpus_follow_the_affinity(monkeypatch):
    monkeypatch.setattr(ab.os, 'sched_getaffinity', lambda pid: {0, 3, 5},
                        raising=False)
    assert ab.usable_cpus() == 3
    monkeypatch.delattr(ab.os, 'sched_getaffinity')
    monkeypatch.setattr(ab.os, 'cpu_count', lambda: 7)
    assert ab.usable_cpus() == 7


def _args(monkeypatch, *extra):
    monkeypatch.setattr(sys, 'argv', ['moq-adaptive-bench', 'moqt://127.0.0.1:4433',
                                      '--mode', 'subs', *extra])
    return ab.parse_args()


def test_auto_starts_from_the_estimate(monkeypatch):
    args = _args(monkeypatch, '--step-subs', 'auto', '--sub-mbps', '2', '-s', '1200',
                 '--max-subs', '500', '-R', '10')
    k0 = ab.step_subs_estimate(2e6 / 8 / 1200, 1200, 500)
    assert args.step_subs_auto and args.step_subs == k0 == 49
    assert args.group_interval == k0 / 10


def test_auto_with_video_counts_the_side_tracks(monkeypatch):
    args = _args(monkeypatch, '--step-subs', 'auto', '--video', '1080p', '--audio',
                 '--max-subs', '5000')
    assert args.step_subs == ab.step_subs_estimate(
        args.video_fps, args.object_size, 5000, tuple(args.side_tracks))
    assert args.step_subs < ab.step_subs_estimate(args.video_fps, args.object_size, 5000)


def test_a_number_is_used_as_given(monkeypatch):
    args = _args(monkeypatch, '--step-subs', '37', '-R', '10')
    assert not args.step_subs_auto and args.step_subs == 37
    assert args.group_interval == 3.7
    assert not _args(monkeypatch).step_subs_auto and _args(monkeypatch).step_subs == 1


@pytest.mark.parametrize('extra, why', [
    (['--mode', 'subs', '--step-subs', 'many'], 'an integer above 0, or auto'),
    (['--mode', 'subs', '--step-subs', '2.5'], 'an integer above 0, or auto'),
    (['--mode', 'subs', '--step-subs', '-3'], '--step-subs: above 0'),
    (['--step-subs', 'auto'], '--step-subs auto sizes the subs-mode viewer workers'),
    (['--mode', 'subs', '--role', 'pub', '--step-subs', 'auto'],
     '--step-subs auto sizes the subs-mode viewer workers'),
])
def test_refuses(monkeypatch, capsys, extra, why):
    monkeypatch.setattr(sys, 'argv', ['moq-adaptive-bench', 'moqt://127.0.0.1:4433',
                                      *extra])
    with pytest.raises(SystemExit):
        ab.parse_args()
    assert why in capsys.readouterr().err


async def test_a_batch_reports_its_python_thread_cpu(monkeypatch):
    async def supervisor(config, relay, stop_ev, stats, state, delay, shared):
        await stop_ev.wait()

    monkeypatch.setattr(workers, '_slot_supervisor', supervisor)
    monkeypatch.setattr(workers, 'SharedTransport',
                        lambda **kw: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(workers, 'STATS_INTERVAL_S', 0.01)
    stop_ev, reports = threading.Event(), queue.Queue()
    task = asyncio.create_task(workers._subscriber_batch_task(
        dict(worker_id=0, batch_size=2, relay_url='moqt://127.0.0.1:4433'),
        stop_ev, reports))
    got = [await asyncio.to_thread(reports.get, timeout=5) for _ in range(2)]
    stop_ev.set()
    await task
    for msg in got:
        assert 0 <= msg['cpu_s'] <= msg['dt']


def _actuator(monkeypatch, grace=0.0, **kw):
    _processes(monkeypatch, receive=False)
    real = ab.SubsActuator.set_step_subs

    def set_step_subs(self, k):
        real(self, k)
        self._startup_grace = grace

    monkeypatch.setattr(ab.SubsActuator, 'set_step_subs', set_step_subs)
    warned = []
    monkeypatch.setattr(ab.logger, 'warning', lambda *a: warned.append(a[0] % a[1:]))
    act = ab.SubsActuator('moqt://127.0.0.1:4433', 'ns', 'track', None, True,
                          **{**dict(force_quic=False, min_subs=1, max_subs=1000,
                                    start_subs=5, step_subs=1, object_size=1000,
                                    per_sub_mbps=1.0, interval_s=1.0, stagger=0.0), **kw})
    return act, warned


def _report(wid, cpu_s, subs, **extra):
    return {'kind': 'batch_stats', 'worker_id': wid, 'batch_size': subs,
            'active': subs, 'delivering': subs, 't': time.monotonic(), 'dt': 1.0,
            'cpu_s': cpu_s, 'rx_bytes': 1000, 'rx_objs': 3, 'total_objs': 30,
            'loss': 2, **extra}


async def test_probe_sets_one_size_for_every_worker(monkeypatch):
    act, warned = _actuator(monkeypatch)
    probe = asyncio.create_task(act.probe_step_subs(40, cpus=64))
    await asyncio.sleep(0)
    assert act.batch_size == 40 and list(act._workers) == [0]
    for cpu_s in (0.24, 0.26):
        act._events_q.put(_report(0, cpu_s, 40))
    choice = await asyncio.wait_for(probe, 5)
    assert (choice.size, choice.probe_subs, choice.host_limited) == (80, 40, False)
    assert choice.share == pytest.approx(0.25)
    assert choice.text() == ("80 per worker, chosen automatically: a probe worker "
                             "of 40 used 0.25 of a core")
    assert act.auto_step is choice and not act._workers and not warned
    assert (act.batch_size, act.step_floor, act.initial_step) == (80, 80.0, 80.0)
    assert act._targeted == 5.0 and act.lost_total == (0, 0)
    # A report the probe worker left behind is not the run's.
    act._events_q.put(_report(0, 0.9, 40))
    await act.apply(160)
    await act.apply(160)
    act._drain_events()
    assert len(act._workers) == 2 and act.lost_total == (0, 0)
    assert 0 not in act._latest_batch
    with pytest.raises(ValueError):
        act.set_step_subs(10)
    await act.shutdown()


async def test_probe_counts_only_reports_past_the_startup_grace(monkeypatch):
    act, warned = _actuator(monkeypatch, grace=3600.0)
    probe = asyncio.create_task(act.probe_step_subs(40, cpus=64, wait_s=-3599.5))
    await asyncio.sleep(0)
    for _ in range(3):
        act._events_q.put(_report(0, 0.25, 40))
    choice = await asyncio.wait_for(probe, 5)
    assert (choice.size, choice.share) == (40, None) and len(warned) == 1
    await act.shutdown()


async def test_probe_without_a_usable_share_falls_back_to_the_estimate(monkeypatch):
    act, warned = _actuator(monkeypatch, max_subs=1000)
    probe = asyncio.create_task(act.probe_step_subs(20, cpus=8, wait_s=0.5))
    await asyncio.sleep(0)
    for _ in range(2):
        act._events_q.put(_report(0, 0.0, 20))
    choice = await asyncio.wait_for(probe, 5)
    assert (choice.size, choice.share, choice.host_limited) == (125, None, True)
    assert "the host is the limit" in choice.text()
    assert len(warned) == 1 and "falls back to the estimate, size=125" in warned[0]
    assert act.batch_size == 125 and not act._workers
    await act.shutdown()


async def test_a_busy_worker_is_warned_of_once(monkeypatch):
    act, warned = _actuator(monkeypatch)
    await act.apply(1)
    await act.apply(2)
    q = act._events_q
    for cpu_s in [0.9] * 4 + [0.5] + [0.9] * 4:
        q.put(_report(0, cpu_s, 1))
    act._drain_events()
    assert not warned
    for _ in range(8):
        q.put(_report(0, 0.95, 1))
        q.put(_report(1, 0.3, 1))
    act._drain_events()
    assert len(warned) == 1 and "worker 0 Python thread at 0.95" in warned[0]
    assert act.cpu_warned == {0}
    await act.shutdown()


async def test_main_runs_the_ramp_at_the_chosen_size(monkeypatch, capsys):
    configs = _processes(monkeypatch)
    ticks = []

    async def probe(self, k0, cpus, wait_s=0.0):
        self.set_step_subs(20)
        self.auto_step = ab.StepSubsChoice(20, k0, 0.31, False)
        return self.auto_step

    real = ab.AIMDController.restart

    def restart(self, tick_s):
        real(self, tick_s)
        ticks.append(self.tick_s)

    monkeypatch.setattr(ab.SubsActuator, 'probe_step_subs', probe)
    monkeypatch.setattr(ab.AIMDController, 'restart', restart)
    monkeypatch.setattr(sys, 'argv', [
        'moq-adaptive-bench', 'moqt://127.0.0.1:4433', '--mode', 'subs',
        '--step-subs', 'auto', '--sub-mbps', '1', '-s', '1200', '--max-subs', '40',
        '-R', '20000', '--interval', '0.001', '--exit', 'max', '-t', '30'])
    assert await ab.main() == 0
    out = capsys.readouterr().out
    k0 = ab.step_subs_estimate(1e6 / 8 / 1200, 1200, 40)
    assert f"  step subs:          auto, from a probe worker of {k0} before" in out
    chosen = "20 per worker, chosen automatically: a probe worker of 40 used 0.31"
    assert f"  step subs:          {chosen}" in out and f"  Step subs:   {chosen}" in out
    assert ticks == [k0 / 20000, 20 / 20000]
    sizes = [cfg['batch_size'] for name, cfg in configs
             if name == 'sub_batch_worker_entry']
    assert sizes and set(sizes) == {20}


@requires_certs
def test_auto_through_the_relay(tmp_path):
    """A probe worker, then the ramp at the size it gave, delivering."""
    port = free_udp_port()
    rlog, blog = tmp_path / "relay.log", tmp_path / "bench.log"
    relay = spawn("moq_interop_relay", "--bind", "127.0.0.1", "--port", port,
                  "--dual", "--cert", CERT, "--key", KEY, log=rlog)
    try:
        wait_for(rlog, "Listening on", relay)
        bench = spawn("adaptive_bench", f"moqt://127.0.0.1:{port}", "-k",
                      "--mode", "subs", "--video", "240p", "-g", 30, "-N", "aiomoqt",
                      "--max-subs", 6, "--step-subs", "auto", "--interval", 2,
                      "-t", 14, log=blog)
        try:
            bench.wait(timeout=120)
        finally:
            stop(bench)
    finally:
        stop(relay)
    out = blog.read_text()
    assert bench.returncode == 0, out
    assert "  step subs:          auto, from a probe worker of 6 before" in out, out
    chosen = re.search(r"  Step subs:   6 per worker, chosen automatically: a probe "
                       r"worker of 6 used (\d\.\d\d) of a core", out)
    assert chosen and float(chosen.group(1)) < 0.5, out
    high = re.search(r"  High-water:  (\d+)\.\d subs", out)
    assert high and int(high.group(1)) == 6, out
    lost = re.search(r"  Lost:        \d+ objects", out)
    assert lost, out
