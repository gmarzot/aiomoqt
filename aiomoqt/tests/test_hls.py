"""HLS playlist handling: master and media parsing, selection, and the
segment feed's live timing, against in-test playlists with a fake fetch
and clock (no network, no PyAV)."""
import logging
import struct
import threading
import time

import pytest

from aiomoqt.media.dash import parse_datetime
from aiomoqt.media.hls import (
    HlsError, MediaPlaylist, Presentation, Rendition, SegmentFeed, Variant,
    parse_attributes, parse_playlist, sniff,
)

_MOV = b'\x00\x00\x00\x10ftyp'


@pytest.fixture
def log(caplog):
    """aiomoqt loggers do not propagate: attach caplog to this one."""
    lg = logging.getLogger('aiomoqt.media.hls')
    lg.addHandler(caplog.handler)
    caplog.set_level(logging.INFO, logger='aiomoqt.media.hls')
    yield caplog
    lg.removeHandler(caplog.handler)


def test_attribute_lists():
    a = parse_attributes('BANDWIDTH=1280000,CODECS="avc1.4d401f,mp4a.40.2",'
                         'RESOLUTION=640x360, NAME="a, b",FRAME-RATE=29.970')
    assert a == {'BANDWIDTH': '1280000', 'CODECS': 'avc1.4d401f,mp4a.40.2',
                 'RESOLUTION': '640x360', 'NAME': 'a, b', 'FRAME-RATE': '29.970'}


_MASTER = b"""#EXTM3U
#EXT-X-VERSION:6
#EXT-X-INDEPENDENT-SEGMENTS
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aac",NAME="French",LANGUAGE="fr",AUTOSELECT=YES,URI="audio/fr.m3u8"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aac",NAME="English",LANGUAGE="en",DEFAULT=YES,AUTOSELECT=YES,URI="audio/en.m3u8"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="ec3",NAME="English",DEFAULT=YES,URI="audio/ec3.m3u8"
#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="English",URI="subs/en.m3u8"
#EXT-X-MEDIA:TYPE=CLOSED-CAPTIONS,GROUP-ID="cc",NAME="CC1",INSTREAM-ID="CC1"
#EXT-X-STREAM-INF:BANDWIDTH=2500000,AVERAGE-BANDWIDTH=2200000,RESOLUTION=1280x720,CODECS="avc1.64001f,mp4a.40.2",FRAME-RATE=30.000,AUDIO="aac",SUBTITLES="subs"
v720/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2900000,RESOLUTION=1280x720,CODECS="avc1.64001f,ec-3",AUDIO="ec3"
v720/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360,CODECS="avc1.4d401e,mp4a.40.2",AUDIO="aac"
https://other.example/v360.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=9000000,RESOLUTION=3840x2160,CODECS="vp09.00.50.08,mp4a.40.2"
v2160/index.m3u8
#EXT-X-I-FRAME-STREAM-INF:BANDWIDTH=90000,URI="v720/iframes.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=64000,CODECS="mp4a.40.2"
audio/only.m3u8
"""


def test_master_parsing():
    pl = parse_playlist(_MASTER, 'https://cdn.example/live/master.m3u8')
    v = pl.variants[0]
    assert v == Variant('https://cdn.example/live/v720/index.m3u8', 2500000, 2200000,
                        1280, 720, 'avc1.64001f,mp4a.40.2', 30.0, 'aac')
    assert pl.variants[2].uri == 'https://other.example/v360.m3u8'
    assert [x.kind for x in pl.variants] == ['video'] * 4 + ['audio']
    assert [x.video_supported for x in pl.variants] == [True] * 3 + [False] * 2
    assert pl.renditions[1] == Rendition(
        'AUDIO', 'aac', 'English', 'en', True, True,
        'https://cdn.example/live/audio/en.m3u8')
    assert pl.renditions[4].uri is None and pl.renditions[4].type == 'CLOSED-CAPTIONS'


def test_selection(log):
    pres = Presentation('https://cdn.example/live/master.m3u8',
                        lambda url, rng=None: _MASTER)
    videos, audio = pres.select('best', True)
    # same playlist listed twice: the variant with AAC audio is kept
    assert [(v.bandwidth, v.audio) for v in videos] == [(2500000, 'aac')]
    assert audio.uri.endswith('audio/en.m3u8')           # DEFAULT=YES first
    assert 'ignoring 2 subtitle and closed-caption renditions' in log.text
    videos, audio = pres.select('all', False)
    assert [v.height for v in videos] == [720, 360] and audio is None


def test_audio_muxed_or_audio_only():
    muxed = b"""#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="main",DEFAULT=YES
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="alt",URI="alt.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=640x360,AUDIO="a"
v.m3u8
"""
    videos, audio = Presentation('http://x/m.m3u8', lambda u, r=None: muxed).select('best', True)
    assert audio is videos[0]            # the default rendition has no URI: in the variant
    only = b'#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=64000,CODECS="mp4a.40.2"\na.m3u8\n'
    videos, audio = Presentation('http://x/m.m3u8', lambda u, r=None: only).select('best', True)
    assert videos == [] and audio.uri == 'http://x/a.m3u8'
    vp9 = b'#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1,CODECS="vp09.00.50.08"\nv.m3u8\n'
    with pytest.raises(HlsError, match='video codecs'):
        Presentation('http://x/m.m3u8', lambda u, r=None: vp9).select('best', True)


_MEDIA = b"""#EXTM3U
#EXT-X-VERSION:7
#EXT-X-TARGETDURATION:4
#EXT-X-MEDIA-SEQUENCE:100
#EXT-X-DISCONTINUITY-SEQUENCE:3
#EXT-X-PLAYLIST-TYPE:EVENT
#EXT-X-START:TIME-OFFSET=-8.5,PRECISE=YES
#EXT-X-SERVER-CONTROL:CAN-BLOCK-RELOAD=YES,PART-HOLD-BACK=1.0
#EXT-X-PART-INF:PART-TARGET=0.33334
#EXT-X-MAP:URI="init.mp4",BYTERANGE="720@0"
#EXT-X-PROGRAM-DATE-TIME:2026-01-01T00:00:00.000Z
#EXT-X-DATERANGE:ID="ad1",CLASS="com.example.ad",START-DATE="2026-01-01T00:00:04Z",PLANNED-DURATION=30.0,SCTE35-OUT=0xFC30
# a comment
#EXTINF:4.0,first
#EXT-X-BYTERANGE:1000@720
media.mp4
#EXT-X-X-UNKNOWN:whatever
#EXTINF:4.0,
#EXT-X-BYTERANGE:500
media.mp4
#EXT-X-DISCONTINUITY
#EXT-X-MAP:URI="init2.mp4"
#EXT-X-KEY:METHOD=AES-128,URI="key.bin",IV=0x0
#EXTINF:3.5,
#EXT-X-BYTERANGE:200
other.mp4
#EXT-X-KEY:METHOD=NONE
#EXT-X-GAP
#EXTINF:4,
gap.mp4
#EXT-X-PART:DURATION=0.33334,URI="part0.mp4"
#EXT-X-PRELOAD-HINT:TYPE=PART,URI="part1.mp4"
#EXT-X-RENDITION-REPORT:URI="../a/index.m3u8",LAST-MSN=103
#EXT-X-ENDLIST
"""


def test_media_parsing():
    pl = parse_playlist(_MEDIA, 'http://h/live/index.m3u8')
    assert isinstance(pl, MediaPlaylist)
    assert (pl.target_duration, pl.media_sequence, pl.discontinuity_sequence,
            pl.playlist_type, pl.start_offset, pl.endlist) == (4, 100, 3, 'EVENT', -8.5, True)
    s = pl.segments
    assert [x.sequence for x in s] == [100, 101, 102, 103] and pl.last_sequence == 103
    assert [x.byte_range for x in s] == ['720-1719', '1720-2219', '0-199', None]
    assert s[0].uri == 'http://h/live/media.mp4' and s[0].duration == 4.0
    assert s[0].map == ('http://h/live/init.mp4', '0-719')
    assert s[2].map == ('http://h/live/init2.mp4', None)
    assert [x.discontinuity for x in s] == [False, False, True, False]
    assert [x.discontinuity_sequence for x in s] == [3, 3, 4, 4]
    t0 = parse_datetime('2026-01-01T00:00:00Z')
    assert [x.program_date_time for x in s] == [t0, t0 + 4, None, None]
    assert [x.key_method for x in s] == [None, None, 'AES-128', None]
    assert [x.gap for x in s] == [False, False, False, True]
    (dr,) = pl.dateranges
    assert (dr.id, dr.cls, dr.start, dr.planned_duration, dr.attributes['SCTE35-OUT']) \
        == ('ad1', 'com.example.ad', t0 + 4, 30.0, '0xFC30')
    delta = parse_playlist(b'#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:10\n'
                           b'#EXT-X-SKIP:SKIPPED-SEGMENTS=3\n#EXTINF:2,\na.ts\n', 'http://h/x')
    assert delta.segments[0].sequence == 13


@pytest.mark.parametrize('text, match', [
    (b'<MPD/>', 'EXTM3U'),
    (b'#EXTM3U\n#EXT-X-TARGETDURATION:2\nseg.ts\n', 'EXTINF'),
    (b'#EXTM3U\n#EXTINF:abc,\nseg.ts\n', 'EXTINF'),
    (b'#EXTM3U\n#EXT-X-ENDLIST\n', 'TARGETDURATION'),
])
def test_malformed_playlists(text, match):
    with pytest.raises(HlsError, match=match):
        parse_playlist(text, 'http://h/x.m3u8')
    assert issubclass(HlsError, ValueError)


def test_sniff():
    assert sniff(b'\x47\x40\x00') == 'mpegts' and sniff(_MOV) == 'mov'
    for packed in (b'ID3\x04\x00', b'\xff\xf1\x50\x80'):
        with pytest.raises(HlsError, match='packed audio'):
            sniff(packed)
    with pytest.raises(HlsError, match='neither'):
        sniff(b'<html>')


class _Clock:
    def __init__(self, t=0.0):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, dt):
        self.t += dt


def _pl(seq, n, td=2, head='', tail='', name='s'):
    lines = ['#EXTM3U', f'#EXT-X-TARGETDURATION:{td}', f'#EXT-X-MEDIA-SEQUENCE:{seq}', head]
    for k in range(seq, seq + n):
        lines += [f'#EXTINF:{td}.0,', f'{name}{k}.ts']
    return '\n'.join(lines + [tail]).encode()


class _Origin:
    """Playlist versions by time; segment bytes name the segment."""

    def __init__(self, clock, versions, missing=(), files=None):
        self.clock, self.versions, self.missing = clock, versions, set(missing)
        self.files = files or {}
        self.log = []

    def __call__(self, url, rng=None):
        name = url.rsplit('/', 1)[-1]
        self.log.append((self.clock.t, name))
        if name.endswith('.m3u8'):
            pl = [v for since, v in self.versions if since <= self.clock.t][-1]
            if pl is None:
                raise ConnectionError('origin down')
            return pl
        if name in self.missing:
            raise FileNotFoundError(name)
        if name in self.files:
            return self.files[name]
        return (_MOV if name.endswith('.mp4') else b'\x47') + name.encode()


def _run(versions, missing=(), start=None, files=None):
    """Read a live feed to its end: (feed, origin, delivered records)."""
    clock = _Clock()
    origin = _Origin(clock, versions, missing, files)
    pres = Presentation('http://o/live.m3u8', origin, clock=clock, sleep=clock.sleep)
    feed = SegmentFeed(pres, 'http://o/live.m3u8', threading.Event(), start)
    while feed.read(1 << 20):
        pass
    return feed, origin, [(r.number, r.discontinuity) for r in feed._history]


def test_live_start_reload_cadence_and_sliding_window():
    feed, origin, got = _run([
        (0, _pl(0, 4)), (3, _pl(1, 4)), (7, _pl(2, 4)),
        (9, _pl(3, 4, tail='#EXT-X-ENDLIST'))])
    # 8 s listed, three 2 s target durations back: start at sequence 1
    assert [n for n, _ in got] == [1, 2, 3, 4, 5, 6]
    # a target duration after a change, half of one after none; ENDLIST ends it
    assert [t for t, n in origin.log if n.endswith('.m3u8')] == [0, 2, 3, 5, 6, 7, 9]
    assert [(t, n) for t, n in origin.log if n.endswith('.ts')] == [
        (0, 's1.ts'), (0, 's2.ts'), (0, 's3.ts'), (3, 's4.ts'), (7, 's5.ts'), (9, 's6.ts')]
    assert feed.segment_type == 'mpegts'


def test_missing_segment_is_retried_then_skipped_and_a_stall_ends(log):
    feed, origin, got = _run([(0, _pl(0, 3)), (2, _pl(0, 4))], missing={'s1.ts'})
    assert [t for t, n in origin.log if n == 's1.ts'] == [0, 0.5, 1.5]
    assert 'skipping segment 1' in log.text
    assert [n for n, _ in got] == [0, 2, 3]
    # nothing new after sequence 3 (read at 2 s): four target durations later it ends
    assert 'no new segment' in log.text and origin.clock.t == 2 + 8
    assert feed.read(1) == b'' and origin.clock.t == 2 + 8   # stays ended


def test_failed_reload_warns_once_and_a_slid_window_is_skipped_over(log):
    _, _, got = _run([
        (0, _pl(0, 3)), (2, None), (4, _pl(5, 3, tail='#EXT-X-ENDLIST'))])
    assert log.text.count('reloading http://o/live.m3u8 failed') == 1
    assert '2 segments of http://o/live.m3u8 left the playlist unread' in log.text
    assert got == [(0, False), (1, False), (2, False), (5, False), (6, False), (7, False)]


def test_sequence_reset_is_a_discontinuity_and_numbers_keep_rising(log):
    _, _, got = _run([
        (0, _pl(100, 3)), (2, _pl(0, 2, name='r')),
        (4, _pl(0, 3, name='r', tail='#EXT-X-ENDLIST'))])
    assert got == [(100, False), (101, False), (102, False),
                   (103, True), (104, False), (105, False)]
    assert 'went back from 102 to 0' in log.text


def test_stale_playlist_copy_is_ignored(log):
    _, _, got = _run([
        (0, _pl(10, 3)), (2, _pl(9, 3)), (3, _pl(11, 3, tail='#EXT-X-ENDLIST'))])
    assert got == [(10, False), (11, False), (12, False), (13, False)]
    assert 'went back' not in log.text


def test_gap_skipped_and_discontinuity_marked():
    vod = b"""#EXTM3U
#EXT-X-TARGETDURATION:2
#EXTINF:2,
s0.ts
#EXT-X-DISCONTINUITY
#EXT-X-GAP
#EXTINF:2,
s1.ts
#EXTINF:2,
s2.ts
#EXT-X-DISCONTINUITY
#EXTINF:2,
s3.ts
#EXT-X-ENDLIST
"""
    _, origin, got = _run([(0, vod)])
    assert got == [(0, False), (2, True), (3, True)]   # s1's discontinuity carries to s2
    assert 's1.ts' not in [n for _, n in origin.log]


@pytest.mark.parametrize('head, start, first', [
    ('#EXT-X-START:TIME-OFFSET=-3', None, 2),
    ('#EXT-X-START:TIME-OFFSET=3', None, 1),
    ('', 3, 3),
    ('', 7, 0),          # a start_sequence not listed: the playlist's own start
])
def test_start_point(head, start, first):
    _, _, got = _run([(0, _pl(0, 4, head=head, tail='#EXT-X-ENDLIST'))], start=start)
    assert got[0][0] == first


def test_encrypted_refused_at_open_or_ends_the_feed(log):
    key = '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://k"'
    with pytest.raises(HlsError, match='METHOD=SAMPLE-AES'):
        _run([(0, _pl(0, 3, head=key))])
    later = _pl(0, 3).replace(b's2.ts', b's2.ts\n' + key.encode() + b'\n#EXTINF:2.0,\ns3.ts')
    _, _, got = _run([(0, _pl(0, 3)), (2, later)])
    assert [n for n, _ in got] == [0, 1, 2] and 'is encrypted (METHOD=SAMPLE-AES)' in log.text


def _box(btype, *parts):
    body = b''.join(parts)
    return struct.pack('>I', 8 + len(body)) + btype + body


def _init(brand=b'iso6', timescale=90000):
    """An fMP4 init section with one trak (track ID 1)."""
    full = bytes(4)
    tkhd = _box(b'tkhd', full, bytes(8), struct.pack('>I', 1), bytes(60))
    mdhd = _box(b'mdhd', full, bytes(8), struct.pack('>I', timescale), bytes(8))
    stsd = _box(b'stsd', full, struct.pack('>I', 1), _box(b'avc1', bytes(16)))
    trak = _box(b'trak', tkhd, _box(b'mdia', mdhd, _box(b'minf', _box(b'stbl', stsd))))
    return _box(b'ftyp', brand) + _box(b'moov', _box(b'mvhd', bytes(100)), trak)


def test_init_change_continues_only_with_the_same_tracks(log):
    # i2 differs from i1 in its bytes only, i3 in its timescale
    files = {'i1.mp4': _init(), 'i2.mp4': _init(b'cmfc'), 'i3.mp4': _init(timescale=48000)}
    v1 = _pl(0, 2, head='#EXT-X-MAP:URI="i1.mp4"')
    v2 = v1.replace(b's1.ts', b's1.ts\n#EXT-X-MAP:URI="i2.mp4"\n#EXTINF:2.0,\ns2.ts\n'
                    b'#EXT-X-MAP:URI="i3.mp4"\n#EXTINF:2.0,\ns3.ts')
    feed, origin, got = _run([(0, v1), (2, v2)], files=files)
    assert feed.segment_type == 'mov'
    assert [n for _, n in origin.log if not n.endswith('.m3u8')] == [
        'i1.mp4', 's0.ts', 's1.ts', 'i2.mp4', 's2.ts', 'i3.mp4']
    assert [n for n, _ in got] == [0, 1, 2] and 'init segment changed at sequence 3' in log.text
    assert feed.read(1) == b'' and log.text.count('init segment changed') == 1


def test_segment_at_maps_output_offsets():
    resource = _MOV + bytes(200)
    vod = b"""#EXTM3U
#EXT-X-TARGETDURATION:2
#EXT-X-MAP:URI="all.mp4",BYTERANGE="16@0"
#EXTINF:2,
#EXT-X-BYTERANGE:100@16
all.mp4
#EXTINF:2,
#EXT-X-BYTERANGE:50
all.mp4
#EXT-X-ENDLIST
"""
    ranges = []

    def fetch(url, rng=None):
        if url.endswith('.m3u8'):
            return vod
        ranges.append(rng)
        a, b = map(int, rng.split('-'))
        return resource[a:b + 1]

    feed = SegmentFeed(Presentation('http://o/v.m3u8', fetch), 'http://o/v.m3u8',
                       threading.Event())
    out = b''.join(iter(lambda: feed.read(7), b''))
    assert out == resource[:166] and ranges == ['0-15', '16-115', '116-165']
    assert [feed.segment_at(p) and feed.segment_at(p).sequence
            for p in (-1, None, 0, 15, 16, 115, 116, 10 ** 6)] \
        == [None, None, None, None, 0, 0, 1, 1]
    assert feed.segment_at(16).offset == 16 and feed.segment_at(116).offset == 116


def test_lone_media_playlist_is_one_variant_fetched_once():
    fetched = []

    def fetch(url, rng=None):
        fetched.append(url.rsplit('/', 1)[-1])
        return _pl(0, 2, tail='#EXT-X-ENDLIST') if url.endswith('.m3u8') else b'\x47'

    pres = Presentation('http://o/one.m3u8', fetch)
    videos, audio = pres.select('best', True)
    assert videos == [Variant('http://o/one.m3u8')] and audio is videos[0]
    feed = SegmentFeed(pres, videos[0].uri, threading.Event())
    while feed.read(1 << 20):
        pass
    assert fetched == ['one.m3u8', 's0.ts', 's1.ts'] and feed.first_sequence == 0


def test_stop_interrupts_a_live_wait():
    pl = _pl(0, 1)
    pres = Presentation('http://o/live.m3u8',
                        lambda url, rng=None: pl if url.endswith('.m3u8') else b'\x47')
    stop = threading.Event()
    feed = SegmentFeed(pres, 'http://o/live.m3u8', stop)
    assert feed.read(1 << 20) == b'\x47'
    out = []
    reader = threading.Thread(target=lambda: out.append(feed.read(1)))
    t0 = time.monotonic()
    reader.start()
    time.sleep(0.2)
    stop.set()
    reader.join(2)
    assert out == [b''] and time.monotonic() - t0 < 1.0
