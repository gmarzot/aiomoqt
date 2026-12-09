"""What a viewer gets when it joins over a link only a little faster than
its streams: the start of the open group before that track's live objects,
the rest of a long fill without starving it, and neither the other track nor
live dropped for it. Two tracks a session, from a publisher and through the
relay."""
import asyncio
import contextlib
import struct

import pytest

from aiomoqt import delivery
from aiomoqt.client import MOQTClient
from aiomoqt.delivery import FillLead
from aiomoqt.media.broadcast import delivery_timeout_params
from aiomoqt.messages.params import D20ParamType, LocationFilter
from aiomoqt.server import MOQTServer
from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._slow_link import SlowLink
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.track import PublishedTrack
from aiomoqt.types import GroupOrder, MOQTMessageType, ParamType

pytestmark = requires_certs

_NS = "open/first"
_SIZE, _PER_S, _GROUP = 1000, 250, 250          # 2 Mb/s a track, 1 s groups
# The link for both, and one with next to no room.
_RATE, _TIGHT = 5_500_000, 4_500_000
_ASC, _DESC = GroupOrder.ASCENDING, GroupOrder.DESCENDING
_CASES = [(18, True, "relay"), (18, False, "relay"), (22, True, "relay"),
          (22, False, "relay"), (22, True, "publisher")]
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


@contextlib.asynccontextmanager
async def _path(port, draft, use_quic, hop, rate=_RATE):
    """A viewer behind the slow link that has watched track b for 1.5 s."""
    for table in (relay._announced, relay._announce_requests, relay._tracks,
                  relay._track_subs, relay._ns_subs):
        table.clear()
    viewer = {}
    if hop == "relay":
        server = relay._build_server("127.0.0.1", port, CERT, KEY,
                                     use_quic=use_quic, draft=draft)
    else:
        server = MOQTServer(host="127.0.0.1", port=port, certificate=CERT,
                            private_key=KEY, path="/", use_quic=use_quic,
                            supported_drafts=draft)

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


_FILLS = pytest.mark.parametrize("draft, use_quic, hop", [
    c for c in _CASES if c[0] >= 20], ids=[
    f"d{d}-{'quic' if q else 'wt'}-{h}" for d, q, h in _CASES if d >= 20])


@_FILLS
async def test_a_fill_longer_than_its_lead_is_not_starved(
        monkeypatch, draft, use_quic, hop):
    """What is left shares the link, as without a lead: with only what live
    leaves, it would take 3 s."""
    monkeypatch.setattr(delivery, "FILL_LEAD_S", 0.1)
    async with _path(_port(2, draft, use_quic, hop), draft, use_quic, hop,
                     _TIGHT) as v:
        start = await _half_a_group(v)
        ok, rid = await v.join()
        done = await _whole(v, rid, ok.largest_group_id, ok.largest_object_id)
        assert done - start < 1.6
        await asyncio.sleep(1)
        v.check_live("a", ok)
        v.check_live("b")


@_FILLS
async def test_older_groups_first_are_not_starved(draft, use_quic, hop):
    """Two groups back, ascending: all in 3.5 s on an equal share, 10 s on
    what live leaves."""
    async with _path(_port(3, draft, use_quic, hop), draft, use_quic, hop,
                     _TIGHT) as v:
        start = await _half_a_group(v)
        ok, rid = await v.join(back=2)
        done = await _whole(v, rid, ok.largest_group_id, ok.largest_object_id)
        assert done - start < 5.5
        assert v.check_live("a", ok) < 0.5
        v.check_live("b")


_RELAYED = pytest.mark.parametrize("draft, use_quic", [
    (18, True), (22, True), (22, False)])


@_PATHS
async def test_a_delivery_timeout_keeps_the_order(monkeypatch, draft,
                                                  use_quic, hop):
    leads = _count_leads(monkeypatch)
    async with _path(_port(4, draft, use_quic, hop), draft, use_quic,
                     hop) as v:
        await _half_a_group(v)
        ok, rid = await v.join(timeout_ms=600)
        await _whole(v, rid, ok.largest_group_id, ok.largest_object_id)
        await asyncio.sleep(1)
        assert leads == []
        v.check_live("a", ok)
        v.check_live("b")


@_RELAYED
async def test_a_short_lag_limit_costs_no_live_object(monkeypatch, draft,
                                                      use_quic):
    """Live may wait 1 s: the start leads for half of it, then shares, and
    is whole as soon as without a lead."""
    monkeypatch.setattr(relay, "_lag_limit", 1.0)
    async with _path(_port(5, draft, use_quic, "relay"), draft, use_quic,
                     "relay") as v:
        start = await _half_a_group(v)
        ok, rid = await v.join()
        done = await _whole(v, rid, ok.largest_group_id, ok.largest_object_id)
        assert done - start < 1.5
        await asyncio.sleep(1)
        v.check_live("a", ok)
        v.check_live("b")


@_RELAYED
async def test_a_fill_costs_no_live_object_the_lane_s_bound(
        monkeypatch, draft, use_quic):
    """No time limit, 200 kB of live at most: 0.8 s of the track."""
    monkeypatch.setattr(relay, "_lag_limit", 0)
    monkeypatch.setattr(relay, "LANE_BYTES", 200_000)
    async with _path(_port(6, draft, use_quic, "relay"), draft, use_quic,
                     "relay") as v:
        await _half_a_group(v)
        ok, _rid = await v.join()
        await asyncio.sleep(4)
        v.check_live("a", ok)
        v.check_live("b")


def _count_leads(monkeypatch):
    """The FillLeads, as their streams open."""
    leads, opened = [], FillLead.open

    def spy(self, stream_id):
        leads.append(self)
        opened(self, stream_id)
    monkeypatch.setattr(FillLead, "open", spy)
    return leads


@_PATHS
async def test_once_per_join(monkeypatch, draft, use_quic, hop):
    """Four in a row: the later ones do not hold up live again. Who leaves
    and subscribes again joins anew."""
    leads = _count_leads(monkeypatch)
    async with _path(_port(7, draft, use_quic, hop), draft, use_quic,
                     hop) as v:
        await _half_a_group(v)
        ok, rid = await v.join()
        done = await _whole(v, rid, ok.largest_group_id, ok.largest_object_id)
        for _ in range(3):
            v.again(ok, 0)
            await asyncio.sleep(0.3)
        await asyncio.sleep(1.5)
        v.check_live("a", ok)
        got = [x for x in v.live["a"] if x[0] > done + 0.2]
        assert max(b[0] - a[0] for a, b in zip(got, got[1:])) < 0.3
        assert len(leads) == 1
        v.session.unsubscribe(ok.request_id)
        await asyncio.sleep(0.3)
        await _half_a_group(v)
        ok, rid = await v.join()
        await _whole(v, rid, ok.largest_group_id, ok.largest_object_id)
        assert len(leads) == 2


@_PATHS
async def test_a_new_priority_during_the_lead(monkeypatch, draft, use_quic,
                                              hop):
    """A fill stays ahead of its subscription's live; a joining FETCH, which
    has a priority of its own, does not."""
    leads = _count_leads(monkeypatch)
    async with _path(_port(8, draft, use_quic, hop), draft, use_quic, hop,
                     _TIGHT) as v:
        await _half_a_group(v)
        ok, rid = await v.join()
        async with asyncio.timeout(2):
            while len(v.fetched.get(rid, ())) < 20:
                await asyncio.sleep(0.005)
        assert leads[0].leading
        await v.session.request_update(
            ok.request_id, wait_response=True,
            parameters={ParamType.SUBSCRIBER_PRIORITY: 20})
        assert leads[0].leading is (draft >= 20)
        await _whole(v, rid, ok.largest_group_id, ok.largest_object_id)
        await asyncio.sleep(1)
        v.check_live("a", ok)
        v.check_live("b")


@_PATHS
async def test_a_resumed_subscription_joins_anew(monkeypatch, draft, use_quic,
                                                 hop):
    leads = _count_leads(monkeypatch)
    async with _path(_port(9, draft, use_quic, hop), draft, use_quic,
                     hop) as v:
        await _half_a_group(v)
        ok, rid = await v.join()
        await _whole(v, rid, ok.largest_group_id, ok.largest_object_id)
        for forward in (0, 1):
            await v.session.request_update(ok.request_id, forward=forward,
                                           wait_response=True)
            await asyncio.sleep(0.2)
        await _half_a_group(v)
        if draft < 20:
            v.again(ok, 0)
        else:
            await v.session.request_update(
                ok.request_id, wait_response=True, parameters={
                    D20ParamType.FILL_PARAMETERS: {
                        ParamType.LOCATION_FILTER: LocationFilter.relative(1)
                    }})
        async with asyncio.timeout(3):
            while len(leads) < 2:
                await asyncio.sleep(0.01)
