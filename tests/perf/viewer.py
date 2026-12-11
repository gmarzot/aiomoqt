#!/usr/bin/env python3
"""Viewers for run.py: one JSON line per viewer, measured on its first track.

viewer.py URL FIRST COUNT JOIN_AT JOIN_PER_S FROM UNTIL TRACKS GROUP

Viewer n joins at JOIN_AT + n / JOIN_PER_S. Objects sent between FROM and
UNTIL count (wall clock seconds); GROUP is the objects per group.
"""
import asyncio
import json
import logging
import sys
import time

from aiomoqt.client import MOQTClient
from aiomoqt.track import SubscribedTrack
from aiomoqt.types import FilterType, ParamType
from aiomoqt.utils.stats import send_time_us
from aiomoqt.utils.url import parse_relay_url

_NS = "perf"
_SAMPLES = 20_000       # latencies kept per viewer
ON_TIME_MS = 500        # the latency target: later is as good as lost


class Viewer:
    def __init__(self, n, window, group):
        self.n = n
        self.lo, self.hi = (int(t * 1e6) for t in window)
        self.group = group
        self.track = None
        self.joined = self.first = None
        self.lat = []                   # ms, in arrival order
        self.bytes = 0
        self.on_time = 0                # bytes within ON_TIME_MS
        self.seen = [None, None]        # first and last location in the window
        self.error = None

    def on_object(self, msg, size, recv_us, group_id=None, subgroup_id=None,
                  *_args, **_kw):
        if not size or getattr(msg, "status", None) not in (None, 0):
            return
        if self.first is None:
            self.first = time.monotonic()
        sent = send_time_us(msg.extensions, self.track.timing, group_id,
                            msg.object_id)
        if sent is None or not self.lo <= sent < self.hi:
            return
        lat = (recv_us - sent) / 1000
        self.lat.append(lat)
        self.bytes += size
        if lat <= ON_TIME_MS:
            self.on_time += size
        at = group_id * self.group + msg.object_id
        first, last = self.seen
        self.seen = [at if first is None else min(first, at),
                     at if last is None else max(last, at)]

    async def run(self, url, at, tracks, until):
        await asyncio.sleep(max(at - time.time(), 0))
        self.joined = time.monotonic()
        try:
            async with MOQTClient(
                    url.host, url.port, path=url.path or "",
                    use_quic=url.use_quic, verify_tls=False,
                    supported_drafts=18).connect() as session:
                await session.client_session_init()
                for i, name in enumerate(tracks):
                    track = SubscribedTrack(
                        session, _NS, trackname=name,
                        on_object=self.on_object if i == 0 else _ignore)
                    if i == 0:
                        self.track = track
                    # A viewer with no delivery timeout would be ended, not
                    # shed, once it falls behind.
                    await track.subscribe(
                        timeout=10, filter_type=FilterType.LATEST_OBJECT,
                        parameters={ParamType.DELIVERY_TIMEOUT: 5000})
                while time.time() < until and session._close_err is None:
                    await asyncio.sleep(0.1)
                if session._close_err is not None:
                    self.error = f"closed: {session._close_err}"
        except Exception as e:
            self.error = f"{type(e).__name__}: {e}"

    def result(self):
        lat, (first, last) = self.lat, self.seen
        out = dict(n=self.n, error=self.error, objects=len(lat), first=first,
                   last=last, bytes=self.bytes, on_time=self.on_time)
        if self.first is not None:
            out["ttfb_ms"] = (self.first - self.joined) * 1000
        if len(lat) > 1:
            out["jitter_ms"] = (sum(abs(b - a) for a, b in zip(lat, lat[1:]))
                                / (len(lat) - 1))
        lat = sorted(lat)
        step = max(len(lat) / _SAMPLES, 1)
        out["lat"] = [round(lat[int(i * step)], 3)
                      for i in range(int(len(lat) / step))]
        return out


def _ignore(*_args, **_kw):
    pass


async def main(url, first, count, at, per_s, lo, hi, tracks, group):
    viewers = [Viewer(n, (float(lo), float(hi)), int(group))
               for n in range(int(first), int(first) + int(count))]
    # Late objects of the window still arrive after it.
    await asyncio.gather(*(
        v.run(parse_relay_url(url), float(at) + v.n / float(per_s),
              tracks.split(","), float(hi) + 6) for v in viewers))
    for v in viewers:
        print(json.dumps(v.result()), flush=True)


if __name__ == "__main__":
    logging.disable(logging.WARNING)
    asyncio.run(main(*sys.argv[1:]))
