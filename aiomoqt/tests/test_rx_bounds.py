"""Receive bounds. An object declaring more than max_object_bytes stops
its own stream and nothing else; bytes held in incomplete objects are
bounded per session; a stream on a track alias nothing binds is reaped
at the binding deadline, and what the session keeps for such aliases
is bounded; the announcement queues are bounded. Two tracks on one
session throughout; the oversize and unbound-alias cases also over raw
QUIC and WebTransport."""
import asyncio
import contextlib
import logging
import time
from collections import OrderedDict
from types import SimpleNamespace

import pytest

import aiomoqt.protocol as protocol_mod
from aiomoqt.client import MOQTClient
from aiomoqt.context import profile_for
from aiomoqt.messages.data import ObjectDatagram, SubgroupHeader
from aiomoqt.protocol import _MOQTSessionMixin
from aiomoqt.server import MOQTServer
from aiomoqt.types import (MOQTMessageType, ObjectStatus, SessionCloseCode,
                           StreamResetCode)
from aiopquic.buffer import Buffer

from aiomoqt.tests._certs import CERT, KEY, requires_certs

_BASE_PORT = 22300
BOUND, OTHER = 7, 8


def _stub(max_object_bytes=1000):
    s = object.__new__(_MOQTSessionMixin)
    s.negotiated_draft = 18
    s._data_streams = {}
    s._control_chains = {}
    s._uni_peek_stash = {}
    s._stream_torn_down = {}
    s._stream_torn_down_last_sweep = time.monotonic()
    s._stream_torn_down_evict_after = 30.0
    s._stream_end_handlers = {}
    s._early_stream_ends = OrderedDict()
    s._reset_early_objects()
    s._early_objects_dropped = 0
    s._fetch_done_futures = {}
    s._subgroup_stream_by_key = {}
    s._fetch_stream_by_request = {}
    s._track_aliases = {BOUND: 1, OTHER: 3}
    s._unbound_aliases = {}
    s._unbound_escalated = set()
    s._malformed_aliases = set()
    s._timing_watch = {}
    s._group_bound = {}
    s._track_bound = {}
    s._track_default_priority = {}
    s._object_cb_errors = 0
    s._close_err = None
    s._max_object_bytes = max_object_bytes
    s._rx_held_limit = 4 * max_object_bytes
    s._loop = SimpleNamespace(call_later=lambda delay, cb: SimpleNamespace(
        cancel=lambda: None))
    s.delivered = []
    s.closed = []
    s.stopped = []

    def _route(alias):
        return lambda msg, *_: s.delivered.append((alias, msg.object_id))
    s._object_handlers = {a: _route(a) for a in (BOUND, OTHER)}
    s.on_object_received = _route(None)
    s._close_session = lambda code, reason: s.closed.append((int(code), reason))
    s.stream_stop_sending = lambda sid, code: s.stopped.append((sid, int(code)))
    return s


def _vint(*values):
    buf = Buffer(capacity=64, vi64=True)
    for v in values:
        buf.push_vint(v)
    return bytes(buf.data)


def _open(s, sid, alias, group_id=1):
    hdr = SubgroupHeader(track_alias=alias, group_id=group_id, subgroup_id=0,
                         prof=profile_for(18))
    s._on_stream_data(sid, bytes(hdr.serialize().data), False)
    return hdr


def _send(s, sid, hdr):
    s._on_stream_data(sid, bytes(hdr.next_object(payload=b"o" * 10).data),
                      False)


def test_an_oversize_object_stops_its_stream_and_nothing_else():
    s = _stub(max_object_bytes=1000)
    _open(s, 3, BOUND)
    other = _open(s, 7, OTHER)
    _send(s, 7, other)
    s._on_stream_data(3, _vint(0, 1001) + b"x" * 8, False)   # declares 1001
    assert s.stopped == [(3, StreamResetCode.EXCESSIVE_LOAD)]
    assert 3 not in s._data_streams and not s.closed
    s._on_stream_data(3, b"x" * 993, False)                  # late bytes: dropped
    _send(s, 7, other)
    _open(s, 11, BOUND, group_id=2)
    s._on_stream_data(11, _vint(0, 1000) + b"y" * 1000, False)   # at the limit
    assert s.delivered == [(OTHER, 0), (OTHER, 1), (BOUND, 0)]
    assert s.stopped == [(3, StreamResetCode.EXCESSIVE_LOAD)]
    assert s._rx_held_bytes == 0


def test_bytes_held_in_incomplete_objects_are_bounded_per_session():
    s = _stub(max_object_bytes=1000)                 # session limit 4000
    part = _vint(0, 1000) + b"x" * 990
    for i, sid in enumerate((3, 7, 11, 15)):
        _open(s, sid, (BOUND, OTHER)[i % 2], group_id=i)
        s._on_stream_data(sid, part, False)
    assert s._rx_held_bytes == 4 * len(part) and not s.closed
    s._on_stream_data(3, b"x" * 10, False)           # completes one object
    assert s.delivered == [(BOUND, 0)]
    assert s._rx_held_bytes == 3 * len(part)
    s._on_stream_data(3, b"", True)                  # FIN, nothing held
    _open(s, 19, OTHER, group_id=4)
    s._on_stream_data(19, part, False)
    assert s._rx_held_bytes == 4 * len(part) and not s.closed
    _open(s, 23, BOUND, group_id=5)
    s._on_stream_data(23, part, False)
    assert s.closed and s.closed[0][0] == SessionCloseCode.INTERNAL_ERROR


def _count_underflows(s):
    """Wrap the data-stream parser; returns the per-stream underflow tally."""
    tally = {}
    parse = s._moqt_handle_data_stream

    def counted(sid, buf, n):
        try:
            return parse(sid, buf, n)
        except protocol_mod.MOQTUnderflow:
            tally[sid] = tally.get(sid, 0) + 1
            raise
    s._moqt_handle_data_stream = counted
    return tally


def test_a_split_object_is_reparsed_only_once_its_bytes_arrive():
    s = _stub(max_object_bytes=4000)
    hdrs = {3: _open(s, 3, BOUND), 7: _open(s, 7, OTHER)}
    tally = _count_underflows(s)
    bodies = {sid: [bytes(h.next_object(payload=b"o" * 3396).data)
                    for _ in range(3)] for sid, h in hdrs.items()}
    ends = [sum(map(len, bodies[3][:i + 1])) for i in range(3)]
    body = {sid: b"".join(objs) for sid, objs in bodies.items()}
    chunks = range(0, len(body[3]), 1200)
    # No chunk ends inside an object's header or at an object's end.
    assert not any(e % 1200 == 0 or (e % 1200) > 1200 - 8 for e in ends)
    for off in chunks:
        for sid in (3, 7):
            s._on_stream_data(sid, body[sid][off:off + 1200], False)
            assert s._rx_held_bytes == sum(
                st.held for st in s._data_streams.values())
    assert tally == {3: 3, 7: 3}
    assert sorted(s.delivered) == [(a, o) for a in (BOUND, OTHER)
                                   for o in range(3)]
    assert s._rx_held_bytes == 0 and not s.closed and not s.stopped


def test_a_skipped_reparse_still_stops_an_oversize_object():
    s = _stub(max_object_bytes=1000)
    _open(s, 3, BOUND)
    other = _open(s, 7, OTHER)
    head = _vint(0, 1001)
    s._on_stream_data(3, head[:2], False)            # inside Payload Length
    assert not s.stopped
    s._on_stream_data(3, head[2:] + b"x" * 8, False)
    assert s.stopped == [(3, StreamResetCode.EXCESSIVE_LOAD)]
    _send(s, 7, other)
    assert s.delivered == [(OTHER, 0)] and s._rx_held_bytes == 0


def test_a_whole_object_after_a_split_one_is_parsed_at_once():
    s = _stub(max_object_bytes=4000)
    hdr = _open(s, 3, BOUND)
    other = _open(s, 7, OTHER)
    first = bytes(hdr.next_object(payload=b"o" * 3000).data)
    s._on_stream_data(3, first[:1000], False)
    s._on_stream_data(3, first[1000:], False)
    s._on_stream_data(3, bytes(hdr.next_object(payload=b"o" * 5).data),
                      False)
    _send(s, 7, other)
    assert s.delivered == [(BOUND, 0), (BOUND, 1), (OTHER, 0)]
    assert s._data_streams[3].need == 1 and s._rx_held_bytes == 0


def test_a_stream_on_an_alias_nothing_binds_is_reaped():
    s = _stub()
    UNBOUND, OFFERED, HANDLED, LATE = 9, 10, 11, 12
    s._offer_alias(OFFERED)                          # a received PUBLISH
    s._object_handlers[HANDLED] = lambda *_: None
    sids = {BOUND: 3, UNBOUND: 7, OFFERED: 11, HANDLED: 15, OTHER: 19,
            LATE: 23}
    hdrs = {alias: _open(s, sid, alias) for alias, sid in sids.items()}
    s._track_aliases[LATE] = 5                       # SUBSCRIBE_OK, late
    for state in s._data_streams.values():
        state.last_activity -= s.STREAM_BIND_DEADLINE_S + 1
    _open(s, 27, 13)                                 # unbound, still young
    s._reap_streams()
    assert s.stopped == [(7, StreamResetCode.CANCELLED)]
    assert sorted(s._data_streams) == [3, 11, 15, 19, 23, 27]
    _send(s, 3, hdrs[BOUND])
    _send(s, 19, hdrs[OTHER])
    assert s.delivered[-2:] == [(BOUND, 0), (OTHER, 0)]
    assert not s.closed


def _finish(s, sid, alias, end_of_group=False):
    """One subgroup stream on `alias`, one object, FIN."""
    hdr = SubgroupHeader(track_alias=alias, group_id=1, subgroup_id=0,
                         end_of_group=end_of_group, prof=profile_for(18))
    s._on_stream_data(sid, bytes(hdr.serialize().data)
                      + bytes(hdr.next_object(payload=b"o" * 10).data), True)


_MANY = 2000


def test_records_of_aliases_nothing_binds_go_with_their_streams():
    s = _stub()
    s.is_client = False
    for i in range(_MANY):
        _finish(s, 3 + 4 * i, 1000 + i)
    sid = 3 + 4 * _MANY
    for i in range(s.UNBOUND_ALIAS_MAX_STREAMS):
        _finish(s, sid, 999)
        sid += 4
    s._unbound_aliases[999][0] -= s.UNBOUND_ALIAS_GRACE_S + 1
    _finish(s, sid, 999)                             # escalates
    _open(s, sid + 4, 998)                           # still open
    assert 999 in s._unbound_escalated
    s._reap_streams()                                # inside the grace
    assert len(s._unbound_aliases) == _MANY + 2
    s.UNBOUND_ALIAS_GRACE_S = 0.0
    s._reap_streams()
    assert list(s._unbound_aliases) == [998]
    assert not s._unbound_escalated
    s._on_stream_data(sid + 4, b"", True)
    s._reap_streams()
    assert not s._unbound_aliases and not s._data_streams
    assert not s.closed


def test_end_bounds_and_marks_are_kept_for_few_aliases_nothing_binds():
    s = _stub()
    s._peer_addr = None
    s._note_peer_address = lambda: None
    _finish(s, 3, BOUND, end_of_group=True)
    aliases = range(1000, 1000 + 4 * s.ALIAS_STATE_MAX)
    for i, alias in enumerate(aliases):
        _finish(s, 7 + 4 * i, alias, end_of_group=True)
        s._deliver_datagram(ObjectDatagram(
            track_alias=alias, group_id=2, object_id=0,
            status=ObjectStatus.END_OF_TRACK), 1, 0)
        s._malformed_track(alias, "test")
    for table in (s._group_bound, s._track_bound, s._malformed_aliases):
        assert len(set(aliases) & set(table)) <= s.ALIAS_STATE_MAX
        assert aliases[-1] in table
    assert 1 in s._group_bound[BOUND]                # a bound alias keeps its own
    assert not s.closed


# -- over a real session -----------------------------------------------

_NS = "rx/bounds"
_LIMIT = 64 * 1024
_SMALL = 40


# Aliases nothing binds, for the "unbound" track's streams.
_UNBOUND_FROM, _UNBOUND_N = 10_000, 200


async def _serve(session, alias, name):
    await asyncio.sleep(0.1)
    prof = session._profile
    if name == b"unbound":
        for i in range(_UNBOUND_N):
            sid = await session.open_uni_stream()
            hdr = SubgroupHeader(track_alias=_UNBOUND_FROM + i, group_id=0,
                                 subgroup_id=0, extensions_present=False,
                                 end_of_group=True, prof=prof)
            session.stream_write(sid, hdr.serialize().data)
            session.stream_write(sid, hdr.next_object(payload=b"u").data)
            session.stream_write(sid, b"", end_stream=True)
        return
    sid = await session.open_uni_stream()
    hdr = SubgroupHeader(track_alias=alias, group_id=0, subgroup_id=0,
                         extensions_present=False, prof=prof)
    session.stream_write(sid, hdr.serialize().data)
    if name == b"big":
        buf = Buffer(capacity=32, vi64=prof.vi64)
        buf.push_vint(0)
        buf.push_vint(16 * _LIMIT)                   # declared, never sent
        session.stream_write(sid, bytes(buf.data) + b"x" * 4096)
        return
    for _ in range(_SMALL):
        session.stream_write(sid, hdr.next_object(payload=b"s" * 100).data)
        await asyncio.sleep(0.025)
    session.stream_write(sid, b"", end_stream=True)


@contextlib.asynccontextmanager
async def _loopback(port, use_quic):
    tasks = []
    server = MOQTServer(host="localhost", port=port, certificate=CERT,
                        private_key=KEY, path="/", use_quic=use_quic,
                        supported_drafts=18)

    async def on_subscribe(session, msg):
        ok = session.subscribe_ok(request_msg=msg, content_exists=0)
        tasks.append(asyncio.ensure_future(
            _serve(session, ok.track_alias, bytes(msg.track_name))))

    server.register_handler(MOQTMessageType.SUBSCRIBE, on_subscribe)
    quic_server = await server.serve()
    client = MOQTClient("localhost", port, path="/", use_quic=use_quic,
                        verify_tls=False, supported_drafts=18,
                        max_object_bytes=_LIMIT)
    try:
        async with client.connect() as session:
            await session.client_session_init()
            yield session
    finally:
        for t in tasks:
            t.cancel()
        quic_server.close()


async def _until(cond, timeout=5.0):
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(timeout):
            while not cond():
                await asyncio.sleep(0.02)
    return cond()


@requires_certs
@pytest.mark.asyncio
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_oversize_object_stops_one_track_the_other_keeps_delivering(
        use_quic):
    async with _loopback(_BASE_PORT + (not use_quic), use_quic) as session:
        stopped = []
        stop = session.stream_stop_sending

        def _spy(sid, code):
            stopped.append(int(code))
            return stop(sid, code)
        session.stream_stop_sending = _spy
        got = {"big": [], "small": []}
        ends = {"big": [], "small": []}
        for name in ("big", "small"):
            ok = await session.subscribe(_NS, name, wait_response=True)
            session.register_object_handler(
                ok.track_alias,
                lambda obj, *_, n=name: got[n].append(obj.object_id))
            session.register_stream_end_handler(
                ok.track_alias,
                lambda g, sg, clean, reset_code, n=name:
                ends[n].append((clean, reset_code)))
        assert await _until(lambda: ends["big"])
        assert ends["big"] == [(False, StreamResetCode.EXCESSIVE_LOAD)]
        assert StreamResetCode.EXCESSIVE_LOAD in stopped
        before = len(got["small"])
        assert before < _SMALL
        assert await _until(lambda: len(got["small"]) == _SMALL)
        assert got["big"] == []
        assert await _until(lambda: ends["small"])   # FIN follows the last object
        assert ends["small"] == [(True, 0)]
        assert session._close_err is None
        assert session._rx_held_bytes == 0


@requires_certs
@pytest.mark.asyncio
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_state_for_aliases_nothing_binds_is_bounded(use_quic):
    async with _loopback(_BASE_PORT + 3 + (not use_quic),
                         use_quic) as session:
        session.UNBOUND_ALIAS_GRACE_S = 0.3
        session.STREAM_REAPER_PERIOD_S = 0.1
        got = []
        for name in ("small", "unbound"):
            ok = await session.subscribe(_NS, name, wait_response=True)
            if name == "small":
                session.register_object_handler(
                    ok.track_alias, lambda obj, *_: got.append(obj.object_id))
        unbound = range(_UNBOUND_FROM, _UNBOUND_FROM + _UNBOUND_N)
        assert await _until(lambda: _UNBOUND_FROM + _UNBOUND_N - 1
                            in session._group_bound)
        assert await _until(lambda: len(got) == _SMALL)
        assert got == list(range(_SMALL))
        assert await _until(lambda: not set(unbound)
                            & set(session._unbound_aliases))
        assert (len(set(unbound) & set(session._group_bound))
                <= session.ALIAS_STATE_MAX)
        assert session._close_err is None


@requires_certs
@pytest.mark.asyncio
async def test_announcement_queues_are_bounded(caplog):
    async with _loopback(_BASE_PORT + 2, True) as session:
        n = session.ANNOUNCEMENT_QUEUE_MAX
        protocol_mod.logger.addHandler(caplog.handler)
        try:
            for i in range(n + 10):
                await session._handle_publish(SimpleNamespace(seq=i))
                await session._handle_namespace(SimpleNamespace(seq=i))
            full = [r for r in caplog.records
                    if r.levelno == logging.WARNING
                    and "queue full" in r.getMessage()]
            assert len(full) == 2                        # one per queue
            assert session._publish_announcements.qsize() == n
            assert session._namespace_announcements.qsize() == n
            assert (await session.await_publish(timeout=1)).seq == 10
            assert (await session.await_namespace(timeout=1)).seq == 10
            # Read from, then overrun again: a new run warns once more.
            for i in range(n + 10, n + 13):
                await session._handle_publish(SimpleNamespace(seq=i))
            full = [r for r in caplog.records
                    if "PUBLISH queue full" in r.getMessage()]
            assert len(full) == 2
        finally:
            protocol_mod.logger.removeHandler(caplog.handler)
