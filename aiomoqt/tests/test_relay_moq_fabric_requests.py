"""aiomoqt-relay as a moq-fabric node, requests that arrive ahead of or
around the fabric's state (§10.2.6): a SUBSCRIBE before the track's
announcement refused DOES_NOT_EXIST at once without RENDEZVOUS_TIMEOUT,
held with it and served on the announcement (PUBLISH and namespace) or
answered TIMEOUT, and held through the startup window;
a track the fabric announces offered to SUBSCRIBE_TRACKS subscribers,
before and after they subscribe; an empty-named track and another,
each way across the fabric; POST /moq-fabric/peer?op=add refusing a URL
host and a peer already dialed, and remembering one accepted from its
host until that session closes. Two tracks on one session, raw QUIC
and WebTransport."""
import asyncio
import os
import tempfile

import pytest

from aiomoqt.moq_fabric import FabricNode
from aiomoqt.track import PublishedTrack, SubscribedTrack
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.types import MOQTRequestError, RequestErrorCode

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests.test_relay_moq_fabric import (  # noqa: F401
    NAMES, NS, NS_T, _Feeder, _Sink, _Viewer, _complete, _http, _no_dups,
    _pub_node, _relay, _relay_knobs, _until)
from aiomoqt.tests._relay_wait import until_published

pytestmark = requires_certs

_PORT = 34700
_FABRIC_PORT = 34800
_TRANSPORTS = pytest.mark.parametrize("use_quic", [True, False],
                                      ids=["quic", "wt"])


# -- a SUBSCRIBE ahead of the announcement (§10.2.6) ---------------------

_RV_MS = 10_000


async def _refused(session, name, params=None):
    """(error code, seconds to the answer) of a refused SUBSCRIBE."""
    loop = asyncio.get_running_loop()
    sub = SubscribedTrack(session, NS, name)
    sub._quiet = True
    t0 = loop.time()
    with pytest.raises(MOQTRequestError) as e:
        await sub.subscribe(timeout=15.0, parameters=params)
    return e.value.error_code, loop.time() - t0


class _ParamViewer(_Viewer):
    """_Viewer whose SUBSCRIBEs carry `parameters`."""

    async def subscribe(self, name, parameters=None):
        def done(d, n=name):
            self.done[n] = d
        sub = SubscribedTrack(self.session, NS, name,
                              on_object=self._on_object, on_done=done)
        sub._quiet = True
        await sub.subscribe(timeout=15.0, parameters=parameters)
        self.subs[name] = sub
        return sub


async def _held_then_served(fabric, connect, fport, flow, params=None):
    """Two SUBSCRIBEs ahead of the fabric's announcement wait, then are
    served once it announces the tracks (`publish`) or their namespace
    (`announce`)."""
    pub = _pub_node(fport)
    async with pub:
        await _until(lambda: pub.connected() and fabric.node.connected())
        viewer = _ParamViewer(await connect())
        subs = [asyncio.create_task(viewer.subscribe(n, parameters=params))
                for n in NAMES]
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
async def test_without_rendezvous_an_unannounced_track_is_refused_at_once(
        use_quic):
    case = 4 + (not use_quic)
    port, fport = _PORT + case, _FABRIC_PORT + case
    async with _relay(port, use_quic, fabric_port=fport) as (
            fabric, connect):
        pub = _pub_node(fport)
        async with pub:
            await _until(lambda: pub.connected() and fabric.node.connected())
            session = await connect()
            results = await asyncio.gather(
                *(_refused(session, n) for n in NAMES))
        for code, waited in results:
            assert code == RequestErrorCode.DOES_NOT_EXIST
            assert waited < 1.0, waited
        assert (NS_T, b"video") not in relay._tracks


@pytest.mark.asyncio
@pytest.mark.parametrize("flow", ["publish", "announce"])
@_TRANSPORTS
async def test_a_rendezvous_subscribe_is_served_on_the_announcement(
        flow, use_quic):
    case = 2 * (flow == "announce") + (not use_quic)
    port, fport = _PORT + case, _FABRIC_PORT + case
    async with _relay(port, use_quic, fabric_port=fport) as (
            fabric, connect):
        await _held_then_served(fabric, connect, fport, flow,
                                {relay.RENDEZVOUS_TIMEOUT: _RV_MS})


@pytest.mark.asyncio
@_TRANSPORTS
async def test_a_rendezvous_nothing_announces_is_answered_timeout(use_quic):
    case = 16 + (not use_quic)
    port, fport = _PORT + case, _FABRIC_PORT + case
    async with _relay(port, use_quic, fabric_port=fport) as (_f, connect):
        session = await connect()
        params = {relay.RENDEZVOUS_TIMEOUT: 500}
        results = await asyncio.gather(
            *(_refused(session, n, params) for n in NAMES))
        for code, waited in results:
            assert code == RequestErrorCode.TIMEOUT
            assert 0.45 <= waited < 3.0, waited
        assert (NS_T, b"video") not in relay._tracks


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["served", "refused"])
@_TRANSPORTS
async def test_the_startup_hold_waits_for_the_fabric(outcome, use_quic,
                                                    monkeypatch):
    monkeypatch.setattr(relay, "_hold_until", None)
    case = 18 + 2 * (outcome == "refused") + (not use_quic)
    port, fport = _PORT + case, _FABRIC_PORT + case
    async with _relay(port, use_quic, fabric_port=fport) as (
            fabric, connect):
        if outcome == "served":
            relay._begin_startup_hold(5.0)
            await _held_then_served(fabric, connect, fport, "publish")
            return
        relay._begin_startup_hold(0.5)
        session = await connect()
        results = await asyncio.gather(*(_refused(session, n) for n in NAMES))
        for code, waited in results:
            assert code == RequestErrorCode.DOES_NOT_EXIST
            assert waited < 1.0, waited
        await asyncio.sleep(0.1)
        code, waited = await _refused(session, NAMES[0])
        assert code == RequestErrorCode.DOES_NOT_EXIST
        assert waited < 0.3, waited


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


# -- POST /moq-fabric/peer?op=add ----------------------------------------

@pytest.fixture
def short_dir():
    # macOS caps AF_UNIX paths near 104 bytes; pytest's tmp_path is longer.
    with tempfile.TemporaryDirectory(dir="/tmp") as d:
        yield d


@pytest.mark.asyncio
async def test_peer_add_refuses_urls_and_duplicates_and_remembers_accepted(
        short_dir):
    sock = os.path.join(short_dir, "relay.sock")
    server = await asyncio.start_unix_server(relay._on_control, path=sock)
    port, fport, bport = _PORT + 14, _FABRIC_PORT + 14, _FABRIC_PORT + 15
    key = ("127.0.0.1", bport)
    q = f"host=127.0.0.1&port={bport}"

    async def add(query):
        return await _http(sock, "POST", "/moq-fabric/peer?op=add&" + query)

    def b_row():
        return next((r for r in fabric.node.peer_table()
                     if r["port"] == bport), None)

    b = FabricNode(label="b", bind="127.0.0.1", port=bport, cert=CERT,
                   key=KEY)
    try:
        async with b, _relay(port, fabric_port=fport) as (fabric, _c):
            async with _pub_node(fport) as pub:
                await _until(lambda: pub.connected()
                             and fabric.node.connected())
                for url in ("moqt://127.0.0.1", "https://127.0.0.1/"):
                    assert (await add(f"host={url}&port={bport}"))[0] == 400
                # Accepted from that host: remembered, not dialed.
                assert (await add(q + "&metric=170"))[0] == 200
                await asyncio.sleep(0.5)
                assert not b.connected() and key not in fabric.node.peers
                (row,) = fabric.node.peer_table()
                assert row["origin"] == "accepted" and row["metric"] == 170
            # Its accepted session closed: the peer is dialed.
            await _until(lambda: len(b.connected()) == 1)
            await _until(lambda: b_row() and b_row()["status"] == "connected")
            assert b_row()["origin"] == "dialed" and b_row()["metric"] == 170
            # Already dialed: refused, nothing changes.
            status, body = await add(q + "&metric=300")
            assert status == 409 and "duplicate peer" in body["error"]
            assert fabric.node.peers.count(key) == 1
            assert b_row()["metric"] == 170
    finally:
        server.close()
