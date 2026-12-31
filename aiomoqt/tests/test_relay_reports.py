"""aiomoqt-relay --otlp Metric Reports: the sets and members built from a
session's messages and a stub of the relay's state, the final sets of what
ended, the parts of a large sample, and their OTLP records."""
import asyncio
import itertools
import json
import logging
import time
import types
import weakref

import pytest

from aiomoqt.context import canonical_request_error, profile_for
from aiomoqt.messages import (PublishOk, RequestError, RequestUpdate,
                              Subscribe, SubscribeDone, SubscribeOk)
from aiomoqt.messages.publish import Publish
from aiomoqt.tools import relay_events
from aiomoqt.tools.relay_events import (REPORT_EVENT, REPORT_SCOPE,
                                        RelayEvents, RelayReports,
                                        reporter_id, track_names)
from aiomoqt.types import GroupOrder, ParamType, SubscribeDoneCode
from aiomoqt.utils import otlp

from aiomoqt.tests import _report_cddl as cddl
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


async def _relay_sets(now_ms, served, turn, dropped, final=False):
    return {"tracks": 1, "bytesReceived": 4000}, [relay_events.metric_set(
        "relay-track", "relay-track:live/show/video", now_ms,
        namespace=["live", "show"], trackName="video", objectsReceived=40,
        subscribers=len(served.get((_NS, b"video"), ())),
        ended=True if final else None)]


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


# Each RelayEvents' reports so far, for the rules over several.
_CHECKED = weakref.WeakKeyDictionary()


def _report(events):
    """A report's sets, checked against -00 after the earlier reports."""
    events.exporter._queue.clear()
    asyncio.run(events.report())
    checked = _CHECKED.setdefault(events, cddl.Reports(cddl.RELAY_OTLP))
    for _, report in _reports(events):
        checked.check(report)
    return _sets(events)


def test_reporter_id():
    assert reporter_id("edge-1.example.com", "3f9a2b7c") == (
        "edge-1.example.com.3f9a2b7c")
    assert reporter_id("host:4443", "3f9a2b7c") == "host_4443.3f9a2b7c"
    long = reporter_id("x" * 100, "3f9a2b7c")
    assert len(long) == 64 and long.endswith(".3f9a2b7c")
    events = _events()
    assert events.reports.reporter_id == reporter_id(
        events.name, events.boot_id[:8])
    assert len(events.reports.reporter_id) <= 64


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
                                  "relay": True, "displayName": events.name}
    relay = sets["relay:1"]
    assert (relay["name"], relay["software"], relay["sessions"],
            relay["subscribers"], relay["queuedBytes"], relay["tracks"],
            relay["bytesReceived"]) == (
        events.name, "aiomoqt-relay 0.15.0", 2, 1, 200, 1, 4000)
    assert sets["relay-track:live/show/video"]["subscribers"] == 1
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


def _in_effect(sets, n, req):
    s = sets[f"subscription:{n}:{req}"]
    return s.get("priority"), s.get("groupOrder")


def test_the_priority_and_group_order_in_effect():
    """A SUBSCRIBE's priority, else 128, until an update changes it; the
    group order it asks for, else the publisher's its SUBSCRIBE_OK
    carries: in the relay's own, as a Track Property."""
    events = _events()
    s, o = _session(events, 1)
    descending = {0x22: int(GroupOrder.DESCENDING)}
    for req, name, prio, order in ((4, b"a", None, 0), (6, b"b", 7, 1),
                                   (8, b"c", 200, 2), (10, b"d", None, None)):
        o.received(s, Subscribe(request_id=req, track_namespace=_NS,
                                track_name=name, priority=prio,
                                group_order=order, forward=1))
        o.sent(s, SubscribeOk(
            request_id=req, track_alias=req,
            group_order=GroupOrder.ASCENDING,
            track_extensions=None if name == b"d" else dict(descending)))
    sets = _report(events)
    assert _in_effect(sets, 1, 4) == (128, "descending")
    assert _in_effect(sets, 1, 6) == (7, "ascending")
    assert _in_effect(sets, 1, 8) == (200, "descending")
    assert _in_effect(sets, 1, 10) == (128, "ascending")
    o.received(s, RequestUpdate(request_id=12, existing_request_id=4,
                                parameters={ParamType.SUBSCRIBER_PRIORITY: 9}))
    o.received(s, RequestUpdate(request_id=14, existing_request_id=6,
                                parameters={ParamType.FORWARD: 1}))
    sets = _report(events)
    assert _in_effect(sets, 1, 4) == (9, "descending")
    assert _in_effect(sets, 1, 6) == (7, "ascending")
    # The relay's SUBSCRIBE to a publisher: its decoded SUBSCRIBE_OK.
    up, uo = _session(events, 2)
    uo.sent(up, Subscribe(request_id=0, track_namespace=_NS,
                          track_name=b"a", forward=1))
    uo.received(up, SubscribeOk(request_id=0, track_alias=0,
                                group_order=GroupOrder.DESCENDING))
    assert _in_effect(_report(events), 2, 0) == (128, "descending")


@pytest.mark.parametrize("draft", [16, 18, 22])
def test_a_publishs_priority_and_group_order_in_effect(draft):
    """A PUBLISH's subscription: from d20 the priority and order it
    carries, from SUBSCRIBE_TRACKS when the relay offers one; before, its
    PUBLISH_OK's; else 128 and the publisher's order."""
    events = _events()
    s, o = _session(events, 1)
    s._profile = profile_for(draft)
    d20 = draft >= 20
    # The relay's offers to a viewer.
    o.sent(s, Publish(request_id=1, track_namespace=_NS, track_name=b"a",
                      track_alias=1, group_order=GroupOrder.ASCENDING,
                      forward=1, parameters={
                          ParamType.SUBSCRIBER_PRIORITY: 40,
                          ParamType.GROUP_ORDER: 2} if d20 else {},
                      track_extensions=None))
    o.sent(s, Publish(request_id=3, track_namespace=_NS, track_name=b"b",
                      track_alias=3, group_order=GroupOrder.ASCENDING,
                      forward=1, parameters={},
                      track_extensions={0x22: 2}))
    if d20:
        for req in (1, 3):
            o.received(s, PublishOk(request_id=req))
    else:
        o.received(s, PublishOk(request_id=1, forward=1, priority=40,
                                group_order=2))
        o.received(s, PublishOk(request_id=3, forward=1))
    # A publisher's to the relay, which answers Ascending at 128.
    up, uo = _session(events, 2)
    up._profile = profile_for(draft)
    uo.received(up, Publish(request_id=1, track_namespace=_NS,
                            track_name=b"a", track_alias=1,
                            group_order=GroupOrder.DESCENDING, forward=1,
                            parameters={}))
    uo.sent(up, PublishOk(request_id=1) if d20 else PublishOk(
        request_id=1, forward=1, priority=128, group_order=1))
    sets = _report(events)
    assert _in_effect(sets, 1, 1) == (40, "descending")
    assert _in_effect(sets, 1, 3) == (128, "descending")
    assert _in_effect(sets, 2, 1) == (
        128, "descending" if d20 else "ascending")
    o.received(s, RequestUpdate(request_id=5, existing_request_id=3,
                                parameters={ParamType.SUBSCRIBER_PRIORITY: 3}))
    assert _in_effect(_report(events), 1, 3) == (3, "descending")


def test_members_read_before_the_report_stamp_their_sets():
    """Members that carry their time (those from the relay's sample) stamp
    their sets with it, never later than the report, and the pause time
    is taken then; the other sets have the report's time."""
    at = [int(time.time() * 1000) - 1500]

    def members(session, request_id, key, sending, sub):
        sub, track, measured = _members(session, request_id, key, sending,
                                        sub)
        stamp = {"timestamp": at[0]}
        return (sub, {**track, **stamp},
                {**measured, **stamp} if measured else {})

    async def relay_sets(now_ms, served, turn, dropped):
        relay, sets = await _relay_sets(at[0], served, turn, dropped)
        return {**relay, "timestamp": at[0]}, sets
    events = _events(members=members, relay_sets=relay_sets)
    s, o = _session(events, 1)
    _subscribe(s, 4, forward=0)
    o.requests[4].paused_at -= 10
    up, _ = _session(events, 2)
    up._is_client = True
    up._observer.received(up, Publish(request_id=1, track_namespace=_NS,
                                      track_name=b"video", track_alias=9,
                                      group_order=2, forward=1))
    up._observer.sent(up, PublishOk(request_id=1, forward=1, priority=7))
    sampled = ("relay:1", "relay-track:live/show/video", "outbound-track:1:4",
               "subscription:1:4", "inbound-track:2:1")
    live = ("session:1", "transport:1", "session:2", "subscription:2:1")
    before = int(time.time() * 1000)
    sets = _report(events)
    after = int(time.time() * 1000)
    assert {i: sets[i]["timestamp"] for i in sampled} == dict.fromkeys(
        sampled, at[0])
    assert all(before <= sets[i]["timestamp"] <= after for i in live)
    assert 8.3 < sets["subscription:1:4"]["totalPauseTime"] <= 8.51
    at[0] = after + 60_000
    before = int(time.time() * 1000)
    sets = _report(events)
    after = int(time.time() * 1000)
    # The stub's relay-track set is its own.
    assert all(before <= sets[i]["timestamp"] <= after
               for i in sampled + live if not i.startswith("relay-track"))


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


class _Stop(Exception):
    pass


@pytest.mark.parametrize("level", [0, 1, 2, 3])
def test_the_analytics_level_spaces_and_trims_reports(level, monkeypatch):
    """Intervals x2 at level 1, x4 from 2; at 3 only the relay-wide sets,
    their counts kept; the level in the relay set from 1."""
    events = _events()
    events.level = level
    s, o = _session(events, 1)
    _subscribe(s, 4)
    up, _ = _session(events, 2)
    up._is_client = True
    up._observer.received(up, Publish(request_id=1, track_namespace=_NS,
                                      track_name=b"video", track_alias=9,
                                      group_order=2, forward=1))
    up._observer.sent(up, PublishOk(request_id=1, forward=1))
    sets = _report(events)
    relay = sets["relay:1"]
    assert relay.get(relay_events.LEVEL_MEMBER) == (level or None)
    assert relay_events.LEVEL_MEMBER == (
        "net.marzresearch.aiomoqt.analyticsLevel")
    assert (relay["sessions"], relay["subscribers"], relay["tracks"]) == (
        2, 1, 1)
    assert sets["relay-track:live/show/video"]["subscribers"] == 1
    detail = {"session:1", "transport:1", "outbound-track:1:4",
              "subscription:1:4", "session:2", "inbound-track:2:1",
              "subscription:2:1"}
    if level < 3:
        assert detail <= set(sets) and relay["queuedBytes"] == 200
    else:
        assert set(sets) == {"relay:1", "relay-track:live/show/video"}
        assert "queuedBytes" not in relay
    waits = []

    async def sleep(wait):
        waits.append(wait)
        raise _Stop
    monkeypatch.setattr(relay_events, "asyncio", types.SimpleNamespace(
        sleep=sleep))
    monkeypatch.setattr(relay_events, "time", types.SimpleNamespace(
        time=lambda: 1000.0))
    with pytest.raises(_Stop):
        events.run().send(None)
    assert waits == [events.interval * (1, 2, 4, 4)[level]]


def test_at_level_3_no_final_sets_are_made_and_those_queued_go(monkeypatch):
    events = _events()
    s, o = _session(events, 1)
    for req in (4, 6):
        _subscribe(s, req, name=b"t%d" % req)
    _report(events)
    o.cancelled(s, 4)
    events.level = 3
    o.cancelled(s, 6)
    o.closed(s, 0, "", False, None, None)
    sets = _report(events)
    assert sets["subscription:1:4"]["ended"] is True
    assert not {"subscription:1:6", "session:1"} & set(sets)
    assert not events.reports.ended
    events.level = 0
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
    sets = [["a" * 200, "b" * 200], ["c" * 300], ["d" * 1500], ["e" * 10]]
    groups = [(g, sum(len(f) + 1 for f in g)) for g in sets]
    assert asyncio.run(r.parts(relay, groups)) == [
        [relay, sets[0]], [sets[1]], [sets[2]], [sets[3]]]
    assert asyncio.run(r.parts(relay, [])) == [[relay]]
    assert asyncio.run(r.parts([], groups[1:2])) == [[[], sets[1]]]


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


class _Slices:
    """Counts the event loop turns a report gives back, and the most sets
    encoded between two: SWEEP_SLICE_S below 0 has it yield at every
    chance."""

    def __init__(self, monkeypatch):
        self.work = self.most = self.turns = 0
        monkeypatch.setattr(relay_events, "SWEEP_SLICE_S", -1.0)
        monkeypatch.setattr(relay_events, "asyncio", types.SimpleNamespace(
            sleep=self.sleep))
        monkeypatch.setattr(relay_events, "json", types.SimpleNamespace(
            dumps=self.dumps))

    def dumps(self, *args, **kw):
        self.work += 1
        self.most = max(self.most, self.work)
        return json.dumps(*args, **kw)

    async def sleep(self, delay):
        self.turns += 1
        self.work = 0
        await asyncio.sleep(delay)


def test_a_session_with_many_subscriptions_is_built_in_slices(monkeypatch):
    """At most one subscription's two sets, or one relay-wide set, are
    encoded between two turns of the loop, and parts are sent a turn
    apart; the session's sets still go in one part."""
    async def relay_sets(now_ms, served, turn, dropped):
        return {}, [relay_events.metric_set(
            "relay-track", f"relay-track:{i}", now_ms, namespace=["n"],
            trackName=str(i)) for i in range(300)]
    events = _events(relay_sets=relay_sets)
    events.reports.limit = 20_000
    s, o = _session(events, 1)
    for req in range(0, 2000, 2):
        _subscribe(s, req)
    viewers = [_session(events, n)[0] for n in range(2, 40)]
    for v in viewers:
        _subscribe(v, 0)
    slices = _Slices(monkeypatch)
    _report(events)
    reports = _reports(events)
    assert slices.most == 2 and slices.turns > 1000 + 300 + len(reports)
    big, = [r for _, r in reports if any(
        x["id"] == "subscription:1:1998" for x in r["sets"])]
    assert len([x for x in big["sets"] if x["type"] == "subscription"]
               ) == 1000
    assert len(reports) > 2


def test_the_relay_wide_sets_are_built_in_slices(monkeypatch):
    """A turn of the loop before each track; a track's subscribers come
    from the sessions' pass, never from a walk over its subscriptions."""
    from aiomoqt.tools import moq_interop_relay as relay
    from aiomoqt.tools.relay_sampler import Sample, TrackRec, names_of

    def track(i):
        key = (_NS, b"t%d" % i)
        return TrackRec(key=key, ident=i, names=names_of(key),
                        created=1797800000.0 + i, subscribers=3000,
                        objects_in=10, objects_out=10, bytes_in=1000,
                        bytes_out=1000, dropped_done=5, expired_done=2,
                        dropped_payload_done=500, expired_payload_done=200,
                        relay_bytes_out=300, cache_payload=700)

    sample = Sample()
    tracks = sample.tracks = {t.key: t for t in map(track, range(2))}
    monkeypatch.setattr(relay, "_live_sample", lambda: sample)
    built, between = [], [0]
    sets = relay._RelaySets()
    track_set = sets._track_set

    def counted(*args):
        between[0] += 1
        built.append(between[0])
        return track_set(*args)

    async def turn():
        between[0] = 0
    monkeypatch.setattr(sets, "_track_set", counted)
    served = {(_NS, b"t0"): set(range(3000))}
    live = {(_NS, b"t0"): [4, 1, 400, 100]}
    members, out = asyncio.run(sets(1, served, turn, live))
    assert max(built) == 1 and len(built) == 2
    assert [x["subscribers"] for x in out] == [3000, 0]
    assert (members["subscriptions"], members["tracks"]) == (6000, 2)
    # Lanes ended, and those live.
    assert [(x["objectsDropped"], x["objectsExpired"]) for x in out] == [
        (9, 3), (5, 2)]
    assert (members["objectsDropped"], members["objectsExpired"]) == (14, 5)
    assert [(x["bytesDropped"], x["bytesExpired"]) for x in out] == [
        (900, 300), (500, 200)]
    assert (members["bytesDropped"], members["bytesExpired"]) == (1400, 500)
    assert [x["subscriberBytesSent"] for x in out] == [700, 700]
    assert members["cachedBytes"] == 1400
    del tracks[(_NS, b"t1")]
    members, out = asyncio.run(sets(2, served, turn, live))
    assert out[-1]["ended"] is True and members["bytesReceived"] == 2000
    # A track gone keeps its drops in the relay's.
    assert (members["objectsDropped"], members["objectsExpired"]) == (14, 5)
    assert (members["bytesDropped"], members["bytesExpired"]) == (1400, 500)
    assert members["cachedBytes"] == 700


def test_the_relay_wide_sets_have_the_samples_time(monkeypatch):
    """Stamped with the sample's wall time, never after the report's, with
    the sample's CPU time."""
    from aiomoqt.tools import moq_interop_relay as relay
    from aiomoqt.tools.relay_sampler import (HealthRec, LinkRec, Sample,
                                             TrackRec, names_of)
    key = (_NS, b"t")
    sample = Sample(t=50.0, wall=1_797_800_000.25)
    sample.tracks = {key: TrackRec(key=key, ident=1, names=names_of(key),
                                   created=1_797_799_000.0)}
    sample.links = [LinkRec(ref=1, state="established")]
    sample.health = HealthRec(process_cpu=12.3456)
    monkeypatch.setattr(relay, "_live_sample", lambda: sample)

    async def turn():
        pass
    members, sets = asyncio.run(relay._RelaySets()(1_797_800_002_000, {},
                                                   turn, {}))
    assert (members["timestamp"], members["totalCpuTime"]) == (
        1_797_800_000_250, 12.346)
    assert [s["timestamp"] for s in sets] == [1_797_800_000_250] * 2
    members, sets = asyncio.run(relay._RelaySets()(1_797_800_000_000, {},
                                                   turn, {}))
    assert {members["timestamp"], *(s["timestamp"] for s in sets)} == {
        1_797_800_000_000}


def test_no_first_object_time_for_datagrams(monkeypatch):
    """A fanout can send a datagram past the lane, so none is noted."""
    from aiomoqt.tools import moq_interop_relay as relay
    seen = []
    monkeypatch.setattr(relay, "_events", types.SimpleNamespace(
        first_object=lambda session, request_id: seen.append(request_id)))

    def lane(datagram_fanout=None):
        x = relay._RelayLane.__new__(relay._RelayLane)
        x.track = types.SimpleNamespace(_fanout_dg=datagram_fanout)
        x.d = types.SimpleNamespace(session=None, request_id=4,
                                    first_at=None)
        x.on_sent = x._first_sent
        return x

    def item(oid, shape):
        return (0, 1, True, None, 0, oid, b"x", None, 0, None, shape, None)
    stream = (True, False, False)
    for x, first in ((lane(), item(0, ("DGRAM", False))),
                     (lane(object()), item(0, stream))):
        x._first_sent(item(None, None))
        assert x.on_sent is not None
        x._first_sent(first)
        assert x.on_sent is None and x.d.first_at is None
    assert seen == []
    x = lane()
    x._first_sent(item(0, stream))
    assert seen == [4] and x.d.first_at is not None


def test_report_records_are_sent_whole():
    """Scope, event name and attributes; the body as built, past 2 KB, and
    not scrubbed, unlike a log line."""
    with Collector() as c:
        async def relay_sets(now_ms, served, turn, dropped):
            return {}, [relay_events.metric_set(
                "relay-track", f"relay-track:{i}", now_ms,
                namespace=["203.0.113.7"], trackName="token=x" * 20)
                for i in range(30)]
        events = RelayEvents(otlp.settings(c.url, {}), port=1, version="v",
                             ids=itertools.count(1), counters=None,
                             relay_sets=relay_sets)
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
    cddl.check(built, cddl.RELAY_OTLP)
    assert len(body.encode()) > 4096 and "203.0.113.7" in body
    assert body == json.dumps(built, separators=(",", ":"))
    assert report["eventName"] == REPORT_EVENT
    assert report["timeUnixNano"] == str(built["generatedAt"] * 1_000_000)
    assert report["attributes"] == {
        "reporter.id": built["reporter"]["id"], "report.relay": True,
        "report.version": "draft-00", "report.sequence": 0,
        "report.part": 1, "report.parts": 1}
    assert line["body"]["stringValue"] == "from 203.0.113.0/24"


def test_an_ended_lanes_drops_stay_with_its_track():
    """A lane's dropped and expired objects move to its track once, at
    stop() or its task's exit, whichever comes first."""
    from aiomoqt.tools import moq_interop_relay as relay
    lane = object.__new__(relay._RelayLane)
    track = types.SimpleNamespace(
        _lanes={lane}, _shed_done=0, _dropped_done=0, _expired_done=0,
        _dropped_payload_done=0, _expired_payload_done=0, _relay_out_done=0,
        _fanout_leave_session=lambda *a: None)
    lane.track, lane._sid, lane._time_due, lane._stalled = track, 1, None, False
    lane.shed, lane.expired, lane.shed_bytes = 3, 2, 300
    lane.dropped_payload, lane.expired_payload, lane.link = 250, 90, None
    relay._RelayLane._exit(lane)
    relay._RelayLane._exit(lane)
    assert (track._dropped_done, track._expired_done,
            track._shed_done) == (5, 2, 300)
    assert (track._dropped_payload_done,
            track._expired_payload_done) == (250, 90)


def test_an_ended_lane_to_another_relay_keeps_what_it_sent(monkeypatch):
    """What a lane on a relay-link sent stays with its track, for
    subscriberBytesSent, and with the link."""
    from aiomoqt.tools import moq_interop_relay as relay
    monkeypatch.setattr(relay, "_link_out_done", {("upstream", 1): 5})
    lane = object.__new__(relay._RelayLane)
    track = types.SimpleNamespace(
        _lanes={lane}, _shed_done=0, _dropped_done=0, _expired_done=0,
        _dropped_payload_done=0, _expired_payload_done=0, _relay_out_done=0,
        _fanout_leave_session=lambda *a: None)
    lane.track, lane._sid, lane._time_due, lane._stalled = track, 1, None, False
    lane.shed = lane.expired = lane.shed_bytes = 0
    lane.dropped_payload = lane.expired_payload = 0
    lane.link, lane.d = ("upstream", 1), types.SimpleNamespace(bytes_sent=700)
    relay._RelayLane._exit(lane)
    relay._RelayLane._exit(lane)
    assert track._relay_out_done == 700
    assert relay._link_out_done == {("upstream", 1): 705}


async def test_a_lane_counts_the_payload_it_sheds():
    """With payload_at, the payload of objects shed below the floor and of
    queued ones dropped; without, none. Expiry leaves it alone."""
    from aiomoqt.delivery import (OBJECT_RECORD_BYTES, FanoutDelivery,
                                  StreamMapping, SubgroupDelivery)
    from aiomoqt.tests.test_delivery_timeout import _FakeSession
    now = time.monotonic()

    def item(gid, oid, size, age=0.0):
        return (gid, OBJECT_RECORD_BYTES + size, True, now - age, oid,
                b"p" * size, None, oid == 0, None, False)
    out = FanoutDelivery()
    lanes = [out.add(SubgroupDelivery(_FakeSession(), 1,
                                      mapping=StreamMapping.PER_GROUP),
                     joining=False, deadline=0.1) for _ in range(2)]
    lanes[0].payload_at = 5
    for lane in lanes:
        lane.floor = 5
        lane.offer(item(3, 0, 40))
        queued = item(4, 0, 50)
        lane.items.append(queued)
        lane.objects, lane.bytes = 1, queued[1]
        lane._drop_below(6)
        lane.floor = None
        lane.offer(item(7, 0, 10))
        lane.offer(item(7, 1, 20, age=0.3))
        lane.offer(item(8, 0, 30))
    await out.close()
    counted, plain = lanes
    assert (counted.expired, counted.shed) == (1, 2)
    assert counted.dropped_payload == 90
    assert not counted.items and counted.objects == counted.bytes == 0
    assert (plain.expired, plain.shed) == (1, 2)
    assert plain.dropped_payload == 0


def test_a_relay_lane_counts_the_payload_that_expires():
    """Only an object the lane drops as expired; one past the deadline
    with no delivery timeout ends the subscription instead."""
    from aiomoqt.tools import moq_interop_relay as relay
    lane = object.__new__(relay._RelayLane)
    lane.dropped_payload = lane.expired_payload = 0
    lane.may_expire, lane._too_far = True, False
    item = relay._item(1, True, 0, 0, b"x" * 70, None, 128, None, None)
    assert relay._RelayLane._expires(lane, item) is True
    assert (lane.dropped_payload, lane.expired_payload) == (70, 70)
    behind = []
    lane.may_expire = False
    lane._too_far_behind = behind.append
    lane._deadline, lane.bytes, lane.tx_bytes = 1.0, 0, 0
    lane.timed = False
    lane.track = types.SimpleNamespace(_max_age_s=lambda: None)
    born = relay._item(1, True, 0, 1, b"y", None, 128, None, None,
                       born=time.monotonic())
    assert relay._RelayLane._expires(lane, born) is False
    assert behind and lane.expired_payload == 70
    assert "(--max-queue-age 1000 ms)" in behind[0], behind


def test_a_lane_adds_up_its_stall_time():
    """Each stall from the last progress to the check that sees delivery
    resume, or to the lane's end."""
    from aiomoqt.delivery import SendLane
    lane = object.__new__(SendLane)
    lane.stall_time, lane.done, lane._seen = 0.0, 0, 0
    lane.busy, lane.items, lane.prefix = False, (), ""
    lane._who = lambda: "lane"
    lane._stalled, lane._moved_at = True, 100.0
    lane.check(112.5)
    assert not lane._stalled and lane.stall_time == 12.5
    lane._stalled, lane._moved_at = True, time.monotonic() - 3.0
    SendLane._exit(lane)
    assert 15.4 < lane.stall_time < 16.0


def test_the_cache_counts_the_payload_it_holds():
    """Object payload in the cache, through appends, evictions, group and
    range drops, re-sorted merges and sealed blocks."""
    from aiomoqt.tools import moq_interop_relay as relay
    c = relay._ObjectCache()

    def held():
        return sum(len(r[3] or b"") for r in c)
    for g in range(4):
        for o in range(200):
            c.append(g, 0, o, b"x" * (o % 7), None, 128, None, None, 0.0)
        c.append(g, 0, 200, None, None, 128, 3, None, 0.0)
    assert c.payload == held() == 4 * sum(o % 7 for o in range(200))
    for _ in range(250):
        c.popleft()
    assert c.payload == held()
    c.pop_group(2)
    assert c.payload == held()
    c.drop_through((3, 99))
    assert c.payload == held()
    c.merge([(5, 0, 2, b"abc", None, 128, None, None, 0.0),
             (5, 0, 1, b"de", None, 128, None, None, 0.0)])
    assert c.payload == held()
    c.detach()
    assert c.payload == 0


def _ingest(track, gid, oid, prio=128, first=False, eog=False, status=None,
            sgid=0, feed=None):
    msg = types.SimpleNamespace(
        group_id=gid, object_id=oid, payload=b"p" * 10, extensions=None,
        publisher_priority=prio, stream_flags=(first, eog, False),
        status=status)
    track.on_object(msg, 10, 0, gid, sgid, feed=feed)


async def test_a_track_counts_what_it_receives():
    """Distinct groups across interleaved ones; a group complete when its
    Object 0 and its end arrive, the end a marker or the FIN of a stream
    whose header holds it; upstream resets; copies from a second feed; one
    publisher priority, until a stream with another."""
    from aiomoqt.tools import moq_interop_relay as relay
    from aiomoqt.types import ObjectStatus
    t = relay._RelayedTrack(((b"a",), b"t"))
    # Keeps the drain from starting.
    t.attaching = True
    for gid, oid in ((0, 0), (0, 1), (1, 0), (0, 2), (1, 1), (2, 0)):
        _ingest(t, gid, oid, first=oid == 0, eog=gid == 1)
    assert (t._groups_in, t._groups_seen) == (5, 3)
    _ingest(t, 0, 3, status=ObjectStatus.END_OF_GROUP)
    t.on_stream_end(0, 0)
    t.on_stream_end(1, 0)
    t.on_stream_end(2, 0, clean=False, reset_code=0)
    assert (t._groups_done, t._resets_in) == (2, 1)
    # Joined part-way through: no Object 0, not complete.
    _ingest(t, 3, 2)
    _ingest(t, 3, 3, status=ObjectStatus.END_OF_GROUP)
    assert t._groups_done == 2 and t._groups_seen == 4
    assert (t._streamed, t._datagrams, t._prio_in) == (True, False, 128)
    t.merge.add("standby")
    _ingest(t, 3, 2, feed="standby")
    assert t.merge.copies == 1
    _ingest(t, 4, 0, prio=7, first=True)
    assert t._prio_in == -1
    assert relay._inbound_members(
        t._streamed, t._datagrams, t._groups_seen, t._groups_done,
        t._copies_done + t.merge.copies, t._resets_in, (4, 0),
        t._objects_in) == {
        "groupsReceived": 5, "groupsCompleted": 2, "duplicateCount": 1,
        "streamsReset": 1, "deliveryMode": "subgroup",
        "largestLocation": {"group": 4, "object": 0}}


def test_inbound_members_by_delivery_mode():
    """mixed for both; with datagrams no groupsCompleted; no
    largestLocation before an object."""
    from aiomoqt.tools import moq_interop_relay as relay
    mixed = relay._inbound_members(True, True, 2, 1, 0, 0, (1, 0), 3)
    assert mixed["deliveryMode"] == "mixed"
    assert "groupsCompleted" not in mixed
    datagrams = relay._inbound_members(False, True, 2, 0, 0, 0, (1, 0), 3)
    assert datagrams["deliveryMode"] == "datagram"
    none = relay._inbound_members(False, False, 0, 0, 0, 0, None, 0)
    assert "deliveryMode" not in none and "largestLocation" not in none
    assert none["groupsCompleted"] == 0


class _Opens:
    """A session the relay opens whole subgroup streams on, and resets."""
    _profile = profile_for(22)
    stream_scheduling = None

    def __init__(self):
        self.next, self.reset = 3, []

    def open_uni_stream_nowait(self, initial, priority, on_created=None):
        self.next += 4
        on_created(self.next)
        return True

    def stream_reset(self, sid, code, reliable_size=0):
        self.reset.append(sid)


def _open(t, session, gid, sgid=0):
    """A whole subgroup stream of one object, its end a FIN."""
    assert t._open_stream_nowait(
        session, 1, gid, sgid, 0, b"p", None, 128, None,
        (True, False, False), None, None, (), (1, "END")) is None
    return t._tx_streams[id(session)][(gid, sgid)][0]


async def test_a_track_counts_what_it_sends_each_session():
    """Subgroup streams opened to a session, fill streams aside, from its
    subscription's start; streams reset, on its subscription."""
    from aiomoqt.tools import moq_interop_relay as relay
    from aiomoqt.tools.relay_sampler import RelaySampler
    key = ((b"a",), b"t")
    t = relay._RelayedTrack(key)
    a, b = _Opens(), _Opens()
    for gid in range(3):
        _open(t, a, gid)
    sid = _open(t, b, 2)
    # No subscription to count it on.
    t._reset(a, (1, 0), 0)
    assert t._sent_streams == {id(a): 3, id(b): 1}
    assert a.reset == [t._tx_streams[id(a)][(1, 0)][0]] and not b.reset
    d = t.add_downstream(a, 1, 4)
    other = t.add_downstream(b, 1, 5)
    t._reset(b, (2, 0), 0)
    assert b.reset == [sid] and other.streams_reset == 1
    try:
        assert (d.streams_before, d.streams_reset) == (3, 0)
        _open(t, a, 3)
        # A fill stream, as _start_fill counts one.
        t._sent_streams[id(a)] += 1
        d.fill_streams += 1
        t._reset(a, (1, 0), 0)
        t._prio_in = 100
        rec = RelaySampler(relay).down(d, t, key, 1)
        assert (rec.streams_opened, rec.streams_reset) == (1, 1)
        assert (rec.publisher_priority, rec.datagrams,
                rec.subgroups) == (100, False, False)
        t._datagrams = t._subgroups = True
        rec = RelaySampler(relay).down(d, t, key, 1)
        assert (rec.publisher_priority, rec.datagrams,
                rec.subgroups) == (None, True, True)
    finally:
        t.task.cancel()


async def test_a_group_on_several_subgroup_streams_is_noted():
    from aiomoqt.tools import moq_interop_relay as relay
    t = relay._RelayedTrack(((b"a",), b"t"))
    t.attaching = True
    for gid in range(3):
        _ingest(t, gid, 0, first=True)
    assert t._streamed and not t._subgroups
    _ingest(t, 3, 0, first=True)
    _ingest(t, 3, 1, first=True, sgid=1)
    assert t._subgroups


def test_outbound_members_by_delivery_mode():
    """subgroup with groupsSent and the priority; datagram only when no
    stream was opened; neither before anything is sent."""
    from aiomoqt.tools import moq_interop_relay as relay
    from aiomoqt.tools.relay_sampler import DownRec
    track, sub = relay._sub_members(DownRec(
        sent_objects=9, streams_opened=3, streams_reset=1,
        publisher_priority=7, dropped_payload=50, expired_payload=20,
        stall_time=10.5, stalled_s=2.25))
    assert {k: track[k] for k in ("deliveryMode", "groupsSent", "priority",
                                  "streamsReset")} == {
        "deliveryMode": "subgroup", "groupsSent": 3, "priority": 7,
        "streamsReset": 1}
    assert (sub["bytesDropped"], sub["bytesExpired"],
            sub["totalDeliveryStallTime"]) == (50, 20, 12.75)
    # One publisher priority: the maps would repeat the totals.
    assert not {"objectsSentByPriority", "objectsDroppedByPriority"} & set(
        track)
    track, _ = relay._sub_members(DownRec(sent_objects=4, datagrams=True))
    assert track["deliveryMode"] == "datagram"
    assert "groupsSent" not in track and "priority" not in track
    assert not {"objectsSentByPriority", "objectsDroppedByPriority"} & set(
        track)
    # Several priorities.
    track, _ = relay._sub_members(DownRec(sent_objects=4, streams_opened=1))
    assert not {"priority", "objectsSentByPriority"} & set(track)
    # Streams and datagrams arrive: which went to this one is not known.
    track, _ = relay._sub_members(DownRec(sent_objects=4, streams_opened=1,
                                          datagrams=True))
    assert "deliveryMode" not in track
    # A group on several streams: groups are not told from streams.
    track, _ = relay._sub_members(DownRec(sent_objects=4, streams_opened=2,
                                          subgroups=True))
    assert track["deliveryMode"] == "subgroup" and "groupsSent" not in track
    track, _ = relay._sub_members(DownRec(publisher_priority=7))
    assert track["groupsSent"] == 0
    assert "deliveryMode" not in track and "priority" not in track


def test_a_response_time_of_one_response():
    from aiomoqt.request_stats import RESPONSE_TIME_BOUNDS
    h = relay_events._response_time(0.0300004)
    assert (h["count"], h["sum"], h["min"], h["max"]) == (1, 0.03, 0.03,
                                                          0.03)
    assert h["bounds"] == list(RESPONSE_TIME_BOUNDS)
    assert h["counts"] == [0, 0, 1, 0, 0, 0, 0, 0, 0, 0]
    assert relay_events._response_time(9.0)["counts"][-1] == 1


@pytest.mark.parametrize("draft, wire", [(16, 6), (18, 5), (22, 5)])
def test_publish_done_codes_as_the_sessions_draft_numbers_them(draft, wire):
    """A subscription's errorCode is the PUBLISH_DONE code as the session's
    draft numbers it; the event keeps the numbering of drafts from 18."""
    events = _events()
    s, o = _session(events, 1)
    s._profile = profile_for(draft)
    _subscribe(s, 4)
    _report(events)
    events.exporter._queue.clear()
    o.sent(s, SubscribeDone(request_id=4,
                            status_code=SubscribeDoneCode.TOO_FAR_BEHIND,
                            reason="slow"))
    (done,) = [r.attributes for r, _ in events.exporter._queue
               if r.event == "PUBLISH_DONE"]
    assert done["error_code"] == 5
    assert _report(events)["subscription:1:4"]["errorCode"] == wire


def test_the_last_report_ends_every_set():
    """At shutdown: a session still open ends with its subscriptions, the
    relay-wide sets end, and no report follows."""
    events = _events()
    s, o = _session(events, 1)
    _subscribe(s, 4)
    _report(events)
    events.exporter._queue.clear()
    asyncio.run(events.report(final=True))
    sets = _sets(events)
    assert {k for k, v in sets.items() if not v.get("ended")} == set()
    assert (sets["session:1"]["state"], sets["session:1"]["reason"]) == (
        "closed", "shutdown")
    assert sets["subscription:1:4"]["state"] == "done"
    assert sets["outbound-track:1:4"]["subscriptions"] == 0
    assert {"relay:1", "relay-track:live/show/video"} <= set(sets)
    assert sets["relay:1"]["sessions"] == 0
    assert events.finished
    assert _report(events) == {}
    assert asyncio.run(_one_turn(events.run())) is None


async def _one_turn(coro):
    """The coroutine's result, or None, after one step."""
    return await asyncio.wait_for(coro, 1.0)


def test_the_final_report_at_exit(monkeypatch):
    """Asked for once at exit; one not done within the grace after the
    closes is dropped."""
    from aiomoqt.tools import moq_interop_relay as relay
    asked = []

    async def report(final=False):
        asked.append(final)
    monkeypatch.setattr(relay, "_events", types.SimpleNamespace(
        reports=object(), report=report))
    asyncio.run(relay._final_report())
    assert asked == [True]
    monkeypatch.setattr(relay, "_events", None)
    asyncio.run(relay._final_report())
    assert asked == [True]

    async def bounded(seconds):
        task = asyncio.ensure_future(asyncio.sleep(seconds))
        t0 = time.monotonic()
        await relay._final_report_done(task, grace=0.05)
        await asyncio.sleep(0)
        return task.cancelled(), time.monotonic() - t0
    cancelled, took = asyncio.run(bounded(5.0))
    assert cancelled and took < 0.5
    cancelled, took = asyncio.run(bounded(0.0))
    assert not cancelled and took < 0.05


def test_the_reporter_display_name():
    """The relay's name, NFC, without control or format characters, at most
    128 bytes; in both reporters."""
    from aiomoqt.tools.relay_events import MAX_DISPLAY_NAME, display_name
    assert display_name("edge-1:4443") == "edge-1:4443"
    assert display_name("e\u0301dge\x00\u200b 1") == "\u00e9dge 1"
    long = display_name("\u00e9" * 100)
    assert len(long.encode()) <= MAX_DISPLAY_NAME and long == "\u00e9" * 64
    assert display_name("\x01\x02") is None
    events = _events()
    assert events.reports._head.count('"displayName":') == 1
    head = json.loads(events.reports._head + '0,"sets":[]}')
    assert head["reporter"] == {"id": events.reports.reporter_id,
                                "relay": True,
                                "displayName": display_name(events.name)}
    plain = RelayReports(events.exporter, "r.1")
    assert "displayName" not in plain._head


def test_moq_fabric_sources_links_and_queue(monkeypatch):
    """A track the fabric feeds names the link of its newest stream; a
    fabric link that goes is reported once more, down; what waits toward
    fabric sessions is in queuedBytes. The last report ends the links."""
    from aiomoqt.tools import moq_interop_relay as relay
    from aiomoqt.tools.relay_sampler import LinkRec, Sample, TrackRec, names_of
    key = (_NS, b"t")
    live = types.SimpleNamespace(upstream=types.SimpleNamespace(
        feed_session=7))
    monkeypatch.setattr(relay, "_tracks", {key: live})
    sample = Sample(wall=1_797_800_000.0)
    sample.tracks = {key: TrackRec(key=key, ident=id(live), names=names_of(key),
                                   fabric_fed=True)}
    sample.links = [LinkRec(kind="fabric", ref=7, state="connected",
                            rtt=0.012, bytes_sent=900)]
    sample.fabric_queued = 1234
    monkeypatch.setattr(relay, "_live_sample", lambda: sample)

    async def turn():
        pass
    sets = relay._RelaySets()
    members, out = asyncio.run(sets(1_797_800_001_000, {}, turn, {}))
    by_id = {s["id"]: s for s in out}
    track = by_id["relay-track:live/show/t:0"]
    assert (track["source"], track["sourceId"]) == ("relay",
                                                    "relay-link:fabric:7")
    link = by_id["relay-link:fabric:7"]
    assert (link["state"], link["bytesSent"]) == ("connected", 900)
    assert "sessionId" not in link
    assert members["queuedBytes"] == 1234
    # A track that goes ends alone.
    tracks, sample.tracks = sample.tracks, {}
    members, out = asyncio.run(sets(1_797_800_001_500, {}, turn, {}))
    assert [s["id"] for s in out if s.get("ended")] == [
        "relay-track:live/show/t:0"]
    sample.tracks = tracks
    sample.links = []
    members, out = asyncio.run(sets(1_797_800_002_000, {}, turn, {}))
    gone = {s["id"]: s for s in out}["relay-link:fabric:7"]
    assert (gone["state"], gone["ended"], gone["bytesSent"]) == (
        "down", True, 900)
    members, out = asyncio.run(sets(1_797_800_003_000, {}, turn, {}))
    assert "relay-link:fabric:7" not in {s["id"] for s in out}
    sample.links = [LinkRec(kind="fabric", ref=8, state="connecting"),
                    LinkRec(ref=1, state="connected")]
    members, out = asyncio.run(sets(1_797_800_004_000, {}, turn, {},
                                    final=True))
    assert all(s["ended"] for s in out)
    assert {s["state"] for s in out if s["type"] == "relay-link"} == {"down"}
    # Not a track the fabric feeds now, or another track of the name.
    sample.tracks = {key: TrackRec(key=key, ident=0, names=names_of(key),
                                   fabric_fed=True)}
    members, out = asyncio.run(relay._RelaySets()(1, {}, turn, {}))
    assert "sourceId" not in out[0]


def test_queued_payload_toward_moq_fabric_is_sampled(monkeypatch):
    """Lanes on a moq-fabric link add up their queued payload; others, and
    a lane past the scan limit, as None, do not."""
    from collections import deque
    from aiomoqt.tools import moq_interop_relay as relay
    from aiomoqt.tools.relay_sampler import RelaySampler
    from aiomoqt.tests.test_session_uid import _track
    monkeypatch.setattr(relay, "_sessions", {})
    monkeypatch.setattr(relay, "_announced", {})

    def lane(link, sizes):
        return types.SimpleNamespace(
            shed_bytes=0, shed=0, expired=0, stalled_s=lambda now: 0,
            link=link, d=object(), items=deque(
                relay._item(1, True, 0, i, b"x" * n, None, 128, None, None)
                for i, n in enumerate(sizes)))
    t = _track()
    t._lanes = [lane(("fabric", 3), (10, 20)), lane(("fabric", 4), (5,)),
                lane(("upstream", 1), (100,)), lane(None, (1000,))]
    monkeypatch.setattr(relay, "_tracks", {((b"a",), b"t"): t})
    assert RelaySampler(relay).take().fabric_queued == 35
    monkeypatch.setattr(relay, "QUEUED_BYTES_SCAN", 1)
    assert RelaySampler(relay).take().fabric_queued is None


@pytest.mark.parametrize("status", [
    False,
    pytest.param(True, marks=pytest.mark.xfail(
        strict=True, reason="lane counts take status objects as objects"))])
async def test_each_object_counts_once_as_sent_dropped_or_queued(status):
    """Each object accepted for a subscription is in exactly one of
    objectsSent, objectsDropped and queuedObjects, and a status object in
    none (draft-marzot-moq-relay-analytics, Relations Between the Counts):
    while a send is in flight, after a shed and once all is out."""
    from aiomoqt.delivery import SendLane
    from aiomoqt.tools import moq_interop_relay as relay
    from aiomoqt.types import ObjectStatus
    loop = asyncio.get_running_loop()
    flight = []

    def forward_one(*args, nowait=False, **kw):
        flight.append(loop.create_future())
        return flight[-1]
    track = types.SimpleNamespace(
        _objects_out=0, _bytes_out=0, _tx_born={}, _streams={},
        _ends_due={}, _forward_one=forward_one, _sent_streams={},
        _tx_queued=lambda session, floor=None: 0,
        _datagrams=False, _subgroups=False, _prio_in=128,
        sent=lambda d: (d.objects_sent, d.bytes_sent))
    d = relay._Downstream(types.SimpleNamespace(), 1, 1)
    writer = relay._RelayDelivery(track, d)
    lane = d.lane = writer.lane = SendLane(writer)
    lane.expired_payload = 0
    accepted = 0
    for gid, count in ((1, 3), (2, 2), (3, 1)):
        for oid in range(count):
            lane.offer(relay._item(gid, True, 0, oid, b"x" * 10, None, 128,
                                   None, None))
            accepted += 1
        if status:
            lane.offer(relay._item(gid, True, 0, count, b"", None, 128,
                                   ObjectStatus.END_OF_GROUP, None))

    async def settle():
        for _ in range(5):
            await asyncio.sleep(0)

    def counted():
        _, sub = relay._sub_members(relay._relay_sampler().down(
            d, track, ((b"a",), b"t"), None))
        return (sub["objectsSent"] + sub["objectsDropped"]
                + sub["queuedObjects"])
    await settle()
    assert flight and counted() == accepted
    lane._skip(2)
    assert lane.shed and counted() == accepted
    while lane.items or lane.busy:
        for f in flight:
            if not f.done():
                f.set_result(True)
        await settle()
    assert counted() == accepted
    lane.stop()
    await settle()


@pytest.mark.parametrize("close", [False, True])
def test_a_transport_set_of_a_path_gone_is_reported_once_more(close):
    """On a new path the counters start over under a new set id; the set
    of the path before is reported once more with its last values,
    ended, in the next report or with the session's final sets."""
    events = _events()
    s, o = _session(events, 1)
    first = _report(events)["transport:1"]
    assert first["bytesSent"] == 9000 and "ended" not in first
    s.stats = dict(s.stats, bytes_sent=300, bytes_received=40, lost=0)
    if close:
        o.closed(s, 0, "", False, None, None)
    sets = _report(events)
    gone = sets["transport:1"]
    assert gone == {**first, "ended": True}
    new = sets["transport:1:2"]
    assert new["bytesSent"] == 300
    assert new.get("ended", False) is close
    assert sets["session:1"]["transportId"] == "transport:1:2"
    assert "transport:1" not in _report(events)
