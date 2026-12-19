"""A FETCH the relay's cache covers only in part: the cached objects, plus
what the publisher holds of the spans the cache lacks, in Location order.
Standalone and joining, d18 range and d22 location filter, raw QUIC and
WebTransport, two tracks per session."""
import asyncio
import logging

import pytest

from aiomoqt.messages.params import U64_MAX, LocationFilter
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.track import PublishedTrack
from aiomoqt.types import FetchType, ObjectStatus, RequestErrorCode

from aiomoqt.tests._certs import requires_certs
from aiomoqt.tests._mcp import via_relay
from aiomoqt.tests._relay_wait import until_published

pytestmark = requires_certs

NS = "gap/fill"
GROUP = 10
GROUPS = 4
SIZES = {"video": 64, "audio": 32}
DRAFTS = (18, 22)
CASES = pytest.mark.parametrize(
    "draft, use_quic", [(d, q) for d in DRAFTS for q in (True, False)],
    ids=[f"d{d}-{'quic' if q else 'wt'}" for d in DRAFTS
         for q in (True, False)])
ALL = [(g, o) for g in range(GROUPS) for o in range(GROUP)]
CACHED = b"C"


def _port(case, draft, use_quic):
    return 47400 + 4 * case + 2 * DRAFTS.index(draft) + (not use_quic)


class _FetchOnly(PublishedTrack):
    """History and a Largest, nothing sent on a subscription."""

    async def _start_generating(self, session, trigger, sub=None):
        return None


def _published(session, name, refuse=False):
    track = _FetchOnly(session, NS, name, group_size=GROUP,
                       object_size=SIZES[name], fetch_history_bytes=1 << 20)
    track.prefill(GROUPS)
    asked = []
    serve = track._on_fetch

    async def spy(sess, msg):
        asked.append(relay._fetch_range(msg, None))
        if refuse:
            sess.fetch_error(request_id=msg.request_id,
                             error_code=RequestErrorCode.INTERNAL_ERROR,
                             reason="no history")
            return
        await serve(sess, msg)
    track._on_fetch = spy
    return track, asked


def _cache(name, holes):
    """The relay holds every published object but `holes`."""
    t = relay._tracks[(relay._ns_tuple(NS), name.encode())]
    for g, o in ALL:
        if (g, o) not in holes:
            t._remember(g, 0, o, CACHED * SIZES[name], None, 128,
                        ObjectStatus.NORMAL)
    return t


async def _setup(connect, holes, refuse=False):
    pub = await connect()
    tracks = {n: _published(pub, n, refuse) for n in SIZES}
    for track, _ in tracks.values():
        await track.publish()
    await until_published(NS, list(SIZES))
    for name in SIZES:
        _cache(name, holes)
    return {n: asked for n, (_, asked) in tracks.items()}


class _Rx:
    def __init__(self, session):
        self.session = session
        self.objects: dict = {}
        session.on_fetch_object = (
            lambda obj, _n, _ts, rid: self.objects.setdefault(rid, [])
            .append(obj))

    async def done(self, request_id):
        assert await self.session.await_fetch_done(request_id, timeout=8)
        return self.objects.get(request_id, [])


def _span(start, end):
    return [loc for loc in ALL if start <= loc <= end]


def _check(objs, name, want, holes):
    """Objects at `want`, in order, each from the cache unless a hole."""
    assert [(o.group_id, o.object_id) for o in objs] == want
    for o in objs:
        cached = bytes(o.payload) == CACHED * SIZES[name]
        assert cached == ((o.group_id, o.object_id) not in holes), (
            name, o.group_id, o.object_id)
        if not cached:
            assert bytes(o.payload).startswith(
                f"{o.group_id}.{o.object_id}".encode())


async def _fetch(rx, name, start, end, draft):
    """A standalone FETCH of [start, end], both inclusive."""
    if draft >= 20:
        kw = {"location_filter": LocationFilter.absolute(
            start[0], start[1], end[0], end[1])}
    else:
        kw = {"start_group": start[0], "start_object": start[1],
              "end_group": end[0], "end_object": end[1] + 1}
    req = rx.session.fetch(NS, name, **kw)
    return await rx.done(req.request_id)


# (holes, FETCH start, end, upstream spans asked)
SHAPES = {
    "middle": ({(1, 4), (1, 5)}, (1, 0), (1, 9), [((1, 4), (1, 5))]),
    "several": ({(0, 3), (2, 2), (2, 3), (3, 7)}, (0, 0), (3, 9),
                [((0, 3), (0, 3)), ((2, 2), (2, 3)), ((3, 7), (3, 7))]),
    "start-and-end": ({(1, 0), (1, 1), (2, 4), (2, 5)}, (1, 0), (2, 5),
                      [((1, 0), (1, 1)), ((2, 4), (2, 5))]),
    "group-boundary": ({(1, 8), (1, 9), (2, 0), (2, 1)}, (1, 0), (2, 9),
                       [((1, 8), (2, 1))]),
}


@CASES
@pytest.mark.parametrize("shape", list(SHAPES))
async def test_fetch_fills_what_the_cache_lacks(draft, use_quic, shape):
    holes, start, end, spans = SHAPES[shape]
    case = list(SHAPES).index(shape)
    async with via_relay(_port(case, draft, use_quic), use_quic,
                         draft) as connect:
        asked = await _setup(connect, holes)
        rx = _Rx(await connect())
        got = await asyncio.gather(*(_fetch(rx, n, start, end, draft)
                                     for n in SIZES))
        for name, objs in zip(SIZES, got):
            _check(objs, name, _span(start, end), holes)
            assert asked[name] == spans, name
        # The fetched objects are cached: a second FETCH asks nothing.
        for name in SIZES:
            objs = await _fetch(rx, name, start, end, draft)
            assert [(o.group_id, o.object_id) for o in objs] == \
                _span(start, end)
            assert asked[name] == spans, name


@CASES
async def test_fully_cached_fetch_sends_nothing_upstream(draft, use_quic):
    async with via_relay(_port(4, draft, use_quic), use_quic,
                         draft) as connect:
        asked = await _setup(connect, set())
        rx = _Rx(await connect())
        for name in SIZES:
            _check(await _fetch(rx, name, (0, 0), (3, 9), draft), name,
                   ALL, set())
            assert asked[name] == []


@CASES
async def test_upstream_refusal_serves_the_cached_part(draft, use_quic,
                                                       caplog):
    caplog.set_level(logging.INFO, logger="aiomoqt.relay")
    holes = {(1, 4), (1, 5)}
    async with via_relay(_port(5, draft, use_quic), use_quic,
                         draft) as connect:
        asked = await _setup(connect, holes, refuse=True)
        rx = _Rx(await connect())
        for name in SIZES:
            objs = await _fetch(rx, name, (1, 0), (1, 9), draft)
            _check(objs, name, [loc for loc in _span((1, 0), (1, 9))
                                if loc not in holes], set())
            assert asked[name] == [((1, 4), (1, 5))]
        assert rx.session._close_err is None
        assert sum("not served upstream" in r.getMessage()
                   for r in caplog.records) == len(SIZES)


@CASES
@pytest.mark.parametrize("fetch_type", [FetchType.RELATIVE_JOINING,
                                        FetchType.ABSOLUTE_JOINING],
                         ids=["relative", "absolute"])
async def test_joining_fetch_fills_what_the_cache_lacks(draft, use_quic,
                                                        fetch_type):
    holes = {(2, 3), (2, 4), (3, 6)}
    case = 6 + (fetch_type == FetchType.ABSOLUTE_JOINING)
    async with via_relay(_port(case, draft, use_quic), use_quic,
                         draft) as connect:
        asked = await _setup(connect, holes)
        rx = _Rx(await connect())
        for name in SIZES:
            sub = await rx.session.subscribe(NS, name, wait_response=True)
            start = 2 if fetch_type == FetchType.ABSOLUTE_JOINING else 1
            req = rx.session.joining_fetch(sub.request_id, start,
                                           fetch_type=fetch_type)
            _check(await rx.done(req.request_id), name,
                   _span((2, 0), (3, 9)), holes)
            assert asked[name] == [((2, 3), (2, 4)), ((3, 6), (3, 6))]


def _track(locs, status=None):
    t = relay._RelayedTrack(((b"gap",), b"unit"))
    for g, o in locs:
        st = (status or {}).get((g, o), ObjectStatus.NORMAL)
        t._remember(g, 0, o, b"x", None, 128, st)
    return t


def _holes(t, start, end):
    return t.cache_holes(start, end, t.cached_range(start, end))


def test_cache_holes():
    held = [(0, o) for o in range(5)] + [(1, 0), (1, 1), (1, 4)] \
        + [(2, o) for o in range(3, 5)] + [(4, 0), (4, 1)] + [(5, 2)]
    t = _track(held)
    # Skipped IDs, a missing head with the tail before it, a skipped
    # group; the tail of group 0 before group 1's head counts as complete.
    assert _holes(t, (0, 0), (5, 2)) == [
        ((1, 2), (1, 3)), ((1, 5), (2, 2)), ((3, 0), (3, U64_MAX)),
        ((4, 2), (5, 1))]
    # Clipped to the range, from the objects held outside it.
    assert _holes(t, (1, 3), (2, 1)) == [((1, 3), (1, 3)), ((1, 5), (2, 1))]
    assert _holes(t, (0, 0), (0, 4)) == []
    # At the live edge nothing follows the last object held.
    assert _holes(t, (5, 2), None) == []
    # A span asked upstream before is not asked again.
    t.note_filled((1, 2), (1, 3))
    assert _holes(t, (1, 0), (1, 4)) == []


def test_cache_holes_after_an_end_of_group():
    t = _track([(0, 0), (0, 1), (1, 3)], {(0, 1): ObjectStatus.END_OF_GROUP})
    assert _holes(t, (0, 0), (1, 3)) == [((1, 0), (1, 2))]


def test_gap_spans_merge_one_group_and_cap():
    holes = [((g, o), (g, o)) for g in range(20) for o in (2, 5)]
    spans = relay._gap_spans(holes)
    assert len(spans) == relay.GAP_FETCHES
    assert spans[0][0] == (0, 2) and spans[-1][1] == (19, 5)
    assert relay._gap_spans([((1, 2), (1, 3)), ((1, 6), (2, 0)),
                             ((2, 4), (2, 4)), ((4, 1), (4, 1))]) == [
        ((1, 2), (2, 4)), ((4, 1), (4, 1))]


def test_a_live_copy_of_a_fetched_object_is_not_cached_twice():
    # A subgroup stream still in flight can deliver a hole after the
    # gap FETCH filled it.
    t = _track([(1, 0), (1, 2)])
    t.cache_fetched([(1, 0, 1, b"up", None, 128, ObjectStatus.NORMAL)])
    for oid in (1, 3):
        t.queue.put_nowait((1, 0, oid, b"live", None, 128,
                            ObjectStatus.NORMAL, None))

    async def drain():
        task = asyncio.ensure_future(t._forward_loop())
        while not t.queue.empty():
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    asyncio.run(drain())
    held = [(o[0], o[2], o[3]) for o in t.cached_range((1, 0), (1, 3))]
    assert held == [(1, 0, b"x"), (1, 1, b"up"), (1, 2, b"x"),
                    (1, 3, b"live")]
    assert not t._backfilled
