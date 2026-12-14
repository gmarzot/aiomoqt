"""A refused FETCH settles its done-future: await_fetch_done() returns
False at once and the session keeps no entry for it. Two tracks on one
session, d18, raw QUIC and WebTransport."""
import asyncio
import contextlib
import time

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.types import MOQTRequestError

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._procs import free_udp_port


def _clear():
    for table in (relay._announced, relay._announce_requests, relay._tracks,
                  relay._sessions, relay._catalogs):
        table.clear()
    relay._ns_subs.clear()
    relay._track_subs.clear()


@pytest.fixture
def relay_tables():
    _clear()
    yield
    _clear()


@requires_certs
@pytest.mark.parametrize('use_quic', [True, False], ids=['quic', 'wt'])
async def test_refused_fetch_done_at_once(relay_tables, use_quic):
    port = free_udp_port()
    server = relay._build_server("127.0.0.1", port, CERT, KEY,
                                 use_quic=use_quic, draft=18)
    handle = await server.serve()
    try:
        async with contextlib.AsyncExitStack() as stack:
            client = MOQTClient("127.0.0.1", port, path="/",
                                use_quic=use_quic, verify_tls=False,
                                supported_drafts=18)
            s = await stack.enter_async_context(client.connect())
            await s.client_session_init()
            sent = [s.fetch("refused/ns", name, start_group=0,
                            end_group=1) for name in ("a", "b")]
            replies = await asyncio.gather(*(
                s._await_response(m.request_id) for m in sent),
                return_exceptions=True)
            assert all(isinstance(r, MOQTRequestError)
                       and r.error_code != 2 for r in replies), replies
            t0 = time.monotonic()
            done = await asyncio.gather(*(
                s.await_fetch_done(m.request_id, timeout=5) for m in sent))
            assert done == [False, False]
            assert time.monotonic() - t0 < 0.5
            ids = {m.request_id for m in sent}
            assert not ids & set(s._fetch_done_futures)
            assert not ids & set(s._pending_requests)
    finally:
        handle.close()
