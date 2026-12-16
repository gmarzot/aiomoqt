"""aiomoqt-relay: a viewer falls no further behind than its track's cache
reaches. What a lane has queued live is in the cache too; when the cache
drops an object for --cache-bytes, a lane still to send it sheds to the
newest group, or its subscription ends when it has no delivery timeout.
A track's cache grows past CACHE_BYTES for such a lane while the relay is
within its budget."""
import asyncio
import logging
import random
import time

import pytest

from aiomoqt.delivery import _CUT, SendLane
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.track import PublishedTrack
from aiomoqt.types import ParamType, StreamResetCode, SubscribeDoneCode

from aiomoqt.tests._certs import requires_certs
from aiomoqt.tests.test_relay_send_lanes import (  # noqa: F401
    _NS, _Fake, _obj, _relay, _settle, _until, relay_tables)
from aiomoqt.tests.test_relay_too_far_behind import (
    _contiguous, _slow_large_writes, _Viewer)

_PORT = 39700
_COST = 1000 + relay.retained_object_bytes(b"")
_GROUP = 4
_CANCELLED = int(StreamResetCode.CANCELLED)
_BEHIND = int(SubscribeDoneCode.TOO_FAR_BEHIND)


@pytest.fixture
def tracks(monkeypatch):
    """make(name): a track whose cache share is 8 objects of a budget of
    64."""
    monkeypatch.setattr(relay, "_lanes", set())
    monkeypatch.setattr(relay, "_lane_due", [])
    monkeypatch.setattr(relay, "_budget", relay._CacheBudget())
    monkeypatch.setattr(relay, "_lag_limit", 60.0)
    _share(monkeypatch, 8)
    made = []

    def make(name=b"t"):
        made.append(relay._RelayedTrack(((b"ns",), name)))
        return made[-1]
    yield make
    for t in made:
        t.close()


def _share(monkeypatch, n):
    monkeypatch.setattr(relay, "CACHE_BYTES", n * _COST)
    monkeypatch.setattr(relay, "CACHE_BUDGET_BYTES", 8 * n * _COST)


def _join(track, peer, rid, timeout_ms=None):
    d = track.add_downstream(peer, rid, rid)
    if timeout_ms:
        d.take_timeout({ParamType.DELIVERY_TIMEOUT: timeout_ms})
    return d


async def _feed(track, gid, oids=range(_GROUP), sgid=0):
    for oid in oids:
        track.on_object(_obj(gid, oid), 0, 0, gid, sgid)
        await _settle(6)
        assert not _not_cached(track)


def _not_cached(*tracks):
    """(track, group, object) queued live that its track's cache lacks."""
    out = []
    for t in tracks:
        cached = {id(p) for block in t._cache._pay if block for p in block}
        out += [(t.key[1], it[0], it[5]) for lane in t._lanes
                if not lane._too_far for it in lane.items
                if it[0].__class__ is not str and it[2] and it[6]
                and id(it[6]) not in cached]
    return out


def _resets(peer):
    return {code for _, _, code in peer.kinds("reset")}


async def test_one_with_a_timeout_sheds_to_the_newest_group(tracks, caplog):
    caplog.set_level(logging.WARNING, logger="aiomoqt.relay")
    track = tracks()
    fast, slow = _Fake(), _Fake(blocked=True)
    _join(track, fast, 1, 60_000)
    lane = track._lane(_join(track, slow, 2, 60_000))
    # It has the whole budget, 8 times a track's share.
    gid = 64 // _GROUP + 1
    for g in range(gid):
        assert not lane.sheds, g
        await _feed(track, g)
        assert relay._budget.bytes <= relay.CACHE_BUDGET_BYTES
    assert lane.sheds == 1
    assert lane.floor == gid - 1 and not slow.kinds("done")
    assert [it[0] for it in lane.items if it[0] != "CUT"] == (
        [gid - 1] * _GROUP)
    slow.gate.set()
    await _settle()
    assert _resets(slow) == {_CANCELLED} and lane.idle
    assert len(fast.kinds("data")) == gid * _GROUP and not fast.kinds("reset")
    (line,) = [r.getMessage() for r in caplog.records
               if "resetting groups below" in r.getMessage()]
    assert "behind what its track's cache holds (over --cache-bytes)" in line
    # With none behind, the cache goes back to its share.
    await _feed(track, gid)
    assert track._cache_bytes <= relay.CACHE_BYTES


async def test_one_without_a_timeout_is_ended_and_loses_nothing(tracks):
    track = tracks()
    fast, slow = _Fake(), _Fake(blocked=True)
    _join(track, fast, 1)
    d = _join(track, slow, 2)
    gid = 64 // _GROUP + 1
    for g in range(gid):
        assert d in track.downstream, g
        await _feed(track, g)
        assert relay._budget.bytes <= relay.CACHE_BUDGET_BYTES
    assert d not in track.downstream
    assert slow.kinds("done") == [("done", _BEHIND)]
    assert d.lane.shed == d.lane.sheds == 0
    assert len(fast.kinds("data")) == gid * _GROUP and not fast.kinds("reset")


async def test_the_cache_grows_only_while_a_lane_waits(tracks):
    track = tracks()
    slow = _Fake()
    _join(track, slow, 1, 60_000)
    for gid in range(6):
        await _feed(track, gid)
        assert track._cache_bytes <= relay.CACHE_BYTES
    slow.gate.clear()
    for gid in range(6, 12):
        await _feed(track, gid)
    assert track._cache_bytes > 2 * relay.CACHE_BYTES
    slow.gate.set()
    await _settle(200)
    await _feed(track, 12)
    assert track._cache_bytes <= relay.CACHE_BYTES
    assert not slow.kinds("reset")
    assert len(slow.kinds("data")) == 13 * _GROUP


async def test_the_budget_takes_back_past_the_share_before_live_groups(
        tracks):
    grown, live = tracks(b"grown"), tracks(b"live")
    slow, ok = _Fake(blocked=True), _Fake()
    _join(live, ok, 1, 60_000)
    lane = grown._lane(_join(grown, slow, 2, 60_000))
    # One live group as large as a track's share.
    await _feed(live, 0, range(8))
    for gid in range(20):
        await _feed(grown, gid)
        assert relay._budget.bytes <= relay.CACHE_BUDGET_BYTES
    assert lane.sheds >= 1 and not relay._budget.truncations
    assert [c[2] for c in live._cache] == list(range(8))


async def test_of_two_grown_tracks_the_larger_gives_back(tracks):
    a, b = tracks(b"a"), tracks(b"b")
    lanes = [t._lane(_join(t, _Fake(blocked=True), n, 60_000))
             for n, t in enumerate((a, b), 1)]
    for gid in range(8):
        await _feed(a, gid)
    for gid in range(8):
        await _feed(b, gid)
    # All but the object each lane is writing.
    assert relay._budget.bytes == 62 * _COST and not any(x.sheds for x in lanes)
    await _feed(a, 8)
    assert [x.sheds for x in lanes] == [1, 0]


async def test_arrival_order_decides_with_two_subgroups_open(
        tracks, monkeypatch):
    _share(monkeypatch, 3)
    track = tracks()
    viewer = _Fake()
    lane = track._lane(_join(track, viewer, 1, 60_000))
    # Objects 5 and 6 of one subgroup arrive before 0 to 3 of another.
    await _feed(track, 0, [5, 6], sgid=1)
    viewer.gate.clear()
    await _feed(track, 0, [0, 1, 2, 3])
    # 0 is being written; 5 and 6 were, and go from the cache first.
    assert lane.busy and [c[2] for c in track._cache] == [1, 2, 3]
    assert not lane.sheds
    track._give_back()
    assert lane.sheds == 1 and lane.floor == 1


async def test_groups_fetched_after_it_queued_do_not_cut_it(tracks):
    track = tracks()
    slow = _Fake(blocked=True)
    lane = track._lane(_join(track, slow, 1, 60_000))
    await _feed(track, 5)
    # Older groups for a joining viewer, cached later.
    track.cache_fetched([(g, 0, o, b"y" * 1000, None, 128, None)
                         for g in (3, 4) for o in range(2)])
    assert list(track._cache.groups()) == [3, 4, 5]
    while list(track._cache.groups()) != [5]:
        track._give_back()
    assert not lane.sheds and not _not_cached(track)
    track._give_back()
    # Object 0 was being written; 1 is the oldest queued.
    track._give_back()
    assert lane.sheds == 1


async def test_a_replay_does_not_cut_it_the_live_objects_behind_it_do(
        tracks):
    track = tracks()
    _join(track, _Fake(), 1, 60_000)
    for gid in range(2):
        await _feed(track, gid)
    late = track.add_downstream(_Fake(blocked=True), 2, 2, replay=True)
    late.take_timeout({ParamType.DELIVERY_TIMEOUT: 60_000})
    await _feed(track, 2)
    lane = late.lane
    queued = lane.objects
    # One object of the replay is being written.
    assert lane.replay_bytes == 7 * _COST and queued == 11
    while track._cache.groups()[0] < 2:
        track._give_back()
    assert lane.objects == queued and not lane.sheds
    track._give_back()
    assert lane.sheds == 1 and not lane.objects


async def test_a_restarted_track_asks_the_lanes_again(tracks):
    track = tracks()
    track._waits = (10**6, 0.0)
    track._slack = 7
    track._restart(0, 0)
    assert track._waits < (0, 0.0) and not track._slack


async def test_a_lane_draining_from_before_a_restart_is_left_alone(tracks):
    track = tracks()
    old = _Fake(blocked=True)
    lane = track._lane(_join(track, old, 1))
    await _feed(track, 5)
    track._restart(0, 0)
    assert lane.final and lane in track._lanes and lane.objects == 3
    track.add_downstream(_Fake(), 2, 2)
    # Its groups pass the old lane's, and the cache has gone on for long.
    for gid in range(24):
        track.on_object(_obj(gid, 0), 0, 0, gid, 0)
        await _settle(6)
    assert track._cache_bytes <= relay.CACHE_BYTES
    track._give_back()
    assert lane.objects == 3 and not old.kinds("done")
    old.gate.set()
    await _settle()
    assert len(old.kinds("data")) == 4
    assert old.kinds("done") == [("done", int(SubscribeDoneCode.TRACK_ENDED))]


async def test_a_viewer_keeping_up_costs_no_lane_scan_per_object(
        tracks, monkeypatch):
    track = tracks()
    _share(monkeypatch, 40)
    scans = []
    real = track._oldest_waited
    track._oldest_waited = lambda: scans.append(1) or real()
    for n in range(1, 4):
        _join(track, _Fake(), n, 60_000)
    for gid in range(100):
        await _feed(track, gid)
    # About one per cache's worth of arrivals.
    assert 5 <= len(scans) <= 12, len(scans)


async def test_a_stalled_lane_costs_one_scan_per_sixteenth(
        tracks, monkeypatch):
    track = tracks()
    _share(monkeypatch, 64)
    scans = []
    real = track._oldest_waited
    track._oldest_waited = lambda: scans.append(1) or real()
    _join(track, _Fake(blocked=True), 1, 60_000)
    for gid in range(50):
        await _feed(track, gid)
    # 136 objects past the share, a sixteenth of it is 4.
    assert len(scans) <= 136 / 4 + 2, len(scans)


# -- cutting many lanes with long queues ------------------------------------

async def test_a_mass_cut_is_spread_over_loop_passes(tracks, monkeypatch):
    track = tracks()
    peers = [_Fake(blocked=True) for _ in range(20)]
    lanes = [track._lane(_join(track, p, n, 60_000 if n % 2 else None))
             for n, p in enumerate(peers, 1)]
    for gid in range(16):
        await _feed(track, gid)
    monkeypatch.setattr(relay, "CUT_LANES", 1)
    passes = 0
    for oid in range(2):
        track.on_object(_obj(16, oid), 0, 0, 16, 0)
    while _not_cached(track) or not passes:
        await asyncio.sleep(0)
        passes += 1
        assert passes < 100
    assert passes >= 10, passes
    await _settle(5)
    for n, (lane, peer) in enumerate(zip(lanes, peers), 1):
        if n % 2:
            assert lane.sheds == 1 and lane.floor == 16 and lane.objects <= 2
        else:
            assert lane.stopped and peer.kinds("done") == [("done", _BEHIND)]
    await _settle()
    assert not relay._unfreed


def _copy(lane):
    return (list(lane.items), lane.objects, lane.bytes, lane.replay_bytes,
            lane.shed, lane.shed_bytes)


def _restore(lane, state):
    (items, lane.objects, lane.bytes, lane.replay_bytes, lane.shed,
     lane.shed_bytes) = state
    lane.items = relay.deque(items)


@pytest.mark.parametrize("seed", range(30))
async def test_dropping_old_groups_at_once_keeps_what_one_by_one_does(
        tracks, seed):
    """Stream ends and late objects of older groups arrive among newer
    ones; a replay may lead, a CUT or a stream's close too."""
    rnd = random.Random(seed)
    track = tracks()
    lane = track._lane(_join(track, _Fake(blocked=True), 1, 60_000))
    lane.busy = True
    items, gid, born = [], 0, time.monotonic()
    if seed % 5 == 1:
        items += [relay._item(0, False, 0, o, b"r", None, 128, None, None)
                  for o in range(3)]
    for n in range(rnd.randrange(60)):
        born += 1e-3
        if rnd.random() < 0.15:
            gid += rnd.randrange(1, 3)
        g = max(gid - (rnd.random() < 0.2), 0)
        if g <= track._newest[0] and rnd.random() < 0.15:
            items.append(relay._item(g, True, 0, None, None, None, None,
                                     "END", None))
            continue
        items.append(relay._item(g, True, 0, n, b"x" * rnd.randrange(50),
                                 None, 128, None, None, born=born))
        if g > track._newest[0]:
            track._newest = (g, born)
    if seed % 4 == 1:
        lane._cut = True
        items.insert(0, _CUT)
    if seed % 7 == 3:
        lane._closing = True
        items.insert(rnd.randrange(len(items) + 1), ("CLOSE",))
    live = [it for it in items if it[0].__class__ is not str and it[1]]
    state = (items, len(live), sum(it[1] for it in live if it[2]),
             sum(it[1] for it in live if not it[2]), 5, 700)
    newest = track._newest[0]
    for floor in (newest - 1, newest, newest + 1):
        for count in (True, False):
            _restore(lane, state)
            SendLane._drop_below(lane, floor, count)
            want = _copy(lane)
            _restore(lane, state)
            lane._drop_below(floor, count)
            assert _copy(lane) == want, (floor, count)


# -- through the relay, two tracks on one session ---------------------------

_OBJ, _GROUP_LIVE, _RATE = 40_000, 10, 30


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_slow_viewers_are_held_to_the_cache(
        use_quic, relay_tables, monkeypatch, caplog):  # noqa: F811
    """Two video tracks to a fast viewer, a slow one with a delivery
    timeout and a slow one without, each on one session: far inside any
    time limit, the slow ones are shed and ended by what the cache holds,
    and nothing a lane has queued is ever missing from it."""
    monkeypatch.setattr(relay, "_lag_limit", 60.0)
    monkeypatch.setattr(relay, "_budget", relay._CacheBudget())
    monkeypatch.setattr(relay, "CACHE_BYTES", 5 * _OBJ)
    monkeypatch.setattr(relay, "CACHE_BUDGET_BYTES", 40 * _OBJ)
    caplog.set_level(logging.WARNING, logger="aiomoqt.relay")
    names = ("video", "video2")
    async with _relay(_PORT + (not use_quic), use_quic, 18) as connect:
        pub = await connect()
        for name in names:
            PublishedTrack(pub, namespace=_NS, trackname=name,
                           object_size=_OBJ, group_size=_GROUP_LIVE,
                           rate=_RATE).attach()
        await pub.publish_namespace(namespace=_NS, wait_response=True)
        views, served = {}, {}
        for who, timeout, delay in (("fast", 60_000, 0.002),
                                    ("sheds", 60_000, 0.2),
                                    ("ends", None, 0.2)):
            s = await connect()
            views[who] = {n: _Viewer() for n in names}
            for name in names:
                await views[who][name].subscribe(s, name, timeout)
                track = relay._tracks[(relay._ns_tuple(_NS), name.encode())]
                d = track.downstream[-1]
                served.setdefault(who, {})[name] = (track, d, track._lane(d))
            _slow_large_writes(d.session, delay)
        tracks = [served["fast"][n][0] for n in names]
        missing, peak = [], []

        async def sample():
            while True:
                missing.extend(_not_cached(*tracks))
                peak.append(relay._budget.bytes)
                await asyncio.sleep(0.005)
        sampler = asyncio.create_task(sample())
        try:
            assert await _until(
                lambda: all(v.done is not None for v in views["ends"].values())
                and all(served["sheds"][n][2].sheds for n in names), 15.0)
            await asyncio.sleep(1.0)
        finally:
            sampler.cancel()
        sent = [t._objects_in for t in tracks]
        done = {who: [v.done for v in vs.values()] for who, vs in views.items()}
        fast_sheds = [served["fast"][n][2].sheds for n in names]

    assert not missing, missing[:5]
    assert max(peak) <= relay.CACHE_BUDGET_BYTES + relay.CACHE_BYTES
    assert done == {"fast": [None] * 2, "sheds": [None] * 2,
                    "ends": [SubscribeDoneCode.TOO_FAR_BEHIND] * 2}
    for name, n in zip(names, sent):
        fast, sheds = views["fast"][name], views["sheds"][name]
        _contiguous(fast)
        assert fast.count >= n - _RATE, (name, fast.count, n)
        _contiguous(views["ends"][name])
        # Shed in whole groups: those that end cleanly are whole.
        assert sheds.count
        for k, (clean, _code) in sheds.ends.items():
            first = min(sheds.objects)
            if clean and k != first:
                assert sheds.objects[k] == set(range(_GROUP_LIVE)), k
        assert {c for clean, c in sheds.ends.values() if not clean} == {
            StreamResetCode.CANCELLED}, sheds.ends
    assert fast_sheds == [0, 0]
    ended = [r.getMessage() for r in caplog.records
             if "no delivery timeout: ending it" in r.getMessage()]
    assert len(ended) == 2 and all("cache holds" in m for m in ended), ended
