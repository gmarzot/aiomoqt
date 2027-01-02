"""aiomoqt-relay --collect-session-analytics: the relay takes each client's
`.session/analytics`, PUBLISHed by the client on the relay's request or by
the relay's SUBSCRIBE, and sends each report, as received, to the OTLP
collector."""
import asyncio
import collections
import contextlib
import itertools
import json
import logging
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from aiomoqt import client as client_mod
from aiomoqt.client import MOQTClient
from aiomoqt.context import profile_for
from aiomoqt.media.analytics import CLIENT_SETS
from aiomoqt.protocol import _MOQTSessionMixin, control_log
from aiomoqt import session_analytics
from aiomoqt.session_analytics import (
    AnalyticsOffer, AnalyticsTrack, SessionAnalytics,
)
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.tools import relay_client_reports
from aiomoqt.tools.relay_client_reports import (
    MAX_REPORT_BYTES, MAX_REPORTER_ID, PUBLISH, PUBLISH_THEN_SUBSCRIBE,
    REPORT_BURST, SUBSCRIBE, ClientReports, _Collection, reporter_id,
)
from aiomoqt.tools.relay_events import RelayEvents
from aiomoqt.tools.relay_sampler import RelaySampler
from aiomoqt.track import PublishedTrack, SubscribedTrack
from aiomoqt.types import MOQTRequestError, RequestErrorCode
from aiomoqt.utils import otlp
from aiomoqt.utils.logger import get_log_level, set_log_level

from aiomoqt.tests import _report_cddl as cddl
from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._otlp import REPORT_SCOPE, Collector
from aiomoqt.tests._procs import ENV, REPO, free_udp_port
from aiomoqt.tests._relay_wait import until_published
from aiomoqt.tests.test_relay_forwarding import _reset_relay_state
from aiomoqt.tests.test_relay_otlp import _NS, _Prod, _until, capture_log
from aiomoqt.tests.test_session_analytics import (
    _Viewer, check_report, check_shape,
)

# Reports each serving client sends.
REPORTS = 5


def _asking(ms):
    """The relay's request for every client set, `ms` apart."""
    return {"metricSets": list(CLIENT_SETS), "reportInterval": ms}


def _serving(monkeypatch, count=REPORTS, big=(), edit=None):
    """Clients with session_analytics serve `count` reports a session, 50 ms
    apart, those whose index is in `big` padded past MAX_REPORT_BYTES, the
    others passed through edit(index, body) if given, and no final report.
    The bodies served, by serving session."""
    served = collections.defaultdict(list)
    payload, takes = AnalyticsTrack.payload, AnalyticsTrack._takes_object

    async def no_final(self, error_code=0, reason=None):
        return False
    monkeypatch.setattr(AnalyticsTrack, "finish", no_final)

    def counted_takes(self, out):
        return (len(served[self._subs[0].session]) < count
                and takes(self, out))

    def kept_payload(self):
        body = payload(self)
        bodies = served[self._subs[0].session]
        if len(bodies) in big:
            body = body[:-1] + b',"pad":"' + b"x" * MAX_REPORT_BYTES + b'"}'
        elif edit is not None:
            body = edit(len(bodies), body)
        bodies.append(body)
        return body
    monkeypatch.setattr(AnalyticsTrack, "_takes_object", counted_takes)
    monkeypatch.setattr(AnalyticsTrack, "payload", kept_payload)
    monkeypatch.setattr(AnalyticsTrack, "_next_interval", lambda self: 0.05)
    return served


@contextlib.asynccontextmanager
async def _relay(collector, monkeypatch, use_quic=True, collect=True,
                 serve=False, mode="subscribe", interval=2.0, **kw):
    """The relay in this process with --otlp, --collect-session-analytics
    `mode` if `collect` and minimal --session-analytics every `interval`
    if `serve`; its ClientReports and a function that connects a client,
    one that serves `.session/analytics` with `analytics` (True or a
    SessionAnalytics). connect.server is the relay's."""
    _reset_relay_state()
    monkeypatch.setattr(relay, "_session_analytics", serve)
    monkeypatch.setattr(relay, "_session_analytics_interval_s", interval)
    monkeypatch.setattr(relay, "_collect_sets", None)
    monkeypatch.setattr(relay, "_session_analytics_sets", "minimal")
    monkeypatch.setattr(relay, "_session_analytics_delivery", "stream")
    events = RelayEvents(otlp.settings(collector.url, {}), port=1, version="v",
                         ids=itertools.count(1),
                         counters=relay._subscription_counters,
                         members=relay._report_members, interval=0, **kw)
    events.exporter._flush_s = 0.05
    events.exporter.start()
    reports = (ClientReports(events, mode=mode, ask=relay._request_reports)
               if collect else None)
    monkeypatch.setattr(relay, "_events", events)
    monkeypatch.setattr(relay, "_client_reports", reports)
    port = free_udp_port()
    server = relay._build_server("127.0.0.1", port, CERT, KEY,
                                 use_quic=use_quic, draft=[16, 18, 22])
    handle = await server.serve()

    @contextlib.asynccontextmanager
    async def connect(analytics=False, draft=22):
        client = MOQTClient("127.0.0.1", port, path="/", use_quic=use_quic,
                            verify_tls=False, supported_drafts=draft)
        if analytics:
            client.session_analytics = (
                analytics if isinstance(analytics, SessionAnalytics)
                else SessionAnalytics())
        async with client.connect() as s:
            await s.client_session_init()
            yield s
    connect.server = server
    try:
        yield reports, connect
    finally:
        await server.close_sessions(timeout=1.0)
        handle.close()
        await asyncio.to_thread(events.exporter.close, 5)


def _client_reports(c):
    """(attributes, body) of each client report record."""
    return [(r["attributes"], r["body"]["stringValue"]) for r in c.records()
            if r["scope"] == REPORT_SCOPE
            and r["attributes"].get("report.relay") is False]


def _asked(c):
    """The relay's SUBSCRIBE events for clients' `.session/analytics`:
    none are written."""
    return [a for e, a in c.events("SUBSCRIBE")
            if a["dir"] == "tx" and a["namespace"] == ".2esession"
            and a["track"] == "analytics"]


def _spy(monkeypatch):
    """(session ids asked, (session id, why) of collections ended)."""
    asked, ended = [], []
    attach, end = ClientReports.attach, ClientReports._ended

    def spied_attach(self, session, session_id, session_uid):
        ok = attach(self, session, session_id, session_uid)
        if ok:
            asked.append(session_id)
        return ok

    def spied_end(self, session, c, why):
        ended.append((c.session_id, why))
        return end(self, session, c, why)
    monkeypatch.setattr(ClientReports, "attach", spied_attach)
    monkeypatch.setattr(ClientReports, "_ended", spied_end)
    return asked, ended


def _uids(reports):
    return sorted(s.session_uid for s in reports.sessions)


def _end(connect, client):
    """The relay's end of `client`'s session."""
    return next(s for s in connect.server._live
                if s.session_uid == client.session_uid)


@contextlib.contextmanager
def _debug():
    level = get_log_level()
    set_log_level(logging.DEBUG)
    try:
        yield
    finally:
        set_log_level(logging.INFO if level is None else level)


@requires_certs
@pytest.mark.parametrize("use_quic, draft, uid", [
    (True, 18, False), (True, 22, False), (False, 22, False),
    (True, 22, True), (False, 22, True)],
    ids=["quic-18", "quic-22", "wt-22", "quic-22-uid", "wt-22-uid"])
async def test_reports_reach_the_collector_once_each(use_quic, draft, uid,
                                                     monkeypatch):
    """Two clients: one serves its reports, each sent on once, as received;
    the other refuses and goes on to receive media."""
    served = _serving(monkeypatch)
    asked, ended = _spy(monkeypatch)
    with Collector() as c:
        async with _relay(c, monkeypatch, use_quic, session_uid=uid) as (
                reports, connect):
            async with connect(True, draft) as a, connect(False, draft) as b:
                await _Prod(a, _NS, "video").publish()
                await until_published(_NS, ["video"])
                await _until(lambda: len(_client_reports(c)) >= REPORTS
                             and len(asked) == 2 and ended)
                assert _uids(reports) == [a.session_uid]
                got = []
                await SubscribedTrack(
                    b, _NS, "video", on_object=lambda *x: got.append(x)
                ).subscribe(timeout=5.0)
                await _until(lambda: len(got) >= 5)
                await asyncio.sleep(0.2)
        records = _client_reports(c)
        # A refusal is no error event, and no ask is reported.
        assert not _asked(c)
        assert not [a for _, a in c.events("SUBSCRIBE")
                    if a["status"] == "error"]
    bodies = [body.decode() for body in served[a]]
    cddl.check_reports(map(json.loads, bodies), cddl.API)
    assert len(bodies) == REPORTS and not served[b]
    assert collections.Counter(body for _, body in records) == \
        collections.Counter(bodies)
    for attributes, _ in records:
        want = {"report.relay": False, "relay.session.id": 1}
        if uid:
            want["session_uid"] = f"{a.session_uid:016x}"
        assert attributes == want
    assert sorted(asked) == [1, 2]
    (who, why), = ended
    assert who == 2 and "code=16" in why


@requires_certs
async def test_a_record_is_a_metric_report_event(monkeypatch):
    served = _serving(monkeypatch, count=1)
    with Collector() as c:
        async with _relay(c, monkeypatch) as (_, connect), \
                connect(True) as a:
            await _until(lambda: _client_reports(c))
        record, = [r for r in c.records() if r["scope"] == REPORT_SCOPE]
    assert record["eventName"] == "moq.metric_report"
    assert record["severityText"] == "INFO"
    assert record["body"]["stringValue"] == served[a][0].decode()
    assert "traceId" not in record


@requires_certs
async def test_a_draft_16_session_is_not_asked(monkeypatch):
    served = _serving(monkeypatch, count=1)
    asked, _ = _spy(monkeypatch)
    with Collector() as c:
        async with _relay(c, monkeypatch) as (reports, connect):
            async with connect(True, 16) as old, connect(True, 22) as new:
                await _until(lambda: _client_reports(c))
                await asyncio.sleep(0.1)
                assert _uids(reports) == [new.session_uid]
    assert asked == [2]
    assert not served[old] and len(served[new]) == 1


@requires_certs
async def test_off_asks_nobody(monkeypatch):
    served = _serving(monkeypatch)
    with Collector() as c:
        async with _relay(c, monkeypatch, collect=False) as (_, connect), \
                connect(True):
            await _until(lambda: c.events("SETUP"))
            await asyncio.sleep(0.3)
        assert not _asked(c) and not _client_reports(c)
    assert not served


@requires_certs
async def test_an_oversized_object_is_dropped_and_counted(monkeypatch,
                                                          caplog):
    served = _serving(monkeypatch, big={1, 3})
    # INFO whatever level an earlier test left.
    with Collector() as c, capture_log(caplog), _debug():
        async with _relay(c, monkeypatch) as (reports, connect), \
                connect(True) as a:
            await _until(lambda: reports.dropped == 2
                         and len(_client_reports(c)) == REPORTS - 2)
            await asyncio.sleep(0.1)
        records = _client_reports(c)
    bodies = [body.decode() for body in served[a]]
    assert sorted(body for _, body in records) == sorted(
        bodies[i] for i in (0, 2, 4))
    dropped = [r for r in caplog.records
               if "session analytics object" in r.getMessage()]
    assert len(dropped) == 1 and dropped[0].levelno == logging.INFO
    assert "session 1:" in dropped[0].getMessage()


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_closing_sessions_leave_nothing(use_quic, monkeypatch, caplog):
    """Two collected sessions close, still serving; the refusal was the only
    end logged, once."""
    served = _serving(monkeypatch, count=1000)
    asked, ended = _spy(monkeypatch)
    with Collector() as c, capture_log(caplog), _debug():
        async with _relay(c, monkeypatch, use_quic) as (reports, connect):
            async with connect(True) as a, connect(True) as b, \
                    connect(False):
                await _until(lambda: len(served[a]) > 2
                             and len(served[b]) > 2 and len(asked) == 3
                             and ended)
                held = list(reports.sessions.values())
                assert len(held) == 2
            await _until(lambda: not reports.sessions)
    assert all(h.task.done() for h in held)
    ended = [r.getMessage() for r in caplog.records
             if "session analytics ended" in r.getMessage()]
    assert len(ended) == 1 and ended[0].startswith("RELAY: session 3:")


@requires_certs
async def test_publish_done_ends_the_collection(monkeypatch, caplog):
    """Quietly, with one DEBUG line; the session goes on."""
    served = _serving(monkeypatch, count=1000)
    with Collector() as c, capture_log(caplog), _debug():
        async with _relay(c, monkeypatch) as (reports, connect), \
                connect(True) as a:
            await _until(lambda: len(served[a]) > 1)
            a._analytics_track.end()
            await _until(lambda: not reports.sessions)
            await _Prod(a, _NS, "video").publish()
            await until_published(_NS, ["video"])
    ended = [r for r in caplog.records
             if "session analytics ended" in r.getMessage()]
    assert len(ended) == 1 and ended[0].levelno == logging.DEBUG
    assert "PUBLISH_DONE" in ended[0].getMessage()


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_clients_request_changes_its_reports_only(use_quic,
                                                          monkeypatch):
    """With --session-analytics too: of two clients serving their reports,
    one asks for the transport set every 3 s, and only its session's
    reports from the relay follow. The relay's reports ask for the
    clients' every 2 s from its collection SUBSCRIBE_OK on, and not on a
    session that refused it."""
    served = _serving(monkeypatch, count=10**6)
    accepted = {}
    request_reports = relay._request_reports

    def spied(session):
        accepted[session] = int(time.time() * 1000)
        request_reports(session)
    monkeypatch.setattr(relay, "_request_reports", spied)
    asked = {"metricSets": ["session", "transport"], "reportInterval": 3000}
    with Collector() as c:
        async with _relay(c, monkeypatch, use_quic, serve=True) as (
                reports, connect):
            async with connect(True) as a, connect(True) as b, \
                    connect(False) as refusing:
                a.report_request = asked
                viewers = {s: await _Viewer(s).follow()
                           for s in (a, b, refusing)}
                ends = {s: _end(connect, s) for s in (a, b, refusing)}
                await _until(lambda: ends[a].peer_report_request == asked
                             and len(accepted) == 2)
                await asyncio.gather(*(v.next(3, 0.05)
                                       for v in viewers.values()))
                tracks = {s: e._analytics_track for s, e in ends.items()}
                assert tracks[a].interval == 3.0
                assert tracks[b].interval == tracks[refusing].interval == 2.0
                assert ends[b].peer_report_request is None
                assert ends[refusing].peer_report_request is None
        records = _client_reports(c)
    newest = {s: check_report(v.reports[-1]) for s, v in viewers.items()}
    assert [s["type"] for s in viewers[a].reports[-1]["sets"]] == [
        "session", "transport"]
    for s in (b, refusing):
        assert [x["type"] for x in viewers[s].reports[-1]["sets"]] == [
            "session"]
    assert newest[a]["transport"][0]["bytesSent"] > 0
    # The clients' bodies reach the collector as served.
    assert records and {body for _, body in records} <= {
        body.decode() for s in (a, b) for body in served[s]}
    first = next(i for i, body in enumerate(served[a])
                 if b'"reportRequest"' in body)
    assert all(b'"reportRequest"' in body for body in served[a][first:])
    assert not any(b'"reportRequest"' in body for body in served[b])
    # Only the server end reports as a relay.
    assert "relay" not in json.loads(served[a][-1])["reporter"]
    assert viewers[a].reports[-1]["reporter"]["relay"] is True
    # The relay's own request, only after its SUBSCRIBE was accepted.
    assert set(accepted) == {ends[a], ends[b]}
    for s in (a, b):
        at = accepted[ends[s]]
        for r in viewers[s].reports:
            if "reportRequest" in r:
                assert r["reportRequest"] == _asking(2000)
                assert r["generatedAt"] >= at
            else:
                assert r["generatedAt"] <= at
        assert "reportRequest" in viewers[s].reports[-1]
    assert ends[refusing].report_request is None
    assert not any("reportRequest" in r for r in viewers[refusing].reports)


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_level_3_pauses_collection_until_it_falls(use_quic,
                                                        monkeypatch):
    """With --session-analytics too: at level 3 the relay's REQUEST_UPDATE
    forward=0 stops a serving client, and one that connects meanwhile
    subscribes paused; from level 1 the relay asks for reports 4x apart.
    Back at level 0 both send again."""
    served = _serving(monkeypatch, count=10**6)
    monkeypatch.setattr(relay, "_analytics_level", 0)
    monkeypatch.setattr(relay, "_analytics_serves", [])
    with Collector() as c:
        async with _relay(c, monkeypatch, use_quic, serve=True) as (
                reports, connect):
            async with connect(True) as a:
                end_a = _end(connect, a)
                await _until(lambda: len(served[a]) > 2
                             and end_a.report_request is not None)
                assert end_a.report_request == _asking(2000)
                relay._set_analytics_level(3)
                assert end_a.report_request == _asking(8000)
                await _until(lambda: not a._analytics_track.ticking)
                sent = len(served[a])
                async with connect(True) as b:
                    end_b = _end(connect, b)
                    await _until(lambda: end_b in reports.sessions
                                 and reports.sessions[end_b].forward == 0
                                 and end_b.report_request is not None)
                    assert end_b.report_request == _asking(8000)
                    # Ten report intervals.
                    await asyncio.sleep(0.5)
                    assert len(served[a]) == sent and not served[b]
                    relay._set_analytics_level(0)
                    assert end_a.report_request == end_b.report_request == \
                        _asking(2000)
                    await _until(lambda: len(served[a]) > sent + 2
                                 and len(served[b]) > 2)
                    assert {col.forward for col in
                            reports.sessions.values()} == {1}
                    await _until(lambda: {at["relay.session.id"] for at, _
                                          in _client_reports(c)} == {1, 2})


def _with_request(value):
    def edit(index, body):
        extra = value(index)
        return body if extra is None else body[:-1] + extra + b"}"
    return edit


@requires_certs
async def test_a_bad_request_is_counted_and_collection_goes_on(monkeypatch,
                                                               caplog):
    """A request that is not JSON, or not a map, is ignored and counted,
    with one DEBUG line; every report is still sent on as received."""
    requests = {1: b',"reportRequest":{"metricSets":}',
                2: b',"reportRequest" : [1]',
                3: b',"reportRequest":{"metricSets":["transport"]}'}
    served = _serving(monkeypatch, edit=_with_request(requests.get))
    with Collector() as c, capture_log(caplog), _debug():
        async with _relay(c, monkeypatch) as (reports, connect), \
                connect(True) as a:
            await _until(lambda: len(_client_reports(c)) == REPORTS)
            end = _end(connect, a)
            assert reports.bad_requests == 2
            assert reports.sessions[end].bad_requests == 2
            # A report without one keeps the request.
            assert end.peer_report_request == {"metricSets": ["transport"]}
        records = _client_reports(c)
    assert sorted(body for _, body in records) == sorted(
        body.decode() for body in served[a])
    lines = [r for r in caplog.records
             if "reportRequest ignored" in r.getMessage()]
    assert len(lines) == 1 and lines[0].levelno == logging.DEBUG
    assert lines[0].getMessage().startswith("RELAY: session 1:")


def test_the_scan_reads_only_the_request():
    class Sink:
        got = []

        def client_report(self, body, session_id, session_uid):
            self.got.append(body)
    reports = ClientReports(Sink())
    session = object.__new__(_MOQTSessionMixin)
    c = _Collection(7)
    on_object = reports._on_object(session, c, None)
    asked = {"metricSets": ["transport"], "reportInterval": 3000}
    for body, want, bad in (
            (b'{"version":"1","sets":[]}', None, 0),
            (b'{"version":"1","reportRequest" :\n {"metricSets":'
             b'["transport"],"reportInterval":3000},"sets":[]}', asked, 0),
            # No request keeps the last.
            (memoryview(b'{"sets":[]}'), asked, 0),
            # Not a key.
            (b'{"sets":[],"note":"reportRequest"}', asked, 0),
            (b'{"reportRequest":[1],"sets":[]}', asked, 1),
            (b'{"sets":[],"reportRequest":{"a":', asked, 2),
            (b'{"reportRequest":{},"sets":[]}', None, 2)):
        on_object(SimpleNamespace(payload=body))
        assert session.peer_report_request == want, body
        assert reports.bad_requests == c.bad_requests == bad
        assert Sink.got[-1] == bytes(body)
        assert Sink.got[-1].__class__ is bytes


@pytest.mark.parametrize("body, want", [
    (b'{"version":"draft-00","reporter":{"id":"c-1"},"sets":[]}', "c-1"),
    (b'{"reporter" :\n {"relay":false, "id": "c-2"}}', "c-2"),
    (b'{"sets":[]}', None),
    (b'{"note":"reporter"}', None),
    (b'{"reporter":{"id":7}}', None),
    (b'{"reporter":{"id":""}}', None),
    (b'{"reporter":"c-3"}', None),
    (b'{"reporter":{"id":"c-4"', None),
    (b'{"reporter":{"id":"' + b"x" * (MAX_REPORTER_ID + 1) + b'"}}', None)])
def test_the_reporter_id_is_read_without_the_rest(body, want):
    assert reporter_id(body) == want


def test_the_first_reporter_id_of_a_session_is_kept():
    """Read until one is found, then kept; None without a collection."""
    class Sink:
        def client_report(self, body, session_id, session_uid):
            pass
    reports = ClientReports(Sink())
    session = object.__new__(_MOQTSessionMixin)
    c = reports.sessions[session] = _Collection(7)
    on_object = reports._on_object(session, c, None)
    on_object(SimpleNamespace(payload=b'{"sets":[]}'))
    assert reports.reporter_id(session) is None
    for rid in ("first", "second"):
        on_object(SimpleNamespace(
            payload=b'{"reporter":{"id":"%s"},"sets":[]}' % rid.encode()))
    assert reports.reporter_id(session) == "first"
    assert reports.reporter_id(object()) is None


def test_flag_and_config(tmp_path):
    """Alone, or true in the file, it means publish."""
    def mode(*argv):
        return relay.parse_args(list(argv)).collect_session_analytics
    assert mode() is None
    assert mode("--collect-session-analytics") == "publish"
    for given in ("publish", "subscribe", "publish-then-subscribe"):
        assert mode("--collect-session-analytics", given) == given
    assert mode("--collect-session-analytics", "--otlp") == "publish"
    with pytest.raises(SystemExit):
        mode("--collect-session-analytics", "pull")
    path = tmp_path / "relay.toml"
    for value, want in (("true", "publish"), ("false", None),
                        ('"subscribe"', "subscribe"),
                        ('"publish-then-subscribe"',
                         "publish-then-subscribe")):
        path.write_text(f"collect-session-analytics = {value}\n")
        assert mode("--config", str(path)) == want
    path.write_text("collect-session-analytics = true\n")
    assert mode("--config", str(path), "--collect-session-analytics",
                "subscribe") == "subscribe"
    for value in ('"pull"', "2"):
        path.write_text(f"collect-session-analytics = {value}\n")
        with pytest.raises(SystemExit):
            mode("--config", str(path))


def test_sets_flag_and_config(tmp_path):
    def sets(*argv):
        return relay.parse_args(list(argv)).collect_session_analytics_sets
    assert sets() is None
    assert sets("--collect-session-analytics-sets",
                "session, environment") == ("session", "environment")
    path = tmp_path / "relay.toml"
    path.write_text('collect-session-analytics-sets = "transport,playback"\n')
    assert sets("--config", str(path)) == ("transport", "playback")
    for bad in ("session,qoe", ","):
        with pytest.raises(SystemExit):
            sets("--collect-session-analytics-sets", bad)


def test_the_request_asks_for_every_client_set(monkeypatch):
    monkeypatch.setattr(relay, "_session_analytics_interval_s", 3.0)
    monkeypatch.setattr(relay, "_analytics_level", 0)
    monkeypatch.setattr(relay, "_collect_sets", None)
    assert relay._report_request() == {
        "metricSets": ["session", "requests", "transport", "outbound-track",
                       "inbound-track", "subscription", "media-source",
                       "inbound-media", "playback", "environment"],
        "reportInterval": 3000}
    monkeypatch.setattr(relay, "_collect_sets", ("session", "environment"))
    monkeypatch.setattr(relay, "_analytics_level", 1)
    assert relay._report_request() == {
        "metricSets": ["session", "environment"], "reportInterval": 12000}


def test_refused_without_otlp():
    p = subprocess.run(
        [sys.executable, "-m", "aiomoqt.tools.moq_interop_relay",
         "--collect-session-analytics"],
        env=ENV, cwd=REPO, capture_output=True, text=True, timeout=60)
    assert p.returncode == 1
    assert "--collect-session-analytics needs --otlp" in p.stderr


@pytest.mark.parametrize("mode", ["publish", "publish-then-subscribe"])
def test_publish_refused_without_session_analytics(tmp_path, mode):
    p = subprocess.run(
        [sys.executable, "-m", "aiomoqt.tools.moq_interop_relay",
         "--records-file", str(tmp_path / "r.jsonl"),
         "--collect-session-analytics", mode],
        env=ENV, cwd=REPO, capture_output=True, text=True, timeout=60)
    assert p.returncode == 1
    assert f"{mode} needs --session-analytics" in p.stderr


async def test_attach_skips_what_is_not_a_client_session():
    class Sink:
        def client_report(self, body, session_id, session_uid):
            raise AssertionError

    class Dialled:
        _is_client = True

    class FabricLike:
        pass
    reports = ClientReports(Sink())
    for session in (Dialled(), FabricLike()):
        assert reports.attach(session, 1, None) is False
    assert not reports.sessions
    reports.detach(Dialled())


# -- publish mode --------------------------------------------------------

def _reserved_ok(monkeypatch):
    """Clients may PUBLISH in `.session`, as a browser player does."""
    monkeypatch.setattr(_MOQTSessionMixin, "_check_sendable_namespace",
                        lambda self, namespace: None)


class _OwnReports(PublishedTrack):
    """A client's own `.session/analytics`, PUBLISHed: a report every
    `gap` seconds while the relay forwards, each a group of its own."""

    def __init__(self, session, gap=0.15):
        super().__init__(session, ".session", "analytics")
        self.gap = gap
        self.sent = []

    async def produce(self, out):
        for g in itertools.count():
            if self.forward:
                body = json.dumps({
                    "version": "draft-00", "reporter": {"id": "c"},
                    "generatedAt": int(time.time() * 1000), "sequence": g,
                    "sets": []}).encode()
                self.sent.append(body)
                await out.write(g, 0, body, group_start=True)
            await asyncio.sleep(self.gap)

    async def start(self):
        await self.publish()
        await self.answered(self.session)
        return self


def _requests_seen(viewer):
    return [r["reportRequest"] for r in viewer.reports
            if "reportRequest" in r]


def _publishing(connect, reports, client):
    """The relay's collection of `client`'s session, which a PUBLISH holds."""
    end = _end(connect, client)
    col = reports.sessions[end]
    return col if col.published is not None else None


def _own(interval=0.25):
    """What a client serving its reports every `interval` s sets."""
    return SessionAnalytics(interval=interval)


def _check_own(body, own):
    """A client report: its reporter, and the sets the relay asked for that
    the client has."""
    report = json.loads(body)
    check_shape(report)
    assert report["reporter"] == {"id": own.reporter_id}
    types = [s["type"] for s in report["sets"]]
    assert types[:2] == ["session", "transport"]
    # Its SUBSCRIBE to the relay's reports at least.
    assert types[2:] and set(types[2:]) == {"requests"}, types


@requires_certs
@pytest.mark.parametrize("use_quic, draft", [
    (True, 18), (True, 22), (False, 22)],
    ids=["quic-18", "quic-22", "wt-22"])
async def test_publish_mode_takes_the_clients_publish(use_quic, draft,
                                                      monkeypatch):
    """Two clients follow the relay's reports, which ask each for every
    client set, with no connectionURI, from the first. The one serving its
    own reports PUBLISHes them, beside a media track, and only its reports
    reach the collector, outside the relay's track tables; the other gets
    the media. The relay sends no SUBSCRIBE."""
    asked, ended = _spy(monkeypatch)
    own = _own()
    with Collector() as c:
        async with _relay(c, monkeypatch, use_quic, serve=True,
                          mode=PUBLISH, interval=0.2) as (reports, connect):
            async with connect(own, draft) as a, connect(False, draft) as b:
                viewers = [await _Viewer(s).follow() for s in (a, b)]
                await _Prod(a, _NS, "video").publish()
                await until_published(_NS, ["video"])
                got = []
                await SubscribedTrack(
                    b, _NS, "video", on_object=lambda *x: got.append(x)
                ).subscribe(timeout=5.0)
                await _until(lambda: len(_client_reports(c)) >= 3
                             and len(got) >= 5)
                col = _publishing(connect, reports, a)
                assert col.published == a._analytics_offer.request_id
                assert _publishing(connect, reports, b) is None
                assert b._analytics_offer is None
                assert _end(connect, b)._analytics_publish is None
                assert a._analytics_track is None
                assert all(col.task is None and col.request_id is None
                           for col in reports.sessions.values())
                assert [name for _, name in relay._tracks] == [b"video"]
                assert a.peer_report_request == _asking(200)
                assert reports.reporter_id(_end(connect, a)) == \
                    own.reporter_id
                assert reports.reporter_id(_end(connect, b)) is None
                # The relay's view does not echo the client's own id.
                await viewers[0].next(2, 0.2)
                assert not any("peerReporterId" in r["sets"][0]
                               for v in viewers for r in v.reports)
                # Only the offer's own PUBLISH passes the reserved names.
                with pytest.raises(ValueError):
                    a.publish(".session", "analytics")
        records = _client_reports(c)
    for v in viewers:
        assert set(map(json.dumps, _requests_seen(v))) == {
            json.dumps(_asking(200))}
        assert all("reportRequest" in r for r in v.reports)
    for _, body in records:
        _check_own(body, own)
    assert {at["relay.session.id"] for at, _ in records} == {1}
    assert sorted(asked) == [1, 2] and not ended


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_sessions_sharing_one_setting_are_one_reporter(use_quic,
                                                             monkeypatch):
    """Two client sessions with one SessionAnalytics: one reporter id, each
    session's sets numbered apart, its session set complete with the setup
    time the session measured."""
    own = _own()
    with Collector() as c:
        async with _relay(c, monkeypatch, use_quic, serve=True,
                          mode=PUBLISH, interval=0.2) as (_, connect):
            async with connect(own) as a, connect(own) as b:
                for s in (a, b):
                    await _Viewer(s).follow()
                await _until(lambda: len({
                    at["relay.session.id"]
                    for at, _ in _client_reports(c)}) == 2)
        records = _client_reports(c)
    by_session = collections.defaultdict(set)
    for at, body in records:
        report = json.loads(body)
        assert report["reporter"] == {"id": own.reporter_id}
        sets = check_report(report, cddl.API)
        (session,) = sets["session"]
        by_session[at["relay.session.id"]].add(session["id"])
        n = session["id"].split(":")[1]
        assert sets["transport"][0]["id"] == f"transport:{n}"
        client = a if session["sessionUid"] == f"{a.session_uid:016x}" else b
        assert session["setupTime"] == client.setup_time > 0
        assert (session["role"], session["version"], session["binding"]) == (
            "client", "draft-22", "quic" if use_quic else "webtransport")
        assert client.analytics_number == int(n)
    assert sorted(map(sorted, by_session.values())) == [
        ["session:1"], ["session:2"]]


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_client_ends_its_reports_before_it_closes(use_quic,
                                                          monkeypatch):
    """Two clients: end_analytics() on one sends its final report, every
    set ended and the session closed with the close's code, and nothing
    after it; the other reports on until its connect() block ends. Both
    sessions' sets carry the relay's reporter id and the session UID."""
    own = _own()
    with Collector() as c:
        async with _relay(c, monkeypatch, use_quic, serve=True,
                          mode=PUBLISH, interval=0.2) as (_, connect):
            async with connect(own) as a, connect(own) as b:
                for s in (a, b):
                    await _Viewer(s).follow()

                def bodies():
                    return [json.loads(body) for _, body in _client_reports(c)]
                await _until(lambda: len({
                    r["sets"][0]["id"] for r in bodies()}) == 2)
                assert await a.end_analytics(0, "bye")
                await a.wait_delivered()
                await _until(lambda: any(
                    r["sets"][0].get("ended") for r in bodies()))
                count = len(bodies())
                await _until(lambda: len(bodies()) >= count + 2)
                relay_id = connect.server.session_analytics.reporter_id
                uids = {f"{s.session_uid:016x}": s for s in (a, b)}
        reports = [json.loads(body) for _, body in _client_reports(c)]
    by_session = collections.defaultdict(list)
    for r in reports:
        own_set = check_report(r, cddl.API)["session"][0]
        assert own_set["peerReporterId"] == relay_id
        by_session[uids[own_set["sessionUid"]]].append(r)
    *before, final = by_session[a]
    assert before and not any(s.get("ended") for r in before
                              for s in r["sets"])
    assert all(s["ended"] for s in final["sets"]), final
    own_set = final["sets"][0]
    assert (own_set["state"], own_set["errorCode"], own_set["reason"]) == (
        "closed", 0, "bye")
    assert {s["type"] for s in final["sets"]} >= {"session", "transport",
                                                  "requests"}
    # The other's reports went on, its final one at its own close.
    *going, last = by_session[b]
    assert len(going) >= 2 and not any(
        s.get("ended") for r in going for s in r["sets"])
    assert last["sets"][0]["ended"] and "reason" not in last["sets"][0]
    assert a._analytics_ended


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_connect_block_left_normally_ends_the_reports(use_quic,
                                                               monkeypatch):
    """Two clients: one whose connect() block exits normally sends its
    final report without being asked; one left by an exception sends
    none."""
    own = _own()
    with Collector() as c:
        async with _relay(c, monkeypatch, use_quic, serve=True,
                          mode=PUBLISH, interval=0.2) as (_, connect):

            def sessions():
                return {json.loads(body)["sets"][0]["sessionUid"]
                        for _, body in _client_reports(c)}
            uids = {}
            async with connect(own) as a:
                await _Viewer(a).follow()
                uids["a"] = f"{a.session_uid:016x}"
                await _until(lambda: uids["a"] in sessions())
            with pytest.raises(RuntimeError):
                async with connect(own) as b:
                    await _Viewer(b).follow()
                    uids["b"] = f"{b.session_uid:016x}"
                    await _until(lambda: uids["b"] in sessions())
                    raise RuntimeError("left")
            await asyncio.sleep(0.5)
        reports = [json.loads(body) for _, body in _client_reports(c)]
    by_uid = collections.defaultdict(list)
    for r in reports:
        by_uid[r["sets"][0]["sessionUid"]].append(r)
    *before, final = by_uid[uids["a"]]
    assert all(s["ended"] for s in final["sets"]), final
    assert (final["sets"][0]["state"], final["sets"][0]["errorCode"]) == (
        "closed", 0)
    assert "reason" not in final["sets"][0]
    assert not any(s.get("ended") for r in by_uid[uids["b"]]
                   for s in r["sets"])


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_final_report_that_cannot_go_does_not_hold_the_exit(
        use_quic, monkeypatch, caplog):
    """A final report the session never takes: the connect() block still
    exits within FINAL_REPORT_S and some, with one DEBUG line."""
    write = AnalyticsTrack._write_report

    async def stalled(self, out, payload):
        if self._final is not None:
            await asyncio.sleep(3600)
        await write(self, out, payload)
    with Collector() as c, capture_log(caplog), _debug():
        async with _relay(c, monkeypatch, use_quic, serve=True,
                          mode=PUBLISH, interval=0.2) as (_, connect):
            async with connect(_own()) as a:
                await _Viewer(a).follow()
                await _until(lambda: _client_reports(c))
                monkeypatch.setattr(AnalyticsTrack, "_write_report", stalled)
                t0 = time.monotonic()
            took = time.monotonic() - t0
    assert client_mod.FINAL_REPORT_S <= took < 1.5, took
    given_up = [r for r in caplog.records
                if "final session analytics report not sent" in r.getMessage()]
    assert len(given_up) == 1 and given_up[0].levelno == logging.DEBUG


def test_the_servers_reporter_id_and_session_uid_are_taken():
    """From the first of the server's reports that has them: its reporter
    id, and the session UID when SETUP gave none."""
    s = object.__new__(_MOQTSessionMixin)
    s._peer_report(b'{"reporter":{"id":"a/b"},"sets":[]}')
    assert s.peer_reporter_id is None and s.session_uid is None

    def body(rid, uid):
        return json.dumps({
            "version": "draft-00", "reporter": {"id": rid, "relay": True},
            "sets": [{"type": "session", "id": "session:4", "timestamp": 1,
                      "sessionUid": uid}]}).encode()
    s._peer_report(body("relay-h.0a1b2c3d", "00000000000000ff"))
    assert (s.peer_reporter_id, s.session_uid) == ("relay-h.0a1b2c3d", 0xff)
    s._peer_report(body("other", "00000000000000ee"))
    assert (s.peer_reporter_id, s.session_uid) == ("relay-h.0a1b2c3d", 0xff)
    given = object.__new__(_MOQTSessionMixin)
    given.session_uid = 7
    given._peer_report(body("relay", "00000000000000ff"))
    assert (given.peer_reporter_id, given.session_uid) == ("relay", 7)
    assert session_analytics.report_reporter_id(
        body("x" * 65, "0" * 16)) is None
    assert session_analytics.report_session_uid(b'{"sessionUid":"AB"}') \
        is None


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_subscribe_mode_takes_a_following_clients_reports_by_subscribe(
        use_quic, monkeypatch):
    """The relay's request comes once its SUBSCRIBE is accepted; the client
    applies it and does not PUBLISH."""
    own = _own()
    with Collector() as c:
        async with _relay(c, monkeypatch, use_quic, serve=True,
                          mode=SUBSCRIBE, interval=0.2) as (reports, connect), \
                connect(own) as a:
            viewer = await _Viewer(a).follow()
            await _until(lambda: len(_client_reports(c)) >= 3
                         and _requests_seen(viewer))
            col = reports.sessions[_end(connect, a)]
            assert col.subscribed and col.published is None
            assert a._analytics_offer is None and not a._analytics_refused
            assert a.peer_report_request == _asking(200)
        records = _client_reports(c)
    _check_own(records[-1][1], own)


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_refused_publish_is_not_offered_again(use_quic, monkeypatch):
    """A request with a connectionURI is not answered on the session; one
    without is, once: the relay, collecting nothing, refuses it."""
    offers = []
    offer = AnalyticsOffer.offer

    async def counted(self):
        offers.append(self)
        await offer(self)
    monkeypatch.setattr(AnalyticsOffer, "offer", counted)
    with Collector() as c:
        async with _relay(c, monkeypatch, use_quic, collect=False, serve=True,
                          interval=0.2) as (_, connect), \
                connect(_own()) as a:
            end = _end(connect, a)
            # Verified, without a collector: the request is not answered.
            monkeypatch.setattr(a, "_verified_server", lambda: True)
            end.report_request = {**_asking(200),
                                  "connectionURI": "moqt://elsewhere:4443",
                                  "namespace": ["analytics"],
                                  "trackName": "analytics"}
            viewer = await _Viewer(a).follow()
            await viewer.next(3, 0.2)
            assert not offers and a.peer_report_request is not None
            end.report_request = _asking(200)
            await _until(lambda: a._analytics_refused)
            await viewer.next(3, 0.2)
            assert len(offers) == 1 and a._analytics_offer is None
            assert end._analytics_publish is None


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_publish_then_subscribe_subscribes_to_a_client_that_only_serves(
        use_quic, monkeypatch):
    """Of two clients serving their reports, the one following the relay's
    PUBLISHes them; the relay SUBSCRIBEs to the other two report intervals
    after its request. Both reach the collector."""
    own_a, own_b = _own(), _own()
    with Collector() as c:
        async with _relay(c, monkeypatch, use_quic, serve=True,
                          mode=PUBLISH_THEN_SUBSCRIBE, interval=0.5) as (
                reports, connect):
            async with connect(own_a) as a:
                await _Viewer(a).follow()
                async with connect(own_b) as b:
                    await _until(lambda: {at["relay.session.id"] for at, _
                                          in _client_reports(c)} == {1, 2})
                    col_a = reports.sessions[_end(connect, a)]
                    col_b = reports.sessions[_end(connect, b)]
                    assert col_a.published is not None
                    assert col_a.task is None
                    assert col_b.subscribed and col_b.published is None
                    assert b._analytics_offer is None
        records = _client_reports(c)
    ids = {own_a.reporter_id: 1, own_b.reporter_id: 2}
    for at, body in records:
        assert ids[json.loads(body)["reporter"]["id"]] == \
            at["relay.session.id"]


@requires_certs
@pytest.mark.parametrize("draft, code", [
    (18, RequestErrorCode.DUPLICATE_SUBSCRIPTION),
    (22, RequestErrorCode.NOT_SUPPORTED)], ids=["d18", "d22"])
async def test_a_second_publish_and_other_reserved_names_are_refused(
        draft, code, monkeypatch):
    """The first PUBLISH holds the session's collection."""
    _reserved_ok(monkeypatch)
    with Collector() as c:
        async with _relay(c, monkeypatch, serve=True, mode=PUBLISH,
                          interval=0.2) as (reports, connect), \
                connect(False, draft) as a:
            await _OwnReports(a).start()
            with pytest.raises(MOQTRequestError) as e:
                await a.publish(".session", "analytics", wait_response=True)
            assert e.value.error_code == code
            for ns, name in ((".session", "other"),
                             (".session/x", "analytics"),
                             (".", "analytics")):
                with pytest.raises(MOQTRequestError) as e:
                    await a.publish(ns, name, wait_response=True)
                assert e.value.error_code == RequestErrorCode.DOES_NOT_EXIST
            await _until(lambda: len(_client_reports(c)) >= 2)
            col = _publishing(connect, reports, a)
            assert col.published == _end(connect, a)._analytics_publish
        assert not relay._tracks


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_publish_before_the_request_is_read_is_taken(use_quic,
                                                             monkeypatch):
    """A client that PUBLISHes before it has followed the relay's reports
    is taken at once, and the relay sends no SUBSCRIBE."""
    _reserved_ok(monkeypatch)
    with Collector() as c:
        async with _relay(c, monkeypatch, use_quic, serve=True, mode=PUBLISH,
                          interval=0.2) as (reports, connect), \
                connect(False) as a:
            await _OwnReports(a).start()
            await _until(lambda: len(_client_reports(c)) >= 2)
            col = _publishing(connect, reports, a)
            assert col.task is None and col.request_id is None
            assert _end(connect, a).report_request == _asking(200)


@requires_certs
async def test_a_publish_is_refused_when_not_collecting(monkeypatch):
    """Without --collect-session-analytics it is a reserved name."""
    _reserved_ok(monkeypatch)
    with Collector() as c:
        async with _relay(c, monkeypatch, collect=False, serve=True) as (
                _, connect), connect(False) as a:
            with pytest.raises(MOQTRequestError) as e:
                await a.publish(".session", "analytics", wait_response=True)
            assert e.value.error_code == RequestErrorCode.DOES_NOT_EXIST


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_reports_too_close_are_dropped_and_counted(use_quic,
                                                          monkeypatch,
                                                          caplog):
    """Asked for one every 200 ms, a client sending every 20 ms has a burst
    and then one each 100 ms taken; the others are counted, with one INFO
    line per session."""
    _reserved_ok(monkeypatch)
    with Collector() as c, capture_log(caplog), _debug():
        async with _relay(c, monkeypatch, use_quic, serve=True, mode=PUBLISH,
                          interval=0.2) as (reports, connect), \
                connect(False) as a:
            own = await _OwnReports(a, gap=0.02).start()
            await _until(lambda: len(own.sent) >= 40)
            col = _publishing(connect, reports, a)
            assert col.too_fast == reports.too_fast > 0
            sess = next(s for s, x in reports.sessions.items() if x is col)
            # The in-process relay lists no sessions; list this one.
            monkeypatch.setitem(relay._sessions, id(sess), {
                "session": sess, "since": 0.0, "id": 1, "addr": None,
                "ns": set()})
            rec = RelaySampler(relay).take().sessions[id(sess)]
            assert (rec.reports_too_fast, rec.reports_too_big,
                    rec.reports_paused) == (col.too_fast, 0, 0)
        records = _client_reports(c)
    assert 1 <= len(records) <= len(own.sent) - reports.too_fast
    lines = [r for r in caplog.records
             if "one each half the interval" in r.getMessage()]
    assert len(lines) == 1 and lines[0].levelno == logging.INFO


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_level_3_pauses_a_published_track_until_it_falls(use_quic,
                                                               monkeypatch):
    """REQUEST_UPDATE forward=0 stops the client's PUBLISH, and a PUBLISH
    taken meanwhile is answered paused; back at level 0 both send."""
    _reserved_ok(monkeypatch)
    monkeypatch.setattr(relay, "_analytics_level", 0)
    monkeypatch.setattr(relay, "_analytics_serves", [])
    with Collector() as c:
        async with _relay(c, monkeypatch, use_quic, serve=True, mode=PUBLISH,
                          interval=0.2) as (reports, connect):
            async with connect(_own()) as a:
                await _Viewer(a).follow()
                await _until(lambda: a._analytics_offer is not None
                             and a._analytics_offer.sent > 2)
                own_a = a._analytics_offer
                relay._set_analytics_level(3)
                assert _end(connect, a).report_request == _asking(800)
                await _until(lambda: not own_a.forward)
                sent = own_a.sent
                async with connect(False) as b:
                    # A client that PUBLISHes before reading a report.
                    own_b = await _OwnReports(b).start()
                    assert not own_b.forward
                    await asyncio.sleep(0.5)
                    assert own_a.sent == sent and not own_b.sent
                    relay._set_analytics_level(0)
                    await _until(lambda: own_a.sent > sent + 2
                                 and len(own_b.sent) > 2)
                    assert {col.forward for col in
                            reports.sessions.values()} == {1}
                    await _until(lambda: {at["relay.session.id"] for at, _
                                          in _client_reports(c)} == {1, 2})


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_drain_withdraws_the_request_and_the_client_ends(
        use_quic, monkeypatch):
    """The relay's next report asks `{}`, and the client ends its PUBLISH
    with PUBLISH_DONE; the reports before it are taken. The other
    session's request is withdrawn too."""
    with Collector() as c:
        async with _relay(c, monkeypatch, use_quic, serve=True, mode=PUBLISH,
                          interval=0.2) as (reports, connect), \
                connect(_own()) as a, connect(False) as b:
            viewer = await _Viewer(a).follow()
            await _until(lambda: len(_client_reports(c)) >= 2)
            drain = relay._Drain([connect.server], "", 30.0, "test")
            drain.start("test")
            try:
                end_a, end_b = _end(connect, a), _end(connect, b)
                assert end_a.report_request == end_b.report_request == {}
                await _until(lambda: end_a._analytics_publish is None)
                assert _requests_seen(viewer)[-1] == {}
                assert a._analytics_offer is None
                col = reports.sessions[end_a]
                assert col.published is None and col.stopped
            finally:
                drain.stop()
                connect.server.accept_sessions()
        records = _client_reports(c)
    assert len(records) >= 2


def _reports_of(c, own, start=0):
    """The collector's reports from the client serving `own`, from the
    `start`th client report on."""
    reports = (json.loads(body) for _, body in _client_reports(c)[start:])
    return [r for r in reports if r["reporter"]["id"] == own.reporter_id]


def _bare(report):
    """A report that only carries its request: no metric sets."""
    check_shape(report)
    return report["sets"] == [] and "reportRequest" in report


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_clients_own_request_keeps_its_publish(use_quic, monkeypatch):
    """The relay withdraws its request from two clients that PUBLISHed
    their reports. The one without a request of its own ends its PUBLISH;
    the other's goes on, in reports without metric sets that carry its
    request, which the relay still takes. Asked again, its reports carry
    the sets asked for; withdrawn again and its request cleared, its
    PUBLISH ends."""
    own_a, own_b = _own(), _own()
    mine, ours = {"metricSets": ["session"]}, {"metricSets": ["transport"]}
    with Collector() as c:
        async with _relay(c, monkeypatch, use_quic, serve=True, mode=PUBLISH,
                          interval=0.2) as (reports, connect), \
                connect(own_a) as a, connect(own_b) as b:
            a.report_request = mine
            for s in (a, b):
                await _Viewer(s).follow()
            end_a, end_b = _end(connect, a), _end(connect, b)
            await _until(lambda: end_a._analytics_publish is not None
                         and end_b._analytics_publish is not None
                         and end_a.peer_report_request == mine)
            offer = a._analytics_offer
            for end in (end_a, end_b):
                reports.stop(end)
            await _until(lambda: end_b._analytics_publish is None
                         and a.peer_report_request is None)
            assert b._analytics_offer is None
            mark = len(_client_reports(c))
            await _until(lambda: any(map(_bare, _reports_of(c, own_a, mark))))
            assert a._analytics_offer is offer
            assert reports.sessions[end_a].published == offer.request_id
            # The relay takes the request from reports without sets.
            a.report_request = ours
            await _until(lambda: end_a.peer_report_request == ours)
            end_a.report_request = _asking(200)
            await _until(lambda: a.peer_report_request == _asking(200))
            mark = len(_client_reports(c))
            await _until(lambda: len(_reports_of(c, own_a, mark)) >= 3)
            # The first may have been built before the request was read.
            for r in _reports_of(c, own_a, mark)[1:]:
                assert r["reportRequest"] == ours
                types = [s["type"] for s in r["sets"]]
                assert types[:2] == ["session", "transport"]
                assert types[2:] and set(types[2:]) == {"requests"}
            end_a.report_request = {}
            await _until(lambda: a.peer_report_request is None)
            assert a._analytics_offer is offer
            a.report_request = None
            assert a._analytics_offer is None
            await _until(lambda: end_a._analytics_publish is None)
            assert reports.sessions[end_a].published is None
        got = _reports_of(c, own_a)
    assert got and all(
        not r["sets"] or {s["type"] for s in r["sets"]} == {
            "session", "transport", "requests"} for r in got)


def _sequences(c, own):
    return [r["sequence"] for r in _reports_of(c, own)]


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_new_publish_goes_on_with_the_sequence(use_quic,
                                                      monkeypatch):
    """The relay withdraws its request, ending the client's PUBLISH, then
    asks again: the new PUBLISH's reports number on from the first's."""
    own = _own(0.2)
    with Collector() as c:
        async with _relay(c, monkeypatch, use_quic, serve=True, mode=PUBLISH,
                          interval=0.2) as (_, connect), \
                connect(own) as a:
            await _Viewer(a).follow()
            end = _end(connect, a)
            asked = end.report_request
            await _until(lambda: len(_sequences(c, own)) >= 2)
            end.report_request = {}
            await _until(lambda: a._analytics_offer is None
                         and end._analytics_publish is None)
            first = _sequences(c, own)
            end.report_request = asked
            await _until(lambda: len(_sequences(c, own)) >= len(first) + 2)
            seqs = _sequences(c, own)
    assert seqs == sorted(set(seqs)) and seqs[:len(first)] == first


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_subscribe_after_the_publish_goes_on_with_the_sequence(
        use_quic, monkeypatch):
    """The client's PUBLISH ends at the relay's `{}`, then the relay
    SUBSCRIBEs to the track: those reports number on from the
    PUBLISHed ones."""
    own = _own(0.2)
    got = []

    def on_object(msg, *_):
        if msg.payload:
            got.append(json.loads(bytes(msg.payload))["sequence"])
    with Collector() as c:
        async with _relay(c, monkeypatch, use_quic, serve=True, mode=PUBLISH,
                          interval=0.2) as (_, connect), \
                connect(own) as a:
            await _Viewer(a).follow()
            end = _end(connect, a)
            await _until(lambda: len(_sequences(c, own)) >= 2)
            end.report_request = {}
            await _until(lambda: a._analytics_offer is None
                         and end._analytics_publish is None)
            published = _sequences(c, own)
            await end.subscribe(*session_analytics.ANALYTICS_NAME,
                                wait_response=True, on_object=on_object)
            await _until(lambda: len(got) >= 2)
    assert got == sorted(set(got)) and got[0] > published[-1]


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_client_goaway_drains_the_session_at_both_ends(use_quic,
                                                              monkeypatch):
    """A client sends GOAWAY: its own session set and the relay's about
    the session are `draining` from then on."""
    own = _own(0.2)
    with Collector() as c:
        async with _relay(c, monkeypatch, use_quic, serve=True, mode=PUBLISH,
                          interval=0.2) as (_, connect), \
                connect(own) as a:
            viewer = await _Viewer(a).follow()
            await _until(lambda: _reports_of(c, own) and viewer.reports)
            assert {_reports_of(c, own)[-1]["sets"][0]["state"],
                    viewer.reports[-1]["sets"][0]["state"]} == {
                "established"}
            a.goaway()
            await _until(lambda: viewer.reports[-1]["sets"][0]["state"]
                         == "draining")
            await _until(lambda: _reports_of(c, own)[-1]["sets"][0]["state"]
                         == "draining")


# -- ClientReports alone ---------------------------------------------------

class _Sink:
    def __init__(self):
        self.got = []

    def client_report(self, body, session_id, session_uid):
        self.got.append((body, session_id, session_uid))


class _Session:
    """What ClientReports uses of a relay's client session; its SUBSCRIBE
    is answered with `reply`."""
    _is_client = False

    def __init__(self):
        loop = asyncio.get_running_loop()
        self._profile = profile_for(22)
        self._moqt_session_closed = loop.create_future()
        self.reply = loop.create_future()
        self.report_request = None
        self.peer_report_request = None
        self.unsubscribed, self.updates = [], []

    async def subscribe(self, ns, name, *, on_sent, **kw):
        on_sent(7)
        return await self.reply

    def unsubscribe(self, request_id):
        self.unsubscribed.append(request_id)

    def request_update(self, request_id, forward):
        self.updates.append((request_id, forward))

    set_peer_report_request = _MOQTSessionMixin.set_peer_report_request


def _report(n=0):
    return SimpleNamespace(payload=b'{"sequence":%d,"sets":[]}' % n)


async def test_publish_mode_asks_at_attach_and_takes_one_publish():
    asked, sink = [], _Sink()
    reports = ClientReports(sink, mode=PUBLISH, ask=asked.append)
    s = _Session()
    assert reports.attach(s, 3, 0xAB) and asked == [s]
    col = reports.sessions[s]
    assert col.task is None and col.request_id is None
    on_object, forward = reports.published(s, SimpleNamespace(request_id=5))
    assert forward == 1 and col.published == 5 and asked == [s, s]
    on_object(_report())
    assert sink.got == [(_report().payload, 3, 0xAB)]
    # Pause and resume on the PUBLISH's request.
    reports.set_forward(0)
    reports.set_forward(1)
    assert s.updates == [(5, 0), (5, 1)]
    # Ended, then taken again; detaching sends nothing.
    reports.unpublished(s, 5, "PUBLISH_DONE 0")
    assert col.published is None and reports.sessions[s] is col
    assert reports.published(s, SimpleNamespace(request_id=9)) is not None
    reports.detach(s)
    assert not s.unsubscribed and not reports.sessions


def _publish_at(now, interval_ms=2000):
    sink = _Sink()
    reports = ClientReports(sink, mode=PUBLISH, clock=lambda: now[0])
    s = _Session()
    s.report_request = {"metricSets": ["session"],
                        "reportInterval": interval_ms}
    reports.attach(s, 1, None)
    on_object, _ = reports.published(s, SimpleNamespace(request_id=1))
    return sink, reports, s, on_object


async def test_reports_past_a_burst_are_dropped():
    """Asked for one each 2 s: REPORT_BURST come back to back, then one
    each second."""
    now = [0.0]
    sink, reports, s, on_object = _publish_at(now)
    for n in range(REPORT_BURST + 1):
        on_object(_report(n))
    assert [b for b, _, _ in sink.got] == [_report(n).payload
                                           for n in range(REPORT_BURST)]
    assert reports.too_fast == reports.sessions[s].too_fast == 1
    for n, at in ((10, 0.5), (11, 1.0), (12, 1.5), (13, 2.0)):
        now[0] = at
        on_object(_report(n))
    assert [b for b, _, _ in sink.got][REPORT_BURST:] == [
        _report(11).payload, _report(13).payload]
    assert reports.too_fast == 3
    # Without an interval asked, half the default.
    s.report_request = {}
    now[0] = 2.0 + relay_client_reports.REPORT_INTERVAL_S / 2
    on_object(_report(14))
    assert sink.got[-1][0] == _report(14).payload and reports.too_fast == 3


async def test_a_final_report_just_after_a_periodic_one_is_taken():
    """A client's final sets 50 ms after its periodic report are kept."""
    now = [0.0]
    sink, reports, s, on_object = _publish_at(now)
    for n in range(4):
        now[0] = 2.0 * n
        on_object(_report(n))
    now[0] += 0.05
    on_object(_report(9))
    assert sink.got[-1][0] == _report(9).payload and reports.too_fast == 0


async def test_a_report_dropped_as_too_fast_still_has_its_request_taken():
    """A withdrawal, sent once, counts though its report is dropped."""
    now = [0.0]
    sink, reports, s, on_object = _publish_at(now)
    on_object(SimpleNamespace(payload=(
        b'{"sequence":0,"reportRequest":{"metricSets":["transport"]},'
        b'"sets":[]}')))
    assert s.peer_report_request == {"metricSets": ["transport"]}
    for n in range(1, REPORT_BURST):
        on_object(_report(n))
    on_object(SimpleNamespace(
        payload=b'{"sequence":9,"reportRequest":{},"sets":[]}'))
    assert reports.too_fast == 1 and len(sink.got) == REPORT_BURST
    assert s.peer_report_request is None


async def test_a_paused_publish_drops_what_the_client_sends():
    sink = _Sink()
    reports = ClientReports(sink, mode=PUBLISH)
    s = _Session()
    reports.attach(s, 1, None)
    reports.set_forward(0)
    on_object, forward = reports.published(s, SimpleNamespace(request_id=1))
    assert forward == 0 and reports.sessions[s].forward == 0
    on_object(_report())
    assert not sink.got and reports.paused == 1
    assert reports.drops(s) == (0, 0, 1)
    reports.set_forward(1)
    assert s.updates == [(1, 1)]
    on_object(_report())
    assert len(sink.got) == 1


async def test_drops_are_kept_for_each_session():
    """Too fast, too big and paused, per session; None without a
    collection."""
    now = [0.0]
    reports = ClientReports(_Sink(), max_bytes=64, mode=PUBLISH,
                            clock=lambda: now[0])
    a, b = _Session(), _Session()
    reports.attach(a, 1, None)
    reports.attach(b, 2, None)
    on_a, _ = reports.published(a, SimpleNamespace(request_id=1))
    on_b, _ = reports.published(b, SimpleNamespace(request_id=1))
    for n in range(REPORT_BURST + 2):
        on_a(_report(n))
    on_b(SimpleNamespace(payload=b"x" * 65))
    reports.set_forward(0)
    on_b(_report())
    assert reports.drops(a) == (2, 0, 0) and reports.drops(b) == (0, 1, 1)
    assert reports.drops(_Session()) == (None, None, None)
    reports.detach(a)
    assert reports.drops(a) == (None, None, None)
    assert reports.drops(b) == (0, 1, 1)


async def test_stop_withdraws_the_request_for_a_publish_only():
    reports = ClientReports(_Sink(), mode=PUBLISH)
    s = _Session()
    reports.attach(s, 1, None)
    s.report_request = _asking(2000)
    reports.stop(s)
    assert s.report_request == {} and reports.sessions[s].stopped
    assert reports.published(s, SimpleNamespace(request_id=1)) is None
    # Subscribe mode: a collection by SUBSCRIBE goes on.
    sub = ClientReports(_Sink(), mode=SUBSCRIBE)
    t = _Session()
    t.report_request = _asking(2000)
    sub.attach(t, 1, None)
    t.reply.set_result(None)
    await sub.sessions[t].task
    sub.stop(t)
    assert t.report_request == _asking(2000)
    assert not sub.sessions[t].stopped


@pytest.mark.parametrize("answer", ["accepted", "refused"])
async def test_a_publish_crossing_the_subscribe_holds_the_track(answer):
    """Subscribe mode: the client's PUBLISH arrives while the relay's
    SUBSCRIBE waits. The PUBLISH is taken; an accepted SUBSCRIBE is
    dropped, a refused one (the client's DUPLICATE_SUBSCRIPTION) ends
    nothing, and objects on the SUBSCRIBE are not handed on."""
    asked, sink = [], _Sink()
    reports = ClientReports(sink, mode=SUBSCRIBE, ask=asked.append)
    s = _Session()
    reports.attach(s, 1, None)
    col = reports.sessions[s]
    while col.request_id is None:
        await asyncio.sleep(0)
    assert not asked
    on_object, _ = reports.published(s, SimpleNamespace(request_id=3))
    assert asked == [s]
    subscribed = reports._on_object(s, col, None)
    if answer == "accepted":
        s.reply.set_result(None)
    else:
        s.reply.set_exception(MOQTRequestError(
            int(RequestErrorCode.DUPLICATE_SUBSCRIPTION), "duplicate"))
    await col.task
    assert s.unsubscribed == ([7] if answer == "accepted" else [])
    assert col.request_id is None and not col.subscribed
    assert reports.sessions[s] is col and col.published == 3
    subscribed(_report(1))
    on_object(_report(2))
    assert [b for b, _, _ in sink.got] == [_report(2).payload]
    # The PUBLISH ending ends a subscribe-mode collection.
    reports.unpublished(s, 3, "PUBLISH_DONE 0")
    assert s not in reports.sessions


async def test_a_publish_is_refused_once_the_subscribe_holds_the_track():
    reports = ClientReports(_Sink(), mode=SUBSCRIBE)
    s = _Session()
    reports.attach(s, 1, None)
    s.reply.set_result(None)
    await reports.sessions[s].task
    assert reports.sessions[s].subscribed
    assert reports.published(s, SimpleNamespace(request_id=3)) is None
    assert reports.published(_Session(), SimpleNamespace(
        request_id=3)) is None


async def test_publish_then_subscribe_falls_back_after_two_intervals():
    asked = []
    reports = ClientReports(_Sink(), mode=PUBLISH_THEN_SUBSCRIBE,
                            ask=asked.append)
    s = _Session()
    s.report_request = {"reportInterval": 50}
    reports.attach(s, 1, None)
    col = reports.sessions[s]
    assert asked == [s] and col.task is None and col.timer is not None
    await asyncio.sleep(0.05)
    assert col.task is None
    await _until(lambda: col.request_id == 7, timeout=1.0)
    s.reply.set_result(None)
    await col.task
    assert col.subscribed and col.timer is None
    # A later PUBLISH takes the track; the SUBSCRIBE gives way.
    on_object, _ = reports.published(s, SimpleNamespace(request_id=3))
    assert s.unsubscribed == [7] and not col.subscribed
    assert col.published == 3 and col.request_id is None
    # The PUBLISH ending leaves the collection for a later one.
    reports.unpublished(s, 3, "PUBLISH_DONE 0")
    assert reports.sessions[s] is col


async def test_a_publish_in_time_leaves_no_fallback():
    reports = ClientReports(_Sink(), mode=PUBLISH_THEN_SUBSCRIBE)
    s = _Session()
    s.report_request = {"reportInterval": 20}
    reports.attach(s, 1, None)
    assert reports.published(s, SimpleNamespace(request_id=3)) is not None
    await asyncio.sleep(0.1)
    col = reports.sessions[s]
    assert col.timer is None and col.task is None and col.request_id is None


async def test_a_refused_fallback_waits_for_a_publish():
    reports = ClientReports(_Sink(), mode=PUBLISH_THEN_SUBSCRIBE)
    s = _Session()
    s.report_request = {"reportInterval": 20}
    reports.attach(s, 1, None)
    col = reports.sessions[s]
    await _until(lambda: col.request_id == 7, timeout=1.0)
    s.reply.set_exception(MOQTRequestError(
        int(RequestErrorCode.DOES_NOT_EXIST), "reserved namespace .session"))
    await col.task
    assert reports.sessions[s] is col and col.request_id is None
    assert reports.published(s, SimpleNamespace(request_id=3)) is not None


def test_only_an_unsent_offer_passes_the_reserved_names():
    s = object.__new__(_MOQTSessionMixin)
    s._profile = profile_for(22)
    ns = (b".session",)
    with pytest.raises(ValueError):
        s._check_sendable_namespace(ns)
    assert not s._offers_analytics(ns, b"analytics")
    s._analytics_offer = SimpleNamespace(request_id=None)
    assert s._offers_analytics(ns, b"analytics")
    assert not s._offers_analytics(ns, b"other")
    assert not s._offers_analytics((*ns, b"x"), b"analytics")
    s._analytics_offer.request_id = 4
    assert not s._offers_analytics(ns, b"analytics")


class _Offer:
    """What the session uses of its AnalyticsOffer."""

    def __init__(self):
        self.ended = 0

    def end(self):
        self.ended += 1


def _asked_client(own=None):
    """A client session that PUBLISHed its reports at the server's request,
    its own request `own`."""
    s = object.__new__(_MOQTSessionMixin)
    s.report_request = own
    s.peer_report_request = _asking(2000)
    s._analytics_offer = _Offer()
    return s


_WITHDRAWN = b'{"reportRequest":{},"sets":[]}'
_ASKED = json.dumps({"reportRequest": _asking(2000), "sets": []}).encode()


def test_a_withdrawal_ends_the_offer_unless_it_carries_our_request(caplog):
    """`{}` ends the PUBLISH of a client without a request of its own, and
    keeps the other's until that request is cleared while the server's is
    withdrawn; one INFO line each change."""
    mine = {"metricSets": ["session"]}
    control_log.addHandler(caplog.handler)
    try:
        with _debug():
            plain = object.__new__(_MOQTSessionMixin)
            plain._peer_report(_WITHDRAWN)
            plain.report_request = None
            s = _asked_client()
            offer = s._analytics_offer
            s._peer_report(_WITHDRAWN)
            assert s._analytics_offer is None and offer.ended == 1
            s = _asked_client(mine)
            offer = s._analytics_offer
            for _ in range(3):
                s._peer_report(_WITHDRAWN)
            assert s._analytics_offer is offer and s.peer_report_request is None
            # `{}` of our own is a request carried.
            s.report_request = {}
            assert s._analytics_offer is offer
            s._peer_report(_ASKED)
            s._peer_report(_ASKED)
            assert s.peer_report_request == _asking(2000)
            # While the server asks, the PUBLISH is its.
            s.report_request = None
            assert s._analytics_offer is offer and not offer.ended
            s.report_request = mine
            s._peer_report(_WITHDRAWN)
            assert s._analytics_offer is offer and not offer.ended
            s.report_request = None
            assert s._analytics_offer is None and offer.ended == 1
    finally:
        control_log.removeHandler(caplog.handler)
    kept = "MOQT: session analytics request withdrawn, our PUBLISH carries " \
           "only our request"
    assert [r.getMessage() for r in caplog.records
            if r.levelno == logging.INFO] == [
        "MOQT: session analytics request withdrawn, ending our PUBLISH",
        kept, "MOQT: session analytics asked for again, our PUBLISH carries "
        "them", kept,
        "MOQT: our session analytics request cleared, ending our PUBLISH"]
