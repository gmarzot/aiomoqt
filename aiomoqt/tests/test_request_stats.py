"""RequestStats: each session's requests by kind and direction, and the
`requests` metric sets made from them."""
import asyncio
import contextlib
import random
import time
from types import SimpleNamespace

import pytest

import aiomoqt.request_stats as request_stats
from aiomoqt.client import MOQTClient
from aiomoqt.media.analytics import request_sets
from aiomoqt.messages import (
    Fetch, FetchOk, Publish, PublishNamespace, PublishNamespaceCancel,
    PublishNamespaceDone, PublishOk, RequestError, RequestOk, RequestUpdate,
    Subscribe, SubscribeDone, SubscribeNamespace, SubscribeOk,
    SubscribeTracks, TrackStatus,
)
from aiomoqt.request_stats import RESPONSE_TIME_BOUNDS, RequestStats
from aiomoqt.server import MOQTServer
from aiomoqt.types import MOQTMessageType, MOQTRequestError, RequestErrorCode

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._procs import free_udp_port

_COUNTERS = ("count", "succeeded", "failed", "cancelled", "active")


def _sub(rid, ns=(b"a",), name=b"t"):
    return Subscribe(request_id=rid, track_namespace=ns, track_name=name)


def _error(rid, code=RequestErrorCode.DOES_NOT_EXIST):
    return RequestError(request_id=rid, error_code=int(code), reason="x")


def _tally(stats, kind, direction):
    return stats.tallies[(kind, direction == "incoming")]


def _counts(stats, kind, direction):
    t = _tally(stats, kind, direction)
    return tuple(getattr(t, k) for k in _COUNTERS)


def _consistent(stats):
    for t in stats.tallies.values():
        assert t.count == t.succeeded + t.failed + t.cancelled + t.active
        assert t.active >= 0
        h = t.response_time()
        assert len(h["counts"]) == len(h["bounds"]) + 1
        assert h["bounds"] == list(RESPONSE_TIME_BOUNDS)
        assert sum(h["counts"]) == h["count"]


@pytest.fixture
def clock(monkeypatch):
    """request_stats' monotonic clock, set by hand."""
    now = [100.0]
    monkeypatch.setattr(request_stats.time, "monotonic", lambda: now[0])
    return now


# -- the counts ----------------------------------------------------------

def test_answers_in_both_directions(clock):
    s = RequestStats(is_client=True)
    s.sent(_sub(0))
    s.sent(_sub(2))
    s.received(_sub(1))
    s.received(Publish(request_id=3))
    assert _counts(s, "subscribe", "outgoing") == (2, 0, 0, 0, 2)
    clock[0] += 0.02
    s.received(SubscribeOk(request_id=0))
    s.received(_error(2))
    s.sent(SubscribeOk(request_id=1))
    s.sent(_error(3, RequestErrorCode.UNAUTHORIZED))
    assert _counts(s, "subscribe", "outgoing") == (2, 1, 1, 0, 0)
    assert _counts(s, "subscribe", "incoming") == (1, 1, 0, 0, 0)
    assert _counts(s, "publish", "incoming") == (1, 0, 1, 0, 0)
    assert _tally(s, "subscribe", "outgoing").error_codes == {
        int(RequestErrorCode.DOES_NOT_EXIST): 1}
    assert _tally(s, "publish", "incoming").error_codes == {
        int(RequestErrorCode.UNAUTHORIZED): 1}
    h = _tally(s, "subscribe", "outgoing").response_time()
    assert (h["count"], h["sum"], h["min"], h["max"]) == (2, 0.04, 0.02, 0.02)
    _consistent(s)


@pytest.mark.parametrize("opener,ok,kind", [
    (_sub(0), SubscribeOk(request_id=0), "subscribe"),
    (Fetch(fetch_type=1, request_id=0), FetchOk(request_id=0), "fetch"),
    (Publish(request_id=0), PublishOk(request_id=0), "publish"),
    (Publish(request_id=0), RequestOk(request_id=0), "publish"),
    (PublishNamespace(request_id=0), RequestOk(request_id=0),
     "publish-namespace"),
    (SubscribeNamespace(request_id=0), RequestOk(request_id=0),
     "subscribe-namespace"),
    (TrackStatus(request_id=0), RequestOk(request_id=0), "track-status"),
    (SubscribeTracks(request_id=0), RequestOk(request_id=0),
     "subscribe-tracks"),
])
def test_each_kind(opener, ok, kind):
    s = RequestStats(is_client=True)
    s.sent(opener)
    s.received(ok)
    assert list(s.tallies) == [(kind, False)]
    assert _counts(s, kind, "outgoing") == (1, 1, 0, 0, 0)


def test_withdrawn_by_either_end():
    """Cancelled when the request's sender withdraws it; failed, with no
    error code, when its receiver drops it unanswered."""
    s = RequestStats(is_client=True)
    s.sent(_sub(0))
    s.withdrew(0)                       # we withdrew ours
    s.received(_sub(1))
    s.cancelled(1)                      # the peer withdrew its own
    s.sent(Fetch(fetch_type=1, request_id=2))
    s.cancelled(2)                      # the peer dropped ours
    s.received(TrackStatus(request_id=3))
    s.withdrew(3)                       # we dropped the peer's
    assert _counts(s, "subscribe", "outgoing") == (1, 0, 0, 1, 0)
    assert _counts(s, "subscribe", "incoming") == (1, 0, 0, 1, 0)
    assert _counts(s, "fetch", "outgoing") == (1, 0, 1, 0, 0)
    assert _counts(s, "track-status", "incoming") == (1, 0, 1, 0, 0)
    for t in s.tallies.values():
        assert t.error_codes == {} and t.times == 0
    # Once ended, nothing more counts for it.
    s.received(SubscribeOk(request_id=0))
    s.cancelled(0)
    assert _counts(s, "subscribe", "outgoing") == (1, 0, 0, 1, 0)
    _consistent(s)


def test_ended_by_message_before_an_answer():
    """PUBLISH_DONE and the namespace withdrawals: by the request's sender
    cancelled, by its receiver failed."""
    s = RequestStats(is_client=False)
    s.sent(Publish(request_id=1))
    s.sent(SubscribeDone(request_id=1))         # we end our PUBLISH
    s.received(_sub(0))
    s.sent(SubscribeDone(request_id=0))         # we end their SUBSCRIBE
    s.received(PublishNamespace(request_id=2))
    s.received(PublishNamespaceDone(request_id=2))
    s.sent(PublishNamespace(request_id=3))
    s.received(PublishNamespaceCancel(request_id=3, error_code=1))
    assert _counts(s, "publish", "outgoing") == (1, 0, 0, 1, 0)
    assert _counts(s, "subscribe", "incoming") == (1, 0, 1, 0, 0)
    assert _counts(s, "publish-namespace", "incoming") == (1, 0, 0, 1, 0)
    assert _counts(s, "publish-namespace", "outgoing") == (1, 0, 1, 0, 0)
    # After an answer they end nothing.
    s.sent(_sub(5))
    s.received(SubscribeOk(request_id=5))
    s.received(SubscribeDone(request_id=5))
    assert _counts(s, "subscribe", "outgoing") == (1, 1, 0, 0, 0)
    _consistent(s)


def test_replies_to_what_is_not_open_are_ignored():
    """Replies to REQUEST_UPDATE, an error after an OK, a second answer,
    and a reply from the end that made the request."""
    s = RequestStats(is_client=True)
    s.sent(_sub(0))
    s.received(SubscribeOk(request_id=0))
    s.sent(RequestUpdate(request_id=2, existing_request_id=0))
    s.received(RequestOk(request_id=2))
    s.received(_error(2))
    s.received(_error(0))
    s.received(SubscribeOk(request_id=0))
    s.received(_sub(1))
    s.received(SubscribeOk(request_id=1))
    s.received(RequestOk(request_id=99))
    assert list(s.tallies) == [("subscribe", False), ("subscribe", True)]
    assert _counts(s, "subscribe", "outgoing") == (1, 1, 0, 0, 0)
    assert _counts(s, "subscribe", "incoming") == (1, 0, 0, 0, 1)
    _consistent(s)


def test_close_freezes_the_counts():
    s = RequestStats(is_client=True)
    s.sent(_sub(0))
    s.sent(_sub(2))
    s.received(SubscribeOk(request_id=0))
    s.received(Publish(request_id=1))
    s.close()
    s.received(_error(2))
    s.sent(PublishOk(request_id=1))
    s.withdrew(2)
    s.cancelled(1)
    s.sent(_sub(4))
    s.received(_sub(3))
    assert _counts(s, "subscribe", "outgoing") == (2, 1, 0, 0, 1)
    assert _counts(s, "publish", "incoming") == (1, 0, 0, 0, 1)
    assert list(s.tallies) == [("subscribe", False), ("publish", True)]
    _consistent(s)


def test_the_servers_ask_for_a_clients_session_track_is_not_counted():
    """Not the server's SUBSCRIBE to `.session/*`, at either end; a
    client's SUBSCRIBE to the server's is a request like any other."""
    ns = (b".session",)
    server, client = RequestStats(False), RequestStats(True)
    server.sent(_sub(1, ns=ns, name=b"analytics"))
    client.received(_sub(1, ns=ns, name=b"analytics"))
    client.sent(SubscribeOk(request_id=1))
    server.received(SubscribeOk(request_id=1))
    assert server.tallies == {} and client.tallies == {}
    client.sent(_sub(0, ns=ns, name=b"analytics"))
    server.received(_sub(0, ns=ns, name=b"analytics"))
    assert _counts(client, "subscribe", "outgoing") == (1, 0, 0, 0, 1)
    assert _counts(server, "subscribe", "incoming") == (1, 0, 0, 0, 1)
    # Other requests on the namespace count.
    server.sent(Publish(request_id=3, track_namespace=ns))
    assert _counts(server, "publish", "outgoing") == (1, 0, 0, 0, 1)


def test_the_histogram_buckets(clock):
    """The first bucket whose bound is at least the time, and the last for
    a time past every bound."""
    s = RequestStats(is_client=True)
    times = (0.0, 0.01, 0.0100001, 0.3, 5.0, 7.5)
    for i, took in enumerate(times):
        clock[0] = 0.0
        s.sent(_sub(2 * i))
        clock[0] = took
        s.received(SubscribeOk(request_id=2 * i))
    h = _tally(s, "subscribe", "outgoing").response_time()
    assert h["counts"] == [2, 1, 0, 0, 0, 1, 0, 0, 1, 1]
    assert h["count"] == 6 and h["min"] == 0.0 and h["max"] == 7.5
    assert h["sum"] == round(sum(times), 6)
    # No answers yet: the bounds, and no min or max.
    s.sent(_sub(100))
    s.received(_sub(1))
    h = _tally(s, "subscribe", "incoming").response_time()
    assert h == {"count": 0, "sum": 0.0, "bounds": list(RESPONSE_TIME_BOUNDS),
                 "counts": [0] * (len(RESPONSE_TIME_BOUNDS) + 1)}


def test_random_traffic_keeps_the_counts_consistent(clock):
    rng = random.Random(7)
    s = RequestStats(is_client=True)
    coded = {}
    openers = (lambda r: _sub(r), lambda r: Fetch(fetch_type=1, request_id=r),
               lambda r: Publish(request_id=r),
               lambda r: TrackStatus(request_id=r))
    ids = [0, 1]
    for _ in range(2000):
        clock[0] += rng.random() * 0.2
        step = rng.randrange(6)
        if step == 0:
            # Ours even, the peer's odd.
            rx = rng.random() < 0.5
            rid = ids[rx]
            ids[rx] += 2
            (s.received if rx else s.sent)(rng.choice(openers)(rid))
            continue
        rid = rng.randrange(max(ids))
        rx = rid % 2 == 0          # a reply to ours is received
        entry = s._open.get(rid)
        if step == 1:
            (s.received if rx else s.sent)(RequestOk(request_id=rid))
        elif step == 2:
            code = rng.choice((0x2, 0x10, 0x3))
            (s.received if rx else s.sent)(_error(rid, code))
            if entry is not None:
                key = (entry[0].kind, entry[0].incoming)
                coded[key] = coded.get(key, 0) + 1
        elif step == 3:
            s.withdrew(rid)
        elif step == 4:
            s.cancelled(rid)
        else:
            s.received(RequestOk(request_id=rid))
        _consistent(s)
    for key, t in s.tallies.items():
        assert sum(t.error_codes.values()) == coded.get(key, 0)
    assert sum(t.count for t in s.tallies.values()) == (
        ids[0] // 2 + (ids[1] - 1) // 2)


# -- the metric sets -----------------------------------------------------

def test_the_sets(clock):
    s = RequestStats(is_client=True)
    s.sent(_sub(0))
    s.sent(_sub(2))
    s.sent(_sub(4))
    s.sent(_sub(6))
    s.received(PublishNamespace(request_id=1))
    clock[0] += 0.03
    s.received(SubscribeOk(request_id=0))
    s.received(_error(2, RequestErrorCode.UNAUTHORIZED))
    s.received(_error(4, RequestErrorCode.DOES_NOT_EXIST))
    session = SimpleNamespace(request_stats=s)
    sub, ns = request_sets(session, 4, 1234)
    assert sub == {
        "type": "requests", "id": "requests:4:subscribe:outgoing",
        "timestamp": 1234, "kind": "subscribe", "direction": "outgoing",
        "sessionId": "session:4", "count": 4, "succeeded": 1, "failed": 2,
        "cancelled": 0, "active": 1,
        "responseTime": {"count": 3, "sum": 0.09, "min": 0.03, "max": 0.03,
                         "bounds": list(RESPONSE_TIME_BOUNDS),
                         "counts": [0, 0, 3, 0, 0, 0, 0, 0, 0, 0]},
        # Pairs, codes ascending.
        "errorCodes": sorted([[int(RequestErrorCode.UNAUTHORIZED), 1],
                              [int(RequestErrorCode.DOES_NOT_EXIST), 1]])}
    assert ns["id"] == "requests:4:publish-namespace:incoming"
    assert ns["direction"] == "incoming" and "errorCodes" not in ns
    assert (ns["count"], ns["active"]) == (1, 1)
    ended = request_sets(session, 4, 2000, ended=True)
    assert [x["ended"] for x in ended] == [True, True]
    assert all("ended" not in x for x in request_sets(session, 4, 2000))
    # A session without counts has none.
    assert request_sets(SimpleNamespace(), 1, 1) == []
    assert request_sets(SimpleNamespace(request_stats=RequestStats(True)),
                        1, 1) == []


# -- over a session ------------------------------------------------------

_DRAFTS = pytest.mark.parametrize("draft", [16, 18, 22])
_TRANSPORTS = pytest.mark.parametrize("use_quic", [True, False],
                                      ids=["quic", "wt"])


class _Server:
    """Answers SUBSCRIBE `a` and `b`, refuses `missing`, holds `held`;
    takes PUBLISH `p1` and refuses `p2`."""

    def __init__(self):
        self.session = None
        self.held: asyncio.Future = asyncio.get_running_loop().create_future()

    async def on_subscribe(self, session, msg):
        self.session = session
        name = bytes(msg.track_name)
        if name in (b"a", b"b"):
            session.subscribe_ok(msg)
        elif name == b"held":
            self.held.set_result(msg)
        else:
            session.subscribe_error(msg.request_id,
                                    RequestErrorCode.DOES_NOT_EXIST, "none")

    async def on_publish(self, session, msg):
        self.session = session
        if bytes(msg.track_name) == b"p1":
            session.publish_ok(msg, forward=0)
        else:
            session.subscribe_error(msg.request_id,
                                    RequestErrorCode.UNAUTHORIZED, "no")


@contextlib.asynccontextmanager
async def _loopback(draft, use_quic, rx):
    port = free_udp_port()
    server = MOQTServer(host="127.0.0.1", port=port, certificate=CERT,
                        private_key=KEY, path="/", use_quic=use_quic,
                        supported_drafts=draft)
    server.register_handler(MOQTMessageType.SUBSCRIBE, rx.on_subscribe)
    server.register_handler(MOQTMessageType.PUBLISH, rx.on_publish)
    handle = await server.serve()
    client = MOQTClient("127.0.0.1", port, path="/", use_quic=use_quic,
                        verify_tls=False, supported_drafts=draft)
    try:
        async with client.connect() as session:
            await session.client_session_init(timeout=10)
            yield session
    finally:
        handle.close()


async def _until(cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.02)


def _by_kind(session, direction):
    return {(s["kind"], s["direction"]): {
        k: s.get(k) for k in (*_COUNTERS, "errorCodes")}
        for s in request_sets(session, 1, 0) if s["direction"] == direction}


@requires_certs
@_TRANSPORTS
@_DRAFTS
async def test_two_tracks_one_refused_one_withdrawn(draft, use_quic):
    """On one session: two SUBSCRIBEs answered, one refused, one held and
    withdrawn, and two PUBLISHes, one refused. The client's outgoing
    counts are the server's incoming ones."""
    rx = _Server()
    async with _loopback(draft, use_quic, rx) as session:
        for name in ("a", "b"):
            await session.subscribe("ns", name, wait_response=True)
        with pytest.raises(MOQTRequestError) as err:
            await session.subscribe("ns", "missing", wait_response=True)
        assert err.value.error_code == RequestErrorCode.DOES_NOT_EXIST
        sent = session.subscribe("ns", "held")
        await asyncio.wait_for(rx.held, 5)
        session.unsubscribe(sent.request_id)
        await session.publish("ns", "p1", wait_response=True)
        with pytest.raises(MOQTRequestError):
            await session.publish("ns", "p2", wait_response=True)
        server = rx.session

        def withdrawn():
            t = server.request_stats.tallies.get(("subscribe", True))
            return t is not None and t.cancelled == 1
        await _until(withdrawn)
        dne = int(RequestErrorCode.DOES_NOT_EXIST)
        unauthorized = int(RequestErrorCode.UNAUTHORIZED)
        want = {
            "subscribe": {"count": 4, "succeeded": 2, "failed": 1,
                          "cancelled": 1, "active": 0,
                          "errorCodes": [[dne, 1]]},
            "publish": {"count": 2, "succeeded": 1, "failed": 1,
                        "cancelled": 0, "active": 0,
                        "errorCodes": [[unauthorized, 1]]}}
        assert _by_kind(session, "outgoing") == {
            (k, "outgoing"): v for k, v in want.items()}
        assert _by_kind(server, "incoming") == {
            (k, "incoming"): v for k, v in want.items()}
        assert _by_kind(session, "incoming") == {}
        assert _by_kind(server, "outgoing") == {}
        for s in request_sets(session, 1, 0) + request_sets(server, 1, 0):
            h = s["responseTime"]
            assert h["count"] == s["succeeded"] + s["failed"]
            assert 0 <= h["min"] <= h["max"] < 5
            assert sum(h["counts"]) == h["count"]
    # Closed: the counts stay.
    assert _by_kind(session, "outgoing")[("subscribe", "outgoing")][
        "count"] == 4
