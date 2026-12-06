"""MCP over MoQT through the in-process relay (draft-jennings-agentproto-
mcp-over-moqt-01 §3.2-3.4): a server and two clients, two tools each,
nothing delivered across client scopes; a server that attaches after a
client has sent its request; a client that drops mid-response and gets the
rest by fill after reconnecting, with nothing sent twice. Raw QUIC and
WebTransport, drafts 20 and 22."""
import asyncio

from aiomoqt.agent.mcp import McpMoqtClient, McpMoqtServer, tool_namespace

from aiomoqt.tests._certs import requires_certs
from aiomoqt.tests._mcp import (
    CATALOG, SERVER_ID, Handler, cases, port, until, via_relay,
)

pytestmark = requires_certs

_BASE = 37500


def _call(rid, name, token=None, **args):
    params = {"name": name, "arguments": args}
    if token is not None:
        params["_meta"] = {"progressToken": token}
    return {"jsonrpc": "2.0", "id": rid, "method": "tools/call",
            "params": params}


def _text(resp):
    return resp["result"]["content"][0]["text"]


@cases()
async def test_two_clients_two_tools_no_cross_delivery(draft, use_quic):
    handler = Handler()
    async with via_relay(port(_BASE, 0, draft, use_quic), use_quic,
                         draft) as connect:
        mcp = McpMoqtServer(SERVER_ID, handler, catalog=CATALOG)
        await mcp.attach(await connect())
        clients = []
        for key in (b"a" * 32, b"b" * 32):
            client = McpMoqtClient(await connect(), SERVER_ID, key=key)
            await client.start()
            clients.append(client)
        assert clients[0].client_id != clients[1].client_id
        progress = {0: [], 1: []}

        async def run(i, client):
            # The same JSON-RPC ids in both scopes.
            echo, slow = await asyncio.gather(
                client.call(_call(1, "echo", text=f"c{i}")),
                client.call(_call(2, "files/slow", token="p", steps=3,
                                  text=f"s{i}"),
                            on_notification=progress[i].append))
            return _text(echo), _text(slow)
        got = await asyncio.gather(*(run(i, c) for i, c in
                                     enumerate(clients)))
        assert got == [("c0", "s0"), ("c1", "s1")]
        assert all([p["params"]["progress"] for p in progress[i]]
                   == [1, 2, 3] for i in progress)
        assert sorted((cid, rid) for cid, _, rid in handler.calls) == sorted(
            (c.client_id, rid) for c in clients for rid in (1, 2))
        assert all(c.session._close_err is None for c in clients)


@cases()
async def test_server_attaching_after_the_request(draft, use_quic):
    handler = Handler()
    async with via_relay(port(_BASE, 10, draft, use_quic), use_quic,
                         draft) as connect:
        client = McpMoqtClient(await connect(), SERVER_ID)
        started = asyncio.ensure_future(client.start())
        call = asyncio.ensure_future(client.call(_call(5, "echo", text="x")))
        await asyncio.sleep(0.3)
        assert not call.done()
        mcp = McpMoqtServer(SERVER_ID, handler, catalog=CATALOG)
        await mcp.attach(await connect())
        resp = await asyncio.wait_for(call, 10)
        assert (resp["id"], _text(resp)) == (5, "x")
        await asyncio.wait_for(started, 10)
        assert client.catalog["tools"] == CATALOG["tools"]
        assert len(handler.calls) == 1


@cases()
async def test_reconnect_recovers_the_rest_by_fill(draft, use_quic):
    handler = Handler()
    async with via_relay(port(_BASE, 20, draft, use_quic), use_quic,
                         draft) as connect:
        mcp = McpMoqtServer(SERVER_ID, handler, catalog=CATALOG)
        await mcp.attach(await connect())
        first, stack = await connect(own=True)
        client = McpMoqtClient(first, SERVER_ID, key=b"r" * 32)
        await client.start()
        progress = []
        call = asyncio.ensure_future(client.call(
            _call(7, "files/slow", token="p", steps=10, delay=0.1),
            on_notification=progress.append))
        assert await until(lambda: len(progress) >= 3)
        await stack.aclose()
        dropped_at = len(progress)
        await asyncio.sleep(0.3)
        assert len(progress) == dropped_at and not call.done()

        await client.reconnect(await connect())
        resp = await asyncio.wait_for(call, 10)
        assert (resp["id"], _text(resp)) == (7, "slow")
        assert [p["params"]["progress"] for p in progress] == list(
            range(1, 11))
        # One request, sent once, served once.
        assert handler.calls == [(client.client_id, "tools/call", 7)]
        ns = tool_namespace(SERVER_ID, client.client_id, "files/slow")
        assert list(client._requests[ns]._next.values()) == [1]
        # The new session sends new requests.
        assert _text(await client.call(_call(8, "echo", text="y"))) == "y"
