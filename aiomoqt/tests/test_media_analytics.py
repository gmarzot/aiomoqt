"""Metric Reports (draft-marzot-moq-client-analytics) from pub_media and
sub_media: the report model, set ids, loss and repeats as defined, the
catalog request, the flags, and both reporters' reports reaching a
subscriber through aiomoqt-relay over raw QUIC and WebTransport at d20
and d22; the collector named by the catalog on a second relay; the
Forward State 0 hold and its resume; reporting across a GOAWAY move."""
import asyncio
import base64
import contextlib
import inspect
import json
import math
import re
import signal
import struct
import time

import pytest

from aiomoqt.cat import CatAuth
from aiomoqt.client import MOQTClient
from aiomoqt.delivery import StreamMapping, SubgroupDelivery
from aiomoqt.media import analytics, msfts
from aiomoqt.media.analytics import AnalyticsReporter
from aiomoqt.media.catalog import Catalog
from aiomoqt.media.cmaf import CmafChunker
from aiomoqt.media.loc import LocFrame
from aiomoqt.media.mpegts import TsRates
from aiomoqt.media import order as order_mod
from aiomoqt.media.order import MediaOrder
from aiomoqt.media.sources import AnnexBAssembler, Mp4Reader
from aiomoqt.messages import Publish, RequestError, RequestOk, Subscribe
from aiomoqt.protocol import _MOQTSessionMixin
from aiomoqt.request_stats import RequestStats
from aiomoqt.session_analytics import AnalyticsTrack, SessionNumbers
from aiomoqt.tests import _procs
from aiomoqt.tests import _report_cddl as cddl
from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._otlp import Collector
from aiomoqt.tests._relay_wait import until_published
from aiomoqt.tests.test_fanout import _Session as _Recording
from aiomoqt.tests.test_goaway_follow import net  # noqa: F401  (fixture)
from aiomoqt.tests.test_media_sources import _PPS, _SPS, _mp4
from aiomoqt.tests.test_pub_media_frindell import _argv
from aiomoqt.tests.test_pub_media_mtt import _encode
from aiomoqt.tests.test_pub_media_ts_timing import _ts, _units
from aiomoqt.tests.test_pub_media_service import _serve, _stop, _until, _url
from aiomoqt.tests.test_relay_client_reports import _client_reports, _relay
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.tools import pub_media, sub_media
from aiomoqt.tools.relay_client_reports import PUBLISH
from aiomoqt.track import (ReceiveTally, SubscribedTrack, TrackEnd,
                           TrackEndKind)
from aiomoqt.context import profile_for
from aiomoqt.utils.url import parse_relay_url
from aiomoqt.types import ParamType, SubscribeDoneCode

_PUB_SETS = {'session', 'transport', 'requests', 'outbound-track',
             'media-source'}
_SUB_SETS = {'session', 'transport', 'requests', 'inbound-track',
             'subscription', 'inbound-media'}
_SIM = 'net.marzresearch.aiomoqt.simulated'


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
        lambda now: [analytics.metric_set('session', 'session:1', now),
                     analytics.metric_set('relay', 'R1', now)],
        metric_sets=('session',), reporter_id='0123456789abcdef')
    assert r.namespace == 'a/analytics/0123456789abcdef'
    assert r.trackname == 'analytics' and r.priority == 255
    assert r.report(7) == {
        'version': 'draft-00', 'reporter': {'id': '0123456789abcdef'},
        'generatedAt': 7, 'sequence': 0,
        'sets': [{'type': 'session', 'id': 'session:1', 'timestamp': 7}]}
    # Any positive interval is kept; 0 would never wait.
    assert AnalyticsReporter(None, 'a/%reporterId%', 'subscriber',
                             lambda now: [], interval_ms=100).interval == 0.1
    for bad in (0, -1, 0.5, math.nan, math.inf):
        with pytest.raises(ValueError):
            AnalyticsReporter(None, 'a/%reporterId%', 'subscriber',
                              lambda now: [], interval_ms=bad)
    # Moved on: the same id, the sequence goes on; modelled values marked.
    r = AnalyticsReporter(None, 'a/%reporterId%', 'subscriber',
                          lambda now: [], reporter_id='0123456789abcdef',
                          sequence=12, simulated=True)
    assert r.report(8) == {
        'version': 'draft-00',
        'reporter': {'id': '0123456789abcdef', _SIM: True},
        'generatedAt': 8, 'sequence': 12, 'sets': []}


def test_labels_and_extension_names():
    assert analytics.label('inbound-track', 2, 'video') == (
        'inbound-track:2:video')
    assert analytics.label('subscription', 1, 4) == 'subscription:1:4'
    assert analytics.ext('objectsRepaired') == (
        'net.marzresearch.aiomoqt.objectsRepaired')
    assert analytics.SIMULATED == _SIM


def test_inbound_counters_count_distinct_objects_and_repeats():
    c = analytics.InboundCounters()
    for g, o in [(0, 0), (0, 1), (0, 1), (1, 0), (0, 0), (1, 0)]:
        c.record('v', g, o, 100)
    assert c.snapshot('v') == {
        'deliveryMode': 'subgroup', 'objectsReceived': 3,
        'bytesReceived': 300, 'groupsReceived': 2, 'duplicateCount': 3,
        'largestLocation': {'group': 1, 'object': 0}}
    # A track that starts over: its Locations are new again.
    c.restart('v')
    c.record('v', 0, 0, 100)
    assert c.snapshot('v')['objectsReceived'] == 4
    assert c.snapshot('none') == {'objectsReceived': 0, 'bytesReceived': 0,
                                  'groupsReceived': 0, 'duplicateCount': 0}


def test_inbound_counters_delivery_mode_per_group():
    """deliveryMode as each group's first object came: a datagram
    (Subgroup ID None), on a stream, or both ways over the set's life."""
    c = analytics.InboundCounters()
    c.record('a', 0, 0, 10, None)
    c.record('a', 1, 0, 10, None)
    c.record('v', 0, 0, 10, 0)
    c.record('v', 0, 1, 10, None)
    assert c.snapshot('a')['deliveryMode'] == 'datagram'
    assert c.snapshot('v')['deliveryMode'] == 'subgroup'
    c.record('a', 2, 0, 10, 3)
    assert c.snapshot('a')['deliveryMode'] == 'mixed'
    assert 'deliveryMode' not in c.snapshot('none')


def test_inbound_counters_out_of_order_and_a_group_that_never_ends():
    c = analytics.InboundCounters()
    # Joined mid-group, gaps filled out of order, then repeats of each.
    for o in (5, 6, 9, 7, 3, 4, 8, 2):
        c.record('v', 0, o, 1)
    for o in range(2, 10):
        c.record('v', 0, o, 1)
    snap = c.snapshot('v')
    assert (snap['objectsReceived'], snap['duplicateCount']) == (8, 8)
    assert c._tracks['v'][6][0] == [2, 10]
    # Every other object lost in a long group: the runs kept are capped,
    # and the newest still tell a repeat.
    c = analytics.InboundCounters()
    for o in range(0, 100_000, 2):
        c.record('v', 0, o, 1)
    assert len(c._tracks['v'][6][0]) == 2 * analytics.InboundCounters.RUNS
    c.record('v', 0, 99_998, 1)
    c.record('v', 0, 99_999, 1)
    snap = c.snapshot('v')
    assert (snap['objectsReceived'], snap['duplicateCount']) == (50_001, 1)


def test_order_counts_an_object_late_only_after_counting_it_lost():
    order = MediaOrder(hold_s=0.5)
    for o in (0, 1, 3):
        order.push(0, o, o, 0.0)
    order.timeout(1.0)
    assert order.skipped_objects == 1 and order.lost_late == 0
    order.push(0, 2, 2, 1.1)
    order.push(0, 2, 2, 1.2)
    order.push(0, 1, 1, 1.3)
    # The order's own `late` takes repeats too.
    assert order.lost_late == 1 and order.late == 3
    # A group joined past its head: the objects before are lost.
    order.push(2, 1, 1, 1.4)
    order.timeout(2.0)
    order.push(2, 0, 0, 2.1)
    assert order.skipped_objects == 2 and order.lost_late == 2


def test_order_keeps_lost_runs_of_the_newest_groups_only():
    order = MediaOrder(hold_s=0.5)
    order.push(0, 0, 0, 0.0)
    now = 0.0
    # Each group joined past its first two objects, which never come.
    for g in range(1, 201):
        now += 1.0
        order.push(g, 2, 2, now)
        order.timeout(now + 0.6)
    assert len(order._lost) == order_mod.LOST_GROUPS
    # Too old to be remembered: late, not counted lost-then-late.
    order.push(1, 0, 0, now)
    assert order.lost_late == 0
    # Within the newest groups: counted once, and the run splits.
    order.push(200, 0, 0, now)
    order.push(200, 0, 0, now)
    assert order.lost_late == 1 and order._lost[200] == [(1, 2)]
    order.push(200, 1, 1, now)
    assert order.lost_late == 2 and 200 not in order._lost


def _checked(reports, sets, now_ms):
    """`sets`, made for one report, checked after the earlier ones."""
    reports.check(cddl.report_of(sets, reports.reporter, now_ms))
    return sets


class _Session:
    def __init__(self, **kw):
        self.negotiated_draft, self._is_wt, self._close_err = 22, False, None
        self._is_client, self.session_uid = True, None
        self.stats = {}
        self.__dict__.update(kw)

    def _path_stats(self):
        return self.stats


def test_session_sets_ids_role_uid_and_a_new_path():
    s = _Session(session_uid=0x0123456789abcdef, stats={
        'bytes_sent': 900, 'bytes_received': 5000, 'lost': 3, 'sent': 40,
        'rtt': 20_000, 'rtt_sample': 21_000, 'cwin': 15000})
    sets = analytics.SessionSets(s, 3, 0.25)
    reports = cddl.Reports(cddl.API)
    session, transport = _checked(reports, sets(1000), 1000)
    first = dict(transport)
    # A caller's change is not kept.
    transport['bytesSent'] = 0
    assert session == {
        'type': 'session', 'id': 'session:3', 'timestamp': 1000,
        'role': 'client', 'transportId': 'transport:3',
        'version': 'draft-22', 'binding': 'quic', 'state': 'established',
        'setupTime': 0.25, 'sessionUid': '0123456789abcdef'}
    assert first == {
        'type': 'transport', 'id': 'transport:3', 'timestamp': 1000,
        'sessionId': 'session:3', 'bytesSent': 900, 'bytesReceived': 5000,
        'packetsLost': 3, 'latestRtt': 0.021, 'smoothedRtt': 0.02,
        'congestionWindow': 15000}
    assert sets.ended() == []
    # picoquic starts its counters over on a new path: so does the set,
    # and the old path's ends with its last values, once.
    s.stats = {'bytes_sent': 10, 'bytes_received': 20, 'lost': 0}
    session, transport = sets(2000)
    (gone,) = sets.ended()
    _checked(reports, [session, transport, gone], 2000)
    assert transport['id'] == session['transportId'] == 'transport:3:2'
    assert gone == {**first, 'ended': True}
    assert sets.ended() == []
    # No RTT sample yet: picoquic's initial values are not reported.
    assert 'smoothedRtt' not in transport
    s.stats = {'bytes_sent': 50, 'bytes_received': 90, 'lost': 0}
    assert sets(3000)[1]['id'] == 'transport:3:2'
    server = _Session(_is_client=False)
    assert analytics.SessionSets(server, 1)(0)[0]['role'] == 'server'


def test_the_session_set_state_and_peer_reporter():
    """`draining` once GOAWAY has been sent or received on the session, at
    either end; `closed` over both. The peer's reporter id once the
    session knows it."""
    def own(**kw):
        return analytics.SessionSets(_Session(**kw), 1)(0)[0]
    assert own()['state'] == 'established'
    assert own(_is_client=False)['state'] == 'established'
    for is_client in (True, False):
        assert own(_is_client=is_client,
                   goaway_received=object())['state'] == 'draining'
        assert own(_is_client=is_client,
                   _goaway_sent=True)['state'] == 'draining'
    assert own(goaway_received=object(), _close_err=(0, ''))['state'] == \
        'closed'
    assert 'peerReporterId' not in own()
    assert own(peer_reporter_id='relay.0a1b')['peerReporterId'] == \
        'relay.0a1b'


def test_final_sets_end_all_but_the_runs():
    """Each set ended but playback; the session closed with the close's
    code and reason; an open subscription done."""
    sets = [{'type': 'session', 'id': 'session:1', 'state': 'draining'},
            {'type': 'transport', 'id': 'transport:1'},
            {'type': 'subscription', 'id': 'subscription:1:2',
             'state': 'active'},
            {'type': 'subscription', 'id': 'subscription:1:4',
             'state': 'error'},
            {'type': 'inbound-track', 'id': 'inbound-track:1:v'},
            {'type': 'playback', 'id': 'playback:1'}]
    assert analytics.final_sets(sets, 0, 'GOAWAY\x00 received') is sets
    by_id = {s['id']: s for s in sets}
    assert by_id['session:1'] == {
        'type': 'session', 'id': 'session:1', 'state': 'closed',
        'ended': True, 'errorCode': 0, 'reason': 'GOAWAY? received'}
    assert by_id['subscription:1:2']['state'] == 'done'
    assert by_id['subscription:1:4']['state'] == 'error'
    assert all(s.get('ended') for s in sets if s['type'] != 'playback')
    assert 'ended' not in by_id['playback:1']
    bare = analytics.final_sets([{'type': 'session', 'id': 'session:1'}])
    assert bare == [{'type': 'session', 'id': 'session:1',
                     'state': 'closed', 'ended': True}]


def test_the_transport_set_counts_packets_where_aiopquic_does():
    """packetsSent and packetsReceived from aiopquic's packet counts, never
    from `sent` (packet numbers); left out where there are none."""
    s = _Session(stats={'bytes_sent': 900, 'bytes_received': 5000,
                        'lost': 3, 'sent': 40, 'packets_sent': 31,
                        'packets_received': 52})
    transport = analytics.SessionSets(s, 1)(1000)[1]
    assert (transport['packetsSent'], transport['packetsReceived'],
            transport['packetsLost']) == (31, 52, 3)
    s.stats = {'bytes_sent': 950, 'bytes_received': 5100, 'sent': 45}
    transport = analytics.SessionSets(s, 1)(2000)[1]
    assert 'packetsSent' not in transport
    assert 'packetsReceived' not in transport


def test_the_transport_set_is_stamped_when_picoquic_took_it(monkeypatch):
    """At picoquic's time of the path stats (`time_us`), on the wall clock;
    at the report time without one, and never later. The session set,
    which takes nothing from them, at the report time."""
    now = 1_797_800_000_000
    mono_us = 7_000_000_000
    monkeypatch.setattr(analytics, '_WALL_QUIC_TIME', False)
    monkeypatch.setattr(time, 'clock_gettime_ns',
                        lambda clock: mono_us * 1000, raising=False)
    monkeypatch.setattr(time, 'CLOCK_MONOTONIC', 1, raising=False)
    s = _Session(stats={'bytes_sent': 900, 'bytes_received': 5000,
                        'lost': 0, 'time_us': mono_us - 1_500_000})
    sets = analytics.SessionSets(s, 1)
    session, transport = sets(now)
    assert (session['timestamp'], transport['timestamp']) == (now, now - 1500)
    for at in (None, 0, mono_us + 2_000_000):
        s.stats = dict(s.stats, time_us=at)
        assert sets(now)[1]['timestamp'] == now
    s.stats = {}
    assert sets(now)[1]['timestamp'] == now
    # Windows: picoquic's time is wall-clock µs.
    monkeypatch.setattr(analytics, '_WALL_QUIC_TIME', True)
    s.stats = {'bytes_sent': 900, 'time_us': (now - 700) * 1000}
    assert sets(now)[1]['timestamp'] == now - 700
    s.stats['time_us'] = (now + 50) * 1000
    assert sets(now)[1]['timestamp'] == now


def test_the_transport_set_time_on_the_real_clock():
    if analytics._WALL_QUIC_TIME:
        pytest.skip('POSIX clock')
    now = int(time.time() * 1000)
    at = time.clock_gettime_ns(time.CLOCK_MONOTONIC) // 1000 - 250_000
    s = _Session(stats={'bytes_sent': 1, 'time_us': at})
    stamp = analytics.SessionSets(s, 1)(now)[1]['timestamp']
    assert now - 300 < stamp <= now - 250


def test_session_set_lifetime_members():
    """startedAt and goawayCount as the session counts them, a measured
    0 included; left out with lifetime=False, and where the session
    keeps neither."""
    s = _Session(started_at=1_797_800_000_123, goaways_received=0)
    own = analytics.SessionSets(s, 1)(1000)[0]
    assert (own['startedAt'], own['goawayCount']) == (1_797_800_000_123, 0)
    s.goaways_received = 2
    assert analytics.SessionSets(s, 1)(1000)[0]['goawayCount'] == 2
    for own in (analytics.SessionSets(s, 1, lifetime=False)(1000)[0],
                analytics.session_set(s, 1000),
                analytics.SessionSets(_Session(), 1)(1000)[0]):
        assert not {'startedAt', 'goawayCount'} & set(own)


def test_receive_tally_streams_reset_and_groups_whole():
    """A group is whole once its end came and each of its streams began
    at its subgroup's first object and ended with a FIN; a peer's reset
    is counted whatever the group."""
    t = ReceiveTally()
    t.opened(0, True)
    t.ended(0, True, True, False)
    # Two subgroups: decided when the last open one ends.
    t.opened(1, True)
    t.opened(1, True)
    t.ended(1, True, True, False)
    assert t.groups_completed == 1
    t.ended(1, True, False, False)
    assert t.groups_completed == 2
    # Joined part-way (no FIRST_OBJECT), reset, or with no end: not whole.
    t.opened(2, False)
    t.ended(2, True, True, False)
    t.opened(3, True)
    t.ended(3, False, False, True)
    t.opened(4, True)
    t.ended(4, True, False, False)
    # A stream bound before the tally: unknown, not counted.
    t.ended(5, True, True, False)
    assert (t.groups_completed, t.streams_reset) == (2, 1)
    for g in range(6, 6 + ReceiveTally.RECENT + 1):
        t.opened(g, True)
    assert len(t._groups) == ReceiveTally.RECENT


class _DgramSession(_Recording):
    def datagram_max_payload(self):
        return 1200

    async def dgram_write_drain(self, data):
        self.writes.append(('dgram', len(data), False))


@pytest.mark.parametrize('mapping', list(StreamMapping))
async def test_a_delivery_counts_groups_sent_and_streams_reset(mapping):
    """groupsSent counts each group once, at its first object sent;
    streamsReset the streams this end reset, a delivery timeout's
    included."""
    d = SubgroupDelivery(_DgramSession(), 1, mapping=mapping)
    for g in range(3):
        for o in range(3):
            await d.write(g, o, b'x', group_start=o == 0)
    assert (d.groups_sent, d.objects_sent, d.streams_reset) == (3, 9, 0)
    d.reset_group()
    resets = 0 if mapping is not StreamMapping.PER_GROUP else 1
    assert d.streams_reset == resets
    d.subgroup_timeout = 0.5
    d._subgroups.expired = 2
    assert d.streams_reset == resets + 2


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


def _msfts_metrics(simulate):
    """_SubMetrics of an mpeg2ts track played out on its PCR, after some
    loss, lateness, repair and repeats."""
    order = MediaOrder()
    order.skipped_objects, order.lost_late, order.late_fetched = 1, 1, 1
    session = _Session(session_uid=0xfedcba9876543210, setup_time=0.25,
                       stats={'rtt': 20_000, 'rtt_sample': 20_000,
                              'lost': 0})
    track = _Stub(order=order, repair_s=0.5, repairs=1, repaired=2,
                  namespace='c/f', session=session, request_id=6, end=None,
                  publish_done=None)
    # The catalog entry inherits the namespace.
    catalog = Catalog.from_dict({'version': 1, 'tracks': [
        {'name': 'program-1', 'packaging': 'mpeg2ts', 'role': 'video',
         'codec': 'avc1.64001f', 'width': 1280}]})
    sub = _Stub(catalog=catalog, tracks={'program-1': track}, feeds=None,
                namespace='c/f')
    model = _Stub(late=7, breaks=2, break_ns=300_000_000, rebuffers=1,
                  last=123)
    lane = _Stub(name='program-1', player=_Stub(
        _jitter=2_500_000.0, buffer_ms=300, model=model))
    m = sub_media._SubMetrics(session, 2, sub, lane, simulate)
    # Counted from here on.
    order.skipped_objects, order.lost_late, order.late_fetched = 4, 3, 2
    track.repairs, track.repaired = 5, 8
    for g in range(3):
        m.inbound.record('program-1', g, 0, 1316)
    m.inbound.record('program-1', 2, 0, 1316)
    sets = m(1000)
    cddl.check_sets(sets, cddl.SUB_CATALOG)
    return {s['id']: s for s in sets}


def test_sub_media_msfts_sets():
    """Only what aiomoqt measures: loss, lateness, repeats and repair on
    inbound-track and subscription, the session's role and UID; no
    frames, frame size, jitter or playback."""
    sets = _msfts_metrics(simulate=False)
    assert set(sets) == {'session:2', 'transport:2', 'inbound-track:2:program-1',
                         'subscription:2:6', 'inbound-media:2:program-1'}
    assert sets['session:2'] == {
        'type': 'session', 'id': 'session:2', 'timestamp': 1000,
        'role': 'client', 'transportId': 'transport:2',
        'version': 'draft-22', 'binding': 'quic', 'state': 'established',
        'setupTime': 0.25, 'sessionUid': 'fedcba9876543210'}
    t = sets['transport:2']
    assert t['smoothedRtt'] == 0.02 and t['packetsLost'] == 0
    assert 'bytesSent' not in t and 'cwnd' not in t
    it = sets['inbound-track:2:program-1']
    assert it == {
        'type': 'inbound-track', 'id': 'inbound-track:2:program-1',
        'timestamp': 1000, 'namespace': ['c', 'f'], 'trackName': 'program-1',
        'sessionId': 'session:2', 'deliveryMode': 'subgroup',
        'objectsReceived': 3, 'bytesReceived': 3948,
        'groupsReceived': 3, 'duplicateCount': 1,
        'largestLocation': {'group': 2, 'object': 0},
        'objectsLost': 3, 'objectsLate': 2,
        'net.marzresearch.aiomoqt.objectsRepaired': 6,
        'net.marzresearch.aiomoqt.objectsRepairedLate': 1}
    assert sets['subscription:2:6'] == {
        'type': 'subscription', 'id': 'subscription:2:6', 'timestamp': 1000,
        'namespace': ['c', 'f'], 'trackName': 'program-1',
        'sessionId': 'session:2', 'trackId': 'inbound-track:2:program-1',
        'requestId': 6, 'state': 'active', 'repairRequestCount': 4}
    assert sets['inbound-media:2:program-1'] == {
        'type': 'inbound-media', 'id': 'inbound-media:2:program-1',
        'timestamp': 1000, 'trackId': 'inbound-track:2:program-1',
        'kind': 'video', 'codec': 'avc1.64001f'}


def _swap_metrics(feeds=None):
    order = MediaOrder()
    session = _Session(session_uid=1)
    track = _Stub(order=order, repair_s=0.5, repairs=0, repaired=0,
                  namespace='c/f', session=session, request_id=6, end=None,
                  publish_done=None)
    sub = _Stub(catalog=None, tracks={'live': track}, feeds=feeds,
                namespace='c/f')
    m = sub_media._SubMetrics(session, 1, sub,
                              _Stub(name='live', player=None))
    return m, sub, track, session


def test_sub_media_counts_go_on_when_a_track_is_replaced():
    """A name's new track object: inbound-track counts never drop; the
    new subscription counts its own FETCHes."""
    m, sub, old, session = _swap_metrics()
    reports = cddl.Reports(cddl.SUB_CATALOG)
    m.inbound.record('live', 0, 0, 1316)
    old.order.skipped_objects, old.order.lost_late = 5, 2
    old.repairs, old.repaired, old.order.late_fetched = 3, 4, 1
    first = {s['id']: s for s in _checked(reports, m(1000), 1000)}
    assert first['subscription:1:6']['repairRequestCount'] == 3
    # The old track goes on a little after the report, then is replaced.
    old.order.skipped_objects = 6
    sub.tracks.pop('live')
    gone = {s['id']: s for s in _checked(reports, m(1500), 1500)}
    assert gone['inbound-track:1:live']['objectsLost'] == 6
    new = _Stub(order=MediaOrder(), repair_s=0.5, repairs=1, repaired=1,
                namespace='c/f', session=session, request_id=8, end=None,
                publish_done=None)
    new.order.skipped_objects = 1
    sub.tracks['live'] = new
    sets = {s['id']: s for s in _checked(reports, m(2000), 2000)}
    it = sets['inbound-track:1:live']
    assert (it['objectsLost'], it['objectsLate']) == (7, 2)
    assert it['net.marzresearch.aiomoqt.objectsRepaired'] == 5
    assert sets['subscription:1:8']['repairRequestCount'] == 1


def test_sub_media_feed_subscription_has_no_repair_count():
    feed_sub = _Stub(request_id=4, end=None, publish_done=None)
    m, _, track, session = _swap_metrics()
    m.sub.feeds = _Stub(feeds={0: _Stub(session=session, sub=feed_sub)})
    track.repairs = 2
    sets = {s['id']: s for s in m(1000)}
    assert 'repairRequestCount' not in sets['subscription:1:4']
    assert 'duplicateCount' not in sets['inbound-track:1:live']


def _subscribed(rid, **kw):
    """A SubscribedTrack's subscription state, as a stub."""
    now = time.monotonic()
    fields = dict(request_id=rid, end=None, publish_done=None, forward=1,
                  subscriber_priority=128, group_order=1,
                  subscribed_at=now - 0.6, established_at=now - 0.4,
                  first_object_at=now - 0.3)
    fields.update(kw)
    return _Stub(**fields)


def test_sub_media_subscription_members_and_its_final_set():
    """The values in effect, response and first-object times and pause
    time from the track; once ended by PUBLISH_DONE, one final set with
    its code and reason, then none; the inbound-track set goes on."""
    m, sub, track, session = _swap_metrics()
    reports = cddl.Reports(cddl.SUB_CATALOG)
    track.__dict__.update(_subscribed(6, subscriber_priority=3,
                                      group_order=2).__dict__)
    s = {x['id']: x for x in _checked(reports, m(1000), 1000)}[
        'subscription:1:6']
    assert (s['state'], s['paused'], s['priority'], s['groupOrder'],
            s['totalPauseTime']) == ('active', False, 3, 'descending', 0.0)
    rt = s['responseTime']
    assert rt['count'] == 1 and rt['counts'][4] == 1
    assert rt['min'] == rt['max'] == rt['sum'] and 0.19 < rt['sum'] < 0.21
    assert 0.09 < s['firstObjectTime'] < 0.11
    assert 'ended' not in s and 'errorCode' not in s
    track.end = TrackEnd(TrackEndKind.DONE, 0x4, 'too\x00 far behind')
    final = {x['id']: x for x in _checked(reports, m(2000), 2000)}[
        'subscription:1:6']
    assert (final['state'], final['ended'], final['errorCode'],
            final['reason']) == ('error', True, 4, 'too? far behind')
    after = {x['id'] for x in _checked(reports, m(3000), 3000)}
    assert 'subscription:1:6' not in after
    assert 'inbound-track:1:live' in after


@pytest.mark.parametrize("draft,expired", [(16, 5), (18, 6), (22, 6)])
def test_sub_media_error_code_is_numbered_as_the_draft_numbers_it(draft,
                                                                  expired):
    """EXPIRED and TOO_FAR_BEHIND trade numbers from d18."""
    track = _subscribed(6)
    track.session = _Stub(_profile=profile_for(draft))
    track.end = TrackEnd(TrackEndKind.DONE, SubscribeDoneCode.EXPIRED, '')
    assert sub_media._subscription_members(track, True)['errorCode'] == (
        expired)


def test_sub_media_session_route_is_the_runs_reporter(monkeypatch):
    """--session-analytics serves each relay session as the run's reporter,
    the session numbered once for both routes."""
    args = _argv(monkeypatch, 'sub_media', 'moqt://localhost:1/',
                 '--session-analytics')
    numbers = SessionNumbers()
    served = args.served_sets = sub_media._ServedSets('0123456789abcdef',
                                                      numbers)
    serve = sub_media._client(args, args.url)[1].session_analytics
    assert serve.reporter_id == '0123456789abcdef'
    assert serve.session_number is numbers
    m, sub, track, session = _swap_metrics()
    served.start(sub, m.lane)
    other = _Session()
    assert numbers(other) == 1
    counts = served.metrics(session)
    assert counts is served.metrics(session) and counts.n == 2
    assert serve.session_number(session) == 2


def test_sub_media_routes_read_the_same_counts():
    """--analytics with --session-analytics reads the session route's
    counts: the same ids and counters on both, each route with its own
    final set."""
    m, sub, track, session = _swap_metrics()
    track.__dict__.update(_subscribed(6).__dict__)
    served = sub_media._ServedSets('0123456789abcdef', SessionNumbers())
    served.start(sub, m.lane)
    counts = served.metrics(session)
    catalog = counts.view(simulate=True)
    served.record('live', 0, 0, 10, 0)
    served.record('live', 0, 1, 10, 0)

    def sets(route, now):
        return {s['id']: s for s in (route.media_sets(now))}
    for route in (counts, catalog):
        assert sets(route, 1000)['inbound-track:1:live']['objectsReceived'] \
            == 2
    assert [s['id'] for s in catalog(1000)][:2] == ['session:1',
                                                     'transport:1']
    served.restart('live')
    served.record('live', 0, 0, 10, 0)
    assert sets(catalog, 1500)['inbound-track:1:live']['objectsReceived'] \
        == 3
    track.end = TrackEnd(TrackEndKind.DONE, 0x4, 'gone')
    for route in (counts, catalog):
        assert sets(route, 2000)['subscription:1:6']['ended'] is True
        assert 'subscription:1:6' not in sets(route, 3000)


def test_sub_media_served_sets_tell_datagrams_from_streams():
    """--session-analytics counts each object's way in as --analytics
    does."""
    served = sub_media._ServedSets('0123456789abcdef', SessionNumbers())
    inbound = analytics.InboundCounters()
    served._metrics = {object(): _Stub(inbound=inbound)}
    served.record('d', 1, 0, 100, None)
    served.record('s', 1, 0, 100, 0)
    served.record('m', 1, 0, 100, None)
    served.record('m', 2, 0, 100, 3)
    assert [inbound.snapshot(n)['deliveryMode'] for n in 'dsm'] == [
        'datagram', 'subgroup', 'mixed']


def test_sub_media_subscription_members_not_measured_are_left_out():
    """A subscription taken from a PUBLISH has no responseTime; paused
    from the start, its pause time runs; one cancelled or closed with the
    session has no errorCode; a stub without the state has none of it."""
    m, sub, track, session = _swap_metrics()
    track.__dict__.update(_subscribed(6, subscribed_at=None, forward=0,
                                      first_object_at=None).__dict__)
    s = {x['id']: x for x in m(1000)}['subscription:1:6']
    assert s['paused'] is True and s['totalPauseTime'] >= 0.4
    assert not {'responseTime', 'firstObjectTime'} & set(s)
    track.end = TrackEnd(TrackEndKind.SESSION_CLOSED, 0x10, 'gone')
    final = {x['id']: x for x in m(2000)}['subscription:1:6']
    assert final['ended'] and final['state'] == 'error'
    assert not {'errorCode', 'reason', 'totalPauseTime'} & set(final)
    bare = {x['id']: x for x in _swap_metrics()[0](1000)}
    assert set(bare['subscription:1:6']) == {
        'type', 'id', 'timestamp', 'namespace', 'trackName', 'sessionId',
        'trackId', 'requestId', 'state', 'repairRequestCount'}


def test_sub_media_inbound_stream_counts():
    """streamsReset and groupsCompleted from the subscription's tally,
    counted from when the sets began and on across a new track object;
    groupsCompleted only for groups that came on streams; neither
    through relay feeds."""
    m, sub, old, session = _swap_metrics()
    # The counts when the sets began.
    m._base['live'] = (old, {'reset': 1, 'completed': 5}, {})
    old.streams_reset, old.groups_completed = 3, 9
    m.inbound.record('live', 0, 0, 10, 0)
    it = {x['id']: x for x in m(1000)}['inbound-track:1:live']
    assert (it['streamsReset'], it['groupsCompleted']) == (2, 4)
    sub.tracks['live'] = new = _Stub(
        order=MediaOrder(), repair_s=0, namespace='c/f', session=session,
        request_id=8, end=None, publish_done=None, streams_reset=1,
        groups_completed=2)
    it = {x['id']: x for x in m(2000)}['inbound-track:1:live']
    assert (it['streamsReset'], it['groupsCompleted']) == (3, 6)
    m.inbound.record('live', 1, 0, 10, None)
    it = {x['id']: x for x in m(3000)}['inbound-track:1:live']
    assert it['deliveryMode'] == 'mixed' and 'groupsCompleted' not in it
    assert it['streamsReset'] == 3
    new.groups_completed = None
    m.sub.feeds = _Stub(feeds={0: _Stub(session=session, sub=new)})
    it = {x['id']: x for x in m(4000)}['inbound-track:1:live']
    assert not {'streamsReset', 'groupsCompleted'} & set(it)


async def test_a_write_cut_short_never_repeats_a_sequence():
    class _Reporter(AnalyticsReporter):
        producing = True
    sent = []

    class _Out:
        async def write(self, group, obj, payload, **kw):
            sent.append(json.loads(payload)['sequence'])
            # The report is out; the move's cancel lands here.
            await asyncio.sleep(3600)
    r = _Reporter(None, 'a/%reporterId%', 'subscriber', lambda now: [],
                  reporter_id='0123456789abcdef', sequence=7)
    task = asyncio.ensure_future(r.produce(_Out()))
    while not sent:
        await asyncio.sleep(0)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert sent == [7] and r.sequence == 8


async def test_end_sends_a_final_report_then_end_of_track():
    """end(): one final report while the peer forwards, its sets ended
    and the session closed with the close's code, then produce() returns;
    paused, end() sends none."""
    class _Reporter(AnalyticsReporter):
        producing = True
    sent = []

    class _Out:
        async def write(self, group, obj, payload, **kw):
            sent.append(json.loads(payload))

    sets = [{'type': 'session', 'id': 'session:1', 'timestamp': 1},
            {'type': 'playback', 'id': 'playback:1', 'timestamp': 1}]
    r = _Reporter(None, 'a/%reporterId%', 'subscriber',
                  lambda now: [dict(s) for s in sets],
                  reporter_id='0123456789abcdef')
    r._production = task = asyncio.ensure_future(r.produce(_Out()))
    await _until(lambda: sent, 2)
    r.end(0, 'bye')
    await asyncio.wait_for(task, 2)
    first, final = sent
    assert 'ended' not in first['sets'][0]
    assert final['sequence'] == 1 and r.sequence == 2
    assert final['sets'] == [
        {'type': 'session', 'id': 'session:1', 'timestamp': 1,
         'ended': True, 'state': 'closed', 'errorCode': 0, 'reason': 'bye'},
        sets[1]]
    sent.clear()
    paused = _Reporter(None, 'a/%reporterId%', 'subscriber', lambda now: [],
                       reporter_id='0123456789abcdef')
    paused.producing = False
    paused._production = task = asyncio.ensure_future(paused.produce(_Out()))
    await asyncio.sleep(0.05)
    paused.end()
    await asyncio.wait_for(task, 2)
    assert sent == []


async def test_wait_done_waits_for_each_peers_publish_done():
    """At once when each subscription is done or never asked for, else
    until the timeout."""
    r = AnalyticsReporter(None, 'a/%reporterId%', 'subscriber',
                          lambda now: [], reporter_id='0123456789abcdef')
    t0 = time.monotonic()
    await r.wait_done()
    peer = r.subscriptions[0]
    peer.request_id = 4
    await r.wait_done(0.1)
    took = time.monotonic() - t0
    assert 0.1 <= took < 0.4, took
    peer.done = True
    t0 = time.monotonic()
    await r.wait_done()
    assert time.monotonic() - t0 < 0.05


async def test_a_report_refreshes_its_collectors_path_figures_first():
    """pub_media's and sub_media's collectors refresh their sessions' path
    figures just before each report is collected."""
    class _Reporter(AnalyticsReporter):
        producing = True
    order = []

    class _Collect:
        async def refresh(self):
            await asyncio.sleep(0)
            order.append('refresh')

        def __call__(self, now_ms):
            order.append('collect')
            return []

    class _Out:
        async def write(self, group, obj, payload, **kw):
            await asyncio.sleep(3600)
    r = _Reporter(None, 'a/%reporterId%', 'subscriber', _Collect(),
                  reporter_id='0123456789abcdef')
    task = asyncio.ensure_future(r.produce(_Out()))
    while not order or order[-1] != 'collect':
        await asyncio.sleep(0)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert order == ['refresh', 'collect']
    for metrics in (pub_media._PubMetrics, sub_media._SubMetrics):
        assert inspect.iscoroutinefunction(metrics.refresh)


def test_sub_media_msfts_sets_simulated():
    """--simulate-player: the PCR playout model's jitter on inbound-media
    and its playback, re-syncs and late packets on playback."""
    sets = _msfts_metrics(simulate=True)
    im = sets['inbound-media:2:program-1']
    assert im['jitter'] == 0.0025
    # TS packets are not frames.
    assert 'framesReceived' not in im and 'frameWidth' not in im
    assert sets['playback:1'] == {
        'type': 'playback', 'id': 'playback:1', 'timestamp': 1000,
        'trackIds': ['inbound-track:2:program-1'], 'state': 'playing',
        'stallCount': 2, 'totalStallTime': 0.3,
        'net.marzresearch.aiomoqt.playoutCushion': 0.3,
        'net.marzresearch.aiomoqt.rebuffers': 1,
        'net.marzresearch.aiomoqt.packetsLate': 7}


# Wall-clock µs, a whole millisecond; frames of 30 fps video.
_T0 = 1_700_000_000_000_000
_FRAME_US = 33_333
_TRANSIT_US = 20_000


class _Player:
    """sub_media --simulate-player on a video and an audio track of one
    render group: the playout model and the metric sets of session `n`.
    Startup counts from 250 ms before the first frame is captured."""

    def __init__(self, packaging='loc', simulate=True, n=2):
        self.packaging, self.simulate = packaging, simulate
        catalog = Catalog.from_dict({'version': 1, 'tracks': [
            {'name': 'video', 'packaging': packaging, 'role': 'video',
             'codec': 'avc1.64001f', 'width': 1280, 'height': 720,
             'timescale': 90000, 'renderGroup': 1, 'targetLatency': 500},
            {'name': 'audio', 'packaging': packaging, 'role': 'audio',
             'codec': 'opus', 'timescale': 48000, 'renderGroup': 1,
             'targetLatency': 500}]})
        self.sub = _Stub(catalog=catalog, tracks={}, feeds=None,
                         namespace='c/f')
        self.pb = sub_media._Playback(None, _T0 - 250_000)
        self.lane = _Stub(name=None, player=None)
        self.chunker = CmafChunker(_Stub(
            timescale=90000, width=64, height=64,
            sample_entry_bytes=struct.pack('>I4s', 86, b'avc1') + bytes(78)))
        self.session = None
        for i, entry in enumerate(catalog.tracks):
            self.pb.select(catalog, entry)
            self.sub.tracks[entry.name] = _Stub(
                namespace='c/f', session=None, request_id=2 * i, end=None,
                publish_done=None)
        self.move(n)

    def move(self, n):
        """The tracks go on through a new session, reported as `n`."""
        self.session = _Session(session_uid=n)
        for t in self.sub.tracks.values():
            t.session = self.session
        self.metrics = sub_media._SubMetrics(
            self.session, n, self.sub, self.lane, self.simulate, self.pb)

    def video(self, i, recv_us=None):
        """Frame i, captured i frames after _T0; by default it arrives
        _TRANSIT_US later."""
        media_us = _T0 + i * _FRAME_US
        if recv_us is None:
            recv_us = media_us + _TRANSIT_US
        g, o = divmod(i, 30)
        if self.packaging == 'cmaf':
            payload = self.chunker.chunk(bytes(100), 3000, o == 0,
                                         decode_time=i * 3000)
            frame = _Stub(payload=payload, timestamp=None)
        else:
            payload = bytes(100)
            frame = LocFrame(payload=payload, key_frame=o == 0,
                             timestamp=media_us)
        self._arrive('video', g, o, recv_us, frame)

    def audio(self, i):
        g, o = divmod(i, 10)
        self._arrive('audio', g, o, _T0 + i * 20_000 + _TRANSIT_US,
                     LocFrame(payload=bytes(40), timestamp=_T0 + i * 20_000))

    def _arrive(self, name, g, o, recv_us, frame):
        msg = _Stub(object_id=o, extensions={}, status=None,
                    payload=frame.payload, stream_flags=None)
        self.pb.on_arrival(name, msg, recv_us, g, 0, frame)
        self.metrics.inbound.record(name, g, o, len(frame.payload))

    def sets(self, now_us):
        sets = self.metrics(now_us // 1000)
        cddl.check_sets(sets, cddl.SUB_CATALOG)
        return {s['id']: s for s in sets}


def _recv(i):
    return _T0 + i * _FRAME_US + _TRANSIT_US


@pytest.mark.parametrize('packaging', ['loc', 'cmaf'])
def test_sub_media_playback_of_a_video_and_audio_pair(packaging):
    """--simulate-player on LOC or CMAF: one playback:1 for the
    presentation, played against the video track, both tracks in
    trackIds; framesDecoded on the video's inbound-media."""
    p = _Player(packaging)
    assert p.sets(_T0)['playback:1'] == {
        'type': 'playback', 'id': 'playback:1',
        'timestamp': _T0 // 1000,
        'trackIds': ['inbound-track:2:video', 'inbound-track:2:audio'],
        'renderGroup': 1, 'state': 'startup'}
    for i in range(60):
        p.video(i)
    for i in range(100):
        p.audio(i)
    now = _recv(59) + 1000
    sets = p.sets(now)
    pb = sets['playback:1']
    # The first frame is due a 500 ms cushion after it arrives.
    assert pb['startupTime'] == pytest.approx(0.25 + 0.02 + 0.5)
    assert pb['state'] == 'playing'
    assert pb['net.marzresearch.aiomoqt.playoutCushion'] == 0.5
    if packaging == 'loc':
        # Wall-clock capture times: capture to render, transit plus cushion.
        assert pb['targetLatency'] == pb['liveLatency'] == pytest.approx(
            _TRANSIT_US / 1e6 + 0.5)
    else:
        # CMAF media time: no capture-to-render latency to hold.
        assert 'targetLatency' not in pb and 'liveLatency' not in pb
    assert pb['bufferLevel'] == pytest.approx(0.499, abs=1e-3)
    assert pb['deadline'] == pb['bufferLevel']
    assert (pb['stallCount'], pb['totalStallTime'],
            pb['objectsNotRendered']) == (0, 0, 0)
    video = sets['inbound-media:2:video']
    assert video['framesReceived'] == video['framesDecoded'] == 60
    assert 'framesDecoded' not in sets['inbound-media:2:audio']


@pytest.mark.parametrize('packaging', ['loc', 'cmaf'])
def test_sub_media_playback_stalls_when_video_comes_late(packaging):
    """Video held back 1.116 s past frame 60's arrival: playback stalls
    once the buffer runs dry, the 19 frames past their deadline are not
    rendered, and the stall lasts from frame 60's deadline to its
    arrival."""
    p = _Player(packaging)
    for i in range(60):
        p.video(i)
    burst = _recv(60) + 1_116_000
    # 0.6 s after frame 60 would have arrived, before the burst.
    assert p.sets(_T0 + 2_620_000)['playback:1']['state'] == 'stalled'
    for i in range(120):
        if i >= 60:
            p.video(i, max(_recv(i), burst))
    sets = p.sets(_recv(119) + 1000)
    pb = sets['playback:1']
    assert pb['state'] == 'playing'
    assert pb['stallCount'] == 1
    assert pb['totalStallTime'] == pytest.approx(0.616, abs=1e-4)
    assert pb['objectsNotRendered'] == 19
    assert sets['inbound-media:2:video']['framesDecoded'] == 120 - 19


def test_sub_media_playback_goes_on_across_a_move():
    """After a GOAWAY move: still playback:1, its stalls counted over the
    run, trackIds those of the new session, and framesDecoded counted
    from the move as framesReceived is."""
    p = _Player()
    for i in range(60):
        p.video(i)
    burst = _recv(60) + 1_116_000
    for i in range(60, 120):
        p.video(i, max(_recv(i), burst))
    p.move(3)
    for i in range(120, 150):
        p.video(i)
    sets = p.sets(_recv(149) + 1000)
    pb = sets['playback:1']
    assert pb['trackIds'] == ['inbound-track:3:video',
                              'inbound-track:3:audio']
    assert pb['stallCount'] == 1 and pb['objectsNotRendered'] == 19
    video = sets['inbound-media:3:video']
    assert video['framesReceived'] == video['framesDecoded'] == 30


def test_sub_media_playback_only_with_simulate_player():
    """Without --simulate-player nothing modelled: no playback, no
    frames."""
    p = _Player(simulate=False)
    for i in range(60):
        p.video(i)
    sets = p.sets(_recv(59) + 1000)
    assert not [s for s in sets.values() if s['type'] == 'playback']
    video = sets['inbound-media:2:video']
    assert 'framesDecoded' not in video and 'framesReceived' not in video


def _delivery(sent=0, size=0, groups=0, shed=0, expired=0, resets=0,
              mapping=StreamMapping.PER_GROUP, priority=128, largest=None):
    return _Stub(objects_sent=sent, bytes_sent=size, groups_sent=groups,
                 streams_reset=resets, mapping=mapping, priority=priority,
                 lane=_Stub(shed=shed, expired=expired), largest=largest)


def _peer(session, delivery=None, **kw):
    """A published track's subscription on `session`, as a stub; by
    default it holds no request."""
    fields = dict(session=session, delivery=delivery, answer=None,
                  subscribers=set(), done=False, request_id=None,
                  subscribe_request_id=None, forward=True, priorities={},
                  group_order=None, published_at=None, answered_at=None,
                  done_status=None, pause_time=lambda: None)
    fields.update(kw)
    return _Stub(**fields)


def test_pub_media_sets():
    """outbound-track counts this session's deliveries; media-source has
    the catalog's frame size and the frames sent, with or without
    --simulate-player."""
    session = _Session(stats={'bytes_sent': 10})
    delivery = _delivery(40, 4000, groups=4, shed=3, expired=2, resets=1,
                         priority=2, largest=(3, 9))
    track = _Stub(namespace='p/q', subscriptions=[
        _peer(session, delivery)])
    catalog = Catalog.from_dict({'version': 1, 'tracks': [
        {'name': 'video', 'packaging': 'loc', 'role': 'video',
         'codec': 'avc1.64001f', 'width': 640, 'height': 360}]})
    pub = _Stub(tracks={'video': track},
                catalog_track=_Stub(catalog=catalog))
    ep = _Stub(session=session, setup_s=0.1)
    st = pub_media._TrackStats()
    st.objects, st.groups, st.bytes = 10, 1, 1000

    def sets(simulate):
        m = pub_media._PubMetrics(ep, 1, pub, {'video': st}, simulate)
        st.objects, st.groups = st.objects + 30, st.groups + 1
        made = m(1000)
        cddl.check_sets(made, cddl.PUB_CATALOG)
        return {s['id']: s for s in made}
    plain = sets(False)
    assert plain['outbound-track:1:video'] == {
        'type': 'outbound-track', 'id': 'outbound-track:1:video',
        'timestamp': 1000, 'namespace': ['p', 'q'], 'trackName': 'video',
        'sessionId': 'session:1', 'deliveryMode': 'subgroup', 'priority': 2,
        'objectsSent': 40, 'objectsSentByPriority': [[2, 40]],
        'bytesSent': 4000, 'groupsSent': 4, 'objectsDropped': 5,
        'objectsDroppedByPriority': [[2, 5]], 'streamsReset': 1,
        'subscriptions': 0, 'largestLocation': {'group': 3, 'object': 9}}
    assert plain['media-source:1:video'] == {
        'type': 'media-source', 'id': 'media-source:1:video',
        'timestamp': 1000, 'trackId': 'outbound-track:1:video',
        'kind': 'video', 'codec': 'avc1.64001f', 'frameWidth': 640,
        'frameHeight': 360, 'framesEncoded': 30, 'keyFramesEncoded': 1}
    ms = sets(True)['media-source:1:video']
    assert (ms['framesEncoded'], ms['keyFramesEncoded'], ms['frameWidth'],
            ms['frameHeight']) == (30, 1, 640, 360)


def test_pub_media_reports_go_on_after_a_track_is_removed():
    """An MSFTS PSI change removes a track whose deliveries were
    counted: its outbound-track set is left out, the rest goes on."""
    session = _Session(stats={})
    delivery = _delivery(4, 400)
    track = _Stub(namespace='p/q', subscriptions=[
        _peer(session, delivery)])
    pub = _Stub(tracks={'live': track}, catalog_track=_Stub(catalog=None))
    m = pub_media._PubMetrics(_Stub(session=session, setup_s=None), 1, pub,
                              {})
    assert 'outbound-track:1:live' in {s['id'] for s in m(1000)}
    pub.tracks.pop('live')
    pub.tracks['live-program-1'] = _Stub(namespace='p/q', subscriptions=[])
    ids = {s['id'] for s in m(2000)}
    assert 'session:1' in ids and 'outbound-track:1:live' not in ids


def test_pub_media_outbound_counts_over_deliveries():
    """A delivery that goes keeps counting in the set; one that sent
    nothing adds no mode or priority; deliveryMode is mixed, and priority
    left out, once objects went both ways and at two priorities."""
    session = _Session(stats={})
    sub = _peer(session, _delivery(
        10, 1000, groups=2, shed=1, resets=1, priority=1))
    pub = _Stub(tracks={'audio': _Stub(namespace='p/q', subscriptions=[sub])},
                catalog_track=_Stub(catalog=None))
    m = pub_media._PubMetrics(_Stub(session=session, setup_s=None), 1, pub,
                              {})
    reports = cddl.Reports(cddl.PUB_CATALOG)

    def track(now):
        return {s['id']: s for s in _checked(reports, m(now), now)}[
            'outbound-track:1:audio']
    one = track(1000)
    assert (one['deliveryMode'], one['priority']) == ('subgroup', 1)
    sub.delivery = _delivery(priority=7, mapping=StreamMapping.DATAGRAM)
    two = track(2000)
    assert (two['deliveryMode'], two['priority'], two['objectsSent'],
            two['groupsSent'], two['objectsDropped'],
            two['streamsReset']) == ('subgroup', 1, 10, 2, 1, 1)
    sub.delivery.objects_sent = sub.delivery.groups_sent = 5
    three = track(3000)
    assert three['deliveryMode'] == 'mixed' and 'priority' not in three
    assert (three['objectsSent'], three['groupsSent']) == (15, 7)


async def test_pub_media_routes_are_the_endpoints_reporter(monkeypatch,
                                                          capsys):
    """--session-analytics serves each session as the endpoint's
    reporter, numbered once for both routes; --analytics reads the
    session route's counts."""
    made = []

    class _Client:
        def __init__(self, *a, **kw):
            made.append(self)
            self.session_analytics = None

        def connect(self):
            raise OSError('no relay')
    monkeypatch.setattr(pub_media, 'MOQTClient', _Client)
    args = _pub(monkeypatch, '--session-analytics', '--analytics')
    url = 'moqt://localhost:1/'
    ep = pub_media._Endpoint(url, parse_relay_url(url), args, False)
    assert await ep._dial(url, parse_relay_url(url)) is None
    serve = made[0].session_analytics
    assert serve.reporter_id == ep.reporter_id
    assert serve.session_number is ep.numbers
    assert 'no relay' in capsys.readouterr().out
    session = _Session(stats={})
    delivery = _delivery(4, 400)
    track = _Stub(namespace='p/q', subscriptions=[
        _peer(session, delivery)])
    pub = _Stub(tracks={'live': track}, catalog_track=_Stub(catalog=None))
    served = serve.sets
    ep.session, ep.served, ep.media = session, served, (pub, {}, {})
    assert ep.numbers(_Session()) == 1
    counts = served.metrics(session, serve.session_number(session))
    assert counts is served.metrics(session, 2) and counts.n == 2
    started = []

    async def start(r):
        started.append(r)
    monkeypatch.setattr(analytics.AnalyticsReporter, 'start', start)
    await pub_media._start_analytics(ep, pub, {}, args, {})
    (r,) = started
    delivery.objects_sent = 9
    on_catalog = {s['id']: s for s in r.collect(1000)}
    on_session = {s['id']: s for s in served(session, 2, 1000)}
    assert on_catalog['outbound-track:2:live'] == \
        on_session['outbound-track:2:live']
    assert on_catalog['outbound-track:2:live']['objectsSent'] == 9
    assert 'session:2' in on_catalog


def _counted():
    """A client's counts: a SUBSCRIBE refused, a PUBLISH taken."""
    stats = RequestStats(is_client=True)
    stats.sent(Subscribe(request_id=0, track_namespace=(b'p',),
                         track_name=b't'))
    stats.received(RequestError(request_id=0, error_code=0x10, reason=''))
    stats.sent(Publish(request_id=2))
    stats.received(RequestOk(request_id=2))
    return stats


def _requests(sets):
    return {s['id']: s for s in sets if s['type'] == 'requests'}


def test_both_builders_report_the_sessions_requests():
    """pub_media's and sub_media's sets include their session's requests
    sets, under its N; none for a session without counts."""
    def pub(session):
        return pub_media._PubMetrics(
            _Stub(session=session, setup_s=None), 3,
            _Stub(tracks={}, catalog_track=_Stub(catalog=None)), {})

    def sub(session):
        return sub_media._SubMetrics(
            session, 3, _Stub(catalog=None, tracks={}, feeds=None,
                              namespace='c/f'),
            _Stub(name=None, player=None))
    for make in (pub, sub):
        got = _requests(make(_Session(request_stats=_counted()))(1000))
        assert set(got) == {'requests:3:subscribe:outgoing',
                            'requests:3:publish:outgoing'}, make
        refused = got['requests:3:subscribe:outgoing']
        assert (refused['sessionId'], refused['timestamp'], refused['count'],
                refused['failed'], refused['errorCodes']) == (
            'session:3', 1000, 1, 1, [[0x10, 1]])
        assert got['requests:3:publish:outgoing']['succeeded'] == 1
        assert not _requests(make(_Session())(1000))
        assert not _requests(make(_Session(
            request_stats=RequestStats(True)))(1000))


def test_requests_sets_only_when_asked_for():
    sets = analytics.request_sets(_Session(request_stats=_counted()), 1, 5)
    r = AnalyticsReporter(None, 'a/%reporterId%', 'subscriber',
                          lambda now: sets, metric_sets=('session',))
    assert r.report(5)['sets'] == []
    r.metric_sets = ('session', 'requests')
    assert r.report(5)['sets'] == sets


_SOURCE_KEYS = {'type', 'id', 'timestamp', 'trackId', 'kind', 'codec',
                'bitrate'}


def _source_metrics(catalog, stats, simulate=False, sources=None):
    """_PubMetrics of a publisher of `catalog` with no subscribers."""
    pub = _Stub(tracks={n: _Stub(namespace='p/q', subscriptions=[])
                        for n in stats},
                catalog_track=_Stub(catalog=catalog, state=None))
    return pub_media._PubMetrics(_Stub(session=_Session(), setup_s=None), 1,
                                 pub, stats, simulate, sources)


def _media_sources(m, now_ms):
    return {s['id'].rsplit(':', 1)[1]: s for s in m(now_ms)
            if s['type'] == 'media-source'}


class _Feed:
    """A media track for pub_media._send(), watched while `demand[0]`."""
    timescale = None

    def __init__(self):
        self.demand = [0]

    async def send_frame(self, payload, **kw):
        pass


async def test_pub_media_source_sets_from_an_mp4(monkeypatch, tmp_path):
    """An mp4, nobody watching: its mean bitrate, frame size and rate and
    key-frame interval, not marked simulated; frames counted once a
    viewer takes them. Audio has no frame members."""
    path = tmp_path / 'v.mp4'
    path.write_bytes(_mp4())
    src = Mp4Reader(str(path))
    args = _pub(monkeypatch, '--mp4', str(path), '--analytics')
    cat = pub_media._build_catalog(args, [src.video], None)
    stats = {'video': pub_media._TrackStats(),
             'audio': pub_media._TrackStats()}
    m = _source_metrics(cat, stats, args.simulate_player,
                        pub_media._source_members(args, [src.video], None))
    track = _Feed()

    async def one_pass():
        for s in src.video.samples():
            await pub_media._send(track, stats['video'], s.payload,
                                  s.key_frame)
    await one_pass()
    sets = _media_sources(m, 1000)
    assert src.video.avg_bitrate > 0
    assert sets['video'] == {
        'type': 'media-source', 'id': 'media-source:1:video',
        'timestamp': 1000, 'trackId': 'outbound-track:1:video',
        'kind': 'video', 'codec': src.video.codec_string,
        'bitrate': src.video.avg_bitrate, 'frameWidth': 640,
        'frameHeight': 360, 'framesPerSecond': 30.0,
        'keyFrameInterval': 0.05, 'framesEncoded': 0, 'keyFramesEncoded': 0}
    assert sets['audio'] == {
        'type': 'media-source', 'id': 'media-source:1:audio',
        'timestamp': 1000, 'trackId': 'outbound-track:1:audio',
        'kind': 'audio', 'codec': 'pcm-s16',
        'bitrate': cat.find('audio').bitrate}
    r = AnalyticsReporter(None, 'a/%reporterId%', 'publisher', m,
                          simulated=args.simulate_player)
    assert _SIM not in r.report(1500)['reporter']
    track.demand[0] = 1
    await one_pass()
    await one_pass()
    v = _media_sources(m, 2000)['video']
    assert (v['framesEncoded'], v['keyFramesEncoded'], v['bitrate']) == (
        6, 4, src.video.avg_bitrate)


async def test_pub_media_source_sets_from_a_ts(monkeypatch, tmp_path):
    """--ts: frame size from the SPS at once; bitrate and frame rate once
    the TS path has measured them, left out before, never zero; no
    key-frame interval without --ts-cadence. Audio: its bitrate only."""
    ts = _encode(tmp_path / 'c.ts', 'mpegts', acodec='aac', seconds=4)
    d, units = _units(ts)
    args = _pub(monkeypatch, '--ts', ts, '--analytics')
    video = pub_media._LiveVideo(d.video)
    cat = pub_media._build_catalog(args, video, pub_media._LiveAudio(d))
    stats = {'video': pub_media._TrackStats(),
             'audio': pub_media._TrackStats()}
    m = _source_metrics(cat, stats,
                        sources=pub_media._source_members(args, [video],
                                                          None))
    sets = _media_sources(m, 1000)
    assert sets['video'] == {
        'type': 'media-source', 'id': 'media-source:1:video',
        'timestamp': 1000, 'trackId': 'outbound-track:1:video',
        'kind': 'video', 'codec': video.codec_string, 'frameWidth': 160,
        'frameHeight': 96, 'framesEncoded': 0, 'keyFramesEncoded': 0}
    assert set(sets['audio']) == _SOURCE_KEYS - {'bitrate'}
    rates = TsRates()
    for u in units:
        rates.add(u)
    await pub_media._apply_rates(rates, args, m.pub)
    sets = _media_sources(m, 2000)
    assert sets['video']['bitrate'] == rates.bps['video'] > 0
    assert sets['video']['framesPerSecond'] == 30.0
    assert 'keyFrameInterval' not in sets['video']
    assert sets['audio']['bitrate'] == rates.bps['audio'] > 0
    assert set(sets['audio']) == _SOURCE_KEYS


@pytest.mark.parametrize('simulate', [False, True])
def test_pub_media_source_set_of_an_mpeg2ts_track(simulate):
    """An MSFTS track: the TS bitrate; its objects are packet runs, so no
    frame members, with --simulate-player too."""
    entry = msfts.catalog_track('live', mode=msfts.MODE_UNMODIFIED_PROGRAM,
                                role='video', bitrate=4_000_000)
    st = pub_media._TrackStats()
    m = _source_metrics(Catalog(tracks=[entry]), {'live': st}, simulate)
    for now in (1000, 2000):
        st.objects, st.groups = st.objects + 40, st.groups + 1
        ms = _media_sources(m, now)['live']
    assert ms == {'type': 'media-source', 'id': 'media-source:1:live',
                  'timestamp': 2000, 'trackId': 'outbound-track:1:live',
                  'kind': 'video', 'bitrate': 4_000_000}


@pytest.mark.parametrize('framerate', [None, 25.0])
def test_pub_media_simulate_player_models_only_a_missing_frame_rate(
        framerate):
    """--simulate-player adds the object rate as the frame rate where the
    source gives none, in reports marked simulated; a frame rate the
    source gives stands, with or without it."""
    entry = {'name': 'video', 'packaging': 'loc', 'role': 'video',
             'codec': 'avc1.64001f'}
    if framerate is not None:
        entry['framerate'] = framerate
    cat = Catalog.from_dict({'version': 1, 'tracks': [entry]})
    for simulate in (False, True):
        st = pub_media._TrackStats()
        m = _source_metrics(cat, {'video': st}, simulate)
        m(1000)
        st.objects += 30
        fps = _media_sources(m, 2000)['video'].get('framesPerSecond')
        assert fps == (framerate or (30.0 if simulate else None))
        r = AnalyticsReporter(None, 'a/%reporterId%', 'publisher', m,
                              simulated=simulate)
        assert r.report(3000)['reporter'].get(_SIM) is (simulate or None)


@pytest.mark.parametrize('explicit', [[], ['--catalog-bitrate', '900000']])
def test_pub_media_leaves_out_a_stand_in_bitrate(monkeypatch, explicit):
    """--h264 (and --input) tracks whose source states no bitrate: the
    catalog's stand-in is not the encoded bitrate, so none is sent; a
    --catalog-bitrate is."""
    sc = b'\x00\x00\x00\x01'
    asm = AnnexBAssembler()
    asm.feed(sc + _SPS + sc + _PPS + sc + b'\x65\x88\x84\x00\xff')
    video = pub_media._LiveVideo(asm)
    args = _pub(monkeypatch, '--h264', '-', '--analytics', *explicit)
    cat = pub_media._build_catalog(args, [video], None)
    assert cat.find('video').bitrate == (900_000 if explicit else 2_000_000)
    m = _source_metrics(cat, {'video': pub_media._TrackStats()},
                        sources=pub_media._source_members(args, [video],
                                                          None))
    v = _media_sources(m, 1000)['video']
    assert v.get('bitrate') == (900_000 if explicit else None)
    assert (v['frameWidth'], v['frameHeight']) == (640, 360)
    ingest = _Stub(tracks=[_Stub(name='video', bitrate=None),
                           _Stub(name='audio', bitrate=96_000)])
    assert pub_media._source_members(args, [], ingest) == {
        'video': {'bitrate': None}}


# -- probes of the known violations (_report_cddl.PROBES) ----------------------

def _unwatched():
    """A publisher session of one video track nobody takes."""
    catalog = Catalog.from_dict({'version': 1, 'tracks': [
        {'name': 'video', 'packaging': 'loc', 'role': 'video',
         'codec': 'avc1.64001f', 'width': 640, 'height': 360}]})
    return catalog, {'video': pub_media._TrackStats()}


def probe_pub_catalog():
    m = _source_metrics(*_unwatched())
    return [AnalyticsReporter(None, 'p/%reporterId%', 'publisher', m,
                              reporter_id='0123456789abcdef').report(1000)]


def probe_pub_session():
    m = _source_metrics(*_unwatched())
    served = pub_media._ServedSets(_Stub(media=(m.pub, m.stats, None)))
    return [cddl.report_of(served(_Session(), 1, 1000), cddl.PUB_SESSION,
                           1000)]


# -- flags ---------------------------------------------------------------------

def _pub(monkeypatch, *argv):
    return _argv(monkeypatch, 'pub_media', 'moqt://localhost:1/', '-N', 'b',
                 *argv)


def test_pub_media_flags(monkeypatch):
    a = _pub(monkeypatch)
    assert not a.analytics and not a.simulate_player
    assert not a.session_analytics
    assert _pub(monkeypatch, '--session-analytics').session_analytics
    assert _pub(monkeypatch, '--simulate-player').simulate_player
    assert (a.analytics_namespace, a.analytics_track, a.analytics_interval,
            a.analytics_interval_ms, a.analytics_sets) == (
        '{ns}/analytics/%reporterId%', 'analytics', 2.0, 2000,
        analytics.VIEWER_SETS)
    assert _pub(monkeypatch, '--analytics-interval', '0.1').analytics_interval_ms == 100
    a = _pub(monkeypatch, '--analytics-namespace', 'm/{ns}/%reporterId%/x',
             '--analytics-track', 't', '--analytics-interval', '0.75',
             '--analytics-sets', 'transport, playback')
    assert a.analytics
    assert pub_media._analytics_track(a).to_dict() == {
        'namespace': 'm/b/%reporterId%/x', 'name': 't',
        'packaging': 'moqanalytics', 'isLive': True, 'role': 'metrics',
        'mimeType': 'application/moq-analytics+json',
        'metricSets': ['transport', 'playback'], 'reportInterval': 750}


def test_pub_media_asks_for_every_client_set(monkeypatch):
    """By default, environment included; the relay's set is no client's."""
    assert analytics.VIEWER_SETS == analytics.CLIENT_SETS == (
        'session', 'requests', 'transport', 'outbound-track', 'inbound-track',
        'subscription', 'media-source', 'inbound-media', 'playback',
        'environment')
    assert set(analytics.METRIC_SETS) - set(analytics.CLIENT_SETS) == {
        'relay'}
    entry = pub_media._analytics_track(_pub(monkeypatch, '--analytics'))
    assert entry.to_dict()['metricSets'] == list(analytics.CLIENT_SETS)
    a = _pub(monkeypatch, '--analytics-sets', 'environment,session')
    assert a.analytics_sets == ('environment', 'session')


@pytest.mark.parametrize('argv,error', [
    (['--analytics-namespace', '{ns}/analytics'],
     '--analytics-namespace: must contain %reporterId%'),
    (['--analytics-namespace', '{ns}//%reporterId%'],
     '--analytics-namespace: empty namespace field'),
    (['--analytics-interval', '0'], '--analytics-interval: finite, 1 ms or more'),
    (['--analytics-interval', '-1'], '--analytics-interval: finite, 1 ms or more'),
    (['--analytics-interval', '0.0004'], '--analytics-interval: finite, 1 ms or more'),
    (['--analytics-interval', 'nan'], '--analytics-interval: finite, 1 ms or more'),
    (['--analytics-interval', 'inf'], '--analytics-interval: finite, 1 ms or more'),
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
    # Opt-in: a catalog that asks does not turn reporting on.
    assert a.analytics == 'off' and a.analytics_allow is None
    assert not a.simulate_player and not a.session_analytics
    a = _argv(monkeypatch, 'sub_media', url, '--session-analytics',
              '--analytics', 'auto')
    assert a.session_analytics and a.analytics == 'auto'
    with pytest.raises(SystemExit):
        _argv(monkeypatch, 'sub_media', '-Q', '--session-analytics')
    assert 'not with -Q/-W' in capsys.readouterr().err
    a = _argv(monkeypatch, 'sub_media', url, '--analytics', 'auto',
              '--analytics-allow', 'c.example', '--analytics-allow', '*',
              '--simulate-player')
    assert a.analytics == 'auto' and a.analytics_allow == ['c.example', '*']
    assert a.simulate_player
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

    def __init__(self, port, use_quic, draft, auth=None, host='localhost'):
        self.port, self.use_quic, self.draft, self.auth = (
            port, use_quic, draft, auth)
        self.host = host
        self.reports = {}
        self.objects = {}
        self.session = None
        self.tracks = {}

    async def __aenter__(self):
        self._stack = contextlib.AsyncExitStack()
        client = MOQTClient(self.host, self.port, path='/',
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
        assert rep['reporter'] == {'id': r.reporter_id}
        assert rep['generatedAt'] <= group
        assert all(v is not None for s in rep['sets'] for v in s.values())
    types = {s['type'] for s in reports[-1]['sets']}
    assert want_sets <= types, types
    cddl.check_reports(reports, cddl.PUB_CATALOG if r.role == 'publisher'
                       else cddl.SUB_CATALOG)
    return reports


async def _run_both(monkeypatch, reporters, port, use_quic, draft,
                    pub_extra=(), sub_extra=(), collector=None):
    """pub_media --analytics and sub_media following its catalog through
    the in-process relay; (watch on the relay, watch on `collector`)."""
    url, ns = _url(port, use_quic), f'an/{port}'
    pub_args = _argv(monkeypatch, 'pub_media', url, '-k', '--draft',
                     str(draft), '-t', '6', '--stats', '0', '--pub-ns',
                     '-N', ns, '--analytics-interval', '0.5', *pub_extra)
    sub_args = _argv(monkeypatch, 'sub_media', url, '-k', '--draft',
                     str(draft), '-N', ns, '--analyze', '-t', '4', '-i',
                     '1', '--analytics', 'auto', *sub_extra)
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
        session = last['session:1']
        # The last report is the final one, before PUBLISH_DONE.
        assert all(s.get('ended') for s in last.values()
                   if s['type'] != 'playback'), last
        assert (session['state'], session['errorCode']) == ('closed', 0)
        assert not any(s.get('ended') for s in reports[-2]['sets'])
        assert session['role'] == 'client'
        assert session['version'] == f'draft-{draft}'
        assert session['binding'] == ('quic' if use_quic else 'webtransport')
        assert session['setupTime'] > 0
        assert session['transportId'] == 'transport:1'
        t = last['transport:1']
        assert t['sessionId'] == 'session:1'
        assert t['bytesSent'] > 0 and t['smoothedRtt'] > 0
        if r.role == 'publisher':
            ot = last['outbound-track:1:audio']
            assert ot['objectsSent'] > 0 and ot['namespace'] == [
                'an', str(port)]
            assert last['media-source:1:audio']['codec'] == 'pcm-s16'
            assert not any(s['type'].startswith('inbound')
                           for s in reports[-1]['sets'])
        else:
            it = last['inbound-track:1:audio']
            assert it['objectsReceived'] > 0
            assert it['largestLocation']['group'] >= 0
            assert it['namespace'] == ['an', str(port)]
            assert last['inbound-media:1:audio']['kind'] == 'audio'
            sub = next(s for s in reports[-2]['sets']
                       if s['type'] == 'subscription')
            assert sub['id'] == f"subscription:1:{sub['requestId']}"
            assert sub['trackId'] == 'inbound-track:1:audio'
            assert sub['state'] == 'active'
            # Only the sets the catalog lists.
            assert {s['type'] for s in reports[-1]['sets']} <= set(
                analytics.VIEWER_SETS)
        # PUBLISH_DONE when the tool exits.
        assert all(s.done for s in r.subscriptions)


async def _publisher_reports(monkeypatch, reporters, use_quic, pub_extra,
                             view=None):
    """pub_media --analytics through the in-process relay at d22, nobody
    on its media tracks until `view` is subscribed after two reports; the
    publisher's media-source sets by track, report by report."""
    port = _procs.free_udp_port()
    url, ns = _url(port, use_quic), f'ms/{port}'
    args = _argv(monkeypatch, 'pub_media', url, '-k', '-t', '5', '--stats',
                 '0', '--pub-ns', '-N', ns, '--analytics-interval', '0.5',
                 *pub_extra)
    srv, handle = await _serve(port, use_quic, 22)
    try:
        async with _Watch(port, use_quic, 22) as watch:
            pub = asyncio.ensure_future(pub_media.run(args))
            await _until(lambda: reporters or pub.done(), 10)
            assert reporters, 'pub_media started no reporter'
            r = reporters[0]
            await until_published(r.namespace, [r.trackname])
            await watch.subscribe(r)
            if view is not None:
                await _until(lambda: len(watch.reports.get(
                    r.reporter_id, [])) >= 2, 10)
                await SubscribedTrack(watch.session, ns, view,
                                      on_object=lambda *a: None
                                      ).subscribe(timeout=5)
            await asyncio.wait_for(pub, 20)
    finally:
        await _stop(srv, handle)
    reports = _check_reports(watch, r, {'session', 'media-source'})
    out = {}
    for rep in reports:
        for s in rep['sets']:
            if s['type'] == 'media-source':
                out.setdefault(s['id'].rsplit(':', 1)[1], []).append(s)
    return out


@requires_certs
@pytest.mark.parametrize('use_quic', [True, False], ids=['quic', 'wt'])
async def test_pub_media_mp4_source_sets_through_the_relay(
        monkeypatch, reporters, tmp_path, use_quic):
    """An mp4's video and audio on one session: the source's bitrate,
    frame size and rate and key-frame interval while nobody watches,
    frames counted once a viewer subscribes; audio has no frame
    members."""
    clip = _encode(tmp_path / 'c.mp4', 'mp4')
    src = Mp4Reader(clip)
    sets = await _publisher_reports(monkeypatch, reporters, use_quic,
                                    ['--mp4', clip, '--loop'], view='video')
    assert abs(src.video.key_frame_interval - 1.0) < 0.05
    for v in sets['video']:
        assert (v['bitrate'], v['frameWidth'], v['frameHeight'],
                v['framesPerSecond'], v['keyFrameInterval']) == (
            src.video.avg_bitrate, 160, 96, 30.0,
            src.video.key_frame_interval)
    first, last = sets['video'][0], sets['video'][-1]
    assert (first['framesEncoded'], first['keyFramesEncoded']) == (0, 0)
    assert last['framesEncoded'] > 0 and last['keyFramesEncoded'] > 0
    for a in sets['audio']:
        # The final report's ended too.
        assert set(a) - {'ended'} == _SOURCE_KEYS
        assert a['bitrate'] == src.audio.avg_bitrate > 0
    assert sets['audio'][-1]['ended'] and 'ended' not in sets['audio'][-2]


@requires_certs
@pytest.mark.parametrize('use_quic', [True, False], ids=['quic', 'wt'])
async def test_each_tracks_members_through_the_relay(monkeypatch, reporters,
                                                     tmp_path, use_quic):
    """An mp4's video and audio, two tracks on each session: each
    outbound-track, inbound-track and subscription set has its own
    delivery mode, priority, groups and stream counts, settings in effect
    and times, the publisher's its subscriptions, largest Location and
    counts by priority; both session sets their start and GOAWAY
    count."""
    clip = _encode(tmp_path / 'c.mp4', 'mp4')
    port = _procs.free_udp_port()
    watch, _ = await _run_both(monkeypatch, reporters, port, use_quic, 22,
                               pub_extra=['--mp4', clip, '--loop'])
    # The last report before the final one.
    last = {r.role: {s['id']: s for s in watch.reports[r.reporter_id][-2][
        'sets']} for r in reporters}
    for sets in last.values():
        own = sets['session:1']
        assert own['startedAt'] <= own['timestamp'] and own['goawayCount'] == 0
    pub, sub = last['publisher'], last['subscriber']
    prios = set()
    for name in ('video', 'audio'):
        ot = pub[f'outbound-track:1:{name}']
        assert ot['deliveryMode'] == 'subgroup', name
        assert 0 < ot['groupsSent'] <= ot['objectsSent'], name
        assert (ot['objectsDropped'], ot['streamsReset']) == (0, 0), name
        prios.add(ot['priority'])
        assert ot['subscriptions'] == 1, name
        assert ot['objectsSentByPriority'] == [
            [ot['priority'], ot['objectsSent']]], name
        assert ot['largestLocation']['group'] >= 0, name
        (served,) = [s for s in pub.values() if s['type'] == 'subscription'
                     and s['trackName'] == name]
        # The relay's SUBSCRIBE: no PUBLISH of ours to time.
        assert (served['trackId'], served['state'], served['paused'],
                served['groupOrder'], served['totalPauseTime']) == (
            f'outbound-track:1:{name}', 'active', False, 'ascending',
            0.0), name
        assert 'responseTime' not in served, name
        it = sub[f'inbound-track:1:{name}']
        assert it['deliveryMode'] == 'subgroup', name
        assert it['streamsReset'] == 0, name
        assert 0 < it['groupsCompleted'] <= it['groupsReceived'], name
    # Audio and video go at their own publisher priorities.
    assert len(prios) == 2
    served = {s['trackName']: s['requestId'] for s in pub.values()
              if s['type'] == 'subscription'}
    assert len(set(served.values())) == len(served) == 3
    catalog = pub['outbound-track:1:catalog']
    assert catalog['subscriptions'] == 1 and 'objectsSent' not in catalog
    subscriptions = [s for s in sub.values() if s['type'] == 'subscription']
    assert sorted(s['trackId'] for s in subscriptions) == [
        'inbound-track:1:audio', 'inbound-track:1:video']
    assert len({s['requestId'] for s in subscriptions}) == 2
    for s in subscriptions:
        assert (s['state'], s['paused'], s['priority'], s['groupOrder'],
                s['totalPauseTime']) == ('active', False, 128, 'ascending',
                                         0.0)
        assert s['responseTime']['count'] == 1
        assert 0 <= s['firstObjectTime'] < 5


@requires_certs
async def test_pub_media_ts_source_sets_through_the_relay(
        monkeypatch, reporters, tmp_path):
    """--ts with --ts-cadence, nobody watching: frame size from the SPS,
    frame rate and key-frame interval from the cadence, and the bitrate
    once the TS path has measured it, never zero."""
    sets = await _publisher_reports(
        monkeypatch, reporters, True,
        ['--ts', _ts(tmp_path), '--ts-cadence', 'fps=30,gop=30'])
    for v in sets['video']:
        assert (v['frameWidth'], v['frameHeight'], v['framesPerSecond'],
                v['keyFrameInterval']) == (160, 96, 30.0, 1.0)
        assert v.get('bitrate', 1) > 0
    assert sets['video'][-1]['bitrate'] > 0


@requires_certs
@pytest.mark.parametrize('analyze', [False, True], ids=['own', 'analyze'])
async def test_simulated_playback_through_the_relay(monkeypatch, reporters,
                                                    tmp_path, analyze):
    """sub_media --simulate-player on pub_media's LOC audio, with the
    --analyze model or a model of its own: playback:1 played against
    the audio track."""
    port = _procs.free_udp_port()
    url, ns = _url(port, True), f'an/{port}'
    pub_args = _argv(monkeypatch, 'pub_media', url, '-k', '-t', '5',
                     '--stats', '0', '--pub-ns', '-N', ns, '--analytics',
                     '--analytics-interval', '0.5')
    sub_args = _argv(monkeypatch, 'sub_media', url, '-k', '-N', ns, '-t',
                     '4', '--analytics', 'auto', '--simulate-player',
                     *(['--analyze', '-i', '1'] if analyze
                       else ['--out', str(tmp_path)]))
    srv, handle = await _serve(port, True, 22)
    try:
        async with _Watch(port, True, 22) as watch:
            pub = asyncio.ensure_future(pub_media.run(pub_args))
            await _until(lambda: relay._announced or pub.done(), 10)
            sub = asyncio.ensure_future(sub_media.run(sub_args))
            await _until(lambda: len(reporters) == 2 or sub.done(), 10)
            r = next(r for r in reporters if r.role == 'subscriber')
            await until_published(r.namespace, [r.trackname])
            await watch.subscribe(r)
            assert await asyncio.wait_for(sub, 20) == 0
            await asyncio.wait_for(pub, 20)
    finally:
        await _stop(srv, handle)
    reports = watch.reports[r.reporter_id]
    cddl.check_reports(reports, cddl.SUB_CATALOG)
    assert all(rep['reporter'][_SIM] is True for rep in reports)
    played = [s for rep in reports for s in rep['sets']
              if s['type'] == 'playback']
    assert len(played) == len(reports)
    for s in played:
        assert s['id'] == 'playback:1'
        assert s['trackIds'] == ['inbound-track:1:audio']
    assert any(s['state'] == 'playing' for s in played)
    last = played[-1]
    assert last['startupTime'] > 0 and last['targetLatency'] > 0
    assert last['objectsNotRendered'] >= 0
    media = {s['id']: s for s in reports[-1]['sets']}['inbound-media:1:audio']
    assert 'framesDecoded' not in media


@requires_certs
@pytest.mark.parametrize('argv', [[], ['--analytics', 'off']],
                         ids=['default', 'off'])
async def test_analytics_off_reports_nothing(monkeypatch, reporters, argv):
    """The catalog asks; sub_media reports only when its flags say so."""
    port = _procs.free_udp_port()
    url, ns = _url(port, True), f'an/{port}'
    pub_args = _argv(monkeypatch, 'pub_media', url, '-k', '-t', '3',
                     '--stats', '0', '--pub-ns', '-N', ns, '--analytics')
    sub_args = _argv(monkeypatch, 'sub_media', url, '-k', '-N', ns,
                     '--analyze', '-t', '2', '-i', '1', *argv)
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
                 '0', '--pub-ns', '-N', ns, '--analytics-interval', '0.5')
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


@requires_certs
async def test_reports_go_on_across_a_goaway_move(net, monkeypatch,  # noqa: F811
                                                  reporters):
    """sub_media moved by its relay's GOAWAY reports on the new session as
    the same reporter: its id kept, `sequence` going on from the last
    report, and the sets of its session 2."""
    net.relay('hub')
    net.relay('b', '--upstream', net.url('hub'))
    a = net.relay('a', '--upstream', net.url('hub'), '--goaway-uri',
                  net.url('b'))
    net.run('pub', 'pub_media', net.url('hub'), '-k', '-N', 'go/on', '-t',
            '60', '--stats', '0', '--pub-ns', '--analytics',
            '--analytics-interval', '0.5')
    await net.until('pub', 'publishing')
    args = _argv(monkeypatch, 'sub_media', net.url('a'), '-k', '-N', 'go/on',
                 '--draft', '22', '--analyze', '-t', '14', '-i', '1',
                 '--analytics', 'auto')
    sub = asyncio.ensure_future(sub_media.run(args))
    try:
        await _until(lambda: reporters or sub.done(), 15)
        first = reporters[0]
        async with _Watch(net.port['a'], True, 22,
                          host='127.0.0.1') as before:
            await before.subscribe(first)
            await _until(lambda: len(before.reports.get(
                first.reporter_id, ())) >= 2, 10)
            a.send_signal(signal.SIGTERM)
            await _until(lambda: len(reporters) == 2 or sub.done(), 20)
        second = reporters[1]
        async with _Watch(net.port['b'], True, 22,
                          host='127.0.0.1') as after:
            await after.subscribe(second)
            await _until(lambda: after.reports.get(second.reporter_id), 10)
        assert await asyncio.wait_for(sub, 30) == 0
    finally:
        if not sub.done():
            sub.cancel()
            await asyncio.gather(sub, return_exceptions=True)
    old = before.reports[first.reporter_id]
    new = after.reports[second.reporter_id]
    cddl.check_reports(old + new, cddl.SUB_CATALOG)
    assert second.reporter_id == first.reporter_id
    assert second.namespace == first.namespace
    assert new[0]['sequence'] == first.sequence > old[-1]['sequence']
    assert {'session:1', 'transport:1', 'inbound-track:1:audio'} <= {
        s['id'] for s in old[-1]['sets']}
    ids = {s['id'] for s in new[0]['sets']}
    assert {'session:2', 'transport:2', 'inbound-track:2:audio'} <= ids, ids
    assert not [i for i in ids if i.split(':')[1] == '1'], ids


# -- .session/analytics (--session-analytics) ----------------------------------

_SERVED_PUB = {'session', 'transport', 'requests', 'outbound-track',
               'media-source'}
_SERVED_SUB = {'session', 'transport', 'requests', 'inbound-track',
               'subscription', 'inbound-media'}


@requires_certs
@pytest.mark.parametrize('use_quic, flag', [
    (True, True), (False, True), (True, False)],
    ids=['quic', 'wt', 'quic-off'])
async def test_session_analytics_reach_the_relays_collector(
        monkeypatch, reporters, use_quic, flag):
    """pub_media and sub_media --session-analytics PUBLISH their
    `.session/analytics` at the request in the relay's reports
    (--collect-session-analytics publish), with their own sets beside the
    session's, as the reporter of their --analytics reports; without the
    flag the relay gets nothing from them."""
    monkeypatch.setattr(AnalyticsTrack, '_next_interval', lambda self: 0.3)
    extra = ['--session-analytics'] if flag else []
    with Collector() as c:
        async with _relay(c, monkeypatch, use_quic, serve=True, mode=PUBLISH,
                          interval=0.5) as (_, connect):
            port = connect.server.port
            url = f"{'moqt' if use_quic else 'https'}://127.0.0.1:{port}/"
            ns = f'sa/{port}'
            # The relay would pick d16, which has no `.session` tracks.
            pub_args = _argv(monkeypatch, 'pub_media', url, '-k', '--draft',
                             '22', '-t', '6', '--stats', '0', '--pub-ns',
                             '-N', ns, '--analytics', *extra)
            sub_args = _argv(monkeypatch, 'sub_media', url, '-k', '--draft',
                             '22', '-N', ns, '--analyze', '-t', '4', '-i',
                             '1', '--analytics', 'auto', *extra)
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
            reporter = connect.server.session_analytics.reporter_id
        records = _client_reports(c)
    if not flag:
        assert records == []
        return
    by_session = {}
    for at, body in records:
        report = json.loads(body)
        assert 'relay' not in report['reporter']
        by_session.setdefault(at['relay.session.id'], []).append(report)
    assert len(by_session) == 2, by_session.keys()
    kinds, sets, ids = {}, {}, {}
    for got in by_session.values():
        types = set().union(*({s['type'] for s in r['sets']} for r in got))
        kind = 'pub' if 'media-source' in types else 'sub'
        cddl.check_reports(got, cddl.PUB_SESSION if kind == 'pub'
                           else cddl.SUB_SESSION)
        kinds[kind] = types
        sets[kind] = {s['id']: s for r in got for s in r['sets']}
        ids[kind] = got[0]['reporter']['id']
        assert all(r['reporter']['id'] == ids[kind] for r in got)
    assert _SERVED_PUB <= kinds['pub'], kinds
    assert _SERVED_SUB <= kinds['sub'], kinds
    assert not {'inbound-track', 'inbound-media'} & kinds['pub']
    assert not {'outbound-track', 'media-source', 'playback'} & kinds['sub']
    assert sets['pub']['media-source:1:audio']['codec'] == 'pcm-s16'
    assert sets['pub']['outbound-track:1:audio']['namespace'] == ['sa', str(port)]
    assert sets['sub']['inbound-track:1:audio']['objectsReceived'] > 0
    # Each tool is one reporter on both routes, its session numbered alike.
    assert ids == {r.role[:3]: r.reporter_id for r in reporters}
    for kind in ('pub', 'sub'):
        assert {i.split(':')[1] for i in sets[kind]} == {'1'}
    # Each session's last report is its final one, before the close.
    for got in by_session.values():
        *before, final = got
        assert not any(r['sets'][0].get('ended') for r in before)
        assert all(s.get('ended') for s in final['sets']), final
        own = final['sets'][0]
        assert (own['type'], own['state'], own['errorCode']) == (
            'session', 'closed', 0)
        assert own['peerReporterId'] == reporter
