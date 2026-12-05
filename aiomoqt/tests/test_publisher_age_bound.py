"""A publisher's send lanes under a delivery timeout shed by time behind,
as the relay's do (§5.2): once the oldest live object a peer has not been
sent, queued or still in the transport, is older than the deadline, the
lane sheds whole groups and resets their streams with DELIVERY_TIMEOUT.
FanoutDelivery keeps the lanes' marks while some lane has a deadline;
there is no byte bound then, so a large keyframe a peer keeps up with is
never shed. Without a deadline nothing changes."""
import asyncio
import time
from collections import defaultdict, deque
from types import SimpleNamespace

import pytest

from aiomoqt import delivery as delivery_mod
from aiomoqt.client import MOQTClient
from aiomoqt.context import canonical_stream_reset, profile_for
from aiomoqt.delivery import (LANE_MARK_S, PUBLISHER_LANE_BYTES,
                              FanoutDelivery, SubgroupDelivery)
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
        self.written = 0     # bytes handed to the transport
        self.resets = {}     # sid -> code
        self._quic = SimpleNamespace(
            tx_data_ring_used=lambda sid: self.ring.get(sid, 0))

    def set_stream_priority(self, *_):
        return True

    def _put(self, sid, data):
        if data:
            self.ring[sid] = self.ring.get(sid, 0) + len(data)
            self.written += len(data)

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


async def test_a_deadline_takes_the_byte_bound_off():
    session = _Session()
    out, lane = _out(session, 0.5)
    plain = out.add(SubgroupDelivery(session, 2), joining=False)
    assert (lane.bound, plain.bound) == (0, PUBLISHER_LANE_BYTES)
    lane.deadline = None
    plain.deadline = 0.25
    assert (lane.bound, plain.bound) == (PUBLISHER_LANE_BYTES, 0)
    out.abort()


async def test_no_deadline_marks_stamps_and_counts_nothing():
    session = _Session()
    out, lane = _out(session, None)
    offered = []
    offer = lane.offer
    lane.offer = lambda item: offered.append(item) or offer(item)
    for oid in range(20):
        await out.write(0, oid, b"x" * 1000, group_start=oid == 0)
        await asyncio.sleep(0.01)
    await out.close()
    assert len(offered) == 20 and all(it[3] is None for it in offered)
    assert out.marks.n == 0 and out.marks.newest is None
    assert lane.writer.wire_sent is None
    assert lane.writer._write_nowait == session.stream_write_nowait
    assert lane.sheds == 0 and not session.resets


async def test_marks_are_taken_per_interval_and_count_the_wire():
    session = _Session()
    out, lane = _out(session, 1.0)
    n = 0
    t0 = time.monotonic()
    while time.monotonic() - t0 < 0.3:
        await out.write(n // 10, n % 10, b"x" * 500,
                        group_start=n % 10 == 0)
        n += 1
        await asyncio.sleep(0.002)
    elapsed = time.monotonic() - t0
    await out.close()
    assert n > 50 and 2 <= out.marks.n <= elapsed / LANE_MARK_S + 2, (
        n, out.marks.n)
    assert lane.writer.wire_sent == session.written
    # Off with the deadline: the session's own write, nothing counted.
    lane.deadline = None
    assert lane.writer.wire_sent is None
    assert lane.writer._write_nowait == session.stream_write_nowait


async def test_the_backlog_past_the_deadline_is_reset_on_the_timed_track():
    """Two tracks on one session whose peer reads nothing: the timed one
    sheds older groups with DELIVERY_TIMEOUT once what its streams hold
    is older than the deadline; the other holds everything."""
    deadline = 0.2
    session = _Session()
    outs, lanes = {}, {}
    for alias, (name, d) in enumerate((("timed", deadline),
                                       ("plain", None)), 1):
        outs[name], lanes[name] = _out(session, d, alias)
    timed, plain = lanes["timed"], lanes["plain"]
    size, n = 2_000, 0
    t0 = time.monotonic()
    while time.monotonic() - t0 < 4 * deadline:
        for out in outs.values():
            await out.write(n // 5, n % 5, b"x" * size,
                            group_start=n % 5 == 0)
        n += 1
        await asyncio.sleep(0.01)
    await _settle()
    assert timed.sheds >= 1 and timed.floor is not None
    assert session.resets and set(session.resets.values()) == {_DT}
    assert timed.cut_code == _DT and timed.expired == 0
    timed._probe(timed.floor)
    age = time.monotonic() - timed._oldest
    assert age < deadline + 0.15, age
    assert plain.sheds == 0 and plain.shed == 0 and plain.expired == 0
    assert plain.writer.tx_queued() >= n * size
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
    # The timed track's lane shed by time behind; nothing it delivers is
    # much older than its deadline.
    assert timed.bound == 0 and timed.cut_code == _DT
    assert timed.sheds >= 1, timed.sheds
    assert got["timed"] and len(got["timed"]) < total
    assert max(ages["timed"]) < _D_MS / 1000 + 0.4, max(ages["timed"])
    assert max(g for g, _ in got["timed"]) == _GROUPS - 1
    for gid in {g for g, _ in got["timed"]}:
        ids = sorted(o for g, o in got["timed"] if g == gid)
        assert ids == list(range(len(ids))), (gid, ids)
    assert path.resets and set(path.resets) == {_DT}, path.resets
    assert StreamResetCode.DELIVERY_TIMEOUT in resets["timed"], resets
    assert StreamResetCode.CANCELLED not in resets["timed"], resets


# -- loopback: a quiet scene, then a large keyframe the peer keeps up with --

_FPS = 30
_QUIET_S = 2
_SCENE_S = 1
_KEYFRAMES = {"scene-a": 256_000, "scene-b": 400_000}


class _Scene(PublishedTrack):
    """A quiet scene (2 KB keyframes, 300-byte frames, 1 s groups), then
    a scene change: a `keyframe`-byte frame and 30 KB frames."""

    def __init__(self, *args, keyframe=0, **kwargs):
        super().__init__(*args, **kwargs)
        self.keyframe = keyframe
        self.count = 0

    async def produce(self, out):
        frames = ([(2000 if i % _FPS == 0 else 300) for i in
                   range(_QUIET_S * _FPS)]
                  + [(self.keyframe if i == 0 else 30_000) for i in
                     range(_SCENE_S * _FPS)])
        for i, size in enumerate(frames):
            await out.write(i // _FPS, i % _FPS, bytes(size),
                            group_start=i % _FPS == 0)
            self.count += 1
            await asyncio.sleep(1 / _FPS)


@requires_certs
@pytest.mark.asyncio
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
@pytest.mark.parametrize("draft", [18, 22])
async def test_a_large_keyframe_after_a_quiet_scene_is_not_shed(draft,
                                                                use_quic):
    """Far over max(64 KiB, input rate x deadline), the keyframes reach a
    peer that keeps up, on both tracks of one session."""
    port = 16784 + 2 * (draft == 22) + (0 if use_quic else 1)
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
    got = {name: {} for name in _KEYFRAMES}
    resets = {name: [] for name in _KEYFRAMES}
    tracks = {}
    total = (_QUIET_S + _SCENE_S) * _FPS
    try:
        client = MOQTClient("localhost", port, path="/", use_quic=use_quic,
                            verify_tls=False, supported_drafts=draft)
        async with client.connect() as session:
            await session.client_session_init()
            for name, size in _KEYFRAMES.items():
                tracks[name] = _Scene(session, _NS, name, keyframe=size)
                tracks[name].attach()
            await session.publish_namespace(namespace=_NS,
                                            wait_response=True)
            sub = rx["session"]
            for name in _KEYFRAMES:
                def on_object(obj, _n, _t, group_id, *_, name=name):
                    if obj.payload:
                        got[name][(group_id, obj.object_id)] = len(
                            obj.payload)
                ok = await sub.subscribe(
                    _NS, name, forward=1, on_object=on_object,
                    parameters={ParamType.DELIVERY_TIMEOUT: _D_MS},
                    wait_response=True)
                sub.register_stream_end_handler(
                    ok.track_alias,
                    lambda g, _s, clean=True, code=0, name=name:
                        clean or resets[name].append(code))
            for _ in range(300):
                if all(len(g) >= total for g in got.values()):
                    break
                await asyncio.sleep(0.02)
            lanes = {name: tracks[name]._out.lanes[0] for name in _KEYFRAMES}
    finally:
        quic_server.close()

    for name, size in _KEYFRAMES.items():
        lane = lanes[name]
        assert lane.deadline == _D_MS / 1000 and lane.bound == 0
        assert tracks[name].count == total
        assert len(got[name]) == total, (name, len(got[name]))
        assert got[name][(_QUIET_S, 0)] == size
        assert (lane.sheds, lane.shed, lane.expired) == (0, 0, 0), name
        assert not resets[name], (name, resets[name])
