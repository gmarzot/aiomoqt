#!/usr/bin/env python3
"""A plain stdio MCP server, standard library only: no MoQT, no MCP SDK.

It speaks newline-delimited JSON-RPC on stdin and stdout in the 2025-11-25
dialect (initialize, tools/list, tools/call) and has two tools: echo, and
count, which sends a progress notification per step. Every result carries
the number of tools/call requests the process has run so far.

    python -m aiomoqt.examples.mcp_stdio_server

aiomoqt-mcp-bridge puts it on MoQT unchanged; mcp_example drives it.
"""
import argparse
import asyncio
import json
import sys

VERSION = "2025-11-25"
TOOLS = [
    {"name": "echo", "description": "Return the text.",
     "inputSchema": {"type": "object",
                     "properties": {"text": {"type": "string"}}}},
    {"name": "count",
     "description": "Count to `to`, `delay` seconds a step, with progress.",
     "inputSchema": {"type": "object",
                     "properties": {"to": {"type": "integer"},
                                    "delay": {"type": "number"},
                                    "label": {"type": "string"}}}},
]

out = sys.stdout.buffer
running = {}
calls = 0


def send(msg):
    out.write(json.dumps(dict(msg, jsonrpc="2.0")).encode() + b"\n")
    out.flush()


def result(rid, text, call):
    send({"id": rid, "result": {"content": [{"type": "text", "text": text}],
                                "structuredContent": {"call": call}}})


async def tool(msg, call):
    rid, params = msg["id"], msg.get("params") or {}
    args = params.get("arguments") or {}
    token = (params.get("_meta") or {}).get("progressToken")
    if params.get("name") == "echo":
        result(rid, str(args.get("text", "")), call)
    elif params.get("name") == "count":
        to, label = int(args.get("to", 3)), args.get("label", "count")
        for i in range(1, to + 1):
            await asyncio.sleep(float(args.get("delay", 0.2)))
            if token is not None:
                send({"method": "notifications/progress", "params": {
                    "progressToken": token, "progress": i, "total": to,
                    "message": f"{label} {i}/{to}"}})
        result(rid, f"{label} counted to {to}", call)
    else:
        send({"id": rid, "error": {"code": -32602,
                                   "message": "unknown tool"}})


def handle(msg):
    global calls
    method, rid = msg.get("method"), msg.get("id")
    if method == "notifications/cancelled":
        task = running.pop((msg.get("params") or {}).get("requestId"), None)
        if task is not None:
            task.cancel()
    elif method is None or rid is None:
        return
    elif method == "initialize":
        send({"id": rid, "result": {
            "protocolVersion": VERSION, "capabilities": {"tools": {}},
            "serverInfo": {"name": "aiomoqt-demo", "version": "1"}}})
    elif method == "ping":
        send({"id": rid, "result": {}})
    elif method == "tools/list":
        send({"id": rid, "result": {"tools": TOOLS}})
    elif method == "tools/call":
        calls += 1
        task = asyncio.ensure_future(tool(msg, calls))
        running[rid] = task
        task.add_done_callback(lambda _t: running.pop(rid, None))
    else:
        send({"id": rid, "error": {"code": -32601,
                                   "message": f"no method {method}"}})


async def main():
    reader = asyncio.StreamReader()
    await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    while line := await reader.readline():
        try:
            msg = json.loads(line)
        except ValueError:
            send({"id": None, "error": {"code": -32700,
                                        "message": "Parse error"}})
            continue
        if isinstance(msg, dict):
            handle(msg)


if __name__ == "__main__":
    argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter).parse_args()
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
