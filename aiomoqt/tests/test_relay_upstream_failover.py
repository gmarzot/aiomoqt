"""Failover between dialled upstream origins: two origin relays carry the
same tracks with identical Locations, an edge relay dials both with
--upstream, and the origin serving the edge dies mid-group. Measures the
time from the death to the next object at the edge's subscriber, the
Locations lost and whether they are recovered, and what the edge does
with the subscription."""
import asyncio
import contextlib
import json
import logging
import os
import signal
import sys
import time

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.messages import SubgroupHeader
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.track import _UNFILTERED, PublishedTrack, SubscribedTrack

from aiomoqt.tests._certs import CERT, KEY, requires_certs

pytestmark = requires_certs

_BASE_PORT = 38100
_NS = "failover/up"
_NAMES = ("video", "audio")
_GROUP = 10
_STEP = 0.02
_IDLE_S = 3.0
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
# Target: delivery resumes this soon after the serving origin dies.
_SWITCH_TARGET_S = 2.0


def _reset():
    relay._announced.clear()
    relay._announce_requests.clear()
    relay._tracks.clear()
    relay._track_subs.clear()
    relay._ns_subs.clear()
    relay._upstreams.clear()
    relay._upstream_urls.clear()


def _loc(n):
    return divmod(n, _GROUP)


class _Live(PublishedTrack):
    """Objects appear on a clock shared by every publisher, subscribed or
    not, and enter the FETCH history; a subscription starts at the live
    edge."""

    epoch = 0.0

    def start_clock(self):
        self._clock = asyncio.ensure_future(self._tick())

    async def _tick(self):
        loop = asyncio.get_running_loop()
        n = 0
        while True:
            due = int((loop.time() - self.epoch) / _STEP)
            while n <= due:
                g, o = _loc(n)
                self._remember(g, o, self._payload(g, o))
                n += 1
            await asyncio.sleep(self.epoch + n * _STEP - loop.time())

    def _payload(self, g, o):
        return f"{self.trackname}-{g}-{o}".encode()

    async def generate(self, session, track_alias):
        sub = self._sub_for(session)
        while self._largest is None:
            await asyncio.sleep(0.005)
        g, o = self._largest
        o += 1
        if sub.window is not _UNFILTERED and sub.window[0] <= (g, 0):
            o = 0
        if o >= _GROUP:
            g, o = g + 1, 0
        while not sub.done:
            sid = await session.open_uni_stream()
            hdr = SubgroupHeader(track_alias=track_alias, group_id=g,
                                 subgroup_id=0, publisher_priority=128,
                                 extensions_present=True,
                                 prof=session._profile)
            session.stream_write(sid, hdr.serialize().data)
            for oid in range(o, _GROUP):
                while self._largest < (g, oid):
                    await asyncio.sleep(0.005)
                await session.stream_write_drain(sid, hdr.next_object(
                    payload=self._payload(g, oid), extensions=None,
                    object_id=oid).data, end_stream=oid == _GROUP - 1)
            g, o = g + 1, 0


async def _connect(stack, port, draft, use_quic=True, timeout=10.0):
    # PING inside the origins' short idle timeout: a publisher nobody
    # subscribes to sends nothing.
    client = MOQTClient("localhost", port, path="/", use_quic=use_quic,
                        verify_tls=False, supported_drafts=draft,
                        keep_alive_interval=1)
    s = await asyncio.wait_for(
        stack.enter_async_context(client.connect()), timeout)
    await asyncio.wait_for(s.client_session_init(), timeout)
    return s


async def _spawn_origin(port, draft, idle, log_path):
    # Raw QUIC and WebTransport on one port.
    args = [sys.executable, "-m", "aiomoqt.tools.moq_interop_relay",
            "--bind", "127.0.0.1", "--port", str(port), "--dual",
            "--cert", CERT, "--key", KEY, "--draft", str(draft),
            "--drain-timeout", "1", "--log-level", "info"]
    if idle is not None:
        args += ["--idle-timeout", str(idle)]
    env = dict(os.environ, PYTHONPATH=_REPO)
    log = open(log_path, "wb")
    proc = await asyncio.create_subprocess_exec(
        *args, cwd=_REPO, env=env, stdout=log, stderr=asyncio.subprocess.STDOUT)
    log.close()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 20
    while True:
        try:
            async with contextlib.AsyncExitStack() as stack:
                await _connect(stack, port, draft, timeout=2.0)
            return proc
        except Exception:
            if proc.returncode is not None or loop.time() > deadline:
                raise RuntimeError(f"origin on {port} never came up; "
                                   f"see {log_path}")
            await asyncio.sleep(0.2)


class _Rx:
    """One subscriber session's arrivals, by track."""

    def __init__(self):
        self.got = {n: [] for n in _NAMES}
        self.done = {n: [] for n in _NAMES}

    async def subscribe(self, session):
        loop = asyncio.get_running_loop()
        for name in _NAMES:
            await SubscribedTrack(
                session, _NS, name,
                on_object=lambda m, _s, _t, g, _sg, n=name:
                    self.got[n].append((loop.time(), g, m.object_id))
                    if m.payload else None,
                on_done=lambda d, n=name: self.done[n].append(
                    (loop.time(), getattr(d, "status_code", None))),
            ).subscribe(timeout=10.0)


def _measure(arrivals, t_kill, t_end):
    """One track's (time, group, object) arrivals around the kill: when
    delivery stalled and resumed (seconds after the kill), the Locations
    skipped at the stall, those recovered later, and all missing."""
    got = {(g, o) for _t, g, o in arrivals}
    out = {"objects": len(arrivals)}
    if not arrivals:
        return out
    # A stall: three object periods with nothing, from the kill on.
    prev_t, prev_loc = t_kill, max(((g, o) for t, g, o in arrivals
                                    if t < t_kill), default=None)
    stall = None
    for t, g, o in arrivals:
        if t < t_kill:
            continue
        if t - prev_t > 3 * _STEP:
            stall = (prev_t, prev_loc, t, (g, o))
            break
        prev_t, prev_loc = t, max(prev_loc or (g, o), (g, o))
    if stall is None:
        if t_end - prev_t > 3 * _STEP:
            out.update(stall_s=round(prev_t - t_kill, 3), switch_s=None,
                       last=prev_loc)
        else:
            out.update(stall_s=None, switch_s=0.0, gap=0, recovered=0)
    else:
        t0, last, t1, first = stall
        out.update(stall_s=round(t0 - t_kill, 3),
                   switch_s=round(t1 - t_kill, 3), last=last, resumed=first)
        n0 = last[0] * _GROUP + last[1]
        n1 = first[0] * _GROUP + first[1]
        gap = [_loc(n) for n in range(n0 + 1, n1)]
        out["gap"] = len(gap)
        out["recovered"] = sum(1 for loc in gap if loc in got)
    lo, hi = min(got), max(got)
    out["lost"] = sum(1 for n in range(lo[0] * _GROUP + lo[1],
                                       hi[0] * _GROUP + hi[1] + 1)
                      if _loc(n) not in got)
    return out


_LOGGERS = ("relay", "control", "protocol", "transport")


class _Lines(logging.Handler):
    """The edge's upstream, PUBLISH_DONE and GOAWAY lines, and the closes
    of its sessions to the origins."""

    def __init__(self, ports):
        super().__init__(logging.INFO)
        self.ports = [f":{p}" for p in ports]
        self.lines = []

    def emit(self, record):
        msg = record.getMessage()
        if ((msg.startswith("relay: ") and ("upstream" in msg
                                            or "PUBLISH_DONE" in msg
                                            or "stale" in msg))
                or "GOAWAY" in msg or "GoAway" in msg
                or ("closed" in msg and any(p in msg for p in self.ports))):
            self.lines.append((record.created, msg))


async def _failover(case, draft, how, idle, use_quic, tmp_path):
    """Run one failover; returns the per-track measurements."""
    port = _BASE_PORT + 4 * case
    edge_port, ports = port, (port + 1, port + 2)
    _reset()
    lines = _Lines(ports)
    loggers = [logging.getLogger(f"aiomoqt.{c}") for c in _LOGGERS]
    levels = [lg.level for lg in loggers]
    for lg in loggers:
        lg.addHandler(lines)
        lg.setLevel(logging.INFO)
    loop = asyncio.get_running_loop()
    procs, dials, tracks, handle = [], [], {}, None
    try:
        for i, p in enumerate(ports):
            procs.append(await _spawn_origin(
                p, draft, idle, tmp_path / f"origin-{'AB'[i]}.log"))
        async with contextlib.AsyncExitStack() as stack:
            epoch = loop.time()
            for i, p in enumerate(ports):
                s = await _connect(stack, p, draft)
                for name in _NAMES:
                    t = _Live(s, _NS, name, fetch_history_bytes=1 << 20)
                    t.epoch = epoch
                    t.start_clock()
                    t.attach()
                    tracks[(i, name)] = t
                await s.publish_namespace(namespace=_NS, wait_response=True)
            server = relay._build_server("localhost", edge_port, CERT, KEY,
                                         use_quic=True, draft=draft)
            handle = await server.serve()
            for p in ports:
                dials.append(asyncio.create_task(relay._dial_upstream(
                    f"moqt://localhost:{p}/" if use_quic
                    else f"https://localhost:{p}/", draft)))
                # Dial in order: the first listed connects first.
                for _ in range(200):
                    if len(relay._upstreams) == len(dials):
                        break
                    await asyncio.sleep(0.02)
            if len(relay._upstreams) != 2:
                pytest.fail("edge never reached both origins")
            rx = _Rx()
            await rx.subscribe(await _connect(stack, edge_port, draft))
            for _ in range(300):
                if all(len(rx.got[n]) >= 2 * _GROUP for n in _NAMES):
                    break
                await asyncio.sleep(0.02)
            if not all(rx.got[n] for n in _NAMES):
                pytest.fail("nothing delivered before the kill")
            serving = [i for i in (0, 1)
                       if all(any(s.generating for s in tracks[(i, n)]._subs)
                              for n in _NAMES)]
            if len(serving) != 1:
                pytest.fail(f"serving origins: {serving}")
            victim = serving[0]
            # Mid-group: half a group past a group boundary.
            t = loop.time() - epoch
            per = _GROUP * _STEP
            await asyncio.sleep((int(t / per) + 1) * per + per / 2 - t)
            t_kill, t0 = loop.time(), time.time()
            procs[victim].send_signal(
                signal.SIGKILL if how == "sigkill" else signal.SIGTERM)
            window = (idle or 30.0) + 6.0
            await asyncio.sleep(window)
            t_end = loop.time()
            res = {"case": f"d{draft}-{how}-idle{idle}-"
                           f"{'quic' if use_quic else 'wt'}",
                   "victim": "AB"[victim], "victim_port": ports[victim],
                   "tracks": {n: _measure(rx.got[n], t_kill, t_end)
                              for n in _NAMES},
                   "done": {n: [(round(t - t_kill, 3), c)
                                for t, c in rx.done[n]] for n in _NAMES},
                   "edge_upstreams": len(relay._upstreams)}
            # A fresh subscriber at the edge after the window.
            rx2 = _Rx()
            try:
                await rx2.subscribe(await _connect(stack, edge_port, draft))
                await asyncio.sleep(1.0)
                res["fresh_sub_objects"] = {n: len(rx2.got[n]) for n in _NAMES}
            except Exception as e:
                res["fresh_sub_objects"] = repr(e)
            res["done_after_fresh"] = {n: len(rx.done[n]) for n in _NAMES}
            res["edge_log"] = [f"+{c - t0:.3f}s {m}" for c, m in lines.lines
                               if c >= t0]
            print("FAILOVER " + json.dumps(res, default=str))
            out = os.environ.get("AIOMOQT_FAILOVER_OUT")
            if out:
                with open(out, "a") as f:
                    f.write(json.dumps(res, default=str) + "\n")
            return res
    finally:
        for lg, level in zip(loggers, levels):
            lg.removeHandler(lines)
            lg.setLevel(level)
        for d in dials:
            d.cancel()
        for t in tracks.values():
            if getattr(t, "_clock", None):
                t._clock.cancel()
        if handle is not None:
            handle.close()
        for p in procs:
            if p.returncode is None:
                p.kill()
            await p.wait()
        _reset()


_CASES = [
    # (draft, how, origin idle timeout s; None = aiopquic's 30)
    (18, "sigkill", _IDLE_S),
    (22, "sigkill", _IDLE_S),
    (18, "sigterm", _IDLE_S),
    (22, "sigterm", _IDLE_S),
    (18, "sigkill", None),
    (22, "sigkill", None),
]
_SLOW = pytest.mark.skipif(not os.environ.get("AIOMOQT_FAILOVER_SLOW"),
                           reason="36 s each; AIOMOQT_FAILOVER_SLOW=1")


# Measured: the edge keeps the dead origin's subscription.
_STALLS = {
    "sigkill": "edge never re-subscribes via the next --upstream: the "
               "dead origin's track stays, no PUBLISH_DONE, the "
               "subscriber stalls after the idle timeout closes it",
    "sigterm": "GOAWAY on a dialled origin is ignored; after the "
               "GOAWAY_TIMEOUT close the subscriber stalls as on SIGKILL",
}


def _params():
    out = []
    for i, (draft, how, idle) in enumerate(_CASES):
        for use_quic in (True, False):
            marks = [pytest.mark.xfail(strict=True, raises=AssertionError,
                                       reason=_STALLS[how])]
            if idle is None:
                marks.append(_SLOW)
            out.append(pytest.param(
                2 * i + (not use_quic), draft, how, idle, use_quic,
                marks=marks,
                id=f"d{draft}-{how}-idle{idle or 30:g}-"
                   f"{'quic' if use_quic else 'wt'}"))
    return out


@pytest.mark.asyncio
@pytest.mark.parametrize("case,draft,how,idle,use_quic", _params())
async def test_edge_fails_over_to_the_next_dialled_origin(
        case, draft, how, idle, use_quic, tmp_path, record_property):
    res = await _failover(case, draft, how, idle, use_quic, tmp_path)
    record_property("failover", json.dumps(res, default=str))
    for name, m in res["tracks"].items():
        assert m.get("switch_s") is not None, f"{name}: never resumed: {res}"
        assert m["switch_s"] <= _SWITCH_TARGET_S, f"{name}: slow: {res}"
        assert m["recovered"] == m["gap"], f"{name}: gap kept: {res}"
        assert m["lost"] == 0, f"{name}: lost: {res}"
    assert not any(res["done"].values()), res["done"]
