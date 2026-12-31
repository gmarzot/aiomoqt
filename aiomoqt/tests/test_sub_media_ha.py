"""sub_media --ha: one MSFTS track, or LOC video and audio from
pub_media, through two relays, merged or failed over, with a relay
killed, restarted and rejoined mid-run; MsftsFeeds' hole filling without
I/O."""
import asyncio
import contextlib
import json
import os
import sys
import time
from types import SimpleNamespace

import jsonschema
import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.media import CATALOG_TRACK_NAME, Catalog, CatalogTrack
from aiomoqt.media import broadcast
from aiomoqt.media.broadcast import (
    FAILOVER, FIRST_OBJECT_SPAN_S, LEAD_WAIT_S, MERGE, MIN_LOSS_SPAN_S,
    MediaFeeds, MediaPublisher, MsftsFeeds, _LocRepair,
)
from aiomoqt.media.loc import (
    LOC_PROP_TIMESTAMP, LocTrackPublisher, LocTrackSubscriber,
)
from aiomoqt.media.msfts import (
    MODE_UNMODIFIED_PROGRAM, MsftsTrackSubscriber, TS_PACKET, TsPackager,
    catalog_track,
)
from aiomoqt.track import PublishedTrack
from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._procs import free_udp_port, spawn, stop, wait_for
from aiomoqt.tests.test_msfts import VIDEO_PID, gop_stream
from aiomoqt.tests.test_pub_media_mtt import _paced_fifo, h264_aac  # noqa: F401
from aiomoqt.tools import pub_media, sub_media
from aiomoqt.types import SubscribeDoneCode

GROUP_S = 0.25
_SCHEMA = os.path.join(os.path.dirname(__file__), 'vectors',
                       'ts_analysis_schema.json')


def _objects(gops):
    """[(group, object, objects in group, payload)] of a TS stream with
    continuous CCs, as unmodified carriage packages it."""
    data, _ = gop_stream(gops, frames=6, lead=False, size=600)
    pk = TsPackager(packets=7)
    objs = pk.feed(data, 0) + pk.close()
    per = {}
    for o in objs:
        per[o.group] = per.get(o.group, 0) + 1
    out, k = [], {}
    for o in objs:
        oid = k.get(o.group, 0)
        k[o.group] = oid + 1
        out.append((o.group, oid, per[o.group], o.payload))
    return out


def _catalog(names):
    return Catalog(tracks=[catalog_track(
        n, mode=MODE_UNMODIFIED_PROGRAM, program_number=1,
        pcr_pid=VIDEO_PID, random_access=True) for n in names])


class _TsSource(PublishedTrack):
    """Objects paced as a live source, GROUP_S to a group, numbered once
    for every relay it is published to; history serves FETCH."""

    def __init__(self, session, ns, name, objects):
        super().__init__(session, ns, name, fetch_history_bytes=32 << 20)
        self.objects = objects

    async def produce(self, out):
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        first = self.objects[0][0]
        for g, o, n, payload in self.objects:
            delay = t0 + (g - first + o / n) * GROUP_S - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
            await out.write(g, o, payload, group_start=o == 0)


class _SlicedSource(_TsSource):
    """_TsSource with a new subgroup every SLICE objects of a group."""

    SLICE = 4

    async def produce(self, out):
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        first = self.objects[0][0]
        for g, o, n, payload in self.objects:
            delay = t0 + (g - first + o / n) * GROUP_S - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
            if o and o % self.SLICE == 0:
                await out.write(g, o, payload, subgroup_start=True)
            else:
                await out.write(g, o, payload, group_start=o == 0)


class _MuteSource(_TsSource):
    """Accepts SUBSCRIBE, sends nothing."""

    async def produce(self, out):
        await asyncio.sleep(3600)


class _Publisher:
    """One publisher of `names` on every relay of `urls`: the same
    tracks, so the same Objects, on each session."""

    source = _TsSource

    def __init__(self, ns, names, urls, draft, use_quic, objects):
        self.ns, self.names, self.urls = ns, names, urls
        self.draft, self.use_quic = draft, use_quic
        self.objects = objects
        self.catalog = _catalog(names)
        self.tracks = None
        self.stacks = {}
        self.sessions = {}
        self.pubs = {}

    async def connect(self, i):
        port = int(self.urls[i].rsplit(':', 1)[1].strip('/'))
        client = MOQTClient('127.0.0.1', port, path='/',
                            use_quic=self.use_quic, verify_tls=False,
                            supported_drafts=self.draft)
        stack = contextlib.AsyncExitStack()
        for _ in range(100):
            try:
                session = await asyncio.wait_for(
                    stack.enter_async_context(client.connect()), 3)
                await session.client_session_init()
                break
            except Exception:
                await stack.aclose()
                stack = contextlib.AsyncExitStack()
                await asyncio.sleep(0.1)
        else:
            raise AssertionError(f"publisher: no relay at {self.urls[i]}")
        if self.tracks is None:
            self.tracks = [self.source(session, self.ns, n, self.objects)
                           for n in self.names]
        else:
            for t in self.tracks:
                t.add_session(session)
        pub = MediaPublisher(session, self.ns, self.catalog)
        for t in self.tracks:
            pub.add_track(t)
        await pub.start(announce_namespace=True, publish_track=False)
        self.stacks[i], self.sessions[i] = stack, session
        self.pubs[i] = pub

    async def lost(self, i):
        session = self.sessions.pop(i)
        for t in self.tracks:
            t.drop_session(session)
        await self.stacks.pop(i).aclose()

    async def close(self):
        for i in list(self.stacks):
            await self.stacks.pop(i).aclose()

    async def going_away(self):
        """Refuse new subscriptions, end every one with PUBLISH_DONE
        GOING_AWAY, then close."""
        for pub in self.pubs.values():
            for n in self.names:
                pub.remove_track(n)
        for t in self.tracks:
            for sub in list(t._subs):
                t._end_subscription(sub, SubscribeDoneCode.GOING_AWAY)
        await asyncio.sleep(0.2)
        await self.close()


class _Relays:
    """aiomoqt-relay processes, one per port, killed and restarted."""

    def __init__(self, tmp_path, draft, n=2, idle_timeout=None):
        self.tmp, self.draft = tmp_path, draft
        self.idle = ([] if idle_timeout is None
                     else ['--idle-timeout', idle_timeout])
        self.ports = [free_udp_port() for _ in range(n)]
        self.procs = [None] * n
        self.starts = 0

    def start(self, i):
        self.starts += 1
        log = self.tmp / f'relay{i}-{self.starts}.log'
        self.procs[i] = spawn(
            'moq_interop_relay', '--bind', '127.0.0.1', '--port',
            self.ports[i], '--dual', '--cert', CERT, '--key', KEY,
            '--draft', self.draft, *self.idle, log=log)
        wait_for(log, 'Listening on', self.procs[i])

    def kill(self, i):
        self.procs[i].kill()
        self.procs[i].wait()

    def close(self):
        for p in self.procs:
            if p is not None:
                stop(p)


def _url(port, use_quic):
    return f"{'moqt' if use_quic else 'https'}://127.0.0.1:{port}/"


async def _until(cond, timeout, what):
    deadline = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < deadline, f"timed out: {what}"
        await asyncio.sleep(0.05)


def _carrying(feeds, url):
    f = feeds.feeds[url]
    return f.sub is not None and not f.subscribing


# -- sub_media --ha through two relays --------------------------------------

@requires_certs
@pytest.mark.parametrize('mode, draft, use_quic, sliced', [
    (MERGE, 18, True, False), (MERGE, 22, False, False),
    (FAILOVER, 18, False, False), (FAILOVER, 22, True, False),
    (MERGE, 22, True, True), (FAILOVER, 18, False, True),
], ids=['merge-d18-quic', 'merge-d22-wt', 'failover-d18-wt',
        'failover-d22-quic', 'merge-d22-quic-sliced',
        'failover-d18-wt-sliced'])
async def test_relay_lost_restarted_and_rejoined(monkeypatch, capsys,
                                                 tmp_path, mode, draft,
                                                 use_quic, sliced):
    """Relay A killed, restarted and rejoined, then relay B killed: the
    output is the source's, CC-clean, no Object lost, and the per-relay
    stats show the takeovers; also with several subgroups per group."""
    objects = _objects(64)
    source = b''.join(o[3] for o in objects)
    ns = f'ha/{mode}'
    relays = _Relays(tmp_path, draft)
    made = []
    if sliced:
        monkeypatch.setattr(_Publisher, 'source', _SlicedSource)

    class Feeds(MsftsFeeds):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            made.append(self)
    monkeypatch.setattr(sub_media, 'MsftsFeeds', Feeds)
    out, report = tmp_path / 'out.ts', tmp_path / 'rx.jsonl'
    pub = None
    try:
        relays.start(0)
        relays.start(1)
        urls = [_url(p, use_quic) for p in relays.ports]
        pub = _Publisher(ns, ['feed'], urls, draft, use_quic, objects)
        await pub.connect(0)
        await pub.connect(1)
        monkeypatch.setattr(sys, 'argv', [
            'sub_media', *urls, '-k', '--draft', str(draft), '-N', ns,
            '--ha', mode, '--ts-out', str(out), '--analyze', '-i', '1',
            '--report', str(report), '--repair', '1500'])
        sub = asyncio.ensure_future(sub_media.run(sub_media.parse_args()))
        await _until(lambda: made and made[0].track is not None
                     and any(made[0].stats(u)['objects'] > 20
                             for u in urls), 10, "objects flowing")
        feeds = made[0]
        if mode == MERGE:
            await _until(lambda: all(_carrying(feeds, u) for u in urls), 5,
                         "both relays carrying")
            a, b = 0, 1
        else:
            a = urls.index(feeds.active)
            b = 1 - a
        relays.kill(a)
        await pub.lost(a)
        if mode == FAILOVER:
            await _until(lambda: feeds.active == urls[b], 5, "failover")
        await asyncio.sleep(0.5)
        relays.start(a)
        await pub.connect(a)
        if mode == MERGE:
            await _until(lambda: _carrying(feeds, urls[a]), 15,
                         "relay A rejoined as a feed")
            base = feeds.stats(urls[a])
            await _until(lambda: feeds.stats(urls[a])['copies']
                         + feeds.stats(urls[a])['objects']
                         > base['copies'] + base['objects'] + 8, 5,
                         "relay A delivering again")
        else:
            await _until(lambda: feeds.role(urls[a]) == 'standby', 15,
                         "relay A standing by")
        await asyncio.sleep(0.5)
        relays.kill(b)
        await pub.lost(b)
        rc = await asyncio.wait_for(sub, 40)
    finally:
        if pub is not None:
            await pub.close()
        relays.close()
    err = capsys.readouterr().err
    assert rc == 0, err
    got = out.read_bytes()
    assert got and len(got) % TS_PACKET == 0, err
    assert source.endswith(got), err
    assert len(got) > len(source) // 2, err
    rows = [json.loads(ln) for ln in report.read_text().splitlines()]
    with open(_SCHEMA) as fh:
        schema = json.load(fh)
    for row in rows:
        jsonschema.validate(row, schema)
    summary = rows[-1]
    assert summary['type'] == 'summary', err
    assert summary['cc_errors_total'] == 0, (summary, err)
    assert summary['objects']['lost'] == 0, (summary, err)
    assert summary['objects']['received'] > 0, err
    assert summary['reconnects'] >= 1, summary
    ha = summary['ha']
    assert ha['mode'] == mode
    by = {r['url']: r for r in ha['relays']}
    assert by[urls[a]]['objects'] > 0 and by[urls[b]]['objects'] > 0, ha
    assert not by[urls[b]]['up'], ha
    intervals = [r for r in rows if r['type'] == 'interval']
    assert sum(r['ha']['relays'][a]['objects'] for r in intervals) == \
        by[urls[a]]['objects'], ha
    if mode == MERGE:
        assert by[urls[a]]['copies'] > 0 and by[urls[b]]['copies'] > 0, ha
        assert ha['switches'] == 0
    else:
        assert ha['switches'] == 2, (ha, err)
        assert ha['repair']['fetches'] >= 1, (ha, err)
    assert f"{mode}: {ha['switches']} switches" in err
    assert made[0].track.sliced == sliced
    assert made[0].restarts == 0, err


@requires_certs
@pytest.mark.parametrize('mode, draft, use_quic, flags', [
    (FAILOVER, 18, True, ['--repair', '500', '--playout-deadline', '500',
                          '--delivery-timeout', '500']),
    (MERGE, 22, False, ['--repair', '500']),
], ids=['failover-d18-quic', 'merge-d22-wt'])
async def test_publisher_restarted_behind_two_relays(monkeypatch, capsys,
                                                     tmp_path, mode, draft,
                                                     use_quic, flags):
    """The publisher, at group 100 and up, goes away (PUBLISH_DONE
    GOING_AWAY, which the relays pass on) and a new one starts from group
    0: sub_media re-dials, and the track goes on from the new run's first
    object, in order, to its end."""
    old = [(g + 100, o, n, p) for g, o, n, p in _objects(24)]
    new = _objects(40)
    ns = f'ha/restart/{mode}'
    relays = _Relays(tmp_path, draft)
    made = []

    class Feeds(MsftsFeeds):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            made.append(self)
    monkeypatch.setattr(sub_media, 'MsftsFeeds', Feeds)
    frames = []
    on_frame = sub_media._TsLane.on_frame

    def seen(self, name, frame, group_id, object_id):
        frames.append((group_id, object_id))
        return on_frame(self, name, frame, group_id, object_id)
    monkeypatch.setattr(sub_media._TsLane, 'on_frame', seen)
    pub = None
    try:
        relays.start(0)
        relays.start(1)
        urls = [_url(p, use_quic) for p in relays.ports]
        pub = _Publisher(ns, ['feed'], urls, draft, use_quic, old)
        await pub.connect(0)
        await pub.connect(1)
        monkeypatch.setattr(sys, 'argv', [
            'sub_media', *urls, '-k', '--draft', str(draft), '-N', ns,
            '--ha', mode, '--ts-out', str(tmp_path / 'out.ts'), *flags])
        sub = asyncio.ensure_future(sub_media.run(sub_media.parse_args()))
        await _until(lambda: len(frames) > 40, 10, "objects flowing")
        await pub.going_away()
        await asyncio.sleep(0.5)
        pub = _Publisher(ns, ['feed'], urls, draft, use_quic, new)
        await pub.connect(0)
        await pub.connect(1)
        rc = await asyncio.wait_for(sub, 40)
    finally:
        if pub is not None:
            await pub.close()
        relays.close()
    err = capsys.readouterr().err
    assert rc == 0, err
    assert made[0].restarts == 1, err
    k = next(i for i, (g, _o) in enumerate(frames) if g < 100)
    before, after = frames[:k], frames[k:]
    assert before and all(g >= 100 for g, _o in before)
    assert after == sorted(set(after)) and after[-1][0] == 39, after
    assert len(after) > len(frames) // 3, (len(before), len(after))


@requires_certs
async def test_monitor_lane_options_fail_over_without_a_restart(
        monkeypatch, capsys, tmp_path):
    """pub_media --msfts --msfts-subgroup-ms 100 --fetch-history on two
    relays, sub_media --ha failover --repair 500 --playout-deadline 500
    --delivery-timeout 500: the active relay is killed and the standby
    takes over, with no publisher restart taken, and the run ends with
    the publisher's."""
    data, _ = gop_stream(20, frames=10, lead=False)
    # A 2 s idle timeout lets both ends see a killed relay soon.
    relays = _Relays(tmp_path, 18, idle_timeout=2)
    made = []

    class Feeds(MsftsFeeds):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            made.append(self)
    monkeypatch.setattr(sub_media, 'MsftsFeeds', Feeds)
    ns = 'ha/lane'
    out = tmp_path / 'out.ts'
    pub = sub = None
    try:
        relays.start(0)
        relays.start(1)
        urls = [_url(p, True) for p in relays.ports]
        monkeypatch.setattr(sys, 'argv', [
            'pub_media', *urls, '-k', '--draft', '18', '-N', ns, '--ts',
            _paced_fifo(tmp_path, data, 8.0), '--msfts',
            '--msfts-subgroup-ms', '100', '--fetch-history', str(8 << 20),
            '--reconnect', '--stats', '0'])
        pub = asyncio.ensure_future(pub_media.run(pub_media.parse_args()))
        monkeypatch.setattr(sys, 'argv', [
            'sub_media', *urls, '-k', '--draft', '18', '-N', ns, '--ha',
            FAILOVER, '--repair', '500', '--playout-deadline', '500',
            '--delivery-timeout', '500', '--ts-out', str(out)])
        sub = asyncio.ensure_future(sub_media.run(sub_media.parse_args()))
        await _until(lambda: made and made[0].track is not None
                     and made[0].active is not None
                     and made[0].stats(made[0].active)['objects'] > 60,
                     15, "objects flowing")
        feeds = made[0]
        a = urls.index(feeds.active)
        relays.kill(a)
        await _until(lambda: feeds.active == urls[1 - a], 5, "failover")
        rc = await asyncio.wait_for(sub, 30)
    finally:
        for task in (sub, pub):
            if task is not None and not task.done():
                task.cancel()
        if pub is not None:
            await asyncio.gather(pub, return_exceptions=True)
        relays.close()
    err = capsys.readouterr().err
    assert rc == 0, err
    assert feeds.restarts == 0 and feeds.switches >= 1, err
    assert feeds.track.sliced, err
    got = out.read_bytes()
    assert got and len(got) > len(data) // 3, (len(got), len(data))


@requires_certs
@pytest.mark.parametrize('mode, draft, use_quic', [
    (MERGE, 22, True), (FAILOVER, 18, False),
], ids=['merge-d22-quic', 'failover-d18-wt'])
async def test_three_relays_two_lost_in_turn(monkeypatch, capsys, tmp_path,
                                             mode, draft, use_quic):
    """Three relays; the one carrying the track is killed, then the next:
    the last one left carries it to the end with no Object lost
    (failover: in the order given)."""
    objects = _objects(44)
    source = b''.join(o[3] for o in objects)
    ns = f'ha3/{mode}'
    relays = _Relays(tmp_path, draft, n=3)
    made = []

    class Feeds(MsftsFeeds):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            made.append(self)
    monkeypatch.setattr(sub_media, 'MsftsFeeds', Feeds)
    out, report = tmp_path / 'out.ts', tmp_path / 'rx.jsonl'
    pub = None
    try:
        for i in range(3):
            relays.start(i)
        urls = [_url(p, use_quic) for p in relays.ports]
        pub = _Publisher(ns, ['feed'], urls, draft, use_quic, objects)
        for i in range(3):
            await pub.connect(i)
        monkeypatch.setattr(sys, 'argv', [
            'sub_media', *urls, '-k', '--draft', str(draft), '-N', ns,
            '--ha', mode, '--ts-out', str(out), '--analyze', '-i', '1',
            '--report', str(report), '--repair', '1500'])
        sub = asyncio.ensure_future(sub_media.run(sub_media.parse_args()))
        await _until(lambda: made and made[0].track is not None
                     and any(made[0].stats(u)['objects'] > 20
                             for u in urls), 10, "objects flowing")
        feeds = made[0]
        if mode == MERGE:
            await _until(lambda: all(_carrying(feeds, u) for u in urls), 5,
                         "all relays carrying")
            order = [0, 1]
        else:
            order = [urls.index(feeds.active)]
            order.append(min(i for i in range(3) if i != order[0]))
        for k, i in enumerate(order):
            relays.kill(i)
            await pub.lost(i)
            if mode == FAILOVER:
                want = (urls[order[1]] if k == 0 else
                        urls[next(j for j in range(3) if j not in order)])
                await _until(lambda: feeds.active == want, 5, "failover")
            await asyncio.sleep(1.0)
        rc = await asyncio.wait_for(sub, 40)
    finally:
        if pub is not None:
            await pub.close()
        relays.close()
    err = capsys.readouterr().err
    assert rc == 0, err
    got = out.read_bytes()
    assert got and source.endswith(got), err
    rows = [json.loads(ln) for ln in report.read_text().splitlines()]
    with open(_SCHEMA) as fh:
        schema = json.load(fh)
    for row in rows:
        jsonschema.validate(row, schema)
    summary = rows[-1]
    assert summary['cc_errors_total'] == 0, (summary, err)
    assert summary['objects']['lost'] == 0, (summary, err)
    ha = summary['ha']
    assert [r['url'] for r in ha['relays']] == urls
    last = next(j for j in range(3) if j not in order)
    assert [r['up'] for r in ha['relays']] == [j == last
                                              for j in range(3)], ha
    assert ha['relays'][last]['objects'] > 0, ha
    assert ha['switches'] == (2 if mode == FAILOVER else 0), (ha, err)
    assert made[0].restarts == 0, err


# -- MsftsFeeds through two relays, two tracks on each session ---------------

@requires_certs
@pytest.mark.parametrize('mode, draft, use_quic', [
    (MERGE, 22, True), (FAILOVER, 18, False),
], ids=['merge-d22-quic', 'failover-d18-wt'])
async def test_two_tracks_on_each_relay_session(tmp_path, mode, draft,
                                                use_quic):
    """Two tracks, each through its own MsftsFeeds over the same two
    relay sessions; the relay carrying both is killed: neither track
    loses an Object or takes the other's."""
    objects = _objects(28)
    names = ('a', 'b')
    ns = f'ha2/{mode}'
    relays = _Relays(tmp_path, draft)
    pub = None
    stack = contextlib.AsyncExitStack()
    got = {n: [] for n in names}
    feeds = {}
    try:
        relays.start(0)
        relays.start(1)
        urls = [_url(p, use_quic) for p in relays.ports]
        pub = _Publisher(ns, list(names), urls, draft, use_quic, objects)
        await pub.connect(0)
        await pub.connect(1)
        sessions = []
        for u in urls:
            client = MOQTClient('127.0.0.1', int(u.rsplit(':', 1)[1][:-1]),
                                path='/', use_quic=use_quic,
                                verify_tls=False, supported_drafts=draft)
            s = await stack.enter_async_context(client.connect())
            await s.client_session_init()
            sessions.append(s)
        for n in names:
            feeds[n] = MsftsFeeds(mode, urls, setup_timeout=5)
            for u, s in zip(urls, sessions):
                feeds[n].up(u, s)
            track = MsftsTrackSubscriber(
                sessions[0], ns, n, repair_s=1.5,
                on_frame=lambda f, g, o, n=n: got[n].append(
                    (g, o, bytes(f.payload))))
            await feeds[n].attach(track)
        await _until(lambda: all(len(v) > 20 for v in got.values()), 10,
                     "objects flowing")
        relays.kill(0)
        await pub.lost(0)
        for n in names:
            # The session is not closed: the silence loses relay 0.
            feeds[n].on_lost = lambda url: None
        await asyncio.wait_for(asyncio.gather(
            *(f.closed for f in feeds.values())), 30)
    finally:
        for f in feeds.values():
            f.close()
        await stack.aclose()
        if pub is not None:
            await pub.close()
        relays.close()
    want = [(g, o, p) for g, o, _, p in objects]
    for n in names:
        assert got[n], n
        first = want.index(got[n][0])
        assert got[n] == want[first:], (n, len(got[n]), len(want) - first)
        f = feeds[n]
        assert f.stats(urls[1])['objects'] > 0, n
        if mode == FAILOVER:
            assert f.switches == 1 and f.active == urls[1], n


class _MutePublisher(_Publisher):
    source = _MuteSource


@requires_certs
@pytest.mark.parametrize('draft, use_quic', [(18, True), (22, False)],
                         ids=['d18-quic', 'd22-wt'])
async def test_silent_active_relay_fails_over(monkeypatch, capsys, tmp_path,
                                              draft, use_quic):
    """The first relay listed accepts the subscription but delivers
    nothing: it starts active, is lost FIRST_OBJECT_SPAN_S after its
    SUBSCRIBE_OK, and the standby carries the track to its end, CC-clean,
    no Object lost."""
    objects = _objects(40)
    source = b''.join(o[3] for o in objects)
    ns = 'ha-silent'
    relays = _Relays(tmp_path, draft)
    made = []

    class Feeds(MsftsFeeds):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            made.append(self)
    monkeypatch.setattr(sub_media, 'MsftsFeeds', Feeds)
    out, report = tmp_path / 'out.ts', tmp_path / 'rx.jsonl'
    pubs = []
    try:
        relays.start(0)
        relays.start(1)
        urls = [_url(p, use_quic) for p in relays.ports]
        pubs.append(_MutePublisher(ns, ['feed'], urls, draft, use_quic,
                                   objects))
        await pubs[0].connect(0)
        pubs.append(_Publisher(ns, ['feed'], urls, draft, use_quic,
                               objects))
        await pubs[1].connect(1)
        monkeypatch.setattr(sys, 'argv', [
            'sub_media', *urls, '-k', '--draft', str(draft), '-N', ns,
            '--ha', FAILOVER, '--ts-out', str(out), '--analyze', '-i', '1',
            '--report', str(report), '--repair', '1500'])
        sub = asyncio.ensure_future(sub_media.run(sub_media.parse_args()))
        await _until(lambda: made and _carrying(made[0], urls[0]), 10,
                     "subscribed through the first relay")
        feeds = made[0]
        assert feeds.active == urls[0]
        await _until(lambda: feeds.active == urls[1],
                     FIRST_OBJECT_SPAN_S + 2, "failover from the silent relay")
        rc = await asyncio.wait_for(sub, 30)
    finally:
        for p in pubs:
            await p.close()
        relays.close()
    err = capsys.readouterr().err
    assert rc == 0, err
    got = out.read_bytes()
    assert got and len(got) % TS_PACKET == 0, err
    assert source.endswith(got), err
    rows = [json.loads(ln) for ln in report.read_text().splitlines()]
    summary = rows[-1]
    assert summary['cc_errors_total'] == 0, (summary, err)
    assert summary['objects']['lost'] == 0, (summary, err)
    assert summary['objects']['received'] > 0, err
    ha = summary['ha']
    by = {r['url']: r for r in ha['relays']}
    assert by[urls[0]]['objects'] == 0 and by[urls[1]]['objects'] > 0, ha
    assert ha['switches'] == 1, (ha, err)


@requires_certs
@pytest.mark.parametrize('lead_late, draft, use_quic', [
    (False, 18, True), (False, 22, False), (True, 22, True), (True, 18, False),
], ids=['in-wait-d18-quic', 'in-wait-d22-wt', 'late-d22-quic', 'late-d18-wt'])
async def test_first_relay_listed_starts_active(tmp_path, lead_late, draft,
                                                use_quic):
    """The second relay listed is up first. Two tracks over the same
    sessions start on the first relay listed when it comes up within
    LEAD_WAIT_S; when it comes up later they stay on the second and the
    first stands by."""
    objects = _objects(28)
    names = ('a', 'b')
    ns = 'ha-lead'
    relays = _Relays(tmp_path, draft)
    pub = None
    stack = contextlib.AsyncExitStack()
    got = {n: [] for n in names}
    feeds = {}

    async def dial(u):
        client = MOQTClient('127.0.0.1', int(u.rsplit(':', 1)[1][:-1]),
                            path='/', use_quic=use_quic, verify_tls=False,
                            supported_drafts=draft)
        s = await stack.enter_async_context(client.connect())
        await s.client_session_init()
        return s
    try:
        relays.start(0)
        relays.start(1)
        urls = [_url(p, use_quic) for p in relays.ports]
        pub = _Publisher(ns, list(names), urls, draft, use_quic, objects)
        await pub.connect(0)
        await pub.connect(1)
        second = await dial(urls[1])
        for n in names:
            feeds[n] = MsftsFeeds(FAILOVER, urls, setup_timeout=5)
            feeds[n].up(urls[1], second)
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        attach = asyncio.gather(*(feeds[n].attach(MsftsTrackSubscriber(
            second, ns, n, repair_s=1.5,
            on_frame=lambda f, g, o, n=n: got[n].append(g)))
            for n in names))
        if lead_late:
            await attach
            assert loop.time() - t0 >= LEAD_WAIT_S - 0.1
        else:
            await asyncio.sleep(0.3)
        first = await dial(urls[0])
        for n in names:
            feeds[n].up(urls[0], first)
        await attach
        await _until(lambda: all(len(v) > 10 for v in got.values()), 10,
                     "objects flowing")
    finally:
        for f in feeds.values():
            f.close()
        await stack.aclose()
        if pub is not None:
            await pub.close()
        relays.close()
    active, standby = (urls[1], urls[0]) if lead_late else (urls[0], urls[1])
    for n in names:
        f = feeds[n]
        assert f.active == active and f.switches == 0, n
        assert f.role(standby) == 'standby', n
        assert f.stats(active)['objects'] > 0, n
        assert f.stats(standby)['objects'] == 0, n


# -- LOC video and audio from pub_media through two relays --------------------

# pub_media's clip: a key frame, so a video group, every second.
_LOC_GROUP_S = 1.0
# merge: no pause beyond a frame interval, the other relay's lag and
# scheduling on a loaded runner; well under failover's.
_MERGE_PAUSE_S = 0.7
# failover: the first track to fall silent loses the relay after its
# span, at most a video group (audio's is a few frame times), then a
# SUBSCRIBE and the gap FETCH on loopback; 0.7 s covers those on a
# loaded runner.
_FAILOVER_PAUSE_S = _LOC_GROUP_S + 0.7


class _Produced:
    """(track, group, object) of every object pub_media produced."""

    def __init__(self, monkeypatch):
        self.objects = set()
        prepare = LocTrackPublisher._prepare

        def spy(track, frame, group_id, obj_id):
            out = prepare(track, frame, group_id, obj_id)
            if out is not None:
                self.objects.add((track.trackname, group_id, obj_id))
            return out
        monkeypatch.setattr(LocTrackPublisher, '_prepare', spy)


def _frames(path):
    with open(path) as fh:
        return [json.loads(ln) for ln in fh if ln.strip()]


def _each_once(frames, produced):
    """Every object produced between a track's first and last frame
    received arrived, and arrived once."""
    got = [(f['track'], f['group'], f['object']) for f in frames]
    assert len(got) == len(set(got)), 'an object delivered twice'
    for track in ('video', 'audio'):
        mine = sorted((g, o) for t, g, o in got if t == track)
        assert len(mine) > 30, (track, len(mine))
        want = {(g, o) for t, g, o in produced
                if t == track and mine[0] <= (g, o) <= mine[-1]}
        missing = sorted(want - set(mine))
        assert not missing, (track, len(missing), missing[:10])


def _longest_pause(frames, track='video'):
    t = [f['arrival_ns'] for f in frames if f['track'] == track]
    return max(b - a for a, b in zip(t, t[1:])) / 1e9


@requires_certs
@pytest.mark.parametrize('mode, draft, use_quic', [
    (MERGE, 22, True), (MERGE, 18, False),
    (FAILOVER, 18, True), (FAILOVER, 22, False),
], ids=['merge-d22-quic', 'merge-d18-wt', 'failover-d18-quic',
        'failover-d22-wt'])
async def test_loc_tracks_through_relays_lost_in_turn(
        monkeypatch, capsys, tmp_path, h264_aac, mode, draft,  # noqa: F811
        use_quic):
    """pub_media LOC video and audio on two relays; relay A killed,
    restarted and rejoined, then relay B killed: every object arrives
    once, and the output pauses no longer than the mode allows."""
    # A 2 s idle timeout lets pub_media see a killed relay and redial it.
    relays = _Relays(tmp_path, draft, idle_timeout=2)
    produced = _Produced(monkeypatch)
    made = []

    class Feeds(MediaFeeds):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            made.append(self)
    monkeypatch.setattr(sub_media, 'MediaFeeds', Feeds)
    ns = f'ha-loc/{mode}'
    frame_log = tmp_path / 'frames.jsonl'
    pub = sub = None
    try:
        relays.start(0)
        relays.start(1)
        urls = [_url(p, use_quic) for p in relays.ports]
        monkeypatch.setattr(sys, 'argv', [
            'pub_media', *urls, '-k', '--draft', str(draft), '-N', ns,
            '--mp4', h264_aac, '--loop', '--reconnect', '--fetch-history',
            str(8 << 20), '--stats', '0', '-t', '30'])
        pub = asyncio.ensure_future(pub_media.run(pub_media.parse_args()))
        await asyncio.sleep(1.5)
        extra = (['--analyze', '-i', '1'] if mode == MERGE
                 else ['--out', str(tmp_path / 'out')])
        monkeypatch.setattr(sys, 'argv', [
            'sub_media', *urls, '-k', '--draft', str(draft), '-N', ns,
            '--ha', mode, '--frame-log', str(frame_log), '-t', '15',
            *extra])
        sub = asyncio.ensure_future(sub_media.run(sub_media.parse_args()))
        await _until(lambda: made and len(made[0].tracks) == 2
                     and frame_log.exists()
                     and len(_frames(frame_log)) > 60, 15,
                     "objects flowing")
        feeds = made[0]
        a = urls.index(feeds.active) if mode == FAILOVER else 0
        b = 1 - a
        relays.kill(a)
        if mode == FAILOVER:
            await _until(lambda: feeds.active == urls[b], 5, "failover")
        await asyncio.sleep(1.0)
        relays.start(a)
        log = relays.tmp / f'relay{a}-{relays.starts}.log'
        await _until(lambda: "track=audio" in log.read_text()
                     and "track=video" in log.read_text(), 15,
                     "pub_media back on relay A")
        want = 'feed' if mode == MERGE else 'standby'
        await _until(lambda: feeds.role(urls[a]) == want, 15,
                     f"relay A back as {want}")
        await asyncio.sleep(2.0)
        relays.kill(b)
        if mode == FAILOVER:
            await _until(lambda: feeds.active == urls[a], 5, "fail back")
        rc = await asyncio.wait_for(sub, 30)
    finally:
        for t in (sub, pub):
            if t is not None and not t.done():
                t.cancel()
        await asyncio.gather(*(t for t in (sub, pub) if t is not None),
                             return_exceptions=True)
        relays.close()
    err = capsys.readouterr().err
    assert rc == 0, err
    frames = _frames(frame_log)
    _each_once(frames, produced.objects)
    pause = _longest_pause(frames)
    if mode == MERGE:
        assert pause < _MERGE_PAUSE_S, (pause, err)
        assert all(feeds.stats(u)['copies'] > 0 for u in urls), err
        assert feeds.switches == 0
    else:
        assert pause < _FAILOVER_PAUSE_S, (pause, err)
        assert feeds.switches == 2, err
        assert feeds.repairs()['fetches'] >= 1, err
    assert feeds.rejoins >= 1, err
    assert all(tf.restarts == 0 for tf in feeds.tracks.values()), err
    assert f"{mode}: {feeds.switches} switches" in err, err
    for u in urls:
        assert f"relay {u}: " in err, err


@contextlib.asynccontextmanager
async def _two_sessions(draft, use_quic, track_cls, ns, names):
    """`names` published over two sessions of one client: the same
    Objects on each; yields the server ends, the relays' stand-ins."""
    from aiomoqt.server import MOQTServer
    from aiomoqt.types import MOQTMessageType
    port = free_udp_port()
    server = MOQTServer(host='localhost', port=port, certificate=CERT,
                        private_key=KEY, path='/', use_quic=use_quic,
                        supported_drafts=draft)
    rx = []

    async def on_publish_namespace(session, msg):
        rx.append(session)
        session.publish_namespace_ok(msg)
    server.register_handler(MOQTMessageType.PUBLISH_NAMESPACE,
                            on_publish_namespace)
    handle = await server.serve()
    tracks = None
    try:
        async with contextlib.AsyncExitStack() as stack:
            for _ in range(2):
                client = MOQTClient('localhost', port, path='/',
                                    use_quic=use_quic, verify_tls=False,
                                    supported_drafts=draft)
                session = await stack.enter_async_context(client.connect())
                await session.client_session_init()
                if tracks is None:
                    tracks = [track_cls(session, ns, n,
                                        fetch_history_bytes=1 << 20)
                              for n in names]
                else:
                    for t in tracks:
                        t.add_session(session)
                for t in tracks:
                    t.attach(session)
                await session.publish_namespace(namespace=ns,
                                                wait_response=True)
            yield rx
    finally:
        handle.close()


@requires_certs
@pytest.mark.parametrize('draft, use_quic, delivery_timeout', [
    (18, True, 0), (22, False, 2000),
], ids=['d18-quic-hold', 'd22-wt-deadline'])
async def test_loc_failover_mid_group_repairs_skipped_groups(
        monkeypatch, draft, use_quic, delivery_timeout):
    """Two LOC tracks, each failed over partway into a group past a
    whole skipped one: the repair FETCHes the open group's tail, the
    skipped group and the landing group's head, and every Object from
    the first on arrives once, in order."""
    from aiomoqt.tests.test_receiver_deadline import (
        _GROUPS, _PER_GROUP, _LiveLoc,
    )
    # Only the test fails a feed over.
    monkeypatch.setattr(MsftsFeeds, '_silent', lambda self, f: False)
    ns, names = 'ha-gap', ('v', 's')
    got = {n: [] for n in names}
    feeds, raw, landed = {}, {n: (0, 0) for n in names}, {}
    async with _two_sessions(draft, use_quic, _LiveLoc, ns, names) as rx:
        for n in names:
            tf = feeds[n] = MsftsFeeds(FAILOVER, ['a', 'b'], repair_ms=2000,
                                       delivery_timeout_ms=delivery_timeout)
            on_object = tf._on_object

            def drop(f, msg, size, recv_us, g, sg, n=n, on_object=on_object):
                at = (g, msg.object_id)
                if f.key == 'a':
                    raw[n] = max(raw[n], at)
                    if at >= (1, 4):
                        return
                elif n not in landed:
                    if at[1] == 0:
                        return
                    landed[n] = at
                on_object(f, msg, size, recv_us, g, sg)
            ended = tf._stream_ended

            def cut(f, sub, g, sg, *a, ended=ended):
                if f.key != 'a' or g < 1:
                    ended(f, sub, g, sg, *a)
            tf._on_object, tf._stream_ended = drop, cut
            tf.up('a', rx[0])
            tf.up('b', rx[1])
            await tf.attach(LocTrackSubscriber(
                rx[0], ns, n,
                on_frame=lambda fr, g, o, n=n: got[n].append((g, o))))
        await _until(lambda: all(raw[n] >= (3, 2) for n in names), 10,
                     "group 3 published")
        for tf in feeds.values():
            tf._lost(tf.feeds['a'], 'test')
        last = (_GROUPS - 1, _PER_GROUP - 1)
        await _until(lambda: all(got[n] and got[n][-1] == last
                                 for n in names), 10, "the last object")
        for tf in feeds.values():
            tf.close()
    every = [(g, o) for g in range(_GROUPS) for o in range(_PER_GROUP)]
    for n in names:
        tf = feeds[n]
        assert tf.switches == 1 and tf.active == 'b', n
        assert landed[n][0] >= 3 and landed[n][1] > 0, (n, landed[n])
        assert tf.track.repairs == 2, (n, tf.track.repairs,
                                       tf.track.repairs_skipped)
        first = every.index(min(got[n]))
        missing = sorted(set(every[first:]) - set(got[n]))
        assert not missing and len(got[n]) == len(set(got[n])), (n, missing)
        # Each group in Object order; without a deadline the two FETCHes
        # may interleave groups.
        for g in range(_GROUPS):
            mine = [o for gg, o in got[n] if gg == g]
            assert mine == sorted(mine), (n, g)
        if delivery_timeout:
            assert got[n] == every[first:], n


# -- sub_media --ha failover with a relay refusing the tracks -----------------

class _LocSource(_TsSource):
    """_TsSource's objects and pacing, as LOC objects with a capture
    timestamp."""

    async def produce(self, out):
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        for g, o, n, payload in self.objects:
            delay = t0 + (g + o / n) * GROUP_S - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
            await out.write(g, o, payload, group_start=o == 0,
                            extensions={LOC_PROP_TIMESTAMP:
                                        int(time.time() * 1e6)})


def _loc_objects(groups, per=8):
    return [(g, o, per, bytes([g, o]) * 50)
            for g in range(groups) for o in range(per)]


class _LocPublisher(_Publisher):
    """_Publisher of LOC tracks; its sessions to the relays in `refusing`
    refuse every SUBSCRIBE for them."""

    source = _LocSource

    def __init__(self, *a, refusing=(), **kw):
        super().__init__(*a, **kw)
        self.catalog = Catalog(tracks=[
            CatalogTrack(name=n, packaging='loc', isLive=True)
            for n in self.names])
        self.refusing = set(refusing)

    async def connect(self, i):
        await super().connect(i)
        if i in self.refusing:
            for n in self.names:
                self.pubs[i].remove_track(n)


def _refusals(monkeypatch):
    """(track, relay) of each refused subscription."""
    seen = []
    refused = MsftsFeeds._refused

    def spy(self, f, session, err):
        seen.append((self.track.trackname, f.key))
        return refused(self, f, session, err)
    monkeypatch.setattr(MsftsFeeds, '_refused', spy)
    return seen


def _media_feeds(monkeypatch):
    made = []

    class Feeds(MediaFeeds):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            made.append(self)
    monkeypatch.setattr(sub_media, 'MediaFeeds', Feeds)
    return made


def _dial_late(monkeypatch, url, delay):
    """sub_media dials `url` `delay` s after the other relays."""
    keep = sub_media._keep_relay

    async def late(args, rel, *a, **kw):
        if rel.url == url:
            await asyncio.sleep(delay)
        return await keep(args, rel, *a, **kw)
    monkeypatch.setattr(sub_media, '_keep_relay', late)


def _failover_argv(monkeypatch, tmp_path, urls, draft, ns, *extra):
    monkeypatch.setattr(sys, 'argv', [
        'sub_media', *urls, '-k', '--draft', str(draft), '-N', ns,
        '--ha', FAILOVER, '--repair', '1500', '--out', str(tmp_path),
        '--frame-log', str(tmp_path / 'frames.jsonl'), *extra])
    return sub_media.parse_args()


def _each_once_to_the_end(frames, names, objects):
    """Each track's objects from its first one received to the source's
    last, each once."""
    every = [(g, o) for g, o, _, _ in objects]
    for n in names:
        got = [(f['group'], f['object']) for f in frames if f['track'] == n]
        assert got, n
        first = every.index(min(got))
        assert sorted(got) == every[first:], (n, len(got), len(every) - first)
        assert len(every) - first > len(every) // 3, (n, first)


@requires_certs
@pytest.mark.parametrize('late, draft, use_quic', [
    (False, 18, True), (False, 22, False), (True, 22, True), (True, 18, False),
], ids=['standby-up-d18-quic', 'standby-up-d22-wt', 'standby-late-d22-quic',
        'standby-late-d18-wt'])
async def test_active_relay_refusing_at_start_leaves_the_tracks_to_the_standby(
        monkeypatch, capsys, tmp_path, late, draft, use_quic):
    """The first relay listed refuses both tracks: the standby, up with
    it or after its first refusal, carries them to the end. The refusing
    relay is asked again on its session while no relay carries a track,
    never re-dialed, and stands by."""
    objects = _loc_objects(20)
    names = ['v', 'a']
    ns = 'ha-refused/start'
    relays = _Relays(tmp_path, draft)
    made = _media_feeds(monkeypatch)
    refused = _refusals(monkeypatch)
    pub = None
    try:
        relays.start(0)
        relays.start(1)
        urls = [_url(p, use_quic) for p in relays.ports]
        if late:
            _dial_late(monkeypatch, urls[1], 1.5)
        pub = _LocPublisher(ns, names, urls, draft, use_quic, objects,
                            refusing={0})
        await pub.connect(0)
        await pub.connect(1)
        sub = asyncio.ensure_future(sub_media.run(
            _failover_argv(monkeypatch, tmp_path, urls, draft, ns)))
        await _until(lambda: made and len(made[0].tracks) == 2
                     and all(_carrying(tf, urls[1])
                             for tf in made[0].tracks.values()), 15,
                     "both tracks through the standby")
        feeds = made[0]
        for tf in feeds.tracks.values():
            assert tf.active == urls[1] and tf.role(urls[0]) == 'standby'
        rc = await asyncio.wait_for(sub, 30)
    finally:
        if pub is not None:
            await pub.close()
        relays.close()
    err = capsys.readouterr().err
    assert rc == 0, err
    _each_once_to_the_end(_frames(tmp_path / 'frames.jsonl'), names, objects)
    for n in names:
        mine = [k for t, k in refused if t == n]
        assert mine and set(mine) == {urls[0]}, (n, refused)
        tf = feeds.tracks[n]
        assert tf.stats(urls[0])['objects'] == 0, n
        assert tf.stats(urls[1])['objects'] > 0, n
        assert tf.switches == 0, n
    if late:
        assert [k for t, k in refused if t == names[0]].count(urls[0]) >= 2, \
            refused
    assert feeds.rejoins == 0, err
    assert f"relay lost: {urls[0]}" not in err, err


@requires_certs
@pytest.mark.parametrize('draft, use_quic', [(18, True), (22, False)],
                         ids=['d18-quic', 'd22-wt'])
async def test_relay_refusing_mid_run_is_asked_again_and_stands_by(
        monkeypatch, capsys, tmp_path, draft, use_quic):
    """Both tracks through relay A; relay B refuses them. A's session
    closes: B, made active, refuses, and is asked again on its session,
    never re-dialed; A, re-dialed, carries both tracks on, the gap
    repaired, to the end, and B stands by."""
    objects = _loc_objects(28)
    names = ['v', 'a']
    ns = 'ha-refused/mid-run'
    relays = _Relays(tmp_path, draft)
    made = _media_feeds(monkeypatch)
    refused = _refusals(monkeypatch)
    pub = None
    try:
        relays.start(0)
        relays.start(1)
        urls = [_url(p, use_quic) for p in relays.ports]
        pub = _LocPublisher(ns, names, urls, draft, use_quic, objects,
                            refusing={1})
        await pub.connect(0)
        await pub.connect(1)
        sub = asyncio.ensure_future(sub_media.run(
            _failover_argv(monkeypatch, tmp_path, urls, draft, ns)))
        await _until(lambda: made and len(made[0].tracks) == 2
                     and all(tf.stats(urls[0])['objects'] > 8
                             for tf in made[0].tracks.values()), 15,
                     "both tracks through relay A")
        feeds = made[0]
        start = len(refused)
        feeds.feeds[urls[0]].session.close()
        await _until(lambda: feeds.rejoins == 1
                     and all(_carrying(tf, urls[0])
                             for tf in feeds.tracks.values()), 10,
                     "relay A back, carrying both tracks")
        for tf in feeds.tracks.values():
            assert tf.active == urls[0] and tf.role(urls[1]) == 'standby'
        rc = await asyncio.wait_for(sub, 30)
    finally:
        if pub is not None:
            await pub.close()
        relays.close()
    err = capsys.readouterr().err
    assert rc == 0, err
    _each_once_to_the_end(_frames(tmp_path / 'frames.jsonl'), names, objects)
    assert refused[:start] == [], refused
    for n in names:
        mine = [k for t, k in refused[start:] if t == n]
        assert len(mine) >= 2 and set(mine) == {urls[1]}, (n, refused)
        assert feeds.tracks[n].stats(urls[1])['objects'] == 0, n
    assert feeds.feeds[urls[1]].ups == 1, err
    assert f"relay lost: {urls[1]}" not in err, err


@requires_certs
@pytest.mark.parametrize('draft, use_quic', [(18, True), (22, False)],
                         ids=['d18-quic', 'd22-wt'])
async def test_every_relay_refusing_at_start_exits_2(monkeypatch, capsys,
                                                     tmp_path, draft,
                                                     use_quic):
    """Both relays refuse the tracks: sub_media --ha failover keeps asking
    and exits 2 at the setup timeout, naming each relay's refusal."""
    objects = _loc_objects(8)
    names = ['v', 'a']
    ns = 'ha-refused/all'
    relays = _Relays(tmp_path, draft)
    refused = _refusals(monkeypatch)
    pub = None
    try:
        relays.start(0)
        relays.start(1)
        urls = [_url(p, use_quic) for p in relays.ports]
        pub = _LocPublisher(ns, names, urls, draft, use_quic, objects,
                            refusing={0, 1})
        await pub.connect(0)
        await pub.connect(1)
        args = _failover_argv(monkeypatch, tmp_path, urls, draft, ns,
                              '-t', '4')
        t0 = time.monotonic()
        with pytest.raises(SystemExit) as ex:
            async with asyncio.timeout(20):
                await sub_media.run(args)
        took = time.monotonic() - t0
    finally:
        if pub is not None:
            await pub.close()
        relays.close()
    err = capsys.readouterr().err
    assert ex.value.code == 2, err
    assert 'no relay subscribed in 4 s' in err, err
    for u in urls:
        assert f"{u}: request error" in err, err
    assert {k for _t, k in refused} == set(urls), refused
    assert [k for _t, k in refused].count(urls[0]) >= 3, refused
    assert 4 <= took < 10, (took, err)


# -- sub_media --ha with a relay refusing the catalog -------------------------

def _refuse_catalog(pub, i):
    """The publisher's session to relay `i` refuses the catalog."""
    pub.pubs[i].remove_track(CATALOG_TRACK_NAME)


def _serve_catalog(pub, i):
    p = pub.pubs[i]
    p._by_name[CATALOG_TRACK_NAME] = p.catalog_track


def _catalog_refusals(monkeypatch):
    """Relay key of each refused catalog SUBSCRIBE."""
    seen = []
    join = broadcast.MediaSubscriber._join_catalog

    async def spy(self, session):
        try:
            return await join(self, session)
        except Exception:
            seen.append(next((k for k, f in self.feeds.feeds.items()
                              if f.session is session), None))
            raise
    monkeypatch.setattr(broadcast.MediaSubscriber, '_join_catalog', spy)
    return seen


def _ha_case(kind, ns, urls, draft, use_quic, tmp_path):
    """(publisher, extra sub_media flags, track names) of a LOC (two
    tracks) or MPEG-TS broadcast."""
    if kind == 'loc':
        names = ['v', 'a']
        return (_LocPublisher(ns, names, urls, draft, use_quic,
                              _loc_objects(16)), (), names)
    return (_Publisher(ns, ['feed'], urls, draft, use_quic, _objects(16)),
            ('--ts-out', str(tmp_path / 'out.ts')), ['feed'])


def _feeds_made(monkeypatch, kind):
    made = []
    base = MediaFeeds if kind == 'loc' else MsftsFeeds

    class Feeds(base):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            made.append(self)
    monkeypatch.setattr(sub_media, base.__name__, Feeds)
    return made


def _objects_through(feeds, kind):
    tfs = feeds.tracks.values() if kind == 'loc' else [feeds]
    return [sum(tf.stats(u)['objects'] for u in tf.feeds) for tf in tfs]


@requires_certs
@pytest.mark.parametrize('kind, draft, use_quic, retry', [
    ('loc', 18, True, False), ('loc', 22, False, False),
    ('ts', 22, True, False), ('ts', 18, False, False),
    ('loc', 22, True, True), ('ts', 18, False, True),
], ids=['loc-d18-quic', 'loc-d22-wt', 'ts-d22-quic', 'ts-d18-wt',
        'loc-d22-quic-retry', 'ts-d18-wt-retry'])
async def test_catalog_refused_by_the_first_relay_up(monkeypatch, capsys,
                                                     tmp_path, kind, draft,
                                                     use_quic, retry):
    """The first relay up refuses the catalog: sub_media --ha failover
    takes it from the other relay and the media flows. With `retry` the
    other relay refuses it throughout and the first serves it on a later
    ask."""
    ns = f'ha-catalog/{kind}'
    relays = _Relays(tmp_path, draft)
    made = _feeds_made(monkeypatch, kind)
    refused = _catalog_refusals(monkeypatch)
    pub = None
    try:
        relays.start(0)
        relays.start(1)
        urls = [_url(p, use_quic) for p in relays.ports]
        _dial_late(monkeypatch, urls[1], 0.5)
        pub, extra, names = _ha_case(kind, ns, urls, draft, use_quic,
                                     tmp_path)
        await pub.connect(0)
        await pub.connect(1)
        _refuse_catalog(pub, 0)
        if retry:
            _refuse_catalog(pub, 1)
            asyncio.get_running_loop().call_later(1.5, _serve_catalog,
                                                  pub, 0)
        sub = asyncio.ensure_future(sub_media.run(_failover_argv(
            monkeypatch, tmp_path, urls, draft, ns, *extra)))
        await _until(lambda: made and all(
            n > 8 for n in _objects_through(made[0], kind))
            and len(_objects_through(made[0], kind)) == len(names), 15,
            "media flowing")
        rc = await asyncio.wait_for(sub, 30)
    finally:
        if pub is not None:
            await pub.close()
        relays.close()
    err = capsys.readouterr().err
    assert rc == 0, err
    assert urls[0] in refused, refused
    if retry:
        assert refused.count(urls[0]) >= 2 and urls[1] in refused, refused
    else:
        assert urls[1] not in refused, refused
    if kind == 'loc':
        frames = _frames(tmp_path / 'frames.jsonl')
        for n in names:
            assert any(f['track'] == n for f in frames), n
    else:
        assert (tmp_path / 'out.ts').stat().st_size > 0, err


@requires_certs
@pytest.mark.parametrize('kind, draft, use_quic', [
    ('loc', 18, True), ('ts', 22, False),
], ids=['loc-d18-quic', 'ts-d22-wt'])
async def test_catalog_refused_by_every_relay_exits_2_at_the_timeout(
        monkeypatch, capsys, tmp_path, kind, draft, use_quic):
    """Both relays refuse the catalog: sub_media --ha asks again until the
    setup timeout, then exits 2 naming each relay's last refusal."""
    ns = f'ha-catalog-all/{kind}'
    relays = _Relays(tmp_path, draft)
    refused = _catalog_refusals(monkeypatch)
    pub = None
    try:
        relays.start(0)
        relays.start(1)
        urls = [_url(p, use_quic) for p in relays.ports]
        pub, extra, _ = _ha_case(kind, ns, urls, draft, use_quic, tmp_path)
        await pub.connect(0)
        await pub.connect(1)
        _refuse_catalog(pub, 0)
        _refuse_catalog(pub, 1)
        args = _failover_argv(monkeypatch, tmp_path, urls, draft, ns,
                              *extra, '-t', '4')
        t0 = time.monotonic()
        with pytest.raises(SystemExit) as ex:
            async with asyncio.timeout(20):
                await sub_media.run(args)
        took = time.monotonic() - t0
    finally:
        if pub is not None:
            await pub.close()
        relays.close()
    err = capsys.readouterr().err
    assert ex.value.code == 2, err
    assert 'no catalog received' in err, err
    for u in urls:
        assert f"{u}: request error" in err, err
        assert refused.count(u) >= 3, refused
    assert 4 <= took < 10, (took, err)


@requires_certs
@pytest.mark.parametrize('draft, use_quic', [(18, True), (22, False)],
                         ids=['d18-quic', 'd22-wt'])
async def test_catalog_refused_without_ha_exits_at_once(monkeypatch, capsys,
                                                        tmp_path, draft,
                                                        use_quic):
    """One relay, no --ha: a refused catalog exits 2 at the refusal with
    the "no publisher?" hint."""
    ns = 'no-ha/catalog'
    relays = _Relays(tmp_path, draft, n=1)
    pub = None
    try:
        relays.start(0)
        urls = [_url(relays.ports[0], use_quic)]
        pub = _LocPublisher(ns, ['v'], urls, draft, use_quic,
                            _loc_objects(8))
        await pub.connect(0)
        _refuse_catalog(pub, 0)
        monkeypatch.setattr(sys, 'argv', [
            'sub_media', urls[0], '-k', '--draft', str(draft), '-N', ns,
            '--out', str(tmp_path)])
        args = sub_media.parse_args()
        t0 = time.monotonic()
        with pytest.raises(SystemExit) as ex:
            async with asyncio.timeout(20):
                await sub_media.run(args)
        took = time.monotonic() - t0
    finally:
        if pub is not None:
            await pub.close()
        relays.close()
    err = capsys.readouterr().err
    assert ex.value.code == 2, err
    assert f"no publisher on '{ns}'?" in err, err
    assert took < 5, (took, err)


@requires_certs
async def test_refused_catalog_joins_leave_no_pending_request(monkeypatch,
                                                              tmp_path):
    """d18: five refused catalog joins leave nothing pending: neither the
    joining FETCH's reply nor its done-future."""
    monkeypatch.setattr(broadcast, 'RETRY_FIRST_S', 0.05)
    monkeypatch.setattr(broadcast, 'RETRY_MAX_S', 0.05)
    ns = 'refused/pending'
    relays = _Relays(tmp_path, 18, n=1)
    pub = None
    refused = []
    join = broadcast.MediaSubscriber._join_catalog

    async def counted(self, session):
        try:
            return await join(self, session)
        except Exception:
            refused.append(session)
            raise
    monkeypatch.setattr(broadcast.MediaSubscriber, '_join_catalog', counted)
    try:
        relays.start(0)
        url = _url(relays.ports[0], True)
        pub = _LocPublisher(ns, ['v'], [url], 18, True, _loc_objects(4))
        await pub.connect(0)
        _refuse_catalog(pub, 0)
        async with contextlib.AsyncExitStack() as stack:
            client = MOQTClient('127.0.0.1', relays.ports[0], path='/',
                                use_quic=True, verify_tls=False,
                                supported_drafts=18)
            session = await stack.enter_async_context(client.connect())
            await session.client_session_init()
            sub = broadcast.MediaSubscriber(session, ns)
            task = asyncio.ensure_future(sub.follow_catalog(session, url))
            await _until(lambda: len(refused) >= 5, 10, "five refusals")
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            assert session._pending_requests == {}, session._pending_requests
            assert session._fetch_done_futures == {}, \
                session._fetch_done_futures
            assert sub.catalog_refusals.keys() == {url}
    finally:
        if pub is not None:
            await pub.close()
        relays.close()


# -- hole filling, no I/O ------------------------------------------------------

class _FakeSession:
    def __init__(self):
        self.fetches = []

    def fetch(self, namespace, track, **kw):
        self.fetches.append((kw['start_group'], kw['start_object'],
                             kw['end_group'], kw['end_object']))
        return type('F', (), {'request_id': len(self.fetches)})()

    async def await_fetch_done(self, request_id, timeout=None):
        await asyncio.sleep(3600)

    def unregister_stream_end_handler(self, alias):
        pass


class _Session(_FakeSession):
    """A session MsftsFeeds subscribes through, with _no_io()."""

    def register_stream_end_handler(self, alias, handler):
        pass


def _no_io(monkeypatch):
    """MsftsFeeds' subscriptions are made at once, with no I/O."""
    async def subscribe(self, *a, **kw):
        self.track_alias = 1
    monkeypatch.setattr(broadcast._FeedTrack, 'subscribe', subscribe)


class _Obj:
    status = None
    extensions = None

    def __init__(self, g, o):
        self.group_id, self.object_id = g, o
        self.payload = b'\x47' + bytes([g, o]) + bytes(TS_PACKET - 3)


def _feeds(mode):
    feeds = MsftsFeeds(mode, ['a', 'b'])
    feeds._first.set_result(None)
    got = []
    session = _FakeSession()
    track = MsftsTrackSubscriber(session, 'ns', 't', repair_s=5.0,
                                 on_frame=lambda f, g, o: got.append((g, o)))
    feeds.track = track
    for k in ('a', 'b'):
        f = feeds.feeds[k]
        f.session = _FakeSession()
    return feeds, track, got


def _carry(feeds, key):
    f = feeds.feeds[key]
    f.sub = type('Sub', (), {'track_alias': 1, 'publish_done': None,
                             'unsubscribe': lambda s: 0})()
    feeds.merge.add(key)


def _rx(feeds, key, g, o, sg=0):
    feeds._on_object(feeds.feeds[key], _Obj(g, o), TS_PACKET, 0, g, sg)


async def test_merge_feed_behind_carries_on():
    feeds, track, got = _feeds(MERGE)
    _carry(feeds, 'a')
    _carry(feeds, 'b')
    for o in range(6):
        _rx(feeds, 'a', 0, o)
        if o < 3:
            _rx(feeds, 'b', 0, o)
    feeds._lose(feeds.feeds['a'], 'test')
    for o in range(3, 9):
        _rx(feeds, 'b', 0, o)
    assert got == [(0, o) for o in range(9)]
    st = feeds.stats('b')
    assert (st['objects'], st['copies']) == (3, 6)
    assert feeds.stats('a')['objects'] == 6
    assert track.repairs == 0


async def test_merge_hole_left_by_a_lost_feed_is_taken_over():
    """A feed whose copy of a subgroup started past the next Object due
    is ignored for it; once the carrier is lost it takes it over from
    the next Object due, no FETCH needed."""
    feeds, track, got = _feeds(MERGE)
    _carry(feeds, 'a')
    _carry(feeds, 'b')
    for o in range(4):
        _rx(feeds, 'a', 0, o)
    _rx(feeds, 'b', 0, 5)
    for o in range(4, 7):
        _rx(feeds, 'a', 0, o)
    _rx(feeds, 'b', 0, 6)
    feeds._lose(feeds.feeds['a'], 'test')
    assert feeds._holes == {(0, 0): 7}
    for o in range(6, 10):
        _rx(feeds, 'b', 0, o)
    assert got == [(0, o) for o in range(10)]
    assert track.repairs == 0 and not feeds._holes
    feeds._stream_ended(feeds.feeds['b'], feeds.feeds['b'].sub, 0, 0, True,
                        0)
    _rx(feeds, 'b', 1, 0)
    assert got[-1] == (1, 0)


async def test_failover_fetches_exactly_the_gap():
    feeds, track, got = _feeds(FAILOVER)
    _carry(feeds, 'a')
    feeds.active = 'a'
    for o in range(4):
        _rx(feeds, 'a', 0, o)
    feeds._lose(feeds.feeds['a'], 'test')
    _carry(feeds, 'b')
    feeds._failover(feeds.feeds['a'])
    session = track.session
    _rx(feeds, 'b', 0, 7)
    # Objects 4-6 of group 0 are FETCHed through the standby; 7 on is its.
    assert session is feeds.feeds['b'].session
    assert session.fetches == [(0, 4, 0, 7)]
    assert got == [(0, o) for o in range(4)]
    for o in (4, 5, 6):
        m = _Obj(0, o)
        m.subgroup_id = 0
        track._on_fetch_object(session, m, TS_PACKET, 0, 1)
    assert got == [(0, o) for o in range(8)]


async def test_jitter_under_the_span_floor_loses_no_relay(monkeypatch):
    """One-object groups every 20 ms with 150-300 ms jitter gaps: the
    active relay is kept; a silence past MIN_LOSS_SPAN_S still fails it
    over."""
    clock = [1000.0]
    monkeypatch.setattr(broadcast, '_now', lambda: clock[0])
    feeds, track, got = _feeds(FAILOVER)
    _carry(feeds, 'a')
    feeds.active = 'a'
    lost = []
    feeds.on_lost = lost.append
    a = feeds.feeds['a']
    try:
        g = 0
        for gap in (0.15, 0.3, 0.2, 0.25):
            for _ in range(25):
                clock[0] += 0.02
                _rx(feeds, 'a', g, 0)
                g += 1
            for step in range(int(gap / 0.05)):
                clock[0] += 0.05
                feeds._check_silence()
            assert not lost and feeds.switches == 0, gap
            assert feeds.active == 'a' and a.sub is not None, gap
        assert feeds.stats('a')['objects'] == g
        clock[0] += MIN_LOSS_SPAN_S
        feeds._check_silence()
        assert lost == ['a'] and a.sub is None
        assert feeds.switches == 1 and feeds.active == 'b'
    finally:
        for t in asyncio.all_tasks() - {asyncio.current_task()}:
            t.cancel()


async def test_the_end_waits_for_the_last_objects_and_failover_does_not(
        monkeypatch):
    """FAILOVER: after PUBLISH_DONE TRACK_ENDED the active relay is kept,
    however silent, until its last objects are in. Any other PUBLISH_DONE
    fails over at once."""
    clock = [1000.0]
    monkeypatch.setattr(broadcast, '_now', lambda: clock[0])

    def done(code):
        sub.publish_done = SimpleNamespace(status_code=code)
        feeds._on_done(a, sub, sub.publish_done)
    for code in (SubscribeDoneCode.TRACK_ENDED, SubscribeDoneCode.GOING_AWAY):
        feeds, track, got = _feeds(FAILOVER)
        _carry(feeds, 'a')
        feeds.active = 'a'
        a = feeds.feeds['a']
        sub = a.sub
        for o in range(3):
            clock[0] += 0.02
            _rx(feeds, 'a', 0, o)
        try:
            done(code)
            if code != SubscribeDoneCode.TRACK_ENDED:
                assert feeds.active == 'b' and not track.ended
                continue
            clock[0] += 10 * FIRST_OBJECT_SPAN_S
            feeds._check_silence()
            assert feeds.active == 'a' and not track.ended
            _rx(feeds, 'a', 0, 3)
            feeds._on_received(a, sub)
            assert track.ended and got == [(0, o) for o in range(4)]
        finally:
            for t in asyncio.all_tasks() - {asyncio.current_task()}:
                t.cancel()


async def test_silent_from_subscribe_ok_loses_the_active_relay(monkeypatch):
    """FAILOVER: no object since SUBSCRIBE_OK loses the active relay after
    FIRST_OBJECT_SPAN_S; after its first object the setup timeout holds
    until a group is timed. MERGE keeps the setup timeout."""
    clock = [1000.0]
    monkeypatch.setattr(broadcast, '_now', lambda: clock[0])
    try:
        for mode in (FAILOVER, MERGE):
            feeds, track, got = _feeds(mode)
            _carry(feeds, 'a')
            _carry(feeds, 'b')
            feeds.active = 'a'
            lost = []
            feeds.on_lost = lost.append
            a, b = feeds.feeds['a'], feeds.feeds['b']
            a.last_rx = a.ok_rx = b.last_rx = b.ok_rx = clock[0]
            clock[0] += FIRST_OBJECT_SPAN_S - 0.1
            _rx(feeds, 'b', 0, 0)
            feeds._check_silence()
            assert not lost, mode
            clock[0] += 0.1
            _rx(feeds, 'b', 0, 1)
            feeds._check_silence()
            if mode == MERGE:
                assert not lost
                continue
            assert lost == ['a'] and a.sub is None
            assert feeds.switches == 1 and feeds.active == 'b'
            _rx(feeds, 'b', 0, 2)
            clock[0] += FIRST_OBJECT_SPAN_S + 1
            feeds._check_silence()
            assert lost == ['a'] and feeds.active == 'b'
    finally:
        for t in asyncio.all_tasks() - {asyncio.current_task()}:
            t.cancel()


async def test_one_wait_for_the_first_relay_across_tracks(monkeypatch):
    """MediaFeeds FAILOVER: the tracks attached in turn share one
    LEAD_WAIT_S for the first relay listed, and all start on it once it
    is up."""
    monkeypatch.setattr(broadcast, 'LEAD_WAIT_S', 0.3)

    def subscribe(self, f):
        f.sub = object()
        if not self._first.done():
            self._first.set_result(None)
    monkeypatch.setattr(MsftsFeeds, '_subscribe', subscribe)
    loop = asyncio.get_running_loop()

    def track(n):
        return MsftsTrackSubscriber(_FakeSession(), 'ns', n, repair_s=1.0,
                                    on_frame=lambda *a: None)
    for lead_up in (None, 0.1):
        mf = MediaFeeds(FAILOVER, ['a', 'b'])
        mf.up('b', _FakeSession())
        if lead_up is not None:
            loop.call_later(lead_up, mf.up, 'a', _FakeSession())
        t0 = loop.time()
        try:
            for n in ('v', 's'):
                await mf.attach(track(n))
            took = loop.time() - t0
        finally:
            mf.close()
        want = 'b' if lead_up is None else 'a'
        assert [tf.active for tf in mf.tracks.values()] == [want, want]
        if lead_up is None:
            assert 0.25 <= took < 0.45, took
        else:
            assert took < 0.25, took


async def test_relays_refusing_in_turn_are_asked_at_the_retry_pace(
        monkeypatch):
    """FAILOVER with retry_refused, both relays refusing: a refusal fails
    over to a relay not waiting to ask again, so each is asked again no
    sooner than RETRY_FIRST_S after its last ask."""
    monkeypatch.setattr(broadcast, 'RETRY_FIRST_S', 0.05)
    monkeypatch.setattr(broadcast, 'RETRY_MAX_S', 0.1)
    loop = asyncio.get_running_loop()
    asked = []

    def subscribe(self, f):
        asked.append((f.key, loop.time()))
        loop.call_soon(self._refused, f, f.session, RuntimeError('refused'))
    monkeypatch.setattr(MsftsFeeds, '_subscribe', subscribe)
    feeds = MsftsFeeds(FAILOVER, ['a', 'b'], retry_refused=True)
    feeds._first.set_result(None)
    feeds.track = MsftsTrackSubscriber(_FakeSession(), 'ns', 't')
    feeds.up('a', _FakeSession())
    feeds.up('b', _FakeSession())
    await asyncio.sleep(0.5)
    feeds.close()
    for k in ('a', 'b'):
        t = [at for key, at in asked if key == k]
        assert len(t) >= 3, asked
        gaps = [y - x for x, y in zip(t, t[1:])]
        assert min(gaps) >= 0.045, (k, gaps)
    assert len(asked) < 30, len(asked)


async def test_failover_into_a_later_group_fetches_tail_and_head():
    feeds, track, got = _feeds(FAILOVER)
    _carry(feeds, 'a')
    feeds.active = 'a'
    for o in range(4):
        _rx(feeds, 'a', 0, o)
    feeds._lose(feeds.feeds['a'], 'test')
    _carry(feeds, 'b')
    feeds._failover(feeds.feeds['a'])
    assert feeds.active == 'b' and feeds.switches == 1
    _rx(feeds, 'b', 2, 3)
    # Group 0 from Object 4 to its end, all of group 1, group 2 to 3.
    assert sorted(track.session.fetches) == [(0, 4, 0, 0), (1, 0, 1, 0),
                                             (2, 0, 2, 3)]


@pytest.mark.parametrize('deadline_s', [0.0, 0.5], ids=['hold', 'deadline'])
async def test_loc_failover_mid_group_fetches_skipped_groups(deadline_s):
    """A LOC track's failover lands partway into a group with whole
    groups skipped: one FETCH brings the skipped groups and the landing
    group's head."""
    feeds, _track, got = _feeds(FAILOVER)
    loc = LocTrackSubscriber(_FakeSession(), 'ns', 't',
                             on_frame=lambda f, g, o: got.append((g, o)))
    track = feeds.track = _LocRepair(loc, 5.0, deadline_s)
    _carry(feeds, 'a')
    feeds.active = 'a'
    try:
        for o in range(4):
            _rx(feeds, 'a', 0, o)
        feeds._lose(feeds.feeds['a'], 'test')
        _carry(feeds, 'b')
        feeds._failover(feeds.feeds['a'])
        _rx(feeds, 'b', 3, 5)
        session = feeds.feeds['b'].session
        assert track.session is session
        # Group 0 from Object 4, then groups 1-2 and group 3 to Object 5.
        assert sorted(session.fetches) == [(0, 4, 0, 0), (1, 0, 3, 5)]
        assert got == [(0, o) for o in range(4)]
    finally:
        for t in asyncio.all_tasks() - {asyncio.current_task()}:
            t.cancel()


async def test_repair_falls_back_to_a_relay_that_has_the_range():
    """A relay that never had a group refuses its FETCH: the repair asks
    the next live relay for the same range."""
    class Refusing(_FakeSession):
        async def await_fetch_done(self, request_id, timeout=None):
            return False

        def cancel_fetch(self, request_id):
            return False
    a, b = Refusing(), _FakeSession()
    got = []
    track = MsftsTrackSubscriber(a, 'ns', 't', repair_s=5.0,
                                 on_frame=lambda f, g, o: got.append((g, o)))
    track.repair_sources = lambda: [a, b]
    for o in range(3):
        track._on_object(_Obj(0, o), TS_PACKET, 0, 0, 0)
    track._stream_ended(0, 0, clean=True)
    track._on_object(_Obj(2, 0), TS_PACKET, 0, 2, 0)
    await asyncio.sleep(0.05)
    assert a.fetches == [(1, 0, 1, 0)] and b.fetches == [(1, 0, 1, 0)]
    assert track.repairs == 2 and track.repairs_expired == 0
    for o in range(2):
        m = _Obj(1, o)
        m.subgroup_id = 0
        track._on_fetch_object(b, m, TS_PACKET, 0, 1)
    assert got[:5] == [(0, 0), (0, 1), (0, 2), (1, 0), (1, 1)]
    for t in asyncio.all_tasks() - {asyncio.current_task()}:
        t.cancel()


# -- a publisher restarted behind the relays, no I/O ------------------------

async def _behind(monkeypatch, mode, restarts=True):
    """MsftsFeeds over relays a and b, as sub_media --ha makes it, both
    up (both carrying in MERGE, a in FAILOVER); the frames out and the
    clock it reads."""
    clock = [1000.0]
    monkeypatch.setattr(broadcast, '_now', lambda: clock[0])
    _no_io(monkeypatch)
    feeds = MsftsFeeds(mode, ['a', 'b'], publisher_restarts=restarts)
    feeds._first.set_result(None)
    got = []
    feeds.track = MsftsTrackSubscriber(
        _Session(), 'ns', 't', on_frame=lambda f, g, o: got.append((g, o)))
    feeds.up('a', _Session())
    feeds.up('b', _Session())
    await asyncio.sleep(0)
    return feeds, got, clock


def _send(feeds, clock, keys, groups, n=4):
    """Objects 0 to n - 1 of each of `groups`, GROUP_S apart, each from
    every relay of `keys` in turn; their streams end after them."""
    for g in groups:
        for o in range(n):
            clock[0] += GROUP_S / n
            for k in keys:
                _rx(feeds, k, g, o)
        for k in keys:
            f = feeds.feeds[k]
            feeds._stream_ended(f, f.sub, g, 0, True, 0)


def _locs(groups, n=4):
    return [(g, o) for g in groups for o in range(n)]


@pytest.mark.parametrize('mode', [MERGE, FAILOVER])
async def test_relays_forwarding_a_restart_start_the_track_over(
        monkeypatch, mode):
    """The relays keep their subscriptions and forward the restarted
    publisher's groups from 0: dropped below the floor until an Object 0
    comes a group's time (at least MIN_LOSS_SPAN_S) after the first, with
    nothing else from any relay; the track starts over there."""
    feeds, got, clock = await _behind(monkeypatch, mode)
    keys = ['a', 'b'] if mode == MERGE else ['a']
    try:
        _send(feeds, clock, keys, range(100, 120))
        _send(feeds, clock, keys, range(8))
        assert feeds.restarts == 1
        first = int(MIN_LOSS_SPAN_S / GROUP_S)
        assert got == _locs(range(100, 120)) + _locs(range(first, 8))
        if mode == MERGE:
            st = feeds.stats('b')
            assert st['copies'] >= len(_locs(range(first, 8)))
    finally:
        for t in asyncio.all_tasks() - {asyncio.current_task()}:
            t.cancel()


@pytest.mark.parametrize('mode', [MERGE, FAILOVER])
async def test_stray_old_objects_start_nothing(monkeypatch, mode):
    """An old Object 0 now and then among live objects, or a run of old
    objects shorter than a group's time: no restart."""
    feeds, got, clock = await _behind(monkeypatch, mode)
    keys = ['a', 'b'] if mode == MERGE else ['a']
    try:
        _send(feeds, clock, keys, range(100, 120))
        for g in range(120, 130):
            _send(feeds, clock, keys, [g])
            _rx(feeds, 'a', 105, 0)
        _send(feeds, clock, ['a'], [3])
        _send(feeds, clock, keys, range(130, 132))
        assert feeds.restarts == 0
        assert got == _locs(range(100, 132))
    finally:
        for t in asyncio.all_tasks() - {asyncio.current_task()}:
            t.cancel()


async def test_one_relay_below_while_the_other_delivers_starts_nothing(
        monkeypatch):
    """MERGE: relay a sends only old groups while relay b goes on."""
    feeds, got, clock = await _behind(monkeypatch, MERGE)
    try:
        _send(feeds, clock, ['a', 'b'], range(100, 120))
        for g in range(8):
            _send(feeds, clock, ['a'], [g])
            _send(feeds, clock, ['b'], [120 + g])
        assert feeds.restarts == 0
        assert got == _locs(range(100, 128))
    finally:
        for t in asyncio.all_tasks() - {asyncio.current_task()}:
            t.cancel()


async def test_without_the_option_relays_forwarding_a_restart_stall(
        monkeypatch):
    feeds, got, clock = await _behind(monkeypatch, MERGE, restarts=False)
    try:
        _send(feeds, clock, ['a', 'b'], range(100, 120))
        _send(feeds, clock, ['a', 'b'], range(8))
        assert feeds.restarts == 0
        assert got == _locs(range(100, 120))
    finally:
        for t in asyncio.all_tasks() - {asyncio.current_task()}:
            t.cancel()


@pytest.mark.parametrize('mode', [MERGE, FAILOVER])
async def test_a_new_subscription_below_the_floor_alone_restarts(
        monkeypatch, mode):
    """The relays end their subscriptions; the first relay to subscribe
    again, alone, brings the new run below the floor: the track starts
    over at its first object. Below the newest group but not the floor,
    it does not."""
    for start, want in ((3, 1), (115, 0)):
        feeds, got, clock = await _behind(monkeypatch, mode)
        keys = ['a', 'b'] if mode == MERGE else ['a']
        try:
            _send(feeds, clock, keys, range(100, 120))
            for k in keys:
                feeds._lost(feeds.feeds[k], 'PUBLISH_DONE')
            await asyncio.sleep(0)
            f = feeds.feeds['b']
            if mode == MERGE:
                feeds.down('b')
                feeds.up('b', _Session())
                await asyncio.sleep(0)
            assert f.sub is not None and feeds.feeds['a'].sub is None
            _send(feeds, clock, ['b'], range(start, start + 3))
            assert feeds.restarts == want, start
            if want:
                assert got == _locs(range(100, 120)) + _locs(range(3, 6))
        finally:
            for t in asyncio.all_tasks() - {asyncio.current_task()}:
                t.cancel()


async def test_a_new_subscription_below_the_floor_waits_for_a_carrier(
        monkeypatch):
    """MERGE: relay a subscribes again below the floor while relay b
    carries live objects: no restart, a's objects are dropped."""
    feeds, got, clock = await _behind(monkeypatch, MERGE)
    try:
        _send(feeds, clock, ['a', 'b'], range(100, 120))
        feeds.down('a')
        feeds.up('a', _Session())
        await asyncio.sleep(0)
        for g in range(4):
            _send(feeds, clock, ['a'], [g])
            _send(feeds, clock, ['b'], [120 + g])
        assert feeds.restarts == 0
        assert got == _locs(range(100, 124))
    finally:
        for t in asyncio.all_tasks() - {asyncio.current_task()}:
            t.cancel()


def test_ha_defaults(monkeypatch):
    base = ['sub_media', 'moqt://a:4433', 'moqt://b:4433', '-N', 'n', '--analyze']
    monkeypatch.setattr(sys, 'argv', base + ['--ha', 'failover'])
    args = sub_media.parse_args()
    assert (args.repair, args.keepalive) == (sub_media.FAILOVER_REPAIR_MS, sub_media.HA_KEEPALIVE_S)
    monkeypatch.setattr(sys, 'argv', base + ['--ha', 'merge', '--keepalive', '3'])
    args = sub_media.parse_args()
    assert (args.repair, args.keepalive) == (0, 3.0)
