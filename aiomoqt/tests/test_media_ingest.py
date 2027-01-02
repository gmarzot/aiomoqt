"""Media ingest (PyAV): pub_media --input flags, rendition selection,
CMAF chunk timing and grouping, and pub_media --input end to end through
a relay. Fixtures are HLS ladders written by PyAV, served over local
HTTP; tests needing PyAV skip without the `media` extra."""
import asyncio
import contextlib
import functools
import http.server
import io
import logging
import os
import ssl
import sys
import threading
from fractions import Fraction
from types import SimpleNamespace

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.media import MediaSubscriber
from aiomoqt.media import dash as dash_module
from aiomoqt.media import hls as hls_module
from aiomoqt.media import ingest as ingest_module
from aiomoqt.media.cmaf import (
    chunk_decode_time, init_timescale, set_chunk_timing, shift_decode_times,
)
from aiomoqt.media.ingest import INSTALL_HINT, Ingest, load_av
from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.tools import pub_media

_BASE_PORT = 15970
_RUNGS = ((320, 180, 400_000), (160, 90, 150_000))
_SECONDS = 4
_FPS = 30


def _parse(monkeypatch, *argv, url='moqt://localhost:4433/'):
    monkeypatch.setattr(sys, 'argv', ['pub_media', url, *argv])
    return pub_media.parse_args()


def test_input_implies_cmaf_and_best(monkeypatch):
    args = _parse(monkeypatch, '--input', 'x.m3u8')
    assert (args.packaging, args.rendition) == ('cmaf', 'best')
    assert _parse(monkeypatch).packaging == 'loc'


@pytest.mark.parametrize('argv', [
    ('--rendition', 'all'),
    ('--input', 'x.m3u8', '--packaging', 'loc'),
    ('--input', 'x.m3u8', '--loop'),
    ('--input', 'x.m3u8', '--mp4', 'y.mp4'),
    ('--packaging', 'cmaf'),
])
def test_input_flag_conflicts(monkeypatch, argv):
    with pytest.raises(SystemExit):
        _parse(monkeypatch, *argv)


def test_load_av_names_the_extra(monkeypatch):
    monkeypatch.setitem(sys.modules, 'av', None)
    with pytest.raises(ImportError, match=r"aiomoqt\[media\]"):
        load_av()


async def test_input_without_pyav_exits_with_the_install_hint(monkeypatch):
    args = _parse(monkeypatch, '--input', 'http://127.0.0.1:9/x.m3u8')
    monkeypatch.setitem(sys.modules, 'av', None)
    with pytest.raises(SystemExit) as e:
        await pub_media._open_ingest(args)
    assert INSTALL_HINT in str(e.value)


async def test_cancelled_open_stops_the_ingest_thread(monkeypatch):
    seen = {}

    def ingest(url, rendition, audio, stop):
        seen['stop'] = stop
        stop.wait(5)
        raise RuntimeError('stopped')

    args = _parse(monkeypatch, '--input', 'http://127.0.0.1:9/x.m3u8')
    monkeypatch.setattr(pub_media, 'Ingest', ingest)
    task = asyncio.ensure_future(pub_media._open_ingest(args))
    for _ in range(100):
        if 'stop' in seen:
            break
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert seen['stop'].is_set()


# -- fixtures -----------------------------------------------------------

def _write_variant(root: str, name: str, segment_type: str, rung, *,
                   single_file=False, offset=0, segment_options=None,
                   mux_options=None) -> str:
    """One HLS VOD variant (H.264 + AAC muxed, 1 s segments, B-frames),
    timestamps `offset` seconds in; returns its media playlist."""
    av = load_av()
    w, h, bitrate = rung
    ext = 'm4s' if segment_type == 'fmp4' else 'ts'
    opts = {'hls_time': '1', 'hls_playlist_type': 'vod',
            'hls_segment_type': segment_type,
            'hls_segment_filename': os.path.join(root, f"{name}_%03d.{ext}")}
    if single_file:
        opts['hls_flags'] = 'single_file'
        opts['hls_segment_filename'] = os.path.join(root, f"{name}.{ext}")
    if segment_type == 'fmp4':
        opts['hls_fmp4_init_filename'] = f"{name}_init.mp4"
    if segment_options:
        opts['hls_segment_options'] = segment_options
    opts.update(mux_options or {})
    out = av.open(os.path.join(root, f"{name}.m3u8"), 'w', format='hls',
                  options=opts)
    v = out.add_stream('libx264', rate=_FPS, options={
        'g': str(_FPS), 'keyint_min': str(_FPS), 'sc_threshold': '0',
        'bf': '2', 'preset': 'ultrafast'})
    v.width, v.height, v.pix_fmt, v.bit_rate = w, h, 'yuv420p', bitrate
    a = out.add_stream('aac', rate=48000, layout='mono')
    for i in range(_SECONDS * _FPS):
        f = av.VideoFrame(w, h, 'yuv420p')
        for plane, val in zip(f.planes, (16 + (i * 7) % 200, 128, 128)):
            plane.update(bytes([val]) * plane.buffer_size)
        f.pts, f.time_base = int(i + offset * _FPS), Fraction(1, _FPS)
        for pkt in v.encode(f):
            out.mux(pkt)
    for i in range(_SECONDS * 48000 // 1024):
        f = av.AudioFrame(format='fltp', layout='mono', samples=1024)
        f.planes[0].update(b'\x00' * f.planes[0].buffer_size)
        f.sample_rate, f.time_base = 48000, Fraction(1, 48000)
        f.pts = int(i * 1024 + offset * 48000)
        for pkt in a.encode(f):
            out.mux(pkt)
    for stream in (v, a):
        for pkt in stream.encode():
            out.mux(pkt)
    out.close()
    with open(os.path.join(root, f"{name}.m3u8")) as fh:
        return fh.read()


def _write_ladder(root: str, segment_type: str, single_file=False) -> None:
    """A two-rendition HLS ladder (see _write_variant) plus its master
    playlist; single_file addresses segments by byte range."""
    variants = []
    for idx, (w, h, bitrate) in enumerate(_RUNGS):
        _write_variant(root, f"r{idx}", segment_type, _RUNGS[idx],
                       single_file=single_file)
        variants.append(f"#EXT-X-STREAM-INF:BANDWIDTH={bitrate + 64_000},"
                        f"RESOLUTION={w}x{h}\nr{idx}.m3u8")
    with open(os.path.join(root, 'master.m3u8'), 'w') as fh:
        fh.write("#EXTM3U\n#EXT-X-VERSION:7\n" + "\n".join(variants) + "\n")


# (segment type, offsets of the two encodes, tfdt shift of the second), s.
# FFmpeg starts each fMP4 encode at tfdt 0, so its jump ahead is a shift;
# the TS jump back stays inside the 60 s FFmpeg does not take for a wrap.
_JUMPS = {'ts-ahead': ('mpegts', 0, 100, 0), 'ts-back': ('mpegts', 100, 60, 0),
          'fmp4-ahead': ('fmp4', 0, 0, 100), 'fmp4-back': ('fmp4', 0, 0, 0)}


def _write_joined(root: str, segment_type: str, first: int, second: int,
                  shift: int) -> None:
    """joined.m3u8: two encodes of the low rung joined by
    EXT-X-DISCONTINUITY."""
    # one timescale for both trafs, so one shift fits a segment
    opts = 'video_track_timescale=48000' if segment_type == 'fmp4' else None
    lists = [_write_variant(root, name, segment_type, _RUNGS[1], offset=offset,
                            segment_options=opts)
             for name, offset in (('a', first), ('b', second))]
    if shift:
        for name in os.listdir(root):
            if name.startswith('b_') and name.endswith('.m4s'):
                path = os.path.join(root, name)
                with open(path, 'rb') as fh:
                    data = shift_decode_times(fh.read(), shift * 48000)
                with open(path, 'wb') as fh:
                    fh.write(data)
    with open(os.path.join(root, 'joined.m3u8'), 'w') as fh:
        fh.write(_join(lists))


def _join(lists) -> str:
    """Media playlists one after the other, EXT-X-DISCONTINUITY between."""
    head, body = [], []
    for i, text in enumerate(lists):
        for line in text.splitlines():
            if line == '#EXT-X-ENDLIST':
                continue
            if line.startswith(('#EXTM3U', '#EXT-X-VERSION', '#EXT-X-TARGET',
                                '#EXT-X-MEDIA-SEQ', '#EXT-X-PLAYLIST')):
                if i == 0:
                    head.append(line)
            else:
                body.append(line)
        if i + 1 < len(lists):
            body.append('#EXT-X-DISCONTINUITY')
    return "\n".join(head + body + ['#EXT-X-ENDLIST']) + "\n"


def _write_dash(root: str, timeline: bool) -> None:
    """A static DASH ladder: the two video rungs and AAC audio, 1 s
    segments ($Time$ with SegmentTimeline, else $Number$). IDRs are forced
    at every segment start, and rung 0 gets one more mid-segment, as a
    scene cut would."""
    av = load_av()
    from av.video.frame import PictureType
    opts = {'seg_duration': '1', 'use_template': '1',
            'adaptation_sets': 'id=0,streams=v id=1,streams=a',
            'use_timeline': '1' if timeline else '0'}
    if timeline:
        opts['media_seg_name'] = 'chunk-$RepresentationID$-$Time$.$ext$'
    out = av.open(os.path.join(root, 'm.mpd'), 'w', format='dash', options=opts)
    videos = []
    for w, h, bitrate in _RUNGS:
        v = out.add_stream('libx264', rate=_FPS, options={
            'g': '1000', 'sc_threshold': '0', 'bf': '2', 'forced-idr': '1',
            'preset': 'ultrafast'})
        v.width, v.height, v.pix_fmt, v.bit_rate = w, h, 'yuv420p', bitrate
        videos.append(v)
    a = out.add_stream('aac', rate=48000, layout='mono')
    for i in range(_SECONDS * _FPS):
        for rung, v in enumerate(videos):
            f = av.VideoFrame(v.width, v.height, 'yuv420p')
            for plane in f.planes:
                plane.update(bytes([16 + (i * 7) % 200]) * plane.buffer_size)
            f.pts, f.time_base = i, Fraction(1, _FPS)
            if i % _FPS == 0 or (rung == 0 and i == _FPS + _FPS // 2):
                f.pict_type = PictureType.I
            for pkt in v.encode(f):
                out.mux(pkt)
    for i in range(_SECONDS * 48000 // 1024):
        f = av.AudioFrame(format='fltp', layout='mono', samples=1024)
        f.planes[0].update(b'\x00' * f.planes[0].buffer_size)
        f.sample_rate, f.pts, f.time_base = 48000, i * 1024, Fraction(1, 48000)
        for pkt in a.encode(f):
            out.mux(pkt)
    for stream in (*videos, a):
        for pkt in stream.encode():
            out.mux(pkt)
    out.close()
    # FFmpeg names the first audio segment by its encoder-delay time (a
    # negative $Time$) while its MPD timeline starts at 0.
    for name in os.listdir(root):
        if '--' in name:
            os.rename(os.path.join(root, name),
                      os.path.join(root, name.split('--')[0] + '-0.m4s'))


@pytest.fixture(scope='module')
def jumps(tmp_path_factory):
    pytest.importorskip('av')
    out = {}
    for case, args in _JUMPS.items():
        out[case] = tmp_path_factory.mktemp(case)
        _write_joined(str(out[case]), *args)
    return out


@pytest.fixture(scope='module')
def ladders(tmp_path_factory):
    pytest.importorskip('av')
    out = {}
    for segment_type in ('fmp4', 'mpegts'):
        root = tmp_path_factory.mktemp(segment_type)
        _write_ladder(str(root), segment_type)
        out[segment_type] = root
    root = tmp_path_factory.mktemp('fmp4-single')
    _write_ladder(str(root), 'fmp4', single_file=True)
    out['fmp4-single'] = root
    for name, timeline in (('dash-number', False), ('dash-timeline', True)):
        root = tmp_path_factory.mktemp(name)
        _write_dash(str(root), timeline)
        out[name] = root
    return out


class _Origin:
    """Static HTTP(S) origin over a ladder; logs request paths and Range
    headers, and answers Range requests unless honor_range is False.
    `pages` maps paths to functions making their body at each request."""

    def __init__(self, root, tls=False, honor_range=True, entry='master.m3u8',
                 pages=None):
        hits = self.hits = []
        ranges = self.ranges = []
        pages = pages or {}

        class Handler(http.server.SimpleHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                if self.path in pages:
                    body = pages[self.path]()
                    self.send_response(200)
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                spec = self.headers.get('Range')
                if spec:
                    ranges.append(spec)
                if not (spec and honor_range):
                    return super().do_GET()
                with open(self.translate_path(self.path), 'rb') as f:
                    data = f.read()
                first, _, last = spec.split('=', 1)[1].partition('-')
                first, last = int(first), int(last) if last else len(data) - 1
                body = data[first:last + 1]
                self.send_response(206)
                self.send_header('Content-Range',
                                 f"bytes {first}-{last}/{len(data)}")
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self._srv = http.server.ThreadingHTTPServer(
            ('127.0.0.1', 0), functools.partial(Handler, directory=str(root)))
        scheme = 'http'
        if tls:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(CERT, KEY)
            self._srv.socket = ctx.wrap_socket(self._srv.socket,
                                               server_side=True)
            scheme = 'https'
        threading.Thread(target=self._srv.serve_forever, daemon=True).start()
        port = self._srv.server_address[1]
        self.url = f"{scheme}://127.0.0.1:{port}/{entry}"

    def close(self):
        self._srv.shutdown()
        self._srv.server_close()


@pytest.fixture(params=['fmp4', 'mpegts'])
def origin(request, ladders):
    o = _Origin(ladders[request.param])
    yield o
    o.close()


@pytest.fixture(params=['dash-number', 'dash-timeline'])
def dash_origin(request, ladders):
    o = _Origin(ladders[request.param], entry='m.mpd')
    o.root = ladders[request.param]
    yield o
    o.close()


async def _open(url, rendition, **kwargs):
    return await asyncio.get_running_loop().run_in_executor(
        None, functools.partial(Ingest, url, rendition, **kwargs))


async def _drain(ingest):
    chunks = {}
    async for c in ingest.chunks():
        chunks.setdefault(c.track, []).append(c)
    return chunks


def _source_pts(url, ingest, field='pts'):
    """Source pts (or `field`, seconds) per ingested track in decode
    order, video from its first key frame."""
    av = load_av()
    names = {t.stream.index: t.name for t in ingest.tracks}
    out = {n: [] for n in names.values()}
    with av.open(url) as c:
        for pkt in c.demux(*[c.streams[i] for i in names]):
            name = names[pkt.stream.index]
            if pkt.dts is None or (name != 'audio' and not out[name]
                                   and not pkt.is_keyframe):
                continue
            out[name].append(getattr(pkt, field) * Fraction(pkt.time_base))
    return out


@contextlib.contextmanager
def _logged(caplog, logger, level=logging.INFO):
    """caplog for an aiomoqt logger, which does not propagate."""
    caplog.set_level(level, logger=logger.name)
    logger.addHandler(caplog.handler)
    try:
        yield
    finally:
        logger.removeHandler(caplog.handler)


def _decoded(init, chunks):
    with load_av().open(io.BytesIO(init + b''.join(c.payload for c in chunks))) as c:
        return sum(1 for _ in c.decode(c.streams[0]))


# -- ingest -------------------------------------------------------------

async def test_best_fetches_only_the_top_rendition(origin):
    ingest = await _open(origin.url, 'best')
    origin.hits.clear()
    chunks = await _drain(ingest)
    video, audio = ingest.tracks
    assert (video.name, audio.name) == ('video', 'audio')
    assert (video.width, video.height) == _RUNGS[0][:2]
    assert video.codec.startswith('avc1.') and audio.codec == 'mp4a.40.2'
    assert {h.lstrip('/').split('_')[0] for h in origin.hits} == {'r0'}
    assert len(chunks['video']) == _SECONDS * _FPS


async def test_all_keeps_groups_time_aligned_across_renditions(origin):
    ingest = await _open(origin.url, 'all')
    chunks = await _drain(ingest)
    assert [t.name for t in ingest.tracks] == ['video-180p', 'video-90p', 'audio']
    starts = [[(c.group_id, c.time_us) for c in chunks[n] if c.key]
              for n in ('video-180p', 'video-90p')]
    assert starts[0] == starts[1]
    assert [g for g, _ in starts[0]] == list(range(_SECONDS))
    audio = chunks['audio']  # one group per segment too
    assert [c.group_id for c in audio if c.key] == list(range(_SECONDS))
    assert len(audio) > _SECONDS


async def test_chunks_carry_the_source_timeline(origin):
    """init + chunks demux to exactly the source pts on every track: the
    same timeline for audio and video, B-frame offsets intact."""
    av = load_av()
    ingest = await _open(origin.url, 'best')
    expected = _source_pts(origin.url, ingest)
    chunks = await _drain(ingest)
    for track in ingest.tracks:
        assert b'edts' not in track.init
        data = track.init + b''.join(c.payload for c in chunks[track.name])
        with av.open(io.BytesIO(data)) as c:
            s = c.streams[0]
            pts = [p.pts * Fraction(p.time_base) for p in c.demux(s)
                   if p.dts is not None]
        with av.open(io.BytesIO(data)) as c:
            decoded = sum(1 for _ in c.decode(c.streams[0]))
        assert pts == expected[track.name], track.name
        assert decoded >= len(pts) - 2, track.name  # decoder may hold priming


@requires_certs
async def test_https_input_verifies_the_origin(ladders):
    origin = _Origin(ladders['fmp4'], tls=True)
    try:
        with pytest.raises(Exception, match='CERTIFICATE_VERIFY_FAILED'):
            await _open(origin.url, 'best')
        ctx = ssl.create_default_context(cafile=CERT)
        ctx.check_hostname = False  # CI's cert names no IP address
        ingest = await _open(origin.url, 'best', ssl_context=ctx)
        chunks = await _drain(ingest)
    finally:
        origin.close()
    assert len(chunks['video']) == _SECONDS * _FPS and chunks['audio']


@pytest.mark.parametrize('honor_range', [True, False],
                         ids=['206', 'ignores-range'])
async def test_byte_range_segments(ladders, honor_range):
    av = load_av()
    origin = _Origin(ladders['fmp4-single'], honor_range=honor_range)
    try:
        ingest = await _open(origin.url, 'best')
        expected = _source_pts(str(ladders['fmp4-single'] / 'master.m3u8'),
                               ingest)
        chunks = await _drain(ingest)
    finally:
        origin.close()
    assert origin.ranges
    video = ingest.tracks[0]
    data = video.init + b''.join(c.payload for c in chunks['video'])
    with av.open(io.BytesIO(data)) as c:
        pts = [p.pts * Fraction(p.time_base) for p in c.demux(c.streams[0])
               if p.dts is not None]
    assert pts == expected['video']


@pytest.mark.parametrize('case', list(_JUMPS))
async def test_hls_discontinuity_keeps_one_timeline(jumps, case, caplog):
    """Two encodes joined by EXT-X-DISCONTINUITY, the second's timestamps
    ahead or behind: each track's decode times run on across the join
    about a frame apart, the second encode keeps its own audio/video
    offset, and video opens a group at its first key frame."""
    root = jumps[case]
    origin = _Origin(root, entry='joined.m3u8')
    try:
        with _logged(caplog, ingest_module.logger):
            ingest = await _open(origin.url, 'best')
            chunks = await _drain(ingest)
    finally:
        origin.close()
    source = _source_pts(str(root / 'joined.m3u8'), ingest, 'dts')
    assert [t.name for t in ingest.tracks] == ['video', 'audio']
    assert len(chunks['video']) == 2 * _SECONDS * _FPS
    us = Fraction(1, 1_000_000)
    join = {}
    for name, src in source.items():
        got = [Fraction(c.time_us, 1_000_000) for c in chunks[name]]
        assert len(got) == len(src) > 0, name
        cuts = [i for i in range(1, len(src))
                if not 0 < src[i] - src[i - 1] <= 1]
        assert len(cuts) == 1, name  # the fixture's jump
        k = join[name] = cuts[0]
        assert all(b > a for a, b in zip(got, got[1:])), name
        frame = src[1] - src[0]
        assert 0 < got[k] - got[k - 1] <= frame * 3 / 2, name
        for lo, hi in ((0, k), (k, len(got))):
            assert all(abs((got[i] - got[lo]) - (src[i] - src[lo])) <= 2 * us
                       for i in range(lo, hi)), name
    v, a = join['video'], join['audio']
    offset = chunks['audio'][a].time_us - chunks['video'][v].time_us
    assert abs(offset * us - (source['audio'][a] - source['video'][v])) <= 2 * us
    video = chunks['video']
    assert video[v].key and video[v].group_id == video[v - 1].group_id + 1
    assert len([r for r in caplog.records if 're-based' in r.getMessage()]) == 1
    assert _decoded(ingest.tracks[0].init, video) >= len(video) - 2


async def test_hls_discontinuity_mark_rebases_a_small_jump(tmp_path, caplog):
    """A jump ahead of 0.5 s at EXT-X-DISCONTINUITY, too small for the
    timestamp check: the playlist's mark re-bases it, once for both
    tracks, and decode times run on a frame apart."""
    _write_joined(str(tmp_path), 'mpegts', 0, Fraction(9, 2), 0)
    origin = _Origin(tmp_path, entry='joined.m3u8')
    try:
        with _logged(caplog, ingest_module.logger):
            ingest = await _open(origin.url, 'best')
            chunks = await _drain(ingest)
    finally:
        origin.close()
    assert len([r for r in caplog.records if 're-based' in r.getMessage()]) == 1
    for name, got in chunks.items():
        t = [c.time_us for c in got]
        steps = [b - a for a, b in zip(t, t[1:])]
        assert len(got) > _SECONDS and min(steps) > 0, name
        assert max(steps) <= steps[0] * 3 / 2, name
    video = chunks['video']
    assert len(video) == 2 * _SECONDS * _FPS
    assert [c.group_id for c in video if c.key] == list(range(2 * _SECONDS))


async def test_hls_ts_audio_packed_per_pes_keeps_every_frame(tmp_path):
    """TS audio packed several frames per PES, as the ffmpeg CLI muxes it
    (-muxdelay 0.7): every AAC frame is one chunk, the first PES's
    included, a frame apart from the first chunk on, as FFmpeg reads it."""
    _write_variant(str(tmp_path), 'v', 'mpegts', _RUNGS[1],
                   mux_options={'max_delay': '700000'})
    origin = _Origin(tmp_path, entry='v.m3u8')
    try:
        ingest = await _open(origin.url, 'best')
        chunks = await _drain(ingest)
    finally:
        origin.close()
    expected = _source_pts(str(tmp_path / 'v.m3u8'), ingest)['audio']
    audio = chunks['audio']
    assert len(audio) == len(expected) > _SECONDS * 40
    frame = Fraction(1024, 48000)
    steps = [Fraction(b.time_us - a.time_us, 1_000_000) for a, b in zip(audio, audio[1:])]
    assert all(abs(s - frame) <= Fraction(1, 10_000) for s in steps)


async def test_hls_init_change_to_another_config_ends_the_feed(ladders, caplog):
    """A playlist that moves on to another rendition's init section (other
    codec config) ends the feed there with a WARNING, cleanly."""
    root = ladders['fmp4']
    mixed = _join([(root / f"r{i}.m3u8").read_text() for i in (0, 1)])
    origin = _Origin(root, entry='mixed.m3u8',
                     pages={'/mixed.m3u8': lambda: mixed.encode()})
    try:
        with _logged(caplog, hls_module.logger, logging.WARNING):
            ingest = await _open(origin.url, 'best')
            chunks = await _drain(ingest)
    finally:
        origin.close()
    assert [r.getMessage() for r in caplog.records] == [
        f"HLS: init segment changed at sequence {_SECONDS} of {origin.url}; ending"]
    assert len(chunks['video']) == _SECONDS * _FPS and chunks['audio']
    assert not any(h.startswith('/r1_') for h in origin.hits[:-1])


@pytest.mark.parametrize('segment_type', ['fmp4', 'mpegts'])
async def test_hls_groups_follow_the_media_sequence(ladders, segment_type):
    """Groups are numbered by media sequence (100 on), alike on both
    renditions and on an audio rendition read from its own playlist."""
    root = ladders[segment_type]
    lists = {}
    for i in (0, 1):
        text = (root / f"r{i}.m3u8").read_text()
        assert '#EXT-X-MEDIA-SEQUENCE:0' in text
        lists[f"/r{i}.m3u8"] = text.replace('#EXT-X-MEDIA-SEQUENCE:0',
                                            '#EXT-X-MEDIA-SEQUENCE:100').encode()
    master = (root / 'master.m3u8').read_text().replace(
        '#EXT-X-VERSION:7', '#EXT-X-VERSION:7\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",'
        'NAME="main",DEFAULT=YES,URI="r1.m3u8"').replace(
        'RESOLUTION=', 'AUDIO="a",RESOLUTION=')
    pages = {path: (lambda b=body: b) for path, body in lists.items()}
    pages['/master.m3u8'] = master.encode
    origin = _Origin(root, pages=pages)
    try:
        ingest = await _open(origin.url, 'all')
        chunks = await _drain(ingest)
    finally:
        origin.close()
    assert [t.name for t in ingest.tracks] == ['video-180p', 'video-90p', 'audio']
    groups = list(range(100, 100 + _SECONDS))
    starts = [[(c.group_id, c.time_us) for c in chunks[n] if c.key]
              for n in ('video-180p', 'video-90p')]
    assert starts[0] == starts[1] and [g for g, _ in starts[0]] == groups
    assert [c.group_id for c in chunks['audio'] if c.key] == groups
    # r1's segments are read twice: once for its video, once for the audio
    assert len([h for h in origin.hits if h.startswith('/r1_0')]) == 2 * _SECONDS


async def test_hls_audio_only_master(ladders):
    """A master whose one variant is audio only (CODECS) publishes its
    audio alone, grouped by segment."""
    root = ladders['mpegts']
    master = b'#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=64000,CODECS="mp4a.40.2"\nr1.m3u8\n'
    origin = _Origin(root, entry='audio.m3u8', pages={'/audio.m3u8': lambda: master})
    try:
        ingest = await _open(origin.url, 'best')
        chunks = await _drain(ingest)
    finally:
        origin.close()
    assert [t.name for t in ingest.tracks] == ['audio'] and list(chunks) == ['audio']
    assert [c.group_id for c in chunks['audio'] if c.key] == list(range(_SECONDS))


class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, dt):
        self.t += dt


async def test_live_hls_follows_a_sliding_window(ladders, monkeypatch):
    """A live origin over the ladder on an injected clock: a 1 s segment
    published each second, two listed at a time. Every segment is read
    once, in order, on both renditions, groups numbered by media sequence;
    ENDLIST ends the ingest."""
    root = ladders['mpegts']
    clock = _Clock()
    monkeypatch.setattr(hls_module, 'Presentation', functools.partial(
        hls_module.Presentation, clock=clock, sleep=clock.sleep))

    def live(name):
        lines = (root / name).read_text().splitlines()
        target = next(x for x in lines if x.startswith('#EXT-X-TARGETDURATION'))
        segs = [lines[i:i + 2] for i, x in enumerate(lines) if x.startswith('#EXTINF')]
        assert len(segs) == _SECONDS and target.endswith(':1')

        def page():
            n = min(int(clock.t) + 2, _SECONDS)
            first = n - 2
            out = ['#EXTM3U', target, f'#EXT-X-MEDIA-SEQUENCE:{first}']
            out += [x for seg in segs[first:n] for x in seg]
            if clock.t >= _SECONDS - 1:
                out.append('#EXT-X-ENDLIST')
            return '\n'.join(out).encode()
        return page

    origin = _Origin(root, pages={f'/r{i}.m3u8': live(f'r{i}.m3u8') for i in (0, 1)})
    try:
        ingest = await _open(origin.url, 'all')
        chunks = await _drain(ingest)
    finally:
        origin.close()
    assert clock.t == _SECONDS - 1
    for i, name in enumerate(('video-180p', 'video-90p')):
        got = chunks[name]
        assert len(got) == _SECONDS * _FPS, name
        assert [c.group_id for c in got if c.key] == list(range(_SECONDS)), name
        t = [c.time_us for c in got]
        assert all(b > a for a, b in zip(t, t[1:])), name
        assert [h for h in origin.hits if h.startswith(f'/r{i}_')] == [
            f'/r{i}_{k:03d}.ts' for k in range(_SECONDS)]
    assert [c.group_id for c in chunks['audio'] if c.key] == list(range(_SECONDS))


async def test_remote_hls_cannot_name_local_files(ladders, tmp_path):
    """A remote master playlist naming a playable local media playlist is
    refused instead of read and published."""
    root = ladders['mpegts']
    (tmp_path / 'master.m3u8').write_text(
        f"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nfile://{root}/r0.m3u8\n")
    origin = _Origin(tmp_path)
    try:
        with pytest.raises(Exception, match='unsupported URL in a remote manifest'):
            await _open(origin.url, 'best')
    finally:
        origin.close()
    assert origin.hits == ['/master.m3u8']


async def test_dash_groups_follow_source_segments(dash_origin):
    """Equally numbered groups start together on every rendition, the
    mid-segment IDR of rung 0 included; audio is one group per segment."""
    ingest = await _open(dash_origin.url, 'all')
    chunks = await _drain(ingest)
    assert [t.name for t in ingest.tracks] == ['video-180p', 'video-90p', 'audio']
    assert [t.codec.split('.')[0] for t in ingest.tracks] == ['avc1', 'avc1', 'mp4a']
    starts = [[(c.group_id, c.time_us) for c in chunks[n] if c.key]
              for n in ('video-180p', 'video-90p')]
    assert starts[0] == starts[1]
    assert [g for g, _ in starts[0]] == list(range(1, _SECONDS + 1))
    assert len(chunks['video-180p']) == len(chunks['video-90p']) == _SECONDS * _FPS
    rung0 = ingest.tracks[0]
    data = rung0.init + b''.join(c.payload for c in chunks[rung0.name])
    with load_av().open(io.BytesIO(data)) as c:
        keys = sum(p.is_keyframe for p in c.demux(c.streams[0]) if p.dts is not None)
    assert keys == _SECONDS + 1  # the extra IDR is there, but opens no group
    audio_groups = [c.group_id for c in chunks['audio'] if c.key]
    assert audio_groups == list(range(1, len(audio_groups) + 1))
    assert len(audio_groups) <= _SECONDS + 1 < len(chunks['audio'])


async def test_remote_mpd_cannot_name_local_files(ladders, tmp_path):
    """A remote MPD whose BaseURL points at a playable local ladder is
    refused instead of read and published."""
    root = ladders['dash-number']
    mpd = (root / 'm.mpd').read_text()
    head, sep, rest = mpd.partition('<Period')
    (tmp_path / 'm.mpd').write_text(
        f"{head}<BaseURL>file://{root}/</BaseURL>{sep}{rest}")
    origin = _Origin(tmp_path, entry='m.mpd')
    try:
        with pytest.raises(Exception, match='unsupported URL in a remote manifest'):
            await _open(origin.url, 'best')
    finally:
        origin.close()
    assert origin.hits == ['/m.mpd']


async def test_dash_chunks_carry_the_source_timeline(dash_origin):
    av = load_av()
    from aiomoqt.media.dash import parse_mpd
    ingest = await _open(dash_origin.url, 'best')
    chunks = await _drain(ingest)
    mpd = parse_mpd((dash_origin.root / 'm.mpd').read_bytes(), dash_origin.url)
    for track, rep_id in zip(ingest.tracks, ('0', '2')):
        rep = next(r for r in mpd.representations if r.id == rep_id)
        names = [rep.init_url] + [rep.locate(s).url for s in rep.segments()]
        source = b''.join((dash_origin.root / n.rsplit('/', 1)[-1]).read_bytes()
                          for n in names)
        with av.open(io.BytesIO(source), format='mov',
                     options={'ignore_editlist': '1'}) as c:
            expected = [p.pts * Fraction(p.time_base) for p in c.demux(c.streams[0])
                        if p.dts is not None]
        data = track.init + b''.join(c.payload for c in chunks[track.name])
        with av.open(io.BytesIO(data)) as c:
            pts = [p.pts * Fraction(p.time_base) for p in c.demux(c.streams[0])
                   if p.dts is not None]
        assert pts == expected, track.name


def _write_two_periods(ladder, root) -> None:
    """two.mpd over the dash-number ladder: Period 1 as encoded, Period 2
    the same encode again with its tfdt 10 s on, presentationTimeOffset
    10 s, startNumber 3 and init segments of its own."""
    for path in ladder.iterdir():
        data = path.read_bytes()
        (root / path.name).write_bytes(data)
        if path.name.startswith('init-'):
            (root / f"p2-{path.name}").write_bytes(data)
        elif path.name.startswith('chunk-'):
            stem, number = path.stem.rsplit('-', 1)
            ts = init_timescale((ladder / f"init-{stem[6:]}.m4s").read_bytes())
            buf = bytearray(data)
            set_chunk_timing(buf, chunk_decode_time(buf) + 10 * ts)
            (root / f"p2-{stem}-{int(number) + 2:05d}.m4s").write_bytes(buf)
    mpd = (ladder / 'm.mpd').read_text().replace(
        'mediaPresentationDuration="PT4.0S"', 'mediaPresentationDuration="PT8.0S"')
    start = mpd.index('<Period')
    end = mpd.index('</Period>') + len('</Period>')
    period = mpd[start:end]
    first = period.replace('start="PT0.0S"', 'start="PT0.0S" duration="PT4.0S"')
    second = (period.replace('<Period id="0" start="PT0.0S"',
                             '<Period id="1" start="PT4.0S"')
              .replace('initialization="init-', 'initialization="p2-init-')
              .replace('media="chunk-', 'media="p2-chunk-')
              .replace('startNumber="1"',
                       'startNumber="3" presentationTimeOffset="10000000"'))
    assert first != period and 'p2-chunk-' in second and 'PT8.0S' in mpd
    (root / 'two.mpd').write_text(mpd[:start] + first + second + mpd[end:])


async def test_dash_periods_play_on_one_timeline(ladders, tmp_path, caplog):
    """A second Period of the same encode, other media times and numbers:
    every track runs on across it about a frame apart, with its audio/video
    offset, and groups keep counting from its first segment."""
    _write_two_periods(ladders['dash-number'], tmp_path)
    origin = _Origin(tmp_path, entry='two.mpd')
    try:
        with _logged(caplog, dash_module.logger, logging.WARNING):
            ingest = await _open(origin.url, 'all')
            chunks = await _drain(ingest)
    finally:
        origin.close()
    assert not caplog.records
    assert [t.name for t in ingest.tracks] == ['video-180p', 'video-90p', 'audio']
    assert {h for h in origin.hits if 'init' in h} == {
        f"/{p}init-stream{r}.m4s" for p in ('', 'p2-') for r in range(3)}
    for name, got in chunks.items():
        k = len(got) // 2
        assert got and len(got) == 2 * k, name  # both Periods in full
        t = [c.time_us for c in got]
        assert all(b > a for a, b in zip(t, t[1:])), name
        assert 0 < t[k] - t[k - 1] <= (t[1] - t[0]) * 3 / 2, name
        assert all(abs((t[k + i] - t[k]) - (t[i] - t[0])) <= 1
                   for i in range(k)), name
        assert got[k].key and got[k].group_id == _SECONDS + 1, name
    video, audio = chunks['video-180p'], chunks['audio']
    k_v, k_a = len(video) // 2, len(audio) // 2
    assert (audio[k_a].time_us - video[k_v].time_us
            == audio[0].time_us - video[0].time_us)
    starts = [[(c.group_id, c.time_us) for c in chunks[n] if c.key]
              for n in ('video-180p', 'video-90p')]
    assert starts[0] == starts[1]
    assert [g for g, _ in starts[0]] == list(range(1, 2 * _SECONDS + 1))
    assert _decoded(ingest.tracks[0].init, video) >= len(video) - 2


async def test_ingest_catalog_alternate_group(origin):
    args = SimpleNamespace(target_latency=None)
    for rendition, alt in (('best', None), ('all', 1)):
        ingest = await _open(origin.url, rendition)
        cat = pub_media._build_ingest_catalog(args, ingest)
        ingest.close()
        assert cat.validate() == []
        for t in ingest.tracks:
            entry = cat.find(t.name)
            assert entry.packaging == 'cmaf' and entry.codec == t.codec
            assert cat.resolve_init(entry) == t.init
            assert entry.altGroup == (alt if t.kind == 'video' else None)


# -- end to end ---------------------------------------------------------

@requires_certs
@pytest.mark.parametrize('use_quic', [True, False], ids=['quic', 'wt'])
@pytest.mark.parametrize('source, entry, packaging', [
    ('fmp4', 'master.m3u8', 'cmaf'), ('dash-number', 'm.mpd', 'cmaf'),
    ('fmp4', 'master.m3u8', 'locmaf'),
], ids=['hls', 'dash', 'hls-locmaf'])
async def test_pub_media_input_through_a_relay(ladders, monkeypatch, source,
                                               entry, packaging, use_quic):
    """Catalog, two renditions and audio on one session each way."""
    av = load_av()
    ns = 'ingest/e2e'
    port = (_BASE_PORT + 1 + (source != 'fmp4') + 2 * (packaging == 'locmaf')
            + (0 if use_quic else 10))
    published = []

    class _Recording(pub_media.LocmafTrackPublisher):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            published.append(self)
    monkeypatch.setattr(pub_media, 'LocmafTrackPublisher', _Recording)
    origin = _Origin(ladders[source], entry=entry)
    relay._announced.clear()
    relay._tracks.clear()
    handle = await relay._build_server('localhost', port, CERT, KEY,
                                       use_quic=use_quic, draft=18).serve()
    scheme = 'moqt' if use_quic else 'https'
    args = _parse(monkeypatch, '-N', ns, '--input', origin.url,
                  '--rendition', 'all', '--packaging', packaging,
                  '--pub-ns', '-k', '-t', str(_SECONDS),
                  '--stats', '0', '--catalog-interval', '0.5',
                  url=f'{scheme}://localhost:{port}/')
    got = {}
    pub = asyncio.create_task(pub_media.run(args))
    try:
        for _ in range(200):
            if relay._announced or pub.done():
                break
            await asyncio.sleep(0.05)
        assert relay._announced, "publisher never announced"
        client = MOQTClient('localhost', port, path='/', use_quic=use_quic,
                            verify_tls=False, supported_drafts=18)
        async with client.connect() as session:
            await session.client_session_init()
            sub = MediaSubscriber(
                session, ns,
                on_frame=lambda name, f, gid, oid:
                    got.setdefault(name, []).append((gid, oid, f.payload)))
            catalog = await sub.start()
            await asyncio.wait_for(pub, 30)
    finally:
        if not pub.done():
            pub.cancel()
        handle.close()
        origin.close()
        relay._announced.clear()
        relay._tracks.clear()
    videos = [t for t in catalog.tracks if t.role == 'video']
    assert [t.altGroup for t in videos] == [1, 1]
    assert {t.packaging for t in catalog.tracks} == {packaging}
    assert all(t.objects_rejected == 0 for t in sub.tracks.values())
    assert len(published) == (3 if packaging == 'locmaf' else 0)
    assert all(t.raw_fallbacks == 0 for t in published)
    groups = {}
    for t in videos:
        objs = got.get(t.name, [])
        groups[t.name] = {g for g, o, _ in objs if o == 0}
        assert groups[t.name], f"no complete group on {t.name}"
        first = min(groups[t.name])
        data = catalog.resolve_init(t) + b''.join(
            p for g, _, p in sorted(objs) if g >= first)
        with av.open(io.BytesIO(data)) as c:
            assert sum(1 for _ in c.decode(c.streams[0])) > 0
    assert set.intersection(*groups.values())
    assert got.get('audio')
