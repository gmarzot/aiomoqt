"""The MCP catalog (draft-jennings-agentproto-mcp-over-moqt-01 §2.3, §4):
read by FETCH of its latest group and by SUBSCRIBE with a fill, which
delivers the current version and then each update; MAX_CACHE_DURATION is
the catalog's ttlMs (§5.1.1). Through the relay and served directly, raw
QUIC and WebTransport, drafts 20 and 22."""
import asyncio

import pytest

from aiomoqt.agent.mcp import (
    McpError, McpMoqtClient, McpMoqtServer, server_scope,
)
from aiomoqt.messages.params import LocationFilter
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.types import ParamType

from aiomoqt.tests._certs import requires_certs
from aiomoqt.tests._mcp import (
    CATALOG, SERVER_ID, Handler, cases, direct, port, until, via_relay,
)

pytestmark = requires_certs

_BASE = 37400
_V2 = dict(CATALOG, tools=CATALOG["tools"] + [{"name": "added"}])


def _tools(doc):
    return [t["name"] for t in doc["tools"]]


@cases()
async def test_catalog_through_the_relay(draft, use_quic):
    async with via_relay(port(_BASE, 0, draft, use_quic), use_quic,
                         draft) as connect:
        mcp = McpMoqtServer(SERVER_ID, Handler(), catalog=CATALOG)
        await mcp.attach(await connect())
        key = (server_scope(SERVER_ID), b"catalog")
        assert await until(lambda: key in relay._tracks)
        assert relay._tracks[key].properties.get(
            ParamType.MAX_CACHE_DURATION) == CATALOG["ttlMs"]

        reader = McpMoqtClient(await connect(), SERVER_ID)
        assert _tools(await reader.fetch_catalog()) == ["echo", "files/slow"]

        follower = McpMoqtClient(await connect(), SERVER_ID)
        await follower.start()
        assert _tools(await follower.wait_catalog(5)) == [
            "echo", "files/slow"]
        mcp.set_catalog(_V2)
        assert await until(lambda: "added" in _tools(follower.catalog))

        # A late reader gets the current version from the relay.
        late = McpMoqtClient(await connect(), SERVER_ID)
        await late.start()
        assert _tools(await late.wait_catalog(5))[-1] == "added"
        assert _tools(await late.fetch_catalog())[-1] == "added"
        assert late.session._close_err is None


@cases()
async def test_catalog_served_directly(draft, use_quic):
    async with direct(port(_BASE, 10, draft, use_quic), use_quic, draft,
                      Handler()) as (connect, mcp):
        session = await connect()
        ok = await session.subscribe(
            server_scope(SERVER_ID), b"catalog",
            location_filter=LocationFilter.next_object(),
            wait_response=True)
        props = (getattr(ok, "track_properties", None)
                 or getattr(ok, "track_extensions", None) or {})
        assert props.get(ParamType.MAX_CACHE_DURATION) == CATALOG["ttlMs"]

        client = McpMoqtClient(await connect(), SERVER_ID)
        assert _tools(await client.fetch_catalog()) == ["echo", "files/slow"]
        await client.start()
        assert _tools(await client.wait_catalog(5)) == ["echo", "files/slow"]
        seen = []
        client.on_catalog = lambda doc: seen.append(_tools(doc))
        mcp.set_catalog(_V2)
        assert await until(lambda: seen)
        assert seen == [["echo", "files/slow", "added"]]
        await asyncio.sleep(0.1)
        assert len(seen) == 1


@cases()
async def test_a_refused_catalog_fetch_carries_the_request_error(draft,
                                                                use_quic):
    async with via_relay(port(_BASE, 20, draft, use_quic), use_quic,
                         draft) as connect:
        client = McpMoqtClient(await connect(), "nobody")
        with pytest.raises(McpError) as refused:
            await client.fetch_catalog()
        assert refused.value.code is not None and refused.value.reason
