"""A reset subgroup stream keeps its header, exactly, so that the
subscriber can count the stream (d22 §11.3.2): a publisher ending a track
with streams open, or cutting a group from produce(), and aiomoqt-relay
when a subscriber leaves and when it passes on its publisher's reset. Two tracks on one session, over raw QUIC
and WebTransport."""
import asyncio

import pytest

from aiomoqt.messages import SubgroupHeader
from aiomoqt.protocol import _MOQTSessionMixin
from aiomoqt.tests._certs import requires_certs
from aiomoqt.tests.test_relay_send_lanes import (  # noqa: F401
    _NS, _relay, _Sub, _until, relay_tables)
from aiomoqt.tests.test_track_close_lifecycle import _tracks
from aiomoqt.track import PublishedTrack
from aiomoqt.utils.buffer import Buffer

pytestmark = requires_certs

_PORT = 40120
_NAMES = ("video", "audio")
_CASES = pytest.mark.parametrize(
    "draft, use_quic", [(d, q) for d in (18, 22) for q in (True, False)],
    ids=[f"d{d}-{'quic' if q else 'wt'}" for d in (18, 22)
         for q in (True, False)])


@pytest.fixture
def resets(monkeypatch):
    """(session, bytes the stream opened with, bytes kept) of each reset
    of a stream opened with data, in order."""
    opened, out = {}, []
    open_, nowait, reset = (_MOQTSessionMixin.open_uni_stream,
                            _MOQTSessionMixin.open_uni_stream_nowait,
                            _MOQTSessionMixin.stream_reset)

    async def open_uni_stream(self, initial=b"", **kw):
        sid = await open_(self, initial=initial, **kw)
        opened[id(self), sid] = bytes(initial)
        return sid

    def open_uni_stream_nowait(self, initial, on_created=None, **kw):
        def created(sid):
            opened[id(self), sid] = bytes(initial)
            if on_created is not None:
                on_created(sid)
        return nowait(self, initial, on_created=created, **kw)

    def stream_reset(self, sid, *a, reliable_size=0, **kw):
        initial = opened.get((id(self), sid))
        if initial:
            out.append((self, initial, reliable_size))
        return reset(self, sid, *a, reliable_size=reliable_size, **kw)

    for f in (open_uni_stream, open_uni_stream_nowait, stream_reset):
        monkeypatch.setattr(_MOQTSessionMixin, f.__name__, f)
    return out


def _aliases(resets):
    """Track aliases in the kept bytes, each exactly one header."""
    out = set()
    for session, initial, kept in resets:
        prof = session._profile
        assert 0 < kept < len(initial), (kept, len(initial))
        buf = Buffer(data=initial[:kept], vi64=prof.vi64)
        header = SubgroupHeader.deserialize(buf, buf.pull_vint(), prof=prof)
        assert buf.tell() == kept
        out.add(header.track_alias)
    return out


@_CASES
async def test_a_publisher_ending_its_tracks(draft, use_quic, resets):
    async with _tracks(40, draft, use_quic) as (_rx, pubs, subs, _counts):
        for pub in pubs.values():
            (sub,) = pub._subs
            await _until(lambda sub=sub: sub.senders)
            pub.end()
        for sub in subs.values():
            await asyncio.wait_for(sub.wait_closed(), 4)
        assert len(resets) == 2 == len(_aliases(resets))


class _Producer(PublishedTrack):
    """Groups cut after 5 objects, 10 ms apart."""

    async def produce(self, out):
        for gid in range(10_000):
            for oid in range(5):
                await out.write(gid, oid, b"p" * 500, group_start=oid == 0)
                await asyncio.sleep(0.01)
            out.reset_group()


@_CASES
async def test_a_producing_publisher_cutting_its_groups(
        draft, use_quic, resets, relay_tables):  # noqa: F811
    port = _PORT + 8 + 2 * (draft == 22) + (not use_quic)
    async with _relay(port, use_quic, draft) as connect:
        pub, rx = await connect(), await connect()
        tracks = [_Producer(pub, _NS, name) for name in _NAMES]
        for t in tracks:
            t.attach()
        await pub.publish_namespace(namespace=_NS, wait_response=True)
        subs = [_Sub() for _ in _NAMES]
        for sub, name in zip(subs, _NAMES):
            await sub.subscribe(rx, name)
        assert await _until(lambda: all(s.count > 20 for s in subs))
        assert len(_aliases([r for r in resets if r[0] is pub])) == 2


@_CASES
@pytest.mark.parametrize("how", ["leaves", "publisher resets"])
async def test_the_relay(draft, use_quic, how, resets,
                         relay_tables):  # noqa: F811
    port = (_PORT + 4 * (how == "leaves") + 2 * (draft == 22)
            + (not use_quic))
    async with _relay(port, use_quic, draft) as connect:
        pub = await connect()
        tracks = [PublishedTrack(pub, namespace=_NS, trackname=name,
                                 object_size=500, group_size=200, rate=100)
                  for name in _NAMES]
        for t in tracks:
            t.attach()
        await pub.publish_namespace(namespace=_NS, wait_response=True)
        rx = await connect()
        subs = [_Sub() for _ in _NAMES]
        taken = [await sub.subscribe(rx, name)
                 for sub, name in zip(subs, _NAMES)]
        assert await _until(lambda: all(s.count > 5 for s in subs))
        if how == "leaves":
            for t in taken:
                t.unsubscribe()
        else:
            for t in tracks:
                t.end()

        def relayed():
            return [r for r in resets if r[0] not in (pub, rx)]
        assert await _until(lambda: len(relayed()) >= 2)
        assert len(_aliases(relayed())) == 2
