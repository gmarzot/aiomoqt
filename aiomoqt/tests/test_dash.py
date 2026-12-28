"""DASH manifest handling: MPD parsing, segment addressing, selection,
the segment feed's live timing and its moves between Periods, against
in-test MPDs with a fake fetch and clock (no network, no PyAV)."""
import contextlib
import logging
import struct
import threading
import time
from fractions import Fraction

import pytest

from aiomoqt.media import dash
from aiomoqt.media.cmaf import (
    CmafChunker, _box, _full, chunk_decode_time, shift_decode_times, video_track,
)
from aiomoqt.media.dash import (
    DashError, Presentation, SegmentFeed, expand, parse_datetime,
    parse_duration, parse_mpd,
)
from aiomoqt.media.sources import Mp4Error, _boxes, _find

_NS = 'xmlns="urn:mpeg:dash:schema:mpd:2011"'


def test_parse_duration_and_datetime():
    assert parse_duration('PT2S') == 2
    assert parse_duration('PT1H2M3.5S') == Fraction(7447, 2)
    assert parse_duration('P1DT1S') == 86401
    assert parse_duration(None) is None
    with pytest.raises(DashError):
        parse_duration('2 seconds')
    assert parse_datetime('1970-01-01T00:16:40Z') == 1000.0
    assert parse_datetime('1970-01-01T00:00:01.5') == 1.5


def test_expand():
    assert expand('$RepresentationID$/$Number%05d$.m4s', 'v1', number=42) \
        == 'v1/00042.m4s'
    assert expand('s-$Time$-$Bandwidth$$$.m4s', 'a', time_=900, bandwidth=8) \
        == 's-900-8$.m4s'
    with pytest.raises(DashError):
        expand('$Number$.m4s', 'v')


_STATIC = f"""<MPD {_NS} type="static" mediaPresentationDuration="PT5S">
  <BaseURL>https://cdn.example/root/</BaseURL>
  <Period>
    <BaseURL>p0/</BaseURL>
    <AdaptationSet contentType="video" mimeType="video/mp4">
      <SegmentTemplate timescale="1000" initialization="$RepresentationID$/init.mp4"
                       media="$RepresentationID$/$Time$.m4s"/>
      <Representation id="hi" codecs="avc1.64001f" bandwidth="3000000"
                      width="1280" height="720">
        <SegmentTemplate startNumber="10">
          <SegmentTimeline><S t="0" d="2000" r="1"/><S d="1000"/></SegmentTimeline>
        </SegmentTemplate>
      </Representation>
      <Representation id="lo" codecs="avc1.64001e" bandwidth="800000"
                      width="640" height="360">
        <BaseURL>../alt/</BaseURL>
        <SegmentTemplate>
          <SegmentTimeline><S t="0" d="2000" r="-1"/></SegmentTimeline>
        </SegmentTemplate>
      </Representation>
    </AdaptationSet>
    <AdaptationSet mimeType="audio/mp4" lang="fr">
      <SegmentTemplate timescale="48000" duration="96000" startNumber="1"
                       initialization="a/init.mp4" media="a/$Number$.m4s"/>
      <Representation id="a1" codecs="mp4a.40.2" bandwidth="64000"/>
    </AdaptationSet>
    <AdaptationSet mimeType="audio/mp4" lang="en">
      <Role schemeIdUri="urn:mpeg:dash:role:2011" value="main"/>
      <SegmentList timescale="1000" duration="2500">
        <Initialization sourceURL="b.mp4" range="0-99"/>
        <SegmentURL media="b.mp4" mediaRange="100-199"/>
        <SegmentURL media="b.mp4" mediaRange="200-299"/>
      </SegmentList>
      <Representation id="b1" codecs="mp4a.40.2" bandwidth="96000"/>
      <Representation id="b2" codecs="mp4a.40.2" bandwidth="128000"/>
    </AdaptationSet>
    <AdaptationSet contentType="text" mimeType="application/mp4">
      <Representation id="t" codecs="stpp" bandwidth="1"/>
    </AdaptationSet>
  </Period>
</MPD>""".encode()


def _locate(rep, live_edge=None):
    return [(s.number, s.start, s.duration, rep.locate(s).url, s.byte_range)
            for s in rep.segments(live_edge)]


def test_static_mpd_addressing():
    mpd = parse_mpd(_STATIC, 'https://cdn.example/manifest.mpd')
    reps = {r.id: r for r in mpd.representations}
    hi, lo, a1, b1 = reps['hi'], reps['lo'], reps['a1'], reps['b1']
    assert (hi.kind, hi.width, hi.timescale, hi.start_number) == ('video', 1280, 1000, 10)
    assert hi.init_url == 'https://cdn.example/root/p0/hi/init.mp4'
    assert _locate(hi) == [
        (10, 0, 2000, 'https://cdn.example/root/p0/hi/0.m4s', None),
        (11, 2000, 2000, 'https://cdn.example/root/p0/hi/2000.m4s', None),
        (12, 4000, 1000, 'https://cdn.example/root/p0/hi/4000.m4s', None)]
    # r=-1 repeats to the period end; BaseURL resolves per level
    assert [u for *_, u, _ in _locate(lo)] == [
        f'https://cdn.example/root/alt/lo/{t}.m4s' for t in (0, 2000, 4000)]
    # $Number$ with @duration: ceil(5 s / 2 s) segments
    assert [(n, u) for n, _, _, u, _ in _locate(a1)] == [
        (1, 'https://cdn.example/root/p0/a/1.m4s'),
        (2, 'https://cdn.example/root/p0/a/2.m4s'),
        (3, 'https://cdn.example/root/p0/a/3.m4s')]
    assert (b1.init_url, b1.init_range) == ('https://cdn.example/root/p0/b.mp4', '0-99')
    assert [(n, s, r) for n, s, _, _, r in _locate(b1)] == [
        (1, 0, '100-199'), (2, 2500, '200-299')]
    assert not reps['t'].supported


def test_selection():
    pres = Presentation('https://cdn.example/manifest.mpd',
                        lambda url, rng=None: _STATIC)
    videos, audio = pres.select('best', True)
    assert [v.id for v in videos] == ['hi']
    assert audio.id == 'b2'  # main-role set first, then its best bandwidth
    videos, audio = pres.select('all', False)
    assert [v.id for v in videos] == ['hi', 'lo'] and audio is None


@pytest.mark.parametrize('extra, reason', [
    ('<ContentProtection schemeIdUri="urn:mpeg:dash:mp4protection:2011"/>',
     'encrypted'),
    ('<SegmentBase indexRange="0-99"/>', 'SegmentBase'),
])
def test_unsupported_representations_explain_themselves(extra, reason):
    xml = f"""<MPD {_NS} type="static" mediaPresentationDuration="PT2S">
      <Period><AdaptationSet mimeType="video/mp4">{extra}
        <Representation id="v" codecs="avc1.64001f" bandwidth="1"/>
      </AdaptationSet></Period></MPD>""".encode()
    pres = Presentation('http://x/m.mpd', lambda url, rng=None: xml)
    with pytest.raises(DashError, match=reason):
        pres.select('best', True)


class _Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, dt):
        self.t += dt


def _feed(pres, rep_id, stop, start=None):
    rep = pres.representation(rep_id)
    return SegmentFeed(pres, rep, pres.start_time([rep]) if start is None
                       else start, stop)


_LIVE = f"""<MPD {_NS} type="dynamic" availabilityStartTime="1970-01-01T00:00:00Z"
     minimumUpdatePeriod="PT10S" suggestedPresentationDelay="PT4S">
  <UTCTiming schemeIdUri="urn:mpeg:dash:utc:direct:2014" value="1970-01-01T00:16:40Z"/>
  <Period start="PT0S">
    <AdaptationSet contentType="video" mimeType="video/mp4">
      <SegmentTemplate timescale="90000" duration="180000" startNumber="0"
                       initialization="$RepresentationID$/init.mp4"
                       media="$RepresentationID$/$Number$.m4s"/>
      <Representation id="v" codecs="avc1.64001f" bandwidth="1"/>
    </AdaptationSet>
  </Period>
</MPD>""".encode()


def test_live_number_feed_waits_for_availability():
    clock = _Clock(990.0)  # UTCTiming says it is really 1000.0
    fetched = []

    def fetch(url, rng=None):
        if url.endswith('.mpd'):
            return _LIVE
        fetched.append((round(clock.t + 10, 1), url.rsplit('/', 2)[-2:]))
        return url.encode()

    stop = threading.Event()
    pres = Presentation('http://live/m.mpd', fetch, clock=clock, sleep=clock.sleep)
    assert pres.now() == 1000.0
    feed = _feed(pres, 'v', stop)
    assert feed.read(1 << 20) == b'http://live/v/init.mp4'
    # 4 s behind a 1000 s edge, 2 s segments: start in segment 498
    for _ in range(4):
        feed.read(1 << 20)
    assert fetched[1:] == [
        (1000.0, ['v', '498.m4s']), (1000.0, ['v', '499.m4s']),
        (1002.0, ['v', '500.m4s']), (1004.0, ['v', '501.m4s'])]
    assert feed.segment_of(Fraction(998)) == 499
    assert feed.segment_of(Fraction(9978, 10)) == 498
    assert feed.segment_of(Fraction(9995, 10)) == 499  # just before 500
    assert feed.segment_of(Fraction(99995, 100)) == 500  # within the slack
    stop.set()
    assert feed.read(1) == b''


def _timeline_mpd(start_number, entries):
    s = ''.join(f'<S t="{t}" d="2000"/>' for t in entries)
    return f"""<MPD {_NS} type="dynamic" availabilityStartTime="1970-01-01T00:00:00Z"
         minimumUpdatePeriod="PT2S">
      <Period start="PT0S"><AdaptationSet mimeType="video/mp4">
        <SegmentTemplate timescale="1000" startNumber="{start_number}"
                         initialization="init.mp4" media="$Time$.m4s">
          <SegmentTimeline>{s}</SegmentTimeline></SegmentTemplate>
        <Representation id="v" codecs="avc1.64001f" bandwidth="1"/>
      </AdaptationSet></Period></MPD>""".encode()


def test_live_timeline_refresh_keeps_numbers_monotonic():
    # The window slides between reloads; startNumber is never updated.
    clock = _Clock(106.0)
    versions = [_timeline_mpd(1, [100000, 102000, 104000]),
                _timeline_mpd(1, [102000, 104000, 106000])]
    fetched = []

    def fetch(url, rng=None):
        if url.endswith('.mpd'):
            return versions[0] if clock.t < 108.0 else versions[1]
        fetched.append(url.rsplit('/', 1)[-1])
        return b'x'

    stop = threading.Event()
    pres = Presentation('http://live/m.mpd', fetch, clock=clock, sleep=clock.sleep)
    feed = _feed(pres, 'v', stop, start=Fraction(102))
    for _ in range(4):
        feed.read(1)
    assert fetched == ['init.mp4', '102000.m4s', '104000.m4s', '106000.m4s']
    assert [n for *_, n in feed._history] == [2, 3, 4]


def test_live_feed_ends_when_the_mpd_stops_advancing():
    # Four segment durations (8 s) with no new segment end the feed.
    clock = _Clock(106.0)
    xml = _timeline_mpd(1, [100000, 102000, 104000])
    fetched = []

    def fetch(url, rng=None):
        if url.endswith('.mpd'):
            return xml
        fetched.append(url.rsplit('/', 1)[-1])
        return b'x'

    pres = Presentation('http://live/m.mpd', fetch, clock=clock, sleep=clock.sleep)
    feed = _feed(pres, 'v', threading.Event(), start=Fraction(102))
    while feed.read(1):
        pass
    assert fetched == ['init.mp4', '102000.m4s', '104000.m4s']
    assert 8.0 <= clock.t - 106.0 <= 8.5


def test_stop_interrupts_a_live_wait():
    xml = _timeline_mpd(1, [100000])
    pres = Presentation('http://live/m.mpd',
                        lambda url, rng=None: xml if url.endswith('.mpd') else b'x')
    stop = threading.Event()
    feed = _feed(pres, 'v', stop, start=Fraction(10 ** 9))  # beyond the timeline
    assert feed.read(1) == b'x'  # init
    out = []
    reader = threading.Thread(target=lambda: out.append(feed.read(1)))
    t0 = time.monotonic()
    reader.start()
    time.sleep(0.2)
    stop.set()
    reader.join(2)
    assert out == [b''] and time.monotonic() - t0 < 1.0


def test_static_feed_takes_each_segment_once():
    # A short last segment once made the next-segment pick repeat it.
    xml = f"""<MPD {_NS} type="static" mediaPresentationDuration="PT4.1S">
      <Period><AdaptationSet mimeType="audio/mp4">
        <SegmentTemplate timescale="1000" initialization="i.mp4" media="$Time$.m4s">
          <SegmentTimeline><S t="0" d="2000" r="1"/><S d="100"/></SegmentTimeline>
        </SegmentTemplate>
        <Representation id="a" codecs="mp4a.40.2" bandwidth="1"/>
      </AdaptationSet></Period></MPD>""".encode()
    fetched = []

    def fetch(url, rng=None):
        fetched.append(url.rsplit('/', 1)[-1])
        return xml if url.endswith('.mpd') else b'x'

    pres = Presentation('http://vod/m.mpd', fetch)
    feed = _feed(pres, 'a', threading.Event())
    while feed.read(1):
        pass
    assert fetched == ['m.mpd', 'i.mp4', '0.m4s', '2000.m4s', '4000.m4s']


# -- Periods ------------------------------------------------------------

def _set(aset_attrs, reps, media='$RepresentationID$/$Number$.m4s', extra=''):
    """An AdaptationSet: reps are (id, codecs, bandwidth)."""
    body = ''.join(f'<Representation id="{i}" codecs="{c}" bandwidth="{b}"/>'
                   for i, c, b in reps)
    return (f'<AdaptationSet {aset_attrs}><SegmentTemplate timescale="1000" '
            f'duration="2000" startNumber="1" media="{media}" '
            f'initialization="$RepresentationID$/init.mp4"{extra}/>{body}'
            '</AdaptationSet>')


def test_parse_mpd_keeps_every_period():
    v = _set('id="1" contentType="video"', [('v', 'avc1.64001f', 1)])
    xml = f"""<MPD {_NS} type="static" mediaPresentationDuration="PT10S">
      <Period id="a">{v}</Period>
      <Period id="b" start="PT4S" duration="PT3S">{v}</Period>
      <Period id="c"><AdaptationSet mimeType="audio/mp4" lang="en">
        <SegmentTemplate timescale="1000" duration="1000" media="$Number$.m4s"/>
        <Representation id="x" codecs="mp4a.40.2" bandwidth="1"/>
      </AdaptationSet></Period></MPD>""".encode()
    mpd = parse_mpd(xml, 'http://x/m.mpd')
    assert [(p.id, p.start, p.duration) for p in mpd.periods] == [
        ('a', 0, 4), ('b', 4, 3), ('c', 7, 3)]
    assert mpd.representations == mpd.periods[0].representations
    (va,), (vb,), (xc,) = (p.representations for p in mpd.periods)
    assert (va.period_id, va.aset_id, va.period_start, va.period_duration) == (
        'a', '1', 0, 4)
    assert (vb.period_id, vb.period_start) == ('b', 4)
    assert (xc.period_id, xc.aset_id, xc.lang, xc.period_duration) == ('c', None, 'en', 3)
    assert mpd.period('b', Fraction(0)) is mpd.periods[1]
    live = xml.replace(b'type="static"', b'type="dynamic" '
                       b'availabilityStartTime="1970-01-01T00:00:00Z"')
    assert parse_mpd(live, 'http://x/m.mpd', now=5.0).representations == [vb]


@contextlib.contextmanager
def _warnings(caplog):
    """caplog for dash's logger, which does not propagate."""
    caplog.set_level(logging.WARNING, logger=dash.logger.name)
    dash.logger.addHandler(caplog.handler)
    try:
        yield
    finally:
        dash.logger.removeHandler(caplog.handler)


def test_static_feed_follows_matching_representations_across_periods(caplog):
    # Period 2 renames and reorders; its media time runs on from Period 1.
    p1 = (_set('id="v" contentType="video"',
               [('hi', 'avc1.64001f', 3000000), ('lo', 'avc1.64001e', 800000)])
          + _set('contentType="audio" lang="en"', [('en', 'mp4a.40.2', 128000)])
          + _set('contentType="audio" lang="fr"', [('fr', 'mp4a.40.2', 64000)]))
    p2 = (_set('contentType="audio" lang="fr"', [('fr2', 'mp4a.40.2', 64000)],
               extra=' presentationTimeOffset="4000"')
          + _set('contentType="audio" lang="en"', [('op', 'opus', 128000)],
                 extra=' presentationTimeOffset="4000"')
          + _set('contentType="audio" lang="en"', [('en2', 'mp4a.40.2', 96000)],
                 extra=' presentationTimeOffset="4000"')
          + _set('id="v" contentType="video"',
                 [('hi2', 'avc1.64001f', 2800000), ('lo2', 'avc1.64001e', 900000)],
                 extra=' presentationTimeOffset="4000"'))
    xml = f"""<MPD {_NS} type="static" mediaPresentationDuration="PT8S">
      <Period id="p1" duration="PT4S">{p1}</Period>
      <Period id="p2"><BaseURL>p2/</BaseURL>{p2}</Period></MPD>""".encode()
    fetched = []

    def fetch(url, rng=None):
        fetched.append(url.split('//x/', 1)[1])
        return xml if url.endswith('.mpd') else b'x'

    pres = Presentation('http://x/m.mpd', fetch)
    with _warnings(caplog):
        for rep_id in ('lo', 'en'):
            fetched.clear()
            feed = _feed(pres, rep_id, threading.Event())
            while feed.read(1 << 20):
                pass
            mate = {'lo': 'lo2', 'en': 'en2'}[rep_id]
            assert fetched == [f'{rep_id}/init.mp4', f'{rep_id}/1.m4s', f'{rep_id}/2.m4s',
                               f'p2/{mate}/init.mp4', f'p2/{mate}/1.m4s',
                               f'p2/{mate}/2.m4s']
            assert [n for *_, n in feed._history] == [1, 2, 3, 4]
            assert [s for s, *_ in feed._history] == [0, 2, 4, 6]
    assert not caplog.records


def _init(config=b'\x01\x64\x00\x1f', timescale=1000):
    return CmafChunker(video_track('avc1', config, 64, 64, timescale)).init_segment()


def _segment(decode_time, timescale=1000):
    return CmafChunker(video_track('avc1', b'', 64, 64, timescale)).chunk(
        b'\x00' * 8, 2000, decode_time=decode_time)


def _live_periods(second):
    p0 = _set('id="v" contentType="video"', [('v', 'avc1.64001f', 1)],
              media='p0/$Number$.m4s').replace('startNumber="1"', 'startNumber="0"')
    p1 = ('' if not second else '<Period id="p1" start="PT109S">' + _set(
        'id="v" contentType="video"', [('v', 'avc1.64001f', 1)],
        media='p1/$Number$.m4s').replace('startNumber="1"', 'startNumber="0"')
        .replace('$RepresentationID$/init', 'p1/init') + '</Period>')
    return f"""<MPD {_NS} type="dynamic" availabilityStartTime="1970-01-01T00:00:00Z"
         minimumUpdatePeriod="PT2S" suggestedPresentationDelay="PT4S">
      <Period id="p0" start="PT0S">{p0}</Period>{p1}</MPD>""".encode()


def test_live_feed_moves_to_a_period_added_at_the_live_edge():
    # The MPD gains Period p1 (media time from 0) shortly before it starts,
    # cutting p0's last segment short.
    clock = _Clock(106.0)
    fetched, tfdt = [], []

    def fetch(url, rng=None):
        if url.endswith('.mpd'):
            return _live_periods(clock.t >= 107.5)
        name = url.split('//live/', 1)[1]
        fetched.append((round(clock.t, 1), name))
        if name.endswith('init.mp4'):
            return _init()
        return _segment(int(name.rsplit('/', 1)[1].split('.')[0]) * 2000)

    stop = threading.Event()
    pres = Presentation('http://live/m.mpd', fetch, clock=clock, sleep=clock.sleep)
    feed = _feed(pres, 'v', stop)
    feed.read(1 << 20)
    for _ in range(6):
        tfdt.append(chunk_decode_time(feed.read(1 << 20)))
    assert fetched == [
        (106.0, 'v/init.mp4'), (106.0, 'p0/51.m4s'), (106.0, 'p0/52.m4s'),
        (108.0, 'p0/53.m4s'), (109.0, 'p0/54.m4s'), (109.0, 'p1/init.mp4'),
        (111.0, 'p1/0.m4s'), (113.0, 'p1/1.m4s')]
    assert [n for *_, n in feed._history] == [51, 52, 53, 54, 55, 56]
    assert [s for s, *_ in feed._history] == [102, 104, 106, 108, 109, 111]
    assert tfdt == [102000, 104000, 106000, 108000, 109000, 111000]
    stop.set()


@pytest.mark.parametrize('init, codecs, why', [
    (_init(config=b'\x01\x64\x00\x28'), 'avc1.640028', 'codec config changes'),
    (_init(timescale=90000), 'avc1.64001f', 'timescale changes from 1000 to 90000'),
    (_init(), 'hvc1.1.6.L93.B0', 'no matching representation'),
], ids=['config', 'timescale', 'codec'])
def test_incompatible_period_ends_the_feed(caplog, init, codecs, why):
    p1 = _set('contentType="video"', [('v', 'avc1.64001f', 1)])
    p2 = _set('contentType="video"', [('w', codecs, 1)])
    xml = f"""<MPD {_NS} type="static" mediaPresentationDuration="PT8S">
      <Period id="p1" duration="PT4S">{p1}</Period>
      <Period id="p2">{p2}</Period></MPD>""".encode()
    fetched = []

    def fetch(url, rng=None):
        name = url.split('//x/', 1)[1]
        fetched.append(name)
        if name.endswith('.mpd'):
            return xml
        if name.endswith('init.mp4'):
            return _init() if name.startswith('v/') else init
        return _segment(0)

    pres = Presentation('http://x/m.mpd', fetch)
    feed = _feed(pres, 'v', threading.Event())
    with _warnings(caplog):
        while feed.read(1 << 20):
            pass
    assert [n for n in fetched if not n.startswith('w/')] == [
        'm.mpd', 'v/init.mp4', 'v/1.m4s', 'v/2.m4s']
    assert [r.getMessage() for r in caplog.records] == [
        f"DASH: representation v ends at period p2: {why}"]


def _fragment(*trafs, payload=b'abcd'):
    """styp + moof (one traf per (tfdt version, decode time, tfhd flags))
    + mdat holding `payload` once per traf."""
    def moof(offsets):
        return _box(b'moof', _full(b'mfhd', 0, 0, struct.pack('>I', 1)), *(
            _box(b'traf', _full(b'tfhd', 0, flags, struct.pack('>I', 1)),
                 _full(b'tfdt', v, 0, struct.pack('>Q' if v else '>I', t)),
                 _full(b'trun', 0, 0x201, struct.pack('>IiI', 1, off, len(payload))))
            for (v, t, flags), off in zip(trafs, offsets)))
    size = len(moof([0] * len(trafs)))
    offsets = [size + 8 + i * len(payload) for i in range(len(trafs))]
    return (_box(b'styp', b'cmfc') + moof(offsets)
            + _box(b'mdat', payload * len(trafs)))


def _read(fragment):
    """[(tfdt version, decode time, trun data offset)] and the moof's
    position."""
    moof = next(b - 8 for t, b, e in _boxes(fragment, 0, len(fragment))
                if t == b'moof')
    out = []
    for t, b, e in _boxes(fragment, moof + 8, moof + struct.unpack_from(
            '>I', fragment, moof)[0]):
        if t == b'traf':
            tfdt, trun = _find(fragment, b, e, b'tfdt'), _find(fragment, b, e, b'trun')
            v = fragment[tfdt[0]]
            dt = struct.unpack_from('>Q' if v else '>I', fragment, tfdt[0] + 4)[0]
            out.append((v, dt, struct.unpack_from('>i', fragment, trun[0] + 8)[0]))
    return out, moof


def test_shift_decode_times():
    base = 0x020000  # default-base-is-moof
    frag = _fragment((1, 1000, base), (0, 2000, base))
    offsets = [off for *_, off in _read(frag)[0]]
    shifted = shift_decode_times(frag, 500)
    assert len(shifted) == len(frag)
    assert _read(shifted)[0] == [(1, 1500, offsets[0]), (0, 2500, offsets[1])]
    assert chunk_decode_time(shifted) == 1500
    # past 32 bits a version 0 tfdt grows to version 1 and data offsets
    # based on the moof follow: every one with default-base-is-moof, else
    # only the first traf's
    for flags, moved in ((base, (8, 8)), (0, (8, 0))):
        frag = _fragment((0, 5, flags), (0, 6, flags))
        (o1, o2), moof = _read(frag)
        grown = shift_decode_times(frag, 1 << 32)
        assert len(grown) == len(frag) + 8
        assert grown[:moof] == frag[:moof]  # the styp before it
        assert _read(grown)[0] == [(1, (1 << 32) + 5, o1[2] + moved[0]),
                                   (1, (1 << 32) + 6, o2[2] + moved[1])]
        assert grown[moof + o1[2] + 8:][:4] == b'abcd'
    with pytest.raises(Mp4Error):
        shift_decode_times(frag, -6)
