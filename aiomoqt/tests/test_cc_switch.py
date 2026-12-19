"""Congestion control switched on live sessions while objects flow through
the relay, over raw QUIC and WebTransport."""
import asyncio

import pytest

from aiopquic._binding._transport import _cc_algorithm, _wt_cc_algorithm

from aiomoqt.client import MOQTClient
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.tests.test_relay_forwarding import _reset_relay_state
from aiomoqt.track import PublishedTrack, SubscribedTrack

from aiomoqt.tests._certs import CERT, KEY, requires_certs

pytestmark = requires_certs

_BASE_PORT = 15560
_NS = "cc/switch"
_MIN_OBJECTS = 20


class _Stream(PublishedTrack):
    async def produce(self, out):
        group = 0
        while True:
            for oid in range(10):
                await out.write(group, oid, b"x" * 1000, group_start=oid == 0)
                await asyncio.sleep(0.005)
            group += 1


def _algorithm(session):
    if session._is_wt:
        return _wt_cc_algorithm(session._state)
    return _cc_algorithm(session._quic._cnx_ptr)


async def _until(cond, timeout=5.0):
    async with asyncio.timeout(timeout):
        while not cond():
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_switch_while_objects_flow(use_quic):
    _reset_relay_state()
    port = _BASE_PORT + (not use_quic)
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=20)
    handle = await server.serve()
    got = 0

    def on_object(*_):
        nonlocal got
        got += 1

    try:
        pub_client = MOQTClient("localhost", port, path="/", use_quic=use_quic,
                                verify_tls=False, supported_drafts=20)
        async with pub_client.connect() as pub:
            await pub.client_session_init()
            _Stream(pub, _NS, "video").attach()
            await pub.publish_namespace(namespace=_NS, wait_response=True)
            sub_client = MOQTClient("localhost", port, path="/",
                                    use_quic=use_quic, verify_tls=False,
                                    supported_drafts=20)
            async with sub_client.connect() as sub:
                await sub.client_session_init()
                await SubscribedTrack(sub, _NS, "video",
                                      on_object=on_object).subscribe(timeout=8.0)
                await _until(lambda: got >= _MIN_OBJECTS)
                assert _algorithm(pub) == "bbr"
                assert pub.set_congestion_control_algorithm("cubic") is True
                assert sub.set_congestion_control_algorithm(
                    "bbr1", "Q0.02") is True
                await _until(lambda: _algorithm(pub) == "cubic")
                await _until(lambda: _algorithm(sub) == "bbr1")
                before = got
                await _until(lambda: got >= before + _MIN_OBJECTS)
                with pytest.raises(ValueError):
                    pub.set_congestion_control_algorithm("bbr2")
            assert sub.set_congestion_control_algorithm("cubic") is False
    finally:
        handle.close()
    assert got >= 2 * _MIN_OBJECTS
