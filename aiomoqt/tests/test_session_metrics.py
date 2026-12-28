"""The `.session` metrics track (d22 §6.5, d18 §3.2.2): each end serves
its own view of a direct session once a second while the peer is
subscribed, opt-in, d18+; every other `.session` request is refused."""
import asyncio
import contextlib
from collections import OrderedDict
from types import SimpleNamespace

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.messages import Fetch, TrackStatus
from aiomoqt.messages.namespace import (
    PublishNamespace, SubscribeNamespace, SubscribeTracks,
)
from aiomoqt.server import MOQTServer
from aiomoqt.session_metrics import (METRICS_NAME, SNAPSHOT_FIELDS, _Rates,
                                     snapshot)
from aiomoqt.track import PublishedTrack, SubscribedTrack
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.types import MOQTMessageType, MOQTRequestError, RequestErrorCode

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests.test_request_admission import _refused, _session, _sub

_BASE_PORT = 35600
_NS = "metrics/test"
_TRANSPORTS = pytest.mark.parametrize("use_quic", [True, False],
                                      ids=["quic", "wt"])
_MNS, _MNAME = METRICS_NAME


def _port(case: int, draft: int, use_quic: bool) -> int:
    return (_BASE_PORT + 10 * case + (draft - 16) // 2
            + (0 if use_quic else 5))


class _Media(PublishedTrack):
    """Groups of 10 small objects at about 200/s."""

    async def produce(self, out):
        group = 0
        while True:
            for oid in range(10):
                await out.write(group, oid, bytes(self.object_size),
                                group_start=oid == 0)
                await asyncio.sleep(0.005)
            group += 1


class _Pair:
    client = server = media = None

    def __init__(self):
        self.received = 0

    def on_media(self, *_):
        self.received += 1


@contextlib.asynccontextmanager
async def _pair(port, draft, use_quic, client_metrics=True,
                server_metrics=True):
    """Client publishes `_NS`/video; the server subscribes to it. Yields
    a _Pair with media flowing client -> server."""
    pair = _Pair()
    peer = asyncio.get_running_loop().create_future()

    async def _on_publish_namespace(session, msg):
        session.publish_namespace_ok(msg)
        if not peer.done():
            peer.set_result(session)

    server = MOQTServer(host="localhost", port=port, certificate=CERT,
                        private_key=KEY, path="/", use_quic=use_quic,
                        supported_drafts=draft,
                        session_metrics=server_metrics)
    server.register_handler(MOQTMessageType.PUBLISH_NAMESPACE,
                            _on_publish_namespace)
    handle = await server.serve()
    client = MOQTClient("localhost", port, path="/", use_quic=use_quic,
                        verify_tls=False, supported_drafts=draft,
                        session_metrics=client_metrics)
    try:
        async with client.connect() as session:
            await session.client_session_init()
            pair.client = session
            pair.media = _Media(session, namespace=_NS, trackname="video",
                                object_size=64)
            pair.media.attach()
            await session.publish_namespace(namespace=_NS,
                                            wait_response=True)
            pair.server = await asyncio.wait_for(peer, 5.0)
            await SubscribedTrack(pair.server, _NS, "video",
                                  on_object=pair.on_media).subscribe()
            yield pair
    finally:
        handle.close()


async def _until(cond, timeout=6.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not cond():
        if asyncio.get_running_loop().time() > deadline:
            return False
        await asyncio.sleep(0.05)
    return True


async def _refusal(request) -> int:
    with pytest.raises(MOQTRequestError) as err:
        await request
    return err.value.error_code


# -- admission ---------------------------------------------------------

def _serving(draft, on=True):
    s = _session(draft)
    s._session = type("Peer", (), {"session_metrics": on})()
    s._request_kinds = OrderedDict()
    s._subscribe_tracks_params = {}
    s._goaway_sent = s._draining = False
    return s


@pytest.mark.parametrize("draft", [18, 20, 22])
async def test_metrics_subscribe_is_admitted_when_on(draft):
    s = _serving(draft)
    assert await _refused(s, _sub(1, ns=_MNS, name=_MNAME)) is None
    assert s._peer_requests[1][1] == METRICS_NAME


@pytest.mark.parametrize("draft", [18, 22])
async def test_metrics_subscribe_does_not_exist_when_off(draft):
    assert await _refused(_serving(draft, on=False),
                          _sub(1, ns=_MNS, name=_MNAME)) == \
        RequestErrorCode.DOES_NOT_EXIST


@pytest.mark.parametrize("msg", [
    _sub(1, ns=_MNS, name=b""),
    _sub(1, ns=_MNS, name=b"other"),
    _sub(1, ns=(*_MNS, b"x"), name=_MNAME),
    _sub(1, ns=(b".",), name=_MNAME),
    TrackStatus(request_id=1, track_namespace=_MNS, track_name=_MNAME),
    Fetch(fetch_type=1, request_id=1, namespace=_MNS, track_name=_MNAME,
          start_group=0, start_object=0, end_group=1, end_object=0),
    PublishNamespace(request_id=1, namespace=_MNS),
    SubscribeNamespace(request_id=1, namespace_prefix=_MNS),
    SubscribeTracks(request_id=1, namespace_prefix=_MNS),
], ids=["empty-name", "unknown-name", "longer-namespace", "dot",
        "track-status", "fetch", "publish-namespace", "subscribe-namespace",
        "subscribe-tracks"])
@pytest.mark.parametrize("draft", [18, 22])
async def test_other_session_requests_still_do_not_exist(draft, msg):
    assert await _refused(_serving(draft), msg) == \
        RequestErrorCode.DOES_NOT_EXIST


async def test_d16_ignores_the_option():
    s = _serving(16)
    assert await _refused(s, _sub(1, ns=_MNS, name=_MNAME)) is None
    assert s._served_track(METRICS_NAME, create=True) is None
    assert s.metrics_snapshot() is None


# -- loopback ----------------------------------------------------------

def _good(snaps, draft):
    return [s for s in snaps if s.get("rtt_us", 0) > 0
            and s.get("draft") == draft]


@requires_certs
@_TRANSPORTS
@pytest.mark.parametrize("draft", [18, 20, 22])
async def test_both_ends_see_each_others_view(draft, use_quic):
    async with _pair(_port(0, draft, use_quic), draft, use_quic) as p:
        p.server.set_metrics_source(
            lambda: {"objects_received": p.received, "draft": "app"})
        p.client.set_metrics_source(lambda: 1 / 0)
        at_server, at_client = [], []
        await p.server.subscribe_peer_metrics(at_server.append)
        await p.client.subscribe_peer_metrics(at_client.append)
        assert await _until(lambda: len(_good(at_server, draft)) >= 2
                            and len(_good(at_client, draft)) >= 2), \
            (at_server, at_client)
        transport = "quic" if use_quic else "webtransport"
        for snap in at_server + at_client:
            assert snap["transport"] == transport
            assert set(snap) >= {"t_ms", "rtt_min_us", "cwnd_bytes",
                                 "bytes_sent", "bytes_received"}
            assert "pto_count" not in snap and "retransmits" not in snap
        # The client publishes the media: send counters in its view only.
        assert at_server[-1]["objects_sent"] > 0
        assert "objects_sent" not in at_client[-1]
        assert "send_rate_bps" in at_server[-1]
        # App keys merge but never replace the session's.
        assert at_client[-1]["draft"] == draft
        assert at_client[-1]["objects_received"] > 0
        before = p.received
        assert await _until(lambda: p.received > before + 20)
        local = p.client.metrics_snapshot()
        assert local["rtt_us"] > 0 and list(local)[:3] == list(
            SNAPSHOT_FIELDS[:3])
        # The metrics track is no published track of the session.
        assert METRICS_NAME not in p.server._published_tracks
        assert _MNS not in p.server._our_namespaces()
        with pytest.raises(ValueError):
            p.client.publish_namespace(".session")
        with pytest.raises(ValueError):
            await PublishedTrack(p.client, ".session",
                                 "metrics").publish()


@requires_certs
@_TRANSPORTS
@pytest.mark.parametrize("draft", [18, 22])
async def test_a_peer_without_it_refuses_and_media_goes_on(draft, use_quic):
    async with _pair(_port(1, draft, use_quic), draft, use_quic,
                     server_metrics=False) as p:
        got = []
        code = await _refusal(p.client.subscribe_peer_metrics(got.append))
        assert code == RequestErrorCode.DOES_NOT_EXIST
        assert p.server._metrics_track is None
        before = p.received
        assert await _until(lambda: p.received > before + 20)
        assert got == [] and p.client._close_err is None
        assert p.server._close_err is None


@requires_certs
@_TRANSPORTS
@pytest.mark.parametrize("draft", [18, 22])
async def test_nothing_is_sent_unsubscribed(draft, use_quic):
    async with _pair(_port(2, draft, use_quic), draft, use_quic) as p:
        await asyncio.sleep(1.2)
        assert p.server._metrics_track is None
        got = []
        track = await p.client.subscribe_peer_metrics(got.append)
        assert await _until(lambda: len(got) >= 2)
        served = p.server._metrics_track
        assert served.ticking
        track.unsubscribe()
        assert await _until(lambda: not served.ticking, timeout=2.0)
        sent, seen = served.sent, len(got)
        await asyncio.sleep(1.5)
        assert served.sent == sent and len(got) == seen
        # A new subscription restarts it.
        again = []
        await p.client.subscribe_peer_metrics(again.append)
        assert await _until(lambda: len(again) >= 1)


@requires_certs
@_TRANSPORTS
async def test_d16_option_does_nothing(use_quic):
    async with _pair(_port(3, 16, use_quic), 16, use_quic) as p:
        assert await p.client.subscribe_peer_metrics(lambda s: None) is None
        assert p.client.metrics_snapshot() is None
        with pytest.raises(MOQTRequestError):
            await p.client.subscribe(".session", "metrics",
                                     wait_response=True)
        assert p.server._metrics_track is None


@requires_certs
@pytest.mark.parametrize("draft", [18, 22])
async def test_a_relay_refuses_and_does_not_forward(draft):
    relay._announced.clear()
    relay._tracks.clear()
    port = _port(4, draft, True)
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=True, draft=draft)
    handle = await server.serve()
    try:
        pub = MOQTClient("localhost", port, path="/", use_quic=True,
                         verify_tls=False, supported_drafts=draft,
                         session_metrics=True)
        async with pub.connect() as pub_session:
            await pub_session.client_session_init()
            await pub_session.publish_namespace(namespace=_NS,
                                                wait_response=True)
            sub = MOQTClient("localhost", port, path="/", use_quic=True,
                             verify_tls=False, supported_drafts=draft,
                             session_metrics=True)
            async with sub.connect() as sub_session:
                await sub_session.client_session_init()
                code = await _refusal(
                    sub_session.subscribe_peer_metrics(lambda s: None))
                assert code == RequestErrorCode.DOES_NOT_EXIST
                await asyncio.sleep(0.3)
                assert pub_session._metrics_track is None
                assert sub_session._close_err is None
    finally:
        handle.close()
        relay._announced.clear()
        relay._tracks.clear()


# -- tools: pub_media dials sub_media, both with --session-metrics -------

async def _tools(monkeypatch, port, draft, use_quic, pub_argv, sub_argv,
                 seconds=4):
    """sub_media listening, pub_media dialing it; sub_media's exit code.
    pub_media redials once sub_media is gone, until cancelled."""
    from aiomoqt.tests.test_pub_media_frindell import _argv
    from aiomoqt.tools import pub_media, sub_media
    ns = f"metrics/{port}"
    sub_args = _argv(monkeypatch, "sub_media", "-Q" if use_quic else "-W",
                     "-p", str(port), "--cert", CERT, "--key", KEY,
                     "-N", ns, "--session-metrics", "-t", str(seconds),
                     *sub_argv)
    scheme = "moqt" if use_quic else "https"
    pub_args = _argv(monkeypatch, "pub_media", f"{scheme}://localhost:{port}/",
                     "-k", "--draft", str(draft), "-N", ns, "--pub-ns",
                     "--session-metrics", "-t", str(seconds + 10),
                     "--reconnect", *pub_argv)
    async def _pub():
        # Its source can end after sub_media closed: exit 69, not a crash.
        with contextlib.suppress(SystemExit):
            await pub_media.run(pub_args)
    sub = asyncio.ensure_future(sub_media.run(sub_args))
    await asyncio.sleep(1.0)
    pub = asyncio.ensure_future(_pub())
    try:
        return await asyncio.wait_for(sub, seconds + 20)
    finally:
        pub.cancel()
        with contextlib.suppress(BaseException):
            await pub


@requires_certs
@pytest.mark.parametrize("draft,use_quic", [(22, True), (18, False)],
                         ids=["d22-quic", "d18-wt"])
async def test_tools_report_both_views(monkeypatch, capsys, tmp_path, draft,
                                       use_quic):
    import csv
    import json
    report = tmp_path / "rx.csv"
    rc = await _tools(monkeypatch, _port(5, draft, use_quic), draft,
                      use_quic, ["--stats-json", "--stats", "1"],
                      ["--analyze", "-i", "1", "--report", str(report)])
    assert rc == 0
    with report.open() as fh:
        rows = list(csv.DictReader(fh))
    assert rows
    assert any(r["local_rtt_us"] and int(r["local_rtt_us"]) > 0
               for r in rows), rows
    assert any(r["peer_objects_sent"] and int(r["peer_objects_sent"]) > 0
               for r in rows), rows
    assert all(r["local_draft"] == str(draft) for r in rows)
    assert int(rows[-1]["local_objects_received"]) > 0
    events = [json.loads(ln[5:]) for ln in capsys.readouterr().out.splitlines()
              if ln.startswith("@mtt ")]
    seen = [e for e in events if e["event"] == "session_metrics"
            and (e["local"] or {}).get("rtt_us", 0) > 0 and e["peer"]]
    assert len(seen) >= 2, events
    assert seen[-1]["peer"]["objects_received"] > 0
    assert seen[-1]["local"]["objects_sent"] > 0


@requires_certs
async def test_ts_report_lines_nest_both_views(monkeypatch, tmp_path):
    import json
    from aiomoqt.tests.test_msfts import gop_stream
    from aiomoqt.tests.test_pub_media_mtt import _paced_fifo
    data, _ = gop_stream(12, frames=10, lead=False)
    report = tmp_path / "rx.jsonl"
    rc = await _tools(monkeypatch, _port(6, 22, True), 22, True,
                      ["--ts", _paced_fifo(tmp_path, data, 4), "--msfts"],
                      ["--ts-out", str(tmp_path / "out.ts"), "--analyze",
                       "-i", "1", "--report", str(report)])
    assert rc == 0
    lines = [json.loads(ln) for ln in report.read_text().splitlines()]
    assert lines and all("session_metrics" in x for x in lines)
    # Rows written after the session closed carry no path stats.
    live = [x["session_metrics"] for x in lines
            if (x["session_metrics"]["local"] or {}).get("rtt_us")
            and x["session_metrics"]["peer"]]
    assert live, "no report line from a live session"
    assert live[-1]["local"]["rtt_us"] > 0
    assert live[-1]["local"]["objects_received"] > 0
    # The publisher has no send counters once its tracks have ended.
    assert max(x["peer"].get("objects_sent", 0) for x in live) > 0


async def test_sub_media_metrics_follow_a_returning_publisher():
    from aiomoqt.tools.sub_media import _SessionMetrics

    class _Stub:
        def __init__(self):
            self.source = None
            self.followed = asyncio.Event()

        def set_metrics_source(self, fn):
            self.source = fn

        async def subscribe_peer_metrics(self, on_snapshot):
            on_snapshot({"t_ms": 1})
            self.followed.set()
            await asyncio.Event().wait()

        def metrics_snapshot(self):
            return {"t_ms": 2}

    def hook():
        return {}
    first, back = _Stub(), _Stub()
    metrics = _SessionMetrics(first, hook)
    metrics.start()
    await asyncio.wait_for(first.followed.wait(), 2)
    old = metrics._task
    metrics.rebind(back)
    await asyncio.wait_for(back.followed.wait(), 2)
    assert metrics.session is back and back.source is hook
    assert old.cancelling() or old.cancelled()
    assert metrics.nested() == {"local": {"t_ms": 2}, "peer": {"t_ms": 1}}
    metrics.close()


@pytest.mark.parametrize("pq, mtu", [({"send_mtu": 1440, "rtt": 900}, 1440),
                                     ({"rtt": 900}, None)],
                         ids=["reported", "absent"])
def test_the_snapshot_has_the_send_mtu_aiopquic_reports(pq, mtu):
    session = SimpleNamespace(
        _path_stats=lambda: pq, negotiated_draft=22, _is_wt=False,
        _metrics_track=None, _analytics_track=None, _requests={},
        _published_tracks={})
    snap = snapshot(session, _Rates())
    assert snap.get("send_mtu") == mtu and snap["rtt_us"] == 900
