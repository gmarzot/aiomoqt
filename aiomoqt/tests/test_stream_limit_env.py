"""AIOMOQT_MAX_STREAMS_UNI reaches the transport configuration of every
listener and dialer; unset, the aiopquic default stands."""
import pytest
from aiopquic.quic.configuration import QuicConfiguration

from aiomoqt import client, server
from aiomoqt.tests._certs import CERT, KEY, requires_certs

_PORT = 38580
_DEFAULT = QuicConfiguration(is_client=True).max_streams_uni


class _Started(Exception):
    pass


@pytest.fixture(params=[None, '4096'], ids=['unset', '4096'])
def limit(request, monkeypatch):
    if request.param is None:
        monkeypatch.delenv('AIOMOQT_MAX_STREAMS_UNI', raising=False)
        return _DEFAULT
    monkeypatch.setenv('AIOMOQT_MAX_STREAMS_UNI', request.param)
    return int(request.param)


@requires_certs
@pytest.mark.parametrize('entry, use_quic, method', [
    ('aiopquic_serve', True, 'serve'),
    ('serve_webtransport', False, 'serve'),
    ('serve_dispatch', True, 'serve_dual')], ids=['quic', 'wt', 'dual'])
async def test_server_advertises_it(monkeypatch, limit, entry, use_quic,
                                          method):
    seen = []
    monkeypatch.setattr(server, entry, lambda *a, **kw: seen.append(
        kw['configuration'].max_streams_uni))
    srv = server.MOQTServer(host='localhost', port=_PORT, certificate=CERT,
                            private_key=KEY, path='/', use_quic=use_quic)
    getattr(srv, method)()
    assert seen == [limit]


@pytest.mark.parametrize('use_quic', [True, False], ids=['quic', 'wt'])
async def test_client_advertises_it(monkeypatch, limit, use_quic):
    seen = []

    def quic(*_a, configuration, **_kw):
        seen.append(configuration.max_streams_uni)
        raise _Started

    class Transport:
        def start(self, **kw):
            seen.append(kw['initial_max_streams_uni'])
            raise _Started

    monkeypatch.setattr(client, 'aiopquic_connect', quic)
    monkeypatch.setattr(client, 'TransportContext', Transport)
    c = client.MOQTClient('localhost', _PORT, path='/', use_quic=use_quic,
                          verify_tls=False)
    with pytest.raises(_Started):
        async with c.connect():
            pass
    assert seen == [limit]
