"""A2A over MoQT (draft-nandakumar-agentproto-pace §8.5, -01 and -02) through the
in-process relay: one agent streams a task's progress to another, a late
joiner subscribes to the task track with a fill and gets the current Task
then the rest; SendMessage, GetTask by FETCH and CancelTask; each track's
priorities in its PACE tier; the dialog reference in message metadata
(§8.1); request and response tracks the relay answers with
PUBLISH_SKIPPED. Raw QUIC and WebTransport, drafts 20 and 22.
The relay keeps task tracks flowing with --active-tracks, so it holds their
state with no subscriber. The shipped example runs as a process: all in
one, and one role each against an aiomoqt-relay process."""
import asyncio
import contextlib
import re
import subprocess
import sys
from types import SimpleNamespace

import pytest

from aiomoqt.agent.a2a import (
    CANCELED, COMPLETED, WORKING, A2aAgent, A2aError, A2aTrack,
    a2a_namespace, parse,
)
from aiomoqt.agent.a2a.agent import DIALOG_CONTEXT, DONE_GRACE_S
from aiomoqt.agent.a2a.names import REQUEST, RESPONSE, TASK
from aiomoqt.agent.mcp import McpError
from aiomoqt.agent.mcp.pairs import PairTrack
from aiomoqt.messages import LocationFilter, PublishBlocked
from aiomoqt.tools import moq_interop_relay as relay

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._mcp import cases, port, until, via_relay
from aiomoqt.tests._procs import (
    ENV, REPO, free_udp_port, spawn, stop, wait_for,
)

pytestmark = requires_certs

_BASE = 37700
_DIALOG = "dialog-1"
TASK_TRACKS = "pace/dialogs/*/*/a2a/task"


@contextlib.asynccontextmanager
async def _relay(port_, use_quic, draft):
    held = relay._active_rules
    relay._active_rules = [relay._active_rule(TASK_TRACKS)]
    try:
        async with via_relay(port_, use_quic, draft) as connect:
            yield connect
    finally:
        relay._active_rules = held


class Worker:
    """Streams `chunks` artifact chunks `delay` apart, then completes;
    answers a plain SendMessage with a message."""

    def __init__(self, chunks=5, delay=0.1):
        self.chunks, self.delay = chunks, delay
        self.task_ids = []
        self.cancelled = []

    async def __call__(self, request, ctx):
        params = request["params"]
        text = params["message"]["parts"][0]["text"]
        if text == "hello":
            return {"message": {"role": "ROLE_AGENT", "messageId": "m1",
                                "parts": [{"text": "hi"}]}}
        task = await ctx.create_task()
        self.task_ids.append(task.id)
        task.update(WORKING)
        try:
            for i in range(self.chunks):
                await asyncio.sleep(self.delay)
                task.add_artifact({"artifactId": "a1", "parts": [
                    {"text": f"chunk{i}"}]}, append=i > 0,
                    last_chunk=i == self.chunks - 1)
        except asyncio.CancelledError:
            self.cancelled.append(task.id)
            raise
        task.update(COMPLETED)


def _ask(text):
    return {"message": {"role": "ROLE_USER", "messageId": "u1",
                        "parts": [{"text": text}]}}


def _kind(event):
    return next(iter(event))


async def _agents(connect, worker):
    serving = A2aAgent(await connect(), _DIALOG, "worker", handler=worker)
    await serving.start()
    client = A2aAgent(await connect(), _DIALOG, "client")
    await client.start()
    return serving, client


@cases()
async def test_streamed_task_and_a_late_joiner(draft, use_quic):
    worker = Worker()
    async with _relay(port(_BASE, 0, draft, use_quic), use_quic,
                      draft) as connect:
        serving, client = await _agents(connect, worker)
        events, late = [], []

        async def stream():
            async for resp in client.send_streaming_message(_ask("go")):
                events.append(resp["result"])

        async def join():
            assert await until(lambda: sum(
                _kind(e) == "artifactUpdate" for e in events) >= 2)
            watcher = A2aAgent(await connect(), _DIALOG, "watcher")
            await watcher.start()
            async for event in watcher.subscribe_to_task(
                    "worker", worker.task_ids[0]):
                late.append(event)

        await asyncio.wait_for(asyncio.gather(stream(), join()), 20)
        # The stream: the Task, WORKING, every chunk, COMPLETED, then the
        # response track's PUBLISH_DONE ended it.
        assert [_kind(e) for e in events] == (
            ["task", "statusUpdate"] + ["artifactUpdate"] * 5
            + ["statusUpdate"])
        assert events[-1]["statusUpdate"]["status"]["state"] == COMPLETED
        assert [e["artifactUpdate"]["artifact"]["parts"][0]["text"]
                for e in events[2:7]] == [f"chunk{i}" for i in range(5)]
        # The late joiner: the Task as it stood, then only what followed.
        first = late[0]["task"]
        assert first["status"]["state"] == WORKING
        held = len(first["artifacts"][0]["parts"])
        assert held >= 2
        after = [e["artifactUpdate"]["artifact"]["parts"][0]["text"]
                 for e in late[1:] if _kind(e) == "artifactUpdate"]
        assert after == [f"chunk{i}" for i in range(held, 5)]
        assert late[-1]["statusUpdate"]["status"]["state"] == COMPLETED
        # GetTask: FETCH of the task track's latest group.
        task = await client.get_task("worker", worker.task_ids[0])
        assert task["status"]["state"] == COMPLETED
        assert [p["text"] for p in task["artifacts"][0]["parts"]] == [
            f"chunk{i}" for i in range(5)]
        assert not client._exchanges


@cases()
async def test_a_join_between_a_task_and_its_event_repeats_nothing(
        draft, use_quic, monkeypatch):
    """Each update is the whole Task, then its event, here 80 ms behind: a
    viewer whose subscription starts between the two gets the update in
    the Task only."""
    real_produce = PairTrack.produce

    async def produce(self, out):
        write = out.write

        async def late(group, object_id, payload, **kw):
            if self.namespace[-1] == TASK and object_id == 1:
                await asyncio.sleep(0.08)
            await write(group, object_id, payload, **kw)
        await real_produce(self, SimpleNamespace(write=late))
    monkeypatch.setattr(PairTrack, "produce", produce)
    worker = Worker(chunks=8, delay=0.15)
    async with _relay(port(_BASE, 40, draft, use_quic), use_quic,
                      draft) as connect:
        serving, client = await _agents(connect, worker)
        events, late = [], [[] for _ in range(5)]

        async def stream():
            async for resp in client.send_streaming_message(_ask("go")):
                events.append(resp)

        async def join(k):
            watcher = A2aAgent(await connect(), _DIALOG, f"watcher{k}")
            await watcher.start()
            assert await until(lambda: len(events) >= 4)
            await asyncio.sleep(k * 0.03)
            async for event in watcher.subscribe_to_task(
                    "worker", worker.task_ids[0]):
                late[k].append(event)
        await asyncio.wait_for(
            asyncio.gather(stream(), *(join(k) for k in range(5))), 30)
    for k, got in enumerate(late):
        n = len(got[0]["task"]["artifacts"][0]["parts"])
        after = [e["artifactUpdate"]["artifact"]["parts"][0]["text"]
                 for e in got[1:] if _kind(e) == "artifactUpdate"]
        assert after == [f"chunk{i}" for i in range(n, 8)], (k, n)


@cases()
async def test_send_message_and_cancel_task(draft, use_quic):
    worker = Worker(chunks=50, delay=0.05)
    async with _relay(port(_BASE, 10, draft, use_quic), use_quic,
                      draft) as connect:
        serving, client = await _agents(connect, worker)
        hi = await client.send_message(_ask("hello"))
        assert hi["result"]["message"]["parts"] == [{"text": "hi"}]

        events = []

        async def stream():
            async for resp in client.send_streaming_message(_ask("go")):
                events.append(resp["result"])
        running = asyncio.ensure_future(stream())
        assert await until(lambda: len(events) >= 3)
        task_id = worker.task_ids[0]
        resp = await client.cancel_task(task_id)
        assert resp["result"]["status"]["state"] == CANCELED
        await asyncio.wait_for(running, 10)
        assert events[-1]["statusUpdate"]["status"]["state"] == CANCELED
        assert worker.cancelled == [task_id]
        again = await client.cancel_task(task_id)
        assert again["error"]["code"] == -32002
        missing = await client.cancel_task("no-such-task")
        assert missing["error"]["code"] == -32001
        assert (await client.get_task("worker", task_id))["status"][
            "state"] == CANCELED


@cases()
async def test_priorities_follow_the_pace_tiers(draft, use_quic):
    """§8.5: requests and responses in the Interactive tier (64-95), task
    updates in Standard Operations (96-127): the publisher priority of the
    objects the relay takes in and the subscriber priority of each
    subscription it serves."""
    worker = Worker(chunks=40, delay=0.05)
    async with _relay(port(_BASE, 50, draft, use_quic), use_quic,
                      draft) as connect:
        serving, client = await _agents(connect, worker)
        events = []

        async def stream():
            async for resp in client.send_streaming_message(_ask("go")):
                events.append(resp["result"])
        running = asyncio.ensure_future(stream())
        assert await until(lambda: len(events) >= 3)
        watcher = A2aAgent(await connect(), _DIALOG, "watcher")
        await watcher.start()
        watched = watcher.subscribe_to_task("worker", worker.task_ids[0])
        assert "task" in await asyncio.wait_for(watched.__anext__(), 10)
        seen = {}
        for (ns, name), track in relay._tracks.items():
            where = parse(_DIALOG, ns, name)
            if where is not None:
                pub, sub = seen.setdefault(where.category, (set(), set()))
                pub.update(row[5] for row in track._cache.fetch_rows(0))
                sub.update(d.priority for d in track.downstream)
        assert seen == {REQUEST: ({80}, {80}), RESPONSE: ({80}, {80}),
                        TASK: ({112}, {112})}
        await watched.aclose()
        await client.cancel_task(worker.task_ids[0])
        await asyncio.wait_for(running, 10)


@cases()
async def test_messages_carry_the_dialog_reference(draft, use_quic):
    """§8.1, §8.5: each Message sent, request or result, has the dialog
    reference in its metadata; one the caller set is kept."""
    ours = {"dialog_id": _DIALOG, "generation": 0}
    theirs = {"dialog_id": _DIALOG, "generation": 4}
    requests = []

    async def handler(request, ctx):
        message = request["params"]["message"]
        requests.append(message)
        reply = {"role": "ROLE_AGENT", "messageId": "m1",
                 "parts": [{"text": "hi"}]}
        if message["parts"][0]["text"] == "kept":
            reply["metadata"] = {DIALOG_CONTEXT: theirs, "k": 1}
        if ctx.streaming:
            ctx.emit({"message": dict(reply, messageId="m0")})
        return {"message": reply}

    async with _relay(port(_BASE, 60, draft, use_quic), use_quic,
                      draft) as connect:
        serving, client = await _agents(connect, handler)
        asked = _ask("hello")
        plain = await client.send_message(asked)
        assert "metadata" not in asked["message"]
        assert requests[0]["metadata"] == {DIALOG_CONTEXT: ours}
        assert plain["result"]["message"]["metadata"] == {
            DIALOG_CONTEXT: ours}
        asked = _ask("kept")
        asked["message"]["metadata"] = {DIALOG_CONTEXT: theirs, "trace": "t"}
        kept = await client.send_message(asked)
        assert requests[1]["metadata"] == {DIALOG_CONTEXT: theirs,
                                           "trace": "t"}
        assert kept["result"]["message"]["metadata"] == {
            DIALOG_CONTEXT: theirs, "k": 1}
        streamed = [resp["result"]["message"] async for resp in
                    client.send_streaming_message(_ask("stream"))]
        assert [m["messageId"] for m in streamed] == ["m0", "m1"]
        assert all(m["metadata"] == {DIALOG_CONTEXT: ours} for m in streamed)
        assert requests[2]["metadata"] == {DIALOG_CONTEXT: ours}


@cases()
async def test_tracks_skipped_by_subscribe_tracks_are_subscribed(
        draft, use_quic, monkeypatch):
    """The relay answers SUBSCRIBE_TRACKS with PUBLISH_SKIPPED for every
    request and response track; each agent SUBSCRIBEs to those it takes,
    and SendMessage, a streamed task and CancelTask go as by PUBLISH."""
    offer, skipped = relay._offer_track, set()

    async def skip(session, track, key, request_id=None):
        ns, name = key
        where = parse(_DIALOG, ns, name)
        if where is None or where.category == TASK:
            await offer(session, track, key, request_id)
            return
        prefix = next(p for s, p, r in relay._track_subs
                      if s is session and r == request_id)
        session._send_on_request_stream(request_id, PublishBlocked(
            namespace_suffix=ns[len(prefix):], track_name=name))
        skipped.add((where.agent_id, where.category))
    monkeypatch.setattr(relay, "_offer_track", skip)
    worker = Worker(chunks=4, delay=0.05)
    async with _relay(port(_BASE, 70, draft, use_quic), use_quic,
                      draft) as connect:
        serving, client = await _agents(connect, worker)
        hi = await asyncio.wait_for(client.send_message(_ask("hello")), 10)
        assert hi["result"]["message"]["parts"] == [{"text": "hi"}]
        events = []

        async def stream():
            async for resp in client.send_streaming_message(_ask("go")):
                events.append(resp["result"])
        await asyncio.wait_for(stream(), 15)
        assert [_kind(e) for e in events] == (
            ["task", "statusUpdate"] + ["artifactUpdate"] * 4
            + ["statusUpdate"])
        assert events[-1]["statusUpdate"]["status"]["state"] == COMPLETED
        missing = await asyncio.wait_for(
            client.cancel_task("no-such-task"), 10)
        assert missing["error"]["code"] == -32001
        assert skipped == {(b"client", REQUEST), (b"worker", RESPONSE)}
        assert not client._exchanges
        assert all(a.session._close_err is None for a in (serving, client))


@cases()
async def test_a_response_partly_filled_ends_with_its_streams(
        draft, use_quic, monkeypatch):
    """The client SUBSCRIBEs to a skipped response track after another
    session drew part of the response into the relay, so that part comes
    on the fill's stream; PUBLISH_DONE counts that stream, and its end
    ends the exchange without the grace wait."""
    offer = relay._offer_track

    async def skip(session, track, key, request_id=None):
        ns, name = key
        where = parse(_DIALOG, ns, name)
        if where is None or where.category != RESPONSE:
            await offer(session, track, key, request_id)
            return
        prefix = next(p for s, p, r in relay._track_subs
                      if s is session and r == request_id)
        session._send_on_request_stream(request_id, PublishBlocked(
            namespace_suffix=ns[len(prefix):], track_name=name))
    monkeypatch.setattr(relay, "_offer_track", skip)
    on_skipped = A2aAgent._on_skipped

    async def late(self, ns, name):
        if self is client:
            await other.subscribe(
                ns, name, location_filter=LocationFilter.absolute(0),
                on_object=lambda *_: None, wait_response=True)
            await asyncio.sleep(0.3)
        await on_skipped(self, ns, name)
    monkeypatch.setattr(A2aAgent, "_on_skipped", late)
    handlers, filled = A2aAgent._response_handlers, []

    def counting(ex):
        live, fill = handlers(ex)

        def count(obj, *rest):
            filled.append(obj.object_id)
            fill(obj, *rest)
        return live, count
    monkeypatch.setattr(A2aAgent, "_response_handlers",
                        staticmethod(counting))
    worker = Worker(chunks=6, delay=0.1)
    async with _relay(port(_BASE, 80, draft, use_quic), use_quic,
                      draft) as connect:
        other = await connect()
        serving, client = await _agents(connect, worker)
        loop = asyncio.get_running_loop()
        events, at = [], []

        async def stream():
            async for resp in client.send_streaming_message(_ask("go")):
                events.append(resp["result"])
                at.append(loop.time())
        await asyncio.wait_for(stream(), 15)
        ended = loop.time()
        assert [_kind(e) for e in events] == (
            ["task", "statusUpdate"] + ["artifactUpdate"] * 6
            + ["statusUpdate"])
        assert 0 in filled and len(filled) < len(events)
        assert ended - at[-1] < DONE_GRACE_S / 4
        assert all(a.session._close_err is None for a in (serving, client))


def test_names():
    ns = a2a_namespace("d", "agent-a", b"request")
    assert ns == (b"pace", b"dialogs", b"d", b"agent-a", b"a2a", b"request")
    assert parse("d", ns, b"r1") == A2aTrack(b"agent-a", b"request", b"r1")
    assert parse("d", ns, b"") is None
    assert parse("other", ns, b"r1") is None
    assert parse("d", ns[:-1] + (b"ctrl",), b"r1") is None
    with pytest.raises(ValueError):
        a2a_namespace("d", "a", b"ctrl")


@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_draft_18_is_refused(use_quic):
    async with via_relay(port(_BASE, 20, 20, use_quic), use_quic,
                         18) as connect:
        with pytest.raises(McpError, match="draft 20"):
            await A2aAgent(await connect(), _DIALOG, "x").start()


@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_refused_get_task_carries_the_request_error(use_quic):
    async with _relay(port(_BASE, 30, 22, use_quic), use_quic,
                      22) as connect:
        client = A2aAgent(await connect(), _DIALOG, "client")
        with pytest.raises(A2aError) as refused:
            await client.get_task("worker", "no-such-task")
        assert refused.value.code is not None and refused.value.reason


# -- the shipped example -----------------------------------------------

_EXAMPLE = [sys.executable, "-m", "aiomoqt.examples.a2a_example"]
_TRANSPORTS = pytest.mark.parametrize("use_quic", [True, False],
                                      ids=["quic", "wt"])
_FIRST = re.compile(r"watcher <- Task (TASK_STATE_\w+) with (\d+) part")


def _role_lines(out, role):
    """The lines `role` printed; fails if there are none."""
    lines = [ln.strip() for ln in out.splitlines()
             if ln.strip().startswith(role)]
    assert lines, f"no {role} line:\n{out}"
    return lines


def _check_watcher(out, chunks):
    """Both tasks: the Task as it stood, not from its start, then to the
    terminal state, and GetTask's final Task."""
    lines = _role_lines(out, "watcher")
    joins = [i for i, ln in enumerate(lines) if ln.startswith("watcher joins")]
    assert len(joins) == 2, out
    first = _FIRST.match(lines[joins[0] + 1])
    assert first and first.group(1) != "TASK_STATE_SUBMITTED", out
    assert int(first.group(2)) >= 1, out
    assert (f"watcher GetTask (FETCH): Task {COMPLETED} with {chunks} "
            "part(s)") in lines[:joins[1]], out
    done = lines[joins[1] - 2]
    assert COMPLETED in done, out
    assert CANCELED in lines[-2], out
    assert lines[-1].startswith(
        f"watcher GetTask (FETCH): Task {CANCELED} with "), out


def _check_client(out):
    lines = _role_lines(out, "client")
    assert lines.count("client  stream ended (PUBLISH_DONE)") == 2, out
    assert f"client  <- status {COMPLETED}" in lines, out
    assert f"client  <- status {CANCELED}" in lines, out
    assert f"client  CancelTask answered: {CANCELED}" in lines, out


@_TRANSPORTS
def test_example_runs_all_in_one(use_quic):
    cmd = [*_EXAMPLE, "-Q" if use_quic else "-W", "-p",
           str(free_udp_port()), "--chunks", "5", "--delay", "0.2",
           "-t", "60"]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=90,
                       cwd=REPO, env=ENV)
    out = p.stdout + p.stderr
    assert p.returncode == 0, out
    _check_client(p.stdout)
    _check_watcher(p.stdout, 5)
    assert "worker  task demo-task-2 cancelled" in p.stdout, out


@_TRANSPORTS
def test_example_roles_as_processes_through_a_relay(use_quic, tmp_path):
    """Worker, client and watcher each a process dialing one aiomoqt-relay;
    the watcher starts once the first task is under way."""
    relay_port = free_udp_port()
    url = f"{'moqt' if use_quic else 'https'}://127.0.0.1:{relay_port}"
    logs = {n: tmp_path / f"{n}.log"
            for n in ("relay", "worker", "client", "watcher")}
    procs = {}

    def start(role):
        cmd = [*_EXAMPLE, url, "-k", "--role", role, "--task-id", "t",
               "--chunks", "8", "--delay", "0.3", "-t", "60"]
        with open(logs[role], "w") as f:
            procs[role] = subprocess.Popen(
                cmd, stdout=f, stderr=subprocess.STDOUT, cwd=REPO, env=ENV)
        return procs[role]

    procs["relay"] = spawn(
        "moq_interop_relay", "--bind", "127.0.0.1", "--port", relay_port,
        "--cert", CERT, "--key", KEY, *(["--quic"] if use_quic else []),
        "--startup-hold", 0, "--active-tracks", TASK_TRACKS,
        log=logs["relay"])
    try:
        wait_for(logs["relay"], "Listening on", procs["relay"])
        wait_for(logs["worker"], "worker  serving", start("worker"))
        wait_for(logs["client"], "artifact part 2/8", start("client"))
        start("watcher")
        assert procs["client"].wait(60) == 0, logs["client"].read_text()
        assert procs["watcher"].wait(60) == 0, logs["watcher"].read_text()
        procs["worker"].terminate()
        assert procs["worker"].wait(20) == 0, logs["worker"].read_text()
    finally:
        for proc in procs.values():
            stop(proc)
    _check_client(logs["client"].read_text())
    _check_watcher(logs["watcher"].read_text(), 8)
    worker_out = logs["worker"].read_text()
    assert "worker  task t-1 completed" in worker_out, worker_out
    assert "worker  task t-2 cancelled" in worker_out, worker_out


def test_example_exits_non_zero_when_a_role_sees_nothing(tmp_path):
    """A client with no worker to answer it."""
    relay_port = free_udp_port()
    log = tmp_path / "relay.log"
    relay_proc = spawn("moq_interop_relay", "--bind", "127.0.0.1", "--port",
                       relay_port, "--cert", CERT, "--key", KEY, "--quic",
                       "--startup-hold", 0, log=log)
    try:
        wait_for(log, "Listening on", relay_proc)
        p = subprocess.run(
            [*_EXAMPLE, f"moqt://127.0.0.1:{relay_port}", "-k", "--role",
             "client", "-t", "3"], capture_output=True, text=True,
            timeout=60, cwd=REPO, env=ENV)
    finally:
        stop(relay_proc)
    assert p.returncode != 0, p.stdout + p.stderr
    assert "stream ended" not in p.stdout
