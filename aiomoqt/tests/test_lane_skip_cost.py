"""A late SendLane's skips, sheds and resumes drop groups from the front of
its queue: their cost does not grow with what stays queued. An object
left below the floor behind a later group's is discarded when the lane
reaches it: never sent, uncounted once. The fanout's join check,
in_step(), reads no queued item."""
import asyncio
import random
import time
from collections import deque
from types import SimpleNamespace

import pytest

from aiomoqt.delivery import _CLOSE, _CUT, _END_GROUP, SendLane

_COST = 100
_GROUP = 60


class _Writer:
    """Takes every send at once; records what it was given."""

    def __init__(self):
        self.session = SimpleNamespace(peer_address=("peer", 1))
        self.track_alias = 1
        self.sent = []

    def send(self, item, end=None):
        self.sent.append(item)
        return True

    def tx_queued(self, _floor=None):
        return 0

    def reset_below(self, _floor, *_code):
        pass

    def reset_group(self, *_code):
        pass

    def end_group(self):
        pass

    def close_streams(self):
        pass

    def final(self, *_args):
        pass

    def expire(self, _gid, *_start):
        return True


class _Touches(deque):
    """A deque counting the items read from it."""

    n = 0

    def __iter__(self):
        for item in deque.__iter__(self):
            self.n += 1
            yield item

    def __getitem__(self, i):
        self.n += 1
        return deque.__getitem__(self, i)

    def popleft(self):
        self.n += 1
        return deque.popleft(self)


def _obj(gid, oid, live=True, cost=_COST):
    return (gid, cost, live, None, oid, b"p" * cost, None, oid == 0, None,
            False)


def _lane(**kw):
    lane = SendLane(_Writer(), name="t", **kw)
    lane.payload_at = 5
    return lane


def _queue(lane, items):
    """Queue `items` as offer() would count them, without sending."""
    for item in items:
        if item[0].__class__ is str:
            lane._put(item)
            continue
        if item[1]:
            lane.objects += 1
            if item[2]:
                lane.bytes += item[1]
            else:
                lane.replay_bytes += item[1]
        lane._newest = max(lane._newest, item[0])
        lane.items.append(item)


def _groups(first, n):
    """`n` objects in groups of _GROUP from group `first`."""
    return [_obj(first + i // _GROUP, i % _GROUP) for i in range(n)]


def _counts(lane):
    return (lane.objects, lane.bytes, lane.replay_bytes, lane.shed,
            lane.shed_bytes, lane.dropped_payload)


def _held(items):
    """The counters items queued account for: objects, bytes, replay."""
    objs = [it for it in items if it[0].__class__ is not str and it[1]]
    return (len(objs), sum(it[1] for it in objs if it[2]),
            sum(it[1] for it in objs if not it[2]))


async def _settle(n=20):
    for _ in range(n):
        await asyncio.sleep(0)


@pytest.mark.parametrize("op", ["skip", "resume", "shed"])
async def test_a_drop_costs_the_same_at_any_queue_length(op):
    """Five objects of group 0 dropped ahead of 10 or 10,000 kept: the
    same items are read."""
    touched = {}
    for kept in (10, 10_000):
        lane = _lane(max_bytes=(kept + 3) * _COST)
        behind = (_groups(1, kept) if op != "shed"
                  else [_obj(1, o) for o in range(kept)])
        _queue(lane, [_obj(0, o) for o in range(5)] + [_END_GROUP] + behind)
        lane.items = _Touches(lane.items)
        if op == "skip":
            lane._skip(0)
        elif op == "resume":
            lane.resume(0)
        else:
            # Over the bound, within it once group 0 is shed.
            lane.offer(_obj(1, kept))
            assert lane.sheds == 1 and lane.floor == 1
        touched[kept] = lane.items.n
        assert lane.objects == len(lane.items) - 1 - (op == "shed")
        lane.stop()
    assert touched[10] == touched[10_000] <= 16, touched


async def test_counters_stay_exact_for_in_order_drops():
    lane = _lane()
    items = []
    for gid in range(6):
        items += [_obj(gid, o, live=gid > 1) for o in range(1 + gid)]
        items += [(gid, 0, True, None, None, None, None, None, None, True),
                  _END_GROUP]
    for item in items:
        if item[0].__class__ is str:
            lane._put(item)
        else:
            lane.offer(item)
    assert (lane.objects, lane.bytes, lane.replay_bytes) == _held(items)
    lane._skip(3)
    dropped = [it for it in items
               if it[0].__class__ is not str and it[0] <= 3 and it[1]]
    assert [it for it in lane.items if it[0].__class__ is not str] == [
        it for it in items if it[0].__class__ is not str and it[0] > 3]
    assert list(lane.items).count(_END_GROUP) == 6
    assert (lane.objects, lane.bytes, lane.replay_bytes) == _held(lane.items)
    assert (lane.shed, lane.shed_bytes, lane.dropped_payload) == (
        len(dropped), sum(it[1] for it in dropped),
        sum(len(it[5]) for it in dropped))
    lane.stop()


async def test_an_object_left_below_the_floor_is_never_sent():
    """Group 0 objects behind a group 1 object stay queued and counted
    until the lane reaches them: discarded, counted as shed, uncounted
    once. The front object stops the drop, however many are behind."""
    lane = _lane()
    late = [_obj(0, o) for o in range(1, 5_001)]
    marker = (0, 0, True, None, None, None, None, None, None, True)
    _queue(lane, [_obj(0, 0), _obj(1, 0), *late, marker, _obj(1, 1)])
    lane.items = _Touches(lane.items)
    lane._skip(0)
    assert lane.items.n <= 4
    # Conservatively high until discarded.
    assert lane.objects == 5_002 and lane.shed == 1
    await _settle()
    assert [it[:1] + it[4:5] for it in lane.writer.sent] == [(1, 0), (1, 1)]
    assert _counts(lane) == (0, 0, 0, 5_001, 5_001 * _COST,
                             5_001 * _COST)
    assert lane.done == 5_003
    lane.stop()


async def test_a_gated_lane_discards_without_counting_a_shed():
    lane = _lane()
    lane.floor = lane._discard_below = 1
    _queue(lane, [_obj(0, 1)])
    lane.gate = False
    await _settle()
    assert lane.writer.sent == [] and lane.objects == lane.bytes == 0
    assert lane.shed == 0 and lane.floor == 1
    lane.stop()


def _old_drop_below(lane, floor, count=True):
    """SendLane._drop_below as a full pass over the queue."""
    kept = deque()
    for item in lane.items:
        if item[0].__class__ is str or item[0] >= floor:
            kept.append(item)
            continue
        lane._uncount(item)
        if count and item[1]:
            lane.shed += 1
            lane.shed_bytes += item[1]
            lane.dropped_payload += len(item[5] or b"")
    lane.items = kept


def _old_resume(lane, group_id, rejoin=False):
    kept = deque()
    for item in lane.items:
        gid = item[0]
        if gid.__class__ is not str:
            if gid > group_id:
                kept.append(item)
            else:
                lane._uncount(item)
        elif gid != "RESET_GROUP" or (item[1] or 0) > group_id:
            kept.append(item)
    lane.items = kept
    lane.writer.reset_group()
    if not rejoin or lane._lost == group_id:
        floor = group_id + 1
        if lane.floor is None or floor > lane.floor:
            lane.floor = floor
            _old_drop_below(lane, floor, False)
    elif lane.floor == group_id + 1:
        lane.floor = group_id


def _in_order(rng):
    """A queue whose groups ascend, control items among the objects."""
    items = [("RESET_GROUP", None)] if rng.random() < 0.3 else []
    for gid in range(rng.randrange(1, 6), rng.randrange(6, 12)):
        for oid in range(rng.randrange(0, 5)):
            items.append(_obj(gid, oid, live=rng.random() < 0.7,
                              cost=rng.choice((0, _COST, 3 * _COST))))
            if rng.random() < 0.15:
                items.append(rng.choice((_CUT, _CLOSE, ("FINAL", 0, "x"),
                                         ("RESET_GROUP", gid))))
        if rng.random() < 0.6:
            items.append(_END_GROUP)
    return items


@pytest.mark.parametrize("seed", range(40))
async def test_in_order_drops_match_a_full_pass(seed):
    """For queues in group order, skip and resume leave what a full pass
    over the queue left, counters included."""
    rng = random.Random(seed)
    items = _in_order(rng)
    for op in ("skip", "skip-uncounted", "resume", "rejoin", "lost-rejoin"):
        gid = rng.randrange(0, 13)
        new, old = _lane(), _lane()
        for lane in (new, old):
            _queue(lane, items)
            lane.floor = rng.choice((None, gid, gid + 1)) if (
                op.endswith("rejoin")) else None
            lane._lost = gid if op == "lost-rejoin" else None
        old.floor = new.floor
        if op.startswith("skip"):
            new._skip(gid, count=op == "skip")
            floor = gid + 1
            old.floor = floor
            _old_drop_below(old, floor, op == "skip")
        else:
            new.resume(gid, rejoin=op != "resume")
            _old_resume(old, gid, rejoin=op != "resume")
        assert list(new.items) == list(old.items), (op, gid)
        assert (_counts(new), new.floor) == (_counts(old), old.floor), op
        new.stop()
        old.stop()


def test_a_relay_lane_dates_its_backlog_past_objects_left_below_its_floor():
    from aiomoqt.tools import moq_interop_relay as relay
    lane = object.__new__(relay._RelayLane)
    lane.tx_bytes = 0
    lane._discard_below = 6
    lane.items = deque([
        relay._item(6, False, 0, 0, b"r", None, 128, None, None, born=2.0),
        relay._item(5, True, 0, 59, b"x", None, 128, None, None, born=1.0),
        relay._item(6, True, 0, 1, b"y", None, 128, None, None, born=3.0)])
    assert lane._oldest_born() == 3.0


def _old_in_step(lane, group_id):
    """SendLane.in_step() as a scan of the queue."""
    floor = lane.floor
    return (not lane.busy and not lane.bound
            and (floor is None or floor <= group_id)
            and not (lane.items and any(
                it[0].__class__ is str or it[0] >= group_id or not it[2]
                for it in lane.items))
            and not (lane._cold_until
                     and lane._cold_until > time.monotonic()))


async def test_in_step_costs_the_same_at_any_queue_length():
    for kept in (10, 10_000):
        lane = _lane()
        for item in _groups(0, kept):
            lane.offer(item)
        lane.bound = 0
        lane.items = _Touches(lane.items)
        newest = (kept - 1) // _GROUP
        assert lane.in_step(newest + 1) and not lane.in_step(newest)
        assert lane.items.n == 0, (kept, lane.items.n)
        lane.stop()


@pytest.mark.parametrize("seed", range(40))
async def test_in_step_matches_a_scan_of_the_queue(seed):
    """Queues in group order with control items and replays, as queued
    and as the lane sends them; then drained."""
    rng = random.Random(seed)
    lane = _lane()
    lane.writer.send = lambda item, end=None: asyncio.sleep(0)
    for item in _in_order(rng):
        if item[0].__class__ is str:
            lane._put(item)
        elif item[1]:
            lane.offer(item)
    lane.bound = 0
    for _ in range(30):
        for gid in range(14):
            assert lane.in_step(gid) == _old_in_step(lane, gid), (
                gid, list(lane.items))
        await asyncio.sleep(0)
    await _settle(200)
    assert lane._controls == sum(1 for it in lane.items
                                 if it[0].__class__ is str)
    for gid in range(14):
        assert lane.in_step(gid) == _old_in_step(lane, gid)
    lane.stop()


async def test_control_items_hold_in_step_until_sent():
    lane = _lane()
    lane.bound = 0
    for queue in (lane.end_group, lambda: lane.reset_group(1),
                  lane.close_streams, lambda: lane.end_track((1, 0))):
        queue()
        assert lane._controls == 1 and not lane.in_step(5)
        await _settle()
        assert lane._controls == 0 and lane.in_step(5)
    lane.stop()
