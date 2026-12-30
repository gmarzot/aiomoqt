"""aiomoqt-relay standalone FETCH, served from its recent-object cache.

The relay registered no FETCH handler, so the session default accepted
with FETCH_OK and never opened the data stream — a peer waited forever.
It now answers from a bounded cache of objects it has forwarded, and
rejects what it cannot serve: joining FETCH (no history), an unknown
track, a range it no longer holds.
"""
import asyncio
import contextlib
import logging
from types import SimpleNamespace

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.context import profile_for, request_error_code
from aiomoqt.delivery import OBJECT_RECORD_BYTES
from aiomoqt.messages.data import FetchObject
from aiomoqt.messages import SubgroupHeader
from aiomoqt.messages.fetch import Fetch
from aiomoqt.messages.params import D20ParamType, LocationFilter
from aiomoqt.messages.subscribe import Subscribe
from aiomoqt.protocol import _MOQTSessionMixin
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.track import PublishedTrack, SubscribedTrack
from aiomoqt.types import (STREAM_BAND_DATA_FLOOR, FilterType, GroupOrder,
                           MOQTMessageType, MOQTRequestError, ParamType,
                           RequestErrorCode, StreamResetCode)
from aiomoqt.utils.buffer import Buffer

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._relay_wait import until_published

STANDALONE, RELATIVE_JOINING = 0x1, 0x2


def _session(draft=18):
    s = object.__new__(_MOQTSessionMixin)
    s.negotiated_draft = draft
    s._profile = profile_for(draft)
    s._errors = []
    s._oks = []
    s._served = []
    # Recorded as the wire value the session would send at this draft.
    s.fetch_error = lambda request_id, error_code, reason: (
        s._errors.append((request_error_code(error_code, s._profile),
                          reason)))
    s.fetch_ok = lambda **kw: s._oks.append(kw)

    async def _serve(request_id, objects, group_order=None, fin=True,
                     stream_priority=None, place=None):
        s._served.append((list(objects), group_order))
        return 0
    s.serve_fetch = _serve
    return s


def _track(objects=(), live=True):
    t = relay._RelayedTrack(((b"live",), b"cam"))
    t.upstream = object() if live else None
    for gid, oid in objects:
        t._remember(gid, 0, oid, b"x" * 10, None, 128, None)
    return t


def _join(track, session, request_id, forward=True):
    """Attach a subscriber without starting the forward task (no loop)."""
    d = relay._Downstream(session, 1, request_id, forward=forward)
    d.joined_at = track.largest if forward else None
    track.downstream.append(d)
    track._ds_of.setdefault(id(session), []).append(d)


def _fetch(**kw):
    kw.setdefault("fetch_type", STANDALONE)
    kw.setdefault("group_order", None)     # omitted on the wire = Ascending
    kw.setdefault("request_id", 5)
    kw.setdefault("namespace", (b"live",))
    kw.setdefault("track_name", b"cam")
    return Fetch(**kw)


@pytest.fixture(autouse=True)
def _tables():
    saved = dict(relay._tracks)
    relay._tracks.clear()
    live = relay._track_live
    relay._track_live = lambda t: t.upstream is not None
    yield
    relay._track_live = live
    relay._tracks.clear()
    relay._tracks.update(saved)


def test_joining_fetch_for_unknown_subscription_is_refused():
    s = _session()
    relay._tracks[((b"live",), b"cam")] = _track([(0, 0)])
    asyncio.run(relay._on_fetch(s, _fetch(fetch_type=RELATIVE_JOINING,
                                          joining_request_id=99,
                                          joining_start=2)))
    assert s._errors[0][0] == int(
        RequestErrorCode.INVALID_JOINING_REQUEST_ID)
    assert s._oks == []


def test_joining_fetch_backfills_to_the_subscription_anchor():
    # §10.12.2: the range ends where the subscription started, so the
    # backfill is contiguous with it; joining_start counts groups back.
    s = _session()
    t = _track([(g, o) for g in range(5) for o in range(2)])
    relay._tracks[((b"live",), b"cam")] = t
    _join(t, s, 7)                               # anchor: largest so far
    # A joining FETCH names no track on the wire: both come from the
    # subscription it joins.
    asyncio.run(relay._on_fetch(s, _fetch(fetch_type=RELATIVE_JOINING,
                                          namespace=None, track_name=None,
                                          joining_request_id=7,
                                          joining_start=2)))
    assert s._errors == []
    served, _ = s._served[0]
    assert {o.group_id for o in served} == {2, 3, 4}
    ok = s._oks[0]
    assert (ok['largest_group_id'], ok['largest_object_id']) == (4, 2)


def test_joining_fetch_without_an_anchor_is_refused():
    # Nothing served yet: the subscription covers the track from its
    # start, so there is no backfill to give.
    s = _session()
    t = _track()
    relay._tracks[((b"live",), b"cam")] = t
    _join(t, s, 7)
    asyncio.run(relay._on_fetch(s, _fetch(fetch_type=RELATIVE_JOINING,
                                          joining_request_id=7,
                                          joining_start=2)))
    assert s._errors[0][0] == int(RequestErrorCode.INVALID_RANGE)


def test_a_joining_fetch_is_held_until_its_subscribe_attaches():
    # §10.12.2: sent right behind its SUBSCRIBE, it waits for it.
    key = ((b"live",), b"cam")
    s = _session()
    s._peer_requests = {7: (Subscribe, key)}
    t = _track([(g, 0) for g in range(3)])
    relay._tracks[key] = t

    async def _run():
        fetch = asyncio.create_task(relay._on_fetch(s, _fetch(
            fetch_type=RELATIVE_JOINING, namespace=None, track_name=None,
            joining_request_id=7, joining_start=1)))
        await asyncio.sleep(0.1)
        assert not fetch.done()
        _join(t, s, 7)
        await asyncio.wait_for(fetch, 2.0)
    asyncio.run(_run())
    assert s._errors == []
    served, _ = s._served[0]
    assert {o.group_id for o in served} == {1, 2}


def test_a_joining_fetch_whose_subscribe_never_attaches_is_refused(
        monkeypatch):
    monkeypatch.setattr(relay, "JOINING_WAIT_S", 0.2)
    key = ((b"live",), b"cam")
    s = _session()
    s._peer_requests = {7: (Subscribe, key)}
    relay._tracks[key] = _track([(0, 0)])
    asyncio.run(relay._on_fetch(s, _fetch(fetch_type=RELATIVE_JOINING,
                                          namespace=None, track_name=None,
                                          joining_request_id=7,
                                          joining_start=1)))
    assert s._errors[0][0] == int(
        RequestErrorCode.INVALID_JOINING_REQUEST_ID)


def test_joining_fetch_on_a_forward_0_subscription_is_refused():
    # §10.12.2: a Joining FETCH needs Forward State 1.
    s = _session()
    t = _track([(g, 0) for g in range(3)])
    relay._tracks[((b"live",), b"cam")] = t
    _join(t, s, 7, forward=False)
    asyncio.run(relay._on_fetch(s, _fetch(fetch_type=RELATIVE_JOINING,
                                          namespace=None, track_name=None,
                                          joining_request_id=7,
                                          joining_start=1)))
    assert s._errors[0][0] == int(RequestErrorCode.INVALID_RANGE)
    assert s._served == []


def test_unknown_track_is_refused():
    s = _session()
    asyncio.run(relay._on_fetch(s, _fetch(start_group=0, start_object=0)))
    assert s._errors[0][0] == int(RequestErrorCode.DOES_NOT_EXIST)


def test_range_outside_the_cache_with_no_publisher_is_refused():
    s = _session()
    relay._tracks[((b"live",), b"cam")] = _track([(5, 0), (5, 1)])
    asyncio.run(relay._on_fetch(s, _fetch(start_group=0, start_object=0,
                                          end_group=1, end_object=0)))
    assert s._errors[0][0] == int(RequestErrorCode.DOES_NOT_EXIST)


def test_range_outside_the_cache_falls_back_to_upstream(monkeypatch):
    # Only recent objects are cached, so a historical range — or a track
    # the relay never subscribed to — is fetched from the publisher.
    s = _session()
    asked = []

    async def _upstream(ns, track_name, msg):
        asked.append((ns, track_name, msg.start_group, msg.end_group))
        ok = SimpleNamespace(end_of_track=1)
        return ok, [FetchObject(group_id=0, subgroup_id=0, object_id=i,
                                publisher_priority=128, payload=b"z")
                    for i in range(3)], None
    monkeypatch.setattr(relay, "_fetch_upstream", _upstream)
    asyncio.run(relay._on_fetch(s, _fetch(start_group=0, start_object=0,
                                          end_group=1, end_object=0)))
    assert asked == [((b"live",), b"cam", 0, 1)]
    assert s._errors == []
    served, _ = s._served[0]
    assert [o.object_id for o in served] == [0, 1, 2]
    # End Of Track is the publisher's answer, carried over verbatim.
    assert s._oks[0]['end_of_track'] == 1


def test_cached_window_is_served_with_exclusive_end_location():
    s = _session()
    relay._tracks[((b"live",), b"cam")] = _track(
        [(1, 0), (1, 1), (2, 0), (2, 1)])
    asyncio.run(relay._on_fetch(s, _fetch(start_group=1, start_object=1,
                                          end_group=2, end_object=0)))
    assert s._errors == []
    ok = s._oks[0]
    # §10.13: End Location is the last object PLUS 1; Object 0 asked for
    # the whole End Group.
    assert (ok['largest_group_id'], ok['largest_object_id']) == (2, 2)
    served, _order = s._served[0]
    assert [(o.group_id, o.object_id) for o in served] == [
        (1, 1), (2, 0), (2, 1)]


@pytest.mark.parametrize("groups", [[(0, 0), (0, 2)],
                                    [(0, 0), (0, 2), (1, 0)]],
                         ids=["largest", "behind"])
def test_a_d22_whole_group_fetch_ends_at_its_last_object(groups):
    # d22 §9.12: End Location is inclusive; a whole End Group ends at its
    # last Object, whether or not it holds Largest Object.
    s = _session(22)
    relay._tracks[((b"live",), b"cam")] = _track(groups)
    asyncio.run(relay._on_fetch(s, _fetch(
        start_group=0, start_object=0, end_group=0, end_object=0,
        location_filter=LocationFilter.absolute(0, 0, 0))))
    assert s._errors == []
    served, _ = s._served[0]
    # No source to ask for (0, 1): unknown.
    assert [(o.group_id, o.object_id, o.end_of_range) for o in served] == [
        (0, 0, None), (0, 1, 0x10C), (0, 2, None)]
    ok = s._oks[0]
    # End {0, 2}, in FETCH_OK's last-plus-one form.
    assert (ok['largest_group_id'], ok['largest_object_id']) == (0, 3)


def test_a_d22_fetch_ends_at_largest_when_asked_past_it():
    s = _session(22)
    relay._tracks[((b"live",), b"cam")] = _track([(0, 0), (0, 1), (1, 0)])
    asyncio.run(relay._on_fetch(s, _fetch(
        start_group=0, start_object=1, end_group=5, end_object=4,
        location_filter=LocationFilter.absolute(0, 1, 5, 3))))
    served, _ = s._served[0]
    assert [(o.group_id, o.object_id) for o in served] == [(0, 1), (1, 0)]
    ok = s._oks[0]
    assert (ok['largest_group_id'], ok['largest_object_id']) == (1, 1)


def test_a_d18_fetch_serves_up_to_its_end_object():
    # d18 §10.12: End Location is the last Object plus one.
    s = _session(18)
    relay._tracks[((b"live",), b"cam")] = _track([(0, o) for o in range(4)])
    asyncio.run(relay._on_fetch(s, _fetch(start_group=0, start_object=0,
                                          end_group=0, end_object=2)))
    served, _ = s._served[0]
    assert [(o.group_id, o.object_id) for o in served] == [(0, 0), (0, 1)]
    ok = s._oks[0]
    assert (ok['largest_group_id'], ok['largest_object_id']) == (0, 2)


@pytest.mark.parametrize("draft", [16, 18])
@pytest.mark.parametrize("live", [True, False], ids=["live", "ended"])
def test_a_d18_end_equal_to_the_start_is_an_empty_range(draft, live):
    # d18 §10.12.3: End may equal Start, a range of no objects.
    s = _session(draft)
    relay._tracks[((b"live",), b"cam")] = _track(
        [(1, o) for o in range(4)], live=live)
    asyncio.run(relay._on_fetch(s, _fetch(start_group=1, start_object=2,
                                          end_group=1, end_object=2)))
    assert s._errors == []
    ok = s._oks[0]
    assert (ok['largest_group_id'], ok['largest_object_id']) == (1, 2)
    served, _ = s._served[0]
    assert served == []


def test_an_empty_d18_range_the_cache_lacks_goes_upstream(monkeypatch):
    s = _session(18)
    asked = []

    async def _upstream(ns, track_name, msg):
        asked.append((msg.start_group, msg.start_object, msg.end_group,
                      msg.end_object))
        return SimpleNamespace(end_of_track=0, largest_group_id=1,
                               largest_object_id=2), [], None
    monkeypatch.setattr(relay, "_fetch_upstream", _upstream)
    asyncio.run(relay._on_fetch(s, _fetch(start_group=1, start_object=2,
                                          end_group=1, end_object=2)))
    assert asked == [(1, 2, 1, 2)]
    assert s._errors == []
    served, _ = s._served[0]
    assert served == []


def test_descending_request_serves_groups_in_reverse():
    s = _session()
    relay._tracks[((b"live",), b"cam")] = _track([(1, 0), (2, 0), (3, 0)])
    asyncio.run(relay._on_fetch(s, _fetch(start_group=1, start_object=0,
                                          group_order=GroupOrder.DESCENDING)))
    served, order = s._served[0]
    assert [o.group_id for o in served] == [3, 2, 1]
    assert order == int(GroupOrder.DESCENDING)


def test_cache_is_not_bounded_by_a_group_count():
    t = _track([(g, 0) for g in range(40)])
    assert {entry[0] for entry in t._cache} == set(range(40))


def test_cache_drops_on_the_byte_bound(monkeypatch):
    bound = 10 * (10 + OBJECT_RECORD_BYTES)
    monkeypatch.setattr(relay, "CACHE_BYTES", bound)
    t = relay._RelayedTrack(((b"live",), b"cam"))
    for oid in range(20):
        t._remember(0, 0, oid, b"x" * 10, None, 128, None)
    assert t._cache_bytes <= bound
    assert [e[2] for e in t._cache] == list(range(10, 20))


def test_a_raising_handler_still_answers_the_request():
    # The failure shape behind most conformance losses: a handler that
    # raises leaves the request stream open with no reply and the peer
    # waits out its timeout. Every request gets a terminal answer.
    s = _session()
    sent = []
    s._send_reply = lambda rid, m, fin=False: sent.append((rid, m, fin))

    async def _boom(session, msg):
        raise RuntimeError("kaboom")

    asyncio.run(relay._answered(_boom)(s, _fetch(request_id=11)))
    assert len(sent) == 1
    rid, msg, fin = sent[0]
    assert rid == 11 and fin is True
    assert msg.error_code == int(RequestErrorCode.INTERNAL_ERROR)


def test_terminal_waits_for_the_streams_publish_done_counts():
    # §10.11: PUBLISH_DONE follows every stream the publisher opened, but
    # the control message races those streams on the wire. Cutting the
    # subscriber off early loses objects it was still owed.
    async def _run():
        t = _track()
        t.task = object()                   # a drain exists
        t.note_upstream_done(0x2, "done", ((b"live",), b"cam"),
                             stream_count=2)
        assert t.queue.qsize() == 0         # held: no streams ended yet
        t._upstream_ended = 1
        t._check_pending_done()
        assert t.queue.qsize() == 0         # still one short
        t._upstream_ended = 2
        t._check_pending_done()
        assert t.queue.get_nowait()[6] == "DONE"
    asyncio.run(_run())


def test_range_older_than_the_cache_goes_upstream(monkeypatch):
    # A partly-held range is not a cache hit: the evicted head has to
    # come from the publisher, or the subscriber gets a short answer
    # with no way to tell it was short.
    s = _session()
    t = _track([(g, 0) for g in range(3, 6)])     # groups 0-2 evicted
    relay._tracks[((b"live",), b"cam")] = t
    asked = []

    async def _upstream(ns, track_name, msg):
        asked.append((msg.start_group, msg.end_group))
        return SimpleNamespace(end_of_track=0), [
            FetchObject(group_id=g, subgroup_id=0, object_id=0,
                        publisher_priority=128, payload=b"z")
            for g in range(0, 6)], None
    monkeypatch.setattr(relay, "_fetch_upstream", _upstream)
    asyncio.run(relay._on_fetch(s, _fetch(start_group=0, start_object=0,
                                          end_group=5, end_object=0)))
    assert asked == [(0, 5)]                      # went upstream
    served, _ = s._served[0]
    assert [o.group_id for o in served] == [0, 1, 2, 3, 4, 5]


def _upstream_answer(monkeypatch, end, groups=3, objects=4):
    """_fetch_upstream answers with FETCH_OK End `end` (last Object plus
    one) and Objects 0..objects-1 of each group."""
    async def _upstream(ns, track_name, msg):
        ok = SimpleNamespace(end_of_track=1, largest_group_id=end[0],
                             largest_object_id=end[1])
        return ok, [FetchObject(group_id=g, subgroup_id=0, object_id=o,
                                publisher_priority=128, payload=b"z")
                    for g in range(groups) for o in range(objects)], None
    monkeypatch.setattr(relay, "_fetch_upstream", _upstream)


def _end(s):
    ok = s._oks[0]
    return ok['largest_group_id'], ok['largest_object_id']


def test_an_upstream_fetch_ends_at_the_publishers_end(monkeypatch):
    # The publisher's End counts a trailing End of Group at (2, 4), which
    # no FETCH stream carries: the relay reports it, not (2, 3).
    _upstream_answer(monkeypatch, (2, 5))
    s = _session()
    asyncio.run(relay._on_fetch(s, _fetch(start_group=0, start_object=0,
                                          end_group=2, end_object=0)))
    assert _end(s) == (2, 5)
    assert len(s._served[0][0]) == 12


def test_an_upstream_fetch_end_stays_within_the_request(monkeypatch):
    _upstream_answer(monkeypatch, (2, 5), groups=2, objects=3)
    s = _session()
    asyncio.run(relay._on_fetch(s, _fetch(start_group=0, start_object=0,
                                          end_group=1, end_object=3)))
    assert _end(s) == (1, 3)


def test_an_upstream_whole_group_end_falls_back_to_the_last_object(
        monkeypatch):
    # A pre-d20 End of (group, 0) names no Object: the last one served.
    _upstream_answer(monkeypatch, (2, 0))
    s = _session()
    asyncio.run(relay._on_fetch(s, _fetch(start_group=0, start_object=0,
                                          end_group=2, end_object=0)))
    assert _end(s) == (2, 4)


@pytest.mark.parametrize("draft,does_not_exist,invalid_range,invalid_joining", [
    (16, 0x10, 0x11, 0x32), (18, 0x10, 0x11, 0x32),
    (20, 0x10, 0x11, 0x0), (22, 0x10, 0x11, 0x0)])
def test_refusals_carry_the_drafts_wire_codes(draft, does_not_exist,
                                              invalid_range, invalid_joining):
    # d20 has no INVALID_JOINING_REQUEST_ID.
    s = _session(draft)
    asyncio.run(relay._on_fetch(s, _fetch(start_group=0, start_object=0)))
    t = _track()
    relay._tracks[((b"live",), b"cam")] = t
    _join(t, s, 7)
    asyncio.run(relay._on_fetch(s, _fetch(fetch_type=RELATIVE_JOINING,
                                          joining_request_id=7,
                                          joining_start=2)))
    asyncio.run(relay._on_fetch(s, _fetch(fetch_type=RELATIVE_JOINING,
                                          joining_request_id=99,
                                          joining_start=2)))
    assert [code for code, _ in s._errors] == [does_not_exist, invalid_range,
                                              invalid_joining]


def test_an_upstream_refusal_is_answered_in_the_subscribers_draft(
        monkeypatch):
    # A d16 publisher's INVALID_RANGE reaches a d18 subscriber as 0x11,
    # with the publisher's reason.
    s = _session(18)
    refused = MOQTRequestError(error_code=0x11, reason="range gone")

    async def _upstream(ns, track_name, msg):
        return None, None, relay._upstream_refusal(refused, profile_for(16))
    monkeypatch.setattr(relay, "_fetch_upstream", _upstream)
    asyncio.run(relay._on_fetch(s, _fetch(start_group=0, start_object=0,
                                          end_group=1, end_object=0)))
    assert s._errors == [(0x11, "range gone")]


def test_an_upstream_code_the_draft_lacks_becomes_internal_error():
    refused = MOQTRequestError(error_code=0x99, reason="")
    assert relay._upstream_refusal(refused, profile_for(18)) == (
        RequestErrorCode.INTERNAL_ERROR, "upstream error")


def test_range_inside_the_cache_is_served_from_it(monkeypatch):
    s = _session()
    t = _track([(g, 0) for g in range(3, 6)])
    relay._tracks[((b"live",), b"cam")] = t

    async def _never(ns, track_name, msg):
        raise AssertionError("should not ask upstream")
    monkeypatch.setattr(relay, "_fetch_upstream", _never)
    asyncio.run(relay._on_fetch(s, _fetch(start_group=4, start_object=0)))
    served, _ = s._served[0]
    assert [o.group_id for o in served] == [4, 5]


# -- end to end: a catalog served only by FETCH, through the relay --------

_E2E_PORT = 16640
_NS = "relay/catalogs"
_SIZES = {"cat-a": 120, "cat-b": 60}
_GROUP = 3


class _FetchOnly(PublishedTrack):
    """History and a Largest Location, nothing sent on a subscription."""

    async def _start_generating(self, session, trigger, sub=None):
        return None


def _param_largest(msg):
    raw = (msg.parameters or {}).get(ParamType.LARGEST_OBJECT)
    if raw is None or isinstance(raw, tuple):
        return raw
    buf = Buffer(data=raw)
    return (buf.pull_vint(), buf.pull_vint())


@contextlib.asynccontextmanager
async def _catalog_relay(port, use_quic, draft):
    """A relay; a publisher announcing two fetch-only tracks; a
    subscriber session. Yields the subscriber."""
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    try:
        async with contextlib.AsyncExitStack() as stack:
            sessions = []
            for _ in range(2):
                client = MOQTClient("localhost", port, path="/",
                                    use_quic=use_quic, verify_tls=False,
                                    supported_drafts=draft)
                s = await stack.enter_async_context(client.connect())
                await s.client_session_init()
                sessions.append(s)
            pub, sub = sessions
            for name, size in _SIZES.items():
                track = _FetchOnly(pub, namespace=_NS, trackname=name,
                                   object_size=size, group_size=_GROUP,
                                   fetch_history_bytes=1 << 20)
                track.prefill(1)
                track.attach()
            await pub.publish_namespace(namespace=_NS, wait_response=True)
            yield sub
    finally:
        handle.close()


@requires_certs
@pytest.mark.parametrize("draft", [16, 18])
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_fetch_only_track_is_served_through_the_relay(draft,
                                                              use_quic):
    # The G5 catalog: SUBSCRIBE with a joining FETCH right behind it; the
    # publisher sends nothing on the subscription, so the relay anchors
    # the FETCH on the upstream SUBSCRIBE_OK's Largest and fetches upstream.
    port = _E2E_PORT + 2 * (draft == 18) + (not use_quic)
    got = {}
    async with _catalog_relay(port, use_quic, draft) as rx:
        rx.on_fetch_object = lambda obj, _n, _ts, rid: got.setdefault(
            rid, []).append((obj.group_id, obj.object_id, len(obj.payload)))
        for name, size in _SIZES.items():
            msg = rx.subscribe(_NS, name, forward=1,
                               filter_type=FilterType.LATEST_OBJECT)
            ok = await rx.joining_fetch(msg.request_id, joining_start=0,
                                        wait_response=True)
            assert (ok.largest_group_id, ok.largest_object_id) == (0, _GROUP)
            for _ in range(100):
                if len(got.get(ok.request_id, [])) >= _GROUP:
                    break
                await asyncio.sleep(0.02)
            assert got[ok.request_id] == [(0, o, size) for o in range(_GROUP)]
            status = await rx.track_status(_NS, name, wait_response=True)
            assert _param_largest(status) == (0, _GROUP - 1)
        assert rx._close_err is None


@requires_certs
@pytest.mark.parametrize("draft", [16, 18])
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_d16_d18_empty_range_goes_upstream_unheld(draft, use_quic):
    # A track the relay holds nothing of: the publisher answers the
    # empty range (§10.12.3) and the relay passes it on.
    port = _E2E_PORT + 30 + 2 * (draft == 18) + (not use_quic)
    got = []
    async with _catalog_relay(port, use_quic, draft) as rx:
        rx.on_fetch_object = lambda obj, *_: got.append(obj)
        for name in _SIZES:
            ok = await rx.fetch(_NS, name, start_group=0, start_object=1,
                                end_group=0, end_object=1, wait_response=True)
            assert await rx.await_fetch_done(ok.request_id, timeout=5)
            assert (ok.largest_group_id, ok.largest_object_id) == (0, 1)
        assert got == []
        assert rx._close_err is None


@requires_certs
@pytest.mark.parametrize("draft", [18, 22])
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_fetch_cancelled_before_the_upstream_answers(
        draft, use_quic, monkeypatch, caplog):
    # The subscriber cancels while the relay waits on the publisher; the
    # late FETCH_OK / REQUEST_ERROR is dropped and the session carries on.
    gate, asked, finished, relayed = asyncio.Event(), [], [], []
    real_upstream, real_on_fetch = relay._fetch_upstream, relay._on_fetch

    async def _held_upstream(ns, track_name, msg):
        asked.append(msg.request_id)
        await gate.wait()
        return await real_upstream(ns, track_name, msg)

    async def _on_fetch(session, msg):
        relayed.append(session)
        try:
            await real_on_fetch(session, msg)
        finally:
            finished.append(msg.request_id)

    monkeypatch.setattr(relay, "_fetch_upstream", _held_upstream)
    monkeypatch.setattr(relay, "_on_fetch", _on_fetch)
    port = _E2E_PORT + 10 + 2 * (draft == 22) + (not use_quic)
    async with _catalog_relay(port, use_quic, draft) as rx:
        # cat-a is served upstream; "missing" is declined upstream.
        reqs = [rx.fetch(_NS, name, start_group=0, start_object=0,
                         end_group=1, end_object=0)
                for name in ("cat-a", "missing")]
        for _ in range(200):
            if len(asked) == len(reqs):
                break
            await asyncio.sleep(0.02)
        assert len(asked) == len(reqs)
        down = relayed[0]
        for m in reqs:
            sid = rx._bidi_streams[m.request_id]
            rx.stream_reset(sid, StreamResetCode.CANCELLED)
            rx.stream_stop_sending(sid, StreamResetCode.CANCELLED)
        for _ in range(200):
            if not any(m.request_id in down._bidi_streams for m in reqs):
                break
            await asyncio.sleep(0.02)
        gate.set()
        for _ in range(500):
            if len(finished) == len(reqs):
                break
            await asyncio.sleep(0.02)
        assert len(finished) == len(reqs)
        got = []
        rx.on_fetch_object = lambda obj, _n, _ts, rid: got.append(rid)
        ok = await asyncio.wait_for(rx.fetch(
            _NS, "cat-b", start_group=0, start_object=0, end_group=1,
            end_object=0, wait_response=True), 10.0)
        for _ in range(100):
            if got.count(ok.request_id) >= _GROUP:
                break
            await asyncio.sleep(0.02)
        assert got.count(ok.request_id) == _GROUP
        assert rx._close_err is None and down._close_err is None
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


# -- FETCH from the cache, end to end --------------------------------------

_CACHE_PORT = 18800
_CACHE_NS = "relay/cached"


class _Layout(PublishedTrack):
    """Writes `layout` once, as it starts: one stream per (group,
    subgroup, object ids, END_OF_GROUP object id or None)."""

    layout = ()
    written = False

    async def generate(self, session, track_alias):
        if self.written:
            return
        self.written = True
        for gid, sgid, oids, eog in self.layout:
            sid = await session.open_uni_stream()
            hdr = SubgroupHeader(track_alias=track_alias, group_id=gid,
                                 subgroup_id=sgid, publisher_priority=128,
                                 extensions_present=True,
                                 prof=session._profile)
            session.stream_write(sid, hdr.serialize().data)
            for oid in oids:
                await session.stream_write_drain(sid, hdr.next_object(
                    payload=f"{self.trackname}-{gid}-{oid}".encode(),
                    extensions=None, object_id=oid).data)
            if eog is None:
                session.stream_fin(sid)
            else:
                session.stream_write(sid, hdr.end_group(object_id=eog).data,
                                     end_stream=True)


@contextlib.asynccontextmanager
async def _cached(port, use_quic, draft, layouts):
    """A relay holding each track's `layouts[name]` in its cache, PUBLISHed
    on one session. Yields a subscriber session."""
    relay._tracks.clear()
    relay._announced.clear()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    try:
        async with contextlib.AsyncExitStack() as stack:
            sessions = []
            for _ in range(2):
                client = MOQTClient("localhost", port, path="/",
                                    use_quic=use_quic, verify_tls=False,
                                    supported_drafts=draft)
                s = await stack.enter_async_context(client.connect())
                await s.client_session_init()
                sessions.append(s)
            pub, rx = sessions
            want = {}
            for name, layout in layouts.items():
                track = _Layout(pub, namespace=_CACHE_NS, trackname=name)
                track.layout = layout
                await track.publish(publish_track=True, forward=1)
                want[(relay._ns_tuple(_CACHE_NS), name.encode())] = max(
                    (g, max(o + (e,) if e is not None else o))
                    for g, _sg, o, e in layout)
            for _ in range(150):
                if all(relay._tracks.get(k) is not None
                       and relay._tracks[k].largest == v
                       for k, v in want.items()):
                    break
                await asyncio.sleep(0.02)
            yield rx
    finally:
        handle.close()
        relay._tracks.clear()
        relay._announced.clear()


async def _fetched(rx, name, **kw):
    """FETCH `name` from the relay: (FETCH_OK, objects as (group, object,
    payload), True once the stream FINs)."""
    got = []
    ok = await asyncio.wait_for(rx.fetch(
        _CACHE_NS, name, wait_response=True,
        on_object=lambda obj, _n, _ts, _rid: got.append(
            (obj.group_id, obj.object_id, bytes(obj.payload))), **kw), 5)
    fin = await rx.await_fetch_done(ok.request_id, timeout=5)
    return ok, got, fin


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_d22_fetch_of_cached_groups_carries_no_object_status(
        use_quic):
    # d22 §11.1.1: a FETCH serves the payload objects and FINs; the cached
    # END_OF_GROUP objects are not sent.
    layout = tuple((g, 0, (0,), 1) for g in range(3))
    async with _cached(_CACHE_PORT + (not use_quic), use_quic, 22,
                       {"video": layout, "audio": layout}) as rx:
        for name in ("video", "audio"):
            _ok, got, fin = await _fetched(
                rx, name, location_filter=LocationFilter.absolute(0, 0, 2))
            assert fin is True, name
            assert got == [(g, 0, f"{name}-{g}-0".encode())
                           for g in range(3)]
        assert rx._close_err is None


@requires_certs
@pytest.mark.parametrize("draft", [16, 18])
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_d16_d18_fetch_of_cached_groups_carries_no_object_status(
        draft, use_quic):
    # d16 §10.2.1.1, d18 §11.2.1.1: Object Status is absent in Objects
    # delivered via a FETCH; the cached END_OF_GROUP objects are not sent.
    layout = tuple((g, 0, (0,), 1) for g in range(3))
    port = _CACHE_PORT + 6 + 2 * (draft == 18) + (not use_quic)
    async with _cached(port, use_quic, draft,
                       {"video": layout, "audio": layout}) as rx:
        for name in ("video", "audio"):
            _ok, got, fin = await _fetched(rx, name, start_group=0,
                                           start_object=0, end_group=2,
                                           end_object=2)
            assert fin is True, name
            assert got == [(g, 0, f"{name}-{g}-0".encode())
                           for g in range(3)]
        assert rx._close_err is None


@requires_certs
@pytest.mark.parametrize("draft", [16, 18])
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_d16_d18_empty_range_is_answered_from_the_cache(
        draft, use_quic):
    # d18 §10.12.3: End equal to Start, no objects; the relay answers.
    layout = tuple((g, 0, (0, 1, 2), None) for g in range(2))
    port = _CACHE_PORT + 10 + 2 * (draft == 18) + (not use_quic)
    async with _cached(port, use_quic, draft,
                       {"video": layout, "audio": layout}) as rx:
        for name in ("video", "audio"):
            ok, got, fin = await _fetched(rx, name, start_group=1,
                                          start_object=1, end_group=1,
                                          end_object=1)
            assert (got, fin) == ([], True), name
            assert (ok.largest_group_id, ok.largest_object_id) == (1, 1)
        assert rx._close_err is None


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_d22_whole_group_fetch_reports_its_last_object(use_quic):
    # d22 §9.12: group 0 holds objects 0 and 2, no END_OF_GROUP, behind
    # Largest; the whole group is both of them and End Location is {0, 2}.
    # On a forwarding track that holds Largest it is the same (unit test
    # above); on a paused one it is refused (pause-gap tests below).
    layouts = {"audio": ((0, 0, (0, 2), None), (1, 0, (0,), None))}
    async with _cached(_CACHE_PORT + 2 + (not use_quic), use_quic, 22,
                       layouts) as rx:
        for name in layouts:
            ok, got, fin = await _fetched(
                rx, name, location_filter=LocationFilter.absolute(0, 0, 0))
            assert fin is True, name
            assert [(g, o) for g, o, _ in got] == [(0, 0), (0, 2)], name
            # FETCH_OK keeps the last-plus-one form; the wire carries {0, 2}.
            assert (ok.largest_group_id, ok.largest_object_id - 1) == (0, 2)
        assert rx._close_err is None


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_d18_fetch_ends_before_its_end_object(use_quic):
    # d18 §10.12: End Location is the last Object plus one.
    layout = ((0, 0, (0, 1, 2, 3), None),)
    async with _cached(_CACHE_PORT + 4 + (not use_quic), use_quic, 18,
                       {"video": layout, "audio": layout}) as rx:
        for name in ("video", "audio"):
            ok, got, fin = await _fetched(rx, name, start_group=0,
                                          start_object=0, end_group=0,
                                          end_object=2)
            assert fin is True, name
            assert [(g, o) for g, o, _ in got] == [(0, 0), (0, 1)], name
            assert (ok.largest_group_id, ok.largest_object_id) == (0, 2)
        assert rx._close_err is None


# -- joining FETCH for a track known only by PUBLISH -----------------------

_PUB_PORT = 15600
_PUB_NS = "relay/published"
_PUB_SIZES = {"catalog": 90, "video": 200}


@contextlib.asynccontextmanager
async def _published_relay(port, use_quic, draft):
    """A relay; a publisher PUBLISHing two fetch-only tracks with two
    groups of history and no PUBLISH_NAMESPACE; a subscriber session."""
    relay._tracks.clear()
    relay._announced.clear()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    try:
        async with contextlib.AsyncExitStack() as stack:
            sessions = []
            for _ in range(2):
                client = MOQTClient("localhost", port, path="/",
                                    use_quic=use_quic, verify_tls=False,
                                    supported_drafts=draft)
                s = await stack.enter_async_context(client.connect())
                await s.client_session_init()
                sessions.append(s)
            pub, sub = sessions
            for name, size in _PUB_SIZES.items():
                track = _FetchOnly(pub, namespace=_PUB_NS, trackname=name,
                                   object_size=size, group_size=_GROUP,
                                   fetch_history_bytes=1 << 20)
                track.prefill(2)
                await track.publish(publish_track=True)
            keys = [(relay._ns_tuple(_PUB_NS), n.encode())
                    for n in _PUB_SIZES]
            for _ in range(150):
                if all(relay._tracks.get(k) is not None
                       and relay._tracks[k].largest == (1, _GROUP - 1)
                       for k in keys):
                    break
                await asyncio.sleep(0.02)
            assert not relay._announced
            yield sub
    finally:
        handle.close()
        relay._tracks.clear()
        relay._announced.clear()


@requires_certs
@pytest.mark.parametrize("draft", [18, 22])
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_joining_fetch_reaches_a_publish_only_publisher(draft,
                                                                use_quic):
    # MSF catalog bootstrap: SUBSCRIBE plus a joining FETCH for the
    # current group. The relay's cache is empty, so the FETCH goes to the
    # session that PUBLISHed the track.
    port = _PUB_PORT + 2 * (draft == 22) + (not use_quic)
    got = {}
    async with _published_relay(port, use_quic, draft) as rx:
        rx.on_fetch_object = lambda obj, _n, _ts, rid: got.setdefault(
            rid, []).append((obj.group_id, obj.object_id, len(obj.payload)))
        for name, size in _PUB_SIZES.items():
            sub = await rx.subscribe(_PUB_NS, name, forward=1,
                                     filter_type=FilterType.LATEST_OBJECT,
                                     wait_response=True)
            ok = await asyncio.wait_for(rx.joining_fetch(
                sub.request_id, joining_start=0, wait_response=True), 10)
            assert await rx.await_fetch_done(ok.request_id, timeout=8), name
            assert got.get(ok.request_id) == [
                (1, o, size) for o in range(_GROUP)], name
        assert rx._close_err is None


@requires_certs
@pytest.mark.parametrize("draft", [18, 22])
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_standalone_fetch_reaches_a_publish_only_publisher(draft,
                                                                   use_quic):
    port = _PUB_PORT + 4 + 2 * (draft == 22) + (not use_quic)
    got = {}
    async with _published_relay(port, use_quic, draft) as rx:
        rx.on_fetch_object = lambda obj, _n, _ts, rid: got.setdefault(
            rid, []).append((obj.group_id, obj.object_id))
        rng = ({"location_filter": LocationFilter.absolute(0, 0, 1)}
               if draft >= 20 else
               {"start_group": 0, "start_object": 0, "end_group": 2,
                "end_object": 0})
        for name in _PUB_SIZES:
            ok = await asyncio.wait_for(rx.fetch(
                _PUB_NS, name, wait_response=True, **rng), 10)
            assert await rx.await_fetch_done(ok.request_id, timeout=8), name
            assert got.get(ok.request_id) == [
                (g, o) for g in range(2) for o in range(_GROUP)], name
        assert rx._close_err is None


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_subscribe_fill_reaches_a_publish_only_publisher(use_quic):
    # d22: FILL_PARAMETERS on the SUBSCRIBE asks for the current group;
    # the fill stream carries the catalog's latest object.
    port = _PUB_PORT + 8 + (not use_quic)
    got = {}
    fill = {D20ParamType.FILL_PARAMETERS: {
        ParamType.LOCATION_FILTER: LocationFilter.relative(1)}}
    async with _published_relay(port, use_quic, 22) as rx:
        rx.on_fetch_object = lambda obj, _n, _ts, rid: got.setdefault(
            rid, []).append((obj.group_id, obj.object_id, len(obj.payload)))
        for name, size in _PUB_SIZES.items():
            ok = await rx.subscribe(
                _PUB_NS, name, location_filter=LocationFilter.next_object(),
                parameters=fill, wait_response=True)
            assert await rx.await_fetch_done(ok.request_id, timeout=8), name
            assert got.get(ok.request_id) == [
                (1, o, size) for o in range(_GROUP)], name
        assert rx._close_err is None


# -- FETCH into a pause's gap, publisher with no history -------------------

_GAP_PORT = 28000
_GAP_NS = "relay/pausegap"
_GAP_SIZES = {"video": 1200, "audio": 80}
_GAP_GROUPS = 10
_GAP_PER_GROUP = 10


def _gap_payload(name, g, o):
    return f"{name}-{g}-{o}".encode().ljust(_GAP_SIZES[name], b".")


class _NoHistory(PublishedTrack):
    """A live source keeping no history: one stream per group, the first
    group written at once and the rest paced; objects are dropped while
    Forward State is 0."""

    sent = dropped = 0
    ran = False

    async def generate(self, session, track_alias):
        if self.ran:
            return
        self.ran = True
        for g in range(_GAP_GROUPS):
            sid = hdr = None
            for o in range(_GAP_PER_GROUP):
                if g:
                    await asyncio.sleep(0.005)
                if not self.forward:
                    self.dropped += 1
                    continue
                if sid is None:
                    sid = await session.open_uni_stream()
                    hdr = SubgroupHeader(track_alias=track_alias, group_id=g,
                                         subgroup_id=0, publisher_priority=128,
                                         extensions_present=True,
                                         prof=session._profile)
                    session.stream_write(sid, hdr.serialize().data)
                data = hdr.next_object(
                    payload=_gap_payload(self.trackname, g, o),
                    extensions=None, object_id=o).data
                if g:
                    await session.stream_write_drain(sid, data)
                else:
                    session.stream_write(sid, data)
                self.sent += 1
            if sid is not None:
                session.stream_fin(sid)

    @property
    def finished(self):
        return self.sent + self.dropped == _GAP_GROUPS * _GAP_PER_GROUP


@contextlib.asynccontextmanager
async def _gap_relay(port, use_quic, draft, forward, pause_after):
    """A relay pausing after `pause_after`; one publisher session
    PUBLISHing a _NoHistory track per _GAP_SIZES entry at Forward State
    `forward`. Yields (tracks by name, connect)."""
    relay._tracks.clear()
    relay._announced.clear()
    relay._track_subs.clear()
    relay._pause_after = pause_after
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    try:
        async with contextlib.AsyncExitStack() as stack:
            async def connect():
                client = MOQTClient("localhost", port, path="/",
                                    use_quic=use_quic, verify_tls=False,
                                    supported_drafts=draft)
                s = await stack.enter_async_context(client.connect())
                await s.client_session_init()
                return s

            pub = await connect()
            tracks = {}
            for name, size in _GAP_SIZES.items():
                tracks[name] = _NoHistory(pub, namespace=_GAP_NS,
                                          trackname=name, object_size=size)
                await tracks[name].publish(publish_track=True,
                                           forward=forward)
            yield tracks, connect
    finally:
        relay._pause_after = relay.PAUSE_AFTER_S
        handle.close()
        relay._tracks.clear()
        relay._announced.clear()
        relay._track_subs.clear()


def _gap_track(name):
    return relay._tracks.get((relay._ns_tuple(_GAP_NS), name.encode()))


async def _gap_until(cond, timeout=6.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not cond() and loop.time() < deadline:
        await asyncio.sleep(0.02)
    return cond()


def _gap_range(draft, start, end):
    """FETCH range kwargs, `end` inclusive."""
    if draft >= 20:
        return {"location_filter": LocationFilter.absolute(*start, *end)}
    return {"start_group": start[0], "start_object": start[1],
            "end_group": end[0], "end_object": end[1] + 1}


async def _check_gap_fetches(rx, draft, tracks):
    """Each paused track: a FETCH past its cached objects is refused with
    the publisher's NOT_SUPPORTED; one up to its Largest gets all of
    them."""
    refused = request_error_code(RequestErrorCode.NOT_SUPPORTED,
                                 profile_for(draft))
    for name, track in tracks.items():
        relayed = _gap_track(name)
        assert relayed.paused, name
        assert track.dropped, name
        largest = relayed.largest
        held = [(c[0], c[2]) for c in relayed._cache]
        assert held, name
        with pytest.raises(MOQTRequestError) as err:
            await asyncio.wait_for(rx.fetch(
                _GAP_NS, name, wait_response=True,
                **_gap_range(draft, (0, 0),
                             (_GAP_GROUPS - 1, _GAP_PER_GROUP - 1))), 5)
        assert err.value.error_code == refused, (name, err.value)
        got = []
        ok = await asyncio.wait_for(rx.fetch(
            _GAP_NS, name, wait_response=True,
            on_object=lambda obj, _n, _ts, _rid: got.append(
                (obj.group_id, obj.object_id, bytes(obj.payload))),
            **_gap_range(draft, (0, 0), largest)), 5)
        assert await rx.await_fetch_done(ok.request_id, timeout=5), name
        assert (ok.largest_group_id, ok.largest_object_id) == (
            largest[0], largest[1] + 1), name
        assert got == [(g, o, _gap_payload(name, g, o)) for g, o in held]
    assert rx._close_err is None


@requires_certs
@pytest.mark.parametrize("draft", [18, 22])
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_fetch_into_the_gap_of_a_pause_at_publish(draft, use_quic):
    # Nobody forwards: PUBLISH is paused at once and only what the
    # publisher sent before Forward State 0 landed is cached.
    port = _GAP_PORT + 2 * (draft == 22) + (not use_quic)
    async with _gap_relay(port, use_quic, draft, forward=1,
                          pause_after=relay.PAUSE_AFTER_S) as (tracks,
                                                               connect):
        assert await _gap_until(lambda: all(
            t.finished and _gap_track(n) is not None
            and _gap_track(n)._objects_in for n, t in tracks.items()))
        await asyncio.sleep(0.2)
        await _check_gap_fetches(await connect(), draft, tracks)


@requires_certs
@pytest.mark.parametrize("draft", [18, 22])
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_fetch_into_the_gap_of_a_pause_after(draft, use_quic):
    # A viewer resumes both tracks and leaves; --pause-after pauses them.
    port = _GAP_PORT + 4 + 2 * (draft == 22) + (not use_quic)
    async with _gap_relay(port, use_quic, draft, forward=0,
                          pause_after=0.3) as (tracks, connect):
        await until_published(_GAP_NS, list(_GAP_SIZES))
        viewer = await connect()
        seen = {name: 0 for name in _GAP_SIZES}
        by_size = {size: name for name, size in _GAP_SIZES.items()}

        def _on_object(msg, _size, _ts, _group_id, _subgroup_id):
            name = by_size.get(len(msg.payload or b""))
            if name is not None:
                seen[name] += 1
        viewer.on_object_received = _on_object
        subs = [await viewer.subscribe(_GAP_NS, name, forward=1,
                                       wait_response=True)
                for name in _GAP_SIZES]
        assert await _gap_until(lambda: all(
            n > _GAP_PER_GROUP for n in seen.values())), seen
        for sub in subs:
            viewer.unsubscribe(sub.request_id)
        assert await _gap_until(lambda: all(
            _gap_track(n).lowered and t.finished
            for n, t in tracks.items()))
        await asyncio.sleep(0.2)
        await _check_gap_fetches(await connect(), draft, tracks)


_TAIL_PORT = _E2E_PORT + 20
_TAIL_NS = "relay/eog"


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_fetch_through_the_relay_keeps_the_publishers_end(use_quic):
    # d22: the publisher's FETCH_OK ends at each track's trailing End of
    # Group, (2, 4); its fetch stream carries Objects 0..3 only.
    port = _TAIL_PORT + (not use_quic)
    relay._tracks.clear()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=22)
    handle = await server.serve()

    async def on_fetch(session, msg):
        session.fetch_ok(request_id=msg.request_id, end_of_track=1,
                         largest_group_id=2, largest_object_id=5)
        await session.serve_fetch(msg.request_id, [
            FetchObject(group_id=g, subgroup_id=0, object_id=o,
                        publisher_priority=128, payload=b"p")
            for g in range(3) for o in range(4)])

    try:
        async with contextlib.AsyncExitStack() as stack:
            pub_client = MOQTClient("localhost", port, path="/",
                                    use_quic=use_quic, verify_tls=False,
                                    supported_drafts=22)
            pub_client.register_handler(MOQTMessageType.FETCH, on_fetch)
            pub = await stack.enter_async_context(pub_client.connect())
            await pub.client_session_init()
            await pub.publish_namespace(namespace=_TAIL_NS, parameters={},
                                        wait_response=True)
            rx = await stack.enter_async_context(MOQTClient(
                "localhost", port, path="/", use_quic=use_quic,
                verify_tls=False, supported_drafts=22).connect())
            await rx.client_session_init()
            got = {}
            rx.on_fetch_object = lambda obj, _n, _ts, rid: got.setdefault(
                rid, []).append((obj.group_id, obj.object_id))
            for name in ("video", "audio"):
                ok = await asyncio.wait_for(rx.fetch(
                    _TAIL_NS, name, start_group=0, start_object=0,
                    end_group=2, end_object=0, wait_response=True), 10)
                assert await rx.await_fetch_done(ok.request_id, timeout=8)
                assert (ok.largest_group_id, ok.largest_object_id) == (
                    2, 5), name
                assert got.get(ok.request_id) == [
                    (g, o) for g in range(3) for o in range(4)], name
            assert rx._close_err is None
    finally:
        handle.close()
        relay._tracks.clear()


# -- a served FETCH parked on its stream budget, then cancelled ------------

_PARK_PORT = 28200
_PARK_NS = "relay/parked"
# The relay's per-stream budget, and cached objects well past it.
_PARK_BUDGET = 64 << 10
_PARK_OBJECTS = 30
_PARK_SIZE = 40_000


class _Big(PublishedTrack):
    """_PARK_OBJECTS objects of _PARK_SIZE bytes in group 0, written once."""

    written = False

    async def generate(self, session, track_alias):
        if self.written:
            return
        self.written = True
        sid = await session.open_uni_stream()
        hdr = SubgroupHeader(track_alias=track_alias, group_id=0,
                             subgroup_id=0, publisher_priority=128,
                             extensions_present=True, prof=session._profile)
        session.stream_write(sid, hdr.serialize().data)
        for oid in range(_PARK_OBJECTS):
            await session.stream_write_drain(sid, hdr.next_object(
                payload=bytes([oid]) * _PARK_SIZE, extensions=None,
                object_id=oid).data)
        session.stream_fin(sid)


_PARK_SIGNALS = ("cancel", "stop-sending")


@requires_certs
@pytest.mark.parametrize("draft", [16, 22])
@pytest.mark.parametrize("signal", _PARK_SIGNALS)
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_fetch_parked_on_its_budget_returns_once_cancelled(
        draft, signal, use_quic, monkeypatch, caplog):
    # The relay's FETCH stream waits on its per-stream budget; cancelled
    # (FETCH_CANCEL, its request stream reset, or STOP_SENDING on its
    # data stream), the serving handler returns and the session carries
    # on.
    served, finished, received = [], [], []
    real_on_fetch = relay._on_fetch

    async def _on_fetch(session, msg):
        # Once the subscriber has an object, the FETCH stream reads as
        # over its budget until the session forgets it, as if the
        # subscriber never read again.
        quic, rid = session._quic, msg.request_id
        real = quic.tx_data_ring_used

        def used(sid):
            n = real(sid)
            if (received
                    and sid == (session._served_fetch_streams or {}).get(rid)):
                return max(n, _PARK_BUDGET + 1)
            return n
        if not served:
            monkeypatch.setattr(quic, "tx_data_ring_used", used)
        served.append((session, rid))
        try:
            await real_on_fetch(session, msg)
        finally:
            finished.append(rid)

    monkeypatch.setattr(relay, "_on_fetch", _on_fetch)
    port = (_PARK_PORT + 6 * (draft == 22) + 2 * _PARK_SIGNALS.index(signal)
            + (not use_quic))
    relay._tracks.clear()
    relay._announced.clear()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft,
                                 tx_max_inflight_bytes=_PARK_BUDGET)
    handle = await server.serve()
    try:
        async with contextlib.AsyncExitStack() as stack:
            async def connect(**kw):
                client = MOQTClient("localhost", port, path="/",
                                    use_quic=use_quic, verify_tls=False,
                                    supported_drafts=draft, **kw)
                s = await stack.enter_async_context(client.connect())
                await s.client_session_init()
                return s

            pub = await connect()
            track = _Big(pub, namespace=_PARK_NS, trackname="big")
            await track.publish(publish_track=True, forward=1)
            key = (relay._ns_tuple(_PARK_NS), b"big")
            want = (0, _PARK_OBJECTS - 1)
            for _ in range(250):
                t = relay._tracks.get(key)
                if t is not None and t.largest == want:
                    break
                await asyncio.sleep(0.02)
            assert relay._tracks[key].largest == want
            rx = await connect()
            req = rx.fetch(_PARK_NS, "big", start_group=0, start_object=0,
                           end_group=0, end_object=_PARK_OBJECTS,
                           on_object=lambda o, *_: received.append(
                               o.object_id))

            def parked():
                if not served:
                    return False
                down, rid = served[0]
                sid = (down._served_fetch_streams or {}).get(rid)
                return (sid is not None and down._quic.tx_data_ring_used(sid)
                        > _PARK_BUDGET)
            for _ in range(250):
                if parked() and received:
                    break
                await asyncio.sleep(0.02)
            assert parked()
            down, rid = served[0]
            assert rid == req.request_id and not finished
            assert 0 < len(received) < _PARK_OBJECTS
            if signal == "cancel":
                assert rx.cancel_fetch(req.request_id)
            else:
                rx.stream_stop_sending(down._served_fetch_streams[rid],
                                       StreamResetCode.CANCELLED)
            for _ in range(250):
                if finished:
                    break
                await asyncio.sleep(0.02)
            assert finished == [rid]
            got = []
            ok = await asyncio.wait_for(rx.fetch(
                _PARK_NS, "big", start_group=0, start_object=0, end_group=0,
                end_object=3, wait_response=True,
                on_object=lambda o, _n, _ts, _r: got.append(o.object_id)), 10)
            assert await rx.await_fetch_done(ok.request_id, timeout=10)
            assert got == [0, 1, 2]
            assert rx._close_err is None and down._close_err is None
    finally:
        handle.close()
        relay._tracks.clear()
        relay._announced.clear()
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


# -- a FETCH served from upstream, cancelled while upstream holds it -------

_HELD_PORT = 28230
_HELD_CASES = [(16, "cancel"), (22, "cancel"), (22, "reset")]


@requires_certs
@pytest.mark.parametrize("draft,signal", _HELD_CASES,
                         ids=[f"{s}-{d}" for d, s in _HELD_CASES])
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_cancelled_fetch_cancels_its_upstream_fetch(
        draft, signal, use_quic, monkeypatch, caplog):
    # Two FETCHes the relay forwards to a publisher that never answers;
    # the subscriber cancels one (FETCH_CANCEL at d16, its request stream
    # terminated from d18): the relay's upstream FETCH for it is cancelled
    # and the other's only once that one is cancelled too.
    asked, cancelled, finished = [], [], []
    real_on_fetch = relay._on_fetch

    async def _on_fetch(session, msg):
        try:
            await real_on_fetch(session, msg)
        finally:
            finished.append(msg.request_id)

    async def _held(session, msg):
        asked.append((msg.track_name, msg.request_id))
        session.register_request_cancel_handler(
            msg.request_id, lambda rid: cancelled.append(rid))

    monkeypatch.setattr(relay, "_on_fetch", _on_fetch)
    port = _HELD_PORT + 2 * _HELD_CASES.index((draft, signal)) + (
        not use_quic)
    relay._tracks.clear()
    relay._announced.clear()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    try:
        async with contextlib.AsyncExitStack() as stack:
            sessions = []
            for _ in range(2):
                client = MOQTClient("localhost", port, path="/",
                                    use_quic=use_quic, verify_tls=False,
                                    supported_drafts=draft)
                s = await stack.enter_async_context(client.connect())
                await s.client_session_init()
                sessions.append(s)
            pub, rx = sessions
            pub.register_handler(MOQTMessageType.FETCH, _held)
            await pub.publish_namespace(namespace=_NS, wait_response=True)
            reqs = [rx.fetch(_NS, name, start_group=0, start_object=0,
                             end_group=0, end_object=1)
                    for name in ("cat-a", "cat-b")]
            for _ in range(250):
                if len(asked) == len(reqs):
                    break
                await asyncio.sleep(0.02)
            assert sorted(n for n, _ in asked) == [b"cat-a", b"cat-b"]
            up = dict(asked)
            if signal == "cancel":
                assert rx.cancel_fetch(reqs[0].request_id)
            else:
                sid = rx._bidi_streams[reqs[0].request_id]
                rx.stream_reset(sid, StreamResetCode.CANCELLED)
                rx.stream_stop_sending(sid, StreamResetCode.CANCELLED)
            for _ in range(250):
                if cancelled and finished:
                    break
                await asyncio.sleep(0.02)
            assert cancelled == [up[b"cat-a"]]
            assert finished == [reqs[0].request_id]
            await asyncio.sleep(0.2)
            assert cancelled == [up[b"cat-a"]]
            assert len(relay._fetch_sinks) == 1
            assert rx.cancel_fetch(reqs[1].request_id)
            for _ in range(250):
                if len(cancelled) == 2 and len(finished) == 2:
                    break
                await asyncio.sleep(0.02)
            assert cancelled == [up[b"cat-a"], up[b"cat-b"]]
            assert not relay._fetch_sinks
            assert pub._close_err is None and rx._close_err is None
    finally:
        handle.close()
        relay._tracks.clear()
        relay._announced.clear()
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


# -- FETCH streams below a session's live streams --------------------------

_BAND_PORT = 28250
_BAND_NS = "relay/banded"
_BAND_TRACKS = ("video", "audio")


class _Live(PublishedTrack):
    """A subgroup of 4 objects every 50 ms while forwarding."""

    async def generate(self, session, track_alias):
        sub = self._sub_for(session)
        group = 0
        while not sub.done and relay._session_live(session):
            await asyncio.sleep(0.05)
            group += 1
            if not sub.forward:
                continue
            try:
                sid = await session.open_uni_stream()
                hdr = SubgroupHeader(track_alias=track_alias, group_id=group,
                                     subgroup_id=0, publisher_priority=128,
                                     extensions_present=True,
                                     prof=session._profile)
                session.stream_write(sid, hdr.serialize().data)
                for oid in range(4):
                    await session.stream_write_drain(
                        sid, hdr.next_object(payload=b"x" * 200,
                                             extensions=None,
                                             object_id=oid).data,
                        end_stream=oid == 3)
            except Exception:
                return


@requires_certs
@pytest.mark.parametrize("draft", [18, 22])
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_served_fetch_is_banded_below_the_live_tracks(
        draft, use_quic, monkeypatch):
    # A subscriber of two live tracks FETCHes cached objects of one: every
    # band the relay gives its FETCH stream is less urgent than every band
    # it gives the live streams on that session while the FETCH runs.
    seen, window, fetch_sids = [], [], set()
    orig_open = _MOQTSessionMixin.open_uni_stream
    orig_nowait = _MOQTSessionMixin.open_uni_stream_nowait
    orig_set = _MOQTSessionMixin.set_stream_priority

    async def spy_open(self, *args, priority=None, **kw):
        sid = await orig_open(self, *args, priority=priority, **kw)
        seen.append((self, sid, priority))
        return sid

    def spy_nowait(self, *args, priority=None, **kw):
        seen.append((self, None, priority))
        return orig_nowait(self, *args, priority=priority, **kw)

    def spy_set(self, stream_id, priority):
        seen.append((self, stream_id, priority))
        return orig_set(self, stream_id, priority)
    monkeypatch.setattr(_MOQTSessionMixin, "open_uni_stream", spy_open)
    monkeypatch.setattr(_MOQTSessionMixin, "open_uni_stream_nowait",
                        spy_nowait)
    monkeypatch.setattr(_MOQTSessionMixin, "set_stream_priority", spy_set)
    real_on_fetch = relay._on_fetch

    async def _on_fetch(session, msg):
        write = session.stream_write_drain

        async def paced(sid, data, end_stream=False, **kw):
            if sid in (session._served_fetch_streams or {}).values():
                fetch_sids.add(sid)
                await asyncio.sleep(0.05)
            return await write(sid, data, end_stream=end_stream, **kw)
        session.stream_write_drain = paced
        window.append((session, len(seen)))
        await real_on_fetch(session, msg)
        window.append((session, len(seen)))

    monkeypatch.setattr(relay, "_on_fetch", _on_fetch)
    port = _BAND_PORT + 2 * (draft == 22) + (not use_quic)
    relay._tracks.clear()
    relay._announced.clear()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    got = {n: set() for n in _BAND_TRACKS}
    try:
        async with contextlib.AsyncExitStack() as stack:
            sessions = []
            for _ in range(2):
                client = MOQTClient("localhost", port, path="/",
                                    use_quic=use_quic, verify_tls=False,
                                    supported_drafts=draft)
                s = await stack.enter_async_context(client.connect())
                await s.client_session_init()
                sessions.append(s)
            pub, rx = sessions
            for name in _BAND_TRACKS:
                await _Live(pub, namespace=_BAND_NS, trackname=name).publish(
                    publish_track=True, forward=1)
            await until_published(_BAND_NS, _BAND_TRACKS)
            for name in _BAND_TRACKS:
                await SubscribedTrack(
                    rx, _BAND_NS, name,
                    on_object=lambda m, _s, _t, g, _sg, n=name:
                        got[n].add(g)).subscribe(timeout=8.0)
            for _ in range(250):
                if all(len(g) >= 4 for g in got.values()):
                    break
                await asyncio.sleep(0.02)
            assert all(len(g) >= 4 for g in got.values()), got
            first = sorted(got["video"])[1]
            fetched = []
            ok = await asyncio.wait_for(rx.fetch(
                _BAND_NS, "video", start_group=first, start_object=0,
                end_group=first, end_object=4, wait_response=True,
                on_object=lambda o, *_: fetched.append(o.object_id)), 10)
            assert await rx.await_fetch_done(ok.request_id, timeout=10)
            assert fetched == [0, 1, 2, 3]
    finally:
        handle.close()
        relay._tracks.clear()
        relay._announced.clear()
    (down, start), (_, end) = window
    mine = [(sid, band) for s, sid, band in seen[start:end]
            if s is down and band is not None
            and band >= STREAM_BAND_DATA_FLOOR]
    fetch_bands = [b for sid, b in mine if sid in fetch_sids]
    live_bands = [b for sid, b in mine if sid not in fetch_sids]
    assert fetch_bands and live_bands, (fetch_bands, live_bands)
    assert max(live_bands) < min(fetch_bands), (live_bands, fetch_bands)
