#!/usr/bin/env python3
"""An unmodified stdio MCP server, two hosts, one relay (experimental).

mcp_stdio_server knows nothing of MoQT; aiomoqt-mcp-bridge serves it through
a relay and aiomoqt-mcp-connect gives it to stdio hosts. Three acts:

  1. a client calls a tool before any server exists; the bridge starts and
     the waiting request is answered;
  2. two stdio hosts, each behind its own aiomoqt-mcp-connect and key file,
     send JSON-RPC id 1 with the same progress token; each gets only its own
     progress and result;
  3. a client drops its session mid-call, reconnects and asks for what
     it missed with a fill; the server ran the call once.

    python -m aiomoqt.examples.mcp_example            # in-process relay, WT
    python -m aiomoqt.examples.mcp_example -Q -p 4456 # in-process, raw QUIC

With a URL it uses that relay and a bridge you start (before it, or within
30 s after it to watch act 1 wait):

    aiomoqt-relay --port 4443 --cert certs/cert.pem --key certs/key.pem
    aiomoqt-mcp-bridge https://localhost:4443 -k --server-id demo -- \\
        python -m aiomoqt.examples.mcp_stdio_server
    python -m aiomoqt.examples.mcp_example https://localhost:4443 -k

Exits 1 unless every act produced what it should.
"""
import asyncio
import contextlib
import json
import logging
import os
import sys
import tempfile

from aiomoqt.agent.mcp import McpMoqtClient
from aiomoqt.client import MOQTClient
from aiomoqt.types import parse_draft_spec
from aiomoqt.utils import cli
from aiomoqt.utils.url import parse_relay_url

DRAFTS = [22, 20]
STEP_TIMEOUT = 60


def parse_args(argv=None):
    p = cli.make_parser("A stdio MCP server, two hosts and one relay: MCP "
                        "over MoQT through the stdio bridges (experimental).")
    cli.add_optional_endpoint(p)
    cli.add_listener(p, port=4456)
    p.add_argument('--server-id', default='demo',
                   help='MCP server ID the bridge serves (default: demo)')
    p.add_argument('--steps', type=int, default=5,
                   help='Steps the count tool takes (default: 5)')
    p.add_argument('--delay', type=float, default=0.3, metavar='SECONDS',
                   help='Seconds between steps (default: 0.3)')
    p.add_argument('-t', '--duration', type=int, default=0, metavar='SECONDS',
                   help='Give up after this many seconds; 0 (default): '
                        'no limit')
    p.add_argument('-d', '--debug', action='store_true',
                   help='Verbose logging, and the bridges\' stderr')
    p.add_argument('--draft', type=parse_draft_spec, default=None,
                   help='MoQT draft, 20 or 22, or a comma list offered in '
                        'order (default: 22,20)')
    p.add_argument('-k', '--insecure', action='store_true',
                   help='Accept any server certificate (self-signed relays)')
    cli.add_help(p)
    args = p.parse_args(argv)
    cli.check_url_vs_listener(p, args)
    return args


def tool_call(rid, name, token=None, **arguments):
    params = {"name": name, "arguments": arguments}
    if token is not None:
        params["_meta"] = {"progressToken": token}
    return {"jsonrpc": "2.0", "id": rid, "method": "tools/call",
            "params": params}


def text_of(resp):
    return resp["result"]["content"][0]["text"]


def call_no(resp):
    """Which of the server's tools/call requests this one was."""
    return resp["result"]["structuredContent"]["call"]


class Demo:
    def __init__(self, args, url, verify, stack):
        self.args, self.url, self.verify, self.stack = args, url, verify, stack
        self.dest = parse_relay_url(url)
        self.embedded = args.url is None
        self.failed = []

    def check(self, ok, what):
        if not ok:
            self.failed.append(what)
            print(f"  FAILED: {what}")

    async def session(self, stack=None):
        client = MOQTClient(self.dest.host, self.dest.port,
                            path=self.dest.path or "",
                            use_quic=self.dest.use_quic,
                            verify_tls=self.verify,
                            supported_drafts=self.args.draft or DRAFTS)
        s = await (stack or self.stack).enter_async_context(client.connect())
        await s.client_session_init()
        return s

    async def spawn(self, module, *argv, stdio=False):
        """`python -m module URL --server-id ID ...`, ended with the demo."""
        a = self.args
        cmd = [sys.executable, "-m", module, self.url,
               "--server-id", a.server_id]
        cmd += [] if self.verify else ["-k"]
        cmd += ["-d"] if a.debug else []
        if a.draft:
            drafts = a.draft if isinstance(a.draft, list) else [a.draft]
            cmd += ["--draft", ",".join(map(str, drafts))]
        pipe = asyncio.subprocess.PIPE if stdio else asyncio.subprocess.DEVNULL
        proc = await asyncio.create_subprocess_exec(
            *cmd, *argv, stdin=pipe, stdout=pipe,
            stderr=None if a.debug else asyncio.subprocess.DEVNULL)

        async def end():
            if proc.returncode is None:
                proc.terminate()
                await proc.wait()
        self.stack.push_async_callback(end)
        return proc

    async def act1(self):
        print("act 1: a request sent before the server exists")
        client = McpMoqtClient(await self.session(), self.args.server_id)
        started = asyncio.ensure_future(client.start())
        call = asyncio.ensure_future(client.call(
            tool_call(1, "echo", text="sent before the server started")))
        await asyncio.sleep(0.5)
        waited = not call.done()
        if waited:
            print("  client  -> tools/call echo: no server yet, the request "
                  "waits")
        if self.embedded:
            self.check(waited, "act 1: the request did not wait")
            await self.spawn("aiomoqt.agent.mcp.bridge", "--", sys.executable,
                             "-m", "aiomoqt.examples.mcp_stdio_server")
            print("  bridge  starts: aiomoqt-mcp-bridge -- "
                  "python -m aiomoqt.examples.mcp_stdio_server")
        elif waited:
            print("  waiting for aiomoqt-mcp-bridge --server-id "
                  f"{self.args.server_id}")
        else:
            print("  the bridge was already serving; start this example "
                  "first to watch the request wait")
        resp = await call
        await started
        print(f"  client  <- result {text_of(resp)!r}")
        tools = [t["name"] for t in client.catalog["tools"]]
        print(f"  client  catalog: tools {', '.join(tools)}")
        self.check(text_of(resp) == "sent before the server started",
                   "act 1: echo result")
        self.check(tools == ["echo", "count"], "act 1: catalog tools")

    async def act2(self, keys):
        steps = self.args.steps
        print("act 2: two stdio hosts, both JSON-RPC id 1, progress token "
              "'tok'")
        hosts = {}
        for name in "AB":
            hosts[name] = await self.spawn(
                "aiomoqt.agent.mcp.connect", "--key-file",
                os.path.join(keys, f"host-{name}.key"), stdio=True)
        order, got = [], {name: [] for name in hosts}

        async def rpc(proc, msg):
            proc.stdin.write(json.dumps(msg).encode() + b"\n")
            await proc.stdin.drain()

        async def reply(proc):
            line = await asyncio.wait_for(proc.stdout.readline(), STEP_TIMEOUT)
            if not line:
                raise RuntimeError("aiomoqt-mcp-connect closed its stdout")
            return json.loads(line)

        async def initialize(proc):
            await rpc(proc, {"jsonrpc": "2.0", "id": 0, "method": "initialize",
                             "params": {"protocolVersion": "2025-11-25",
                                        "capabilities": {},
                                        "clientInfo": {"name": "demo-host",
                                                       "version": "1"}}})
            info = (await reply(proc))["result"]["serverInfo"]
            await rpc(proc, {"jsonrpc": "2.0",
                             "method": "notifications/initialized"})
            return info["name"]

        async def run(name, proc):
            await rpc(proc, tool_call(1, "count", token="tok", to=steps,
                                      delay=self.args.delay, label=name))
            while True:
                msg = await reply(proc)
                if "id" in msg:
                    print(f"  host {name}  <- id {msg['id']} result "
                          f"{text_of(msg)!r}")
                    return text_of(msg)
                params = msg["params"]
                order.append(name)
                got[name].append((params["progressToken"],
                                  params["message"]))
                print(f"  host {name}  <- progress {params['message']!r}")

        names = await asyncio.gather(*map(initialize, hosts.values()))
        print(f"  hosts A and B initialized against server {names[0]!r}")
        results = await asyncio.gather(*(run(n, p) for n, p in hosts.items()))
        for name, result in zip(hosts, results):
            self.check(result == f"{name} counted to {steps}",
                       f"act 2: host {name} result")
            self.check(got[name] == [("tok", f"{name} {i}/{steps}")
                                     for i in range(1, steps + 1)],
                       f"act 2: host {name} progress")
        self.check(order not in (sorted(order), sorted(order, reverse=True)),
                   "act 2: progress did not interleave")
        print(f"  {len(order)} progress notifications, interleaved, none "
              f"delivered to the other host")

    async def act3(self):
        steps, drop_at = self.args.steps * 2, 3
        print("act 3: a client drops its session mid-call and reconnects")
        first = contextlib.AsyncExitStack()
        client = McpMoqtClient(await self.session(first), self.args.server_id,
                               key=os.urandom(32))
        await client.start()
        before = call_no(await client.call(tool_call(1, "echo", text="a")))
        progress = []

        def on_progress(msg):
            progress.append(msg["params"]["progress"])
            print(f"  client  <- progress {msg['params']['message']!r}")

        call = asyncio.ensure_future(client.call(
            tool_call(2, "count", token="p", to=steps, delay=self.args.delay,
                      label="count"), on_notification=on_progress))
        while len(progress) < drop_at and not call.done():
            await asyncio.sleep(0.02)
        await first.aclose()
        seen = len(progress)
        print(f"  client  session closed after {seen} of {steps}")
        await asyncio.sleep(self.args.delay * 3)
        self.check(len(progress) == seen and not call.done(),
                   "act 3: the call went on without a session")
        await client.reconnect(await self.session())
        print("  client  reconnected: asks for what it missed with a fill")
        resp = await call
        print(f"  client  <- result {text_of(resp)!r}")
        after = call_no(await client.call(tool_call(3, "echo", text="b")))
        self.check(text_of(resp) == f"count counted to {steps}",
                   "act 3: count result")
        self.check(progress == list(range(1, steps + 1)),
                   f"act 3: progress {progress}")
        ran = after - before - 1
        self.check(ran == 1 and call_no(resp) == before + 1,
                   f"act 3: the server ran the call {ran} times")
        print(f"  {len(progress)} progress notifications in order; the "
              f"server ran the call {ran} time(s)")


@contextlib.asynccontextmanager
async def embedded_relay(args):
    """An in-process aiomoqt-relay."""
    from aiomoqt.tools import moq_interop_relay as relay
    from aiomoqt.utils.certs import ensure_self_signed
    cert, key = ensure_self_signed()
    serve_quic, _ = cli.resolve_listener(args)
    server = relay._build_server(args.bind or "localhost", args.port, cert,
                                 key, use_quic=serve_quic,
                                 draft=args.draft or DRAFTS)
    handle = await server.serve()
    scheme = "moqt" if serve_quic else "https"
    try:
        yield f"{scheme}://localhost:{args.port}", False
    finally:
        handle.close()


async def demo(args):
    relay_cm = (embedded_relay(args) if args.url is None
                else contextlib.nullcontext((args.url, not args.insecure)))
    async with relay_cm as (url, verify), contextlib.AsyncExitStack() as stack:
        keys = stack.enter_context(tempfile.TemporaryDirectory())
        run = Demo(args, url, verify, stack)
        print(f"relay {url}, MCP server ID {args.server_id}")
        await run.act1()
        await run.act2(keys)
        await run.act3()
        return run.failed


async def main(argv=None):
    args = parse_args(argv)
    cli.apply_logging(args, default=logging.WARNING)
    failed = await asyncio.wait_for(demo(args), args.duration or None)
    if failed:
        raise SystemExit(f"{len(failed)} check(s) failed: "
                         + "; ".join(failed))
    print("all three acts passed")


if __name__ == "__main__":
    try:
        cli.run(main())
    except KeyboardInterrupt:
        pass
