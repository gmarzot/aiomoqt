"""A request whose stream the peer stops (STOP_SENDING) before or just
after its opener is parsed is cancelled: the cancel is reported, its
handler does not run and nothing is served for it. A hook on the
publisher's session sets the order the two events reach it in. Two tracks
on one session, d18, d20 and d22, raw QUIC and WebTransport."""
import asyncio
import contextlib

import pytest
from aiopquic.quic.connection import stream_is_unidirectional
from aiopquic.quic.events import StopSendingReceived, StreamDataReceived

from aiomoqt.client import MOQTClient
from aiomoqt.server import MOQTServer
from aiomoqt.track import PublishedTrack
from aiomoqt.types import MOQTMessageType, StreamResetCode

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._procs import free_udp_port

pytestmark = requires_certs

_NS = "stoprace/live"
_DRAFTS = pytest.mark.parametrize("draft", [18, 20, 22])
_TRANSPORTS = pytest.mark.parametrize("use_quic", [True, False],
                                      ids=["quic", "wt"])
# Long enough for an admitted subscription to start sending.
_SETTLE_S = 0.5


class _Track(PublishedTrack):
    """Records the subscriptions it was told were cancelled."""

    def __init__(self, session, name):
        super().__init__(session, namespace=_NS, trackname=name,
                         object_size=100, group_size=10, rate=200)
        self.cancelled = []

    def _on_request_cancelled(self, request_id, sub=None):
        self.cancelled.append(request_id)
        return super()._on_request_cancelled(request_id, sub)


class _FetchTrack(PublishedTrack):
    """Object history only; records the FETCHes it served."""

    def __init__(self, session, name):
        super().__init__(session, namespace=_NS, trackname=name,
                         object_size=100, group_size=3,
                         fetch_history_bytes=1 << 20)
        self.fetches = []
        self.prefill(1)

    async def _start_generating(self, session, trigger, sub=None):
        return None

    async def _on_fetch(self, session, msg):
        self.fetches.append(msg.request_id)
        return await super()._on_fetch(session, msg)


class _Order:
    """Orders a new peer request stream's bytes against its STOP_SENDING
    at `session`: "stop-first" delivers the STOP_SENDING, then the bytes;
    "same-read" the bytes, then the STOP_SENDING, before any handler task
    runs; "admitted" passes both through as they come. Records the
    cancels the session reports."""

    def __init__(self, session, mode):
        self.session = session
        self.mode = mode
        self.held = {}
        self.stopped = set()
        self.cancels = []
        self._deliver = session.quic_event_received
        session.quic_event_received = self
        notify = session._notify_request_cancelled

        def spy(request_id, why, *args, **kwargs):
            self.cancels.append((request_id, why))
            return notify(request_id, why, *args, **kwargs)
        session._notify_request_cancelled = spy

    def cancelled_by_stop(self, request_id):
        return any(rid == request_id and "STOP_SENDING" in why
                   for rid, why in self.cancels)

    def __call__(self, event):
        sid = getattr(event, "stream_id", None)
        if (isinstance(event, StreamDataReceived)
                and self.mode != "admitted"
                and not stream_is_unidirectional(sid)
                and sid not in self.session._bidi_stream_requests
                and sid not in self.stopped):
            self.held.setdefault(sid, []).append(event)
            return
        if isinstance(event, StopSendingReceived):
            self.stopped.add(sid)
            held = self.held.pop(sid, ())
            if self.mode == "same-read":
                for ev in held:
                    self._deliver(ev)
                held = ()
            self._deliver(event)
            for ev in held:
                self._deliver(ev)
            return
        self._deliver(event)


@contextlib.asynccontextmanager
async def _pair(draft, use_quic):
    """A publisher session (client) and the server's session with it."""
    port = free_udp_port()
    got = asyncio.get_running_loop().create_future()

    async def on_namespace(session, msg):
        if not got.done():
            got.set_result(session)
        session.publish_namespace_ok(msg)

    server = MOQTServer(host="localhost", port=port, certificate=CERT,
                        private_key=KEY, path="/", use_quic=use_quic,
                        supported_drafts=draft)
    server.register_handler(MOQTMessageType.PUBLISH_NAMESPACE, on_namespace)
    handle = await server.serve()
    client = MOQTClient("localhost", port, path="/", use_quic=use_quic,
                        verify_tls=False, supported_drafts=draft)
    try:
        async with client.connect() as pub:
            await pub.client_session_init()
            yield pub, got
    finally:
        handle.close()


async def _publish(pub, got, tracks):
    for track in tracks:
        track.attach()
    await pub.publish_namespace(namespace=_NS, wait_response=True)
    return await asyncio.wait_for(got, 3)


async def _until(cond, timeout=3.0) -> bool:
    try:
        async with asyncio.timeout(timeout):
            while not cond():
                await asyncio.sleep(0.01)
    except TimeoutError:
        return False
    return True


def _live(track, request_id) -> bool:
    return any(request_id in s.subscribers for s in track._subs)


def _generating(track) -> bool:
    return any(s.generating for s in track._subs)


async def _stream_of(srv, request_id) -> int:
    assert await _until(lambda: srv._bidi_streams.get(request_id)
                        is not None), "request stream never opened"
    return srv._bidi_streams[request_id]


async def _subscribe_b(srv, b):
    """Subscribe to track b, the one left alone; returns its object
    counter."""
    got = []
    sent = srv.subscribe(_NS, "b", on_object=lambda *a: got.append(1))
    assert await _until(lambda: _live(b, sent.request_id)), "b not admitted"
    return got


async def _b_keeps_delivering(got):
    before = len(got)
    assert await _until(lambda: len(got) > before), "b delivers nothing"


@pytest.mark.parametrize("mode", ["admitted", "same-read", "stop-first"])
@_DRAFTS
@_TRANSPORTS
async def test_stop_sending_cancels_the_subscribe(use_quic, draft, mode):
    async with _pair(draft, use_quic) as (pub, got):
        a, b = _Track(pub, "a"), _Track(pub, "b")
        srv = await _publish(pub, got, (a, b))
        b_objects = await _subscribe_b(srv, b)
        order = _Order(pub, mode)

        rid = srv.subscribe(_NS, "a", wait_response=False).request_id
        sid = await _stream_of(srv, rid)
        if mode == "admitted":
            assert await _until(lambda: _live(a, rid)), "a not admitted"
        else:
            assert await _until(lambda: order.held), "SUBSCRIBE not seen"
        srv.stream_stop_sending(sid, StreamResetCode.CANCELLED)
        assert await _until(lambda: order.stopped), "STOP_SENDING not seen"
        await asyncio.sleep(_SETTLE_S)

        assert order.cancelled_by_stop(rid), order.cancels
        assert not _live(a, rid)
        assert not _generating(a)
        assert a.cancelled == ([rid] if mode == "admitted" else [])
        assert b.cancelled == []
        await _b_keeps_delivering(b_objects)


@pytest.mark.parametrize("cut", [2, 8], ids=["in-header", "in-body"])
@_DRAFTS
@_TRANSPORTS
async def test_stop_sending_between_subscribe_pieces(use_quic, draft, cut):
    # The SUBSCRIBE's first bytes, the STOP_SENDING, then the rest.
    async with _pair(draft, use_quic) as (pub, got):
        a, b = _Track(pub, "a"), _Track(pub, "b")
        srv = await _publish(pub, got, (a, b))
        b_objects = await _subscribe_b(srv, b)
        order = _Order(pub, "stop-first")

        rid = srv.subscribe(_NS, "a", wait_response=False).request_id
        sid = await _stream_of(srv, rid)
        assert await _until(lambda: order.held), "SUBSCRIBE not seen"
        first = order.held[sid][0]
        data = bytes(first.data)
        assert len(data) > cut
        order.held[sid][0] = StreamDataReceived(
            stream_id=sid, data=data[cut:], end_stream=first.end_stream)
        order._deliver(StreamDataReceived(stream_id=sid, data=data[:cut],
                                          end_stream=False))
        srv.stream_stop_sending(sid, StreamResetCode.CANCELLED)
        assert await _until(lambda: order.stopped), "STOP_SENDING not seen"
        await asyncio.sleep(_SETTLE_S)

        assert pub._close_err is None
        assert order.cancelled_by_stop(rid), order.cancels
        assert not _live(a, rid)
        assert not _generating(a)
        await _b_keeps_delivering(b_objects)


@_DRAFTS
@_TRANSPORTS
async def test_stop_sending_before_the_fetch(use_quic, draft):
    async with _pair(draft, use_quic) as (pub, got):
        a, b = _FetchTrack(pub, "a"), _FetchTrack(pub, "b")
        srv = await _publish(pub, got, (a, b))
        objects = {}
        srv.on_fetch_object = lambda obj, _n, _ts, rid: objects.setdefault(
            rid, []).append(obj.object_id)
        ok = await asyncio.wait_for(srv.fetch(
            _NS, "b", start_group=0, start_object=0, end_group=0,
            end_object=3, wait_response=True), 5)
        assert await srv.await_fetch_done(ok.request_id, timeout=5)
        assert objects.get(ok.request_id) == [0, 1, 2]
        order = _Order(pub, "stop-first")

        rid = srv.fetch(_NS, "a", start_group=0, start_object=0,
                        end_group=0, end_object=3,
                        wait_response=False).request_id
        sid = await _stream_of(srv, rid)
        assert await _until(lambda: order.held), "FETCH not seen"
        srv.stream_stop_sending(sid, StreamResetCode.CANCELLED)
        assert await _until(lambda: order.stopped), "STOP_SENDING not seen"
        await asyncio.sleep(_SETTLE_S)

        assert order.cancelled_by_stop(rid), order.cancels
        assert a.fetches == []
        assert rid not in (pub._written_fetch_streams or {})
        assert rid not in (pub._served_fetch_streams or {})
        assert rid not in objects
        assert b.fetches == [ok.request_id]
