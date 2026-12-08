"""Per-object subgroup streams after an outage: each track's unsent
backlog completes oldest first. An object already in packets when the
outage hit waits for the transport to find it lost, and new data may
pass it meanwhile, but not most of the backlog. Without stream chains,
on a round-robin band, most of the backlog does pass older objects."""
import asyncio
import time

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.media.msfts import TS_PACKET
from aiomoqt.server import MOQTServer
from aiomoqt.track import PublishedTrack
from aiomoqt.types import MOQTMessageType
from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests.test_msfts_object_expiry import _LossyPath

_PORT = 38700
_NAMES = ('a', 'b')
_GROUPS = 4
_PER_GROUP = 60
_STEP = 0.003
_STALL_AT = (1, 0)
_STALL_S = 0.4
_SIZE = 21 * TS_PACKET      # several packets an object
_RATE = 4_000_000           # bytes/s after the outage
_TRANSPORTS = pytest.mark.parametrize('use_quic', [True, False],
                                      ids=['quic', 'wt'])


class _PacedPath(_LossyPath):
    """_LossyPath forwarding the publisher's datagrams in order at
    _RATE, with 20 ms each way."""

    DELAY = 0.02

    def __init__(self, port, upstream):
        super().__init__(port, upstream)
        self.free = 0.0

    async def start(self):
        await super().start()
        loop = asyncio.get_running_loop()
        back, front = self.back, self.front
        path = self

        class Later:
            def __init__(self, send, paced):
                self.send, self.paced = send, paced

            def sendto(self, data, *addr):
                at = loop.time()
                if self.paced:
                    at = path.free = max(at, path.free) + len(data) / _RATE
                loop.call_at(at + path.DELAY, self.send, data, *addr)

            def close(self):
                pass
        self._real = (front, back)
        self.back = Later(back.sendto, True)
        self.front = Later(front.sendto, False)

    def close(self):
        for t in self._real:
            t.close()


class _Paced(PublishedTrack):
    """_GROUPS groups of _PER_GROUP objects, one every _STEP s."""

    on_stall = None

    async def produce(self, out):
        t0 = time.monotonic()
        for n in range(_GROUPS * _PER_GROUP):
            g, o = divmod(n, _PER_GROUP)
            if (g, o) == _STALL_AT and self.on_stall is not None:
                self.on_stall()
            data = _tag(self.trackname, g, o).ljust(_SIZE, b'\0')
            if o:
                await out.write(g, o, data, subgroup_start=True)
            else:
                await out.write(g, o, data, group_start=True)
            await asyncio.sleep(max(0, t0 + (n + 1) * _STEP
                                    - time.monotonic()))


def _tag(name, g, o):
    return b'<%s.%d.%d>' % (name.encode(), g, o)


async def _drain(port, use_quic, draft, scheduling):
    """Both tracks through the outage; returns the arrivals as (track,
    group, object), the objects wholly in packets but not arrived when it
    ended (lost) and those of which no byte was sent (unsent), and each
    stream's (chain, order)."""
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
    path = _PacedPath(port + 1, port)
    await path.start()
    arrived, sids, chains = [], {}, {}
    lost, unsent = set(), set()
    try:
        client = MOQTClient('localhost', port + 1, path='/',
                            use_quic=use_quic, verify_tls=False,
                            supported_drafts=draft)
        client.stream_scheduling = scheduling
        async with client.connect() as ps:
            await ps.client_session_init()
            opened = ps.open_uni_stream

            async def open_uni_stream(initial=b'', **kw):
                sid = await opened(initial=initial, **kw)
                i = bytes(initial[:64]).find(b'<')
                name, g, o = bytes(initial[i + 1:initial.index(
                    b'>', i)]).split(b'.')
                key = (name.decode(), int(g), int(o))
                sids[key] = sid, len(initial)
                chains[key] = kw.get('chain'), kw.get('order')
                return sid
            ps.open_uni_stream = open_uni_stream

            def ended():
                seen = set(arrived)
                for key, (sid, size) in sids.items():
                    sent = ps._quic.tx_sent_bytes(sid)
                    if key not in seen:
                        if sent >= size:
                            lost.add(key)
                        elif not sent:
                            unsent.add(key)

            def stall():
                path.stall(_STALL_S)
                asyncio.get_running_loop().call_later(_STALL_S, ended)
            for n in _NAMES:
                t = _Paced(ps, 'order', n, object_size=_SIZE)
                t.on_stall = stall if n == 'a' else None
                t.attach()
            await ps.publish_namespace(namespace='order', wait_response=True)
            for n in _NAMES:
                def on_object(msg, *_a, n=n):
                    if msg.payload:
                        _, g, o = bytes(msg.payload[:32]).split(
                            b'>')[0].split(b'.')
                        arrived.append((n, int(g), int(o)))
                await rx['session'].subscribe('order', n, forward=1,
                                              on_object=on_object,
                                              wait_response=True)
            total = len(_NAMES) * _GROUPS * _PER_GROUP
            deadline = time.monotonic() + 15
            while len(arrived) < total and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
    finally:
        path.close()
        handle.close()
    return arrived, lost, unsent, chains


def _most_overtaken(arrived, name):
    """The most later objects of the track any one object came after."""
    mine = [k for k in arrived if k[0] == name]
    return max(sum(x > k for x in mine[:i]) for i, k in enumerate(mine))


def _check_all_arrived(arrived):
    assert len(arrived) == len(set(arrived)) == (
        len(_NAMES) * _GROUPS * _PER_GROUP)


@requires_certs
@pytest.mark.parametrize('draft', [18, 22])
@_TRANSPORTS
async def test_a_backlog_completes_oldest_first(draft, use_quic):
    port = _PORT + 4 * (draft == 22) + 2 * (not use_quic)
    arrived, lost, unsent, chains = await _drain(port, use_quic, draft,
                                                 'chain')
    _check_all_arrived(arrived)
    # One chain a track, ranked by group.
    assert len({c for c, _ in chains.values()}) == len(_NAMES)
    assert all(c and order == g for (_n, g, _o), (c, order) in chains.items())
    for n in _NAMES:
        backlog = [k for k in arrived if k[0] == n and k in unsent]
        assert any(k[0] == n for k in lost) and len(backlog) > _PER_GROUP
        assert backlog == sorted(backlog)
        # Nothing never sent is passed by a later object.
        seen = [k for k in arrived if k[0] == n]
        top = seen[0]
        for k in seen:
            assert k not in unsent or k >= top, (k, top)
            top = max(top, k)
        assert _most_overtaken(arrived, n) < len(backlog) / 2


@requires_certs
@_TRANSPORTS
async def test_unchained_streams_on_an_even_band_rotate(use_quic):
    port = _PORT + 10 + 2 * (not use_quic)
    arrived, _lost, unsent, chains = await _drain(port, use_quic, 22,
                                                  'round_robin')
    _check_all_arrived(arrived)
    assert {c for c, _ in chains.values()} == {None}
    assert max(_most_overtaken(arrived, n) for n in _NAMES) > len(unsent) / 4
