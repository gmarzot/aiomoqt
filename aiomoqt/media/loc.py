"""LOC packaging over MoQT — draft-ietf-moq-loc-04.

A LOC object payload in the clear is the raw encoded-media chunk
(WebCodecs EncodedAudio/VideoChunk bytes): Private Properties exist only
inside a Secure Object's plaintext (§3.1.3; Secure Objects -01 §3.3).
Public metadata rides MOQ object properties
(even ID = bare vi64 value, odd ID = length-prefixed bytes — the
codec in messages/base.py already implements this rule).

Mapping (loc-04 §4): video groups rotate at random-access points with
Object 0 the RAP, ObjectID++ in decode order; audio is one object per
group. Publishers here rotate on `key_frame`, so an audio caller marks
every frame key_frame=True.

LOC carries no version on the wire, so numbering is handled by emitting
the timestamp under every id a deployed receiver might read and by
accepting all of them on receive (newest first). The legacy ids are
draft-gated: MOQT d18 §15.8 registers 0x06 and 0x02 as Track-scope
properties, so emitting them as Object Properties there is refused.
"""
from __future__ import annotations

import asyncio
import functools
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional

from ..delivery import StreamMapping
from ..track import PublishedTrack, SubscribedTrack
from ..types import ObjectStatus
from ..utils.logger import get_logger
from .sources import avcc_param_sets, hvcc_param_sets, lp_to_annexb

logger = get_logger(__name__)

# MOQ Properties registered by loc-05 §6.1.
LOC_PROP_TIMESCALE = 0x08            # vi64: timestamp units per second
LOC_PROP_VIDEO_FRAME_MARKING = 0x09  # bytes: RFC 9626 flags
LOC_PROP_AUDIO_LEVEL = 0x0C          # vi64: RFC 6464 level + voice activity
LOC_PROP_VIDEO_CONFIG = 0x0D         # bytes: extradata (avcC/hvcC/av1C…)
LOC_PROP_AUDIO_CONFIG = 0x0F         # bytes: codec config (AAC ASC…)
LOC_PROP_TIMESTAMP = 0x10            # vi64: µs since epoch unless TIMESCALE
# Codec string (UTF-8, WebCodecs registry), Track and Object scope
# (loc-05 §2.3.1.3): what a catalog-less receiver configures a decoder by.
LOC_PROP_CODECSTRING = 0x11

# RFC 9626 short-form frame marking: Start, End, Independent.
_FM_START, _FM_END, _FM_INDEPENDENT = 0x80, 0x40, 0x20

# Timestamp ids from superseded numbering, still read by deployed
# receivers: 0x06 = loc-02/loc-03 TIMESTAMP (moqlivemock), 0x02 =
# loc-01 Capture Timestamp (moq-playa).
LOC02_PROP_TIMESTAMP = 0x06
LOC01_PROP_CAPTURE_TS = 0x02

# Receive preference. 0x02 outranks 0x06 because loc-01 assigned 6 to
# Audio Level: a publisher using 0x02 is on loc-01 numbering, where a
# 0x06 alongside it is a level, not a timestamp.
_TIMESTAMP_IDS = (LOC_PROP_TIMESTAMP, LOC01_PROP_CAPTURE_TS,
                  LOC02_PROP_TIMESTAMP)
_CONFIG_IDS = (LOC_PROP_VIDEO_CONFIG, LOC_PROP_AUDIO_CONFIG)
_CONSUMED_IDS = frozenset(_CONFIG_IDS + (LOC_PROP_TIMESCALE,
                                         LOC_PROP_CODECSTRING))

# Annex B codec family → (parameter sets from config, NAL header byte is
# a parameter set).
_ANNEXB = {
    'h264': (avcc_param_sets, lambda h: (h & 0x1F) in (7, 8)),
    'h265': (hvcc_param_sets, lambda h: 32 <= ((h >> 1) & 0x3F) <= 34),
}

# MoQ Streaming Format registry (loc-02 §6.2; dropped in loc-04).
LOC_STREAMING_FORMAT_TYPE = 0x002


@dataclass
class LocFrame:
    """One encoded media chunk. `timestamp` is in track timescale units
    (µs since Unix epoch when the track carries no TIMESCALE).
    `group_id` numbers the group a key frame opens (None: next).
    `capture_us` is its wall-clock capture time for `frindell` timing.
    `end_of_group` makes it its group's last frame; `subgroup_start`
    opens a new subgroup with it, its ID the frame's Object ID. A
    subscriber that records them sets `rx_ns`, the object's network
    arrival (wall-clock ns), `at_ns`, when the subscriber got it
    (monotonic ns), and `src`, "live", "fetch" or "fec"."""
    payload: bytes
    key_frame: bool = False
    timestamp: Optional[int] = None
    extensions: Optional[Dict[int, Any]] = None
    group_id: Optional[int] = None
    capture_us: Optional[int] = None
    end_of_group: bool = False
    subgroup_start: bool = False
    rx_ns: Optional[int] = None
    at_ns: Optional[int] = None
    src: Optional[str] = None


class LocTrackPublisher(PublishedTrack):
    """Push-model LOC publisher: the app feeds frames via send_frame();
    groups rotate on key frames. Announce/subscribe handshake, relay
    forward-state handling, delivery to each peer, and PUBLISH_DONE come
    from PublishedTrack; produce() consumes the frame queue.

    `config` (codec extradata) rides VIDEO_CONFIG or AUDIO_CONFIG per
    `media_kind`, where `config_property` says: 'object' on Object 0 of
    every group, so mid-stream joiners can configure a decoder; 'track'
    as a Track Property (d16+); None nowhere, for a catalog that carries
    it.

    `codec_string` makes every object self-describing for receivers
    without a catalog: each carries CODECSTRING, and TIMESCALE when
    `timescale` is set; video objects carry VIDEO_FRAME_MARKING. Without
    TIMESCALE the timestamps are wall-clock µs, LOC's default; with it,
    LOC reads them as media time.

    `annexb` ('h264' or 'h265') sends length-prefixed video payloads as
    Annex B (loc-04 §2.1.4) with the parameter sets from `config` ahead of
    every key frame that lacks its own (§2.1.1); no VIDEO_CONFIG is sent.

    `frindell` (a utils.timing.MediaTimestamps) adds
    draft-frindell-moq-timestamp Track Properties, and OBJECT_TIMESTAMP
    from each frame's `capture_us`, beside the LOC timestamp.

    `fetch_history_bytes` of recent objects are kept to answer FETCH; 0
    refuses FETCH.
    """

    # Object properties depend on the peer's session (the timestamp ids of
    # its draft), so they are built per peer and per FETCH.
    _session_properties = True

    def __init__(self, session, namespace: str, trackname: str, *,
                 config: Optional[bytes] = None,
                 mapping: StreamMapping = StreamMapping.PER_GROUP,
                 priority: int = 128,
                 timescale: Optional[int] = None,
                 media_kind: str = "video",
                 auth_token: Optional[bytes] = None,
                 queue_size: int = 256,
                 loc01_compat: bool = False,
                 codec_string: Optional[str] = None,
                 config_property: Optional[str] = 'object',
                 annexb: Optional[str] = None,
                 fetch_history_bytes: int = 0):
        super().__init__(session, namespace, trackname,
                         priority=priority, auth_token=auth_token,
                         fetch_history_bytes=fetch_history_bytes)
        if config_property not in ('object', 'track', None):
            raise ValueError(f"config_property {config_property!r}")
        if annexb is not None and (annexb not in _ANNEXB
                                   or media_kind != 'video'):
            raise ValueError(f"annexb {annexb!r} for {media_kind}")
        self.annexb = annexb
        self._param_sets: tuple = (None, b'')
        if annexb is not None:
            config_property = None
        self.config = config
        self.config_property = config_property
        self.mapping = mapping
        self.timescale = timescale
        self.media_kind = media_kind
        self.codec_string = codec_string
        self.frindell = None
        self.frames_dropped = 0  # discarded without an object id
        self._config_id = (LOC_PROP_AUDIO_CONFIG if media_kind == "audio"
                           else LOC_PROP_VIDEO_CONFIG)
        # Unknown properties are ignored by conformant receivers, so
        # each extra timestamp id costs only a few bytes per object.
        self.loc01_compat = loc01_compat
        self._frames: asyncio.Queue = asyncio.Queue(maxsize=queue_size)

    def _timestamp_ids(self, session) -> tuple:
        """Timestamp ids to emit, given the session's negotiated draft.

        MOQT d18 §15.8 registers 0x06 (SUBGROUP_DELIVERY_TIMEOUT) and
        0x02 (OBJECT_DELIVERY_TIMEOUT) as Track-scope properties, so an
        Object Property under either id is refused there. d16 carries
        no scope rule, which is where the loc-02 ecosystem lives. An
        unknown draft emits only 0x10, the id that is legal everywhere.
        """
        draft = getattr(session, 'negotiated_draft', None)
        if draft is None or draft >= 18:
            return (LOC_PROP_TIMESTAMP,)
        if self.loc01_compat:
            return (LOC_PROP_TIMESTAMP, LOC02_PROP_TIMESTAMP,
                    LOC01_PROP_CAPTURE_TS)
        return (LOC_PROP_TIMESTAMP, LOC02_PROP_TIMESTAMP)

    async def send_frame(self, payload: bytes, *, key_frame: bool = False,
                         timestamp: Optional[int] = None,
                         extensions: Optional[Dict[int, Any]] = None,
                         group_id: Optional[int] = None,
                         capture_us: Optional[int] = None,
                         end_of_group: bool = False,
                         subgroup_start: bool = False) -> None:
        """Queue one frame (awaits when the queue is full); raises the
        error that ended production (`error`), if one did.

        `group_id` sets the group a key frame opens, so tracks fed from
        one source can keep equally numbered groups time-aligned (msf
        §4.2); ignored unless above the current group. `end_of_group`
        ends the group with this frame, its end leaving in the frame's
        write; the next frame opens a group. `subgroup_start` opens a
        new subgroup within the group at this frame."""
        if self.error is not None:
            raise self.error
        await self._frames.put(LocFrame(payload, key_frame, timestamp,
                                        extensions, group_id, capture_us,
                                        end_of_group, subgroup_start))

    def _timing_properties(self, vi64: bool) -> Dict[int, Any]:
        if self.frindell is None:
            return super()._timing_properties(vi64)
        return self.frindell.track_properties(vi64)

    def _track_properties(self, session) -> Optional[Dict[int, Any]]:
        props = super()._track_properties(session)
        if self.config_property != 'track' or self.config is None:
            return props
        return {**(props or {}), self._config_id: self.config}

    async def finish(self) -> None:
        """Signal end of track; generation drains the queue then stops."""
        await self._frames.put(None)

    def _package(self, payload: bytes, group_id: int,
                 object_id: int) -> Optional[bytes]:
        """Object payload for a numbered frame; None drops the frame
        without using its object id."""
        if self.annexb is not None:
            payload = self._annexb(payload, object_id == 0)
        return payload

    def _annexb(self, payload: bytes, key_frame: bool) -> bytes:
        """Length-prefixed NAL units as Annex B; a key frame without
        parameter sets of its own gets those of `config` first."""
        out = lp_to_annexb(payload)
        if not key_frame or self.config is None:
            return out
        from_config, is_param_set = _ANNEXB[self.annexb]
        pos = 0
        while pos + 4 < len(payload):
            if is_param_set(payload[pos + 4]):
                return out
            pos += 4 + int.from_bytes(payload[pos:pos + 4], 'big')
        if self._param_sets[0] is not self.config:
            self._param_sets = (self.config, from_config(self.config))
        return self._param_sets[1] + out

    def _now(self) -> int:
        """The wall clock in this track's timestamp units."""
        return int(time.time() * (self.timescale or 1_000_000))

    def _object_extensions(self, frame: LocFrame, group_start: bool,
                           session=None) -> Dict[int, Any]:
        exts: Dict[int, Any] = dict(frame.extensions or ())
        session = session or self.session
        ts = (frame.timestamp if frame.timestamp is not None
              else self._now())
        for prop_id in self._timestamp_ids(session):
            exts[prop_id] = ts
        if self.codec_string is not None:
            exts[LOC_PROP_CODECSTRING] = self.codec_string.encode()
            if self.timescale is not None:
                exts[LOC_PROP_TIMESCALE] = self.timescale
            if self.media_kind == "video":
                exts[LOC_PROP_VIDEO_FRAME_MARKING] = bytes([
                    _FM_START | _FM_END
                    | (_FM_INDEPENDENT if frame.key_frame else 0)])
        if group_start:
            if self.timescale is not None:
                exts[LOC_PROP_TIMESCALE] = self.timescale
            if self.config is not None and self.config_property == 'object':
                exts[self._config_id] = self.config
        return exts

    def _properties(self, frame: LocFrame, group_start: bool):
        """An object's properties for its write and the FETCH history: a
        callable taking the session, else the properties themselves (None
        for none), which the history holds without the frame."""
        if self._session_properties:
            return functools.partial(self._object_extensions, frame,
                                     group_start)
        return self._object_extensions(frame, group_start) or None

    @staticmethod
    def _next_group(frame: LocFrame, group_id: int) -> int:
        """The group a key frame opens: its `group_id` when above the
        current one, else the next."""
        if frame.group_id is not None and frame.group_id > group_id:
            return frame.group_id
        return group_id + 1

    def _prepare(self, frame: LocFrame, group_id: int,
                 obj_id: int) -> Optional[bytes]:
        """Stamp a numbered frame and package it; None drops it."""
        if frame.timestamp is None:
            frame.timestamp = self._now()
        if self.frindell is not None and frame.capture_us is not None:
            frame.extensions = {
                **(frame.extensions or {}),
                **self.frindell.object_properties(group_id, obj_id,
                                                  frame.capture_us)}
        return self._package(frame.payload, group_id, obj_id)

    async def produce(self, out) -> None:
        """Consume the frame queue until finish(), numbering each object
        once; groups rotate on key frames. Properties are built per peer,
        since the timestamp ids a peer accepts depend on its draft.

        With a FETCH history, the group in progress while paused is
        packaged into it, and a resume continues that group at its next
        object when the history holds its head."""
        history = self._history
        group_id = -1
        obj_id = 0
        subgroup = 0
        resume_on_key = True  # first group opens on a key frame
        paused_group = None   # a group opened on a key frame while paused
        ended = False         # the last frame ended its group
        while True:
            frame = await self._frames.get()
            if frame is None:
                break
            if not self.producing:
                # Forward State 0: number the frame so Largest follows the
                # source, but send nothing; reset the open group. A history
                # keeps the open group only.
                out.reset_group()
                resume_on_key = True
                if frame.key_frame or group_id < 0 or ended:
                    if paused_group is not None:
                        history.discard(paused_group)
                        paused_group = None
                    group_id = self._next_group(frame, group_id)
                    obj_id = 0
                    subgroup = 0
                    if history is not None and frame.key_frame:
                        paused_group = group_id
                if history is not None and (
                        group_id == paused_group and obj_id == 0
                        or history.first_held(group_id) == 0):
                    payload = self._prepare(frame, group_id, obj_id)
                    if payload is None:
                        self.frames_dropped += 1
                        continue
                    if frame.subgroup_start and obj_id:
                        subgroup = obj_id
                    exts = self._properties(frame, obj_id == 0)
                    if subgroup:
                        self._on_produced(group_id, obj_id, payload, exts,
                                          subgroup_id=subgroup)
                    else:
                        self._on_produced(group_id, obj_id, payload, exts)
                else:
                    self._note_largest(group_id, obj_id)
                    self.frames_dropped += 1
                obj_id += 1
                ended = frame.end_of_group
                continue
            if resume_on_key and not frame.key_frame:
                # With its head held the open group continues; each peer's
                # lane rejoins it as its Forward State returns to 1.
                if history is None or history.first_held(group_id) != 0:
                    self.frames_dropped += 1
                    continue
            resume_on_key = False
            paused_group = None
            if frame.key_frame or group_id < 0 or ended:
                group_id = self._next_group(frame, group_id)
                obj_id = 0
                subgroup = 0
            group_start = obj_id == 0
            payload = self._prepare(frame, group_id, obj_id)
            if payload is None:
                self.frames_dropped += 1
                continue
            exts = self._properties(frame, group_start)
            if frame.subgroup_start and not group_start:
                subgroup = obj_id
                await out.write(group_id, obj_id, payload, extensions=exts,
                                subgroup_start=True,
                                end_of_group=frame.end_of_group)
            else:
                await out.write(group_id, obj_id, payload, extensions=exts,
                                group_start=group_start,
                                end_of_group=frame.end_of_group)
            self._note_largest(group_id, obj_id)
            obj_id += 1
            ended = frame.end_of_group
            self._total_sent += 1
            self._total_bytes += len(payload)


class LocTrackSubscriber(SubscribedTrack):
    """Subscribes to a LOC track and delivers LocFrames in arrival
    order via on_frame(frame, group_id, object_id). Decoder config is
    captured from VIDEO_CONFIG / AUDIO_CONFIG Object or Track Properties
    (set_config()
    seeds it from a catalog initRef instead); timestamps are read under
    any LOC numbering, newest first. Arrival order == decode order for
    single-subgroup tracks; temporal-layer merge is not implemented.

    on_arrival(msg, recv_us, group_id, subgroup_id, frame) sees every
    object first, status markers and rejected objects included
    (frame=None), with its receive wall-clock µs.
    """

    def __init__(self, session, namespace: str, trackname: str = None,
                 on_frame: Optional[Callable] = None,
                 auth_token: Optional[bytes] = None,
                 on_arrival: Optional[Callable] = None,
                 timestamp_errors: str = 'cancel'):
        super().__init__(session, namespace, trackname,
                         on_object=self._on_object, auth_token=auth_token,
                         timestamp_errors=timestamp_errors)
        self.on_frame = on_frame
        self.on_arrival = on_arrival
        self.config: Optional[bytes] = None
        self.timescale: Optional[int] = None
        # The catalog's timescale, for objects that carry no TIMESCALE.
        self.catalog_timescale: Optional[int] = None
        self.codec_string: Optional[str] = None
        self.frames_received = 0
        self.objects_rejected = 0

    def set_config(self, config: Optional[bytes]) -> None:
        """Seed decoder config out-of-band (catalog initRef, §5.2.13)."""
        self.config = config

    def take_track_properties(self, msg) -> None:
        """Track Properties as SubscribedTrack keeps them, and decoder
        config from a VIDEO_CONFIG or AUDIO_CONFIG among them."""
        super().take_track_properties(msg)
        for prop_id in _CONFIG_IDS:
            value = (self.properties or {}).get(prop_id)
            if isinstance(value, (bytes, bytearray, memoryview)):
                self.config = bytes(value)

    def _unpackage(self, msg, group_id: int) -> Optional[bytes]:
        """Frame payload of a received object; None rejects it (no
        on_frame)."""
        return bytes(msg.payload)

    def media_s(self, msg) -> Optional[float]:
        """A received object's media time in seconds, for its receiver
        deadline: its TIMESTAMP in the units of its TIMESCALE, the
        track's or the catalog's, else wall-clock µs (loc-04). None
        without one."""
        exts = getattr(msg, 'extensions', None)
        if not exts:
            return None
        ts = next((exts[p] for p in _TIMESTAMP_IDS if p in exts), None)
        if not isinstance(ts, int):
            return None
        scale = (exts.get(LOC_PROP_TIMESCALE) or self.timescale
                 or self.catalog_timescale or 1_000_000)
        return ts / scale

    def _on_object(self, msg, size, recv_us, group_id, subgroup_id) -> None:
        gid = getattr(msg, 'group_id', None)
        gid = gid if gid is not None else group_id
        # End-of-group / end-of-track markers carry no media.
        if getattr(msg, "status", None) not in (None, ObjectStatus.NORMAL):
            if self.on_arrival:
                self.on_arrival(msg, recv_us, gid, subgroup_id, None)
            return
        exts = msg.extensions or {}
        for prop_id in _CONFIG_IDS:
            if prop_id in exts:
                self.config = bytes(exts[prop_id])
        if LOC_PROP_TIMESCALE in exts:
            self.timescale = exts[LOC_PROP_TIMESCALE]
        if LOC_PROP_CODECSTRING in exts:
            self.codec_string = bytes(exts[LOC_PROP_CODECSTRING]).decode(
                'utf-8', 'replace')
        ts = next((exts[p] for p in _TIMESTAMP_IDS if p in exts), None)
        # Redundant copies of the chosen timestamp are noise; an id
        # holding a different value carries something else (loc-01
        # Audio Level at 0x06) and is passed through.
        consumed = _CONSUMED_IDS.union(
            p for p in _TIMESTAMP_IDS if exts.get(p, object()) == ts)
        payload = self._unpackage(msg, gid)
        if payload is None:
            if self.on_arrival:
                self.on_arrival(msg, recv_us, gid, subgroup_id, None)
            return
        frame = LocFrame(
            payload=payload,
            key_frame=(msg.object_id == 0),
            timestamp=ts,
            extensions={k: v for k, v in exts.items()
                        if k not in consumed} or None,
        )
        self.frames_received += 1
        if self.on_arrival:
            self.on_arrival(msg, recv_us, gid, subgroup_id, frame)
        self._deliver(frame, gid, msg.object_id)

    def _deliver(self, frame: LocFrame, group_id: int, object_id: int) -> None:
        """Hand a received frame to on_frame."""
        if self.on_frame:
            self.on_frame(frame, group_id, object_id)
