"""aiomoqt-relay as a moq-fabric node: fabric tracks to the relay's MoQT
subscribers at d18, d20 and d22 over raw QUIC and WebTransport, two
tracks on one session, with their publisher's subgroup header flags; local publishers (PUBLISH and namespace-only) to a
fabric subscriber; a fabric track in one encoding to a subscriber on
another draft, a local publisher's draft announced and framed, a
namespace and its empty-named track both announced; the fabric subscribe withdrawn at --pause-after and
re-advertised; a fabric withdraw ending the track downstream; a track its
node ended, alone or beside another publisher of it; a dropped
peer redialed; a stuck fabric hop not stalling local viewers; transit
to a far node beside the relay's own viewers, each leaving without loss
to the other; a relay track moving between two next hops mid-group
without loss; a track's streams to a peer ended when its subscriber there
leaves; announces and subscribes of another scope left alone; a
--fabric-local namespace no peer's announce routes; a stop that sends no transit withdraws; a peer restarted
through the control socket, dialed and accepted; GET /moq-fabric and
POST /moq-fabric/peer. Every case counts
objects and duplicates."""
import asyncio
import contextlib
import json
import os
import tempfile
import time

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.messages import ObjectStatus, RequestOk, SubscribeDoneCode
from aiomoqt.messages.data import FetchObject, SubgroupHeader
from aiomoqt.moq_fabric import FabricHop, FabricNode, edge
from aiomoqt.moq_fabric.peering import PeerSessions
from aiomoqt.moq_fabric.inner import (TRACK_END_GROUP, SubgroupWriter,
                                   encoding_profile, inner_alias)
from aiomoqt.moq_fabric.wire import DataHeader, DataType
from aiomoqt.tools import moq_interop_client as client
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.track import (PublishedTrack, SubscribedTrack,
                           _largest_object_param)
from aiomoqt.types import MOQTMessageType, MOQTRequestError, RequestErrorCode

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._relay_wait import until_published

pytestmark = requires_certs

_PORT = 34100
_FABRIC_PORT = 34400
NS = "fab/live"
NS_T = (b"fab", b"live")
NAMES = ("video", "audio")
TIMEOUT = 10.0
_TRANSPORTS = pytest.mark.parametrize("use_quic", [True, False],
                                      ids=["quic", "wt"])


def _reset():
    relay._announced.clear()
    relay._announce_requests.clear()
    relay._tracks.clear()
    relay._establishing.clear()
    relay._track_subs.clear()
    relay._catalogs.clear()


async def _until(cond, timeout=TIMEOUT):
    async with asyncio.timeout(timeout):
        while not cond():
            await asyncio.sleep(0.01)


@pytest.fixture(autouse=True)
def _relay_knobs(monkeypatch):
    monkeypatch.setattr(relay, "_pause_after", relay.PAUSE_AFTER_S)
    monkeypatch.setattr(relay, "_max_queue_age_s", relay.MAX_QUEUE_AGE_MS / 1000)
    monkeypatch.setattr(relay, "FABRIC_WITHDRAW_GRACE_S", 2.0)
    yield
    assert relay._fabric is None


@contextlib.asynccontextmanager
async def _relay(port, use_quic=True, draft=18, *, fabric_port=0,
                 peers=()):
    """An in-process relay with its fabric node; yields (fabric,
    connect), connect(draft) opening a MoQT session to the relay, by
    default on the relay's drafts."""
    _reset()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    try:
        fabric = await relay._start_fabric(
            peers=peers, port=fabric_port, bind="127.0.0.1", cert=CERT,
            key=KEY, redial_interval=0.2)
        async with contextlib.AsyncExitStack() as stack:
            async def connect(client_draft=None):
                client = MOQTClient("localhost", port, path="/",
                                    use_quic=use_quic, verify_tls=False,
                                    supported_drafts=client_draft or draft)
                s = await stack.enter_async_context(client.connect())
                await s.client_session_init()
                return s
            try:
                yield fabric, connect
            finally:
                await relay._stop_fabric()
    finally:
        handle.close()
        _reset()


def _payload(name, g, o) -> bytes:
    return f"{name}:{g}:{o}".encode().ljust(200, b".")


class _Feeder:
    """Writes groups of `per` objects to fabric tracks until stopped."""

    def __init__(self, tracks, per=5, period=0.004):
        self.tracks = tracks
        self.groups = 0
        self.at = None    # (group, object) written last
        self.task = asyncio.create_task(self._run(per, period))

    async def _run(self, per, period):
        g = 0
        while True:
            for o in range(per):
                for name, t in self.tracks.items():
                    await t.write(g, 0, o, _payload(name, g, o))
                self.at = (g, o)
                await asyncio.sleep(period)
            for t in self.tracks.values():
                await t.end_subgroup(g, 0, end_of_group=per)
            g += 1
            self.groups = g

    async def stop(self):
        self.task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self.task


class _Viewer:
    """MoQT subscriptions to fabric tracks on one session: objects per
    track as (group, object), parsed from the payload."""

    def __init__(self, session, names=NAMES):
        self.session = session
        self.got = {n: [] for n in names}
        self.done = {n: None for n in names}
        self.subs = {}

    def _on_object(self, msg, *_a):
        payload = bytes(msg.payload or b"")
        if not payload:
            return
        name, g, o = payload.rstrip(b".").decode().split(":")
        self.got[name].append((int(g), int(o)))

    async def subscribe(self, name):
        def done(d, n=name):
            self.done[n] = d
        sub = SubscribedTrack(self.session, NS, name,
                              on_object=self._on_object, on_done=done)
        sub._quiet = True
        await sub.subscribe(timeout=5.0)
        self.subs[name] = sub
        return sub


def _complete(got, per=5):
    """Non-zero, no duplicates, nothing missing from the first object."""
    assert got, "no objects"
    assert len(got) == len(set(got)), "duplicates"
    first, last = min(got), max(got)
    want = {(g, o) for g in range(first[0], last[0] + 1)
            for o in range(per) if first <= (g, o) <= last}
    missing = sorted(want - set(got))
    assert not missing, f"missing {missing[:10]} of {len(want)}"


class _Sink:
    """A fabric pull: (group, object) of each normal object."""

    def __init__(self):
        self.got = []

    def on_object(self, where, obj):
        if obj.status == ObjectStatus.NORMAL:
            self.got.append((obj.group_id, obj.object_id))

    def on_stream_end(self, session_id, stream_id, how):
        pass


def _no_dups(got):
    assert got, "no objects"
    assert len(got) == len(set(got)), "duplicates"


def _pub_node(fabric_port):
    return FabricNode(label="pub", peers=[("127.0.0.1", fabric_port)],
                      redial_interval=0.2)


# -- fabric publisher -> relay -> MoQT subscribers -----------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("draft", [18, 20, 22])
@_TRANSPORTS
async def test_moq_fabric_tracks_reach_moqt_subscribers(draft, use_quic):
    case = [18, 20, 22].index(draft) * 2 + (not use_quic)
    port, fport = _PORT + case, _FABRIC_PORT + case
    async with _relay(port, use_quic, draft, fabric_port=fport) as (
            fabric, connect):
        pub = _pub_node(fport)
        async with pub:
            await _until(lambda: pub.connected() and fabric.node.connected())
            tracks = {n: pub.publish(NS, n) for n in NAMES}
            await _until(lambda: all(fabric.covers(NS_T, n.encode())
                                     for n in NAMES))
            feeder = _Feeder(tracks)
            viewer = _Viewer(await connect())
            for n in NAMES:
                await viewer.subscribe(n)
            await _until(lambda: all(t.subscribed for t in tracks.values()))
            g0 = feeder.groups
            await _until(lambda: feeder.groups >= g0 + 6)
            await feeder.stop()
            await asyncio.sleep(0.2)
            for n in NAMES:
                _complete(viewer.got[n])
                track = relay._tracks[(NS_T, n.encode())]
                assert relay._fabric_fed(track) and track.merge.multi
            assert relay._fabric_fed(relay._tracks[(NS_T, b"video")])


class _Subgroup:
    """One open subgroup of a fabric track, with the header flags given."""

    def __init__(self, track, group_id, end_of_group):
        prof = encoding_profile(track.encoding)
        self.h = SubgroupHeader(
            track_alias=inner_alias(track.fullname_hash, prof),
            group_id=group_id, subgroup_id=0, extensions_present=True,
            end_of_group=end_of_group, first_object=True, prof=prof)
        ((_, self.proto, sns_id),) = track._sessions()
        self.sid = self.proto._quic.get_next_available_stream_id(True)
        self.pending = DataHeader(
            DataType.NEW_STREAM, sns_id, track.fullname_hash, 128,
            5000).encode() + bytes(self.h.serialize().data)

    async def write(self, oid, payload, fin=False):
        data = self.pending + self.h.next_object_bytes(
            payload, None, ObjectStatus.NORMAL, oid)
        self.pending = b""
        await self.proto.send_drained(self.sid, data, fin=fin)


@pytest.mark.asyncio
@pytest.mark.parametrize("draft", [16, 18, 22])
@_TRANSPORTS
async def test_viewers_get_the_publishers_header_flags(draft, use_quic):
    """Video's headers say end of group, audio's do not. A viewer that
    joins inside the group gets no first-object flag."""
    case = 104 + 2 * [16, 18, 22].index(draft) + (not use_quic)
    port, fport = _PORT + case, _FABRIC_PORT + case
    async with _relay(port, use_quic, draft, fabric_port=fport) as (
            fabric, connect):
        pub = _pub_node(fport)
        async with pub:
            await _until(lambda: pub.connected() and fabric.node.connected())
            tracks = {n: pub.publish(NS, n) for n in NAMES}
            await _until(lambda: all(fabric.covers(NS_T, n.encode())
                                     for n in NAMES))

            async def view():
                flags = {n: [] for n in NAMES}
                session = await connect()
                for n in NAMES:
                    sub = SubscribedTrack(
                        session, NS, n, on_object=lambda m, *_a, n=n:
                        flags[n].append((m.object_id, m.stream_flags[:2])))
                    sub._quiet = True
                    await sub.subscribe(timeout=5.0)
                return flags

            early = await view()
            await _until(lambda: all(t.subscribed for t in tracks.values()))
            sgs = {n: _Subgroup(t, 5, n == "video")
                   for n, t in tracks.items()}
            for sg in sgs.values():
                await sg.write(0, b"a")
            await _until(lambda: all(early.values()))
            late = await view()
            for sg in sgs.values():
                await sg.write(1, b"b", fin=True)
            await _until(lambda: all(len(v) == 2 for v in early.values())
                         and all(late.values()))
            first = draft != 16
            assert early == {
                "video": [(0, (first, True)), (1, (first, True))],
                "audio": [(0, (first, False)), (1, (first, False))]}
            assert late == {"video": [(1, (False, True))],
                            "audio": [(1, (False, False))]}


# -- local publishers -> fabric subscriber -------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("flow", ["publish", "announce"])
@pytest.mark.parametrize("draft", [18, 20])
@_TRANSPORTS
async def test_local_publishers_reach_a_fabric_subscriber(flow, draft,
                                                          use_quic):
    case = (20 + 4 * (flow == "announce") + 2 * (draft == 20)
            + (not use_quic))
    port, fport = _PORT + case, _FABRIC_PORT + case
    async with _relay(port, use_quic, draft, fabric_port=fport) as (
            fabric, connect):
        pub = await connect()
        for n in NAMES:
            t = PublishedTrack(pub, namespace=NS, trackname=n,
                               object_size=300, group_size=5, rate=200)
            if flow == "publish":
                await t.publish(announce_namespace=False, publish_track=True)
            else:
                t.attach()
        if flow == "publish":
            await until_published(NS, NAMES)
        else:
            await pub.publish_namespace(namespace=NS, wait_response=True)
        rx = _pub_node(fport)
        async with rx:
            kind = "namespace" if flow == "announce" else "track"
            await _until(lambda: any(
                (a.is_namespace if kind == "namespace" else a.name == b"video")
                for a in rx.remote_announces()))
            sinks = {n: _Sink() for n in NAMES}
            for n in NAMES:
                rx.pull(NS, n, sinks[n])
            await _until(lambda: all(len(s.got) > 20 for s in sinks.values()))
            for n in NAMES:
                _no_dups(sinks[n].got)
                key = (NS_T, n.encode())
                assert key in fabric.egress and fabric.egress[key].hops
                assert not relay._fabric_fed(relay._tracks[key])
            rows = {r["name"]: r for r in fabric.report()["announces"]}
            assert rows[("video" if kind == "track" else "")]["kind"] == kind
            for n in NAMES:
                rx.unpull(NS, n)
            await _until(lambda: not fabric.egress)


# -- encodings across drafts ---------------------------------------------

_CROSS = [(16, 22), (22, 16), (23, 18)]


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding,draft", _CROSS)
async def test_a_fabric_track_reaches_a_subscriber_on_another_draft(
        encoding, draft):
    case = 62 + _CROSS.index((encoding, draft))
    port, fport = _PORT + case, _FABRIC_PORT + case
    async with _relay(port, True, draft, fabric_port=fport) as (
            fabric, connect):
        pub = _pub_node(fport)
        async with pub:
            await _until(lambda: pub.connected() and fabric.node.connected())
            tracks = {n: pub.publish(NS, n, encoding=encoding)
                      for n in NAMES}
            await _until(lambda: all(fabric.covers(NS_T, n.encode())
                                     for n in NAMES))
            assert {a.encoding for a in fabric.announced.values()} == {
                encoding}
            feeder = _Feeder(tracks)
            viewer = _Viewer(await connect())
            for n in NAMES:
                await viewer.subscribe(n)
            await _until(lambda: all(t.subscribed for t in tracks.values()))
            g0 = feeder.groups
            await _until(lambda: feeder.groups >= g0 + 6)
            await feeder.stop()
            await asyncio.sleep(0.2)
            for n in NAMES:
                _complete(viewer.got[n])
            assert not any(s.bad_data for s in fabric.node.sessions.values())


@pytest.mark.asyncio
@pytest.mark.parametrize("flow", ["publish", "announce"])
@pytest.mark.parametrize("draft", [16, 22])
async def test_a_local_publisher_announces_its_draft_into_the_fabric(
        flow, draft):
    case = 66 + 2 * [16, 22].index(draft) + (flow == "announce")
    port, fport = _PORT + case, _FABRIC_PORT + case
    other = 22 if draft == 16 else 16
    async with _relay(port, True, [draft, other], fabric_port=fport) as (
            fabric, connect):
        pub = await connect(draft)
        for n in NAMES:
            t = PublishedTrack(pub, namespace=NS, trackname=n,
                               object_size=300, group_size=5, rate=200)
            if flow == "publish":
                await t.publish(announce_namespace=False, publish_track=True)
            else:
                t.attach()
        if flow == "publish":
            await until_published(NS, NAMES)
        else:
            await pub.publish_namespace(namespace=NS, wait_response=True)
        rx = _pub_node(fport)
        async with rx:
            await _until(lambda: any(
                (a.is_namespace if flow == "announce" else a.name == b"video")
                for a in rx.remote_announces()))
            assert {a.encoding for a in rx.remote_announces()} == {draft}
            sinks = {n: _Sink() for n in NAMES}
            for n in NAMES:
                rx.pull(NS, n, sinks[n])
            await _until(lambda: all(len(s.got) > 20 for s in sinks.values()))
            for n in NAMES:
                _no_dups(sinks[n].got)
                e = fabric.egress[(NS_T, n.encode())]
                assert e.ftrack.encoding == draft
                assert all(int(h._profile.draft) == draft
                           for h in e.hops.values())
                assert rx.inner_encoding(e.ftrack.fullname_hash) == draft
            assert not any(s.bad_data for s in rx.sessions.values())


async def _fetch(session, name, start, end):
    """FETCH `name` from Location `start` to `end`, both inclusive: the
    objects, or the refusal's (code, reason)."""
    got = []
    try:
        ok = await session.fetch(
            NS, name, start_group=start[0], start_object=start[1],
            end_group=end[0], end_object=end[1] + 1, wait_response=True,
            on_object=lambda o, *_: got.append((o.group_id, o.object_id)))
    except MOQTRequestError as e:
        return e.error_code, e.reason
    assert await session.await_fetch_done(ok.request_id, 5)
    return got


@pytest.mark.asyncio
@pytest.mark.parametrize("draft", [18, 22])
@_TRANSPORTS
async def test_a_fetch_only_the_fabric_could_serve_is_refused(
        draft, use_quic, caplog):
    """The track's origin is a leaf node, which takes no channel session:
    a range the relay holds is served, any other refused with
    NOT_SUPPORTED, watched or not."""
    port = _PORT + 230 + (draft == 22) * 2 + (not use_quic)
    fport = _FABRIC_PORT + 230 + (draft == 22) * 2 + (not use_quic)
    async with _relay(port, use_quic, draft, fabric_port=fport) as (
            fabric, connect):
        pub = _pub_node(fport)
        async with pub:
            await _until(lambda: pub.connected() and fabric.node.connected())
            tracks = {n: pub.publish(NS, n) for n in NAMES}
            await _until(lambda: all(fabric.covers(NS_T, n.encode())
                                     for n in NAMES))
            feeder = _Feeder(tracks)
            await _until(lambda: feeder.groups >= 3)
            s = await connect()

            async def refused(name, start, end):
                code, reason = await _fetch(s, name, start, end)
                assert code == RequestErrorCode.NOT_SUPPORTED, reason
            for n in NAMES:
                await refused(n, (0, 0), (0, 4))
            viewer = _Viewer(await connect())
            for n in NAMES:
                await viewer.subscribe(n)
            await _until(lambda: all(len(viewer.got[n]) > 20 for n in NAMES))
            for n in NAMES:
                first = viewer.got[n][0][0]
                assert first > 0
                await refused(n, (0, 0), (0, 4))
                # Into what the relay holds.
                await refused(n, (0, 0), (first + 1, 4))
                assert await _fetch(s, n, (first + 1, 0), (first + 2, 4)) == [
                    (g, o) for g in (first + 1, first + 2) for o in range(5)]
            await feeder.stop()
            # Announced by nobody.
            code, _ = await _fetch(s, "other", (0, 0), (0, 4))
            assert code == RequestErrorCode.DOES_NOT_EXIST
    assert "handler failed" not in caplog.text


class _Origin:
    """A transit node announcing NAMES that answers FETCH and TRACK_STATUS
    over channel sessions from 3 groups of 5 objects; `refuse` names
    tracks it refuses."""

    def __init__(self, fport, refuse=()):
        self.node = FabricNode(label="origin", transit=True,
                               peers=[("127.0.0.1", fport)],
                               redial_interval=0.2)
        self.peers = PeerSessions(self.node, {
            MOQTMessageType.FETCH: self._fetch,
            MOQTMessageType.TRACK_STATUS: self._status})
        self.refuse = refuse
        self.asked = []

    async def _fetch(self, session, msg):
        name = bytes(msg.track_name).decode()
        self.asked.append(("fetch", name))
        if name in self.refuse:
            session.fetch_error(request_id=msg.request_id,
                                error_code=RequestErrorCode.DOES_NOT_EXIST,
                                reason="not here")
            return
        start = (msg.start_group, msg.start_object)
        end = ((msg.end_group, msg.end_object - 1) if msg.end_object
               else (msg.end_group, 4))
        session.fetch_ok(request_id=msg.request_id, largest_group_id=2,
                         largest_object_id=5)
        await session.serve_fetch(msg.request_id, [
            FetchObject(group_id=g, subgroup_id=0, object_id=o,
                        publisher_priority=128, payload=_payload(name, g, o))
            for g in range(3) for o in range(5) if start <= (g, o) <= end])

    async def _status(self, session, msg):
        self.asked.append(("status", bytes(msg.track_name).decode()))
        session._send_reply(msg.request_id, RequestOk(
            request_id=msg.request_id,
            parameters=_largest_object_param(session, (2, 4)),
            track_properties={}), fin=True)


async def _track_status(session, name):
    """TRACK_STATUS of `name`: its LARGEST_OBJECT, or the refusal's code."""
    req = session.track_status(NS, name)
    try:
        ok = await session._await_response(req.request_id, timeout=8)
    except MOQTRequestError as e:
        return e.error_code
    return relay._update_largest(ok)


@pytest.mark.asyncio
@pytest.mark.parametrize("draft", [18, 22])
async def test_fetch_and_track_status_go_to_the_fabric_origin(draft, caplog):
    case = 240 + (draft == 22)
    port, fport = _PORT + case, _FABRIC_PORT + case
    async with _relay(port, True, draft, fabric_port=fport) as (
            fabric, connect):
        origin = _Origin(fport, refuse=("audio",))
        async with origin.node:
            await _until(lambda: origin.node.connected()
                         and fabric.node.connected())
            for n in NAMES:
                origin.node.publish(NS, n)
            await _until(lambda: all(fabric.covers(NS_T, n.encode())
                                     for n in NAMES))
            assert fabric.origins(NS_T, b"video") == [origin.node.node_id]
            s = await connect()
            assert await _fetch(s, "video", (0, 2), (2, 1)) == [
                (g, o) for g in range(3) for o in range(5)
                if (0, 2) <= (g, o) <= (2, 1)]
            assert await _track_status(s, "video") == (2, 4)
            # The origin's refusal is passed on.
            code, reason = await _fetch(s, "audio", (0, 0), (0, 4))
            assert code == RequestErrorCode.DOES_NOT_EXIST, reason
            assert await _track_status(s, "video") == (2, 4)
            # Announced by nobody: not asked.
            asked = len(origin.asked)
            code, _ = await _fetch(s, "other", (0, 0), (0, 4))
            assert code == RequestErrorCode.DOES_NOT_EXIST
            assert len(origin.asked) == asked
            # One session carries every request.
            assert (fabric.peers.opened, origin.peers.served) == (1, 1)
            assert fabric.report()["peer_sessions"]["opened"] == 1
    assert "handler failed" not in caplog.text


@pytest.mark.asyncio
async def test_the_relay_answers_a_fabric_nodes_fetch_and_track_status(
        caplog):
    port, fport = _PORT + 242, _FABRIC_PORT + 242
    async with _relay(port, True, 18, fabric_port=fport) as (
            fabric, connect):
        pub = await connect()
        t = PublishedTrack(pub, namespace=NS, trackname="video",
                           object_size=300, group_size=5, rate=200)
        await t.publish(announce_namespace=False, publish_track=True)
        await until_published(NS, ("video",))
        asker = FabricNode(label="asker", transit=True,
                           peers=[("127.0.0.1", fport)],
                           redial_interval=0.2)
        peers = PeerSessions(asker)
        async with asker:
            await _until(lambda: any(a.name == b"video"
                                     for a in asker.remote_announces()))
            # A track only the asker originates.
            asker.publish(NS, "mine")
            await _until(lambda: fabric.covers(NS_T, b"mine"))
            # A viewer brings the track into the relay's cache.
            sub = SubscribedTrack(await connect(), NS, "video",
                                  on_object=lambda *_a: None)
            sub._quiet = True
            await sub.subscribe(timeout=5.0)
            track = relay._tracks[(NS_T, b"video")]
            await _until(lambda: track.largest and track.largest[0] >= 4)
            g = track.largest[0] - 2
            s = await peers.session(fabric.node.node_id)
            assert s is not None
            assert await _fetch(s, "video", (g, 0), (g + 1, 4)) == [
                (gg, o) for gg in (g, g + 1) for o in range(5)]
            largest = await _track_status(s, "video")
            assert largest is not None and largest >= (g + 1, 4)
            # Not asked of the fabric again: not even of its origin.
            code, _ = await _fetch(s, "mine", (0, 0), (0, 4))
            assert code == RequestErrorCode.NOT_SUPPORTED
            assert await _track_status(s, "mine") == int(
                RequestErrorCode.DOES_NOT_EXIST)
            assert (fabric.peers.served, fabric.peers.opened) == (1, 0)
            peers.close()
    assert "handler failed" not in caplog.text


@pytest.mark.asyncio
async def test_a_namespace_and_its_empty_named_track_are_both_announced():
    port, fport = _PORT + 70, _FABRIC_PORT + 70
    async with _relay(port, fabric_port=fport) as (fabric, connect):
        pub = await connect()
        t = PublishedTrack(pub, namespace=NS, trackname="",
                           object_size=300, group_size=5, rate=200)
        await t.publish(announce_namespace=False, publish_track=True)
        await until_published(NS, [""])
        await pub.publish_namespace(namespace=NS, wait_response=True)
        rx = _pub_node(fport)
        async with rx:
            await _until(lambda: len(rx.remote_announces()) == 2)
            anns = rx.remote_announces()
            assert sorted(a.is_namespace for a in anns) == [False, True]
            assert len({a.fullname_hash for a in anns}) == 1
            assert sorted(r["kind"] for r in fabric.report()["announces"]
                          ) == ["namespace", "track"]
            pub.publish_namespace_done(namespace=NS)
            await _until(lambda: len(rx.remote_announces()) == 1)
            assert not rx.remote_announces()[0].is_namespace


# -- last viewer withdraws at --pause-after, then resumes ---------------

@pytest.mark.asyncio
async def test_last_viewer_withdraws_at_pause_after_then_resumes(
        monkeypatch):
    monkeypatch.setattr(relay, "_pause_after", 0.3)
    port, fport = _PORT + 40, _FABRIC_PORT + 40
    async with _relay(port, fabric_port=fport) as (fabric, connect):
        pub = _pub_node(fport)
        async with pub:
            await _until(lambda: pub.connected() and fabric.node.connected())
            tracks = {n: pub.publish(NS, n) for n in NAMES}
            await _until(lambda: all(fabric.covers(NS_T, n.encode())
                                     for n in NAMES))
            feeder = _Feeder(tracks)
            first = _Viewer(await connect())
            for n in NAMES:
                await first.subscribe(n)
            await _until(lambda: all(len(v) > 10 for v in first.got.values()))
            first.subs["video"].unsubscribe()
            video = relay._tracks[(NS_T, b"video")]
            await _until(lambda: video.paused)
            await _until(lambda: not tracks["video"].subscribed)
            assert tracks["audio"].subscribed
            assert {r["name"]: r["fabric"]
                    for r in fabric.report()["tracks"]}["video"] == "paused"
            second = _Viewer(await connect(), names=("video",))
            await second.subscribe("video")
            await _until(lambda: tracks["video"].subscribed)
            await _until(lambda: len(second.got["video"]) > 10)
            await feeder.stop()
            await asyncio.sleep(0.2)
            _complete(second.got["video"])
            _complete(first.got["audio"])
            _no_dups(first.got["video"])


@pytest.mark.asyncio
@_TRANSPORTS
async def test_unwatched_fabric_catalogs_pause_with_the_catalog_probe_on(
        use_quic, monkeypatch):
    """Two catalogs the fabric feeds, one still watched, beside one a local
    publisher feeds, which the probe keeps flowing."""
    monkeypatch.setattr(relay, "_pause_after", 0.3)
    monkeypatch.setattr(relay, "_catalog_probe", True)
    case = 74 + (not use_quic)
    port, fport = _PORT + case, _FABRIC_PORT + case
    spaces = {"left": "fab/left", "watched": "fab/watched"}
    keys = {n: (tuple(p.encode() for p in ns.split("/")), b"catalog")
            for n, ns in spaces.items()}
    async with _relay(port, use_quic, fabric_port=fport) as (
            fabric, connect):
        pub = _pub_node(fport)
        async with pub:
            await _until(lambda: pub.connected() and fabric.node.connected())
            tracks = {n: pub.publish(ns, "catalog")
                      for n, ns in spaces.items()}
            await _until(lambda: all(fabric.covers(*k)
                                     for k in keys.values()))
            local = PublishedTrack(await connect(), namespace=NS,
                                   trackname="catalog", object_size=50,
                                   group_size=5, rate=200)
            await local.publish(announce_namespace=False, publish_track=True)
            await until_published(NS, ("catalog",))
            feeder = _Feeder(tracks)
            viewer = _Viewer(await connect(), names=tuple(spaces))
            subs = {}
            for n, ns in spaces.items():
                subs[n] = SubscribedTrack(viewer.session, ns, "catalog",
                                          on_object=viewer._on_object)
                subs[n]._quiet = True
                await subs[n].subscribe(timeout=5.0)
            await _until(lambda: all(len(v) > 10
                                     for v in viewer.got.values()))
            subs["left"].unsubscribe()
            left = relay._tracks[keys["left"]]
            await _until(lambda: left.paused)
            await _until(lambda: not tracks["left"].subscribed)
            kept = relay._tracks[(NS_T, b"catalog")]
            before, seen = kept._objects_in, len(viewer.got["watched"])
            await asyncio.sleep(0.9)
            await _until(lambda: kept._objects_in > before
                         and len(viewer.got["watched"]) > seen)
            assert not kept.paused and tracks["watched"].subscribed
            got = len(viewer.got["left"])
            await subs["left"].subscribe(timeout=5.0)
            await _until(lambda: len(viewer.got["left"]) > got + 10)
            assert tracks["left"].subscribed
            await feeder.stop()


async def _join_catalogs(session, spaces):
    """Join each namespace's catalog as a player does; (request ids,
    catalogs received by namespace)."""
    got = {ns: [] for ns in spaces}
    rids = []
    for ns in spaces:
        def keep(msg, *_a, ns=ns):
            if msg.payload:
                got[ns].append(bytes(msg.payload))
        sub, fetch = await session.join(ns, "catalog", joining_start=0,
                                        on_object=keep)
        session.register_fetch_object_handler(fetch.request_id, keep)
        await session._await_response(sub.request_id)
        rids.append(sub.request_id)
    return rids, got


@pytest.mark.asyncio
@pytest.mark.parametrize("probe", [True, False], ids=["probe", "no-probe"])
@pytest.mark.parametrize("draft", [18, 22])
@_TRANSPORTS
async def test_a_catalog_published_once_outlasts_the_pause(
        use_quic, draft, probe, monkeypatch):
    monkeypatch.setattr(relay, "_pause_after", 0.3)
    monkeypatch.setattr(relay, "_catalog_probe", probe)
    case = 80 + 4 * probe + 2 * (draft == 22) + (not use_quic)
    port, fport = _PORT + case, _FABRIC_PORT + case
    spaces = ("fab/one", "fab/two")
    keys = [(tuple(p.encode() for p in ns.split("/")), b"catalog")
            for ns in spaces]
    async with _relay(port, use_quic, draft, fabric_port=fport) as (
            fabric, connect):
        pub = _pub_node(fport)
        async with pub:
            await _until(lambda: pub.connected() and fabric.node.connected())
            tracks = {ns: pub.publish(ns, "catalog") for ns in spaces}
            await _until(lambda: all(fabric.covers(*k) for k in keys))
            session = await connect()
            rids, got = await _join_catalogs(session, spaces)
            await _until(lambda: all(t.subscribed for t in tracks.values()))
            for ns, t in tracks.items():
                await t.write(7, 0, 0, _payload(ns, 7, 0))
                await t.end_subgroup(7, 0, end_of_group=1)
            await _until(lambda: all(got.values()))
            for rid in rids:
                session.unsubscribe(rid)
            await _until(lambda: all(relay._tracks[k].paused for k in keys))
            _rids, got = await _join_catalogs(await connect(), spaces)
            await _until(lambda: all(got.values()))
            assert got == {ns: [_payload(ns, 7, 0)] for ns in spaces}


async def _no_withdraw():
    """A node's stop() then closes as a crash would."""


@pytest.mark.asyncio
async def test_a_vanished_publishers_catalog_is_not_kept_for_the_probe(
        monkeypatch):
    monkeypatch.setattr(relay, "_pause_after", 0.3)
    monkeypatch.setattr(relay, "_catalog_probe", True)
    port, fport = _PORT + 76, _FABRIC_PORT + 76
    async with _relay(port, fabric_port=fport) as (fabric, connect):
        pub = _pub_node(fport)
        async with pub:
            await _until(lambda: pub.connected() and fabric.node.connected())
            tracks = {"catalog": pub.publish(NS, "catalog")}
            await _until(lambda: fabric.covers(NS_T, b"catalog"))
            feeder = _Feeder(tracks)
            viewer = _Viewer(await connect(), names=("catalog",))
            await viewer.subscribe("catalog")
            await _until(lambda: len(viewer.got["catalog"]) > 10)
            await feeder.stop()
            monkeypatch.setattr(pub, "withdraw_originated", _no_withdraw)
        await _until(lambda: fabric.unreachable)
        assert fabric.node.subscribed(NS, "catalog")
        viewer.subs["catalog"].unsubscribe()
        await _until(lambda: not fabric.node.subscribed(NS, "catalog"),
                     timeout=3.0)


# -- fabric withdraw -> PUBLISH_DONE ------------------------------------

@pytest.mark.asyncio
async def test_a_fabric_withdraw_ends_the_track_downstream(monkeypatch):
    monkeypatch.setattr(relay, "FABRIC_WITHDRAW_GRACE_S", 0.2)
    port, fport = _PORT + 42, _FABRIC_PORT + 42
    async with _relay(port, fabric_port=fport) as (fabric, connect):
        pub = _pub_node(fport)
        async with pub:
            await _until(lambda: pub.connected() and fabric.node.connected())
            tracks = {n: pub.publish(NS, n) for n in NAMES}
            await _until(lambda: all(fabric.covers(NS_T, n.encode())
                                     for n in NAMES))
            feeder = _Feeder(tracks)
            viewer = _Viewer(await connect())
            for n in NAMES:
                await viewer.subscribe(n)
            await _until(lambda: all(len(v) > 10 for v in viewer.got.values()))
            pub.unpublish(tracks["video"])
            await _until(lambda: viewer.done["video"] is not None)
            assert (NS_T, b"video") not in relay._tracks
            assert viewer.done["audio"] is None
            await feeder.stop()
            for n in NAMES:
                _no_dups(viewer.got[n])
            _complete(viewer.got["audio"])


async def _end_track(track):
    """End a fabric track as its node does: END_OF_TRACK in
    TRACK_END_GROUP, to each subscribed session."""
    w = SubgroupWriter(track.fullname_hash, TRACK_END_GROUP, 0, 255,
                       track.encoding)
    data = w.header + w.status(0, ObjectStatus.END_OF_TRACK)
    for _, proto, sns_id in track._sessions():
        head = DataHeader(DataType.NEW_STREAM, sns_id, track.fullname_hash,
                          255, 5000).encode()
        await proto.send_drained(
            proto._quic.get_next_available_stream_id(True), head + data,
            fin=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("draft", [16, 18, 22])
@_TRANSPORTS
async def test_a_track_its_node_ended_ends_for_viewers(monkeypatch, draft,
                                                       use_quic):
    """One of two tracks on a session ends: whole, with PUBLISH_DONE
    TRACK_ENDED. The other goes on. The ended one starts over from group 0
    for a viewer that subscribes again."""
    monkeypatch.setattr(edge, "TRACK_END_QUIET_S", 0.3)
    case = 96 + 2 * [16, 18, 22].index(draft) + (not use_quic)
    port, fport = _PORT + case, _FABRIC_PORT + case
    async with _relay(port, use_quic, draft, fabric_port=fport) as (
            fabric, connect):
        pub = _pub_node(fport)
        async with pub:
            await _until(lambda: pub.connected() and fabric.node.connected())
            tracks = {n: pub.publish(NS, n) for n in NAMES}
            await _until(lambda: all(fabric.covers(NS_T, n.encode())
                                     for n in NAMES))
            video = _Feeder({"video": tracks["video"]})
            audio = _Feeder({"audio": tracks["audio"]})
            viewer = _Viewer(await connect())
            for n in NAMES:
                await viewer.subscribe(n)
            await _until(lambda: all(len(v) > 40 for v in viewer.got.values()))
            await video.stop()
            last = video.at
            await tracks["video"].end_subgroup(last[0], 0)
            await _end_track(tracks["video"])
            await _until(lambda: viewer.done["video"] is not None)
            assert (viewer.done["video"].status_code
                    == SubscribeDoneCode.TRACK_ENDED)
            _complete(viewer.got["video"])
            assert max(viewer.got["video"]) == last
            assert (NS_T, b"video") not in relay._tracks
            assert viewer.done["audio"] is None
            await _until(lambda: not tracks["video"].subscribed)

            viewer.got["video"], viewer.done["video"] = [], None
            await viewer.subscribe("video")
            await _until(lambda: tracks["video"].subscribed)
            video = _Feeder({"video": tracks["video"]})
            await _until(lambda: len(viewer.got["video"]) > 40)
            await video.stop()
            await audio.stop()
            await asyncio.sleep(0.2)
            assert min(viewer.got["video"]) == (0, 0)
            for n in NAMES:
                _complete(viewer.got[n])
                assert viewer.done[n] is None
                assert relay._tracks[(NS_T, n.encode())].largest[0] < 1000


@pytest.mark.asyncio
async def test_a_track_two_nodes_publish_ends_with_the_last(monkeypatch):
    monkeypatch.setattr(edge, "TRACK_END_QUIET_S", 0.1)
    monkeypatch.setattr(relay, "FABRIC_WITHDRAW_GRACE_S", 0.2)
    port, fport = _PORT + 102, _FABRIC_PORT + 102
    async with _relay(port, fabric_port=fport) as (fabric, connect):
        a, b = _pub_node(fport), _pub_node(fport)
        async with a, b:
            await _until(lambda: len(fabric.node.connected()) == 2)
            ta, tb = a.publish(NS, "video"), b.publish(NS, "video")
            await _until(lambda: fabric.sources(NS_T, b"video") == 2)
            viewer = _Viewer(await connect(), names=("video",))
            await viewer.subscribe("video")
            await _until(lambda: ta.subscribed and tb.subscribed)
            await tb.write(0, 0, 0, _payload("video", 0, 0))
            await tb.end_subgroup(0, 0)
            await _until(lambda: viewer.got["video"])
            await _end_track(ta)
            await asyncio.sleep(0.4)
            assert viewer.done["video"] is None
            a.unpublish(ta)
            await _until(lambda: fabric.sources(NS_T, b"video") == 1)
            await tb.write(1, 0, 0, _payload("video", 1, 0))
            await tb.end_subgroup(1, 0)
            await _end_track(tb)
            await _until(lambda: viewer.done["video"] is not None)
            assert viewer.got["video"] == [(0, 0), (1, 0)]


@pytest.mark.asyncio
async def test_a_local_publisher_takes_over_an_ended_fabric_track(
        monkeypatch):
    monkeypatch.setattr(edge, "TRACK_END_QUIET_S", 0.1)
    port, fport = _PORT + 103, _FABRIC_PORT + 103
    async with _relay(port, fabric_port=fport) as (fabric, connect):
        pub = _pub_node(fport)
        async with pub:
            await _until(lambda: pub.connected() and fabric.node.connected())
            t = pub.publish(NS, "video")
            await _until(lambda: fabric.covers(NS_T, b"video"))
            got, done = [], []
            sub = SubscribedTrack(
                await connect(), NS, "video",
                on_object=lambda msg, *_a: got.append(msg.object_id),
                on_done=done.append)
            sub._quiet = True
            await sub.subscribe(timeout=5.0)
            await _until(lambda: t.subscribed)
            await t.write(0, 0, 0, b"x")
            await t.end_subgroup(0, 0)
            await _until(lambda: got)
            local = PublishedTrack(await connect(), namespace=NS,
                                   trackname="video", object_size=300,
                                   group_size=5, rate=200)
            await local.publish(announce_namespace=False, publish_track=True)
            track = relay._tracks[(NS_T, b"video")]
            await _until(lambda: track.standby)
            await _end_track(t)
            await _until(lambda: not relay._fabric_fed(track))
            n = len(got)
            await _until(lambda: len(got) > n + 20)
            assert not done and not track.finished


# -- scopes ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_relay_keeps_to_scope_0():
    """Announces and subscribes of another scope pass the relay's node
    by: its clients are in scope 0."""
    port, fport = _PORT + 72, _FABRIC_PORT + 72
    async with _relay(port, fabric_port=fport) as (fabric, connect):
        pub = _pub_node(fport)
        async with pub:
            await _until(lambda: pub.connected() and fabric.node.connected())
            pub.publish(NS, "video", scope_id=7)
            pub.publish(NS, "audio")
            pub.subscribe(NS, "other", scope_id=7)
            await _until(lambda: fabric.covers(NS_T, b"audio") and any(
                s.scope_id == 7 for s in fabric.node.remote_subscribes()))
            assert {a.scope_id for a in fabric.node.remote_announces()} \
                == {0, 7}
            assert not fabric.covers(NS_T, b"video")
            assert {k[0] for k in fabric.announced} == {0}
            assert fabric._wanted() == {}
            subs = fabric.report()["subscribes"]
            assert {(s["name"], s["scope"]) for s in subs} == {("other", 7)}


# -- --fabric-local ---------------------------------------------------------

@pytest.mark.asyncio
@_TRANSPORTS
async def test_a_fabric_local_namespace_stays_off_the_fabric(monkeypatch,
                                                             use_quic):
    """A peer announcing the bare namespace routes nothing under it: a
    moq-test case through the relay ends for its subscriber, and the
    peer learns none of the case's names and gets none served."""
    monkeypatch.setattr(relay, "_fabric_local", ((b"moq-test",),))
    case = 250 + (not use_quic)
    port, fport = _PORT + case, _FABRIC_PORT + case
    async with _relay(port, use_quic, draft=22,
                      fabric_port=fport) as (fabric, connect):
        pub = _pub_node(fport)
        learned = []
        pub.on_announce = lambda ann, present: learned.append(ann.namespace)
        async with pub:
            await _until(lambda: pub.connected() and fabric.node.connected())
            pub.announce((b"moq-test",))
            pub.announce(NS_T)
            await _until(lambda: fabric.covers(NS_T))
            assert not fabric.covers((b"moq-test", b"any"), b"track")
            assert all(a.namespace != (b"moq-test",)
                       for a in fabric.announced.values())
            pub.subscribe((b"moq-test", b"any"), "track")
            # A namespace outside --fabric-local still reaches the peer.
            other = PublishedTrack(await connect(), namespace="other/ns",
                                   trackname="x")
            await other.publish(announce_namespace=True, publish_track=False)
            await _until(lambda: (b"other", b"ns") in learned)
            r = await client.TEST_FUNCTIONS["moq-test-subgroup-per-group-eog"](
                "localhost", port, "/", use_quic, True, False,
                supported_drafts=22)
            assert r.passed and not r.skipped, r.message
            assert fabric._wanted() == {}
            assert learned and not any(ns[:1] == (b"moq-test",)
                                       for ns in learned)


@pytest.mark.asyncio
async def test_a_fabric_node_cannot_fetch_a_fabric_local_track(
        monkeypatch, caplog):
    """Another node's FETCH and TRACK_STATUS of a cached local track in a
    --fabric-local namespace are answered DOES_NOT_EXIST."""
    monkeypatch.setattr(relay, "_fabric_local", (NS_T[:1],))
    port, fport = _PORT + 254, _FABRIC_PORT + 254
    async with _relay(port, True, 18, fabric_port=fport) as (
            fabric, connect):
        pub = await connect()
        t = PublishedTrack(pub, namespace=NS, trackname="video",
                           object_size=300, group_size=5, rate=200)
        await t.publish(announce_namespace=False, publish_track=True)
        await until_published(NS, ("video",))
        sub = SubscribedTrack(await connect(), NS, "video",
                              on_object=lambda *_a: None)
        sub._quiet = True
        await sub.subscribe(timeout=5.0)
        track = relay._tracks[(NS_T, b"video")]
        await _until(lambda: track.largest and track.largest[0] >= 2)
        asker = FabricNode(label="asker", transit=True,
                           peers=[("127.0.0.1", fport)],
                           redial_interval=0.2)
        peers = PeerSessions(asker)
        async with asker:
            await _until(lambda: asker.connected()
                         and fabric.node.connected())
            s = await peers.session(fabric.node.node_id)
            assert s is not None
            code, _ = await _fetch(s, "video", (0, 0), (1, 4))
            assert code == RequestErrorCode.DOES_NOT_EXIST
            assert await _track_status(s, "video") == int(
                RequestErrorCode.DOES_NOT_EXIST)
            assert not any(a.namespace[:1] == NS_T[:1]
                           for a in asker.remote_announces())
            peers.close()
    assert "handler failed" not in caplog.text


# -- peer drop and redial -----------------------------------------------

@pytest.mark.asyncio
async def test_a_dropped_peer_is_redialed_and_the_feed_recovers():
    port, pport = _PORT + 44, _FABRIC_PORT + 44
    pub = FabricNode(label="pub", bind="127.0.0.1", port=pport, cert=CERT,
                     key=KEY)
    async with pub:
        async with _relay(port, peers=[("127.0.0.1", pport)]) as (
                fabric, connect):
            await _until(lambda: pub.connected() and fabric.node.connected())
            tracks = {n: pub.publish(NS, n) for n in NAMES}
            await _until(lambda: all(fabric.covers(NS_T, n.encode())
                                     for n in NAMES))
            feeder = _Feeder(tracks)
            viewer = _Viewer(await connect())
            for n in NAMES:
                await viewer.subscribe(n)
            await _until(lambda: all(len(v) > 10 for v in viewer.got.values()))
            before = {n: len(v) for n, v in viewer.got.items()}
            first = fabric.node.connected()[0]
            for proto in list(pub._protocols.values()):
                proto.close()
            await _until(lambda: first.state == "closed")
            await _until(lambda: any(s is not first
                                     for s in fabric.node.connected()))
            await _until(lambda: all(len(viewer.got[n]) > before[n] + 10
                                     for n in NAMES))
            await feeder.stop()
            for n in NAMES:
                _no_dups(viewer.got[n])
                assert viewer.done[n] is None


# -- a stuck fabric hop does not stall local viewers --------------------

@pytest.mark.asyncio
async def test_a_stuck_fabric_hop_does_not_stall_local_viewers():
    watch = asyncio.ensure_future(relay._watch_lanes())
    port, fport = _PORT + 46, _FABRIC_PORT + 46
    try:
        async with _relay(port, fabric_port=fport) as (fabric, connect):
            pub = await connect()
            t = PublishedTrack(pub, namespace=NS, trackname="video",
                               object_size=300, group_size=5, rate=200)
            await t.publish(announce_namespace=False, publish_track=True)
            await until_published(NS, ["video"])
            key = (NS_T, b"video")
            rx = _pub_node(fport)
            async with rx:
                sink = _Sink()
                # The hop's lane sheds at the subscribe's delivery timeout.
                rx.pull(NS, "video", sink, delivery_timeout_ms=300)
                await _until(lambda: len(sink.got) > 10)
                e = fabric.egress[key]
                hop = next(iter(e.hops.values()))
                never = asyncio.Event()

                async def stuck(*_a, **_kw):
                    await never.wait()
                hop.stream_write_nowait = lambda *_a, **_kw: False
                hop.stream_write_drain = stuck
                hop.open_uni_stream = stuck
                viewer = await connect()
                got = []
                sub = SubscribedTrack(viewer, NS, "video",
                                      on_object=lambda m, *a: got.append(
                                          (a[2], m.object_id)))
                sub._quiet = True
                await sub.subscribe(timeout=5.0)
                await _until(lambda: len(got) > 10)
                n0 = len(got)
                await asyncio.sleep(1.5)
                assert len(got) - n0 > 150, "local viewer stalled"
                _no_dups(got)
                _no_dups(sink.got)
                d = e.track.find(hop, None)
                assert d is not None and d.lane is not None
                assert d.lane.shed > 0
    finally:
        watch.cancel()


@pytest.mark.asyncio
@_TRANSPORTS
async def test_a_hop_ended_too_far_behind_goes_on_from_the_next_group(
        use_quic, monkeypatch):
    """A peer that sets no delivery timeout stalls for longer than
    --max-queue-age, several times over, with two tracks."""
    monkeypatch.setattr(relay, "_max_queue_age_s", 0.3)
    go = asyncio.Event()
    go.set()

    def held(write):
        async def wait(*a, **kw):
            await go.wait()
            return await write(*a, **kw)
        return wait
    nowait = FabricHop.stream_write_nowait
    monkeypatch.setattr(FabricHop, "stream_write_nowait",
                        lambda *a, **kw: go.is_set() and nowait(*a, **kw))
    for name in ("stream_write_drain", "open_uni_stream"):
        monkeypatch.setattr(FabricHop, name, held(getattr(FabricHop, name)))
    watch = asyncio.ensure_future(relay._watch_lanes())
    case = 90 + (not use_quic)
    port, fport = _PORT + case, _FABRIC_PORT + case
    try:
        async with _relay(port, use_quic, fabric_port=fport) as (
                fabric, connect):
            pub = await connect()
            for n in NAMES:
                await PublishedTrack(
                    pub, namespace=NS, trackname=n, object_size=300,
                    group_size=5, rate=200).publish(
                        announce_namespace=False, publish_track=True)
            await until_published(NS, NAMES)
            rx = _pub_node(fport)
            async with rx:
                sinks = {n: _Sink() for n in NAMES}
                for n in NAMES:
                    rx.pull(NS, n, sinks[n], delivery_timeout_ms=0)
                await _until(lambda: all(len(s.got) > 10
                                         for s in sinks.values()))
                egress = [fabric.egress[(NS_T, n.encode())] for n in NAMES]
                hops = [next(iter(e.hops.values())) for e in egress]
                first = [e.track.find(h, None)
                         for e, h in zip(egress, hops)]
                go.clear()
                await _until(lambda: all(
                    e.track.find(h, None) is not d
                    for e, h, d in zip(egress, hops, first)))
                await asyncio.sleep(1.0)
                held_at = {n: len(s.got) for n, s in sinks.items()}
                go.set()
                await _until(lambda: all(
                    len(s.got) > held_at[n] + 50 for n, s in sinks.items()))
                received = sum(len(s.got) for s in sinks.values())
                assert fabric._peer_rows()[0]["tx_objects"] >= received
                for n, e, h in zip(NAMES, egress, hops):
                    assert list(e.hops.values()) == [h]
                    _no_dups(sinks[n].got)
                    after = sinks[n].got[held_at[n]:]
                    g0 = max(g for g, _o in sinks[n].got[:held_at[n]])
                    after = [loc for loc in after if loc[0] > g0]
                    assert after[0][1] == 0
                    _complete(after[:-5])
    finally:
        watch.cancel()


# -- control socket -----------------------------------------------------

async def _http(path, method, target):
    r, w = await asyncio.open_unix_connection(path)
    w.write(f"{method} {target} HTTP/1.1\r\nHost: relay\r\n\r\n".encode())
    await w.drain()
    data = await r.read()
    w.close()
    head, _, body = data.partition(b"\r\n\r\n")
    return int(head.split()[1]), json.loads(body)


@pytest.fixture
def short_dir():
    # macOS caps AF_UNIX paths near 104 bytes; pytest's tmp_path is longer.
    with tempfile.TemporaryDirectory(dir="/tmp") as d:
        yield d


@pytest.mark.asyncio
async def test_control_get_fabric_and_post_peer(short_dir):
    sock = os.path.join(short_dir, "relay.sock")
    server = await asyncio.start_unix_server(relay._on_control, path=sock)
    port, fport, bport = _PORT + 48, _FABRIC_PORT + 48, _FABRIC_PORT + 49
    pport = _FABRIC_PORT + 47
    try:
        status, body = await _http(sock, "GET", "/moq-fabric")
        assert status == 404
        b = FabricNode(label="b", bind="127.0.0.1", port=bport, cert=CERT,
                       key=KEY)
        # The relay dials pub: a peer added on a host it accepted a
        # session from would wait for that session to close.
        pub = FabricNode(label="pub", bind="127.0.0.1", port=pport,
                         cert=CERT, key=KEY)
        async with pub, b, _relay(port, fabric_port=fport,
                                  peers=[("127.0.0.1", pport)]) as (
                fabric, connect):
            await _until(lambda: pub.connected()
                         and fabric.node.connected())
            tracks = {"video": pub.publish(NS, "video")}
            await _until(lambda: fabric.covers(NS_T, b"video"))
            feeder = _Feeder(tracks)
            viewer = _Viewer(await connect(), names=("video",))
            await viewer.subscribe("video")
            await _until(lambda: len(viewer.got["video"]) > 10)

            status, rep = await _http(sock, "GET", "/moq-fabric")
            assert status == 200
            assert rep["node_id"] == relay.node_id_format(
                fabric.node.node_id)
            assert rep["label"] == relay.FABRIC_LABEL
            assert rep["metric"] == relay.DEFAULT_NODE_METRIC
            assert rep["listen"] == f"127.0.0.1:{fport}"
            (row,) = rep["peers"]
            assert row["origin"] == "dialed"
            assert row["alpn"] == "moq-fabric-02"
            assert row["status"] == "connected" and row["identified"]
            assert 0 <= time.time() - row["connect_time_us"] / 1e6 < 30
            assert row["contact"] == "pub"
            assert row["remote_node_id"] == relay.node_id_format(
                pub.node_id)
            assert row["rx_streams"] > 0 and row["rx_bytes"] > 0
            assert row["subscribe_tracks"] == 0
            assert {"srtt_us", "metric", "node_metric",
                    "connect_time_us", "publishes", "active_streams",
                    "tx_streams", "tx_bytes", "tx_datagrams",
                    "rx_datagrams", "host", "port"} <= set(row)
            assert row["tx_msgs"]["CONNECT"] == 1
            assert row["rx_msgs"]["CONNECT_RESPONSE"] == 1
            assert row["tx_ctrl_bytes"] > 0 and row["rx_ctrl_bytes"] > 0
            ctl = rep["control"]
            assert ctl["tx_msgs"]["CONNECT"] == 1
            assert ctl["rx_bytes"] >= row["rx_ctrl_bytes"]
            assert [n["contact"] for n in rep["nodes"]] == ["pub"]
            (best,) = rep["nodes"]
            assert best["candidates"] == [{
                "session": row["session"], "peer": best["best_peer"],
                "path_metric": best["path_metric"], "hops": best["hops"]}]
            assert rep["announces"] == [{
                "namespace": NS, "name": "video",
                "source": relay.node_id_format(pub.node_id),
                "kind": "track", "scope": 0, "encoding": 18, "state": "live",
                "grace_s": None, "learned_on": [row["session"]]}]
            (sub,) = rep["subscribes"]
            assert sub["source"] == rep["node_id"]
            assert sub["fullname_hash"].startswith("0x")
            assert sub["scope"] == 0 and sub["learned_on"] == []
            (tr,) = rep["transit"]
            assert tr["local"] and tr["egress"] == []
            assert tr["fullname_hash"] == sub["fullname_hash"]
            assert tr["scope"] == 0
            assert tr["streams"] > 0 and tr["bytes"] > 0
            (track,) = rep["tracks"]
            assert {k: track[k] for k in ("namespace", "name",
                                          "local_viewers", "fabric",
                                          "feed_session")} == {
                "namespace": NS, "name": "video", "local_viewers": 1,
                "fabric": "subscribed", "feed_session": row["session"]}

            q = f"host=127.0.0.1&port={bport}"
            assert (await _http(sock, "POST", "/moq-fabric/peer?op=add&"
                                + q + "&metric=170"))[0] == 200
            await _until(lambda: len(b.connected()) == 1)

            def dialed():
                return [r for r in fabric.report()["peers"]
                        if r["port"] == bport]
            await _until(lambda: dialed()
                         and dialed()[0]["status"] == "connected")
            # The metric advertised on the session: at least the node's.
            await _until(lambda: dialed()[0]["metric"] == 170)
            assert (await _http(sock, "POST", "/moq-fabric/peer?op=metric&"
                                + q + "&metric=250"))[0] == 200
            assert dialed()[0]["metric"] == 250
            assert (await _http(sock, "POST", "/moq-fabric/peer?op=remove&"
                                + q))[0] == 200
            await _until(lambda: not b.connected() and not dialed())
            # Another port of a host with a session falls back to it.
            nobody = f"host=192.0.2.1&port={bport}"
            assert (await _http(sock, "POST", "/moq-fabric/peer?op=remove&"
                                + nobody))[0] == 404
            assert (await _http(sock, "POST", "/moq-fabric/peer?op=metric&"
                                + nobody + "&metric=1"))[0] == 404
            # Two peers on one host, neither at this port: 409, naming
            # both (pub and b, each dialed).
            assert (await _http(sock, "POST", "/moq-fabric/peer?op=add&"
                                + q))[0] == 200
            await _until(lambda: len(b.connected()) == 1)
            status, rep = await _http(
                sock, "POST", "/moq-fabric/peer?op=metric&host=127.0.0.1"
                "&port=1&metric=5")
            assert status == 409
            assert f"127.0.0.1:{bport}" in rep["error"]
            assert (await _http(sock, "POST", "/moq-fabric/peer?op=remove&"
                                "host=127.0.0.1&port=1"))[0] == 409
            assert (await _http(sock, "POST", "/moq-fabric/peer?op=remove&"
                                + q))[0] == 200
            for bad in ("op=reboot&" + q, "op=add&host=x",
                        "op=metric&" + q, "op=add&host=x&port=0"):
                assert (await _http(sock, "POST",
                                    "/moq-fabric/peer?" + bad))[0] == 400
            await feeder.stop()
            _complete(viewer.got["video"])
    finally:
        server.close()


# -- transit beside the relay's own viewers -----------------------------

@contextlib.asynccontextmanager
async def _via(case):
    """pub -- relay -- far, the relay forwarding; yields (fabric,
    connect, pub, far, the publisher's video track, its feeder)."""
    port, fport = _PORT + case, _FABRIC_PORT + case
    async with _relay(port, fabric_port=fport) as (fabric, connect):
        pub = _pub_node(fport)
        far = FabricNode(label="far", peers=[("127.0.0.1", fport)],
                         redial_interval=0.2)
        async with pub, far:
            await _until(lambda: pub.connected() and far.connected()
                         and len(fabric.node.connected()) == 2)
            video = pub.publish(NS, "video")
            await _until(lambda: fabric.covers(NS_T, b"video") and any(
                a.name == b"video" for a in far.remote_announces()))
            feeder = _Feeder({"video": video})
            try:
                yield fabric, connect, pub, far, video, feeder
            finally:
                await feeder.stop()


def _transit_row(fabric):
    rows = fabric.report()["transit"]
    return rows[0] if len(rows) == 1 else None


@pytest.mark.asyncio
async def test_a_local_viewer_comes_and_goes_while_the_relay_transits(
        monkeypatch):
    monkeypatch.setattr(relay, "_pause_after", 0.3)
    async with _via(50) as (fabric, connect, pub, far, video, feeder):
        far_sink = _Sink()
        far.pull(NS, "video", far_sink)
        await _until(lambda: len(far_sink.got) > 20)
        row = _transit_row(fabric)
        assert row is not None and not row["local"]
        (eg,) = row["egress"]
        assert eg["nodes"] == [relay.node_id_format(far.node_id)]
        viewer = _Viewer(await connect(), names=("video",))
        sub = await viewer.subscribe("video")
        await _until(lambda: len(viewer.got["video"]) > 20)
        assert _transit_row(fabric)["local"]
        sub.unsubscribe()
        await _until(lambda: not fabric.node.subscribed(NS_T, b"video"))
        await _until(lambda: not _transit_row(fabric)["local"])
        n = len(far_sink.got)
        await _until(lambda: len(far_sink.got) > n + 20)
        _complete(viewer.got["video"])
        _complete(far_sink.got)


@pytest.mark.asyncio
async def test_a_far_subscriber_leaves_while_the_relay_keeps_its_feed():
    async with _via(52) as (fabric, connect, pub, far, video, feeder):
        viewer = _Viewer(await connect(), names=("video",))
        await viewer.subscribe("video")
        await _until(lambda: len(viewer.got["video"]) > 20)
        far_sink = _Sink()
        far.pull(NS, "video", far_sink)
        await _until(lambda: len(far_sink.got) > 20)
        row = _transit_row(fabric)
        assert row["local"] and len(row["egress"]) == 1
        far.unpull(NS, "video")
        await _until(lambda: not _transit_row(fabric)["egress"])
        n = len(viewer.got["video"])
        await _until(lambda: len(viewer.got["video"]) > n + 20)
        _complete(viewer.got["video"])
        _complete(far_sink.got)
        assert viewer.done["video"] is None


# -- make-before-break between two next hops ----------------------------

def _transit_node(label, port):
    return FabricNode(label=label, bind="127.0.0.1", port=port, cert=CERT,
                      key=KEY, transit=True)


@pytest.mark.asyncio
async def test_a_relay_track_moves_between_next_hops_without_loss():
    port, pa, pb = _PORT + 54, _FABRIC_PORT + 54, _FABRIC_PORT + 55
    a, b = _transit_node("a", pa), _transit_node("b", pb)
    far = FabricNode(label="far", peers=[("127.0.0.1", pa),
                                         ("127.0.0.1", pb)],
                     redial_interval=0.2)
    async with a, b, far:
        async with _relay(port, peers=[("127.0.0.1", pa),
                                       ("127.0.0.1", pb)]) as (
                fabric, connect):
            node = fabric.node
            await _until(lambda: len(node.connected()) == 2
                         and len(far.connected()) == 2)
            assert node.set_peer_metric("127.0.0.1", pb, 500)
            pub = await connect()
            # 40-object groups, 200 ms each: a move lands mid-group.
            t = PublishedTrack(pub, namespace=NS, trackname="video",
                               object_size=300, group_size=40, rate=200)
            await t.publish(announce_namespace=False, publish_track=True)
            await until_published(NS, ["video"])
            sink = _Sink()
            far.pull(NS, "video", sink)
            await _until(lambda: len(sink.got) > 60)

            def carried(n):
                """Bytes the far node received through `n`."""
                return sum(f.bytes for s in far.sessions.values()
                           if s.remote and s.remote.node_id == n.node_id
                           for f in s.flows.values())
            assert carried(a) > 0 and carried(b) == 0
            gid = max(sink.got)[0]
            on_a = carried(a)
            assert node.set_peer_metric("127.0.0.1", pa, 500)
            assert node.set_peer_metric("127.0.0.1", pb, 0)
            await _until(lambda: carried(b) > 0)
            # The group in flight finished on the old hop.
            await _until(lambda: carried(a) > on_a)
            await _until(lambda: max(sink.got)[0] >= gid + 3)
            e = fabric.egress[(NS_T, b"video")]
            await _until(lambda: len(e.hops) == 1)
            assert e.ftrack.drain_cut == 0
            _complete(sink.got, per=40)
            assert _open_rx(a) == 0
            far.unpull(NS, "video")
            await _until(lambda: _open_rx(b) == 0 and _open_rx(far) == 0)


# -- a peer's last subscriber leaves --------------------------------------

def _open_rx(node) -> int:
    """Data streams a node's peers have open to it."""
    return sum(len(s._streams) for s in node.connected())


@pytest.mark.asyncio
@_TRANSPORTS
async def test_a_peer_keeps_no_stream_of_a_track_it_left(use_quic):
    """Two tracks go to a peer in groups that never end. The subscriber to
    one leaves, comes back and leaves with the other's: the streams end
    each time, and the track left running loses nothing."""
    case = 110 + (not use_quic)
    port, fport = _PORT + case, _FABRIC_PORT + case
    async with _relay(port, use_quic, fabric_port=fport) as (fabric, connect):
        pub = await connect()
        for n in NAMES:
            await PublishedTrack(
                pub, namespace=NS, trackname=n, object_size=300,
                group_size=100_000, rate=200).publish(
                    announce_namespace=False, publish_track=True)
        await until_published(NS, NAMES)
        far = _pub_node(fport)
        async with far:
            await _until(lambda: {a.name for a in far.remote_announces()}
                         >= {n.encode() for n in NAMES})

            async def pull(name):
                sink = _Sink()
                far.pull(NS, name, sink)
                await _until(lambda: len(sink.got) > 20)
                return sink

            video, audio = await pull("video"), await pull("audio")
            assert _open_rx(far) == 2
            for again in (True, False):
                far.unpull(NS, "video")
                await _until(lambda: _open_rx(far) == 1)
                if again:
                    _complete(video.got, per=100_000)
                    video = await pull("video")
                    assert _open_rx(far) == 2
            n = len(audio.got)
            await _until(lambda: len(audio.got) > n + 20)
            far.unpull(NS, "audio")
            await _until(lambda: _open_rx(far) == 0)
            _complete(audio.got, per=100_000)
            _complete(video.got, per=100_000)


# -- a stop sends no transit withdraws ------------------------------------

@pytest.mark.asyncio
async def test_a_relay_stop_sends_no_transit_withdraws():
    port, fport = _PORT + 56, _FABRIC_PORT + 56
    pub = _pub_node(fport)
    far = FabricNode(label="far", peers=[("127.0.0.1", fport)],
                     redial_interval=0.2)
    async with pub, far:
        async with _relay(port, fabric_port=fport) as (fabric, connect):
            await _until(lambda: pub.connected() and far.connected()
                         and len(fabric.node.connected()) == 2)
            video = pub.publish(NS, "video")
            await _until(lambda: any(a.name == b"video"
                                     for a in far.remote_announces()))
            sink = _Sink()
            far.pull(NS, "video", sink)
            feeder = _Feeder({"video": video})
            await _until(lambda: len(sink.got) > 20)
            (session,) = far.connected()
            await relay._stop_fabric()
            await feeder.stop()
            await _until(lambda: session.state == "closed")
            _no_dups(sink.got)
            withdraws = {k: n for k, n in session.rx_msgs.items()
                         if k.endswith("_WD")}
            assert not withdraws, withdraws


# -- POST /moq-fabric/peer?op=restart -----------------------------------

async def _restarted(sock, fabric, viewer, q):
    """Restart the peer `q` names; the session to it is replaced and the
    viewer's objects resume."""
    (first,) = fabric.node.connected()
    before = len(viewer.got["video"])
    assert (await _http(sock, "POST", "/moq-fabric/peer?op=restart&"
                        + q))[0] == 200
    await _until(lambda: first.state == "closed")
    await _until(lambda: any(s.id != first.id
                             for s in fabric.node.connected()))
    await _until(lambda: len(viewer.got["video"]) > before + 20)
    _no_dups(viewer.got["video"])
    assert viewer.done["video"] is None


@pytest.mark.asyncio
async def test_restart_a_dialed_peer(short_dir):
    sock = os.path.join(short_dir, "relay.sock")
    server = await asyncio.start_unix_server(relay._on_control, path=sock)
    port, pport = _PORT + 58, _FABRIC_PORT + 58
    pub = FabricNode(label="pub", bind="127.0.0.1", port=pport, cert=CERT,
                     key=KEY)
    try:
        async with pub:
            async with _relay(port, peers=[("127.0.0.1", pport)]) as (
                    fabric, connect):
                await _until(lambda: pub.connected()
                             and fabric.node.connected())
                q = f"host=127.0.0.1&port={pport}"
                assert (await _http(sock, "POST", "/moq-fabric/peer?"
                                    "op=metric&" + q + "&metric=300"))[0] \
                    == 200
                video = pub.publish(NS, "video")
                await _until(lambda: fabric.covers(NS_T, b"video"))
                feeder = _Feeder({"video": video})
                viewer = _Viewer(await connect(), names=("video",))
                await viewer.subscribe("video")
                await _until(lambda: len(viewer.got["video"]) > 20)
                await _restarted(sock, fabric, viewer, q)
                (row,) = fabric.node.peer_table()
                assert row["origin"] == "dialed" and row["metric"] == 300
                await feeder.stop()
    finally:
        server.close()


@pytest.mark.asyncio
async def test_restart_an_accepted_peer_and_an_unknown_one(short_dir):
    sock = os.path.join(short_dir, "relay.sock")
    server = await asyncio.start_unix_server(relay._on_control, path=sock)
    port, fport = _PORT + 60, _FABRIC_PORT + 60
    try:
        async with _relay(port, fabric_port=fport) as (fabric, connect):
            pub = _pub_node(fport)
            async with pub:
                await _until(lambda: pub.connected()
                             and fabric.node.connected())
                assert (await _http(sock, "POST", "/moq-fabric/peer?"
                                    "op=restart&host=192.0.2.1&port=33434")
                        )[0] == 404
                video = pub.publish(NS, "video")
                await _until(lambda: fabric.covers(NS_T, b"video"))
                feeder = _Feeder({"video": video})
                viewer = _Viewer(await connect(), names=("video",))
                await viewer.subscribe("video")
                await _until(lambda: len(viewer.got["video"]) > 20)
                (row,) = fabric.node.peer_table()
                assert row["origin"] == "accepted"
                await _restarted(sock, fabric, viewer,
                                 f"host={row['host']}&port={row['port']}")
                await feeder.stop()
    finally:
        server.close()
