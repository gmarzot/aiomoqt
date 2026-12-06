"""A subscription the peer starts with PUBLISH is released after PUBLISH_DONE:
many in turn on one session, two at a time, leave no per-track state once the
grace ends. An await_publish() user, a register_publish_route() handler and a
SUBSCRIBE-started control, over raw QUIC and WebTransport at d18 and d22."""
import asyncio
import contextlib
from collections import defaultdict

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.delivery import StreamMapping
from aiomoqt.server import MOQTServer
from aiomoqt.track import PublishedTrack

from aiomoqt.tests._certs import CERT, KEY, requires_certs

pytestmark = requires_certs

_BASE_PORT = 38600
_DRAFTS = (18, 22)
_GRACE = 0.2
_ROUNDS = 30
_PER_ROUND = 2
_OBJECTS = 3

_CASES = pytest.mark.parametrize(
    "draft, use_quic", [(d, q) for d in _DRAFTS for q in (True, False)],
    ids=[f"d{d}-{'quic' if q else 'wt'}" for d in _DRAFTS
         for q in (True, False)])

# Receive state keyed by track alias.
_PER_ALIAS = ("_track_aliases", "_object_handlers", "_timing_watch",
              "_stream_end_handlers", "_track_default_priority",
              "_early_stream_ends", "_group_bound", "_track_bound",
              "_unbound_aliases", "_early_objects")


def _port(case, draft, use_quic):
    return _BASE_PORT + 10 * case + 2 * _DRAFTS.index(draft) + (not use_quic)


async def _until(check, timeout=5.0):
    async with asyncio.timeout(timeout):
        while not check():
            await asyncio.sleep(0.01)


class _Short(PublishedTrack):
    """Objects 0.._OBJECTS-1 of group 0, then End of Track and PUBLISH_DONE."""

    mapping = StreamMapping.PER_GROUP

    async def produce(self, out):
        for i in range(_OBJECTS):
            await out.write(0, i, b"%d" % i, group_start=i == 0)


@contextlib.asynccontextmanager
async def _peers(case, draft, use_quic):
    """Yields (publisher client session, receiving server session)."""
    port = _port(case, draft, use_quic)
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
            rx.PUBLISH_DONE_GRACE_S = _GRACE
            yield tx, rx
    finally:
        handle.close()


class _Receiver:
    """Objects and PUBLISH_DONEs per request id."""

    def __init__(self, rx):
        self.rx = rx
        self.objects = defaultdict(list)
        self.done = set()
        self.aliases = {}

    def on_object(self, rid):
        def received(m, *_):
            if m.payload:                      # not End of Track
                self.objects[rid].append(bytes(m.payload))
        return received

    def on_done(self, rid):
        return lambda _msg: self.done.add(rid)

    def accept(self, msg, handler_first=True):
        """publish_ok() with the object handler bound before or after."""
        rid, alias = msg.request_id, msg.track_alias
        self.aliases[rid] = alias
        self.rx.register_publish_done_handler(rid, self.on_done(rid))
        if handler_first:
            self.rx.register_object_handler(alias, self.on_object(rid))
        self.rx.publish_ok(msg, forward=1)
        if not handler_first:
            self.rx.register_object_handler(alias, self.on_object(rid))

    def finished(self, rids):
        return all(len(self.objects[r]) >= _OBJECTS and r in self.done
                   for r in rids)


async def _assert_released(rx, recv):
    with contextlib.suppress(TimeoutError):
        await _until(lambda: not rx._object_handlers, timeout=2.0)
    for name in _PER_ALIAS:
        held = getattr(rx, name, None) or {}
        assert not held, f"{name} still holds {sorted(held)[:8]}"
    assert not set(recv.done) & set(rx._publish_done_handlers)
    assert not rx._established_aliases
    assert rx._close_err is None


async def _churn(tx, rx, recv, ns, accepted):
    """_ROUNDS rounds of _PER_ROUND PUBLISHes; `accepted` yields the
    request ids the receiver accepted for one round."""
    n = 0
    for _ in range(_ROUNDS):
        for _ in range(_PER_ROUND):
            await _Short(tx, ns, f"t{n}").publish()
            n += 1
        rids = await accepted(_PER_ROUND)
        await _until(lambda: recv.finished(rids))
        assert [recv.objects[r] for r in rids] == [
            [b"%d" % i for i in range(_OBJECTS)]] * _PER_ROUND
    assert len(recv.done) == _ROUNDS * _PER_ROUND
    await asyncio.sleep(_GRACE)
    await _assert_released(rx, recv)


@_CASES
async def test_await_publish_subscriptions_are_released(draft, use_quic):
    async with _peers(0, draft, use_quic) as (tx, rx):
        recv = _Receiver(rx)

        async def accepted(k):
            rids = []
            for _ in range(k):
                msg = await rx.await_publish(timeout=5.0)
                recv.accept(msg, handler_first=True)
                rids.append(msg.request_id)
            return rids

        await _churn(tx, rx, recv, "churn/queue", accepted)


@_CASES
async def test_routed_publish_subscriptions_are_released(draft, use_quic):
    async with _peers(1, draft, use_quic) as (tx, rx):
        recv = _Receiver(rx)
        queue = asyncio.Queue()

        def route(msg):
            recv.accept(msg, handler_first=False)
            queue.put_nowait(msg.request_id)
        rx.register_publish_route("churn/route", route)

        async def accepted(k):
            return [await asyncio.wait_for(queue.get(), 5.0)
                    for _ in range(k)]

        await _churn(tx, rx, recv, "churn/route", accepted)


@_CASES
async def test_subscribe_started_subscriptions_are_released(draft, use_quic):
    async with _peers(2, draft, use_quic) as (tx, rx):
        recv = _Receiver(rx)
        n = 0
        for _ in range(_ROUNDS):
            subs = []
            for _ in range(_PER_ROUND):
                name = f"t{n}"
                n += 1
                track = _Short(tx, "churn/sub", name)
                track._quiet = True
                track.attach()
                rid = rx._next_request_id      # the id subscribe() takes
                subs.append(rx.subscribe(
                    "churn/sub", name, wait_response=True,
                    on_object=recv.on_object(rid), on_done=recv.on_done(rid)))
                recv.aliases[rid] = None
            await asyncio.wait_for(asyncio.gather(*subs), 5.0)
            rids = list(recv.aliases)[-_PER_ROUND:]
            await _until(lambda: recv.finished(rids))
        assert len(recv.done) == _ROUNDS * _PER_ROUND
        await asyncio.sleep(_GRACE)
        await _assert_released(rx, recv)
