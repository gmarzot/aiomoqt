"""PUBLISH_DONE's Stream Count from aiomoqt-relay is the streams of the
subscription it ends, not those of earlier ones to the track on the same
session: a count too high holds the subscriber until it gives up on them.
One ended while its lane opens a stream has the draft's unknown count.
Two tracks on one session, raw QUIC and WebTransport."""
import asyncio

import pytest

from aiomoqt.tests._certs import requires_certs
from aiomoqt.tests.test_relay_send_lanes import (  # noqa: F401
    _NS, _relay, _Sub, _until, relay_tables)
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.track import PublishedTrack, SubscribedTrack
from aiomoqt.types import FilterType, StreamResetCode, SubscribeDoneCode

pytestmark = requires_certs

_PORT = 39990
_NAMES = ("video", "audio")
_CASES = [(18, "range"), (22, "update")]


async def _ended_once(session, name, how):
    """Subscribe, let the relay end it, and return (code, Stream Count,
    groups received, seconds from PUBLISH_DONE to the track's end)."""
    sub, done = _Sub(), []
    loop = asyncio.get_running_loop()
    rt = relay._tracks.get((relay._ns_tuple(_NS), name.encode()))
    track = SubscribedTrack(session, _NS, name, on_object=sub.on_object)
    track.on_done = lambda m: done.append((m, loop.time()))
    if how == "range":
        at = rt.largest[0] + 1 if rt is not None and rt.largest else 1
        await track.subscribe(timeout=5, filter_type=FilterType.ABSOLUTE_RANGE,
                              start_group=at, end_group=at + 2)
    else:
        await track.subscribe(timeout=5)
        assert await _until(lambda: len(sub.objects) >= 3)
        rt = relay._tracks[(relay._ns_tuple(_NS), name.encode())]
        d = rt.downstream[-1]
        rt.downstream.remove(d)
        rt._end(d, SubscribeDoneCode.UPDATE_FAILED, None, "filter refused")
    assert await _until(lambda: track.end is not None, 10.0)
    (m, at), = done
    return m.status_code, m.stream_count, len(sub.objects), loop.time() - at


@pytest.mark.parametrize("draft, how", _CASES, ids=["d18-range", "d22-update"])
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_each_subscription_counts_its_own_streams(
        draft, how, use_quic, relay_tables):  # noqa: F811
    port = _PORT + 2 * (draft == 22) + (not use_quic)
    async with _relay(port, use_quic, draft) as connect:
        pub = await connect()
        for name in _NAMES:
            PublishedTrack(pub, namespace=_NS, trackname=name,
                           object_size=500, group_size=5, rate=50).attach()
        await pub.publish_namespace(namespace=_NS, wait_response=True)
        # Keeps both tracks flowing between the subscriptions under test.
        keep = await connect()
        for name in _NAMES:
            await _Sub().subscribe(keep, name)
        viewer = await connect()
        for _ in range(3):
            for code, count, groups, lag in await asyncio.gather(*(
                    _ended_once(viewer, name, how) for name in _NAMES)):
                assert code == (SubscribeDoneCode.SUBSCRIPTION_ENDED
                                if how == "range"
                                else SubscribeDoneCode.UPDATE_FAILED)
                assert groups <= count <= groups + 1, (count, groups)
                assert lag < 1.0


def _hold_open(session):
    """The session's next stream opens reach the subscriber but do not
    return; a cancelled one resets its stream, as open_uni_stream() does.
    Returns the IDs opened."""
    real, held = session.open_uni_stream, []

    async def hold(*args, **kw):
        sid = await real(*args, **kw)
        held.append(sid)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            session.stream_reset(sid, StreamResetCode.CANCELLED)
            raise
    session.open_uni_stream = hold
    return held


@pytest.mark.parametrize("draft, unknown", [
    (16, 2**62 - 1), (18, 2**62 - 1), (22, 2**64 - 1)])
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_ended_while_a_stream_opens_the_count_is_unknown(
        draft, unknown, use_quic, relay_tables):  # noqa: F811
    port = _PORT + 10 + draft + (not use_quic)
    async with _relay(port, use_quic, draft) as connect:
        pub = await connect()
        for name in _NAMES:
            PublishedTrack(pub, namespace=_NS, trackname=name,
                           object_size=500, group_size=5, rate=50).attach()
        await pub.publish_namespace(namespace=_NS, wait_response=True)
        viewer = await connect()
        subs, done = {}, {}
        for name in _NAMES:
            subs[name] = sub = _Sub()
            track = SubscribedTrack(viewer, _NS, name, on_object=sub.on_object)
            track.on_done = lambda m, n=name: done.setdefault(n, m)
            await track.subscribe(timeout=5)
        assert await _until(lambda: all(len(s.objects) >= 2
                                        for s in subs.values()))
        tracks = {n: relay._tracks[(relay._ns_tuple(_NS), n.encode())]
                  for n in _NAMES}
        # The relay's session is the same for both.
        held = _hold_open(tracks["video"].downstream[0].session)
        assert await _until(lambda: len(held) == 2)
        (d,) = tracks["video"].downstream
        tracks["video"]._ds_remove(d)
        tracks["video"]._end(d, SubscribeDoneCode.UPDATE_FAILED, None, "ended")
        assert await _until(lambda: "video" in done)
        assert done["video"].stream_count == unknown
        assert "audio" not in done
