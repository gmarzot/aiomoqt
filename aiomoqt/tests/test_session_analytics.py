"""aiomoqt-relay --session-analytics: each session that subscribes to its
`.session/analytics` track gets Metric Reports about itself alone."""
import asyncio
import contextlib
import gc
import importlib
import json
import math
import random
import re
import socket
import weakref
from collections import OrderedDict, deque
from types import SimpleNamespace

import pytest

from aiomoqt.messages import (
    Fetch, RequestError, Subscribe, SubscribeOk, TrackStatus,
)
from aiomoqt.protocol import _MOQTSessionMixin
from aiomoqt.messages.namespace import (
    PublishNamespace, SubscribeNamespace, SubscribeTracks,
)
from aiomoqt.delivery import StreamMapping, SubgroupDelivery
from aiomoqt.media.analytics import request_sets
from aiomoqt.request_stats import RESPONSE_TIME_BOUNDS, RequestStats
from aiomoqt.server import MOQTServer
from aiomoqt.session_analytics import (
    ANALYTICS_NAME, RELAY_VIEW_SETS, REPORT_INTERVAL_S, AnalyticsOffer,
    AnalyticsTrack, SessionAnalytics, _DATAGRAM_HEADER, _encode,
)
from aiomoqt.session_metrics import METRICS_NAME, MetricsTrack, ReportScheduler
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.track import PublishedTrack, SubscribedTrack
from aiomoqt.types import (
    STREAM_BAND_PADDING, GroupOrder, MOQTRequestError, MOQTStreamStopped,
    ParamType, RequestErrorCode,
)

from aiomoqt.tests import _report_cddl as cddl
from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._procs import free_udp_port, stop, wait_for
from aiomoqt.tests.test_fanout import _Session as _Recording
from aiomoqt.tests.test_session_uid import (
    _captured, _client, _files, _lane, _listed, _publish, _shown, _spawn_relay,
)
from aiomoqt.tests.test_request_admission import _refused, _session, _sub

_NS, _NAME = ANALYTICS_NAME
_DRAFTS = pytest.mark.parametrize("draft", [18, 20, 22])
_TRANSPORTS = pytest.mark.parametrize("use_quic", [True, False],
                                      ids=["quic", "wt"])


# -- the drafts' CDDL ---------------------------------------------------

def check_shape(report):
    """A client's report on its own track conforms to -00."""
    cddl.check(report, cddl.API)


def check_report(report, reporter=cddl.RELAY_SESSION):
    """`report` conforms to -00 and holds only the sets of one session;
    returns them by type."""
    cddl.check(report, reporter)
    by_type = {"session": [], "transport": [], "subscription": [],
               "requests": [], "outbound-track": [], "inbound-track": []}
    for s in report["sets"]:
        by_type[s["type"]].append(s)
    (own,) = by_type["session"]
    # Beside the path's, those of paths gone, ended.
    assert sum(not s.get("ended") for s in by_type["transport"]) <= 1
    if by_type["transport"]:
        assert own["transportId"] == by_type["transport"][0]["id"]
    else:
        assert "transportId" not in own
    tracks = by_type["outbound-track"] + by_type["inbound-track"]
    assert all(s["sessionId"] == own["id"]
               for s in by_type["transport"] + by_type["subscription"]
               + by_type["requests"] + tracks)
    n = own["id"].split(":")[1]
    for s in by_type["subscription"]:
        assert s["id"] == f"subscription:{n}:{s['requestId']}", s
        if "trackId" in s:
            kind = s["trackId"].rsplit(":", 2)[0]
            assert s["trackId"] == f"{kind}:{n}:{s['requestId']}", s
        # Only in a final set.
        assert s.get("ended") or not {"errorCode", "reason"} & set(s), s
    # A subscription's track set is in the same report, ended with it.
    ended = {s["id"]: s.get("ended", False) for s in tracks}
    for s in by_type["subscription"]:
        if s.get("trackId") in ended:
            assert ended[s["trackId"]] == s.get("ended", False), s
    for s in by_type["requests"]:
        n = own["id"].split(":")[1]
        assert s["id"] == f"requests:{n}:{s['kind']}:{s['direction']}"
        assert s["count"] == (s["succeeded"] + s["failed"] + s["cancelled"]
                              + s["active"]), s
        assert sum(n for _, n in s.get("errorCodes", ())) <= s["failed"], s
    return by_type


def _watched(report):
    """The tracks of the live subscriptions the relay serves."""
    return sorted(("/".join(s["namespace"]), s["trackName"])
                  for s in check_report(report)["subscription"]
                  if not s.get("ended")
                  and s.get("trackId", "").startswith("outbound-track:"))


def _own(report, reporter=cddl.RELAY_SESSION):
    return check_report(report, reporter)["session"][0]


@pytest.mark.parametrize("change", [
    lambda r: r["sets"][0].update(sessionUid="AB" * 8),
    lambda r: r["sets"][0].update(sessionUid="ab" * 16),
    lambda r: r["sets"][0].update(extra=1),
    lambda r: r["sets"][1].update(bytesSent=-1),
    lambda r: r["sets"][1].update(cwnd=1),
    lambda r: r["sets"][1].update(congestionWindow=1.5),
    lambda r: r["sets"][1].pop("id"),
    lambda r: r["sets"][2].update(forward=True),
    lambda r: r["sets"][2].update(paused=1),
    lambda r: r["sets"][3].pop("kind"),
    lambda r: r["sets"][3].update(direction="in"),
    lambda r: r["sets"][3].update(active=r["sets"][3]["active"] + 1),
    lambda r: r["sets"][3]["responseTime"]["counts"].pop(),
    lambda r: r["sets"][3]["responseTime"].pop("counts"),
    lambda r: r["sets"][3].update(errorCodes={"16": 1}),
    lambda r: r["sets"][3].update(errorCodes=[[16, 1], [2, 1]]),
    lambda r: r["sets"].append({"type": "relay", "id": "x", "timestamp": 1}),
    lambda r: r["reporter"].update(role="relay"),
    lambda r: r["reporter"].update(relay=False),
    lambda r: r["reporter"].update(id="a/b"),
    lambda r: r["reporter"].pop("relay"),
    lambda r: r.pop("generatedAt"),
    lambda r: r.update(guidance={}),
    lambda r: r.update(version="draft-01"),
    lambda r: r.update(reportRequest={"namespace": ["a"], "trackName": "t"}),
    lambda r: r["sets"][0].update(transportId="subscription:1:2"),
    lambda r: r["sets"][1].update(smoothedRtt=math.nan),
    lambda r: r["sets"][2].update(errorCode=4),
    lambda r: r["sets"][2].update(deliveryStallCount=1),
    lambda r: r["sets"][2].update(sessionId="session:9"),
    lambda r: r["sets"].append(dict(r["sets"][1])),
])
def test_the_checker_rejects(change):
    report = AnalyticsTrack(_fake_session(
        full=True, sets=[_SUBSCRIPTION],
        request_stats=_request_stats())).report(1000)
    assert [s["type"] for s in report["sets"]] == [
        "session", "transport", "requests", "subscription"]
    # The cases' indices: the subscription set third, the requests set last.
    report["sets"].insert(2, report["sets"].pop())
    check_report(report)
    change(report)
    with pytest.raises((AssertionError, KeyError)):
        check_report(report)


def _every():
    """A relay's report with a set of each type the drafts define."""
    hist = {"count": 2, "sum": 0.3, "min": 0.1, "max": 0.2,
            "bounds": [0.1, 0.5], "counts": [1, 1, 0]}
    ns = {"namespace": ["live", "show"], "trackName": "video"}
    common = {"timestamp": 1000}
    return {"version": "draft-00", "generatedAt": 1001, "sequence": 0,
            "reporter": {"id": "edge-1.0123abcd", "relay": True,
                         "displayName": "Édge 1"},
            "sets": [{**common, **s} for s in (
                {"type": "session", "id": "session:1", "role": "server",
                 "transportId": "transport:1", "state": "closed",
                 "ended": True, "errorCode": 3, "reason": "bye"},
                {"type": "transport", "id": "transport:1",
                 "sessionId": "session:1", "bytesSent": 10, "minRtt": 0.02},
                {"type": "requests", "id": "requests:1:subscribe:incoming",
                 "kind": "subscribe", "direction": "incoming",
                 "sessionId": "session:1", "count": 2, "failed": 2,
                 "responseTime": hist, "errorCodes": [[4, 1], [16, 1]]},
                {"type": "outbound-track", "id": "outbound-track:1:4", **ns,
                 "sessionId": "session:1", "deliveryMode": "mixed",
                 "priority": 7, "objectsSentByPriority": [[7, 9]],
                 "largestLocation": {"group": 3, "object": 0}},
                {"type": "inbound-track", "id": "inbound-track:1:6", **ns,
                 "sessionId": "session:1", "objectsReceived": 9,
                 "interarrival": {"count": 0, "sum": 0}},
                {"type": "subscription", "id": "subscription:1:4", **ns,
                 "sessionId": "session:1", "trackId": "outbound-track:1:4",
                 "requestId": 4, "state": "done", "deliveryStallCount": 0,
                 "deliveryStallThreshold": 2.0},
                {"type": "media-source", "id": "media-source:1:video",
                 "trackId": "outbound-track:1:4", "kind": "video"},
                {"type": "inbound-media", "id": "inbound-media:1:video",
                 "trackId": "inbound-track:1:6", "jitter": 0.001},
                {"type": "playback", "id": "playback:1",
                 "trackIds": ["inbound-track:1:6"], "state": "stalled"},
                {"type": "environment", "id": "environment:1",
                 "cpuPressure": "fair", "totalBlockedTime": 0.5},
                {"type": "relay", "id": "relay:1", "cpuCapacity": 1.5,
                 "net.marzresearch.aiomoqt.analyticsLevel": 0},
                {"type": "relay-track", "id": "relay-track:live/show",
                 "namespace": ["live", "show"], "source": "publisher",
                 "sourceId": "session:1"},
                {"type": "relay-link", "id": "relay-link:hub",
                 "state": "down"},
                {"type": "com.example.custom", "id": "x:1", "any": [1]})]}


def _found(reports, reporter=cddl.RELAY_OTLP):
    return {(v.rule, v.where, v.member)
            for v in cddl.found_in(reports, reporter)}


def _at(report, set_id):
    return next(s for s in report["sets"] if s["id"] == set_id)


@pytest.mark.parametrize("rule, change", [
    ("type", lambda r: _at(r, "transport:1").update(bytesSent=True)),
    ("type", lambda r: _at(r, "session:1").update(binding="tcp")),
    ("type", lambda r: _at(r, "playback:1").update(trackIds="a")),
    ("type", lambda r: _at(r, "outbound-track:1:4").update(priority=256)),
    ("type", lambda r: _at(r, "outbound-track:1:4").update(
        largestLocation={"group": 1})),
    ("type", lambda r: r["reporter"].update(displayName="")),
    ("type", lambda r: r["reporter"].update(displayName="a\u200bb")),
    ("type", lambda r: r["reporter"].update(location={"country": "us"})),
    ("undefined", lambda r: _at(r, "relay:1").update(load=1)),
    ("undefined", lambda r: _at(r, "relay:1").update(
        **{"Example.com.x": 1})),
    ("undefined", lambda r: r["reporter"].update(client={"cpu": "x"})),
    ("required", lambda r: _at(r, "playback:1").pop("timestamp")),
    ("required", lambda r: _at(r, "requests:1:subscribe:incoming").pop(
        "direction")),
    ("required", lambda r: _at(r, "subscription:1:4").pop(
        "deliveryStallThreshold")),
    ("required", lambda r: r["reporter"].update(location={})),
    ("set-type", lambda r: r["sets"].append(
        {"type": "custom", "id": "c", "timestamp": 1})),
    ("json", lambda r: _at(r, "x:1").update(any=[2 ** 60])),
    ("version", lambda r: r.update(version="draft-01")),
    ("relay", lambda r: r["reporter"].pop("relay")),
    ("placement", lambda r: r.update(reportRequest={})),
    ("track-names", lambda r: _at(r, "inbound-track:1:6").pop("trackName")),
    ("track-names", lambda r: _at(r, "relay-track:live/show").pop(
        "namespace")),
    ("track-id", lambda r: _at(r, "media-source:1:video").pop("trackId")),
    ("track-id", lambda r: _at(r, "inbound-media:1:video").update(
        trackId="inbound-track:1:9")),
    ("undefined", lambda r: _at(r, "inbound-media:1:video").update(
        namespace=["live", "show"], trackName="video")),
    ("with-ended", lambda r: _at(r, "session:1").pop("ended")),
    ("priority", lambda r: _at(r, "outbound-track:1:4").update(
        objectsSentByPriority=[[7, 9], [9, 1]])),
    ("histogram", lambda r: _at(r, "requests:1:subscribe:incoming")[
        "responseTime"].update(counts=[1, 1])),
    ("histogram", lambda r: _at(r, "requests:1:subscribe:incoming")[
        "responseTime"].update(counts=[1, 0, 0])),
    ("histogram", lambda r: _at(r, "requests:1:subscribe:incoming")[
        "responseTime"].update(bounds=[0.5, 0.1])),
    ("histogram", lambda r: _at(r, "inbound-track:1:6")[
        "interarrival"].update(bounds=[1])),
    ("counter-map", lambda r: _at(r, "requests:1:subscribe:incoming").update(
        errorCodes=[[16, 1], [4, 1]])),
    ("counter-map", lambda r: _at(r, "requests:1:subscribe:incoming").update(
        errorCodes=[[4, 2], [16, 0]])),
    ("id", lambda r: r["sets"].append(dict(_at(r, "relay:1")))),
    ("reference", lambda r: _at(r, "subscription:1:4").update(
        trackId="media-source:1:video")),
    ("reference", lambda r: _at(r, "relay-track:live/show").update(
        sourceId="transport:1")),
    ("reference", lambda r: _at(r, "media-source:1:video").update(
        trackId="inbound-track:1:6")),
])
def test_the_validator_finds(rule, change):
    report = _every()
    assert _found([report]) == set()
    change(report)
    assert rule in {v[0] for v in _found([report])}


def _open(report):
    """`report` with its session set not ended."""
    for k in ("ended", "errorCode", "reason"):
        _at(report, "session:1").pop(k)
    return report


@pytest.mark.parametrize("rule, change", [
    ("after-ended", lambda a, b: _at(a, "transport:1").update(ended=True)),
    ("counter", lambda a, b: _at(b, "transport:1").update(bytesSent=9)),
    ("counter", lambda a, b: _at(b, "environment:1").update(
        totalBlockedTime=0.4)),
    ("counter", lambda a, b: _at(b, "requests:1:subscribe:incoming")[
        "responseTime"].update(count=1, counts=[1, 0, 0])),
    ("counter", lambda a, b: _at(b, "requests:1:subscribe:incoming").update(
        errorCodes=[[16, 1]])),
    ("bounds", lambda a, b: _at(b, "requests:1:subscribe:incoming")[
        "responseTime"].update(bounds=[0.1, 0.25])),
    ("sequence", lambda a, b: b.update(sequence=0)),
    ("id", lambda a, b: _at(b, "relay-link:hub").update(type="relay")),
])
def test_the_validator_finds_across_reports(rule, change):
    first, then = _open(_every()), _open(_every())
    then.update(generatedAt=2001, sequence=1)
    assert _found([first, then]) == set()
    change(first, then)
    assert rule in {v[0] for v in _found([first, then])}


def test_the_relay_view_holds_one_session_alone():
    report = AnalyticsTrack(_fake_session(
        full=True, sets=[_SUBSCRIPTION],
        request_stats=_request_stats())).report(1000)
    assert _found([report], cddl.RELAY_SESSION) == set()
    for change in (
            lambda r: r["sets"].append({"type": "relay-link", "id": "l",
                                        "timestamp": 1}),
            lambda r: r["sets"].append({"type": "environment", "id": "e",
                                        "timestamp": 1}),
            lambda r: r["sets"][1].update(sessionId="session:2"),
            lambda r: r["sets"][2].pop("sessionId"),
            lambda r: r["sets"].pop(0)):
        changed = json.loads(json.dumps(report))
        change(changed)
        assert "scope" in {v[0] for v in _found([changed],
                                                 cddl.RELAY_SESSION)}


def test_a_clients_request_names_no_collection_point():
    report = AnalyticsTrack(_fake_session(_is_client=True)).report(1)
    for request in ({"connectionURI": "moqt://c/", "namespace": ["a"],
                     "trackName": "t"}, {"authInfo": {}}):
        report["reportRequest"] = request
        assert "placement" in {v[0] for v in _found([report], cddl.API)}
        assert _found([report], cddl.RELAY_SESSION) <= {
            ("relay", "reporter", "relay")}
    report["reportRequest"] = {"connectionURI": "moqt://c/"}
    assert ("required", "reportRequest", "trackName") in _found(
        [report], cddl.RELAY_SESSION)


def test_allowed_entries_name_members():
    for a in cddl.ALLOWED:
        assert a.rule in cddl._RULES and a.members and all(a.members), a
        assert a.where and all(a.where), a
        assert set(a.reporters) <= set(cddl.REPORTERS), a
        assert re.fullmatch(r"[AG][0-9]+|new", a.ref), a


@pytest.mark.parametrize("entry, reporter, where, member", [
    (a, r, w, m) for a in cddl.ALLOWED for r in a.reporters
    for w in a.where for m in a.members],
    ids=lambda x: x if isinstance(x, str) else x.ref)
async def test_each_allowed_violation_still_occurs(entry, reporter, where,
                                                   member):
    """An entry whose violation is gone is deleted or narrowed."""
    module, name = cddl.PROBES[reporter].split(":")
    reports = getattr(importlib.import_module(module), name)()
    assert any(entry.covers(v, reporter) and (v.where, v.member) == (
        where, member) for v in cddl.found_in(reports, reporter)), (
        f"{entry.ref} {where}.{member} no longer occurs in "
        f"{reporter} reports: delete or narrow its ALLOWED entry")


def probe_relay_session():
    """The relay's view of a session serving a track whose name is not
    UTF-8."""
    session = _fake_session(full=True, session_uid=7,
                            request_stats=_request_stats())
    d = relay._Downstream(session, 2, 2)
    d.key = ((b"a",), b"\xff")
    session._prio_holders = {d: 0}
    session._session.session_analytics.sets = relay._session_view_sets
    return [AnalyticsTrack(session).report(1000)]


# -- admission ----------------------------------------------------------

def _serving(draft, on=True):
    s = _session(draft)
    s._session = SimpleNamespace(
        session_analytics=SessionAnalytics() if on else None)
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

def _fake_session(pq=None, sets=(), full=False, number=None, serve=None,
                  **kw):
    reads = []

    def path_stats():
        reads.append(1)
        return pq or {}
    if serve is None:
        serve = SessionAnalytics(sets=lambda *_: [dict(x) for x in sets],
                                 full=full, session_number=number,
                                 relay=not kw.get("_is_client"))
    return SimpleNamespace(**{
        "negotiated_draft": 22, "_is_wt": False, "_is_client": False,
        "_goaway_sent": False, "_close_err": None, "_path_stats": path_stats,
        "reads": reads, "session_uid": None, "report_request": None,
        "peer_report_request": None,
        "_session": SimpleNamespace(session_analytics=serve), **kw})


_PQ = {"bytes_sent": 5000, "bytes_received": 700, "lost": 3, "sent": 90,
       "rtt_sample": 21000, "rtt_min": 20000, "rtt": 22000,
       "rtt_variant": 500, "cwin": 30000, "bytes_in_transit": 1200,
       "pacing_rate": 250000, "cc_param": 999999}
_SUBSCRIPTION = {"type": "subscription", "id": "subscription:1:2",
                 "timestamp": 1000, "namespace": ["a"], "trackName": "t",
                 "sessionId": "session:1", "requestId": 2, "paused": False}


def _request_stats():
    """A server's counts: a SUBSCRIBE answered, one refused, one open."""
    stats = RequestStats(is_client=False)
    for rid in (0, 2, 4):
        stats.received(_sub(rid))
    stats.sent(SubscribeOk(request_id=0))
    stats.sent(RequestError(request_id=2, error_code=0x10, reason=""))
    return stats


async def test_minimal_is_the_default():
    """The session set with its role, version, binding, setup time and
    session UID, and the relay as reporter; nothing that needs the path
    read or a subscription."""
    session = _fake_session(pq=_PQ, sets=[_SUBSCRIPTION],
                            session_uid=0xabababababababab, setup_time=0.03)
    assert SessionAnalytics().full is False
    report = AnalyticsTrack(session).report(1000)
    assert report["reporter"] == {"id": report["reporter"]["id"],
                                  "relay": True}
    assert report["sets"] == [{"type": "session", "id": "session:1",
                               "timestamp": 1000, "role": "server",
                               "version": "draft-22", "binding": "quic",
                               "state": "established", "setupTime": 0.03,
                               "sessionUid": "ab" * 8}]
    assert set(report) == {"version", "reporter", "generatedAt",
                           "sequence", "sets"}
    check_report(report)
    assert session.reads == []
    zero = _own(AnalyticsTrack(_fake_session(session_uid=0)).report(1))
    assert zero["sessionUid"] == "0" * 16
    assert "sessionUid" not in _own(AnalyticsTrack(_fake_session()).report(1))


@pytest.mark.parametrize("full", [False, True])
async def test_the_session_set_state(full):
    def state(**kw):
        return _own(AnalyticsTrack(_fake_session(full=full, **kw)).report(1))[
            "state"]
    assert state() == "established"
    assert state(_goaway_sent=True) == "draining"
    assert state(_close_err=(0, ""), _goaway_sent=True) == "closed"


async def test_the_reporter_and_session_number():
    serve = SessionAnalytics(relay=True)
    first, second = _fake_session(serve=serve), _fake_session(serve=serve)
    one, two = AnalyticsTrack(first), AnalyticsTrack(second)
    # One id made for all of the server's sessions, each numbered.
    assert one.reporter == two.reporter == {"id": serve.reporter_id,
                                            "relay": True}
    assert re.fullmatch("[0-9a-f]{16}", serve.reporter_id)
    assert (one.n, two.n) == (1, 2)
    # A session's later track, as a client's offer after its served one,
    # keeps its number.
    assert AnalyticsOffer(first).n == 1
    assert _own(AnalyticsTrack(second).report(1))["id"] == "session:2"
    given = SessionAnalytics(reporter_id="relay-h_4443.0123abcd",
                             session_number=lambda s: 7, full=True,
                             relay=True)
    report = AnalyticsTrack(_fake_session(serve=given)).report(1)
    assert report["reporter"] == {"id": "relay-h_4443.0123abcd",
                                  "relay": True}
    own, transport = check_report(report)["session"] + check_report(
        report)["transport"]
    assert (own["id"], transport["id"]) == ("session:7", "transport:7")
    nameless = SessionAnalytics(session_number=lambda s: None)
    assert _own(AnalyticsTrack(_fake_session(serve=nameless)).report(1),
                cddl.SERVER_SESSION)["id"] == "session:1"


async def test_full_has_the_transport_and_the_sets_added():
    pq = dict(_PQ, send_mtu=1440)
    added = []
    serve = SessionAnalytics(
        sets=lambda s, n, now: added.append((n, now)) or [_SUBSCRIPTION],
        full=True)
    session = _fake_session(pq, serve=serve, session_uid=5)
    track = AnalyticsTrack(session)
    sets = check_report(track.report(1000), cddl.SERVER_SESSION)
    assert sets["session"] == [{
        "type": "session", "id": "session:1", "timestamp": 1000,
        "role": "server", "transportId": "transport:1", "version": "draft-22",
        "binding": "quic", "state": "established",
        "sessionUid": "0000000000000005"}]
    assert sets["transport"] == [{
        "type": "transport", "id": "transport:1", "timestamp": 1000,
        "sessionId": "session:1", "bytesSent": 5000, "bytesReceived": 700,
        "packetsLost": 3, "latestRtt": 0.021, "minRtt": 0.02,
        "smoothedRtt": 0.022, "rttVar": 0.0005, "congestionWindow": 30000,
        "bytesInFlight": 1200, "availableBitrate": 2000000,
        "maxDatagramSize": 1440}]
    assert sets["subscription"] == [_SUBSCRIPTION] and added == [(1, 1000)]
    # One path read a report.
    assert session.reads == [1]
    # Counters of a new path start over, under a new id.
    pq.update(bytes_sent=6000)
    assert check_report(track.report(2000), cddl.SERVER_SESSION)[
        "transport"][0]["id"] == (
        "transport:1")
    pq.update(bytes_sent=100, bytes_received=50, lost=0)
    path, gone = check_report(track.report(3000),
                              cddl.SERVER_SESSION)["transport"]
    assert path["id"] == "transport:1:2" and "ended" not in path
    # The path gone ends once, with its last values.
    assert (gone["id"], gone["ended"], gone["bytesSent"],
            gone["timestamp"]) == ("transport:1", True, 6000, 2000)
    assert [t["id"] for t in check_report(
        track.report(4000), cddl.SERVER_SESSION)["transport"]] == [
            "transport:1:2"]
    assert len(session.reads) == 4


class _Lane:
    idle, gate, floor = True, False, None

    def __init__(self):
        self.writer = SimpleNamespace(tx_queued=lambda: 0)


class _ReportOut:
    """What the track writes its reports to."""

    def __init__(self):
        self.lanes = [_Lane()]
        self.reports = []

    async def write(self, group, obj, payload, **kw):
        self.reports.append(json.loads(payload))


@pytest.mark.parametrize("client", [True, False])
async def test_finish_sends_a_final_report_then_ends(client):
    """finish(): one report with every set ended and the session closed
    with the close's code and reason, then end(); no report after it, and
    none at all while the peer does not take them."""
    session = _fake_session(_PQ, sets=[dict(_SUBSCRIPTION, state="active")],
                            full=True, request_stats=_request_stats(),
                            _is_client=client)
    track = AnalyticsTrack(session)
    ended = []
    track.end = lambda: ended.append(1)
    out = track._report_out = _ReportOut()
    track.__class__ = type("_Producing", (AnalyticsTrack,),
                           {"producing": True})
    assert track._takes_object(out)
    assert await track.finish(0, "done\x01")
    (final,) = out.reports
    sets = check_report(final, cddl.API if client else cddl.RELAY_SESSION)
    assert all(x.get("ended") for x in final["sets"]), final
    own = sets["session"][0]
    assert (own["state"], own["errorCode"], own["reason"]) == (
        "closed", 0, "done?")
    assert sets["subscription"][0]["state"] == "done"
    assert ended == [1] and track.sent == 1
    assert not track._takes_object(out)
    assert not await track.finish(0, "again") and ended == [1]
    idle = AnalyticsTrack(_fake_session(full=True))
    idle.end = lambda: ended.append(2)
    assert not await idle.finish() and ended == [1, 2]


async def test_finish_while_a_report_waits_sends_one_final_report():
    """finish() while a scheduled report waits for its figures: the final
    report goes once, and the waiting report does not follow it."""
    session = _fake_session(_PQ, full=True, _is_client=True)
    track = AnalyticsTrack(session)
    track.end = lambda: None
    out = track._report_out = _ReportOut()
    track.__class__ = type("_Producing", (AnalyticsTrack,),
                           {"producing": True})
    held = asyncio.get_running_loop().create_future()
    before = track._before_report

    async def figures():
        await held
        await before()
    track._before_report = figures
    due = asyncio.ensure_future(track._report_due())
    await asyncio.sleep(0)
    finishing = asyncio.ensure_future(track.finish(0, "bye"))
    await asyncio.sleep(0)
    held.set_result(None)
    await asyncio.gather(due, finishing)
    assert [all(s.get("ended") for s in r["sets"]) for r in out.reports] == [
        True]
    assert track.sent == 1


async def test_what_is_not_measured_is_left_out():
    def transport(**kw):
        return check_report(AnalyticsTrack(
            _fake_session(full=True, **kw)).report(1))["transport"][0]
    assert set(transport()) == {"type", "id", "timestamp", "sessionId"}
    early = transport(pq={**_PQ, "rtt_sample": 0})
    assert not {"latestRtt", "minRtt", "smoothedRtt", "rttVar"} & set(early)


async def test_the_payload_is_compact_json():
    track = AnalyticsTrack(_fake_session(session_uid=1))
    data = track.payload()
    assert b" " not in data
    report = json.loads(data)
    check_report(report)
    assert track._next_group() == report["generatedAt"]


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
                lane=_lane(items=queue, objects=2, shed=4, expired=1,
                           stalls=3))
    video.group_order = GroupOrder.DESCENDING
    held = sub(4, ((b"a",), b"\xff"),
               _lane(items=deque(items * 3), objects=6))
    session._prio_holders = {("fetch", 1, 9): 0, video: 0, held: 0,
                             sub(6, ((b"a",), "new")): 0}
    sets = relay._session_view_sets(session, 3, 5)
    tracks, subs = sets[0::2], sets[1::2]
    # Paused since it was made.
    assert 0 <= subs[0].pop("totalPauseTime") < 5
    common = {"type": "subscription", "timestamp": 5,
              "sessionId": "session:3", "state": "active",
              "objectsSent": 0, "bytesSent": 0, "bytesDropped": 0,
              "bytesExpired": 0, "totalDeliveryStallTime": 0.0,
              "deliveryStallThreshold": relay.LANE_STALL_S}
    assert subs == [
        {**common, "id": "subscription:3:2", "namespace": ["a", "b"],
         "trackName": "video", "requestId": 2, "paused": True, "priority": 7,
         "trackId": "outbound-track:3:2",
         "groupOrder": "descending", "objectsDropped": 5,
         "objectsExpired": 1, "queuedObjects": 2, "queuedBytes": 30,
         "deliveryStallCount": 3},
        # Neither a name that is not text nor a queue too long to add up.
        {**common, "id": "subscription:3:4", "requestId": 4, "paused": False,
         "trackId": "outbound-track:3:4", "totalPauseTime": 0.0,
         "priority": 128, "objectsDropped": 0, "objectsExpired": 0,
         "queuedObjects": 6, "deliveryStallCount": 0},
        {**common, "id": "subscription:3:6", "namespace": ["a"],
         "trackName": "new", "requestId": 6, "paused": False,
         "trackId": "outbound-track:3:6", "totalPauseTime": 0.0,
         "priority": 128, "objectsDropped": 0, "objectsExpired": 0,
         "queuedObjects": 0, "queuedBytes": 0, "deliveryStallCount": 0}]
    outbound = {"type": "outbound-track", "timestamp": 5,
                "sessionId": "session:3", "objectsSent": 0, "bytesSent": 0,
                "groupsSent": 0, "streamsReset": 0, "subscriptions": 1}
    assert tracks == [
        {**outbound, "id": "outbound-track:3:2", "namespace": ["a", "b"],
         "trackName": "video", "objectsDropped": 5},
        {**outbound, "id": "outbound-track:3:4", "objectsDropped": 0},
        {**outbound, "id": "outbound-track:3:6", "namespace": ["a"],
         "trackName": "new", "objectsDropped": 0}]
    # The members --otlp reports carry, from the same reader.
    for t, s, d in zip(tracks, subs, (video, held)):
        _, track, members = relay._report_members(
            session, d.request_id, d.key, True, d)
        assert {k: t[k] for k in track} == track
        assert {k: s[k] for k in members if k in s} == {
            k: v for k, v in members.items() if v is not None}
    # Fixed members are made once.
    assert video.report_fixed[0] == "subscription:3:2"
    video.set_forward(True)
    video.priority = 9
    again = relay._session_view_sets(session, 3, 6)[1]
    assert again["paused"] is False and again["priority"] == 9
    assert again["namespace"] is subs[0]["namespace"]
    check_report(AnalyticsTrack(_fake_session(
        full=True, number=lambda s: 3, sets=sets)).report(5))


async def test_the_priority_and_group_order_in_effect(monkeypatch):
    """128 without a SUBSCRIBER_PRIORITY, an update's once applied; the
    group order asked for, else the publisher's from the track."""
    session = _fake_session()
    up, down = ((b"a",), b"up"), ((b"a",), b"down")
    tracks = {}
    for key, props in ((up, {}),
                       (down, {0x22: int(GroupOrder.DESCENDING)})):
        tracks[key] = relay._RelayedTrack(key)
        tracks[key].properties = props
    monkeypatch.setattr(relay, "_tracks", tracks)

    def sub(rid, key, order=None, **kw):
        d = relay._Downstream(session, rid, rid, **kw)
        d.key, d.group_order = key, order
        return d
    subs = [sub(2, down), sub(4, up, priority=7),
            sub(6, down, GroupOrder.ASCENDING, priority=200),
            sub(8, up, GroupOrder.DESCENDING),
            sub(10, ((b"a",), b"gone"))]
    session._prio_holders = dict.fromkeys(subs, 0)

    def in_effect():
        return [(s["priority"], s.get("groupOrder"))
                for s in relay._session_view_sets(session, 1, 5)[1::2]]
    assert in_effect() == [(128, "descending"), (7, "ascending"),
                           (200, "ascending"), (128, "descending"),
                           (128, None)]
    tracks[down].set_priority(subs[0], 9)
    tracks[up].set_priority(subs[1], None)
    assert in_effect()[:2] == [(9, "descending"), (7, "ascending")]


async def test_sent_counts_with_trace_subscribers(monkeypatch):
    monkeypatch.setattr(relay, "_trace_subscribers", True)
    session = _fake_session()
    d = relay._Downstream(session, 2, 2)
    d.key, d.objects_sent, d.bytes_sent = ((b"a",), b"t"), 7, 700
    session._prio_holders = {d: 0}
    track, s = relay._session_view_sets(session, 1, 5)
    assert (s["objectsSent"], s["bytesSent"]) == (7, 700)
    assert (track["objectsSent"], track["bytesSent"]) == (7, 700)
    assert s["objectsDropped"] == s["queuedObjects"] == 0


async def test_subscription_sets_from_the_sample_have_its_time(monkeypatch):
    """Read from the live sample: its wall time, never after the report's;
    read at once: the report's."""
    from aiomoqt.tools.relay_sampler import DownRec, Sample
    session = _fake_session()
    d = relay._Downstream(session, 2, 2)
    d.key = ((b"a",), b"t")
    session._prio_holders = {d: 0}
    now = 1_797_800_002_000
    assert {s["timestamp"] for s in relay._session_view_sets(
        session, 1, now)} == {now}
    sample = Sample(t=50.0, wall=1_797_800_000.25)
    sample.by_session[id(session)] = [DownRec(
        key=d.key, sid=id(session), n=1, request_id=2, objects=4,
        fixed=("subscription:1:2", {"sessionId": "session:1",
                                    "requestId": 2}))]
    monkeypatch.setattr(relay, "_live_sample", lambda: sample)
    track, s = relay._session_view_sets(session, 1, now)
    assert (s["timestamp"], s["queuedObjects"]) == (1_797_800_000_250, 4)
    assert track["timestamp"] == s["timestamp"]
    sample.wall = now / 1000 + 1
    assert {s["timestamp"] for s in relay._session_view_sets(
        session, 1, now)} == {now}


async def test_pacing():
    assert REPORT_INTERVAL_S == SessionAnalytics().interval == 2.0
    assert SessionAnalytics(interval=0.05).interval == 0.05
    for bad in (0, -1.0, 0.0004, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            SessionAnalytics(interval=bad)
    track = AnalyticsTrack(_fake_session())
    assert track.interval == 2.0
    track.sent = 1
    waits = [track._next_interval() for _ in range(200)]
    assert 2 <= min(waits) < 2.4 and 3.6 < max(waits) <= 4
    track.sent = 2
    assert track._next_interval() == 2
    track._sets = 1024
    assert track._next_interval() > 20
    assert AnalyticsTrack(_fake_session(
        serve=SessionAnalytics(interval=5))).interval == 5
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


class _Due:
    """A track as its ReportScheduler drives it, `interval` apart."""

    def __init__(self, sched, interval):
        self.sched, self.interval = sched, interval
        self._report_epoch = 0
        self.at = []

    async def _report_due(self):
        now = asyncio.get_running_loop().time()
        self.at.append(now)
        self._report_epoch += 1
        self.sched.add(self, now + self.interval)


def _tasks_of(sched):
    return [t for t in asyncio.all_tasks()
            if t.get_coro().__qualname__ == "ReportScheduler._run"]


async def test_one_scheduler_keeps_each_tracks_cadence():
    sched = ReportScheduler()
    loop = asyncio.get_running_loop()
    tracks = [_Due(sched, i) for i in (0.05, 0.08, 0.13)]
    for t in tracks:
        sched.add(t, loop.time())
    try:
        await asyncio.sleep(0.7)
        assert _tasks_of(sched) == [sched._task]
    finally:
        sched._task.cancel()
    for t in tracks:
        gaps = sorted(b - a for a, b in zip(t.at, t.at[1:]))
        assert len(gaps) >= 3, t.interval
        assert gaps[0] >= t.interval - 0.002, (t.interval, gaps)
        assert gaps[len(gaps) // 2] < 1.5 * t.interval + 0.01, (
            t.interval, gaps)


async def test_the_scheduler_wakes_early_and_skips_replaced_entries():
    sched = ReportScheduler()
    loop = asyncio.get_running_loop()
    late, early = _Due(sched, 0.5), _Due(sched, 0.5)
    sched.add(late, loop.time() + 0.4)
    await asyncio.sleep(0.01)
    # Sleeping until the later one is due, it wakes for an earlier one.
    sched.add(early, loop.time() + 0.05)
    await asyncio.sleep(0.15)
    assert len(early.at) == 1 and not late.at
    # Rescheduled sooner, the old entry no longer counts.
    late._report_epoch += 1
    sched.add(late, loop.time())
    await asyncio.sleep(0.02)
    assert len(late.at) == 1
    # An entry holds no track, and the task ends with the last entry.
    gone = weakref.ref(early)
    del early
    gc.collect()
    assert gone() is None
    late._report_epoch += 1
    await asyncio.sleep(0.6)
    assert sched._task.done() and not sched._heap


@pytest.mark.parametrize("limit", [0, 1200])
async def test_the_delivery_a_report_takes(limit):
    """Streams by default; with datagrams a report that fits one goes as
    one, from a delivery made for it, and one that does not on a stream."""
    def track(**kw):
        session = _fake_session(datagram_max_payload=lambda: limit,
                                serve=SessionAnalytics(**kw))
        t = AnalyticsTrack(session)
        added = []
        t._add_delivery = added.append
        t._subs = [SimpleNamespace(delivery=SimpleNamespace(
            end_group=lambda: None))]
        return t, added
    t, added = track()
    assert t.mapping is StreamMapping.PER_GROUP
    t.payload()
    assert t.mapping is StreamMapping.PER_GROUP and not added
    t, added = track(datagrams=True)
    if not limit:
        assert t.mapping is StreamMapping.PER_GROUP
        t._deliver(10)
        assert t.mapping is StreamMapping.PER_GROUP and not added
        return
    assert t.mapping is StreamMapping.DATAGRAM
    t.payload()
    assert t.mapping is StreamMapping.DATAGRAM and not added
    t._deliver(1200)
    assert t.mapping is StreamMapping.PER_GROUP and len(added) == 1
    t._deliver(1100)
    assert t.mapping is StreamMapping.DATAGRAM and len(added) == 2


# -- one group on one stream ---------------------------------------------

class _Out:
    """Records each write as (group, object, group_start, end_of_group)."""

    def __init__(self, *lanes):
        self.lanes, self.writes = list(lanes), []

    async def write(self, group_id, object_id, payload, *,
                    group_start=False, end_of_group=False):
        self.writes.append((group_id, object_id, group_start, end_of_group))


def _out_lane(stopped=(), floor=None, gate=True):
    return SimpleNamespace(gate=gate, floor=floor, writer=SimpleNamespace(
        stopped=lambda group: group in stopped))


async def test_reports_go_on_in_one_group_until_it_cannot():
    track = AnalyticsTrack(_fake_session())
    stopped = set()
    lane = _out_lane(stopped)
    # A paused lane's skipping counts for nothing.
    out = _Out(lane, _out_lane(floor=10**9, gate=False))

    async def report(now):
        track.report(now)
        await track._write_report(out, b"r")
        return out.writes[-1]
    assert [await report(t) for t in (1000, 2000, 3000)] == [
        (1000, 0, True, False), (1000, 1, False, False),
        (1000, 2, False, False)]
    # Its stream was stopped.
    stopped.add(1000)
    assert [await report(t) for t in (4000, 5000)] == [
        (4000, 0, True, False), (4000, 1, False, False)]
    # The lane skips the group: shed or expired.
    lane.floor = 4001
    assert await report(6000) == (6000, 0, True, False)
    # A writer without stopped().
    lane.writer = SimpleNamespace()
    assert await report(7000) == (6000, 1, False, False)
    # A datagram is a group of its own; on streams again, a new group.
    track.mapping = StreamMapping.DATAGRAM
    assert [await report(t) for t in (8000, 9000)] == [
        (8000, 0, True, True), (9000, 0, True, True)]
    track.mapping = StreamMapping.PER_GROUP
    assert [await report(t) for t in (10000, 11000)] == [
        (10000, 0, True, False), (10000, 1, False, False)]


async def test_metrics_reports_stay_a_group_each():
    track, out = MetricsTrack(_fake_session()), _Out()
    for _ in range(3):
        await track._write_report(out, b"m")
        track.sent += 1
    assert out.writes == [(g, 0, True, True) for g in range(3)]


async def test_a_switch_of_delivery_ends_the_stream_group_whole():
    t = AnalyticsTrack(_fake_session(datagram_max_payload=lambda: 1200,
                                     serve=SessionAnalytics(datagrams=True)))
    calls = []
    t._add_delivery = lambda sub: calls.append("add")
    t._subs = [SimpleNamespace(delivery=SimpleNamespace(
        end_group=lambda: calls.append("end")))]
    t._deliver(1200)
    assert calls == ["end", "add"]


async def test_a_delivery_tells_a_stopped_group():
    s = _Recording()
    d = SubgroupDelivery(s, 1)
    assert await d.write(5, 0, b"a", group_start=True)
    assert not d.stopped(5)

    async def stop(*_args, **_kw):
        raise MOQTStreamStopped()
    s.stream_write_drain = stop
    assert not await d.write(5, 1, b"b")
    assert d.stopped(5) and not d.stopped(6)
    assert not await d.write(5, 2, b"c")
    del s.stream_write_drain
    assert await d.write(6, 0, b"d", group_start=True)
    assert not d.stopped(6)


# -- report requests ----------------------------------------------------

_take = _MOQTSessionMixin.set_peer_report_request


def _types(report, reporter=cddl.RELAY_SESSION):
    check_report(report, reporter)
    return [s["type"] for s in report["sets"]]


_ALL = ["session", "transport", "subscription"]


async def test_a_request_picks_the_sets():
    """The session set always, and those of `transport` and `subscription`
    asked for; unknown names ignored."""
    minimal = _fake_session(pq=_PQ, sets=[_SUBSCRIPTION])
    track = AnalyticsTrack(minimal)
    assert _types(track.report(1)) == ["session"] and not minimal.reads
    for asked, want in ((["transport", "playback"], ["session", "transport"]),
                        (["subscription", "x"], ["session", "subscription"]),
                        (_ALL, _ALL), (["inbound-track"], ["session"])):
        _take(minimal, {"metricSets": asked})
        assert _types(track.report(2)) == want, asked
    full = _fake_session(pq=_PQ, sets=[_SUBSCRIPTION], full=True)
    track = AnalyticsTrack(full)
    assert _types(track.report(1)) == _ALL
    _take(full, {"metricSets": ["session"]})
    assert _types(track.report(2)) == ["session"]
    # A metricSets that is not a list of names is ignored.
    for bad in ("transport", [], ["session", 1], {"session": 1}, None):
        _take(full, {"metricSets": bad, "reportInterval": 3000})
        assert _types(track.report(3)) == _ALL, bad
    # Without SessionAnalytics.sets there are no subscription sets.
    plain = _fake_session(serve=SessionAnalytics())
    _take(plain, {"metricSets": _ALL})
    assert _types(AnalyticsTrack(plain).report(1), cddl.SERVER_SESSION) == [
        "session", "transport"]


def _kinds(report):
    """Set types, for sets check_report does not know."""
    return [s["type"] for s in report["sets"]]


_PLAYBACK = {"type": "playback", "id": "playback:1:2", "timestamp": 1000}
_INBOUND = {"type": "inbound-track", "id": "inbound-track:1:2",
            "timestamp": 1000, "namespace": ["a"], "trackName": "t",
            "sessionId": "session:1"}


async def test_a_request_gets_the_sets_it_names_and_no_others():
    """Of what `sets` gives, only the types asked for, with the session
    set always; without metricSets, all of a full report's. A relay's
    reports hold no type outside its view of the session."""
    given = [_SUBSCRIPTION, _PLAYBACK, _INBOUND]
    relay_view = AnalyticsTrack(_fake_session(pq=_PQ, sets=given, full=True))
    assert _kinds(relay_view.report(1)) == [
        "session", "transport", "subscription", "inbound-track"]
    session = _fake_session(pq=_PQ, serve=SessionAnalytics(
        sets=lambda *_: [dict(x) for x in given], full=True))
    track = AnalyticsTrack(session)
    assert _kinds(track.report(1)) == [
        "session", "transport", "subscription", "playback", "inbound-track"]
    for asked, want in (
            (["playback"], ["session", "playback"]),
            (["subscription"], ["session", "subscription"]),
            (["transport", "inbound-track"],
             ["session", "transport", "inbound-track"]),
            (["session", "playback", "media-source"],
             ["session", "playback"]),
            (["environment"], ["session"])):
        _take(session, {"metricSets": asked})
        assert _kinds(track.report(2)) == want, asked
    _take(session, {})
    assert len(_kinds(track.report(3))) == 5


async def test_requests_sets_when_full_or_named():
    """The session's `requests` sets: in a full report or when the request
    names `requests`; never in a minimal one, nor at the load level that
    trims reports."""
    stats = _request_stats()
    session = _fake_session(request_stats=stats)
    track = AnalyticsTrack(session)
    assert _types(track.report(1)) == ["session"]
    _take(session, {"metricSets": ["requests"]})
    report = track.report(2)
    assert _types(report) == ["session", "requests"]
    (s,) = check_report(report)["requests"]
    hist = s.pop("responseTime")
    assert s == {"type": "requests", "id": "requests:1:subscribe:incoming",
                 "timestamp": 2, "kind": "subscribe", "direction": "incoming",
                 "sessionId": "session:1", "count": 3, "succeeded": 1,
                 "failed": 1, "cancelled": 0, "active": 1,
                 "errorCodes": [[0x10, 1]]}
    assert hist["count"] == 2 and hist["bounds"] == list(RESPONSE_TIME_BOUNDS)
    full = _fake_session(pq=_PQ, sets=[_SUBSCRIPTION], full=True,
                         request_stats=stats)
    track = AnalyticsTrack(full)
    assert _types(track.report(1)) == [
        "session", "transport", "requests", "subscription"]
    _take(full, {"metricSets": ["transport", "subscription"]})
    assert _types(track.report(2)) == _ALL
    _take(full, {})
    full._session.session_analytics.minimal = True
    assert _types(track.report(3)) == ["session"]
    # A session without counts has none.
    assert _types(AnalyticsTrack(_fake_session(full=True)).report(1)) == [
        "session", "transport"]


async def test_a_request_lengthens_the_interval():
    session = _fake_session()
    track = AnalyticsTrack(session)
    for ms, want in ((3000, 3.0), (500, 2.0), (2001, 2.001)):
        _take(session, {"reportInterval": ms})
        track.report(1)
        assert track.interval == want
    for bad in (0, -1000, 3000.0, "3000", True, None):
        _take(session, {"reportInterval": 5000})
        track.report(1)
        _take(session, {"reportInterval": bad})
        track.report(2)
        assert track.interval == 2.0, bad
    # The spread of the second report and the growth past 100 sets stay.
    _take(session, {"reportInterval": 4000})
    track.report(3)
    track.sent = 1
    waits = [track._next_interval() for _ in range(100)]
    assert 4 <= min(waits) and max(waits) <= 8
    track.sent, track._sets = 2, 200
    assert track._next_interval() == 8


@pytest.mark.parametrize("level", [0, 1, 2, 3])
async def test_the_load_level_slows_and_trims_reports(level):
    """Read at each report: intervals x4 from level 1, at least 30 s at 3;
    from 2 the session set alone, whatever the peer asks for, while its
    longer interval still counts."""
    serve = SessionAnalytics(sets=lambda *_: [dict(_SUBSCRIPTION)],
                             full=True)
    session = _fake_session(pq=_PQ, serve=serve)
    track = AnalyticsTrack(session)
    assert _types(track.report(1), cddl.SERVER_SESSION) == _ALL
    track.sent = 2
    serve.scale, serve.floor, serve.minimal = relay.SESSION_REPORTS_AT[level]
    reads = len(session.reads)
    most = _ALL if level < 2 else ["session"]
    for asked, want, waits in (
            (None, most, (2, 8, 8, 30)),
            ({"metricSets": _ALL, "reportInterval": 10000}, most,
             (10, 40, 40, 40)),
            ({"metricSets": ["session"], "reportInterval": 1000},
             ["session"], (2, 8, 8, 30))):
        if asked is not None:
            _take(session, asked)
        assert _types(track.report(2), cddl.SERVER_SESSION) == want, asked
        assert track._next_interval() == waits[level], asked
    if level >= 2:
        assert len(session.reads) == reads
    serve.scale, serve.floor, serve.minimal = relay.SESSION_REPORTS_AT[0]
    _take(session, {})
    assert _types(track.report(3), cddl.SERVER_SESSION) == _ALL
    assert track._next_interval() == 2


async def test_an_empty_request_withdraws_it():
    """A report without one keeps the request; `{}` withdraws it."""
    session = _fake_session(pq=_PQ)
    track = AnalyticsTrack(session)
    asked = {"metricSets": ["transport"], "reportInterval": 4000}
    assert _take(session, asked) is True
    for now in (1, 2):
        assert _types(track.report(now)) == ["session", "transport"]
        assert track.interval == 4
    assert _take(session, dict(asked)) is True
    assert session.peer_report_request is asked
    assert _take(session, {}) is True and session.peer_report_request is None
    assert _types(track.report(3)) == ["session"] and track.interval == 2


async def test_a_request_that_is_not_a_map_is_ignored():
    session = _fake_session(pq=_PQ)
    track = AnalyticsTrack(session)
    asked = {"metricSets": ["transport"]}
    _take(session, asked)
    for bad in (None, [], ["transport"], "x", 3, True):
        assert _take(session, bad) is False
        assert session.peer_report_request is asked
    assert _types(track.report(1)) == ["session", "transport"]
    real = _session(22)
    assert real.set_peer_report_request([1]) is False
    assert real.set_peer_report_request(asked) is True
    assert real.peer_report_request is asked


async def test_our_request_is_in_every_report():
    session = _fake_session(pq=_PQ, sets=[_SUBSCRIPTION], full=True)
    track = AnalyticsTrack(session)
    assert "reportRequest" not in track.report(1)
    session.report_request = {"reportInterval": 2000}
    for _ in range(2):
        report = json.loads(track.payload())
        assert report["reportRequest"] == {"reportInterval": 2000}
        assert _types(report) == _ALL
    session.report_request = None
    assert "reportRequest" not in track.report(2)


async def test_a_withdrawn_offer_carries_only_our_request():
    """A client's PUBLISHed track, the server's request withdrawn: reports
    without metric sets, with the client's request, at its own interval;
    asked again, the sets asked for. The track the server subscribes to
    keeps its sets."""
    session = _fake_session(pq=_PQ, sets=[_SUBSCRIPTION], full=True,
                            _is_client=True)
    mine = session.report_request = {"metricSets": ["session"],
                                     "reportInterval": 3000}
    offer, served = AnalyticsOffer(session), AnalyticsTrack(session)
    asked = {"metricSets": ["transport"], "reportInterval": 4000}
    _take(session, asked)
    assert _types(offer.report(1), cddl.API) == ["session", "transport"]
    assert offer.interval == 4
    _take(session, {})
    for _ in range(2):
        bare = json.loads(offer.payload())
        check_shape(bare)
        assert bare["sets"] == [] and bare["reportRequest"] == mine
        assert offer.interval == REPORT_INTERVAL_S and offer._sets == 0
    assert _types(served.report(2), cddl.API) == _ALL
    _take(session, asked)
    assert _types(offer.report(3), cddl.API) == ["session", "transport"]


async def test_the_reporter_is_a_relay_only_when_it_is_one():
    """Only a relay's reports say so: not a plain server's, nor a
    client's."""
    relay_serve = SessionAnalytics(relay=True)
    assert AnalyticsTrack(_fake_session(serve=relay_serve)).reporter == {
        "id": relay_serve.reporter_id, "relay": True}
    serve = SessionAnalytics()
    for end, reporter in ((_fake_session(serve=serve), cddl.SERVER_SESSION),
                          (_fake_session(serve=serve, _is_client=True),
                           cddl.API)):
        track = AnalyticsTrack(end)
        assert track.reporter == {"id": serve.reporter_id}
        check_report(track.report(1), reporter)
    named = SessionAnalytics(relay=True, display_name="edge-1:4443")
    report = AnalyticsTrack(_fake_session(serve=named)).report(1)
    check_report(report)
    assert report["reporter"] == {"id": named.reporter_id, "relay": True,
                                  "displayName": "edge-1:4443"}


@pytest.mark.parametrize("full", [False, True])
async def test_the_session_set_has_its_lifetime_members(full):
    """startedAt and goawayCount in the session set, minimal or full, of
    a client's own track and of a relay's; the relay adds its own
    members."""
    lifetime = {"started_at": 1_797_800_000_123, "goaways_received": 1}
    for kw, reporter in (({"_is_client": True}, cddl.API),
                         ({}, cddl.RELAY_SESSION)):
        report = AnalyticsTrack(_fake_session(full=full, **kw,
                                              **lifetime)).report(1)
        own = _own(report, reporter)
        assert (own["startedAt"], own["goawayCount"]) == (
            1_797_800_000_123, 1)
    serve = SessionAnalytics(full=full, session_members=lambda s: {
        "peerReporterId": "c0ffee", "none": None})
    own = _own(AnalyticsTrack(_fake_session(serve=serve)).report(1),
               cddl.SERVER_SESSION)
    assert own["peerReporterId"] == "c0ffee" and "none" not in own


# -- through the relay --------------------------------------------------

def _clear():
    for table in (relay._announced, relay._announce_requests, relay._tracks,
                  relay._track_subs, relay._ns_subs, relay._sessions):
        table.clear()


@contextlib.asynccontextmanager
async def _relay(monkeypatch, draft, use_quic, on=True, interval=1.0,
                 sets="minimal", delivery="stream"):
    """A relay in this process and its connect(); every SUBSCRIBE its own
    handlers see, and so could pass on, is in connect.relayed."""
    monkeypatch.setattr(relay, "_session_analytics", on)
    monkeypatch.setattr(relay, "_session_analytics_interval_s", interval)
    monkeypatch.setattr(relay, "_session_analytics_sets", sets)
    monkeypatch.setattr(relay, "_session_analytics_delivery", delivery)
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

    def __init__(self, session, reporter=cddl.RELAY_SESSION):
        self.session = session
        self.reports, self.groups, self.priorities = [], [], set()
        # Per report, its Object ID and whether it came as a datagram.
        self.objects, self.datagrams = [], []
        self.media = 0
        self.track = None
        self._checked = cddl.Reports(reporter)
        self._seen = 0

    async def follow(self):
        self.track = SubscribedTrack(self.session, ".session", "analytics",
                                     on_object=self._report)
        await self.track.subscribe(timeout=5)
        return self

    def _report(self, msg, _size, _ts, group_id, subgroup_id):
        if not msg.payload:
            return  # the group's end marker
        self.reports.append(json.loads(bytes(msg.payload)))
        self.groups.append(group_id)
        self.objects.append(msg.object_id)
        self.datagrams.append(subgroup_id is None)
        self.priorities.add(getattr(msg, "publisher_priority", None))

    @property
    def times(self):
        """Each report's generatedAt."""
        return [r["generatedAt"] for r in self.reports]

    def _object(self, *_):
        self.media += 1

    async def watch(self, ns, name="t"):
        track = SubscribedTrack(self.session, ns, name,
                                on_object=self._object)
        await track.subscribe(timeout=5)
        return track

    async def next(self, count=1, interval=1.0):
        """`count` more reports; the newest."""
        want = len(self.reports) + count
        await _until(lambda: len(self.reports) >= want,
                     3 + 2 * interval * count)
        self.check()
        return self.reports[-1]

    def check(self):
        """The reports so far conform to -00, one after another."""
        for report in self.reports[self._seen:]:
            self._checked.check(report)
        self._seen = len(self.reports)


async def _until(cond, timeout=6.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not cond():
        assert loop.time() < deadline, "timed out"
        await asyncio.sleep(0.02)


def _server_side(connect, viewer):
    """The relay's end of a viewer's session."""
    return next(s for s in connect.server._live
                if s.session_uid == viewer.session.session_uid)


def _one_group(v, start=0):
    """The viewer's reports from `start` are one group on a stream, its ID
    the first one's generatedAt, Object IDs counting up from 0."""
    n = len(v.reports) - start
    assert n > 0
    assert v.groups[start:] == [v.times[start]] * n, v.groups
    assert v.objects[start:] == list(range(n)), v.objects
    assert not any(v.datagrams[start:])


def _groups_by_delivery(v):
    """Each datagram report is a group of its own, its ID generatedAt; a
    run of stream reports is one group, as _one_group."""
    run = None
    for group, obj, dgram, t in zip(v.groups, v.objects, v.datagrams,
                                    v.times):
        if dgram:
            assert (group, obj) == (t, 0)
            run = None
            continue
        if run is None:
            run = [t, 0]
        assert (group, obj) == tuple(run), (v.groups, v.objects)
        run[1] += 1


@requires_certs
@_TRANSPORTS
@_DRAFTS
async def test_each_viewer_sees_its_own_session(monkeypatch, draft, use_quic):
    """Full reports, every 2 s: two viewers share one track and each has
    another of its own."""
    async with (_relay(monkeypatch, draft, use_quic, interval=2.0,
                       sets="full") as connect,
                connect() as pub, connect() as s1, connect() as s2,
                connect() as s3):
        for ns in ("an/shared", "an/one", "an/two"):
            await _publish(pub, ns)
        one, two = _Viewer(s1), _Viewer(s2)
        rids = {}
        for v, ns in ((one, "an/one"), (two, "an/two")):
            await v.follow()
            rids[v] = [(await v.watch("an/shared")).request_id]
            last = await v.watch(ns)
            rids[v].append(last.request_id)
        await asyncio.gather(one.next(3, 2.0), two.next(3, 2.0))
        reporter = connect.server.session_analytics.reporter_id
        assert reporter == relay._analytics_reporter_id(0)
        for v, ns in ((one, "an/one"), (two, "an/two")):
            assert v.media > 0
            n = _server_side(connect, v)._analytics_track.n
            report = v.reports[-1]
            assert report["reporter"] == {
                "id": reporter, "relay": True,
                "displayName": connect.server.session_analytics.display_name}
            assert _watched(report) == sorted([(ns, "t"), ("an/shared", "t")])
            sets = check_report(report)
            own, (transport,) = _own(report), sets["transport"]
            assert own["id"] == f"session:{n}" and own["role"] == "server"
            assert transport["id"] == f"transport:{n}"
            assert {s["id"] for s in sets["subscription"]} == {
                f"subscription:{n}:{r}" for r in rids[v]}
            assert all(s["paused"] is False for s in sets["subscription"])
            assert {_own(r)["sessionUid"] for r in v.reports} == {
                f"{v.session.session_uid:016x}"}
            assert own["version"] == f"draft-{draft}"
            assert own["binding"] == ("quic" if use_quic else "webtransport")
            assert transport["bytesSent"] > 0 and transport["smoothedRtt"] > 0
            for r in v.reports:
                assert "role" not in r["reporter"]
                for s in r["sets"]:
                    assert not {"cwnd", "forward"} & set(s), s
            # One group on streams, its ID the first report's time; 2 s
            # or more apart.
            _one_group(v)
            assert all(b - a >= 1990 for a, b in zip(v.times, v.times[1:]))
            assert not any(v.datagrams) and v.priorities == {255}
            assert [r["sequence"] for r in v.reports] == list(
                range(len(v.reports)))
        assert _own(one.reports[-1])["id"] != _own(two.reports[-1])["id"]
        for v, other in ((one, two), (two, one)):
            assert f"{other.session.session_uid:016x}" not in json.dumps(
                v.reports)
        assert "an/two" not in {n for r in one.reports for n, _ in _watched(r)}
        assert "an/one" not in {n for r in two.reports for n, _ in _watched(r)}
        # The session that does not subscribe has no track, timer or task.
        assert _server_side(connect, _Viewer(s3))._analytics_track is None
        # One subscription fewer.
        last.unsubscribe()
        await two.next(2, 2.0)
        assert _watched(two.reports[-1]) == [("an/shared", "t")]
        # Not a track of the relay, and nobody upstream was asked for it.
        assert connect.relayed and _NS not in connect.relayed
        assert all(ns[:1] != _NS for ns, _ in relay._tracks)
        assert all(ns[:1] != _NS for ns in relay._announced)
        assert all(ns[:1] != _NS for i in relay._sessions.values()
                   for ns in i["ns"])
        assert {r["session_uid"] for r in await relay._session_rows()} == {
            f"{s.session_uid:016x}" for s in (pub, s1, s2)}


@requires_certs
@_TRANSPORTS
@pytest.mark.parametrize("draft", [18, 22])
async def test_a_viewer_sees_its_requests(monkeypatch, draft, use_quic):
    """Full reports: a viewer of two tracks that asks for a third nobody
    publishes sees its SUBSCRIBEs as the relay counts them, its own count
    the same."""
    async with (_relay(monkeypatch, draft, use_quic, interval=0.2,
                       sets="full") as connect,
                connect() as pub, connect() as session):
        for ns in ("rq/one", "rq/two"):
            await _publish(pub, ns)
        v = await _Viewer(session).follow()
        for ns in ("rq/one", "rq/two"):
            await v.watch(ns)
        with pytest.raises(MOQTRequestError) as err:
            await session.subscribe("rq/none", "t", wait_response=True)
        assert err.value.error_code == RequestErrorCode.DOES_NOT_EXIST
        n = _server_side(connect, v)._analytics_track.n
        want = {"id": f"requests:{n}:subscribe:incoming", "count": 4,
                "succeeded": 3, "failed": 1, "cancelled": 0, "active": 0,
                "errorCodes": [[int(RequestErrorCode.DOES_NOT_EXIST), 1]]}

        def seen(report):
            return [{k: s.get(k) for k in want}
                    for s in check_report(report)["requests"]]
        await _until(lambda: v.reports and seen(v.reports[-1]) == [want])
        (s,) = check_report(v.reports[-1])["requests"]
        assert (s["kind"], s["direction"]) == ("subscribe", "incoming")
        assert s["responseTime"]["count"] == 4
        (own,) = request_sets(session, n, 0)
        assert own["id"] == f"requests:{n}:subscribe:outgoing"
        assert {k: own.get(k) for k in want if k != "id"} == {
            k: x for k, x in want.items() if k != "id"}


@requires_certs
@_TRANSPORTS
@pytest.mark.parametrize("draft", [18, 22])
async def test_minimal_reports_by_default(monkeypatch, draft, use_quic):
    """Two viewers with two tracks each: the session set and the reporter
    only, at the interval set; the session's own setup time."""
    assert relay.parse_args([]).session_analytics_sets == "minimal"
    async with (_relay(monkeypatch, draft, use_quic) as connect,
                connect() as pub, connect() as s1, connect() as s2):
        for ns in ("an/one", "an/two"):
            await _publish(pub, ns)
        viewers = [_Viewer(s) for s in (s1, s2)]
        for v in viewers:
            await v.follow()
            for ns in ("an/one", "an/two"):
                await v.watch(ns)
        await asyncio.gather(*(v.next(3) for v in viewers))
        for v in viewers:
            end = _server_side(connect, v)
            assert end._analytics_track.interval == 1.0
            n = end._analytics_track.n
            for report in v.reports:
                assert set(report) == {"version", "reporter", "generatedAt",
                                       "sequence", "sets"}
                serve = connect.server.session_analytics
                assert report["reporter"] == {
                    "id": serve.reporter_id, "relay": True,
                    "displayName": serve.display_name}
                (own,) = report["sets"]
                assert own.pop("startedAt") <= report["generatedAt"]
                assert own == {
                    "type": "session", "id": f"session:{n}",
                    "timestamp": report["generatedAt"], "role": "server",
                    "version": f"draft-{draft}",
                    "binding": "quic" if use_quic else "webtransport",
                    "state": "established", "setupTime": end.setup_time,
                    "goawayCount": 0,
                    "sessionUid": f"{v.session.session_uid:016x}"}
            assert 0 < end.setup_time < 5
            assert all(b - a >= 990 for a, b in zip(v.times, v.times[1:]))
            assert v.media > 0 and not any(v.datagrams)


_LONG = "an/" + "x" * 600
# Bytes under a datagram that a report meant to fit one keeps.
_DATAGRAM_MARGIN = 150


@requires_certs
@_TRANSPORTS
@pytest.mark.parametrize("draft", [18, 22])
async def test_datagram_delivery_when_it_fits(monkeypatch, draft, use_quic):
    """--session-analytics-delivery datagram: each of two viewers is sent
    its reports as datagrams while they fit one, on streams while they do
    not. The sets asked for keep the reports that should fit well under a
    datagram, on either transport."""
    async with (_relay(monkeypatch, draft, use_quic, sets="full",
                       delivery="datagram") as connect,
                connect() as pub, connect() as s1, connect() as s2):
        for ns in (_LONG, _LONG + "y", "an/one"):
            await _publish(pub, ns)
        big, small = _Viewer(s1), _Viewer(s2)
        room = (_server_side(connect, big).datagram_max_payload()
                - _DATAGRAM_HEADER)

        def fits(report):
            return len(_encode(report).encode()) <= room - _DATAGRAM_MARGIN
        for v in (big, small):
            # Full sets come near a datagram's size.
            _server_side(connect, v).set_peer_report_request(
                {"metricSets": ["session", "transport"]})
            await v.follow()
            await v.next(2)
            # The first report can land before the SUBSCRIBE returns.
            served = _server_side(connect, v)._analytics_track
            detail = (room, served._datagram_max, served.mapping,
                      [len(_encode(r).encode()) for r in v.reports],
                      v.datagrams)
            assert len(v.datagrams) >= 2 and all(v.datagrams), detail
            assert all(map(fits, v.reports)), detail
        for v in (big, small):
            _server_side(connect, v).set_peer_report_request(
                {"metricSets": ["subscription"]})
        tracks = [await big.watch(ns) for ns in (_LONG, _LONG + "y")]
        await small.watch("an/one")
        await _until(lambda: len(_watched(big.reports[-1])) == 2)
        await asyncio.gather(big.next(2), small.next(2))
        assert len(_encode(big.reports[-1])) > room
        assert big.datagrams[-2:] == [False, False]
        assert len(_watched(small.reports[-1])) == 1
        assert small.datagrams[-1] is True and fits(small.reports[-1])
        for t in tracks:
            t.unsubscribe()
        await _until(lambda: not _watched(big.reports[-1]))
        await big.next(2)
        assert big.datagrams[-1] is True and fits(big.reports[-1])
        for v in (big, small):
            _groups_by_delivery(v)
            assert [r["sequence"] for r in v.reports] == list(
                range(len(v.reports)))
            assert v.priorities == {255}
            for r in v.reports:
                check_report(r)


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
        assert all(s._analytics_track is None for s in connect.server._live)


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
                await _until(lambda: not served.ticking, 2.0)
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
        await _until(lambda: not served.ticking, 2.0)
        sent = served.sent
        await asyncio.sleep(1.3)
        assert served.sent == sent
        again = await _Viewer(session).follow()
        # The first report can arrive before follow() returns.
        if not again.reports:
            await again.next()
        report = again.reports[0]
        assert _own(report)["sessionUid"] == f"{session.session_uid:016x}"
        # The track SUBSCRIBEd again numbers on.
        assert report["sequence"] == sent
        times = v.times + again.times
        assert all(b - a >= 990 for a, b in zip(times, times[1:]))


@requires_certs
@_TRANSPORTS
async def test_transport_rates_over_the_set_times_hold(monkeypatch,
                                                       use_quic):
    """A publisher at a steady 400 kb/s of payload follows its session's
    full reports while another reader refreshes the relay's path figures
    at times of its own, as status.json and --otlp do: the rate between
    consecutive transport sets, bytes over timestamps, stays near the
    mean."""
    async with (_relay(monkeypatch, 22, use_quic, sets="full") as connect,
                connect() as pub, connect() as sub):
        PublishedTrack(pub, namespace="rate/a", trackname="t",
                       object_size=500, group_size=50, rate=100).attach()
        await pub.publish_namespace(namespace="rate/a", wait_response=True)
        await _Viewer(sub).watch("rate/a")
        own = await _Viewer(pub).follow()
        end = _server_side(connect, own)
        pick = random.Random(7).uniform

        async def other_reader():
            while True:
                await asyncio.sleep(pick(0.1, 1.5))
                end._path_stats()
        reader = asyncio.ensure_future(other_reader())
        try:
            await own.next(13)
        finally:
            reader.cancel()
    # Past the first reports, which can hold the handshake's figures.
    points = [(t["timestamp"], t["bytesReceived"]) for r in own.reports[2:]
              for t in check_report(r)["transport"]]
    (t0, b0), (t1, b1) = points[0], points[-1]
    # Bits per ms: kb/s.
    mean = (b1 - b0) * 8 / (t1 - t0)
    # Over short spans one object more or less is a large share.
    rates = [round((b - pb) * 8 / (t - pt)) for (pt, pb), (t, b)
             in zip(points, points[1:]) if t - pt >= 600]
    assert 380 < mean < 650 and len(rates) >= 4, (mean, rates)
    assert all(0.7 * mean < r < 1.3 * mean for r in rates), (mean, rates)


@requires_certs
@_TRANSPORTS
async def test_each_transport_set_is_taken_for_its_report(monkeypatch,
                                                          use_quic):
    """A full report's transport figures are taken just before it is
    built, not when the report before asked for them."""
    async with (_relay(monkeypatch, 22, use_quic, sets="full") as connect,
                connect() as pub):
        own = await _Viewer(pub).follow()
        await own.next(4)
    lags = [r["generatedAt"] - t["timestamp"] for r in own.reports[1:]
            for t in check_report(r)["transport"]]
    assert len(lags) >= 3 and all(0 <= lag <= 50 for lag in lags), lags


@requires_certs
@_TRANSPORTS
@pytest.mark.parametrize("draft", [18, 22])
async def test_each_subscription_has_the_values_in_effect(monkeypatch, draft,
                                                          use_quic):
    """Two subscriptions of one viewer: one asks for neither priority nor
    group order, of a track its publisher sends Descending; the other at
    priority 7, then 9 by REQUEST_UPDATE, of an Ascending one."""
    async with (_relay(monkeypatch, draft, use_quic, interval=0.2,
                       sets="full") as connect,
                connect() as pub, connect() as session):
        for name, props in (("down", {0x22: int(GroupOrder.DESCENDING)}),
                            ("up", None)):
            PublishedTrack(pub, namespace="order/a", trackname=name,
                           object_size=100, group_size=10, rate=50,
                           track_properties=props).attach()
        await pub.publish_namespace(namespace="order/a", wait_response=True)
        v = await _Viewer(session).follow()
        down = SubscribedTrack(session, "order/a", "down",
                               on_object=v._object)
        await down.subscribe(timeout=5)
        up = SubscribedTrack(session, "order/a", "up", on_object=v._object)
        await up.subscribe(timeout=5, priority=7)

        def in_effect(report):
            return {s["requestId"]: (s["priority"], s.get("groupOrder"))
                    for s in check_report(report)["subscription"]}
        await v.next(2, 0.2)
        assert in_effect(v.reports[-1]) == {
            down.request_id: (128, "descending"),
            up.request_id: (7, "ascending")}
        await session.request_update(up.request_id, parameters={
            ParamType.SUBSCRIBER_PRIORITY: 9}, wait_response=True)
        await v.next(2, 0.2)
        assert in_effect(v.reports[-1]) == {
            down.request_id: (128, "descending"),
            up.request_id: (9, "ascending")}
        assert v.media > 0


def _final(v, set_id, since=0):
    """The final set `set_id` in the viewer's reports from `since`."""
    return next((s for r in v.reports[since:] for s in r["sets"]
                 if s["id"] == set_id and s.get("ended")), None)


def _after_final(v, *set_ids):
    """Sets with these ids in reports after the one with their final
    sets."""
    i = next(i for i, r in enumerate(v.reports)
             if any(s["id"] == set_ids[0] and s.get("ended")
                    for s in r["sets"]))
    return [s for r in v.reports[i + 1:] for s in r["sets"]
            if s["id"] in set_ids]


@requires_certs
@_TRANSPORTS
@pytest.mark.parametrize("draft", [18, 22])
async def test_the_view_of_two_tracks_each_way(monkeypatch, draft, use_quic):
    """Full reports to a publisher of two tracks the relay subscribes to,
    and to a viewer of both: each track and subscription in its own
    sets, the viewer's outbound-track sets and the publisher's
    inbound-track sets with the relay's own subscriptions. A pause, an
    UNSUBSCRIBE and a PUBLISH_DONE end in final sets."""
    async with (_relay(monkeypatch, draft, use_quic, interval=0.3,
                       sets="full") as connect,
                connect() as pub, connect() as session):
        tracks = {}
        for name, rate in (("t1", 60), ("t2", 20)):
            tracks[name] = PublishedTrack(
                pub, namespace="view/a", trackname=name, object_size=100,
                group_size=10, rate=rate)
            tracks[name].attach()
        await pub.publish_namespace(namespace="view/a", wait_response=True)
        p = await _Viewer(pub).follow()
        v = await _Viewer(session).follow()
        subs = {name: await v.watch("view/a", name) for name in tracks}
        await _until(lambda: v.media > 60)
        await asyncio.gather(v.next(2, 0.3), p.next(2, 0.3))
        nv = _server_side(connect, v)._analytics_track.n
        npub = _server_side(connect, p)._analytics_track.n
        # The relay's SUBSCRIBE to the publisher for each.
        asked = {relay._name_str(key[1]): relay._upstream_request(t)[1]
                 for key, t in relay._tracks.items()}

        report = v.reports[-1]
        sets = check_report(report)
        assert not sets["inbound-track"]
        own = _own(report)
        assert own["goawayCount"] == 0
        assert 0 < report["generatedAt"] - own["startedAt"] < 60_000
        by_rid = {s["requestId"]: s for s in sets["subscription"]}
        outs = {s["id"]: s for s in sets["outbound-track"]}
        sent = {}
        for name, sub in subs.items():
            s = by_rid[sub.request_id]
            t = outs[s["trackId"]]
            assert s["trackId"] == f"outbound-track:{nv}:{sub.request_id}"
            assert (t["namespace"], t["trackName"]) == (["view", "a"], name)
            assert t["subscriptions"] == 1 and t["deliveryMode"] == "subgroup"
            assert t["objectsSent"] == s["objectsSent"] > 0
            sent[name] = t["objectsSent"]
            assert s["paused"] is False and s["totalPauseTime"] == 0.0
            assert 0 <= s["firstObjectTime"] < 5
            # The viewer sent the request.
            assert "responseTime" not in s
        assert sent["t1"] > sent["t2"]

        report = p.reports[-1]
        sets = check_report(report)
        assert not sets["outbound-track"]
        ins = {s["id"]: s for s in sets["inbound-track"]}
        mine = {s["trackName"]: s for s in sets["subscription"]}
        assert set(mine) == set(tracks)
        got = {}
        for name, s in mine.items():
            t = ins[s["trackId"]]
            assert s["requestId"] == asked[name]
            assert s["trackId"] == f"inbound-track:{npub}:{asked[name]}"
            assert t["trackName"] == name and t["deliveryMode"] == "subgroup"
            got[name] = t["objectsReceived"]
            assert s["state"] == "active" and s["paused"] is False
            assert (s["priority"], s["groupOrder"]) == (128, "ascending")
            assert s["responseTime"]["count"] == 1
            assert 0 <= s["responseTime"]["sum"] < 5
            assert 0 <= s["firstObjectTime"] < 5
            assert s["totalPauseTime"] == 0.0
            assert s["repairRequestCount"] == 0
        assert got["t1"] > got["t2"] > 0

        await session.request_update(subs["t2"].request_id, forward=0,
                                     wait_response=True)
        await v.next(3, 0.3)
        by_rid = {s["requestId"]: s for s in check_report(
            v.reports[-1])["subscription"]}
        assert by_rid[subs["t2"].request_id]["paused"] is True
        assert by_rid[subs["t2"].request_id]["totalPauseTime"] > 0
        assert by_rid[subs["t1"].request_id]["paused"] is False
        assert by_rid[subs["t1"].request_id]["totalPauseTime"] == 0.0

        since = len(v.reports)
        subs["t1"].unsubscribe()
        rid = subs["t1"].request_id
        sid, tid = f"subscription:{nv}:{rid}", f"outbound-track:{nv}:{rid}"
        await _until(lambda: _final(v, sid, since))
        await v.next(2, 0.3)
        s, t = _final(v, sid, since), _final(v, tid, since)
        assert s["state"] == "done" and "errorCode" not in s
        assert t["subscriptions"] == 0 and t["objectsSent"] > 0
        assert not _after_final(v, sid, tid)
        assert _watched(v.reports[-1]) == [("view/a", "t2")]

        since_v, since_p = len(v.reports), len(p.reports)
        tracks["t2"].end()
        mine_id = f"subscription:{npub}:{asked['t2']}"
        rid = subs["t2"].request_id
        sid = f"subscription:{nv}:{rid}"
        await _until(lambda: _final(p, mine_id, since_p)
                     and _final(v, sid, since_v))
        await asyncio.gather(v.next(2, 0.3), p.next(2, 0.3))
        for viewer, set_id, kind in (
                (p, mine_id, "inbound-track"), (v, sid, "outbound-track")):
            s = _final(viewer, set_id, 0)
            # TRACK_ENDED.
            assert (s["state"], s["errorCode"]) == ("done", 2), s
            assert _final(viewer, s["trackId"], 0)["type"] == kind
            assert not _after_final(viewer, set_id, s["trackId"])
        # The other track goes on.
        live = {s["trackName"] for s in check_report(
            p.reports[-1])["subscription"] if not s.get("ended")}
        assert live == {"t1"}


@requires_certs
@_TRANSPORTS
@pytest.mark.parametrize("draft", [18, 22])
async def test_the_view_of_tracks_published_to_the_relay(monkeypatch, draft,
                                                         use_quic):
    """A publisher PUBLISHes two tracks nobody subscribes to: the relay
    takes both paused, and its subscription sets say so and count the
    time until a viewer raises one."""
    async with (_relay(monkeypatch, draft, use_quic, interval=0.3,
                       sets="full") as connect,
                connect() as pub, connect() as session):
        p = await _Viewer(pub).follow()
        for name in ("t1", "t2"):
            await PublishedTrack(pub, namespace="pubd/a", trackname=name,
                                 object_size=100, group_size=10,
                                 rate=50).publish()
        await _until(lambda: len(relay._tracks) == 2)
        await p.next(3, 0.3)
        npub = _server_side(connect, p)._analytics_track.n

        def mine():
            sets = check_report(p.reports[-1])
            ins = {s["id"]: s for s in sets["inbound-track"]}
            return {s["trackName"]: (s, ins[s["trackId"]])
                    for s in sets["subscription"]}
        held = mine()
        assert set(held) == {"t1", "t2"}
        for s, t in held.values():
            assert s["paused"] is True and s["totalPauseTime"] > 0
            assert s["trackId"] == f"inbound-track:{npub}:{s['requestId']}"
            # The publisher sent the request; no object yet.
            assert not {"responseTime", "firstObjectTime"} & set(s)
            assert (s["priority"], s["groupOrder"]) == (128, "ascending")
            assert t["objectsReceived"] == 0
        assert held["t1"][0]["requestId"] != held["t2"][0]["requestId"]
        v = _Viewer(session)
        await v.watch("pubd/a", "t1")
        await _until(lambda: v.media > 10)
        await p.next(2, 0.3)
        now = mine()
        assert now["t1"][0]["paused"] is False and now["t2"][0]["paused"]
        assert now["t1"][1]["objectsReceived"] > 0
        assert now["t2"][1]["objectsReceived"] == 0
        await p.next(2, 0.3)
        later = mine()
        assert (later["t1"][0]["totalPauseTime"]
                == now["t1"][0]["totalPauseTime"] > 0)
        assert (later["t2"][0]["totalPauseTime"]
                > now["t2"][0]["totalPauseTime"])


def _inbound(v):
    return check_report(v.reports[-1])["inbound-track"]


# Counted members of an inbound-track set.
_COUNTED = ("objectsReceived", "bytesReceived", "groupsReceived",
            "groupsCompleted", "duplicateCount", "streamsReset",
            "deliveryMode", "largestLocation")


@requires_certs
@_TRANSPORTS
async def test_each_session_sees_only_its_own(monkeypatch, use_quic):
    """Two publishers of one track, serving and standby, and a viewer,
    each following its full reports: each report holds sets of the allowed
    types about its own session alone, under an id that tells no session
    count. The track's counts show only while one publisher has fed it;
    a failover moves nothing of one publisher into the other's view."""
    async with (_relay(monkeypatch, 22, use_quic, interval=0.3,
                       sets="full") as connect,
                connect() as pa, connect() as pb, connect() as sv):
        a, b = await _Viewer(pa).follow(), await _Viewer(pb).follow()
        ta = PublishedTrack(pa, namespace="ha/x", trackname="t",
                            object_size=100, group_size=10, rate=50)
        await ta.publish()
        await _until(lambda: relay._tracks)
        (track,) = relay._tracks.values()
        viewer = await _Viewer(sv).follow()
        await viewer.watch("ha/x")
        await _until(lambda: viewer.media > 10)
        await a.next(2, 0.3)
        # The one feed: the track's counts are its own.
        (mine,) = _inbound(a)
        assert mine["objectsReceived"] > 0 and mine["duplicateCount"] == 0
        assert not _inbound(b)
        tb = PublishedTrack(pb, namespace="ha/x", trackname="t",
                            object_size=100, group_size=10, rate=50)
        await tb.publish()
        await _until(lambda: track.standby and track.merge.multi)
        await a.next(2, 0.3)
        (mine,) = _inbound(a)
        assert not set(_COUNTED) & set(mine), mine
        sub_a = check_report(a.reports[-1])["subscription"][0]
        assert "repairRequestCount" not in sub_a
        # A standby is not a feed of the track.
        assert not _inbound(b)
        since = len(a.reports)
        ta.end()
        await _until(lambda: track.feed is not None and not track.standby)
        await _until(lambda: _inbound(b))
        await asyncio.gather(a.next(1, 0.3), b.next(2, 0.3))
        (theirs,) = _inbound(b)
        assert not set(_COUNTED) & set(theirs), theirs
        assert theirs["id"].split(":")[2] == str(relay._upstream_request(
            track)[1])
        # A's subscription ended, with nothing counted.
        final = _final(a, sub_a["id"], since)
        assert final["state"] == "done"
        assert not set(_COUNTED) & set(_final(a, final["trackId"], since))
        await viewer.next(1, 0.3)
        ends = {v: _server_side(connect, v) for v in (a, b, viewer)}
        tokens = {v: e._analytics_track.n for v, e in ends.items()}
        numbers = {v: str(relay._session_id(e)) for v, e in ends.items()}
    uids = {v: f"{v.session.session_uid:016x}" for v in tokens}
    for v, tok in tokens.items():
        assert re.fullmatch("[0-9a-f]{8}", tok)
        assert tok != numbers[v]
        others = [x for u in tokens if u is not v
                  for x in (tokens[u], uids[u])]
        for r in v.reports:
            check_report(r)
            for s in r["sets"]:
                assert s["type"] in RELAY_VIEW_SETS, s
                assert s["id"].split(":")[1] == tok, s
                assert "peerReporterId" not in s
            text = json.dumps(r)
            assert not any(x in text for x in others)


def _streams_served(connect, v):
    """Streams the relay opened for the viewer's reports."""
    served = _server_side(connect, v)._analytics_track
    return sum(lane.writer.stream_count for lane in served._out.lanes)


@requires_certs
@_TRANSPORTS
@pytest.mark.parametrize("draft", [18, 22])
async def test_reports_are_one_group_on_one_stream(monkeypatch, draft,
                                                   use_quic):
    """Beside a media track of the same session, whose groups go on as
    before, a viewer's reports are the objects of one group on one
    stream."""
    async with (_relay(monkeypatch, draft, use_quic, interval=0.2) as connect,
                connect() as pub, connect() as session):
        await _publish(pub, "an/live")
        v = await _Viewer(session).follow()
        media = []

        def on_media(msg, _size, _ts, group_id, _subgroup):
            if msg.payload:
                media.append((group_id, msg.object_id))
        await SubscribedTrack(session, "an/live", "t",
                              on_object=on_media).subscribe(timeout=5)
        await v.next(5, 0.2)
        _one_group(v)
        assert _streams_served(connect, v) == 1
        await _until(lambda: len({g for g, _ in media}) >= 4)
        groups = sorted({g for g, _ in media})
        assert [g for g, _ in media] == sorted(g for g, _ in media)
        for g in groups[1:-1]:
            assert [o for m, o in media if m == g] == list(range(10)), g


@requires_certs
@_TRANSPORTS
@pytest.mark.parametrize("draft", [18, 22])
async def test_a_resume_starts_a_new_group(monkeypatch, draft, use_quic):
    async with (_relay(monkeypatch, draft, use_quic, interval=0.2) as connect,
                connect() as session):
        v = await _Viewer(session).follow()
        await v.next(2, 0.2)
        served = _server_side(connect, v)._analytics_track
        rid = v.track.request_id
        await session.request_update(rid, forward=0, wait_response=True)
        await _until(lambda: not served.ticking, 0.5)
        await asyncio.sleep(0.3)
        k = len(v.reports)
        _one_group(v)
        await session.request_update(rid, forward=1, wait_response=True)
        await v.next(3, 0.2)
        assert v.groups[k] > v.groups[k - 1]
        _one_group(v, k)
        assert _streams_served(connect, v) == 2


@requires_certs
@_TRANSPORTS
async def test_a_stopped_stream_starts_a_new_group(monkeypatch, use_quic):
    """The viewer stops the reports' stream: the report that finds it
    stopped is lost, the next starts a new group."""
    async with (_relay(monkeypatch, 22, use_quic, interval=0.2) as connect,
                connect() as session):
        v = await _Viewer(session).follow()
        await v.next(2, 0.2)
        first = v.groups[0]
        sid = session._subgroup_stream_by_key[
            (v.track.track_alias, first, 0)]
        session.stream_stop_sending(sid)
        await _until(lambda: v.groups[-1] != first, 3)
        k = v.groups.index(v.groups[-1])
        await v.next(2, 0.2)
        assert v.groups[k] > first
        _one_group(v, k)
        assert v.groups[:k] == [first] * k
        assert v.objects[:k] == list(range(k))
        assert _streams_served(connect, v) == 2


@contextlib.asynccontextmanager
async def _serving_both(draft, use_quic, interval):
    """A server serving `.session/analytics` every `interval` and
    `.session/metrics`; its client session."""
    port = free_udp_port()
    server = MOQTServer(host="127.0.0.1", port=port, certificate=CERT,
                        private_key=KEY, path="/", use_quic=use_quic,
                        supported_drafts=draft, session_metrics=True)
    server.session_analytics = SessionAnalytics(interval=interval)
    handle = await server.serve()
    try:
        async with _client(port, use_quic, draft) as session:
            yield server, session
    finally:
        handle.close()


@requires_certs
@_TRANSPORTS
@pytest.mark.parametrize("draft", [18, 22])
async def test_reports_keep_one_group_beside_the_metrics_track(draft,
                                                               use_quic):
    """Two `.session` tracks on one session: the analytics reports keep
    one group while each metrics report is still a group of its own."""
    async with _serving_both(draft, use_quic, 0.2) as (server, session):
        metrics = []

        def on_metrics(msg, _size, _ts, group_id, _subgroup):
            if msg.payload:
                metrics.append((group_id, msg.object_id))
        await SubscribedTrack(session, ".session", "metrics",
                              on_object=on_metrics).subscribe(timeout=5)
        v = await _Viewer(session, cddl.SERVER_SESSION).follow()
        end = next(iter(server._live))
        await _until(lambda: end._metrics_track is not None and metrics)
        end._metrics_track.interval = 0.2
        await v.next(5, 0.2)
        await _until(lambda: len(metrics) >= 3)
        _one_group(v)
        assert metrics == [(g, 0) for g in range(len(metrics))]
        lanes = end._analytics_track._out.lanes
        assert sum(lane.writer.stream_count for lane in lanes) == 1
        lanes = end._metrics_track._out.lanes
        assert sum(lane.writer.stream_count for lane in lanes) >= len(metrics)


@requires_certs
@_TRANSPORTS
async def test_each_viewer_gets_the_sets_its_request_names(monkeypatch,
                                                           use_quic):
    """Two viewers on one relay asking for different sets: each gets the
    session set and those it names, nothing else."""
    async with (_relay(monkeypatch, 22, use_quic, interval=0.1,
                       sets="full") as connect,
                connect() as s1, connect() as s2):
        connect.server.session_analytics.sets = (
            lambda s, n, now: [dict(_SUBSCRIPTION, id=f"subscription:{n}:2",
                                    sessionId=f"session:{n}"),
                               dict(_INBOUND, id=f"inbound-track:{n}:2",
                                    sessionId=f"session:{n}")])
        viewers = [await _Viewer(s).follow() for s in (s1, s2)]
        await asyncio.gather(*(v.next(1, 0.1) for v in viewers))
        asked = (["inbound-track"], ["transport", "subscription"])
        for v, sets in zip(viewers, asked):
            _server_side(connect, v).set_peer_report_request(
                {"metricSets": sets})
        marks = [len(v.reports) for v in viewers]
        # The first after the request may have been built before it.
        await asyncio.gather(*(v.next(3, 0.1) for v in viewers))
        got = [{tuple(_kinds(r)) for r in v.reports[k + 1:]}
               for v, k in zip(viewers, marks)]
        assert got == [{("session", "inbound-track")},
                       {("session", "transport", "subscription")}], got


@requires_certs
@_TRANSPORTS
async def test_one_scheduler_serves_viewers_at_their_own_intervals(
        monkeypatch, use_quic):
    """Three viewers on one server's scheduler: their reports spread out,
    follow each viewer's requested interval, and stop and come back with
    its Forward State while the others go on."""
    asked = (200, 300, 500)
    async with (_relay(monkeypatch, 22, use_quic, interval=0.1) as connect,
                connect() as s1, connect() as s2, connect() as s3):
        viewers = [await _Viewer(s).follow() for s in (s1, s2, s3)]
        await asyncio.gather(*(v.next(2, 0.1) for v in viewers))
        sched = connect.server._report_scheduler
        assert _tasks_of(sched) == [sched._task]
        # The second report of each comes up to an interval late.
        seconds = [v.times[1] - v.times[0] for v in viewers]
        assert all(90 <= g <= 230 for g in seconds), seconds
        assert len(set(seconds)) > 1, seconds
        ends = [_server_side(connect, v) for v in viewers]
        for end, ms in zip(ends, asked):
            assert end._analytics_track._peer is connect.server
            end.set_peer_report_request({"reportInterval": ms})
        marks = [len(v.reports) for v in viewers]
        await asyncio.gather(*(v.next(4, ms / 1000)
                               for v, ms in zip(viewers, asked)))
        for v, k, ms in zip(viewers, marks, asked):
            # The first after the request may have been due before it.
            gaps = sorted(b - a for a, b in zip(v.times[k + 1:],
                                                v.times[k + 2:]))
            assert gaps and gaps[0] >= ms - 10, (ms, gaps)
            assert gaps[len(gaps) // 2] < 1.5 * ms, (ms, gaps)
        held, rid = ends[0]._analytics_track, viewers[0].track.request_id
        await s1.request_update(rid, forward=0, wait_response=True)
        await _until(lambda: not held.ticking, 0.5)
        sent, others = held.sent, [e._analytics_track.sent for e in ends[1:]]
        await asyncio.sleep(1.1)
        assert held.sent == sent
        assert all(e._analytics_track.sent > n
                   for e, n in zip(ends[1:], others))
        await s1.request_update(rid, forward=1, wait_response=True)
        await _until(lambda: held.sent > sent, 0.5)


@requires_certs
@_TRANSPORTS
async def test_forced_levels_slow_and_trim_two_viewers_reports(
        monkeypatch, use_quic):
    """Full reports every 0.1 s: at level 1 they come 4x apart, at 2 also
    minimal, at 3 also at least the floor apart; at 0 as before."""
    monkeypatch.setattr(relay, "_analytics_level", 0)
    monkeypatch.setattr(relay, "_analytics_serves", [])
    monkeypatch.setattr(relay, "SESSION_REPORTS_AT", (
        (1.0, 0.0, False), (4.0, 0.0, False), (4.0, 0.0, True),
        (4.0, 0.6, True)))
    full = ["session", "transport", "requests"]
    async with (_relay(monkeypatch, 22, use_quic, interval=0.1,
                       sets="full") as connect,
                connect() as s1, connect() as s2):
        viewers = [await _Viewer(s).follow() for s in (s1, s2)]
        await asyncio.gather(*(v.next(2, 0.1) for v in viewers))
        for level, gap, types in ((1, 400, full), (2, 400, ["session"]),
                                  (3, 600, ["session"]), (0, 100, full)):
            relay._set_analytics_level(level)
            marks = [len(v.reports) for v in viewers]
            await asyncio.gather(*(v.next(3, gap / 1000) for v in viewers))
            # The first report may have been made before the change.
            for v, k in zip(viewers, marks):
                assert all([s["type"] for s in r["sets"]] == types
                           for r in v.reports[k + 1:]), level
                times = v.times[k + 1:]
                gaps = [b - a for a, b in zip(times, times[1:])]
                assert gaps and min(gaps) >= gap - 10, (level, gaps)
                if not level:
                    assert min(gaps) < 300, gaps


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


def _settings(args):
    return (args.session_analytics, args.session_analytics_interval,
            args.session_analytics_sets, args.session_analytics_delivery)


async def test_the_settings_from_the_command_line_and_config(monkeypatch,
                                                             tmp_path):
    assert _settings(relay.parse_args([])) == (False, 2.0, "minimal",
                                               "stream")
    given = relay.parse_args([
        "--session-analytics", "--session-analytics-interval", "5",
        "--session-analytics-sets", "full",
        "--session-analytics-delivery", "datagram"])
    assert _settings(given) == (True, 5.0, "full", "datagram")
    path = tmp_path / "relay.toml"
    path.write_text('session-analytics = true\n'
                    'session-analytics-interval = 3.5\n'
                    'session-analytics-sets = "full"\n'
                    'session-analytics-delivery = "datagram"\n')
    config = relay.parse_args(["--config", str(path)])
    assert _settings(config) == (True, 3.5, "full", "datagram")
    # The command line wins over the file.
    assert relay.parse_args(["--config", str(path),
                             "--session-analytics-interval", "1"]
                            ).session_analytics_interval == 1.0
    for flag, value in (("--session-analytics-sets", "some"),
                        ("--session-analytics-delivery", "fast")):
        with pytest.raises(SystemExit):
            relay.parse_args([flag, value])
    for name, value in (("_session_analytics", False),
                        ("_session_analytics_interval_s", 2.0),
                        ("_session_analytics_sets", "minimal"),
                        ("_session_analytics_delivery", "stream")):
        monkeypatch.setattr(relay, name, value)
    relay._take_session_analytics(config)
    port = free_udp_port()
    server = relay._build_server("127.0.0.1", port, CERT, KEY,
                                 use_quic=True, draft=22)
    serve = server.session_analytics
    assert (serve.interval, serve.full, serve.datagrams) == (3.5, True, True)
    assert serve.sets is relay._session_view_sets
    assert serve.session_members is None
    from aiomoqt.tools.relay_events import display_name
    assert serve.display_name == display_name(relay._analytics_name(port))
    assert serve.reporter_id == relay._analytics_reporter_id(0)
    relay._take_session_analytics(relay.parse_args(
        ["--session-analytics-interval", "0.25"]))
    assert relay._session_analytics_interval_s == 0.25
    for value in ("0", "-1", "0.0004", "nan", "inf"):
        with pytest.raises(SystemExit):
            relay._take_session_analytics(relay.parse_args(
                ["--session-analytics-interval", value]))


def test_the_reporter_id_is_the_relays(monkeypatch):
    """Its --otlp reports' when they are on, else one for the run made
    the same way."""
    monkeypatch.setattr(relay, "_events", None)
    monkeypatch.setattr(relay, "_reporter_id", None)
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "")
    made = relay._analytics_reporter_id(4443)
    host = re.sub(r"[^A-Za-z0-9._-]", "_", socket.gethostname())
    assert re.fullmatch(re.escape(f"{host}_4443"[:55]) + r"\.[0-9a-f]{8}",
                        made)
    assert relay._analytics_reporter_id(4443) == made
    reports = SimpleNamespace(reporter_id="relay-h_4443.0123abcd")
    monkeypatch.setattr(relay, "_events", SimpleNamespace(
        reports=reports, name="relay-h:4443", boot_id="fedcba98" * 2))
    assert relay._analytics_reporter_id(4443) == "relay-h_4443.0123abcd"
    relay._events.reports = None
    assert relay._analytics_reporter_id(4443) == "relay-h_4443.fedcba98"


@requires_certs
async def test_the_session_uid_is_in_sessions_json_only(tmp_path):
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
                want = {_own(v.reports[-1])["sessionUid"] for v in viewers}
                assert want == {f"{s.session_uid:016x}" for s in (s1, s2)}
                rows = await _listed(edge_root, 2)
                assert {r["session_uid"] for r in rows} == want
                status = json.loads(
                    (edge_root / "status/status.json").read_text())
                assert {t["namespace"] for t in status["tracks"]} == {
                    "an/live"}
                upstream = await _listed(origin_root, 2)
                assert not want & {r["session_uid"] for r in upstream}
    finally:
        if edge is not None:
            stop(edge)
        stop(origin)
    texts = {**_files(edge_root), **_files(origin_root),
             "clients": "\n".join(m for _, m in lines)}
    assert {"status.json", "relay.log", "out"} <= {
        p.name for p in texts if p != "clients"}
    for uid in (int(u, 16) for u in want):
        for where, text in texts.items():
            assert not _shown(text, uid), where
    origin_text = "".join(_files(origin_root).values())
    assert "analytics" not in origin_text.replace(
        "session_analytics", "").replace('"analytics_level"', "").replace(
        '"analytics_trips"', "")
