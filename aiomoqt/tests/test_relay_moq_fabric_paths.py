"""aiomoqt-relay's fabric paths: a direct peer removed or restarted while
the relay's subscribers watch a track loses no more than what was in
flight on the closed session; an on-path node stopping likewise. Viewers
wait while the source is unreachable and resume when a path returns; a
source back without its announce ends that track. --peer-idle-timeout
notices a killed peer, and a killed relay, within it. GET /moq-fabric
shows sessions, closed ones, object counts, each track's feed and fabric
subscribers, and each announce's sessions and grace state; GET
/moq-fabric/events pages the event log by event_seq. A route change as
the relay hands a group's first object to the old hop, whether the old
next hop keeps the track or not, and repeated changes near group starts,
lose and duplicate nothing; nor, for a far relay's viewers, does a group
in flight sent on both sessions. Two tracks on one
session, over raw QUIC and WebTransport; every case counts objects and
duplicates."""
import asyncio
import contextlib
import os
import tempfile
import time
from types import SimpleNamespace

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.messages import ObjectStatus
from aiomoqt.moq_fabric import FabricHop, FabricNode, edge, track_hashes
from aiomoqt.moq_fabric.inner import SubgroupReader
from aiomoqt.moq_fabric.wire import parse_data_header
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.track import PublishedTrack, SubscribedTrack

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._procs import free_udp_port, spawn, stop, wait_for
from aiomoqt.tests._relay_wait import until_published
from aiomoqt.tests.test_relay_moq_fabric import (_Feeder, _http, _no_dups,
                                                 _reset, _Sink, _until)

pytestmark = requires_certs

NS = "fab/paths"
NS_T = (b"fab", b"paths")
NAMES = ("video", "audio")
# 100-object groups at 200 objects/s: a move lands mid-group.
PER = 100
RATE = 200
_TRANSPORTS = pytest.mark.parametrize("use_quic", [True, False],
                                      ids=["quic", "wt"])


@pytest.fixture(autouse=True)
def _relay_knobs(monkeypatch):
    monkeypatch.setattr(relay, "_pause_after", relay.PAUSE_AFTER_S)
    monkeypatch.setattr(relay, "_lag_limit", relay.LAG_LIMIT_S)
    yield
    assert relay._fabric is None


@contextlib.asynccontextmanager
async def _relay(port, use_quic, peers=(), fabric_port=0):
    """The in-process relay under test with its fabric node; yields
    (fabric, connect)."""
    _reset()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=18)
    handle = await server.serve()
    try:
        fabric = await relay._start_fabric(
            peers=peers, port=fabric_port, bind="127.0.0.1", cert=CERT,
            key=KEY, redial_interval=0.2)
        async with contextlib.AsyncExitStack() as stack:
            async def connect():
                client = MOQTClient("localhost", port, path="/",
                                    use_quic=use_quic, verify_tls=False,
                                    supported_drafts=18)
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


@contextlib.asynccontextmanager
async def _origin(tmp_path):
    """An aiomoqt-relay process with its fabric listener and a MoQT
    publisher of NAMES on it; yields its fabric port."""
    port, fport = free_udp_port(), free_udp_port()
    log = tmp_path / "origin.log"
    proc = spawn("moq_interop_relay", "--bind", "127.0.0.1", "--port", port,
                 "--dual", "--cert", CERT, "--key", KEY, "--peer-port",
                 fport, "--node-id", "origin", log=log)
    try:
        await asyncio.to_thread(wait_for, log, "Listening on", proc)
        client = MOQTClient("127.0.0.1", port, path="/", use_quic=True,
                            verify_tls=False, supported_drafts=18)
        async with client.connect() as s:
            await s.client_session_init()
            for name in NAMES:
                t = PublishedTrack(s, namespace=NS, trackname=name,
                                   object_size=200, group_size=PER,
                                   rate=RATE)
                await t.publish(announce_namespace=False, publish_track=True)
            yield fport
    finally:
        await asyncio.to_thread(stop, proc)


class _Viewer:
    def __init__(self, session):
        self.session = session
        self.got = {n: [] for n in NAMES}
        self.done = {n: None for n in NAMES}

    async def subscribe(self, name):
        def on_object(msg, *a, n=name):
            if msg.payload:
                self.got[n].append((a[2], msg.object_id))

        def on_done(d, n=name):
            self.done[n] = d
        sub = SubscribedTrack(self.session, NS, name, on_object=on_object,
                              on_done=on_done)
        sub._quiet = True
        await sub.subscribe(timeout=5.0)


def _missing(got):
    """Objects missing between the first and the last received."""
    assert got, "no objects"
    assert len(got) == len(set(got)), "duplicates"
    first, last = min(got), max(got)
    have = set(got)
    return sorted((g, o) for g in range(first[0], last[0] + 1)
                  for o in range(PER)
                  if first <= (g, o) <= last and (g, o) not in have)


def _carried(fabric, contact):
    """Bytes the relay received on sessions to the node `contact`."""
    return sum(f.bytes for s in fabric.node.sessions.values()
               if s.remote and s.remote.contact == contact
               for f in s.flows.values())


async def _mid_group(viewer):
    """Wait until the newest video object is well inside its group."""
    await _until(lambda: viewer.got["video"]
                 and PER // 4 < viewer.got["video"][-1][1] < PER // 2)


# -- a direct peer removed or restarted ---------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["remove", "restart"])
@_TRANSPORTS
async def test_a_direct_peer_change_moves_the_group_in_flight(
        tmp_path, op, use_quic):
    async with _origin(tmp_path) as oport:
        tport = free_udp_port()
        transit = FabricNode(label="transit", bind="127.0.0.1", port=tport,
                             cert=CERT, key=KEY, transit=True,
                             peers=[("127.0.0.1", oport)],
                             redial_interval=0.2)
        async with transit:
            async with _relay(free_udp_port(), use_quic,
                              peers=[("127.0.0.1", oport),
                                     ("127.0.0.1", tport)]) as (
                    fabric, connect):
                await _until(lambda: len(fabric.node.connected()) == 2
                             and len(transit.connected()) == 2)
                await _until(lambda: all(fabric.covers(NS_T, n.encode())
                                         for n in NAMES))
                viewer = _Viewer(await connect())
                for n in NAMES:
                    await viewer.subscribe(n)
                await _until(lambda: all(len(v) > PER for v in
                                         viewer.got.values()))
                assert _carried(fabric, "transit") == 0
                await _mid_group(viewer)
                (first,) = [s for s in fabric.node.connected()
                            if s.remote.contact == "origin"]
                if op == "remove":
                    assert fabric.node.remove_peer("127.0.0.1", oport)
                    await _until(lambda: _carried(fabric, "transit") > 0)
                else:
                    assert fabric.node.restart_peer("127.0.0.1", oport)
                    await _until(lambda: first.state == "closed")
                n0 = {n: len(v) for n, v in viewer.got.items()}
                await _until(lambda: all(len(viewer.got[n]) > n0[n] + 2 * PER
                                         for n in NAMES))
                for n in NAMES:
                    missing = _missing(viewer.got[n])
                    # Only what was in flight on the closed session.
                    assert len(missing) <= 5, (n, missing[:20])
                    assert viewer.done[n] is None


# -- an on-path node stops -----------------------------------------------

def _transit(label, oport):
    return FabricNode(label=label, bind="127.0.0.1", port=free_udp_port(),
                      cert=CERT, key=KEY, transit=True,
                      peers=[("127.0.0.1", oport)], redial_interval=0.2)


@pytest.mark.asyncio
@_TRANSPORTS
async def test_an_on_path_node_stop_moves_the_group_in_flight(tmp_path,
                                                              use_quic):
    async with _origin(tmp_path) as oport:
        near, far = _transit("near", oport), _transit("far", oport)
        async with near, far:
            async with _relay(free_udp_port(), use_quic,
                              peers=[("127.0.0.1", near.port),
                                     ("127.0.0.1", far.port)]) as (
                    fabric, connect):
                node = fabric.node
                await _until(lambda: len(node.connected()) == 2
                             and len(near.connected()) == 2
                             and len(far.connected()) == 2)
                assert node.set_peer_metric("127.0.0.1", far.port, 500)
                await _until(lambda: all(fabric.covers(NS_T, n.encode())
                                         for n in NAMES))
                viewer = _Viewer(await connect())
                for n in NAMES:
                    await viewer.subscribe(n)
                await _until(lambda: all(len(v) > PER for v in
                                         viewer.got.values()))
                assert _carried(fabric, "near") > 0
                assert _carried(fabric, "far") == 0
                await _mid_group(viewer)
                await near.stop()
                await _until(lambda: _carried(fabric, "far") > 0)
                n0 = {n: len(v) for n, v in viewer.got.items()}
                await _until(lambda: all(len(viewer.got[n]) > n0[n] + 2 * PER
                                         for n in NAMES))
                for n in NAMES:
                    missing = _missing(viewer.got[n])
                    assert len(missing) <= 5, (n, missing[:20])
                    assert viewer.done[n] is None


# -- the source unreachable, then back -----------------------------------

@pytest.mark.asyncio
@_TRANSPORTS
async def test_viewers_wait_while_the_source_is_unreachable(monkeypatch,
                                                            use_quic):
    monkeypatch.setattr(relay, "FABRIC_WITHDRAW_GRACE_S", 0.3)
    monkeypatch.setattr(relay, "FABRIC_UNREACHABLE_CHECK_S", 0.1)
    tport = free_udp_port()

    def transit():
        return FabricNode(label="transit", bind="127.0.0.1", port=tport,
                          cert=CERT, key=KEY, transit=True)
    via = transit()
    await via.start()
    pub = FabricNode(label="pub", peers=[("127.0.0.1", tport)],
                     redial_interval=0.2)
    try:
        async with pub, _relay(free_udp_port(), use_quic,
                               peers=[("127.0.0.1", tport)]) as (
                fabric, connect):
            await _until(lambda: len(via.connected()) == 2)
            tracks = {n: pub.publish(NS, n) for n in NAMES}
            await _until(lambda: all(fabric.covers(NS_T, n.encode())
                                     for n in NAMES))
            feeder = _Feeder(tracks)
            try:
                viewer = _Viewer(await connect())
                for n in NAMES:
                    await viewer.subscribe(n)
                await _until(lambda: all(len(v) > 10
                                         for v in viewer.got.values()))
                await via.stop()
                await _until(lambda: not fabric.node.connected())
                # Past the withdraw grace.
                await asyncio.sleep(1.0)
                assert all(d is None for d in viewer.done.values())
                assert all((NS_T, n.encode()) in relay._tracks
                           for n in NAMES)
                n0 = {n: len(v) for n, v in viewer.got.items()}
                via = transit()
                await via.start()
                await _until(lambda: all(len(viewer.got[n]) > n0[n] + 10
                                         for n in NAMES))
                assert not fabric.unreachable
                for n in NAMES:
                    _no_dups(viewer.got[n])
                    assert viewer.done[n] is None
            finally:
                await feeder.stop()
    finally:
        await via.stop()


@pytest.mark.asyncio
async def test_a_source_back_without_its_announce_ends_the_track(
        monkeypatch):
    monkeypatch.setattr(relay, "FABRIC_WITHDRAW_GRACE_S", 0.3)
    monkeypatch.setattr(relay, "FABRIC_UNREACHABLE_CHECK_S", 0.1)
    pport = free_udp_port()

    def publisher():
        return FabricNode(node_id=0x0505050506060606, label="pub",
                          bind="127.0.0.1", port=pport, cert=CERT, key=KEY)
    pub = publisher()
    await pub.start()
    try:
        async with _relay(free_udp_port(), True,
                          peers=[("127.0.0.1", pport)]) as (fabric, connect):
            await _until(lambda: fabric.node.connected())
            tracks = {n: pub.publish(NS, n) for n in NAMES}
            await _until(lambda: all(fabric.covers(NS_T, n.encode())
                                     for n in NAMES))
            feeder = _Feeder(tracks)
            viewer = _Viewer(await connect())
            for n in NAMES:
                await viewer.subscribe(n)
            await _until(lambda: all(len(v) > 10 for v in viewer.got.values()))
            await feeder.stop()
            for proto in list(pub._protocols.values()):
                proto.close()
            await pub.stop()
            await _until(lambda: not fabric.node.connected())
            await asyncio.sleep(0.6)
            assert all(d is None for d in viewer.done.values())
            assert len(fabric.unreachable) == 2
            # Back under its id, publishing only audio.
            pub = publisher()
            await pub.start()
            audio = pub.publish(NS, "audio")
            feeder = _Feeder({"audio": audio})
            try:
                await _until(lambda: viewer.done["video"] is not None)
                assert viewer.done["audio"] is None
                assert (NS_T, b"video") not in relay._tracks
            finally:
                await feeder.stop()
    finally:
        await pub.stop()


# -- --peer-idle-timeout ---------------------------------------------------

@pytest.mark.asyncio
async def test_peer_idle_timeout_notices_a_killed_peer_on_both_ends(
        tmp_path):
    """The relay's 1.5 s idle timeout, against peers on the 20 s default:
    a killed peer is noticed by the relay, and a killed relay by its
    peer, within it."""
    fport = free_udp_port()
    rlog, plog = tmp_path / "relay.log", tmp_path / "probe.log"
    proc = spawn("moq_interop_relay", "--bind", "127.0.0.1", "--port",
                 free_udp_port(), "--quic", "--cert", CERT, "--key", KEY,
                 "--peer-port", fport, "--peer-idle-timeout", 1.5, log=rlog)
    probe = None
    near = FabricNode(label="near", peers=[("127.0.0.1", fport)],
                      redial_interval=60)
    try:
        await asyncio.to_thread(wait_for, rlog, "Listening on", proc)
        probe = spawn("moq_fabric_probe", "--peer", f"127.0.0.1:{fport}",
                      "-p", 0, "--log-level", "info", log=plog)
        async with near:
            await _until(lambda: rlog.read_text().count("fabric: connected")
                         == 2)
            await _until(lambda: near.connected())
            probe.kill()
            t0 = time.monotonic()
            await _until(lambda: "fabric: closed" in rlog.read_text())
            assert time.monotonic() - t0 < 4.0
            (session,) = near.connected()
            proc.kill()
            t0 = time.monotonic()
            await _until(lambda: session.state == "closed")
            assert time.monotonic() - t0 < 4.0
    finally:
        for p in (probe, proc):
            if p is not None:
                await asyncio.to_thread(stop, p)


# -- GET /moq-fabric and /moq-fabric/events --------------------------------

@pytest.fixture
def short_dir():
    # macOS caps AF_UNIX paths near 104 bytes; pytest's tmp_path is longer.
    with tempfile.TemporaryDirectory(dir="/tmp") as d:
        yield d


def test_the_event_ring_keeps_the_latest_and_pages_by_seq():
    node = FabricNode(label="ring", event_ring=3)
    for i in range(5):
        node.record("note", i=i)
    assert [e["event_seq"] for e in node.events] == [3, 4, 5]
    assert node.events_dropped == 2 and node.event_seq == 5
    assert [e["i"] for e in node.events_since(0, 10)] == [2, 3, 4]
    assert [e["event_seq"] for e in node.events_since(3, 1)] == [4]
    assert node.events_since(5, 10) == []
    first = FabricNode(label="list")
    first.record("note")
    assert [e["event_seq"] for e in first.events_since(0, 10)] == [1]


@pytest.mark.asyncio
@_TRANSPORTS
async def test_control_readout_and_events(monkeypatch, short_dir, use_quic):
    monkeypatch.setattr(relay, "FABRIC_WITHDRAW_GRACE_S", 5.0)
    sock = os.path.join(short_dir, "relay.sock")
    server = await asyncio.start_unix_server(relay._on_control, path=sock)
    fport = free_udp_port()
    try:
        async with _relay(free_udp_port(), use_quic,
                          fabric_port=fport) as (fabric, connect):
            pub = FabricNode(label="pub", peers=[("127.0.0.1", fport)],
                             redial_interval=0.2, transit=True)
            far = FabricNode(label="far", peers=[("127.0.0.1", fport)],
                             redial_interval=60)
            async with pub, far:
                await _until(lambda: len(fabric.node.connected()) == 2
                             and pub.connected() and far.connected())
                sid = {s.remote.contact: s.id
                       for s in fabric.node.connected()}
                # video: fabric -> the relay's viewer; audio: a local
                # publisher -> the far node.
                video = pub.publish(NS, "video")
                await _until(lambda: fabric.covers(NS_T, b"video"))
                feeder = _Feeder({"video": video})
                local = await connect()
                t = PublishedTrack(local, namespace=NS, trackname="audio",
                                   object_size=200, group_size=5, rate=200)
                await t.publish(announce_namespace=False,
                                publish_track=True)
                await until_published(NS, ["audio"])
                try:
                    viewer = _Viewer(await connect())
                    await viewer.subscribe("video")
                    sink, through = _Sink(), _Sink()
                    far.pull(NS, "audio", sink)
                    # video also transits the relay to the far node.
                    far.pull(NS, "video", through)
                    await _until(lambda: len(viewer.got["video"]) > 10
                                 and len(sink.got) > 10
                                 and len(through.got) > 10)

                    status, rep = await _http(sock, "GET", "/moq-fabric")
                    assert status == 200
                    node = fabric.node
                    assert rep["start_unix_ns"] == node.start_unix_ns
                    assert rep["node_type"] == "edge"
                    peers = {r["contact"]: r for r in rep["peers"]}
                    # moq-fabric's meanings: configured, advertised, remote.
                    assert peers["far"]["metric"] == 0
                    assert peers["far"]["node_metric"] == node.local.metric
                    assert peers["far"]["remote_metric"] == far.local.metric
                    assert peers["far"]["node_type"] == "stub"
                    assert peers["pub"]["node_type"] == "edge"
                    assert peers["pub"]["remote_metric"] == pub.local.metric
                    assert pub.set_peer_metric("127.0.0.1", fport, 300)

                    async def remote_metric():
                        rep = (await _http(sock, "GET", "/moq-fabric"))[1]
                        return {r["contact"]: r for r in rep["peers"]}[
                            "pub"]["remote_metric"]
                    for _ in range(100):
                        if await remote_metric() == 300:
                            break
                        await asyncio.sleep(0.02)
                    assert await remote_metric() == 300
                    assert peers["pub"]["session"] == sid["pub"]
                    assert peers["pub"]["rx_objects"] > 10
                    assert peers["far"]["tx_objects"] > 10
                    tracks = {r["name"]: r for r in rep["tracks"]}
                    vhash = f"0x{track_hashes(NS_T, b'video').fullname:016x}"
                    assert tracks["video"]["fullname_hash"] == vhash
                    (row,) = [r for r in rep["transit"]
                              if r["fullname_hash"] == vhash]
                    assert row["streams"] > 0 and row["bytes"] > 0
                    (eg,) = row["egress"]
                    assert eg["session"] == sid["far"] and eg["bytes"] > 0
                    assert tracks["video"]["feed_session"] == sid["pub"]
                    assert tracks["video"]["objects_in"] > 10
                    assert tracks["video"]["served_to"] == []
                    (out,) = tracks["audio"]["served_to"]
                    assert out["session"] == sid["far"]
                    assert out["objects_sent"] > 10
                    assert tracks["audio"]["feed_session"] is None
                    anns = {r["name"]: r for r in rep["announces"]}
                    assert anns["video"]["state"] == "live"
                    assert anns["video"]["learned_on"] == [sid["pub"]]
                    assert anns["audio"]["state"] == "local"
                    subs = {(r["name"], r["source"]): r
                            for r in rep["subscribes"]}
                    far_id = relay.node_id_format(far.node_id)
                    assert subs[("audio", far_id)]["learned_on"] == [
                        sid["far"]]
                    assert rep["closed_sessions"] == []

                    q = (f"host={peers['far']['host']}"
                         f"&port={peers['far']['port']}")
                    assert (await _http(sock, "POST", "/moq-fabric/peer?"
                                        "op=metric&" + q + "&metric=300")
                            )[0] == 200
                    rows = {r["contact"]: r for r in (await _http(
                        sock, "GET", "/moq-fabric"))[1]["peers"]}
                    assert rows["far"]["metric"] == 300
                    assert rows["far"]["node_metric"] == 300
                    assert (await _http(sock, "POST", "/moq-fabric/peer?"
                                        "op=restart&" + q))[0] == 200
                    await _until(lambda: fabric.node.sessions[
                        sid["far"]].state == "closed")
                    pub.unpublish(video)
                    await _until(lambda: bool(fabric._expiring))

                    status, rep = await _http(sock, "GET", "/moq-fabric")
                    (closed,) = rep["closed_sessions"]
                    assert closed["session"] == sid["far"]
                    assert closed["contact"] == "far" and closed["reason"]
                    assert closed["tx_objects"] > 10
                    ann = next(r for r in rep["announces"]
                               if r["name"] == "video")
                    assert ann["state"] == "withdrawing"
                    assert 0 < ann["grace_s"] <= 5.0

                    status, page = await _http(
                        sock, "GET", "/moq-fabric/events?since=0")
                    assert status == 200
                    seqs = [e["event_seq"] for e in page["events"]]
                    assert seqs == list(range(1, len(seqs) + 1))
                    assert page["next"] == seqs[-1]
                    assert page["latest"] >= page["next"]
                    kinds = [e["kind"] for e in page["events"]]
                    for k in ("connected", "feed_moved", "hop_joined",
                              "sns_forwarded", "metric", "peer_op",
                              "hop_left", "closed"):
                        assert k in kinds, k
                    moved = next(e for e in page["events"]
                                 if e["kind"] == "feed_moved")
                    assert moved["session"] == sid["pub"]
                    assert moved["track"] == f"{NS}/video"
                    ops = [e["op"] for e in page["events"]
                           if e["kind"] == "peer_op"]
                    assert ops == ["metric", "restart"]
                    status, rest = await _http(
                        sock, "GET",
                        f"/moq-fabric/events?since={page['latest']}")
                    assert status == 200 and rest["events"] == []
                    assert page["start_unix_ns"] == node.start_unix_ns

                    # A restarted node's log starts again: the reader sees
                    # start_unix_ns change and goes back to since=0.
                    await relay._stop_fabric()
                    await relay._start_fabric(port=fport, bind="127.0.0.1",
                                              cert=CERT, key=KEY)
                    status, again = await _http(
                        sock, "GET",
                        f"/moq-fabric/events?since={page['latest']}")
                    assert status == 200
                    assert again["start_unix_ns"] > page["start_unix_ns"]
                    assert again["latest"] < page["latest"]
                    rep = (await _http(sock, "GET", "/moq-fabric"))[1]
                    assert rep["start_unix_ns"] == again["start_unix_ns"]
                    first = (await _http(sock, "GET",
                                         "/moq-fabric/events?since=0"))[1]
                    assert first["events"][0]["event_seq"] == 1
                    assert first["events"][0]["kind"] == "start"
                    assert (await _http(sock, "GET",
                                        "/moq-fabric/events?since=x")
                            )[0] == 400
                    _no_dups(viewer.got["video"])
                    _no_dups(sink.got)
                    _no_dups(through.got)
                finally:
                    await feeder.stop()
    finally:
        server.close()


# -- a path change at a group's start ------------------------------------

GROUP = 10


class _FarSink:
    """A fabric pull: (group, object) of each normal object, and the
    session each came on."""

    def __init__(self):
        self.got = []
        self.by_session = {}

    def on_object(self, where, obj):
        if obj.status == ObjectStatus.NORMAL:
            self.got.append((obj.group_id, obj.object_id))
            sid = where.session.id
            self.by_session[sid] = self.by_session.get(sid, 0) + 1

    def on_stream_end(self, session_id, stream_id, how):
        pass


def _exactly_once(got):
    """Every object from the first received to the last, once."""
    assert got, "no objects"
    dups = sorted({x for x in got if got.count(x) > 1})
    assert not dups, f"duplicates {dups[:10]}"
    first, last = min(got), max(got)
    have = set(got)
    missing = sorted((g, o) for g in range(first[0], last[0] + 1)
                     for o in range(GROUP)
                     if first <= (g, o) <= last and (g, o) not in have)
    assert not missing, f"missing {missing[:10]} of {len(got)}"


def _none_missing(got):
    """Every object at least once; a fabric pull does not merge copies."""
    _exactly_once(sorted(set(got)))


def _hook_group_starts(monkeypatch, at):
    """Call at(track_name, group) right after the relay's fan-out hands
    object 0 of a group to a fabric hop's lane, before the lane writes
    it."""
    offer = relay._RelayLane.offer

    def hooked(lane, item):
        queued = offer(lane, item)
        if (item[2] and item[5] == 0
                and isinstance(lane.d.session, FabricHop)):
            at(lane.track.key[1].decode(), item[0])
        return queued
    monkeypatch.setattr(relay._RelayLane, "offer", hooked)


@contextlib.asynccontextmanager
async def _triangle(use_quic, mid_names, subgroups=1, rate=RATE):
    """The relay under test (ingest, a local publisher of NAMES), mid
    (transit) and far, all peered; relay -- far at metric 500, so far's
    route goes through mid. far pulls NAMES, mid `mid_names`. Yields
    (fabric, far, far's sinks, flip), flip(direct) moving far's route."""
    pm, pf = free_udp_port(), free_udp_port()
    mid = FabricNode(label="mid", bind="127.0.0.1", port=pm, cert=CERT,
                     key=KEY, transit=True)
    far = FabricNode(label="far", bind="127.0.0.1", port=pf, cert=CERT,
                     key=KEY, peers=[("127.0.0.1", pm)],
                     redial_interval=0.2)
    async with mid, far:
        async with _relay(free_udp_port(), use_quic,
                          peers=[("127.0.0.1", pm), ("127.0.0.1", pf)]) as (
                fabric, connect):
            node = fabric.node
            await _until(lambda: len(node.connected()) == 2
                         and len(far.connected()) == 2
                         and len(mid.connected()) == 2)
            assert node.set_peer_metric("127.0.0.1", pf, 500)
            pub = await connect()
            for name in NAMES:
                t = PublishedTrack(pub, namespace=NS, trackname=name,
                                   object_size=200, group_size=GROUP,
                                   num_subgroups=subgroups, rate=rate)
                await t.publish(announce_namespace=False,
                                publish_track=True)
            await until_published(NS, NAMES)
            sinks = {n: _FarSink() for n in NAMES}
            for n in NAMES:
                far.pull(NS, n, sinks[n])
            for n in mid_names:
                mid.pull(NS, n, _FarSink())
            await _until(lambda: all(len(s.got) > 2 * GROUP
                                     for s in sinks.values()))

            def flip(direct):
                node.set_peer_metric("127.0.0.1", pf, 0 if direct else 500)
            yield fabric, far, sinks, flip


def _via(far, sinks, label):
    """Objects far received from the node labelled `label`."""
    sids = {s.id for s in far.sessions.values()
            if s.remote and s.remote.contact == label}
    return sum(n for s in sinks.values() for sid, n in s.by_session.items()
               if sid in sids)


@pytest.mark.asyncio
@pytest.mark.parametrize("mid_names", [("video",), ()],
                         ids=["shrink", "withdraw"])
@_TRANSPORTS
async def test_a_path_change_at_a_group_start_loses_no_object(
        monkeypatch, use_quic, mid_names):
    """The route moves onto the direct link just as the fan-out hands a
    group's object 0 to the old hop: mid keeps the track for its own
    viewer (its set shrinks) or not (it is withdrawn). far gets every
    object."""
    switch = {}

    def at(name, gid):
        if name == "video" and switch.get("at") == gid:
            del switch["at"]
            switch["flip"](True)
    _hook_group_starts(monkeypatch, at)
    async with _triangle(use_quic, mid_names) as (fabric, far, sinks, flip):
        assert _via(far, sinks, "mid") > 0
        switch["flip"] = flip
        switch["at"] = max(sinks["video"].got)[0] + 2
        await _until(lambda: "at" not in switch)
        direct = _via(far, sinks, fabric.node.local.contact)
        await _until(lambda: _via(far, sinks, fabric.node.local.contact)
                     > direct + 2 * GROUP)
        n0 = {n: len(s.got) for n, s in sinks.items()}
        await _until(lambda: all(len(s.got) > n0[n] + 2 * GROUP
                                 for n, s in sinks.items()))
        for s in sinks.values():
            _none_missing(s.got)


@pytest.mark.asyncio
@_TRANSPORTS
async def test_repeated_path_changes_near_group_starts(monkeypatch,
                                                       use_quic):
    """The route flips between the direct link and mid every third video
    group, at object 0's hand-off or just after it; mid keeps video for
    its own viewer, not audio. far gets every object of both."""
    flips = []
    state = {"direct": False, "next": None}

    def at(name, gid):
        if name != "video" or state["next"] is None or gid < state["next"]:
            return
        state["next"] = gid + 3
        state["direct"] = not state["direct"]
        if len(flips) % 2:
            asyncio.get_running_loop().call_soon(flip, state["direct"])
        else:
            flip(state["direct"])
        flips.append(gid)
    _hook_group_starts(monkeypatch, at)
    async with _triangle(use_quic, ("video",)) as (fabric, far, sinks,
                                                   flip):
        state["next"] = max(sinks["video"].got)[0] + 1
        await _until(lambda: len(flips) >= 12, timeout=20)
        state["next"] = None
        n0 = {n: len(s.got) for n, s in sinks.items()}
        await _until(lambda: all(len(s.got) > n0[n] + 2 * GROUP
                                 for n, s in sinks.items()))
        assert _via(far, sinks, "mid") > 0
        assert _via(far, sinks, fabric.node.local.contact) > 0
        for s in sinks.values():
            _none_missing(s.got)


@pytest.mark.asyncio
@pytest.mark.parametrize("subgroups", [1, 2])
@pytest.mark.parametrize("mid_names", [("video",), ()],
                         ids=["shrink", "withdraw"])
@_TRANSPORTS
async def test_a_path_change_inside_a_group_repeats_nothing_old(
        use_quic, mid_names, subgroups):
    """far gets every object, and nothing twice that arrived at the relay
    well before the change."""
    async with _triangle(use_quic, mid_names, subgroups, 50) as (
            fabric, far, sinks, flip):
        got, old = sinks["video"].got, set()
        cache = fabric.egress[(NS_T, b"video")].track._cache
        for direct in (True, False) * 2:
            n = len(got)
            await _until(lambda: len(got) > n + GROUP
                         and 6 <= got[-1][1] <= 8)
            g = got[-1][0]
            before = time.monotonic() - 2 * relay.LANE_MARK_S
            old |= {(c[0], c[2]) for c in cache.group(g) if c[8] < before}
            flip(direct)
            await _until(lambda: max(got)[0] >= g + 3)
        assert old
        assert _via(far, sinks, "mid") > 0
        assert _via(far, sinks, fabric.node.local.contact) > 0
        _none_missing(got)
        assert not {k for k in old if got.count(k) > 1}


# -- the group in flight on both sessions --------------------------------

@pytest.mark.parametrize("olds,since,elsewhere", [
    # (unsent since, can pass for, open streams, elsewhere already, keeps)
    ([(50.0, 0.01, {(7, 0)}, (), True)], 49.99, set()),
    ([(50.0, 0.01, {(7, 0)}, (), False)], 49.99, {(7, 0)}),
    ([(50.0, 0.01, {(7, 1)}, {(7, 0)}, False)], 49.99, {(7, 0), (7, 1)}),
    ([(50.0, 0.01, (), {(7, 0)}, True)], 49.99, {(7, 0)}),
    ([(48.5, 0.2, (), (), True), (50.0, 0.01, (), (), True)], 48.3, set()),
    ([(50.0, 0.01, {(7, 0)}, (), False), (50.0, 0.01, (), (), True)],
     49.99, set()),
], ids=["keeps", "withdrawn", "moved-again-withdrawn", "moved-again", "behind",
        "two-old-hops"])
def test_where_a_new_hop_takes_over(olds, since, elsewhere):
    hops = {i: SimpleNamespace(i=i, pass_s=lambda o=o: o[1])
            for i, o in enumerate(olds)}
    e = SimpleNamespace(
        hops=hops, ftrack=SimpleNamespace(origin=SimpleNamespace(
            sns={i: None for i, o in enumerate(olds) if o[4]})),
        track=SimpleNamespace(
            unsent_since=lambda hop: olds[hop.i][0],
            open_on=lambda hop: set(olds[hop.i][2]),
            find=lambda hop, _: SimpleNamespace(elsewhere=olds[hop.i][3])))
    got = relay._Fabric._handover(None, e, list(hops))
    assert got == (pytest.approx(since), elsewhere)


@pytest.mark.parametrize("lane,written,replaying,since", [
    (None, None, False, 100.0),
    (dict(), 99.0, False, 100.0),
    (dict(idle=False), 99.0, False, 99.0),
    (dict(idle=False), None, False, 90.0),
    (dict(idle=False), 91.0, False, 90.0),
    (dict(tx_bytes=1), 99.0, False, 99.5),
    (dict(tx_bytes=250), 99.0, False, 98.0),
    (dict(idle=False, tx_bytes=150), 99.0, False, 98.0),
    (dict(tx_bytes=9999), 99.0, False, 97.0),
    (dict(replay_bytes=9), 99.0, False, 90.0),
    (None, None, True, 90.0),
], ids=["nothing-sent", "idle", "queued", "first-queued", "end-of-replay",
        "last-in-transport", "more-in-transport", "both", "all-in-transport",
        "replay-queued", "replay-due"])
def test_what_has_left_for_a_hop(monkeypatch, lane, written, replaying,
                                 since):
    """The hop joined at 95, for what arrived from 90 on; it is 100 now and
    the last object written arrived at `written`. Four objects of 100
    bytes are cached."""
    if lane is not None:
        lane = SimpleNamespace(**{"idle": True, "tx_bytes": 0, "floor": None,
                                  "replay_bytes": 0,
                                  "_probe": lambda floor: None, **lane})
    d = SimpleNamespace(lane=lane, since=90.0, hop_at=95.0,
                        replaying=replaying)
    cache = relay._ObjectCache()
    for gid, oid, born in ((6, 8, 97.0), (6, 9, 98.0), (7, 0, 99.0),
                           (7, 1, 99.5)):
        cache.append(gid, 0, oid, bytes(100), None, 128, None, None, born,
                     100)
    hop = object()
    track = SimpleNamespace(find=lambda hop, _: d, _cache=cache,
                            _tx_born={id(hop): written})
    monkeypatch.setattr(relay, "time",
                        SimpleNamespace(monotonic=lambda: 100.0))
    assert relay._RelayedTrack.unsent_since(track, hop) == since


class _Mid(FabricNode):
    """A transit node that moves the route as the next video group
    arrives, on its first chunk. `case` says what becomes of the group:
    "overtaken", its data waits until the smaller set is applied;
    "both", it is forwarded whole; "reset" or "stall", its start is
    forwarded, then its stream to far is reset or written no more."""

    def arm(self, case, flip):
        self.case, self.flip = case, flip
        self.stream = self.group = self.egress_then = None
        self.held, self.done = [], False

    case = None

    def _on_stream_data(self, proto, event):
        first = False
        if self.case and self.stream is None and event.stream_id & 2:
            first = self._starts_video(proto, event)
        if (self.case == "overtaken" and not self.done and self.stream
                == (proto.session.id, event.stream_id)):
            self.held.append((proto, event))
        else:
            super()._on_stream_data(proto, event)
        if first:
            self.flip()
        if self.stream is not None and not self.done:
            self._applied()

    def _starts_video(self, proto, event):
        key = (proto.session.id, event.stream_id)
        if key in self.transit._in:
            return False
        hdr, at = parse_data_header(bytes(event.data))
        if hdr.fullname_hash != track_hashes(NS_T, b"video").fullname:
            return False
        (obj, *_) = SubgroupReader().feed(bytes(event.data)[at:])
        assert obj.object_id == 0
        self.stream, self.group = key, obj.group_id
        self.sns = (proto.session.id, hdr.sns_id)
        return True

    def _applied(self):
        """Once the ingress set holds this node only."""
        ing = self.transit.ingress[self.sns]
        if ing.sns.nodes != (self.node_id,):
            return
        self.done = True
        self.egress_then = [(eg.drain, len(eg.streams))
                            for eg in ing.egress.values()]
        for eg in ing.egress.values():
            for out in eg.streams.values():
                if self.case == "reset":
                    out.reset(0)
                elif self.case == "stall":
                    out.ended = True
        for proto, event in self.held:
            super()._on_stream_data(proto, event)


@contextlib.asynccontextmanager
async def _far_viewer(tmp_path, use_quic, mid, pm, rate, subgroups=1):
    """The relay under test with a local publisher of NAMES, `mid` on port
    `pm`, and a relay process far with a viewer; far's route goes through
    mid, which pulls NAMES too. Yields (fabric, viewer, mid's sinks, flip),
    flip(direct) moving far's route."""
    pf, port = free_udp_port(), free_udp_port()
    log = tmp_path / "far.log"
    async with mid:
        proc = spawn("moq_interop_relay", "--bind", "127.0.0.1", "--port",
                     port, "--dual", "--cert", CERT, "--key", KEY,
                     "--peer-port", pf, "--peer", f"127.0.0.1:{pm}",
                     "--node-id", "far", log=log)
        try:
            await asyncio.to_thread(wait_for, log, "Listening on", proc)
            async with _relay(free_udp_port(), use_quic,
                              peers=[("127.0.0.1", pm),
                                     ("127.0.0.1", pf)]) as (
                    fabric, connect):
                node = fabric.node
                await _until(lambda: len(node.connected()) == 2
                             and len(mid.connected()) == 2)

                def flip(direct):
                    return node.set_peer_metric("127.0.0.1", pf,
                                                0 if direct else 500)
                assert flip(False)
                pub = await connect()
                for name in NAMES:
                    t = PublishedTrack(pub, namespace=NS, trackname=name,
                                       object_size=200, group_size=GROUP,
                                       num_subgroups=subgroups, rate=rate)
                    await t.publish(announce_namespace=False,
                                    publish_track=True)
                await until_published(NS, NAMES)
                for n in NAMES:
                    await asyncio.to_thread(wait_for, log, f"{NS}/{n}", proc)
                mids = {n: _FarSink() for n in NAMES}
                for n in NAMES:
                    mid.pull(NS, n, mids[n])
                client = MOQTClient("127.0.0.1", port, path="/",
                                    use_quic=use_quic, verify_tls=False,
                                    supported_drafts=18)
                async with client.connect() as s:
                    await s.client_session_init()
                    viewer = _Viewer(s)
                    for n in NAMES:
                        await viewer.subscribe(n)
                    await _until(lambda: all(len(v) > GROUP for v in
                                             viewer.got.values()))
                    yield fabric, viewer, mids, flip
        finally:
            await asyncio.to_thread(stop, proc)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["overtaken", "both", "reset", "stall"])
@_TRANSPORTS
async def test_the_group_in_flight_reaches_far_viewers_once(
        monkeypatch, tmp_path, case, use_quic):
    """mid keeps both tracks for its own viewers, so the route change
    shrinks its sets. Whatever reaches far of the group in flight through
    mid, far's viewers get every object once, and so do mid's."""
    monkeypatch.setattr(edge, "PASS_MIN_S", 0.1)
    pm = free_udp_port()
    mid = _Mid(label="mid", bind="127.0.0.1", port=pm, cert=CERT, key=KEY,
               transit=True)
    async with _far_viewer(tmp_path, use_quic, mid, pm, 50) as (
            fabric, viewer, mids, flip):
        mid.arm(case, lambda: flip(True))
        await _until(lambda: mid.done)
        assert mid.egress_then == (
            [] if case == "overtaken" else [(True, 1)])
        await _until(lambda: all(max(v)[0] >= mid.group + 3
                                 for v in viewer.got.values()))
        for n in NAMES:
            _exactly_once(viewer.got[n])
            _exactly_once(mids[n].got)
            assert viewer.done[n] is None
        e = fabric.egress[(NS_T, b"video")]
        (hop,) = [h for h in e.hops.values()
                  if fabric.node.sessions[h.session_id].remote.contact
                  == "far"]
        born = next(c[8] for c in e.track._cache.group(mid.group)
                    if c[2] == 0)
        assert e.track.find(hop, None).since <= born


@pytest.mark.asyncio
@pytest.mark.parametrize("subgroups", [1, GROUP], ids=["one", "per-object"])
@_TRANSPORTS
async def test_far_viewers_get_each_object_once_across_path_changes(
        tmp_path, use_quic, subgroups):
    """One stream per group, or one per object, the route moving early and
    late in a group."""
    pm = free_udp_port()
    mid = FabricNode(label="mid", bind="127.0.0.1", port=pm, cert=CERT,
                     key=KEY, transit=True)
    async with _far_viewer(tmp_path, use_quic, mid, pm, RATE, subgroups) as (
            fabric, viewer, mids, flip):
        got = viewer.got["video"]
        for i in range(10):
            g, mid_got = max(got)[0], mids["video"].got
            await _until(lambda: max(got)[0] > g + 2)
            n = len(mid_got)
            while len(mid_got) < n + 1 + 2 * (i % 5):
                await asyncio.sleep(0)
            flip(i % 2 == 0)
        g = max(got)[0]
        await _until(lambda: all(max(v)[0] >= g + 4
                                 for v in viewer.got.values()))
        for n in NAMES:
            # Streams of the first and last groups can be cut by the join
            # and the end.
            first, last = min(viewer.got[n])[0], max(viewer.got[n])[0]
            _exactly_once([k for k in viewer.got[n] if first < k[0] < last])
            assert viewer.done[n] is None
