"""aiomoqt-relay as a moq-fabric node, requests that arrive ahead of or
around the fabric's state: a SUBSCRIBE before the track's announcement
(PUBLISH and namespace) held, then served or refused DOES_NOT_EXIST;
a track the fabric announces offered to SUBSCRIBE_TRACKS subscribers,
before and after they subscribe; an empty-named track and another,
each way across the fabric. Two tracks on one session, raw QUIC and
WebTransport."""
import asyncio

import pytest

from aiomoqt.track import PublishedTrack, SubscribedTrack
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.types import MOQTRequestError, RequestErrorCode

from aiomoqt.tests._certs import requires_certs
from aiomoqt.tests.test_relay_moq_fabric import (  # noqa: F401
    NAMES, NS, NS_T, _Feeder, _Sink, _Viewer, _complete, _no_dups, _pub_node,
    _relay, _relay_knobs, _until)
from aiomoqt.tests._relay_wait import until_published

pytestmark = requires_certs

_PORT = 34700
_FABRIC_PORT = 34800
_TRANSPORTS = pytest.mark.parametrize("use_quic", [True, False],
                                      ids=["quic", "wt"])


# -- a SUBSCRIBE ahead of the announcement -------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("flow", ["publish", "announce"])
@_TRANSPORTS
async def test_a_subscribe_before_the_announcement_is_held(flow, use_quic,
                                                           monkeypatch):
    monkeypatch.setattr(relay, "_hold_s", 3.0)
    case = 2 * (flow == "announce") + (not use_quic)
    port, fport = _PORT + case, _FABRIC_PORT + case
    async with _relay(port, use_quic, fabric_port=fport) as (
            fabric, connect):
        pub = _pub_node(fport)
        async with pub:
            await _until(lambda: pub.connected() and fabric.node.connected())
            viewer = _Viewer(await connect())
            subs = [asyncio.create_task(viewer.subscribe(n)) for n in NAMES]
            await asyncio.sleep(0.5)
            assert not any(t.done() for t in subs)
            if flow == "announce":
                pub.announce(NS)
            tracks = {n: pub.publish(NS, n, announce=flow == "publish")
                      for n in NAMES}
            await asyncio.gather(*subs)
            feeder = _Feeder(tracks)
            await _until(lambda: all(t.subscribed for t in tracks.values()))
            g0 = feeder.groups
            await _until(lambda: feeder.groups >= g0 + 4)
            await feeder.stop()
            await asyncio.sleep(0.2)
            for n in NAMES:
                _complete(viewer.got[n])


@pytest.mark.asyncio
@_TRANSPORTS
async def test_a_subscribe_nothing_announces_is_refused_after_the_hold(
        use_quic, monkeypatch):
    monkeypatch.setattr(relay, "_hold_s", 0.5)
    case = 4 + (not use_quic)
    port, fport = _PORT + case, _FABRIC_PORT + case
    async with _relay(port, use_quic, fabric_port=fport) as (_f, connect):
        session = await connect()
        loop = asyncio.get_running_loop()

        async def refused(name):
            sub = SubscribedTrack(session, NS, name)
            sub._quiet = True
            t0 = loop.time()
            with pytest.raises(MOQTRequestError) as e:
                await sub.subscribe(timeout=5.0)
            return e.value.error_code, loop.time() - t0

        for code, waited in await asyncio.gather(*map(refused, NAMES)):
            assert code == RequestErrorCode.DOES_NOT_EXIST
            assert 0.4 <= waited < 3.0
        assert (NS_T, b"video") not in relay._tracks


# -- fabric PUBLISHes offered to SUBSCRIBE_TRACKS -------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["before", "after"])
@_TRANSPORTS
async def test_fabric_tracks_are_offered_to_subscribe_tracks(order,
                                                             use_quic):
    case = 6 + 2 * (order == "after") + (not use_quic)
    port, fport = _PORT + case, _FABRIC_PORT + case
    async with _relay(port, use_quic, fabric_port=fport) as (
            fabric, connect):
        pub = _pub_node(fport)
        async with pub:
            await _until(lambda: pub.connected() and fabric.node.connected())
            session = await connect()
            viewer = _Viewer(session)
            tracks = {}

            def publish():
                tracks.update({n: pub.publish(NS, n) for n in NAMES})

            if order == "after":
                publish()
                await _until(lambda: all(fabric.covers(NS_T, n.encode())
                                         for n in NAMES))
            await session.subscribe_tracks(namespace=NS, wait_response=True)
            if order == "before":
                publish()
            offered = set()
            for _ in NAMES:
                offer = await session.await_publish(timeout=5.0)
                assert tuple(offer.track_namespace) == NS_T
                offered.add(offer.track_name)
                session._track_aliases[offer.track_alias] = offer.request_id
                session.register_object_handler(offer.track_alias,
                                                viewer._on_object)
                session.publish_ok(offer, forward=1)
            assert offered == {n.encode() for n in NAMES}
            feeder = _Feeder(tracks)
            await _until(lambda: all(t.subscribed for t in tracks.values()))
            g0 = feeder.groups
            await _until(lambda: feeder.groups >= g0 + 4)
            await feeder.stop()
            await asyncio.sleep(0.2)
            for n in NAMES:
                _complete(viewer.got[n])
                assert relay._fabric_fed(relay._tracks[(NS_T, n.encode())])


# -- empty track names ---------------------------------------------------

_EMPTY = ("", "video")


@pytest.mark.asyncio
@_TRANSPORTS
async def test_an_empty_named_fabric_track_reaches_moqt_subscribers(
        use_quic):
    case = 10 + (not use_quic)
    port, fport = _PORT + case, _FABRIC_PORT + case
    async with _relay(port, use_quic, fabric_port=fport) as (
            fabric, connect):
        pub = _pub_node(fport)
        async with pub:
            await _until(lambda: pub.connected() and fabric.node.connected())
            tracks = {n: pub.publish(NS, n) for n in _EMPTY}
            await _until(lambda: all(fabric.covers(NS_T, n.encode())
                                     for n in _EMPTY))
            feeder = _Feeder(tracks)
            viewer = _Viewer(await connect(), names=_EMPTY)
            for n in _EMPTY:
                await viewer.subscribe(n)
            await _until(lambda: all(t.subscribed for t in tracks.values()))
            g0 = feeder.groups
            await _until(lambda: feeder.groups >= g0 + 4)
            await feeder.stop()
            await asyncio.sleep(0.2)
            for n in _EMPTY:
                _complete(viewer.got[n])


@pytest.mark.asyncio
@_TRANSPORTS
async def test_an_empty_named_local_track_reaches_a_fabric_subscriber(
        use_quic):
    case = 12 + (not use_quic)
    port, fport = _PORT + case, _FABRIC_PORT + case
    async with _relay(port, use_quic, fabric_port=fport) as (
            fabric, connect):
        pub = await connect()
        for n in _EMPTY:
            t = PublishedTrack(pub, namespace=NS, trackname=n,
                               object_size=300, group_size=5, rate=200)
            await t.publish(announce_namespace=False, publish_track=True)
        await until_published(NS, _EMPTY)
        rx = _pub_node(fport)
        async with rx:
            await _until(lambda: len(rx.remote_announces()) == 2)
            assert not any(a.is_namespace for a in rx.remote_announces())
            sinks = {n: _Sink() for n in _EMPTY}
            for n in _EMPTY:
                rx.pull(NS, n, sinks[n])
            await _until(lambda: all(len(s.got) > 20 for s in sinks.values()))
            for n in _EMPTY:
                _no_dups(sinks[n].got)
                assert fabric.egress[(NS_T, n.encode())].hops
