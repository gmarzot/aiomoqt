"""draft-marzot-moq-client-analytics behaviours beyond metric sets: a
catalog naming several analytics tracks, each honoured; a collection
point's REDIRECT, and its GOAWAY on an analytics track's request stream,
followed as the same reporter with `sequence` going on, by the library,
sub_media and pub_media, and on a client's `.session/analytics`; the
client's own report request from the media tools' flag. Raw QUIC and
WebTransport, two tracks on one session."""
import asyncio
import contextlib
import contextvars
import gc
import json
import logging
import os
import shutil
import subprocess
import sys
import time
import weakref
from collections import Counter, defaultdict

import pytest

from aiomoqt import client as client_mod
from aiomoqt import session_metrics
from aiomoqt.client import MOQTClient
from aiomoqt.media import analytics
from aiomoqt.media.analytics import AnalyticsReporter, Move
from aiomoqt.media.catalog import Catalog
from aiomoqt.server import MOQTServer
from aiomoqt.session_analytics import AnalyticsOffer, AnalyticsTrack
from aiomoqt.tests import _procs
from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._otlp import Collector
from aiomoqt.tests._relay_wait import until_published
from aiomoqt.tests.test_media_analytics import _Watch
from aiomoqt.tests.test_pub_media_service import _serve, _stop, _until, _url
from aiomoqt.protocol import _MOQTSessionMixin, control_log
from aiomoqt.session_analytics import SessionAnalytics
from aiomoqt.tests import test_relay_client_reports as _reports
from aiomoqt.tests.test_relay_client_reports import (
    _asking, _client_reports, _end, _own, _relay)
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.tools import pub_media, sub_media
from aiomoqt.tools.relay_client_reports import PUBLISH
from aiomoqt.track import SubscribedTrack

_QUIC_WT = pytest.mark.parametrize('use_quic', [True, False],
                                   ids=['quic', 'wt'])


def _argv(monkeypatch, tool, *argv):
    monkeypatch.setattr(sys, 'argv', [tool, *argv])
    return (pub_media if tool == 'pub_media' else sub_media).parse_args()


@pytest.fixture
def reporters(monkeypatch):
    """Every AnalyticsReporter started in the test."""
    seen = []
    start = AnalyticsReporter.start

    async def spy(self):
        seen.append(self)
        await start(self)
    monkeypatch.setattr(AnalyticsReporter, 'start', spy)
    return seen


# -- several analytics tracks in a catalog -------------------------------------

def _entry(name, ns='a/%reporterId%', **extra):
    return {'namespace': ns, 'name': name, 'packaging': 'moqanalytics',
            'isLive': True, 'role': 'metrics',
            'mimeType': 'application/moq-analytics+json', **extra}


def _tracks(*entries):
    return Catalog.from_dict({'version': 1, 'tracks': [],
                              'publishTracks': list(entries)}).publishTracks


def test_every_analytics_track_of_a_catalog_is_found():
    """Each JSON analytics entry, in order, with its own interval, sets
    and collector; one naming the same track at the same place again, and
    entries that are not JSON analytics tracks, are left out."""
    tracks = _tracks(
        _entry('fast', metricSets=['playback'], reportInterval=500),
        _entry('log', role='log'),
        _entry('slow', metricSets=['transport'], reportInterval=10000,
               connectionURI='moqt://c.example:4443'),
        _entry('fast', reportInterval=900),
        _entry('cbor', mimeType='application/moq-analytics+cbor'),
        _entry('slow', reportInterval=700))
    got = analytics.find_requests(tracks)
    assert [(r.track, r.interval_ms, r.metric_sets, r.connection_uri)
            for r in got] == [
        ('fast', 500, ('playback',), None),
        ('slow', 10000, ('transport',), 'moqt://c.example:4443'),
        ('slow', 700, None, None)]
    assert analytics.find_request(tracks) == got[0]
    assert analytics.find_requests(None) == []


def test_a_redirect_names_the_move():
    assert analytics.redirect_move((b'moqt://b:1/', (b'x', b'y/z'), b't')) \
        == Move('REDIRECT', 'moqt://b:1/', 'x/y\\/z', 't')
    assert analytics.redirect_move((b'', (), b'')) == Move('REDIRECT')
    assert analytics.redirect_move((b'', (b'\xff',), b't')) is None


async def test_end_while_a_report_is_made_sends_one_final_report():
    """end() while a report waits for its figures: that report goes as
    the final one, and none follows it."""
    class _Reporter(AnalyticsReporter):
        producing = True
    sent = []

    class _Out:
        async def write(self, group, obj, payload, **kw):
            sent.append(json.loads(payload))

    class _Sets:
        """The session set, its figures taken when `taken` resolves."""

        def __init__(self):
            self.taken = None

        async def refresh(self):
            self.taken = asyncio.get_running_loop().create_future()
            await self.taken

        def __call__(self, now_ms):
            return [{'type': 'session', 'id': 'session:1',
                     'timestamp': now_ms}]
    sets = _Sets()
    r = _Reporter(None, 'a/%reporterId%', 'subscriber', sets,
                  reporter_id='0123456789abcdef')
    r._production = task = asyncio.ensure_future(r.produce(_Out()))
    await _until(lambda: sets.taken is not None, 2)
    r.end(0, 'bye')
    sets.taken.set_result(None)
    await asyncio.wait_for(task, 2)
    assert [rep['sets'][0].get('ended') for rep in sent] == [True]
    assert r.sequence == 1


# -- the report request flag ---------------------------------------------------

@pytest.mark.parametrize('tool', ['pub_media', 'sub_media'])
def test_report_request_flags(monkeypatch, capsys, tool):
    url = 'moqt://localhost:1/'
    a = _argv(monkeypatch, tool, url, '--session-analytics')
    assert a.report_request is None
    a = _argv(monkeypatch, tool, url, '--session-analytics',
              '--session-analytics-request', 'transport, subscription',
              '--session-analytics-request-interval', '4')
    assert a.report_request == {'metricSets': ['transport', 'subscription'],
                                'reportInterval': 4000}
    a = _argv(monkeypatch, tool, url, '--session-analytics',
              '--session-analytics-request-interval', '0.1')
    assert a.report_request == {'reportInterval': 100}
    for argv, error in (
            (['--session-analytics-request', 'transport'],
             '--session-analytics-request needs --session-analytics'),
            (['--session-analytics', '--session-analytics-request', 'qoe'],
             '--session-analytics-request: unknown qoe'),
            (['--session-analytics',
              '--session-analytics-request-interval', '0'],
             '--session-analytics-request-interval: finite, 1 ms or more'),
            (['--session-analytics',
              '--session-analytics-request-interval', '0.0004'],
             '--session-analytics-request-interval: finite, 1 ms or more'),
            (['--session-analytics',
              '--session-analytics-request-interval', 'nan'],
             '--session-analytics-request-interval: finite, 1 ms or more'),
            (['--session-analytics',
              '--session-analytics-request-interval', 'inf'],
             '--session-analytics-request-interval: finite, 1 ms or more')):
        with pytest.raises(SystemExit):
            _argv(monkeypatch, tool, url, *argv)
        assert error in capsys.readouterr().err


# -- a collection point that moves analytics tracks ----------------------------

class _CollectionPoint:
    """A MOQTServer taking PUBLISHes under `prefix` (or each of several). `plan[name]` says
    what becomes of the PUBLISH of track `name`, each once: ('redirect',
    uri, namespace, track), ('goaway', uri, after so many reports), or
    'refuse'; any other is taken. Keeps the reports by full track name
    and each PUBLISH_DONE's request."""

    def __init__(self, use_quic, prefix='an', plan=None, cert=CERT,
                 key=KEY):
        self.port = _procs.free_udp_port()
        self.use_quic = use_quic
        self.prefix = prefix
        self.plan = dict(plan or {})
        self.cert, self.key = cert, key
        self.reports = {}
        self.publishes = []
        self.done = []
        # Full track name -> ids of the sessions that PUBLISHed it.
        self.sessions = {}

    @property
    def url(self):
        return _url(self.port, self.use_quic)

    async def __aenter__(self):
        self.server = MOQTServer(
            host='localhost', port=self.port, certificate=self.cert,
            private_key=self.key, path='/', use_quic=self.use_quic,
            supported_drafts=22)
        self.server.register_session_handler(self._session)
        self._handle = await self.server.serve()
        return self

    async def __aexit__(self, *exc):
        await self.server.close_sessions(timeout=1.0)
        self._handle.close()

    def _session(self, s):
        # Weak: a handler the session holds must not hold it.
        ref = weakref.ref(s)
        prefixes = ((self.prefix,) if isinstance(self.prefix, str)
                    else self.prefix)
        for prefix in prefixes:
            s.register_publish_route(prefix,
                                     lambda msg: self._publish(ref(), msg))

    def _publish(self, s, msg):
        ns = '/'.join(p.decode() for p in msg.track_namespace)
        name = msg.track_name.decode()
        key = (ns, name)
        self.publishes.append((key, msg.request_id))
        self.sessions.setdefault(key, []).append(id(s))
        act = self.plan.pop(name, None)
        if act == 'refuse':
            s.subscribe_error(msg.request_id, 0x4, 'refused')
            return
        if act is not None and act[0] == 'redirect':
            _, uri, to_ns, to_name = act
            s.redirect(msg, namespace=tuple(p.encode() for p in
                                            to_ns.split('/')),
                       track_name=to_name.encode(),
                       connect_uri=uri.encode())
            return
        got = self.reports.setdefault(key, [])
        goaway = act if act is not None and act[0] == 'goaway' else None
        rid = msg.request_id
        ref = weakref.ref(s)

        def on(m, *_):
            if not m.payload:
                return
            got.append(json.loads(bytes(m.payload)))
            if goaway is not None and len(got) == goaway[2]:
                ref().goaway(new_session_uri=goaway[1], request_id=rid)
        s._track_aliases[msg.track_alias] = rid
        s.register_object_handler(msg.track_alias, on)
        s.register_publish_done_handler(
            rid, lambda _done: self.done.append(key))
        s.publish_ok(msg, forward=1)


def _session_sets(now_ms):
    return [analytics.metric_set('session', 'session:1', now_ms,
                                 state='established')]


@contextlib.asynccontextmanager
async def _dial(url, use_quic, ca=None):
    """A session to `url` on localhost, verified against `ca` if given."""
    port = int(url.rsplit(':', 1)[1].strip('/'))
    client = MOQTClient('localhost', port, path='/', use_quic=use_quic,
                        verify_tls=ca is not None, ca_file=ca,
                        supported_drafts=22)
    async with client.connect() as s:
        await s.client_session_init()
        yield s


class _Reporters:
    """Analytics tracks of one reporter on a session, each followed where
    its collection point moves it; `now[name]` is the track that went on
    from the one first named `name`."""

    def __init__(self, session, use_quic, ca=None):
        self.session, self.use_quic, self.ca = session, use_quic, ca
        self.id = analytics.new_reporter_id()
        self.now = {}
        self.ended = []
        self._stack = contextlib.AsyncExitStack()
        self._tasks = set()

    async def start(self, name, namespace='an/%reporterId%'):
        r = AnalyticsReporter(self.session, namespace, 'subscriber',
                              _session_sets, track=name, interval_ms=500,
                              reporter_id=self.id)
        r.on_moved = self._moved
        await r.start()
        self.now[name] = r
        return r

    async def _connect(self, uri):
        stack = contextlib.AsyncExitStack()
        s = await stack.enter_async_context(_dial(uri, self.use_quic,
                                                  self.ca))
        return s, stack

    def _moved(self, r):
        task = asyncio.ensure_future(self._follow(r))
        self._tasks.add(task)

    async def _follow(self, r):
        name = next(k for k, v in self.now.items() if v is r)
        got = await analytics.follow_move(r, self._connect)
        if got is None:
            self.ended.append(name)
            return
        new, stack = got
        new.on_moved = self._moved
        self.now[name] = new
        if stack is not None:
            self._stack.push_async_exit(stack)

    async def close(self):
        for r in self.now.values():
            r.close()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self._stack.aclose()


def _ignore(*_):
    pass


def _seqs(reports):
    return [r['sequence'] for r in reports]


@requires_certs
@_QUIC_WT
async def test_tracks_move_to_another_collection_point(pki, use_quic):
    """Two tracks on one verified session to collection point A: A refuses
    the first with a REDIRECT naming B and another track, and moves the
    second to B with a GOAWAY on its request stream after two reports.
    Both go on at B as the same reporter: the first from report 0, the
    second numbering on from its last at A, which gets PUBLISH_DONE."""
    ca, cert, key = pki
    async with _CollectionPoint(use_quic, cert=cert, key=key) as b, \
            _CollectionPoint(use_quic, cert=cert, key=key, plan={
                'one': ('redirect', b.url, 'an/moved', 'one-b'),
                'two': ('goaway', b.url, 2)}) as a, \
            _dial(a.url, use_quic, ca) as s:
        rs = _Reporters(s, use_quic, ca)
        try:
            await rs.start('one')
            two = await rs.start('two')
            key = (f'an/{rs.id}', 'two')
            await _until(lambda: len(b.reports.get(('an/moved', 'one-b'),
                                                   ())) >= 2
                         and len(b.reports.get(key, ())) >= 2, 10)
            assert rs.now['two'] is not two
            assert s not in (rs.now['one'].session, rs.now['two'].session)
        finally:
            await rs.close()
    first = b.reports[('an/moved', 'one-b')]
    assert _seqs(first)[:2] == [0, 1]
    at_a, at_b = a.reports[key], b.reports[key]
    assert _seqs(at_a) == [0, 1, *_seqs(at_a)[2:]]
    assert _seqs(at_b)[0] == two.sequence > _seqs(at_a)[-1]
    assert _seqs(at_b) == sorted(set(_seqs(at_b)))
    assert key in a.done
    _never_ended(at_a)
    assert (f'an/{rs.id}', 'one') not in a.reports
    for report in (*first, *at_a, *at_b):
        assert report['reporter'] == {'id': rs.id}
    assert rs.ended == []


@requires_certs
@_QUIC_WT
async def test_moves_to_another_uri_need_a_verified_server(pki, caplog,
                                                          use_quic):
    """On a session that did not verify A, A's REDIRECT and GOAWAY naming
    B are not followed, each with one INFO line: the redirected track
    stops, the other goes on reporting at A."""
    ca, cert, key = pki
    caplog.set_level(logging.INFO, logger=analytics.logger.name)
    async with _CollectionPoint(use_quic, cert=cert, key=key) as b, \
            _CollectionPoint(use_quic, cert=cert, key=key, plan={
                'one': ('redirect', b.url, 'an/moved', 'one-b'),
                'two': ('goaway', b.url, 2)}) as a, \
            _dial(a.url, use_quic) as s:
        rs = _Reporters(s, use_quic)
        try:
            one = await rs.start('one')
            two = await rs.start('two')
            key = (f'an/{rs.id}', 'two')
            await _until(lambda: len(a.reports.get(key, ())) >= 4, 10)
            # Before rs.close(), whose PUBLISH_DONE can reach A.
            assert not b.publishes and key not in a.done
        finally:
            await rs.close()
    assert rs.now == {'one': one, 'two': two}
    assert one.refused is not None and one.moved is None
    assert two.moved is None and _seqs(a.reports[key])[:4] == [0, 1, 2, 3]
    lines = [r.getMessage() for r in caplog.records
             if r.levelno == logging.INFO and 'not moved by' in r.getMessage()]
    assert lines == [
        f"ANALYTICS: an/{rs.id} track=one not moved by REDIRECT to {b.url}: "
        f"the server's certificate is not verified; not reporting",
        f"ANALYTICS: an/{rs.id} track=two not moved by GOAWAY to {b.url}: "
        f"the server's certificate is not verified; reporting here"]


@requires_certs
@_QUIC_WT
async def test_tracks_move_on_the_same_session(use_quic):
    """A REDIRECT naming no URI moves the first track to another name on
    the session; a GOAWAY naming none makes the second PUBLISH again
    under its own name, after PUBLISH_DONE, its reports numbering on."""
    async with _CollectionPoint(use_quic, plan={
            'one': ('redirect', '', 'an/again', 'one-b'),
            'two': ('goaway', '', 2)}) as a, _dial(a.url, use_quic) as s:
        rs = _Reporters(s, use_quic)
        try:
            await rs.start('one')
            two = await rs.start('two')
            key = (f'an/{rs.id}', 'two')
            await _until(lambda: len(a.reports.get(('an/again', 'one-b'),
                                                   ())) >= 2
                         and len(a.reports.get(key, ())) >= 4, 10)
            assert rs.now['one'].session is rs.now['two'].session is s
        finally:
            await rs.close()
    names = [k for k, _ in a.publishes]
    assert names.count(key) == 2 and key in a.done
    assert _seqs(a.reports[('an/again', 'one-b')])[:2] == [0, 1]
    seqs = _seqs(a.reports[key])
    assert seqs[:2] == [0, 1] and seqs == sorted(set(seqs))
    assert two.sequence in seqs


@requires_certs
@_QUIC_WT
async def test_a_track_redirected_round_and_round_stops(use_quic):
    """REDIRECTs that never let the track in: past MAX_MOVES in a row the
    reporter stops. A plain refusal is not followed."""
    plan = {f'r{i}': ('redirect', '', 'an', f'r{i + 1}') for i in range(9)}
    async with _CollectionPoint(use_quic, plan={**plan, 'no': 'refuse'}) \
            as a, _dial(a.url, use_quic) as s:
        rs = _Reporters(s, use_quic)
        try:
            await rs.start('r0', namespace='an')
            no = await rs.start('no', namespace='an')
            await _until(lambda: rs.ended, 10)
            await asyncio.sleep(0.3)
        finally:
            await rs.close()
    assert rs.ended == ['r0']
    assert [k[1] for k, _ in a.publishes if k[1].startswith('r')] == [
        f'r{i}' for i in range(analytics.MAX_MOVES + 1)]
    assert no.refused is not None and no.moved is None
    assert rs.now['no'] is no


# -- sub_media: several catalog tracks, and their moves ------------------------

async def _watch(session, r, got):
    """Subscribe to reporter `r`'s track: its reports and Group IDs in
    got[r.trackname]."""
    reports, groups = got.setdefault(r.trackname, ([], []))

    def on(msg, _size, _recv_us, group, _subgroup):
        if msg.payload:
            reports.append(json.loads(bytes(msg.payload)))
            groups.append(group)
    await SubscribedTrack(session, r.namespace, r.trackname,
                          on_object=on).subscribe(timeout=5)


async def _serve_pki(port, use_quic, pki):
    """The interop relay on `port` with the PKI's certificate."""
    relay._announced.clear()
    relay._tracks.clear()
    srv = relay._build_server('localhost', port, pki[1], pki[2],
                              use_quic=use_quic, draft=22)
    return srv, await srv.serve()


def _second_entry(monkeypatch, **fields):
    """pub_media's catalogs carry a second analytics entry: its own,
    renamed `name2` with `fields`."""
    to_dict = Catalog.to_dict

    def with_second(self, *a, **kw):
        d = to_dict(self, *a, **kw)
        tracks = d.get('publishTracks')
        if tracks:
            d['publishTracks'] = [*tracks, {**tracks[0], 'name': 'analytics2',
                                            **fields}]
        return d
    monkeypatch.setattr(Catalog, 'to_dict', with_second)


@requires_certs
@_QUIC_WT
async def test_sub_media_reports_on_each_catalog_track(monkeypatch,
                                                       reporters, use_quic):
    """A catalog with two analytics tracks: sub_media reports on both,
    as one reporter, each with its own sets and interval and its own
    sequence from 0, and each sends its own final report on exit."""
    _second_entry(monkeypatch, metricSets=['session', 'transport'],
                  reportInterval=1000)
    port = _procs.free_udp_port()
    url, ns = _url(port, use_quic), f'two/{port}'
    pub_args = _argv(monkeypatch, 'pub_media', url, '-k', '-t', '7',
                     '--stats', '0', '--pub-ns', '-N', ns,
                     '--analytics-interval', '0.5')
    sub_args = _argv(monkeypatch, 'sub_media', url, '-k', '-N', ns,
                     '--analyze', '-t', '5', '-i', '1', '--analytics',
                     'auto')
    srv, handle = await _serve(port, use_quic, 22)
    try:
        async with _Watch(port, use_quic, 22) as watch:
            pub = asyncio.ensure_future(pub_media.run(pub_args))
            await _until(lambda: relay._announced or pub.done(), 10)
            sub = asyncio.ensure_future(sub_media.run(sub_args))
            await _until(lambda: len(reporters) == 3 or sub.done(), 10)
            subs = [r for r in reporters if r.role == 'subscriber']
            got = {}
            for r in subs:
                await until_published(r.namespace, [r.trackname])
                await _watch(watch.session, r, got)
            assert await asyncio.wait_for(sub, 20) == 0
            await asyncio.wait_for(pub, 20)
    finally:
        await _stop(srv, handle)
    assert sorted(r.trackname for r in subs) == ['analytics', 'analytics2']
    assert len({r.reporter_id for r in subs}) == 1
    rid = subs[0].reporter_id
    (full, _), (small, groups) = got['analytics'], got['analytics2']
    for reports in (full, small):
        assert _seqs(reports)[0] == 0
        assert _seqs(reports) == sorted(set(_seqs(reports)))
        assert all(r['reporter'] == {'id': rid} for r in reports)
    assert {'inbound-track', 'subscription'} <= {
        s['type'] for s in full[-1]['sets']}
    assert {s['type'] for r in small for s in r['sets']} == {
        'session', 'transport'}
    for reports in (full, small):
        assert all(s.get('ended') for s in reports[-1]['sets'])
        assert not any(s.get('ended') for s in reports[-2]['sets'])
    # The final report goes at exit, whatever the interval.
    gaps = [b - a for a, b in zip(groups[:-1], groups[1:-1])]
    assert all(g >= 900 for g in gaps), gaps
    assert len(small) < len(full)
    # PUBLISH_DONE on both when the tool exits.
    assert all(s.done for r in subs for s in r.subscriptions)


@requires_certs
@_QUIC_WT
async def test_sub_media_follows_its_collection_points(monkeypatch, pki,
                                                       reporters, use_quic):
    """The catalog's two tracks name collector A: A REDIRECTs the first
    to collector B under another name and moves the second there with a
    GOAWAY after two reports. sub_media, verifying them with --ca-file,
    reports on at B, as the same reporter, the second numbering on."""
    ca, cert, key = pki
    _second_entry(monkeypatch)
    port = _procs.free_udp_port()
    url, ns = _url(port, use_quic), f'mv/{port}'
    async with _CollectionPoint(use_quic, prefix='mv', cert=cert,
                                key=key) as b, \
            _CollectionPoint(use_quic, prefix='mv', cert=cert, key=key,
                             plan={
                'analytics': ('redirect', b.url, 'mv/moved', 'r'),
                'analytics2': ('goaway', b.url, 2)}) as a:
        pub_args = _argv(monkeypatch, 'pub_media', url, '-k', '-t', '8',
                         '--stats', '0', '--pub-ns', '-N', ns,
                         '--analytics-interval', '0.5',
                         '--analytics-collector', a.url)
        sub_args = _argv(monkeypatch, 'sub_media', url, '--ca-file', ca,
                         '-N', ns, '--analyze', '-t', '6', '-i', '1',
                         '--analytics', 'auto')
        srv, handle = await _serve_pki(port, use_quic, pki)
        try:
            pub = asyncio.ensure_future(pub_media.run(pub_args))
            await _until(lambda: relay._announced or pub.done(), 10)
            assert await asyncio.wait_for(sub_media.run(sub_args), 30) == 0
            await asyncio.wait_for(pub, 20)
        finally:
            await _stop(srv, handle)
    rid = next(r.reporter_id for r in reporters if r.role == 'subscriber')
    track = f'{ns}/analytics/{rid}'
    assert _seqs(b.reports[('mv/moved', 'r')])[:2] == [0, 1]
    at_a, at_b = (a.reports[(track, 'analytics2')],
                  b.reports[(track, 'analytics2')])
    assert _seqs(at_a)[:2] == [0, 1] and _seqs(at_b)
    assert _seqs(at_b)[0] > _seqs(at_a)[-1]
    assert (track, 'analytics2') in a.done
    assert (track, 'analytics2') in b.done and ('mv/moved', 'r') in b.done
    for r in (*at_a, *at_b, *b.reports[('mv/moved', 'r')]):
        assert r['reporter'] == {'id': rid}
        assert 'inbound-track' in {s['type'] for s in r['sets']}


# -- pub_media: its analytics track moved by its relay -------------------------

@requires_certs
@_QUIC_WT
async def test_pub_media_follows_its_relays_moves(monkeypatch, pki,
                                                  reporters, use_quic):
    """A server that takes pub_media's tracks REDIRECTs its analytics
    track to another name on the session, then moves that to collector B
    with a GOAWAY after two reports: pub_media, verifying the server with
    --ca-file, reports on at B as the same reporter, numbering on, and
    ends there with PUBLISH_DONE."""
    ca, cert, key = pki
    ns = f'pm/{_procs.free_udp_port()}'
    async with _CollectionPoint(use_quic, prefix='pm', cert=cert,
                                key=key) as b, \
            _CollectionPoint(use_quic, prefix='pm', cert=cert, key=key,
                             plan={
                'analytics': ('redirect', '', f'{ns}/moved', 'a'),
                'a': ('goaway', b.url, 2)}) as a:
        args = _argv(monkeypatch, 'pub_media', a.url, '--ca-file', ca,
                     '-t', '5', '--stats', '0', '-N', ns,
                     '--analytics-interval', '0.5')
        await asyncio.wait_for(pub_media.run(args), 30)
    rid = reporters[0].reporter_id
    at_a, at_b = a.reports[(f'{ns}/moved', 'a')], b.reports[(f'{ns}/moved',
                                                            'a')]
    assert _seqs(at_a)[:2] == [0, 1]
    assert _seqs(at_b) and _seqs(at_b)[0] > _seqs(at_a)[-1]
    assert (f'{ns}/moved', 'a') in a.done and (f'{ns}/moved', 'a') in b.done
    for r in (*at_a, *at_b):
        assert r['reporter'] == {'id': rid}
        assert 'outbound-track' in {s['type'] for s in r['sets']}
    assert len(reporters) == 3


# -- a client's .session/analytics moved by GOAWAY -----------------------------

@requires_certs
@_QUIC_WT
async def test_session_track_goaway(monkeypatch, use_quic):
    """Two clients PUBLISH their `.session/analytics` at the relay's
    request. A GOAWAY naming no URI on the first's request stream: it
    ends that PUBLISH and PUBLISHes again, its reports numbering on. One
    naming a URI on the second's: it ends its PUBLISH, not offered
    again, as the track describes this session. Closed, both sessions
    are freed without a GC pass."""
    own_a, own_b = _own(0.2), _own(0.2)
    garbage = Counter()

    async def goaways(connect):
        async with connect(own_a) as a, connect(own_b) as b:
            for s in (a, b):
                # A plain callback: the test makes no cycle of its own.
                await SubscribedTrack(s, '.session', 'analytics',
                                      on_object=_ignore).subscribe(timeout=5)
            end_a, end_b = _end(connect, a), _end(connect, b)
            await _until(lambda: end_a._analytics_publish is not None
                         and end_b._analytics_publish is not None, 6)
            first, offer = end_a._analytics_publish, a._analytics_offer
            await _until(lambda: offer.sent >= 2, 6)
            end_a.goaway(request_id=first)
            end_b.goaway(new_session_uri='moqt://elsewhere.example:4443/',
                         request_id=end_b._analytics_publish)
            await _until(lambda: end_a._analytics_publish not in (None, first)
                         and end_b._analytics_publish is None, 6)
            again = a._analytics_offer
            assert isinstance(again, AnalyticsOffer) and again is not offer
            assert again.sent >= offer.sent
            await _until(lambda: again.sent >= offer.sent + 2, 6)
            assert b._analytics_offer is None and b._analytics_refused
            assert a._close_err is None and b._close_err is None
    with Collector() as c:
        async with _relay(c, monkeypatch, use_quic, serve=True, mode=PUBLISH,
                          interval=0.2) as (_, connect):
            gc.collect()
            gc.disable()
            try:
                await goaways(connect)
                # The relay ends its side of both sessions.
                await _until(lambda: not relay._sessions, 5)
                await asyncio.sleep(0.3)
                gc.set_debug(gc.DEBUG_SAVEALL)
                gc.collect()
                garbage = Counter(type(o).__qualname__ for o in gc.garbage)
            finally:
                gc.set_debug(0)
                gc.garbage.clear()
                gc.enable()
        reports = [json.loads(body) for _, body in _client_reports(c)]
    mine = [r['sequence'] for r in reports
            if r['reporter']['id'] == own_a.reporter_id]
    assert mine == sorted(set(mine)) and len(mine) >= 4
    assert not garbage, garbage.most_common(12)


# -- the media tools ask for the relay's sets ----------------------------------

@requires_certs
@pytest.mark.parametrize('use_quic, flag', [
    (True, True), (False, True), (True, False)],
    ids=['quic', 'wt', 'quic-off'])
async def test_media_tools_ask_for_the_relays_sets(monkeypatch, use_quic,
                                                   flag):
    """pub_media and sub_media --session-analytics-request: their reports
    carry the request, and the relay, minimal by default, sends each the
    transport and requests sets it asks for, every second at most; without
    the flag, the session set alone."""
    monkeypatch.setattr(AnalyticsTrack, '_next_interval', lambda self: 0.3)
    served = []
    report = AnalyticsTrack.report

    def kept(self, now_ms):
        body = report(self, now_ms)
        if not self._served._is_client:
            served.append((self._served, body, self.interval))
        return body
    monkeypatch.setattr(AnalyticsTrack, 'report', kept)
    asking = {'metricSets': ['transport', 'requests'],
              'reportInterval': 1000}
    extra = ['--session-analytics']
    if flag:
        extra += ['--session-analytics-request', 'transport,requests',
                  '--session-analytics-request-interval', '1']
    with Collector() as c:
        async with _relay(c, monkeypatch, use_quic, serve=True, mode=PUBLISH,
                          interval=0.5) as (_, connect):
            port = connect.server.port
            url = f"{'moqt' if use_quic else 'https'}://127.0.0.1:{port}/"
            ns = f'rq/{port}'
            pub_args = _argv(monkeypatch, 'pub_media', url, '-k', '--draft',
                             '22', '-t', '6', '--stats', '0', '--pub-ns',
                             '-N', ns, *extra)
            sub_args = _argv(monkeypatch, 'sub_media', url, '-k', '--draft',
                             '22', '-N', ns, '--analyze', '-t', '4', '-i',
                             '1', *extra)
            pub = asyncio.ensure_future(pub_media.run(pub_args))
            try:
                await _until(lambda: relay._announced or pub.done(), 10)
                sub = asyncio.ensure_future(sub_media.run(sub_args))
                assert await asyncio.wait_for(sub, 20) == 0
                await asyncio.wait_for(pub, 20)
            finally:
                if not pub.done():
                    pub.cancel()
                    await asyncio.gather(pub, return_exceptions=True)
        records = _client_reports(c)
    by_session = {}
    for session, body, interval in served:
        by_session.setdefault(session, []).append((body, interval))
    assert len(by_session) == 2
    asked = [json.loads(b).get('reportRequest') for _, b in records]
    for got in by_session.values():
        last, interval = got[-1]
        types = {s['type'] for s in last['sets']}
        if flag:
            assert types == {'session', 'transport', 'requests'}, types
            assert interval == 1.0
        else:
            assert types == {'session'}
    if flag:
        assert asked and all(r == asking for r in asked)
    else:
        assert not any(asked)


# -- a server's report request naming a collection point -----------------------

def _openssl(*args, cwd):
    subprocess.run(['openssl', *args], cwd=cwd, check=True,
                   capture_output=True)


@pytest.fixture(scope='module')
def pki(tmp_path_factory):
    """A throwaway CA and a server certificate it signs, for localhost and
    127.0.0.1: (CA, certificate, key)."""
    if not shutil.which('openssl'):
        pytest.skip('needs the openssl CLI')
    d = str(tmp_path_factory.mktemp('pki'))
    _openssl('req', '-x509', '-newkey', 'ec', '-pkeyopt',
             'ec_paramgen_curve:prime256v1', '-nodes', '-days', '2',
             '-subj', '/CN=analytics-test-ca', '-keyout', 'ca.key',
             '-out', 'ca.pem', '-addext', 'basicConstraints=critical,CA:TRUE',
             '-addext', 'keyUsage=critical,keyCertSign', cwd=d)
    _openssl('req', '-newkey', 'ec', '-pkeyopt',
             'ec_paramgen_curve:prime256v1', '-nodes', '-subj', '/CN=localhost',
             '-keyout', 'srv.key', '-out', 'srv.csr', cwd=d)
    with open(os.path.join(d, 'srv.ext'), 'w') as f:
        f.write('subjectAltName=DNS:localhost,IP:127.0.0.1\n'
                'extendedKeyUsage=serverAuth\n')
    _openssl('x509', '-req', '-in', 'srv.csr', '-CA', 'ca.pem', '-CAkey',
             'ca.key', '-set_serial', '1', '-days', '2', '-extfile',
             'srv.ext', '-out', 'srv.pem', cwd=d)
    return tuple(os.path.join(d, f) for f in ('ca.pem', 'srv.pem', 'srv.key'))


class _Hook:
    """SessionAnalytics.collector: verified sessions to collection points,
    shared through a CollectorSessions."""

    def __init__(self, use_quic, ca):
        self.use_quic, self.ca = use_quic, ca
        self.pool = analytics.CollectorSessions(self._dial)
        self.asked = []

    async def __call__(self, uri, auth_info):
        self.asked.append((uri, auth_info))
        return await self.pool.acquire(uri, json.dumps(auth_info))

    async def _dial(self, uri, key):
        port = int(uri.rsplit(':', 1)[1].strip('/'))
        client = MOQTClient('localhost', port, path='/',
                            use_quic=self.use_quic, ca_file=self.ca,
                            supported_drafts=22)
        stack = contextlib.AsyncExitStack()
        try:
            s = await stack.enter_async_context(client.connect())
            await s.client_session_init()
        except BaseException:
            await stack.aclose()
            raise
        return s, stack


@contextlib.asynccontextmanager
async def _client(port, use_quic, serve, ca=None):
    """A client of the relay at 127.0.0.1 serving its reports with
    `serve`; it verifies the relay against `ca`, or not at all."""
    client = MOQTClient('127.0.0.1', port, path='/', use_quic=use_quic,
                        verify_tls=ca is not None, ca_file=ca,
                        supported_drafts=22)
    client.session_analytics = serve
    async with client.connect() as s:
        await s.client_session_init()
        await SubscribedTrack(s, '.session', 'analytics',
                              on_object=_ignore).subscribe(timeout=5)
        yield s


def _at(point, track, **extra):
    """A report request for the client's reports at `point`."""
    return {'connectionURI': point.url, 'namespace': ['col', '%reporterId%'],
            'trackName': track, **extra}


def _verified_relay(monkeypatch, pki):
    """_relay serves the PKI's certificate."""
    monkeypatch.setattr(_reports, 'CERT', pki[1])
    monkeypatch.setattr(_reports, 'KEY', pki[2])


def _mine(c, rid):
    return [json.loads(body) for _, body in _client_reports(c)
            if json.loads(body)['reporter']['id'] == rid]


@requires_certs
@_QUIC_WT
async def test_reports_go_where_the_servers_request_names(monkeypatch, pki,
                                                          use_quic):
    """A verified client asked for its reports at collection point B
    PUBLISHes them there (its session PUBLISH ended), the session set and
    the sets asked for, the namespace's %reporterId% its id; moved to
    another track at B, then back to the session, its reports number on.
    One session to B carries both tracks."""
    _verified_relay(monkeypatch, pki)
    ca = pki[0]
    async with _CollectionPoint(use_quic, prefix='col', cert=pki[1],
                                key=pki[2]) as b:
        with Collector() as c:
            async with _relay(c, monkeypatch, use_quic, serve=True,
                              mode=PUBLISH, interval=0.2) as (_, connect):
                hook = _Hook(use_quic, ca)
                serve = SessionAnalytics(interval=0.2, collector=hook)
                async with _client(connect.server.port, use_quic, serve,
                                   ca) as a:
                    end = _end(connect, a)
                    await _until(lambda: end._analytics_publish is not None,
                                 6)
                    offer = a._analytics_offer
                    await _until(lambda: offer.sent >= 2, 6)
                    end.report_request = _at(b, 'rep', reportInterval=500,
                                             metricSets=['transport'])
                    rid = serve.reporter_id
                    one, two = (f'col/{rid}', 'rep'), (f'col/{rid}', 'rep2')
                    await _until(lambda: len(b.reports.get(one, ())) >= 2
                                 and end._analytics_publish is None, 8)
                    end.report_request = _at(b, 'rep2')
                    await _until(lambda: b.reports.get(two) and one in b.done,
                                 8)
                    shared = b.sessions[one] == b.sessions[two]
                    end.report_request = _asking(200)
                    await _until(lambda: end._analytics_publish is not None
                                 and two in b.done, 8)
                    again = a._analytics_offer
                    start = again.sent
                    await _until(lambda: again.sent >= start + 2, 6)
                    assert a._analytics_remote is None
            on_session = _mine(c, rid)
    at_one, at_two = b.reports[one], b.reports[two]
    assert shared
    assert hook.asked == [(b.url, None), (b.url, None)]
    assert {s['type'] for r in at_one for s in r['sets']} == {
        'session', 'transport'}
    assert all(r['reporter'] == {'id': rid} for r in (*at_one, *at_two))
    assert at_one[0]['sets'][0]['sessionUid']
    before = [r['sequence'] for r in on_session if r['sequence'] < _seqs(
        at_one)[0]]
    after = [r['sequence'] for r in on_session if r['sequence'] > _seqs(
        at_two)[-1]]
    assert before and after
    assert _seqs(at_one)[0] > before[-1]
    assert _seqs(at_two)[0] > _seqs(at_one)[-1]
    seqs = [*before, *_seqs(at_one), *_seqs(at_two), *after]
    assert seqs == sorted(set(seqs))
    # Moved, a track sends no final report: its sets go on.
    _never_ended(at_one)
    _never_ended(at_two)


@requires_certs
@_QUIC_WT
async def test_collection_point_track_ends_with_the_session(monkeypatch,
                                                           pki, use_quic):
    """The relay SUBSCRIBEs to the client's track and asks for its reports
    at B too: both get them. The client leaving its session normally sends
    B and the relay one final report each at once, B's with every set
    ended, then PUBLISH_DONE, waits once on each session, both at once,
    after one path poll, and gives B's session back, leaving no cyclic
    garbage."""
    _verified_relay(monkeypatch, pki)
    ca = pki[0]
    garbage = Counter()
    hook = _Hook(use_quic, ca)
    own = SessionAnalytics(interval=0.2, collector=hook)
    spy = _ExitSpy(monkeypatch, exits=(('lib', client_mod, '_end_analytics'),))

    async def run(connect, b, c):
        async with _client(connect.server.port, use_quic, own, ca) as a:
            end = _end(connect, a)
            # The relay's SUBSCRIBE takes the reports.
            await _until(lambda: _client_reports(c), 6)
            end.report_request = _at(b, 'both')
            key = (f'col/{own.reporter_id}', 'both')
            await _until(lambda: len(b.reports.get(key, ())) >= 2, 8)
            mark = len(_client_reports(c))
            await _until(lambda: len(_client_reports(c)) >= mark + 2, 6)
        return key

    async with _CollectionPoint(use_quic, prefix='col', cert=pki[1],
                                key=pki[2]) as b:
        with Collector() as c:
            async with _relay(c, monkeypatch, use_quic, serve=True,
                              mode='subscribe', interval=0.2) as (_,
                                                                   connect):
                gc.collect()
                gc.disable()
                try:
                    key = await _run_as('lib', run(connect, b, c))
                    await _until(lambda: key in b.done
                                 and not hook.pool._open
                                 and not relay._sessions, 6)
                    await asyncio.sleep(0.3)
                    gc.set_debug(gc.DEBUG_SAVEALL)
                    gc.collect()
                    garbage = Counter(type(o).__qualname__
                                      for o in gc.garbage)
                finally:
                    gc.set_debug(0)
                    gc.garbage.clear()
                    gc.enable()
            at_relay = [json.loads(body) for _, body in _client_reports(c)]
    assert key in b.done and not hook.pool._open
    _ends_once(b.reports[key])
    spy.check('lib', 2, 1)
    final, = spy.finals['lib']
    assert at_relay.count(final) == 1 and at_relay[-1] == final
    assert not garbage, garbage.most_common(12)


def _ends_once(reports):
    """Each set ends once and is not reported after its final, as a set
    whose entity ends mid-run may; the session's ends in the last report,
    closed, and that report ends every set it has."""
    ended = {}
    for i, r in enumerate(reports):
        for s in r['sets']:
            assert s['id'] not in ended, (s['id'], ended[s['id']], i)
            if s.get('ended'):
                ended[s['id']] = i
    last = len(reports) - 1
    assert last > 0 and reports[-1]['sets']
    assert all(s.get('ended') for s in reports[-1]['sets'])
    sessions = [s for s in reports[-1]['sets'] if s['type'] == 'session']
    assert [s['state'] for s in sessions] == ['closed']
    assert ended[sessions[0]['id']] == last


# What a task runs as (_run_as()), or None.
_TOOL: contextvars.ContextVar = contextvars.ContextVar('tool', default=None)


def _run_as(tool, coro):
    ctx = contextvars.copy_context()
    ctx.run(_TOOL.set, tool)
    return asyncio.get_running_loop().create_task(coro, context=ctx)


_TOOL_EXITS = (('sub', sub_media, '_end_reports'),
               ('pub', pub_media, '_shutdown'))


class _ExitSpy:
    """What runs as a tool (_run_as()), from its exit on, the call of its
    function in `exits`: each wait_delivered() it makes, (session id,
    start, end); the sessions whose path it polls; the final reports its
    `.session/analytics` writes."""

    def __init__(self, monkeypatch, exits=_TOOL_EXITS):
        self.at = {}
        self.waits = defaultdict(list)
        self.polls = defaultdict(Counter)
        self.finals = defaultdict(list)
        wait = _MOQTSessionMixin.wait_delivered
        poll = session_metrics.refresh_path_stats
        write = AnalyticsTrack._write_report

        def exiting():
            tool = _TOOL.get()
            return tool if tool in self.at else None

        async def timed(s, *a, **kw):
            tool, t0 = exiting(), time.monotonic()
            try:
                return await wait(s, *a, **kw)
            finally:
                if tool is not None:
                    self.waits[tool].append((id(s), t0, time.monotonic()))

        async def counted(sessions, *a, **kw):
            sessions = list(sessions)
            tool = exiting()
            if tool is not None:
                self.polls[tool].update(id(s) for s in sessions)
            return await poll(sessions, *a, **kw)

        async def final(track, out, payload):
            if track._final is not None and _TOOL.get():
                self.finals[_TOOL.get()].append(json.loads(payload))
            await write(track, out, payload)
        monkeypatch.setattr(_MOQTSessionMixin, 'wait_delivered', timed)
        monkeypatch.setattr(session_metrics, 'refresh_path_stats', counted)
        monkeypatch.setattr(AnalyticsTrack, '_write_report', final)
        for tool, module, name in exits:
            monkeypatch.setattr(module, name, self._marks(
                tool, getattr(module, name)))

    def _marks(self, tool, fn):
        async def marked(*a, **kw):
            self.at.setdefault(tool, time.monotonic())
            return await fn(*a, **kw)
        return marked

    def check(self, tool, sessions, polled):
        """One wait for each of `sessions` sessions, all at once, and one
        path poll for each of `polled` sessions."""
        waits = self.waits[tool]
        per = Counter(sid for sid, _, _ in waits)
        assert len(per) == sessions and set(per.values()) <= {1}, waits
        if waits:
            assert max(t0 for _, t0, _ in waits) < min(
                t1 for *_, t1 in waits)
        polls = self.polls[tool]
        assert len(polls) == polled and set(polls.values()) <= {1}, polls


def _never_ended(reports):
    assert reports
    assert not any(s.get('ended') for r in reports for s in r['sets'])


@requires_certs
@_QUIC_WT
async def test_a_session_left_by_an_error_sends_no_final_sets(monkeypatch,
                                                              pki, use_quic):
    """A connect() block left by an exception: the collection point gets
    PUBLISH_DONE and no final report."""
    _verified_relay(monkeypatch, pki)
    ca = pki[0]
    hook = _Hook(use_quic, ca)
    own = SessionAnalytics(interval=0.2, collector=hook)
    async with _CollectionPoint(use_quic, prefix='col', cert=pki[1],
                                key=pki[2]) as b:
        with Collector() as c:
            async with _relay(c, monkeypatch, use_quic, serve=True,
                              mode=PUBLISH, interval=0.2) as (_, connect):
                key = None
                with pytest.raises(RuntimeError):
                    async with _client(connect.server.port, use_quic, own,
                                       ca) as a:
                        end = _end(connect, a)
                        await _until(lambda: end._analytics_publish
                                     is not None, 6)
                        end.report_request = _at(b, 'err')
                        key = (f'col/{own.reporter_id}', 'err')
                        await _until(lambda: len(b.reports.get(key, ()))
                                     >= 2, 8)
                        raise RuntimeError('left')
                await _until(lambda: key in b.done and not hook.pool._open,
                             6)
    _never_ended(b.reports[key])


@requires_certs
@_QUIC_WT
async def test_an_unverified_server_is_not_followed(monkeypatch, pki,
                                                    caplog, use_quic):
    """A client that does not verify the relay keeps its reports on the
    session when the request names a collection point, with one INFO line
    saying why, however often it is asked."""
    _verified_relay(monkeypatch, pki)
    hook = _Hook(use_quic, pki[0])
    caplog.set_level(logging.INFO, logger=control_log.name)
    control_log.addHandler(caplog.handler)
    try:
        async with _CollectionPoint(use_quic, prefix='col', cert=pki[1],
                                    key=pki[2]) as b:
            with Collector() as c:
                async with _relay(c, monkeypatch, use_quic, serve=True,
                                  mode=PUBLISH, interval=0.2) as (_, connect):
                    serve = SessionAnalytics(interval=0.2, collector=hook)
                    async with _client(connect.server.port, use_quic,
                                       serve) as a:
                        end = _end(connect, a)
                        await _until(lambda: end._analytics_publish
                                     is not None, 6)
                        end.report_request = _at(b, 'rep')
                        await _until(lambda: a._remote_declined, 6)
                        mark = len(_client_reports(c))
                        await _until(lambda: len(_client_reports(c))
                                     >= mark + 3, 6)
                        assert a._analytics_remote is None
    finally:
        control_log.removeHandler(caplog.handler)
    assert not b.publishes and not hook.asked
    lines = [r.getMessage() for r in caplog.records
             if r.levelno == logging.INFO and 'not followed' in r.getMessage()]
    assert lines == ["MOQT: session analytics connectionURI not followed: "
                     "the server's certificate is not verified; reporting "
                     "on the session"]


@requires_certs
@_QUIC_WT
async def test_a_redirect_moves_the_session_reports(monkeypatch, pki,
                                                    use_quic):
    """The relay REDIRECTs the client's `.session/analytics` PUBLISH to a
    track at B: the client reports there, PUBLISHing on the session no
    more while the request stays the same."""
    _verified_relay(monkeypatch, pki)
    take = _MOQTSessionMixin._take_analytics_publish
    offered = []
    async with _CollectionPoint(use_quic, prefix='col', cert=pki[1],
                                key=pki[2]) as b:

        async def redirect(self, msg):
            offered.append(msg.request_id)
            if len(offered) > 1:
                await take(self, msg)
                return
            self._analytics_publish = None
            self.redirect(msg, namespace=(b'col', b'moved'), track_name=b'r',
                          connect_uri=b.url.encode())
        monkeypatch.setattr(_MOQTSessionMixin, '_take_analytics_publish',
                            redirect)
        with Collector() as c:
            async with _relay(c, monkeypatch, use_quic, serve=True,
                              mode=PUBLISH, interval=0.2) as (_, connect):
                serve = SessionAnalytics(interval=0.2,
                                         collector=_Hook(use_quic, pki[0]))
                async with _client(connect.server.port, use_quic, serve,
                                   pki[0]) as a:
                    key = ('col/moved', 'r')
                    await _until(lambda: len(b.reports.get(key, ())) >= 3, 8)
                    assert a._analytics_offer is None
                    assert a._analytics_remote.redirected
    assert offered and len(offered) == 1
    assert all(r['reporter'] == {'id': serve.reporter_id}
               for r in b.reports[key])


@requires_certs
@pytest.mark.parametrize('use_quic, allowed', [
    (True, True), (False, True), (True, False)],
    ids=['quic', 'wt', 'quic-refused'])
async def test_media_tools_report_where_the_relay_asks(monkeypatch, pki,
                                                       use_quic, allowed):
    """pub_media and sub_media --session-analytics, verifying the relay,
    PUBLISH their reports at the collection point its request names, each
    under its own id with its own sets; sub_media's two catalog tracks to
    the same collector share its session there. On exit each of those
    tracks sends its final report once. Without --analytics-allow for that
    host they report nothing there. Each tool's exit sends every final
    report at once, then waits once on each session they went on, all at
    once, after one path poll for them."""
    _verified_relay(monkeypatch, pki)
    _second_entry(monkeypatch)
    spy = _ExitSpy(monkeypatch)
    monkeypatch.setattr(AnalyticsTrack, '_next_interval', lambda self: 0.3)
    allow = ['--ca-file', pki[0]]
    if allowed:
        allow += ['--analytics-allow', 'localhost']
    async with _CollectionPoint(use_quic, prefix=('col', 'cr'), cert=pki[1],
                                key=pki[2]) as b:
        asked = relay._report_request

        def at_b():
            return {**asked(), 'connectionURI': b.url,
                    'namespace': ['col', '%reporterId%'],
                    'trackName': 'session'}
        monkeypatch.setattr(relay, '_report_request', at_b)
        with Collector() as c:
            async with _relay(c, monkeypatch, use_quic, serve=True,
                              mode=PUBLISH, interval=0.5) as (_, connect):
                port = connect.server.port
                url = (f"{'moqt' if use_quic else 'https'}://127.0.0.1:"
                       f"{port}/")
                ns = f'cr/{port}'
                pub_args = _argv(monkeypatch, 'pub_media', url, '--draft',
                                 '22', '-t', '7', '--stats', '0', '--pub-ns',
                                 '-N', ns, '--session-analytics',
                                 '--analytics-collector', b.url,
                                 '--analytics-interval', '0.5', *allow)
                sub_args = _argv(monkeypatch, 'sub_media', url, '--draft',
                                 '22', '-N', ns, '--analyze', '-t', '5',
                                 '-i', '1', '--session-analytics',
                                 '--analytics', 'auto', *allow)
                pub = _run_as('pub', pub_media.run(pub_args))
                try:
                    await _until(lambda: relay._announced or pub.done(), 10)
                    sub = _run_as('sub', sub_media.run(sub_args))
                    assert await asyncio.wait_for(sub, 25) == 0
                    await asyncio.wait_for(pub, 25)
                finally:
                    if not pub.done():
                        pub.cancel()
                        await asyncio.gather(pub, return_exceptions=True)
    # pub: the relay session, which _shutdown() waits on, and B; sub: B,
    # the only one its finals go on. One path poll for those at B.
    spy.check('pub', 2 if allowed else 1, 1 if allowed else 0)
    spy.check('sub', 1 if allowed else 0, 1 if allowed else 0)
    if not allowed:
        assert b.publishes == []
        return
    routes = {k: v for k, v in b.reports.items() if k[1] == 'session'}
    assert len(routes) == 2, list(b.reports)
    kinds = {}
    for (track_ns, _), reports in routes.items():
        rid = track_ns.split('/')[1]
        types = {s['type'] for r in reports for s in r['sets']}
        kinds['sub' if 'inbound-track' in types else 'pub'] = (rid, types)
        assert all(r['reporter'] == {'id': rid} for r in reports)
        assert (track_ns, 'session') in b.done
    assert {'session', 'transport', 'requests', 'outbound-track'} <= kinds[
        'pub'][1]
    assert {'session', 'transport', 'requests', 'inbound-track',
            'subscription'} <= kinds['sub'][1]
    catalog = [k for k in b.reports if k[1].startswith('analytics')]
    assert sorted(k[1] for k in catalog) == ['analytics', 'analytics2']
    sub_route = next(k for k in routes if k[0].endswith(kinds['sub'][0]))
    assert (b.sessions[catalog[0]] == b.sessions[catalog[1]]
            == b.sessions[sub_route])
    for key in (*routes, *catalog):
        _ends_once(b.reports[key])
