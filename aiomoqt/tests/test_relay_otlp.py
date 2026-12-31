"""aiomoqt-relay --otlp: an event per session and request with its result and
latency, the Metric Reports, the log lines, and what none of them may
carry."""
import asyncio
import contextlib
import gc
import itertools
import json
import logging
import subprocess
import sys
import time

import pytest

from aiomoqt.cat import CatAuth
from aiomoqt.client import MOQTClient
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.tools import relay_events
from aiomoqt.tools.relay_events import (MAX_NAME, MAX_TEXT, READ_TEXT,
                                        RelayEvents, safe_name, safe_namespace)
from aiomoqt.track import PublishedTrack, SubscribedTrack
from aiomoqt.types import (GroupOrder, MOQTException, MOQTRequestError,
                           ParamType, RequestErrorCode, SessionCloseCode,
                           SetupParamType)
from aiomoqt.utils import otlp
from aiomoqt.utils.logger import (get_log_level, set_log_handler,
                                  set_log_level)

from aiomoqt.tests import _report_cddl as cddl
from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._otlp import HOSTILE, Collector, best_of_three
from aiomoqt.tests._procs import ENV, REPO, free_udp_port, spawn, stop, wait_for
from aiomoqt.tests._relay_wait import until_published
from aiomoqt.tests.test_relay_forwarding import _reset_relay_state
from aiomoqt.tests.test_relay_session_garbage import _relay_side

_NS = "otlp/live show"
_SAFE_NS = "otlp-live.20show"
_PATHS = pytest.mark.parametrize("use_quic, draft", [
    (True, 16), (True, 18), (True, 22), (False, 16), (False, 22)],
    ids=["quic-16", "quic-18", "quic-22", "wt-16", "wt-22"])


class _Prod(PublishedTrack):
    async def produce(self, out):
        for g in itertools.count():
            for o in range(5):
                await out.write(g, o, b"x" * 100, group_start=o == 0)
                await asyncio.sleep(0.01)


class _Groups(PublishedTrack):
    """Once `go` is set, `groups` groups of `size` objects, each ended by
    END_OF_GROUP but group `reset`, whose stream is reset; then idle."""

    def __init__(self, *args, go, groups, size, reset=None, **kw):
        super().__init__(*args, **kw)
        self.go, self.groups, self.size, self.reset = go, groups, size, reset

    async def produce(self, out):
        await self.go.wait()
        last = self.size - 1
        for g in range(self.groups):
            for o in range(self.size):
                await out.write(g, o, b"x" * 100, group_start=o == 0,
                                end_of_group=o == last and g != self.reset)
            if g == self.reset:
                # Its objects reach the relay before the reset.
                await asyncio.sleep(0.2)
                out.reset_group()
            await asyncio.sleep(0.05)
        await asyncio.Event().wait()


@contextlib.asynccontextmanager
async def _serving(collector, monkeypatch, use_quic=True, draft=22, auth=None,
                   **kw):
    """The relay in this process with its events on, and a function that
    connects a client to it."""
    _reset_relay_state()
    events = RelayEvents(otlp.settings(collector.url, {}), port=1, version="v",
                         ids=itertools.count(1),
                         counters=relay._subscription_counters,
                         members=relay._report_members,
                         relay_sets=relay._RelaySets(), **kw)
    events.exporter._flush_s = 0.05
    events.exporter.start()
    monkeypatch.setattr(relay, "_events", events)
    port = free_udp_port()
    server = relay._build_server("127.0.0.1", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft, auth=auth)
    handle = await server.serve()

    @contextlib.asynccontextmanager
    async def connect(path="/", token=None):
        client = MOQTClient("127.0.0.1", port, path=path, use_quic=use_quic,
                            verify_tls=False, supported_drafts=draft)
        async with client.connect() as s:
            await s.client_session_init(parameters=token and {
                SetupParamType.AUTH_TOKEN: token})
            yield s
    try:
        yield events, connect
    finally:
        await server.close_sessions(timeout=1.0)
        handle.close()
        await asyncio.to_thread(events.exporter.close, 5)


async def _sub(session, name, objects=0):
    """Subscribed, and delivered `objects`."""
    got = []
    t = SubscribedTrack(session, _NS, name,
                        on_object=lambda *a: got.append(a))
    await t.subscribe(timeout=5.0)
    await _until(lambda: len(got) >= objects)
    return t


@contextlib.contextmanager
def capture_log(caplog):
    """The relay's log in caplog: aiomoqt's loggers do not propagate."""
    relay.logger.addHandler(caplog.handler)
    try:
        yield
    finally:
        relay.logger.removeHandler(caplog.handler)


@pytest.fixture
def debug_log():
    """A function that sends aiomoqt's log, from DEBUG up, through events."""
    level, shown = get_log_level(), relay.logger.handlers[0]

    def start(events):
        set_log_level(logging.DEBUG)
        set_log_handler(events.log_handler(logging.DEBUG, shown))
    yield start
    set_log_handler(shown)
    set_log_level(logging.INFO if level is None else level)


async def _until(ready, timeout=10.0):
    async with asyncio.timeout(timeout):
        while not ready():
            await asyncio.sleep(0.02)


def _checked(c):
    """The relay's reports, in order, checked against -00."""
    reports = [r for a, r in c.reports() if a["report.relay"] is True]
    cddl.check_reports(reports, cddl.RELAY_OTLP)
    return reports


def _sets(c, report=-1):
    """The sets of one sample, by id: the last by default."""
    reports = _checked(c)
    at = sorted({r["generatedAt"] for r in reports})[report]
    return {s["id"]: s for r in reports if r["generatedAt"] == at
            for s in r["sets"]}


def _every_set(c):
    """Each set reported, in order."""
    return [s for r in _checked(c) for s in r["sets"]]


def _one(rows, **want):
    found = [a for _, a in rows
             if all(a.get(k) == v for k, v in want.items())]
    assert len(found) == 1, (want, rows)
    return found[0]


# -- events -------------------------------------------------------------

@requires_certs
@_PATHS
async def test_sessions_and_requests(use_quic, draft, monkeypatch):
    """Two tracks on one session: each request has its own result, latency
    and end."""
    with Collector() as c:
        async with _serving(c, monkeypatch, use_quic, draft) as (_, connect):
            async with connect("/?token=s3cret" if use_quic else "/") as pub:
                tracks = [_Prod(pub, _NS, n) for n in ("video", "au/dio")]
                for t in tracks:
                    await t.publish()
                await until_published(_NS, ["video", "au/dio"])
                async with connect() as sub:
                    video = await _sub(sub, "video", 12)
                    await _sub(sub, "au/dio", 1)
                    with pytest.raises(MOQTRequestError):
                        await _sub(sub, "missing")
                    sub.unsubscribe(video.request_id)
                    await asyncio.sleep(0.1)
        resource, events = c.resource(), c.events()
    assert resource["service.name"] == "aiomoqt-relay"
    assert resource["service.version"] == "v"
    assert resource["service.instance.id"] == f"{resource['host.name']}:1"
    assert len(resource["relay.boot_id"]) == 16

    setups = [a for e, a in events if e == "SETUP"]
    assert [a["session"] for a in setups] == [1, 2]
    for a in setups:
        assert (a["status"], a["class"], a["opened"]) == (
            "ok", "session", "accepted")
        assert (a["version"], a["path"], a["peer_class"]) == (
            draft, "/", "participant")
        assert a["transport"] == ("quic" if use_quic else "webtransport")
        assert a["moqt_impl"].startswith("aiomoqt/")
        assert 0 <= a["latency_ms"] < 5000
        assert "peer" not in a and a["peer_trunc"] == "127.0.0.0/24"
        assert "session_uid" not in a

    for name, ftn in (("video", "video"), ("au/dio", "au.2fdio")):
        _one(c.events("PUBLISH"), session=1, dir="rx", status="ok",
             ftn=f"{_SAFE_NS}--{ftn}")
        a = _one(c.events("SUBSCRIBE"), track=ftn)
        assert (a["session"], a["dir"], a["status"]) == (2, "rx", "ok")
        assert (a["namespace"], a["priority"], a["forward"]) == (
            _SAFE_NS, 128, True)
        assert "alias" in a and 0 <= a["latency_ms"] < 5000
    refused = _one(c.events("SUBSCRIBE"), track="missing")
    assert (refused["status"], refused["error_code"],
            refused["error_class"]) == ("error", 0x10, "does_not_exist")

    left = _one(c.events("UNSUBSCRIBE"), track="video")
    assert left["end_reason"] == "unsubscribed" and "status" not in left
    assert left["req"] == video.request_id
    # Of 12 objects at least 10 have a payload; the rest end a group.
    assert left["subgroups"] >= 2 and left["bytes_queued"] > 1000
    assert left["age_ms"] > 0
    # Over WebTransport the request's stream can end before the session.
    assert _one(c.events("UNSUBSCRIBE"), track="au.2fdio")["end_reason"] in (
        ("session_closed",) if use_quic else ("session_closed",
                                              "unsubscribed"))
    ended = _one(c.events("PUBLISH_DONE"), track="video")
    assert ended["objects"] >= 12 and ended["bytes"] >= 1000

    ends = {a["session"]: a for _, a in c.events("SESSION_END")}
    assert ends[2]["requests"] == 3 and ends[1]["requests"] == 2
    for a in ends.values():
        assert a["status"] == "ok" and a["error_code"] == 0
        assert a["duration_ms"] > 0 and a["srtt_us"] > 0

    text = json.dumps(c.requests)
    assert "s3cret" not in text
    severities = {r["severityText"] for r in c.records()
                  if r["attributes"].get("track") == "missing"}
    assert severities == {"ERROR"}


@requires_certs
@_PATHS
async def test_publish_done_carries_its_stream_count(use_quic, draft,
                                                     monkeypatch):
    """A publisher ending its track: the PUBLISH_DONE it sends and the one
    the relay sends its subscriber each carry their Stream Count."""
    with Collector() as c:
        async with _serving(c, monkeypatch, use_quic, draft) as (_, connect), \
                connect() as pub, connect() as sub:
            track = _Prod(pub, _NS, "video")
            await track.publish()
            await until_published(_NS, ["video"])
            await _sub(sub, "video", 12)
            track.end()
            await _until(lambda: len(c.events("PUBLISH_DONE")) >= 2)
        dones = c.events("PUBLISH_DONE")
    # Session 1 publishes, session 2 subscribes.
    by_session = {a["session"]: a for _, a in dones}
    assert set(by_session) == {1, 2}, dones
    for a in by_session.values():
        assert a["stream_count"] >= 2, a


@requires_certs
@_PATHS
async def test_fetch(use_quic, draft, monkeypatch):
    with Collector() as c:
        async with _serving(c, monkeypatch, use_quic, draft) as (_, connect), \
                connect() as pub, connect() as sub:
            await _Prod(pub, _NS, "video").publish()
            await until_published(_NS, ["video"])
            await _sub(sub, "video", 12)
            for name in ("video", "missing"):
                req = sub.fetch(_NS, name, start_group=0, start_object=0,
                                end_group=1, end_object=0)
                with contextlib.suppress(MOQTRequestError):
                    await sub._await_response(req.request_id, timeout=5)
                    await sub.await_fetch_done(req.request_id, timeout=5)
            await _until(lambda: len(c.events("FETCH")) == 2)
    a = _one(c.events("FETCH"), track="video")
    assert (a["status"], a["end_reason"], a["fetch_type"]) == (
        "ok", "fin", "standalone")
    assert (a["start"], a["end"]) == ("0:0", "1:0")
    assert (a["objects"], a["bytes"]) == (10, 1000)
    assert a["fetch_ms"] >= a["latency_ms"] >= 0
    a = _one(c.events("FETCH"), track="missing")
    assert (a["status"], a["end_reason"]) == ("error", "request_error")


@requires_certs
async def test_reports(monkeypatch):
    """A Metric Report of the relay, its track, and both sessions: the
    publisher's PUBLISH that the relay receives, the viewer's SUBSCRIBE that
    it sends. No access event carries counters every few seconds."""
    with Collector() as c:
        async with _serving(c, monkeypatch) as (events, connect), \
                connect() as pub, connect() as sub:
            await _Prod(pub, _NS, "video").publish()
            await until_published(_NS, ["video"])
            viewer = await _sub(sub, "video", 3)
            await asyncio.sleep(0.2)
            await events.report()
            await _until(lambda: c.reports())
        published = _one(c.events("PUBLISH"), session=1)
        resource = c.resource()
    assert resource["relay.schema"] == "aiomoqt.v3"
    attributes, report = c.reports()[0]
    # Cut to 64 characters with the boot ID kept: CI hosts' names run long.
    reporter = relay_events.reporter_id(f"{resource['host.name']}:1",
                                        resource['relay.boot_id'][:8])
    assert reporter.startswith(resource['host.name'][:40])
    assert attributes == {
        "reporter.id": reporter, "report.relay": True,
        "report.version": "draft-00", "report.sequence": 0,
        "report.part": 1, "report.parts": 1}
    assert report["reporter"] == {"id": reporter, "relay": True,
                                  "displayName": f"{resource['host.name']}:1"}
    assert (report["version"], report["sequence"]) == ("draft-00", 0)
    sets = _sets(c)
    ns, pub_req, sub_req = ["otlp", "live show"], published["req"], \
        viewer.request_id
    r = sets["relay:1"]
    assert (r["name"], r["software"]) == (resource["service.instance.id"],
                                          "aiomoqt-relay v")
    assert r["startedAt"] == resource["relay.started"]
    assert (r["sessions"], r["tracks"], r["subscriptions"], r["subscribers"],
            r["publishers"]) == (2, 1, 1, 1, 1)
    assert r["bytesReceived"] >= 300 and r["totalCpuTime"] > 0
    track, = [s for s in sets.values() if s["type"] == "relay-track"]
    assert (track["namespace"], track["trackName"], track["source"],
            track["sourceId"], track["subscribers"]) == (
        ns, "video", "publisher", "session:1", 1)
    assert track["bytesReceived"] == r["bytesReceived"]
    for n in (1, 2):
        s = sets[f"session:{n}"]
        assert (s["role"], s["version"], s["binding"], s["state"],
                s["transportId"]) == ("server", "draft-22", "quic",
                                      "established", f"transport:{n}")
        assert s["startedAt"] <= report["generatedAt"] and s["setupTime"] > 0
        assert "sessionUid" not in s
        assert sets[f"transport:{n}"]["bytesSent"] > 0
    inbound = sets[f"inbound-track:1:{pub_req}"]
    assert (inbound["namespace"], inbound["trackName"],
            inbound["sessionId"]) == (ns, "video", "session:1")
    assert inbound["objectsReceived"] >= 3
    received = sets[f"subscription:1:{pub_req}"]
    assert (received["trackId"], received["state"], received["paused"]) == (
        f"inbound-track:1:{pub_req}", "active", False)
    outbound = sets[f"outbound-track:2:{sub_req}"]
    assert (outbound["subscriptions"], outbound["objectsDropped"]) == (1, 0)
    sent = sets[f"subscription:2:{sub_req}"]
    assert 0 < outbound["objectsSent"] == sent["objectsSent"]
    assert 0 < outbound["bytesSent"] == sent["bytesSent"]
    assert (sent["trackId"], sent["requestId"], sent["state"], sent["paused"],
            sent["priority"], sent["totalPauseTime"]) == (
        f"outbound-track:2:{sub_req}", sub_req, "active", False, 128, 0)
    assert 0 <= sent["firstObjectTime"] < 5
    assert sent["deliveryStallThreshold"] == 10 and "forward" not in sent
    assert {s["id"] for s in sets.values() if s["type"] == "requests"} == {
        "requests:1:publish:incoming", "requests:2:subscribe:incoming"}
    for n, kind in ((1, "publish"), (2, "subscribe")):
        rq = sets[f"requests:{n}:{kind}:incoming"]
        assert (rq["kind"], rq["direction"], rq["sessionId"]) == (
            kind, "incoming", f"session:{n}")
        assert tuple(rq[k] for k in ("count", "succeeded", "failed",
                                     "cancelled", "active")) == (1, 1, 0, 0, 0)
        assert rq["responseTime"]["count"] == 1 and "errorCodes" not in rq
        assert "ended" not in rq
    assert "127.0.0.1" not in json.dumps(c.reports())
    assert not [e for e, _ in c.events() if e.endswith("_STATS")]


@requires_certs
async def test_each_report_takes_its_transport_figures(monkeypatch):
    """Each session's transport set holds figures taken for the report,
    not those the report before asked for."""
    with Collector() as c:
        async with _serving(c, monkeypatch) as (events, connect), \
                connect(), connect():
            for _ in range(2):
                await events.report()
                await asyncio.sleep(0.5)
            await _until(lambda: len(c.reports()) >= 2)
    at = max(r["generatedAt"] for _, r in c.reports())
    lags = [at - s["timestamp"] for s in _sets(c).values()
            if s["type"] == "transport"]
    assert len(lags) == 2 and all(0 <= lag <= 50 for lag in lags), lags


@requires_certs
async def test_reports_have_the_final_sets(monkeypatch):
    """A subscription, then its session, reported once more, ended, and
    never again."""
    with Collector() as c:
        async with _serving(c, monkeypatch) as (events, connect), \
                connect() as pub:
            await _Prod(pub, _NS, "video").publish()
            await until_published(_NS, ["video"])
            async with connect() as sub:
                viewer = await _sub(sub, "video", 3)
                with pytest.raises(MOQTRequestError):
                    await sub.subscribe("otlp/none", "t", wait_response=True)
                await events.report()
                sub.unsubscribe(viewer.request_id)
                await asyncio.sleep(0.2)
                await events.report()
                sub.close(SessionCloseCode.PROTOCOL_VIOLATION, "see 10.1.2.3")
                await _until(lambda: c.events("SESSION_END"))
            await events.report()
            await asyncio.sleep(0.01)
            await events.report()
            await _until(lambda: len({r["generatedAt"]
                                      for _, r in c.reports()}) == 4)
    req = viewer.request_id
    left = _sets(c, 1)
    for id_ in (f"subscription:2:{req}", f"outbound-track:2:{req}"):
        assert left[id_]["ended"] is True
    assert left[f"subscription:2:{req}"]["state"] == "done"
    assert "errorCode" not in left[f"subscription:2:{req}"]
    assert left[f"outbound-track:2:{req}"]["subscriptions"] == 0
    assert "ended" not in left["session:2"]
    closed = _sets(c, 2)
    s = closed["session:2"]
    assert (s["state"], s["ended"], s["errorCode"], s["reason"]) == (
        "closed", True, 3, "see [address]")
    assert closed["transport:2"]["ended"] is True
    requests = "requests:2:subscribe:incoming"
    assert "ended" not in left[requests]
    final = closed[requests]
    assert final["ended"] is True
    assert tuple(final[k] for k in ("count", "succeeded", "failed",
                                    "cancelled", "active")) == (2, 1, 1, 0, 0)
    assert final["errorCodes"] == [[int(RequestErrorCode.DOES_NOT_EXIST), 1]]
    assert "session:2" not in _sets(c, 3)
    for id_ in ("session:2", f"subscription:2:{req}", requests):
        reported = [x for x in _every_set(c) if x["id"] == id_]
        assert [x.get("ended", False) for x in reported][-1] is True
        assert sum(x.get("ended", False) for x in reported) == 1


@requires_certs
async def test_a_paused_subscription(monkeypatch):
    """Forward State 0 from a REQUEST_UPDATE: paused, and the time counts."""
    with Collector() as c:
        async with _serving(c, monkeypatch) as (events, connect), \
                connect() as pub, connect() as sub:
            await _Prod(pub, _NS, "video").publish()
            await until_published(_NS, ["video"])
            viewer = await _sub(sub, "video", 1)
            await sub.request_update(viewer.request_id, forward=0,
                                     wait_response=True)
            await asyncio.sleep(0.3)
            await events.report()
            await sub.request_update(viewer.request_id, forward=1,
                                     wait_response=True)
            await asyncio.sleep(0.1)
            await events.report()
            await _until(lambda: len(c.reports()) == 2)
    paused = _sets(c, 0)[f"subscription:2:{viewer.request_id}"]
    resumed = _sets(c, 1)[f"subscription:2:{viewer.request_id}"]
    assert paused["paused"] is True and paused["totalPauseTime"] >= 0.25
    assert resumed["paused"] is False
    assert resumed["totalPauseTime"] >= paused["totalPauseTime"]


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_each_subscription_has_the_values_in_effect(use_quic,
                                                          monkeypatch):
    """Two subscriptions of one viewer: one asks for neither priority nor
    group order, of a track its publisher sends Descending; the other at
    priority 7, then 9 by REQUEST_UPDATE, of an Ascending one."""
    with Collector() as c:
        async with _serving(c, monkeypatch, use_quic) as (events, connect), \
                connect() as pub, connect() as sub:
            for name, props in (("down", {0x22: int(GroupOrder.DESCENDING)}),
                                ("up", None)):
                await _Prod(pub, _NS, name, track_properties=props).publish()
            await until_published(_NS, ["down", "up"])
            down = await _sub(sub, "down", 1)
            up = SubscribedTrack(sub, _NS, "up")
            await up.subscribe(timeout=5.0, priority=7)
            await events.report()
            await sub.request_update(up.request_id, parameters={
                ParamType.SUBSCRIBER_PRIORITY: 9}, wait_response=True)
            await events.report()
            await _until(lambda: len(c.reports()) == 2)

    def in_effect(report, req):
        s = _sets(c, report)[f"subscription:2:{req}"]
        return s["priority"], s["groupOrder"]
    assert in_effect(0, down.request_id) == (128, "descending")
    assert in_effect(0, up.request_id) == (7, "ascending")
    assert in_effect(1, down.request_id) == (128, "descending")
    assert in_effect(1, up.request_id) == (9, "ascending")


@requires_certs
async def test_the_relays_subscribe_is_an_inbound_track(monkeypatch):
    """The relay receives the objects of its SUBSCRIBE to a publisher."""
    with Collector() as c:
        async with _serving(c, monkeypatch) as (events, connect), \
                connect() as pub, connect() as sub:
            track = _Prod(pub, _NS, "video")
            track.attach(pub)
            await pub.publish_namespace(_NS, wait_response=True)
            await _sub(sub, "video", 3)
            await events.report()
            await _until(lambda: c.reports())
    upstream = _one(c.events("SUBSCRIBE"), dir="tx")
    sets = _sets(c)
    received = sets[f"inbound-track:1:{upstream['req']}"]
    assert received["objectsReceived"] >= 3
    made = sets[f"subscription:1:{upstream['req']}"]
    assert made["priority"] == 128 and made["repairRequestCount"] == 0
    # The relay sent the request: the time to its answer.
    rt = made["responseTime"]
    assert rt["count"] == 1 and sum(rt["counts"]) == 1
    assert 0 <= rt["sum"] < 5
    viewer = _one(c.events("SUBSCRIBE"), dir="rx")
    assert sets[f"outbound-track:2:{viewer['req']}"]["subscriptions"] == 1
    assert "responseTime" not in sets[f"subscription:2:{viewer['req']}"]


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_each_track_has_its_own_counts(use_quic, monkeypatch):
    """Two tracks of one publisher session to one viewer session: groups
    received, completed and sent, publisher priority and a reset stream,
    counted per track; the relay's cache and payload counts. The last
    report, at shutdown, ends every set."""
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "cloud.region=lab-1")
    monkeypatch.setattr(relay, "_fetch_objects", {"cache": 0, "upstream": 0})
    monkeypatch.setattr(relay, "_replayed", 0)
    go = asyncio.Event()
    shapes = {"video": (4, 3, 1, 100), "audio": (6, 1, None, 50)}
    with Collector() as c:
        async with _serving(c, monkeypatch, use_quic) as (events, connect), \
                connect() as pub, connect() as sub:
            events.peer_reporter_id = (
                lambda s: "viewer-7" if events.session_id(s) == 2 else None)
            for name, (groups, size, reset, prio) in shapes.items():
                await _Groups(pub, _NS, name, priority=prio, go=go,
                              groups=groups, size=size,
                              reset=reset).publish()
            await until_published(_NS, list(shapes))
            got = {name: [] for name in shapes}
            viewers = {}
            for name in shapes:
                viewers[name] = SubscribedTrack(
                    sub, _NS, name,
                    on_object=lambda *a, n=name: got[n].append(a))
                await viewers[name].subscribe(timeout=5.0)
            go.set()
            await _until(lambda: len(got["video"]) >= 9
                         and len(got["audio"]) >= 6)
            req = sub.fetch(_NS, "audio", start_group=0, start_object=0,
                            end_group=2, end_object=0)
            await sub._await_response(req.request_id, timeout=5)
            await sub.await_fetch_done(req.request_id, timeout=5)
            await asyncio.sleep(0.3)
            await events.report()
            await relay._final_report()
            await _until(lambda: len({r["generatedAt"]
                                      for _, r in c.reports()}) == 2)
            await events.report()
    pushed = {a["track"]: a["req"] for _, a in c.events("PUBLISH")}
    sets = _sets(c, 0)
    final = _sets(c)
    assert len({r["generatedAt"] for _, r in c.reports()}) == 2
    assert all(x.get("ended") for x in final.values()), [
        k for k, x in final.items() if not x.get("ended")]
    assert {k for k in sets if not k.startswith("relay-link")} <= set(final)
    assert all(r["reporter"]["displayName"] == events.name
               for _, r in c.reports())
    for name, (groups, size, reset, prio) in shapes.items():
        resets = int(reset is not None)
        inbound = sets[f"inbound-track:1:{pushed[name]}"]
        assert {k: inbound[k] for k in (
            "deliveryMode", "groupsReceived", "groupsCompleted",
            "streamsReset", "duplicateCount")} == {
            "deliveryMode": "subgroup", "groupsReceived": groups,
            "groupsCompleted": groups - resets, "streamsReset": resets,
            "duplicateCount": 0}, name
        assert inbound["largestLocation"]["group"] == groups - 1
        received = sets[f"subscription:1:{pushed[name]}"]
        assert received["repairRequestCount"] == 0
        assert "responseTime" not in received
        rid = viewers[name].request_id
        out = sets[f"outbound-track:2:{rid}"]
        assert {k: out[k] for k in (
            "deliveryMode", "priority", "groupsSent", "streamsReset")} == {
            "deliveryMode": "subgroup", "priority": prio,
            "groupsSent": groups, "streamsReset": resets}, name
        assert "objectsSentByPriority" not in out
        assert final[f"subscription:2:{rid}"]["state"] == "done"
        sent = sets[f"subscription:2:{rid}"]
        assert (sent["bytesDropped"], sent["bytesExpired"],
                sent["totalDeliveryStallTime"]) == (0, 0, 0.0)
        assert "responseTime" not in sent
    tracks = [s for s in sets.values() if s["type"] == "relay-track"]
    assert len(tracks) == 2
    for t in tracks:
        assert t["subscriberBytesSent"] == t["bytesSent"] > 0
        assert (t["bytesDropped"], t["bytesExpired"]) == (0, 0)
    r = sets["relay:1"]
    assert r["region"] == "lab-1"
    assert (r["bytesDropped"], r["bytesExpired"]) == (0, 0)
    # The FETCH of audio groups 0 to 2, from the cache.
    assert (r["cacheHits"], r["cacheMisses"]) == (3, 0)
    assert 0 < r["cachedBytes"] <= r["bytesReceived"]
    assert sets["session:2"]["peerReporterId"] == "viewer-7"
    assert "peerReporterId" not in sets["session:1"]


@requires_certs
async def test_the_relays_publish_is_an_outbound_track(monkeypatch):
    """The relay sends the objects of the PUBLISH that offers a track."""
    with Collector() as c:
        async with _serving(c, monkeypatch) as (events, connect), \
                connect() as sub, connect() as pub:
            await sub.subscribe_tracks("otlp", wait_response=True)
            await _Prod(pub, _NS, "video").publish()
            sub.publish_ok(await sub.await_publish(timeout=5))
            await _until(lambda: len(c.events("PUBLISH")) == 2)
            await asyncio.sleep(0.2)
            await events.report()
            await _until(lambda: c.reports())
    offered = _one(c.events("PUBLISH"), dir="tx")
    sets = _sets(c)
    sent = sets[f"subscription:1:{offered['req']}"]
    assert sent["trackId"] == f"outbound-track:1:{offered['req']}"
    assert "queuedObjects" in sent
    cause = _one(c.events("PUBLISH"), dir="rx")
    assert sets[f"inbound-track:2:{cause['req']}"]["objectsReceived"] > 0


@requires_certs
async def test_requests_the_relay_sends_name_their_cause(monkeypatch):
    """An upstream SUBSCRIBE shares the trace of the viewer's."""
    with Collector() as c:
        async with _serving(c, monkeypatch) as (_, connect), \
                connect() as pub, connect() as sub:
            track = _Prod(pub, _NS, "video")
            track.attach(pub)
            await pub.publish_namespace(_NS, wait_response=True)
            await _sub(sub, "video", 1)
            await _until(lambda: len(c.events("SUBSCRIBE")) == 2)
        rows = [r for r in c.records() if r.get("eventName") == "SUBSCRIBE"]
    tx, rx = sorted(rows, key=lambda r: r["attributes"]["dir"], reverse=True)
    assert (tx["attributes"]["dir"], tx["attributes"]["session"]) == ("tx", 1)
    assert tx["attributes"]["parent_session"] == 2
    assert tx["attributes"]["parent_req"] == rx["attributes"]["req"]
    assert "parent_req" not in rx["attributes"]
    assert tx["traceId"] == rx["traceId"] and tx["spanId"] != rx["spanId"]
    a = _one(c.events("PUBLISH_NAMESPACE"), status="ok")
    assert a["ns_prefix"] == a["ftn"] == _SAFE_NS and "track" not in a


@requires_certs
async def test_an_offered_track_names_its_cause(monkeypatch):
    """The relay sends it from a task that the publisher's handler starts."""
    with Collector() as c:
        async with _serving(c, monkeypatch) as (_, connect), \
                connect() as sub, connect() as pub:
            await sub.subscribe_tracks("otlp", wait_response=True)
            await _Prod(pub, _NS, "video").publish()
            sub.publish_ok(await sub.await_publish(timeout=5))
            await _until(lambda: len(c.events("PUBLISH")) == 2)
    offered = _one(c.events("PUBLISH"), dir="tx")
    cause = _one(c.events("PUBLISH"), dir="rx")
    assert (offered["session"], cause["session"]) == (1, 2)
    assert (offered["parent_session"], offered["parent_req"]) == (
        2, cause["req"])


def test_a_task_names_a_cause_only_when_given_one():
    """A task started while a request is handled names it only through
    caused(); once the handler returns, nothing is handled."""
    events = RelayEvents(otlp.settings("http://127.0.0.1:9", {}), port=1,
                         version="v", ids=itertools.count(1), counters=None)
    scope = relay_events._Scope(1, relay_events._Request("SUBSCRIBE", True, 4))
    seen = []

    async def task():
        seen.append(relay_events.current_request())

    async def main():
        token = relay_events._scope.set(scope)
        try:
            pinned = asyncio.create_task(events.caused(task()))
            plain = asyncio.create_task(task())
            with events.uncaused():
                assert relay_events.current_request() is None
            assert relay_events.current_request()[0]["req"] == 4
            scope.ended = time.monotonic()
            await asyncio.gather(pinned, plain)
        finally:
            relay_events._scope.reset(token)
    asyncio.run(main())
    assert seen[0][0]["req"] == 4 and seen[1] is None
    unscoped = task()
    assert events.caused(unscoped) is unscoped
    unscoped.close()


@requires_certs
async def test_a_fetch_that_fails_while_served_ends(monkeypatch):
    with Collector() as c:
        async with _serving(c, monkeypatch) as (events, connect), \
                connect() as pub, connect() as sub:
            await _Prod(pub, _NS, "video").publish()
            await until_published(_NS, ["video"])
            await _sub(sub, "video", 6)
            served = events.sessions[2]
            relayed = served.session()

            async def broken(*_a, **_kw):
                raise RuntimeError("broken")
            monkeypatch.setattr(relayed, "serve_fetch", broken)
            req = sub.fetch(_NS, "video", start_group=0, start_object=0,
                            end_group=1, end_object=0)
            await _until(lambda: c.events("FETCH"))
            assert req.request_id not in served.requests
    a = _one(c.events("FETCH"), req=req.request_id)
    assert (a["status"], a["end_reason"]) == ("error", "request_error")


@requires_certs
async def test_namespace_messages_are_counted(monkeypatch):
    with Collector() as c:
        async with _serving(c, monkeypatch) as (_, connect):
            async with connect() as sub, connect() as pub:
                await sub.subscribe_namespace("otlp", wait_response=True)
                await pub.publish_namespace(_NS, wait_response=True)
                pub.publish_namespace_done(_NS)
                await _until(lambda: c.events("PUBLISH_NAMESPACE_DONE"))
    a = _one(c.events("UNSUBSCRIBE_NAMESPACE"), ns_prefix="otlp")
    assert (a["namespace_msgs"], a["namespace_done_msgs"]) == (1, 1)
    a = _one(c.events("PUBLISH_NAMESPACE_DONE"), session=2)
    assert a["end_reason"] == "done"


@requires_certs
async def test_a_session_closed_for_an_error(monkeypatch):
    with Collector() as c:
        async with _serving(c, monkeypatch) as (_, connect):
            async with connect() as s:
                s.close(SessionCloseCode.PROTOCOL_VIOLATION,
                        "see /x?token=s3cret from 203.0.113.7")
                await _until(lambda: c.events("SESSION_END"))
        a = _one(c.events("SESSION_END"), session=1)
    assert (a["status"], a["error_code"], a["error_class"], a["dir"]) == (
        "error", 3, "protocol_violation", "rx")
    assert a["reason"] == "see /x?[removed] from 203.0.113.0/24"


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_refused_tokens(use_quic, monkeypatch, debug_log):
    """A refused SETUP is a SETUP record too, and no record or line shows
    a token."""
    auth = CatAuth("k", "a-secret-of-some-length")
    good = auth.mint(actions=[0])
    bad = CatAuth("k", "another-secret-here").mint()
    with Collector() as c:
        async with _serving(c, monkeypatch, use_quic, auth=auth) as (e, connect):
            debug_log(e)
            with pytest.raises(MOQTException):
                async with connect(token=bad):
                    pass
            async with connect(token=good) as s:
                with pytest.raises(MOQTRequestError):
                    await _sub(s, "video")
            await _until(lambda: len(c.events("SESSION_END")) == 2)
    refused = _one(c.events("SETUP"), session=1)
    assert (refused["status"], refused["error_code"],
            refused["error_class"]) == ("rejected", 2, "unauthorized")
    assert _one(c.events("SESSION_END"), session=1)["status"] == "error"
    assert _one(c.events("SETUP"), session=2)["status"] == "ok"
    a = _one(c.events("SUBSCRIBE"), session=2)
    assert (a["status"], a["error_class"]) == ("error", "unauthorized")
    text = json.dumps(c.requests)
    assert any("AuthToken" in r["body"]["stringValue"] for r in c.lines())
    for token in (bytes(good), bytes(bad)):
        for shown in (token.hex(), repr(token)[2:-1], str(list(token))[1:-1]):
            assert shown[8:40] not in text and shown[-40:-8] not in text


@requires_certs
@pytest.mark.parametrize("address", ["full", "prefix", "none"])
async def test_addresses_and_session_uid_are_sent_as_configured(address,
                                                                monkeypatch):
    with Collector() as c:
        async with _serving(c, monkeypatch, client_address=address,
                            session_uid=address == "full") as (events,
                                                               connect):
            async with connect() as s:
                uid = f"{s.session_uid:016x}"
                await events.report()
            await events.report()
            await _until(lambda: len(c.reports()) == 2)
        setup, = [a for _, a in c.events("SETUP")]
    assert ("peer" in setup) == (address == "full")
    assert ("peer_trunc" in setup) == (address != "none")
    sessions = [x for x in _every_set(c) if x["type"] == "session"]
    assert len(sessions) == 2 and sessions[1]["ended"]
    if address == "full":
        assert all(a["session_uid"] == uid for _, a in c.events())
        assert all(x["sessionUid"] == uid for x in sessions)
    else:
        assert uid not in json.dumps(c.requests)
    assert "127.0.0" not in json.dumps(c.reports())


@requires_certs
@pytest.mark.parametrize("broken", [
    "_Observer", "_Observer._open", "_Observer._write", "_Scope",
    "truncate_address"])
async def test_a_failing_event_costs_only_itself(broken, monkeypatch, caplog):
    """The session is served as without the export."""
    def fail(*_a, **_kw):
        raise RuntimeError("broken")
    with Collector() as c:
        async with _serving(c, monkeypatch) as (events, connect):
            where, _, name = broken.rpartition(".")
            monkeypatch.setattr(getattr(relay_events, where, relay_events),
                                name, fail)
            with capture_log(caplog):
                async with connect() as pub, connect() as sub:
                    await _Prod(pub, _NS, "video").publish()
                    await until_published(_NS, ["video"])
                    await _sub(sub, "video", 3)
    assert events._failures and "an event failed" in caplog.text


@requires_certs
async def test_reports_go_on_after_a_failure(monkeypatch):
    """One session's, the relay's sets, and a whole report's."""
    with Collector() as c:
        async with _serving(c, monkeypatch, interval=0.1) as (events, connect), \
                connect() as pub, connect() as sub:
            await _Prod(pub, _NS, "video").publish()
            await until_published(_NS, ["video"])
            await _sub(sub, "video", 1)

            def fail(*_a):
                raise RuntimeError("broken")
            relayed = events.sessions[1].session()
            monkeypatch.setattr(relayed, "_path_stats", fail)
            monkeypatch.setattr(events, "relay_sets", fail)
            await events.report()
            assert events._failures >= 2
            await _until(lambda: c.reports())
            sets = _sets(c)
            assert "session:2" in sets and "session:1" not in sets
            assert sets["relay:1"]["sessions"] == 2
            report, left = events.report, [fail]

            async def once():
                if left:
                    left.pop()()
                await report()
            monkeypatch.setattr(events, "report", once)
            task = asyncio.create_task(events.run())
            await _until(lambda: not left and len(c.reports()) > 1)
            task.cancel()


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_closed_sessions_leave_no_garbage(use_quic, monkeypatch):
    with Collector() as c:
        async with _serving(c, monkeypatch, use_quic) as (events, connect), \
                connect() as pub:
            await _Prod(pub, _NS, "video").publish()
            await until_published(_NS, ["video"])
            gc.collect()
            gc.disable()
            try:
                for _ in range(3):
                    async with connect() as sub:
                        await _sub(sub, "video", 1)
                        await events.report()
                await _until(lambda: len(c.events("SESSION_END")) == 3)
                await asyncio.sleep(0.2)
                assert len(events.sessions) == 1
                gc.set_debug(gc.DEBUG_SAVEALL)
                gc.collect()
                left = _relay_side(gc.garbage)
            finally:
                gc.set_debug(0)
                gc.garbage.clear()
                gc.enable()
    assert not left, left


@pytest.fixture
def text():
    """What a record shows of a peer's text."""
    events = RelayEvents(otlp.settings("http://127.0.0.1:9", {}), port=1,
                         version="v", ids=itertools.count(1), counters=None)
    return relay_events._Observer(events, test_safe_names, 1, {})._text


@pytest.mark.parametrize("shape", HOSTILE)
def test_hostile_text_does_not_hold_the_loop(shape, text):
    """What a SETUP can carry before any authorization."""
    for value in (HOSTILE[shape](65535), HOSTILE[shape](65535).encode()):
        for url in (False, True):
            assert best_of_three(text, value, url) < 0.1
            assert len(text(value, url)) <= 4 * MAX_TEXT


@pytest.mark.parametrize("secret, shown", [
    ("token=" + "s3cret" * 200, "s3"), ("token='" + "s3 cret " * 200, "s3"),
    ("2001:db8:1:77:77:77:77:7", "77"), ("203.0.113.77", "77"),
    ("2600:1700:abcd:ef01::9abc:def0:51234", "ef01"),
    ("2600:1700:abcd:ef01:1:2:9abc:def0:443", "ef01")])
@pytest.mark.parametrize("cut_at", [MAX_TEXT, READ_TEXT])
def test_text_cut_within_a_secret(secret, shown, cut_at, text):
    for before in range(cut_at - 30, cut_at + 1):
        for lead in ("x " * (before // 2),
                     # Removed, it moves what follows forward.
                     "token=" + "y" * (before - 7) + " "):
            kept = text(lead + secret + " z" * 999)
            assert shown not in kept and len(kept) <= MAX_TEXT, kept


async def test_a_report_forgets_a_session_that_is_gone():
    events = RelayEvents(otlp.settings("http://127.0.0.1:9", {}), port=1,
                         version="v", ids=itertools.count(1), counters=None)

    class Session:
        _observer = None
    session = Session()
    events.sessions[7] = relay_events._Observer(events, session, 7, {})
    del session
    await events.report()
    assert not events.sessions


def test_safe_names():
    assert safe_name(b"a_B9") == "a_B9"
    assert safe_name("é-/ .".encode()) == ".c3.a9.2d.2f.20.2e"
    assert safe_namespace((b"a", b"", b"b-c")) == "a--b.2dc"
    assert len(safe_name(b"/" * 4096)) == MAX_NAME
    assert len(safe_namespace((b"/" * 100,) * 32)) == MAX_NAME


# -- the process --------------------------------------------------------

def _relay(tmp_path, *args, log="relay.txt"):
    port = free_udp_port()
    path = tmp_path / log
    proc = spawn("moq_interop_relay", "--bind", "127.0.0.1", "--port", port,
                 "--cert", CERT, "--key", KEY, "--quic", "--startup-hold", 0,
                 "--log-level", "info", *args, log=path)
    wait_for(path, "Listening on", proc)
    return proc, port, path


async def _visit(port):
    client = MOQTClient("127.0.0.1", port, path="/?jwt=s3cret", use_quic=True,
                        verify_tls=False, supported_drafts=22)
    async with client.connect() as s:
        await s.client_session_init()
        with pytest.raises(MOQTRequestError):
            await _sub(s, "missing")
        await asyncio.sleep(0.1)
        return f"{s.session_uid:016x}"


@requires_certs
async def test_the_relay_sends_its_log_and_flushes_at_exit(tmp_path):
    """The lines of relay.log, those of a request with its attributes; the
    last ones at exit. The session_uid only where it was asked for."""
    with Collector() as c:
        proc, port, _ = _relay(
            tmp_path, "--otlp", c.url, "--log-dir", tmp_path / "logs",
            "--status-dir", tmp_path / "status", "--otlp-session-uid",
            "--otlp-client-address", "full", "--otlp-stats-interval", 0.5)
        try:
            uid = await _visit(port)
            await _until(lambda: c.events("SESSION_END"))
            await _until((tmp_path / "status/platform.json").exists)
            await _until(lambda: any(
                s["id"] == "session:1" and s.get("ended")
                for _, r in c.reports() for s in r["sets"]))
        finally:
            stop(proc)
        lines = c.lines()
        started = c.resource()["relay.started"]
        reports = c.reports()
    cddl.check_reports([r for _, r in reports], cddl.RELAY_OTLP)
    assert proc.returncode == 0
    logged = [line.split(": ", 1)[1] for line in
              (tmp_path / "logs/relay.log").read_text().splitlines()]
    bodies = [r["body"]["stringValue"] for r in lines]
    assert bodies[-1] == "RELAY: exit"
    # Its first line is from before the export starts, and a query it shows
    # as `?...` is gone.
    assert [b.replace("[removed]", "...") for b in bodies] == logged[1:]
    refused = [r for r in lines if "-> DOES_NOT_EXIST" in
               r["body"]["stringValue"]]
    assert refused[0]["attributes"] == {
        "session": 1, "req": 0, "namespace": _SAFE_NS, "track": "missing",
        "logger.name": "aiomoqt.relay"}
    event, = [r for r in c.records() if r.get("eventName") == "SUBSCRIBE"]
    assert refused[0]["traceId"] == event["traceId"]
    assert "s3cret" not in json.dumps(c.requests)

    assert all(a["session_uid"] == uid for _, a in c.events())
    assert uid not in json.dumps(lines)
    session, = [s for _, r in reports for s in r["sets"]
                if s["id"] == "session:1" and s.get("ended")]
    assert session["sessionUid"] == uid
    assert all(r["sets"][0]["type"] == "relay" for _, r in reports)
    assert [a["report.sequence"] for a, _ in reports] == list(
        range(len(reports)))
    status = json.loads((tmp_path / "status/status.json").read_text())
    assert int(status["relay"]["started"] * 1000) == started
    for name in ("logs/relay.log", "status/status.json",
                 "status/platform.json", "relay.txt"):
        assert uid not in (tmp_path / name).read_text()


@requires_certs
async def test_a_dead_collector_does_not_stop_the_relay(tmp_path):
    with Collector() as c:
        dead = c.url
    proc, port, log = _relay(tmp_path, "--otlp", dead)
    try:
        await _visit(port)
        text = wait_for(log, "records dropped", proc)
        assert "ConnectionRefusedError" in text
        await _visit(port)
    finally:
        t0 = time.monotonic()
        stop(proc)
    assert proc.returncode == 0 and time.monotonic() - t0 < 6


@pytest.mark.parametrize("args, env, error", [
    (["--otlp", "ftp://x"], {}, "endpoint"),
    (["--otlp"], {"OTEL_EXPORTER_OTLP_PROTOCOL": "grpc"}, "grpc"),
    (["--otlp", "--otlp-stats-interval", "-1"], {}, "--otlp-stats-interval"),
    (["--otlp", "https://c"], {"OTEL_EXPORTER_OTLP_CLIENT_KEY": "/k.pem"},
     "needs OTEL_EXPORTER_OTLP_CLIENT_CERTIFICATE"),
])
def test_bad_settings_stop_the_start(args, env, error):
    p = subprocess.run(
        [sys.executable, "-m", "aiomoqt.tools.moq_interop_relay", *args],
        env={**ENV, **env}, cwd=REPO, capture_output=True, text=True,
        timeout=60)
    assert p.returncode == 1 and error in p.stderr


def test_flags(tmp_path):
    args = relay.parse_args([])
    assert args.otlp is None
    assert (args.otlp_log_level, args.otlp_client_address,
            args.otlp_session_uid, args.otlp_stats_interval) == (
        "info", "prefix", False, 5.0)
    assert relay.parse_args(["--otlp"]).otlp == ""
    path = tmp_path / "relay.toml"
    path.write_text('otlp = "http://c:4318"\notlp-session-uid = true\n'
                    'otlp-log-level = "warning"\n')
    args = relay.parse_args(["--config", str(path)])
    assert (args.otlp, args.otlp_session_uid, args.otlp_log_level) == (
        "http://c:4318", True, "warning")


def test_off_imports_nothing():
    code = ("import sys; from aiomoqt.tools import moq_interop_relay as r; "
            "r.parse_args([]); print(r._events, [m for m in sys.modules if "
            "m.endswith(('otlp', 'relay_events')) or m == 'http.client'])")
    p = subprocess.run([sys.executable, "-c", code], cwd=REPO, text=True,
                       capture_output=True, timeout=60,
                       env={**ENV, "OTEL_EXPORTER_OTLP_ENDPOINT": "http://x"})
    assert p.stdout.strip() == "None []", p.stderr
