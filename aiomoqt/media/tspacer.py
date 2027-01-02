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

PacedTsFile reads a file of any length the same way, as a byte stream
with read1(), and can repeat it with its clocks running on.
"""
from __future__ import annotations

import asyncio
import bisect
import logging
import threading
import time
from collections import Counter, deque
from typing import AsyncIterator, Deque, Dict, Iterator, List, Optional, Tuple

from .msfts import Psi, TS_PACKET

log = logging.getLogger(__name__)

_WRAP = (1 << 33) * 300
_HZ = 27_000_000
_STAMP_WRAP = 1 << 33
_NULL_PID = 0x1FFF
# PES stream_ids whose packets have no optional header (H.222.0 2.4.3.7).
_BARE_PES = frozenset((0xBC, 0xBE, 0xBF, 0xF0, 0xF1, 0xF2, 0xF8, 0xFF))
# PacedTsFile: bytes per read, and the most it holds waiting for a PCR.
_READ = 348 * TS_PACKET
_HOLD = 16 << 20
# A DTS step back, or forward past this, adds nothing to a pass's length.
_DTS_STEP = 5 * 90_000


def pcr_of(data, pos: int) -> Optional[int]:
    """The PCR of the packet at `pos` in 27 MHz ticks, or None."""
    if not data[pos + 3] & 0x20 or data[pos + 4] < 7 or not data[pos + 5] & 0x10:
        return None
    b = data[pos + 6:pos + 12]
    return ((b[0] << 25 | b[1] << 17 | b[2] << 9 | b[3] << 1 | b[4] >> 7) * 300
            + ((b[4] & 1) << 8 | b[5]))


class _PcrClock:
    """Seconds since the first PCR, by the rules in the module docstring."""

    def __init__(self, jump_s: float = 1.0):
        self._jump = int(jump_s * _HZ)
        self._base = 0          # added to the raw PCR: wraps and clock steps
        self._last: Optional[Tuple[int, int]] = None   # (ticks, packet index)
        self.rate: Optional[float] = None              # ticks per packet
        self._origin = 0

    def add(self, raw: int, flagged: bool, index: int) -> Tuple[float, bool]:
        """(seconds, whether a new clock started) of the PCR `raw` on
        packet `index`."""
        ticks = raw + self._base
        stepped = False
        if self._last is None:
            self._origin = ticks
        else:
            prev, at = self._last
            if ticks < prev - _WRAP // 2:
                self._base += _WRAP
                ticks += _WRAP
            rate = self.rate
            expect = prev + (index - at) * rate if rate else None
            if (flagged or ticks < prev
                    or (expect is not None and abs(ticks - expect) > self._jump)):
                ticks = int(expect if expect is not None else prev)
                self._base = ticks - raw
                stepped = True
            elif index > at:
                self.rate = (ticks - prev) / (index - at)
        self._last = (ticks, index)
        return (ticks - self._origin) / _HZ, stepped

    def at(self, index: int) -> float:
        """Packet `index`, at or after the last PCR, at the last rate."""
        if self._last is None:
            return 0.0
        ticks, at = self._last
        return (ticks + (index - at) * (self.rate or 0)
                - self._origin) / _HZ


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
        self._place(jump_s)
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

    def _place(self, jump_s: float) -> None:
        data = self.data
        want = self.pcr_pid
        if want is None:
            return
        clock = _PcrClock(jump_s)
        for i in range(self.packets):
            pos = i * TS_PACKET
            if ((data[pos + 1] & 0x1F) << 8) | data[pos + 2] != want:
                continue
            raw = pcr_of(data, pos)
            if raw is None:
                continue
            seconds, stepped = clock.add(raw, bool(data[pos + 5] & 0x80), i)
            if stepped:
                self.steps.append(i)
            self.points.append((i, seconds))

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


def _pes_header(b, pos: int) -> Optional[int]:
    """Offset of the PES header that starts in the packet at `pos`, when
    its PTS lies in that packet."""
    head = b[pos + 3]
    if not b[pos + 1] & 0x40 or not head & 0x10:
        return None
    off = pos + 4 + (1 + b[pos + 4] if head & 0x20 else 0)
    if (off + 14 > pos + TS_PACKET or b[off] or b[off + 1] or b[off + 2] != 1
            or b[off + 3] in _BARE_PES or b[off + 6] & 0xC0 != 0x80
            or not b[off + 7] & 0x80):
        return None
    return off


def _has_dts(b, pos: int, off: int) -> bool:
    return bool(b[off + 7] & 0x40) and off + 19 <= pos + TS_PACKET


def _stamp(b, o: int) -> int:
    return ((((b[o] >> 1) & 7) << 30) | (b[o + 1] << 22)
            | ((b[o + 2] >> 1) << 15) | (b[o + 3] << 7) | (b[o + 4] >> 1))


def _shift_stamp(b, o: int, by: int) -> None:
    v = (_stamp(b, o) + by) % _STAMP_WRAP
    b[o] = (b[o] & 0xF1) | ((v >> 29) & 0x0E)
    b[o + 1] = (v >> 22) & 0xFF
    b[o + 2] = (b[o + 2] & 0x01) | ((v >> 14) & 0xFE)
    b[o + 3] = (v >> 7) & 0xFF
    b[o + 4] = (b[o + 4] & 0x01) | ((v << 1) & 0xFE)


def _shift_pcr(b, o: int, by: int) -> None:
    base = ((b[o] << 25 | b[o + 1] << 17 | b[o + 2] << 9 | b[o + 3] << 1
             | b[o + 4] >> 7) + by) % _STAMP_WRAP
    b[o] = base >> 25
    b[o + 1] = (base >> 17) & 0xFF
    b[o + 2] = (base >> 9) & 0xFF
    b[o + 3] = (base >> 1) & 0xFF
    b[o + 4] = ((base & 1) << 7) | (b[o + 4] & 0x7F)


class _Stream:
    """One PES PID's decode times over a pass."""

    def __init__(self, video: bool):
        self.video = video
        self.last: Optional[int] = None
        self.span = 0
        self.steps: Counter = Counter()

    def add(self, dts: int) -> None:
        if self.last is not None:
            d = (dts - self.last) % _STAMP_WRAP
            if 0 < d <= _DTS_STEP:
                self.span += d
                self.steps[d] += 1
        self.last = dts

    @property
    def length(self) -> int:
        """First decode time to the end of the last frame, 90 kHz."""
        return self.span + self.steps.most_common(1)[0][0]


class _Pass:
    """What one pass of a file gives the next: its length, and how far
    each PID's continuity counter moved."""

    def __init__(self) -> None:
        self._first_cc: Dict[int, int] = {}
        self._last_cc: Dict[int, int] = {}
        self._streams: Dict[int, _Stream] = {}

    def packet(self, b, pos: int, pid: int) -> None:
        head = b[pos + 3]
        if head & 0x10:
            self._first_cc.setdefault(pid, head & 0x0F)
        self._last_cc[pid] = head & 0x0F
        if not b[pos + 1] & 0x40:
            return
        off = _pes_header(b, pos)
        if off is None:
            return
        stream = self._streams.get(pid)
        if stream is None:
            stream = self._streams[pid] = _Stream(b[off + 3] & 0xF0 == 0xE0)
        stream.add(_stamp(b, off + 14 if _has_dts(b, pos, off) else off + 9))

    def length(self, by_pcr: int) -> int:
        """90 kHz ticks: the first video stream's, else the first other
        stream's, else `by_pcr`."""
        timed = [s for s in self._streams.values() if s.steps]
        for s in sorted(timed, key=lambda s: not s.video):
            return s.length
        return by_pcr

    def cc_steps(self) -> Dict[int, int]:
        return {pid: step for pid, first in self._first_cc.items()
                if (step := (self._last_cc[pid] + 1 - first) & 0x0F)}


class PacedTsFile:
    """A file of 188-byte TS packets as a byte stream: read1() returns
    the packets up to each PCR packet when the monotonic clock reaches
    its time, counted from the first read. With `pace` false nothing
    waits. A file with no PCR is not paced.

    With `loop`, the end of the file is followed by its start. Each
    later pass has the passes before it added to its PCRs, PTSs and
    DTSs and to each PID's continuity counter, so the stream runs on
    with no discontinuity; a pass is as long as its video (else its
    first other stream, else its PCR clock). The first pass is the
    file's bytes. OPCR and times inside payloads stay as they are."""

    def __init__(self, path: str, *, pace: bool = True, loop: bool = False,
                 jump_s: float = 1.0):
        self._path = path
        self._fh = open(path, 'rb')
        head = self._fh.read(3 * TS_PACKET)
        self._fh.seek(0)
        if not head or len(head) % TS_PACKET or any(
                head[i] != 0x47 for i in range(0, len(head), TS_PACKET)):
            self._fh.close()
            raise ValueError('not a file of 188-byte TS packets')
        self._pace = pace
        self._loop = loop
        self._clock = _PcrClock(jump_s)
        self._psi = Psi()
        self._pcr_pid: Optional[int] = None
        self._index = 0                       # packets read, all passes
        self._held = bytearray()              # packets since the last PCR
        self._ready: Deque[Tuple[float, bytes]] = deque()
        self._rest = b''
        self._t0: Optional[float] = None
        self._closed = threading.Event()
        self._eof = False
        self._first: Optional[_Pass] = _Pass() if loop else None
        self._length = 0                      # of a pass, 90 kHz
        self._cc_steps: Dict[int, int] = {}
        self.passes = 0                       # completed
        self.unpaced = 0                      # bytes released with no PCR

    def read1(self, size: int = -1) -> bytes:
        """The next packets due, waiting for their time; b'' at the end
        of the file or once closed."""
        if not self._rest:
            while not self._ready:
                if self._eof or self._closed.is_set():
                    return b''
                self._fill()
            due, self._rest = self._ready.popleft()
            if self._pace:
                now = time.monotonic()
                if self._t0 is None:
                    self._t0 = now - due
                wait = self._t0 + due - now
                if wait > 0 and self._closed.wait(wait):
                    return b''
        out = self._rest
        if 0 < size < len(out):
            out, self._rest = out[:size], out[size:]
        else:
            self._rest = b''
        return out

    def close(self) -> None:
        """End a read1() that waits, and the stream."""
        self._closed.set()
        self._fh.close()

    def _fill(self) -> None:
        try:
            block = bytearray(self._fh.read(_READ))
        except ValueError:      # closed under the read
            self._eof = True
            return
        del block[len(block) - len(block) % TS_PACKET:]
        if block:
            if self.passes:
                self._restamp(block)
            self._scan(block)
            return
        if self._held:
            self._release(bytes(self._held))
            self._held.clear()
        self.passes += 1
        if not self._loop or not self._index:
            self._eof = True
            return
        first = self._first
        if first is not None:
            self._first = None
            self._length = first.length(
                round(self._index * (self._clock.rate or 0) / 300))
            self._cc_steps = first.cc_steps()
        self._fh.seek(0)

    def _release(self, run: bytes) -> None:
        if self._pcr_pid is None:
            if self._pace and not self.unpaced:
                log.warning("%s: no PCR, not paced", self._path)
            self.unpaced += len(run)
        self._ready.append((self._clock.at(self._index - 1), run))

    def _scan(self, block: bytearray) -> None:
        """Queue the runs of `block` that end at a PCR packet; hold the
        rest for the next."""
        psi = self._psi
        first = self._first
        clock = self._clock
        start = 0
        for pos in range(0, len(block), TS_PACKET):
            pid = ((block[pos + 1] & 0x1F) << 8) | block[pos + 2]
            index = self._index
            self._index += 1
            if pid == _NULL_PID:
                continue
            if first is not None:
                first.packet(block, pos, pid)
            if pid == 0 or pid == psi.pmt_pid:
                if (psi.feed(block, pos, pid, block[pos + 1] & 0x40)
                        and psi.pcr_pid not in (None, _NULL_PID)):
                    self._pcr_pid = psi.pcr_pid
            if not block[pos + 3] & 0x20 or self._pcr_pid not in (None, pid):
                continue
            raw = pcr_of(block, pos)
            if raw is None:
                continue
            self._pcr_pid = pid
            due, _ = clock.add(raw, bool(block[pos + 5] & 0x80), index)
            end = pos + TS_PACKET
            self._ready.append((due, bytes(self._held) + bytes(block[start:end])))
            self._held.clear()
            start = end
        self._held += block[start:]
        if len(self._held) >= _HOLD:
            self._release(bytes(self._held))
            self._held.clear()

    def _restamp(self, block: bytearray) -> None:
        """Move `block`, of a later pass, on by the passes before it."""
        by = self.passes * self._length % _STAMP_WRAP
        steps = self._cc_steps
        passes = self.passes
        for pos in range(0, len(block), TS_PACKET):
            pid = ((block[pos + 1] & 0x1F) << 8) | block[pos + 2]
            if pid == _NULL_PID:
                continue
            head = block[pos + 3]
            step = steps.get(pid)
            if step:
                block[pos + 3] = (head & 0xF0) | ((head + step * passes) & 0x0F)
            if head & 0x20 and block[pos + 4] >= 7 and block[pos + 5] & 0x10:
                _shift_pcr(block, pos + 6, by)
            if block[pos + 1] & 0x40:
                off = _pes_header(block, pos)
                if off is not None:
                    _shift_stamp(block, off + 9, by)
                    if _has_dts(block, pos, off):
                        _shift_stamp(block, off + 14, by)


__all__ = ["PacedTsFile", "PcrTimeline", "paced", "pcr_of"]
