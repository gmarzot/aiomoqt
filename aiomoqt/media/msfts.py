"""MPEG-TS over MoQT: the MSF "mpeg2ts" packaging of
draft-gregoire-moq-msfts-02 (MSFTS).

An object is a run of whole source packets (§5.1), 188-octet TS packets
or 192-octet M2TS source packets (§6.3). The publisher here uses
unmodified carriage (§5.3.1, §5.3.2): every packet of the source in
arrival order, null packets included, so a subscriber rebuilds the
source byte for byte. Groups start at the random access points of the
first program (§5.2); the PAT and PMT ride the catalog initDataList
(§6.12). The catalog follows moq2ts (openmoq/moq2ts `--unmodified`).
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import math
import time
from dataclasses import dataclass
from collections import deque
from functools import partial
from typing import (
    TYPE_CHECKING, Any, Callable, Deque, Dict, List, NamedTuple, Optional, Set,
    Tuple, cast,
)

from ..messages.params import D20ParamType, LocationFilter
from ..types import (
    MOQT_DEFAULT_PRIORITY, FetchType, MOQTRequestError, ObjectStatus,
    ParamType, StreamResetCode,
)
from ..utils.timing import (
    OBJECT_TIMESTAMP, TIMESCALE, TIMESTAMP_MAPPING, encode_mapping,
    zigzag_encode,
)
from .catalog import (
    INIT_TYPE_INLINE, Catalog, CatalogError, CatalogTrack, PACKAGING_MPEG2TS,
)
from .loc import LocFrame, LocTrackPublisher, LocTrackSubscriber
from .order import HOLD_S, MediaClock, MediaOrder

if TYPE_CHECKING:
    from .tsplayout import ObjectLog

logger = logging.getLogger(__name__)

TS_PACKET = 188
M2TS_PACKET = 192
PACKET_SIZES = (TS_PACKET, M2TS_PACKET)
MIME_TYPE = "video/mp2t"

MODE_UNMODIFIED_PROGRAM = "unmodified-program"
MODE_UNMODIFIED_MULTIPLEX = "unmodified-multiplex"
MODE_PER_PROGRAM = "per-program"
MODE_ES_PACKETS = "es-packets"
MODES = (MODE_UNMODIFIED_PROGRAM, MODE_UNMODIFIED_MULTIPLEX,
         MODE_PER_PROGRAM, MODE_ES_PACKETS)
_UNMODIFIED = (MODE_UNMODIFIED_PROGRAM, MODE_UNMODIFIED_MULTIPLEX)

# Seven packets, 1316 bytes: an SRT or RIST datagram's payload.
DEFAULT_PACKETS = 7
# Longest a partial object waits for more packets, well under a frame
# interval; a feed above 2.1 Mb/s fills seven packets sooner. An object
# of more packets also waits its fill time at the measured mux rate and
# the longest recent gap between arrivals (a feed sent a frame at a time).
FLUSH_S = 0.005
# That gap is the longest in this window and the last.
_GAP_WINDOW_US = 1_000_000
# Without video, groups a second apart (90 kHz).
_AUDIO_GROUP_PTS = 90_000
# Warn when no random access point has started a group by then.
_RAP_WARN_PACKETS = 20_000
# With `lead`: most packets before a track's first random access point
# that lead its first object; older ones are dropped.
LEAD_PACKETS = 2048
# Longest PSI run held for the next group before it goes to the open one.
_RUN_PACKETS = 64
# Consecutive sync bytes that settle the source packet size.
_SYNC_PACKETS = 5
# A PCR this far past the last one is a source PCR step (27 MHz).
_PCR_JUMP = 27_000_000

_PMT_TABLE = 0x02
_PAT_TABLE = 0x00
_CAT_PID = 0x0001
_MAX_PID = 0x1FFF
_PCR_WRAP = (1 << 33) * 300
# PcrTimestamps keeps the least arrival-minus-PCR offset of this bucket
# and the last; an offset this far above it starts them over.
_OFFSET_WINDOW_US = 5_000_000
_OFFSET_RESET_US = 1_000_000
# Video stream types: MPEG-1/2, MPEG-4 Part 2, H.264, H.265, H.266.
_VIDEO_TYPES = frozenset({0x01, 0x02, 0x10, 0x1B, 0x24, 0x33})
_SCTE35_TYPE = 0x86
_MPEG2_KEY = (b'\x00\x00\x01\xb3', b'\x00\x00\x01\xb8')
_START = b'\x00\x00\x01'


class MsftsError(ValueError):
    """An object or catalog entry that breaks draft-gregoire-moq-msfts."""


def check_payload(payload, packet_size: int = TS_PACKET) -> None:
    """Raise MsftsError unless `payload` is whole source packets (§5.1)
    whose TS packets start with the sync byte."""
    n, rest = divmod(len(payload), packet_size)
    if rest or not n:
        raise MsftsError(f"{len(payload)} bytes is not a whole number of "
                         f"{packet_size}-byte packets")
    sync = payload[packet_size - TS_PACKET::packet_size]
    if sync != b'\x47' * n:
        bad = next(i for i, b in enumerate(sync) if b != 0x47)
        raise MsftsError(f"packet {bad} lacks the 0x47 sync byte")


# -- catalog (§6) -------------------------------------------------------

def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _pid_ok(v) -> bool:
    return _is_int(v) and 0 <= v <= _MAX_PID


def _issues(t: CatalogTrack) -> Tuple[List[str], List[str]]:
    """(errors, warnings) of an mpeg2ts track entry: errors make a
    subscriber reject it (§6.2, §6.3, §6.4, §10); warnings break a
    publisher rule only."""
    x = t.extra
    errors: List[str] = []
    warnings: List[str] = []
    if t.packaging != PACKAGING_MPEG2TS:
        errors.append(f"packaging {t.packaging!r} is not {PACKAGING_MPEG2TS!r}")
    mode = x.get("mpeg2tsMode")
    if mode not in MODES:
        errors.append(f"mpeg2tsMode {mode!r} is not one of {', '.join(MODES)}")
    size = x.get("mpeg2tsPacketSize")
    if not _is_int(size) or size not in PACKET_SIZES:
        errors.append(f"mpeg2tsPacketSize {size!r} is not 188 or 192")
    es = "mpeg2tsEsPid" in x
    if mode == MODE_ES_PACKETS and not es:
        errors.append("es-packets track without mpeg2tsEsPid")
    elif mode in MODES and mode != MODE_ES_PACKETS and es:
        errors.append(f"mpeg2tsEsPid on a {mode} track")
    for key in ("mpeg2tsEsPid", "mpeg2tsPcrPid", "mpeg2tsScte35Pid"):
        if key in x and not _pid_ok(x[key]):
            errors.append(f"{key} {x[key]!r} is not a PID")
    prog = x.get("mpeg2tsProgramNumber")
    if prog is not None and not (_is_int(prog) and 1 <= prog <= 0xFFFF):
        errors.append(f"mpeg2tsProgramNumber {prog!r} is not 1-65535")
    rate = x.get("mpeg2tsMuxRate")
    if rate is not None and not (isinstance(rate, (int, float))
                                 and not isinstance(rate, bool) and rate > 0):
        errors.append(f"mpeg2tsMuxRate {rate!r} is not a positive rate")
    si = x.get("mpeg2tsSiPids")
    if si is not None and not (isinstance(si, list)
                               and all(_pid_ok(p) for p in si)
                               and len(set(si)) == len(si)):
        errors.append(f"mpeg2tsSiPids {si!r} is not a list of distinct PIDs")
    ra = x.get("mpeg2tsRandomAccess")
    if ra is not None and not isinstance(ra, bool):
        errors.append(f"mpeg2tsRandomAccess {ra!r} is not a boolean")
    tsm = x.get("mpeg2tsTimestampMode")
    if tsm is not None and not isinstance(tsm, str):
        errors.append(f"mpeg2tsTimestampMode {tsm!r} is not a string")
    if tsm is not None and size == TS_PACKET:
        warnings.append("mpeg2tsTimestampMode on 188-octet packets")
    multiplex = mode == MODE_UNMODIFIED_MULTIPLEX
    if rate is not None and mode in _UNMODIFIED:
        warnings.append(f"mpeg2tsMuxRate on a {mode} track")
    if si is not None and (es or multiplex):
        warnings.append(f"mpeg2tsSiPids on a {mode} track")
    if "mpeg2tsScte35Pid" in x and (es or multiplex):
        warnings.append(f"mpeg2tsScte35Pid on a {mode} track")
    if ra is not None and multiplex and prog is None:
        warnings.append("mpeg2tsRandomAccess on a multiplex with no "
                        "reference program")
    if multiplex and t.altGroup is not None:
        warnings.append("unmodified-multiplex track in an altGroup")
    return errors, warnings


def track_issues(t: CatalogTrack, catalog: Optional[Catalog] = None) -> List[str]:
    """Every MSFTS issue of a catalog track entry; with `catalog`, also
    its initialization data (§6.12)."""
    errors, warnings = _issues(t)
    if catalog is not None and t.initRef is not None and not errors:
        try:
            init = catalog.resolve_init(t)
            if init is None:
                errors.append(f"initRef {t.initRef!r} is not inline data")
            else:
                check_payload(init, t.extra["mpeg2tsPacketSize"])
        except (CatalogError, MsftsError, binascii.Error, ValueError) as e:
            errors.append(f"initialization data: {e}")
    return errors + warnings


def track_init(catalog: Catalog, t: CatalogTrack) -> Optional[bytes]:
    """A track's initialization data (§6.12) once checked (§10): None
    unless it is inline, strict Base64 and whole source packets of the
    track's packet size."""
    entry = next((e for e in catalog.initDataList or ()
                  if t.initRef is not None and e.id == t.initRef), None)
    if entry is None or entry.type != INIT_TYPE_INLINE:
        return None
    try:
        init = base64.b64decode(entry.data, validate=True)
        check_payload(init, t.extra.get("mpeg2tsPacketSize", TS_PACKET))
    except (MsftsError, binascii.Error, ValueError, TypeError):
        return None
    return init


@dataclass
class MsftsTrack:
    """The MSFTS fields of a catalog track entry a subscriber may use."""
    mode: str
    packet_size: int
    program_number: Optional[int] = None
    pcr_pid: Optional[int] = None
    es_pid: Optional[int] = None
    random_access: bool = False

    @classmethod
    def from_entry(cls, t: CatalogTrack) -> "MsftsTrack":
        """Raise MsftsError for an entry a subscriber must reject."""
        errors, _ = _issues(t)
        if errors:
            raise MsftsError(f"{t.name!r}: {'; '.join(errors)}")
        x = t.extra
        return cls(mode=x["mpeg2tsMode"], packet_size=x["mpeg2tsPacketSize"],
                   program_number=x.get("mpeg2tsProgramNumber"),
                   pcr_pid=x.get("mpeg2tsPcrPid"),
                   es_pid=x.get("mpeg2tsEsPid"),
                   random_access=bool(x.get("mpeg2tsRandomAccess")))


def catalog_track(name: str, *, mode: str, packet_size: int = TS_PACKET,
                  program_number: Optional[int] = None,
                  pcr_pid: Optional[int] = None,
                  scte35_pid: Optional[int] = None,
                  random_access: Optional[bool] = None,
                  init_ref: Optional[str] = None,
                  role: Optional[str] = None,
                  bitrate: Optional[int] = None,
                  target_latency: Optional[int] = None) -> CatalogTrack:
    """A live mpeg2ts track entry; None leaves a field out."""
    extra: Dict[str, Any] = {"mpeg2tsPacketSize": packet_size,
                             "mpeg2tsMode": mode}
    if program_number is not None:
        extra["mpeg2tsProgramNumber"] = program_number
    if pcr_pid is not None:
        extra["mpeg2tsPcrPid"] = pcr_pid
    if scte35_pid is not None:
        extra["mpeg2tsScte35Pid"] = scte35_pid
    if random_access is not None:
        extra["mpeg2tsRandomAccess"] = random_access
    return CatalogTrack(name=name, packaging=PACKAGING_MPEG2TS, isLive=True,
                        role=role, mimeType=MIME_TYPE,
                        targetLatency=target_latency, bitrate=bitrate,
                        initRef=init_ref, extra=extra)


def init_data_ref(name: str) -> str:
    """The initDataList id of a track's PAT and PMT, as moq2ts names it."""
    return f"init-{name}"


# -- publisher: packets to objects -------------------------------------

class TsObject(NamedTuple):
    """One MSFTS object of track generation `track`, in group `group`
    (numbered across generations): `key` opens it, at a random access
    point whose PES PTS (90 kHz, unwrapped) is `pts`. `at_us` is its
    first packet's arrival, µs since the epoch, and `pcr` that packet's
    place on the PCR timeline (27 MHz), None before any PCR. `slice`
    starts a new subgroup within the group."""
    payload: bytes
    key: bool
    at_us: int
    track: int = 1
    group: int = 0
    pts: Optional[int] = None
    pcr: Optional[int] = None
    slice: bool = False


def _pes_pts(data, pos: int, end: int) -> Optional[int]:
    """PTS of a PES whose header starts at `pos`, if it fits before `end`."""
    if (pos + 14 > end or data[pos] or data[pos + 1] or data[pos + 2] != 1
            or not data[pos + 7] & 0x80):
        return None
    b = data[pos + 9:pos + 14]
    return ((((b[0] >> 1) & 7) << 30) | (b[1] << 22) | ((b[2] >> 1) << 15)
            | (b[3] << 7) | (b[4] >> 1))


class Psi:
    """The PAT and the first program's PMT, from whole TS packets on
    their PIDs. feed() takes the TS packet's offset and returns True when
    a table it completes differs from the last one. A table's packets are
    kept with the `prefix` octets before each (an M2TS prefix)."""

    def __init__(self, prefix: int = 0):
        self.prefix = prefix
        # PAT programs as (program_number, PMT PID); the first program's
        # PMT gives the PCR PID and the streams as (stream_type, PID).
        self.programs: List[Tuple[int, int]] = []
        self.pmt_pid: Optional[int] = None
        self.program_number: Optional[int] = None
        self.pcr_pid: Optional[int] = None
        self.streams: List[Tuple[int, int]] = []
        self.table_pids: Set[int] = set()
        self.pat: Optional[Tuple[bytes, List[bytes]]] = None
        self.pmt: Optional[Tuple[bytes, List[bytes]]] = None
        self._sections: Dict[int, Tuple[List[bytes], bytearray]] = {}

    @property
    def ready(self) -> bool:
        return self.pat is not None and self.pmt is not None

    def feed(self, data, pos: int, pid: int, pusi: int) -> bool:
        src = bytes(data[pos - self.prefix:pos + TS_PACKET])
        pkt = src[self.prefix:]
        afc = (pkt[3] >> 4) & 3
        if not afc & 1:
            return False
        off = 4 + (1 + pkt[4] if afc & 2 else 0)
        if off >= TS_PACKET:
            return False
        payload = pkt[off:]
        if pusi:
            sec = bytearray(payload[1 + payload[0]:])
            pkts = [src]
            self._sections[pid] = (pkts, sec)
        else:
            held = self._sections.get(pid)
            if held is None:
                return False
            pkts, sec = held
            pkts.append(src)
            sec += payload
        if len(sec) < 3:
            return False
        length = ((sec[1] & 0x0F) << 8) | sec[2]
        if sec[0] == 0xFF or len(sec) >= 3 + length or length > 1021:
            del self._sections[pid]
        if (sec[0] != 0xFF and 9 <= length <= 1021
                and len(sec) >= 3 + length):
            return self._section(pid, bytes(sec[:3 + length]), pkts)
        return False

    def _section(self, pid: int, sec: bytes, pkts: List[bytes]) -> bool:
        if pid == 0 and sec[0] == _PAT_TABLE:
            if self.pat is not None and self.pat[0] == sec:
                return False
            programs = []
            for i in range(8, len(sec) - 4, 4):
                number = (sec[i] << 8) | sec[i + 1]
                if number:
                    programs.append(
                        (number, ((sec[i + 2] & 0x1F) << 8) | sec[i + 3]))
            self.pat = (sec, pkts)
            self.programs = programs
            self.table_pids = {p for _, p in programs}
            pmt_pid = programs[0][1] if programs else None
            if pmt_pid != self.pmt_pid:
                self.pmt_pid = pmt_pid
                self.pmt = None
            return True
        if pid == self.pmt_pid and sec[0] == _PMT_TABLE:
            if self.pmt is not None and self.pmt[0] == sec:
                return False
            self.pmt = (sec, pkts)
            self.program_number = (sec[3] << 8) | sec[4]
            self.pcr_pid = ((sec[8] & 0x1F) << 8) | sec[9]
            i = 12 + (((sec[10] & 0x0F) << 8) | sec[11])
            streams = []
            while i + 5 <= len(sec) - 4:
                streams.append((sec[i], ((sec[i + 1] & 0x1F) << 8)
                                | sec[i + 2]))
                i += 5 + (((sec[i + 3] & 0x0F) << 8) | sec[i + 4])
            self.streams = streams
            return True
        return False


class TsPackager:
    """Unmodified MSFTS carriage: whole source packets, in arrival order,
    `packets` to an object. `packet_size` None takes 188 or 192 from the
    input (the TS sync byte at offset 0 or 4 of _SYNC_PACKETS packets in
    a row); 192-octet packets are carried with their prefix, and the TS
    syntax is read after it.

    A group opens at each random access point of the first program in
    the PAT: a video PES start with the random_access_indicator, or with
    a sequence header (MPEG-1/2 video), SPS or IDR (H.264), or VPS, SPS
    or IRAP (H.265) in its first packet; without video, the first PES
    start of the first stream a second after the group's. The PSI (PAT,
    CAT, PMTs) right before it opens the group with it; any other packet
    in between stays in the previous group. Packets before a track's
    first random access point are dropped (`dropped`); with `lead`, the
    last LEAD_PACKETS of them lead its first object instead, which still
    holds that point (§5.2). Bytes outside a packet are skipped
    (`resyncs`).

    A PAT that changes a field the track declares, the mode (one program
    or several) or an unmodified-program's program number, starts the
    next track generation (§6: a new track, not a changed one): the
    objects so far end the old one, and the new one starts as a live
    start would, at the next random access point. Group IDs go on
    across generations.

    Each object's first packet is placed on the PCR timeline: between
    the PCRs around it, or past the last at the last two PCRs' rate. The
    timeline is continuous: a PCR wrap is unwrapped, and a discontinuity
    (flagged, or a PCR going back) goes on from the last two PCRs.

    A source PCR step on the PCR PID (back, more than 1 s ahead, or after
    a discontinuity_indicator; not a wrap) is counted (`pcr_steps`) and
    logged at INFO with `name` and the Location it lands in. The packets
    pass unchanged (§5.4) and groups still open at random access points.

    With `slice_ms`, an object `slice_ms` or more of PCR time (arrival
    time before any PCR) past the first object of the open subgroup
    starts a new subgroup in the group (TsObject.slice).

    feed(chunk, now_us) returns the objects the chunk completes;
    flush(now_us) the partial one once flush_due() has passed: flush_s
    after its first packet, plus, past DEFAULT_PACKETS, fill_us; close()
    the rest at the end of the stream. The PAT, the first program's PMT
    and the mux rate measured from its PCR are kept for the catalog;
    `psi_changed` (a change within the track) and `bitrate_changed` are
    raised for the caller to clear."""

    def __init__(self, packets: int = DEFAULT_PACKETS,
                 flush_s: float = FLUSH_S,
                 packet_size: Optional[int] = None, slice_ms: int = 0,
                 lead: bool = False):
        if packets < 1:
            raise ValueError("packets must be positive")
        if slice_ms < 0:
            raise ValueError("slice_ms must not be negative")
        if packet_size is not None and packet_size not in PACKET_SIZES:
            raise ValueError(f"packet_size {packet_size} is not 188 or 192")
        self.packets = packets
        self.lead = lead
        self.packet_size: Optional[int] = None
        # Subgroup length in 27 MHz ticks, 0 for one subgroup per group;
        # the open subgroup's start on that clock.
        self._slice_ticks = slice_ms * 27_000
        self._slice_at: Optional[int] = None
        self._by_arrival = False
        self.slices = 0
        self._pre = 0
        self._obj = 0
        self._flush_us = int(flush_s * 1_000_000)
        self._buf = bytearray()
        self._pend = bytearray()
        # Offset in _pend of a PSI run that may lead the next group, and
        # its first packet's arrival.
        self._mark: Optional[int] = None
        self._mark_at = 0
        self._old = 0
        self._pend_at = 0
        self._now = 0
        # Longest gap between chunks in this window and the last, µs.
        self._gaps = [0, 0]
        self._gaps_at = 0
        self._fed_at: Optional[int] = None
        self._key = False
        self._pend_idx = 0
        self.generation = 1
        self.groups = 0
        self.group_id = -1
        # Recent PCRs as (27 MHz ticks, unwrapped, packet index).
        self._pcrs: Deque[Tuple[int, int]] = deque(maxlen=8)
        self._pcr_base = 0
        self.packets_in = 0
        self.dropped = 0
        self.resyncs = 0
        self.psi = Psi()
        if packet_size is not None:
            self._set_size(packet_size)
        # An open group takes packets; False before the first random
        # access point of a track.
        self._open = False
        self.name: Optional[str] = None
        self.pcr_steps = 0
        self._in_group = 0
        self._disc_flag = False
        self.rap_pid: Optional[int] = None
        self._rap_type: Optional[int] = None
        self._rap_pts: Optional[int] = None
        self._pts_last: Optional[int] = None
        self._pts_base = 0
        self.psi_changed = False
        self.bitrate: Optional[int] = None
        self.bitrate_changed = False
        self._pcr0: Optional[Tuple[int, int]] = None
        self._group_pts: Optional[int] = None
        self._warned = False
        # Packets in since the track last had no open group.
        self._prefix_in = 0
        # The fields the current generation declares, once it has a PSI.
        self._fields: Optional[Tuple[str, Optional[int]]] = None
        self._cut = False

    # -- what the catalog says --

    @property
    def ready(self) -> bool:
        """The PAT and the first program's PMT are in."""
        return self.psi.ready

    @property
    def programs(self) -> List[Tuple[int, int]]:
        return self.psi.programs

    @property
    def program_number(self) -> Optional[int]:
        return self.psi.program_number

    @property
    def pcr_pid(self) -> Optional[int]:
        return self.psi.pcr_pid

    @property
    def streams(self) -> List[Tuple[int, int]]:
        return self.psi.streams

    @property
    def init_data(self) -> bytes:
        """The PAT and the first program's PMT packets, as received."""
        p = self.psi
        return b''.join((p.pat[1] if p.pat else [])
                        + (p.pmt[1] if p.pmt else []))

    @property
    def scte35_pid(self) -> Optional[int]:
        """The first program's SCTE-35 PID, from its PMT."""
        return next((pid for t, pid in self.psi.streams
                     if t == _SCTE35_TYPE), None)

    @property
    def mode(self) -> str:
        return (MODE_UNMODIFIED_PROGRAM if len(self.programs) <= 1
                else MODE_UNMODIFIED_MULTIPLEX)

    @property
    def video(self) -> bool:
        return self._rap_type in _VIDEO_TYPES

    def _declared(self) -> Tuple[str, Optional[int]]:
        """The PSI-derived fields a track cannot change (§6, MSF §5.3)."""
        mode = self.mode
        program = (self.programs[0][0] if self.programs
                   and mode == MODE_UNMODIFIED_PROGRAM else None)
        return mode, program

    def catalog_track(self, name: str, *, bitrate: Optional[int] = None,
                      target_latency: Optional[int] = None) -> CatalogTrack:
        """The track entry for this stream. A multiplex names no
        reference program, so it claims no random access (§6.9), takes
        no role, as moq2ts publishes it, and names no SCTE-35 PID (§6.11).
        A 192-octet track names no mpeg2tsTimestampMode: its prefix is
        opaque (§6.10)."""
        program = self.mode == MODE_UNMODIFIED_PROGRAM
        return catalog_track(
            name, mode=self.mode, packet_size=self.packet_size or TS_PACKET,
            program_number=self.program_number if program else None,
            pcr_pid=self.pcr_pid if program else None,
            scte35_pid=self.scte35_pid if program else None,
            random_access=True if program else None,
            init_ref=init_data_ref(name) if self.ready else None,
            role=(('video' if self.video else 'audio') if program else None),
            bitrate=bitrate or self.bitrate, target_latency=target_latency)

    # -- packets --

    def feed(self, chunk, now_us: int) -> List[TsObject]:
        if self._fed_at is not None:
            if now_us - self._gaps_at >= _GAP_WINDOW_US:
                self._gaps = [self._gaps[1], 0]
                self._gaps_at = now_us
            self._gaps[1] = max(self._gaps[1], now_us - self._fed_at)
        self._fed_at = now_us
        self._now = now_us
        self._old = len(self._pend)
        if self._buf:
            self._buf += chunk
            data = self._buf
        else:
            data = chunk
        out: List[TsObject] = []
        n = len(data)
        pos = 0
        if self.packet_size is None:
            pos = self._detect(data, False)
            if self.packet_size is None:
                self._buf = bytearray(data[pos:])
                return out
        P = self.packet_size
        pre = self._pre
        while n - pos >= P:
            if data[pos + pre] != 0x47 or (n - pos >= 2 * P
                                           and data[pos + P + pre] != 0x47):
                pos += 1
                self.resyncs += 1
                continue
            self._packet(data, pos + pre, out)
            pos += P
        self._buf = bytearray(data[pos:])
        return out

    def _set_size(self, size: int) -> None:
        self.packet_size = size
        self._pre = size - TS_PACKET
        self._obj = self.packets * size
        self.psi.prefix = self._pre

    def _detect(self, data, end: bool) -> int:
        """Settle the packet size at the first offset where _SYNC_PACKETS
        packets of one size (at the end of the stream, all there are)
        carry the sync byte; returns that offset, or how many bytes to
        skip while undecided."""
        n = len(data)
        for pos in range(n):
            for size in PACKET_SIZES:
                k = _SYNC_PACKETS
                if end:
                    k = min(k, (n - pos) // size)
                if not k or pos + k * size > n:
                    continue
                pre = size - TS_PACKET
                if all(data[pos + pre + j * size] == 0x47 for j in range(k)):
                    self._set_size(size)
                    self.resyncs += pos
                    return pos
            if pos + _SYNC_PACKETS * M2TS_PACKET > n and not end:
                self.resyncs += pos
                return pos
        self.resyncs += n
        return n

    def flush_due(self) -> Optional[int]:
        """When the partial object must go, µs since the epoch; None
        when there is none, or only a PSI run waits for what follows."""
        if not self._open or not self._pend or self._mark == 0:
            return None
        return self._pend_at + self._flush_us + self.fill_us

    @property
    def fill_us(self) -> int:
        """How much longer an object of more than DEFAULT_PACKETS waits
        to fill: its time at the measured mux rate plus the longest
        recent gap between arrivals; 0 for one no larger, or before the
        rate is measured."""
        if self.packets <= DEFAULT_PACKETS or not self.bitrate:
            return 0
        return (self.packets * TS_PACKET * 8_000_000 // self.bitrate
                + max(self._gaps))

    def flush(self, now_us: int) -> List[TsObject]:
        """The partial object; a PSI run stays for what follows it."""
        self._now = now_us
        out: List[TsObject] = []
        if self._open:
            self._emit_full(out)
            head = len(self._pend) if self._mark is None else self._mark
            if head:
                self._emit(head, out)
            if self._mark is not None:
                self._pend_at = self._mark_at
        return out

    def close(self) -> List[TsObject]:
        """Everything held, at the end of the stream."""
        out: List[TsObject] = []
        if self.packet_size is None and self._buf:
            buf, self._buf = self._buf, bytearray()
            pos = self._detect(buf, True)
            if self.packet_size is not None:
                out = self.feed(buf[pos:], self._now)
        self._buf = bytearray()
        self._mark = None
        out += self.flush(self._now)
        if self.lead and not self._open:
            self._discard()
        return out

    def _packet(self, data, pos: int, out: List[TsObject]) -> None:
        b1 = data[pos + 1]
        pid = ((b1 & 0x1F) << 8) | data[pos + 2]
        self.packets_in += 1
        if pid <= _CAT_PID or pid in self.psi.table_pids:
            if pid == 0 or pid == self.psi.pmt_pid:
                if self.psi.feed(data, pos, pid, b1 & 0x40):
                    self._psi()
            if self._cut:
                self._cut = False
                self._next_generation(out)
            if self._mark is None:
                if not (self._open or self.lead):
                    self._discard()
                self._mark = len(self._pend)
                self._mark_at = self._now
            self._append(data, pos)
            if not self._open and self.lead:
                self._held()
            return
        step = self._pcr(data, pos) if pid == self.pcr_pid else None
        if (pid == self.rap_pid and b1 & 0x40 and data[pos + 3] & 0x10
                and self.ready and self._is_rap(data, pos)):
            self._open_group(data, pos, out)
            if step is not None:
                self._log_step(step, (self.group_id, 0))
            return
        # Any other packet: the PSI run before it leads no group.
        self._mark = None
        if not self._open:
            if self.lead:
                self._append(data, pos)
            else:
                self._discard()
                self.dropped += 1
            self._held()
            if step is not None:
                self._log_step(step, None)
            return
        self._append(data, pos)
        if step is not None:
            self._log_step(step, (self.group_id, self._in_group))
        self._emit_full(out)

    def _log_step(self, step: str, at: Optional[Tuple[int, int]]) -> None:
        where = "before the first group" if at is None else f"at {at[0]}.{at[1]}"
        logger.info(f"msfts: {self.name or 'track'}: source PCR step "
                    f"{step} {where}")

    def _discard(self) -> None:
        """Drop what is held while no group is open."""
        self.dropped += len(self._pend) // (self.packet_size or TS_PACKET)
        self._pend.clear()

    def _held(self) -> None:
        """A packet in before the first random access point; with
        `lead`, the last LEAD_PACKETS stay."""
        self._prefix_in += 1
        if self._prefix_in == _RAP_WARN_PACKETS and not self._warned:
            self._warned = True
            logger.warning(f"msfts: no random access point in "
                           f"{_RAP_WARN_PACKETS} packets; nothing sent")
        if not self.lead:
            return
        size = TS_PACKET + self._pre
        over = len(self._pend) - LEAD_PACKETS * size
        if over > 0:
            self._drop(over)
            self.dropped += over // size
            self._pend_at = self._now
            if self._mark is not None:
                self._mark = max(0, self._mark - over)

    def _psi(self) -> None:
        """A PAT or PMT that differs from the last one."""
        p = self.psi
        if p.pmt is not None:
            first = next((s for s in p.streams if s[0] in _VIDEO_TYPES),
                         p.streams[0] if p.streams else (None, None))
            self._rap_type, self.rap_pid = first
        if not p.programs:
            return
        fields = self._declared()
        if self._fields is None:
            if p.ready:
                self._fields = fields
        elif fields != self._fields:
            self._fields = fields
            self._cut = True
        elif p.ready and self.groups:
            self.psi_changed = True

    def _next_generation(self, out: List[TsObject]) -> None:
        """End the open track before the PSI run that changed it; the
        run waits for the next track's first random access point."""
        head = len(self._pend) if self._mark is None else self._mark
        if self._open and head:
            self._emit(head, out)
        else:
            self._drop(head)
        self._mark = 0 if self._pend else None
        self.generation += 1
        self.groups = 0
        self._open = False
        self._key = False
        self._group_pts = None
        self.psi_changed = False
        self.bitrate = None
        self.bitrate_changed = False
        self._pcr0 = None

    def _append(self, data, pos: int) -> None:
        if not self._pend:
            self._pend_at = self._now
            self._pend_idx = self.packets_in - 1
        self._pend += data[pos - self._pre:pos + TS_PACKET]

    def _drop(self, size: int) -> None:
        del self._pend[:size]
        self._pend_idx += size // (TS_PACKET + self._pre)

    def _pcr_at(self, idx: int) -> Optional[int]:
        """Packet `idx` on the PCR timeline: between the PCRs around it,
        else at the rate of the last two."""
        pcrs = self._pcrs
        if not pcrs:
            return None
        after = next((k for k, (_, i) in enumerate(pcrs) if i >= idx), None)
        if after is not None and pcrs[after][1] == idx:
            return pcrs[after][0]
        if after is None:
            a, b = (pcrs[-2], pcrs[-1]) if len(pcrs) > 1 else (None, pcrs[-1])
        elif after == 0:
            a, b = (pcrs[0], pcrs[1]) if len(pcrs) > 1 else (None, pcrs[0])
        else:
            a, b = pcrs[after - 1], pcrs[after]
        if a is None or b[1] == a[1]:
            return b[0]
        return a[0] + (idx - a[1]) * (b[0] - a[0]) // (b[1] - a[1])

    def _emit(self, size: int, out: List[TsObject]) -> None:
        pend = self._pend
        key = self._key
        pts = self._rap_pts if key else None
        pcr = self._pcr_at(self._pend_idx)
        cut = False
        if self._slice_ticks:
            t = self._pend_at * 27 if pcr is None else pcr
            if key or self._slice_at is None or (pcr is None) != self._by_arrival:
                self._slice_at = t
                self._by_arrival = pcr is None
            elif t - self._slice_at >= self._slice_ticks:
                self._slice_at = t
                self.slices += 1
                cut = True
        out.append(TsObject(bytes(pend[:size]), key, self._pend_at,
                            self.generation, self.group_id, pts, pcr, cut))
        del pend[:size]
        self._pend_idx += size // (TS_PACKET + self._pre)
        self._in_group += 1
        self._key = False
        if self._mark is not None:
            self._mark -= size
        self._old -= size
        if self._old <= 0:
            self._old = 0
            self._pend_at = self._now

    def _emit_full(self, out: List[TsObject]) -> None:
        obj = self._obj
        if (self._mark is not None
                and len(self._pend) - self._mark
                > _RUN_PACKETS * (TS_PACKET + self._pre)):
            self._mark = None   # no random access point followed the PSI
        limit = len(self._pend) if self._mark is None else self._mark
        while limit >= obj:
            self._emit(obj, out)
            limit -= obj

    def _open_group(self, data, pos: int, out: List[TsObject]) -> None:
        """A random access point: what precedes the PSI run before it
        ends the open group, and the run opens the next with it; with no
        group open and `lead`, all that is held opens it. Object 0 holds
        the random access point (§5.2), so a lead of `packets` or more
        makes it longer."""
        head = len(self._pend) if self._mark is None else self._mark
        if self._open and head:
            self._emit(head, out)
        elif head and not self.lead:
            self._drop(head)
        self._mark = None
        self._key = True
        self._open = True
        self._in_group = 0
        self._prefix_in = 0
        self.groups += 1
        self.group_id += 1
        self._append(data, pos)
        if len(self._pend) > self._obj:
            self._emit(len(self._pend), out)
        self._emit_full(out)

    def _unwrap(self, pts: Optional[int]) -> Optional[int]:
        if pts is None:
            return None
        if self._pts_last is not None and pts < self._pts_last - (1 << 32):
            self._pts_base += 1 << 33
        self._pts_last = pts
        return self._pts_base + pts

    def _is_rap(self, data, pos: int) -> bool:
        end = pos + TS_PACKET
        off = pos + 4
        rai = False
        if data[pos + 3] & 0x20:
            alen = data[off]
            rai = bool(alen and data[off + 1] & 0x40)
            off += 1 + alen
        pts = _pes_pts(data, off, end)
        if not self.video:
            if pts is None:
                return False
            if (self._group_pts is not None
                    and 0 <= pts - self._group_pts < _AUDIO_GROUP_PTS):
                return False
            self._group_pts = pts
            self._rap_pts = self._unwrap(pts)
            return True
        if not rai and not self._key_syntax(data, off, end):
            return False
        self._rap_pts = self._unwrap(pts)
        return True

    def _key_syntax(self, data, off: int, end: int) -> bool:
        """A key frame's own syntax in the PES's first packet."""
        if off + 9 > end:
            return False
        es = off + 9 + data[off + 8]
        seg = bytes(data[es:end])
        t = self._rap_type
        if t in (0x01, 0x02):
            return any(code in seg for code in _MPEG2_KEY)
        if t not in (0x1B, 0x24):
            return False
        i = seg.find(_START)
        while 0 <= i < len(seg) - 3:
            h = seg[i + 3]
            if t == 0x1B and (h & 0x1F) in (5, 7):
                return True
            nal = (h >> 1) & 0x3F
            if t == 0x24 and (16 <= nal <= 23 or nal in (32, 33)):
                return True
            i = seg.find(_START, i + 3)
        return False

    def _pcr(self, data, pos: int) -> Optional[str]:
        """Keep the PCR on a continuous timeline; measure the mux rate
        from the packets between two a second or more apart. Returns a
        source PCR step's size, counted in pcr_steps."""
        if not data[pos + 3] & 0x20 or not data[pos + 4]:
            return None
        flags = data[pos + 5]
        if flags & 0x80:
            self._disc_flag = True
        if not flags & 0x10 or data[pos + 4] < 7:
            return None
        flagged, self._disc_flag = self._disc_flag, False
        b = data[pos + 6:pos + 12]
        pcr = ((b[0] << 25 | b[1] << 17 | b[2] << 9 | b[3] << 1 | b[4] >> 7)
               * 300 + ((b[4] & 1) << 8 | b[5]))
        idx = self.packets_in - 1
        pcrs = self._pcrs
        full = pcr + self._pcr_base
        if pcrs and full < pcrs[-1][0] - _PCR_WRAP // 2:
            self._pcr_base += _PCR_WRAP
            full += _PCR_WRAP
        step = None
        if pcrs:
            d = (full - pcrs[-1][0]) % _PCR_WRAP
            if d >= _PCR_WRAP // 2:
                d -= _PCR_WRAP
            if flagged or d < 0 or d > _PCR_JUMP:
                self.pcr_steps += 1
                step = f"{d // 27_000:+d} ms" + (
                    " (discontinuity_indicator)" if flagged else "")
        if pcrs and (flags & 0x80 or full < pcrs[-1][0]):
            # A discontinuity: go on where the last two PCRs put it.
            last, at = pcrs[-1]
            rate = ((last - pcrs[-2][0]) / (at - pcrs[-2][1])
                    if len(pcrs) > 1 and at > pcrs[-2][1] else 0)
            expect = last + int((idx - at) * rate)
            self._pcr_base += expect - full
            full = expect
        pcrs.append((full, idx))
        if self.bitrate is not None:
            return step
        if self._pcr0 is None or flags & 0x80:
            self._pcr0 = (pcr, self.packets_in)
            return step
        pcr0, n0 = self._pcr0
        dt = pcr - pcr0
        if not 0 < dt <= 10 * 27_000_000:
            self._pcr0 = (pcr, self.packets_in)
        elif dt >= 27_000_000:
            self.bitrate = ((self.packets_in - n0) * TS_PACKET * 8
                            * 27_000_000 // dt)
            self.bitrate_changed = True
        return step


# -- subscriber: objects back in order ---------------------------------

# The order a subscriber releases objects in, shared by every packaging.
PacketOrder = MediaOrder


# -- tracks ---------------------------------------------------------------

class PcrTimestamps:
    """draft-frindell-moq-timestamp timing for an mpeg2ts track, its
    objects placed by the PCR at their first packet on the ingest wall
    clock (POSIX, no CLOCK_ID).

    TIMESCALE 90 kHz, the PTS clock and the PCR base. TIMESTAMP_MAPPING
    (first group, W0, 0, 0) anchors every object at W0, the track's
    creation; each object's OBJECT_TIMESTAMP is the signed correction
    to its own time: its PCR plus the least arrival-minus-PCR offset of
    the last 5 to 10 s. A time is thus never later than its arrival,
    and follows a wall clock that steps or a source clock that drifts
    within that window. An arrival more than 1 s past its time (the
    source stalled, or a new timebase) starts the window over."""

    TIMESCALE = 90_000
    mapped = True
    group_multiplier = 0

    def __init__(self, first_group: int, wall0_us: int):
        self.first_group = first_group
        self.base = wall0_us * self.TIMESCALE // 1_000_000
        self._bucket = -1
        self._min = 0
        self._prev: Optional[int] = None

    def track_properties(self, vi64: bool) -> Dict[int, Any]:
        return {TIMESCALE: self.TIMESCALE,
                TIMESTAMP_MAPPING: encode_mapping(self.first_group,
                                                  self.base, 0, 0)}

    def wall_us(self, pcr: Optional[int], at_us: int) -> int:
        """An object's time on the ingest wall clock, µs: by its PCR
        (27 MHz) when it has one, else its arrival."""
        if pcr is None:
            return at_us
        us = pcr // 27
        off = at_us - us
        bucket = at_us // _OFFSET_WINDOW_US
        if bucket != self._bucket:
            self._prev = self._min if bucket == self._bucket + 1 else None
            self._bucket, self._min = bucket, off
        elif off < self._min:
            self._min = off
        prev = self._prev
        low = self._min if prev is None else min(self._min, prev)
        if off - low > _OFFSET_RESET_US:
            self._prev, self._min = None, off
            low = off
        return us + low

    def group_for(self, capture_us) -> None:
        return None

    def object_properties(self, group_id: int, object_id: int,
                          capture_us: int) -> Dict[int, Any]:
        c = capture_us * self.TIMESCALE // 1_000_000 - self.base
        return {OBJECT_TIMESTAMP: zigzag_encode(c)}


class MsftsTrackPublisher(LocTrackPublisher):
    """Publishes an mpeg2ts track: each send_frame() payload is one
    object of whole TS packets, a key frame opening a group at a random
    access point. No LOC property rides the objects; `frindell` (a
    PcrTimestamps) adds the draft-frindell-moq-timestamp ones.
    `pcr_steps` is the source PCR steps its packager has seen."""

    pcr_steps = 0
    _session_properties = False

    def __init__(self, session, namespace: str, trackname: str, *,
                 priority: int = 128, fetch_history_bytes: int = 0,
                 queue_size: int = 1024):
        super().__init__(session, namespace, trackname, priority=priority,
                         config_property=None, queue_size=queue_size,
                         fetch_history_bytes=fetch_history_bytes)

    def _timestamp_ids(self, session) -> tuple:
        return ()

    def _prepare(self, frame: LocFrame, group_id: int,
                 obj_id: int) -> Optional[bytes]:
        if self.frindell is not None and frame.capture_us is not None:
            frame.extensions = self.frindell.object_properties(
                group_id, obj_id, frame.capture_us)
        return frame.payload

    def _object_extensions(self, frame: LocFrame, group_start: bool,
                           session=None) -> Dict[int, Any]:
        """The object's own properties, shared by every peer."""
        return frame.extensions or {}


class MsftsTrackSubscriber(LocTrackSubscriber):
    """Subscribes to an mpeg2ts track. on_frame(frame, group_id,
    object_id) gets the objects in Group ID and Object ID order through
    a MediaOrder; on_arrival sees them as they arrive. Each frame
    carries `rx_ns`, its object's network arrival, and `src`, "live" or
    "fetch". An object that is not whole source packets of
    `packet_size` is rejected (`objects_rejected`). `order` counts late
    and skipped objects.

    With `deadline_s` (the subscription's delivery timeout) each object
    is due its media time plus that budget: its PCR, or the last one
    before it, through `playout_clock` (raw 27 MHz PCR to monotonic ns,
    None while unknown; a TsPlayout's pcr_wall_ns()) when set, else a
    MediaClock. Without it the order holds `hold_s` from its last
    progress.

    With `repair_s`, Objects the subscription will not deliver (the rest
    of a group whose stream was reset other than by DELIVERY_TIMEOUT,
    groups skipped over but not right after such a reset, objects the
    order has waited half its hold or budget for)
    are FETCHed from the publisher one subscriber priority below the
    subscription, when the time before the order passes them exceeds the
    session's smoothed RTT (`repairs_skipped` otherwise). The order waits
    for a repair only until its own deadline, which repaired Objects do
    not extend: one is placed if the order has not passed it, else
    dropped (`repairs_late`). A FETCH not
    done in `repair_s` is cancelled: `repairs` FETCHes sent, `repaired`
    Objects placed, `repairs_expired` given up. A FETCH refused, cut
    short or empty is sent again through each session `repair_sources()`
    returns, in turn, within the same budget.

    Once a subgroup other than 0 is seen the track is sliced (`sliced`):
    a subgroup's FIN no longer ends its group, End of Group does, and a
    reset loses, or repairs, only the rest of that subgroup. `resets`
    counts the subgroup streams that ended in one. With a deadline the
    objects behind a reset wait until due, as behind any other gap.

    `object_log` (tsplayout.ObjectLog) records each object as received
    and as output or discarded.

    With `fill`, a direct subscribe() also asks for the open group from
    Object 0 up to the Largest Object SUBSCRIBE_OK reports: d20+ by
    FILL_PARAMETERS (d22 §3.4), earlier drafts by a Relative Joining
    FETCH with Joining Start 0 (d16 §9.16.2, d18 §10.12.2), one subscriber
    priority ahead of live, and cancelled once given up. The order
    starts at that group's head, so fill and live objects go out as one
    run: fill objects go out as they come, however old, for a decoder to
    catch up to live with. With a budget or `playout` they wait for the
    first live one, and with `playout` for the clock's reference
    (`live_pcr`): the first live PCR, at its arrival or, if sooner, when
    it would have come had the Largest Object come with SUBSCRIBE_OK. The
    fill is given up the budget or `fill_limit_s`, the smaller, after the
    first object of either, or once its rate shows it will take longer.
    When the live objects start in a later group, the order starts there
    if the rest of the fill's group will not come (the publisher was
    paused, and resumes at its next one), or if the fill's head is older
    than that limit. `filled` counts fill objects placed, `fill_late`
    those the order had passed."""

    # Longest a fill may take; the order stops waiting for it sooner.
    FILL_TIMEOUT_S = 30.0

    def __init__(self, session, namespace: str,
                 trackname: Optional[str] = None, *,
                 packet_size: int = TS_PACKET, hold_s: float = HOLD_S,
                 on_frame: Optional[Callable] = None,
                 on_arrival: Optional[Callable] = None,
                 auth_token: Optional[bytes] = None,
                 timestamp_errors: str = 'cancel',
                 repair_s: float = 0.0, deadline_s: float = 0.0,
                 fill: bool = False):
        super().__init__(session, namespace, cast(str, trackname),
                         on_frame=on_frame, auth_token=auth_token,
                         on_arrival=on_arrival,
                         timestamp_errors=timestamp_errors)
        self.packet_size = packet_size
        self.order = MediaOrder(hold_s, budget_s=deadline_s or None)
        self.playout_clock: Optional[Callable[[int], Optional[int]]] = None
        self._clock = MediaClock()
        # The last live PCR (27 MHz, unwrapped); the media time of the
        # last live and last fetched object, for objects with no PCR.
        self._pcr: Optional[int] = None
        self._media_at: Dict[bool, float] = {}
        self.repair_s = repair_s
        self.repairs = 0
        self.repaired = 0
        self.repairs_expired = 0
        self.repairs_skipped = 0
        self._top: Dict[int, int] = {}
        self._top_group: Optional[int] = None
        self.resets = 0
        self.sliced = False
        # (group, subgroup) -> its largest Object ID, once sliced.
        self._sg_top: Dict[Tuple[int, int], int] = {}
        self._sg_group = -1
        # The object being delivered opens a subgroup other than 0.
        self._starting = False
        # The last group a DELIVERY_TIMEOUT reset ended at the top.
        self._dt_group: Optional[int] = None
        # (session, Request ID) -> [span, groups, due, sessions tried,
        # Objects brought].
        self._repairs: Dict[Tuple[Any, int], list] = {}
        # Gaps already FETCHed after a stall.
        self._stalls: Set[Tuple[int, int]] = set()
        # Groups whose skipped repair was logged.
        self._skip_logged: Set[int] = set()
        # Other sessions a repair may try when `session` cannot serve it.
        self.repair_sources: Optional[Callable[[], list]] = None
        self._timer = None
        self._due: Optional[float] = None
        # The object being handled: its receive time (µs) and source.
        self._rx_us: Optional[int] = None
        self._src = 'live'
        self.object_log: Optional[ObjectLog] = None
        # The last group a skip was logged in.
        self._skip_group: Optional[int] = None
        # Set at End of Track or PUBLISH_DONE; on_end() is then called.
        self.ended = False
        self.on_end: Optional[Callable[[], None]] = None
        self.on_done = self._done
        self.repair_priority = MOQT_DEFAULT_PRIORITY + 1
        self.fill_priority = MOQT_DEFAULT_PRIORITY - 1
        self.fill = fill
        self.fill_limit_s: Optional[float] = None
        self.playout = False
        # The first live PCR (27 MHz), when it is at the live edge,
        # monotonic ns, and its PID.
        self.live_pcr: Optional[Tuple[int, int, int]] = None
        # While live objects follow SUBSCRIBE_OK's Largest without a gap:
        # when it came, the next Location, the bytes since Largest, and
        # those before the first live PCR.
        self._edge: Optional[Tuple[float, Tuple[int, int], int,
                                   Optional[int]]] = None
        # When the SUBSCRIBE was sent, monotonic s.
        self.asked_at: Optional[float] = None
        self.filled = 0
        self.fill_late = 0
        # The fill's Request ID and the Location it ends at, inclusive.
        self._fill_rid: Optional[int] = None
        self._fill_end: Optional[Tuple[int, int]] = None
        self._filling = False
        self._pending_fill = False
        self._fill_wait: List[tuple] = []
        self._fill_over = False
        self._fill_timer: Optional[asyncio.TimerHandle] = None
        self._fill_due: Optional[float] = None
        # _fill_fits()'s step at hand: its start, length and bytes; the
        # bytes of the best one before and the growth from one to the next.
        self._fill_step: Tuple[float, float, int, float, float] = (
            0.0, 0.0, 0, 0.0, 0.0)
        # The fill's group, and whether its end, or a live object of it,
        # has come; the first live object's group.
        self._join_group: Optional[int] = None
        self._join_goes_on = False
        self._live_group: Optional[int] = None
        # The live objects' clock is known.
        self._live_ready = False

    @property
    def repairs_late(self) -> int:
        return self.order.late_fetched

    async def subscribe(self, *args, priority: Optional[int] = None,
                        **kwargs):
        live = MOQT_DEFAULT_PRIORITY if priority is None else priority
        self.repair_priority = min(255, live + 1)
        self.fill_priority = max(0, live - 1)
        self.asked_at = _loop_time()
        if self.fill and self.trackname is not None and not args and not (
                kwargs.keys() & {'filter_type', 'location_filter'}):
            self._fill_ask(kwargs)
        await super().subscribe(*args, priority=priority, **kwargs)
        self.session.register_stream_end_handler(self.track_alias,
                                                 self._stream_ended)

    def _fill_ask(self, kwargs: dict) -> None:
        """Have the SUBSCRIBE in `kwargs` bring the open group's head."""
        self._fill_end = None
        self._pending_fill = True
        if not self.session._profile.fetch_location_filter:
            return
        params = dict(kwargs.get('parameters') or {})
        params[D20ParamType.FILL_PARAMETERS] = {
            ParamType.SUBSCRIBER_PRIORITY: self.fill_priority,
            ParamType.LOCATION_FILTER: LocationFilter.relative(1)}
        kwargs['parameters'] = params

        def sent(request_id: int) -> None:
            self._fill_rid = request_id
            self.session.register_fetch_object_handler(
                request_id, self._on_fill_object)
        kwargs['on_sent'] = sent

    def take_track_properties(self, msg) -> None:
        super().take_track_properties(msg)
        if self._pending_fill:
            self._pending_fill = False
            self._fill_start(msg)

    def _fill_start(self, ok) -> None:
        """SUBSCRIBE_OK: start the order at the head of the group its
        Largest Object is in, and fetch that head below d20."""
        largest = (getattr(ok, 'largest_group_id', None),
                   getattr(ok, 'largest_object_id', None))
        if not getattr(ok, 'content_exists', 0) or None in largest:
            # Nothing published yet: the subscription starts at 0.
            self._end_fill_ask()
            return
        g, o = largest
        self._fill_end = (g, o)
        self._join_group = g
        self._edge = (_loop_time(), (cast(int, g), cast(int, o) + 1), 0, None)
        if not self.order.started:
            self.order.start_at(g, 0)
        session = self.session
        if session._profile.fetch_location_filter:
            rid = self._fill_rid
            if rid is None:
                return
            reply = None
        else:
            try:
                msg = session.joining_fetch(
                    ok.request_id, joining_start=0,
                    fetch_type=FetchType.RELATIVE_JOINING,
                    subscriber_priority=self.fill_priority)
            except Exception as e:
                logger.warning(f"msfts: {self.trackname}: joining FETCH "
                               f"not sent: {e}")
                self._fill_over = True
                self._fill_failed()
                return
            rid = self._fill_rid = msg.request_id
            session.register_fetch_object_handler(rid, self._on_fill_object)
            reply = session._await_response(rid)
        asyncio.ensure_future(self._await_fill(rid, reply, _loop_time()))

    def _end_fill_ask(self) -> None:
        rid, self._fill_rid = self._fill_rid, None
        if rid is not None:
            self.session.unregister_fetch_object_handler(rid)

    async def _await_fill(self, rid: int, reply, t0: float) -> None:
        ok = True
        if reply is not None:
            try:
                await reply
            except MOQTRequestError as e:
                logger.info(f"msfts: {self.trackname}: joining FETCH "
                            f"refused: {e}")
                ok = False
            except Exception:
                ok = False
        if ok:
            ok = await self.session.await_fetch_done(
                rid, timeout=self.FILL_TIMEOUT_S)
            if not ok:
                cancel = getattr(self.session, 'cancel_fetch', None)
                if cancel is not None:
                    cancel(rid)
        if self._fill_rid != rid:
            return                              # given up
        self._fill_rid = None
        end = self._fill_end
        self._end_fill()
        logger.info(f"msfts: {self.trackname}: fill to "
                    f"{end[0] if end else '?'}.{end[1] if end else '?'} "
                    f"{'done' if ok else 'failed'} in "
                    f"{(_loop_time() - t0) * 1000:.0f} ms: {self.filled} "
                    f"objects, {self.fill_late} late, "
                    f"{len(self._fill_wait)} held")

    def _end_fill(self) -> None:
        self._fill_over = True
        if self._fill_timer is not None:
            self._fill_timer.cancel()
            self._fill_timer = None
        self._meet_live()

    def _limit(self) -> Optional[float]:
        """How long the fill may take, None for no limit."""
        limits = [s for s in (self.order.budget_s, self.fill_limit_s) if s]
        return min(limits) if limits else None

    def _start_fill_budget(self) -> None:
        """The first object of the join, fill or live, has come."""
        limit = self._limit()
        if (limit is None or self._fill_due is not None or self._fill_over
                or self._join_group is None):
            return
        self._fill_due = _loop_time() + limit
        self._fill_timer = asyncio.get_running_loop().call_later(
            limit, self._give_up_fill)

    def _fill_fits(self, msg) -> bool:
        """Whether the rest of the fill can arrive by `_fill_due`. Judged
        once per step, a round trip or a tenth of the limit if longer: each
        one to come brings what the best so far did, grown by the recent
        growth, which is at first a doubling per round trip."""
        end, due, limit = self._fill_end, self._fill_due, self._limit()
        if (end is None or due is None or limit is None
                or msg.group_id != end[0]):
            return True
        now, size = _loop_time(), len(msg.payload or b'')
        at, step, got, best, grow = self._fill_step
        if at and now - at < step:
            self._fill_step = (at, step, got + size, best, grow)
            return True
        rtt = _srtt_s(self.session)
        if rtt is None:
            return True
        per = got * step / (now - at)
        step = max(rtt, limit / 10)
        top = 2 ** min(step / rtt, 32.0)
        if best:
            grow = math.sqrt(grow * min(top, max(1.0, per / best)))
        best = max(best, per)
        self._fill_step = (now, step, size, best, grow or top)
        if not at:
            return True
        steps = max(0.0, due - now) / step
        room = best * (steps if grow < 1.01 else
                       grow * (grow ** steps - 1) / (grow - 1))
        return (end[1] - msg.object_id) * size <= room

    def _give_up_fill(self) -> None:
        """The fill has not come, or will not come, in time."""
        rid, self._fill_rid = self._fill_rid, None
        if self._fill_over:
            return
        self._fill_wait.clear()
        cancel = getattr(self.session, 'cancel_fetch', None)
        if rid is not None and cancel is not None:
            cancel(rid)
        logger.info(f"msfts: {self.trackname}: fill given up after "
                    f"{self.filled} objects")
        self._end_fill()

    def _outdated(self) -> bool:
        """The first live object opens a later group, and the fill's head
        is older than live objects may wait: no use to a decoder."""
        limit, live = self._limit(), self.live_pcr
        if (limit is None or live is None or self._live_group is None
                or self._join_group is None
                or self._live_group <= self._join_group):
            return False
        head = next((raw for raw in (first_pcr(m.payload, self.packet_size)
                                     for m, *_ in self._fill_wait
                                     if m.payload) if raw is not None), None)
        return head is not None and (
            (live[0] - head) % _PCR_WRAP / 27_000_000
            + _loop_time() - live[1] / 1e9) > limit

    def _past_fill(self) -> bool:
        """The live objects start in a later group than the fill's, with no
        sign of the rest of that one."""
        join, live = self._join_group, self._live_group
        return (join is not None and live is not None and live > join
                and not self._join_goes_on and not self.order.ended(join))

    def _fill_waits(self) -> bool:
        """With a budget or playout, fill objects wait for the first live
        object, and when that is in a later group for the fill to end."""
        return (self.order.budget_s is not None or self.playout) and (
            not self._live_ready or not self._fill_over
            and (self._live_group or 0) > (self._join_group or 0))

    def _meet_live(self) -> None:
        """The fill ended or the first live object came: go on from the
        one to the other."""
        if self._fill_waits():
            return
        if self._fill_over and (self._past_fill() or self._outdated()):
            self._join_group = self._fill_end = None
            self._release(self.order.skip_to(cast(int, self._live_group), 0,
                                             _loop_time()))
        self._flush_fill()
        end = self._fill_end
        if self._fill_over and end is not None and not self.order.passed(
                *end):
            self._fill_failed()

    def _fill_failed(self) -> None:
        """Stop waiting for the rest of the fill: on to the live
        objects held."""
        end, self._fill_end = self._fill_end, None
        if end is not None:
            self._release(self.order.skip_to(end[0], end[1] + 1,
                                             _loop_time()))

    def _on_fill_object(self, msg, size, recv_us, request_id) -> None:
        if request_id != self._fill_rid:
            return
        if (msg.group_id == self._join_group
                and getattr(msg, 'status', None) in (
                    ObjectStatus.END_OF_GROUP, ObjectStatus.END_OF_TRACK)):
            self._join_goes_on = True
        self._start_fill_budget()
        if not self._fill_fits(msg):
            self._give_up_fill()
            return
        if self._fill_waits():
            self._fill_wait.append((msg, size, recv_us))
            if (self.live_pcr is not None and not self._live_ready
                    and self._settle_live_pcr(self._fill_byte_s())):
                self._live_ready = True
                self._meet_live()
            return
        self._flush_fill()
        self._fill_object(msg, size, recv_us)

    def _fill_object(self, msg, size, recv_us) -> None:
        self._src, self._filling = 'fetch', True
        try:
            self._on_object(msg, size, recv_us, msg.group_id,
                            getattr(msg, 'subgroup_id', 0))
        finally:
            self._src, self._filling = 'live', False

    def _flush_fill(self) -> None:
        """Place the fill objects held for the first live one."""
        wait, self._fill_wait = self._fill_wait, []
        for args in wait:
            self._fill_object(*args)

    def _stream_ended(self, group_id, subgroup_id, clean=True,
                      reset_code=0) -> None:
        self.resets += not clean
        if not clean:
            self._edge = None
        if subgroup_id and not self.sliced:
            self.sliced = True
            self.order.reopen(group_id)
        if self.sliced:
            self._slice_ended(group_id, subgroup_id or 0, clean, reset_code)
            return
        if not clean and self.repair_s:
            if reset_code == StreamResetCode.DELIVERY_TIMEOUT:
                # Too late to repair, as are the groups the publisher
                # skips right after it.
                if self._top_group is None or group_id >= self._top_group:
                    self._top_group = self._dt_group = group_id
            elif self._repair(group_id, self._top.get(group_id, -1) + 1,
                              group_id):
                return
        self._release(self.order.end_group(group_id, _loop_time()))

    def _slice_ended(self, group: int, subgroup: int, clean: bool,
                     reset_code: int = 0) -> None:
        """A sliced track's subgroup stream ended: a reset loses the rest
        of it, up to the next subgroup start, unless repaired."""
        if clean:
            return
        first = self._sg_top.get((group, subgroup), subgroup - 1) + 1
        if self._fill_end is not None and group == self._fill_end[0]:
            # The fill brings the objects up to its end.
            first = max(first, self._fill_end[1] + 1)
        if self.repair_s:
            if reset_code == StreamResetCode.DELIVERY_TIMEOUT:
                # Too late to repair, as is what the publisher skips next.
                if self._top_group is None or group >= self._top_group:
                    self._top_group = self._dt_group = group
                self._stalls.add((group, first))
            else:
                later = [s for g, s in self._sg_top
                         if g == group and s > subgroup]
                if self._repair(group, first, group,
                                end_object=min(later) if later else 0):
                    return
        self._release(self.order.cut(group, first, _loop_time()))

    def _on_object(self, msg, size, recv_us, group_id, subgroup_id) -> None:
        status = getattr(msg, "status", None)
        gid = getattr(msg, 'group_id', None)
        gid = group_id if gid is None else gid
        if self._src == 'live' and gid == self._join_group:
            self._join_goes_on = True
        if subgroup_id:
            if not self.sliced:
                # A FIN of this group's subgroup 0 did not end it.
                self.sliced = True
                self.order.reopen(gid)
            self._starting = msg.object_id == subgroup_id
        if self.repair_s and status in (None, ObjectStatus.NORMAL):
            self._seen(gid, msg.object_id)
        # An object rebuilt by FEC names no subgroup.
        if self.sliced and self._src != 'fec':
            if gid > self._sg_group:
                self._sg_group = gid
                for k in [k for k in self._sg_top if k[0] < gid - 8]:
                    del self._sg_top[k]
            k = (gid, subgroup_id or 0)
            if msg.object_id > self._sg_top.get(k, -1):
                self._sg_top[k] = msg.object_id
        self._rx_us = recv_us
        if self.object_log is not None and status in (None,
                                                      ObjectStatus.NORMAL):
            self.object_log.received(
                self.trackname, gid,
                None if self._src == 'fec' else subgroup_id or 0,
                msg.object_id, len(msg.payload), recv_us, self._src)
        super()._on_object(msg, size, recv_us, group_id, subgroup_id)
        self._starting = False
        if status in (ObjectStatus.END_OF_GROUP, ObjectStatus.END_OF_TRACK):
            gid = getattr(msg, 'group_id', None)
            gid = gid if gid is not None else group_id
            self._release(self.order.end_group(gid, _loop_time()))
        if status == ObjectStatus.END_OF_TRACK:
            self._done(None)

    def _seen(self, group: int, obj: int) -> None:
        """Track the highest Object per group; a jump over whole groups
        repairs them, and on a sliced track a new group first seen past
        its start repairs its head."""
        top = self._top_group
        if top is not None and group > top + 1 and top != self._dt_group:
            self._repair(top + 1, 0, group - 1)
        if (top is not None and group > top and obj and self.sliced
                and top != self._dt_group):
            self._repair(group, 0, group, end_object=obj)
        if top is None or group > top:
            self._top_group = group
            for g in [g for g in self._top if g < group - 8]:
                del self._top[g]
        if obj > self._top.get(group, -1):
            self._top[group] = obj

    def _repair(self, first_group: int, first_object: int,
                last_group: int, end_object: int = 0) -> bool:
        """FETCH {first_group, first_object} to the end of last_group, or
        to just before {last_group, end_object} when end_object is set,
        if it can arrive before the order passes it, and have the order
        wait for those groups. A group the FETCH ends partway through is
        not ended by it. False when not sent."""
        groups = range(first_group, last_group + (0 if end_object else 1))
        now = _loop_time()
        left = self.order.left(first_group, first_object, now)
        if not _in_time(self.session, left):
            self._skipped(first_group, left, self.session)
            return False
        self.order.wait(groups)
        span = (first_group, first_object, last_group, end_object)
        if self._send_repair(span, groups, now + self.repair_s,
                             self.session, []):
            return True
        self._end_repair(groups)
        return False

    def _skipped(self, group: int, left: float, session) -> None:
        self.repairs_skipped += 1
        if group in self._skip_logged:
            return
        self._skip_logged = {g for g in self._skip_logged if g > group - 8}
        self._skip_logged.add(group)
        rtt = _srtt_s(session)
        logger.debug(f"msfts: {self.trackname}: no repair from group "
                     f"{group}: {left * 1000:.0f} ms left, smoothed RTT "
                     f"{'?' if rtt is None else f'{rtt * 1000:.0f}'} ms")

    def _send_repair(self, span: tuple, groups: range, due: float,
                     session, tried: list) -> bool:
        """FETCH `span` through `session`; False when it cannot be sent."""
        first_group, first_object, last_group, end_object = span
        try:
            msg = session.fetch(
                self.namespace, self.trackname,
                subscriber_priority=self.repair_priority,
                start_group=first_group, start_object=first_object,
                end_group=last_group, end_object=end_object,
                on_object=partial(self._on_fetch_object, session))
        except Exception as e:
            logger.warning(f"msfts: {self.trackname}: repair of groups "
                           f"{first_group}-{last_group} not sent: {e}")
            return False
        self.repairs += 1
        tried.append(session)
        key = (session, msg.request_id)
        self._repairs[key] = [span, groups, due, tried, 0]
        asyncio.ensure_future(self._await_repair(key))
        return True

    def _on_fetch_object(self, session, msg, size, recv_us,
                         request_id) -> None:
        rep = self._repairs.get((session, request_id))
        if rep is None:
            return
        if getattr(msg, "status", None) in (None, ObjectStatus.NORMAL):
            rep[4] += 1
        self._src = 'fetch'
        try:
            self._on_object(msg, size, recv_us, msg.group_id,
                            getattr(msg, 'subgroup_id', 0))
        finally:
            self._src = 'live'

    async def _await_repair(self, key: Tuple[Any, int]) -> None:
        session, request_id = key
        rep = self._repairs.get(key)
        if rep is None:
            return
        span, groups, due, tried, _ = rep
        done = await session.await_fetch_done(
            request_id, timeout=max(0.0, due - _loop_time()))
        rep = self._repairs.pop(key, None)
        got = rep[4] if rep is not None else 0
        if not done:
            cancel = getattr(session, 'cancel_fetch', None)
            if cancel is not None:
                cancel(request_id)
        if not done or not got:
            # Refused, cut short or empty: another source may hold it.
            now = _loop_time()
            left = min(due - now, self.order.left(span[0], span[1], now))
            late = None
            for alt in (self.repair_sources() if self.repair_sources
                        else ()):
                if alt in tried:
                    continue
                if not _in_time(alt, left):
                    late = alt
                elif self._send_repair(span, groups, due, alt, tried):
                    return
            if late is not None:
                self._skipped(span[0], left, late)
        if not done:
            self.repairs_expired += 1
        self._end_repair(groups)

    def _end_repair(self, groups: range) -> None:
        now = _loop_time()
        for g in groups:
            self._release(self.order.end_group(g, now))

    def _done(self, msg) -> None:
        if self.ended:
            return
        self.ended = True
        self.flush()
        if self.on_end is not None:
            self.on_end()

    def _unpackage(self, msg, group_id: int) -> Optional[bytes]:
        payload = bytes(msg.payload)
        try:
            check_payload(payload, self.packet_size)
        except MsftsError as e:
            self.objects_rejected += 1
            if self.objects_rejected <= 3:
                logger.warning(f"msfts: {self.trackname}: object "
                               f"{group_id}.{msg.object_id} rejected: {e}")
            self._dropped(group_id, msg.object_id, 'rejected')
            now = _loop_time()
            self._release(self.order.push(
                group_id, msg.object_id, None, now,
                fetched=self._src == 'fetch' and not self._filling,
                start=self._starting,
                media_at=self._media_time(payload, now)))
            return None
        return payload

    def _deliver(self, frame: LocFrame, group_id: int,
                 object_id: int) -> None:
        if self._filling:
            self._deliver_fill(frame, group_id, object_id)
            return
        fetched = self._src == 'fetch'
        frame.rx_ns = None if self._rx_us is None else self._rx_us * 1000
        frame.src = self._src
        order = self.order
        start = self._starting
        now = _loop_time()
        media_at = self._media_time(frame.payload, now)
        if not fetched and not self._live_ready:
            self._first_live(frame.payload, group_id, object_id, now)
            now = _loop_time()
        early, behind = order.early, order.late + order.late_fetched
        out = order.push(group_id, object_id, frame, now, fetched=fetched,
                         start=start, media_at=media_at)
        if order.early != early:
            self._dropped(group_id, object_id, 'early')
        elif order.late + order.late_fetched != behind:
            self._dropped(group_id, object_id, 'late')
        elif fetched:
            self.repaired += 1
        self._release(out)

    def _first_live(self, payload, group_id: int, object_id: int,
                    now: float) -> None:
        """The first live object, or with `playout` those up to the one
        that settles `live_pcr`."""
        if self._live_group is None:
            self._live_group = group_id
            self._start_fill_budget()
        if (self._date_live_pcr(payload, (group_id, object_id), now)
                or not self.playout):
            self._live_ready = True
            if self._join_group is not None:
                self._meet_live()

    def _date_live_pcr(self, payload, at: Tuple[int, int],
                       now: float) -> bool:
        """Set `live_pcr` from the live object at Location `at`. True once
        settled: to date it from SUBSCRIBE_OK takes the byte rate between
        two PCRs, the fill's or live ones."""
        first, edge = self.live_pcr, self._edge
        found = _find_pcr(payload, self.packet_size, first and first[2])
        if first is None and found is not None:
            first = self.live_pcr = (found[1], int(now * 1e9), found[2])
        if edge is None or not self.playout or not self._follows(at, now):
            self._edge = None
            return first is not None
        ok_at, _, size, lead = edge
        rate = None
        if found is not None and first is not None:
            pos = size + found[0]
            if lead is None:
                lead, rate = pos, self._fill_byte_s()
            else:
                rate = _byte_s(first[0], found[1], pos - lead)
                if rate is None:
                    self._edge = None
                    return True
        self._edge = (ok_at, (at[0], at[1] + 1), size + len(payload), lead)
        return self._settle_live_pcr(rate)

    def _follows(self, at: Tuple[int, int], now: float) -> bool:
        """The live object at `at` is the next one after Largest and those
        since, and not from a publisher that went on long after."""
        if (self._edge is None
                or now > self._edge[0] + (self._limit() or 0.0) + 1.0):
            return False
        _, (group, obj), size, _ = self._edge
        return at == (group, obj) or (
            at == (group + 1, 0) and size > 0 and self.order.ended(group))

    def _settle_live_pcr(self, rate: Optional[float]) -> bool:
        first, edge = self.live_pcr, self._edge
        if rate is None or first is None or edge is None or edge[3] is None:
            return False
        self.live_pcr = (first[0], min(
            first[1], int((edge[0] + rate * edge[3]) * 1e9)), first[2])
        return True

    def _fill_byte_s(self) -> Optional[float]:
        """Seconds of media per byte, by the first two PCRs of the fill
        objects held."""
        size, first, after = 0, None, None
        for msg, *_ in self._fill_wait:
            if after is not None and msg.object_id != after:
                return None
            after = msg.object_id + 1
            payload = msg.payload or b''
            found = _find_pcr(payload, self.packet_size, first and first[2])
            if found is not None:
                if first is not None:
                    return _byte_s(first[1], found[1],
                                   size + found[0] - first[0])
                first = (size + found[0], found[1], found[2])
            size += len(payload)
        return None

    def _dropped(self, group_id: int, object_id: int, reason: str) -> None:
        if self.object_log is not None:
            self.object_log.discarded(self.trackname, group_id, object_id,
                                      reason)

    def _deliver_fill(self, frame: LocFrame, group_id: int,
                      object_id: int) -> None:
        """A fill object: placed as live (its release is progress)
        unless the order passed it."""
        frame.rx_ns = None if self._rx_us is None else self._rx_us * 1000
        frame.src = 'fetch'
        order = self.order
        if order.passed(group_id, object_id):
            self.fill_late += 1
            self._dropped(group_id, object_id, 'late')
            return
        now = _loop_time()
        self.filled += 1
        self._release(order.push(group_id, object_id, frame, now,
                                 start=self._starting,
                                 media_at=self._media_time(frame.payload,
                                                           now)))

    def flush(self) -> None:
        """Release everything held, in order (the track is ending)."""
        if self._fill_timer is not None:
            self._fill_timer.cancel()
            self._fill_timer = None
        self._flush_fill()
        self._release(self.order.drain())

    def _release(self, released: List[tuple]) -> None:
        log = self.object_log
        for g, o, frame in released:
            if frame is None:
                continue
            if log is not None:
                log.output(self.trackname, g, o)
            if self.on_frame:
                self.on_frame(frame, g, o)
        due = self.order.deadline
        if due is not None and self._stall() is not None:
            # A stall is FETCHed halfway, while it can still arrive.
            due -= self.order.span / 2
        if due == self._due:
            return
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self._due = due
        if due is not None:
            self._timer = asyncio.get_running_loop().call_at(due,
                                                             self._on_timer)

    def _stall(self) -> Optional[Tuple[int, int, int]]:
        """The gap the order waits for, if no repair has asked for it."""
        gap = self.order.gap() if self.repair_s else None
        if gap is None or gap[:2] in self._stalls:
            return None
        at = gap[:2]
        for (fg, fo, lg, eo), *_ in self._repairs.values():
            if (fg, fo) <= at and (at[0] < lg or (at[0] == lg and (
                    not eo or at[1] < eo))):
                return None
        return gap

    def _on_timer(self) -> None:
        self._timer = None
        self._due = None
        if self._fill_timer is not None:
            # What is due waits for the fill.
            self._fill_timer.cancel()
            self._give_up_fill()
            self._release([])
            return
        gap = self._stall()
        if gap is not None:
            g, first, end = gap
            self._stalls = {k for k in self._stalls if k[0] > g - 8}
            self._stalls.add((g, first))
            if self._repair(g, first, g, end_object=end):
                logger.info(f"msfts: {self.trackname}: no object "
                            f"{g}.{first} in {self.order.span / 2:g} s; "
                            f"fetching it")
            self._release([])
            return
        released = self.order.timeout(_loop_time())
        if released and released[0][0] != self._skip_group:
            self._skip_group = released[0][0]
            why = ("past its deadline" if self.order.budget_s
                   else f"in {self.order.hold_s:g} s")
            logger.warning(f"msfts: {self.trackname}: no end of the open "
                           f"group {why}; skipped ahead")
        self._release(released)

    def _media_time(self, payload, now: float) -> Optional[float]:
        """The object's media time on the loop clock, s: by its first
        PCR, or the last one before it; None without a budget or a PCR
        yet, or when the playout clock puts it implausibly far off."""
        if self.order.budget_s is None:
            return None
        fetched = self._src == 'fetch'
        raw = first_pcr(payload, self.packet_size)
        if raw is None:
            return self._media_at.get(fetched)
        last = self._pcr
        full = raw if last is None else last + (raw - last) % _PCR_WRAP
        if last is not None and full - last >= _PCR_WRAP // 2:
            full -= _PCR_WRAP
        if not fetched:
            self._pcr = full
        at = None
        clock = self.playout_clock
        if clock is not None:
            ns = clock(raw)
            if ns is not None and abs(ns / 1e9 - now) < MediaClock.JUMP_S:
                at = ns / 1e9
        if at is None:
            at = self._clock.at(full / 27_000_000, now, not fetched)
        self._media_at[fetched] = at
        return at


def _find_pcr(payload, packet_size: int, pid: Optional[int] = None
              ) -> Optional[Tuple[int, int, int]]:
    """The first PCR among an object's packets, of `pid` if given: its
    packet's offset, the PCR (27 MHz) and its PID; or None."""
    pre = packet_size - TS_PACKET
    for i in range(pre, len(payload) - TS_PACKET + 1, packet_size):
        if (payload[i + 3] & 0x20 and payload[i + 4] >= 7
                and payload[i + 5] & 0x10):
            at = (payload[i + 1] & 0x1F) << 8 | payload[i + 2]
            if pid is not None and at != pid:
                continue
            b = payload[i + 6:i + 12]
            return i, ((b[0] << 25 | b[1] << 17 | b[2] << 9 | b[3] << 1
                        | b[4] >> 7) * 300 + ((b[4] & 1) << 8 | b[5])), at
    return None


def _byte_s(pcr: int, later: int, size: int) -> Optional[float]:
    """Seconds of media per byte between two PCRs `size` bytes apart; None
    across a discontinuity."""
    span = (later - pcr) % _PCR_WRAP / 27_000_000
    return span / size if size > 0 and span < MediaClock.JUMP_S else None


def first_pcr(payload, packet_size: int = TS_PACKET) -> Optional[int]:
    """The first PCR (27 MHz) among an object's packets, or None."""
    found = _find_pcr(payload, packet_size)
    return None if found is None else found[1]


def _srtt_s(session) -> Optional[float]:
    """The session's smoothed RTT in seconds; None when unknown."""
    stats = getattr(session, '_path_stats', None)
    rtt = stats().get('rtt') if callable(stats) else None
    return rtt / 1e6 if rtt else None


def _in_time(session, left: float) -> bool:
    """A FETCH through `session` can arrive in the `left` seconds before
    its data is passed: more than the smoothed RTT, or any when unknown."""
    rtt = _srtt_s(session)
    return left > (rtt or 0.0)


def _loop_time() -> float:
    try:
        return asyncio.get_running_loop().time()
    except RuntimeError:
        return time.monotonic()


__all__ = [
    "TS_PACKET", "M2TS_PACKET", "MIME_TYPE", "DEFAULT_PACKETS", "FLUSH_S",
    "HOLD_S", "MODES", "MODE_UNMODIFIED_PROGRAM",
    "MODE_UNMODIFIED_MULTIPLEX", "MODE_PER_PROGRAM", "MODE_ES_PACKETS",
    "MsftsError", "MsftsTrack", "TsObject", "TsPackager", "PacketOrder",
    "first_pcr",
    "PcrTimestamps", "MsftsTrackPublisher", "MsftsTrackSubscriber",
    "check_payload",
    "catalog_track", "init_data_ref", "track_init", "track_issues",
]
