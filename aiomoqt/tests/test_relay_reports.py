"""aiomoqt-relay --otlp Metric Reports: the sets and members built from a
session's messages and a stub of the relay's state, the final sets of what
ended, the parts of a large sample, and their OTLP records."""
import asyncio
import itertools
import json
import logging
import time

import pytest

from aiomoqt.context import canonical_request_error, profile_for
from aiomoqt.messages import (PublishOk, RequestError, RequestUpdate,
                              Subscribe, SubscribeDone, SubscribeOk)
from aiomoqt.messages.publish import Publish
from aiomoqt.tools import relay_events
from aiomoqt.tools.relay_events import (REPORT_EVENT, REPORT_SCOPE,
                                        RelayEvents, RelayReports,
                                        reporter_id, track_names)
from aiomoqt.types import ParamType, SubscribeDoneCode
from aiomoqt.utils import otlp

from aiomoqt.tests._otlp import Collector

_NS = (b"live", b"show")


class _Session:
    """What the observer and the session sets read of a session."""

    def __init__(self):
        self.negotiated_draft = 22
        self._is_wt = False
        self._is_client = False
        self._close_err = None
        self._log_quiet = False
        self._profile = profile_for(22)
        self.session_uid = 0x0123456789ABCDEF
        self._observer = None
        self._peer_addr = ("203.0.113.7", 4433)
        self.stats = {"bytes_sent": 9000, "bytes_received": 700, "lost": 2,
                      "rtt_sample": 21000, "rtt": 25000, "rtt_min": 15000,
                      "rtt_variant": 4000, "cwin": 64000,
                      "bytes_in_transit": 1200}

    def _path_stats(self):
        return dict(self.stats)

    def _note_peer_address(self):
        pass


def _members(session, request_id, key, sending, sub):
    """The relay's counters, as a stub."""
    if sending:
        return "d", {"objectsDropped": 3}, {
            "objectsDropped": 3, "objectsExpired": 1, "queuedObjects": 2,
            "queuedBytes": 200, "deliveryStallCount": 0,
            "deliveryStallThreshold": 10.0}
    return None, {"objectsReceived": 40, "bytesReceived": 4000}, {}


def _relay_sets(now_ms):
    return {"tracks": 1, "bytesReceived": 4000}, [relay_events.metric_set(
        "relay-track", "relay-track:live/show/video", now_ms,
        namespace=["live", "show"], trackName="video", objectsReceived=40)]


def _events(**kw):
    kw.setdefault("members", _members)
    kw.setdefault("relay_sets", _relay_sets)
    return RelayEvents(otlp.settings("http://127.0.0.1:9", {}), port=4443,
                       version="0.15.0", ids=itertools.count(1),
                       counters=lambda *a: (None, {}), **kw)


def _session(events, n):
    """A session set up, observed as session `n`."""
    s = _Session()
    o = relay_events._Observer(events, s, n, {"session": n})
    s._observer = o
    events.sessions[n] = o
    o.ready = True
    o.started_ms = 1_797_800_000_000 + n
    o.setup_s = 0.21
    return s, o


def _subscribe(s, req, forward=1, name=b"video"):
    """A viewer's SUBSCRIBE, and the relay's SUBSCRIBE_OK."""
    o = s._observer
    o.received(s, Subscribe(request_id=req, track_namespace=_NS,
                            track_name=name, priority=64, group_order=0,
                            forward=forward))
    o.sent(s, SubscribeOk(request_id=req, track_alias=req, group_order=1))


def _reports(events):
    """(attributes, report) of each report queued on the exporter."""
    return [(r.attributes, json.loads(r.body))
            for r, _ in events.exporter._queue if r.scope == REPORT_SCOPE]


def _sets(events):
    return {s["id"]: s for _, r in _reports(events) for s in r["sets"]}


def _report(events):
    events.exporter._queue.clear()
    asyncio.run(events.report())
    return _sets(events)


def test_reporter_id():
    assert reporter_id("edge-1.example.com", "3f9a2b7c") == (
        "edge-1.example.com.3f9a2b7c")
    assert reporter_id("host:4443", "3f9a2b7c") == "host_4443.3f9a2b7c"
    long = reporter_id("x" * 100, "3f9a2b7c")
    assert len(long) == 64 and long.endswith(".3f9a2b7c")
    events = _events()
    assert events.reports.reporter_id == (
        f"{events.name.replace(':', '_')}.{events.boot_id[:8]}")


def test_track_names():
    assert track_names(((b"a", "é".encode()), b"\xff")) == (
        ["a", "é"], "\\xff")


def test_no_reports_at_interval_0():
    assert _events(interval=0).reports is None


def test_the_sets_of_a_relay_and_its_sessions():
    events = _events()
    s, o = _session(events, 1)
    _subscribe(s, 4)
    events.first_object(s, 4)
    up, _ = _session(events, 2)
    up._is_client = True
    up._observer.received(up, Publish(request_id=1, track_namespace=_NS,
                                      track_name=b"video", track_alias=9,
                                      group_order=2, forward=1))
    up._observer.sent(up, PublishOk(request_id=1, forward=1, priority=7))
    sets = _report(events)
    (attributes, report), = _reports(events)
    assert attributes == {
        "reporter.id": events.reports.reporter_id, "report.relay": True,
        "report.version": "draft-00", "report.sequence": 0, "report.part": 1,
        "report.parts": 1}
    assert report["reporter"] == {"id": events.reports.reporter_id,
                                  "relay": True}
    relay = sets["relay:1"]
    assert (relay["name"], relay["software"], relay["sessions"],
            relay["tracks"], relay["bytesReceived"]) == (
        events.name, "aiomoqt-relay 0.15.0", 2, 1, 4000)
    assert relay["startedAt"] == int(events.started * 1000)
    assert report["sets"][0]["id"] == "relay:1"
    assert report["sets"][1]["id"] == "relay-track:live/show/video"
    session = sets["session:1"]
    assert session == {
        "type": "session", "id": "session:1",
        "timestamp": session["timestamp"], "role": "server",
        "transportId": "transport:1", "version": "draft-22",
        "binding": "quic", "state": "established", "setupTime": 0.21,
        "startedAt": 1_797_800_000_001, "goawayCount": 0}
    assert sets["session:2"]["role"] == "client"
    transport = sets["transport:1"]
    assert (transport["bytesSent"], transport["smoothedRtt"],
            transport["sessionId"]) == (9000, 0.025, "session:1")
    outbound = sets["outbound-track:1:4"]
    assert outbound == {
        "type": "outbound-track", "id": "outbound-track:1:4",
        "timestamp": outbound["timestamp"], "namespace": ["live", "show"],
        "trackName": "video", "sessionId": "session:1",
        "objectsDropped": 3, "subscriptions": 1}
    sub = sets["subscription:1:4"]
    assert 0 <= sub.pop("firstObjectTime") < 1
    assert sub == {
        "type": "subscription", "id": "subscription:1:4",
        "timestamp": sub["timestamp"], "namespace": ["live", "show"],
        "trackName": "video", "sessionId": "session:1",
        "trackId": "outbound-track:1:4", "requestId": 4, "state": "active",
        "paused": False, "priority": 64, "groupOrder": "ascending",
        "totalPauseTime": 0.0, "objectsDropped": 3, "objectsExpired": 1,
        "queuedObjects": 2, "queuedBytes": 200, "deliveryStallCount": 0,
        "deliveryStallThreshold": 10.0}
    inbound = sets["inbound-track:2:1"]
    assert (inbound["objectsReceived"], inbound["bytesReceived"]) == (
        40, 4000)
    received = sets["subscription:2:1"]
    assert (received["trackId"], received["priority"],
            received["groupOrder"], received["paused"]) == (
        "inbound-track:2:1", 7, "descending", False)
    assert "firstObjectTime" not in received
    assert "203.0.113" not in json.dumps(report)
    assert "sessionUid" not in session


def test_session_uid_only_when_asked_for():
    events = _events(session_uid=True)
    s, _ = _session(events, 1)
    assert _report(events)["session:1"]["sessionUid"] == "0123456789abcdef"


def test_pause_time_and_a_goaway():
    events = _events()
    s, o = _session(events, 1)
    _subscribe(s, 4, forward=0)
    assert _report(events)["subscription:1:4"]["paused"] is True
    time.sleep(0.05)
    o.received(s, RequestUpdate(request_id=6, existing_request_id=4,
                                parameters={ParamType.FORWARD: 1,
                                            ParamType.SUBSCRIBER_PRIORITY: 9}))
    time.sleep(0.05)
    sub = _report(events)["subscription:1:4"]
    assert sub["paused"] is False and sub["priority"] == 9
    assert 0.05 <= sub["totalPauseTime"] < 0.5
    o.received(s, RequestUpdate(request_id=8, existing_request_id=4,
                                parameters={ParamType.FORWARD: 0}))
    time.sleep(0.05)
    sub = _report(events)["subscription:1:4"]
    assert sub["paused"] is True and sub["totalPauseTime"] >= 0.1
    o.sent(s, relay_events.GoAway(new_session_uri=""))
    assert _report(events)["session:1"]["state"] == "draining"


def test_a_subscription_that_ends_is_reported_once_more():
    events = _events()
    s, o = _session(events, 1)
    for req in (4, 6, 8):
        _subscribe(s, req, name=b"t%d" % req)
    _report(events)
    o.sent(s, SubscribeDone(request_id=4,
                            status_code=SubscribeDoneCode.TOO_FAR_BEHIND,
                            reason="slow from 203.0.113.7"))
    o.cancelled(s, 6)
    o.sent(s, RequestError(request_id=8, error_code=0x10, reason="gone"))
    sets = _report(events)
    behind = sets["subscription:1:4"]
    assert (behind["ended"], behind["state"], behind["errorCode"],
            behind["reason"]) == (True, "error", 5, "slow from [address]")
    assert sets["outbound-track:1:4"]["ended"] is True
    assert sets["outbound-track:1:4"]["subscriptions"] == 0
    left = sets["subscription:1:6"]
    assert (left["ended"], left["state"]) == (True, "done")
    assert "errorCode" not in left and "reason" not in left
    refused = sets["subscription:1:8"]
    assert (refused["state"], refused["errorCode"], refused["reason"]) == (
        "error", canonical_request_error(0x10, s._profile), "gone")
    assert "ended" not in sets["session:1"]
    assert not [i for i in _report(events) if i.endswith((":4", ":6", ":8"))]


@pytest.mark.parametrize("code, reason, state", [
    (0, "", "done"), (3, "bad 198.51.100.4", "error")])
def test_a_session_that_ends_is_reported_once_more(code, reason, state):
    events = _events()
    s, o = _session(events, 1)
    _subscribe(s, 4)
    _report(events)
    s.stats = {}
    o.closed(s, code, reason, False, None, None)
    sets = _report(events)
    (_, report), = _reports(events)
    ids = [x["id"] for x in report["sets"]]
    assert ids[2:] == ["session:1", "transport:1", "outbound-track:1:4",
                       "subscription:1:4"]
    session = sets["session:1"]
    assert (session["state"], session["ended"], session["errorCode"]) == (
        "closed", True, code)
    assert session.get("reason") == (reason.replace("198.51.100.4",
                                                    "[address]") or None)
    transport = sets["transport:1"]
    assert transport["ended"] is True and transport["bytesSent"] == 9000
    assert sets["subscription:1:4"]["state"] == state
    assert sets["relay:1"]["sessions"] == 0
    assert set(_report(events)) == {"relay:1", "relay-track:live/show/video"}


def test_a_transport_close_has_no_error_code():
    events = _events()
    s, o = _session(events, 1)
    o.closed(s, 0, "", False, None, "idle timeout")
    session = _report(events)["session:1"]
    assert session["ended"] is True and "errorCode" not in session


def test_a_session_not_set_up_is_not_reported():
    events = _events()
    s, o = _session(events, 1)
    o.ready = False
    assert "session:1" not in _report(events)
    o.closed(s, 0, "", False, None, None)
    assert "session:1" not in _report(events)


def test_parts():
    """The relay-wide sets in the first part only; a session's sets whole
    in one; a group too large alone has a part of its own."""
    r = RelayReports(None, "r.00000000", limit=1000)
    relay = ["r" * 300]
    groups = [["a" * 200, "b" * 200], ["c" * 300], ["d" * 1500], ["e" * 10]]
    assert r.parts(relay, groups) == [
        relay + groups[0], groups[1], groups[2], groups[3]]
    assert r.parts(relay, []) == [relay]


def test_a_large_sample_in_parts(monkeypatch):
    events = _events()
    monkeypatch.setattr(events.reports, "limit", 3000)
    # The observers hold their sessions weakly.
    sessions = [_session(events, n)[0] for n in range(1, 13)]
    for n, s in enumerate(sessions, 1):
        for req in range(0, 2 * n, 2):
            _subscribe(s, req)
    _report(events)
    _report(events)
    reports = _reports(events)
    first = [a for a, _ in reports]
    parts = first[0]["report.parts"]
    assert parts > 3 and len(reports) == parts
    assert [a["report.part"] for a in first] == list(range(1, parts + 1))
    assert [a["report.sequence"] for a in first] == list(
        range(parts, 2 * parts))
    assert len({r["generatedAt"] for _, r in reports}) == 1
    where = {}
    for i, (_, r) in enumerate(reports):
        assert r["sequence"] == first[i]["report.sequence"]
        assert len(json.dumps(r, separators=(",", ":"))) <= 3000 or len(
            {s.get("sessionId", s["id"]) for s in r["sets"]}) == 1
        for s in r["sets"]:
            n = (s["id"] if s["type"] == "session" else s.get("sessionId"))
            where.setdefault(n, set()).add(i)
            if s["type"] in ("relay", "relay-track"):
                assert i == 0
    assert all(len(found) == 1 for found in where.values())
    assert len([n for n in where if n]) == 12


def test_report_records_are_sent_whole():
    """Scope, event name and attributes; the body as built, past 2 KB, and
    not scrubbed, unlike a log line."""
    with Collector() as c:
        events = RelayEvents(otlp.settings(c.url, {}), port=1, version="v",
                             ids=itertools.count(1), counters=None,
                             relay_sets=lambda now_ms: ({}, [
                                 relay_events.metric_set(
                                     "relay-track", f"relay-track:{i}",
                                     now_ms, namespace=["203.0.113.7"],
                                     trackName="token=x" * 20)
                                 for i in range(30)]))
        events.exporter._flush_s = 0.05
        events.exporter.start()
        asyncio.run(events.report())
        events.exporter.put(otlp.Record(
            1, otlp.severity(logging.INFO), {}, body="from 203.0.113.7"))
        events.exporter.close(5)
        report, = [r for r in c.records() if r["scope"] == REPORT_SCOPE]
        line, = c.lines()
    body = report["body"]["stringValue"]
    built = json.loads(body)
    assert len(body.encode()) > 4096 and "203.0.113.7" in body
    assert body == json.dumps(built, separators=(",", ":"))
    assert report["eventName"] == REPORT_EVENT
    assert report["timeUnixNano"] == str(built["generatedAt"] * 1_000_000)
    assert report["attributes"] == {
        "reporter.id": built["reporter"]["id"], "report.relay": True,
        "report.version": "draft-00", "report.sequence": 0,
        "report.part": 1, "report.parts": 1}
    assert line["body"]["stringValue"] == "from 203.0.113.0/24"
