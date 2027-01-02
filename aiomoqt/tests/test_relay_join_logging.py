"""A viewer's join at aiomoqt-relay logs 5 INFO lines: its setup with
its address, one outcome per SUBSCRIBE (catalog, video, audio) and its
close, with session analytics both ways; a SUBSCRIBE it cancels while
staying logs one. Raw QUIC and WebTransport."""
import asyncio
import contextlib
import re
import time

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.session_analytics import SessionAnalytics
from aiomoqt.track import PublishedTrack, SubscribedTrack

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._otlp import REPORT_SCOPE, Collector
from aiomoqt.tests._procs import free_udp_port, spawn, stop, wait_for

_NS = "join/log"
_TRACKS = ("catalog", "video", "audio")
_INFO = re.compile(r"^\S+ \S+ INFO: (.*)$")


@contextlib.asynccontextmanager
async def _client(port, use_quic, analytics=False):
    client = MOQTClient("127.0.0.1", port, path="/", use_quic=use_quic,
                        verify_tls=False, supported_drafts=22)
    if analytics:
        client.session_analytics = SessionAnalytics()
    async with client.connect() as s:
        await s.client_session_init(timeout=10)
        yield s


async def _subscribe(session, name):
    """A list that grows by one per object received."""
    got = []
    await SubscribedTrack(session, _NS, name,
                          on_object=lambda *x: got.append(1)
                          ).subscribe(timeout=5)
    return got


async def _until(cond, timeout=15.0):
    deadline = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.05)


async def _settled(log, quiet=0.5):
    """The log's size once it has not grown for `quiet` seconds."""
    size, since = log.stat().st_size, time.monotonic()
    while time.monotonic() - since < quiet:
        await asyncio.sleep(0.05)
        n = log.stat().st_size
        if n != size:
            size, since = n, time.monotonic()
    return size


def _client_reports(c):
    return [r for r in c.records() if r["scope"] == REPORT_SCOPE
            and r["attributes"].get("report.relay") is False]


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_viewer_join_logs_five_relay_info_lines(tmp_path, use_quic):
    port, log = free_udp_port(), tmp_path / "relay.log"
    with Collector() as c:
        proc = spawn("moq_interop_relay", "--bind", "127.0.0.1", "--port",
                     port, "--dual", "--cert", CERT, "--key", KEY,
                     "--startup-hold", 0, "--log-level", "info",
                     "--session-analytics", "--session-analytics-interval",
                     1, "--otlp", c.url, "--collect-session-analytics",
                     log=log)
        try:
            wait_for(log, "Listening on", proc)
            async with _client(port, True) as pub, \
                    _client(port, True) as first:
                for name in _TRACKS:
                    PublishedTrack(pub, namespace=_NS, trackname=name,
                                   object_size=100, group_size=10,
                                   rate=50).attach()
                await pub.publish_namespace(namespace=_NS,
                                            wait_response=True)
                # Not the first viewer: the tracks are live at the relay.
                for name in _TRACKS:
                    await _subscribe(first, name)
                mark = await _settled(log)
                async with _client(port, use_quic, analytics=True) as v:
                    reports = []
                    await SubscribedTrack(
                        v, ".session", "analytics",
                        on_object=lambda *x: reports.append(1)
                    ).subscribe(timeout=5)
                    counts = [await _subscribe(v, n) for n in _TRACKS]
                    await _until(lambda: all(counts) and reports
                                 and _client_reports(c))
                await _until(lambda: "closed" in log.read_bytes()[mark:]
                             .decode(errors="replace"))
                end = await _settled(log)
        finally:
            stop(proc)
    window = log.read_bytes()[mark:end].decode(errors="replace")
    info = [m.group(1) for m in map(_INFO.match, window.splitlines()) if m]
    kind = "raw QUIC" if use_quic else "WT"
    setup = [m for m in info
             if m.startswith(f"MOQT session: set up draft-22 "
                             f"({kind}) from 127.0.0.1:")]
    assert len(setup) == 1, info
    viewer = setup[0].rsplit(":", 1)[1]
    outcomes = [m for m in info if m.startswith("RELAY: subscribe ")]
    assert sorted(m.split(" -> ")[0].rsplit("track=", 1)[1]
                  for m in outcomes) == sorted(_TRACKS)
    assert all(" -> SUBSCRIBE_OK " in m for m in outcomes), info
    closes = [m for m in info if m.startswith("MOQT: ")
              and f"127.0.0.1:{viewer}" in m]
    assert len(closes) == 1, info
    assert len(info) == 5, info


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_viewer_cancel_logs_one_relay_info_line(tmp_path, use_quic):
    """A SUBSCRIBE the viewer cancels while its session stays up logs one
    relay INFO line, the cancel."""
    port, log = free_udp_port(), tmp_path / "relay.log"
    proc = spawn("moq_interop_relay", "--bind", "127.0.0.1", "--port", port,
                 "--dual", "--cert", CERT, "--key", KEY, "--startup-hold", 0,
                 "--log-level", "info", log=log)
    try:
        wait_for(log, "Listening on", proc)
        async with _client(port, True) as pub, \
                _client(port, use_quic) as v:
            PublishedTrack(pub, namespace=_NS, trackname="video",
                           object_size=100, group_size=10, rate=50).attach()
            await pub.publish_namespace(namespace=_NS, wait_response=True)
            got = []
            track = SubscribedTrack(v, _NS, "video",
                                    on_object=lambda *x: got.append(1))
            await track.subscribe(timeout=5)
            await _until(lambda: got)
            mark = await _settled(log)
            track.unsubscribe()
            await _until(lambda: "cancelled by" in log.read_bytes()[mark:]
                         .decode(errors="replace"))
            end = await _settled(log)
            assert not v._moqt_session_closed.done()
    finally:
        stop(proc)
    window = log.read_bytes()[mark:end].decode(errors="replace")
    info = [m.group(1) for m in map(_INFO.match, window.splitlines()) if m]
    assert len(info) == 1, info
    assert info[0].startswith(
        f"MOQT: request {track.request_id} cancelled by "), info
