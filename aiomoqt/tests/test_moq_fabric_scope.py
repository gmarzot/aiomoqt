"""moq-fabric scope IDs: a node with an unscoped (moq-fabric, 0.1.3) peer
and a moq-fabric-01 peer at once, as a transit node and as a leaf: scope 0
reaches both, another scope only the -01 peer; a refused CONNECT closes
the session and the dialer redials. Sans-I/O, then localhost raw QUIC."""
import asyncio

import pytest

from aiomoqt.moq_fabric import node as node_mod
from aiomoqt.moq_fabric import FabricNode, track_hashes
from aiomoqt.moq_fabric.session import PeerSession
from aiomoqt.moq_fabric.wire import (ALPN, ALPN_UNSCOPED, ConnectCode,
                                     ConnectResponse, MsgType)
from aiomoqt.tests.test_moq_fabric_edge import _ann, _remote, _sub, _Wire
from aiomoqt.tests.test_moq_fabric_transit import (_dial, _groups, _listen,
                                                   _Sink, _until, _want)

from aiomoqt.tests._certs import requires_certs

NS = (b"s", b"live")
H = track_hashes(NS, b"video").fullname
SCOPE = 7
_BASE_PORT = 33680
A, B, P = 0x0a0a0a0a0a0a0a0a, 0x0b0b0b0b0b0b0b0b, 0x0e0e0e0e0e0e0e0e


class _Unscoped(FabricNode):
    """A 0.1.3 node: offers moq-fabric only."""

    def _quic_config(self, client, host=""):
        cfg = super()._quic_config(client, host)
        cfg.alpn_protocols = [ALPN_UNSCOPED]
        return cfg


# -- sans-I/O ---------------------------------------------------------

def test_transit_floods_scope_0_to_both_and_others_to_scoped_only():
    t = FabricNode(label="T", transit=True)
    wp = _Wire(t, 1, _remote(P, "p"))
    wa = _Wire(t, 2, _remote(A, "a"), alpn=ALPN_UNSCOPED)
    wb = _Wire(t, 3, _remote(B, "b"))
    for scope in (0, SCOPE):
        wp.send(MsgType.ANNOUNCE_INFO_ADV,
                _ann(P, NS, b"video", scope_id=scope))
    wb.send(MsgType.SUBSCRIBE_INFO_ADV, _sub(B, NS, b"video",
                                             scope_id=SCOPE))
    assert {k[0] for k in t.transit.announces} == {0, SCOPE}
    assert {k[0] for k in wb.remote.announces} == {0, SCOPE}
    assert {k[0] for k in wa.remote.announces} == {0}
    assert wa.session.scope_skipped == 2
    assert (SCOPE, H, B) in wp.remote.subscribes
    assert not wa.remote.subscribes
    # A late unscoped peer gets scope 0 only.
    wa2 = _Wire(t, 4, _remote(0x0c0c0c0c0c0c0c0c, "c"), alpn=ALPN_UNSCOPED)
    assert {k[0] for k in wa2.remote.announces} == {0}


def test_connect_response_error_closes_the_session():
    node = FabricNode(label="edge")
    w = _Wire(node, 1, _remote(P, "p"))
    assert w.session.state == "connected"
    w.session.state = "connecting"
    w.remote.send(MsgType.CONNECT_RESPONSE,
                  ConnectResponse(ConnectCode.CONNECT_ERROR))
    w.control(b"")
    assert w.session.state == "closed"
    assert [e["kind"] for e in node.events][-2:] == ["connect_error",
                                                     "closed"]


# -- localhost raw QUIC -------------------------------------------------

async def _carries(pub, a, b):
    """`pub` publishes video in scope 0 and SCOPE; `a` (unscoped) and `b`
    pull it; only `b` gets SCOPE."""
    v0 = pub.publish(NS, "video")
    v7 = pub.publish(NS, "video", scope_id=SCOPE)
    assert v0.fullname_hash == v7.fullname_hash == H
    await _until(lambda: {x.scope_id for x in b.remote_announces()}
                 == {0, SCOPE} and a.remote_announces())
    assert {x.scope_id for x in a.remote_announces()} == {0}
    a0, b0, b7 = _Sink(), _Sink(), _Sink()
    a.pull(NS, "video", a0)
    b.pull(NS, "video", b0)
    b.pull(NS, "video", b7, scope_id=SCOPE)
    # Never sent on a's unscoped session.
    a.subscribe(NS, "video", scope_id=SCOPE)
    assert a.connected()[0].scope_skipped >= 1

    def nodes(track):
        return {n for sns in track.origin.sns.values() for n in sns.nodes}
    await _until(lambda: nodes(v0) == {a.node_id, b.node_id}
                 and nodes(v7) == {b.node_id})
    await _groups(v0, 0, 4)
    await _groups(v7, 10, 4)
    assert v0.datagram(20, 0, b"d0") >= 1 and v7.datagram(30, 0, b"d7") >= 1
    await _until(lambda: set(a0.objects) >= _want(0, 4)
                 and set(b0.objects) >= _want(0, 4)
                 and set(b7.objects) >= _want(10, 4)
                 and (20, None, 0) in b0.objects
                 and (20, None, 0) in a0.objects
                 and (30, None, 0) in b7.objects)
    assert set(a0.objects) == _want(0, 4) | {(20, None, 0)}
    assert set(b0.objects) == set(a0.objects)
    assert set(b7.objects) == _want(10, 4) | {(30, None, 0)}
    assert not (a0.dups or b0.dups or b7.dups)
    for n in (pub, a, b):
        assert not any(s.bad_data for s in n.sessions.values())


@requires_certs
@pytest.mark.asyncio
async def test_transit_node_with_an_unscoped_and_a_scoped_peer():
    port = _BASE_PORT
    t = _listen(port, "T", transit=True)
    p = _dial([port], "P")
    a = _dial([port], "A", _Unscoped)
    b = _dial([port], "B")
    async with t, p, a, b:
        await _until(lambda: len(t.connected()) == 3
                     and all(s.remote for s in t.connected()))
        assert {s.remote.contact: s.alpn for s in t.connected()} == {
            "P": ALPN, "A": ALPN_UNSCOPED, "B": ALPN}
        await _carries(p, a, b)
        h7 = (SCOPE, H, a.node_id)
        assert h7 not in t.transit.subscribes
        # Unscoped to scoped through T: a's track reaches b.
        audio = a.publish(NS, "audio")
        rx = _Sink()
        await _until(lambda: any(x.name == b"audio"
                                 for x in b.remote_announces()))
        b.pull(NS, "audio", rx)
        await _until(lambda: audio.subscribed)
        await _groups(audio, 0, 3)
        await _until(lambda: set(rx.objects) >= _want(0, 3))
        assert set(rx.objects) == _want(0, 3) and not rx.dups
        assert t.transit.scope_dropped == 0


@requires_certs
@pytest.mark.asyncio
async def test_leaf_with_an_unscoped_and_a_scoped_peer():
    port = _BASE_PORT + 1
    pub = _listen(port, "P")
    a = _dial([port], "A", _Unscoped)
    b = _dial([port], "B")
    async with pub, a, b:
        await _until(lambda: len(pub.connected()) == 2
                     and all(s.remote for s in pub.connected()))
        await _carries(pub, a, b)
        (sa,) = [s for s in pub.connected() if s.alpn == ALPN_UNSCOPED]
        assert sa.scope_skipped >= 1


class _Refusing(PeerSession):
    """An acceptor that refuses the first `refusals` CONNECTs."""
    refusals = 0

    def send(self, msg_type, body):
        if (msg_type == MsgType.CONNECT_RESPONSE and not self.dialer
                and _Refusing.refusals):
            _Refusing.refusals -= 1
            body = ConnectResponse(ConnectCode.CONNECT_ERROR)
        super().send(msg_type, body)


@requires_certs
@pytest.mark.asyncio
async def test_connect_error_closes_and_redials(monkeypatch):
    monkeypatch.setattr(node_mod, "PeerSession", _Refusing)
    monkeypatch.setattr(_Refusing, "refusals", 2)
    port = _BASE_PORT + 2
    t = _listen(port, "T", transit=True)
    a = _dial([port], "A")
    async with t, a:
        await _until(lambda: a.connected())
        await asyncio.sleep(0.1)
    kinds = [e["kind"] for e in a.events]
    assert kinds.count("connect_error") == 2
    first = kinds.index("connect_error")
    assert "closed" in kinds[first:] and kinds[-1] == "stop"
    states = [s.state for s in sorted(a.sessions.values(),
                                      key=lambda s: s.id)]
    assert states == ["closed"] * 3
    assert [e["kind"] for e in a.events if e["kind"] == "connected"] == [
        "connected"]
