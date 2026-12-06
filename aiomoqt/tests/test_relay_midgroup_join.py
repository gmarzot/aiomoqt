"""A Largest Object subscriber at a relay holding nothing, whose upstream
subscription starts mid-group, or resumes mid-group after a pause, gets
its first group from the start it was answered with through its last
object, ended by a FIN rather than a reset. Two tracks on one publisher
session, over raw QUIC and WebTransport, groups ending in END_OF_GROUP or
a bare FIN."""
import asyncio
import contextlib

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.delivery import FanoutDelivery, SendLane, SubgroupDelivery
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.track import PublishedTrack
from aiomoqt.types import FilterType

from aiomoqt.tests._certs import CERT, KEY, requires_certs

pytestmark = requires_certs

_PORT = 36700
_NS = "midgroup/ns"
_GROUP = 20
_SIZES = {"video": 32_000, "audio": 24_000}
_RATE = 100.0
_TRANSPORTS = pytest.mark.parametrize("use_quic", [True, False],
                                      ids=["quic", "wt"])
_ENDS = pytest.mark.parametrize("end", ["eog", "fin"])


class _Live(PublishedTrack):
    """Produces from creation on, whoever subscribes."""

    async def produce(self, out):
        n = 0
        while True:
            for o in range(_GROUP):
                await out.write(n // _GROUP, o, bytes(self.object_size),
                                group_start=o == 0,
                                end_of_group=o == _GROUP - 1)
                n += 1
                await asyncio.sleep(1 / _RATE)

    def start(self):
        out = FanoutDelivery(max_bytes=self.lane_bytes)
        out.on_write = self._on_produced
        out.on_sent = self._on_sent
        self._out = out
        self._ensure_production()


@pytest.fixture
def midgroup_publisher(monkeypatch):
    """A publisher that starts a subscriber, or resumes one, mid-group."""
    add = FanoutDelivery.add
    monkeypatch.setattr(
        FanoutDelivery, "add",
        lambda self, d, gate=True, joining=True, deadline=None:
        add(self, d, gate=gate, joining=False, deadline=deadline))
    skip = SendLane._skip
    monkeypatch.setattr(SendLane, "_skip",
                        lambda self, gid, count=True:
                        skip(self, gid, count) if count else None)


def _reset():
    relay._announced.clear()
    relay._announce_requests.clear()
    relay._tracks.clear()
    relay._track_subs.clear()
    relay._catalogs.clear()


async def _until(cond, timeout=6.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not cond() and loop.time() < deadline:
        await asyncio.sleep(0.005)
    return cond()


def _first_group(objects):
    """(group, object ids) of the first group received, and whether the
    groups after it came whole."""
    groups = {}
    for g, o in objects:
        groups.setdefault(g, []).append(o)
    gids = sorted(groups)
    whole = all(sorted(groups[g]) == list(range(_GROUP)) for g in gids[1:-1])
    return gids[0], sorted(groups[gids[0]]), whole


@contextlib.asynccontextmanager
async def _relay(port, use_quic, pause_after=0):
    """Yields (tracks, viewer): two live tracks announced on one
    publisher session; viewer() opens a subscriber session and returns
    (session, objects by track name)."""
    _reset()
    relay._pause_after = pause_after
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=18)
    handle = await server.serve()
    by_size = {size: name for name, size in _SIZES.items()}
    try:
        async with contextlib.AsyncExitStack() as stack:
            async def connect():
                client = MOQTClient("localhost", port, path="/",
                                    use_quic=use_quic, verify_tls=False,
                                    supported_drafts=18)
                s = await stack.enter_async_context(client.connect())
                await s.client_session_init()
                return s

            pub = await connect()
            tracks = {}
            for name, size in _SIZES.items():
                tracks[name] = _Live(pub, namespace=_NS, trackname=name,
                                     object_size=size, group_size=_GROUP)
                tracks[name].attach()
                tracks[name].start()
            await pub.publish_namespace(namespace=_NS, wait_response=True)

            async def viewer():
                s = await connect()
                objects = {name: [] for name in _SIZES}

                def _on_object(msg, _size, _ts, group_id, _subgroup_id):
                    name = by_size.get(len(msg.payload or b""))
                    if name in objects:
                        objects[name].append((group_id, msg.object_id))
                s.on_object_received = _on_object
                return s, objects

            yield tracks, viewer
    finally:
        relay._pause_after = relay.PAUSE_AFTER_S
        handle.close()
        _reset()


async def _mid_group(track):
    assert await _until(lambda: track._largest is not None
                        and _GROUP // 3 <= track._largest[1] < _GROUP // 2)


async def _join(viewer, tracks):
    """Subscribe to both tracks with Largest Object, mid-group; returns
    the objects received and each reply's Largest."""
    rx, objects = await viewer()
    await _mid_group(tracks["video"])
    oks = {name: await rx.subscribe(_NS, name,
                                    filter_type=FilterType.LATEST_OBJECT,
                                    wait_response=True)
           for name in _SIZES}
    assert await _until(lambda: all(
        len({g for g, _ in got}) >= 4 for got in objects.values())), objects
    return rx, objects, oks


def _check(objects, oks):
    largest = {n: (ok.largest_group_id, ok.largest_object_id)
               for n, ok in oks.items()}
    for name, got in objects.items():
        gid, oids, whole = _first_group(got)
        assert gid == largest[name][0], (name, gid, largest[name])
        assert oids == list(range(oids[0], _GROUP)), (name, gid, oids)
        assert oids[0] <= largest[name][1] + 1, (name, oids, largest[name])
        assert whole, (name, got)


@pytest.mark.asyncio
@_ENDS
@_TRANSPORTS
async def test_a_cold_join_mid_group_gets_its_first_group_whole(
        midgroup_publisher, monkeypatch, end, use_quic):
    if end == "fin":
        monkeypatch.setattr(SubgroupDelivery, "_end_bytes",
                            lambda self, hdr: b"")
    port = _PORT + 4 * (end == "fin") + (not use_quic)
    async with _relay(port, use_quic) as (tracks, viewer):
        rx, objects, oks = await _join(viewer, tracks)
        _check(objects, oks)
        assert rx._close_err is None


@pytest.mark.asyncio
@_ENDS
@_TRANSPORTS
async def test_a_resume_mid_group_gets_its_first_group_whole(
        midgroup_publisher, monkeypatch, end, use_quic):
    if end == "fin":
        monkeypatch.setattr(SubgroupDelivery, "_end_bytes",
                            lambda self, hdr: b"")
    port = _PORT + 10 + 4 * (end == "fin") + (not use_quic)
    async with _relay(port, use_quic, pause_after=0.3) as (tracks, viewer):
        rx, _objects, oks = await _join(viewer, tracks)
        for ok in oks.values():
            rx.unsubscribe(ok.request_id)
        relayed = [relay._tracks[(tuple(p.encode() for p in _NS.split("/")),
                                  n.encode())] for n in _SIZES]
        assert await _until(lambda: all(t.paused for t in relayed))
        await asyncio.sleep(2.5 * _GROUP / _RATE)
        _rx, objects, oks = await _join(viewer, tracks)
        _check(objects, oks)


def test_owed_from_follows_the_reply_only_past_the_window():
    d = relay._Downstream(None, 1, 1, window=((0, 0), None))
    assert d.owed_from == (0, 0)
    d.reply_start = (11, 52)
    assert d.owed_from == (11, 52)
    assert d.start == (0, 0)
