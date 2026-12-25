"""MSF broadcast loopback: MediaPublisher (catalog + video + audio on
one session) → MediaSubscriber. Covers catalog-first ordering, per-track
demux on the publisher, initRef config resolution, delta updates, and
multi-track survival of per-track SUBSCRIBE_DONE.
"""
import asyncio

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.server import MOQTServer
from aiomoqt.types import MOQTMessageType, MOQTRequestError, RequestErrorCode
from aiomoqt.media import (
    Catalog, CatalogTrack, CatalogTrackPublisher, DeltaOp, InitData,
    LocTrackPublisher, MediaPublisher, MediaSubscriber, StreamMapping,
)

from aiomoqt.tests._certs import CERT, KEY, requires_certs

pytestmark = requires_certs

_BASE_PORT = 14800
_NS = "demo/loopback"
_AVCC = b"\x01\x64\x00\x1f\xff\xe1demo"
_N_VIDEO = 4  # groups: [K p] [K p]
_N_AUDIO = 3


def _catalog():
    return Catalog(
        generatedAt=1_753_000_000_000,
        tracks=[
            CatalogTrack(name="video", packaging="loc", isLive=True,
                         role="video", renderGroup=1, codec="avc1.640028",
                         width=640, height=360, framerate=30,
                         bitrate=1_000_000, initRef="v0"),
            CatalogTrack(name="audio", packaging="loc", isLive=True,
                         role="audio", renderGroup=1, codec="pcm-s16",
                         samplerate=48000, channelConfig="2",
                         bitrate=1_536_000),
        ],
        initDataList=[InitData.from_bytes("v0", _AVCC)],
    )


async def _feed(pub: MediaPublisher):
    video = pub._by_name["video"]
    audio = pub._by_name["audio"]
    for i in range(_N_VIDEO):
        await video.send_frame(b"v-%d" % i, key_frame=(i % 2 == 0),
                               timestamp=i * 33_333)
    for i in range(_N_AUDIO):
        await audio.send_frame(b"a-%d" % i, key_frame=True,
                               timestamp=i * 20_000)
    await video.finish()
    await audio.finish()


def _server(port, catalog, *, delta=None):
    server = MOQTServer(
        host="localhost", port=port, certificate=CERT, private_key=KEY,
        path="/", use_quic=True, supported_drafts=18,
    )
    pubs = {}

    async def _on_subscribe(session, msg):
        pub = pubs.get(id(session))
        if pub is None:
            pub = MediaPublisher(session, _NS, catalog)
            pub.add_track(LocTrackPublisher(session, _NS, "video"))
            pub.add_track(LocTrackPublisher(
                session, _NS, "audio", mapping=StreamMapping.DATAGRAM))
            pubs[id(session)] = pub
            if delta is not None:
                await pub.catalog_track.publish_delta(delta)
            await pub.catalog_track.finish()
            asyncio.ensure_future(_feed(pub))
        await pub._demux_subscribe(session, msg)

    server.register_handler(MOQTMessageType.SUBSCRIBE, _on_subscribe)
    return server


async def _run_subscriber(port, **kwargs):
    frames = {}
    client = MOQTClient("localhost", port, path="/", use_quic=True,
                        verify_tls=False, supported_drafts=18)
    async with client.connect() as session:
        await session.client_session_init()
        sub = MediaSubscriber(
            session, _NS,
            on_frame=lambda name, f, gid, oid:
                frames.setdefault(name, []).append((gid, oid, f)),
            **kwargs)
        await sub.start()
        # The catalog binds by request id; no session-wide handler.
        assert session.on_object_received is None
        for _ in range(200):
            if (len(frames.get("video", [])) >= _N_VIDEO
                    and len(frames.get("audio", [])) >= _N_AUDIO):
                break
            await asyncio.sleep(0.02)
    return sub, frames


@pytest.mark.asyncio
async def test_broadcast_round_trip():
    port = _BASE_PORT + 1
    server = await _server(port, _catalog()).serve()
    try:
        sub, frames = await _run_subscriber(port)
    finally:
        server.close()
    # Catalog described both tracks; both subscribed and delivered.
    assert set(sub.tracks) == {"video", "audio"}
    assert [f.payload for _, _, f in sorted(frames["video"])] == [
        b"v-0", b"v-1", b"v-2", b"v-3"]
    assert [(g, o) for g, o, _ in sorted(frames["video"])] == [
        (0, 0), (0, 1), (1, 0), (1, 1)]
    assert sorted(f.payload for _, _, f in frames["audio"]) == [
        b"a-0", b"a-1", b"a-2"]
    # Video config resolved from the catalog initRef (§5.2.13) — the
    # wire carried none (publisher had no config set).
    assert sub.tracks["video"].config == _AVCC
    assert sub.catalog.find("video").codec == "avc1.640028"


@pytest.mark.asyncio
async def test_demux_routes_d16_update_and_serves_catalog_fetch():
    # REQUEST_UPDATE references the original request via
    # existing_request_id; a joining FETCH of the catalog reaches the
    # catalog track.
    from types import SimpleNamespace
    from aiomoqt.messages import RequestUpdate
    from aiomoqt.context import profile_for

    writes = []

    async def _open_uni():
        return 42

    session = SimpleNamespace(
        fetch_ok=lambda request_id: writes.append(('ok', request_id)),
        open_uni_stream=_open_uni,
        set_stream_priority=lambda sid, band: True,
        stream_write=lambda sid, data, end_stream=False:
            writes.append(('w', sid, bytes(data), end_stream)),
        _profile=profile_for(18),
    )
    pub = MediaPublisher(session, _NS, _catalog())
    pub.catalog_track.request_id = 7
    routed = []

    async def _on_update(s, m):
        routed.append(m.existing_request_id)
    pub.catalog_track._on_request_update = _on_update

    await pub._demux_update(session, RequestUpdate(
        request_id=99, existing_request_id=7,
        parameters={}))
    assert routed == [7]

    # A joining FETCH goes to the track its subscription is on.
    fetched = []

    async def _on_fetch(s, m):
        fetched.append(m.request_id)
    pub.catalog_track._on_fetch = _on_fetch
    pub.catalog_track._sub_for(session).subscribers.add(11)
    await pub._demux_fetch(session, SimpleNamespace(
        track_name=None, joining_request_id=11, request_id=3))
    assert fetched == [3]


@pytest.mark.asyncio
async def test_broadcast_delta_update():
    port = _BASE_PORT + 2
    delta = Catalog.delta([DeltaOp("clone", [CatalogTrack(
        parentName="video", name="video-2", bitrate=500_000)])])
    server = await _server(port, _catalog(), delta=delta).serve()
    seen = []
    try:
        client = MOQTClient("localhost", port, path="/", use_quic=True,
                            verify_tls=False, supported_drafts=18)
        async with client.connect() as session:
            await session.client_session_init()
            sub = MediaSubscriber(
                session, _NS,
                on_catalog=lambda c: seen.append(len(c.tracks)),
                track_filter=lambda t: t.name == "audio")
            await sub.start()
            for _ in range(200):
                if len(seen) >= 2:
                    break
                await asyncio.sleep(0.02)
    finally:
        server.close()
    # Independent catalog (2 tracks) then the applied clone delta (3).
    assert seen[:2] == [2, 3]
    assert sub.catalog.find("video-2").codec == "avc1.640028"
    assert sub.catalog.find("video-2").bitrate == 500_000
    # track_filter honored: only audio was subscribed.
    assert set(sub.tracks) == {"audio"}


# -- catalog track against relay-driven subscription changes ------------

def _recording_session():
    """A session that records what the catalog emitter writes."""
    from types import SimpleNamespace
    from aiomoqt.context import profile_for

    writes = []
    next_sid = iter(range(100, 1000))

    async def _open_uni():
        sid = next(next_sid)
        writes.append(('open', sid))
        return sid

    async def _write_drain(sid, data):
        writes.append(('w', sid, bytes(data), False))

    return SimpleNamespace(
        writes=writes,
        _profile=profile_for(18),
        _close_err=None,
        open_uni_stream=_open_uni,
        set_stream_priority=lambda sid, band: True,
        stream_write=lambda sid, data, end_stream=False:
            writes.append(('w', sid, bytes(data), end_stream)),
        stream_write_drain=_write_drain,
        stream_reset=lambda sid, code: writes.append(('reset', sid, int(code))),
        _send_reply=lambda rid, msg, fin=False: writes.append(('done', rid)),
    )


def _opened(session):
    return [w[1] for w in session.writes if w[0] == 'open']


def _clone(name):
    return Catalog.delta([DeltaOp("clone", [CatalogTrack(
        parentName="video", name=name, bitrate=500_000)])])


async def _settle():
    for _ in range(10):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_catalog_sends_nothing_at_forward_0_and_the_catalog_on_resume():
    session = _recording_session()
    track = CatalogTrackPublisher(session, _NS, _catalog())
    sub = track._sub_for(session)
    await track.generate(session, 5)
    await _settle()
    assert len(_opened(session)) == 1                    # group 0

    track._set_forward(sub, 0)
    await track.publish_catalog(_catalog())              # a refresh while paused
    await track.publish_delta(_clone("video-2"))
    await _settle()
    assert len(_opened(session)) == 1                    # §5.1: no Objects
    assert track.catalog.find("video-2") is not None     # folded in

    track._set_forward(sub, 1)
    await _settle()
    assert len(_opened(session)) == 2                    # one catalog on resume
    assert track._largest == (1, 0)
    assert b'"video-2"' in session.writes[-1][2]


@pytest.mark.asyncio
async def test_catalog_subscription_end_resets_and_the_next_continues_group_ids():
    from aiomoqt.types import StreamResetCode
    session = _recording_session()
    track = CatalogTrackPublisher(session, _NS, _catalog())
    sub = track._sub_for(session)
    sub.generating = True
    sub.subscribers.add(9)
    await track.generate(session, 5)
    await _settle()
    first = _opened(session)[0]

    track._on_request_cancelled(9, sub)                  # the relay ended it
    await _settle()
    assert ('reset', first, int(StreamResetCode.CANCELLED)) in session.writes
    assert not track._serving()

    sub.generating = True
    await track.generate(session, 6)                     # the next SUBSCRIBE
    await _settle()
    assert len(_opened(session)) == 2
    assert track._largest == (1, 0)                      # not a restarted 0


@pytest.mark.asyncio
async def test_catalog_refresh_while_unserved_does_not_queue():
    session = _recording_session()
    track = CatalogTrackPublisher(session, _NS, _catalog())
    for _ in range(50):
        await track.publish_catalog(_catalog())
    assert track._updates.qsize() == 0
    await track.finish()
    await track.publish_catalog(_catalog())
    assert track._updates.qsize() == 1                   # the finish survives


@pytest.mark.asyncio
async def test_catalog_delta_after_a_skipped_update_opens_a_full_group():
    session = _recording_session()
    track = CatalogTrackPublisher(session, _NS, _catalog())
    sub = track._sub_for(session)
    await track.generate(session, 5)
    await _settle()

    track._set_forward(sub, 0)
    await track.publish_delta(_clone("video-2"))         # folded, not sent
    await _settle()
    # Forwarding back before the resume marker is handled: the group still
    # open lacks video-2, so the next delta cannot extend it.
    sub.forward = True
    await track.publish_delta(_clone("video-3"))
    await _settle()
    assert track._largest == (1, 0)
    last = session.writes[-1][2]
    assert b'"video-2"' in last and b'"video-3"' in last


@pytest.mark.asyncio
async def test_locmaf_tracks_subscribe_only_at_a_supported_version(monkeypatch):
    # A track of an unknown locmafVersion, or without one, must not be
    # subscribed; neither is one with no init to rebuild chunks against.
    from types import SimpleNamespace
    from aiomoqt.media import LocmafTrackSubscriber
    from aiomoqt.media.cmaf import CmafChunker
    from aiomoqt.track import SubscribedTrack

    subscribed = []

    async def _subscribe(self, *args, **kwargs):
        subscribed.append(self.trackname)
    monkeypatch.setattr(SubscribedTrack, "subscribe", _subscribe)

    entry = b"\x00\x00\x00\x56avc1" + b"\x00" * 78
    init = CmafChunker(SimpleNamespace(
        timescale=90000, width=64, height=64,
        sample_entry_bytes=entry)).init_segment()
    tracks = [CatalogTrack(name=name, packaging="locmaf", isLive=True,
                           locmafVersion=version, initRef=ref)
              for name, version, ref in (("v02", "0.2", "i"),
                                         ("vnone", None, "i"),
                                         ("noinit", "0.3", None),
                                         ("v03", "0.3", "i"))]
    seen = []
    sub = MediaSubscriber(SimpleNamespace(), _NS,
                          track_filter=lambda t: seen.append(t.name) or True)
    sub.catalog = Catalog(tracks=tracks,
                          initDataList=[InitData.from_bytes("i", init)])
    await sub._subscribe_media()
    assert subscribed == ["v03"] and seen == ["v03"]
    assert isinstance(sub.tracks["v03"], LocmafTrackSubscriber)


_NS_DRAFTS = (16, 18, 22)


@pytest.mark.asyncio
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
@pytest.mark.parametrize("draft", _NS_DRAFTS)
async def test_subscribe_before_namespace_ok_reaches_every_track(draft, use_quic):
    # The peer subscribes to two tracks from its PUBLISH_NAMESPACE handler
    # and acks only after both replies: the demux must already serve them.
    port = (_BASE_PORT + 3 + 2 * _NS_DRAFTS.index(draft)
            + (0 if use_quic else 1))
    replies, catalog_objects = {}, []

    async def _on_namespace(session, msg):
        for name in ("catalog", "video"):
            try:
                replies[name] = await session.subscribe(
                    msg.namespace, name, forward=1, wait_response=True,
                    on_object=(lambda obj, *_: catalog_objects.append(obj))
                    if name == "catalog" else None)
            except MOQTRequestError as err:
                replies[name] = err
        session.publish_namespace_ok(msg)

    server = MOQTServer(host="localhost", port=port, certificate=CERT,
                        private_key=KEY, path="/", use_quic=use_quic,
                        supported_drafts=draft)
    server.register_handler(MOQTMessageType.PUBLISH_NAMESPACE, _on_namespace)
    quic_server = await server.serve()
    client = MOQTClient("localhost", port, path="/", use_quic=use_quic,
                        verify_tls=False, supported_drafts=draft)
    try:
        async with client.connect() as session:
            await session.client_session_init()
            pub = MediaPublisher(session, _NS, _catalog())
            pub.add_track(LocTrackPublisher(session, _NS, "video"))
            await asyncio.wait_for(
                pub.start(announce_namespace=True, publish_track=False), 5.0)
            for _ in range(100):
                if catalog_objects:
                    break
                await asyncio.sleep(0.02)
            demand = {name: t.demand[0] for name, t in pub._by_name.items()}
    finally:
        quic_server.close()
    refused = {name: r.error_code for name, r in replies.items()
               if isinstance(r, MOQTRequestError)}
    assert set(replies) == {"catalog", "video"} and not refused, refused
    assert catalog_objects, "no catalog object delivered"
    # The ack must not set a subscribed track back to ANNOUNCED.
    assert demand == {"catalog": 1, "video": 1}, demand


_OTHER_NS_DRAFTS = (16, 18, 20, 22)


@pytest.mark.asyncio
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
@pytest.mark.parametrize("draft", _OTHER_NS_DRAFTS)
async def test_requests_under_a_longer_namespace_are_refused(draft, use_quic):
    # A relay routes SUBSCRIBE and FETCH for <ns>/restart to the announcer
    # of <ns> by prefix match: the broadcast refuses them, and its own
    # video keeps flowing.
    port = (_BASE_PORT + 20 + 2 * _OTHER_NS_DRAFTS.index(draft)
            + (0 if use_quic else 1))
    other = f"{_NS}/restart"
    seen, refused, done = [], {}, asyncio.Event()

    async def _probe(session, ns):
        await session.subscribe(ns, "catalog", forward=1, wait_response=True)
        await session.subscribe(ns, "video", forward=1, wait_response=True,
                                on_object=lambda obj, *_: seen.append(obj))
        for _ in range(100):
            if seen:
                break
            await asyncio.sleep(0.02)
        refused["before"] = len(seen)
        for kind, request in (
                ("subscribe", lambda: session.subscribe(
                    other, "video", forward=1, wait_response=True)),
                ("fetch", lambda: session.fetch(
                    other, "video", start_group=0, start_object=0,
                    end_group=1, wait_response=True))):
            try:
                await request()
                refused[kind] = None
            except MOQTRequestError as err:
                refused[kind] = err.error_code
        mark = len(seen)
        for _ in range(100):
            if len(seen) > mark:
                break
            await asyncio.sleep(0.02)
        refused["after"] = len(seen) - mark
        done.set()

    async def _on_namespace(session, msg):
        session.publish_namespace_ok(msg)
        asyncio.ensure_future(_probe(session, msg.namespace))

    server = MOQTServer(host="localhost", port=port, certificate=CERT,
                        private_key=KEY, path="/", use_quic=use_quic,
                        supported_drafts=draft)
    server.register_handler(MOQTMessageType.PUBLISH_NAMESPACE, _on_namespace)
    quic_server = await server.serve()
    client = MOQTClient("localhost", port, path="/", use_quic=use_quic,
                        verify_tls=False, supported_drafts=draft)
    try:
        async with client.connect() as session:
            await session.client_session_init()
            pub = MediaPublisher(session, _NS, _catalog())
            video = pub.add_track(LocTrackPublisher(session, _NS, "video"))
            await asyncio.wait_for(
                pub.start(announce_namespace=True, publish_track=False), 5.0)
            for i in range(300):
                if done.is_set():
                    break
                await video.send_frame(b"v-%d" % i, key_frame=(i % 30 == 0),
                                       timestamp=i * 33_333)
                await asyncio.sleep(0.01)
    finally:
        quic_server.close()
    assert refused.get("before"), "no video object before the probes"
    assert refused.get("subscribe") == RequestErrorCode.DOES_NOT_EXIST, refused
    assert refused.get("fetch") == RequestErrorCode.DOES_NOT_EXIST, refused
    assert refused.get("after"), f"video stopped after the probes: {refused}"


@pytest.mark.asyncio
async def test_catalog_largest_follows_the_first_group_before_any_is_sent():
    session = _recording_session()
    track = CatalogTrackPublisher(session, _NS, _catalog())
    first = 1_700_000_000_000
    track.next_group = first
    assert track._largest == (first, 0)
    await track.generate(session, 5)
    await _settle()
    assert track._largest == (first, 0)
    track.next_group = first + 10                        # sent: Largest stays
    assert track._largest == (first, 0)
