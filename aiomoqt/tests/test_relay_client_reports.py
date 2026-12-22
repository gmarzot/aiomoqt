"""aiomoqt-relay --collect-session-analytics: the relay SUBSCRIBEs to each
client's `.session/analytics` and sends each report, as received, to the OTLP
collector."""
import asyncio
import collections
import contextlib
import itertools
import logging
import subprocess
import sys

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.session_analytics import AnalyticsTrack, SessionAnalytics
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.tools.relay_client_reports import MAX_REPORT_BYTES, ClientReports
from aiomoqt.tools.relay_events import RelayEvents
from aiomoqt.track import SubscribedTrack
from aiomoqt.utils import otlp
from aiomoqt.utils.logger import get_log_level, set_log_level

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._otlp import REPORT_SCOPE, Collector
from aiomoqt.tests._procs import ENV, REPO, free_udp_port
from aiomoqt.tests._relay_wait import until_published
from aiomoqt.tests.test_relay_forwarding import _reset_relay_state
from aiomoqt.tests.test_relay_otlp import _NS, _Prod, _until, capture_log

# Reports each serving client sends.
REPORTS = 5


def _serving(monkeypatch, count=REPORTS, big=()):
    """Clients with session_analytics serve `count` reports a session, 50 ms
    apart, those whose index is in `big` padded past MAX_REPORT_BYTES. The
    bodies served, by client session."""
    served = collections.defaultdict(list)
    payload, takes = AnalyticsTrack.payload, AnalyticsTrack._takes_object

    def counted_takes(self, out):
        return (len(served[self._subs[0].session]) < count
                and takes(self, out))

    def kept_payload(self):
        body = payload(self)
        bodies = served[self._subs[0].session]
        if len(bodies) in big:
            body = body[:-1] + b',"pad":"' + b"x" * MAX_REPORT_BYTES + b'"}'
        bodies.append(body)
        return body
    monkeypatch.setattr(AnalyticsTrack, "_takes_object", counted_takes)
    monkeypatch.setattr(AnalyticsTrack, "payload", kept_payload)
    monkeypatch.setattr(AnalyticsTrack, "_next_interval", lambda self: 0.05)
    return served


@contextlib.asynccontextmanager
async def _relay(collector, monkeypatch, use_quic=True, collect=True, **kw):
    """The relay in this process with --otlp, and --collect-session-analytics
    if `collect`; its ClientReports and a function that connects a client,
    one that serves `.session/analytics` with `analytics`."""
    _reset_relay_state()
    events = RelayEvents(otlp.settings(collector.url, {}), port=1, version="v",
                         ids=itertools.count(1),
                         counters=relay._subscription_counters,
                         members=relay._report_members, interval=0, **kw)
    events.exporter._flush_s = 0.05
    events.exporter.start()
    reports = ClientReports(events) if collect else None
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
            client.session_analytics = SessionAnalytics()
        async with client.connect() as s:
            await s.client_session_init()
            yield s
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
    assert len(ended) == 1 and ended[0].startswith("relay: session 3:")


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


def test_flag_and_config(tmp_path):
    assert relay.parse_args([]).collect_session_analytics is False
    assert relay.parse_args(
        ["--collect-session-analytics"]).collect_session_analytics is True
    path = tmp_path / "relay.toml"
    path.write_text("collect-session-analytics = true\n")
    assert relay.parse_args(
        ["--config", str(path)]).collect_session_analytics is True


def test_refused_without_otlp():
    p = subprocess.run(
        [sys.executable, "-m", "aiomoqt.tools.moq_interop_relay",
         "--collect-session-analytics"],
        env=ENV, cwd=REPO, capture_output=True, text=True, timeout=60)
    assert p.returncode == 1
    assert "--collect-session-analytics needs --otlp" in p.stderr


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
