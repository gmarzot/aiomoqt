"""Where a fill's or joining FETCH's data stream goes among its
subscription's live streams (aiomoqt.delivery.FillPlace), by d22 §5.1.2
rules 3 and 4, and what the transport is told. No I/O."""
import asyncio
import time
from functools import partial
from types import SimpleNamespace

import pytest

from aiomoqt.context import profile_for
from aiomoqt.delivery import (DEFAULT_GROUP_ORDER_PROPERTY, FILL_BEHIND,
                              FillPlace, FillStreams, live_rank)
from aiomoqt.messages import FetchHeader
from aiomoqt.messages.data import FETCH_FLAGS_END_UNKNOWN, FetchObject
from aiomoqt.protocol import _MOQTSessionMixin
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.track import PublishedTrack
from aiomoqt.types import GroupOrder, StreamResetCode

_ASC, _DESC = int(GroupOrder.ASCENDING), int(GroupOrder.DESCENDING)


def _first(order, sub_order, fill_group, live_group):
    """Rules 3 and 4: the fill's object of `fill_group` goes before live's
    of `live_group`."""
    if fill_group == live_group:
        return True                                     # rule 4
    sub = int(sub_order or _ASC)
    if order != sub:
        return False                                    # rule 3, 2nd part
    return (fill_group < live_group) is (sub == _ASC)   # rule 3


@pytest.mark.parametrize("sub_order", [None, _ASC, _DESC])
@pytest.mark.parametrize("order", [_ASC, _DESC])
@pytest.mark.parametrize("start, end, largest", [
    ((3, 0), (5, 9), (5, 9)), ((5, 0), (5, 9), (5, 9)),
    ((0, 0), (0, 4), (0, 4)), ((0, 0), (2, 4), (2, 4)),
    ((3, 0), (5, 9), (7, 2))])
def test_ranks_follow_rules_3_and_4(order, sub_order, start, end, largest):
    """Live sends the open group on. Not checked: the open group's fill
    objects against live's of the next groups. They keep their place ahead
    of them, where under an ascending subscription rules 3 and 4 form a
    cycle, and under a descending one rule 3 puts them after: the chain
    sends live groups in ascending order whatever the subscription's."""
    place = FillPlace(9, order, sub_order, start, end, largest)
    for g in range(start[0], end[0] + 1):
        for live in range(largest[0], largest[0] + 3):
            if g == largest[0] < live:
                continue
            ahead = place.rank(g) < live_rank(live)
            assert ahead is _first(order, sub_order, g, live), (g, live)


def test_ranks_sit_between_live_groups():
    place = FillPlace(9, _DESC, _ASC, (3, 0), (5, 9), (5, 9))
    assert live_rank(4) < place.rank(5) < live_rank(5)
    assert place.rank(4) == place.rank(3) == FILL_BEHIND
    assert FillPlace(9, _ASC, None, (0, 0), (0, 4), (0, 4)).rank(0) == 0
    assert FillPlace(9, _DESC, None, (3, 0), (5, 9)).rank(5) == FILL_BEHIND


class _Session(_MOQTSessionMixin):
    """Logs ('obj', group) as serve_fetch takes each object and ('chain',
    rank) for each post the transport takes; `refuse` posts it does not.
    `queued`: what it still holds of the stream."""
    stream_scheduling = "chain"
    _close_err = None

    def __init__(self, draft=22):
        self._profile = profile_for(draft)
        self.log, self.refuse, self.queued, self.posts = [], 0, 0, 0
        self.prio = None
        self.drained = asyncio.Event()
        self.armed = 0
        self._quic = SimpleNamespace(
            tx_data_ring_used=lambda _sid: self.queued,
            get_tx_data_drain_event=lambda _sid: self.drained,
            set_tx_data_drain_pending=self._arm,
            clear_tx_data_drain_pending=lambda _sid: None)

    def _arm(self, _sid):
        self.armed += 1

    async def open_uni_stream(self, *_a, **_kw):
        return 3

    async def stream_write_drain(self, *_a, **_kw):
        await asyncio.sleep(0)

    def stream_fin(self, _sid):
        pass

    def stream_reset(self, _sid, _code, **_kw):
        pass

    def set_stream_priority(self, _sid, band):
        self.prio = band
        return True

    def set_stream_chain(self, _sid, chain, rank):
        self.posts += 1
        if self.refuse:
            self.refuse -= 1
            return False
        self.log.append(("chain", chain, rank))
        return True

    def objects(self, *groups, marker=None):
        for k, g in enumerate(groups):
            self.log.append(("obj", g))
            yield FetchObject(group_id=g, subgroup_id=0, object_id=k,
                              publisher_priority=128, payload=b"x")
        if marker is not None:
            self.log.append(("marker", marker))
            yield FetchObject(group_id=marker, object_id=0,
                              end_of_range=FETCH_FLAGS_END_UNKNOWN)


async def _serve(s, place, *groups, **kw):
    order = _DESC if list(groups) != sorted(groups) else _ASC
    place.session = s
    if place.sub_band is None:
        place.sub_band = lambda: 50
    return await s.serve_fetch(1, s.objects(*groups, **kw), place=place,
                               group_order=order)


async def test_the_band_is_read_once_the_stream_is_open():
    s = _Session()
    place = FillPlace(9, _ASC, None, (5, 0), (5, 9), (5, 9))
    place.sub_band = lambda: 60 if place.stream_id == 3 else 50
    await _serve(s, place, 5)
    assert s.prio == 60


async def test_ascending_under_ascending_is_ranked_once():
    s = _Session()
    await _serve(s, FillPlace(9, _ASC, _ASC, (3, 0), (5, 9), (5, 9)),
                 3, 3, 4, 5, 5, marker=5)
    assert s.log == [("obj", 3), ("chain", 9, 6), ("obj", 3), ("obj", 4),
                     ("obj", 5), ("obj", 5), ("marker", 5)]


async def test_the_open_group_then_behind_live():
    """Descending: the older groups wait for the open one to be sent."""
    s = _Session()
    s.queued = 500
    task = asyncio.ensure_future(_serve(
        s, FillPlace(9, _DESC, _ASC, (3, 0), (5, 9), (5, 9)), 5, 5, 4, 3))
    for _ in range(20):
        await asyncio.sleep(0)
    assert s.log == [("obj", 5), ("chain", 9, 10), ("obj", 5), ("obj", 4)]
    assert not task.done() and s.armed
    s.queued = 0
    s.drained.set()
    await asyncio.wait_for(task, 1)
    assert s.log[4:] == [("chain", 9, FILL_BEHIND), ("obj", 3)]


async def test_behind_live_then_the_open_group():
    """Ascending under a descending subscription: the older groups stay
    behind live until sent."""
    s = _Session()
    s.queued = 500
    task = asyncio.ensure_future(_serve(
        s, FillPlace(9, _ASC, _DESC, (3, 0), (5, 9), (5, 9)), 3, 4, 5, 5))
    for _ in range(20):
        await asyncio.sleep(0)
    assert s.log == [("obj", 3), ("chain", 9, FILL_BEHIND), ("obj", 4),
                     ("obj", 5)]
    s.queued = 0
    s.drained.set()
    await asyncio.wait_for(task, 1)
    assert s.log[4:] == [("chain", 9, 10), ("obj", 5)]


async def test_no_chain_no_wait():
    s = _Session()
    s.queued = 500
    await asyncio.wait_for(_serve(
        s, FillPlace(0, _DESC, None, (3, 0), (5, 9), (5, 9)), 5, 4, 3), 1)
    assert s.posts == 0 and not s.armed


@pytest.mark.parametrize("refuse", [1, 3])
async def test_a_refused_post_is_tried_with_the_next_objects(refuse):
    s = _Session()
    s.refuse = refuse
    await _serve(s, FillPlace(9, _ASC, None, (5, 0), (5, 9), (5, 9)),
                 *[5] * 6)
    assert s.log.index(("chain", 9, 10)) == refuse + 1
    assert s.posts == refuse + 1


async def test_a_transport_that_takes_nothing_is_asked_a_few_times():
    s = _Session()
    s.refuse = 10 ** 6
    await _serve(s, FillPlace(9, _DESC, None, (3, 0), (5, 9), (5, 9)),
                 *[5] * 20, *[4] * 20)
    assert s.posts == 2 * s.PLACE_TRIES


async def test_one_out_of_the_chain_stays_out():
    s = _Session()
    s.queued = 500
    place = FillPlace(9, _DESC, None, (3, 0), (5, 9), (5, 9))
    place.own_band = lambda _p: 70
    task = asyncio.ensure_future(_serve(s, place, 5, 4))
    for _ in range(20):
        await asyncio.sleep(0)
    place.leave()
    place.leave()
    s.queued = 0
    s.drained.set()
    await asyncio.wait_for(task, 1)
    assert s.log == [("obj", 5), ("chain", 9, 10), ("obj", 4),
                     ("chain", 0, 0)]


async def test_nothing_queued_or_no_session_is_no_wait():
    s = _Session()
    await asyncio.wait_for(s._stream_sent(3), 1)
    s.queued, s._close_err = 500, (0, "gone")
    await asyncio.wait_for(s._stream_sent(3), 1)
    assert not s.armed


def _relay_track(order=None):
    track = object.__new__(relay._RelayedTrack)
    track._bands, track._streams = {}, {}
    track.properties = ({} if order is None
                        else {DEFAULT_GROUP_ORDER_PROPERTY: order})
    return track


def _relay_side(s, default=None):
    d = SimpleNamespace(session=s, alias=7, priority=128, group_order=None,
                        filling=FillStreams(s))
    track = _relay_track(default)

    def ask(prio=None, order=_ASC):
        return relay._fill_place(track, d, order, (5, 0), (5, 9), (5, 9),
                                 128, prio)
    return d, ask


def _publisher_side(s, default=None):
    track = PublishedTrack(s, "ns", "t")
    if default is not None:
        track.track_properties = {DEFAULT_GROUP_ORDER_PROPERTY: default}
    d = track._subs[0]
    d.track_alias = 7

    def ask(prio=None, order=_ASC):
        return track._fill_place(s, d, order, (5, 0), (5, 9), (5, 9), prio)
    return d, ask


_SIDES = pytest.mark.parametrize("side", [_relay_side, _publisher_side])


@_SIDES
@pytest.mark.parametrize("prio, placed", [
    (None, True), (128, True), (127, False), (129, False)])
def test_every_request_at_the_subscription_s_priority(side, prio, placed):
    _d, ask = side(_Session())
    for order in (_ASC, _DESC):
        place = ask(prio, order)
        assert (place is not None) is placed
        if placed:
            assert (place.chain, place.rank(5), place.prio) == (8, 10, prio)


@_SIDES
def test_without_a_chain_fills_still_move_and_fetches_keep_their_path(side):
    s = _Session()
    s.stream_scheduling = "fifo"
    _d, ask = side(s)
    assert ask().chain == 0
    assert ask(128) is None


class _Bands(_Session):
    """Bands are 100 + subscriber priority, 200 + it for FETCHes; FETCH 4
    is on stream 11 until `sending` is false."""

    def __init__(self):
        super().__init__()
        self.sending = True
        self.bands = []

    def band_table(self, sub=128, _disc=None, *, fetch=False):
        return bytes([(200 if fetch else 100) + sub % 50] * 256)

    def set_stream_priority(self, sid, band):
        self.bands.append((sid, band))
        return True

    def _fetch_stream_sending(self, request_id):
        return 11 if self.sending and request_id == 4 else None


class _Hashable(SimpleNamespace):
    __hash__ = object.__hash__


def _relay_sub(s):
    d = _Hashable(session=s, alias=7, priority=128, group_order=None,
                  filling=FillStreams(s))
    track = _relay_track()

    def keep(prio, holder=None):
        place = relay._fill_place(track, d, _ASC, (5, 0), (5, 9), (5, 9),
                                  128, prio, holder)
        d.filling.keep(4, place)
        return place
    return SimpleNamespace(
        d=d, keep=keep, update=partial(track.set_priority, d),
        hold=partial(track._hold_priority, d),
        end=partial(track._hold_priority, d, release=True))


def _publisher_sub(s):
    track = PublishedTrack(s, "ns", "t")
    sub = track._subs[0]
    sub.track_alias = 7
    sub.priorities[1] = 128

    def keep(prio, holder=None):
        place = track._fill_place(s, sub, _ASC, (5, 0), (5, 9), (5, 9), prio,
                                  holder)
        sub.filling.keep(4, place)
        return place
    return SimpleNamespace(
        d=sub, keep=keep, update=partial(track._set_priority, sub, 1),
        hold=partial(track._hold_priority, sub),
        end=partial(track._hold_priority, sub, release=True))


_SUBS = pytest.mark.parametrize("side", [_relay_sub, _publisher_sub])


@_SUBS
def test_a_fill_moves_with_its_subscription_while_sent(side):
    s = _Bands()
    t = side(s)
    d, keep, update = t.d, t.keep, t.update
    place = keep(None)
    update(10)
    assert s.bands == [] and d.filling       # its stream is not open yet
    place.stream_id = 11
    assert place.band() == 110
    update(20)
    assert s.bands[-1] == (11, 120) and place.chain == 8
    s.sending, n = False, len(s.bands)
    update(30)
    assert not d.filling and (11, 130) not in s.bands[n:]


@_SUBS
def test_a_joining_fetch_leaves_live_when_their_priorities_part(side):
    """For good, and it keeps moving with the bands."""
    s = _Bands()
    t = side(s)
    d, keep, update = t.d, t.keep, t.update
    place = keep(128)
    place.stream_id = 11
    update(10)
    assert (s.bands[-1], s.log, place.chain) == ((11, 128 % 50 + 200),
                                                 [("chain", 0, 0)], 0)
    update(128)
    assert s.log == [("chain", 0, 0)] and s.bands[-1] == (11, 228)
    assert d.filling


@_SUBS
def test_one_that_parts_before_its_stream_opens_never_joins(side):
    s = _Bands()
    t = side(s)
    place = t.keep(128)
    t.update(10)
    assert (place.chain, place.own, place.band()) == (0, True, 228)


class _Real(_Session):
    """The session's own band tables; FETCH 4 is on stream 11 while
    `sending`."""

    def __init__(self):
        super().__init__()
        self.sending = True
        self.moved = []

    def set_stream_priority(self, sid, band):
        self.moved.append((sid, band))
        return True

    def _fetch_stream_sending(self, request_id):
        return 11 if self.sending and request_id == 4 else None


_FETCH = ("fetch", 4)


@_SUBS
def test_a_joining_fetch_that_leaves_holds_a_fetch_band_of_its_own(side):
    """Subscriptions at 128 and 200, a joining FETCH at 128 of the first;
    the first moves to 10. The FETCH's band is a FETCH's, after both
    subscriptions' slices, until it is served."""
    s = _Real()
    t = side(s)
    t.hold()
    s.hold_subscriber_priority("other", 200)
    place = t.keep(128, _FETCH)
    place.stream_id = 11
    t.update(10)
    assert place.own and place.held and place.chain == 0
    assert s._prio_holders[_FETCH][0] == (True, 128)
    assert len(s._prio_ranks) == 3
    band = place.band()
    assert band > max(s.band_table(200)) and band > max(s.band_table(10))
    assert s.moved[-1] == (11, band)
    place.served()
    assert _FETCH not in s._prio_holders and len(s._prio_ranks) == 2


@_SUBS
def test_a_joining_fetch_outliving_its_subscription_keeps_moving(side):
    s = _Real()
    t = side(s)
    t.hold()
    place = t.keep(128, _FETCH)
    place.stream_id = 11
    t.end()
    assert place.own and place.held and place.chain == 0 and not t.d.filling
    assert s.log == [("chain", 0, 0)]
    n = len(s.moved)
    s.hold_subscriber_priority("other", 5)
    assert s.moved[n:] and s.moved[-1] == (11, place.band())
    assert place.band() > max(s.band_table(5))


@_SUBS
def test_a_fill_ends_with_its_subscription(side):
    s = _Real()
    t = side(s)
    t.hold()
    place = t.keep(None)
    place.stream_id = 11
    t.end()
    assert not place.own and not place.held and not t.d.filling


class _Sent(_Session):
    """FETCH `rid` is on stream `rid` while in `sending`."""

    def __init__(self):
        super().__init__()
        self.sending = set()

    def _fetch_stream_sending(self, request_id):
        return request_id if request_id in self.sending else None


def _opened(fills, rid):
    place = FillPlace(9, _ASC, None, (5, 0), (5, 9), (5, 9))
    place.stream_id = rid
    fills.keep(rid, place)
    return place


def test_places_go_once_sent_and_never_before():
    s = _Sent()
    fills = FillStreams(s)
    s.sending = set(range(100))
    for rid in range(100):
        _opened(fills, rid)
    assert len(fills) == 100
    s.sending = set(range(50, 100))
    _opened(fills, 100)
    assert len(fills) == 51 and 0 not in fills and 99 in fills
    waiting = FillPlace(9, _ASC, None, (5, 0), (5, 9), (5, 9))
    fills.keep(200, waiting)
    s.sending = set()
    _opened(fills, 101)
    assert 200 in fills and 100 not in fills
    waiting.done = True
    _opened(fills, 102)
    assert 200 not in fills
    fills.keep(103, None)
    assert 103 not in fills


@pytest.mark.parametrize("default", [None, 0, _ASC, _DESC])
def test_an_omitted_group_order_is_the_track_s_default(default):
    place = FillPlace(9, _ASC, default, (3, 0), (5, 9), (5, 9),
                      default_order=_DESC)
    assert place.first == (3 if default == _ASC else None)
    place = FillPlace(9, default, _ASC, (3, 0), (5, 9), (5, 9),
                      default_order=_DESC)
    assert place.first == (3 if default == _ASC else None)
    assert FillPlace(9, _ASC, default, (3, 0), (5, 9), (5, 9)).first == \
        (None if default == _DESC else 3)


@_SIDES
@pytest.mark.parametrize("default", [None, _ASC, _DESC])
def test_a_track_s_default_order_ranks_its_fills(side, default):
    _d, ask = side(_Session(), default)
    place = ask(None, 0)
    if default == _DESC:
        assert (place.first, place.rank(4), place.rank(5)) == \
            (None, FILL_BEHIND, 10)
    else:
        assert place.first == 5


def test_ranks_fit_the_transport_s_64_bits():
    top = (1 << 64) - 1
    assert live_rank(top) < FILL_BEHIND == top
    place = FillPlace(9, _DESC, None, (top - 1, 0), (top, 0), (top, 0))
    assert place.rank(top) < FILL_BEHIND and place.rank(top - 1) == top


class _Watched(_Session):
    """Takes `sent` bytes of stream 3 into packets; the fill on it is
    FETCH 4 while `sending`; logs ('reset', code, kept)."""

    def __init__(self, draft=22):
        super().__init__(draft)
        self.sent, self.sending = 0, True
        self._quic.tx_sent_bytes = lambda _sid: self.sent
        self._served_fetch_streams = {}

    def stream_reset(self, _sid, code, reliable_size=0):
        self.log.append(("reset", code, reliable_size))

    def _fetch_stream_sending(self, request_id):
        return 3 if self.sending and request_id == 4 else None


def _watched(s, order=_ASC, sub_order=_ASC, *, opened=True, fetch=False):
    place = FillPlace(9, order, sub_order, (3, 0), (5, 9), (5, 9),
                      fetch=fetch)
    place.session, place.watched = s, True
    place.sub_band = lambda: 50
    if opened:
        place.stream_id = 3
        s._served_fetch_streams[4] = 3
    fills = FillStreams(s)
    fills.keep(4, place)
    return fills, place


def test_live_with_room_never_moves_a_fill():
    s = _Watched()
    fills, place = _watched(s)
    assert fills.watch(100.0, None, 2.0) == 101.5
    assert fills.watch(100.0, 99.0, 2.0) == 100.5
    assert not place.yielded and s.log == []


def test_a_fill_gives_way_once_live_waited_most_of_its_budget():
    s = _Watched()
    fills, place = _watched(s)
    place.ends.extend([(110, 99.6), (120, 99.7)])
    s.sent = 105
    assert fills.watch(100.0, 98.4, 2.0) == 99.6 + 2.0
    assert place.yielded and place.budget == 2.0
    assert s.log == [("chain", 9, FILL_BEHIND)]
    assert place.rank(5) == FILL_BEHIND and place.ranked == FILL_BEHIND
    assert s.drained.is_set()


@pytest.mark.parametrize("sent, kept", [(5, 5), (110, 110), (125, 120)])
@pytest.mark.parametrize("timed, code", [
    (True, StreamResetCode.DELIVERY_TIMEOUT),
    (False, StreamResetCode.CANCELLED)])
def test_one_that_gave_way_ends_at_its_first_stale_object(sent, kept, timed,
                                                          code):
    """It keeps its header and the objects taken whole. DELIVERY_TIMEOUT
    only where the budget is the delivery timeout it inherits."""
    s = _Watched()
    fills, place = _watched(s)
    place.taken = 5
    place.ends.extend([(110, 95.0), (120, 96.0), (130, 97.5)])
    s.sent = sent
    place.give_way(2.0)
    s.log.clear()
    fills.watch(100.0, 98.0, 2.0, timed)
    assert s.log == [("reset", code, kept)]
    assert place.ended and not place.ends and 4 not in s._served_fetch_streams
    s.sending = False
    fills.watch(100.0, 98.0, 2.0, timed)
    assert not fills


def test_a_joining_fetch_never_ends_as_a_delivery_timeout():
    """A draft 18 FETCH carries no delivery timeout, its subscription's
    budget aside."""
    s = _Watched(18)
    fills, place = _watched(s, fetch=True)
    place.ends.append((110, 90.0))
    fills.watch(100.0, 98.0, 2.0, True)
    assert s.log[-1] == ("reset", StreamResetCode.CANCELLED, 0)


def test_one_whose_transport_takes_nothing_gives_way_and_ends():
    """Its stream blocked, by stream flow control say: only the header
    left, and live waits behind it."""
    s = _Watched()
    fills, place = _watched(s)
    place.taken = s.sent = 5
    place.ends.extend([(110, 99.0), (120, 99.1)])
    assert fills.watch(99.5, 99.0, 1.2) == 99.9
    assert fills.watch(99.9, 99.0, 1.2) == 100.2 and place.yielded
    assert s.log == [("chain", 9, FILL_BEHIND)]
    fills.watch(100.3, 99.0, 1.2)
    assert s.log[-1] == ("reset", StreamResetCode.CANCELLED, 5)


def test_objects_of_unknown_arrival_never_end_it():
    s = _Watched()
    fills, place = _watched(s)
    place.ends.extend([(110, None), (120, None)])
    assert fills.watch(100.0, 90.0, 2.0) is None
    assert place.yielded and not place.ended
    place.ends.append((130, 99.5))
    assert fills.watch(100.0, 90.0, 2.0) == 101.5 and not place.ended


def test_the_oldest_object_held_decides_not_only_the_next():
    """A descending fill that gave way in its open group queues older
    groups behind the rest of it."""
    s = _Watched()
    fills, place = _watched(s, _DESC)
    place.ends.extend([(110, 99.5), (120, 99.6), (130, 98.1)])
    assert fills.watch(100.0, 98.0, 2.0) == 98.1 + 2.0
    assert place.yielded and not place.ended
    fills.watch(100.0, 97.0, 2.0)
    assert not place.ended
    fills.watch(100.2, 97.0, 2.0)
    assert place.ended


async def test_a_fill_already_behind_live_never_gives_way_nor_ends():
    """A descending fill in its older groups, or an ascending one under a
    descending subscription before its open group, is behind live: it
    never held live, so a link dip does not end it."""
    for order, sub_order, groups in ((_DESC, _ASC, (5, 4, 3)),
                                     (_ASC, _DESC, (3, 4))):
        s = _Watched()
        fills, place = _watched(s, order, sub_order)
        await s.serve_fetch(4, s.objects(*groups), place=place,
                            group_order=order)
        assert place.ranked == FILL_BEHIND
        s._served_fetch_streams[4] = 3
        place.ends.extend([(110, 90.0), (120, 90.1)])
        s.log.clear()
        assert fills.watch(100.0, 90.0, 2.0) is None
        assert not place.yielded and not place.ended and s.log == []


async def test_moving_before_live_runs_the_check_again():
    """Ascending under a descending subscription: its older groups wait
    behind live, then its open group goes before it."""
    s = _Watched()
    _fills, place = _watched(s, _ASC, _DESC)
    calls = []
    place.on_ahead = lambda: calls.append(place.ranked)
    await s.serve_fetch(4, s.objects(3, 4, 5), place=place)
    assert calls == [10] and place.ahead()


def test_a_fill_out_of_live_s_order_is_left_alone():
    s = _Watched()
    fills, place = _watched(s)
    place.own_band = lambda _p: 70
    place.prio = 128
    place.leave()
    s.log.clear()
    assert fills.watch(100.0, 90.0, 2.0) is None
    assert not place.yielded and s.log == []
    fills, place = _watched(s)
    place.chain = 0
    assert fills.watch(100.0, 90.0, 2.0) is None and not place.yielded


def test_a_joining_fetch_that_gave_way_and_outlives_its_subscription():
    """It leaves for its own band and is no longer held to the
    subscription's budget."""
    s = _Watched(18)
    fills, place = _watched(s, fetch=True)
    place.prio, place.own_band = 128, lambda _p: 70
    place.ends.append((110, 99.0))
    fills.watch(100.0, 98.0, 1.0)
    assert place.yielded and not place.ended
    fills.part()
    assert place.own and not place.watched and not place.yielded
    assert not place.ends and not place.stale(1.0, 100.0)
    fills.keep(4, place)
    assert fills.watch(200.0, 98.0, 1.0) is None and not place.ended


async def test_one_that_gave_way_before_its_stream_opened_starts_behind():
    s = _Watched()
    fills, place = _watched(s, opened=False)
    assert fills.watch(100.0, 90.0, 2.0) is None and place.yielded
    assert s.log == []
    await s.serve_fetch(4, s.objects(5, 5), place=place)
    assert s.log == [("obj", 5), ("chain", 9, FILL_BEHIND), ("obj", 5)]


def _aged(s, *ages):
    now = time.monotonic()
    for k, age in enumerate(ages):
        s.log.append(("obj", k))
        yield FetchObject(group_id=5, subgroup_id=0, object_id=k,
                          publisher_priority=128, payload=b"x",
                          arrival=now - age)


def _head(s):
    return len(FetchHeader(request_id=4).serialize(prof=s._profile).data)


async def test_serve_fetch_ends_one_that_gave_way_at_a_stale_object():
    s = _Watched()
    _fills, place = _watched(s)
    place.give_way(1.0)
    s.log.clear()
    await s.serve_fetch(4, _aged(s, 0.2, 0.3, 1.5, 0.1), place=place)
    assert s.log[-1] == ("reset", StreamResetCode.CANCELLED, _head(s))
    assert [x for x in s.log if x[0] == "obj"] == [("obj", k)
                                                   for k in range(3)]
    assert len(place.ends) == 0 and 4 not in s._served_fetch_streams


async def test_a_watched_fill_s_delivery_timeout_keeps_what_was_sent():
    """#574's expiry goes through the place's end: the objects taken into
    packets are kept whatever reset comes first."""
    s = _Watched()
    _fills, place = _watched(s)
    objs = _aged(s, 0.1, 0.1, 2.0)
    task = asyncio.ensure_future(s.serve_fetch(4, objs, place=place,
                                               delivery_timeout=1.0))
    await asyncio.wait_for(task, 1)
    first = place.taken
    assert s.log[-1][:2] == ("reset", StreamResetCode.DELIVERY_TIMEOUT)
    assert s.log[-1][2] == first == _head(s)
    s2 = _Watched()
    _fills, place2 = _watched(s2)
    s2.sent = 10 ** 6
    await s2.serve_fetch(4, _aged(s2, 0.1, 0.1, 2.0), place=place2,
                         delivery_timeout=1.0)
    assert s2.log[-1][:2] == ("reset", StreamResetCode.DELIVERY_TIMEOUT)
    assert s2.log[-1][2] > _head(s2)


async def test_serve_fetch_notes_where_each_object_ends_only_if_watched():
    s = _Watched()
    _fills, place = _watched(s)
    await s.serve_fetch(4, _aged(s, 0.2, 0.3), place=place)
    ends = [e for e, _ in place.ends]
    assert len(ends) == 2 and place.taken < ends[0] < ends[1]
    _fills, other = _watched(s)
    other.watched = False
    await s.serve_fetch(4, _aged(s, 0.2, 0.3), place=other)
    assert not other.ends


async def test_a_write_waiting_for_room_stops_when_the_fill_ends():
    s = _Watched()
    s._session = SimpleNamespace(tx_max_inflight_bytes=1000)
    _fills, place = _watched(s)
    s.queued = 5000
    task = asyncio.ensure_future(
        s.serve_fetch(4, _aged(s, 0.1, 0.1, 0.1), place=place))
    for _ in range(20):
        await asyncio.sleep(0)
    assert not task.done() and s.armed
    place.budget = 1.0
    place.end(4)
    await asyncio.wait_for(task, 1)
    assert s.log[-1][0] == "reset" and ("obj", 1) not in s.log


async def test_an_object_that_ages_during_the_wait_is_not_written():
    s = _Watched()
    s._session = SimpleNamespace(tx_max_inflight_bytes=1000)
    _fills, place = _watched(s)
    place.give_way(1.0)
    s.queued = 5000
    task = asyncio.ensure_future(
        s.serve_fetch(4, _aged(s, 0.5, 0.5), place=place))
    for _ in range(20):
        await asyncio.sleep(0)
    assert not task.done()
    place.budget = 0.2
    s.queued = 0
    s.drained.set()
    await asyncio.wait_for(task, 1)
    assert s.log[-1][:2] == ("reset", StreamResetCode.CANCELLED)


def test_a_cancelled_stream_is_not_reset_again():
    s = _Watched()
    assert not s._expire_fetch(4, 3, 5, "test")
    assert s.log == []
    s._served_fetch_streams[4] = 3
    assert s._expire_fetch(4, 3, 5, "test", StreamResetCode.CANCELLED)
    assert s.log == [("reset", StreamResetCode.CANCELLED, 5)]


async def test_the_lane_s_deadline_holds_when_the_fill_check_fails(
        monkeypatch):
    """The relay's lane check marks a late lane whatever its fills do."""
    from aiomoqt.tests import test_relay_lane_time_shed as shed
    monkeypatch.setattr(relay, "_lanes", set())
    monkeypatch.setattr(relay, "_lane_due", [])
    monkeypatch.setattr(relay, "_lanes_over_budget", False)
    monkeypatch.setattr(relay, "_lag_limit", 1.0)
    viewer = shed._Viewer()
    track = relay._RelayedTrack(((b"ns",), b"video"))
    try:
        d = track.add_downstream(viewer, 1, 1)
        lane = track._lane(d)
        t = time.monotonic()
        # The oldest live object held arrived 3 s ago.
        lane._oldest_born = lambda: t - 3
        place = FillPlace(9, _ASC, _ASC, (0, 0), (0, 4), (0, 4),
                          fetch=False)
        d.filling.keep(4, place)
        seen = []

        def boom(_self, *a):
            seen.append(a)
            raise RuntimeError("fill check")
        monkeypatch.setattr(FillStreams, "watch", boom)
        lane.check_time(t)
        assert seen and lane.late
        assert seen[0][1:] == (t - 3, 1.0, False)
    finally:
        track.close()


@_SIDES
@pytest.mark.parametrize("prio, placed", [
    (None, True), (128, True), (127, False), (200, False)])
def test_a_fill_s_own_subscriber_priority_ranks_it(side, prio, placed):
    """d22 §3.4: SUBSCRIBER_PRIORITY in FILL_PARAMETERS; rule 1 at another
    priority than its subscription's."""
    s = _Session()
    d, _ask = side(s)
    if side is _relay_side:
        track = _relay_track()
        place = relay._fill_place(track, d, _ASC, (5, 0), (5, 9), (5, 9),
                                  128, prio, fetch=False)
    else:
        track = PublishedTrack(s, "ns", "t")
        place = track._fill_place(s, d, _ASC, (5, 0), (5, 9), (5, 9),
                                  prio, fetch=False)
    assert (place is not None) is placed
    if placed:
        assert (place.chain, place.prio, place.fetch) == (8, prio, False)
        assert place.watched is (side is _relay_side)


@_SUBS
def test_a_fill_at_its_own_priority_leaves_for_a_subscription_s_band(side):
    """Its priority parts from its subscription's: it holds a band of its
    own as a subscription at that priority would, not a FETCH's."""
    s = _Real()
    t = side(s)
    t.hold()
    s.hold_subscriber_priority("other", 200)
    place = t.keep(128, ("fill", 4))
    place.fetch = False
    place.own_band = lambda p: s.band_table(p)[128]
    place.stream_id = 11
    t.update(10)
    assert place.own and place.held and place.chain == 0
    assert s._prio_holders[("fill", 4)][0] == (False, 128)
    assert place.band() == s.band_table(128)[128]
    assert place.band() < min(s.band_table(128, fetch=True))
    t.end()
    assert place.own
    place.served()
    assert ("fill", 4) not in s._prio_holders
