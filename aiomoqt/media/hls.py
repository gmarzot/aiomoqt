"""HLS for media ingest: playlist parsing (RFC 8216, 8216bis), variant
selection, and a per-rendition segment feed that PyAV's mpegts or mov
reader consumes as a file.

Parsed here, not by FFmpeg, so the ingest sees media sequence numbers,
discontinuities, init sections and date ranges. Supported: master and
media playlists, VOD, EVENT and live, MPEG-TS and fMP4 (EXT-X-MAP)
segments, byte ranges, EXT-X-GAP, an EXT-X-MAP change that keeps the
tracks, timescales and sample descriptions. Not supported:
encrypted segments, packed audio segments, LL-HLS parts (low-latency
playlists are read as plain HLS).

Network, clock and sleep are injected: `fetch(url, byte_range) -> bytes`.
"""
from __future__ import annotations

import collections
import math
import re
import struct
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Callable, Deque, Dict, List, Optional, Tuple, Union

from ..utils.logger import get_logger
from .dash import AUDIO_CODECS, VIDEO_CODECS, parse_datetime
from .sources import Mp4Error, _boxes, _find

logger = get_logger(__name__)

_OTHER_VIDEO = ('vp08', 'vp09', 'dvh1', 'dvhe', 'dva1', 'dvav', 'mp4v')
_EDGE_TARGETS = 3       # a live start lies at least this many target durations from the end
_STALL_TARGETS = 4      # target durations a live feed waits for a new segment
_LIVE_RETRIES = 3       # attempts for a live segment not there yet
_HISTORY = 64           # delivered segments kept for segment_at()
_EPS = 1e-6
_MP4_BOXES = (b'ftyp', b'styp', b'moof', b'moov', b'sidx', b'emsg', b'prft')
_MASTER_TAGS = frozenset(('#EXT-X-STREAM-INF', '#EXT-X-MEDIA',
                          '#EXT-X-I-FRAME-STREAM-INF'))
_ATTR = re.compile(r'\s*([A-Za-z0-9-]+)=("[^"]*"|[^,]*)\s*(?:,|$)')


class HlsError(ValueError):
    pass


def parse_attributes(text: str) -> Dict[str, str]:
    """An attribute list (RFC 8216 4.2), quotes removed."""
    out = {}
    for m in _ATTR.finditer(text):
        value = m.group(2).strip()
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = value[1:-1]
        out[m.group(1)] = value
    return out


def _num(value, cast, what: str):
    try:
        return cast(value)
    except (TypeError, ValueError):
        raise HlsError(f"bad {what} {value!r}") from None


def _opt(attrs: Dict[str, str], name: str, cast):
    return _num(attrs[name], cast, name) if attrs.get(name) else None


def _byterange(text: str) -> Tuple[int, Optional[int]]:
    """(length, offset or None) from `n[@o]`."""
    n, _, o = text.strip().partition('@')
    return (_num(n, int, 'byte range'),
            _num(o, int, 'byte range') if o else None)


def _span(length: int, offset: int) -> str:
    return f"{offset}-{offset + length - 1}"


def _date(text: Optional[str]) -> Optional[float]:
    try:
        return parse_datetime(text)
    except ValueError:
        return None


@dataclass(frozen=True)
class Variant:
    """An EXT-X-STREAM-INF entry, or a lone media playlist (all unknown)."""
    uri: str
    bandwidth: int = 0
    average_bandwidth: Optional[int] = None
    width: Optional[int] = None
    height: Optional[int] = None
    codecs: str = ''
    frame_rate: Optional[float] = None
    audio: Optional[str] = None          # AUDIO group id

    def _codecs(self) -> List[str]:
        return [c.strip() for c in self.codecs.split(',') if c.strip()]

    @property
    def kind(self) -> str:
        """'video', 'audio', or '' when neither CODECS nor RESOLUTION tells."""
        codecs = self._codecs()
        if self.height or any(c.startswith(VIDEO_CODECS + _OTHER_VIDEO)
                              for c in codecs):
            return 'video'
        return 'audio' if codecs else ''

    @property
    def video_supported(self) -> bool:
        """Not audio-only, and H.264, H.265 or AV1 (or CODECS absent)."""
        codecs = self._codecs()
        return self.kind != 'audio' and (
            not codecs or any(c.startswith(VIDEO_CODECS) for c in codecs))

    @property
    def audio_supported(self) -> bool:
        """CODECS lists AAC or Opus, or is absent."""
        codecs = self._codecs()
        return not codecs or any(c.startswith(AUDIO_CODECS) for c in codecs)


@dataclass(frozen=True)
class Rendition:
    """An EXT-X-MEDIA entry; `uri` is None when its media is in the variant."""
    type: str
    group_id: str
    name: str
    language: Optional[str]
    default: bool
    autoselect: bool
    uri: Optional[str]


@dataclass(frozen=True)
class Segment:
    sequence: int                            # media sequence number
    uri: str
    duration: float
    byte_range: Optional[str] = None         # "first-last"
    discontinuity: bool = False              # EXT-X-DISCONTINUITY precedes it
    discontinuity_sequence: int = 0
    map: Optional[Tuple[str, Optional[str]]] = None  # init section (url, range)
    program_date_time: Optional[float] = None        # Unix seconds
    gap: bool = False
    key_method: Optional[str] = None         # METHOD when encrypted

    @property
    def encrypted(self) -> bool:
        return self.key_method is not None


@dataclass
class DateRange:
    id: str
    cls: Optional[str]
    start: Optional[float]                   # Unix seconds
    end: Optional[float]
    duration: Optional[float]
    planned_duration: Optional[float]
    attributes: Dict[str, str]               # all of them, SCTE35-* included


@dataclass
class MasterPlaylist:
    url: str
    variants: List[Variant]
    renditions: List[Rendition]


@dataclass
class MediaPlaylist:
    url: str
    target_duration: float
    media_sequence: int
    discontinuity_sequence: int
    segments: List[Segment]
    endlist: bool = False
    playlist_type: Optional[str] = None
    start_offset: Optional[float] = None     # EXT-X-START TIME-OFFSET
    dateranges: List[DateRange] = field(default_factory=list)

    @property
    def last_sequence(self) -> int:
        return self.segments[-1].sequence if self.segments else self.media_sequence - 1


def _lines(data: bytes) -> List[str]:
    try:
        text = data.decode('utf-8-sig')
    except UnicodeDecodeError as e:
        raise HlsError(f"playlist is not UTF-8: {e}") from None
    lines = [x for x in (y.strip() for y in text.splitlines()) if x]
    if not lines or not lines[0].startswith('#EXTM3U'):
        raise HlsError("not an HLS playlist (no #EXTM3U)")
    return lines[1:]


def parse_playlist(data: bytes, url: str) -> Union[MasterPlaylist, MediaPlaylist]:
    """A playlist fetched from `url`; relative URIs are resolved against it."""
    lines = _lines(data)
    if any(x.partition(':')[0] in _MASTER_TAGS for x in lines):
        return _parse_master(lines, url)
    return _parse_media(lines, url)


def parse_media_playlist(data: bytes, url: str) -> MediaPlaylist:
    pl = parse_playlist(data, url)
    if not isinstance(pl, MediaPlaylist):
        raise HlsError(f"{url} is a master playlist, not a media playlist")
    return pl


def _parse_master(lines: List[str], url: str) -> MasterPlaylist:
    variants, renditions, pending = [], [], None
    for line in lines:
        if not line.startswith('#'):
            if pending is not None:
                variants.append(Variant(urllib.parse.urljoin(url, line), **pending))
                pending = None
            continue
        tag, _, value = line.partition(':')
        if tag not in ('#EXT-X-STREAM-INF', '#EXT-X-MEDIA'):
            continue
        a = parse_attributes(value)
        if tag == '#EXT-X-STREAM-INF':
            w = h = None
            if a.get('RESOLUTION'):
                ws, _, hs = a['RESOLUTION'].lower().partition('x')
                w, h = _num(ws, int, 'RESOLUTION'), _num(hs, int, 'RESOLUTION')
            pending = dict(bandwidth=_opt(a, 'BANDWIDTH', int) or 0,
                           average_bandwidth=_opt(a, 'AVERAGE-BANDWIDTH', int),
                           width=w, height=h, codecs=a.get('CODECS', ''),
                           frame_rate=_opt(a, 'FRAME-RATE', float),
                           audio=a.get('AUDIO'))
        else:
            uri = a.get('URI')
            renditions.append(Rendition(
                type=a.get('TYPE', ''), group_id=a.get('GROUP-ID', ''),
                name=a.get('NAME', ''), language=a.get('LANGUAGE'),
                default=a.get('DEFAULT') == 'YES',
                autoselect=a.get('AUTOSELECT') == 'YES',
                uri=urllib.parse.urljoin(url, uri) if uri else None))
    return MasterPlaylist(url, variants, renditions)


def _parse_media(lines: List[str], url: str) -> MediaPlaylist:
    target: Optional[float] = None
    seq0 = dseq0 = skipped = discs = 0
    endlist, ptype, start_offset = False, None, None
    segs: List[Segment] = []
    dateranges: List[DateRange] = []
    keys: Dict[str, str] = {}               # KEYFORMAT -> METHOD
    init = None
    dur, disc, gap, rng = None, False, False, None
    pdt, pdt_set = None, False
    prev: Tuple[Optional[str], int] = (None, 0)   # last sub-range: (uri, end)
    for line in lines:
        if not line.startswith('#'):
            if dur is None:
                raise HlsError(f"segment {line[:80]} has no EXTINF")
            uri = urllib.parse.urljoin(url, line)
            span = None
            if rng is not None:
                length, offset = rng
                if offset is None:  # follows the previous sub-range of this resource
                    offset = prev[1] if prev[0] == uri else 0
                span, prev = _span(length, offset), (uri, offset + length)
            else:
                prev = (None, 0)
            # a PDT runs on from the previous segment, not across a discontinuity
            when = pdt if pdt_set or not disc else None
            segs.append(Segment(seq0 + skipped + len(segs), uri, dur, span, disc,
                                dseq0 + discs, init, when, gap,
                                next(iter(keys.values()), None)))
            pdt = when + dur if when is not None else None
            dur, disc, gap, rng, pdt_set = None, False, False, None, False
            continue
        tag, _, value = line.partition(':')
        if tag == '#EXTINF':
            dur = _num(value.partition(',')[0], float, 'EXTINF')
        elif tag == '#EXT-X-TARGETDURATION':
            target = _num(value, float, 'EXT-X-TARGETDURATION')
        elif tag == '#EXT-X-MEDIA-SEQUENCE':
            seq0 = _num(value, int, 'EXT-X-MEDIA-SEQUENCE')
        elif tag == '#EXT-X-DISCONTINUITY-SEQUENCE':
            dseq0 = _num(value, int, 'EXT-X-DISCONTINUITY-SEQUENCE')
        elif tag == '#EXT-X-DISCONTINUITY':
            disc, discs = True, discs + 1
        elif tag == '#EXT-X-BYTERANGE':
            rng = _byterange(value)
        elif tag == '#EXT-X-MAP':
            a = parse_attributes(value)
            if not a.get('URI'):
                raise HlsError("EXT-X-MAP without URI")
            span = None
            if a.get('BYTERANGE'):
                length, offset = _byterange(a['BYTERANGE'])
                span = _span(length, offset or 0)
            init = (urllib.parse.urljoin(url, a['URI']), span)
        elif tag == '#EXT-X-PROGRAM-DATE-TIME':
            pdt, pdt_set = _date(value), True
        elif tag == '#EXT-X-GAP':
            gap = True
        elif tag == '#EXT-X-KEY':
            a = parse_attributes(value)
            method = a.get('METHOD', 'NONE')
            if method == 'NONE':
                keys.clear()
            else:
                keys[a.get('KEYFORMAT', 'identity')] = method
        elif tag == '#EXT-X-ENDLIST':
            endlist = True
        elif tag == '#EXT-X-PLAYLIST-TYPE':
            ptype = value.strip()
        elif tag == '#EXT-X-START':
            start_offset = _opt(parse_attributes(value), 'TIME-OFFSET', float)
        elif tag == '#EXT-X-DATERANGE':
            a = parse_attributes(value)
            dateranges.append(DateRange(
                a.get('ID', ''), a.get('CLASS'), _date(a.get('START-DATE')),
                _date(a.get('END-DATE')), _opt(a, 'DURATION', float),
                _opt(a, 'PLANNED-DURATION', float), a))
        elif tag == '#EXT-X-SKIP':  # a delta update: numbering skips the omitted segments
            skipped += _opt(parse_attributes(value), 'SKIPPED-SEGMENTS', int) or 0
        # other tags, LL-HLS parts and hints included, are ignored
    if target is None:
        if not segs:
            raise HlsError("media playlist without EXT-X-TARGETDURATION")
        target = float(math.ceil(max(s.duration for s in segs)))
    if target <= 0:
        raise HlsError(f"bad EXT-X-TARGETDURATION {target}")
    return MediaPlaylist(url, target, seq0, dseq0, segs, endlist, ptype,
                         start_offset, dateranges)


def sniff(data: bytes) -> str:
    """'mpegts' or 'mov' (the PyAV format) from a segment's or init
    section's first bytes."""
    if data[:1] == b'\x47':
        return 'mpegts'
    if data[4:8] in _MP4_BOXES:
        return 'mov'
    if data[:3] == b'ID3' or (len(data) > 1 and data[0] == 0xFF
                              and data[1] & 0xF6 == 0xF0):
        raise HlsError("packed audio segments are not supported")
    raise HlsError("segments are neither MPEG-TS nor fragmented MP4")


def _init_key(init: bytes):
    """What an init section change must keep for the demuxer to read on:
    per trak, its track ID, timescale and sample description (stsd); the
    bytes themselves when it is not an mp4 header."""
    try:
        moov = _find(init, 0, len(init), b'moov')
        if moov is None:
            return init
        key = []
        for btype, body, end in _boxes(init, *moov):
            if btype != b'trak':
                continue
            tkhd = _find(init, body, end, b'tkhd')
            mdhd = _find(init, body, end, b'mdia', b'mdhd')
            stsd = _find(init, body, end, b'mdia', b'minf', b'stbl', b'stsd')
            if None in (tkhd, mdhd, stsd):
                return init
            # track_ID and timescale follow creation and modification times
            field = [struct.unpack_from('>I', init, b[0] + (20 if init[b[0]] else 12))[0]
                     for b in (tkhd, mdhd)]
            key.append((*field, bytes(init[stsd[0]:stsd[1]])))
        return tuple(key)
    except (Mp4Error, struct.error):
        return init


class Presentation:
    """An HLS presentation: a master playlist, or a lone media playlist
    taken as one variant of unknown codecs."""

    def __init__(self, url: str, fetch: Callable[..., bytes],
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Optional[Callable[[float], None]] = None):
        self.url = url
        self._fetch = fetch
        self._clock = clock
        self._sleep = sleep
        data = fetch(url, None)
        pl = parse_playlist(data, url)
        self._cached: Optional[Tuple[str, bytes]] = None
        self.master: Optional[MasterPlaylist] = None
        if isinstance(pl, MasterPlaylist):
            self.master = pl
            self.variants, self.renditions = pl.variants, pl.renditions
        else:
            self.variants, self.renditions = [Variant(url)], []
            self._cached = (url, data)

    def fetch(self, url: str, byte_range: Optional[str] = None) -> bytes:
        return self._fetch(url, byte_range)

    def playlist(self, url: str) -> bytes:
        """A media playlist; a lone one read at open is not fetched again."""
        if self._cached is not None and self._cached[0] == url:
            data, self._cached = self._cached[1], None
            return data
        return self._fetch(url, None)

    def wait(self, stop, seconds: float) -> None:
        """Pause up to `seconds`, cut short when `stop` is set; an injected
        `sleep` replaces both."""
        if self._sleep is not None:
            self._sleep(seconds)
        else:
            stop.wait(seconds)

    def now(self) -> float:
        return self._clock()

    def select(self, rendition: str, audio: bool
               ) -> Tuple[List[Variant], Optional[Union[Variant, Rendition]]]:
        """best: the top video variant by bandwidth, then resolution; all:
        every video variant, best first, one per media playlist. Audio:
        the best variant's preferred AUDIO rendition (DEFAULT, then
        AUTOSELECT, then first) when it has a URI, else the audio muxed
        in that variant, returned as the variant itself; with no video,
        the best audio-only variant."""
        by_uri: Dict[str, Variant] = {}
        for v in self.variants:
            have = by_uri.get(v.uri)
            if v.video_supported and (have is None or (v.audio_supported, v.bandwidth)
                                      > (have.audio_supported, have.bandwidth)):
                by_uri[v.uri] = v
        videos = sorted(by_uri.values(), reverse=True,
                        key=lambda v: (v.bandwidth, (v.width or 0) * (v.height or 0)))
        if rendition == 'best':
            videos = videos[:1]
        text = [m for m in self.renditions if m.type in ('SUBTITLES', 'CLOSED-CAPTIONS')]
        if text:
            logger.info("HLS: ignoring %d subtitle and closed-caption renditions",
                        len(text))
        chosen = self._audio(videos[0] if videos else None) if audio else None
        if not videos and chosen is None:
            why = (" (video codecs other than H.264, H.265, AV1)"
                   if any(v.kind == 'video' for v in self.variants) else "")
            raise HlsError(f"no supported video or audio variant{why}")
        return videos, chosen

    def _audio(self, video: Optional[Variant]) -> Optional[Union[Variant, Rendition]]:
        if video is None:
            alone = [v for v in self.variants if v.kind == 'audio' and v.audio_supported]
            return max(alone, key=lambda v: v.bandwidth, default=None)
        group = [m for m in self.renditions if m.type == 'AUDIO'
                 and video.audio is not None and m.group_id == video.audio]
        if group:
            pick = min(group, key=lambda m: (not m.default, not m.autoselect))
            if pick.uri:
                return pick
        return video if video.audio_supported else None


@dataclass(frozen=True)
class FeedSegment:
    """A segment a SegmentFeed delivered."""
    offset: int                     # position of its first byte in the feed's output
    number: int                     # media sequence, renumbered to keep increasing
    sequence: int                   # media sequence in the playlist
    discontinuity: bool             # timestamps may jump from the previous segment
    duration: float
    program_date_time: Optional[float]


class SegmentFeed:
    """One media playlist's init section, then its segments from the start
    point on, as a read-only, non-seekable file for PyAV in the format
    `segment_type`. A live playlist is reloaded per RFC 8216 6.3.4; `stop`
    ends the feed. segment_at() maps an output byte position (PyAV's
    packet.pos) to the segment it came from.

    Start: `start_sequence` when the playlist lists it, else EXT-X-START,
    else the first segment of an ended playlist, else the last one
    starting at least three target durations from the end (6.3.3);
    `first_sequence` is the one taken. Opening reads the first block, so
    it blocks on I/O and raises HlsError for encrypted or unrecognised
    media. A new init section is not passed on: one that changes what
    _init_key() covers ends the feed with a WARNING."""

    def __init__(self, pres: Presentation, uri: str, stop,
                 start_sequence: Optional[int] = None):
        self._pres = pres
        self.uri = uri
        self._stop = stop
        self._start = start_sequence
        t0 = pres.now()
        self._raw = pres.playlist(uri)
        self._playlist = parse_media_playlist(self._raw, uri)
        locked = next((s for s in self._playlist.segments if s.encrypted), None)
        if locked is not None:
            raise HlsError("encrypted HLS segments are not supported "
                           f"(METHOD={locked.key_method})")
        self._next_reload = t0 + self._playlist.target_duration
        self._reload_failed = False
        self._last: Optional[Segment] = None    # last taken: read, skipped or gap
        self._held: Optional[Segment] = None    # waits behind its init section
        self._map: Optional[Tuple[str, Optional[str]]] = None
        self._init_key = None
        self._started = False
        self._ended = False
        self.first_sequence: Optional[int] = None
        self._number: Optional[int] = None
        self._dseq = 0
        self._shift = 0
        self._restarted = False
        self._out = 0
        self._history: Deque[FeedSegment] = collections.deque(maxlen=_HISTORY)
        self._data = memoryview(b'')
        self._pos = 0
        first = self._next_data()
        if first is None:
            raise HlsError(f"no media segment read from {uri}")
        self._data = memoryview(first)
        self.segment_type = sniff(first)

    @property
    def playlist(self) -> MediaPlaylist:
        return self._playlist

    def read(self, n: int) -> bytes:
        while self._pos >= len(self._data):
            if self._ended or self._stop.is_set():
                return b''
            data = self._next_data()
            if data is None:
                self._ended = True  # PyAV reads again after the end
                return b''
            self._data, self._pos = memoryview(data), 0
        out = bytes(self._data[self._pos:self._pos + n])
        self._pos += len(out)
        return out

    def segment_at(self, pos: Optional[int]) -> Optional[FeedSegment]:
        """The delivered segment holding output byte `pos`; None inside the
        init section, before the kept history, or for no position."""
        if pos is None or pos < 0:
            return None
        for rec in reversed(self._history):
            if pos >= rec.offset:
                return rec
        return None

    def _next_data(self) -> Optional[bytes]:
        """The next output block, an init section or a segment; None at the end."""
        while not self._stop.is_set():
            seg = self._held or self._next_segment()
            if seg is None:
                return None
            if self.first_sequence is None:
                self.first_sequence = seg.sequence
            if seg.map != self._map:
                if not self._started:
                    self._map, self._held, self._started = seg.map, seg, True
                    data = self._pres.fetch(*seg.map)
                    self._init_key = _init_key(data)
                    self._out += len(data)
                    return data
                if not self._same_init(seg.map):
                    logger.warning("HLS: init segment changed at sequence %d of %s; "
                                   "ending", seg.sequence, self.uri)
                    return None
                self._map = seg.map
            self._held, self._last = None, seg
            data = self._get(seg)
            if data is not None:
                self._started = True
                self._record(seg, len(data))
                return data
        return None

    def _same_init(self, init: Optional[Tuple[str, Optional[str]]]) -> bool:
        if init is None or self._init_key is None:
            return False
        try:
            return _init_key(self._pres.fetch(*init)) == self._init_key
        except OSError:
            return False

    def _get(self, seg: Segment) -> Optional[bytes]:
        """A segment's bytes, or None (logged) when it stays missing; a live
        one is retried, since it may not have reached the origin yet."""
        attempts = 1 if self._playlist.endlist else _LIVE_RETRIES
        for attempt in range(1, attempts + 1):
            try:
                return self._pres.fetch(seg.uri, seg.byte_range)
            except OSError as e:
                if attempt == attempts or self._stop.is_set():
                    logger.warning("HLS: skipping segment %d (%s): %s",
                                   seg.sequence, seg.uri, e)
                    return None
                self._pres.wait(self._stop, 0.5 * attempt)
        return None

    def _record(self, seg: Segment, size: int) -> None:
        number = seg.sequence + self._shift
        if self._number is not None and number <= self._number:
            number = self._number + 1
        disc = self._number is not None and (
            self._restarted or seg.discontinuity
            or seg.discontinuity_sequence > self._dseq)
        self._history.append(FeedSegment(self._out, number, seg.sequence, disc,
                                         seg.duration, seg.program_date_time))
        self._number, self._dseq, self._restarted = number, seg.discontinuity_sequence, False
        self._out += size

    def _next_segment(self) -> Optional[Segment]:
        """The next segment to read, reloading a live playlist until one
        appears; None at ENDLIST, on stop, at an encrypted segment, or
        after _STALL_TARGETS target durations without a new one. GAP
        segments are passed over."""
        deadline = None
        while not self._stop.is_set():
            seg = self._pick()
            if seg is not None and seg.gap:
                self._last, deadline = seg, None
                continue
            if seg is not None:
                if seg.encrypted:
                    logger.warning("HLS: segment %d of %s is encrypted (METHOD=%s); "
                                   "ending", seg.sequence, self.uri, seg.key_method)
                    return None
                return seg
            pl = self._playlist
            if pl.endlist:
                return None
            now = self._pres.now()
            limit = _STALL_TARGETS * pl.target_duration
            if deadline is None:
                deadline = now + limit
            elif now >= deadline:
                logger.warning("HLS: no new segment of %s in %.0f s; ending",
                               self.uri, limit)
                return None
            if now < self._next_reload:
                self._pres.wait(self._stop, min(self._next_reload, deadline) - now)
            else:
                self._reload()
        return None

    def _pick(self) -> Optional[Segment]:
        segs = self._playlist.segments
        if not segs:
            return None
        if self._last is None:
            return self._first(segs)
        want = self._last.sequence + 1
        seg = next((s for s in segs if s.sequence >= want), None)
        if seg is not None and seg.sequence > want:
            logger.warning("HLS: %d segments of %s left the playlist unread",
                           seg.sequence - want, self.uri)
        return seg

    def _first(self, segs: List[Segment]) -> Optional[Segment]:
        pl = self._playlist
        if self._start is not None and segs[0].sequence <= self._start <= segs[-1].sequence:
            return next(s for s in segs if s.sequence >= self._start)
        if pl.start_offset is None and pl.endlist:
            return segs[0]
        total = sum(s.duration for s in segs)
        if pl.start_offset is None:
            point = total - _EDGE_TARGETS * pl.target_duration
        else:
            point = pl.start_offset if pl.start_offset >= 0 else total + pl.start_offset
        chosen, t = segs[0], 0.0
        for s in segs:
            if t > point + _EPS:
                break
            chosen, t = s, t + s.duration
        logger.debug("HLS: starting %s at sequence %d", self.uri, chosen.sequence)
        return chosen

    def _reload(self) -> None:
        """Reload the playlist; the next reload is due a target duration
        after this one began if it changed, half of one if not."""
        t0 = self._pres.now()
        target = self._playlist.target_duration
        try:
            raw = self._pres.fetch(self.uri, None)
            pl = parse_media_playlist(raw, self.uri)
        except (OSError, HlsError) as e:
            if not self._reload_failed:
                logger.warning("HLS: reloading %s failed: %s", self.uri, e)
            self._reload_failed = True
            self._next_reload = t0 + target / 2
            return
        self._reload_failed = False
        changed = raw != self._raw
        if changed and self._last is not None and pl.last_sequence < self._last.sequence:
            old = {s.sequence: s.uri for s in self._playlist.segments}
            if any(old.get(s.sequence) == s.uri for s in pl.segments):
                changed = False             # a stale copy of the playlist
            else:
                self._restart(pl)
        if changed:
            self._raw, self._playlist = raw, pl
        self._next_reload = t0 + (pl.target_duration if changed else target / 2)

    def _restart(self, pl: MediaPlaylist) -> None:
        """The media sequence went back (an encoder restart): continue from
        the new playlist's live start, numbered on after a discontinuity."""
        logger.warning("HLS: media sequence of %s went back from %d to %d; "
                       "continuing after a discontinuity",
                       self.uri, self._last.sequence, pl.media_sequence)
        self._shift += self._playlist.last_sequence + 1 - pl.media_sequence
        self._last, self._start, self._restarted = None, None, True


__all__ = ['DateRange', 'FeedSegment', 'HlsError', 'MasterPlaylist',
           'MediaPlaylist', 'Presentation', 'Rendition', 'Segment',
           'SegmentFeed', 'Variant', 'parse_attributes', 'parse_media_playlist',
           'parse_playlist', 'sniff']
