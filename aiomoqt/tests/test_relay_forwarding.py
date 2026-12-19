"""Relay forwarding: publisher -> relay -> subscriber, three sessions.

The relay used to be control-plane only, so nothing here could be
tested: it acked SUBSCRIBE and no object ever moved. These exercise the
upstream subscription, the object fan-out, and the §2.4 prefix matching
that decides which publisher a SUBSCRIBE reaches.
"""
import asyncio
import contextlib
import inspect
import logging
import sys
from types import SimpleNamespace

import pytest
from aiopquic._binding._transport import TransportContext
from aiopquic.asyncio.server import serve as aiopquic_serve

from aiomoqt.client import MOQTClient
from aiomoqt.delivery import SendLane
from aiomoqt.messages.data import ObjectDatagram, SubgroupHeader
from aiomoqt.types import (
    FilterType, ForwardingPreference, MOQTMessageType, MOQTRequestError,
    ObjectStatus, RequestErrorCode, SubscribeDoneCode,
)
from aiomoqt.track import PublishedTrack, SubscribedTrack
from aiomoqt.tools import moq_interop_relay as relay

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._relay_wait import until_published

pytestmark = requires_certs

_BASE_PORT = 15310
_FRAMES = [b"o0", b"o1", b"o2"]


class _Pub(PublishedTrack):
    """Emits its frames as one group on a single subgroup, then stops."""

    frames = _FRAMES

    async def generate(self, session, track_alias):
        from aiomoqt.messages import SubgroupHeader
        sid = await session.open_uni_stream()
        hdr = SubgroupHeader(
            track_alias=track_alias, group_id=0, subgroup_id=0,
            publisher_priority=200, extensions_present=True,
            prof=session._profile)
        session.stream_write(sid, hdr.serialize().data)
        for i, payload in enumerate(self.frames):
            buf = hdr.next_object(payload=payload, extensions=None,
                                  object_id=i)
            await session.stream_write_drain(sid, buf.data)
        self._largest = (0, len(self.frames) - 1)


def _reset_relay_state():
    relay._announced.clear()
    relay._tracks.clear()


async def _run(port, pub_ns, sub_ns, draft=18):
    """Publisher announces pub_ns; subscriber subscribes to sub_ns."""
    _reset_relay_state()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=True, draft=draft)
    handle = await server.serve()
    got = []
    try:
        pub_client = MOQTClient("localhost", port, path="/", use_quic=True,
                                verify_tls=False, supported_drafts=draft)
        async with pub_client.connect() as pub_session:
            await pub_session.client_session_init()
            # The track the subscriber names, under the announced prefix.
            track = _Pub(pub_session, sub_ns, "video")
            track.attach()
            await pub_session.publish_namespace(namespace=pub_ns,
                                                wait_response=True)
            await asyncio.sleep(0.1)

            sub_client = MOQTClient("localhost", port, path="/",
                                    use_quic=True, verify_tls=False,
                                    supported_drafts=draft)
            async with sub_client.connect() as sub_session:
                await sub_session.client_session_init()
                sub = SubscribedTrack(
                    sub_session, sub_ns, "video",
                    on_object=lambda m, s, t, g, sg: got.append(
                        (bytes(m.payload), m.publisher_priority)))
                try:
                    await sub.subscribe(timeout=8.0)
                except Exception as e:
                    return None, e
                for _ in range(150):
                    if len(got) >= len(_FRAMES):
                        break
                    await asyncio.sleep(0.02)
        return got, None
    finally:
        handle.close()
        _reset_relay_state()


@pytest.mark.asyncio
@pytest.mark.parametrize("draft", [18, 16])
async def test_objects_traverse_the_relay(draft):
    got, err = await _run(_BASE_PORT + 10 + draft, "relay/ns", "relay/ns",
                          draft=draft)
    assert err is None, f"d{draft} subscribe failed: {err}"
    assert [p for p, _ in got] == _FRAMES


@pytest.mark.asyncio
async def test_subscribe_reaches_a_prefix_publisher():
    # §2.4: a SUBSCRIBE under an announced prefix reaches its publisher.
    got, err = await _run(_BASE_PORT + 1, "relay", "relay/sub")
    assert err is None, f"prefix subscribe failed: {err}"
    assert [p for p, _ in got] == _FRAMES


@pytest.mark.asyncio
async def test_unannounced_namespace_still_errors():
    got, err = await _run(_BASE_PORT + 2, "relay/ns", "other/ns")
    assert err is not None, "subscribe to an unannounced namespace was acked"


@pytest.mark.asyncio
async def test_publisher_priority_survives_the_relay():
    """A relay forwards the publisher's priority, not one of its own —
    a subscriber's scheduling depends on it."""
    got, err = await _run(_BASE_PORT + 30, "relay/ns", "relay/ns", draft=18)
    assert err is None, f"subscribe failed: {err}"
    assert [prio for _, prio in got] == [200] * len(_FRAMES), got


def _keys_for(namespace):
    ns = tuple(p.encode() for p in namespace.split("/"))
    return [k for k in relay._tracks if k[0] == ns]


async def _publish_cycle(port, namespace="relay/ns"):
    """Flow B: PUBLISH held for a subscriber, delivered, then the
    publisher ends the track with its session still open. Returns the
    publisher's session and track."""
    pub_client = MOQTClient("localhost", port, path="/", use_quic=True,
                            verify_tls=False, supported_drafts=18)
    pub_cm = pub_client.connect()
    pub_session = await pub_cm.__aenter__()
    await pub_session.client_session_init()
    track = _Pub(pub_session, namespace, "video")
    await track.publish(announce_namespace=False, publish_track=True)
    await until_published(namespace, ["video"])

    got = []
    sub_client = MOQTClient("localhost", port, path="/", use_quic=True,
                            verify_tls=False, supported_drafts=18)
    async with sub_client.connect() as sub_session:
        await sub_session.client_session_init()
        sub = SubscribedTrack(
            sub_session, namespace, "video",
            on_object=lambda m, s, t, g, sg: got.append(bytes(m.payload)))
        await sub.subscribe(timeout=8.0)
        for _ in range(150):
            if len(got) >= len(_FRAMES):
                break
            await asyncio.sleep(0.02)
    assert got == _FRAMES, f"publish cycle delivered {got}"
    return pub_cm, pub_session, track


def _end_track(pub_session, track):
    """PUBLISH_DONE on the PUBLISH's own request, session left open."""
    sub = track._subs[0]
    pub_session.subscribe_done(
        request_id=sub.request_id, status_code=0x2,
        stream_count=sub.stream_count, reason="track ended")


def _track_for(namespace):
    keys = _keys_for(namespace)
    return relay._tracks[keys[0]] if keys else None


@pytest.mark.asyncio
async def test_publish_first_is_answered_then_raised():
    """§9.5 publish-first: a publisher that blocks on PUBLISH_OK before
    it subscribes must be answered.

    Holding the reply until a subscriber arrives deadlocks — it cannot
    subscribe until we answer, and we would not answer until it
    subscribed. Answer with Forward State 0 and raise it instead.
    """
    port = _BASE_PORT + 52
    _reset_relay_state()
    relay._track_subs.clear()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=True, draft=18)
    handle = await server.serve()
    try:
        pub_client = MOQTClient("localhost", port, path="/", use_quic=True,
                                verify_tls=False, supported_drafts=18)
        async with pub_client.connect() as pub_session:
            await pub_session.client_session_init()
            track = _Pub(pub_session, "relay/pf", "video")
            await track.publish(announce_namespace=False,
                                publish_track=True)
            for _ in range(100):
                t = _track_for("relay/pf")
                if t is not None and t.paused:
                    break
                await asyncio.sleep(0.02)
            t = _track_for("relay/pf")
            assert t is not None and t.paused, (
                "PUBLISH was held with no subscriber to wait for")

            got = []
            sub_client = MOQTClient("localhost", port, path="/",
                                    use_quic=True, verify_tls=False,
                                    supported_drafts=18)
            async with sub_client.connect() as sub_session:
                await sub_session.client_session_init()
                await sub_session.subscribe_tracks(namespace="relay/pf")
                msg = await sub_session.await_publish(timeout=8.0)
                sub_session._track_aliases[msg.track_alias] = msg.request_id
                sub_session.register_object_handler(
                    msg.track_alias,
                    lambda m, s, tr, g, sg: got.append(bytes(m.payload)))
                sub_session.publish_ok(msg, forward=1)
                for _ in range(200):
                    if len(got) >= len(_FRAMES):
                        break
                    await asyncio.sleep(0.02)
            assert got == _FRAMES, f"publish-first delivered {got}"
            assert not _track_for("relay/pf").paused, (
                "forward state was never raised")
    finally:
        handle.close()
        _reset_relay_state()
        relay._track_subs.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("draft", [16, 18])
async def test_no_subscriber_to_offer_means_the_reply_is_answered(draft):
    """With nobody the track can be offered to, no reply is coming from
    anywhere, so the PUBLISH is answered with Forward State 0 rather
    than held. Holding it deadlocks a publisher that waits for
    PUBLISH_OK before it subscribes, at every draft that has a forward
    state to answer with."""
    port = _BASE_PORT + 54 + draft
    _reset_relay_state()
    relay._track_subs.clear()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=True, draft=draft)
    handle = await server.serve()
    try:
        pub_client = MOQTClient("localhost", port, path="/", use_quic=True,
                                verify_tls=False, supported_drafts=draft)
        async with pub_client.connect() as pub_session:
            await pub_session.client_session_init()
            track = _Pub(pub_session, "relay/pre18", "video")
            await track.publish(announce_namespace=False,
                                publish_track=True)
            await asyncio.sleep(0.3)
            t = _track_for("relay/pre18")
            assert t is not None, "no track registered"
            assert t.paused, (
                f"d{draft} held the PUBLISH with nobody to offer it to; "
                f"a publisher waiting on PUBLISH_OK before it subscribes "
                f"deadlocks")
    finally:
        handle.close()
        _reset_relay_state()
        relay._track_subs.clear()


@pytest.mark.asyncio
async def test_a_waiting_prefix_subscriber_still_holds_the_reply():
    """With a prefix subscriber already registered the offer's
    PUBLISH_OK is the reply the publisher gets, so the PUBLISH stays
    held. Answering it early instead broke this path once."""
    port = _BASE_PORT + 53
    _reset_relay_state()
    relay._track_subs.clear()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=True, draft=16)
    handle = await server.serve()
    try:
        got = []
        sub_client = MOQTClient("localhost", port, path="/", use_quic=True,
                                verify_tls=False, supported_drafts=16)
        async with sub_client.connect() as sub_session:
            await sub_session.client_session_init()
            sub = SubscribedTrack(
                sub_session, "relay/sf", None,
                on_object=lambda m, s, t, g, sg: got.append(bytes(m.payload)))
            sub_task = asyncio.create_task(sub.subscribe(timeout=8.0))
            for _ in range(100):
                if relay._track_subs:
                    break
                await asyncio.sleep(0.02)
            assert relay._track_subs, "prefix subscriber never registered"

            pub_client = MOQTClient("localhost", port, path="/",
                                    use_quic=True, verify_tls=False,
                                    supported_drafts=16)
            async with pub_client.connect() as pub_session:
                await pub_session.client_session_init()
                track = _Pub(pub_session, "relay/sf", "video")
                await track.publish(announce_namespace=False,
                                    publish_track=True)
                await asyncio.wait_for(sub_task, timeout=10)
                for _ in range(250):
                    if len(got) >= len(_FRAMES):
                        break
                    await asyncio.sleep(0.02)
                t = _track_for("relay/sf")
                assert t is not None, "no track registered"
                assert not t.paused, (
                    "the reply was answered early instead of held")
            assert got == _FRAMES, f"subscribe-first delivered {got}"
    finally:
        handle.close()
        _reset_relay_state()
        relay._track_subs.clear()


@pytest.mark.asyncio
async def test_publish_done_retires_the_track_with_the_session_open():
    """A publisher's PUBLISH_DONE ends the track even though its
    session stays open.

    Session close is not a usable trigger on its own: a peer's
    connection can linger for its whole idle timeout after it is done,
    and a track still registered in that window is handed to the next
    subscriber, which receives nothing and waits out its own timeout.
    """
    port = _BASE_PORT + 50
    _reset_relay_state()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=True, draft=18)
    handle = await server.serve()
    try:
        pub_cm, pub_session, track = await _publish_cycle(port)
        assert _keys_for("relay/ns"), "track was not registered"
        try:
            _end_track(pub_session, track)
            for _ in range(100):
                if not _keys_for("relay/ns"):
                    break
                await asyncio.sleep(0.02)
            assert not _keys_for("relay/ns"), (
                "PUBLISH_DONE left the track registered; a later "
                "SUBSCRIBE would be acked from a track that has ended")
        finally:
            await pub_cm.__aexit__(None, None, None)
    finally:
        handle.close()
        _reset_relay_state()


@pytest.mark.asyncio
async def test_a_new_publisher_retires_the_previous_track():
    """§"Relays": one publisher per Full Track Name. A PUBLISH for a
    key that still holds a finished track must retire it rather than
    reuse it — a reused track drops every object the new publisher
    sends, and its subscriber times out with nothing."""
    port = _BASE_PORT + 51
    _reset_relay_state()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=True, draft=18)
    handle = await server.serve()
    try:
        pub_cm, pub_session, track = await _publish_cycle(port)
        try:
            _end_track(pub_session, track)
            await asyncio.sleep(0.2)
            # Second cycle on the same key, first publisher still
            # connected: it must deliver on its own fresh track.
            pub_cm2, pub_session2, _ = await _publish_cycle(port)
            await pub_cm2.__aexit__(None, None, None)
        finally:
            await pub_cm.__aexit__(None, None, None)
    finally:
        handle.close()
        _reset_relay_state()


@pytest.mark.asyncio
async def test_relay_serves_a_second_publish_subscribe_cycle():
    """A relay process outlives the sessions it serves. Publish,
    subscribe, deliver, disconnect — then do it all again against the
    same relay. The second cycle must deliver too: state bound to the
    first cycle's sessions cannot be reused after they close.
    """
    port = _BASE_PORT + 40
    _reset_relay_state()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=True, draft=18)
    handle = await server.serve()
    try:
        for cycle in (1, 2):
            got = []
            pub_client = MOQTClient("localhost", port, path="/",
                                    use_quic=True, verify_tls=False,
                                    supported_drafts=18)
            async with pub_client.connect() as pub_session:
                await pub_session.client_session_init()
                track = _Pub(pub_session, "relay/ns", "video")
                await track.publish(announce_namespace=True,
                                    publish_track=False)
                await asyncio.sleep(0.1)
                sub_client = MOQTClient("localhost", port, path="/",
                                        use_quic=True, verify_tls=False,
                                        supported_drafts=18)
                async with sub_client.connect() as sub_session:
                    await sub_session.client_session_init()
                    sub = SubscribedTrack(
                        sub_session, "relay/ns", "video",
                        on_object=lambda m, s, t, g, sg: got.append(
                            bytes(m.payload)))
                    await sub.subscribe(timeout=8.0)
                    for _ in range(150):
                        if len(got) >= len(_FRAMES):
                            break
                        await asyncio.sleep(0.02)
            assert got == _FRAMES, f"cycle {cycle} delivered {got}"
            # Reconnect promptly: the previous session has not yet
            # been observed as closed, which is the case that broke.
            await asyncio.sleep(0.2)
    finally:
        handle.close()
        _reset_relay_state()


@pytest.mark.asyncio
@pytest.mark.parametrize("draft", [16, 18])
async def test_tracks_published_on_one_session_each_reach_a_subscriber(draft):
    """Three PUBLISHes on one session, held by the relay: the reply to
    each must start that track, not the last one published."""
    port = _BASE_PORT + 80 + draft
    names = ("a", "b", "c")
    got = {name: [] for name in names}
    _reset_relay_state()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=True, draft=draft)
    handle = await server.serve()
    try:
        pub_client = MOQTClient("localhost", port, path="/", use_quic=True,
                                verify_tls=False, supported_drafts=draft)
        async with pub_client.connect() as pub_session:
            await pub_session.client_session_init()
            for name in names:
                track = _Pub(pub_session, "relay/multi", name)
                track.frames = [name.encode() + f for f in _FRAMES]
                await track.publish(announce_namespace=False,
                                    publish_track=True)
            await until_published("relay/multi", names)
            sub_client = MOQTClient("localhost", port, path="/",
                                    use_quic=True, verify_tls=False,
                                    supported_drafts=draft)
            async with sub_client.connect() as sub_session:
                await sub_session.client_session_init()
                # One at a time: each subscription's frames arrive before
                # the next SUBSCRIBE.
                for name in names:
                    sub = SubscribedTrack(
                        sub_session, "relay/multi", name,
                        on_object=lambda m, s, t, g, sg, n=name:
                            got[n].append(bytes(m.payload)))
                    await sub.subscribe(timeout=8.0)
                    for _ in range(150):
                        if len(got[name]) >= len(_FRAMES):
                            break
                        await asyncio.sleep(0.02)
    finally:
        handle.close()
        _reset_relay_state()
    assert got == {name: [name.encode() + f for f in _FRAMES]
                   for name in names}, got


# -- per-subscriber Forward State and filters (§5.1, §5.1.2) --------------

_FLOW_NS = "relay/flow"
_SIZES = {"video": 300, "audio": 100}
_GROUP = 5
_TRANSPORTS = pytest.mark.parametrize("use_quic", [True, False],
                                      ids=["quic", "wt"])


def _flow_port(case, use_quic):
    return _BASE_PORT + 120 + 2 * case + (not use_quic)


def _relayed(name):
    return relay._tracks.get(((b"relay", b"flow"), name.encode()))


@contextlib.asynccontextmanager
async def _flowing(port, use_quic, draft=18, workers=1):
    """A relay with video and audio PUBLISHed on one session, two groups
    of each already published (Largest {1, 4}). Yields a coroutine that
    opens a subscriber session and returns (session, objects), mapping
    each track name to the (group, object) Locations received; its
    `server` and `handle` attributes are the relay's."""
    _reset_relay_state()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft,
                                 workers=workers)
    handle = await server.serve()
    by_size = {size: name for name, size in _SIZES.items()}
    try:
        async with contextlib.AsyncExitStack() as stack:
            async def _session():
                client = MOQTClient("localhost", port, path="/",
                                    use_quic=use_quic, verify_tls=False,
                                    supported_drafts=draft)
                s = await stack.enter_async_context(client.connect())
                await s.client_session_init()
                return s

            pub = await _session()
            for name, size in _SIZES.items():
                track = PublishedTrack(pub, namespace=_FLOW_NS,
                                       trackname=name, object_size=size,
                                       group_size=_GROUP, rate=500,
                                       fetch_history_bytes=1 << 20)
                track.prefill(2)
                await track.publish(announce_namespace=False,
                                    publish_track=True)
            for _ in range(100):
                if all(_relayed(n) is not None and _relayed(n).paused
                       for n in _SIZES):
                    break
                await asyncio.sleep(0.02)

            async def _subscriber():
                s = await _session()
                objects = {name: [] for name in _SIZES}

                def _on_object(msg, _size, _ts, group_id, _subgroup_id):
                    name = by_size.get(len(msg.payload or b""))
                    if name is not None:
                        objects[name].append((group_id, msg.object_id))
                s.on_object_received = _on_object
                return s, objects

            _subscriber.server = server
            _subscriber.handle = handle
            yield _subscriber
    finally:
        handle.close()
        _reset_relay_state()


@requires_certs
@pytest.mark.asyncio
@pytest.mark.parametrize("draft", [20, 22])
@_TRANSPORTS
async def test_published_tracks_reach_subscribers_at_d20_and_d22(draft,
                                                                use_quic):
    # From d20 PUBLISH_OK carries only EXPIRES; Forward State follows in a
    # REQUEST_UPDATE.
    port = _flow_port(4 + (draft == 22), use_quic)
    async with _flowing(port, use_quic, draft=draft) as subscriber:
        rx, objects = await subscriber()
        for name in _SIZES:
            await rx.subscribe(_FLOW_NS, name, forward=1, wait_response=True)
        for _ in range(150):
            if all(objects[n] for n in _SIZES):
                break
            await asyncio.sleep(0.02)
        assert all(objects[n] for n in _SIZES), objects
        assert rx._close_err is None


@requires_certs
@pytest.mark.asyncio
@_TRANSPORTS
@pytest.mark.parametrize("write_through", [True, False],
                         ids=["through", "queued"])
async def test_two_tracks_on_one_session_with_and_without_write_through(
        write_through, use_quic, monkeypatch):
    monkeypatch.setattr(SendLane, "write_through", write_through)
    inline = []
    real = relay._RelayDelivery.send_nowait

    def counted(self, item):
        sent = real(self, item)
        if sent:
            inline.append(item[5])
        return sent
    monkeypatch.setattr(relay._RelayDelivery, "send_nowait", counted)
    port = _BASE_PORT + 180 + 2 * (not write_through) + (not use_quic)
    async with _flowing(port, use_quic) as subscriber:
        rx, objects = await subscriber()
        for name in _SIZES:
            await rx.subscribe(_FLOW_NS, name, forward=1, wait_response=True)
        for _ in range(250):
            if all(len(objects[n]) >= 4 * _GROUP for n in _SIZES):
                break
            await asyncio.sleep(0.02)
        for name in _SIZES:
            got = objects[name]
            assert len(got) >= 4 * _GROUP, objects
            assert len(set(got)) == len(got), got
            groups = {}
            for gid, oid in got:
                groups.setdefault(gid, []).append(oid)
            assert all(o == sorted(o) for o in groups.values()), got
        assert rx._close_err is None
    assert bool(inline) is write_through, inline


_HAS_WORKERS = (sys.platform.startswith("linux")
                and "workers" in inspect.signature(aiopquic_serve).parameters)


def _worker_of(session):
    """id() of the TransportContext (worker) a server session runs on."""
    for obj in (session, getattr(session, "_quic", None)):
        transport = getattr(obj, "_transport", None)
        if isinstance(transport, TransportContext):
            return id(transport)
    return None


@requires_certs
@pytest.mark.asyncio
@_TRANSPORTS
@pytest.mark.skipif(not _HAS_WORKERS, reason="needs aiopquic workers=")
async def test_two_workers_fan_out_to_subscribers_on_both(use_quic):
    # The publisher's session sits on one worker; subscribers are added
    # until the kernel's 4-tuple hash has put sessions on both.
    async with _flowing(_flow_port(7, use_quic), use_quic,
                        workers=2) as subscriber:
        workers = {id(t) for t in subscriber.handle.transports}
        assert len(workers) == 2
        subs = []
        for _ in range(16):
            rx, objects = await subscriber()
            for name in _SIZES:
                await rx.subscribe(_FLOW_NS, name, forward=1,
                                   wait_response=True)
            subs.append((rx, objects))
            on = {_worker_of(s) for s in subscriber.server._live}
            if len(subs) >= 2 and on == workers:
                break
        assert {_worker_of(s) for s in subscriber.server._live} == workers
        for _ in range(150):
            if all(objects[n] for _, objects in subs for n in _SIZES):
                break
            await asyncio.sleep(0.02)
        assert all(objects[n] for _, objects in subs for n in _SIZES), \
            [objects for _, objects in subs]
        assert all(rx._close_err is None for rx, _ in subs)


@requires_certs
@pytest.mark.asyncio
@_TRANSPORTS
async def test_a_forward_0_subscriber_gets_nothing_until_it_updates(
        use_quic):
    # §9.5: only a Forward State 1 subscriber raises the publisher.
    async with _flowing(_flow_port(0, use_quic), use_quic) as subscriber:
        rx, objects = await subscriber()
        await rx.subscribe(_FLOW_NS, "audio", forward=1, wait_response=True)
        video = await rx.subscribe(_FLOW_NS, "video", forward=0,
                                   wait_response=True)
        await asyncio.sleep(0.3)
        assert objects["video"] == [] and objects["audio"]
        assert _relayed("video").paused
        await rx.request_update(video.request_id, forward=1,
                                wait_response=True)
        for _ in range(100):
            if objects["video"]:
                break
            await asyncio.sleep(0.02)
        assert objects["video"]
        assert rx._close_err is None


@requires_certs
@pytest.mark.asyncio
@_TRANSPORTS
async def test_each_absolute_range_ends_at_its_own_end_group(use_quic):
    async with _flowing(_flow_port(1, use_quic), use_quic) as subscriber:
        rx, objects = await subscriber()
        ends = {"video": 3, "audio": 4}
        done = {}
        for name, end in ends.items():
            ok = await rx.subscribe(
                _FLOW_NS, name, forward=1,
                filter_type=FilterType.ABSOLUTE_RANGE, start_group=2,
                start_object=0, end_group=end, wait_response=True)
            done[name] = asyncio.get_running_loop().create_future()
            rx.register_publish_done_handler(ok.request_id,
                                             done[name].set_result)
        for name, end in ends.items():
            status = await asyncio.wait_for(done[name], 5.0)
            assert status.status_code == SubscribeDoneCode.SUBSCRIPTION_ENDED
            groups = {g for g, _ in objects[name]}
            assert groups == set(range(2, end + 1)), objects[name]
        assert rx._close_err is None


@requires_certs
@pytest.mark.asyncio
@_TRANSPORTS
async def test_largest_object_and_next_group_start_on_a_flowing_track(
        use_quic):
    async with _flowing(_flow_port(2, use_quic), use_quic) as subscriber:
        first, _ = await subscriber()
        for name in _SIZES:
            await first.subscribe(_FLOW_NS, name, forward=1,
                                  wait_response=True)
        await asyncio.sleep(0.2)
        rx, objects = await subscriber()
        video = await rx.subscribe(_FLOW_NS, "video", forward=1,
                                   filter_type=FilterType.LATEST_OBJECT,
                                   wait_response=True)
        audio = await rx.subscribe(_FLOW_NS, "audio", forward=1,
                                   filter_type=FilterType.NEXT_GROUP_START,
                                   wait_response=True)
        await asyncio.sleep(0.2)
        assert objects["video"] and objects["audio"]
        assert min(objects["video"]) > (video.largest_group_id,
                                        video.largest_object_id)
        assert min(objects["audio"]) == (audio.largest_group_id + 1, 0)
        assert rx._close_err is None


@requires_certs
@pytest.mark.asyncio
@_TRANSPORTS
async def test_a_range_already_behind_is_refused(use_quic):
    async with _flowing(_flow_port(3, use_quic), use_quic) as subscriber:
        rx, _ = await subscriber()
        with pytest.raises(MOQTRequestError) as err:
            await rx.subscribe(
                _FLOW_NS, "video", forward=1,
                filter_type=FilterType.ABSOLUTE_RANGE, start_group=0,
                start_object=0, end_group=0, wait_response=True)
        assert err.value.error_code == RequestErrorCode.INVALID_RANGE
        assert rx._close_err is None


# -- objects published before anyone subscribed ---------------------------

_AHEAD_NS = "relay/ahead"


async def _publish_ahead(session, name, groups):
    """PUBLISH, then one-object groups ended by END_OF_GROUP, sent at once
    without waiting for PUBLISH_OK (§5.1). Returns the PUBLISH."""
    msg = session.publish(namespace=_AHEAD_NS, track_name=name, forward=1)
    await _send_groups(session, msg.track_alias, name, range(groups))
    return msg


async def _send_groups(session, alias, name, groups):
    from aiomoqt.messages import SubgroupHeader
    for g in groups:
        sid = await session.open_uni_stream()
        hdr = SubgroupHeader(track_alias=alias, group_id=g, subgroup_id=0,
                             publisher_priority=128, extensions_present=True,
                             prof=session._profile)
        session.stream_write(sid, hdr.serialize().data)
        session.stream_write(sid, hdr.next_object(
            payload=f"{name}-{g}".encode(), extensions=None,
            object_id=0).data)
        session.stream_write(sid, hdr.end_group(object_id=1).data,
                             end_stream=True)


def _ahead_track(name):
    return relay._tracks.get(((b"relay", b"ahead"), name.encode()))


@contextlib.asynccontextmanager
async def _ahead(port, use_quic, groups):
    """A relay holding `groups` groups of video and audio, published on one
    session before any subscriber. Yields (publisher, subscriber, msgs)."""
    _reset_relay_state()
    relay._track_subs.clear()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=18)
    handle = await server.serve()
    try:
        async with contextlib.AsyncExitStack() as stack:
            sessions = []
            for _ in range(2):
                client = MOQTClient("localhost", port, path="/",
                                    use_quic=use_quic, verify_tls=False,
                                    supported_drafts=18)
                s = await stack.enter_async_context(client.connect())
                await s.client_session_init()
                sessions.append(s)
            pub, sub = sessions
            msgs = {name: await _publish_ahead(pub, name, groups)
                    for name in ("video", "audio")}
            for _ in range(100):
                if all(_ahead_track(n) is not None
                       and _ahead_track(n).largest == (groups - 1, 1)
                       for n in msgs):
                    break
                await asyncio.sleep(0.02)
            yield pub, sub, msgs
    finally:
        handle.close()
        _reset_relay_state()
        relay._track_subs.clear()


@requires_certs
@pytest.mark.asyncio
@_TRANSPORTS
async def test_an_absolute_start_before_largest_is_served_from_cache(
        use_quic):
    # §5.1.2: the Start MAY be less than the Largest Object; the relay
    # serves what it holds, then what arrives, each object once.
    async with _ahead(_BASE_PORT + 140 + (not use_quic), use_quic, 4) as (
            pub, rx, msgs):
        got, first = [], {}

        def _on(m, *_):
            got.append(bytes(m.payload))
            if m.payload:
                first[bytes(m.payload)] = bool((m.stream_flags or (0,))[0])
        rx.on_object_received = _on
        for name, start in (("video", 2), ("audio", 1)):
            await rx.subscribe(_AHEAD_NS, name, forward=1,
                               filter_type=FilterType.ABSOLUTE_START,
                               start_group=start, start_object=0,
                               wait_response=True)
        await asyncio.sleep(0.3)
        for name in ("video", "audio"):
            await _send_groups(pub, msgs[name].track_alias, name, [4])
        want = sorted([b"video-2", b"video-3", b"video-4",
                       b"audio-1", b"audio-2", b"audio-3", b"audio-4"])
        for _ in range(100):
            if len([p for p in got if p]) >= len(want):
                break
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.1)
        assert sorted(p for p in got if p) == want
        # §2.2: each stream opens with its subgroup's first object, replayed
        # or live, so FIRST_OBJECT passes through.
        assert all(first[p] for p in want), first
        assert rx._close_err is None


@requires_certs
@pytest.mark.asyncio
@_TRANSPORTS
async def test_a_stream_joined_mid_subgroup_does_not_claim_first_object(
        use_quic):
    from aiomoqt.messages import SubgroupHeader
    async with _ahead(_BASE_PORT + 144 + (not use_quic), use_quic, 1) as (
            pub, rx, msgs):
        sids = {}
        for name in ("video", "audio"):
            sid = sids[name] = await pub.open_uni_stream()
            hdr = SubgroupHeader(track_alias=msgs[name].track_alias,
                                 group_id=5, subgroup_id=0,
                                 publisher_priority=128,
                                 extensions_present=True, prof=pub._profile)
            pub.stream_write(sid, hdr.serialize().data)
            pub.stream_write(sid, hdr.next_object(
                payload=f"{name}-5.0".encode(), extensions=None,
                object_id=0).data)
            sids[name] = (sid, hdr)
        for _ in range(100):
            if all(_ahead_track(n).largest == (5, 0) for n in sids):
                break
            await asyncio.sleep(0.02)
        first = {}
        rx.on_object_received = lambda m, *_: first.setdefault(
            bytes(m.payload), bool((m.stream_flags or (0,))[0]))
        for name in sids:
            await rx.subscribe(_AHEAD_NS, name, forward=1,
                               filter_type=FilterType.LATEST_OBJECT,
                               wait_response=True)
        for name, (sid, hdr) in sids.items():
            pub.stream_write(sid, hdr.next_object(
                payload=f"{name}-5.1".encode(), extensions=None,
                object_id=1).data)
        for _ in range(100):
            if len(first) >= 2:
                break
            await asyncio.sleep(0.02)
        assert first == {b"video-5.1": False, b"audio-5.1": False}
        assert rx._close_err is None


@requires_certs
@pytest.mark.asyncio
@_TRANSPORTS
async def test_a_subscribe_tracks_offer_carries_largest_and_the_cache(
        use_quic):
    # §10.2.11: a PUBLISH for a track with objects carries LARGEST_OBJECT.
    async with _ahead(_BASE_PORT + 142 + (not use_quic), use_quic, 2) as (
            _pub, rx, _msgs):
        got = {"video": [], "audio": []}
        await rx.subscribe_tracks(namespace=_AHEAD_NS)
        for _ in range(2):
            offer = await rx.await_publish(timeout=5.0)
            name = offer.track_name.decode()
            assert (offer.largest_group_id, offer.largest_object_id) == (1, 1)
            rx._track_aliases[offer.track_alias] = offer.request_id
            rx.register_object_handler(
                offer.track_alias,
                lambda m, *_, n=name: got[n].append(bytes(m.payload)))
            rx.publish_ok(offer, forward=1,
                          filter_type=FilterType.ABSOLUTE_START,
                          start_group=0, start_object=0)
        for _ in range(100):
            if all(len([p for p in v if p]) >= 2 for v in got.values()):
                break
            await asyncio.sleep(0.02)
        assert {n: [p for p in v if p] for n, v in got.items()} == {
            "video": [b"video-0", b"video-1"],
            "audio": [b"audio-0", b"audio-1"]}
        assert rx._close_err is None





# (publisher draft, subscriber draft): the upstream SUBSCRIBE takes the
# publisher's draft.
_FILTER_DRAFTS = [(18, 18), (22, 22), (16, 18)]


@requires_certs
@pytest.mark.asyncio
@_TRANSPORTS
@pytest.mark.parametrize("pub_draft,sub_draft", _FILTER_DRAFTS,
                         ids=["d18", "d22", "d16-pub"])
async def test_upstream_subscribe_keeps_each_subscribers_start(
        use_quic, pub_draft, sub_draft):
    # §10.2.9: a SUBSCRIBE with no filter is unfiltered. The shared upstream
    # SUBSCRIBE must stay unfiltered (omitted), and must not end where one
    # subscriber's range ends.
    i = _FILTER_DRAFTS.index((pub_draft, sub_draft))
    port = _BASE_PORT + 160 + 2 * i + (not use_quic)
    _reset_relay_state()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic,
                                 draft=sorted({pub_draft, sub_draft},
                                              reverse=True))
    handle = await server.serve()
    upstream = {}
    try:
        pub_client = MOQTClient("localhost", port, path="/",
                                use_quic=use_quic, verify_tls=False,
                                supported_drafts=pub_draft)

        async def on_subscribe(session, msg):
            upstream[bytes(msg.track_name)] = msg
            session.subscribe_ok(request_msg=msg)
        pub_client.register_handler(MOQTMessageType.SUBSCRIBE, on_subscribe)
        async with pub_client.connect() as pub:
            await pub.client_session_init()
            await pub.publish_namespace(namespace="relay/filt", parameters={},
                                        wait_response=True)
            sub_client = MOQTClient("localhost", port, path="/",
                                    use_quic=use_quic, verify_tls=False,
                                    supported_drafts=sub_draft)
            async with sub_client.connect() as rx:
                await rx.client_session_init()
                await rx.subscribe("relay/filt", "all", filter_type=None,
                                   wait_response=True)
                await rx.subscribe("relay/filt", "range",
                                   filter_type=FilterType.ABSOLUTE_RANGE,
                                   start_group=2, start_object=1,
                                   end_group=5, wait_response=True)
    finally:
        handle.close()
        _reset_relay_state()
    got = {name: (m.filter_type, m.start_group, m.start_object)
           for name, m in upstream.items()}
    assert got == {b"all": (None, None, None),
                   b"range": (FilterType.ABSOLUTE_START, 2, 1)}, got
    # Omitted, not a Location Filter of type None (0x00).
    assert upstream[b"all"].location_filter is None





@requires_certs
@pytest.mark.asyncio
@_TRANSPORTS
async def test_a_second_publisher_in_a_namespace_keeps_the_firsts_track(
        use_quic):
    # Two live publishers announce the same namespace, each serving its own
    # track. The second announcement must not close the first's track.
    port = _flow_port(9, use_quic)
    ns = "relay/shared"
    got = {"a": 0, "b": 0}
    _reset_relay_state()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=18)
    handle = await server.serve()
    try:
        async with contextlib.AsyncExitStack() as stack:
            async def _session():
                client = MOQTClient("localhost", port, path="/",
                                    use_quic=use_quic, verify_tls=False,
                                    supported_drafts=18)
                s = await stack.enter_async_context(client.connect())
                await s.client_session_init()
                return s

            def _count(name):
                def on_object(*_args):
                    got[name] += 1
                return on_object

            async def _publisher(name):
                pub = await _session()
                PublishedTrack(pub, namespace=ns, trackname=name,
                               object_size=100, group_size=5,
                               rate=200).attach()
                await pub.publish_namespace(namespace=ns, wait_response=True)

            await _publisher("a")
            rx = await _session()
            await SubscribedTrack(rx, ns, "a",
                                  on_object=_count("a")).subscribe(timeout=5)
            first = relay._tracks[(relay._ns_tuple(ns), b"a")]
            await _publisher("b")
            before = got["a"]
            await SubscribedTrack(rx, ns, "b",
                                  on_object=_count("b")).subscribe(timeout=5)
            for _ in range(150):
                if got["b"] and got["a"] > before + 5:
                    break
                await asyncio.sleep(0.02)
            assert relay._tracks.get((relay._ns_tuple(ns), b"a")) is first
            assert got["a"] > before + 5 and got["b"], got
    finally:
        handle.close()
        _reset_relay_state()


_MP_NS = "relay/multi"
_MP_TRACKS = ("video", "audio")
_MP_PERIOD = 0.05
_MP_OBJECTS = 4
_MP_DRAFTS = pytest.mark.parametrize("draft", [18, 22])


class _Clocked(PublishedTrack):
    """One subgroup of _MP_OBJECTS objects per group, groups numbered off
    a clock every publisher shares: each publisher's copy of the track
    holds the same Locations. Groups due at Forward State 0, or once
    `stopped`, are skipped; each goes out `lag` seconds late. Payloads
    end with `tag`."""

    epoch = 0.0
    lag = 0.0
    tag = b""
    stopped = False

    async def generate(self, session, track_alias):
        from aiomoqt.messages import SubgroupHeader
        loop = asyncio.get_running_loop()
        sub = self._sub_for(session)
        start = self.epoch + self.lag
        group = max(1, int((loop.time() - start) / _MP_PERIOD) + 1)
        while not sub.done and relay._session_live(session):
            await asyncio.sleep(max(0.0, start + group * _MP_PERIOD
                                    - loop.time()))
            if sub.done or not relay._session_live(session):
                return
            if not sub.forward or self.stopped:
                group += 1
                continue
            try:
                sid = await session.open_uni_stream()
                hdr = SubgroupHeader(
                    track_alias=track_alias, group_id=group, subgroup_id=0,
                    publisher_priority=128, extensions_present=True,
                    prof=session._profile)
                session.stream_write(sid, hdr.serialize().data)
                for i in range(_MP_OBJECTS):
                    buf = hdr.next_object(payload=b"%d.%d%s" % (
                                              group, i, self.tag),
                                          extensions=None, object_id=i)
                    await session.stream_write_drain(
                        sid, buf.data, end_stream=i == _MP_OBJECTS - 1)
            except Exception:
                return
            self._largest = (group, _MP_OBJECTS - 1)
            group += 1


async def _mp_publisher(port, use_quic, draft, epoch):
    """A session publishing both _MP_TRACKS under _MP_NS. Returns its
    connection context (the caller exits it), session and tracks."""
    client = MOQTClient("localhost", port, path="/", use_quic=use_quic,
                        verify_tls=False, supported_drafts=draft)
    cm = client.connect()
    s = await cm.__aenter__()
    await s.client_session_init()
    tracks = {}
    for name in _MP_TRACKS:
        tracks[name] = _Clocked(s, _MP_NS, name)
        tracks[name].epoch = epoch
        tracks[name].attach()
    await s.publish_namespace(namespace=_MP_NS, wait_response=True)
    return cm, s, tracks


class _MpRx:
    """A subscriber to both _MP_TRACKS through the relay."""

    def __init__(self):
        self.objects = {n: [] for n in _MP_TRACKS}
        self.payloads = {n: [] for n in _MP_TRACKS}
        self.done = {n: [] for n in _MP_TRACKS}

    def _take(self, name, msg, group_id, subgroup_id):
        self.objects[name].append((group_id, subgroup_id, msg.object_id))
        self.payloads[name].append(bytes(msg.payload))

    async def subscribe(self, port, use_quic, draft, stack):
        client = MOQTClient("localhost", port, path="/", use_quic=use_quic,
                            verify_tls=False, supported_drafts=draft)
        s = await stack.enter_async_context(client.connect())
        await s.client_session_init()
        for name in _MP_TRACKS:
            await SubscribedTrack(
                s, _MP_NS, name,
                on_object=lambda m, _s, _t, g, sg, n=name:
                    self._take(n, m, g, sg),
                on_done=lambda d, n=name: self.done[n].append(d),
            ).subscribe(timeout=8.0)
        return s

    def groups(self, name) -> int:
        return len({g for g, _sg, _o in self.objects[name]})

    def assert_clean(self):
        """No Location twice; Object IDs rise on each subgroup."""
        for name, objs in self.objects.items():
            assert objs, f"no {name} objects"
            assert len(set(objs)) == len(objs), f"{name}: duplicates"
            last = {}
            for g, sg, o in objs:
                assert o > last.get((g, sg), -1), (name, g, sg, o)
                last[(g, sg)] = o

    def assert_complete_after(self, group):
        """Every group past `group`, the newest excepted, arrived whole."""
        for name, objs in self.objects.items():
            got = {}
            for g, _sg, o in objs:
                got.setdefault(g, set()).add(o)
            later = sorted(g for g in got if g > group)[:-1]
            assert later, f"{name}: no group after {group}"
            for g in later:
                assert len(got[g]) == _MP_OBJECTS, (name, g, sorted(got[g]))


def _mp_tracks():
    return [relay._tracks.get(((b"relay", b"multi"), n.encode()))
            for n in _MP_TRACKS]


async def _until(predicate, timeout=4.0):
    for _ in range(int(timeout / 0.02)):
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return predicate()


def _generating(tracks) -> bool:
    return all(any(s.generating for s in t._subs) for t in tracks.values())


@requires_certs
@pytest.mark.asyncio
@_MP_DRAFTS
@_TRANSPORTS
async def test_each_announcing_publisher_gets_the_subscribe(draft, use_quic):
    # §7.6: a SUBSCRIBE goes to every publisher of the namespace; the
    # copies merge without a Location twice. The standby leaving takes
    # nothing from delivery.
    port = _flow_port(10 + (draft == 22), use_quic)
    _reset_relay_state()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    epoch = asyncio.get_running_loop().time()
    pubs = []
    try:
        pubs.append(await _mp_publisher(port, use_quic, draft, epoch))
        pubs.append(await _mp_publisher(port, use_quic, draft, epoch))
        async with contextlib.AsyncExitStack() as stack:
            rx = _MpRx()
            await rx.subscribe(port, use_quic, draft, stack)
            assert await _until(lambda: all(_generating(p[2]) for p in pubs))
            assert await _until(lambda: all(len(t.standby) == 1
                                            for t in _mp_tracks()))
            assert await _until(lambda: all(rx.groups(n) >= 8
                                            for n in _MP_TRACKS))
            # The newest announcer is asked first and serves.
            standby = pubs.pop(0)
            await standby[0].__aexit__(None, None, None)
            assert await _until(lambda: not any(t.standby
                                                for t in _mp_tracks()))
            assert all(t.feed is None for t in _mp_tracks())
            seen = {n: rx.groups(n) for n in _MP_TRACKS}
            assert await _until(lambda: all(rx.groups(n) >= seen[n] + 4
                                            for n in _MP_TRACKS))
            assert not any(rx.done.values()), rx.done
            rx.assert_clean()
    finally:
        for cm, _s, _t in pubs:
            await cm.__aexit__(None, None, None)
        handle.close()
        _reset_relay_state()


@requires_certs
@pytest.mark.asyncio
@_MP_DRAFTS
@_TRANSPORTS
async def test_a_later_announcer_is_subscribed_to_live_tracks(draft,
                                                             use_quic):
    # §7.6: a PUBLISH_NAMESPACE matching a live subscription gets a
    # SUBSCRIBE for each of its tracks.
    port = _flow_port(12 + (draft == 22), use_quic)
    _reset_relay_state()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    epoch = asyncio.get_running_loop().time()
    pubs = []
    try:
        pubs.append(await _mp_publisher(port, use_quic, draft, epoch))
        async with contextlib.AsyncExitStack() as stack:
            rx = _MpRx()
            await rx.subscribe(port, use_quic, draft, stack)
            assert await _until(lambda: all(rx.groups(n) >= 4
                                            for n in _MP_TRACKS))
            pubs.append(await _mp_publisher(port, use_quic, draft, epoch))
            assert await _until(lambda: _generating(pubs[1][2]))
            assert await _until(lambda: all(len(t.standby) == 1
                                            for t in _mp_tracks()))
            seen = {n: rx.groups(n) for n in _MP_TRACKS}
            assert await _until(lambda: all(rx.groups(n) >= seen[n] + 4
                                            for n in _MP_TRACKS))
            rx.assert_clean()
    finally:
        for cm, _s, _t in pubs:
            await cm.__aexit__(None, None, None)
        handle.close()
        _reset_relay_state()


@requires_certs
@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["publish_done", "close"])
@_MP_DRAFTS
@_TRANSPORTS
async def test_delivery_fails_over_to_the_remaining_publisher(how, draft,
                                                             use_quic):
    # §7.3: the serving publisher ending its track, or its session, hands
    # delivery to the other one with no PUBLISH_DONE downstream; the last
    # one ending ends the track.
    port = _flow_port(14 + (draft == 22) + 2 * (how == "close"), use_quic)
    _reset_relay_state()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    epoch = asyncio.get_running_loop().time()
    pubs = []
    try:
        pubs.append(await _mp_publisher(port, use_quic, draft, epoch))
        pubs.append(await _mp_publisher(port, use_quic, draft, epoch))
        async with contextlib.AsyncExitStack() as stack:
            rx = _MpRx()
            await rx.subscribe(port, use_quic, draft, stack)
            assert await _until(lambda: all(len(t.standby) == 1
                                            for t in _mp_tracks()))
            assert await _until(lambda: all(rx.groups(n) >= 4
                                            for n in _MP_TRACKS))
            # The newest announcer is asked first and serves.
            first = pubs.pop()
            dropped_at = max(g for objs in rx.objects.values()
                             for g, _sg, _o in objs)
            if how == "close":
                await first[0].__aexit__(None, None, None)
            else:
                for t in first[2].values():
                    t.end()
            assert await _until(lambda: all(
                t.feed is not None and not t.standby for t in _mp_tracks()))
            seen = {n: rx.groups(n) for n in _MP_TRACKS}
            assert await _until(lambda: all(rx.groups(n) >= seen[n] + 6
                                            for n in _MP_TRACKS))
            assert not any(rx.done.values()), rx.done
            rx.assert_clean()
            rx.assert_complete_after(dropped_at + 1)
            for t in pubs[0][2].values():
                t.end()
            assert await _until(lambda: all(rx.done.values())), rx.done
        if how != "close":
            await first[0].__aexit__(None, None, None)
    finally:
        for cm, _s, _t in pubs:
            await cm.__aexit__(None, None, None)
        handle.close()
        _reset_relay_state()


def _one_object_publisher(port, use_quic, draft, status):
    """A client answering each SUBSCRIBE with one object on one stream,
    then FIN and PUBLISH_DONE `status` counting that stream."""
    async def on_subscribe(session, msg):
        ok = session.subscribe_ok(request_msg=msg)
        sid = await session.open_uni_stream()
        hdr = SubgroupHeader(track_alias=ok.track_alias, group_id=0,
                             subgroup_id=0, prof=session._profile)
        session.stream_write(sid, hdr.serialize().data)
        session.stream_write(sid, hdr.next_object(payload=b"x").data,
                             end_stream=True)
        # Long enough for the relay to subscribe every publisher.
        await asyncio.sleep(0.05)
        session.subscribe_done(msg.request_id, stream_count=1,
                               status_code=status)

    client = MOQTClient("localhost", port, path="/", use_quic=use_quic,
                        verify_tls=False, supported_drafts=draft)
    client.register_handler(MOQTMessageType.SUBSCRIBE, on_subscribe)
    return client


async def _ended_tracks(port, use_quic, pubs, sub_draft):
    """Each of `pubs` (draft, status) publishes _DONE_NS; a sub_draft
    subscriber's PUBLISH_DONE for each of _MP_TRACKS, which must come
    well inside the relay's TERMINAL_GRACE_S."""
    async with contextlib.AsyncExitStack() as stack:
        for draft, status in pubs:
            pub = await stack.enter_async_context(_one_object_publisher(
                port, use_quic, draft, status).connect())
            await pub.client_session_init()
            await pub.publish_namespace(namespace=_DONE_NS, parameters={},
                                        wait_response=True)
        rx = await stack.enter_async_context(MOQTClient(
            "localhost", port, path="/", use_quic=use_quic,
            verify_tls=False, supported_drafts=sub_draft).connect())
        await rx.client_session_init()
        loop = asyncio.get_running_loop()
        done = {n: loop.create_future() for n in _MP_TRACKS}
        for name in _MP_TRACKS:
            await rx.subscribe(_DONE_NS, name, wait_response=True,
                               on_done=lambda m, f=done[name]:
                                   f.done() or f.set_result(m))
        got = {n: await asyncio.wait_for(done[n], relay.TERMINAL_GRACE_S / 2)
               for n in _MP_TRACKS}
        assert rx._close_err is None
        return got


_DONE_NS = "relay/done"


@requires_certs
@pytest.mark.asyncio
@_MP_DRAFTS
@_TRANSPORTS
async def test_publish_done_follows_a_failed_over_publishers_streams(
        draft, use_quic):
    # Both publishers end the track; the relay fails over to the second
    # and counts its stream's end, so PUBLISH_DONE is not held.
    port = _BASE_PORT + 210 + 2 * (draft == 22) + (not use_quic)
    _reset_relay_state()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    try:
        ended = SubscribeDoneCode.TRACK_ENDED
        got = await _ended_tracks(port, use_quic,
                                  [(draft, ended), (draft, ended)], draft)
        assert {n: m.status_code for n, m in got.items()} == {
            n: ended for n in _MP_TRACKS}
    finally:
        handle.close()
        _reset_relay_state()


@requires_certs
@pytest.mark.asyncio
@_TRANSPORTS
async def test_a_d18_subscription_ended_reaches_a_d22_subscriber(use_quic):
    # d20 removed PUBLISH_DONE SUBSCRIPTION_ENDED: a d22 subscriber of a
    # d18 publisher that ends with it is told TRACK_ENDED.
    port = _BASE_PORT + 214 + (not use_quic)
    _reset_relay_state()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=(22, 18))
    handle = await server.serve()
    try:
        got = await _ended_tracks(
            port, use_quic, [(18, SubscribeDoneCode.SUBSCRIPTION_ENDED)], 22)
        assert {n: m.status_code for n, m in got.items()} == {
            n: SubscribeDoneCode.TRACK_ENDED for n in _MP_TRACKS}
    finally:
        handle.close()
        _reset_relay_state()


@requires_certs
@pytest.mark.asyncio
@_MP_DRAFTS
@_TRANSPORTS
async def test_a_standby_numbered_far_behind_sends_nothing_older(draft,
                                                                 use_quic):
    # A publisher announcing the track numbered far below what the relay
    # holds is a copy while the serving one lives. Once it is the only
    # feed it has restarted the track: the subscriber gets PUBLISH_DONE,
    # and nothing older than what was forwarded before it.
    port = _flow_port(18 + (draft == 22), use_quic)
    _reset_relay_state()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    now = asyncio.get_running_loop().time()
    pubs = []
    try:
        pubs.append(await _mp_publisher(port, use_quic, draft, now - 60))
        async with contextlib.AsyncExitStack() as stack:
            rx = _MpRx()
            await rx.subscribe(port, use_quic, draft, stack)
            assert await _until(lambda: all(rx.groups(n) >= 4
                                            for n in _MP_TRACKS))
            pubs.append(await _mp_publisher(port, use_quic, draft, now))
            assert await _until(lambda: all(len(t.standby) == 1
                                            for t in _mp_tracks()))
            olds = _mp_tracks()
            assert await _until(lambda: all(t.merge.copies for t in olds))
            first = pubs.pop(0)
            await first[0].__aexit__(None, None, None)
            assert await _until(lambda: all(
                t.feed is not None and not t.standby for t in olds))
            assert await _until(lambda: all(rx.done.values())), rx.done
            assert _mp_tracks() == olds
            rx.assert_clean()
            for objs in rx.objects.values():
                assert min(g for g, _sg, _o in objs) > 60 / _MP_PERIOD - 10
    finally:
        for cm, _s, _t in pubs:
            await cm.__aexit__(None, None, None)
        handle.close()
        _reset_relay_state()


_PUSH_PORT = 21700


def _push_port(case, use_quic):
    return _PUSH_PORT + 2 * case + (not use_quic)


async def _mp_pusher(port, use_quic, draft, epoch, largest=False, lag=0.0,
                     tag=b"", cls=None):
    """A session PUBLISHing both _MP_TRACKS under _MP_NS as `cls` tracks
    (_Clocked), announcing no namespace, each group `lag` seconds late and
    payloads ending `tag`; with `largest`, each PUBLISH carries the
    clock's Largest. Returns its connection context, session and
    tracks."""
    client = MOQTClient("localhost", port, path="/", use_quic=use_quic,
                        verify_tls=False, supported_drafts=draft)
    cm = client.connect()
    s = await cm.__aenter__()
    await s.client_session_init()
    tracks = {}
    now = asyncio.get_running_loop().time()
    for name in _MP_TRACKS:
        tracks[name] = (cls or _Clocked)(s, _MP_NS, name)
        tracks[name].epoch = epoch
        tracks[name].lag = lag
        tracks[name].tag = tag
        if largest:
            tracks[name]._largest = (int((now - epoch - lag) / _MP_PERIOD),
                                     0)
        await tracks[name].publish(announce_namespace=False,
                                   publish_track=True)
    return cm, s, tracks


async def _push_two(pubs, port, use_quic, draft, epochs):
    """Two pushers onto `pubs`, the first serving, the second each track's
    standby."""
    pubs.append(await _mp_pusher(port, use_quic, draft, epochs[0]))
    await until_published(_MP_NS, _MP_TRACKS)
    pubs.append(await _mp_pusher(port, use_quic, draft, epochs[1]))
    assert await _until(lambda: all(
        t is not None and len(t.standby) == 1 for t in _mp_tracks()))


def _forwards(pubs) -> list:
    return [t._subs[0].forward for _cm, _s, ts in pubs for t in ts.values()]


@requires_certs
@pytest.mark.asyncio
@pytest.mark.parametrize("which", ["first", "second"])
@pytest.mark.parametrize("how", ["publish_done", "close"])
@_MP_DRAFTS
@_TRANSPORTS
async def test_pushed_tracks_merge_and_fail_over(which, how, draft,
                                                 use_quic):
    # §7.3: two sessions PUBLISH the same tracks; each Location reaches the
    # subscriber once. Either one ending its tracks or its session leaves
    # delivery to the other with no PUBLISH_DONE downstream; the last one
    # ending ends the tracks.
    port = _push_port(4 * (which == "second") + 2 * (how == "close")
                      + (draft == 22), use_quic)
    _reset_relay_state()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    epoch = asyncio.get_running_loop().time()
    pubs, closed = [], []
    try:
        await _push_two(pubs, port, use_quic, draft, (epoch, epoch))
        async with contextlib.AsyncExitStack() as stack:
            rx = _MpRx()
            await rx.subscribe(port, use_quic, draft, stack)
            assert await _until(lambda: all(_generating(p[2]) for p in pubs))
            assert await _until(lambda: all(rx.groups(n) >= 4
                                            for n in _MP_TRACKS))
            # Both deliver: the overlap is dropped as copies.
            assert await _until(lambda: all(t.merge.copies for t in _mp_tracks()))
            gone, kept = pubs if which == "first" else pubs[::-1]
            dropped_at = max(g for objs in rx.objects.values()
                             for g, _sg, _o in objs)
            if how == "close":
                closed.append(gone)
                await gone[0].__aexit__(None, None, None)
            else:
                for t in gone[2].values():
                    t.end()
            assert await _until(lambda: all(
                not t.standby and (t.feed is not None) == (which == "first")
                for t in _mp_tracks()))
            seen = {n: rx.groups(n) for n in _MP_TRACKS}
            assert await _until(lambda: all(rx.groups(n) >= seen[n] + 6
                                            for n in _MP_TRACKS))
            assert not any(rx.done.values()), rx.done
            rx.assert_clean()
            rx.assert_complete_after(dropped_at + 1)
            for t in kept[2].values():
                t.end()
            assert await _until(lambda: all(rx.done.values())), rx.done
    finally:
        for cm, _s, _t in [p for p in pubs if p not in closed]:
            await cm.__aexit__(None, None, None)
        handle.close()
        _reset_relay_state()


@requires_certs
@pytest.mark.asyncio
@_MP_DRAFTS
@_TRANSPORTS
async def test_pause_and_resume_reach_every_pushed_feed(draft, use_quic):
    # --pause-after lowers the Forward State of each publisher of an
    # unwatched track; the next subscriber raises it on each.
    port = _push_port(8 + (draft == 22), use_quic)
    _reset_relay_state()
    relay._pause_after = 0.3
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    epoch = asyncio.get_running_loop().time()
    pubs = []
    try:
        await _push_two(pubs, port, use_quic, draft, (epoch, epoch))
        async with contextlib.AsyncExitStack() as stack:
            rx = _MpRx()
            await rx.subscribe(port, use_quic, draft, stack)
            assert await _until(lambda: all(_forwards(pubs)))
            assert await _until(lambda: all(rx.groups(n) >= 4
                                            for n in _MP_TRACKS))
            assert await _until(lambda: all(t.merge.copies for t in _mp_tracks()))
        assert await _until(lambda: all(t.paused for t in _mp_tracks()))
        assert await _until(lambda: not any(_forwards(pubs))), _forwards(pubs)
        await asyncio.sleep(2 * _MP_PERIOD)
        taken = [(t._objects_in, t.merge.copies) for t in _mp_tracks()]
        await asyncio.sleep(4 * _MP_PERIOD)
        assert [(t._objects_in, t.merge.copies) for t in _mp_tracks()] == taken
        async with contextlib.AsyncExitStack() as stack:
            rx = _MpRx()
            await rx.subscribe(port, use_quic, draft, stack)
            assert await _until(lambda: all(_forwards(pubs))), \
                _forwards(pubs)
            assert all(not t.paused and len(t.standby) == 1
                       for t in _mp_tracks())
            assert await _until(lambda: all(rx.groups(n) >= 4
                                            for n in _MP_TRACKS))
            assert await _until(lambda: all(
                t.merge.copies > c for t, (_n, c) in zip(_mp_tracks(), taken)))
            rx.assert_clean()
    finally:
        relay._pause_after = relay.PAUSE_AFTER_S
        for cm, _s, _t in pubs:
            await cm.__aexit__(None, None, None)
        handle.close()
        _reset_relay_state()


@requires_certs
@pytest.mark.asyncio
@pytest.mark.parametrize("largest", [True, False],
                         ids=["largest", "no-largest"])
@pytest.mark.parametrize("old", ["sending", "silent"])
@_MP_DRAFTS
@_TRANSPORTS
async def test_a_pusher_numbered_far_behind_joins_as_a_standby(
        largest, old, draft, use_quic):
    # A second session PUBLISHing the track numbered far below Largest,
    # its PUBLISH with or without a Largest, joins as a standby: while the
    # old publisher sends, the track is kept and its subscriber gets no
    # PUBLISH_DONE; once the old one is silent past a group's time, its
    # session still open, the track restarts from the new one. Either way
    # the subscriber gets nothing older than what was forwarded.
    port = _push_port(10 + (draft == 22) + 2 * (old == "silent")
                      + 4 * (not largest), use_quic)
    _reset_relay_state()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    now = asyncio.get_running_loop().time()
    pubs = []
    try:
        pubs.append(await _mp_pusher(port, use_quic, draft, now - 60))
        await until_published(_MP_NS, _MP_TRACKS)
        async with contextlib.AsyncExitStack() as stack:
            rx = _MpRx()
            await rx.subscribe(port, use_quic, draft, stack)
            assert await _until(lambda: all(rx.groups(n) >= 4
                                            for n in _MP_TRACKS))
            if old == "silent":
                for t in pubs[0][2].values():
                    t.stopped = True
            olds = _mp_tracks()
            pubs.append(await _mp_pusher(port, use_quic, draft, now,
                                         largest=largest))
            assert await _until(lambda: all(
                (len(t.standby) == 1 and t.merge.copies)
                or (old == "silent" and t.feed is not None)
                for t in olds))
            seen = {n: rx.groups(n) for n in _MP_TRACKS}
            if old == "sending":
                await asyncio.sleep(3 * relay.MIN_LOSS_SPAN_S)
                assert await _until(lambda: all(rx.groups(n) >= seen[n] + 4
                                                for n in _MP_TRACKS))
                assert not any(rx.done.values()), rx.done
            else:
                assert await _until(lambda: all(rx.done.values())), rx.done
                assert all(t.feed is not None and not t.standby
                           for t in olds)
            assert _mp_tracks() == olds
            for objs in rx.objects.values():
                assert min(g for g, _sg, _o in objs) > 60 / _MP_PERIOD - 10
            rx.assert_clean()
            assert pubs[0][1]._close_err is None
    finally:
        for cm, _s, _t in pubs:
            await cm.__aexit__(None, None, None)
        handle.close()
        _reset_relay_state()


@requires_certs
@pytest.mark.asyncio
@pytest.mark.parametrize("largest", [True, False],
                         ids=["largest", "no-largest"])
@_MP_DRAFTS
@_TRANSPORTS
async def test_a_pusher_numbered_far_behind_a_paused_track_joins_as_a_standby(
        largest, draft, use_quic):
    # The old publisher went silent with its session open and the track
    # paused; one numbered far below Largest PUBLISHes it, with or without
    # a Largest. It joins as a standby, the next subscriber's resume
    # reaches both publishers, and nothing older than what was forwarded
    # reaches that subscriber; a group's time on, the silent publisher is
    # passed over and the track restarts.
    port = _push_port(22 + (draft == 22) + 2 * (not largest), use_quic)
    _reset_relay_state()
    relay._pause_after = 0.3
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    now = asyncio.get_running_loop().time()
    pubs = []
    try:
        pubs.append(await _mp_pusher(port, use_quic, draft, now - 60))
        await until_published(_MP_NS, _MP_TRACKS)
        async with contextlib.AsyncExitStack() as stack:
            rx = _MpRx()
            await rx.subscribe(port, use_quic, draft, stack)
            assert await _until(lambda: all(rx.groups(n) >= 4
                                            for n in _MP_TRACKS))
        assert await _until(lambda: all(t.paused for t in _mp_tracks()))
        for t in pubs[0][2].values():
            t.stopped = True
        olds = _mp_tracks()
        pubs.append(await _mp_pusher(port, use_quic, draft, now,
                                     largest=largest))
        assert await _until(lambda: all(len(t.standby) == 1 for t in olds))
        async with contextlib.AsyncExitStack() as stack:
            rx = _MpRx()
            await rx.subscribe(port, use_quic, draft, stack)
            assert await _until(lambda: all(_forwards(pubs)))
            assert await _until(lambda: all(rx.done.values())), rx.done
            assert _mp_tracks() == olds
            assert all(t.feed is not None and not t.standby for t in olds)
            assert all(g > 60 / _MP_PERIOD - 10
                       for objs in rx.objects.values()
                       for g, _sg, _o in objs)
    finally:
        relay._pause_after = relay.PAUSE_AFTER_S
        for cm, _s, _t in pubs:
            await cm.__aexit__(None, None, None)
        handle.close()
        _reset_relay_state()


@requires_certs
@pytest.mark.asyncio
@_MP_DRAFTS
@_TRANSPORTS
async def test_a_pusher_joining_a_paused_track_is_not_taken_for_a_restart(
        draft, use_quic):
    # A paused track's Largest falls behind a clock-numbered publisher: a
    # further PUBLISH then joins as a feed rather than superseding the
    # track, and both feed the next subscriber.
    port = _push_port(20 + (draft == 22), use_quic)
    _reset_relay_state()
    relay._pause_after = 0.3
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    epoch = asyncio.get_running_loop().time()
    pubs = []
    try:
        pubs.append(await _mp_pusher(port, use_quic, draft, epoch))
        await until_published(_MP_NS, _MP_TRACKS)
        async with contextlib.AsyncExitStack() as stack:
            rx = _MpRx()
            await rx.subscribe(port, use_quic, draft, stack)
            assert await _until(lambda: all(rx.groups(n) >= 4
                                            for n in _MP_TRACKS))
        assert await _until(lambda: all(t.paused for t in _mp_tracks()))
        olds = _mp_tracks()
        await asyncio.sleep(10 * _MP_PERIOD)
        pubs.append(await _mp_pusher(port, use_quic, draft, epoch,
                                     largest=True))
        assert await _until(lambda: all(
            t is not None and len(t.standby) == 1 for t in _mp_tracks()))
        assert _mp_tracks() == olds
        copies = [t.merge.copies for t in olds]
        async with contextlib.AsyncExitStack() as stack:
            rx = _MpRx()
            await rx.subscribe(port, use_quic, draft, stack)
            assert await _until(lambda: all(_forwards(pubs)))
            assert await _until(lambda: all(rx.groups(n) >= 4
                                            for n in _MP_TRACKS))
            assert await _until(lambda: all(
                t.merge.copies > c for t, c in zip(olds, copies)))
            assert _mp_tracks() == olds
            assert all(len(t.standby) == 1 for t in olds)
            assert not any(rx.done.values()), rx.done
            rx.assert_clean()
    finally:
        relay._pause_after = relay.PAUSE_AFTER_S
        for cm, _s, _t in pubs:
            await cm.__aexit__(None, None, None)
        handle.close()
        _reset_relay_state()


@requires_certs
@pytest.mark.asyncio
@_MP_DRAFTS
@_TRANSPORTS
async def test_pushers_starting_together_both_feed_an_offered_track(
        draft, use_quic):
    # Two sessions PUBLISH the same tracks back to back while the first's
    # PUBLISH_OK is held for a SUBSCRIBE_TRACKS offer: the second joins,
    # one offer goes out per track, each Location arrives once, and the
    # serving one closing fails over.
    port = _push_port(18 + (draft == 22), use_quic)
    _reset_relay_state()
    relay._track_subs.clear()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    epoch = asyncio.get_running_loop().time()
    pubs, closed = [], []
    got = _MpRx()
    try:
        async with contextlib.AsyncExitStack() as stack:
            rx = await stack.enter_async_context(MOQTClient(
                "localhost", port, path="/", use_quic=use_quic,
                verify_tls=False, supported_drafts=draft).connect())
            await rx.client_session_init()
            await rx.subscribe_tracks(namespace=_MP_NS)
            assert await _until(lambda: relay._track_subs)
            pubs.append(await _mp_pusher(port, use_quic, draft, epoch))
            pubs.append(await _mp_pusher(port, use_quic, draft, epoch))
            assert await _until(lambda: all(
                t is not None and len(t.standby) == 1 for t in _mp_tracks()))
            for _ in _MP_TRACKS:
                msg = await rx.await_publish(timeout=5.0)
                name = msg.track_name.decode()
                rx._track_aliases[msg.track_alias] = msg.request_id
                rx.register_object_handler(
                    msg.track_alias,
                    lambda m, _s, _t, g, sg, n=name:
                        got.objects[n].append((g, sg, m.object_id)))
                rx.register_publish_done_handler(
                    msg.request_id, lambda d, n=name: got.done[n].append(d))
                rx.publish_ok(msg, forward=1)
            assert await _until(lambda: all(_generating(p[2]) for p in pubs))
            assert await _until(lambda: all(got.groups(n) >= 4
                                            for n in _MP_TRACKS))
            assert await _until(lambda: all(t.merge.copies for t in _mp_tracks()))
            assert rx._publish_announcements.empty()
            dropped_at = max(g for objs in got.objects.values()
                             for g, _sg, _o in objs)
            closed.append(pubs[0])
            await pubs[0][0].__aexit__(None, None, None)
            assert await _until(lambda: all(
                t.feed is not None and not t.standby for t in _mp_tracks()))
            seen = {n: got.groups(n) for n in _MP_TRACKS}
            assert await _until(lambda: all(got.groups(n) >= seen[n] + 6
                                            for n in _MP_TRACKS))
            assert not any(got.done.values()), got.done
            got.assert_clean()
            got.assert_complete_after(dropped_at + 1)
            for t in pubs[1][2].values():
                t.end()
            assert await _until(lambda: all(got.done.values())), got.done
            assert rx._close_err is None
    finally:
        for cm, _s, _t in [p for p in pubs if p not in closed]:
            await cm.__aexit__(None, None, None)
        handle.close()
        _reset_relay_state()
        relay._track_subs.clear()


@requires_certs
@pytest.mark.asyncio
@pytest.mark.parametrize("lag", [0.5, 2.0])
@_MP_DRAFTS
@_TRANSPORTS
async def test_a_standby_groups_behind_is_a_copy(lag, draft, use_quic):
    # A further publisher sending the same objects `lag` late, many groups
    # behind Largest, is a copy: what it sends is dropped as already held,
    # and it serves without a PUBLISH_DONE once the serving one ends.
    port = _push_port(28 + (draft == 22) + 2 * (lag > 1), use_quic)
    _reset_relay_state()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    epoch = asyncio.get_running_loop().time()
    pubs, closed = [], []
    try:
        pubs.append(await _mp_pusher(port, use_quic, draft, epoch))
        await until_published(_MP_NS, _MP_TRACKS)
        pubs.append(await _mp_pusher(port, use_quic, draft, epoch, lag=lag))
        assert await _until(lambda: all(
            t is not None and len(t.standby) == 1 for t in _mp_tracks()))
        olds = _mp_tracks()
        async with contextlib.AsyncExitStack() as stack:
            rx = _MpRx()
            await rx.subscribe(port, use_quic, draft, stack)
            assert await _until(lambda: all(_generating(p[2]) for p in pubs))
            assert await _until(lambda: all(t.merge.copies for t in olds),
                                lag + 4.0)
            seen = {n: rx.groups(n) for n in _MP_TRACKS}
            assert await _until(lambda: all(rx.groups(n) >= seen[n] + 8
                                            for n in _MP_TRACKS))
            assert _mp_tracks() == olds
            assert all(len(t.standby) == 1 for t in olds)
            assert not any(rx.done.values()), rx.done
            dropped_at = max(g for objs in rx.objects.values()
                             for g, _sg, _o in objs)
            closed.append(pubs[0])
            await pubs[0][0].__aexit__(None, None, None)
            assert await _until(lambda: all(
                t.feed is not None and not t.standby for t in olds))
            assert await _until(lambda: all(
                max(g for g, _sg, _o in rx.objects[n]) > dropped_at + 4
                for n in _MP_TRACKS), lag + 4.0)
            assert _mp_tracks() == olds
            assert not any(rx.done.values()), rx.done
            rx.assert_clean()
            rx.assert_complete_after(dropped_at + 1)
    finally:
        for cm, _s, _t in [p for p in pubs if p not in closed]:
            await cm.__aexit__(None, None, None)
        handle.close()
        _reset_relay_state()


_PACED_PERIOD = 0.2
_PACED_STEP = _PACED_PERIOD / _MP_OBJECTS


class _Paced(_Clocked):
    """_Clocked with each group's objects spread across its period, the
    first one written being the next object due, partway into its group.
    Once `stopped`, the open stream gets nothing more and stays open."""

    async def generate(self, session, track_alias):
        from aiomoqt.messages import SubgroupHeader
        loop = asyncio.get_running_loop()
        sub = self._sub_for(session)
        start = self.epoch + self.lag
        n = max(_MP_OBJECTS, int((loop.time() - start) / _PACED_STEP) + 1)
        sid = hdr = None
        while not sub.done and relay._session_live(session):
            await asyncio.sleep(max(0.0, start + n * _PACED_STEP
                                    - loop.time()))
            if sub.done or not relay._session_live(session):
                return
            group, i = divmod(n, _MP_OBJECTS)
            n += 1
            if self.stopped:
                continue
            last = i == _MP_OBJECTS - 1
            try:
                if sid is None or hdr.group_id != group:
                    sid = await session.open_uni_stream()
                    hdr = SubgroupHeader(
                        track_alias=track_alias, group_id=group,
                        subgroup_id=0, publisher_priority=128,
                        extensions_present=True, prof=session._profile)
                    session.stream_write(sid, hdr.serialize().data)
                buf = hdr.next_object(payload=b"%d.%d%s" % (
                                          group, i, self.tag),
                                      extensions=None, object_id=i)
                await session.stream_write_drain(sid, buf.data,
                                                 end_stream=last)
            except Exception:
                return
            if last:
                sid = None
            self._largest = (group, i)


async def _into_group(epoch, steps):
    """Sleep until `steps` objects into the next group of the clock."""
    loop = asyncio.get_running_loop()
    t = loop.time() - epoch
    await asyncio.sleep((int(t / _PACED_PERIOD) + 1) * _PACED_PERIOD
                        + steps * _PACED_STEP - t)


@requires_certs
@pytest.mark.asyncio
@_MP_DRAFTS
@_TRANSPORTS
async def test_a_publisher_joining_ahead_mid_group_leaves_no_hole(draft,
                                                                  use_quic):
    # A further publisher 2.5 objects ahead of the serving one, joining
    # partway into a group, serves from its next group: the objects in
    # between still come from the serving one. So again when it goes
    # silent mid-group, closes and rejoins mid-group.
    port = _push_port(34 + (draft == 22), use_quic)
    _reset_relay_state()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    epoch = asyncio.get_running_loop().time()
    pubs, closed = [], []
    try:
        pubs.append(await _mp_pusher(port, use_quic, draft, epoch,
                                     lag=2.5 * _PACED_STEP, cls=_Paced))
        await until_published(_MP_NS, _MP_TRACKS)
        olds = _mp_tracks()
        async with contextlib.AsyncExitStack() as stack:
            rx = _MpRx()
            await rx.subscribe(port, use_quic, draft, stack)
            assert await _until(lambda: all(rx.groups(n) >= 2
                                            for n in _MP_TRACKS))
            first = max(min(g for g, _sg, _o in objs)
                        for objs in rx.objects.values())
            for _ in range(2):
                await _into_group(epoch, 1.25)
                pubs.append(await _mp_pusher(port, use_quic, draft, epoch,
                                             cls=_Paced))
                assert await _until(lambda: all(len(t.standby) == 1
                                                for t in olds))
                seen = {n: rx.groups(n) for n in _MP_TRACKS}
                assert await _until(lambda: all(rx.groups(n) >= seen[n] + 4
                                                for n in _MP_TRACKS))
                for t in olds:
                    feed = t.standby[0]
                    won = t.merge.feeds[feed].won
                    assert won and t.merge.feeds[None].copies, (
                        won, t.merge.feeds[None].copies)
                    assert t.merge.feeds[feed].lag_s == 0.0
                    assert t.merge.feeds[None].lag_s > 0.02
                    rows = relay._feed_rows(t)
                    assert [r["serving"] for r in rows] == [True, False]
                    assert rows[1]["won"] == won, rows
                await _into_group(epoch, 1.25)
                for tr in pubs[-1][2].values():
                    tr.stopped = True
                await asyncio.sleep(2 * _PACED_PERIOD)
                closed.append(pubs[-1])
                await pubs[-1][0].__aexit__(None, None, None)
                assert await _until(lambda: not any(t.standby
                                                    for t in olds))
            seen = {n: rx.groups(n) for n in _MP_TRACKS}
            assert await _until(lambda: all(rx.groups(n) >= seen[n] + 2
                                            for n in _MP_TRACKS))
            assert _mp_tracks() == olds
            assert not any(rx.done.values()), rx.done
            rx.assert_clean()
            rx.assert_complete_after(first)
    finally:
        for cm, _s, _t in [p for p in pubs if p not in closed]:
            await cm.__aexit__(None, None, None)
        handle.close()
        _reset_relay_state()


@requires_certs
@pytest.mark.asyncio
@_MP_DRAFTS
@_TRANSPORTS
async def test_a_copy_that_differs_is_dropped_and_logged_once(
        draft, use_quic, caplog, monkeypatch):
    # §2.1: a further publisher's Object 0 differing in size from the one
    # taken is still dropped as a copy; it is counted and logged once per
    # publisher and track. The viewer gets the copy that came first.
    caplog.set_level(logging.WARNING, logger="aiomoqt.relay")
    first = {}
    on_object = relay._RelayedTrack.on_object

    def noted(self, msg, size, recv_us, group_id, *args, **kw):
        first.setdefault((self.key[1].decode(), group_id, msg.object_id),
                         bytes(msg.payload or b""))
        return on_object(self, msg, size, recv_us, group_id, *args, **kw)
    monkeypatch.setattr(relay._RelayedTrack, "on_object", noted)
    port = _push_port(32 + (draft == 22), use_quic)
    _reset_relay_state()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    epoch = asyncio.get_running_loop().time()
    pubs = []
    try:
        pubs.append(await _mp_pusher(port, use_quic, draft, epoch))
        await until_published(_MP_NS, _MP_TRACKS)
        pubs.append(await _mp_pusher(port, use_quic, draft, epoch, lag=0.3,
                                     tag=b"+"))
        assert await _until(lambda: all(
            t is not None and len(t.standby) == 1 for t in _mp_tracks()))
        # Both are paused until the viewer joins. Joining past the lag, it
        # may get groups the first publisher skipped from the second.
        await asyncio.sleep(0.4)
        async with contextlib.AsyncExitStack() as stack:
            rx = _MpRx()
            await rx.subscribe(port, use_quic, draft, stack)
            assert await _until(lambda: all(t.merge.changed >= 4
                                            for t in _mp_tracks()))
            rx.assert_clean()
            for name in _MP_TRACKS:
                assert rx.payloads[name] == [
                    first[(name, g, o)] for g, _sg, o in rx.objects[name]]
    finally:
        for cm, _s, _t in pubs:
            await cm.__aexit__(None, None, None)
        handle.close()
        _reset_relay_state()
    warned = [r.getMessage() for r in caplog.records
              if "differs from the one taken" in r.getMessage()]
    assert len(warned) == len(_MP_TRACKS), warned


class _ProduceClocked(PublishedTrack):
    """produce() on the shared clock, one object per group; `gate` holds
    it at a group boundary. end() sends End of Track."""

    def __init__(self, *args, epoch, **kwargs):
        super().__init__(*args, **kwargs)
        self.epoch = epoch
        self.gate = asyncio.Event()
        self.gate.set()
        self.parked = asyncio.Event()

    async def produce(self, out):
        loop = asyncio.get_running_loop()
        last = -1
        while True:
            if not self.gate.is_set():
                self.parked.set()
            await self.gate.wait()
            gid = max(last + 1,
                      int((loop.time() - self.epoch) / _MP_PERIOD) + 1)
            await asyncio.sleep(max(0.0, self.epoch + gid * _MP_PERIOD
                                    - loop.time()))
            await out.write(gid, 0, b"frame", group_start=True,
                            end_of_group=True)
            last = gid


async def _eot_publisher(stack, port, use_quic, draft, epoch, push=False):
    """Both _MP_TRACKS, under PUBLISH_NAMESPACE or, with `push`, each
    PUBLISHed."""
    client = MOQTClient("localhost", port, path="/", use_quic=use_quic,
                        verify_tls=False, supported_drafts=draft)
    s = await stack.enter_async_context(client.connect())
    await s.client_session_init()
    tracks = {n: _ProduceClocked(s, _MP_NS, n, epoch=epoch)
              for n in _MP_TRACKS}
    if push:
        for t in tracks.values():
            await t.publish(announce_namespace=False, publish_track=True)
        return tracks
    for t in tracks.values():
        t.attach()
    await s.publish_namespace(namespace=_MP_NS, wait_response=True)
    return tracks


def _handle_data_late(session, delay):
    """`session` handles data on every stream but control `delay` late."""
    handle = session._on_stream_data
    loop = asyncio.get_running_loop()

    def late(stream_id, data, end_stream):
        if stream_id == session._control_stream_id:
            return handle(stream_id, data, end_stream)
        loop.call_later(delay, handle, stream_id, data, end_stream)
    session._on_stream_data = late


@requires_certs
@pytest.mark.asyncio
@pytest.mark.parametrize("push", [False, True])
@pytest.mark.parametrize("late", [False, True])
@_MP_DRAFTS
@_TRANSPORTS
async def test_no_failover_past_a_forwarded_end_of_track(late, push, draft,
                                                         use_quic):
    # The serving publisher's End of Track ends the track downstream: a
    # standby still producing does not take over, and nothing follows it.
    # With `late`, its PUBLISH_DONE overtakes the End of Track stream;
    # with `push`, both publishers PUBLISH the tracks.
    port = (_BASE_PORT + 190 + 26 * late + 4 * push + 2 * (draft == 22)
            + (not use_quic))
    _reset_relay_state()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    epoch = asyncio.get_running_loop().time()
    counts = {n: 0 for n in _MP_TRACKS}
    ends = {n: [] for n in _MP_TRACKS}
    done = {n: [] for n in _MP_TRACKS}
    malformed = []
    try:
        async with contextlib.AsyncExitStack() as stack:
            # The newest announcer serves a subscribed track, the first
            # PUBLISH a pushed one.
            first = await _eot_publisher(stack, port, use_quic, draft,
                                         epoch, push)
            if push:
                await until_published(_MP_NS, _MP_TRACKS)
            second = await _eot_publisher(stack, port, use_quic, draft,
                                          epoch, push)
            primary, standby = (first, second) if push else (second, first)
            rx = await stack.enter_async_context(MOQTClient(
                "localhost", port, path="/", use_quic=use_quic,
                verify_tls=False, supported_drafts=draft).connect())
            await rx.client_session_init()
            seen_malformed = rx._malformed_track

            def mark(alias, reason, stream_id=None):
                malformed.append((alias, reason))
                return seen_malformed(alias, reason, stream_id)
            rx._malformed_track = mark
            for name in _MP_TRACKS:
                def received(obj, _size, _ts, gid, _sg, n=name):
                    if obj.payload:
                        counts[n] += 1
                    if obj.status == ObjectStatus.END_OF_TRACK:
                        ends[n].append((gid, obj.object_id))
                await SubscribedTrack(
                    rx, _MP_NS, name, on_object=received,
                    on_done=lambda d, n=name: done[n].append(d),
                ).subscribe(timeout=8.0)
            assert await _until(lambda: all(
                t is not None and len(t.standby) == 1 for t in _mp_tracks()))
            assert await _until(lambda: min(counts.values()) >= 4)
            for t in standby.values():
                t.gate.clear()
            await asyncio.wait_for(asyncio.gather(
                *(t.parked.wait() for t in standby.values())), 3)
            # End of Track must land past the standby's last Location, or
            # the relay drops it as a copy.
            assert await _until(lambda: all(
                primary[n]._largest[0] >= standby[n]._largest[0]
                for n in _MP_TRACKS))
            if late:
                _handle_data_late(
                    relay._upstream_session(_mp_tracks()[0]), 0.2)
            for t in primary.values():
                t.end()
            assert await _until(lambda: all(done.values())), (ends, done)
            assert all(t is None for t in _mp_tracks())
            before = dict(counts)
            for t in standby.values():
                t.gate.set()
            await asyncio.sleep(10 * _MP_PERIOD)
            assert counts == before
            assert all(len(e) == 1 for e in ends.values()), ends
            assert all(len(d) == 1 for d in done.values()), done
            assert not malformed, malformed
            for tracks in (primary, standby):
                for t in tracks.values():
                    t.end()
    finally:
        handle.close()
        _reset_relay_state()


def test_end_of_track_fences_standby_objects():
    track = relay._RelayedTrack(((b"relay", b"multi"), b"video"))
    track.attaching = True
    track.upstream = SimpleNamespace(track_alias=1)
    feed = relay._Feed()
    feed.sub = SimpleNamespace(session=SimpleNamespace(), track_alias=2,
                               largest=(6, 0), request_id=None)
    track.standby.append(feed)
    track.merge.multi = True
    end = _Obj(group_id=6, object_id=0)
    end.status = ObjectStatus.END_OF_TRACK
    track.on_object(end, 0, 0, 6, 0)
    track.on_object(_Obj(group_id=7, object_id=0), 8, 0, 7, 0, feed=feed)
    assert track.queue.qsize() == 1
    assert not track.fail_over(track.key)
    assert track.standby == [feed] and track.feed is None
    track.close()


def test_a_late_standby_cannot_repeat_a_datagram():
    track = relay._RelayedTrack(((b"relay", b"multi"), b"audio"))
    track.attaching = True
    msg = ObjectDatagram(track_alias=1, group_id=1, object_id=0,
                         publisher_priority=128, payload=b"x")
    track.on_object(msg, 1, 0, 1, 0)
    track.note_largest((1, 0))
    feed = relay._Feed()
    feed.sub = SimpleNamespace(session=SimpleNamespace(), track_alias=2,
                               largest=(1, 0))
    track.merge.multi = True
    track.on_object(msg, 1, 0, 1, 0, feed=feed)
    assert track._objects_in == 1 and track.merge.copies == 1
    track.close()


def test_one_publishers_datagram_record_keeps_two_groups():
    track = relay._RelayedTrack(((b"relay", b"multi"), b"audio"))
    track.attaching = True
    for gid in range(50):
        track.on_object(ObjectDatagram(
            track_alias=1, group_id=gid, object_id=0,
            publisher_priority=128, payload=b"x"), 1, 0, gid, 0)
    assert track.merge._dgrams == {(48, 0), (49, 0)}
    track.close()


def test_a_standby_datagram_below_the_record_is_a_copy():
    # One publisher's datagram record holds two groups: a standby's
    # datagram below it cannot be told apart and is dropped.
    def dg(gid):
        return ObjectDatagram(track_alias=1, group_id=gid, object_id=0,
                              publisher_priority=128, payload=b"x")
    track = relay._RelayedTrack(((b"relay", b"multi"), b"audio"))
    track.attaching = True
    for gid in range(50):
        track.on_object(dg(gid), 1, 0, gid, 0)
    feed = relay._Feed()
    feed.sub = SimpleNamespace(session=SimpleNamespace(), track_alias=2,
                               largest=None, request_id=None)
    track.standby.append(feed)
    track.merge.multi = True
    for gid in (3, 47, 48, 49):
        track.on_object(dg(gid), 1, 0, gid, 0, feed=feed)
    assert track._objects_in == 50 and track.merge.copies == 4
    track.on_object(dg(50), 1, 0, 50, 0, feed=feed)
    assert track._objects_in == 51
    track.close()


def test_a_closed_track_takes_no_objects():
    track = relay._RelayedTrack(("ns", "t"))
    track.close()
    track.on_object(_Obj(group_id=0, object_id=0), 0, 0, 0, 0)
    assert track.task is None and track.queue.empty()


class _Obj:
    def __init__(self, group_id, object_id):
        self.group_id = group_id
        self.object_id = object_id
        self.payload = b"x" * 8
        self.extensions = None
        self.publisher_priority = 128
        self.status = None
        self.stream_flags = None


@pytest.mark.asyncio
async def test_relay_flags_reach_the_server(monkeypatch):
    monkeypatch.setattr("sys.argv", ["moq_interop_relay"])
    transport = relay.transport_settings(relay.parse_args())
    assert transport == {"congestion_control_algorithm": "bbr",
                         "congestion_control_options": None,
                         "packet_train_mode": False,
                         "max_connections": 4096,
                         "workers": 1,
                         "stream_ring_cap": 1 << 20,
                         "tx_max_inflight_bytes": 512 << 10,
                         "idle_timeout": None,
                         "auth": None}
    server = relay._build_server("localhost", 0, CERT, KEY, True, 18,
                                 **transport)
    assert (server.congestion_control_algorithm, server.max_connections,
            server.workers, server.stream_ring_cap,
            server.tx_max_inflight_bytes) == (
                "bbr", 4096, 1, 1 << 20, 512 << 10)


@requires_certs
@pytest.mark.asyncio
@pytest.mark.parametrize("draft", [18, 22])
@_TRANSPORTS
async def test_datagram_track_is_relayed_as_datagrams(draft, use_quic):
    port = _BASE_PORT + 170 + 2 * (draft == 22) + (not use_quic)
    ns = "relay/dgram"
    mapping = {"dg": ForwardingPreference.DATAGRAM,
               "st": ForwardingPreference.SUBGROUP}
    got = {name: [] for name in mapping}
    _reset_relay_state()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    try:
        async with contextlib.AsyncExitStack() as stack:
            async def _session():
                client = MOQTClient("localhost", port, path="/",
                                    use_quic=use_quic, verify_tls=False,
                                    supported_drafts=draft)
                s = await stack.enter_async_context(client.connect())
                await s.client_session_init()
                assert s._is_wt is (not use_quic)
                return s

            pub = await _session()
            for name, fwd in mapping.items():
                track = PublishedTrack(pub, namespace=ns, trackname=name,
                                       object_size=200, group_size=_GROUP,
                                       rate=200, forwarding=fwd)
                await track.publish(announce_namespace=False,
                                    publish_track=True)
            await until_published(ns, mapping)
            rx = await _session()
            for name in mapping:
                await rx.subscribe(
                    ns, name, forward=1, wait_response=True,
                    on_object=lambda m, *a, n=name: got[n].append(m))
            for _ in range(150):
                if all(len(v) >= 10 for v in got.values()):
                    break
                await asyncio.sleep(0.02)
            assert rx._close_err is None
    finally:
        handle.close()
        _reset_relay_state()
    assert len(got["dg"]) >= 10 and len(got["st"]) >= 10, {
        n: len(v) for n, v in got.items()}
    assert all(isinstance(m, ObjectDatagram) for m in got["dg"])
    assert not any(isinstance(m, ObjectDatagram) for m in got["st"])


class _Holding(PublishedTrack):
    """Writes two objects on one subgroup stream and holds it open."""

    async def generate(self, session, track_alias):
        from aiomoqt.messages import SubgroupHeader
        sid = await session.open_uni_stream()
        hdr = SubgroupHeader(
            track_alias=track_alias, group_id=0, subgroup_id=0,
            publisher_priority=200, extensions_present=True,
            prof=session._profile)
        session.stream_write(sid, hdr.serialize().data)
        for i in range(2):
            buf = hdr.next_object(payload=b"h%d" % i, extensions=None,
                                  object_id=i)
            await session.stream_write_drain(sid, buf.data)
        self._largest = (0, 1)
        await asyncio.Event().wait()


_CANCEL_DRAFTS = (16, 18, 22)


@requires_certs
@pytest.mark.asyncio
@pytest.mark.parametrize("draft", _CANCEL_DRAFTS)
@_TRANSPORTS
async def test_a_cancelled_subscription_has_its_open_streams_reset(
        draft, use_quic):
    # The subscriber leaves without STOP_SENDING its data streams; the
    # relay still resets them, so none stays open until the session ends.
    port = (_BASE_PORT + 200 + 2 * _CANCEL_DRAFTS.index(draft)
            + (not use_quic))
    names = ("video", "audio")
    _reset_relay_state()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    try:
        async with contextlib.AsyncExitStack() as stack:
            async def _session():
                client = MOQTClient("localhost", port, path="/",
                                    use_quic=use_quic, verify_tls=False,
                                    supported_drafts=draft)
                s = await stack.enter_async_context(client.connect())
                await s.client_session_init()
                assert s._is_wt is (not use_quic)
                return s

            pub = await _session()
            for name in names:
                _Holding(pub, "relay/hold", name).attach()
            await pub.publish_namespace(namespace="relay/hold",
                                        wait_response=True)
            await asyncio.sleep(0.1)
            rx = await _session()
            stop = rx.stream_stop_sending
            rx.stream_stop_sending = lambda sid, *a, **k: (
                None if sid in rx._data_streams else stop(sid, *a, **k))
            got = {n: [] for n in names}
            oks = [await rx.subscribe(
                "relay/hold", name, wait_response=True,
                on_object=lambda m, *a, n=name: got[n].append(m))
                for name in names]
            assert await _until(lambda: all(len(v) == 2
                                            for v in got.values())), got
            assert len(rx._data_streams) == 2, rx._data_streams
            for ok in oks:
                rx.unsubscribe(ok.request_id)
            assert await _until(lambda: not rx._data_streams), \
                rx._data_streams
            for name in names:
                track = relay._tracks.get(
                    ((b"relay", b"hold"), name.encode()))
                assert track is None or not track._streams, track._streams
            assert rx._close_err is None
    finally:
        handle.close()
        _reset_relay_state()


@requires_certs
@pytest.mark.asyncio
@_TRANSPORTS
async def test_a_publisher_closing_on_a_held_publish_done_ends_the_track_once(
        use_quic, monkeypatch, caplog):
    # PUBLISH_DONE counts a stream the relay never sees, then the
    # publisher's session closes: the subscriber gets the publisher's
    # status at the close, and the hold's timer goes with the track.
    monkeypatch.setattr(relay, "TERMINAL_GRACE_S", 0.3)
    port = _BASE_PORT + 230 + (not use_quic)
    ns = "relay/held-close"
    _reset_relay_state()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=22)
    handle = await server.serve()
    try:
        async with contextlib.AsyncExitStack() as stack:
            async def connect():
                s = await stack.enter_async_context(MOQTClient(
                    "localhost", port, path="/", use_quic=use_quic,
                    verify_tls=False, supported_drafts=22).connect())
                await s.client_session_init()
                return s
            pub_cm = MOQTClient("localhost", port, path="/",
                                use_quic=use_quic, verify_tls=False,
                                supported_drafts=22).connect()
            pub = await pub_cm.__aenter__()
            await pub.client_session_init()
            track = PublishedTrack(pub, namespace=ns, trackname="video",
                                   object_size=500, group_size=5, rate=50)
            await track.publish(publish_track=True, forward=1)
            await until_published(ns, ["video"])
            rx = await connect()
            done = asyncio.get_running_loop().create_future()
            await rx.subscribe(ns, "video", wait_response=True,
                               on_done=lambda m: done.done()
                               or done.set_result(m))
            await asyncio.sleep(0.2)
            held = relay._tracks[(relay._ns_tuple(ns), b"video")]
            real = PublishedTrack._send_publish_done

            def short(self, session, status_code=0x2, final=True,
                      reason=None, sub=None):
                (sub or self._sub_for(session)).fill_streams += 1
                return real(self, session, SubscribeDoneCode.GOING_AWAY,
                            final, "publisher restarting", sub=sub)
            monkeypatch.setattr(PublishedTrack, "_send_publish_done", short)
            track.end()
            async with asyncio.timeout(2):
                while held._pending_done is None:
                    await asyncio.sleep(0.01)
            caplog.set_level(logging.INFO, logger=relay.logger.name)
            await pub_cm.__aexit__(None, None, None)
            msg = await asyncio.wait_for(done, relay.TERMINAL_GRACE_S)
            assert msg.status_code == SubscribeDoneCode.GOING_AWAY
            assert msg.reason == "publisher restarting"
            assert held._done_timer is None and held._pending_done is None
            await asyncio.sleep(relay.TERMINAL_GRACE_S + 0.2)
            assert "released on grace" not in caplog.text
    finally:
        handle.close()
        _reset_relay_state()
