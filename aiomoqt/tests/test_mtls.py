"""Mutual TLS: MOQTServer(client_ca=) and MOQTClient(client_cert=) over raw
QUIC and WebTransport, per-session peer identity, refusals, workers, and
aiomoqt-relay's listener, upstream dial and watchdog probe."""
import asyncio
import contextlib
import logging
import os
import shutil
import ssl
import subprocess
import sys
import time

import pytest

from aiopquic._binding._transport import TransportContext

from aiomoqt.client import MOQTClient, SharedTransport
from aiomoqt.server import MOQTServer
from aiomoqt.tools import moq_interop_relay as relay

from aiomoqt.tests._certs import CERT, KEY, requires_certs

pytestmark = [
    requires_certs,
    pytest.mark.skipif(not hasattr(TransportContext, "peer_certificate"),
                       reason="needs aiopquic with mutual TLS"),
    pytest.mark.skipif(not shutil.which("openssl"),
                       reason="needs the openssl CLI"),
]

_BASE_PORT = 32700
_DRAFT = 22
_HOST = "127.0.0.1"
_TRANSPORTS = pytest.mark.parametrize("use_quic", [True, False],
                                      ids=["quic", "wt"])
# A refused handshake ends well inside the idle timeout.
_REFUSED_WITHIN_S = 5.0
# QUIC CRYPTO_ERROR for TLS alerts certificate_required and unknown_ca.
_NO_CERT = 0x174
_UNKNOWN_CA = 0x130


def _port(case: int, use_quic: bool) -> int:
    return _BASE_PORT + 2 * case + (not use_quic)


def _openssl(*args, cwd):
    subprocess.run(["openssl", *args], cwd=cwd, check=True,
                   capture_output=True)


def _ca(d, name):
    _openssl("req", "-x509", "-newkey", "ec", "-pkeyopt",
             "ec_paramgen_curve:prime256v1", "-nodes", "-days", "30",
             "-subj", f"/CN={name}", "-keyout", f"{name}.key",
             "-out", f"{name}.pem",
             "-addext", "basicConstraints=critical,CA:TRUE",
             "-addext", "keyUsage=critical,keyCertSign", cwd=d)


def _leaf(d, name, ca, serial):
    _openssl("req", "-newkey", "ec", "-pkeyopt",
             "ec_paramgen_curve:prime256v1", "-nodes", "-subj", f"/CN={name}",
             "-keyout", f"{name}.key", "-out", f"{name}.csr", cwd=d)
    with open(os.path.join(d, "client.ext"), "w") as f:
        f.write("extendedKeyUsage=clientAuth\n")
    _openssl("x509", "-req", "-in", f"{name}.csr", "-CA", f"{ca}.pem",
             "-CAkey", f"{ca}.key", "-set_serial", str(serial), "-days", "30",
             "-extfile", "client.ext", "-out", f"{name}.pem", cwd=d)


@pytest.fixture(scope="module")
def pki(tmp_path_factory):
    """ca signs alice and bob; other-ca signs mallory. Name -> (cert, key)."""
    d = str(tmp_path_factory.mktemp("mtls"))
    _ca(d, "ca")
    _ca(d, "other-ca")
    for serial, (name, ca) in enumerate((("alice", "ca"), ("bob", "ca"),
                                         ("mallory", "other-ca")), 1):
        _leaf(d, name, ca, serial)
    return {n: (os.path.join(d, f"{n}.pem"), os.path.join(d, f"{n}.key"))
            for n in ("ca", "other-ca", "alice", "bob", "mallory")}


def _cn(session):
    cert = session.peer_certificate()
    if cert is None:
        return None
    return dict(rdn[0] for rdn in cert["subject"])["commonName"]


def _der(pem_file):
    with open(pem_file) as f:
        return ssl.PEM_cert_to_DER_cert(f.read())


@contextlib.asynccontextmanager
async def _server(port, use_quic, client_ca=None, required=True, **kw):
    """Yields (open, queue): open(cert_pair) connects a client and returns
    its session; the queue gets each server session as SETUP completes."""
    arrived: asyncio.Queue = asyncio.Queue()
    server = MOQTServer(host="localhost", port=port, certificate=CERT,
                        private_key=KEY, path="/", use_quic=use_quic,
                        supported_drafts=_DRAFT, client_ca=client_ca,
                        client_cert_required=required, **kw)
    server.register_session_handler(arrived.put_nowait)
    handle = await server.serve()
    try:
        async with contextlib.AsyncExitStack() as stack:
            async def _open(pair=None, shared=None):
                cert, key = pair or (None, None)
                client = MOQTClient(_HOST, port, path="/", use_quic=use_quic,
                                    verify_tls=False, supported_drafts=_DRAFT,
                                    client_cert=cert, client_key=key,
                                    shared_transport=shared)
                s = await stack.enter_async_context(client.connect())
                await s.client_session_init()
                return s
            _open.server = server
            _open.handle = handle
            yield _open, arrived
    finally:
        handle.close()


async def _refused(open_session, arrived, code, pair=None):
    """open_session(pair) fails fast with QUIC error `code` and the server
    sees no session."""
    start = time.monotonic()
    with pytest.raises(Exception) as err:
        async with asyncio.timeout(15):
            await open_session(pair)
    took = time.monotonic() - start
    assert not isinstance(err.value, TimeoutError), err.value
    assert took < _REFUSED_WITHIN_S, (took, repr(err.value))
    assert f"error_code={code}" in str(err.value), repr(err.value)
    await asyncio.sleep(0.2)
    assert arrived.empty()


@_TRANSPORTS
async def test_each_session_reports_its_own_client_identity(use_quic, pki):
    from aiomoqt.tests.test_log_contract import _captured
    async with _server(_port(0, use_quic), use_quic,
                       client_ca=pki["ca"][0]) as (open_session, arrived):
        with _captured(logging.INFO) as records:
            await open_session(pki["alice"])
            first = await asyncio.wait_for(arrived.get(), 5)
            await open_session(pki["bob"])
            second = await asyncio.wait_for(arrived.get(), 5)
        assert (_cn(first), _cn(second)) == ("alice", "bob")
        assert first.peer_certificate(binary_form=True) == _der(
            pki["alice"][0])
        assert second.peer_certificate(binary_form=True) == _der(
            pki["bob"][0])
        issuer = dict(r[0] for r in first.peer_certificate()["issuer"])
        assert issuer["commonName"] == "ca"
    setup = [m for m in records.at(logging.INFO)
             if "setup complete" in m and "peer CN=" in m]
    assert sorted(m.rsplit("peer CN=", 1)[1] for m in setup) == [
        "alice", "bob"], setup


@_TRANSPORTS
async def test_a_client_without_a_certificate_is_refused(use_quic, pki):
    async with _server(_port(1, use_quic), use_quic,
                       client_ca=pki["ca"][0]) as (open_session, arrived):
        await _refused(open_session, arrived, _NO_CERT)
        # The server still takes a good client afterwards.
        await open_session(pki["alice"])
        assert _cn(await asyncio.wait_for(arrived.get(), 5)) == "alice"


@_TRANSPORTS
async def test_a_certificate_from_another_ca_is_refused(use_quic, pki):
    async with _server(_port(2, use_quic), use_quic,
                       client_ca=pki["ca"][0]) as (open_session, arrived):
        await _refused(open_session, arrived, _UNKNOWN_CA, pki["mallory"])


@_TRANSPORTS
async def test_optional_mode_admits_a_client_without_identity(use_quic, pki):
    async with _server(_port(3, use_quic), use_quic, client_ca=pki["ca"][0],
                       required=False) as (open_session, arrived):
        await open_session()
        anonymous = await asyncio.wait_for(arrived.get(), 5)
        assert anonymous.peer_certificate() is None
        assert anonymous.peer_certificate(binary_form=True) is None
        await open_session(pki["bob"])
        assert _cn(await asyncio.wait_for(arrived.get(), 5)) == "bob"
        await _refused(open_session, arrived, _UNKNOWN_CA, pki["mallory"])


@_TRANSPORTS
async def test_a_server_without_client_ca_ignores_a_client_certificate(
        use_quic, pki):
    async with _server(_port(4, use_quic), use_quic) as (open_session,
                                                         arrived):
        await open_session(pki["alice"])
        assert (await asyncio.wait_for(arrived.get(), 5)
                ).peer_certificate() is None


def _worker_of(session):
    for obj in (session, getattr(session, "_quic", None)):
        transport = getattr(obj, "_transport", None)
        if isinstance(transport, TransportContext):
            return id(transport)
    return None


@_TRANSPORTS
@pytest.mark.skipif(not sys.platform.startswith("linux"),
                    reason="workers= is Linux only")
async def test_two_workers_check_every_client(use_quic, pki):
    async with _server(_port(5, use_quic), use_quic, client_ca=pki["ca"][0],
                       workers=2) as (open_session, arrived):
        workers = {id(t) for t in open_session.handle.transports}
        assert len(workers) == 2
        seen = set()
        for i in range(16):
            name = ("alice", "bob")[i % 2]
            await open_session(pki[name])
            s = await asyncio.wait_for(arrived.get(), 5)
            assert _cn(s) == name
            seen.add(_worker_of(s))
            if i >= 1 and seen == workers:
                break
        assert seen == workers
        for _ in range(4):
            await _refused(open_session, arrived, _NO_CERT)


async def test_a_shared_transport_keeps_its_first_identity(pki):
    shared = SharedTransport()
    try:
        def client(pair):
            return MOQTClient(_HOST, 1, use_quic=True, verify_tls=False,
                              client_cert=pair[0], client_key=pair[1],
                              shared_transport=shared)
        client(pki["alice"]).connect()
        client(pki["alice"]).connect()
        with pytest.raises(ValueError, match="client certificate"):
            client(pki["bob"]).connect()
        with pytest.raises(ValueError, match="client certificate"):
            MOQTClient(_HOST, 1, use_quic=True, verify_tls=False,
                       shared_transport=shared).connect()
    finally:
        shared.close()


async def test_a_shared_webtransport_keeps_its_first_identity(pki):
    port = _port(6, False)
    shared = SharedTransport()
    try:
        async with _server(port, False, client_ca=pki["ca"][0]) as (
                open_session, arrived):
            await open_session(pki["alice"], shared)
            assert _cn(await asyncio.wait_for(arrived.get(), 5)) == "alice"
            with pytest.raises(ValueError, match="client certificate"):
                await open_session(pki["bob"], shared)
    finally:
        shared.close()


def test_client_cert_needs_its_key(pki):
    with pytest.raises(ValueError):
        MOQTClient(_HOST, 1, client_cert=pki["alice"][0])
    with pytest.raises(ValueError):
        MOQTClient(_HOST, 1, client_key=pki["alice"][1])


@pytest.fixture
def _relay_tables():
    relay._tracks.clear()
    relay._announced.clear()
    relay._announce_requests.clear()
    yield
    relay._tracks.clear()
    relay._announced.clear()
    relay._announce_requests.clear()


@_TRANSPORTS
async def test_relay_watchdog_probe_presents_the_client_certificate(
        use_quic, pki, monkeypatch, _relay_tables):
    port = _port(7, use_quic)
    args = relay.parse_args(["--client-ca", pki["ca"][0],
                             "--client-cert", pki["alice"][0],
                             "--client-key", pki["alice"][1]])
    transport = relay.transport_settings(args)
    assert transport["client_ca"] == pki["ca"][0]
    assert transport["client_cert_required"] is True
    handle = await relay._build_server(
        "localhost", port, CERT, KEY, use_quic=use_quic, draft=_DRAFT,
        **transport).serve()
    try:
        assert await relay._self_probe(_HOST, port, use_quic, _DRAFT, 5.0,
                                       client_cert=pki["alice"][0],
                                       client_key=pki["alice"][1])
        assert not await relay._self_probe(_HOST, port, use_quic, _DRAFT, 2.0,
                                           full=False)
        monkeypatch.setattr(relay, "_client_tls",
                            {"client_cert": pki["bob"][0],
                             "client_key": pki["bob"][1]})
        assert await relay._probe_in_child(_HOST, port, use_quic, _DRAFT, 5.0)
        monkeypatch.setattr(relay, "_client_tls", {})
        assert not await relay._probe_in_child(_HOST, port, use_quic, _DRAFT,
                                               2.0, full=False)
    finally:
        handle.close()


@_TRANSPORTS
async def test_relay_upstream_dial_presents_the_client_certificate(
        use_quic, pki, monkeypatch, _relay_tables):
    port = _port(8, use_quic)
    monkeypatch.setattr(relay, "_client_tls",
                        {"client_cert": pki["bob"][0],
                         "client_key": pki["bob"][1]})
    scheme = "moqt" if use_quic else "https"
    url = f"{scheme}://{_HOST}:{port}/"
    async with _server(port, use_quic, client_ca=pki["ca"][0]) as (
            _open, arrived):
        goaway = asyncio.get_running_loop().create_future()
        hold = asyncio.ensure_future(
            relay._hold_upstream(url, [url], _DRAFT, None, goaway))
        try:
            upstream = await asyncio.wait_for(arrived.get(), 10)
            assert _cn(upstream) == "bob"
        finally:
            hold.cancel()
            await asyncio.gather(hold, return_exceptions=True)


def test_relay_client_auth_flags(pki):
    ca = pki["ca"][0]
    with pytest.raises(SystemExit):
        relay.parse_args(["--client-ca", ca, "--watchdog", "5"])
    relay.parse_args(["--client-ca", ca, "--watchdog", "5",
                      "--client-auth", "optional"])
    args = relay.parse_args(["--client-ca", ca, "--client-auth", "optional"])
    assert relay.transport_settings(args)["client_cert_required"] is False
    assert "client_ca" not in relay.transport_settings(relay.parse_args([]))
    with pytest.raises(SystemExit):
        relay.transport_settings(relay.parse_args(["--client-auth",
                                                   "optional"]))
