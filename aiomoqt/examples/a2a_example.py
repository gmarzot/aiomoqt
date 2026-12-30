#!/usr/bin/env python3
"""Two A2A agents over MoQT, and a late joiner (alpha, experimental).

A worker agent serves SendStreamingMessage by streaming a task's progress;
a client agent sends it one and prints the stream; a watcher joins late,
subscribes to the task's track with a fill and gets the Task as it stands,
then the rest. The A2A binding is draft-nandakumar-agentproto-pace §8.5
(-02 is current; the sections used here are unchanged from -01); no other
A2A-over-MoQT implementation exists to interoperate with.

    python -m aiomoqt.examples.a2a_example            # in-process relay, WT
    python -m aiomoqt.examples.a2a_example -Q -p 4455 # in-process, raw QUIC
    python -m aiomoqt.examples.a2a_example moqt://relay.example:4443 -k

A relay of your own should keep task tracks flowing, so it holds their
state for GetTask and late joiners: aiomoqt-relay --active-tracks
'pace/dialogs/*/*/a2a/task'.
"""
import asyncio
import contextlib
import logging

from aiomoqt.agent.a2a import COMPLETED, WORKING, A2aAgent
from aiomoqt.client import MOQTClient
from aiomoqt.types import parse_draft_spec
from aiomoqt.utils import cli
from aiomoqt.utils.url import parse_relay_url

DIALOG = "demo-dialog"
TASK_TRACKS = "pace/dialogs/*/*/a2a/task"
DRAFTS = [22, 20]


def parse_args(argv=None):
    p = cli.make_parser("Two A2A agents and a late joiner over MoQT "
                        "(PACE §8.5 A2A binding, -01 and -02; alpha).")
    cli.add_optional_endpoint(p)
    cli.add_listener(p, port=4455)
    p.add_argument('--chunks', type=int, default=6,
                   help='Artifact chunks the worker streams (default: 6)')
    p.add_argument('--delay', type=float, default=0.5, metavar='SECONDS',
                   help='Seconds between chunks (default: 0.5)')
    p.add_argument('-t', '--duration', type=int, default=0, metavar='SECONDS',
                   help='Give up after this many seconds; 0 (default): '
                        'no limit')
    p.add_argument('-d', '--debug', action='store_true',
                   help='Verbose logging')
    p.add_argument('--draft', type=parse_draft_spec, default=None,
                   help='MoQT draft, 20 or 22, or a comma list offered in '
                        'order (default: 22,20)')
    p.add_argument('-k', '--insecure', action='store_true',
                   help='Accept any server certificate (self-signed relays)')
    cli.add_help(p)
    args = p.parse_args(argv)
    cli.check_url_vs_listener(p, args)
    return args


def worker(chunks, interval):
    async def handle(request, ctx):
        task = await ctx.create_task()
        task.update(WORKING)
        for i in range(chunks):
            await asyncio.sleep(interval)
            task.add_artifact({"artifactId": "report",
                               "parts": [{"text": f"part {i + 1}/{chunks}"}]},
                              append=i > 0, last_chunk=i == chunks - 1)
        task.update(COMPLETED)
    return handle


def describe(event):
    kind, body = next(iter(event.items()))
    if kind == "task":
        parts = [p["text"] for a in body.get("artifacts", [])
                 for p in a.get("parts", [])]
        return f"Task {body['status']['state']} with {len(parts)} part(s)"
    if kind == "statusUpdate":
        return f"status {body['status']['state']}"
    return f"artifact {body['artifact']['parts'][0]['text']}"


@contextlib.asynccontextmanager
async def embedded_relay(args):
    """An in-process aiomoqt-relay that keeps task tracks flowing."""
    from aiomoqt.tools import moq_interop_relay as relay
    from aiomoqt.utils.certs import ensure_self_signed
    cert, key = ensure_self_signed()
    serve_quic, _ = cli.resolve_listener(args)
    relay._active_rules = [relay._active_rule(TASK_TRACKS)]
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
        dest = parse_relay_url(url)

        async def session():
            client = MOQTClient(dest.host, dest.port, path=dest.path or "",
                                use_quic=dest.use_quic, verify_tls=verify,
                                supported_drafts=args.draft or DRAFTS)
            s = await stack.enter_async_context(client.connect())
            await s.client_session_init()
            return s

        print(f"relay {url}, dialog {DIALOG}")
        serving = A2aAgent(await session(), DIALOG, "worker",
                           handler=worker(args.chunks, args.delay))
        await serving.start()
        client = A2aAgent(await session(), DIALOG, "client")
        await client.start()
        task_id = asyncio.get_running_loop().create_future()

        async def stream():
            message = {"message": {"role": "ROLE_USER", "messageId": "m1",
                                   "parts": [{"text": "write the report"}]}}
            async for resp in client.send_streaming_message(message):
                event = resp["result"]
                if "task" in event and not task_id.done():
                    task_id.set_result(event["task"]["id"])
                print(f"  client  <- {describe(event)}")
            print("  client  stream ended (PUBLISH_DONE)")

        async def late_joiner():
            tid = await task_id
            await asyncio.sleep(args.delay * args.chunks / 2)
            watcher = A2aAgent(await session(), DIALOG, "watcher")
            await watcher.start()
            print("  watcher joins: SUBSCRIBE to the task track with a fill")
            async for event in watcher.subscribe_to_task("worker", tid):
                print(f"  watcher <- {describe(event)}")
            task = await watcher.get_task("worker", tid)
            print(f"  watcher GetTask (FETCH): {describe({'task': task})}")

        await asyncio.gather(stream(), late_joiner())


async def main(argv=None):
    args = parse_args(argv)
    cli.apply_logging(args, default=logging.WARNING)
    await asyncio.wait_for(demo(args), args.duration or None)


if __name__ == "__main__":
    try:
        cli.run(main())
    except KeyboardInterrupt:
        pass
