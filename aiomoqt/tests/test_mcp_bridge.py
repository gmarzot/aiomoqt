"""The stdio bridges of MCP over MoQT: a stdio MCP server behind `bridge`,
through the in-process relay, to clients and to `connect`, which a stdio
host drives. Ids and progress tokens are remapped per client, a legacy
server's server-to-client request is refused with -32601, and the whole
host <-> connect <-> relay <-> bridge <-> server path answers. Raw QUIC
and WebTransport, drafts 20 and 22. The shipped example runs as a
subprocess over both transports."""
import asyncio
import json
import os
import subprocess
import sys

import pytest

from aiomoqt.agent.mcp import McpMoqtClient, McpMoqtServer
from aiomoqt.agent.mcp.bridge import Bridge, StdioServer
from aiomoqt.agent.mcp.client import PROTOCOL_VERSION_META
from aiomoqt.agent.mcp.connect import Host

from aiomoqt.tests._certs import requires_certs
from aiomoqt.tests._mcp import (
    CATALOG, SERVER_ID, cases, direct, port, result, until, via_relay,
)

pytestmark = requires_certs

_BASE = 37600
_FAKE = os.path.join(os.path.dirname(__file__), "_fake_mcp_server.py")
_SID = "bridged"


def _call(rid, name, token=None, **args):
    params = {"name": name, "arguments": args}
    if token is not None:
        params["_meta"] = {"progressToken": token}
    return {"jsonrpc": "2.0", "id": rid, "method": "tools/call",
            "params": params}


async def _bridged(connect, legacy=False):
    stdio = StdioServer([sys.executable, _FAKE]
                        + (["--legacy"] if legacy else []))
    await stdio.start()
    bridge = Bridge(stdio)
    catalog = await asyncio.wait_for(bridge.setup(), 10)
    mcp = McpMoqtServer(_SID, bridge.handle, catalog=catalog)
    bridge.on_catalog = mcp.set_catalog
    await mcp.attach(await connect())
    return stdio, bridge, mcp


@cases()
async def test_ids_and_progress_tokens_are_remapped_per_client(draft,
                                                              use_quic):
    async with via_relay(port(_BASE, 0, draft, use_quic), use_quic,
                         draft) as connect:
        stdio, bridge, _ = await _bridged(connect)
        try:
            assert not bridge.legacy
            clients = []
            for key in (b"x" * 32, b"y" * 32):
                client = McpMoqtClient(await connect(), _SID, key=key)
                await client.start()
                clients.append(client)
            assert [t["name"] for t in clients[0].catalog["tools"]] == [
                "echo", "slow"]
            progress = {0: [], 1: []}

            async def run(i, client):
                return await asyncio.gather(
                    client.call(_call(1, "slow", token="tok", steps=3)),
                    client.call(_call(2, "echo", text=f"c{i}")))
            got = await asyncio.gather(*(
                run(i, c) for i, c in enumerate(clients)))
            for i, (slow, echo) in enumerate(got):
                assert (slow["id"], echo["id"]) == (1, 2)
                assert echo["result"]["content"][0]["text"] == f"c{i}"
            seen_ids = [r["result"]["structuredContent"]["seen_id"]
                        for pair in got for r in pair]
            assert len(set(seen_ids)) == 4
            seen_tokens = [slow["result"]["structuredContent"]["seen_token"]
                           for slow, _ in got]
            assert len(set(seen_tokens)) == 2 and "tok" not in seen_tokens

            # Progress comes back under each client's own token.
            for i, client in enumerate(clients):
                resp = await client.call(
                    _call(3, "slow", token="tok", steps=2),
                    on_notification=progress[i].append)
                assert resp["id"] == 3
            assert all([(p["params"]["progressToken"],
                         p["params"]["progress"]) for p in progress[i]]
                       == [("tok", 1), ("tok", 2)] for i in progress)

            # A cancelled call is cancelled at the stdio server too.
            call = asyncio.ensure_future(clients[0].call(
                _call(4, "slow", steps=100, delay=0.05)))
            await asyncio.sleep(0.2)
            clients[0].cancel(4)
            resp = await asyncio.wait_for(call, 5)
            assert resp["error"]["code"] == -32800
            assert await until(lambda: not stdio._waiting)
        finally:
            await stdio.close()


@cases()
async def test_a_legacy_servers_sampling_request_is_refused(draft, use_quic):
    async with via_relay(port(_BASE, 10, draft, use_quic), use_quic,
                         draft) as connect:
        stdio, bridge, _ = await _bridged(connect, legacy=True)
        try:
            assert bridge.legacy
            client = McpMoqtClient(await connect(), _SID)
            await client.start()
            assert client.catalog["supportedVersions"] == ["2025-11-25"]
            assert [t["name"] for t in client.catalog["tools"]] == [
                "echo", "slow", "sample"]
            resp = await client.call(_call(1, "sample"))
            assert resp["result"]["content"][0]["text"] == "-32601"
            resp = await client.call(_call(2, "echo", text="still here"))
            assert resp["result"]["content"][0]["text"] == "still here"
        finally:
            await stdio.close()


async def _spawn(*argv):
    return await asyncio.create_subprocess_exec(
        sys.executable, "-m", *argv, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)


async def _rpc(proc, msg):
    proc.stdin.write(json.dumps(msg).encode() + b"\n")
    await proc.stdin.drain()


async def _replies(proc, count):
    """`count` JSON-RPC lines from stdout; anything else fails."""
    out = []
    while len(out) < count:
        line = await asyncio.wait_for(proc.stdout.readline(), 20)
        assert line, f"stdout closed after {out}"
        out.append(json.loads(line))
    return out


@cases()
async def test_host_connect_relay_bridge_server(draft, use_quic):
    p = port(_BASE, 20, draft, use_quic)
    url = (f"moqt://localhost:{p}" if use_quic else f"https://localhost:{p}")
    common = ["--server-id", _SID, "-k", "--draft", str(draft)]
    async with via_relay(p, use_quic, draft):
        bridge = await _spawn("aiomoqt.agent.mcp.bridge", url, *common,
                              "--", sys.executable, _FAKE, "--legacy")
        host = await _spawn("aiomoqt.agent.mcp.connect", url, *common)
        try:
            await _rpc(host, {"jsonrpc": "2.0", "id": 1,
                              "method": "initialize", "params": {
                                  "protocolVersion": "2025-11-25",
                                  "capabilities": {},
                                  "clientInfo": {"name": "t"}}})
            init, = await _replies(host, 1)
            assert init["result"]["protocolVersion"] == "2025-11-25"
            assert init["result"]["serverInfo"]["name"] == "fake"
            await _rpc(host, {"jsonrpc": "2.0",
                              "method": "notifications/initialized"})
            await _rpc(host, {"jsonrpc": "2.0", "id": 2,
                              "method": "tools/list"})
            await _rpc(host, {"jsonrpc": "2.0", "id": 3,
                              "method": "tools/call", "params": {
                                  "name": "slow", "arguments": {"steps": 2},
                                  "_meta": {"progressToken": 9}}})
            await _rpc(host, {"jsonrpc": "2.0", "id": 4,
                              "method": "tools/call", "params": {
                                  "name": "echo",
                                  "arguments": {"text": "end to end"}}})
            got = await _replies(host, 5)
            by_id = {m["id"]: m for m in got if "id" in m}
            assert [t["name"] for t in by_id[2]["result"]["tools"]] == [
                "echo", "slow", "sample"]
            assert by_id[3]["result"]["content"][0]["text"] == "slow"
            assert by_id[4]["result"]["content"][0]["text"] == "end to end"
            progress = [m["params"] for m in got if "id" not in m]
            assert progress == [{"progressToken": 9, "progress": 1},
                                {"progressToken": 9, "progress": 2}]
        finally:
            for proc in (host, bridge):
                if proc.returncode is None:
                    proc.kill()
                await proc.wait()


class _Out:
    """Connect's output: the JSON-RPC messages written to the host."""

    def __init__(self):
        self.messages = []

    def write(self, line):
        self.messages.append(json.loads(line))

    def flush(self):
        pass


@cases()
async def test_connect_sends_under_the_version_it_answered(draft, use_quic):
    """After initialize, the host's requests reach the server under the
    version connect answered: the host's own when the catalog lists it,
    else the newest listed, and the request is served. A host that never
    sends initialize keeps the version it names, and gets the newest for
    a request naming none."""
    seen = []

    async def handler(client_id, msg):
        seen.append(msg["params"]["_meta"][PROTOCOL_VERSION_META])
        return result("ok")
    catalog = dict(CATALOG, supportedVersions=["2026-07-28", "2025-11-25",
                                               "2025-06-18"])

    async def host_on(connect):
        ready = asyncio.Event()
        host = Host(_Out(), ready)
        host.client = McpMoqtClient(await connect(), SERVER_ID)
        await host.client.start()
        ready.set()
        return host

    async def ask(host, msg):
        await asyncio.wait_for(host._request(msg), 10)
        return host.out.messages[-1]

    def init(version):
        return {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": version, "capabilities": {}}}
    async with direct(port(_BASE, 40, draft, use_quic), use_quic, draft,
                      handler, catalog) as (connect, _):
        legacy = await host_on(connect)
        answered = await ask(legacy, init("2025-11-25"))
        assert answered["result"]["protocolVersion"] == "2025-11-25"
        assert "result" in await ask(legacy, _call(2, "echo"))
        assert seen == ["2025-11-25"]
        answered = await ask(legacy, init("2024-11-05"))
        assert answered["result"]["protocolVersion"] == "2026-07-28"
        assert "result" in await ask(legacy, _call(3, "echo"))
        assert seen == ["2025-11-25", "2026-07-28"]

        modern = await host_on(connect)
        own = _call(4, "echo")
        own["params"]["_meta"] = {PROTOCOL_VERSION_META: "2025-11-25"}
        assert "result" in await ask(modern, own)
        assert "result" in await ask(modern, _call(5, "echo"))
        assert seen == ["2025-11-25", "2026-07-28", "2025-11-25",
                        "2026-07-28"]


async def test_connect_answers_initialize_once_there_is_a_catalog():
    class Client:
        catalog = protocol_version = None
        waited = 0

        async def wait_catalog(self):
            self.waited += 1
            if self.waited == 1:
                raise TimeoutError
            self.catalog = {"supportedVersions": ["2025-11-25"]}

    ready = asyncio.Event()
    ready.set()
    host = Host(_Out(), ready)
    host.client = Client()
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-11-25"}}
    await host._request(init)
    assert "no catalog" in host.out.messages[-1]["error"]["message"]
    await host._request(init)
    assert host.out.messages[-1]["result"]["protocolVersion"] == "2025-11-25"
    assert host.client.protocol_version == "2025-11-25"


def test_mcp_stdio_server_help_exits():
    repo = os.path.dirname(os.path.dirname(os.path.dirname(_FAKE)))
    p = subprocess.run(
        [sys.executable, "-m", "aiomoqt.examples.mcp_stdio_server", "--help"],
        capture_output=True, text=True, timeout=20, cwd=repo,
        stdin=subprocess.DEVNULL, env=dict(os.environ, PYTHONPATH=repo))
    assert p.returncode == 0, p.stderr
    assert "stdio MCP server" in p.stdout


@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
def test_mcp_example_runs_all_three_acts(use_quic, tmp_path):
    repo = os.path.dirname(os.path.dirname(os.path.dirname(_FAKE)))
    env = dict(os.environ, PYTHONPATH=repo, XDG_CACHE_HOME=str(tmp_path))
    cmd = [sys.executable, "-m", "aiomoqt.examples.mcp_example",
           "-Q" if use_quic else "-W", "-p", str(_BASE + 30 + (not use_quic)),
           "--steps", "4", "--delay", "0.2"]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=90,
                       cwd=repo, env=env)
    assert p.returncode == 0, p.stdout + p.stderr
    lines = [line.strip() for line in p.stdout.splitlines()]
    assert lines, p.stderr
    assert "client  <- result 'sent before the server started'" in lines
    assert "client  -> tools/call echo: no server yet, the request waits" \
        in lines
    for host in "AB":
        assert f"host {host}  <- id 1 result '{host} counted to 4'" in lines
        assert [x for x in lines if x.startswith(f"host {host}  <- progress")
                ] == [f"host {host}  <- progress '{host} {i}/4'"
                      for i in range(1, 5)]
    assert [x for x in lines if x.startswith("client  <- progress")] == [
        f"client  <- progress 'count {i}/8'" for i in range(1, 9)]
    assert "client  <- result 'count counted to 8'" in lines
    assert lines[-2:] == [
        "8 progress notifications in order; the server ran the call 1 "
        "time(s)", "all three acts passed"]
    assert "client  reconnected: asks for what it missed with a fill" in lines
    assert "rejecting: fetch stream" not in p.stdout + p.stderr


async def _run(*argv):
    """Exit status and stderr; stdin stays open, as a host's would."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", *argv, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    try:
        err = await asyncio.wait_for(proc.stderr.read(), 30)
        await proc.wait()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    return proc.returncode, err.decode()


@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_bridge_and_connect_refuse_draft_18_alike(use_quic):
    """On a draft-18 session the bridge exits as connect does: status 1
    and one error line, no traceback."""
    p = _BASE + 40 + (not use_quic)
    url = (f"moqt://localhost:{p}" if use_quic else f"https://localhost:{p}")
    common = ["--server-id", _SID, "-k", "--draft", "18", "-t", "10"]
    line = ("error: MCP over MoQT needs draft 20 or later; the session "
            "negotiated draft 18")
    async with via_relay(p, use_quic, 18):
        bridge = await _run("aiomoqt.agent.mcp.bridge", url, *common,
                            "--", sys.executable, _FAKE, "--legacy")
        connect = await _run("aiomoqt.agent.mcp.connect", url, *common)
    for rc, err in (bridge, connect):
        assert rc == 1, err
        assert "Traceback" not in err, err
        assert err.splitlines().count(line) == 1, err


def test_bridge_needs_a_command():
    from aiomoqt.agent.mcp import bridge
    with pytest.raises(SystemExit):
        bridge.parse_args(["moqt://h:1", "--server-id", "s"])
    args = bridge.parse_args(["moqt://h:1", "--server-id", "s", "--",
                              "srv", "--flag"])
    assert args.command == ["srv", "--flag"]
