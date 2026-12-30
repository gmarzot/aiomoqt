"""FanoutTrack on its own, with a minimal subclass and fake viewers: every
subscriber in step is written by one fanout() per transport, in the bytes
its lane would write, and one that cannot follow goes back to its lane
having lost and repeated nothing. SendLane.in_step() and cool()."""
import asyncio
import time
from types import SimpleNamespace

import pytest

from aiomoqt import subgroup_fanout
from aiomoqt.delivery import SendLane
from aiomoqt.messages.data import SubgroupHeader
from aiomoqt.subgroup_fanout import FanoutTrack, object_data

from aiomoqt.tests.test_relay_fanout import _FakeDestSet, _FakeTransport
from aiomoqt.tests.test_relay_fanout import _FakeViewer

pytestmark = pytest.mark.asyncio
_FULL, _OTHER = 2, 4
_OBJECTS = 5
_DEADLINE = 60.0


@pytest.fixture(autouse=True)
def fake_aiopquic(monkeypatch):
    monkeypatch.setattr(subgroup_fanout, "DestSet", _FakeDestSet)
    monkeypatch.setattr(subgroup_fanout, "RING_FULL", _FULL)


class _Writer:
    """A lane's writer: each subgroup on its own stream."""

    track_alias = 0

    def __init__(self, track, session):
        self.track, self.session = track, session

    def send_nowait(self, item):
        gid, _cost, _live, _born, oid, payload = item
        v, skey = self.session, (id(self.session), gid, 0)
        entry = self.track._streams.get(skey)
        if entry is None:
            header = SubgroupHeader(
                track_alias=0, group_id=gid, subgroup_id=0,
                publisher_priority=100, prof=v._profile)
            sid, v._next = v._next, v._next + 4
            v.put(sid, bytes(header.serialize().data), False)
            self.track._streams[skey] = entry = (sid, header)
        sid, header = entry
        v.put(sid, object_data(header, payload, None, oid, None), False)
        return True

    def tx_queued(self, _floor=None):
        return 0


class _Track(FanoutTrack):
    key = ((b"ns",), b"t")

    def __init__(self, *viewers):
        super().__init__()
        self.downstream, self._streams = [], {}
        self._objects_out = self._bytes_out = 0
        for v in viewers:
            self.add(v)

    def add(self, session):
        lane = SendLane(_Writer(self, session), max_bytes=0)
        lane.deadline = _DEADLINE
        self.downstream.append(SimpleNamespace(session=session, lane=lane))
        self._ds_ver += 1

    def lane(self, session):
        return next(d.lane for d in self.downstream if d.session is session)

    def write(self, gid, oid, forms=True):
        key, loc, first = (gid, 0), (gid, oid), None
        payload = b"%d.%d" % loc
        targets = self.downstream
        if key in self._fanout_seen:
            targets = self._fanout_next_object(loc, key, payload, None, None,
                                               {}, forms)
        else:
            first = self._fanout_first_object(key, forms, False)
        for d in list(targets):
            if first is not None and self._fanout_ready(d, loc, key):
                first.append(d)
            d.lane.offer((gid, len(payload), True, None, oid, payload))
        if first is not None:
            self._fanout_form(key, first)

    def groups(self, *gids, forms=True):
        for gid in gids:
            for oid in range(_OBJECTS):
                self.write(gid, oid, forms)
                for d in self.downstream:
                    d.session.tick()
            self._fanout_subgroup_end((gid, 0))

    def stop(self):
        self._fanout_end_all("stopped")
        for d in self.downstream:
            d.lane.stop()


def _by_lanes(n_groups):
    """What a viewer gets with no fanout."""
    viewer = _FakeViewer(_FakeTransport())
    track = _Track(viewer)
    track.groups(*range(n_groups), forms=False)
    track.stop()
    assert not viewer.transport.calls
    return viewer.streams()


async def test_every_viewer_in_step_is_in_the_fanout():
    t = _FakeTransport()
    viewers = [_FakeViewer(t) for _ in range(6)]
    track = _Track(*viewers)
    track.groups(0, 1, 2)
    # One call per object after the first, with all of them in it.
    assert len(t.calls) == 3 * (_OBJECTS - 1)
    for wrote, refused in t.calls:
        assert {v for v, _sid in wrote} == {id(v) for v in viewers}
        assert not refused
    assert track._objects_out == len(t.calls) * len(viewers)
    assert not track._fanout_members
    assert all(v.streams() == _by_lanes(3) for v in viewers)
    track.stop()


async def test_one_call_per_transport():
    ts = [_FakeTransport(), _FakeTransport()]
    viewers = [_FakeViewer(t) for t in ts for _ in range(2)]
    track = _Track(*viewers)
    track.groups(0)
    for t, mine in zip(ts, (viewers[:2], viewers[2:])):
        assert len(t.calls) == _OBJECTS - 1
        assert all({v for v, _s in wrote} == {id(v) for v in mine}
                   for wrote, _r in t.calls)
    track.stop()


@pytest.mark.parametrize("code", [_FULL, _OTHER])
async def test_a_refused_viewer_goes_on_by_its_lane(code):
    """With its own ring full it has fallen behind, and takes its lane for
    a deadline; refused for another reason it joins the next subgroup."""
    t = _FakeTransport()
    viewers = [_FakeViewer(t), _FakeViewer(t), _FakeViewer(t, refuse={2: code})]
    slow = viewers[2]
    track = _Track(*viewers)
    track.groups(0)
    assert [len(wrote) for wrote, _r in t.calls] == [3, 2, 2, 2]
    cooling = code == _FULL
    assert track.lane(slow).in_step(1) is not cooling
    track.groups(1)
    assert [len(wrote) for wrote, _r in t.calls[4:]] == [
        2 if cooling else 3] * 4
    if cooling:
        track.lane(slow).cool(time.monotonic() - 2 * _DEADLINE)
        assert track.lane(slow).in_step(2)
    track.groups(2)
    assert [len(wrote) for wrote, _r in t.calls[8:]] == [3] * 4
    assert all(v.streams() == _by_lanes(3) for v in viewers)
    track.stop()


async def test_a_viewer_added_in_a_group_waits_for_the_next():
    t = _FakeTransport()
    track = _Track(_FakeViewer(t), _FakeViewer(t))
    track.write(0, 0)
    track.write(0, 1)
    late = _FakeViewer(t)
    track.add(late)
    for oid in range(2, _OBJECTS):
        track.write(0, oid)
    track._fanout_subgroup_end((0, 0))
    assert all(len(wrote) == 2 for wrote, _r in t.calls)
    track.groups(1)
    assert all(len(wrote) == 3 for wrote, _r in t.calls[4:])
    track.stop()


async def test_a_session_the_subclass_refuses_takes_its_lane():
    t = _FakeTransport()
    viewers = [_FakeViewer(t) for _ in range(3)]

    class Picky(_Track):
        def _fanout_dest(self, dests, session, stream_id=None):
            if session is viewers[1]:
                return None
            return super()._fanout_dest(dests, session, stream_id)

    track = Picky(*viewers)
    track.groups(0)
    assert all({v for v, _s in wrote} == {id(viewers[0]), id(viewers[2])}
               for wrote, _r in t.calls)
    assert viewers[1].streams() == _by_lanes(1)
    track.stop()


async def test_ending_the_fanouts_leaves_every_viewer_on_its_lane():
    t = _FakeTransport()
    viewers = [_FakeViewer(t) for _ in range(3)]
    track = _Track(*viewers)
    for oid in range(3):
        track.write(0, oid)
    assert len(t.calls) == 2 and track._fanout_end_all("off") == 1
    assert not track._fanouts and not track._fanout_members
    for oid in range(3, _OBJECTS):
        track.write(0, oid, forms=False)
    assert len(t.calls) == 2
    assert all(v.streams() == _by_lanes(1) for v in viewers)
    track.stop()


@pytest.mark.parametrize("state, in_step", [
    ({}, True),
    ({"busy": True}, False),
    ({"bound": 4096}, False),
    ({"floor": 5}, True),
    ({"floor": 6}, False),
    ({"items": [(4, 10, True)]}, True),
    ({"items": [(5, 10, True)]}, False),
    ({"items": [(4, 10, False)]}, False),
    ({"items": [("CUT",)]}, False),
])
async def test_in_step(state, in_step):
    """For group 5: nothing outstanding but live items of earlier groups,
    and no byte bound."""
    lane = SendLane(SimpleNamespace(session=None, tx_queued=lambda _f=None: 0))
    for item in state.pop("items", ()):
        if item[0].__class__ is str:
            lane._put(item)
        else:
            lane.offer((*item, None, 0, b"", None, False, None, False))
    lane.bound = 0
    for name, value in state.items():
        setattr(lane, name, value)
    assert lane.in_step(5) is in_step
    lane.stop()
    await asyncio.sleep(0)


async def test_cool_needs_a_deadline():
    lane = SendLane(SimpleNamespace(session=None), max_bytes=0)
    lane.cool(time.monotonic())
    assert lane.in_step(0)
    lane.deadline = _DEADLINE
    lane.cool(time.monotonic())
    assert not lane.in_step(0)
    lane.stop()
    await asyncio.sleep(0)


# -- membership costs ---------------------------------------------------

class _Ready:
    """A lane for the membership checks: in step when `ready`."""

    on_idle = None

    def __init__(self, session):
        self.session = session
        self.ready = self.idle = False

    def in_step(self, _gid):
        return self.ready


class _Members(FanoutTrack):
    """`n` subscribers, candidates of `fanouts` subgroup fanouts; counts
    the join checks of each."""

    key = ((b"ns",), b"m")

    def __init__(self, n, fanouts=3):
        super().__init__()
        self._streams = {}
        self._objects_out = self._bytes_out = 0
        self.checked = {}
        self.downstream = [self.viewer() for _ in range(n)]
        for g in range(fanouts):
            self._fanout_form((g, 0), list(self.downstream))

    @staticmethod
    def viewer():
        session = SimpleNamespace()
        return SimpleNamespace(session=session, lane=_Ready(session))

    def _fanout_ready(self, d, loc, key):
        self.checked[id(d)] = self.checked.get(id(d), 0) + 1
        return super()._fanout_ready(d, loc, key)


def _per_call(fn, calls):
    best = float("inf")
    for r in range(5):
        t = time.perf_counter()
        for i in range(calls):
            fn(r * calls + i)
        best = min(best, (time.perf_counter() - t) / calls)
    return best


async def test_a_session_leaves_at_the_same_cost_however_many_wait():
    cost = {}
    for n in (10, 10_000):
        track = _Members(n)
        ds = track.downstream
        cost[n] = _per_call(
            lambda i: track._fanout_leave_session(id(ds[i].session), "left"),
            2)
        assert all(len(fo.pending) == n - 10 for fo in track._fanouts.values())
    assert cost[10_000] < 5 * cost[10] + 20e-6, cost


async def test_a_join_check_costs_the_same_however_many_wait():
    """Candidates whose lanes are busy: checked once, then not until their
    lane goes idle."""
    cost = {}
    for n in (10, 10_000):
        track = _Members(n, fanouts=1)
        fo = track._fanouts[(0, 0)]
        track._fanout_join(fo, (0, 1))
        assert len(fo.pending) == n
        cost[n] = _per_call(lambda i: track._fanout_join(fo, (0, 2 + i)), 20)
    assert cost[10_000] < 5 * cost[10] + 20e-6, cost


async def test_a_new_viewer_costs_the_fanouts_the_same_however_many_watch():
    cost = {}
    for n in (10, 10_000):
        track = _Members(n, fanouts=1)
        fo = track._fanouts[(0, 0)]
        fo.pending.clear()
        track._fanout_next_object((0, 1), (0, 0), b"x", None, None, {}, False)

        def join(i):
            d = track.viewer()
            track.downstream.append(d)
            track._fanout_ds_changed(added=d)
            track._fanout_next_object((0, 2 + i), (0, 0), b"x", None, None,
                                      {}, False)
        cost[n] = _per_call(join, 20)
        assert len(fo.outsiders) == n + 100
    assert cost[10_000] < 5 * cost[10] + 20e-6, cost


async def test_a_waiting_candidate_is_checked_after_its_lane_goes_idle():
    track = _Members(3, fanouts=1)
    fo = track._fanouts[(0, 0)]
    a, b, c = track.downstream
    track._fanout_join(fo, (0, 1))
    track._fanout_join(fo, (0, 2))
    assert track.checked == {id(a): 1, id(b): 1, id(c): 1}
    # a's lane drains, idle and not in step: dropped at the next object.
    a.lane.idle = True
    a.lane.on_idle(a.lane)
    track._fanout_join(fo, (0, 3))
    assert track.checked[id(a)] == 2 and id(a) not in fo.pending
    assert track.checked[id(b)] == 1 and id(b) in fo.pending
    # b leaves: no longer a candidate, and nothing left armed for it.
    track._fanout_leave_session(id(b.session), "left")
    b.lane.on_idle(b.lane)
    track._fanout_join(fo, (0, 4))
    assert list(fo.pending) == [id(c)] and track.checked[id(b)] == 1
    # A viewer gone from downstream is no candidate either.
    track._fanout_sync(fo)
    track.downstream.remove(c)
    track._fanout_ds_changed(removed=(c,))
    assert not fo.pending and fo.ver == track._ds_ver
