"""MSF broadcast orchestration — one session, many tracks.

MediaPublisher publishes the catalog track plus LOC media tracks and
demuxes relay control messages to the right track (PublishedTrack's own
handler registration assumes one track per session and clobbers).
MediaSubscriber consumes the catalog, then subscribes the media tracks
it describes.

Catalog wire placement (msf-01 §5): each update is one object in
subgroup 0; Object 0 of a group is a complete independent catalog,
higher objects are deltas; a new independent catalog starts a new group.
"""
from __future__ import annotations

import asyncio
from typing import Any, Callable, Dict, NamedTuple, Optional

from ..messages import SubgroupHeader
from ..track import PublishedTrack, TrackState
from ..types import (
    MOQTMessageType, MOQTRequestError, ObjectStatus, RequestErrorCode,
    StreamResetCode,
)
from ..utils.logger import get_logger
from .catalog import (
    Catalog, CatalogError, CATALOG_TRACK_NAME, MEDIA_PACKAGINGS,
    PACKAGING_LOC, PACKAGING_LOCMAF, PACKAGING_MPEG2TS,
)
from .loc import LocTrackPublisher, LocTrackSubscriber
from .locmaf import (
    LocmafError, LocmafTrackSubscriber, SUPPORTED_LOCMAF_VERSIONS,
    TrackContext,
)
from .msfts import MsftsError, MsftsTrack, MsftsTrackSubscriber

logger = get_logger(__name__)

# §5.2: the catalog track SHOULD outrank every track it describes.
# MoQT priority is ascending-urgency (lower = more urgent).
CATALOG_PUBLISHER_PRIORITY = 64
# Audio outranks video: a video group's long stream must not hold audio.
AUDIO_PUBLISHER_PRIORITY = 64
VIDEO_PUBLISHER_PRIORITY = 128
_DEFAULT_PUBLISHER_PRIORITY = 128

# Catalog history kept for FETCH: players fetch the catalog.
CATALOG_FETCH_HISTORY = 64 << 10


class SharedGroup(NamedTuple):
    """A catalog group opened on every publisher of a fan-out."""
    group_id: int
    payload: bytes


class CatalogTrackPublisher(PublishedTrack):
    """Publishes the "catalog" track: the current independent catalog
    opens each group; queued deltas follow as Objects >= 1.

    One emitter serves the current subscription. It sends nothing at
    Forward State 0 (§5.1), opens a new group with the current catalog
    when forwarding resumes, and is cancelled with its open stream reset
    when the subscription ends (§5.1.1); the next SUBSCRIBE starts a new
    one. Group IDs continue across subscriptions.

    With `shared` set, a fan-out numbers the groups: it opens each one on
    every publisher serving it (open_shared), so a group holds the same
    object on every relay; the emitter asks it for a group where it would
    open one itself.
    """

    # Queued when forwarding resumes: send the current catalog.
    _RESUME = object()

    def __init__(self, session, namespace: str, catalog: Optional[Catalog]):
        super().__init__(session, namespace, CATALOG_TRACK_NAME,
                         priority=CATALOG_PUBLISHER_PRIORITY,
                         fetch_history_bytes=CATALOG_FETCH_HISTORY)
        self.catalog = catalog
        # The catalog track has content by construction: the current
        # independent catalog is emitted as (0, 0) on first demand, so
        # SUBSCRIBE_OK must say ContentExists even before generation.
        self._largest = (0, 0)
        self._updates: asyncio.Queue = asyncio.Queue()
        # A relay holding later groups would read a restarted 0 as stale.
        self._next_group = 0
        self._emitter: Optional[asyncio.Task] = None
        # The fan-out that opens this track's groups; see open_shared.
        self.shared: Optional[Any] = None

    @property
    def next_group(self) -> int:
        """Group ID the next independent catalog opens."""
        return self._next_group

    @next_group.setter
    def next_group(self, group_id: int) -> None:
        self._next_group = group_id

    def _serving(self) -> bool:
        return self._emitter is not None and not self._emitter.done()

    def open_shared(self, group: SharedGroup) -> None:
        """Open `group` as every publisher of the fan-out does; one not
        serving, or at Forward State 0, only numbers on past it."""
        self._next_group = max(self._next_group, group.group_id + 1)
        if self._serving():
            self._updates.put_nowait(group)

    def _fold(self, update: Catalog) -> None:
        """Make `update` part of the current catalog without sending it."""
        if update.is_delta:
            self.catalog.apply(update)
        else:
            self.catalog = update

    async def publish_catalog(self, catalog: Catalog) -> None:
        """Queue a new independent catalog (starts a new group). While no
        subscription is served it supersedes everything queued, so a
        periodic refresh cannot grow the queue."""
        if self._serving():
            await self._updates.put(catalog)
            return
        finished = False
        while not self._updates.empty():
            finished |= self._updates.get_nowait() is None
        self.catalog = catalog
        if finished:
            self._updates.put_nowait(None)

    async def publish_delta(self, delta: Catalog) -> None:
        """Queue a delta update (next object in the current group)."""
        await self._updates.put(delta)

    async def finish(self) -> None:
        await self._updates.put(None)

    def _set_forward(self, sub, forward: Optional[int]) -> None:
        resumed = forward is not None and bool(forward) and not sub.forward
        super()._set_forward(sub, forward)
        if resumed and self._serving():
            self._updates.put_nowait(self._RESUME)

    async def _on_subscribe(self, session, msg):
        # One emitter serves the catalog: a second concurrent SUBSCRIBE on
        # the session is refused (d20 allows it, §3.1).
        if session._profile.param_table >= 20 and any(
                s.session is session and s.subscribers
                for s in self.subscriptions):
            session.subscribe_error(
                msg.request_id, error_code=RequestErrorCode.NOT_SUPPORTED,
                reason="catalog already subscribed in this session")
            return
        await super()._on_subscribe(session, msg)

    async def generate(self, session, track_alias: int):
        """Serve the catalog to the subscription under `track_alias`,
        replacing any earlier emitter."""
        if self._emitter is not None:
            self._emitter.cancel()
        task = asyncio.ensure_future(self._emit_loop(session, track_alias))
        self._emitter = task
        # Owned like a producer: the last subscriber leaving cancels it.
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _on_fetch(self, session, msg) -> None:
        """FETCH from the catalog objects published; before any was, the
        current catalog stands at (0, 0)."""
        if self._history is not None and not len(self._history):
            self._history.add(0, 0, self.catalog.to_json().encode(),
                              priority=self.priority)
        await super()._on_fetch(session, msg)

    async def _end_track(self, session, track_alias: int, header,
                         stream_id) -> None:
        """End of Track one past the last object on the open stream, else
        at the start of the next group on a new stream."""
        data = b""
        if stream_id is None:
            stream_id = await session.open_uni_stream()
            session.set_stream_priority(stream_id, self._stream_band(session))
            self._stream_count += 1
            header = SubgroupHeader(
                track_alias=track_alias, group_id=self._next_group,
                subgroup_id=0, publisher_priority=self.priority,
                prof=session._profile)
            self._next_group += 1
            data = header.serialize().data
        data += header.next_object(payload=b"", object_id=header.next_object_id,
                                   status=ObjectStatus.END_OF_TRACK).data
        session.stream_write(stream_id, data, end_stream=True)

    async def _emit_loop(self, session, track_alias: int):
        sub = self._sub_for(session)
        prof = session._profile
        header = None
        stream_id = None
        # Deltas may follow only in a group that has seen every update.
        can_append = False

        async def _emit(payload: bytes, new_group: bool,
                        group_id: Optional[int] = None):
            nonlocal header, stream_id
            if new_group:
                if stream_id is not None:
                    buf = header.end_group(object_id=header.next_object_id)
                    session.stream_write(stream_id, buf.data,
                                         end_stream=True)
                    stream_id = None
                stream_id = await session.open_uni_stream()
                session.set_stream_priority(stream_id,
                                            self._stream_band(session))
                self._stream_count += 1
                gid = self._next_group if group_id is None else group_id
                header = SubgroupHeader(
                    track_alias=track_alias, group_id=gid,
                    subgroup_id=0, publisher_priority=self.priority,
                    prof=prof)
                self._next_group = max(self._next_group, gid + 1)
                await session.stream_write_drain(stream_id,
                                                 header.serialize().data)
            buf = header.next_object(payload=payload)
            await session.stream_write_drain(stream_id, buf.data)
            self._remember(header.group_id, header._last_object_id, payload)
            self._total_sent += 1

        async def _emit_catalog():
            nonlocal can_append
            if self.shared is not None:
                self.shared.open_group()
                return
            # A joining subscriber needs a complete catalog first (§11.2).
            await _emit(self.catalog.to_json().encode(), new_group=True)
            can_append = True

        def _end_bare():
            # A FIN, no object: another relay may hold one at the next ID.
            nonlocal stream_id
            session.stream_write(stream_id, b"", end_stream=True)
            stream_id = None

        try:
            if sub.forward:
                await _emit_catalog()
            while True:
                update = await self._updates.get()
                if update is None:
                    break
                if update is self._RESUME:
                    if sub.forward:
                        await _emit_catalog()
                    continue
                if isinstance(update, SharedGroup):
                    if sub.forward:
                        await _emit(update.payload, new_group=True,
                                    group_id=update.group_id)
                    elif stream_id is not None:
                        _end_bare()
                    continue
                if not sub.forward:
                    # §5.1: no Objects at Forward State 0.
                    self._fold(update)
                    can_append = False
                    continue
                if update.is_delta and can_append:
                    await _emit(update.to_json().encode(), new_group=False)
                    self._fold(update)
                else:
                    self._fold(update)
                    await _emit_catalog()
        except asyncio.CancelledError:
            # §5.1.1: the subscription ended; reset its open stream.
            if stream_id is not None and session._close_err is None:
                session.stream_reset(stream_id, StreamResetCode.CANCELLED)
            raise
        except Exception as e:
            if session._close_err is None:
                logger.warning(f"Catalog: emitter stopped: {e}")
            return
        if sub.forward:
            try:
                await self._end_track(session, track_alias, header, stream_id)
            except Exception as e:
                logger.debug(f"Catalog: End of Track not sent: {e!r}")
        elif stream_id is not None and self.shared is not None:
            _end_bare()
        elif stream_id is not None:
            buf = header.end_group(object_id=header.next_object_id)
            session.stream_write(stream_id, buf.data, end_stream=True)
        self._send_publish_done(session)


class MediaPublisher:
    """Publishes an MSF broadcast: catalog + LOC media tracks on one
    session, with control demux by track name / request id.

    With `catalog` None no catalog track is published or served;
    `catalog_track` stays, unpublished, so callers need no special case."""

    def __init__(self, session, namespace: str,
                 catalog: Optional[Catalog]):
        from ..protocol import _MOQTSessionMixin
        self.session = session
        self.namespace = namespace
        self._ns = _MOQTSessionMixin._make_namespace_tuple(namespace)
        self.catalog_track = CatalogTrackPublisher(session, namespace,
                                                   catalog)
        self._by_name: Dict[str, PublishedTrack] = (
            {} if catalog is None else {CATALOG_TRACK_NAME: self.catalog_track})

    def add_track(self, track: LocTrackPublisher) -> LocTrackPublisher:
        """A track left at the default priority takes its media kind's."""
        if track.priority == _DEFAULT_PUBLISHER_PRIORITY:
            track.priority = (AUDIO_PUBLISHER_PRIORITY
                              if getattr(track, 'media_kind', None) == "audio"
                              else VIDEO_PUBLISHER_PRIORITY)
        self._by_name[track.trackname] = track
        return track

    async def start(self, announce_namespace: bool = False,
                    publish_track: bool = True, forward: int = 0) -> None:
        """Install the session-level demux over PublishedTrack's per-track
        handlers, then announce the broadcast.

        announce_namespace: one PUBLISH_NAMESPACE for the broadcast; the
        relay forwards subscriber SUBSCRIBEs per track.
        publish_track: PUBLISH every track (catalog first, §11.2).
        forward: initial Forward State in PUBLISH (§9.13). 0 sends no
        objects until PUBLISH_OK, SUBSCRIBE or an update carries
        forward=1; 1 starts immediately, and a peer's forward=0 pauses.
        """
        if not (announce_namespace or publish_track):
            raise ValueError("start(): need announce_namespace or "
                             "publish_track")
        self._started = dict(publish_track=publish_track, forward=forward)
        # Before any announcement: a SUBSCRIBE may overtake its reply.
        self.session.register_handler(
            MOQTMessageType.SUBSCRIBE, self._demux_subscribe)
        self.session.register_handler(
            MOQTMessageType.PUBLISH_OK, self._demux_publish_ok)
        self.session.register_handler(
            MOQTMessageType.SUBSCRIBE_UPDATE, self._demux_update)
        self.session.register_handler(
            MOQTMessageType.FETCH, self._demux_fetch)
        if not publish_track:
            # Set first: an early SUBSCRIBE moves it on to SUBSCRIBED.
            for track in self._by_name.values():
                track._sub_for(self.session).state = TrackState.ANNOUNCED
        if announce_namespace:
            await self.session.publish_namespace(
                namespace=self.namespace, wait_response=True)
            logger.info(f"MediaPublisher: announced '{self.namespace}'")
        if publish_track:
            for track in self._by_name.values():
                # The track may also serve other sessions; this is ours.
                await track.publish(publish_track=True, forward=forward,
                                    session=self.session)

    async def publish_track(self, track: PublishedTrack) -> None:
        """Offer a track added after start() as start() offered the
        others: PUBLISH, or held for a SUBSCRIBE under the announced
        namespace."""
        started = getattr(self, '_started', None)
        if started is None:
            return
        if started['publish_track']:
            await track.publish(publish_track=True, forward=started['forward'],
                                session=self.session)
        else:
            track._sub_for(self.session).state = TrackState.ANNOUNCED

    def remove_track(self, name: str) -> None:
        """Route nothing more to track `name`; a SUBSCRIBE for it is
        refused (DOES_NOT_EXIST)."""
        self._by_name.pop(name, None)

    def _track_for_request(self, request_id) -> Optional[PublishedTrack]:
        for track in self._by_name.values():
            if track.request_id == request_id:
                return track
        return None

    def _ours(self, namespace) -> bool:
        """`namespace` is this broadcast's: a relay also routes names under
        it here by prefix match (§2.4.2)."""
        return tuple(p.encode() if isinstance(p, str) else bytes(p)
                     for p in namespace or ()) == self._ns

    async def _demux_subscribe(self, session, msg) -> None:
        name = msg.track_name
        name = name.decode() if isinstance(name, bytes) else name
        if not self._ours(msg.track_namespace):
            session.subscribe_error(
                msg.request_id,
                RequestErrorCode.DOES_NOT_EXIST, "track not published here")
            return
        track = self._by_name.get(name)
        if track is None:
            logger.warning(f"MediaPublisher: SUBSCRIBE for unknown "
                           f"track {name!r}")
            session.subscribe_error(
                msg.request_id,
                RequestErrorCode.DOES_NOT_EXIST, "track not published here")
            return
        await track._on_subscribe(session, msg)

    async def _demux_publish_ok(self, session, msg) -> None:
        track = self._track_for_request(msg.request_id)
        if track is not None:
            await track._on_publish_ok(session, msg)

    async def _demux_fetch(self, session, msg) -> None:
        """Route a FETCH to its track, which serves it from the objects it
        has published; FETCH_OK's End is the end of that range."""
        track = None
        name = msg.track_name
        if name is not None and self._ours(msg.namespace):
            name = name.decode() if isinstance(name, bytes) else name
            track = self._by_name.get(name)
        if track is None and msg.joining_request_id is not None:
            track = next(
                (t for t in self._by_name.values()
                 if msg.joining_request_id in t._sub_for(session).subscribers),
                None)
        if track is None:
            session.fetch_error(
                request_id=msg.request_id,
                error_code=RequestErrorCode.DOES_NOT_EXIST,
                reason="track not published here")
            return
        await track._on_fetch(session, msg)

    async def _demux_update(self, session, msg) -> None:
        from ..messages import RequestUpdate
        # d16 REQUEST_UPDATE references the original request via
        # existing_request_id (its request_id is the update's own);
        # d18 dropped that field — its request_id IS the reference.
        rid = (msg.existing_request_id
               if isinstance(msg, RequestUpdate)
               and msg.existing_request_id is not None
               else msg.request_id)
        track = self._track_for_request(rid)
        if track is None:
            logger.warning(f"MediaPublisher: update for unknown "
                           f"request_id={rid}")
            return
        await track._on_request_update(session, msg)


class MediaSubscriber:
    """Consumes an MSF broadcast: reads the catalog track, then
    subscribes every LOC, CMAF, LOCMAF and mpeg2ts track it describes (a
    LOCMAF track only with a supported locmafVersion and an init, an
    mpeg2ts track only with valid MSFTS fields; its frames come in Group
    and Object order, see MsftsTrackSubscriber).

    on_frame(track_name, frame, group_id, object_id) receives media;
    on_arrival(track_name, msg, recv_us, group_id, subgroup_id, frame)
    sees every media-track object first (see LocTrackSubscriber);
    on_catalog(catalog) fires on every independent catalog or applied
    delta. `timestamp_errors` is each media track's
    SubscribedTrack policy; `repair_s` each mpeg2ts track's FETCH repair
    budget (see MsftsTrackSubscriber). A media track's Track Properties are its
    subscriber's (`tracks[name]`); `properties(name)` is the merged view.
    """

    def __init__(self, session, namespace: str, *,
                 on_frame: Optional[Callable] = None,
                 on_catalog: Optional[Callable] = None,
                 track_filter: Optional[Callable] = None,
                 discover: bool = False,
                 on_arrival: Optional[Callable] = None,
                 timestamp_errors: str = 'cancel',
                 repair_s: float = 0.0):
        self.session = session
        self.namespace = namespace
        self.timestamp_errors = timestamp_errors
        self.repair_s = repair_s
        # Treat `namespace` as a prefix and resolve it to the namespace
        # actually being published under it (§9.4), so a subscriber can
        # find a broadcast whose name it was never told.
        self.discover = discover
        self.on_frame = on_frame
        self.on_arrival = on_arrival
        self.on_catalog = on_catalog
        self.track_filter = track_filter or (lambda t: True)
        self.catalog: Optional[Catalog] = None
        # Location of the last catalog object applied; the joining FETCH
        # and the subscription can deliver the same or older ones late.
        self._catalog_at: Optional[tuple] = None
        self.tracks: Dict[str, LocTrackSubscriber] = {}
        self._have_catalog = asyncio.Event()

    def properties(self, name: str) -> Dict[int, Any]:
        """Merged Track Properties (0x0B unwrapped) of media track `name`;
        empty until its SUBSCRIBE_OK or PUBLISH arrives."""
        sub = self.tracks.get(name)
        return sub.properties if sub is not None else {}

    async def start(self, timeout: float = 10.0) -> Catalog:
        """Join the catalog track (SUBSCRIBE + joining FETCH, msf-01 §5
        — a late joiner needs the relay-cached complete catalog), await
        the first one, subscribe its media tracks. When the peer can't
        serve the fetch the subscription alone carries the catalog."""
        if self.discover:
            await self._resolve_namespace(timeout)
        self.session.on_fetch_object = self._on_catalog_fetch_object
        sub_msg, fetch_msg = await self.session.join(
            self.namespace, CATALOG_TRACK_NAME, joining_start=0,
            on_object=self._on_catalog_object)
        sub_ok = await self.session._await_response(sub_msg.request_id)
        alias = getattr(sub_ok, 'track_alias', None)
        if alias is not None:
            self.session.register_object_handler(
                alias, self._on_catalog_object)
        try:
            # From d20 the fill rides the SUBSCRIBE, already answered.
            if fetch_msg.request_id != sub_msg.request_id:
                await self.session._await_response(fetch_msg.request_id)
        except MOQTRequestError as e:
            # Resubscribing would be a duplicate subscription (§5.1).
            logger.warning(
                f"MediaSubscriber: catalog joining FETCH refused ({e}); "
                f"keeping the subscription. msf-01 §5 requires the fetch, "
                f"and without it only a catalog still being republished "
                f"will arrive — a late joiner to a settled broadcast gets "
                f"nothing")
        await asyncio.wait_for(self._have_catalog.wait(), timeout)
        await self._subscribe_media()
        return self.catalog

    async def _resolve_namespace(self, timeout: float) -> None:
        """Resolve `self.namespace` from a prefix to the namespace being
        published under it.

        Two-level discovery only (d18): SUBSCRIBE_NAMESPACE reports the
        NAMESPACEs under a prefix. Before that a prefix subscription is
        answered with a PUBLISH per track instead, which names no
        namespace, so the prefix is left as given.
        """
        if not self.session._profile.two_level_discovery:
            logger.info(f"MediaSubscriber: draft "
                        f"{self.session.negotiated_draft} has no namespace "
                        f"discovery; using '{self.namespace}' as given")
            return
        await self.session.subscribe_namespace(
            namespace_prefix=self.namespace, wait_response=True)
        ns_msg = await self.session.await_namespace(timeout=timeout)
        suffix = tuple(p.decode() if isinstance(p, bytes) else p
                       for p in (ns_msg.namespace_suffix or ()))
        full = '/'.join(p for p in (self.namespace, *suffix) if p)
        if full != self.namespace:
            logger.info(f"MediaSubscriber: discovered '{full}' under "
                        f"prefix '{self.namespace}'")
        self.namespace = full

    def _on_catalog_fetch_object(self, msg, size, ts,
                                 request_id) -> None:
        self._on_catalog_object(msg, size, ts, None, None)

    def _on_catalog_object(self, msg, size, ts, group_id,
                           subgroup_id) -> None:
        # End-of-group / end-of-track markers carry no catalog.
        if getattr(msg, "status", None) not in (None, ObjectStatus.NORMAL):
            return
        at = (msg.group_id if group_id is None else group_id, msg.object_id)
        if self._catalog_at is not None and at <= self._catalog_at:
            return
        try:
            update = Catalog.from_json(bytes(msg.payload).decode())
        except Exception as e:
            logger.error(f"MediaSubscriber: bad catalog object: {e}")
            return
        if update.is_delta:
            if self.catalog is None:
                logger.warning("MediaSubscriber: delta before any "
                               "independent catalog — dropped")
                return
            self.catalog.apply(update)
        else:
            self.catalog = update
        self._catalog_at = at
        if self.on_catalog:
            self.on_catalog(self.catalog)
        self._have_catalog.set()

    def _locmaf_init(self, entry) -> Optional[bytes]:
        """The CMAF header of a LOCMAF track this subscriber can decode,
        else None: a track of an unsupported locmafVersion must not be
        subscribed."""
        if entry.locmafVersion not in SUPPORTED_LOCMAF_VERSIONS:
            logger.warning(f"MediaSubscriber: skipping {entry.name!r} "
                           f"(locmafVersion={entry.locmafVersion!r})")
            return None
        try:
            init = self.catalog.resolve_init(entry)
        except CatalogError as e:
            init = None
            logger.warning(f"MediaSubscriber: {entry.name!r}: {e}")
        if init is None:
            logger.warning(f"MediaSubscriber: skipping {entry.name!r} "
                           f"(locmaf track without an init)")
            return None
        try:
            TrackContext.from_init(init)
        except LocmafError as e:
            logger.warning(f"MediaSubscriber: skipping {entry.name!r}: {e}")
            return None
        return init

    async def _subscribe_media(self) -> None:
        for entry in list(self.catalog.tracks):
            await self.subscribe_track(entry)

    async def subscribe_track(self, entry) -> Optional[LocTrackSubscriber]:
        """Subscribe one catalog track, as start() does each: None when
        it is not media this subscriber reads, already subscribed, or
        refused by `track_filter`."""
        ts = None
        if entry.packaging == PACKAGING_MPEG2TS:
            try:
                ts = MsftsTrack.from_entry(entry)
            except MsftsError as e:
                logger.warning(f"MediaSubscriber: skipping {e}")
                return None
        elif entry.packaging not in MEDIA_PACKAGINGS:
            logger.info(f"MediaSubscriber: skipping {entry.name!r} "
                        f"(packaging={entry.packaging!r})")
            return None
        if entry.name in self.tracks:
            return None
        init = None
        if entry.packaging == PACKAGING_LOCMAF:
            init = self._locmaf_init(entry)
            if init is None:
                return None
        if not self.track_filter(entry):
            return None
        name = entry.name

        def on_frame(f, gid, oid, _n=name):
            return self.on_frame and self.on_frame(_n, f, gid, oid)

        def on_arrival(m, rx, gid, sg, f, _n=name):
            return self.on_arrival and self.on_arrival(_n, m, rx, gid,
                                                       sg, f)
        callbacks = dict(on_frame=on_frame, on_arrival=on_arrival,
                         timestamp_errors=self.timestamp_errors)
        namespace = entry.namespace or self.namespace
        if ts is not None:
            sub = MsftsTrackSubscriber(
                self.session, namespace, name, packet_size=ts.packet_size,
                on_frame=on_frame, on_arrival=on_arrival,
                timestamp_errors=self.timestamp_errors,
                repair_s=self.repair_s)
        elif init is not None:
            sub = LocmafTrackSubscriber(self.session, namespace, name,
                                        init=init, **callbacks)
        else:
            sub = LocTrackSubscriber(self.session, namespace, name,
                                     **callbacks)
        if entry.packaging == PACKAGING_LOC:
            # cmaf init is a CMAF header consumed by the sink, not
            # decoder extradata — leave config unset there.
            init = self.catalog.resolve_init(entry)
            if init is not None:
                sub.set_config(init)
        # Registered first: its objects can arrive before subscribe()
        # returns.
        self.tracks[name] = sub
        try:
            await sub.subscribe()
        except BaseException:
            self.tracks.pop(name, None)
            raise
        return sub
