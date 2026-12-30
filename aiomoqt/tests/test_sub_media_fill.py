"""A subscriber behind aiomoqt-relay with --active-tracks gets an MSFTS
track from the head of the group open at its SUBSCRIBE: from packet 0
when it joins during the first group, from a later group's head when it
joins after it. d20+ asks by FILL_PARAMETERS, d16 and d18 by a joining
FETCH; fill and live objects come out as one run, over raw QUIC and
WebTransport."""
import asyncio
import contextlib
import json
import re
import shutil
import subprocess
import time

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.media.msfts import MsftsTrackSubscriber
from aiomoqt.media.tsplayout import TsPlayout
from aiomoqt.tests._certs import requires_certs
from aiomoqt.tests.test_msfts import P, _ffmpeg_mpeg2
from aiomoqt.tests.test_pub_media_frindell import _argv
from aiomoqt.tests.test_pub_media_mtt import _paced_fifo
from aiomoqt.tests.test_pub_media_service import _serve, _stop, _url
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.tools import pub_media, sub_media

_PORT = 39600
_SECONDS = 4
# A late joiner subscribes this far in: inside group 1 (1 s GOPs).
_LATE_S = 1.5
_DRAFTS = [16, 18, 20, 22]
_TRANSPORTS = pytest.mark.parametrize('use_quic', [True, False],
                                      ids=['quic', 'wt'])
_DRAFT = pytest.mark.parametrize('draft', _DRAFTS)
_SLICED = pytest.mark.parametrize('slice_ms', [0, 1],
                                  ids=['groups', 'slices'])


def _port(base, draft, use_quic):
    return _PORT + base + 2 * _DRAFTS.index(draft) + (not use_quic)


@pytest.fixture
def lanes(monkeypatch):
    """Per --ts-out: (monotonic time, group, object) of each frame its
    lane takes once started."""
    seen = {}
    on_frame = sub_media._TsLane.on_frame

    def frame_spy(self, name, frame, group_id, object_id):
        if self.track is not None:
            seen.setdefault(self.args.ts_out, []).append(
                (time.monotonic(), group_id, object_id))
        on_frame(self, name, frame, group_id, object_id)
    monkeypatch.setattr(sub_media._TsLane, 'on_frame', frame_spy)
    return seen


@pytest.fixture
def fills(monkeypatch):
    """(group, object) of each fill's end, the Largest SUBSCRIBE_OK gave."""
    ends = []
    start = MsftsTrackSubscriber._fill_start

    def spy(self, ok):
        start(self, ok)
        ends.append(self._fill_end)
    monkeypatch.setattr(MsftsTrackSubscriber, '_fill_start', spy)
    return ends


def _run_of(got):
    """The source part of a --ts-out: without the catalog's PAT and PMT
    when they lead it."""
    if got[1:3] == b'\x40\x00' and got[P + 1] & 0x40:
        return got[2 * P:]
    return got


async def _sub(monkeypatch, url, draft, ns, out, at):
    await asyncio.sleep(at - time.monotonic())
    args = _argv(monkeypatch, 'sub_media', url, '-k', '--draft', str(draft),
                 '-N', ns, '--ts-out', str(out), '-t', '30')
    t = time.monotonic()
    rc = await sub_media.run(args)
    return t, rc


async def _wait(pub, subs):
    try:
        await asyncio.wait_for(pub, _SECONDS + 20)
        await asyncio.sleep(0.5)
    finally:
        for s in subs:
            s.cancel()
        pub.cancel()
    out = []
    for s in subs:
        with contextlib.suppress(asyncio.CancelledError):
            out.append(await s)
    return out


@requires_certs
@_TRANSPORTS
@_DRAFT
@_SLICED
async def test_sub_media_joins_at_the_group_head(monkeypatch, tmp_path, lanes,
                                                 fills, use_quic, draft,
                                                 slice_ms):
    data = _ffmpeg_mpeg2(tmp_path / 'in.ts', seconds=_SECONDS)
    port = _port(20 * slice_ms, draft, use_quic)
    ns = f'fill/{port}'
    monkeypatch.setattr(relay, '_active_rules', [relay._active_rule(ns)])
    url = _url(port, use_quic)
    srv, handle = await _serve(port, use_quic, draft)
    monkeypatch.setattr(relay, '_hold_until', None)
    relay._begin_startup_hold(relay.STARTUP_HOLD_S)
    early, late = tmp_path / 'early.ts', tmp_path / 'late.ts'
    try:
        t0 = time.monotonic()
        pub_args = _argv(monkeypatch, 'pub_media', url, '-k', '--draft',
                         str(draft), '-N', ns, '--stats', '0', '--msfts',
                         '--msfts-subgroup-ms', str(slice_ms),
                         '--ts', _paced_fifo(tmp_path, data, _SECONDS))
        pub = asyncio.ensure_future(pub_media.run(pub_args))
        subs = [asyncio.ensure_future(_sub(monkeypatch, url, draft, ns, out,
                                           t0 + at))
                for out, at in ((early, 0.0), (late, _LATE_S))]
        await _wait(pub, subs)
    finally:
        await _stop(srv, handle)
    # (a) Joined during group 0: the input from its first packet.
    got = early.read_bytes()
    assert got, "no objects delivered"
    assert got == data
    first = lanes[str(early)]
    assert first[0][1:] == (0, 0)
    # (b) Joined later: from the head of the group open at its SUBSCRIBE,
    # every packet to the end.
    frames = lanes[str(late)]
    assert frames, "no objects delivered"
    g = frames[0][1]
    assert frames[0][2] == 0 and g >= 1
    assert any(end is not None and end[0] == g for end in fills), (fills, g)
    run = _run_of(late.read_bytes())
    assert run and data.endswith(run)
    seq = [f[1:] for f in frames]
    assert seq == sorted(set(seq))
    t_sub = t0 + _LATE_S
    print(f"\nd{draft} {'quic' if use_quic else 'wt'}: first object "
          f"{(first[0][0] - t0) * 1000:.0f} ms after start (a), "
          f"{(frames[0][0] - t_sub) * 1000:.0f} ms after its start (b), "
          f"group {g} of {seq[-1][0]}")


def _ffmpeg_tone(path, freq, seconds):
    """_ffmpeg_mpeg2's shape with its own tone and picture: two inputs
    whose bytes differ."""
    if shutil.which('ffmpeg') is None:
        pytest.skip('ffmpeg not installed')
    subprocess.run(
        ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y', '-f', 'lavfi',
         '-i', f'testsrc=size=320x180:rate=25:duration={seconds}', '-f',
         'lavfi', '-i', f'sine=f={freq}:sample_rate=48000:duration={seconds}',
         '-c:v', 'mpeg2video', '-b:v', '1500k', '-maxrate', '1500k',
         '-minrate', '1500k', '-bufsize', '1000k', '-g', '25', '-bf', '0',
         '-c:a', 'mp2', '-b:a', '192k', '-muxrate', '2000000',
         '-mpegts_service_id', '1', '-pat_period', '0.1', '-pcr_period', '20',
         '-f', 'mpegts', str(path)], check=True)
    return path.read_bytes()


@requires_certs
@_TRANSPORTS
@_DRAFT
async def test_two_tracks_fill_on_one_session(monkeypatch, tmp_path, fills,
                                              use_quic, draft):
    """Two MSFTS tracks joined late on one session each fill from their own
    group head, each from its own input; one is played out, on the clock
    of its own live objects."""
    port = _port(10, draft, use_quic)
    url = _url(port, use_quic)
    inputs = {name: _ffmpeg_tone(tmp_path / f'{name}.ts', freq, _SECONDS)
              for name, freq in (('a', 440), ('b', 1000))}
    assert inputs['a'][:200 * P] != inputs['b'][:200 * P]
    nss = {name: f'fill2/{port}/{name}' for name in inputs}
    monkeypatch.setattr(relay, '_active_rules',
                        [relay._active_rule(ns) for ns in nss.values()])
    srv, handle = await _serve(port, use_quic, draft)
    monkeypatch.setattr(relay, '_hold_until', None)
    relay._begin_startup_hold(relay.STARTUP_HOLD_S)
    got = {name: [] for name in inputs}
    player = TsPlayout(300)
    pubs = []
    try:
        for name, data in inputs.items():
            (tmp_path / name).mkdir()
            args = _argv(monkeypatch, 'pub_media', url, '-k', '--draft',
                         str(draft), '-N', nss[name], '--stats', '0',
                         '--msfts', '--msfts-track', 'feed', '--ts',
                         _paced_fifo(tmp_path / name, data, _SECONDS))
            pubs.append(asyncio.ensure_future(pub_media.run(args)))
        await asyncio.sleep(_LATE_S)
        client = MOQTClient('localhost', port, path='/', use_quic=use_quic,
                            verify_tls=False, supported_drafts=draft)
        async with client.connect() as session:
            await session.client_session_init()
            tracks = []
            for name in inputs:
                def on_frame(f, g, o, _n=name):
                    got[_n].append((g, o, bytes(f.payload)))
                    if _n == 'b':
                        player.push(f.payload, time.monotonic_ns(), g, o,
                                    src=f.src, at=f.at_ns)
                t = MsftsTrackSubscriber(session, nss[name], 'feed',
                                         fill=True, on_frame=on_frame)
                if name == 'b':
                    t.playout, t.fill_limit_s = True, 0.3
                    player.live_pcr = lambda t=t: t.live_pcr
                await t.subscribe()
                tracks.append(t)
            await asyncio.wait_for(asyncio.gather(*pubs), _SECONDS + 20)
            await asyncio.sleep(0.5)
            for t in tracks:
                t.flush()
            session.close()
    finally:
        for p in pubs:
            p.cancel()
        await _stop(srv, handle)
    assert len([e for e in fills if e is not None]) == 2
    for name, data in inputs.items():
        objs = got[name]
        assert objs, f"no objects delivered on {name}"
        g, o, _ = objs[0]
        assert o == 0 and g >= 1, (name, g, o)
        locs = [(g, o) for g, o, _ in objs]
        assert locs == sorted(set(locs))
        run = b''.join(p for *_, p in objs)
        assert data.endswith(run), name
    for t in tracks:
        assert t.filled > 0 and t.fill_late == 0
    raw, at, _pid = tracks[1].live_pcr
    # It follows what comes after a little.
    assert abs(player.pcr_wall_ns(raw) - at) < 100_000_000


@requires_certs
@_TRANSPORTS
@pytest.mark.parametrize('draft', [18, 22])
async def test_a_join_mid_group_keeps_its_playout_delay(
        monkeypatch, capsys, tmp_path, use_quic, draft):
    """--ts-playout 300, joined half a group in: the group's head goes out
    at once, and what follows 300 ms after it arrives."""
    data = _ffmpeg_mpeg2(tmp_path / 'in.ts', seconds=_SECONDS)
    port = _port(60, draft, use_quic)
    ns = f'catchup/{port}'
    monkeypatch.setattr(relay, '_active_rules', [relay._active_rule(ns)])
    url = _url(port, use_quic)
    srv, handle = await _serve(port, use_quic, draft)
    monkeypatch.setattr(relay, '_hold_until', None)
    relay._begin_startup_hold(relay.STARTUP_HOLD_S)
    out, log = tmp_path / 'out.ts', tmp_path / 'arrival.jsonl'
    try:
        pub_args = _argv(monkeypatch, 'pub_media', url, '-k', '--draft',
                         str(draft), '-N', ns, '--stats', '0', '--msfts',
                         '--ts', _paced_fifo(tmp_path, data, _SECONDS))
        pub = asyncio.ensure_future(pub_media.run(pub_args))
        await asyncio.sleep(_LATE_S)
        args = _argv(monkeypatch, 'sub_media', url, '-k', '--draft',
                     str(draft), '-N', ns, '--ts-out', str(out),
                     '--ts-playout', '300', '--arrival-log', str(log),
                     '-t', '30')
        sub = asyncio.ensure_future(sub_media.run(args))
        await _wait(pub, [sub])
    finally:
        await _stop(srv, handle)
    rows = [json.loads(ln) for ln in log.read_text().splitlines()]
    objs = [r for r in rows if r.get('event') == 'output']
    assert objs[0]['object'] == 0 and objs[0]['src'] == 'fetch', objs[:1]
    pcrs = [r for r in rows if 'pcr' in r]
    head = [r for r in pcrs if r['src'] == 'fetch']
    live = [r for r in pcrs if r['src'] == 'live']
    assert len(head) > 5 and len(live) > 20
    assert (head[0]['release_ns'] - head[0]['arrival_ns']) / 1e6 < 100
    # Half a group more when the head sets the clock.
    delays = sorted((r['release_ns'] - r['rx_ns']) / 1e6 for r in live)
    assert 200 < delays[len(delays) // 2] < 600, delays
    run = _run_of(out.read_bytes())
    assert run and data.endswith(run)
    err = capsys.readouterr().err
    line = next(ln for ln in err.splitlines() if ln.startswith('  joined: '))
    byte, key = (int(w) for w in re.findall(r'(\d+) ms', line))
    assert byte == key, line
