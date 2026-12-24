"""An upstream FETCH that stalls or is reset partway: the relay cancels it,
asks the next source for the rest, and never passes on or caches the hole
as objects that do not exist. Two tracks per session, raw QUIC and
WebTransport."""
import asyncio
from types import SimpleNamespace

import pytest
from aiopquic.quic.connection import stream_is_unidirectional

from aiomoqt.context import canonical_stream_reset, profile_for
from aiomoqt.messages import FetchHeader
from aiomoqt.messages.data import FetchObject
from aiomoqt.messages.params import D20ParamType, LocationFilter, U64_MAX
from aiomoqt.protocol import _MOQTSessionMixin
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.track import PublishedTrack
from aiomoqt.types import (FetchType, FilterType, GroupOrder,
                           MOQTRequestError, ObjectStatus, ParamType,
                           RequestErrorCode, StreamResetCode)

from aiomoqt.tests._certs import requires_certs
from aiomoqt.tests._mcp import via_relay
from aiomoqt.tests._relay_wait import until_published

pytestmark = requires_certs

NS = "partial/fetch"
GROUP = 10
GROUPS = 3
SIZES = {"video": 64, "audio": 32}
ALL = [(g, o) for g in range(GROUPS) for o in range(GROUP)]
DRAFTS = (16, 18, 20, 22)
UNKNOWN, TIMED_OUT = 0x10C, 0x20C
# Seconds the relay waits on an upstream FETCH here.
WAIT = 0.4


def _cases(*drafts):
    return pytest.mark.parametrize(
        "draft, use_quic", [(d, q) for d in drafts for q in (True, False)],
        ids=[f"d{d}-{'quic' if q else 'wt'}" for d in drafts
             for q in (True, False)])


CUTS = pytest.mark.parametrize("how", ["stall", "reset"])


def _port(case, draft, use_quic):
    return 48000 + 8 * case + 2 * DRAFTS.index(draft) + (not use_quic)


@pytest.fixture(autouse=True)
def short_wait(monkeypatch):
    fetch_one = relay._fetch_one

    async def quick(pub, ns, name, msg, timeout):
        return await fetch_one(pub, ns, name, msg, min(timeout, WAIT))
    monkeypatch.setattr(relay, "_fetch_one", quick)


async def _until(cond, timeout=6.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not cond():
        assert loop.time() < deadline, "condition never met"
        await asyncio.sleep(0.01)


class _Source(PublishedTrack):
    """A history served whole, or, while `how` is set, the first `keep`
    objects of the response and then nothing ("stall"), a reset
    ("reset") or the rest marked as unknown and a FIN ("marked"), or, for
    "silent", no reply at all, or, for an error code, a refusal."""

    how, keep = None, 0

    def __init__(self, session, name, prefill=GROUPS, **kw):
        super().__init__(session, NS, name, group_size=GROUP,
                         object_size=SIZES[name],
                         fetch_history_bytes=1 << 20, **kw)
        self.asked, self.cancelled = [], []
        if prefill:
            self.prefill(prefill)

    async def _start_generating(self, session, trigger, sub=None):
        return None

    async def _on_fetch(self, session, msg):
        rid = msg.request_id
        self.asked.append(relay._fetch_range(msg, None))
        if self.how is None:
            await super()._on_fetch(session, msg)
            return
        if isinstance(self.how, RequestErrorCode):
            session.fetch_error(request_id=rid, error_code=self.how,
                                reason="no history")
            return
        session.register_request_cancel_handler(rid, self.cancelled.append)
        if self.how == "silent":
            return
        start, last, end = self._fetch_range(session, msg)
        session.fetch_ok(request_id=rid, largest_group_id=end[0],
                         largest_object_id=end[1],
                         group_order=int(msg.group_order
                                         or GroupOrder.ASCENDING))
        objs = self._history.fetch(
            start, last, session,
            descending=msg.group_order == GroupOrder.DESCENDING)
        rest = [FetchObject(group_id=last[0], object_id=last[1],
                            end_of_range=UNKNOWN)]
        sid = await session.serve_fetch(
            rid, objs[:self.keep] + rest * (self.how == "marked"),
            fin=self.how == "marked",
            group_order=int(msg.group_order or GroupOrder.ASCENDING))
        if self.how == "reset":
            session._served_fetch_streams.pop(rid, None)
            session.stream_reset(sid, StreamResetCode.INTERNAL_ERROR,
                                 reliable_size=2**32 - 1)


async def _announce(connect, how=None, keep=0, **kw):
    """A publisher session with both tracks, found by its namespace."""
    pub = await connect()
    tracks = {n: _Source(pub, n, **kw) for n in SIZES}
    for t in tracks.values():
        t.how, t.keep = how, keep
        t.attach()
    await pub.publish_namespace(namespace=NS, wait_response=True)
    return tracks


async def _published(connect, held, how, keep):
    """As _announce() with the tracks PUBLISHed, the relay's cache holding
    the Locations `held`."""
    pub = await connect()
    tracks = {n: _Source(pub, n) for n in SIZES}
    for t in tracks.values():
        t.how, t.keep = how, keep
        await t.publish()
    await until_published(NS, list(SIZES))
    for name in SIZES:
        t = _relayed(name)
        for g, o in held:
            t._remember(g, 0, o, f"{g}.{o}".encode().ljust(SIZES[name]),
                        None, 128, ObjectStatus.NORMAL)
    return tracks


def _relayed(name):
    return relay._tracks[(relay._ns_tuple(NS), name.encode())]


class _Viewer:
    """Fetched Locations, End of Range markers and reset codes by Request
    ID."""

    def __init__(self, session):
        self.session = session
        self.objects, self.gaps, self.codes = {}, {}, {}
        session.on_fetch_object = (
            lambda o, _n, _ts, rid: self.objects.setdefault(rid, [])
            .append(o))
        session.on_fetch_gap = (
            lambda m, rid: self.gaps.setdefault(rid, []).append(
                (m.end_of_range, m.group_id, m.object_id)))
        cleanup = session._cleanup_stream

        def spy(sid, code=0, reset_code=0, **kw):
            parser = getattr(session._data_streams.get(sid), "parser", None)
            if isinstance(parser, FetchHeader) and code:
                self.codes[parser.request_id] = canonical_stream_reset(
                    reset_code, session._profile)
            return cleanup(sid, code, reset_code, **kw)
        session._cleanup_stream = spy

    async def fetch(self, name, start, end, **kw):
        """(finished with a FIN, Locations, markers) of a FETCH of
        [start, end]."""
        if self.session._profile.fetch_location_filter:
            kw["location_filter"] = LocationFilter.absolute(*start, *end)
        else:
            kw.update(start_group=start[0], start_object=start[1],
                      end_group=end[0],
                      end_object=0 if end[1] == U64_MAX else end[1] + 1)
        ok = await self.session.fetch(NS, name, wait_response=True, **kw)
        return await self.result(ok.request_id, name)

    async def result(self, rid, name):
        clean = await self.session.await_fetch_done(rid, timeout=8)
        assert rid not in self.session._fetch_stream_by_request, "no end"
        objs = self.objects.get(rid, [])
        for o in objs:
            assert len(o.payload) == SIZES[name]
            assert bytes(o.payload).startswith(
                f"{o.group_id}.{o.object_id}".encode())
        if not clean:
            assert self.codes[rid] == StreamResetCode.INTERNAL_ERROR
        return (clean, [(o.group_id, o.object_id) for o in objs],
                self.gaps.get(rid, []))

    async def both(self, start, end, **kw):
        got = await asyncio.gather(*(self.fetch(n, start, end, **kw)
                                     for n in SIZES))
        return dict(zip(SIZES, got))


async def _all_cancelled(tracks, n=1):
    await _until(lambda: all(len(t.cancelled) == n for t in tracks.values()))


# -- a range the relay does not hold ---------------------------------------

@_cases(*DRAFTS)
@CUTS
async def test_a_cut_fetch_is_passed_on_as_cut(draft, use_quic, how):
    async with via_relay(_port(int(how == "reset"), draft, use_quic),
                         use_quic, draft) as connect:
        tracks = await _announce(connect, how, 13)
        rx = _Viewer(await connect())
        for got in (await rx.both((0, 0), (2, 9))).values():
            assert got == (True, ALL[:13], [(UNKNOWN, 2, 9)])
        if how == "stall":
            await _all_cancelled(tracks)
        assert not relay._fetch_sinks
        for t in tracks.values():
            t.how = None
        later = _Viewer(await connect())
        for got in (await later.both((0, 0), (2, 9))).values():
            assert got == (True, ALL, [])
        assert rx.session._close_err is None


@_cases(*DRAFTS)
@CUTS
async def test_a_fetch_that_brings_nothing_is_all_unknown(draft, use_quic,
                                                          how):
    async with via_relay(_port(2 + (how == "reset"), draft, use_quic),
                         use_quic, draft) as connect:
        await _announce(connect, how)
        rx = _Viewer(await connect())
        for got in (await rx.both((0, 0), (2, 9))).values():
            assert got == (True, [], [(UNKNOWN, 2, 9)])


@_cases(18, 22)
async def test_a_fetch_without_a_reply_is_refused(draft, use_quic):
    async with via_relay(_port(4, draft, use_quic), use_quic,
                         draft) as connect:
        tracks = await _announce(connect, "silent")
        rx = _Viewer(await connect())
        for name in SIZES:
            with pytest.raises(MOQTRequestError) as e:
                await rx.fetch(name, (0, 0), (2, 9))
            assert e.value.error_code == RequestErrorCode.TIMEOUT
        await _all_cancelled(tracks)


@_cases(*DRAFTS)
async def test_what_the_source_marks_as_unknown_stays_unknown(draft,
                                                              use_quic):
    async with via_relay(_port(26, draft, use_quic), use_quic,
                         draft) as connect:
        await _announce(connect, "marked", 13)
        rx = _Viewer(await connect())
        for got in (await rx.both((0, 0), (2, 9))).values():
            assert got == (True, ALL[:13], [(UNKNOWN, 2, 9)])
        second = await _announce(connect, "marked", 20)
        third = await _announce(connect, "marked", 13)
        for t in second.values():
            t.how = None
        for got in (await rx.both((0, 0), (2, 9))).values():
            assert got == (True, ALL, [])
        assert all(len(t.asked) == 1 for t in third.values())
        assert all(t.asked == [((1, 3), (2, 9))] for t in second.values())


@_cases(18, 22)
async def test_objects_held_past_a_cut_are_sent(draft, use_quic):
    async with via_relay(_port(27, draft, use_quic), use_quic,
                         draft) as connect:
        await _published(connect, ALL[20:], "reset", 13)
        rx = _Viewer(await connect())
        for got in (await rx.both((0, 0), (2, 9))).values():
            assert got == (True, ALL[:13] + ALL[20:], [(UNKNOWN, 1, U64_MAX)])


@_cases(18, 22)
async def test_a_group_between_held_ones_is_unknown(draft, use_quic):
    async with via_relay(_port(30, draft, use_quic), use_quic,
                         draft) as connect:
        await _published(connect, ALL[:10] + ALL[20:], "reset", 0)
        rx = _Viewer(await connect())
        for got in (await rx.both((1, 0), (1, 9))).values():
            assert got == (True, [], [(UNKNOWN, 1, 9)])


@_cases(16, 18, 22)
@CUTS
async def test_the_next_source_completes_the_range(draft, use_quic, how):
    async with via_relay(_port(5 + (how == "reset"), draft, use_quic),
                         use_quic, draft) as connect:
        second = await _announce(connect)
        first = await _announce(connect, how, 13)  # newest: asked first
        rx = _Viewer(await connect())
        for got in (await rx.both((0, 0), (2, 9))).values():
            assert got == (True, ALL, [])
        for t in second.values():
            assert t.asked == [((1, 3), (2, 9))]
        if how == "stall":
            await _all_cancelled(first)


@_cases(18, 22)
async def test_a_next_source_that_is_behind_does_not_complete_it(draft,
                                                                 use_quic):
    async with via_relay(_port(7, draft, use_quic), use_quic,
                         draft) as connect:
        await _announce(connect, prefill=2)
        await _announce(connect, "reset", 13)
        rx = _Viewer(await connect())
        for got in (await rx.both((0, 0), (2, 9))).values():
            assert got == (True, ALL[:20], [(UNKNOWN, 2, 9)])


@_cases(18, 22)
async def test_a_cut_descending_fetch(draft, use_quic):
    async with via_relay(_port(8, draft, use_quic), use_quic,
                         draft) as connect:
        first = await _announce(connect, "reset", 13)
        rx = _Viewer(await connect())
        down = sorted(ALL, key=lambda k: (-k[0], k[1]))
        kw = {"group_order": GroupOrder.DESCENDING}
        for got in (await rx.both((0, 0), (2, 9), **kw)).values():
            assert got == (True, down[:13], [(UNKNOWN, 0, U64_MAX)])
        for t in first.values():
            t.how = None
        await _announce(connect, "reset", 13)
        for got in (await rx.both((0, 0), (2, 9), **kw)).values():
            assert got == (True, down, [])


# -- a range the cache holds in part ----------------------------------------

@_cases(*DRAFTS)
@CUTS
async def test_a_cut_gap_fill_is_marked_and_asked_again(draft, use_quic,
                                                        how):
    # The cache lacks (1, 2)..(1, 7); upstream sends two of them.
    hole = [(1, o) for o in range(2, 8)]
    async with via_relay(_port(9 + (how == "reset"), draft, use_quic),
                         use_quic, draft) as connect:
        tracks = await _published(
            connect, [k for k in ALL if k not in hole], how, 2)
        rx = _Viewer(await connect())
        for got in (await rx.both((0, 0), (2, 9))).values():
            assert got == (True, [k for k in ALL if k not in hole[2:]],
                           [(UNKNOWN, 1, 7)])
        if how == "stall":
            await _all_cancelled(tracks)
        for t in tracks.values():
            t.how = None
            t.asked.clear()
        later = _Viewer(await connect())
        for got in (await later.both((0, 0), (2, 9))).values():
            assert got == (True, ALL, [])
        for t in tracks.values():
            assert t.asked == [((1, 4), (1, 7))]


@_cases(*DRAFTS)
@pytest.mark.parametrize("code", [RequestErrorCode.INTERNAL_ERROR,
                                  RequestErrorCode.DOES_NOT_EXIST])
async def test_a_refused_gap_fill_is_marked_and_asked_again(draft, use_quic,
                                                            code):
    # Two holes in one group, asked as one span that covers (1, 4).
    holes = [(1, 2), (1, 3), (1, 5)]
    known = [k for k in ALL if k not in holes]
    async with via_relay(
            _port(33 + (code == RequestErrorCode.DOES_NOT_EXIST), draft,
                  use_quic), use_quic, draft) as connect:
        tracks = await _published(connect, known, code, 0)
        rx = _Viewer(await connect())
        for got in (await rx.both((0, 0), (2, 9))).values():
            assert got == (True, known, [(UNKNOWN, 1, 3), (UNKNOWN, 1, 5)])
        for t in tracks.values():
            assert t.asked == [((1, 2), (1, 5))]
            t.how = None
        for got in (await rx.both((0, 0), (2, 9))).values():
            assert got == (True, ALL, [])
        assert rx.session._close_err is None


@_cases(20, 22)
@pytest.mark.parametrize("timeout", [0, 5000, None])
async def test_a_fill_marks_what_no_source_confirmed(draft, use_quic,
                                                     timeout):
    hole = [(2, 4), (2, 5)]
    fill = {ParamType.LOCATION_FILTER: LocationFilter.relative(1)}
    if timeout is not None:
        fill[D20ParamType.FILL_TIMEOUT] = timeout
    case = 35 + [0, 5000, None].index(timeout)
    async with via_relay(_port(case, draft, use_quic), use_quic,
                         draft) as connect:
        tracks = await _published(connect, [k for k in ALL if k not in hole],
                                  RequestErrorCode.INTERNAL_ERROR, 0)
        rx = _Viewer(await connect())
        for name in SIZES:
            ok = await rx.session.subscribe(
                NS, name, location_filter=LocationFilter.next_object(),
                parameters={D20ParamType.FILL_PARAMETERS: fill},
                wait_response=True)
            assert await rx.result(ok.request_id, name) == (
                True, [k for k in ALL[20:] if k not in hole],
                [(UNKNOWN if timeout is None else TIMED_OUT, 2, 5)])
            assert len(tracks[name].asked) == (timeout != 0)


@_cases(18, 22)
async def test_objects_that_arrive_after_a_cut_are_not_missing(draft,
                                                               use_quic):
    hole = [(1, o) for o in range(2, 8)]
    async with via_relay(_port(24, draft, use_quic), use_quic,
                         draft) as connect:
        tracks = await _published(
            connect, [k for k in ALL if k not in hole], "reset", 2)
        rx = _Viewer(await connect())
        for got in (await rx.both((0, 0), (2, 9))).values():
            assert got[2] == [(UNKNOWN, 1, 7)]
        for name, t in tracks.items():
            t.asked.clear()
            for g, o in hole[2:]:
                _relayed(name)._remember(
                    g, 0, o, f"{g}.{o}".encode().ljust(SIZES[name]), None,
                    128, ObjectStatus.NORMAL)
        for got in (await rx.both((0, 0), (2, 9))).values():
            assert got == (True, ALL, [])
        assert not any(t.asked for t in tracks.values())


@_cases(18, 22)
async def test_one_fetch_at_a_time_waits_for_a_cut_span(draft, use_quic):
    hole = [(1, o) for o in range(2, 8)]
    short = (True, [k for k in ALL if k not in hole], [(UNKNOWN, 1, 7)])
    async with via_relay(_port(25, draft, use_quic), use_quic,
                         draft) as connect:
        tracks = await _published(
            connect, [k for k in ALL if k not in hole], "stall", 0)
        rx = _Viewer(await connect())
        assert set(map(str, (await rx.both((0, 0), (2, 9))).values())) == {
            str(short)}
        for t in tracks.values():
            t.asked.clear()
        first = asyncio.ensure_future(rx.both((0, 0), (2, 9)))
        await _until(lambda: all(t.asked for t in tracks.values()))
        others = _Viewer(await connect())
        for got in (await others.both((0, 0), (2, 9))).values():
            assert got == short
        assert not first.done()
        assert [len(t.asked) for t in tracks.values()] == [1, 1]
        for got in (await first).values():
            assert got == short
        assert not any(_relayed(n)._cut_asked for n in SIZES)


@_cases(18, 22)
async def test_the_tail_of_a_cut_group_stays_missing(draft, use_quic):
    # Group 1 is not held and only its head comes: the group after it is
    # held from its first object, which says nothing about group 1's end.
    held = [k for k in ALL if k[0] != 1]
    async with via_relay(_port(11, draft, use_quic), use_quic,
                         draft) as connect:
        tracks = await _published(connect, held, "reset", 4)
        rx = _Viewer(await connect())
        last = (1, U64_MAX)
        for got in (await rx.both((0, 0), (2, 9))).values():
            assert got == (True, ALL[:14] + ALL[20:],
                           [(UNKNOWN, *last)])
        # As the end of the range, too, where four more objects come.
        for clean, got, gaps in (await rx.both((1, 0), last)).values():
            assert (clean, got) == (True, ALL[10:18])
            assert len(gaps) == 1 and (UNKNOWN, 1, 9) <= gaps[0]
        for t in tracks.values():
            t.how = None
            t.asked.clear()
        for got in (await rx.both((0, 0), (2, 9))).values():
            assert got == (True, ALL, [])
        for t in tracks.values():
            assert t.asked[0][0] == (1, 8) and len(t.asked) == 1


# -- viewers that join ------------------------------------------------------

@_cases(16, 18)
@CUTS
async def test_a_joining_fetch_is_not_told_a_hole_is_complete(
        draft, use_quic, how):
    hole = [(2, o) for o in range(2, 6)]
    async with via_relay(_port(12 + (how == "reset"), draft, use_quic),
                         use_quic, draft) as connect:
        tracks = await _published(
            connect, [k for k in ALL if k not in hole], how, 1)

        async def join():
            rx = _Viewer(await connect())
            out = []
            for name in SIZES:
                sub = await rx.session.subscribe(NS, name,
                                                 wait_response=True)
                req = rx.session.joining_fetch(
                    sub.request_id, 0,
                    fetch_type=FetchType.RELATIVE_JOINING)
                out.append(await rx.result(req.request_id, name))
            return out
        for got in await join():
            assert got == (True, [k for k in ALL[20:] if k not in hole[1:]],
                           [(UNKNOWN, 2, 5)])
        for t in tracks.values():
            t.how = None
        for got in await join():
            assert got == (True, ALL[20:], [])


@_cases(20, 22)
@CUTS
@pytest.mark.parametrize("held", ["none", "part"])
async def test_a_fill_is_not_told_a_hole_is_complete(draft, use_quic, how,
                                                     held):
    # Upstream sends two objects of what the cache lacks: all of the
    # current group, or (2, 2)..(2, 7).
    hole = ALL[20:] if held == "none" else [(2, o) for o in range(2, 8)]
    case = 14 + (how == "reset") + 2 * (held == "part")
    async with via_relay(_port(case, draft, use_quic), use_quic,
                         draft) as connect:
        tracks = await _published(
            connect, [] if held == "none"
            else [k for k in ALL if k not in hole], how, 2)
        for name in SIZES:
            _relayed(name).note_largest((2, 9))
        known = [k for k in ALL[20:] if k not in hole[2:]]

        async def join(timeout=None):
            fill = {ParamType.LOCATION_FILTER: LocationFilter.relative(1)}
            if timeout is not None:
                fill[D20ParamType.FILL_TIMEOUT] = timeout
            rx = _Viewer(await connect())
            out = []
            for name in SIZES:
                ok = await rx.session.subscribe(
                    NS, name, location_filter=LocationFilter.next_object(),
                    parameters={D20ParamType.FILL_PARAMETERS: fill},
                    wait_response=True)
                out.append(await rx.result(ok.request_id, name))
            return out
        for got in await join():
            assert got == (True, known,
                           [(UNKNOWN, 2, 9 if held == "none" else 7)])
        if held == "part":
            # Nothing is asked upstream: (2, 4)..(2, 7) stay a gap.
            for got in await join(timeout=0):
                assert got == (True, known, [(TIMED_OUT, 2, 7)])
        else:
            for got in await join(timeout=5000):
                assert got == (True, known, [(TIMED_OUT, 2, 9)])
        for t in tracks.values():
            t.how = None
        for got in await join():
            assert got == (True, ALL[20:], [])


@_cases(20, 22)
@pytest.mark.parametrize("timeout", [None, 5000])
@pytest.mark.parametrize("held", [0, 1])
async def test_a_fill_that_brings_nothing_sends_what_is_held(
        draft, use_quic, held, timeout):
    fill = {ParamType.LOCATION_FILTER: LocationFilter.relative(1)}
    if timeout is not None:
        fill[D20ParamType.FILL_TIMEOUT] = timeout
    case = 28 + held + 3 * (timeout is not None)
    async with via_relay(_port(case, draft, use_quic), use_quic,
                         draft) as connect:
        await _published(connect, ALL[20:20 + held], "reset", 0)
        rx = _Viewer(await connect())
        for name in SIZES:
            _relayed(name).note_largest((2, 9))
            ok = await rx.session.subscribe(
                NS, name, location_filter=LocationFilter.next_object(),
                parameters={D20ParamType.FILL_PARAMETERS: fill},
                wait_response=True)
            got = await rx.result(ok.request_id, name)
            flag = UNKNOWN if timeout is None else TIMED_OUT
            assert got == ((True, ALL[20:20 + held], [(flag, 2, 9)])
                           if held or timeout else (False, [], []))


@_cases(16, 18, 22)
@CUTS
@pytest.mark.parametrize("start, keep", [((2, 0), 2), ((1, 0), 4)],
                         ids=["head", "group-before"])
async def test_a_subscription_is_not_told_a_cut_backfill_is_complete(
        draft, use_quic, how, start, keep, monkeypatch):
    # Upstream delivery began at (2, 6). What a SUBSCRIBE from `start` is
    # owed before it is fetched, and only `keep` objects come.
    case = 18 + (how == "reset") + 2 * (start == (1, 0))
    async with via_relay(_port(case, draft, use_quic), use_quic,
                         draft) as connect:
        tracks = await _published(connect, ALL[26:], how, keep)
        # The first subscriber resumes the track, which sets where
        # delivery begins.
        warm = await connect()
        for name in SIZES:
            await warm.subscribe(NS, name, wait_response=True)
            t = _relayed(name)
            assert t.upstream is not None and not t.paused
            t.complete_from = t.upstream_from = (2, 6)
            t._ended.add((2, 0))
        owed = [k for k in ALL if k >= start]
        streams = len(SIZES) * len({g for g, _ in owed})
        # The streams the relay reset, by ID: a server's are 3 mod 4.
        resets, reset = set(), _MOQTSessionMixin.stream_reset

        def count_reset(self, sid, *a, **kw):
            if sid & 3 == 3:
                resets.add(sid)
            return reset(self, sid, *a, **kw)
        monkeypatch.setattr(_MOQTSessionMixin, "stream_reset", count_reset)

        async def join(cut):
            s = await connect()
            got, ends = {n: [] for n in SIZES}, {}
            names = {size: n for n, size in SIZES.items()}
            s.on_object_received = (
                lambda m, _n, _t, g, _sg: got[names[len(m.payload)]].append(
                    (g, m.object_id)) if m.payload else None)
            # By stream: a reset may overtake the subgroup header.
            cleanup = s._cleanup_stream

            def spy(sid, code=0, reset_code=0, **kw):
                if stream_is_unidirectional(sid):
                    ends.setdefault(sid, not code)
                return cleanup(sid, code, reset_code, **kw)
            s._cleanup_stream = spy
            kw = ({"location_filter": LocationFilter.absolute(*start)}
                  if draft >= 20 else
                  {"filter_type": FilterType.ABSOLUTE_START,
                   "start_group": start[0], "start_object": start[1]})
            for name in SIZES:
                await s.subscribe(NS, name, wait_response=True, **kw)
            if cut:
                # Over WebTransport a stream reset ahead of its first bytes
                # never reaches the viewer.
                await _until(lambda: len(resets) == streams)
                await asyncio.sleep(0.1)
                await _until(lambda: not s._data_streams)
            else:
                await _until(lambda: len(ends) == streams)
            return got, set(ends.values())
        got, clean = await join(cut=True)
        assert True not in clean
        for name, t in tracks.items():
            assert not set(got[name]) & set(
                owed[keep:owed.index((2, 6))]), got
            assert _relayed(name).complete_from == (2, 6)
            t.how = None
            t.asked.clear()
        if how == "stall":
            await _all_cancelled(tracks)
        got, clean = await join(cut=False)
        assert clean == {True}
        for name, t in tracks.items():
            assert t.asked == [(owed[keep], (2, 5))]
            assert sorted(got[name]) == owed


@_cases(18, 22)
async def test_a_cut_failover_repair_is_not_applied_as_whole(draft,
                                                             use_quic):
    async with via_relay(_port(22, draft, use_quic), use_quic,
                         draft) as connect:
        tracks = await _published(connect, ALL[:5], "reset", 3)
        rx = _Viewer(await connect())
        for name in SIZES:
            t = _relayed(name)
            done = []
            t._repair_done = lambda rep, objs: done.append(objs)
            await relay._gap_fetch(t, SimpleNamespace(
                feed=SimpleNamespace(session=relay._track_owner(t)),
                start=(0, 5), first=(1, 0), budget=5.0))
            assert done == [None], name
            for loc in ALL[10:]:
                t._remember(*loc[:1], 0, loc[1], f"{loc[0]}.{loc[1]}".encode()
                            .ljust(SIZES[name]), None, 128,
                            ObjectStatus.NORMAL)
        for t in tracks.values():
            t.how = None
            t.asked.clear()
        for got in (await rx.both((0, 0), (2, 9))).values():
            assert got == (True, ALL, [])
        for t in tracks.values():
            assert [a[0] for a in t.asked] == [(0, 8)]


# -- units -------------------------------------------------------------------

async def test_fill_timeout_bounds_all_the_sources_together(monkeypatch):
    asked = []

    async def stalled(pub, _ns, _name, msg, timeout):
        asked.append((pub, timeout))
        await asyncio.sleep(timeout)
        return None, [], relay._Cut([((0, 0), (0, 9))], (None, "late"))
    monkeypatch.setattr(relay, "_fetch_one", stalled)
    monkeypatch.setattr(relay, "_fetch_sources", lambda *_: ["a", "b"])
    for total, pubs in ((True, ["a"]), (False, ["a", "b"])):
        asked.clear()
        ok, objs, cut = await relay._fetch_upstream(
            (b"n",), b"t", None, timeout=0.05, total=total)
        assert (ok, objs, cut.spans) == (None, [], [((0, 0), (0, 9))])
        assert [p for p, _ in asked] == pubs


def _objs(*locs):
    return [FetchObject(group_id=g, object_id=o, end_of_range=next(
        iter(flag), None)) for g, o, *flag in locs]


@pytest.mark.parametrize("items, descending, want", [
    ([], False, [((0, 2), (2, 9))]),
    ([(0, 2), (0, 5)], False, [((0, 6), (2, 9))]),
    ([(0, 2), (2, 9)], False, []),
    # Marked by the source: unknown, then known not to exist.
    ([(0, 2), (0, 5, UNKNOWN), (0, 6), (1, 3, 0x8C)], False,
     [((0, 3), (0, 5)), ((1, 4), (2, 9))]),
    ([(0, 2), (0, U64_MAX, UNKNOWN)], False, [((0, 3), (2, 9))]),
    ([(2, 0), (2, 9)], True, [((0, 2), (1, U64_MAX))]),
    ([(2, 0), (2, 9), (1, 0)], True,
     [((0, 2), (0, U64_MAX)), ((1, 1), (1, U64_MAX))]),
])
def test_what_a_cut_response_leaves_unknown(items, descending, want):
    assert relay._unfetched(_objs(*items), (0, 2), (2, 9),
                            descending) == want


def test_a_finished_response_leaves_unknown_what_it_marks():
    items = _objs((0, 2), (0, 5, UNKNOWN), (0, 6), (1, 3, 0x8C), (1, 4))
    assert relay._unfetched(items, (0, 2), (2, 9), False, True) == [
        ((0, 3), (0, 5))]


@pytest.mark.parametrize("draft, top", [(16, (1 << 62) - 1), (18, U64_MAX)])
def test_unknown_spans_are_marked_in_either_group_order(draft, top):
    prof = profile_for(draft)
    unknown = [((1, 4), (1, U64_MAX)), ((2, 3), (2, 5))]

    def marked(locs, order, rng=None):
        return [(m.group_id, m.object_id)
                + ((m.end_of_range,) if m.end_of_range else ())
                for m in relay._marked(_objs(*locs), unknown, order, prof,
                                       rng=rng)]
    up = [(1, 0), (1, 3), (2, 0), (2, 2), (2, 6)]
    assert marked(up, GroupOrder.ASCENDING) == [
        (1, 0), (1, 3), (1, top, UNKNOWN), (2, 0), (2, 2), (2, 5, UNKNOWN),
        (2, 6)]
    down = [(2, 0), (2, 2), (2, 6), (1, 0), (1, 3), (0, 0)]
    assert marked(down, GroupOrder.DESCENDING) == [
        (2, 0), (2, 2), (2, 5, UNKNOWN), (2, 6), (1, 0), (1, 3),
        (1, top, UNKNOWN), (0, 0)]
    # Up to the end of the range.
    assert marked([(1, 0), (2, 0)], GroupOrder.ASCENDING,
                  ((1, 0), (2, 4)))[-1] == (2, 4, UNKNOWN)


def test_a_filled_span_is_no_longer_missing():
    t = relay._RelayedTrack(((b"partial",), b"unit"))
    t.note_cut((1, 0), (3, 9), [((1, 4), (3, 9))])
    assert t.cut_within((0, 0), None) == [((1, 4), (3, 9))]
    t.note_filled((2, 0), (2, U64_MAX))
    assert t.cut_within((0, 0), (3, 2)) == [((1, 4), (1, U64_MAX)),
                                            ((3, 0), (3, 2))]
    t.note_filled((1, 4), (3, 9))
    assert t.cut_within((0, 0), None) == []
