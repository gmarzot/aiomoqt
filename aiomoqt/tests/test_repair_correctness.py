"""Receiver repair that only asks for what can still arrive in time:
no repair after a DELIVERY_TIMEOUT reset, live groups never held behind
a repair, the RTT gate, repair state keyed by (session, Request ID)
across an HA switch, FETCH streams banded below live on the publisher,
and the arrival log's src and rx_ns. MSFTS and LOC; fakes first, then
sessions over raw QUIC and WebTransport at d18 and d22."""
import asyncio
import contextlib
import json
import logging
import time
from types import SimpleNamespace

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.media.broadcast import _LocRepair
from aiomoqt.media.loc import LocTrackSubscriber
from aiomoqt.media.msfts import HOLD_S, MsftsTrackSubscriber, TS_PACKET
from aiomoqt.protocol import _MOQTSessionMixin
from aiomoqt.server import MOQTServer
from aiomoqt.track import PublishedTrack
from aiomoqt.types import (
    MOQTMessageType, STREAM_BAND_DATA_FLOOR, StreamResetCode,
    stream_band_table,
)
from aiomoqt.tests._certs import CERT, KEY, requires_certs

DT = StreamResetCode.DELIVERY_TIMEOUT


# -- fakes ---------------------------------------------------------------------

class _Session:
    """fetch() / await_fetch_done() / cancel_fetch() without I/O. Request
    IDs count from `first` by 2, as a session's own do, so two of these
    collide; `rtt_us` is the smoothed RTT path stats report."""

    def __init__(self, first=1, rtt_us=None):
        self.fetches = []
        self.cancelled = []
        self.done = {}
        self._next = first
        self.rtt_us = rtt_us

    def fetch(self, namespace, track, **kw):
        rid = self._next
        self._next += 2
        self.fetches.append(dict(kw, request_id=rid,
                                 at=asyncio.get_running_loop().time()))
        self.done[rid] = asyncio.get_running_loop().create_future()
        return SimpleNamespace(request_id=rid)

    async def await_fetch_done(self, request_id, timeout=None):
        try:
            return await asyncio.wait_for(asyncio.shield(
                self.done[request_id]), timeout)
        except asyncio.TimeoutError:
            return False

    def finish(self, request_id, clean=True):
        fut = self.done[request_id]
        if not fut.done():
            fut.set_result(clean)

    def cancel_fetch(self, request_id):
        self.cancelled.append(request_id)
        self.finish(request_id, False)
        return True

    def _path_stats(self):
        return {} if self.rtt_us is None else {'rtt': self.rtt_us}

    def spans(self):
        return [(f['start_group'], f['start_object'], f['end_group'],
                 f['end_object']) for f in self.fetches]


def _payload(g, o):
    return b'\x47' + bytes([g, o]) + bytes(TS_PACKET - 3)


def _obj(g, o):
    return SimpleNamespace(group_id=g, object_id=o, subgroup_id=0,
                           status=None, extensions=None,
                           payload=_payload(g, o))


def _msfts(session, repair_s=5.0):
    got = []
    sub = MsftsTrackSubscriber(session, 'ns', 't', repair_s=repair_s,
                               on_frame=lambda f, g, o: got.append(
                                   (g, o, f.src)))
    return sub, got


def _loc(session, repair_s=5.0):
    got = []
    track = LocTrackSubscriber(session, 'ns', 't',
                               on_frame=lambda f, g, o: got.append((g, o)))
    return _LocRepair(track, repair_s), got


def _live(sub, g, o):
    sub._on_object(_obj(g, o), TS_PACKET, 1_000, g, 0)


def _fetched(sub, session, request_id, g, o):
    sub._on_fetch_object(session, _obj(g, o), TS_PACKET, 2_000, request_id)


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


def _cancel_tasks():
    for t in asyncio.all_tasks() - {asyncio.current_task()}:
        t.cancel()


# -- 1: no repair after a DELIVERY_TIMEOUT reset --------------------------------

async def test_delivery_timeout_reset_releases_the_group_unrepaired():
    s = _Session()
    sub, got = _msfts(s)
    for o in range(3):
        _live(sub, 0, o)
    sub._stream_ended(0, 0, clean=False, reset_code=DT)
    sub._stream_ended(1, 0, clean=False, reset_code=DT)   # before any object
    _live(sub, 2, 0)
    assert got[-1] == (2, 0, 'live')
    # Groups the publisher skips right after one are not repaired either.
    sub._stream_ended(2, 0, clean=False, reset_code=DT)
    _live(sub, 5, 0)
    assert got[-1] == (5, 0, 'live')
    assert s.fetches == [] and sub.repairs == sub.repairs_skipped == 0
    # A jump after a clean end, and another reset code, still repair.
    sub._stream_ended(5, 0, clean=True)
    _live(sub, 7, 0)
    sub._stream_ended(7, 0, clean=False,
                      reset_code=StreamResetCode.INTERNAL_ERROR)
    assert s.spans() == [(6, 0, 6, 0), (7, 1, 7, 0)]
    assert got[-1] == (5, 0, 'live')        # 7 waits for 6
    _cancel_tasks()


async def test_loc_delivery_timeout_reset_is_not_repaired():
    s = _Session()
    rep, got = _loc(s)
    for o in range(3):
        rep._on_object(_obj(0, o), TS_PACKET, 0, 0, 0)
    rep._stream_ended(0, 0, clean=False, reset_code=DT)
    assert s.fetches == [] and not rep._pending
    rep._stream_ended(0, 0, clean=False, reset_code=StreamResetCode.CANCELLED)
    assert s.spans() == [(0, 3, 0, 0)]
    _cancel_tasks()


# -- 2: live groups never held behind a repair ------------------------------------

async def test_live_after_a_reset_waits_only_its_own_hold():
    s = _Session()
    sub, got = _msfts(s)
    sub.order.hold_s = 0.2
    for o in range(2):
        _live(sub, 0, o)
    sub._stream_ended(0, 0, clean=False, reset_code=0)
    assert s.spans() == [(0, 2, 0, 0)]
    rid = s.fetches[0]['request_id']
    _fetched(sub, s, rid, 0, 2)            # in time: placed
    assert got[-1] == (0, 2, 'fetch') and sub.repaired == 1
    _live(sub, 1, 0)                       # waits for the rest of group 0
    _fetched(sub, s, rid, 0, 3)            # placed; not progress
    assert got[-1] == (0, 3, 'fetch') and sub.order.held == 1
    await asyncio.sleep(0.25)              # its hold, not the FETCH's 5 s
    assert got[-1] == (1, 0, 'live') and sub.order.skipped == 1
    assert len(s.fetches) == 1             # no stall FETCH for a repaired gap
    _fetched(sub, s, rid, 0, 4)            # too late: dropped
    assert sub.repairs_late == 1 and sub.repaired == 2
    s.finish(rid)
    await _settle()
    assert sub.repairs_expired == 0 and not sub._repairs
    assert [x[:2] for x in got] == [(0, 0), (0, 1), (0, 2), (0, 3), (1, 0)]


async def test_repaired_objects_after_the_order_passed_are_late():
    s = _Session()
    sub, got = _msfts(s)
    _live(sub, 0, 0)
    _live(sub, 0, 3)                       # 1 and 2 missing: held
    sub._repair(0, 1, 0, end_object=3)
    rid = s.fetches[0]['request_id']
    deadline = sub.order.deadline
    _fetched(sub, s, rid, 0, 1)
    assert sub.order.deadline == deadline  # a repair is not progress
    sub._release(sub.order.timeout(deadline))
    assert [x[:2] for x in got] == [(0, 0), (0, 1), (0, 3)]
    _fetched(sub, s, rid, 0, 2)
    assert (sub.repaired, sub.repairs_late) == (1, 1)
    s2 = _Session()
    sub2, _ = _msfts(s2)
    _live(sub2, 0, 0)
    _live(sub2, 1, 0)
    sub2._stream_ended(0, 0, clean=True)
    sub2._repair(0, 1, 0)                  # passed already: not sent
    assert s2.fetches == [] and sub2.repairs_skipped == 1
    sub2.order.push(0, 1, 'x', 0, fetched=True)
    assert sub2.repairs_late == 1
    _cancel_tasks()


async def test_a_stall_is_fetched_halfway_and_skipped_at_the_hold():
    s = _Session()
    sub, got = _msfts(s, repair_s=5.0)
    sub.order.hold_s = 0.2
    loop = asyncio.get_running_loop()
    _live(sub, 0, 0)
    t0 = loop.time()
    _live(sub, 0, 2)
    await asyncio.sleep(0.15)
    assert s.spans() == [(0, 1, 0, 2)]
    assert 0.09 <= s.fetches[0]['at'] - t0 < 0.15
    await asyncio.sleep(0.15)
    assert [x[:2] for x in got] == [(0, 0), (0, 2)]
    assert sub.order.skipped == 1
    _cancel_tasks()


# -- 3: the RTT gate ------------------------------------------------------------------

async def test_rtt_gate_skips_and_logs_once_per_group(caplog):
    s = _Session(rtt_us=int(HOLD_S * 2e6))
    sub, got = _msfts(s)
    caplog.set_level(logging.DEBUG, logger='aiomoqt.media.msfts')
    for o in range(2):
        _live(sub, 0, o)
    sub._stream_ended(0, 0, clean=False, reset_code=0)
    sub._repair(0, 2, 0)
    _live(sub, 1, 0)
    assert s.fetches == [] and sub.repairs_skipped == 2
    assert got[-1] == (1, 0, 'live')
    sub._stream_ended(1, 0, clean=False, reset_code=0)
    lines = [r for r in caplog.records if 'no repair from group' in r.message]
    assert len(lines) == 2 and all(r.levelno == logging.DEBUG for r in lines)
    s.rtt_us = 1_000
    sub._stream_ended(2, 0, clean=False, reset_code=0)
    assert s.spans() == [(2, 0, 2, 0)] and sub.repairs_skipped == 3
    _cancel_tasks()


async def test_rtt_gate_on_fallback_and_loc():
    slow, fast = _Session(rtt_us=10_000_000), _Session(rtt_us=1_000)
    sub, _ = _msfts(fast, repair_s=1.0)
    sub.repair_sources = lambda: [fast, slow]
    _live(sub, 0, 0)
    sub._stream_ended(0, 0, clean=False, reset_code=0)
    fast.finish(fast.fetches[0]['request_id'], False)
    await _settle()
    assert slow.fetches == [] and sub.repairs_expired == 1
    assert sub.repairs_skipped == 1
    rep, _ = _loc(slow, repair_s=1.0)
    rep._stream_ended(0, 0, clean=False, reset_code=0)
    assert slow.fetches == [] and rep.repairs_skipped == 1
    rep.session = fast
    rep._stream_ended(0, 0, clean=False, reset_code=0)
    assert fast.spans()[-1] == (0, 0, 0, 0)
    _cancel_tasks()


# -- 4: (session, Request ID) keys across an HA switch -----------------------------------

@pytest.mark.parametrize('first', ['a', 'b'])
async def test_msfts_repairs_on_two_sessions_with_one_request_id(first):
    a, b = _Session(), _Session()
    sub, got = _msfts(a)
    sub.repair_sources = lambda: [sub.session]
    _live(sub, 0, 0)
    _live(sub, 0, 1)
    _live(sub, 0, 5)
    sub._repair(0, 2, 0, end_object=4)
    sub.session = b                        # failover
    sub._repair(0, 4, 0, end_object=5)
    rid = a.fetches[0]['request_id']
    assert b.fetches[0]['request_id'] == rid
    assert set(sub._repairs) == {(a, rid), (b, rid)}
    order = [(a, ((0, 2), (0, 3))), (b, ((0, 4),))]
    if first == 'b':
        order.reverse()
    for s, objs in order:
        for g, o in objs:
            _fetched(sub, s, rid, g, o)
        s.finish(rid)
        await _settle()
    assert not sub._repairs and sub.repairs == 2
    assert sub.repaired == 3 and sub.repairs_expired == 0
    assert [x[:2] for x in got] == [(0, o) for o in range(6)]
    _cancel_tasks()


@pytest.mark.parametrize('first', ['a', 'b'])
async def test_loc_repairs_on_two_sessions_with_one_request_id(first):
    a, b = _Session(), _Session()
    rep, got = _loc(a)
    rep.repair_sources = lambda: [rep.session]
    rep._on_object(_obj(0, 0), 0, 0, 0, 0)
    rep._repair(0, 1, 0, end_object=3)
    rep.session = b
    rep._repair(0, 3, 0, end_object=5)
    rid = a.fetches[0]['request_id']
    assert b.fetches[0]['request_id'] == rid
    assert {f['subscriber_priority'] for f in a.fetches + b.fetches} == {129}
    order = [(a, (1, 2)), (b, (3, 4))]
    if first == 'b':
        order.reverse()
    for s, objs in order:
        for o in objs:
            rep._on_fetch_object(s, _obj(0, o), 0, 0, rid)
        s.finish(rid)
        await _settle()
    assert not rep._pending and rep.repaired == 4
    assert rep.repairs_expired == 0
    assert sorted(got) == [(0, o) for o in range(5)]
    _cancel_tasks()


async def test_loc_expired_repair_is_cancelled():
    s = _Session()
    rep, _ = _loc(s, repair_s=0.05)
    rep._repair(0, 0, 0)
    rid = s.fetches[0]['request_id']
    await asyncio.sleep(0.1)
    assert s.cancelled == [rid] and rep.repairs_expired == 1
    assert not rep._pending


# -- 5: FETCH bands against live, no I/O -----------------------------------------------------

class _BandSession(_MOQTSessionMixin):
    stream_scheduling = "round_robin"


def test_fetch_bands_rank_by_subscriber_priority_then_after_live():
    s = object.__new__(_BandSession)
    moved = []
    s.hold_subscriber_priority('live-a', 128, lambda: moved.append('a'))
    s.hold_subscriber_priority('live-b', 200, lambda: moved.append('b'))
    moved.clear()
    for prio in (0, 128, 129):
        s.hold_subscriber_priority(('fetch', prio), prio, fetch=True)
    assert set(moved) == {'a', 'b'}        # live moved for the FETCHes
    order = [s.band_table(0, fetch=True), s.band_table(128),
             s.band_table(128, fetch=True), s.band_table(129, fetch=True),
             s.band_table(200)]
    assert all(max(a) < min(b) for a, b in zip(order, order[1:]))
    assert s.data_stream_band(0, 129, fetch=True) > s.data_stream_band(255)
    for prio in (0, 128, 129):
        s.hold_subscriber_priority(('fetch', prio), None)
    assert max(s.band_table(128)) < min(s.band_table(200))
    # A lone FETCH keeps the publisher bands: nothing live to yield to.
    t = object.__new__(_BandSession)
    t.hold_subscriber_priority('f', 129, fetch=True)
    assert t.band_table(129, fetch=True) == stream_band_table(
        discipline="round_robin")


# -- sessions ---------------------------------------------------------------------------

_DRAFTS = [18, 22]
_TRANSPORTS = pytest.mark.parametrize("use_quic", [True, False],
                                      ids=["quic", "wt"])
_NS = "repaircorrect"
_NAMES = ("a", "b")
_GROUPS = 5
_PER_GROUP = 10
_LOST_GROUP = 2
_LOST_FROM = 4
_GROUP_GAP_S = 0.3


def _port(base, case, draft, use_quic):
    return base + 4 * case + 2 * _DRAFTS.index(draft) + (not use_quic)


class _Gapped(PublishedTrack):
    """Groups of _PER_GROUP objects 10 ms apart, each ended with its last
    object, _GROUP_GAP_S between groups. `payloads(g)` gives a group's."""

    payloads = staticmethod(
        lambda g: [_payload(g, o) for o in range(_PER_GROUP)])

    async def produce(self, out):
        for g in range(_GROUPS):
            for o, payload in enumerate(self.payloads(g)):
                await out.write(g, o, payload, group_start=o == 0,
                                end_of_group=o == _PER_GROUP - 1)
                await asyncio.sleep(0.01)
            await asyncio.sleep(_GROUP_GAP_S)


@contextlib.asynccontextmanager
async def _loopback(port, draft, use_quic, track_cls=_Gapped):
    """A publisher client with _NAMES tracks and the server-side session
    that subscribes to it."""
    server = MOQTServer(host="localhost", port=port, certificate=CERT,
                        private_key=KEY, path="/", use_quic=use_quic,
                        supported_drafts=draft)
    rx = {}

    async def on_publish_namespace(session, msg):
        rx["session"] = session
        session.publish_namespace_ok(msg)
    server.register_handler(MOQTMessageType.PUBLISH_NAMESPACE,
                            on_publish_namespace)
    handle = await server.serve()
    client = MOQTClient("localhost", port, path="/", use_quic=use_quic,
                        verify_tls=False, supported_drafts=draft)
    try:
        async with client.connect() as session:
            await session.client_session_init()
            tracks = {n: track_cls(session, _NS, n, object_size=TS_PACKET,
                                   fetch_history_bytes=1 << 20)
                      for n in _NAMES}
            for t in tracks.values():
                t.attach()
            await session.publish_namespace(namespace=_NS,
                                            wait_response=True)
            yield session, rx["session"], tracks
    finally:
        handle.close()


def _lose_tail(sub):
    """Drop the live objects of _LOST_GROUP from _LOST_FROM, and report
    that group's stream end as a reset (not DELIVERY_TIMEOUT)."""
    deliver = sub.on_object

    def on_object(msg, size, recv_us, group_id, subgroup_id):
        if group_id == _LOST_GROUP and msg.object_id >= _LOST_FROM:
            return
        deliver(msg, size, recv_us, group_id, subgroup_id)
    sub.on_object = on_object
    ended = sub._stream_ended

    def stream_ended(g, sg, clean=True, reset_code=0):
        if g == _LOST_GROUP and clean:
            clean, reset_code = False, StreamResetCode.INTERNAL_ERROR
        ended(g, sg, clean, reset_code)
    sub._stream_ended = stream_ended


def _pace_fetches(session, seconds, sids=None):
    """Delay each write of the FETCH streams `session` serves, noting
    their Request ID by stream ID in `sids`."""
    orig = session.stream_write_drain

    async def paced(sid, data, end_stream=False, **kw):
        rid = next((r for r, i in (session._served_fetch_streams or {}).items()
                    if i == sid), None)
        if rid is not None:
            if sids is not None:
                sids[sid] = rid
            await asyncio.sleep(seconds)
        return await orig(sid, data, end_stream=end_stream, **kw)
    session.stream_write_drain = paced


async def _until(cond, timeout, what):
    deadline = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < deadline, what()
        await asyncio.sleep(0.02)


_MODES = ["in_time", "slow", "rtt"]


@requires_certs
@_TRANSPORTS
@pytest.mark.parametrize("draft", _DRAFTS)
@pytest.mark.parametrize("mode", _MODES)
async def test_a_reset_tail_is_repaired_only_in_time(mode, draft, use_quic):
    """in_time: the FETCH lands before the next group and is placed.
    slow: it does not; the next group waits only its own hold, and what
    the FETCH brings after is late; it is cancelled at repair_s. rtt: a
    smoothed RTT over the hold skips it, and nothing waits."""
    port = _port(41300, _MODES.index(mode), draft, use_quic)
    arrived, released, got = {}, {}, {n: [] for n in _NAMES}
    subs = {}
    last = [(_GROUPS - 1, o) for o in range(_PER_GROUP)]
    async with _loopback(port, draft, use_quic) as (pub, rx, _tracks):
        if mode == "slow":
            _pace_fetches(pub, _GROUP_GAP_S / 2)
        if mode == "rtt":
            rx._path_stats = lambda: {'rtt': int(HOLD_S * 2e6)}

        def on_arrival(n, msg, recv_us, g, sg, frame):
            if frame is not None:
                arrived.setdefault((n, g, msg.object_id), time.monotonic())

        def on_frame(n, f, g, o):
            released[(n, g, o)] = time.monotonic()
            got[n].append((g, o, f.src))
        for n in _NAMES:
            sub = subs[n] = MsftsTrackSubscriber(
                rx, _NS, n, repair_s=1.0,
                on_frame=lambda f, g, o, n=n: on_frame(n, f, g, o),
                on_arrival=lambda *a, n=n: on_arrival(n, *a))
            _lose_tail(sub)
            await sub.subscribe()
        await _until(lambda: all([x[:2] for x in got[n][-_PER_GROUP:]] == last
                                 for n in _NAMES), 20,
                     lambda: {n: got[n][-3:] for n in _NAMES})
        await asyncio.sleep(0.2 if mode != "slow" else 1.2)
        counts = {n: dict(repairs=s.repairs, repaired=s.repaired,
                          late=s.repairs_late, expired=s.repairs_expired,
                          skipped=s.repairs_skipped)
                  for n, s in subs.items()}

    lost = [(_LOST_GROUP, o) for o in range(_LOST_FROM, _PER_GROUP)]
    for n in _NAMES:
        c, seen = counts[n], [x[:2] for x in got[n]]
        assert seen == sorted(set(seen)), (n, seen)
        assert len(seen) >= (_GROUPS - 1) * _PER_GROUP, (n, c)
        fetched = [x[:2] for x in got[n] if x[2] == 'fetch']
        if mode == "in_time":
            assert seen == [(g, o) for g in range(_GROUPS)
                            for o in range(_PER_GROUP)], (n, c)
            assert fetched == lost and c['repaired'] == len(lost), c
            assert c['late'] == 0 and c['expired'] == 0, c
        elif mode == "slow":
            assert c['repairs'] == 1 and c['late'] >= 1, c
            assert c['expired'] == 1, c
            assert fetched == lost[:c['repaired']], (n, fetched, c)
        else:
            assert c['repairs'] == 0 and c['skipped'] == 1, c
            assert fetched == [], c
        # Live objects wait at most their own hold for a repair.
        holds = [released[k] - t for k, t in arrived.items()
                 if k[0] == n and k[1] > _LOST_GROUP and k in released]
        bound = HOLD_S + 0.25 if mode == "slow" else 0.1
        assert holds and max(holds) < bound, (n, max(holds))
        if mode == "slow":
            assert max(holds) > HOLD_S / 2, (n, max(holds))


@requires_certs
@_TRANSPORTS
@pytest.mark.parametrize("draft", _DRAFTS)
async def test_fetch_streams_band_by_subscriber_priority(draft, use_quic,
                                                        monkeypatch):
    """Two live tracks and two FETCHes on one publisher session: while
    they are served, the one at the live subscriber priority + 1 stays
    above (less urgent than) every live band, the one at 0 below."""
    port = _port(41340, 0, draft, use_quic)
    seen = []
    orig_open = _MOQTSessionMixin.open_uni_stream
    orig_set = _MOQTSessionMixin.set_stream_priority

    async def spy_open(self, *args, priority=None, **kw):
        sid = await orig_open(self, *args, priority=priority, **kw)
        seen.append((self, sid, priority))
        return sid

    def spy_set(self, stream_id, priority):
        seen.append((self, stream_id, priority))
        return orig_set(self, stream_id, priority)
    monkeypatch.setattr(_MOQTSessionMixin, "open_uni_stream", spy_open)
    monkeypatch.setattr(_MOQTSessionMixin, "set_stream_priority", spy_set)
    live = {n: 0 for n in _NAMES}
    fetch_sids = {}
    async with _loopback(port, draft, use_quic) as (pub, rx, _tracks):
        _pace_fetches(pub, 0.05, fetch_sids)
        held_at, held_to, prios = {}, {}, {}
        hold = pub.hold_subscriber_priority

        def held(holder, prio, *args, fetch=False, **kw):
            if fetch:
                held_at[holder[-1]], prios[holder[-1]] = len(seen), prio
            elif holder.__class__ is tuple and prio is None:
                held_to[holder[-1]] = len(seen)
            return hold(holder, prio, *args, fetch=fetch, **kw)
        pub.hold_subscriber_priority = held
        for n in _NAMES:
            await MsftsTrackSubscriber(
                rx, _NS, n, on_frame=lambda f, g, o, n=n: live.__setitem__(
                    n, live[n] + 1)).subscribe()
        await _until(lambda: all(v >= 2 * _PER_GROUP for v in live.values()),
                     10, lambda: live)
        fetched = {0: 0, 129: 0}
        fetches = {p: rx.fetch(_NS, "a", subscriber_priority=p,
                               start_group=0, start_object=0, end_group=1,
                               end_object=0,
                               on_object=lambda *_, p=p: fetched.__setitem__(
                                   p, fetched[p] + 1))
                   for p in fetched}
        for p, msg in fetches.items():
            assert await rx.await_fetch_done(msg.request_id, timeout=10), p

    assert all(v == 2 * _PER_GROUP for v in fetched.values()), fetched
    assert sorted(prios.values()) == [0, 129], prios
    assert len(fetch_sids) == 2, fetch_sids
    for rid, prio in prios.items():
        mine = [(sid, band) for s, sid, band in seen[held_at[rid]:held_to[rid]]
                if s is pub and band is not None
                and band >= STREAM_BAND_DATA_FLOOR]
        bands = [b for sid, b in mine if fetch_sids.get(sid) == rid]
        live = [b for sid, b in mine if sid not in fetch_sids]
        assert bands and live, (prio, bands, live)
        if prio == 0:
            assert max(bands) < min(live), (bands, live)
        else:
            assert max(live) < min(bands), (bands, live)


def _ts_payloads(g):
    """Group g as objects of 7 TS packets, a PCR every tenth packet."""
    from aiomoqt.tests.test_msfts import ts
    pkts = []
    for j in range(7 * _PER_GROUP):
        k = g * 7 * _PER_GROUP + j
        pcr = k * 27_000 if k % 10 == 0 else None
        pkts.append(ts(0x100, b'\x11' * (176 if pcr is not None else 184),
                       cc=k & 15, pcr=pcr))
    return [b''.join(pkts[i:i + 7]) for i in range(0, len(pkts), 7)]


class _TsGapped(_Gapped):
    payloads = staticmethod(_ts_payloads)


@requires_certs
@_TRANSPORTS
@pytest.mark.parametrize("draft", _DRAFTS)
async def test_arrival_log_marks_live_and_fetched_pcrs(draft, use_quic,
                                                       tmp_path):
    from aiomoqt.tools import sub_media
    port = _port(41360, 0, draft, use_quic)
    log = tmp_path / "arrival.jsonl"
    args = SimpleNamespace(ts_out=None, analyze=False, ts_playout=None,
                           arrival_log=str(log), ts_late='drop',
                           break_ms=1000)
    lane = sub_media._TsLane(args)
    got = []
    async with _loopback(port, draft, use_quic, _TsGapped) as (_p, rx, _t):
        def on_frame(f, g, o):
            got.append((g, o, f.src, f.rx_ns))
            lane.on_frame("a", f, g, o)
        sub = MsftsTrackSubscriber(rx, _NS, "a", repair_s=1.0,
                                   on_frame=on_frame)
        lane.start(SimpleNamespace(name="a", extra={}), sub)
        _lose_tail(sub)
        await sub.subscribe()
        await _until(lambda: len(got) >= _GROUPS * _PER_GROUP, 20,
                     lambda: got[-3:])
    lane.close()
    lines = [json.loads(ln) for ln in log.read_text().splitlines()]
    assert all('event' not in r for r in lines)
    assert {'pcr', 'arrival_ns', 'release_ns', 'src', 'rx_ns'} == set(
        lines[0])
    by_src = {s: [r for r in lines if r['src'] == s] for s in ('live',
                                                              'fetch')}
    assert len(lines) == len(by_src['live']) + len(by_src['fetch'])
    want_fetch = len([1 for g, o, s, _ in got if s == 'fetch'
                      for k in range(7 * (g * _PER_GROUP + o),
                                     7 * (g * _PER_GROUP + o) + 7)
                      if k % 10 == 0])
    assert by_src['live'] and len(by_src['fetch']) == want_fetch > 0
    for r in lines:
        assert isinstance(r['rx_ns'], int) and r['rx_ns'] <= r['arrival_ns']
    for g, o, s, rx_ns in got:
        assert rx_ns is not None and s == ('fetch' if g == _LOST_GROUP
                                           and o >= _LOST_FROM else 'live')


@requires_certs
@_TRANSPORTS
@pytest.mark.parametrize("draft", _DRAFTS)
@pytest.mark.parametrize("kind", ["msfts", "loc"])
@pytest.mark.parametrize("first", ["a", "b"])
async def test_repairs_across_a_switch_with_one_request_id(first, kind, draft,
                                                           use_quic):
    """A repair through relay A, a failover to relay B and a repair
    through it, both FETCHes on the first Request ID of their session:
    each completes against its own entry, in either order."""
    case = ["msfts", "loc"].index(kind) * 2 + ["a", "b"].index(first)
    port_a = _port(41380, case, draft, use_quic)
    port_b = _port(41420, case, draft, use_quic)
    got = []
    async with _loopback(port_a, draft, use_quic) as (pub_a, rx_a, _), \
            _loopback(port_b, draft, use_quic) as (pub_b, rx_b, _):
        flowing = {id(rx_a): 0, id(rx_b): 0}
        for rx in (rx_a, rx_b):
            await MsftsTrackSubscriber(
                rx, _NS, "a", on_frame=lambda *_, k=id(rx):
                    flowing.__setitem__(k, flowing[k] + 1)).subscribe()
        await _until(lambda: min(flowing.values()) >= _PER_GROUP, 10,
                     lambda: flowing)
        _pace_fetches(pub_b if first == "a" else pub_a, 0.02)
        on_frame = lambda f, g, o: got.append((g, o))     # noqa: E731
        if kind == "msfts":
            sub = MsftsTrackSubscriber(rx_a, _NS, "a", repair_s=5.0,
                                       hold_s=5.0, on_frame=on_frame)
            _live(sub, 0, 0)
            pending = lambda: sub._repairs        # noqa: E731
        else:
            sub = _LocRepair(LocTrackSubscriber(rx_a, _NS, "a",
                                                on_frame=on_frame), 5.0)
            pending = lambda: sub._pending        # noqa: E731
        sent = []
        for s in (rx_a, rx_b):
            fetch = s.fetch

            def tracked(*a, _f=fetch, **kw):
                msg = _f(*a, **kw)
                sent.append(msg.request_id)
                return msg
            s.fetch = tracked
        sub._repair(0, 1, 0, end_object=5)
        sub.session = rx_b
        sub._repair(0, 5, 0, end_object=9)
        assert len(sent) == 2 and sent[0] == sent[1], sent
        assert {k[0] for k in pending()} == {rx_a, rx_b}
        await _until(lambda: not pending(), 10,
                     lambda: (got, list(pending())))
        counts = (sub.repairs, sub.repaired, sub.repairs_expired)

    assert counts == (2, 8, 0), counts
    if kind == "msfts":
        assert got == [(0, o) for o in range(9)]
    else:
        assert sorted(got) == [(0, o) for o in range(1, 9)]


# -- 5: a cancelled FETCH stops on the publisher -------------------------------------------

# Once the publisher has written all of a FETCH, both ends close its
# request stream at d18+: the requester's cancel is then STOP_SENDING
# on the data stream.
_CANCELS = [("fetch_cancel", 16, "serving"), ("fetch_cancel", 16, "written"),
            ("request_reset", 18, "serving"),
            ("request_reset", 22, "serving"),
            ("stop_sending", 18, "serving"), ("stop_sending", 18, "written"),
            ("stop_sending", 22, "serving"), ("stop_sending", 22, "written")]
_CANCEL_DRAFTS = [16, 18, 22]


def _signal(rx, rid, signal, request_sid):
    """Send one cancel signal for our FETCH `rid`, nothing else."""
    if signal == "fetch_cancel":
        from aiomoqt.messages import FetchCancel
        rx.send_control_message(FetchCancel(request_id=rid))
    elif signal == "request_reset":
        rx.stream_reset(request_sid, StreamResetCode.CANCELLED)
    else:
        rx.stream_stop_sending(rx._fetch_stream_by_request[rid],
                               StreamResetCode.CANCELLED)


@requires_certs
@_TRANSPORTS
@pytest.mark.parametrize("signal, draft, phase", _CANCELS,
                         ids=[f"{s}-d{d}-{p}" for s, d, p in _CANCELS])
async def test_cancelled_fetch_stops_on_the_publisher(signal, draft, phase,
                                                      use_quic):
    """serving: the publisher is still writing the FETCH's objects;
    written: it has handed them all to the transport. Either way the
    cancel resets the data stream, and no FETCH object is written after
    it."""
    case = _CANCELS.index((signal, draft, phase))
    port = (41460 + 8 * case + 2 * _CANCEL_DRAFTS.index(draft)
            + (not use_quic))
    writes, resets, sids = [], [], set()
    live = []
    async with _loopback(port, draft, use_quic) as (pub, rx, _tracks):
        if phase == "serving":
            _pace_fetches(pub, 0.02)
        orig_write = pub.stream_write_drain

        async def counted(sid, data, end_stream=False, **kw):
            if sid in (pub._served_fetch_streams or {}).values():
                sids.add(sid)
            if phase == "written" and sid in sids and len(writes) >= 4:
                # Written, but held back as a congested transport would.
                writes.append(time.monotonic())
                return
            await orig_write(sid, data, end_stream=end_stream, **kw)
            if sid in sids:
                writes.append(time.monotonic())
        pub.stream_write_drain = counted
        orig_tx = pub._tx_op

        def tx_op(sid, side, kind, arg):
            if phase == "written" and sid in sids and kind == 'fin':
                return
            return orig_tx(sid, side, kind, arg)
        pub._tx_op = tx_op
        orig_reset = pub.stream_reset

        def reset(sid, *a, **kw):
            resets.append((time.monotonic(), sid))
            return orig_reset(sid, *a, **kw)
        pub.stream_reset = reset
        await MsftsTrackSubscriber(
            rx, _NS, "a", on_frame=lambda *a: live.append(a)).subscribe()
        await _until(lambda: len(live) >= 2 * _PER_GROUP, 10, lambda: live)
        got = []
        msg = rx.fetch(_NS, "a", start_group=0, start_object=0, end_group=1,
                       end_object=0, on_object=lambda *a: got.append(a))
        rid = msg.request_id
        await _until(lambda: len(got) >= 3, 5, lambda: got)
        request_sid = rx._bidi_streams.get(rid)
        if phase == "written":
            await _until(lambda: len(writes) > 2 * _PER_GROUP
                         and rid not in (pub._served_fetch_streams or {}),
                         5, lambda: len(writes))
        assert len(sids) == 1, sids
        sid = next(iter(sids))
        _signal(rx, rid, signal, request_sid)
        await _until(lambda: any(s == sid for _, s in resets), 3,
                     lambda: (signal, phase, resets))
        at = min(t for t, s in resets if s == sid)
        await asyncio.sleep(0.3)
        after = [t for t in writes if t > at]
        cancel_handler = rid in pub._request_cancel_handlers
        served = rid in (pub._served_fetch_streams or {})

    assert writes, "no FETCH object written"
    assert after == [], (signal, phase, len(after))
    if phase == "serving":
        assert len(writes) < 2 * _PER_GROUP, len(writes)
    assert not cancel_handler and not served, (cancel_handler, served)
