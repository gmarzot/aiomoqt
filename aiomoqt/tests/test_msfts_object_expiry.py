"""MSFTS per-object subgroups (pub_media --msfts-subgroup-ms object) and
expiry per object: the packager and stream layout, an object past the
delivery timeout dropped or its stream reset alone, queued or in the
transport, and over a lossy loopback path the later objects of the
group arriving while whole-group streams hold them up."""
import asyncio
import contextlib
import time
from types import SimpleNamespace

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.delivery import FanoutDelivery, SubgroupDelivery
from aiomoqt.media.msfts import MsftsTrackSubscriber, TS_PACKET, TsPackager
from aiomoqt.server import MOQTServer
from aiomoqt.track import PublishedTrack
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.tools import pub_media, sub_media
from aiomoqt.types import (
    SUBGROUP_ID_FIRST_OBJ, MOQTMessageType, ObjectStatus, StreamResetCode,
)
from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests.test_msfts import P, _ffmpeg_mpeg2, pack
from aiomoqt.tests.test_msfts_slices import _Peer, _publish
from aiomoqt.tests.test_msfts_tools import _past_catalog_psi
from aiomoqt.tests.test_pub_media_frindell import _argv
from aiomoqt.tests.test_pub_media_mtt import _paced_fifo
from aiomoqt.tests.test_pub_media_service import _serve, _stop, _until, _url

_PORT = 38450
_TRANSPORTS = pytest.mark.parametrize('use_quic', [True, False],
                                      ids=['quic', 'wt'])
_DRAFTS = pytest.mark.parametrize('draft', [18, 22])


# -- packager, CLI, stream layout -------------------------------------------

@pytest.mark.parametrize('draft', [18, 22])
async def test_per_object_puts_each_object_on_its_own_stream(tmp_path, draft):
    data = _ffmpeg_mpeg2(tmp_path / 'cbr.ts', seconds=3)
    p, objs = pack(data, packager=TsPackager(7, per_object=True))
    assert all(o.slice != o.key for o in objs)
    assert p.slices == len(objs) - p.groups
    streams = await _publish(objs, _Peer(draft))
    assert len(streams) == len(objs)
    payload = b''
    for i, (hdr, sobjs, fin, reset) in enumerate(streams):
        normal = [o for o in sobjs if o[1] == ObjectStatus.NORMAL]
        assert fin and reset is None and len(normal) == 1
        assert hdr.subgroup_id == normal[0][0]
        if hdr.subgroup_id:
            assert hdr.subgroup_id_mode == SUBGROUP_ID_FIRST_OBJ
        last_of_group = (i + 1 == len(streams)
                         or streams[i + 1][0].group_id != hdr.group_id)
        assert (sobjs[-1][1] == ObjectStatus.END_OF_GROUP) == last_of_group
        payload += normal[0][2]
    assert payload == data[P:]
    # Object IDs run on within a group, from 0 at each group.
    for a, b in zip(streams, streams[1:]):
        if a[0].group_id == b[0].group_id:
            assert b[0].subgroup_id == a[0].subgroup_id + 1
        else:
            assert b[0].subgroup_id == 0


def test_subgroup_ms_takes_object(monkeypatch, tmp_path):
    ts = tmp_path / 'in.ts'
    ts.write_bytes(b'')
    base = ('pub_media', 'moqt://localhost:1/', '--msfts', '--ts', str(ts))
    args = _argv(monkeypatch, *base, '--msfts-subgroup-ms', 'object')
    assert args.msfts_subgroup_ms == pub_media.SUBGROUP_OBJECT
    assert _argv(monkeypatch, *base, '--msfts-subgroup-ms',
                 '100').msfts_subgroup_ms == 100
    for bad in ('-1', 'objects', '1.5'):
        with pytest.raises(SystemExit):
            _argv(monkeypatch, *base, '--msfts-subgroup-ms', bad)


# -- expiry per object --------------------------------------------------------

class _TxPeer(_Peer):
    """_Peer whose transport holds back `held` streams: never released
    until reset. With `gate` cleared, stream opens wait."""

    def __init__(self, held=(), draft=18):
        super().__init__(draft)
        self.held = set(held)
        self.reset_at = {}
        self._quic = SimpleNamespace(
            stream_released=lambda sid: sid not in self.held,
            tx_data_ring_used=lambda sid: 0)

    async def open_uni_stream(self, *a, **kw):
        await self.gate.wait()
        return await super().open_uni_stream(*a, **kw)

    def stream_reset(self, sid, code):
        super().stream_reset(sid, code)
        self.held.discard(sid)
        self.reset_at[sid] = time.monotonic()


def _per_object(peer, deadline=None, subgroup_timeout=None):
    d = SubgroupDelivery(peer, 1)
    fan = FanoutDelivery([d])
    (lane,) = fan.lanes
    lane.deadline = deadline
    d.subgroup_timeout = subgroup_timeout
    return fan, lane, d


async def _put(fan, g, o, per_object=True, pause=0.005):
    if o and per_object:
        await fan.write(g, o, b'%d.%d' % (g, o), subgroup_start=True)
    else:
        await fan.write(g, o, b'%d.%d' % (g, o), group_start=o == 0)
    if pause:
        await asyncio.sleep(pause)
    else:
        for _ in range(5):
            await asyncio.sleep(0)


def _layout(peer):
    return [(h.group_id, h.subgroup_id,
             [o[0] for o in objs if o[1] == ObjectStatus.NORMAL], fin, r)
            for h, objs, fin, r in peer.parsed()]


async def test_a_queued_object_past_its_age_is_dropped_alone(monkeypatch):
    from aiomoqt import delivery
    now = [100.0]
    monkeypatch.setattr(delivery.time, 'monotonic', lambda: now[0])
    peer = _TxPeer()
    fan, lane, _d = _per_object(peer, deadline=0.1)
    await _put(fan, 0, 0, pause=0)
    await _put(fan, 0, 1, pause=0)
    peer.gate.clear()
    await _put(fan, 0, 2, pause=0)                # its open waits
    await _put(fan, 0, 3, pause=0)                # queued behind it, then too old
    await _put(fan, 0, 4, pause=0)
    now[0] += 1.0
    await _put(fan, 0, 5, pause=0)
    await _put(fan, 0, 6, pause=0)
    peer.gate.set()
    fan.end_group()
    await fan.close()
    assert _layout(peer) == [(0, 0, [0], True, None), (0, 1, [1], True, None),
                             (0, 2, [2], True, None), (0, 5, [5], True, None),
                             (0, 6, [6], True, None)]
    assert lane.expired == 2


@pytest.mark.parametrize('joins', [False, True], ids=['first', 'joining'])
async def test_an_expired_group_start_leaves_the_group(monkeypatch, joins):
    """A peer sent no subgroup start yet loses only object 0."""
    from aiomoqt import delivery
    now = [100.0]
    monkeypatch.setattr(delivery.time, 'monotonic', lambda: now[0])
    peer = _TxPeer()
    if joins:
        fan, _lane, _d = _per_object(_TxPeer())
        await _put(fan, 0, 0, pause=0)
        await _put(fan, 0, 1, pause=0)
        lane = fan.add(SubgroupDelivery(peer, 1), deadline=0.1)
    else:
        fan, lane, _d = _per_object(peer, deadline=0.1)
    peer.gate.clear()
    await _put(fan, 1, 0, pause=0)       # its open waits
    await _put(fan, 2, 0, pause=0)       # queued behind it, then too old
    now[0] += 1.0
    await _put(fan, 2, 1, pause=0)
    await _put(fan, 2, 2, pause=0)
    peer.gate.set()
    fan.end_group()
    await fan.close()
    assert [x[:3] for x in _layout(peer)] == [(1, 0, [0]), (2, 1, [1]),
                                              (2, 2, [2])]
    assert lane.expired == 1


async def test_stats_line_and_event_count_expired(capsys):
    track = SimpleNamespace(expired=3, demand=(1, 1), subscriptions=())
    pub = SimpleNamespace(tracks={'t': track}, sessions=[1])
    events = SimpleNamespace(t0=time.monotonic(), rows=[])
    events.emit = lambda kind, **kw: events.rows.append(kw)
    task = asyncio.ensure_future(pub_media._report_stats(
        {'t': pub_media._TrackStats()}, 0.01, pub, events))
    await asyncio.sleep(0.05)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert '· expired 3' in capsys.readouterr().out
    assert events.rows[0]['tracks']['t']['expired'] == 3


async def test_an_object_in_the_transport_is_reset_at_its_age():
    """Stream 11 carries object 2; the transport never acknowledges it.
    It is reset once object 2 is past the 50 ms timeout, long before
    the 10 s SUBGROUP_DELIVERY_TIMEOUT after its FIN."""
    peer = _TxPeer(held={11})
    fan, _lane, d = _per_object(peer, deadline=0.05, subgroup_timeout=10.0)
    t0 = time.monotonic()
    for o in range(4):
        await _put(fan, 0, o)
    await asyncio.sleep(0.12)
    assert peer.resets == {11: StreamResetCode.DELIVERY_TIMEOUT}
    assert peer.reset_at[11] - t0 < 0.1
    for o in range(4, 6):
        await _put(fan, 0, o)
    fan.end_group()
    await fan.close()
    assert _layout(peer) == [
        (0, 0, [0], True, None), (0, 1, [1], True, None),
        (0, 2, [2], True, StreamResetCode.DELIVERY_TIMEOUT),
        (0, 3, [3], True, None), (0, 4, [4], True, None),
        (0, 5, [5], True, None)]
    assert d._subgroups.expired == 1


async def test_an_object_fined_past_its_age_is_reset_at_once():
    """The FIN of object 2's stream comes with object 3, after object 2
    is already past the timeout: the reset follows the FIN at once."""
    peer = _TxPeer(held={11})
    fan, _lane, _d = _per_object(peer, deadline=0.05)
    for o in range(3):
        await _put(fan, 0, o)
    await asyncio.sleep(0.08)
    assert not peer.resets
    await _put(fan, 0, 3)
    await asyncio.sleep(0.02)
    assert peer.resets == {11: StreamResetCode.DELIVERY_TIMEOUT}
    await fan.close()


async def test_the_subgroup_timeout_alone_resets_per_object_streams():
    """Without an object timeout, SUBGROUP_DELIVERY_TIMEOUT already
    expires one object's stream, counted from its FIN."""
    peer = _TxPeer(held={11})
    fan, lane, d = _per_object(peer, subgroup_timeout=0.05)
    for o in range(4):
        await _put(fan, 0, o)
    fin_at = time.monotonic()
    await asyncio.sleep(0.12)
    assert peer.resets == {11: StreamResetCode.DELIVERY_TIMEOUT}
    assert peer.reset_at[11] - fin_at >= 0.04
    await fan.close()


async def test_whole_group_streams_keep_the_fin_timer():
    """One subgroup per group: the object timeout resets nothing in the
    transport; the group stream is reset only at its FIN plus
    SUBGROUP_DELIVERY_TIMEOUT."""
    peer = _TxPeer(held={3})
    fan, lane, d = _per_object(peer, deadline=0.05)
    for o in range(4):
        await _put(fan, 0, o, per_object=False)
    fan.end_group()
    await asyncio.sleep(0.12)
    assert not peer.resets and d._subgroups is None
    await fan.close()
    peer = _TxPeer(held={3})
    fan, lane, d = _per_object(peer, deadline=0.05, subgroup_timeout=0.1)
    for o in range(4):
        await _put(fan, 0, o, per_object=False)
    await asyncio.sleep(0.15)
    assert not peer.resets
    fan.end_group()
    fin_at = time.monotonic()
    await asyncio.sleep(0.15)
    assert peer.resets == {3: StreamResetCode.DELIVERY_TIMEOUT}
    assert peer.reset_at[3] - fin_at >= 0.09
    assert _layout(peer) == [(0, 0, [0, 1, 2, 3], True,
                              StreamResetCode.DELIVERY_TIMEOUT)]
    await fan.close()


async def test_predicted_late_drops_before_the_write(monkeypatch):
    """AIOMOQT_PREDICT_LATE=1: an object whose age plus half the RTT is
    past the timeout is not written; a younger one is."""
    monkeypatch.setenv('AIOMOQT_PREDICT_LATE', '1')
    peer = _TxPeer()
    peer._quic.path_quality = lambda: {'rtt': 180_000, 'pacing_rate': 0}
    fan, lane, _d = _per_object(peer, deadline=0.1)
    await _put(fan, 0, 0)
    await _put(fan, 0, 1)
    peer.gate.clear()
    await _put(fan, 0, 2)                # its open waits
    await _put(fan, 0, 3)                # 30 ms old + 90 ms one way
    await asyncio.sleep(0.03)
    await fan.write(0, 4, b'0.4', subgroup_start=True)
    peer.gate.set()
    fan.end_group()
    await fan.close()
    assert [x[1] for x in _layout(peer)] == [0, 1, 2, 4]
    assert lane.expired == lane.predicted == 1


# -- loopback: pub_media to sub_media -----------------------------------------

@requires_certs
@_DRAFTS
@_TRANSPORTS
async def test_per_object_ts_round_trips_byte_for_byte(monkeypatch, tmp_path,
                                                       draft, use_quic):
    data = _ffmpeg_mpeg2(tmp_path / 'cbr.ts', seconds=4)
    out = tmp_path / 'out.ts'
    port = _PORT + 2 * (draft == 22) + (not use_quic)
    url = _url(port, use_quic)
    ns = f'per-object/{port}'
    seen = set()
    orig = MsftsTrackSubscriber._on_object

    def spy(self, msg, size, recv_us, group_id, subgroup_id):
        if getattr(msg, 'status', 0) == ObjectStatus.NORMAL:
            seen.add((group_id, subgroup_id, msg.object_id))
        orig(self, msg, size, recv_us, group_id, subgroup_id)
    monkeypatch.setattr(MsftsTrackSubscriber, '_on_object', spy)
    pub_args = _argv(monkeypatch, 'pub_media', url, '-k', '--draft',
                     str(draft), '-t', '20', '--pub-ns', '-N', ns, '--stats',
                     '0', '--ts', _paced_fifo(tmp_path, data, 4), '--msfts',
                     '--msfts-subgroup-ms', 'object')
    sub_args = _argv(monkeypatch, 'sub_media', url, '-k', '--draft',
                     str(draft), '-N', ns, '--ts-out', str(out), '-t', '30')
    srv, handle = await _serve(port, use_quic, draft)
    try:
        pub = asyncio.ensure_future(pub_media.run(pub_args))
        await _until(lambda: relay._announced or pub.done(), 10)
        sub = asyncio.ensure_future(sub_media.run(sub_args))
        await asyncio.wait_for(pub, 35)
        await asyncio.sleep(0.5)
        sub.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            assert await sub == 0
    finally:
        await _stop(srv, handle)
    got = out.read_bytes()
    assert got, "no objects delivered"
    assert data.endswith(_past_catalog_psi(got, data))
    # Every object crossed the relay as its own subgroup.
    assert len(seen) > 100
    assert all(sg == oid for _g, sg, oid in seen), sorted(seen)[:20]


# -- loopback: a path that drops everything for a while ---------------------

class _LossyPath:
    """A UDP forwarder from `port` to `upstream` that drops every
    datagram, both ways, while stalled."""

    def __init__(self, port, upstream):
        self.port, self.upstream = port, upstream
        self.until = 0.0
        self.client = None
        self.front = self.back = None

    def stall(self, seconds):
        self.until = time.monotonic() + seconds

    def _open(self):
        return time.monotonic() >= self.until

    async def start(self):
        loop = asyncio.get_running_loop()
        path = self

        class Front(asyncio.DatagramProtocol):
            def datagram_received(self, data, addr):
                path.client = addr
                if path._open():
                    path.back.sendto(data)

        class Back(asyncio.DatagramProtocol):
            def datagram_received(self, data, addr):
                if path._open() and path.client is not None:
                    path.front.sendto(data, path.client)

        self.front, _ = await loop.create_datagram_endpoint(
            Front, local_addr=('127.0.0.1', self.port))
        self.back, _ = await loop.create_datagram_endpoint(
            Back, remote_addr=('127.0.0.1', self.upstream))

    def close(self):
        for t in (self.front, self.back):
            if t is not None:
                t.close()


_D_MS = 100
_GROUPS = 3
_PER_GROUP = 100
_STEP = 0.01
_STALL_AT = (1, 30)
_STALL_S = 0.4


def _payload(g, o):
    return b'\x47' + bytes([g, o]) + bytes(TS_PACKET - 3)


class _Paced(PublishedTrack):
    """_GROUPS groups of _PER_GROUP objects every _STEP s, each its own
    subgroup with `per_object`; records when each was made."""

    per_object = True
    born: dict = {}
    on_stall = None

    async def produce(self, out):
        for g in range(_GROUPS):
            for o in range(_PER_GROUP):
                if (g, o) == _STALL_AT and self.on_stall is not None:
                    self.on_stall()
                self.born[(self.trackname, g, o)] = time.monotonic()
                if o and self.per_object:
                    await out.write(g, o, _payload(g, o), subgroup_start=True)
                else:
                    await out.write(g, o, _payload(g, o), group_start=o == 0)
                await asyncio.sleep(_STEP)


async def _through_stall(port, use_quic, draft, per_object):
    """Two tracks from a client publisher to a server subscriber across
    _LossyPath, stalled _STALL_S at _STALL_AT under a _D_MS delivery
    timeout; returns per track (arrivals {(g, o): s late}, released
    in order, publisher's expired count)."""
    names = ('a', 'b')
    server = MOQTServer(host='localhost', port=port, certificate=CERT,
                        private_key=KEY, path='/', use_quic=use_quic,
                        supported_drafts=draft)
    rx = {}

    async def on_publish_namespace(session, msg):
        rx['session'] = session
        session.publish_namespace_ok(msg)
    server.register_handler(MOQTMessageType.PUBLISH_NAMESPACE,
                            on_publish_namespace)
    handle = await server.serve()
    path = _LossyPath(port + 100, port)
    await path.start()
    born = {}
    arrived = {n: {} for n in names}
    released = {n: [] for n in names}
    tracks = {}
    try:
        client = MOQTClient('localhost', port + 100, path='/',
                            use_quic=use_quic, verify_tls=False,
                            supported_drafts=draft)
        async with client.connect() as ps:
            await ps.client_session_init()
            for n in names:
                t = tracks[n] = _Paced(ps, 'expiry', n, object_size=TS_PACKET)
                t.per_object, t.born = per_object, born
                t.on_stall = (lambda: path.stall(_STALL_S)) if n == 'a' else None
                t.object_delivery_timeout = _D_MS
                t.subgroup_delivery_timeout = _D_MS
                t.attach()
            await ps.publish_namespace(namespace='expiry', wait_response=True)
            for n in names:
                def arrival(msg, _rx, g, _sg, _f, n=n):
                    if getattr(msg, 'status', 0) == ObjectStatus.NORMAL:
                        arrived[n][(g, msg.object_id)] = time.monotonic()
                sub = MsftsTrackSubscriber(
                    rx['session'], 'expiry', n, on_arrival=arrival,
                    on_frame=lambda f, g, o, n=n: released[n].append((g, o)))
                await sub.subscribe()
            last = (_GROUPS - 1, _PER_GROUP - 1)
            deadline = time.monotonic() + _GROUPS * _PER_GROUP * _STEP + 10
            while (not all(last in a for a in arrived.values())
                   and time.monotonic() < deadline):
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.3)
            expired = {n: tracks[n].expired for n in names}
    finally:
        path.close()
        handle.close()
    return {n: ({k: t - born[(n,) + k] for k, t in arrived[n].items()},
                released[n], expired[n]) for n in names}


@requires_certs
@_DRAFTS
@_TRANSPORTS
async def test_a_stall_loses_only_objects_past_their_age(draft, use_quic):
    port = _PORT + 20 + 2 * (draft == 22) + (not use_quic)
    per_obj = await _through_stall(port, use_quic, draft, per_object=True)
    whole = await _through_stall(port + 4, use_quic, draft, per_object=False)
    every = {(g, o) for g in range(_GROUPS) for o in range(_PER_GROUP)}
    g, at = _STALL_AT
    for n in ('a', 'b'):
        late, order, expired = per_obj[n]
        state = dict(track=n, lost=sorted(every - set(late)),
                     worst=max(late.values()), expired=expired)
        assert late, f"{n}: no objects delivered"
        lost = every - set(late)
        assert lost and expired, state
        # What is lost was made during the stall.
        assert all(lg == g and at - 2 <= lo < at + _STALL_S / _STEP
                   for lg, lo in lost), state
        # The rest of the stalled group, and every later group, arrives.
        assert all((g, o) in late for o in range(_PER_GROUP - 15, _PER_GROUP))
        assert all(k in late for k in every if k[0] > g), state
        # In order, and released past the gap.
        assert order == sorted(set(order)) and (g + 1, 0) in order, state
        w_late, w_order, w_expired = whole[n]
        # Whole-group streams hold the group's later objects behind the
        # stall: they arrive past the timeout.
        assert max(w_late.values()) > _D_MS / 1000, n
        assert max(w_late.values()) > max(
            v for k, v in late.items() if k[0] == g and k[1] >= at), n
