"""An A2A agent in a PACE dialog over MoQT: the A2A binding of
draft-nandakumar-agentproto-pace-01 §8.5, as written, without PACE's
dialog layer (control operations, generations, invitations, authz).

Every participant sends SUBSCRIBE_TRACKS for the dialog (§4.1.2) and so
learns of its peers' tracks; one answered with PUBLISH_SKIPPED is
subscribed explicitly. A client publishes each request on its own
track, (a2a, request) -- <request-id>; the agent serving it answers on
(a2a, response) -- <request-id> under its own agent ID and ends that
track with PUBLISH_DONE. SendMessage is one response object;
SendStreamingMessage is the stream of them (§5.5). A task lives on
(a2a, task) -- <task-id>: each update is a group whose Object 0 is the
whole Task and whose Object 1 is the update event, so GetTask is a FETCH
of the latest group and SubscribeToTask a SUBSCRIBE with a fill.
Payloads are A2A JSON-RPC 2.0 messages and A2A objects unchanged; each
Message sent carries the dialog reference in its metadata (§8.1).

Alpha: no API stability promise, and no other A2A-over-MoQT
implementation exists to interoperate with.
"""
from __future__ import annotations

import asyncio
import uuid
from typing import (Any, AsyncIterator, Awaitable, Callable, Dict, Optional,
                    Tuple)

from ...delivery import StreamMapping
from ...messages.params import D20ParamType, LocationFilter
from ...types import MOQTRequestError, RequestErrorCode
from ...utils.logger import get_logger
from ..mcp.names import Field, as_field
from ..mcp.pairs import (
    INTERNAL_ERROR, JSONRPC, METHOD_NOT_FOUND, RETAIN_MS, McpError,
    PairTrack, PendingCall, accept_publish, decode, error_response,
    first_group, require_draft,
)
from .names import REQUEST, RESPONSE, TASK, dialog_prefix, full_name, parse

logger = get_logger(__name__)

SEND = "SendMessage"
STREAM = "SendStreamingMessage"
GET_TASK = "GetTask"
CANCEL_TASK = "CancelTask"
SUBSCRIBE_TASK = "SubscribeToTask"

TASK_NOT_FOUND = -32001
TASK_NOT_CANCELABLE = -32002
UNSUPPORTED_OPERATION = -32004

SUBMITTED = "TASK_STATE_SUBMITTED"
WORKING = "TASK_STATE_WORKING"
COMPLETED = "TASK_STATE_COMPLETED"
CANCELED = "TASK_STATE_CANCELED"
TERMINAL = frozenset({COMPLETED, "TASK_STATE_FAILED", CANCELED,
                      "TASK_STATE_REJECTED"})

_FILL = D20ParamType.FILL_PARAMETERS
_LOCATION_FILTER = D20ParamType.LOCATION_FILTER
_RENDEZVOUS_TIMEOUT = 0x04
RENDEZVOUS_MS = 30_000
DEFAULT_TIMEOUT_S = 60.0
# PACE §5.3 tiers (§8.5), publisher and subscriber priority alike:
# Interactive (64-95) for requests and responses, Standard Operations
# (96-127) for task updates.
PRIORITY_EXCHANGE = 80
PRIORITY_TASK = 112
# Longest wait for a response's streams after its PUBLISH_DONE.
DONE_GRACE_S = 2.0
# Metadata key of the dialog reference (§8.1).
DIALOG_CONTEXT = "org.ietf.agentproto/dialog-context"

Handler = Callable[[Dict[str, Any], "RequestContext"],
                   Awaitable[Optional[Dict[str, Any]]]]


class A2aError(McpError):
    """An A2A-over-MoQT failure."""


def _terminal(state: Optional[str]) -> bool:
    return state in TERMINAL


class A2aTask:
    """A task this agent runs, published on its task track."""

    def __init__(self, track: PairTrack, task_id: str, context_id: str):
        self.id = task_id
        self.context_id = context_id
        self.status: Dict[str, Any] = {"state": SUBMITTED}
        self.artifacts: list = []
        self.work: Optional[asyncio.Task] = None
        self._track = track
        self._group = first_group() - 1
        self._streams: list = []

    @property
    def state(self) -> str:
        return self.status["state"]

    @property
    def terminal(self) -> bool:
        return _terminal(self.state)

    def snapshot(self) -> Dict[str, Any]:
        task: Dict[str, Any] = {"id": self.id, "contextId": self.context_id,
                                "status": dict(self.status)}
        if self.artifacts:
            task["artifacts"] = list(self.artifacts)
        return task

    def update(self, state: str,
               message: Optional[Dict[str, Any]] = None) -> None:
        """A status change: TaskStatusUpdateEvent."""
        self.status = {"state": state}
        if message is not None:
            self.status["message"] = message
        self._publish({"statusUpdate": {"taskId": self.id,
                                        "contextId": self.context_id,
                                        "status": dict(self.status)}})

    def add_artifact(self, artifact: Dict[str, Any], *, append: bool = False,
                     last_chunk: bool = False) -> None:
        """An artifact, or with `append` a chunk of the artifact of the same
        artifactId: TaskArtifactUpdateEvent."""
        held = next((a for a in self.artifacts
                     if a.get("artifactId") == artifact.get("artifactId")),
                    None)
        if append and held is not None:
            held["parts"] = held.get("parts", []) + artifact.get("parts", [])
        else:
            self.artifacts.append(dict(artifact))
        event: Dict[str, Any] = {"taskId": self.id,
                                 "contextId": self.context_id,
                                 "artifact": artifact}
        if append:
            event["append"] = True
        if last_chunk:
            event["lastChunk"] = True
        self._publish({"artifactUpdate": event})

    def _publish(self, event: Optional[Dict[str, Any]]) -> None:
        """A new group: the whole Task, then the event behind it."""
        self._group += 1
        self._track.put(self._group, {"task": self.snapshot()})
        if event is not None:
            self._track.put(self._group, event)
        for ctx in self._streams:
            ctx.emit(event if event is not None
                     else {"task": self.snapshot()})


class RequestContext:
    """One request being served: tasks it creates, and for
    SendStreamingMessage the stream its updates go out on."""

    def __init__(self, agent: "A2aAgent", peer: bytes,
                 request: Dict[str, Any], response: PairTrack):
        self.agent = agent
        self.peer = peer
        self.request = request
        self.streaming = request.get("method") == STREAM
        self.task: Optional[A2aTask] = None
        self._response = response

    async def create_task(self, *, task_id: Optional[str] = None,
                          context_id: Optional[str] = None) -> A2aTask:
        """Create a task and publish its track; for a stream, its updates
        go out on the response too, starting with the Task."""
        task = await self.agent._new_task(task_id, context_id)
        task.work = asyncio.current_task()
        self.task = task
        if self.streaming:
            task._streams.append(self)
            self.emit({"task": task.snapshot()})
        return task

    def emit(self, result: Dict[str, Any]) -> None:
        """One streamed response (a StreamResponse); nothing for
        SendMessage."""
        if self.streaming:
            self._response.put(0, {"jsonrpc": JSONRPC,
                                   "id": self.request.get("id"),
                                   "result": self.agent._in_dialog(result)})


class _Exchange:
    """A client's view of one request: the response objects in order,
    complete at the final message (SendMessage) or once PUBLISH_DONE and
    the streams it counts have arrived (SendStreamingMessage)."""

    _END = object()

    def __init__(self, request: Dict[str, Any], rid: bytes,
                 track: PairTrack):
        self.request = request
        self.rid = rid
        self.track = track
        self.call = (None if request["method"] == STREAM
                     else PendingCall(request, 0))
        self.queue: asyncio.Queue = asyncio.Queue()
        self._objects: Dict[int, Dict[str, Any]] = {}
        self._next = 0
        self._streams_ended = 0
        self._stream_count: Optional[int] = None
        self._closer: Optional[asyncio.Task] = None
        self._progress = asyncio.Event()

    @property
    def next_missing(self) -> int:
        return self._next

    def feed(self, object_id: int, payload: bytes) -> None:
        if self.call is not None:
            self.call.feed(object_id, payload)
        if object_id in self._objects:
            return
        msg = decode(payload)
        if msg is None:
            return
        self._objects[object_id] = msg
        while self._next in self._objects:
            self.queue.put_nowait(self._objects[self._next])
            self._next += 1
        self._progress.set()

    def stream_ended(self, *_args, **_kw) -> None:
        self._streams_ended += 1
        self._progress.set()

    def publish_done(self, msg: Any) -> None:
        self._stream_count = getattr(msg, "stream_count", None)
        if self._closer is None:
            self._closer = asyncio.ensure_future(self._close())

    async def _close(self) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + DONE_GRACE_S
        while (self._stream_count is not None
               and self._streams_ended < self._stream_count):
            self._progress.clear()
            left = deadline - loop.time()
            if left <= 0:
                break
            try:
                await asyncio.wait_for(self._progress.wait(), left)
            except (asyncio.TimeoutError, TimeoutError):
                break
        self.queue.put_nowait(self._END)
        if self.call is not None:
            self.call.fail(A2aError("response ended without a result"))


class A2aAgent:
    """One agent in one dialog, on one session. With `handler` it serves
    requests from the dialog's other agents: handler(request, ctx)
    returns the result (a SendMessageResponse such as {"task": ...} or
    {"message": ...}), or None to answer with the task ctx created.
    CancelTask and GetTask requests are answered from this agent's tasks.
    """

    def __init__(self, session: Any, dialog_id: Field, agent_id: Field, *,
                 handler: Optional[Handler] = None,
                 retain_ms: int = RETAIN_MS,
                 timeout: float = DEFAULT_TIMEOUT_S):
        self.session = session
        self.dialog_id = as_field(dialog_id)
        self.agent_id = as_field(agent_id)
        self.prefix = dialog_prefix(self.dialog_id)
        self.handler = handler
        self.retain_ms = retain_ms
        self.timeout = timeout
        self.tasks: Dict[str, A2aTask] = {}
        self._exchanges: Dict[bytes, _Exchange] = {}
        self._served: Dict[Tuple[bytes, bytes], bool] = {}
        self._next_id = 0

    async def start(self) -> None:
        """Join the dialog's tracks: SUBSCRIBE_TRACKS on its prefix."""
        require_draft(self.session)
        self.session.register_publish_route(self.prefix, self._on_publish)
        await self.session.subscribe_tracks(self.prefix, wait_response=True,
                                            on_skipped=self._on_skipped)

    def close(self) -> None:
        self.session.unregister_publish_route(self.prefix)
        for ex in self._exchanges.values():
            ex.track.end()
            if ex.call is not None:
                ex.call.fail(A2aError("agent closed"))

    # -- client side ------------------------------------------------

    def _in_dialog(self, holder: Dict[str, Any]) -> Dict[str, Any]:
        """`holder` (request params or a result) with the dialog reference
        in its Message's metadata (§8.1), on a copy; a reference already
        there is kept. Generation 0: there is no ctrl track to read a
        later one from."""
        message = holder.get("message")
        if not isinstance(message, dict):
            return holder
        metadata = message.get("metadata")
        metadata = dict(metadata) if isinstance(metadata, dict) else {}
        metadata.setdefault(DIALOG_CONTEXT, {
            "dialog_id": self.dialog_id.decode(errors="replace"),
            "generation": 0})
        return dict(holder, message=dict(message, metadata=metadata))

    def _request(self, method: str, params: Dict[str, Any]
                 ) -> Dict[str, Any]:
        self._next_id += 1
        return {"jsonrpc": JSONRPC, "id": self._next_id, "method": method,
                "params": self._in_dialog(params)}

    async def _send(self, request: Dict[str, Any]) -> _Exchange:
        rid = uuid.uuid4().hex.encode()
        ns, name = full_name(self.dialog_id, self.agent_id, REQUEST, rid)
        track = PairTrack(self.session, ns, name, retain_ms=self.retain_ms,
                          priority=PRIORITY_EXCHANGE)
        ex = _Exchange(request, rid, track)
        self._exchanges[rid] = ex
        track.put(0, request)
        await track.publish()
        return ex

    def _done(self, rid: bytes) -> None:
        ex = self._exchanges.pop(rid, None)
        if ex is not None:
            ex.track.close()

    async def call(self, method: str, params: Dict[str, Any], *,
                   timeout: Optional[float] = None) -> Dict[str, Any]:
        """One request answered by one response: SendMessage, CancelTask
        and the other unary operations. Returns the JSON-RPC response."""
        if method == STREAM:
            raise A2aError("use send_streaming_message()")
        ex = await self._send(self._request(method, params))
        assert ex.call is not None
        try:
            return await asyncio.wait_for(
                asyncio.shield(ex.call.future),
                self.timeout if timeout is None else timeout)
        except (asyncio.TimeoutError, TimeoutError):
            raise A2aError(f"{method} timed out") from None
        finally:
            self._done(ex.rid)

    async def send_message(self, params: Dict[str, Any], **kw
                           ) -> Dict[str, Any]:
        return await self.call(SEND, params, **kw)

    async def cancel_task(self, task_id: str, **kw) -> Dict[str, Any]:
        """CancelTask as a request and response (PACE §8.5 applies it
        from a PACE CANCEL, which is out of scope here)."""
        return await self.call(CANCEL_TASK, {"id": task_id}, **kw)

    async def send_streaming_message(self, params: Dict[str, Any]
                                     ) -> AsyncIterator[Dict[str, Any]]:
        """SendStreamingMessage: each streamed JSON-RPC response, until
        the response track's PUBLISH_DONE."""
        ex = await self._send(self._request(STREAM, params))
        try:
            while True:
                msg = await asyncio.wait_for(ex.queue.get(), self.timeout)
                if msg is _Exchange._END:
                    return
                yield msg
        finally:
            self._done(ex.rid)

    async def get_task(self, agent_id: Field, task_id: Field
                       ) -> Dict[str, Any]:
        """GetTask: FETCH of the latest group of the agent's task track;
        TRACK_STATUS names it."""
        session = self.session
        ns, name = full_name(self.dialog_id, agent_id, TASK, task_id)
        got: Dict[int, bytes] = {}
        try:
            status = await session.track_status(ns, name,
                                                wait_response=True)
            largest = session._reply_largest(status)
            if largest is None:
                raise A2aError(f"task {task_id!r} has no state")
            ok = await session.fetch(
                ns, name, subscriber_priority=PRIORITY_TASK,
                location_filter=LocationFilter.absolute(
                    largest[0], 0, largest[0]),
                on_object=lambda obj, *_: got.__setitem__(
                    obj.object_id, bytes(obj.payload)),
                wait_response=True)
        except MOQTRequestError as exc:
            raise A2aError(f"task {task_id!r}: {exc}", code=exc.error_code,
                           reason=exc.reason) from exc
        await session.await_fetch_done(ok.request_id, self.timeout)
        doc = decode(got.get(0, b""))
        if doc is None or "task" not in doc:
            raise A2aError(f"task {task_id!r}: no Task in its latest group")
        return doc["task"]

    async def subscribe_to_task(self, agent_id: Field, task_id: Field
                                ) -> AsyncIterator[Dict[str, Any]]:
        """SubscribeToTask: SUBSCRIBE with a fill. Yields {"task": Task}
        with the current state, then each update event after it, and
        ends at a terminal state."""
        session = self.session
        ns, name = full_name(self.dialog_id, agent_id, TASK, task_id)
        live: asyncio.Queue = asyncio.Queue()
        filled: Dict[Tuple[int, int], bytes] = {}
        msg = session.subscribe(
            ns, name, priority=PRIORITY_TASK,
            location_filter=LocationFilter.next_object(),
            parameters={_FILL: {_LOCATION_FILTER: LocationFilter.relative(1)},
                        _RENDEZVOUS_TIMEOUT: RENDEZVOUS_MS},
            on_object=lambda obj, _n, _ts, group, _sg: live.put_nowait(
                ((group, obj.object_id), bytes(obj.payload or b""))),
            wait_response=False)
        rid = msg.request_id
        session.register_fetch_object_handler(
            rid, lambda obj, *_: filled.__setitem__(
                (obj.group_id, obj.object_id), bytes(obj.payload or b"")))
        try:
            ok = await session._await_routed(rid)
        except MOQTRequestError as exc:
            raise A2aError(f"SUBSCRIBE to task {task_id!r}: {exc}",
                           code=exc.error_code, reason=exc.reason) from exc
        last: Optional[Tuple[int, int]] = None
        # The group of the Task yielded: its event is already in the Task.
        task_group: Optional[int] = None
        try:
            if session._reply_largest(ok) is not None:
                await session.await_fetch_done(rid, self.timeout)
            if filled:
                last = max(filled)
                doc = decode(filled[(last[0], 0)]) if (last[0], 0) in \
                    filled else None
                if doc is not None and "task" in doc:
                    task_group = last[0]
                    yield doc
                    if _terminal(doc["task"]["status"]["state"]):
                        return
            while True:
                loc, payload = await asyncio.wait_for(live.get(),
                                                      self.timeout)
                if (not payload or loc[0] == task_group
                        or (last is not None and loc <= last)):
                    continue
                last = loc
                doc = decode(payload)
                if doc is None:
                    continue
                if "task" in doc:
                    if task_group is not None:
                        continue
                    task_group = loc[0]
                    state = doc["task"]["status"]["state"]
                else:
                    state = (doc.get("statusUpdate") or {}).get(
                        "status", {}).get("state")
                yield doc
                if _terminal(state):
                    return
        finally:
            session.unsubscribe(rid)

    # -- dialog tracks ----------------------------------------------

    def _on_publish(self, msg: Any) -> None:
        session = self.session
        where = parse(self.dialog_id, tuple(msg.track_namespace),
                      bytes(msg.track_name))
        if where is not None and where.agent_id != self.agent_id:
            if where.category == RESPONSE and where.name in self._exchanges:
                self._accept_response(msg, where.name)
                return
            if where.category == REQUEST and self.handler is not None:
                self._accept_request(msg, where.agent_id, where.name)
                return
        session.subscribe_error(msg.request_id,
                                RequestErrorCode.NOT_SUPPORTED,
                                "track not taken")

    async def _on_skipped(self, ns: Tuple[bytes, ...], name: bytes) -> None:
        """A request or response track the relay will not PUBLISH is
        subscribed explicitly and taken as a PUBLISHed one."""
        session = self.session
        where = parse(self.dialog_id, ns, name)
        if where is None or where.agent_id == self.agent_id:
            return
        if where.category == RESPONSE and where.name in self._exchanges:
            ex = self._exchanges[where.name]
            live, filled = self._response_handlers(ex)
            msg = session.subscribe(
                ns, name, priority=PRIORITY_EXCHANGE,
                location_filter=LocationFilter.next_object(),
                parameters={
                    _FILL: {_LOCATION_FILTER: LocationFilter.absolute(
                        0, ex.next_missing)},
                    _RENDEZVOUS_TIMEOUT: RENDEZVOUS_MS},
                on_object=live, on_done=ex.publish_done,
                on_reply=lambda ok: session.register_stream_end_handler(
                    ok.track_alias, ex.stream_ended),
                wait_response=False)
            session.register_fetch_object_handler(msg.request_id, filled)
            waiting = session._await_routed(msg.request_id)
        elif where.category == REQUEST and self.handler is not None:
            # From group 0: the relay's cache holds the request.
            waiting = session.subscribe(
                ns, name, priority=PRIORITY_EXCHANGE,
                location_filter=LocationFilter.absolute(0),
                on_object=self._request_handler(where.agent_id, where.name),
                wait_response=True)
        else:
            return
        try:
            await waiting
        except MOQTRequestError as exc:
            logger.warning(f"A2A: SUBSCRIBE to skipped "
                           f"{where.category.decode()} track refused: {exc}")

    @staticmethod
    def _response_handlers(ex: _Exchange) -> Tuple[Callable, Callable]:
        """(subscription, fill) object handlers feeding `ex`."""
        def live(obj, _n, _ts, _g, _sg):
            ex.feed(obj.object_id, obj.payload or b"")

        def filled(obj, *_):
            ex.feed(obj.object_id, obj.payload or b"")
        return live, filled

    def _accept_response(self, msg: Any, rid: bytes) -> None:
        session = self.session
        ex = self._exchanges[rid]
        live, filled = self._response_handlers(ex)
        session.register_stream_end_handler(msg.track_alias,
                                            ex.stream_ended)
        accept_publish(session, msg, live, on_done=ex.publish_done,
                       priority=PRIORITY_EXCHANGE)
        # What the server sent before this PUBLISH_OK took effect.
        upd = session.request_update(msg.request_id, parameters={
            _FILL: {_LOCATION_FILTER: LocationFilter.absolute(
                0, ex.next_missing)}})
        session.register_fetch_object_handler(upd.request_id, filled)

    def _accept_request(self, msg: Any, peer: bytes, rid: bytes) -> None:
        cached = getattr(msg, "largest_group_id", None) is not None
        accept_publish(self.session, msg, self._request_handler(peer, rid),
                       start_group=0 if cached else None,
                       priority=PRIORITY_EXCHANGE)

    def _request_handler(self, peer: bytes, rid: bytes) -> Callable:
        """The object handler of `peer`'s request track `rid`: its Object
        0 of group 0 is served once."""
        def on_object(obj, _n, _ts, group, _sg):
            if group != 0 or obj.object_id != 0 or not obj.payload:
                return
            if self._served.setdefault((peer, rid), False):
                return
            self._served[(peer, rid)] = True
            request = decode(obj.payload)
            if request is not None:
                asyncio.ensure_future(self._serve(peer, rid, request))
        return on_object

    # -- server side ------------------------------------------------

    async def _new_task(self, task_id: Optional[str],
                        context_id: Optional[str]) -> A2aTask:
        task_id = task_id or uuid.uuid4().hex
        ns, name = full_name(self.dialog_id, self.agent_id, TASK, task_id)
        track = PairTrack(self.session, ns, name, retain_ms=self.retain_ms,
                          priority=PRIORITY_TASK,
                          mapping=StreamMapping.PER_GROUP)
        task = A2aTask(track, task_id, context_id or uuid.uuid4().hex)
        self.tasks[task_id] = task
        task._publish(None)
        # Forward State 1: a relay that keeps the track flowing caches its
        # state for GetTask and late joiners.
        await track.publish(forward=1)
        return task

    async def _serve(self, peer: bytes, rid: bytes,
                     request: Dict[str, Any]) -> None:
        ns, name = full_name(self.dialog_id, self.agent_id, RESPONSE, rid)
        track = PairTrack(self.session, ns, name, retain_ms=self.retain_ms,
                          priority=PRIORITY_EXCHANGE)
        await track.publish()
        jid = request.get("id")
        ctx = RequestContext(self, peer, request, track)
        try:
            result = await self._result(request, ctx)
            if result is not None and "error" in result:
                track.put(0, dict(result, jsonrpc=JSONRPC, id=jid))
            elif ctx.streaming:
                if result is not None:
                    ctx.emit(result)
            else:
                track.put(0, {"jsonrpc": JSONRPC, "id": jid,
                              "result": (self._in_dialog(result)
                                         if isinstance(result, dict)
                                         else result)})
        except Exception as exc:
            logger.warning(f"A2A: {request.get('method')} failed: {exc!r}")
            track.put(0, error_response(jid, INTERNAL_ERROR, str(exc)))
        finally:
            if ctx.task is not None and ctx in ctx.task._streams:
                ctx.task._streams.remove(ctx)
            track.close()

    async def _result(self, request: Dict[str, Any], ctx: RequestContext
                      ) -> Optional[Dict[str, Any]]:
        method = request.get("method")
        params = request.get("params") or {}
        if method == CANCEL_TASK:
            return await self._cancel(params.get("id"))
        if method == GET_TASK:
            task = self.tasks.get(str(params.get("id")))
            if task is None:
                return error_response(None, TASK_NOT_FOUND, "Task not found")
            return task.snapshot()
        if method == SUBSCRIBE_TASK:
            return error_response(None, UNSUPPORTED_OPERATION,
                                  "SubscribeToTask is a SUBSCRIBE to the "
                                  "task track")
        assert self.handler is not None
        try:
            result = await self.handler(request, ctx)
        except asyncio.CancelledError:
            task = ctx.task
            if task is None or task.terminal:
                raise
            current = asyncio.current_task()
            if current is not None:
                current.uncancel()
            task.update(CANCELED)
            result = None
        if result is None and ctx.task is not None:
            return None if ctx.streaming else {"task": ctx.task.snapshot()}
        if result is None and method not in (SEND, STREAM):
            return error_response(None, METHOD_NOT_FOUND,
                                  f"{method} is not available")
        return result

    async def _cancel(self, task_id: Any) -> Dict[str, Any]:
        task = self.tasks.get(task_id) if isinstance(task_id, str) else None
        if task is None:
            return error_response(None, TASK_NOT_FOUND, "Task not found")
        if task.terminal:
            return error_response(None, TASK_NOT_CANCELABLE,
                                  "Task is not cancelable")
        work = task.work
        if work is not None and not work.done():
            work.cancel()
            await asyncio.wait({work}, timeout=self.timeout)
        if not task.terminal:
            task.update(CANCELED)
        return task.snapshot()

    def __repr__(self) -> str:
        return (f"A2aAgent({self.dialog_id.decode(errors='replace')}, "
                f"{self.agent_id.decode(errors='replace')})")

