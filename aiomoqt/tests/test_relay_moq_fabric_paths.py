"""aiomoqt-relay's fabric paths: a direct peer removed or restarted while
the relay's subscribers watch a track loses no more than what was in
flight on the closed session; an on-path relay stopping likewise.
Two tracks on one session, over raw QUIC and WebTransport; every case
counts objects and duplicates."""
import asyncio
import contextlib

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.moq_fabric import FabricNode
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.track import PublishedTrack, SubscribedTrack

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._procs import free_udp_port, spawn, stop, wait_for
from aiomoqt.tests.test_relay_moq_fabric import _reset, _until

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
