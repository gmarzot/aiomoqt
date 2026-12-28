"""pub_server --fanout: every session joins one shared track and every
subscriber gets the same objects, over raw QUIC and WebTransport, with one
picoquic worker or two; --workers and --batching reach MOQTServer."""
import asyncio
import contextlib
import sys

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.tools import pub_server
from aiomoqt.track import SubscribedTrack

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._procs import (free_udp_port, objects_received, spawn,
                                  stop, wait_for)
from aiomoqt.tests.test_tool_bench_e2e import _payload_bad


def _args(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["pub_server", "--cert", CERT,
                                      "--key", KEY, *map(str, argv)])
    return pub_server.parse_args()


async def _until(cond, timeout: float = 10.0) -> bool:
    try:
        async with asyncio.timeout(timeout):
            while not cond():
                await asyncio.sleep(0.02)
    except TimeoutError:
        return False
    return True


@pytest.mark.parametrize("argv, message", [
    (["--fanout", "-P", "2"], "-P must be 1"),
    (["--fanout", "--video", "240p"], "not with --video"),
])
def test_fanout_refuses(monkeypatch, capsys, argv, message):
    with pytest.raises(SystemExit):
        _args(monkeypatch, *argv)
    assert message in capsys.readouterr().err


async def test_workers_and_batching_reach_the_server(monkeypatch):
    server, shared = pub_server._build_server(
        _args(monkeypatch, "--workers", 3, "--batching", "--fanout"))
    assert (server.workers, server.batching) == (3, True)
    assert shared is not None
    server, shared = pub_server._build_server(_args(monkeypatch))
    assert (server.workers, server.batching, shared) == (1, False, None)


@requires_certs
@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_subscribers_share_one_track_and_its_objects(monkeypatch,
                                                          use_quic, workers):
    port = free_udp_port()
    server, shared = pub_server._build_server(_args(
        monkeypatch, "-p", port, "-Q" if use_quic else "-W", "--fanout",
        "--workers", workers, "-s", 600, "-g", 10, "-r", 500))
    handle = await server.serve()
    got = [{}, {}]
    try:
        async with contextlib.AsyncExitStack() as stack:
            for seen in got:
                client = MOQTClient("localhost", port, path="/",
                                    use_quic=use_quic, verify_tls=False)
                session = await stack.enter_async_context(client.connect())
                await session.client_session_init()

                def on_object(msg, size, recv, gid, sg, *_, seen=seen):
                    if not msg.status:
                        seen[(gid, msg.object_id)] = bytes(msg.payload)
                await SubscribedTrack(session, "aiomoqt", "track",
                                      on_object=on_object).subscribe()
            assert await _until(lambda: len(got[0].keys() & got[1]) >= 30)
            track = shared.track
            assert len(track.subscriptions) == 2
            assert len(track._out.lanes) == 2
        assert await _until(lambda: shared.track is None)
        assert await _until(track._production.done)
    finally:
        await server.close_sessions()
        handle.close()
    common = got[0].keys() & got[1]
    assert [k for k in common if got[0][k] != got[1][k]] == []


@requires_certs
@pytest.mark.parametrize("listen,url", [
    ("-Q", "moqt://localhost:{}"), ("-W", "https://localhost:{}/")],
    ids=["quic", "wt"])
def test_two_sub_bench_on_one_pub_server(tmp_path, listen, url):
    port = free_udp_port()
    log = tmp_path / "pub_server.log"
    server = spawn("pub_server", "-p", port, listen, "--fanout",
                   "--workers", 2, "-s", 512, "-g", 20, "-r", 400,
                   "--log-level", "info", log=log)
    subs = []
    try:
        wait_for(log, "publisher server ready", server)
        for i in range(2):
            sub_log = tmp_path / f"sub_bench-{i}.log"
            subs.append((spawn("sub_bench", url.format(port), "-k", "-t", 3,
                               "-i", 1, "--verify-payload", log=sub_log),
                         sub_log))
        for proc, _ in subs:
            proc.wait(timeout=30)
    finally:
        for proc, _ in subs:
            stop(proc)
        stop(server)
    assert "joins the shared track (2 on it)" in log.read_text()
    for proc, sub_log in subs:
        out = sub_log.read_text()
        assert objects_received(out) > 0, out
        assert _payload_bad(out) == 0, out
        assert proc.returncode == 0, out
