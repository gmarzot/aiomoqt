"""The MCP client's side of draft-jennings-agentproto-mcp-over-moqt-01.

McpMoqtClient derives its client ID (§2.2), sends SUBSCRIBE_TRACKS for its
client scope and subscribes to the catalog with a fill (§3.2), then sends
each request on the pair its method names: tools/call on the tool's,
prompts/get on the prompt's, everything else on control (§2.4-2.6).
Responses match their request by JSON-RPC id within the request's group
(§3.3). Each request carries its protocol version and client capabilities
in _meta (§1.3). After reconnect() on a new session, calls still in flight
finish from the response tracks' fill (§3.4); nothing is sent again.
"""
from __future__ import annotations

import asyncio
from typing import Any, Callable, Dict, Optional, Set, Tuple

from ...messages.params import D20ParamType, LocationFilter
from ...context import canonical_request_error
from ...types import MOQTRequestError, RequestErrorCode
from ...utils.logger import get_logger
from .names import (
    CATALOG, REQUEST, RESPONSE, Field, Namespace, as_field, client_scope,
    control_namespace, parse_client_namespace, prompt_namespace,
    random_client_id, server_scope, tool_namespace,
)
from .names import client_id as derive_client_id
from .server import UNSUPPORTED_PROTOCOL_VERSION
from .pairs import (
    PRIORITY_CATALOG, PRIORITY_PAIRS, RETAIN_MS, McpError, PendingCall,
    RequestTrack, accept_publish, decode, require_draft,
)

logger = get_logger(__name__)

_FILL = D20ParamType.FILL_PARAMETERS
_LOCATION_FILTER = D20ParamType.LOCATION_FILTER
_RENDEZVOUS_TIMEOUT = 0x04
# How long a relay holds a SUBSCRIBE for a track not yet published.
RENDEZVOUS_MS = 30_000
DEFAULT_TIMEOUT_S = 60.0
# Per-request _meta keys of MCP (§1.3, §13.2).
PROTOCOL_VERSION_META = "io.modelcontextprotocol/protocolVersion"
CLIENT_CAPABILITIES_META = "io.modelcontextprotocol/clientCapabilities"
# Sent when neither the caller nor a catalog names a version.
PROTOCOL_VERSION = "2026-07-28"


class McpMoqtClient:
    """One client of one MCP server over MoQT.

    `key` derives the client ID (§2.2); without it, `client_id` is used,
    else a random one. Ids of concurrent requests must differ.
    `protocol_version` and `capabilities` go in each request's _meta
    unless the request sets them; without `protocol_version`, the newest
    version the catalog lists, else the newest a -32022 answer listed.
    """

    def __init__(self, session: Any, server_id: Field, *,
                 key: Optional[bytes] = None,
                 client_id: Optional[Field] = None,
                 retain_ms: int = RETAIN_MS,
                 timeout: float = DEFAULT_TIMEOUT_S,
                 on_catalog: Optional[Callable[[Dict[str, Any]], Any]] = None,
                 protocol_version: Optional[str] = None,
                 capabilities: Optional[Dict[str, Any]] = None):
        self.session = session
        self.server_id = as_field(server_id)
        if key is not None:
            self.client_id = derive_client_id(key, self.server_id)
        elif client_id is not None:
            self.client_id = as_field(client_id)
        else:
            self.client_id = random_client_id()
        self.scope = client_scope(self.server_id, self.client_id)
        self.retain_ms = retain_ms
        self.timeout = timeout
        self.on_catalog = on_catalog
        self.protocol_version = protocol_version
        self.capabilities = dict(capabilities or {})
        # Response tracks subscribed explicitly on this session, when the
        # relay refused the prefix subscription as too large; else None.
        self._explicit: Optional[Set[Namespace]] = None
        self._requests: Dict[Namespace, RequestTrack] = {}
        self._calls: Dict[Tuple[Namespace, int], PendingCall] = {}
        self._by_id: Dict[Any, Tuple[Namespace, int]] = {}
        self._catalog: Optional[Dict[str, Any]] = None
        # Versions a -32022 answer listed, for requests before a catalog.
        self._server_versions: Optional[list] = None
        self._catalog_group = -1
        self._catalog_event = asyncio.Event()
        self._closed = False

    # -- session ----------------------------------------------------

    async def start(self) -> None:
        """§3.2 on the session: SUBSCRIBE_TRACKS for the client scope, the
        catalog subscribed with a fill; returns with the current catalog
        once there is one."""
        require_draft(self.session)
        await self._open(self.session)

    async def reconnect(self, session: Any) -> None:
        """Carry on over a new session (§3.4): the same client scope, so
        responses still in flight arrive through its fill."""
        require_draft(session)
        self.session = session
        await self._open(session)

    async def _open(self, session: Any) -> None:
        session.register_publish_route(self.scope, self._on_publish)
        self._explicit = None
        try:
            await session.subscribe_tracks(self.scope, wait_response=True,
                                           on_skipped=self._on_skipped)
        except MOQTRequestError as exc:
            if canonical_request_error(exc.error_code, session._profile) \
                    != RequestErrorCode.NAMESPACE_TOO_LARGE:
                session.unregister_publish_route(self.scope)
                raise McpError(f"SUBSCRIBE_TRACKS refused: {exc}",
                               code=exc.error_code,
                               reason=exc.reason) from exc
            logger.info(f"MCP: SUBSCRIBE_TRACKS refused as too large "
                        f"({exc.reason}); subscribing to each response track")
            self._explicit = set()
            for ns in {pair for (pair, _), call in self._calls.items()
                       if not call.done}:
                self._subscribe_response(ns)
        await self._subscribe_catalog(session)

    def close(self) -> None:
        """End the request tracks and fail the calls in flight."""
        self._closed = True
        self.session.unregister_publish_route(self.scope)
        for track in self._requests.values():
            if track.session is self.session:
                track.end()
        for call in list(self._calls.values()):
            call.fail(McpError("client closed"))

    # -- catalog ----------------------------------------------------

    @property
    def catalog(self) -> Optional[Dict[str, Any]]:
        """The newest catalog (§4.1), None before the first."""
        return self._catalog

    async def wait_catalog(self, timeout: Optional[float] = None
                           ) -> Dict[str, Any]:
        await asyncio.wait_for(self._catalog_event.wait(),
                               self.timeout if timeout is None else timeout)
        assert self._catalog is not None
        return self._catalog

    async def fetch_catalog(self) -> Dict[str, Any]:
        """FETCH the catalog's latest group (§4.1), without subscribing:
        TRACK_STATUS names the group."""
        session = self.session
        ns = server_scope(self.server_id)
        got: Dict[int, Any] = {}
        try:
            status = await session.track_status(ns, CATALOG,
                                                wait_response=True)
            largest = session._reply_largest(status)
            if largest is None:
                raise McpError("the catalog has no version yet")
            ok = await session.fetch(
                ns, CATALOG, subscriber_priority=PRIORITY_CATALOG,
                location_filter=LocationFilter.absolute(
                    largest[0], 0, largest[0]),
                on_object=lambda obj, *_: got.__setitem__(
                    obj.group_id, (obj.object_id, bytes(obj.payload))),
                wait_response=True)
        except MOQTRequestError as exc:
            raise McpError(f"catalog FETCH refused: {exc}",
                           code=exc.error_code, reason=exc.reason) from exc
        await self.session.await_fetch_done(ok.request_id, self.timeout)
        for group in sorted(got, reverse=True):
            doc = decode(got[group][1])
            if doc is not None:
                self._take_catalog(group, doc)
                return doc
        raise McpError("catalog FETCH returned no catalog")

    async def _subscribe_catalog(self, session: Any) -> None:
        msg = session.subscribe(
            server_scope(self.server_id), CATALOG, priority=PRIORITY_CATALOG,
            location_filter=LocationFilter.next_object(),
            parameters={_FILL: {_LOCATION_FILTER: LocationFilter.relative(1)},
                        _RENDEZVOUS_TIMEOUT: RENDEZVOUS_MS},
            on_object=lambda obj, _n, _ts, group, _sg: self._on_catalog(
                group, obj.object_id, obj.payload),
            wait_response=False)
        session.register_fetch_object_handler(
            msg.request_id, lambda obj, *_: self._on_catalog(
                obj.group_id, obj.object_id, obj.payload))
        try:
            ok = await session._await_routed(msg.request_id)
        except MOQTRequestError as exc:
            raise McpError(f"catalog SUBSCRIBE refused: {exc}",
                           code=exc.error_code, reason=exc.reason) from exc
        if session._reply_largest(ok) is not None:
            # The fill carries the current version.
            await session.await_fetch_done(msg.request_id, self.timeout)

    def _on_catalog(self, group: int, object_id: int, payload: bytes) -> None:
        if object_id != 0 or not payload:
            return
        doc = decode(payload)
        if doc is None:
            logger.warning(f"MCP: catalog group {group} is not a JSON object")
            return
        self._take_catalog(group, doc)

    def _take_catalog(self, group: int, doc: Dict[str, Any]) -> None:
        if group <= self._catalog_group:
            return
        self._catalog_group = group
        self._catalog = doc
        self._catalog_event.set()
        if self.on_catalog is not None:
            try:
                self.on_catalog(doc)
            except Exception:
                logger.exception("MCP: on_catalog raised")

    # -- requests ---------------------------------------------------

    def namespace_for(self, message: Dict[str, Any]) -> Namespace:
        """The pair a request goes on (§2.4-2.6)."""
        method = message.get("method")
        name = (message.get("params") or {}).get("name")
        if method in ("tools/call", "prompts/get"):
            if not isinstance(name, str) or not name:
                raise McpError(f"{method} needs params.name")
            make = tool_namespace if method == "tools/call" else \
                prompt_namespace
            return make(self.server_id, self.client_id, name)
        return control_namespace(self.server_id, self.client_id)

    async def call(self, message: Dict[str, Any], *,
                   on_notification: Optional[Callable] = None,
                   timeout: Optional[float] = None) -> Dict[str, Any]:
        """Send one JSON-RPC request and return its response message.
        Notifications in its response group, progress among them, go to
        `on_notification` in order. A timeout cancels the request.
        `message` is sent with the _meta protocol version and client
        capabilities it lacks. Answered -32022 for a version the client
        chose, it is sent once more under the newest the answer lists."""
        if self._closed:
            raise McpError("client closed")
        rid = message.get("id")
        if rid is None or not isinstance(message.get("method"), str):
            raise McpError("a request needs a method and an id")
        if rid in self._by_id:
            raise McpError(f"request id {rid!r} is in flight")
        chosen = (self.protocol_version is None
                  and PROTOCOL_VERSION_META not in _meta_of(message))
        resp = await self._send(message, on_notification, timeout)
        if chosen:
            versions = _unsupported_listed(resp)
            if versions:
                self._server_versions = versions
                resp = await self._send(message, on_notification, timeout)
        return resp

    async def _send(self, message: Dict[str, Any],
                    on_notification: Optional[Callable],
                    timeout: Optional[float]) -> Dict[str, Any]:
        rid = message.get("id")
        ns = self.namespace_for(message)
        message = self._with_meta(message)
        track = await self._request_track(ns)
        group = track.request(message)
        call = PendingCall(message, group, on_notification)
        key = (ns, group)
        self._calls[key] = call
        self._by_id[rid] = key
        try:
            return await asyncio.wait_for(
                asyncio.shield(call.future),
                self.timeout if timeout is None else timeout)
        except (asyncio.TimeoutError, TimeoutError):
            self.cancel(rid, "timeout")
            raise McpError(f"request {rid!r} timed out") from None
        finally:
            self._calls.pop(key, None)
            self._by_id.pop(rid, None)

    def _with_meta(self, message: Dict[str, Any]) -> Dict[str, Any]:
        """A copy of `message` whose params._meta has the protocol version
        and client capabilities, the caller's own kept."""
        params = message.get("params")
        params = dict(params) if isinstance(params, dict) else {}
        meta = params.get("_meta")
        meta = dict(meta) if isinstance(meta, dict) else {}
        meta.setdefault(PROTOCOL_VERSION_META, self._version())
        meta.setdefault(CLIENT_CAPABILITIES_META, self.capabilities)
        params["_meta"] = meta
        return dict(message, params=params)

    def _version(self) -> str:
        if self.protocol_version is not None:
            return self.protocol_version
        listed = (self._catalog or {}).get("supportedVersions")
        if isinstance(listed, list):
            versions = [v for v in listed if isinstance(v, str)]
            if versions:
                return max(versions)
        if self._server_versions:
            return max(self._server_versions)
        return PROTOCOL_VERSION

    def cancel(self, request_id: Any, reason: Optional[str] = None) -> bool:
        """§3.3.3: cancel a request in flight; its response then ends with
        an error, or its result if the work already finished."""
        key = self._by_id.get(request_id)
        if key is None:
            return False
        ns, group = key
        track = self._requests.get(ns)
        if track is None or track.session is not self.session:
            track = self._new_request_track(ns)
            asyncio.ensure_future(track.publish())
        track.cancel(group, request_id, reason)
        return True

    @property
    def in_flight(self) -> int:
        return len(self._calls)

    async def _request_track(self, ns: Namespace) -> RequestTrack:
        track = self._requests.get(ns)
        if track is not None and track.session is self.session:
            return track
        track = self._new_request_track(ns)
        self._subscribe_response(ns)
        await track.publish()
        return track

    def _new_request_track(self, ns: Namespace) -> RequestTrack:
        """A request track for `ns` on the current session, numbering on
        from the previous one."""
        old = self._requests.get(ns)
        track = RequestTrack(self.session, ns, REQUEST,
                             group=None if old is None else old.next_group,
                             retain_ms=self.retain_ms)
        if old is not None:
            track._next.update(old._next)
        self._requests[ns] = track
        return track

    # -- response tracks --------------------------------------------

    def _ours(self, ns: Namespace, name: bytes) -> bool:
        where = parse_client_namespace(self.server_id, ns)
        return (where is not None and where.client_id == self.client_id
                and name == RESPONSE)

    def _fill_from(self, ns: Namespace) -> Optional[Tuple[int, int]]:
        """Where a fill on `ns` starts: the first object a call in flight
        has not received."""
        starts = [(group, call.next_missing)
                  for (pair, group), call in self._calls.items()
                  if pair == ns and not call.done]
        return min(starts) if starts else None

    def _on_response(self, ns: Namespace, group: int, object_id: int,
                     payload: bytes) -> None:
        if not payload:
            return
        call = self._calls.get((ns, group))
        if call is not None:
            call.feed(object_id, bytes(payload))

    def _response_handlers(self, ns: Namespace):
        """(subscription, fill) object handlers for response track `ns`."""
        def live(obj, _n, _ts, group, _sg):
            self._on_response(ns, group, obj.object_id, obj.payload)

        def filled(obj, *_):
            self._on_response(ns, obj.group_id, obj.object_id, obj.payload)
        return live, filled

    def _subscribe_response(self, ns: Namespace) -> None:
        """Without a prefix subscription, SUBSCRIBE to the response track
        of `ns`, once a session."""
        if self._explicit is None or ns in self._explicit:
            return
        self._explicit.add(ns)
        asyncio.ensure_future(self._on_skipped(ns, RESPONSE))

    def _on_publish(self, msg: Any) -> None:
        session = self.session
        ns = tuple(bytes(f) for f in msg.track_namespace)
        if not self._ours(ns, bytes(msg.track_name)):
            session.subscribe_error(msg.request_id,
                                    RequestErrorCode.NOT_SUPPORTED,
                                    "not an MCP response track")
            return
        live, filled = self._response_handlers(ns)
        accept_publish(session, msg, live, priority=PRIORITY_PAIRS)
        start = self._fill_from(ns)
        if start is not None:
            upd = session.request_update(
                msg.request_id,
                parameters={_FILL: {_LOCATION_FILTER: LocationFilter.absolute(
                    *start)}})
            session.register_fetch_object_handler(upd.request_id, filled)

    async def _on_skipped(self, ns: Namespace, name: bytes) -> None:
        """§4.2: a response track the relay will not PUBLISH, or any when
        it refused the prefix as too large, is subscribed explicitly."""
        if not self._ours(ns, name):
            return
        session = self.session
        live, filled = self._response_handlers(ns)
        params: Dict[int, Any] = {_RENDEZVOUS_TIMEOUT: RENDEZVOUS_MS}
        start = self._fill_from(ns)
        if start is not None:
            params[_FILL] = {_LOCATION_FILTER: LocationFilter.absolute(*start)}
        msg = session.subscribe(ns, name, priority=PRIORITY_PAIRS,
                                location_filter=LocationFilter.next_object(),
                                parameters=params, on_object=live,
                                wait_response=False)
        if start is not None:
            session.register_fetch_object_handler(msg.request_id, filled)
        try:
            await session._await_routed(msg.request_id)
        except MOQTRequestError as exc:
            logger.warning(f"MCP: SUBSCRIBE to skipped response track "
                           f"refused: {exc}")

    def __repr__(self) -> str:
        return (f"McpMoqtClient({self.server_id.decode(errors='replace')}, "
                f"{self.client_id.decode(errors='replace')})")


def _meta_of(message: Dict[str, Any]) -> Dict[str, Any]:
    params = message.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    return meta if isinstance(meta, dict) else {}


def _unsupported_listed(resp: Any) -> Optional[list]:
    """The versions a -32022 answer lists, None for any other answer."""
    err = resp.get("error") if isinstance(resp, dict) else None
    if not isinstance(err, dict) or err.get("code") != UNSUPPORTED_PROTOCOL_VERSION:
        return None
    data = err.get("data")
    listed = data.get("supported") if isinstance(data, dict) else None
    if not isinstance(listed, list):
        return None
    versions = [v for v in listed if isinstance(v, str)]
    requested = data.get("requested")
    return versions if versions and requested not in versions else None
