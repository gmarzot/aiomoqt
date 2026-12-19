"""d20+ FETCH ranges through the relay for a track it has not cached, and
the Largest a paused PUBLISHed track reports (d22 §3.2, §9.20.9,
§9.20.17)."""
import asyncio
from types import SimpleNamespace

import pytest

from aiomoqt.context import profile_for
from aiomoqt.messages.data import FetchObject
from aiomoqt.messages.fetch import Fetch
from aiomoqt.messages.params import (D20ParamType, LocationFilter,
                                     LocationFilterType)
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.track import PublishedTrack
from aiomoqt.types import MOQTRequestError, RequestErrorCode

from aiomoqt.tests._mcp import via_relay
from aiomoqt.tests._relay_wait import until_published

A = LocationFilter.absolute
LARGEST = (5, 9)


@pytest.mark.parametrize("lf, want", [
    (LocationFilter.relative(1), A(5, 0, 5, 9)),
    (LocationFilter.relative(3), A(3, 0, 5, 9)),
    (LocationFilter.relative(10), A(0, 0, 5, 9)),
    (LocationFilter.relative(0), A(6, 0)),
    (LocationFilter.next_object(), A(5, 10)),
    (LocationFilter.none(), A(0, 0, 5, 9)),
    (A(2, 3), A(2, 3, 5, 9)),
    (A(2, 0, 3), A(2, 0, 3)),
    (A(2, 0, 7), A(2, 0, 5, 9)),
    (A(1, 1, 2, 4), A(1, 1, 2, 4)),
    (A(4, 0, 6, 2), A(4, 0, 5, 9)),
])
def test_resolved_fetch(lf, want):
    assert lf.resolved_fetch(LARGEST) == want


def test_resolved_fetch_without_largest_is_unchanged():
    lf = LocationFilter.relative(2)
    assert lf.resolved_fetch(None) is lf


def test_upstream_range_by_source_draft():
    msg = SimpleNamespace(location_filter=A(1, 2, 3, 4))
    d22 = SimpleNamespace(_profile=profile_for(22))
    d18 = SimpleNamespace(_profile=profile_for(18))
    assert relay._upstream_range(d22, msg) == {"location_filter": A(1, 2, 3, 4)}
    assert relay._upstream_range(d18, msg) == {
        "start_group": 1, "start_object": 2, "end_group": 3, "end_object": 5}
    # d16-d18 FETCH has no open-ended or relative form.
    for lf in (A(1, 2), LocationFilter.relative(1)):
        assert relay._upstream_range(
            d18, SimpleNamespace(location_filter=lf)) is None


class _Stub:
    pass


def _stub_session(draft=22):
    s = _Stub()
    s.negotiated_draft, s._profile = draft, profile_for(draft)
    s.errors, s.oks, s.served = [], [], []
    s.fetch_error = lambda request_id, error_code, reason: s.errors.append(
        error_code)
    s.fetch_ok = lambda **kw: s.oks.append(kw)

    async def _serve(request_id, objects, **kw):
        s.served.append([(o.group_id, o.object_id) for o in objects])
    s.serve_fetch = _serve
    return s


@pytest.mark.parametrize("cached_largest, lf, sent, want", [
    # No Largest at the relay: the filter goes as sent and resolves
    # against the source's End.
    (None, LocationFilter.relative(2), LocationFilter.relative(2),
     [(g, o) for g in (2, 3) for o in range(4)]),
    (None, A(1, 2), A(1, 2),
     [(1, 2), (1, 3)] + [(g, o) for g in (2, 3) for o in range(4)]),
    ((2, 3), A(1, 2), A(1, 2, 2, 3),
     [(1, 2), (1, 3)] + [(2, o) for o in range(4)]),
    ((2, 3), LocationFilter.relative(1), A(2, 0, 2, 3),
     [(2, o) for o in range(4)]),
], ids=["relative-unknown", "absolute-unknown", "absolute", "relative"])
def test_relay_serves_only_the_requested_range(monkeypatch, cached_largest,
                                               lf, sent, want):
    # The source answers with more than asked: groups 0-3, End (3, 3).
    asked = []

    async def _upstream(ns, track_name, msg):
        asked.append(msg.location_filter)
        ok = SimpleNamespace(end_of_track=0, largest_group_id=3,
                             largest_object_id=4)
        return ok, [FetchObject(group_id=g, subgroup_id=0, object_id=o,
                                publisher_priority=128, payload=b"z")
                    for g in range(4) for o in range(4)], None
    monkeypatch.setattr(relay, "_fetch_upstream", _upstream)
    monkeypatch.setattr(relay, "_track_live", lambda t: True)
    key = ((b"ns",), b"t")
    monkeypatch.setitem(relay._tracks, key, None)
    if cached_largest is None:
        relay._tracks.pop(key)
    else:
        t = relay._RelayedTrack(key)
        t.upstream = object()
        t.note_largest(cached_largest)
        relay._tracks[key] = t
    s = _stub_session()
    asyncio.run(relay._on_fetch(s, Fetch(
        fetch_type=1, request_id=1, group_order=None, namespace=key[0],
        track_name=key[1], location_filter=lf)))
    assert asked == [sent]
    assert s.errors == []
    assert s.served == [want]


def test_a_range_the_source_cannot_be_asked_is_not_supported(monkeypatch):
    monkeypatch.setattr(relay, "_fetch_sources",
                        lambda ns, name: [_stub_session(18)])
    s = _stub_session()
    asyncio.run(relay._on_fetch(s, Fetch(
        fetch_type=1, request_id=1, group_order=None, namespace=(b"ns",),
        track_name=b"t", location_filter=LocationFilter.relative(1))))
    assert s.errors == [RequestErrorCode.NOT_SUPPORTED]
    assert s.oks == s.served == []


DRAFTS = (20, 22)
CASES = pytest.mark.parametrize(
    "draft, use_quic", [(d, q) for d in DRAFTS for q in (True, False)],
    ids=[f"d{d}-{'quic' if q else 'wt'}" for d in DRAFTS
         for q in (True, False)])


def _port(base, draft, use_quic):
    return base + 2 * DRAFTS.index(draft) + (not use_quic)


GROUP = 10
# Published groups 0-3 of GROUP objects: Largest {3, 9}.
FETCHES = {
    "relative-1": (LocationFilter.relative(1), [(3, o) for o in range(GROUP)]),
    "relative-2": (LocationFilter.relative(2),
                   [(g, o) for g in (2, 3) for o in range(GROUP)]),
    "absolute-start": (A(2, 5), [(2, o) for o in range(5, GROUP)]
                       + [(3, o) for o in range(GROUP)]),
    "group-end": (A(1, 0, 1), [(1, o) for o in range(GROUP)]),
    "range": (A(0, 8, 1, 2), [(0, 8), (0, 9), (1, 0), (1, 1), (1, 2)]),
    "unfiltered": (LocationFilter.none(),
                   [(g, o) for g in range(4) for o in range(GROUP)]),
}


def _published(session, name, groups):
    track = PublishedTrack(session, "fr", name, group_size=GROUP,
                           object_size=64, fetch_history_bytes=1 << 20)
    upstream = []
    serve = track._on_fetch

    async def spy(sess, msg):
        upstream.append(msg.location_filter)
        await serve(sess, msg)
    track._on_fetch = spy
    if groups:
        track.prefill(groups)
    return track, upstream


async def _fetch(rx, name, lf):
    got = []
    ok = await rx.fetch("fr", name, location_filter=lf,
                        on_object=lambda o, *_: got.append(
                            (o.group_id, o.object_id)),
                        wait_response=True)
    await rx.await_fetch_done(ok.request_id, 5)
    return got


@CASES
async def test_uncached_fetch_ranges_through_relay(draft, use_quic):
    async with via_relay(_port(46100, draft, use_quic), use_quic,
                         draft) as connect:
        pub = await connect()
        tracks = {n: _published(pub, n, 4) for n in [*FETCHES, "next"]}
        for track, _ in tracks.values():
            await track.publish()
        await until_published("fr", list(tracks))
        rx = await connect()
        for name, (lf, want) in FETCHES.items():
            assert await _fetch(rx, name, lf) == want, name
            # The relay resolved the range: nothing relative went upstream.
            [up] = tracks[name][1]
            assert up.type in (LocationFilterType.ABSOLUTE_GROUP_END,
                               LocationFilterType.ABSOLUTE_RANGE), (name, up)
        # §3.2: Start past Largest is INVALID_RANGE.
        with pytest.raises(MOQTRequestError) as err:
            await _fetch(rx, "next", LocationFilter.next_object())
        assert err.value.error_code == RequestErrorCode.INVALID_RANGE


@CASES
async def test_fetch_of_a_track_with_no_content_is_invalid_range(
        draft, use_quic):
    async with via_relay(_port(46110, draft, use_quic), use_quic,
                         draft) as connect:
        pub = await connect()
        tracks = [_published(pub, n, 0)[0] for n in ("e1", "e2")]
        for track in tracks:
            await track.publish()
        await until_published("fr", ["e1", "e2"])
        rx = await connect()
        for name, lf in (("e1", LocationFilter.relative(1)), ("e2", A(0, 0))):
            with pytest.raises(MOQTRequestError) as err:
                await _fetch(rx, name, lf)
            assert err.value.error_code == RequestErrorCode.INVALID_RANGE


async def _fill(rx, name):
    got = []
    msg = rx.subscribe(
        "fr", name, location_filter=LocationFilter.next_object(),
        parameters={D20ParamType.FILL_PARAMETERS: {
            D20ParamType.LOCATION_FILTER: LocationFilter.relative(1)}},
        wait_response=False)
    rx.register_fetch_object_handler(
        msg.request_id, lambda o, *_: got.append((o.group_id, o.object_id)))
    ok = await rx._await_routed(msg.request_id)
    assert rx._reply_largest(ok) == (3, GROUP - 1)
    await rx.await_fetch_done(msg.request_id, 5)
    return got


@pytest.mark.parametrize("held", [True, False], ids=["held", "answered"])
@CASES
async def test_paused_published_track_reports_its_largest(draft, use_quic,
                                                          held):
    # Held: a SUBSCRIBE_TRACKS subscriber has the offer and never answers,
    # so the PUBLISH waits unanswered. Answered: Forward State 0.
    base = 46120 if held else 46130
    async with via_relay(_port(base, draft, use_quic), use_quic,
                         draft) as connect:
        if held:
            watcher = await connect()
            await watcher.subscribe_tracks("fr", wait_response=True)
        pub = await connect()
        names = ["p1", "p2"]
        tracks = [_published(pub, n, 4)[0] for n in names]
        for track in tracks:
            await track.publish()
        await until_published("fr", names)
        rx = await connect()
        for name in names:
            status = await rx.track_status("fr", name, wait_response=True)
            assert rx._reply_largest(status) == (3, GROUP - 1)
        for name in names:
            assert await _fill(rx, name) == [(3, o) for o in range(GROUP)]
