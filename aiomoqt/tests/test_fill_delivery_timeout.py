"""A fill keeps its subscription's OBJECT_DELIVERY_TIMEOUT (d22 §3.4,
§5.2): an object that arrived longer ago is not sent, and the fill stream
is reset with DELIVERY_TIMEOUT. No I/O; test_open_group_first.py runs it
through the relay and a publisher."""
import time
from types import SimpleNamespace

import pytest

from aiomoqt import delivery
from aiomoqt.delivery import ObjectHistory
from aiomoqt.messages.data import FETCH_FLAGS_END_UNKNOWN, FetchObject
from aiomoqt.messages.params import D20ParamType
from aiomoqt.tests.test_fill_place import _Session as _Placed
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.track import PublishedTrack
from aiomoqt.types import StreamResetCode


class _Session(_Placed):
    """What serve_fetch writes, resets and FINs."""

    def __init__(self):
        super().__init__()
        self.written, self.resets, self.fins = [], [], 0

    async def stream_write_drain(self, _sid, data, **_kw):
        self.written.append(bytes(data))

    def stream_fin(self, _sid):
        self.fins += 1

    def stream_reset(self, sid, code, **kw):
        self.resets.append((sid, code, kw))


def _objects(*ages, marker=False):
    """Objects of group 5 that arrived `ages` seconds ago; None: unknown."""
    now = time.monotonic()
    for k, age in enumerate(ages):
        yield FetchObject(group_id=5, object_id=k, payload=b"x",
                          arrival=None if age is None else now - age)
    if marker:
        yield FetchObject(group_id=5, object_id=len(ages),
                          end_of_range=FETCH_FLAGS_END_UNKNOWN)


async def test_the_first_object_past_the_timeout_resets_the_stream():
    s = _Session()
    sid = await s.serve_fetch(1, _objects(0.1, 0.2, 2.0, 0.1),
                              delivery_timeout_ms=1000)
    header, *sent = s.written
    assert len(sent) == 2
    assert s.resets == [(sid, StreamResetCode.DELIVERY_TIMEOUT,
                         {"reliable_size": len(header)})]
    assert not s.fins
    assert 1 not in s._served_fetch_streams


async def test_without_a_timeout_every_object_goes():
    s = _Session()
    await s.serve_fetch(1, _objects(0.1, 60.0))
    assert len(s.written) == 3 and s.fins == 1 and not s.resets


async def test_objects_of_unknown_arrival_and_markers_never_expire():
    s = _Session()
    await s.serve_fetch(1, _objects(None, None, marker=True),
                        delivery_timeout_ms=1)
    assert len(s.written) == 4 and s.fins == 1 and not s.resets


def test_the_history_keeps_when_each_object_came():
    h = ObjectHistory(1 << 20)
    before = time.monotonic()
    h.add(5, 0, b"a")
    mid = time.monotonic()
    h.add(5, 1, b"b")
    after = time.monotonic()
    a, b = h.fetch((5, 0), (5, 1))
    assert before <= a.arrival <= mid <= b.arrival <= after


def test_the_relay_cache_gives_each_object_s_arrival():
    cache = relay._ObjectCache()
    for g, o, born in [(4, 0, 1.0), (5, 0, 2.0), (5, 1, 3.0), (6, 0, 4.0)]:
        cache.append(g, 0, o, b"x", None, 128, None, None, born)
    assert cache.arrivals(5, 5) == {(5, 0): 2.0, (5, 1): 3.0}
    assert cache.arrivals(5) == {(5, 0): 2.0, (5, 1): 3.0, (6, 0): 4.0}
    rows = [(5, 0, 0, b"a", None, 128, None), (5, 0, 1, b"b", None, 128, None)]
    got = relay._counted_fetch(rows, None, "cache", (), {(5, 0): 2.0})
    assert [o.arrival for o in got] == [2.0, None]


@pytest.mark.parametrize("track_ms, sub_ms, reset", [
    (0, 0, False), (800, 0, False), (0, 500, True), (800, 500, True),
    (500, 800, True)])
async def test_a_publisher_s_fill_keeps_the_smaller_timeout(
        monkeypatch, track_ms, sub_ms, reset):
    """§5.2: the smaller non-zero of the track's and the subscriber's, on
    an object that came 0.65 s ago."""
    s = _Session()
    track = PublishedTrack(s, "ns", "t")
    track._history = ObjectHistory(1 << 20)
    came = time.monotonic() - 0.65
    monkeypatch.setattr(delivery, "_monotonic", lambda: came)
    track._history.add(5, 0, b"x")
    track.object_delivery_timeout = track_ms
    sub = track._subs[0]
    sub.track_alias, sub.object_timeout = 7, sub_ms
    msg = SimpleNamespace(request_id=4,
                          parameters={D20ParamType.FILL_PARAMETERS: {}})
    await track._serve_fill(s, sub, msg, (5, 0))
    if reset:
        assert [r[1] for r in s.resets] == [StreamResetCode.DELIVERY_TIMEOUT]
        assert len(s.written) == 1 and not s.fins
    else:
        assert not s.resets and len(s.written) == 2 and s.fins == 1
