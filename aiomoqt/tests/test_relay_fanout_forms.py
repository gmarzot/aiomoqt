"""aiomoqt-relay --fanout on publishers' real group ends: a group's End of
Group marker or bare FIN arrives with the next group's first object, and
subscribers still form a fanout for that group. With fanout off, the lanes
hold what they always held."""
import asyncio
import contextlib
from types import SimpleNamespace

import pytest

from aiomoqt import subgroup_fanout
from aiomoqt.context import profile_for
from aiomoqt.messages.data import ObjectHeader, SubgroupHeader
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.track import PublishedTrack
from aiomoqt.types import ForwardingPreference, ObjectStatus
from aiomoqt.utils.buffer import Buffer

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._relay_wait import until_published
from aiomoqt.tests.test_relay_fanout import (
    _Capture, _FakeTransport, _FakeViewer, _NoDestSet,
    _payload, _session, _settle, _TRANSPORTS, fake_relay, needs_fanout)

pytestmark = requires_certs

_ = fake_relay
_BASE_PORT = 27900
_EOG = ObjectStatus.END_OF_GROUP
# How a group ends: "eog" marker after the last object (pub_media), "eog+"
# marker in the same burst as the last object, "fin" bare FIN with the
# last object (moq2ts).
_ENDS = ("eog", "eog+", "fin")


@pytest.fixture(autouse=True)
def fanout_running(monkeypatch):
    monkeypatch.setattr(relay, "_fanout_paused", False)


def _parse(raw, draft=18):
    """(group, [(object id, status, payload), ...]) of a subgroup stream."""
    prof = profile_for(draft)
    buf = Buffer(data=bytes(raw))
    kind = buf.pull_uint_vi64() if prof.vi64 else buf.pull_uint_var()
    hdr = SubgroupHeader.deserialize(buf, kind, prof=prof)
    out, prev = [], None
    while buf.tell() < len(raw):
        obj = ObjectHeader(object_id=0)
        obj.deserialize_into(buf, len(raw), hdr.extensions_present, prev,
                             prof.vi64)
        prev = obj.object_id
        out.append((obj.object_id, obj.status, bytes(obj.payload)))
    return hdr.group_id, out


def _want(name, end, groups, objects):
    """What a viewer must get: each group's objects, then its marker."""
    want = []
    for gid in range(groups):
        objs = [(oid, ObjectStatus.NORMAL, _payload(name, gid, oid))
                for oid in range(objects)]
        if end != "fin":
            objs.append((objects, _EOG, b""))
        want.append((gid, objs))
    return want


def _msg(gid, oid, payload=b"", status=None):
    return SimpleNamespace(group_id=gid, object_id=oid, payload=payload,
                           extensions=None, publisher_priority=100,
                           status=status, stream_flags=(oid == 0, False,
                                                        False))


def _obj(track, gid, oid):
    p = _payload("v", gid, oid)
    track.on_object(_msg(gid, oid, p), len(p), 0, gid, 0)


def _end(track, gid, oid):
    track.on_object(_msg(gid, oid, status=_EOG), 0, 0, gid, 0)


async def _burst_feed(track, viewers, end, groups=6, objects=5,
                      between=None, lanes_only=()):
    """Each group's end in one burst with the next group's first object:
    the forward loop takes them in one pass. The groups in `lanes_only`
    go by lane, fanout paused until their end."""
    for gid in range(groups):
        if gid in lanes_only:
            relay._fanout_paused = True
        for oid in range(objects):
            last = oid == objects - 1
            _obj(track, gid, oid)
            if last and end in ("eog+", "fin"):
                # The last object and the end arrive together.
                break
            await _settle()
            if between is not None:
                between(gid, oid)
            for v in viewers:
                v.tick()
        if gid in lanes_only:
            relay._fanout_paused = False
        if end != "fin":
            _end(track, gid, objects)
        track.on_stream_end(gid, 0)
    await _settle(50)


def _lanes_at_first(monkeypatch, track):
    """Per group from 1, what each lane holds when its first object is
    offered: [(group, object id, status), ...]."""
    seen: dict = {}
    real = relay._RelayLane.offer

    def offer(lane, item):
        if (lane.track is track and item[0].__class__ is not str
                and item[0] > 0 and item[5] == 0):
            seen.setdefault(item[0], []).append(
                [(it[0], it[5], it[9]) for it in lane.items])
        return real(lane, item)
    monkeypatch.setattr(relay._RelayLane, "offer", offer)
    return seen


def _joins(monkeypatch):
    """(id(track), group) -> viewers that joined its fanout."""
    joined: dict = {}
    real = relay._RelayedTrack._fanout_add

    def add(self, fo, d, lane, skey, entry):
        ok = real(self, fo, d, lane, skey, entry)
        if ok:
            joined.setdefault((id(self), skey[1]), set()).add(id(d.session))
        return ok
    monkeypatch.setattr(relay._RelayedTrack, "_fanout_add", add)
    return joined


def _check_streams(viewers, end, groups, objects):
    want = _want("v", end, groups, objects)
    for v in viewers:
        streams = v.streams()
        assert [how for _d, how in streams] == ["fin"] * groups, streams
        assert [_parse(data) for data, _how in streams] == want


def _tail(gid, end, objects):
    """What a lane held at group `gid`'s first object with fanout off."""
    marker = [] if end == "fin" else [(gid - 1, objects, _EOG)]
    last = [] if end == "eog" else [(gid - 1, objects - 1, None)]
    return last + marker + [(gid - 1, None, "END")]


@needs_fanout
@pytest.mark.parametrize("end", _ENDS)
async def test_fanout_forms_when_a_group_ends_with_the_next_ones_start(
        end, fake_relay, monkeypatch):
    """Group 0 goes by lane: its end is still in the lanes at group 1's
    first object, unless written at once. Every later group forms."""
    groups, objects = 6, 5
    joined = _joins(monkeypatch)
    t = _FakeTransport()
    viewers = [_FakeViewer(t) for _ in range(3)]
    track = fake_relay(viewers)
    seen = _lanes_at_first(monkeypatch, track)
    await _burst_feed(track, viewers, end, groups, objects, lanes_only={0})
    everyone = {id(v) for v in viewers}
    formed = [g for g in range(groups) if joined.get((id(track), g))
              == everyone]
    assert formed == list(range(1, groups)), (formed, joined)
    # A tail in the burst is the previous group's, written before the
    # viewer joins; a member's lane holds nothing.
    held = [] if end == "eog" else _tail(1, end, objects)
    assert seen[1] == [held] * len(viewers), seen[1]
    for gid in range(2, groups):
        assert seen[gid] == [[]] * len(viewers), (gid, seen[gid])
    _check_streams(viewers, end, groups, objects)
    assert not track._fanouts and not track._fanout_members


@pytest.mark.parametrize("end", _ENDS)
@pytest.mark.parametrize("off", ["flag", "switch", "one viewer"])
async def test_fanout_off_lanes_hold_the_group_end_as_before(
        end, off, fake_relay, monkeypatch):
    """Fanout off, or on with a single viewer on the track: each lane holds
    its group end as without fanout."""
    groups, objects = 4, 5
    t = _FakeTransport()
    viewers = [_FakeViewer(t) for _ in range(1 if off == "one viewer" else 3)]
    if off == "flag":
        track = fake_relay(viewers, fanout=False)
    elif off == "one viewer":
        track = fake_relay(viewers, fanout=True)
    else:
        track = fake_relay(viewers, fanout=True)
        monkeypatch.setattr(subgroup_fanout, "DestSet", _NoDestSet)
        monkeypatch.setattr(relay, "_fanout_paused", True)
    seen = _lanes_at_first(monkeypatch, track)
    await _burst_feed(track, viewers, end, groups, objects)
    for gid in range(1, groups):
        assert seen[gid] == [_tail(gid, end, objects)] * len(viewers), (
            gid, seen[gid])
    assert not t.calls
    _check_streams(viewers, end, groups, objects)
    assert track._objects_out == len(viewers) * groups * (
        objects + (end != "fin"))


@needs_fanout
@pytest.mark.parametrize("end", _ENDS)
async def test_the_switch_off_mid_group_ends_the_fanout_cleanly(
        end, fake_relay, monkeypatch):
    groups, objects, at = 6, 8, (2, 3)
    joined = _joins(monkeypatch)
    t = _FakeTransport()
    viewers = [_FakeViewer(t) for _ in range(3)]
    track = fake_relay(viewers)
    monkeypatch.setattr(relay, "_tracks", {track.key: track})
    state = {}

    def between(gid, oid):
        if (gid, oid) == at:
            state["live"] = len(track._fanout_members)
            state["switch"] = relay._set_fanout(False)
            state["left"] = (len(track._fanouts), len(track._fanout_members))
            state["calls"] = len(t.calls)
    await _burst_feed(track, viewers, end, groups, objects, between)
    assert state["live"] == len(viewers), state
    assert state["switch"] == ("200 OK", {"fanout": False}), state
    assert state["left"] == (0, 0), state
    assert len(t.calls) == state["calls"], "fanout write after off"
    assert all(g <= at[0] for _k, g in joined)
    _check_streams(viewers, end, groups, objects)


# -- over raw QUIC and WebTransport: two tracks on one publisher session --

_GROUPS, _OBJECTS, _GAP = 8, 6, 0.01


class _Bursty(PublishedTrack):
    """Groups whose end goes out in one burst with the next group's first
    object: `end` "eog" (End of Group marker, then FIN) or "fin"."""

    def __init__(self, session, name, end, go):
        super().__init__(session, "forms/ns", name,
                         forwarding=ForwardingPreference.SUBGROUP)
        self.name, self.end, self.go = name, end, go

    async def generate(self, session, alias):
        await self.go.wait()
        prof = session._profile

        def header(gid):
            return SubgroupHeader(track_alias=alias, group_id=gid,
                                  subgroup_id=0, publisher_priority=100,
                                  extensions_present=True, prof=prof)

        def obj(hdr, gid, oid):
            return hdr.next_object(payload=_payload(self.name, gid, oid),
                                   object_id=oid).data
        sid, hdr = await session.open_uni_stream(), header(0)
        session.stream_write(sid, hdr.serialize().data + obj(hdr, 0, 0))
        for gid in range(_GROUPS):
            for oid in range(1, _OBJECTS - 1):
                await asyncio.sleep(_GAP)
                session.stream_write(sid, obj(hdr, gid, oid))
            await asyncio.sleep(_GAP)
            nxt = await session.open_uni_stream() if gid + 1 < _GROUPS \
                else None
            last = obj(hdr, gid, _OBJECTS - 1)
            if self.end == "eog":
                session.stream_write(sid, last)
                await asyncio.sleep(_GAP)
                last = b""
                tail = hdr.next_object(payload=b"", status=_EOG,
                                       object_id=_OBJECTS).data
            else:
                tail = b""
            # The end and the next group's first object, back to back.
            session.stream_write(sid, last + tail, end_stream=True)
            if nxt is not None:
                sid, hdr = nxt, header(gid + 1)
                session.stream_write(sid, hdr.serialize().data
                                     + obj(hdr, gid + 1, 0))


# Track names, each ending its groups that way.
_TRACKS = ("eog", "fin")


async def _forms_run(port, use_quic, viewers=3):
    """Both tracks through a relay to `viewers` viewers at draft 18.
    Returns (per viewer {track: parsed streams}, joins per track group)."""
    relay._announced.clear()
    relay._tracks.clear()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=[22, 18])
    handle = await server.serve()
    try:
        async with contextlib.AsyncExitStack() as stack:
            pub = await _session(stack, port, use_quic, 18)
            go = asyncio.Event()
            for name in _TRACKS:
                await _Bursty(pub, name, name, go).publish(
                    announce_namespace=False, publish_track=True)
            await until_published("forms/ns", list(_TRACKS))
            caps, subs = [], []
            for _ in range(viewers):
                rx = await _session(stack, port, use_quic, 18)
                caps.append(_Capture(rx))
                for name in _TRACKS:
                    subs.append(await rx.subscribe("forms/ns", name, forward=1,
                                                   wait_response=True))
            keys = {n: ((b"forms", b"ns"), n.encode()) for n in _TRACKS}
            tracks = {n: relay._tracks.get(k) for n, k in keys.items()}
            for _ in range(100):
                if all(t is not None and len(t.downstream) == viewers
                       for t in tracks.values()):
                    break
                await asyncio.sleep(0.02)
            go.set()
            want = _GROUPS * len(_TRACKS)
            for _ in range(500):
                if all(c.ended(want) for c in caps):
                    break
                await asyncio.sleep(0.02)
            views = []
            for c in caps:
                got = {n: [] for n in _TRACKS}
                for data, fin, code in c.data_streams():
                    assert fin and code is None, (data[:8], fin, code)
                    gid, objs = _parse(data)
                    name = objs[0][2].split(b":", 1)[0].decode()
                    got[name].append((gid, objs))
                views.append({n: sorted(v) for n, v in got.items()})
            return views, tracks
    finally:
        handle.close()
        relay._announced.clear()
        relay._tracks.clear()


@needs_fanout
@pytest.mark.asyncio
@_TRANSPORTS
async def test_two_tracks_form_fanouts_on_both_group_ends(use_quic,
                                                          monkeypatch):
    monkeypatch.setattr(relay, "_fanout", True)
    joined = _joins(monkeypatch)
    port = _BASE_PORT + 2 * (not use_quic)
    on, tracks = await _forms_run(port, use_quic)
    for view in on:
        for name in _TRACKS:
            assert view[name] == _want(name, name, _GROUPS, _OBJECTS), name
    for name, track in tracks.items():
        formed = [g for g in range(_GROUPS)
                  if len(joined.get((id(track), g), ())) == len(on)]
        # Timing on a shared host may leave a group or two to the lanes.
        assert len(formed) >= _GROUPS - 2, (name, formed)
    with monkeypatch.context() as m:
        m.setattr(relay, "_fanout", False)
        m.setattr(subgroup_fanout, "DestSet", _NoDestSet)
        off, _tracks = await _forms_run(port + 1, use_quic)
    assert off == on
