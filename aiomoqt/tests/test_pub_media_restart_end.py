"""pub_media restart continuity and end of broadcast, through relay
processes: a publisher killed and restarted with --initial-group-id
above the old groups keeps sub_media receiving; a clean end publishes
the closing catalog and sub_media exits 0 after the data; catalog Group
IDs start at the wall clock and agree on two relays."""
import asyncio
import contextlib
import json
import signal
import time

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.media import Catalog
from aiomoqt.media.broadcast import MediaSubscriber
from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._procs import free_udp_port, spawn, stop, wait_for
from aiomoqt.tests.test_pub_media_frindell import _argv
from aiomoqt.track import SubscribedTrack

pytestmark = requires_certs

_MATRIX = pytest.mark.parametrize('draft,use_quic', [
    (18, True), (18, False), (22, True), (22, False),
], ids=['d18-quic', 'd18-wt', 'd22-quic', 'd22-wt'])


def _relay(port, log):
    """A relay process; a 2 s idle timeout notices a killed publisher."""
    proc = spawn('moq_interop_relay', '--bind', '127.0.0.1', '--port', port,
                 '--dual', '--cert', CERT, '--key', KEY, '--idle-timeout', 2,
                 log=log)
    wait_for(log, 'Listening on', proc)
    return proc


def _url(port, use_quic):
    return f"{'moqt' if use_quic else 'https'}://127.0.0.1:{port}/"


def _pub(url, draft, ns, log, *argv):
    urls = url if isinstance(url, list) else [url]
    return spawn('pub_media', *urls, '-k', '--draft', draft, '-N', ns,
                 '--stats', '0', '--catalog-interval', '0.5', *argv, log=log)


def _sub(url, draft, ns, log, frames, out):
    return spawn('sub_media', url, '-k', '--draft', draft, '-N', ns,
                 '--frame-log', frames, '--out', out, log=log)


def _groups(path):
    """Audio Group IDs in sub_media's frame log, in arrival order."""
    if not path.exists():
        return []
    out = []
    for ln in path.read_text().splitlines():
        with contextlib.suppress(ValueError):
            rec = json.loads(ln)
            if rec['track'] == 'audio' and rec['object'] == 0:
                out.append(rec['group'])
    return out


async def _until(cond, timeout, *procs):
    deadline = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < deadline, "timed out"
        for p in procs:
            assert p.poll() is None, f"process exited rc={p.returncode}"
        await asyncio.sleep(0.1)


class _Catalogs:
    """The catalog objects through one relay: (group, object) -> JSON."""

    def __init__(self, port, draft, use_quic, ns):
        self.port, self.draft, self.use_quic, self.ns = (
            port, draft, use_quic, ns)
        self.objects = {}

    def _on(self, msg, _size, _recv_us, group, _subgroup):
        if msg.payload:
            self.objects[(group, msg.object_id)] = json.loads(
                bytes(msg.payload))

    async def run(self):
        while True:
            client = MOQTClient('127.0.0.1', self.port, path='/',
                                use_quic=self.use_quic, verify_tls=False,
                                supported_drafts=self.draft)
            async with contextlib.AsyncExitStack() as stack:
                try:
                    s = await stack.enter_async_context(client.connect())
                    await s.client_session_init()
                    await SubscribedTrack(s, self.ns, 'catalog',
                                          on_object=self._on,
                                          ).subscribe(timeout=3)
                    await s.async_closed()
                except Exception:
                    pass
            await asyncio.sleep(0.2)


@_MATRIX
async def test_restart_above_old_groups_keeps_the_subscriber(tmp_path, draft,
                                                            use_quic):
    port = free_udp_port()
    url, ns = _url(port, use_quic), f'restart/{draft}/{int(use_quic)}'
    frames = tmp_path / 'frames.jsonl'
    procs = [_relay(port, tmp_path / 'relay.log')]
    try:
        pub1 = _pub(url, draft, ns, tmp_path / 'pub1.log')
        procs.append(pub1)
        sub = _sub(url, draft, ns, tmp_path / 'sub.log', frames,
                   tmp_path / 'out')
        procs.append(sub)
        await _until(lambda: len(_groups(frames)) >= 5, 20, pub1, sub)
        pub1.kill()
        pub1.wait()
        old = _groups(frames)
        base = max(old) + 1000
        pub2 = _pub(url, draft, ns, tmp_path / 'pub2.log',
                    '--initial-group-id', base)
        procs.append(pub2)
        # 4 s of audio groups: past the relay's idle close of the killed one.
        await _until(lambda: len([g for g in _groups(frames) if g >= base])
                     >= 20, 30, pub2, sub)
        pub2.send_signal(signal.SIGTERM)
        assert await asyncio.to_thread(pub2.wait, 15) == 0
        rc = await asyncio.to_thread(sub.wait, 20)
    finally:
        for p in procs:
            stop(p)
    log = (tmp_path / 'sub.log').read_text()
    assert rc == 0, log
    assert 'broadcast complete' in log
    groups = _groups(frames)
    new = groups[groups.index(base):]
    assert new == list(range(base, base + len(new))), new
    assert max(groups[:groups.index(base)]) < base


@_MATRIX
async def test_clean_end_publishes_the_closing_catalog(tmp_path, draft,
                                                      use_quic):
    port = free_udp_port()
    url, ns = _url(port, use_quic), f'end/{draft}/{int(use_quic)}'
    frames = tmp_path / 'frames.jsonl'
    procs = [_relay(port, tmp_path / 'relay.log')]
    watch = _Catalogs(port, draft, use_quic, ns)
    task = None
    try:
        pub = _pub(url, draft, ns, tmp_path / 'pub.log', '-t', '4')
        procs.append(pub)
        task = asyncio.ensure_future(watch.run())
        sub = _sub(url, draft, ns, tmp_path / 'sub.log', frames,
                   tmp_path / 'out')
        procs.append(sub)
        assert await asyncio.to_thread(pub.wait, 20) == 0
        rc = await asyncio.to_thread(sub.wait, 15)
        await _until(lambda: any(c.get('isComplete')
                                 for c in watch.objects.values()), 5)
    finally:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        for p in procs:
            stop(p)
    log = (tmp_path / 'sub.log').read_text()
    assert rc == 0, log
    assert 'broadcast complete' in log
    assert len(_groups(frames)) >= 10
    at = sorted(watch.objects)
    last = watch.objects[at[-1]]
    assert set(last) == {'version', 'generatedAt', 'isComplete', 'tracks'}
    assert last['isComplete'] is True and last['tracks'] == []
    assert isinstance(last['generatedAt'], int)
    assert last['version'] == watch.objects[at[0]]['version']
    # Its own group, after every other catalog.
    assert at[-1][1] == 0 and at[-1][0] > at[-2][0]
    assert not any(c.get('isComplete') for k, c in watch.objects.items()
                   if k != at[-1])


@pytest.mark.parametrize('draft', [18, 22], ids=['d18', 'd22'])
async def test_catalog_groups_start_at_the_wall_clock_on_both_relays(
        tmp_path, draft):
    ports = [free_udp_port(), free_udp_port()]
    ns = f'wallclock/{draft}'
    procs = [_relay(p, tmp_path / f'relay{i}.log')
             for i, p in enumerate(ports)]
    watches = [_Catalogs(p, draft, True, ns) for p in ports]
    tasks = []
    try:
        t0 = int(time.time() * 1000)
        pub = _pub([_url(p, True) for p in ports], draft, ns,
                   tmp_path / 'pub.log', '-t', '4')
        procs.append(pub)
        t1 = int(time.time() * 1000)
        tasks = [asyncio.ensure_future(w.run()) for w in watches]
        assert await asyncio.to_thread(pub.wait, 20) == 0
        await asyncio.sleep(0.5)
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for p in procs:
            stop(p)
    a, b = (w.objects for w in watches)
    assert len(a) >= 3 and len(b) >= 3, (a.keys(), b.keys())
    for objs in (a, b):
        groups = sorted(g for g, _ in objs)
        # The process starts after t0 and its catalog numbering within
        # seconds of t1; one group per catalog after that.
        assert t0 <= groups[0] <= t1 + 10_000, (t0, groups, t1)
        assert groups == list(range(groups[0], groups[-1] + 1))
    common = a.keys() & b.keys()
    assert len(common) >= 3
    for k in common:
        assert a[k] == b[k], k


def test_initial_group_id_range_and_exclusions(monkeypatch, capsys):
    url = 'moqt://127.0.0.1:4433/'
    assert _argv(monkeypatch, 'pub_media', url).initial_group_id == 0
    top = (1 << 62) - 1
    assert _argv(monkeypatch, 'pub_media', url, '--initial-group-id',
                 str(top)).initial_group_id == top
    for bad in (str(1 << 62), '-1', 'x'):
        with pytest.raises(SystemExit):
            _argv(monkeypatch, 'pub_media', url, '--initial-group-id', bad)
    with pytest.raises(SystemExit):
        _argv(monkeypatch, 'pub_media', url, '--initial-group-id', '5',
              '--mp4', 'x.mp4', '--timestamp-mapping')
    assert _argv(monkeypatch, 'pub_media', url, '--initial-group-id', '5',
                 '--ts', '-', '--msfts',
                 '--timestamp-mapping').initial_group_id == 5


def test_closing_catalog_is_complete_with_no_tracks():
    c = Catalog.closing(1234)
    assert c.to_dict() == {'version': 'draft-02', 'generatedAt': 1234,
                           'isComplete': True, 'tracks': []}
    assert not c.validate()


class _Msg:
    status = None

    def __init__(self, group, payload):
        self.group_id, self.object_id = group, 0
        self.payload = payload.encode()


def test_subscriber_keeps_the_tracks_through_the_closing_catalog():
    seen = []
    sub = MediaSubscriber(None, 'ns', on_catalog=seen.append)
    live = ('{"version": "draft-01", "tracks": [{"name": "audio", '
            '"packaging": "loc", "isLive": true}]}')
    sub._on_catalog_object(_Msg(7, live), 0, 0, 7, 0)
    sub._on_catalog_object(_Msg(8, Catalog.closing(1).to_json()), 0, 0, 8, 0)
    assert sub.catalog.isComplete
    assert [t.name for t in sub.catalog.tracks] == ['audio']
    assert len(seen) == 2 and seen[-1].isComplete


@_MATRIX
async def test_a_late_joiner_gets_the_catalog_by_its_joining_fetch(
        monkeypatch, draft, use_quic):
    """One catalog group only (--catalog-interval 0): the first subscriber's
    joining FETCH, which the relay sends on to the publisher, and a later
    one's both get the catalog at its wall-clock group, relative to the
    Largest the publisher reports."""
    from aiomoqt.tests.test_pub_media_service import _serve, _stop
    from aiomoqt.tests.test_pub_media_service import _until as _wait
    from aiomoqt.tools import moq_interop_relay as relay
    from aiomoqt.tools import pub_media
    port = free_udp_port()
    ns = f'late/{draft}/{int(use_quic)}'
    url = f"{'moqt' if use_quic else 'https'}://localhost:{port}/"
    t0 = int(time.time() * 1000)
    pub_args = _argv(monkeypatch, 'pub_media', url, '-k', '--draft',
                     str(draft), '-N', ns, '--stats', '0', '-t', '6',
                     '--catalog-interval', '0', '--pub-ns')
    srv, handle = await _serve(port, use_quic, draft)
    fetched = {'first': [], 'late': []}
    try:
        pub = asyncio.ensure_future(pub_media.run(pub_args))
        await _wait(lambda: relay._announced or pub.done(), 10)
        clients = []
        for name in ('first', 'late'):
            if name == 'late':
                await asyncio.sleep(1.0)
            client = MOQTClient('localhost', port, path='/',
                                use_quic=use_quic, verify_tls=False,
                                supported_drafts=draft)
            stack = contextlib.AsyncExitStack()
            clients.append(stack)
            s = await stack.enter_async_context(client.connect())
            await s.client_session_init()
            sub = MediaSubscriber(s, ns)
            on_fetch = sub._on_catalog_fetch_object

            def on_fetch(msg, *a, _f=on_fetch, _got=fetched[name]):
                _got.append(msg.group_id)
                _f(msg, *a)
            sub._on_catalog_fetch_object = on_fetch
            catalog = await sub.start(timeout=5)
            assert [t.name for t in catalog.tracks] == ['audio']
        await asyncio.wait_for(pub, 15)
        for stack in clients:
            await stack.aclose()
    finally:
        await _stop(srv, handle)
    for got in fetched.values():
        assert got and all(t0 <= g <= t0 + 10_000 for g in got), (t0, fetched)
    assert fetched['late'][-1] == max(fetched['first'])
