"""pub_media --msfts to two relay processes, one killed and restarted:
the other's groups run on, the restarted one's resume under the same
numbering, the catalog's groups agree on both, and each relay's sent
counter only grows."""
import asyncio
import contextlib
import functools
import hashlib
import socket
import threading
import time

from aiomoqt.client import MOQTClient
from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._procs import free_udp_port, spawn, stop, wait_for
from aiomoqt.tests.test_msfts import P, gop_stream
from aiomoqt.tests.test_pub_media_frindell import _argv
from aiomoqt.tests.test_pub_media_service import _pub_events, _until
from aiomoqt.tools import pub_media
from aiomoqt.track import SubscribedTrack

pytestmark = requires_certs

_NS = 'msfts/two-relays'
_TRACK = 'program-1'
_SECONDS = 18


def _relay(port, log):
    """A relay process; a 2 s idle timeout notices the killed one."""
    return spawn('moq_interop_relay', '--bind', '127.0.0.1', '--port', port,
                 '--dual', '--cert', CERT, '--key', KEY, '--idle-timeout', 2,
                 log=log)


def _url(port):
    return f'moqt://127.0.0.1:{port}/'


class _Watch:
    """The track's and the catalog's objects through one relay,
    subscribing again whenever the relay comes back."""

    def __init__(self, port):
        self.port = port
        self.objects = {}    # (track, group, object) -> (status, digest)
        self.arrived = []    # (monotonic, track, group)

    def _on(self, name, msg, _size, _recv_us, group, _subgroup):
        self.objects[(name, group, msg.object_id)] = (
            int(getattr(msg, 'status', 0) or 0),
            hashlib.sha256(bytes(msg.payload or b'')).hexdigest())
        self.arrived.append((time.monotonic(), name, group))

    async def run(self):
        while True:
            client = MOQTClient('127.0.0.1', self.port, path='/',
                                use_quic=True, verify_tls=False)
            stack = contextlib.AsyncExitStack()

            async def dial():
                s = await stack.enter_async_context(client.connect())
                await s.client_session_init()
                return s
            try:
                s = await asyncio.wait_for(dial(), 3)
                for name in ('catalog', _TRACK):
                    await SubscribedTrack(
                        s, _NS, name,
                        on_object=functools.partial(self._on, name),
                    ).subscribe(timeout=3)
                await s.async_closed()
            except Exception:
                pass
            finally:
                with contextlib.suppress(Exception):
                    await stack.aclose()
            await asyncio.sleep(0.2)

    def groups(self, track, after=0.0, before=float('inf')):
        return {g for t, n, g in self.arrived
                if n == track and after <= t <= before}


def _send(data, port, seconds, done):
    """The stream in 7-packet datagrams, evenly over `seconds`."""
    tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    step = 7 * P
    chunks = [data[i:i + step] for i in range(0, len(data), step)]
    time.sleep(0.3)
    t0 = time.monotonic()
    for k, chunk in enumerate(chunks):
        if done.is_set():
            break
        delay = t0 + seconds * k / len(chunks) - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        tx.sendto(chunk, ('127.0.0.1', port))
    tx.close()


async def test_one_relay_killed_and_restarted_mid_run(monkeypatch, capsys,
                                                      tmp_path):
    pa, pb, pin = free_udp_port(), free_udp_port(), free_udp_port()
    relays = [_relay(pa, tmp_path / 'a.log'), _relay(pb, tmp_path / 'b.log')]
    done = threading.Event()
    # 0.48 s groups, each GOP's bytes unique.
    data, _ = gop_stream(40, frames=12)
    sender = threading.Thread(target=_send, args=(data, pin, 19.0, done),
                              daemon=True)
    watchers = [_Watch(pa), _Watch(pb)]
    tasks = []
    pub = None
    try:
        wait_for(tmp_path / 'a.log', 'Listening on', relays[0])
        wait_for(tmp_path / 'b.log', 'Listening on', relays[1])
        sender.start()
        args = _argv(monkeypatch, 'pub_media', _url(pa), _url(pb), '-k',
                     '-N', _NS, '--ts', f'udp://@:{pin}', '--msfts',
                     '--reconnect', '--stats', '0.5', '--stats-json',
                     '--catalog-interval', '0.5', '-t', str(_SECONDS))
        pub = asyncio.ensure_future(pub_media.run(args))
        tasks = [asyncio.ensure_future(w.run()) for w in watchers]
        wa, wb = watchers
        await _until(lambda: len(wb.groups(_TRACK)) >= 3 or pub.done(), 15)
        assert not pub.done()
        relays[1].kill()
        relays[1].wait()
        killed = time.monotonic()
        await asyncio.sleep(1.0)
        relays[1] = _relay(pb, tmp_path / 'b2.log')
        await asyncio.to_thread(wait_for, tmp_path / 'b2.log',
                                'Listening on', relays[1])
        restarted = time.monotonic()
        await asyncio.wait_for(pub, _SECONDS + 15)
    finally:
        done.set()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if pub is not None and not pub.done():
            pub.cancel()
        for r in relays:
            stop(r)
        if sender.ident is not None:
            sender.join()

    # Relay A: every group, through the outage.
    ga = sorted(wa.groups(_TRACK))
    assert ga == list(range(ga[0], ga[-1] + 1)), ga
    assert wa.groups(_TRACK, killed, restarted)
    # Relay B: groups before the kill and after the restart, numbered on.
    before = wb.groups(_TRACK, before=killed)
    after = wb.groups(_TRACK, after=restarted)
    assert before and after and min(after) > max(before), (before, after)
    # The same object under the same ids on both, the catalog's too.
    common = wa.objects.keys() & wb.objects.keys()
    for key in common:
        assert wa.objects[key] == wb.objects[key], key
    assert {g for n, g, _ in common if n == _TRACK} & after
    cat_after = wb.groups('catalog', after=restarted)
    assert {g for n, g, _ in common if n == 'catalog'} & cat_after

    events = _pub_events(capsys.readouterr().out)
    kinds = [e['event'] for e in events if e['event'] != 'stats']
    assert kinds == ['ready', 'endpoint_lost', 'endpoint_up', 'done'], kinds
    sent = [(i, e['tracks'][_TRACK]['sent']) for i, e in enumerate(events)
            if e['event'] == 'stats' and _TRACK in e['tracks']]
    for relay in (0, 1):
        series = [s[relay] for _, s in sent]
        assert series == sorted(series), (relay, series)
    lost = next(i for i, e in enumerate(events)
                if e['event'] == 'endpoint_lost')
    up = next(i for i, e in enumerate(events) if e['event'] == 'endpoint_up')
    down = [s for i, s in sent if lost < i < up]
    assert down and down[-1][0] > down[0][0]       # A carried on
    at_loss = [s for i, s in sent if i < lost][-1][1]
    assert sent[-1][1][1] > at_loss > 0            # B counted on
