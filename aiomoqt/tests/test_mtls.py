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
             if "MOQT session: set up" in m and "peer CN=" in m]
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


@_TRANSPORTS
async def test_a_server_role_configuration_still_verifies_the_server(
        use_quic):
    from aiopquic.quic.configuration import QuicConfiguration
    port = _port(12, use_quic)
    server = MOQTServer(host="localhost", port=port, certificate=CERT,
                        private_key=KEY, path="/", use_quic=use_quic,
                        supported_drafts=_DRAFT)
    handle = await server.serve()

    def client(verify):
        return MOQTClient(_HOST, port, path="/", use_quic=use_quic,
                          verify_tls=verify, supported_drafts=_DRAFT,
                          configuration=QuicConfiguration(is_client=False))
    try:
        # The test certificate is self-signed: verifying must refuse it.
        with pytest.raises(Exception) as err:
            async with asyncio.timeout(15):
                async with client(True).connect() as s:
                    await s.client_session_init()
        assert not isinstance(err.value, TimeoutError), err.value
        async with client(False).connect() as s:
            await s.client_session_init()
    finally:
        handle.close()


class _Cert:
    """A session stand-in whose peer_certificate() returns or raises."""

    def __init__(self, cert):
        self._cert = cert

    def peer_certificate(self, binary_form=False):
        if isinstance(self._cert, Exception):
            raise self._cert
        return self._cert


@pytest.mark.parametrize("cert, cn", [
    (None, None),
    ({"subject": ((("commonName", "alice"),),)}, "alice"),
    ({"subject": ((("commonName", b"al\xffice"),),)}, "al\ufffdice"),
    ({"subject": ((("commonName", "a\nINFO forged"),),)}, "a?INFO forged"),
    ({"subject": ((("organizationName", "x"),),)}, None),
    ({"subject": "not a sequence of RDNs"}, None),
    (ValueError("undecodable entry"), None),
])
def test_the_log_cn_survives_any_certificate(cert, cn):
    from aiomoqt.protocol import _MOQTSessionMixin
    assert _MOQTSessionMixin._peer_cn(_Cert(cert)) == cn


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


# -- end to end through aiomoqt-relay --------------------------------

_NS = "mtls/live"
_MODES = pytest.mark.parametrize("mode", ["quic", "wt", "dual"])


def _mode_port(case: int, mode: str) -> int:
    return _BASE_PORT + 100 + 3 * case + ["quic", "wt", "dual"].index(mode)


def _relay_reset():
    if relay._silence_watch is not None:
        relay._silence_watch.cancel()
        relay._silence_watch = None
    for table in (relay._tracks, relay._announced, relay._announce_requests,
                  relay._upstream_url, relay._track_subs, relay._ns_subs,
                  relay._upstreams, relay._upstream_urls):
        table.clear()


@pytest.fixture
def relay_state():
    _relay_reset()
    yield
    _relay_reset()


@contextlib.asynccontextmanager
async def _relay_listener(port, mode, **transport):
    """An in-process relay listening per `mode`. Yields (connect, arrived):
    connect(pair, use_quic) opens a client session through SETUP; arrived
    gets each relay-side session as its SETUP completes."""
    arrived: asyncio.Queue = asyncio.Queue()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=mode != "wt", draft=_DRAFT,
                                 **transport)
    server.register_session_handler(arrived.put_nowait)
    handle = await (server.serve_dual() if mode == "dual"
                    else server.serve())
    try:
        async with contextlib.AsyncExitStack() as stack:
            async def connect(pair=None, use_quic=mode != "wt"):
                cert, key = pair or (None, None)
                client = MOQTClient(_HOST, port, path="/", use_quic=use_quic,
                                    verify_tls=False, supported_drafts=_DRAFT,
                                    client_cert=cert, client_key=key)
                s = await stack.enter_async_context(client.connect())
                await s.client_session_init()
                return s
            connect.server = server
            connect.handle = handle
            yield connect, arrived
    finally:
        handle.close()


async def _publish(session, names=("video",)):
    from aiomoqt.track import PublishedTrack
    for name in names:
        PublishedTrack(session, namespace=_NS, trackname=name,
                       object_size=200, group_size=10, rate=100).attach()
    await session.publish_namespace(namespace=_NS, wait_response=True)


async def _subscribe(session, name="video"):
    """The objects of a subscription to `name`, as they arrive."""
    from aiomoqt.track import SubscribedTrack
    got: list = []
    await SubscribedTrack(session, _NS, trackname=name,
                          on_object=lambda *a, **k: got.append(1)
                          ).subscribe(timeout=5)
    return got


async def _delivers(got, at_least=20, timeout=10.0):
    async with asyncio.timeout(timeout):
        while len(got) < at_least:
            await asyncio.sleep(0.02)


def _transports(mode):
    """(publisher, subscriber) transport per mode: dual mixes them."""
    return {"quic": (True, True), "wt": (False, False),
            "dual": (True, False)}[mode]


@_MODES
async def test_relay_required_mode_end_to_end(mode, pki, relay_state):
    pub_quic, sub_quic = _transports(mode)
    async with _relay_listener(_mode_port(0, mode), mode,
                               client_ca=pki["ca"][0]) as (connect, arrived):
        pub = await connect(pki["alice"], pub_quic)
        assert _cn(await asyncio.wait_for(arrived.get(), 5)) == "alice"
        await _publish(pub)
        sub = await connect(pki["bob"], sub_quic)
        assert _cn(await asyncio.wait_for(arrived.get(), 5)) == "bob"
        got = await _subscribe(sub)
        await _delivers(got)
        for use_quic in {pub_quic, sub_quic}:
            async def _open(pair, q=use_quic):
                return await connect(pair, q)
            await _refused(_open, arrived, _NO_CERT)
            await _refused(_open, arrived, _UNKNOWN_CA, pki["mallory"])
        await _delivers(got, at_least=len(got) + 20)
        # The relay's own probe, presenting a certificate the CA signed.
        assert await relay._self_probe(_HOST, _mode_port(0, mode),
                                       mode != "wt", _DRAFT, 5.0,
                                       client_cert=pki["alice"][0],
                                       client_key=pki["alice"][1])


@_MODES
async def test_relay_optional_mode_admits_anonymous_and_logs_cn_only(
        mode, pki, relay_state):
    from aiomoqt.tests.test_log_contract import _captured
    pub_quic, sub_quic = _transports(mode)
    async with _relay_listener(_mode_port(1, mode), mode,
                               client_ca=pki["ca"][0],
                               client_cert_required=False) as (connect,
                                                               arrived):
        with _captured(logging.INFO) as records:
            pub = await connect(None, pub_quic)
            anonymous = await asyncio.wait_for(arrived.get(), 5)
            assert anonymous.peer_certificate() is None
            await _publish(pub)
            sub = await connect(pki["bob"], sub_quic)
            assert _cn(await asyncio.wait_for(arrived.get(), 5)) == "bob"
            got = await _subscribe(sub)
            await _delivers(got)
            anon_sub = await connect(None, sub_quic)
            anon_got = await _subscribe(anon_sub)
            await _delivers(anon_got)
    info = records.at(logging.INFO)
    assert [m for m in info if "peer CN=bob" in m], info
    # The INFO lines carry the CN and nothing else of the certificate.
    der = _der(pki["bob"][0])
    leaked = [m for m in info
              if any(s in m for s in ("issuer", "serialNumber", "notAfter",
                                      "commonName", "BEGIN CERTIFICATE",
                                      "peer CN=ca", der.hex()[:32]))]
    assert not leaked, leaked
    assert len([m for m in info if "peer CN=" in m]) == 1, info


@_TRANSPORTS
async def test_relay_authorizes_by_identity(use_quic, pki, relay_state):
    mode = "quic" if use_quic else "wt"
    async with _relay_listener(_mode_port(2, mode), mode,
                               client_ca=pki["ca"][0]) as (connect, arrived):
        server = connect.server
        refused = []

        def _admit(session):
            if _cn(session) == "bob":
                refused.append(session)
                server.refuse(session)
        server.register_session_handler(_admit)
        pub = await connect(pki["alice"])
        await _publish(pub)
        sub = await connect(pki["alice"])
        got = await _subscribe(sub)
        await _delivers(got)
        bob_got: list = []
        with pytest.raises(Exception):
            bob = await connect(pki["bob"])
            bob_got = await _subscribe(bob)
            await _delivers(bob_got, at_least=1, timeout=3)
        assert len(refused) == 1 and not bob_got
        await _delivers(got, at_least=len(got) + 20)


@_TRANSPORTS
@pytest.mark.skipif(not sys.platform.startswith("linux"),
                    reason="workers= is Linux only")
async def test_relay_two_workers_each_session_its_own_identity(
        use_quic, pki, relay_state):
    mode = "quic" if use_quic else "wt"
    async with _relay_listener(_mode_port(3, mode), mode,
                               client_ca=pki["ca"][0], workers=2) as (
            connect, arrived):
        workers = {id(t) for t in connect.handle.transports}
        pub = await connect(pki["alice"])
        await asyncio.wait_for(arrived.get(), 5)
        await _publish(pub)
        seen, subs = set(), []
        for i in range(16):
            name = ("alice", "bob")[i % 2]
            s = await connect(pki[name])
            relay_side = await asyncio.wait_for(arrived.get(), 5)
            assert _cn(relay_side) == name
            seen.add(_worker_of(relay_side))
            subs.append(await _subscribe(s))
            if i >= 1 and seen == workers:
                break
        assert seen == workers
        for got in subs:
            await _delivers(got)


@_TRANSPORTS
async def test_relay_to_relay_upstream_needs_the_client_certificate(
        use_quic, pki, tmp_path, monkeypatch, relay_state):
    from aiomoqt.tests._procs import spawn, stop, wait_for
    from aiomoqt.tests.test_log_contract import _captured
    origin_port, edge_port = _port(10, use_quic), _port(11, use_quic)
    log = tmp_path / "origin.log"
    origin = spawn("moq_interop_relay", "--bind", "127.0.0.1",
                   "--port", origin_port, "--dual", "--cert", CERT,
                   "--key", KEY, "--client-ca", pki["ca"][0],
                   "--log-level", "info", log=log)
    url = (f"moqt://{_HOST}:{origin_port}/" if use_quic
           else f"https://{_HOST}:{origin_port}/")
    dial = None
    try:
        wait_for(log, "Listening on", origin)
        async with contextlib.AsyncExitStack() as stack:
            client = MOQTClient(_HOST, origin_port, path="/",
                                use_quic=use_quic, verify_tls=False,
                                supported_drafts=_DRAFT,
                                client_cert=pki["alice"][0],
                                client_key=pki["alice"][1])
            pub = await stack.enter_async_context(client.connect())
            await pub.client_session_init()
            await _publish(pub)

            # No certificate: the dial is refused, and the edge says why.
            with _captured(logging.INFO) as records:
                dial = asyncio.create_task(relay._dial_upstream(url, _DRAFT))
                await asyncio.sleep(1.5)
            assert not relay._upstreams
            logged = records.at(logging.INFO) + records.at(logging.WARNING)
            lines = [m for m in logged if "certificate_required" in m
                     or f"upstream {url} unavailable" in m]
            assert any("CRYPTO_ERROR certificate_required" in m
                       for m in lines), logged
            assert any("unavailable" in m for m in lines), lines
            dial.cancel()
            await asyncio.gather(dial, return_exceptions=True)
            _relay_reset()

            monkeypatch.setattr(relay, "_client_tls",
                                {"client_cert": pki["bob"][0],
                                 "client_key": pki["bob"][1]})
            async with _relay_listener(edge_port,
                                       "quic" if use_quic else "wt") as (
                    connect, _arrived):
                dial = asyncio.create_task(relay._dial_upstream(url, _DRAFT))
                for _ in range(250):
                    if relay._upstreams:
                        break
                    await asyncio.sleep(0.02)
                assert relay._upstreams, log.read_text()
                got = await _subscribe(await connect())
                await _delivers(got)
        assert "peer CN=bob" in log.read_text()
    finally:
        if dial is not None:
            dial.cancel()
            await asyncio.gather(dial, return_exceptions=True)
        stop(origin)


# -- tools as processes ----------------------------------------------

def test_tools_pass_the_client_certificate_through(pki, tmp_path):
    from aiomoqt.tests._procs import (free_udp_port, objects_received, run,
                                      spawn, stop, wait_for)
    port = free_udp_port()
    log = tmp_path / "relay.log"
    alice, bob = pki["alice"], pki["bob"]
    proc = spawn("moq_interop_relay", "--bind", "127.0.0.1", "--port", port,
                 "--dual", "--cert", CERT, "--key", KEY,
                 "--client-ca", pki["ca"][0], "--client-cert", alice[0],
                 "--client-key", alice[1], "--watchdog", "1", log=log)
    pub = None
    try:
        wait_for(log, "Listening on", proc)
        plog = tmp_path / "pub.log"
        pub = spawn("pub_bench", f"moqt://127.0.0.1:{port}", "-k", "-t", 60,
                    "-T", "t", "-r", 100, "-s", 256,
                    "--client-cert", alice[0], "--client-key", alice[1],
                    log=plog)
        wait_for(plog, "waiting for subscriber", pub)
        for url in (f"https://127.0.0.1:{port}/", f"moqt://127.0.0.1:{port}"):
            rc, out = run("sub_bench", url, "-k", "-T", "t", "-t", 2,
                          "-i", 1, "--client-cert", bob[0],
                          "--client-key", bob[1], timeout=30)
            assert objects_received(out) > 0, out
            assert rc == 0, out
        rc, out = run("sub_bench", f"https://127.0.0.1:{port}/", "-k",
                      "-T", "t", "-t", 2, "-i", 1, timeout=30)
        assert rc != 0 or objects_received(out) == 0, out
        time.sleep(2.5)
        text = log.read_text()
        assert "watchdog: probe failed" not in text, text
        assert proc.poll() is None, text
    finally:
        if pub is not None:
            stop(pub)
        stop(proc)


@pytest.mark.parametrize("extra, message", [
    (["--client-cert", "{alice}"], "--client-cert and --client-key"),
    (["--client-key", "{alice_key}"], "--client-cert and --client-key"),
    (["--client-cert", "{alice}", "--client-key", "/nonexistent.key"],
     "--client-key: no such file"),
    (["--client-ca", "/nonexistent.pem"], "--client-ca: no such file"),
    (["--client-auth", "optional"], "--client-auth: needs --client-ca"),
    (["--client-ca", "{ca}", "--watchdog", "5"], "--watchdog with --client-ca"),
])
def test_relay_refuses_client_tls_misuse_at_startup(extra, message, pki):
    from aiomoqt.tests._procs import free_udp_port, run
    fill = {"alice": pki["alice"][0], "alice_key": pki["alice"][1],
            "ca": pki["ca"][0]}
    rc, out = run("moq_interop_relay", "--bind", "127.0.0.1", "--port",
                  free_udp_port(), "--cert", CERT, "--key", KEY,
                  *[a.format(**fill) for a in extra], timeout=30)
    assert rc != 0, out
    assert message in out, out
    assert "Traceback" not in out, out


@pytest.mark.parametrize("tool", ["pub_bench", "sub_bench"])
@pytest.mark.parametrize("extra, message", [
    (["--client-cert", "{alice}"], "--client-cert and --client-key"),
    (["--client-key", "{alice_key}"], "--client-cert and --client-key"),
    (["--client-cert", "/nonexistent.pem", "--client-key", "{alice_key}"],
     "--client-cert: no such file"),
])
def test_tools_refuse_client_tls_misuse_at_startup(tool, extra, message, pki):
    from aiomoqt.tests._procs import run
    fill = {"alice": pki["alice"][0], "alice_key": pki["alice"][1]}
    rc, out = run(tool, "moqt://127.0.0.1:9", "-k", "-t", 1,
                  *[a.format(**fill) for a in extra], timeout=30)
    assert rc != 0, out
    assert message in out, out
    assert "Traceback" not in out, out
