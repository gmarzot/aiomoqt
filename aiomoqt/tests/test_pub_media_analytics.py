"""pub_media --analytics: the catalog's publishTracks entry asking
subscribers for Metric Reports (draft-marzot-moq-client-analytics), its round
trip, the flags, and every catalog through the relay over raw QUIC and
WebTransport carrying it; pub_media's own outbound-track and subscription
sets."""
import asyncio
import contextlib
import json
import time

import pytest

from aiomoqt import track as track_mod
from aiomoqt.client import MOQTClient
from aiomoqt.context import profile_for
from aiomoqt.media.catalog import Catalog, CatalogTrack
from aiomoqt.tests import _report_cddl as cddl
from aiomoqt.tests._certs import requires_certs
from aiomoqt.tests._procs import free_udp_port
from aiomoqt.tests._relay_wait import until_published
from aiomoqt.tests.test_media_analytics import (  # noqa: F401 (fixture)
    _Session, _Stub, _Watch, _delivery, _peer, reporters,
)
from aiomoqt.tests.test_pub_media_frindell import _argv
from aiomoqt.tests.test_pub_media_mtt import _encode
from aiomoqt.tests.test_pub_media_service import _serve, _stop, _until, _url
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.tools import pub_media
from aiomoqt.track import SubscribedTrack, _Subscription
from aiomoqt.types import MOQTRequestError, SubscribeDoneCode

_COLLECTOR = 'https://collector.example:4443/moq'


def _entry(ns, uri=None):
    d = {
        'namespace': f'{ns}/analytics/%reporterId%',
        'name': 'analytics',
        'packaging': 'moqanalytics',
        'isLive': True,
        'role': 'metrics',
        'mimeType': 'application/moq-analytics+json',
        'metricSets': ['session', 'requests', 'transport', 'outbound-track',
                       'inbound-track', 'subscription', 'media-source',
                       'inbound-media', 'playback', 'environment'],
        'reportInterval': 2000,
    }
    if uri is not None:
        d['connectionURI'] = uri
    return d


# -- catalog -------------------------------------------------------------------

@pytest.mark.parametrize('uri', [None, _COLLECTOR], ids=['session', 'uri'])
def test_analytics_entry_round_trips(uri):
    cat = Catalog(generatedAt=1, tracks=[CatalogTrack(
        name='audio', packaging='loc', isLive=True)],
        publishTracks=[CatalogTrack.from_dict(_entry('a/b', uri))])
    back = Catalog.from_json(cat.to_json())
    assert back.to_dict()['publishTracks'] == [_entry('a/b', uri)]
    assert back.to_dict() == cat.to_dict()
    assert back.validate() == []


@pytest.mark.parametrize('uri', [None, _COLLECTOR], ids=['session', 'uri'])
def test_pub_media_entry_matches(monkeypatch, uri):
    argv = ['--analytics'] + (['--analytics-collector', uri] if uri else [])
    t = pub_media._analytics_track(_args(monkeypatch, '-N', 'a/b', *argv))
    assert t.to_dict() == _entry('a/b', uri)
    cddl.check_catalog_track(t.to_dict())


# -- flags ---------------------------------------------------------------------

def _args(monkeypatch, *argv):
    return _argv(monkeypatch, 'pub_media', 'moqt://localhost:1/', *argv)


def test_flags(monkeypatch, capsys):
    a = _args(monkeypatch)
    assert not a.analytics and a.analytics_collector is None
    assert _args(monkeypatch, '--analytics').analytics
    a = _args(monkeypatch, '--analytics-collector', _COLLECTOR)
    assert a.analytics and a.analytics_collector == _COLLECTOR
    with pytest.raises(SystemExit):
        _args(monkeypatch, '--analytics', '--no-catalog')
    assert '--analytics needs a catalog' in capsys.readouterr().err


# -- end to end ----------------------------------------------------------------

class _Catalogs:
    """Catalog objects one subscriber gets through the relay."""

    def __init__(self, port, use_quic, ns):
        self.port, self.use_quic, self.ns = port, use_quic, ns
        self.objects = []

    def _on(self, msg, _size, _recv_us, _group, _subgroup):
        if msg.payload:
            self.objects.append(json.loads(bytes(msg.payload)))

    async def run(self):
        while True:
            client = MOQTClient('localhost', self.port, path='/',
                                use_quic=self.use_quic, verify_tls=False,
                                supported_drafts=22)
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


async def _published(monkeypatch, use_quic, *argv):
    """Every catalog a subscriber gets from a 3 s pub_media run."""
    port = free_udp_port()
    url, ns = _url(port, use_quic), f'analytics/{port}'
    args = _argv(monkeypatch, 'pub_media', url, '-k', '--draft', '22',
                 '-t', '3', '--stats', '0', '--catalog-interval', '0.5',
                 '--pub-ns', '-N', ns, *argv)
    srv, handle = await _serve(port, use_quic, 22)
    watch = _Catalogs(port, use_quic, ns)
    task = None
    try:
        pub = asyncio.ensure_future(pub_media.run(args))
        await _until(lambda: relay._announced or pub.done(), 10)
        task = asyncio.ensure_future(watch.run())
        await asyncio.wait_for(pub, 20)
    finally:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await _stop(srv, handle)
    live = [c for c in watch.objects if not c.get('isComplete')]
    # The initial catalog and at least two --catalog-interval re-emits.
    assert len(live) >= 3, watch.objects
    return ns, live


@requires_certs
@pytest.mark.parametrize('use_quic', [True, False], ids=['quic', 'wt'])
@pytest.mark.parametrize('argv,uri', [
    (['--analytics'], None),
    (['--analytics-collector', _COLLECTOR], _COLLECTOR),
], ids=['session', 'collector'])
async def test_every_published_catalog_asks_for_reports(monkeypatch,
                                                        use_quic, argv, uri):
    ns, live = await _published(monkeypatch, use_quic, *argv)
    for c in live:
        assert c['publishTracks'] == [_entry(ns, uri)], c
        cddl.check_catalog_track(c['publishTracks'][0])
        assert [t['name'] for t in c['tracks']] == ['audio']


@requires_certs
async def test_no_publish_tracks_without_the_flags(monkeypatch):
    _, live = await _published(monkeypatch, True)
    assert all('publishTracks' not in c for c in live)


# -- outbound-track and subscription sets --------------------------------------

class _Answer:
    """The answer to a PUBLISH, as a stub future."""

    def __init__(self, result=None, done=True):
        self._result, self._done = result, done

    def done(self):
        return self._done

    def cancelled(self):
        return False

    def result(self):
        return self._result


def _track(*peers):
    return _Stub(namespace='p/q', subscriptions=list(peers),
                 group_order_of=lambda sub: sub.group_order or 1)


def _metrics(session, tracks):
    pub = _Stub(tracks=tracks, catalog_track=_Stub(catalog=None))
    return pub_media._PubMetrics(_Stub(session=session), 1, pub, {})


def test_outbound_counts_by_priority_and_largest_location():
    """Per publisher priority, the objects each delivery sent and
    dropped, summed over deliveries, those gone included; the largest
    Location over them all."""
    session = _Session(stats={})
    one = _peer(session, _delivery(10, 100, shed=1, priority=2,
                                   largest=(4, 1)))
    two = _peer(session, _delivery(5, 50, expired=2, priority=7,
                                   largest=(3, 9)))
    m = _metrics(session, {'v': _track(one, two)})

    def track(now):
        return {s['id']: s for s in m(now)}['outbound-track:1:v']
    first = track(1000)
    assert (first['objectsSentByPriority'], first['objectsDroppedByPriority'],
            first['largestLocation']) == (
        [[2, 10], [7, 5]], [[2, 1], [7, 2]], {'group': 4, 'object': 1})
    assert 'priority' not in first
    # One goes; another, at priority 2, sends past it.
    two.delivery = _delivery(3, 30, priority=2, largest=(6, 0))
    later = track(2000)
    assert (later['objectsSent'], later['objectsSentByPriority'],
            later['largestLocation']) == (
        18, [[2, 13], [7, 5]], {'group': 6, 'object': 0})
    idle = _metrics(session, {'v': _track(_peer(session, _delivery()))})
    quiet = {s['id']: s for s in idle(1000)}['outbound-track:1:v']
    assert not {'objectsSentByPriority', 'objectsDroppedByPriority',
                'largestLocation'} & set(quiet)


def test_subscription_sets_per_request_on_two_tracks():
    """One set per request this session made of each track: a PUBLISH
    pending until answered, then active; a refused one ends at once with
    its error; a request that goes ends once, done. `subscriptions`
    counts the active ones; trackId names the track's outbound-track."""
    session, other = _Session(stats={}), _Session(stats={})
    video = _peer(session, _delivery(4, 40, priority=1), request_id=2,
                  subscribers={2}, answer=_Answer(done=False), forward=0)
    audio = _peer(session, _delivery(9, 90, priority=3),
                  subscribers={5, 7}, priorities={5: 9}, group_order=2)
    elsewhere = _peer(other, _delivery(1, 1), subscribers={1})
    m = _metrics(session, {'video': _track(video, elsewhere),
                           'audio': _track(audio)})

    def sets(now):
        return {s['id']: s for s in m(now)}
    first = sets(1000)
    subs = {k: v for k, v in first.items() if v['type'] == 'subscription'}
    assert set(subs) == {'subscription:1:2', 'subscription:1:5',
                         'subscription:1:7'}
    assert subs['subscription:1:2'] == {
        'type': 'subscription', 'id': 'subscription:1:2', 'timestamp': 1000,
        'namespace': ['p', 'q'], 'trackName': 'video',
        'sessionId': 'session:1', 'requestId': 2, 'state': 'pending',
        'paused': True, 'priority': 128, 'groupOrder': 'ascending',
        'trackId': 'outbound-track:1:video'}
    assert (subs['subscription:1:5']['priority'],
            subs['subscription:1:5']['groupOrder'],
            subs['subscription:1:7']['priority']) == (9, 'descending', 128)
    assert first['outbound-track:1:video']['subscriptions'] == 0
    assert first['outbound-track:1:audio']['subscriptions'] == 2
    video.answer = _Answer()
    audio.subscribers.discard(7)
    second = sets(2000)
    assert second['subscription:1:2']['state'] == 'active'
    assert second['outbound-track:1:video']['subscriptions'] == 1
    gone = second['subscription:1:7']
    assert (gone['state'], gone['ended'], gone['timestamp']) == (
        'done', True, 2000)
    assert 'subscription:1:7' not in sets(3000)
    refused = _peer(session, None, request_id=8, subscribers={8},
                    answer=_Answer(MOQTRequestError(0x10, 'no\x00')))
    m.pub.tracks['data'] = _track(refused)
    third = sets(4000)
    error = third['subscription:1:8']
    assert (error['state'], error['ended'], error['errorCode'],
            error['reason']) == ('error', True, 0x10, 'no?')
    assert error['trackId'] == 'outbound-track:1:data'
    assert third['outbound-track:1:data']['subscriptions'] == 0
    assert 'subscription:1:8' not in sets(5000)
    # Ended by our PUBLISH_DONE: its requests end.
    audio.done = True
    final = sets(6000)['subscription:1:5']
    assert final['state'] == 'done' and final['ended']


def test_each_route_sends_its_own_final_subscription_set():
    session = _Session(stats={})
    peer = _peer(session, _delivery(1, 1), subscribers={3})
    m = _metrics(session, {'v': _track(peer)})
    view = m.view()
    assert 'subscription:1:3' in {s['id'] for s in m(1000)}
    assert 'subscription:1:3' in {s['id'] for s in view(1000)}
    peer.subscribers.clear()
    for route in (m, view):
        (s,) = [s for s in route(2000) if s['type'] == 'subscription']
        assert s['ended'] and s['state'] == 'done'
        assert not [s for s in route(3000) if s['type'] == 'subscription']


def test_an_unwatched_track_has_its_outbound_track_set():
    """A track nobody takes: an outbound-track set with zero counts, so
    that its media-source set names a set of the same report."""
    session = _Session(stats={})
    catalog = Catalog.from_dict({'version': 1, 'tracks': [
        {'name': 'video', 'packaging': 'loc', 'role': 'video',
         'codec': 'avc1.64001f'},
        {'name': 'audio', 'packaging': 'loc', 'role': 'audio',
         'codec': 'opus'}]})
    st = pub_media._TrackStats()
    pub = _Stub(tracks={'video': _track(_peer(session, _delivery(3, 30))),
                        'audio': _track()},
                catalog_track=_Stub(catalog=catalog))
    m = pub_media._PubMetrics(_Stub(session=session), 1, pub,
                              {'video': st, 'audio': st})
    by_id = {s['id']: s for s in m(1000)}
    assert by_id['outbound-track:1:audio'] == {
        'type': 'outbound-track', 'id': 'outbound-track:1:audio',
        'timestamp': 1000, 'namespace': ['p', 'q'], 'trackName': 'audio',
        'sessionId': 'session:1', 'objectsSent': 0, 'bytesSent': 0,
        'groupsSent': 0, 'objectsDropped': 0, 'streamsReset': 0,
        'subscriptions': 0}
    assert by_id['outbound-track:1:video']['objectsSent'] == 3
    for s in by_id.values():
        if s['type'] in ('media-source', 'subscription'):
            assert s['trackId'] in by_id, s


def test_subscription_times_and_our_publish_done():
    """A PUBLISH's response time and the time paused since it was
    established; a request our PUBLISH_DONE ended carries its status, as
    the session's draft numbers it."""
    session = _Session(stats={}, _profile=profile_for(22))
    peer = _peer(session, _delivery(2, 20), request_id=4, subscribers={4},
                 answer=_Answer(), published_at=10.0, answered_at=10.03,
                 pause_time=lambda: 1.23456)
    m = _metrics(session, {'v': _track(peer)})
    s = {x['id']: x for x in m(1000)}['subscription:1:4']
    rt = s['responseTime']
    assert rt['count'] == 1 and abs(rt['sum'] - 0.03) < 1e-9
    assert s['totalPauseTime'] == 1.235
    # A SUBSCRIBE: no response time of ours.
    peer.subscribers = {4, 6}
    assert 'responseTime' not in {x['id']: x for x in m(2000)}[
        'subscription:1:6']
    peer.subscribers = {6}
    peer.done_status = (4, SubscribeDoneCode.EXPIRED, 'late\x00')
    final = {x['id']: x for x in m(3000)}['subscription:1:4']
    assert (final['ended'], final['state'], final['errorCode'],
            final['reason'], final['totalPauseTime']) == (
        True, 'done', 6, 'late?', 1.235)


def test_the_catalog_tracks_sets():
    """The catalog track published on the session has its outbound-track
    set, without the counts its own sends keep from the deliveries, and
    its subscription sets; one not published there has none."""
    session = _Session(stats={})
    mine = _Stub(namespace='p/q', trackname='catalog',
                 subscriptions=[_peer(session, None, subscribe_request_id=9,
                                      subscribers={9})],
                 group_order_of=lambda sub: 1)
    other = _Stub(namespace='p/q', trackname='catalog',
                  subscriptions=[_peer(_Session(), None, request_id=1,
                                       subscribers={1})])
    pub = _Stub(tracks={}, catalog_track=_Stub(catalog=None,
                                               members=[other, mine]))
    by_id = {x['id']: x for x in pub_media._PubMetrics(
        _Stub(session=session), 1, pub, {})(1000)}
    assert by_id['outbound-track:1:catalog'] == {
        'type': 'outbound-track', 'id': 'outbound-track:1:catalog',
        'timestamp': 1000, 'namespace': ['p', 'q'], 'trackName': 'catalog',
        'sessionId': 'session:1', 'subscriptions': 1}
    assert by_id['subscription:1:9']['trackId'] == 'outbound-track:1:catalog'
    idle = _Stub(tracks={}, catalog_track=_Stub(
        catalog=None, members=[_Stub(namespace='p/q', trackname='catalog',
                                     subscriptions=[_peer(session)])]))
    assert not [x for x in pub_media._PubMetrics(
        _Stub(session=session), 1, idle, {})(1000)
        if x['type'] in ('outbound-track', 'subscription')]


class _FakeSession:
    def __init__(self):
        self._loop = None


def test_a_peer_subscription_keeps_its_times():
    """Time paused counts from its establishment, across Forward State
    changes; the answer to our PUBLISH is stamped; PUBLISH_DONE's status
    is kept with its request."""
    sub = _Subscription(_FakeSession())
    assert sub.pause_time() is None
    sub.forward = False
    assert sub.pause_time() is None
    sub.took()
    time.sleep(0.02)
    sub.forward = True
    paused = sub.pause_time()
    assert 0.015 < paused < 1
    time.sleep(0.02)
    assert sub.pause_time() == paused
    sub.forward = False
    time.sleep(0.02)
    assert sub.pause_time() > paused + 0.015
    sub.took()
    assert sub.pause_time() < 0.01
    loop = asyncio.new_event_loop()
    try:
        sub.answer = loop.create_future()
        track_mod._answered(sub)
        assert sub.answered_at is not None and sub.answer.result() is None
    finally:
        loop.close()


@requires_certs
@pytest.mark.parametrize('use_quic', [True, False], ids=['quic', 'wt'])
async def test_published_tracks_subscription_sets_through_the_relay(
        monkeypatch, reporters, tmp_path, use_quic):  # noqa: F811
    """pub_media PUBLISHing an mp4's video and audio, two tracks on one
    session, a viewer on both through the relay: a subscription set per
    track with its PUBLISH's response time and its pause time; the
    catalog's too."""
    clip = _encode(tmp_path / 'c.mp4', 'mp4')
    port = free_udp_port()
    url, ns = _url(port, use_quic), f'pt/{port}'
    args = _argv(monkeypatch, 'pub_media', url, '-k', '--draft', '22', '-t',
                 '5', '--stats', '0', '-N', ns, '--mp4', clip, '--loop',
                 '--analytics', '--analytics-interval', '0.5')
    srv, handle = await _serve(port, use_quic, 22)

    def subs(rep):
        return {s['trackName']: s for s in rep['sets']
                if s['type'] == 'subscription'}
    try:
        async with _Watch(port, use_quic, 22) as watch:
            pub = asyncio.ensure_future(pub_media.run(args))
            await _until(lambda: reporters or pub.done(), 10)
            r = reporters[0]
            await until_published(r.namespace, [r.trackname])
            await watch.subscribe(r)
            await until_published(ns, ['video', 'audio'])
            for name in ('video', 'audio'):
                await SubscribedTrack(watch.session, ns, name,
                                      on_object=lambda *a: None
                                      ).subscribe(timeout=5)

            def watched():
                got = watch.reports.get(r.reporter_id, [])
                return got and {
                    n: s.get('paused') for n, s in subs(got[-1]).items()
                    if n in ('video', 'audio')} == {'video': False,
                                                    'audio': False}
            await _until(watched, 10)
            last = watch.reports[r.reporter_id][-1]
            await asyncio.wait_for(pub, 20)
    finally:
        await _stop(srv, handle)
    sets = {s['id']: s for s in last['sets']}
    by_track = subs(last)
    assert len({s['requestId'] for s in by_track.values()}) == len(by_track)
    for name in ('video', 'audio', 'catalog'):
        s = by_track[name]
        assert s['trackId'] == f'outbound-track:1:{name}' in sets, name
        assert s['responseTime']['count'] == 1, name
        assert s['totalPauseTime'] >= 0, name
    for name in ('video', 'audio'):
        assert by_track[name]['state'] == 'active', name
        assert sets[f'outbound-track:1:{name}']['subscriptions'] == 1, name
