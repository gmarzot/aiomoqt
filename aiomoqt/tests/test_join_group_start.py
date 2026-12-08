"""The start of the open group on a join: at its subscription's priority its
fill or joining FETCH goes ahead of that track's live streams, in the
track's own turn, so another track's are not held up; with one of its own
it goes by that. cancel_fetch() stops a fill and leaves the subscription;
MsftsTrackSubscriber gives a fill up once its rate shows it will be late.
Two tracks per session, from a publisher and through the relay."""
import asyncio
import contextlib

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.media import msfts
from aiomoqt.messages.params import D20ParamType, LocationFilter
from aiomoqt.protocol import _MOQTSessionMixin
from aiomoqt.server import MOQTServer
from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests.test_msfts_fill import (
    _PCR_S, _FillSession, _live, _obj, _ok, _settle, _sub, _ts_object,
)
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.track import PublishedTrack
from aiomoqt.types import GroupOrder, MOQTMessageType, ParamType

_NS = "relay/start"
_NAMES = ("a", "b")
_GROUP = 100
_FILL = D20ParamType.FILL_PARAMETERS
_PRIO = ParamType.SUBSCRIBER_PRIORITY
_START = {ParamType.LOCATION_FILTER: LocationFilter.relative(2)}
_TRANSPORTS = pytest.mark.parametrize("use_quic", [True, False],
                                      ids=["quic", "wt"])
_HOPS = pytest.mark.parametrize("hop", ["publisher", "relay"])


def _port(case, draft, use_quic, hop):
    return (42700 + 12 * case + 4 * [18, 20, 22].index(draft)
            + 2 * (hop == "relay") + (not use_quic))


class _Path:
    """`rx` subscribes to both tracks; `bands` and `chains` have the latest
    band, and the chain and rank, of each stream and `fetches` the (session,
    stream) that serves each of its Request IDs, every object of which
    takes 5 ms."""

    def __init__(self, monkeypatch):
        self.rx = None
        self.live = dict.fromkeys(_NAMES, 0)
        self.got: dict = {}
        self.bands: dict = {}
        self.chains: dict = {}
        self.fetches: dict = {}
        path = self
        orig_set = _MOQTSessionMixin.set_stream_priority
        orig_chain = _MOQTSessionMixin.set_stream_chain
        orig_write = _MOQTSessionMixin.stream_write_drain

        def spy_set(self, stream_id, priority):
            path.bands[self, stream_id] = priority
            return orig_set(self, stream_id, priority)

        def spy_chain(self, stream_id, chain, order):
            path.chains[self, stream_id] = (chain, order)
            return orig_chain(self, stream_id, chain, order)

        async def paced(self, stream_id, data, *args, **kw):
            rid = next((r for r, s in (self._served_fetch_streams or {}).items()
                        if s == stream_id), None)
            if rid is not None and path.serves(self):
                path.fetches[rid] = (self, stream_id)
                await asyncio.sleep(0.005)
            return await orig_write(self, stream_id, data, *args, **kw)
        monkeypatch.setattr(_MOQTSessionMixin, "set_stream_priority", spy_set)
        monkeypatch.setattr(_MOQTSessionMixin, "set_stream_chain", spy_chain)
        monkeypatch.setattr(_MOQTSessionMixin, "stream_write_drain", paced)

    def serves(self, session):
        """`session` is the far end of `rx`, not a relay's upstream."""
        return session is not self.rx and session is not self.upstream

    upstream = None

    def band(self, request_id):
        return self.bands[self.fetches[request_id]]

    def chain(self, request_id):
        return self.chains.get(self.fetches[request_id])

    def table(self, priority=128):
        session = next(iter(self.fetches.values()))[0]
        return session.band_table(priority, session.stream_scheduling
                                  or relay.STREAM_SCHEDULING)

    async def subscribe(self, name, **kw):
        def on_object(*_):
            self.live[name] += 1
        return await self.rx.subscribe(_NS, name, on_object=on_object,
                                       wait_response=True, **kw)


@contextlib.asynccontextmanager
async def _path(monkeypatch, port, draft, use_quic, hop):
    for table in (relay._announced, relay._announce_requests, relay._tracks,
                  relay._track_subs, relay._ns_subs):
        table.clear()
    path = _Path(monkeypatch)
    if hop == "relay":
        server = relay._build_server("localhost", port, CERT, KEY,
                                     use_quic=use_quic, draft=draft)
    else:
        server = MOQTServer(host="localhost", port=port, certificate=CERT,
                            private_key=KEY, path="/", use_quic=use_quic,
                            supported_drafts=draft)

        async def announced(session, msg):
            path.rx = session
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
                path.upstream = pub
                path.rx = await connect()
            path.rx.on_fetch_object = (
                lambda _o, _n, _t, rid: path.got.__setitem__(
                    rid, path.got.get(rid, 0) + 1))
            yield path
    finally:
        handle.close()


async def _until(cond, what, timeout=8.0):
    try:
        async with asyncio.timeout(timeout):
            while not cond():
                await asyncio.sleep(0.01)
    except TimeoutError:
        pytest.fail(f"timed out: {what}")


def _ahead(ok):
    """The rank before the open group's in its track's chain."""
    return ok.track_alias + 1, ok.largest_group_id - 1


@requires_certs
@_HOPS
@_TRANSPORTS
@pytest.mark.parametrize("draft", [20, 22])
async def test_a_fill_goes_ahead_of_its_track_s_live(monkeypatch, draft,
                                                     use_quic, hop):
    async with _path(monkeypatch, _port(0, draft, use_quic, hop), draft,
                     use_quic, hop) as path:
        ok = await path.subscribe("a", parameters={_FILL: _START})
        a = ok.request_id
        b = (await path.subscribe("b", parameters={
            _FILL: {**_START, _PRIO: 127}})).request_id
        await _until(lambda: path.got.get(a) and path.got.get(b), "fills")
        assert path.chain(a) == _ahead(ok)
        assert path.band(a) == path.table()[128]
        # Its own subscriber priority: ahead of both tracks, in no chain.
        assert path.chain(b) is None and path.band(b) < min(path.table())
        await path.rx.request_update(a, parameters={_PRIO: 200},
                                     wait_response=True)
        moved = path.table(200)[128]
        assert path.band(a) == moved > path.table()[128], path.bands
        assert path.band(b) < min(path.table())
        for rid in (a, b):
            assert await path.rx.await_fetch_done(rid, timeout=10)
        # With the fills gone the two live priorities remain.
        await _until(lambda: path.table(200)[128] != moved, "ranks")


@requires_certs
@_HOPS
@_TRANSPORTS
async def test_a_descending_fill_is_not_put_first(monkeypatch, use_quic, hop):
    async with _path(monkeypatch, _port(1, 22, use_quic, hop), 22, use_quic,
                     hop) as path:
        fill = {**_START, ParamType.GROUP_ORDER: GroupOrder.DESCENDING}
        rids = [(await path.subscribe(n, parameters={_FILL: fill})).request_id
                for n in _NAMES]
        await _until(lambda: all(path.got.get(r) for r in rids), "fills")
        assert {path.band(r) for r in rids} == {path.table()[128]}
        assert {path.chain(r) for r in rids} == {None}


@requires_certs
@_HOPS
@_TRANSPORTS
@pytest.mark.parametrize("prio", [None, 127, 129])
async def test_a_joining_fetch_goes_by_its_priority(monkeypatch, use_quic,
                                                    hop, prio):
    """At its subscription's, ahead of that track's live."""
    case = 4 + [None, 127, 129].index(prio)
    async with _path(monkeypatch, _port(case, 18, use_quic, hop), 18,
                     use_quic, hop) as path:
        await path.subscribe("b")
        ok = await path.subscribe("a")
        rid = path.rx.joining_fetch(ok.request_id, joining_start=1,
                                    subscriber_priority=prio).request_id
        await _until(lambda: path.got.get(rid), "FETCH")
        assert path.chain(rid) == (None if prio else _ahead(ok))
        band, live = path.band(rid), path.table()
        if prio is None:
            assert band == live[128]
        elif prio == 127:
            assert band < min(live)
        else:
            assert band > max(live)
        assert await path.rx.await_fetch_done(rid, timeout=10)


@requires_certs
@_HOPS
@_TRANSPORTS
@pytest.mark.parametrize("draft", [20, 22])
async def test_cancel_fetch_stops_a_fill_only(monkeypatch, draft, use_quic,
                                              hop):
    async with _path(monkeypatch, _port(2, draft, use_quic, hop), draft,
                     use_quic, hop) as path:
        a, b = [(await path.subscribe(n, parameters={_FILL: _START}))
                .request_id for n in _NAMES]
        await _until(lambda: path.got.get(a, 0) >= 5, "fill")
        assert path.rx.cancel_fetch(a)
        assert not path.rx.cancel_fetch(a)
        got = path.got[a]
        assert not await path.rx.await_fetch_done(a, timeout=0.1)
        server, sid = path.fetches[a]
        await _until(lambda: a not in server._served_fetch_streams, "stop", 2)
        assert await path.rx.await_fetch_done(b, timeout=10)
        assert not path.rx.cancel_fetch(b)
        assert path.got[a] == got < _GROUP < path.got[b], path.got
        live = dict(path.live)
        await _until(lambda: all(path.live[n] > live[n] + 10 for n in live),
                     "live after the cancel")


@requires_certs
@_HOPS
@_TRANSPORTS
async def test_a_fill_is_cancelled_before_its_stream_opens(monkeypatch,
                                                           use_quic, hop):
    async with _path(monkeypatch, _port(3, 22, use_quic, hop), 22, use_quic,
                     hop) as path:
        cancelled = []
        a = (await path.subscribe(
            "a", parameters={_FILL: _START},
            on_sent=lambda rid: cancelled.append(path.rx.cancel_fetch(rid))
        )).request_id
        b = (await path.subscribe("b", parameters={_FILL: _START})).request_id
        assert cancelled == [True]
        assert await path.rx.await_fetch_done(b, timeout=10)
        assert a not in path.got and path.got[b] > _GROUP
        await _until(lambda: all(n > 10 for n in path.live.values()), "live")


@pytest.mark.parametrize("flights, largest, kept", [
    # 4 objects, and four round trips left: 8 + 16 + 32 + 64 at most.
    ([4, 1], 110, True),
    ([4, 1], 130, False),
    # 8 objects a round trip, five in all: the growth expected wears off.
    ([8, 8, 8, 1], 38, True),
    ([8, 8, 8, 1], 50, False),
    # A stall: the best round trip counts, not the last.
    ([8, 1, 1], 40, True),
], ids=["can double", "cannot double", "steady in time", "steady late",
        "stalled"])
async def test_a_fill_that_will_be_late_is_given_up_at_once(
        monkeypatch, flights, largest, kept):
    now = [1000.0]
    monkeypatch.setattr(msfts, "_loop_time", lambda: now[0])
    monkeypatch.setattr(msfts, "_srtt_s", lambda _s: 0.1)
    s, out = _FillSession(18), []
    sub = _sub(s, out)
    sub.playout, sub.fill_limit_s = True, 0.5
    sub._fill_start(_ok(3, largest))
    rid, cb = next(iter(s.handlers.items()))
    o = 0
    for n in flights:
        for _ in range(n):
            cb(_obj(3, o, _ts_object(1, pcr=100 * _PCR_S)), 1316, 0, rid)
            o += 1
        now[0] += 0.101
    assert s.cancelled == ([] if kept else [rid])
    # Nothing of a fill given up goes out; live does, at once.
    for k in (1, 2):
        _live(sub, 3, largest + k, _ts_object(2, pcr=101 * _PCR_S + k))
    assert [k for _, k, _ in out] == (list(range(o)) if kept
                                      else [largest + 1, largest + 2])
    _settle()


async def test_a_short_round_trip_is_not_judged_by_a_few_ms(monkeypatch):
    """A 1 ms round trip, 300 ms: a slow first 30 ms is no verdict."""
    now = [1000.0]
    monkeypatch.setattr(msfts, "_loop_time", lambda: now[0])
    monkeypatch.setattr(msfts, "_srtt_s", lambda _s: 0.001)
    s = _FillSession(18)
    sub = _sub(s, [])
    sub.playout, sub.fill_limit_s = True, 0.3
    sub._fill_start(_ok(3, 2000))
    rid, cb = next(iter(s.handlers.items()))
    for o in range(12):
        cb(_obj(3, o, _ts_object(1)), 1316, 0, rid)
        now[0] += 0.005
    assert s.cancelled == []
    _settle()


async def test_the_fill_budget_starts_with_the_first_object(monkeypatch):
    """Nothing comes for longer than the limit, then the fill does."""
    s, out = _FillSession(18), []
    sub = _sub(s, out)
    sub.playout, sub.fill_limit_s = True, 0.1
    sub._fill_start(_ok(3, 1))
    await asyncio.sleep(0.2)
    rid, cb = next(iter(s.handlers.items()))
    for o in range(2):
        cb(_obj(3, o, _ts_object(1, pcr=100 * _PCR_S + o)), 1316, 0, rid)
    assert s.cancelled == [] and sub._fill_due is not None
    _live(sub, 3, 2, _ts_object(2, pcr=100 * _PCR_S + 2))
    assert [k for _, k, _ in out] == [0, 1, 2]
    await asyncio.sleep(0.15)
    assert s.cancelled == [rid]
    _settle()
