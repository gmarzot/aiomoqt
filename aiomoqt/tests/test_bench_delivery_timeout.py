"""Load-tool viewers with --delivery-timeout: the parameter in each
SUBSCRIBE, what it drops counted as shed apart from loss; and a viewer's
rejoin once the relay ends or refuses it for load (back-off, --rejoin
never). Through aiomoqt-relay, raw QUIC and WebTransport."""
import asyncio
import contextlib
import queue
import random
import sys
import time

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.context import profile_for
from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._procs import free_udp_port
from aiomoqt.tests.test_stats import Obj, _feed_groups, _now_us
from aiomoqt.tools import adaptive_bench as ab
from aiomoqt.tools import load_sim, sub_bench
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.track import PublishedTrack, TrackEnd, TrackEndKind
from aiomoqt.types import MOQTRequestError, SubscribeDoneCode
from aiomoqt.utils import workers
from aiomoqt.utils.stats import TrackStats, ViewerStats
from aiomoqt.utils.url import parse_relay_url

_NS = "dt/live"
_QUIC = pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
_DRAFTS = pytest.mark.parametrize("draft", [18, 22])


# -- shed accounting -------------------------------------------------

def test_skipped_groups_are_shed_with_the_count_on_lost_without():
    on, off = TrackStats(group_loss=True, shed=True), TrackStats(group_loss=True)
    for s in (on, off):
        _feed_groups(s, [0, 1, 2, 5, 6, 7])
    assert (on.total_shed, on.groups_shed, on.total_lost) == (16, 2, 0)
    assert (off.total_shed, off.groups_shed, off.total_lost) == (0, 0, 16)
    assert off.snapshot()['shed'] == 0 and not off.counts_shed


@pytest.mark.parametrize("reset_first", [True, False],
                         ids=["reset-then-settle", "settle-then-reset"])
def test_a_delivery_timeout_reset_makes_a_groups_tail_shed(reset_first):
    s = TrackStats(group_loss=True, shed=True)
    _feed_groups(s, range(2))
    us = _now_us()
    for o in range(5):
        s.on_object(Obj(2, o), 10, us)
    if reset_first:
        s.note_shed(2)
    _feed_groups(s, range(3, 6))
    if not reset_first:
        assert s.total_lost == 3
        s.note_shed(2)
    assert (s.total_shed, s.total_lost) == (3, 0)
    assert (s.streams_shed, s.groups_shed) == (1, 0)
    snap = s.snapshot()
    assert (snap['shed'], snap['shed_streams'], snap['loss']) == (3, 1, 0)


def test_a_late_arrival_reverses_shed():
    s = TrackStats(group_loss=True, shed=True)
    _feed_groups(s, [0, 1, 3, 4])
    assert (s.total_shed, s.groups_shed) == (8, 1)
    _feed_groups(s, [2])
    assert (s.total_shed, s.groups_shed, s.total_lost) == (0, 0, 0)


def test_groups_skipped_across_a_rejoin_are_lost_not_shed():
    s = TrackStats(group_loss=True, shed=True)
    _feed_groups(s, [0, 1, 2])
    s.mark_rejoin()
    _feed_groups(s, [5, 6, 7, 10, 11])
    assert (s.total_lost, s.total_shed, s.groups_shed) == (16, 16, 2)


def test_shed_shows_in_the_row_and_summary():
    s = TrackStats(group_loss=True, shed=True, windowed=False)
    s.start_time = s._iv_start = time.monotonic() - 1
    _feed_groups(s, [0, 1, 3, 4])
    assert "Shed" in TrackStats.header(True)
    assert "Shed" not in TrackStats.header()
    assert "(8)" in s.interval_row()
    summary = s.summary()
    assert summary['shed'] == 8 and summary['lost'] == 0
    assert summary['shed_pct'] == pytest.approx(8 / 40 * 100)


def test_viewer_stats_sum_shed():
    v = ViewerStats(["video", "audio"], group_loss=True, shed=True)
    v.tracks["audio"].note_shed(3)
    assert v.counts_shed and v.streams_shed == 1
    assert v.snapshot()['shed_streams'] == 1


def test_shed_counts_as_missing_for_the_slot_check():
    state = {'lost': 0, 'lost_at': float('-inf'), 'since': 0.0,
             'hist': [], 'track_hist': {}}
    snap = {'loss': 0, 'shed': 4, 'lat_n': 0, 'lat_p90_ms': 0.0}
    ok, lossy, _, _ = workers.judge_slot(state, snap, 100.0, 3.0, 0.0, 0.0)
    assert lossy and not ok


def test_renewed_stats_carry_shed_only_when_counted():
    state = workers.new_slot_state(workers.new_join_tally())
    state['new_stats'] = lambda: TrackStats(group_loss=True)
    old = TrackStats(group_loss=True)
    workers.renew_stats(state, old)
    assert set(state['carried']) == {'loss', 'total_bytes', 'total_objs'}
    old = TrackStats(group_loss=True, shed=True)
    old.note_shed(1)
    workers.renew_stats(state, old)
    assert state['carried']['shed_streams'] == 1


# -- rejoin back-off -------------------------------------------------

def test_the_rejoin_wait_doubles_with_jitter_to_its_cap():
    first, cap = workers.REJOIN_BACKOFF_S
    rng = random.Random(1)
    for step, base in ((0, first), (1, 2 * first), (2, cap), (9, cap)):
        waits = [workers.rejoin_wait(step, rng) for _ in range(200)]
        assert min(waits) >= 0.5 * base and max(waits) <= 1.5 * base
        assert max(waits) - min(waits) > 0.5 * base


class _Session:
    _profile = profile_for(18)


def test_load_ends_and_refusals():
    assert workers.ended_for_load(TrackEnd(TrackEndKind.DONE,
                                           SubscribeDoneCode.TOO_FAR_BEHIND))
    assert workers.ended_for_load(TrackEnd(TrackEndKind.DONE,
                                           SubscribeDoneCode.EXCESSIVE_LOAD))
    assert not workers.ended_for_load(TrackEnd(TrackEndKind.DONE,
                                               SubscribeDoneCode.TRACK_ENDED))
    assert not workers.ended_for_load(TrackEnd(TrackEndKind.SESSION_CLOSED))
    assert not workers.ended_for_load(None)


def test_refusals_for_load_are_told_apart():
    s = _Session()
    assert workers.refused_for_load(MOQTRequestError(0x09, "relay overloaded"), s)
    assert not workers.refused_for_load(MOQTRequestError(0x10, "no track"), s)
    assert not workers.refused_for_load(TimeoutError(), s)


# -- flags -----------------------------------------------------------

def _ab(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["adaptive_bench", "moqt://h:1", *argv])
    return ab.parse_args()


def test_adaptive_bench_flags(monkeypatch):
    args = _ab(monkeypatch, "--mode", "subs", "--sub-mbps", "1")
    assert (args.delivery_timeout, args.rejoin) == (0, "backoff")
    args = _ab(monkeypatch, "--mode", "subs", "--sub-mbps", "1", "--role", "sub",
               "--delivery-timeout", "500", "--rejoin", "never")
    assert (args.delivery_timeout, args.rejoin) == (500, "never")


@pytest.mark.parametrize("argv,expected", [
    (["--mode", "bw", "--delivery-timeout", "500"], "subs-mode viewers"),
    (["--mode", "subs", "--sub-mbps", "1", "--role", "pub", "--rejoin", "never"],
     "subs-mode viewers"),
    (["--mode", "subs", "--sub-mbps", "1", "--delivery-timeout", "-1"],
     "milliseconds"),
])
def test_adaptive_bench_refuses(argv, expected, monkeypatch, capsys):
    with pytest.raises(SystemExit):
        _ab(monkeypatch, *argv)
    assert expected in capsys.readouterr().err


def test_sub_bench_needs_a_track_name(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["sub_bench", "moqt://h:1",
                                      "--delivery-timeout", "500"])
    with pytest.raises(SystemExit):
        sub_bench.parse_args()
    assert "--delivery-timeout needs -T" in capsys.readouterr().err


def test_load_sim_takes_the_flag():
    assert load_sim.parse_args(["--delivery-timeout", "300"])[1].delivery_timeout == 300
    assert load_sim.parse_args([])[1].delivery_timeout == 0


# -- through aiomoqt-relay -------------------------------------------

def _clear_relay():
    for table in (relay._announced, relay._announce_requests, relay._tracks,
                  relay._sessions, relay._catalogs, relay._subscribing):
        table.clear()
    relay._ns_subs.clear()
    relay._track_subs.clear()


@pytest.fixture
def tables(monkeypatch):
    monkeypatch.setattr(relay, "_admission_refused", 0)
    monkeypatch.setattr(relay, "MAX_SUBSCRIBERS", 0)
    _clear_relay()
    yield
    _clear_relay()


class _Rig:
    """aiomoqt-relay with its lane timer and a publisher of `video`."""

    def __init__(self, use_quic, draft=22, object_size=2000, rate=30):
        self.use_quic, self.draft = use_quic, draft
        self.port = free_udp_port()
        self.object_size, self.rate = object_size, rate

    @property
    def url(self):
        return (f"moqt://localhost:{self.port}" if self.use_quic
                else f"https://localhost:{self.port}/")

    async def __aenter__(self):
        self.server = relay._build_server(
            "localhost", self.port, CERT, KEY, use_quic=self.use_quic,
            draft=self.draft)
        self.handle = await self.server.serve()
        self.watch = asyncio.ensure_future(relay._watch_lanes())
        self.stack = contextlib.AsyncExitStack()
        pub = await self.connect()
        PublishedTrack(pub, namespace=_NS, trackname="video",
                       object_size=self.object_size, group_size=10,
                       rate=self.rate).attach()
        await pub.publish_namespace(namespace=_NS, wait_response=True)
        return self

    async def connect(self):
        client = MOQTClient("localhost", self.port, path="/",
                            use_quic=self.use_quic, verify_tls=False,
                            supported_drafts=self.draft)
        s = await self.stack.enter_async_context(client.connect())
        await s.client_session_init()
        return s

    def track(self):
        return relay._tracks.get((relay._ns_tuple(_NS), b"video"))

    def downstream(self):
        track = self.track()
        return list(track.downstream) if track else []

    async def __aexit__(self, *exc):
        self.watch.cancel()
        with contextlib.suppress(Exception):
            await self.stack.aclose()
        self.handle.close()


class _Slot:
    """One adaptive_bench viewer slot (_slot_supervisor) on the rig."""

    def __init__(self, rig, **config):
        self.config = dict(namespace=_NS, trackname="video", insecure=True,
                           draft=rig.draft, **config)
        self.state = workers.new_slot_state(workers.new_join_tally())
        self.stats = workers.new_viewer_stats(self.config)
        self.state['new_stats'] = lambda: workers.new_viewer_stats(self.config)
        self.stop = asyncio.Event()
        self.task = asyncio.create_task(workers._slot_supervisor(
            self.config, parse_relay_url(rig.url), self.stop, self.stats,
            self.state, 0))

    async def close(self):
        self.stop.set()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await asyncio.wait_for(self.task, 5)


async def _until(pred, timeout=8.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        await asyncio.sleep(0.02)
    return pred()


def _stall(session):
    """Every object write the relay makes to `session` (control messages
    are smaller) waits for the returned event."""
    gate = asyncio.Event()
    drain = session.stream_write_drain

    async def held(stream_id, data, end_stream=False, **kw):
        if len(data) > 1000:
            await gate.wait()
        await drain(stream_id, data, end_stream, **kw)
    session.stream_write_drain = held
    session.stream_write_nowait = lambda *_a, **_kw: False
    return gate


def _timeouts(rig):
    return {(d.timeout, d.subgroup_timeout) for d in rig.downstream()}


@requires_certs
@_DRAFTS
@_QUIC
async def test_each_tool_sends_the_delivery_timeout(use_quic, draft, tables,
                                                    monkeypatch, capsys):
    async with _Rig(use_quic, draft) as rig:
        slot = _Slot(rig, delivery_timeout=300)
        try:
            assert await _until(lambda: _timeouts(rig) == {(300, 300)})
        finally:
            await slot.close()
        await _until(lambda: not rig.downstream())

        load = dict(stop=asyncio.Event(), live=False, done=False,
                    stats={"video": TrackStats(group_loss=True, shed=True)})
        task = asyncio.create_task(load_sim._slot_task(
            dict(namespace=_NS, tracknames=["video"], insecure=True,
                 draft=draft, delivery_timeout=250),
            parse_relay_url(rig.url), load, queue.Queue(), 0, 0, 0))
        try:
            assert await _until(lambda: _timeouts(rig) == {(250, 250)})
        finally:
            load["stop"].set()
            await asyncio.wait_for(task, 5)
        await _until(lambda: not rig.downstream())

        monkeypatch.setattr(sys, "argv", [
            "sub_bench", rig.url, "-k", "-N", _NS, "-T", "video", "-t", "2",
            "-i", "1", "--draft", str(draft), "--delivery-timeout", "400"])
        run = asyncio.create_task(sub_bench.run(sub_bench.parse_args()))
        try:
            assert await _until(lambda: _timeouts(rig) == {(400, 400)})
        finally:
            assert await asyncio.wait_for(run, 10) == 0
    out = capsys.readouterr().out
    assert "delivery timeout: 400 ms" in out and "Shed:" in out


@requires_certs
@_QUIC
async def test_without_the_flag_no_delivery_timeout_goes_out(use_quic, tables):
    async with _Rig(use_quic) as rig:
        slot = _Slot(rig)
        try:
            assert await _until(lambda: slot.state['active']
                                and slot.stats.total_objects > 3)
            assert _timeouts(rig) == {(0, 0)}
            assert not slot.stats.counts_shed
        finally:
            await slot.close()


@requires_certs
@_QUIC
async def test_a_viewer_held_behind_counts_shed_not_lost(use_quic, tables):
    async with _Rig(use_quic, object_size=2000, rate=30) as rig:
        slot = _Slot(rig, delivery_timeout=300)
        try:
            assert await _until(lambda: slot.state['active']
                                and slot.stats.total_objects > 10)
            (d,) = rig.downstream()
            gate = _stall(d.session)
            await asyncio.sleep(1.5)
            gate.set()
            got = slot.stats.total_objects
            assert await _until(lambda: slot.stats.total_objects > got + 30)
            stats = slot.stats
            assert stats.total_shed > 0, vars(stats)
            assert stats.groups_shed + stats.streams_shed > 0
            assert stats.total_lost == 0
            assert slot.state['cut'] == slot.state['reopened'] == 0
        finally:
            await slot.close()


@requires_certs
@_QUIC
async def test_a_viewer_ended_too_far_behind_waits_before_its_redial(
        use_quic, tables, monkeypatch):
    monkeypatch.setattr(relay, "_lag_limit", 0.5)
    waits = []

    def wait(step, rng=random):
        waits.append((step, time.monotonic()))
        return 0.6
    monkeypatch.setattr(workers, "rejoin_wait", wait)
    async with _Rig(use_quic, object_size=20_000, rate=30) as rig:
        slot = _Slot(rig)
        try:
            state = slot.state
            assert await _until(lambda: state['active']
                                and slot.stats.total_objects > 3)
            (d,) = rig.downstream()
            _stall(d.session)
            assert await _until(lambda: state['cut'] == 1, 6)
            assert await _until(lambda: waits, 3)
            await asyncio.sleep(0.4)
            assert not state['active']
            assert await _until(lambda: state['active'], 4)
            redialled = time.monotonic()
            assert redialled - waits[0][1] >= 0.55
            assert waits[0][0] == 0 and state['reopened'] == 1
            got = slot.stats.total_objects
            assert await _until(lambda: slot.stats.total_objects > got + 3)
        finally:
            await slot.close()


@requires_certs
@_QUIC
async def test_rejoin_never_counts_a_cut_viewer_gone(use_quic, tables,
                                                     monkeypatch):
    monkeypatch.setattr(relay, "_lag_limit", 0.5)
    async with _Rig(use_quic, object_size=20_000, rate=30) as rig:
        slot = _Slot(rig, rejoin="never")
        try:
            assert await _until(lambda: slot.state['active']
                                and slot.stats.total_objects > 3)
            (d,) = rig.downstream()
            _stall(d.session)
            await asyncio.wait_for(slot.task, 8)
            assert slot.state['gone'] and slot.state['cut'] == 1
            assert slot.state['reopened'] == 0 and not slot.state['active']
        finally:
            await slot.close()


@requires_certs
@_QUIC
async def test_a_refused_viewer_waits_out_the_retry_interval(use_quic, tables,
                                                             monkeypatch):
    monkeypatch.setattr(relay, "MAX_SUBSCRIBERS", 1)
    monkeypatch.setattr(relay, "ADMISSION_RETRY_MS", (500, 500))
    async with _Rig(use_quic) as rig:
        first = _Slot(rig)
        second = None
        try:
            assert await _until(lambda: first.state['active'])
            second = _Slot(rig)
            seen = []

            def refused():
                n = second.state['refused']
                if n and (not seen or seen[-1][0] != n):
                    seen.append((n, time.monotonic()))
                return n >= 2
            assert await _until(refused, 4)
            assert seen[1][1] - seen[0][1] >= 0.45
            assert second.state['refusing'] and not second.state['active']
            assert second.state['reopened'] == 0
            await first.close()
            assert await _until(lambda: second.state['active'], 4)
        finally:
            await first.close()
            if second is not None:
                await second.close()


@requires_certs
@_QUIC
async def test_rejoin_never_counts_a_refused_viewer_gone(use_quic, tables,
                                                         monkeypatch):
    monkeypatch.setattr(relay, "MAX_SUBSCRIBERS", 1)
    async with _Rig(use_quic) as rig:
        first = _Slot(rig)
        try:
            assert await _until(lambda: first.state['active'])
            second = _Slot(rig, rejoin="never")
            await asyncio.wait_for(second.task, 5)
            assert second.state['gone'] and second.state['refused'] == 1
            assert second.state['cut'] == 0 and second.state['reopened'] == 0
        finally:
            await first.close()
