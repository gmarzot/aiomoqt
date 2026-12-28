"""draft-marzot-moq-client-analytics behaviours beyond metric sets: a
catalog naming several analytics tracks, each honoured; a collection
point's REDIRECT, and its GOAWAY on an analytics track's request stream,
followed as the same reporter with `sequence` going on, by the library,
sub_media and pub_media, and on a client's `.session/analytics`; the
client's own report request from the media tools' flag. Raw QUIC and
WebTransport, two tracks on one session."""
import asyncio
import contextlib
import gc
import json
import sys
import weakref
from collections import Counter

import pytest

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
from aiomoqt.tests.test_relay_client_reports import (
    _client_reports, _end, _own, _relay)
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


# -- the report request flag ---------------------------------------------------

@pytest.mark.parametrize('tool', ['pub_media', 'sub_media'])
def test_report_request_flags(monkeypatch, capsys, tool):
    url = 'moqt://localhost:1/'
    a = _argv(monkeypatch, tool, url, '--session-analytics')
    assert a.report_request is None
    a = _argv(monkeypatch, tool, url, '--session-analytics',
              '--session-analytics-request', 'transport, subscription',
              '--session-analytics-request-interval', '4000')
    assert a.report_request == {'metricSets': ['transport', 'subscription'],
                                'reportInterval': 4000}
    a = _argv(monkeypatch, tool, url, '--session-analytics',
              '--session-analytics-request-interval', '600')
    assert a.report_request == {'reportInterval': 600}
    for argv, error in (
            (['--session-analytics-request', 'transport'],
             '--session-analytics-request needs --session-analytics'),
            (['--session-analytics', '--session-analytics-request', 'qoe'],
             '--session-analytics-request: unknown qoe'),
            (['--session-analytics',
              '--session-analytics-request-interval', '499'],
             '--session-analytics-request-interval: at least 500')):
        with pytest.raises(SystemExit):
            _argv(monkeypatch, tool, url, *argv)
        assert error in capsys.readouterr().err


# -- a collection point that moves analytics tracks ----------------------------

class _CollectionPoint:
    """A MOQTServer taking PUBLISHes under `prefix`. `plan[name]` says
    what becomes of the PUBLISH of track `name`, each once: ('redirect',
    uri, namespace, track), ('goaway', uri, after so many reports), or
    'refuse'; any other is taken. Keeps the reports by full track name
    and each PUBLISH_DONE's request."""

    def __init__(self, use_quic, prefix='an', plan=None):
        self.port = _procs.free_udp_port()
        self.use_quic = use_quic
        self.prefix = prefix
        self.plan = dict(plan or {})
        self.reports = {}
        self.publishes = []
        self.done = []

    @property
    def url(self):
        return _url(self.port, self.use_quic)

    async def __aenter__(self):
        self.server = MOQTServer(
            host='localhost', port=self.port, certificate=CERT,
            private_key=KEY, path='/', use_quic=self.use_quic,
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
        s.register_publish_route(self.prefix,
                                 lambda msg: self._publish(ref(), msg))

    def _publish(self, s, msg):
        ns = '/'.join(p.decode() for p in msg.track_namespace)
        name = msg.track_name.decode()
        key = (ns, name)
        self.publishes.append((key, msg.request_id))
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
async def _dial(url, use_quic):
    port = int(url.rsplit(':', 1)[1].strip('/'))
    client = MOQTClient('localhost', port, path='/', use_quic=use_quic,
                        verify_tls=False, supported_drafts=22)
    async with client.connect() as s:
        await s.client_session_init()
        yield s


class _Reporters:
    """Analytics tracks of one reporter on a session, each followed where
    its collection point moves it; `now[name]` is the track that went on
    from the one first named `name`."""

    def __init__(self, session, use_quic):
        self.session, self.use_quic = session, use_quic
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
        s = await stack.enter_async_context(_dial(uri, self.use_quic))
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
async def test_tracks_move_to_another_collection_point(use_quic):
    """Two tracks on one session to collection point A: A refuses the
    first with a REDIRECT naming B and another track, and moves the second
    to B with a GOAWAY on its request stream after two reports. Both go
    on at B as the same reporter: the first from report 0, the second
    numbering on from its last at A, which gets PUBLISH_DONE."""
    async with _CollectionPoint(use_quic) as b, _CollectionPoint(
            use_quic, plan={
                'one': ('redirect', b.url, 'an/moved', 'one-b'),
                'two': ('goaway', b.url, 2)}) as a, \
            _dial(a.url, use_quic) as s:
        rs = _Reporters(s, use_quic)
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
    assert (f'an/{rs.id}', 'one') not in a.reports
    for report in (*first, *at_a, *at_b):
        assert report['reporter'] == {'id': rs.id}
    assert rs.ended == []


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
    sequence from 0."""
    _second_entry(monkeypatch, metricSets=['session', 'transport'],
                  reportInterval=1000)
    port = _procs.free_udp_port()
    url, ns = _url(port, use_quic), f'two/{port}'
    pub_args = _argv(monkeypatch, 'pub_media', url, '-k', '-t', '7',
                     '--stats', '0', '--pub-ns', '-N', ns,
                     '--analytics-interval', '500')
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
    gaps = [b - a for a, b in zip(groups, groups[1:])]
    assert all(g >= 900 for g in gaps), gaps
    assert len(small) < len(full)
    # PUBLISH_DONE on both when the tool exits.
    assert all(s.done for r in subs for s in r.subscriptions)


@requires_certs
@_QUIC_WT
async def test_sub_media_follows_its_collection_points(monkeypatch,
                                                       reporters, use_quic):
    """The catalog's two tracks name collector A: A REDIRECTs the first
    to collector B under another name and moves the second there with a
    GOAWAY after two reports. sub_media reports on at B, as the same
    reporter, the second numbering on."""
    _second_entry(monkeypatch)
    port = _procs.free_udp_port()
    url, ns = _url(port, use_quic), f'mv/{port}'
    async with _CollectionPoint(use_quic, prefix='mv') as b, \
            _CollectionPoint(use_quic, prefix='mv', plan={
                'analytics': ('redirect', b.url, 'mv/moved', 'r'),
                'analytics2': ('goaway', b.url, 2)}) as a:
        pub_args = _argv(monkeypatch, 'pub_media', url, '-k', '-t', '8',
                         '--stats', '0', '--pub-ns', '-N', ns,
                         '--analytics-interval', '500',
                         '--analytics-collector', a.url)
        sub_args = _argv(monkeypatch, 'sub_media', url, '-k', '-N', ns,
                         '--analyze', '-t', '6', '-i', '1', '--analytics',
                         'auto')
        srv, handle = await _serve(port, use_quic, 22)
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
async def test_pub_media_follows_its_relays_moves(monkeypatch, reporters,
                                                  use_quic):
    """A server that takes pub_media's tracks REDIRECTs its analytics
    track to another name on the session, then moves that to collector B
    with a GOAWAY after two reports: pub_media reports on at B as the
    same reporter, numbering on, and ends there with PUBLISH_DONE."""
    ns = f'pm/{_procs.free_udp_port()}'
    async with _CollectionPoint(use_quic, prefix='pm') as b, \
            _CollectionPoint(use_quic, prefix='pm', plan={
                'analytics': ('redirect', '', f'{ns}/moved', 'a'),
                'a': ('goaway', b.url, 2)}) as a:
        args = _argv(monkeypatch, 'pub_media', a.url, '-k', '-t', '5',
                     '--stats', '0', '-N', ns, '--analytics-interval', '500')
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
    again, as the track describes this session. Closed, both raw QUIC
    sessions are freed without a GC pass."""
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
    if use_quic:
        # A WT client session the server closes stays in a cycle with its
        # offer, GOAWAY or not.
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
                  '--session-analytics-request-interval', '1000']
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
