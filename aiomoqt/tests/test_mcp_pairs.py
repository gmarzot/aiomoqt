"""MCP over MoQT request/response pairs (draft-jennings-agentproto-mcp-over-
moqt-01 §3.3), a client served directly: two tools, a prompt and control on
one session; concurrent calls finishing out of order; progress; cancellation
in the request's group; the response in the request's Group ID; correlation
by JSON-RPC id. Raw QUIC and WebTransport, drafts 20 and 22."""
import asyncio

import pytest

from aiomoqt.agent.mcp import (
    McpError, McpMoqtClient, McpMoqtServer, PendingCall, tool_namespace,
)
from aiomoqt.agent.mcp.pairs import encode

from aiomoqt.tests._certs import requires_certs
from aiomoqt.tests._mcp import (
    SERVER_ID, Handler, cases, direct, port,
)

pytestmark = requires_certs

_BASE = 37300


def _call(rid, name, **args):
    params = {"name": name, "arguments": args}
    if name == "files/slow":
        params["_meta"] = {"progressToken": f"t{rid}"}
    return {"jsonrpc": "2.0", "id": rid, "method": "tools/call",
            "params": params}


def _text(resp):
    return resp["result"]["content"][0]["text"]


async def _client(connect, **kw):
    client = McpMoqtClient(await connect(), SERVER_ID, key=b"k" * 32, **kw)
    await client.start()
    return client


@cases()
async def test_tools_prompt_and_control_share_one_session(draft, use_quic):
    handler = Handler()
    async with direct(port(_BASE, 0, draft, use_quic), use_quic, draft,
                      handler) as (connect, _):
        client = await _client(connect)
        progress = []
        echo, slow, prompt, listed = await asyncio.gather(
            client.call(_call(1, "echo", text="hi")),
            client.call(_call(2, "files/slow", steps=3),
                        on_notification=progress.append),
            client.call({"jsonrpc": "2.0", "id": 3, "method": "prompts/get",
                         "params": {"name": "greet",
                                    "arguments": {"who": "moq"}}}),
            client.call({"jsonrpc": "2.0", "id": 4, "method": "tools/list"}))
        assert (echo["id"], _text(echo)) == (1, "hi")
        assert (slow["id"], _text(slow)) == (2, "slow")
        assert prompt["result"]["messages"][0]["content"]["text"] == \
            "hello moq"
        assert [t["name"] for t in listed["result"]["tools"]] == [
            "echo", "files/slow"]
        assert [(p["params"]["progressToken"], p["params"]["progress"])
                for p in progress] == [("t2", 1), ("t2", 2), ("t2", 3)]
        assert sorted(m for _, m, _ in handler.calls) == [
            "prompts/get", "tools/call", "tools/call", "tools/list"]
        assert client.session._close_err is None


@cases()
async def test_concurrent_calls_on_one_tool_finish_out_of_order(draft,
                                                               use_quic):
    async with direct(port(_BASE, 10, draft, use_quic), use_quic, draft,
                      Handler()) as (connect, mcp):
        client = await _client(connect)
        done = []

        async def run(rid, delay):
            resp = await client.call(_call(rid, "files/slow", steps=2,
                                           delay=delay, text=f"r{rid}"))
            done.append((rid, _text(resp)))
        await asyncio.gather(run(10, 0.4), run(11, 0.02), run(12, 0.2))
        assert done == [(11, "r11"), (12, "r12"), (10, "r10")]
        # Each response went into its request's group (§3.3).
        ns = tool_namespace(SERVER_ID, client.client_id, "files/slow")
        sent = client._requests[ns]._next
        link = next(iter(mcp._links.values()))
        answered = link.responses[ns]._next
        assert sorted(sent) == sorted(answered) and len(sent) == 3
        assert all(answered[g] == 3 for g in answered)


@cases()
async def test_cancel_in_the_requests_group_ends_with_an_error(draft,
                                                              use_quic):
    handler = Handler()
    async with direct(port(_BASE, 20, draft, use_quic), use_quic, draft,
                      handler) as (connect, _):
        client = await _client(connect)
        call = asyncio.ensure_future(client.call(
            _call(20, "files/slow", steps=50, delay=0.05)))
        await asyncio.wait_for(handler.started.wait(), 5)
        assert client.cancel(20, "user")
        resp = await asyncio.wait_for(call, 5)
        assert resp["id"] == 20 and resp["error"]["code"] == -32800
        assert handler.cancelled == [20]
        ns = tool_namespace(SERVER_ID, client.client_id, "files/slow")
        track = client._requests[ns]
        (group, objects), = track._next.items()
        assert objects == 2       # the request, then notifications/cancelled
        # Other calls go on after it.
        assert _text(await client.call(_call(21, "echo", text="x"))) == "x"


@cases()
async def test_a_wrong_id_in_the_right_group_is_rejected(draft, use_quic):
    holder = {}

    async def handler(client_id, msg):
        # Another id in the request's group, ahead of the real answer.
        ns = tool_namespace(SERVER_ID, client_id, "echo")
        link = next(iter(holder["mcp"]._links.values()))
        link.responses[ns].respond(holder["group"], {
            "jsonrpc": "2.0", "id": 999, "result": {"content": []}})
        await asyncio.sleep(0.2)
        return {"result": {"content": [{"type": "text", "text": "real"}]}}

    async with direct(port(_BASE, 30, draft, use_quic), use_quic, draft,
                      handler) as (connect, mcp):
        holder["mcp"] = mcp
        client = await _client(connect)
        ns = tool_namespace(SERVER_ID, client.client_id, "echo")
        holder["group"] = (await client._request_track(ns)).next_group
        resp = await client.call(_call(30, "echo"))
        assert (resp["id"], _text(resp)) == (30, "real")
        link = next(iter(mcp._links.values()))
        assert link.responses[ns]._next == {holder["group"]: 2}


def test_pending_call_correlates_by_id_and_orders_by_object_id():
    async def run():
        seen = []
        call = PendingCall({"id": 7, "params": {"_meta": {
            "progressToken": "p"}}}, 3, on_notification=seen.append)

        def progress(n, token="p"):
            return encode({"method": "notifications/progress",
                           "params": {"progressToken": token,
                                      "progress": n}})
        call.feed(1, progress(2))
        assert seen == [] and call.next_missing == 0
        call.feed(0, progress(1))
        call.feed(2, progress(3, token="other"))
        call.feed(3, encode({"id": 8, "result": {}}))
        assert not call.done and call.rejected == 2
        call.feed(4, encode({"id": 7, "result": {"ok": True}}))
        assert call.done and call.future.result()["result"] == {"ok": True}
        assert [p["params"]["progress"] for p in seen] == [1, 2]
        call.feed(5, progress(9))
        assert len(seen) == 2
    asyncio.run(run())


@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_draft_18_is_refused(use_quic):
    async with direct(port(_BASE, 40, 20, use_quic), use_quic, 18,
                      Handler()) as (connect, _):
        session = await connect()
        with pytest.raises(McpError, match="draft 20"):
            await McpMoqtClient(session, SERVER_ID).start()
        with pytest.raises(McpError, match="draft 20"):
            await McpMoqtServer(SERVER_ID, Handler()).attach(session)
