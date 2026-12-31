"""Request/response track pairs (draft-jennings-agentproto-mcp-over-moqt-01
§3.3).

The client publishes requests on a request track, one group per request,
and the server answers in the group of the same ID on its response track:
progress notifications, then the final result or error at the highest
Object ID. Each object is one JSON-RPC message and travels on its own
stream (PER_OBJECT), so groups of concurrent requests interleave and
complete in any order.
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Callable, Dict, Optional

from ...delivery import StreamMapping
from ...track import PublishedTrack
from ...types import FilterType, ParamType
from ...utils.logger import get_logger
from ..errors import AgentError
from .names import Namespace, check_full_name

logger = get_logger(__name__)

# §3.5 standalone priorities.
PRIORITY_PAIRS = 16
PRIORITY_CATALOG = 60

# MAX_CACHE_DURATION of request and response tracks, and how long the
# server keeps responses for recovery (§3.4, §5.1.1).
RETAIN_MS = 10 * 60 * 1000
HISTORY_BYTES = 1 << 20

# Lowest draft with FILL_PARAMETERS and PUBLISH_SKIPPED (§3.1).
MIN_DRAFT = 20

JSONRPC = "2.0"
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INVALID_REQUEST = -32600
INTERNAL_ERROR = -32603
# LSP's RequestCancelled; §3.3.3 names no code.
REQUEST_CANCELLED = -32800
CANCELLED = "notifications/cancelled"
PROGRESS = "notifications/progress"


class McpError(AgentError):
    """An MCP-over-MoQT failure."""


def require_draft(session: Any) -> None:
    """Refuse a session below draft 20: it has no FILL_PARAMETERS or
    PUBLISH_SKIPPED."""
    draft = getattr(session, "negotiated_draft", None) or 0
    if draft < MIN_DRAFT:
        raise McpError(f"MCP over MoQT needs draft {MIN_DRAFT} or later; "
                       f"the session negotiated draft {draft}")


def first_group() -> int:
    """The first Group ID of a new request or catalog track: the Unix time
    in milliseconds, so a restarted publisher numbers past what relays
    still cache."""
    return int(time.time() * 1000)


def encode(message: Dict[str, Any]) -> bytes:
    return json.dumps(message, separators=(",", ":")).encode()


def decode(payload: bytes) -> Optional[Dict[str, Any]]:
    """One JSON-RPC message, None when the payload is not a JSON object."""
    try:
        msg = json.loads(bytes(payload))
    except (ValueError, UnicodeDecodeError):
        return None
    return msg if isinstance(msg, dict) else None


def is_final(msg: Dict[str, Any]) -> bool:
    """A JSON-RPC response: a result or an error, not a request."""
    return "method" not in msg and ("result" in msg or "error" in msg)


def error_response(request_id: Any, code: int, message: str,
                   data: Any = None) -> Dict[str, Any]:
    err: Dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": JSONRPC, "id": request_id, "error": err}


def progress_token(msg: Dict[str, Any]) -> Any:
    params = msg.get("params")
    if not isinstance(params, dict):
        return None
    meta = params.get("_meta")
    return meta.get("progressToken") if isinstance(meta, dict) else None


class PairTrack(PublishedTrack):
    """One side of a pair: JSON-RPC messages at explicit (group, object)
    numbers, kept for FETCH and fill, cacheable for `retain_ms`. PER_GROUP
    `mapping` keeps a group's objects in order on one stream."""

    def __init__(self, session: Any, namespace: Namespace, name: bytes, *,
                 retain_ms: int = RETAIN_MS, priority: int = PRIORITY_PAIRS,
                 history_bytes: int = HISTORY_BYTES,
                 mapping: StreamMapping = StreamMapping.PER_OBJECT):
        check_full_name(namespace, name)
        # The track takes a namespace tuple and a bytes name as given.
        ns: Any = namespace
        trackname: Any = name
        super().__init__(
            session, ns, trackname, priority=priority,
            fetch_history_bytes=history_bytes,
            track_properties=({ParamType.MAX_CACHE_DURATION: retain_ms}
                              if retain_ms else None))
        self.mapping = mapping
        self._queue: asyncio.Queue = asyncio.Queue()
        self._next: Dict[int, int] = {}

    def put(self, group: int, message: Dict[str, Any]) -> int:
        """Queue `message` as the group's next object; returns its ID.
        FETCH and fill serve it at once, sent or not."""
        object_id = self._next.get(group, 0)
        self._next[group] = object_id + 1
        payload = encode(message)
        self._remember(group, object_id, payload, subgroup_id=(
            object_id if self.mapping is StreamMapping.PER_OBJECT else 0))
        self._queue.put_nowait((group, object_id, payload))
        return object_id

    def _on_produced(self, group_id: int, object_id: int, payload: bytes,
                     extensions) -> None:
        """Recorded by put()."""

    async def produce(self, out) -> None:
        while True:
            item = await self._queue.get()
            if item is None:
                return
            group, object_id, payload = item
            await out.write(group, object_id, payload,
                            group_start=object_id == 0)

    def close(self) -> None:
        """End the track once what is queued is sent: End of Track, then
        PUBLISH_DONE. end() ends it now."""
        self._queue.put_nowait(None)


class RequestTrack(PairTrack):
    """The client's side: one group per request, Group IDs ascending."""

    def __init__(self, session: Any, namespace: Namespace, name: bytes, *,
                 group: Optional[int] = None, **kwargs):
        super().__init__(session, namespace, name, **kwargs)
        self.next_group = first_group() if group is None else group

    def request(self, message: Dict[str, Any]) -> int:
        """Publish `message` as Object 0 of a new group; returns the group."""
        group = self.next_group
        self.next_group += 1
        self.put(group, message)
        return group

    def cancel(self, group: int, request_id: Any,
               reason: Optional[str] = None) -> None:
        """§3.3.3: notifications/cancelled as the group's next object; a
        PER_OBJECT object always opens its own subgroup."""
        params: Dict[str, Any] = {"requestId": request_id}
        if reason:
            params["reason"] = reason
        self.put(group, {"jsonrpc": JSONRPC, "method": CANCELLED,
                         "params": params})


class ResponseTrack(PairTrack):
    """The server's side: answers in the request's group."""

    def respond(self, group: int, message: Dict[str, Any]) -> int:
        return self.put(group, message)


class PendingCall:
    """One request's response group, read in Object ID order.

    Complete on the object carrying the request's JSON-RPC `id` with a
    result or an error; a final message with another id is rejected even
    in the right group (§3.3: Group IDs alone never correlate). Earlier
    objects go to `on_notification` in Object ID order, once each.
    """

    def __init__(self, request: Dict[str, Any], group: int,
                 on_notification: Optional[Callable] = None):
        self.request = request
        self.id = request.get("id")
        self.group = group
        self.token = progress_token(request)
        self.on_notification = on_notification
        self.future: asyncio.Future = (
            asyncio.get_running_loop().create_future())
        self._objects: Dict[int, Dict[str, Any]] = {}
        self._delivered = -1
        self.rejected = 0

    @property
    def done(self) -> bool:
        return self.future.done()

    @property
    def next_missing(self) -> int:
        """The lowest Object ID not received."""
        oid = 0
        while oid in self._objects:
            oid += 1
        return oid

    def feed(self, object_id: int, payload: bytes) -> None:
        if self.done or object_id in self._objects:
            return
        msg = decode(payload)
        if msg is None:
            logger.warning(f"MCP: response {self.group}.{object_id} is not "
                           f"a JSON object; ignored")
            return
        if is_final(msg) and msg.get("id") != self.id:
            self.rejected += 1
            logger.warning(f"MCP: response id {msg.get('id')!r} in group "
                           f"{self.group} does not answer request "
                           f"{self.id!r}; ignored")
            return
        if (msg.get("method") == PROGRESS and self.token is not None
                and (msg.get("params") or {}).get("progressToken")
                != self.token):
            self.rejected += 1
            logger.warning(f"MCP: progress in group {self.group} carries "
                           f"another token; ignored")
            return
        self._objects[object_id] = msg
        self._deliver()

    def _deliver(self) -> None:
        objects = self._objects
        final = next((oid for oid in sorted(objects)
                      if is_final(objects[oid])), None)
        # Contiguous objects in order; once the final is here, the rest of
        # what came before it too (§3.3.1).
        for oid in sorted(o for o in objects if o > self._delivered):
            if final is None and oid != self._delivered + 1:
                break
            self._delivered = oid
            msg = objects[oid]
            if oid == final:
                self.future.set_result(msg)
                return
            if self.on_notification is not None:
                try:
                    self.on_notification(msg)
                except Exception:
                    logger.exception("MCP: on_notification raised")

    def fail(self, exc: BaseException) -> None:
        if not self.done:
            self.future.set_exception(exc)


def accept_publish(session: Any, msg: Any, on_object: Callable, *,
                   on_done: Optional[Callable] = None,
                   start_group: Optional[int] = None,
                   priority: int = 128) -> None:
    """Accept a peer's PUBLISH routed by register_publish_route(): its
    objects go to `on_object`, PUBLISH_DONE to `on_done`. `start_group`
    starts at that group's first object, which a relay serves from its
    cache; None starts after the PUBLISH's Largest Location. `priority`
    is the subscriber priority."""
    alias = msg.track_alias
    session.register_object_handler(alias, on_object)
    # Counts the streams that ended before this, as PUBLISH_DONE does.
    session._bind_track_alias(alias, msg.request_id)
    if on_done is not None:
        session.register_publish_done_handler(msg.request_id, on_done)
    if start_group is None:
        session.publish_ok(msg, forward=1, priority=priority)
    else:
        session.publish_ok(msg, forward=1, priority=priority,
                           filter_type=FilterType.ABSOLUTE_START,
                           start_group=start_group, start_object=0)
