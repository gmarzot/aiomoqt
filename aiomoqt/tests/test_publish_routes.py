"""The peer's PUBLISHes are routed by namespace prefix: each goes to the
handler of its longest registered prefix, the rest to await_publish(). Two
routes and an unrouted track on one session, over raw QUIC and WebTransport."""
import asyncio
import contextlib

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.delivery import StreamMapping
from aiomoqt.server import MOQTServer
from aiomoqt.track import PublishedTrack

from aiomoqt.tests._certs import CERT, KEY, requires_certs

pytestmark = requires_certs

_BASE_PORT = 37200
_DRAFTS = (18, 22)


def _cases():
    return pytest.mark.parametrize(
        "draft, use_quic", [(d, q) for d in _DRAFTS for q in (True, False)],
        ids=[f"d{d}-{'quic' if q else 'wt'}" for d in _DRAFTS
             for q in (True, False)])


def _port(offset, draft, use_quic):
    return _BASE_PORT + offset + 2 * _DRAFTS.index(draft) + (not use_quic)


class _Objects(PublishedTrack):
    """Writes its name as objects 0 and 1 of group 0."""

    mapping = StreamMapping.PER_GROUP

    async def produce(self, out):
        name = self.trackname.encode()
        await out.write(0, 0, name + b".0", group_start=True)
        await out.write(0, 1, name + b".1")
        await asyncio.Event().wait()


@contextlib.asynccontextmanager
async def _peers(port, use_quic, draft):
    """Yields (client session, server session)."""
    peer = asyncio.get_running_loop().create_future()
    server = MOQTServer(host="localhost", port=port, certificate=CERT,
                        private_key=KEY, path="/", use_quic=use_quic,
                        supported_drafts=draft)
    server.register_session_handler(
        lambda s: peer.done() or peer.set_result(s))
    handle = await server.serve()
    try:
        client = MOQTClient("localhost", port, path="/", use_quic=use_quic,
                            verify_tls=False, supported_drafts=draft)
        async with client.connect() as pub:
            await pub.client_session_init()
            yield pub, await asyncio.wait_for(peer, 5.0)
    finally:
        handle.close()


@_cases()
async def test_publishes_go_to_the_longest_matching_route(draft, use_quic):
    async with _peers(_port(0, draft, use_quic), use_quic, draft) as (
            pub, srv):
        routed = {"x": [], "deep": []}
        objects = {}

        def _accept(key):
            def handler(msg):
                name = msg.track_name.decode()
                routed[key].append(name)
                srv._track_aliases[msg.track_alias] = msg.request_id
                srv.register_object_handler(
                    msg.track_alias,
                    lambda m, *_: objects.setdefault(name, []).append(
                        bytes(m.payload)))
                srv.publish_ok(msg, forward=1)
            return handler

        srv.register_publish_route((b"a", b"x"), _accept("x"))

        async def deep(msg):
            await asyncio.sleep(0)
            _accept("deep")(msg)
        srv.register_publish_route("a/x/deep", deep)

        for ns, name in (("a/x", "t1"), ("a/x/deep", "t2"),
                         ("a/x/deep/er", "t3"), ("b", "t4"),
                         ("a/xy", "t5")):
            await _Objects(pub, ns, name).publish()

        offered = sorted([(await srv.await_publish(timeout=5.0))
                          .track_name.decode() for _ in range(2)])
        assert offered == ["t4", "t5"]
        for _ in range(250):
            if len(objects) == 3 and all(len(v) == 2 for v in objects.values()):
                break
            await asyncio.sleep(0.02)
        assert routed["x"] == ["t1"]
        assert sorted(routed["deep"]) == ["t2", "t3"]
        assert objects == {n: [n.encode() + b".0", n.encode() + b".1"]
                           for n in ("t1", "t2", "t3")}

        srv.unregister_publish_route((b"a", b"x"))
        await _Objects(pub, "a/x", "t6").publish()
        assert (await srv.await_publish(timeout=5.0)).track_name == b"t6"
        assert routed["x"] == ["t1"]
        assert pub._close_err is None and srv._close_err is None
