"""Transit: the moq-fabric forwarding base of a FabricNode(transit=True).

Nodes learned from peers are re-advertised with this node appended to
the path; a node's route is the session with the best path rank. Accepted
announces and subscribes are flooded to every other session that carries
their scope; an announce is kept per (scope, hash, source, kind), with the
first encoding stored. Each ingress SUBSCRIBE_NODE_SET maps to one egress
set per next-hop session, and data is forwarded as raw chunks: a stream's
NEW_STREAM header and a datagram's header get the egress SNS id, every
other byte is copied. A header goes out re-encoded where the egress
session speaks the other wire version, and data of a scope the egress
session cannot carry is dropped. Data that arrives before its SNS waits in
a bounded stash.

A node channel (moq-fabric-02) is a stream from one node to the one node
in its SNS. It is forwarded like a track's stream, and a stop from the next
hop is passed back to the sender. One that cannot go on is stopped: it is
for this node, which serves none, or its target has no route or is behind
a peer without channels.

When a route moves, new streams take the new next hop and streams in
flight finish on the old one, whose set is withdrawn SNS_HOLD_S later.
Tracks this node receives are decoded by the session as on a leaf.
"""
import asyncio
import dataclasses
import time
from collections import defaultdict, deque
from typing import (TYPE_CHECKING, Deque, Dict, List, Optional, Set, Tuple,
                    Union)

from aiomoqt.moq_fabric.hashing import node_id_format
from aiomoqt.moq_fabric.ib import announce_order, best_route, seq_newer
from aiomoqt.moq_fabric.session import PeerSession, SessionEvent, log
from aiomoqt.moq_fabric.wire import (AnnounceInfo, ChannelHeader, DataHeader,
                                     MsgType, NodeInfo, NodeSet, PathItem,
                                     SubscribeInfo, WireError, is_channel,
                                     parse_channel_header, parse_data_header,
                                     reframe, rewrite_sns)

if TYPE_CHECKING:
    from aiomoqt.moq_fabric.node import FabricNode, _PeerProtocol

# How long a source's subscribe seqs are kept after it becomes
# unreachable, as moq-fabric's kSubscribeSeqRetention.
SUB_MARK_RETAIN_S = 30.0
# A set no longer wanted is withdrawn this long after its last use, so that
# the SNS_WD passes none of its data.
SNS_HOLD_S = 2.0
# Data held per session for SNS ids not yet advertised.
STASH_MAX_BYTES = 1 << 20
STASH_MAX_ITEMS = 1024

Key = Tuple[int, int]
# SubscribeInfo.key: (scope ID, fullname hash, source).
SubscribeKey = Tuple[int, int, int]
# AnnounceInfo.key: (scope ID, fullname hash, source, is_namespace).
AnnounceKey = Tuple[int, int, int, bool]


class _Out:
    """One egress stream: written in order, waiting out backpressure."""
    __slots__ = ("proto", "stream_id", "queue", "task", "ended")

    def __init__(self, proto: "_PeerProtocol", stream_id: int):
        self.proto = proto
        self.stream_id = stream_id
        self.queue: Deque[Tuple[bytes, bool, Optional[int]]] = deque()
        self.task: Optional[asyncio.Task] = None
        self.ended = False

    def write(self, data: bytes, fin: bool = False,
              priority: Optional[int] = None) -> None:
        if self.ended or self.proto.terminated.is_set():
            return
        self.ended = fin
        if not self.queue:
            kw = {} if priority is None else {"priority": priority}
            try:
                self.proto._quic.send_stream_data(self.stream_id, data,
                                                  end_stream=fin, **kw)
                self.proto.tx_bytes += len(data)
                return
            except BufferError:
                pass
            except (AssertionError, AttributeError, ConnectionError) as e:
                log.debug(f"fabric transit: stream {self.stream_id} "
                          f"write: {e!r}")
                self.ended = True
                return
        self.queue.append((data, fin, priority))
        if self.task is None or self.task.done():
            self.task = asyncio.ensure_future(self._drain())

    async def _drain(self) -> None:
        quic = self.proto._quic
        while self.queue:
            data, fin, priority = self.queue[0]
            kw = {} if priority is None else {"priority": priority}
            try:
                await quic.send_stream_data_drained(self.stream_id, data,
                                                    end_stream=fin, **kw)
            except (asyncio.CancelledError, AssertionError, AttributeError,
                    ConnectionError):
                self.queue.clear()
                self.ended = True
                return
            self.queue.popleft()
            self.proto.tx_bytes += len(data)

    def reset(self, code: int = 0) -> None:
        self.queue.clear()
        if self.task is not None and not self.task.done():
            self.task.cancel()
        if self.proto.terminated.is_set():
            return
        try:
            self.proto._quic.reset_stream(self.stream_id, code)
        except (AssertionError, AttributeError, BufferError,
                ConnectionError) as e:
            log.debug(f"fabric transit: stream {self.stream_id} reset: "
                      f"{e!r}")
        self.ended = True


class Egress:
    """One ingress set's share on one next-hop session. A draining one
    opens no streams and is withdrawn SNS_HOLD_S after its last use."""
    __slots__ = ("session_id", "sns", "streams", "drain", "stream_count",
                 "bytes", "used", "ending", "timer")

    def __init__(self, session_id: int, sns: NodeSet):
        self.session_id = session_id
        self.sns = sns
        # Ingress stream id -> its egress stream.
        self.streams: Dict[int, _Out] = {}
        self.drain = False
        self.stream_count = 0
        self.bytes = 0
        # When a stream last ended or a datagram was sent.
        self.used: Optional[float] = None
        # Ended streams with bytes still to write.
        self.ending: List[_Out] = []
        self.timer: Optional[asyncio.TimerHandle] = None


class Ingress:
    """An SNS a peer holds toward this node: (session, sns id)."""
    __slots__ = ("session_id", "sns", "egress", "withdrawn", "local",
                 "hashes", "streams", "bytes", "scoped")

    def __init__(self, session_id: int, sns: NodeSet, scoped: bool = True):
        self.session_id = session_id
        self.sns = sns
        # The ingress session carries scope IDs.
        self.scoped = scoped
        self.egress: Dict[int, Egress] = {}
        self.withdrawn = False
        # This node is in the set; the session decodes for its sinks.
        self.local = False
        # (scope ID, fullname hash) seen on it -> [streams, bytes].
        self.hashes: Dict[Key, List[int]] = {}
        self.streams = 0
        self.bytes = 0


class _In:
    """One ingress data stream."""
    __slots__ = ("stream_id", "buf", "header", "offset", "ingress", "outs",
                 "stash", "fin", "dropped", "flow", "local")

    def __init__(self, stream_id: int):
        self.stream_id = stream_id
        self.buf = bytearray()
        self.header: Union[DataHeader, ChannelHeader, None] = None
        # Where the inner bytes start, after the header.
        self.offset = 0
        self.ingress: Optional[Ingress] = None
        self.outs: List[Tuple[Egress, _Out]] = []
        # Chunks held while the SNS is unknown.
        self.stash: Optional[List[bytes]] = None
        self.fin = False
        self.dropped = False
        # Its hash's [streams, bytes] on the ingress.
        self.flow: Optional[List[int]] = None
        # A node channel this node ends: its bytes go to node.channels.
        self.local = False


class Transit:
    """The forwarding state of one FabricNode."""

    def __init__(self, node: "FabricNode"):
        self.node = node
        # Node id -> session id of its route.
        self.best: Dict[int, int] = {}
        # Node id -> (route session id, advertisement) last propagated.
        self.advertised: Dict[int, Tuple[int, NodeInfo]] = {}
        # Node id -> session id -> the advertisement it holds from us.
        self._sent: Dict[int, Dict[int, NodeInfo]] = defaultdict(dict)
        # Accepted learned announces and subscribes, by their keys.
        self.announces: Dict[AnnounceKey, AnnounceInfo] = {}
        self.subscribes: Dict[SubscribeKey, SubscribeInfo] = {}
        # SubscribeInfo.key -> [epoch, seq, withdrawn, discard at] last
        # accepted; discarded SUB_MARK_RETAIN_S after its source is gone.
        self._sub_marks: Dict[SubscribeKey, list] = {}
        self.ingress: Dict[Key, Ingress] = {}
        self._in: Dict[Key, _In] = {}
        # Session id -> sns id -> stashed ("s", stream id) / ("d", bytes).
        self._stash: Dict[int, Dict[int, list]] = defaultdict(dict)
        self._stash_bytes: Dict[int, int] = defaultdict(int)
        self._stash_items: Dict[int, int] = defaultdict(int)
        self.stash_dropped = 0
        self.unrouted = 0
        self.datagrams = 0
        self.datagrams_dropped = 0
        # Data not forwarded to a session that cannot carry its scope.
        self.scope_dropped = 0
        # Egress (session id, stream id) of each open node channel -> its
        # ingress.
        self._hops: Dict[Key, Key] = {}
        self.channels = 0
        self.channels_refused = 0
        self.channels_local = 0

    @property
    def node_id(self) -> int:
        return self.node.node_id

    # -- control events ------------------------------------------------

    def on_event(self, session: PeerSession, ev: SessionEvent) -> None:
        kind = ev.kind
        if kind == "connected":
            self._select(session.remote.node_id if session.remote else 0)
            self._sync(session)
        elif kind in ("node", "node_withdrawn"):
            self._select(ev.body.node_id)
        elif kind == "announce":
            self._announce(session, ev.body)
        elif kind == "announce_withdrawn":
            self._announce_withdrawn(session, ev.body)
        elif kind == "subscribe":
            self._subscribe(session, ev.body)
        elif kind == "subscribe_withdrawn":
            self._subscribe_withdrawn(session, ev.body)
        elif kind == "sns":
            self._sns(session, ev.body)
        elif kind == "sns_withdrawn":
            self._sns_withdrawn(session, ev.body)

    def _send(self, session: PeerSession, msg_type: MsgType, body) -> None:
        if session.state != "connected":
            return
        session.send(msg_type, body)
        proto = self.node._protocols.get(session.id)
        if proto is not None:
            self.node._flush(proto)

    def _flood(self, origin: Optional[PeerSession], msg_type: MsgType,
               body) -> None:
        for s in self.node.connected():
            if s is not origin:
                self._send(s, msg_type, body)

    # -- nodes ---------------------------------------------------------

    def _forwarded(self, info: NodeInfo, via: int, to: PeerSession
                   ) -> Optional[NodeInfo]:
        """`info` learned on session `via` as sent to `to`, this node
        appended to its path; None where the loop rule skips it."""
        remote = to.remote
        if remote is None or to.id == via:
            return None
        rid = remote.node_id
        if rid == info.node_id or any(p.node_id == rid for p in info.path):
            return None
        arrival = self.node.sessions.get(via)
        srtt = (arrival.srtt_us or 0) if arrival is not None else 0
        item = PathItem(self.node_id, srtt, self.node.advertised_metric(to.id))
        return dataclasses.replace(info, path=info.path + (item,))

    def _propagate(self, via: int, info: NodeInfo) -> None:
        """The new best advertisement where the loop rule allows it; a
        withdraw to each session holding our previous one that may not
        take this one (the new arrival session, a node on the path)."""
        sent = self._sent[info.node_id]
        for s in self.node.connected():
            out = self._forwarded(info, via, s)
            if out is not None:
                sent[s.id] = out
                self._send(s, MsgType.NODE_INFO_ADV, out)
            elif s.id in sent:
                self._send(s, MsgType.NODE_INFO_WD, sent.pop(s.id))

    def _withdraw_all(self, node_id: int) -> None:
        """A withdraw to every session holding our advertisement."""
        for sid, out in self._sent.pop(node_id, {}).items():
            session = self.node.sessions.get(sid)
            if session is not None:
                self._send(session, MsgType.NODE_INFO_WD, out)

    def _route(self, node_id: int) -> Optional[PeerSession]:
        sid = self.best.get(node_id)
        return None if sid is None else self.node.sessions.get(sid)

    def _select(self, node_id: int) -> None:
        """Re-rank a node's routes. A new route or advertisement is
        propagated, a lost one withdrawn, and sets through it remapped."""
        if not node_id or node_id == self.node_id:
            return
        current = self.best.get(node_id)
        s = best_route(node_id, self.node.connected(), current,
                       cost=self.node._session_cost, local_id=self.node_id)
        if s is None:
            self.best.pop(node_id, None)
            held = self.advertised.pop(node_id, None)
            if held is not None:
                log.info(f"fabric transit: node {node_id_format(node_id)} "
                         f"unreachable; withdrawn")
                self._withdraw_all(node_id)
                self._source_gone(node_id)
        else:
            self.best[node_id] = s.id
            info = s.nodes[node_id].body
            if self.advertised.get(node_id) != (s.id, info):
                if current != s.id:
                    log.info(f"fabric transit: node "
                             f"{node_id_format(node_id)} via {s.tag}")
                self.advertised[node_id] = (s.id, info)
                self._propagate(s.id, info)
        if self.best.get(node_id) != current:
            for ing in list(self.ingress.values()):
                if node_id in ing.sns.nodes:
                    self._map(ing)

    def reselect(self) -> None:
        """Re-rank every node, as after a session metric change."""
        for node_id in list(set(self.best) | set(self.advertised)):
            self._select(node_id)

    def _sync(self, session: PeerSession) -> None:
        """A new session gets the known nodes, then the learned announces
        and subscribes not sourced by its peer."""
        self.sync_nodes(session)
        rid = session.remote.node_id if session.remote else None
        for ann in announce_order(a for a in self.announces.values()
                                  if a.source != rid):
            self._send(session, MsgType.ANNOUNCE_INFO_ADV, ann)
        for (_, _, source), sub in self.subscribes.items():
            if source != rid:
                self._send(session, MsgType.SUBSCRIBE_INFO_ADV, sub)

    def sync_nodes(self, session: PeerSession) -> None:
        for via, info in list(self.advertised.values()):
            out = self._forwarded(info, via, session)
            if out is not None:
                self._sent[info.node_id][session.id] = out
                self._send(session, MsgType.NODE_INFO_ADV, out)

    def _source_gone(self, node_id: int) -> None:
        """Withdraw what an unreachable node announced and subscribed."""
        deadline = time.monotonic() + SUB_MARK_RETAIN_S
        for key, mark in self._sub_marks.items():
            if key[2] == node_id and (mark[3] is None or deadline < mark[3]):
                mark[3] = deadline
        for key in [k for k in self.subscribes if k[2] == node_id]:
            self._flood(None, MsgType.SUBSCRIBE_INFO_WD,
                        self.subscribes.pop(key))
        gone = [self.announces.pop(k) for k in list(self.announces)
                if k[2] == node_id]
        for ann in announce_order(gone):
            self._flood(None, MsgType.ANNOUNCE_INFO_WD, ann)

    # -- announces and subscribes -----------------------------------------

    def _announce(self, session: PeerSession, ann: AnnounceInfo) -> None:
        if ann.source == self.node_id:
            return
        held = self.announces.get(ann.key)
        if held is not None:
            if held.encoding != ann.encoding:
                log.warning(f"fabric transit: {session.tag} announce "
                            f"0x{ann.fullname_hash:016x} in encoding "
                            f"{ann.encoding} ignored; its publisher uses "
                            f"{held.encoding}")
            return
        self.announces[ann.key] = ann
        self._flood(session, MsgType.ANNOUNCE_INFO_ADV, ann)

    def _announce_withdrawn(self, session: PeerSession,
                            ann: AnnounceInfo) -> None:
        if self.announces.pop(ann.key, None) is None:
            return
        self._flood(session, MsgType.ANNOUNCE_INFO_WD, ann)

    def _subscribe(self, session: PeerSession, sub: SubscribeInfo) -> None:
        if sub.source == self.node_id:
            return
        key = sub.key
        mark = self._sub_marks.get(key)
        if mark is not None and mark[3] is not None and \
                time.monotonic() >= mark[3]:
            del self._sub_marks[key]
            mark = None
        if mark is not None:
            epoch, seq, withdrawn, _ = mark
            if sub.epoch != epoch:
                return
            resume = (sub.seq == seq and not withdrawn
                      and key not in self.subscribes)
            if not seq_newer(sub.seq, seq) and not resume:
                if sub.seq == seq and not withdrawn:
                    self._relay_live(session, sub)
                return
        self.subscribes[key] = sub
        self._sub_marks[key] = [sub.epoch, sub.seq, False,
                                None if mark is None else mark[3]]
        self._flood(session, MsgType.SUBSCRIBE_INFO_ADV, sub)

    def _relay_live(self, origin: PeerSession, sub: SubscribeInfo) -> None:
        """A live subscribe replayed at its current seq, as by a restarted
        session: on toward each publisher of the track, one hop, so the
        publisher's side sets up its path again (moq-fabric
        RelayLiveSubscribe)."""
        for source in dict.fromkeys(k[2] for k in self.announces
                                    if k[:2] == sub.track):
            if source in (self.node_id, sub.source, 0):
                continue
            s = self._route(source)
            if s is not None and s is not origin:
                self._send(s, MsgType.SUBSCRIBE_INFO_ADV, sub)

    def _subscribe_withdrawn(self, session: PeerSession,
                             sub: SubscribeInfo) -> None:
        key = sub.key
        held = self.subscribes.get(key)
        if held is None or held.epoch != sub.epoch or \
                not seq_newer(sub.seq, held.seq):
            return
        del self.subscribes[key]
        discard = self._sub_marks.get(key, [None] * 4)[3]
        self._sub_marks[key] = [sub.epoch, sub.seq, True, discard]
        self._flood(session, MsgType.SUBSCRIBE_INFO_WD, sub)

    def withdrew(self, sub: SubscribeInfo) -> bool:
        """The subscriber has withdrawn `sub`, or a later one."""
        mark = self._sub_marks.get(sub.key)
        if mark is None:
            return False
        epoch, seq, withdrawn, discard = mark
        return (withdrawn and epoch == sub.epoch
                and not seq_newer(sub.seq, seq)
                and (discard is None or time.monotonic() < discard))

    # -- subscribe node sets ---------------------------------------------

    def _sns(self, session: PeerSession, sns: NodeSet) -> None:
        key = (session.id, sns.sns_id)
        ing = self.ingress.get(key)
        new = ing is None
        if ing is None:
            ing = self.ingress[key] = Ingress(session.id, sns, session.scoped)
        ing.sns = sns
        ing.withdrawn = False
        ing.local = self.node_id in sns.nodes
        self._map(ing)
        if new:
            self._replay(session, ing)

    def _map(self, ing: Ingress) -> None:
        """One egress set per next-hop session reaching the ingress set's
        nodes. A set no longer wanted drains its open streams first."""
        want: Dict[int, Set[int]] = defaultdict(set)
        if not ing.withdrawn:
            for node_id in ing.sns.nodes:
                if node_id == self.node_id:
                    continue
                s = self._route(node_id)
                if s is None or s.state != "connected":
                    self.unrouted += 1
                    log.debug(f"fabric transit: no route to "
                              f"{node_id_format(node_id)} for sns "
                              f"{ing.sns.sns_id} of session "
                              f"{ing.session_id}; dropped")
                    continue
                if s.id != ing.session_id:
                    want[s.id].add(node_id)
        for sid, nodes in want.items():
            members = tuple(sorted(nodes))
            eg = ing.egress.get(sid)
            session = self.node.sessions[sid]
            if eg is None:
                eg = ing.egress[sid] = Egress(sid, NodeSet(
                    session.next_sns_id(), ing.sns.priority, members))
            elif (eg.sns.nodes == members and not eg.drain
                  and eg.sns.priority == ing.sns.priority):
                continue
            else:
                eg.sns = NodeSet(eg.sns.sns_id, ing.sns.priority, members)
                eg.drain = False
                if eg.timer is not None:
                    eg.timer.cancel()
                    eg.timer = None
            self._send(session, MsgType.SNS_ADV, eg.sns)
            self._sns_event("sns_forwarded", session, ing, eg.sns)
        for sid, eg in list(ing.egress.items()):
            if sid not in want:
                eg.drain = True
                self._release_idle(ing, eg)

    def _release_idle(self, ing: Ingress, eg: Egress) -> None:
        """Withdraw a draining set once unused for SNS_HOLD_S."""
        if eg.timer is not None:
            eg.timer.cancel()
            eg.timer = None
        if not eg.drain or eg.streams:
            return
        eg.ending = [out for out in eg.ending if out.queue]
        now = time.monotonic()
        if eg.ending:
            eg.used = now
        wait = 0.0 if eg.used is None else eg.used + SNS_HOLD_S - now
        if wait > 0:
            eg.timer = asyncio.get_running_loop().call_later(
                wait, self._release_idle, ing, eg)
        else:
            self._release(ing, eg)

    def _release(self, ing: Ingress, eg: Egress) -> None:
        if eg.timer is not None:
            eg.timer.cancel()
            eg.timer = None
        if ing.egress.get(eg.session_id) is eg:
            del ing.egress[eg.session_id]
        session = self.node.sessions.get(eg.session_id)
        if session is not None:
            self._send(session, MsgType.SNS_WD, eg.sns)
            self._sns_event("sns_withdrawn_forwarded", session, ing, eg.sns)
        if ing.withdrawn and not ing.egress and \
                self.ingress.get((ing.session_id, ing.sns.sns_id)) is ing:
            del self.ingress[(ing.session_id, ing.sns.sns_id)]

    def _sns_event(self, kind: str, session: PeerSession, ing: Ingress,
                   sns: NodeSet) -> None:
        self.node._record(kind, session, sns=sns.sns_id,
                          ingress_session=ing.session_id,
                          ingress_sns=ing.sns.sns_id,
                          nodes=[node_id_format(n) for n in sns.nodes])

    def _sns_withdrawn(self, session: PeerSession, sns: NodeSet) -> None:
        key = (session.id, sns.sns_id)
        self._stash_drop(session.id, sns.sns_id)
        ing = self.ingress.get(key)
        if ing is None:
            return
        ing.withdrawn = True
        self._map(ing)
        if not ing.egress:
            self.ingress.pop(key, None)

    # -- data ----------------------------------------------------------

    def stream_data(self, session: PeerSession, stream_id: int, data: bytes,
                    fin: bool) -> None:
        key = (session.id, stream_id)
        st = self._in.get(key)
        if st is None:
            st = self._in[key] = _In(stream_id)
        if st.dropped:
            if fin:
                self._in.pop(key, None)
            return
        if st.header is None:
            st.buf += data
            parsed: Optional[
                Tuple[Union[DataHeader, ChannelHeader], int]]
            try:
                if session.channels and is_channel(st.buf):
                    parsed = parse_channel_header(st.buf)
                else:
                    parsed = parse_data_header(st.buf, scoped=session.scoped)
            except WireError:
                # The session logs the malformed stream.
                st.dropped = True
                parsed = None
            if parsed is None:
                if fin:
                    self._in.pop(key, None)
                return
            st.header, st.offset = parsed
            head, st.buf = bytes(st.buf), bytearray()
            ing = self.ingress.get((session.id, st.header.sns_id))
            if ing is None:
                st.stash = []
                self._stash_add(session, st, ("s", stream_id), head)
                st.fin = fin
                return
            self._open(ing, st, stream_id, head, fin)
            return
        if st.stash is not None:
            self._stash_add(session, st, None, data)
            st.fin = fin
            return
        if st.local:
            if fin:
                self._in.pop(key, None)
            self.node.channels.data(session.id, stream_id, data, fin)
            return
        ing = st.ingress
        if ing is not None:
            ing.bytes += len(data)
            st.flow[1] += len(data)
        for eg, out in st.outs:
            eg.bytes += len(data)
            out.write(data, fin)
        if fin:
            self._end(st, stream_id, key)

    def _open(self, ing: Ingress, st: _In, stream_id: int, head: bytes,
              fin: bool) -> None:
        hdr = st.header
        assert hdr is not None
        channel = isinstance(hdr, ChannelHeader)
        if (channel and ing.local and not ing.withdrawn
                and self.node.channels is not None):
            key = (ing.session_id, stream_id)
            if self.node.channels.inbound(ing.session_id, stream_id, hdr,
                                          head[st.offset:], fin):
                self.channels_local += 1
                st.local = True
                if fin:
                    self._in.pop(key, None)
                return
        st.ingress = ing
        flow = st.flow = ([0, 0] if isinstance(hdr, ChannelHeader)
                          else ing.hashes.setdefault(hdr.track, [0, 0]))
        flow[0] += 1
        flow[1] += len(head)
        ing.streams += 1
        ing.bytes += len(head)
        if not ing.withdrawn:
            for eg in ing.egress.values():
                if eg.drain:
                    continue
                proto = self.node._protocols.get(eg.session_id)
                if proto is None or proto.terminated.is_set():
                    continue
                wire = self._egress_head(ing, proto, head, hdr, st.offset,
                                         eg.sns.sns_id)
                if wire is None:
                    continue
                out = _Out(proto,
                           proto._quic.get_next_available_stream_id(True))
                if channel:
                    self._hops[(eg.session_id, out.stream_id)] = (
                        ing.session_id, stream_id)
                eg.streams[stream_id] = out
                eg.stream_count += 1
                proto.tx_streams += 1
                eg.bytes += len(head)
                st.outs.append((eg, out))
                out.write(wire, fin, priority=hdr.priority)
        if channel:
            if st.outs:
                self.channels += 1
            else:
                st.fin = fin
                self._refuse(ing.session_id, st)
        if fin:
            self._end(st, stream_id, (ing.session_id, stream_id))

    def stream_stopped(self, session: PeerSession, stream_id: int) -> None:
        """A peer stopped a stream we send it. A node channel ends there,
        and its sender is stopped."""
        key = self._hops.get((session.id, stream_id))
        if key is not None:
            self._cut(key)

    def _cut(self, key: Key) -> None:
        """End the node channel from ingress `key` on every next hop and
        stop its sender."""
        st = self._in.get(key)
        if st is None:
            return
        self._end(st, key[1], key, reset=0)
        st.dropped = True
        self._in[key] = st
        self.node.stop_stream(*key)

    def _refuse(self, sid: int, st: _In) -> None:
        """Stop a node channel that goes no further; its later bytes are
        ignored."""
        if not isinstance(st.header, ChannelHeader):
            return
        self.channels_refused += 1
        st.dropped = True
        if not st.fin:
            self._in[(sid, st.stream_id)] = st
            self.node.stop_stream(sid, st.stream_id)

    def _egress_head(self, ing: Ingress, proto: "_PeerProtocol", data: bytes,
                     hdr: Union[DataHeader, ChannelHeader], offset: int,
                     sns_id: int) -> Optional[bytes]:
        """`data` (header first) as sent on `proto` under `sns_id`; None
        when its session cannot carry the scope or the channel."""
        out = proto.session
        if isinstance(hdr, ChannelHeader):
            if out is None or not out.channels:
                return None
            return rewrite_sns(data, sns_id)
        scoped = ing.scoped if out is None else out.scoped
        if not scoped and hdr.scope_id:
            self.scope_dropped += 1
            return None
        if scoped == ing.scoped:
            return rewrite_sns(data, sns_id)
        return reframe(data, hdr, offset, sns_id, scoped)

    def _end(self, st: _In, stream_id: int, key: Key,
             reset: Optional[int] = None) -> None:
        self._in.pop(key, None)
        ing = st.ingress
        for eg, out in st.outs:
            if reset is not None:
                out.reset(reset)
            if eg.streams.get(stream_id) is out:
                del eg.streams[stream_id]
            self._hops.pop((eg.session_id, out.stream_id), None)
            eg.used = time.monotonic()
            if out.queue:
                eg.ending = [o for o in eg.ending if o.queue] + [out]
            if eg.drain and ing is not None:
                self._release_idle(ing, eg)
        st.outs = []

    def stream_reset(self, session: PeerSession, stream_id: int,
                     code: int) -> None:
        key = (session.id, stream_id)
        st = self._in.get(key)
        if st is None:
            return
        if st.stash is not None:
            st.dropped = True
            self._in.pop(key, None)
            return
        if st.local:
            self._in.pop(key, None)
            self.node.channels.reset(session.id, stream_id, code)
            return
        self._end(st, stream_id, key, reset=code)

    def datagram(self, session: PeerSession, data: bytes) -> None:
        try:
            hdr, offset = parse_data_header(data, datagram=True,
                                            scoped=session.scoped)
        except WireError:
            return
        ing = self.ingress.get((session.id, hdr.sns_id))
        if ing is None:
            self._stash_add(session, None, ("d", hdr.sns_id), data)
            return
        self._forward_datagram(ing, hdr, offset, data)

    def _forward_datagram(self, ing: Ingress, hdr: DataHeader, offset: int,
                          data: bytes) -> None:
        ing.hashes.setdefault(hdr.track, [0, 0])[1] += len(data)
        ing.bytes += len(data)
        if ing.withdrawn:
            return
        for eg in ing.egress.values():
            if eg.drain:
                continue
            proto = self.node._protocols.get(eg.session_id)
            if proto is None or proto.terminated.is_set():
                continue
            wire = self._egress_head(ing, proto, data, hdr, offset,
                                     eg.sns.sns_id)
            if wire is None:
                continue
            if proto._quic.send_datagram_frame(wire):
                self.datagrams += 1
                proto.tx_datagrams += 1
                eg.bytes += len(data)
                eg.used = time.monotonic()
            else:
                self.datagrams_dropped += 1

    # -- stash -----------------------------------------------------------

    def _stash_add(self, session: PeerSession, st: Optional[_In],
                   item: Optional[tuple], data: bytes) -> None:
        sid = session.id
        full = (self._stash_bytes[sid] + len(data) > STASH_MAX_BYTES
                or (item is not None
                    and self._stash_items[sid] >= STASH_MAX_ITEMS))
        if full:
            self.stash_dropped += 1
            (log.warning if self.stash_dropped == 1 else log.debug)(
                f"fabric transit: {session.tag} data before its SNS over "
                f"the stash bound ({STASH_MAX_BYTES} bytes, "
                f"{STASH_MAX_ITEMS} items); dropped "
                f"{self.stash_dropped} so far")
            if st is not None:
                st.dropped = True
                if st.stash:
                    self._stash_bytes[sid] -= sum(len(c) for c in st.stash)
                st.stash = None
                self._refuse(sid, st)
            return
        self._stash_bytes[sid] += len(data)
        if st is not None:
            assert st.stash is not None
            st.stash.append(data)
        if item is not None:
            self._stash_items[sid] += 1
            hdr = st.header if st is not None else None
            sns_id = hdr.sns_id if hdr is not None else item[1]
            self._stash[sid].setdefault(sns_id, []).append(
                item if item[0] == "s" else ("d", data))

    def _stash_drop(self, sid: int, sns_id: int) -> None:
        for kind, value in self._stash.get(sid, {}).pop(sns_id, []):
            self._stash_items[sid] -= 1
            if kind == "d":
                self._stash_bytes[sid] -= len(value)
                continue
            st = self._in.pop((sid, value), None)
            if st is not None and st.stash:
                self._stash_bytes[sid] -= sum(len(c) for c in st.stash)
                self._refuse(sid, st)

    def _replay(self, session: PeerSession, ing: Ingress) -> None:
        sid = session.id
        items = self._stash.get(sid, {}).pop(ing.sns.sns_id, [])
        for kind, value in items:
            self._stash_items[sid] -= 1
            if kind == "d":
                self._stash_bytes[sid] -= len(value)
                hdr, offset = parse_data_header(value, datagram=True,
                                                scoped=session.scoped)
                self._forward_datagram(ing, hdr, offset, value)
                continue
            st = self._in.get((sid, value))
            if st is None or st.stash is None:
                continue
            chunks, st.stash = st.stash, None
            self._stash_bytes[sid] -= sum(len(c) for c in chunks)
            self._open(ing, st, value, b"".join(chunks), st.fin)

    # -- sessions --------------------------------------------------------

    def session_closed(self, session: PeerSession,
                       learned: List[int]) -> None:
        """Forget a closed session's sets and streams, then re-route the
        nodes it reached."""
        sid = session.id
        for hop, key in list(self._hops.items()):
            if key[0] == sid:
                del self._hops[hop]
            elif hop[0] == sid:
                self._cut(key)
        for sent in self._sent.values():
            sent.pop(sid, None)
        for key, ing in list(self.ingress.items()):
            if ing.session_id == sid:
                for eg in list(ing.egress.values()):
                    for out in eg.streams.values():
                        out.reset(0)
                    eg.streams.clear()
                ing.withdrawn = True
                for eg in list(ing.egress.values()):
                    self._release(ing, eg)
                self.ingress.pop(key, None)
            else:
                eg = ing.egress.pop(sid, None)
                if eg is not None and eg.timer is not None:
                    eg.timer.cancel()
                if ing.withdrawn and not ing.egress:
                    del self.ingress[key]
        for key in [k for k in self._in if k[0] == sid]:
            del self._in[key]
        self._stash.pop(sid, None)
        self._stash_bytes.pop(sid, None)
        self._stash_items.pop(sid, None)
        for node_id in learned:
            self._select(node_id)
        for node_id in [n for n, s in self.best.items() if s == sid]:
            self._select(node_id)
        for ing in list(self.ingress.values()):
            self._map(ing)

    # -- views -----------------------------------------------------------

    def open_streams(self, session_id: int) -> int:
        """Egress streams open toward a session."""
        return sum(len(eg.streams) for ing in self.ingress.values()
                   for sid, eg in ing.egress.items() if sid == session_id)

    def routes(self) -> List[Tuple[int, int, NodeInfo]]:
        """(node id, route session id, its advertisement) per known node."""
        return [(n, s, info) for n, (s, info) in self.advertised.items()]
