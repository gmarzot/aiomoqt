"""A produce() track's write(..., end_of_group=True) sets the
END_OF_GROUP bit on a DATAGRAM track's datagram, and only on that one;
peers in step share its bytes under their own key. A stream track is
unchanged. Three tracks on each of two publisher sessions, every draft,
raw QUIC and WebTransport."""
import asyncio
import contextlib
from types import SimpleNamespace

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.context import profile_for
from aiomoqt.delivery import StreamMapping, SubgroupDelivery
from aiomoqt.server import MOQTServer
from aiomoqt.track import PublishedTrack
from aiomoqt.types import MOQTMessageType, ObjectStatus
from aiomoqt.utils.buffer import Buffer

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._procs import free_udp_port

_NS = "dgrameog/live"
_DRAFTS = pytest.mark.parametrize("draft", [16, 18, 20, 22])
_GROUP = 4


def _end_bit(raw: bytes, draft: int) -> bool:
    buf = Buffer(data=raw)
    buf.vi64 = profile_for(draft).vi64
    return bool(buf.pull_vint() & 0x02)


@_DRAFTS
def test_end_and_plain_datagrams_share_apart(draft):
    session = SimpleNamespace(_profile=profile_for(draft))
    one, two = (SubgroupDelivery(session, 3, mapping=StreamMapping.DATAGRAM)
                for _ in range(2))
    encoded = []
    end = one._end_datagram_bytes(7, 3, b"x", None, encoded)
    plain = two._datagram_bytes(7, 3, b"x", None, encoded)
    assert _end_bit(end, draft) and not _end_bit(plain, draft)
    assert two._end_datagram_bytes(7, 3, b"x", None, encoded) is end
    assert one._datagram_bytes(7, 3, b"x", None, encoded) is plain


class _Groups(PublishedTrack):
    """Groups of _GROUP objects at about 200 objects/s; with `ends`, each
    group's last object is written with end_of_group."""
    ends = True

    async def produce(self, out):
        group = 0
        while True:
            for oid in range(_GROUP):
                await out.write(group, oid, bytes(40), group_start=oid == 0,
                                end_of_group=self.ends and oid == _GROUP - 1)
                await asyncio.sleep(0.005)
            group += 1


class _DatagramEnds(_Groups):
    mapping = StreamMapping.DATAGRAM


class _Datagrams(_Groups):
    mapping = StreamMapping.DATAGRAM
    ends = False


class _Streams(_Groups):
    mapping = StreamMapping.PER_GROUP


_TRACKS = {"dgram-ends": _DatagramEnds, "dgram": _Datagrams,
           "stream": _Streams}


@contextlib.asynccontextmanager
async def _two_peers(draft, use_quic):
    """Every track served on two publisher sessions; yields the tracks
    and the server's two sessions."""
    port = free_udp_port()
    peers: asyncio.Queue = asyncio.Queue()

    async def on_namespace(session, msg):
        session.publish_namespace_ok(msg)
        await peers.put(session)

    server = MOQTServer(host="localhost", port=port, certificate=CERT,
                        private_key=KEY, path="/", use_quic=use_quic,
                        supported_drafts=draft)
    server.register_handler(MOQTMessageType.PUBLISH_NAMESPACE, on_namespace)
    handle = await server.serve()
    try:
        async with contextlib.AsyncExitStack() as stack:
            pubs = []
            for _ in range(2):
                client = MOQTClient("localhost", port, path="/",
                                    use_quic=use_quic, verify_tls=False,
                                    supported_drafts=draft)
                pub = await stack.enter_async_context(client.connect())
                await pub.client_session_init()
                pubs.append(pub)
            tracks = {}
            for name, cls in _TRACKS.items():
                track = cls(pubs[0], namespace=_NS, trackname=name,
                            object_size=40, group_size=_GROUP)
                track.add_session(pubs[1])
                for pub in pubs:
                    track.attach(pub)
                tracks[name] = track
            for pub in pubs:
                await pub.publish_namespace(namespace=_NS, wait_response=True)
            srvs = [await asyncio.wait_for(peers.get(), 3) for _ in pubs]
            yield tracks, srvs
    finally:
        handle.close()


def _record(seen, name):
    def on_object(obj, _n, _ts, group_id, _subgroup):
        seen[name].append((group_id, obj.object_id,
                           bool(getattr(obj, "end_of_group", False)),
                           obj.status))
    return on_object


# A stream group: its objects, then the END_OF_GROUP marker after them.
_STREAM_GROUP = [(o, ObjectStatus.NORMAL) for o in range(_GROUP)] + [
    (_GROUP, ObjectStatus.END_OF_GROUP)]


@requires_certs
@_DRAFTS
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_datagram_end_of_group_bit(use_quic, draft):
    async with _two_peers(draft, use_quic) as (tracks, srvs):
        views = []
        for srv in srvs:
            seen = {name: [] for name in _TRACKS}
            for name in _TRACKS:
                srv.subscribe(_NS, name, on_object=_record(seen, name))
            views.append(seen)
        await asyncio.sleep(1.0)

        lanes = tracks["dgram-ends"]._out.lanes
        assert len(lanes) == 2
        assert all(ln.writer._datagrams_shared for ln in lanes)
        for seen in views:
            ends, plain, stream = seen["dgram-ends"], seen["dgram"], \
                seen["stream"]
            assert any(o == _GROUP - 1 for _, o, _, _ in ends), ends
            assert all(bit == (o == _GROUP - 1)
                       for _, o, bit, _ in ends), ends
            assert plain and not any(bit for _, _, bit, _ in plain)
            groups = {}
            for g, o, _, status in stream:
                groups.setdefault(g, []).append((o, status))
            whole = [groups[g] for g in sorted(groups)[:-1]]
            assert whole and all(
                objs == _STREAM_GROUP for objs in whole), groups
