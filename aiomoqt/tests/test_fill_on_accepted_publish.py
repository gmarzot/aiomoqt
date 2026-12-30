"""A fill asked for by REQUEST_UPDATE on a subscription the peer started
with PUBLISH (d20 §5.1.3, d22 §3.4): its stream is admitted under the
update's Request ID, its objects reach that ID's handler, and PUBLISH_DONE's
Stream Count, which counts it, is met. Directly and through the relay, raw
QUIC and WebTransport, d20 and d22."""
import asyncio
import contextlib
import logging

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.messages.params import D20ParamType, LocationFilter
from aiomoqt.server import MOQTServer
from aiomoqt.track import PublishedTrack
from aiomoqt.types import ParamType

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._mcp import via_relay

pytestmark = requires_certs

_BASE = 45300
_DRAFTS = (20, 22)
_NS = "fill/accepted"
_GROUP = 10
_HISTORY = 3          # groups published before the PUBLISH
_GRACE = 30.0         # PUBLISH_DONE grace: only the Stream Count ends sooner

_CASES = pytest.mark.parametrize(
    "draft, use_quic", [(d, q) for d in _DRAFTS for q in (True, False)],
    ids=[f"d{d}-{'quic' if q else 'wt'}" for d in _DRAFTS
         for q in (True, False)])


def _port(case, draft, use_quic):
    return _BASE + 10 * case + 2 * _DRAFTS.index(draft) + (not use_quic)


async def _until(cond, what, timeout=8.0):
    try:
        async with asyncio.timeout(timeout):
            while not cond():
                await asyncio.sleep(0.01)
    except TimeoutError:
        pytest.fail(f"timed out: {what}")


@contextlib.contextmanager
def _rejections():
    """WARNINGs that a data stream was refused at admission."""
    seen = []

    class _Seen(logging.Handler):
        def emit(self, record):
            if "rejecting" in record.getMessage():
                seen.append(record.getMessage())
    handler = _Seen(logging.WARNING)
    log = logging.getLogger("aiomoqt.protocol")
    log.addHandler(handler)
    try:
        yield seen
    finally:
        log.removeHandler(handler)


class _Rx:
    """Accepts the PUBLISH, then asks for a fill from (0, 0)."""

    def __init__(self, session):
        self.session = session
        session.PUBLISH_DONE_GRACE_S = _GRACE
        self.rid = None
        self.update = None
        self.live = 0
        self.filled = set()
        self.done = None
        self.received = asyncio.Event()

    def accept(self, msg):
        s = self.session
        self.rid = msg.request_id
        s.register_object_handler(msg.track_alias, self.on_live)
        s.register_publish_done_handler(msg.request_id, self.on_done)
        s.publish_ok(msg, forward=1)
        self.update = s.request_update(msg.request_id, parameters={
            D20ParamType.FILL_PARAMETERS: {
                ParamType.LOCATION_FILTER: LocationFilter.absolute(0, 0)}})
        s.register_fetch_object_handler(self.update.request_id, self.on_fill)

    def on_live(self, *_):
        self.live += 1

    def on_fill(self, obj, *_):
        self.filled.add((obj.group_id, obj.object_id))

    def on_done(self, msg):
        self.done = msg
        self.session._when_received(msg, self.received.set)


def _track(session):
    track = PublishedTrack(session, namespace=_NS, trackname="t",
                           object_size=50, group_size=_GROUP, rate=50,
                           fetch_history_bytes=1 << 20)
    track.prefill(_HISTORY)
    return track


async def _fills_and_ends(rx, track):
    await _until(lambda: rx.update is not None, "PUBLISH accepted")
    fill = rx.update.request_id
    assert await rx.session.await_fetch_done(fill, timeout=10)
    assert {(g, o) for g in range(_HISTORY)
            for o in range(_GROUP)} <= rx.filled, sorted(rx.filled)
    await _until(lambda: rx.live > 0, "live objects")
    track.end()
    # Long before the grace: PUBLISH_DONE's Stream Count, the fill's stream
    # and at least one subgroup stream, is met.
    await asyncio.wait_for(rx.received.wait(), 5.0)
    assert rx.done.stream_count >= 2
    assert rx.rid not in rx.session._subscriptions
    assert rx.session._close_err is None


@contextlib.asynccontextmanager
async def _peers(port, draft, use_quic):
    """(publishing client session, receiving server session)."""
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
            yield tx, await asyncio.wait_for(peer, 5.0)
    finally:
        handle.close()


@_CASES
async def test_fill_on_an_accepted_publish(draft, use_quic):
    with _rejections() as rejected:
        async with _peers(_port(0, draft, use_quic), draft,
                          use_quic) as (tx, session):
            rx = _Rx(session)
            session.register_publish_route(_NS, rx.accept)
            track = _track(tx)
            await track.publish()
            await _fills_and_ends(rx, track)
    assert not rejected, rejected


@_CASES
async def test_fill_on_a_publish_from_the_relay(draft, use_quic):
    with _rejections() as rejected:
        async with via_relay(_port(1, draft, use_quic), use_quic,
                             draft) as connect:
            track = _track(await connect())
            await track.publish()
            session = await connect()
            rx = _Rx(session)
            session.register_publish_route(_NS, rx.accept)
            await session.subscribe_tracks(_NS, wait_response=True)
            await _fills_and_ends(rx, track)
    assert not rejected, rejected
