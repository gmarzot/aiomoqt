"""MPEG-TS over SRT for pub_media --ts, through cymedia's RawSource.

`srt://HOST:PORT?mode=listener` waits for a caller; any other mode calls.
The URL's query goes to libavformat's SRT protocol as written.
"""
from __future__ import annotations

import threading
from typing import Any, Optional
from urllib.parse import parse_qs, urlsplit

from aiomoqt.utils.logger import get_logger

log = get_logger(__name__)

INSTALL_HINT = "pip install 'aiomoqt[srt]'"
_BACKOFF_S = (1.0, 30.0)


class SrtUnavailable(RuntimeError):
    """cymedia, or SRT in the FFmpeg it links, is missing."""


def is_srt_url(spec: Optional[str]) -> bool:
    return bool(spec) and spec.startswith('srt://')


def _redact(url: str) -> str:
    """The URL without its query, which may carry a passphrase."""
    u = urlsplit(url)
    return f'srt://{u.netloc}'


def _raw_source_class() -> Any:
    try:
        import cymedia
    except ImportError as e:
        raise SrtUnavailable(f'SRT input needs cymedia ({INSTALL_HINT})') from e
    if not hasattr(cymedia, 'RawSource'):
        raise SrtUnavailable(f'SRT input needs cymedia 0.1.5 or later ({INSTALL_HINT})')
    if not cymedia.have_protocol('srt'):
        raise SrtUnavailable('the FFmpeg cymedia links has no SRT; see cymedia\'s '
                             'scripts/build-ffmpeg.sh')
    return cymedia.RawSource


class SrtInput:
    """A TS byte stream from SRT. read1() blocks for the next bytes and
    reopens an input that ends: a listener waits for the next caller, a
    caller retries after 1 s, doubling to 30 s. b'' once closed."""

    def __init__(self, url: str):
        self._raw = _raw_source_class()
        self.url = url
        self.name = _redact(url)
        mode = parse_qs(urlsplit(url).query).get('mode', ['caller'])[-1]
        self.listener = mode == 'listener'
        self.closed = False
        self.reconnects = 0
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._src = self._raw(url)
        self._delivered = False
        self._backoff = _BACKOFF_S[0]

    def read1(self, n: int = 65536) -> bytes:
        while True:
            src = self._src
            data = src.read1(n)
            if data:
                self._delivered = True
                return data
            if not self._reopen(src):
                return b''

    def _reopen(self, src) -> bool:
        reason = (src.error or 'ended').removeprefix(f'{self.url}: ').replace(self.url, self.name)
        src.close()
        if self.closed:
            return False
        if reason.startswith('unknown option'):
            log.error('SRT: --ts %s: %s', self.name, reason)
            return False
        if self._delivered:
            self._backoff = _BACKOFF_S[0]
        if self.listener and self._delivered:
            delay = 0.0
            log.info('SRT: --ts %s: %s; waiting for a caller', self.name, reason)
        else:
            delay = self._backoff
            self._backoff = min(delay * 2, _BACKOFF_S[1])
            log.info('SRT: --ts %s: %s; reconnecting in %g s', self.name, reason, delay)
        self._delivered = False
        if delay and self._wake.wait(delay):
            return False
        with self._lock:
            if self.closed:
                return False
            self._src = self._raw(self.url)
            self.reconnects += 1
        return True

    def close(self) -> None:
        with self._lock:
            self.closed = True
            self._wake.set()
            self._src.close()
