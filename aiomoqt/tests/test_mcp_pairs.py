"""MCP over MoQT request/response pairs (draft-jennings-agentproto-mcp-over-
moqt-01 §3.3), a client served directly: two tools, a prompt and control on
one session; concurrent calls finishing out of order; progress; cancellation
in the request's group; the response in the request's Group ID; correlation
by JSON-RPC id; the per-request protocol version (§1.3, §3.6.3). Through
the in-process relay: a refused SUBSCRIBE_TRACKS (§4.2) and the subscriber
priorities (§3.5). Raw QUIC and WebTransport, drafts 20 and 22."""
import asyncio
import logging

import pytest

from aiomoqt.agent.mcp import (
    McpError, McpMoqtClient, McpMoqtServer, PendingCall, tool_namespace,
)
from aiomoqt.agent.mcp.client import (
    CLIENT_CAPABILITIES_META, PROTOCOL_VERSION, PROTOCOL_VERSION_META,
)
from aiomoqt.agent.mcp.names import CATALOG as CATALOG_TRACK
from aiomoqt.agent.mcp.names import (
    REQUEST, RESPONSE, control_namespace, server_scope,
)
from aiomoqt.agent.mcp.pairs import encode
from aiomoqt.messages import SubscribeTracks
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.types import MOQTRequestError, RequestErrorCode

from aiomoqt.tests._certs import requires_certs
from aiomoqt.tests._mcp import (
    CATALOG, SERVER_ID, Handler, cases, direct, port, until, via_relay,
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


class _Seen:
    """Answers every request with the _meta it saw."""

    def __init__(self):
        self.calls = 0

    async def __call__(self, client_id, msg):
        self.calls += 1
        return {"result": {"meta": (msg.get("params") or {}).get("_meta")}}


@cases()
async def test_each_request_carries_its_protocol_version(draft, use_quic):
    """§1.3: the version and client capabilities go in every request's
    _meta, on tool and control tracks alike, the caller's own kept."""
    seen = _Seen()
    async with direct(port(_BASE, 50, draft, use_quic), use_quic, draft,
                      seen) as (connect, _):
        client = await _client(connect)
        version = CATALOG["supportedVersions"][0]
        sent = _call(1, "echo", text="hi")
        tool = await client.call(sent)
        assert tool["result"]["meta"] == {PROTOCOL_VERSION_META: version,
                                          CLIENT_CAPABILITIES_META: {}}
        assert "_meta" not in sent["params"]
        listed = await client.call({"jsonrpc": "2.0", "id": 2,
                                    "method": "tools/list"})
        assert listed["result"]["meta"][PROTOCOL_VERSION_META] == version
        own = _call(3, "files/slow")
        own["params"]["_meta"][CLIENT_CAPABILITIES_META] = {"roots": {}}
        kept = (await client.call(own))["result"]["meta"]
        assert kept == {"progressToken": "t3", PROTOCOL_VERSION_META: version,
                        CLIENT_CAPABILITIES_META: {"roots": {}}}


@cases()
async def test_an_unsupported_protocol_version_is_refused(draft, use_quic):
    """§3.6.3: -32022 with the supported list, for a version the catalog
    lacks or one that is no string; a request naming none is served."""
    seen = _Seen()
    async with direct(port(_BASE, 60, draft, use_quic), use_quic, draft,
                      seen) as (connect, _):
        client = await _client(connect)
        for rid, version in ((1, "2001-01-01"), (2, 7), (3, None)):
            call = _call(rid, "echo")
            call["params"]["_meta"] = {PROTOCOL_VERSION_META: version}
            error = (await client.call(call))["error"]
            assert error["code"] == -32022
            assert error["data"] == {
                "supported": CATALOG["supportedVersions"],
                "requested": version}
        assert seen.calls == 0
        client._with_meta = lambda message: message
        bare = await client.call(_call(4, "echo"))
        assert bare["result"] == {"meta": None} and seen.calls == 1
        assert client.session._close_err is None


@cases()
async def test_a_refused_version_it_chose_is_sent_once_more(draft, use_quic):
    """Before a catalog, the client's own version: answered -32022, the
    request goes once more under the newest version listed, and later
    requests start from it."""
    seen = _Seen()
    catalog = dict(CATALOG, supportedVersions=["2025-06-18", "2025-11-25"])
    async with direct(port(_BASE, 110, draft, use_quic), use_quic, draft,
                      seen, catalog) as (connect, _):
        client = await _client(connect)
        client._catalog = None
        sends = []
        send = client._send

        async def counted(message, *args):
            sends.append(message["id"])
            return await send(message, *args)
        client._send = counted
        first = await client.call(_call(1, "echo"))
        assert first["result"]["meta"][PROTOCOL_VERSION_META] == "2025-11-25"
        later = await client.call(_call(2, "echo"))
        assert later["result"]["meta"][PROTOCOL_VERSION_META] == "2025-11-25"
        assert sends == [1, 1, 2] and seen.calls == 2
        assert client.session._close_err is None


def test_the_version_sent_and_the_versions_taken():
    async def run():
        client = McpMoqtClient(None, SERVER_ID, client_id=b"c")
        assert client._version() == PROTOCOL_VERSION
        client._catalog = {"supportedVersions": ["2025-11-25", "2026-07-28",
                                                 None]}
        assert client._version() == "2026-07-28"
        client.protocol_version = "2025-11-25"
        assert client._version() == "2025-11-25"
        for params in (None, [], {"_meta": 3}, {"_meta": {"a": 1}}):
            meta = client._with_meta({"id": 1, "method": "ping",
                                      "params": params})["params"]["_meta"]
            assert meta[PROTOCOL_VERSION_META] == "2025-11-25"

        def named(version):
            return {"params": {"_meta": {PROTOCOL_VERSION_META: version}}}
        server = McpMoqtServer(SERVER_ID, _Seen())
        assert server._version_refusal(named("x")) is None
        server.set_catalog({"supportedVersions": "2026-07-28"})
        assert server._version_refusal(named("x")) is None
        server.set_catalog({"supportedVersions": ["2026-07-28"]})
        assert server._version_refusal(named("2026-07-28")) is None
        assert server._version_refusal(named("x"))[0] == -32022
        for msg in ({}, {"params": []}, {"params": {"_meta": []}},
                    {"params": {"_meta": {}}}):
            assert server._version_refusal(msg) is None
    asyncio.run(run())


def _refuse_client_scopes(monkeypatch, code, reason):
    """The relay refuses SUBSCRIBE_TRACKS for a client scope; returns the
    refused requests as they come."""
    full = relay._namespaces_full
    refused = []

    def refuse(session, msg):
        if isinstance(msg, SubscribeTracks) and len(msg.namespace_prefix) == 4:
            refused.append(msg)
            session._refuse_peer_request(msg, code, reason)
            return True
        return full(session, msg)
    monkeypatch.setattr(relay, "_namespaces_full", refuse)
    return refused


@cases()
async def test_a_refused_subscribe_tracks_carries_the_request_error(
        draft, use_quic, monkeypatch):
    _refuse_client_scopes(monkeypatch, RequestErrorCode.UNAUTHORIZED,
                          "not yours")
    async with via_relay(port(_BASE, 70, draft, use_quic), use_quic,
                         draft) as connect:
        client = McpMoqtClient(await connect(), SERVER_ID, key=b"k" * 32)
        with pytest.raises(McpError, match="SUBSCRIBE_TRACKS") as refused:
            await client.start()
        assert refused.value.reason == "not yours"
        assert refused.value.code == refused.value.__cause__.error_code
        assert isinstance(refused.value.__cause__, MOQTRequestError)
        assert client.session._close_err is None


@cases()
async def test_namespace_too_large_falls_back_to_explicit_subscribes(
        draft, use_quic, monkeypatch):
    """§4.2: refused NAMESPACE_TOO_LARGE, the client SUBSCRIBEs to each
    response track as it makes the request track, once."""
    _refuse_client_scopes(monkeypatch, RequestErrorCode.NAMESPACE_TOO_LARGE,
                          "too many tracks")
    handler = Handler()
    async with via_relay(port(_BASE, 80, draft, use_quic), use_quic,
                         draft) as connect:
        mcp = McpMoqtServer(SERVER_ID, handler, catalog=CATALOG)
        await mcp.attach(await connect())
        client = McpMoqtClient(await connect(), SERVER_ID, key=b"k" * 32)
        await asyncio.wait_for(client.start(), 10)
        assert client.catalog == CATALOG and client._explicit == set()
        progress = []
        echo, slow, listed = await asyncio.wait_for(asyncio.gather(
            client.call(_call(1, "echo", text="hi")),
            client.call(_call(2, "files/slow", steps=3),
                        on_notification=progress.append),
            client.call({"jsonrpc": "2.0", "id": 3,
                         "method": "tools/list"})), 10)
        assert (_text(echo), _text(slow)) == ("hi", "slow")
        assert len(listed["result"]["tools"]) == 2
        assert [p["params"]["progress"] for p in progress] == [1, 2, 3]
        assert _text(await client.call(_call(4, "echo", text="again"))) == \
            "again"
        pairs = {tool_namespace(SERVER_ID, client.client_id, "echo"),
                 tool_namespace(SERVER_ID, client.client_id, "files/slow"),
                 control_namespace(SERVER_ID, client.client_id)}
        assert client._explicit == pairs
        taken = [key for key, track in relay._tracks.items()
                 if key[1] == RESPONSE and any(
                     d.session is not None for d in track.downstream)]
        assert sorted(ns for ns, _ in taken) == sorted(pairs)
        assert all(len(relay._tracks[key].downstream) == 1 for key in taken)
        assert client.session._close_err is None


@cases()
async def test_the_fallback_recovers_a_call_in_flight_after_a_reconnect(
        draft, use_quic, monkeypatch, caplog):
    """Refused NAMESPACE_TOO_LARGE on the new session too, the client
    SUBSCRIBEs with a fill to the response track of the call in flight:
    what it missed while away comes by the fill, the rest live."""
    refused = _refuse_client_scopes(
        monkeypatch, RequestErrorCode.NAMESPACE_TOO_LARGE, "too many tracks")
    handler = Handler()
    caplog.set_level(logging.INFO)
    async with via_relay(port(_BASE, 100, draft, use_quic), use_quic,
                         draft) as connect:
        mcp = McpMoqtServer(SERVER_ID, handler, catalog=CATALOG)
        await mcp.attach(await connect())
        first, stack = await connect(own=True)
        client = McpMoqtClient(first, SERVER_ID, key=b"k" * 32)
        await asyncio.wait_for(client.start(), 10)
        progress = []
        call = asyncio.ensure_future(client.call(
            _call(1, "files/slow", steps=10, delay=0.1),
            on_notification=progress.append))
        assert await until(lambda: len(progress) >= 3)
        await stack.aclose()
        dropped_at = len(progress)
        await asyncio.sleep(0.3)
        assert len(progress) == dropped_at and not call.done()

        await asyncio.wait_for(client.reconnect(await connect()), 10)
        ns = tool_namespace(SERVER_ID, client.client_id, "files/slow")
        assert client._explicit == {ns}
        assert _text(await asyncio.wait_for(call, 10)) == "slow"
        assert [p["params"]["progress"] for p in progress] == list(
            range(1, 11))
        assert handler.calls == [(client.client_id, "tools/call", 1)]
        assert _text(await client.call(_call(2, "echo", text="y"))) == "y"
        assert client.session._close_err is None
    # Once on the first session, once on the new one.
    assert len(refused) == 2
    said = [r.getMessage() for r in caplog.records]
    assert not any("rejecting: fetch stream" in m for m in said)


@cases()
async def test_subscriber_priorities_follow_the_standalone_tiers(draft,
                                                                 use_quic):
    """§3.5: control and tool tracks HIGH (1-30), the catalog MEDIUM
    (31-90): the publisher priority of the objects the relay takes in and
    the subscriber priority of each subscription it serves."""
    async with via_relay(port(_BASE, 90, draft, use_quic), use_quic,
                         draft) as connect:
        mcp = McpMoqtServer(SERVER_ID, Handler(), catalog=CATALOG)
        await mcp.attach(await connect())
        client = McpMoqtClient(await connect(), SERVER_ID, key=b"k" * 32)
        await client.start()
        await asyncio.gather(
            client.call(_call(1, "echo", text="hi")),
            client.call({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}))
        assert await client.fetch_catalog() == CATALOG
        seen = {}
        for (ns, name), track in relay._tracks.items():
            pub, sub = seen.setdefault(name, (set(), set()))
            pub.update(row[5] for row in track._cache.fetch_rows(0))
            sub.update(d.priority for d in track.downstream)
        assert seen == {REQUEST: ({16}, {16}), RESPONSE: ({16}, {16}),
                        CATALOG_TRACK: ({60}, {60})}
        assert (server_scope(SERVER_ID), CATALOG_TRACK) in relay._tracks
