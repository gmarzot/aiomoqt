"""Node channels this node opens or ends: the endpoint side of moq-fabric-02
node channels, which Transit otherwise forwards.

A channel is one unidirectional stream to one node, routed across the
fabric. The sender advertises an SNS holding only the target on the
session toward it, then opens a stream that starts with a ChannelHeader
naming that SNS. Only a transit node ends channels here: on a leaf the
session still refuses them.
"""
import asyncio
from typing import TYPE_CHECKING, Callable, Dict, List, Optional, Tuple

from aiomoqt.moq_fabric.hashing import node_id_format
from aiomoqt.moq_fabric.session import log
from aiomoqt.moq_fabric.transit import _Out
from aiomoqt.moq_fabric.wire import ChannelHeader, MsgType, NodeSet

if TYPE_CHECKING:
    from aiomoqt.moq_fabric.node import FabricNode

# A channel SNS is withdrawn this long after its last channel ends, so
# that a late byte of a short channel still finds it at the next hop.
CHANNEL_SNS_LINGER_S = 10.0

Key = Tuple[int, int]


class InChannel:
    """A channel another node opened to this one. Bytes that arrive
    before `on_data` is set are held for it."""

    def __init__(self, channels: "NodeChannels", session_id: int,
                 stream_id: int, header: ChannelHeader):
        self._channels = channels
        self.session_id = session_id
        self.stream_id = stream_id
        self.header = header
        self.on_data: Optional[Callable[[bytes, bool], None]] = None
        self.on_reset: Optional[Callable[[int], None]] = None
        self.ended = False
        self._held: List[Tuple[bytes, bool]] = []

    @property
    def source(self) -> int:
        return self.header.source

    @property
    def type(self) -> int:
        return self.header.type

    def bind(self, on_data: Callable[[bytes, bool], None],
             on_reset: Callable[[int], None]) -> None:
        self.on_data, self.on_reset = on_data, on_reset
        held, self._held = self._held, []
        for data, fin in held:
            on_data(data, fin)

    def stop(self) -> None:
        """Ask the sender to stop; later bytes are ignored."""
        if not self.ended:
            self.ended = True
            self._channels._forget_in(self)
            self._channels.node.stop_stream(self.session_id, self.stream_id)

    def _data(self, data: bytes, fin: bool) -> None:
        if self.ended:
            return
        if fin:
            self.ended = True
        if self.on_data is None:
            self._held.append((data, fin))
        else:
            self.on_data(data, fin)

    def _reset(self, code: int) -> None:
        if self.ended:
            return
        self.ended = True
        if self.on_reset is not None:
            self.on_reset(code)


class OutChannel:
    """A channel this node sends: written in order, waiting out
    backpressure. `on_stop` is called when the receiver stops it."""

    def __init__(self, channels: "NodeChannels", node_id: int,
                 session_id: int, out: _Out):
        self._channels = channels
        self.node_id = node_id
        self.session_id = session_id
        self._out = out
        self.on_stop: Optional[Callable[[], None]] = None
        self.ended = False

    @property
    def stream_id(self) -> int:
        return self._out.stream_id

    def pending(self) -> int:
        """Bytes written but not yet taken by QUIC."""
        return sum(len(d) for d, _f, _p in self._out.queue)

    def write(self, data: bytes, fin: bool = False) -> None:
        if self.ended:
            return
        self._out.write(data, fin)
        if fin:
            self._end()

    def reset(self, code: int = 0) -> None:
        if not self.ended:
            self._out.reset(code)
            self._end()

    def _end(self) -> None:
        self.ended = True
        self._channels._forget_out(self)

    def _stopped(self) -> None:
        if self.ended:
            return
        self._out.reset(0)
        self._end()
        if self.on_stop is not None:
            self.on_stop()


class _ChannelSns:
    __slots__ = ("sns", "open", "timer")

    def __init__(self, sns: NodeSet):
        self.sns = sns
        self.open = 0
        self.timer: Optional[asyncio.TimerHandle] = None


class NodeChannels:
    """The node channels that start or end at one transit FabricNode."""

    def __init__(self, node: "FabricNode"):
        self.node = node
        # Called with each channel another node opens to this one; a
        # channel no handler takes is stopped.
        self.on_channel: Optional[Callable[[InChannel], bool]] = None
        self._in: Dict[Key, InChannel] = {}
        self._out: Dict[Key, OutChannel] = {}
        # (session id, target node) -> the SNS that routes channels there.
        self._sns: Dict[Key, _ChannelSns] = {}
        self.opened = 0
        self.accepted = 0
        self.refused = 0

    # -- channels to this node ------------------------------------------

    def inbound(self, session_id: int, stream_id: int,
                header: ChannelHeader, data: bytes, fin: bool) -> bool:
        """A channel whose SNS names this node; False to refuse it."""
        ch = InChannel(self, session_id, stream_id, header)
        if self.on_channel is None or not self.on_channel(ch):
            self.refused += 1
            return False
        self.accepted += 1
        if not fin:
            self._in[(session_id, stream_id)] = ch
        if data or fin:
            ch._data(data, fin)
        return True

    def data(self, session_id: int, stream_id: int, data: bytes,
             fin: bool) -> None:
        key = (session_id, stream_id)
        ch = self._in.get(key)
        if ch is None:
            return
        if fin:
            del self._in[key]
        ch._data(data, fin)

    def reset(self, session_id: int, stream_id: int, code: int) -> None:
        ch = self._in.pop((session_id, stream_id), None)
        if ch is not None:
            ch._reset(code)

    def _forget_in(self, ch: InChannel) -> None:
        self._in.pop((ch.session_id, ch.stream_id), None)

    # -- channels from this node ----------------------------------------

    def open(self, node_id: int, dtype: int,
             priority: int = 1) -> Optional[OutChannel]:
        """A channel to `node_id`, or None without a route that carries
        channels."""
        transit = self.node.transit
        session = transit._route(node_id) if transit is not None else None
        if (session is None or session.state != "connected"
                or not session.channels):
            return None
        proto = self.node._protocols.get(session.id)
        if proto is None or proto.terminated.is_set():
            return None
        cs = self._channel_sns(session, node_id, priority)
        out = _Out(proto, proto._quic.get_next_available_stream_id(True))
        proto.tx_streams += 1
        ch = OutChannel(self, node_id, session.id, out)
        self._out[(session.id, out.stream_id)] = ch
        cs.open += 1
        self.opened += 1
        out.write(ChannelHeader(dtype, cs.sns.sns_id, self.node.node_id,
                                priority).encode(), priority=priority)
        return ch

    def _channel_sns(self, session, node_id: int,
                     priority: int) -> _ChannelSns:
        key = (session.id, node_id)
        cs = self._sns.get(key)
        if cs is None:
            cs = self._sns[key] = _ChannelSns(
                NodeSet(session.next_sns_id(), priority, (node_id,)))
            session.send(MsgType.SNS_ADV, cs.sns)
            self.node._flush(self.node._protocols[session.id])
            log.debug(f"fabric: {session.tag} channel sns {cs.sns.sns_id} "
                      f"to {node_id_format(node_id)}")
        elif cs.timer is not None:
            cs.timer.cancel()
            cs.timer = None
        return cs

    def _forget_out(self, ch: OutChannel) -> None:
        if self._out.pop((ch.session_id, ch.stream_id), None) is None:
            return
        cs = self._sns.get((ch.session_id, ch.node_id))
        if cs is None:
            return
        cs.open -= 1
        if cs.open == 0 and cs.timer is None:
            cs.timer = asyncio.get_running_loop().call_later(
                CHANNEL_SNS_LINGER_S, self._withdraw,
                (ch.session_id, ch.node_id))

    def _withdraw(self, key: Key) -> None:
        cs = self._sns.get(key)
        if cs is None or cs.open:
            return
        del self._sns[key]
        session = self.node.sessions.get(key[0])
        if session is not None and session.state == "connected":
            session.send(MsgType.SNS_WD, cs.sns)
            self.node._flush(self.node._protocols[key[0]])

    def stopped(self, session_id: int, stream_id: int) -> None:
        """The next hop stopped a stream this node sends."""
        ch = self._out.get((session_id, stream_id))
        if ch is not None:
            ch._stopped()

    def session_closed(self, session_id: int) -> None:
        for key in [k for k in self._in if k[0] == session_id]:
            self._in.pop(key)._reset(0)
        for key in [k for k in self._out if k[0] == session_id]:
            ch = self._out.pop(key)
            ch.ended = True
            if ch.on_stop is not None:
                ch.on_stop()
        for key in [k for k in self._sns if k[0] == session_id]:
            cs = self._sns.pop(key)
            if cs.timer is not None:
                cs.timer.cancel()

    def close(self) -> None:
        for cs in self._sns.values():
            if cs.timer is not None:
                cs.timer.cancel()
        self._sns.clear()
