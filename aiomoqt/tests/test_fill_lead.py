"""The start of an open group ahead of live (aiomoqt.delivery.FillLead):
which fills and joining FETCHes lead, for how long, and what the transport is
told. No I/O."""
import asyncio
import time
from types import SimpleNamespace

import pytest

from aiomoqt import delivery
from aiomoqt.delivery import FillLead, SendLane, starts_open_group
from aiomoqt.protocol import _MOQTSessionMixin
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.track import PublishedTrack
from aiomoqt.types import GroupOrder

_ASC, _DESC = int(GroupOrder.ASCENDING), int(GroupOrder.DESCENDING)


@pytest.mark.parametrize("kw, leads", [
    ({}, True),
    ({"start": (3, 0)}, False),
    ({"start": (3, 0), "order": _DESC}, True),
    ({"order": _DESC}, True),
    ({"sub_order": _DESC}, False),
    ({"sub_order": 0}, True),
    ({"largest": (6, 0)}, False),                  # no longer open
    ({"largest": None}, False),
    ({"start": (0, 0), "end": (0, 5), "largest": (0, 5)}, False),
])
def test_only_the_open_group_s_start(kw, leads):
    args = dict(order=_ASC, sub_order=None, start=(5, 0), end=(5, 9),
                largest=(5, 9))
    assert starts_open_group(**{**args, **kw}) is leads


class _Session(_MOQTSessionMixin):
    """Records the stream's chain and band; `refuse`: how many posts the
    transport does not take."""
    stream_scheduling = "chain"

    def __init__(self):
        self.chain, self.prio, self.posts = None, None, 0
        self.refuse, self.queued = 0, 1000
        self._quic = SimpleNamespace(tx_data_ring_used=lambda _s: self.queued)

    def _post(self):
        self.posts += 1
        if self.refuse:
            self.refuse -= 1
            return False
        return True

    def set_stream_chain(self, _sid, chain, order):
        ok = self._post()
        if ok:
            self.chain = (chain, order)
        return ok

    def set_stream_priority(self, _sid, band):
        ok = self._post()
        if ok:
            self.prio = band
        return ok


def _lead(s, *, fetch=False, wait_s=0.2, **kw):
    """A fill's lead, or with `fetch` a joining FETCH's, opened. `s.full` is
    how full the live lane is."""
    s.full = 0.0
    lead = FillLead(s, 8, 5, lambda: 30, (lambda: 40) if fetch else None,
                    wait_s=wait_s, full=lambda: s.full, **kw)
    lead.open(44)
    return lead


@pytest.mark.parametrize("fetch, band", [(False, 30), (True, 40)])
async def test_it_leads_for_half_the_wait(fetch, band):
    s = _Session()
    lead = _lead(s, fetch=fetch)
    assert (s.chain, s.prio) == ((8, 4), 30)
    await asyncio.sleep(0.05)
    assert lead.leading
    await asyncio.sleep(0.1)
    assert not lead.leading and (s.chain, s.prio) == ((0, 0), band)
    assert lead.closed and lead._timer is None


@pytest.mark.parametrize("wait", [None, 0.0, 60.0])
async def test_no_wait_or_a_long_one_is_cut(monkeypatch, wait):
    monkeypatch.setattr(delivery, "FILL_LEAD_S", 0.05)
    lead = _lead(_Session(), wait_s=wait)
    await asyncio.sleep(0.12)
    assert not lead.leading
    lead.close()


async def _settle(n=2):
    await asyncio.sleep(n * delivery.FILL_LEAD_CHECK_S + 0.015)


async def test_live_held_for_it_ends_the_lead():
    s = _Session()
    lead = _lead(s, wait_s=60)
    s.full = 0.2
    await _settle()
    assert lead.leading
    s.full = 0.3
    await _settle()
    assert not lead.leading and s.chain == (0, 0)
    lead.close()


async def test_older_groups_wait_until_the_open_one_is_sent():
    s = _Session()
    lead = _lead(s, wait_s=10)
    task = asyncio.ensure_future(lead.sent())
    await asyncio.sleep(0.03)
    assert not task.done() and lead.leading
    s.queued = 0
    await asyncio.wait_for(task, 1)
    assert not lead.leading and s.chain == (0, 0)
    lead.close()


async def test_the_limit_also_ends_that_wait():
    lead = _lead(_Session(), wait_s=0.1)
    await asyncio.wait_for(lead.sent(), 1)
    assert not lead.leading
    lead.close()


async def test_what_is_still_queued_keeps_its_place():
    s = _Session()
    lead = _lead(s, wait_s=60)
    lead.served()
    await _settle()
    assert lead.leading and s.chain == (8, 4)
    s.queued = 0
    await _settle()
    assert lead.closed and s.chain == (8, 4) and lead._timer is None


@pytest.mark.parametrize("end", ["served", "close"])
async def test_a_finished_stream_is_not_named_again(end):
    """Not at the limit, nor when the bands move."""
    s = _Session()
    lead = _lead(s)
    s.queued, posts = 0, s.posts
    getattr(lead, end)()
    assert lead.closed and not lead.leading
    lead.moved(128)
    lead.end()
    await asyncio.sleep(0.15)
    assert s.posts == posts


@pytest.mark.parametrize("refuse", [1, 2, 5, 9])
@pytest.mark.parametrize("fetch", [False, True])
async def test_a_full_transport_queue_is_tried_again(fetch, refuse):
    s = _Session()
    lead = _lead(s, fetch=fetch)
    s.refuse = refuse
    lead.end()
    async with asyncio.timeout(2):
        while not lead._placed:
            await asyncio.sleep(0.005)
    assert (s.chain, s.prio) == ((0, 0), 40 if fetch else 30)
    lead.close()


async def test_a_transport_that_takes_nothing_is_not_asked_forever(
        monkeypatch):
    monkeypatch.setattr(delivery, "FILL_LEAD_CHECK_S", 0.0001)
    s = _Session()
    s.refuse = 10 ** 6
    lead = _lead(s, wait_s=60)
    async with asyncio.timeout(5):
        while not lead.closed:
            await asyncio.sleep(0.001)
    assert s.posts <= FillLead.RETRIES + 1


async def test_it_moves_with_its_subscription_while_it_leads():
    s = _Session()
    band = [30]
    lead = FillLead(s, 8, 5, lambda: band[0], wait_s=60)
    lead.open(44)
    band[0] = 20
    lead.moved(10)
    assert lead.leading and (s.chain, s.prio) == ((8, 4), 20)
    lead.end()
    band[0], posts = 24, s.posts
    lead.moved(10)
    assert lead.closed and (s.chain, s.prio) == ((0, 0), 20)
    assert s.posts == posts


async def test_one_of_its_own_priority_stops_leading_when_they_part():
    s = _Session()
    lead = _lead(s, fetch=True, wait_s=60, priority=128)
    lead.moved(128)
    assert lead.leading
    lead.moved(10)
    assert not lead.leading and (s.chain, s.prio) == ((0, 0), 40)


class _Writer:
    session = None

    def tx_queued(self, _floor):
        return 300


async def test_how_full_a_lane_is():
    lane = SendLane(_Writer(), max_bytes=1000)
    lane.bytes = 200
    assert lane.full() == 0.5
    lane.bound = 0
    assert lane.full() == 0.0
    lane.stop()


@pytest.mark.parametrize("bound, deadline, age, full", [
    (0, 5.0, 2.0, 0.4), (1000, 5.0, 2.0, 0.5), (1000, 5.0, 4.0, 0.8),
    (1000, None, 4.0, 0.5), (0, 5.0, None, 0.0)])
def test_how_full_a_relay_lane_is(bound, deadline, age, full):
    lane = object.__new__(relay._RelayLane)
    vars(lane).update(
        bound=bound, _deadline=deadline, bytes=200, tx_bytes=300, floor=None,
        _oldest=None if age is None else time.monotonic() - age,
        _probe=lambda _f: None)
    assert lane.full() == pytest.approx(full, abs=0.01)


def _relay_side(s):
    d = SimpleNamespace(session=s, alias=7, priority=128, group_order=None,
                        lead=None, lane=None, timeout=None)
    track = SimpleNamespace(live_wait_s=lambda _d: 5.0,
                            delivery_timeout_s=lambda _d: d.timeout)

    def ask(prio=None, order=_ASC, start=(5, 0)):
        return relay._fill_lead(track, d, 128, prio, order, start, (5, 9),
                                (5, 9))
    return d, ask


def _publisher_side(s):
    track = PublishedTrack(s, "ns", "t")
    track._largest = (5, 9)
    d = track._subs[0]
    d.track_alias = 7

    def ask(prio=None, order=_ASC, start=(5, 0)):
        return track._fill_lead(s, d, prio, order, start, (5, 9))
    return d, ask


_SIDES = pytest.mark.parametrize("side", [_relay_side, _publisher_side])


@_SIDES
def test_which_requests_get_one(side):
    for kw, leads in (({}, True), ({"prio": 128}, True),
                      ({"prio": 127}, False), ({"prio": 129}, False),
                      ({"start": (4, 0)}, False),
                      ({"start": (4, 0), "order": _DESC}, True)):
        d, ask = side(_Session())
        lead = ask(**kw)
        assert (lead is not None) is leads, kw
        assert d.lead is lead
        if leads:
            assert (lead._chain, lead.group) == (8, 5)
            assert ask() is None            # once per join


@_SIDES
def test_none_without_a_chain(side):
    s = _Session()
    s.stream_scheduling = "rr"
    _d, ask = side(s)
    assert ask() is None


def test_none_from_a_relay_under_a_delivery_timeout():
    d, ask = _relay_side(_Session())
    d.timeout = 0.5
    assert ask() is None
    d.timeout = None
    assert ask() is not None


@pytest.mark.parametrize("kind", ["object_timeout", "subgroup_timeout"])
def test_none_from_a_publisher_with_a_delivery_timeout(kind):
    d, ask = _publisher_side(_Session())
    setattr(d, kind, 500)
    assert ask() is None
    setattr(d, kind, 0)
    assert ask() is not None


def test_a_publisher_s_peer_that_joins_anew_may_lead_again():
    d, ask = _publisher_side(_Session())
    first = ask()
    d.joins()
    assert not first.leading and d.lead is None
    assert ask() is not None
