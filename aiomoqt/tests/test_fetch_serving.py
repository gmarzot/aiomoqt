"""A PublishedTrack answers FETCH from its object history (§10.12):
standalone by name, joining against its subscription, refusing with
INVALID_RANGE or INVALID_JOINING_REQUEST_ID, and reporting LARGEST_OBJECT
in its replies (§10.2.11)."""
import asyncio
import contextlib
import gc
import time

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.delivery import (
    _SLACK_MAX, MAX_OBJECT_ID, OBJECT_RECORD_BYTES, FanoutDelivery,
    ObjectHistory, properties_charge, retained_object_bytes,
)
from aiomoqt.media.msfts import MsftsTrackPublisher, PcrTimestamps
from aiomoqt.messages.data import FETCH_FLAGS_END_UNKNOWN
from aiomoqt.server import MOQTServer
from aiomoqt.track import PublishedTrack
from aiomoqt.types import (
    FetchType, GroupOrder, MOQTMessageType, MOQTRequestError, ParamType,
    RequestErrorCode, StreamResetCode,
)

from aiomoqt.tests._certs import CERT, KEY, requires_certs


# -- ObjectHistory ------------------------------------------------------

def _filled(groups=3, objects=2, size=10, cap=1 << 20):
    h = ObjectHistory(cap, slack=0)
    for g in range(groups):
        for o in range(objects):
            h.add(g, o, bytes([g, o]) * (size // 2))
    return h


def _locations(objects):
    return [(o.group_id, o.object_id) for o in objects]


def test_history_serves_groups_in_either_order():
    h = _filled()
    assert _locations(h.fetch((0, 1), (2, 0))) == [(0, 1), (1, 0), (1, 1), (2, 0)]
    assert _locations(h.fetch((0, 0), (2, 1), descending=True)) == [
        (2, 0), (2, 1), (1, 0), (1, 1), (0, 0), (0, 1)]


def test_history_keeps_the_first_record_of_a_location():
    h = ObjectHistory(1 << 20)
    h.add(0, 0, b"first")
    h.add(0, 0, b"second")
    assert [o.payload for o in h.fetch((0, 0), (0, 0))] == [b"first"]


@pytest.mark.parametrize("descending", [False, True])
def test_dropped_objects_are_marked_unknown(descending):
    h = _filled(cap=4 * (10 + OBJECT_RECORD_BYTES))           # room for 4 of the 6 objects
    assert len(h) == 4 and h.evicted_through == (0, 1)
    got = h.fetch((0, 0), (2, 1), descending=descending)
    marker = got[-1] if descending else got[0]
    assert marker.end_of_range == FETCH_FLAGS_END_UNKNOWN
    assert (marker.group_id, marker.object_id) == (0, 1)
    assert sorted(_locations(o for o in got if o.end_of_range is None)) == [
        (1, 0), (1, 1), (2, 0), (2, 1)]


def test_out_of_order_adds_evict_oldest_first_and_track_the_largest():
    # Parallel subgroups publish a group's objects out of id order.
    h = ObjectHistory(3 * (10 + OBJECT_RECORD_BYTES), slack=0)
    for loc in [(0, 1), (0, 0), (0, 3), (0, 2), (1, 0)]:
        h.add(*loc, b"x" * 10)
    assert len(h) == 3 and h.evicted_through == (0, 1)
    got = h.fetch((0, 0), (1, 0))
    assert got[0].end_of_range == FETCH_FLAGS_END_UNKNOWN
    assert _locations(got[1:]) == [(0, 2), (0, 3), (1, 0)]


def test_a_duplicate_of_a_dropped_location_is_not_served():
    h = ObjectHistory(2 * (10 + OBJECT_RECORD_BYTES), slack=0)
    h.add(0, 0, b"a" * 10)
    h.add(0, 1, b"b" * 10)
    h.add(0, 0, b"c" * 10)                  # pushes out the first (0, 0)
    assert h.evicted_through == (0, 0)
    assert _locations(h.fetch((0, 1), (0, 1))) == [(0, 1)]
    assert [o.end_of_range for o in h.fetch((0, 0), (0, 0))] == [
        FETCH_FLAGS_END_UNKNOWN]


def test_a_whole_group_fetch_of_an_evicted_group_ends_at_a_valid_location():
    # The open end of a whole-group FETCH is (g, 1 << 62), past the
    # RFC 9000 varint; the marker ends at the largest Object ID instead.
    h = ObjectHistory(4000)
    for g in range(10):
        for o in range(5):
            h.add(g, o, b"x" * 100, subgroup_id=None)
    assert h.evicted_through > (2, 4)
    marker, = h.fetch((2, 0), (2, 1 << 62))
    assert marker.end_of_range == FETCH_FLAGS_END_UNKNOWN
    assert (marker.group_id, marker.object_id) == (2, MAX_OBJECT_ID)
    assert marker._serialize_d16().data.hex() == "410c" "02" + "ff" * 8


def test_a_whole_group_marker_ends_at_the_groups_last_held_object():
    # Group 1 is published first, so it is the oldest and goes first.
    h = ObjectHistory(3 * (10 + OBJECT_RECORD_BYTES), slack=0)
    for loc in [(1, 0), (0, 0), (0, 1), (0, 2)]:
        h.add(*loc, b"x" * 10)
    assert h.evicted_through == (1, 0) and h.last_object(0) == 2
    got = h.fetch((0, 0), (0, 1 << 62))
    assert (got[0].group_id, got[0].object_id) == (0, 2)
    assert got[0].end_of_range == FETCH_FLAGS_END_UNKNOWN


def test_last_object_is_the_largest_held_in_the_group():
    h = _filled(groups=2, objects=3)
    assert h.last_object(1) == 2 and h.last_object(5) is None


def test_history_resolves_extensions_and_marks_datagrams():
    h = ObjectHistory(1 << 20)
    h.add(0, 0, b"x", subgroup_id=None, extensions=lambda s: {6: s})
    obj, = h.fetch((0, 0), (0, 0), "peer")
    assert obj.datagram and obj.extensions == {6: "peer"}



def _charged(h):
    return sum(retained_object_bytes(r[2], r[3])
               for g in h._groups.values() for _, r in g.held())


def test_the_oldest_group_goes_whole_when_the_excess_covers_it():
    cost = 10 + OBJECT_RECORD_BYTES
    h = ObjectHistory(4 * cost, slack=0)
    for loc in [(0, 0), (0, 1), (1, 0), (1, 1)]:
        h.add(*loc, b"x" * 10)
    h.add(2, 0, b"y" * (2 * cost - OBJECT_RECORD_BYTES))  # charged 2 records
    assert list(h._groups) == [1, 2] and h.evicted_through == (0, 1)
    assert h.bytes == _charged(h) == 4 * cost


def test_eviction_takes_records_only_from_the_oldest_group():
    cost = 10 + OBJECT_RECORD_BYTES
    h = ObjectHistory(5 * cost, slack=0)
    for g in range(2):
        for o in range(3):
            h.add(g, o, b"x" * 10)
    assert [(g, x.head) for g, x in h._groups.items()] == [(0, 1), (1, 0)]
    assert h.evicted_through == (0, 0)
    h.add(2, 0, b"x" * 10)
    assert [(g, x.head) for g, x in h._groups.items()] == [(0, 2), (1, 0), (2, 0)]
    assert h.evicted_through == (0, 1) and len(h) == 5


def test_bytes_follow_retained_object_bytes():
    h = ObjectHistory(4000)
    for i in range(40):
        props = ({0x10: i, 0x09: b"\x20", 0x0B: "abc"} if i % 3 == 0
                 else {0x10: i} if i % 3 == 1 else None)
        h.add(i // 4, i % 4, b"p" * (i * 7), extensions=props)
        cost = retained_object_bytes(b"p" * (i * 7), props)
        assert h.bytes == _charged(h) <= 4000 + max(4000 // 8, cost)


def test_a_given_charge_is_used_as_the_properties_share():
    h = ObjectHistory(1 << 20)
    props = {0x10: 5}
    h.add(0, 0, b"x" * 10, extensions=props,
          charge=properties_charge(props))
    assert h.bytes == retained_object_bytes(b"x" * 10, props)


def test_eviction_runs_once_per_slack():
    cost = 10 + OBJECT_RECORD_BYTES
    cap = 80 * cost
    h = ObjectHistory(cap)                  # slack: cap // 8 = 10 records
    evictions = 0
    for o in range(1000):
        before = len(h)
        h.add(o // 20, o % 20, b"x" * 10)
        if len(h) <= before:
            evictions += 1
            assert h.bytes <= cap - cap // 8
        assert h.bytes == _charged(h) <= cap + cap // 8
    assert 40 <= evictions <= 50


def test_properties_are_held_as_given():
    h = ObjectHistory(1 << 20)
    props = {0x10: 7}
    h.add(0, 0, b"x", extensions=props, priority=9)
    h.add(0, 1, b"y", priority=200)
    a, b = h.fetch((0, 0), (0, 1))
    assert a.extensions is props
    assert (a.publisher_priority, b.publisher_priority) == (9, 200)


def test_a_long_group_compacts_its_evicted_records():
    h = ObjectHistory(10 * (10 + OBJECT_RECORD_BYTES), slack=0)
    for o in range(5000):
        h.add(0, o, b"x" * 10)
    grp = h._groups[0]
    assert len(h) == 10 and len(grp.records) <= 2100
    assert h.last_object(0) == 4999 and h.evicted_through == (0, 4989)
    assert _locations(h.fetch((0, 4990), (0, 4999))) == [
        (0, o) for o in range(4990, 5000)]


# A large FETCH history of 7-packet mpeg2ts objects.
_LARGE = 75_000_000
_TS_OBJECT = bytes(7 * 188)


def test_a_large_history_evicts_in_bounded_batches():
    evicts = []

    class Timed(ObjectHistory):
        __slots__ = ()

        def _evict(self, cap):
            held, t0 = self.bytes, time.perf_counter()
            super()._evict(cap)
            evicts.append((held - self.bytes, time.perf_counter() - t0))

    h = Timed(_LARGE)
    cost = OBJECT_RECORD_BYTES + len(_TS_OBJECT)
    for o in range(2 * _LARGE // cost):
        h.add(o // 3800, o % 3800, _TS_OBJECT)
        assert h.bytes <= _LARGE + _SLACK_MAX
    assert len(evicts) > 10
    assert max(n for n, _ in evicts) <= 2 * (_SLACK_MAX + cost)
    assert max(s for _, s in evicts) < 0.05


async def _msfts_history(objects, frindell):
    """The FETCH history of an mpeg2ts track whose produce() numbered
    `objects` objects, groups of 1000; the capture times used."""
    t = MsftsTrackPublisher(None, "ns", "program-1",
                            fetch_history_bytes=_LARGE)
    if frindell:
        t.frindell = PcrTimestamps(0, 1_000_000)
    t._subs[0]._generating = True
    out = FanoutDelivery()
    out.on_write = t._on_produced
    production = asyncio.ensure_future(t.produce(out))
    captured = [2_000_000 + 400 * i for i in range(objects)]
    for i, at in enumerate(captured):
        await t.send_frame(_TS_OBJECT, key_frame=i % 1000 == 0,
                           capture_us=at)
    await t.finish()
    await production
    return t, captured


@pytest.mark.parametrize("frindell", [False, True], ids=["plain", "mapped"])
async def test_mpeg2ts_history_holds_no_frame_for_the_collector(frindell):
    # Records hold no frame: at most the properties dict for the cyclic GC.
    t, captured = await _msfts_history(20_000, frindell)
    h = t._history
    gc.collect()
    recs = [r for g in h._groups.values() for _, r in g.held()]
    assert len(recs) == len(captured)
    for r in recs:
        if frindell:
            assert r[3].__class__ is dict
            walked = [o for o in gc.get_referents(r) if gc.is_tracked(o)]
            assert walked in ([], [r[3]])
        else:
            assert r[3] is None and not gc.is_tracked(r)
    got = h.fetch((3, 0), (4, 999))
    assert [(o.group_id, o.object_id) for o in got] == [
        (g, o) for g in (3, 4) for o in range(1000)]
    for o in got:
        at = captured[o.group_id * 1000 + o.object_id]
        assert o.payload == _TS_OBJECT
        assert o.extensions == (t.frindell.object_properties(
            o.group_id, o.object_id, at) if frindell else None)

# -- over a real session -------------------------------------------------

_BASE_PORT = 16200
_NS = "fetch/serve"
_SIZES = {"video": 300, "audio": 100}
_GROUP = 5
_TRANSPORTS = pytest.mark.parametrize("use_quic", [True, False],
                                      ids=["quic", "wt"])


def _port(case: int, use_quic: bool) -> int:
    return _BASE_PORT + 2 * case + (not use_quic)


@contextlib.asynccontextmanager
async def _loopback(port, use_quic, prefill=3, draft=18, held_groups=None,
                    history=True):
    """The client publishes video and audio under _NS, each with `prefill`
    groups already published; yields (tracks, server session, fetched),
    the server being the side that subscribes and fetches. `fetched` maps
    a FETCH request id to the objects it delivered. `held_groups` bounds
    each track's history to that many groups."""
    peer = asyncio.get_running_loop().create_future()
    fetched: dict = {}

    async def _on_publish_namespace(session, msg):
        session.on_fetch_object = (
            lambda obj, _n, _ts, rid: fetched.setdefault(rid, []).append(obj))
        session.publish_namespace_ok(msg)
        if not peer.done():
            peer.set_result(session)

    server = MOQTServer(host="localhost", port=port, certificate=CERT,
                        private_key=KEY, path="/", use_quic=use_quic,
                        supported_drafts=draft)
    server.register_handler(MOQTMessageType.PUBLISH_NAMESPACE,
                            _on_publish_namespace)
    quic_server = await server.serve()
    try:
        client = MOQTClient("localhost", port, path="/", use_quic=use_quic,
                            verify_tls=False, supported_drafts=draft)
        async with client.connect() as pub:
            await pub.client_session_init()
            tracks = {}
            for name, size in _SIZES.items():
                # Each object also carries one integer property: 16 B.
                held = (0 if not history else 1 << 20 if held_groups is None
                        else held_groups * _GROUP
                        * (size + 16 + OBJECT_RECORD_BYTES))
                track = PublishedTrack(pub, namespace=_NS, trackname=name,
                                       object_size=size, group_size=_GROUP,
                                       rate=200, fetch_history_bytes=held)
                if prefill:
                    track.prefill(prefill)
                track.attach()
                tracks[name] = track
            await pub.publish_namespace(namespace=_NS, wait_response=True)
            yield tracks, await asyncio.wait_for(peer, 5.0), fetched
    finally:
        quic_server.close()


async def _fetch(rx, fetched, request):
    ok = await request
    assert await rx.await_fetch_done(ok.request_id, timeout=5)
    return ok, fetched.get(ok.request_id, [])


async def _refusal(request) -> int:
    with pytest.raises(MOQTRequestError) as err:
        await request
    assert err.value.response is not None, "timed out, no reply"
    return err.value.error_code


@requires_certs
@_TRANSPORTS
@pytest.mark.parametrize("order", [GroupOrder.ASCENDING, GroupOrder.DESCENDING])
async def test_standalone_fetch_serves_the_track_it_names(use_quic, order):
    async with _loopback(_port(order == GroupOrder.DESCENDING, use_quic),
                         use_quic) as (tracks, rx, fetched):
        for name, size in _SIZES.items():
            # End Location {2, 0}: the whole of group 2.
            ok, objs = await _fetch(rx, fetched, rx.fetch(
                _NS, name, start_group=0, start_object=3, end_group=2,
                end_object=0, group_order=order, wait_response=True))
            assert (ok.largest_group_id, ok.largest_object_id) == (2, _GROUP)
            groups = [0, 1, 2] if order == GroupOrder.ASCENDING else [2, 1, 0]
            want = [(g, o) for g in groups for o in range(_GROUP)
                    if (g, o) >= (0, 3)]
            assert _locations(objs) == want
            assert {len(o.payload) for o in objs} == {size}
        assert rx._close_err is None


@requires_certs
@_TRANSPORTS
async def test_joining_fetch_ends_at_the_joining_location(use_quic):
    async with _loopback(_port(2, use_quic), use_quic) as (tracks, rx, fetched):
        sub_ok, fetch_ok = await rx.join(
            namespace=_NS, track_name="video", joining_start=1,
            fetch_type=FetchType.RELATIVE_JOINING, wait_response=True)
        assert (sub_ok.largest_group_id, sub_ok.largest_object_id) == (2, 4)
        assert (fetch_ok.largest_group_id, fetch_ok.largest_object_id) == (2, 5)
        assert await rx.await_fetch_done(fetch_ok.request_id, timeout=5)
        assert _locations(fetched[fetch_ok.request_id]) == [
            (g, o) for g in (1, 2) for o in range(_GROUP)]
        # Live objects number on from the prefilled groups.
        for _ in range(100):
            if tracks["video"]._largest[0] >= 3:
                break
            await asyncio.sleep(0.02)
        assert tracks["video"]._largest[0] >= 3
        assert tracks["audio"]._largest == (2, 4)


@requires_certs
@_TRANSPORTS
async def test_fetch_refusals(use_quic):
    async with _loopback(_port(3, use_quic), use_quic) as (tracks, rx, _):
        assert await _refusal(rx.fetch(
            _NS, "video", start_group=3, start_object=0, end_group=4,
            end_object=0, wait_response=True)) == RequestErrorCode.INVALID_RANGE
        assert await _refusal(rx.fetch(
            _NS, "nope", start_group=0, start_object=0, end_group=1,
            end_object=0, wait_response=True)) == RequestErrorCode.NOT_SUPPORTED
        # A subscription with Forward State 0 has no Joining Location.
        sub = await rx.subscribe(_NS, "audio", forward=0, wait_response=True)
        assert await _refusal(rx.joining_fetch(
            sub.request_id, joining_start=0, wait_response=True)) \
            == RequestErrorCode.INVALID_RANGE
        assert await _refusal(rx.joining_fetch(
            999, joining_start=0, wait_response=True)) \
            == RequestErrorCode.INVALID_JOINING_REQUEST_ID
        assert rx._close_err is None


@requires_certs
@_TRANSPORTS
@pytest.mark.parametrize("draft", [16, 18])
async def test_a_whole_group_fetch_of_an_evicted_group_completes(use_quic,
                                                                 draft):
    # Each history has dropped group 0; FETCH it whole (End {0, 0}).
    async with _loopback(_port(8 + (draft == 18), use_quic), use_quic,
                         draft=draft, held_groups=1) as (tracks, rx, fetched):
        gaps = []
        rx.on_fetch_gap = lambda obj, rid: gaps.append(
            (rid, obj.end_of_range, obj.group_id, obj.object_id))
        for name in _SIZES:
            assert tracks[name]._history.evicted_through[0] == 1
            ok, objs = await _fetch(rx, fetched, rx.fetch(
                _NS, name, start_group=0, start_object=0, end_group=0,
                end_object=0, wait_response=True))
            assert objs == []
            assert gaps[-1] == (ok.request_id, FETCH_FLAGS_END_UNKNOWN, 0,
                                MAX_OBJECT_ID)
        assert len(gaps) == len(_SIZES)
        assert rx._close_err is None


@requires_certs
@_TRANSPORTS
@pytest.mark.parametrize("draft", [16, 18])
async def test_an_end_equal_to_the_start_is_an_empty_range(use_quic, draft):
    # §10.12.3: End is the last Object plus one and may equal Start.
    async with _loopback(_port(13 + (draft == 18), use_quic), use_quic,
                         draft=draft) as (tracks, rx, fetched):
        for name in _SIZES:
            ok, objs = await _fetch(rx, fetched, rx.fetch(
                _NS, name, start_group=1, start_object=2, end_group=1,
                end_object=2, wait_response=True))
            assert objs == []
            assert (ok.largest_group_id, ok.largest_object_id) == (1, 2)
            assert not ok.end_of_track
            # End before Start is still refused.
            assert await _refusal(rx.fetch(
                _NS, name, start_group=1, start_object=2, end_group=1,
                end_object=1, wait_response=True)) \
                == RequestErrorCode.INVALID_RANGE
            # One past Start is its one object.
            ok, objs = await _fetch(rx, fetched, rx.fetch(
                _NS, name, start_group=1, start_object=2, end_group=1,
                end_object=3, wait_response=True))
            assert _locations(objs) == [(1, 2)]
            # End object 0 is still the whole group, also from its start.
            ok, objs = await _fetch(rx, fetched, rx.fetch(
                _NS, name, start_group=1, start_object=0, end_group=1,
                end_object=0, wait_response=True))
            assert _locations(objs) == [(1, o) for o in range(_GROUP)]
        assert rx._close_err is None


@requires_certs
@_TRANSPORTS
@pytest.mark.parametrize("draft", [16, 18, 22])
async def test_a_track_without_history_refuses_fetch(use_quic, draft):
    port = _port(10 + [16, 18, 22].index(draft), use_quic)
    async with _loopback(port, use_quic, prefill=0, draft=draft,
                         history=False) as (tracks, rx, _):
        assert tracks["video"]._history is None
        sub = await rx.subscribe(_NS, "video", wait_response=True)
        for _ in range(100):
            if tracks["video"]._largest is not None:
                break
            await asyncio.sleep(0.02)
        assert tracks["video"]._largest is not None
        assert await _refusal(rx.fetch(
            _NS, "video", start_group=0, start_object=0, end_group=0,
            end_object=0, wait_response=True)) == RequestErrorCode.NOT_SUPPORTED
        if draft < 20:
            assert await _refusal(rx.joining_fetch(
                sub.request_id, joining_start=0, wait_response=True)) \
                == RequestErrorCode.NOT_SUPPORTED
        else:
            # A joining fetch is a fill: the update stands, and the fill
            # stream is opened and reset (d22 §3.4).
            ok = await rx.joining_fetch(sub.request_id, joining_start=0,
                                        wait_response=True)
            assert ok.request_id is not None
        assert rx._close_err is None


@requires_certs
@_TRANSPORTS
async def test_an_empty_track_refuses_fetch(use_quic):
    async with _loopback(_port(4, use_quic), use_quic, prefill=0) as (_, rx, __):
        assert await _refusal(rx.fetch(
            _NS, "video", start_group=0, start_object=0, end_group=1,
            end_object=0, wait_response=True)) == RequestErrorCode.INVALID_RANGE


@requires_certs
@_TRANSPORTS
async def test_replies_carry_the_largest_object(use_quic):
    async with _loopback(_port(5, use_quic), use_quic) as (tracks, rx, _):
        status = await rx.track_status(_NS, "audio", wait_response=True)
        assert status.parameters[ParamType.LARGEST_OBJECT] == (2, 4)
        sub = await rx.subscribe(_NS, "audio", forward=0, wait_response=True)
        update = await rx.request_update(sub.request_id, forward=1,
                                         wait_response=True)
        assert update.parameters[ParamType.LARGEST_OBJECT] == (2, 4)
        # The update set the Joining Location: a joining FETCH ends there.
        ok = await rx.joining_fetch(sub.request_id, joining_start=0,
                                    wait_response=True)
        assert (ok.largest_group_id, ok.largest_object_id) == (2, 5)


async def test_serve_fetch_resets_its_stream_when_cancelled():
    from aiomoqt.context import profile_for
    from aiomoqt.messages.data import FetchObject
    from aiomoqt.protocol import _MOQTSessionMixin

    class _Stub:
        _profile = profile_for(18)
        _served_fetch_streams = None
        written, resets, fins = [], [], []

        async def open_uni_stream(self):
            return 9

        def stream_write(self, sid, data, end_stream=False):
            self.written.append(sid)

        async def stream_write_drain(self, sid, data, end_stream=False):
            await asyncio.Event().wait()

        def stream_reset(self, sid, code):
            self.resets.append((sid, code))

        def stream_fin(self, sid):
            self.fins.append(sid)

    stub = _Stub()
    serve = asyncio.ensure_future(_MOQTSessionMixin.serve_fetch(
        stub, 1, [FetchObject(group_id=0, object_id=0, payload=b"x")]))
    await asyncio.sleep(0)
    serve.cancel()
    with pytest.raises(asyncio.CancelledError):
        await serve
    assert stub.resets == [(9, StreamResetCode.CANCELLED)] and stub.fins == []


def _fetch_stub(draft):
    """A session for serve_fetch() that records its stream operations."""
    from aiomoqt.context import profile_for

    class _Stub:
        _profile = profile_for(draft)
        _served_fetch_streams = None

        def __init__(self):
            self.written, self.resets, self.fins = [], [], []

        async def open_uni_stream(self):
            return 9

        async def stream_write_drain(self, sid, data, end_stream=False):
            self.written.append(bytes(data))

        def stream_reset(self, sid, code):
            self.resets.append((sid, code))

        def stream_fin(self, sid):
            self.fins.append(sid)
    return _Stub()


@pytest.mark.parametrize("draft,served", [(16, 2), (18, 2),
                                           (20, 2), (22, 2)])
async def test_serve_fetch_drops_object_status_where_fetch_has_none(draft,
                                                                    served):
    # Objects delivered by FETCH carry no Object Status, so a cached
    # END_OF_GROUP is not one of them.
    from aiomoqt.messages.data import FetchObject
    from aiomoqt.protocol import _MOQTSessionMixin
    from aiomoqt.types import ObjectStatus
    stub = _fetch_stub(draft)
    await _MOQTSessionMixin.serve_fetch(stub, 1, [
        FetchObject(group_id=0, object_id=0, payload=b"x"),
        FetchObject(group_id=0, object_id=1, status=ObjectStatus.END_OF_GROUP),
        FetchObject(group_id=1, object_id=0, payload=b"y")])
    assert len(stub.written) == 1 + served
    assert stub.fins == [9] and stub.resets == []


async def test_serve_fetch_resets_its_stream_when_serving_fails():
    from aiomoqt.messages.data import FetchObject
    from aiomoqt.protocol import _MOQTSessionMixin

    def _objects():
        yield FetchObject(group_id=0, object_id=0, payload=b"x")
        raise RuntimeError("cache gone")

    stub = _fetch_stub(22)
    with pytest.raises(RuntimeError):
        await _MOQTSessionMixin.serve_fetch(stub, 1, _objects())
    assert stub.resets == [(9, StreamResetCode.INTERNAL_ERROR)]
    assert stub.fins == []


@requires_certs
@_TRANSPORTS
async def test_a_cancelled_fetch_resets_its_data_stream(use_quic):
    # §5.2: STOP_SENDING on the request stream; the publisher resets both
    # streams. Writes are stalled so the data stream is still open.
    async with _loopback(_port(6, use_quic), use_quic) as (tracks, rx, _):
        pub = tracks["video"].session
        stalled = asyncio.Event()

        async def _stall(stream_id, data, end_stream=False, **kw):
            stalled.set()
            await asyncio.Event().wait()
        pub.stream_write_drain = _stall
        resets = []
        reset = pub.stream_reset
        pub.stream_reset = lambda sid, code=0: (resets.append(int(code)),
                                                reset(sid, code))
        ok = await rx.fetch(_NS, "video", start_group=0, start_object=0,
                            end_group=2, end_object=0, wait_response=True)
        await asyncio.wait_for(stalled.wait(), 5)
        rx.stream_stop_sending(rx._bidi_streams[ok.request_id], 1)
        assert await rx.await_fetch_done(ok.request_id, timeout=5) is False
        assert StreamResetCode.CANCELLED in resets
        assert pub._close_err is None and rx._close_err is None


@requires_certs
@_TRANSPORTS
async def test_publish_carries_the_largest_object_and_joining_location(use_quic):
    # §10.2.11: PUBLISH carries LARGEST_OBJECT once objects exist, and
    # §5.1: it is the Joining Location of that subscription.
    port = _port(7, use_quic)
    publishes: asyncio.Queue = asyncio.Queue()
    fetched: dict = {}

    async def _on_publish(session, msg):
        session.on_fetch_object = (
            lambda obj, _n, _ts, rid: fetched.setdefault(rid, []).append(obj))
        await publishes.put((session, msg))

    server = MOQTServer(host="localhost", port=port, certificate=CERT,
                        private_key=KEY, path="/", use_quic=use_quic,
                        supported_drafts=18)
    server.register_handler(MOQTMessageType.PUBLISH, _on_publish)
    quic_server = await server.serve()
    try:
        client = MOQTClient("localhost", port, path="/", use_quic=use_quic,
                            verify_tls=False, supported_drafts=18)
        async with client.connect() as pub:
            await pub.client_session_init()
            tracks = {}
            for name, groups in (("video", 3), ("audio", 1)):
                track = PublishedTrack(pub, namespace=_NS, trackname=name,
                                       object_size=_SIZES[name],
                                       group_size=_GROUP, rate=200,
                                       fetch_history_bytes=1 << 20)
                track.prefill(groups)
                await track.publish()
                tracks[name] = track
            got = {}
            for _ in tracks:
                rx, msg = await asyncio.wait_for(publishes.get(), 5.0)
                got[msg.track_name] = (rx, msg)
            for name, largest in ((b"video", (2, 4)), (b"audio", (0, 4))):
                msg = got[name][1]
                assert (msg.largest_group_id, msg.largest_object_id) == largest
            rx, msg = got[b"video"]
            rx.publish_ok(msg, forward=1)
            for _ in range(100):
                if tracks["video"].forward:
                    break
                await asyncio.sleep(0.01)
            ok = await rx.joining_fetch(msg.request_id, joining_start=0,
                                        wait_response=True)
            assert (ok.largest_group_id, ok.largest_object_id) == (2, _GROUP)
            assert await rx.await_fetch_done(ok.request_id, timeout=5)
            assert _locations(fetched[ok.request_id]) == [
                (2, o) for o in range(_GROUP)]
    finally:
        quic_server.close()
