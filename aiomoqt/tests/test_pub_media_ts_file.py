"""pub_media --ts on a regular file: sent at the pace of its PCR, and
with --loop repeated with PCR, PTS, DTS and continuity counters running
on; the reader alone, the flags' checks, and --msfts and demuxed tracks
through the interop relay over raw QUIC and WebTransport."""
import os
import time

import pytest

from aiomoqt.media.msfts import TsPackager
from aiomoqt.media.tspacer import (
    PacedTsFile, _has_dts, _pes_header, _shift_pcr, _stamp, pcr_of,
)
from aiomoqt.tests._certs import requires_certs
from aiomoqt.tests.test_interop_ts import fixture
from aiomoqt.tests.test_msfts_tools import _past_catalog_psi
from aiomoqt.tests.test_msfts_tools import _through_relay as _msfts_relay
from aiomoqt.tests.test_pub_media_mtt import _analyze, _encode, _pub_args
from aiomoqt.tools import pub_media

_PORT = 32300
P = 188


def _file(tmp_path, data: bytes, name='clip.ts') -> str:
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


def _read(fh, size=None) -> bytes:
    """`fh` to its end, or its first `size` bytes."""
    out = bytearray()
    while size is None or len(out) < size:
        chunk = fh.read1(65536)
        if not chunk:
            break
        out += chunk
    return bytes(out if size is None else out[:size])


def _scan(data: bytes):
    """(continuity errors, PCRs of `data` in ticks, {PID: decode times})."""
    cc, errors, pcrs, stamps = {}, 0, [], {}
    for pos in range(0, len(data), P):
        pid = ((data[pos + 1] & 0x1F) << 8) | data[pos + 2]
        if pid == 0x1FFF:
            continue
        head = data[pos + 3]
        if head & 0x10:
            if pid in cc and (cc[pid] + 1) & 15 != head & 15:
                errors += 1
            cc[pid] = head & 15
        pcr = pcr_of(data, pos)
        if pcr is not None:
            pcrs.append(pcr)
        off = _pes_header(data, pos)
        if off is not None:
            stamps.setdefault(pid, []).append(_stamp(
                data, off + 14 if _has_dts(data, pos, off) else off + 9))
    return errors, pcrs, stamps


def _pcr_steps(data: bytes) -> int:
    packager = TsPackager()
    packager.feed(data, 0)
    return packager.pcr_steps


@pytest.fixture(scope='module')
def h264_aac_ts(tmp_path_factory):
    return _encode(tmp_path_factory.mktemp('tsf') / 'clip.ts', 'mpegts',
                   acodec='aac', seconds=3)


# -- the reader -------------------------------------------------------------

def test_a_file_is_released_on_its_pcr_clock(tmp_path):
    data = fixture(0.8)
    fh = PacedTsFile(_file(tmp_path, data))
    t0 = time.monotonic()
    at, out = [], bytearray()
    while chunk := fh.read1(65536):
        at.append((time.monotonic() - t0, len(out)))
        out += chunk
    assert bytes(out) == data
    assert 0.7 < at[-1][0] < 2.5
    # Halfway through the bytes is halfway through the clock.
    half = next(t for t, n in at if n >= len(data) // 2)
    assert 0.3 < half < 1.5
    assert fh.passes == 1 and not fh.unpaced


def test_without_pace_nothing_waits(tmp_path):
    data = fixture(3.0)
    t0 = time.monotonic()
    assert _read(PacedTsFile(_file(tmp_path, data), pace=False)) == data
    assert time.monotonic() - t0 < 1.0


def test_a_clock_step_costs_no_time(tmp_path):
    data = fixture(0.8, step_at=0.4, step=-1000.0)
    t0 = time.monotonic()
    assert _read(PacedTsFile(_file(tmp_path, data))) == data
    assert 0.7 < time.monotonic() - t0 < 2.5


def test_a_file_with_no_pcr_is_read_at_once(tmp_path, caplog):
    null = bytes([0x47, 0x00, 0x20, 0x10]) + b'\xff' * 184
    data = null * 2000
    fh = PacedTsFile(_file(tmp_path, data))
    t0 = time.monotonic()
    assert _read(fh) == data
    assert time.monotonic() - t0 < 1.0
    assert fh.unpaced == len(data)
    assert caplog.text.count('no PCR, not paced') == 1


def test_close_ends_a_waiting_read(tmp_path):
    import threading
    fh = PacedTsFile(_file(tmp_path, fixture(30.0)))
    fh.read1(65536)
    threading.Timer(0.2, fh.close).start()
    t0 = time.monotonic()
    while fh.read1(65536):
        pass
    assert time.monotonic() - t0 < 2.0


@pytest.mark.parametrize('data', [
    b'', b'not a transport stream' * 40,
    fixture(0.1)[:P] + b'\x00' + fixture(0.1)[P:]],
    ids=['empty', 'text', 'm2ts-like'])
def test_not_188_byte_packets_is_refused(tmp_path, data):
    with pytest.raises(ValueError, match='188-byte'):
        PacedTsFile(_file(tmp_path, data))


def test_a_partial_last_packet_is_left_out(tmp_path):
    data = fixture(0.2)
    fh = PacedTsFile(_file(tmp_path, data + b'\x47\x00'), pace=False)
    assert _read(fh) == data


def test_a_loop_runs_the_pcr_and_counters_on(tmp_path):
    """No PES timing to go by: a pass is as long as its PCR clock."""
    data = fixture(1.0)
    out = _read(PacedTsFile(_file(tmp_path, data), pace=False, loop=True),
                3 * len(data) + 40 * P)
    assert out[:len(data)] == data
    assert out[len(data):2 * len(data)] != data
    errors, pcrs, _ = _scan(out)
    assert errors == 0
    assert {b - a for a, b in zip(pcrs, pcrs[1:])} == {27_000_000 // 50}
    assert _pcr_steps(out) == 0
    assert _pcr_steps(data * 3) == 2


def test_a_loop_keeps_the_video_cadence(tmp_path, h264_aac_ts):
    data = open(h264_aac_ts, 'rb').read()
    _, _, src = _scan(data)
    video = next(pid for pid, v in src.items() if len(v) == 90)
    out = _read(PacedTsFile(h264_aac_ts, pace=False, loop=True),
                3 * len(data))
    assert out[:len(data)] == data
    errors, pcrs, stamps = _scan(out)
    assert errors == 0
    assert len(stamps[video]) == 270
    assert {b - a for a, b in zip(stamps[video], stamps[video][1:])} == {3000}
    gaps = [(b - a) / 27e6 for a, b in zip(pcrs, pcrs[1:])]
    assert 0 < min(gaps) and max(gaps) < 0.2
    assert _pcr_steps(out) == 0


def test_a_loop_passes_the_stamp_wrap(tmp_path):
    """The PCR base passes 2^33 half way through the first pass."""
    data = bytearray(fixture(1.0))
    by = (1 << 33) - 600 * 90_000 - 45_000
    for pos in range(0, len(data), P):
        if pcr_of(data, pos) is not None:
            _shift_pcr(data, pos + 6, by)
    data = bytes(data)
    out = _read(PacedTsFile(_file(tmp_path, data), pace=False, loop=True),
                3 * len(data))
    assert out[:len(data)] == data
    errors, pcrs, _ = _scan(out)
    assert errors == 0
    wrap = (1 << 33) * 300
    assert {(b - a) % wrap for a, b in zip(pcrs, pcrs[1:])} == {
        27_000_000 // 50}
    assert sum(b < a for a, b in zip(pcrs, pcrs[1:])) == 1


# -- flags ------------------------------------------------------------------

def test_a_regular_file_is_paced_and_other_inputs_are_not(monkeypatch,
                                                          tmp_path):
    ts = _file(tmp_path, fixture(0.2))
    fifo = str(tmp_path / 'live.ts')
    os.mkfifo(fifo)
    assert pub_media._ts_file(ts)
    for spec in ('-', fifo, 'udp://@:5000', 'srt://127.0.0.1:9000',
                 str(tmp_path / 'missing.ts')):
        assert not pub_media._ts_file(spec)
    args = _pub_args(monkeypatch, '--ts', ts)
    fh = pub_media._ts_input(args.ts, args)
    assert isinstance(fh, PacedTsFile) and fh._pace and not fh._loop
    args = _pub_args(monkeypatch, '--ts', ts, '--no-pace')
    assert not isinstance(pub_media._ts_input(args.ts, args), PacedTsFile)
    args = _pub_args(monkeypatch, '--ts', ts, '--no-pace', '--loop')
    fh = pub_media._ts_input(args.ts, args)
    assert isinstance(fh, PacedTsFile) and not fh._pace and fh._loop


@pytest.mark.parametrize('spec', ['-', 'udp://@:5000',
                                  'srt://127.0.0.1:9000', 'missing.ts'])
def test_loop_needs_a_regular_file(monkeypatch, capsys, spec):
    with pytest.raises(SystemExit):
        _pub_args(monkeypatch, '--ts', spec, '--msfts', '--loop')
    assert '--loop with --ts needs a regular file' in capsys.readouterr().err


def test_a_file_that_is_not_ts_is_read_unpaced_and_does_not_loop(
        monkeypatch, tmp_path, caplog):
    path = _file(tmp_path, b'\x00' * 4096, 'clip.bin')
    args = _pub_args(monkeypatch, '--ts', path)
    with caplog.at_level('WARNING'):
        fh = pub_media._ts_input(args.ts, args)
    assert not isinstance(fh, PacedTsFile)
    assert 'not paced' in caplog.text
    args = _pub_args(monkeypatch, '--ts', path, '--loop')
    with pytest.raises(pub_media._SourceError, match='--loop'):
        pub_media._ts_input(args.ts, args)


# -- through the relay ------------------------------------------------------

@pytest.fixture
def sent(monkeypatch):
    """Per track: (monotonic s, timestamp) of each object pub_media made."""
    seen = {}
    send = pub_media._send

    async def record(track, stats, payload, key, timestamp=None, **kw):
        seen.setdefault(track.trackname, []).append(
            (time.monotonic(), timestamp))
        return await send(track, stats, payload, key, timestamp=timestamp,
                          **kw)
    monkeypatch.setattr(pub_media, '_send', record)
    return seen


def _spread(rows) -> float:
    return rows[-1][0] - rows[0][0]


@requires_certs
@pytest.mark.parametrize('use_quic', [True, False], ids=['quic', 'wt'])
async def test_msfts_file_is_sent_over_its_length(monkeypatch, tmp_path,
                                                  sent, use_quic):
    data = fixture(3.0)
    out = tmp_path / 'out.ts'
    rc = await _msfts_relay(
        monkeypatch, _PORT + (not use_quic), use_quic,
        ['--ts', _file(tmp_path, data), '--msfts'],
        ['--ts-out', str(out), '-t', '30'])
    assert rc == 0
    got = out.read_bytes()
    assert got, "no objects delivered"
    assert _past_catalog_psi(got, data) == data
    assert 2.5 < _spread(sent['program-1']) < 6.0


@requires_certs
async def test_msfts_file_without_pace_goes_at_once(monkeypatch, tmp_path,
                                                    sent):
    await _msfts_relay(
        monkeypatch, _PORT + 2, True,
        ['--ts', _file(tmp_path, fixture(3.0)), '--msfts', '--no-pace'],
        ['--ts-out', str(tmp_path / 'out.ts'), '-t', '30'])
    assert _spread(sent['program-1']) < 1.0


@requires_certs
@pytest.mark.parametrize('use_quic', [True, False], ids=['quic', 'wt'])
async def test_msfts_loop_arrives_as_one_stream(monkeypatch, tmp_path, sent,
                                                use_quic):
    data = fixture(2.0)
    out = tmp_path / 'out.ts'
    rc = await _msfts_relay(
        monkeypatch, _PORT + 4 + (not use_quic), use_quic,
        ['--ts', _file(tmp_path, data), '--msfts', '--loop'],
        ['--ts-out', str(out), '-t', '30'], seconds=7)
    assert rc == 0
    got = _past_catalog_psi(out.read_bytes(), data)
    assert len(got) > 3 * len(data), "under three passes delivered"
    # The first pass is the file's bytes, up to the seam.
    assert data[-200 * P:] in got
    got = got[:len(got) - len(got) % P]
    errors, pcrs, _ = _scan(got)
    assert errors == 0
    assert {b - a for a, b in zip(pcrs, pcrs[1:])} == {27_000_000 // 50}
    assert _pcr_steps(got) == 0
    assert 6.0 < _spread(sent['program-1']) < 10.0


@requires_certs
@pytest.mark.parametrize('use_quic', [True, False], ids=['quic', 'wt'])
async def test_demuxed_file_is_sent_over_its_length(
        monkeypatch, tmp_path, sent, h264_aac_ts, use_quic):
    rows = await _analyze(monkeypatch, tmp_path, _PORT + 8 + (not use_quic),
                          ['--ts', h264_aac_ts], use_quic=use_quic)
    assert int(rows['video']['objects']) > 0, "no objects delivered"
    assert len(sent['video']) == 90
    assert 2.5 < _spread(sent['video']) < 6.0
    assert 2.5 < _spread(sent['audio']) < 6.0


@requires_certs
@pytest.mark.parametrize('use_quic', [True, False], ids=['quic', 'wt'])
async def test_demuxed_loop_stamps_run_on(
        monkeypatch, tmp_path, sent, h264_aac_ts, use_quic):
    rows = await _analyze(monkeypatch, tmp_path, _PORT + 10 + (not use_quic),
                          ['--ts', h264_aac_ts, '--loop', '-t', '5'],
                          use_quic=use_quic)
    assert int(rows['video']['objects']) > 0, "no objects delivered"
    video = sent['video']
    assert len(video) > 120, "under one and a third passes sent"
    # Stamps follow arrival by up to a frame; a seam that stepped the
    # PTS back would step them back too.
    assert all(0 < b[1] - a[1] < 66_667 for a, b in zip(video, video[1:]))
    assert 4.0 < _spread(video) < 8.0
