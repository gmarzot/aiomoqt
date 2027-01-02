"""A FETCH cancelled while its stream waits on a slow link: the publisher's
writer returns at once, before the reset is acknowledged, and the stream's
queued bytes leave the transport. The other track's FETCH on the session
completes. Raw QUIC and WebTransport."""
import asyncio
import contextlib

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.messages.data import FetchObject
from aiomoqt.server import MOQTServer
from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._slow_link import SlowLink
from aiomoqt.types import MOQTMessageType

pytestmark = requires_certs

_BASE_PORT = 17250
_CASES = [(16, True), (16, False), (22, True), (22, False)]
# A half-second round trip: an acknowledged reset is half a second late.
_RATE, _DELAY = 4_000_000, 0.25
_SIZE = 50_000
_OBJECTS = {"a": 120, "b": 20}        # a: 6 MB, 12 s on the link


def _objects(n):
    return [FetchObject(group_id=0, subgroup_id=0, object_id=o,
                        publisher_priority=128, payload=bytes([o]) * _SIZE)
            for o in range(n)]


@contextlib.asynccontextmanager
async def _path(port, draft, use_quic, served):
    loop = asyncio.get_running_loop()

    async def on_fetch(session, msg):
        name = msg.track_name.decode()
        session.fetch_ok(request_id=msg.request_id, largest_group_id=0,
                         largest_object_id=_OBJECTS[name] - 1)
        served[name] = {"session": session, "rid": msg.request_id}
        await session.serve_fetch(msg.request_id, _objects(_OBJECTS[name]))
        served[name]["done"] = loop.time()

    server = MOQTServer(host="127.0.0.1", port=port, certificate=CERT,
                        private_key=KEY, path="/", use_quic=use_quic,
                        supported_drafts=draft)
    server.register_handler(MOQTMessageType.FETCH, on_fetch)
    handle = await server.serve()
    try:
        async with SlowLink(port, _RATE, delay=_DELAY, queue=0.2) as front:
            client = MOQTClient("127.0.0.1", front, path="/",
                                use_quic=use_quic, verify_tls=False,
                                supported_drafts=draft)
            async with client.connect() as session:
                await session.client_session_init()
                yield session
    finally:
        handle.close()


@pytest.mark.parametrize("draft, use_quic", _CASES, ids=[
    f"d{d}-{'quic' if q else 'wt'}" for d, q in _CASES])
async def test_fetch_cancel_frees_the_stream_at_once(draft, use_quic):
    served = {}
    loop = asyncio.get_running_loop()
    port = _BASE_PORT + _CASES.index((draft, use_quic))
    async with _path(port, draft, use_quic, served) as session:
        got = {"a": [], "b": []}
        fetches = {name: session.fetch(
                       "ns", name, start_group=0, start_object=0,
                       end_group=0, end_object=_OBJECTS[name],
                       on_object=lambda m, *_, name=name:
                           got[name].append(m.object_id))
                   for name in _OBJECTS}
        async with asyncio.timeout(10):
            while not (got["a"] and "a" in served):
                await asyncio.sleep(0.01)
        pub = served["a"]["session"]
        sid = pub._served_fetch_streams[served["a"]["rid"]]
        assert pub._quic.tx_data_ring_used(sid) > 0, "writer not waiting"
        assert "done" not in served["a"]

        reset_at = []
        real_reset = pub.stream_reset

        def note_reset(stream_id, *a, **kw):
            if stream_id == sid and not reset_at:
                reset_at.append(loop.time())
            real_reset(stream_id, *a, **kw)
        pub.stream_reset = note_reset

        assert session.cancel_fetch(fetches["a"].request_id)
        async with asyncio.timeout(5):
            while not reset_at:
                await asyncio.sleep(0.005)
        assert pub._quic.tx_data_ring_used(sid) == 0
        async with asyncio.timeout(5):
            while "done" not in served["a"]:
                await asyncio.sleep(0.005)
        late = served["a"]["done"] - reset_at[0]
        assert late < _DELAY, f"writer returned {late:.3f}s after the reset"
        assert len(got["a"]) < _OBJECTS["a"]

        b = fetches["b"].request_id
        assert await session.await_fetch_done(b, timeout=20)
        assert got["b"] == list(range(_OBJECTS["b"]))
        assert session._close_err is None and pub._close_err is None
