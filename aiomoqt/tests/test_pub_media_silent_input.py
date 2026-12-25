"""pub_media on a live stdin that stays open but silent: a refused
announcement and SIGINT both end it at once, before the stream tables and
mid-stream. An input that ends is delivered to its last byte."""
import asyncio
import contextlib
import signal
import sys
import threading

import pytest

from aiomoqt.server import MOQTServer
from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests.test_msfts import _ffmpeg_mpeg2
from aiomoqt.tests.test_pub_media_frindell import _argv
from aiomoqt.tests.test_pub_media_mtt import _encode
from aiomoqt.tests.test_pub_media_service import _serve, _stop, _until, _url
from aiomoqt.tools import pub_media, sub_media
from aiomoqt.types import MOQTMessageType, RequestErrorCode

_PORT = 39800
_EXIT_S = 8


@contextlib.asynccontextmanager
async def _pub_media(port, *argv):
    """pub_media in a process, its stdin a pipe held open."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable, '-u', '-m', 'aiomoqt.tools.pub_media',
        _url(port, True), '-k', '--draft', '18', '-N', f'silent/{port}',
        '--pub-ns', '--stats', '0', *argv, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        yield proc
    finally:
        if proc.returncode is None:
            proc.kill()
        await proc.wait()


async def _exit(proc):
    """The rest of the output, once the process has ended by itself."""
    out = (await asyncio.wait_for(proc.stdout.read(), _EXIT_S)).decode()
    await proc.wait()
    assert 'Fatal Python error' not in out, out
    return out


@requires_certs
async def test_refused_announcement_ends_a_silent_input():
    srv = MOQTServer(host='localhost', port=_PORT, certificate=CERT,
                     private_key=KEY, path='/', use_quic=True,
                     supported_drafts=18)

    async def refuse(session, msg):
        # REQUEST_ERROR, the same for every request.
        session.fetch_error(msg.request_id, RequestErrorCode.UNAUTHORIZED,
                            'not yours')
    srv.register_handler(MOQTMessageType.PUBLISH_NAMESPACE, refuse)
    handle = await srv.serve()
    try:
        async with _pub_media(_PORT, '--msfts', '--ts', '-') as proc:
            out = await _exit(proc)
        assert proc.returncode == pub_media.EXIT_SOFTWARE, out
        assert 'not yours' in out
    finally:
        await _stop(srv, handle)


def _media(tmp_path, source):
    if source == 'tables':
        return b''
    if source == 'msfts':
        return _ffmpeg_mpeg2(tmp_path / 'in.ts', seconds=1)
    path = tmp_path / 'in.ts'
    _encode(path, 'mpegts', acodec='aac', layout='mono')
    if source == 'ts':
        return path.read_bytes()
    with pytest.importorskip('av').open(str(path)) as clip:
        return b''.join(bytes(p) for p in clip.demux(video=0))


@requires_certs
@pytest.mark.parametrize('i,source',
                         enumerate(['tables', 'msfts', 'ts', 'h264'], 1))
async def test_sigint_ends_a_silent_input(tmp_path, i, source):
    data = _media(tmp_path, source)
    argv = (['--h264', '-'] if source == 'h264' else ['--ts', '-'])
    if source in ('tables', 'msfts'):
        argv.append('--msfts')
    srv, handle = await _serve(_PORT + i, True, 18)
    try:
        async with _pub_media(_PORT + i, *argv) as proc:
            proc.stdin.write(data)
            await asyncio.wait_for(proc.stdin.drain(), 10)
            await asyncio.wait_for(proc.stdout.readuntil(
                b'publishing...' if data else b'waiting for PAT'), 15)
            await asyncio.sleep(1)
            proc.send_signal(signal.SIGINT)
            out = await _exit(proc)
        assert proc.returncode == 0, out
        assert not data or 'done (signal)' in out
    finally:
        await _stop(srv, handle)


@requires_certs
async def test_an_ended_input_is_delivered_whole(tmp_path, monkeypatch):
    data = _ffmpeg_mpeg2(tmp_path / 'in.ts', seconds=2)
    port, out = _PORT + 5, tmp_path / 'out.ts'
    srv, handle = await _serve(port, True, 18)
    sub = None
    try:
        async with _pub_media(port, '--msfts', '--ts', '-',
                              '--delivery-timeout', '10000') as proc:
            await asyncio.wait_for(proc.stdout.readuntil(b'waiting for PAT'),
                                   15)
            sub = asyncio.ensure_future(sub_media.run(_argv(
                monkeypatch, 'sub_media', _url(port, True), '-k', '--draft',
                '18', '-N', f'silent/{port}', '--ts-out', str(out),
                '-t', '30')))
            await asyncio.sleep(1)
            proc.stdin.write(data)
            proc.stdin.close()
            text = (await asyncio.wait_for(proc.stdout.read(), 20)).decode()
            assert await proc.wait() == 0, text
        await _until(lambda: out.exists()
                     and out.stat().st_size >= len(data), 5)
        assert out.read_bytes() == data
    finally:
        if sub is not None:
            sub.cancel()
            await asyncio.gather(sub, return_exceptions=True)
        await _stop(srv, handle)


async def test_input_thread_runs_in_order_and_ends():
    reader = pub_media._InputThread()
    threads, chunks = set(), iter([b'a', b'b', b'c'])

    def read():
        threads.add(threading.current_thread())
        return next(chunks)
    assert await asyncio.gather(*(reader.run(read) for _ in range(3))) == [
        b'a', b'b', b'c']
    with pytest.raises(OSError, match='gone'):
        await reader.run(_raise, OSError('gone'))
    assert await reader.run(len, b'after') == 5
    thread, = threads
    assert thread.daemon
    del reader
    await _until(lambda: not thread.is_alive(), 5)


def _raise(error):
    raise error
