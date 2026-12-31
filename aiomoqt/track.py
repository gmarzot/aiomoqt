"""MoQT Track abstractions — protocol state machine for published and subscribed tracks.

Tracks own the protocol flow and provide a clean interface
for applications to publish and subscribe without knowing wire details.

Usage:
    # Publisher
    track = PublishedTrack(session, "bench", "500k-30fps-x1",
                           object_size=500000, group_size=30, rate=30)
    await track.publish()
    await track.wait_closed()

    # Subscriber
    track = SubscribedTrack(session, "bench")
    track.on_object = stats.on_object
    await track.subscribe()
    await track.wait_closed()

    # Join (subscribe + fetch for playback buffer fill)
    # Uses session.join() directly — fetch is a protocol primitive,
    # not a Track subclass.
    sub_resp, fetch_resp = await session.join(
        namespace="bench", track_name="track", joining_start=3)
    # session.on_fetch_object fires for historic objects
    # session.on_object_received fires for live objects
"""
import asyncio
import time
from functools import partial
from dataclasses import dataclass
from enum import Enum, IntEnum
from typing import Any, Callable, Dict, Optional, Tuple, Union

from .types import (
    FetchType, MOQTRequestError, MOQTStreamStopped, ParamType, FilterType,
    ForwardingPreference, GroupOrder, LOC_TIMESTAMP, MOQT_DEFAULT_PRIORITY,
    ObjectStatus, RequestErrorCode, StreamResetCode, SubscribeDoneCode,
    SCHEDULING, STREAM_BAND_PADDING, to_stream_priority,
)
from .delivery import (
    PUBLISHER_LANE_BYTES, DatagramTooLarge, FanoutDelivery, FillPlace,
    FillStreams, HeadTrace, ObjectHistory, StreamMapping, SubgroupDelivery,
    default_group_order, live_rank, properties_charge,
)
from .messages import (
    Fetch, FetchHeader, LocationFilter, MOQTMessage, ObjectDatagram, PublishOk,
    RequestError, RequestOk, RequestUpdate,
)
from .messages.base import BUF_SIZE
from .messages.data import FETCH_FLAGS_END_TIMED_OUT, FETCH_FLAGS_END_UNKNOWN
from .messages.params import (
    U64_MAX, D20ParamType, LocationFilterType, fill_range,
)
from .messages.fetch import _is_joining
from .utils.buffer import Buffer, BufferReadError
from .utils.format import fmt_bps, fmt_rate
from .utils.logger import (
    TRACE, get_category_logger, get_logger, name_text, ns_text)
from .utils.payload import counted
from .utils.timing import (
    TimestampMalformed, TimestampWriter, TrackTiming, check_object,
)

logger = get_logger(__name__)
data_log = get_category_logger("data")

# FETCH history charge of the generators' {LOC_TIMESTAMP: int} properties.
_LOC_TS_CHARGE = properties_charge({LOC_TIMESTAMP: 0})


def _log_left(session, msg: str) -> None:
    """A subscriber's leave, logged as its session logs request ends."""
    log_end = getattr(session, '_log_request_end', None)
    if log_end is None:
        logger.info(msg)
    else:
        log_end(logger, msg)


def _largest_object_param(session, largest: tuple) -> dict:
    """LARGEST_OBJECT for a reply: an inline Location at d18, a
    length-prefixed pair of varints at d16."""
    if ParamType.LARGEST_OBJECT in session._profile.location_params:
        return {ParamType.LARGEST_OBJECT: largest}
    buf = Buffer(capacity=16)
    buf.push_uint_var(largest[0])
    buf.push_uint_var(largest[1])
    return {ParamType.LARGEST_OBJECT: buf.data_slice(0, buf.tell())}


def _checked_immutable(props, what: str = "Immutable Properties"
                       ) -> Optional[Dict[int, Union[int, bytes]]]:
    """Track Properties as given, refused when they could not be sent as
    Key-Value-Pairs or would carry Immutable Properties (§12.7)."""
    if not props:
        return None
    props = dict(props)
    if MOQTMessage.IMMUTABLE_PROPERTIES in props:
        raise ValueError(f"{what} cannot contain Immutable Properties")
    for ptype, value in props.items():
        if ptype % 2 == 0:
            if not isinstance(value, int):
                raise ValueError(f"property 0x{ptype:x} (even) takes an int")
            # The varint range every draft can encode.
            if not 0 <= value < 1 << 62:
                raise ValueError(f"property 0x{ptype:x} value {value} is "
                                 f"outside 0..2^62-1")
        if ptype % 2 == 1:
            if not isinstance(value, (bytes, bytearray)):
                raise ValueError(f"property 0x{ptype:x} (odd) takes bytes")
            props[ptype] = bytes(value)
    try:
        MOQTMessage._check_property_ranges(props)
    except Exception as e:
        raise ValueError(str(e)) from None
    return props


def _reply_properties(msg) -> Optional[Dict[int, Any]]:
    """Track Properties of a SUBSCRIBE_OK, PUBLISH, FETCH_OK or REQUEST_OK."""
    props = getattr(msg, 'track_extensions', None)
    if props is None:
        props = getattr(msg, 'track_properties', None)
    return props


def merge_track_properties(props: Optional[Dict[int, Any]], vi64: bool
                           ) -> Tuple[Dict[int, Any],
                                      Optional[Dict[int, Any]], frozenset]:
    """(merged view, Immutable Properties, types seen more than once) of
    received Track Properties. The merged view unwraps Immutable
    Properties (0x0B) beside the top-level ones."""
    if not props:
        return {}, None, frozenset()
    merged = dict(props)
    dups = set(getattr(props, 'duplicates', ()))
    raw = merged.pop(MOQTMessage.IMMUTABLE_PROPERTIES, None)
    if raw is None:
        return merged, None, frozenset(dups)
    raw = bytes(raw)
    try:
        inner = MOQTMessage._extensions_decode(
            Buffer(data=raw, vi64=vi64), with_length=False,
            buf_end=len(raw), lenient=False) or {}
    except (BufferReadError, RuntimeError, ValueError):
        # Unreachable for a reply the codec accepted (§12.7 check).
        return merged, None, frozenset(dups)
    dups.update(getattr(inner, 'duplicates', ()))
    dups.update(merged.keys() & inner.keys())
    for ptype, value in inner.items():
        merged.setdefault(ptype, value)
    return merged, dict(inner), frozenset(dups)


class TrackState(IntEnum):
    """Track lifecycle states."""
    IDLE = 0
    ANNOUNCED = 1       # publish_namespace sent/received
    PUBLISHED = 2       # publish (track) sent/received
    SUBSCRIBED = 3      # subscribe active, data flowing
    CLOSED = 4


class TrackEndKind(str, Enum):
    """What ended a subscribed track."""
    DONE = 'done'                       # PUBLISH_DONE received
    CANCELLED = 'cancelled'             # unsubscribe()
    MALFORMED = 'malformed'             # cancelled as malformed (§12.1)
    SESSION_CLOSED = 'session_closed'   # session closed without PUBLISH_DONE


@dataclass(frozen=True)
class TrackEnd:
    """How a subscribed track ended. code and reason: the PUBLISH_DONE's
    status code and reason, the malformed reason, or the session close's
    error code and reason phrase."""
    kind: TrackEndKind
    code: Optional[int] = None
    reason: Optional[str] = None

    @property
    def completed(self) -> bool:
        """Ended by PUBLISH_DONE with TRACK_ENDED or SUBSCRIPTION_ENDED."""
        return (self.kind is TrackEndKind.DONE
                and self.code in (SubscribeDoneCode.TRACK_ENDED,
                                  SubscribeDoneCode.SUBSCRIPTION_ENDED))


class ReceiveTally:
    """A received track's subgroup streams as the session binds and ends
    them: those the publisher reset, and groups received whole. A group
    is whole once its end has come (an END_OF_GROUP object, or a FIN with
    the END_OF_GROUP bit) and each of its streams seen began at its
    subgroup's first object (FIRST_OBJECT) and ended with a FIN; decided
    as its last open stream ends. A subgroup that never arrives is not
    seen."""

    __slots__ = ('streams_reset', 'groups_completed', '_groups')

    # Groups followed at once; past it the oldest is dropped, uncounted.
    RECENT = 64

    def __init__(self):
        self.streams_reset = 0
        self.groups_completed = 0
        # group -> [open streams, not whole, end seen]
        self._groups: Dict[int, list] = {}

    def opened(self, group: int, first_object: bool) -> None:
        g = self._groups.get(group)
        if g is None:
            g = self._groups[group] = [0, False, False]
            if len(self._groups) > self.RECENT:
                del self._groups[next(iter(self._groups))]
        g[0] += 1
        if not first_object:
            g[1] = True

    def ended(self, group: int, clean: bool, group_end: bool,
              reset: bool) -> None:
        if reset:
            self.streams_reset += 1
        g = self._groups.get(group)
        if g is None:
            return
        g[0] -= 1
        if not clean:
            g[1] = True
        if group_end:
            g[2] = True
        if g[0] <= 0 and g[2]:
            del self._groups[group]
            if not g[1]:
                self.groups_completed += 1


_ORDERS = (GroupOrder.ASCENDING, GroupOrder.DESCENDING)


def publisher_group_order(msg) -> int:
    """The publisher's group order a SUBSCRIBE_OK or PUBLISH gives: its
    group_order once decoded, else its Track Properties'."""
    if getattr(msg, 'group_order', None) == GroupOrder.DESCENDING:
        return int(GroupOrder.DESCENDING)
    return default_group_order(getattr(msg, 'track_extensions', None))


class Track:
    """Base MoQT track — shared state for published and subscribed tracks.

    Owns namespace, trackname, and protocol state. Subclasses implement
    the publisher or subscriber side of the protocol.
    """

    # True suppresses the track's own stats and status prints.
    _quiet: bool = False

    def __init__(
        self,
        session,  # MOQTSession
        namespace: str,
        trackname: str = 'track',
        object_size: int = 1024,
        group_size: int = 60,
        num_subgroups: int = 1,
        rate: float = 0,
    ):
        """
        rate is the AGGREGATE target objects/sec across all subgroup
        streams (0 = max, no pacing). Per-stream emit pacing is derived
        as rate / num_subgroups inside the send loop, so num_subgroups
        only changes parallelism — not offered load. Live mutation of
        self.rate still picks up on the next iteration.
        """
        self.session = session
        self.namespace = namespace
        self.trackname = trackname
        self.object_size = object_size
        self.group_size = group_size
        self.num_subgroups = num_subgroups
        self.rate = rate
        self.track_alias: int = 0
        self.request_id: Optional[int] = None
        self.state: TrackState = TrackState.IDLE
        self._tasks: set = set()

    @property
    def fqtn(self) -> str:
        """Fully qualified track name; trackname may be None pre-discovery."""
        return f"{self.namespace}/{self.trackname or '*'}"

    @property
    def _log_name(self) -> str:
        """The track as log lines name it: "<namespace> track=<name>"."""
        ns = self.namespace
        if isinstance(ns, str):
            from .protocol import _MOQTSessionMixin
            ns = _MOQTSessionMixin._make_namespace_tuple(ns)
        name = self.trackname
        return (f"{ns_text(ns)} "
                f"track={'*' if name is None else name_text(name)}")

    def __repr__(self):
        return f"{self.__class__.__name__}({self.fqtn}, state={self.state.name})"


# 1-in-N gate for the paced fall-through yield. sleep(0) costs a few
# microseconds; at -r 70000 every-iter cost dominates throughput. ~2 kHz
# yields keeps RX dispatch fair (the prior raw-QUIC P=8 BBR cwin collapse
# required near-zero yields). Power of two so the gate is a bitwise AND.
_PACED_YIELD_EVERY = 32

# Reserved wire-header margin when checking object_size against the
# transport's datagram payload ceiling: type/alias/group/object varints
# + priority byte + the per-object timestamp extension.
_DGRAM_HEADER_MARGIN = 48


# A subscription's filter window (§5.1.2): (start Location, end group or
# None[, last object of the end group]). Two strings stand for a window
# whose End Group is behind production: _ENDED until its streams close,
# _DONE once PUBLISH_DONE went.
_UNFILTERED = ((0, 0), None)
_ENDED = "ended"
_DONE = "done"
# SubscribedTrack.resubscribe: longest wait between tries; an ending this
# soon after the last try counts as being ended again.
RESUBSCRIBE_MAX_S = 30.0


def resubscribe_wait(last: Optional[float], wait: float, now: float) -> float:
    """Seconds to wait before subscribing again after TOO_FAR_BEHIND: 0,
    then 1, 2, 4 ... RESUBSCRIBE_MAX_S while each ending comes within
    RESUBSCRIBE_MAX_S of the last try at `last`; `wait` is the last wait."""
    if last is None or now - last >= RESUBSCRIBE_MAX_S:
        return 0.0
    return min(max(1.0, 2 * wait), RESUBSCRIBE_MAX_S)


def _filter_window(filter_type, start_group, start_object, end_group,
                   largest) -> tuple:
    """The Locations a subscription filter admits, given the Largest
    Location when it was applied."""
    if filter_type == FilterType.LATEST_OBJECT:
        start = (0, 0) if largest is None else (largest[0], largest[1] + 1)
    elif filter_type == FilterType.NEXT_GROUP_START:
        start = (0, 0) if largest is None else (largest[0] + 1, 0)
    elif filter_type in (FilterType.ABSOLUTE_START,
                         FilterType.ABSOLUTE_RANGE):
        start = (start_group or 0, start_object or 0)
    else:
        return _UNFILTERED
    return start, (end_group if filter_type == FilterType.ABSOLUTE_RANGE
                   else None)


def _location_window(lf: LocationFilter, largest) -> tuple:
    """The window of a d20+ Location Filter (§5.1.2), given the Largest
    Location when it was applied."""
    t = lf.type
    if t == LocationFilterType.NONE:
        return _UNFILTERED
    if t == LocationFilterType.NEXT_OBJECT:
        start = (0, 0) if largest is None else (largest[0], largest[1] + 1)
    elif t == LocationFilterType.RELATIVE_START:
        next_group = 0 if largest is None else largest[0] + 1
        start = (max(0, next_group - lf.start_group), 0)
    else:
        start = (lf.start_group, lf.start_object)
    if t == LocationFilterType.ABSOLUTE_GROUP_END:
        return start, lf.end_group
    if t == LocationFilterType.ABSOLUTE_RANGE:
        return start, lf.end_group, lf.end_object
    return start, None


def _subscription_window(msg, largest) -> tuple:
    """The window a SUBSCRIBE or REQUEST_UPDATE asks for."""
    lf = getattr(msg, 'location_filter', None)
    if lf is not None:
        return _location_window(lf, largest)
    return _filter_window(getattr(msg, 'filter_type', None),
                          getattr(msg, 'start_group', None),
                          getattr(msg, 'start_object', None),
                          getattr(msg, 'end_group', None), largest)


class _SubgroupSender:
    """One subgroup of a generate() run for one peer. A stream opens at
    the first object the subscription's window admits and ends with the
    group (END_OF_GROUP on subgroup 0); objects outside the window are
    not sent (§5.1.2)."""

    def __init__(self, track, session, sub, track_alias: int,
                 subgroup_id: int, priority: int):
        self.track = track
        self.session = session
        self.sub = sub
        self.track_alias = track_alias
        self.subgroup_id = subgroup_id
        self.priority = priority
        track._hold_priority(sub)
        self.band = track._stream_band(session, priority, sub)
        self.chain = track._chain(session, track_alias)
        self.group_id = 0
        self.header = None
        self.stream_id = None
        # The peer stopped this group's stream (§11.3.2: not reopened).
        self.stopped = False
        # The open stream lacks objects of the window: reset, not FIN.
        self.short = False

    def new_group(self, group_id: int) -> None:
        """End the open stream; the next object starts `group_id`."""
        self.end_stream()
        self.stopped = False
        self.short = False
        self.header = self.session.subgroup_header(
            track_alias=self.track_alias,
            group_id=group_id,
            subgroup_id=self.subgroup_id,
            publisher_priority=self.priority,
            extensions_present=True,
        )
        self.group_id = group_id

    def end_stream(self) -> None:
        if self.stream_id is None:
            return
        end = self.end_bytes()
        if end is None:
            self.reset()
            return
        self.session.stream_write(self.stream_id, end, end_stream=True)
        self.closed()

    def end_bytes(self) -> Optional[bytes]:
        """What ends the open stream after the group's last object, with
        a FIN: END_OF_GROUP on subgroup 0, else nothing. None when the
        stream is short and must be reset instead."""
        if self.short:
            return None
        if self.subgroup_id == 0 and not self.sub.excludes_end(
                self.header.group_id, self.track.group_size):
            return self.header.end_group(
                object_id=self.track.group_size).data
        return b""

    def closed(self) -> None:
        """The open stream has ended."""
        self.stream_id = None
        self.sub.senders.discard(self)
        self.track._stream_closed(self.sub)

    def encode_open(self, object_id: int, payload: bytes, extensions):
        """Wire bytes for an object on this subgroup's open stream while the
        subscription forwards unfiltered; None when send() must handle it."""
        sub = self.sub
        if (self.stream_id is None or not sub.forward
                or sub.window is not _UNFILTERED):
            return None
        return self.header.next_object_bytes(
            payload, extensions, ObjectStatus.NORMAL, object_id)

    async def send(self, object_id: int, payload: bytes,
                   extensions, last: bool = False) -> int:
        """Write one object, ending the stream with it when it is the
        group's `last` on this subgroup; bytes written, 0 when the window
        excludes it."""
        sub = self.sub
        if self.stopped or not (
                sub.forward and sub.window is _UNFILTERED) and not sub.passes(
                self.header.group_id, object_id):
            return 0
        session = self.session
        data = end = None
        try:
            if self.stream_id is None:
                self.header.first_object = object_id == self.subgroup_id
                initial = self.header.serialize().data
                head = self._head(object_id)
                if not head:
                    # Header, object and any end open the stream together.
                    data = self.header.next_object_bytes(
                        payload, extensions, ObjectStatus.NORMAL, object_id)
                    end = self.end_bytes() if last else None
                    initial += data if end is None else data + end
                if session._close_err is not None:
                    raise asyncio.CancelledError
                # Held open from here: PUBLISH_DONE waits for the open.
                self.track._stream_opened(self.sub)
                if self.chain is None:
                    opening = session.open_uni_stream(
                        initial=initial, priority=self.band,
                        end_stream=end is not None)
                else:
                    opening = session.open_uni_stream(
                        initial=initial, priority=self.band,
                        end_stream=end is not None, chain=self.chain,
                        order=live_rank(self.group_id))
                opening = asyncio.ensure_future(opening)
                try:
                    self.stream_id = await asyncio.shield(opening)
                except asyncio.CancelledError:
                    opening.add_done_callback(
                        lambda done, header=self.header:
                        self._opened_late(done, header))
                    raise
                except BaseException:
                    self.track._stream_closed(self.sub)
                    raise
                self.sub.stream_count += 1
                self.sub.senders.add(self)
                for earlier in head:
                    await session.stream_write_drain(self.stream_id, earlier)
            if data is None:
                data = self.header.next_object_bytes(
                    payload, extensions, ObjectStatus.NORMAL, object_id)
                end = self.end_bytes() if last else None
                if session._close_err is not None:
                    raise asyncio.CancelledError
                await session.stream_write_drain(
                    self.stream_id, data if end is None else data + end,
                    end_stream=end is not None)
            if end is not None:
                self.closed()
        except MOQTStreamStopped:
            self.stop()
            return 0
        return len(data)

    def _opened_late(self, opening, header) -> None:
        """An open that outlived its producer: the stream, with the data
        it carried, counts toward the subscription (§9.9) and is reset."""
        if not opening.cancelled() and opening.exception() is None:
            self.sub.stream_count += 1
            if self.session._close_err is None:
                self._reset_stream(opening.result(), header)
        self.track._stream_closed(self.sub)

    def _head(self, object_id: int) -> list:
        """A stream opening past the first object the window admits in
        its group (resumed mid-group) first carries the earlier objects
        from the history, encoded here; lacking any, it is marked short
        (§11.3.2)."""
        group_id = self.header.group_id
        step = self.track.num_subgroups
        first = max(self.sub.window[0], (group_id, 0))[1]
        first += (self.subgroup_id - first) % step
        missing = range(first, object_id, step)
        if not missing:
            return []
        history = self.track._history
        held = {} if history is None else history._held(
            (group_id, first), (group_id, object_id - 1))
        recs = [held.get((group_id, oid)) for oid in missing]
        if any(r is None or (r[0] or 0) != self.subgroup_id for r in recs):
            self.short = True
            return []
        session = self.session
        out = []
        for oid, (_, payload, exts, *_) in zip(missing, recs):
            if callable(exts):
                exts = exts(session)
            out.append(self.header.next_object_bytes(
                payload, exts, ObjectStatus.NORMAL, oid))
        return out

    def stop(self) -> None:
        """The peer stopped the stream, which the session has reset: skip
        the rest of the group."""
        self.stopped = True
        if self.stream_id is None:
            return
        self.stream_id = None
        self.sub.senders.discard(self)
        self.track._stream_closed(self.sub)

    def reset(self) -> None:
        """Abandon the open stream: a RESET tells the subscriber it
        ended."""
        if self.stream_id is None:
            return
        if self.session._close_err is None:
            self._reset_stream(self.stream_id, self.header)
        self.stream_id = None
        self.sub.senders.discard(self)
        self.track._stream_closed(self.sub)

    def _reset_stream(self, stream_id: int, header) -> None:
        """The reset keeps the header: without it the subscriber cannot
        count the stream (§11.3.2)."""
        self.session.stream_reset(stream_id, StreamResetCode.CANCELLED,
                                  reliable_size=len(header.serialize().data))


# d18+ SUBGROUP_DELIVERY_TIMEOUT message parameter (§10.2.3).
SUBGROUP_DELIVERY_TIMEOUT = 0x06


def _min_nonzero(a: int, b: int) -> int:
    """The smaller of two timeouts where 0 means none."""
    return min(a, b) if a and b else (a or b)


def _drop_cancelled(task: asyncio.Future) -> None:
    """A cancelled task keeps its CancelledError, whose traceback holds the
    task's frames and what they reference: taking it frees them without a
    GC pass."""
    if task.cancelled():
        try:
            task.result()
        except asyncio.CancelledError:
            pass


def _answered(sub, error=None) -> None:
    """Settle the answer to the subscription's PUBLISH (see answered())."""
    if sub.answer is not None and not sub.answer.done():
        sub.answered_at = time.monotonic()
        sub.answer.set_result(error)


class FetchRefused(Exception):
    """Raised by PublishedTrack.fetch_range() to answer a FETCH with
    REQUEST_ERROR. `code` is a RequestErrorCode, encoded for the session's
    draft; one the draft lacks is sent as INTERNAL_ERROR."""

    def __init__(self, code: int, reason: str):
        super().__init__(reason)
        self.code = code
        self.reason = reason


_FetchRefused = FetchRefused


class _Subscription:
    """One subscription's handshake state for a published track: its
    alias, request, Forward State, subscribers and what PUBLISH_DONE owes
    it. From d20 a session may hold several to one track (§3.1)."""

    __slots__ = ('session', 'track_alias', 'request_id',
                 'subscribe_request_id', 'subscribers', 'state', '_forward',
                 'done', 'stream_count', '_generating', 'delivery', 'joining',
                 '_window', 'open_streams', 'end_status', 'senders',
                 'fill_streams', 'fills', 'filling', 'location_filter',
                 'group_order', 'object_timeout', 'subgroup_timeout', 'updated_request',
                 'priorities', 'tasks', 'answer', 'published_at',
                 'answered_at', 'took_at', 'paused_s', 'paused_at',
                 'done_status')

    def __init__(self, session):
        self.session = session
        self.track_alias: int = 0
        self.request_id: Optional[int] = None
        # request_id from the relay's SUBSCRIBE, for PUBLISH_DONE.
        self.subscribe_request_id = None
        # Request ids subscribed through this peer; it idles when this
        # drains and restarts for the next subscriber.
        self.subscribers: set = set()
        self.state: TrackState = TrackState.IDLE
        self.delivery = None
        # Subscription Forward State (§5.1): objects flow only while 1.
        self._forward = True
        # PUBLISH_DONE sent: nothing restarts production after this
        # (relays reject "publish after publishDone").
        self.done = False
        self.stream_count = 0
        self._generating = False
        # Request id -> Joining Location (§5.1): the Largest Location
        # reported as its Forward State became 1, None if nothing existed.
        self.joining: Dict[int, Optional[tuple]] = {}
        # Filter window (§5.1.2) and the streams open under it.
        self._window = _UNFILTERED
        self.open_streams = 0
        # PUBLISH_DONE status for a subscription ended under the track.
        self.end_status = SubscribeDoneCode.SUBSCRIPTION_ENDED
        # _SubgroupSenders with a stream open for this peer.
        self.senders: set = set()
        # Fill fetch streams opened for this peer (d20 §5.1.3), and the
        # tasks serving them.
        self.fill_streams = 0
        self.fills: set = set()
        # Its fill and joining FETCH streams that move with its band.
        self.filling = FillStreams(session)
        # The subscription's Location Filter and group order, for fills.
        self.location_filter = None
        self.group_order = None
        # Subscriber's OBJECT_ and SUBGROUP_DELIVERY_TIMEOUT in ms (§8);
        # 0 sets none. d16 DELIVERY_TIMEOUT is the object timeout.
        self.object_timeout = 0
        self.subgroup_timeout = 0
        # Request whose Forward State a REQUEST_UPDATE has set.
        self.updated_request = None
        # Request id -> its SUBSCRIBER_PRIORITY (§5.1.1).
        self.priorities: Dict[int, int] = {}
        # generate() producer tasks serving this subscription.
        self.tasks: set = set()
        # The peer's answer to our latest PUBLISH: None once accepted, else
        # the MOQTRequestError refusing it; see answered().
        self.answer: Optional[asyncio.Future] = None
        # Monotonic times: our latest PUBLISH sent and answered, and its
        # request (or the peer's SUBSCRIBE) established; see took().
        self.published_at: Optional[float] = None
        self.answered_at: Optional[float] = None
        self.took_at: Optional[float] = None
        # Seconds at Forward State 0 since took(), and when the current
        # pause began.
        self.paused_s = 0.0
        self.paused_at: Optional[float] = None
        # (request ID, status code, reason) of the PUBLISH_DONE we sent.
        self.done_status: Optional[tuple] = None

    @property
    def priority(self) -> int:
        """Subscriber priority the peer's objects go under: its most
        urgent request's, 128 with none (§9.20.7)."""
        return min(self.priorities.values()) if self.priorities else 128

    @property
    def forward(self):
        return self._forward

    @forward.setter
    def forward(self, value) -> None:
        if self.took_at is not None and bool(value) != bool(self._forward):
            now = time.monotonic()
            if value:
                self.paused_s += now - self.paused_at
                self.paused_at = None
            else:
                self.paused_at = now
        self._forward = value
        self._gate()

    def took(self) -> None:
        """Its request is established: time paused counts from now."""
        now = time.monotonic()
        self.took_at = now
        self.paused_s = 0.0
        self.paused_at = None if self._forward else now

    def pause_time(self) -> Optional[float]:
        """Seconds at Forward State 0 since it was established; None
        before."""
        if self.took_at is None:
            return None
        at = self.paused_at
        return self.paused_s + (0.0 if at is None else time.monotonic() - at)

    @property
    def generating(self) -> bool:
        return self._generating

    @generating.setter
    def generating(self, value: bool) -> None:
        self._generating = value
        self._gate()

    def _gate(self) -> None:
        """Hand the peer's send lane whether objects flow to it."""
        lane = getattr(self.delivery, "lane", None)
        if lane is not None:
            lane.gate = bool(self._forward and self._generating)

    @property
    def window(self):
        return self._window

    @window.setter
    def window(self, value) -> None:
        self._window = value
        self._filter()

    def _filter(self) -> None:
        """Give the peer's delivery its filter; none while unfiltered."""
        if self.delivery is not None:
            self.delivery.passes = (None if self._window is _UNFILTERED
                                    else self.passes)

    def take_timeouts(self, params, prof) -> None:
        """Record the delivery timeouts a SUBSCRIBE, PUBLISH_OK or
        REQUEST_UPDATE carries; absent ones keep their value."""
        if not params:
            return
        value = params.get(ParamType.DELIVERY_TIMEOUT)
        if isinstance(value, int):
            self.object_timeout = value
        value = params.get(SUBGROUP_DELIVERY_TIMEOUT)
        if prof.vi64 and isinstance(value, int):
            self.subgroup_timeout = value

    def passes(self, group_id: int, object_id: int) -> bool:
        """True when the subscription takes this Location: Forward State 1
        (§5.1) and inside its filter (§5.1.2)."""
        window = self._window
        if not self._forward or isinstance(window, str):
            return False
        end_group = window[1]
        if (group_id, object_id) < window[0]:
            return False
        if end_group is None or group_id < end_group:
            return True
        return group_id == end_group and (
            len(window) < 3 or object_id <= window[2])

    def excludes_end(self, group_id: int, object_id: int) -> bool:
        """True when a d20 filter ends inside this group, before
        `object_id`."""
        window = self.window
        return (not isinstance(window, str) and len(window) > 2
                and group_id == window[1] and object_id > window[2])

    def past_end(self, group_id: int) -> bool:
        """True once production is past the filter's End Group."""
        window = self.window
        return isinstance(window, str) or (
            window[1] is not None and group_id > window[1])

    def __repr__(self):
        return (f"_Subscription(alias={self.track_alias}, "
                f"state={self.state.name}, forward={int(self.forward)})")


class PublishedTrack(Track):
    """Publisher-side track — announces namespace/track and generates data.

    Two ways to make content. Override produce() to number objects once
    into a delivery the track spreads across every peer: fan-out is then
    `add_session()` plus `publish(session=…)`, with nothing in produce()
    aware of it. Override generate() to write to one peer directly; the
    synthetic default does, and each peer gets its own run.

    Per-peer handshake state lives in `_Subscription`, one per peer.
    `track_alias`, `forward`, `state` and the rest address the first
    peer, which is the only one most tracks have.

    `track_properties` and `immutable_properties` ({type: int for even
    types, bytes for odd}) travel as the Track's Properties, the latter
    inside Immutable Properties (0x0B), in PUBLISH, SUBSCRIBE_OK and
    FETCH_OK, and in the TRACK_STATUS reply from d18. A type may appear
    in only one of them.

    `timestamps` sets the generated objects' timing properties: 'loc'
    (LOC TIMESTAMP 0x10, the default), 'frindell'
    (draft-frindell-moq-timestamp-00, see utils.timing.TimestampWriter)
    or 'both'. produce() tracks stamp their own objects.
    """

    # Stream mapping for produce() tracks.
    mapping: StreamMapping = StreamMapping.PER_GROUP

    def _withdraw_namespace(self, session) -> None:
        """Release the namespace at teardown so the relay cleans up.

        d16 sends PUBLISH_NAMESPACE_DONE; d18 resets the announce's
        request stream instead. publish_namespace_done() picks the right
        one for the negotiated draft.
        """
        try:
            session.publish_namespace_done(namespace=self.namespace)
        except Exception:
            logger.debug("TRACK: namespace withdraw failed at teardown",
                         exc_info=True)

    def __init__(self, session, namespace: str, trackname: str = 'track',
                 object_size: int = 1024, group_size: int = 60,
                 num_subgroups: int = 1, rate: float = 0,
                 priority: int = 128,
                 auth_token: Optional[bytes] = None,
                 forwarding: ForwardingPreference =
                     ForwardingPreference.SUBGROUP,
                 fetch_history_bytes: int = 0,
                 immutable_properties: Optional[
                     Dict[int, Union[int, bytes]]] = None,
                 track_properties: Optional[
                     Dict[int, Union[int, bytes]]] = None,
                 timestamps: str = 'loc',
                 stream_scheduling: Optional[str] = None,
                 lane_bytes: int = PUBLISHER_LANE_BYTES):
        # Before super(): Track.__init__ assigns track_alias/request_id/
        # state, which are properties over this list.
        self._subs = [_Subscription(session)]
        super().__init__(session, namespace, trackname,
                         object_size, group_size, num_subgroups, rate)
        self.forwarding = forwarding
        self.priority = priority
        # Transport band for this track's data streams; None derives it
        # from `priority` and `stream_scheduling` (None: the session's).
        self.stream_priority = None
        if stream_scheduling not in (None, *SCHEDULING):
            raise ValueError(f"stream_scheduling {stream_scheduling!r}")
        self.stream_scheduling = stream_scheduling
        # Bytes each peer's send lane holds before it sheds groups.
        self.lane_bytes = lane_bytes
        # Log each group's first object per peer (delivery.HeadTrace) for
        # produce() tracks; set before the first peer.
        self.trace_heads = False
        self.auth_token = auth_token
        self.immutable_properties = _checked_immutable(immutable_properties)
        self.track_properties = _checked_immutable(track_properties,
                                                   "Track Properties")
        if timestamps not in ('loc', 'frindell', 'both'):
            raise ValueError(f"timestamps {timestamps!r}")
        self.timestamps = timestamps
        # Anchored on first use: the first reply or production start.
        self._ts_writer: Optional[TimestampWriter] = None
        both = set(self.track_properties or ()) & set(
            self.immutable_properties or ())
        if both:
            raise ValueError(
                "properties in both Track Properties and Immutable "
                "Properties: " + ", ".join(f"0x{t:x}" for t in sorted(both)))
        self._subscriber_event = asyncio.Event()
        # (group_id, object_id) max over all objects sent; None until
        # the first object exists. Drives ContentExists/Largest Location
        # in SUBSCRIBE_OK. A property of the content, so track-level.
        self._largest = None
        # Recent objects for FETCH, kept only when `fetch_history_bytes`
        # is set; None refuses FETCH as NOT_SUPPORTED.
        self._history = (ObjectHistory(fetch_history_bytes)
                         if fetch_history_bytes > 0 else None)
        # Payload pattern built by generate(); set means production has
        # started, so a subscriber arriving after an idle period restarts
        # the producers instead of re-entering generate().
        self._pad = None
        # produce() tracks: the shared delivery and the one production run.
        self._out: Optional[FanoutDelivery] = None
        self._production: Optional[asyncio.Future] = None
        # end() stopped production: it ends with End of Track.
        self._ending = False
        # The error that ended production, if one did.
        self.error: Optional[Exception] = None
        # Aggregate stats across all subgroup streams; subgroup 0 reports.
        self._iv_objects = 0
        self._iv_bytes = 0
        self._iv_groups = 0
        self._total_sent = 0
        self._total_bytes = 0
        self._total_groups = 0
        # Tick counter gating the sub-precision-floor yield in the paced
        # producer loop. Shared across this track's subgroup tasks;
        # VideoTrack inherits via super().__init__. Bounded to 16 bits to
        # avoid CPython bigint promotion in long-running processes.
        self._yield_tick = 0

    # -- per-peer state -----------------------------------------------
    # Plain attributes address the first subscription.

    @property
    def subscriptions(self) -> list:
        return self._subs

    def _sub_for(self, session) -> "_Subscription":
        """The subscription a session's message belongs to; a track with
        one peer answers with it whatever the session."""
        for sub in self._subs:
            if sub.session is session:
                return sub
        return self._subs[0]

    def _sub_at(self, session, track_alias: int) -> "_Subscription":
        """The subscription a session holds under `track_alias`."""
        for sub in self._subs:
            if sub.session is session and sub.track_alias == track_alias:
                return sub
        return self._sub_for(session)

    def _sub_of(self, session, request_id) -> "_Subscription":
        """The subscription request `request_id` is bound to."""
        entry = (getattr(session, '_requests', None) or {}).get(request_id)
        sub = getattr(entry, 'sub', None)
        if sub is not None and entry.track is self:
            return sub
        return self._sub_for(session)

    def _sub_for_subscribe(self, session) -> "_Subscription":
        """The subscription a peer's SUBSCRIBE takes. From d20 one
        serving another request is left alone: an idle one on the
        session, or a new one, takes it (§3.1)."""
        sub = self._sub_for(session)
        if session._profile.param_table < 20:
            return sub
        if sub.subscribers or sub.generating:
            sub = next((s for s in self._subs if s.session is session
                        and not s.subscribers and not s.generating),
                       None) or self._new_sub(session, sub.done)
        # PUBLISH_DONE counts this subscription's streams only.
        sub.stream_count = sub.fill_streams = 0
        return sub

    def _new_sub(self, session, done: bool) -> "_Subscription":
        sub = self.add_session(session)
        sub.done = done
        return sub

    def add_session(self, session) -> "_Subscription":
        """Serve another peer from this track. The caller drives its
        handshake with publish(session=…); objects reach every peer."""
        sub = _Subscription(session)
        self._subs.append(sub)
        return sub

    @property
    def demand(self) -> tuple:
        """(peers currently producing, peers)."""
        producing = sum(1 for s in self._subs
                        if s.state == TrackState.SUBSCRIBED and s.generating)
        return producing, len(self._subs)

    def drop_session(self, session) -> None:
        """Forget a peer whose session is gone. The last one stays: the
        track's own state has to live somewhere."""
        if self._out is not None:
            self._out.drop_session(session)
        for s in self._subs:
            if s.session is session:
                self._hold_priority(s, release=True)
        if len(self._subs) > 1:
            self._subs = [s for s in self._subs if s.session is not session]

    def _unlink(self) -> None:
        """Stop the lanes and break the references between the track, its
        fanout, lanes and deliveries, which form cycles: for a track whose
        session is gone, so it is freed without a GC pass."""
        for sub in self._subs:
            sub.delivery = None
        out, self._out = self._out, None
        if out is None:
            return
        out.on_write = out.on_sent = None
        lanes, out.lanes = out.lanes, []
        for lane in lanes:
            lane.stop()
            lane.on_sent = lane.on_fatal = lane.on_deadline = None
            lane.writer.lane = None

    @property
    def producing(self) -> bool:
        """True while some peer takes objects: subscribed, Forward State
        1, not idle. A produce() source can skip work while it is False."""
        return any(s.forward and s.generating for s in self._subs)

    @property
    def shed(self) -> Dict[int, int]:
        """Objects a peer was not sent because it fell behind, keyed by
        its index in `subscriptions`. Empty while every peer keeps up."""
        if self._out is None:
            return {}
        index = {id(s.delivery): i for i, s in enumerate(self._subs)}
        return {index.get(id(lane.writer), -1): lane.shed
                for lane in self._out.lanes if lane.shed}

    # -- produce() tracks ----------------------------------------------

    async def produce(self, out) -> None:
        """Override to write the track's objects to `out` with
        `out.write(group_id, object_id, payload, extensions=…,
        group_start=…, end_of_group=…, subgroup_start=…)`. Called once
        however many peers there are. `group_start` opens a group;
        `end_of_group` makes the object its group's last: a PER_GROUP
        track ends the group's stream with it, a DATAGRAM track sets its
        END_OF_GROUP bit. On a PER_GROUP track `subgroup_start` opens a
        new subgroup on its own stream, its Subgroup ID the object's.
        `extensions` may be a callable taking the peer's session, for
        properties whose encoding depends on the peer."""
        raise NotImplementedError

    def _produces(self) -> bool:
        return type(self).produce is not PublishedTrack.produce

    def _scheduling(self, session) -> str:
        """Stream scheduling on `session`: the track's, else the session's;
        "chain" runs as "fifo" where the transport has no chains."""
        sched = self.stream_scheduling or getattr(
            session, 'stream_scheduling', "fifo")
        if sched == "chain" and not getattr(session, 'stream_chains', False):
            return "fifo"
        return sched

    def _stream_band(self, session, priority: Optional[int] = None,
                     sub=None, subscriber_priority: Optional[int] = None,
                     fetch: bool = False) -> int:
        """Transport band for this track's data streams on `session`, under
        the peer's subscriber priority (§5.1.2) or `subscriber_priority`;
        with `fetch`, for a FETCH, below every live one."""
        if self.stream_priority is not None:
            if fetch:
                return min(self.stream_priority + 2, STREAM_BAND_PADDING - 1)
            return self.stream_priority
        pub = self.priority if priority is None else priority
        table = getattr(session, 'band_table', None)
        if table is None:
            return to_stream_priority(pub,
                                      discipline=self._scheduling(session))
        if subscriber_priority is None:
            subscriber_priority = (self._sub_for(session) if sub is None
                                   else sub).priority
        disc = self._scheduling(session)
        if fetch:
            return table(subscriber_priority, disc, fetch=True)[pub]
        return table(subscriber_priority, disc)[pub]

    def _set_priority(self, sub, request_id: int,
                      priority: Optional[int]) -> None:
        """Record a request's SUBSCRIBER_PRIORITY; omitted keeps what the
        request had, 128 at first (§9.20.7)."""
        if priority is None:
            priority = sub.priorities.get(request_id, 128)
        sub.priorities[request_id] = priority
        self._hold_priority(sub)
        if sub.filling:
            sub.filling.reband(sub.priority)

    def _hold_priority(self, sub, release: bool = False) -> None:
        """Tell the peer's session the subscriber priority it sends
        under, or that it sends nothing (`release`)."""
        if release:
            sub.filling.part()
        hold = getattr(sub.session, 'hold_subscriber_priority', None)
        if hold is not None:
            hold(sub, None if release else sub.priority,
                 partial(self._reband, sub))

    def _reband(self, sub) -> None:
        """Move the peer's streams to the bands its subscriber priority
        maps to now; a stream already open moves too (§5.1.1), a fill's
        too."""
        if self.stream_priority is not None:
            return
        session = sub.session
        d = sub.delivery
        if d is not None:
            d.set_stream_priority(self._stream_band(session, d.priority, sub))
        for sender in sub.senders:
            sender.band = self._stream_band(session, sender.priority, sub)
            if sender.stream_id is not None:
                session.set_stream_priority(sender.stream_id, sender.band)
        if sub.filling:
            sub.filling.reband(sub.priority)

    def _chain(self, session, track_alias: int) -> Optional[int]:
        """Transport stream chain of this track's streams to `session`
        under "chain" scheduling, else None."""
        if (self.stream_priority is None
                and self._scheduling(session) == "chain"):
            return track_alias + 1
        return None

    def _default_order(self) -> int:
        """Its default group order, from its Track Properties (§10.5)."""
        return default_group_order(self.track_properties)

    def group_order_of(self, sub) -> int:
        """The group order in effect for the peer subscription `sub`: its
        request's, else the track's default."""
        return sub.group_order or self._default_order()

    def _fill_place(self, session, sub, order: int, start, end, largest,
                    prio: Optional[int] = None, holder=None,
                    fetch: bool = True) -> Optional[FillPlace]:
        """`sub`'s FillPlace for a joining FETCH (`fetch`) or a fill at
        subscriber priority `prio`, held as `holder` (FillStreams.place)."""
        return sub.filling.place(
            self._chain(session, sub.track_alias) or 0, sub.priority, order,
            sub.group_order, start, end, largest,
            partial(self._stream_band, session, sub=sub),
            lambda p: self._stream_band(session, subscriber_priority=p,
                                        fetch=fetch),
            prio=prio, holder=holder, fetch=fetch,
            default_order=self._default_order())

    def _add_delivery(self, sub) -> None:
        """Give a peer its delivery of the object sequence under its
        current alias, replacing any it had. It joins at the next group
        boundary."""
        if self._out is None:
            self._out = FanoutDelivery(max_bytes=self.lane_bytes)
            self._out.name = self.fqtn
            self._out.on_write = self._on_produced
            self._out.on_sent = self._on_sent
            if self.trace_heads:
                self._out.head_trace = HeadTrace(self.trackname)
        if sub.delivery is not None:
            self._out.drop(sub.delivery)
        self._hold_priority(sub)
        sub.delivery = SubgroupDelivery(sub.session, sub.track_alias,
                                        priority=self.priority,
                                        mapping=self.mapping,
                                        stream_priority=self._stream_band(
                                            sub.session, sub=sub),
                                        chain=self._chain(sub.session,
                                                          sub.track_alias))
        sub._filter()
        sub.delivery.excludes_end = sub.excludes_end
        sub.delivery.subgroup_timeout = self._subgroup_deadline(sub)
        self._out.add(sub.delivery,
                      gate=bool(sub.forward and sub.generating),
                      deadline=self._delivery_deadline(sub))

    def _lane_stopped(self, sub) -> bool:
        """True when production runs but this peer's lane task has ended."""
        if (self._out is None or sub.delivery is None
                or self._production is None or self._production.done()):
            return False
        lane = next((ln for ln in self._out.lanes
                     if ln.writer is sub.delivery), None)
        return lane is None or lane.task.done()

    # Track Property delivery timeouts in ms (§8, §12.1-12.2); 0 sets none.
    _object_delivery_timeout: int = 0
    _subgroup_delivery_timeout: int = 0

    @property
    def object_delivery_timeout(self) -> int:
        return self._object_delivery_timeout

    @object_delivery_timeout.setter
    def object_delivery_timeout(self, value: int) -> None:
        self._object_delivery_timeout = value
        for sub in getattr(self, "_subs", ()):
            self._sync_deadline(sub)

    @property
    def subgroup_delivery_timeout(self) -> int:
        return self._subgroup_delivery_timeout

    @subgroup_delivery_timeout.setter
    def subgroup_delivery_timeout(self, value: int) -> None:
        self._subgroup_delivery_timeout = value
        for sub in getattr(self, "_subs", ()):
            self._sync_deadline(sub)

    def _sync_deadline(self, sub) -> None:
        """Hand the peer's delivery and send lane its delivery timeouts."""
        if sub.delivery is not None:
            sub.delivery.subgroup_timeout = self._subgroup_deadline(sub)
        lane = getattr(sub.delivery, "lane", None)
        if lane is not None:
            lane.deadline = self._delivery_deadline(sub)

    def _take_timeouts(self, sub, params, prof) -> None:
        sub.take_timeouts(params, prof)
        self._sync_deadline(sub)

    def _delivery_deadline(self, sub) -> Optional[float]:
        """A peer's object delivery timeout in seconds, None for none:
        per kind the smaller non-zero of the track's and the
        subscriber's; datagrams take the smaller of both kinds."""
        timeout = _min_nonzero(self.object_delivery_timeout,
                               sub.object_timeout)
        if self.mapping is StreamMapping.DATAGRAM:
            timeout = _min_nonzero(timeout, _min_nonzero(
                self.subgroup_delivery_timeout, sub.subgroup_timeout))
        return timeout / 1000 if timeout else None

    def _subgroup_deadline(self, sub) -> Optional[float]:
        """A peer's SUBGROUP_DELIVERY_TIMEOUT in seconds on streams, None
        for none: the smaller non-zero of the track's and the
        subscriber's."""
        if self.mapping is StreamMapping.DATAGRAM:
            return None
        timeout = _min_nonzero(self.subgroup_delivery_timeout,
                               sub.subgroup_timeout)
        return timeout / 1000 if timeout else None

    def _ensure_production(self) -> asyncio.Future:
        if self._production is None:
            self._production = asyncio.ensure_future(self._run_production())
            self._production.add_done_callback(_drop_cancelled)
        return self._production

    async def _run_production(self) -> None:
        """Run produce() once, flush every peer and mark the end of the
        track, then send each peer that was served its PUBLISH_DONE. A
        datagram over the path limit ends the track: PUBLISH_DONE
        INTERNAL_ERROR, the error kept in `error`."""
        out = self._out
        status, reason = SubscribeDoneCode.TRACK_ENDED, None
        try:
            await self.produce(out)
        except asyncio.CancelledError:
            if not self._ending:
                out.abort()
                raise
            asyncio.current_task().uncancel()
            out.end_track(self._largest)
            await out.close()
        except DatagramTooLarge as e:
            out.abort()
            self.error = e
            status, reason = SubscribeDoneCode.INTERNAL_ERROR, str(e)
        else:
            out.end_track(self._largest)
            await out.close()
        finally:
            for sub in list(self._subs):
                if sub.delivery is not None and not sub.done:
                    self._send_publish_done(sub.session, status,
                                            reason=reason, sub=sub)
                    self._hold_priority(sub, release=True)
            self._unwire()

    def _unwire(self) -> None:
        """Production is over: drop the callbacks and back references
        that make the track, its fanout, lanes and deliveries a cycle, so
        it is freed without a GC pass. Deliveries keep their lanes and
        counts."""
        out = self._out
        if out is not None:
            out.on_write = out.on_sent = None
            lanes, out.lanes = out.lanes, []
            for lane in lanes:
                lane.release()
        for sub in self._subs:
            d = sub.delivery
            if d is not None:
                d.passes = d.excludes_end = None

    @property
    def track_alias(self) -> int:
        return self._subs[0].track_alias

    @track_alias.setter
    def track_alias(self, value: int) -> None:
        self._subs[0].track_alias = value

    @property
    def request_id(self) -> Optional[int]:
        return self._subs[0].request_id

    @request_id.setter
    def request_id(self, value: Optional[int]) -> None:
        self._subs[0].request_id = value

    @property
    def state(self) -> TrackState:
        return self._subs[0].state

    @state.setter
    def state(self, value: TrackState) -> None:
        self._subs[0].state = value

    @property
    def forward(self) -> bool:
        return self._subs[0].forward

    @forward.setter
    def forward(self, value) -> None:
        self._subs[0].forward = value

    @property
    def _done(self) -> bool:
        return self._subs[0].done

    @_done.setter
    def _done(self, value: bool) -> None:
        for sub in self._subs:
            sub.done = value

    @property
    def _generating(self) -> bool:
        return self._subs[0].generating

    @_generating.setter
    def _generating(self, value: bool) -> None:
        self._subs[0].generating = value

    @property
    def _stream_count(self) -> int:
        return self._subs[0].stream_count

    @_stream_count.setter
    def _stream_count(self, value: int) -> None:
        self._subs[0].stream_count = value

    @property
    def _subscribers(self) -> set:
        return self._subs[0].subscribers

    @_subscribers.setter
    def _subscribers(self, value: set) -> None:
        self._subs[0].subscribers = value

    @property
    def _subscribe_request_id(self):
        return self._subs[0].subscribe_request_id

    @_subscribe_request_id.setter
    def _subscribe_request_id(self, value) -> None:
        self._subs[0].subscribe_request_id = value

    def _note_largest(self, group_id: int, object_id: int) -> None:
        """Track Largest Location as a max — group arrival/send order
        is not guaranteed monotonic (§2.3.1)."""
        if self._largest is None or (group_id, object_id) > self._largest:
            self._largest = (group_id, object_id)

    def _payload_tail(self) -> bytes:
        """What follows f"{group}.{obj}" in a generated object: ".{size}|"
        then the counting pattern (aiomoqt.utils.payload). Every byte
        follows from the object's location, so PayloadCheck, or a
        decrypted pcap, shows swapped, shifted or truncated objects."""
        return f".{self.object_size}|".encode() + counted(self.object_size)

    def prefill(self, groups: int) -> None:
        """Record `groups` groups of the default generator's objects as
        already published — in the FETCH history and the Largest Location,
        as for a track live for a while. Production continues from the
        next group."""
        if self._history is None:
            raise ValueError("prefill() needs a FETCH history")
        pad = self._payload_tail()
        first = 0 if self._largest is None else self._largest[0] + 1
        datagram = self.forwarding == ForwardingPreference.DATAGRAM
        extensions = {LOC_TIMESTAMP: int(time.time() * 1_000_000)}
        for group_id in range(first, first + groups):
            for object_id in range(self.group_size):
                payload = (f"{group_id}.{object_id}".encode()
                           + pad)[:self.object_size]
                self._remember(
                    group_id, object_id, payload,
                    subgroup_id=(None if datagram
                                 else object_id % self.num_subgroups),
                    extensions=extensions)

    def _remember(self, group_id: int, object_id: int, payload: bytes,
                  subgroup_id: Optional[int] = 0, extensions=None,
                  charge: Optional[int] = None) -> None:
        """One object published: Largest Location and the FETCH history.
        `subgroup_id` None marks a datagram; `charge` is
        properties_charge(extensions), when known."""
        self._note_largest(group_id, object_id)
        if self._history is not None:
            self._history.add(group_id, object_id, payload, subgroup_id,
                              extensions, self.priority, charge)

    def _on_produced(self, group_id: int, object_id: int, payload: bytes,
                     extensions, subgroup_id: int = 0) -> None:
        """FanoutDelivery.on_write: a produce() object, numbered once."""
        loc = (group_id, object_id)
        largest = self._largest
        if largest is None or loc > largest:
            self._largest = loc
        if self._history is None:
            return
        mapping = self.mapping
        if mapping is StreamMapping.DATAGRAM:
            subgroup_id = None
        elif mapping is StreamMapping.PER_OBJECT:
            subgroup_id = object_id
        self._history.add(group_id, object_id, payload, subgroup_id,
                          extensions, self.priority)

    def _on_sent(self, group_id: int, object_id: int) -> None:
        """FanoutDelivery.on_sent: a produce() object reached one peer's
        stream or datagram. A hook for subclasses."""

    def _track_properties(self, session) -> Optional[Dict[int, bytes]]:
        """The Track Properties this track's replies carry on `session`."""
        props = dict(self.track_properties or ())
        props.update(self._timing_properties(session._profile.vi64))
        if self.object_delivery_timeout:
            props[ParamType.DELIVERY_TIMEOUT] = self.object_delivery_timeout
        if self.subgroup_delivery_timeout and session._profile.vi64:
            props[SUBGROUP_DELIVERY_TIMEOUT] = self.subgroup_delivery_timeout
        if self.immutable_properties:
            buf = Buffer(capacity=BUF_SIZE, vi64=session._profile.vi64)
            MOQTMessage._extensions_encode(buf, self.immutable_properties,
                                           with_length=False)
            props[MOQTMessage.IMMUTABLE_PROPERTIES] = buf.data_slice(
                0, buf.tell())
        return props or None

    def _timing_properties(self, vi64: bool) -> Dict[int, Any]:
        """Track Properties of the generated objects' timestamps."""
        if self.timestamps == 'loc':
            return {}
        return self._timestamp_writer().track_properties(vi64)

    def _timestamp_writer(self) -> TimestampWriter:
        w = self._ts_writer
        if w is None:
            first = 0 if self._largest is None else self._largest[0] + 1
            w = self._ts_writer = TimestampWriter(
                self.timestamps, self.rate, self.group_size, first,
                int(time.time() * 1_000_000))
        return w

    def _stamper(self, session) -> Optional[Callable]:
        """Per-object properties for generated objects; None stamps LOC
        TIMESTAMP inline."""
        if self.timestamps == 'loc':
            return None
        return self._timestamp_writer().stamp

    async def _await_schedule(self, group_id: int, object_id: int) -> None:
        """Hold a paced frindell producer until its first object is due,
        so on-schedule objects carry no correction."""
        if self.timestamps == 'loc' or self.rate <= 0:
            return
        due = self._timestamp_writer().scheduled_us(group_id, object_id)
        if due is not None:
            lead = due / 1e6 - time.time()
            if lead > 0:
                await asyncio.sleep(lead)

    def attach(self, session=None) -> None:
        """Serve this track on a session without announcing it:
        SUBSCRIBEs for its full name, and replies and updates for its
        requests, reach the track. Sends nothing; publish() attaches
        first."""
        (self.session if session is None else session)._attach_track(self)

    async def publish(self, announce_namespace: bool = False,
                      publish_track: bool = True,
                      forward: int = 0, session=None):
        """Announce this publisher to the relay.

        Three valid combinations (Alan: a publisher picks one flow):

          announce_namespace=False, publish_track=True  (default, Flow B):
            Send bare PUBLISH — relay caches the track, subscribers
            can SUBSCRIBE directly or discover via SUBSCRIBE_NAMESPACE.

          announce_namespace=True, publish_track=False  (Flow A):
            Send PUB_NS only — publisher is the authority for the
            namespace; relay routes unknown SUBSCRIBEs to this publisher.

          announce_namespace=True, publish_track=True  (hybrid):
            Rare; some relays want both.

        Args:
          forward: initial Forward State in PUBLISH (§9.13). 0 (default):
            generation waits for PUBLISH_OK, SUBSCRIBE or an update
            carrying forward=1. 1: objects start immediately after
            PUBLISH, before PUBLISH_OK; the peer's PUBLISH_OK or a later
            update may set forward=0, which pauses emission.

        A track the peer already subscribes to on this session sends no
        PUBLISH: that subscription serves it (§5.1).
        """
        if not (announce_namespace or publish_track):
            raise ValueError(
                "publish(): need at least one of "
                "announce_namespace or publish_track")

        sub = self._subs[0] if session is None else self._sub_for(session)
        sess = sub.session

        if self.forwarding == ForwardingPreference.DATAGRAM:
            self._check_datagram_fit()

        # Before any announcement: a SUBSCRIBE may overtake its reply.
        self.attach(sess)

        if announce_namespace:
            await sess.publish_namespace(
                namespace=self.namespace,
                parameters=({ParamType.AUTH_TOKEN: self.auth_token}
                            if self.auth_token else {}),
                wait_response=True,
            )
            sub.state = TrackState.ANNOUNCED
            logger.info(f"TRACK: announced namespace '{self.namespace}'")

        if publish_track and (sub.subscribe_request_id in sub.subscribers
                              or sess._peer_subscribed(self)):
            # §5.1: one publisher-role subscription per track; the peer's
            # SUBSCRIBE already serves it.
            logger.info(f"TRACK: {self._log_name} already subscribed by the "
                        f"peer, no PUBLISH")
            publish_track = False

        if publish_track and sess._publishing(
                sess._track_key(self.namespace, self.trackname)):
            # One PUBLISH per track per session, here or from SUBSCRIBE_TRACKS.
            logger.info(f"TRACK: {self._log_name} already PUBLISHed on this "
                        f"session")
            publish_track = False

        if publish_track:
            pub_msg = sess.publish(
                namespace=self.namespace,
                track_name=self.trackname,
                forward=forward,
                largest=self._largest,
                track_properties=self._track_properties(sess),
            )
            # From d20 a SUBSCRIBE_TRACKS the PUBLISH answers sets it.
            forward = pub_msg.forward
            sub.track_alias = pub_msg.track_alias
            sub.request_id = pub_msg.request_id
            # §5.1: the Largest Location PUBLISH carried is its Joining
            # Location.
            sub.joining[pub_msg.request_id] = self._largest
            sess._bind_request(pub_msg.request_id, self, sub,
                               alias=sub.track_alias)
            sub.forward = bool(forward)
            sub.state = TrackState.PUBLISHED
            sub.answer = sess._loop.create_future()
            sub.published_at, sub.answered_at = time.monotonic(), None
            logger.info(f"TRACK: published {self._log_name} "
                         f"alias={sub.track_alias} forward={forward}")
            if getattr(sess, 'negotiated_draft', 0) >= 18:
                # d18 answers PUBLISH with REQUEST_OK (0x07) on the
                # request's own stream — a universal reply type, so
                # correlate by request id, not the 0x1E type handler.
                # Registering before any await keeps it race-free.
                fut = sess._loop.create_future()
                sess._pending_requests[pub_msg.request_id] = fut
                sub.subscribers.add(pub_msg.request_id)
                sess.register_request_cancel_handler(
                    pub_msg.request_id,
                    lambda rid, s=sub: self._on_request_cancelled(rid, s))
                asyncio.create_task(
                    self._await_publish_reply(pub_msg.request_id, sub))
            # Optimistic mode: don't wait for PUBLISH_OK before generating.
            # The relay may RESET our streams or downshift to forward=0;
            # both are handled by existing reset / REQUEST_UPDATE paths.
            if forward:
                asyncio.create_task(
                    self._start_generating(sess, "OPTIMISTIC", sub=sub))

    def _check_datagram_fit(self) -> None:
        """Refuse datagram delivery that could never reach the wire —
        DATAGRAM frames cannot be fragmented, so an oversize object is
        a configuration error, not backpressure."""
        cap = self.session.datagram_max_payload()
        if cap == 0:
            raise ValueError(
                "datagram delivery unavailable on this session "
                "(peer did not negotiate QUIC datagrams)")
        if self.object_size + _DGRAM_HEADER_MARGIN > cap:
            raise ValueError(
                f"object_size={self.object_size} cannot fit one "
                f"datagram (payload ceiling {cap}B minus "
                f"{_DGRAM_HEADER_MARGIN}B header margin = "
                f"{cap - _DGRAM_HEADER_MARGIN}B max). DATAGRAM frames "
                f"cannot be fragmented — use subgroup delivery for "
                f"objects this large")

    async def _start_generating(self, session, trigger: str, sub=None):
        """Start data generation for one subscription if not already
        running; `sub` defaults to the session's first."""
        sub = self._sub_for(session) if sub is None else sub
        if sub.done:
            # Track has been declared done — refuse to restart. A relay
            # that sends a late REQUEST_UPDATE/SUBSCRIBE after our
            # PUBLISH_DONE would otherwise pull us into "publish after
            # publishDone".
            logger.info(f"TRACK: {trigger} after PUBLISH_DONE — ignored")
            return
        if sub.generating:
            if self._lane_stopped(sub):
                logger.warning(f"TRACK: {self._log_name} alias={sub.track_alias} "
                               f"lane had stopped; replaced on {trigger}")
                self._add_delivery(sub)
                return
            logger.info(f"TRACK: ignoring duplicate {trigger}")
            return
        logger.debug("TRACK: subscriber arrived via %s, alias=%s", trigger,
                     sub.track_alias)
        sub.state = TrackState.SUBSCRIBED
        self._subscriber_event.set()
        sub.generating = True
        if self._produces():
            self._add_delivery(sub)
            self._ensure_production()
            return
        if self._pad is not None:
            # Restart after an idle period: generate() is still parked on
            # session close, so only the producers need respawning, under
            # this subscriber's alias.
            self._spawn_producers(sub.session, sub.track_alias, self._pad)
            return
        await self.generate(sub.session, sub.track_alias)

    def _set_forward(self, sub, forward: Optional[int]) -> None:
        """Apply a peer-signalled Forward State; None leaves it unchanged."""
        if forward is None:
            return
        forward = bool(forward)
        if forward != sub.forward:
            logger.info(f"TRACK: forward state -> {int(forward)}")
        sub.forward = forward
        self._cut_streams(sub)

    def _resume_lane(self, sub) -> None:
        """Forward State back to 1: the peer's lane continues the open
        group at its next object when the history holds the group's head,
        for its joining FETCH or fill to serve; else it waits for the next
        group."""
        lane = getattr(sub.delivery, "lane", None)
        if lane is None or self._largest is None:
            return
        group_id = self._largest[0]
        history = self._history
        lane.resume(group_id, rejoin=history is not None
                    and history.first_held(group_id) == 0)

    def _cut_streams(self, sub) -> None:
        """Reset the streams whose next object the subscription no longer
        takes: a FIN would claim the rest of the group was delivered
        (§11.4.3)."""
        for sender in list(sub.senders):
            header = sender.header
            if not sub.passes(header.group_id, header.next_object_id):
                sender.reset()
        if not sub.forward and sub.delivery is not None:
            sub.delivery.cancel()

    async def _on_publish_ok(self, session, msg: PublishOk):
        """Relay accepted our PUBLISH. forward=1 starts generation if
        not already running (no-op if optimistic publish already kicked
        off the generator); forward=0 pauses object emission."""
        sub = self._sub_of(session, msg.request_id)
        logger.info(f"TRACK: PUBLISH_OK forward={msg.forward}")
        _answered(sub)
        if self._held_by_subscribe(sub, msg.request_id):
            return
        self._take_timeouts(sub, getattr(msg, 'parameters', None),
                            session._profile)
        self._set_priority(sub, msg.request_id, getattr(msg, 'priority', None))
        # An omitted FORWARD means 1 everywhere but REQUEST_UPDATE.
        self._set_forward(sub, 1 if msg.forward is None else msg.forward)
        sub.took()
        if sub.forward:
            await self._start_generating(session, "PUBLISH_OK", sub=sub)

    async def answered(self, session, timeout: float = 5.0) -> None:
        """Return once the peer on `session` has accepted this track's
        PUBLISH, or at once when none was sent there (a SUBSCRIBE serves
        the track, or it was not offered). Raise MOQTRequestError when the
        peer refused it, with `response` set, or gave no answer within
        `timeout`. A draft-16 refusal does not reach the track: it shows
        as no answer."""
        sub = next((s for s in self._subs if s.session is session), None)
        if sub is None or sub.answer is None:
            return
        try:
            error = await asyncio.wait_for(asyncio.shield(sub.answer),
                                           timeout)
        except asyncio.TimeoutError:
            raise MOQTRequestError(
                error_code=int(RequestErrorCode.TIMEOUT),
                reason="no answer to PUBLISH", retry_interval=0) from None
        if error is not None:
            # A copy: the one kept would take this frame's traceback.
            raise MOQTRequestError(error.error_code, error.reason,
                                   error.retry_interval, error.response)

    async def _await_publish_reply(self, request_id: int, sub=None):
        """d18: the PUBLISH acceptance arrives as a REQUEST_OK carrying
        the FORWARD (0x10) parameter."""
        sub = self._subs[0] if sub is None else sub
        try:
            reply = await sub.session._await_response(request_id)
        except MOQTRequestError as e:
            logger.info(f"TRACK: PUBLISH rejected: {e}")
            if e.response is not None:
                sub.session._unbind_request(request_id)
            # Its traceback holds this frame, and so the track.
            _answered(sub, e.with_traceback(None))
            return
        _answered(sub)
        if self._held_by_subscribe(sub, request_id):
            return
        forward = getattr(reply, 'forward', None)
        if forward is None:
            forward = (reply.parameters or {}).get(ParamType.FORWARD) \
                if hasattr(reply, 'parameters') else None
        # Omitted means 1 (§10.2.12); from d20 PUBLISH_OK carries no
        # FORWARD and the PUBLISH's own value stands.
        if forward is None and not sub.session._profile.publish_ok_expires_only:
            forward = 1
        # A REQUEST_UPDATE read with the reply runs first (this task
        # resumes a hop later) and is the newer Forward State.
        if sub.updated_request == request_id:
            forward = None
        logger.info(f"TRACK: PUBLISH_OK (REQUEST_OK) forward={forward}")
        params = getattr(reply, 'parameters', None)
        self._take_timeouts(sub, params, sub.session._profile)
        self._set_priority(sub, request_id, (params or {}).get(
            ParamType.SUBSCRIBER_PRIORITY))
        self._set_forward(sub, forward)
        sub.took()
        if sub.forward:
            await self._start_generating(sub.session, "PUBLISH_OK",
                                         sub=sub)

    @staticmethod
    def _held_by_subscribe(sub, request_id) -> bool:
        """True when a live SUBSCRIBE, not PUBLISH `request_id`, holds the
        peer's subscription; the PUBLISH reply then changes nothing."""
        held = (sub.subscribe_request_id in sub.subscribers
                and sub.subscribe_request_id != request_id)
        if held:
            logger.info(f"TRACK: reply to PUBLISH {request_id} ignored: "
                        f"SUBSCRIBE {sub.subscribe_request_id} holds the "
                        f"subscription")
        return held

    async def _on_request_update(self, session, msg: RequestUpdate):
        """REQUEST_UPDATE — subscriber changes forward state."""
        sub = self._sub_of(session, msg.existing_request_id)
        logger.info(f"TRACK: REQUEST_UPDATE {msg}")
        self._take_timeouts(sub, msg.parameters, session._profile)
        priority = (msg.parameters or {}).get(ParamType.SUBSCRIBER_PRIORITY)
        if priority is not None:
            self._set_priority(sub, msg.existing_request_id, priority)
        forward = (msg.parameters.get(ParamType.FORWARD)
                   if msg.parameters else None)
        raw_filter = (msg.parameters.get(ParamType.SUBSCRIPTION_FILTER)
                      if msg.parameters else None)
        if isinstance(raw_filter, LocationFilter):
            sub.location_filter = raw_filter
            if not isinstance(sub.window, str):
                sub.window = _location_window(raw_filter, self._largest)
            self._cut_streams(sub)
        elif raw_filter is not None:
            sub.window = _filter_window(
                *MOQTMessage._decode_filter(raw_filter, prof=session._profile),
                self._largest)
            self._cut_streams(sub)
        resumed = bool(forward) and not sub.forward
        if resumed:
            sub.joining[msg.existing_request_id] = self._largest
        if forward is not None:
            sub.updated_request = msg.existing_request_id
        # §10.9: exactly one REQUEST_OK or REQUEST_ERROR; LARGEST_OBJECT
        # once objects exist (§10.2.11).
        largest = self._largest
        params = ({} if largest is None
                  else _largest_object_param(session, largest))
        session._send_reply(msg.request_id,
                            RequestOk(request_id=msg.request_id,
                                      parameters=params))
        self._set_forward(sub, forward)
        self._start_fill(session, sub, msg, largest)
        if forward:
            await self._start_generating(session, "REQUEST_UPDATE",
                                         sub=sub)
            if resumed:
                self._resume_lane(sub)

    async def _on_subscribe(self, session, msg):
        """Relay forwarded a subscriber's SUBSCRIBE."""
        sub = self._sub_for_subscribe(session)
        # Report real content state: a subscriber that sees
        # ContentExists=0 rightly skips its joining FETCH (mlmsub does).
        reported = self._largest
        window = _subscription_window(msg, reported)
        # From d20 a filter is always valid (§5.1.2); before, an elapsed
        # End Group is refused.
        if (session._profile.publish_done_subscription_ended
                and window[1] is not None and reported is not None
                and reported[0] > window[1]):
            # §5.1.2: the whole End Group is already published.
            session.subscribe_error(msg.request_id,
                                    error_code=RequestErrorCode.INVALID_RANGE,
                                    reason="end group already published")
            return
        kw = {}
        if reported is not None:
            kw = dict(content_exists=1,
                      largest_group_id=reported[0],
                      largest_object_id=reported[1])
        ok = session.subscribe_ok(
            request_msg=msg, track_properties=self._track_properties(session),
            **kw)
        if sub.done:
            session.subscribe_done(msg.request_id,
                                   status_code=SubscribeDoneCode.TRACK_ENDED,
                                   reason="track ended")
            return
        session._bind_request(msg.request_id, self, sub,
                              alias=ok.track_alias)
        sub.track_alias = ok.track_alias
        sub.subscribe_request_id = msg.request_id
        sub.subscribers.add(msg.request_id)
        self._set_priority(sub, msg.request_id, getattr(msg, 'priority', None))
        # §3.3.2: the subscriber cancels by terminating the request
        # stream — stop generating when it does.
        session.register_request_cancel_handler(
            msg.request_id,
            lambda rid, s=sub: self._on_request_cancelled(rid, s))
        sub.window = window
        sub.location_filter = getattr(msg, 'location_filter', None)
        sub.group_order = getattr(msg, 'group_order', None)
        self._take_timeouts(sub, getattr(msg, 'parameters', None),
                            session._profile)
        forward = getattr(msg, 'forward', None)
        self._set_forward(sub, 1 if forward is None else forward)
        sub.took()
        self._start_fill(session, sub, msg, reported)
        if sub.forward:
            sub.joining[msg.request_id] = reported
            await self._start_generating(session, "SUBSCRIBE", sub=sub)

    def _start_fill(self, session, sub, msg, largest) -> None:
        """Serve the fill fetch stream a FILL_PARAMETERS asks for
        (d20 §5.1.3) from the object history, beside the subscription. A
        paused subscription or an empty fill range opens none."""
        fill = (msg.parameters or {}).get(D20ParamType.FILL_PARAMETERS)
        if (fill is None or not sub.forward
                or fill_range(fill, sub.location_filter, largest) is None):
            return
        sub.fill_streams += 1
        task = asyncio.ensure_future(
            self._serve_fill(session, sub, msg, largest))
        sub.fills.add(task)
        task.add_done_callback(sub.fills.discard)

    async def _serve_fill(self, session, sub, msg, largest) -> None:
        try:
            if self._history is None:
                # d20 §5.1.3: a fill that fails opens its stream and resets
                # it; the reset keeps the header so the subscriber sees it.
                stream_id = await session.open_uni_stream()
                header = FetchHeader(request_id=msg.request_id).serialize(
                    prof=session._profile).data
                session.stream_write(stream_id, header)
                session.stream_reset(stream_id, StreamResetCode.INTERNAL_ERROR,
                                     reliable_size=len(header))
                logger.info(f"TRACK: fill for request {msg.request_id} "
                            f"failed: no object history")
                return
            fill = msg.parameters[D20ParamType.FILL_PARAMETERS]
            rng = fill_range(fill, sub.location_filter, largest)
            order = int(fill.get(ParamType.GROUP_ORDER) or sub.group_order
                        or self._default_order())
            # §3.4: SUBSCRIBER_PRIORITY in FILL_PARAMETERS ranks it (rule 1).
            prio = fill.get(ParamType.SUBSCRIBER_PRIORITY)
            rid = msg.request_id
            holder = ('fill', id(self), rid)
            place = None if rng is None else self._fill_place(
                session, sub, order, *rng, largest, prio, holder,
                fetch=False)
            band = partial(self._stream_band, session, sub=sub)
            hold = None
            if place is None and rng is not None and prio is not None:
                band = partial(self._stream_band, session,
                               subscriber_priority=prio)
                hold = getattr(session, 'hold_subscriber_priority', None)
                if hold is not None:
                    hold(holder, prio,
                         partial(self._reband_fetch, session, rid, band))
            sub.filling.keep(rid, place)
            timeout = _min_nonzero(self.object_delivery_timeout,
                                   sub.object_timeout)
            try:
                await session.serve_fill(
                    msg, self._history, largest,
                    subscription_filter=sub.location_filter,
                    group_order=sub.group_order or self._default_order(),
                    stream_priority=band(), place=place,
                    delivery_timeout=timeout / 1000 if timeout else None)
            finally:
                if hold is not None:
                    hold(holder, None)
                if place is not None:
                    place.served()
        except asyncio.CancelledError:
            pass  # serve_fetch reset the stream
        except Exception:
            logger.warning(f"TRACK: fill for request {msg.request_id} "
                           f"failed", exc_info=True)

    async def _on_fetch_update(self, session, msg) -> None:
        """REQUEST_UPDATE for a FETCH being served: a priority change is
        accepted, though not applied; anything else fails, which ends
        the FETCH (§10.9.1)."""
        if set(msg.parameters or {}) <= {ParamType.SUBSCRIBER_PRIORITY,
                                         ParamType.AUTH_TOKEN}:
            session._send_reply(msg.request_id,
                                RequestOk(request_id=msg.request_id))
            return
        session._send_reply(msg.request_id, RequestError(
            request_id=msg.request_id,
            error_code=int(RequestErrorCode.NOT_SUPPORTED),
            retry_interval=0, reason="a FETCH takes only a priority update"))
        self._end_fetch(session, msg.existing_request_id)

    def _end_fetch(self, session, request_id: int) -> None:
        """End a FETCH being served: its data stream is reset and its
        request stream closed."""
        cancel = session._request_cancel_handlers.pop(request_id, None)
        if cancel is not None:
            cancel(request_id)
        sid = session._bidi_streams.get(request_id)
        if sid is not None:
            session.stream_fin(sid)

    async def _on_track_status(self, session, msg) -> None:
        """TRACK_STATUS (§10.14): the SUBSCRIBE_OK this track would send,
        as a REQUEST_OK that ends the request."""
        params = ({} if self._largest is None
                  else _largest_object_param(session, self._largest))
        session._send_reply(msg.request_id,
                            RequestOk(request_id=msg.request_id,
                                      parameters=params,
                                      track_properties=self._track_properties(
                                          session)), fin=True)

    def fetch_range(self, session, msg: Fetch
                    ) -> Tuple[Tuple[int, int], Tuple[int, int], Tuple[int, int]]:
        """The range a FETCH of this track is served, decided before any
        reply: (start, last, end), each (group, object). `start` and
        `last` bound the objects read from the history, inclusive; `end`
        is FETCH_OK's End Location as the last Object plus one on every
        draft (object 0, the whole group, at d16 and d18 only). An empty
        range (d16/d18 End equal to Start) is `end` == `start`, `last`
        before it: FETCH_OK and no objects. Raise FetchRefused to answer
        REQUEST_ERROR; any other exception answers INTERNAL_ERROR.

        Override to apply your own rules. `msg` carries the negotiated
        draft's fields (session.negotiated_draft); the default resolves
        it against the Largest Location, and a d16/d18 Joining FETCH
        against its subscription."""
        largest = self._largest
        if session._profile.fetch_location_filter:
            return self._fetch_range_d20(msg, largest)
        if _is_joining(msg.fetch_type):
            # §10.12.2: Forward State 1, against the Joining Location.
            sub = self._sub_of(session, msg.joining_request_id)
            anchor = sub.joining.get(msg.joining_request_id)
            if not sub.forward or anchor is None:
                raise FetchRefused(
                    RequestErrorCode.INVALID_RANGE,
                    "subscription has no Joining Location")
            if msg.fetch_type == FetchType.RELATIVE_JOINING:
                start = (max(0, anchor[0] - (msg.joining_start or 0)), 0)
            else:
                start = (msg.joining_start or 0, 0)
            return start, anchor, (anchor[0], anchor[1] + 1)
        start = (msg.start_group or 0, msg.start_object or 0)
        if largest is None or start > largest:
            raise FetchRefused(RequestErrorCode.INVALID_RANGE,
                               "no object at or after the start")
        end = (msg.end_group or 0, msg.end_object or 0)
        # End Location is the last object plus one; object 0 = whole group.
        last = (end[0], 1 << 62) if end[1] == 0 else (end[0], end[1] - 1)
        if end == start and end[1]:
            # §10.12.3: End may equal Start, a range of no objects.
            return start, last, end
        if last < start:
            raise FetchRefused(RequestErrorCode.INVALID_RANGE,
                               "end before start")
        if last >= largest:
            last, end = largest, (largest[0], largest[1] + 1)
        return start, last, end

    def _fetch_range_d20(self, msg, largest):
        """d20 FETCH: the LOCATION_FILTER range, End inclusive and at most
        Largest Object (d22 §3.2); a whole End Group ends at its last
        Object."""
        if largest is None:
            raise FetchRefused(RequestErrorCode.INVALID_RANGE,
                               "no object published")
        lf = msg.location_filter or LocationFilter.none()
        start, last = lf.resolve(largest, fetch=True)
        if start > largest:
            raise FetchRefused(RequestErrorCode.INVALID_RANGE,
                               "start after the Largest Object")
        if last < start:
            raise FetchRefused(RequestErrorCode.INVALID_RANGE,
                               "end before start")
        if last[1] == U64_MAX:
            held = self._history.last_object(last[0])
            last = max(start, (last[0], 0 if held is None else held))
        return start, last, (last[0], last[1] + 1)

    def _fetch_range(self, session, msg):
        # Subclasses may override this name instead.
        return self.fetch_range(session, msg)

    async def _on_fetch(self, session, msg) -> None:
        """FETCH (§10.12) answered from the object history."""
        rid = msg.request_id
        try:
            if self._history is None:
                raise FetchRefused(RequestErrorCode.NOT_SUPPORTED,
                                   "track keeps no object history")
            start, last, end = self._fetch_range(session, msg)
            empty = end == start and last < start
            if start > last and not empty:
                raise FetchRefused(RequestErrorCode.INVALID_RANGE,
                                   "start after the joining location")
            if session._profile.fetch_location_filter and not end[1]:
                raise ValueError(f"whole-group End Location {end} at "
                                 f"d{session.negotiated_draft}")
        except Exception as e:
            if not isinstance(e, FetchRefused):
                logger.warning(f"TRACK: FETCH {rid}: fetch_range() failed",
                               exc_info=True)
                e = FetchRefused(RequestErrorCode.INTERNAL_ERROR,
                                 "internal error")
            logger.info(f"TRACK: FETCH {rid} refused: {e.reason}")
            session.fetch_error(request_id=rid, error_code=e.code,
                                reason=e.reason)
            return
        order = (GroupOrder.DESCENDING
                 if msg.group_order == GroupOrder.DESCENDING
                 else GroupOrder.ASCENDING)
        timed_out = (session._profile.fetch_timed_out_range
                     and D20ParamType.FILL_TIMEOUT in (msg.parameters or {}))
        objects = [] if empty else self._history.fetch(
            start, last, session,
            descending=order == GroupOrder.DESCENDING,
            lost_marker=(FETCH_FLAGS_END_TIMED_OUT if timed_out
                         else FETCH_FLAGS_END_UNKNOWN))
        ended = self._done and last == self._largest
        session.fetch_ok(request_id=rid, end_of_track=int(ended),
                         largest_group_id=end[0], largest_object_id=end[1],
                         group_order=int(order),
                         track_extensions=self._track_properties(session))
        # §5.2: a cancelled FETCH resets its data stream.
        task = asyncio.current_task()
        session.register_request_cancel_handler(rid, lambda _: task.cancel())
        session._bind_fetch(rid, self)
        prio = getattr(msg, 'subscriber_priority', None)
        prio = 128 if prio is None else prio
        holder = ('fetch', id(self), rid)
        sub = place = None
        if _is_joining(msg.fetch_type):
            sub = self._sub_of(session, msg.joining_request_id)
            place = self._fill_place(session, sub, int(order), start, last,
                                     self._largest, prio, holder)
        hold = None
        if place is None:
            band = partial(self._stream_band, session,
                           subscriber_priority=prio, fetch=True)
            hold = getattr(session, 'hold_subscriber_priority', None)
            if hold is not None:
                hold(holder, prio,
                     partial(self._reband_fetch, session, rid, band),
                     fetch=True)
        else:
            # §5.1.2 rules 3 and 4, as a fill's: d18 leaves this order open.
            band = place.band
            sub.filling.keep(rid, place)
        try:
            await session.serve_fetch(rid, objects, group_order=int(order),
                                      stream_priority=band(), place=place)
        finally:
            if hold is not None:
                hold(holder, None)
            if place is not None:
                place.served()
            session._request_cancel_handlers.pop(rid, None)
            session._unbind_request(rid)
        logger.info(f"TRACK: FETCH {rid} served {len(objects)} object(s) "
                    f"{start}..{last}")

    @staticmethod
    def _reband_fetch(session, request_id: int, band: Callable) -> None:
        """Move a FETCH's open data stream to the band it maps to now."""
        sid = (getattr(session, '_served_fetch_streams', None)
               or {}).get(request_id)
        if sid is not None:
            session.set_stream_priority(sid, band())

    def _on_request_cancelled(self, request_id: int, sub=None) -> None:
        """A subscriber left (§3.3.2 request-stream termination, or an
        UNSUBSCRIBE before d18). Its peer stops producing once the last
        subscriber there goes, and restarts for the next one."""
        sub = self._subs[0] if sub is None else sub
        sub.subscribers.discard(request_id)
        if sub.priorities.pop(request_id, None) is not None:
            self._hold_priority(sub, release=not sub.priorities)
        # d22 §3.4.1: a cancelled subscription resets its fill streams.
        for task in list(sub.fills):
            task.cancel()
        if sub.subscribers:
            _log_left(sub.session, f"TRACK: subscriber {request_id} left, "
                                   f"{len(sub.subscribers)} still subscribed")
            return
        _log_left(sub.session, "TRACK: last subscriber left — idling")
        self._stop_producing(sub)

    def _stop_producing(self, sub=None) -> None:
        """Idle one subscription and cancel its producers; the rest are
        cancelled once none is producing. Per-task cancel paths RESET
        open subgroup streams. The track stays restartable."""
        sub = self._subs[0] if sub is None else sub
        sub.generating = False
        for t in list(sub.tasks):
            t.cancel()
        if any(s.generating for s in self._subs):
            return
        for t in list(self._tasks):
            t.cancel()
        self._tasks.clear()

    def _stream_opened(self, sub) -> None:
        sub.open_streams += 1

    def _stream_closed(self, sub) -> None:
        sub.open_streams -= 1
        self._finish_range(sub)

    def end(self) -> None:
        """End the track; nothing restarts production. A running
        produce() stops at an object boundary: each peer gets its queued
        objects and End of Track, then PUBLISH_DONE TRACK_ENDED.
        Otherwise each peer's open streams close, then its subscription
        gets PUBLISH_DONE TRACK_ENDED (§10.11)."""
        prod = self._production
        if prod is not None and not prod.done():
            self._ending = True
            prod.cancel()
            return
        for sub in list(self._subs):
            self._end_subscription(sub, SubscribeDoneCode.TRACK_ENDED)

    async def wait_done(self, timeout: float = 0.5) -> None:
        """Return once each peer's subscription has had its PUBLISH_DONE
        or never had a request, or `timeout` s on."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not all(
                s.done or s.request_id is None for s in self._subs):
            await asyncio.sleep(0.02)

    def _range_ended(self, sub) -> None:
        """Production passed the subscription's End Group. From d20 the
        subscription stays open (§5.1.2): only this peer's producers
        stop."""
        if not sub.session._profile.publish_done_subscription_ended:
            sub.generating = False
            return
        self._end_subscription(sub, SubscribeDoneCode.SUBSCRIPTION_ENDED)

    def _end_subscription(self, sub, status: int) -> None:
        """End one peer's subscription while the track goes on: it takes
        no more objects, and PUBLISH_DONE `status` follows once its
        streams have closed. At its End Group the last group closes in
        order; otherwise open streams are reset at once."""
        if isinstance(sub.window, str):
            return
        sub.window = _ENDED
        sub.end_status = status
        if status == SubscribeDoneCode.SUBSCRIPTION_ENDED:
            sub.generating = False
        else:
            if sub.delivery is not None:
                sub.delivery.cancel()
            self._stop_producing(sub)
        self._finish_range(sub)

    def _finish_range(self, sub) -> None:
        """PUBLISH_DONE after the last stream of an ended subscription
        closes (§5.1.1, §10.11)."""
        if sub.window != _ENDED or sub.open_streams > 0:
            return
        sub.window = _DONE
        self._send_publish_done(
            sub.session, sub.end_status,
            final=sub.end_status == SubscribeDoneCode.TRACK_ENDED, sub=sub)
        sub.subscribers.clear()
        sub.priorities.clear()
        self._hold_priority(sub, release=True)

    def _send_publish_done(self, session, status_code=0x2,
                           final: bool = True,
                           reason: Optional[str] = None, sub=None):
        """Send PUBLISH_DONE with stream count for clean shutdown.
        `final` False ends only the subscription: the track stays open
        to a later one. `sub` defaults to the session's first.

        Status codes: 0x0=INTERNAL_ERROR, 0x2=TRACK_ENDED,
        0x3=SUBSCRIPTION_ENDED, 0x4=GOING_AWAY
        """
        from .messages import SubscribeDone
        sub = self._sub_for(session) if sub is None else sub
        # A REQUEST_UPDATE flow has no SUBSCRIBE request_id, so fall back
        # to our own PUBLISH request_id. None means no request was
        # assigned; 0 is valid.
        req_id = sub.subscribe_request_id
        if req_id is None:
            req_id = sub.request_id
        sub.done_status = (req_id, status_code, reason)
        # Mark terminal regardless: we are ending the track, so refuse
        # any later restart even if there is no valid id to send on.
        if final:
            sub.done = True
        # Their cancel handlers hold the track; the peer need never cancel.
        cancels = getattr(session, '_request_cancel_handlers', None) or {}
        for rid in (*sub.subscribers, sub.request_id,
                    sub.subscribe_request_id):
            session._unbind_request(rid)
            cancels.pop(rid, None)
        if req_id is None:
            return
        # Streams this peer was actually sent, which is the delivery's
        # count when one carried the track.
        count = (sub.stream_count if sub.delivery is None
                 else sub.delivery.stream_count) + sub.fill_streams
        msg = SubscribeDone(
            request_id=req_id,
            status_code=status_code,
            stream_count=count,
            reason=reason or ("track ended" if final
                              else "subscription ended"),
        )
        (logger.debug if self._quiet else logger.info)(
            "TRACK: PUBLISH_DONE request_id=%s streams=%s", req_id, count)
        try:
            # d18 §10.11: PUBLISH_DONE rides the subscription's request
            # stream, FIN after; pre-d18 _send_reply routes to the
            # control stream.
            session._send_reply(req_id, msg, fin=True)
        except Exception:
            pass  # session may already be closing

    _stats_header_printed = False

    def _print_stats_header(self):
        """Print the column header for periodic stats. Deferred to first interval."""
        if self._stats_header_printed:
            return
        self._stats_header_printed = True
        self._do_print_stats_header()

    def _do_print_stats_header(self):
        # Publisher group counts are emitted, not observed: no loss and
        # no inference, so they stay meaningful for datagram delivery
        # too (unlike the receiver's, which can miss a fully-lost group).
        print(f"\n  {'Interval':<10}{'Grps':<8}{'GrpRate':<10}"
              f"{'Objs':<10}{'ObjRate':<10}{'Bitrate':<10}")
        print("  " + "─" * 58)

    async def generate(self, session, track_alias: int):
        """Serve one peer under `track_alias` until the track ends.

        A produce() track attaches the peer to its shared production.
        Otherwise this sends padded objects at the configured rate;
        `self.rate` is re-read on every iteration of the per-subgroup
        send loop, so callers (e.g. adaptive_bench's controller) can
        mutate `track.rate` in-place to change pacing live.
        """
        if self._produces():
            sub = self._sub_at(session, track_alias)
            sub.track_alias = track_alias
            sub.generating = True
            self._add_delivery(sub)
            await asyncio.shield(self._ensure_production())
            return

        pad = self._payload_tail()

        if self.forwarding == ForwardingPreference.DATAGRAM:
            self._check_datagram_fit()
            if self.num_subgroups > 1:
                logger.warning(
                    "TRACK: num_subgroups ignored for datagram delivery "
                    "(no streams to parallelize)")
        self._pad = pad
        self._spawn_producers(session, track_alias, pad)
        await session.async_closed()
        for sub in ([s for s in self._subs if s.session is session]
                    or [self._sub_for(session)]):
            if not sub.done:
                self._send_publish_done(session, sub=sub)
        self._withdraw_namespace(session)
        session._close_session()

    def _producer_sub(self, session, track_alias: int) -> "_Subscription":
        """The subscription a producer task serves, which the task joins
        so idling that subscription stops it."""
        sub = self._sub_at(session, track_alias)
        task = asyncio.current_task()
        if task is not None:
            sub.tasks.add(task)
            task.add_done_callback(sub.tasks.discard)
        return sub

    def _producer_done(self, task) -> None:
        # Retrieve the exception: a write racing the session close raises.
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.debug(f"TRACK: {self._log_name} producer ended: "
                         f"{task.exception()!r}")

    def _spawn_producers(self, session, track_alias: int,
                         pad: bytes) -> None:
        """Start one producer task per subgroup, or a single task for
        datagram delivery. Re-callable: a subscriber arriving after an
        idle period restarts production on the same track, numbering on
        from the Largest group so no Location is published twice."""
        first_group = 0 if self._largest is None else self._largest[0] + 1
        if self.timestamps != 'loc':
            first_group = self._timestamp_writer().next_group(
                int(time.time() * 1_000_000), first_group)
        if self.forwarding == ForwardingPreference.DATAGRAM:
            task = asyncio.create_task(
                self._generate_datagrams(
                    session=session, track_alias=track_alias, pad=pad,
                    first_group=first_group))
            task.add_done_callback(self._producer_done)
            self._tasks.add(task)
            return

        # Subgroups advance groups together; the slowest sets the pace.
        barrier = (asyncio.Barrier(self.num_subgroups)
                   if self.num_subgroups > 1 else None)
        for subgroup_id in range(self.num_subgroups):
            # §7: lower value = higher priority. Siblings ride one step
            # BELOW subgroup 0 (0 would be the highest priority there is).
            priority = (self.priority if subgroup_id == 0
                        else min(self.priority + 1, 255))
            task = asyncio.create_task(
                self._generate_subgroup(
                    session=session,
                    subgroup_id=subgroup_id,
                    track_alias=track_alias,
                    priority=priority,
                    pad=pad,
                    first_group=first_group,
                    barrier=barrier,
                )
            )
            task.add_done_callback(self._producer_done)
            self._tasks.add(task)

    async def _generate_datagrams(self, session, track_alias: int,
                                  pad: bytes, first_group: int = 0,
                                  report_interval: float = 5.0):
        """Generate the track as OBJECT_DATAGRAMs — one datagram per
        object, paced exactly like the subgroup path. Transport
        backpressure is the bounded per-connection record ring
        (dgram_write_drain parks when full); loss is expected and
        unrepaired by design."""
        start_time = time.monotonic()
        last_report = start_time
        next_frame_time = time.monotonic()
        group_id = first_group - 1
        cur_obj_id = self.group_size  # force group roll on first object
        prof = session._profile
        report = not self._quiet
        sub = self._producer_sub(session, track_alias)
        stamp = self._stamper(session)
        ts_charge = _LOC_TS_CHARGE if stamp is None else None

        try:
            await self._await_schedule(first_group, 0)
            next_frame_time = time.monotonic()
            while True:
                if cur_obj_id >= self.group_size:
                    group_id += 1
                    cur_obj_id = 0
                    trace = data_log.isEnabledFor(TRACE)
                    if sub.past_end(group_id):
                        self._range_ended(sub)
                        raise asyncio.CancelledError

                payload = (f"{group_id}.{cur_obj_id}".encode()
                           + pad)[:self.object_size]
                obj = ObjectDatagram(
                    track_alias=track_alias,
                    group_id=group_id,
                    object_id=cur_obj_id,
                    publisher_priority=self.priority,
                    extensions=(
                        {LOC_TIMESTAMP: int(time.time() * 1_000_000)}
                        if stamp is None else stamp(group_id, cur_obj_id)),
                    payload=payload,
                    end_of_group=(cur_obj_id == self.group_size - 1),
                )
                buf = obj.serialize(prof=prof)
                obj_bytes = buf.tell()
                self._remember(group_id, cur_obj_id, payload,
                               subgroup_id=None, extensions=obj.extensions,
                               charge=ts_charge)
                admitted = sub.passes(group_id, cur_obj_id)
                cur_obj_id += 1

                if session._close_err is not None:
                    raise asyncio.CancelledError
                if admitted:
                    await session.dgram_write_drain(buf)
                    if trace:
                        data_log.log(TRACE, f"MOQT send: object {group_id}."
                                            f"{cur_obj_id - 1} alias="
                                            f"{track_alias} {obj_bytes} bytes"
                                            f" (datagram)")
                    self._total_sent += 1
                    self._total_bytes += obj_bytes
                    self._iv_objects += 1
                    self._iv_bytes += obj_bytes
                elif self.rate <= 0:
                    await asyncio.sleep(0)

                now = time.monotonic()
                if report and now - last_report >= report_interval:
                    dt = now - last_report
                    elapsed = now - start_time
                    obj_s = self._iv_objects / dt
                    bps = (self._iv_bytes * 8) / dt
                    rate_s = fmt_rate(obj_s)
                    bps_s = fmt_bps(bps)
                    iv = f"{elapsed - dt:.0f}-{elapsed:.0f}s"
                    self._print_stats_header()
                    # Datagram delivery emits no groups: there is no
                    # stream to open or close, only a group_id field
                    # advancing every group_size objects. Reporting a
                    # count would invite comparison with the subgroup
                    # table, where it means stream turnover.
                    print(f"  {iv:<10}{'n/a':<8}"
                          f"{'n/a':<10}{self._total_sent:<10}"
                          f"{rate_s:<10}{bps_s:<10}")
                    self._iv_objects = 0
                    self._iv_bytes = 0
                    self._iv_groups = 0
                    last_report = now

                # Same absolute-deadline pacer as the subgroup path;
                # datagrams have a single sender so rate is undivided.
                current_rate = self.rate
                if current_rate > 0:
                    next_frame_time += 1.0 / current_rate
                    sleep_time = next_frame_time - time.monotonic()
                    if sleep_time > 0.0005:
                        await asyncio.sleep(sleep_time)
                    else:
                        self._yield_tick = (self._yield_tick + 1) & 0xFFFF
                        if self._yield_tick & (_PACED_YIELD_EVERY - 1) == 0:
                            await asyncio.sleep(0)
                else:
                    # Max-rate: dgram_write_drain only suspends when the
                    # record ring fills, so keep a periodic cooperative
                    # yield exactly like the paced fall-through.
                    self._yield_tick = (self._yield_tick + 1) & 0xFFFF
                    if self._yield_tick & (_PACED_YIELD_EVERY - 1) == 0:
                        await asyncio.sleep(0)

        except asyncio.CancelledError:
            dur = time.monotonic() - start_time
            logger.info(
                f"TRACK: datagram generation ended: {self._total_sent} "
                f"objects, {self._total_bytes} bytes in {dur:.1f}s")

    async def _generate_subgroup(self, session, subgroup_id: int,
                                  track_alias: int, priority: int,
                                  pad: bytes, first_group: int = 0,
                                  report_interval: float = 5.0,
                                  barrier: Optional[asyncio.Barrier] = None):
        """Generate a single subgroup stream."""
        start_time = time.monotonic()
        last_report = start_time
        next_frame_time = time.monotonic()
        group_id = first_group - 1

        # Only subgroup 0 prints stats (unless _quiet is set)
        report = (subgroup_id == 0
                  and not self._quiet)

        cur_obj_id = subgroup_id
        sub = self._producer_sub(session, track_alias)
        sender = _SubgroupSender(self, session, sub, track_alias,
                                 subgroup_id, priority)
        stamp = self._stamper(session)
        ts_charge = _LOC_TS_CHARGE if stamp is None else None

        local_sent = 0

        try:
            await self._await_schedule(first_group, subgroup_id)
            next_frame_time = time.monotonic()
            while True:
                if sender.header is None or cur_obj_id >= self.group_size:
                    if barrier is not None and group_id >= first_group:
                        await barrier.wait()
                    group_id += 1
                    # Only subgroup 0 counts so totals match the sub side.
                    if subgroup_id == 0:
                        self._total_groups += 1
                        self._iv_groups += 1
                    cur_obj_id = subgroup_id
                    if session._close_err:
                        raise asyncio.CancelledError
                    sender.new_group(group_id)
                    trace = data_log.isEnabledFor(TRACE)
                    if sub.past_end(group_id):
                        self._range_ended(sub)
                        raise asyncio.CancelledError

                payload = (f"{group_id}.{cur_obj_id}".encode()
                           + pad)[:self.object_size]

                extensions = (
                    {LOC_TIMESTAMP: int(time.time() * 1_000_000)}
                    if stamp is None else stamp(group_id, cur_obj_id))
                self._remember(group_id, cur_obj_id, payload, subgroup_id,
                               extensions, ts_charge)
                last = cur_obj_id + self.num_subgroups >= self.group_size
                data = sender.encode_open(cur_obj_id, payload, extensions)
                if data is None:
                    obj_bytes = await sender.send(cur_obj_id, payload,
                                                  extensions, last)
                else:
                    if session._close_err is not None:
                        raise asyncio.CancelledError
                    try:
                        end = sender.end_bytes() if last else None
                        if end is None:
                            await session.stream_write_drain(
                                sender.stream_id, data)
                        else:
                            await session.stream_write_drain(
                                sender.stream_id, data + end,
                                end_stream=True)
                            sender.closed()
                        obj_bytes = len(data)
                    except MOQTStreamStopped:
                        sender.stop()
                        obj_bytes = 0
                if trace and obj_bytes:
                    data_log.log(TRACE, f"MOQT send: object {group_id}."
                                        f"{cur_obj_id} alias={track_alias} "
                                        f"{obj_bytes} bytes")
                cur_obj_id += self.num_subgroups
                if obj_bytes:
                    local_sent += 1
                    self._total_sent += 1
                    self._total_bytes += obj_bytes
                    self._iv_objects += 1
                    self._iv_bytes += obj_bytes
                elif self.rate <= 0:
                    await asyncio.sleep(0)

                # Periodic stats — subgroup 0 reports the aggregate.
                now = time.monotonic()
                if report and now - last_report >= report_interval:
                    dt = now - last_report
                    elapsed = now - start_time
                    obj_s = self._iv_objects / dt
                    bps = (self._iv_bytes * 8) / dt
                    rate_s = fmt_rate(obj_s)
                    bps_s = fmt_bps(bps)
                    iv = f"{elapsed - dt:.0f}-{elapsed:.0f}s"
                    self._print_stats_header()
                    grp_s = fmt_rate(self._iv_groups / dt)
                    print(f"  {iv:<10}{self._total_groups:<8}"
                          f"{grp_s:<10}{self._total_sent:<10}"
                          f"{rate_s:<10}{bps_s:<10}")
                    self._iv_objects = 0
                    self._iv_bytes = 0
                    self._iv_groups = 0
                    last_report = now

                # Re-read rate each iteration so callers can mutate
                # self.rate in-place and have it take effect live.
                # self.rate is AGGREGATE across all subgroups; per-stream
                # cadence is rate / num_subgroups.
                current_rate = (self.rate / self.num_subgroups
                                if self.num_subgroups > 1 else self.rate)
                if current_rate > 0:
                    next_frame_time += 1.0 / current_rate
                    sleep_time = next_frame_time - time.monotonic()
                    # asyncio.sleep precision floor is ~50-200 µs on Linux/WSL2.
                    # Above floor: real sleep (itself a yield). Below floor:
                    # the 1-in-N sleep(0) IS the cooperative point — raw-QUIC
                    # stream_write_drain only suspends under backpressure, so
                    # the fast path has no other yield. Skipping yields
                    # entirely starves the loop at high P, triggering BBR cwin
                    # collapse from spurious RTT spikes. Aggregate yield rate
                    # is ~ track-rate / N independent of num_subgroups
                    # (current_rate already divides by it).
                    if sleep_time > 0.0005:
                        await asyncio.sleep(sleep_time)
                    else:
                        self._yield_tick = (self._yield_tick + 1) & 0xFFFF
                        if self._yield_tick & (_PACED_YIELD_EVERY - 1) == 0:
                            await asyncio.sleep(0)
                # No explicit yield in the r=0 path: stream_write_drain
                # handles pressure-based GIL release internally.

        except (asyncio.CancelledError, asyncio.BrokenBarrierError) as e:
            # Sender cancelled mid-subgroup → spec wants a RESET so the
            # subscriber sees a definitive end (not silent stall).
            sender.reset()
            dur = time.monotonic() - start_time
            if dur > 0 and report:
                bps = (self._total_bytes * 8) / dur
                obj_s = self._total_sent / dur
                print(f"\n  Sent: {self._total_sent:,} objects, "
                      f"{self._total_groups} groups, "
                      f"{fmt_rate(obj_s)}, "
                      f"{fmt_bps(bps)} ({dur:.1f}s)")
            logger.info(f"TRACK: subgroup {subgroup_id} "
                        f"sent {local_sent} objects")
            if isinstance(e, asyncio.CancelledError):
                raise
        finally:
            if barrier is not None:
                await barrier.abort()

    async def wait_for_subscribers(self, timeout: float = None):
        """Wait until at least one subscriber arrives."""
        if timeout:
            await asyncio.wait_for(
                self._subscriber_event.wait(), timeout=timeout)
        else:
            await self._subscriber_event.wait()

    async def wait_closed(self) -> None:
        """Wait for session to close."""
        await self.session.async_closed()
        self.state = TrackState.CLOSED


def _reported_largest(msg) -> Optional[tuple]:
    """(group, object) a SUBSCRIBE_OK or PUBLISH reports, else None."""
    if not getattr(msg, 'content_exists', 0):
        return None
    group = getattr(msg, 'largest_group_id', None)
    obj = getattr(msg, 'largest_object_id', None)
    return None if group is None or obj is None else (group, obj)


class SubscribedTrack(Track):
    """Subscriber-side track — discovers and subscribes to a published track.

    Handles namespace subscription, track discovery via PUBLISH messages,
    and data reception.

    Timing properties (draft-frindell-moq-timestamp-00) that break its
    rules make the track malformed: with `timestamp_errors='cancel'`
    (default) the subscription is cancelled (MOQT §12.1) and `malformed`
    says why; 'report' delivers everything and leaves the judgement to
    the consumer (`timing_error`, utils.timing).

    With `resubscribe` set, an async callable making a new SUBSCRIBE at
    the live edge (`partial(track.subscribe, parameters=...)`), a
    PUBLISH_DONE TOO_FAR_BEHIND does not end the track: it is called at
    once, then while the track keeps being ended 1, 2, 4 ... up to
    RESUBSCRIBE_MAX_S s later. `resubscribes` counts them; one that
    fails ends the track with that PUBLISH_DONE.
    """

    def __init__(self, session, namespace: str, trackname: str = None,
                 on_object: Optional[Callable] = None,
                 report_interval: float = 5.0,
                 auth_token: Optional[bytes] = None,
                 on_done: Optional[Callable] = None,
                 timestamp_errors: str = 'cancel'):
        if timestamp_errors not in ('cancel', 'report'):
            raise ValueError(f"timestamp_errors {timestamp_errors!r}")
        super().__init__(session, namespace, trackname)
        self.on_object = on_object
        self.timestamp_errors = timestamp_errors
        self.malformed: Optional[str] = None
        # Called with the PUBLISH_DONE that ends this subscription, as it
        # arrives: the last objects can follow it.
        self.on_done = on_done
        self.report_interval = report_interval
        self.auth_token = auth_token
        self.publish_done: Optional[object] = None  # received PUBLISH_DONE
        self.end: Optional[TrackEnd] = None  # set once the track ends
        self.completed = False  # end.completed, once ended
        self.cancelled = False  # True once unsubscribe() ended it
        # Largest Location the publisher reported in SUBSCRIBE_OK or
        # PUBLISH, as (group, object); None when it reported none.
        self.largest: Optional[tuple] = None
        # Track Properties as received; see take_track_properties().
        self.track_properties: Optional[Dict[int, Any]] = None
        self.immutable_properties: Optional[Dict[int, Any]] = None
        self.properties: Dict[int, Any] = {}
        self.property_duplicates: frozenset = frozenset()
        # Timing context from the Track Properties, updated in place so a
        # holder (TrackStats.timing) follows it; timing_error says why
        # the timing properties make the track malformed.
        self.timing = TrackTiming()
        self.timing_error: Optional[str] = None
        self._done_event = asyncio.Event()
        self._done_end: Optional[TrackEnd] = None  # by the PUBLISH_DONE
        self.resubscribe: Optional[Callable[[], Any]] = None
        self.resubscribes = 0
        self._resubscribed_at: Optional[float] = None
        self._resubscribe_wait = 0.0
        self._resubscribing: Optional[asyncio.Task] = None
        # The latest subscription as subscribe() made it (a REQUEST_UPDATE
        # is not followed): its Forward State, subscriber priority and
        # group order (1 ascending, 2 descending) in effect.
        self.forward: Optional[int] = None
        self.subscriber_priority: Optional[int] = None
        self.group_order: Optional[int] = None
        # Monotonic s: its SUBSCRIBE sent (None for one taken from a
        # PUBLISH), the reply that established it, its first object.
        self.subscribed_at: Optional[float] = None
        self.established_at: Optional[float] = None
        self.first_object_at: Optional[float] = None
        # Its subgroup streams, as the session ends them.
        self.receive_tally: Optional[ReceiveTally] = None

    @property
    def streams_reset(self) -> Optional[int]:
        """Subgroup streams the publisher reset; None before the track
        alias is known."""
        tally = self.receive_tally
        return None if tally is None else tally.streams_reset

    @property
    def groups_completed(self) -> Optional[int]:
        """Groups received whole, as ReceiveTally tells them on subgroup
        streams; None before the track alias is known and at drafts
        without the FIRST_OBJECT bit."""
        tally = self.receive_tally
        if tally is None or not self.session._profile.subgroup_type_mask & 0x40:
            return None
        return tally.groups_completed

    def _established(self, alias: Optional[int], order: int) -> None:
        """The reply that established the subscription on `alias` has
        come, its group order `order`."""
        self.established_at = time.monotonic()
        self.first_object_at = None
        self.group_order = order
        if alias is None:
            return
        if self.receive_tally is None:
            self.receive_tally = ReceiveTally()
        self.session._tally_streams(alias, self.receive_tally)
        self.session._on_first_object(alias, self._took_first_object)

    def _took_first_object(self) -> None:
        self.first_object_at = time.monotonic()

    def _carry(self, other: "SubscribedTrack") -> None:
        """Go on with `other`'s subscription on the same session: its
        settings, times and tally."""
        for name in ('forward', 'subscriber_priority', 'group_order',
                     'subscribed_at', 'established_at', 'first_object_at',
                     'receive_tally'):
            setattr(self, name, getattr(other, name))
        if self.first_object_at is None and self.track_alias is not None:
            self.session._on_first_object(self.track_alias,
                                          self._took_first_object)

    def take_track_properties(self, msg) -> None:
        """Keep the Track Properties of a SUBSCRIBE_OK, PUBLISH or
        FETCH_OK for this track: `track_properties` as received,
        `immutable_properties` decoded from 0x0B, `properties` both
        merged, `property_duplicates` the types seen more than once."""
        props = _reply_properties(msg)
        merged, immutable, dups = merge_track_properties(
            props, self.session._profile.vi64)
        self.track_properties = dict(props) if props else None
        self.immutable_properties = immutable
        self.properties = merged
        self.property_duplicates = dups
        try:
            self.timing.assign(TrackTiming.from_properties(
                merged, self.session._profile.vi64, dups))
            self.timing_error = None
        except TimestampMalformed as e:
            self.timing.assign(TrackTiming())
            self.timing_error = str(e)
        # Objects can reach the check before subscribe() resumes.
        alias = getattr(msg, 'track_alias', None)
        if alias is not None:
            self.track_alias = alias
        self._route_timing_checks(msg)

    def _checks_every_object(self) -> bool:
        return (self.timestamp_errors == 'cancel'
                and (self.timing.timescale is not None
                     or self.timing_error is not None))

    def _route_timing_checks(self, msg) -> None:
        """Cancel mode: a track with timing properties has every object
        checked; one without has only objects carrying a timing property
        routed to the check, by the session (_timing_watch)."""
        if self.timestamp_errors != 'cancel' or self.on_object is None:
            return
        alias = getattr(msg, 'track_alias', None)
        if self._checks_every_object():
            # A SUBSCRIBE_OK arrives before its handler is bound.
            pending = getattr(self.session, '_pending_object_handlers', {})
            if pending.get(getattr(msg, 'request_id', None)) is not None:
                pending[msg.request_id] = self._checked_object
        elif alias is not None:
            self.session._timing_watch[alias] = self._checked_object

    def _handler(self) -> Optional[Callable]:
        """The object handler to register: on_object itself, or behind
        the timing check on a track whose timing properties it checks."""
        if self.on_object is None or not self._checks_every_object():
            return self.on_object
        return self._checked_object

    def _checked_object(self, msg, *args) -> None:
        if self.malformed is not None:
            return
        if self.timing_error is not None:
            return          # cancelled once subscribe() has the alias
        timing = self.timing
        gid = getattr(msg, 'group_id', None)
        try:
            if timing.timescale is not None:
                timing.timestamp(args[2] if gid is None else gid,
                                 msg.object_id, msg.extensions)
            else:
                # Routed here only for an object carrying timing ids.
                check_object(timing, 0, msg.object_id, msg.extensions)
        except TimestampMalformed as e:
            self._cancel_malformed(str(e))
            return
        self.on_object(msg, *args)

    def _cancel_malformed(self, reason: str) -> None:
        """MOQT §12.1: cancel the subscription and refuse its streams."""
        if self.malformed is not None:
            return
        self.malformed = reason
        self.session._timing_watch.pop(self.track_alias, None)
        self.session._malformed_track(self.track_alias, reason)
        self._ended(TrackEnd(TrackEndKind.MALFORMED, reason=reason))

    async def subscribe(self, timeout: float = 30.0,
                        forward: int = 1,
                        subscribe_options: int = None,
                        filter_type: FilterType = FilterType.LATEST_OBJECT,
                        start_group: int = 0,
                        start_object: int = 0,
                        end_group: int = 0,
                        priority: Optional[int] = None,
                        group_order: Optional[GroupOrder] = None,
                        location_filter: Optional[LocationFilter] = None,
                        expected_trackname: Optional[str] = None,
                        parameters: Optional[Dict[int, Any]] = None,
                        on_sent: Optional[Callable[[int], None]] = None):
        """Subscribe to the track.

        Auto-routed on trackname presence:
          - trackname explicit: direct SUBSCRIBE(namespace, trackname)
          - trackname is None: SUBSCRIBE_NAMESPACE + await PUBLISH to
            discover the trackname, then PUBLISH_OK(forward=1)

        Args:
            timeout: seconds to wait for PUBLISH announcement
            forward: forwarding preference (1=send objects, 0=hold)
            subscribe_options: d16 only — 0=PUBLISH, 1=NAMESPACE, 2=both
            filter_type: d16 §9.7 — LATEST_OBJECT (live forward),
                NEXT_GROUP_START (skip current group), ABSOLUTE_START,
                ABSOLUTE_RANGE.
            start_group, start_object: Start Location for ABSOLUTE_START
                and ABSOLUTE_RANGE. Ignored by the other filters.
            end_group: end of an ABSOLUTE_RANGE.
            priority: subscriber priority 0-255, lower = more urgent
                (§7.1). None omits the parameter and takes the default.
            group_order: delivery order across groups. None omits it.
            location_filter: d20+ Location Filter, sent in place of the
                filter_type form on a direct SUBSCRIBE.
            expected_trackname: discovery only: wait for this track's
                PUBLISH and drop the namespace's other tracks.
            parameters: extra parameters for a direct SUBSCRIBE.
            on_sent: direct SUBSCRIBE only: called with its Request ID
                as it is sent, before any reply is parsed.
        """
        if self.trackname is not None:
            params = dict(parameters or {})
            if self.auth_token is not None:
                params[ParamType.AUTH_TOKEN] = self.auth_token
            self.forward = forward
            self.subscriber_priority = (MOQT_DEFAULT_PRIORITY
                                        if priority is None else priority)
            asked = group_order if group_order in _ORDERS else None

            def sent(request_id: int) -> None:
                self.subscribed_at = time.monotonic()
                if on_sent is not None:
                    on_sent(request_id)

            def replied(msg) -> None:
                self._established(getattr(msg, 'track_alias', None),
                                  int(asked) if asked is not None
                                  else publisher_group_order(msg))
                self.take_track_properties(msg)
            ok = await self.session.subscribe(
                namespace=self.namespace,
                track_name=self.trackname,
                forward=forward,
                filter_type=filter_type,
                start_group=start_group,
                start_object=start_object,
                end_group=end_group,
                priority=priority,
                group_order=group_order,
                parameters=params,
                wait_response=True,
                on_object=self.on_object,
                location_filter=location_filter,
                on_reply=replied,
                # Registered before SUBSCRIBE goes out: a PUBLISH_DONE
                # can be parsed before this await resumes.
                on_done=self._publish_done_handler(),
                on_sent=sent,
            )
            if getattr(ok, 'request_id', None) is not None:
                self.request_id = ok.request_id
            self.largest = _reported_largest(ok)
            # Publisher's SUBSCRIBE_OK alias is authoritative (the
            # discovery path gets it from PUBLISH instead).
            if getattr(ok, 'track_alias', None) is not None:
                self.track_alias = ok.track_alias
                if self.on_object:
                    self.session.register_object_handler(
                        self.track_alias, self._handler())
            self.state = TrackState.SUBSCRIBED
            self._check_track_timing()
            logger.info(f"TRACK: subscribed (direct) to {self._log_name}")
            return

        # Namespace-based discovery. Two shapes:
        #
        #   d16     — SUBSCRIBE_NAMESPACE alone; the relay pushes a
        #     PUBLISH for every track under the prefix.
        #   d18     — SUBSCRIBE_NAMESPACE reports NAMESPACEs under the
        #     prefix, then SUBSCRIBE_TRACKS asks one namespace for its
        #     tracks and that is answered with PUBLISH. Splitting the
        #     two keeps a broad prefix from obliging the relay to
        #     announce every track it holds.
        #
        # Both converge on PUBLISH → PUBLISH_OK(forward=1). If a
        # trackname is set, only a matching PUBLISH is accepted; others
        # are dropped. No fallback — discovery failure raises.
        ns_kwargs = {}
        # Pass the logical field whenever the caller provided it; the
        # SubscribeNamespace codec decides whether it goes on the wire
        # for the negotiated draft (d16+ only). The track stays
        # version-agnostic.
        if subscribe_options is not None:
            ns_kwargs['subscribe_options'] = subscribe_options
        ns_params = {}
        if self.auth_token is not None:
            ns_params[ParamType.AUTH_TOKEN] = self.auth_token
        tracks_reply = None
        await self.session.subscribe_namespace(
            namespace_prefix=self.namespace,
            parameters=ns_params,
            wait_response=True,
            **ns_kwargs,
        )
        self.state = TrackState.ANNOUNCED

        if self.session._profile.two_level_discovery:
            # d18: learn which namespaces exist under the prefix, then
            # ask one of them for its tracks. An empty suffix means the
            # prefix itself is the namespace.
            ns_msg = await self.session.await_namespace(timeout=timeout)
            suffix = tuple(
                p.decode() if isinstance(p, bytes) else p
                for p in (ns_msg.namespace_suffix or ())
            )
            full_ns = '/'.join(
                part for part in (self.namespace, *suffix) if part)
            logger.info(f"TRACK: d18 namespace discovered: {full_ns}")
            self.namespace = full_ns
            # The reply races the PUBLISH that answers it; a refusal ends
            # discovery at once.
            tracks_reply = asyncio.ensure_future(self.session.subscribe_tracks(
                namespace=full_ns, parameters=ns_params, wait_response=True))

        if not self._quiet:
            if self.trackname is None:
                print(f"  Waiting for publisher on "
                      f"'{self.namespace}'...")
            else:
                print(f"  Waiting for track '{self.fqtn}'...")
        pub_msg = await self._await_discovery(
            timeout, expected_trackname, tracks_reply)

        # Extract namespace/trackname from PUBLISH (namespace may have
        # grown past the prefix we subscribed to).
        self.namespace = '/'.join(
            p.decode() if isinstance(p, bytes) else p
            for p in pub_msg.track_namespace
        )
        if self.trackname is None:
            self.trackname = (
                pub_msg.track_name.decode()
                if isinstance(pub_msg.track_name, bytes)
                else pub_msg.track_name
            )
            print(f"  Discovered: {self.fqtn}")

        self.largest = _reported_largest(pub_msg)
        self.take_track_properties(pub_msg)
        # In effect once PUBLISH_OK goes: its default priority, and its
        # group order (ascending) where it carries one, else the PUBLISH's.
        self.forward = forward
        self.subscriber_priority = MOQT_DEFAULT_PRIORITY
        self.subscribed_at = None
        if self.session._profile.publish_ok_expires_only:
            order = (getattr(pub_msg, "parameters", None) or {}).get(
                ParamType.GROUP_ORDER)
            if order not in _ORDERS:
                order = publisher_group_order(pub_msg)
        else:
            order = GroupOrder.ASCENDING
        # Before the handler is bound: it replays objects already here.
        self._established(getattr(pub_msg, 'track_alias', None), int(order))
        # Register track_alias so incoming data streams pass admission.
        if hasattr(pub_msg, 'track_alias'):
            self.track_alias = pub_msg.track_alias
            self.session._bind_track_alias(pub_msg.track_alias,
                                           pub_msg.request_id)
            if self.on_object:
                self.session.register_object_handler(
                    self.track_alias, self._handler())

        logger.info(f"TRACK: PUBLISH_OK {self._log_name} "
                    f"alias={self.track_alias} forward={forward}")
        self.session.publish_ok(pub_msg, forward=forward)

        self._watch_done(pub_msg.request_id)
        self.state = TrackState.SUBSCRIBED
        self._check_track_timing()
        logger.info(f"TRACK: subscribed to {self._log_name}")

    async def _await_discovery(self, timeout: float,
                               trackname: Optional[str],
                               tracks_reply: Optional[asyncio.Future]):
        """The discovered PUBLISH, or the peer's refusal of SUBSCRIBE_TRACKS.
        A reply that times out leaves the PUBLISH wait running; a PUBLISH
        wait that times out names the tracks offered instead."""
        from .protocol import _MOQTSessionMixin
        offered = []
        prefix = _MOQTSessionMixin._make_namespace_tuple(self.namespace)

        async def _matching():
            try:
                async with asyncio.timeout(timeout):
                    while True:
                        msg = await self.session.await_publish(timeout=timeout)
                        name = (msg.track_name.decode()
                                if isinstance(msg.track_name, bytes)
                                else msg.track_name)
                        ns = tuple(p.encode() if isinstance(p, str) else p
                                   for p in msg.track_namespace)
                        if ns[:len(prefix)] != prefix:
                            # Outside the requested namespace.
                            offered.append('/'.join(
                                [p.decode(errors='replace') for p in ns]
                                + [name]))
                            continue
                        if trackname is None or name == trackname:
                            return msg
                        offered.append(name)
            except TimeoutError:
                if offered:
                    raise TimeoutError(
                        f"no PUBLISH for '{trackname}'; offered: "
                        f"{', '.join(offered)}") from None
                raise

        publish = asyncio.ensure_future(_matching())
        if tracks_reply is None:
            return await publish
        tracks_reply.add_done_callback(
            lambda f: f.cancelled() or f.exception())
        try:
            done, _ = await asyncio.wait(
                {publish, tracks_reply}, return_when=asyncio.FIRST_COMPLETED)
            if publish not in done and not tracks_reply.cancelled():
                err = tracks_reply.exception()
                if (isinstance(err, MOQTRequestError)
                        and err.response is not None):
                    raise err
            return await publish
        finally:
            publish.cancel()

    def _check_track_timing(self) -> None:
        if self.timing_error is None:
            return
        logger.warning(f"TRACK: malformed timing properties {self._log_name}: "
                       f"{self.timing_error}")
        if self.timestamp_errors == 'cancel':
            self._cancel_malformed(self.timing_error)

    def _publish_done_handler(self) -> Callable:
        """Handler that records this subscription's PUBLISH_DONE (§10.11);
        the track ends once the data still on its way is in. The session
        stays up for other work."""
        def _done(msg):
            self.publish_done = msg
            if (self.resubscribe is not None and not self.cancelled
                    and getattr(msg, 'status_code', None)
                    == SubscribeDoneCode.TOO_FAR_BEHIND):
                self._resubscribing = asyncio.ensure_future(
                    self._subscribe_again(msg))
            else:
                self._take_done(msg)
            if self.on_done is not None:
                self.on_done(msg)
        return _done

    def _take_done(self, msg) -> None:
        """End the track by `msg`, its PUBLISH_DONE, once the data still
        on its way is in."""
        code = getattr(msg, 'status_code', None)
        reason = getattr(msg, 'reason', None)
        if isinstance(reason, bytes):
            reason = reason.decode('utf-8', 'replace')
        self._done_end = TrackEnd(
            TrackEndKind.DONE, None if code is None else int(code), reason)
        self.session._when_received(msg, self._received)

    async def _subscribe_again(self, done) -> None:
        """Subscribe again after `done`, a PUBLISH_DONE TOO_FAR_BEHIND."""
        loop = asyncio.get_running_loop()
        self._resubscribe_wait = resubscribe_wait(
            self._resubscribed_at, self._resubscribe_wait, loop.time())
        self.session._timing_watch.pop(self.track_alias, None)
        try:
            if self._resubscribe_wait:
                await asyncio.sleep(self._resubscribe_wait)
            if self.cancelled or self.end is not None:
                return
            self.publish_done = None
            await self.resubscribe()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.info(f"TRACK: subscribing again after TOO_FAR_BEHIND failed "
                        f"{self._log_name}: {e}")
            self.publish_done = done
            self._take_done(done)
            return
        self.resubscribes += 1
        self._resubscribed_at = loop.time()
        logger.info(f"TRACK: {self._log_name} subscribed again at the live edge "
                    f"after TOO_FAR_BEHIND ({self.resubscribes}, waited "
                    f"{self._resubscribe_wait:g} s)")

    def _received(self) -> None:
        """PUBLISH_DONE has come, and what it left on its way."""
        self.session._timing_watch.pop(self.track_alias, None)
        self._ended(self._done_end)

    def _watch_done(self, request_id) -> None:
        if request_id is None:
            return
        self.request_id = request_id
        self.session.register_publish_done_handler(
            request_id, self._publish_done_handler())

    def unsubscribe(self) -> None:
        """Cancel the subscription and end the track: wait_closed()
        returns, with `cancelled` set and `completed` False."""
        if self.cancelled:
            return
        self.cancelled = True
        if self._resubscribing is not None:
            self._resubscribing.cancel()
        if self.request_id is not None and self.publish_done is None:
            self.session._timing_watch.pop(self.track_alias, None)
            self.session.unsubscribe(self.request_id)
        self._ended(self._done_end or TrackEnd(TrackEndKind.CANCELLED))

    def _ended(self, end: TrackEnd) -> None:
        """Record the first end and release wait_closed()."""
        if self.end is None:
            self.end = end
            self.completed = end.completed
        self._done_event.set()

    async def wait_closed(self) -> TrackEnd:
        """Wait for this track to end: its PUBLISH_DONE and the objects
        still on their way then (at most 5 s), unsubscribe(), a malformed
        cancel, or the session closing under it. Returns
        `end`; `completed` is True only for a PUBLISH_DONE with
        TRACK_ENDED or SUBSCRIPTION_ENDED."""
        closed = asyncio.ensure_future(self.session.async_closed())
        done_wait = asyncio.ensure_future(self._done_event.wait())
        try:
            await asyncio.wait({closed, done_wait},
                               return_when=asyncio.FIRST_COMPLETED)
        finally:
            for fut in (closed, done_wait):
                if not fut.done():
                    fut.cancel()
        self.state = TrackState.CLOSED
        if self.end is None and self._done_end is not None:
            self._received()
        if self.end is None:
            err = getattr(self.session, '_close_err', None)
            code, reason = err if err else (None, None)
            self._ended(TrackEnd(TrackEndKind.SESSION_CLOSED,
                                 None if code is None else int(code),
                                 None if reason is None else str(reason)))
            logger.info(f"TRACK: {self._log_name} ended by session close "
                        f"(code={code} reason={reason!r})")
        return self.end


class VideoTrack(PublishedTrack):
    """Simulates realistic video track with I/B/P frame sizes.

    Models H.264/H.265 GOP structure with configurable frame sizes
    and B-frame pattern. Each group = one GOP (1 second by default).

    Usage:
        track = VideoTrack(session, "live", "1080p-120fps",
                           resolution="1080p", fps=120)
        await track.publish()
    """

    # Typical frame sizes by resolution (bytes)
    PROFILES = {
        "240p":  {"i_frame": 8_000,   "p_frame": 1_500,  "b_frame": 800},
        "270p":  {"i_frame": 13_000,  "p_frame": 2_000,  "b_frame": 1_000},
        "360p":  {"i_frame": 26_000,  "p_frame": 4_000,  "b_frame": 2_000},
        "480p":  {"i_frame": 40_000,  "p_frame": 6_000,  "b_frame": 3_000},
        "720p":  {"i_frame": 80_000,  "p_frame": 12_000, "b_frame": 6_000},
        "1080p": {"i_frame": 200_000, "p_frame": 25_000, "b_frame": 10_000},
        "1440p": {"i_frame": 350_000, "p_frame": 40_000, "b_frame": 18_000},
        "4k":    {"i_frame": 600_000, "p_frame": 60_000, "b_frame": 30_000},
        "4kuhd": {"i_frame": 744_000, "p_frame": 93_000, "b_frame": 37_200},
    }

    def __init__(self, session, namespace: str, trackname: str = 'video',
                 resolution: str = "1080p", fps: float = 30,
                 gop_pattern: str = "ibp", gop_seconds: float = 1.0,
                 i_frame_size: int = None, p_frame_size: int = None,
                 b_frame_size: int = None, gop_size: int = None,
                 **kwargs):
        # GOP = 1 second of frames by default; gop_size overrides.
        gop_size = gop_size or int(fps * gop_seconds)

        profile = self.PROFILES.get(resolution, self.PROFILES["1080p"])
        self.i_frame_size = i_frame_size or profile["i_frame"]
        self.p_frame_size = p_frame_size or profile["p_frame"]
        self.b_frame_size = b_frame_size or profile["b_frame"]
        self.gop_pattern_name = gop_pattern
        self.fps = fps

        # Build GOP pattern: I then repeating B..P sequence
        self._gop = self._build_gop(gop_pattern, gop_size)

        # Compute average object size for base class
        total = sum(self._frame_size(ft) for ft in self._gop)
        avg_size = total // len(self._gop)

        super().__init__(
            session, namespace, trackname,
            object_size=avg_size,
            group_size=gop_size,
            num_subgroups=1,
            rate=fps,
            **kwargs,
        )

    @classmethod
    def mean_object_size(cls, resolution: str, gop_size: int,
                         gop_pattern: str = "ibp") -> int:
        """Mean frame bytes over one GOP of the profile."""
        p = cls.PROFILES[resolution]
        sizes = {'I': p["i_frame"], 'P': p["p_frame"]}
        gop = cls._build_gop(gop_pattern, gop_size)
        return sum(sizes.get(ft, p["b_frame"]) for ft in gop) // len(gop)

    @staticmethod
    def _build_gop(pattern: str, length: int) -> str:
        """Build GOP frame type sequence.

        ibp: I B B P B B P B B P ... (3:1 B-to-P ratio)
        ip:  I P P P P P ...
        ionly: I I I I ...
        """
        if pattern == "ibp":
            gop = ['I']
            while len(gop) < length:
                gop.extend(['B', 'B', 'P'])
            return ''.join(gop[:length])
        elif pattern == "ip":
            return 'I' + 'P' * (length - 1)
        elif pattern == "ionly":
            return 'I' * length
        else:
            # Custom pattern string, repeat to fill
            reps = (length // len(pattern)) + 1
            return (pattern * reps)[:length]

    def _frame_size(self, frame_type: str) -> int:
        if frame_type == 'I':
            return self.i_frame_size
        elif frame_type == 'P':
            return self.p_frame_size
        return self.b_frame_size

    def _print_stats_header(self):
        """Print GOP info and column header."""
        gop_bytes = sum(self._frame_size(ft) for ft in self._gop)
        gop_mbps = (gop_bytes * 8 * self.fps
                    / self.group_size / 1e6)
        print(f"  GOP:         {self.gop_pattern_name} "
              f"({self.group_size} frames, "
              f"{self.group_size / self.fps:.1f}s)")
        print(f"  I/P/B:       {self.i_frame_size // 1000}KB / "
              f"{self.p_frame_size // 1000}KB / "
              f"{self.b_frame_size // 1000}KB")
        print(f"  bitrate:     ~{gop_mbps:.1f} Mbps")
        print(f"\n  {'Interval':<12}{'GOPs':<18}{'Objects':<22}{'Bitrate'}")
        print("  " + "─" * 60)

    async def _generate_subgroup(self, session, subgroup_id: int,
                                  track_alias: int, priority: int,
                                  pad: bytes, first_group: int = 0,
                                  report_interval: float = 5.0,
                                  barrier: Optional[asyncio.Barrier] = None):
        """Generate video frames with variable I/B/P sizes."""
        start_time = time.monotonic()
        last_report = start_time
        next_frame_time = time.monotonic()
        group_id = first_group - 1

        report = (subgroup_id == 0
                  and not self._quiet)

        cur_obj_id = subgroup_id
        sub = self._producer_sub(session, track_alias)
        sender = _SubgroupSender(self, session, sub, track_alias,
                                 subgroup_id, priority)
        local_sent = 0

        # Per frame type, what follows f"{group}.{obj}": ".{size}.{type}|"
        # then the counting pattern.
        i_pad = f".{self.i_frame_size}.I|".encode() + counted(self.i_frame_size)
        p_pad = f".{self.p_frame_size}.P|".encode() + counted(self.p_frame_size)
        b_pad = f".{self.b_frame_size}.B|".encode() + counted(self.b_frame_size)
        stamp = self._stamper(session)
        ts_charge = _LOC_TS_CHARGE if stamp is None else None

        try:
            await self._await_schedule(first_group, subgroup_id)
            next_frame_time = time.monotonic()
            while True:
                if sender.header is None or cur_obj_id >= self.group_size:
                    if barrier is not None and group_id >= first_group:
                        await barrier.wait()
                    group_id += 1
                    self._total_groups += 1
                    self._iv_groups += 1
                    cur_obj_id = subgroup_id
                    if session._close_err:
                        raise asyncio.CancelledError
                    sender.new_group(group_id)
                    trace = data_log.isEnabledFor(TRACE)
                    if sub.past_end(group_id):
                        self._range_ended(sub)
                        raise asyncio.CancelledError

                # Frame type and size from GOP pattern
                ft = self._gop[cur_obj_id % len(self._gop)]
                frame_size = self._frame_size(ft)
                if ft == 'I':
                    frame_pad = i_pad
                elif ft == 'P':
                    frame_pad = p_pad
                else:
                    frame_pad = b_pad

                payload = (f"{group_id}.{cur_obj_id}".encode()
                           + frame_pad)[:frame_size]

                extensions = (
                    {LOC_TIMESTAMP: int(time.time() * 1_000_000)}
                    if stamp is None else stamp(group_id, cur_obj_id))
                self._remember(group_id, cur_obj_id, payload, subgroup_id,
                               extensions, ts_charge)
                last = cur_obj_id + self.num_subgroups >= self.group_size
                data = sender.encode_open(cur_obj_id, payload, extensions)
                if data is None:
                    obj_bytes = await sender.send(cur_obj_id, payload,
                                                  extensions, last)
                else:
                    if session._close_err is not None:
                        raise asyncio.CancelledError
                    try:
                        end = sender.end_bytes() if last else None
                        if end is None:
                            await session.stream_write_drain(
                                sender.stream_id, data)
                        else:
                            await session.stream_write_drain(
                                sender.stream_id, data + end,
                                end_stream=True)
                            sender.closed()
                        obj_bytes = len(data)
                    except MOQTStreamStopped:
                        sender.stop()
                        obj_bytes = 0
                if trace and obj_bytes:
                    data_log.log(TRACE, f"MOQT send: object {group_id}."
                                        f"{cur_obj_id} alias={track_alias} "
                                        f"{obj_bytes} bytes")
                cur_obj_id += self.num_subgroups
                if obj_bytes:
                    local_sent += 1
                    self._total_sent += 1
                    self._total_bytes += obj_bytes
                    self._iv_objects += 1
                    self._iv_bytes += obj_bytes
                elif self.rate <= 0:
                    await asyncio.sleep(0)

                now = time.monotonic()
                if report and now - last_report >= report_interval:
                    dt = now - last_report
                    elapsed = now - start_time
                    obj_s = self._iv_objects / dt
                    grp_s = self._iv_groups / dt
                    bps = (self._iv_bytes * 8) / dt
                    iv = f"{elapsed - dt:.0f}-{elapsed:.0f}s"
                    self._print_stats_header()
                    grp_col = f"{self._total_groups} ({fmt_rate(grp_s)})"
                    obj_col = f"{self._total_sent:,} ({fmt_rate(obj_s)})"
                    print(f"  {iv:<12}{grp_col:<18}"
                          f"{obj_col:<22}{fmt_bps(bps)}")
                    self._iv_objects = 0
                    self._iv_bytes = 0
                    self._iv_groups = 0
                    last_report = now

                # self.rate is AGGREGATE; per-stream cadence is
                # rate / num_subgroups. See note in PublishedTrack.
                # Sub-ms requested sleep falls through to no-sleep —
                # see the matching block in _generate_subgroup.
                current_rate = (self.rate / self.num_subgroups
                                if self.num_subgroups > 1 else self.rate)
                if current_rate > 0:
                    next_frame_time += 1.0 / current_rate
                    sleep_time = next_frame_time - time.monotonic()
                    if sleep_time > 0.0005:
                        await asyncio.sleep(sleep_time)
                    else:
                        # 1-in-N yield throttle; see PublishedTrack
                        # ._generate_subgroup for rationale.
                        self._yield_tick = (self._yield_tick + 1) & 0xFFFF
                        if self._yield_tick & (_PACED_YIELD_EVERY - 1) == 0:
                            await asyncio.sleep(0)
                # No explicit yield in the r=0 path: stream_write_drain
                # handles pressure-based GIL release internally.

        except (asyncio.CancelledError, asyncio.BrokenBarrierError) as e:
            sender.reset()
            dur = time.monotonic() - start_time
            if dur > 0 and report:
                bps = (self._total_bytes * 8) / dur
                obj_s = self._total_sent / dur
                print(f"\n  Sent: {self._total_sent:,} objects, "
                      f"{self._total_groups} GOPs, "
                      f"{fmt_rate(obj_s)}, "
                      f"{fmt_bps(bps)} ({dur:.1f}s)")
            logger.info(f"TRACK: subgroup {subgroup_id} "
                        f"sent {local_sent} objects")
            if isinstance(e, asyncio.CancelledError):
                raise
        finally:
            if barrier is not None:
                await barrier.abort()
