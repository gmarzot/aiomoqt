"""What a viewer gets when it joins over a link only a little faster than
its streams: fills and joining FETCHes in d22 §5.1.2's order among the
track's live objects (rules 3 and 4), the other track keeping its share and
no live object dropped for it. Two tracks a session, from a publisher and
through the relay."""
import asyncio
import contextlib
import gc
import struct

import pytest

from aiomoqt import delivery
from aiomoqt.client import MOQTClient
from aiomoqt.context import canonical_stream_reset
from aiomoqt.delivery import FillPlace
from aiomoqt.media.broadcast import delivery_timeout_params
from aiomoqt.messages import FetchHeader
from aiomoqt.messages.params import D20ParamType, LocationFilter
from aiomoqt.server import MOQTServer
from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._slow_link import SlowLink
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.track import PublishedTrack
from aiomoqt.types import (GroupOrder, MOQTMessageType, ParamType,
                           StreamResetCode)

pytestmark = requires_certs


@pytest.fixture(autouse=True)
def _own_heap():
    """Collections during a test walk only what it creates: a pause over
    earlier tests' objects would make every object in flight late."""
    gc.collect()
    gc.freeze()
    yield
    gc.unfreeze()


_NS = "open/first"
_SIZE, _PER_S, _GROUP = 1000, 250, 250          # 2 Mb/s a track, 1 s groups
# The link for both, and one with next to no room.
_RATE, _TIGHT = 5_500_000, 4_500_000
_ASC, _DESC = GroupOrder.ASCENDING, GroupOrder.DESCENDING
_CASES = [(18, True, "relay"), (18, False, "relay"), (22, True, "relay"),
          (22, False, "relay"), (18, True, "publisher"),
          (18, False, "publisher"), (22, True, "publisher"),
          (22, False, "publisher")]
_PATHS = pytest.mark.parametrize("draft, use_quic, hop", _CASES, ids=[
    f"d{d}-{'quic' if q else 'wt'}-{h}" for d, q, h in _CASES])


class _Live(PublishedTrack):
    async def produce(self, out):
        loop = asyncio.get_running_loop()
        k, start = 3 * _GROUP, loop.time() - 3
        while True:
            while k < (loop.time() - start) * _PER_S:
                g, o = divmod(k, _GROUP)
                await out.write(g, o, _stamp(loop.time()),
                                group_start=o == 0)
                k += 1
            await asyncio.sleep(0.004)


def _stamp(at):
    return struct.pack("!d", at) + b"x" * (_SIZE - 8)


class _Viewer:
    """Arrivals: live[name] = [(at, sent, group, object)], fetched[rid] =
    [(at, group, object)]."""

    def __init__(self, session, draft):
        self.session, self.draft = session, draft
        self.live = {"a": [], "b": []}
        self.fetched: dict = {}
        self.time = asyncio.get_running_loop().time
        session.on_fetch_object = lambda m, _n, _t, rid: self.fetched\
            .setdefault(rid, []).append((self.time(), m.group_id,
                                         m.object_id))

    async def subscribe(self, name, parameters=None):
        def on_object(m, _size, _us, group, _sg):
            if m.payload:
                self.live[name].append(
                    (self.time(), struct.unpack("!d", bytes(m.payload[:8]))[0],
                     group, m.object_id))
        return await self.session.subscribe(
            _NS, name, on_object=on_object, wait_response=True,
            parameters=parameters or {})

    async def join(self, back=0, order=_ASC, timeout_ms=0):
        """Track a with its open group and `back` older ones: SUBSCRIBE_OK
        and the Request ID of the fill or joining FETCH."""
        params = delivery_timeout_params(self.session, timeout_ms)
        if self.draft >= 20:
            params[D20ParamType.FILL_PARAMETERS] = {
                ParamType.LOCATION_FILTER: LocationFilter.relative(back + 1),
                ParamType.GROUP_ORDER: order}
        ok = await self.subscribe("a", params)
        if self.draft >= 20:
            return ok, ok.request_id
        return ok, self.again(ok, back, order)

    def again(self, ok, back, order=_ASC):
        return self.session.joining_fetch(
            ok.request_id, joining_start=back, group_order=order).request_id

    def check_live(self, name, ok=None):
        """Every live object once, each group's in order; the longest wait
        for one."""
        got = self.live[name]
        locs = [g * _GROUP + o for _, _, g, o in got]
        first = min(locs)
        # A retransmission can let the next group's stream overtake.
        last = max(locs) if got[-1][2] == max(g for *_, g, _ in got) \
            else (got[-1][2] + 1) * _GROUP - 1
        assert len(locs) == len(set(locs)), f"{name}: twice"
        missing = set(range(first, last + 1)) - set(locs)
        assert not missing, (name, sorted(missing)[:5], len(missing))
        for g in {x[2] for x in got}:
            objs = [o for *_, gg, o in got if gg == g]
            assert objs == sorted(objs), (name, g)
        if ok is not None:
            assert first <= (ok.largest_group_id * _GROUP
                             + ok.largest_object_id + 1)
        return max(b[0] - a[0] for a, b in zip(got, got[1:]))

    def late(self, name, after):
        return max(at - sent for at, sent, *_ in self.live[name]
                   if at >= after)

    def lateness(self, name, after, until):
        """Median and worst lateness of the live objects that came between
        `after` and `until`, and when the worst came."""
        rows = sorted((at - sent, at) for at, sent, *_ in self.live[name]
                      if after <= at <= until)
        return rows[len(rows) // 2][0], rows[-1][0], rows[-1][1]


@contextlib.asynccontextmanager
async def _path(port, draft, use_quic, hop, rate=_RATE, cap=None):
    """A viewer behind the slow link that has watched track b for 1.5 s;
    `cap`: the server's per-stream send budget, else the default."""
    for table in (relay._announced, relay._announce_requests, relay._tracks,
                  relay._track_subs, relay._ns_subs):
        table.clear()
    viewer = {}
    budget = {} if cap is None else {"tx_max_inflight_bytes": cap}
    if hop == "relay":
        server = relay._build_server("127.0.0.1", port, CERT, KEY,
                                     use_quic=use_quic, draft=draft,
                                     **budget)
    else:
        server = MOQTServer(host="127.0.0.1", port=port, certificate=CERT,
                            private_key=KEY, path="/", use_quic=use_quic,
                            supported_drafts=draft, **budget)

        async def announced(session, msg):
            viewer["session"] = session
            session.publish_namespace_ok(msg)
        server.register_handler(MOQTMessageType.PUBLISH_NAMESPACE, announced)
    handle = await server.serve()
    # As the relay's command runs it: lanes shed what is past its deadline.
    watch = (asyncio.ensure_future(relay._watch_lanes()) if hop == "relay"
             else None)
    try:
        async with SlowLink(port, rate) as slow, \
                contextlib.AsyncExitStack() as stack:
            async def connect(to):
                client = MOQTClient("127.0.0.1", to, path="/",
                                    use_quic=use_quic, verify_tls=False,
                                    supported_drafts=draft)
                s = await stack.enter_async_context(client.connect())
                await s.client_session_init()
                return s
            pub = await connect(port if hop == "relay" else slow)
            tracks = [_Live(pub, namespace=_NS, trackname=n,
                            object_size=_SIZE, group_size=_GROUP,
                            fetch_history_bytes=1 << 24) for n in ("a", "b")]
            for t in tracks:
                t.prefill(3)
                t.attach()
            await pub.publish_namespace(namespace=_NS, wait_response=True)
            if hop == "relay":
                # Someone else watches already: both tracks flow and cache.
                other = await connect(port)
                for n in ("a", "b"):
                    await other.subscribe(_NS, n, wait_response=True)
                viewer["session"] = await connect(slow)
            v = _Viewer(viewer["session"], draft)
            await v.subscribe("b")
            await asyncio.sleep(1.5)
            yield v
    finally:
        if watch is not None:
            watch.cancel()
        handle.close()


def _port(case, draft, use_quic, hop):
    return 43100 + 8 * case + _CASES.index((draft, use_quic, hop))


async def _half_a_group(v):
    """Wait for the middle of a group, by the track already watched."""
    while not 140 <= v.live["b"][-1][3] < 160:
        await asyncio.sleep(0.005)
    return v.time()


async def _whole(v, rid, group, upto, timeout=8.0):
    """When the last of `group`'s objects up to `upto` came for `rid`."""
    end = v.time() + timeout
    while v.time() < end:
        got = [(at, o) for at, g, o in v.fetched.get(rid, ())
               if g == group and o <= upto]
        if len(got) == upto + 1:
            assert [o for _, o in got] == list(range(upto + 1))
            return got[-1][0]
        await asyncio.sleep(0.01)
    pytest.fail(f"group {group} not whole after {timeout} s")


@_PATHS
async def test_the_open_group_comes_first(draft, use_quic, hop):
    async with _path(_port(0, draft, use_quic, hop), draft, use_quic,
                     hop) as v:
        start = await _half_a_group(v)
        ok, rid = await v.join()
        done = await _whole(v, rid, ok.largest_group_id, ok.largest_object_id)
        await asyncio.sleep(1.5)
        v.check_live("a", ok)
        v.check_live("b")
        # Before all but the first of the live objects sent meanwhile.
        before = sum(at < done for at, *_ in v.live["a"])
        assert before < 0.35 * _PER_S * (done - start), (before, done - start)
        # The other track keeps its share of the link.
        assert v.late("b", start) < 0.5 * (done - start) + 0.1


@_PATHS
async def test_the_open_group_comes_first_in_descending_order(
        draft, use_quic, hop):
    """Six groups back: the open one, then live is not stopped again."""
    async with _path(_port(1, draft, use_quic, hop), draft, use_quic,
                     hop) as v:
        start = await _half_a_group(v)
        ok, rid = await v.join(back=6, order=_DESC)
        done = await _whole(v, rid, ok.largest_group_id,
                            ok.largest_object_id, 3.0)
        await asyncio.sleep(4)
        assert v.check_live("a", ok) < done - start + 0.3
        v.check_live("b")
        assert v.fetched[rid][0][1] == ok.largest_group_id
        later = [b[0] - a[0] for a, b in zip(v.live["a"], v.live["a"][1:])
                 if a[0] > done + 0.2]
        assert max(later) < 0.5
        older = [g for _, g, _ in v.fetched[rid] if g < ok.largest_group_id]
        assert older and older == sorted(older, reverse=True)


def _places(monkeypatch):
    """The FillPlaces made, in order."""
    made, init = [], FillPlace.__init__

    def spy(self, *args, **kw):
        init(self, *args, **kw)
        made.append(self)
    monkeypatch.setattr(FillPlace, "__init__", spy)
    return made


@_PATHS
async def test_older_groups_ascending_go_before_live(draft, use_quic, hop):
    """Two groups back: all of it, then live, which catches up."""
    async with _path(_port(2, draft, use_quic, hop), draft, use_quic,
                     hop) as v:
        start = await _half_a_group(v)
        ok, rid = await v.join(back=2)
        done = await _whole(v, rid, ok.largest_group_id, ok.largest_object_id)
        got = v.fetched[rid]
        assert [g for _, g, _ in got] == sorted(g for _, g, _ in got)
        assert got[0][1] == ok.largest_group_id - 2
        before = sum(at < done for at, *_ in v.live["a"])
        assert before < 0.35 * _PER_S * (done - start), (before, done - start)
        await asyncio.sleep(3)
        v.check_live("a", ok)
        v.check_live("b")
        assert v.late("b", start) < 0.5 * (done - start) + 0.1


@_PATHS
async def test_a_delivery_timeout_keeps_the_order(monkeypatch, draft,
                                                  use_quic, hop):
    places = _places(monkeypatch)
    async with _path(_port(3, draft, use_quic, hop), draft, use_quic,
                     hop) as v:
        start = await _half_a_group(v)
        ok, rid = await v.join(timeout_ms=2000)
        done = await _whole(v, rid, ok.largest_group_id, ok.largest_object_id)
        await asyncio.sleep(1)
        assert len(places) == 1 and places[0].chain
        assert sum(at < done for at, *_ in v.live["a"]) < \
            0.35 * _PER_S * (done - start)
        v.check_live("a", ok)
        v.check_live("b")


@_PATHS
async def test_every_fill_is_placed(monkeypatch, draft, use_quic, hop):
    """Four in a row, and one after the subscription resumes."""
    places = _places(monkeypatch)
    async with _path(_port(4, draft, use_quic, hop), draft, use_quic,
                     hop) as v:
        await _half_a_group(v)
        ok, rid = await v.join()
        await _whole(v, rid, ok.largest_group_id, ok.largest_object_id)
        for _ in range(3):
            if draft < 20:
                v.again(ok, 0)
            else:
                await _fill_again(v, ok)
            await asyncio.sleep(0.4)
        for forward in (0, 1):
            await v.session.request_update(ok.request_id, forward=forward,
                                           wait_response=True)
            await asyncio.sleep(0.2)
        await _half_a_group(v)
        if draft < 20:
            v.again(ok, 0)
        else:
            await _fill_again(v, ok)
        async with asyncio.timeout(3):
            while len(places) < 5:
                await asyncio.sleep(0.01)
        assert all(p.chain for p in places)
        await asyncio.sleep(1)
        v.check_live("b")


async def _fill_again(v, ok):
    await v.session.request_update(
        ok.request_id, wait_response=True, parameters={
            D20ParamType.FILL_PARAMETERS: {
                ParamType.LOCATION_FILTER: LocationFilter.relative(1)}})


@_PATHS
async def test_a_new_priority_moves_a_fill_with_live(monkeypatch, draft,
                                                     use_quic, hop):
    """A fill takes its subscription's priority; a joining FETCH has one of
    its own and leaves live's order when they part."""
    places = _places(monkeypatch)
    async with _path(_port(5, draft, use_quic, hop), draft, use_quic, hop,
                     _TIGHT) as v:
        await _half_a_group(v)
        ok, rid = await v.join()
        async with asyncio.timeout(2):
            while len(v.fetched.get(rid, ())) < 20:
                await asyncio.sleep(0.005)
        assert places[0].chain
        await v.session.request_update(
            ok.request_id, wait_response=True,
            parameters={ParamType.SUBSCRIBER_PRIORITY: 20})
        assert bool(places[0].chain) is (draft >= 20)
        # Out of live's order, a joining FETCH gets what both tracks leave.
        await _whole(v, rid, ok.largest_group_id, ok.largest_object_id,
                     8.0 if draft >= 20 else 20.0)
        await asyncio.sleep(1)
        v.check_live("a", ok)
        v.check_live("b")


@_PATHS
async def test_two_subscriptions_to_one_track_each_keep_their_order(
        draft, use_quic, hop):
    """A second subscription to track a joins with a fill while the first
    watches it: the fill goes among the second's live streams, the first's
    are not held up."""
    if draft < 20 or hop == "relay":
        pytest.skip("one subscription to a track per session: before d20, "
                    "and at the relay")
    async with _path(_port(6, draft, use_quic, hop), draft, use_quic, hop,
                     9_000_000) as v:
        first = []

        def on_object(m, _size, _us, group, _sg):
            if m.payload:
                first.append((v.time(), struct.unpack(
                    "!d", bytes(m.payload[:8]))[0], group, m.object_id))
        await v.session.subscribe(_NS, "a", on_object=on_object,
                                  wait_response=True)
        await asyncio.sleep(1)
        start = await _half_a_group(v)
        ok, rid = await v.join()
        done = await _whole(v, rid, ok.largest_group_id, ok.largest_object_id)
        await asyncio.sleep(1.5)
        # A session's second subscription starts live at the next group.
        v.check_live("a")
        v.check_live("b")
        locs = [g * _GROUP + o for *_, g, o in first]
        assert len(set(locs)) == len(locs)
        assert not set(range(min(locs), max(locs) + 1)) - set(locs)
        assert max(at - sent for at, sent, *_ in first if at >= start) < \
            0.5 * (done - start) + 0.2


async def _cancel(v, rid, draft):
    """Cancel a joining FETCH, or stop a fill's stream (d22 §3.4.1)."""
    if draft < 20:
        assert v.session.cancel_fetch(rid)
    else:
        v.session.stream_stop_sending(
            v.session._fetch_stream_by_request[rid], StreamResetCode.CANCELLED)


@_PATHS
@pytest.mark.parametrize("where", ["open", "behind"])
async def test_a_fill_cancelled_among_live_streams_leaves_live_flowing(
        where, draft, use_quic, hop):
    """Cancelled while it goes before live, in the open group, or while
    its older groups wait behind live: live goes on, nothing is lost."""
    case = 7 if where == "open" else 8
    async with _path(_port(case, draft, use_quic, hop), draft, use_quic, hop,
                     _TIGHT) as v:
        await _half_a_group(v)
        ok, rid = await (v.join() if where == "open"
                         else v.join(back=4, order=_DESC))
        # A draft 18 publisher sends live before the fill's newest group too.
        if where == "open" or (draft < 20 and hop == "publisher"):
            async with asyncio.timeout(8):
                while len(v.fetched.get(rid, ())) < 20:
                    await asyncio.sleep(0.005)
        else:
            await _whole(v, rid, ok.largest_group_id, ok.largest_object_id)
        at = v.time()
        await _cancel(v, rid, draft)
        await asyncio.sleep(2.5)
        n = len(v.fetched.get(rid, ()))
        await asyncio.sleep(0.5)
        assert len(v.fetched.get(rid, ())) == n
        v.check_live("a", ok)
        v.check_live("b")
        later = [b[0] - a[0] for a, b in zip(v.live["a"], v.live["a"][1:])
                 if a[0] > at + 0.3]
        assert later and max(later) < 0.5


def _reset_codes(session):
    """Request ID -> the reset code of its fetch stream, as they come."""
    codes = {}
    cleanup = session._cleanup_stream

    def spy(sid, code=0, reset_code=0, **kw):
        parser = getattr(session._data_streams.get(sid), "parser", None)
        if isinstance(parser, FetchHeader) and code:
            codes[parser.request_id] = canonical_stream_reset(
                reset_code, session._profile)
        return cleanup(sid, code, reset_code, **kw)
    session._cleanup_stream = spy
    return codes


@_PATHS
async def test_a_fill_past_its_delivery_timeout_is_reset(draft, use_quic, hop):
    """d22 §3.4: the fill keeps its subscription's delivery timeout (§5.2).
    The open group began longer ago, so none of it is sent: the fill stream
    is reset with DELIVERY_TIMEOUT and live goes on."""
    if draft < 20:
        pytest.skip("a joining FETCH carries no delivery timeout")
    async with _path(_port(9, draft, use_quic, hop), draft, use_quic,
                     hop) as v:
        codes = _reset_codes(v.session)
        start = await _half_a_group(v)
        ok, rid = await v.join(timeout_ms=300)
        async with asyncio.timeout(2):
            while rid not in codes:
                await asyncio.sleep(0.005)
        assert codes[rid] == StreamResetCode.DELIVERY_TIMEOUT
        assert not v.fetched.get(rid)
        await asyncio.sleep(1.5)
        v.check_live("a", ok)
        v.check_live("b")
        assert v.late("b", start) < 0.5


def _fill_in_order(v, rid):
    """The objects the fill or joining FETCH brought: each once, in
    Location order, none missing between them."""
    locs = [g * _GROUP + o for _, g, o in v.fetched.get(rid, ())]
    assert locs == sorted(locs) and len(set(locs)) == len(locs), locs[:10]
    if locs:
        assert locs == list(range(locs[0], locs[-1] + 1))
    return locs


_RELAY_PATHS = pytest.mark.parametrize(
    "draft, use_quic", [(d, q) for d, q, h in _CASES if h == "relay"],
    ids=[f"d{d}-{'quic' if q else 'wt'}" for d, q, h in _CASES
         if h == "relay"])


# A fill larger than the per-stream send budget: it still has objects to
# write when it gives way.
_SMALL_CAP = 64 << 10


@_RELAY_PATHS
@pytest.mark.parametrize("cap", [_SMALL_CAP, None], ids=["large", "held"])
async def test_a_fill_gives_way_inside_the_max_queue_age(monkeypatch, cap, draft,
                                                     use_quic):
    """No delivery timeout: the relay's --max-queue-age is the budget. Two groups
    back take longer than it to send, so the fill gives way to live. One
    larger than the send budget ends, CANCELLED, at the next object it
    would write, all older than the limit. One the transport already holds
    whole cannot be timed out (§5.2): it comes whole, behind live. No live
    object is lost either way and the fill's objects come in order."""
    monkeypatch.setattr(relay, "_max_queue_age_s", 1.2)
    places = _places(monkeypatch)
    case = 16 if cap else 26
    async with _path(_port(case, draft, use_quic, "relay"), draft, use_quic,
                     "relay", cap=cap) as v:
        codes = _reset_codes(v.session)
        start = await _half_a_group(v)
        ok, rid = await v.join(back=2)
        await _gave_way(places)
        if cap:
            async with asyncio.timeout(3):
                while rid not in codes:
                    await asyncio.sleep(0.005)
            assert codes[rid] == StreamResetCode.CANCELLED
            await asyncio.sleep(2)
        else:
            done = await _whole(v, rid, ok.largest_group_id,
                                ok.largest_object_id, 8.0)
            assert rid not in codes
            assert any(at < done for at, *_ in v.live["a"])
        got = _fill_in_order(v, rid)
        assert got and got[0] == (ok.largest_group_id - 2) * _GROUP
        v.check_live("a", ok)
        v.check_live("b")
        assert v.late("a", start) < 1.2
        assert v.late("b", start) < 0.3


@_RELAY_PATHS
async def test_a_joining_fetch_gives_way_inside_a_delivery_timeout(
        draft, use_quic):
    """A draft 18 joining FETCH carries no delivery timeout; its
    subscription's is its budget, and it ends CANCELLED."""
    if draft >= 20:
        pytest.skip("draft 18 joining FETCH")
    async with _path(_port(17, draft, use_quic, "relay"), draft, use_quic,
                     "relay", cap=_SMALL_CAP) as v:
        codes = _reset_codes(v.session)
        start = await _half_a_group(v)
        ok, rid = await v.join(back=2, timeout_ms=1200)
        async with asyncio.timeout(3):
            while rid not in codes:
                await asyncio.sleep(0.005)
        assert codes[rid] == StreamResetCode.CANCELLED
        await asyncio.sleep(2)
        assert _fill_in_order(v, rid)
        v.check_live("a", ok)
        v.check_live("b")
        assert v.late("a", start) < 1.2


@_PATHS
@pytest.mark.parametrize("link", ["fast", "slow"])
async def test_a_joiner_with_room_keeps_its_whole_fill(monkeypatch, link,
                                                       draft, use_quic, hop):
    """Live never nears the budget, so the fill is not moved: two groups
    back older than the relay's --max-queue-age on a fast link, or the open
    group on the slow link, sent well inside the limit."""
    lag, back, rate = ((0.6, 2, 60_000_000) if link == "fast"
                       else (0.8, 0, _RATE))
    monkeypatch.setattr(relay, "_max_queue_age_s", lag)
    places = _places(monkeypatch)
    case = 18 if link == "fast" else 19
    async with _path(_port(case, draft, use_quic, hop), draft, use_quic, hop,
                     rate) as v:
        codes = _reset_codes(v.session)
        start = await _half_a_group(v)
        ok, rid = await v.join(back=back)
        done = await _whole(v, rid, ok.largest_group_id,
                            ok.largest_object_id, 3.0)
        await asyncio.sleep(1)
        got = _fill_in_order(v, rid)
        assert got[0] == (ok.largest_group_id - back) * _GROUP
        assert got[-1] == ok.largest_group_id * _GROUP + ok.largest_object_id
        assert rid not in codes
        assert places and not any(p.yielded for p in places)
        before = sum(at < done for at, *_ in v.live["a"])
        assert before < 0.35 * _PER_S * (done - start) + 2, before
        v.check_live("a", ok)
        v.check_live("b")


@_PATHS
@pytest.mark.parametrize("prio", [20, 200])
async def test_a_fill_s_own_subscriber_priority_ranks_it(prio, draft,
                                                         use_quic, hop):
    """d22 §3.4 and rule 1: SUBSCRIBER_PRIORITY in FILL_PARAMETERS. More
    urgent than the subscriptions, the fill goes before both tracks' live;
    less urgent, after them."""
    if draft < 20:
        pytest.skip("FILL_PARAMETERS is draft 20 on")
    case = 20 if prio == 20 else 21
    async with _path(_port(case, draft, use_quic, hop), draft, use_quic,
                     hop) as v:
        start = await _half_a_group(v)
        params = {D20ParamType.FILL_PARAMETERS: {
            ParamType.LOCATION_FILTER: LocationFilter.relative(2),
            ParamType.SUBSCRIBER_PRIORITY: prio}}
        ok = await v.subscribe("a", params)
        rid = ok.request_id
        done = await _whole(v, rid, ok.largest_group_id,
                            ok.largest_object_id, 6.0)
        await asyncio.sleep(1)
        _fill_in_order(v, rid)
        v.check_live("a", ok)
        v.check_live("b")
        if prio == 20:
            # The other track waited for the fill.
            assert v.late("b", start) > 0.5 * (done - start)
        else:
            # Behind live, the fill holds neither track: while it is sent
            # each keeps its rate and its usual lateness. A fill ahead of
            # live would hold track a for most of those seconds.
            assert sum(at < done for at, *_ in v.live["a"]) > \
                0.5 * _PER_S * (done - start)
            a, b = v.lateness("a", start, done), v.lateness("b", start, done)
            why = (f"a: median {a[0]:.3f} s, worst {a[1]:.3f} s at "
                   f"{a[2] - start:+.2f} s; b: median {b[0]:.3f} s, worst "
                   f"{b[1]:.3f} s; fill done {done - start:+.2f} s")
            assert a[0] < 0.2 and a[0] <= b[0] + 0.05, why


async def _gave_way(places, timeout=3.0):
    async with asyncio.timeout(timeout):
        while not places or not places[0].yielded:
            await asyncio.sleep(0.005)
    return places[0]


@_RELAY_PATHS
async def test_a_fill_that_gives_way_inside_its_budget_comes_whole(
        monkeypatch, draft, use_quic):
    """It gives way at once (a test share of the budget) and its objects
    stay inside --max-queue-age: the rest of it comes in the link's spare
    room, after newer live objects, and nothing is lost or reset."""
    monkeypatch.setattr(delivery, "FILL_YIELD", 0.02)
    places = _places(monkeypatch)
    async with _path(_port(22, draft, use_quic, "relay"), draft, use_quic,
                     "relay") as v:
        codes = _reset_codes(v.session)
        await _half_a_group(v)
        ok, rid = await v.join()
        await _gave_way(places)
        done = await _whole(v, rid, ok.largest_group_id,
                            ok.largest_object_id)
        await asyncio.sleep(1)
        assert rid not in codes
        _fill_in_order(v, rid)
        assert any(at < done for at, *_ in v.live["a"])
        v.check_live("a", ok)
        v.check_live("b")


@_RELAY_PATHS
async def test_a_short_budget(monkeypatch, draft, use_quic):
    """A 300 ms --max-queue-age: a fill of the last group and the open one takes
    longer, so it gives way and ends, and live is back inside the limit.
    A quarter of it is little room: a slow host may still shed a group of
    live first."""
    monkeypatch.setattr(relay, "_max_queue_age_s", 0.3)
    async with _path(_port(23, draft, use_quic, "relay"), draft, use_quic,
                     "relay", cap=_SMALL_CAP) as v:
        codes = _reset_codes(v.session)
        await _half_a_group(v)
        ok, rid = await v.join(back=1)
        async with asyncio.timeout(3):
            while rid not in codes:
                await asyncio.sleep(0.005)
        ended = v.time()
        assert codes[rid] == StreamResetCode.CANCELLED
        await asyncio.sleep(2)
        _fill_in_order(v, rid)
        v.check_live("b")
        later = [(g * _GROUP + o, at - sent) for at, sent, g, o
                 in v.live["a"] if at > ended + 1]
        locs = [loc for loc, _ in later]
        assert locs == list(range(locs[0], locs[-1] + 1))
        assert max(late for _, late in later) < 0.3


@_RELAY_PATHS
async def test_a_fill_cancelled_after_it_gave_way(monkeypatch, draft,
                                                  use_quic):
    """FETCH_CANCEL, or STOP_SENDING on a fill, once it gave way: nothing
    more of it comes, live goes on."""
    monkeypatch.setattr(delivery, "FILL_YIELD", 0.02)
    places = _places(monkeypatch)
    async with _path(_port(24, draft, use_quic, "relay"), draft, use_quic,
                     "relay", _TIGHT) as v:
        await _half_a_group(v)
        ok, rid = await v.join(back=2)
        place = await _gave_way(places)
        async with asyncio.timeout(3):
            while not v.fetched.get(rid):
                await asyncio.sleep(0.005)
        await _cancel(v, rid, draft)
        await asyncio.sleep(1.5)
        n = len(v.fetched.get(rid, ()))
        await asyncio.sleep(0.5)
        assert len(v.fetched.get(rid, ())) == n
        assert place.yielded
        _fill_in_order(v, rid)
        v.check_live("a", ok)
        v.check_live("b")


@_RELAY_PATHS
async def test_a_joining_fetch_outlives_its_subscription_after_giving_way(
        monkeypatch, draft, use_quic):
    """The subscription ends once its joining FETCH gave way: the FETCH
    leaves live's order, is no longer held to the subscription's budget,
    and comes whole."""
    if draft >= 20:
        pytest.skip("draft 18 joining FETCH")
    monkeypatch.setattr(delivery, "FILL_YIELD", 0.02)
    places = _places(monkeypatch)
    async with _path(_port(25, draft, use_quic, "relay"), draft, use_quic,
                     "relay") as v:
        codes = _reset_codes(v.session)
        await _half_a_group(v)
        ok, rid = await v.join()
        place = await _gave_way(places)
        v.session.unsubscribe(ok.request_id)
        await _whole(v, rid, ok.largest_group_id, ok.largest_object_id)
        await asyncio.sleep(0.5)
        assert place.own and not place.watched
        assert rid not in codes
        _fill_in_order(v, rid)
        v.check_live("b")


@_RELAY_PATHS
async def test_a_cancelled_fill_then_gives_way(monkeypatch, draft, use_quic):
    """FETCH_CANCEL, or STOP_SENDING on a fill, then the move behind live
    on its gone stream: nothing to do, and live goes on."""
    places = _places(monkeypatch)
    async with _path(_port(27, draft, use_quic, "relay"), draft, use_quic,
                     "relay", _TIGHT, cap=_SMALL_CAP) as v:
        await _half_a_group(v)
        ok, rid = await v.join(back=2)
        async with asyncio.timeout(3):
            while not v.fetched.get(rid):
                await asyncio.sleep(0.005)
        place = places[0]
        await _cancel(v, rid, draft)
        await asyncio.sleep(0.3)
        place.give_way(5.0)
        assert place.yielded
        await asyncio.sleep(1.5)
        _fill_in_order(v, rid)
        v.check_live("a", ok)
        v.check_live("b")


@_RELAY_PATHS
async def test_a_fill_whose_write_waits_behind_live_ends(monkeypatch, draft,
                                                         use_quic):
    """5% room on the link: once the fill gives way its writer waits for
    room behind live for seconds. The fill ends within its budget all the
    same, by the lane check or, if room came first, by its next object's
    own check; live is not touched."""
    monkeypatch.setattr(relay, "_max_queue_age_s", 1.6)
    places = _places(monkeypatch)
    async with _path(_port(28, draft, use_quic, "relay"), draft, use_quic,
                     "relay", 4_200_000, cap=_SMALL_CAP) as v:
        codes = _reset_codes(v.session)
        start = await _half_a_group(v)
        ok, rid = await v.join(back=2)
        await _gave_way(places)
        async with asyncio.timeout(1.6 + 1.0):
            while rid not in codes:
                await asyncio.sleep(0.005)
        assert codes[rid] == StreamResetCode.CANCELLED
        await asyncio.sleep(2)
        _fill_in_order(v, rid)
        v.check_live("a", ok)
        v.check_live("b")
        assert v.late("a", start) < 1.6
