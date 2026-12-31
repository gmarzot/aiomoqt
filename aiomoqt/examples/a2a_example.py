#!/usr/bin/env python3
"""Two A2A agents over MoQT, and a late joiner (alpha, experimental).

A worker agent serves SendStreamingMessage by streaming a task's progress.
A client agent sends it two: one it lets complete, one it cancels
(CancelTask) part way. A watcher follows both tasks: it subscribes to each
task's track with a fill and gets the Task as it stands, then the rest,
then reads the final Task (GetTask, a FETCH). The A2A binding is
draft-nandakumar-agentproto-pace §8.5 (-02 is current; the sections used
here are unchanged from -01); no other A2A-over-MoQT implementation exists
to interoperate with.

    python -m aiomoqt.examples.a2a_example            # in-process relay, WT
    python -m aiomoqt.examples.a2a_example -Q -p 4455 # in-process, raw QUIC
    python -m aiomoqt.examples.a2a_example moqt://relay.example:4443 -k

One role per terminal, through a relay of your own (https://localhost:4443
without --quic):

    aiomoqt-relay --quic --port 4443 --cert certs/cert.pem \\
        --key certs/key.pem --active-tracks 'pace/dialogs/*/*/a2a/task'
    python -m aiomoqt.examples.a2a_example moqt://localhost:4443 -k --role worker
    python -m aiomoqt.examples.a2a_example moqt://localhost:4443 -k --role watcher
    python -m aiomoqt.examples.a2a_example moqt://localhost:4443 -k --role client

The watcher may start before, during or after the client's run, while the
worker is up. --active-tracks keeps task tracks flowing, so the relay holds
their state for GetTask and for a watcher that joins late. The worker runs
until Ctrl-C and serves each task id once: restart it, or give the client
and the watcher another --task-id. A role exits non-zero if it did not see
both tasks end as expected.
"""
import asyncio
import contextlib
import logging
import sys

from aiomoqt.agent.a2a import (
    CANCELED, COMPLETED, WORKING, A2aAgent, A2aError,
)
from aiomoqt.client import MOQTClient
from aiomoqt.types import parse_draft_spec
from aiomoqt.utils import cli
from aiomoqt.utils.url import parse_relay_url

DIALOG = "demo-dialog"
TASK_TRACKS = "pace/dialogs/*/*/a2a/task"
DRAFTS = [22, 20]
ROLES = ("worker", "client", "watcher")
# The cancelled task runs LONG_FACTOR times the chunks; the client cancels
# it after CANCEL_AFTER of them.
LONG_FACTOR = 10
CANCEL_AFTER = 2


def parse_args(argv=None):
    p = cli.make_parser("Two A2A agents and a late joiner over MoQT "
                        "(PACE §8.5 A2A binding, -01 and -02; alpha).")
    cli.add_optional_endpoint(p)
    cli.add_listener(p, port=4455)
    p.add_argument('--role', choices=ROLES, default=None,
                   help='Run one role against the relay at URL, one per '
                        'terminal (default: all three, in this process)')
    p.add_argument('--task-id', default='demo-task', metavar='ID',
                   help='Task id prefix the client asks for and the watcher '
                        'follows: ID-1 completes, ID-2 is cancelled '
                        '(default: demo-task)')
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
    if args.role and args.url is None:
        p.error('--role needs the URL of a relay the other roles dial too')
    return args


def task_ids(args):
    return f"{args.task_id}-1", f"{args.task_id}-2"


def worker(interval, ended):
    """The serving handler. The request's metadata names the task id and
    its chunk count; `ended` collects (task id, final state)."""
    async def handle(request, ctx):
        meta = request["params"].get("metadata") or {}
        tid, chunks = meta.get("taskId"), int(meta.get("chunks", 1))
        if tid in ctx.agent.tasks:
            return {"message": {
                "role": "ROLE_AGENT", "messageId": f"refused-{tid}",
                "parts": [{"text": f"task {tid} already ran"}]}}
        task = await ctx.create_task(task_id=tid)
        print(f"  worker  <- {request['method']}: task {task.id}, "
              f"{chunks} chunk(s)")
        task.update(WORKING)
        try:
            for i in range(chunks):
                await asyncio.sleep(interval)
                task.add_artifact(
                    {"artifactId": "report",
                     "parts": [{"text": f"part {i + 1}/{chunks}"}]},
                    append=i > 0, last_chunk=i == chunks - 1)
        except asyncio.CancelledError:
            print(f"  worker  task {task.id} cancelled")
            ended.append((task.id, CANCELED))
            raise
        task.update(COMPLETED)
        print(f"  worker  task {task.id} completed")
        ended.append((task.id, COMPLETED))
    return handle


def describe(event):
    kind, body = next(iter(event.items()))
    if kind == "task":
        parts = [p["text"] for a in body.get("artifacts", [])
                 for p in a.get("parts", [])]
        return f"Task {body['status']['state']} with {len(parts)} part(s)"
    if kind == "statusUpdate":
        return f"status {body['status']['state']}"
    if kind == "message":
        return f"message {body['parts'][0]['text']}"
    return f"artifact {body['artifact']['parts'][0]['text']}"


def state_of(event):
    body = event.get("task") or event.get("statusUpdate") or {}
    return body.get("status", {}).get("state")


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


async def run_worker(session, args, ready=None):
    """Serve until cancelled. True if a task ran to its end."""
    ended = []
    agent = A2aAgent(await session(), DIALOG, "worker",
                     handler=worker(args.delay, ended))
    await agent.start()
    print("  worker  serving")
    if ready is not None:
        ready.set()
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        pass
    return bool(ended)


async def run_client(session, args):
    """Both acts. True if the first task completed and the second was
    cancelled."""
    client = A2aAgent(await session(), DIALOG, "client")
    await client.start()
    done_id, cancel_id = task_ids(args)

    async def stream(tid, chunks, text, cancel_after=None):
        message = {"message": {"role": "ROLE_USER", "messageId": f"m-{tid}",
                               "parts": [{"text": text}]},
                   "metadata": {"taskId": tid, "chunks": chunks}}
        last, artifacts, cancel = None, 0, None
        async for resp in client.send_streaming_message(message):
            event = resp["result"]
            last = state_of(event) or last
            print(f"  client  <- {describe(event)}")
            artifacts += "artifactUpdate" in event
            if cancel is None and artifacts == cancel_after:
                print(f"  client  -> CancelTask {tid}")
                cancel = asyncio.ensure_future(client.cancel_task(tid))
        print("  client  stream ended (PUBLISH_DONE)")
        if cancel is not None:
            resp = await cancel
            answer = (resp["result"]["status"]["state"] if "result" in resp
                      else resp["error"]["message"])
            print(f"  client  CancelTask answered: {answer}")
        return last

    completed = await stream(done_id, args.chunks, "write the report")
    cancelled = await stream(cancel_id, args.chunks * LONG_FACTOR,
                             "write the long report", CANCEL_AFTER)
    return completed == COMPLETED and cancelled == CANCELED


async def run_watcher(session, args):
    """Follow both tasks. True if it saw the first complete and the second
    cancelled."""
    watcher = A2aAgent(await session(), DIALOG, "watcher")
    await watcher.start()
    seen = []
    for tid in task_ids(args):
        print(f"  watcher joins {tid}: SUBSCRIBE to the task track with a "
              "fill")
        last = None
        async for event in watcher.subscribe_to_task("worker", tid):
            last = state_of(event) or last
            print(f"  watcher <- {describe(event)}")
        task = await watcher.get_task("worker", tid)
        print(f"  watcher GetTask (FETCH): {describe({'task': task})}")
        seen.append(last)
    return seen == [COMPLETED, CANCELED]


async def demo(args):
    """Run the chosen role, or all three. True if each saw what it should."""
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
        if args.role == "worker":
            return await run_worker(session, args)
        if args.role == "client":
            return await run_client(session, args)
        if args.role == "watcher":
            return await run_watcher(session, args)

        ready = asyncio.Event()
        serving = asyncio.ensure_future(run_worker(session, args, ready))
        await ready.wait()

        async def late_joiner():
            await asyncio.sleep(args.delay * args.chunks / 2)
            return await run_watcher(session, args)

        try:
            results = await asyncio.gather(run_client(session, args),
                                           late_joiner())
        finally:
            serving.cancel()
        return all(results) and await serving


async def main(argv=None):
    args = parse_args(argv)
    cli.apply_logging(args, default=logging.WARNING)
    try:
        ok = await asyncio.wait_for(demo(args), args.duration or None)
    except (A2aError, TimeoutError) as exc:
        print(f"gave up: {str(exc) or 'timed out'}", file=sys.stderr)
        ok = False
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        sys.exit(cli.run(main(), sigterm=True))
    except KeyboardInterrupt:
        pass
