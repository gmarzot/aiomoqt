"""aiomoqt-relay --gc-freeze: the heap is frozen every period, one full pass
reclaims frozen cycles once the relay has had no subscriber for a while, and
sessions frozen while open are still freed when they close (raw QUIC and
WT, session analytics both ways). --malloc-trim: glibc's malloc_trim runs
each period on a worker thread, one INFO line each."""
import asyncio
import gc
import logging
import threading
import weakref
from types import SimpleNamespace

import pytest

from aiomoqt.tools import moq_interop_relay as relay

from aiomoqt.tests._certs import requires_certs
from aiomoqt.tests._otlp import Collector
from aiomoqt.tests.test_relay_client_reports import _client_reports, _relay
from aiomoqt.tests.test_relay_otlp import _until
from aiomoqt.tests.test_session_analytics import _Viewer


class _Gc:
    """Records the freezer's calls instead of making them."""

    def __init__(self):
        self.calls = []

    def freeze(self):
        self.calls.append("freeze")

    def unfreeze(self):
        self.calls.append("unfreeze")

    def collect(self):
        self.calls.append("collect")
        return 0


async def test_freezes_each_period_and_reclaims_once_per_idle_spell(
        monkeypatch):
    fake = _Gc()
    monkeypatch.setattr(relay, "gc", fake)
    monkeypatch.setattr(relay, "GC_IDLE_COLLECT_S", 0.05)
    tracks = {}
    monkeypatch.setattr(relay, "_tracks", tracks)
    task = asyncio.create_task(relay._gc_freezer(0.01))
    try:
        await asyncio.sleep(0.3)
        idle = list(fake.calls)
        tracks["t"] = SimpleNamespace(downstream=[object()])
        await asyncio.sleep(0.1)
        watched = fake.calls[len(idle):]
        tracks["t"].downstream.clear()
        await asyncio.sleep(0.3)
        again = fake.calls[len(idle) + len(watched):]
    finally:
        task.cancel()
    # Idle: one full pass, then freezes only.
    assert idle.count("freeze") >= 10
    assert idle.count("unfreeze") == idle.count("collect") == 1
    assert idle.index("unfreeze") < idle.index("collect")
    # A subscriber: freezes only; idle again: one more full pass.
    assert set(watched) == {"freeze"}
    assert again.count("unfreeze") == again.count("collect") == 1


async def test_malloc_trim_runs_each_period_off_the_loop_thread(
        monkeypatch, caplog):
    calls = []

    def trim(pad):
        calls.append((pad, threading.get_ident()))
        return 1

    rss = iter([200 << 20, 150 << 20] * 50)
    monkeypatch.setattr(relay, "_resident_memory", lambda: next(rss))
    caplog.set_level(logging.INFO, logger=relay.logger.name)
    task = asyncio.create_task(relay._malloc_trimmer(0.01, trim))
    try:
        await _until(lambda: len(calls) >= 3)
    finally:
        task.cancel()
    assert {pad for pad, _ in calls} == {0}
    assert threading.get_ident() not in {tid for _, tid in calls}
    lines = [r.getMessage() for r in caplog.records
             if "malloc_trim" in r.getMessage()]
    assert len(lines) >= 3
    assert lines[0].startswith("RELAY gc: malloc_trim ")
    assert lines[0].endswith(" ms, RSS 200 -> 150 MB")


@pytest.mark.skipif(relay._malloc_trim_fn() is None,
                    reason="no glibc malloc_trim")
def test_malloc_trim_is_glibcs():
    assert relay._malloc_trim_fn()(0) in (0, 1)


def test_malloc_trim_flag():
    assert relay.parse_args(["--malloc-trim", "300"]).malloc_trim == 300
    assert relay.parse_args([]).malloc_trim == 0


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_sessions_frozen_while_open_are_freed_at_close(
        use_quic, monkeypatch):
    with Collector() as c:
        async with _relay(c, monkeypatch, use_quic, serve=True,
                          mode="publish", interval=0.2) as (_, connect):
            try:
                async with connect(True) as a, connect(True) as b:
                    viewers = [await _Viewer(s).follow() for s in (a, b)]
                    await _until(lambda: all(len(v.reports) >= 2
                                             for v in viewers)
                                 and len(_client_reports(c)) >= 2)
                    ends = [weakref.ref(s) for s in connect.server._live]
                    assert len(ends) == 2
                    gc.freeze()
                await _until(lambda: not relay._sessions, 5.0)
                # Reference counting alone frees them: no GC pass runs.
                await _until(lambda: all(r() is None for r in ends), 5.0)
            finally:
                gc.unfreeze()
