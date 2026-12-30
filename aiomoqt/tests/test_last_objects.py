"""PUBLISH_DONE can pass a track's last objects: the track ends once they
are in. The publisher here sends it ahead of them. Two tracks per session,
raw QUIC and WebTransport."""
import asyncio
import contextlib
import time

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.media.msfts import TS_PACKET, MsftsTrackSubscriber
from aiomoqt.messages import SubgroupHeader
from aiomoqt.messages.data import FetchObject
from aiomoqt.messages.params import D20ParamType, LocationFilter
from aiomoqt.protocol import _MOQTSessionMixin
from aiomoqt.server import MOQTServer
from aiomoqt.track import (SubscribedTrack, TrackEndKind,
                           _largest_object_param)
from aiomoqt.types import (MOQTMessageType, ObjectStatus, ParamType,
                           StreamResetCode, SubscribeDoneCode)

from aiomoqt.tests._certs import CERT, KEY, requires_certs

pytestmark = requires_certs

_PORT = 29700
_DRAFTS = (16, 18, 22)
_NS = "last/objects"
LATE = 0.25
UNKNOWN = {16: (1 << 62) - 1, 18: (1 << 62) - 1, 22: (1 << 64) - 1}


def _cases(*drafts):
    return pytest.mark.parametrize(
        "draft, use_quic", [(d, q) for d in drafts for q in (True, False)],
        ids=[f"d{d}-{'quic' if q else 'wt'}" for d in drafts
             for q in (True, False)])


def _port(case, draft, use_quic):
    return _PORT + 6 * case + 2 * _DRAFTS.index(draft) + (not use_quic)


def _payload(g, o):
    return (b"\x47" + bytes((g, o))).ljust(TS_PACKET, b"\xff") * 7


class _Peer:
    """The publisher's end of one subscription."""

    def __init__(self, session, msg):
        self.session, self.msg = session, msg
        session.subscribe_ok(request_msg=msg,
                             parameters=_largest_object_param(session, (0, 0)))
        self.alias = next(a for a, r in session._published_aliases.items()
                          if r == msg.request_id)

    async def stream(self, group, *objects, fin=True, status=None,
                     subgroup=0):
        prof = self.session._profile
        hdr = SubgroupHeader(track_alias=self.alias, group_id=group,
                             subgroup_id=subgroup, publisher_priority=128,
                             extensions_present=True, prof=prof,
                             first_object=True)
        data = hdr.serialize().data
        for o in objects:
            data += hdr.next_object(payload=_payload(group, o),
                                    object_id=o).data
        if status is not None:
            data += hdr.next_object(payload=b"", object_id=len(objects),
                                    status=status).data
        sid = await self.session.open_uni_stream()
        self.session.stream_write(sid, data, end_stream=fin)
        return sid

    def done(self, streams, code=SubscribeDoneCode.TRACK_ENDED):
        self.session.subscribe_done(self.msg.request_id, status_code=code,
                                    stream_count=streams, reason="")


class _Got:
    def __init__(self):
        self.objects, self.at_done = [], None

    def on_object(self, msg, _size, _ts, gid, _sgid):
        if getattr(msg, "status", None) in (None, ObjectStatus.NORMAL):
            self.objects.append((gid, msg.object_id))

    def on_done(self, _msg):
        self.at_done = list(self.objects)


@contextlib.asynccontextmanager
async def _serving(port, use_quic, draft, plans):
    """A server that runs plans[track name](peer) per SUBSCRIBE; yields a
    client session."""
    tasks = []

    async def on_subscribe(session, msg):
        tasks.append(asyncio.ensure_future(
            plans[msg.track_name.decode()](_Peer(session, msg))))
    server = MOQTServer(host="localhost", port=port, certificate=CERT,
                        private_key=KEY, path="/", use_quic=use_quic,
                        supported_drafts=draft)
    server.register_handler(MOQTMessageType.SUBSCRIBE, on_subscribe)
    handle = await server.serve()
    try:
        client = MOQTClient("localhost", port, path="/", use_quic=use_quic,
                            verify_tls=False, supported_drafts=draft)
        async with client.connect() as session:
            await session.client_session_init()
            yield session
            for t in tasks:
                if t.done():
                    t.result()
    finally:
        for t in tasks:
            t.cancel()
        handle.close()


async def _run(session, *names, within=3.0):
    """Subscribe to `names`: {name: (_Got, track, seconds until it ended)}."""
    out = {}

    async def one(name):
        got = _Got()
        track = SubscribedTrack(session, _NS, name, on_object=got.on_object,
                                on_done=got.on_done)
        await track.subscribe()
        t0 = time.monotonic()
        async with asyncio.timeout(within):
            await track.wait_closed()
        out[name] = got, track, time.monotonic() - t0
    await asyncio.gather(*(one(n) for n in names))
    return out


@_cases(*_DRAFTS)
async def test_a_track_ends_with_its_last_object(draft, use_quic):
    async def late(peer):
        await peer.stream(0, 0, 1)
        peer.done(2)
        await asyncio.sleep(LATE)
        await peer.stream(1, 0, 1)

    async def whole(peer):
        await peer.stream(0, 0, 1)
        peer.done(1)
    async with _serving(_port(0, draft, use_quic), use_quic, draft,
                        {"a": late, "b": whole}) as session:
        out = await _run(session, "a", "b")
        got, track, took = out["a"]
        assert got.objects == [(0, 0), (0, 1), (1, 0), (1, 1)]
        assert (1, 0) not in got.at_done and took >= LATE * 0.8
        assert track.completed and track.end.kind is TrackEndKind.DONE
        got, track, took = out["b"]
        assert got.objects == [(0, 0), (0, 1)] and track.completed
        assert took < LATE * 0.8, "waited for the other track"
        assert not session._receiving


@_cases(*_DRAFTS)
async def test_an_open_stream_and_a_reset_one(draft, use_quic):
    async def still_open(peer):
        sid = await peer.stream(0, 0, 1, fin=False)
        peer.done(1)
        await asyncio.sleep(LATE)
        peer.session.stream_write(sid, b"", end_stream=True)

    async def reset(peer):
        sid = await peer.stream(0, 0, 1, fin=False)
        await asyncio.sleep(0.05)
        peer.done(1)
        peer.session.stream_reset(sid, StreamResetCode.DELIVERY_TIMEOUT)
    async with _serving(_port(1, draft, use_quic), use_quic, draft,
                        {"a": still_open, "b": reset}) as session:
        out = await _run(session, "a", "b")
        assert out["a"][2] >= LATE * 0.8
        assert out["b"][2] < LATE * 0.8


@_cases(*_DRAFTS)
async def test_a_count_that_is_wrong_or_unknown_ends_by_time(
        draft, use_quic, monkeypatch):
    monkeypatch.setattr(_MOQTSessionMixin, "PUBLISH_DONE_GRACE_S", 0.8)
    monkeypatch.setattr(_MOQTSessionMixin, "UNKNOWN_STREAM_COUNT_S", 0.3)

    async def wrong(peer):
        await peer.stream(0, 0)
        peer.done(5)

    async def unknown(peer):
        await peer.stream(0, 0)
        peer.done(UNKNOWN[draft])
        await asyncio.sleep(0.1)
        await peer.stream(1, 0)
    async with _serving(_port(2, draft, use_quic), use_quic, draft,
                        {"a": wrong, "b": unknown}) as session:
        out = await _run(session, "a", "b")
        assert 0.7 <= out["a"][2] < 1.5 and out["a"][1].completed
        assert 0.25 <= out["b"][2] < 0.7
        assert out["b"][0].objects == [(0, 0), (1, 0)]
        assert not session._receiving


@_cases(18, 22)
async def test_unsubscribe_and_a_closed_session_do_not_wait(draft, use_quic):
    async def never(peer):
        await peer.stream(0, 0)
        peer.done(5)
    async with _serving(_port(3, draft, use_quic), use_quic, draft,
                        {"a": never, "b": never}) as session:
        tracks = [SubscribedTrack(session, _NS, n) for n in "ab"]
        for t in tracks:
            await t.subscribe()
        async with asyncio.timeout(2):
            while any(t.publish_done is None for t in tracks):
                await asyncio.sleep(0.01)
        assert tracks[0].end is None and tracks[1].end is None
        async with asyncio.timeout(1):
            tracks[0].unsubscribe()
            assert (await tracks[0].wait_closed()).completed
            assert tracks[1].end is None
            session.close()
            assert (await tracks[1].wait_closed()).completed


@_cases(22)
async def test_a_fill_is_one_of_the_streams(draft, use_quic):
    """d20+: Stream Count includes fill fetch streams."""
    def plan(delay):
        async def run(peer):
            await peer.stream(1, 0)
            peer.done(2)
            await asyncio.sleep(delay)
            await peer.session.serve_fetch(peer.msg.request_id, [
                FetchObject(group_id=0, object_id=0, subgroup_id=0,
                            publisher_priority=128, payload=b"fill")])
        return run
    async with _serving(_port(4, draft, use_quic), use_quic, draft,
                        {"a": plan(LATE), "b": plan(0)}) as session:
        filled = []
        session.on_fetch_object = lambda o, *_a: filled.append(o.object_id)
        took = {}

        async def one(name):
            track = SubscribedTrack(session, _NS, name)
            await track.subscribe(
                location_filter=LocationFilter.next_object(),
                parameters={D20ParamType.FILL_PARAMETERS: {
                    ParamType.LOCATION_FILTER: LocationFilter.relative(1)}})
            t0 = time.monotonic()
            async with asyncio.timeout(3):
                await track.wait_closed()
            took[name] = time.monotonic() - t0
        await asyncio.gather(one("a"), one("b"))
        assert filled == [0, 0]
        assert took["a"] >= LATE * 0.8 > took["b"]


@_cases(22)
async def test_a_cancelled_fill_has_ended(draft, use_quic):
    """Cancelled before its stream opens, or while it is sent: the track
    ends with its last object, not after the grace time."""
    def plan(early):
        async def run(peer):
            await peer.stream(1, 0)
            if not early:
                task = asyncio.ensure_future(peer.session.serve_fetch(
                    peer.msg.request_id, (FetchObject(
                        group_id=0, object_id=o, subgroup_id=0,
                        publisher_priority=128, payload=b"fill" * 2000)
                        for o in range(2000))))
                task.add_done_callback(lambda t: t.cancelled()
                                       or t.exception())
            await asyncio.sleep(LATE)
            peer.done(2)
        return run
    async with _serving(_port(6, draft, use_quic), use_quic, draft,
                        {"a": plan(True), "b": plan(False)}) as session:
        cancelled = {}

        async def one(name):
            track = SubscribedTrack(session, _NS, name)

            def sent(rid):
                if name == "a":
                    cancelled[name] = session.cancel_fetch(rid)
                else:
                    session.register_fetch_object_handler(
                        rid, lambda _o, _n, _t, r: cancelled.setdefault(
                            name, session.cancel_fetch(r)))
            t0 = time.monotonic()
            await track.subscribe(
                location_filter=LocationFilter.next_object(), on_sent=sent,
                parameters={D20ParamType.FILL_PARAMETERS: {
                    ParamType.LOCATION_FILTER: LocationFilter.relative(1)}})
            async with asyncio.timeout(LATE + 2):
                await track.wait_closed()
            return time.monotonic() - t0
        took = await asyncio.gather(one("a"), one("b"))
        assert cancelled == {"a": True, "b": True}
        assert max(took) < LATE + 2


@_cases(22)
async def test_a_cancelled_fill_of_nothing_is_not_one_of_them(
        monkeypatch, draft, use_quic):
    """Cancelled before SUBSCRIBE_OK says there is nothing to fill: the
    stream PUBLISH_DONE counts is still to come."""
    async def plan(peer):
        await asyncio.sleep(0.1)
        peer.done(1)
        await asyncio.sleep(LATE)
        await peer.stream(0, 0, 1, 2)
    monkeypatch.setitem(globals(), "_largest_object_param", lambda *_: {})
    async with _serving(_port(7, draft, use_quic), use_quic, draft,
                        {"a": plan}) as session:
        got, cancelled = _Got(), []
        track = SubscribedTrack(session, _NS, "a", on_object=got.on_object,
                                on_done=got.on_done)
        await track.subscribe(
            location_filter=LocationFilter.next_object(),
            on_sent=lambda rid: cancelled.append(session.cancel_fetch(rid)),
            parameters={D20ParamType.FILL_PARAMETERS: {
                ParamType.LOCATION_FILTER: LocationFilter.relative(1)}})
        async with asyncio.timeout(LATE + 4):
            await track.wait_closed()
        assert cancelled == [True] and len(got.objects) == 3


@_cases(*_DRAFTS)
async def test_mpeg2ts_objects_behind_the_end_are_played(draft, use_quic):
    """End of Track, on a stream of its own, and PUBLISH_DONE pass the last
    group."""
    async def plan(peer):
        await peer.stream(0, 0, 1)
        await peer.stream(2, status=ObjectStatus.END_OF_TRACK)
        peer.done(3)
        await asyncio.sleep(LATE)
        await peer.stream(1, 0, 1)
    async with _serving(_port(5, draft, use_quic), use_quic, draft,
                        {"a": plan, "b": plan}) as session:
        frames, ended = {"a": [], "b": []}, {}
        for name in frames:
            track = MsftsTrackSubscriber(
                session, _NS, name,
                on_frame=lambda _f, g, o, n=name: frames[n].append((g, o)))
            ended[name] = asyncio.Event()
            track.on_end = ended[name].set
            await track.subscribe()
        async with asyncio.timeout(3):
            for e in ended.values():
                await e.wait()
        for got in frames.values():
            assert got == [(0, 0), (0, 1), (1, 0), (1, 1)]
