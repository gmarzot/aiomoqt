"""MoQT sessions between relays over moq-fabric node channels, for FETCH
and TRACK_STATUS to the node that originates a track.

A relay opens one session to each node it asks and is its client; the
node that receives it is the server. Each end sends its session's
control channel: QMUX records carrying transport parameters, every
bidirectional stream, the end's MoQT control stream and flow control.
Each FETCH response the server opens goes on a channel of its own.
Streams are numbered as in QUIC: bit 0 set for the server's, bit 1 for a
unidirectional one. The format is described in docs/peering-fetch.md of
the LAPS relay; the client runs draft-18, which every relay answers, and
the server takes the draft the client's preamble names.

ChannelConnection stands in for the QUIC connection under a
MOQTSessionQuic, so the session code runs unchanged.
"""
import asyncio
import time
from collections import deque
from typing import (TYPE_CHECKING, Any, Callable, Deque, Dict, Iterable,
                    Optional, Tuple)

from aiopquic.quic.events import (ConnectionTerminated, StopSendingReceived,
                                  StreamDataReceived, StreamReset)

from aiomoqt.context import get_major_version
from aiomoqt.moq_fabric.channel import InChannel, OutChannel
from aiomoqt.moq_fabric.hashing import node_id_format
from aiomoqt.moq_fabric.qmux import (ConnectionClose, MaxStreamData,
                                     Preamble, QmuxError, RecordReader,
                                     ResetStream, StopSending, Stream,
                                     TransportParameters, decode_preamble,
                                     encode_records, stream_frames)
from aiomoqt.moq_fabric.session import log
from aiomoqt.moq_fabric.wire import DataType
from aiomoqt.protocol import MOQTPeer, MOQTSessionQuic
from aiomoqt.types import SessionCloseCode, moqt_version_from_draft

if TYPE_CHECKING:
    from aiomoqt.moq_fabric.node import FabricNode

# Initial flow control window of every stream, in both directions.
STREAM_WINDOW = 4 * 1024 * 1024
# The drafts a peer's session may run in; the client runs CLIENT_DRAFT.
SERVER_DRAFTS = (18, 20, 22)
CLIENT_DRAFT = 18
# A client session closes after this long without a request.
CLIENT_IDLE_S = 30.0
# How long a client waits for the server's SETUP.
SETUP_TIMEOUT_S = 6.0


class ChannelPeer(MOQTPeer):
    """One channel session's settings: its draft and the handlers it
    dispatches to; no admission or auth."""

    def __init__(self, draft: int, handlers: Optional[dict],
                 server_label: str):
        super().__init__()
        self.supported_drafts = [moqt_version_from_draft(draft)]
        for msg_type, handler in (handlers or {}).items():
            self.register_handler(msg_type, handler)
        # PATH and AUTHORITY of the client's SETUP; a channel session's
        # server ignores them.
        self.path = "/"
        self.host = server_label
        self.port = 0


class _Config:
    __slots__ = ("is_client",)

    def __init__(self, is_client: bool):
        self.is_client = is_client


class _SendStream:
    __slots__ = ("offset", "credit", "queue", "fin_sent", "channel",
                 "drained")

    def __init__(self, credit: int):
        # Bytes handed on, and the peer's limit for this stream.
        self.offset = 0
        self.credit = credit
        self.queue: Deque[Tuple[bytes, bool]] = deque()
        self.fin_sent = False
        self.channel: Optional[OutChannel] = None
        self.drained = asyncio.Event()
        self.drained.set()


class ChannelConnection:
    """One session's node channels, behind the QUIC connection API the
    MoQT session uses."""

    # Read by MOQTSessionQuic: no aiopquic transport is under it.
    _transport = None
    peer_transport_parameters = None
    connection_ids = None

    def __init__(self, peering: "PeerSessions", node_id: int,
                 is_client: bool, scope: int, moqt_version: int):
        self.peering = peering
        self.node_id = node_id
        self.configuration = _Config(is_client)
        self.scope = scope
        self.moqt_version = moqt_version
        self.closed = False
        self.moqt = None
        self.last_used = time.monotonic()
        # Next stream id, by unidirectional; bit 0 is the role.
        role = 0 if is_client else 1
        self._next = {False: role, True: 2 | role}
        # Our MoQT control stream: the first unidirectional one we open.
        self._control_uni: Optional[int] = None
        self._peer_tp: Optional[TransportParameters] = None
        self._send: Dict[int, _SendStream] = {}
        # Stream id -> [bytes read, limit given to the peer].
        self._recv: Dict[int, list] = {}
        self._control_out: Optional[OutChannel] = None
        self._control_in: Optional[InChannel] = None
        self._reader = RecordReader()
        # The peer's stream channels by stream id.
        self._stream_in: Dict[int, InChannel] = {}

    @property
    def tag(self) -> str:
        role = "client" if self.configuration.is_client else "server"
        return (f"{role} session with {node_id_format(self.node_id)} "
                f"draft {get_major_version(self.moqt_version)}")

    # -- control channel -------------------------------------------------

    def open_control(self) -> bool:
        ch = self.peering.node.channels.open(self.node_id,
                                             DataType.CONTROL_SIGNALING)
        if ch is None:
            return False
        ch.on_stop = lambda: self._fail("control channel stopped")
        self._control_out = ch
        pre = Preamble(self.configuration.is_client, True, self.scope,
                       self.moqt_version)
        ch.write(pre.encode() + encode_records([TransportParameters(
            STREAM_WINDOW, STREAM_WINDOW, STREAM_WINDOW)]))
        return True

    def _frames(self, frames: Iterable) -> None:
        if self._control_out is not None and not self.closed:
            self._control_out.write(encode_records(frames))

    def channel_in(self, ch: InChannel, pre: Preamble, rest: bytes,
                   fin: bool) -> None:
        """A channel of this session: the peer's control channel, or one
        of its stream channels."""
        if pre.control:
            if self._control_in is not None and not self._control_in.ended:
                ch.stop()
                return
            self._control_in = ch
            ch.bind(self._control_data, lambda _c: self._fail(
                "peer control channel reset"))
            if rest or fin:
                self._control_data(rest, fin)
            return
        sid = pre.stream_id
        self._stream_in[sid] = ch
        ch.bind(lambda d, f: self._channel_data(sid, d, f),
                lambda c: self._channel_reset(sid, c))
        if rest or fin:
            self._channel_data(sid, rest, fin)

    def _control_data(self, data: bytes, fin: bool) -> None:
        try:
            frames = self._reader.push(data) if data else []
        except QmuxError as e:
            log.info(f"moq-fabric peering: {self.tag}: {e}")
            self._frames([ConnectionClose(
                SessionCloseCode.PROTOCOL_VIOLATION, str(e))])
            self._terminate(SessionCloseCode.PROTOCOL_VIOLATION, str(e))
            return
        for frame in frames:
            if self.closed:
                return
            self._frame(frame)
        if fin and not self.closed:
            self._fail("peer control channel ended")

    def _frame(self, frame) -> None:
        if isinstance(frame, Stream):
            self._deliver(frame.stream_id, frame.data, frame.fin)
        elif isinstance(frame, MaxStreamData):
            st = self._send.get(frame.stream_id)
            if st is not None and frame.maximum > st.credit:
                st.credit = frame.maximum
                self._pump(frame.stream_id, st)
        elif isinstance(frame, TransportParameters):
            first = self._peer_tp is None
            self._peer_tp = frame
            if first:
                for sid, st in list(self._send.items()):
                    st.credit = max(st.credit, self._initial_credit(sid))
                    self._pump(sid, st)
        elif isinstance(frame, ResetStream):
            self._recv.pop(frame.stream_id, None)
            self._event(StreamReset(stream_id=frame.stream_id,
                                    error_code=frame.error_code))
        elif isinstance(frame, StopSending):
            self._event(StopSendingReceived(stream_id=frame.stream_id,
                                            error_code=frame.error_code))
            if frame.stream_id in self._send:
                self.reset_stream(frame.stream_id, frame.error_code)
        elif isinstance(frame, ConnectionClose):
            self._terminate(frame.error_code, frame.reason)

    # -- the peer's stream channels --------------------------------------

    def _channel_data(self, sid: int, data: bytes, fin: bool) -> None:
        if fin:
            self._stream_in.pop(sid, None)
        self._deliver(sid, data, fin)

    def _channel_reset(self, sid: int, code: int) -> None:
        self._stream_in.pop(sid, None)
        self._recv.pop(sid, None)
        self._event(StreamReset(stream_id=sid, error_code=code))

    # -- receiving ---------------------------------------------------------

    def _deliver(self, sid: int, data: bytes, fin: bool) -> None:
        self.last_used = time.monotonic()
        self._event(StreamDataReceived(stream_id=sid, data=data,
                                       end_stream=fin))
        if fin:
            self._recv.pop(sid, None)
            return
        if not data:
            return
        rx = self._recv.setdefault(sid, [0, STREAM_WINDOW])
        rx[0] += len(data)
        if rx[1] - rx[0] < STREAM_WINDOW // 2:
            rx[1] = rx[0] + STREAM_WINDOW
            self._frames([MaxStreamData(sid, rx[1])])

    def _event(self, event) -> None:
        if self.moqt is not None and not self.closed:
            self.moqt.quic_event_received(event)

    # -- the QUIC connection API the session calls -------------------------

    def get_next_available_stream_id(self, is_unidirectional: bool = False
                                     ) -> int:
        sid = self._next[is_unidirectional]
        self._next[is_unidirectional] = sid + 4
        if is_unidirectional and self._control_uni is None:
            self._control_uni = sid
        return sid

    def _initial_credit(self, sid: int) -> int:
        tp = self._peer_tp
        if tp is None:
            return 0
        if sid & 2:
            return tp.max_stream_data_uni
        ours = (sid & 1) == (0 if self.configuration.is_client else 1)
        return (tp.max_stream_data_bidi_remote if ours
                else tp.max_stream_data_bidi_local)

    def _own_channel(self, sid: int) -> bool:
        """A server's unidirectional stream other than its control stream
        goes on a channel of its own."""
        return (not self.configuration.is_client and sid & 3 == 3
                and sid != self._control_uni)

    def send_stream_data(self, stream_id: int, data, end_stream: bool = False,
                         **_kw) -> None:
        if self.closed:
            return
        self.last_used = time.monotonic()
        st = self._send.get(stream_id)
        if st is None:
            st = self._send[stream_id] = _SendStream(
                self._initial_credit(stream_id))
        if st.fin_sent:
            return
        st.queue.append((bytes(data), end_stream))
        st.drained.clear()
        self._pump(stream_id, st)

    async def send_stream_data_drained(self, stream_id: int, data,
                                       end_stream: bool = False,
                                       **kw) -> None:
        self.send_stream_data(stream_id, data, end_stream, **kw)
        st = self._send.get(stream_id)
        if st is not None:
            await st.drained.wait()

    def _pump(self, sid: int, st: _SendStream) -> None:
        frames = []
        while st.queue and not self.closed:
            data, fin = st.queue[0]
            room = st.credit - st.offset
            if len(data) > room:
                if room <= 0:
                    break
                st.queue[0] = (data[room:], fin)
                data, fin = data[:room], False
            else:
                st.queue.popleft()
            st.offset += len(data)
            if self._own_channel(sid):
                self._channel_write(sid, st, data, fin)
            else:
                frames.extend(stream_frames(sid, data, fin))
            if fin:
                st.fin_sent = True
        if frames:
            self._frames(frames)
        if not st.queue:
            st.drained.set()
            if st.fin_sent:
                self._send.pop(sid, None)

    def _channel_write(self, sid: int, st: _SendStream, data: bytes,
                       fin: bool) -> None:
        if st.channel is None:
            ch = self.peering.node.channels.open(self.node_id,
                                                 DataType.FETCH_NEW_STREAM)
            if ch is None:
                log.info(f"moq-fabric peering: {self.tag}: no route for "
                         f"stream {sid}")
                self._event(StopSendingReceived(stream_id=sid, error_code=0))
                st.queue.clear()
                return
            ch.on_stop = lambda: self._event(
                StopSendingReceived(stream_id=sid, error_code=0))
            st.channel = ch
            ch.write(Preamble(False, False, self.scope, self.moqt_version,
                              sid).encode())
        st.channel.write(data, fin)

    def reset_stream(self, stream_id: int, error_code: int = 0,
                     reliable_size: int = 0) -> None:
        st = self._send.pop(stream_id, None)
        if st is not None:
            st.queue.clear()
            st.drained.set()
            if st.channel is not None:
                st.channel.reset(error_code)
                return
            final = st.offset
        else:
            final = 0
        if not self._own_channel(stream_id):
            self._frames([ResetStream(stream_id, error_code, final)])

    def stop_stream(self, stream_id: int, error_code: int = 0) -> None:
        self._frames([StopSending(stream_id, error_code)])
        ch = self._stream_in.pop(stream_id, None)
        if ch is not None:
            ch.stop()

    def tx_data_ring_used(self, stream_id: int) -> int:
        st = self._send.get(stream_id)
        return sum(len(d) for d, _ in st.queue) if st is not None else 0

    def tx_event_ring_fill(self) -> int:
        return 0

    def get_tx_data_drain_event(self, stream_id: int) -> asyncio.Event:
        st = self._send.get(stream_id)
        if st is None:
            ev = asyncio.Event()
            ev.set()
            return ev
        return st.drained

    def set_tx_data_drain_pending(self, stream_id: int) -> None:
        pass

    def clear_tx_data_drain_pending(self, stream_id: int) -> None:
        pass

    def peer_address(self):
        return None

    def _negotiated_alpn(self, _index: int = 0) -> str:
        return f"moqt-{get_major_version(self.moqt_version)}"

    # -- closing -----------------------------------------------------------

    def close(self, error_code: int = 0, reason_phrase: str = "") -> None:
        """Close from this end: the peer gets CONNECTION_CLOSE."""
        if self.closed:
            return
        self._frames([ConnectionClose(error_code, reason_phrase)])
        self._shut()

    def _shut(self) -> None:
        self.closed = True
        if self.moqt is not None:
            self.moqt._closed.set()
        if self._control_out is not None:
            self._control_out.write(b"", True)
        if self._control_in is not None:
            self._control_in.stop()
        for ch in list(self._stream_in.values()):
            ch.stop()
        self._stream_in.clear()
        for st in self._send.values():
            if st.channel is not None:
                st.channel.reset(0)
            st.drained.set()
        self._send.clear()
        self.peering._forget(self)

    def _terminate(self, error_code: int, reason: str) -> None:
        """The peer closed the session: the MoQT session learns it as a
        connection close."""
        if self.closed:
            return
        moqt = self.moqt
        self._shut()
        if moqt is not None:
            moqt.quic_event_received(ConnectionTerminated(
                error_code=error_code, frame_type=None,
                reason_phrase=reason))

    def _fail(self, why: str) -> None:
        log.info(f"moq-fabric peering: {self.tag}: {why}")
        self._terminate(SessionCloseCode.INTERNAL_ERROR, why)


class PeerSessions:
    """The channel sessions of one transit FabricNode: served for peers
    that ask this node, and opened to the nodes this node asks."""

    def __init__(self, node: "FabricNode",
                 handlers: Optional[Dict[int, Callable]] = None,
                 scope: int = 0):
        if node.channels is None:
            raise ValueError("channel sessions need a transit node")
        self.node = node
        self.scope = scope
        # The draft of the sessions this node opens.
        self.client_draft = CLIENT_DRAFT
        # Handlers a served session dispatches to, by message type.
        self.handlers = handlers or {}
        # (node id, scope, this end is the client) -> its connection.
        self._sessions: Dict[Tuple[int, int, bool], ChannelConnection] = {}
        self._opening: Dict[int, asyncio.Future] = {}
        self._idle: Optional[asyncio.TimerHandle] = None
        self.served = 0
        self.opened = 0
        self.refused = 0
        node.channels.on_channel = self._on_channel

    # -- channels opened to this node ------------------------------------

    def _on_channel(self, ch: InChannel) -> bool:
        if ch.type not in (DataType.CONTROL_SIGNALING,
                           DataType.FETCH_NEW_STREAM):
            return False
        buf = bytearray()

        def data(chunk: bytes, fin: bool) -> None:
            buf.extend(chunk)
            try:
                got = decode_preamble(buf)
            except QmuxError as e:
                log.info(f"moq-fabric peering: channel from "
                         f"{node_id_format(ch.source)}: {e}")
                ch.stop()
                return
            if got is None:
                return
            pre, n = got
            ch.on_data = ch.on_reset = None
            self._route(ch, pre, bytes(buf[n:]), fin)

        ch.bind(data, lambda _c: None)
        return True

    def _route(self, ch: InChannel, pre: Preamble, rest: bytes,
               fin: bool) -> None:
        key = (ch.source, pre.scope, not pre.from_client)
        conn = self._sessions.get(key)
        if pre.from_client and pre.control:
            if conn is not None:
                # The client's node restarted before this one saw the loss.
                conn._fail("replaced by a new session")
            conn = self._serve(ch.source, pre)
            if conn is None:
                self.refused += 1
                ch.stop()
                return
        elif (conn is None or conn.closed
              or conn.moqt_version != pre.moqt_version):
            ch.stop()
            return
        conn.channel_in(ch, pre, rest, fin)

    def _serve(self, node_id: int, pre: Preamble
               ) -> Optional[ChannelConnection]:
        draft = get_major_version(pre.moqt_version)
        if pre.scope != self.scope or draft not in SERVER_DRAFTS:
            log.info(f"moq-fabric peering: session from "
                     f"{node_id_format(node_id)} in scope {pre.scope} "
                     f"draft {draft} refused")
            return None
        conn = ChannelConnection(self, node_id, False, pre.scope,
                                 pre.moqt_version)
        if not conn.open_control():
            log.info(f"moq-fabric peering: no route back to "
                     f"{node_id_format(node_id)}")
            return None
        peer = ChannelPeer(draft, self.handlers,
                           node_id_format(self.node.node_id))
        conn.moqt = MOQTSessionQuic(conn, session=peer)
        conn.moqt.fabric_node = node_id
        self._sessions[(node_id, pre.scope, False)] = conn
        self.served += 1
        log.info(f"moq-fabric peering: serving {conn.tag}")
        return conn

    # -- sessions this node opens ----------------------------------------

    async def session(self, node_id: int, timeout: float = SETUP_TIMEOUT_S
                      ) -> Optional[MOQTSessionQuic]:
        """The MoQT session to `node_id`, set up on first use; None when
        the node cannot be reached or refuses."""
        conn = self._sessions.get((node_id, self.scope, True))
        if (conn is not None and not conn.closed
                and conn.moqt._close_err is None):
            conn.last_used = time.monotonic()
            return conn.moqt
        pending = self._opening.get(node_id)
        if pending is None:
            pending = self._opening[node_id] = asyncio.ensure_future(
                self._open(node_id, timeout))
            pending.add_done_callback(
                lambda _f: self._opening.pop(node_id, None))
        return await asyncio.shield(pending)

    async def _open(self, node_id: int, timeout: float
                    ) -> Optional[MOQTSessionQuic]:
        draft = self.client_draft
        conn = ChannelConnection(self, node_id, True, self.scope,
                                 moqt_version_from_draft(draft))
        if not conn.open_control():
            log.info(f"moq-fabric peering: no route to "
                     f"{node_id_format(node_id)}")
            return None
        peer = ChannelPeer(draft, None, node_id_format(node_id))
        conn.moqt = MOQTSessionQuic(conn, session=peer)
        conn.moqt.fabric_node = node_id
        self._sessions[(node_id, self.scope, True)] = conn
        try:
            await conn.moqt.client_session_init(timeout=timeout)
        except Exception as e:
            log.info(f"moq-fabric peering: {conn.tag}: setup failed: "
                     f"{e!r}")
            conn.close(0, "setup failed")
            return None
        self.opened += 1
        log.info(f"moq-fabric peering: opened {conn.tag}")
        self._arm_idle()
        return conn.moqt

    def _arm_idle(self) -> None:
        if self._idle is None:
            self._idle = asyncio.get_running_loop().call_later(
                CLIENT_IDLE_S / 2, self._check_idle)

    def _check_idle(self) -> None:
        self._idle = None
        now = time.monotonic()
        for key, conn in list(self._sessions.items()):
            if (key[2] and now - conn.last_used > CLIENT_IDLE_S
                    and conn.moqt._close_err is None):
                log.debug(f"moq-fabric peering: {conn.tag} idle; closed")
                conn.moqt._close_session(0, "idle")
        if any(k[2] for k in self._sessions):
            self._arm_idle()

    def _forget(self, conn: ChannelConnection) -> None:
        key = (conn.node_id, conn.scope, conn.configuration.is_client)
        if self._sessions.get(key) is conn:
            del self._sessions[key]

    def sessions(self) -> Dict[str, Any]:
        """Open sessions and counters, for status."""
        return {
            "served": self.served, "opened": self.opened,
            "refused": self.refused,
            "open": [conn.tag for conn in self._sessions.values()],
        }

    def close(self) -> None:
        if self._idle is not None:
            self._idle.cancel()
            self._idle = None
        for conn in list(self._sessions.values()):
            if conn.moqt is not None:
                conn.moqt._close_session(0, "node stopped")
            else:
                conn.close(0, "node stopped")
