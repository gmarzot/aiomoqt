"""A Largest Object subscriber joining a relay mid-group, with a joining
FETCH for the head: the subscription starts after the Largest its
SUBSCRIBE_OK reported, so the head comes by the FETCH only. Two tracks on
one publisher session, over raw QUIC and WebTransport."""
import asyncio

import pytest

from aiomoqt.delivery import FanoutDelivery
from aiomoqt.track import PublishedTrack
from aiomoqt.types import FetchType, FilterType, GroupOrder

from aiomoqt.tests._certs import requires_certs
from aiomoqt.tests._mcp import until, via_relay

pytestmark = requires_certs

NS = "join/head"
GROUP = 6
GROUPS = 3
SIZES = {"video": 48, "audio": 24}
DRAFTS = (16, 18)


class _Held(PublishedTrack):
    """Objects 0 and 1 of group 0 before anyone subscribes; the rest once
    `tail` is set."""

    def __init__(self, session, name, tail):
        super().__init__(session, namespace=NS, trackname=name,
                         object_size=SIZES[name], group_size=GROUP,
                         fetch_history_bytes=1 << 20)
        self.tail = tail

    async def produce(self, out):
        for o in range(GROUP * GROUPS):
            if o == 2:
                await self.tail.wait()
            g, oid = divmod(o, GROUP)
            await out.write(g, oid, bytes(self.object_size),
                            group_start=oid == 0,
                            end_of_group=oid == GROUP - 1)
            await asyncio.sleep(0.01)

    def start(self):
        out = FanoutDelivery(max_bytes=self.lane_bytes)
        out.on_write = self._on_produced
        out.on_sent = self._on_sent
        self._out = out
        self._ensure_production()


@pytest.fixture
def mid_group_lane(monkeypatch):
    """The publisher serves a new subscription from its next object, not
    the next group."""
    add = FanoutDelivery.add
    monkeypatch.setattr(
        FanoutDelivery, "add",
        lambda self, d, gate=True, joining=True, deadline=None:
        add(self, d, gate=gate, joining=False, deadline=deadline))


@pytest.mark.asyncio
@pytest.mark.parametrize("draft", DRAFTS, ids=[f"d{d}" for d in DRAFTS])
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_mid_group_join_gets_the_head_once(mid_group_lane, draft,
                                                   use_quic):
    port = 47900 + 2 * DRAFTS.index(draft) + (not use_quic)
    by_size = {s: n for n, s in SIZES.items()}
    async with via_relay(port, use_quic, draft) as connect:
        pub = await connect()
        tail = asyncio.Event()
        tracks = {n: _Held(pub, n, tail) for n in SIZES}
        for t in tracks.values():
            t.attach()
            t.start()
        await until(lambda: all(t._largest == (0, 1)
                                for t in tracks.values()))
        await pub.publish_namespace(namespace=NS, wait_response=True)

        rx = await connect()
        live = {n: [] for n in SIZES}
        fetched = {}
        def _on_object(msg, _n, _ts, g, _sg):
            name = by_size.get(len(msg.payload or b""))
            if name is not None:
                live[name].append((g, msg.object_id))
        rx.on_object_received = _on_object
        rx.on_fetch_object = (
            lambda o, _n, _ts, rid: fetched.setdefault(rid, [])
            .append((o.group_id, o.object_id)))
        reqs = {}
        for name in SIZES:
            ok = await rx.subscribe(NS, name,
                                    filter_type=FilterType.LATEST_OBJECT,
                                    group_order=GroupOrder.DESCENDING,
                                    wait_response=True)
            assert (ok.largest_group_id, ok.largest_object_id) == (0, 1)
            reqs[name] = rx.joining_fetch(
                ok.request_id, 0, fetch_type=FetchType.RELATIVE_JOINING)
        await until(lambda: all(len(fetched.get(r.request_id, [])) >= 2
                                for r in reqs.values()))
        tail.set()
        assert await until(lambda: all(
            (GROUPS - 1, GROUP - 1) in got for got in live.values()))
        await asyncio.sleep(0.1)
        for name in SIZES:
            assert fetched.get(reqs[name].request_id) == [(0, 0), (0, 1)], (
                name, fetched)
            assert sorted(live[name]) == [
                (g, o) for g in range(GROUPS) for o in range(GROUP)
                if (g, o) > (0, 1)], (name, sorted(live[name]))
