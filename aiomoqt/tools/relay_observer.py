"""aiomoqt-relay's records helper: the process that runs the sinks of the
relay's telemetry records (aiomoqt.relay_records), and ProcessRunner, the
relay's side of it.

The relay starts `python -m aiomoqt.tools.relay_observer` and writes the
record stream to it over a socket pair, the helper's end passed as a file
descriptor. The helper reads it into its sinks until the relay closes its
end, then flushes, closes them and exits. Nothing here imports the relay.
"""
import argparse
import asyncio
import logging
import os
import signal
import socket
import subprocess
import sys
import time
from collections import deque
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from aiomoqt.relay_records import Reader, RecordError, first_seq
from aiomoqt.relay_sinks import (FILE_BACKUPS, FILE_BYTES, FLUSH_S, FileSink,
                                 Sink, call, deliver)
from aiomoqt.utils.logger import get_category_logger

logger = get_category_logger("relay")

MODULE = "aiomoqt.tools.relay_observer"
# Send buffer the relay asks for on its end; the kernel may give less.
SOCKET_BYTES = 4 << 20
# Bytes waiting for the helper past which a new batch is dropped.
BACKLOG_BYTES = 16 << 20
# Bytes the helper reads at a time.
READ_BYTES = 1 << 18
# First and longest wait before a restart; the first again after a helper
# that ran the longest.
RESTART_S = (1.0, 30.0)
# How long close() waits for the helper to exit before it kills it.
STOP_S = 2.0


# -- the helper ---------------------------------------------------------

def observe(sock: socket.socket, sinks: Sequence[Sink], after: int = 0,
            flush_s: float = FLUSH_S, log: logging.Logger = logger) -> int:
    """Feed `sinks` the record stream read from `sock` until its end,
    flushing them every `flush_s`; then flush and close them. `after` is
    the last record the relay sent an earlier helper. Returns 0 at the end
    of the stream, 2 if it cannot be read on."""
    reader = Reader()
    reader.last_seq = after
    buf = bytearray(READ_BYTES)
    view = memoryview(buf)
    sock.settimeout(flush_s)
    flush_at = time.monotonic() + flush_s
    code = 0
    try:
        while True:
            try:
                n: Optional[int] = sock.recv_into(buf)
            except TimeoutError:
                n = None
            if n == 0:
                break
            if n:
                try:
                    records = reader.feed(view[:n])
                except RecordError as e:
                    log.warning(f"relay: records: helper: {e}")
                    code = 2
                    break
                if records:
                    for sink in sinks:
                        deliver(sink, records, log)
            now = time.monotonic()
            if n is None or now >= flush_at:
                for sink in sinks:
                    call(sink, "flush", log)
                flush_at = now + flush_s
        if code == 0:
            try:
                reader.close()
            except RecordError as e:
                log.warning(f"relay: records: helper: stream ended: {e}")
    finally:
        for sink in sinks:
            call(sink, "flush", log)
            call(sink, "close", log)
    return code


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(
        prog="python -m aiomoqt.tools.relay_observer",
        description="aiomoqt-relay's records helper: started by the relay, "
                    "it writes the record stream it reads from --fd to its "
                    "sinks until the relay closes its end.")
    p.add_argument("--fd", type=int, required=True,
                   help="The helper's end of the relay's socket pair")
    p.add_argument("--after", type=int, default=0, metavar="SEQ",
                   help="The last record the relay sent an earlier helper")
    p.add_argument("--records-file", required=True, metavar="PATH",
                   help="Write the records to PATH as JSON lines")
    p.add_argument("--file-bytes", type=int, default=FILE_BYTES,
                   metavar="N", help="Rotate the file past N bytes")
    p.add_argument("--file-backups", type=int, default=FILE_BACKUPS,
                   metavar="N", help="Rotated files kept")
    args = p.parse_args(argv)
    # Only EOF stops the helper: it records the drain that a Ctrl-C or
    # SIGTERM to the process group starts.
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, signal.SIG_IGN)
    if hasattr(os, "nice"):
        try:
            os.nice(19)
        except OSError:
            pass
    sock = socket.socket(fileno=args.fd)
    sinks: List[Sink] = [FileSink(args.records_file, args.file_bytes,
                                  args.file_backups)]
    return observe(sock, sinks, args.after)


# -- the relay's side ---------------------------------------------------

def _send_buffer(sock: socket.socket, size: int) -> None:
    while size >= 1 << 16:
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, size)
            return
        except OSError:
            size >>= 1


def _env() -> Optional[Dict[str, str]]:
    """The helper's environment: None (the relay's) when installed; from a
    checkout, the checkout first on PYTHONPATH, so the helper imports the
    same aiomoqt."""
    root = os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.realpath(__file__))))
    if not os.path.exists(os.path.join(root, "pyproject.toml")):
        return None
    path = os.environ.get("PYTHONPATH")
    return {**os.environ,
            "PYTHONPATH": root if not path else root + os.pathsep + path}


def start_helper(args: Sequence[str], after: int,
                 socket_bytes: int = SOCKET_BYTES
                 ) -> Tuple[subprocess.Popen, socket.socket]:
    """Start the helper with `args`, its reader after record `after`: the
    process, and the relay's end of its socket, non-blocking."""
    ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        _send_buffer(ours, socket_bytes)
        ours.setblocking(False)
        fd = theirs.fileno()
        proc = subprocess.Popen(
            [sys.executable, "-m", MODULE, "--fd", str(fd), "--after",
             str(after), *args],
            pass_fds=(fd,), stdin=subprocess.DEVNULL, env=_env())
    except BaseException:
        ours.close()
        raise
    finally:
        theirs.close()
    return proc, ours


class ProcessRunner:
    """The relay's records to a helper process with `args` (its sink
    settings). start() runs it and sends the stream header; put() hands it
    each batch; poll(), every FLUSH_S on the loop, notices its exit and
    restarts it 1, 2, 4 ... 30 s later. put() never blocks: what the socket
    does not take waits, whole batches in order, and goes when the socket
    has room or at the next put() or poll(). A batch that would take the
    bytes waiting past `max_backlog` is dropped and counted, as are those
    put while no helper runs and those waiting when it dies. Each helper
    gets a stream of its own, its reader told the last record sent, so
    records dropped in between read as a gap. `batches` and `records`
    count those sent whole."""

    def __init__(self, args: Sequence[str], *,
                 socket_bytes: int = SOCKET_BYTES,
                 max_backlog: int = BACKLOG_BYTES,
                 restart_s: Tuple[float, float] = RESTART_S,
                 spawn: Callable[..., Tuple[Any, Any]] = start_helper,
                 log: logging.Logger = logger) -> None:
        self.args = list(args)
        self.socket_bytes = socket_bytes
        self.max_backlog = max_backlog
        self.log = log
        self.batches = self.records = 0
        self.dropped_batches = self.dropped_records = 0
        self.restarts = 0
        self.proc: Any = None
        self.sock: Any = None
        self._spawn = spawn
        self._first_s, self._max_s = restart_s
        self._wait = self._first_s
        self._restart_at: Optional[float] = None
        self._started: Optional[float] = None
        self._ran = False
        self._header = b""
        # What is left to send of the header or a batch, the batch's
        # records (0 for the header) and its last sequence number.
        self._left: Optional[memoryview] = None
        self._left_n = 0
        self._left_last = 0
        # Batches behind it, each (data, records, last sequence number),
        # and their bytes.
        self._queue: deque = deque()
        self._queued = 0
        # Last record of the last batch sent whole.
        self._sent_seq = 0
        self._loop: Any = None
        self._fd = -1
        self._slow = False
        self._warned = False
        self._closed = False

    @property
    def pending(self) -> int:
        """Bytes waiting to be sent."""
        return self._queued + (0 if self._left is None else len(self._left))

    def start(self, header: bytes) -> None:
        self._header = header
        self._start()

    def put(self, data: bytes, records: int) -> None:
        """Send a batch of `records` records, queue it, or drop it."""
        if self._left is not None and self.sock is not None:
            self._send()
        if self.sock is None:
            self._drop(records, False)
            return
        item = (memoryview(data), records, first_seq(data) + records - 1)
        if self._left is None:
            self._left, self._left_n, self._left_last = item
            self._send()
        elif self.pending + len(data) > self.max_backlog:
            self._drop(records, True)
        else:
            self._queue.append(item)
            self._queued += len(data)

    def poll(self) -> None:
        """Notice the helper's exit, restart it when its wait is over, and
        send what waits."""
        if self._closed:
            return
        proc = self.proc
        if proc is None:
            if (self._restart_at is not None
                    and time.monotonic() >= self._restart_at):
                self._start()
            return
        code = proc.poll()
        if code is None:
            if self.sock is None:
                proc.kill()
            elif self._left is not None:
                self._send()
            return
        self.proc = None
        if self.sock is not None:
            self._lost()
        how = f"signal {-code}" if code < 0 else f"code {code}"
        self._schedule(f"relay: records: helper pid {proc.pid} exited with "
                       f"{how}", logging.INFO)

    def close(self, timeout: float = STOP_S) -> None:
        """Send what waits, for up to `timeout` seconds, dropping what does
        not go; close the relay's end, and wait the rest of `timeout` for
        the helper to exit; kill it then."""
        if self._closed:
            return
        self._closed = True
        deadline = time.monotonic() + timeout
        self._unwatch()
        sock, self.sock = self.sock, None
        proc, self.proc = self.proc, None
        if sock is not None:
            if proc is not None and proc.poll() is None:
                try:
                    while self._left is not None:
                        sock.settimeout(max(0.0,
                                            deadline - time.monotonic()))
                        sock.sendall(self._left)
                        self._sent()
                        self._next()
                except OSError:
                    pass
            self._drop_waiting()
            sock.close()
        if proc is None:
            return
        try:
            proc.wait(max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            self.log.warning(f"relay: records: helper pid {proc.pid} did "
                             f"not exit within {timeout:g} s; killed")

    # -- internals

    def _start(self) -> None:
        self._restart_at = None
        self._started = None
        try:
            self.proc, self.sock = self._spawn(self.args, self._sent_seq,
                                               self.socket_bytes)
        except (OSError, subprocess.SubprocessError, ValueError) as e:
            self._schedule(f"relay: records: helper did not start: {e}",
                           logging.WARNING)
            return
        if self._ran:
            self.restarts += 1
        self._ran = True
        self._started = time.monotonic()
        self.log.info(f"relay: records: helper pid {self.proc.pid} started"
                      + (f", restart {self.restarts}" if self.restarts
                         else ""))
        self._left = memoryview(self._header)
        self._left_n, self._left_last = 0, self._sent_seq
        self._send()

    def _schedule(self, what: str, level: int) -> None:
        now = time.monotonic()
        if self._started is not None and now - self._started >= self._max_s:
            self._wait = self._first_s
        wait = self._wait
        self._wait = min(wait * 2, self._max_s)
        self._restart_at = now + wait
        self.log.log(level, f"{what}; restarting in {wait:g} s, records "
                            f"dropped until then")

    def _send(self) -> None:
        """Send what waits, until the socket takes no more."""
        while self._left is not None:
            left = self._left
            try:
                n = self.sock.send(left)
            except (BlockingIOError, InterruptedError):
                n = 0
            except OSError:
                self._lost()
                return
            if n < len(left):
                self._left = left[n:]
                self._watch()
                return
            self._sent()
            self._next()
        self._unwatch()
        if self._slow:
            self._slow = False
            self.log.debug("relay: records: helper caught up")

    def _sent(self) -> None:
        if self._left_n:
            self.batches += 1
            self.records += self._left_n
            self._sent_seq = self._left_last

    def _next(self) -> None:
        if self._queue:
            self._left, self._left_n, self._left_last = self._queue.popleft()
            self._queued -= len(self._left)
        else:
            self._left = None

    def _drop_waiting(self) -> None:
        """Drop what is left of a batch and the batches behind it."""
        if self._left is not None and self._left_n:
            self._drop(self._left_n, False)
        for _, n, _ in self._queue:
            self._drop(n, False)
        self._queue.clear()
        self._queued = 0
        self._left = None

    def _lost(self) -> None:
        """The helper's end is gone, and what waits for it with it."""
        self._unwatch()
        self._drop_waiting()
        self.sock.close()
        self.sock = None

    def _drop(self, records: int, slow: bool) -> None:
        self.dropped_batches += 1
        self.dropped_records += records
        if slow and not self._slow:
            self._slow = True
            self.log.log(logging.DEBUG if self._warned else logging.WARNING,
                         "relay: records: helper not keeping up, records "
                         "dropped")
            self._warned = True

    def _watch(self) -> None:
        """Send the rest when the socket has room, if a loop runs here."""
        if self._loop is not None:
            return
        try:
            loop = asyncio.get_running_loop()
            fd = self.sock.fileno()
            loop.add_writer(fd, self._writable)
        except (RuntimeError, NotImplementedError, ValueError, OSError):
            return
        self._loop, self._fd = loop, fd

    def _unwatch(self) -> None:
        loop, self._loop = self._loop, None
        if loop is not None:
            try:
                loop.remove_writer(self._fd)
            except Exception:
                pass

    def _writable(self) -> None:
        if self._left is None or self.sock is None:
            self._unwatch()
        else:
            self._send()


if __name__ == "__main__":
    sys.exit(main())
