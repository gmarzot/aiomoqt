"""A publisher that restarts without PUBLISH_DONE: its new session joins
the track as a further feed while the old one lingers, and once the old
one is gone its groups start again far below what the relay holds. The
relay then ends the track for its subscribers with PUBLISH_DONE and serves
the restarted publisher's objects as a fresh track; an active track keeps
flowing with no subscriber. While both feeds are live, such objects are
copies. Two tracks on one session, PUBLISHed or announced, d18 and d22,
over raw QUIC and WebTransport."""
import asyncio
import contextlib

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.messages import SubgroupHeader
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.track import PublishedTrack, SubscribedTrack

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._relay_wait import until_published

pytestmark = requires_certs

_PORT = 38100
_NS = "restart/ns"
_TRACKS = ("video", "audio")
_PERIOD = 0.05
_OBJECTS = 4
# The first publisher's first group; the restarted one starts at 0.
_OLD_FIRST = 1000
_DRAFTS = pytest.mark.parametrize("draft", [18, 22])
_FLOWS = pytest.mark.parametrize("flow", ["publish", "announce"])
_TRANSPORTS = pytest.mark.parametrize("use_quic", [True, False],
                                      ids=["quic", "wt"])


def _port(case, draft, flow, use_quic):
    return (_PORT + 20 * case + 4 * (draft == 22) + 2 * (flow == "announce")
            + (not use_quic))


class _Numbered(PublishedTrack):
    """One subgroup of _OBJECTS objects every _PERIOD, groups counting up
    from `first`, payloads b"<tag>:<group>.<object>". Once `stopped` it
    sends nothing, its session left open."""

    first = 0
    tag = b""
    stopped = False

    async def generate(self, session, track_alias):
        sub = self._sub_for(session)
        group = self.first
        while not sub.done and relay._session_live(session):
            await asyncio.sleep(_PERIOD)
            if sub.done or not relay._session_live(session):
                return
            if self.stopped:
                continue
            if not sub.forward:
                group += 1
                continue
            try:
                sid = await session.open_uni_stream()
                hdr = SubgroupHeader(
                    track_alias=track_alias, group_id=group, subgroup_id=0,
                    publisher_priority=128, extensions_present=True,
                    prof=session._profile)
                session.stream_write(sid, hdr.serialize().data)
                for i in range(_OBJECTS):
                    buf = hdr.next_object(
                        payload=b"%s:%d.%d" % (self.tag, group, i),
                        extensions=None, object_id=i)
                    await session.stream_write_drain(
                        sid, buf.data, end_stream=i == _OBJECTS - 1)
            except Exception:
                return
            self._largest = (group, _OBJECTS - 1)
            group += 1


class _Rx:
    """Subscriptions to both _TRACKS on one session: what each received,
    and its PUBLISH_DONEs."""

    def __init__(self, session):
        self.session = session
        self.objects = {n: [] for n in _TRACKS}
        self.done = {n: [] for n in _TRACKS}

    async def subscribe(self):
        for name in _TRACKS:
            await SubscribedTrack(
                self.session, _NS, name,
                on_object=lambda m, _s, _t, g, _sg, n=name:
                    self.objects[n].append(
                        (g, m.object_id, bytes(m.payload))),
                on_done=lambda d, n=name: self.done[n].append(d),
            ).subscribe(timeout=8.0)

    def groups(self, name) -> set:
        return {g for g, _o, _p in self.objects[name]}

    def assert_from(self, tag, low, high):
        """Every object is `tag`'s, groups in [low, high), each Location
        once; every group but the first and newest arrived whole."""
        for name, objs in self.objects.items():
            assert objs, f"no {name} objects"
            assert len({(g, o) for g, o, _p in objs}) == len(objs), name
            got = {}
            for g, o, p in objs:
                assert p == b"%s:%d.%d" % (tag, g, o), (name, g, o, p)
                assert low <= g < high, (name, g)
                got.setdefault(g, set()).add(o)
            whole = sorted(got)[1:-1]
            assert whole, f"{name}: too few groups {sorted(got)}"
            assert whole == list(range(whole[0], whole[-1] + 1)), sorted(got)
            for g in whole:
                assert got[g] == set(range(_OBJECTS)), (name, g, got[g])


def _relayed():
    ns = relay._ns_tuple(_NS)
    return [relay._tracks.get((ns, n.encode())) for n in _TRACKS]


def _reset():
    relay._announced.clear()
    relay._announce_requests.clear()
    relay._tracks.clear()
    relay._track_subs.clear()


async def _until(cond, timeout=6.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not cond() and loop.time() < deadline:
        await asyncio.sleep(0.02)
    return cond()


@contextlib.asynccontextmanager
async def _relay(port, use_quic, draft, active=False):
    """Yields connect(): a session to an in-process relay, which closes
    with the context unless closed before. With `active`, both tracks are
    active tracks and an unwatched track pauses quickly."""
    _reset()
    if active:
        relay._active_rules = [relay._active_rule("restart/ns")]
        relay._pause_after = 0.3
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    try:
        async with contextlib.AsyncExitStack() as stack:
            async def connect():
                client = MOQTClient("localhost", port, path="/",
                                    use_quic=use_quic, verify_tls=False,
                                    supported_drafts=draft)
                cm = client.connect()
                s = await cm.__aenter__()
                stack.push_async_callback(cm.__aexit__, None, None, None)
                await s.client_session_init()
                s.close_now = lambda: cm.__aexit__(None, None, None)
                return s
            yield connect
    finally:
        relay._active_rules = []
        relay._pause_after = relay.PAUSE_AFTER_S
        handle.close()
        _reset()


async def _publisher(connect, flow, first, tag):
    """A session publishing both _TRACKS by `flow`, groups from `first`."""
    s = await connect()
    tracks = {}
    for name in _TRACKS:
        t = tracks[name] = _Numbered(s, _NS, name)
        t.first, t.tag = first, tag
        if flow == "publish":
            await t.publish(announce_namespace=False, publish_track=True,
                            forward=1)
        else:
            t.attach()
    if flow == "publish":
        await until_published(_NS, _TRACKS)
    else:
        await s.publish_namespace(namespace=_NS, wait_response=True)
    return s, tracks


async def _restarted(connect, flow, olds=None):
    """The serving publisher goes silent with its session open, a new one
    starting at group 0 joins each track as a further feed, and the old
    session then closes. Returns the new one's (session, tracks)."""
    old, old_tracks = connect.old
    for t in old_tracks.values():
        t.stopped = True
    olds = olds or _relayed()
    new = await _publisher(connect, flow, 0, b"B")
    assert await _until(lambda: all(len(t.standby) == 1 for t in olds))
    assert await _until(lambda: all(t.merge.copies for t in olds))
    await old.close_now()
    return new


@pytest.mark.asyncio
@_DRAFTS
@_FLOWS
@_TRANSPORTS
async def test_a_restarted_publisher_replaces_the_track(draft, flow,
                                                        use_quic):
    async with _relay(_port(0, draft, flow, use_quic), use_quic,
                      draft) as connect:
        connect.old = await _publisher(connect, flow, _OLD_FIRST, b"A")
        rx = _Rx(await connect())
        await rx.subscribe()
        assert await _until(lambda: all(len(rx.groups(n)) >= 3
                                        for n in _TRACKS))
        olds = _relayed()
        await _restarted(connect, flow, olds)
        # Ended for the subscriber; the old feed's objects only reached it.
        assert await _until(lambda: all(rx.done.values())), rx.done
        rx.assert_from(b"A", _OLD_FIRST, 2 * _OLD_FIRST)
        assert _relayed() == olds
        assert all(t.feed is not None and not t.standby for t in olds)
        assert await _until(lambda: all(
            t.largest is not None and t.largest[0] < _OLD_FIRST
            for t in olds))
        rx2 = _Rx(rx.session)
        await rx2.subscribe()
        assert await _until(lambda: all(len(rx2.groups(n)) >= 5
                                        for n in _TRACKS))
        rx2.assert_from(b"B", 0, _OLD_FIRST)
        assert not any(rx2.done.values()), rx2.done


@pytest.mark.asyncio
@_DRAFTS
@_TRANSPORTS
async def test_an_active_track_keeps_flowing_after_a_restart(draft,
                                                             use_quic):
    async with _relay(_port(1, draft, "publish", use_quic), use_quic, draft,
                      active=True) as connect:
        connect.old = await _publisher(connect, "publish", _OLD_FIRST, b"A")
        olds = _relayed()
        assert await _until(lambda: all(len(t._cache.groups()) >= 3
                                        for t in olds))
        await _restarted(connect, "publish", olds)
        assert await _until(lambda: all(
            t._cache and t._cache.groups()[-1] < _OLD_FIRST for t in olds))
        assert all(t.active and not t.paused for t in olds)
        assert all(min(t._cache.groups()) < _OLD_FIRST for t in olds)
        # Past --pause-after with no subscriber: still flowing.
        before = [t._objects_in for t in olds]
        await asyncio.sleep(4 * relay._pause_after)
        assert all(not t.paused and t._objects_in > n
                   for t, n in zip(olds, before))
        assert _relayed() == olds
        rx = _Rx(await connect())
        await rx.subscribe()
        assert await _until(lambda: all(len(rx.groups(n)) >= 4
                                        for n in _TRACKS))
        rx.assert_from(b"B", 0, _OLD_FIRST)
        assert not any(rx.done.values()), rx.done


@pytest.mark.asyncio
@_DRAFTS
@_FLOWS
@_TRANSPORTS
async def test_objects_below_the_floor_are_copies_while_two_feeds_live(
        draft, flow, use_quic):
    async with _relay(_port(2, draft, flow, use_quic), use_quic,
                      draft) as connect:
        await _publisher(connect, flow, _OLD_FIRST, b"A")
        rx = _Rx(await connect())
        await rx.subscribe()
        assert await _until(lambda: all(len(rx.groups(n)) >= 3
                                        for n in _TRACKS))
        olds = _relayed()
        await _publisher(connect, flow, 0, b"B")
        assert await _until(lambda: all(len(t.standby) == 1 for t in olds))
        copies = [t.merge.copies for t in olds]
        assert await _until(lambda: all(t.merge.copies > c + 4 * _OBJECTS
                                        for t, c in zip(olds, copies)))
        seen = {n: len(rx.groups(n)) for n in _TRACKS}
        assert await _until(lambda: all(len(rx.groups(n)) >= seen[n] + 4
                                        for n in _TRACKS))
        assert _relayed() == olds
        assert all(len(t.standby) == 1 for t in olds)
        assert not any(rx.done.values()), rx.done
        rx.assert_from(b"A", _OLD_FIRST, 2 * _OLD_FIRST)
