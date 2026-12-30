"""MCP over MoQT through the in-process relay (draft-jennings-agentproto-
mcp-over-moqt-01 §3.2-3.4, §4.2): a server and two clients, two tools each,
nothing delivered across client scopes; a server that attaches after a
client has sent its request; a client that drops mid-response and gets the
rest by fill after reconnecting, with nothing sent twice; a client whose
request tracks the relay answers with PUBLISH_SKIPPED. Raw QUIC and
WebTransport, drafts 20 and 22."""
import asyncio

from aiomoqt.agent.mcp import McpMoqtClient, McpMoqtServer, tool_namespace
from aiomoqt.agent.mcp.names import REQUEST
from aiomoqt.messages import PublishBlocked
from aiomoqt.tools import moq_interop_relay as relay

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


@cases()
async def test_a_client_skipped_by_subscribe_tracks_is_served(
        draft, use_quic, monkeypatch):
    """The relay answers the server's SUBSCRIBE_TRACKS with PUBLISH_SKIPPED
    for one client's request tracks, those published before the server
    attached and after; the server SUBSCRIBEs to them and serves that
    client as it does the one whose tracks come by PUBLISH."""
    handler = Handler()
    offer, skipped, offered = relay._offer_track, [], []

    async def offer_or_skip(session, track, key, request_id=None):
        ns, name = key
        if name == REQUEST and ns[:len(skip.scope)] == skip.scope:
            prefix = next(p for s, p, r in relay._track_subs
                          if s is session and r == request_id)
            session._send_on_request_stream(request_id, PublishBlocked(
                namespace_suffix=ns[len(prefix):], track_name=name))
            skipped.append(ns)
            return
        if name == REQUEST:
            offered.append(ns)
        await offer(session, track, key, request_id)
    monkeypatch.setattr(relay, "_offer_track", offer_or_skip)
    async with via_relay(port(_BASE, 30, draft, use_quic), use_quic,
                         draft) as connect:
        skip = McpMoqtClient(await connect(), SERVER_ID, key=b"s" * 32)
        started = asyncio.ensure_future(skip.start())
        early = asyncio.ensure_future(skip.call(_call(1, "echo", text="e")))
        await asyncio.sleep(0.3)
        assert not early.done()
        mcp = McpMoqtServer(SERVER_ID, handler, catalog=CATALOG)
        await mcp.attach(await connect())
        assert _text(await asyncio.wait_for(early, 10)) == "e"
        await asyncio.wait_for(started, 10)
        pub = McpMoqtClient(await connect(), SERVER_ID, key=b"p" * 32)
        await pub.start()
        progress = {0: [], 1: []}

        async def run(i, client):
            echo, slow = await asyncio.gather(
                client.call(_call(2, "echo", text=f"c{i}")),
                client.call(_call(3, "files/slow", token="p", steps=3,
                                  text=f"s{i}"),
                            on_notification=progress[i].append))
            return _text(echo), _text(slow)
        got = await asyncio.wait_for(asyncio.gather(
            run(0, skip), run(1, pub)), 10)
        assert got == [("c0", "s0"), ("c1", "s1")]
        assert all([p["params"]["progress"] for p in progress[i]]
                   == [1, 2, 3] for i in progress)
        tools = {tool_namespace(SERVER_ID, c.client_id, t)
                 for c in (skip, pub) for t in ("echo", "files/slow")}
        assert sorted(skipped) == sorted(t for t in tools
                                         if t[:len(skip.scope)] == skip.scope)
        assert sorted(offered) == sorted(t for t in tools
                                         if t[:len(pub.scope)] == pub.scope)
        assert sorted((cid, rid) for cid, _, rid in handler.calls) == sorted(
            [(skip.client_id, 1)] + [(c.client_id, rid) for c in (skip, pub)
                                     for rid in (2, 3)])
        assert all(c.session._close_err is None for c in (skip, pub))
