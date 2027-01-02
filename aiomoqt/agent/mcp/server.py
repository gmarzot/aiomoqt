"""The MCP server's side of draft-jennings-agentproto-mcp-over-moqt-01.

McpMoqtServer publishes the catalog in the server scope (§2.3, §4) and
answers each client's request tracks with response tracks in its client
scope (§3.3). Through a relay it sends SUBSCRIBE_TRACKS for every client
scope (§3.2), and SUBSCRIBEs to a request track the relay answers with
PUBLISH_SKIPPED (§4.2); serving clients directly, each client's PUBLISH
reaches it. A request whose _meta names a protocol version the catalog's
supportedVersions lacks is answered with error -32022 (§3.6.3).
Requests run in `handler(client_id, message)`, which returns the final
JSON-RPC message, or is an async iterator of notifications ending with
it. Work outlives the request track's session (§3.3.1).
"""
from __future__ import annotations

import asyncio
import inspect
from collections import OrderedDict
from typing import Any, Callable, Dict, Optional, Tuple

from ...messages.params import LocationFilter
from ...types import MOQTRequestError, RequestErrorCode
from ...utils.logger import get_logger
from .names import (
    CATALOG, CONTROL, REQUEST, RESPONSE, TOOLS, ClientTrack,
    Field, Namespace, as_field, clients_prefix, parse_client_namespace,
    server_scope,
)
from .pairs import (
    CANCELLED, INTERNAL_ERROR, INVALID_PARAMS, INVALID_REQUEST, JSONRPC,
    PRIORITY_CATALOG, PRIORITY_PAIRS, REQUEST_CANCELLED, RETAIN_MS, PairTrack,
    ResponseTrack, accept_publish, decode, error_response, first_group,
    is_final, require_draft,
)

logger = get_logger(__name__)

Handler = Callable[[bytes, Dict[str, Any]], Any]

# Requests remembered per pair, for duplicates a relay replays.
SEEN_GROUPS = 1024
CATALOG_TTL_MS = 60 * 60 * 1000
PROTOCOL_VERSION_META = "io.modelcontextprotocol/protocolVersion"
# MCP's JSON-RPC error for a protocol version the server does not support.
UNSUPPORTED_PROTOCOL_VERSION = -32022


class _Work:
    __slots__ = ("request_id", "task", "cancelled")

    def __init__(self, request_id: Any):
        self.request_id = request_id
        self.task: Optional[asyncio.Task] = None
        self.cancelled = False


class _Link:
    """One MoQT session the server serves on: a relay, or one client."""

    def __init__(self, session: Any):
        self.session = session
        self.catalog: Optional[PairTrack] = None
        self.responses: Dict[Namespace, ResponseTrack] = {}


class McpMoqtServer:
    """One MCP server over MoQT, on one or more sessions."""

    def __init__(self, server_id: Field, handler: Handler, *,
                 catalog: Optional[Dict[str, Any]] = None,
                 retain_ms: int = RETAIN_MS):
        self.server_id = as_field(server_id)
        self.handler = handler
        self.retain_ms = retain_ms
        self._catalog = catalog
        self._catalog_group = first_group()
        self._links: Dict[int, _Link] = {}
        # Pair namespace -> group -> its work, newest last.
        self._requests: Dict[Namespace, "OrderedDict[int, _Work]"] = {}
        # Pair namespace -> group -> request id of a cancellation that
        # arrived before its request.
        self._early_cancels: Dict[Namespace, Dict[int, Any]] = {}
        self.requests_served = 0

    @property
    def catalog(self) -> Optional[Dict[str, Any]]:
        return self._catalog

    async def attach(self, session: Any, *, via_relay: bool = True) -> None:
        """Serve on `session`. `via_relay`: PUBLISH the catalog and send
        SUBSCRIBE_TRACKS for every client scope; otherwise the session is
        one client's, which PUBLISHes its request tracks to us and
        SUBSCRIBEs the catalog."""
        require_draft(session)
        link = _Link(session)
        self._links[id(session)] = link
        ttl = (self._catalog or {}).get("ttlMs", CATALOG_TTL_MS)
        link.catalog = PairTrack(session, server_scope(self.server_id),
                                 CATALOG, retain_ms=int(ttl),
                                 priority=PRIORITY_CATALOG)
        if self._catalog is not None:
            link.catalog.put(self._catalog_group, self._catalog)
        session.register_publish_route(
            clients_prefix(self.server_id),
            lambda msg: self._on_publish(link, msg))
        if via_relay:
            await link.catalog.publish()
            await session.subscribe_tracks(
                clients_prefix(self.server_id), wait_response=True,
                on_skipped=lambda ns, name: self._on_skipped(link, ns, name))
        else:
            link.catalog.attach()
        logger.info(f"MCP: server {self.server_id.decode(errors='replace')} "
                    f"attached ({'relay' if via_relay else 'direct'})")

    def serve(self, server: Any) -> None:
        """Serve each client session `server` (a MOQTServer) accepts."""
        def _adopt(session):
            task = asyncio.ensure_future(self.attach(session, via_relay=False))
            task.add_done_callback(_attached)
            session._moqt_session_closed.add_done_callback(
                lambda _f: self._links.pop(id(session), None))

        def _attached(task):
            if not task.cancelled() and task.exception() is not None:
                logger.warning(f"MCP: session not served: {task.exception()}")
        server.register_session_handler(_adopt)

    def set_catalog(self, catalog: Dict[str, Any]) -> None:
        """Publish a new catalog version (§4.3): a new group on every
        session's catalog track."""
        self._catalog = catalog
        self._catalog_group = max(self._catalog_group + 1, first_group())
        for link in self._links.values():
            if link.catalog is not None:
                link.catalog.put(self._catalog_group, catalog)

    def detach(self, session: Any) -> None:
        """Stop serving on `session`; its tracks end. Running work keeps
        its results for a session that serves the same pair later."""
        link = self._links.pop(id(session), None)
        if link is None:
            return
        session.unregister_publish_route(clients_prefix(self.server_id))
        for track in (link.catalog, *link.responses.values()):
            if track is not None:
                track.end()

    def close(self) -> None:
        for link in list(self._links.values()):
            self.detach(link.session)
        for works in self._requests.values():
            for work in works.values():
                if work.task is not None and not work.task.done():
                    work.task.cancel()

    # -- request tracks ---------------------------------------------

    async def _on_publish(self, link: _Link, msg: Any) -> None:
        session = link.session
        ns = tuple(bytes(f) for f in msg.track_namespace)
        where = parse_client_namespace(self.server_id, ns)
        if where is None or bytes(msg.track_name) != REQUEST:
            session.subscribe_error(msg.request_id,
                                    RequestErrorCode.NOT_SUPPORTED,
                                    "not an MCP request track")
            return
        await self._response_track(link, ns)
        # A relay's PUBLISH reports a Largest: requests published before
        # we attached come from its cache (§5.1.1).
        cached = getattr(msg, "largest_group_id", None) is not None
        accept_publish(session, msg, self._request_handler(link, ns, where),
                       start_group=0 if cached else None,
                       priority=PRIORITY_PAIRS)

    async def _on_skipped(self, link: _Link, ns: Namespace,
                          name: bytes) -> None:
        """§4.2: a request track the relay will not PUBLISH is subscribed
        explicitly, from group 0 so cached requests come first."""
        where = parse_client_namespace(self.server_id, ns)
        if where is None or name != REQUEST:
            return
        await self._response_track(link, ns)
        try:
            await link.session.subscribe(
                ns, name, priority=PRIORITY_PAIRS,
                location_filter=LocationFilter.absolute(0),
                on_object=self._request_handler(link, ns, where),
                wait_response=True)
        except MOQTRequestError as exc:
            logger.warning(f"MCP: SUBSCRIBE to skipped request track "
                           f"refused: {exc}")

    async def _response_track(self, link: _Link,
                              ns: Namespace) -> ResponseTrack:
        rt = link.responses.get(ns)
        if rt is None:
            rt = link.responses[ns] = ResponseTrack(
                link.session, ns, RESPONSE, retain_ms=self.retain_ms)
            await rt.publish()
        return rt

    def _request_handler(self, link: _Link, ns: Namespace,
                         where: ClientTrack) -> Callable:
        return lambda obj, _n, _ts, group, _sg: self._on_request_object(
            link, ns, where, group, obj.object_id, obj.payload)

    def _on_request_object(self, link: _Link, ns: Namespace,
                           where: ClientTrack, group: int, object_id: int,
                           payload: bytes) -> None:
        if not payload:
            return
        msg = decode(payload)
        if msg is None:
            logger.warning(f"MCP: request {group}.{object_id} is not a JSON "
                           f"object; ignored")
            return
        works = self._requests.setdefault(ns, OrderedDict())
        work = works.get(group)
        if object_id == 0:
            if work is not None:
                return
            self._start(link, ns, where, group, msg, works)
        elif msg.get("method") == CANCELLED:
            rid = (msg.get("params") or {}).get("requestId")
            if work is None:
                self._early_cancels.setdefault(ns, {})[group] = rid
            elif work.request_id == rid:
                self._cancel(work)

    def _start(self, link: _Link, ns: Namespace, where: ClientTrack,
               group: int, msg: Dict[str, Any],
               works: "OrderedDict[int, _Work]") -> None:
        rid = msg.get("id")
        work = _Work(rid)
        works[group] = work
        while len(works) > SEEN_GROUPS:
            works.popitem(last=False)
        if not isinstance(msg.get("method"), str) or rid is None:
            return
        rt = link.responses[ns]
        refusal = self._refusal(where, msg) or self._version_refusal(msg)
        if refusal is not None:
            logger.info(f"MCP: refused {msg['method']} id={rid!r} in group "
                        f"{group}: {refusal[1]}")
            rt.respond(group, error_response(rid, *refusal))
            return
        logger.debug(f"MCP: {msg['method']} id={rid!r} group {group} from "
                     f"{where.client_id.decode(errors='replace')}")
        self.requests_served += 1
        work.task = asyncio.ensure_future(
            self._serve(rt, group, where.client_id, msg, work))
        early = self._early_cancels.get(ns, {}).pop(group, None)
        if early is not None and early == rid:
            self._cancel(work)

    def _version_refusal(self, msg: Dict[str, Any]
                         ) -> Optional[Tuple[int, str, Dict[str, Any]]]:
        """(code, message, data) when the request names a protocol version
        the catalog does not list; a request naming none is taken."""
        params = msg.get("params")
        meta = params.get("_meta") if isinstance(params, dict) else None
        if not isinstance(meta, dict) or PROTOCOL_VERSION_META not in meta:
            return None
        supported = (self._catalog or {}).get("supportedVersions")
        if not isinstance(supported, list):
            return None
        version = meta[PROTOCOL_VERSION_META]
        if isinstance(version, str) and version in supported:
            return None
        return (UNSUPPORTED_PROTOCOL_VERSION, "Unsupported protocol version",
                {"supported": list(supported), "requested": version})

    @staticmethod
    def _refusal(where: ClientTrack, msg: Dict[str, Any]):
        """(code, message) when the request does not belong on its track."""
        method = msg["method"]
        name = (msg.get("params") or {}).get("name")
        if where.kind == CONTROL:
            if method in ("tools/call", "prompts/get"):
                return INVALID_REQUEST, f"{method} goes on its own track"
            return None
        want = "tools/call" if where.kind == TOOLS else "prompts/get"
        if method != want:
            return INVALID_REQUEST, f"{method} on a {where.kind.decode()} track"
        if not isinstance(name, str) or name.encode() != where.name:
            return INVALID_PARAMS, (f"{where.kind.decode()[:-1]} {name!r} does "
                                    f"not match its track")
        return None

    @staticmethod
    def _cancel(work: _Work) -> None:
        if work.task is not None and not work.task.done():
            work.cancelled = True
            work.task.cancel()

    async def _serve(self, rt: ResponseTrack, group: int, client_id: bytes,
                     msg: Dict[str, Any], work: _Work) -> None:
        """Run the handler and publish what it returns into the group, the
        final result or error last."""
        rid = msg["id"]
        done = False

        def send(out: Dict[str, Any]) -> None:
            nonlocal done
            out = dict(out)
            out.setdefault("jsonrpc", JSONRPC)
            if is_final(out):
                out["id"] = rid
                done = True
            rt.respond(group, out)

        result = None
        try:
            result = self.handler(client_id, msg)
            if inspect.isawaitable(result):
                result = await result
            if hasattr(result, "__aiter__"):
                async for out in result:
                    send(out)
                    if done:
                        break
            elif result is not None:
                send(result)
            if not done:
                send(error_response(rid, INTERNAL_ERROR,
                                    "handler returned no result"))
        except asyncio.CancelledError:
            if not work.cancelled:
                raise
            task = asyncio.current_task()
            if task is not None:
                task.uncancel()
            logger.info(f"MCP: {msg['method']} id={rid!r} cancelled")
            if not done:
                send(error_response(rid, REQUEST_CANCELLED,
                                    "Request cancelled"))
        except Exception as exc:
            logger.warning(f"MCP: handler failed on {msg.get('method')}: "
                           f"{exc!r}")
            if not done:
                send(error_response(rid, INTERNAL_ERROR, str(exc)))
        finally:
            close = getattr(result, "aclose", None)
            if close is not None:
                await close()

    def __repr__(self) -> str:
        return (f"McpMoqtServer({self.server_id.decode(errors='replace')}, "
                f"links={len(self._links)})")

