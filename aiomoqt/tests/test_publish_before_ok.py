"""A track PUBLISHed with Forward State 1 sends its objects before
PUBLISH_OK, as every supported draft allows (d16, d18 and d20 §5.1,
d22 §3.1). Two tracks on one session, over raw QUIC and
WebTransport."""
import asyncio
import contextlib
import time

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.media.loc import LocTrackPublisher
from aiomoqt.server import MOQTServer
from aiomoqt.types import MOQTMessageType

from aiomoqt.tests._certs import CERT, KEY, requires_certs

_PORT = 38440
_NS = "early/send"
_NAMES = ("video", "audio")
_DRAFTS = [16, 18, 20, 22]
_OK_DELAY_S = 0.5
_FRAMES = 5


@contextlib.asynccontextmanager
async def _loopback(port, use_quic, draft, on_publish):
    server = MOQTServer(host="localhost", port=port, certificate=CERT,
                        private_key=KEY, path="/", use_quic=use_quic,
                        supported_drafts=draft)
    server.register_handler(MOQTMessageType.PUBLISH, on_publish)
    handle = await server.serve()
    client = MOQTClient("localhost", port, path="/", use_quic=use_quic,
                        verify_tls=False, supported_drafts=draft)
    try:
        async with client.connect() as session:
            await session.client_session_init()
            yield session
    finally:
        handle.close()


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
@pytest.mark.parametrize("draft", _DRAFTS)
async def test_objects_go_before_publish_ok(draft, use_quic):
    arrived = {name: [] for name in _NAMES}
    ok_at = {}

    async def on_publish(session, msg):
        name = msg.track_name.decode()
        session.register_object_handler(
            msg.track_alias,
            lambda obj, *_: arrived[name].append(time.monotonic()))
        await asyncio.sleep(_OK_DELAY_S)
        ok_at[name] = time.monotonic()
        session.publish_ok(msg, forward=1)

    port = _PORT + 2 * _DRAFTS.index(draft) + (not use_quic)
    async with _loopback(port, use_quic, draft, on_publish) as session:
        tracks = [LocTrackPublisher(session, _NS, name) for name in _NAMES]
        for track in tracks:
            await track.publish(forward=1)
        for i in range(_FRAMES):
            for track in tracks:
                await track.send_frame(b"x" * 100, key_frame=i == 0)
        try:
            async with asyncio.timeout(5.0):
                while (len(ok_at) < len(_NAMES)
                       or any(len(v) < _FRAMES for v in arrived.values())):
                    await asyncio.sleep(0.02)
        except TimeoutError:
            pass
        for track in tracks:
            await track.finish()
    for name in _NAMES:
        assert len(arrived[name]) == _FRAMES, arrived
        assert name in ok_at and arrived[name][0] < ok_at[name], (
            name, arrived[name][:1], ok_at.get(name))
