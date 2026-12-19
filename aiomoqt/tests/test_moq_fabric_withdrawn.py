"""A subscriber leaving a fabric with a loop in it: its withdraw, at the
next seq, ends every session's copy of the subscribe, while one a peer
sends because it lost the subscriber ends that peer's copy only. Two
tracks, one of them kept. Sans-I/O against in-memory peers, then a
triangle of nodes over localhost raw QUIC."""
import asyncio

import pytest

from aiomoqt.moq_fabric import FabricNode
from aiomoqt.moq_fabric.wire import MsgType, NodeInfo, PathItem
from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._procs import free_udp_port
from aiomoqt.tests.test_moq_fabric_edge import _remote, _sub, _Wire
from aiomoqt.tests.test_moq_fabric_transit import _until

NS = (b"t", b"live")
TRACKS = (b"video", b"audio")
S, B, C, P = (0x0a0a0a0a0a0a0a0a, 0x0b0b0b0b0b0b0b0b, 0x0c0c0c0c0c0c0c0c,
              0x0e0e0e0e0e0e0e0e)


def _via(peer):
    """The subscriber S as `peer` advertises it."""
    return NodeInfo(S, contact="s", path=(PathItem(peer, 1, 100),))


def _names(node):
    return {s.name for s in node.remote_subscribes()}


def _loop(direct=True):
    """A transit node with peers B and C that both reach S, S itself
    connected if `direct`; each has passed on S's subscribes at seq 1."""
    t = FabricNode(label="T", transit=True, metric=100)
    ws = _Wire(t, 1, _remote(S, "s")) if direct else None
    wb, wc = _Wire(t, 2, _remote(B, "b")), _Wire(t, 3, _remote(C, "c"))
    for w, peer in ((wb, B), (wc, C)):
        w.send(MsgType.NODE_INFO_ADV, _via(peer))
    for w in (ws, wb, wc):
        for name in TRACKS:
            if w is not None:
                w.send(MsgType.SUBSCRIBE_INFO_ADV, _sub(S, NS, name))
    assert _names(t) == set(TRACKS)
    return t, ws, wb, wc


def _withdraw(wire, seq=2):
    wire.send(MsgType.SUBSCRIBE_INFO_WD, _sub(S, NS, b"video", seq=seq))


def test_the_subscribers_own_withdraw_ends_the_copies_of_other_peers():
    t, ws, _wb, _wc = _loop()
    _withdraw(ws)       # B and C hear of it from this node: no answer
    assert _names(t) == {b"audio"}


def test_a_withdraw_passed_on_leaves_the_subscribers_own_session_to_it():
    t, ws, wb, _wc = _loop()
    _withdraw(wb)
    assert [s.id for s, r in t.learned_subscribes()
            if r.body.name == b"video"] == [ws.session.id]
    _withdraw(ws)
    assert _names(t) == {b"audio"}


def test_a_withdraw_on_one_path_ends_the_copy_of_another():
    t, _ws, wb, _wc = _loop(direct=False)
    _withdraw(wb)
    assert _names(t) == {b"audio"}


def test_a_peer_that_lost_the_subscriber_speaks_for_its_own_path():
    t, _ws, wb, _wc = _loop(direct=False)
    wb.send(MsgType.NODE_INFO_WD, NodeInfo(S))
    _withdraw(wb, seq=1)
    assert _names(t) == set(TRACKS)


def test_a_subscribe_delayed_past_its_withdraw_is_not_learned():
    t, ws, wb, _wc = _loop()
    _withdraw(ws)
    late = _Wire(t, 4, _remote(P, "p"))
    late.send(MsgType.NODE_INFO_ADV, _via(P))
    late.send(MsgType.SUBSCRIBE_INFO_ADV, _sub(S, NS, b"video", seq=1))
    assert _names(t) == {b"audio"}
    # The viewer is back: seq 3 is a new subscribe.
    ws.send(MsgType.SUBSCRIBE_INFO_ADV, _sub(S, NS, b"video", seq=3))
    wb.send(MsgType.SUBSCRIBE_INFO_ADV, _sub(S, NS, b"video", seq=3))
    assert _names(t) == set(TRACKS)
    assert {r.body.seq for _s, r in t.learned_subscribes()
            if r.body.name == b"video"} == {3}


def test_a_peers_loss_of_the_subscriber_is_not_passed_on():
    """Each node withdraws for its own peers what it no longer reaches."""
    t, _ws, wb, wc = _loop()
    _withdraw(wb, seq=1)
    assert wc.remote.rx_msgs["SUBSCRIBE_INFO_WD"] == 0
    assert len(t.transit.subscribes) == len(TRACKS)


async def _no_withdraw():
    """A node's stop() then closes as a crash would."""


@requires_certs
@pytest.mark.parametrize("crash", [False, True], ids=["stop", "crash"])
async def test_a_subscriber_gone_from_a_triangle_is_forgotten(crash):
    """Its sessions close one after the other, so each of the two left
    hears from the other first or second."""
    ports = [free_udp_port() for _ in range(2)]
    left = [FabricNode(label=f"n{i}", bind="127.0.0.1", port=p, cert=CERT,
                       key=KEY, transit=True, redial_interval=0.2,
                       peers=[("127.0.0.1", q) for q in ports[:i]])
            for i, p in enumerate(ports)]
    async with left[0], left[1]:
        for first in (0, 1):
            rx = FabricNode(label=f"rx{first}", redial_interval=0.2,
                            peers=[("127.0.0.1", p) for p in ports])
            await rx.start()
            try:
                await _until(lambda: len(rx.connected()) == 2)
                for name in TRACKS:
                    rx.subscribe(NS, name)
                await _until(lambda: all(
                    _names(n) == set(TRACKS) for n in left))
                # For the copies passed on; a node sends none of a subscribe
                # it first heard from the other.
                await asyncio.sleep(0.1)
                if crash:
                    rx.withdraw_originated = _no_withdraw
                    (near,) = [s for s in rx.connected() if
                               s.remote.node_id == left[first].node_id]
                    rx._protocols[near.id].close()
                    await asyncio.sleep(0.1)
            finally:
                await rx.stop()
            await _until(lambda: not any(
                list(n.learned_subscribes()) for n in left))
