"""Outage recovery on a direct pub_media -> sub_media session: the grid's
--idle-timeout negotiated on both ends, sub_media --delivery-timeout in
each media SUBSCRIBE and the subgroup reset it asks for, and a listening
sub_media taking back a publisher that redials, or that restarts and
numbers its groups from 0 again, over raw QUIC and WT."""
import argparse
import asyncio
import contextlib
import io
import json
import sys
import threading
import time

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.media import broadcast
from aiomoqt.media.broadcast import (
    FAILOVER, MsftsFeeds, _LocRepair, delivery_timeout_params,
)
from aiomoqt.media.loc import LocTrackSubscriber
from aiomoqt.media.msfts import MsftsTrackSubscriber
from aiomoqt.server import MOQTServer
from aiomoqt.track import SUBGROUP_DELIVERY_TIMEOUT, _Subscription
from aiomoqt.types import MOQTMessageType, StreamResetCode
from aiomoqt.utils import cli
from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._procs import free_udp_port
from aiomoqt.tests.test_delivery_timeout import _Paced, _stall_once
from aiomoqt.tests.test_media_locmaf import clip  # noqa: F401  (fixture)
from aiomoqt.tests.test_msfts import gop_stream
from aiomoqt.tests.test_pub_media_mtt import _paced_fifo
from aiomoqt.tests.test_sub_media_ha import _FakeSession, _no_io, _rx, _Session
from aiomoqt.tools import pub_media, sub_media

_TRANSPORTS = [True, False]
_IDS = ['quic', 'wt']


def _grid(*argv, keepalive=None):
    p = argparse.ArgumentParser()
    cli.add_keepalive(p, default=keepalive)
    return p.parse_args(argv)


# -- --idle-timeout --------------------------------------------------------

@pytest.mark.parametrize('argv, default, want', [
    ([], None, {}),
    (['--idle-timeout', '6'], None,
     {'idle_timeout': 6.0, 'keep_alive_interval': 2.0}),
    (['--idle-timeout', '6'], 10, {'idle_timeout': 6.0,
                                   'keep_alive_interval': 2.0}),
    (['--keepalive', '1', '--idle-timeout', '6'], None,
     {'idle_timeout': 6.0, 'keep_alive_interval': 1.0}),
    (['--idle-timeout', '6', '--keepalive', '1'], None,
     {'idle_timeout': 6.0, 'keep_alive_interval': 1.0}),
    (['--idle-timeout', '6', '--keepalive', '0'], 10,
     {'idle_timeout': 6.0, 'keep_alive_interval': 0.0}),
    ([], 10, {'keep_alive_interval': 10}),
])
def test_idle_timeout_flag(argv, default, want):
    assert cli.transport_kwargs(_grid(*argv, keepalive=default)) == want


@pytest.mark.parametrize('value', ['0', '-1'])
def test_idle_timeout_must_be_positive(value):
    with pytest.raises(SystemExit):
        _grid('--idle-timeout', value)


@pytest.mark.parametrize('tool', [pub_media, sub_media])
def test_media_tools_offer_idle_timeout(monkeypatch, tool):
    monkeypatch.setattr(sys, 'argv', ['x', '--help'])
    out = io.StringIO()
    with pytest.raises(SystemExit), contextlib.redirect_stdout(out):
        tool.parse_args()
    text = ' '.join(out.getvalue().split())
    assert '--idle-timeout SECONDS' in text
    assert 'idle/16' in text


@requires_certs
@pytest.mark.parametrize('use_quic', _TRANSPORTS, ids=_IDS)
async def test_idle_timeout_is_negotiated_on_both_ends(use_quic):
    """Both ends from the grid flags: each sees the other's
    max_idle_timeout, and the keep-alive default follows."""
    kw = cli.transport_kwargs(_grid('--idle-timeout', '4'))
    port = free_udp_port()
    server = MOQTServer(host='localhost', port=port, certificate=CERT,
                        private_key=KEY, path='/', use_quic=use_quic,
                        supported_drafts=18, **kw)
    accepted = []
    server.register_session_handler(accepted.append)
    handle = await server.serve()
    try:
        client = MOQTClient('localhost', port, path='/', use_quic=use_quic,
                            verify_tls=False, supported_drafts=18, **kw)
        async with client.connect() as session:
            await session.client_session_init()
            for _ in range(100):
                if accepted:
                    break
                await asyncio.sleep(0.01)
            assert accepted
            assert session.peer_transport_parameters[
                'max_idle_timeout'] == 4000
            assert accepted[0].peer_transport_parameters[
                'max_idle_timeout'] == 4000
            assert client.keep_alive_interval == pytest.approx(4 / 3)
            if use_quic:
                assert client.effective_configuration.idle_timeout == 4
    finally:
        handle.close()


# -- --delivery-timeout ----------------------------------------------------

class _Draft:
    def __init__(self, draft):
        self.negotiated_draft = draft


@pytest.mark.parametrize('draft, want', [
    (16, {0x02: 150}),
    (18, {0x02: 150, 0x06: 150}),
    (20, {0x02: 150, 0x06: 150}),
    (22, {0x02: 150, 0x06: 150}),
])
def test_delivery_timeout_params_per_draft(draft, want):
    assert delivery_timeout_params(_Draft(draft), 150) == want
    assert delivery_timeout_params(_Draft(draft), 0) == {}


@pytest.mark.parametrize('flags, want', [
    ([], (0, 0)),
    (['--delivery-timeout', '250'], (250, 250)),
    (['--delivery-timeout', '0', '--playout-deadline', '250'], (0, 250)),
    (['--playout-deadline', '250'], (0, 250)),
    (['--delivery-timeout', '250', '--playout-deadline', '100'], (250, 100)),
])
def test_sub_media_delivery_timeout_and_deadline(monkeypatch, flags, want):
    monkeypatch.setattr(sys, 'argv', ['sub_media', '-Q', '-p', '4433',
                                      *flags])
    args = sub_media.parse_args()
    assert (args.delivery_timeout, args.playout_deadline) == want


@pytest.mark.parametrize('flags, want', [
    ([], 'stop'), (['--on-done', 'resubscribe'], 'resubscribe')])
def test_sub_media_on_done(monkeypatch, flags, want):
    monkeypatch.setattr(sys, 'argv', ['sub_media', 'moqt://h:1', *flags])
    assert sub_media.parse_args().on_done == want


@pytest.mark.parametrize('flags, err', [
    (['-Q', '-p', '4433', '--on-done', 'resubscribe'], 'takes one relay'),
    (['moqt://a:1', 'moqt://b:1', '--ha', 'merge', '--on-done', 'resubscribe'],
     'takes one relay'),
    (['moqt://h:1', '--on-done', 'reconnect'], 'invalid choice'),
    (['moqt://h:1', '--resubscribe'], 'unrecognized arguments')])
def test_sub_media_on_done_rejects(monkeypatch, capsys, flags, err):
    monkeypatch.setattr(sys, 'argv', ['sub_media', *flags])
    with pytest.raises(SystemExit):
        sub_media.parse_args()
    assert err in capsys.readouterr().err


@pytest.mark.parametrize('flags', [['--delivery-timeout', '-1'],
                                   ['--playout-deadline', '-1'],
                                   ['--deadline', '250'],
                                   ['--delivery-timeout', 'x']])
def test_sub_media_delivery_timeout_rejects(monkeypatch, flags):
    monkeypatch.setattr(sys, 'argv', ['sub_media', '-Q', '-p', '4433',
                                      *flags])
    with pytest.raises(SystemExit):
        sub_media.parse_args()


@requires_certs
@pytest.mark.parametrize('use_quic', _TRANSPORTS, ids=_IDS)
async def test_subscriber_timeout_resets_stalled_subgroups(use_quic):
    """Video and audio on one session, each subscribed with the
    parameters sub_media sends: a stall past D resets their subgroups
    with DELIVERY_TIMEOUT, and production after it still arrives."""
    port = free_udp_port()
    server = MOQTServer(host='localhost', port=port, certificate=CERT,
                        private_key=KEY, path='/', use_quic=use_quic,
                        supported_drafts=18)
    rx = {}

    async def on_publish_namespace(session, msg):
        rx['session'] = session
        session.publish_namespace_ok(msg)
    server.register_handler(MOQTMessageType.PUBLISH_NAMESPACE,
                            on_publish_namespace)
    handle = await server.serve()
    names = ('video', 'audio')
    got = {n: [] for n in names}
    resets = {n: [] for n in names}
    try:
        client = MOQTClient('localhost', port, path='/', use_quic=use_quic,
                            verify_tls=False, supported_drafts=18)
        async with client.connect() as session:
            await session.client_session_init()
            tracks = [_Paced(session, 'outage', n, object_size=50)
                      for n in names]
            for t in tracks:
                t.attach()
            await session.publish_namespace(namespace='outage',
                                            wait_response=True)
            _stall_once(session, after=12, seconds=0.4)
            sub = rx['session']
            for name in names:
                def on_object(obj, _n, _t, group_id, *_, name=name):
                    if obj.payload:
                        got[name].append((group_id, obj.object_id))
                ok = await sub.subscribe(
                    'outage', name, forward=1,
                    parameters=delivery_timeout_params(sub, 100),
                    on_object=on_object, wait_response=True)
                sub.register_stream_end_handler(
                    ok.track_alias,
                    lambda g, s, clean, reset_code, name=name:
                        resets[name].append((g, clean, reset_code)))
            timeouts = [(s.object_timeout, s.subgroup_timeout)
                        for t in tracks for s in t._subs]
            for _ in range(300):
                if all(g and g[-1][0] == 5 for g in got.values()):
                    break
                await asyncio.sleep(0.02)
    finally:
        handle.close()
    assert timeouts == [(100, 100), (100, 100)]
    for name in names:
        cut = [g for g, clean, code in resets[name]
               if not clean and code == StreamResetCode.DELIVERY_TIMEOUT]
        assert cut, (name, resets[name])
        assert got[name] and max(g for g, _ in got[name]) == 5, name


# -- sub_media -Q/-W with a returning publisher ----------------------------

def _argv(monkeypatch, tool, *argv):
    monkeypatch.setattr(sys, 'argv', [tool, *argv])
    return (pub_media if tool == 'pub_media' else sub_media).parse_args()


@requires_certs
@pytest.mark.parametrize('use_quic', _TRANSPORTS, ids=_IDS)
async def test_listener_takes_back_a_redialing_publisher(
        clip, monkeypatch, capsys, use_quic):  # noqa: F811
    """The publisher's session is closed mid-run; pub_media --reconnect
    redials, sub_media subscribes again through the new session and the
    analysis goes on, objects flowing on both tracks after it. Each
    SUBSCRIBE carries sub_media's --delivery-timeout."""
    pytest.importorskip('av')
    sessions = []
    listening = asyncio.Event()

    class _Server(MOQTServer):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.register_session_handler(sessions.append)

        async def _up(self, serving):
            handle = await serving
            listening.set()
            return handle

        def serve(self):
            return self._up(super().serve())
    monkeypatch.setattr(sub_media, 'MOQTServer', _Server)
    asked = []
    take = _Subscription.take_timeouts

    def spy(self, params, prof):
        if params and 0x02 in params:
            asked.append((params.get(0x02),
                          params.get(SUBGROUP_DELIVERY_TIMEOUT)))
        return take(self, params, prof)
    monkeypatch.setattr(_Subscription, 'take_timeouts', spy)
    arrivals = []
    on_arrival = sub_media.MediaAnalysis.on_arrival

    def seen(self, name, *a):
        arrivals.append((time.monotonic(), name))
        return on_arrival(self, name, *a)
    monkeypatch.setattr(sub_media.MediaAnalysis, 'on_arrival', seen)

    port = free_udp_port()
    ns = f'outage/{port}'
    sub_args = _argv(monkeypatch, 'sub_media', '-Q' if use_quic else '-W',
                     '-p', str(port), '--bind', 'localhost', '--cert', CERT,
                     '--key', KEY, '--draft', '18', '-N', ns, '--analyze',
                     '-t', '7', '-i', '1', '--delivery-timeout', '400')
    url = f"{'moqt' if use_quic else 'https'}://localhost:{port}/"
    pub_args = _argv(monkeypatch, 'pub_media', url, '-k', '--pub-ns',
                     '--draft', '18', '-N', ns, '--mp4', clip, '--loop',
                     '--stats', '0', '--catalog-interval', '0.5',
                     '--reconnect')
    sub = asyncio.create_task(sub_media.run(sub_args))
    pub = None
    try:
        await asyncio.wait_for(listening.wait(), 10)
        pub = asyncio.create_task(pub_media.run(pub_args))
        for _ in range(200):
            if arrivals and time.monotonic() - arrivals[0][0] > 1.0:
                break
            await asyncio.sleep(0.02)
        assert arrivals, 'nothing delivered before the close'
        sessions[0].close()
        cut = time.monotonic()
        rc = await asyncio.wait_for(sub, 30)
    finally:
        for task in (sub, pub):
            if task is not None and not task.done():
                task.cancel()
        if pub is not None:
            await asyncio.gather(pub, return_exceptions=True)
    err = capsys.readouterr().err
    assert rc == 0, err
    assert len(sessions) >= 2
    assert 'publisher back: draft-18 (reconnect 1)' in err
    assert 'publisher: 1 reconnects' in err
    after = {name for t, name in arrivals if t > cut + 0.5}
    assert after == {'video', 'audio'}, after
    # Video and audio, on each session.
    assert len(asked) >= 4 and set(asked) == {(400, 400)}, asked


# -- a listener's publisher that restarts, no I/O ----------------------------

_KINDS = ['msfts', 'loc', 'loc-deadline']


async def _listener(monkeypatch, kind, restarts=True):
    """MsftsFeeds as sub_media -Q/-W has it, its one publisher `p` up:
    the track an MsftsTrackSubscriber, or a LOC track's _LocRepair with
    or without a deadline. Also the (group, object) of each frame out."""
    _no_io(monkeypatch)
    feeds = MsftsFeeds(FAILOVER, ['p'], publisher_restarts=restarts)
    feeds._first.set_result(None)
    got = []

    def on_frame(_frame, g, o):
        got.append((g, o))
    if kind == 'msfts':
        feeds.track = MsftsTrackSubscriber(_FakeSession(), 'ns', 't',
                                           on_frame=on_frame)
    else:
        loc = LocTrackSubscriber(_FakeSession(), 'ns', 't',
                                 on_frame=on_frame)
        feeds.track = _LocRepair(loc, 0.0,
                                 0.5 if kind == 'loc-deadline' else 0.0)
    feeds.up('p', _Session())
    await asyncio.sleep(0)
    return feeds, got


def _groups(feeds, groups, n=3):
    """Objects 0 to n - 1 of each of `groups` from `p`, each group's
    stream ending after them."""
    f = feeds.feeds['p']
    for g in groups:
        for o in range(n):
            _rx(feeds, 'p', g, o)
        feeds._stream_ended(f, f.sub, g, 0, True, 0)


async def _back(feeds):
    """`p`'s session closes and a new one comes up."""
    feeds.down('p')
    feeds.up('p', _Session())
    await asyncio.sleep(0)


def _locs(groups, n=3):
    return [(g, o) for g in groups for o in range(n)]


@pytest.mark.parametrize('kind', _KINDS)
async def test_a_returning_publisher_below_the_track_restarts_it(
        monkeypatch, caplog, kind):
    """The returning publisher's first object is in a group below the
    newest taken: the track starts over there and goes on in order."""
    feeds, got = await _listener(monkeypatch, kind)
    _groups(feeds, range(12))
    await _back(feeds)
    with caplog.at_level('INFO', logger='aiomoqt.media.broadcast'):
        _groups(feeds, range(3))
        _groups(feeds, [3])
    assert feeds.restarts == 1
    assert got == _locs(range(12)) + _locs(range(4))
    lines = [r.getMessage() for r in caplog.records
             if 'restarted' in r.getMessage()]
    assert lines == ['MEDIA: publisher restarted at group 0 below '
                     'group 11 track=t']


@pytest.mark.parametrize('kind', _KINDS)
async def test_a_returning_publisher_that_goes_on_keeps_the_track(
        monkeypatch, kind):
    """Its first object goes on from the newest group: no restart, and an
    old object after it is still dropped."""
    feeds, got = await _listener(monkeypatch, kind)
    _groups(feeds, range(12))
    await _back(feeds)
    _groups(feeds, [12])
    _groups(feeds, [0, 6])
    _groups(feeds, [13])
    assert feeds.restarts == 0
    assert got == _locs(range(14))


@pytest.mark.parametrize('kind', _KINDS)
async def test_without_the_option_a_restart_is_dropped(monkeypatch, kind):
    feeds, got = await _listener(monkeypatch, kind, restarts=False)
    _groups(feeds, range(12))
    await _back(feeds)
    _groups(feeds, range(3))
    assert feeds.restarts == 0
    assert got == _locs(range(12))


@pytest.mark.parametrize('kind', _KINDS)
async def test_old_objects_from_a_publisher_that_stayed_are_dropped(
        monkeypatch, kind):
    feeds, got = await _listener(monkeypatch, kind)
    _groups(feeds, range(12))
    _groups(feeds, [0, 6])
    _groups(feeds, [12])
    assert feeds.restarts == 0
    assert got == _locs(range(13))


@pytest.mark.parametrize('retry', [True, False], ids=['retry', 'redial'])
async def test_a_refused_subscription_is_asked_again_while_the_session_is_up(
        monkeypatch, retry):
    """retry_refused: a refused subscription is asked again through the
    same session, the waits doubling up to the cap, until that session
    closes. Without it, on_lost() re-dials and nothing is retried."""
    monkeypatch.setattr(broadcast, 'RETRY_FIRST_S', 0.02)
    monkeypatch.setattr(broadcast, 'RETRY_MAX_S', 0.05)
    loop = asyncio.get_running_loop()
    asked = []

    def subscribe(self, f):
        asked.append(loop.time())
        self._refused(f, f.session, RuntimeError('track not published'))
    monkeypatch.setattr(MsftsFeeds, '_subscribe', subscribe)
    feeds = MsftsFeeds(FAILOVER, ['p'], retry_refused=retry)
    feeds._first.set_result(None)
    feeds.track = MsftsTrackSubscriber(_FakeSession(), 'ns', 't')
    lost = []
    feeds.on_lost = lost.append
    feeds.up('p', _FakeSession())
    await asyncio.sleep(0.25)
    if not retry:
        assert len(asked) == 1 and lost == ['p']
        return
    assert not lost
    gaps = [b - a for a, b in zip(asked, asked[1:])]
    assert len(gaps) >= 4, gaps
    for gap, want in zip(gaps, (0.02, 0.04, 0.05, 0.05)):
        assert want * 0.9 <= gap < want + 0.06, gaps
    feeds.down('p')
    n = len(asked)
    await asyncio.sleep(0.15)
    assert len(asked) == n


# -- sub_media -Q/-W with a restarted publisher -----------------------------

def _listening(monkeypatch):
    """Set once sub_media's server listens."""
    listening = asyncio.Event()

    class _Server(MOQTServer):
        async def _up(self, serving):
            handle = await serving
            listening.set()
            return handle

        def serve(self):
            return self._up(super().serve())
    monkeypatch.setattr(sub_media, 'MOQTServer', _Server)
    return listening


def _spy_restarts(monkeypatch):
    """When the first object a returning publisher brings arrived, and
    the tracks restarted."""
    back, restarted = [], []
    on_object = MsftsFeeds._on_object
    restart = MsftsFeeds._restart

    def seen(self, f, *a):
        if f.ups > 1 and not back:
            back.append(time.monotonic())
        return on_object(self, f, *a)

    def spy(self, f, gid, oid):
        restarted.append(self.track.trackname)
        return restart(self, f, gid, oid)
    monkeypatch.setattr(MsftsFeeds, '_on_object', seen)
    monkeypatch.setattr(MsftsFeeds, '_restart', spy)
    return back, restarted


def _check_restart(out, back, cut, name):
    """`out` (time, group, object) of a track: delivered from the new
    run's first object on, in order, the first within 2 s."""
    assert back, 'nothing from the new run'
    before = [(g, o) for t, g, o in out if t < cut]
    after = [(t, g, o) for t, g, o in out if t >= back[0]]
    assert before and after, name
    assert after[0][0] - back[0] < 2.0, (name, after[0][0] - back[0])
    locs = [(g, o) for _t, g, o in after]
    assert locs == sorted(set(locs)), (name, locs)
    assert locs[0][0] < max(before)[0], (name, locs[0], max(before))


async def _restart_publisher(sub, pub_args, ready, run_s):
    """pub_media from `pub_args()` until `ready()` holds for `run_s`,
    then cancelled, and a new run a second later; sub_media's exit code
    and when the first run ended."""
    pub = None
    try:
        pub = asyncio.create_task(pub_media.run(pub_args()))
        t0 = None
        for _ in range(int((run_s + 10) / 0.02)):
            if t0 is None and ready():
                t0 = time.monotonic()
            if t0 is not None and time.monotonic() - t0 > run_s:
                break
            await asyncio.sleep(0.02)
        assert t0 is not None, 'nothing delivered before the restart'
        pub.cancel()
        await asyncio.gather(pub, return_exceptions=True)
        cut = time.monotonic()
        await asyncio.sleep(1.0)
        pub = asyncio.create_task(pub_media.run(pub_args()))
        return await asyncio.wait_for(sub, 30), cut
    finally:
        for task in (sub, pub):
            if task is not None and not task.done():
                task.cancel()
        if pub is not None:
            await asyncio.gather(pub, return_exceptions=True)


@requires_certs
@pytest.mark.parametrize('use_quic', _TRANSPORTS, ids=_IDS)
async def test_listener_takes_a_restarted_publisher_from_its_first_object(
        clip, monkeypatch, capsys, use_quic):  # noqa: F811
    """pub_media is stopped after more than 8 audio groups and a new run
    numbers its groups from 0 again: video and audio are delivered from
    its first object on, in order, nothing of the first run after."""
    pytest.importorskip('av')
    listening = _listening(monkeypatch)
    back, restarted = _spy_restarts(monkeypatch)
    out = {'video': [], 'audio': []}
    on_arrival = sub_media.MediaAnalysis.on_arrival

    def seen(self, name, msg, recv_us, group_id, *a):
        out[name].append((time.monotonic(), group_id, msg.object_id))
        return on_arrival(self, name, msg, recv_us, group_id, *a)
    monkeypatch.setattr(sub_media.MediaAnalysis, 'on_arrival', seen)
    port = free_udp_port()
    ns = f'restart/{port}'
    sub_args = _argv(monkeypatch, 'sub_media', '-Q' if use_quic else '-W',
                     '-p', str(port), '--bind', 'localhost', '--cert', CERT,
                     '--key', KEY, '--draft', '18', '-N', ns, '--analyze',
                     '-t', '7', '-i', '1', '--delivery-timeout', '400')
    url = f"{'moqt' if use_quic else 'https'}://localhost:{port}/"

    def pub_args():
        return _argv(monkeypatch, 'pub_media', url, '-k', '--pub-ns',
                     '--draft', '18', '-N', ns, '--mp4', clip, '--loop',
                     '--stats', '0', '--reconnect')
    sub = asyncio.create_task(sub_media.run(sub_args))
    await asyncio.wait_for(listening.wait(), 10)
    # 3.5 s: some 16 audio groups of 10 frames, 4 one-second video ones.
    rc, cut = await _restart_publisher(
        sub, pub_args, lambda: out['video'] and out['audio'], 3.5)
    err = capsys.readouterr().err
    assert rc == 0, err
    assert 'publisher back: draft-18 (reconnect 1)' in err
    assert 'publisher: 1 reconnects' in err
    for name, got in out.items():
        _check_restart(got, back, cut, name)
    assert sorted(restarted) == ['audio', 'video']


@requires_certs
async def test_listener_takes_a_restarted_ts_publisher(monkeypatch, capsys,
                                                       tmp_path):
    """The same for an mpeg2ts track played out on its PCR: the new
    run's packets are on time, its PCR start is one discontinuity. The
    new run publishes the track only once its PSI comes, 1.5 s after it
    starts: the subscription refused before is asked again."""
    listening = _listening(monkeypatch)
    back, restarted = _spy_restarts(monkeypatch)
    refused = []
    on_refused = MsftsFeeds._refused

    def spy(self, f, session, err):
        refused.append(time.monotonic())
        return on_refused(self, f, session, err)
    monkeypatch.setattr(MsftsFeeds, '_refused', spy)
    frames = []
    on_frame = sub_media._TsLane.on_frame

    def seen(self, name, frame, group_id, object_id):
        frames.append((time.monotonic(), group_id, object_id))
        return on_frame(self, name, frame, group_id, object_id)
    monkeypatch.setattr(sub_media._TsLane, 'on_frame', seen)
    # 0.2 s groups for 6 s.
    data, _ = gop_stream(30, frames=5, lead=False)
    port = free_udp_port()
    ns = f'restart/{port}'
    sub_args = _argv(monkeypatch, 'sub_media', '-Q', '-p', str(port),
                     '--bind', 'localhost', '--cert', CERT, '--key', KEY,
                     '--draft', '18', '-N', ns, '--ts-out',
                     str(tmp_path / 'out.ts'), '--ts-playout', '300',
                     '--analyze', '-i', '1', '-t', '8')
    runs = []
    psi = []
    go = threading.Event()

    def start():
        psi.append(time.monotonic())
        go.set()

    def pub_args():
        d = tmp_path / f'run{len(runs)}'
        d.mkdir()
        runs.append(d)
        if len(runs) > 1:
            asyncio.get_running_loop().call_later(1.5, start)
        return _argv(monkeypatch, 'pub_media', f'moqt://localhost:{port}/',
                     '-k', '--pub-ns', '--draft', '18', '-N', ns, '--ts',
                     _paced_fifo(d, data, 6.0, go if len(runs) > 1 else None),
                     '--msfts', '--stats', '0', '--reconnect')
    sub = asyncio.create_task(sub_media.run(sub_args))
    await asyncio.wait_for(listening.wait(), 10)
    rc, cut = await _restart_publisher(sub, pub_args, lambda: frames, 2.5)
    cap = capsys.readouterr()
    assert rc == 0, cap.err
    assert 'publisher: 1 reconnects' in cap.err
    assert psi and [t for t in refused if cut < t < psi[0]], refused
    _check_restart(frames, back, cut, 'program-1')
    assert restarted == ['program-1']
    first = next(t for t, _g, _o in frames if t > psi[0])
    assert first - psi[0] < 3.0, first - psi[0]
    summary = [json.loads(ln) for ln in cap.out.splitlines()
               if ln.startswith('{')][-1]
    assert summary['type'] == 'summary' and summary['reconnects'] == 1
    assert summary['playout']['late'] == 0, summary['playout']
    assert summary['pcr']['discontinuities'] == 1, summary['pcr']
