"""The receiver deadline (MediaOrder with a budget): consecutive holes
cost one deadline, a fresh join counts no earlier object late, deadlines
follow media time under arrival jitter, the repair gate counts to them,
and the LOC --ha repair hold ends at them; without a budget the hold
runs from the last progress as before. Fakes first, then sessions over
raw QUIC and WebTransport at d18 and d22."""
import asyncio
import random
import time

import pytest

from aiomoqt.media.broadcast import _LocRepair
from aiomoqt.media.loc import LOC_PROP_TIMESTAMP, LocTrackSubscriber
from aiomoqt.media.msfts import MsftsTrackSubscriber, TS_PACKET, first_pcr
from aiomoqt.media.order import HOLD_S, MediaClock, MediaOrder
from aiomoqt.media.tsplayout import TsPlayout
from aiomoqt.track import PublishedTrack, SubscribedTrack
from aiomoqt.types import StreamResetCode
from aiomoqt.tests._certs import requires_certs
from aiomoqt.tests.test_msfts import ts
from aiomoqt.tests.test_repair_correctness import (
    _NS, _Session, _loopback, _pace_fetches, _until,
)


def _ts_object(pcr):
    """Seven TS packets, the first carrying `pcr` (27 MHz)."""
    return b''.join(ts(0x100, b'\x11' * (176 if j == 0 else 184), cc=j,
                       pcr=pcr if j == 0 else None) for j in range(7))


def _obj(g, o, payload, exts=None):
    class Obj:
        status = None
    m = Obj()
    m.group_id, m.object_id, m.subgroup_id = g, o, 0
    m.payload, m.extensions = payload, exts
    return m


# -- the order, no I/O -----------------------------------------------------------

def test_consecutive_holes_cost_one_deadline():
    o = MediaOrder(budget_s=0.5)
    assert o.push(0, 0, 'a', 0.0, media_at=0.0) == [(0, 0, 'a')]
    for k in (2, 4, 6):                     # 1, 3 and 5 lost
        assert o.push(0, k, k, 0.01 * k, media_at=0.01 * k) == []
    assert o.deadline == pytest.approx(0.52)
    assert o.timeout(0.55) == [(0, 2, 2), (0, 4, 4)] and o.skipped == 2
    assert o.timeout(0.56) == [(0, 6, 6)]
    # Without a budget each hole waits a hold from the last progress.
    h = MediaOrder(hold_s=0.5)
    h.push(0, 0, 'a', 0.0)
    for k in (2, 4, 6):
        h.push(0, k, k, 0.01 * k)
    assert h.timeout(0.55) == [(0, 2, 2)]
    assert h.deadline == pytest.approx(1.05)


def test_a_fresh_join_counts_no_earlier_object_late():
    o = MediaOrder(budget_s=0.5)
    assert o.push(5, 3, 'x', 0.0) == [(5, 3, 'x')]
    assert o.push(5, 1, 'y', 0.1) == [] and o.push(4, 9, 'z', 0.1) == []
    assert o.push(5, 2, 'r', 0.2, fetched=True) == []
    assert (o.early, o.late, o.late_fetched) == (3, 0, 0)
    o.start_at(8, 0)                        # joined again
    assert o.push(8, 0, 'a', 1.0) == [(8, 0, 'a')]
    assert o.push(7, 5, 'b', 1.1) == [] and o.early == 4
    o.push(8, 2, 'c', 1.2)
    o.timeout(1.8)
    assert o.push(8, 1, 'd', 1.9) == [] and o.late == 1


def test_deadlines_follow_media_time_under_arrival_jitter():
    rnd = random.Random(7)
    clock, order = MediaClock(), MediaOrder(budget_s=0.3)
    base = 0.08
    arrivals = []
    for k in range(200):
        media = 0.02 * k
        arrivals.append((media + base + rnd.uniform(0, 0.15), k, media))
    released, low_at = {}, {}
    low = None
    t = 0.0
    pending = sorted(arrivals)
    while pending or order.held:
        while pending and pending[0][0] <= t:
            at, k, media = pending.pop(0)
            if k % 10 == 5:                 # lost
                continue
            low = at - media if low is None else min(low, at - media)
            low_at[k] = low
            for _g, obj, _ in order.push(0, k, k, at,
                                         media_at=clock.at(media, at)):
                released[obj] = t
        for _g, obj, _ in order.timeout(t):
            released[obj] = t
        t += 0.001
    # An object held behind a hole goes out at its media time plus the
    # least delay seen plus the budget, whatever its own arrival.
    for k in range(6, 200, 10):
        assert released[k] == pytest.approx(0.02 * k + low_at[k] + 0.3,
                                            abs=0.002), k
    assert order.skipped == 20 and order.late == 0


def test_without_a_budget_the_hold_is_as_before():
    o = MediaOrder()
    assert o.budget_s is None and o.span == HOLD_S
    o.push(0, 0, 'a', 0.0, media_at=9.0)    # media time is ignored
    o.push(0, 2, 'c', 0.1, media_at=9.1)
    assert o.deadline == pytest.approx(0.1 + HOLD_S)
    assert o.left(0, 1, 0.2) == pytest.approx(HOLD_S - 0.1)
    assert o.timeout(0.1 + HOLD_S) == [(0, 2, 'c')]
    o.push(0, 1, 'late', 1.0)
    o2 = MediaOrder()
    o2.push(5, 3, 'x', 0.0)
    o2.push(5, 1, 'y', 0.1)                 # before the start: late
    assert (o2.late, o2.early) == (1, 0) and o.late == 1


# -- subscribers, no I/O -------------------------------------------------------------

async def test_repair_gate_counts_to_the_object_deadline():
    loop = asyncio.get_running_loop()
    for deadline_s, rtt_s, sent in ((0.3, 0.2, True), (0.3, 0.35, False),
                                    (0.0, 0.35, True)):
        s = _Session(rtt_us=int(rtt_s * 1e6))
        sub = MsftsTrackSubscriber(s, 'ns', 't', repair_s=5.0,
                                   deadline_s=deadline_s,
                                   on_frame=lambda *a: None)
        t0 = loop.time()
        for k in range(3):
            sub._on_object(_obj(0, k, _ts_object(int(k * 270_000))),
                           TS_PACKET, 0, 0, 0)
        sub._stream_ended(0, 0, clean=False, reset_code=0)
        assert bool(s.fetches) is sent, (deadline_s, rtt_s)
        if deadline_s:
            # The gap's deadline: the latest object's, its media time on
            # the clock plus the budget.
            left = sub.order.left(0, 3, loop.time())
            assert left == pytest.approx(
                deadline_s - (loop.time() - t0) + 0.02, abs=0.02)
        for t in asyncio.all_tasks() - {asyncio.current_task()}:
            t.cancel()


async def test_playout_clock_sets_msfts_deadlines():
    p = TsPlayout(None)
    sub = MsftsTrackSubscriber(_Session(), 'ns', 't', deadline_s=0.4,
                               on_frame=lambda *a: None)
    sub.playout_clock = p.pcr_wall_ns
    loop = asyncio.get_running_loop()
    now_ns = int(loop.time() * 1e9)
    first = _ts_object(27_000_000)
    p.push(first, now_ns, 0, 0)
    assert p.pcr_wall_ns(27_000_000) == now_ns
    later = _ts_object(27_000_000 + 27_000_000 // 10)   # 100 ms on
    assert first_pcr(later) == 27_000_000 + 2_700_000
    at = sub._media_time(later, loop.time())
    assert at == pytest.approx(now_ns / 1e9 + 0.1, abs=1e-6)


async def test_loc_hold_ends_at_the_deadline():
    loop = asyncio.get_running_loop()
    for deadline_s in (0.15, 0.0):
        s = _Session()
        got = []
        track = LocTrackSubscriber(s, 'ns', 't',
                                   on_frame=lambda f, g, o: got.append(
                                       (g, o, loop.time())))
        rep = _LocRepair(track, 0.6, deadline_s)
        t0 = loop.time()

        def live(g, o):
            us = int((t0 + 0.01 * (10 * g + o)) * 1e6)
            rep._on_object(_obj(g, o, b'x', {LOC_PROP_TIMESTAMP: us}),
                           1, 0, g, 0)
        for o in range(3):
            live(0, o)
        rep._stream_ended(0, 0, clean=False, reset_code=0)   # FETCH hangs
        assert len(s.fetches) == 1
        live(1, 0)
        live(1, 1)
        held_at = loop.time()
        await asyncio.sleep(0.3)
        out = [x for x in got if x[0] == 1]
        if deadline_s:
            # Out at their own deadlines, the repair still pending.
            assert [x[:2] for x in out] == [(1, 0), (1, 1)]
            assert all(x[2] - held_at < deadline_s + 0.05 for x in out)
            assert rep._pending
        else:
            assert out == []                # behind repair_s, as before
            await asyncio.sleep(0.4)
            assert [x[:2] for x in got if x[0] == 1] == [(1, 0), (1, 1)]
        for t in asyncio.all_tasks() - {asyncio.current_task()}:
            t.cancel()


# -- sessions ----------------------------------------------------------------------------

_DRAFTS = [18, 22]
_TRANSPORTS = pytest.mark.parametrize("use_quic", [True, False],
                                      ids=["quic", "wt"])
_PER_GROUP = 20
_GROUPS = 6


def _port(base, case, draft, use_quic):
    return base + 4 * case + 2 * _DRAFTS.index(draft) + (not use_quic)


class _LiveTs(PublishedTrack):
    """Groups of _PER_GROUP mpeg2ts objects 10 ms apart, each with a PCR
    on the production clock."""

    async def produce(self, out):
        t0 = time.monotonic()
        for g in range(_GROUPS):
            for o in range(_PER_GROUP):
                pcr = int((time.monotonic() - t0) * 27_000_000)
                await out.write(g, o, _ts_object(pcr), group_start=o == 0,
                                end_of_group=o == _PER_GROUP - 1)
                await asyncio.sleep(0.01)


class _LiveLoc(PublishedTrack):
    """The same shape as LOC objects with a wall-clock TIMESTAMP."""

    async def produce(self, out):
        for g in range(_GROUPS):
            for o in range(_PER_GROUP):
                await out.write(g, o, b'x' * 100, group_start=o == 0,
                                end_of_group=o == _PER_GROUP - 1,
                                extensions={LOC_PROP_TIMESTAMP:
                                            int(time.time() * 1e6)})
                await asyncio.sleep(0.01)


def _timed(sub, arrived, released, drop=()):
    """Note each live object's arrival, dropping the Locations in
    `drop`, and each release."""
    deliver = sub.on_object

    def on_object(msg, size, recv_us, group_id, subgroup_id):
        at = (group_id, msg.object_id)
        if at in drop:
            return
        arrived.setdefault(at, time.monotonic())
        deliver(msg, size, recv_us, group_id, subgroup_id)
    sub.on_object = on_object
    sub.on_frame = lambda f, g, o: released.setdefault(
        (g, o), (time.monotonic(), f.src))


_D = 0.25


async def _loop_pauses(longest):
    """Keep longest[0] at the event loop's longest pause, in seconds."""
    while True:
        t = time.monotonic()
        await asyncio.sleep(0.005)
        longest[0] = max(longest[0], time.monotonic() - t - 0.005)


@requires_certs
@_TRANSPORTS
@pytest.mark.parametrize("draft", _DRAFTS)
async def test_holes_in_a_row_cost_one_deadline(draft, use_quic):
    holes = {(2, k) for k in (2, 4, 6, 8)}
    arrived, released = {}, {}
    pause = [0.0]
    async with _loopback(_port(41600, 0, draft, use_quic), draft, use_quic,
                         _LiveTs) as (_pub, rx, _t):
        sub = MsftsTrackSubscriber(rx, _NS, "a", deadline_s=_D)
        _timed(sub, arrived, released, holes)
        await sub.subscribe()
        watch = asyncio.create_task(_loop_pauses(pause))
        try:
            await _until(lambda: (3, _PER_GROUP - 1) in released, 10,
                         lambda: sorted(released)[-3:])
        finally:
            watch.cancel()
        skipped, late = sub.order.skipped, sub.order.late
    held = {k: released[k][0] - arrived[k] for k in released
            if k in arrived and k[0] == 2}
    assert skipped == len(holes) and late == 0, (skipped, late)
    assert all(k not in released for k in holes)
    # Each object behind a hole waits about the budget, never stacked; a
    # pause of the event loop delays the release as long.
    behind = [held[(2, k + 1)] for _g, k in holes]
    assert max(behind) < _D + 0.12 + pause[0], (behind, pause)
    assert min(behind) > _D / 2, behind


@requires_certs
@_TRANSPORTS
@pytest.mark.parametrize("draft", _DRAFTS)
async def test_a_fresh_join_counts_earlier_objects_early(draft, use_quic):
    arrived, released = {}, {}
    async with _loopback(_port(41600, 1, draft, use_quic), draft, use_quic,
                         _LiveTs) as (_pub, rx, _t):
        sub = MsftsTrackSubscriber(rx, _NS, "a", deadline_s=_D,
                                   repair_s=2.0)
        # Joined partway into group 0.
        _timed(sub, arrived, released, {(0, k) for k in range(5)})
        await sub.subscribe()
        await _until(lambda: len(released) >= 5, 10, lambda: released)
        first = min(released)
        assert first == (0, 5)
        loop = asyncio.get_running_loop()
        # The objects before the join, as a repair brings them.
        sub._send_repair((0, 0, first[0], first[1]), range(0, 0),
                         loop.time() + 2.0, rx, [])
        await _until(lambda: sub.order.early >= first[1], 5,
                     lambda: (sub.order.early, first))
        counts = (sub.order.early, sub.order.late, sub.order.late_fetched,
                  sub.repaired)
    assert counts == (first[1], 0, 0, 0), counts
    assert min(released) == first


@requires_certs
@_TRANSPORTS
@pytest.mark.parametrize("draft", _DRAFTS)
@pytest.mark.parametrize("rtt_s, sent", [(0.05, True), (0.4, False)])
async def test_the_repair_gate_counts_to_the_deadline(rtt_s, sent, draft,
                                                      use_quic):
    """A hold of HOLD_S would let a 0.4 s RTT repair through; the 0.25 s
    deadline does not."""
    lost = {(2, k) for k in range(10, _PER_GROUP)}
    arrived, released = {}, {}
    case = 2 + [(0.05, True), (0.4, False)].index((rtt_s, sent))
    async with _loopback(_port(41600, case, draft, use_quic), draft,
                         use_quic, _LiveTs) as (_pub, rx, _t):
        rx._path_stats = lambda: {'rtt': int(rtt_s * 1e6)}
        sub = MsftsTrackSubscriber(rx, _NS, "a", deadline_s=_D,
                                   repair_s=1.0)
        _timed(sub, arrived, released, lost)
        ended = sub._stream_ended

        def stream_ended(g, sg, clean=True, reset_code=0):
            if g == 2 and clean:
                clean, reset_code = False, StreamResetCode.INTERNAL_ERROR
            ended(g, sg, clean, reset_code)
        sub._stream_ended = stream_ended
        await sub.subscribe()
        await _until(lambda: (3, _PER_GROUP - 1) in released, 10,
                     lambda: sorted(released)[-3:])
        await asyncio.sleep(0.2)
        counts = (sub.repairs, sub.repaired, sub.repairs_skipped,
                  sub.order.late_fetched)
    if sent:
        # The gate sends it; whether its objects beat the deadline is the
        # host's round trip.
        assert counts[0] == 1 and counts[2] == 0, counts
        assert counts[1] + counts[3] >= 1, counts
    else:
        assert counts[:3] == (0, 0, 1), counts
    assert HOLD_S > 0.4 > _D


@requires_certs
@_TRANSPORTS
@pytest.mark.parametrize("draft", _DRAFTS)
@pytest.mark.parametrize("deadline_s", [_D, 0.0], ids=["deadline", "none"])
async def test_the_loc_ha_hold_ends_at_the_deadline(deadline_s, draft,
                                                    use_quic):
    """A repair that cannot finish: with the budget, objects behind it
    go out at their own deadlines; without, behind repair_s as before."""
    repair_s = 0.6
    arrived, released = {}, {}
    case = 4 + [_D, 0.0].index(deadline_s)
    async with _loopback(_port(41600, case, draft, use_quic), draft,
                         use_quic, _LiveLoc) as (pub, rx, _t):
        _pace_fetches(pub, 0.5)
        track = LocTrackSubscriber(rx, _NS, "a")
        rep = _LocRepair(track, repair_s, deadline_s)
        track.on_frame = lambda f, g, o: released.setdefault(
            (g, o), time.monotonic())

        def on_object(msg, size, recv_us, g, sg):
            at = (g, msg.object_id)
            if g == 2 and msg.object_id >= 10:
                return
            arrived.setdefault(at, time.monotonic())
            rep._on_object(msg, size, recv_us, g, sg)
        feed = SubscribedTrack(rx, _NS, "a", on_object=on_object)
        await feed.subscribe()

        def stream_ended(g, sg, clean=True, reset_code=0):
            if g == 2 and clean:
                clean, reset_code = False, StreamResetCode.INTERNAL_ERROR
            rep._stream_ended(g, sg, clean, reset_code)
        rx.register_stream_end_handler(feed.track_alias, stream_ended)
        await _until(lambda: (4, _PER_GROUP - 1) in released, 10,
                     lambda: sorted(released)[-3:])
        counts = (rep.repairs, rep.repaired, rep.repairs_skipped)
    held = [released[k] - arrived[k] for k in released
            if k in arrived and k[0] == 3]
    assert counts[0] == 1, counts
    assert held and min(held) >= 0, held
    if deadline_s:
        assert max(held) < deadline_s + 0.12, max(held)
    else:
        assert max(held) > repair_s / 2, max(held)
