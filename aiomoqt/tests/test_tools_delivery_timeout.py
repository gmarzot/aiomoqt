"""--delivery-timeout on every tool and example that subscribes or
publishes: subscribers put OBJECT_ and SUBGROUP_DELIVERY_TIMEOUT in each
SUBSCRIBE (moq-fabric: its SUBSCRIBE_INFO), publishers put them in the
Track Properties every subscriber receives; without the flag nothing
changes. Over raw QUIC and WebTransport where a MoQT session carries it."""
import asyncio
import contextlib
import sys
from types import SimpleNamespace

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.examples import join_example, pub_example, sub_example
from aiomoqt.messages.subscribe import Subscribe
from aiomoqt.moq_fabric import FabricNode
from aiomoqt.protocol import _MOQTSessionMixin
from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._procs import free_udp_port
from aiomoqt.tests.test_bench_delivery_timeout import (  # noqa: F401
    _NS, _Rig, _timeouts, _until, tables)
from aiomoqt.tools import loopback_bench, moq_fabric_bench, pub_bench
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.tools import pub_server
from aiomoqt.track import SubscribedTrack
from aiomoqt.types import ParamType

_QUIC = pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
_SUBGROUP = 0x06
_RENDEZVOUS_TIMEOUT = 0x04
_TIMEOUT = 300


def _url(use_quic, port):
    return (f"moqt://localhost:{port}" if use_quic
            else f"https://localhost:{port}/")


async def _stopped(task):
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await asyncio.wait_for(task, 5)


# -- subscribers -------------------------------------------------------

@requires_certs
@_QUIC
@pytest.mark.parametrize("ms", [_TIMEOUT, 0], ids=["flag", "default"])
async def test_sub_example_asks_for_it(use_quic, ms, tables, monkeypatch):  # noqa: F811
    monkeypatch.setattr(sub_example, "args",
                        SimpleNamespace(keylogfile=None), raising=False)
    async with _Rig(use_quic) as rig:
        task = asyncio.create_task(sub_example.main(
            "localhost", rig.port, "/", _NS, "video", use_quic, False,
            False, insecure=True, draft=rig.draft, duration_s=5,
            delivery_timeout_ms=ms))
        try:
            assert await _until(lambda: _timeouts(rig) == {(ms, ms)})
        finally:
            await _stopped(task)


@requires_certs
@_QUIC
@pytest.mark.parametrize("draft", [18, 22])
@pytest.mark.parametrize("ms", [_TIMEOUT, 0], ids=["flag", "default"])
async def test_join_example_asks_for_it(use_quic, draft, ms, tables,  # noqa: F811
                                        monkeypatch):
    """Its SUBSCRIBE carries the delivery timeouts asked for and no
    parameter 0x04, RENDEZVOUS_TIMEOUT from d18 (MAX_CACHE_DURATION is
    the publisher's Track Property, never a SUBSCRIBE parameter)."""
    monkeypatch.setattr(join_example, "args",
                        SimpleNamespace(keylogfile=None), raising=False)
    sent = []
    real = _MOQTSessionMixin._send_request

    def recorded(self, request_id, msg):
        if self._is_client and isinstance(msg, Subscribe):
            sent.append({int(k): v for k, v in (msg.parameters or {}).items()})
        return real(self, request_id, msg)
    monkeypatch.setattr(_MOQTSessionMixin, "_send_request", recorded)
    async with _Rig(use_quic, draft) as rig:
        task = asyncio.create_task(join_example.main(
            "localhost", rig.port, "/", _NS, "video", use_quic, False,
            insecure=True, draft=draft, delivery_timeout_ms=ms))
        try:
            assert await _until(lambda: _timeouts(rig) == {(ms, ms)})
        finally:
            await _stopped(task)
    (params,) = sent
    assert _RENDEZVOUS_TIMEOUT not in params, params


@requires_certs
@_QUIC
@pytest.mark.parametrize("ms", [_TIMEOUT, 0], ids=["flag", "default"])
async def test_loopback_bench_asks_for_it(use_quic, ms, monkeypatch, capsys):
    seen = []
    real = loopback_bench._on_subscribe

    async def recorded(session, msg, args, tracks):
        seen.append(dict(msg.parameters or {}))
        await real(session, msg, args, tracks)
    monkeypatch.setattr(loopback_bench, "_on_subscribe", recorded)
    argv = ["loopback_bench", "-p", str(free_udp_port()), "-t", "1",
            "-s", "200", "-r", "100", "--cert", CERT, "--key", KEY, "-k",
            "-Q" if use_quic else "-W"]
    if ms:
        argv += ["--delivery-timeout", str(ms)]
    monkeypatch.setattr(sys, "argv", argv)
    await loopback_bench.main()
    (params,) = seen
    want = {ParamType.DELIVERY_TIMEOUT: ms, _SUBGROUP: ms} if ms else {}
    assert {k: v for k, v in params.items()
            if int(k) in (ParamType.DELIVERY_TIMEOUT, _SUBGROUP)} == want


@requires_certs
@pytest.mark.parametrize("flags, ms", [(["--delivery-timeout", "300"], 300),
                                       ([], 5000),
                                       (["--delivery-timeout", "0"], 0)],
                         ids=["flag", "default", "none"])
async def test_moq_fabric_bench_asks_for_it(flags, ms):
    port = free_udp_port()
    async with FabricNode(label="via", bind="127.0.0.1", port=port,
                          cert=CERT, key=KEY) as via:
        args = moq_fabric_bench.parse_args([
            "--peer", f"127.0.0.1:{port}", "--role", "sub", "-T", "t-dt",
            "-t", "3", "-i", "0", *flags])
        task = asyncio.create_task(moq_fabric_bench.run(args))
        try:
            assert await _until(lambda: any(
                s.name == b"t-dt" for s in via.remote_subscribes()))
            (sub,) = [s for s in via.remote_subscribes() if s.name == b"t-dt"]
            assert sub.delivery_timeout_ms == ms
        finally:
            await _stopped(task)


# -- publishers --------------------------------------------------------

def _carried(props, ms):
    """The delivery timeout Track Properties in `props` are `ms` (0:
    none)."""
    props = {int(k): v for k, v in (props or {}).items()}
    got = {k: props[k] for k in (ParamType.DELIVERY_TIMEOUT, _SUBGROUP)
           if k in props}
    return got == ({ParamType.DELIVERY_TIMEOUT: ms, _SUBGROUP: ms}
                   if ms else {})


class _Relay:
    """aiomoqt-relay with nothing published."""

    def __init__(self, use_quic, draft=22):
        self.use_quic, self.draft = use_quic, draft
        self.port = free_udp_port()

    async def __aenter__(self):
        self.server = relay._build_server(
            "localhost", self.port, CERT, KEY, use_quic=self.use_quic,
            draft=self.draft)
        self.handle = await self.server.serve()
        self.stack = contextlib.AsyncExitStack()
        return self

    async def subscribe(self, ns, name):
        """A subscription to `ns`/`name` once a publisher serves it."""
        client = MOQTClient("localhost", self.port, path="/",
                            use_quic=self.use_quic, verify_tls=False,
                            supported_drafts=self.draft)
        s = await self.stack.enter_async_context(client.connect())
        await s.client_session_init()
        for _ in range(100):
            track = SubscribedTrack(s, ns, name)
            try:
                await track.subscribe(timeout=2)
                return track
            except Exception:
                await asyncio.sleep(0.1)
        raise AssertionError(f"no publisher of {ns}/{name}")

    async def __aexit__(self, *exc):
        with contextlib.suppress(Exception):
            await self.stack.aclose()
        self.handle.close()


@requires_certs
@_QUIC
@pytest.mark.parametrize("ms", [_TIMEOUT, 0], ids=["flag", "default"])
async def test_pub_bench_sends_it(use_quic, ms, tables, monkeypatch):  # noqa: F811
    async with _Relay(use_quic) as rig:
        argv = ["pub_bench", _url(use_quic, rig.port), "-k", "-N", _NS,
                "-T", "pb", "-t", "6", "-r", "30", "--draft", "22"]
        if ms:
            argv += ["--delivery-timeout", str(ms)]
        monkeypatch.setattr(sys, "argv", argv)
        task = asyncio.create_task(pub_bench.run(pub_bench.parse_args()))
        try:
            track = await rig.subscribe(_NS, "pb")
            assert _carried(track.track_properties, ms), track.track_properties
        finally:
            await _stopped(task)


@requires_certs
@_QUIC
@pytest.mark.parametrize("ms", [_TIMEOUT, 0], ids=["flag", "default"])
async def test_pub_example_sends_it(use_quic, ms, tables, monkeypatch):  # noqa: F811
    monkeypatch.setattr(pub_example, "args",
                        SimpleNamespace(keylogfile=None), raising=False)
    async with _Relay(use_quic) as rig:
        task = asyncio.create_task(pub_example.main(
            "localhost", rig.port, "/", _NS, "pe", False, use_quic, False,
            insecure=True, draft=22, duration_s=6, delivery_timeout_ms=ms))
        try:
            track = await rig.subscribe(_NS, "pe")
            assert _carried(track.track_properties, ms), track.track_properties
        finally:
            await _stopped(task)


@requires_certs
@_QUIC
@pytest.mark.parametrize("fanout", [False, True], ids=["generator", "fanout"])
@pytest.mark.parametrize("ms", [_TIMEOUT, 0], ids=["flag", "default"])
async def test_pub_server_sends_it(use_quic, fanout, ms, monkeypatch):
    port = free_udp_port()
    argv = ["pub_server", "--cert", CERT, "--key", KEY, "-p", str(port),
            "-Q" if use_quic else "-W", "-r", "30",
            *(["--fanout"] if fanout else [])]
    if ms:
        argv += ["--delivery-timeout", str(ms)]
    monkeypatch.setattr(sys, "argv", argv)
    server, _ = pub_server._build_server(pub_server.parse_args())
    handle = await server.serve()
    try:
        client = MOQTClient("localhost", port, path="/", use_quic=use_quic,
                            verify_tls=False)
        async with client.connect() as session:
            await session.client_session_init()
            track = SubscribedTrack(session, "aiomoqt", "track")
            await track.subscribe()
            assert _carried(track.track_properties, ms), track.track_properties
            track.unsubscribe()
    finally:
        await server.close_sessions()
        handle.close()


# -- flags -------------------------------------------------------------

@pytest.mark.parametrize("tool", ["pub_bench", "pub_server"])
def test_publishers_refuse_a_negative_timeout(tool, monkeypatch, capsys):
    mod = pub_bench if tool == "pub_bench" else pub_server
    argv = ([tool, "moqt://h:1"] if tool == "pub_bench"
            else [tool, "--cert", CERT, "--key", KEY])
    monkeypatch.setattr(sys, "argv", [*argv, "--delivery-timeout", "-1"])
    with pytest.raises(SystemExit):
        mod.parse_args()
    assert "milliseconds" in capsys.readouterr().err


def test_sub_example_needs_a_track_name(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["sub_example", "moqt://h:1",
                                      "--delivery-timeout", "300"])
    with pytest.raises(SystemExit):
        sub_example.parse_args()
    assert "--delivery-timeout needs -T" in capsys.readouterr().err


def test_join_example_asks_for_none_by_default(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["join_example", "moqt://h:1"])
    assert join_example.parse_args().delivery_timeout == 0
