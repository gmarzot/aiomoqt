"""CLI outcomes and transport settings survive the worker boundary."""
import asyncio
import collections
import contextlib
import csv
import queue
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.context import profile_for
from aiomoqt.session_analytics import SessionAnalytics
from aiomoqt.tools import adaptive_bench as ab
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.types import MOQTRequestError
from aiomoqt.utils import workers

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._procs import free_udp_port
from aiomoqt.tests._relay_wait import until_published
from aiomoqt.tests.test_relay_otlp import _Prod
from aiomoqt.tests.test_session_analytics import _clear


class _Queue(queue.Queue):
    def cancel_join_thread(self):
        pass

    def close(self):
        pass


def _processes(monkeypatch, *, receive=True, fixed=False, published=True,
               report=None):
    configs = []

    class Process:
        def __init__(self, target, args, **kwargs):
            self.target = target
            self.args = args
            self.alive = False
            self.exitcode = None
            configs.append((target.__name__, args[0]))

        def start(self):
            self.alive = not fixed
            self.exitcode = 0 if fixed else None
            events = self.args[-1]
            cfg = self.args[0]
            if self.target.__name__ in ('pub_worker_entry', 'loopback_server_entry'):
                if fixed and not published:
                    events.put({'kind': 'pub_stats', 'cumulative_objs': 1})
                events.put({'kind': 'pub_health',
                            'state': 'published' if published else 'failed'})
            elif receive:
                batch = self.target.__name__ == 'sub_batch_worker_entry'
                events.put({'kind': 'batch_stats' if batch else 'stats',
                            'worker_id': cfg.get('worker_id', 0),
                            'active': 1, 't': time.monotonic(),
                            'rx_bytes': 2_000_000, 'rx_objs': 1,
                            'total_objs': 1, **(report or {})})

        def is_alive(self):
            return self.alive

        def join(self, **kwargs):
            self.alive = False
            self.exitcode = 0

        def terminate(self):
            self.alive = False
            self.exitcode = -15

    monkeypatch.setattr(workers, 'MP_CTX', SimpleNamespace(
        Queue=_Queue, Event=threading.Event, Process=Process, Array=_Array))
    return configs


class _Array(list):
    def __init__(self, typ, n):
        super().__init__([0.0] * n)
        self._lock = threading.Lock()

    def get_lock(self):
        return self._lock


def _argv(monkeypatch, *extra):
    monkeypatch.setattr(sys, 'argv', [
        'moq-adaptive-bench', 'moqt://127.0.0.1:4433',
        '--interval', '0.001', '--start-mbps', '1', '--max-mbps', '1',
        '--max-subs', '1', '-j', '0.001', '--duration', '1', *extra,
    ])


@pytest.mark.parametrize('receive, expected', [(False, 1), (True, 0)])
async def test_main_exit_status_requires_received_data(monkeypatch, capsys, receive, expected):
    _processes(monkeypatch, receive=receive)
    _argv(monkeypatch, *([] if receive else ['--duration', '30']))
    assert await ab.main() == expected
    output = capsys.readouterr().out
    if not receive:
        assert 'ABORT: rx=0' in output
    else:
        assert 'duration cap reached' in output


async def test_exit_max_ends_the_run(monkeypatch, capsys):
    _processes(monkeypatch)
    _argv(monkeypatch, '--exit', 'max', '--duration', '30')
    assert await ab.main() == 0
    assert 'reached max' in capsys.readouterr().out


@pytest.mark.parametrize('signal, reason', [
    (dict(latency_mean_ms=900.0, latency_p90_ms=900.0, shortfall=False), 'p90 over threshold'),
    (dict(latency_mean_ms=1.0, latency_p90_ms=1.0, shortfall=True), 'delivery short of target'),
])
async def test_exit_max_ends_the_run_at_the_first_back_off(capsys, signal, reason):
    state = ab.BenchState()
    ticks = [0]

    async def observe():
        ticks[0] += 1
        if ticks[0] >= 50:
            state.stop.set()
        return ab.Signal(t=time.monotonic(), level=10, loss_pct=0, target_mbps=10,
                         tx_mbps=10, rx_mbps=10, **signal)

    actuator = SimpleNamespace(initial_level=10, unit='subs', min_level=1, max_level=20,
                               initial_step=1, step_floor=1, apply=AsyncMock(), observe=observe)
    controller = ab.AIMDController(actuator, state, interval_s=0.001,
                                   latency_threshold_ms=500.0, exit_at_max=True)
    await controller.run()
    assert state.ceiling_reason == reason and ticks[0] < 50
    assert f'ceiling ({reason})' in capsys.readouterr().out


@pytest.mark.parametrize('extra, why', [
    (['--exit', 'max', '--mode', 'subs', '--role', 'pub'], 'no max to reach'),
    (['-t', '-1'], 'seconds, or 0'),
    (['--mode', 'subs', '--step-subs', '0'], '--step-subs: above 0'),
    (['--interval', '0'], '--interval: seconds, above 0'),
    (['--interval', 'nan'], '--interval: seconds, above 0'),
    (['--mode', 'subs', '-S', '-1'], '-S/--stagger: seconds, 0 or more'),
    (['-P', '0'], 'must be 1 or more'),
])
def test_refuses(monkeypatch, capsys, extra, why):
    _argv(monkeypatch, *extra)
    with pytest.raises(SystemExit):
        ab.parse_args()
    assert why in capsys.readouterr().err


async def test_duration_cap_without_measurements_fails(monkeypatch):
    _processes(monkeypatch, receive=False)
    _argv(monkeypatch, '--duration', '1')
    assert await ab.main() == 1


async def test_no_data_abort_stays_failed_after_earlier_delivery():
    state = ab.BenchState()
    signals = [ab.Signal(t=time.monotonic(), level=1, latency_mean_ms=0,
                         latency_p90_ms=0, loss_pct=0, shortfall=False,
                         target_mbps=1, tx_mbps=1, rx_mbps=rx)
               for rx in (1, 0, 0, 0)]
    actuator = SimpleNamespace(initial_level=1, unit='Mbps',
                               apply=AsyncMock(), observe=AsyncMock(side_effect=signals))
    controller = ab.AIMDController(actuator, state, interval_s=0.001)
    await controller.run()
    assert state.received_data and state.failed
    assert 'no data received' in state.ceiling_reason


@pytest.mark.parametrize('published, expected', [(False, 1), (True, 0)])
async def test_fixed_publisher_requires_confirmation(monkeypatch, published, expected):
    _processes(monkeypatch, fixed=True, published=published)
    _argv(monkeypatch, '--mode', 'subs', '--role', 'pub')
    assert await ab.main() == expected


@pytest.mark.parametrize('mode, role', [('bw', 'both'), ('subs', 'both'),
                                       ('subs', 'sub'), ('subs', 'pub'),
                                       ('mp', 'both')])
@pytest.mark.parametrize('budget', [0, 123456])
async def test_cli_passes_transport_settings_to_every_worker(monkeypatch, mode, role, budget):
    configs = _processes(monkeypatch, fixed=role == 'pub')
    _argv(monkeypatch, '--mode', 'bw' if mode == 'mp' else mode,
          '--role', role, '--cc-algo', 'cubic', '--cc-options', 'Q0.02',
          '--batching', '--fc-window', '33554432',
          '--max-queued-bytes', str(budget), '--max-inflight-bytes', str(budget),
          '--keepalive', '2.5')
    if mode == 'mp':
        sys.argv.remove('moqt://127.0.0.1:4433')
        sys.argv.extend(['--mp', '--cert', 'certs/cert.pem', '--key', 'certs/key.pem'])
    assert await ab.main() == 0
    assert configs
    for _, cfg in configs:
        assert cfg['congestion_control_algorithm'] == 'cubic'
        assert cfg['congestion_control_options'] == 'Q0.02'
        assert cfg['batching'] is True
        assert cfg['flow_control_window'] == 33554432
        assert cfg['tx_max_queued_bytes'] == budget
        assert cfg['tx_max_inflight_bytes'] == (budget or None)
        assert cfg['keep_alive_interval'] == 2.5


class _Constructed(BaseException):
    """Stop at the transport constructor, before opening any socket."""


@pytest.mark.parametrize('kind', ['publisher', 'subscriber', 'batch', 'loopback'])
@pytest.mark.parametrize('budget', [None, 123456])
async def test_worker_applies_transport_settings(monkeypatch, kind, budget):
    captured = {}

    def capture(*args, **kwargs):
        captured.update(kwargs)
        raise _Constructed

    monkeypatch.setattr(workers, 'MOQTClient', capture)
    from aiomoqt import server
    monkeypatch.setattr(server, 'MOQTServer', capture)
    monkeypatch.setattr(workers, '_bridge_stop_event', lambda _: asyncio.Event())
    cfg = dict(relay_url='moqt://127.0.0.1:4433', sub_id=0,
               namespace='ns', trackname='track', port=4433,
               cert='test-cert', key='test-key',
               congestion_control_algorithm='cubic',
               congestion_control_options='Q0.02', batching=True,
               flow_control_window=33554432, tx_max_queued_bytes=0,
               tx_max_inflight_bytes=budget, keep_alive_interval=2.5)
    with pytest.raises(_Constructed):
        if kind == 'publisher':
            await workers._publisher_task(cfg, None, None, None)
        elif kind == 'subscriber':
            await workers._subscriber_task(cfg, None, None)
        elif kind == 'batch':
            relay = SimpleNamespace(host='127.0.0.1', port=4433, path='', use_quic=True)
            await workers._slot_supervisor(cfg, relay, asyncio.Event(), None, {}, 0)
        else:
            await workers._loopback_server_task(cfg, None, None, None)
    assert captured['congestion_control_algorithm'] == 'cubic'
    assert captured['congestion_control_options'] == 'Q0.02'
    assert captured['batching'] is True
    assert captured['flow_control_window'] == 33554432
    assert captured['tx_max_queued_bytes'] == 0
    assert captured['tx_max_inflight_bytes'] is budget
    assert captured['keep_alive_interval'] == 2.5


class _DryingQueue(_Queue):
    """Reads Empty between bursts, as mp.Queue does when its pipe runs dry."""

    def __init__(self, burst):
        super().__init__()
        self.burst = burst
        self.left = burst

    def get_nowait(self):
        if self.left == 0:
            self.left = self.burst
            raise queue.Empty
        self.left -= 1
        return super().get_nowait()


@pytest.mark.parametrize('kw', [dict(step_subs=0), dict(stagger=-1.0)])
def test_actuator_refuses_values_that_cannot_work(monkeypatch, kw):
    _processes(monkeypatch, receive=False)
    args = dict(force_quic=False, min_subs=1, max_subs=4, start_subs=1,
                step_subs=1, object_size=1000, per_sub_mbps=16.0,
                interval_s=1.0, stagger=0.0)
    with pytest.raises(ValueError):
        ab.SubsActuator('moqt://127.0.0.1:4433', 'ns', 'track', None, True,
                        **{**args, **kw})


@pytest.mark.parametrize('key', ['batch_size', 'num_subgroups'])
def test_worker_counts_refuse_zero(key):
    assert workers._count({}, key) == 1 and workers._count({key: 3}, key) == 3
    with pytest.raises(ValueError):
        workers._count({key: 0}, key)


def _subs_actuator(monkeypatch, mbps=16.0, **kw):
    _processes(monkeypatch, receive=False)
    return ab.SubsActuator('moqt://127.0.0.1:4433', 'ns', 'track', None, True,
                           force_quic=False, min_subs=1, max_subs=4, start_subs=1,
                           step_subs=1, object_size=1000, per_sub_mbps=mbps,
                           interval_s=1.0, stagger=0.0, **kw)


def _report(rx_mbps=16.0, p90=None, **extra):
    return {'kind': 'batch_stats', 'worker_id': 0, 'batch_size': 1, 'active': 1,
            'delivering': 1, 't': time.monotonic(), 'dt': 1.0,
            'rx_bytes': int(rx_mbps * 1e6 / 8), 'rx_objs': 30, 'loss': 0,
            'lat_n': 0 if p90 is None else 30, 'lat_p90_ms': p90 or 0.0,
            'lat_mean_ms': p90 or 0.0, 'jitter_ms': 0.0, 'total_objs': 30, **extra}


async def _mature_worker(act):
    await act.apply(1)
    act._spawned_t[0] -= 100.0
    return act._events_q


async def test_reports_are_read_between_ticks_past_a_dry_pipe(monkeypatch):
    act = _subs_actuator(monkeypatch)
    act._events_q = _DryingQueue(burst=5)
    await _mature_worker(act)
    for i in range(20):
        act._events_q.put(_report(seq=i))
    deadline = time.monotonic() + 5.0
    while act._events_q.qsize() and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert act._events_q.qsize() == 0
    assert act._latest_batch[0]['seq'] == 19
    await act.shutdown()


async def test_rx_covers_the_tick_on_a_two_second_gop(monkeypatch):
    act = _subs_actuator(monkeypatch)
    events = await _mature_worker(act)
    for _ in range(3):
        # The second without the I-frame last: under the shortfall ratio alone.
        events.put(_report(rx_mbps=18.6))
        events.put(_report(rx_mbps=13.4))
        sig = await act.observe()
        assert sig.rx_mbps == pytest.approx(16.0, abs=0.01)
        assert not sig.shortfall
    await act.shutdown()


async def test_a_report_read_on_several_ticks_is_one_sample(monkeypatch):
    """Ticks shorter than the report: a second without the I-frame is one
    short sample, however many ticks read it."""
    act = _subs_actuator(monkeypatch)
    events = await _mature_worker(act)
    events.put(_report(rx_mbps=12.6))
    for _ in range(3):
        sig = await act.observe()
        assert sig.rx_mbps < 0.85 * 16.0 and not sig.shortfall
    events.put(_report(rx_mbps=12.6))
    sig = await act.observe()
    assert sig.shortfall, 'a second short report in a row is'
    await act.shutdown()


async def test_controller_acts_on_the_worst_p90_of_the_tick(monkeypatch):
    act = _subs_actuator(monkeypatch)
    events = await _mature_worker(act)
    events.put(_report(p90=900.0))
    events.put(_report(p90=100.0))
    sig = await act.observe()
    assert (sig.latency_p90_ms, sig.latest_p90_ms) == (900.0, 100.0)
    events.put(_report(p90=100.0))
    sig = await act.observe()
    assert (sig.latency_p90_ms, sig.latest_p90_ms) == (100.0, 100.0)
    await act.shutdown()


async def test_a_young_workers_latency_is_not_counted(monkeypatch):
    act = _subs_actuator(monkeypatch)
    await act.apply(1)
    act._events_q.put(_report(p90=5000.0))
    act._drain_events()
    act._spawned_t[0] -= 100.0
    act._events_q.put(_report(p90=100.0))
    sig = await act.observe()
    assert sig.latency_p90_ms == 100.0
    await act.shutdown()


async def test_a_tick_without_a_report_keeps_the_last_figures(monkeypatch):
    act = _subs_actuator(monkeypatch)
    events = await _mature_worker(act)
    events.put(_report(rx_mbps=16.0, p90=100.0))
    await act.observe()
    sig = await act.observe()
    assert sig.rx_mbps == pytest.approx(16.0, abs=0.01)
    assert sig.latency_p90_ms == 100.0 and sig.latency_known
    await act.shutdown()


async def test_a_stale_report_warns_once(monkeypatch, capsys):
    act = _subs_actuator(monkeypatch)
    events = await _mature_worker(act)
    events.put(_report(t=time.monotonic() - 30.0))
    await act.observe()
    assert 'worker report 30s old' in capsys.readouterr().out
    events.put(_report())
    await act.observe()
    assert 'worker report' not in capsys.readouterr().out
    await act.shutdown()


@pytest.mark.parametrize('mode, has_tick', [('subs', True), ('bw', False)])
async def test_report_csv_keeps_its_columns(monkeypatch, tmp_path, mode, has_tick):
    _processes(monkeypatch)
    path = tmp_path / 'report.csv'
    _argv(monkeypatch, '--mode', mode, '--report', str(path))
    assert await ab.main() == 0
    with path.open(newline='') as f:
        rows = list(csv.DictReader(f))
    assert rows
    for row in rows:
        assert None not in row and None not in row.values()
        assert ('tick_p90_ms' in row) is has_tick
        assert ('worst_p90_ms' if has_tick else 'win_p90_ms') in row


class _Session:
    _profile = profile_for(18)

    async def client_session_init(self):
        pass

    async def async_closed(self):
        await asyncio.Event().wait()

    def close(self):
        pass


class _Client:
    connects = 0

    def __init__(self, *args, **kwargs):
        pass

    def connect(self):
        _Client.connects += 1
        return self

    async def __aenter__(self):
        return _Session()

    async def __aexit__(self, *exc):
        return False


def _slot_state():
    return {'active': False, 'since': 0.0, 'hist': None, 'refused': 0,
            'refusing': False, 'refused_reason': None}


async def test_slot_counts_a_refusal_until_it_subscribes(monkeypatch):
    """Refused with EXCESSIVE_LOAD, the slot waits idle on its session to
    be re-added, no sooner than the Retry Interval."""
    stop = asyncio.Event()
    state = _slot_state()
    seen = []

    class Track:
        calls = 0

        def __init__(self, *args, **kwargs):
            pass

        async def wait_closed(self):
            return None

        async def subscribe(self, **kwargs):
            Track.calls += 1
            if Track.calls == 1:
                raise MOQTRequestError(9, 'relay overloaded', retry_interval=201)
            seen.append(dict(state))
            stop.set()

    monkeypatch.setattr(workers, 'MOQTClient', _Client)
    monkeypatch.setattr(workers, 'SubscribedTrack', Track)
    monkeypatch.setattr(workers, 'REJOIN_BACKOFF_S', (0.0, 0.0))
    monkeypatch.setattr(_Client, 'connects', 0)
    relay = SimpleNamespace(host='127.0.0.1', port=4433, path='', use_quic=True)
    t0 = time.monotonic()
    task = asyncio.create_task(workers._slot_supervisor(
        dict(namespace='ns', trackname='t'), relay, stop, None, state, 0))
    async with asyncio.timeout(5):
        while not workers.readd_ready(state, time.monotonic()):
            await asyncio.sleep(0.01)
    assert time.monotonic() - t0 >= 0.19 and state['idle']
    workers.wake_slot(state, 'readd')
    await asyncio.wait_for(task, 5)
    assert _Client.connects == 1 and state['readds'] == 1
    assert seen[0]['refusing'] and seen[0]['refused'] == 1
    assert seen[0]['refused_reason'] == 'relay overloaded'
    assert state['refused'] == 1 and not state['refusing']


async def test_a_viewer_is_one_reporter_until_its_slot_cycles(monkeypatch):
    """A slot serving its own `.session/analytics` reports as one viewer
    across reopened sessions; a cycle brings the next viewer, a reporter
    of its own."""
    stop = asyncio.Event()
    state = workers.new_slot_state(workers.new_join_tally())
    serving = []

    class Client(_Client):
        def __init__(self, *args, **kwargs):
            self.session_analytics = None
            serving.append(self)

        async def __aenter__(self):
            if len(serving) == 2:
                state['cycle'] = True
            elif len(serving) == 3:
                stop.set()
            session = _Session()
            session._analytics_track = session._analytics_offer = None
            return session

    class Track:
        def __init__(self, *args, **kwargs):
            pass

        async def subscribe(self, **kwargs):
            pass

        async def wait_closed(self):
            # The first session's track ends: the slot reopens.
            if len(serving) != 1:
                await asyncio.sleep(3600)

    monkeypatch.setattr(workers, 'viewer_client', lambda *a: Client())
    monkeypatch.setattr(workers, 'SubscribedTrack', Track)
    monkeypatch.setattr(workers, 'REJOIN_BACKOFF_S', (0.0, 0.0))
    config = dict(namespace='ns', trackname='t', session_analytics='pub',
                  session_analytics_interval=1.0)
    await asyncio.wait_for(workers._slot_supervisor(
        config, None, stop, workers.new_viewer_stats(config), state, 0), 5)
    first, again, cycled = (c.session_analytics for c in serving)
    assert first is again and cycled is not first
    assert isinstance(cycled, SessionAnalytics)


async def test_a_track_not_yet_published_is_not_a_refusal(monkeypatch):
    stop = asyncio.Event()
    state = _slot_state()

    class Track:
        calls = 0

        def __init__(self, *args, **kwargs):
            pass

        async def wait_closed(self):
            return None

        async def subscribe(self, **kwargs):
            Track.calls += 1
            if Track.calls == 1:
                raise MOQTRequestError(4, 'does not exist')
            stop.set()

    real_sleep = asyncio.sleep
    monkeypatch.setattr(workers, 'MOQTClient', _Client)
    monkeypatch.setattr(workers, 'SubscribedTrack', Track)
    monkeypatch.setattr(workers.asyncio, 'sleep', lambda _s: real_sleep(0))
    relay = SimpleNamespace(host='127.0.0.1', port=4433, path='', use_quic=True)
    await workers._slot_supervisor(dict(namespace='ns', trackname='t'), relay,
                                   stop, None, state, 0)
    assert state['refused'] == 0 and not state['refusing']


async def test_actuator_totals_refusals_past_a_reaped_worker(monkeypatch):
    act = _subs_actuator(monkeypatch)
    events = await _mature_worker(act)
    events.put(_report(refused=5, refusing=3, refused_reason='relay overloaded'))
    sig = await act.observe()
    assert sig.refusing_subs == 3
    act._kill_worker(0)
    sig = await act.observe()
    assert sig.refusing_subs == 0
    assert act.refused_total == 5 and act.refused_reason == 'relay overloaded'
    await act.shutdown()


@pytest.mark.parametrize('refusing, onset, sustained', [
    (3, 'hold (relay refusing)', 'hold (relay refusing)'),
    (0, 'hold (watch)', 'hold (shortfall)'),
])
async def test_a_refused_shortfall_says_so(monkeypatch, capsys, refusing, onset, sustained):
    state = ab.BenchState()
    ticks = [0]

    async def observe():
        ticks[0] += 1
        if ticks[0] >= 8:
            state.stop.set()
        return ab.Signal(t=time.monotonic(), level=10, latency_mean_ms=1.0,
                         latency_p90_ms=1.0, loss_pct=0, shortfall=True,
                         target_mbps=10, tx_mbps=10, rx_mbps=10,
                         refusing_subs=refusing)

    actuator = SimpleNamespace(initial_level=10, unit='subs', min_level=1,
                               max_level=20, initial_step=1, step_floor=1,
                               apply=AsyncMock(), observe=observe)
    controller = ab.AIMDController(actuator, state, interval_s=0.001)
    await controller.run()
    out = capsys.readouterr().out
    assert onset in out and sustained in out
    assert ('hold (shortfall)' in out) is (not refusing)


async def test_retry_wait_honours_the_interval():
    stop = threading.Event()
    assert not await workers.retry_wait(MOQTRequestError(9, 'x', retry_interval=0), stop)
    assert not await workers.retry_wait(ValueError('x'), stop)
    t0 = time.monotonic()
    assert await workers.retry_wait(MOQTRequestError(9, 'x', retry_interval=1), stop)
    assert time.monotonic() - t0 < 0.05
    t0 = time.monotonic()
    assert await workers.retry_wait(MOQTRequestError(9, 'x', retry_interval=201), stop)
    assert time.monotonic() - t0 >= 0.19


async def test_retry_wait_stops_early():
    stop = threading.Event()
    asyncio.get_running_loop().call_later(0.05, stop.set)
    t0 = time.monotonic()
    assert await workers.retry_wait(MOQTRequestError(9, 'x', retry_interval=30000), stop)
    assert time.monotonic() - t0 < 2.0


@pytest.mark.parametrize('refusing, reaped', [(2, False), (0, True)])
async def test_only_a_silent_worker_is_reaped_as_starved(monkeypatch, refusing, reaped):
    act = _subs_actuator(monkeypatch)
    events = await _mature_worker(act)
    events.put(_report(rx_mbps=0, active=0, refused=refusing, refusing=refusing,
                       refused_reason='relay overloaded' if refusing else None))
    sig = await act.observe()
    assert (0 not in act._workers) is reaped
    assert (sig.failed_subs > 0) is reaped
    assert sig.refusing_subs == (0 if reaped else refusing)
    await act.shutdown()


def test_summary_names_the_refusals(capsys):
    state = ab.BenchState()
    actuator = SimpleNamespace(unit='subs', max_level=20, refused_total=7,
                               refused_reason='relay overloaded')
    controller = SimpleNamespace(actuator=actuator, high_water=10.0, pivots=[],
                                 held_at_max=False, eq_level=0.0, wanted_mbps=0.0)
    ab._print_summary(state, controller, 1, None)
    assert '7 subscribes by the relay (relay overloaded)' in capsys.readouterr().out


# -- a slot that lost objects or runs late is not delivering --------------

def _feed(stats, groups, size=8):
    for g in groups:
        for o in range(size):
            stats.on_object(SimpleNamespace(group_id=g, object_id=o, subgroup_id=0,
                                            extensions=None), 100, 0)


@pytest.mark.parametrize('groups, lost', [((0, 1, 2, 3, 4, 5), 0),
                                          ((0, 1, 3, 4, 5), 8)])
async def test_a_batch_slot_missing_a_group_is_not_delivering(monkeypatch, groups, lost):
    async def supervisor(config, relay, stop_ev, stats, state, delay, shared):
        state['active'] = True
        _feed(stats, groups)
        await stop_ev.wait()

    monkeypatch.setattr(workers, '_slot_supervisor', supervisor)
    monkeypatch.setattr(workers, 'SharedTransport',
                        lambda **kw: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(workers, 'STATS_INTERVAL_S', 0.01)
    stop, reports = threading.Event(), queue.Queue()
    task = asyncio.create_task(workers._subscriber_batch_task(
        dict(worker_id=0, batch_size=1, relay_url='moqt://127.0.0.1:4433'),
        stop, reports))
    report = await asyncio.to_thread(reports.get, timeout=5)
    stop.set()
    await task
    assert report['loss'] == lost and report['active'] == 1
    assert report['lossy'] == (1 if lost else 0)
    assert report['delivering'] == (0 if lost else 1)


def _judged():
    return {'since': 0.0, 'hist': None, 'lost': 0, 'lost_at': float('-inf')}


def test_a_slot_is_lossy_for_a_window_after_its_last_loss():
    state, snap = _judged(), {'loss': 0, 'lat_n': 0, 'lat_p90_ms': 0.0}
    assert workers.judge_slot(state, snap, 10.0, 3.0, 0, 0) == (True, False, False, False)
    snap['loss'] = 2
    assert workers.judge_slot(state, snap, 11.0, 3.0, 0, 0) == (False, True, False, False)
    assert workers.judge_slot(state, snap, 13.5, 3.0, 0, 0) == (False, True, False, False)
    assert workers.judge_slot(state, snap, 14.5, 3.0, 0, 0) == (True, False, False, False)


@pytest.mark.parametrize('late_ms, p90, late', [(500, 501.0, True), (500, 499.0, False),
                                                (0, 5000.0, False)])
def test_a_slot_over_the_threshold_is_not_delivering(late_ms, p90, late):
    snap = {'loss': 0, 'lat_n': 30, 'lat_p90_ms': p90}
    assert workers.judge_slot(_judged(), snap, 10.0, 3.0, 0, late_ms) == (not late, False, late, False)


async def test_actuator_reports_lossy_and_late_slots(monkeypatch):
    act = _subs_actuator(monkeypatch)
    events = await _mature_worker(act)
    events.put(_report(delivering=0, lossy=1, late=1, loss=8, total_objs=40))
    sig = await act.observe()
    assert (sig.lossy_subs, sig.late_subs, sig.delivering_subs) == (1, 1, 0)
    assert sig.health == 'degraded'
    act._kill_worker(0)
    assert act.lost_total == (8, 40)
    await act.shutdown()


@pytest.mark.parametrize('fields, label', [
    (dict(refusing_subs=1, lossy_subs=1), 'hold (relay refusing)'),
    (dict(lossy_subs=1, late_subs=1), 'hold (subs losing objects)'),
    (dict(late_subs=1), 'hold (subs over threshold)'),
    ({}, 'hold (shortfall)'),
])
def test_a_shortfall_hold_names_its_cause(fields, label):
    sig = ab.Signal(t=0.0, level=1, latency_mean_ms=1.0, latency_p90_ms=1.0, loss_pct=0,
                    shortfall=True, target_mbps=1, tx_mbps=1, rx_mbps=1, **fields)
    assert ab._hold_label(sig, 'hold (shortfall)') == label


def test_summary_reports_the_loss(capsys):
    state = ab.BenchState()
    actuator = SimpleNamespace(unit='subs', max_level=20, refused_total=0,
                               lost_total=(8, 392))
    controller = SimpleNamespace(actuator=actuator, high_water=10.0, pivots=[],
                                 held_at_max=False, eq_level=0.0, wanted_mbps=0.0,
                                 peak_lossy=(2, 10),
                                 peak_late=(0, 0), peak_starved=(0, 0),
                                 latency_measured=True)
    ab._print_summary(state, controller, 1, None)
    out = capsys.readouterr().out
    assert 'Lost:        8 objects (2.00%), whole groups included' in out
    assert 'peak 2 of 10 subscribers losing objects' in out
    assert 'over the threshold' not in out


@pytest.mark.parametrize('role, extra, late_ms', [
    ('both', (), 100.0),
    ('both', ('--latency-threshold', '500'), 500.0),
    ('sub', (), 0.0),
])
async def test_slots_judge_latency_only_on_one_host(monkeypatch, role, extra, late_ms):
    configs = _processes(monkeypatch, fixed=role == 'pub')
    _argv(monkeypatch, '--mode', 'subs', '--role', role, *extra)
    await ab.main()
    subs = [cfg for name, cfg in configs if name == 'sub_batch_worker_entry']
    assert subs and all(cfg['slot_latency_ms'] == late_ms for cfg in subs)


def _ramp(monkeypatch, *extra):
    monkeypatch.setattr(sys, 'argv', ['moq-adaptive-bench', 'moqt://127.0.0.1:4433',
                                      '--mode', 'subs', '--step-subs', '50', *extra])
    return ab.parse_args()


@pytest.mark.parametrize('extra, interval, stagger', [
    (['-R', '10'], 5.0, 0.1),
    (['--ramp-rate', '10', '--spread', '0.2'], 5.0, 0.02),
    (['-R', '10', '--spread', '0'], 5.0, 0.0),
    (['-j', '5', '--stagger', '0.02'], 5.0, 0.02),
    (['-j', '5', '-S', '0.02'], 5.0, 0.02),
    ([], None, 0.1),
])
def test_ramp_rate_sets_the_group_interval_and_stagger(monkeypatch, extra, interval, stagger):
    args = _ramp(monkeypatch, *extra)
    assert (args.group_interval, args.stagger) == (interval, stagger)


@pytest.mark.parametrize('extra, why', [
    (['--spread', '0.5'], '--spread needs --ramp-rate'),
    (['-R', '0'], 'above 0'),
    (['-R', '10', '--spread', '1.5'], 'a share from 0 to 1'),
    (['-R', '10', '-j', '5'], 'drop them'),
    (['-R', '10', '--stagger', '0.1'], 'drop them'),
    (['-R', '10', '-S', '0.1'], 'drop them'),
])
def test_ramp_rate_refuses(monkeypatch, capsys, extra, why):
    with pytest.raises(SystemExit):
        _ramp(monkeypatch, *extra)
    assert why in capsys.readouterr().err


def test_ramp_rate_is_subs_mode_only(monkeypatch, capsys):
    monkeypatch.setattr(sys, 'argv', ['moq-adaptive-bench', 'moqt://127.0.0.1:4433', '-R', '10'])
    with pytest.raises(SystemExit):
        ab.parse_args()
    assert 'subs-mode only' in capsys.readouterr().err


# -- --fc-window keyframe ------------------------------------------------------

@pytest.mark.parametrize('video, window', [
    ('480p', 79 * 1024), ('1080p', 391 * 1024), ('4kuhd', 1454 * 1024)])
def test_keyframe_window_is_twice_the_key_frame(monkeypatch, video, window):
    _argv(monkeypatch, '--mode', 'subs', '--video', video, '--fc-window', 'keyframe')
    args = ab.parse_args()
    assert (args.viewer_fc_window, args.fc_window) == (window, None)


@pytest.mark.parametrize('extra', [
    ('--mode', 'subs'), (), ('--mode', 'subs', '--video', '1080p', '--role', 'pub')],
    ids=['no-video', 'bw-mode', 'role-pub'])
def test_keyframe_window_needs_video_viewers(monkeypatch, capsys, extra):
    _argv(monkeypatch, *extra, '--fc-window', 'keyframe')
    with pytest.raises(SystemExit):
        ab.parse_args()
    assert 'needs --video in subs mode' in capsys.readouterr().err


def test_window_bytes_and_default_are_as_before(monkeypatch):
    _argv(monkeypatch, '--mode', 'subs', '--video', '1080p', '--fc-window', '123456')
    args = ab.parse_args()
    assert (args.fc_window, args.viewer_fc_window) == (123456, None)
    _argv(monkeypatch, '--mode', 'subs', '--video', '1080p')
    args = ab.parse_args()
    assert (args.fc_window, args.viewer_fc_window) == (None, None)


def test_keyframe_is_adaptive_bench_only(monkeypatch):
    from aiomoqt.tools import sub_bench
    url = 'moqt://127.0.0.1:4433'
    monkeypatch.setattr(sys, 'argv', ['sub_bench', url, '--fc-window', 'keyframe'])
    with pytest.raises(SystemExit):
        sub_bench.parse_args()
    monkeypatch.setattr(sys, 'argv', ['sub_bench', url, '--fc-window', '65536'])
    assert sub_bench.parse_args().fc_window == 65536


@pytest.mark.parametrize('keyframe', [False, True], ids=['default', 'keyframe'])
async def test_viewer_window_and_publisher_untouched(monkeypatch, capsys, keyframe):
    configs = _processes(monkeypatch)
    extra = ('--fc-window', 'keyframe') if keyframe else ()
    _argv(monkeypatch, '--mode', 'subs', '--video', '1080p', *extra)
    assert await ab.main() == 0
    subs = [cfg for name, cfg in configs if name == 'sub_batch_worker_entry']
    pubs = [cfg for name, cfg in configs if name == 'pub_worker_entry']
    assert subs and pubs
    assert all(cfg.get('flow_control_window') == (400_384 if keyframe else None)
               for cfg in subs)
    assert all('flow_control_window' not in cfg for cfg in pubs)
    out = capsys.readouterr().out
    assert ('viewer window:      391 KiB (keyframe: 2 x 200,000 B)' in out) is keyframe


# -- viewers and session analytics ------------------------------------------

def test_session_analytics_flags_are_off_by_default(monkeypatch):
    _argv(monkeypatch, '--mode', 'subs')
    assert ab.parse_args().viewer_session_analytics is None
    for mode in ('pub', 'sub', 'both'):
        _argv(monkeypatch, '--mode', 'subs', '--role', 'sub',
              '--viewer-session-analytics', mode)
        args = ab.parse_args()
        assert (args.viewer_session_analytics,
                args.viewer_session_analytics_interval) == (mode, 2.0)
    _argv(monkeypatch, '--mode', 'subs', '--viewer-session-analytics', 'pub',
          '--viewer-session-analytics-interval', '0.25')
    assert ab.parse_args().viewer_session_analytics_interval == 0.25


@pytest.mark.parametrize('extra, why', [
    (['--viewer-session-analytics', 'sub'], 'for subs-mode viewers'),
    (['--mode', 'subs', '--role', 'pub', '--viewer-session-analytics', 'pub'],
     'not --role pub'),
    (['--mode', 'subs', '--viewer-session-analytics', 'on'], 'invalid choice'),
    (['--mode', 'subs', '--viewer-session-analytics-interval', '2'], 'pub or both'),
    (['--mode', 'subs', '--viewer-session-analytics', 'sub',
      '--viewer-session-analytics-interval', '2'], 'pub or both'),
    (['--mode', 'subs', '--viewer-session-analytics', 'both',
      '--viewer-session-analytics-interval', '0.0001'], '1 ms or more'),
    (['--mode', 'subs', '--viewer-session-analytics', 'both',
      '--viewer-session-analytics-interval', 'nan'], '1 ms or more'),
])
def test_session_analytics_flags_refuse(monkeypatch, capsys, extra, why):
    _argv(monkeypatch, *extra)
    with pytest.raises(SystemExit):
        ab.parse_args()
    assert why in capsys.readouterr().err


@pytest.mark.parametrize('mode, follow, serve', [
    (None, False, False), ('sub', True, False), ('pub', False, True),
    ('both', True, True)])
async def test_viewers_take_the_session_analytics_settings(monkeypatch, tmp_path, capsys,
                                                           mode, follow, serve):
    configs = _processes(monkeypatch, report=dict(reports_rx=4, reports_served=3))
    path = tmp_path / 'report.csv'
    extra = () if mode is None else ('--viewer-session-analytics', mode)
    _argv(monkeypatch, '--mode', 'subs', '--report', str(path), *extra)
    assert await ab.main() == 0
    subs = [cfg for name, cfg in configs if name == 'sub_batch_worker_entry']
    assert subs and all((cfg['session_analytics'], cfg['session_analytics_interval'])
                        == (mode, 2.0) for cfg in subs)
    out = capsys.readouterr().out
    with path.open(newline='') as f:
        rows = list(csv.DictReader(f))
    assert rows and all(None not in row and None not in row.values() for row in rows)
    if mode is None:
        assert 'session analytics:' not in out and 'rpt in/s' not in out
        assert 'reports_rx_per_s' not in rows[0]
        return
    assert ("subscribe to the relay's .session/analytics (rpt in/s)" in out) is follow
    assert ('publish their own every 2 s (rpt out/s)' in out) is serve
    assert 'loss   rpt in/s  rpt out/s  action' in out
    assert {row['reports_rx_per_s'] for row in rows} == {'4.00' if follow else ''}
    assert {row['reports_served_per_s'] for row in rows} == {'3.00' if serve else ''}


@pytest.mark.parametrize('kw, rates', [
    ({}, (None, None)),
    (dict(session_analytics='sub'), ((5.0, None), (6.0, None))),
    (dict(session_analytics='pub'), ((None, 3.0), (None, 4.0))),
    (dict(session_analytics='both'), ((5.0, 3.0), (6.0, 4.0))),
])
async def test_actuator_gives_reports_per_second(monkeypatch, kw, rates):
    act = _subs_actuator(monkeypatch, **kw)
    events = await _mature_worker(act)
    events.put(_report(reports_rx=4, reports_served=2))
    events.put(_report(reports_rx=6, reports_served=4))
    sig = await act.observe()
    got = (sig.reports_rx_per_s, sig.reports_served_per_s)
    assert got == (rates if rates == (None, None) else rates[0])
    # No report this tick: the last one's rate.
    sig = await act.observe()
    got = (sig.reports_rx_per_s, sig.reports_served_per_s)
    assert got == (rates if rates == (None, None) else rates[1])
    await act.shutdown()


@pytest.mark.parametrize('rates, header, row', [
    ((None, None), 'loss   action', '0.0%   ramp'),
    ((4.0, None), 'loss   rpt in/s  rpt out/s  action', '0.0%   4.0       -          ramp'),
    ((4.0, 3.9), 'loss   rpt in/s  rpt out/s  action', '0.0%   4.0       3.9        ramp'),
])
def test_a_row_shows_the_report_rates(capsys, rates, header, row):
    actuator = SimpleNamespace(unit='subs', initial_level=8)
    controller = ab.AIMDController(actuator, ab.BenchState(), interval_s=1.0)
    sig = ab.Signal(t=controller.t0 + 12, level=8, latency_mean_ms=3.0, latency_p90_ms=5.0,
                    loss_pct=0, shortfall=False, target_mbps=1, tx_mbps=1, rx_mbps=1,
                    target_subs=8, delivering_subs=8, reports_rx_per_s=rates[0],
                    reports_served_per_s=rates[1])
    controller._emit(sig, 'ramp', force=True)
    out = capsys.readouterr().out
    assert header in out and out.rstrip().endswith(row)


def test_served_reports_outlast_their_session():
    state = workers.new_slot_state(workers.new_join_tally())
    track = SimpleNamespace(sent=3)
    state['session'] = SimpleNamespace(_analytics_track=track)
    assert workers.served_reports(state) == 3
    # Closing, the session drops its track; the count is kept.
    state['session']._analytics_track = None
    track.sent = 5
    workers._end_served(state)
    assert (state['session'], state['served_track']) == (None, None)
    state['session'] = SimpleNamespace(_analytics_track=None)
    assert workers.served_reports(state) == 5


def test_served_reports_count_those_published_on_request():
    state = workers.new_slot_state(workers.new_join_tally())
    first, second = SimpleNamespace(sent=2), SimpleNamespace(sent=4)
    state['session'] = SimpleNamespace(_analytics_track=None,
                                       _analytics_offer=first)
    assert workers.served_reports(state) == 2
    # Withdrawn and asked again: a new offer, the old one's count kept.
    state['session']._analytics_offer = second
    assert workers.served_reports(state) == 6
    workers._end_served(state)
    assert workers.served_reports(state) == 6


@pytest.mark.parametrize('mode', ['sub', 'both'])
async def test_a_batch_reports_session_analytics_over_each_interval(monkeypatch, mode):
    async def supervisor(config, relay, stop_ev, stats, state, delay, shared):
        state['reports']['reports_rx'] += 2
        state['session'] = SimpleNamespace(_analytics_track=SimpleNamespace(sent=3))
        await stop_ev.wait()

    monkeypatch.setattr(workers, '_slot_supervisor', supervisor)
    monkeypatch.setattr(workers, 'SharedTransport',
                        lambda **kw: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(workers, 'STATS_INTERVAL_S', 0.01)
    stop, reports = threading.Event(), queue.Queue()
    task = asyncio.create_task(workers._subscriber_batch_task(
        dict(worker_id=0, batch_size=3, relay_url='moqt://127.0.0.1:4433',
             session_analytics=mode), stop, reports))
    first = await asyncio.to_thread(reports.get, timeout=5)
    second = await asyncio.to_thread(reports.get, timeout=5)
    stop.set()
    await task
    assert (first['reports_rx'], first['reports_served']) == (6, 9 if mode == 'both' else 0)
    assert (second['reports_rx'], second['reports_served']) == (0, 0)


def _collecting(counts):
    """A session handler for the relay: SUBSCRIBE to each client session's
    `.session/analytics`, as aiomoqt-relay --collect-session-analytics does,
    counting the reports by session."""
    async def ask(session):
        def got(msg, *_):
            if msg.payload:
                counts[session] += 1
        with contextlib.suppress(Exception):
            await session.subscribe(".session", "analytics", wait_response=True,
                                    priority=255, on_object=got)
    return lambda session: asyncio.ensure_future(ask(session))


@requires_certs
@pytest.mark.parametrize("use_quic, draft, on", [(True, 18, True), (False, 22, True),
                                                 (True, 22, False)],
                         ids=["quic-18", "wt-22", "quic-22-off"])
async def test_viewers_follow_and_serve_session_analytics_through_the_relay(
        monkeypatch, use_quic, draft, on):
    """Two viewers at a relay with --session-analytics that collects each
    client's reports: the batch reports count both ways, and none when off."""
    monkeypatch.setattr(relay, "_session_analytics", True)
    monkeypatch.setattr(relay, "_session_analytics_interval_s", 1.0)
    _clear()
    port = free_udp_port()
    server = relay._build_server("127.0.0.1", port, CERT, KEY, use_quic=use_quic,
                                 draft=draft)
    collected = collections.Counter()
    server.register_session_handler(_collecting(collected))
    handle = await server.serve()
    url = f"moqt://127.0.0.1:{port}" if use_quic else f"https://127.0.0.1:{port}/"
    config = dict(relay_url=url, namespace="aiomoqt", trackname="video", insecure=True,
                  draft=draft, worker_id=0, batch_size=2,
                  session_analytics='both' if on else None,
                  session_analytics_interval=1.0)
    got = []

    def done():
        if len(got) < 3:
            return False
        return not on or (sum(m['reports_rx'] for m in got) >= 2
                          and sum(m['reports_served'] for m in got) >= 2)
    try:
        client = MOQTClient("127.0.0.1", port, path="/", use_quic=use_quic,
                            verify_tls=False, supported_drafts=draft)
        async with client.connect() as pub:
            await pub.client_session_init()
            await _Prod(pub, "aiomoqt", "video").publish()
            await until_published("aiomoqt", ["video"])
            reports, stop_ev = queue.Queue(), threading.Event()
            task = asyncio.create_task(
                workers._subscriber_batch_task(config, stop_ev, reports))
            try:
                async with asyncio.timeout(20):
                    while not done():
                        await asyncio.sleep(0.05)
                        assert not task.done(), task.exception()
                        while not reports.empty():
                            msg = reports.get()
                            if msg['active'] == 2:
                                got.append(msg)
            finally:
                stop_ev.set()
                await asyncio.wait_for(task, 10)
    finally:
        await server.close_sessions(timeout=1.0)
        handle.close()
        _clear()
    rx = sum(m['reports_rx'] for m in got)
    served = sum(m['reports_served'] for m in got)
    if on:
        assert rx >= 2 and served >= 2
        assert len(collected) == 2, 'both viewers served'
    else:
        assert (rx, served) == (0, 0) and not collected
