"""aiomoqt-relay --records-file: the relay's telemetry as records
(aiomoqt.relay_records), handed to a runner: a helper process
(relay_observer.ProcessRunner) or a thread (relay_sinks.InlineRunner).

Events, log lines and clients' reports are appended as they happen and
packed every FLUSH_S; each sample's metrics are packed after its tick, the
loop let in every SLICE_S as the sample's walk does. Nothing is packed per
object.
"""
import asyncio
import itertools
import logging
import math
import time
from typing import (Any, Callable, Dict, Iterator, List, Optional, Protocol,
                    Tuple)

from aiomoqt.relay_records import (EVENT, LOG, NULL_ID, NULL_INT, Batch,
                                   Table, Writer)
from aiomoqt.tools.relay_events import current_request
from aiomoqt.tools.relay_sampler import PATH_KEYS
from aiomoqt.utils.logger import get_category_logger
from aiomoqt.utils.otlp import LogHandler, Record, truncate_address

logger = get_category_logger("relay")

FLUSH_S = 0.1
# Items packed into one batch, the loop let in between batches.
FLUSH_ITEMS = 512
# Items waiting to be packed; past it the oldest are dropped.
MAX_PENDING = 1 << 16
SLICE_S = 0.0005
# Rows packed between looks at the clock.
ROWS_PER_LOOK = 64
# Entries a cache of shown addresses or namespace texts keeps.
CACHE_ENTRIES = 4096

# picoquic's path RTTs (µs) as columns in ms.
_PATH_MS = {"rtt": "rtt_ms", "rtt_min": "rtt_min_ms", "rtt_max": "rtt_max_ms"}
_PATH_MS_AT = tuple(i for i, k in enumerate(PATH_KEYS) if k in _PATH_MS)
# The sessions table's columns for PATH_KEYS, in order.
PATH_COLUMNS = tuple(_PATH_MS.get(k, k) for k in PATH_KEYS)

RELAY = Table("relay", (
    ("lane_bytes", "q"), ("fetches", "q"), ("fetch_cache_bytes", "q"),
    ("fetch_upstream_bytes", "q"), ("cache_efficiency", "d"),
    ("cache_bytes", "q"), ("cache_evictions", "q"),
    ("cache_truncations", "q"), ("admission_open", "?"),
    ("admission_refused", "q"), ("cache_hits", "q"), ("cache_misses", "q"),
    ("thread_cpu", "d"), ("process_cpu", "d"), ("main_cpu", "d"),
    ("proc_cpu", "d"), ("host_busy", "q"), ("host_total", "q"),
    ("host_cpu", "d"), ("late_checks", "q"), ("late_us", "q"),
    ("send_late_ms", "d"), ("lag_p99_ms", "d"), ("lag_max_ms", "d"),
    ("objects_sent", "q"), ("objects_dropped", "q"),
    ("bytes_delivered", "q"), ("bytes_shed", "q"), ("stalled", "d"),
    ("dropped_share", "d"), ("shed_share", "d"),
    ("resident_memory", "q"), ("cpu_capacity", "d"),
    ("analytics_level", "q"), ("records_sent", "q"), ("records_dropped", "q"),
    ("records_batches_sent", "q"), ("records_batches_dropped", "q"),
    ("records_helper_restarts", "q")))
SESSIONS = Table("sessions", (
    ("sid", "q"), ("n", "q"), ("report_n", "q"), ("listed", "?"),
    ("since", "d"), ("transport", "s"), ("draft", "q"), ("addr", "s"),
    ("uid", "s"), ("relay_peer", "?"), ("namespaces", "q"),
    ("subscribing", "q"), ("dgram_drops", "q"), ("reports_too_fast", "q"),
    ("reports_too_big", "q"), ("reports_paused", "q"), ("ended", "?"),
    ("error_code", "q"), ("reason", "s"),
    *((c, "d" if c != k else "q") for c, k in zip(PATH_COLUMNS, PATH_KEYS))))
TRACKS = Table("tracks", (
    ("ident", "q"), ("namespace", "S"), ("name", "s"), ("created", "d"),
    ("bytes_in", "q"), ("bytes_out", "q"), ("objects_in", "q"),
    ("objects_out", "q"), ("groups_in", "q"), ("drops", "q"),
    ("shed_bytes", "q"), ("lost", "q"), ("dropped_done", "q"),
    ("expired_done", "q"), ("dropped_payload_done", "q"),
    ("expired_payload_done", "q"), ("relay_bytes_out", "q"),
    ("groups_seen", "q"), ("groups_done", "q"), ("resets_in", "q"),
    ("duplicates", "q"), ("repairs", "q"), ("streamed", "?"),
    ("datagrams", "?"), ("cache_payload", "q"), ("stalled", "q"),
    ("subscribers", "q"),
    ("forwarding", "q"), ("owner", "q"), ("fabric_fed", "?"),
    ("feed_sid", "q"), ("feed_rid", "q"), ("finished", "?"), ("held", "?"),
    ("paused", "?"), ("active", "?"), ("peak", "q"), ("fetches", "q"),
    ("fetch_cache_bytes", "q"), ("fetch_upstream_bytes", "q"),
    ("largest_group", "q"), ("largest_object", "q"), ("cache_groups", "q"),
    ("cache_s", "d"), ("cache_bytes", "q"), ("gone", "?")))
SUBSCRIPTIONS = Table("subscriptions", (
    ("track", "q"), ("sid", "q"), ("n", "q"), ("request_id", "q"),
    ("forward", "?"), ("priority", "q"), ("group_order", "q"),
    ("lane", "?"), ("bytes", "q"), ("replay_bytes", "q"), ("tx_bytes", "q"),
    ("objects", "q"), ("shed", "q"), ("sheds", "q"), ("expired", "q"),
    ("stalls", "q"), ("stalled_s", "d"), ("shed_bytes", "q"),
    ("queued", "q"), ("sent_objects", "q"), ("sent_bytes", "q"),
    ("objects_sent", "q"), ("bytes_sent", "q"), ("largest_group", "q"),
    ("largest_object", "q"), ("dropped_payload", "q"),
    ("expired_payload", "q"), ("stall_time_s", "d"), ("streams_opened", "q"),
    ("streams_reset", "q"), ("publisher_priority", "q"),
    ("datagrams", "?"), ("subgroups", "?")))
FEEDS = Table("feeds", (
    ("track", "q"), ("session", "q"), ("addr", "s"), ("serving", "?"),
    ("won", "q"), ("copies", "q"), ("lag_ms", "d")))
LINKS = Table("links", (
    ("kind", "s"), ("ref", "q"), ("n", "q"), ("state", "s"), ("rtt_ms", "d"),
    ("bytes_sent", "q"), ("bytes_received", "q")))
NAMESPACES = Table("namespaces", (("namespace", "S"), ("format", "s")))
HOLDERS = Table("holders", (("namespace", "q"), ("sid", "q")))


class Runner(Protocol):
    """Where the records go: relay_observer.ProcessRunner or
    relay_sinks.InlineRunner. poll() is called every FLUSH_S on the loop.
    Their counters, where they have them, are the relay table's records_*
    columns."""

    def start(self, header: bytes) -> None: ...

    def put(self, data: bytes, records: int) -> None: ...

    def poll(self) -> None: ...

    def close(self, timeout: float = ...) -> None: ...


class _Puts:
    """LogHandler's exporter: its records go to the recorder."""

    __slots__ = ("put",)

    def __init__(self, put: Callable[[Record], None]) -> None:
        self.put = put


class Recorder:
    """The relay's records, to `runner`. Addresses go in as
    `client_address` asks ("full", "prefix" or "none"), SESSION_UIDs only
    with `session_uid`. Nothing is handed on before open()."""

    def __init__(self, runner: Runner, *, client_address: str = "prefix",
                 session_uid: bool = False) -> None:
        self.runner = runner
        self.client_address = client_address
        self.session_uid = session_uid
        self.writer = Writer()
        # Events and log lines (otlp.Record), clients' reports (tuples).
        self.pending: List[Any] = []
        self.opened = False
        self.closed = False
        self.batches = self.records = 0
        self.dropped = self.failed = 0
        # Loop time the last metrics batch took to pack, in seconds.
        self.pack_s = 0.0
        self._metrics_buf = bytearray(1 << 16)
        self._shown: Dict[str, Optional[str]] = {}
        self._fields: Dict[tuple, List[str]] = {}

    # -- on the event loop, or any thread

    def open(self, boot_id: str, started: float,
             attributes: Dict[str, Any]) -> None:
        """Start the stream: the relay's boot id (16 hex digits), start
        time and resource attributes."""
        if self.opened:
            return
        self.runner.start(Writer.header(bytes.fromhex(boot_id), started,
                                        attributes))
        self.opened = True

    def put(self, record: Record) -> None:
        """An event, or a log line: one with no `event`."""
        p = self.pending
        p.append(record)
        if len(p) > MAX_PENDING:
            self._overflow()

    def client_report(self, body: bytes, session_id: int,
                      session_uid: Optional[int]) -> None:
        """A client's report as received; relay_client_reports.ReportSink."""
        p = self.pending
        p.append((time.time_ns(), body, session_id,
                  session_uid if self.session_uid else None))
        if len(p) > MAX_PENDING:
            self._overflow()

    def log_handler(self, level: int,
                    then: Optional[logging.Handler] = None) -> LogHandler:
        """A handler for log lines from `level` up, as --otlp's: those of
        a request being handled carry it. `then` gets every record
        first."""
        return LogHandler(_Puts(self.put), level, then,  # type: ignore[arg-type]
                          current_request)

    def _overflow(self) -> None:
        n = len(self.pending) - MAX_PENDING
        if n <= 0:
            return
        del self.pending[:n]
        first = not self.dropped
        self.dropped += n
        if first:
            logger.warning(f"RELAY records: {n} records dropped, over "
                           f"{MAX_PENDING} waiting")

    def _failure(self, what: str) -> None:
        self.failed += 1
        logger.log(logging.WARNING if self.failed == 1 else logging.DEBUG,
                   f"RELAY records: {what} failed", exc_info=True)

    def _hand_on(self, batch: Batch) -> None:
        data, n = batch.finish()
        self.batches += 1
        self.records += n
        self.runner.put(data, n)

    # -- events, log lines and clients' reports

    def flush(self, limit: Optional[int] = None) -> int:
        """Pack up to `limit` of the items waiting, all by default, into
        one batch and hand it on; returns the items taken."""
        pending = self.pending
        if not self.opened or not pending:
            return 0
        if limit is None or limit >= len(pending):
            items = pending[:]
        else:
            items = pending[:limit]
        del pending[:len(items)]
        b = self.writer.batch(time.time_ns())
        for it in items:
            try:
                if it.__class__ is Record:
                    b.event(it.time_ns, it.severity, it.event, it.body,
                            it.trace_id, it.span_id, it.common,
                            it.attributes,
                            LOG if it.event is None else EVENT)
                else:
                    b.client_report(*it)
            except Exception:
                self._failure("an event")
        if len(b):
            self._hand_on(b)
        return len(items)

    async def run(self) -> None:
        """Every FLUSH_S, poll the runner and pack what is waiting,
        FLUSH_ITEMS a turn."""
        while True:
            await asyncio.sleep(FLUSH_S)
            try:
                poll = getattr(self.runner, "poll", None)
                if poll is not None and self.opened and not self.closed:
                    poll()
                while self.flush(FLUSH_ITEMS):
                    await asyncio.sleep(0)
            except Exception:
                self._failure("a batch")

    def close(self, timeout: float = 2.0) -> None:
        """Hand on what is waiting and close the runner."""
        if self.closed:
            return
        self.closed = True
        try:
            self.flush()
        except Exception:
            self._failure("a batch")
        if self.opened:
            self.runner.close(timeout)

    def counters(self) -> Tuple[Optional[int], ...]:
        """Records and batches the runner was given whole, records and
        batches dropped (those waiting past MAX_PENDING with the runner's),
        and helper restarts; None where the runner keeps no count."""
        r = self.runner
        dropped = getattr(r, "dropped_records", None)
        return (getattr(r, "records", None),
                self.dropped + (dropped or 0),
                getattr(r, "batches", None),
                getattr(r, "dropped_batches", None),
                getattr(r, "restarts", None))

    # -- metrics

    async def metrics(self, sample: Any, extra: Tuple = (None, None, 0)
                      ) -> None:
        """The metrics of `sample` (relay_sampler.Sample), its relay row
        ending with `extra` (resident memory, CPU capacity and analytics
        level), then counters()."""
        if not self.opened or self.closed:
            return
        clock = time.monotonic
        b = self.writer.batch(int(sample.wall * 1e9), self._metrics_buf)
        busy, mark = 0.0, clock()
        until = mark + SLICE_S
        try:
            for _ in self.pack(b, sample, extra):
                now = clock()
                if now >= until:
                    busy += now - mark
                    await asyncio.sleep(0)
                    mark = clock()
                    until = mark + SLICE_S
        except Exception:
            self._failure("a metrics batch")
            return
        self.pack_s = busy + clock() - mark
        self._hand_on(b)

    def metrics_now(self, sample: Any, extra: Tuple = (None, None, 0)
                    ) -> Tuple[bytes, int]:
        """The batch of `sample`'s metrics, packed at once and not handed
        on."""
        b = self.writer.batch(int(sample.wall * 1e9))
        for _ in self.pack(b, sample, extra):
            pass
        return b.finish()

    def _addr(self, addr: Optional[str]) -> Optional[str]:
        if addr is None or self.client_address == "full":
            return addr
        shown = self._shown.get(addr, False)
        if shown is False:
            if len(self._shown) >= CACHE_ENTRIES:
                self._shown.clear()
            shown = self._shown[addr] = (
                None if self.client_address == "none"
                else truncate_address(addr))
        return shown

    def _ns(self, ns: tuple) -> List[str]:
        fields = self._fields.get(ns)
        if fields is None:
            if len(self._fields) >= CACHE_ENTRIES:
                self._fields.clear()
            fields = self._fields[ns] = [
                f.decode("utf-8", "backslashreplace") for f in ns]
        return fields

    def pack(self, b: Batch, sample: Any, extra: Tuple) -> Iterator[None]:
        """Pack `sample` as one metrics record of `b`, yielding where the
        loop may run."""
        s = b.strings
        text = s.id
        m = b.metrics(int(sample.wall * 1e9), sample.seq, sample.t)
        NI, NAN = NULL_INT, math.nan
        r = m.table(RELAY)
        r.add((*sample.relay, *sample.health[1:], *extra, *self.counters()))
        r.end()

        rows = m.table(SESSIONS)
        uids = self.session_uid
        addr = self._addr
        chunk: List[tuple] = []
        add = chunk.append
        ended = sample.ended
        live: Any = sample.sessions.values()
        if ended:
            # A session's final row replaces its live one.
            live = [r for r in live if r.sid not in ended]
        for rec in itertools.chain(live, ended.values()):
            (sid, n, report_n, listed, since, transport, draft, a, uid,
             relay_peer, namespaces, subscribing, drops, fast, big,
             paused, end, code, reason) = rec[:19]
            path = list(rec[19:])
            for i in _PATH_MS_AT:
                v = path[i]
                path[i] = NAN if v is None else v / 1000
            if None in path:
                path = [NI if v is None else v for v in path]
            add((sid, NI if n is None else n,
                 NI if report_n is None else report_n, listed,
                 NAN if since is None else since, text(transport),
                 NI if draft is None else draft, text(addr(a)),
                 text(f"{uid:016x}") if uids and uid is not None
                 else NULL_ID,
                 relay_peer, namespaces, subscribing, drops,
                 NI if fast is None else fast, NI if big is None else big,
                 NI if paused is None else paused, end,
                 NI if code is None else code,
                 NULL_ID if reason is None else text(reason), *path))
            if len(chunk) == ROWS_PER_LOOK:
                rows.extend(chunk)
                chunk.clear()
                yield
        rows.extend(chunk)
        rows.end()
        yield

        tracks = [*sample.tracks.values(), *sample.gone.values()]
        live = len(sample.tracks)
        rows = m.table(TRACKS)
        for i, t in enumerate(tracks):
            largest = t.largest
            rows.add((
                t.ident, s.list_id(t.key[0], t.names[2]), text(t.names[3]),
                t.created, t.bytes_in, t.bytes_out, t.objects_in,
                t.objects_out, t.groups_in, t.drops, t.shed_bytes, t.lost,
                t.dropped_done, t.expired_done, t.dropped_payload_done,
                t.expired_payload_done, t.relay_bytes_out, t.groups_seen,
                t.groups_done, t.resets_in, t.duplicates, t.repairs,
                t.streamed, t.datagrams, t.cache_payload, t.stalled,
                t.subscribers,
                t.forwarding, NI if t.owner is None else t.owner,
                t.fabric_fed, NI if t.feed_sid is None else t.feed_sid,
                NI if t.feed_rid is None else t.feed_rid, t.finished,
                t.held, t.paused, t.active, t.peak, t.fetches,
                t.fetch_cache_bytes, t.fetch_upstream_bytes,
                NI if largest is None else largest[0],
                NI if largest is None else largest[1], t.cache_groups,
                t.cache_s, t.cache_bytes, i >= live))
        rows.end()
        yield

        subs = sample.subs
        rows = m.table(SUBSCRIPTIONS)
        chunk.clear()
        add = chunk.append
        for ti in range(live):
            t = tracks[ti]
            for j in range(t.first, t.first + t.subscribers):
                (_, sid, n, rid, forward, prio, order, lane, nbytes, replay,
                 tx, objects, shed, sheds, expired, stalls, stalled_s,
                 shed_bytes, queued, sent_objects, sent_bytes, objects_sent,
                 bytes_sent, largest, dropped_payload, expired_payload,
                 stall_time, opened, streams_reset, pub_prio, dgrams,
                 several, _) = subs[j]
                add((ti, sid, NI if n is None else n, rid, forward, prio,
                     NI if order is None else order, lane, nbytes, replay,
                     tx, objects, shed, sheds, expired, stalls, stalled_s,
                     shed_bytes, NI if queued is None else queued,
                     sent_objects, sent_bytes, objects_sent, bytes_sent,
                     NI if largest is None else largest[0],
                     NI if largest is None else largest[1],
                     dropped_payload, expired_payload, stall_time,
                     opened, streams_reset,
                     NI if pub_prio is None else pub_prio, dgrams, several))
                if len(chunk) == ROWS_PER_LOOK:
                    rows.extend(chunk)
                    chunk.clear()
                    yield
        rows.extend(chunk)
        rows.end()
        yield

        rows = m.table(FEEDS)
        for ti, t in enumerate(tracks):
            for session, a, serving, won, copies, lag_ms in t.feeds:
                rows.add((ti, session, text(addr(a)), serving, won, copies,
                          lag_ms))
        rows.end()

        rows = m.table(LINKS)
        for ln in sample.links:
            ref = ln.ref if isinstance(ln.ref, int) else None
            rows.add((text(ln.kind), ref, ln.n, text(ln.state),
                      NAN if ln.rtt is None else ln.rtt * 1000,
                      ln.bytes_sent, ln.bytes_received))
        rows.end()

        rows = m.table(NAMESPACES)
        spaces = sample.spaces
        for space in spaces:
            rows.add((s.list_id(space.ns, self._ns(space.ns)),
                      text(space.format)))
        rows.end()
        holders = m.table(HOLDERS)
        for k, space in enumerate(spaces):
            for sid in space.holders:
                holders.add((k, sid))
        holders.end()
        m.end()
