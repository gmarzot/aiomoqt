"""aiomoqt-relay --fanout: when a viewer joins and leaves. It joins only
where it takes every object from there on in the same bytes as the others,
with its lane in step; a viewer whose own ring is full keeps to its lane
for a deadline. Each case compares what the viewers get with fanout off."""
import asyncio
import logging
import time
from types import SimpleNamespace

import pytest

from aiomoqt.messages.params import D20ParamType, RangeFilter
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.types import ParamType, StreamResetCode

from aiomoqt.tests._certs import requires_certs
from aiomoqt.tests.test_relay_fanout import (
    _check_on_off, _counter, _dgram, _DgramViewer,
    _FakeTransport, _FakeViewer, _msg, _NoDestSet, _payload, _relay_run,
    _settle, _shape, _TRANSPORTS, fake_relay, needs_fanout)

try:
    from aiopquic.fanout import (
        FANOUT_EVENT_RING_FULL, FANOUT_GONE, FANOUT_NO_MEMORY,
        FANOUT_RING_FULL, FANOUT_TOO_LARGE)
except ImportError:
    (FANOUT_EVENT_RING_FULL, FANOUT_RING_FULL, FANOUT_TOO_LARGE, FANOUT_GONE,
     FANOUT_NO_MEMORY) = range(1, 6)

pytestmark = [requires_certs, needs_fanout]

_ = fake_relay
_BASE_PORT = 28700
_OBJECTS = 5
_LAG = 60.0


@pytest.fixture(autouse=True)
def fanout_running(monkeypatch):
    monkeypatch.setattr(relay, "_fanout_paused", False)


async def _groups(track, viewers, gids, first=0, end=True):
    """Groups `gids` of _OBJECTS objects from Object `first`, each ended by
    a bare FIN unless `end` is False."""
    for gid in gids:
        for oid in range(first, _OBJECTS):
            p = _payload("v", gid, oid, 300)
            track.on_object(_msg(gid, oid, p, first=oid == 0), len(p), 0,
                            gid, 0)
            await _settle()
            for v in viewers:
                v.tick()
        if end:
            track.on_stream_end(gid, 0)
            await _settle()


async def _dgrams(track, gids):
    for gid in gids:
        for oid in range(2):
            track.on_object(_dgram(gid, oid), 300, 0, gid, None)
            await _settle()


def _of(track, viewer):
    return next(d for d in track.downstream if d.session is viewer)


def _watch_joins(monkeypatch):
    """(id(track), viewer, group) of each stream join, in order."""
    joins = []
    real = relay._RelayedTrack._fanout_add

    def add(self, fo, d, lane, skey, entry):
        ok = real(self, fo, d, lane, skey, entry)
        if ok:
            joins.append((id(self), d.session, skey[1]))
        return ok
    monkeypatch.setattr(relay._RelayedTrack, "_fanout_add", add)
    return joins


def _joined(joins, track, viewer):
    return [g for t, v, g in joins if t == id(track) and v is viewer]


def _cooling(lane) -> bool:
    return lane._cold_until > time.monotonic()


def _ids(viewer):
    """Per stream in opening order, how it ended; none may be empty."""
    streams = viewer.streams()
    assert streams and all(data for data, _end in streams)
    return [end for _data, end in streams]


async def test_a_stream_member_with_a_full_ring_waits_to_rejoin(
        fake_relay, monkeypatch):
    """It finishes the subgroup and takes the next ones on its lane until a
    deadline has passed, then rejoins at a subgroup's start. Its other track
    on the same session keeps its fanout."""
    joins = _watch_joins(monkeypatch)
    runs = {}
    for fanout in (True, False):
        t = _FakeTransport()
        slow = _FakeViewer(t)
        viewers = [_FakeViewer(t), _FakeViewer(t), slow]
        track = fake_relay(viewers, fanout=fanout, lag=_LAG)
        other = fake_relay(viewers, fanout=fanout, lag=_LAG)
        await _groups(track, viewers, [0])
        await _groups(other, viewers, [0])
        slow.refuse = {slow.fanned + 2: FANOUT_RING_FULL}
        await _groups(track, viewers, [1, 2, 3])
        await _groups(other, viewers, [1, 2])
        if fanout:
            lane = _of(track, slow).lane
            assert _joined(joins, track, slow) == [0, 1]
            assert _joined(joins, other, slow) == [0, 1, 2]
            left = lane._cold_until - time.monotonic()
            assert 0 < left <= _LAG
            assert not _cooling(_of(other, slow).lane)
            lane._cold_until -= left
        await _groups(track, viewers, [4, 5])
        if fanout:
            assert _joined(joins, track, slow) == [0, 1, 4, 5]
            assert _joined(joins, track, viewers[0]) == list(range(6))
            assert sum(len(r) for _w, r in t.calls) == 1
        runs[fanout] = ([v.streams() for v in viewers], track._objects_out,
                        other._objects_out)
        assert _ids(slow) == ["fin"] * 9
        assert slow.streams() == viewers[0].streams()
    assert runs[True] == runs[False]
    assert runs[True][1:] == (3 * 6 * _OBJECTS, 3 * 3 * _OBJECTS)


async def test_a_datagram_member_with_a_full_ring_waits_to_rejoin(
        fake_relay):
    """Its lane takes the refused datagram and the next ones until a
    deadline has passed, then it rejoins at the next datagram. Its other
    track on the same session keeps its fanout."""
    runs = {}
    for fanout in (True, False):
        t = _FakeTransport()
        slow = _DgramViewer(t)
        viewers = [_DgramViewer(t), _DgramViewer(t), slow]
        track = fake_relay(viewers, fanout=fanout, lag=_LAG)
        other = fake_relay(viewers, fanout=fanout, lag=_LAG)
        await _dgrams(track, [0])
        await _dgrams(other, [0])
        slow.drefuse = {slow.dfanned + 1: FANOUT_RING_FULL}
        key = (id(slow), *relay._DGRAM_FO)
        await _dgrams(track, range(1, 4))
        if fanout:
            lane = _of(track, slow).lane
            assert key not in track._fanout_members
            assert slow.dfanned == max(slow.drefuse)
            left = lane._cold_until - time.monotonic()
            assert 0 < left <= _LAG
            lane._cold_until -= left
            assert key in other._fanout_members
        await _dgrams(track, range(4, 6))
        if fanout:
            assert key in track._fanout_members
            assert slow.dfanned == max(slow.drefuse) + 4
        runs[fanout] = ([v.dgrams for v in viewers], track._objects_out)
        assert slow.dgrams == viewers[0].dgrams
        assert len(slow.dgrams) == 14
    assert runs[True] == runs[False]


@pytest.mark.parametrize("code", [FANOUT_EVENT_RING_FULL, FANOUT_TOO_LARGE,
                                  FANOUT_GONE, FANOUT_NO_MEMORY],
                         ids=["event ring", "too large", "gone",
                              "no memory"])
async def test_other_refusals_start_no_wait(code, fake_relay, monkeypatch):
    """The worker's event ring full, an object too large for the ring, a
    stream that is gone or a failed allocation says nothing of the viewer's
    pace: its lane takes the object and it rejoins at the next boundary."""
    joins = _watch_joins(monkeypatch)
    runs = {}
    for fanout in (True, False):
        t = _FakeTransport()
        hit = _DgramViewer(t, refuse={2: code}, drefuse={2: code})
        viewers = [_DgramViewer(t), _DgramViewer(t), hit]
        video = fake_relay(viewers, fanout=fanout, lag=_LAG)
        audio = fake_relay(viewers, fanout=fanout, lag=_LAG)
        await _groups(video, viewers, range(3))
        await _dgrams(audio, range(3))
        if fanout:
            assert sum(len(r) for _w, r in t.calls) == 1
            assert sum(len(r) for _w, r in t.dcalls) == 1
            assert _joined(joins, video, hit) == [0, 1, 2]
            # All but the first datagram, before its lane exists.
            assert hit.dfanned == 5
            assert not any(_cooling(_of(x, hit).lane) for x in (video, audio))
        runs[fanout] = [(v.streams(), v.dgrams) for v in viewers]
        assert _ids(hit) == ["fin"] * 3 and len(hit.dgrams) == 6
    assert runs[True] == runs[False]


@pytest.mark.asyncio
@_TRANSPORTS
async def test_refused_sessions_keep_to_their_lanes_on_that_track_only(
        use_quic, monkeypatch):
    """Over real sessions, with the refusal of an object too large for the
    stream ring counted as a full ring: no viewer rejoins video until its
    wait ends, audio datagrams on the same sessions stay in their fanout,
    and every viewer gets the bytes it gets with fanout off."""
    monkeypatch.setattr(relay, "_fanout", True)
    monkeypatch.setattr(relay, "_RING_FULL", FANOUT_TOO_LARGE)
    monkeypatch.setattr(relay, "_lag_limit", _LAG)
    joins = _watch_joins(monkeypatch)
    shape = _shape(groups=16, gap=0.01, reset=None, dgram_audio=True,
                   sizes={(2, 3): 100_000})
    ring = {"stream_ring_cap": 64 << 10, "tx_max_inflight_bytes": 32 << 10}
    st = SimpleNamespace()

    async def during(run):
        video = run.tracks["video"]

        async def past(gid):
            for _ in range(1000):
                if video.largest is not None and video.largest[0] > gid:
                    return
                await asyncio.sleep(0.005)
            raise AssertionError(f"video stuck at {video.largest}")
        await past(6)
        st.cold = [_cooling(d.lane) for d in video.downstream]
        st.audio = [_cooling(d.lane)
                    for d in run.tracks["audio"].downstream]
        st.before = {g for _t, _v, g in joins}
        st.refused = _counter(run.handle, "fanout_refusals")
        for d in video.downstream:
            d.lane._cold_until = 0.0
        st.rewound = video.largest[0]
    port = _BASE_PORT + 2 * (not use_quic)
    on = await _relay_run(port, use_quic, [18], shape=shape, during=during,
                          transport=ring)
    n = on[1]["viewers"]
    assert st.refused == n, st
    assert st.cold == [True] * n and st.audio == [False] * n, st
    assert st.before and max(st.before) == 2, st
    assert any(g > st.rewound for _t, _v, g in joins), joins
    with monkeypatch.context() as m:
        m.setattr(relay, "_fanout", False)
        m.setattr(relay, "_DestSet", _NoDestSet)
        off = await _relay_run(port + 1, use_quic, [18], shape=shape,
                               transport=ring)
    _check_on_off(on, off, [18])
    assert on[1]["fanout_dgram_writes"] > 0, on[1]
    assert on[0].audio[0] and all(a == on[0].audio[0]
                                  for a in on[0].audio + off[0].audio)


async def _on_off(fake_relay, setup, drive, viewer=_DgramViewer):
    """Run `drive(track, viewers)` after `setup(track)` with fanout on and
    off; the three viewers get the same. Returns the fanout-on run."""
    runs = {}
    for fanout in (True, False):
        t = _FakeTransport()
        viewers = [viewer(t) for _ in range(3)]
        track = fake_relay(viewers, fanout=fanout, lag=_LAG)
        setup(track)
        await drive(track, viewers)
        runs[fanout] = SimpleNamespace(
            t=t, track=track, viewers=viewers, out=track._objects_out,
            got=[(v.streams(), v.dgrams) for v in viewers])
        assert bool(t.calls or t.dcalls) is fanout
    assert runs[True].got == runs[False].got
    assert runs[True].out == runs[False].out > 0
    return runs[True]


async def test_a_range_filtered_viewer_keeps_to_its_lane(fake_relay,
                                                         monkeypatch):
    """Its lane drops what its filters exclude, on streams and datagrams;
    without them it joins at the next group."""
    joins = _watch_joins(monkeypatch)
    params = {D20ParamType.OBJECTID_FILTER: [RangeFilter(
        set_id=0, ranges=((0, 1),), property_type=None)]}

    def setup(track):
        track.downstream[2].set_filters(params, {})
        assert track.downstream[2].filters is not None

    async def drive(track, viewers):
        await _groups(track, viewers, [0, 1])
        await _dgrams(track, [2, 3])
        assert (id(viewers[2]), *relay._DGRAM_FO) not in track._fanout_members
        track.downstream[2].set_filters({}, {})
        await _groups(track, viewers, [4])
    run = await _on_off(fake_relay, setup, drive)
    whole, filtered = run.viewers[0], run.viewers[2]
    assert _joined(joins, run.track, whole) == [0, 1, 4]
    assert _joined(joins, run.track, filtered) == [4]
    short, full = filtered.streams(), whole.streams()
    assert len(short) == len(full) == 3
    assert [len(a[0]) < len(b[0]) for a, b in zip(short, full)] == [
        True, True, False]


async def test_a_viewer_leaves_for_its_lane_before_its_last_group(
        fake_relay, monkeypatch):
    """A window ending at group 2: fanout for groups 0 and 1, the lane for
    group 2, nothing after. Datagrams go on past it, so never by fanout."""
    joins = _watch_joins(monkeypatch)

    def setup(track):
        track.downstream[2].window = ((0, 0), 2)

    async def drive(track, viewers):
        await _groups(track, viewers, range(5))
    run = await _on_off(fake_relay, setup, drive)
    assert _joined(joins, run.track, run.viewers[2]) == [0, 1]
    assert _joined(joins, run.track, run.viewers[0]) == list(range(5))
    assert _ids(run.viewers[2]) == ["fin"] * 3

    async def dgrams(track, viewers):
        await _dgrams(track, range(5))
    run = await _on_off(fake_relay, setup, dgrams)
    assert run.viewers[2].dfanned == 0 < run.viewers[0].dfanned
    assert len(run.viewers[2].dgrams) == 6


@pytest.mark.parametrize("why", ["lost", "short"])
async def test_a_member_owed_earlier_objects_still_ends_in_a_reset(
        why, fake_relay, monkeypatch):
    """§11.3.2: a viewer owed objects of group 1 the relay does not have
    takes the rest by fanout, and its lane resets the stream at its end."""
    joins = _watch_joins(monkeypatch)

    def setup(track):
        if why == "lost":
            track.downstream[2].lost = {1}
        else:
            for d in track.downstream[:2]:
                d.window = ((1, 2), None)

    async def drive(track, viewers):
        if why == "lost":
            await _groups(track, viewers, [1])
        else:
            # Upstream delivered group 1 from Object 2 on.
            track.complete_from = (1, 2)
            await _groups(track, viewers, [1], first=2)
        await _groups(track, viewers, [2])
    run = await _on_off(fake_relay, setup, drive)
    for v in run.viewers:
        assert _joined(joins, run.track, v) == [1, 2]
    reset = int(StreamResetCode.INTERNAL_ERROR)
    assert [_ids(v) for v in run.viewers] == [
        ["fin", "fin"], ["fin", "fin"], [reset, "fin"]]


async def test_large_lanes_over_budget_leave_the_fanout(
        fake_relay, monkeypatch, caplog):
    """Over --cache-bytes each lane past LANE_BYTES has a byte bound: it
    leaves mid-subgroup and joins no fanout until the lanes are back under.
    Each change is one log line that says so, but not again within
    LANE_WARN_S."""
    caplog.set_level(logging.INFO, logger=relay.logger.name)
    joins = _watch_joins(monkeypatch)
    held = {"n": 0}
    monkeypatch.setattr(relay, "_held_by_lanes", lambda: held["n"])
    lines = {}

    async def drive(track, viewers):
        on = relay._fanout
        monkeypatch.setattr(relay, "_lanes_warned", float("-inf"))
        caplog.clear()
        await _groups(track, viewers, [0, 1], end=False)
        assert len(track._fanout_members) == (6 if on else 0)
        held["n"] = relay.CACHE_BUDGET_BYTES + 1
        relay._budget_lanes()
        assert len(track._fanout_members) == (6 if on else 0)
        for d in track.downstream:
            d.lane.tx_bytes = relay.LANE_BYTES + 1
        relay._budget_lanes()
        for d in track.downstream:
            d.lane.tx_bytes = 0
        relay._budget_lanes()
        assert not track._fanout_members
        for gid in (0, 1):
            track.on_stream_end(gid, 0)
        await _groups(track, viewers, [2, 3])
        await _dgrams(track, [4])
        assert not track._fanout_members
        held["n"] = 0
        relay._budget_lanes()
        relay._budget_lanes()
        await _groups(track, viewers, [5])
        for n in (relay.CACHE_BUDGET_BYTES + 1, 0):
            held["n"] = n
            relay._budget_lanes()
        lines[on] = [r.getMessage() for r in caplog.records
                     if "send lanes hold" in r.getMessage()]
    run = await _on_off(fake_relay, lambda track: None, drive)
    for v in run.viewers:
        assert _joined(joins, run.track, v) == [0, 1, 5]
        assert _ids(v) == ["fin"] * 5 and len(v.dgrams) == 2
    assert [len(x) for x in lines.values()] == [2, 2], lines
    assert "leave their fanouts" in lines[True][0], lines
    assert lines[True][1].endswith("and to fanout"), lines
    assert not any("fanout" in x for x in lines[False]), lines


async def test_without_a_deadline_only_viewers_with_a_timeout_join(
        fake_relay, monkeypatch, caplog):
    """--lag-limit 0: a lane with no timeout has a byte bound and never
    joins, which the relay logs as fanout goes on."""
    caplog.set_level(logging.INFO, logger=relay.logger.name)
    t = _FakeTransport()
    viewers = [_FakeViewer(t) for _ in range(4)]
    track = fake_relay(viewers, lag=0)
    for d in track.downstream[:2]:
        assert d.take_timeout({ParamType.DELIVERY_TIMEOUT: 60_000})
    joins = _watch_joins(monkeypatch)
    await _groups(track, viewers, range(3))
    for v in viewers[:2]:
        assert _joined(joins, track, v) == [0, 1, 2]
    for v in viewers:
        assert _ids(v) == ["fin"] * 3
        assert v.streams() == viewers[0].streams()
    assert not any(v.fanned for v in viewers[2:])
    for lag in (0, 5.0):
        monkeypatch.setattr(relay, "_lag_limit", lag)
        relay._set_fanout(True)
    lines = [r.getMessage() for r in caplog.records
             if r.getMessage().startswith("relay: fanout on")]
    assert len(lines) == 2 and "--lag-limit 0" in lines[0], lines
    assert lines[1] == "relay: fanout on", lines


async def test_subgroups_that_never_end_leave_no_fanout_state(fake_relay):
    """The state sweep ends the fanouts of old groups, their members back on
    their lanes with every object written once."""
    n = 3 * relay.STATE_GROUPS
    most = {}

    async def drive(track, viewers):
        top = 0
        for gid in range(n):
            await _groups(track, viewers, [gid], end=False)
            top = max(top, len(track._fanouts), len(track._fanout_seen),
                      len(track._fanout_members) // 3)
        most[relay._fanout] = top
        # Swept streams still end on their lanes.
        for gid in range(n):
            track.on_stream_end(gid, 0)
        await _settle(50)
        assert not track._fanouts and not track._fanout_members
    run = await _on_off(fake_relay, lambda track: None, drive)
    assert 0 < most[True] <= 2 * relay.STATE_GROUPS, most
    assert most[False] == 0, most
    for v in run.viewers:
        assert _ids(v) == ["fin"] * n
    assert run.out == 3 * n * _OBJECTS
