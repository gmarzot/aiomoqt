"""mtu_max reaches aiopquic on both ends, raw QUIC and WebTransport, from
serve(), serve_dual() and workers; --mtu-max maps to it; a set value is
refused at startup by an aiopquic without it or above its build's limit."""
import argparse
import asyncio
import dataclasses
import sys
import types
from typing import Optional

import pytest
from aiopquic.quic.configuration import QuicConfiguration

from aiomoqt import client as client_mod
from aiomoqt import server as server_mod
from aiomoqt.client import MOQTClient, check_mtu_max
from aiomoqt.server import MOQTServer
from aiomoqt.track import PublishedTrack, SubscribedTrack
from aiomoqt.types import MOQTMessageType
from aiomoqt.utils import cli
from aiomoqt.utils.workers import _transport_options

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._procs import free_udp_port

SUPPORTED = client_mod._mtu_max_supported()
MTU = 1400


@dataclasses.dataclass
class _MtuConfiguration(QuicConfiguration):
    """A configuration with mtu_max, for an aiopquic without it."""
    mtu_max: Optional[int] = None


@dataclasses.dataclass
class _CheckedMtuConfiguration(_MtuConfiguration):
    """Refuses sizes below 1252, as aiopquic does, and no others."""

    def __post_init__(self) -> None:
        if self.mtu_max is not None and self.mtu_max < 1252:
            raise ValueError(f"mtu_max {self.mtu_max} is below 1252")


@dataclasses.dataclass
class _PlainConfiguration:
    max_data: int = 0


def _use_configuration(monkeypatch, cls) -> None:
    for mod in (client_mod, server_mod):
        monkeypatch.setattr(mod, "QuicConfiguration", cls)


def _size_limit(monkeypatch, **names) -> None:
    """Probe a stand-in module for the build's packet-size limit."""
    mod = types.ModuleType("_mtu_max_limits")
    for name, value in names.items():
        setattr(mod, name, value)
    monkeypatch.setitem(sys.modules, mod.__name__, mod)
    monkeypatch.setattr(client_mod, "_MAX_PACKET_SIZE_SOURCES", (mod.__name__,))


@pytest.fixture
def mtu_capable(monkeypatch):
    """The installed aiopquic as one with mtu_max, real or stand-in."""
    if not SUPPORTED:
        _use_configuration(monkeypatch, _MtuConfiguration)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser()
    cli.add_session(p)
    return p


# -- refusal at startup ------------------------------------------------

async def test_aiopquic_without_mtu_max_refuses_a_set_value(monkeypatch,
                                                            capsys):
    _use_configuration(monkeypatch, _PlainConfiguration)
    message = "needs aiopquic with mtu_max support"
    with pytest.raises(RuntimeError, match=f"^mtu_max {message}"):
        MOQTClient("localhost", 1, mtu_max=MTU)
    with pytest.raises(RuntimeError, match=message):
        MOQTServer(host="localhost", port=1, certificate=CERT,
                   private_key=KEY, mtu_max=MTU)
    with pytest.raises(argparse.ArgumentTypeError, match=f"^{message}"):
        cli.mtu_size(str(MTU))
    with pytest.raises(SystemExit):
        _parser().parse_args(["--mtu-max", str(MTU)])
    assert f"argument --mtu-max: {message}" in capsys.readouterr().err
    MOQTClient("localhost", 1)
    MOQTServer(host="localhost", port=1, certificate=CERT, private_key=KEY)


@pytest.mark.parametrize("name", client_mod._MAX_PACKET_SIZE_NAMES)
def test_size_above_the_build_limit_is_refused_early(mtu_capable,
                                                     monkeypatch, name):
    _size_limit(monkeypatch, **{name: 1536})
    with pytest.raises(ValueError, match="mtu_max 9000 is above 1536.*jumbo"):
        MOQTClient("localhost", 1, mtu_max=9000)
    with pytest.raises(argparse.ArgumentTypeError,
                       match="^9000 is above 1536"):
        cli.mtu_size("9000")
    check_mtu_max(1536)


def test_without_a_build_limit_aiopquic_checks_the_size(monkeypatch):
    _use_configuration(monkeypatch, _CheckedMtuConfiguration)
    _size_limit(monkeypatch)
    check_mtu_max(9000)
    with pytest.raises(ValueError, match="below 1252"):
        MOQTClient("localhost", 1, mtu_max=1000)
    with pytest.raises(argparse.ArgumentTypeError, match="^1000 is below"):
        cli.mtu_size("1000")


def test_mtu_max_must_be_a_number():
    with pytest.raises(argparse.ArgumentTypeError, match="not a number"):
        cli.mtu_size("jumbo")


# -- CLI mapping -------------------------------------------------------

def test_transport_kwargs_maps_mtu_max(mtu_capable):
    p = _parser()
    assert cli.transport_kwargs(p.parse_args(["--mtu-max", str(MTU)]))[
        "mtu_max"] == MTU
    assert "mtu_max" not in cli.transport_kwargs(p.parse_args([]))


def test_describe_transport_shows_mtu_max():
    assert cli.describe_transport(argparse.Namespace(mtu_max=MTU)).endswith(
        f"  mtu_max={MTU} B")
    assert "mtu_max" not in cli.describe_transport(argparse.Namespace())


def test_worker_configs_carry_mtu_max():
    assert _transport_options({"mtu_max": MTU, "draft": 18}) == {
        "mtu_max": MTU}


# -- plumbing into aiopquic ---------------------------------------------

@requires_certs
@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("mode", ["quic", "wt", "dual"])
async def test_server_configuration_takes_mtu_max(mtu_capable, monkeypatch,
                                                  mode, workers):
    seen = []

    def capture(*args, configuration=None, **kwargs):
        seen.append((configuration, kwargs.get("workers", 1)))

    for name in ("aiopquic_serve", "serve_webtransport", "serve_dispatch"):
        monkeypatch.setattr(server_mod, name, capture)
    monkeypatch.setattr(server_mod, "_check_udp_port_free", lambda *a: None)
    server = MOQTServer(host="localhost", port=1, certificate=CERT,
                        private_key=KEY, use_quic=mode == "quic",
                        workers=workers, mtu_max=MTU)
    server.serve_dual() if mode == "dual" else server.serve()
    assert [(c.mtu_max, w) for c, w in seen] == [(MTU, workers)]


@requires_certs
@pytest.mark.parametrize("mode", ["quic", "wt", "dual"])
async def test_server_configuration_unset_by_default(monkeypatch, mode):
    seen = []

    def capture(*args, configuration=None, **kwargs):
        seen.append(configuration)

    for name in ("aiopquic_serve", "serve_webtransport", "serve_dispatch"):
        monkeypatch.setattr(server_mod, name, capture)
    monkeypatch.setattr(server_mod, "_check_udp_port_free", lambda *a: None)
    server = MOQTServer(host="localhost", port=1, certificate=CERT,
                        private_key=KEY, use_quic=mode == "quic")
    server.serve_dual() if mode == "dual" else server.serve()
    assert getattr(seen[0], "mtu_max", None) is None


def test_quic_client_configuration_takes_mtu_max(mtu_capable):
    client = MOQTClient("localhost", 1, use_quic=True, mtu_max=MTU)
    client.connect()
    assert client.effective_configuration.mtu_max == MTU


class _Started(Exception):
    pass


@pytest.mark.parametrize("mtu_max", [MTU, None])
async def test_wt_client_starts_its_transport_with_mtu_max(mtu_capable,
                                                           monkeypatch,
                                                           mtu_max):
    starts = []

    class _Transport:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def start(self, **kwargs) -> None:
            starts.append(kwargs)
            raise _Started

    monkeypatch.setattr(client_mod, "TransportContext", _Transport)
    client = MOQTClient("localhost", 1, use_quic=False, mtu_max=mtu_max)
    with pytest.raises(_Started):
        async with client.connect():
            pass
    if mtu_max is None:
        assert "mtu_max" not in starts[0]
    else:
        assert starts[0]["mtu_max"] == mtu_max


# -- end to end ----------------------------------------------------------

@requires_certs
@pytest.mark.skipif(not SUPPORTED, reason="aiopquic without mtu_max")
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_lowered_mtu_max_carries_objects(use_quic):
    port = free_udp_port()
    publishes = asyncio.Queue()

    async def on_publish_namespace(session, msg):
        await publishes.put(session)
        session.publish_namespace_ok(msg)

    server = MOQTServer(host="localhost", port=port, certificate=CERT,
                        private_key=KEY, path="/", use_quic=use_quic,
                        mtu_max=MTU)
    server.register_handler(MOQTMessageType.PUBLISH_NAMESPACE,
                            on_publish_namespace)
    handle = await server.serve()
    sizes = []
    try:
        client = MOQTClient("localhost", port, path="/", use_quic=use_quic,
                            verify_tls=False, mtu_max=MTU)
        async with client.connect() as session:
            await session.client_session_init()
            track = PublishedTrack(session, "mtu", "t", object_size=4000,
                                   group_size=10, rate=400)
            track.attach()
            await session.publish_namespace(namespace="mtu",
                                            wait_response=True)
            peer = await asyncio.wait_for(publishes.get(), 5.0)
            sub = SubscribedTrack(peer, "mtu", "t")
            sub.on_object = (lambda msg, *_: None if msg.status
                             else sizes.append(len(msg.payload)))
            await sub.subscribe()
            for _ in range(300):
                if len(sizes) >= 40:
                    break
                await asyncio.sleep(0.01)
            for end in (session, peer):
                send_mtu = end._path_stats().get("send_mtu")
                assert send_mtu is None or send_mtu <= MTU
    finally:
        handle.close()
    assert len(sizes) >= 40 and set(sizes) == {4000}
