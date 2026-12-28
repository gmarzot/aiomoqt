"""Sessions with session analytics on both sides leave no cyclic garbage
when they close: the relay's reports to each client and each client's
reports to the relay stop, and their sessions are freed, without a GC
pass. Two sessions on one relay; raw QUIC and WT."""
import asyncio
import gc
from collections import Counter

import pytest

from aiomoqt.session_analytics import AnalyticsTrack
from aiomoqt.tools import moq_interop_relay as relay

from aiomoqt.tests._certs import requires_certs
from aiomoqt.tests._otlp import Collector
from aiomoqt.tests.test_relay_client_reports import _client_reports, _relay
from aiomoqt.tests.test_relay_otlp import _until
from aiomoqt.tests.test_session_analytics import _Viewer


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_closed_analytics_sessions_leave_no_cyclic_garbage(
        use_quic, monkeypatch):
    garbage = Counter()
    with Collector() as c:
        async with _relay(c, monkeypatch, use_quic, serve=True,
                          mode="publish", interval=0.2) as (_, connect):
            gc.collect()
            gc.disable()
            try:
                async with connect(True) as a, connect(True) as b:
                    viewers = [await _Viewer(s).follow() for s in (a, b)]
                    await _until(lambda: all(len(v.reports) >= 2
                                             for v in viewers)
                                 and len(_client_reports(c)) >= 2)
                    assert all(isinstance(s._analytics_offer, AnalyticsTrack)
                               for s in (a, b))
                # The relay ends its side of both sessions.
                await _until(lambda: not relay._sessions, 5.0)
                await asyncio.sleep(0.3)
                gc.set_debug(gc.DEBUG_SAVEALL)
                gc.collect()
                garbage = Counter(type(o).__qualname__ for o in gc.garbage)
            finally:
                gc.set_debug(0)
                gc.garbage.clear()
                gc.enable()
    assert not garbage, garbage.most_common(12)
