"""A publisher's send lanes under a delivery timeout hold about what the
deadline covers at the track's input rate (§5.2): FanoutDelivery reads
the input byte rate on a timer and hands it to the lanes with a deadline,
whose bound becomes rate x deadline. A lane past it sheds whole groups,
their streams reset with DELIVERY_TIMEOUT, so what the transport holds
stays within about the deadline. Without a deadline nothing changes."""
import asyncio
import time
from collections import defaultdict, deque
from types import SimpleNamespace

import pytest

from aiomoqt import delivery as delivery_mod
from aiomoqt.client import MOQTClient
from aiomoqt.context import canonical_stream_reset, profile_for
from aiomoqt.delivery import (LANE_MIN_BYTES, OBJECT_RECORD_BYTES,
                              PUBLISHER_LANE_BYTES, FanoutDelivery, SendLane,
                              SubgroupDelivery)
from aiomoqt.server import MOQTServer
from aiomoqt.track import PublishedTrack
from aiomoqt.types import MOQTMessageType, ParamType, StreamResetCode

from aiomoqt.tests._certs import CERT, KEY, requires_certs

_DT = StreamResetCode.DELIVERY_TIMEOUT


class _Session:
    """A session whose transport holds every byte written: the peer reads
    nothing unless the test clears `ring`."""

    _profile = profile_for(18)

    def __init__(self):
        self._next = 3
        self.ring = {}       # sid -> bytes the transport holds
        self.resets = {}     # sid -> code
        self._quic = SimpleNamespace(
            tx_data_ring_used=lambda sid: self.ring.get(sid, 0))

    def set_stream_priority(self, *_):
        return True

    def _put(self, sid, data):
        if data:
            self.ring[sid] = self.ring.get(sid, 0) + len(data)

    async def open_uni_stream(self, initial=b"", priority=None,
                              end_stream=False, **_kw):
        sid = self._next
        self._next += 4
        self._put(sid, initial)
        return sid

    def stream_write_nowait(self, sid, data, end_stream=False):
        self._put(sid, data)
        return True

    async def stream_write_drain(self, sid, data, end_stream=False, **_kw):
        self._put(sid, data)

    def stream_write(self, sid, data, end_stream=False):
        self._put(sid, data)

    def stream_reset(self, sid, code):
        self.ring.pop(sid, None)
        self.resets[sid] = code


async def _settle(n=20):
    for _ in range(n):
        await asyncio.sleep(0)


def _out(session, deadline, alias=1):
    out = FanoutDelivery()
    lane = out.add(SubgroupDelivery(session, alias), joining=False,
                   deadline=deadline)
    return out, lane


def _reading(out, n):
    """One rate reading of `n` bytes over a second, by hand."""
    out._in_bytes, out._rate_at = n, time.monotonic() - 1.0
    out._tick()
    out._stop_rate()
    return out.rate


@pytest.mark.parametrize("deadline, rate, bound, code", [
    (None, 500_000.0, PUBLISHER_LANE_BYTES, None),     # no deadline
    (0.5, 0.0, PUBLISHER_LANE_BYTES, None),            # rate unknown
    (0.5, 500_000.0, 250_000, _DT),
    (0.5, 1_000.0, LANE_MIN_BYTES, _DT),               # a slow track's floor
    (60.0, 500_000.0, PUBLISHER_LANE_BYTES, None),     # never past max_bytes
])
async def test_the_bound_follows_rate_times_the_deadline(deadline, rate,
                                                         bound, code):
    out, lane = _out(_Session(), deadline)
    lane.rate = rate
    assert (lane.bound, lane.cut_code) == (bound, code)
    if deadline is not None and rate:
        lane.deadline = 0.25
        assert lane.bound == min(PUBLISHER_LANE_BYTES,
                                 max(LANE_MIN_BYTES, int(rate * 0.25)))
        lane.deadline = None
        assert (lane.bound, lane.cut_code) == (PUBLISHER_LANE_BYTES, None)
    out.abort()


async def test_no_deadline_measures_and_stamps_nothing(monkeypatch):
    monkeypatch.setattr(delivery_mod, "RATE_TICK_S", 0.02)
    session = _Session()
    out, lane = _out(session, None)
    offered = []
    offer = lane.offer
    lane.offer = lambda item: offered.append(item) or offer(item)
    for oid in range(20):
        await out.write(0, oid, b"x" * 1000, group_start=oid == 0)
    await asyncio.sleep(0.1)
    assert out._rate_timer is None and out._in_bytes == 0 and not out.rate
    assert (lane.rate, lane.bound, lane.cut_code) == (
        0, PUBLISHER_LANE_BYTES, None)
    assert len(offered) == 20 and all(it[3] is None for it in offered)
    await out.close()


async def test_the_rate_is_read_on_the_timer_not_per_object(monkeypatch):
    tick = 0.1
    monkeypatch.setattr(delivery_mod, "RATE_TICK_S", tick)
    sets = []
    rate = SendLane.rate
    monkeypatch.setattr(SendLane, "rate", property(
        rate.fget, lambda self, v: (sets.append(v), rate.fset(self, v))))
    session = _Session()
    out, lane = _out(session, 0.5)
    size, n = 2000, 0
    t0 = time.monotonic()
    while time.monotonic() - t0 < 3.5 * tick:
        await out.write(n // 10, n % 10, b"x" * size,
                        group_start=n % 10 == 0)
        n += 1
        session.ring.clear()          # the peer keeps up
        await asyncio.sleep(0.002)
    elapsed = time.monotonic() - t0
    await out.close()
    assert 2 <= len(sets) <= 4 and n > 10 * len(sets), (len(sets), n)
    want = n * (OBJECT_RECORD_BYTES + size) / elapsed
    assert want / 2 < lane.rate < want * 2, (lane.rate, want)
    assert lane.bound == max(LANE_MIN_BYTES, int(lane.rate * 0.5))
    assert lane.sheds == 0 and not session.resets


async def test_the_rate_takes_a_rise_at_once_and_holds_through_a_pause():
    out, lane = _out(_Session(), 1.0)
    out._stop_rate()
    assert _reading(out, 100_000) == pytest.approx(100_000, rel=0.01)
    assert _reading(out, 100_000) == pytest.approx(100_000, rel=0.01)
    assert _reading(out, 400_000) == pytest.approx(400_000, rel=0.01)
    # A fall follows the mean of the last RATE_TICKS (4) readings.
    assert _reading(out, 100_000) == pytest.approx(175_000, rel=0.01)
    # A reading with no input keeps the rate.
    assert _reading(out, 0) == pytest.approx(175_000, rel=0.01)
    assert lane.rate == out.rate
    out.abort()


async def test_a_lane_with_a_deadline_takes_the_known_rate_at_once():
    session = _Session()
    out, first = _out(session, 1.0)
    _reading(out, 200_000)
    second = out.add(SubgroupDelivery(session, 2), joining=False,
                     deadline=0.5)
    plain = out.add(SubgroupDelivery(session, 3), joining=False)
    assert first.rate == second.rate == out.rate > 0
    assert second.bound == int(out.rate * 0.5)
    assert (plain.rate, plain.bound) == (0, PUBLISHER_LANE_BYTES)
    plain.deadline = 0.4
    assert plain.bound == int(out.rate * 0.4)
    # The timer runs while some lane has a deadline.
    assert out._rate_timer is not None
    out.drop(first.writer)
    out.drop(second.writer)
    assert out._rate_timer is not None
    plain.deadline = None
    assert out._rate_timer is None and not out._timed
    out.abort()


async def test_the_transport_holds_about_the_deadline_on_the_timed_track():
    """Two tracks on one session whose peer reads nothing: the timed one
    sheds older groups with DELIVERY_TIMEOUT once its streams hold more
    than rate x deadline; the other holds everything."""
    session = _Session()
    outs, lanes = {}, {}
    for alias, (name, deadline) in enumerate(
            (("timed", 0.5), ("plain", None)), 1):
        outs[name], lanes[name] = _out(session, deadline, alias)
    outs["timed"]._stop_rate()
    lanes["timed"].rate = 200_000.0
    timed, plain = lanes["timed"], lanes["plain"]
    assert timed.bound == 100_000
    size = 4_000
    for gid in range(10):
        for oid in range(10):
            for out in outs.values():
                await out.write(gid, oid, b"x" * size,
                                group_start=oid == 0)
        await _settle()
    await _settle()
    assert timed.sheds >= 1 and timed.floor is not None
    assert session.resets and set(session.resets.values()) == {_DT}
    held = timed.writer.tx_queued()
    cost = OBJECT_RECORD_BYTES + size
    assert held <= timed.bound + delivery_mod.LANE_TX_PROBE * cost, held
    assert timed.writer.open_group == 9
    assert plain.sheds == 0 and plain.shed == 0 and plain.expired == 0
    assert plain.writer.tx_queued() >= 100 * size
    for out in outs.values():
        out.abort()


# -- loopback: two tracks on one session through a stalled path ---------

_NS = "agebound"
_D_MS = 300
_SIZE = 8_000
_PER_GROUP = 10
_GROUPS = 16
_INTERVAL = 0.02
_STALL_AT = 45          # objects made before the path stalls: mid-group
_STALL_S = 2.0


class _Paced(PublishedTrack):
    """_SIZE-byte objects every _INTERVAL; `made` keeps when each was
    written."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.made = {}

    async def produce(self, out):
        for gid in range(_GROUPS):
            for oid in range(_PER_GROUP):
                self.made[(gid, oid)] = time.monotonic()
                await out.write(gid, oid, bytes(_SIZE),
                                group_start=oid == 0)
                await asyncio.sleep(_INTERVAL)


class _SlowPath:
    """Holds the publisher's subgroup stream bytes beyond the transport,
    as a path that stops would: a stream opens with one byte, the rest
    goes out in order while not `stalled`. What it holds counts as held
    by the transport."""

    def __init__(self, session, monkeypatch):
        self.sids = set()
        self.queue = deque()             # (sid, data, end)
        self.held = defaultdict(int)
        self.resets = []                 # codes, while `recording`
        self.recording = True
        self.stalled = False
        self._wake = asyncio.Event()
        real_open = session.open_uni_stream
        drain = self._drain = session.stream_write_drain
        nowait = session.stream_write_nowait
        write = session.stream_write
        reset = session.stream_reset

        async def open_uni_stream(initial=b"", priority=None,
                                  end_stream=False, **kw):
            sid = await real_open(initial[:1], priority=priority, **kw)
            self.sids.add(sid)
            self._hold(sid, initial[1:], end_stream)
            return sid

        def stream_write_nowait(sid, data, end_stream=False, **kw):
            if sid not in self.sids:
                return nowait(sid, data, end_stream, **kw)
            self._hold(sid, data, end_stream)
            return True

        async def stream_write_drain(sid, data, end_stream=False, **kw):
            if sid not in self.sids:
                return await drain(sid, data, end_stream=end_stream, **kw)
            self._hold(sid, data, end_stream)

        def stream_write(sid, data, end_stream=False):
            if sid not in self.sids:
                return write(sid, data, end_stream=end_stream)
            self._hold(sid, data, end_stream)

        def stream_reset(sid, code=StreamResetCode.CANCELLED, **kw):
            if sid in self.sids:
                self.queue = deque(q for q in self.queue if q[0] != sid)
                self.held.pop(sid, None)
                if self.recording:
                    self.resets.append(code)
            return reset(sid, code, **kw)

        session.open_uni_stream = open_uni_stream
        session.stream_write_nowait = stream_write_nowait
        session.stream_write_drain = stream_write_drain
        session.stream_write = stream_write
        session.stream_reset = stream_reset
        used = delivery_mod._tx_used

        def tx_used(s):
            real = used(s)
            if s is not session:
                return real
            return lambda sid: self.held.get(sid, 0) + real(sid)
        monkeypatch.setattr(delivery_mod, "_tx_used", tx_used)
        self.task = asyncio.ensure_future(self._pump())

    def _hold(self, sid, data, end):
        if data or end:
            self.queue.append((sid, data, end))
            self.held[sid] += len(data)
            self._wake.set()

    def resume(self):
        self.stalled = False
        self._wake.set()

    async def _pump(self):
        while True:
            while self.stalled or not self.queue:
                self._wake.clear()
                await self._wake.wait()
            sid, data, end = self.queue.popleft()
            if sid in self.held:
                self.held[sid] -= len(data)
            try:
                await self._drain(sid, data, end_stream=end)
            except Exception:
                pass


@requires_certs
@pytest.mark.asyncio
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
@pytest.mark.parametrize("draft", [18, 22])
async def test_a_stalled_path_delivers_nothing_older_than_the_deadline(
        draft, use_quic, monkeypatch):
    monkeypatch.setattr(delivery_mod, "RATE_TICK_S", 0.2)
    port = 16780 + 2 * (draft == 22) + (0 if use_quic else 1)
    server = MOQTServer(host="localhost", port=port, certificate=CERT,
                        private_key=KEY, path="/", use_quic=use_quic,
                        supported_drafts=draft)
    rx = {}

    async def on_publish_namespace(session, msg):
        rx["session"] = session
        session.publish_namespace_ok(msg)
    server.register_handler(MOQTMessageType.PUBLISH_NAMESPACE,
                            on_publish_namespace)
    quic_server = await server.serve()
    names = ("timed", "plain")
    got = {name: {} for name in names}
    resets = {name: [] for name in names}
    tracks = {}
    path = None
    try:
        client = MOQTClient("localhost", port, path="/", use_quic=use_quic,
                            verify_tls=False, supported_drafts=draft)
        async with client.connect() as session:
            await session.client_session_init()
            path = _SlowPath(session, monkeypatch)
            for name in names:
                tracks[name] = _Paced(session, _NS, name)
                tracks[name].attach()
            await session.publish_namespace(namespace=_NS,
                                            wait_response=True)
            sub = rx["session"]
            prof = sub._profile
            for name in names:
                params = ({ParamType.DELIVERY_TIMEOUT: _D_MS}
                          if name == "timed" else {})

                def on_object(obj, _n, _t, group_id, *_, name=name):
                    if obj.payload:
                        got[name][(group_id, obj.object_id)] = (
                            time.monotonic())
                ok = await sub.subscribe(_NS, name, forward=1,
                                         parameters=params,
                                         on_object=on_object,
                                         wait_response=True)

                def on_end(g, _s, clean=True, reset_code=0, name=name):
                    if not clean:
                        resets[name].append(
                            canonical_stream_reset(reset_code, prof))
                sub.register_stream_end_handler(ok.track_alias, on_end)
            for _ in range(300):
                if len(tracks["timed"].made) >= _STALL_AT:
                    break
                await asyncio.sleep(0.01)
            path.stalled = True
            await asyncio.sleep(_STALL_S)
            path.resume()
            total = _GROUPS * _PER_GROUP
            for _ in range(400):
                if len(got["plain"]) >= total:
                    break
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.2)
            path.recording = False
            lanes = {name: tracks[name]._out.lanes[0] for name in names}
    finally:
        if path is not None:
            path.task.cancel()
        quic_server.close()

    total = _GROUPS * _PER_GROUP
    ages = {name: [at - tracks[name].made[k] for k, at in got[name].items()]
            for name in names}
    timed, plain = lanes["timed"], lanes["plain"]
    # The stall held the plain track's objects, which all arrive.
    assert len(got["plain"]) == total
    assert max(ages["plain"]) > _STALL_S - 0.5, max(ages["plain"])
    assert plain.sheds == 0 and plain.expired == 0
    assert plain.bound == PUBLISHER_LANE_BYTES
    assert StreamResetCode.DELIVERY_TIMEOUT not in resets["plain"]
    # The timed track's lane held about the deadline at its input rate;
    # nothing it delivers is much older than that.
    assert timed.bound < PUBLISHER_LANE_BYTES and timed.cut_code == _DT
    assert timed.sheds >= 1, (timed.bound, timed.rate)
    assert got["timed"] and len(got["timed"]) < total
    assert max(ages["timed"]) < _D_MS / 1000 + 0.4, max(ages["timed"])
    assert max(g for g, _ in got["timed"]) == _GROUPS - 1
    for gid in {g for g, _ in got["timed"]}:
        ids = sorted(o for g, o in got["timed"] if g == gid)
        assert ids == list(range(len(ids))), (gid, ids)
    assert path.resets and set(path.resets) == {_DT}, path.resets
    assert StreamResetCode.DELIVERY_TIMEOUT in resets["timed"], resets
    assert StreamResetCode.CANCELLED not in resets["timed"], resets
