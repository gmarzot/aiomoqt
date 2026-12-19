"""Metric Reports (draft-marzot-moq-client-analytics) from pub_media and
sub_media: the report model, the catalog request, the flags, and both
reporters' reports reaching a subscriber through aiomoqt-relay over raw
QUIC and WebTransport at d20 and d22; the collector named by the
catalog on a second relay; the Forward State 0 hold and its resume."""
import asyncio
import base64
import contextlib
import json
import math
import re

import pytest

from aiomoqt.cat import CatAuth
from aiomoqt.client import MOQTClient
from aiomoqt.media import analytics
from aiomoqt.media.analytics import AnalyticsReporter
from aiomoqt.media.catalog import Catalog
from aiomoqt.messages import RequestOk
from aiomoqt.protocol import _MOQTSessionMixin
from aiomoqt.tests import _procs
from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._relay_wait import until_published
from aiomoqt.tests.test_pub_media_frindell import _argv
from aiomoqt.tests.test_pub_media_service import _serve, _stop, _until, _url
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.tools import pub_media, sub_media
from aiomoqt.track import SubscribedTrack
from aiomoqt.types import ParamType

_PUB_SETS = {'session', 'transport', 'outbound-track', 'media-source'}
_SUB_SETS = {'session', 'transport', 'inbound-track', 'inbound-media'}


# -- model ---------------------------------------------------------------------

def test_unmeasured_members_are_omitted_not_zero():
    s = analytics.metric_set('transport', 'T1', 5, bytesSent=0,
                             packetsLost=None, minRtt=math.nan,
                             smoothedRtt=math.inf, rttVar=0.0)
    assert s == {'type': 'transport', 'id': 'T1', 'timestamp': 5,
                 'bytesSent': 0, 'rttVar': 0.0}


def test_reporter_id_is_16_random_hex_digits():
    ids = {analytics.new_reporter_id() for _ in range(8)}
    assert len(ids) == 8
    assert all(re.fullmatch(r'[0-9a-f]{16}', i) for i in ids)


def test_report_shape_and_set_filter():
    r = AnalyticsReporter(
        None, 'a/analytics/%reporterId%', 'subscriber',
        lambda now: [analytics.metric_set('session', 'S1', now),
                     analytics.metric_set('relay', 'R1', now)],
        metric_sets=('session',), reporter_id='0123456789abcdef')
    assert r.namespace == 'a/analytics/0123456789abcdef'
    assert r.trackname == 'analytics' and r.priority == 255
    assert r.report(7) == {
        'version': 'draft-00',
        'reporter': {'id': '0123456789abcdef', 'role': 'subscriber'},
        'generatedAt': 7, 'sequence': 0,
        'sets': [{'type': 'session', 'id': 'S1', 'timestamp': 7}]}


def _catalog_entry(**kw):
    entry = analytics.publish_track('b/analytics/%reporterId%').to_dict()
    entry.update(kw)
    return Catalog.from_dict({'version': 1, 'tracks': [],
                              'publishTracks': [entry]}).publishTracks


def test_request_from_the_catalog():
    req = analytics.find_request(_catalog_entry())
    assert req == analytics.AnalyticsRequest(
        'b/analytics/%reporterId%', 'analytics', 2000, analytics.VIEWER_SETS)
    assert analytics.find_request(_catalog_entry(reportInterval=10)
                                  ).interval_ms == 500
    assert analytics.find_request(_catalog_entry(reportInterval='x')
                                  ).interval_ms == 2000
    assert analytics.find_request(_catalog_entry(
        mimeType='application/moq-analytics+cbor')) is None
    assert analytics.find_request(_catalog_entry(role='log')) is None
    # The draft's spellings of connectionURI and authInfo.
    req = analytics.find_request(_catalog_entry(
        connectionUri='moqt://c:1/', token='hex:00ff'))
    assert req.connection_uri == 'moqt://c:1/'
    assert req.auth_info == {'cat': 'hex:00ff'}
    entry = _catalog_entry(namespace=None)
    assert analytics.find_request(entry) is None
    assert analytics.find_request(entry, 'b').namespace == 'b'


def test_collector_policy():
    relay_url = 'moqt://relay.example:4433/'
    assert analytics.collector_allowed('https://relay.example/c', relay_url)
    assert analytics.collector_allowed('relay.example:9', relay_url)
    assert not analytics.collector_allowed('moqt://other:1/', relay_url)
    assert analytics.collector_allowed('moqt://other:1/', relay_url,
                                       ['other'])
    assert analytics.collector_allowed('moqt://other:1/', None, ['*'])
    assert not analytics.collector_allowed('moqt://other:1/', None)


@pytest.mark.parametrize('cat,value', [
    ('eyJ.a.b', b'eyJ.a.b'),
    ('base64:' + base64.b64encode(b'\x84\x01').decode(), b'\x84\x01'),
    ('hex:8401', b'\x84\x01'),
    (['hex:01', 'hex:02'], b'\x01'),
])
def test_collector_token(cat, value):
    auth = analytics.collector_auth({'cat': cat}, 16)
    token = auth.mint()
    assert bytes(token) == value and token.token_type == 16


def test_collector_token_absent_or_bad():
    assert analytics.collector_auth(None) is None
    assert analytics.collector_auth({'other': 'x'}) is None
    with pytest.raises(ValueError):
        analytics.collector_auth({'cat': 'hex:zz'})


class _Stub:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def test_sub_media_msfts_sets():
    """An mpeg2ts track played out on its PCR: loss, lateness and repair
    on inbound-track, PCR jitter on inbound-media, the playout model's
    breaks, re-syncs and late packets on playback."""
    from aiomoqt.media.order import MediaOrder
    order = MediaOrder()
    order.skipped, order.late, order.late_fetched = 3, 2, 1
    track = _Stub(order=order, repair_s=0.5, repairs=4, repaired=6)
    catalog = Catalog.from_dict({'version': 1, 'tracks': [
        {'name': 'program-1', 'namespace': 'c/f', 'packaging': 'mpeg2ts',
         'role': 'video', 'codec': 'avc1.64001f', 'width': 1280}]})
    sub = _Stub(catalog=catalog, tracks={'program-1': track})
    model = _Stub(late=7, breaks=2, break_ns=300_000_000, rebuffers=1,
                  last=123)
    lane = _Stub(name='program-1', player=_Stub(
        _jitter=2_500_000.0, buffer_ms=300, model=model))
    session = _Stub(negotiated_draft=22, _is_wt=False, _close_err=None,
                    _path_stats=lambda: {'rtt': 20_000, 'lost': 0})
    inbound = analytics.InboundCounters()
    for g in range(3):
        inbound.record('program-1', g, 0, 1316)
    sets = {s['id']: s for s in sub_media._SubMetrics(
        session, 0.25, sub, inbound, lane)(1000)}
    assert sets['S1'] == {'type': 'session', 'id': 'S1', 'timestamp': 1000,
                          'transportId': 'T1', 'version': 'draft-22',
                          'binding': 'quic', 'state': 'established',
                          'setupTime': 0.25}
    assert sets['T1']['smoothedRtt'] == 0.02 and sets['T1']['packetsLost'] == 0
    assert 'bytesSent' not in sets['T1']
    it = sets['IT:program-1']
    assert it['namespace'] == ['c', 'f']
    assert (it['objectsReceived'], it['bytesReceived'], it['groupsReceived'],
            it['largestLocation']) == (3, 3948, 3, {'group': 2, 'object': 0})
    assert (it['objectsLost'], it['objectsLate'], it['repairRequests'],
            it['objectsRepaired'], it['objectsRepairedLate']) == (3, 2, 4, 6, 1)
    im = sets['IM:program-1']
    assert im['jitter'] == 0.0025 and im['codec'] == 'avc1.64001f'
    # TS packets are not frames.
    assert 'framesReceived' not in im and 'width' not in im
    assert sets['P1'] == {
        'type': 'playback', 'id': 'P1', 'timestamp': 1000,
        'trackIds': ['IT:program-1'], 'state': 'playing',
        'targetLatency': 0.3, 'stallCount': 2, 'totalStallTime': 0.3,
        'rebuffers': 1, 'packetsLate': 7}


# -- flags ---------------------------------------------------------------------

def _pub(monkeypatch, *argv):
    return _argv(monkeypatch, 'pub_media', 'moqt://localhost:1/', '-N', 'b',
                 *argv)


def test_pub_media_flags(monkeypatch):
    a = _pub(monkeypatch)
    assert not a.analytics
    assert (a.analytics_namespace, a.analytics_track, a.analytics_interval,
            a.analytics_sets) == ('{ns}/analytics/%reporterId%', 'analytics', 2000,
                                  analytics.VIEWER_SETS)
    a = _pub(monkeypatch, '--analytics-namespace', 'm/{ns}/%reporterId%/x',
             '--analytics-track', 't', '--analytics-interval', '750',
             '--analytics-sets', 'transport, playback')
    assert a.analytics
    assert pub_media._analytics_track(a).to_dict() == {
        'namespace': 'm/b/%reporterId%/x', 'name': 't',
        'packaging': 'moqanalytics', 'isLive': True, 'role': 'metrics',
        'mimeType': 'application/moq-analytics+json',
        'metricSets': ['transport', 'playback'], 'reportInterval': 750}


@pytest.mark.parametrize('argv,error', [
    (['--analytics-namespace', '{ns}/analytics'],
     '--analytics-namespace: must contain %reporterId%'),
    (['--analytics-namespace', '{ns}//%reporterId%'],
     '--analytics-namespace: empty namespace field'),
    (['--analytics-interval', '499'], '--analytics-interval: at least 500'),
    (['--analytics-sets', 'transport,qoe'], '--analytics-sets: unknown qoe'),
    (['--analytics-sets', ','], '--analytics-sets: unknown list'),
])
def test_pub_media_flag_errors(monkeypatch, capsys, argv, error):
    with pytest.raises(SystemExit):
        _pub(monkeypatch, *argv)
    assert error in capsys.readouterr().err


def test_sub_media_flags(monkeypatch, capsys):
    url = 'moqt://localhost:1/'
    a = _argv(monkeypatch, 'sub_media', url)
    assert a.analytics == 'auto' and a.analytics_allow is None
    a = _argv(monkeypatch, 'sub_media', url, '--analytics', 'off',
              '--analytics-allow', 'c.example', '--analytics-allow', '*')
    assert a.analytics == 'off' and a.analytics_allow == ['c.example', '*']
    with pytest.raises(SystemExit):
        _argv(monkeypatch, 'sub_media', url, '--analytics', 'on')
    assert 'invalid choice' in capsys.readouterr().err


# -- through the relay ---------------------------------------------------------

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


class _Watch:
    """A subscriber to each reporter's analytics track on one relay."""

    def __init__(self, port, use_quic, draft, auth=None):
        self.port, self.use_quic, self.draft, self.auth = (
            port, use_quic, draft, auth)
        self.reports = {}
        self.objects = {}
        self.session = None
        self.tracks = {}

    async def __aenter__(self):
        self._stack = contextlib.AsyncExitStack()
        client = MOQTClient('localhost', self.port, path='/',
                            use_quic=self.use_quic, verify_tls=False,
                            supported_drafts=self.draft, auth=self.auth)
        self.session = await self._stack.enter_async_context(
            client.connect())
        await self.session.client_session_init()
        return self

    async def __aexit__(self, *exc):
        await self._stack.aclose()

    async def subscribe(self, r):
        key = r.reporter_id

        def on(msg, _size, _recv_us, group, _subgroup):
            if msg.payload:
                self.objects.setdefault(key, []).append(
                    (group, msg.object_id))
                self.reports.setdefault(key, []).append(
                    json.loads(bytes(msg.payload)))
        t = SubscribedTrack(self.session, r.namespace, r.trackname,
                            on_object=on)
        await t.subscribe(timeout=5)
        self.tracks[key] = t
        return t


def _check_reports(watch, r, want_sets):
    """At least one report, well formed, in increasing groups."""
    reports = watch.reports.get(r.reporter_id, [])
    assert reports, f"no reports from the {r.role} {r.reporter_id}"
    objects = watch.objects[r.reporter_id]
    groups = [g for g, _ in objects]
    assert all(o == 0 for _, o in objects)
    assert groups == sorted(set(groups))
    seqs = [rep['sequence'] for rep in reports]
    assert seqs == sorted(set(seqs))
    for rep, group in zip(reports, groups):
        assert rep['version'] == 'draft-00'
        assert rep['reporter'] == {'id': r.reporter_id, 'role': r.role}
        assert rep['generatedAt'] <= group
        assert all(v is not None for s in rep['sets'] for v in s.values())
    types = {s['type'] for s in reports[-1]['sets']}
    assert want_sets <= types, types
    return reports


async def _run_both(monkeypatch, reporters, port, use_quic, draft,
                    pub_extra=(), sub_extra=(), collector=None):
    """pub_media --analytics and sub_media following its catalog through
    the in-process relay; (watch on the relay, watch on `collector`)."""
    url, ns = _url(port, use_quic), f'an/{port}'
    pub_args = _argv(monkeypatch, 'pub_media', url, '-k', '--draft',
                     str(draft), '-t', '6', '--stats', '0', '--pub-ns',
                     '-N', ns, '--analytics-interval', '500', *pub_extra)
    sub_args = _argv(monkeypatch, 'sub_media', url, '-k', '--draft',
                     str(draft), '-N', ns, '--analyze', '-t', '4', '-i',
                     '1', *sub_extra)
    srv, handle = await _serve(port, use_quic, draft)
    watch = _Watch(port, use_quic, draft)
    far = collector
    try:
        async with contextlib.AsyncExitStack() as stack:
            pub = asyncio.ensure_future(pub_media.run(pub_args))
            await _until(lambda: relay._announced or pub.done(), 10)
            sub = asyncio.ensure_future(sub_media.run(sub_args))
            await stack.enter_async_context(watch)
            if far is not None:
                await stack.enter_async_context(far)
            await _until(lambda: len(reporters) == 2 or sub.done(), 10)
            for r in reporters:
                if r.role == 'publisher' or far is None:
                    await until_published(r.namespace, [r.trackname])
                    await watch.subscribe(r)
                else:
                    await far.subscribe(r)
            assert await asyncio.wait_for(sub, 20) == 0
            await asyncio.wait_for(pub, 20)
    finally:
        await _stop(srv, handle)
    return watch, far


@requires_certs
@pytest.mark.parametrize('draft', [20, 22])
@pytest.mark.parametrize('use_quic', [True, False], ids=['quic', 'wt'])
async def test_both_reporters_reach_a_subscriber(monkeypatch, reporters,
                                                 use_quic, draft):
    port = _procs.free_udp_port()
    watch, _ = await _run_both(monkeypatch, reporters, port, use_quic, draft)
    roles = sorted(r.role for r in reporters)
    assert roles == ['publisher', 'subscriber']
    for r in reporters:
        assert r.namespace == f'an/{port}/analytics/{r.reporter_id}'
        reports = _check_reports(
            watch, r, _PUB_SETS if r.role == 'publisher' else _SUB_SETS)
        last = {s['id']: s for s in reports[-1]['sets']}
        session = last['S1']
        assert session['version'] == f'draft-{draft}'
        assert session['binding'] == ('quic' if use_quic else 'webtransport')
        assert session['setupTime'] > 0
        assert last['T1']['bytesSent'] > 0 and last['T1']['smoothedRtt'] > 0
        if r.role == 'publisher':
            assert last['OT:audio']['objectsSent'] > 0
            assert last['MS:audio']['codec'] == 'pcm-s16'
            assert not any(s['type'].startswith('inbound')
                           for s in reports[-1]['sets'])
        else:
            assert last['IT:audio']['objectsReceived'] > 0
            assert last['IT:audio']['largestLocation']['group'] >= 0
            assert last['IM:audio']['kind'] == 'audio'
            # Only the sets the catalog lists.
            assert {s['type'] for s in reports[-1]['sets']} <= set(
                analytics.VIEWER_SETS)
        # PUBLISH_DONE when the tool exits.
        assert all(s.done for s in r.subscriptions)


@requires_certs
async def test_analytics_off_reports_nothing(monkeypatch, reporters):
    port = _procs.free_udp_port()
    url, ns = _url(port, True), f'an/{port}'
    pub_args = _argv(monkeypatch, 'pub_media', url, '-k', '-t', '3',
                     '--stats', '0', '--pub-ns', '-N', ns, '--analytics')
    sub_args = _argv(monkeypatch, 'sub_media', url, '-k', '-N', ns,
                     '--analyze', '-t', '2', '-i', '1', '--analytics',
                     'off')
    srv, handle = await _serve(port, True, 22)
    try:
        pub = asyncio.ensure_future(pub_media.run(pub_args))
        await _until(lambda: relay._announced or pub.done(), 10)
        assert await sub_media.run(sub_args) == 0
        await asyncio.wait_for(pub, 20)
    finally:
        await _stop(srv, handle)
    assert [r.role for r in reporters] == ['publisher']


@requires_certs
@pytest.mark.parametrize('use_quic', [True, False], ids=['quic', 'wt'])
async def test_collector_on_a_second_relay(monkeypatch, reporters, tmp_path,
                                           use_quic):
    """The catalog's connectionURI names a second relay that requires a
    CAT; authInfo.cat carries it, base64. Subscriber reports go there
    only; the publisher's stay on its own session."""
    cat = CatAuth('an-kid', 'analytics-secret-0123', 1)
    far_port = _procs.free_udp_port()
    log = tmp_path / 'collector.log'
    proc = _procs.spawn('moq_interop_relay', '--port', far_port, '--cert',
                        CERT, '--key', KEY, '--dual', '--auth-key',
                        cat.spec, log=log)
    collector = _url(far_port, use_quic)
    token = 'base64:' + base64.b64encode(bytes(cat.mint())).decode()
    entry = pub_media._analytics_track

    def with_token(args):
        t = entry(args)
        t.authInfo = {'cat': token}
        return t
    monkeypatch.setattr(pub_media, '_analytics_track', with_token)
    try:
        await asyncio.to_thread(_procs.wait_for, log, 'Listening on', proc)
        port = _procs.free_udp_port()
        watch, far = await _run_both(
            monkeypatch, reporters, port, use_quic, 22,
            pub_extra=('--analytics-collector', collector),
            collector=_Watch(far_port, use_quic, 22, auth=cat))
    finally:
        _procs.stop(proc)
    pub, sub = sorted(reporters, key=lambda r: r.role)
    _check_reports(watch, pub, _PUB_SETS)
    _check_reports(far, sub, _SUB_SETS)
    assert sub.session is not pub.session
    assert sub.reporter_id not in watch.reports


@requires_certs
@pytest.mark.parametrize('use_quic', [True, False], ids=['quic', 'wt'])
async def test_hold_at_forward_state_0_and_resume(monkeypatch, reporters,
                                                  use_quic):
    """Nothing is sent before a subscriber forwards, nor while the relay
    has paused the track; the resume's REQUEST_OK carries the Largest
    Location and reports go on in later groups."""
    monkeypatch.setattr(relay, '_pause_after', 0.5)
    replies = []
    send_reply = None

    def spy(self, request_id, msg):
        if isinstance(msg, RequestOk):
            replies.append(dict(msg.parameters or {}))
        return send_reply(self, request_id, msg)
    port = _procs.free_udp_port()
    url, ns = _url(port, use_quic), f'hold/{port}'
    args = _argv(monkeypatch, 'pub_media', url, '-k', '-t', '9', '--stats',
                 '0', '--pub-ns', '-N', ns, '--analytics-interval', '500')
    srv, handle = await _serve(port, use_quic, 22)
    try:
        pub = asyncio.ensure_future(pub_media.run(args))
        await _until(lambda: reporters or pub.done(), 10)
        r = reporters[0]
        send_reply = _MOQTSessionMixin._send_reply
        monkeypatch.setattr(_MOQTSessionMixin, '_send_reply', spy)
        await asyncio.sleep(1.5)
        assert r.sequence == 0
        async with _Watch(port, use_quic, 22) as watch:
            await until_published(r.namespace, [r.trackname])
            t = await watch.subscribe(r)
            await _until(lambda: len(watch.reports.get(r.reporter_id, ()))
                         >= 2, 5)
            t.unsubscribe()
            # The relay pauses the track: reporting stops.
            await _until(lambda: r._paused, 5)
            held = r.sequence
            largest = r._largest
            await asyncio.sleep(1.5)
            assert r.sequence == held
            replies.clear()
            await watch.subscribe(r)
            await _until(lambda: r.sequence > held, 5)
        await asyncio.wait_for(pub, 20)
    finally:
        await _stop(srv, handle)
    got = [p[ParamType.LARGEST_OBJECT] for p in replies
           if ParamType.LARGEST_OBJECT in p]
    assert largest is not None and tuple(largest) in map(tuple, got), (
        got, largest)
