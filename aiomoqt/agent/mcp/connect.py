"""Give a stdio MCP host a server reached over MoQT.

    python -m aiomoqt.agent.mcp.connect URL --server-id ID [--key-file F]

The host launches this as a stdio MCP server. It answers server/discover,
initialize (for a host older than 2026-07-28) and the list requests from
the catalog, sends every other request through McpMoqtClient, under the
protocol version it answered initialize with (the host's, or the newest
the catalog lists when it lacks the host's), and passes the host's
cancellations on. When the session drops it reconnects, and
calls in flight finish from the response tracks' fill (§3.4).

Experimental. Standard output carries only JSON-RPC; logs go to stderr.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import sys
from typing import Any, Dict, Optional

from ...client import MOQTClient
from ...utils import cli as grid
from ...utils.logger import get_logger
from ...utils.url import parse_relay_url
from .bridge import DRAFTS
from .client import McpMoqtClient
from .pairs import INTERNAL_ERROR, JSONRPC, McpError, error_response

logger = get_logger(__name__)

_LIST_KEYS = {"tools/list": "tools", "resources/list": "resources",
              "resources/templates/list": "resourceTemplates",
              "prompts/list": "prompts"}
_NOT_DISCOVER = set(_LIST_KEYS.values()) | {"ttlMs", "cacheScope"}
RECONNECT_S = (0.5, 1, 2, 5)


def load_key(path: str) -> bytes:
    """The client key in `path`, made (32 random bytes, mode 0600) if the
    file does not exist."""
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        key = secrets.token_bytes(32)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(key)
        return key


class Host:
    """The stdio side: one JSON-RPC line per message."""

    def __init__(self, out, client_ready: asyncio.Event):
        self.out = out
        self.ready = client_ready
        self.client: Optional[McpMoqtClient] = None
        self._announced: Dict[str, Any] = {}
        self._tasks: Dict[Any, asyncio.Task] = {}

    def write(self, msg: Dict[str, Any]) -> None:
        self.out.write(json.dumps(msg, separators=(",", ":")).encode()
                       + b"\n")
        self.out.flush()

    def on_catalog(self, catalog: Dict[str, Any]) -> None:
        """Tell the host when a list it may hold changed (§4.3)."""
        for key in ("tools", "prompts", "resources"):
            items = catalog.get(key)
            if key in self._announced and self._announced[key] != items:
                self.write({"jsonrpc": JSONRPC,
                            "method": f"notifications/{key}/list_changed"})
            self._announced[key] = items

    async def serve(self, reader: asyncio.StreamReader) -> None:
        while True:
            line = await reader.readline()
            if not line:
                return
            try:
                msg = json.loads(line)
            except ValueError:
                self.write(error_response(None, -32700, "Parse error"))
                continue
            if not isinstance(msg, dict):
                self.write(error_response(None, -32600, "Invalid Request"))
                continue
            method, rid = msg.get("method"), msg.get("id")
            if method is None:
                continue
            if rid is None:
                self._notification(msg)
                continue
            task = asyncio.ensure_future(self._request(msg))
            self._tasks[rid] = task
            task.add_done_callback(lambda _t, r=rid: self._tasks.pop(r, None))

    def _notification(self, msg: Dict[str, Any]) -> None:
        if msg["method"] == "notifications/cancelled" and self.client:
            self.client.cancel((msg.get("params") or {}).get("requestId"),
                               (msg.get("params") or {}).get("reason"))

    async def _request(self, msg: Dict[str, Any]) -> None:
        rid = msg["id"]
        try:
            await self.ready.wait()
            assert self.client is not None
            if msg["method"] == "initialize" and self.client.catalog is None:
                try:
                    await self.client.wait_catalog()
                except TimeoutError:
                    raise McpError("no catalog to answer initialize "
                                   "from") from None
            local = self._local(msg)
            if local is not None:
                self.write({"jsonrpc": JSONRPC, "id": rid, "result": local})
                return
            self.write(await self.client.call(msg,
                                              on_notification=self.write))
        except McpError as exc:
            self.write(error_response(rid, INTERNAL_ERROR, str(exc)))
        except Exception as exc:
            logger.exception(f"MCP connect: {msg.get('method')} failed")
            self.write(error_response(rid, INTERNAL_ERROR, repr(exc)))

    def _local(self, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """The catalog's answer to `msg`, None to send it on."""
        method = msg["method"]
        assert self.client is not None
        catalog = self.client.catalog
        if method == "ping":
            return {}
        if catalog is None:
            return None
        if method in _LIST_KEYS:
            key = _LIST_KEYS[method]
            self._announced.setdefault(key, catalog.get(key))
            return {key: catalog.get(key, [])}
        if method == "server/discover":
            return {k: v for k, v in catalog.items() if k not in _NOT_DISCOVER}
        if method == "initialize":
            params = msg.get("params") or {}
            meta = catalog.get("_meta") or {}
            version = self._agreed(params.get("protocolVersion"), catalog)
            # The host's later requests go out under the version answered.
            self.client.protocol_version = version
            out = {"protocolVersion": version,
                   "capabilities": catalog.get("capabilities", {}),
                   "serverInfo": meta.get(
                       "io.modelcontextprotocol/serverInfo",
                       {"name": "aiomoqt-mcp-connect", "version": "0"})}
            if catalog.get("instructions"):
                out["instructions"] = catalog["instructions"]
            return out
        return None


    @staticmethod
    def _agreed(asked: Any, catalog: Dict[str, Any]) -> str:
        """The version to answer initialize with: the host's if the
        catalog lists it or lists none, else the newest listed."""
        listed = catalog.get("supportedVersions")
        listed = [v for v in listed if isinstance(v, str)] if isinstance(
            listed, list) else []
        if not listed:
            return asked if isinstance(asked, str) else "2025-11-25"
        return asked if asked in listed else max(listed)


def parse_args(argv=None):
    p = grid.make_parser(
        "A stdio MCP server that reaches an MCP server over MoQT "
        "(draft-jennings-agentproto-mcp-over-moqt-01, MoQT draft 20 or "
        "later; experimental).",
        epilog="Register it with an MCP host as a stdio server, e.g. "
               "command: python, args: -m aiomoqt.agent.mcp.connect "
               "moqt://relay.example:4443 --server-id fs")
    grid.add_endpoint(p)
    p.add_argument('--server-id', required=True, help='MCP server ID')
    p.add_argument('--key-file', default=None, metavar='PATH',
                   help='Secret the client ID is derived from (§2.2), made '
                        'if missing; the same file keeps the same client '
                        'scope across runs. Default: a random client ID')
    p.add_argument('-t', '--duration', type=int, default=0,
                   metavar='SECONDS',
                   help='Run time in seconds; 0 (default): no limit')
    p.add_argument('-d', '--debug', action='store_true',
                   help='Verbose logging')
    grid.add_logging(p)
    grid.add_session(p, drafts=DRAFTS)
    grid.add_help(p)
    return p.parse_args(argv)


async def _stdin_reader() -> asyncio.StreamReader:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=1 << 24)
    await loop.connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    return reader


async def main(argv=None) -> None:
    args = parse_args(argv)
    out = sys.stdout.buffer
    # Anything the library prints goes to stderr, never into JSON-RPC.
    sys.stdout = sys.stderr
    grid.apply_logging(args, default=logging.WARNING)
    relay = parse_relay_url(args.url)
    key = load_key(args.key_file) if args.key_file else None
    ready = asyncio.Event()
    host = Host(out, ready)
    moqt = MOQTClient(relay.host, relay.port, path=relay.path or "",
                      use_quic=relay.use_quic, verify_tls=not args.insecure,
                      supported_drafts=args.draft or DRAFTS,
                      keylog_filename=args.keylogfile,
                      **grid.transport_kwargs(args))

    async def sessions() -> None:
        failures = 0
        while True:
            try:
                async with moqt.connect() as session:
                    await session.client_session_init()
                    if host.client is None:
                        host.client = McpMoqtClient(
                            session, args.server_id, key=key,
                            on_catalog=host.on_catalog)
                        await host.client.start()
                    else:
                        await host.client.reconnect(session)
                    failures = 0
                    ready.set()
                    await asyncio.shield(session._moqt_session_closed)
            except McpError:
                raise
            except Exception as exc:
                logger.warning(f"MCP connect: session to {relay} lost: "
                               f"{exc!r}")
            ready.clear()
            await asyncio.sleep(RECONNECT_S[min(failures,
                                                len(RECONNECT_S) - 1)])
            failures += 1

    link = asyncio.ensure_future(sessions())
    stdin = asyncio.ensure_future(host.serve(await _stdin_reader()))
    _, pending = await asyncio.wait({link, stdin},
                                    timeout=args.duration or None,
                                    return_when=asyncio.FIRST_COMPLETED)
    for task in pending:
        task.cancel()
    if link.done() and not link.cancelled() and link.exception():
        raise SystemExit(f"error: {link.exception()}")


def cli() -> None:
    try:
        grid.run(main())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    cli()
