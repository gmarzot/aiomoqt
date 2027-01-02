"""Serve an unmodified stdio MCP server over MoQT.

    python -m aiomoqt.agent.mcp.bridge URL --server-id ID -- CMD [ARGS...]

The bridge runs CMD, an MCP server speaking newline-delimited JSON-RPC on
stdin and stdout, builds the catalog from its server/discover result (or
initialize, for a server older than 2026-07-28) and its list results, and
serves it as McpMoqtServer's handler through the relay at URL. Several
clients share the one process, so JSON-RPC ids and progress tokens are
remapped per request, and the catalog is republished on list_changed.

Experimental. Requests a server sends to clients (sampling, elicitation,
roots) have no place in MCP over MoQT (§3.3.2): the bridge answers them
with -32601.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sys
from typing import Any, AsyncIterator, Callable, Dict, List, Optional

from ...client import MOQTClient
from ...utils import cli as grid
from ...utils.logger import get_logger
from ...utils.url import parse_relay_url
from .pairs import (
    CANCELLED, JSONRPC, METHOD_NOT_FOUND, PROGRESS, McpError, error_response,
    is_final, progress_token,
)
from .server import McpMoqtServer

logger = get_logger(__name__)

LEGACY_VERSION = "2025-11-25"
_LISTS = (("tools/list", "tools", "tools"),
          ("resources/list", "resources", "resources"),
          ("resources/templates/list", "resourceTemplates", "resources"),
          ("prompts/list", "prompts", "prompts"))
_LIST_CHANGED = {"notifications/tools/list_changed",
                 "notifications/prompts/list_changed",
                 "notifications/resources/list_changed"}
_PROTOCOL_META = "io.modelcontextprotocol/"
# MCP over MoQT drafts, newest first.
DRAFTS = [22, 20]


class StdioServer:
    """An MCP server subprocess: JSON-RPC lines on its stdin and stdout.
    Notifications that answer no request go to `on_notification`."""

    def __init__(self, argv: List[str], *,
                 on_notification: Optional[Callable] = None):
        self.argv = argv
        self.on_notification = on_notification
        self.proc: Optional[asyncio.subprocess.Process] = None
        self._next_id = 0
        self._waiting: Dict[Any, asyncio.Queue] = {}
        self._tokens: Dict[Any, asyncio.Queue] = {}
        self._reader: Optional[asyncio.Task] = None

    async def start(self) -> None:
        self.proc = await asyncio.create_subprocess_exec(
            *self.argv, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, limit=1 << 24)
        self._reader = asyncio.ensure_future(self._read())

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    async def wait(self) -> None:
        if self.proc is not None:
            await self.proc.wait()

    async def close(self) -> None:
        if self._reader is not None:
            self._reader.cancel()
        proc = self.proc
        if proc is not None and proc.returncode is None:
            if proc.stdin is not None:
                proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), 2)
            except (asyncio.TimeoutError, TimeoutError):
                proc.kill()
                await proc.wait()

    def send(self, msg: Dict[str, Any]) -> None:
        stdin = None if self.proc is None else self.proc.stdin
        if stdin is None:
            raise McpError("the stdio server is not running")
        stdin.write(json.dumps(msg, separators=(",", ":")).encode() + b"\n")

    def new_id(self) -> int:
        self._next_id += 1
        return self._next_id

    def open(self, local_id: int, token: Any = None) -> asyncio.Queue:
        """A queue for the response to `local_id` and the notifications
        carrying progress token `token`."""
        queue: asyncio.Queue = asyncio.Queue()
        self._waiting[local_id] = queue
        if token is not None:
            self._tokens[token] = queue
        return queue

    def release(self, local_id: int, token: Any = None) -> None:
        self._waiting.pop(local_id, None)
        if token is not None:
            self._tokens.pop(token, None)

    async def request(self, method: str,
                      params: Optional[Dict[str, Any]] = None
                      ) -> Dict[str, Any]:
        """One request of the bridge's own; returns the response."""
        local_id = self.new_id()
        queue = self.open(local_id)
        msg: Dict[str, Any] = {"jsonrpc": JSONRPC, "id": local_id,
                               "method": method}
        if params is not None:
            msg["params"] = params
        try:
            self.send(msg)
            while True:
                out = await queue.get()
                if is_final(out):
                    return out
        finally:
            self.release(local_id)

    async def _read(self) -> None:
        stdout = None if self.proc is None else self.proc.stdout
        if stdout is None:
            return
        while True:
            line = await stdout.readline()
            if not line:
                logger.warning("MCP bridge: the stdio server closed its "
                               "stdout")
                for queue in self._waiting.values():
                    queue.put_nowait(error_response(
                        None, -32000, "stdio server exited"))
                return
            try:
                msg = json.loads(line)
            except ValueError:
                logger.warning(f"MCP bridge: not JSON from the stdio server: "
                               f"{line[:200]!r}")
                continue
            if not isinstance(msg, dict):
                continue
            self._dispatch(msg)

    def _dispatch(self, msg: Dict[str, Any]) -> None:
        method = msg.get("method")
        if method is not None and "id" in msg:
            logger.warning(f"MCP bridge: the stdio server sent {method}; "
                           f"server-to-client requests have no place over "
                           f"MoQT, answered -32601")
            self.send(error_response(msg["id"], METHOD_NOT_FOUND,
                                     f"{method} is not available"))
            return
        if method is None:
            queue = self._waiting.get(msg.get("id"))
            if queue is not None:
                queue.put_nowait(msg)
            return
        if method == PROGRESS:
            queue = self._tokens.get((msg.get("params") or {})
                                     .get("progressToken"))
            if queue is not None:
                queue.put_nowait(msg)
            return
        if self.on_notification is not None:
            self.on_notification(msg)


class Bridge:
    """McpMoqtServer's handler over one StdioServer."""

    def __init__(self, server: StdioServer):
        self.server = server
        self.legacy = False
        self.catalog: Optional[Dict[str, Any]] = None
        self.on_catalog: Optional[Callable[[Dict[str, Any]], Any]] = None
        server.on_notification = self._on_notification

    async def setup(self) -> Dict[str, Any]:
        """Learn the server: server/discover, else initialize, then the
        catalog."""
        found = await self.server.request("server/discover", {})
        if "result" in found:
            base = dict(found["result"])
        else:
            self.legacy = True
            init = await self.server.request("initialize", {
                "protocolVersion": LEGACY_VERSION, "capabilities": {},
                "clientInfo": {"name": "aiomoqt-mcp-bridge",
                               "version": "0"}})
            if "result" not in init:
                raise McpError(f"stdio server refused initialize: "
                               f"{init.get('error')}")
            info = init["result"]
            base = {"supportedVersions": [info.get("protocolVersion",
                                                   LEGACY_VERSION)],
                    "capabilities": info.get("capabilities", {})}
            if info.get("instructions"):
                base["instructions"] = info["instructions"]
            if info.get("serverInfo"):
                base["_meta"] = {"io.modelcontextprotocol/serverInfo":
                                 info["serverInfo"]}
            self.server.send({"jsonrpc": JSONRPC,
                              "method": "notifications/initialized"})
        self._base = base
        self.catalog = await self._build()
        return self.catalog

    async def _build(self) -> Dict[str, Any]:
        catalog = dict(self._base)
        caps = catalog.get("capabilities") or {}
        for method, key, cap in _LISTS:
            catalog[key] = []
            if cap not in caps:
                continue
            items, cursor = [], None
            while True:
                resp = await self.server.request(
                    method, {"cursor": cursor} if cursor else {})
                result = resp.get("result")
                if not isinstance(result, dict):
                    break
                if result.get("cacheScope") == "private":
                    # §5.1: nothing private in the server scope.
                    logger.warning(f"MCP bridge: {method} is private; left "
                                   f"out of the catalog")
                    items = []
                    break
                items.extend(result.get(key) or [])
                if "ttlMs" in result:
                    catalog["ttlMs"] = min(result["ttlMs"],
                                           catalog.get("ttlMs",
                                                       result["ttlMs"]))
                cursor = result.get("nextCursor")
                if not cursor:
                    break
            catalog[key] = items
        catalog["cacheScope"] = "public"
        return catalog

    def _on_notification(self, msg: Dict[str, Any]) -> None:
        if msg.get("method") in _LIST_CHANGED:
            asyncio.ensure_future(self._refresh())
        else:
            logger.debug(f"MCP bridge: notification {msg.get('method')}")

    async def _refresh(self) -> None:
        self.catalog = await self._build()
        if self.on_catalog is not None:
            self.on_catalog(self.catalog)

    async def handle(self, client_id: bytes,
                     msg: Dict[str, Any]) -> AsyncIterator[Dict[str, Any]]:
        """Forward one client's request with its id and progress token
        made unique, and yield what answers it under the client's own."""
        if msg.get("method") == "server/discover" and self.catalog:
            yield {"result": dict(self._base)}
            return
        server = self.server
        local_id = server.new_id()
        token = progress_token(msg)
        local_token = None if token is None else f"p{local_id}"
        fwd = dict(msg, id=local_id)
        params = dict(msg.get("params") or {})
        meta = dict(params.get("_meta") or {})
        if self.legacy:
            meta = {k: v for k, v in meta.items()
                    if not k.startswith(_PROTOCOL_META)}
        if local_token is not None:
            meta["progressToken"] = local_token
        if meta:
            params["_meta"] = meta
        else:
            params.pop("_meta", None)
        if params or "params" in msg:
            fwd["params"] = params
        queue = server.open(local_id, local_token)
        done = False
        try:
            server.send(fwd)
            while True:
                out = await queue.get()
                if is_final(out):
                    done = True
                    yield dict(out, id=msg["id"])
                    return
                if local_token is not None and out.get("method") == PROGRESS:
                    out = dict(out, params=dict(out["params"],
                                                progressToken=token))
                yield out
        finally:
            server.release(local_id, local_token)
            if not done and server.running:
                server.send({"jsonrpc": JSONRPC, "method": CANCELLED,
                             "params": {"requestId": local_id}})


def parse_args(argv=None):
    p = grid.make_parser(
        "Serve a stdio MCP server over MoQT (draft-jennings-agentproto-"
        "mcp-over-moqt-01, MoQT draft 20 or later; experimental).",
        epilog="Example: python -m aiomoqt.agent.mcp.bridge "
               "moqt://relay.example:4443 --server-id fs -- npx "
               "@modelcontextprotocol/server-filesystem /tmp")
    grid.add_endpoint(p)
    p.add_argument('--server-id', required=True,
                   help='MCP server ID: the second field of every namespace')
    p.add_argument('command', nargs='*', metavar='CMD',
                   help='The stdio MCP server to run, after --')
    p.add_argument('-t', '--duration', type=int, default=0,
                   metavar='SECONDS',
                   help='Run time in seconds; 0 (default): no limit')
    p.add_argument('-d', '--debug', action='store_true',
                   help='Verbose logging')
    grid.add_logging(p)
    grid.add_session(p, drafts=DRAFTS)
    grid.add_help(p)
    argv = list(sys.argv[1:] if argv is None else argv)
    # The server command is split off first: argparse in early 3.12
    # releases refuses "--" and what follows once an option was given.
    command = None
    if '--' in argv:
        at = argv.index('--')
        argv, command = argv[:at], argv[at + 1:]
    args = p.parse_args(argv)
    if command is not None:
        args.command = command
    if not args.command:
        p.error("the stdio MCP server command is required, after --")
    return args


async def main(argv=None) -> None:
    args = parse_args(argv)
    grid.apply_logging(args, default=logging.INFO)
    relay = parse_relay_url(args.url)
    stdio = StdioServer(args.command)
    await stdio.start()
    bridge = Bridge(stdio)
    try:
        catalog = await asyncio.wait_for(bridge.setup(), grid.SETUP_TIMEOUT_S)
        logger.info(f"MCP bridge: {len(catalog.get('tools', []))} tool(s), "
                    f"{len(catalog.get('prompts', []))} prompt(s)"
                    f"{' (legacy server)' if bridge.legacy else ''}")
        client = MOQTClient(relay.host, relay.port, path=relay.path or "",
                            use_quic=relay.use_quic,
                            verify_tls=not args.insecure,
                            supported_drafts=args.draft or DRAFTS,
                            keylog_filename=args.keylogfile,
                            **grid.transport_kwargs(args))
        async with client.connect() as session:
            await session.client_session_init()
            mcp = McpMoqtServer(args.server_id, bridge.handle,
                                catalog=catalog)
            bridge.on_catalog = mcp.set_catalog
            await mcp.attach(session)
            print(f"MCP bridge: serving {args.server_id} at {relay}",
                  file=sys.stderr)
            # Until the stdio server exits, the session closes or -t.
            waits = {asyncio.ensure_future(stdio.wait()),
                     asyncio.shield(session._moqt_session_closed)}
            _, pending = await asyncio.wait(
                waits, timeout=args.duration or None,
                return_when=asyncio.FIRST_COMPLETED)
            for w in pending:
                w.cancel()
            mcp.close()
    except McpError as exc:
        # One line and exit 1, as connect.
        raise SystemExit(f"error: {exc}") from None
    finally:
        await stdio.close()


def cli() -> None:
    try:
        grid.run(main())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    cli()
