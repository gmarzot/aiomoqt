"""MCP over MoQT test peers: a server handler with two tools and a prompt,
served directly or through the in-process relay."""
import asyncio
import contextlib

from aiomoqt.agent.mcp import McpMoqtServer
from aiomoqt.client import MOQTClient
from aiomoqt.server import MOQTServer
from aiomoqt.tools import moq_interop_relay as relay

from aiomoqt.tests._certs import CERT, KEY

SERVER_ID = "srv-a"
CATALOG = {
    "supportedVersions": ["2026-07-28"],
    "capabilities": {"tools": {}, "prompts": {}},
    "_meta": {"io.modelcontextprotocol/serverInfo": {"name": "test",
                                                      "version": "1"}},
    "tools": [{"name": "echo", "inputSchema": {"type": "object"}},
              {"name": "files/slow", "inputSchema": {"type": "object"}}],
    "resources": [], "resourceTemplates": [],
    "prompts": [{"name": "greet"}],
    "ttlMs": 60000, "cacheScope": "public",
}
DRAFTS = (20, 22)


def cases(drafts=DRAFTS):
    import pytest
    return pytest.mark.parametrize(
        "draft, use_quic", [(d, q) for d in drafts for q in (True, False)],
        ids=[f"d{d}-{'quic' if q else 'wt'}" for d in drafts
             for q in (True, False)])


def port(base, offset, draft, use_quic):
    return base + offset + 2 * DRAFTS.index(draft) + (not use_quic)


def result(text):
    return {"result": {"content": [{"type": "text", "text": text}]}}


class Handler:
    """echo answers at once; files/slow sends `steps` progress
    notifications `delay` apart, then its result; greet is a prompt;
    tools/list answers on control."""

    def __init__(self):
        self.calls = []
        self.cancelled = []
        self.started = asyncio.Event()

    async def __call__(self, client_id, msg):
        self.calls.append((client_id, msg["method"], msg.get("id")))
        method, params = msg["method"], msg.get("params") or {}
        if method == "tools/list":
            return {"result": {"tools": CATALOG["tools"]}}
        if method == "prompts/get":
            return {"result": {"messages": [{"role": "user", "content": {
                "type": "text", "text": f"hello {params['arguments']['who']}"}}]}}
        args = params.get("arguments") or {}
        if params.get("name") == "echo":
            return result(args.get("text", ""))
        return self._slow(msg, args)

    async def _slow(self, msg, args):
        token = ((msg["params"].get("_meta") or {}).get("progressToken"))
        steps = args.get("steps", 3)
        try:
            for i in range(steps):
                self.started.set()
                await asyncio.sleep(args.get("delay", 0.05))
                if token is not None:
                    yield {"method": "notifications/progress", "params": {
                        "progressToken": token, "progress": i + 1,
                        "total": steps}}
            yield result(args.get("text", "slow"))
        except asyncio.CancelledError:
            self.cancelled.append(msg["id"])
            raise


def reset_relay():
    relay._announced.clear()
    relay._announce_requests.clear()
    relay._tracks.clear()
    relay._track_subs.clear()
    relay._ns_subs.clear()


@contextlib.asynccontextmanager
async def direct(port, use_quic, draft, handler, catalog=CATALOG):
    """An McpMoqtServer serving clients directly. Yields (connect, server):
    connect() opens a client session."""
    mcp = McpMoqtServer(SERVER_ID, handler, catalog=catalog)
    server = MOQTServer(host="localhost", port=port, certificate=CERT,
                        private_key=KEY, path="/", use_quic=use_quic,
                        supported_drafts=draft)
    mcp.serve(server)
    handle = await server.serve()
    try:
        async with contextlib.AsyncExitStack() as stack:
            async def connect():
                client = MOQTClient("localhost", port, path="/",
                                    use_quic=use_quic, verify_tls=False,
                                    supported_drafts=draft)
                s = await stack.enter_async_context(client.connect())
                await s.client_session_init()
                await asyncio.sleep(0.05)
                return s
            yield connect, mcp
    finally:
        mcp.close()
        handle.close()


@contextlib.asynccontextmanager
async def via_relay(port, use_quic, draft):
    """The in-process relay. Yields connect(), which opens a session to it;
    connect(stack=False) returns (session, its exit stack)."""
    reset_relay()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    try:
        async with contextlib.AsyncExitStack() as stack:
            async def connect(own=False):
                client = MOQTClient("localhost", port, path="/",
                                    use_quic=use_quic, verify_tls=False,
                                    supported_drafts=draft)
                if own:
                    inner = contextlib.AsyncExitStack()
                    s = await inner.enter_async_context(client.connect())
                    await s.client_session_init()
                    return s, inner
                s = await stack.enter_async_context(client.connect())
                await s.client_session_init()
                return s
            yield connect
    finally:
        handle.close()
        reset_relay()


async def until(cond, timeout=5.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not cond():
        if loop.time() > end:
            return False
        await asyncio.sleep(0.02)
    return True
