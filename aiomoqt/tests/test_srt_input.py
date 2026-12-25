"""pub_media --ts srt:// through cymedia's RawSource: reopening, backoff,
and MSFTS through the relay byte for byte."""
import asyncio
import logging
import os
import shutil
import socket
import subprocess
import sys
import threading
import time

import pytest

from aiomoqt.media import srt
from aiomoqt.tests._certs import requires_certs
from aiomoqt.tests.test_msfts import _ffmpeg_mpeg2
from aiomoqt.tests.test_msfts_tools import _through_relay
from aiomoqt.tools import pub_media


def _have_srt() -> bool:
    try:
        srt._raw_source_class()
    except srt.SrtUnavailable:
        return False
    if shutil.which('ffmpeg') is None:
        return False
    r = subprocess.run(['ffmpeg', '-hide_banner', '-protocols'],
                       capture_output=True, text=True)
    return 'srt' in r.stdout.split()


# Set in CI's srt-input job, where a missing cymedia or SRT is a failure.
REQUIRE_SRT = os.environ.get('AIOMOQT_REQUIRE_SRT') == '1'

needs_srt = pytest.mark.skipif(not REQUIRE_SRT and not _have_srt(),
                               reason='needs cymedia and ffmpeg with SRT')


@pytest.mark.skipif(not REQUIRE_SRT, reason='AIOMOQT_REQUIRE_SRT not set')
def test_srt_is_available_where_required():
    assert _have_srt(), 'cymedia RawSource or ffmpeg SRT missing'


def _port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def _send(clip, port, mode, ref):
    """ffmpeg sending the clip over SRT; tee writes the same mux to `ref`,
    fails when the SRT side does, and linger sends its tail before closing."""
    return subprocess.Popen(
        ['ffmpeg', '-v', 'error', '-y', '-re', '-i', str(clip), '-map', '0',
         '-c', 'copy', '-f', 'tee',
         f'[f=mpegts:onfail=abort]srt://127.0.0.1:{port}?mode={mode}&linger=5|[f=mpegts]{ref}'],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE, text=True)


def _call(clip, port, ref, attempts):
    """Calls until an ffmpeg caller gets through, as an encoder retries;
    each attempt's (start s, rc, stderr tail) goes to
    `attempts`."""
    t0 = time.monotonic()
    for _ in range(20):
        start = time.monotonic() - t0
        proc = _send(clip, port, 'caller', ref)
        _, err = proc.communicate(timeout=30)
        attempts.append((round(start, 1), proc.returncode, err[-160:].strip()))
        if proc.returncode == 0:
            return
        time.sleep(0.5)
    pytest.fail(f'no caller got through: {attempts}')


class _Reader:
    """Reads an SrtInput on a thread; stop() closes it, so no read outlives
    the test."""

    def __init__(self, fh):
        self.fh = fh
        self.data = bytearray()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        while chunk := self.fh.read1(65536):
            self.data.extend(chunk)

    def wait_for(self, size, timeout):
        deadline = time.monotonic() + timeout
        while len(self.data) < size and time.monotonic() < deadline:
            time.sleep(0.05)

    def stop(self) -> bytes:
        self.fh.close()
        self.thread.join(5)
        assert not self.thread.is_alive(), 'read1 did not return after close'
        return bytes(self.data)


def _check_prefix(got: bytes, sent: bytes) -> None:
    """SRT may drop what the sender still holds when it closes: the input
    is an exact prefix of the mux, missing at most its last 10%."""
    assert sent.startswith(got), f'received {len(got)} of {len(sent)} bytes, not a prefix'
    assert len(got) >= len(sent) * 0.9, f'received {len(got)} of {len(sent)} bytes'


class _FakeRaw:
    """RawSource stand-in: each open plays the next script entry, bytes
    then an end with that error."""
    script: list = []
    opened: list = []

    def __init__(self, url):
        self.data, self.error = self.script.pop(0)
        self.opened.append(url)

    def read1(self, n=65536):
        data, self.data = self.data, b''
        return data

    def close(self):
        pass


def _fake(monkeypatch, script, url):
    _FakeRaw.script, _FakeRaw.opened = list(script), []
    monkeypatch.setattr(srt, '_raw_source_class', lambda: _FakeRaw)
    fh = srt.SrtInput(url)
    waits = []

    def wait(delay):
        waits.append(delay)
        return not _FakeRaw.script
    monkeypatch.setattr(fh._wake, 'wait', wait)
    return fh, waits


@pytest.fixture
def srt_log(monkeypatch, caplog):
    """INFO records of aiomoqt.media.srt, which does not propagate."""
    monkeypatch.setattr(srt.log, 'level', logging.INFO)
    srt.log.addHandler(caplog.handler)
    yield caplog
    srt.log.removeHandler(caplog.handler)


def test_a_caller_backs_off_from_1_to_30_s(monkeypatch, srt_log):
    fail = (b'', 'srt://127.0.0.1:9000?passphrase=secret: Connection refused')
    script = [fail] * 6 + [(b'ts', 'read: Input/output error'), fail, fail]
    fh, waits = _fake(monkeypatch, script, 'srt://127.0.0.1:9000?passphrase=secret')
    assert fh.read1() == b'ts'
    assert waits == [1, 2, 4, 8, 16, 30]
    assert fh.read1() == b''
    assert waits[6:] == [1, 2, 4]
    lines = [r.getMessage() for r in srt_log.records]
    assert lines[0] == 'SRT: --ts srt://127.0.0.1:9000: Connection refused; reconnecting in 1 s'
    assert len(lines) == 9 and not any('secret' in m for m in lines)


def test_a_listener_waits_for_the_next_caller_at_once(monkeypatch, srt_log):
    script = [(b'a', 'read: Input/output error'), (b'b', None), (b'', 'bind failed'),
              (b'', 'bind failed')]
    fh, waits = _fake(monkeypatch, script, 'srt://:9000?mode=listener&passphrase=secret')
    assert fh.read1() == b'a' and fh.read1() == b'b'
    assert waits == []
    assert fh.read1() == b''
    assert waits == [1, 2] and fh.reconnects == 3
    lines = [r.getMessage() for r in srt_log.records]
    assert lines[0] == 'SRT: --ts srt://:9000: read: Input/output error; waiting for a caller'
    assert len(lines) == 4 and not any('secret' in m for m in lines)


def test_an_unknown_option_is_not_retried(monkeypatch):
    fh, waits = _fake(monkeypatch, [(b'', 'unknown option bogus')], 'srt://h:1?bogus=1')
    assert fh.read1() == b'' and waits == [] and fh.reconnects == 0


def test_close_ends_a_wait_and_the_input(monkeypatch):
    _FakeRaw.script = [(b'', 'refused')] * 2
    monkeypatch.setattr(srt, '_raw_source_class', lambda: _FakeRaw)
    fh = srt.SrtInput('srt://127.0.0.1:9000')
    threading.Timer(0.2, fh.close).start()
    t = time.monotonic()
    assert fh.read1() == b''
    assert time.monotonic() - t < 0.9


def test_missing_cymedia_gives_the_install_hint(monkeypatch):
    monkeypatch.setitem(sys.modules, 'cymedia', None)
    with pytest.raises(SystemExit) as e:
        pub_media._ts_input('srt://127.0.0.1:9000?mode=listener')
    assert "pip install 'aiomoqt[srt]'" in str(e.value)


@needs_srt
def test_a_listener_reopens_for_the_next_caller(tmp_path):
    clip = tmp_path / 'clip.ts'
    _ffmpeg_mpeg2(clip, seconds=4)
    port = _port()
    reader = _Reader(srt.SrtInput(f'srt://127.0.0.1:{port}?mode=listener'))
    sent, attempts = [], []
    try:
        for k in range(2):
            ref = tmp_path / f'sent{k}.ts'
            # Until the last session's end is detected there is no listener.
            _call(clip, port, ref, attempts)
            attempts.append(('received', len(reader.data)))
            sent.append(ref.read_bytes())
        reader.wait_for(sum(map(len, sent)), 10)
    finally:
        got = reader.stop()
    # The muxes are alike: the second starts at the last copy of its opening.
    split = got.rfind(sent[1][:7 * 188])
    assert split > 0, (f'second session not received: {len(got)} bytes, sent '
                       f'{len(sent[0])} twice; attempts {attempts}')
    _check_prefix(got[:split], sent[0])
    _check_prefix(got[split:], sent[1])
    assert reader.fh.reconnects >= 1


@needs_srt
def test_a_caller_retries_until_the_listener_is_up(tmp_path):
    clip = tmp_path / 'clip.ts'
    _ffmpeg_mpeg2(clip, seconds=4)
    port = _port()
    reader = _Reader(srt.SrtInput(f'srt://127.0.0.1:{port}?connect_timeout=300'))
    ref = tmp_path / 'sent.ts'
    proc = None
    try:
        time.sleep(1.5)
        proc = _send(clip, port, 'listener', ref)
        # The caller's backoff reaches at most 30 s before it connects.
        assert proc.wait(60) == 0
        sent = ref.read_bytes()
        reader.wait_for(len(sent), 10)
    finally:
        got = reader.stop()
        if proc is not None and proc.poll() is None:
            proc.kill()
    _check_prefix(got, sent)
    assert reader.fh.reconnects >= 1


@needs_srt
@requires_certs
async def test_srt_ts_round_trips_byte_for_byte(monkeypatch, tmp_path):
    clip = tmp_path / 'clip.ts'
    _ffmpeg_mpeg2(clip, seconds=6)
    port = _port()
    ref, out = tmp_path / 'sent.ts', tmp_path / 'out.ts'
    loop = asyncio.get_running_loop()

    def send_later():
        time.sleep(1.0)
        return _send(clip, port, 'caller', ref).wait(30)
    sender = loop.run_in_executor(None, send_later)
    rc = await _through_relay(
        monkeypatch, 32030, True,
        ['--ts', f'srt://127.0.0.1:{port}?mode=listener', '--msfts'],
        ['--ts-out', str(out), '-t', '30'], seconds=9)
    assert rc == 0 and await sender == 0
    sent, got = ref.read_bytes(), out.read_bytes()
    assert got, 'no objects delivered'
    assert got[1:3] in (b'\x40\x00', b'\x40\x11') and got in sent
    assert len(got) > len(sent) // 2
