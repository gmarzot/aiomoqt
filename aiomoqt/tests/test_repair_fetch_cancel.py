"""cancel_fetch() stops a FETCH in flight (FETCH_CANCEL at d16, request
stream reset from d18), its data stream open or not, and a repair past its
deadline is cancelled while live keeps flowing, its FETCH one subscriber
priority below the subscription."""
import asyncio
import contextlib
import time

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.media.broadcast import _LocRepair
from aiomoqt.media.loc import LocTrackSubscriber
from aiomoqt.media.msfts import MsftsTrackSubscriber, TS_PACKET
from aiomoqt.messages.data import FetchHeader, FetchObject
from aiomoqt.server import MOQTServer
from aiomoqt.track import PublishedTrack
from aiomoqt.types import MOQTMessageType
from aiomoqt.tests._certs import CERT, KEY, requires_certs

pytestmark = [requires_certs, pytest.mark.asyncio]

_DRAFTS = [16, 18, 20, 22]
_TRANSPORTS = pytest.mark.parametrize("use_quic", [True, False],
                                      ids=["quic", "wt"])
_NS = "repaircancel"
_RANGE = 300            # objects a served FETCH would send
_CANCEL_AT = 10         # objects received before the cancel
_AFTER_BOUND = 30       # objects the publisher may still write after it


def _port(base, draft, use_quic):
    return base + 2 * _DRAFTS.index(draft) + (not use_quic)


@contextlib.asynccontextmanager
async def _loopback(port, draft, use_quic, on_session=None):
    server = MOQTServer(host="localhost", port=port, certificate=CERT,
                        private_key=KEY, path="/", use_quic=use_quic,
                        supported_drafts=draft)
    if on_session is not None:
        on_session(server)
    handle = await server.serve()
    client = MOQTClient("localhost", port, path="/", use_quic=use_quic,
                        verify_tls=False, supported_drafts=draft)
    try:
        async with client.connect() as session:
            await session.client_session_init()
            yield session
    finally:
        handle.close()


def _pace(session, seconds, only=None):
    """Delay each stream write by `seconds` (those `only(sid)` accepts)."""
    orig = session.stream_write_drain

    async def paced(sid, data, end_stream=False, **kw):
        if only is None or only(sid):
            await asyncio.sleep(seconds)
        return await orig(sid, data, end_stream=end_stream, **kw)
    session.stream_write_drain = paced


@_TRANSPORTS
@pytest.mark.parametrize("draft", _DRAFTS)
async def test_cancel_fetch_stops_the_publisher(draft, use_quic):
    written = {"a": 0, "b": 0}
    cancelled = {}
    serving = {}

    def objects(name):
        for o in range(_RANGE):
            written[name] += 1
            yield FetchObject(group_id=0, subgroup_id=0, object_id=o,
                              publisher_priority=128, payload=b"x" * 64)

    def setup(server):
        async def on_fetch(session, msg):
            name = msg.track_name.decode()
            if not serving:
                _pace(session, 0.005)
            session.register_request_cancel_handler(
                msg.request_id, lambda _r, n=name: cancelled.setdefault(
                    n, time.monotonic()))
            session.fetch_ok(request_id=msg.request_id, largest_group_id=0,
                             largest_object_id=_RANGE - 1)
            serving[name] = asyncio.ensure_future(
                session.serve_fetch(msg.request_id, objects(name)))
        server.register_handler(MOQTMessageType.FETCH, on_fetch)

    async with _loopback(_port(18600, draft, use_quic), draft, use_quic,
                         setup) as session:
        got = {"a": 0, "b": 0}
        fetches = {n: session.fetch(
            "ns", n, start_group=0, start_object=0, end_group=0,
            end_object=_RANGE, on_object=lambda *_, n=n: got.__setitem__(
                n, got[n] + 1)) for n in got}
        a, b = fetches["a"].request_id, fetches["b"].request_id
        async with asyncio.timeout(5.0):
            while got["a"] < _CANCEL_AT:
                await asyncio.sleep(0.005)
        assert session.cancel_fetch(a)
        at_cancel, got_at_cancel = written["a"], got["a"]
        assert not session.cancel_fetch(a), "not idempotent"
        assert not await session.await_fetch_done(a, timeout=0.1)
        async with asyncio.timeout(3.0):
            while "a" not in serving or not serving["a"].done():
                await asyncio.sleep(0.01)
        assert await session.await_fetch_done(b, timeout=10.0)
        assert not session.cancel_fetch(b), "finished FETCH cancelled"
        assert not session.cancel_fetch(9999)

    assert written["a"] - at_cancel <= _AFTER_BOUND, (at_cancel, written)
    assert written["a"] < _RANGE
    assert got["a"] == got_at_cancel, "objects delivered after the cancel"
    assert got["b"] == _RANGE and written["b"] == _RANGE
    # The publisher was told: FETCH_CANCEL (d16) or the request stream.
    assert "a" in cancelled and "b" not in cancelled


@_TRANSPORTS
@pytest.mark.parametrize("draft", _DRAFTS)
async def test_cancel_fetch_releases_held_receive_bytes(draft, use_quic):
    """A FETCH stream stalled mid-object holds its partial bytes; the
    cancel releases them and the session keeps delivering."""
    big = 64 * 1024

    def setup(server):
        async def on_fetch(session, msg):
            session.fetch_ok(request_id=msg.request_id, largest_group_id=0,
                             largest_object_id=1)
            if msg.track_name == b"done":
                await session.serve_fetch(msg.request_id, [FetchObject(
                    group_id=0, subgroup_id=0, object_id=0,
                    publisher_priority=128, payload=b"y" * big)])
                return
            sid = await session.open_uni_stream()
            obj = FetchObject(group_id=0, subgroup_id=0, object_id=0,
                              publisher_priority=128, payload=b"x" * big)
            data = (FetchHeader(request_id=msg.request_id).serialize(
                prof=session._profile).data
                + obj.serialize(prof=session._profile, prior=None,
                                group_order=1).data)
            session.stream_write(sid, data[:len(data) // 2])
        server.register_handler(MOQTMessageType.FETCH, on_fetch)

    async with _loopback(_port(18640, draft, use_quic), draft, use_quic,
                         setup) as session:
        base = session._rx_held_bytes
        stalled = session.fetch("ns", "stalled", start_group=0,
                                start_object=0, end_group=0, end_object=2,
                                on_object=lambda *_: None)
        async with asyncio.timeout(5.0):
            while session._rx_held_bytes - base < big // 4:
                await asyncio.sleep(0.01)
        assert session.cancel_fetch(stalled.request_id)
        assert session._rx_held_bytes == base, session._rx_held_bytes
        got = []
        done = session.fetch("ns", "done", start_group=0, start_object=0,
                             end_group=0, end_object=2,
                             on_object=lambda m, *_: got.append(len(m.payload)))
        assert await session.await_fetch_done(done.request_id, timeout=5.0)
        assert got == [big]
        assert session._rx_held_bytes == base


class _LatePublisher:
    """Answers each FETCH with FETCH_OK and opens its data stream only once
    `go` is set: the whole range, or with `insist`, for one cancelled by
    then, one object on a raw stream."""

    def __init__(self, insist=False):
        self.insist = insist
        self.go = asyncio.Event()
        self.asked = 0
        self.told = []              # track names, as their FETCH is cancelled
        self.written = {}           # track name -> objects written
        self.sent_anyway = {}       # track name -> (session, stream ID)
        self.handled = 0

    def __call__(self, server):
        server.register_handler(MOQTMessageType.FETCH, self._on_fetch)

    def _objects(self, name, n=_RANGE):
        for o in range(n):
            self.written[name] = self.written.get(name, 0) + 1
            yield FetchObject(group_id=0, subgroup_id=0, object_id=o,
                              publisher_priority=128,
                              payload=b"\x47" + bytes(TS_PACKET - 1))

    async def _on_fetch(self, session, msg):
        name = msg.track_name.decode()
        self.asked += 1
        session.register_request_cancel_handler(
            msg.request_id, lambda _r: self.told.append(name))
        session.fetch_ok(request_id=msg.request_id, largest_group_id=0,
                         largest_object_id=_RANGE - 1)
        await self.go.wait()
        if name not in self.told:
            await session.serve_fetch(msg.request_id, self._objects(name))
        elif self.insist:
            sid = await session.open_uni_stream()
            obj, = self._objects(name, 1)
            session.stream_write(
                sid, FetchHeader(request_id=msg.request_id).serialize(
                    prof=session._profile).data
                + obj.serialize(prof=session._profile, prior=None,
                                group_order=1).data)
            self.sent_anyway[name] = (session, sid)
        self.handled += 1


async def _true(predicate, timeout=5.0):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.005)


def _fetch(session, name, got):
    return session.fetch(
        "ns", name, start_group=0, start_object=0, end_group=0,
        end_object=_RANGE, on_object=lambda *_: got.__setitem__(
            name, got[name] + 1)).request_id


@_TRANSPORTS
@pytest.mark.parametrize("draft", _DRAFTS)
async def test_a_fetch_is_cancelled_before_its_stream_opens(draft, use_quic):
    """Two FETCHes time out with no data stream open. One is cancelled, and
    what the publisher sends of it all the same is dropped; the other is
    awaited again and arrives whole."""
    pub = _LatePublisher(insist=True)
    got = {"a": 0, "b": 0}
    async with _loopback(_port(18660, draft, use_quic), draft, use_quic,
                         pub) as session:
        rid = {n: _fetch(session, n, got) for n in got}
        await _true(lambda: pub.asked == 2)
        for n in got:
            assert not await session.await_fetch_done(rid[n], timeout=0.05)
            assert not await session.await_fetch_done(rid[n], timeout=0.01)
        assert session.cancel_fetch(rid["a"])
        assert not session.cancel_fetch(rid["a"]), "not idempotent"
        assert rid["a"] not in session._fetch_object_handlers
        assert not await session.await_fetch_done(rid["a"], timeout=5.0)
        await _true(lambda: pub.told == ["a"])
        pub.go.set()
        assert await session.await_fetch_done(rid["b"], timeout=10.0)
        await _true(lambda: "a" in pub.sent_anyway)
        peer, sid = pub.sent_anyway["a"]
        await _true(lambda: sid in peer._stopped_streams)
    assert pub.told == ["a"] and pub.written == {"a": 1, "b": _RANGE}
    assert got == {"a": 0, "b": _RANGE}


@_TRANSPORTS
@pytest.mark.parametrize("draft", _DRAFTS)
async def test_a_cancelled_waiter_can_cancel_its_fetch(draft, use_quic):
    """As the relay's upstream FETCH: the task is cancelled in
    await_fetch_done() and cancels the FETCH on its way out."""
    pub = _LatePublisher()
    got, cancelled = {"a": 0, "b": 0}, {}
    async with _loopback(_port(18670, draft, use_quic), draft, use_quic,
                         pub) as session:
        async def wait(name):
            rid = _fetch(session, name, got)
            try:
                return await session.await_fetch_done(rid, timeout=10.0)
            except asyncio.CancelledError:
                cancelled[name] = session.cancel_fetch(rid)
                raise
        tasks = {n: asyncio.create_task(wait(n)) for n in got}
        await _true(lambda: len(session._fetch_object_handlers) == 2)
        tasks["a"].cancel()
        await asyncio.wait([tasks["a"]])
        assert tasks["a"].cancelled() and cancelled == {"a": True}
        await _true(lambda: pub.told == ["a"])
        pub.go.set()
        assert await tasks["b"]
        await _true(lambda: pub.handled == 2)
    assert pub.written == {"b": _RANGE} and got == {"a": 0, "b": _RANGE}


@_TRANSPORTS
@pytest.mark.parametrize("draft", _DRAFTS)
@pytest.mark.parametrize("kind", ["msfts", "loc"])
async def test_a_repair_expired_before_its_stream_opens_is_not_sent(
        kind, draft, use_quic):
    pub = _LatePublisher()
    base = 18680 + 10 * (kind == "loc")
    async with _loopback(_port(base, draft, use_quic), draft, use_quic,
                         pub) as session:
        # Long enough for the publisher to have the FETCHes before they
        # are cancelled, also when a garbage collection falls in between.
        repair_s = 1.0
        due = asyncio.get_running_loop().time() + repair_s
        subs = []
        for n in ("a", "b"):
            if kind == "msfts":
                s = MsftsTrackSubscriber(session, "ns", n, repair_s=repair_s)
                s._send_repair((0, 0, 0, 0), range(0, 1), due, session, [])
            else:
                s = _LocRepair(LocTrackSubscriber(session, "ns", n), repair_s)
                s._send((0, 0, 0, 0), due, session, [])
            subs.append(s)
        await _true(lambda: pub.asked == 2)
        await _true(lambda: all(s.repairs_expired for s in subs))
        assert not session._fetch_object_handlers
        await _true(lambda: sorted(pub.told) == ["a", "b"])
        pub.go.set()
        await _true(lambda: pub.handled == 2)
    assert not pub.written
    assert [s.repairs_expired for s in subs] == [1, 1]


_GROUPS = 30
_PER_GROUP = 10
_LIVE_PRIORITY = {"a": 100, "b": None}


def _payload(group_id: int, object_id: int) -> bytes:
    return b'\x47' + bytes([group_id, object_id]) + bytes(TS_PACKET - 3)


class _Paced(PublishedTrack):
    async def produce(self, out):
        for group_id in range(_GROUPS):
            for object_id in range(_PER_GROUP):
                await out.write(group_id, object_id,
                                _payload(group_id, object_id),
                                group_start=object_id == 0)
                await asyncio.sleep(0.01)


@_TRANSPORTS
@pytest.mark.parametrize("draft", _DRAFTS)
async def test_expired_repair_is_cancelled_and_live_flows(draft, use_quic):
    rx = {}

    def setup(server):
        async def on_publish_namespace(session, msg):
            rx["session"] = session
            session.publish_namespace_ok(msg)
        server.register_handler(MOQTMessageType.PUBLISH_NAMESPACE,
                                on_publish_namespace)

    names = ("a", "b")
    live = {n: [] for n in names}
    subs = {}
    async with _loopback(_port(18620, draft, use_quic), draft, use_quic,
                         setup) as session:
        fetch_prio = {}
        hold = session.hold_subscriber_priority

        def held(holder, prio, *args, **kw):
            if isinstance(holder, tuple) and holder[0] == "fetch" \
                    and prio is not None:
                fetch_prio[holder[2]] = prio
            return hold(holder, prio, *args, **kw)
        session.hold_subscriber_priority = held
        fetch_writes = []

        def is_fetch(sid):
            if sid in (session._served_fetch_streams or {}).values():
                fetch_writes.append(time.monotonic())
                return True
            return False
        # Too slow to finish a group within the repair budget.
        _pace(session, 0.2, only=is_fetch)
        tracks = {n: _Paced(session, _NS, n, object_size=TS_PACKET,
                            fetch_history_bytes=1 << 20) for n in names}
        for track in tracks.values():
            track.attach()
        await session.publish_namespace(namespace=_NS, wait_response=True)
        for n in names:
            subs[n] = MsftsTrackSubscriber(
                rx["session"], _NS, n, repair_s=0.3,
                on_frame=lambda f, g, o, n=n: live[n].append(
                    (time.monotonic(), g, o)))
            await subs[n].subscribe(priority=_LIVE_PRIORITY[n])
        async with asyncio.timeout(5.0):
            while any(len(live[n]) < 2 * _PER_GROUP for n in names):
                await asyncio.sleep(0.01)
        peer = rx["session"]
        sent = []
        fetch = peer.fetch

        def tracked(*args, **kw):
            msg = fetch(*args, **kw)
            sent.append(msg.request_id)
            return msg
        peer.fetch = tracked
        loop = asyncio.get_running_loop()
        for n in names:
            # Group 0 is passed, so _repair() would skip it: send directly.
            s = subs[n]
            s._send_repair((0, 0, 0, 0), range(0, 1),
                           loop.time() + s.repair_s, s.session, [])
        async with asyncio.timeout(5.0):
            while any(s.repairs_expired < 1 for s in subs.values()):
                await asyncio.sleep(0.01)
        expired = time.monotonic()
        await asyncio.sleep(1.0)
        writes_after = sum(t > expired + 0.5 for t in fetch_writes)
        for rid in sent:
            assert rid not in peer._fetch_object_handlers
            assert not peer.cancel_fetch(rid), "repair FETCH not cancelled"
        live_prio = {n: tracks[n]._sub_for(session).priority for n in names}

    for n in names:
        after = [x for x in live[n] if x[0] > expired]
        assert after, f"{n}: no live object after the repair was cancelled"
        assert subs[n].repairs_expired >= 1, n
    # The publisher stopped writing the cancelled FETCHes' objects.
    assert writes_after == 0, fetch_writes
    assert live_prio == {"a": 100, "b": 128}
    assert len(sent) >= 2 and set(fetch_prio.values()) == {101, 129}, \
        fetch_prio
    assert all(subs[n].repair_priority > live_prio[n] for n in names)
