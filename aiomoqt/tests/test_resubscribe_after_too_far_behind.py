"""Recovery after PUBLISH_DONE TOO_FAR_BEHIND, opt-in: a subscriber with
SubscribedTrack.resubscribe (sub_media --on-done resubscribe) subscribes again at
the live edge; aiomoqt-relay --upstream-resubscribe does so upstream,
keeping its subscribers with a delivery timeout and ending those
without. Off, the track ends as before. Raw QUIC and WebTransport."""
import asyncio
import re
import time
from functools import partial

import pytest

from aiomoqt.tests._certs import requires_certs
from aiomoqt.tests.test_pub_media_frindell import _through_relay
from aiomoqt.tests.test_relay_send_lanes import (  # noqa: F401
    _NS, _relay, _Sub, _until, relay_tables)
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.track import PublishedTrack, SubscribedTrack
from aiomoqt.types import ParamType, SubscribeDoneCode

pytestmark = requires_certs

_PORT = 39930
_GROUP, _RATE = 10, 30
_BEHIND = SubscribeDoneCode.TOO_FAR_BEHIND
_QUIC = pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
_AGAIN = pytest.mark.parametrize("again", [True, False], ids=["on", "off"])


class _Viewer(_Sub):
    """A SubscribedTrack's objects and the PUBLISH_DONE codes it got."""

    def __init__(self, session, name="video", again=False, timeout_ms=None):
        super().__init__()
        self.done = []
        params = ({ParamType.DELIVERY_TIMEOUT: timeout_ms} if timeout_ms
                  else None)
        self.track = SubscribedTrack(session, _NS, name,
                                     on_object=self.on_object)
        self.track.on_done = lambda m: self.done.append(m.status_code)
        self._subscribe = partial(self.track.subscribe, timeout=5,
                                  parameters=params)
        if again:
            self.track.resubscribe = self._subscribe

    def top(self):
        return max(g for g, _ in self.objects)


async def _publish(connect):
    pub = await connect()
    pt = PublishedTrack(pub, namespace=_NS, trackname="video",
                        object_size=1000, group_size=_GROUP, rate=_RATE)
    pt.attach()
    await pub.publish_namespace(namespace=_NS, wait_response=True)
    return pub, pt


def _relayed():
    return relay._tracks[(relay._ns_tuple(_NS), b"video")]


@_AGAIN
@_QUIC
@pytest.mark.parametrize("draft", [18, 22])
async def test_a_viewer_subscribes_again_at_the_live_edge(
        use_quic, draft, again, relay_tables):  # noqa: F811
    port = _PORT + 4 * [18, 22].index(draft) + 2 * again + (not use_quic)
    async with _relay(port, use_quic, draft) as connect:
        await _publish(connect)
        v = _Viewer(await connect(), again=again)
        await v._subscribe()
        assert await _until(lambda: v.count >= 5)
        rt = _relayed()
        (d,) = rt.downstream
        rt.too_far_behind(d.lane)
        assert await _until(lambda: v.done)
        await asyncio.sleep(0.2)
        cut, top = v.count, v.top()
        await asyncio.sleep(1.0)
        after = v.count
        downstream = list(rt.downstream)
    assert v.done == [_BEHIND]
    if again:
        assert v.track.resubscribes == 1 and v.track.end is None
        assert after > cut + _RATE // 2 and v.top() > top, (cut, after)
        assert len(downstream) == 1 and downstream[0] is not d
    else:
        assert v.track.resubscribes == 0
        assert v.track.end.code == _BEHIND
        assert after == cut and not downstream


async def test_it_waits_longer_while_it_keeps_being_ended(
        relay_tables):  # noqa: F811
    async with _relay(_PORT + 8, True, 18) as connect:
        await _publish(connect)
        v = _Viewer(await connect(), again=True)
        await v._subscribe()
        rt = _relayed()
        loop = asyncio.get_running_loop()
        waits = []

        def flowing(n):
            return (v.track.resubscribes == n and rt.downstream
                    and rt.downstream[0].lane is not None)
        assert await _until(lambda: flowing(0))
        for n in range(1, 4):
            (d,) = rt.downstream
            t0 = loop.time()
            rt.too_far_behind(d.lane)
            assert await _until(lambda: v.track.resubscribes == n, 5.0)
            waits.append(loop.time() - t0)
            assert await _until(lambda: flowing(n))
        # Ended once more, then unsubscribed during the wait.
        (d,) = rt.downstream
        rt.too_far_behind(d.lane)
        assert await _until(lambda: len(v.done) == 4)
        v.track.unsubscribe()
        await asyncio.sleep(4.5)
        assert not rt.downstream and v.track.resubscribes == 3
    assert waits[0] < 0.5 and 1.0 <= waits[1] < 1.5 and 2.0 <= waits[2] < 2.5, \
        waits
    assert v.track.end.kind.value == "cancelled"


@_AGAIN
@_QUIC
@pytest.mark.parametrize("draft", [18, 22])
async def test_the_relay_subscribes_upstream_again(
        use_quic, draft, again, relay_tables, monkeypatch):  # noqa: F811
    monkeypatch.setattr(relay, "_upstream_resubscribe", again)
    port = (_PORT + 10 + 4 * [18, 22].index(draft) + 2 * again
            + (not use_quic))
    async with _relay(port, use_quic, draft) as connect:
        pub, pt = await _publish(connect)
        timed = _Viewer(await connect(), timeout_ms=5000)
        untimed = _Viewer(await connect())
        await timed._subscribe()
        await untimed._subscribe()
        assert await _until(lambda: untimed.count >= 5 and timed.count >= 5)
        rt = _relayed()
        up = rt.upstream
        pt._end_subscription(pt._sub_for(pub), _BEHIND)
        assert await _until(lambda: untimed.done)
        await asyncio.sleep(0.2)
        cut, top = timed.count, timed.top()
        await asyncio.sleep(1.0)
        after = timed.count
        serving = rt.upstream
        kept = len(rt.downstream)
    assert untimed.done == [_BEHIND]
    if again:
        assert timed.done == [] and kept == 1
        assert serving is not up and rt.feed is not None
        assert after > cut + _RATE // 2 and timed.top() > top, (cut, after)
    else:
        assert timed.done == [_BEHIND] and after == cut


@_AGAIN
@_QUIC
async def test_sub_media_resubscribe(use_quic, again, monkeypatch, capsys,
                                     relay_tables):  # noqa: F811
    port = _PORT + 20 + 2 * again + (not use_quic)
    url = f"{'moqt' if use_quic else 'https'}://localhost:{port}/"
    ns = f"resub/{int(use_quic)}{int(again)}"
    flags = ["--on-done", "resubscribe"] if again else []

    async def cut():
        key = (relay._ns_tuple(ns), b"audio")
        assert await _until(lambda: key in relay._tracks
                            and relay._tracks[key].downstream, 10.0)
        await asyncio.sleep(1.0)
        rt = relay._tracks[key]
        (d,) = rt.downstream
        rt.too_far_behind(d.lane)

    task = asyncio.ensure_future(cut())
    rc = await _through_relay(monkeypatch, url, port, 18, use_quic,
                              ["-N", ns],
                              ["-N", ns, "--analyze", "-t", "3", "-i", "1",
                               *flags])
    await task
    err = capsys.readouterr().err
    again_line = re.search(r"audio: subscribed again (\d+) times", err)
    assert rc == 0, err
    if again:
        assert again_line and again_line.group(1) == "1", err
    else:
        assert again_line is None, err


async def test_a_refused_resubscribe_ends_the_track(relay_tables):  # noqa: F811
    async with _relay(_PORT + 30, True, 18) as connect:
        pub, pt = await _publish(connect)
        v = _Viewer(await connect(), again=True)
        await v._subscribe()
        rt = _relayed()
        refused = []

        async def gated():
            assert await _until(
                lambda: not relay._announcers(relay._ns_tuple(_NS)), 10.0)
            try:
                return await v._subscribe()
            finally:
                refused.append(time.monotonic())
        for n in (1, 2):
            assert await _until(lambda: v.track.resubscribes == n - 1
                                and rt.downstream
                                and rt.downstream[0].lane is not None)
            rt.too_far_behind(rt.downstream[0].lane)
            if n == 1:
                assert await _until(lambda: v.track.resubscribes == 1)
                v.track.resubscribe = gated
        # The publisher leaves; the relay refuses once it has seen that.
        pub.close()
        assert await _until(lambda: v.track.end is not None, 15.0)
        # Ended at the refusal, not after waiting for the old
        # subscription's streams.
        assert time.monotonic() - refused[0] < 1.0
    assert v.track.resubscribes == 1 and v.track.end.code == _BEHIND


async def test_a_refused_upstream_resubscribe_ends_the_track(
        relay_tables, monkeypatch):  # noqa: F811
    monkeypatch.setattr(relay, "_upstream_resubscribe", True)
    async with _relay(_PORT + 31, True, 18) as connect:
        pub, pt = await _publish(connect)
        timed = _Viewer(await connect(), timeout_ms=5000)
        await timed._subscribe()
        assert await _until(lambda: timed.count >= 5)
        del pub._published_tracks[pub._track_key(pt.namespace, pt.trackname)]
        pt._end_subscription(pt._sub_for(pub), _BEHIND)
        assert await _until(lambda: timed.done, 5.0)
    assert timed.done == [_BEHIND]
