"""pub_media --analytics: the catalog's publishTracks entry asking
subscribers for Metric Reports (draft-marzot-moq-client-analytics), its round
trip, the flags, and every catalog through the relay over raw QUIC and
WebTransport carrying it."""
import asyncio
import contextlib
import json

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.media.catalog import Catalog, CatalogTrack
from aiomoqt.tests import _report_cddl as cddl
from aiomoqt.tests._certs import requires_certs
from aiomoqt.tests._procs import free_udp_port
from aiomoqt.tests.test_pub_media_frindell import _argv
from aiomoqt.tests.test_pub_media_service import _serve, _stop, _until, _url
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.tools import pub_media
from aiomoqt.track import SubscribedTrack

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
