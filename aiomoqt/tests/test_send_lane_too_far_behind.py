"""SendLane with no delivery timeout (§5.2): where it would shed or expire,
it drops nothing and calls on_too_far_behind once. Off by default."""
import asyncio
import contextlib
import logging
import re
import time
from types import SimpleNamespace

from aiomoqt.delivery import FanoutDelivery, SendLane, StreamMapping

_COST = 1000


class _Writer:
    """Sends while `gate` is set; records what it was given."""

    def __init__(self):
        self.session = SimpleNamespace(peer_address=("peer", 1))
        self.track_alias = 7
        self.mapping = StreamMapping.PER_GROUP
        self.gate = asyncio.Event()
        self.sent, self.cuts, self.expired = [], [], []

    async def send(self, item):
        await self.gate.wait()
        self.sent.append(item[:1] + item[4:5])
        return True

    def tx_queued(self, _floor=None):
        return 0

    def reset_below(self, floor, *_code):
        self.cuts.append(floor)

    def expire(self, gid, *_start):
        self.expired.append(gid)
        return True


def _item(gid, oid, age=0.0):
    return (gid, _COST, True, time.monotonic() - age, oid, b"", None, oid == 0)


async def _settle(n=10):
    for _ in range(n):
        await asyncio.sleep(0)


@contextlib.asynccontextmanager
async def _lane(drops=None):
    lane = SendLane(_Writer(), max_bytes=3 * _COST, name="t")
    if drops is not None:
        lane.may_drop = lane.may_expire = drops
    lane.calls = []
    lane.on_too_far_behind = lane.calls.append
    try:
        yield lane
    finally:
        lane.stop()
        await _settle()


def _fill(lane, groups=3, objects=3):
    """Offer past the bound to a writer that sends nothing."""
    return [lane.offer(_item(g, o))
            for g in range(groups) for o in range(objects)]


async def test_by_default_it_sheds():
    async with _lane() as lane:
        _fill(lane)
        await _settle()
        assert lane.sheds and lane.shed and not lane.calls and not lane.final


async def test_past_the_bound_it_drops_nothing_and_calls_once(caplog):
    caplog.set_level(logging.WARNING, logger="aiomoqt")
    async with _lane(drops=False) as lane:
        await _settle()
        taken = _fill(lane)
        # Three objects fill the bound; the one past it is kept, the rest refused.
        assert taken == [True] * 4 + [False] * 5
        # Not from within offer(): the source may be going through its lanes.
        assert not lane.calls
        await _settle()
        assert lane.calls == [lane]
        assert lane.shed == lane.sheds == lane.expired == 0
        assert not lane.writer.cuts
        # Not stopped by its owner, it still sends what it took.
        lane.writer.gate.set()
        await _settle()
        assert lane.writer.sent == [(0, 0), (0, 1), (0, 2), (1, 0)]
        assert lane.calls == [lane]
        (line,) = [r.getMessage() for r in caplog.records]
        assert "over its 3000-byte send lane, no delivery timeout" in line, line


async def test_a_late_object_is_sent_and_calls_once(caplog):
    caplog.set_level(logging.WARNING, logger="aiomoqt")
    async with _lane(drops=False) as lane:
        lane.deadline = 1.0
        lane.writer.gate.set()
        for oid in range(3):
            lane.offer(_item(0, oid, age=2.0))
        await _settle()
        assert lane.calls == [lane]
        assert lane.writer.sent == [(0, 0), (0, 1), (0, 2)]
        assert lane.expired == lane.shed == 0 and not lane.writer.expired
        (line,) = [r.getMessage() for r in caplog.records]
        assert re.search(r"queue age 2\d\d\d ms \(limit 1000 ms\), 2000 bytes held",
                         line), line


async def test_it_may_expire_but_not_shed():
    async with _lane() as lane:
        lane.may_drop = False
        lane.deadline = 1.0
        lane.offer(_item(0, 0, age=2.0))
        await _settle()
        assert lane.writer.expired == [0] and not lane.calls
        # By bytes it still may not.
        for gid in range(1, 6):
            lane.offer(_item(gid, 0))
        await _settle()
        assert lane.calls == [lane] and lane.sheds == 0


async def test_the_owner_stops_it_from_the_call():
    async with _lane(drops=False) as lane:
        lane.on_too_far_behind = lambda ln: (lane.calls.append(ln), ln.stop())
        _fill(lane)
        await _settle()
        assert lane.calls == [lane] and lane.stopped and lane.task.done()
        assert not lane.offer(_item(9, 0))
        assert not lane.writer.sent


async def test_a_publishers_lanes_shed():
    fanout = FanoutDelivery()
    lane = fanout.add(_Writer())
    assert lane.may_drop and lane.may_expire
    assert lane.on_too_far_behind is None
    lane.stop()
    await _settle()
