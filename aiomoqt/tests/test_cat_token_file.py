"""--auth-token-file: a token issued elsewhere, read at each connect."""
import argparse
import asyncio
import base64

import pytest

from aiomoqt.cat import CatAuth, TokenFileAuth, decode_token_file
from aiomoqt.client import MOQTClient
from aiomoqt.server import MOQTServer
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.types import MOQTException, SessionCloseCode as Close
from aiomoqt.utils import cli

from aiomoqt.tests._certs import CERT, KEY, requires_certs

SECRET = "token-file-secret-0123"
AUTH = CatAuth("cat-dev", SECRET, 16)
_BASE_PORT = 20760


def _forms(token):
    raw = bytes(token)
    return {
        "raw": raw,
        "base64": b"base64:" + base64.b64encode(raw) + b"\n",
        "base64url": b"base64:" + base64.urlsafe_b64encode(raw).rstrip(b"="),
        "hex": b"hex:" + raw.hex().encode() + b"\n",
    }


def _write(path, data):
    path.write_bytes(data)
    return str(path)


def _args(*argv):
    parser = argparse.ArgumentParser()
    cli.add_auth(parser)
    return parser.parse_args(argv)


@pytest.fixture(autouse=True)
def _no_auth_env(monkeypatch):
    monkeypatch.delenv(cli.AUTH_KEY_ENV, raising=False)
    monkeypatch.delenv(cli.AUTH_TYPE_ENV, raising=False)


@pytest.mark.parametrize("form", ["raw", "base64", "base64url", "hex"])
def test_file_forms_decode_to_the_token(tmp_path, form):
    token = AUTH.mint()
    auth = TokenFileAuth(_write(tmp_path / "t", _forms(token)[form]), 16)
    presented = auth.mint()
    assert bytes(presented) == bytes(token) and presented.token_type == 16
    AUTH.admit(presented)


def test_raw_file_is_verbatim():
    assert decode_token_file(b"\x84ab\n") == b"\x84ab\n"


@pytest.mark.parametrize("data", [b"", b"  \n", b"hex:zz", b"hex:abc",
                                  b"base64:@@@@", b"base64:"])
def test_bad_file_raises(data):
    with pytest.raises(ValueError):
        decode_token_file(data)


def test_missing_file_raises(tmp_path):
    with pytest.raises(ValueError):
        TokenFileAuth(tmp_path / "absent").mint()


def test_changed_file_is_read_at_each_mint(tmp_path):
    path = tmp_path / "t"
    first, second = AUTH.mint(), AUTH.mint(exp=2 ** 32)
    auth = TokenFileAuth(_write(path, bytes(first)), 16)
    assert bytes(auth.mint()) == bytes(first)
    path.write_bytes(_forms(second)["hex"])
    assert bytes(auth.mint()) == bytes(second)


def test_cli_flag_gives_a_token_file_auth(tmp_path):
    path = _write(tmp_path / "t", bytes(AUTH.mint()))
    auth = cli.transport_kwargs(
        _args("--auth-token-file", path, "--auth-token-type", "16"))["auth"]
    assert isinstance(auth, TokenFileAuth)
    assert (auth.path, auth.token_type) == (path, 16)


def test_cli_type_defaults_as_for_a_key(tmp_path):
    path = _write(tmp_path / "t", bytes(AUTH.mint()))
    auth = cli.auth_from_args(_args("--auth-token-file", path))
    assert auth.token_type == cli.DEFAULT_TOKEN_TYPE


def test_cli_key_and_file_together_exit(tmp_path, monkeypatch):
    path = _write(tmp_path / "t", bytes(AUTH.mint()))
    with pytest.raises(SystemExit, match="--auth-key"):
        cli.auth_from_args(_args("--auth-key", "k:s",
                                 "--auth-token-file", path))
    monkeypatch.setenv(cli.AUTH_KEY_ENV, "k:s")
    with pytest.raises(SystemExit, match="--auth-key"):
        cli.auth_from_args(_args("--auth-token-file", path))


def test_cli_unreadable_file_exits(tmp_path):
    with pytest.raises(SystemExit, match="--auth-token-file"):
        cli.auth_from_args(_args("--auth-token-file", str(tmp_path / "no")))
    with pytest.raises(SystemExit, match="--auth-token-file"):
        cli.auth_from_args(_args("--auth-token-file",
                                 _write(tmp_path / "t", b"hex:zz")))


def test_listener_only_use_exits(tmp_path):
    args = _args("--auth-token-file", _write(tmp_path / "t", b"\x84"))
    with pytest.raises(SystemExit, match="client side only"):
        cli.transport_kwargs(args, listen=True)
    assert "auth" not in cli.transport_kwargs(args, listen=True, dials=True)


def test_relay_without_upstream_refuses_a_token_file(tmp_path):
    path = _write(tmp_path / "t", b"\x84")
    args = relay.parse_args(["--auth-token-file", path])
    with pytest.raises(SystemExit, match="client side only"):
        relay.transport_settings(args)
    args = relay.parse_args(["--auth-token-file", path,
                             "--upstream", "moqt://localhost:1/"])
    assert relay.transport_settings(args)["auth"] is None


def test_server_refuses_an_auth_that_cannot_verify():
    with pytest.raises(ValueError):
        MOQTServer("localhost", 1, CERT, KEY, auth=TokenFileAuth("t"))


def _client(port, use_quic, auth):
    return MOQTClient("localhost", port, path="/", use_quic=use_quic,
                      verify_tls=False, supported_drafts=18, auth=auth)


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_relay_with_the_key_admits_the_file_token(tmp_path, use_quic):
    """A token minted offline, in each file form, admits; a wrong or
    garbled one is refused with its auth close code."""
    port = _BASE_PORT + int(use_quic)
    handle = await relay._build_server(
        "localhost", port, CERT, KEY, use_quic=use_quic, draft=18,
        **relay.transport_settings(relay.parse_args(
            ["--auth-key", f"cat-dev:{SECRET}", "--auth-token-type", "16"]))
    ).serve()
    path = tmp_path / "token"
    try:
        for form, data in _forms(AUTH.mint()).items():
            path.write_bytes(data)
            auth = cli.auth_from_args(_args(
                "--auth-token-file", str(path), "--auth-token-type", "16"))
            async with _client(port, use_quic, auth).connect() as session:
                await session.client_session_init()
        auth = TokenFileAuth(path, 16)
        for data, code in (
                (bytes(CatAuth("cat-dev", "other").mint()), Close.UNAUTHORIZED),
                (bytes(AUTH.mint())[:-3], Close.MALFORMED_AUTH_TOKEN),
                (b"hex:0102", Close.MALFORMED_AUTH_TOKEN)):
            path.write_bytes(data)
            with pytest.raises(MOQTException) as err:
                async with _client(port, use_quic, auth).connect() as s:
                    await s.client_session_init()
            assert err.value.error_code == code
    finally:
        handle.close()


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_relay_upstream_redial_reads_the_changed_file(tmp_path,
                                                            use_quic):
    """The relay presents the file to its upstream; a token replaced after
    a refusal is the one its next dial presents."""
    port = _BASE_PORT + 10 + int(use_quic)
    relay._upstreams.clear()
    relay._upstream_urls.clear()
    handle = await MOQTServer("localhost", port, CERT, KEY, path="/",
                              use_quic=use_quic, supported_drafts=18,
                              auth=AUTH).serve()
    path = tmp_path / "token"
    path.write_bytes(bytes(CatAuth("cat-dev", "other").mint()))
    args = relay.parse_args(["--auth-token-file", str(path),
                             "--auth-token-type", "16",
                             "--upstream", "moqt://localhost:1/"])
    auth = cli.auth_from_args(args)
    reads = []
    read = auth.read
    auth.read = lambda: reads.append(1) or read()
    scheme = "moqt" if use_quic else "https"
    dial = asyncio.create_task(relay._dial_upstream(
        f"{scheme}://localhost:{port}/", 18, auth))
    try:
        for _ in range(100):
            if reads:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(relay.UPSTREAM_REDIAL_S / 4)
        assert reads and not relay._upstreams
        path.write_bytes(_forms(AUTH.mint())["base64"])
        for _ in range(200):
            if relay._upstreams:
                break
            await asyncio.sleep(0.02)
        assert relay._upstreams, "redial never presented the new token"
        assert len(reads) >= 2
    finally:
        dial.cancel()
        await asyncio.gather(dial, return_exceptions=True)
        handle.close()
        relay._upstreams.clear()
        relay._upstream_urls.clear()
