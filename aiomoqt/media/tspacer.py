"""An MPEG-TS file read at the pace of its PCR, as a live source sends it.

PcrTimeline places every packet of a buffer on its PCR clock: the PCRs
of one PID (the first program's PCR_PID, else the first PID carrying
one), unwrapped. A PCR flagged discontinuous, going back, or more than
`jump_s` off the time the last two PCRs' rate predicts starts a new
clock: the timeline goes on from the last PCR at that rate, so a clock
step costs no wall time. Packets between PCRs are placed at the rate of
the PCRs around them; packets before the first PCR at 0.

paced() yields the buffer in runs that end at each PCR packet, each when
the wall clock reaches its time. The bytes go out as they are: nothing
is dropped or re-stamped.
"""
from __future__ import annotations

import asyncio
import bisect
from typing import AsyncIterator, Iterator, List, Optional, Tuple

from .msfts import Psi, TS_PACKET

_WRAP = (1 << 33) * 300
_HZ = 27_000_000


def pcr_of(data, pos: int) -> Optional[int]:
    """The PCR of the packet at `pos` in 27 MHz ticks, or None."""
    if not data[pos + 3] & 0x20 or data[pos + 4] < 7 or not data[pos + 5] & 0x10:
        return None
    b = data[pos + 6:pos + 12]
    return ((b[0] << 25 | b[1] << 17 | b[2] << 9 | b[3] << 1 | b[4] >> 7) * 300
            + ((b[4] & 1) << 8 | b[5]))


class PcrTimeline:
    """Seconds of each packet of `data` (whole 188-byte packets) on its
    PCR clock. `points` holds (packet index, seconds) per PCR used;
    `steps` the packet indexes where a new clock started."""

    def __init__(self, data, pcr_pid: Optional[int] = None,
                 jump_s: float = 1.0):
        self.data = data
        self.packets = len(data) // TS_PACKET
        self.pcr_pid = pcr_pid if pcr_pid is not None else self._pcr_pid()
        self.points: List[Tuple[int, float]] = []
        self.steps: List[int] = []
        self._place(int(jump_s * _HZ))
        self._idx = [i for i, _ in self.points]

    def _pcr_pid(self) -> Optional[int]:
        psi = Psi()
        data = self.data
        first = None
        for i in range(self.packets):
            pos = i * TS_PACKET
            pid = ((data[pos + 1] & 0x1F) << 8) | data[pos + 2]
            if pid == 0 or pid == psi.pmt_pid:
                psi.feed(data, pos, pid, data[pos + 1] & 0x40)
                if psi.pcr_pid is not None:
                    return psi.pcr_pid
            elif first is None and pcr_of(data, pos) is not None:
                first = pid
        return first

    def _place(self, jump: int) -> None:
        data = self.data
        want = self.pcr_pid
        if want is None:
            return
        base = 0          # added to the raw PCR: wraps and clock steps
        last = None       # (unwrapped ticks, packet index)
        rate = None       # ticks per packet
        origin = None
        for i in range(self.packets):
            pos = i * TS_PACKET
            if ((data[pos + 1] & 0x1F) << 8) | data[pos + 2] != want:
                continue
            raw = pcr_of(data, pos)
            if raw is None:
                continue
            ticks = raw + base
            if last is not None:
                prev, at = last
                if ticks < prev - _WRAP // 2:
                    base += _WRAP
                    ticks += _WRAP
                expect = prev + (i - at) * rate if rate else None
                if (data[pos + 5] & 0x80 or ticks < prev
                        or (expect is not None and abs(ticks - expect) > jump)):
                    ticks = int(expect if expect is not None else prev)
                    base = ticks - raw
                    self.steps.append(i)
                elif i > at:
                    rate = (ticks - prev) / (i - at)
            if origin is None:
                origin = ticks
            last = (ticks, i)
            self.points.append((i, (ticks - origin) / _HZ))

    def seconds(self, index: int) -> float:
        """Packet `index` on the timeline."""
        pts = self.points
        if not pts:
            return 0.0
        k = bisect.bisect_left(self._idx, index)
        if k < len(pts) and pts[k][0] == index:
            return pts[k][1]
        if k == 0:
            return 0.0
        if k == len(pts):
            if len(pts) < 2:
                return pts[-1][1]
            (i0, s0), (i1, s1) = pts[-2], pts[-1]
        else:
            (i0, s0), (i1, s1) = pts[k - 1], pts[k]
        return s0 + (index - i0) * (s1 - s0) / (i1 - i0)

    def index_at(self, seconds: float) -> int:
        """The first packet at or after `seconds`."""
        lo, hi = 0, self.packets
        while lo < hi:
            mid = (lo + hi) // 2
            if self.seconds(mid) < seconds:
                lo = mid + 1
            else:
                hi = mid
        return lo

    @property
    def duration(self) -> float:
        return self.seconds(self.packets - 1) if self.packets else 0.0

    def chunks(self, start: int = 0,
               end: Optional[int] = None) -> Iterator[Tuple[float, bytes]]:
        """(seconds, bytes) runs of packets `start` to `end`, each ending
        at a PCR packet and due at its time; the last at the end."""
        end = self.packets if end is None else min(end, self.packets)
        k = bisect.bisect_left(self._idx, start)
        first = start
        for i, s in self.points[k:]:
            if i >= end:
                break
            yield s, self.data[first * TS_PACKET:(i + 1) * TS_PACKET]
            first = i + 1
        if first < end:
            yield (self.seconds(end - 1),
                   self.data[first * TS_PACKET:end * TS_PACKET])


async def paced(timeline: PcrTimeline, t0: float, *, start: int = 0,
                end: Optional[int] = None,
                until_s: Optional[float] = None) -> AsyncIterator[bytes]:
    """Runs of `timeline` from packet `start`, each when the event loop's
    clock reaches t0 plus its time; stops before a run due after
    `until_s`."""
    loop = asyncio.get_running_loop()
    for due, chunk in timeline.chunks(start, end):
        if until_s is not None and due > until_s:
            return
        wait = t0 + due - loop.time()
        if wait > 0:
            await asyncio.sleep(wait)
        yield chunk


__all__ = ["PcrTimeline", "paced", "pcr_of"]
