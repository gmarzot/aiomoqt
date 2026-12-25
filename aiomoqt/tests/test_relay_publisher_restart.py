"""A publisher that restarts without PUBLISH_DONE: its new session joins
the track as a further feed while the old one lingers, and once the old
one is gone its groups start again far below what the relay holds. The
relay then ends the track for its subscribers with PUBLISH_DONE and serves
the restarted publisher's objects as a fresh track; an active track keeps
flowing with no subscriber. While both feeds are live, such objects are
copies. A track with one small object per group, whose cache holds every
group, restarts with its sibling. A publisher silent past a group's time is
passed over without waiting for its session to close, while two live
publishers keep the track. Two tracks on one session, PUBLISHed or
announced, d18 and d22, over raw QUIC and WebTransport."""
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
    """One subgroup of `objects` objects every `period`, groups counting up
    from `first`, payloads b"<tag>:<group>.<object>" then `pad`; with
    `paced`, the objects spread over the period. Once `stopped` it sends
    nothing, its session left open."""

    first = 0
    tag = b""
    stopped = False
    objects = _OBJECTS
    pad = b""
    period = _PERIOD
    paced = False

    async def generate(self, session, track_alias):
        sub = self._sub_for(session)
        group = self.first
        n = self.objects
        step = self.period / n if self.paced else 0.0
        while not sub.done and relay._session_live(session):
            await asyncio.sleep(step or self.period)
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
                for i in range(n):
                    if step and i:
                        await asyncio.sleep(step)
                    buf = hdr.next_object(
                        payload=b"%s:%d.%d" % (self.tag, group, i) + self.pad,
                        extensions=None, object_id=i)
                    await session.stream_write_drain(
                        sid, buf.data, end_stream=i == n - 1)
            except Exception:
                return
            self._largest = (group, n - 1)
            group += 1


class _Rx:
    """Subscriptions to each track of `shape` (name -> (objects per group,
    padding bytes)) on one session: what each received, and its
    PUBLISH_DONEs."""

    def __init__(self, session, shape=None):
        self.session = session
        self.shape = shape or {n: (_OBJECTS, 0) for n in _TRACKS}
        self.objects = {n: [] for n in self.shape}
        self.done = {n: [] for n in self.shape}

    async def subscribe(self):
        for name in self.shape:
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
            count, pad = self.shape[name]
            assert objs, f"no {name} objects"
            assert len({(g, o) for g, o, _p in objs}) == len(objs), name
            got = {}
            for g, o, p in objs:
                assert p == b"%s:%d.%d" % (tag, g, o) + b"p" * pad, \
                    (name, g, o, p[:32])
                assert low <= g < high, (name, g)
                got.setdefault(g, set()).add(o)
            whole = sorted(got)[1:-1]
            assert whole, f"{name}: too few groups {sorted(got)}"
            assert whole == list(range(whole[0], whole[-1] + 1)), sorted(got)
            for g in whole:
                assert got[g] == set(range(count)), (name, g, got[g])


def _relayed(names=_TRACKS):
    ns = relay._ns_tuple(_NS)
    return [relay._tracks.get((ns, n.encode())) for n in names]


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


async def _publisher(connect, flow, first, tag, shape=None, period=_PERIOD,
                     paced=False):
    """A session publishing each track of `shape` (default _TRACKS) by
    `flow`, groups from `first`."""
    shape = shape or {n: (_OBJECTS, 0) for n in _TRACKS}
    s = await connect()
    tracks = {}
    for name, (count, pad) in shape.items():
        t = tracks[name] = _Numbered(s, _NS, name)
        t.first, t.tag, t.objects, t.pad = first, tag, count, b"p" * pad
        t.period, t.paced = period, paced
        if flow == "publish":
            await t.publish(announce_namespace=False, publish_track=True,
                            forward=1)
        else:
            t.attach()
    if flow == "publish":
        await until_published(_NS, tuple(shape))
    else:
        await s.publish_namespace(namespace=_NS, wait_response=True)
    return s, tracks


def _joined(t) -> bool:
    """The new feed joined `t` and sent a copy, or `t` already restarted
    from it."""
    return ((len(t.standby) == 1 and t.merge.copies > 0)
            or (t.feed is not None and not t.standby))


async def _restarted(connect, flow, olds=None, shape=None, first=0):
    """The serving publisher goes silent with its session open, a new one
    starting at group `first` joins each track as a further feed, and the
    old session then closes. Returns the new one's (session, tracks)."""
    old, old_tracks = connect.old
    for t in old_tracks.values():
        t.stopped = True
    olds = olds or _relayed()
    new = await _publisher(connect, flow, first, b"B", shape)
    assert await _until(lambda: all(_joined(t) for t in olds))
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
        # Several spans past the new feed's first copy: still a copy.
        await asyncio.sleep(3 * relay.MIN_LOSS_SPAN_S)
        assert _relayed() == olds
        assert all(len(t.standby) == 1 for t in olds)
        assert not any(rx.done.values()), rx.done
        rx.assert_from(b"A", _OLD_FIRST, 2 * _OLD_FIRST)


# A dense track whose cache holds a few groups, and a sparse one, one
# small object per group, whose cache holds every group sent.
_SPARSE = {"program": (6, 1000), "timeline": (1, 0)}


@pytest.mark.asyncio
@_DRAFTS
@_FLOWS
@_TRANSPORTS
async def test_a_sparse_track_restarts_with_its_sibling(draft, flow, use_quic,
                                                        monkeypatch):
    monkeypatch.setattr(relay, "CACHE_BYTES", 60_000)
    async with _relay(_port(3, draft, flow, use_quic), use_quic,
                      draft) as connect:
        connect.old = await _publisher(connect, flow, 0, b"A", _SPARSE,
                                       period=0.01)
        rx = _Rx(await connect(), _SPARSE)
        await rx.subscribe()
        olds = _relayed(tuple(_SPARSE))
        program, timeline = olds
        # The sparse track still holds groups far below its floor.
        assert await _until(lambda: timeline.merge.floor
                            - timeline.merge.base >= 48, timeout=10.0)
        first = timeline.merge.base + 4
        assert program.merge.base > first
        await _restarted(connect, flow, olds, _SPARSE, first)
        assert await _until(lambda: all(rx.done.values())), rx.done
        rx.assert_from(b"A", 0, first + 1000)
        assert all(t.feed is not None and not t.standby for t in olds)
        rx2 = _Rx(rx.session, _SPARSE)
        await rx2.subscribe()
        assert await _until(lambda: all(len(rx2.groups(n)) >= 4
                                        for n in _SPARSE))
        rx2.assert_from(b"B", first, first + 1000)
        assert not any(rx2.done.values()), rx2.done


# Objects spread over a group longer than MIN_LOSS_SPAN_S: the span is
# one group.
_GROUP_S = 0.5
_PACED = {n: (10, 0) for n in _TRACKS}


@pytest.mark.asyncio
@_DRAFTS
@_FLOWS
@_TRANSPORTS
async def test_a_silent_publisher_is_passed_over_within_a_group(draft, flow,
                                                                use_quic):
    async with _relay(_port(4, draft, flow, use_quic), use_quic,
                      draft) as connect:
        old, old_tracks = await _publisher(connect, flow, _OLD_FIRST, b"A",
                                           _PACED, _GROUP_S, paced=True)
        rx = _Rx(await connect(), _PACED)
        await rx.subscribe()
        assert await _until(lambda: all(len(rx.groups(n)) >= 3
                                        for n in _TRACKS))
        olds = _relayed()
        for t in old_tracks.values():
            t.stopped = True
        await _publisher(connect, flow, 0, b"B", _PACED, _GROUP_S,
                         paced=True)
        loop = asyncio.get_running_loop()
        joined, ended = {}, {}
        deadline = loop.time() + 8 * _GROUP_S
        while len(ended) < len(_TRACKS) and loop.time() < deadline:
            now = loop.time()
            for n, t in zip(_TRACKS, olds):
                if n not in joined and _joined(t):
                    joined[n] = now
                if n not in ended and rx.done[n]:
                    ended[n] = now
            await asyncio.sleep(0.01)
        # Restarted while the old session is still open.
        assert set(ended) == set(_TRACKS), (joined, ended)
        assert relay._session_live(old)
        for n in _TRACKS:
            assert ended[n] - joined[n] < 3 * _GROUP_S, (joined, ended)
        assert all(t.feed is not None and not t.standby for t in olds)
        rx.assert_from(b"A", _OLD_FIRST, 2 * _OLD_FIRST)
        rx2 = _Rx(rx.session, _PACED)
        await rx2.subscribe()
        assert await _until(lambda: all(len(rx2.groups(n)) >= 3
                                        for n in _TRACKS))
        rx2.assert_from(b"B", 0, _OLD_FIRST)
        assert not any(rx2.done.values()), rx2.done
