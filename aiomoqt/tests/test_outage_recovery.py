"""Outage recovery on a direct pub_media -> sub_media session: the grid's
--idle-timeout negotiated on both ends, sub_media --delivery-timeout in
each media SUBSCRIBE and the subgroup reset it asks for, and a listening
sub_media taking back a publisher that redials, over raw QUIC and WT."""
import argparse
import asyncio
import contextlib
import io
import sys
import time

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.media.broadcast import delivery_timeout_params
from aiomoqt.server import MOQTServer
from aiomoqt.track import SUBGROUP_DELIVERY_TIMEOUT, _Subscription
from aiomoqt.types import MOQTMessageType, StreamResetCode
from aiomoqt.utils import cli
from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._procs import free_udp_port
from aiomoqt.tests.test_delivery_timeout import _Paced, _stall_once
from aiomoqt.tests.test_media_locmaf import clip  # noqa: F401  (fixture)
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
    assert '--idle-timeout SEC' in text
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
    (['--delivery-timeout', '0', '--deadline', '250'], (0, 250)),
    (['--deadline', '250'], (0, 250)),
    (['--delivery-timeout', '250', '--deadline', '100'], (250, 100)),
])
def test_sub_media_delivery_timeout_and_deadline(monkeypatch, flags, want):
    monkeypatch.setattr(sys, 'argv', ['sub_media', '-Q', '-p', '4433',
                                      *flags])
    args = sub_media.parse_args()
    assert (args.delivery_timeout, args.deadline) == want


@pytest.mark.parametrize('flags', [['--delivery-timeout', '-1'],
                                   ['--deadline', '-1'],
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
