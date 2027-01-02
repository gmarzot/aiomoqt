"""FabricNode: a moq-fabric node on aiopquic raw QUIC, a leaf unless
transit=True (aiomoqt.moq_fabric.transit).

Dials peers on one shared QuicClientEngine (re-dialing after a close),
optionally listens, learns nodes, announces, subscribes and SNS sets per
session, and originates its own announces and subscribes. A leaf
advertises only itself, with a high metric, and never forwards what it
learns, so no relay routes through it.

publish() makes a FabricTrack that sends objects, framed in its announced
encoding, to every subscriber node, one SNS per session; pull() binds a
track's received objects, decoded in the encoding its announce names, to
a sink and subscribes; receive() pulls into an RxTrack that measures them.
on_announce, on_subscribe and on_sns report learned state as it changes.

A track is (scope ID, fullname hash); the methods taking a track name
take scope_id, 0 by default. Sessions offer moq-fabric-02, -01 and the
unscoped moq-fabric; one on moq-fabric carries scope 0 only.
"""
import asyncio
import dataclasses
import functools
import ipaddress
import itertools
import math
import os
import ssl
import tempfile
import time
from collections import Counter, deque
from typing import (Any, Callable, Deque, Dict, Iterator, List, Optional,
                    Sequence, Set, Tuple, Union, cast)

from aiopquic.asyncio import QuicConnectionProtocol
from aiopquic.asyncio import connect as quic_connect
from aiopquic.asyncio.client import QuicClientEngine
from aiopquic.asyncio import serve as quic_serve
from aiopquic.quic.configuration import QuicConfiguration
from aiopquic.quic.events import (ConnectionTerminated, DatagramFrameReceived,
                                  HandshakeCompleted, StreamDataReceived,
                                  StopSendingReceived, StreamReset)

from aiomoqt.messages import ObjectStatus
from aiomoqt.moq_fabric.channel import NodeChannels
from aiomoqt.moq_fabric.hashing import (fresh_node_id, libstdcxx_hash,
                                     node_id_format,
                                     node_id_parse, track_hashes)
from aiomoqt.moq_fabric.ib import (DEFAULT_TTL_MS, OriginTrack,
                                announce_order, announced_encoding,
                                reconcile, seq_newer)
from aiomoqt.moq_fabric.inner import (DEFAULT_PRIORITY, DatagramObject,
                                   StreamObject, SubgroupWriter,
                                   encode_datagram, encoding_profile)
from aiomoqt.moq_fabric.report import describe, event_fields, track_text
from aiomoqt.moq_fabric.session import (DataFlow, Inbound, Learned,
                                        PeerSession, SessionEvent, Stamp,
                                        TrackKey, log, now_stamp)
from aiomoqt.moq_fabric.transit import SNS_HOLD_S, Transit
from aiomoqt.moq_fabric.wire import (ALPNS, ANNOUNCE_NAMESPACE,
                                  ANNOUNCE_ORIGIN_WITHDRAW,
                                  DEFAULT_ENCODING, DEFAULT_NODE_METRIC,
                                  DEFAULT_PORT, AnnounceInfo,
                                  DataHeader, DataType, MsgType, NodeInfo,
                                  NodeSet, NodeType, SubscribeInfo)
from aiomoqt.utils.payload import PayloadCheck
from aiomoqt.utils.stats import TrackStats

LEAF_METRIC = 1 << 32
DEFAULT_LABEL = "aiomoqt-peer"
# Peer session transport parameters, as moq-fabric sets them.
IDLE_TIMEOUT_S = 20.0
KEEPALIVE_S = 1.0
MAX_STREAMS_BIDI = 2048
MAX_STREAMS_UNI = 4096
MAX_STREAM_DATA = 1 << 20
MAX_DATA = 16 << 20
REDIAL_INTERVAL_S = 2.0
CONNECT_TIMEOUT_S = 5.0
MAX_EVENTS = 100_000
MAX_CLOSED_SESSIONS = 100
# Samples kept of the gap from a stream's NEW_STREAM header to its first
# whole object.
HEADER_GAP_SAMPLES = 10_000
# Longest a stop waits for its withdraws to be sent and acked.
WITHDRAW_GRACE_S = 0.25
# After a route move the old SNS stays until its streams have been over
# for SNS_HOLD_S, so that its SNS_WD passes none of their data, and at most
# DRAIN_MAX_S from the move while one is open.
DRAIN_MAX_S = 10.0
DRAIN_POLL_S = 0.25

Name = Union[str, bytes, Sequence[Union[str, bytes]]]
# A learned subscribe: SubscribeInfo.key, (scope ID, fullname hash, source).
LearnedKey = Tuple[int, int, int]
# An announce: AnnounceInfo.key, (scope ID, fullname hash, source,
# is_namespace).
AnnounceKey = Tuple[int, int, int, bool]
SEQ_FILE_VERSION = 3


def _bytes(value: Union[str, bytes]) -> bytes:
    return value.encode() if isinstance(value, str) else bytes(value)


def namespace_tuple(namespace: Name) -> Tuple[bytes, ...]:
    """'a/b' or ('a', 'b') as wire tuples."""
    if isinstance(namespace, str):
        return tuple(t.encode() for t in namespace.split("/"))
    if isinstance(namespace, (bytes, bytearray)):
        return (bytes(namespace),)
    return tuple(_bytes(t) for t in namespace)


def parse_track(text: str) -> Tuple[Tuple[bytes, ...], bytes]:
    """'ns/track' -> (namespace tuples, name); no '/' or a trailing '/'
    names a namespace alone (empty name)."""
    namespace, sep, name = text.rpartition("/")
    if not sep:
        namespace, name = text, ""
    if not namespace:
        raise ValueError(f"{text!r} has no namespace")
    return namespace_tuple(namespace), name.encode()


def label_node_id(label: str) -> int:
    """The node id moq-fabric gives a node named `label`: libstdc++
    std::hash<std::string> of it, so a restart keeps its id."""
    node_id = libstdcxx_hash(label.encode())
    if node_id == 0:
        raise ValueError(f"label {label!r} hashes to the reserved id 0")
    return node_id


def subscribe_seq_path(label: str, cert: Optional[str] = None) -> str:
    """Where moq-fabric keeps a node's subscribe sequences:
    subscribe-seq-<label> beside the TLS certificate, else in the temp
    directory; characters other than [A-Za-z0-9_-] become '_'."""
    safe = "".join(c if c.isascii() and (c.isalnum() or c in "-_") else "_"
                   for c in label) or "node"
    folder = os.path.dirname(cert) if cert else ""
    return os.path.join(folder or tempfile.gettempdir(),
                        f"subscribe-seq-{safe}")


def load_subscribe_seqs(path: str) -> Dict[TrackKey, Tuple[int, int]]:
    """(scope ID, fullname hash) -> (epoch, seq) from a moq-fabric
    sequence file: version 3 rows `scope hash epoch seq`, version 2
    `hash epoch seq` and version 1 `hash seq` (scope 0, epoch 0); empty
    when it is missing or unreadable."""
    try:
        with open(path) as f:
            words = f.read().split()
    except (OSError, UnicodeDecodeError):
        return {}
    try:
        version, stamp = int(words[0]), int(words[1])
    except (IndexError, ValueError):
        return {}
    if version not in (1, 2, 3) or stamp <= 0:
        return {}
    width = version + 1
    out: Dict[TrackKey, Tuple[int, int]] = {}
    body = words[2:]
    for i in range(0, len(body) - width + 1, width):
        try:
            row = [int(w) for w in body[i:i + width]]
        except ValueError:
            break
        if version == 1:
            scope, h, epoch, seq = 0, row[0], 0, row[1]
        elif version == 2:
            scope, (h, epoch, seq) = 0, row
        else:
            scope, h, epoch, seq = row
        if 0 <= epoch <= 0xFFFF and 0 <= seq <= 0xFFFF:
            out[(scope, h)] = (epoch, seq)
    return out


def save_subscribe_seqs(path: str,
                        rows: Dict[TrackKey, Tuple[int, int]]) -> bool:
    """Write the version 3 file through a temporary and a rename."""
    tmp = path + ".tmp"
    try:
        folder = os.path.dirname(path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        with open(tmp, "w") as f:
            f.write(f"{SEQ_FILE_VERSION} {int(time.time() * 1000)}\n")
            for (scope, h), (epoch, seq) in rows.items():
                f.write(f"{scope} {h} {epoch} {seq}\n")
        os.replace(tmp, path)
    except OSError as e:
        log.debug(f"MESH: subscribe sequences not saved to {path}: {e}")
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False
    return True


def parse_identity(spec: Optional[str], label: str = DEFAULT_LABEL
                   ) -> Tuple[int, str]:
    """--node-id: (node id, contact label). An 'a.b:c.d' / 'high:low' id is
    used as given; anything else is a label, with the id moq-fabric
    derives from it (label_node_id). No --node-id: a fresh id."""
    if spec is None:
        return fresh_node_id(label), label
    try:
        node_id = node_id_parse(spec)
    except ValueError:
        return label_node_id(spec), spec
    if node_id == 0:
        raise ValueError("node id 0 is reserved")
    return node_id, label


def _addr_text(host: str, port: int) -> str:
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _sni(host: str) -> str:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return host
    return "localhost"


class _PeerProtocol(QuicConnectionProtocol):
    """One QUIC connection: routes events to its node and writes the
    session's control bytes in order."""

    def __init__(self, quic, stream_handler=None, *, node: "FabricNode",
                 dialer: bool, peer: Optional[str] = None,
                 dial_start: Optional[Stamp] = None,
                 dial_key: Optional[Tuple[str, int]] = None):
        super().__init__(quic, stream_handler=stream_handler)
        self.node = node
        self.dialer = dialer
        self.peer = peer
        # (host, port) as given to add_peer, for a dialed connection.
        self.dial_key = dial_key
        # The remote host of an accepted connection.
        self.accepted_host: Optional[str] = None
        # Data sent: streams opened, stream bytes, datagrams.
        self.tx_streams = 0
        self.tx_bytes = 0
        self.tx_datagrams = 0
        self.dial_start = dial_start
        self.session: Optional[PeerSession] = None
        self.terminated = asyncio.Event()
        self._pending: List[bytes] = []
        self._writer: Optional[asyncio.Task] = None
        self._priority_set = False

    def quic_event_received(self, event) -> None:
        if isinstance(event, StreamDataReceived):
            self.node._on_stream_data(self, event)
        elif isinstance(event, HandshakeCompleted):
            self.node._on_quic_up(self, event.alpn_protocol)
        elif isinstance(event, DatagramFrameReceived):
            self.node._on_datagram(self, event)
        elif isinstance(event, StreamReset):
            self.node._on_stream_reset(self, event)
        elif isinstance(event, StopSendingReceived):
            self.node._on_stop_sending(self, event)
        elif isinstance(event, ConnectionTerminated):
            self.node._on_terminated(self, event)
            self.terminated.set()

    def write_control(self, data: bytes) -> None:
        if not self._pending:
            try:
                self._send(data)
                return
            except BufferError:
                pass
        self._pending.append(data)
        if self._writer is None or self._writer.done():
            self._writer = asyncio.ensure_future(self._drain())

    def _control_stream(self) -> int:
        sid = self.session.control_stream if self.session else None
        if sid is None:
            raise RuntimeError("control write before the control stream")
        return sid

    def _send(self, data: bytes) -> None:
        # Control stream priority 0, as the library sets it.
        self._quic.send_stream_data(
            self._control_stream(), data,
            priority=None if self._priority_set else 0)
        self._priority_set = True

    async def _drain(self) -> None:
        while self._pending and not self.terminated.is_set():
            await self._quic.send_stream_data_drained(
                self._control_stream(), self._pending[0],
                priority=None if self._priority_set else 0)
            self._priority_set = True
            self._pending.pop(0)

    async def send_data(self, stream_id: int, data: bytes,
                        fin: bool = False) -> None:
        """Data stream bytes, waiting out aiopquic backpressure."""
        if not self.send_nowait(stream_id, data, fin):
            await self.send_drained(stream_id, data, fin)

    async def send_drained(self, stream_id: int, data: bytes,
                           fin: bool = False) -> None:
        try:
            await self._quic.send_stream_data_drained(stream_id, data,
                                                      end_stream=fin)
        except ConnectionError:
            return  # the stream is gone
        self.tx_bytes += len(data)

    def send_nowait(self, stream_id: int, data: bytes,
                    fin: bool = False) -> bool:
        """Data stream bytes if aiopquic takes them now; False, nothing
        written, under backpressure."""
        try:
            self._quic.send_stream_data(stream_id, data, end_stream=fin)
        except BufferError:
            return False
        self.tx_bytes += len(data)
        return True

    def control_flushed(self) -> bool:
        """Every control byte written has left aiopquic's ring and nothing
        is in flight unacked."""
        if self._pending:
            return False
        sid = self.session.control_stream if self.session else None
        if sid is not None and self._quic.tx_data_ring_used(sid):
            return False
        return not self._quic.path_quality().get("bytes_in_transit")


class _Egress:
    """One subgroup in flight: its encoder and its stream per session,
    with the SNS id the stream opened under."""
    __slots__ = ("writer", "streams", "sns_of")

    def __init__(self, writer: SubgroupWriter):
        self.writer = writer
        self.streams: Dict[int, int] = {}
        self.sns_of: Dict[int, int] = {}


class _Cut:
    """A route move of a track: the subgroups that had begun by then, and
    the SNS id each session it touched held for them, None for none."""
    __slots__ = ("seen", "sets")

    def __init__(self, seen: Set[Tuple[int, int]],
                 sets: Dict[int, Optional[int]]):
        self.seen = seen
        self.sets = sets


class FabricTrack:
    """A track this node publishes (FabricNode.publish). Objects go to the
    sessions holding an SNS for it; a session gains a subgroup's stream
    only when that subgroup opens.

    A route move changes no SNS in use: subgroups that have begun stay on
    the sets they began with, later ones open under new sets."""

    def __init__(self, node: "FabricNode", origin: OriginTrack,
                 announced: bool = True,
                 encoding: int = DEFAULT_ENCODING):
        self.node = node
        self.origin = origin
        # publish() sent the track's announce; unpublish() withdraws it.
        self.announced = announced
        # Used while no announce of this node covers the track.
        self.default_encoding = encoding
        self._subgroups: Dict[Tuple[int, int], _Egress] = {}
        # Session id -> SNS a route move replaced, kept for the subgroups
        # begun under them.
        self._draining: Dict[int, List[NodeSet]] = {}
        self._drain_timers: Dict[Tuple[int, int], asyncio.TimerHandle] = {}
        # Route moves with an SNS in _draining, oldest first.
        self._cuts: List[_Cut] = []
        # (session id, stream id) -> (FabricHop, SNS id, (group, subgroup)
        # or None) of open hop streams.
        self._hop_streams: Dict[Tuple[int, int],
                                Tuple[Any, int, Any]] = {}
        # Set by a relay: the (group, subgroup)s whose first object it has;
        # whether a session's hop still has objects of some queued; and a
        # call when a session takes over subgroups begun elsewhere.
        self.begun: Optional[Callable[[], Set[Tuple[int, int]]]] = None
        self.queued: Optional[Callable[[int, Set[Tuple[int, int]]],
                                       bool]] = None
        self.on_take_over: Optional[Callable[[int, Set[Tuple[int, int]]],
                                             None]] = None
        # Streams the drain bound cut.
        self.drain_cut = 0
        self.objects = 0
        self.bytes = 0
        self.streams = 0
        self.datagrams = 0
        self.datagrams_dropped = 0

    @property
    def fullname_hash(self) -> int:
        return self.origin.fullname_hash

    @property
    def scope_id(self) -> int:
        return self.origin.scope_id

    @property
    def track(self) -> TrackKey:
        return self.origin.track

    @property
    def subscribed(self) -> bool:
        return bool(self.origin.sns)

    @property
    def encoding(self) -> int:
        """The encoding this node announced the track in: its objects
        are framed in it."""
        return self.node.origin_encoding(self.origin.namespace,
                                         self.origin.name,
                                         self.default_encoding,
                                         self.origin.scope_id)

    def _sessions(self) -> List[Tuple[int, "_PeerProtocol", int]]:
        out = []
        for sid, sns in list(self.origin.sns.items()):
            proto = self.node._protocols.get(sid)
            if proto is not None and not proto.terminated.is_set():
                out.append((sid, proto, sns.sns_id))
        return out

    async def write(self, group_id: int, subgroup_id: int, object_id: int,
                    payload: bytes, extensions=None) -> None:
        """One object, on one stream per subscribed session: written to
        every session first, then the backpressured ones awaited
        together, so one slow session does not hold up the others."""
        key = (group_id, subgroup_id)
        eg = self._subgroups.get(key)
        opening = eg is None
        if eg is None:
            eg = self._subgroups[key] = _Egress(SubgroupWriter(
                self.fullname_hash, group_id, subgroup_id,
                self.origin.priority, self.encoding))
        data = eg.writer.object(object_id, payload, extensions)
        self.objects += 1
        self.bytes += len(payload)
        waits = []
        if opening:
            for sid, proto, sns_id in self._sessions():
                stream = proto._quic.get_next_available_stream_id(True)
                head = DataHeader(DataType.NEW_STREAM, sns_id,
                                  self.fullname_hash, self.origin.priority,
                                  self.origin.ttl_ms, self.scope_id
                                  ).encode(_scoped(proto))
                eg.streams[sid] = stream
                eg.sns_of[sid] = sns_id
                self.streams += 1
                proto.tx_streams += 1
                wire = head + eg.writer.header + data
                if not proto.send_nowait(stream, wire):
                    waits.append(proto.send_drained(stream, wire))
        else:
            for sid, stream in list(eg.streams.items()):
                proto = self.node._protocols.get(sid)
                if proto is None or proto.terminated.is_set():
                    eg.streams.pop(sid, None)
                    continue
                if not proto.send_nowait(stream, data):
                    waits.append(proto.send_drained(stream, data))
        if waits:
            await _gather(waits)

    async def end_subgroup(self, group_id: int, subgroup_id: int, *,
                           end_of_group: Optional[int] = None,
                           reset: bool = False) -> None:
        """FIN the subgroup's streams, after an END_OF_GROUP status object
        with id `end_of_group` when given; or reset them."""
        eg = self._subgroups.pop((group_id, subgroup_id), None)
        if eg is None:
            return
        tail = b""
        if end_of_group is not None and not reset:
            tail = eg.writer.status(end_of_group, ObjectStatus.END_OF_GROUP)
        waits = []
        for sid, stream in eg.streams.items():
            proto = self.node._protocols.get(sid)
            if proto is None or proto.terminated.is_set():
                continue
            if reset:
                proto._quic.reset_stream(stream, 0)
            elif not proto.send_nowait(stream, tail, fin=True):
                waits.append(proto.send_drained(stream, tail, fin=True))
        if waits:
            await _gather(waits)

    def retiring(self, session_id: int) -> bool:
        """The session lost the track's SNS to a route move and only
        finishes the subgroups begun on it."""
        return (session_id in self._draining
                and session_id not in self.origin.sns)

    def sns_for(self, session_id: int,
                key: Optional[Tuple[int, int]]) -> Optional[int]:
        """The SNS id a (group, subgroup) opens under on a session; None
        when it is not sent there."""
        for cut in self._cuts:
            if key in cut.seen and session_id in cut.sets:
                return cut.sets[session_id]
        sns = self.origin.sns.get(session_id)
        return None if sns is None else sns.sns_id

    def _open_on(self, session_id: int) -> Set[int]:
        """SNS ids of the open streams on a session, ours and hops'."""
        ids = {eg.sns_of[session_id] for eg in self._subgroups.values()
               if session_id in eg.streams}
        ids.update(v[1] for (sid, _), v in self._hop_streams.items()
                   if sid == session_id)
        return ids

    def _hop_opened(self, hop, stream_id: int, sns_id: int, key) -> None:
        self._hop_streams[(hop.session_id, stream_id)] = (hop, sns_id, key)

    def _hop_ended(self, session_id: int, stream_id: int) -> None:
        self._hop_streams.pop((session_id, stream_id), None)

    def _cut(self, sets: Dict[int, Optional[NodeSet]]) -> None:
        """A route move replaced the SNS `sets` (None: the session had
        none). They go on for the subgroups begun by now."""
        seen = set(self._subgroups)
        seen.update(v[2] for v in self._hop_streams.values()
                    if v[2] is not None)
        if self.begun is not None:
            seen |= self.begun()
        self._cuts.append(_Cut(seen, {
            sid: None if sns is None else sns.sns_id
            for sid, sns in sets.items()}))
        now = asyncio.get_running_loop().time()
        for sid, sns in sets.items():
            if sns is not None:
                self._draining.setdefault(sid, []).append(sns)
                self._check_later(sid, sns.sns_id, now, now + DRAIN_MAX_S)

    def _check_later(self, session_id: int, sns_id: int, busy_at: float,
                     limit: float) -> None:
        self._drain_timers[(session_id, sns_id)] = \
            asyncio.get_running_loop().call_later(
                DRAIN_POLL_S, self._check_drain, session_id, sns_id,
                busy_at, limit)

    def _check_drain(self, session_id: int, sns_id: int, busy_at: float,
                     limit: float) -> None:
        """Withdraw a replaced SNS once unused for SNS_HOLD_S; past `limit`
        its streams end here."""
        self._drain_timers.pop((session_id, sns_id), None)
        now = asyncio.get_running_loop().time()
        if sns_id in self._open_on(session_id) or (
                self.queued is not None and any(
                    cut.sets.get(session_id) == sns_id
                    and self.queued(session_id, cut.seen)
                    for cut in self._cuts)):
            if now < limit:
                self._check_later(session_id, sns_id, now, limit)
            else:
                self._drain_expired(session_id, sns_id)
        elif now - busy_at < SNS_HOLD_S:
            self._check_later(session_id, sns_id, busy_at, limit)
        else:
            self._release(session_id, sns_id)

    def _held(self, session_id: int, sns_id: int) -> Optional[NodeSet]:
        return next((sns for sns in self._draining.get(session_id, ())
                     if sns.sns_id == sns_id), None)

    def _drain_expired(self, session_id: int, sns_id: int) -> None:
        """Past the bound. Nodes still served on the session keep the
        streams; a set of moved nodes only is cut, and their new session
        goes on with its subgroups."""
        sns = self._held(session_id, sns_id)
        if sns is None:
            return
        current = self.origin.sns.get(session_id)
        stay = [n for n in sns.nodes
                if current is not None and n in current.nodes]
        if stay:
            self._resize(session_id, sns, stay)
            self._check_later(session_id, sns_id,
                              asyncio.get_running_loop().time(), math.inf)
            return
        cut = self._end_streams(session_id, sns_id, reset=True)
        self.drain_cut += cut
        log.warning(f"MESH: track 0x{self.fullname_hash:016x} session "
                    f"{session_id}: {cut} stream(s) still open "
                    f"{DRAIN_MAX_S:g} s after its subscribers moved; reset")
        self._take_over(session_id, sns)
        self._release(session_id, sns_id)

    def _end_streams(self, session_id: int, sns_id: int,
                     reset: bool = False) -> int:
        """End the streams opened under one SNS of a session: our own with
        a FIN or a reset, a hop's with a reset."""
        proto = self.node._protocols.get(session_id)
        live = proto is not None and not proto.terminated.is_set()
        n = 0
        for eg in self._subgroups.values():
            if eg.sns_of.get(session_id) != sns_id:
                continue
            del eg.sns_of[session_id]
            stream = eg.streams.pop(session_id, None)
            if stream is None:
                continue
            n += 1
            if live and reset:
                proto._quic.reset_stream(stream, 0)
            elif live:
                self.node._spawn(proto.send_data(stream, b"", fin=True))
        for (sid, stream), (hop, held, _) in list(self._hop_streams.items()):
            if sid == session_id and held == sns_id:
                n += 1
                self._hop_streams.pop((sid, stream), None)
                if live:
                    hop.stream_reset(stream)
        return n

    def _take_over(self, session_id: int, sns: NodeSet) -> None:
        """`session_id` no longer finishes the subgroups begun under `sns`:
        the sessions its nodes are on now go on with them."""
        for cut in self._cuts:
            if cut.sets.get(session_id) != sns.sns_id:
                continue
            cut.sets[session_id] = None
            for sid, now in self.origin.sns.items():
                if (cut.sets.get(sid, -1) is None
                        and set(now.nodes) & set(sns.nodes)):
                    del cut.sets[sid]
                    if self.on_take_over is not None:
                        self.on_take_over(sid, cut.seen)

    def _resize(self, session_id: int, sns: NodeSet, nodes) -> None:
        """Advertise a replaced SNS with fewer nodes."""
        less = NodeSet(sns.sns_id, sns.priority, tuple(sorted(nodes)))
        held = self._draining[session_id]
        held[held.index(sns)] = less
        self.node._send_sns(self, session_id, less)

    def _prune(self, nodes: Set[int]) -> None:
        """Replaced SNS keep no node that has unsubscribed (not in
        `nodes`)."""
        for sid, held in list(self._draining.items()):
            for sns in list(held):
                stay = [n for n in sns.nodes if n in nodes]
                if len(stay) == len(sns.nodes):
                    continue
                if stay:
                    self._resize(sid, sns, stay)
                else:
                    self._end_streams(sid, sns.sns_id)
                    self._release(sid, sns.sns_id)

    def _forget(self, session_id: int, sns_id: int) -> Optional[NodeSet]:
        sns = self._held(session_id, sns_id)
        if sns is None:
            return None
        held = self._draining[session_id]
        held.remove(sns)
        if not held:
            del self._draining[session_id]
        timer = self._drain_timers.pop((session_id, sns_id), None)
        if timer is not None:
            timer.cancel()
        for cut in self._cuts:
            if cut.sets.get(session_id) == sns_id:
                del cut.sets[session_id]
        self._cuts = [cut for cut in self._cuts
                      if any(i is not None for i in cut.sets.values())]
        return sns

    def _release(self, session_id: int, sns_id: int) -> None:
        sns = self._forget(session_id, sns_id)
        if sns is not None:
            self.node._withdraw_sns(self, session_id, sns)

    def _session_lost(self, session_id: int) -> None:
        """A session that finishes nothing more: the sessions its moved
        nodes are on now go on with the subgroups begun on it."""
        for sns in list(self._draining.get(session_id, ())):
            self._take_over(session_id, sns)
            self._forget(session_id, sns.sns_id)

    def datagram(self, group_id: int, object_id: int, payload: bytes,
                 extensions=None, end_of_group: bool = False) -> int:
        """One object as a datagram to each subscribed session; returns the
        sessions it was queued on. A full datagram ring drops it."""
        inner = encode_datagram(self.fullname_hash, group_id, object_id,
                                payload, extensions, self.origin.priority,
                                end_of_group, encoding=self.encoding)
        self.objects += 1
        self.bytes += len(payload)
        sent = 0
        for _, proto, sns_id in self._sessions():
            head = DataHeader(DataType.DATAGRAM, sns_id, self.fullname_hash,
                              scope_id=self.scope_id).encode(_scoped(proto))
            if proto._quic.send_datagram_frame(head + inner):
                sent += 1
                self.datagrams += 1
                proto.tx_datagrams += 1
            else:
                self.datagrams_dropped += 1
        return sent

    def _drop_session(self, session_id: int) -> None:
        """End this track's streams on a session that lost its SNS: its own
        with a FIN, a hop's with a reset."""
        self._session_lost(session_id)
        for sns_id in self._open_on(session_id):
            self._end_streams(session_id, sns_id)


def _is_direct(session: PeerSession, node_id: int) -> bool:
    """The session's peer is the node itself."""
    return session.remote is not None and session.remote.node_id == node_id


def _scoped(proto: "_PeerProtocol") -> bool:
    """The connection carries scope IDs."""
    return proto.session is None or proto.session.scoped


async def _gather(waits: List) -> None:
    """Await every write; the first failure is raised once all end."""
    results = await asyncio.gather(*waits, return_exceptions=True)
    for r in results:
        if isinstance(r, BaseException):
            raise r


class RxTrack:
    """A track this node receives (FabricNode.receive): TrackStats for
    objects, loss, dups and latency; stream ends; the NEW_STREAM header
    to first object gap."""

    def __init__(self, namespace: Tuple[bytes, ...], name: bytes,
                 verify_every: int = 0, scope_id: int = 0, **stats_kw):
        self.namespace = namespace
        self.name = name
        self.scope_id = scope_id
        self.fullname_hash = track_hashes(namespace, name).fullname
        self.stats = TrackStats(**stats_kw)
        self.check = PayloadCheck(verify_every) if verify_every else None
        self.ends: Counter = Counter()
        self.statuses: Counter = Counter()
        self.per_session: Counter = Counter()
        self.datagrams = 0
        self.header_gap_ms: List[float] = []
        self._open: Set[Tuple[int, Optional[int]]] = set()

    @property
    def track(self) -> TrackKey:
        return self.scope_id, self.fullname_hash

    def on_object(self, where: Inbound,
                  obj: Union[StreamObject, DatagramObject]) -> None:
        if obj.status != ObjectStatus.NORMAL:
            self.statuses[obj.status.name] += 1
            return
        self.per_session[where.session.id] += 1
        t_us = where.stamp[1] // 1000
        if isinstance(obj, DatagramObject):
            self.datagrams += 1
            self.stats.on_object(obj, len(obj.payload), t_us, obj.group_id)
        else:
            key = (where.session.id, where.stream_id)
            if key not in self._open and where.header_stamp is not None:
                self._open.add(key)
                if len(self.header_gap_ms) < HEADER_GAP_SAMPLES:
                    self.header_gap_ms.append(
                        (where.stamp[0] - where.header_stamp[0]) / 1e6)
            self.stats.on_object(obj, len(obj.payload), t_us, obj.group_id,
                                 obj.subgroup_id)
        if self.check is not None:
            self.check(obj.group_id, obj.object_id, obj.payload)

    def on_stream_end(self, session_id: int, stream_id: int, how: str) -> None:
        self.ends[how] += 1
        self._open.discard((session_id, stream_id))


class FabricNode:
    """A moq-fabric node: dial `peers`, listen on `port` (0: do not). A
    leaf (metric 2^32, type STUB) unless `transit`, which forwards for
    other nodes (metric 100, type EDGE, by default)."""

    def __init__(self, *, node_id: Optional[int] = None,
                 label: str = DEFAULT_LABEL, metric: Optional[int] = None,
                 node_type: Optional[int] = None,
                 peers: Sequence[Tuple[str, int]] = (),
                 bind: Optional[str] = None, port: int = 0,
                 cert: Optional[str] = None, key: Optional[str] = None,
                 keep_alive_interval: Optional[float] = KEEPALIVE_S,
                 idle_timeout: float = IDLE_TIMEOUT_S,
                 redial_interval: float = REDIAL_INTERVAL_S,
                 connect_timeout: float = CONNECT_TIMEOUT_S,
                 engine: Optional[QuicClientEngine] = None,
                 transit: bool = False,
                 subscribe_seq_file: Optional[str] = None,
                 event_ring: Optional[int] = None,
                 clock: Callable[[], Stamp] = now_stamp):
        if metric is None:
            metric = DEFAULT_NODE_METRIC if transit else LEAF_METRIC
        if node_type is None:
            node_type = NodeType.EDGE if transit else NodeType.STUB
        self.local = NodeInfo(node_id or fresh_node_id(label), node_type,
                              label, 0.0, 0.0, metric)
        self.peers = [(h, int(p)) for h, p in peers]
        self.bind = bind
        self.port = port
        self.cert = cert
        self.key = key
        self.keep_alive_interval = keep_alive_interval or None
        self.idle_timeout = idle_timeout
        self.redial_interval = redial_interval
        self.connect_timeout = connect_timeout
        self.clock = clock
        self.start_mono_ns, self.start_unix_ns = clock()
        self.last_rx_mono_ns = self.start_mono_ns
        self.sessions: Dict[int, PeerSession] = {}
        # Events numbered by "event_seq" from 1: the first MAX_EVENTS, or
        # with `event_ring` the latest that many.
        self.events: Union[List[dict], Deque[dict]] = (
            [] if event_ring is None else deque(maxlen=event_ring))
        self.events_dropped = 0
        self.event_seq = 0
        self.dial_failures: Counter = Counter()
        # Control counts of sessions dropped from self.sessions.
        self._ctrl_dropped: Dict[str, Any] = {
            "rx_msgs": Counter(), "tx_msgs": Counter(),
            "rx_bytes": 0, "tx_bytes": 0}
        # Our own state, by AnnounceInfo.key and by track.
        self._announces: Dict[AnnounceKey, AnnounceInfo] = {}
        self._subscribes: Dict[TrackKey, SubscribeInfo] = {}
        self._origins: Dict[TrackKey, FabricTrack] = {}
        self._rx: Dict[TrackKey, RxTrack] = {}
        # Track -> pull() sink; the sessions decode these tracks.
        self._sinks: Dict[TrackKey, Any] = {}
        # Track -> namespace of each pulled track.
        self._pull_ns: Dict[TrackKey, Tuple[bytes, ...]] = {}
        # Encodings resolved from learned announces (by track) and from our
        # own (by (scope, namespace, name)); cleared when those change.
        self._rx_encoding: Dict[TrackKey, int] = {}
        self._tx_encoding: Dict[Tuple[int, Tuple[bytes, ...], bytes],
                                int] = {}
        # Track -> (epoch, seq) last sent for our own subscribe, kept for
        # the process; with a label-derived id also on disk.
        self._last_seq: Dict[TrackKey, Tuple[int, int]] = {}
        if subscribe_seq_file is None and self.node_id == libstdcxx_hash(
                label.encode()):
            subscribe_seq_file = subscribe_seq_path(label, cert)
        self.subscribe_seq_file = subscribe_seq_file or None
        if self.subscribe_seq_file:
            self._last_seq.update(load_subscribe_seqs(self.subscribe_seq_file))
        # Learned announces and subscribes across sessions: present while
        # any session holds them.
        self._remote_announces: Dict[AnnounceKey, AnnounceInfo] = {}
        self._remote_subscribes: Dict[LearnedKey, SubscribeInfo] = {}
        # Called for each received object of a receive() track.
        self.object_hook: Optional[Callable[[Inbound, Any, RxTrack],
                                            None]] = None
        # (announce, True) when the first session learns it, (announce,
        # False) when the last one loses it.
        self.on_announce: Optional[Callable[[AnnounceInfo, bool],
                                            None]] = None
        # (subscribe, True) when first learned or its body changes,
        # (subscribe, False) when the last session loses it.
        self.on_subscribe: Optional[Callable[[SubscribeInfo, bool],
                                             None]] = None
        # (track, session id, SNS) after each SNS_ADV of a published
        # track: a new id is a gain, the same id a member change;
        # (track, session id, None) after its loss.
        self.on_sns: Optional[Callable[[FabricTrack, int,
                                        Optional[NodeSet]], None]] = None
        # Dials share one client transport thread.
        self._engine = engine
        self._own_engine = engine is None
        # Session id -> configured metric (set_session_metric).
        self._session_metric: Dict[int, int] = {}
        self.transit: Optional[Transit] = Transit(self) if transit else None
        # Channels this node opens or ends; a leaf refuses channels.
        self.channels: Optional[NodeChannels] = (
            NodeChannels(self) if transit else None)
        self._tasks: Set[asyncio.Task] = set()
        self._protocols: Dict[int, _PeerProtocol] = {}
        self._next_session = 1
        # (host, port) -> its dial loop.
        self._dials: Dict[Tuple[str, int], asyncio.Task] = {}
        # (host, port) -> metric set by add_peer / set_peer_metric.
        self._peer_metric: Dict[Tuple[str, int], int] = {}
        # Peers added while accepted from their host: dialed once a
        # session accepted from that host closes.
        self._redial: Set[Tuple[str, int]] = set()
        self._started = False
        self._server = None
        self._stopping = False
        self._changed = asyncio.Event()

    @property
    def node_id(self) -> int:
        return self.local.node_id

    def listen_text(self) -> Optional[str]:
        if not self.port:
            return None
        return _addr_text(self.bind or "*", self.port)

    # -- lifecycle ---------------------------------------------------

    async def start(self) -> None:
        log.info(f"MESH: node {node_id_format(self.node_id)} "
                 f"contact={self.local.contact!r} metric={self.local.metric} "
                 f"listen={self.listen_text() or 'off'} "
                 f"peers={','.join(_addr_text(h, p) for h, p in self.peers) or '-'}")
        self._record("start", node=node_id_format(self.node_id),
                     node_int=self.node_id, contact=self.local.contact)
        if self.port:
            if self.cert is None or self.key is None:
                raise ValueError("listening needs cert and key")
            cfg = self._quic_config(client=False)
            cfg.load_cert_chain(self.cert, self.key)
            # aiopquic takes host None (all interfaces); it annotates str.
            self._server = await quic_serve(
                self.bind,  # ty: ignore[invalid-argument-type]
                self.port, configuration=cfg,
                create_protocol=functools.partial(self._new_protocol,
                                                  dialer=False))
        self._started = True
        for host, port in self.peers:
            self._start_dial(host, port)

    async def stop(self) -> None:
        if self._stopping:
            return
        await self.withdraw_originated()
        # From here nothing is recomputed or propagated: every session
        # closes at once and peers learn the loss from the close.
        self._stopping = True
        protos = list(self._protocols.values())
        for proto in protos:
            proto.close()
        if protos:
            waits = [asyncio.ensure_future(p.terminated.wait())
                     for p in protos]
            _, pending = await asyncio.wait(waits, timeout=1.0)
            for w in pending:
                w.cancel()
        dials = list(self._dials.values())
        for task in dials:
            task.cancel()
        await asyncio.gather(*dials, return_exceptions=True)
        if self._server is not None:
            self._server.close()
            self._server = None
        for session in list(self.sessions.values()):
            if session.state != "closed":
                self._close_session(session, "node stopped")
        if self.channels is not None:
            self.channels.close()
        if self._own_engine and self._engine is not None:
            self._engine.close()
            self._engine = None
        self._record("stop")

    async def __aenter__(self) -> "FabricNode":
        await self.start()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.stop()

    def _quic_config(self, client: bool, host: str = "") -> QuicConfiguration:
        cfg = QuicConfiguration(alpn_protocols=list(ALPNS), is_client=client,
                                idle_timeout=self.idle_timeout,
                                keep_alive_interval=self.keep_alive_interval,
                                max_streams_bidi=MAX_STREAMS_BIDI,
                                max_streams_uni=MAX_STREAMS_UNI,
                                max_stream_data=MAX_STREAM_DATA,
                                max_data=MAX_DATA)
        if client:
            # moq-fabric never verifies certificates.
            cfg.verify_mode = ssl.CERT_NONE
            cfg.server_name = _sni(host)
        return cfg

    def _new_protocol(self, quic, stream_handler=None, **kw) -> _PeerProtocol:
        return _PeerProtocol(quic, stream_handler, node=self, **kw)

    async def _dial_loop(self, host: str, port: int) -> None:
        peer = _addr_text(host, port)
        failing = False
        while not self._stopping:
            try:
                await self._dial_once(host, port, peer)
                failing = False
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.dial_failures[peer] += 1
                if not failing:
                    log.info(f"MESH: dial {peer} failed: "
                             f"{type(e).__name__}: {e}; retrying every "
                             f"{self.redial_interval:g} s")
                    self._record("dial_failed", peer=peer,
                                 error=f"{type(e).__name__}: {e}")
                else:
                    log.debug(f"MESH: dial {peer} failed again: {e}")
                failing = True
            if self._stopping:
                break
            await asyncio.sleep(self.redial_interval)

    async def _dial_once(self, host: str, port: int, peer: str) -> None:
        factory = functools.partial(self._new_protocol, dialer=True,
                                    peer=peer, dial_start=self.clock(),
                                    dial_key=(host, port))
        async with asyncio.timeout(self.connect_timeout) as limit:
            if self._engine is None:
                self._engine = QuicClientEngine()
            async with quic_connect(host, port,
                                    configuration=self._quic_config(True, host),
                                    create_protocol=factory,
                                    engine=self._engine) as conn:
                limit.reschedule(None)
                await cast(_PeerProtocol, conn).terminated.wait()

    # -- QUIC events -------------------------------------------------

    def _on_quic_up(self, proto: _PeerProtocol,
                    alpn: Optional[str] = None) -> None:
        sid = self._next_session
        self._next_session += 1
        peer = proto.peer
        if peer is None:
            addr = proto._quic.peer_address()
            peer = _addr_text(*addr) if addr else "?"
        session = PeerSession(self.local, dialer=proto.dialer,
                              session_id=sid, peer=peer, clock=self.clock,
                              start=proto.dial_start, on_event=self._event,
                              alpn=alpn)
        session.decode = self._sinks
        session.encoding_of = self.inner_encoding
        session.on_object = self._on_object
        session.on_stream_end = self._on_stream_end
        if self.transit is None:
            session.on_channel = self._refuse_channel
        proto.session = session
        if not proto.dialer:
            addr = proto._quic.peer_address()
            proto.accepted_host = addr[0] if addr else None
        self.sessions[sid] = session
        self._protocols[sid] = proto
        log.debug(f"MESH: QUIC up {session.tag} alpn={session.alpn} "
                  f"origin={'dialed' if proto.dialer else 'accepted'}")
        self._record("quic_up", session,
                     origin="dialed" if proto.dialer else "accepted",
                     alpn=session.alpn)
        if proto.dialer:
            session.start(proto._quic.get_next_available_stream_id(False))
            self._flush(proto)

    def _on_stream_data(self, proto: _PeerProtocol,
                        event: StreamDataReceived) -> None:
        session = proto.session
        if session is None or session.state == "closed":
            return
        if event.stream_id & 2:
            if self.transit is not None:
                self.transit.stream_data(session, event.stream_id,
                                         bytes(event.data), event.end_stream)
            events = session.stream_data(event.stream_id, event.data,
                                         event.end_stream)
        else:
            self.last_rx_mono_ns = self.clock()[0]
            events = session.control_data(event.stream_id, event.data)
        self._apply(session, events)
        self._flush(proto)

    def _on_stream_reset(self, proto: _PeerProtocol,
                         event: StreamReset) -> None:
        if proto.session is not None:
            if self.transit is not None:
                self.transit.stream_reset(proto.session, event.stream_id,
                                          event.error_code)
            proto.session.stream_reset(event.stream_id)

    def _on_stop_sending(self, proto: _PeerProtocol,
                         event: StopSendingReceived) -> None:
        if proto.session is not None and self.transit is not None:
            self.transit.stream_stopped(proto.session, event.stream_id)
            self.channels.stopped(proto.session.id, event.stream_id)

    def _refuse_channel(self, session: PeerSession, stream_id: int) -> None:
        """This node serves no channels: the sender is told to stop."""
        log.debug(f"MESH: {session.tag} node channel {stream_id} refused")
        self.stop_stream(session.id, stream_id)

    def stop_stream(self, session_id: int, stream_id: int) -> None:
        """Ask a peer to stop a stream it sends."""
        proto = self._protocols.get(session_id)
        if proto is None or proto.terminated.is_set():
            return
        try:
            proto._quic.stop_stream(stream_id, 0)
        except (AssertionError, AttributeError, BufferError,
                ConnectionError) as e:
            log.debug(f"MESH: stream {stream_id} stop: {e!r}")

    def _on_datagram(self, proto: _PeerProtocol,
                     event: DatagramFrameReceived) -> None:
        if proto.session is not None:
            if self.transit is not None:
                self.transit.datagram(proto.session, bytes(event.data))
            self._apply(proto.session, proto.session.datagram(event.data))

    def _on_terminated(self, proto: _PeerProtocol,
                       event: ConnectionTerminated) -> None:
        session = proto.session
        if session is None or session.state == "closed":
            return
        reason = f"code {event.error_code}"
        if event.local_reason:
            reason += f" {event.local_reason}"
        if event.reason_phrase:
            reason += f" {event.reason_phrase!r}"
        self._close_session(session, reason)

    def _flush(self, proto: _PeerProtocol) -> None:
        if proto.session is None:
            return
        for data in proto.session.take_output():
            proto.write_control(data)

    def _apply(self, session: PeerSession, events: List[SessionEvent]) -> None:
        for ev in events:
            self._event(session, ev)

    def _event(self, session: PeerSession, ev: SessionEvent) -> None:
        if ev.kind == "connected":
            self.sample_srtt(session)
            log.info(f"MESH: connected {session.tag} proto={session.alpn} "
                     f"origin={'dialed' if session.dialer else 'accepted'} "
                     f"{describe(ev.body)} connect_ms={session.connect_ms}")
            self._sync(session)
        elif ev.kind == "connect_error":
            log.warning(f"MESH: {session.tag} CONNECT refused, "
                        f"code {ev.body.code}; closing, to redial")
        self._record(ev.kind, session, ev.stamp, **event_fields(ev))
        if ev.kind == "connect_error":
            proto = self._protocols.get(session.id)
            if proto is not None:
                proto.close()
            return
        if ev.kind == "connected":
            metric = self._configured_metric(session)
            if metric is not None:
                self.set_session_metric(session.id, metric)
        if ev.kind in ("announce", "announce_withdrawn"):
            self._learned_announce(ev.body)
        elif ev.kind in ("subscribe", "subscribe_withdrawn"):
            self._drop_withdrawn(session, ev)
            self._learned_subscribe(ev.body)
        if ev.kind in ("subscribe", "subscribe_withdrawn"):
            track = self._origins.get(ev.body.track)
            if track is not None:
                self._reconcile(track)
        elif ev.kind in ("connected", "node", "node_withdrawn"):
            for track in list(self._origins.values()):
                self._reconcile(track)
        if self.transit is not None and not self._stopping:
            self.transit.on_event(session, ev)

    def _held(self, table: str, key: LearnedKey) -> List[Any]:
        """The bodies of `key` the sessions hold."""
        out = []
        for s in self.sessions.values():
            rec = getattr(s, table).get(key)
            if rec is not None:
                out.append(rec.body)
        return out

    def _learned_announce(self, ann: AnnounceInfo) -> None:
        key = ann.key
        held = bool(self._held("announces", key))
        known = key in self._remote_announces
        if held and not known:
            self._remote_announces[key] = ann
            self._rx_encoding.clear()
            if self.on_announce is not None:
                self.on_announce(ann, True)
        elif known and not held:
            gone = self._remote_announces.pop(key)
            self._rx_encoding.clear()
            if self.on_announce is not None:
                self.on_announce(gone, False)

    def _learned_subscribe(self, sub: SubscribeInfo) -> None:
        key = sub.key
        held = self._held("subscribes", key)
        known = self._remote_subscribes.get(key)
        if held:
            # The newest by seq; an older copy on another path is not a change.
            best = held[0]
            for body in held[1:]:
                if seq_newer(body.seq, best.seq):
                    best = body
            if known is None or (best != known and (
                    best.epoch != known.epoch
                    or seq_newer(best.seq, known.seq))):
                self._remote_subscribes[key] = best
                if self.on_subscribe is not None:
                    self.on_subscribe(best, True)
        elif known is not None:
            del self._remote_subscribes[key]
            if self.on_subscribe is not None:
                self.on_subscribe(known, False)

    def _drop_withdrawn(self, session: PeerSession, ev: SessionEvent) -> None:
        """Drop the copies of a subscribe its subscriber has withdrawn: a
        peer that had the withdraw from us sends none back. The withdraw
        is at the next seq; one at the copy's own seq is from a peer that
        lost the subscriber, and ends that peer's copy only."""
        sub = ev.body
        if ev.kind == "subscribe":
            if self.transit is not None and self.transit.withdrew(sub) \
                    and not _is_direct(session, sub.source):
                del session.subscribes[sub.key]
            return
        for s in self.sessions.values():
            rec = s.subscribes.get(sub.key)
            if (rec is not None and rec.body.epoch == sub.epoch
                    and seq_newer(sub.seq, rec.body.seq)
                    and not _is_direct(s, sub.source)):
                del s.subscribes[sub.key]

    def _sync(self, session: PeerSession) -> None:
        """A new session gets our own announces and subscribes only."""
        for ann in announce_order(self._announces.values()):
            session.send(MsgType.ANNOUNCE_INFO_ADV, ann)
        for sub in self._subscribes.values():
            session.send(MsgType.SUBSCRIBE_INFO_ADV, sub)

    def _close_session(self, session: PeerSession, reason: str) -> None:
        anns = [rec.body for rec in session.announces.values()]
        subs = [rec.body for rec in session.subscribes.values()]
        nodes = list(session.nodes)
        ev = session.close(reason)
        log.info(f"MESH: closed {session.tag} proto={session.alpn} "
                 f"node={node_id_format(session.remote.node_id) if session.remote else '-'} "
                 f"{ev.note}")
        self._record("closed", session, ev.stamp, note=ev.note)
        proto = self._protocols.pop(session.id, None)
        for ann in anns:
            self._learned_announce(ann)
        for sub in subs:
            self._learned_subscribe(sub)
        self._session_metric.pop(session.id, None)
        if self.channels is not None:
            self.channels.session_closed(session.id)
        if not self._stopping:
            if self.transit is not None:
                self.transit.session_closed(session, nodes)
            for track in list(self._origins.values()):
                self._reconcile(track)
                track._session_lost(session.id)
            if proto is not None and proto.accepted_host is not None:
                self._dial_remembered(proto.accepted_host)
        closed = [s for s in self.sessions.values() if s.state == "closed"]
        for old in closed[:-MAX_CLOSED_SESSIONS]:
            dropped = self._ctrl_dropped
            dropped["rx_msgs"].update(old.rx_msgs)
            dropped["tx_msgs"].update(old.tx_msgs)
            dropped["rx_bytes"] += old.rx_ctrl_bytes
            dropped["tx_bytes"] += old.tx_ctrl_bytes
            del self.sessions[old.id]

    def _record(self, kind: str, session: Optional[PeerSession] = None,
                stamp: Optional[Stamp] = None, **fields) -> None:
        mono, unix = stamp or self.clock()
        self.event_seq += 1
        ev = {"event_seq": self.event_seq,
              "t_ms": round((mono - self.start_mono_ns) / 1e6, 3),
              "t_unix_ns": unix, "kind": kind}
        if session is not None:
            ev["session"] = session.id
            ev["peer"] = session.peer
            if session.remote is not None:
                ev["remote_node"] = node_id_format(session.remote.node_id)
                ev["remote_contact"] = session.remote.contact
        ev.update(fields)
        events = self.events
        if isinstance(events, deque):
            if len(events) == events.maxlen:
                self.events_dropped += 1
            events.append(ev)
        elif len(events) < MAX_EVENTS:
            events.append(ev)
        else:
            self.events_dropped += 1
        self._changed.set()

    def record(self, kind: str, session: Optional[PeerSession] = None,
               **fields) -> None:
        """Add an event of the caller's to the log."""
        self._record(kind, session, **fields)

    def events_since(self, seq: int, limit: int) -> List[dict]:
        """Up to `limit` events held with an event_seq above `seq`, oldest
        first."""
        events = self.events
        if not events:
            return []
        start = max(0, seq - events[0]["event_seq"] + 1)
        return list(itertools.islice(events, start, start + limit))

    def _spawn(self, coro) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _on_object(self, where: Inbound, obj) -> None:
        sink = self._sinks.get(where.track)
        if sink is None:
            return
        sink.on_object(where, obj)
        if self.object_hook is not None and isinstance(sink, RxTrack):
            self.object_hook(where, obj, sink)

    def _on_stream_end(self, session: PeerSession, track: TrackKey,
                       stream_id: int, how: str) -> None:
        sink = self._sinks.get(track)
        if sink is not None:
            sink.on_stream_end(session.id, stream_id, how)

    def _reconcile(self, track: FabricTrack) -> None:
        """Send the SNS changes the track's subscribers call for. Where a
        route move added or took a node, the session gets a new SNS and
        keeps the old one for what has begun (FabricTrack._cut)."""
        before = dict(track.origin.sns)
        changes = reconcile(track.origin, self.connected(), self.node_id,
                            lambda s: s.next_sns_id(),
                            cost=self._session_cost)
        live = {s.id for s in self.connected()}
        now = {n: sid for sid, sns in track.origin.sns.items()
               for n in sns.nodes}
        if track._draining:
            track._prune(set(now))
        moved = {n for sid, sns in before.items() if sid in live
                 for n in sns.nodes if now.get(n, sid) != sid}
        kept: Dict[int, Optional[NodeSet]] = {}
        for i, ch in enumerate(changes):
            old = before.get(ch.session_id)
            was = set(old.nodes) if old is not None else set()
            new = set() if ch.withdraw else set(ch.sns.nodes)
            if ch.session_id not in live or not moved & (was ^ new):
                continue
            kept[ch.session_id] = old
            if old is not None and not ch.withdraw:
                sns = NodeSet(self.sessions[ch.session_id].next_sns_id(),
                              ch.sns.priority, ch.sns.nodes)
                track.origin.sns[ch.session_id] = sns
                changes[i] = ch._replace(sns=sns)
        if kept:
            track._cut(kept)
        for ch in changes:
            if not ch.withdraw:
                self._send_sns(track, ch.session_id, ch.sns)
                if self.on_sns is not None:
                    self.on_sns(track, ch.session_id, ch.sns)
            elif ch.session_id in kept:
                # FabricTrack._release() withdraws it.
                continue
            elif ch.session_id in live and ch.session_id in track._draining:
                track._end_streams(ch.session_id, ch.sns.sns_id)
                self._withdraw_sns(track, ch.session_id, ch.sns)
            else:
                track._drop_session(ch.session_id)
                self._withdraw_sns(track, ch.session_id, ch.sns)

    def _send_sns(self, track: FabricTrack, session_id: int,
                  sns: NodeSet) -> None:
        session = self.sessions.get(session_id)
        self._record("sns_originated", session, scope=track.scope_id,
                     hash=f"0x{track.fullname_hash:016x}", sns=sns.sns_id,
                     nodes=[node_id_format(n) for n in sns.nodes])
        if session is not None and session.state == "connected":
            session.send(MsgType.SNS_ADV, sns)
            self._flush(self._protocols[session_id])

    def _withdraw_sns(self, track: FabricTrack, session_id: int,
                      sns: NodeSet) -> None:
        """SNS_WD; on_sns(None) unless the session holds another SNS of
        the track."""
        session = self.sessions.get(session_id)
        self._record("sns_withdrawn_originated", session,
                     scope=track.scope_id,
                     hash=f"0x{track.fullname_hash:016x}", sns=sns.sns_id,
                     nodes=[node_id_format(n) for n in sns.nodes])
        log.info(f"MESH: track 0x{track.fullname_hash:016x} session "
                 f"{session_id}: sns {sns.sns_id} withdrawn")
        if session is not None and session.state == "connected":
            session.send(MsgType.SNS_WD, sns)
            self._flush(self._protocols[session_id])
        if (self.on_sns is not None and session_id not in track.origin.sns
                and not track.retiring(session_id)):
            self.on_sns(track, session_id, None)

    # -- session metrics ---------------------------------------------

    def advertised_metric(self, session_id: int) -> int:
        """The metric this node advertises on a session: the node metric,
        or a higher one set for the session."""
        return max(self.local.metric,
                   self._session_metric.get(session_id, 0))

    def _session_cost(self, session: PeerSession) -> int:
        """Extra cost of egress on a session, as moq-fabric ranks it."""
        return self.advertised_metric(session.id) - self.local.metric

    def set_session_metric(self, session_id: int, metric: int) -> None:
        """Set one session's metric (moq-fabric set-peer-metric): routes
        are re-ranked, and the session's peer gets this node, and with
        transit the nodes it reaches, at the advertised metric."""
        before = self.advertised_metric(session_id)
        self._session_metric[session_id] = metric
        if self.advertised_metric(session_id) == before:
            return
        if self.transit is not None:
            self.transit.reselect()
        for track in list(self._origins.values()):
            self._reconcile(track)
        session = self.sessions.get(session_id)
        if session is None or session.state != "connected":
            return
        log.info(f"MESH: {session.tag} metric "
                 f"{self.advertised_metric(session_id)} (was {before})")
        self._record("metric", session,
                     metric=self.advertised_metric(session_id), was=before)
        session.send(MsgType.NODE_INFO_ADV, dataclasses.replace(
            self.local, metric=self.advertised_metric(session_id)))
        self._flush(self._protocols[session_id])
        if self.transit is not None:
            self.transit.sync_nodes(session)

    # -- peers -------------------------------------------------------

    def _start_dial(self, host: str, port: int) -> None:
        task = self._dials.get((host, port))
        if task is None or task.done():
            self._dials[(host, port)] = asyncio.ensure_future(
                self._dial_loop(host, port))

    def _sessions_of(self, host: str, port: int,
                     loose: bool = True) -> List[PeerSession]:
        """Live sessions to a peer: the dial of (host, port), or accepted
        from that address. With `loose` and none exact, the one session
        from that host on another port (an accepted peer dials from an
        ephemeral one); ValueError naming them when the host has several
        sessions or dialed peers."""
        exact, same_host = [], []
        for sid, proto in self._protocols.items():
            session = self.sessions.get(sid)
            if session is None or session.state == "closed":
                continue
            addr = (proto.dial_key if proto.dialer
                    else proto._quic.peer_address())
            if not addr or addr[0] != host:
                continue
            (exact if addr[1] == port else same_host).append((session, addr))
        if exact or not loose:
            return [s for s, _ in exact]
        others = {tuple(a) for _, a in same_host}
        others.update(k for k in self.peers if k[0] == host)
        if len(others) > 1:
            names = ", ".join(sorted(_addr_text(*a) for a in others))
            raise ValueError(f"{_addr_text(host, port)} matches no peer "
                             f"exactly; {host} has several: {names}")
        return [s for s, _ in same_host]

    def _configured_metric(self, session: PeerSession) -> Optional[int]:
        proto = self._protocols.get(session.id)
        if proto is None:
            return None
        if proto.dialer and proto.dial_key is not None:
            return self._peer_metric.get(proto.dial_key)
        addr = proto._quic.peer_address()
        if not addr:
            return None
        if (addr[0], addr[1]) in self._peer_metric:
            return self._peer_metric[(addr[0], addr[1])]
        hits = [m for (h, _), m in self._peer_metric.items() if h == addr[0]]
        return hits[0] if len(hits) == 1 else None

    def _accepted_from(self, host: str) -> List[PeerSession]:
        out = []
        for sid, proto in self._protocols.items():
            session = self.sessions.get(sid)
            if (session is not None and session.state != "closed"
                    and proto.accepted_host == host):
                out.append(session)
        return out

    def _dial_remembered(self, host: str) -> None:
        """A session accepted from `host` closed: dial the peers added
        while it was up."""
        for key in sorted(k for k in self._redial if k[0] == host):
            self._redial.discard(key)
            if key in self.peers:
                continue
            log.info(f"MESH: dialing peer {_addr_text(*key)}, its "
                     f"accepted session closed")
            self.peers.append(key)
            if self._started:
                self._start_dial(*key)

    def add_peer(self, host: str, port: int = DEFAULT_PORT,
                 metric: Optional[int] = None) -> bool:
        """Dial a peer, re-dialing after a close. False, changing nothing,
        for a peer already dialed. With a session accepted from that host,
        the metric applies to it and the peer is dialed only once that
        session closes. A metric given here or by set_peer_metric()
        applies to every session to the peer."""
        key = (host, int(port))
        if key in self.peers:
            log.warning(f"MESH: duplicate peer {_addr_text(*key)}")
            return False
        if metric is not None:
            self._peer_metric[key] = metric
        accepted = self._accepted_from(host)
        if accepted:
            if metric is not None:
                for session in accepted:
                    self.set_session_metric(session.id, metric)
            self._redial.add(key)
            return True
        self.peers.append(key)
        if self._started and not self._stopping:
            self._start_dial(*key)
        return True

    def remove_peer(self, host: str, port: int = DEFAULT_PORT) -> bool:
        """Stop dialing a peer and close its session, or close the
        session accepted from that address (or the one from that host).
        False when neither exists; ValueError when the host has several
        sessions and none matches exactly."""
        key = (host, int(port))
        found = key in self.peers or key in self._dials or key in self._redial
        sessions = self._sessions_of(*key, loose=not found)
        self._redial = {k for k in self._redial if k[0] != host}
        if key in self.peers:
            self.peers.remove(key)
        self._peer_metric.pop(key, None)
        task = self._dials.pop(key, None)
        if task is not None:
            task.cancel()
        for session in sessions:
            proto = self._protocols.get(session.id)
            if proto is not None:
                found = True
                proto.close()
        return found

    def restart_peer(self, host: str, port: int = DEFAULT_PORT) -> bool:
        """Close a dialed peer's session and dial it again at once, or
        close the session accepted from that address for the peer to
        re-dial. The peer's metric applies again on reconnect. False
        when neither exists; ValueError as remove_peer when the host has
        several and none matches."""
        key = (host, int(port))
        if key in self.peers:
            task = self._dials.pop(key, None)
            if task is not None:
                task.cancel()
            if self._started and not self._stopping:
                self._start_dial(*key)
            return True
        accepted = [self._protocols[s.id] for s in self._sessions_of(*key)
                    if not self._protocols[s.id].dialer]
        for proto in accepted:
            proto.close()
        return bool(accepted)

    def set_peer_metric(self, host: str, port: int, metric: int) -> bool:
        """Set the metric of a peer's sessions, now and after a re-dial.
        False when no session to the peer is up yet; ValueError as
        remove_peer when the host has several and none matches."""
        key = (host, int(port))
        sessions = self._sessions_of(*key)
        self._peer_metric[key] = metric
        for session in sessions:
            self.set_session_metric(session.id, metric)
        return bool(sessions)

    def peer_table(self) -> List[Dict[str, Any]]:
        """One row per live session, plus each dialed peer not up yet."""
        rows: List[Dict[str, Any]] = []
        up = set()
        for sid, proto in list(self._protocols.items()):
            session = self.sessions.get(sid)
            if session is None or session.state == "closed":
                continue
            if proto.dialer and proto.dial_key is not None:
                host, port = proto.dial_key
                up.add(proto.dial_key)
            else:
                addr = proto._quic.peer_address() or ("?", 0)
                host, port = addr[0], addr[1]
            remote = session.remote
            flows = session.flows.values()
            rows.append({
                "host": host, "port": port, "session": sid,
                "origin": "dialed" if proto.dialer else "accepted",
                "alpn": session.alpn,
                "status": ("connected" if session.state == "connected"
                           else "connecting"),
                "identified": remote is not None,
                "contact": remote.contact if remote else None,
                "remote_node_id": (node_id_format(remote.node_id)
                                   if remote else None),
                "srtt_us": session.srtt_us,
                "metric": self.advertised_metric(sid),
                "node_metric": remote.metric if remote else None,
                "connect_time_us": session.connect_time_us,
                "subscribe_tracks": len(session.subscribes),
                "publishes": len(session.announces),
                "active_streams": len(session._streams)
                + self._tx_open(sid),
                "tx_streams": proto.tx_streams,
                "rx_streams": sum(f.streams for f in flows),
                "tx_bytes": proto.tx_bytes,
                "rx_bytes": sum(f.bytes for f in flows),
                "tx_datagrams": proto.tx_datagrams,
                "rx_datagrams": sum(f.datagrams for f in flows),
                "tx_msgs": dict(session.tx_msgs),
                "rx_msgs": dict(session.rx_msgs),
                "tx_ctrl_bytes": session.tx_ctrl_bytes,
                "rx_ctrl_bytes": session.rx_ctrl_bytes,
            })
        for host, port in self.peers:
            if (host, port) in up:
                continue
            rows.append({
                "host": host, "port": port, "session": None,
                "origin": "dialed", "alpn": None,
                "status": "closed" if self._stopping else "connecting",
                "identified": False, "contact": None, "remote_node_id": None,
                "srtt_us": None,
                "metric": self._peer_metric.get((host, port),
                                                self.local.metric),
                "node_metric": None, "connect_time_us": None,
                "subscribe_tracks": 0, "publishes": 0, "active_streams": 0,
                "tx_streams": 0, "rx_streams": 0, "tx_bytes": 0,
                "rx_bytes": 0, "tx_datagrams": 0, "rx_datagrams": 0,
                "tx_msgs": {}, "rx_msgs": {}, "tx_ctrl_bytes": 0,
                "rx_ctrl_bytes": 0})
        return rows

    def control_totals(self) -> Dict[str, Any]:
        """Control messages by type and control-stream bytes, each way,
        over every session since start."""
        dropped = self._ctrl_dropped
        tx, rx = Counter(dropped["tx_msgs"]), Counter(dropped["rx_msgs"])
        tx_bytes, rx_bytes = dropped["tx_bytes"], dropped["rx_bytes"]
        for s in self.sessions.values():
            tx.update(s.tx_msgs)
            rx.update(s.rx_msgs)
            tx_bytes += s.tx_ctrl_bytes
            rx_bytes += s.rx_ctrl_bytes
        return {"tx_msgs": dict(tx), "rx_msgs": dict(rx),
                "tx_bytes": tx_bytes, "rx_bytes": rx_bytes}

    def _tx_open(self, session_id: int) -> int:
        """Data streams this node has open toward a session."""
        n = 0
        for track in self._origins.values():
            n += sum(1 for eg in track._subgroups.values()
                     if session_id in eg.streams)
            n += sum(1 for sid, _ in track._hop_streams if sid == session_id)
        if self.transit is not None:
            n += self.transit.open_streams(session_id)
        return n

    def sample_srtt(self, session: PeerSession) -> None:
        proto = self._protocols.get(session.id)
        if proto is not None:
            rtt = proto._quic.path_quality().get("rtt")
            if rtt:
                session.srtt_us = int(rtt)

    # -- origination -------------------------------------------------

    def _send_all(self, msg_type: MsgType, body) -> None:
        for session in self.connected():
            session.send(msg_type, body)
            self._flush(self._protocols[session.id])

    def announce(self, namespace: Name, name: Union[str, bytes] = b"", *,
                 encoding: int = DEFAULT_ENCODING,
                 track: Optional[bool] = None,
                 scope_id: int = 0) -> Optional[AnnounceInfo]:
        """Announce a track, or with an empty name its namespace; with
        `track`, a track with an empty name. `encoding` is the publisher's
        MoQT draft. The first encoding this node stores for a name stays:
        an announce of it in another is ignored and returns None."""
        ns, nm = namespace_tuple(namespace), _bytes(name)
        is_track = bool(nm) if track is None else track
        if nm and not is_track:
            raise ValueError("a namespace announce has no track name")
        encoding_profile(encoding)
        h = track_hashes(ns, nm).fullname
        stored = [a for a in self._announces.values()
                  if a.track == (scope_id, h)]
        if any(a.encoding != encoding for a in stored):
            log.warning(f"MESH: announce {track_text(ns, nm)} in encoding "
                        f"{encoding} ignored; it uses {stored[0].encoding}")
            return None
        ann = AnnounceInfo(self.node_id, h, ns, nm,
                           0 if is_track else ANNOUNCE_NAMESPACE, encoding,
                           scope_id)
        self._announces[ann.key] = ann
        self._tx_encoding.clear()
        self._record("announce_originated", scope=scope_id,
                     hash=f"0x{ann.fullname_hash:016x}",
                     track=track_text(ns, nm), namespace=not is_track,
                     encoding=encoding)
        self._send_all(MsgType.ANNOUNCE_INFO_ADV, ann)
        return ann

    async def withdraw_originated(self,
                                  grace_s: float = WITHDRAW_GRACE_S) -> None:
        """Withdraw every announce and subscribe this node originated, on
        every connected session, and wait up to `grace_s` for the
        withdraws to be sent and acked."""
        for track in list(self._origins.values()):
            self.unpublish(track)
        for ann in list(self._announces.values()):
            self.withdraw_announce(ann.namespace, ann.name,
                                   track=not ann.is_namespace,
                                   scope_id=ann.scope_id)
        for sub in list(self._subscribes.values()):
            self.unsubscribe(sub.namespace, sub.name, scope_id=sub.scope_id)
        protos = [p for p in self._protocols.values()
                  if p.session is not None and p.session.state == "connected"]
        loop = asyncio.get_running_loop()
        deadline = loop.time() + grace_s
        while loop.time() < deadline and any(
                not p.control_flushed() for p in protos
                if not p.terminated.is_set()):
            await asyncio.sleep(0.005)

    def publish(self, namespace: Name, name: Union[str, bytes], *,
                priority: int = DEFAULT_PRIORITY,
                ttl_ms: int = DEFAULT_TTL_MS,
                announce: bool = True,
                encoding: int = DEFAULT_ENCODING,
                scope_id: int = 0) -> FabricTrack:
        """Return a track's sender, holding an SNS on each session that
        reaches a subscriber; with `announce`, announce the track too, in
        `encoding`. Objects are framed in the encoding this node announced
        the track or its namespace in, else in `encoding`."""
        ns, nm = namespace_tuple(namespace), _bytes(name)
        track = FabricTrack(self, OriginTrack(ns, nm, priority, ttl_ms,
                                              scope_id),
                            announced=announce, encoding=encoding)
        self._origins[track.track] = track
        if announce:
            self.announce(ns, nm, encoding=encoding, track=True,
                          scope_id=scope_id)
        self._reconcile(track)
        return track

    def unpublish(self, track: FabricTrack) -> None:
        """SNS_WD on every session, FIN the track's streams, withdraw the
        announce."""
        if self._origins.pop(track.track, None) is None:
            return
        held = [(sid, sns, True) for sid, sns in track.origin.sns.items()]
        held += [(sid, sns, False) for sid, sets in track._draining.items()
                 for sns in sets]
        track.origin.sns.clear()
        for sid, sns, live_sns in held:
            track._drop_session(sid)
            session = self.sessions.get(sid)
            if session is not None and session.state == "connected":
                session.send(MsgType.SNS_WD, sns)
                self._flush(self._protocols[sid])
            if live_sns and self.on_sns is not None:
                self.on_sns(track, sid, None)
        if track.announced and (*track.track, self.node_id,
                                False) in self._announces:
            self.withdraw_announce(track.origin.namespace, track.origin.name,
                                   track=True, scope_id=track.scope_id)

    def receive(self, namespace: Name, name: Union[str, bytes], *,
                verify_every: int = 0, stats: Optional[dict] = None,
                scope_id: int = 0, **subscribe_kw) -> RxTrack:
        """Subscribe to a track and measure its objects."""
        ns, nm = namespace_tuple(namespace), _bytes(name)
        rx = RxTrack(ns, nm, verify_every, scope_id, **(stats or {}))
        self.pull(ns, nm, rx, scope_id=scope_id, **subscribe_kw)
        self._rx[rx.track] = rx
        return rx

    def pull(self, namespace: Name, name: Union[str, bytes], sink: Any, *,
             advertise: bool = True, scope_id: int = 0,
             **subscribe_kw) -> Optional[SubscribeInfo]:
        """Decode a track's data into `sink` and, with `advertise`,
        subscribe to it.

        The sink takes on_object(Inbound, StreamObject | DatagramObject)
        and on_stream_end(session id, stream id, how), how one of "fin",
        "reset", "bad" or "closed" (its session closed).
        unsubscribe() and subscribe() withdraw and re-advertise while it
        stays bound; unpull() unbinds and withdraws."""
        ns, nm = namespace_tuple(namespace), _bytes(name)
        key = (scope_id, track_hashes(ns, nm).fullname)
        held = self._sinks.get(key)
        if held is not None and held is not sink:
            raise ValueError(f"already pulled: {track_text(ns, nm)}")
        sub = (self.subscribe(ns, nm, scope_id=scope_id, **subscribe_kw)
               if advertise else None)
        self._sinks[key] = sink
        self._pull_ns[key] = ns
        self._rx_encoding.pop(key, None)
        return sub

    def unpull(self, namespace: Name, name: Union[str, bytes], *,
               scope_id: int = 0) -> None:
        """Unbind a pulled track and withdraw its subscribe, if held."""
        ns, nm = namespace_tuple(namespace), _bytes(name)
        key = (scope_id, track_hashes(ns, nm).fullname)
        self._sinks.pop(key, None)
        self._pull_ns.pop(key, None)
        self._rx.pop(key, None)
        if key in self._subscribes:
            self.unsubscribe(ns, nm, scope_id=scope_id)

    def withdraw_announce(self, namespace: Name,
                          name: Union[str, bytes] = b"", *,
                          track: Optional[bool] = None,
                          scope_id: int = 0) -> None:
        """Withdraw an announce of this node, in the encoding it holds;
        `track` as for announce()."""
        ns, nm = namespace_tuple(namespace), _bytes(name)
        is_track = bool(nm) if track is None else track
        ann = self._announces.pop(
            (scope_id, track_hashes(ns, nm).fullname, self.node_id,
             not is_track), None)
        if ann is None:
            raise KeyError(f"not announced: {track_text(ns, nm)}")
        self._tx_encoding.clear()
        self._record("announce_withdrawn_originated", scope=scope_id,
                     hash=f"0x{ann.fullname_hash:016x}",
                     track=track_text(ns, nm))
        self._send_all(MsgType.ANNOUNCE_INFO_WD, dataclasses.replace(
            ann, flags=ann.flags | ANNOUNCE_ORIGIN_WITHDRAW))

    def subscribe(self, namespace: Name, name: Union[str, bytes], *,
                  priority: int = 128, forward: int = 1,
                  delivery_timeout_ms: int = 5000,
                  expires_ms: int = 5000, scope_id: int = 0) -> SubscribeInfo:
        """Subscribe from this node; again for the same track, an update
        at the next seq. The same seq goes on every session that carries
        the scope."""
        ns, nm = namespace_tuple(namespace), _bytes(name)
        th = track_hashes(ns, nm)
        epoch, last = self._last_seq.get((scope_id, th.fullname), (0, 0))
        sub = SubscribeInfo(
            self.node_id, ns, nm, th.namespace, th.name, th.fullname,
            epoch=epoch, seq=(last + 1) & 0xFFFF,
            priority=priority, delivery_timeout_ms=delivery_timeout_ms,
            expires_ms=expires_ms, forward=forward, scope_id=scope_id)
        self._subscribes[sub.track] = sub
        self._note_seq(sub)
        self._record("subscribe_originated", scope=scope_id,
                     hash=f"0x{th.fullname:016x}",
                     track=track_text(ns, nm), seq=sub.seq)
        self._send_all(MsgType.SUBSCRIBE_INFO_ADV, sub)
        return sub

    def inner_encoding(self, fullname_hash: int, scope_id: int = 0) -> int:
        """The encoding a received track's objects are decoded in: the
        one its learned announce stored (ib.announced_encoding)."""
        key = (scope_id, fullname_hash)
        enc = self._rx_encoding.get(key)
        if enc is None:
            enc = announced_encoding(self._remote_announces.values(),
                                     fullname_hash, self._pull_ns.get(key),
                                     scope_id)
            enc = self._rx_encoding[key] = (
                DEFAULT_ENCODING if enc is None else enc)
        return enc

    def origin_encoding(self, namespace: Tuple[bytes, ...], name: bytes,
                        default: int = DEFAULT_ENCODING,
                        scope_id: int = 0) -> int:
        """The encoding this node announced a track in, by its track
        announce else its longest namespace announce; `default` when
        none covers it."""
        key = (scope_id, namespace, name)
        enc = self._tx_encoding.get(key)
        if enc is None:
            enc = announced_encoding(self._announces.values(),
                                     track_hashes(namespace, name).fullname,
                                     namespace, scope_id)
            if enc is None:
                return default
            self._tx_encoding[key] = enc
        return enc

    def _note_seq(self, sub: SubscribeInfo) -> None:
        self._last_seq[sub.track] = (sub.epoch, sub.seq)
        if self.subscribe_seq_file:
            save_subscribe_seqs(self.subscribe_seq_file, self._last_seq)

    def subscribed(self, namespace: Name, name: Union[str, bytes], *,
                   scope_id: int = 0) -> bool:
        """This node advertises a subscribe to the track."""
        ns, nm = namespace_tuple(namespace), _bytes(name)
        return (scope_id, track_hashes(ns, nm).fullname) in self._subscribes

    def unsubscribe(self, namespace: Name, name: Union[str, bytes], *,
                    scope_id: int = 0) -> None:
        """SUBSCRIBE_INFO_WD at seq + 1."""
        ns, nm = namespace_tuple(namespace), _bytes(name)
        prev = self._subscribes.pop(
            (scope_id, track_hashes(ns, nm).fullname), None)
        if prev is None:
            raise KeyError(f"not subscribed: {track_text(ns, nm)}")
        wd = dataclasses.replace(prev, seq=(prev.seq + 1) & 0xFFFF)
        self._note_seq(wd)
        self._record("subscribe_withdrawn_originated", scope=wd.scope_id,
                     hash=f"0x{wd.fullname_hash:016x}",
                     track=track_text(ns, nm), seq=wd.seq)
        self._send_all(MsgType.SUBSCRIBE_INFO_WD, wd)

    # -- views -------------------------------------------------------

    def connected(self) -> List[PeerSession]:
        return [s for s in self.sessions.values() if s.state == "connected"]

    def originated_announces(self) -> List[AnnounceInfo]:
        return list(self._announces.values())

    def originated_subscribes(self) -> List[SubscribeInfo]:
        return list(self._subscribes.values())

    def published(self) -> List[FabricTrack]:
        return list(self._origins.values())

    def receiving(self) -> List[RxTrack]:
        return list(self._rx.values())

    def remote_announces(self) -> List[AnnounceInfo]:
        """Announces some session holds, one per AnnounceInfo.key."""
        return list(self._remote_announces.values())

    def remote_subscribes(self) -> List[SubscribeInfo]:
        """Subscribes some session holds, one per (scope, hash, source),
        as last changed."""
        return list(self._remote_subscribes.values())

    def _learned(self, table: str) -> Iterator[Tuple[PeerSession, Learned]]:
        for s in self.sessions.values():
            for rec in getattr(s, table).values():
                yield s, rec

    def learned_nodes(self) -> Iterator[Tuple[PeerSession, Learned]]:
        return self._learned("nodes")

    def learned_announces(self) -> Iterator[Tuple[PeerSession, Learned]]:
        return self._learned("announces")

    def learned_subscribes(self) -> Iterator[Tuple[PeerSession, Learned]]:
        return self._learned("subscribes")

    def learned_sns(self) -> Iterator[Tuple[PeerSession, Learned]]:
        return self._learned("sns_in")

    def data_flows(self) -> Iterator[Tuple[PeerSession, TrackKey, DataFlow]]:
        """(session, (scope ID, fullname hash), flow) per received track."""
        for s in self.sessions.values():
            for track, flow in s.flows.items():
                yield s, track, flow

    def notify(self) -> None:
        """Wake wait_changed()."""
        self._changed.set()

    async def wait_changed(self, timeout: Optional[float] = None) -> None:
        """Return on the next recorded event, or after timeout."""
        self._changed.clear()
        try:
            await asyncio.wait_for(self._changed.wait(), timeout)
        except asyncio.TimeoutError:
            pass

    async def wait_until(self, predicate: Callable[[], bool],
                         timeout: Optional[float]) -> None:
        """Until predicate() holds; TimeoutError after timeout (None:
        none)."""
        async with asyncio.timeout(timeout):
            while not predicate():
                self._changed.clear()
                await self._changed.wait()
