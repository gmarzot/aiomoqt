"""adaptive_bench viewers the relay ends or refuses: idle on their
sessions until the controller re-adds them, no faster than the run's
groups joined; only a lost session redials, after a back-off. Through
aiomoqt-relay, raw QUIC and WebTransport."""
import asyncio
import queue
import random
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from aiomoqt.context import profile_for
from aiomoqt.tests._certs import requires_certs
from aiomoqt.tests.test_adaptive_bench_hold import FakeRelay, _hold
from aiomoqt.tests.test_bench_delivery_timeout import (  # noqa: F401
    _NS, _QUIC, _Rig, _Slot, _stall, _until, tables)
from aiomoqt.tools import adaptive_bench as ab
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.track import SubscribedTrack
from aiomoqt.types import MOQTRequestError, SubscribeDoneCode
from aiomoqt.utils import workers


# -- pieces ----------------------------------------------------------

def test_the_rejoin_wait_doubles_with_jitter_to_its_cap():
    first, cap = workers.REJOIN_BACKOFF_S
    rng = random.Random(1)
    for step, base in ((0, first), (1, 2 * first), (2, cap), (9, cap)):
        waits = [workers.rejoin_wait(step, rng) for _ in range(200)]
        assert min(waits) >= 0.5 * base and max(waits) <= 1.5 * base
        assert max(waits) - min(waits) > 0.5 * base


def test_refusals_for_load_are_told_apart():
    s = SimpleNamespace(_profile=profile_for(18))
    assert workers.refused_for_load(MOQTRequestError(0x09, "relay overloaded"), s)
    assert not workers.refused_for_load(MOQTRequestError(0x10, "no track"), s)
    assert not workers.refused_for_load(TimeoutError(), s)


def test_an_idle_slot_is_ready_once_its_retry_interval_passed():
    state = workers.new_slot_state(workers.new_join_tally())
    assert not workers.readd_ready(state, 10.0)
    state.update(idle=True, readd_at=12.0)
    assert not workers.readd_ready(state, 11.0)
    assert workers.readd_ready(state, 12.0)
    state['readd'] = True
    assert not workers.readd_ready(state, 13.0)
    assert workers._done_name(int(SubscribeDoneCode.TOO_FAR_BEHIND)) == "TOO_FAR_BEHIND"


def _arr():
    return workers.MP_CTX.Array('d', 2)


def _actuator(**batches):
    """SubsActuator.readd()'s state: latest batch per worker, its Array."""
    return SimpleNamespace(
        _readd_arrays={wid: _arr() for wid in batches}, _latest_batch=batches,
        stagger=0.25, _readd_free_at=0.0)


def test_grants_follow_the_ready_viewers_spaced_by_the_stagger():
    act = _actuator(a={'idle_ready': 3}, b={'idle_ready': 2})
    t0 = time.monotonic()
    assert ab.SubsActuator.readd(act, 4) == 4
    a, b = act._readd_arrays['a'], act._readd_arrays['b']
    assert (a[0], b[0]) == (3, 1)
    assert b[1] - a[1] == pytest.approx(3 * 0.25)
    assert act._readd_free_at == pytest.approx(a[1] + 4 * 0.25)
    assert a[1] >= t0
    # Nothing granted twice: one more for b, after the four before it.
    free = act._readd_free_at
    assert ab.SubsActuator.readd(act, 4) == 1
    assert b[0] == 2 and b[1] >= free
    assert ab.SubsActuator.readd(act, 4) == 0
    # Taken or lapsed grants make room again.
    act._latest_batch['a'].update(readd_used=3, idle_ready=1)
    assert ab.SubsActuator.readd(act, 4) == 1


def _sig(**kw):
    base = dict(t=time.monotonic(), level=100, latency_mean_ms=10,
                latency_p90_ms=10, loss_pct=0, shortfall=False, target_mbps=100,
                tx_mbps=100, rx_mbps=100, target_subs=100, active_subs=90,
                delivering_subs=90)
    return ab.Signal(**{**base, **kw})


def _aimd(sigs, threshold=250):
    state = ab.BenchState()
    sigs = list(sigs)
    granted = []

    async def observe():
        sig = sigs.pop(0)
        if not sigs:
            state.stop.set()
        return sig

    def readd(n):
        granted.append(n)
        return n

    act = SimpleNamespace(initial_level=100, unit='subs', min_level=10,
                          max_level=1000, initial_step=10, step_floor=10,
                          per_sub_mbps=1.0, apply=AsyncMock(), observe=observe,
                          readd=readd)
    ctl = ab.AIMDController(act, state, interval_s=0.001,
                            latency_threshold_ms=threshold)
    actions = []
    ctl._emit = lambda sig, action, force=False: actions.append(action)
    return ctl, actions, act, granted


async def test_the_controller_re_adds_a_group_a_tick_and_holds_its_level():
    ctl, actions, act, granted = _aimd([_sig(idle_subs=25, idle_ready=25)] * 5)
    await ctl.run()
    assert granted and max(granted) <= act.step_floor
    assert actions.count('re-add') == len(granted)
    assert all(call.args[0] == 100 for call in act.apply.await_args_list)


async def test_no_re_add_while_the_latency_judgement_backs_off():
    ctl, actions, _, granted = _aimd(
        [_sig(latency_p90_ms=900, idle_subs=25, idle_ready=25)] * 6)
    await ctl.run()
    assert not granted
    assert any('back-off' in a for a in actions)


async def test_with_the_judgement_off_re_adds_go_on():
    # --latency-threshold 100000 --shortfall-ratio 0.5, a fixed level.
    sigs = [_sig(latency_p90_ms=900, shortfall=True, idle_subs=25,
                 idle_ready=25)] * 6
    ctl, actions, act, granted = _aimd(sigs, threshold=100000)
    await ctl.run()
    assert len(granted) == 5 and max(granted) == act.step_floor


class _IdleRelay(FakeRelay):
    """FakeRelay with idle viewers to re-add."""

    def __init__(self, *a, idle=120, **kw):
        super().__init__(*a, **kw)
        self.idle, self.granted = idle, []

    def readd(self, n):
        self.granted.append(n)
        self.idle -= n
        return n

    async def observe(self):
        sig = await super().observe()
        sig.idle_subs = sig.idle_ready = self.idle
        return sig


async def test_hold_re_adds_at_most_a_group_a_tick():
    relay_ = _IdleRelay(lambda level, t: 20)
    ctl, _, _ = _hold(relay_, duration_s=0.05)
    await ctl.run()
    assert relay_.granted and max(relay_.granted) <= relay_.step_floor
    assert sum(relay_.granted) == 120


def test_the_row_reads_asked_live_idle():
    ctl, _, _, _ = _aimd([])
    assert ctl._viewer_note(_sig()) == ""
    note = ctl._viewer_note(_sig(active_subs=95, idle_subs=5, ended_total=7,
                                 refused_total=2, readds_total=4))
    assert note == "  [95 live, 5 idle; +7 ended, +2 refused, +4 re-added]"
    note = ctl._viewer_note(_sig(active_subs=99, idle_subs=1, ended_total=8,
                                 refused_total=2, readds_total=6))
    assert note == "  [99 live, 1 idle; +1 ended, +0 refused, +2 re-added]"


def test_the_summary_counts_the_viewers(capsys):
    ctl, _, act, _ = _aimd([])
    act.viewer_total, act.ended_reason = (7, 6, 1), "TOO_FAR_BEHIND"
    ctl.last_sig = _sig(target_subs=100, active_subs=97, idle_subs=3,
                        refused_total=2)
    ab._print_summary(ab.BenchState(), ctl, 1, SimpleNamespace())
    out = capsys.readouterr().out
    assert ("Viewers:     100 asked, 97 live, 3 idle at the end; 7 ended by the "
            "relay (TOO_FAR_BEHIND), 2 SUBSCRIBEs refused, 6 re-added on their "
            "sessions, 1 redials after a lost session") in out
    act.viewer_total = (0, 0, 0)
    ctl.last_sig = _sig()
    ab._print_summary(ab.BenchState(), ctl, 1, SimpleNamespace())
    assert "Viewers:" not in capsys.readouterr().out


def test_rejoin_is_gone(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["adaptive_bench", "moqt://h:1", "--mode",
                                      "subs", "--rejoin", "never"])
    with pytest.raises(SystemExit):
        ab.parse_args()
    assert "unrecognized arguments: --rejoin" in capsys.readouterr().err


# -- through aiomoqt-relay -------------------------------------------

@pytest.fixture
def dials(monkeypatch):
    """Sessions the slots dial."""
    made = []
    real = workers.viewer_client

    def counted(*a, **kw):
        made.append(time.monotonic())
        return real(*a, **kw)
    monkeypatch.setattr(workers, "viewer_client", counted)
    return made


@pytest.fixture
def subscribes(monkeypatch):
    """Monotonic time of each SUBSCRIBE the slots send."""
    sent = []

    class Counted(SubscribedTrack):
        async def subscribe(self, *a, **kw):
            sent.append(time.monotonic())
            return await super().subscribe(*a, **kw)
    monkeypatch.setattr(workers, "SubscribedTrack", Counted)
    return sent


@requires_certs
@_QUIC
@pytest.mark.usefixtures("tables")
async def test_a_viewer_ended_too_far_behind_idles_on_its_session(
        use_quic, monkeypatch, dials):
    monkeypatch.setattr(relay, "_max_queue_age_s", 0.5)
    async with _Rig(use_quic, object_size=20_000, rate=30) as rig:
        slot = _Slot(rig)
        state = slot.state
        try:
            assert await _until(lambda: state['active']
                                and slot.stats.total_objects > 3)
            (d,) = rig.downstream()
            session = d.session
            gate = _stall(session)
            assert await _until(lambda: state['idle'], 6)
            gate.set()
            assert state['ended'] == 1 and state['ended_reason'] == "TOO_FAR_BEHIND"
            await asyncio.sleep(1.5)
            assert state['idle'] and not state['active']
            assert len(dials) == 1 and state['reopened'] == 0
            assert not rig.downstream()
            state['readd'] = True
            state['wake'].set()
            assert await _until(lambda: state['active'], 4)
            (d,) = rig.downstream()
            assert d.session is session, "re-added on its session"
            got = slot.stats.total_objects
            assert await _until(lambda: slot.stats.total_objects > got + 3)
            assert len(dials) == 1 and state['readds'] == 1
        finally:
            await slot.close()


async def _batch(rig, k, stagger):
    """One batch worker of k viewer slots in this loop, its re-add Array and
    a queue of its reports."""
    config = dict(worker_id=0, batch_size=k, stagger=stagger,
                  relay_url=rig.url, insecure=True, draft=rig.draft,
                  namespace=_NS, trackname="video", readd=_arr())
    stop, events = threading.Event(), queue.Queue()
    task = asyncio.create_task(
        workers._subscriber_batch_task(config, stop, events))
    return config['readd'], stop, events, task


def _latest(events, into):
    while True:
        try:
            msg = events.get_nowait()
        except queue.Empty:
            return into
        if msg.get('kind') == 'batch_stats':
            into.update(msg)


@requires_certs
@_QUIC
@pytest.mark.usefixtures("tables")
async def test_a_burst_of_cuts_is_re_added_at_the_join_pace(
        use_quic, monkeypatch, dials, subscribes):
    monkeypatch.setattr(relay, "_max_queue_age_s", 0.5)
    k, stagger, step, tick = 4, 0.25, 2, 0.6
    async with _Rig(use_quic, object_size=20_000, rate=30) as rig:
        arr, stop, events, task = await _batch(rig, k, stagger)
        latest = {}
        try:
            assert await _until(lambda: len(rig.downstream()) == k, 8)
            assert await _until(lambda: _latest(events, latest).get('active') == k, 6)
            joined = sorted(subscribes)
            gates = [_stall(d.session) for d in rig.downstream()]
            assert await _until(lambda: _latest(events, latest).get('idle') == k, 8)
            for gate in gates:
                gate.set()
            assert latest['ended'] == k and len(dials) == k
            before = len(subscribes)
            act = SimpleNamespace(_readd_arrays={0: arr}, _latest_batch={0: latest},
                                  stagger=stagger, _readd_free_at=0.0)
            grants = []
            end = time.monotonic() + 10
            while latest.get('readds', 0) < k and time.monotonic() < end:
                grants.append(ab.SubsActuator.readd(act, step))
                await asyncio.sleep(tick)
                _latest(events, latest)
            readds = sorted(subscribes[before:])
            assert len(readds) == k and latest['readds'] == k
            assert max(grants) <= step
            gaps = [b - a for a, b in zip(readds, readds[1:])]
            assert min(gaps) >= 0.9 * stagger, gaps
            assert min(gaps) >= 0.9 * min(b - a for a, b in zip(joined, joined[1:]))
            assert len(dials) == k, "no new session"
            assert await _until(lambda: _latest(events, latest).get('active') == k, 6)
            assert latest['reopened'] == 0 and latest['idle'] == 0
        finally:
            stop.set()
            await asyncio.wait_for(task, 8)


def _readd_when_ready(state) -> bool:
    """Re-add the slot whenever it is ready, as the controller would;
    True once it is subscribed."""
    if workers.readd_ready(state, time.monotonic()):
        state['readd'] = True
        state['wake'].set()
    return state['active']


@requires_certs
@_QUIC
@pytest.mark.usefixtures("tables")
async def test_an_excessive_load_refusal_waits_out_its_retry_interval(
        use_quic, monkeypatch, dials):
    monkeypatch.setattr(relay, "MAX_SUBSCRIBERS", 1)
    monkeypatch.setattr(relay, "ADMISSION_RETRY_MS", (600, 600))
    async with _Rig(use_quic) as rig:
        first = _Slot(rig)
        second = None
        try:
            assert await _until(lambda: first.state['active'])
            second = _Slot(rig)
            state = second.state
            assert await _until(lambda: state['refused'] == 1, 4)
            refused = time.monotonic()
            assert state['idle'] and state['refusing']
            assert await _until(lambda: workers.readd_ready(state, time.monotonic()), 3)
            assert time.monotonic() - refused >= 0.5
            assert state['readd_at'] - refused >= 0.5
            await first.close()
            assert await _until(lambda: _readd_when_ready(state), 6)
            assert state['readds'] >= 1 and state['reopened'] == 0
            assert len(dials) == 2, "the refused viewer kept its session"
        finally:
            await first.close()
            if second is not None:
                await second.close()


@requires_certs
@_QUIC
@pytest.mark.usefixtures("tables")
async def test_a_lost_session_redials_with_the_back_off(
        use_quic, monkeypatch, dials):
    waits = []

    def wait(step, rng=random):
        waits.append((step, time.monotonic()))
        return 0.6
    monkeypatch.setattr(workers, "rejoin_wait", wait)
    async with _Rig(use_quic) as rig:
        slot = _Slot(rig)
        state = slot.state
        try:
            assert await _until(lambda: state['active']
                                and slot.stats.total_objects > 3)
            (d,) = rig.downstream()
            d.session.close()
            assert await _until(lambda: waits, 4)
            assert await _until(lambda: len(dials) == 2, 4)
            assert dials[1] - waits[0][1] >= 0.55
            assert waits[0][0] == 0 and state['reopened'] == 1
            assert state['ended'] == 0 and not state['idle']
            assert await _until(lambda: state['active'], 4)
        finally:
            await slot.close()


@requires_certs
@_QUIC
@pytest.mark.usefixtures("tables")
async def test_without_cuts_nothing_idles_or_re_adds(use_quic, dials):
    async with _Rig(use_quic) as rig:
        slot = _Slot(rig)
        try:
            assert await _until(lambda: slot.state['active']
                                and slot.stats.total_objects > 20)
            state = slot.state
            assert (state['idle'], state['ended'], state['readds'],
                    state['reopened'], len(dials)) == (False, 0, 0, 0, 1)
        finally:
            await slot.close()
