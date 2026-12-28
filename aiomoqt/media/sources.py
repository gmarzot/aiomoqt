"""Pure-python media sources for the LOC demo pipeline.

- pcm_tone_frames: synthesized pcm-s16 audio (a WebCodecs registry
  codec — no encoder needed).
- Mp4AvcReader: minimal ISO-BMFF reader for one H.264 video track.
  MP4 samples are 4-byte-length-prefixed AVC — byte-identical to LOC's
  "canonical" payload form (loc-02 §2.1.3) — and the avcC box contents
  are the VIDEO_CONFIG extradata. No decode, no re-encode, no deps.
- split_annexb / annexb_is_keyframe: helpers for Annex-B input
  (e.g. an ffmpeg pipe), LOC §2.1.4 form.
"""
from __future__ import annotations

import itertools
import logging
import math
import struct
from dataclasses import dataclass
from fractions import Fraction
from typing import Iterator, List, Optional, Tuple

log = logging.getLogger(__name__)


# -- audio ------------------------------------------------------------

def pcm_tone_frames(duration_s: Optional[float] = 5.0, freq: float = 440.0,
                    samplerate: int = 48000, channels: int = 2,
                    frame_ms: int = 20,
                    amplitude: float = 0.25) -> Iterator[Tuple[bytes, int]]:
    """Yield (payload, timestamp_us) pcm-s16 interleaved sine frames;
    endlessly with `duration_s` None."""
    spf = samplerate * frame_ms // 1000
    peak = int(32767 * amplitude)
    frames = (itertools.count() if duration_s is None
              else range(int(duration_s * 1000 / frame_ms)))
    for f in frames:
        base = f * spf
        pcm = bytearray()
        for i in range(spf):
            v = int(peak * math.sin(
                2 * math.pi * freq * (base + i) / samplerate))
            pcm += struct.pack('<h', v) * channels
        yield bytes(pcm), f * frame_ms * 1000


# -- mp4 --------------------------------------------------------------

@dataclass
class VideoSample:
    payload: bytes      # length-prefixed AVC, LOC canonical form
    key_frame: bool
    timestamp_us: int
    duration: int = 0   # track-timescale units (CMAF trun)
    decode_time: int = 0  # track-timescale units


class Mp4Error(ValueError):
    pass


def _boxes(data: bytes, start: int, end: int):
    pos = start
    while pos + 8 <= end:
        size, btype = struct.unpack_from('>I4s', data, pos)
        if size == 1:
            size = struct.unpack_from('>Q', data, pos + 8)[0]
        if size < 8 or pos + size > end:
            raise Mp4Error(f"bad box size {size} at {pos}")
        yield btype, pos + 8, pos + size
        pos += size


def _find(data, start, end, *path):
    for btype, body, bend in _boxes(data, start, end):
        if btype == path[0]:
            if len(path) == 1:
                return body, bend
            return _find(data, body, bend, *path[1:])
    return None


def parse_elst(d: bytes, body: int, end: int) -> List[Tuple[int, int, int, int]]:
    """Entries of an elst box body (version 0 or 1): (segment_duration,
    media_time, media_rate_integer, media_rate_fraction)."""
    version = d[body]
    n = struct.unpack_from('>I', d, body + 4)[0]
    fmt, step = ('>Qqhh', 20) if version == 1 else ('>Iihh', 12)
    if body + 8 + n * step > end:
        raise Mp4Error("elst entries overrun the box")
    return [struct.unpack_from(fmt, d, body + 8 + step * i)
            for i in range(n)]


def edit_offset(entries, movie_timescale: int
                ) -> Optional[Tuple[Fraction, int]]:
    """(empty-edit delay in s, media_time in track ticks) of an edit list
    shaped as leading empty edits then one media edit at rate 1, else
    None."""
    if not entries:
        return None
    *empty, (_, media_time, rate, frac) = entries
    if (media_time < 0 or (rate, frac) != (1, 0)
            or any(e[1] != -1 for e in empty)
            or (empty and not movie_timescale)):
        return None
    delay = (Fraction(sum(e[0] for e in empty), movie_timescale)
             if empty else Fraction(0))
    return delay, media_time


def _timescale(d: bytes, box) -> int:
    """timescale of an mvhd or mdhd box."""
    return struct.unpack_from(
        '>I', d, box[0] + (20 if d[box[0]] == 1 else 12))[0]


def _traks(d: bytes):
    """Yield (sample_entry_type, entry_body, entry_end, trak_span)."""
    moov = _find(d, 0, len(d), b'moov')
    if moov is None:
        raise Mp4Error("no moov box (fragmented mp4 unsupported)")
    for btype, body, bend in _boxes(d, *moov):
        if btype != b'trak':
            continue
        stsd = _find(d, body, bend, b'mdia', b'minf', b'stbl', b'stsd')
        if stsd is None:
            continue
        for etype, ebody, eend in _boxes(d, stsd[0] + 8, stsd[1]):
            yield etype, ebody, eend, (body, bend)


class _TrackReader:
    """Shared ISO-BMFF sample-table machinery for one trak."""

    def __init__(self, data: bytes, entry, trak):
        d = self._data = data
        body, bend = trak
        self._entry_span = (entry[0] - 8, entry[1])
        self.timescale = _timescale(d, _find(d, body, bend, b'mdia',
                                             b'mdhd'))
        self._parse_entry(*entry)
        stbl = _find(d, body, bend, b'mdia', b'minf', b'stbl')

        def table(name):
            box = _find(d, *stbl, name)
            return None if box is None else (box[0] + 4, box[1])

        # stsz: sample sizes
        pos, _ = table(b'stsz')
        fixed, count = struct.unpack_from('>II', d, pos)
        self._sizes = ([fixed] * count if fixed else
                       list(struct.unpack_from(f'>{count}I', d, pos + 8)))
        # stco/co64: chunk offsets
        co = table(b'stco') or table(b'co64')
        big = _find(d, *stbl, b'stco') is None
        pos, _ = co
        n = struct.unpack_from('>I', d, pos)[0]
        self._chunk_offsets = list(struct.unpack_from(
            f'>{n}{"Q" if big else "I"}', d, pos + 4))
        # stsc: sample-to-chunk runs
        pos, _ = table(b'stsc')
        n = struct.unpack_from('>I', d, pos)[0]
        self._stsc = [struct.unpack_from('>III', d, pos + 4 + 12 * i)
                      for i in range(n)]
        # stss: sync samples (absent = all sync, e.g. audio)
        st = table(b'stss')
        if st is None:
            self._sync = None
        else:
            n = struct.unpack_from('>I', d, st[0])[0]
            self._sync = set(struct.unpack_from(f'>{n}I', d, st[0] + 4))
        # stts: decode timestamps
        pos, _ = table(b'stts')
        n = struct.unpack_from('>I', d, pos)[0]
        self._stts = [struct.unpack_from('>II', d, pos + 4 + 8 * i)
                      for i in range(n)]
        self._edit(trak, _find(d, *stbl, b'ctts') is not None)

    def _edit(self, trak, ctts: bool) -> None:
        """edit_delay (s) and media_time (ticks) from the edit list; an
        unsupported one is ignored with a warning."""
        d = self._data
        self.edit_delay, self.media_time = Fraction(0), 0
        elst = _find(d, *trak, b'edts', b'elst')
        if elst is None:
            return
        tkhd = _find(d, *trak, b'tkhd')
        track_id = struct.unpack_from(
            '>I', d, tkhd[0] + (20 if d[tkhd[0]] == 1 else 12))[0]
        etype = d[self._entry_span[0] + 4:self._entry_span[0] + 8]
        name = f"track {track_id} ({etype.decode('latin-1')})"
        if ctts:
            log.warning("MP4: edit list ignored in %s: composition offsets "
                        "(ctts) are not supported", name)
            return
        mvhd = _find(d, 0, len(d), b'moov', b'mvhd')
        try:
            edit = edit_offset(parse_elst(d, *elst),
                               _timescale(d, mvhd) if mvhd else 0)
        except Mp4Error:
            edit = None
        if edit is None:
            log.warning("MP4: edit list ignored in %s: only leading empty "
                        "edits and one media edit at rate 1 are supported",
                        name)
            return
        self.edit_delay, self.media_time = edit

    def _parse_entry(self, ebody, eend):
        raise NotImplementedError

    @property
    def sample_entry_bytes(self) -> bytes:
        """The stsd sample-entry box (avc1/av01/mp4a…) verbatim —
        embeddable in a CMAF header's stsd."""
        start, end = self._entry_span
        return self._data[start:end]

    @property
    def avg_bitrate(self) -> Optional[int]:
        """Mean track bitrate in bps from the sample tables."""
        dur = sum(c * delta for c, delta in self._stts)
        if not dur:
            return None
        return int(sum(self._sizes) * 8 * self.timescale / dur)

    def _offsets(self) -> List[int]:
        """Absolute file offset per sample via stsc/stco."""
        runs = self._stsc
        offsets = []
        sample = 0
        for i, (first_chunk, per_chunk, _sdi) in enumerate(runs):
            last_chunk = (runs[i + 1][0] - 1 if i + 1 < len(runs)
                          else len(self._chunk_offsets))
            for chunk in range(first_chunk, last_chunk + 1):
                pos = self._chunk_offsets[chunk - 1]
                for _ in range(per_chunk):
                    if sample >= len(self._sizes):
                        return offsets
                    offsets.append(pos)
                    pos += self._sizes[sample]
                    sample += 1
        return offsets

    def samples(self) -> Iterator[VideoSample]:
        offsets = self._offsets()
        ts_iter = (delta for count, delta in self._stts
                   for _ in range(count))
        t = 0
        for i, (off, size) in enumerate(zip(offsets, self._sizes)):
            dur = next(ts_iter)
            yield VideoSample(
                payload=self._data[off:off + size],
                key_frame=(self._sync is None or (i + 1) in self._sync),
                timestamp_us=t * 1_000_000 // self.timescale,
                duration=dur,
                decode_time=t,
            )
            t += dur

    def presented(self) -> Iterator[Tuple[VideoSample, Fraction]]:
        """(sample, start in s) per the edit list: decode time minus the
        media edit's media_time, plus the empty-edit delay. Samples that
        start before media_time (encoder priming) are skipped."""
        for s in self.samples():
            if s.decode_time >= self.media_time:
                yield s, self.edit_delay + Fraction(
                    s.decode_time - self.media_time, self.timescale)

    @property
    def presented_duration(self) -> Fraction:
        """Presentation length in s: the empty-edit delay plus the media
        from media_time to the last sample's end."""
        total = sum(c * delta for c, delta in self._stts)
        return self.edit_delay + Fraction(max(0, total - self.media_time),
                                          self.timescale)


class Mp4VideoTrack(_TrackReader):
    """Video track. H.264 (avc1/avc3) and H.265 (hvc1/hev1): samples are
    4-byte-length-prefixed NAL units = LOC canonical payloads, avcC or
    hvcC = decoder description. AV1 (av01): samples are temporal units =
    WebCodecs chunk payloads verbatim; config travels in-band, so no
    description is emitted."""

    def _parse_entry(self, ebody, eend):
        d = self._data
        self.sample_entry_type = d[ebody - 4:ebody].decode('latin-1')
        self.width, self.height = struct.unpack_from('>HH', d, ebody + 24)
        avcc = _find(d, ebody + 78, eend, b'avcC')
        hvcc = _find(d, ebody + 78, eend, b'hvcC')
        av1c = _find(d, ebody + 78, eend, b'av1C')
        self.avcc = d[avcc[0]:avcc[1]] if avcc else None
        self.hvcc = d[hvcc[0]:hvcc[1]] if hvcc else None
        self.av1c = d[av1c[0]:av1c[1]] if av1c else None
        if self.avcc is None and self.hvcc is None and self.av1c is None:
            raise Mp4Error("no avcC/hvcC/av1C in video sample entry")

    @property
    def codec_string(self) -> str:
        if self.avcc is not None:
            return avcc_codec_string(self.avcc)
        if self.hvcc is not None:
            return hvcc_codec_string(self.hvcc, self.sample_entry_type)
        return av1c_codec_string(self.av1c)

    @property
    def config(self) -> Optional[bytes]:
        """Decoder description (WebCodecs): avcC for H.264, hvcC for
        H.265; None for AV1 (registry: config OBUs ride in-band, no
        description)."""
        return self.avcc if self.avcc is not None else self.hvcc

    @property
    def fps(self) -> Optional[float]:
        total = sum(c for c, _ in self._stts)
        dur = sum(c * delta for c, delta in self._stts)
        return round(total * self.timescale / dur, 2) if dur else None

    @property
    def key_frame_interval(self) -> Optional[float]:
        """Mean seconds between sync samples: the track's duration over
        their count."""
        dur = sum(c * delta for c, delta in self._stts)
        keys = len(self._sizes) if self._sync is None else len(self._sync)
        return round(dur / self.timescale / keys, 3) if dur and keys else None


def _read_descriptor(d: bytes, pos: int):
    """MPEG-4 descriptor: tag byte + 7-bit-continued length."""
    tag = d[pos]
    pos += 1
    size = 0
    while True:
        b = d[pos]
        pos += 1
        size = (size << 7) | (b & 0x7F)
        if not b & 0x80:
            break
    return tag, size, pos


def esds_asc(d: bytes, pos: int) -> Tuple[int, bytes]:
    """(objectTypeIndication, AudioSpecificConfig) from the esds box
    body at `pos` (0x40 = MPEG-4 Audio)."""
    pos += 4  # version/flags
    tag, _, pos = _read_descriptor(d, pos)
    if tag != 0x03:
        raise Mp4Error(f"expected ES descriptor, got {tag:#x}")
    pos += 3  # ES_ID + streamDependence/URL/OCR flags (none set)
    tag, _, pos = _read_descriptor(d, pos)
    if tag != 0x04:
        raise Mp4Error(f"expected DecoderConfig descriptor, got {tag:#x}")
    oti = d[pos]
    pos += 13
    tag, size, pos = _read_descriptor(d, pos)
    if tag != 0x05:
        raise Mp4Error("no DecoderSpecificInfo (AudioSpecificConfig)")
    return oti, d[pos:pos + size]


class Mp4AudioTrack(_TrackReader):
    """AAC (mp4a) track: samples are raw AAC access units — LOC payload
    for mp4a.40.x; asc = AudioSpecificConfig (decoder description /
    catalog init data)."""

    def _parse_entry(self, ebody, eend):
        d = self._data
        self.channels = struct.unpack_from('>H', d, ebody + 16)[0]
        self.samplerate = struct.unpack_from('>I', d, ebody + 24)[0] >> 16
        esds = _find(d, ebody + 28, eend, b'esds')
        if esds is None:
            raise Mp4Error("no esds in mp4a sample entry")
        self.object_type_indication, self.asc = esds_asc(d, esds[0])

    @property
    def codec_string(self) -> str:
        """RFC 6381 (e.g. mp4a.40.2) from the ASC audioObjectType."""
        return f"mp4a.40.{(self.asc[0] >> 3) & 0x1F}"

    @property
    def config(self) -> bytes:
        """Decoder description: the AudioSpecificConfig."""
        return self.asc


class Mp4OpusTrack(_TrackReader):
    """Opus track (Opus sample entry + dOps): samples are Opus packets,
    decoded at 48 kHz. No decoder description: mono and stereo need
    none (WebCodecs Opus registration)."""

    def _parse_entry(self, ebody, eend):
        d = self._data
        dops = _find(d, ebody + 28, eend, b'dOps')
        if dops is None:
            raise Mp4Error("no dOps in Opus sample entry")
        self.channels = d[dops[0] + 1]
        self.pre_skip = struct.unpack_from('>H', d, dops[0] + 2)[0]
        self.samplerate = 48000

    codec_string = 'opus'
    config = None


_VIDEO_ENTRIES = (b'avc1', b'avc3', b'hvc1', b'hev1', b'av01')


class Mp4Reader:
    """Plain (non-fragmented) MP4: first video track and/or first AAC or
    Opus audio track. At least one must be present."""

    def __init__(self, path: str):
        with open(path, 'rb') as f:
            data = f.read()
        self.video: Optional[Mp4VideoTrack] = None
        self.audio: Optional[_TrackReader] = None
        for etype, ebody, eend, trak in _traks(data):
            if etype in _VIDEO_ENTRIES and self.video is None:
                self.video = Mp4VideoTrack(data, (ebody, eend), trak)
            elif etype == b'mp4a' and self.audio is None:
                self.audio = Mp4AudioTrack(data, (ebody, eend), trak)
            elif etype == b'Opus' and self.audio is None:
                self.audio = Mp4OpusTrack(data, (ebody, eend), trak)
        if self.video is None and self.audio is None:
            raise Mp4Error("no avc1/avc3/hvc1/hev1/av01, mp4a or Opus track")


class Mp4AvcReader(Mp4VideoTrack):
    """Video-only compatibility entry point."""

    def __init__(self, path: str):
        with open(path, 'rb') as f:
            data = f.read()
        for etype, ebody, eend, trak in _traks(data):
            if etype in (b'avc1', b'avc3'):
                super().__init__(data, (ebody, eend), trak)
                return
        raise Mp4Error("no avc1/avc3 video track")


# ADTS sampling_frequency_index table (ISO 14496-3).
_ADTS_FREQ = (96000, 88200, 64000, 48000, 44100, 32000, 24000,
              22050, 16000, 12000, 11025, 8000, 7350)


def adts_frame(asc: bytes, payload: bytes) -> bytes:
    """Wrap one raw AAC AU in an ADTS header — concatenation of these
    is a playable .aac stream."""
    obj = (asc[0] >> 3) & 0x1F
    freq_idx = ((asc[0] & 7) << 1) | (asc[1] >> 7)
    chan = (asc[1] >> 3) & 0xF
    n = len(payload) + 7
    return bytes([
        0xFF, 0xF1,  # syncword, MPEG-4, layer 0, no CRC
        ((obj - 1) << 6) | (freq_idx << 2) | (chan >> 2),
        ((chan & 3) << 6) | ((n >> 11) & 0x3),
        (n >> 3) & 0xFF,
        ((n & 0x7) << 5) | 0x1F,
        0xFC,
    ]) + payload


# -- Annex-B ----------------------------------------------------------

def split_annexb(au: bytes) -> List[bytes]:
    """Split one Annex-B access unit into NAL units (no start codes)."""
    nals = []
    i = au.find(b'\x00\x00\x01')
    while i != -1:
        start = i + 3
        j = au.find(b'\x00\x00\x01', start)
        end = j - 1 if j != -1 and j > 0 and au[j - 1] == 0 else (
            j if j != -1 else len(au))
        nals.append(au[start:end])
        i = j
    return [n for n in nals if n]


def annexb_is_keyframe(au: bytes) -> bool:
    """True when the access unit contains an IDR slice (NAL type 5)."""
    return any((n[0] & 0x1F) == 5 for n in split_annexb(au) if n)


def lp_to_annexb(sample: bytes) -> bytes:
    """LOC canonical (4-byte length prefixes) → Annex-B start codes."""
    out = bytearray()
    pos = 0
    while pos + 4 <= len(sample):
        n = struct.unpack_from('>I', sample, pos)[0]
        pos += 4
        out += b'\x00\x00\x00\x01' + sample[pos:pos + n]
        pos += n
    return bytes(out)


def as_annexb(payload: bytes) -> bytes:
    """A LOC video payload as Annex-B: verbatim when it opens with a
    4-byte start code (loc-04 §2.1.4), else from length prefixes."""
    if payload[:4] == b'\x00\x00\x00\x01':
        return bytes(payload)
    return lp_to_annexb(payload)


def avcc_param_sets(avcc: bytes) -> bytes:
    """SPS/PPS out of an avcC box body, as Annex-B — prepend at
    keyframes to make a raw .h264 elementary stream decodable."""
    out = bytearray()
    pos = 5
    n_sps = avcc[pos] & 0x1F
    pos += 1
    for _ in range(n_sps):
        n = struct.unpack_from('>H', avcc, pos)[0]
        out += b'\x00\x00\x00\x01' + avcc[pos + 2:pos + 2 + n]
        pos += 2 + n
    n_pps = avcc[pos]
    pos += 1
    for _ in range(n_pps):
        n = struct.unpack_from('>H', avcc, pos)[0]
        out += b'\x00\x00\x00\x01' + avcc[pos + 2:pos + 2 + n]
        pos += 2 + n
    return bytes(out)


def hvcc_param_sets(hvcc: bytes) -> bytes:
    """VPS/SPS/PPS out of an hvcC box body, as Annex-B."""
    out = bytearray()
    pos = 23
    for _ in range(hvcc[22]):
        kind = hvcc[pos] & 0x3F
        count = struct.unpack_from('>H', hvcc, pos + 1)[0]
        pos += 3
        for _ in range(count):
            n = struct.unpack_from('>H', hvcc, pos)[0]
            if kind in (_HEVC_VPS, _HEVC_SPS, _HEVC_PPS):
                out += b'\x00\x00\x00\x01' + hvcc[pos + 2:pos + 2 + n]
            pos += 2 + n
    return bytes(out)


def avcc_codec_string(avcc: bytes) -> str:
    """WebCodecs/RFC 6381 codec string from avcC (e.g. avc1.42E01E)."""
    return f"avc1.{avcc[1]:02X}{avcc[2]:02X}{avcc[3]:02X}"


def avcc_from_sps_pps(sps: bytes, pps: bytes) -> bytes:
    """Build an avcC record from raw SPS/PPS NAL units."""
    return (bytes([1, sps[1], sps[2], sps[3], 0xFF, 0xE1])
            + struct.pack('>H', len(sps)) + sps
            + b'\x01' + struct.pack('>H', len(pps)) + pps)


def _rbsp(nal: bytes) -> bytes:
    """NAL payload with emulation-prevention bytes removed."""
    return nal.replace(b'\x00\x00\x03', b'\x00\x00')


class _BitReader:
    def __init__(self, data: bytes):
        self._d = data
        self._pos = 0

    def u(self, n: int) -> int:
        v = 0
        for _ in range(n):
            byte = self._d[self._pos >> 3]
            v = (v << 1) | ((byte >> (7 - (self._pos & 7))) & 1)
            self._pos += 1
        return v

    def ue(self) -> int:
        zeros = 0
        while self.u(1) == 0:
            zeros += 1
        return (1 << zeros) - 1 + (self.u(zeros) if zeros else 0)

    def se(self) -> int:
        k = self.ue()
        return (k + 1) // 2 if k & 1 else -(k // 2)


def _skip_scaling_list(r: _BitReader, size: int) -> None:
    nxt = 8
    for _ in range(size):
        if nxt != 0:
            nxt = (nxt + r.se() + 256) % 256


_HIGH_PROFILES = {100, 110, 122, 244, 44, 83, 86, 118, 128,
                  138, 139, 134, 135}


def sps_dimensions(sps: bytes) -> Tuple[int, int]:
    """Coded (width, height) from a raw SPS NAL unit."""
    r = _BitReader(_rbsp(sps[1:]))
    profile = r.u(8)
    r.u(16)  # constraint flags + level
    r.ue()   # sps id
    chroma = 1
    if profile in _HIGH_PROFILES:
        chroma = r.ue()
        if chroma == 3:
            r.u(1)
        r.ue()
        r.ue()
        r.u(1)
        if r.u(1):
            for i in range(8 if chroma != 3 else 12):
                if r.u(1):
                    _skip_scaling_list(r, 16 if i < 6 else 64)
    r.ue()
    poc_type = r.ue()
    if poc_type == 0:
        r.ue()
    elif poc_type == 1:
        r.u(1)
        r.se()
        r.se()
        for _ in range(r.ue()):
            r.se()
    r.ue()
    r.u(1)
    width = (r.ue() + 1) * 16
    h_units = r.ue() + 1
    frame_mbs_only = r.u(1)
    height = (2 - frame_mbs_only) * h_units * 16
    if not frame_mbs_only:
        r.u(1)
    r.u(1)
    if r.u(1):  # frame cropping
        crop_l, crop_r, crop_t, crop_b = r.ue(), r.ue(), r.ue(), r.ue()
        unit_x = 2 if chroma in (1, 2) else 1
        unit_y = (2 if chroma == 1 else 1) * (2 - frame_mbs_only)
        width -= (crop_l + crop_r) * unit_x
        height -= (crop_t + crop_b) * unit_y
    return width, height


class AnnexBAssembler:
    """Incremental Annex-B byte stream → access units.

    feed() returns completed (payload, key_frame) pairs with payloads
    in LOC canonical form (4-byte length prefixes). SPS/PPS are
    captured for `config` (avcC) and excluded from payloads, matching
    mp4-sample form; AUD NALs delimit and are dropped. close() flushes
    the final unterminated access unit at EOF.
    """

    def __init__(self):
        self._buf = bytearray()
        self._au: List[bytes] = []
        self._au_has_vcl = False
        self.sps: Optional[bytes] = None
        self.pps: Optional[bytes] = None

    @property
    def config(self) -> Optional[bytes]:
        if self.sps and self.pps:
            return avcc_from_sps_pps(self.sps, self.pps)
        return None

    def feed(self, chunk: bytes) -> List[Tuple[bytes, bool]]:
        self._buf += chunk
        out: List[Tuple[bytes, bool]] = []
        for nal in self._extract_nals():
            self._push(nal, out)
        return out

    def close(self) -> List[Tuple[bytes, bool]]:
        out: List[Tuple[bytes, bool]] = []
        buf = bytes(self._buf)
        self._buf = bytearray()
        i = buf.find(b'\x00\x00\x01')
        if i != -1:
            nal = buf[i + 3:].rstrip(b'\x00')
            if nal:
                self._push(nal, out)
        self._flush(out)
        return out

    def _extract_nals(self) -> List[bytes]:
        # A NAL is complete only once the next start code arrives; the
        # trailing partial NAL stays buffered.
        buf = self._buf
        out: List[bytes] = []
        i = buf.find(b'\x00\x00\x01')
        if i == -1:
            if len(buf) > 2:
                del buf[:-2]
            return out
        while True:
            j = buf.find(b'\x00\x00\x01', i + 3)
            if j == -1:
                del buf[:i]
                return out
            nal = bytes(buf[i + 3:j]).rstrip(b'\x00')
            if nal:
                out.append(nal)
            i = j

    @staticmethod
    def _is_key(nals: List[bytes]) -> bool:
        return any((n[0] & 0x1F) == 5 for n in nals)

    def _flush(self, out: List[Tuple[bytes, bool]]) -> None:
        if self._au:
            payload = b''.join(struct.pack('>I', len(n)) + n
                               for n in self._au)
            out.append((payload, self._is_key(self._au)))
        self._au = []
        self._au_has_vcl = False

    def _push(self, nal: bytes, out: List[Tuple[bytes, bool]]) -> None:
        t = nal[0] & 0x1F
        if t in (7, 8):  # SPS/PPS → config, start a new access unit
            if self._au_has_vcl:
                self._flush(out)
            if t == 7:
                self.sps = nal
            else:
                self.pps = nal
            return
        if t == 9:  # AUD delimits and is dropped
            self._flush(out)
            return
        if t in (1, 5):
            # first_mb_in_slice == 0 (ue(v) leading '1' bit) marks a
            # new primary coded picture.
            first_mb0 = len(nal) > 1 and (nal[1] & 0x80) != 0
            if self._au_has_vcl and first_mb0:
                self._flush(out)
            self._au.append(nal)
            self._au_has_vcl = True
            return
        if t in (10, 11, 12):  # end of sequence/stream, filler: trail their access unit
            if self._au_has_vcl:
                self._au.append(nal)
            return
        # SEI and other non-VCL NALs precede their access unit's slices
        if self._au_has_vcl:
            self._flush(out)
        self._au.append(nal)


def av1c_codec_string(av1c: bytes) -> str:
    """WebCodecs/ISOBMFF codec string from av1C (e.g. av01.0.08M.08)."""
    profile = av1c[1] >> 5
    level = av1c[1] & 0x1F
    tier = 'H' if av1c[2] & 0x80 else 'M'
    high, twelve = av1c[2] & 0x40, av1c[2] & 0x20
    depth = 12 if twelve else (10 if high else 8)
    return f"av01.{profile}.{level:02d}{tier}.{depth:02d}"


def _av1_sequence_fields(payload: bytes) -> dict:
    """The av1C fields of an AV1 sequence header OBU payload (AV1 §5.5)."""
    r = _BitReader(payload)
    profile = r.u(3)
    r.u(1)                                  # still_picture
    reduced = r.u(1)
    tier = 0
    if reduced:
        level = r.u(5)
    else:
        decoder_model = 0
        delay_len = 0
        if r.u(1):                          # timing_info_present_flag
            r.u(32)
            r.u(32)
            if r.u(1):                      # equal_picture_interval
                r.ue()
            decoder_model = r.u(1)
            if decoder_model:
                delay_len = r.u(5) + 1
                r.u(32)
                r.u(5)
                r.u(5)
        initial_delay = r.u(1)
        level = None
        for i in range(r.u(5) + 1):
            r.u(12)                         # operating_point_idc
            lvl = r.u(5)
            t = r.u(1) if lvl > 7 else 0
            if i == 0:
                level, tier = lvl, t
            if decoder_model and r.u(1):
                r.u(delay_len)
                r.u(delay_len)
                r.u(1)
            if initial_delay and r.u(1):
                r.u(4)
    wbits, hbits = r.u(4) + 1, r.u(4) + 1
    r.u(wbits)
    r.u(hbits)
    if not reduced and r.u(1):              # frame_id_numbers_present_flag
        r.u(4)
        r.u(3)
    r.u(3)                                  # 128x128 superblock, filter intra, intra edge
    if not reduced:
        r.u(4)                              # interintra, masked, warped, dual filter
        order_hint = r.u(1)
        if order_hint:
            r.u(2)
        force_sct = 2 if r.u(1) else r.u(1)
        if force_sct > 0 and not r.u(1):
            r.u(1)
        if order_hint:
            r.u(3)
    r.u(3)                                  # superres, cdef, restoration
    high = r.u(1)
    twelve = r.u(1) if profile == 2 and high else 0
    mono = 0 if profile == 1 else r.u(1)
    cp = tc = mc = 2
    if r.u(1):                              # color_description_present_flag
        cp, tc, mc = r.u(8), r.u(8), r.u(8)
    ss_x = ss_y = 1
    csp = 0
    if mono:
        r.u(1)
    elif cp == 1 and tc == 13 and mc == 0:
        ss_x = ss_y = 0
    else:
        r.u(1)                              # color_range
        if profile == 1:
            ss_x = ss_y = 0
        elif profile == 2:
            if twelve:
                ss_x = r.u(1)
                ss_y = r.u(1) if ss_x else 0
            else:
                ss_x, ss_y = 1, 0
        if ss_x and ss_y:
            csp = r.u(2)
    return dict(profile=profile, level=level, tier=tier, high=high, twelve=twelve,
                mono=mono, ss_x=ss_x, ss_y=ss_y, csp=csp)


def obu_units(tu: bytes) -> List[Tuple[int, bytes]]:
    """The (type, OBU) pairs of an AV1 temporal unit in low-overhead form."""
    out, i = [], 0
    while i < len(tu):
        start, h = i, tu[i]
        i += 1 + ((h >> 2) & 1)
        if h & 0x02:
            size = shift = 0
            while True:
                if i >= len(tu):
                    raise ValueError("truncated OBU size")
                c = tu[i]
                i += 1
                size |= (c & 0x7F) << shift
                shift += 7
                if not c & 0x80:
                    break
        else:
            size = len(tu) - i
        if i + size > len(tu):
            raise ValueError("OBU overruns its temporal unit")
        out.append(((h >> 3) & 15, bytes(tu[start:i + size])))
        i += size
    return out


def av1c_from_sequence_header(obu: bytes) -> bytes:
    """An av1C record (AV1-ISOBMFF §2.3) carrying a sequence header OBU."""
    (kind, unit), = obu_units(obu)
    if kind != 1:
        raise ValueError(f"OBU type {kind} is not a sequence header")
    h = unit[0]
    i = 1 + ((h >> 2) & 1)
    while h & 0x02 and unit[i] & 0x80:
        i += 1
    f = _av1_sequence_fields(unit[i + 1 if h & 0x02 else i:])
    return bytes([0x81, (f['profile'] << 5) | f['level'],
                  (f['tier'] << 7) | (f['high'] << 6) | (f['twelve'] << 5) | (f['mono'] << 4)
                  | (f['ss_x'] << 3) | (f['ss_y'] << 2) | f['csp'], 0]) + unit


def hvcc_codec_string(hvcc: bytes, sample_entry: str = 'hvc1') -> str:
    """RFC 6381 codec string from hvcC (ISO/IEC 14496-15 Annex E, e.g.
    hvc1.1.6.L93.B0): compatibility flags bit-reversed, trailing zero
    constraint bytes omitted."""
    space = ('', 'A', 'B', 'C')[hvcc[1] >> 6]
    tier = 'H' if hvcc[1] & 0x20 else 'L'
    compat = int(f"{int.from_bytes(hvcc[2:6], 'big'):032b}"[::-1], 2)
    parts = [sample_entry, f"{space}{hvcc[1] & 0x1F}", f"{compat:X}",
             f"{tier}{hvcc[12]}"]
    parts += [f"{b:X}" for b in hvcc[6:12].rstrip(b'\x00')]
    return '.'.join(parts)


class IvfWriter:
    """IVF container for received AV1 temporal units — the minimal
    ffplay-playable dump format (frame count patched on close)."""

    def __init__(self, fh, width: int, height: int, fps: float = 30.0):
        self._fh = fh
        self._n = 0
        num, den = (int(round(fps * 1000)), 1000) if fps else (30, 1)
        fh.write(struct.pack('<4sHH4sHHIIQ', b'DKIF', 0, 32, b'AV01',
                             width or 0, height or 0, num, den, 0))

    def add(self, payload: bytes) -> None:
        self._fh.write(struct.pack('<IQ', len(payload), self._n))
        self._fh.write(payload)
        self._n += 1

    def close(self) -> None:
        if self._fh.seekable():
            self._fh.seek(24)
            self._fh.write(struct.pack('<I', self._n))
        self._fh.close()


# -- H.265 ------------------------------------------------------------

_HEVC_VPS, _HEVC_SPS, _HEVC_PPS, _HEVC_AUD = 32, 33, 34, 35
_HEVC_SEI_SUFFIX = 40
_HEVC_AU_TAIL = (36, 37, 38)  # EOS, EOB, FD: trail their access unit


def _hevc_type(nal: bytes) -> int:
    return (nal[0] >> 1) & 0x3F


def hevc_sps_info(sps: bytes) -> dict:
    """Fields of a raw H.265 SPS NAL unit an hvcC and a catalog need:
    `ptl` (the 12 general profile_tier_level bytes), sub-layer count and
    nesting, chroma format, bit depths and the cropped dimensions."""
    rbsp = _rbsp(sps[2:])
    r = _BitReader(rbsp)
    r.u(4)                                  # sps_video_parameter_set_id
    max_sub_layers = r.u(3) + 1
    nested = r.u(1)
    ptl = rbsp[1:13]
    r.u(96)
    present = [(r.u(1), r.u(1)) for _ in range(max_sub_layers - 1)]
    if max_sub_layers > 1:
        r.u(2 * (9 - max_sub_layers))
    for profile, level in present:
        r.u(88 * profile + 8 * level)
    r.ue()                                  # sps_seq_parameter_set_id
    chroma = r.ue()
    if chroma == 3:
        r.u(1)
    width, height = r.ue(), r.ue()
    if r.u(1):                              # conformance window
        left, right, top, bottom = r.ue(), r.ue(), r.ue(), r.ue()
        unit_x = 2 if chroma in (1, 2) else 1
        unit_y = 2 if chroma == 1 else 1
        width -= (left + right) * unit_x
        height -= (top + bottom) * unit_y
    return dict(ptl=ptl, sub_layers=max_sub_layers, nested=nested,
                chroma=chroma, luma_bits=r.ue() + 8, chroma_bits=r.ue() + 8,
                width=width, height=height)


def hvcc_from_parameter_sets(vps: bytes, sps: bytes, pps: bytes) -> bytes:
    """An hvcC record (ISO/IEC 14496-15 §8.3.3) from raw VPS/SPS/PPS NAL
    units, with 4-byte NAL lengths."""
    info = hevc_sps_info(sps)
    out = bytearray([1]) + info['ptl']
    out += struct.pack('>HBBBBH', 0xF000, 0xFC, 0xFC | info['chroma'],
                       0xF8 | (info['luma_bits'] - 8),
                       0xF8 | (info['chroma_bits'] - 8), 0)
    out.append((info['sub_layers'] << 3) | (info['nested'] << 2) | 3)
    out.append(3)
    for kind, nal in ((_HEVC_VPS, vps), (_HEVC_SPS, sps), (_HEVC_PPS, pps)):
        out += bytes([0x80 | kind]) + struct.pack('>HH', 1, len(nal)) + nal
    return bytes(out)


class HevcAnnexBAssembler(AnnexBAssembler):
    """AnnexBAssembler for H.265. VPS/SPS/PPS feed `config` (hvcC) and
    stay in the access unit, in band as hev1 expects; AUD NALs delimit
    and are dropped. Key frames are IRAP pictures."""

    def __init__(self):
        super().__init__()
        self.vps: Optional[bytes] = None

    @property
    def config(self) -> Optional[bytes]:
        if self.vps and self.sps and self.pps:
            return hvcc_from_parameter_sets(self.vps, self.sps, self.pps)
        return None

    @staticmethod
    def _is_key(nals: List[bytes]) -> bool:
        return any(16 <= _hevc_type(n) <= 23 for n in nals)

    def _push(self, nal: bytes, out: List[Tuple[bytes, bool]]) -> None:
        if len(nal) < 2:
            return
        t = _hevc_type(nal)
        if t == _HEVC_AUD:
            self._flush(out)
            return
        if t < 32:
            # first_slice_segment_in_pic_flag opens a new picture.
            if self._au_has_vcl and len(nal) > 2 and nal[2] & 0x80:
                self._flush(out)
            self._au.append(nal)
            self._au_has_vcl = True
            return
        if t == _HEVC_SEI_SUFFIX:
            self._au.append(nal)
            return
        if t in _HEVC_AU_TAIL:
            if self._au_has_vcl:
                self._au.append(nal)
            return
        if self._au_has_vcl:
            self._flush(out)
        if t == _HEVC_VPS:
            self.vps = nal
        elif t == _HEVC_SPS:
            self.sps = nal
        elif t == _HEVC_PPS:
            self.pps = nal
        self._au.append(nal)
