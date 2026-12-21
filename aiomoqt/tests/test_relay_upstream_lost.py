"""An edge relay whose only --upstream origin is lost holds its tracks:
subscribers with a delivery timeout stay subscribed and are served again
once the origin is back; those without one are ended with INTERNAL_ERROR,
not TRACK_ENDED; and the held subscribers end once UPSTREAM_HOLD_S passes
with no origin. The origin is a separate process, frozen or killed; the
edge runs here. Two tracks share each session."""
import asyncio
import contextlib
import logging
import signal

import pytest

from aiomoqt.media.broadcast import delivery_timeout_params
from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests.test_relay_upstream_failover import (
    _NAMES, _NS, _connect, _publish, _reset, _spawn_origin,
)
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.track import SubscribedTrack
from aiomoqt.types import SubscribeDoneCode

pytestmark = requires_certs

_BASE_PORT = 41400


class _Viewer:
    """One subscriber session's arrivals and PUBLISH_DONEs, by track."""

    def __init__(self, timeout_ms=0):
        self.timeout_ms = timeout_ms
        self.got = {n: [] for n in _NAMES}
        self.done = {n: [] for n in _NAMES}

    async def subscribe(self, session):
        loop = asyncio.get_running_loop()
        params = (delivery_timeout_params(session, self.timeout_ms)
                  if self.timeout_ms else None)
        for name in _NAMES:
            await SubscribedTrack(
                session, _NS, name,
                on_object=lambda m, _s, _t, g, _sg, n=name:
                    self.got[n].append((loop.time(), g)) if m.payload
                    else None,
                on_done=lambda d, n=name: self.done[n].append(
                    (loop.time(), getattr(d, "status_code", None))),
            ).subscribe(timeout=10.0, parameters=params)

    def last_group(self, name, before=None):
        return max((g for t, g in self.got[name]
                    if before is None or t < before), default=None)


class _Lines(logging.Handler):
    def __init__(self):
        super().__init__(logging.INFO)
        self.lines = []

    def emit(self, record):
        msg = record.getMessage()
        if msg.startswith("relay: ") and "upstream" in msg:
            self.lines.append(msg)


@contextlib.asynccontextmanager
async def _edge(case, draft, use_quic, tmp_path):
    """An origin process with the tracks published to it, and this
    process's relay dialling it; yields (origin process, edge port, log)."""
    port = _BASE_PORT + 2 * case
    edge_port, origin_port = port, port + 1
    url = (f"moqt://localhost:{origin_port}/" if use_quic
           else f"https://localhost:{origin_port}/")
    _reset()
    lines = _Lines()
    lg = logging.getLogger("aiomoqt.relay")
    level = lg.level
    lg.addHandler(lines)
    lg.setLevel(logging.INFO)
    proc, handle, dial, tracks = None, None, None, {}
    try:
        proc = await _spawn_origin(origin_port, draft, None,
                                   tmp_path / "origin.log")
        async with contextlib.AsyncExitStack() as stack:
            await _publish(stack, origin_port, draft,
                           asyncio.get_running_loop().time(), 0, tracks)
            server = relay._build_server("localhost", edge_port, CERT, KEY,
                                         use_quic=True, draft=draft)
            handle = await server.serve()
            dial = asyncio.create_task(relay._dial_upstream(url, draft))
            for _ in range(200):
                if relay._upstreams:
                    break
                await asyncio.sleep(0.02)
            assert relay._upstreams, "the edge never reached the origin"
            yield proc, edge_port, stack, lines.lines
    finally:
        lg.removeHandler(lines)
        lg.setLevel(level)
        if dial is not None:
            dial.cancel()
            await asyncio.gather(dial, return_exceptions=True)
        for t in tracks.values():
            if getattr(t, "_clock", None):
                t._clock.cancel()
        if handle is not None:
            handle.close()
        if proc is not None and proc.returncode is None:
            proc.send_signal(signal.SIGCONT)
            proc.kill()
            await proc.wait()
        _reset()


async def _viewers(stack, edge_port, draft):
    timed, untimed = _Viewer(timeout_ms=2000), _Viewer()
    for v in (timed, untimed):
        await v.subscribe(await _connect(stack, edge_port, draft))
    for _ in range(300):
        if all(len(v.got[n]) > 20 for v in (timed, untimed) for n in _NAMES):
            return timed, untimed
        await asyncio.sleep(0.02)
    pytest.fail("nothing delivered through the edge")


@pytest.mark.parametrize("case,draft,use_quic", [
    pytest.param(0, 18, True, id="d18-quic"),
    pytest.param(1, 22, False, id="d22-wt")])
async def test_a_frozen_origin_is_ridden_out(case, draft, use_quic,
                                             tmp_path):
    loop = asyncio.get_running_loop()
    async with _edge(case, draft, use_quic, tmp_path) as (
            proc, edge_port, stack, log):
        timed, untimed = await _viewers(stack, edge_port, draft)
        proc.send_signal(signal.SIGSTOP)
        t_stop = loop.time()
        await asyncio.sleep(relay.UPSTREAM_IDLE_S + 2.0)
        assert all(relay._tracks[k].held for k in relay._tracks), log
        # A subscriber arriving meanwhile joins the held track.
        late = _Viewer(timeout_ms=2000)
        await late.subscribe(await _connect(stack, edge_port, draft))
        proc.send_signal(signal.SIGCONT)
        t_cont = loop.time()
        for _ in range(400):
            if all(timed.last_group(n) > timed.last_group(n, t_stop)
                   and any(t > t_cont for t, _ in timed.got[n])
                   and late.got[n] for n in _NAMES):
                break
            await asyncio.sleep(0.02)
    for name in _NAMES:
        assert late.got[name] and late.done[name] == [], (name, log)
        assert timed.done[name] == [], (name, timed.done, log)
        assert any(t > t_cont for t, _ in timed.got[name]), (name, log)
        assert timed.last_group(name) > timed.last_group(name, t_stop), name
        # Ended once the loss was seen, without claiming the track ended.
        ((t, status),) = untimed.done[name]
        assert status == SubscribeDoneCode.INTERNAL_ERROR, untimed.done
        assert t - t_stop < relay.UPSTREAM_IDLE_S + 1.5, (t - t_stop, log)
    assert sum("held up to" in m for m in log) == len(_NAMES), log
    assert sum("subscribed again" in m for m in log) == len(_NAMES), log


@pytest.mark.parametrize("case,draft,use_quic", [
    pytest.param(2, 18, False, id="d18-wt"),
    pytest.param(3, 22, True, id="d22-quic")])
async def test_held_subscribers_end_when_no_origin_returns(
        case, draft, use_quic, tmp_path, monkeypatch):
    monkeypatch.setattr(relay, "UPSTREAM_HOLD_S", 2.0)
    loop = asyncio.get_running_loop()
    async with _edge(case, draft, use_quic, tmp_path) as (
            proc, edge_port, stack, log):
        timed, _ = await _viewers(stack, edge_port, draft)
        proc.kill()
        t_kill = loop.time()
        bound = relay.UPSTREAM_IDLE_S + relay.UPSTREAM_HOLD_S + 2.0
        for _ in range(int(bound / 0.05)):
            if all(timed.done[n] for n in _NAMES):
                break
            await asyncio.sleep(0.05)
        assert not relay._tracks, log
    for name in _NAMES:
        ((t, status),) = timed.done[name]
        assert status == SubscribeDoneCode.INTERNAL_ERROR, timed.done
        assert t - t_kill >= relay.UPSTREAM_HOLD_S, (t - t_kill, log)
    assert sum("not back in" in m for m in log) == len(_NAMES), log
