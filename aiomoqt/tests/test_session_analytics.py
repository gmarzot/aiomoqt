"""aiomoqt-relay --session-analytics: each session that subscribes to its
`.session/analytics` track gets Metric Reports about itself alone."""
import asyncio
import contextlib
import gc
import json
import re
import weakref
from collections import OrderedDict, deque
from types import SimpleNamespace

import pytest

from aiomoqt.messages import Fetch, Subscribe, TrackStatus
from aiomoqt.messages.namespace import (
    PublishNamespace, SubscribeNamespace, SubscribeTracks,
)
from aiomoqt.session_analytics import ANALYTICS_NAME, AnalyticsTrack
from aiomoqt.session_metrics import METRICS_NAME
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.track import SubscribedTrack
from aiomoqt.types import (
    STREAM_BAND_PADDING, GroupOrder, MOQTRequestError, RequestErrorCode,
)

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._procs import free_udp_port, stop, wait_for
from aiomoqt.tests.test_correlation_id import (
    _captured, _client, _files, _lane, _listed, _publish, _shown, _spawn_relay,
)
from aiomoqt.tests.test_request_admission import _refused, _session, _sub

_NS, _NAME = ANALYTICS_NAME
_DRAFTS = pytest.mark.parametrize("draft", [18, 20, 22])
_TRANSPORTS = pytest.mark.parametrize("use_quic", [True, False],
                                      ids=["quic", "wt"])


# -- the drafts' CDDL ---------------------------------------------------

def _uint(v):
    return type(v) is int and v >= 0


def _number(v):
    return type(v) in (int, float)


def _text(v):
    return type(v) is str


def _bool(v):
    return type(v) is bool


def _one_of(*values):
    return lambda v: v in values


def _matches(pattern):
    return lambda v: _text(v) and re.fullmatch(pattern, v) is not None


_COMMON = {"id": _text, "timestamp": _number, "sources": _uint,
           "observer": _one_of("self", "peer")}
_SETS = {
    "session": {
        "transportId": _text, "version": _text,
        "binding": _one_of("quic", "webtransport"),
        "state": _one_of("connecting", "established", "draining", "closed"),
        "setupTime": _number, "goawaysReceived": _uint,
        "correlationId": _text, "peerReporterId": _text,
        "sessionReference": _matches("([0-9a-f]{2}){8,32}")},
    "transport": {
        "sessionId": _text,
        **dict.fromkeys(("latestRtt", "minRtt", "smoothedRtt", "rttVar",
                         "availableBitrate", "cwndBlockedTime",
                         "flowBlockedTime"), _number),
        **dict.fromkeys(("bytesSent", "bytesReceived", "packetsSent",
                         "packetsReceived", "packetsLost", "cwnd",
                         "bytesInFlight", "streamsOpened", "streamsActive",
                         "datagramsSent", "datagramsReceived",
                         "datagramsLost"), _uint)},
    "subscription": {
        "namespace": lambda v: type(v) is list and all(map(_text, v)),
        "trackName": _text, "sessionId": _text, "trackId": _text,
        "requestId": _uint,
        "state": _one_of("pending", "active", "done", "error"),
        "forward": _bool, "priority": lambda v: _uint(v) and v <= 255,
        "groupOrder": _one_of("ascending", "descending"),
        "repairRequests": _uint, "lastForwardAge": _number,
        **dict.fromkeys(("objectsObserved", "objectsForwarded",
                         "bytesForwarded", "objectsDropped", "bytesDropped",
                         "queuedObjects", "queuedBytes"), _uint)},
}


def _check(value, required, optional=()):
    rules = {**required, **dict(optional)}
    assert set(required) <= set(value) <= set(rules), value
    for key, v in value.items():
        assert rules[key](v), (key, v)


def check_report(report):
    """`report` conforms to the CDDL and holds only the sets a relay may
    send its peer; returns them by type."""
    _check(report, {"version": _one_of("draft-00"),
                    "reporter": lambda v: type(v) is dict,
                    "generatedAt": _number, "sets": lambda v: type(v) is list},
           {"sequence": _uint})
    _check(report["reporter"], {"id": _text, "role": _one_of("relay")})
    by_type = {"session": [], "transport": [], "subscription": []}
    for s in report["sets"]:
        optional = {**_COMMON, **_SETS[s["type"]]}
        required = {k: optional.pop(k) for k in ("id", "timestamp")}
        _check(s, {"type": _text, **required}, optional)
        by_type[s["type"]].append(s)
    ids = [s["id"] for s in report["sets"]]
    assert len(set(ids)) == len(ids)
    (own,), (transport,) = by_type["session"], by_type["transport"]
    assert own["transportId"] == transport["id"]
    assert all(s["sessionId"] == own["id"]
               for s in [transport, *by_type["subscription"]])
    return by_type


def _watched(report):
    return sorted(("/".join(s["namespace"]), s["trackName"])
                  for s in check_report(report)["subscription"])


def _own(report):
    return check_report(report)["session"][0]


@pytest.mark.parametrize("change", [
    lambda r: r["sets"][0].update(extra=1),
    lambda r: r["sets"][0].update(sessionReference="AB" * 16),
    lambda r: r["sets"][1].update(bytesSent=-1),
    lambda r: r["sets"][1].update(cwnd=1.5),
    lambda r: r["sets"][1].pop("id"),
    lambda r: r["sets"].append({"type": "relay", "id": "x", "timestamp": 1}),
    lambda r: r.pop("generatedAt"),
])
def test_the_checker_rejects(change):
    report = AnalyticsTrack(_fake_session()).report(1000)
    check_report(report)
    change(report)
    with pytest.raises((AssertionError, KeyError)):
        check_report(report)


# -- admission ----------------------------------------------------------

def _serving(draft, on=True):
    s = _session(draft)
    s._session = SimpleNamespace(
        session_analytics=(lambda *_: []) if on else None)
    s._request_kinds = OrderedDict()
    s._subscribe_tracks_params = {}
    s._goaway_sent = s._draining = False
    s._analytics_track = None
    return s


@_DRAFTS
async def test_only_its_subscribe_is_admitted(draft):
    assert await _refused(_serving(draft),
                          _sub(1, ns=_NS, name=_NAME)) is None
    for s, msg in (
            (_serving(draft, on=False), _sub(1, ns=_NS, name=_NAME)),
            *((_serving(draft), m) for m in (
                _sub(1, ns=_NS, name=b""), _sub(1, ns=_NS, name=b"other"),
                _sub(1, ns=_NS, name=METRICS_NAME[1]),
                _sub(1, ns=(*_NS, b"x"), name=_NAME),
                _sub(1, ns=(b".",), name=_NAME),
                TrackStatus(request_id=1, track_namespace=_NS,
                            track_name=_NAME),
                Fetch(fetch_type=1, request_id=1, namespace=_NS,
                      track_name=_NAME, start_group=0, start_object=0,
                      end_group=1, end_object=0),
                PublishNamespace(request_id=1, namespace=_NS),
                SubscribeNamespace(request_id=1, namespace_prefix=_NS),
                SubscribeTracks(request_id=1, namespace_prefix=_NS)))):
        assert await _refused(s, msg) == RequestErrorCode.DOES_NOT_EXIST, msg


async def test_d16_does_not_serve_it():
    s = _serving(16)
    assert s._served_track(ANALYTICS_NAME, create=True) is None


async def test_a_joining_fetch_read_with_its_subscribe_is_the_tracks():
    s = _serving(18)
    s._published_tracks, s._requests = {}, {}
    s._peer_requests = {1: (Subscribe, ANALYTICS_NAME)}
    s._analytics_track = SimpleNamespace(_on_fetch="track")
    assert s._track_handler(Fetch(
        fetch_type=2, request_id=3, joining_request_id=1,
        joining_start=0)) == "track"


# -- the report ---------------------------------------------------------

def _fake_session(pq=None, algorithm="bbr", sets=(), **kw):
    return SimpleNamespace(**{
        "negotiated_draft": 22, "_is_wt": False, "_goaway_sent": False,
        "_path_stats": lambda: pq or {}, "correlation_id": None,
        "_session": SimpleNamespace(
            congestion_control_algorithm=algorithm,
            session_analytics=lambda *_: list(sets)), **kw})


_PQ = {"bytes_sent": 5000, "bytes_received": 700, "lost": 3, "sent": 90,
       "rtt_sample": 21000, "rtt_min": 20000, "rtt": 22000,
       "rtt_variant": 500, "cwin": 30000, "bytes_in_transit": 1200,
       "pacing_rate": 999999, "cc_param": 250000}


async def test_the_transport_set():
    pq = dict(_PQ)
    track = AnalyticsTrack(_fake_session(pq))
    (first,) = check_report(track.report(1000))["transport"]
    assert first == {
        "type": "transport", "id": "T1", "timestamp": 1000, "sessionId": "S1",
        "bytesSent": 5000, "bytesReceived": 700, "packetsLost": 3,
        "latestRtt": 0.021, "minRtt": 0.02, "smoothedRtt": 0.022,
        "rttVar": 0.0005, "cwnd": 30000, "bytesInFlight": 1200,
        "availableBitrate": 2000000}
    # Counters of a new path start over, under a new id.
    pq.update(bytes_sent=6000)
    assert check_report(track.report(2000))["transport"][0]["id"] == "T1"
    pq.update(bytes_sent=100, bytes_received=50, lost=0)
    assert check_report(track.report(3000))["transport"][0]["id"] == "T2"


async def test_what_is_not_measured_is_left_out():
    def transport(**kw):
        return check_report(AnalyticsTrack(
            _fake_session(**kw)).report(1))["transport"][0]
    assert set(transport()) == {"type", "id", "timestamp", "sessionId"}
    assert "availableBitrate" not in transport(pq=_PQ, algorithm="cubic")
    early = transport(pq={**_PQ, "rtt_sample": 0})
    assert not {"latestRtt", "minRtt", "smoothedRtt", "rttVar"} & set(early)
    assert "correlationId" not in _own(
        AnalyticsTrack(_fake_session()).report(1))


async def test_the_session_set():
    cid = b"\xab" * 8
    track = AnalyticsTrack(_fake_session(correlation_id=cid))
    own = _own(track.report(1))
    assert own["correlationId"] == cid.hex() and own["state"] == "established"
    assert re.fullmatch("[0-9a-f]{32}", own["sessionReference"])
    leaving = _own(AnalyticsTrack(_fake_session(_goaway_sent=True)).report(1))
    assert leaving["state"] == "draining"
    assert leaving["sessionReference"] != own["sessionReference"]


async def test_the_subscription_sets(monkeypatch):
    monkeypatch.setattr(relay, "QUEUED_BYTES_SCAN", 4)
    session = _fake_session()

    def sub(rid, key, lane=None, **kw):
        d = relay._Downstream(session, rid, rid, **kw)
        d.key, d.lane = key, lane
        return d
    items = [relay._item(1, True, 0, i, b"x" * n, None, 0, None, None)
             for i, n in enumerate((10, 20))]
    queue = deque([("CUT",), *items,
                   relay._item(1, True, 0, None, None, None, 0, "END", None)])
    video = sub(2, ((b"a", b"b"), b"video"), priority=7, forward=False,
                lane=_lane(items=queue, objects=2, shed=4, expired=1))
    video.group_order = GroupOrder.DESCENDING
    held = sub(4, ((b"a",), b"\xff"),
               _lane(items=deque(items * 3), objects=6))
    session._prio_holders = {("fetch", 1, 9): 0, video: 0, held: 0,
                             sub(6, ((b"a",), "new")): 0}
    sets = relay._subscription_sets(session, 5)
    common = {"type": "subscription", "timestamp": 5, "sessionId": "S1",
              "state": "active"}
    assert sets == [
        {**common, "id": "R2", "namespace": ["a", "b"], "trackName": "video",
         "requestId": 2, "forward": False, "priority": 7,
         "groupOrder": "descending", "objectsDropped": 5, "queuedObjects": 2,
         "queuedBytes": 30},
        # Neither a name that is not text nor a queue too long to add up.
        {**common, "id": "R4", "requestId": 4, "forward": True,
         "priority": 128, "objectsDropped": 0, "queuedObjects": 6},
        {**common, "id": "R6", "namespace": ["a"], "trackName": "new",
         "requestId": 6, "forward": True, "priority": 128,
         "objectsDropped": 0, "queuedObjects": 0, "queuedBytes": 0}]
    check_report(AnalyticsTrack(_fake_session(sets=sets)).report(5))


async def test_pacing():
    track = AnalyticsTrack(_fake_session())
    track.sent = 1
    waits = [track._next_interval() for _ in range(200)]
    assert 1 <= min(waits) < 1.2 and 1.8 < max(waits) <= 2
    track.sent = 2
    assert track._next_interval() == 1
    track._sets = 1024
    assert track._next_interval() > 10
    # Group IDs increase even if the clock steps back.
    track.report(1000)
    assert track._next_group() == 1000
    track.report(400)
    assert track._next_group() == 1001


async def test_one_unsent_report_at_a_time():
    track = AnalyticsTrack(_fake_session())
    for idle, held, takes in ((True, 0, True), (False, 0, False),
                              (True, 9, False)):
        out = SimpleNamespace(lanes=[SimpleNamespace(
            idle=idle, writer=SimpleNamespace(tx_queued=lambda h=held: h))])
        assert track._takes_object(out) is takes


# -- through the relay --------------------------------------------------

def _clear():
    for table in (relay._announced, relay._announce_requests, relay._tracks,
                  relay._track_subs, relay._ns_subs, relay._sessions):
        table.clear()


@contextlib.asynccontextmanager
async def _relay(monkeypatch, draft, use_quic, on=True):
    """A relay in this process and its connect(); every SUBSCRIBE its own
    handlers see, and so could pass on, is in connect.relayed."""
    monkeypatch.setattr(relay, "_session_analytics", on)
    relayed = []
    plain = relay._relay_subscribe

    async def seen(session, msg):
        relayed.append(tuple(msg.track_namespace))
        await plain(session, msg)
    monkeypatch.setattr(relay, "_relay_subscribe", seen)
    _clear()
    port = free_udp_port()
    server = relay._build_server("127.0.0.1", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()

    def connect():
        return _client(port, use_quic, draft)
    connect.relayed, connect.server = relayed, server
    try:
        yield connect
    finally:
        handle.close()
        _clear()


class _Viewer:
    """Follows its session's reports, and counts media objects."""

    def __init__(self, session):
        self.session = session
        self.reports, self.groups, self.priorities = [], [], set()
        self.media = 0
        self.track = None

    async def follow(self):
        self.track = SubscribedTrack(self.session, ".session", "analytics",
                                     on_object=self._report)
        await self.track.subscribe(timeout=5)
        return self

    def _report(self, msg, _size, _ts, group_id, _sg):
        if not msg.payload:
            return  # the group's end marker
        self.reports.append(json.loads(bytes(msg.payload)))
        self.groups.append(group_id)
        self.priorities.add(getattr(msg, "publisher_priority", None))

    def _object(self, *_):
        self.media += 1

    async def watch(self, ns, name="t"):
        track = SubscribedTrack(self.session, ns, name,
                                on_object=self._object)
        await track.subscribe(timeout=5)
        return track

    async def next(self, count=1):
        """`count` more reports; the newest."""
        want = len(self.reports) + count
        await _until(lambda: len(self.reports) >= want, 3 + 2 * count)
        return self.reports[-1]


async def _until(cond, timeout=6.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not cond():
        assert loop.time() < deadline, "timed out"
        await asyncio.sleep(0.02)


def _server_side(connect, viewer):
    """The relay's end of a viewer's session."""
    return next(s for s in connect.server._live
                if s.correlation_id == viewer.session.correlation_id)


@requires_certs
@_TRANSPORTS
@_DRAFTS
async def test_each_viewer_sees_its_own_session(monkeypatch, draft, use_quic):
    """Two viewers share one track and each has another of its own."""
    async with (_relay(monkeypatch, draft, use_quic) as connect,
                connect() as pub, connect() as s1, connect() as s2,
                connect() as s3):
        for ns in ("an/shared", "an/one", "an/two"):
            await _publish(pub, ns)
        one, two = _Viewer(s1), _Viewer(s2)
        for v, ns in ((one, "an/one"), (two, "an/two")):
            await v.follow()
            await v.watch("an/shared")
            last = await v.watch(ns)
        await asyncio.gather(one.next(3), two.next(3))
        for v, ns in ((one, "an/one"), (two, "an/two")):
            assert v.media > 0
            assert _watched(v.reports[-1]) == sorted(
                [(ns, "t"), ("an/shared", "t")])
            own = _own(v.reports[-1])
            assert own["correlationId"] == v.session.correlation_id.hex()
            assert own["version"] == f"draft-{draft}"
            assert own["binding"] == ("quic" if use_quic else "webtransport")
            transport = check_report(v.reports[-1])["transport"][0]
            assert transport["bytesSent"] > 0 and transport["smoothedRtt"] > 0
            # One report a group, a second or more apart.
            assert v.groups == [r["generatedAt"] for r in v.reports]
            assert all(b - a >= 990 for a, b in zip(v.groups, v.groups[1:]))
            assert [r["sequence"] for r in v.reports] == list(
                range(len(v.reports)))
            assert len({_own(r)["sessionReference"]
                        for r in v.reports}) == 1
        a, b = one.reports[-1], two.reports[-1]
        assert a["reporter"]["id"] != b["reporter"]["id"]
        for v, other in ((one, two), (two, one)):
            text = json.dumps(v.reports)
            assert _own(other.reports[-1])["sessionReference"] not in text
            assert other.session.correlation_id.hex() not in text
        assert "an/two" not in {n for r in one.reports for n, _ in _watched(r)}
        assert "an/one" not in {n for r in two.reports for n, _ in _watched(r)}
        # The session that does not subscribe has no track, timer or task.
        assert _server_side(connect, _Viewer(s3))._analytics_track is None
        # One subscription fewer.
        last.unsubscribe()
        await two.next(2)
        assert _watched(two.reports[-1]) == [("an/shared", "t")]
        # Not a track of the relay, and nobody upstream was asked for it.
        assert connect.relayed and _NS not in connect.relayed
        assert all(ns[:1] != _NS for ns, _ in relay._tracks)
        assert all(ns[:1] != _NS for ns in relay._announced)
        assert all(ns[:1] != _NS for i in relay._sessions.values()
                   for ns in i["ns"])
        rows = {r.get("correlation_id"): r for r in await relay._session_rows()}
        for v in (one, two):
            assert rows[v.session.correlation_id.hex()][
                "session_reference"] == _own(v.reports[-1])["sessionReference"]
        assert "session_reference" not in rows[pub.correlation_id.hex()]


@requires_certs
@_TRANSPORTS
@pytest.mark.parametrize("draft,on,name", [
    (16, True, "analytics"), (18, False, "analytics"), (20, False, "analytics"),
    (22, False, "analytics"), (18, True, "metrics"), (22, True, "other")])
async def test_a_refused_session_goes_on(monkeypatch, draft, on, name,
                                         use_quic):
    async with (_relay(monkeypatch, draft, use_quic, on) as connect,
                connect() as pub, connect() as session):
        await _publish(pub, "an/live")
        with pytest.raises(MOQTRequestError) as err:
            await session.subscribe(".session", name, wait_response=True)
        assert err.value.error_code == RequestErrorCode.DOES_NOT_EXIST
        viewer = _Viewer(session)
        await viewer.watch("an/live")
        await _until(lambda: viewer.media > 20)
        assert session._close_err is None
        assert _server_side(connect, viewer)._analytics_track is None


@requires_certs
@_TRANSPORTS
@_DRAFTS
async def test_pause_resume_unsubscribe(monkeypatch, draft, use_quic):
    async with (_relay(monkeypatch, draft, use_quic) as connect,
                connect() as session):
        v = await _Viewer(session).follow()
        await v.next(2)
        served = _server_side(connect, v)._analytics_track
        rid = v.track.request_id
        for forward in (0, 1):
            await session.request_update(rid, forward=forward,
                                         wait_response=True)
            if not forward:
                await _until(lambda: not served.ticking, 0.5)
                sent, seen = served.sent, len(v.reports)
                await asyncio.sleep(1.3)
                assert (served.sent, len(v.reports)) == (sent, seen)
        await v.next()
        # Flapping brings no more than one report a second.
        for _ in range(5):
            for forward in (0, 1):
                await session.request_update(rid, forward=forward,
                                             wait_response=True)
        await v.next()
        v.track.unsubscribe()
        await _until(lambda: not served.ticking, 0.5)
        sent = served.sent
        await asyncio.sleep(1.3)
        assert served.sent == sent
        reference = _own(v.reports[-1])["sessionReference"]
        again = await _Viewer(session).follow()
        assert _own(await again.next())["sessionReference"] == reference
        groups = v.groups + again.groups
        assert all(b - a >= 990 for a, b in zip(groups, groups[1:]))


@requires_certs
@_TRANSPORTS
@pytest.mark.parametrize("draft", [18, 22])
async def test_a_closed_session_leaves_nothing(monkeypatch, draft, use_quic):
    async with _relay(monkeypatch, draft, use_quic) as connect:
        async with connect() as session:
            v = await _Viewer(session).follow()
            await v.next()
            end = _server_side(connect, v)
            served = end._analytics_track
            assert served.ticking and served._out.lanes
            tasks = [served._production,
                     *(lane.task for lane in served._out.lanes)]
        await _until(lambda ts=tasks: all(t.done() for t in ts))
        assert end._analytics_track is None and not served.ticking
        sent = served.sent
        await asyncio.sleep(1.2)
        assert served.sent == sent
        gone = weakref.ref(served), weakref.ref(end)
        del served, tasks, end, v, session

        def freed():
            gc.collect()
            return gone[0]() is None and gone[1]() is None
        await _until(freed)


@requires_certs
@_TRANSPORTS
@pytest.mark.parametrize("draft", [18, 22])
async def test_reports_rank_below_media(monkeypatch, draft, use_quic):
    """The most urgent subscriber priority neither lifts the reports nor
    moves the media bands."""
    async with (_relay(monkeypatch, draft, use_quic) as connect,
                connect() as pub, connect() as session):
        await _publish(pub, "an/live")
        v = _Viewer(session)
        await v.watch("an/live")
        end = _server_side(connect, v)
        ranks = dict(end._prio_ranks)
        await session.subscribe(".session", "analytics", priority=0,
                                wait_response=True)
        await _until(lambda: end._analytics_track.sent)
        served = end._analytics_track
        assert end._prio_ranks == ranks and served.priority == 255
        assert [lane.writer.priority for lane in served._out.lanes] == [255]
        assert served._stream_band(end) == STREAM_BAND_PADDING - 1


@requires_certs
@pytest.mark.parametrize("draft", [18, 22])
async def test_discovery_does_not_show_it(monkeypatch, draft):
    async with (_relay(monkeypatch, draft, True) as connect,
                connect() as pub, connect() as viewer, connect() as finder):
        await _publish(pub, "an/live")
        v = await _Viewer(viewer).follow()
        await v.watch("an/live")
        await v.next()
        offered = []
        plain = relay._offer_track

        async def offer(session, track, key, request_id=None):
            offered.append(key)
            await plain(session, track, key, request_id)
        monkeypatch.setattr(relay, "_offer_track", offer)
        await finder.subscribe_tracks("an/live", wait_response=True)
        await _until(lambda: offered)
        assert offered == [((b"an", b"live"), b"t")]
        assert relay._known_namespaces(()) == [(b"an", b"live")]
        with pytest.raises(MOQTRequestError) as err:
            await finder.subscribe_tracks(".session", wait_response=True)
        assert err.value.error_code == RequestErrorCode.DOES_NOT_EXIST


# -- the relay's files and flag -----------------------------------------

def test_flag_and_config(tmp_path):
    assert relay.parse_args([]).session_analytics is False
    assert relay.parse_args(["--session-analytics"]).session_analytics is True
    path = tmp_path / "relay.toml"
    path.write_text("session-analytics = true\n")
    assert relay.parse_args(["--config", str(path)]).session_analytics is True


@requires_certs
async def test_the_reference_is_in_sessions_json_only(tmp_path):
    """An edge relay with an upstream, everything logged at TRACE."""
    origin_port, origin_root, origin = _spawn_relay(
        tmp_path, "origin", "--session-analytics")
    edge = None
    try:
        wait_for(origin_root / "out", "Listening on", origin)
        edge_port, edge_root, edge = _spawn_relay(
            tmp_path, "edge", "--session-analytics", "--upstream",
            f"moqt://127.0.0.1:{origin_port}")
        wait_for(edge_root / "out", "upstream connected", edge)
        with _captured() as lines:
            async with (_client(origin_port, True, 22) as pub,
                        _client(edge_port, True, 22) as s1,
                        _client(edge_port, False, 18) as s2):
                await _publish(pub, "an/live")
                viewers = [await _Viewer(s).follow() for s in (s1, s2)]
                for v in viewers:
                    await v.watch("an/live")
                await asyncio.gather(*(v.next(2) for v in viewers))
                want = {v.session.correlation_id.hex():
                        _own(v.reports[-1])["sessionReference"]
                        for v in viewers}
                for _ in range(100):
                    rows = await _listed(edge_root, 2)
                    got = {r.get("correlation_id"): r["session_reference"]
                           for r in rows if "session_reference" in r}
                    if got == want:
                        break
                    await asyncio.sleep(0.2)
                assert got == want
                status = json.loads(
                    (edge_root / "status/status.json").read_text())
                assert {t["namespace"] for t in status["tracks"]} == {
                    "an/live"}
                upstream = await _listed(origin_root, 2)
                assert not any("session_reference" in r for r in upstream)
    finally:
        if edge is not None:
            stop(edge)
        stop(origin)
    texts = {**_files(edge_root), **_files(origin_root),
             "clients": "\n".join(m for _, m in lines)}
    assert {"status.json", "relay.log", "out"} <= {
        p.name for p in texts if p != "clients"}
    for cid, reference in want.items():
        for where, text in texts.items():
            assert not _shown(text, bytes.fromhex(reference)), where
            assert reference[:8].encode().hex() not in text, where
            assert not _shown(text, bytes.fromhex(cid)), where
    origin_text = "".join(_files(origin_root).values())
    assert "analytics" not in origin_text.replace("session_analytics", "")
