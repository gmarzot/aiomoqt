"""pub_media --msfts started together with a live TS input, no warm-up,
its track named by the PSI or by --msfts-track: the subscriber's --ts-out
is the input byte for byte from its first packet dialing a listening
sub_media, and every packet from the first reaches aiomoqt-relay with
--active-tracks, over raw QUIC and WebTransport."""
import asyncio
import contextlib
import time

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.server import MOQTServer
from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests.test_msfts import P, _ffmpeg_mpeg2
from aiomoqt.tests.test_pub_media_frindell import _argv
from aiomoqt.tests.test_pub_media_mtt import _paced_fifo
from aiomoqt.tests.test_pub_media_service import _serve, _stop, _url
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.tools import pub_media, sub_media
from aiomoqt.track import TrackState

_PORT = 38400
_SECONDS = 3
_TRANSPORTS = pytest.mark.parametrize('use_quic', [True, False],
                                      ids=['quic', 'wt'])
_DRAFTS = pytest.mark.parametrize('draft', [18, 22])
_NAMED = pytest.mark.parametrize('named', [False, True],
                                 ids=['psi-name', 'msfts-track'])
_SLICED = pytest.mark.parametrize('slice_ms', [0, 1],
                                  ids=['groups', 'slices'])


def _name_argv(named):
    """pub_media's naming flags and the track name they give."""
    return (['--msfts-track', 'feed'], 'feed') if named else ([], 'program-1')


@pytest.fixture
def first_frame(monkeypatch):
    """Monotonic time of the first object sub_media's TS lane takes.
    Frames that come before the lane starts wait for it: sub_media starts
    its lane after its subscriptions, and an object can arrive first."""
    seen = []
    on_frame, start = sub_media._TsLane.on_frame, sub_media._TsLane.start
    early = []

    def frame_spy(self, name, frame, group_id, object_id):
        if not seen:
            seen.append(time.monotonic())
        if self.name is None:
            early.append((name, frame, group_id, object_id))
            return
        on_frame(self, name, frame, group_id, object_id)

    def start_spy(self, *a, **kw):
        start(self, *a, **kw)
        for args in early:
            on_frame(self, *args)
        early.clear()
    monkeypatch.setattr(sub_media._TsLane, 'on_frame', frame_spy)
    monkeypatch.setattr(sub_media._TsLane, 'start', start_spy)
    return seen


async def _publish(args):
    # A listener's close ends the publisher's only session: exit 69.
    with contextlib.suppress(SystemExit):
        await pub_media.run(args)


async def _finish(pub, sub):
    """Wait for pub_media, then end sub_media; sub_media's exit code."""
    try:
        await asyncio.wait_for(pub, _SECONDS + 20)
        await asyncio.sleep(0.5)
    finally:
        sub.cancel()
        pub.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        return await sub


def _check(data, out, t0, first):
    got = out.read_bytes()
    assert got, "no objects delivered"
    assert got == data
    assert first and first[0] - t0 < 1.0, first and first[0] - t0


@requires_certs
@_TRANSPORTS
@_DRAFTS
@_NAMED
@_SLICED
async def test_dialing_a_listening_sub_media(monkeypatch, tmp_path,
                                             first_frame, use_quic, draft,
                                             named, slice_ms):
    data = _ffmpeg_mpeg2(tmp_path / 'in.ts', seconds=_SECONDS)
    port = (_PORT + 20 * slice_ms + 4 * named
            + 2 * [18, 22].index(draft) + (not use_quic))
    listening = asyncio.Event()

    class _Server(MOQTServer):
        async def _up(self, serving):
            handle = await serving
            listening.set()
            return handle

        def serve(self):
            return self._up(super().serve())

        def serve_dual(self):
            return self._up(super().serve_dual())
    monkeypatch.setattr(sub_media, 'MOQTServer', _Server)
    ns = f'first/{port}'
    out = tmp_path / 'out.ts'
    sub_args = _argv(monkeypatch, 'sub_media', '-Q' if use_quic else '-W',
                     '-p', str(port), '--bind', 'localhost', '--cert', CERT,
                     '--key', KEY, '--draft', str(draft), '-N', ns,
                     '--ts-out', str(out), '-t', '30')
    sub = asyncio.ensure_future(sub_media.run(sub_args))
    await asyncio.wait_for(listening.wait(), 10)
    # The input starts with pub_media: the FIFO is paced from its open.
    t0 = time.monotonic()
    pub_args = _argv(monkeypatch, 'pub_media', _url(port, use_quic), '-k',
                     '--pub-ns', '--draft', str(draft), '-N', ns,
                     '--stats', '0', '--msfts', *_name_argv(named)[0],
                     '--msfts-subgroup-ms', str(slice_ms),
                     '--ts', _paced_fifo(tmp_path, data, _SECONDS))
    pub = asyncio.ensure_future(_publish(pub_args))
    await _finish(pub, sub)
    _check(data, out, t0, first_frame)


async def _fetch_first(url, use_quic, draft, ns, name, at):
    """At loop time `at`, the payloads of the track's first two groups
    the relay holds, from a standalone FETCH, in Location order."""
    await asyncio.sleep(at - time.monotonic())
    host, port = 'localhost', int(url.rsplit(':', 1)[1].strip('/'))
    client = MOQTClient(host, port, path='/', use_quic=use_quic,
                        verify_tls=False, supported_drafts=draft)
    got = {}
    async with client.connect() as session:
        await session.client_session_init()
        await asyncio.wait_for(session.fetch(
            ns, name, start_group=0, start_object=0, end_group=1,
            end_object=0, wait_response=True,
            on_object=lambda obj, *_: got.setdefault(
                (obj.group_id, obj.object_id), bytes(obj.payload))), 10)
        n = -1
        while n != len(got):
            n = len(got)
            await asyncio.sleep(0.3)
        session.close()
    return b''.join(got[k] for k in sorted(got))


@requires_certs
@_TRANSPORTS
@_DRAFTS
@_NAMED
async def test_through_a_relay_with_active_tracks(monkeypatch, tmp_path,
                                                  first_frame, use_quic,
                                                  draft, named):
    """Every packet from the first reaches the relay; a subscriber started
    with the publisher joins at its SUBSCRIBE (Largest Object), within the
    first group."""
    data = _ffmpeg_mpeg2(tmp_path / 'in.ts', seconds=_SECONDS)
    port = (_PORT + 10 + 4 * named + 2 * [18, 22].index(draft)
            + (not use_quic))
    flags, name = _name_argv(named)
    # Whether the media track was PUBLISHed when the catalog was built.
    published = []
    catalog = pub_media._MsftsRun.catalog

    def catalog_spy(self):
        if not published:
            published.append(self.track is not None and self.track.state in (
                TrackState.PUBLISHED, TrackState.SUBSCRIBED))
        return catalog(self)
    monkeypatch.setattr(pub_media._MsftsRun, 'catalog', catalog_spy)
    ns = f'first/{port}'
    monkeypatch.setattr(relay, '_active_rules', [relay._active_rule(ns)])
    out = tmp_path / 'out.ts'
    url = _url(port, use_quic)
    srv, handle = await _serve(port, use_quic, draft)
    # The relay's default startup hold: a SUBSCRIBE may come first.
    monkeypatch.setattr(relay, '_hold_until', None)
    relay._begin_startup_hold(relay.STARTUP_HOLD_S)
    try:
        # Publisher, input and subscriber all start at once.
        t0 = time.monotonic()
        pub_args = _argv(monkeypatch, 'pub_media', url, '-k', '--draft',
                         str(draft), '-N', ns, '--stats', '0', '--msfts',
                         *flags, '--ts', _paced_fifo(tmp_path, data, _SECONDS))
        sub_args = _argv(monkeypatch, 'sub_media', url, '-k', '--draft',
                         str(draft), '-N', ns, '--ts-out', str(out),
                         '-t', '30')
        pub = asyncio.ensure_future(pub_media.run(pub_args))
        sub = asyncio.ensure_future(sub_media.run(sub_args))
        fetch = asyncio.ensure_future(_fetch_first(
            url, use_quic, draft, ns, name, t0 + _SECONDS - 0.5))
        await _finish(pub, sub)
        held = await fetch
    finally:
        await _stop(srv, handle)
    assert published == [named]
    # Two whole groups from the first packet: GOPs are a second.
    assert len(held) > len(data) // 2 and data.startswith(held)
    got = out.read_bytes()
    assert first_frame and first_frame[0] - t0 < 1.0
    # The catalog's PAT and PMT, then the source from the join on.
    run = got[2 * P:]
    assert got[1:3] == b'\x40\x00' and run and data.endswith(run)
    assert len(data) - len(run) < 25_000 * 7
