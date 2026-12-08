"""cancel_fetch() on a fill (d22 §3.4.1), its stream open or not: the
publisher, or the relay, stops sending it; the subscription and the other
track's fill go on."""
import asyncio
import contextlib

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.messages.params import D20ParamType, LocationFilter
from aiomoqt.protocol import _MOQTSessionMixin
from aiomoqt.server import MOQTServer
from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.track import PublishedTrack
from aiomoqt.types import MOQTMessageType, ParamType

pytestmark = requires_certs

_NS = "fill/cancel"
_NAMES = ("a", "b")
_GROUP = 100
_FILL = {D20ParamType.FILL_PARAMETERS: {
    ParamType.LOCATION_FILTER: LocationFilter.relative(2)}}
_CASES = [(draft, quic, hop) for draft in (20, 22) for quic in (True, False)
          for hop in ("publisher", "relay")]
_PARAMS = pytest.mark.parametrize("draft, use_quic, hop", _CASES, ids=[
    f"d{d}-{'quic' if q else 'wt'}-{h}" for d, q, h in _CASES])


class _Rx:
    """A subscriber to both tracks: live objects by track, fill objects by
    Request ID."""

    def __init__(self):
        self.session = None
        self.live = dict.fromkeys(_NAMES, 0)
        self.filled: dict = {}

    def on_fill(self, _obj, _size, _us, rid):
        self.filled[rid] = self.filled.get(rid, 0) + 1

    async def subscribe(self, name, **kw):
        def on_object(*_):
            self.live[name] += 1
        ok = await self.session.subscribe(
            _NS, name, on_object=on_object, wait_response=True,
            parameters=dict(_FILL), **kw)
        return ok.request_id


@contextlib.asynccontextmanager
async def _path(monkeypatch, port, draft, use_quic, hop):
    """A subscriber whose fills take 5 ms an object; `serving` gets the
    session and stream of each."""
    serving: dict = {}
    write = _MOQTSessionMixin.stream_write_drain

    async def paced(self, stream_id, data, *args, **kw):
        rid = next((r for r, s in (self._served_fetch_streams or {}).items()
                    if s == stream_id), None)
        if rid is not None:
            serving[rid] = self
            await asyncio.sleep(0.005)
        return await write(self, stream_id, data, *args, **kw)
    monkeypatch.setattr(_MOQTSessionMixin, "stream_write_drain", paced)
    for table in (relay._announced, relay._announce_requests, relay._tracks,
                  relay._track_subs, relay._ns_subs):
        table.clear()
    rx = _Rx()
    if hop == "relay":
        server = relay._build_server("localhost", port, CERT, KEY,
                                     use_quic=use_quic, draft=draft)
    else:
        server = MOQTServer(host="localhost", port=port, certificate=CERT,
                            private_key=KEY, path="/", use_quic=use_quic,
                            supported_drafts=draft)

        async def announced(session, msg):
            rx.session = session
            session.publish_namespace_ok(msg)
        server.register_handler(MOQTMessageType.PUBLISH_NAMESPACE, announced)
    handle = await server.serve()
    try:
        async with contextlib.AsyncExitStack() as stack:
            async def connect():
                client = MOQTClient("localhost", port, path="/",
                                    use_quic=use_quic, verify_tls=False,
                                    supported_drafts=draft)
                s = await stack.enter_async_context(client.connect())
                await s.client_session_init()
                return s
            pub = await connect()
            for name in _NAMES:
                track = PublishedTrack(pub, namespace=_NS, trackname=name,
                                       object_size=100, group_size=_GROUP,
                                       rate=100, fetch_history_bytes=1 << 20)
                track.prefill(3)
                track.attach()
            await pub.publish_namespace(namespace=_NS, wait_response=True)
            if hop == "relay":
                rx.session = await connect()
            rx.session.on_fetch_object = rx.on_fill
            yield rx, serving
    finally:
        handle.close()


async def _until(cond, what, timeout=8.0):
    try:
        async with asyncio.timeout(timeout):
            while not cond():
                await asyncio.sleep(0.01)
    except TimeoutError:
        pytest.fail(f"timed out: {what}")


def _port(case, draft, use_quic, hop):
    return 42900 + 8 * case + _CASES.index((draft, use_quic, hop))


@_PARAMS
async def test_a_fill_is_stopped_and_nothing_else(monkeypatch, draft,
                                                  use_quic, hop):
    async with _path(monkeypatch, _port(0, draft, use_quic, hop), draft,
                     use_quic, hop) as (rx, serving):
        a, b = [await rx.subscribe(n) for n in _NAMES]
        await _until(lambda: rx.filled.get(a, 0) >= 5, "fill")
        assert rx.session.cancel_fetch(a)
        assert not rx.session.cancel_fetch(a)
        got = rx.filled[a]
        assert not await rx.session.await_fetch_done(a, timeout=0.1)
        await _until(lambda: a not in serving[a]._served_fetch_streams,
                     "the sender stops", 2)
        assert await rx.session.await_fetch_done(b, timeout=10)
        assert not rx.session.cancel_fetch(b)
        assert rx.filled[a] == got < _GROUP < rx.filled[b], rx.filled
        live = dict(rx.live)
        await _until(lambda: all(rx.live[n] > live[n] + 10 for n in live),
                     "live after the cancel")


@_PARAMS
async def test_a_fill_is_cancelled_before_its_stream_opens(
        monkeypatch, draft, use_quic, hop):
    async with _path(monkeypatch, _port(1, draft, use_quic, hop), draft,
                     use_quic, hop) as (rx, _serving):
        cancelled = []
        a = await rx.subscribe("a", on_sent=lambda rid: cancelled.append(
            rx.session.cancel_fetch(rid)))
        b = await rx.subscribe("b")
        assert cancelled == [True]
        assert await rx.session.await_fetch_done(b, timeout=10)
        assert a not in rx.filled and rx.filled[b] > _GROUP
        await _until(lambda: all(n > 10 for n in rx.live.values()), "live")
