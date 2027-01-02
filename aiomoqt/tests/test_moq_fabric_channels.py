"""moq-fabric node channels: forwarded by a transit node toward their one
target with the SNS id rewritten, stops passed back to the sender, and
refused where they cannot go on. Sans-I/O, then localhost raw QUIC."""
import asyncio

import pytest
from aiopquic.quic.events import (StopSendingReceived, StreamDataReceived,
                                  StreamReset)

from aiomoqt.moq_fabric import FabricNode, track_hashes
from aiomoqt.moq_fabric import transit as transit_mod
from aiomoqt.moq_fabric.node import _PeerProtocol
from aiomoqt.moq_fabric.wire import (ALPN, ALPN_01, ALPN_UNSCOPED,
                                     ChannelHeader, DataType, MsgType,
                                     NodeInfo, NodeSet, PathItem, rewrite_sns)
from aiomoqt.tests._certs import requires_certs
from aiomoqt.tests.test_moq_fabric_edge import _remote, _Wire
from aiomoqt.tests.test_moq_fabric_transit import (NS, _chunk, _dial,
                                                   _groups, _listen, _Sink,
                                                   _stream, _until, _want)

_BASE_PORT = 33720
A, B, C, P = (0x0a0a0a0a0a0a0a0a, 0x0b0b0b0b0b0b0b0b, 0x0c0c0c0c0c0c0c0c,
              0x0e0e0e0e0e0e0e0e)


def _head(sns_id, dtype=DataType.APP_DATA, source=P):
    return ChannelHeader(dtype, sns_id, source, 5, 0).encode()


def _line(target=B, alpn=None, sns_id=7):
    """T between P, the sender, on session 1 and B on session 2, with the
    SNS for `target`."""
    t = FabricNode(label="T", transit=True)
    wp = _Wire(t, 1, _remote(P, "p"))
    wb = _Wire(t, 2, _remote(B, "b"), alpn=alpn)
    wp.send(MsgType.SNS_ADV, NodeSet(sns_id, 128, (target,)))
    return t, wp, wb


def _stop(node, wire, stream_id):
    node._on_stop_sending(wire.proto, StopSendingReceived(
        stream_id=stream_id, error_code=0))


def _reset(node, wire, stream_id, code=0):
    node._on_stream_reset(wire.proto, StreamReset(
        stream_id=stream_id, error_code=code))


# -- sans-I/O ---------------------------------------------------------

@pytest.mark.parametrize("dtype", [3, 4, 5, 6])
def test_forwarded_with_only_the_sns_id_changed(dtype):
    t, wp, wb = _line()
    wire = _head(7, dtype) + b"hello"
    for i in range(len(wire)):
        _chunk(t, wp, 3, wire[i:i + 1])
    _chunk(t, wp, 3, b" world", fin=True)
    (sid,) = wb.quic.data
    assert bytes(wb.quic.data[sid]) == rewrite_sns(wire, 1) + b" world"
    assert wb.quic.fins == {sid} and not wp.quic.stops
    assert (t.transit.channels, t.transit.channels_refused) == (1, 0)
    assert not t.transit._in and not t.transit._hops
    assert not t.sessions[1].bad_data


def test_a_header_alone_opens_the_next_hop():
    t, wp, wb = _line()
    _chunk(t, wp, 3, _head(7))
    assert [bytes(v) for v in wb.quic.data.values()] == [_head(1)]


def test_the_senders_reset_is_passed_on():
    t, wp, wb = _line()
    _chunk(t, wp, 3, _head(7) + b"x")
    _reset(t, wp, 3, 5)
    assert list(wb.quic.resets.values()) == [5]
    assert not t.transit._in and not t.transit._hops


def test_a_stop_goes_back_to_the_sender():
    t, wp, wb = _line()
    _chunk(t, wp, 3, _head(7) + b"x")
    _chunk(t, wp, 7, _head(7) + b"y")
    first, second = wb.quic.data
    _stop(t, wb, first)
    assert wp.quic.stops == [3] and list(wb.quic.resets) == [first]
    # Bytes still on their way are ignored, the other channel goes on.
    _chunk(t, wp, 3, b"late")
    _chunk(t, wp, 7, b"z")
    assert bytes(wb.quic.data[first]) == _head(1) + b"x"
    assert bytes(wb.quic.data[second]) == _head(1) + b"yz"
    _reset(t, wp, 3)
    _stop(t, wb, first)
    assert wp.quic.stops == [3] and list(t.transit._in) == [(1, 7)]


def test_a_stop_of_a_track_stream_is_not_passed_back():
    t, wp, wb = _line()
    head, objs, _ = _stream(7, track_hashes(NS, b"video").fullname, 0, 2)
    _chunk(t, wp, 3, head + objs[0])
    (sid,) = wb.quic.data
    _stop(t, wb, sid)
    _chunk(t, wp, 3, objs[1])
    assert not wp.quic.stops
    assert bytes(wb.quic.data[sid]).endswith(objs[1])


def test_refused_for_this_node_or_without_a_route():
    for target in (None, C):
        t = FabricNode(label="T", transit=True)
        wp = _Wire(t, 1, _remote(P, "p"))
        wp.send(MsgType.SNS_ADV, NodeSet(7, 128, (target or t.node_id,)))
        _chunk(t, wp, 3, _head(7) + b"x")
        _chunk(t, wp, 3, b"late")
        assert wp.quic.stops == [3]
        assert t.transit.channels_refused == 1
        # One that has already ended needs no stop.
        _chunk(t, wp, 7, _head(7) + b"x", fin=True)
        assert wp.quic.stops == [3]
        _reset(t, wp, 3)
        assert not t.transit._in


@pytest.mark.parametrize("alpn", [ALPN_01, ALPN_UNSCOPED])
def test_refused_toward_a_peer_without_channels(alpn):
    t, wp, wb = _line(alpn=alpn)
    _chunk(t, wp, 3, _head(7) + b"x")
    assert wp.quic.stops == [3] and not wb.quic.data


def test_a_channel_type_on_moq_fabric_01_is_malformed():
    t = FabricNode(label="T", transit=True)
    wp = _Wire(t, 1, _remote(P, "p"), alpn=ALPN_01)
    wb = _Wire(t, 2, _remote(B, "b"))
    wp.send(MsgType.SNS_ADV, NodeSet(7, 128, (B,)))
    _chunk(t, wp, 3, _head(7) + b"x")
    assert t.sessions[1].bad_data == 1
    assert not wp.quic.stops and not wb.quic.data


def test_waits_for_its_sns():
    t = FabricNode(label="T", transit=True)
    wp = _Wire(t, 1, _remote(P, "p"))
    wb = _Wire(t, 2, _remote(B, "b"))
    _chunk(t, wp, 3, _head(9) + b"x")
    _chunk(t, wp, 3, b"y")
    assert not wb.quic.data and not wp.quic.stops
    wp.send(MsgType.SNS_ADV, NodeSet(9, 128, (B,)))
    _chunk(t, wp, 3, b"z", fin=True)
    assert [bytes(v) for v in wb.quic.data.values()] == [_head(1) + b"xyz"]
    assert not t.transit._stash_bytes[1]


def test_refused_over_the_stash_bound(monkeypatch):
    monkeypatch.setattr(transit_mod, "STASH_MAX_BYTES", 30)
    t = FabricNode(label="T", transit=True)
    wp = _Wire(t, 1, _remote(P, "p"))
    _chunk(t, wp, 3, _head(9) + b"x")
    _chunk(t, wp, 3, b"y" * 20)
    assert wp.quic.stops == [3] and t.transit.stash_dropped == 1
    _reset(t, wp, 3)
    assert not t.transit._in


def test_refused_when_its_sns_is_withdrawn_unseen():
    t = FabricNode(label="T", transit=True)
    wp = _Wire(t, 1, _remote(P, "p"))
    _chunk(t, wp, 3, _head(9) + b"x")
    t.transit._sns_withdrawn(t.sessions[1], NodeSet(9))
    assert wp.quic.stops == [3] and not t.transit._stash_bytes[1]
    _chunk(t, wp, 3, b"late")
    assert len(wp.quic.stops) == 1


def test_a_lost_next_hop_stops_the_sender():
    t, wp, wb = _line()
    _chunk(t, wp, 3, _head(7) + b"x")
    wb.close()
    assert wp.quic.stops == [3] and not t.transit._hops


def test_a_lost_sender_resets_the_next_hop():
    t, wp, wb = _line()
    _chunk(t, wp, 3, _head(7) + b"x")
    wp.close()
    assert len(wb.quic.resets) == 1
    assert not t.transit._hops and not t.transit._in


async def test_a_path_move_keeps_open_channels_on_the_old_path(monkeypatch):
    monkeypatch.setattr(transit_mod, "SNS_HOLD_S", 0.05)
    t = FabricNode(label="T", transit=True)
    wp = _Wire(t, 1, _remote(P, "p"))
    wa = _Wire(t, 2, _remote(A, "a"))
    wc = _Wire(t, 3, _remote(C, "c"))
    for w, metric in ((wa, 100), (wc, 200)):
        w.send(MsgType.NODE_INFO_ADV, NodeInfo(B, contact="b", path=(
            PathItem(w.remote.local.node_id, 1, metric),)))
    wp.send(MsgType.SNS_ADV, NodeSet(7, 128, (B,)))
    _chunk(t, wp, 3, _head(7) + b"1")
    wa.send(MsgType.NODE_INFO_WD, NodeInfo(B, contact="b"))
    _chunk(t, wp, 3, b"2")
    _chunk(t, wp, 7, _head(7) + b"3")
    assert [bytes(v)[19:] for v in wa.quic.data.values()] == [b"12"]
    assert [bytes(v)[19:] for v in wc.quic.data.values()] == [b"3"]
    (old,), (new,) = wa.quic.data, wc.quic.data
    _stop(t, wc, new)
    _stop(t, wa, old)
    assert wp.quic.stops == [7, 3]
    await asyncio.sleep(0.1)
    (ing,) = t.transit.ingress.values()
    assert set(ing.egress) == {3}


def test_a_leaf_refuses():
    leaf = FabricNode(label="leaf")
    wp = _Wire(leaf, 1, _remote(P, "p"))
    wp.send(MsgType.SNS_ADV, NodeSet(7, 128, (leaf.node_id,)))
    _chunk(leaf, wp, 3, _head(7)[:1])
    assert not wp.quic.stops
    _chunk(leaf, wp, 3, _head(7)[1:] + b"x")
    _chunk(leaf, wp, 3, b"y")
    assert wp.quic.stops == [3] and not leaf.sessions[1].bad_data
    _stop(leaf, wp, 2)


# -- localhost raw QUIC -------------------------------------------------

class _Tap(_PeerProtocol):
    """Records the data streams and stops a node receives."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.rx, self.stopped = {}, []

    def quic_event_received(self, event):
        if isinstance(event, StreamDataReceived) and event.stream_id & 2:
            self.rx.setdefault(event.stream_id, bytearray()).extend(
                event.data)
        elif isinstance(event, StopSendingReceived):
            self.stopped.append(event.stream_id)
        super().quic_event_received(event)


class _TapNode(FabricNode):
    alpns = None

    def _new_protocol(self, quic, stream_handler=None, **kw):
        return _Tap(quic, stream_handler, node=self, **kw)

    def _quic_config(self, client, host=""):
        cfg = super()._quic_config(client, host)
        if self.alpns:
            cfg.alpn_protocols = self.alpns
        return cfg


class _Node01(_TapNode):
    """A node of the release before node channels."""
    alpns = [ALPN_01, ALPN_UNSCOPED]


def _open(node, target, payload, sns_id=900):
    """Open a node channel by hand: its SNS, then the stream."""
    (session,), (proto,) = node.connected(), node._protocols.values()
    session.send(MsgType.SNS_ADV, NodeSet(sns_id, 5, (target,)))
    node._flush(proto)
    sid = proto._quic.get_next_available_stream_id(True)
    proto._quic.send_stream_data(
        sid, _head(sns_id, source=node.node_id) + payload)
    return proto, sid


@requires_certs
@pytest.mark.asyncio
async def test_refused_by_the_target_across_a_transit_node():
    port = _BASE_PORT
    t = _listen(port, "T", transit=True)
    a = _dial([port], "A", _TapNode)
    b = _dial([port], "B", _TapNode)
    async with t, a, b:
        await _until(lambda: len(t.connected()) == 2
                     and len(a.connected()) == len(b.connected()) == 1)
        assert {s.alpn for s in t.connected()} == {ALPN}
        proto, sid = _open(a, b.node_id, b"hello")
        await _until(lambda: sid in proto.stopped)
        (pb,) = b._protocols.values()
        assert [bytes(v)[19:] for v in pb.rx.values()] == [b"hello"]
        # T itself serves none either.
        proto, sid = _open(a, t.node_id, b"hi", sns_id=901)
        await _until(lambda: sid in proto.stopped)
        assert (t.transit.channels, t.transit.channels_refused) == (1, 1)
        assert not any(s.bad_data for n in (t, a, b)
                       for s in n.sessions.values())


@requires_certs
@pytest.mark.asyncio
@pytest.mark.parametrize("old", ["publisher", "viewer"])
async def test_tracks_cross_between_the_versions(old):
    """A moq-fabric-01 node and a moq-fabric-02 node either side of T."""
    port = _BASE_PORT + 1 + ["publisher", "viewer"].index(old)
    t = _listen(port, "T", transit=True)
    a = _dial([port], "A", _Node01 if old == "publisher" else _TapNode)
    b = _dial([port], "B", _Node01 if old == "viewer" else _TapNode)
    async with t, a, b:
        await _until(lambda: len(t.connected()) == 2
                     and all(s.remote for s in t.connected()))
        assert {s.alpn for s in t.connected()} == {ALPN, ALPN_01}
        for scope in (0, 7):
            track = a.publish("e/live", "video", scope_id=scope)
            sink = _Sink()
            await _until(lambda: any(x.scope_id == scope
                                     for x in b.remote_announces()))
            b.pull("e/live", "video", sink, scope_id=scope)
            await _until(lambda: track.subscribed)
            await _groups(track, 0, 4)
            await _until(lambda: set(sink.objects) >= _want(0, 4))
            assert set(sink.objects) == _want(0, 4) and not sink.dups
        assert not any(s.bad_data for n in (t, a, b)
                       for s in n.sessions.values())
