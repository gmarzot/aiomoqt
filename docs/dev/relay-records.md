# aiomoqt-relay telemetry records

The relay's telemetry as one binary stream: the contract between the relay
and any reader. `aiomoqt/relay_records.py` writes and reads it and imports
nothing of the relay; `aiomoqt/relay_sinks.py` holds the sinks.
`--records-file PATH` writes it, decoded, as JSON lines, from a helper
process (below).

## Stream

All integers are little-endian. A stream is a header, then records.

| Header field | Type | |
|---|---|---|
| magic | 4 bytes | `AMRR` |
| version | u16 | 1; a reader refuses any other |
| flags | u16 | 0 |
| length | u32 | bytes of the header that follow, at most 65,536 |
| boot id | 8 bytes | the relay's `relay.boot_id` |
| started | f64 | the relay's start, Unix seconds |
| attributes | u16 count, then pairs | the relay's OTLP resource attributes |

A header attribute is a key (u16 length, UTF-8) and a value: a tag byte
(below), then i64, f64, or u32 length and UTF-8 for text and big integers.

| Record field | Type | |
|---|---|---|
| length | u32 | bytes after this field: 18 to 2^28 - 4 |
| type | u8 | below |
| flags | u8 | 0 |
| seq | u64 | 1 for the stream's first record, one more for each |
| time | u64 | wall clock, Unix nanoseconds |
| body | length - 18 bytes | by type |

| Type | Name | Body |
|---|---|---|
| 1 | strings | the string table for the records after it |
| 2 | event | a session or request event |
| 3 | metrics | one sample's tables |
| 4 | client-report | a client's report as received |
| 5 | log | a log line |

A writer opens each batch with a strings record. A batch reaches a reader
whole or not at all.

## Strings

Body: u32 count, then each entry: a u32 header, then its data. With the top
bit clear the header is the length of UTF-8 text; with it set, the low 31
bits count u32 indexes of earlier entries, the entry being that list of
texts. Records name entries by index; `0xFFFFFFFF` is null. Each text, and
each list, is in a batch once. Text the writer cannot encode as UTF-8 is
written with backslash escapes.

## event and log

| Field | Type | |
|---|---|---|
| severity | u8 | OTLP severity number |
| severity text | string | OTLP severity text |
| name | string | the event name (`SETUP`, `SUBSCRIBE`, ...); null for a log line |
| body | string | the log line; null for an event |
| trace id | u8 length + bytes | 0 or 16 bytes |
| span id | u8 length + bytes | 0 or 8 bytes |
| counts | u16, u16 | shared attributes, then the record's own |
| attributes | pairs | shared ones first |

An attribute is a u32 key (string), a tag byte and its value. Tags: 0 null,
1 false, 2 true, 3 i64, 4 f64, 5 string, 6 integer outside i64 (a string of
its decimal digits). A writer leaves out null values.

An event carries what `--otlp` sends for it (docs/otlp.md): the shared
attributes are the session's (`session`, `transport`, `peer_trunc`, ...),
the others the event's. The exporter's own `event.name` and `seq` are not
in it. A log line carries `logger.name`, `exception.*` when it has one,
and the request being handled as shared attributes. Log text is not
scrubbed; event text is, as for `--otlp`.

## client-report

| Field | Type | |
|---|---|---|
| session | i64 | the relay's session number; INT64_MIN when none |
| flags | u8 | 1: a SESSION_UID follows |
| SESSION_UID | u64 | 0 without flag 1 |
| report | rest of the record | the object's payload as received |

The SESSION_UID is there only with `--otlp-session-uid`.

## metrics

Body: u64 sample number, f64 sample monotonic time, u16 table count, then
each table: u32 name (string), u16 column count, each column a u32 name
(string) and a type byte, u32 row count, and the rows, each the columns'
values at fixed width.

| Type | Width | Value | Null |
|---|---|---|---|
| `?` | 1 | 0 or 1 | 255 |
| `q` | 8 | i64 | INT64_MIN |
| `Q` | 8 | u64 | 2^64 - 1 |
| `d` | 8 | f64 | NaN |
| `s` | 4 | string | `0xFFFFFFFF` |
| `S` | 4 | list of texts | `0xFFFFFFFF` |

A reader finds columns by name: a later writer may add columns and tables
without a new version. The relay's tables, from its sample of each tick:

| Table | Rows | Notes |
|---|---|---|
| `relay` | one | the sample's relay and health records (`relay_sampler.RelayRec`, `HealthRec`), then `resident_memory`, `cpu_capacity`, `analytics_level`, and the records' own counters (below) |
| `sessions` | each session the sample met, then a final row for each listed session closed since the previous sample | `SessionRec`; `sid` keys it in this batch, `n` is the dashboard's number, `report_n` the events' `session`; `addr` as `--otlp-client-address` asks; `uid` only with `--otlp-session-uid`; `reports_too_fast`, `reports_too_big`, `reports_paused`: the client's reports dropped so far by `--collect-session-analytics`, null without a collection; `ended` true on a final row, read at the session's first close, with its `SESSION_END`'s `error_code` and `reason`, which are null on other rows; path figures from picoquic, its RTTs as `rtt_ms`, `rtt_min_ms` and `rtt_max_ms` in ms; on a final row whose connection closed first (the peer's close, an idle timeout), those of the previous sample, as its `time_us` shows |
| `tracks` | each track, then each gone from the table that still lives (`gone`) | `TrackRec`; `namespace` as fields; `owner` and `feed_sid` are `sid`s |
| `subscriptions` | each downstream | `DownRec`, its `stall_time` as `stall_time_s`; `track` is the row of its track |
| `feeds` | each feed of a track with several | `track`, `session` (dashboard number), `addr`, `serving`, `won`, `copies`, `lag_ms` |
| `links` | each `--upstream` and moq-fabric session | `kind`, `ref`, `n`, `state`, `rtt_ms`, `bytes_sent`, `bytes_received` (object payload; null for a moq-fabric session) |
| `namespaces` | each namespace on the dashboard | `namespace`, `format` |
| `holders` | each live announcer of a namespace | `namespace` (row), `sid` |

## Reading

`Reader.feed()` takes any pieces of a stream and returns the records it
completes, as `Record(kind, seq, time_ns, body)` with plain values: dicts,
lists, text, numbers, None, and the report as bytes. The header reads as a
`stream` record with seq 0. A metrics table reads as
`{"columns": [...], "rows": [[...], ...]}`; `rows()` gives dicts.

- A wrong magic or version, a header or record length out of range, raise
  `RecordError`: nothing after them can be found. So does `close()` with a
  record left unfinished.
- A record of an unknown type is skipped by its length (`skipped`).
- A record whose body does not decode is skipped too (`bad`, `error`).
- A sequence that jumps reads as a `gap` record, `{"after", "missing"}`
  (`gaps`, `missing`). The string table is forgotten until the next strings
  record, so a batch whose strings were lost is not read with another's.
  One that goes back is counted (`reordered`).

## Sinks

A sink (`relay_sinks.Sink`) takes records as read in batches; `flush()` and
`close()` are optional. `InlineRunner` feeds sinks from a thread: `put()`
only queues, the oldest batches dropped past 64 MB or 4,096 batches and
counted on the runner and each sink (`dropped`). A sink that raises fails
alone: its records are counted (`failed`), its first failure is logged as a
warning, and the other sinks go on.

`FileSink` writes a JSON line per record: `type`, `seq`, `time_ns`, then
the body's members; a client's report is `body`, or `body_base64` when it
is not UTF-8, and infinite floats are null. It appends, rotates past 64 MB
to `PATH.1` ... `PATH.3`, starts each file with the header line, and makes
the file mode 0640.

## In the relay

Nothing is packed per object. Events, log lines (from `--otlp-log-level`)
and clients' reports (`--collect-session-analytics`) are appended as they
happen and packed every 100 ms, 512 a batch; the metrics are packed after
each sample's tick, letting the loop in every 0.5 ms as the tick does. The
status files and `--otlp` are as they were.

## The helper process

With `--records-runner process`, the default, the relay starts
`python -m aiomoqt.tools.relay_observer` at nice 19 and the sinks run
there; `inline` runs them in a thread of the relay (`InlineRunner`), for
tests and small setups. `--otlp` keeps its own thread either way.

The stream goes to the helper over a socket pair (AF_UNIX, SOCK_STREAM),
the helper's end passed as a file descriptor: there is no path. The
relay's end is non-blocking, with a 4 MiB send buffer asked for; the
kernel may give less (Linux caps it at twice `net.core.wmem_max`). Each
batch is sent as it is packed. What the socket does not take waits, whole
batches in order, and goes when the socket has room or at the next flush;
a batch that would take what waits past 16 MiB is dropped and counted. A
batch is never cut, so the stream stays framed, and the loop never waits
on the helper.

The helper reads until the relay closes its end, flushing its sinks every
second, then flushes and closes them and exits 0; a stream it cannot read
on makes it exit 2. It ignores SIGINT and SIGTERM, so it records the drain
that a Ctrl-C or a SIGTERM to the process group starts.

The relay notices an exit on its 100 ms flush timer and starts another
helper 1, 2, 4 ... 30 s later (1 s again after one that ran 30 s); records
made meanwhile, and those waiting when it died, are dropped and counted.
Each helper gets a stream of its own, header first, and reads on from the
last record the relay sent whole, so those dropped in between read as one
`gap`. Records a killed helper had read but not written are lost
uncounted, before the gap. Each start, exit and restart is one INFO line.
At exit the relay sends what waits for up to 2 s, dropping what does not
go, closes its end, waits the rest of the 2 s for the helper to exit, and
kills it then.

The `relay` table counts the hop: `records_sent` and
`records_batches_sent` (sent whole to the helper, or queued for the
thread), `records_dropped` (with those dropped waiting to be packed) and
`records_batches_dropped`, and `records_helper_restarts` (null with
`inline`). A sample's row counts up to the batch before its own.
