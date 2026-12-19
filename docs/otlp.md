# OpenTelemetry export from aiomoqt-relay

With `--otlp [URL]` (`otlp = "URL"` in the `--config` file; off by default),
aiomoqt-relay sends its log, and an event for each session and request, to an
OpenTelemetry collector: OTLP log records as JSON over HTTP. It needs no
package beyond aiomoqt's own.

    aiomoqt-relay --dual --otlp http://127.0.0.1:4318

| Flag | Default | |
|---|---|---|
| `--otlp [URL]` | off | the collector's base URL; without URL, `OTEL_EXPORTER_OTLP_ENDPOINT`, else `http://localhost:4318` |
| `--otlp-log-level` | `info` | lowest level of the log lines sent; `off` sends events only |
| `--otlp-stats-interval SEC` | 5 | time between a subscription's stats records; 0 sends none |
| `--otlp-client-address` | `prefix` | `full`, `prefix` (the /24 or /48) or `none` |
| `--otlp-session-uid` | off | adds `session_uid` to every event |

Standard environment variables, each also as `OTEL_EXPORTER_OTLP_LOGS_*`:

| Variable | |
|---|---|
| `OTEL_EXPORTER_OTLP_ENDPOINT` | used when `--otlp` has no URL; it does not turn the export on |
| `OTEL_EXPORTER_OTLP_HEADERS` | `name=value,...`, for a collector that wants a key |
| `OTEL_EXPORTER_OTLP_TIMEOUT` | milliseconds for each step of a POST, default 10000 |
| `OTEL_EXPORTER_OTLP_COMPRESSION` | `gzip` (default here) or `none` |
| `OTEL_EXPORTER_OTLP_CERTIFICATE` | CA file for an `https` collector |
| `OTEL_EXPORTER_OTLP_CLIENT_CERTIFICATE`, `OTEL_EXPORTER_OTLP_CLIENT_KEY` | certificate and key files (PEM, the key unencrypted) presented to an `https` collector, for mutual TLS; both or neither, read at each new connection |
| `OTEL_EXPORTER_OTLP_PROTOCOL` | `grpc` is refused |
| `OTEL_SERVICE_NAME`, `OTEL_RESOURCE_ATTRIBUTES` | set or add resource attributes, such as `host.name=edge-1,region=us-east-1` |

## Personal data and secrets

- **Client addresses** are in full only with `--otlp-client-address full`:
  in `peer`, and in log lines as relay.log has them. With `prefix`, events
  have only `peer_trunc` and log lines the same /24 or /48 in place of the
  address, with or without brackets and port. With `none` neither has any.
- **`session_uid`** is on events only with `--otlp-session-uid`, never in log
  lines. Whoever reads it can send reports in the session's name: turn it on
  for a private collector only.
- Tokens, authorization values and the query of any URL or path are in no
  record. Log lines and peers' texts are searched for them before they are
  sent.

## Long log lines

A log record holds at most 2,048 bytes of its line, in UTF-8, and of its
exception's message and stack trace. Scrubbing and encoding a line on the
export thread takes the interpreter from the event loop, and a peer can make
the relay log many long lines: a SUBSCRIBE with a namespace near the 4 KB
limit is logged with the namespace in full. A line is cut back to the last
space, so that no part of a token or address that crosses the limit is
sent, and ends in ` [cut]`; `log.body.original_length` gives its length in
characters. The relay's other log handlers, relay.log and stderr, keep every
line whole.

## When the collector is in trouble

Records wait in memory, at most 16,384 or about 32 MiB, and a thread sends
them in batches of up to 256, a second after the first. Forwarding never waits
for either. A batch is sent again after a connection error, a timeout, 429, 502,
503 or 504, for up to 5 minutes, waiting 1 s at first and 30 s at most; any
other error drops it. When the queue is full the oldest records go. What was
lost is counted in the next `LOG_DROPPED` record and in a WARNING in the
relay's log, at most one a minute. A batch whose answer was lost can arrive
twice. On exit the relay sends what it holds for up to 2 s.

Nothing is kept on disk, and a crash or a stall ended by `--watchdog` sends
nothing more: `--log-dir` has the log, and the dump in `crash.log`.

## Records

Resource: `service.name` (`aiomoqt-relay`), `service.version`, `host.name`,
`service.instance.id` (host name and port), `relay.boot_id` (random at each
start), `relay.started` (ms, as `relay.started` in `status.json`) and
`relay.schema` (`aiomoqt.v2`).

**Log lines**, scope `aiomoqt.relay.log`: the message as body, `logger.name`,
and for an exception `exception.type`, `exception.message` and
`exception.stacktrace`. A line written while a peer's request is handled also
has its `session`, `req`, `namespace`, `track` and trace ID.

**Events**, scope `aiomoqt.relay.events`: no body. The event name is the
record's `eventName` and the attribute `event.name`.

| Class | Events |
|---|---|
| `session` | `SETUP`, `GOAWAY`, `SESSION_END` |
| `request`, once answered | `SUBSCRIBE`, `PUBLISH`, `PUBLISH_NAMESPACE`, `SUBSCRIBE_NAMESPACE`, `SUBSCRIBE_TRACKS`, `TRACK_STATUS`, `REQUEST_UPDATE`; `FETCH` once its objects are through |
| `request`, at its end | `UNSUBSCRIBE`, `PUBLISH_DONE`, `PUBLISH_NAMESPACE_DONE`, `PUBLISH_NAMESPACE_CANCEL`, `UNSUBSCRIBE_NAMESPACE`, `SUBSCRIBE_NAMESPACE_DONE`, `UNSUBSCRIBE_TRACKS`, `SUBSCRIBE_TRACKS_DONE` |
| `periodic` | `SUB_STATS`, for each subscription whose objects the relay sends (a peer's SUBSCRIBE, the relay's PUBLISH), at wall-clock multiples of the interval |
| `periodic` | `PUB_STATS`, the same for each whose objects it receives (the relay's SUBSCRIBE, a peer's PUBLISH) |
| `internal` | `LOG_DROPPED` |

An end event is named for the side that ended the request, the subscriber's or
the publisher's; a stats record for the direction of its objects, whatever its
`dir`. Severity is `INFO` for status `ok` or none, `WARN` for `rejected` and
`LOG_DROPPED`, `ERROR` for `error` and `aborted`. The watchdog's sessions have
no events.

Every record of a request has one span ID. A request that the relay sends
while it handles a peer's, or from a task that works for it (the SUBSCRIBE to
the publisher, a fill's FETCH, the PUBLISH that offers a track), is in the
same trace and names it in `parent_session` and `parent_req`. A pause, a
failover or the end of a session has none.

| Attribute | On | Meaning |
|---|---|---|
| `event.name`, `class`, `seq` | all | `seq` numbers the events sent |
| `session` | all | the session's `id` in `status.json` |
| `opened`, `peer_class` | all | `accepted`, `participant`; `connected`, `relay-peer` for an `--upstream` session |
| `peer`, `peer_trunc`, `local` | all | addresses; see above |
| `version`, `transport` | all | MoQT draft; `quic` or `webtransport` |
| `authority`, `path`, `upstream` | all | without query; `authority` on raw QUIC only |
| `session_uid` | all | see above |
| `moqt_impl` | session | the peer's MOQT_IMPLEMENTATION |
| `status` | `SETUP`, `SESSION_END`, answered requests | `ok`, `error`, `rejected` (a SETUP the relay refused) or `aborted` (never answered) |
| `latency_ms` | `SETUP`, answered requests | from the connection or the request to the answer |
| `error_code`, `error_class`, `reason` | session, request | code as drafts from 18 number it, its name or the cause (`idle_timeout`), the peer's or relay's text |
| `duration_ms`, `requests` | `SESSION_END` | |
| `goaway_uri` | `GOAWAY` | without query |
| `dir` | session, request, periodic | who asked, or closed: `rx` the peer, `tx` the relay |
| `req`, `alias` | request, periodic | Request ID and Track Alias |
| `namespace`, `track`, `ftn` | request, periodic | fields joined by `-`, `--` before the track; bytes other than letters, digits and `_` as `.hh` |
| `ns_prefix` | namespace requests | |
| `priority`, `group_order`, `forward`, `largest` | request | as requested; `oldest` or `newest` |
| `fetch_type`, `start`, `end`, `fetch_ms` | `FETCH` | `end` is the last Object plus one, Object 0 the whole group |
| `end_reason` | ends, `FETCH` | `unsubscribed`, `cancelled`, `done`, `fin`, `reset`, `request_error`, `session_closed`, `shutdown`, or the PUBLISH_DONE status |
| `age_ms` | ends, periodic | since the answer |
| `namespace_msgs`, `namespace_done_msgs` | end of a namespace request | NAMESPACE and NAMESPACE_DONE sent |
| `objects`, `bytes`, `groups` | `FETCH`, publisher's ends and `PUB_STATS` | payload received; with `--trace-subscribers`, `objects` and `bytes` sent on subscriber's ends and `SUB_STATS` too |
| `subgroups`, `open_subgroups`, `bytes_queued`, `bytes_written` | subscriber's ends and `SUB_STATS` | streams opened and open; stream bytes given to the transport, and those it has taken from its buffer |
| `lane_bytes`, `lane_objects`, `lane_stalls`, `lane_expired`, `shed_objects` | the same | the send lane, as in `sessions.json` |
| `interval_start`, `interval_ms`, `d_*` | periodic | the interval, and the growth of each counter in it |
| `srtt_us`, `min_rtt_us`, `cwnd`, `inflight`, `pkts_sent`, `pkts_lost` | periodic, `SESSION_END` | the session's transport; at a close by the peer, as last read |
| `dropped` | `LOG_DROPPED` | records lost since the last one |

- Counters of received data are the track's, on the request that feeds it: with
  several publishers the others' have none.
- A peer's text is cut at 256 characters, a namespace or track name at 1,024.
- Objects with a status, such as End of Group, count as objects, except in
  `FETCH`.
- `pkts_sent` counts packet numbers used, some of them skipped.
- moq-fabric sessions have no events.
