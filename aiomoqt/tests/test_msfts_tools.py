"""pub_media --ts --msfts and sub_media --ts-out / --frame-log end to end
through the interop relay over raw QUIC and WebTransport, in 188- and
192-octet packets, TS in and out over UDP, an encoder restart, group
shapes captured from moq2ts and pub_media through the receiver, and the
flags' checks."""
import asyncio
import contextlib
import hashlib
import json
import os
import signal
import socket
import threading
import time

import jsonschema
import logging
import pytest

from aiomoqt.context import profile_for
from aiomoqt.media.mpegts import TsDemuxer
from aiomoqt.media.udp import UdpInput, UdpOutput, parse_udp_url
from aiomoqt.tests import test_mpegts as mts
from aiomoqt.tests._certs import requires_certs
from aiomoqt.media import Catalog
from aiomoqt.media.broadcast import MediaSubscriber
from aiomoqt.media.msfts import MsftsTrackSubscriber, TsPackager
from aiomoqt.media.msfts import catalog_track as msfts_catalog_track
from aiomoqt.media.timeline import MediaTimeline
from aiomoqt.media.tsplayout import TsPlayout
from aiomoqt.messages.data import SubgroupHeader
from aiomoqt.tests.test_msfts import (
    MOQ2TS, ONE, P, PMT_PID, VIDEO_PID, _ffmpeg_mpeg2, changing_stream,
    gop_stream, m2ts, moq2ts_init, vector,
)
from aiomoqt.tests.test_received_object import _stub
from aiomoqt.types import ObjectStatus
from aiomoqt.tests.test_pub_media_frindell import _argv
from aiomoqt.tests.test_pub_media_mtt import _paced_fifo
from aiomoqt.tests.test_pub_media_service import (
    _relay_end_of_track, _serve, _stop, _until, _url,
)
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.tools import pub_media, sub_media

_PORT = 32010


async def _through_relay(monkeypatch, port, use_quic, pub_argv, sub_argv,
                         seconds=20, sigterm=False):
    """pub_media and sub_media through the relay; sub_media's exit code.
    sub_media stops on a cancel, or with `sigterm` on a SIGTERM."""
    url = _url(port, use_quic)
    ns = f'msfts/{port}'
    pub_args = _argv(monkeypatch, 'pub_media', url, '-k', '--draft', '18',
                     '-t', str(seconds), '--pub-ns', '-N', ns, '--stats',
                     '0', *pub_argv)
    sub_args = _argv(monkeypatch, 'sub_media', url, '-k', '--draft', '18',
                     '-N', ns, *sub_argv)
    if sigterm:
        # One loop serves both: pub_media must leave SIGTERM to sub_media.
        monkeypatch.setattr(pub_media, '_STOP_SIGNALS', (signal.SIGINT,))
    srv, handle = await _serve(port, use_quic, 18)
    rc = None
    try:
        pub = asyncio.ensure_future(pub_media.run(pub_args))
        await _until(lambda: relay._announced or pub.done(), 10)
        sub = asyncio.ensure_future(
            (sub_media._main if sigterm else sub_media.run)(sub_args))
        await asyncio.wait_for(pub, seconds + 15)
        await asyncio.sleep(0.5)
        if sigterm:
            # Never the default action: that would end the test run.
            assert signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL
            os.kill(os.getpid(), signal.SIGTERM)
        else:
            sub.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            rc = await sub
    finally:
        await _stop(srv, handle)
    return rc


def _past_catalog_psi(out: bytes, data: bytes, size: int = P) -> bytes:
    """`out` past the catalog PAT and PMT that sub_media writes first when
    the first group opens at its key frame."""
    if out in data:
        return out
    pre = size - P
    assert out[pre + 1:pre + 3] == b'\x40\x00'
    return out[2 * size:]


def _check_whole(data: bytes, out: bytes) -> None:
    """The source from its first packet to its end, byte for byte."""
    assert out, "no objects delivered"
    assert out == data


@requires_certs
@pytest.mark.parametrize('use_quic', [True, False], ids=['quic', 'wt'])
async def test_fifo_ts_round_trips_byte_for_byte(monkeypatch, tmp_path,
                                                 use_quic):
    data, _ = gop_stream(12, frames=10, lead=False)
    out = tmp_path / 'out.ts'
    rc = await _through_relay(
        monkeypatch, _PORT + (not use_quic), use_quic,
        ['--ts', _paced_fifo(tmp_path, data, 3), '--msfts'],
        ['--ts-out', str(out), '-t', '30'])
    assert rc == 0
    _check_whole(data, out.read_bytes())


@requires_certs
@pytest.mark.parametrize('use_quic', [True, False], ids=['quic', 'wt'])
async def test_m2ts_round_trips_byte_for_byte(monkeypatch, tmp_path,
                                              use_quic):
    data = m2ts(gop_stream(12, frames=10, lead=False)[0])
    out = tmp_path / 'out.ts'
    rc = await _through_relay(
        monkeypatch, _PORT + 16 + (not use_quic), use_quic,
        ['--ts', _paced_fifo(tmp_path, data, 3), '--msfts'],
        ['--ts-out', str(out), '--analyze', '-i', '1', '-t', '30'])
    assert rc == 0
    assert out.read_bytes() == data


def _pcr_lines(log, objects) -> list:
    """--arrival-log's PCR lines; its object lines show each of `objects`
    received, then output."""
    rows = [json.loads(ln) for ln in log.read_text().splitlines()]
    seen = {e: [(r['group'], r['object']) for r in rows
                if r.get('event') == e]
            for e in ('received', 'output', 'discarded')}
    assert len(seen['output']) == objects > 0
    assert sorted(seen['received']) == seen['output']
    assert not seen['discarded']
    assert all(r['rx_ns'] <= r['at_ns'] for r in rows
               if r.get('event') == 'output')
    return [r for r in rows if 'pcr' in r]


def _status_at_close(monkeypatch, capsys) -> list:
    """What sub_media had printed on stderr when its session closes."""
    seen, dial = [], sub_media._dial

    @contextlib.asynccontextmanager
    async def dialed(args):
        async with dial(args) as session:
            yield session
            seen.append(capsys.readouterr().err)
    monkeypatch.setattr(sub_media, '_dial', dialed)
    return seen


@requires_certs
@pytest.mark.parametrize('use_quic', [True, False], ids=['quic', 'wt'])
async def test_ts_status_prints_before_the_session_closes(
        monkeypatch, capsys, tmp_path, use_quic):
    seen = _status_at_close(monkeypatch, capsys)
    data, _ = gop_stream(12, frames=10, lead=False)
    out = tmp_path / 'out.ts'
    rc = await _through_relay(
        monkeypatch, _PORT + 24 + (not use_quic), use_quic,
        ['--ts', _paced_fifo(tmp_path, data, 3), '--msfts'],
        ['--ts-out', str(out), '-t', '30'])
    assert rc == 0 and len(seen) == 1
    line = next(ln for ln in seen[0].splitlines() if ' packets, ' in ln)
    assert ' 0 late, 0 skipped' in line
    assert line.endswith('; 0 objects passed over, 0 groups cut short, '
                         '0 streams reset')
    assert f'  wrote {out}' in seen[0]


@requires_certs
async def test_frame_counts_print_before_the_session_closes(
        monkeypatch, capsys, tmp_path):
    pytest.importorskip('av')
    from aiomoqt.tests.test_pub_media_loop import _clip
    seen = _status_at_close(monkeypatch, capsys)
    rc = await _through_relay(
        monkeypatch, _PORT + 26, True,
        ['--mp4', _clip(tmp_path / 'c.mp4', 90), '--loop'],
        ['--out', str(tmp_path / 'out'), '-t', '30'], seconds=4)
    assert rc == 0 and len(seen) == 1
    frames = [ln for ln in seen[0].splitlines() if ' frames' in ln]
    assert frames and all(int(ln.split()[1]) > 0 for ln in frames), seen
    assert '  wrote ' in seen[0]


@requires_certs
@pytest.mark.parametrize('use_quic', [True, False], ids=['quic', 'wt'])
async def test_playout_and_analysis(monkeypatch, capsys, tmp_path, use_quic):
    data = _ffmpeg_mpeg2(tmp_path / 'cbr.ts', seconds=4)
    out, log = tmp_path / 'out.ts', tmp_path / 'pcr.jsonl'
    rc = await _through_relay(
        monkeypatch, _PORT + 8 + (not use_quic), use_quic,
        ['--ts', _paced_fifo(tmp_path, data, 4), '--msfts'],
        ['--ts-out', str(out), '--ts-playout', '300', '--analyze', '-i', '1',
         '--arrival-log', str(log), '-t', '30'])
    assert rc == 0
    with open(os.path.join(os.path.dirname(__file__), 'vectors',
                           'ts_analysis_schema.json')) as fh:
        schema = json.load(fh)
    lines = [json.loads(ln) for ln in capsys.readouterr().out.splitlines()
             if ln.startswith('{')]
    for line in lines:
        jsonschema.validate(line, schema)
    summary = lines[-1]
    assert summary['type'] == 'summary' and len(lines) >= 3
    assert summary['track'] == 'program-1'
    assert summary['ts_packets'] > 0
    intervals = [x for x in lines if x['type'] == 'interval']
    assert summary['ts_packets'] == sum(x['ts_packets'] for x in intervals)
    assert summary['cc_errors_total'] == 0
    assert summary['pcr']['pid'] == 256 and summary['pcr']['count'] > 50
    assert summary['playout']['buffer_ms'] == 300
    assert summary['playout']['late'] == 0
    assert summary['e2e_ms']['source'] == 'media-timeline'
    # Played out on the PCR, the packets are the source's, in order.
    played = out.read_bytes()
    assert played and data.endswith(_past_catalog_psi(played, data))
    pcrs = _pcr_lines(log, lines[-1]['objects']['received'])
    assert len(pcrs) == summary['pcr']['count']
    assert all(r['release_ns'] - r['arrival_ns'] >= 0 for r in pcrs)


@requires_certs
@pytest.mark.parametrize('flags, sent', [
    (['--delivery-timeout', '500'], 500),
    (['--delivery-timeout', '0', '--playout-deadline', '500'], 0)],
    ids=['timeout', 'deadline-only'])
@pytest.mark.parametrize('use_quic', [True, False], ids=['quic', 'wt'])
async def test_playout_and_analysis_with_a_deadline(monkeypatch, capsys,
                                                   tmp_path, use_quic,
                                                   flags, sent):
    """A deadline puts the order on the playout model's PCR clock;
    analysis, the arrival log and the output are as without. The
    SUBSCRIBE carries --delivery-timeout, whatever the deadline."""
    from aiomoqt.media import broadcast
    data = _ffmpeg_mpeg2(tmp_path / 'cbr.ts', seconds=4)
    out, log = tmp_path / 'out.ts', tmp_path / 'pcr.jsonl'
    lanes, asked = [], []
    orig = sub_media._TsLane.start
    params = broadcast.delivery_timeout_params

    def spy(self, entry, track, init=None):
        lanes.append(self)
        return orig(self, entry, track, init)

    def spy_params(session, ms):
        asked.append(ms)
        return params(session, ms)
    monkeypatch.setattr(sub_media._TsLane, 'start', spy)
    monkeypatch.setattr(broadcast, 'delivery_timeout_params', spy_params)
    port = _PORT + 22 + (not use_quic) + (2 if sent == 0 else 0)
    rc = await _through_relay(
        monkeypatch, port, use_quic,
        ['--ts', _paced_fifo(tmp_path, data, 4), '--msfts'],
        ['--ts-out', str(out), '--ts-playout', '300', '--analyze', '-i', '1',
         '--arrival-log', str(log), *flags, '-t', '30'])
    assert rc == 0
    assert asked and set(asked) == {sent}
    track = lanes[0].track
    assert track.order.budget_s == 0.5
    assert track.playout_clock == lanes[0].player.pcr_wall_ns
    assert track.order.late == 0 and track.order.skipped == 0
    with open(os.path.join(os.path.dirname(__file__), 'vectors',
                           'ts_analysis_schema.json')) as fh:
        schema = json.load(fh)
    lines = [json.loads(ln) for ln in capsys.readouterr().out.splitlines()
             if ln.startswith('{')]
    for line in lines:
        jsonschema.validate(line, schema)
    summary = lines[-1]
    assert summary['type'] == 'summary' and summary['ts_packets'] > 0
    assert summary['playout']['late'] == 0
    played = out.read_bytes()
    assert played and data.endswith(_past_catalog_psi(played, data))
    pcrs = _pcr_lines(log, lines[-1]['objects']['received'])
    assert len(pcrs) == summary['pcr']['count'] > 50
    assert all(r['src'] == 'live' and r['rx_ns'] for r in pcrs)


@requires_certs
@pytest.mark.parametrize('size', [188, 192])
async def test_udp_in_and_out(monkeypatch, tmp_path, size):
    data = _ffmpeg_mpeg2(tmp_path / 'cbr.ts', seconds=5)
    if size == 192:
        data = m2ts(data)
    k = 0 if size == 188 else 16
    port_in, port_out = _PORT + 2 + k, _PORT + 3 + k
    rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rx.bind(('127.0.0.1', port_out))
    rx.settimeout(0.2)
    got, stop = [], threading.Event()

    def receive():
        while not stop.is_set():
            try:
                got.append(rx.recv(65536))
            except socket.timeout:
                pass

    def send():
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        step = 7 * size
        chunks = [data[i:i + step] for i in range(0, len(data), step)]
        time.sleep(0.3)
        t0 = time.monotonic()
        for k, chunk in enumerate(chunks):
            delay = t0 + 4 * k / len(chunks) - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            tx.sendto(chunk, ('127.0.0.1', port_in))
        tx.close()
    threads = [threading.Thread(target=f, daemon=True) for f in (receive,
                                                                 send)]
    for t in threads:
        t.start()
    try:
        rc = await _through_relay(
            monkeypatch, _PORT + 4 + k, True,
            ['--ts', f'udp://@:{port_in}', '--msfts'],
            ['--ts-out', f'udp://127.0.0.1:{port_out}', '-t', '30'],
            seconds=6)
    finally:
        await asyncio.sleep(0.3)
        stop.set()
        threads[0].join()
        rx.close()
    assert rc == 0
    assert got and all(len(d) % size == 0 and len(d) <= 7 * size
                       for d in got)
    out = b''.join(got)
    # UDP has no end of stream: the run ends on -t, so the output is the
    # source from its first packet on, or from a group start when the
    # subscriber came past the publisher's hold.
    run = out if data.startswith(out) else _past_catalog_psi(out, data, size)
    assert run in data and len(run) > len(data) // 3


@requires_certs
async def test_an_encoder_restart_over_udp_passes_unchanged(
        monkeypatch, tmp_path, caplog, capsys):
    """The encoder stops and starts again, its PCR back at the start:
    the output is the input from a group start, byte for byte, and the
    step is logged once and counted in the stats line."""
    data = _ffmpeg_mpeg2(tmp_path / 'cbr.ts', seconds=3)
    port_in = _PORT + 20
    feed = data + data

    def send():
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        step = 7 * P
        chunks = [feed[i:i + step] for i in range(0, len(feed), step)]
        time.sleep(0.3)
        t0 = time.monotonic()
        for n, chunk in enumerate(chunks):
            delay = t0 + 6 * n / len(chunks) - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            tx.sendto(chunk, ('127.0.0.1', port_in))
        tx.close()
    out = tmp_path / 'out.ts'
    sender = threading.Thread(target=send, daemon=True)
    sender.start()
    with caplog.at_level(logging.INFO, logger='aiomoqt.media.msfts'):
        rc = await _through_relay(
            monkeypatch, _PORT + 21, True,
            ['--ts', f'udp://@:{port_in}', '--msfts', '--stats', '1'],
            ['--ts-out', str(out), '-t', '30'], seconds=8)
    sender.join()
    assert rc == 0
    got = _past_catalog_psi(out.read_bytes(), feed)
    assert got and feed.endswith(got) and len(got) > len(data)
    lines = [r.getMessage() for r in caplog.records
             if 'source PCR step' in r.getMessage()]
    assert len(lines) == 1, lines
    assert lines[0].startswith('MSFTS: source PCR step -')
    assert lines[0].endswith(' track=program-1')
    stats = [ln for ln in capsys.readouterr().out.splitlines()
             if '[pub ' in ln]
    assert stats and 'pcr steps 1' in stats[-1], stats[-1:]


# -- captured group shapes through the receiver (msfts-02 §5.1, §5.2) -------

def _shape_payload(size, first16):
    """`size` octets of whole packets, the first opening with the
    captured `first16`, the rest null packets."""
    head = bytes.fromhex(first16)
    first = head + b'\xff' * (P - len(head))
    null = b'\x47\x1f\xff\x10' + b'\xff' * 184
    return first + null * (size // P - 1)


@pytest.mark.parametrize('shape', ['moq2ts', 'pub_media'])
async def test_captured_group_shapes_through_the_receiver(monkeypatch,
                                                          tmp_path, shape):
    """moq2ts: the group opens with a video packet, its PSI only in the
    catalog, and ends with the END_OF_GROUP header bit and a bare FIN.
    pub_media: the group opens with the PAT and ends with an END_OF_GROUP
    status object. Either ends the group at once: the next group's first
    object, already held, follows the last without waiting out a hold."""
    spec = json.loads(vector('groups.json'))[shape]
    cat = Catalog.from_json(MOQ2TS)
    entry = cat.find('program-1')
    init = moq2ts_init()
    s = _stub(18)
    out = tmp_path / 'out.ts'
    args = _sub(monkeypatch, '--ts-out', str(out), '--analyze')
    lane = sub_media._TsLane(args)
    sub = MsftsTrackSubscriber(
        s, 'ns', 'program-1', hold_s=30,
        on_frame=lambda f, g, o: lane.on_frame('program-1', f, g, o))
    s._object_handlers[7] = sub._on_object
    s._stream_end_handlers[7] = sub._stream_ended
    lane.start(entry, sub, sub_media.msfts.track_init(cat, entry))
    g = spec['group']
    head = spec['subgroup_header']
    prof = profile_for(18)
    hdr = SubgroupHeader(track_alias=7, group_id=g, subgroup_id=0,
                         prof=prof, end_of_group=head['end_of_group'],
                         first_object=head['first_object'])
    nxt = SubgroupHeader(track_alias=7, group_id=g + 1, subgroup_id=0,
                         prof=prof, end_of_group=head['end_of_group'])
    s._on_stream_data(3, bytes(hdr.serialize().data), False)
    sent = []
    for oid, status, size, first16 in spec['objects']:
        if status == ObjectStatus.END_OF_GROUP:
            last = bytes(hdr.end_group(object_id=oid).data)
            continue
        payload = _shape_payload(size, first16)
        sent.append(payload)
        s._on_stream_data(3, bytes(hdr.next_object(
            payload=payload, object_id=oid).data), False)
        if oid == 0:
            # The next group's first object arrives while this one is open.
            following = _shape_payload(size, first16)
            s._on_stream_data(7, bytes(nxt.serialize().data)
                              + bytes(nxt.next_object(
                                  payload=following).data), False)
    assert lane.objects == len(sent)
    if spec['end'].startswith('END_OF_GROUP'):
        s._on_stream_data(3, last, True)
    else:
        assert head['end_of_group']
        s._on_stream_data(3, b'', True)
    assert not s.closed
    assert lane.objects == len(sent) + 1
    assert sub.order.skipped == 0 and sub.objects_rejected == 0
    body = b''.join(sent) + following
    summary = lane.report('summary', 0, 1)
    lane.close()
    rx = out.read_bytes()
    # The catalog's PAT and PMT lead a group that does not.
    leads_with_pat = sent[0][1:3] == b'\x40\x00'
    assert leads_with_pat == (shape == 'pub_media')
    assert rx == (body if leads_with_pat else init + body)
    # Only moq2ts's object 0 opens with a PCR, in each of the two groups.
    assert summary['pcr']['pid'] == 100
    assert summary['pcr']['count'] == 2 * (shape == 'moq2ts')
    assert summary['objects']['groups'] == 2
    assert summary['objects']['received'] == len(sent) + 1


def test_captured_timeline_dates_its_groups():
    records = json.loads(vector('timeline.json'))
    assert records and all(len(r) == 3 and r[1][1] == 0 for r in records)
    groups = [r[1][0] for r in records]
    assert groups == sorted(groups)
    p = TsPlayout(None)
    p.timeline(records)
    g, wall_ms = records[-1][1][0], records[-1][2]
    p.push(b'', 0, g, 0, wall_ns=(wall_ms + 250) * 10 ** 6)
    s = p.summary()
    assert s['e2e_ms']['source'] == 'media-timeline'
    assert 250.0 <= s['e2e_ms']['p50'] <= 250.1


@requires_certs
async def test_sub_media_writes_the_track_without_ts_out(monkeypatch,
                                                         tmp_path):
    data, _ = gop_stream(8, frames=10, lead=False)
    out = tmp_path / 'media'
    await _through_relay(
        monkeypatch, _PORT + 5, False,
        ['--ts', _paced_fifo(tmp_path, data, 2), '--msfts', '-T', 'feed'],
        ['--out', str(out), '-t', '30'])
    _check_whole(data, (out / 'feed-program-1.ts').read_bytes())


@requires_certs
@pytest.mark.parametrize('sub_argv,why', [
    ([], "no mpeg2ts track in the catalog (tracks: audio loc)"),
    (['-T', 'audio'], "track 'audio' is loc, not mpeg2ts"),
])
async def test_ts_out_refuses_loc_tracks(monkeypatch, capsys, tmp_path,
                                         sub_argv, why):
    port = _PORT + 6
    url = _url(port, True)
    pub_args = _argv(monkeypatch, 'pub_media', url, '-k', '--draft', '18',
                     '-t', '10', '--pub-ns', '-N', 'msfts/loc', '--stats', '0')
    sub_args = _argv(monkeypatch, 'sub_media', url, '-k', '--draft', '18',
                     '-N', 'msfts/loc', '--ts-out', str(tmp_path / 'x.ts'),
                     *sub_argv)
    srv, handle = await _serve(port, True, 18)
    pub = asyncio.ensure_future(pub_media.run(pub_args))
    try:
        await _until(lambda: relay._announced or pub.done(), 10)
        with pytest.raises(SystemExit) as e:
            await sub_media.run(sub_args)
    finally:
        pub.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await pub
        await _stop(srv, handle)
    assert e.value.code == 2
    assert f"--ts-out: {why}" in capsys.readouterr().err
    assert not (tmp_path / 'x.ts').exists()


def _h264_aac_ts(frames=150):
    """H.264 and AAC, every access unit distinct: 30 fps, a key frame
    every 15 frames."""
    out, vcc, acc = [mts.av_stream()], 0, 0
    for k in range(frames):
        nals = ([mts._SPS, mts._PPS, mts.idr(400)[:-2] + bytes([k, 1])]
                if k % 15 == 0 else [b'\x41\x9a' + bytes([k, 2]) * 60])
        pkts, vcc = mts.packetize(mts.VIDEO_PID,
                                  mts.video_pes(nals, 90_000 + k * 3000), vcc)
        out += pkts
        if k % 2 == 0:
            frame = bytes([k]) * 40
            pkts, acc = mts.packetize(mts.AUDIO_PID,
                                      mts.audio_pes([frame], 90_000 + k * 3000),
                                      acc)
            out += pkts
    return b''.join(out)


@requires_certs
async def test_frame_log_hashes_match_the_demuxer(monkeypatch, tmp_path):
    data = _h264_aac_ts()
    want = {}
    dmx = TsDemuxer()
    for u in dmx.feed(data) + dmx.close():
        want.setdefault(u.track, set()).add(hashlib.sha1(u.payload).hexdigest())
    log = tmp_path / 'frames.jsonl'
    t0 = time.time_ns()
    await _through_relay(
        monkeypatch, _PORT + 7, True,
        ['--ts', _paced_fifo(tmp_path, data, 4)],
        ['--analyze', '-t', '30', '-i', '1', '--frame-log', str(log)])
    lines = [json.loads(ln) for ln in log.read_text().splitlines()]
    assert lines, "no frames logged"
    seen = {}
    for e in lines:
        assert set(e) == {'track', 'group', 'object', 'key', 'size', 'sha1',
                          'arrival_ns'}
        assert e['sha1'] in want[e['track']], e
        assert e['key'] == (e['object'] == 0)
        assert t0 < e['arrival_ns'] < time.time_ns()
        seen.setdefault(e['track'], set()).add(e['sha1'])
    assert len(seen.get('video', ())) >= 60
    assert len(seen.get('audio', ())) >= 30


# -- flags ----------------------------------------------------------------

def _pub(monkeypatch, *argv):
    return _argv(monkeypatch, 'pub_media', 'moqt://localhost:1/', *argv)


def _sub(monkeypatch, *argv):
    return _argv(monkeypatch, 'sub_media', 'moqt://localhost:1/', *argv)


@pytest.mark.parametrize('mode,ok', [
    ('unmodified-program', True), ('per-program', True),
    ('unmodified-multiplex', True), ('es-packets', False),
])
def test_ts_out_takes_a_program_or_a_multiplex(monkeypatch, mode, ok):
    """msfts-02 §6.2: a subscriber that outputs a transport stream takes
    unmodified-program and per-program tracks."""
    extra = {'mpeg2tsEsPid': 256} if mode == 'es-packets' else {}
    entry = msfts_catalog_track('p', mode=mode)
    entry.extra.update(extra)
    args = _sub(monkeypatch, '--ts-out', 'x.ts')
    got, why = sub_media._ts_out_track(args, Catalog(tracks=[entry]))
    assert (got is entry) == ok and (why is None) == ok


def test_flag_defaults(monkeypatch):
    a = _pub(monkeypatch, '--ts', 'udp://@:5000', '--msfts')
    assert (a.ts, a.msfts, a.msfts_packets, a.timestamp_mapping) == (
        'udp://@:5000', True, 7, False)
    a = _pub(monkeypatch, '--ts', '-', '--msfts', '--timestamp-mapping')
    assert a.timestamp_mapping
    a = _pub(monkeypatch, '--ts', '-', '--msfts', '--msfts-packets', '348')
    assert a.msfts_packets == 348 and a.msfts_track is None
    a = _pub(monkeypatch, '--ts', '-', '--msfts', '--msfts-packets', '10000')
    assert a.msfts_packets == 10000
    a = _pub(monkeypatch, '--ts', '-', '--msfts', '--msfts-track', 'feed')
    assert a.msfts_track == 'feed' and a.trackname is None
    s = _sub(monkeypatch)
    assert s.ts_out is None and s.frame_log is None
    assert (s.ts_playout, s.ts_late, s.break_ms, s.arrival_log) == (
        None, 'drop', 200, None)
    s = _sub(monkeypatch, '--ts-out', 'x.ts', '--ts-playout', '300',
             '--ts-late', 'emit', '--break-ms', '100', '--analyze',
             '--arrival-log', 'a.jsonl')
    assert (s.ts_playout, s.ts_late, s.break_ms, s.arrival_log) == (
        300, 'emit', 100, 'a.jsonl')
    s = _sub(monkeypatch, '--ts-out', 'udp://10.0.0.1:6000', '--frame-log',
             'f.jsonl')
    assert (s.ts_out, s.frame_log) == ('udp://10.0.0.1:6000', 'f.jsonl')


@pytest.mark.parametrize('argv', [
    ['--msfts'],
    ['--ts', '-', '--msfts-packets', '8'],
    ['--ts', '-', '--msfts', '--msfts-timestamps', 'timeline'],
    ['--ts', '-', '--msfts', '--timestamp-mapping', '--start-at', '1'],
    ['--ts', '-', '--msfts', '--msfts-packets', '0'],
    ['--ts', '-', '--msfts', '--ts-cadence', 'fps=25,gop=25'],
    ['--ts', '-', '--msfts', '-D'],
    ['--ts', '-', '--msfts', '--no-catalog'],
    ['--ts', '-', '--msfts', '--annexb'],
    ['--ts', '-', '--msfts', '--video-subgroups', 'object'],
    ['--ts', '-', '--msfts-track', 'feed'],
    ['--ts', '-', '--msfts', '--msfts-track', 'feed', '-T', 'x'],
    ['--ts', '-', '--msfts', '--msfts-track', 'catalog'],
    ['--ts', '-', '--msfts', '--msfts-track', ''],
    ['--ts', 'udp://@:port'],
    ['--ts', 'udp://@:5000?pkt_size=1316'],
    ['--ts', 'udp://@'],
])
def test_pub_media_refuses(monkeypatch, argv):
    with pytest.raises(SystemExit) as e:
        _pub(monkeypatch, *argv)
    assert e.value.code == 2


@pytest.mark.parametrize('argv', [
    ['--ts-playout', '0', '--ts-out', 'x.ts'],
    ['--ts-playout', '300'],
    ['--break-ms', '0'],
    ['--ts-late', 'skip'],
    ['--ts-out', 'x.ts', '--packaging', 'loc'],
    ['--ts-out', '-', '--pipe', 'video'],
    ['--ts-out', 'udp://@:6000'],
    ['--ts-out', 'udp://host'],
])
def test_sub_media_refuses(monkeypatch, argv):
    with pytest.raises(SystemExit) as e:
        _sub(monkeypatch, *argv)
    assert e.value.code == 2


@pytest.mark.parametrize('url,listen,want', [
    ('udp://@:5000', True, ('', 5000)),
    ('udp://:5000', True, ('', 5000)),
    ('udp://@239.1.1.1:5000', True, ('239.1.1.1', 5000)),
    ('udp://127.0.0.1:5000', True, ('127.0.0.1', 5000)),
    ('udp://[::1]:5000', False, ('::1', 5000)),
    ('udp://10.1.2.3:6000/', False, ('10.1.2.3', 6000)),
])
def test_udp_urls(url, listen, want):
    assert parse_udp_url(url, listen=listen) == want


@pytest.mark.parametrize('url,listen', [
    ('udp://@:5000', False), ('udp://:5000', False), ('udp://h', False),
    ('udp://h:0', False), ('udp://h:5000/x', True), ('udp://u@h:1', True),
    ('udp://h:70000', True), ('tcp://h:1', True),
])
def test_bad_udp_urls(url, listen):
    with pytest.raises(ValueError):
        parse_udp_url(url, listen=listen)


async def test_udp_input_reads_queued_datagrams_and_closes():
    rx = UdpInput('udp://127.0.0.1:0')
    port = rx.address[1]
    tx = UdpOutput(f'udp://127.0.0.1:{port}')
    tx.write(b'\x47' * (P * 10))
    await asyncio.sleep(0.05)
    data = await rx.read(1.0)
    assert data == b'\x47' * (P * 10)
    assert await rx.read(0.05) is None
    tx.write(b'\x47' * P)
    assert rx.read1() == b'\x47' * P
    threading.Timer(0.1, rx.close).start()
    assert rx.read1() == b''
    tx.close()


async def test_udp_input_stops_reading_past_its_cap():
    rx = UdpInput('udp://127.0.0.1:0')
    rx._cap = 5 * 7 * P
    tx = UdpOutput(f'udp://127.0.0.1:{rx.address[1]}')
    sent = b''.join(bytes([0x47, k]) * (7 * P // 2) for k in range(20))
    assert await rx.read(0.01) is None
    tx.write(sent)
    await asyncio.sleep(0.05)
    assert rx._loop is None and rx._queued <= rx._cap + 65536
    got = b''
    while len(got) < len(sent):
        data = await rx.read(1.0)
        assert data
        got += data
    assert got == sent
    rx.close()
    tx.close()
    assert await rx.read(0.01) == b''


# -- wall-clock references --------------------------------------------------

def test_media_timeline_keeps_its_window():
    t = MediaTimeline(window_s=2)
    t.add(0, 0, 0, 10_000)
    t.add(1000, 1, 0, 11_000)
    t.add(2000, 2, 0, 12_000)
    assert json.loads(t.add(3000, 3, 0, 13_000)) == [
        [1000, [1, 0], 11_000], [2000, [2, 0], 12_000],
        [3000, [3, 0], 13_000]]


def test_the_catalog_lists_the_media_timeline(monkeypatch):
    data, _ = gop_stream(2, lead=False)
    p = TsPackager()
    p.feed(data, 0)
    args = _pub(monkeypatch, '--ts', '-', '--msfts')
    cat = pub_media._MsftsRun(args, p, None).catalog()
    assert [t.name for t in cat.tracks] == ['program-1',
                                            'program-1.timeline']
    assert cat.tracks[1].to_dict() == {
        'name': 'program-1.timeline', 'packaging': 'mediatimeline',
        'isLive': True, 'depends': ['program-1'],
        'mimeType': 'application/json'}
    assert cat.validate() == ['program-1: video track requires bitrate']


@requires_certs
@pytest.mark.parametrize('pub_argv,source', [
    ([], 'media-timeline'), (['--timestamp-mapping'], 'frindell')],
    ids=['timeline', 'frindell'])
async def test_end_to_end_delay(monkeypatch, capsys, tmp_path, pub_argv,
                                source):
    timings = []
    orig = sub_media._TsLane.start

    def spy(self, entry, track, init=None):
        orig(self, entry, track, init)
        timings.append(track.timing)
    monkeypatch.setattr(sub_media._TsLane, 'start', spy)
    data, _ = gop_stream(10, frames=10, lead=False)
    loop = asyncio.get_running_loop()
    try:
        await _through_relay(
            monkeypatch, _PORT + 10, True,
            ['--ts', _paced_fifo(tmp_path, data, 2), '--msfts', *pub_argv],
            ['--analyze', '-i', '1', '-t', '30'], sigterm=True)
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
    lines = [json.loads(ln) for ln in capsys.readouterr().out.splitlines()
             if ln.startswith('{')]
    # Each interval is followed by the summary so far, then the run's.
    kinds = [x['type'] for x in lines]
    assert kinds[-1] == 'summary' and kinds.count('interval') >= 2
    for i, kind in enumerate(kinds[:-1]):
        if kind == 'interval':
            assert kinds[i + 1] == 'summary'
            assert lines[i + 1]['t1'] == lines[i]['t1']
    running = [x['ts_packets'] for x in lines if x['type'] == 'summary']
    assert running == sorted(running)
    summary = lines[-1]
    assert summary['ts_packets'] > 0
    e2e = summary['e2e_ms']
    assert e2e['source'] == source and e2e['samples'] > 0
    assert -100 < e2e['p50'] < 1000
    if source == 'frindell':
        assert timings[0].timescale == 90_000
        assert timings[0].mapping[2:] == (0, 0)
        # Every object carries one.
        assert e2e['samples'] == summary['objects']['received']
    else:
        assert not timings[0].declared
        # One per group: a group's record may still be on its way.
        groups = summary['objects']['groups']
        assert groups >= 8
        assert groups - 1 <= e2e['samples'] <= groups


# -- a PSI change: the receiver follows the next track ---------------------

@pytest.fixture
def catalogs(monkeypatch):
    """Every catalog sub_media applies, as dicts."""
    seen = []
    orig = MediaSubscriber._on_catalog_object

    def spy(self, msg, size, ts, group_id, subgroup_id):
        before = self.catalog
        orig(self, msg, size, ts, group_id, subgroup_id)
        if self.catalog is not None and self.catalog is not before:
            seen.append(self.catalog.to_dict())
    monkeypatch.setattr(MediaSubscriber, '_on_catalog_object', spy)
    return seen


_TWO = ((1, PMT_PID), (2, PMT_PID + 1))


def _tables(packets: bytes) -> bytes:
    """Packets with their continuity counters cleared: an unchanged
    table keeps the packets it first came in."""
    out = bytearray(packets)
    for i in range(3, len(out), P):
        out[i] &= 0xF0
    return bytes(out)


@requires_certs
@pytest.mark.parametrize('second,name,program,use_quic', [
    (((2, PMT_PID),), 'program-2', 2, True),
    (((2, PMT_PID),), 'program-2', 2, False),
    (_TWO, 'mux', None, True),
], ids=['program-number-quic', 'program-number-wt', 'pat-gains-a-program'])
async def test_the_receiver_follows_a_track_change(
        monkeypatch, capsys, tmp_path, catalogs, second, name, program,
        use_quic):
    ended = _relay_end_of_track(monkeypatch)
    data, marks = changing_stream([(5, ONE, VIDEO_PID),
                                   (5, second, VIDEO_PID)], frames=10)
    out = tmp_path / 'out.ts'
    rc = await _through_relay(
        monkeypatch, _PORT + 11 + (not use_quic) + 2 * (program is None),
        use_quic, ['--ts', _paced_fifo(tmp_path, data, 4), '--msfts'],
        ['--ts-out', str(out), '--analyze', '-i', '1', '-t', '30'])
    assert rc == 0
    assert {'program-1', 'program-1.timeline'} <= ended
    err = capsys.readouterr()
    assert f'switched to {name}' in err.err
    summary = [json.loads(ln) for ln in err.out.splitlines()
               if ln.startswith('{')][-1]
    assert summary['switches'] == 1 and summary['cc_errors_total'] == 0
    # The whole source: the span from the changed PAT leads the next
    # track's first object.
    assert out.read_bytes() == data
    (_, change), _ = marks
    first = [c for c in catalogs if c['tracks'][0]['name'] == 'program-1']
    last = catalogs[-1]
    assert first and [t['name'] for t in first[0]['tracks']] == [
        'program-1', 'program-1.timeline']
    assert first[0]['tracks'][0]['mpeg2tsProgramNumber'] == 1
    assert [t['name'] for t in last['tracks']] == [name, f'{name}.timeline']
    assert last['tracks'][0].get('mpeg2tsProgramNumber') == program
    # Its PAT and PMT: the changed ones.
    cat = Catalog.from_dict(last)
    assert _tables(cat.resolve_init(cat.tracks[0])) == _tables(
        data[change * P:(change + 2) * P])


@requires_certs
async def test_an_es_and_pcr_pid_change_keeps_the_track(
        monkeypatch, capsys, tmp_path, catalogs):
    data, marks = changing_stream([(5, ONE, VIDEO_PID),
                                   (5, ONE, VIDEO_PID + 0x10)], frames=10)
    out = tmp_path / 'out.ts'
    rc = await _through_relay(
        monkeypatch, _PORT + 14, True,
        ['--ts', _paced_fifo(tmp_path, data, 4), '--msfts'],
        ['--ts-out', str(out), '--ts-playout', '200', '--analyze', '-i', '1',
         '-t', '30'])
    assert rc == 0
    err = capsys.readouterr()
    assert 'switched' not in err.err
    summary = [json.loads(ln) for ln in err.out.splitlines()
               if ln.startswith('{')][-1]
    assert summary['switches'] == 0
    # The PMT moved the PCR; playout followed it to the end.
    assert summary['pcr']['pid'] == VIDEO_PID + 0x10
    assert summary['playout']['late'] == 0
    assert summary['playout']['breaks'] == 0
    got = out.read_bytes()
    assert got and data.endswith(got)
    # One track throughout, its declared fields as first published; the
    # initialization data follows the PMT.
    names = {t['name'] for c in catalogs for t in c['tracks']}
    assert names == {'program-1', 'program-1.timeline'}
    assert {c['tracks'][0]['mpeg2tsPcrPid'] for c in catalogs} == {VIDEO_PID}
    cat = Catalog.from_dict(catalogs[-1])
    (_, change), _ = marks
    assert _tables(cat.resolve_init(cat.tracks[0])) == _tables(
        data[change * P:(change + 2) * P])


@requires_certs
async def test_a_name_comes_back_and_group_ids_go_on(monkeypatch, capsys,
                                                    tmp_path, catalogs):
    """Program 1, then 2, then 1 again: the names follow the PAT, the
    group IDs never go back, and the receiver follows both changes."""
    seen = []
    orig = sub_media._TsLane.on_frame

    def spy(self, name, frame, group_id, object_id):
        if name == self.name:
            seen.append((name, group_id, object_id))
        orig(self, name, frame, group_id, object_id)
    monkeypatch.setattr(sub_media._TsLane, 'on_frame', spy)
    two = ((2, PMT_PID),)
    data, marks = changing_stream([(4, ONE, VIDEO_PID), (4, two, VIDEO_PID),
                                   (4, ONE, VIDEO_PID)], frames=10)
    out = tmp_path / 'out.ts'
    rc = await _through_relay(
        monkeypatch, _PORT + 15, True,
        ['--ts', _paced_fifo(tmp_path, data, 5), '--msfts'],
        ['--ts-out', str(out), '--analyze', '-i', '1', '-t', '30'])
    assert rc == 0
    err = capsys.readouterr()
    summary = [json.loads(ln) for ln in err.out.splitlines()
               if ln.startswith('{')][-1]
    assert summary['switches'] == 2
    names = [c['tracks'][0]['name'] for c in catalogs]
    assert names[-1] == 'program-1' and 'program-2' in names
    runs = [names[0]] + [b for a, b in zip(names, names[1:]) if a != b]
    assert runs == ['program-1', 'program-2', 'program-1']
    # Group IDs only go up, across the three tracks.
    groups = [g for _, g, o in seen if o == 0]
    assert groups == sorted(groups) and len(set(groups)) == len(groups)
    assert [n for n, _, _ in seen][-1] == 'program-1'
    # The whole source across the three tracks.
    assert out.read_bytes() == data


@requires_certs
@pytest.mark.parametrize('use_quic', [True, False], ids=['quic', 'wt'])
async def test_initial_group_id_numbers_the_track_and_its_timeline(
        monkeypatch, tmp_path, use_quic):
    """--initial-group-id: the mpeg2ts track's groups and the media
    timeline's records start there."""
    base = 5000
    groups, records = [], []
    on_frame, timeline = sub_media._TsLane.on_frame, sub_media._TsLane.timeline

    def frame_spy(self, name, frame, group_id, object_id):
        # A frame that comes before the track is known is held, then
        # passed in again.
        if object_id == 0 and self.track is not None:
            groups.append(group_id)
        on_frame(self, name, frame, group_id, object_id)

    def timeline_spy(self, name, recs):
        records.extend(recs)
        timeline(self, name, recs)
    monkeypatch.setattr(sub_media._TsLane, 'on_frame', frame_spy)
    monkeypatch.setattr(sub_media._TsLane, 'timeline', timeline_spy)
    data, _ = gop_stream(12, frames=10, lead=False)
    out = tmp_path / 'out.ts'
    rc = await _through_relay(
        monkeypatch, _PORT + 16 + (not use_quic), use_quic,
        ['--ts', _paced_fifo(tmp_path, data, 3), '--msfts',
         '--initial-group-id', str(base)],
        ['--ts-out', str(out), '--ts-playout', '300', '-t', '30'])
    assert rc == 0
    _check_whole(data, out.read_bytes())
    assert len(groups) >= 4 and min(groups) >= base, groups
    assert groups == list(range(groups[0], groups[0] + len(groups)))
    assert records and {g for _, (g, _o), _w in records} <= set(
        range(base, base + 12)), records
