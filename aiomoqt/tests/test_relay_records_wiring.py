"""aiomoqt-relay --records-file: a relay in this process records each
sample's metrics, its events and clients' reports, per session and per
track, over raw QUIC and WebTransport, from its helper process as from a
thread; a closing session's final row; its events, log lines and clients'
reports are those --otlp sends; and the relay process writes the file from
its start to its exit."""
import asyncio
import contextlib
import json
import logging
import os
import re
import stat

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.relay_records import rows
from aiomoqt.relay_sinks import FileSink, InlineRunner
from aiomoqt.session_analytics import SessionAnalytics
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.tools.relay_recorder import PATH_COLUMNS
from aiomoqt.tools.relay_sampler import RelaySampler
from aiomoqt.track import PublishedTrack, SubscribedTrack
from aiomoqt.types import MOQTRequestError, SessionCloseCode
from aiomoqt.utils.logger import get_log_level, set_log_handler, set_log_level

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._otlp import REPORT_SCOPE, Collector
from aiomoqt.tests._procs import free_udp_port, stop
from aiomoqt.tests.test_relay_client_reports import _serving
from aiomoqt.tests.test_relay_otlp import _relay, _visit
from aiomoqt.tests.test_relay_status import _clear_relay

_NS = "rec/live"
_TRANSPORTS = pytest.mark.parametrize("use_quic", [True, False],
                                      ids=["quic", "wt"])
_RUNNERS = pytest.mark.parametrize("runner", ["process", "inline"])


def _lines(path):
    """The file's records; a last line still being written aside."""
    out = []
    if not path.exists():
        return out
    for line in path.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            break
    return out


async def _until(ready, timeout=15.0):
    async with asyncio.timeout(timeout):
        while not ready():
            await asyncio.sleep(0.05)


class _Tee:
    """Runners given the same stream; counters are the first's."""

    def __init__(self, *runners):
        self.runners = runners

    def start(self, header):
        for r in self.runners:
            r.start(header)

    def put(self, data, n):
        for r in self.runners:
            r.put(data, n)

    def poll(self):
        for r in self.runners:
            r.poll()

    def close(self, timeout=2.0):
        for r in self.runners:
            r.close(timeout)

    def __getattr__(self, name):
        return getattr(self.runners[0], name)


@contextlib.asynccontextmanager
async def _recording(tmp_path, monkeypatch, *flags, runner="process",
                     tee=None, records=True):
    """The relay's records to tmp_path/records.jsonl from `runner`, started
    as main() starts them with `flags`, and its sampler ticking; yields the
    path. With `tee` a path, the same stream goes to it from a thread too.
    Without `records`, only `flags` start. Leaves the relay's logging and
    tasks as it found them."""
    path = tmp_path / "records.jsonl"
    args = relay.parse_args([*(("--records-file", str(path),
                                "--records-runner", runner) if records
                               else ()),
                             "--otlp-stats-interval", "0", *flags])
    _clear_relay()
    for name in ("_events", "_records", "_client_reports"):
        monkeypatch.setattr(relay, name, None)
    monkeypatch.setattr(relay, "STATUS_INTERVAL_S", 0.2)
    sampler = relay._relay_sampler()
    monkeypatch.setattr(sampler, "hooks", [])
    monkeypatch.setattr(sampler, "_ended", {})
    background = set(relay._background)
    shown = relay.logger.handlers[0]
    # As in the relay process: the handler each start chains is the first.
    monkeypatch.setattr(relay.logger, "handlers", [shown])
    root = list(logging.getLogger().handlers)
    level = get_log_level()
    set_log_level(logging.INFO)
    if records:
        relay._start_records(args)
        if tee is not None:
            relay._records.runner = _Tee(relay._records.runner,
                                         InlineRunner([FileSink(str(tee))]))
    relay._start_otlp(args)
    ticking = asyncio.create_task(sampler.run())
    try:
        yield path
    finally:
        ticking.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await ticking
        for task in set(relay._background) - background:
            task.cancel()
            relay._background.discard(task)
        relay._stop_otlp(2)
        relay._stop_records(2)
        set_log_handler(shown)
        for h in logging.getLogger().handlers[:]:
            if h not in root:
                logging.getLogger().removeHandler(h)
        set_log_level(logging.INFO if level is None else level)


@contextlib.asynccontextmanager
async def _clients(use_quic):
    """A relay server, and a function that connects a client to it, one
    that serves `.session/analytics` with `analytics`."""
    port = free_udp_port()
    server = relay._build_server("127.0.0.1", port, CERT, KEY,
                                 use_quic=use_quic, draft=22)
    handle = await server.serve()
    try:
        async with contextlib.AsyncExitStack() as stack:
            async def connect(analytics=False):
                client = MOQTClient("127.0.0.1", port, path="/",
                                    use_quic=use_quic, verify_tls=False,
                                    supported_drafts=22)
                if analytics:
                    client.session_analytics = SessionAnalytics()
                s = await stack.enter_async_context(client.connect())
                await s.client_session_init()
                return s
            yield connect
    finally:
        await server.close_sessions(timeout=1.0)
        handle.close()


async def _two_tracks(connect):
    """A publisher of video and audio on one session, and a viewer of both
    on one session that serves its reports."""
    pub = await connect()
    for name in ("video", "audio"):
        PublishedTrack(pub, namespace=_NS, trackname=name, object_size=200,
                       group_size=10, rate=100).attach()
    await pub.publish_namespace(namespace=_NS, wait_response=True)
    viewer = await connect(analytics=True)
    for name in ("video", "audio"):
        await SubscribedTrack(viewer, _NS, name).subscribe(timeout=5)
    return pub, viewer


def _session_of(lines, uid):
    """The relay's number of the session with SESSION_UID `uid`."""
    for x in lines:
        if (x["type"] == "event" and x["name"] == "SETUP"
                and x["common"].get("session_uid") == uid):
            return x["common"]["session"]
    return None


def _found(lines, pub_uid, uid):
    """What the records say of the viewer and the publisher, once each
    part is in."""
    n = _session_of(lines, uid)
    if n is None:
        return None
    subscribes = {x["attributes"]["track"]: x["attributes"]["req"]
                  for x in lines if x["type"] == "event"
                  and x["name"] == "SUBSCRIBE" and x["common"]["session"] == n
                  and x["attributes"].get("status") == "ok"}
    reports = [x for x in lines if x["type"] == "client-report"
               and x["session"] == n]
    for x in reversed(lines):
        if x["type"] != "metrics":
            continue
        t = {k: rows(v) for k, v in x["tables"].items()}
        sessions = {s["uid"]: s for s in t["sessions"]}
        if uid not in sessions or pub_uid not in sessions:
            return None
        viewer, pub = sessions[uid], sessions[pub_uid]
        subs = [s for s in t["subscriptions"] if s["sid"] == viewer["sid"]]
        if len(subs) < 2 or len(subscribes) < 2 or len(reports) < 2:
            return None
        return n, viewer, pub, subs, t["tracks"], subscribes, reports
    return None


@requires_certs
@_RUNNERS
@_TRANSPORTS
async def test_a_relay_records_its_sessions_tracks_and_reports(
        use_quic, runner, tmp_path, monkeypatch):
    served = _serving(monkeypatch)
    # The helper's file against a thread's, of the same run.
    inline = tmp_path / "inline.jsonl" if runner == "process" else None
    async with _recording(tmp_path, monkeypatch,
                          "--collect-session-analytics", "subscribe",
                          "--otlp-session-uid", runner=runner,
                          tee=inline) as path:
        async with _clients(use_quic) as connect:
            pub, viewer = await _two_tracks(connect)
            uid, pub_uid = (f"{viewer.session_uid:016x}",
                            f"{pub.session_uid:016x}")
            found = []

            def ready():
                found[:] = [_found(_lines(path), pub_uid, uid)]
                return found[0] is not None
            await _until(ready)
    n, sviewer, spub, subs, tracks, subscribes, reports = found[0]
    lines = _lines(path)
    assert lines[0]["type"] == "stream"
    assert lines[0]["attributes"]["service.name"] == "aiomoqt-relay"
    assert len(lines[0]["boot_id"]) == 16
    seqs = [x["seq"] for x in lines[1:]]
    assert seqs == sorted(seqs) and all(x["type"] != "gap" for x in lines)

    # Two tracks on one session, each its own subscription and request.
    transport = "quic" if use_quic else "wt"
    assert sviewer["report_n"] == n and sviewer["transport"] == transport
    assert spub["transport"] == transport
    assert sorted(subscribes) == ["audio", "video"]
    assert len(set(subscribes.values())) == 2
    by_track = {tracks[s["track"]]["name"]: s for s in subs}
    assert sorted(by_track) == ["audio", "video"]
    for name, s in by_track.items():
        track = tracks[s["track"]]
        assert track["namespace"] == ["rec", "live"]
        assert track["owner"] == spub["sid"] and track["subscribers"] == 1
        assert s["request_id"] == subscribes[name]
        assert s["lane"] is True and s["forward"] is True
    assert sviewer["rtt_ms"] > 0 and sviewer["addr"] == "127.0.0.0/24"
    # Clients' reports as served, with the session's ids.
    bodies = [b.decode() for b in served[next(iter(served))]]
    assert [x["body"] for x in reports] == bodies[:len(reports)]
    assert all(x["session_uid"] == uid for x in reports)
    assert any(x["type"] == "log" and x["body"].startswith(
        "RELAY records: writing") for x in lines)
    assert stat.S_IMODE(os.stat(path).st_mode) & 0o007 == 0
    (relay_row,) = rows([x for x in lines if x["type"] == "metrics"][-1][
        "tables"]["relay"])
    assert relay_row["records_sent"] > 0 and relay_row["records_dropped"] == 0
    assert relay_row["records_helper_restarts"] == (
        0 if runner == "process" else None)
    if inline is not None:
        assert path.read_text() == inline.read_text()


def _session_rows(lines):
    """The sessions rows of each metrics record."""
    return [rows(x["tables"]["sessions"]) for x in lines
            if x["type"] == "metrics"]


def _of(table, uid):
    return [r for r in table if r["uid"] == uid]


@requires_certs
@_TRANSPORTS
@pytest.mark.parametrize("closer", ["client", "relay"])
async def test_a_closing_session_gets_one_final_row(use_quic, closer,
                                                    tmp_path, monkeypatch):
    """The sample after the viewer's close has its final row, ended with
    the close's code, reason and counters; the publisher's row stays live
    and the viewer has no row after it."""
    _serving(monkeypatch, big=(0,))
    async with _recording(tmp_path, monkeypatch,
                          "--collect-session-analytics", "subscribe",
                          "--otlp-session-uid") as path:
        async with _clients(use_quic) as connect:
            pub, viewer = await _two_tracks(connect)
            uid, pub_uid = (f"{viewer.session_uid:016x}",
                            f"{pub.session_uid:016x}")
            # Listed live with its first report dropped as too big.
            await _until(lambda: any(
                r["reports_too_big"] == 1
                for t in _session_rows(_lines(path)) for r in _of(t, uid)))
            if closer == "client":
                viewer.close(SessionCloseCode.PROTOCOL_VIOLATION, "bye now")
            else:
                (end,) = [i["session"] for i in relay._sessions.values()
                          if i["session"].session_uid == viewer.session_uid]
                end.close(SessionCloseCode.PROTOCOL_VIOLATION, "bye now")
            await _until(lambda: any(
                r["ended"] for t in _session_rows(_lines(path))
                for r in _of(t, uid)))
            n = len(_session_rows(_lines(path)))
            await _until(lambda: len(_session_rows(_lines(path))) >= n + 2)
    tables = _session_rows(_lines(path))
    at = next(i for i, t in enumerate(tables)
              if any(r["ended"] for r in _of(t, uid)))
    (final,) = _of(tables[at], uid)
    (live,) = _of(tables[at - 1], uid)
    for t in tables[:at]:
        for r in _of(t, uid) + _of(t, pub_uid):
            assert (r["ended"], r["error_code"], r["reason"]) == (
                False, None, None)
    assert (final["error_code"], final["reason"]) == (3, "bye now")
    assert final["listed"] is True
    for k in ("n", "report_n", "since", "transport", "draft", "addr",
              "namespaces", "dgram_drops"):
        assert final[k] == live[k], k
    assert (final["reports_too_fast"], final["reports_too_big"],
            final["reports_paused"]) == (0, 1, 0)
    if closer == "relay":
        assert final["rtt_ms"] > 0
        assert final["bytes_received"] >= live["bytes_received"] > 0
    else:
        # None left after the peer's close: those of the previous sample.
        assert final["rtt_ms"] > 0
        assert all(final[k] == live[k] for k in PATH_COLUMNS)
    (other,) = _of(tables[at], pub_uid)
    assert (other["ended"], other["error_code"], other["reason"]) == (
        False, None, None)
    assert all(not _of(t, uid) and _of(t, pub_uid) for t in tables[at + 1:])


@requires_certs
async def test_without_records_a_close_builds_no_row(tmp_path, monkeypatch):
    built = []
    monkeypatch.setattr(RelaySampler, "session_ended",
                        lambda self, *a: built.append(a))
    with Collector() as c:
        async with _recording(tmp_path, monkeypatch, "--otlp", c.url,
                              records=False):
            assert relay._events.on_close is None
            async with _clients(True) as connect:
                _, viewer = await _two_tracks(connect)
                viewer.close(SessionCloseCode.PROTOCOL_VIOLATION, "bye now")
                await _until(lambda: c.events("SESSION_END"))
    assert not built and not relay._relay_sampler()._ended


@requires_certs
async def test_the_records_carry_what_otlp_sends(tmp_path, monkeypatch):
    """Events, log lines and clients' reports: the same in the records as
    the collector got, but for its own numbering."""
    _serving(monkeypatch)
    with Collector() as c:
        async with _recording(tmp_path, monkeypatch, "--otlp", c.url,
                              "--collect-session-analytics",
                              "subscribe") as path:
            async with _clients(True) as connect:
                pub, viewer = await _two_tracks(connect)
                with pytest.raises(MOQTRequestError):
                    await SubscribedTrack(viewer, _NS, "missing").subscribe(
                        timeout=5)
                await _until(lambda: len([
                    r for r in c.records() if r["scope"] == REPORT_SCOPE])
                    >= 2)
            await _until(lambda: len(c.events("SESSION_END")) == 2)
        sent = c.records()
    lines = _lines(path)

    def event(r):
        a = {k: v for k, v in r["attributes"].items()
             if k not in ("event.name", "seq")}
        return (r["eventName"], r["severityNumber"], r["severityText"],
                r.get("traceId"), r.get("spanId"), int(r["timeUnixNano"]), a)
    otlp_events = [event(r) for r in sent if "eventName" in r
                   and r["scope"] != REPORT_SCOPE]
    events = [(x["name"], x["severity"], x["severity_text"], x["trace_id"],
               x["span_id"], x["time_ns"], {**x["common"], **x["attributes"]})
              for x in lines if x["type"] == "event"]
    assert len(events) > 8 and events == otlp_events

    otlp_reports = [(r["attributes"]["relay.session.id"],
                     r["body"]["stringValue"]) for r in sent
                    if r["scope"] == REPORT_SCOPE]
    reports = [(x["session"], x["body"]) for x in lines
               if x["type"] == "client-report"]
    assert otlp_reports and reports[:len(otlp_reports)] == otlp_reports

    otlp_lines = [(r["body"]["stringValue"], r["severityText"])
                  for r in sent if "eventName" not in r]
    logs = [(x["body"], x["severity_text"]) for x in lines
            if x["type"] == "log"]
    # The records start one line earlier, and may end later.
    at = logs.index(otlp_lines[0])
    assert at >= 1 and logs[at:at + len(otlp_lines)] == otlp_lines


@requires_certs
@_RUNNERS
async def test_the_relay_writes_its_records_from_start_to_exit(tmp_path,
                                                               runner):
    path = tmp_path / "records.jsonl"
    proc, port, log = _relay(tmp_path, "--records-file", path,
                             "--records-runner", runner)
    try:
        await _visit(port)
        await _until(lambda: any(x["type"] == "metrics"
                                 for x in _lines(path)))
    finally:
        stop(proc)
    assert proc.returncode == 0
    helpers = re.findall(r"records: helper pid (\d+) started",
                         log.read_text())
    assert len(helpers) == (1 if runner == "process" else 0)
    for pid in helpers:
        # Exited with the relay, which reaped it.
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid), 0)
    lines = _lines(path)
    head = lines[0]
    assert head["type"] == "stream" and head["version"] == 1
    assert head["attributes"]["relay.boot_id"] == head["boot_id"]
    names = [x["name"] for x in lines if x["type"] == "event"]
    assert names[0] == "SETUP" and names[-1] == "SESSION_END"
    refused = [x for x in lines if x["type"] == "event"
               and x["name"] == "SUBSCRIBE"]
    assert refused[0]["attributes"]["status"] == "error"
    logs = [x["body"] for x in lines if x["type"] == "log"]
    assert logs[-1] == "RELAY: exit"
    assert any(b.startswith("RELAY records: writing") for b in logs)
    (relay_row,) = rows([x for x in lines if x["type"] == "metrics"][0][
        "tables"]["relay"])
    rss = relay_row["resident_memory"]
    # Read from /proc; unknown (None) where there is none, as on macOS.
    assert rss > 0 if os.path.exists("/proc/self/statm") else rss is None
    # The token in the client's path is in no record.
    assert "s3cret" not in path.read_text()
    assert stat.S_IMODE(os.stat(path).st_mode) & 0o007 == 0
    assert "Traceback" not in log.read_text()


def test_the_flags_and_their_keys(tmp_path, capsys):
    args = relay.parse_args([])
    assert args.records_file is None and args.records_runner == "process"
    config = tmp_path / "relay.toml"
    config.write_text('records-file = "/var/log/relay/records.jsonl"\n'
                      'records-runner = "inline"\n')
    args = relay.parse_args(["--config", str(config)])
    assert args.records_file == "/var/log/relay/records.jsonl"
    assert args.records_runner == "inline"
    config.write_text('records-runner = "fork"\n')
    with pytest.raises(SystemExit):
        relay.parse_args(["--config", str(config)])
    assert "records-runner" in capsys.readouterr().err
