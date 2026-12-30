"""aiomoqt-relay drops nothing of a subscriber with no delivery timeout
(§5.2): where its lane would shed, the subscription ends with PUBLISH_DONE
TOO_FAR_BEHIND and its streams are reset, FINed ones still unsent too. One
with a delivery timeout is shed, and ended the same way only once it stays
over --max-queue-age old for as long."""
import asyncio
import logging
import re
import time
from types import SimpleNamespace

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.track import PublishedTrack
from aiomoqt.types import ParamType, StreamResetCode, SubscribeDoneCode

from aiomoqt.tests._certs import requires_certs
from aiomoqt.tests._slow_link import SlowLink
from aiomoqt.tests.test_relay_fanout import (  # noqa: F401
    _FPS, _FakeTransport, _FakeViewer, _feed as _feed_fanout, fake_relay,
    needs_fanout)
from aiomoqt.tests.test_relay_send_lanes import (  # noqa: F401
    _NS, _Fake, _lane, _obj, _relay, _settle, _Sub, _until, relay_tables)

_PORT = 39900
_LAG = 0.05
_BEHIND = int(SubscribeDoneCode.TOO_FAR_BEHIND)
_RESET = int(StreamResetCode.TOO_FAR_BEHIND)


@pytest.fixture
def track(monkeypatch):
    monkeypatch.setattr(relay, "_lanes", set())
    monkeypatch.setattr(relay, "_lane_due", [])
    monkeypatch.setattr(relay, "_lanes_over_budget", False)
    monkeypatch.setattr(relay, "_max_queue_age_s", _LAG)
    t = relay._RelayedTrack(((b"ns",), b"t"))
    yield t
    t.close()


async def _stalled(track, *ids):
    """A viewer that got object 0 of group 0 and then stopped reading."""
    peer = _Fake()
    d = track.add_downstream(peer, *ids)
    await _feed(track, 0, 1)
    assert peer.kinds("data"), peer.log
    peer.gate.clear()
    return peer, d


async def _feed(track, gid, n, start=0):
    for oid in range(start, start + n):
        track.on_object(_obj(gid, oid), 0, 0, gid, 0)
    await _settle(5)


def _resets(peer):
    return {code for _, _, code in peer.kinds("reset")}


def _ended(track, d, peer):
    return (d not in track.downstream and d.lane.stopped
            and peer.kinds("done") == [("done", _BEHIND)])


async def test_past_the_max_queue_age_it_is_ended_and_nothing_dropped(track, caplog):
    caplog.set_level(logging.WARNING, logger="aiomoqt.relay")
    fast = _Fake()
    track.add_downstream(fast, 1, 1)
    slow, d = await _stalled(track, 2, 2)
    await _feed(track, 0, 2, start=1)
    lane = d.lane
    assert not lane.may_drop and not lane.may_expire
    await asyncio.sleep(2 * _LAG)
    relay._time_lanes(time.monotonic())
    assert lane.late
    # The next object confirms it.
    await _feed(track, 0, 1, start=3)
    await _settle()
    assert _ended(track, d, slow), slow.log
    # Its one stream is reset once.
    (sid,) = [e[1] for e in slow.kinds("open")]
    assert slow.kinds("reset") == [("reset", sid, _RESET)], slow.log
    assert lane.shed == lane.expired == lane.sheds == 0
    assert len(fast.kinds("data")) == 4 and not fast.kinds("reset")
    (line,) = [r.getMessage() for r in caplog.records
               if "TOO_FAR_BEHIND" in r.getMessage()]
    assert re.search(r"queue age \d+ ms \(--max-queue-age 50 ms\)", line), line
    # Later objects reach only the others.
    await _feed(track, 1, 2)
    assert len(fast.kinds("data")) == 6 and len(slow.kinds("open")) == 1


async def test_an_object_found_late_when_sent_ends_it(track):
    slow, d = await _stalled(track, 1, 1)
    await _feed(track, 0, 2, start=1)
    await asyncio.sleep(2 * _LAG)
    # Nothing offered since: the send loop finds object 2 late.
    slow.gate.set()
    await _settle()
    assert _ended(track, d, slow), slow.log
    assert d.lane.expired == 0 and _resets(slow) <= {_RESET}


@pytest.mark.parametrize("behind", [True, False], ids=["it", "upstream"])
async def test_finished_groups_still_unsent_go_only_if_it_is_behind(
        track, behind):
    peer, other = _Fake(), _Fake()
    ring = {}
    for p in (peer, other):
        p._quic = SimpleNamespace(
            tx_data_ring_used=lambda sid: ring.get(sid, 0))
    d = track.add_downstream(peer, 1, 1)
    track.add_downstream(other, 2, 2)
    for gid in range(2):
        await _feed(track, gid, 2)
        track.on_stream_end(gid, 0)
    await _feed(track, 2, 1)
    sent, unsent, open_ = [e[1] for e in peer.kinds("open")]
    assert peer.kinds("fin") == [("fin", sent), ("fin", unsent)]
    ring[unsent] = ring[open_] = 100
    if behind:
        track.too_far_behind(d.lane)
    else:
        track._end_too_far(d, "upstream too far behind")
    assert _ended(track, d, peer), peer.log
    gone = [unsent, open_] if behind else [open_]
    assert peer.kinds("reset") == [("reset", sid, _RESET) for sid in gone]
    assert peer.log[-1][0] == "done"
    assert not other.kinds("reset") and not other.kinds("done")


@pytest.mark.parametrize("over_budget", [False, True],
                         ids=["no_max_queue_age", "over_cache_bytes"])
async def test_past_lane_bytes_it_is_ended(track, monkeypatch, over_budget):
    monkeypatch.setattr(relay, "LANE_BYTES", 10_000)
    monkeypatch.setattr(relay._RelayLane, "_budget_cut", over_budget)
    monkeypatch.setattr(relay, "_max_queue_age_s", 60.0 if over_budget else 0)
    slow, d = await _stalled(track, 1, 1)
    for gid in range(4):
        await _feed(track, gid, 4, start=gid == 0)
        if d not in track.downstream:
            break
    await _settle()
    assert _ended(track, d, slow), slow.log
    assert d.lane.shed == 0 and _resets(slow) <= {_RESET}
    # One object over the bound, not a group's worth.
    assert gid == 2, gid


async def test_with_a_delivery_timeout_it_is_shed(track):
    fast, slow = _Fake(), _Fake(blocked=True)
    track.add_downstream(fast, 1, 1)
    d = track.add_downstream(slow, 2, 2)
    d.take_timeout({ParamType.DELIVERY_TIMEOUT: int(_LAG * 1000)})
    await _feed(track, 0, 3)
    assert d.lane.may_drop
    await asyncio.sleep(2 * _LAG)
    relay._time_lanes(time.monotonic())
    await _feed(track, 1, 1)
    assert d in track.downstream and d.lane.sheds == 1
    assert _resets(slow) <= {int(StreamResetCode.DELIVERY_TIMEOUT)}


def _timed(track, oldest, timeout_ms=500):
    """A lane with a delivery timeout, its oldest unsent object arrived at
    oldest[0]; `calls` gets each on_too_far_behind."""
    d = track.add_downstream(_Fake(blocked=True), 1, 1)
    d.take_timeout({ParamType.DELIVERY_TIMEOUT: timeout_ms})
    lane = track._lane(d)
    lane._oldest_born = lambda: oldest[0]
    lane.calls = []
    lane.on_too_far_behind = lane.calls.append
    return lane


def _arriving(at):
    return relay._item(9, True, 0, 1, b"x" * 100, None, 128, None, None,
                       born=at)


def _warned(caplog):
    return [r.getMessage() for r in caplog.records
            if "TOO_FAR_BEHIND" in r.getMessage()]


async def test_a_timed_viewer_held_past_the_max_queue_age_is_ended(
        track, monkeypatch, caplog):
    monkeypatch.setattr(relay, "_max_queue_age_s", 1.0)
    caplog.set_level(logging.WARNING, logger="aiomoqt.relay")
    oldest = [0.0]
    lane = _timed(track, oldest)
    assert lane.may_drop and lane.deadline == 0.5
    assert lane.check_time(1.0) and lane.late
    # Shed, 1.5 s behind: over the limit from here.
    assert lane._over(_arriving(1.5))
    assert lane.check_time(2.0) and not lane.final
    assert lane.check_time(2.6) is None and lane.final
    await _settle()
    assert lane.calls == [lane]
    (line,) = _warned(caplog)
    assert ("queue age 2600 ms (delivery timeout 500 ms) for 1100 ms" in line
            and "past --max-queue-age 1000 ms: ending it" in line), line
    lane.stop()


async def test_a_timed_viewer_briefly_behind_is_not_ended(track,
                                                          monkeypatch):
    monkeypatch.setattr(relay, "_max_queue_age_s", 1.0)
    oldest = [0.0]
    lane = _timed(track, oldest)
    lane.late = True
    assert lane._over(_arriving(1.5))
    assert lane._far_since == 1.5
    # The shed caught it up.
    oldest[0] = 1.8
    lane.check_time(2.0)
    assert lane._far_since is None
    # Behind again: the time over the limit counts from here.
    oldest[0] = 2.0
    lane.check_time(3.2)
    lane.check_time(3.9)
    assert lane._far_since == 3.2 and not lane.final
    await _settle()
    assert not lane.calls
    lane.stop()


async def test_a_timeout_longer_than_the_max_queue_age_is_the_limit(
        track, monkeypatch, caplog):
    """A 3 s delivery timeout and --max-queue-age 1000 ms: 2 s behind for long is
    within its own timeout; 3.5 s behind for 3 s ends it."""
    monkeypatch.setattr(relay, "_max_queue_age_s", 1.0)
    caplog.set_level(logging.WARNING, logger="aiomoqt.relay")
    oldest = [0.0]
    lane = _timed(track, oldest, timeout_ms=3000)
    assert lane.deadline == 3.0
    for now in range(2, 20):
        oldest[0] = now - 2.0
        assert lane.check_time(float(now)) is not None
    assert lane._far_since is None and not lane.final
    for now in (20.0, 22.0):
        oldest[0] = now - 3.5
        assert lane.check_time(now) is not None and not lane.final
    oldest[0] = 23.1 - 3.5
    assert lane.check_time(23.1) is None and lane.final
    await _settle()
    assert lane.calls == [lane]
    (line,) = _warned(caplog)
    assert ("queue age 3500 ms (delivery timeout 3000 ms) for 3100 ms" in line
            and "past its 3000 ms delivery timeout: ending it" in line), line
    lane.stop()


async def test_with_no_max_queue_age_a_timed_viewer_is_never_ended(
        track, monkeypatch):
    monkeypatch.setattr(relay, "_max_queue_age_s", 0)
    oldest = [0.0]
    lane = _timed(track, oldest)
    for now in (10.0, 20.0, 30.0):
        lane.check_time(now)
        assert lane._over(_arriving(now + 0.1))
    assert lane._far_since is None and not lane.final


async def test_an_update_decides_whether_it_is_shed(track):
    slow = _Fake(blocked=True)
    d = track.add_downstream(slow, 1, 1)
    await _feed(track, 0, 1)
    lane = d.lane
    assert not lane.may_drop and lane.deadline == _LAG
    d.take_timeout({ParamType.DELIVERY_TIMEOUT: 1000})
    track.time_lane(d)
    assert lane.may_drop and lane.may_expire and lane.deadline == 1.0
    d.take_timeout({ParamType.DELIVERY_TIMEOUT: 0})
    track.time_lane(d)
    assert not lane.may_drop and not lane.may_expire
    # A subgroup timeout is a delivery timeout too.
    d.take_timeout({relay.SUBGROUP_DELIVERY_TIMEOUT: 1000})
    track.time_lane(d)
    assert lane.may_drop and lane.deadline == _LAG


async def test_past_max_cache_duration_objects_are_dropped(track):
    track.properties = {ParamType.MAX_CACHE_DURATION: 20}
    slow = _Fake(blocked=True)
    d = track.add_downstream(slow, 1, 1)
    await _feed(track, 0, 3)
    lane = d.lane
    assert lane.deadline == 0.02 and lane.may_expire and not lane.may_drop
    await asyncio.sleep(0.04)
    slow.gate.set()
    await _settle()
    assert lane.expired > 0 and d in track.downstream
    assert not slow.kinds("done")


async def test_over_cache_bytes_only_the_lanes_furthest_behind_are_cut(
        monkeypatch):
    monkeypatch.setattr(relay, "_lanes", set())
    monkeypatch.setattr(relay, "_lanes_over_budget", False)
    monkeypatch.setattr(relay, "LANE_BYTES", 100)
    monkeypatch.setattr(relay, "CACHE_BUDGET_BYTES", 1000)
    now = time.monotonic()
    lanes = {}
    for name, held, born in (("fast", 600, now), ("slow", 500, now - 5),
                             ("slower", 400, now - 3)):
        lane = lanes[name] = _lane(relay._RelayedTrack(((b"ns",), name)))
        lane.deadline = 60.0
        lane.bytes = held
        lane._oldest_born = lambda b=born: b
    # 1500 held, 625 over 7/8: the two furthest behind free 700.
    relay._budget_lanes()
    assert relay._lanes_over_budget
    assert {n: lane.bound for n, lane in lanes.items()} == {
        "fast": 0, "slow": 100, "slower": 100}
    lanes["slow"].bytes = lanes["slower"].bytes = 100
    relay._budget_lanes()
    assert not relay._lanes_over_budget
    assert all(lane.bound == 0 for lane in lanes.values())
    for lane in lanes.values():
        lane.stop()


@needs_fanout
async def test_a_fanout_member_is_ended_the_others_go_on(fake_relay):  # noqa: F811
    t = _FakeTransport()
    slow = _FakeViewer(t, reads=0.0)
    viewers = [_FakeViewer(t), _FakeViewer(t), slow]
    done = []
    slow.subscribe_done = lambda **kw: done.append(int(kw["status_code"]))
    track = fake_relay(viewers, lag=0.4, timed=False)
    # Groups of 1 s: it is ended partway into the first.
    await _feed_fanout(track, viewers, groups=2, objects=_FPS, gap=1 / _FPS)
    assert slow.fanned > 0 and done == [_BEHIND], (slow.fanned, done)
    assert {d.session for d in track.downstream} == set(viewers[:2])
    assert set(slow.resets.values()) == {_RESET}, slow.resets
    for v in viewers[:2]:
        assert [end for _b, end in v.streams()] == ["fin"] * 2
        assert not v.resets


# -- through the relay, two tracks on one session ---------------------------

_OBJ, _GROUP, _RATE = 40_000, 10, 30


class _Viewer(_Sub):
    """Also the PUBLISH_DONE status of each track."""

    def __init__(self):
        super().__init__()
        self.done = None

    async def subscribe(self, session, name, timeout_ms=None):
        track = await super().subscribe(session, name, timeout_ms)
        track.on_done = lambda msg: setattr(self, "done", msg.status_code)
        return track


def _slow_large_writes(session, delay=0.2):
    """Every awaited write of more than 10 kB to `session` takes `delay`."""
    real = session.stream_write_drain

    async def slow(stream_id, data, end_stream=False, **kw):
        if len(data) > 10_000:
            await asyncio.sleep(delay)
        await real(stream_id, data, end_stream, **kw)
    session.stream_write_drain = slow
    session.stream_write_nowait = lambda *_a, **_kw: False


def _stall_writes(session, seconds):
    """Object writes to `session` wait until `seconds` from now."""
    until = time.monotonic() + seconds
    drain, nowait = session.stream_write_drain, session.stream_write_nowait

    async def stalled(stream_id, data, end_stream=False, **kw):
        wait = until - time.monotonic()
        if len(data) > 10_000 and wait > 0:
            await asyncio.sleep(wait)
        await drain(stream_id, data, end_stream, **kw)
    session.stream_write_drain = stalled
    session.stream_write_nowait = lambda sid, data, *a, **kw: (
        (len(data) <= 10_000 or time.monotonic() >= until)
        and nowait(sid, data, *a, **kw))


class _Stepped(PublishedTrack):
    """Writes as many more objects as each step asks, _GROUP to a group."""

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.steps: asyncio.Queue = asyncio.Queue()
        self.n = 0

    async def produce(self, out):
        while True:
            for _ in range(await self.steps.get()):
                gid, oid = divmod(self.n, _GROUP)
                await out.write(gid, oid, b"x" * _OBJ, group_start=oid == 0)
                self.n += 1


def _contiguous(view):
    """Nothing missing between the first object and the last: the first
    group from its join on, whole groups, then a prefix."""
    keys = sorted(view.objects)
    groups = [k[0] for k in keys]
    assert groups == list(range(groups[0], groups[-1] + 1)), groups
    for k in keys:
        got = view.objects[k]
        first = min(got) if k == keys[0] else 0
        last = max(got) if k == keys[-1] else _GROUP - 1
        assert got == set(range(first, last + 1)), (k, got)


@requires_certs
@pytest.mark.parametrize("draft", [16, 18, 22])
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_slow_viewer_loses_its_subscription_not_objects(
        use_quic, draft, relay_tables, monkeypatch, caplog):  # noqa: F811
    monkeypatch.setattr(relay, "_max_queue_age_s", 0.5)
    caplog.set_level(logging.WARNING, logger="aiomoqt.relay")
    port = _PORT + 2 * [16, 18, 22].index(draft) + (not use_quic)
    fast, slow, audio = _Viewer(), _Viewer(), _Viewer()
    async with _relay(port, use_quic, draft) as connect:
        pub = await connect()
        for name, size, rate in (("video", _OBJ, _RATE), ("audio", 200, 5)):
            PublishedTrack(pub, namespace=_NS, trackname=name,
                           object_size=size, group_size=_GROUP,
                           rate=rate).attach()
        await pub.publish_namespace(namespace=_NS, wait_response=True)
        s_fast, s_slow = await connect(), await connect()
        await fast.subscribe(s_fast, "video")
        track = relay._tracks[(relay._ns_tuple(_NS), b"video")]
        known = {id(d.session) for d in track.downstream}
        await slow.subscribe(s_slow, "video")
        (d,) = [d for d in track.downstream if id(d.session) not in known]
        _slow_large_writes(d.session)
        await audio.subscribe(s_slow, "audio")
        assert await _until(lambda: slow.done is not None, 5.0)
        await asyncio.sleep(0.5)
        sent, done = track._objects_in, (slow.done, fast.done, audio.done)
        ends = dict(slow.ends)
        # The other track of the slow session goes on.
        before = audio.count
        await asyncio.sleep(1.0)
        assert audio.count > before, audio.objects

    assert done == (SubscribeDoneCode.TOO_FAR_BEHIND, None, None)
    # Everything it got came in order, whole groups up to its end.
    assert slow.count
    _contiguous(slow)
    code = (StreamResetCode.CANCELLED if draft == 16
            else StreamResetCode.TOO_FAR_BEHIND)
    reset = {c for clean, c in ends.values() if not clean}
    assert reset <= {code}, ends
    _contiguous(fast)
    assert fast.count >= sent - _RATE, (fast.count, sent)
    _contiguous(audio)
    warned = [r.getMessage() for r in caplog.records
              if "no delivery timeout: ending it" in r.getMessage()]
    assert len(warned) == 1 and "track=video request" in warned[0], warned


@requires_certs
@pytest.mark.parametrize("held", [True, False], ids=["held", "brief"])
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_timed_viewer_is_ended_only_if_held_behind(
        use_quic, held, relay_tables, monkeypatch, caplog):  # noqa: F811
    """A delivery timeout of 300 ms and --max-queue-age 500 ms. Its writes stall
    with ten objects queued and none to follow: until the end (held), or
    for 0.6 s (brief)."""
    monkeypatch.setattr(relay, "_max_queue_age_s", 0.5)
    caplog.set_level(logging.WARNING, logger="aiomoqt.relay")
    port = _PORT + 20 + 2 * held + (not use_quic)
    fast, view = _Viewer(), _Viewer()
    async with _relay(port, use_quic, 18) as connect:
        pub = await connect()
        video = _Stepped(pub, namespace=_NS, trackname="video")
        video.attach()
        await pub.publish_namespace(namespace=_NS, wait_response=True)
        s_fast, s_view = await connect(), await connect()
        await fast.subscribe(s_fast, "video")
        track = relay._tracks[(relay._ns_tuple(_NS), b"video")]
        known = {id(d.session) for d in track.downstream}
        await view.subscribe(s_view, "video", timeout_ms=300)
        (d,) = [d for d in track.downstream if id(d.session) not in known]
        video.steps.put_nowait(_GROUP)
        assert await _until(lambda: view.count and fast.count == _GROUP)
        _stall_writes(d.session, 30.0 if held else 0.6)
        video.steps.put_nowait(_GROUP)
        if held:
            assert await _until(lambda: view.done is not None, 5.0)
        else:
            await asyncio.sleep(2.0)
        video.steps.put_nowait(_GROUP)
        assert await _until(lambda: fast.count == 3 * _GROUP, 5.0)
        if not held:
            assert await _until(lambda: (2, 0) in view.objects, 5.0)

    warned = [w for w in _warned(caplog) if "past --max-queue-age" in w]
    if held:
        assert view.done == SubscribeDoneCode.TOO_FAR_BEHIND
        assert len(warned) == 1, warned
        assert ("(delivery timeout 300 ms)" in warned[0]
                and "track=video request" in warned[0]), warned
    else:
        assert view.done is None and not warned, warned
    assert fast.done is None


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_over_cache_bytes_the_slow_viewer_is_ended_not_the_fast(
        use_quic, relay_tables, monkeypatch, caplog):  # noqa: F811
    """Two video tracks, each to a fast and a slow viewer session, none
    with a delivery timeout: the slow session's lanes push the total over
    --cache-bytes, and only its subscriptions end."""
    monkeypatch.setattr(relay, "_max_queue_age_s", 60.0)
    monkeypatch.setattr(relay, "STATUS_INTERVAL_S", 0.1)
    monkeypatch.setattr(relay, "_lanes_over_budget", False)
    # Below one object: a lane cut to it ends at its next queued object.
    monkeypatch.setattr(relay, "LANE_BYTES", _OBJ // 2)
    monkeypatch.setattr(relay, "CACHE_BUDGET_BYTES", 12 * _OBJ)
    caplog.set_level(logging.WARNING, logger="aiomoqt.relay")
    names = ("video", "video2")
    port = _PORT + 10 + (not use_quic)
    async with _relay(port, use_quic, 18) as connect:
        pub = await connect()
        for name in names:
            PublishedTrack(pub, namespace=_NS, trackname=name,
                           object_size=_OBJ, group_size=_GROUP,
                           rate=_RATE).attach()
        await pub.publish_namespace(namespace=_NS, wait_response=True)
        s_fast, s_slow = await connect(), await connect()
        fast = {n: _Viewer() for n in names}
        slow = {n: _Viewer() for n in names}
        for name in names:
            await fast[name].subscribe(s_fast, name)
        tracks = [relay._tracks[(relay._ns_tuple(_NS), n.encode())]
                  for n in names]
        (r_fast,) = {d.session for d in tracks[0].downstream}
        for name in names:
            await slow[name].subscribe(s_slow, name)
        (r_slow,) = {d.session for d in tracks[0].downstream} - {r_fast}
        # Every write queues: the fast lanes hold an object at times.
        _slow_large_writes(r_fast, delay=0.002)
        _slow_large_writes(r_slow, delay=0.2)
        assert await _until(
            lambda: all(v.done is not None for v in slow.values()), 10.0)
        await asyncio.sleep(1.0)
        sent = [t._objects_in for t in tracks]
        done = ({n: v.done for n, v in slow.items()},
                {n: v.done for n, v in fast.items()})

    assert done[0] == {n: SubscribeDoneCode.TOO_FAR_BEHIND for n in names}
    assert done[1] == {n: None for n in names}
    for name, n in zip(names, sent):
        _contiguous(slow[name])
        _contiguous(fast[name])
        assert fast[name].count >= n - _RATE, (name, fast[name].count, n)
    warned = [r.getMessage() for r in caplog.records
              if "no delivery timeout: ending it" in r.getMessage()]
    assert len(warned) == 2, warned
    assert all("send lanes over --cache-bytes" in w for w in warned), warned


@requires_certs
@pytest.mark.parametrize("draft", [18, 22])
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_on_a_slow_link_it_gets_none_of_its_backlog(
        use_quic, draft, relay_tables, monkeypatch):  # noqa: F811
    """Video at twice the link's rate, and audio on the same session."""
    monkeypatch.setattr(relay, "_max_queue_age_s", 1.0)
    real, held, left = relay._RelayedTrack.too_far_behind, {}, []

    def note(track, lane):
        if held:                # the second subscription, behind too
            return real(track, lane)
        session = lane.d.session
        used = relay._tx_used(session)
        held.update({k: sid for k, (sid, _n) in
                     track._tx_streams[id(session)].items()
                     if used(sid) and (id(session), *k) not in track._streams})
        real(track, lane)
        left.append(sum(used(sid) for sid in held.values()))
    monkeypatch.setattr(relay._RelayedTrack, "too_far_behind", note)
    port = _PORT + 12 + 2 * (draft == 22) + (not use_quic)
    video, audio, again = _Viewer(), _Viewer(), _Viewer()
    whole = set(range(5))
    async with _relay(port, use_quic, draft) as connect:
        pub = await connect()
        for name, size, prio in (("video", 5000, 200), ("audio", 100, 10)):
            PublishedTrack(pub, namespace=_NS, trackname=name,
                           object_size=size, group_size=5, rate=50,
                           priority=prio).attach()
        await pub.publish_namespace(namespace=_NS, wait_response=True)
        async with SlowLink(port, 1_000_000) as front, MOQTClient(
                "localhost", front, path="/", use_quic=use_quic,
                verify_tls=False, supported_drafts=draft).connect() as s:
            await s.client_session_init()
            await video.subscribe(s, "video")
            await audio.subscribe(s, "audio")
            assert await _until(lambda: video.done is not None, 15.0)
            before = audio.count
            await again.subscribe(s, "video")
            assert await _until(lambda: again.count >= 10
                                and audio.count > before + 50, 15.0)
            first, *_, last = sorted(g for g, _ in audio.objects)
            assert await _until(lambda: all(
                audio.objects.get((g, 0)) == whole
                for g in range(first + 1, last)), 5.0), audio.objects

    assert video.done == SubscribeDoneCode.TOO_FAR_BEHIND
    assert held and left == [0], (held, left)
    assert not [k for k in held if video.objects.get(k) == whole], held
    assert min(g for g, _ in again.objects) > max(g for g, _ in held)
    assert audio.done is None
