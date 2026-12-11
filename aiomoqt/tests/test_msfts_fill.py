"""MsftsTrackSubscriber `fill`, no I/O: fill and live objects leave the
order as one run, with no duplicate and no gap at the seam; a failed
fill releases the live objects held behind it, as does one that takes
longer than they may wait. The head of a group that goes on is released
however old. When live starts in a later group, the rest of the fill's is
not waited for, and a fill too old to play is dropped. The TS lane keeps frames that come before it starts."""
import asyncio
import contextlib
import time
from types import SimpleNamespace

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.context import profile_for
from aiomoqt.media.msfts import MsftsTrackSubscriber, TS_PACKET
from aiomoqt.media.order import MediaOrder
from aiomoqt.messages.params import D20ParamType, LocationFilter
from aiomoqt.server import MOQTServer
from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests.test_msfts import ts
from aiomoqt.tests.test_pub_media_frindell import _argv
from aiomoqt.tests.test_repair_correctness import _Session
from aiomoqt.tools import sub_media
from aiomoqt.track import SUBGROUP_DELIVERY_TIMEOUT, PublishedTrack
from aiomoqt.types import (
    FetchType, MOQTException, MOQTMessageType, MOQTRequestError, ObjectStatus, ParamType,
)


class _FillSession(_Session):
    """_Session with what a fill uses: the draft's profile, joining
    FETCH, its reply and fetch object handlers."""

    def __init__(self, draft=16):
        super().__init__(first=11)
        self._profile = profile_for(draft)
        self.handlers = {}
        self.joins = []
        self.replies = {}
        self.updates, self.gone = [], False

    def request_update(self, request_id, parameters=None):
        if self.gone:
            raise MOQTException(1, 'no request stream')
        self.updates.append((request_id, parameters))

    def joining_fetch(self, request_id, joining_start=0,
                      fetch_type=FetchType.RELATIVE_JOINING, **kw):
        rid = self._next
        self._next += 2
        self.joins.append((request_id, joining_start, fetch_type))
        loop = asyncio.get_running_loop()
        self.done[rid] = loop.create_future()
        self.replies[rid] = loop.create_future()
        return SimpleNamespace(request_id=rid)

    def _await_response(self, request_id):
        return self.replies[request_id]

    def register_fetch_object_handler(self, request_id, cb):
        self.handlers[request_id] = cb

    def unregister_fetch_object_handler(self, request_id):
        self.handlers.pop(request_id, None)


def _ts_object(tag, pcr=None):
    """Seven TS packets marked `tag`, the first carrying `pcr` if given."""
    return b''.join(ts(0x100, bytes([tag]) * (176 if j == 0 else 184), cc=j,
                       pcr=pcr if j == 0 else None) for j in range(7))


def _obj(g, o, payload, sg=0):
    return SimpleNamespace(group_id=g, object_id=o, subgroup_id=sg,
                           status=None, payload=payload, extensions=None)


def _sub(session, out, **kw):
    return MsftsTrackSubscriber(
        session, 'ns', 't', fill=True,
        on_frame=lambda f, g, o: out.append((g, o, bytes(f.payload))), **kw)


def _ok(g, o, rid=1):
    return SimpleNamespace(content_exists=1, largest_group_id=g,
                           largest_object_id=o, request_id=rid)


def _live(sub, g, o, payload, sg=0):
    sub._on_object(_obj(g, o, payload, sg), TS_PACKET, 0, g, sg)


def _fill(session, g, o, payload, sg=0):
    rid, cb = next(iter(session.handlers.items()))
    cb(_obj(g, o, payload, sg), TS_PACKET, 0, rid)


def _settle():
    for t in asyncio.all_tasks() - {asyncio.current_task()}:
        t.cancel()


async def test_fill_and_live_meet_with_no_duplicate_and_no_gap():
    s, out = _FillSession(16), []
    sub = _sub(s, out)
    sub._pending_fill = True
    sub._fill_start(_ok(3, 4))
    assert s.joins == [(1, 0, FetchType.RELATIVE_JOINING)]
    # Live objects after the Largest come first: held for the fill.
    _live(sub, 3, 5, _ts_object(5))
    _live(sub, 3, 6, _ts_object(6))
    assert out == []
    for k in range(5):
        _fill(s, 3, k, _ts_object(k))
    # The fill repeating a live object is no duplicate.
    _fill(s, 3, 5, _ts_object(5))
    assert [(g, o) for g, o, _ in out] == [(3, k) for k in range(7)]
    assert [p for *_, p in out] == [_ts_object(k) for k in range(7)]
    assert (sub.filled, sub.fill_late, sub.order.late) == (5, 1, 0)
    _settle()


async def test_a_refused_fill_releases_the_live_objects_held():
    s, out = _FillSession(18), []
    sub = _sub(s, out)
    sub._fill_start(_ok(2, 9))
    _live(sub, 2, 10, _ts_object(10))
    _live(sub, 2, 11, _ts_object(11))
    assert out == []
    rid = next(iter(s.replies))
    s.replies[rid].set_exception(MOQTRequestError(0x10, 'no range'))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert [(g, o) for g, o, _ in out] == [(2, 10), (2, 11)]
    assert sub.order.skipped == 0
    _settle()


async def test_a_fill_cut_short_goes_on_with_what_came():
    s, out = _FillSession(16), []
    sub = _sub(s, out)
    sub._fill_start(_ok(1, 3))
    _live(sub, 1, 4, _ts_object(4))
    _fill(s, 1, 0, _ts_object(0))
    _fill(s, 1, 1, _ts_object(1))
    rid = next(iter(s.replies))
    s.replies[rid].set_result(None)
    s.finish(rid, clean=False)
    for _ in range(3):
        await asyncio.sleep(0)
    assert [(g, o) for g, o, _ in out] == [(1, 0), (1, 1), (1, 4)]
    _settle()


async def test_a_slice_reset_during_the_fill_loses_only_what_follows_it():
    """Subgroups of two objects; the join falls inside subgroup 4."""
    s, out = _FillSession(18), []
    sub = _sub(s, out)
    sub._fill_start(_ok(3, 4))
    _live(sub, 3, 6, _ts_object(6), sg=6)
    _live(sub, 3, 7, _ts_object(7), sg=6)
    # Object 5 is lost with its stream before the fill arrives.
    sub._stream_ended(3, 4, clean=False)
    assert out == []
    for k in range(5):
        _fill(s, 3, k, _ts_object(k), sg=k - k % 2)
    assert [o for _, o, _ in out] == [0, 1, 2, 3, 4, 6, 7]
    assert (sub.filled, sub.fill_late, sub.order.skipped) == (5, 0, 0)
    _settle()


async def test_the_first_live_object_opens_its_slice_after_held_fills():
    """With a budget the fill is placed while the first live object is
    handled, which still counts as its subgroup's start."""
    s, out = _FillSession(18), []
    sub = _sub(s, out, deadline_s=5.0)
    sub._fill_start(_ok(3, 2))
    base = 100 * _PCR_S
    for k in range(3):
        _fill(s, 3, k, _ts_object(k, pcr=base), sg=k - k % 2)
    _live(sub, 3, 4, _ts_object(4, pcr=base), sg=4)
    assert [o for _, o, _ in out] == [0, 1, 2]
    assert sub.order._starts == {(3, 4)}
    # Object 4 waits behind the reset until it is due.
    sub._stream_ended(3, 2, clean=False)
    assert [o for _, o, _ in out] == [0, 1, 2]
    assert [o for _, o, _ in sub.order.timeout(sub.order.deadline)] == [4]
    _settle()


_TIMEOUTS = {ParamType.DELIVERY_TIMEOUT: 300, SUBGROUP_DELIVERY_TIMEOUT: 300}


def _asked(draft, **kw):
    """A subscriber that sent its SUBSCRIBE with _TIMEOUTS: the session,
    the subscriber, the SUBSCRIBE's parameters."""
    s = _FillSession(draft)
    sub = _sub(s, [], **kw)
    kwargs = {'parameters': dict(_TIMEOUTS)}
    sub._fill_ask(kwargs)
    if 'on_sent' in kwargs:
        s.done[7] = asyncio.get_running_loop().create_future()
        kwargs['on_sent'](7)
    return s, sub, kwargs['parameters']


@pytest.mark.parametrize('clean', [True, False], ids=['done', 'failed'])
async def test_the_delivery_timeouts_wait_for_the_fill(clean):
    """d22 §3.4: the fill keeps the timeouts its SUBSCRIBE carries."""
    s, sub, params = _asked(22)
    assert not params.keys() & _TIMEOUTS.keys()
    sub._fill_start(_ok(4, 3, rid=7))
    _fill(s, 4, 0, _ts_object(0))
    await _turns()
    assert s.updates == []
    s.finish(7, clean=clean)
    await _turns()
    _watch(sub, [0.0, 0.2, 0.4])
    assert s.updates == []
    _watch(sub, [0.6, 0.8])
    assert s.updates == [(7, _TIMEOUTS)]
    _settle()


def _watch(sub, arrivals, delay=0.0):
    """Live objects sent and arriving at `arrivals`, s, `delay` late."""
    for at in arrivals:
        if sub._timeouts:
            sub._watch_catch_up(
                _ts_object(1, pcr=int((100 + at) * _PCR_S)), at + delay)


async def test_live_held_up_by_the_fill_catches_up_first():
    """It comes 2 s late and gains 100 ms a second: expiring it then would
    lose the rest of its group."""
    s, sub, _ = _asked(22)
    sub._fill_start(_ok(4, 3, rid=7))
    s.finish(7)
    await _turns()
    for k in range(200):
        sub._watch_catch_up(_ts_object(1, pcr=int((100 + k / 10) * _PCR_S)),
                            k / 10 + 2 - k / 100)
        assert s.updates == [], k
    _watch(sub, [20 + k / 10 for k in range(10)])
    assert s.updates == [(7, _TIMEOUTS)]
    _settle()


async def test_live_that_stood_still_behind_the_fill_catches_up_first():
    """Some live objects came before the fill took the link: the next is
    later than they were."""
    s, sub, _ = _asked(22)
    sub._fill_start(_ok(4, 3, rid=7))
    _watch(sub, [0.0, 0.1])
    s.finish(7)
    await _turns()
    _watch(sub, [0.2], delay=1.5)
    _watch(sub, [0.4], delay=1.4)
    assert s.updates == []
    _watch(sub, [1.9, 2.1, 2.3])
    assert s.updates == []
    _watch(sub, [2.5])
    assert s.updates == [(7, _TIMEOUTS)]
    _settle()


async def test_the_delivery_timeouts_wait_so_long_for_live(monkeypatch):
    monkeypatch.setattr(MsftsTrackSubscriber, 'CATCH_UP_S', 0.05)
    s, sub, _ = _asked(22, deadline_s=0.3)
    sub._fill_start(_ok(4, 3, rid=7))
    sub._give_up_fill()
    await _turns()
    assert s.updates == []
    await asyncio.sleep(0.1)
    assert s.updates == [(7, _TIMEOUTS)]
    _settle()


async def test_with_nothing_to_fill_the_delivery_timeouts_are_set_at_once():
    s, sub, _ = _asked(22)
    sub._fill_start(SimpleNamespace(content_exists=0, request_id=7))
    assert s.updates == [(7, _TIMEOUTS)]


async def test_below_d20_the_subscribe_carries_the_delivery_timeouts():
    s, sub, params = _asked(18)
    assert params == _TIMEOUTS
    sub._fill_start(_ok(4, 3))
    _end(s)
    await _turns()
    assert s.updates == []
    _settle()


async def test_a_subscription_gone_before_the_update_is_no_error():
    s, sub, _ = _asked(22)
    sub._fill_start(_ok(4, 3, rid=7))
    s.gone = True
    s.finish(7)
    await _turns()
    _watch(sub, [0.0, 0.6])
    assert sub._timeouts == {} and s.updates == []
    _settle()


async def test_nothing_published_yet_asks_no_fill():
    s, out = _FillSession(16), []
    sub = _sub(s, out)
    sub._fill_start(SimpleNamespace(content_exists=0, request_id=1))
    assert s.joins == [] and not sub.order.started
    _live(sub, 0, 0, _ts_object(0))
    assert [(g, o) for g, o, _ in out] == [(0, 0)]


async def test_d20_asks_by_fill_parameters():
    s = _FillSession(22)
    sub = _sub(s, [])
    kwargs = {'parameters': {}}
    sub._fill_ask(kwargs)
    assert kwargs['parameters'] == {D20ParamType.FILL_PARAMETERS: {
        ParamType.LOCATION_FILTER: LocationFilter.relative(1)}}
    kwargs['on_sent'](7)
    assert s.handlers == {7: sub._on_fill_object}
    # Below d20 the SUBSCRIBE is left as it is.
    s16 = _FillSession(16)
    kw16 = {'parameters': {}}
    _sub(s16, [])._fill_ask(kw16)
    assert kw16 == {'parameters': {}}


_PCR_S = 27_000_000


async def test_the_head_of_the_group_goes_out_however_old():
    """Live goes on in the fill's group: a decoder needs all of it."""
    s, out = _FillSession(16), []
    sub = _sub(s, out, deadline_s=0.3)
    sub._fill_start(_ok(4, 3))
    base = 100 * _PCR_S
    # Fill objects 1 s, 0.5 s, 0.2 s and 0.1 s behind the live head.
    ages = [1.0, 0.5, 0.2, 0.1]
    for k, age in enumerate(ages):
        _fill(s, 4, k, _ts_object(k, pcr=base - int(age * _PCR_S)))
    assert out == []                    # waiting for the clock's reference
    _live(sub, 4, 4, _ts_object(4, pcr=base))
    assert [(g, o) for g, o, _ in out] == [(4, k) for k in range(5)]
    assert (sub.filled, sub.fill_late, sub.order.late) == (4, 0, 0)
    _settle()


async def test_without_a_budget_every_fill_object_is_released():
    s, out = _FillSession(16), []
    sub = _sub(s, out)
    sub._fill_start(_ok(4, 3))
    base = 100 * _PCR_S
    for k, age in enumerate([5.0, 3.0, 1.0, 0.1]):
        _fill(s, 4, k, _ts_object(k, pcr=base - int(age * _PCR_S)))
    assert [(g, o) for g, o, _ in out] == [(4, k) for k in range(4)]
    _live(sub, 4, 4, _ts_object(4, pcr=base))
    assert [o for _, o, _ in out] == [0, 1, 2, 3, 4]
    assert (sub.filled, sub.fill_late) == (4, 0)
    _settle()


def _end(session, clean=True, error=None):
    """The joining FETCH is answered and its stream ends."""
    rid = next(iter(session.replies))
    if error is not None:
        session.replies[rid].set_exception(error)
        return
    session.replies[rid].set_result(None)
    session.finish(rid, clean=clean)


async def _turns(n=4):
    for _ in range(n):
        await asyncio.sleep(0)


def _eog(g, o):
    return SimpleNamespace(group_id=g, object_id=o, subgroup_id=0,
                           status=ObjectStatus.END_OF_GROUP, payload=b'',
                           extensions=None)


_BUDGET = pytest.mark.parametrize('deadline_s', [0.0, 5.0],
                                  ids=['hold', 'deadline'])


@_BUDGET
@pytest.mark.parametrize('live_first', [False, True])
async def test_a_paused_publisher_resuming_at_its_next_group(deadline_s,
                                                             live_first):
    """The fill of group 4 is refused and live starts at group 5: the rest
    of group 4 is not waited for, whichever comes first."""
    s, out = _FillSession(18), []
    sub = _sub(s, out, deadline_s=deadline_s)
    sub._fill_start(_ok(4, 345))
    base = 100 * _PCR_S
    refused = MOQTRequestError(3, 'no history')
    if not live_first:
        _end(s, error=refused)
        await _turns()
    _live(sub, 5, 0, _ts_object(0, pcr=base))
    _live(sub, 5, 1, _ts_object(1))
    if live_first:
        assert out == []
        _end(s, error=refused)
        await _turns()
    assert [(g, o) for g, o, _ in out] == [(5, 0), (5, 1)]
    order = sub.order
    assert (order.skipped, order.short_groups, order.late) == (0, 0, 0)
    _settle()


async def test_an_old_group_s_fill_is_dropped_for_live():
    """The relay holds the start of group 0, 4 s old. It waits for live,
    then goes, and the clock is the live objects'."""
    s, out = _FillSession(18), []
    sub = _sub(s, out, deadline_s=1.0)
    sub._fill_start(_ok(0, 2))
    base = 100 * _PCR_S
    for k in range(3):
        _fill(s, 0, k, _ts_object(k, pcr=base))
    _end(s)
    await _turns()
    assert out == []
    now = asyncio.get_running_loop().time()
    _live(sub, 4, 0, _ts_object(0, pcr=base + 4 * _PCR_S))
    _live(sub, 4, 2, _ts_object(2, pcr=base + 4 * _PCR_S))
    assert [(g, o) for g, o, _ in out] == [(4, 0)]
    assert sub.order.deadline == pytest.approx(now + 1.0, abs=0.1)
    assert (sub.filled, sub.fill_late, sub.order.skipped) == (0, 3, 0)
    _settle()


async def test_without_a_budget_live_follows_an_old_fill_at_once():
    s, out = _FillSession(18), []
    sub = _sub(s, out)
    sub._fill_start(_ok(0, 1))
    for k in range(2):
        _fill(s, 0, k, _ts_object(k))
    _end(s)
    await _turns()
    _live(sub, 4, 0, _ts_object(0))
    assert [(g, o) for g, o, _ in out] == [(0, 0), (0, 1), (4, 0)]
    assert sub.order.skipped == 0
    _settle()


@_BUDGET
async def test_the_rest_of_the_group_behind_the_next_one_is_kept(deadline_s):
    """Live brings group 4 before the rest of group 3: nothing is lost."""
    s, out = _FillSession(18), []
    sub = _sub(s, out, deadline_s=deadline_s)
    sub._fill_start(_ok(3, 1))
    base = 100 * _PCR_S
    _live(sub, 4, 0, _ts_object(9, pcr=base))
    _live(sub, 3, 2, _ts_object(2, pcr=base))
    for k in range(2):
        _fill(s, 3, k, _ts_object(k, pcr=base))
    _end(s)
    await _turns()
    assert [(g, o) for g, o, _ in out] == [(3, 0), (3, 1), (3, 2)]
    sub._on_object(_eog(3, 3), 0, 0, 3, 0)
    assert [(g, o) for g, o, _ in out] == [(3, 0), (3, 1), (3, 2), (4, 0)]
    assert (sub.fill_late, sub.order.late, sub.order.skipped) == (0, 0, 0)
    _settle()


@_BUDGET
@pytest.mark.parametrize('live_first', [False, True])
async def test_a_whole_group_filled_is_followed_by_the_next(deadline_s,
                                                            live_first):
    """Joined between two groups: the fill ends with End of Group."""
    s, out = _FillSession(18), []
    sub = _sub(s, out, deadline_s=deadline_s)
    sub._fill_start(_ok(3, 2))
    base = 100 * _PCR_S
    if live_first:
        _live(sub, 4, 0, _ts_object(9, pcr=base))
    rid, cb = next(iter(s.handlers.items()))
    for k in range(2):
        _fill(s, 3, k, _ts_object(k, pcr=base))
    cb(_eog(3, 2), 0, 0, rid)
    _end(s)
    await _turns()
    if not live_first:
        _live(sub, 4, 0, _ts_object(9, pcr=base))
    assert [(g, o) for g, o, _ in out] == [(3, 0), (3, 1), (4, 0)]
    assert (sub.filled, sub.fill_late, sub.order.skipped) == (2, 0, 0)
    _settle()


@pytest.mark.parametrize('age, kept', [(0.2, True), (0.9, False)])
async def test_a_whole_group_too_old_to_play_gives_way_to_the_next(age, kept):
    """The next group opens with its own key frame: the one before is worth
    playing only within the limit."""
    s, out = _FillSession(18), []
    sub = _sub(s, out, deadline_s=5.0)
    sub.playout, sub.fill_limit_s = True, 0.5
    sub._fill_start(_ok(3, 2))
    base = 100 * _PCR_S
    rid, cb = next(iter(s.handlers.items()))
    for k in range(2):
        _fill(s, 3, k, _ts_object(k, pcr=base - int(age * _PCR_S)))
    cb(_eog(3, 2), 0, 0, rid)
    _end(s)
    await _turns()
    _live(sub, 4, 0, _ts_object(9, pcr=base))
    assert [(g, o) for g, o, _ in out] == (
        [(3, 0), (3, 1)] if kept else []) + [(4, 0)]
    assert sub.fill_late == (0 if kept else 2) and sub.order.skipped == 0
    _settle()


async def test_with_playout_the_fill_waits_for_a_live_pcr():
    s, out = _FillSession(18), []
    sub = _sub(s, out)
    sub.playout = True
    sub._fill_start(_ok(3, 1))
    base = 100 * _PCR_S
    for k in range(2):
        _fill(s, 3, k, _ts_object(k, pcr=base + k))
    _live(sub, 3, 2, _ts_object(2))
    assert out == [] and sub.live_pcr is None
    now = asyncio.get_running_loop().time()
    _live(sub, 3, 3, _ts_object(3, pcr=base + 3))
    assert [(g, o) for g, o, _ in out] == [(3, k) for k in range(4)]
    raw, at = sub.live_pcr
    assert raw == base + 3 and at / 1e9 == pytest.approx(now, abs=0.05)
    # The clock is the first one's.
    _live(sub, 3, 4, _ts_object(4, pcr=base + 4))
    assert sub.live_pcr == (raw, at)
    _settle()


@pytest.mark.parametrize('deadline_s, limit_s', [
    (0.15, None), (5.0, 0.15), (0.0, 0.15)],
    ids=['deadline', 'playout shorter', 'playout only'])
async def test_live_waits_for_the_fill_no_longer_than_the_budget(deadline_s,
                                                                 limit_s):
    s, out = _FillSession(18), []
    sub = _sub(s, out, deadline_s=deadline_s)
    sub.playout, sub.fill_limit_s = limit_s is not None, limit_s
    sub._fill_start(_ok(3, 9))
    base = 100 * _PCR_S
    rid, cb = next(iter(s.handlers.items()))
    _live(sub, 3, 10, _ts_object(10, pcr=base))
    for k in range(3):
        _fill(s, 3, k, _ts_object(k, pcr=base - _PCR_S // 2))
    assert [(g, o) for g, o, _ in out] == [(3, 0), (3, 1), (3, 2)]
    await asyncio.sleep(0.05)
    assert len(out) == 3
    await asyncio.sleep(0.2)
    assert [(g, o) for g, o, _ in out] == [(3, 0), (3, 1), (3, 2), (3, 10)]
    assert s.cancelled == [rid]
    # What still comes of the fill is ignored, and nothing counts as lost.
    cb(_obj(3, 3, _ts_object(3)), TS_PACKET, 0, rid)
    _live(sub, 3, 11, _ts_object(11))
    assert [o for _, o, _ in out] == [0, 1, 2, 10, 11]
    order = sub.order
    assert (order.skipped, order.skipped_objects, order.late) == (0, 0, 0)
    _settle()


async def test_a_fill_with_no_live_object_after_it_goes_out_at_the_end():
    s, out = _FillSession(18), []
    sub = _sub(s, out, deadline_s=1.0)
    sub._fill_start(_ok(3, 1))
    for k in range(2):
        _fill(s, 3, k, _ts_object(k, pcr=100 * _PCR_S))
    _end(s)
    await _turns()
    assert out == []
    sub._done(None)
    assert [(g, o) for g, o, _ in out] == [(3, 0), (3, 1)]
    _settle()


def test_skip_to_releases_what_is_held_and_goes_on():
    o = MediaOrder()
    o.start_at(5, 0)
    assert o.push(5, 7, 'h', 0.0) == [] and o.push(5, 9, 'j', 0.0) == []
    assert o.skip_to(5, 7, 0.1) == [(5, 7, 'h')]
    # A join is not loss.
    assert (o.skipped, o.skipped_objects, o.short_groups) == (0, 0, 0)
    assert o.push(5, 8, 'i', 0.2) == [(5, 8, 'i'), (5, 9, 'j')]
    # Passed already: nothing changes.
    assert o.skip_to(5, 3, 0.3) == [] and o.passed(5, 9)
    assert o.skipped == 0 and o.late == 0


def test_lane_keeps_frames_that_come_before_it_starts(monkeypatch, tmp_path):
    out = tmp_path / 'out.ts'
    args = _argv(monkeypatch, 'sub_media', 'moqt://localhost:1/', '-N', 'ns',
                 '--ts-out', str(out))
    lane = sub_media._TsLane(args)
    frames = [SimpleNamespace(payload=_ts_object(k), rx_ns=None, src='live',
                              extensions=None) for k in range(3)]
    lane.on_frame('t', frames[0], 0, 0)
    lane.on_frame('other', frames[1], 0, 0)
    assert lane.objects == 0 and lane.stale == 0
    lane.start(SimpleNamespace(name='t', extra={}), SimpleNamespace())
    lane.on_frame('t', frames[2], 0, 1)
    lane.close()
    assert (lane.objects, lane.stale) == (2, 1)
    assert out.read_bytes() == frames[0].payload + frames[2].payload


def test_lane_bounds_the_frames_it_keeps(monkeypatch):
    n = sub_media._EARLY_MAX
    args = _argv(monkeypatch, 'sub_media', 'moqt://localhost:1/', '-N', 'ns',
                 '--analyze')
    lane = sub_media._TsLane(args)
    f = SimpleNamespace(payload=b'', rx_ns=None, src='live', extensions=None)
    for k in range(n + 5):
        lane.on_frame('t', f, 0, k)
    assert len(lane._early) == n and lane.stale == 5


# -- sessions ------------------------------------------------------------

_GROUP = 10


class _Resuming(PublishedTrack):
    """A track paused in group 4, after object 4.3, with no history: a
    subscriber gets that as the Largest Object, and then groups from 5,
    objects 20 ms apart."""

    async def produce(self, out):
        await asyncio.sleep(0.1)
        for g in (5, 6, 7):
            for o in range(_GROUP):
                at = (g - 5) * _GROUP + o
                await out.write(g, o, _ts_object(o, pcr=_PCR_S * (
                    100 + at // 50) + _PCR_S // 50 * (at % 50)),
                    group_start=o == 0, end_of_group=o == _GROUP - 1)
                await asyncio.sleep(0.02)


@contextlib.asynccontextmanager
async def _loopback(port, draft, use_quic, names):
    """A publisher of _Resuming tracks `names`: those, and the session of
    the server end, which subscribes."""
    server = MOQTServer(host='localhost', port=port, certificate=CERT,
                        private_key=KEY, path='/', use_quic=use_quic,
                        supported_drafts=draft)
    ready = asyncio.get_running_loop().create_future()

    async def on_publish_namespace(session, msg):
        session.publish_namespace_ok(msg)
        ready.set_result(session)
    server.register_handler(MOQTMessageType.PUBLISH_NAMESPACE,
                            on_publish_namespace)
    handle = await server.serve()
    client = MOQTClient('localhost', port, path='/', use_quic=use_quic,
                        verify_tls=False, supported_drafts=draft)
    try:
        async with client.connect() as session:
            await session.client_session_init()
            tracks = {n: _Resuming(session, 'ns', n) for n in names}
            for t in tracks.values():
                t.attach()
            await session.publish_namespace(namespace='ns',
                                            wait_response=True)
            yield tracks, await asyncio.wait_for(ready, 5)
    finally:
        handle.close()


@requires_certs
@pytest.mark.parametrize('use_quic', [True, False], ids=['quic', 'wt'])
@pytest.mark.parametrize('draft', [16, 18, 20, 22])
async def test_two_paused_tracks_start_as_they_resume(draft, use_quic):
    """On one session with a 1 s deadline, each track's first live object
    goes out as it arrives, not a deadline later."""
    port = 39700 + 2 * [16, 18, 20, 22].index(draft) + (not use_quic)
    names = ('a', 'b')
    arrived, released, subs = {}, {}, {}
    async with _loopback(port, draft, use_quic, names) as (tracks, rx):
        for n in names:
            tracks[n]._largest = (4, 3)
            subs[n] = MsftsTrackSubscriber(
                rx, 'ns', n, fill=True, deadline_s=1.0,
                on_arrival=lambda m, _rx, g, _sg, _f, n=n:
                    arrived.setdefault((n, g, m.object_id),
                                       time.monotonic()),
                on_frame=lambda f, g, o, n=n: released.setdefault(
                    (n, g, o), time.monotonic()))
            await subs[n].subscribe()
            assert subs[n]._join_group == 4
        async with asyncio.timeout(10):
            while any((n, 7, _GROUP - 1) not in released for n in names):
                await asyncio.sleep(0.01)
    for n in names:
        got = [k[1:] for k in released if k[0] == n]
        assert got == [(g, o) for g in (5, 6, 7) for o in range(_GROUP)], n
        assert released[(n, 5, 0)] - arrived[(n, 5, 0)] < 0.5, n
        order = subs[n].order
        assert (order.skipped, order.short_groups, order.late) == (0, 0, 0)
