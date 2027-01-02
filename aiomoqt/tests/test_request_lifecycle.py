"""Request/response lifecycle coverage.

Exercises request-id allocation, the `_resolve_request` classification
(the fire-and-forget / duplicate / genuinely-unsolicited distinction),
`_await_response` success / error / timeout / race, and the
`publish` / `publish_namespace` send paths across `wait_response=True`
(blocking) vs the fire-and-forget default.

Regression coverage for the "unsolicited response for request_id=N:
RequestOk" warning: a fire-and-forget publish's correct, single ack from a
protocol-compliant peer (e.g. moxx) must be recognized as expected traffic
(DEBUG), never warned as unsolicited. Also fixes/guards the latent race
where a fast `publish(wait_response=True)` ack could be dropped because the
future was not pre-registered before the send.
"""
import asyncio
import logging
from collections import deque

import pytest

from types import SimpleNamespace

from aiopquic.quic.events import StreamReset

from aiomoqt.protocol import _MOQTSessionMixin
from aiomoqt.messages.request import RequestOk, RequestError
from aiomoqt.messages.subscribe import SubscribeOk
from aiomoqt.types import GroupOrder, MOQTRequestError
from aiomoqt.context import profile_for
from aiomoqt.utils.buffer import Buffer

_PLOG = ("aiomoqt.protocol", "aiomoqt.control")


def _session(is_client=True):
    """Minimal session instance for exercising the request/response
    lifecycle in isolation. Bypasses __init__ (no QUIC/transport); sets
    only the attributes the tested methods touch and stubs _send_request
    to record (request_id, msg) rather than hit the wire."""
    s = object.__new__(_MOQTSessionMixin)
    s._tx_updates = {}
    s._peer_requests = {}
    s._close_err = None
    s._fetch_done_futures = {}
    s._next_request_id = 0 if is_client else 1
    s._sent_requests = deque(maxlen=1024)
    s._track_status_requests = set()
    s._announced = {}
    s._discovery_subs = {}
    s._pending_requests = {}
    s._next_track_alias = 0
    s._track_aliases = {}
    s._published_aliases = {}
    s._published_tracks = {}
    s._requests = {}
    s._subscribe_tracks_params = {}
    s._loop = asyncio.get_running_loop()
    s._sent = []
    s._send_request = lambda rid, msg: s._sent.append((rid, msg))
    return s


async def test_request_stream_termination_cancels_the_request():
    # §3.3.2: resetting/stopping a request's bidi stream cancels the
    # request — state torn down, owner notified, awaiter unblocked.
    s = _session()
    s._bidi_streams = {7: 9}
    s._bidi_stream_requests = {9: 7}
    s._cancelled_request_streams = set()
    s._tx_updates = {}
    s._subscriptions = {7: ["sub"]}
    s._request_cancel_handlers = {}
    s._publish_done_handlers = {}
    fired = []
    s.register_request_cancel_handler(7, lambda rid: fired.append(rid))
    fut = s._loop.create_future()
    s._pending_requests[7] = fut
    s._on_request_stream_terminated(9)
    assert 9 not in s._bidi_stream_requests
    await asyncio.sleep(0)
    assert fired == [7]
    assert 7 not in s._bidi_streams
    assert 7 not in s._subscriptions
    with pytest.raises(MOQTRequestError):
        await fut


def _stopped_session():
    """A d18 request (id 7, stream 9) whose stream the peer has just
    STOP_SENDINGed, with an awaiter and a PUBLISH_DONE handler."""
    s = _session()
    s._bidi_streams = {7: 9}
    s._bidi_stream_requests = {9: 7}
    s._cancelled_request_streams = set()
    s._subscriptions = {7: ["sub"]}
    s._request_cancel_handlers = {}
    s._publish_done_handlers = {}
    s.cancelled = []
    s.register_request_cancel_handler(7, s.cancelled.append)
    s.done = []
    s.register_publish_done_handler(7, s.done.append)
    s._sent_requests.append(7)
    s.fut = s._loop.create_future()
    s._pending_requests[7] = s.fut
    s._on_request_stream_terminated(9, stop_sending_code=0)
    return s


async def test_stop_sending_does_not_swallow_the_reply():
    # A peer may STOP_SENDING the request stream and then answer on its
    # own half: the REQUEST_ERROR it sends still answers the request.
    s = _stopped_session()
    assert s.cancelled == [7]
    assert not s.fut.done()
    s._resolve_request(7, RequestError(request_id=7, error_code=0x2,
                                       retry_interval=0, reason="timeout"))
    assert s.fut.result().error_code == 0x2


async def test_stop_sending_keeps_the_publish_done_handler():
    s = _stopped_session()
    assert 7 in s._publish_done_handlers
    assert s._bidi_stream_requests == {9: 7}


async def test_peer_half_ending_after_stop_sending_settles_the_request():
    s = _stopped_session()
    s._on_request_stream_terminated(9)
    await asyncio.sleep(0)
    assert 7 not in s._publish_done_handlers
    assert 7 not in s._subscriptions
    with pytest.raises(MOQTRequestError):
        await s.fut


async def test_reply_parsed_before_the_reset_wins():
    # The reply's handler runs before the deferred settle.
    s = _stopped_session()
    s._on_request_stream_terminated(9)
    s._resolve_request(7, RequestError(request_id=7, error_code=0x2,
                                       retry_interval=0, reason="timeout"))
    await asyncio.sleep(0)
    assert s.fut.result().error_code == 0x2


def _stopped_unbound_session():
    """Peer request stream 5 STOP_SENDINGed before any opener on it."""
    s = _session(is_client=False)
    s._stopped_unbound = {5}
    s._bidi_streams = {}
    s._bidi_stream_requests = {}
    s._cancelled_request_streams = set()
    s._control_chains = {}
    s._data_streams = {}
    s._uni_peek_stash = {}
    s._stream_torn_down = {}
    s._stream_torn_down_evict_after = 30.0
    s._stream_torn_down_last_sweep = 0.0
    s._d18_control_read_sid = None
    s._profile = profile_for(18)
    return s


@pytest.mark.parametrize("end", ["fin", "reset"])
async def test_stopped_stream_ending_without_an_opener_is_forgotten(end):
    s = _stopped_unbound_session()
    if end == "fin":
        s._on_control_data(5, b"", True, is_request_bidi=True)
    else:
        s._quic_event(StreamReset(stream_id=5, error_code=0))
    assert not s._stopped_unbound


@pytest.fixture
def plog(caplog):
    """Capture aiomoqt.protocol and aiomoqt.control records despite
    propagate=False."""
    loggers = [logging.getLogger(n) for n in _PLOG]
    prev = [lg.level for lg in loggers]
    for lg in loggers:
        lg.addHandler(caplog.handler)
        lg.setLevel(logging.DEBUG)
    try:
        yield caplog
    finally:
        for lg, level in zip(loggers, prev):
            lg.setLevel(level)
            lg.removeHandler(caplog.handler)


def _levels(caplog, needle):
    return [r.levelno for r in caplog.records if needle in r.getMessage()]


# --- _allocate_request_id -------------------------------------------------

async def test_allocate_client_even_and_recorded():
    s = _session(is_client=True)
    ids = [s._allocate_request_id() for _ in range(3)]
    assert ids == [0, 2, 4]                       # client: even, +2
    assert list(s._sent_requests) == [0, 2, 4]    # each recorded as issued


async def test_allocate_server_odd():
    s = _session(is_client=False)
    assert [s._allocate_request_id() for _ in range(2)] == [1, 3]


# --- _resolve_request classification (the fix) ----------------------------

async def test_resolve_live_future_no_warning(plog):
    s = _session()
    rid = s._allocate_request_id()
    fut = s._loop.create_future()
    s._pending_requests[rid] = fut
    ok = RequestOk(request_id=rid)
    s._resolve_request(rid, ok)
    assert fut.done() and fut.result() is ok
    assert not any(r.levelno >= logging.WARNING for r in plog.records)


async def test_resolve_fire_and_forget_ack_is_debug_not_warning(plog):
    # THE regression: an ack for an id we issued but chose not to await
    # (fire-and-forget publish). A compliant peer sends exactly one OK.
    s = _session()
    rid = s._allocate_request_id()               # issued, no future
    s._resolve_request(rid, RequestOk(request_id=rid))
    assert logging.WARNING not in _levels(plog, f"request_id={rid}")
    assert logging.DEBUG in _levels(plog, f"request_id={rid}")


async def test_resolve_never_issued_id_warns(plog):
    s = _session()
    s._resolve_request(777, RequestOk(request_id=777))   # never allocated
    assert logging.WARNING in _levels(plog, "request_id=777")


async def test_resolve_duplicate_after_resolution_is_debug(plog):
    s = _session()
    rid = s._allocate_request_id()
    s._pending_requests[rid] = s._loop.create_future()
    s._resolve_request(rid, RequestOk(request_id=rid))   # first: resolves
    s._pending_requests.pop(rid, None)                   # awaiter pops
    plog.clear()
    s._resolve_request(rid, RequestOk(request_id=rid))   # duplicate/late
    assert logging.WARNING not in _levels(plog, f"request_id={rid}")
    assert logging.DEBUG in _levels(plog, f"request_id={rid}")


# --- _await_response: success / error / timeout / race --------------------

async def test_await_success_returns_ok():
    s = _session()
    rid = s._allocate_request_id()
    s._pending_requests[rid] = s._loop.create_future()
    ok = RequestOk(request_id=rid)
    s._loop.call_soon(s._resolve_request, rid, ok)
    resp = await s._await_response(rid, timeout=1.0)
    assert resp is ok
    assert rid not in s._pending_requests            # popped in finally


async def test_await_error_response_raises():
    s = _session()
    rid = s._allocate_request_id()
    s._pending_requests[rid] = s._loop.create_future()
    err = RequestError(request_id=rid, error_code=5,
                       reason="nope", retry_interval=0)
    s._loop.call_soon(s._resolve_request, rid, err)
    with pytest.raises(MOQTRequestError):
        await s._await_response(rid, timeout=1.0)
    assert rid not in s._pending_requests


async def test_await_timeout_raises():
    s = _session()
    rid = s._allocate_request_id()               # nothing ever resolves it
    with pytest.raises(MOQTRequestError):
        await s._await_response(rid, timeout=0.05)


async def test_await_resolved_before_await_no_race(plog):
    # Ack arrives BEFORE the caller awaits: the pre-registered future must
    # already hold the result (else it would time out).
    s = _session()
    rid = s._allocate_request_id()
    s._pending_requests[rid] = s._loop.create_future()
    ok = RequestOk(request_id=rid)
    s._resolve_request(rid, ok)                  # resolve synchronously
    resp = await s._await_response(rid, timeout=1.0)
    assert resp is ok
    assert logging.WARNING not in _levels(plog, f"request_id={rid}")


# --- publish_namespace / publish: wait_response vs fire-and-forget --------

async def test_publish_namespace_fire_and_forget_no_future(plog):
    s = _session()
    msg = s.publish_namespace("live/x")          # default wait_response=False
    assert type(msg).__name__ == "PublishNamespace"
    rid = msg.request_id
    assert rid not in s._pending_requests        # no future registered
    assert (rid, msg) in s._sent                 # but actually sent
    s._resolve_request(rid, RequestOk(request_id=rid))   # peer's correct ack
    assert logging.WARNING not in _levels(plog, f"request_id={rid}")


async def test_publish_namespace_wait_response_preregisters():
    s = _session()
    coro = s.publish_namespace("live/x", wait_response=True)
    rid = s._sent_requests[-1]
    assert rid in s._pending_requests            # future pre-registered
    coro.close()                                 # don't actually await


async def test_publish_fire_and_forget_ack_not_warned(plog):
    s = _session()
    msg = s.publish("live/x", "track")           # default fire-and-forget
    rid = msg.request_id
    assert rid not in s._pending_requests
    s._resolve_request(rid, RequestOk(request_id=rid))
    assert logging.WARNING not in _levels(plog, f"request_id={rid}")


async def test_publish_wait_response_preregisters_before_send():
    # The fix: publish now pre-registers the future when wait_response=True
    # (it previously did not — a latent loopback race).
    s = _session()
    coro = s.publish("live/x", "track", wait_response=True)
    rid = s._sent_requests[-1]
    assert rid in s._pending_requests
    coro.close()


async def test_publish_wait_response_resolves_even_if_ack_first():
    # Race: the ack resolves the request before the caller awaits the
    # returned coroutine — pre-registration makes this safe.
    s = _session()
    coro = s.publish("live/x", "track", wait_response=True)
    rid = s._sent_requests[-1]
    s._resolve_request(rid, RequestOk(request_id=rid))   # ack before await
    resp = await coro
    assert resp.request_id == rid


# --- per-draft correlation: where the Request ID lives + how it correlates
# The resolution flow must bridge a real wire difference: d16 carry the
# Request ID in-band in the reply; d18 omits it and correlates the reply to
# its request by the request *stream* it arrives on.

def _drive_session(draft):
    s = _session()
    s.negotiated_draft = draft
    s._profile = profile_for(draft)
    s._control_msg_overrides = {}
    s._tasks = set()
    s._tx_updates = {}
    return s


@pytest.mark.parametrize("draft", [16, 18])
def test_request_ok_request_id_on_wire_per_draft(draft):
    prof = profile_for(draft)
    wire = bytes(RequestOk(request_id=7, parameters={}).serialize(prof=prof).data)
    payload = wire[3:]  # skip type(1B varint) + length(2B) header
    got = RequestOk.deserialize(Buffer(data=payload), prof=prof,
                                buf_end=len(payload))
    if prof.reply_has_request_id:      # d16 — in-band
        assert got.request_id == 7
    else:                              # d18 — omitted, stream-correlated
        assert got.request_id is None


@pytest.mark.parametrize("draft", [16, 18])
async def test_response_resolves_correct_future_per_draft(draft):
    # End-to-end through the real dispatch path: a peer OK resolves the
    # matching pending future via the in-band id (d16) or the
    # stream-injected id (d18).
    s = _drive_session(draft)
    rid = s._allocate_request_id()
    fut = s._loop.create_future()
    s._pending_requests[rid] = fut
    ok = RequestOk(request_id=rid, parameters={})
    wire = bytes(ok.serialize(prof=s._profile).data)
    stream_rid = None if s._profile.reply_has_request_id else rid
    s._moqt_handle_control_message(Buffer(data=wire), request_id=stream_rid)
    await asyncio.sleep(0)  # let the scheduled handler task run
    assert fut.done() and fut.result().request_id == rid


async def test_d18_reply_without_stream_binding_cannot_correlate(plog):
    # d18 correlation depends entirely on the stream→id binding. With no
    # binding (request_id=None), the reply carries no id and cannot resolve
    # any request — documents the d18 contract.
    s = _drive_session(18)
    rid = s._allocate_request_id()
    fut = s._loop.create_future()
    s._pending_requests[rid] = fut
    wire = bytes(RequestOk(request_id=rid, parameters={}).serialize(
        prof=s._profile).data)
    s._moqt_handle_control_message(Buffer(data=wire), request_id=None)
    await asyncio.sleep(0)
    assert not fut.done()   # unresolved — correlation impossible


async def test_close_fails_every_awaited_request_and_fetch():
    s = _session()
    req = s._loop.create_future()
    fetch = s._loop.create_future()
    s._pending_requests[2] = req
    s._fetch_done_futures[4] = fetch
    s._fail_pending("peer went away")
    err = req.exception()
    assert isinstance(err, MOQTRequestError) and err.response is None
    assert "session closed: peer went away" in err.reason
    assert fetch.result() is False


async def test_awaiting_after_close_fails_at_once():
    # subscribe() registers its future before sending; a closed session
    # must not leave it to the timeout.
    s = _session()
    s._pending_requests[2] = s._loop.create_future()
    s._close_err = (3, "gone")
    t0 = asyncio.get_running_loop().time()
    with pytest.raises(MOQTRequestError, match="session closed: PROTOCOL_VIOLATION: gone"):
        await s._await_response(2, timeout=5.0)
    assert asyncio.get_running_loop().time() - t0 < 1.0
    assert 2 not in s._pending_requests


# -- per-request routes: what a request registers before it is sent ----

def _routed_session(draft):
    """_drive_session plus the state a SUBSCRIBE_OK or an error reply
    touches."""
    s = _drive_session(draft)
    s._session = SimpleNamespace(libquicr_compat=False)
    s._pending_object_handlers = {}
    s._pending_reply_hooks = {}
    s._publish_done_handlers = {}
    s._fetch_object_handlers = {}
    s._object_handlers = {}
    s._reset_early_objects()
    s._subscriptions = {}
    s._unbound_aliases = {}
    s._unbound_escalated = set()
    s._track_default_priority = {}
    s.on_object_received = None
    return s


def _reply(s, msg, rid):
    """Parse a reply to request `rid` the way the draft carries it."""
    wire = bytes(msg.serialize(prof=s._profile).data)
    stream_rid = None if s._profile.reply_has_request_id else rid
    s._moqt_handle_control_message(Buffer(data=wire), request_id=stream_rid)


@pytest.mark.parametrize("draft", [16, 18])
async def test_subscribe_ok_binds_the_object_handler_as_it_is_parsed(draft):
    # Objects drained in SUBSCRIBE_OK's batch run before its handler task:
    # the alias must route to the subscriber's handler at parse time.
    s = _routed_session(draft)

    def on_object(*_):
        pass

    s._pending_object_handlers[4] = on_object
    _reply(s, SubscribeOk(request_id=4, track_alias=300, expires=0,
                          group_order=GroupOrder.ASCENDING,
                          content_exists=0, parameters={}), 4)
    assert s._object_cb(300) is on_object
    assert s._pending_object_handlers == {}
    await asyncio.sleep(0)


@pytest.mark.parametrize("draft", [16, 18])
async def test_a_refused_request_drops_what_it_registered(draft):
    s = _routed_session(draft)
    for table in (s._pending_object_handlers, s._publish_done_handlers,
                  s._fetch_object_handlers):
        table[4] = print
    s._announced[4] = (b"agent",)
    err = RequestError(request_id=4, error_code=0x4, retry_interval=0,
                       reason="no")
    _reply(s, err, 4)
    assert s._pending_object_handlers == {}
    assert s._publish_done_handlers == s._fetch_object_handlers == {}
    assert not s.is_announced("agent")
    await asyncio.sleep(0)


async def test_an_abandoned_subscribe_drops_its_handlers():
    s = _routed_session(18)
    pending = s.subscribe("ns", "t", on_object=print, on_done=print,
                          wait_response=True)
    assert list(s._pending_object_handlers) == [0]
    assert list(s._publish_done_handlers) == [0]
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(pending, 0.05)
    assert s._pending_object_handlers == s._publish_done_handlers == {}
