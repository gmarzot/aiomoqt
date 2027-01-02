"""A relayed track finds a session's subscriptions, lanes and stopped
streams by its id. Under churn on two tracks (joins, closes, aborts,
unsubscribes and resubscribes; raw QUIC and WT, fanout off and on) the index
matches a recount after every step, a closed session leaves nothing behind,
and the remaining viewers keep receiving. The stopped streams' index agrees
with their flat set through stops, resumes, sweeps and drops."""
import asyncio
import contextlib
import random
from types import SimpleNamespace

import pytest

from aiomoqt import subgroup_fanout
from aiomoqt.client import MOQTClient
from aiomoqt.track import PublishedTrack, SubscribedTrack
from aiomoqt.types import SessionCloseCode
from aiomoqt.tools import moq_interop_relay as relay

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._procs import free_udp_port

_NS = "index/churn"
_NAMES = ("video", "audio")
_KEYS = [((b"index", b"churn"), n.encode()) for n in _NAMES]
_STEPS = 18
_MAX_VIEWERS = 6
_DRAFT = 20


async def _until(cond, timeout=5.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not cond() and loop.time() < end:
        await asyncio.sleep(0.02)
    return cond()


class _Prod(PublishedTrack):
    async def produce(self, out):
        g = 0
        while True:
            for o in range(5):
                await out.write(g, o, b"x" * 200, group_start=o == 0)
                await asyncio.sleep(0.01)
            g += 1


class _Viewer:
    def __init__(self):
        self.stack = contextlib.AsyncExitStack()
        self.session = None
        self.subs = {}
        self.got = dict.fromkeys(_NAMES, 0)
        # The relay's side of the session.
        self.end = None

    def _object(self, name):
        self.got[name] += 1

    async def join(self, port, use_quic):
        self.session = await self.stack.enter_async_context(MOQTClient(
            "localhost", port, path="/", use_quic=use_quic,
            verify_tls=False, supported_drafts=_DRAFT).connect())
        await self.session.client_session_init()
        for name in _NAMES:
            await self.watch(name)

    async def watch(self, name):
        sub = SubscribedTrack(self.session, _NS, name,
                              on_object=lambda *_a: self._object(name))
        await sub.subscribe(timeout=5.0)
        self.subs[name] = sub

    def watching(self):
        return [n for n, s in self.subs.items() if not s.cancelled]


def _tracks():
    return [relay._tracks[k] for k in _KEYS]


def _stopped_agree(t):
    """`_stopped_of` partitions `_stopped` by session, with no empty set."""
    assert set().union(*t._stopped_of.values()) == t._stopped
    assert all(ks and all(k[0] == sk for k in ks)
               for sk, ks in t._stopped_of.items())


def _forgotten(t, sk):
    """Track `t` holds nothing of session id `sk`."""
    for table in (t._ds_of, t._tx_streams, t._stopped_of, t._sent_streams,
                  t._subgroup_timers, t._tx_written, t._tx_born,
                  t._fanout_hist, t._bands):
        assert sk not in table, table
    assert not any(k[0] == sk for k in t._stopped)
    assert not any(lane.track is t
                   for lane in relay._session_lanes.get(sk, ()))


def _check_index(viewers, gone):
    """The indexes against a recount; nothing left of the `gone`
    sessions' ids."""
    by_sid = {}
    for lane in relay._lanes:
        by_sid.setdefault(lane._sid, set()).add(lane)
    assert {k: set(v) for k, v in relay._session_lanes.items()} == by_sid
    assert not gone & relay._session_lanes.keys()
    held = {}
    for t in _tracks():
        seqs = [d.seq for d in t.downstream]
        assert seqs == sorted(seqs)
        mine = {}
        for d in t.downstream:
            mine.setdefault(id(d.session), []).append(d)
        assert t._ds_of == mine
        for sk, ds in mine.items():
            held[sk] = held.get(sk, 0) + len(ds)
        _stopped_agree(t)
        for sk in gone:
            _forgotten(t, sk)
    for sk in gone | {id(v.end) for v in viewers}:
        assert relay._ds_held.get(sk, 0) == held.get(sk, 0)


async def _flowing(viewers):
    """Every remaining subscription receives more objects."""
    before = [(v, dict(v.got)) for v in viewers]

    def moved():
        return all(v.got[n] > got[n] for v, got in before
                   for n in v.watching())
    assert await _until(moved, 3.0), [(v.got, got) for v, got in before]


@contextlib.asynccontextmanager
async def _relay(port, use_quic):
    relay._announced.clear()
    relay._tracks.clear()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=_DRAFT)
    handle = await server.serve()
    try:
        async with MOQTClient("localhost", port, path="/",
                              use_quic=use_quic, verify_tls=False,
                              supported_drafts=_DRAFT).connect() as pub:
            await pub.client_session_init()
            for name in _NAMES:
                _Prod(pub, _NS, name, priority=128).attach()
            await pub.publish_namespace(namespace=_NS, wait_response=True)
            yield
    finally:
        handle.close()
        relay._announced.clear()
        relay._tracks.clear()


@requires_certs
@pytest.mark.parametrize("fanout", [False, True], ids=["lanes", "fanout"])
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_the_index_follows_churn_on_two_tracks(use_quic, fanout,
                                                     monkeypatch):
    if fanout and not subgroup_fanout.available():
        pytest.skip("aiopquic without DestSet")
    monkeypatch.setattr(relay, "_fanout", fanout)
    rng = random.Random(f"{use_quic}-{fanout}")
    port = free_udp_port()
    viewers, gone, ended = [], set(), []
    async with _relay(port, use_quic):
        try:
            for step in range(_STEPS):
                joining = len(viewers) < 2 or (
                    len(viewers) < _MAX_VIEWERS and rng.random() < 0.45)
                if joining:
                    known = {id(v.end) for v in viewers}
                    v = _Viewer()
                    await v.join(port, use_quic)
                    (v.end,) = {d.session for t in _tracks()
                                for d in t.downstream
                                if id(d.session) not in known}
                    viewers.append(v)
                else:
                    v = rng.choice(viewers)
                    both = len(v.watching()) == len(_NAMES)
                    action = ("close", "abort", "unsubscribe" if both
                              else "resubscribe")[step % 3]
                    if action == "unsubscribe":
                        name = rng.choice(_NAMES)
                        v.subs[name].unsubscribe()
                        t = relay._tracks[_KEYS[_NAMES.index(name)]]
                        assert await _until(lambda: not any(
                            d.session is v.end for d in t.downstream))
                        _forgotten(t, id(v.end))
                    elif action == "resubscribe":
                        (name,) = set(_NAMES) - set(v.watching())
                        await v.watch(name)
                    else:
                        if action == "abort":
                            v.session.close(SessionCloseCode.INTERNAL_ERROR,
                                            "gone")
                        await v.stack.aclose()
                        viewers.remove(v)
                        # Held so its id is not reused here.
                        ended.append(v.end)
                        gone.add(id(v.end))
                        assert await _until(
                            lambda: id(v.end) not in relay._sessions)
                _check_index(viewers, gone)
                await _flowing(viewers)
        finally:
            for v in viewers:
                await v.stack.aclose()
    assert gone


class _Peer:
    """A session that records the streams FINed on it."""

    def __init__(self):
        self._moqt_session_closed = SimpleNamespace(done=lambda: True)
        self.fins = []

    def stream_write(self, sid, data, end_stream=False):
        self.fins.append(sid)


def test_stopped_streams_index_agrees_with_the_flat_set():
    track = relay._RelayedTrack(((b"index",), b"stopped"))
    peers = [_Peer() for _ in range(3)]
    keys = [(id(p), g, sg) for p in peers for g in range(8) for sg in range(3)]
    flat = set()
    rng = random.Random(7)
    for _ in range(400):
        op = rng.random()
        if op < 0.5:
            skey = rng.choice(keys)
            track._stop(skey)
            flat.add(skey)
        elif op < 0.7:
            sk = id(rng.choice(peers))
            subgroups = {(rng.randrange(8), rng.randrange(3))
                         for _ in range(4)}
            track._unstop(sk, subgroups)
            flat.difference_update([(sk, *k) for k in subgroups])
        elif op < 0.85:
            low = rng.randrange(8)
            track._sweep_stopped(low)
            flat = {k for k in flat if k[1] >= low}
        else:
            peer = rng.choice(peers)
            track.drop_session(peer)
            flat = {k for k in flat if k[0] != id(peer)}
        assert track._stopped == flat
        _stopped_agree(track)
        # A stream end is written unless its stream was stopped.
        for skey in keys:
            peer = next(p for p in peers if id(p) == skey[0])
            track._streams[skey] = (skey[1] * 3 + skey[2], None)
            del peer.fins[:]
            track._forward_one(peer, 1, skey[1], skey[2], None, None, None,
                               128, "END")
            assert bool(peer.fins) == (skey not in flat), skey
            track._streams.pop(skey, None)
    track.close()
