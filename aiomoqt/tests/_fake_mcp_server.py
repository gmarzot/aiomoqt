"""A stdio MCP server for the bridge tests, stdlib only.

Tools: echo (returns its text and the request id it saw) and slow (sends
`steps` progress notifications, then the progress token it saw). With
--legacy it speaks 2025-11-25: initialize instead of server/discover, and
a third tool, sample, that asks the client for sampling/createMessage and
returns the error code it got back.
"""
import asyncio
import json
import sys

LEGACY = "--legacy" in sys.argv
TOOLS = [{"name": "echo", "inputSchema": {"type": "object"}},
         {"name": "slow", "inputSchema": {"type": "object"}}]
if LEGACY:
    TOOLS.append({"name": "sample", "inputSchema": {"type": "object"}})
CAPS = {"tools": {"listChanged": True}}
INFO = {"name": "fake", "version": "1"}

out = sys.stdout.buffer
running = {}
waiting = {}


def send(msg):
    out.write(json.dumps(msg).encode() + b"\n")
    out.flush()


def text(rid, s, **extra):
    send({"jsonrpc": "2.0", "id": rid, "result": {
        "content": [{"type": "text", "text": s}], **extra}})


async def call(msg):
    rid, params = msg["id"], msg.get("params") or {}
    args = params.get("arguments") or {}
    name = params.get("name")
    token = (params.get("_meta") or {}).get("progressToken")
    try:
        if name == "echo":
            text(rid, args.get("text", ""), structuredContent={"seen_id": rid})
        elif name == "slow":
            for i in range(args.get("steps", 3)):
                await asyncio.sleep(args.get("delay", 0.05))
                send({"jsonrpc": "2.0", "method": "notifications/progress",
                      "params": {"progressToken": token, "progress": i + 1}})
            text(rid, "slow", structuredContent={"seen_token": token,
                                                 "seen_id": rid})
        elif name == "sample":
            fut = asyncio.get_running_loop().create_future()
            waiting["s1"] = fut
            send({"jsonrpc": "2.0", "id": "s1",
                  "method": "sampling/createMessage", "params": {}})
            reply = await fut
            text(rid, str((reply.get("error") or {}).get("code")))
        else:
            send({"jsonrpc": "2.0", "id": rid,
                  "error": {"code": -32602, "message": "unknown tool"}})
    except asyncio.CancelledError:
        pass


def handle(msg):
    method, rid = msg.get("method"), msg.get("id")
    if method is None:
        fut = waiting.pop(rid, None)
        if fut is not None:
            fut.set_result(msg)
        return
    if method == "notifications/cancelled":
        task = running.pop((msg.get("params") or {}).get("requestId"), None)
        if task is not None:
            task.cancel()
        return
    if rid is None:
        return
    if method == "server/discover" and not LEGACY:
        send({"jsonrpc": "2.0", "id": rid, "result": {
            "supportedVersions": ["2026-07-28"], "capabilities": CAPS,
            "_meta": {"io.modelcontextprotocol/serverInfo": INFO}}})
    elif method == "initialize" and LEGACY:
        send({"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": "2025-11-25", "capabilities": CAPS,
            "serverInfo": INFO}})
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}})
    elif method == "tools/call":
        task = asyncio.ensure_future(call(msg))
        running[rid] = task
        task.add_done_callback(lambda _t: running.pop(rid, None))
    else:
        send({"jsonrpc": "2.0", "id": rid,
              "error": {"code": -32601, "message": f"no {method}"}})


async def main():
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    await loop.connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    while True:
        line = await reader.readline()
        if not line:
            return
        handle(json.loads(line))


asyncio.run(main())
