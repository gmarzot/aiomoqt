"""MsftsTrackSubscriber `fill`, no I/O: fill and live objects leave the
order as one run, with no duplicate and no gap at the seam; a failed
fill releases the live objects held behind it; with a budget a fill
object already past its deadline is not released, without one every
fill object is. The TS lane keeps frames that come before it starts."""
import asyncio
from types import SimpleNamespace

from aiomoqt.context import profile_for
from aiomoqt.media.msfts import MsftsTrackSubscriber, TS_PACKET
from aiomoqt.media.order import MediaOrder
from aiomoqt.messages.params import D20ParamType, LocationFilter
from aiomoqt.tests.test_msfts import ts
from aiomoqt.tests.test_pub_media_frindell import _argv
from aiomoqt.tests.test_repair_correctness import _Session
from aiomoqt.tools import sub_media
from aiomoqt.types import FetchType, MOQTRequestError, ParamType


class _FillSession(_Session):
    """_Session with what a fill uses: the draft's profile, joining
    FETCH, its reply and fetch object handlers."""

    def __init__(self, draft=16):
        super().__init__(first=11)
        self._profile = profile_for(draft)
        self.handlers = {}
        self.joins = []
        self.replies = {}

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
    kwargs = {'parameters': {ParamType.DELIVERY_TIMEOUT: 500}}
    sub._fill_ask(kwargs)
    params = kwargs['parameters']
    assert params[ParamType.DELIVERY_TIMEOUT] == 500
    assert params[D20ParamType.FILL_PARAMETERS] == {
        ParamType.LOCATION_FILTER: LocationFilter.relative(1)}
    kwargs['on_sent'](7)
    assert s.handlers == {7: sub._on_fill_object}
    # Below d20 the SUBSCRIBE is left as it is.
    s16 = _FillSession(16)
    kw16 = {'parameters': {}}
    _sub(s16, [])._fill_ask(kw16)
    assert kw16 == {'parameters': {}}


_PCR_S = 27_000_000


async def test_with_a_budget_a_fill_past_its_deadline_is_not_released():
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
    assert [(g, o) for g, o, _ in out] == [(4, 2), (4, 3), (4, 4)]
    assert (sub.filled, sub.fill_expired) == (2, 2)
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
    assert (sub.filled, sub.fill_expired) == (4, 0)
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
