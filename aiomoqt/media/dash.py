"""MPEG-DASH for media ingest: MPD parsing (ISO/IEC 23009-1), segment
addressing, and a per-representation segment feed that PyAV's mp4 reader
consumes as a file.

PyAV's wheels carry no DASH demuxer (FFmpeg's needs libxml2, which they
leave out), so the manifest is parsed here with the stdlib XML parser.
Supported: SegmentTemplate with $Number$ or $Time$ (SegmentTimeline),
SegmentList, static and dynamic MPDs, UTCTiming, and Periods in turn: a
feed moves to its representation's counterpart in the next Period, whose
media times it shifts onto the first Period's, as long as the codec
config and timescale stay the same. Not supported: SegmentBase (indexed
single file), encrypted representations.

Network, clock and sleep are injected: `fetch(url, byte_range) -> bytes`.
"""
from __future__ import annotations

import collections
import datetime
import math
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass, replace
from fractions import Fraction
from typing import Callable, Deque, List, Optional, Tuple

from ..utils.logger import get_logger
from .cmaf import init_sample_description, init_timescale, shift_decode_times

logger = get_logger(__name__)

VIDEO_CODECS = ('avc1', 'avc3', 'hvc1', 'hev1', 'av01')
AUDIO_CODECS = ('mp4a', 'opus', 'Opus')
_LIVE_WINDOW = 30           # segments listed behind a $Number$ live edge
_POLL = 0.1                 # seconds between live availability checks
_REFRESH_MIN = 1.0          # seconds between MPD reloads
_LIVE_RETRIES = 3           # attempts for a live segment not there yet
_SLACK = Fraction(1, 10)    # seconds a key frame may precede its segment
_STALL_SEGMENTS = 4         # segment durations a live feed waits for the next


class DashError(ValueError):
    pass


_DURATION = re.compile(
    r'^P(?:(\d+(?:\.\d+)?)D)?'
    r'(?:T(?:(\d+(?:\.\d+)?)H)?(?:(\d+(?:\.\d+)?)M)?(?:(\d+(?:\.\d+)?)S)?)?$')
_TEMPLATE = re.compile(
    r'\$(RepresentationID|Number|Bandwidth|Time)(?:%0(\d+)d)?\$|\$\$')


def parse_duration(text: Optional[str]) -> Optional[Fraction]:
    """ISO 8601 duration (PnDTnHnMnS) in seconds; None if absent."""
    if not text:
        return None
    m = _DURATION.match(text.strip())
    if not m:
        raise DashError(f"unsupported duration {text!r}")
    d, h, mi, s = (Fraction(g) if g else Fraction(0) for g in m.groups())
    return ((d * 24 + h) * 60 + mi) * 60 + s


def parse_datetime(text: Optional[str]) -> Optional[float]:
    """xs:dateTime as Unix seconds (UTC when no zone is given)."""
    if not text:
        return None
    dt = datetime.datetime.fromisoformat(text.strip().replace('Z', '+00:00'))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.timestamp()


def expand(template: str, rep_id: str, number: Optional[int] = None,
           bandwidth: Optional[int] = None, time_: Optional[int] = None) -> str:
    """Substitute $RepresentationID$, $Number$, $Bandwidth$, $Time$ (with
    optional %0Nd width) and $$ in a SegmentTemplate URL."""
    values = {'RepresentationID': rep_id, 'Number': number,
              'Bandwidth': bandwidth, 'Time': time_}

    def sub(m):
        if m.group(0) == '$$':
            return '$'
        name, width = m.group(1), m.group(2)
        value = values[name]
        if value is None:
            raise DashError(f"${name}$ has no value in {template!r}")
        if name == 'RepresentationID':
            return str(value)
        return f"{int(value):0{int(width)}d}" if width else str(value)
    return _TEMPLATE.sub(sub, template)


def _local(tag: str) -> str:
    return tag.rsplit('}', 1)[-1]


def _children(el, name: str) -> list:
    return [] if el is None else [c for c in el if _local(c.tag) == name]


def _child(el, name: str):
    found = _children(el, name)
    return found[0] if found else None


def _join_base(url: str, *els) -> str:
    for el in els:
        base = _child(el, 'BaseURL')
        if base is not None and (base.text or '').strip():
            url = urllib.parse.urljoin(url, base.text.strip())
    return url


@dataclass(frozen=True)
class Segment:
    number: int
    start: int            # media time in timescale units (includes PTO)
    duration: int
    url: Optional[str] = None         # set by Representation.locate()
    byte_range: Optional[str] = None  # "first-last"


@dataclass
class Representation:
    id: str
    kind: str                       # 'video', 'audio' or other
    codecs: str
    bandwidth: int
    width: Optional[int]
    height: Optional[int]
    frame_rate: Optional[Fraction]
    sample_rate: Optional[int]
    adaptation: int                 # AdaptationSet index in the Period
    main: bool                      # AdaptationSet Role is "main"
    protected: bool                 # ContentProtection present
    base_url: str
    timescale: int
    pto: int                        # presentationTimeOffset
    start_number: int
    init_url: Optional[str]
    init_range: Optional[str]
    media: Optional[str]            # SegmentTemplate@media
    seg_duration: Optional[int]     # @duration, timescale units
    timeline: Optional[List[Tuple[Optional[int], int, int]]]  # S (t, d, r)
    seg_list: Optional[List[Tuple[str, Optional[str]]]]       # (url, range)
    period_start: Fraction
    period_duration: Optional[Fraction]
    segment_base: bool = False
    period_id: Optional[str] = None
    aset_id: Optional[str] = None     # AdaptationSet@id
    lang: Optional[str] = None

    @property
    def supported(self) -> bool:
        codecs = VIDEO_CODECS if self.kind == 'video' else AUDIO_CODECS
        return (self.kind in ('video', 'audio') and not self.protected
                and self.codecs.startswith(codecs)
                and (self.media is not None or self.seg_list is not None))

    def nominal_duration(self) -> Optional[Fraction]:
        """Typical segment duration in seconds."""
        if self.seg_duration:
            return Fraction(self.seg_duration, self.timescale)
        if self.timeline:
            return Fraction(self.timeline[-1][1], self.timescale)
        return None

    def locate(self, seg: Segment, number: Optional[int] = None) -> Segment:
        """`seg` with its URL, renumbered when `number` is given."""
        number = seg.number if number is None else number
        if seg.url is not None:
            return replace(seg, number=number)
        return replace(seg, number=number, url=urllib.parse.urljoin(
            self.base_url, expand(self.media, self.id, seg.number,
                                  self.bandwidth, seg.start)))

    def segments(self, live_edge: Optional[Fraction] = None) -> List[Segment]:
        """Addressable segments, URLs unset (see locate()): all of a static
        presentation, or, given a dynamic one's live edge (seconds after
        the period start), those complete by then."""
        ts = self.timescale
        limit = None if live_edge is None else self.pto + live_edge * ts
        end = (None if self.period_duration is None
               else self.pto + self.period_duration * ts)
        out: List[Segment] = []
        if self.timeline is not None:
            t = self.pto
            entries = self.timeline
            for i, (start, d, r) in enumerate(entries):
                t = start if start is not None else t
                if r < 0:
                    nxt = entries[i + 1][0] if i + 1 < len(entries) else None
                    stop = nxt if nxt is not None else min(
                        (x for x in (limit, end) if x is not None), default=None)
                    if stop is None:
                        raise DashError("open-ended S@r=-1 without an end")
                    r = max(0, math.ceil((stop - t) / d) - 1)
                for _ in range(r + 1):
                    if limit is not None and t + d > limit:
                        return out
                    number = self.start_number + len(out)
                    out.append(Segment(number, t, d))
                    t += d
            return out
        if self.seg_list is not None:
            d = self.seg_duration or 0
            for i, (url, rng) in enumerate(self.seg_list):
                start = self.pto + i * d
                if limit is not None and start + d > limit:
                    break
                out.append(Segment(self.start_number + i, start, d,
                                   urllib.parse.urljoin(self.base_url, url), rng))
            return out
        d = self.seg_duration
        if not d:
            raise DashError(f"representation {self.id}: no segment duration")
        if limit is None:
            if self.period_duration is None:
                raise DashError("static $Number$ presentation without a duration")
            first, last = 0, math.ceil(self.period_duration * ts / d) - 1
        else:
            last = math.floor(live_edge * ts / d) - 1
            if self.period_duration is not None:  # all of an ended Period
                count = math.ceil(self.period_duration * ts / d)
                last = count - 1 if live_edge >= self.period_duration else min(
                    last, count - 1)
            first = max(0, last - _LIVE_WINDOW + 1)
        for k in range(first, last + 1):
            start = self.pto + k * d
            out.append(Segment(self.start_number + k, start, d))
        return out


@dataclass
class Period:
    id: Optional[str]
    start: Fraction                 # seconds into the presentation
    duration: Optional[Fraction]
    representations: List[Representation]


@dataclass
class Mpd:
    url: str
    dynamic: bool
    availability_start: Optional[float]
    minimum_update_period: Optional[Fraction]
    suggested_presentation_delay: Optional[Fraction]
    location: Optional[str]
    utc_timing: List[Tuple[str, str]]
    representations: List[Representation]   # the current Period's
    periods: List[Period]

    def period(self, period_id: Optional[str], start: Fraction) -> Optional[Period]:
        """The Period with this id, or without one, this start."""
        return next((p for p in self.periods if (
            p.id == period_id if period_id is not None else p.start == start)), None)


def _int(value, default=None):
    return int(value) if value not in (None, '') else default


def _segment_info(rep_id, base_url, templates, lists, bandwidth):
    """SegmentTemplate / SegmentList fields along Period, AdaptationSet
    and Representation, the innermost winning."""
    attrs, timeline = {}, None
    for el in templates:
        attrs.update(el.attrib)
        tl = _child(el, 'SegmentTimeline')
        if tl is not None:
            timeline = [(_int(s.get('t')), int(s.get('d')), _int(s.get('r'), 0))
                        for s in _children(tl, 'S')]
    info = dict(timescale=_int(attrs.get('timescale'), 1),
                pto=_int(attrs.get('presentationTimeOffset'), 0),
                start_number=_int(attrs.get('startNumber'), 1),
                seg_duration=_int(attrs.get('duration')),
                media=attrs.get('media'), timeline=timeline, seg_list=None,
                init_url=None, init_range=None)
    if attrs.get('initialization'):
        info['init_url'] = urllib.parse.urljoin(base_url, expand(
            attrs['initialization'], rep_id, bandwidth=bandwidth))
    if templates or not lists:
        return info
    sl = lists[-1]
    info.update(timescale=_int(sl.get('timescale'), 1),
                pto=_int(sl.get('presentationTimeOffset'), 0),
                start_number=_int(sl.get('startNumber'), 1),
                seg_duration=_int(sl.get('duration')), media=None,
                seg_list=[(u.get('media') or '', u.get('mediaRange'))
                          for u in _children(sl, 'SegmentURL')])
    init = _child(sl, 'Initialization')
    if init is not None:
        info['init_url'] = urllib.parse.urljoin(base_url, init.get('sourceURL') or '')
        info['init_range'] = init.get('range')
    return info


def parse_mpd(xml: bytes, url: str, now: Optional[float] = None) -> Mpd:
    """Parse an MPD fetched from `url`. `representations` are the current
    Period's: a static presentation's first, a dynamic one's latest started
    by `now` (Unix seconds)."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as e:
        raise DashError(f"MPD is not XML: {e}") from e
    if _local(root.tag) != 'MPD':
        raise DashError("not an MPD")
    dynamic = root.get('type') == 'dynamic'
    ast = parse_datetime(root.get('availabilityStartTime'))
    if dynamic and ast is None:
        raise DashError("dynamic MPD without availabilityStartTime")
    mpd_url = _join_base(url, root)
    elements, starts, start = _children(root, 'Period'), [], Fraction(0)
    if not elements:
        raise DashError("MPD has no Period")
    for p in elements:
        start = parse_duration(p.get('start')) if p.get('start') else start
        starts.append(start)
        dur = parse_duration(p.get('duration'))
        start = start + dur if dur is not None else start
    total = parse_duration(root.get('mediaPresentationDuration'))
    periods = []
    for i, (p, p_start) in enumerate(zip(elements, starts)):
        p_dur = parse_duration(p.get('duration'))
        if p_dur is None and i + 1 < len(elements):
            p_dur = starts[i + 1] - p_start
        if p_dur is None and total is not None:
            p_dur = total - p_start
        periods.append(Period(p.get('id'), p_start, p_dur, _period_representations(
            p, _join_base(mpd_url, p), p_start, p_dur)))
    current = periods[0]
    if dynamic:
        edge = Fraction((now if now is not None else time.time()) - ast)
        current = ([x for x in periods if x.start <= edge] or periods[:1])[-1]
    location = _child(root, 'Location')
    return Mpd(
        url=url, dynamic=dynamic, availability_start=ast,
        minimum_update_period=parse_duration(root.get('minimumUpdatePeriod')),
        suggested_presentation_delay=parse_duration(
            root.get('suggestedPresentationDelay')),
        location=(urllib.parse.urljoin(url, location.text.strip())
                  if location is not None and location.text else None),
        utc_timing=[(t.get('schemeIdUri') or '', t.get('value') or '')
                    for t in _children(root, 'UTCTiming')],
        representations=current.representations, periods=periods)


def _period_representations(period, period_url: str, p_start: Fraction,
                            p_dur: Optional[Fraction]) -> List[Representation]:
    reps = []
    for a_index, aset in enumerate(_children(period, 'AdaptationSet')):
        aset_url = _join_base(period_url, aset)
        role = _child(aset, 'Role')
        main = role is not None and role.get('value') == 'main'
        for rep in _children(aset, 'Representation'):
            def attr(name, default=None, rep=rep):
                return rep.get(name) or aset.get(name) or default
            rep_id = rep.get('id') or str(len(reps))
            kind = aset.get('contentType') or ''
            mime = attr('mimeType', '')
            codecs = attr('codecs', '')
            if not kind:
                kind = mime.split('/', 1)[0]
            if not kind:
                kind = ('video' if codecs.startswith(VIDEO_CODECS) else
                        'audio' if codecs.startswith(AUDIO_CODECS) else '')
            rate = attr('frameRate')
            bandwidth = _int(rep.get('bandwidth'), 0)
            base = _join_base(aset_url, rep)
            info = _segment_info(
                rep_id, base,
                [x for x in (_child(period, 'SegmentTemplate'),
                             _child(aset, 'SegmentTemplate'),
                             _child(rep, 'SegmentTemplate')) if x is not None],
                [x for x in (_child(aset, 'SegmentList'),
                             _child(rep, 'SegmentList')) if x is not None],
                bandwidth)
            reps.append(Representation(
                id=rep_id, kind=kind, codecs=codecs, bandwidth=bandwidth,
                width=_int(attr('width')), height=_int(attr('height')),
                frame_rate=Fraction(rate) if rate else None,
                sample_rate=_int(attr('audioSamplingRate')),
                adaptation=a_index, main=main,
                protected=bool(_children(aset, 'ContentProtection')
                               or _children(rep, 'ContentProtection')),
                base_url=base, period_start=p_start, period_duration=p_dur,
                segment_base=bool(_child(rep, 'SegmentBase') is not None
                                  or _child(aset, 'SegmentBase') is not None),
                period_id=period.get('id'), aset_id=aset.get('id'),
                lang=attr('lang'), **info))
    return reps


class Presentation:
    """A DASH presentation: its MPD, reloaded while dynamic, and the wall
    clock it is timed against (corrected by UTCTiming when given)."""

    def __init__(self, url: str, fetch: Callable[..., bytes],
                 clock: Callable[[], float] = time.time,
                 sleep: Optional[Callable[[float], None]] = None):
        self.url = url
        self._fetch = fetch
        self._clock = clock
        self._sleep = sleep
        self._offset = 0.0
        self.mpd = parse_mpd(fetch(url, None), url, now=clock())
        self._loaded = clock()
        if self.mpd.dynamic:
            self._offset = self._clock_offset()

    def fetch(self, url: str, byte_range: Optional[str] = None) -> bytes:
        return self._fetch(url, byte_range)

    def wait(self, stop, seconds: float) -> None:
        """Pause up to `seconds`, cut short when `stop` is set; an injected
        `sleep` replaces both."""
        if self._sleep is not None:
            self._sleep(seconds)
        else:
            stop.wait(seconds)

    def now(self) -> float:
        return self._clock() + self._offset

    def live_edge(self, rep: Representation) -> Fraction:
        """Seconds after the period start that are complete now."""
        edge = self.now() - self.mpd.availability_start
        return Fraction(edge).limit_denominator(1_000_000) - rep.period_start

    def refresh(self) -> bool:
        """Reload a dynamic MPD, at most once per _REFRESH_MIN."""
        if not self.mpd.dynamic or self._clock() - self._loaded < _REFRESH_MIN:
            return False
        url = self.mpd.location or self.url
        self.mpd = parse_mpd(self._fetch(url, None), url, now=self.now())
        self._loaded = self._clock()
        return True

    def representation(self, rep_id: str) -> Optional[Representation]:
        return next((r for r in self.mpd.representations if r.id == rep_id),
                    None)

    def select(self, rendition: str, audio: bool
               ) -> Tuple[List[Representation], Optional[Representation]]:
        """best: the highest-bandwidth video; all: every video, best
        first. Audio: the best of the main (else first) audio set."""
        reps = [r for r in self.mpd.representations if r.supported]
        videos = sorted((r for r in reps if r.kind == 'video'),
                        key=lambda r: (r.bandwidth, (r.width or 0) * (r.height or 0)),
                        reverse=True)
        if rendition == 'best':
            videos = videos[:1]
        chosen = None
        audios = [r for r in reps if r.kind == 'audio']
        if audio and audios:
            first = min(audios, key=lambda r: (not r.main, r.adaptation)).adaptation
            chosen = max((r for r in audios if r.adaptation == first),
                         key=lambda r: r.bandwidth)
        if not videos and chosen is None:
            why = []
            if any(r.protected for r in self.mpd.representations):
                why.append("encrypted representations are not supported")
            if any(r.segment_base and r.media is None and r.seg_list is None
                   for r in self.mpd.representations):
                why.append("SegmentBase (indexed single file) is not supported")
            raise DashError("no supported video or audio representation"
                            + (f" ({'; '.join(why)})" if why else ""))
        return videos, chosen

    def start_time(self, reps: List[Representation]) -> Fraction:
        """Seconds after the period start to begin at: 0 for a static
        presentation; for a dynamic one, behind the live edge by the
        suggested presentation delay, and at least two segments."""
        if not self.mpd.dynamic:
            return Fraction(0)
        seg = max((r.nominal_duration() or Fraction(2) for r in reps),
                  default=Fraction(2))
        delay = max(self.mpd.suggested_presentation_delay or Fraction(0), 2 * seg)
        return max(Fraction(0), self.live_edge(reps[0]) - delay)

    def _clock_offset(self) -> float:
        for scheme, value in self.mpd.utc_timing:
            try:
                if scheme.endswith(('http-xsdate:2014', 'http-iso:2014')):
                    t0 = self._clock()
                    server = parse_datetime(self._fetch(value, None).decode())
                    return server - (t0 + self._clock()) / 2
                if scheme.endswith('direct:2014'):
                    return parse_datetime(value) - self._clock()
            except Exception as e:
                logger.warning("DASH: UTCTiming %s failed: %s", scheme, e)
        return 0.0


def _origin(rep: Representation) -> Fraction:
    """Presentation time of the representation's media time zero."""
    return rep.period_start - Fraction(rep.pto, rep.timescale)


def _counterpart(rep: Representation, reps: List[Representation]
                 ) -> Optional[Representation]:
    """`rep`'s match among another Period's representations: of the
    AdaptationSet with the same id, else of the same kind, codec and (for
    audio) language; the nearest in bandwidth."""
    same = [r for r in reps if r.supported and r.kind == rep.kind]
    pool = [r for r in same if rep.aset_id is not None and r.aset_id == rep.aset_id]
    if not pool:
        fourcc = rep.codecs.split('.', 1)[0]
        pool = [r for r in same if r.codecs.split('.', 1)[0] == fourcc
                and (rep.kind != 'audio' or r.lang == rep.lang)]
    return min(pool, key=lambda r: abs(r.bandwidth - rep.bandwidth), default=None)


class SegmentFeed:
    """One representation's init segment then its media segments, from
    `start` seconds after the period start, as a read-only, non-seekable
    file for PyAV. Live segments are awaited; `stop` ends the feed.
    segment_of() maps a media time to the number of the segment it came
    from, monotonic per feed.

    At the end of a Period (static) or once the live edge passes the
    next one's start (dynamic) the feed moves to the representation's
    counterpart there. Its segments' tfdt are shifted onto the first
    Period's media timeline and its init segment is not passed on, so it
    must carry the same sample description and timescale; else the feed
    ends with a WARNING."""

    def __init__(self, pres: Presentation, rep: Representation,
                 start: Fraction, stop):
        self._pres = pres
        self._rep = rep
        self._period = (rep.period_id, rep.period_start)
        self._stop = stop
        self._start = start
        self._init: Optional[Tuple[Optional[str], Optional[str]]] = (
            rep.init_url, rep.init_range)
        self._header: Tuple[Optional[bytes], Optional[int]] = (None, None)
        self._origin = _origin(rep)
        self._shift = Fraction(0)   # seconds added to this Period's media times
        self._ticks = 0             # the same in tfdt ticks
        self._data = memoryview(b'')
        self._pos = 0
        self._last: Optional[int] = None   # start of the last segment taken
        self._number: Optional[int] = None
        self._history: Deque[Tuple[Fraction, Fraction, int]] = (
            collections.deque(maxlen=64))
        self._static: Optional[List[Segment]] = None
        self.timescale = rep.timescale
        self.pto = rep.pto

    def read(self, n: int) -> bytes:
        while self._pos >= len(self._data):
            if self._stop.is_set():
                return b''
            data = self._next_data()
            if data is None:
                return b''
            self._data, self._pos = memoryview(data), 0
        out = bytes(self._data[self._pos:self._pos + n])
        self._pos += len(out)
        return out

    def segment_of(self, t: Fraction) -> Optional[int]:
        """Number of the segment holding media time `t` (seconds). The
        slack absorbs a key frame landing up to a few frames before a
        $Number$ segment's nominal start."""
        for start, dur, number in reversed(self._history):
            if t + min(dur / 4, _SLACK) >= start:
                return number
        return None

    def _next_data(self) -> Optional[bytes]:
        if self._init is not None:
            url, rng = self._init
            self._init = None
            if url:
                data = self._pres.fetch(url, rng)
                self._header = _header(data)
                return data
        while not self._stop.is_set():
            seg = self._next_segment()
            if seg is None:
                return None
            data = self._get(seg)
            if data is not None:
                return shift_decode_times(data, self._ticks) if self._ticks else data
        return None

    def _get(self, seg: Segment) -> Optional[bytes]:
        """A segment's bytes, or None (logged) when it stays missing; a live
        one is retried, since it may not have reached the origin yet."""
        attempts = _LIVE_RETRIES if self._pres.mpd.dynamic else 1
        for attempt in range(1, attempts + 1):
            try:
                return self._pres.fetch(seg.url, seg.byte_range)
            except OSError as e:
                if attempt == attempts:
                    logger.warning("DASH: skipping segment %d (%s): %s",
                                   seg.number, seg.url, e)
                    return None
                self._pres.wait(self._stop, 0.5 * attempt)
        return None

    def _next_segment(self) -> Optional[Segment]:
        """The next segment, waiting for a live one; None at the end of a
        static presentation, on stop, at a Period it cannot follow, or when
        a live one has not appeared within _stall_limit()."""
        deadline = None
        while not self._stop.is_set():
            rep = self._current()
            if rep is None:
                return None
            dynamic = self._pres.mpd.dynamic
            if dynamic:
                segs = rep.segments(self._pres.live_edge(rep))
            else:
                if self._static is None:
                    self._static = rep.segments()
                segs = self._static
            seg = self._pick(rep, segs)
            if seg is not None:
                return self._advance(rep, seg)
            nxt = next((p for p in self._pres.mpd.periods
                        if p.start > rep.period_start), None)
            if nxt is not None and (not dynamic or self._pres.live_edge(rep)
                                    >= nxt.start - rep.period_start):
                if not self._enter(nxt):
                    return None
                deadline = None
                continue
            if not dynamic:
                return None
            limit = self._stall_limit(rep)
            now = self._pres.now()
            deadline = now + limit if deadline is None else deadline
            if now > deadline:
                logger.warning("DASH: no new segment of %s in %.0f s; ending",
                               rep.id, limit)
                return None
            self._pres.refresh()
            self._pres.wait(self._stop, _POLL)
        return None

    def _current(self) -> Optional[Representation]:
        """The representation in its Period of the latest MPD; a Period
        that left the MPD is followed by the next one."""
        mpd = self._pres.mpd
        period = mpd.period(*self._period)
        if period is None:
            period = next((p for p in mpd.periods if p.start > self._period[1]), None)
            if period is not None and not self._enter(period):
                return None
        rep = period and next(
            (r for r in period.representations if r.id == self._rep.id), None)
        if rep is None:
            logger.warning("DASH: representation %s left the MPD", self._rep.id)
            return None
        self._rep = rep
        return rep

    def _enter(self, period: Period) -> bool:
        """Move to `period`, when it holds a counterpart of the current
        representation that the demuxer can read on."""
        rep = _counterpart(self._rep, period.representations)
        why = None
        if rep is None:
            why = "no matching representation"
        elif (rep.init_url, rep.init_range) != (self._rep.init_url, self._rep.init_range):
            header = _header(self._pres.fetch(rep.init_url, rep.init_range)
                             if rep.init_url else b'')
            if header[1] != self._header[1]:
                why = f"timescale changes from {self._header[1]} to {header[1]}"
            elif header[0] != self._header[0]:
                why = "codec config changes"
        if why is not None:
            logger.warning("DASH: representation %s ends at period %s: %s",
                           self._rep.id, period.id or period.start, why)
            return False
        self._rep, self._period = rep, (rep.period_id, rep.period_start)
        self._shift = _origin(rep) - self._origin
        self._ticks = round(self._shift * (self._header[1] or rep.timescale))
        self._start, self._last, self._static = Fraction(0), None, None
        return True

    def _stall_limit(self, rep: Representation) -> float:
        """Seconds a live feed waits for its next segment before ending."""
        seg = float(rep.nominal_duration() or 2)
        mup = float(self._pres.mpd.minimum_update_period or 0)
        return max(_STALL_SEGMENTS * seg, mup)

    def _pick(self, rep: Representation, segs: List[Segment]) -> Optional[Segment]:
        """The first segment, ending after the start time; then the first
        starting after the last one taken (a gap is skipped over)."""
        if self._last is None:
            target = rep.pto + self._start * rep.timescale
            return next((s for s in segs if s.start + s.duration > target), None)
        return next((s for s in segs if s.start > self._last), None)

    def _advance(self, rep: Representation, seg: Segment) -> Segment:
        number = seg.number
        if self._number is not None and number <= self._number:
            number = self._number + 1  # renumbered window, or a new Period
        self._last = seg.start
        self._number = number
        ts = rep.timescale
        self._history.append((Fraction(seg.start, ts) + self._shift,
                              Fraction(seg.duration, ts), number))
        return rep.locate(seg, number)


def _header(init: bytes) -> Tuple[Optional[bytes], Optional[int]]:
    """(sample description, timescale) of an init segment."""
    return init_sample_description(init), init_timescale(init)


__all__ = ['DashError', 'Mpd', 'Period', 'Presentation', 'Representation', 'Segment',
           'SegmentFeed', 'expand', 'parse_datetime', 'parse_duration',
           'parse_mpd']
