"""Normal subscriber churn must not end a publisher.

A viewer leaving is the end of that subscription, not of the track or
the session: production idles when the last subscriber goes and resumes
when the next arrives, on every draft, and a publisher-only session
stays up throughout.
"""
import asyncio
import time
from collections import OrderedDict
from types import SimpleNamespace

import pytest

from aiomoqt.context import profile_for
from aiomoqt.messages.subscribe import SubscribeDone, Unsubscribe
from aiomoqt.protocol import _DataStreamState, _MOQTSessionMixin
from aiomoqt.track import PublishedTrack
from aiomoqt.types import ForwardingPreference


def _session(draft=18):
    s = object.__new__(_MOQTSessionMixin)
    s._peer_requests = {}
    s.negotiated_draft = draft
    s._profile = profile_for(draft)
    s._subscriptions = {}
    s._track_aliases = {}
    s._published_aliases = {}
    s._object_handlers = {}
    s._pending_requests = {}
    s._request_cancel_handlers = {}
    s._publish_done_handlers = {}
    s._published_tracks = {}
    s._requests = {}
    s._subgroup_stream_by_key = {}
    s._data_streams = {}
    s._control_chains = {}
    s._uni_peek_stash = {}
    s._stream_torn_down = {}
    s._stream_torn_down_last_sweep = time.monotonic()
    s._stream_torn_down_evict_after = 30.0
    s._stream_end_handlers = {}
    s._early_stream_ends = OrderedDict()
    s._reset_early_objects()
    s._early_objects_dropped = 0
    s._fetch_done_futures = {}
    s._fetch_stream_by_request = {}
    s._group_bound = {}
    s._track_bound = {}
    s._malformed_aliases = set()
    s.closed = []
    s._close_session = lambda code=0, reason="": s.closed.append(reason)
    s.stream_stop_sending = lambda sid, code, **_kw: None
    s.stream_reset = lambda sid, code, **_kw: None
    return s


def _done(request_id):
    return SubscribeDone(request_id=request_id, status_code=0x2,
                         stream_count=0, reason="track ended")


@pytest.mark.asyncio
async def test_publisher_session_survives_a_publish_done():
    # A publisher never subscribed to anything, so its audience leaving
    # is not its own end of life.
    s = _session()
    await s._handle_subscribe_done(_done(4))
    assert s.closed == []


@pytest.mark.asyncio
async def test_last_subscription_ending_does_not_close_the_session():
    # PUBLISH_DONE is terminal for one subscription, not for the
    # connection: nothing in the spec closes a session on it. Owners
    # learn of it through register_publish_done_handler().
    s = _session()
    s._subscriptions = {2: ["sub"], 4: ["sub"]}
    await s._handle_subscribe_done(_done(2))
    await s._handle_subscribe_done(_done(4))
    assert s.closed == []
    assert s._subscriptions == {}


def _finished_track(s):
    """Alias 3 for subscription 2, with one subgroup stream still open."""
    s._loop = asyncio.get_running_loop()
    s.PUBLISH_DONE_GRACE_S = 0.01
    s._subscriptions = {2: ["sub"]}
    s._track_aliases = {3: 2}
    s._object_handlers = {3: lambda *a: None}
    s._subgroup_stream_by_key = {(3, 0, 0): 11}
    s.stopped = []
    s.stream_stop_sending = lambda sid, code: s.stopped.append(sid)


@pytest.mark.asyncio
async def test_publish_done_keeps_receiving_until_the_grace_ends():
    # §10.11: objects can still arrive after PUBLISH_DONE.
    s = _session()
    _finished_track(s)
    await s._handle_subscribe_done(_done(2))
    assert 3 in s._object_handlers and s.stopped == []
    await asyncio.sleep(0.05)
    assert 3 not in s._object_handlers and s.stopped == [11]


@pytest.mark.asyncio
async def test_grace_release_leaves_an_alias_a_newer_subscription_took():
    s = _session()
    _finished_track(s)
    await s._handle_subscribe_done(_done(2))
    s._track_aliases[3] = 4
    await asyncio.sleep(0.05)
    assert 3 in s._object_handlers and s.stopped == []


@pytest.mark.asyncio
async def test_publish_done_handler_fires_once():
    s = _session()
    s._subscriptions = {2: ["sub"]}
    seen = []
    s.register_publish_done_handler(2, lambda msg: seen.append(msg.status_code))
    await s._handle_subscribe_done(_done(2))
    assert seen == [0x2]
    await s._handle_subscribe_done(_done(2))
    assert len(seen) == 1




@pytest.mark.asyncio
@pytest.mark.parametrize("draft", [16])
async def test_unsubscribe_reaches_the_owner_before_d18(draft):
    # d18 cancels by terminating the request stream; earlier drafts send
    # UNSUBSCRIBE. Both must reach the track.
    s = _session(draft)
    cancelled = []
    s.register_request_cancel_handler(7, cancelled.append)
    await s._handle_unsubscribe(Unsubscribe(request_id=7))
    assert cancelled == [7]


@pytest.mark.asyncio
async def test_unsubscribe_leaves_a_received_track_with_the_same_alias():
    # Both ends number aliases from 0, so a session that publishes and
    # subscribes holds alias 0 twice. The peer leaving the track we
    # publish must not touch the track we receive under that number.
    s = _session(16)
    s._next_track_alias = 0
    s._send_reply = lambda rid, msg, fin=False: None
    resets = []
    s.stream_reset = lambda sid, code, **_kw: resets.append(sid)

    def on_object(*a, **k):
        pass
    s._track_aliases[0] = 2
    s.register_object_handler(0, on_object)
    s._subgroup_stream_by_key[(0, 5, 0)] = 11

    ok = s.subscribe_ok(request_msg=SimpleNamespace(request_id=7))
    assert ok.track_alias == 0
    await s._handle_unsubscribe(Unsubscribe(request_id=7))

    assert s._published_aliases == {}
    assert s._track_aliases == {0: 2}
    assert s._object_handlers == {0: on_object}
    assert s._subgroup_stream_by_key == {(0, 5, 0): 11}
    assert resets == []


def _track(session, subgroups=2):
    t = PublishedTrack(session, "ns", trackname="t", object_size=64,
                       group_size=4, rate=0.0,
                       forwarding=ForwardingPreference.SUBGROUP)
    t._quiet = True
    t.num_subgroups = subgroups
    t.track_alias = 1
    spawned = []
    t._spawn_producers = lambda *a: spawned.append(a)
    t._pad = b"pad"
    t._generating = True
    return t, spawned


@pytest.mark.asyncio
async def test_one_subscriber_leaving_does_not_stop_the_others():
    s = _session()
    t, spawned = _track(s)
    t._subscribers = {2, 4}
    t._on_request_cancelled(2)
    assert t._generating is True and t._done is False


@pytest.mark.asyncio
async def test_the_last_subscriber_idles_the_track_and_the_next_restarts_it():
    s = _session()
    t, spawned = _track(s)
    t._subscribers = {2}
    t._on_request_cancelled(2)
    assert t._generating is False        # idle
    assert t._done is False              # but not retired
    await t._start_generating(s, "SUBSCRIBE")
    assert spawned == [(s, 1, b"pad")]   # restarted under the live alias
    assert t._generating is True


@pytest.mark.asyncio
async def test_our_own_publish_done_still_retires_the_track():
    # The guard that keeps us from publishing after our own PUBLISH_DONE
    # must survive the churn handling.
    s = _session()
    t, spawned = _track(s)
    t._subscribe_request_id = 2
    t.request_id = 2
    s.subscribe_done = lambda **kw: None
    s._send_reply = lambda rid, msg, fin=False: None
    t._send_publish_done(s)
    assert t._done is True
    await t._start_generating(s, "SUBSCRIBE")
    assert spawned == []                 # refused


_PORT = 14812


def _churn_server(port, tracks):
    from aiomoqt.server import MOQTServer
    from aiomoqt.types import MOQTMessageType
    from aiomoqt.tests._certs import CERT, KEY

    server = MOQTServer(host="localhost", port=port, certificate=CERT,
                        private_key=KEY, path="/", use_quic=True,
                        supported_drafts=18)

    async def _on_subscribe(session, msg):
        # One track instance across successive subscribes, as the media
        # broadcast path does.
        track = tracks.get("t")
        if track is None:
            track = PublishedTrack(
                session, "churn/ns", trackname="t", object_size=64,
                group_size=4, rate=200.0,
                forwarding=ForwardingPreference.SUBGROUP)
            track._quiet = True
            tracks["t"] = track
        await track._on_subscribe(session, msg)

    server.register_handler(MOQTMessageType.SUBSCRIBE, _on_subscribe)
    return server


async def _collect(session, want, timeout=6.0):
    got = []
    done = asyncio.Event()

    def _on_object(msg, size, ts, gid, sgid):
        got.append((gid, msg.object_id))
        if len(got) >= want:
            done.set()

    session.on_object_received = _on_object
    sub = await session.subscribe("churn/ns", "t", wait_response=True)
    try:
        await asyncio.wait_for(done.wait(), timeout)
    except asyncio.TimeoutError:
        pass
    return sub, got


@pytest.mark.asyncio
async def test_a_returning_subscriber_gets_objects_again():
    from aiomoqt.client import MOQTClient
    from aiomoqt.tests._certs import CERT, KEY
    import os
    if not (os.path.exists(CERT) and os.path.exists(KEY)):
        pytest.skip("TLS certs not found in certs/")

    tracks = {}
    server = await _churn_server(_PORT, tracks).serve()
    try:
        client = MOQTClient("localhost", _PORT, path="/", use_quic=True,
                            verify_tls=False, supported_drafts=18)
        async with client.connect() as session:
            await session.client_session_init()

            first_sub, first = await _collect(session, 4)
            assert len(first) >= 4, "no objects on the first subscribe"

            # The viewer leaves: d18 cancels by resetting the request
            # stream. The publisher should idle, not retire the track.
            session.unsubscribe(first_sub.request_id)
            await asyncio.sleep(0.4)
            track = tracks["t"]
            assert track._generating is False
            assert track._done is False
            assert session._close_err is None

            # A new viewer arrives on the same publisher.
            _second_sub, second = await _collect(session, 4)
            assert len(second) >= 4, "publisher stayed silent for the " \
                                     "second subscriber"
            assert track._generating is True
            assert session._close_err is None
    finally:
        server.close()


def _end_stream(s, sid, alias, group_id=0, subgroup_id=0):
    s._data_streams[sid] = _DataStreamState(
        chain=None, key=("subgroup", (alias, group_id, subgroup_id)))
    s._cleanup_stream(sid)


def test_a_stream_that_ends_before_its_handler_is_reported_on_registration():
    # A one-object stream can FIN before the subscriber registers.
    s = _session()
    _end_stream(s, 3, alias=7, group_id=0, subgroup_id=0)
    got = []
    s.register_stream_end_handler(7, lambda g, sg, clean, reset_code:
                                  got.append((g, sg, clean)))
    assert got == [(0, 0, True)]
    s.register_stream_end_handler(7, lambda *a, **kw: got.append(a))
    assert got == [(0, 0, True)]          # reported once


def test_an_early_stream_end_past_the_hold_is_dropped():
    s = _session()
    s.EARLY_STREAM_END_HOLD_S = 0.0
    _end_stream(s, 3, alias=7)
    got = []
    s.register_stream_end_handler(7, lambda *a, **kw: got.append(a))
    assert got == []


def test_early_stream_ends_are_bounded():
    s = _session()
    s.EARLY_STREAM_END_MAX = 2
    for sid, alias in ((3, 1), (7, 2), (11, 3)):
        _end_stream(s, sid, alias=alias)
    assert list(s._early_stream_ends) == [2, 3]
