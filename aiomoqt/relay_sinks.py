"""Sinks of aiomoqt-relay's telemetry records (aiomoqt.relay_records), and
the inline runner that feeds them from a thread.

A sink takes records as read, in batches. One that raises fails alone: the
batch is counted against it, the first failure is logged as a warning, and
the other sinks go on. Nothing here imports the relay.
"""
import base64
import json
import logging
import os
import threading
import time
from collections import deque
from typing import Any, Dict, Iterable, List, Optional, Sequence

from aiomoqt.relay_records import Reader, Record, RecordError
from aiomoqt.utils.logger import get_category_logger

logger = get_category_logger("relay")

# Batches the runner holds; past either bound the oldest are dropped.
QUEUE_BYTES = 64 << 20
QUEUE_BATCHES = 4096
# How often the runner flushes its sinks.
FLUSH_S = 1.0
# A file sink's size before it rotates, and the rotated files it keeps.
FILE_BYTES = 64 << 20
FILE_BACKUPS = 3


class Sink:
    """Where records go. take() is called from the runner's thread with
    each batch; flush() and close() as their names say. `taken`,
    `dropped` (never given: the runner's queue was full) and `failed`
    (given to a take() that raised) count records."""

    name = "sink"

    def __init__(self, name: Optional[str] = None) -> None:
        if name is not None:
            self.name = name
        self.taken = self.dropped = self.failed = 0
        # Calls that raised.
        self.failures = 0

    def take(self, records: Sequence[Record]) -> None:
        raise NotImplementedError

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass

    def counters(self) -> Dict[str, int]:
        return {"taken": self.taken, "dropped": self.dropped,
                "failed": self.failed}


def _failed(sink: Sink, what: str, log: logging.Logger) -> None:
    sink.failures += 1
    log.log(logging.WARNING if sink.failures == 1 else logging.DEBUG,
            f"relay: records: sink {sink.name}: {what} failed",
            exc_info=True)


def deliver(sink: Sink, records: Sequence[Record],
            log: logging.Logger = logger) -> bool:
    """sink.take(records), counted; False if it raised."""
    try:
        sink.take(records)
    except Exception:
        sink.failed += len(records)
        _failed(sink, "take", log)
        return False
    sink.taken += len(records)
    return True


def call(sink: Sink, what: str, log: logging.Logger = logger) -> None:
    """sink.flush() or sink.close(); an exception is the sink's alone."""
    try:
        getattr(sink, what)()
    except Exception:
        _failed(sink, what, log)


class InlineRunner:
    """Feeds `sinks`, from a thread, the stream start() opens with its
    header and put() goes on with. put() only queues: past `max_bytes` or
    `max_batches` the oldest batches are dropped and counted, here and on
    every sink. Sinks are flushed every `flush_s` and closed by close()."""

    def __init__(self, sinks: Iterable[Sink], *,
                 max_bytes: int = QUEUE_BYTES,
                 max_batches: int = QUEUE_BATCHES,
                 flush_s: float = FLUSH_S,
                 log: logging.Logger = logger) -> None:
        self.sinks: List[Sink] = list(sinks)
        self.max_bytes = max_bytes
        self.max_batches = max_batches
        self.flush_s = flush_s
        self.log = log
        self.batches = self.records = 0
        self.dropped_batches = self.dropped_records = 0
        self.decode_errors = 0
        self.reader = Reader()
        self._header = b""
        self._lock = threading.Lock()
        self._queue: deque = deque()
        self._bytes = 0
        self._wake = threading.Event()
        self._closing = threading.Event()
        self._thread = threading.Thread(target=self._run,
                                        name="relay-records", daemon=True)

    def start(self, header: bytes) -> None:
        self._header = header
        self._thread.start()

    def put(self, data: bytes, records: int) -> None:
        """Queue a batch of `records` records; the oldest make room."""
        dropped = []
        with self._lock:
            queue = self._queue
            queue.append((data, records))
            self._bytes += len(data)
            self.batches += 1
            self.records += records
            while (len(queue) > self.max_batches
                   or self._bytes > self.max_bytes):
                old, n = queue.popleft()
                self._bytes -= len(old)
                dropped.append(n)
        if dropped:
            self._dropped(dropped)
        self._wake.set()

    def _dropped(self, counts: List[int]) -> None:
        n = sum(counts)
        first = not self.dropped_batches
        self.dropped_batches += len(counts)
        self.dropped_records += n
        for sink in self.sinks:
            sink.dropped += n
        if first:
            self.log.warning(f"relay: records: queue full, {n} records "
                             f"dropped")

    def poll(self) -> None:
        """Nothing to supervise: the thread lives as long as the runner."""

    @property
    def queued(self) -> int:
        """Batches waiting."""
        return len(self._queue)

    def close(self, timeout: float = 2.0) -> None:
        """Give the sinks what is queued, for up to `timeout` seconds, and
        close them."""
        if self._closing.is_set() or not self._thread.is_alive():
            return
        self._closing.set()
        self._wake.set()
        self._thread.join(timeout)
        if self._thread.is_alive():
            self.log.warning(f"relay: records: stopped with {self.queued} "
                             f"batches queued")

    # -- the thread

    def _take(self) -> Optional[tuple]:
        with self._lock:
            if not self._queue:
                return None
            item = self._queue.popleft()
            self._bytes -= len(item[0])
            return item

    def _feed(self, data: bytes) -> None:
        try:
            records = self.reader.feed(data)
        except RecordError as e:
            self.decode_errors += 1
            self.log.log(logging.WARNING if self.decode_errors == 1
                         else logging.DEBUG, f"relay: records: {e}")
            self.reader.resync()
            return
        if records:
            for sink in self.sinks:
                deliver(sink, records, self.log)

    def _run(self) -> None:
        self._feed(self._header)
        flush_at = time.monotonic() + self.flush_s
        while True:
            self._wake.wait(max(0.0, flush_at - time.monotonic()))
            self._wake.clear()
            # Read first: what is queued before close() is taken below.
            closing = self._closing.is_set()
            while True:
                item = self._take()
                if item is None:
                    break
                self._feed(item[0])
            if closing or time.monotonic() >= flush_at:
                for sink in self.sinks:
                    call(sink, "flush", self.log)
                flush_at = time.monotonic() + self.flush_s
            if closing:
                for sink in self.sinks:
                    call(sink, "close", self.log)
                return


def _finite(v: Any) -> Any:
    """`v` with infinite floats as null: JSON has none."""
    if isinstance(v, float):
        return v if v - v == 0 else None
    if isinstance(v, dict):
        return {k: _finite(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_finite(x) for x in v]
    return v


def json_line(r: Record) -> str:
    """A record as one JSON object: type, seq and time_ns, then its body's
    members. A client's report is `body`, text as received, or
    `body_base64` when it is not UTF-8."""
    out: Dict[str, Any] = {"type": r.kind, "seq": r.seq, "time_ns": r.time_ns}
    body = r.body
    if r.kind == "client-report":
        out["session"] = body["session"]
        out["session_uid"] = body["session_uid"]
        try:
            out["body"] = body["body"].decode("utf-8")
        except UnicodeDecodeError:
            out["body_base64"] = base64.b64encode(body["body"]).decode()
    else:
        out.update(body)
    try:
        return json.dumps(out, separators=(",", ":"), allow_nan=False)
    except ValueError:
        return json.dumps(_finite(out), separators=(",", ":"))


class FileSink(Sink):
    """JSON lines, one per record (json_line()), appended to `path` and
    rotated past `max_bytes` to path.1 ... path.`backups`. Each file begins
    with the stream's header line. Mode 0640: records may hold addresses
    and session ids."""

    name = "file"

    def __init__(self, path: str, max_bytes: int = FILE_BYTES,
                 backups: int = FILE_BACKUPS,
                 name: Optional[str] = None) -> None:
        super().__init__(name)
        self.path = path
        self.max_bytes = max_bytes
        self.backups = backups
        self.rotations = 0
        self._file: Any = None
        self._size = 0
        self._head: Optional[bytes] = None

    def _open(self) -> Any:
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o640)
        self._file = os.fdopen(fd, "ab")
        self._size = os.fstat(fd).st_size
        if self._size:
            # A writer killed mid-line: start on a line of our own.
            with open(self.path, "rb") as f:
                f.seek(-1, os.SEEK_END)
                if f.read(1) != b"\n":
                    self._file.write(b"\n")
                    self._size += 1
        return self._file

    def _rotate(self) -> None:
        self._file.close()
        self._file = None
        if self.backups > 0:
            for i in range(self.backups - 1, 0, -1):
                src = f"{self.path}.{i}"
                if os.path.exists(src):
                    os.replace(src, f"{self.path}.{i + 1}")
            os.replace(self.path, f"{self.path}.1")
        else:
            os.truncate(self.path, 0)
        self.rotations += 1
        self._open()
        if self._head is not None:
            self._file.write(self._head)
            self._size += len(self._head)

    def take(self, records: Sequence[Record]) -> None:
        f = self._file or self._open()
        for r in records:
            line = (json_line(r) + "\n").encode()
            if r.kind == "stream":
                self._head = line
            elif self._size and self._size + len(line) > self.max_bytes:
                self._rotate()
                f = self._file
            f.write(line)
            self._size += len(line)

    def flush(self) -> None:
        if self._file is not None:
            self._file.flush()

    def close(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None
