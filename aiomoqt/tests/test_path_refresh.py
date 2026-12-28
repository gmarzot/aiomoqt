"""Path figures taken for the report that carries them: aiopquic's
path_quality() returns the snapshot an earlier call asked for, so a
transport set waits, briefly, for the one its own call asks for."""
import asyncio
import contextlib
import time

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.media import analytics
from aiomoqt.server import MOQTServer
from aiomoqt.session_metrics import (PATH_REFRESH_BATCH, PATH_REFRESH_S,
                                     refresh_path_stats)

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._procs import free_udp_port

_TRANSPORTS = pytest.mark.parametrize("use_quic", [True, False],
                                      ids=["quic", "wt"])


class _Worker:
    """aiopquic's side: each read returns the snapshot held and asks for a
    new one, which lands `delay` reads later (never if None)."""

    def __init__(self, at=100, delay=1, log=None):
        self.at, self.delay, self.log = at, delay, log
        self.pending = None
        self.gone = False

    def _path_stats(self):
        if self.log is not None:
            self.log.append(self)
        if self.gone:
            return {}
        if self.pending == 0:
            self.at, self.pending = (self.at or 0) + 1000, None
        elif self.pending is not None:
            self.pending -= 1
        held = {} if self.at is None else {"time_us": self.at}
        if self.pending is None and self.delay is not None:
            self.pending = self.delay
        return held


async def test_waits_for_the_snapshot_it_asks_for():
    fast, slow = _Worker(delay=0), _Worker(delay=3)
    fresh = await refresh_path_stats([fast, slow])
    assert fresh[id(fast)] == fresh[id(slow)] == {"time_us": 1100}


async def test_a_first_snapshot_is_waited_for():
    w = _Worker(at=None, delay=1)
    assert (await refresh_path_stats([w]))[id(w)] == {"time_us": 1000}


async def test_a_snapshot_that_never_comes_keeps_the_one_held():
    w = _Worker(delay=None)
    t0 = time.monotonic()
    fresh = await refresh_path_stats([w])
    took = time.monotonic() - t0
    assert fresh[id(w)] == {"time_us": 100}
    assert PATH_REFRESH_S <= took < PATH_REFRESH_S + 0.05


async def test_a_closed_connection_keeps_the_snapshot_held():
    w = _Worker(delay=5)
    task = asyncio.ensure_future(refresh_path_stats([w]))
    await asyncio.sleep(0)
    w.gone = True
    assert (await task)[id(w)] == {"time_us": 100}


async def test_a_failing_read_costs_only_its_session():
    class _Broken:
        def _path_stats(self):
            raise RuntimeError("broken")
    broken, w = _Broken(), _Worker(delay=0)
    fresh = await refresh_path_stats([broken, w])
    assert id(broken) not in fresh and fresh[id(w)] == {"time_us": 1100}


async def test_requests_go_out_a_batch_at_a_time():
    log = []
    workers = [_Worker(delay=0, log=log) for _ in range(PATH_REFRESH_BATCH
                                                         + 10)]
    fresh = await refresh_path_stats(workers)
    assert all(fresh[id(w)]["time_us"] == 1100 for w in workers)
    # The next batch's first request follows the last answer of this one.
    first = log.index(workers[PATH_REFRESH_BATCH])
    assert set(log[:first]) == set(workers[:PATH_REFRESH_BATCH])
    assert len(log[:first]) == 2 * PATH_REFRESH_BATCH


@contextlib.asynccontextmanager
async def _pair(use_quic):
    port = free_udp_port()
    server = MOQTServer("127.0.0.1", port, CERT, KEY, use_quic=use_quic)
    arrived = asyncio.Queue()
    server.register_session_handler(arrived.put_nowait)
    handle = await server.serve()
    try:
        client = MOQTClient("127.0.0.1", port, path="/", use_quic=use_quic,
                            verify_tls=False)
        async with client.connect() as s:
            await s.client_session_init(timeout=5)
            yield s, await asyncio.wait_for(arrived.get(), 5)
    finally:
        handle.close()


@requires_certs
@_TRANSPORTS
async def test_a_transport_set_has_figures_taken_for_it(use_quic):
    """Both ends: without a refresh the transport set holds the figures an
    earlier read asked for; after one, figures taken just before."""
    async with _pair(use_quic) as ends:
        for end in ends:
            sets = analytics.SessionSets(end, 1)
            end._path_stats()
            await asyncio.sleep(0.5)
            now = int(time.time() * 1000)
            held = sets(now)[1]["timestamp"]
            assert 450 <= now - held <= 700, (now, held)
            await asyncio.sleep(0.5)
            await sets.refresh()
            now = int(time.time() * 1000)
            fresh = sets(now)[1]["timestamp"]
            assert 0 <= now - fresh <= 50, (now, fresh)
