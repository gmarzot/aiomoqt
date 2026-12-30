"""A client's closed session, an ended track and a refused PUBLISH are
freed by reference counting alone, leaving no cyclic garbage: sessions
serving or PUBLISHing their `.session/analytics`, closed by the server or
by the client; a catalog route's analytics reporter that ends, then its
session closes; a track whose PUBLISH is refused; a producing track ended
while its session stays up. Raw QUIC and WT."""
import asyncio
import contextlib
import gc
import weakref
from collections import Counter

import pytest

from aiomoqt.media.analytics import AnalyticsReporter
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.tools.relay_client_reports import PUBLISH, SUBSCRIBE
from aiomoqt.track import PublishedTrack, SubscribedTrack
from aiomoqt.types import MOQTRequestError

from aiomoqt.tests._certs import requires_certs
from aiomoqt.tests._otlp import Collector
from aiomoqt.tests.test_analytics_behaviours import (
    _CollectionPoint, _dial, _session_sets,
)
from aiomoqt.tests.test_relay_client_reports import _client_reports, _relay
from aiomoqt.tests.test_relay_otlp import _until

_TRANSPORTS = pytest.mark.parametrize("use_quic", [True, False],
                                      ids=["quic", "wt"])


@contextlib.asynccontextmanager
async def _cycles(garbage):
    """The GC off for the block; the types of what it leaves only in
    cycles counted into `garbage`."""
    gc.collect()
    gc.disable()
    try:
        yield
        await asyncio.sleep(0.3)
        gc.set_debug(gc.DEBUG_SAVEALL)
        gc.collect()
        garbage.update(type(o).__qualname__ for o in gc.garbage)
    finally:
        gc.set_debug(0)
        gc.garbage.clear()
        gc.enable()


async def _alive(refs, timeout=3.0):
    """The types of `refs` still alive after up to `timeout` s."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while any(r() is not None for r in refs) and loop.time() < deadline:
        await asyncio.sleep(0.02)
    return [type(r()).__qualname__ for r in refs if r() is not None]


async def _follow(session):
    """The server's reports to `session`, in a list that takes each. A
    plain callback: the test makes no cycle of its own."""
    got = []

    def on(msg, *_):
        if msg.payload:
            got.append(bytes(msg.payload))
    await SubscribedTrack(session, ".session", "analytics",
                          on_object=on).subscribe(timeout=5)
    return got


@requires_certs
@_TRANSPORTS
@pytest.mark.parametrize("mode", [SUBSCRIBE, PUBLISH])
@pytest.mark.parametrize("closer", ["server", "client"])
async def test_closed_analytics_sessions(closer, mode, use_quic,
                                         monkeypatch):
    """Two clients serve (the relay SUBSCRIBEs) or PUBLISH (at its
    request) their `.session/analytics`; the relay closes both sessions,
    or each client its own. Both ends of each are freed."""
    garbage = Counter()
    with Collector() as c:
        async with _relay(c, monkeypatch, use_quic, serve=True, mode=mode,
                          interval=0.2) as (_, connect):
            async with _cycles(garbage):
                async with connect(True) as a, connect(True) as b:
                    clients = [a, b]
                    got = [await _follow(s) for s in clients]
                    await _until(lambda: all(len(g) >= 2 for g in got)
                                 and len(_client_reports(c)) >= 2)
                    slot = ("_analytics_offer" if mode == PUBLISH
                            else "_analytics_track")
                    assert all(getattr(s, slot) is not None
                               for s in clients)
                    refs = [weakref.ref(x) for s in clients
                            for x in (s, getattr(s, slot))]
                    refs += map(weakref.ref, connect.server._live)
                    if closer == "server":
                        await connect.server.close_sessions(timeout=1.0)
                        await _until(lambda ss=clients: all(
                            s._close_err is not None for s in ss), 5.0)
                    del clients, a, b
                await _until(lambda: not relay._sessions, 5.0)
                alive = await _alive(refs)
    assert not garbage, garbage.most_common(12)
    assert not alive


@requires_certs
@_TRANSPORTS
async def test_an_ended_reporter_then_its_session(use_quic):
    """A catalog route's reporter, forwarded by its collection point,
    ends with its final report and PUBLISH_DONE; then its session
    closes."""
    garbage = Counter()
    async with _CollectionPoint(use_quic) as point:
        async with _cycles(garbage):
            async with _dial(point.url, use_quic) as s:
                r = AnalyticsReporter(s, "an/%reporterId%", "subscriber",
                                      _session_sets, track="one",
                                      interval_ms=500)
                await r.start()
                key = (r.namespace, "one")
                await _until(lambda: len(point.reports.get(key, ())) >= 2, 6)
                await r.finish()
                await s.wait_delivered()
                await _until(lambda: key in point.done, 3)
                refs = [weakref.ref(s), weakref.ref(r)]
                del r
            del s
            alive = await _alive(refs)
    assert not garbage, garbage.most_common(12)
    assert not alive


@requires_certs
@_TRANSPORTS
async def test_a_refused_publish(use_quic):
    """A track whose PUBLISH the peer refuses, the refusal read; then its
    session closes."""
    garbage = Counter()
    async with _CollectionPoint(use_quic, plan={"no": "refuse"}) as point:
        async with _cycles(garbage):
            async with _dial(point.url, use_quic) as s:
                track = PublishedTrack(s, namespace="an/x", trackname="no",
                                       object_size=64, group_size=4, rate=10)
                await track.publish()
                with pytest.raises(MOQTRequestError) as refused:
                    await track.answered(s, 3.0)
                assert refused.value.response is not None
                del refused
                refs = [weakref.ref(s), weakref.ref(track)]
                del track
            del s
            alive = await _alive(refs)
    assert not garbage, garbage.most_common(12)
    assert not alive


class _Producing(PublishedTrack):
    """Numbers an object every 20 ms until ended."""

    async def produce(self, out):
        group = 0
        while True:
            await out.write(group, 0, b"{}", group_start=True,
                            end_of_group=True)
            group += 1
            await asyncio.sleep(0.02)


@requires_certs
@_TRANSPORTS
async def test_a_producing_track_ended_while_its_session_stays_up(use_quic):
    """end() on a track its peer forwards: PUBLISH_DONE, its subscriber
    priority released, and once its session lets it go, the track is
    freed."""
    garbage = Counter()
    async with _CollectionPoint(use_quic) as point:
        async with _cycles(garbage):
            async with _dial(point.url, use_quic) as s:
                track = _Producing(s, namespace="an/x", trackname="made")
                await track.publish()
                key = ("an/x", "made")
                await _until(lambda: len(point.reports.get(key, ())) >= 3, 6)
                held = [sub for sub in track.subscriptions
                        if sub in (s._prio_holders or {})]
                assert held
                track.end()
                await track.wait_done(2.0)
                await _until(lambda: key in point.done, 3)
                assert not any(sub in (s._prio_holders or {})
                               for sub in held)
                del held
                s._detach_track(track)
                ref = weakref.ref(track)
                del track
                alive = await _alive([ref])
                assert s._close_err is None
    assert not garbage, garbage.most_common(12)
    assert not alive
