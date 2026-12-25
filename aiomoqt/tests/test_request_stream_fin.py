"""A finished request's stream is closed in both directions and returned to
the transport, leaving no request stream state on either end: 1000
subscriptions in turn on one session, started by PUBLISH or by SUBSCRIBE
(more than a session's bidi stream credit), a PUBLISH answered after its
publisher finished, refused PUBLISHes and withdrawn namespaces. Raw QUIC
and WebTransport at d18, d20 and d22."""
import asyncio
import contextlib

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.server import MOQTServer
from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests.test_publish_done_release import (
    _OBJECTS, _Receiver, _Short, _until)

pytestmark = requires_certs

_BASE_PORT = 39200
_DRAFTS = (18, 20, 22)
_TOTAL = 1000
_WINDOW = 25

_CASES = pytest.mark.parametrize(
    "draft, use_quic", [(d, q) for d in _DRAFTS for q in (True, False)],
    ids=[f"d{d}-{'quic' if q else 'wt'}" for d in _DRAFTS
         for q in (True, False)])

_REQUEST_TABLES = ("_bidi_streams", "_bidi_stream_requests",
                   "_request_stream_ends", "_request_stream_updates",
                   "_tx_updates", "_peer_requests",
                   "_cancelled_request_streams")


@contextlib.asynccontextmanager
async def _peers(case, draft, use_quic):
    """Yields (client session, server session)."""
    port = _BASE_PORT + 10 * case + 2 * _DRAFTS.index(draft) + (not use_quic)
    peer = asyncio.get_running_loop().create_future()
    server = MOQTServer(host="localhost", port=port, certificate=CERT,
                        private_key=KEY, path="/", use_quic=use_quic,
                        supported_drafts=draft)
    server.register_session_handler(
        lambda s: peer.done() or peer.set_result(s))
    handle = await server.serve()
    try:
        client = MOQTClient("localhost", port, path="/", use_quic=use_quic,
                            verify_tls=False, supported_drafts=draft)
        async with client.connect() as tx:
            await tx.client_session_init()
            rx = await asyncio.wait_for(peer, 5.0)
            rx.PUBLISH_DONE_GRACE_S = 0.2
            yield tx, rx
    finally:
        handle.close()


def _held(session):
    return {name: len(getattr(session, name, None) or ())
            for name in _REQUEST_TABLES}


async def _assert_empty(*sessions):
    with contextlib.suppress(TimeoutError):
        await _until(lambda: not any(any(_held(s).values())
                                     for s in sessions), timeout=2.0)
    for s in sessions:
        assert not any(_held(s).values()), _held(s)
        assert s._close_err is None


def _check(recv, rids):
    assert [recv.objects[r] for r in rids] == [
        [b"%d" % i for i in range(_OBJECTS)]] * len(rids)


@_CASES
async def test_publish_started_request_streams_close(draft, use_quic):
    async with _peers(0, draft, use_quic) as (tx, rx):
        recv = _Receiver(rx)
        for n in range(0, _TOTAL, _WINDOW):
            for i in range(n, n + _WINDOW):
                track = _Short(tx, "fin/pub", f"t{i}")
                track._quiet = True
                await track.publish()
            rids = []
            for _ in range(_WINDOW):
                msg = await rx.await_publish(timeout=5.0)
                recv.accept(msg)
                rids.append(msg.request_id)
            await _until(lambda: recv.finished(rids))
            _check(recv, rids)
        assert len(recv.done) == _TOTAL
        await _assert_empty(tx, rx)


@_CASES
async def test_subscribe_started_request_streams_close(draft, use_quic):
    async with _peers(1, draft, use_quic) as (tx, rx):
        recv = _Receiver(rx)
        for n in range(0, _TOTAL, _WINDOW):
            subs, rids = [], []
            for i in range(n, n + _WINDOW):
                track = _Short(tx, "fin/sub", f"t{i}")
                track._quiet = True
                track.attach()
                rid = rx._next_request_id      # the id subscribe() takes
                rids.append(rid)
                subs.append(rx.subscribe(
                    "fin/sub", f"t{i}", wait_response=True,
                    on_object=recv.on_object(rid), on_done=recv.on_done(rid)))
            await asyncio.wait_for(asyncio.gather(*subs), 5.0)
            await _until(lambda: recv.finished(rids))
            _check(recv, rids)
        assert len(recv.done) == _TOTAL
        await _assert_empty(tx, rx)


@_CASES
async def test_reply_after_the_publisher_finished(draft, use_quic):
    # PUBLISH_DONE and FIN before the PUBLISH is answered: the reply is
    # still sent, then the stream closes.
    async with _peers(2, draft, use_quic) as (tx, rx):
        for i in range(2):
            sent = tx.publish("fin/early", f"t{i}")
            rid = sent.request_id
            await _until(lambda: rid in tx._bidi_streams)
            tx.subscribe_done(rid)
            msg = await rx.await_publish(timeout=5.0)
            sid = rx._bidi_streams[msg.request_id]
            await _until(lambda: rx._request_stream_ends.get(sid, 0)
                         & rx._PEER_HALF)
            assert rx._request_stream_ends[sid] & rx._LOCAL_HALF == 0
            rx.publish_ok(msg, forward=1)
            await _assert_empty(tx, rx)


@_CASES
async def test_refused_publish_streams_close(draft, use_quic):
    # A refused PUBLISH owes no PUBLISH_DONE: the publisher FINs too.
    async with _peers(3, draft, use_quic) as (tx, rx):
        for i in range(20):
            tx.publish("fin/refused", f"t{i}")
            msg = await rx.await_publish(timeout=5.0)
            rx.subscribe_error(msg.request_id, reason="refused")
        await _assert_empty(tx, rx)


@_CASES
async def test_withdrawn_namespace_streams_close(draft, use_quic):
    async with _peers(4, draft, use_quic) as (tx, rx):
        for i in range(20):
            await asyncio.wait_for(tx.publish_namespace(
                f"fin/ns{i}", wait_response=True), 5.0)
            tx.publish_namespace_done(f"fin/ns{i}")
        await _assert_empty(tx, rx)
