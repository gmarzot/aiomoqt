"""The relay writes a large first object after its stream header, from the
bytes all subscribers share; a small one opens the stream with the header."""
import asyncio
import contextlib
from collections import defaultdict
from types import SimpleNamespace

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.context import profile_for
from aiomoqt.media import LocTrackPublisher
from aiomoqt.messages import SubgroupHeader
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.tools.moq_interop_relay import _OPEN_WITH_MAX, _RelayedTrack
from aiomoqt.track import SubscribedTrack

from aiomoqt.tests._certs import CERT, KEY, requires_certs

_BASE_PORT = 31780
_NS = ("large", "first")


class _Peer:
    """A session that keeps each stream write as it was passed."""

    def __init__(self, nowait):
        self._profile = profile_for(18)
        self._next = 3
        self.streams = defaultdict(list)
        self.resets = []
        self._take = nowait

    def set_stream_priority(self, _sid, _band):
        return True

    async def open_uni_stream(self, initial=b"", priority=None,
                              end_stream=False):
        sid = self._next
        self._next += 4
        self.streams[sid].append((initial, end_stream))
        return sid

    def stream_write_nowait(self, sid, data, end_stream=False, **_kw):
        if self._take:
            self.streams[sid].append((data, end_stream))
        return self._take

    async def stream_write_drain(self, sid, data, end_stream=False):
        self.streams[sid].append((data, end_stream))

    def stream_write(self, sid, data, end_stream=False):
        self.streams[sid].append((data, end_stream))

    def stream_reset(self, sid, code, reliable_size=0):
        self.resets.append(sid)

    def subscribe_done(self, *_a, **_kw):
        pass

    def _unbind_request(self, _rid):
        pass


def _obj(object_id, payload):
    return SimpleNamespace(group_id=0, object_id=object_id, payload=payload,
                           extensions=None, publisher_priority=128,
                           status=None, stream_flags=None)


async def _settle(n=20):
    for _ in range(n):
        await asyncio.sleep(0)


async def _forward(objects, *, peers=2, nowait=True, lost=(), end=False):
    track = _RelayedTrack(("ns", "t"))
    subs = [_Peer(nowait) for _ in range(peers)]
    for rid, peer in enumerate(subs):
        track.add_downstream(peer, 7, rid)
    for d in track.downstream:
        d.lost = set(lost)
    try:
        for oid, payload in enumerate(objects):
            track.on_object(_obj(oid, payload), 0, 0, 0, 0)
            if not end:
                await _settle()
        if end:
            track.on_stream_end(0, 0)
        await _settle()
    finally:
        track.task.cancel()
    return subs


def _wire(payloads):
    hdr = SubgroupHeader(track_alias=7, group_id=0, subgroup_id=0,
                         publisher_priority=128, extensions_present=True,
                         prof=profile_for(18))
    head = hdr.serialize().data
    return head, [hdr.next_object_bytes(p, None, object_id=i)
                  for i, p in enumerate(payloads)]


@pytest.mark.parametrize("nowait", [True, False])
async def test_subscribers_share_the_bytes_of_a_large_first_object(nowait):
    payloads = [b"k" * (_OPEN_WITH_MAX + 1), b"p" * 100]
    a, b = await _forward(payloads, nowait=nowait)
    (wa,), (wb,) = a.streams.values(), b.streams.values()
    head, objects = _wire(payloads)
    for writes in (wa, wb):
        assert [len(w) for w, _ in writes] == [len(head), *map(len, objects)]
        assert [w for w, _ in writes[1:]] == objects
        assert not any(fin for _, fin in writes)
    assert wa[1][0] is wb[1][0]


async def test_a_small_first_object_opens_the_stream():
    payloads = [b"k" * _OPEN_WITH_MAX, b"p" * 100]
    (peer,) = await _forward(payloads, peers=1)
    (writes,) = peer.streams.values()
    head, objects = _wire(payloads)
    assert [len(w) for w, _ in writes] == [
        len(head) + len(objects[0]), len(objects[1])]


async def test_a_large_object_alone_in_its_group_opens_and_ends_the_stream():
    payload = b"k" * (_OPEN_WITH_MAX + 1)
    (peer,) = await _forward([payload], peers=1, end=True)
    ((data, fin),), = peer.streams.values()
    assert fin and payload in data


async def test_a_short_stream_is_reset_after_a_large_first_object():
    payload = b"k" * (_OPEN_WITH_MAX + 1)
    (peer,) = await _forward([payload], peers=1, lost={0}, end=True)
    ((sid, writes),) = peer.streams.items()
    assert len(writes) == 2 and not any(fin for _, fin in writes)
    assert peer.resets == [sid]


# -- loopback ----------------------------------------------------------

@pytest.fixture
def relay_tables():
    tables = (relay._announced, relay._announce_requests, relay._tracks,
              relay._sessions, relay._catalogs, relay._ns_subs,
              relay._track_subs)
    for t in tables:
        t.clear()
    yield
    for t in tables:
        t.clear()


_GOP = 5


def _frame(name, group, i):
    size = 300_000 if i == 0 else 2_000
    return f"{name}.{group}.{i}.".encode().ljust(size, name[-1:].encode())


async def _feed(track, name):
    n = 0
    while True:
        group, i = divmod(n, _GOP)
        await track.send_frame(_frame(name, group, i), key_frame=i == 0,
                               group_id=group, end_of_group=i == _GOP - 1)
        n += 1
        await asyncio.sleep(1 / 30)


@requires_certs
@pytest.mark.parametrize("draft", [18, 22])
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_large_first_objects_arrive_whole_on_two_tracks(
        use_quic, draft, relay_tables):
    port = _BASE_PORT + 2 * (draft == 22) + (not use_quic)
    got = defaultdict(dict)
    feeds = []
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    try:
        async with contextlib.AsyncExitStack() as stack:
            async def connect():
                s = await stack.enter_async_context(MOQTClient(
                    "localhost", port, path="/", use_quic=use_quic,
                    verify_tls=False, supported_drafts=draft).connect())
                await s.client_session_init()
                return s
            pub = await connect()
            for name in ("video-a", "video-b"):
                track = LocTrackPublisher(pub, _NS, name, media_kind="video")
                track.attach()
                feeds.append(asyncio.create_task(_feed(track, name)))
            await pub.publish_namespace(namespace=_NS, wait_response=True)
            for n in range(2):
                sub = await connect()
                for name in ("video-a", "video-b"):
                    def on_object(msg, size, ts, gid, sgid, key=(n, name)):
                        if msg.payload:
                            got[key].setdefault(gid, {})[msg.object_id] = \
                                bytes(msg.payload)
                    await SubscribedTrack(sub, _NS, name,
                                          on_object=on_object).subscribe(
                                              timeout=5)
            await asyncio.sleep(1.5)
    finally:
        for t in feeds:
            t.cancel()
        await asyncio.gather(*feeds, return_exceptions=True)
        handle.close()

    assert len(got) == 4
    for (_, name), groups in got.items():
        whole = [g for g, objects in groups.items() if len(objects) == _GOP]
        assert len(whole) >= 3, {g: len(o) for g, o in groups.items()}
        # The first group may be joined part-way, the last cut by the end.
        assert set(whole) >= set(sorted(groups)[1:-1])
        for g in whole:
            assert groups[g] == {i: _frame(name, g, i) for i in range(_GOP)}
