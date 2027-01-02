"""MSFTS slice subgroups (pub_media --msfts-subgroup-ms): the packager's
boundaries on PCR time, the publisher's streams, the delivery timeout
per subgroup, the receiver's order and repair, and the merge's join rule
per subgroup."""
import asyncio
import io
import json
from collections import defaultdict

import pytest

from aiomoqt.context import profile_for
from aiomoqt.delivery import FanoutDelivery, SubgroupDelivery
from aiomoqt.media import broadcast
from aiomoqt.media.msfts import (
    MsftsTrackPublisher, MsftsTrackSubscriber, PacketOrder, TS_PACKET,
    TsPackager,
)
from aiomoqt.media.order import MediaOrder
from aiomoqt.media.tsplayout import ObjectLog
from aiomoqt.messages.data import ObjectHeader, SubgroupHeader
from aiomoqt.types import (
    SUBGROUP_ID_EXPLICIT, SUBGROUP_ID_FIRST_OBJ, ObjectStatus,
    StreamResetCode,
)
from aiomoqt.utils.buffer import Buffer
from aiomoqt.utils.object_merge import ObjectMerge
from aiomoqt.tests.test_msfts import P, _ffmpeg_mpeg2, pack


class _Peer:
    """A session recording each stream's writes, FIN and reset."""

    def __init__(self, draft=18):
        self._profile = profile_for(draft)
        self._next = 3
        self.streams = defaultdict(list)
        self.order = []
        self.resets = {}
        self.gate = asyncio.Event()
        self.gate.set()

    def set_stream_priority(self, *_a):
        return True

    async def open_uni_stream(self, initial=b"", priority=None,
                              end_stream=False, chain=None, order=None):
        sid = self._next
        self._next += 4
        self.order.append(sid)
        self.streams[sid].append((bytes(initial), end_stream))
        return sid

    def stream_write_nowait(self, *_a, **_kw):
        return False

    async def stream_write_drain(self, sid, data, end_stream=False):
        await self.gate.wait()
        self.streams[sid].append((bytes(data), end_stream))

    def stream_write(self, sid, data, end_stream=False):
        self.streams[sid].append((bytes(data), end_stream))

    def stream_reset(self, sid, code, reliable_size=0):
        self.resets[sid] = code

    def _unbind_request(self, *_a):
        pass

    def parsed(self):
        """Per stream in open order: (header, [(object id, status,
        payload)], FIN, reset code)."""
        out = []
        for sid in self.order:
            raw = b"".join(b for b, _ in self.streams[sid])
            fin = any(f for _, f in self.streams[sid])
            buf = Buffer(data=raw, vi64=self._profile.vi64)
            hdr = SubgroupHeader.deserialize(buf, type_val=buf.pull_vint(),
                                             prof=self._profile)
            obj = ObjectHeader(object_id=0)
            objs = []
            while buf.tell() < buf.capacity:
                obj.deserialize_into(buf, buf.capacity,
                                     hdr.extensions_present,
                                     hdr._last_object_id, hdr._vi64, 1 << 22)
                hdr._last_object_id = obj.object_id
                if hdr.subgroup_id is None:
                    hdr.subgroup_id = obj.object_id
                objs.append((obj.object_id, int(obj.status),
                             bytes(obj.payload)))
            out.append((hdr, objs, fin, self.resets.get(sid)))
        return out


class _Pub(MsftsTrackPublisher):
    producing = True


async def _publish(objs, peer):
    """The objects through MsftsTrackPublisher.produce() as pub_media
    sends them, to one peer."""
    t = _Pub(peer, 'ns', 'program-1')
    out = FanoutDelivery([SubgroupDelivery(peer, 1)])
    task = asyncio.ensure_future(t.produce(out))
    for o in objs:
        kw = {'subgroup_start': True} if o.slice else {}
        await t.send_frame(o.payload, key_frame=o.key,
                           group_id=o.group if o.key else None, **kw)
    await t.finish()
    await task
    await out.close()
    return peer.parsed()


# -- publisher ------------------------------------------------------------

@pytest.mark.parametrize('draft', [18, 22])
async def test_off_is_one_subgroup_per_group(tmp_path, draft):
    data = _ffmpeg_mpeg2(tmp_path / 'cbr.ts', seconds=3)
    p, objs = pack(data)
    assert not any(o.slice for o in objs) and p.slices == 0
    streams = await _publish(objs, _Peer(draft))
    assert len(streams) == p.groups == 3
    for g, (hdr, sobjs, fin, reset) in enumerate(streams):
        assert hdr.group_id == g and hdr.subgroup_id == 0
        assert hdr.subgroup_id_mode == SUBGROUP_ID_EXPLICIT
        assert fin and reset is None
        assert sobjs[-1][1] == ObjectStatus.END_OF_GROUP


@pytest.mark.parametrize('draft', [18, 22])
async def test_slices_start_every_n_ms_of_pcr(tmp_path, draft):
    data = _ffmpeg_mpeg2(tmp_path / 'cbr.ts', seconds=3)
    p, objs = pack(data, packager=TsPackager(7, slice_ms=100))
    assert p.slices > 0
    # A start at least 100 ms of PCR time after the last, by less than
    # an object's span (7 packets at 2 Mb/s, 5.3 ms).
    last = None
    for o in objs:
        if o.key:
            last = o.pcr
        elif o.slice:
            gap_ms = (o.pcr - last) / 27_000
            assert 100 <= gap_ms < 106, gap_ms
            last = o.pcr
    streams = await _publish(objs, _Peer(draft))
    assert len(streams) == p.groups + p.slices
    payload = b''
    for i, (hdr, sobjs, fin, reset) in enumerate(streams):
        normal = [o for o in sobjs if o[1] == ObjectStatus.NORMAL]
        assert fin and reset is None
        assert hdr.subgroup_id == normal[0][0]
        if hdr.subgroup_id:
            assert hdr.subgroup_id_mode == SUBGROUP_ID_FIRST_OBJ
        last_of_group = (i + 1 == len(streams)
                         or streams[i + 1][0].group_id != hdr.group_id)
        # End of Group closes only the group's last subgroup.
        assert (sobjs[-1][1] == ObjectStatus.END_OF_GROUP) == last_of_group
        payload += b''.join(o[2] for o in normal)
    assert payload == data[P:]
    # Slices of a group number on from each other.
    for a, b in zip(streams, streams[1:]):
        if a[0].group_id == b[0].group_id:
            assert b[0].subgroup_id == a[1][-1][0] + 1


def test_negative_slice_is_refused():
    with pytest.raises(ValueError):
        TsPackager(slice_ms=-1)


async def _sliced_delivery(peer):
    d = SubgroupDelivery(peer, 1)
    await d.write(0, 0, b'a', group_start=True)
    await d.write(0, 1, b'b')
    await d.write(0, 2, b'c', subgroup_start=True)
    return d


async def test_a_timed_out_slice_is_reset_alone():
    peer = _Peer()
    d = await _sliced_delivery(peer)
    assert d.expire(0) is False
    await d.write(0, 3, b'd')        # the rest of the reset subgroup
    await d.write(0, 4, b'e', subgroup_start=True)
    d.end_group()
    s = peer.parsed()
    assert [(h.subgroup_id, [o[0] for o in objs], fin, r)
            for h, objs, fin, r in s] == [
        (0, [0, 1], True, None),
        (2, [2], False, StreamResetCode.DELIVERY_TIMEOUT),
        (4, [4, 5], True, None)]


async def test_a_timed_out_slice_start_leaves_the_last_one_whole():
    peer = _Peer()
    d = await _sliced_delivery(peer)
    assert d.expire(0, subgroup_start=True) is False
    await d.write(0, 4, b'e')         # not reopened
    await d.write(1, 0, b'f', group_start=True)
    s = peer.parsed()
    assert [(h.group_id, h.subgroup_id, fin, r) for h, _o, fin, r in s] == [
        (0, 0, True, None), (0, 2, True, None), (1, 0, False, None)]


async def test_the_lane_skips_only_the_timed_out_slice(monkeypatch):
    from aiomoqt import delivery
    now = [100.0]
    monkeypatch.setattr(delivery.time, 'monotonic', lambda: now[0])
    peer = _Peer()
    fan = FanoutDelivery([SubgroupDelivery(peer, 1)])
    (lane,) = fan.lanes
    lane.deadline = 0.1
    await fan.write(0, 0, b'a', group_start=True)
    await fan.write(0, 1, b'b')
    peer.gate.clear()
    await fan.write(0, 2, b'c', subgroup_start=True)
    await fan.write(0, 3, b'd')          # held
    await fan.write(0, 4, b'e')          # queued behind it, then too old
    now[0] += 1.0
    await fan.write(0, 6, b'g', subgroup_start=True)
    await fan.write(0, 7, b'h')
    peer.gate.set()
    fan.end_group()
    await fan.close()
    s = peer.parsed()
    got = [(h.subgroup_id, [o[0] for o in objs if o[1] == 0], r)
           for h, objs, _f, r in s]
    assert got == [(0, [0, 1], None),
                   (2, [2, 3], StreamResetCode.DELIVERY_TIMEOUT),
                   (6, [6, 7], None)]
    assert lane.expired == 1


# -- receiver ---------------------------------------------------------------

def _push_all(order, items, now=0.0):
    out = []
    for g, o, start in items:
        out += order.push(g, o, (g, o), now, start=start)
    return [(g, o) for g, o, _ in out]


def test_order_cut_goes_on_at_the_next_slice():
    q = PacketOrder()
    got = _push_all(q, [(0, 0, False), (0, 1, False), (0, 4, True),
                        (0, 5, False)])
    assert got == [(0, 0), (0, 1)]
    got = [(g, o) for g, o, _ in q.cut(0, 2, 0.0)]
    assert got == [(0, 4), (0, 5)] and q.skipped == 0
    assert (q.skipped_objects, q.short_groups) == (2, 0)


def test_order_cut_before_the_next_slice_arrives():
    q = PacketOrder()
    _push_all(q, [(0, 0, False), (0, 1, False)])
    assert q.cut(0, 2, 0.0) == []
    assert _push_all(q, [(0, 5, True), (0, 6, False)]) == [(0, 5), (0, 6)]


def test_order_cut_of_the_last_slice_goes_to_the_next_group():
    q = PacketOrder()
    _push_all(q, [(0, 0, False), (0, 1, False), (0, 2, True)])
    assert _push_all(q, [(1, 0, False)]) == []
    assert [(g, o) for g, o, _ in q.cut(0, 3, 0.0)] == [(1, 0)]
    assert (q.skipped_objects, q.short_groups) == (0, 1)


def test_order_a_later_cut_waits_its_turn():
    q = PacketOrder()
    _push_all(q, [(0, 0, False)])
    q.cut(0, 3, 0.0)
    got = _push_all(q, [(0, 2, True), (0, 6, True), (0, 1, False)])
    assert got == [(0, 1), (0, 2), (0, 6)]


def test_order_cut_with_a_budget_keeps_a_delayed_slice():
    # Slices at 0, 4 and 8: slice 0 is cut at 2, slice 4 comes last.
    q = MediaOrder(budget_s=0.4)
    assert _push_all(q, [(0, 0, False), (0, 1, False), (0, 8, True),
                         (0, 9, False)]) == [(0, 0), (0, 1)]
    assert q.cut(0, 2, 0.02) == []
    assert _push_all(q, [(0, 4, True), (0, 5, False), (0, 6, False),
                         (0, 7, False)], now=0.03) == []
    assert q.deadline == pytest.approx(0.4)
    assert q.timeout(0.39) == []
    assert [o for _g, o, _i in q.timeout(0.4)] == [4, 5, 6, 7, 8, 9]
    assert (q.late, q.skipped, q.skipped_objects) == (0, 1, 2)


def test_order_cut_with_a_budget_skips_a_lost_slice_at_the_deadline():
    q = MediaOrder(budget_s=0.4)
    _push_all(q, [(0, 0, False), (0, 1, False), (0, 8, True)])
    q.cut(0, 2, 0.02)
    assert [o for _g, o, _i in q.timeout(0.4)] == [8]
    assert _push_all(q, [(0, 4, True)], now=0.41) == []
    assert (q.late, q.skipped, q.skipped_objects) == (1, 1, 6)


def test_order_end_of_group_waits_for_a_missing_slice():
    q = PacketOrder()
    _push_all(q, [(0, 0, False), (0, 4, True)])
    q.end_group(0, 0.0)
    assert _push_all(q, [(1, 0, False)]) == []
    assert _push_all(q, [(0, 1, False), (0, 2, False), (0, 3, False)]) == [
        (0, 1), (0, 2), (0, 3), (0, 4), (1, 0)]



def test_order_lost_slices_in_a_row_cost_one_deadline():
    """Slices lost with their headers (no cut()): with a budget each gap
    is skipped once an object behind it is due, not a whole wait after
    the previous skip."""
    q = MediaOrder(budget_s=0.4)
    lost = {100, 101, 102, 150, 151, 152, 200, 201, 202}
    out_at = {}

    def tick(t):
        while q.deadline is not None and q.deadline <= t:
            d = q.deadline
            for _, o, _ in q.timeout(d):
                out_at[o] = d

    for o in range(2000):
        t = o * 0.0005
        tick(t)
        if o not in lost:
            for _, x, _ in q.push(0, o, o, t, start=o > 0):
                out_at[x] = t
    tick(10.0)
    assert len(out_at) == 2000 - len(lost)
    assert max(out_at[o] - o * 0.0005 for o in out_at) <= 0.4 + 1e-9
    assert q.skipped == 3 and q.late == 0
    assert (q.skipped_objects, q.short_groups) == (len(lost), 0)


class _Obj:
    status = None
    extensions = None

    def __init__(self, g, o):
        self.group_id, self.object_id = g, o
        self.payload = b'\x47' + bytes([g, o]) + bytes(TS_PACKET - 3)


def _arrive(sub, g, sg, o):
    sub._on_object(_Obj(g, o), TS_PACKET, 0, g, sg)


async def test_a_reset_slice_loses_only_itself():
    got = []
    sub = MsftsTrackSubscriber(object(), 'ns', 't',
                               on_frame=lambda f, g, o: got.append((g, o)))
    for o in range(3):
        _arrive(sub, 0, 0, o)
    sub._stream_ended(0, 0, clean=True)
    _arrive(sub, 0, 3, 3)
    sub._stream_ended(0, 3, clean=False,
                      reset_code=StreamResetCode.DELIVERY_TIMEOUT)
    for o in (6, 7):
        _arrive(sub, 0, 6, o)
    _arrive(sub, 1, 0, 0)
    assert got == [(0, 0), (0, 1), (0, 2), (0, 3), (0, 6), (0, 7)]
    end = _Obj(0, 8)
    end.status = ObjectStatus.END_OF_GROUP
    sub._on_object(end, 0, 0, 0, 6)
    assert got[-1] == (1, 0) and sub.sliced
    assert sub.order.skipped == 0 and sub.order.late == 0
    assert (sub.resets, sub.order.skipped_objects) == (1, 2)


async def test_a_reset_group_counts_as_one_stream():
    got = []
    sub = MsftsTrackSubscriber(object(), 'ns', 't',
                               on_frame=lambda f, g, o: got.append((g, o)))
    _arrive(sub, 0, 0, 0)
    sub._stream_ended(0, 0, clean=False)
    _arrive(sub, 1, 0, 0)
    sub._stream_ended(1, 0, clean=True)
    assert got == [(0, 0), (1, 0)] and not sub.sliced
    assert (sub.resets, sub.order.skipped_objects) == (1, 0)


@pytest.mark.parametrize('budget', [None, 0.4], ids=['hold', 'deadline'])
def test_order_timeout_counts_what_it_passes_over(budget):
    q = MediaOrder(hold_s=0.4, budget_s=budget)
    _push_all(q, [(0, 0, False), (0, 5, False)])
    assert [(g, o) for g, o, _ in q.timeout(0.5)] == [(0, 5)]
    assert (q.skipped, q.skipped_objects, q.short_groups) == (1, 4, 0)
    # Group 0's end and the head of group 1 never arrive.
    _push_all(q, [(1, 3, False)], now=1.0)
    assert [(g, o) for g, o, _ in q.timeout(1.5)] == [(1, 3)]
    assert (q.skipped, q.skipped_objects, q.short_groups) == (2, 7, 1)
    # Group 1 ended; only the head of group 2 is missing.
    q.end_group(1, 1.5)
    _push_all(q, [(2, 2, False)], now=2.0)
    assert [(g, o) for g, o, _ in q.timeout(2.5)] == [(2, 2)]
    assert (q.skipped, q.skipped_objects, q.short_groups) == (3, 9, 1)


async def test_a_timed_out_slice_is_not_fetched_while_it_holds_the_order():
    """With a deadline and repair, the order waits behind a slice reset
    with DELIVERY_TIMEOUT, and nothing FETCHes it meanwhile."""
    got, sent = [], []

    class Session:
        def fetch(self, *a, **kw):
            sent.append(kw)
            raise RuntimeError
    sub = MsftsTrackSubscriber(Session(), 'ns', 't', repair_s=1.0,
                               deadline_s=0.2,
                               on_frame=lambda f, g, o: got.append((g, o)))
    _arrive(sub, 0, 0, 0)
    _arrive(sub, 0, 1, 1)
    end = _Obj(0, 2)
    end.status = ObjectStatus.END_OF_GROUP
    sub._on_object(end, 0, 0, 0, 1)
    got.clear()
    for o in (0, 1):
        _arrive(sub, 1, 0, o)
    _arrive(sub, 1, 8, 8)
    sub._stream_ended(1, 0, clean=False,
                      reset_code=StreamResetCode.DELIVERY_TIMEOUT)
    for o in (4, 5, 6, 7):
        _arrive(sub, 1, 4, o)
    await asyncio.sleep(0.15)
    assert got == [(1, 0), (1, 1)] and not sent
    await asyncio.sleep(0.15)
    assert got == [(1, o) for o in (0, 1, 4, 5, 6, 7, 8)] and not sent
    assert (sub.resets, sub.order.late) == (1, 0)


async def test_the_object_log_says_what_became_of_each_object():
    out = io.StringIO()
    sub = MsftsTrackSubscriber(object(), 'ns', 't', deadline_s=0.05,
                               on_frame=lambda *_a: None)
    sub.object_log = ObjectLog(out)
    sub.order.start_at(1, 0)
    _arrive(sub, 0, 0, 9)                    # before the start
    _arrive(sub, 1, 0, 0)
    _arrive(sub, 1, 2, 2)
    _arrive(sub, 1, 2, 2)                    # a second copy
    bad = _Obj(1, 3)
    bad.payload = b'\x00' * 10
    sub._on_object(bad, 10, 5, 1, 2)
    await asyncio.sleep(0.1)                 # object 1 is passed over
    _arrive(sub, 1, 0, 1)
    rows = [json.loads(ln) for ln in out.getvalue().splitlines()]
    assert [(r['event'], r['group'], r['object'], r.get('reason'))
            for r in rows] == [
        ('received', 0, 9, None), ('discarded', 0, 9, 'early'),
        ('received', 1, 0, None), ('output', 1, 0, None),
        ('received', 1, 2, None), ('discarded', 1, 2, 'duplicate'),
        ('received', 1, 2, None),
        ('received', 1, 3, None), ('discarded', 1, 3, 'rejected'),
        ('output', 1, 2, None),
        ('received', 1, 1, None), ('discarded', 1, 1, 'late')]
    base = {'event', 'track', 'group', 'subgroup', 'object', 'size', 'rx_ns',
            'src'}
    for r in rows:
        assert set(r) == base | {
            'received': set(), 'output': {'at_ns'},
            'discarded': {'at_ns', 'reason'}}[r['event']]
        assert (r['track'], r['src']) == ('t', 'live')
    assert [r['subgroup'] for r in rows if r['object'] == 2] == [2] * 4
    assert next(r for r in rows if r['object'] == 3)['rx_ns'] == 5000
    sub.object_log.close()
    _arrive(sub, 1, 2, 4)
    assert len(out.getvalue().splitlines()) == len(rows)


async def test_a_reset_slice_is_fetched_up_to_the_next():
    sent = []

    class Session:
        def fetch(self, namespace, track, **kw):
            sent.append((kw['start_group'], kw['start_object'],
                         kw['end_group'], kw['end_object']))
            return type('Fetch', (), {'request_id': len(sent)})()

        async def await_fetch_done(self, request_id, timeout=None):
            await asyncio.sleep(3600)

    got = []
    sub = MsftsTrackSubscriber(Session(), 'ns', 't', repair_s=0.5,
                               on_frame=lambda f, g, o: got.append((g, o)))
    for o in range(3):
        _arrive(sub, 0, 0, o)
    _arrive(sub, 0, 3, 3)
    _arrive(sub, 0, 6, 6)
    sub._stream_ended(0, 3, clean=False)
    # The last slice reset: the rest of the group.
    _arrive(sub, 0, 9, 9)
    sub._stream_ended(0, 9, clean=False)
    assert sent == [(0, 4, 0, 6), (0, 10, 0, 0)]
    for o in (4, 5):
        m = _Obj(0, o)
        m.subgroup_id = 3
        sub._on_fetch_object(sub.session, m, TS_PACKET, 0, 1)
    assert got == [(0, o) for o in range(7)]
    for t in asyncio.all_tasks() - {asyncio.current_task()}:
        t.cancel()


async def test_ha_settles_a_hole_in_an_earlier_slice_of_the_group():
    feeds = broadcast.MsftsFeeds(broadcast.MERGE, ['a', 'b'])
    ended = []

    class Track(MsftsTrackSubscriber):
        def _stream_ended(self, g, sg, clean=True, reset_code=0):
            ended.append((g, sg, clean))
    out = Track(object(), 'ns', 't')
    feeds.track = out
    out.sliced = True
    feeds._holes[(0, 3)] = 4
    feeds._fill(type('F', (), {'copies': 0, 'won': 0, 'key': 'b'})(),
                (0, 6), 6)
    assert ended == [(0, 3, False)] and not feeds._holes
    feeds.close()


# -- merge ------------------------------------------------------------------

def test_a_joining_feed_opens_a_slice_at_its_start():
    m = ObjectMerge()
    for o in range(4):
        assert m.take('a', 5, 0, o)
    m.add('b')
    # Ahead, partway into group 6: its slice 6.3 from its start...
    assert m.take('b', 6, 3, 3)
    # ...but not slice 6.6 partway in.
    assert not m.take('b', 6, 6, 7)
    assert [o for o in range(3) if m.take('a', 6, 0, o)] == [0, 1, 2]
    assert not m.take('a', 6, 3, 3)
    assert [o for o in range(6, 9) if m.take('a', 6, 6, o)] == [6, 7, 8]


@pytest.mark.parametrize('seed', range(20))
def test_no_sliced_object_is_skipped_or_repeated(seed):
    import random
    rnd = random.Random(seed)
    groups, per, width = 10, 9, 3
    lag = rnd.uniform(0.5, 4.0)
    events = []

    def stream(feed, lo, hi, late):
        for n in range(lo, hi):
            g, o = divmod(n, per)
            sg = o - o % width
            events.append((n + late + rnd.uniform(0, 0.4), 0, feed, g, sg, o))
            if o % width == width - 1:
                events.append((n + late + 0.5, 1, feed, g, sg, None))

    stream('a', 0, groups * per, lag)
    lo, hi = sorted(rnd.sample(range(per, groups * per - per), 2))
    events.append((lo - 0.01, -1, 'b', None, None, None))
    stream('b', lo, hi, 0.0)
    events.append((hi + lag + 1 + per, 2, 'b', None, None, None))
    m = ObjectMerge()
    ended = m.ended = set()
    live = {'a'}
    taken = defaultdict(list)
    for _t, kind, feed, g, sg, o in sorted(events, key=lambda e: e[:2]):
        if kind == -1:
            m.add(feed)
            live.add(feed)
        elif kind == 2:
            live.discard(feed)
            assert m.drop(feed) == []
        elif kind == 1:
            if m.end(feed, g, sg, True, live.__contains__):
                ended.add((g, sg))
        elif m.take(feed, g, sg, o):
            taken[(g, sg)].append(o)
    assert dict(taken) == {(g, s): list(range(s, s + width))
                           for g in range(groups) for s in range(0, per, width)}



def test_order_cut_goes_on_at_a_slice_of_a_later_group():
    q = PacketOrder()
    _push_all(q, [(0, 0, False), (0, 1, False)])
    assert _push_all(q, [(2, 5, True), (2, 6, False)]) == []
    got = [(g, o) for g, o, _ in q.cut(0, 2, 0.0)]
    assert got == [(2, 5), (2, 6)]
    assert (q.skipped_objects, q.short_groups) == (5, 1)
