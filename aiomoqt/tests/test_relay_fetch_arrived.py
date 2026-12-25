"""What has reached the relay is served from its cache: objects that count
in Largest but are not yet drained, and objects that crossed a pause. Two
tracks per session, raw QUIC and WebTransport."""
import asyncio
from types import SimpleNamespace

import pytest

from aiomoqt.messages.params import D20ParamType, LocationFilter
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.types import FetchType, ObjectStatus, ParamType

from aiomoqt.tests._certs import requires_certs
from aiomoqt.tests._mcp import via_relay
from aiomoqt.tests._relay_wait import until_published
from aiomoqt.tests.test_relay_partial_fetch import (
    DRAFTS, NS, SIZES, _Source, _Viewer, _cases, _relayed, _until)

pytestmark = requires_certs


def _port(case, draft, use_quic):
    return 47700 + 8 * case + 2 * DRAFTS.index(draft) + (not use_quic)


def _arrive(track, group, *objects):
    size = SIZES[track.key[1].decode()]
    for o in objects:
        track.on_object(
            SimpleNamespace(group_id=group, object_id=o,
                            payload=f"{group}.{o}".encode().ljust(size),
                            extensions=None, publisher_priority=128,
                            status=ObjectStatus.NORMAL, stream_flags=None),
            size, 0, group, 0)


async def _silent_tracks(connect):
    """Both tracks PUBLISHed, by a publisher that answers no FETCH."""
    pub = await connect()
    tracks = {n: _Source(pub, n, prefill=0) for n in SIZES}
    for t in tracks.values():
        t.how = "silent"
        await t.publish()
    await until_published(NS, list(SIZES))
    return tracks


async def _join(session, rx, name):
    """The current group by a fill, or by a joining FETCH below d20."""
    if session._profile.fetch_location_filter:
        ok = await session.subscribe(
            NS, name, location_filter=LocationFilter.next_object(),
            parameters={D20ParamType.FILL_PARAMETERS: {
                ParamType.LOCATION_FILTER: LocationFilter.relative(1)}},
            wait_response=True)
        return await rx.result(ok.request_id, name)
    sub = await session.subscribe(NS, name, wait_response=True)
    req = session.joining_fetch(sub.request_id, 0,
                                fetch_type=FetchType.RELATIVE_JOINING)
    return await rx.result(req.request_id, name)


@_cases(*DRAFTS)
async def test_a_join_brings_what_arrived_just_before_it(
        draft, use_quic, monkeypatch):
    joined, start_fill = relay._joined_subscription, relay._start_fill

    def late(track, d):
        if track.largest == (0, 3):
            _arrive(track, 0, 4, 5)
            assert not track.queue.empty()
            d.joined_at = track.largest

    def joined_late(session, rid):
        found = joined(session, rid)
        if found is not None:
            late(found[1], found[2])
        return found

    def fill_late(track, d, msg):
        late(track, d)
        start_fill(track, d, msg)
    if draft < 20:
        monkeypatch.setattr(relay, "_joined_subscription", joined_late)
    else:
        monkeypatch.setattr(relay, "_start_fill", fill_late)
    async with via_relay(_port(0, draft, use_quic), use_quic,
                         draft) as connect:
        tracks = await _silent_tracks(connect)
        keep = await connect()
        for name in SIZES:
            await keep.subscribe(NS, name, wait_response=True)
            await _until(lambda: not _relayed(name).paused)
            _arrive(_relayed(name), 0, 0, 1, 2, 3)
        rx = _Viewer(await connect())
        for name in SIZES:
            assert await _join(rx.session, rx, name) == (
                True, [(0, o) for o in range(6)], [])
            assert not tracks[name].asked


@_cases(*DRAFTS)
async def test_objects_that_crossed_the_pause_come_from_the_cache(
        draft, use_quic):
    async with via_relay(_port(1, draft, use_quic), use_quic,
                         draft) as connect:
        tracks = await _silent_tracks(connect)
        for name in SIZES:
            await _until(lambda: _relayed(name).paused)
            _arrive(_relayed(name), 0, 0, 1)
        rx = _Viewer(await connect())
        async with asyncio.timeout(3):
            for name in SIZES:
                assert await _join(rx.session, rx, name) == (
                    True, [(0, 0), (0, 1)], [])
                assert not tracks[name].asked


@pytest.mark.parametrize("arrived, gap", [
    ([(1, 3)], (1, 4)), ([(1, 3), (1, 4)], (1, 5)),
    # Anything that does not follow on leaves what is missing as it was.
    ([(1, 4)], (1, 3)), ([(2, 0)], (1, 3)), ([(1, 4), (1, 3)], (1, 4))])
async def test_only_what_follows_on_moves_the_gap(arrived, gap):
    track = relay._RelayedTrack((relay._ns_tuple(NS), b"video"))
    track.note_largest((1, 2))
    track.paused = True
    track.open_gap()
    for g, o in arrived:
        _arrive(track, g, o)
    assert track._gaps == [[gap, None]]
    track.paused = False
    _arrive(track, 5, 0)
    assert track._gaps == [[gap, (5, 0)]]
    track.close()


async def test_settle_returns_without_a_drain():
    track = relay._RelayedTrack((relay._ns_tuple(NS), b"video"))
    track.attaching = True
    _arrive(track, 0, 0)
    async with asyncio.timeout(1):
        await track.settle()
        assert not track.queue.empty()
        track.attaching = False
        track._ensure_drain()
        await track.settle()
    assert track.queue.empty() and track.holds_through((0, 0))
    track.close()
