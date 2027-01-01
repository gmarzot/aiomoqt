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
import contextlib
import copy
import time
from functools import partial
from typing import (
    Any, Callable, Dict, List, NamedTuple, Optional, Tuple, Union,
)

from ..context import profile_for
from ..delivery import StreamMapping
from ..messages import SubgroupHeader
from ..track import (
    SUBGROUP_DELIVERY_TIMEOUT, PublishedTrack, SubscribedTrack, TrackState,
)
from ..types import (
    MOQT_DEFAULT_PRIORITY, MOQTMessageType, MOQTRequestError, ObjectStatus,
    ParamType, RequestErrorCode,
    StreamResetCode, SubscribeDoneCode,
)
from ..utils.logger import get_logger, name_text
from ..utils.object_merge import (MIN_LOSS_SPAN_S, ArrivalClock,  # noqa: F401
                                 ObjectMerge)
from .catalog import (
    Catalog, CatalogError, CATALOG_TRACK_NAME, MEDIA_PACKAGINGS,
    PACKAGING_LOC, PACKAGING_LOCMAF, PACKAGING_MPEG2TS, is_msf01,
)
from .fec import (
    IMMUTABLE_PROPERTIES, REPAIR_PRIORITY, UNIT_OVERHEAD, Block,
    BlockDecoder, BlockEncoder, FecConfig, FecError, Unit,
    immutable_properties, symbols_for, unit,
)
from .loc import LocFrame, LocTrackPublisher, LocTrackSubscriber
from .locmaf import (
    LocmafError, LocmafTrackSubscriber, SUPPORTED_LOCMAF_VERSIONS,
    TrackContext,
)
from .msfts import (
    MsftsError, MsftsTrack, MsftsTrackPublisher, MsftsTrackSubscriber,
    _in_time, _srtt_s,
)
from .order import MediaClock, MediaOrder
from .tsplayout import ObjectLog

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


def set_delivery_timeout(track, ms: int):
    """Give `track` the publisher delivery timeout `ms` (0: none), object
    and subgroup alike, as its Track Properties carry it; returns it."""
    if ms:
        track.object_delivery_timeout = ms
        track.subgroup_delivery_timeout = ms
    return track


def delivery_timeout_params(session, ms: int) -> Dict[int, int]:
    """SUBSCRIBE parameters asking for delivery timeout `ms` (0: none):
    DELIVERY_TIMEOUT, and from d18 SUBGROUP_DELIVERY_TIMEOUT too."""
    if not ms:
        return {}
    params = {int(ParamType.DELIVERY_TIMEOUT): ms}
    if profile_for(session.negotiated_draft).vi64:
        params[SUBGROUP_DELIVERY_TIMEOUT] = ms
    return params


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

    With `catalog` None the track has no content yet: a SUBSCRIBE is
    accepted and the first catalog published is sent to it.
    """

    # Queued when forwarding resumes: send the current catalog.
    _RESUME = object()

    def __init__(self, session, namespace: str, catalog: Optional[Catalog]):
        super().__init__(session, namespace, CATALOG_TRACK_NAME,
                         priority=CATALOG_PUBLISHER_PRIORITY,
                         fetch_history_bytes=CATALOG_FETCH_HISTORY)
        self.catalog = catalog
        self._updates: asyncio.Queue = asyncio.Queue()
        # A relay holding later groups would read a restarted 0 as stale.
        self._next_group = 0
        self._emitter: Optional[asyncio.Task] = None
        # The fan-out that opens this track's groups; see open_shared.
        self.shared: Optional[Any] = None
        self._stand_in()

    def _stand_in(self) -> None:
        """Until the first group goes out the current catalog stands at
        (next_group, 0), so SUBSCRIBE_OK says ContentExists and a joining
        FETCH relative to Largest finds it."""
        if (self.catalog is not None and not self._total_sent
                and not (self._history is not None and len(self._history))):
            self._largest = (self._next_group, 0)

    @property
    def next_group(self) -> int:
        """Group ID the next independent catalog opens."""
        return self._next_group

    @next_group.setter
    def next_group(self, group_id: int) -> None:
        self._next_group = group_id
        self._stand_in()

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
        current catalog is put at (next_group, 0) and groups go on past
        it."""
        if (self.catalog is not None and self._history is not None
                and not len(self._history)):
            group = self._next_group
            self._history.add(group, 0, self.catalog.to_json().encode(),
                              priority=self.priority)
            self._note_largest(group, 0)
            self._next_group = group + 1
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
            if self.catalog is None:
                return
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
                logger.warning(f"CATALOG: emitter stopped: {e}")
            return
        if sub.forward:
            try:
                await self._end_track(session, track_alias, header, stream_id)
            except Exception as e:
                logger.debug(f"CATALOG: End of Track not sent: {e!r}")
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
    `catalog_track` stays, unpublished, so callers need no special case.
    expect_catalog() serves it ahead of its catalog."""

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
            logger.info(f"MEDIA: announced '{self.namespace}'")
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

    def expect_catalog(self) -> None:
        """Before start(), on a publisher made with no catalog: offer the
        catalog track with the others. A SUBSCRIBE for it is accepted and
        gets the catalog that add_catalog() brings."""
        self._by_name[CATALOG_TRACK_NAME] = self.catalog_track

    async def add_catalog(self, catalog: Catalog) -> None:
        """Serve `catalog` on the catalog track of a publisher made with
        none, offered as start() offered the other tracks."""
        track = self.catalog_track
        if track.shared is None:
            await track.publish_catalog(catalog)
        else:
            track.catalog = catalog
        if not track._serving():
            track._stand_in()
        if CATALOG_TRACK_NAME not in self._by_name:
            self._by_name[CATALOG_TRACK_NAME] = track
            await self.publish_track(track)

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
            logger.warning(f"MEDIA: SUBSCRIBE for unknown "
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
            logger.warning(f"MEDIA: update for unknown "
                           f"request_id={rid}")
            return
        await track._on_request_update(session, msg)


class MediaSubscriber:
    """Consumes an MSF broadcast: reads the catalog track, then
    subscribes every LOC, CMAF, LOCMAF and mpeg2ts track it describes (a
    LOCMAF track only with a supported LOCMAF version and an init, an
    mpeg2ts track only with valid MSFTS fields; its frames come in Group
    and Object order, subscribed directly from the head of the group
    open at its SUBSCRIBE, see MsftsTrackSubscriber `fill`).

    on_frame(track_name, frame, group_id, object_id) receives media;
    on_arrival(track_name, msg, recv_us, group_id, subgroup_id, frame)
    sees every media-track object first (see LocTrackSubscriber);
    on_catalog(catalog) fires on every independent catalog or applied
    delta; a closing one (isComplete, no tracks) sets isComplete on the
    current catalog, which keeps its tracks. `timestamp_errors` is each
    media track's SubscribedTrack policy; `repair_ms` each mpeg2ts track's FETCH repair
    budget (see MsftsTrackSubscriber). A media track's Track Properties are its
    subscriber's (`tracks[name]`); `properties(name)` is the merged view.
    `delivery_timeout_ms` (0 for none) goes in each media track's
    SUBSCRIBE as its object and subgroup delivery timeouts;
    `playout_deadline_ms` (default `delivery_timeout_ms`) is the budget of
    an mpeg2ts track's receiver deadline (MediaOrder). With
    `feeds` the tracks it carries come through its relays instead of
    `session`, which then carries only the catalog: MsftsFeeds the
    mpeg2ts track, MediaFeeds every media track. With feeds of several
    relays the catalog comes through each relay up (catalog_via()), the
    first copy of each object kept. With `fec` (experimental)
    an mpeg2ts track whose catalog entry declares reed-solomon repair is
    taken with its repair tracks (FecMsftsTrackSubscriber); not with
    `feeds`. With `resubscribe` a media track ended by PUBLISH_DONE
    TOO_FAR_BEHIND is subscribed again at the live edge on `session`
    (SubscribedTrack.resubscribe); not through `feeds`, nor with FEC.
    """

    def __init__(self, session, namespace: str, *,
                 on_frame: Optional[Callable] = None,
                 on_catalog: Optional[Callable] = None,
                 track_filter: Optional[Callable] = None,
                 discover: bool = False,
                 on_arrival: Optional[Callable] = None,
                 timestamp_errors: str = 'cancel',
                 repair_ms: int = 0,
                 feeds: Optional[Union["MsftsFeeds", "MediaFeeds"]] = None,
                 delivery_timeout_ms: int = 0,
                 playout_deadline_ms: Optional[int] = None,
                 fec: bool = False,
                 resubscribe: bool = False):
        self.session = session
        self.namespace = namespace
        self.fec = fec
        self.resubscribe = resubscribe
        self.timestamp_errors = timestamp_errors
        self.repair_ms = repair_ms
        self.delivery_timeout_ms = delivery_timeout_ms
        self.playout_deadline_ms = (delivery_timeout_ms
                                    if playout_deadline_ms is None
                                    else playout_deadline_ms)
        self.feeds = feeds
        # Treat `namespace` as a prefix and resolve it to the namespace
        # actually being published under it (§9.4), so a subscriber can
        # find a broadcast whose name it was never told.
        self.discover = discover
        self.on_frame = on_frame
        self.on_arrival = on_arrival
        self.on_catalog = on_catalog
        # For each mpeg2ts track subscribed: its log, and the playout delay
        # in ms when its output is paced (0: it is not).
        self.object_log: Optional[ObjectLog] = None
        self.playout_ms = 0
        self.track_filter = track_filter or (lambda t: True)
        self.catalog: Optional[Catalog] = None
        # Location of the last catalog object applied; the joining FETCH
        # and the subscription can deliver the same or older ones late.
        self._catalog_at: Optional[tuple] = None
        self._delta_warned = False
        self.tracks: Dict[str, LocTrackSubscriber] = {}
        self._have_catalog = asyncio.Event()
        # Sessions the catalog is joined through, their follow_catalog()
        # tasks, and each relay's last catalog refusal.
        self._via: list = []
        self._joining = False
        self.catalog_tasks: set = set()
        self.catalog_refusals: Dict[Any, Exception] = {}

    def through(self, feeds: "MediaFeeds", key) -> None:
        """Go on through `feeds`: each media track subscribed on
        `session` becomes its relay `key`'s (MsftsFeeds.adopt()), and a
        track subscribed later comes through it too. Not with `fec`."""
        self.feeds = feeds
        for track in self.tracks.values():
            again = track._resubscribing
            if again is not None and not again.done():
                again.cancel()
                feeds.adopt(track, key, subscribed=False)
            elif track.end is None and track.publish_done is None:
                feeds.adopt(track, key)

    def properties(self, name: str) -> Dict[int, Any]:
        """Merged Track Properties (0x0B unwrapped) of media track `name`;
        empty until its SUBSCRIBE_OK or PUBLISH arrives."""
        sub = self.tracks.get(name)
        return sub.properties if sub is not None else {}

    async def start(self, timeout: float = 10.0) -> Catalog:
        """Join the catalog track (_join_catalog), await the first
        catalog, subscribe its media tracks. With feeds of several relays
        it is joined through every relay up (catalog_via()), a refusal
        retried; else through `session`, a refusal raised."""
        if self.discover:
            await self._resolve_namespace(timeout)
        self._joining = True
        if self.feeds is not None and len(self.feeds.feeds) > 1:
            for f in list(self.feeds.feeds.values()):
                if f.session is not None:
                    self.catalog_via(f.session)
        else:
            self._via.append(self.session)
            await self._join_catalog(self.session)
        await asyncio.wait_for(self._have_catalog.wait(), timeout)
        await self._subscribe_media()
        return self.catalog

    def restart(self, session) -> None:
        """For another start(), on `session`, after one that failed."""
        self.session = session
        self._via.clear()
        self.tracks.clear()
        self.catalog = self._catalog_at = None
        self._have_catalog.clear()

    async def _join_catalog(self, session) -> None:
        """SUBSCRIBE + joining FETCH for the catalog through `session`
        (msf-01 §5: a late joiner needs the relay-cached complete
        catalog). Raises the SUBSCRIBE's refusal; when the peer can't
        serve the fetch the subscription alone carries the catalog."""
        sub_msg, fetch_msg = await session.join(
            self.namespace, CATALOG_TRACK_NAME, joining_start=0,
            on_object=self._on_catalog_object)
        session.register_fetch_object_handler(
            fetch_msg.request_id, self._on_catalog_fetch_object)
        try:
            sub_ok = await session._await_response(sub_msg.request_id)
        except MOQTRequestError:
            # Take the FETCH's reply too, so a retried refusal leaves
            # nothing pending.
            if fetch_msg.request_id != sub_msg.request_id:
                with contextlib.suppress(MOQTRequestError):
                    await session._await_routed(fetch_msg.request_id)
            raise
        try:
            # From d20 the fill rides the SUBSCRIBE, already answered.
            if fetch_msg.request_id != sub_msg.request_id:
                await session._await_response(fetch_msg.request_id)
        except MOQTRequestError as e:
            # Resubscribing would be a duplicate subscription (§5.1).
            if not getattr(sub_ok, 'content_exists', 0):
                logger.info("MEDIA: no catalog published yet; "
                            "waiting for the first")
            else:
                logger.warning(
                    f"MEDIA: catalog joining FETCH refused ({e}); "
                    f"keeping the subscription. msf-01 §5 requires the "
                    f"fetch, and without it only a catalog still being "
                    f"republished will arrive — a late joiner to a settled "
                    f"broadcast gets nothing")

    async def _resolve_namespace(self, timeout: float) -> None:
        """Resolve `self.namespace` from a prefix to the namespace being
        published under it.

        Two-level discovery only (d18): SUBSCRIBE_NAMESPACE reports the
        NAMESPACEs under a prefix. Before that a prefix subscription is
        answered with a PUBLISH per track instead, which names no
        namespace, so the prefix is left as given.
        """
        if not self.session._profile.two_level_discovery:
            logger.info(f"MEDIA: draft "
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
            logger.info(f"MEDIA: discovered '{full}' under "
                        f"prefix '{self.namespace}'")
        self.namespace = full

    def catalog_via(self, session) -> None:
        """Join the catalog through `session` too (follow_catalog()), once
        start() has begun and unless already joined through it."""
        if not self._joining or any(s is session for s in self._via):
            return
        self._via.append(session)
        key = next((k for k, f in (self.feeds.feeds.items()
                                   if self.feeds is not None else ())
                    if f.session is session), None)
        task = asyncio.ensure_future(self.follow_catalog(session, key))
        self.catalog_tasks.add(task)
        task.add_done_callback(self.catalog_tasks.discard)

    async def follow_catalog(self, session, key=None) -> None:
        """_join_catalog() through `session`, relay `key`. A refusal, as
        before the publisher reaches that relay, is kept in
        catalog_refusals[key] and retried RETRY_FIRST_S later, then twice
        as long each time up to RETRY_MAX_S, while the session lasts; any
        other failure ends it."""
        wait = 0.0
        while not session._moqt_session_closed.done():
            try:
                await self._join_catalog(session)
                self.catalog_refusals.pop(key, None)
                return
            except MOQTRequestError as e:
                self.catalog_refusals[key] = e
                wait = min(wait * 2, RETRY_MAX_S) if wait else RETRY_FIRST_S
                await asyncio.sleep(wait)
            except Exception as e:
                logger.info(f"MEDIA: catalog through {key}: {e}")
                return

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
            logger.error(f"MEDIA: bad catalog object: {e}")
            return
        if update.is_delta:
            if self.catalog is None:
                logger.warning("MEDIA: delta before any "
                               "independent catalog — dropped")
                return
            self._check_delta(update, self.catalog.version)
            self.catalog.apply(update)
        elif update.isComplete and not update.tracks and self.catalog:
            # The broadcast ended (msf-01 §11.3); its tracks stay known
            # for the objects still in flight.
            self.catalog.isComplete = True
        else:
            self.catalog = update
        self._catalog_at = at
        if self.on_catalog:
            self.on_catalog(self.catalog)
        self._have_catalog.set()

    def _check_delta(self, update: Catalog, version: Optional[str]) -> None:
        """msf-02 §5.3: a delta carries generatedAt and no other root
        field. No receiver rule: tolerated, warned once."""
        if self._delta_warned or is_msf01(version):
            return
        issues = update.delta_extras()
        if update.generatedAt is None:
            issues.append("no generatedAt")
        if issues:
            self._delta_warned = True
            logger.warning(f"MEDIA: {self.namespace} catalog "
                           f"delta deviates from msf-02 §5.3: "
                           f"{', '.join(issues)}")

    def _locmaf_init(self, entry) -> Optional[bytes]:
        """The CMAF header of a LOCMAF track this subscriber can decode,
        else None: a track of an unsupported or absent version must not
        be subscribed (locmaf-02 §5)."""
        if entry.locmaf_version not in SUPPORTED_LOCMAF_VERSIONS:
            logger.warning(f"MEDIA: skipping {entry.name!r} "
                           f"(LOCMAF version {entry.locmaf_version!r})")
            return None
        try:
            init = self.catalog.resolve_init(entry)
        except CatalogError as e:
            init = None
            logger.warning(f"MEDIA: init not resolved track={name_text(entry.name)}: {e}")
        if init is None:
            logger.warning(f"MEDIA: skipping {entry.name!r} "
                           f"(locmaf track without an init)")
            return None
        try:
            TrackContext.from_init(init)
        except LocmafError as e:
            logger.warning(f"MEDIA: skipping {entry.name!r}: {e}")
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
                logger.warning(f"MEDIA: skipping {e}")
                return None
        elif entry.packaging not in MEDIA_PACKAGINGS:
            logger.info(f"MEDIA: skipping {entry.name!r} "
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
            fec = self._fec_config(entry)
            kw = {} if fec is None else {'fec': fec}
            sub = (MsftsTrackSubscriber if fec is None
                   else FecMsftsTrackSubscriber)(
                self.session, namespace, name, packet_size=ts.packet_size,
                on_frame=on_frame, on_arrival=on_arrival,
                timestamp_errors=self.timestamp_errors,
                repair_s=self.repair_ms / 1000,
                deadline_s=self.playout_deadline_ms / 1000, fill=True, **kw)
            sub.object_log = self.object_log
            if self.playout_ms:
                sub.playout = True
                sub.fill_limit_s = self.playout_ms / 1000
        elif init is not None:
            sub = LocmafTrackSubscriber(self.session, namespace, name,
                                        init=init,
                                        version=entry.locmaf_version,
                                        **callbacks)
        else:
            sub = LocTrackSubscriber(self.session, namespace, name,
                                     **callbacks)
        sub.catalog_timescale = entry.timescale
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
            if self.feeds is not None and self.feeds.carries(sub):
                await self.feeds.attach(sub)
            else:
                params = delivery_timeout_params(self.session,
                                                 self.delivery_timeout_ms)
                if (self.resubscribe
                        and not isinstance(sub, FecMsftsTrackSubscriber)):
                    sub.resubscribe = partial(sub.subscribe,
                                              parameters=params)
                await sub.subscribe(parameters=params)
        except BaseException:
            self.tracks.pop(name, None)
            raise
        return sub

    def _fec_config(self, entry) -> Optional[FecConfig]:
        """The repair `entry` declares, when `fec` asks for it and this
        subscriber can take it."""
        if not self.fec or 'fec' not in entry.extra:
            return None
        if self.feeds is not None:
            logger.info(f"MEDIA: no FEC through several feeds "
                        f"track={name_text(entry.name)}")
            return None
        try:
            cfg = FecConfig.from_catalog(
                entry.name, entry.extra['fec'],
                [t.to_dict() for t in self.catalog.tracks])
        except FecError as e:
            logger.warning(f"MEDIA: FEC off track={name_text(entry.name)}: {e}")
            return None
        if cfg is None:
            logger.info(f"MEDIA: no FEC scheme implemented here "
                        f"track={name_text(entry.name)}")
        return cfg


# -- FEC repair for mpeg2ts tracks (experimental) ----------------------------

# A block not filled this long after it opened closes, so a slow feed's
# objects get their repair in time.
FEC_BLOCK_SPAN_S = 0.1


class FecRepairTrack(LocTrackPublisher):
    """One repair layer (draft-ramadan-moq-fec-core-01 §7): each object
    one repair object, in the Group of its block's extended SS_Start, sent
    as a datagram at `priority`. Blocks are offered whole or not at all."""

    _session_properties = False

    def __init__(self, session, namespace: str, trackname: str, *,
                 priority: int = REPAIR_PRIORITY, queue_size: int = 1024):
        super().__init__(session, namespace, trackname, priority=priority,
                         mapping=StreamMapping.DATAGRAM,
                         config_property=None, queue_size=queue_size)
        self.dropped_blocks = 0

    def _timestamp_ids(self, session) -> tuple:
        return ()

    def _prepare(self, frame: LocFrame, group_id: int,
                 obj_id: int) -> Optional[bytes]:
        return frame.payload

    def _object_extensions(self, frame: LocFrame, group_start: bool,
                           session=None) -> Dict[int, Any]:
        return {}

    def offer(self, group_id: int, payloads: List[bytes]) -> bool:
        """Queue one block's repair objects; False when no peer takes
        them or the queue cannot hold them all."""
        if self.demand[0] == 0:
            return False
        q = self._frames
        if q.maxsize - q.qsize() < len(payloads):
            self.dropped_blocks += 1
            return False
        for j, payload in enumerate(payloads):
            q.put_nowait(LocFrame(payload, j == 0, 0, None, group_id))
        return True


class _AfterWrite:
    """A produce() output that tells its track each object was written."""

    def __init__(self, out, track: "FecMsftsTrackPublisher"):
        self._out = out
        self._track = track

    def __getattr__(self, name):
        return getattr(self._out, name)

    async def write(self, *args, **kwargs):
        track = self._track
        track._writing = True
        try:
            return await self._out.write(*args, **kwargs)
        finally:
            track._writing = False
            track._emit()


class FecMsftsTrackPublisher(MsftsTrackPublisher):
    """An mpeg2ts track protected by Reed-Solomon repair (experimental):
    object carriage of draft-ramadan-moq-fec-core-01 §6.1, one instance.
    Each object carries its SS_ID (FEC Source Info, 0x85) in Immutable
    Properties; a block closes at K symbols, or `block_span_s` after it
    opened, and its repair objects go to each of `repair_tracks` once
    its source objects were written. Repair is computed only for a layer
    some peer takes. An object over K symbols goes unprotected
    (`unprotected`)."""

    def __init__(self, session, namespace: str, trackname: str, *,
                 fec: FecConfig, block_span_s: float = FEC_BLOCK_SPAN_S,
                 first_ss_id: Optional[int] = None, **kwargs):
        super().__init__(session, namespace, trackname, **kwargs)
        fec.check()
        self.fec = BlockEncoder(fec, first_ss_id)
        self.repair_tracks = [
            FecRepairTrack(session, namespace, layer.name,
                           priority=layer.priority)
            for layer in fec.layers]
        self.block_span_s = block_span_s
        self.unprotected = 0
        self.repair_blocks = 0
        self._ready: List[Block] = []
        self._writing = False
        self._imm_len: Dict[bool, int] = {}

    def _prepare(self, frame: LocFrame, group_id: int,
                 obj_id: int) -> Optional[bytes]:
        payload = super()._prepare(frame, group_id, obj_id)
        if payload is None:
            return None
        enc = self.fec
        vi64 = self.session._profile.vi64
        size = self._imm_len.get(vi64)
        if size is None:
            size = self._imm_len[vi64] = len(immutable_properties(0, vi64))
        n = symbols_for(UNIT_OVERHEAD + size + len(payload),
                        enc.config.symbol_size)
        ss, closed = enc.place(n)
        if closed is not None:
            self._ready.append(closed)
        if ss is None:
            self.unprotected += 1
            return payload
        imm = immutable_properties(ss, vi64)
        frame.extensions = {**(frame.extensions or {}),
                            IMMUTABLE_PROPERTIES: imm}
        opened = not enc.open
        full = enc.add(unit(group_id, obj_id, imm, payload), n)
        if full is not None:
            self._ready.append(full)
        elif opened and self.block_span_s:
            asyncio.get_running_loop().call_later(
                self.block_span_s, self._span_ended, enc.blocks)
        return payload

    def _span_ended(self, blocks: int) -> None:
        """The block open since `blocks` were closed closes now."""
        if self.fec.blocks != blocks or not self.fec.open:
            return
        self._ready.append(self.fec.close())
        if not self._writing:
            self._emit()

    def _emit(self) -> None:
        """Repair for every closed block, its source objects written."""
        ready, self._ready = self._ready, []
        for block in ready:
            for i, track in enumerate(self.repair_tracks):
                if track.demand[0] == 0:
                    continue
                track.offer(block.ext_start, [
                    r.encode() for r in self.fec.repair(block, i)])
            self.repair_blocks += 1

    async def produce(self, out) -> None:
        try:
            await super().produce(_AfterWrite(out, self))
        finally:
            last = self.fec.close()
            if last is not None:
                self._ready.append(last)
            self._emit()
            for track in self.repair_tracks:
                await track.finish()


class _Rebuilt:
    """A rebuilt object, shaped as a received one."""
    status = None
    subgroup_id = 0

    def __init__(self, u: Unit):
        self.group_id = u.group_id
        self.object_id = u.object_id
        self.payload = u.payload
        self.extensions = {IMMUTABLE_PROPERTIES: u.immutable}


class FecMsftsTrackSubscriber(MsftsTrackSubscriber):
    """An mpeg2ts track taken with its Reed-Solomon repair tracks
    (experimental; draft-ramadan-moq-fec-core-01 §9). Each object's
    FEC Source Info places it in its block; a block that lacks objects is
    decoded once it holds as many symbols as its length, and its rebuilt
    objects go into the order as frames whose `src` is "fec" (`rebuilt`
    counts those it placed). Repair of a block the order has passed is
    dropped. `hold`, for tests: (group, object) -> seconds a live object
    is held back (0 drops it), None to pass it."""

    hold: Optional[Callable[[int, int], Optional[float]]] = None

    def __init__(self, *args, fec: FecConfig, **kwargs):
        super().__init__(*args, **kwargs)
        self.fec_config = fec
        self.fec: Optional[BlockDecoder] = None
        self.repair_subs: List[SubscribedTrack] = []
        self.rebuilt = 0
        self._rebuilding = False

    async def subscribe(self, *args, **kwargs):
        cfg = self.fec_config
        self.fec = BlockDecoder(cfg, self.session._profile.vi64)
        await super().subscribe(*args, **kwargs)
        for i, layer in enumerate(cfg.layers):
            floor = cfg.offset(i) + layer.repair_symbols if i else 0
            track = SubscribedTrack(
                self.session, self.namespace, layer.name,
                on_object=partial(self._on_repair, floor),
                timestamp_errors='report')
            try:
                await track.subscribe(priority=layer.priority)
            except MOQTRequestError as e:
                logger.warning(f"MSFTS: repair track {name_text(layer.name)} refused "
                               f"track={name_text(self.trackname)}: {e}")
                continue
            self.repair_subs.append(track)

    def _on_object(self, msg, size, recv_us, group_id, subgroup_id) -> None:
        hold = self.hold
        if hold is not None and not self._rebuilding and self._src == 'live':
            gid = getattr(msg, 'group_id', None)
            delay = hold(group_id if gid is None else gid, msg.object_id)
            if delay is not None:
                if delay > 0:
                    asyncio.get_running_loop().call_later(
                        delay, self._arrive, msg, size, recv_us, group_id,
                        subgroup_id)
                return
        self._arrive(msg, size, recv_us, group_id, subgroup_id)

    def _arrive(self, msg, size, recv_us, group_id, subgroup_id) -> None:
        super()._on_object(msg, size, recv_us, group_id, subgroup_id)
        dec = self.fec
        if (dec is None or self._rebuilding
                or getattr(msg, 'status', None) not in (None,
                                                        ObjectStatus.NORMAL)):
            return
        imm = (msg.extensions or {}).get(IMMUTABLE_PROPERTIES)
        if imm is None:
            return
        gid = getattr(msg, 'group_id', None)
        self._place(dec.source(group_id if gid is None else gid,
                               msg.object_id, imm, msg.payload), recv_us)

    def _on_repair(self, floor: int, msg, size, recv_us, group_id,
                   subgroup_id) -> None:
        dec = self.fec
        if dec is None or getattr(msg, 'status', None) not in (
                None, ObjectStatus.NORMAL):
            return
        gid = getattr(msg, 'group_id', None)
        dec.prune(self.order.passed)
        self._place(dec.repair(group_id if gid is None else gid,
                               msg.payload, floor), recv_us)

    def _place(self, units: List[Unit], recv_us) -> None:
        if not units:
            return
        order, prev, filling = self.order, self._src, self._filling
        self._rebuilding, self._src, self._filling = True, 'fec', False
        try:
            for u in units:
                if order.passed(u.group_id, u.object_id):
                    continue
                late = order.late
                super()._on_object(_Rebuilt(u), len(u.payload),
                                   recv_us or int(time.time() * 1e6),
                                   u.group_id, 0)
                if order.late == late:
                    self.rebuilt += 1
        finally:
            self._rebuilding, self._src = False, prev
            self._filling = filling

    def _done(self, msg) -> None:
        if not self.ended:
            for track in self.repair_subs:
                with contextlib.suppress(Exception):
                    track.unsubscribe()
        super()._done(msg)


# Merge state kept for this many groups behind the newest.
_KEEP_GROUPS = 8
# FAILOVER: the active relay's span until its first object, counted
# from its SUBSCRIBE_OK.
FIRST_OBJECT_SPAN_S = 3.0
# FAILOVER: how long attach() waits for the first relay listed to come up.
LEAD_WAIT_S = 2.0
# retry_refused: the first wait before subscribing again, and the longest.
RETRY_FIRST_S = 0.5
RETRY_MAX_S = 5.0

MERGE = "merge"
FAILOVER = "failover"
HA_MODES = (MERGE, FAILOVER)


class _Feed(ArrivalClock):
    """One relay's session and, while it carries the track, its
    subscription."""

    def __init__(self, key):
        super().__init__()
        self.key = key
        self.session = None
        self.sub: Optional[SubscribedTrack] = None
        self.subscribing = False
        self.ups = 0
        # last_rx as of its SUBSCRIBE_OK: equal until its first object.
        self.ok_rx: Optional[float] = None
        # Counts from the merge entries it has left.
        self.won = 0
        self.copies = 0
        # Subscribed again: its first object may show a restart.
        self.back = False
        # Its run of objects below the floor: [the first one's arrival,
        # its object count at the last].
        self.below: Optional[list] = None
        # retry_refused: the last wait before subscribing again, or 0,
        # and the timer of the next ask while it is pending.
        self.retry_s = 0.0
        self.retry: Optional[asyncio.TimerHandle] = None
        # The last refusal of a subscription through it.
        self.refusal: Optional[Exception] = None


class _FeedTrack(SubscribedTrack):
    """A feed's subscription; the first Track Properties also go to the
    merged track."""

    def __init__(self, *args, out=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.out = out
        # Called once the track ended and its last objects are in.
        self.on_received: Optional[Callable[[], None]] = None

    def _received(self) -> None:
        super()._received()
        if (self.end.code == SubscribeDoneCode.TRACK_ENDED
                and self.on_received is not None):
            self.on_received()

    def take_track_properties(self, msg) -> None:
        super().take_track_properties(msg)
        out = self.out
        if out is not None and out.track_properties is None:
            session = out.session
            out.session = self.session
            out.take_track_properties(msg)
            out.session = session


class _LocRepair:
    """The part of a LOC, CMAF or LOCMAF track that MsftsFeeds needs and
    an mpeg2ts track plays itself: Objects the relays will not deliver
    (the rest of a subgroup reset other than by DELIVERY_TIMEOUT, groups
    skipped, a gap MsftsFeeds names) are FETCHed one subscriber priority
    below live, through `session` then each of repair_sources() in turn,
    when `repair_s` left exceeds that session's smoothed RTT
    (`repairs_skipped` otherwise); live Objects wait behind them, so the
    track sees each group in Object order, and a FETCH not done in
    `repair_s` is cancelled. Without `deadline_s` the wait is up to
    `repair_s`. With it (the subscription's delivery timeout), while a
    repair is pending objects go through a MediaOrder, each due its media
    time (the track's media_s(), on a MediaClock) plus that budget, and
    the RTT gate counts to the gap's deadline. Everything else is the
    track's."""

    def __init__(self, track: LocTrackSubscriber, repair_s: float,
                 deadline_s: float = 0.0):
        self.track = track
        self.repair_s = repair_s
        self.order = (MediaOrder(budget_s=deadline_s) if deadline_s
                      else None)
        self._clock = MediaClock()
        # Objects go through `order` while repairs are pending or it
        # holds any.
        self._ordering = False
        self._timer: Optional[asyncio.TimerHandle] = None
        self.ended = False
        self.on_end: Optional[Callable[[], None]] = None
        self.repair_sources: Optional[Callable[[], list]] = None
        self.repairs = 0
        self.repaired = 0
        self.repairs_expired = 0
        self.repairs_skipped = 0
        self.repair_priority = MOQT_DEFAULT_PRIORITY + 1
        self._top_group: Optional[int] = None
        # Group -> largest Object ID delivered, and Locations delivered.
        self._tops: Dict[int, int] = {}
        self._seen: set = set()
        self._floor = 0
        self._held: List[tuple] = []
        # (session, Request ID) -> [span, due, sessions tried, Objects
        # brought].
        self._pending: Dict[Tuple[Any, int], list] = {}
        self._tasks: set = set()
        # Groups whose skipped repair was logged.
        self._skip_logged: set = set()

    def __getattr__(self, name):
        if name == 'track':
            raise AttributeError(name)
        return getattr(self.track, name)

    @property
    def session(self):
        return self.track.session

    @session.setter
    def session(self, value) -> None:
        self.track.session = value

    def _on_object(self, msg, size, recv_us, group_id, subgroup_id) -> None:
        if self.order is not None:
            self._on_ordered(msg, size, recv_us, group_id, subgroup_id)
            return
        if not self._pending:
            top = self._top_group
            if self.repair_s and top is not None and group_id > top + 1:
                self._repair(top + 1, 0, group_id - 1)
        if self._pending:
            self._held.append((_held_copy(msg), size, recv_us, group_id,
                               subgroup_id))
            return
        self._deliver(msg, size, recv_us, group_id, subgroup_id)

    def _on_ordered(self, msg, size, recv_us, group_id, subgroup_id,
                    fetched: bool = False) -> None:
        order = self.order
        assert order is not None
        now = asyncio.get_running_loop().time()
        media = self.track.media_s(msg)
        at = None if media is None else self._clock.at(media, now,
                                                       not fetched)
        if not fetched and not self._ordering:
            top = self._top_group
            if self.repair_s and top is not None and group_id > top + 1:
                self._repair(top + 1, 0, group_id - 1)
        if not self._ordering:
            if not fetched:
                order.note(now, at)
            self._release([(group_id, msg.object_id, (
                msg, size, recv_us, group_id, subgroup_id, fetched))])
            return
        if not order.in_order(group_id, msg.object_id):
            # The parser reuses a stream's message object: hold a copy.
            msg = _held_copy(msg)
        self._release(order.push(
            group_id, msg.object_id,
            (msg, size, recv_us, group_id, subgroup_id, fetched), now,
            fetched=fetched, media_at=at))

    def _release(self, released: List[tuple]) -> None:
        for _g, _o, item in released:
            msg, size, recv_us, group_id, subgroup_id, fetched = item
            if (self._deliver(msg, size, recv_us, group_id, subgroup_id)
                    and fetched and getattr(msg, 'status', None)
                    in (None, ObjectStatus.NORMAL)):
                self.repaired += 1
        order = self.order
        if order is None:
            return
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._ordering and not self._pending and not order.held:
            self._ordering = False
            return
        due = order.deadline
        if due is not None:
            self._timer = asyncio.get_running_loop().call_at(
                due, self._on_timer)

    def _on_timer(self) -> None:
        self._timer = None
        order = self.order
        if order is not None:
            self._release(order.timeout(asyncio.get_running_loop().time()))

    def _end_repair(self, groups: range) -> None:
        order = self.order
        if order is None or not self._ordering:
            return
        now = asyncio.get_running_loop().time()
        out: List[tuple] = []
        for g in groups:
            out += order.end_group(g, now)
        self._release(out)

    def _deliver(self, msg, size, recv_us, group_id, subgroup_id) -> bool:
        oid = msg.object_id
        at = (group_id, oid)
        if group_id < self._floor or at in self._seen:
            return False
        self._seen.add(at)
        if self._top_group is None or group_id > self._top_group:
            self._top_group = group_id
            if group_id - _KEEP_GROUPS > self._floor:
                low = self._floor = group_id - _KEEP_GROUPS
                self._seen = {s for s in self._seen if s[0] >= low}
                self._tops = {g: o for g, o in self._tops.items()
                              if g >= low}
        if oid > self._tops.get(group_id, -1):
            self._tops[group_id] = oid
        self.track._on_object(msg, size, recv_us, group_id, subgroup_id)
        return True

    def _repair(self, first_group: int, first_object: int,
                last_group: int, end_object: int = 0) -> bool:
        """FETCH {first_group, first_object} to the end of last_group, or
        to just before {last_group, end_object} when end_object is set.
        False when not sent."""
        if not self.repair_s:
            return False
        order = self.order
        span = (first_group, first_object, last_group, end_object)
        now = asyncio.get_running_loop().time()
        if order is None:
            if not _in_time(self.session, self.repair_s):
                self._skipped(first_group, self.session)
                return False
            return self._send(span, now + self.repair_s, self.session, [])
        if not self._ordering:
            order.start_at(first_group, first_object)
        if not _in_time(self.session,
                        order.left(first_group, first_object, now)):
            self._skipped(first_group, self.session)
            return False
        self._ordering = True
        groups = range(first_group, last_group + (0 if end_object else 1))
        order.wait(groups)
        if self._send(span, now + self.repair_s, self.session, []):
            return True
        self._end_repair(groups)
        return False

    def restart(self, group: int, obj: int) -> None:
        """The publisher started the track again (at {group, obj}): what
        is held goes out, pending repairs are dropped, and the groups
        seen start over; the order starts again at the next repair."""
        self._pending.clear()
        held, self._held = self._held, []
        for item in held:
            self._deliver(*item)
        if self.order is not None:
            self._release(self.order.drain())
        self._ordering = False
        self._clock = MediaClock()
        self._top_group = None
        self._tops = {}
        self._seen = set()
        self._floor = 0
        self._skip_logged = set()

    def _skipped(self, group: int, session) -> None:
        self.repairs_skipped += 1
        if group in self._skip_logged:
            return
        self._skip_logged = {g for g in self._skip_logged if g > group - 8}
        self._skip_logged.add(group)
        rtt = _srtt_s(session)
        logger.debug(f"MEDIA: no repair from group {group} "
                     f"track={name_text(self.track.trackname)}: smoothed RTT "
                     f"{'?' if rtt is None else f'{rtt * 1000:.0f}'} ms")

    def _send(self, span: tuple, due: float, session, tried: list) -> bool:
        first_group, first_object, last_group, end_object = span
        try:
            msg = session.fetch(
                self.track.namespace, self.track.trackname,
                subscriber_priority=self.repair_priority,
                start_group=first_group, start_object=first_object,
                end_group=last_group, end_object=end_object,
                on_object=partial(self._on_fetch_object, session))
        except Exception as e:
            logger.warning(f"MEDIA: repair of groups {first_group}-{last_group} "
                           f"not sent track={name_text(self.track.trackname)}: {e}")
            return False
        self.repairs += 1
        tried.append(session)
        key = (session, msg.request_id)
        self._pending[key] = [span, due, tried, 0]
        task = asyncio.ensure_future(self._await(key))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return True

    def _on_fetch_object(self, session, msg, size, recv_us,
                         request_id) -> None:
        p = self._pending.get((session, request_id))
        if p is None:
            return
        p[3] += 1
        if self.order is not None:
            self._on_ordered(msg, size, recv_us, msg.group_id,
                             getattr(msg, 'subgroup_id', 0), fetched=True)
            return
        if (self._deliver(msg, size, recv_us, msg.group_id,
                          getattr(msg, 'subgroup_id', 0))
                and getattr(msg, 'status', None) in (None,
                                                     ObjectStatus.NORMAL)):
            self.repaired += 1

    async def _await(self, key: Tuple[Any, int]) -> None:
        session, request_id = key
        p = self._pending.get(key)
        if p is None:
            return
        span, due, tried, _ = p
        loop = asyncio.get_running_loop()
        done = await session.await_fetch_done(
            request_id, timeout=max(0.0, due - loop.time()))
        p = self._pending.pop(key, None)
        if not done:
            cancel = getattr(session, 'cancel_fetch', None)
            if cancel is not None:
                cancel(request_id)
        if p is None:
            return                              # dropped by restart()
        got = p[3]
        if not done or not got:
            # Refused, cut short or empty: another source may hold it.
            left = due - loop.time()
            late = None
            for alt in (self.repair_sources() if self.repair_sources
                        else ()):
                if alt in tried:
                    continue
                if not _in_time(alt, left):
                    late = alt
                elif self._send(span, due, alt, tried):
                    return
            if late is not None:
                self._skipped(span[0], late)
        if not done:
            self.repairs_expired += 1
        if self.order is not None:
            first_group, _, last_group, end_object = span
            self._end_repair(range(first_group,
                                   last_group + (0 if end_object else 1)))
            return
        if not self._pending:
            held, self._held = self._held, []
            for item in held:
                self._on_object(*item)

    def _stream_ended(self, group_id, subgroup_id, clean=True,
                      reset_code=0) -> None:
        if (not clean and reset_code != StreamResetCode.DELIVERY_TIMEOUT
                and self._repair(group_id, self._tops.get(group_id, -1) + 1,
                                 group_id)):
            return
        self._end_repair(range(group_id, group_id + 1))

    def _done(self, msg) -> None:
        if self.ended:
            return
        self.ended = True
        held, self._held = self._held, []
        for item in held:
            self._deliver(*item)
        if self.order is not None:
            self._release(self.order.drain())
        if self.on_end is not None:
            self.on_end()


def _held_copy(msg):
    """A copy of a received object that outlives the parser's reuse of
    its message."""
    held = copy.copy(msg)
    held.payload = bytes(msg.payload or b'')
    if msg.extensions:
        held.extensions = dict(msg.extensions)
    return held


class MsftsFeeds:
    """One media track through several relays, delivered as one track's
    objects (`track`, see attach()): an MsftsTrackSubscriber, or a LOC,
    CMAF or LOCMAF track through MediaFeeds, which `repair_ms` repairs
    as an mpeg2ts track repairs itself (_LocRepair).

    MERGE subscribes through every relay whose session is up and keeps
    the first copy of each Object (ObjectMerge). FAILOVER subscribes
    through one and keeps the others as standbys; when the active relay
    is lost the first standby up, in `keys` order, subscribes, and the track's repair
    FETCHes through it what the lost one left undelivered: the rest of
    its open subgroups, groups skipped, and the head of a group joined
    partway. A repair the relay cannot serve (it never had the range)
    falls back to the other live relays. FAILOVER needs the track's
    `repair_ms`.

    A relay is lost when its session goes (down()), when a subscription
    through it ends early, or when it delivers no object for its span
    (_Feed.span): in MERGE only while another feed delivers, in
    FAILOVER only with a standby up (FIRST_OBJECT_SPAN_S until the
    active relay's first object). on_lost(key) then asks the caller
    to close and re-dial that session; up(key, session) brings it back,
    as a feed (MERGE) or a standby (FAILOVER). `keys` order the relays:
    FAILOVER starts on the first if it is up by `wait_by` (LEAD_WAIT_S
    into attach() by default), else on the first one up.
    on_subscribed(session) runs as each subscription is made; `closed`
    resolves when the track ends. `delivery_timeout_ms` is as
    MediaSubscriber's, sent in each subscription; `playout_deadline_ms`
    (default `delivery_timeout_ms`) is the budget of a LOC, CMAF or LOCMAF
    track's repair hold (_LocRepair).

    With `publisher_restarts`, a publisher that started the track again
    is taken from there (`restarts`): the track starts over at a
    subscription's first object while no other feed carries it, when
    that object is in a group below the newest taken (one feed) or below
    ObjectMerge.floor (several); else at an Object 0 below the floor
    once its feed has sent only objects below the floor for a group's
    time, and every other feed carrying only such objects, or nothing.

    With `retry_refused`, a subscription refused through a session that
    stays up is asked again through it RETRY_FIRST_S later, then twice
    as long each time up to RETRY_MAX_S, until it is made or the session
    closes, instead of on_lost(key). FAILOVER passes over a relay
    waiting to ask again. With `resubscribe`, so is one that ended with
    TOO_FAR_BEHIND.

    With several relays a refusal does not fail attach(): it fails only
    when no relay subscribes within `setup_timeout`."""

    def __init__(self, mode: str, keys, *, setup_timeout: float = 30.0,
                 repair_ms: int = 0,
                 on_lost: Optional[Callable] = None,
                 on_subscribed: Optional[Callable] = None,
                 delivery_timeout_ms: int = 0,
                 playout_deadline_ms: Optional[int] = None,
                 publisher_restarts: bool = False,
                 retry_refused: bool = False,
                 resubscribe: bool = False):
        if mode not in HA_MODES:
            raise ValueError(f"mode {mode!r}")
        self.mode = mode
        self.publisher_restarts = publisher_restarts
        self.retry_refused = retry_refused
        self.resubscribe = resubscribe
        self.restarts = 0
        self.feeds: Dict[Any, _Feed] = {k: _Feed(k) for k in keys}
        self.setup_timeout = setup_timeout
        self.repair_ms = repair_ms
        self.delivery_timeout_ms = delivery_timeout_ms
        self.playout_deadline_ms = (delivery_timeout_ms
                                    if playout_deadline_ms is None
                                    else playout_deadline_ms)
        self.on_lost = on_lost
        self.on_subscribed = on_subscribed
        self.track: Optional[Union[MsftsTrackSubscriber, _LocRepair]] = None
        self._ended: set = set()
        self.merge = ObjectMerge(self._ended)
        # (group, subgroup) -> the largest Object ID forwarded.
        self._taken: Dict[tuple, int] = {}
        # Subgroups a lost feed left open -> the next Object ID due; the
        # first feed to deliver it or a later one takes them over.
        self._holes: Dict[tuple, int] = {}
        # Subgroups taken over -> the feed carrying them.
        self._adopted: Dict[tuple, Any] = {}
        self.active = None
        self.wait_by: Optional[float] = None
        self._upped = asyncio.Event()
        self.switches = 0
        self.rejoins = 0
        loop = asyncio.get_running_loop()
        self.closed = loop.create_future()
        self._first = loop.create_future()
        self._top = -1
        # Set while no feed carries the track: the next to deliver may
        # join a group partway.
        self._gap = False
        self._wake = asyncio.Event()
        self._watch: Optional[asyncio.Task] = None
        self._tasks: set = set()
        self._closing = False

    # -- relays --

    def up(self, key, session) -> None:
        """`key`'s session is up: subscribe through it, or keep it as a
        standby."""
        f = self.feeds[key]
        if f.session is not None:
            self.down(key)
        f.session = session
        f.retry_s = 0.0
        if f.retry is not None:
            f.retry.cancel()
            f.retry = None
        f.ups += 1
        if f.ups > 1:
            self.rejoins += 1
        self._upped.set()
        if self.track is None or self._closing:
            return
        if self.mode == MERGE:
            self._subscribe(f)
        elif self.active is None:
            self._activate(f)
        else:
            logger.info(f"MEDIA: {key} standing by")

    def down(self, key, why: str = "session closed") -> None:
        """`key`'s session is gone, or is left for another reason `why`
        (its subscription is then cancelled)."""
        f = self.feeds[key]
        if f.session is None:
            return
        self._lose(f, why)
        f.session = None
        if self.active == key:
            self._failover(f)

    def role(self, key) -> str:
        """active, standby, feed or down."""
        f = self.feeds[key]
        if f.session is None:
            return "down"
        if self.mode == MERGE:
            return "feed" if f.sub is not None else "standby"
        return "active" if self.active == key else "standby"

    def stats(self, key) -> dict:
        """Objects taken from `key`, copies of it dropped, and its
        smoothed lag behind the first copy in ms (None without a
        sample)."""
        f = self.feeds[key]
        s = self.merge.feeds.get(key) if f.sub is not None else None
        lag = None if s is None else s.lag_s
        return dict(objects=f.won + (s.won if s else 0),
                    copies=f.copies + (s.copies if s else 0),
                    lag_ms=None if lag is None else round(lag * 1000, 1))

    # -- the track --

    def carries(self, track) -> bool:
        """MediaSubscriber: whether attach() takes `track`."""
        return isinstance(track, MsftsTrackSubscriber)

    async def attach(self, track: LocTrackSubscriber) -> None:
        """Carry `track`'s objects. Returns once a relay subscribes;
        raises the refusal (one relay), or RuntimeError naming each
        relay's last refusal when none subscribes in `setup_timeout`."""
        if self.track is not None:
            raise RuntimeError("MsftsFeeds carries one track")
        if self.mode == FAILOVER:
            await self._await_lead()
        out = self._carry(track)
        ups = [f for f in self.feeds.values() if f.session is not None]
        if not ups:
            raise RuntimeError("no relay session up")
        out.session = ups[0].session
        if self.mode == MERGE:
            for f in ups:
                self._subscribe(f)
        else:
            self.active = ups[0].key
            self._subscribe(ups[0])
        try:
            await asyncio.wait_for(asyncio.shield(self._first),
                                   self.setup_timeout)
        except asyncio.TimeoutError:
            refused = ''.join(f"; {f.key}: {f.refusal}"
                              for f in self.feeds.values() if f.refusal)
            raise RuntimeError(f"no relay subscribed in "
                               f"{self.setup_timeout:g} s{refused}") from None

    def _carry(self, track: LocTrackSubscriber
               ) -> Union[MsftsTrackSubscriber, _LocRepair]:
        out: Union[MsftsTrackSubscriber, _LocRepair] = (
            track if isinstance(track, MsftsTrackSubscriber)
            else _LocRepair(track, self.repair_ms / 1000,
                            self.playout_deadline_ms / 1000))
        self.track = out
        out.on_end = self._chain_end(out.on_end)
        out.repair_sources = self._repair_sources
        self._watch = asyncio.ensure_future(self._watch_loop())
        return out

    def adopt(self, track: LocTrackSubscriber, key,
              subscribed: bool = True) -> None:
        """Carry `track`, which subscribed on its own, from here on: its
        subscription, if it has one now, becomes feed `key`'s. Only with
        MERGE."""
        if self.track is not None or self.mode != MERGE:
            raise RuntimeError("adopt() needs MERGE and no track yet")
        f, session = self.feeds[key], track.session
        out = self._carry(track)
        self._first.set_result(None)
        if not subscribed:
            return
        sub = self._feed_track(f, session, out)
        sub.request_id, sub.track_alias = track.request_id, track.track_alias
        sub.timing, sub.timing_error = track.timing, track.timing_error
        sub.state = track.state
        sub._carry(track)
        self.merge.carried_by(key)
        f.session, f.sub = session, sub
        f.ups = 1
        f.last_rx = f.ok_rx = _now()
        session.register_publish_done_handler(sub.request_id,
                                              sub._publish_done_handler())
        session.register_object_handler(sub.track_alias, sub._handler())
        if sub.track_alias in session._timing_watch:
            session._timing_watch[sub.track_alias] = sub._checked_object
        self._route_stream_ends(f, sub)

    def settled(self, key) -> bool:
        """`key`'s feed has delivered a group from its start on."""
        f = self.feeds[key]
        return (f.sub is not None and f.last_rx != f.ok_rx
                and not self.merge.joining(key))

    async def _await_lead(self) -> None:
        """Wait until the first relay listed is up or `wait_by`."""
        lead = next(iter(self.feeds.values()))
        if self.wait_by is None:
            self.wait_by = _now() + LEAD_WAIT_S
        while lead.session is None and not self._closing:
            left = self.wait_by - _now()
            if left <= 0:
                return
            self._upped.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._upped.wait(), left)

    def _chain_end(self, prev):
        def on_end():
            if not self.closed.done():
                self.closed.set_result(None)
            if prev is not None:
                prev()
        return on_end

    def close(self) -> None:
        """Stop watching and subscribing; the sessions stay the
        caller's."""
        self._closing = True
        if self._watch is not None:
            self._watch.cancel()
        for t in list(self._tasks):
            t.cancel()
        if not self.closed.done():
            self.closed.set_result(None)

    # -- subscriptions --

    def _subscribe(self, f: _Feed) -> None:
        if f.sub is not None or f.subscribing or f.session is None:
            return
        task = asyncio.ensure_future(self._subscribe_now(f))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _feed_track(self, f: _Feed, session, out) -> _FeedTrack:
        sub = _FeedTrack(session, out.namespace, out.trackname,
                         on_object=lambda *a, _f=f: self._on_object(_f, *a),
                         timestamp_errors=out.timestamp_errors, out=out)
        sub.on_done = lambda msg, _f=f, _s=sub: self._on_done(_f, _s, msg)
        sub.on_received = lambda _f=f, _s=sub: self._on_received(_f, _s)
        return sub

    def _route_stream_ends(self, f: _Feed, sub: _FeedTrack) -> None:
        sub.session.register_stream_end_handler(
            sub.track_alias,
            lambda g, sg, clean=True, reset_code=0, _f=f, _s=sub:
                self._stream_ended(_f, _s, g, sg, clean, reset_code))

    async def _subscribe_now(self, f: _Feed) -> None:
        out = self.track
        session = f.session
        if out is None or session is None or f.sub is not None:
            return
        f.subscribing = True
        sub = self._feed_track(f, session, out)
        f.reset_timing()
        if not self._carried():
            self._gap = self._top >= 0
        self.merge.add(f.key)
        f.back = self.publisher_restarts and self._top >= 0
        f.below = None
        f.sub = sub
        try:
            await sub.subscribe(parameters=delivery_timeout_params(
                session, self.delivery_timeout_ms))
        except Exception as e:
            f.subscribing = False
            if f.sub is sub:
                f.sub = None
                self._fold(f)
                self.merge.drop(f.key)
            (logger.debug if f.retry_s else logger.warning)(
                f"MEDIA: subscribe failed feed={f.key}: {e}")
            self._refused(f, session, e)
            return
        f.subscribing = False
        f.retry_s = 0.0
        if f.sub is not sub or f.session is not session:
            return
        self._route_stream_ends(f, sub)
        f.last_rx = f.ok_rx = _now()
        if not self._carrying(out.session):
            out.session = session
        logger.info(f"MEDIA: subscribed feed={f.key} ({self.mode})")
        self._wake.set()
        if not self._first.done():
            self._first.set_result(None)
        if self.on_subscribed is not None:
            self.on_subscribed(session)

    def _refused(self, f: _Feed, session, err: Exception) -> None:
        """A subscription through `f` failed: try a standby (FAILOVER),
        and re-dial `f` to retry it later, or with `retry_refused` ask
        again through the same session."""
        if self._closing:
            return
        if self.mode == FAILOVER and self.active == f.key:
            self._failover(f)
        f.refusal = err
        if (not self._first.done() and len(self.feeds) == 1
                and f.sub is None and not f.subscribing):
            self._first.set_exception(err)
        if f.session is not session:
            return
        if self.retry_refused:
            self._ask_again(f, session)
        elif self.on_lost is not None:
            self.on_lost(f.key)

    def _ask_again(self, f: _Feed, session) -> None:
        f.retry_s = (min(f.retry_s * 2, RETRY_MAX_S) if f.retry_s
                     else RETRY_FIRST_S)
        f.retry = asyncio.get_running_loop().call_later(
            f.retry_s, self._resubscribe, f, session)

    def _resubscribe(self, f: _Feed, session) -> None:
        """Subscribe through `f` again while `session` is still its
        session."""
        f.retry = None
        if (self._closing or f.session is not session or f.sub is not None
                or f.subscribing):
            return
        if self.mode == FAILOVER:
            if self.active is None:
                self.active = f.key
            elif self.active != f.key:
                return
        self._subscribe(f)

    def _repair_sources(self) -> list:
        """Sessions a repair may fall back to: carrying feeds first, then
        standbys, in `keys` order."""
        up = [f for f in self.feeds.values() if f.session is not None]
        return ([f.session for f in up if f.sub is not None]
                + [f.session for f in up if f.sub is None])

    def _carried(self) -> bool:
        return any(f.sub is not None for f in self.feeds.values())

    def _carrying(self, session) -> bool:
        return session is not None and any(
            f.sub is not None and f.session is session
            for f in self.feeds.values())

    def _activate(self, f: _Feed) -> None:
        """FAILOVER: `f` becomes the active relay."""
        self.active = f.key
        if self.track is not None:
            self.track.session = f.session
        if self._first.done():
            self.switches += 1
            logger.info(f"MEDIA: failover to {f.key}")
        self._subscribe(f)

    def _failover(self, lost: _Feed) -> None:
        """FAILOVER: the active relay `lost` is gone; the first standby
        up and not waiting to ask again takes over, else the next relay
        to come up or ask again."""
        self.active = None
        if self._closing:
            return
        nxt = next((g for g in self.feeds.values()
                    if g is not lost and g.session is not None
                    and g.retry is None), None)
        if nxt is not None:
            self._activate(nxt)

    def _fold(self, f: _Feed) -> None:
        s = self.merge.feeds.get(f.key)
        if s is not None:
            f.won += s.won
            f.copies += s.copies
            s.won = s.copies = 0

    def _lose(self, f: _Feed, why: str) -> None:
        """`f` no longer carries the track: drop it from the merge; what
        only it carried becomes holes, filled from the next feed to
        deliver them, FETCHing up to that."""
        out, sub = self.track, f.sub
        if out is None or sub is None or self._closing:
            return
        name = getattr(getattr(out, 'track', out), 'trackname', None)
        (logger.info if self._leaving(f) else logger.warning)(
            f"MEDIA: lost feed={f.key} track={name_text(name)} ({why})")
        f.sub = None
        if f.session is not None:
            with contextlib.suppress(Exception):
                f.session.unregister_stream_end_handler(sub.track_alias)
        if why != "session closed":
            with contextlib.suppress(Exception):
                sub.unsubscribe()
        if out.session is f.session:
            carrier = next((g for g in self.feeds.values()
                            if g.sub is not None), None)
            if carrier is not None:
                out.session = carrier.session
        self._fold(f)
        for k in self.merge.drop(f.key):
            self._holes[k] = self._taken.get(k, -1) + 1
        for k in [k for k, c in self._adopted.items() if c == f.key]:
            del self._adopted[k]
            self._holes[k] = self._taken.get(k, -1) + 1
        if not self._carried():
            self._gap = self._top >= 0

    def _lost(self, f: _Feed, why: str) -> None:
        """`f` is lost while its session is up: drop it, fail over, and
        have the caller re-dial it."""
        active = self.active == f.key
        self._lose(f, why)
        if active:
            self._failover(f)
        if self.on_lost is not None:
            self.on_lost(f.key)

    def _on_done(self, f: _Feed, sub, msg) -> None:
        if f.sub is not sub:
            return
        code = getattr(msg, 'status_code', None)
        leaving = self._leaving(f)
        if code != SubscribeDoneCode.TRACK_ENDED:
            self._lost(f, "PUBLISH_DONE")
        out = self.track
        if (self.resubscribe and not leaving and not self._closing
                and out is not None
                and code == SubscribeDoneCode.TOO_FAR_BEHIND):
            track = out.track if isinstance(out, _LocRepair) else out
            track.resubscribes += 1
            self._ask_again(f, f.session)

    @staticmethod
    def _leaving(f: _Feed) -> bool:
        return getattr(f.session, 'goaway_received', None) is not None

    def _on_received(self, f: _Feed, sub) -> None:
        if f.sub is not sub or self.track is None:
            return
        if self._leaving(f):
            # The publisher may have left this relay for another.
            self._lost(f, "PUBLISH_DONE")
        else:
            self.track._done(sub.publish_done)

    # -- objects --

    def _on_object(self, f: _Feed, msg, size, recv_us, group_id,
                   subgroup_id) -> None:
        out = self.track
        if out is None or f.sub is None:
            return
        now = _now()
        gid = getattr(msg, 'group_id', None)
        gid = group_id if gid is None else gid
        oid = msg.object_id
        if f.back:
            f.back = False
            low = self._top if len(self.feeds) == 1 else self.merge.floor
            if gid < low and all(g is f or g.sub is None
                                 for g in self.feeds.values()):
                self._restart(f, gid, oid)
        merge = self.merge
        head = oid == 0 and getattr(msg, 'status', None) in (None, 0)
        if f.note(now, head):
            # Its span is now its own: the watch re-times it.
            self._wake.set()
        k = (gid, subgroup_id)
        filled = (self._fill(f, k, oid)
                  if self._holes and subgroup_id is not None else None)
        if subgroup_id is None:
            taken = merge.take_datagram(f.key, gid, oid)
        elif filled is not None:
            taken = filled
        elif k in self._adopted:
            taken = self._adopted[k] == f.key
            if taken:
                f.won += 1
            else:
                f.copies += 1
        else:
            taken = merge.take(f.key, gid, subgroup_id, oid)
        if (not taken and self.publisher_restarts and gid < merge.floor
                and self._started_over(f, head, now)):
            self._restart(f, gid, oid)
            merge = self.merge
            taken = (merge.take_datagram(f.key, gid, oid)
                     if subgroup_id is None
                     else merge.take(f.key, gid, subgroup_id, oid))
        if head:
            merge.head(f.key, gid, len(msg.payload or b''), now, taken)
        if not taken:
            return
        if self._gap:
            self._gap = False
            top = out._top_group
            if top is not None and gid > top and oid > 0 and out.repair_s:
                # Skipped groups too: a _LocRepair does not look for them
                # while this FETCH pends; an mpeg2ts track FETCHes its own.
                first = (gid if isinstance(out, MsftsTrackSubscriber)
                         else top + 1)
                out._repair(first, 0, gid, end_object=oid)
        if gid > self._top:
            self._prune(gid - _KEEP_GROUPS)
            self._top = gid
        if subgroup_id is not None:
            self._taken[k] = oid
        out._on_object(msg, size, recv_us, gid, subgroup_id)

    def _started_over(self, f: _Feed, head: bool, now: float) -> bool:
        """`f` sent an object below the floor: True when it is an Object
        0 (`head`), `f` has sent only such objects for a group's time,
        and every other feed carrying sent only such objects or nothing
        in that time."""
        n = self._count(f)
        w = f.below
        if w is None or n != w[1] + 1:
            w = f.below = [now, n]
        else:
            w[1] = n
        if not head:
            return False
        span = max(f.group_s or 0.0, MIN_LOSS_SPAN_S)
        if now - w[0] < span:
            return False
        for g in self.feeds.values():
            if g is f or g.sub is None:
                continue
            if g.below is not None and g.below[1] == self._count(g):
                continue
            if g.last_rx is not None and now - g.last_rx < span:
                return False
        return True

    def _count(self, f: _Feed) -> int:
        """Objects from `f`, taken or not."""
        s = self.merge.feeds.get(f.key)
        return f.won + f.copies + (0 if s is None else s.won + s.copies)

    def _restart(self, f: _Feed, gid: int, oid: int) -> None:
        """`f`'s publisher started the track again at {gid, oid}: the
        merge, with every feed carrying, the holes and the track start
        over."""
        out = self.track
        assert out is not None
        via = f" through {f.key}" if len(self.feeds) > 1 else ""
        logger.info(f"MEDIA: publisher restarted at group {gid} below group "
                    f"{self._top}{via} track={name_text(out.trackname)}")
        self.restarts += 1
        for g in self.feeds.values():
            self._fold(g)
            g.below = None
        self._ended.clear()
        self.merge = ObjectMerge(self._ended)
        # Earlier groups of the new run still on their way are copies.
        self.merge.floor = gid
        for g in self.feeds.values():
            if g.sub is not None:
                self.merge.add(g.key)
        self._taken.clear()
        self._holes.clear()
        self._adopted.clear()
        self._top = -1
        self._gap = False
        out.restart(gid, oid)

    def _fill(self, f: _Feed, k: tuple, oid: int) -> Optional[bool]:
        """Holes against `f`'s object `oid` of subgroup `k`. A hole in
        `k` becomes `f`'s from the next Object due, FETCHing those before
        `oid` (True: take it); an object before that is a copy (False).
        Holes in earlier groups, and in earlier subgroups of a sliced
        track's group once `oid` opens a later one, are FETCHed to their
        end (None: not settled here)."""
        holes, out = self._holes, self.track
        if out is None:
            return None
        due = holes.get(k)
        if due is None:
            later = oid == k[1] and getattr(out, 'sliced', False)
            for h in [h for h in holes if h[0] < k[0]
                      or (later and h[0] == k[0] and h[1] < k[1])]:
                del holes[h]
                out._stream_ended(h[0], h[1], clean=False)
            return None
        if oid < due:
            f.copies += 1
            return False
        del holes[k]
        self._adopted[k] = f.key
        f.won += 1
        if oid > due and out.repair_s:
            out._repair(k[0], due, k[0], end_object=oid)
        return True

    def _prune(self, low: int) -> None:
        merge = self.merge
        if low <= merge.floor:
            return
        merge.floor = low
        merge.prune(low)
        for d in (self._taken, self._holes, self._adopted):
            for k in [k for k in d if k[0] < low]:
                del d[k]
        self._ended.difference_update([k for k in self._ended
                                       if k[0] < low])

    def _stream_ended(self, f: _Feed, sub, group_id, subgroup_id, clean,
                      code) -> None:
        if f.sub is not sub or self.track is None:
            return
        k = (group_id, subgroup_id)
        carrier = self._adopted.get(k)
        if carrier is not None:
            if carrier != f.key:
                return
        elif not self.merge.end(f.key, group_id, subgroup_id, clean,
                                self._live):
            return
        if clean:
            self._ended.add(k)
        self.track._stream_ended(group_id, subgroup_id, clean, code)

    def _live(self, key) -> bool:
        f = self.feeds.get(key)
        return f is not None and f.sub is not None

    # -- loss by silence --

    def _check_silence(self) -> Optional[float]:
        """Lose each feed silent past its span; the next time one could
        be, None for none."""
        now = _now()
        due = None
        for f in list(self.feeds.values()):
            if f.sub is None or f.subscribing or f.last_rx is None:
                continue
            span = (FIRST_OBJECT_SPAN_S
                    if self.mode == FAILOVER and f.last_rx == f.ok_rx
                    else f.span(self.setup_timeout))
            if now - f.last_rx >= span and self._silent(f):
                self._lost(f, f"no object for {span:.2f} s")
                continue
            at = f.last_rx + span
            due = at if due is None else min(due, at)
        return due

    async def _watch_loop(self) -> None:
        while not self._closing:
            due = self._check_silence()
            self._wake.clear()
            try:
                await asyncio.wait_for(
                    self._wake.wait(),
                    None if due is None else max(0.0, due - _now()))
            except asyncio.TimeoutError:
                pass

    def _silent(self, f: _Feed) -> bool:
        """`f`'s silence loses it: in MERGE once another feed delivers
        after it, in FAILOVER while a standby is up."""
        if self.track is not None and self.track.ended:
            return False
        if f.sub is not None and f.sub.publish_done is not None:
            return False
        if self.mode == MERGE:
            last = f.last_rx
            return last is not None and any(
                g is not f and g.sub is not None
                and g.last_rx is not None and g.last_rx > last
                for g in self.feeds.values())
        return any(g is not f and g.session is not None
                   for g in self.feeds.values())


class _Relay:
    """MediaFeeds: one relay's session, and a subscription through it
    (`sub`) while any track's feed has one."""

    def __init__(self, hub: "MediaFeeds", key):
        self.hub = hub
        self.key = key
        self.session = None
        self.ups = 0

    @property
    def sub(self):
        return next((tf.feeds[self.key].sub for tf in self.hub.tracks.values()
                     if tf.feeds[self.key].sub is not None), None)


class MediaFeeds:
    """Every media track of a broadcast through several relays: an
    MsftsFeeds per track over the same relay sessions, which up() and
    down() reach all of. A track losing a relay calls on_lost(key);
    on_subscribed(session) runs as each subscription is made; `closed`
    resolves once every track has ended. `repair_ms` is the FETCH budget
    of the tracks that do not repair themselves (all but mpeg2ts);
    `delivery_timeout_ms`, `playout_deadline_ms`, `publisher_restarts`,
    `retry_refused` and `resubscribe` are as MsftsFeeds'."""

    def __init__(self, mode: str, keys, *, setup_timeout: float = 30.0,
                 repair_ms: int = 0,
                 on_lost: Optional[Callable] = None,
                 on_subscribed: Optional[Callable] = None,
                 delivery_timeout_ms: int = 0,
                 playout_deadline_ms: Optional[int] = None,
                 publisher_restarts: bool = False,
                 retry_refused: bool = False,
                 resubscribe: bool = False):
        if mode not in HA_MODES:
            raise ValueError(f"mode {mode!r}")
        self.mode = mode
        self.keys = list(keys)
        self.feeds: Dict[Any, _Relay] = {k: _Relay(self, k)
                                         for k in self.keys}
        self.tracks: Dict[str, MsftsFeeds] = {}
        self.setup_timeout = setup_timeout
        self.repair_ms = repair_ms
        self.delivery_timeout_ms = delivery_timeout_ms
        self.playout_deadline_ms = playout_deadline_ms
        self.publisher_restarts = publisher_restarts
        self.retry_refused = retry_refused
        self.resubscribe = resubscribe
        self.on_lost = on_lost
        self.on_subscribed = on_subscribed
        self.rejoins = 0
        self.closed = asyncio.get_running_loop().create_future()
        self._closing = False
        self._wait_by: Optional[float] = None

    def carries(self, track) -> bool:
        return True

    def up(self, key, session) -> None:
        r = self.feeds[key]
        r.session = session
        r.ups += 1
        if r.ups > 1:
            self.rejoins += 1
        for tf in list(self.tracks.values()):
            tf.up(key, session)

    def down(self, key, why: str = "session closed") -> None:
        self.feeds[key].session = None
        for tf in list(self.tracks.values()):
            tf.down(key, why)

    def add(self, key) -> None:
        """One more relay, down until up()."""
        self.keys.append(key)
        self.feeds[key] = _Relay(self, key)
        for tf in self.tracks.values():
            tf.feeds[key] = _Feed(key)

    def adopt(self, track: LocTrackSubscriber, key,
              subscribed: bool = True) -> None:
        """MsftsFeeds.adopt(), for one more track."""
        tf = self._track_feeds()
        self.feeds[key].session = track.session
        self.tracks[track.trackname] = tf
        tf.adopt(track, key, subscribed)
        tf.closed.add_done_callback(self._track_closed)

    def settled(self, key) -> bool:
        """MsftsFeeds.settled() for every track still running."""
        return all(tf.settled(key) for tf in self.tracks.values()
                   if not tf.closed.done())

    def _track_feeds(self) -> MsftsFeeds:
        return MsftsFeeds(self.mode, self.keys,
                          setup_timeout=self.setup_timeout,
                          repair_ms=self.repair_ms, on_lost=self._lost,
                          on_subscribed=self._subscribed,
                          delivery_timeout_ms=self.delivery_timeout_ms,
                          playout_deadline_ms=self.playout_deadline_ms,
                          publisher_restarts=self.publisher_restarts,
                          retry_refused=self.retry_refused,
                          resubscribe=self.resubscribe)

    async def attach(self, track: LocTrackSubscriber) -> None:
        tf = self._track_feeds()
        # One wait for the first relay, shared by every track.
        if self._wait_by is None:
            self._wait_by = _now() + LEAD_WAIT_S
        tf.wait_by = self._wait_by
        for k, r in self.feeds.items():
            if r.session is not None:
                tf.up(k, r.session)
        name = track.trackname
        self.tracks[name] = tf
        try:
            await tf.attach(track)
        except BaseException:
            if self.tracks.get(name) is tf:
                del self.tracks[name]
            tf.close()
            raise
        tf.closed.add_done_callback(self._track_closed)

    def _lost(self, key) -> None:
        if self.on_lost is not None:
            self.on_lost(key)

    def _subscribed(self, session) -> None:
        if self.on_subscribed is not None:
            self.on_subscribed(session)

    def _track_closed(self, _fut) -> None:
        if (not self._closing and not self.closed.done()
                and all(tf.closed.done() for tf in self.tracks.values())):
            self.closed.set_result(None)

    @property
    def active(self):
        """FAILOVER: the relay the first track comes through."""
        return next((tf.active for tf in self.tracks.values()), None)

    @property
    def switches(self) -> int:
        return max((tf.switches for tf in self.tracks.values()), default=0)

    def role(self, key) -> str:
        """active, standby, feed or down."""
        if self.feeds[key].session is None:
            return "down"
        roles = {tf.role(key) for tf in self.tracks.values()}
        if self.mode == MERGE:
            return "feed" if "feed" in roles else "standby"
        return "active" if "active" in roles else "standby"

    def stats(self, key) -> dict:
        """MsftsFeeds.stats() summed over the tracks; the largest lag."""
        per = [tf.stats(key) for tf in self.tracks.values()]
        lags = [s['lag_ms'] for s in per if s['lag_ms'] is not None]
        return dict(objects=sum(s['objects'] for s in per),
                    copies=sum(s['copies'] for s in per),
                    lag_ms=max(lags) if lags else None)

    def repairs(self) -> dict:
        """FETCHes sent, Objects they brought, FETCHes given up and
        repairs skipped as too late, over the tracks."""
        out = dict(fetches=0, objects=0, expired=0, skipped=0)
        for tf in self.tracks.values():
            t = tf.track
            if t is not None:
                out['fetches'] += t.repairs
                out['objects'] += t.repaired
                out['expired'] += t.repairs_expired
                out['skipped'] += t.repairs_skipped
        return out

    def close(self) -> None:
        self._closing = True
        for tf in self.tracks.values():
            tf.close()
        if not self.closed.done():
            self.closed.set_result(None)


def _now() -> float:
    return asyncio.get_running_loop().time()
