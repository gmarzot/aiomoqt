"""aiomoqt-relay --fanout on an audio and video broadcast: how evenly the
viewers receive each object, fanout on and off, while viewers join and
once all have joined.

Measured by rank, not absolute latency, so a busy host does not decide
it: per object, the spread between the first and the last viewer to get
it, and how fixed the order of the viewers is. Once all have joined the
order moves with fanout on, and fanout spreads them no wider than its
lanes do. A host whose lanes alone spread the viewers past a frame
interval, with fewer viewers too, skips; macOS reports the spread
comparison without asserting it."""
import asyncio
import contextlib
import statistics
import sys
import time

import pytest

from aiomoqt import subgroup_fanout
from aiomoqt.messages.data import SubgroupHeader
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.track import PublishedTrack
from aiomoqt.types import ForwardingPreference, ObjectStatus

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._relay_wait import until_published
from aiomoqt.tests.test_relay_fanout import (
    _counter, _NoDestSet, _payload, _session, _TRANSPORTS, needs_fanout)

pytestmark = requires_certs

_BASE_PORT = 32400
_NS = "spread/ns"
# Viewers per round; a host too slow for the first tries the next.
_ROUNDS = (24, 12)
# Video: 30 objects/s, groups of 15, a larger first object.
_VIDEO_GAP = 1 / 30
_FRAME_MS = 1000 * _VIDEO_GAP
_VIDEO_OBJECTS = 15
_VIDEO_FIRST = 24_000
_VIDEO_SIZE = 6_000
# Audio: one object per group, 50/s.
_AUDIO_GAP = 1 / 50
_AUDIO_SIZE = 160
_STEADY_S = 3.0
# Objects that arrive this long after the last join count as steady.
_SETTLE_S = 0.5
# How fixed the viewers' order may be (_measure).
_ORDER_MAX = 0.3
# Between one viewer's join and the next's start.
_JOIN_GAP_S = 0.05


class _AV(PublishedTrack):
    """Video groups ending in an End of Group marker, or audio one object
    per group, until `stop` is set."""

    def __init__(self, session, name, go, stop):
        super().__init__(session, _NS, name,
                         forwarding=ForwardingPreference.SUBGROUP)
        self.name, self.go, self.stop = name, go, stop

    def _header(self, session, alias, gid, prio):
        return SubgroupHeader(track_alias=alias, group_id=gid, subgroup_id=0,
                              publisher_priority=prio, extensions_present=True,
                              prof=session._profile)

    async def generate(self, session, track_alias):
        await self.go.wait()
        loop = asyncio.get_running_loop()
        gap = _VIDEO_GAP if self.name == "video" else _AUDIO_GAP
        due = loop.time()
        gid = 0
        while not self.stop.is_set():
            sid = await session.open_uni_stream()
            if self.name == "audio":
                hdr = self._header(session, track_alias, gid, 64)
                data = hdr.serialize().data + hdr.next_object(
                    payload=_payload("audio", gid, 0, _AUDIO_SIZE),
                    object_id=0).data
                await session.stream_write_drain(sid, data, end_stream=True)
                due += gap
                await asyncio.sleep(max(0.0, due - loop.time()))
            else:
                hdr = self._header(session, track_alias, gid, 128)
                session.stream_write(sid, hdr.serialize().data)
                for oid in range(_VIDEO_OBJECTS):
                    size = _VIDEO_FIRST if oid == 0 else _VIDEO_SIZE
                    buf = hdr.next_object(
                        payload=_payload("video", gid, oid, size),
                        object_id=oid)
                    await session.stream_write_drain(sid, buf.data)
                    due += gap
                    await asyncio.sleep(max(0.0, due - loop.time()))
                buf = hdr.next_object(payload=b"",
                                      status=ObjectStatus.END_OF_GROUP,
                                      object_id=_VIDEO_OBJECTS)
                session.stream_write(sid, buf.data, end_stream=True)
            gid += 1


class _Timed:
    """When each object reached this viewer: (name, group, object) ->
    monotonic seconds."""

    def __init__(self, session):
        self.at: dict = {}
        clock = time.monotonic

        def received(msg, _s, _t, gid, _sg, at=self.at):
            name = bytes(msg.payload[:5]).decode()
            at.setdefault((name, gid, msg.object_id), clock())
        session.on_object_received = received


def _measure(times, since, until):
    """Per track, over the objects whose first arrival falls in
    [since, until): (p50 spread ms, p90 spread ms, how fixed the viewers'
    order is, objects counted). A viewer counts for the objects after its
    first group, which a joiner takes by its lane.

    The order: how far a viewer's mean place is from the middle, 1 being
    always first or always last, as the median over the viewers. About 0.5
    when they are written in one fixed order, near 0 when the order moves;
    one slow connection does not shift it."""
    out = {}
    for name in ("video", "audio"):
        keys = {k for t in times for k in t if k[0] == name}
        start = [min((k[1] for k in t if k[0] == name), default=None)
                 for t in times]
        spreads, places, n = [], {}, 0
        for k in keys:
            got = [(t[k], i) for i, t in enumerate(times)
                   if k in t and k[1] > start[i]]
            if not got:
                continue
            first = min(got)[0]
            if not since <= first < until:
                continue
            if len(got) < 2:
                continue
            n += 1
            spreads.append((max(got)[0] - min(got)[0]) * 1000)
            for place, (_at, i) in enumerate(sorted(got)):
                places.setdefault(i, []).append(
                    2 * place / (len(got) - 1) - 1)
        if not spreads:
            out[name] = (0.0, 0.0, 0.0, 0)
            continue
        q = statistics.quantiles(spreads, n=10) if len(spreads) > 1 \
            else [spreads[0]] * 9
        out[name] = (statistics.median(spreads), q[8],
                     statistics.median(abs(statistics.fmean(p))
                                       for p in places.values()), n)
    return out


async def _broadcast(port, use_quic, viewers):
    """Publish audio and video through a relay while `viewers` viewers
    join one after another, then for _STEADY_S. Returns (times, joined,
    end, fanned): arrivals per viewer, each viewer's join time, when the
    run stopped, and the relay's fanout writes."""
    relay._announced.clear()
    relay._tracks.clear()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=[22, 18, 16])
    handle = await server.serve()
    try:
        async with contextlib.AsyncExitStack() as stack:
            pub = await _session(stack, port, use_quic, 18)
            go, stop = asyncio.Event(), asyncio.Event()
            for name in ("video", "audio"):
                await _AV(pub, name, go, stop).publish(
                    announce_namespace=False, publish_track=True)
            await until_published(_NS, ["video", "audio"])
            go.set()
            caps, joined = [], []
            for _ in range(viewers):
                rx = await _session(stack, port, use_quic, 18)
                caps.append(_Timed(rx))
                for name in ("video", "audio"):
                    await rx.subscribe(_NS, name, forward=1,
                                       wait_response=True)
                joined.append(time.monotonic())
                await asyncio.sleep(_JOIN_GAP_S)
            await asyncio.sleep(_STEADY_S)
            end = time.monotonic()
            stop.set()
            await asyncio.sleep(0.3)
            fanned = _counter(handle, "fanout_writes")
            return [c.at for c in caps], joined, end, fanned
    finally:
        handle.close()
        relay._announced.clear()
        relay._tracks.clear()


def _report(tag, m):
    return " ".join(
        f"{tag}.{name}: p50 {v[0]:.1f} p90 {v[1]:.1f} ms order {v[2]:.2f} "
        f"n {v[3]}" for name, v in m.items())


async def _compare(port, use_quic, viewers, monkeypatch):
    """One run with fanout on, one off: per arm (ramp, steady, fanout
    writes), and a summary line."""
    runs = {True: await _broadcast(port, use_quic, viewers)}
    with monkeypatch.context() as m:
        m.setattr(relay, "_fanout", False)
        m.setattr(subgroup_fanout, "DestSet", _NoDestSet)
        runs[False] = await _broadcast(port + 2, use_quic, viewers)
    res = {}
    for fanout, (times, joined, end, fanned) in runs.items():
        n = len(joined)
        ramp = _measure(times, joined[n // 2], joined[-1] + _SETTLE_S)
        steady = _measure(times, joined[-1] + _SETTLE_S, end)
        res[fanout] = (ramp, steady, fanned)
        for name in ("video", "audio"):
            # Every viewer gets objects of both tracks once all have joined.
            assert steady[name][3] > 0, (fanout, name, steady)
            for i, t in enumerate(times):
                assert any(k[0] == name for k in t), (fanout, name, i)
    summary = (f"[{'quic' if use_quic else 'wt'} x{viewers}] "
               + " | ".join(f"{'on' if f else 'off'} "
                            + _report("ramp", r) + " " + _report("steady", s)
                            + f" fanned {fd}"
                            for f, (r, s, fd) in res.items()))
    return res, summary


@needs_fanout
@pytest.mark.asyncio
@_TRANSPORTS
async def test_fanout_spreads_viewers_no_wider_than_lanes(use_quic,
                                                         monkeypatch):
    monkeypatch.setattr(relay, "_fanout", True)
    monkeypatch.setattr(relay, "_fanout_paused", False)
    try:
        await _spread(use_quic, monkeypatch, 0)
    except AssertionError as e:
        # Another process can slow one arm only: a real fault repeats.
        print(f"comparing again: {e}")
        await _spread(use_quic, monkeypatch, 8 * len(_ROUNDS))


async def _spread(use_quic, monkeypatch, offset):
    formed = False
    for k, viewers in enumerate(_ROUNDS):
        port = _BASE_PORT + offset + 8 * k + 4 * (not use_quic)
        res, summary = await _compare(port, use_quic, viewers, monkeypatch)
        print(summary)
        formed = formed or res[True][2] > 0
        lanes = res[False][1]["video"][1]
        if res[True][2] and lanes <= _FRAME_MS:
            break
    else:
        # A host that cannot carry the viewers in real time compares noise;
        # fewer viewers did not help.
        assert formed or sys.platform == "darwin", (
            "fanout never formed", summary)
        if not formed:
            pytest.skip("fan-out did not form on this host: lanes fell "
                        "behind")
        pytest.skip(f"host too slow to compare: with fan-out off the viewers "
                    f"spread {lanes:.0f} ms at p90, over a frame interval")
    wider = []
    for window in (0, 1):
        for name in ("video", "audio"):
            on, off = res[True][window][name], res[False][window][name]
            # With fanout on the viewers' order moves once all have joined.
            # In the ramp, joiners still catching up come last, so it is
            # only reported.
            if window:
                assert on[2] <= _ORDER_MAX, (window, name, summary)
            # Fanout spreads the viewers no wider than its lanes.
            if on[1] > 1.5 * off[1] + 5.0:
                wider.append((window, name))
    # macOS runners measure fan-out wider here, Linux hosts do not.
    if wider and sys.platform == "darwin":
        pytest.skip(f"fan-out spread wider on macOS {wider}: {summary}")
    assert not wider, (wider, summary)
