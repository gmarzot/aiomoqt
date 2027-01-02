"""Writer — push-style publication, numbering and queue policy.

The track is driven with a stub session and a recording delivery, so the
numbering contract and the on_full policy are tested without a relay.
Numbering matters: objects are numbered ONCE into a delivery the track
spreads across peers, so a wrong number here is wrong for every peer.
"""
import asyncio
import contextlib
from types import SimpleNamespace

import pytest

from aiomoqt.agent import (
    Priority, PublishSpec, SubscribeSpec, TrackRef, Unsupported,
)
from aiomoqt.agent.errors import AgentError
from aiomoqt.agent.session import AgentSession
from aiomoqt.agent.writer import (
    WriteRefused, _as_bytes, build_writer, writers_by_priority,
)
from aiomoqt.context import profile_for
from aiomoqt.delivery import StreamMapping
from aiomoqt.types import MOQTRequestError


class _StubSession:
    """Records what the agent asks of a session. PUBLISH_NAMESPACE is
    answered a loop turn later, the first `refuse` with an error, and
    data-plane writes are taken as by a peer that keeps up. `log` holds
    announcements, replies and withdrawals in order."""

    def __init__(self, announced=(), refuse=0):
        self.calls = []
        self.handlers = {}
        self.stream_end = {}
        self.announced = set(announced)
        self.refuse = refuse
        self.log = []
        self.params = []
        self.attached = []
        self.negotiated_draft = 18
        self._profile = profile_for(18)
        self._sid = 3

    async def subscribe(self, **kw):
        self.calls.append(kw)
        if kw.get("on_object") is not None:
            self.handlers[1] = kw["on_object"]
        return type("Ok", (), {"track_alias": 1, "request_id": 1})()

    def register_object_handler(self, alias, cb):
        self.handlers[alias] = cb

    def unregister_object_handler(self, alias):
        self.handlers.pop(alias, None)

    def register_stream_end_handler(self, alias, cb):
        self.stream_end[alias] = cb

    def unregister_stream_end_handler(self, alias):
        self.stream_end.pop(alias, None)

    def is_announced(self, namespace):
        return namespace in self.announced

    def _attach_track(self, track):
        self.attached.append(track.trackname)

    def publish_namespace(self, namespace, parameters=None,
                          wait_response=False):
        self.log.append(("announce", namespace))
        self.params.append(parameters)

        async def reply():
            await asyncio.sleep(0)
            if self.refuse:
                self.refuse -= 1
                raise MOQTRequestError(error_code=0x1, reason="refused")
            return SimpleNamespace(request_id=len(self.log))
        return reply()

    def publish_namespace_done(self, namespace=None, request_id=None):
        self.log.append(("withdraw", namespace))

    def _send_reply(self, request_id, msg, fin=False):
        self.log.append((type(msg).__name__, request_id))

    def _unbind_request(self, request_id):
        pass

    def set_stream_priority(self, _sid, _band):
        return True

    async def open_uni_stream(self, initial=b"", priority=None,
                              end_stream=False):
        self._sid += 4
        if initial:
            await self.stream_write_drain(self._sid, initial)
        return self._sid

    def stream_write(self, sid, data, end_stream=False):
        pass

    async def stream_write_drain(self, sid, data, end_stream=False):
        pass

    def stream_reset(self, sid, code, reliable_size=0):
        pass


class _RecordingOut:
    """Stands in for the fan-out delivery produce() writes into."""

    def __init__(self):
        self.written = []

    async def write(self, group_id, object_id, payload, group_start=False,
                    extensions=None):
        self.written.append((group_id, object_id, payload, group_start))


def _pub(name="decisions", **kw):
    return PublishSpec(track=TrackRef("agent", name), **kw)


def _writer(spec=None):
    return build_writer(_StubSession(), spec or _pub())


async def _drain(track, out, expected):
    """Run produce() until it has written `expected` objects."""
    task = asyncio.ensure_future(track.produce(out))
    for _ in range(500):
        if len(out.written) >= expected:
            break
        await asyncio.sleep(0)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


async def _settle(times=20):
    for _ in range(times):
        await asyncio.sleep(0)


async def _subscribed(stub, track, forward=True, request_id=7):
    """Serve the track to one subscriber the way a SUBSCRIBE would."""
    sub = track.subscriptions[0]
    sub.track_alias, sub.subscribe_request_id = 1, request_id
    sub.forward = forward
    await track._start_generating(stub, "SUBSCRIBE")
    return sub


# -- numbering --------------------------------------------------------

async def test_snapshot_starts_a_group_and_write_appends():
    wtr, track = _writer()
    await wtr.snapshot({"state": 1})
    await wtr.write({"delta": 1})
    await wtr.write({"delta": 2})
    out = _RecordingOut()
    await _drain(track, out, 3)
    groups = [(g, o, start) for g, o, _p, start in out.written]
    assert groups == [(0, 0, True), (0, 1, False), (0, 2, False)]


async def test_second_snapshot_starts_a_new_group():
    wtr, track = _writer()
    await wtr.snapshot(b"a")
    await wtr.write(b"b")
    await wtr.snapshot(b"c")
    out = _RecordingOut()
    await _drain(track, out, 3)
    assert [(g, o) for g, o, _p, _s in out.written] == [(0, 0), (0, 1), (1, 0)]
    assert [s for *_x, s in out.written] == [True, False, True]


async def test_write_without_a_snapshot_opens_a_group():
    wtr, track = _writer()
    await wtr.write(b"first")
    out = _RecordingOut()
    await _drain(track, out, 1)
    assert out.written[0][:2] == (0, 0)
    assert out.written[0][3] is True


async def test_end_group_forces_the_next_write_into_a_new_group():
    wtr, track = _writer()
    await wtr.write(b"a")
    wtr.end_group()
    await wtr.write(b"b")
    out = _RecordingOut()
    await _drain(track, out, 2)
    assert [g for g, *_r in out.written] == [0, 1]


async def test_group_size_rotates_automatically():
    wtr, track = _writer(_pub(group_size=2))
    for i in range(5):
        await wtr.write(bytes([i]))
    out = _RecordingOut()
    await _drain(track, out, 5)
    assert [g for g, *_r in out.written] == [0, 0, 1, 1, 2]
    assert [o for _g, o, *_r in out.written] == [0, 1, 0, 1, 0]


def test_group_is_negative_before_anything_is_written():
    wtr, _track = _writer()
    assert wtr.group == -1


# -- queue policy -----------------------------------------------------

async def test_drop_new_refuses_once_full():
    wtr, _track = _writer(_pub(buffer=2, on_full="drop_new"))
    for i in range(5):
        await wtr.write(bytes([i]))
    assert wtr.stats.queued == 2
    assert wtr.stats.dropped == 3


async def test_drop_oldest_keeps_the_newest():
    wtr, track = _writer(_pub(buffer=2, on_full="drop_oldest"))
    for i in range(4):
        await wtr.snapshot(bytes([i]))
    out = _RecordingOut()
    await _drain(track, out, 2)
    assert [p for _g, _o, p, _s in out.written] == [b"\x02", b"\x03"]
    assert wtr.stats.dropped == 2


async def _drop_new_takes_a_start(wtr, track):
    await wtr.snapshot(b"a")            # the queue is full
    await wtr.snapshot(b"b")            # group 1's first object is dropped
    track._queue.get_nowait()           # production takes "a"
    track._queue.task_done()
    await wtr.write(b"c")


async def _drop_oldest_takes_a_start(wtr, track):
    await wtr.snapshot(b"a")
    await wtr.write(b"b")               # the queue is full
    await wtr.snapshot(b"c")            # drops "a", group 0's first


async def _drop_oldest_takes_its_own_start(wtr, track):
    await wtr.write(b"a")
    await wtr.write(b"b")               # the queue is full
    await wtr.write(b"c")               # drops "a", this group's first
    await wtr.write(b"d")


@pytest.mark.parametrize("policy,buffer,scenario,expected", (
    ("drop_new", 1, _drop_new_takes_a_start, [(2, 0, b"c", True)]),
    ("drop_oldest", 2, _drop_oldest_takes_a_start, [(1, 0, b"c", True)]),
    ("drop_oldest", 2, _drop_oldest_takes_its_own_start,
     [(1, 0, b"d", True)]),
), ids=["drop-new", "drop-oldest", "drop-oldest-own-group"])
async def test_a_dropped_group_start_drops_its_group(policy, buffer,
                                                     scenario, expected):
    """No object goes out without its group's first: a delivery would
    put it on the previous group's stream."""
    wtr, track = _writer(_pub(buffer=buffer, on_full=policy))
    await scenario(wtr, track)
    out = _RecordingOut()
    await _drain(track, out, len(expected))
    assert out.written == expected


async def test_error_policy_raises():
    wtr, _track = _writer(_pub(buffer=1, on_full="error"))
    await wtr.write(b"a")
    with pytest.raises(WriteRefused):
        await wtr.write(b"b")


async def test_block_waits_for_room():
    # The default policy: a full ring parks the writer, nothing is lost.
    wtr, track = _writer(_pub(buffer=1, on_full="block"))
    await wtr.write(b"a")
    pending = asyncio.ensure_future(wtr.write(b"b"))
    await asyncio.sleep(0)
    assert not pending.done()
    out = _RecordingOut()
    await _drain(track, out, 2)
    await asyncio.wait_for(pending, 1.0)
    assert [(o, p) for _g, o, p, _s in out.written] == [(0, b"a"), (1, b"b")]
    assert wtr.stats.dropped == 0


async def test_block_is_the_default_policy():
    spec = _pub(buffer=1)
    assert spec.on_full == "block"
    wtr, track = _writer(spec)
    await wtr.write(b"a")
    pending = asyncio.ensure_future(wtr.write(b"b"))
    await asyncio.sleep(0)
    assert not pending.done()
    out = _RecordingOut()
    await _drain(track, out, 2)
    await asyncio.wait_for(pending, 1.0)
    assert wtr.stats.dropped == 0


async def test_flush_returns_once_produce_has_taken_everything():
    wtr, track = _writer()
    await wtr.write(b"a")
    await wtr.write(b"b")
    out = _RecordingOut()
    task = asyncio.ensure_future(track.produce(out))
    await wtr.flush(timeout=1.0)
    assert len(out.written) == 2
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


async def test_stats_track_bytes_and_groups():
    wtr, _track = _writer()
    await wtr.snapshot(b"abc")
    await wtr.write(b"de")
    await wtr.snapshot(b"f")
    assert wtr.stats.queued == 3
    assert wtr.stats.bytes == 6
    assert wtr.stats.groups == 2


# -- payload encoding -------------------------------------------------

@pytest.mark.parametrize("value,expected", (
    (b"raw", b"raw"),
    ("text", b"text"),
    ({"a": 1}, b'{"a":1}'),
    ([1, 2], b"[1,2]"),
))
def test_payload_encoding(value, expected):
    assert _as_bytes(value) == expected


# -- lifecycle --------------------------------------------------------

async def test_writer_is_not_live_until_started():
    wtr, _track = _writer()
    assert wtr.live is False


async def test_write_after_close_is_refused():
    wtr, _track = _writer()
    await wtr.close()
    with pytest.raises(AgentError, match="closed"):
        await wtr.write(b"a")


async def test_close_is_idempotent():
    wtr, _track = _writer()
    await wtr.close()
    await wtr.close()


async def test_flush_times_out_when_nothing_drains():
    wtr, _track = _writer()
    await wtr.write(b"a")
    with pytest.raises(AgentError, match="still"):
        await wtr.flush(timeout=0.05)


async def test_produce_stops_on_the_close_sentinel():
    wtr, track = _writer()
    await wtr.write(b"a")
    await wtr.close()
    out = _RecordingOut()
    await asyncio.wait_for(track.produce(out), 1.0)
    assert len(out.written) == 1


# -- mapping and priority --------------------------------------------

@pytest.mark.parametrize("mapping,expected", (
    ("per_group", StreamMapping.PER_GROUP),
    ("per_object", StreamMapping.PER_OBJECT),
    ("datagram", StreamMapping.DATAGRAM),
))
def test_mapping_reaches_the_track(mapping, expected):
    _wtr, track = _writer(_pub(mapping=mapping))
    assert track.mapping is expected


def test_publisher_priority_reaches_the_track():
    _wtr, track = _writer(_pub(priority=Priority(publisher=0)))
    assert track.priority == 0


def test_default_priority_when_unset():
    _wtr, track = _writer()
    assert track.priority == 128


def test_writer_requires_a_track_name():
    with pytest.raises(AgentError, match="track.name is required"):
        build_writer(_StubSession(), PublishSpec(track=TrackRef("agent")))


def test_writers_by_priority_orders_most_urgent_first():
    urgent, _t1 = _writer(_pub("decisions", priority=Priority(publisher=0)))
    bulk, _t2 = _writer(_pub("reasoning", priority=Priority(publisher=200)))
    normal, _t3 = _writer(_pub("tools"))
    assert writers_by_priority([bulk, normal, urgent]) == [
        ("agent/decisions", 0), ("agent/tools", 128), ("agent/reasoning", 200)]


# -- session integration ---------------------------------------------

async def test_session_registers_writers():
    agent = AgentSession(_StubSession())
    wtr = agent.writer(_pub("decisions"))
    assert agent.writers == {"agent/decisions": wtr}


async def test_duplicate_writer_rejected():
    agent = AgentSession(_StubSession())
    agent.writer(_pub("decisions"))
    with pytest.raises(AgentError, match="already publishing"):
        agent.writer(_pub("decisions"))


async def test_priority_plan_spans_readers_and_writers():
    """The whole point of connection scope: one relative ordering."""
    agent = AgentSession(_StubSession())
    agent.writer(_pub("decisions", priority=Priority(publisher=0)))
    agent.writer(_pub("reasoning", priority=Priority(publisher=200)))
    await agent.reader(SubscribeSpec(track=TrackRef("world", "events"),
                                     priority=Priority(subscriber=8)))
    plan = agent.priority_plan()
    assert plan["enforced"] is False
    by_track = {t["track"]: t for t in plan["tracks"]}
    assert by_track["agent/decisions"]["publisher"] == 0
    assert by_track["agent/reasoning"]["publisher"] == 200
    assert by_track["world/events"]["subscriber"] == 8


async def test_closing_the_session_closes_writers():
    agent = AgentSession(_StubSession())
    wtr = agent.writer(_pub("decisions"))
    await agent.close()
    assert agent.writers == {}
    with pytest.raises(AgentError, match="closed"):
        await wtr.write(b"a")


# -- transport scheduling --------------------------------------------

@pytest.mark.parametrize("moqt,expected", (
    (0, 10),        # below the floor: collapses onto it
    (8, 10),        # would land in the control band
    (10, 10),
    (12, 12),
    (128, 128),
    (254, 254),
    (255, 254),     # low bit is the discipline selector, not resolution
))
def test_to_stream_priority_bands(moqt, expected):
    from aiomoqt.types import to_stream_priority
    assert to_stream_priority(moqt) == expected


def test_declared_data_never_reaches_the_control_band():
    """The load-bearing property. Scheduling is strict, so a greedy track
    in a band at or below control would starve the session's own control
    stream — an app writing Priority(publisher=0) would wedge itself."""
    from aiomoqt.types import (
        to_stream_priority, STREAM_BAND_CONTROL, STREAM_BAND_DATA_FLOOR)
    for p in range(256):
        for d in ("round_robin", "fifo"):
            assert to_stream_priority(p, discipline=d) > STREAM_BAND_CONTROL
            assert to_stream_priority(p, discipline=d) >= STREAM_BAND_DATA_FLOOR


def test_mapping_is_monotonic_and_uniform_in_discipline():
    """Order is preserved and every band shares one discipline.

    Inheriting the low bit would make adjacent MoQT priorities differ in
    kind — one band sharing fairly, the next handing everything to its
    lowest stream id.
    """
    from aiomoqt.types import to_stream_priority
    for discipline, bit in (("round_robin", 0), ("fifo", 1)):
        mapped = [to_stream_priority(p, discipline=discipline)
                  for p in range(256)]
        assert mapped == sorted(mapped)
        assert {m & 1 for m in mapped} == {bit}
        assert all(0 <= m <= 255 for m in mapped)


def test_unknown_discipline_rejected():
    from aiomoqt.types import to_stream_priority
    with pytest.raises(ValueError):
        to_stream_priority(0, discipline="lifo")


@pytest.mark.parametrize("bad", (-1, 256))
def test_out_of_range_moqt_priority_rejected(bad):
    from aiomoqt.types import to_stream_priority
    with pytest.raises(ValueError):
        to_stream_priority(bad)


def test_declared_priority_reaches_the_track_as_a_transport_byte():
    _wtr, track = _writer(_pub(priority=Priority(publisher=9)))
    assert track.stream_priority == 10       # clamped to the data floor
    assert track.priority == 9               # the MoQT wire value is untouched


def test_undeclared_priority_leaves_the_transport_default():
    """Opt-in: no declaration, no scheduling call, no behaviour change."""
    _wtr, track = _writer()
    assert track.stream_priority is None


def test_session_scheduling_selects_the_discipline():
    """round_robin shares a band fairly; fifo hands it to one stream."""
    fifo = AgentSession(_StubSession(), scheduling="fifo")
    rr = AgentSession(_StubSession(), scheduling="round_robin")
    p = _pub(priority=Priority(publisher=128))
    assert rr.writer(p)._track.stream_priority == 128
    assert fifo.writer(p)._track.stream_priority == 129
    assert fifo.priority_plan()["scheduling"] == "fifo"


def test_bad_session_scheduling_rejected():
    with pytest.raises(AgentError, match="scheduling must be"):
        AgentSession(_StubSession(), scheduling="sideways")


def test_enforced_is_false_without_a_transport_priority_api():
    """Never claim a relationship is applied when it is not."""
    agent = AgentSession(_StubSession())
    assert agent.scheduling_enforced is False
    assert agent.priority_plan()["enforced"] is False


# -- announcement -----------------------------------------------------

async def test_writers_share_one_announcement():
    stub = _StubSession()
    agent = AgentSession(stub)
    a, b = agent.writer(_pub("a")), agent.writer(_pub("b"))
    await asyncio.gather(a.start(), b.start())
    assert stub.log == [("announce", "agent")]
    assert sorted(stub.attached) == ["a", "b"]
    assert a.live and b.live


async def test_a_namespace_the_app_announced_is_not_sent_again():
    stub = _StubSession(announced={"agent"})
    agent = AgentSession(stub)
    wtr = agent.writer(_pub())
    await wtr.start()
    assert wtr.live and stub.attached == ["decisions"]
    await agent.close()
    assert stub.log == []


async def test_a_refused_announcement_raises_and_start_retries():
    stub = _StubSession(refuse=1)
    agent = AgentSession(stub)
    wtr = agent.writer(_pub())
    with pytest.raises(AgentError, match="announce agent failed") as err:
        await wtr.start()
    assert (err.value.code, err.value.reason) == (0x1, "refused")
    assert not wtr.live
    await wtr.start()
    assert wtr.live
    assert stub.log == [("announce", "agent"), ("announce", "agent")]


async def test_a_writer_without_a_session_announces_with_no_token():
    stub = _StubSession()
    wtr, _track = build_writer(stub, _pub())
    await wtr.start()
    assert stub.log == [("announce", "agent")]
    assert stub.params == [{}]
    assert stub.attached == ["decisions"]


async def test_close_withdraws_after_publish_done():
    """At d16 an aiomoqt peer ends the session on
    PUBLISH_NAMESPACE_DONE, so the subscriptions end first."""
    stub = _StubSession()
    agent = AgentSession(stub)
    wtr = agent.writer(_pub())
    await wtr.start()
    await _subscribed(stub, wtr._track)
    await wtr.write(b"a")
    await agent.close()
    assert stub.log == [("announce", "agent"), ("SubscribeDone", 7),
                        ("withdraw", "agent")]


# -- what was sent ------------------------------------------------------

async def test_sent_stays_zero_while_paused():
    """Forward State 0: production takes every object, but no peer is
    sent one."""
    stub = _StubSession()
    wtr, track = build_writer(stub, _pub())
    sub = await _subscribed(stub, track, forward=False)
    for i in range(5):
        await wtr.write(bytes([i]))
    await wtr.flush(timeout=1.0)
    await _settle()
    assert (wtr.stats.queued, wtr.stats.sent) == (5, 0)
    sub.forward = True
    wtr.end_group()                     # a resumed peer rejoins at a group
    await wtr.write(b"go")
    await wtr.flush(timeout=1.0)
    await _settle()
    assert (wtr.stats.queued, wtr.stats.sent) == (6, 1)
    await wtr.close(timeout=1.0)


# -- flush, close, ordering ------------------------------------------

async def test_flush_without_a_timeout_uses_the_default():
    wtr, track = _writer()
    await wtr.write(b"a")
    out = _RecordingOut()
    task = asyncio.ensure_future(track.produce(out))
    await wtr.flush()
    assert len(out.written) == 1
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def test_close_returns_with_a_full_queue():
    wtr, track = _writer(_pub(buffer=1))
    await wtr.write(b"a")
    await asyncio.wait_for(wtr.close(), 1.0)
    out = _RecordingOut()
    await asyncio.wait_for(track.produce(out), 1.0)
    assert [(g, o, p) for g, o, p, _s in out.written] == [(0, 0, b"a")]


async def test_a_write_waiting_for_room_is_refused_at_close():
    wtr, _track = _writer(_pub(buffer=1))
    await wtr.write(b"a")
    pending = asyncio.ensure_future(wtr.write(b"b"))
    await asyncio.sleep(0)
    await asyncio.wait_for(wtr.close(), 1.0)
    with pytest.raises(AgentError, match="closed"):
        await asyncio.wait_for(pending, 1.0)
    assert wtr.stats.queued == 1


async def test_concurrent_writes_queue_in_number_order():
    """A write waiting for room keeps its place: a snapshot issued while
    it waits queues after it."""
    wtr, track = _writer(_pub(buffer=1))
    out = _RecordingOut()
    await wtr.write(b"a")
    blocked = asyncio.ensure_future(wtr.write(b"b"))
    await asyncio.sleep(0)
    track._queue.get_nowait()           # production takes "a"
    track._queue.task_done()
    producer = asyncio.ensure_future(track.produce(out))
    await wtr.snapshot(b"c")
    await blocked
    await wtr.flush(timeout=1.0)
    producer.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await producer
    assert [(g, o, p) for g, o, p, _s in out.written] == [
        (0, 1, b"b"), (1, 0, b"c")]


async def test_session_refuses_work_once_close_begins():
    stub = _StubSession()
    agent = AgentSession(stub)
    wtr = agent.writer(_pub(buffer=1))
    await wtr.write(b"a")
    closing = asyncio.ensure_future(agent.close())
    await asyncio.sleep(0)
    with pytest.raises(AgentError, match="closed"):
        await agent.reader(SubscribeSpec(track=TrackRef("world", "events")))
    await asyncio.wait_for(closing, 1.0)
    assert stub.calls == []


# -- inputs the runtime would otherwise ignore ------------------------

@pytest.mark.parametrize("spec", (
    PublishSpec(track=TrackRef("agent", "d", relay="moqt://r.example:4433")),
    _pub(priority=Priority(delivery_timeout_ms=100)),
    _pub(priority=Priority(subscriber=3)),
    _pub(priority=Priority(group_order="descending")),
), ids=["relay", "delivery-timeout", "subscriber-priority", "group-order"])
def test_writer_refuses_what_it_would_ignore(spec):
    agent = AgentSession(_StubSession())
    with pytest.raises(Unsupported, match="not implemented"):
        agent.writer(spec)
    with pytest.raises(Unsupported):
        build_writer(_StubSession(), spec)
    assert agent.writers == {}
