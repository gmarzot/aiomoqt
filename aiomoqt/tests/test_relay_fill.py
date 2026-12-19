"""Relay fill fetch streams (d22 §3.4): served from the cache or from an
upstream FETCH under the request's ID, opened by a REQUEST_UPDATE, never
while paused, and reset, or reported as a Timed-Out gap, when nothing
holds the range. Two tracks per session; payload sizes tell them apart."""
import asyncio
import contextlib
from types import SimpleNamespace

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.delivery import FillStreams
from aiomoqt.messages import RequestOk, SubgroupHeader
from aiomoqt.messages.params import D20ParamType, LocationFilter
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.track import PublishedTrack
from aiomoqt.types import GroupOrder, ParamType

from aiomoqt.tests._certs import CERT, KEY, requires_certs

pytestmark = requires_certs

_PORT = 19900
_NS = "relay/fill"
_SIZES = {"video": 300, "audio": 100}
_GROUP = 5
_TRANSPORTS = pytest.mark.parametrize("use_quic", [True, False],
                                      ids=["quic", "wt"])
_FILL = D20ParamType.FILL_PARAMETERS


def _port(case, use_quic):
    return _PORT + 2 * case + (not use_quic)


def _reset():
    relay._announced.clear()
    relay._announce_requests.clear()
    relay._tracks.clear()
    relay._track_subs.clear()
    relay._ns_subs.clear()


@contextlib.asynccontextmanager
async def _relay(port, use_quic, draft=22):
    _reset()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    try:
        async with contextlib.AsyncExitStack() as stack:
            async def connect():
                client = MOQTClient("localhost", port, path="/",
                                    use_quic=use_quic, verify_tls=False,
                                    supported_drafts=draft)
                s = await stack.enter_async_context(client.connect())
                await s.client_session_init()
                return s
            yield connect
    finally:
        handle.close()
        _reset()


class _Rx:
    """Fetch objects and End of Range markers by Request ID."""

    def __init__(self, session):
        self.session = session
        self.objects: dict = {}
        self.gaps: dict = {}
        session.on_fetch_object = (
            lambda obj, _n, _ts, rid: self.objects.setdefault(rid, [])
            .append(obj))
        session.on_fetch_gap = (
            lambda m, rid: self.gaps.setdefault(rid, []).append(
                (m.end_of_range, m.group_id, m.object_id)))

    async def done(self, request_id):
        clean = await self.session.await_fetch_done(request_id, timeout=8)
        return clean, [(o.group_id, o.object_id)
                       for o in self.objects.get(request_id, [])]

    def sizes(self, request_id):
        return {len(o.payload) for o in self.objects.get(request_id, [])}


def _relayed(name):
    return relay._tracks.get(((b"relay", b"fill"), name.encode()))


def _downstream(name, request_id):
    """The newest subscriber session's subscription `request_id`."""
    t = _relayed(name)
    return next(d for d in reversed(t.downstream)
                if d.request_id == request_id)


def _span(start, end):
    return [(g, o) for g in range(start[0], end[0] + 1) for o in range(_GROUP)
            if start <= (g, o) <= end]


async def _until(cond, tries=250):
    for _ in range(tries):
        if cond():
            return True
        await asyncio.sleep(0.02)
    return cond()


async def _publisher(connect, prefill=3):
    pub = await connect()
    for name, size in _SIZES.items():
        track = PublishedTrack(pub, namespace=_NS, trackname=name,
                               object_size=size, group_size=_GROUP, rate=100,
                               fetch_history_bytes=1 << 20)
        if prefill:
            track.prefill(prefill)
        track.attach()
    await pub.publish_namespace(namespace=_NS, wait_response=True)
    return pub


def _sub(rx, name, fill, **kw):
    return rx.session.subscribe(
        _NS, name, location_filter=LocationFilter.next_object(),
        parameters={_FILL: fill}, wait_response=True, **kw)


@_TRANSPORTS
async def test_fill_from_upstream_then_from_the_cache(use_quic):
    # A fresh upstream holds nothing older than the live edge, so the fill
    # comes from the publisher's FETCH; a later subscriber's comes from
    # the cache. Each carries its SUBSCRIBE's Request ID.
    async with _relay(_port(0, use_quic), use_quic) as connect:
        await _publisher(connect)
        rx = _Rx(await connect())
        fills = {"video": LocationFilter.relative(2),
                 "audio": LocationFilter.absolute(0, 3, 1, 1)}
        oks = dict(zip(fills, await asyncio.gather(*(
            _sub(rx, n, {ParamType.LOCATION_FILTER: lf})
            for n, lf in fills.items()))))
        for name, ok in oks.items():
            largest = (ok.largest_group_id, ok.largest_object_id)
            start = ((largest[0] - 1, 0) if name == "video" else (0, 3))
            end = min(largest, (1, 1)) if name == "audio" else largest
            assert await rx.done(ok.request_id) == (True, _span(start, end))
            assert rx.sizes(ok.request_id) == {_SIZES[name]}
            assert relay._tracks[((b"relay", b"fill"), name.encode())] \
                ._fetch_bytes["upstream"] > 0
        # Warm cache: the current group from object 0.
        for name in _SIZES:
            t = _relayed(name)
            assert await _until(lambda t=t: t._cache and t.largest[0]
                                > t._cache[0][0] + 1 and t.largest[1] >= 1)
        rx2 = _Rx(await connect())
        oks = dict(zip(_SIZES, await asyncio.gather(*(
            _sub(rx2, n, {ParamType.LOCATION_FILTER: LocationFilter.relative(1)})
            for n in _SIZES))))
        for name, ok in oks.items():
            largest = (ok.largest_group_id, ok.largest_object_id)
            assert await rx2.done(ok.request_id) == (
                True, _span((largest[0], 0), largest))
            assert rx2.sizes(ok.request_id) == {_SIZES[name]}
            d = _downstream(name, ok.request_id)
            assert _relayed(name)._sent_streams[id(d.session)] >= 1
        assert rx.session._close_err is None
        assert rx2.session._close_err is None


@_TRANSPORTS
async def test_request_update_fill_and_no_fill_while_paused(use_quic):
    async with _relay(_port(1, use_quic), use_quic) as connect:
        await _publisher(connect)
        rx = _Rx(await connect())
        oks = {n: await rx.session.subscribe(
            _NS, n, location_filter=LocationFilter.next_object(),
            wait_response=True) for n in _SIZES}
        fill = {_FILL: {ParamType.LOCATION_FILTER: LocationFilter.absolute(
            1, 0, 1)}}
        updates = dict(zip(oks, await asyncio.gather(*(
            rx.session.request_update(ok.request_id, parameters=fill,
                                      wait_response=True)
            for ok in oks.values()))))
        for name, upd in updates.items():
            assert await rx.done(upd.request_id) == (
                True, _span((1, 0), (1, _GROUP - 1)))
            assert rx.sizes(upd.request_id) == {_SIZES[name]}
        # Paused: FILL_PARAMETERS opens no fill stream (§3.4.1).
        rx2 = _Rx(await connect())
        paused = {n: await _sub(rx2, n, {}, forward=0) for n in _SIZES}
        await asyncio.sleep(0.3)
        for name, ok in paused.items():
            d = _downstream(name, ok.request_id)
            assert not d.fills
            assert relay._tracks[((b"relay", b"fill"), name.encode())] \
                ._sent_streams.get(id(d.session), 0) == 0
        assert not rx2.objects
        assert rx.session._close_err is None


class _Late(PublishedTrack):
    """PUBLISHes objects 3 and 4 of group 2 only."""

    written = False

    async def generate(self, session, track_alias):
        if self.written:
            return
        self.written = True
        sid = await session.open_uni_stream()
        hdr = SubgroupHeader(track_alias=track_alias, group_id=2,
                             subgroup_id=0, publisher_priority=128,
                             extensions_present=True, prof=session._profile)
        session.stream_write(sid, hdr.serialize().data)
        for oid in (3, 4):
            await session.stream_write_drain(sid, hdr.next_object(
                payload=b"x" * _SIZES[self.trackname], extensions=None,
                object_id=oid).data)


@_TRANSPORTS
async def test_unheld_fill_resets_or_reports_a_timed_out_gap(use_quic):
    # Nothing announced to FETCH from and the cache starts mid-group: the
    # fill is reset (§3.4.1); under FILL_TIMEOUT 0 the missing head is a
    # Timed-Out gap and the held objects follow (§9.20.5).
    async with _relay(_port(2, use_quic), use_quic) as connect:
        pub = await connect()
        for name in _SIZES:
            await _Late(pub, namespace=_NS, trackname=name).publish(
                publish_track=True, forward=1)
        assert await _until(lambda: all(
            _relayed(n) is not None and _relayed(n).largest == (2, 4)
            for n in _SIZES))
        rx = _Rx(await connect())
        current = {ParamType.LOCATION_FILTER: LocationFilter.relative(1)}
        reset = await _sub(rx, "video", current)
        gap = await _sub(rx, "audio", {**current, D20ParamType.FILL_TIMEOUT: 0})
        assert await rx.done(reset.request_id) == (False, [])
        assert await rx.done(gap.request_id) == (True, [(2, 3), (2, 4)])
        assert rx.gaps[gap.request_id] == [(0x20C, 2, 2)]
        assert rx.sizes(gap.request_id) == {_SIZES["audio"]}
        assert rx.session._close_err is None


@pytest.mark.parametrize("timeout_ms", [None, 500], ids=["reset", "gap"])
async def test_an_empty_cache_and_a_failed_upstream_fail_the_fill(
        timeout_ms, monkeypatch):
    # The cache covers the start but holds nothing in range and the
    # upstream FETCH fails: the fill is reset, or under FILL_TIMEOUT
    # served as a Timed-Out gap, never as an empty stream.
    served, failed = {}, []

    async def serve_fetch(request_id, objs, **_kw):
        served[request_id] = list(objs)

    async def no_upstream(*_a, **_kw):
        return None, None, None

    async def fail_fill(_session, request_id):
        failed.append(request_id)

    async def settle():
        pass

    monkeypatch.setattr(relay, "_fetch_sources", lambda *_: [object()])
    monkeypatch.setattr(relay, "_fetch_upstream", no_upstream)
    monkeypatch.setattr(relay, "_fail_fill", fail_fill)
    session = SimpleNamespace(serve_fetch=serve_fetch)
    d = SimpleNamespace(session=session, group_order=None, priority=128,
                        filling=FillStreams(session), alias=1, lane=None)
    fill = ({} if timeout_ms is None
            else {D20ParamType.FILL_TIMEOUT: timeout_ms})
    for rid, name in enumerate(_SIZES):
        track = SimpleNamespace(
            key=((b"relay", b"fill"), name.encode()),
            crosses_gap=lambda *_: False, cache_covers=lambda _: True,
            holds_through=lambda _: True, cached_range=lambda *_: [],
            largest=(2, 4), settle=settle,
            default_order=lambda: GroupOrder.ASCENDING,
            _timeout_s=lambda _d: None, arrivals=lambda *_: {})
        await relay._serve_fill(track, d, rid, fill, ((2, 0), (2, 4)))
    if timeout_ms is None:
        assert failed == [0, 1] and not served, (failed, served)
        return
    assert not failed, failed
    for rid in (0, 1):
        assert [(o.end_of_range, o.group_id, o.object_id)
                for o in served[rid]] == [
                    (relay.FETCH_FLAGS_END_TIMED_OUT, 2, 4)], served


class _Short(PublishedTrack):
    """Holds objects 0..4 of group 2 and PUBLISHes Largest (2, 4), but
    sends objects 0..2 only."""

    written = False

    async def generate(self, session, track_alias):
        if self.written:
            return
        self.written = True
        sid = await session.open_uni_stream()
        hdr = SubgroupHeader(track_alias=track_alias, group_id=2,
                             subgroup_id=0, publisher_priority=128,
                             extensions_present=True, prof=session._profile)
        session.stream_write(sid, hdr.serialize().data)
        for oid in range(3):
            await session.stream_write_drain(sid, hdr.next_object(
                payload=b"x" * _SIZES[self.trackname], extensions=None,
                object_id=oid).data)


@_TRANSPORTS
@pytest.mark.parametrize("mode", ["upstream", "reset", "gap"])
async def test_a_fill_past_the_cache_is_not_served_short(use_quic, mode):
    # The relay holds (2, 0)..(2, 2) and the Largest is (2, 4): the fill
    # goes upstream for the range, else is reset, or under FILL_TIMEOUT 0
    # serves what is held and a Timed-Out gap for the rest.
    case = 3 + ["upstream", "reset", "gap"].index(mode)
    async with _relay(_port(case, use_quic), use_quic) as connect:
        pub = await connect()
        history = (1 << 20) if mode == "upstream" else 0
        for name in _SIZES:
            track = _Short(pub, namespace=_NS, trackname=name,
                           fetch_history_bytes=history)
            for oid in range(_GROUP):
                if history:
                    track._remember(2, oid, b"x" * _SIZES[name])
                else:
                    track._note_largest(2, oid)
            await track.publish(publish_track=True, forward=1)
        assert await _until(lambda: all(
            _relayed(n) is not None and len(_relayed(n)._cache) == 3
            and _relayed(n).largest == (2, 4) for n in _SIZES))
        rx = _Rx(await connect())
        fill = {ParamType.LOCATION_FILTER: LocationFilter.relative(1)}
        if mode == "gap":
            fill[D20ParamType.FILL_TIMEOUT] = 0
        oks = dict(zip(_SIZES, await asyncio.gather(*(
            _sub(rx, n, fill) for n in _SIZES))))
        for name, ok in oks.items():
            assert (ok.largest_group_id, ok.largest_object_id) == (2, 4)
            clean, got = await rx.done(ok.request_id)
            if mode == "upstream":
                assert (clean, got) == (True, _span((2, 0), (2, 4))), name
                assert rx.sizes(ok.request_id) == {_SIZES[name]}
            elif mode == "reset":
                assert (clean, got) == (False, []), name
            else:
                assert (clean, got) == (True, _span((2, 0), (2, 2))), name
                assert rx.gaps[ok.request_id] == [(0x20C, 2, 4)], name
        assert rx.session._close_err is None


_OFFERED = {"catalog": 200, "video": 300}


class _One(PublishedTrack):
    """PUBLISHes one object, (0, 0)."""

    written = False

    async def generate(self, session, track_alias):
        if self.written:
            return
        self.written = True
        sid = await session.open_uni_stream()
        hdr = SubgroupHeader(track_alias=track_alias, group_id=0,
                             subgroup_id=0, publisher_priority=128,
                             extensions_present=True, prof=session._profile)
        session.stream_write(sid, hdr.serialize().data)
        await session.stream_write_drain(sid, hdr.next_object(
            payload=b"x" * _OFFERED[self.trackname], extensions=None,
            object_id=0).data)


@contextlib.contextmanager
def _one_write(session):
    """Send the session's stream writes in the block as one write, so the
    relay reads them together."""
    held, write = [], session.stream_write
    session.stream_write = lambda sid, data: held.append((sid, data))
    try:
        yield
    finally:
        session.stream_write = write
    assert len({sid for sid, _ in held}) == 1, held
    write(held[0][0], b"".join(data for _, data in held))


@_TRANSPORTS
@pytest.mark.parametrize("mode", ["fill", "pause"])
async def test_an_update_read_with_the_publish_ok_is_applied(
        use_quic, mode, monkeypatch):
    # d22 §3.1, §9.5: the subscription a PUBLISH_OK establishes takes the
    # REQUEST_UPDATE behind it on the stream. With both in one read, the
    # update is held until the relay has attached the subscriber.
    served = {}
    serve_fill = relay._serve_fill

    async def record(track, d, request_id, fill, rng, filters=None):
        served.setdefault(track.key[1].decode(), []).append((request_id, rng))
        await serve_fill(track, d, request_id, fill, rng, filters)

    monkeypatch.setattr(relay, "_serve_fill", record)
    case = 6 + ["fill", "pause"].index(mode)
    async with _relay(_port(case, use_quic), use_quic) as connect:
        pub = await connect()
        for name in _OFFERED:
            await _One(pub, namespace=_NS, trackname=name).publish(
                publish_track=True, forward=1)
        assert await _until(lambda: all(
            _relayed(n) is not None and _relayed(n).largest == (0, 0)
            for n in _OFFERED))
        rx = _Rx(await connect())
        await rx.session.subscribe_tracks(namespace=_NS, wait_response=True)
        offers, updates = {}, {}
        for _ in _OFFERED:
            offer = await rx.session.await_publish(timeout=5.0)
            name = offer.track_name.decode()
            offers[name] = offer
            with _one_write(rx.session):
                if mode == "pause":
                    # From d20 a PUBLISH_OK changing Forward State is
                    # REQUEST_OK, then REQUEST_UPDATE FORWARD=0.
                    rx.session.publish_ok(offer, forward=0)
                    continue
                rx.session.publish_ok(offer, forward=1)
                fill = {_FILL: {ParamType.LOCATION_FILTER:
                                LocationFilter.relative(1)}}
                updates[name] = asyncio.ensure_future(
                    rx.session.request_update(offer.request_id,
                                              parameters=fill,
                                              wait_response=True))
        assert set(offers) == set(_OFFERED)
        for name, offer in offers.items():
            assert await _until(lambda n=name, o=offer: any(
                d.request_id == o.request_id and d.forward == (mode == "fill")
                for d in _relayed(n).downstream)), name
            d = _downstream(name, offer.request_id)
            # Not ended as a failed update (§9.5.1).
            assert offer.request_id in d.session._bidi_streams, name
        for name, task in updates.items():
            ok = await task
            assert isinstance(ok, RequestOk), (name, ok)
            assert await _until(lambda n=name: n in served), name
            assert served[name] == [(ok.request_id, ((0, 0), (0, 0)))], name
        assert rx.session._close_err is None
