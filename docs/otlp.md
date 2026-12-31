# OpenTelemetry export from aiomoqt-relay

With `--otlp [URL]` (`otlp = "URL"` in the `--config` file; off by default),
aiomoqt-relay sends its log, an event for each session and request, and a
Metric Report of itself and its sessions every few seconds, to an
OpenTelemetry collector: OTLP log records as JSON over HTTP. It needs no
package beyond aiomoqt's own.

    aiomoqt-relay --dual --otlp http://127.0.0.1:4318

| Flag | Default | |
|---|---|---|
| `--otlp [URL]` | off | the collector's base URL; without URL, `OTEL_EXPORTER_OTLP_ENDPOINT`, else `http://localhost:4318` |
| `--otlp-log-level` | `info` | lowest level of the log lines sent; `off` sends events only |
| `--otlp-stats-interval SECONDS` | 5 | time between Metric Reports; 0 sends none |
| `--otlp-client-address` | `prefix` | `full`, `prefix` (the /24 or /48) or `none` |
| `--otlp-session-uid` | off | adds `session_uid` to every event, and `sessionUid` to the reports' `session` sets |
| `--collect-session-analytics [publish\|subscribe\|publish-then-subscribe]` | off | experimental, d18+: sends each client's own session reports too, which the client PUBLISHes on the relay's request (`publish`, given alone or `true` in `--config`; needs `--session-analytics`), the relay SUBSCRIBEs to (`subscribe`), or either: the relay SUBSCRIBEs when no PUBLISH has come two report intervals after its request (`publish-then-subscribe`); see [Clients' reports](#clients-reports) |
| `--collect-session-analytics-sets LIST` | every client set | the metric sets the relay's request asks each client for, comma-separated |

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
| `OTEL_SERVICE_NAME`, `OTEL_RESOURCE_ATTRIBUTES` | set or add resource attributes, such as `host.name=edge-1,cloud.region=us-east-1` |

## Personal data and secrets

- **Client addresses** are in full only with `--otlp-client-address full`:
  in `peer`, and in log lines as relay.log has them. With `prefix`, events
  have only `peer_trunc` and log lines the same /24 or /48 in place of the
  address, with or without brackets and port. With `none` neither has any.
  Metric Reports carry no address, whatever the setting.
- **`session_uid`** is on events, and in the reports' `session` sets, only
  with `--otlp-session-uid`, never in log lines. Whoever reads it can send
  reports in the session's name: turn it on for a private collector only.
- **Clients' reports** (`--collect-session-analytics`) are sent as the
  client wrote them, never scrubbed: whatever it puts in them, such as its
  `sessionUid`, is in the record.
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
line whole. Metric Reports are never cut.

## When the collector is in trouble

Records wait in memory, at most 16,384 or about 32 MiB, and a thread sends them
in batches of up to 256 or about 1 MiB, a second after the first. Forwarding
never waits for either. A batch is sent again after a connection error, a
timeout, 429, 502, 503 or 504, for up to 5 minutes, waiting 1 s at first and 30
s at most; any other error drops it. When the queue is full the oldest records
go. What was lost is counted in the next `LOG_DROPPED` record and in a WARNING
in the relay's log, at most one a minute. A batch whose answer was lost can
arrive twice. On exit the relay sends what it holds for up to 2 s.

Nothing is kept on disk, and a crash or a stall ended by `--watchdog` sends
nothing more: `--log-dir` has the log, and the dump in `crash.log`.

## Records

Resource: `service.name` (`aiomoqt-relay`), `service.version`, `host.name`,
`service.instance.id` (host name and port), `relay.boot_id` (random at each
start), `relay.started` (ms, as `relay.started` in `status.json`) and
`relay.schema` (`aiomoqt.v3`), the version of the events' names and
attributes.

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
| `internal` | `LOG_DROPPED` |

An end event is named for the side that ended the request, the subscriber's or
the publisher's. Severity is `INFO` for status `ok` or none, `WARN` for `rejected` and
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
| `dir` | session, request | who asked, or closed: `rx` the peer, `tx` the relay |
| `req`, `alias` | request | Request ID and Track Alias |
| `namespace`, `track`, `ftn` | request | fields joined by `-`, `--` before the track; bytes other than letters, digits and `_` as `.hh` |
| `ns_prefix` | namespace requests | |
| `priority`, `group_order`, `forward`, `largest` | request | as requested; `oldest` or `newest` |
| `fetch_type`, `start`, `end`, `fetch_ms` | `FETCH` | `end` is the last Object plus one, Object 0 the whole group |
| `end_reason` | ends, `FETCH` | `unsubscribed`, `cancelled`, `done`, `fin`, `reset`, `request_error`, `session_closed`, `shutdown`, or the PUBLISH_DONE status |
| `age_ms` | ends | since the answer |
| `stream_count` | `PUBLISH_DONE` | the Stream Count it carries: subgroup streams the publisher opened |
| `namespace_msgs`, `namespace_done_msgs` | end of a namespace request | NAMESPACE and NAMESPACE_DONE sent |
| `objects`, `bytes`, `groups` | `FETCH`, publisher's ends | payload received; with `--trace-subscribers`, `objects` and `bytes` sent on subscriber's ends too |
| `subgroups`, `open_subgroups`, `bytes_queued`, `bytes_written` | subscriber's ends | streams opened and open; stream bytes given to the transport, and those it has taken from its buffer |
| `lane_bytes`, `lane_objects`, `lane_stalls`, `lane_expired`, `shed_objects` | the same | the send lane, as in `sessions.json` |
| `srtt_us`, `min_rtt_us`, `cwnd`, `inflight`, `pkts_sent`, `pkts_lost` | `SESSION_END` | the session's transport; at a close by the peer, as last read |
| `dropped` | `LOG_DROPPED` | records lost since the last one |

- Counters of received data are the track's, on the request that feeds it: with
  several publishers the others' have none.
- A peer's text is cut at 256 characters, a namespace or track name at 1,024.
- Objects with a status, such as End of Group, count as objects, except in
  `FETCH` and in a subscription's `objectsSent`; in reports too, where a
  subscription's `objectsDropped` and `queuedObjects` count them.
- `pkts_sent` counts packet numbers used, some of them skipped.
- moq-fabric sessions have no events.

## Metric Reports

Every `--otlp-stats-interval` seconds, at wall-clock multiples of it, the
relay sends a Metric Report as draft-marzot-moq-client-analytics and
draft-marzot-moq-relay-analytics define it, in scope `moq.analytics`. Each
record has the event name `moq.metric_report`, the report's JSON as body,
never cut or scrubbed, the report's `generatedAt` as time, the relay's
resource, and the attributes `reporter.id`, `report.relay` (true),
`report.version` (`draft-00`), `report.sequence`, `report.part` and
`report.parts`.

- The reporter id is `service.instance.id`, any character but letters,
  digits, `.`, `_` and `-` as `_`, then a dot and 8 random hex digits drawn
  at start, the first 8 of `relay.boot_id`: `edge-1.example.com.3f9a2b7c`.
  Its `displayName` is `service.instance.id` in NFC, without control or
  format characters, cut to 128 bytes.
- `sequence` starts at 0 and goes up by one with every record.
- A sample over 256 KiB of JSON is sent in parts, each a whole report with
  the same `generatedAt`: the relay-wide sets in the first, each session's
  sets together in one. A session whose sets alone take more has a part of
  its own.
- A session or subscription that ends is reported once more with its final
  values and `ended: true`, and then no more, a session with its `requests`
  sets; so is a track the relay no longer holds, a moq-fabric link that
  has gone, its `state` `down`, and the `transport` set of a path that a
  new path has replaced, with its last values. A session's last transport
  counters are those last read when its connection has none left.
- At shutdown the relay sends a last report in which every set is final,
  the `relay` set included, a session still open ending with `reason`
  `shutdown`. It is made while the sessions close and waited for at most
  0.25 s more; one not done by then is not sent. No report follows it.
- A set's `timestamp` is when its members were read, which can be up to a
  sample interval before the report's `generatedAt`: rates between two values
  of a set are taken over their timestamps.
- Members the relay does not measure are left out, never sent as 0. No set
  holds an address, and a close `reason` has its addresses removed.

| Set | Id | Members |
|---|---|---|
| `relay` | `relay:1` | `name` (`service.instance.id`), `region` (the resource's `cloud.region`, when set), `software`, `startedAt`, `sessions`, `subscriptions`, `subscribers`, `publishers`, `tracks`, `bytesReceived`, `bytesSent`, `queuedBytes` (toward MoQT and moq-fabric sessions), `objectsDropped`, `objectsExpired`, `bytesDropped`, `bytesExpired` (tracks gone included), `cacheHits` and `cacheMisses` (objects a FETCH or fill took from the cache, and from upstream; cached objects replayed to a joining subscriber are hits; status objects aside), `cachedBytes` (object payload in the caches), `totalCpuTime`, `cpuCapacity`, `residentMemory` |
| `relay-track` | `relay-track:NAMESPACE/NAME:T`, T the ms the track was made: one made again starts its counters over | `namespace`, `trackName`, `source`, `sourceId` (for a track moq-fabric feeds, the `relay-link` of the fabric session its newest stream came on), `subscribers`, `objectsReceived`, `bytesReceived`, `objectsSent`, `bytesSent`, `subscriberBytesSent` (to sessions other than relays'), `objectsDropped`, `objectsExpired`, `bytesDropped`, `bytesExpired` |
| `relay-link` | `relay-link:K` for the K-th `--upstream`, `relay-link:fabric:ID` per moq-fabric session | `state`, `smoothedRtt`, `bytesSent` (object payload sent on the link); an `--upstream`'s `sessionId` and `bytesReceived`, of the tracks it feeds, each sample's increase counted to the link feeding the track then; the final set of a moq-fabric session that has gone, `state` `down` |
| `session` | `session:N`, N the `session` of the events | `role`, `transportId`, `version`, `binding`, `state` (`draining` after a GOAWAY), `setupTime`, `startedAt`, `goawayCount`, `sessionUid` (see above), `peerReporterId` (the reporter id of the client's reports, once one is read; see [Clients' reports](#clients-reports)); ended, `errorCode` of a MoQT close and `reason` |
| `transport` | `transport:N`, `transport:N:P` from picoquic's P-th path on | as in the clients' reports: `bytesSent`, `bytesReceived`, `packetsSent`, `packetsReceived` (aiopquic 0.8.0rc7 on), `packetsLost`, RTTs, `congestionWindow`, `bytesInFlight`, `availableBitrate`, `maxDatagramSize` |
| `outbound-track` | `outbound-track:N:R`, R the Request ID of a subscription whose objects the relay sends | `namespace`, `trackName`, `sessionId`, `objectsSent`, `bytesSent`, `objectsDropped`, `subscriptions`, `streamsReset` (subgroup streams reset toward the subscriber), and once objects are sent `deliveryMode`: `subgroup`, or `datagram` when none went on a stream; for a track with no datagrams `groupsSent` (subgroup streams opened to the subscriber, given while each group of the track comes on one; a group continued after a pause counts again) and `priority` (the publisher priority its objects go out with, as they arrived), absent once the track has had two; with `--trace-subscribers` `largestLocation` |
| `inbound-track` | `inbound-track:N:R`, one whose objects it receives | `namespace`, `trackName`, `sessionId`; while the request feeds the track, the track's `objectsReceived`, `bytesReceived`, `groupsReceived` (distinct groups, told apart over the newest 64), `duplicateCount` (copies of objects already taken from another publisher), `streamsReset` (subgroup streams its publishers reset), `deliveryMode`, `largestLocation` (its Largest Location once objects arrive), and for a track with no datagrams `groupsCompleted` (groups whose Object 0 and end arrived: END_OF_GROUP, or the FIN of a stream whose header says it holds the end) |
| `requests` | `requests:N:KIND:DIRECTION`, one per request kind and direction the session has had | `kind`, `direction`, `sessionId`, `count`, `succeeded`, `failed`, `cancelled`, `active`, `responseTime`, `errorCodes`, as in `.session/analytics` (docs/session-analytics.md); ended, the counts at the close, requests unanswered then `active` |
| `subscription` | `subscription:N:R` | `namespace`, `trackName`, `sessionId`, `trackId`, `requestId`, `state`, `paused`, `priority`, `groupOrder`, `totalPauseTime`; where the relay sent the request, `responseTime` (its one response); where it receives, `repairRequestCount` (gap FETCHes after a failover, on the request feeding the track); where it sends, `firstObjectTime`, `objectsSent`, `bytesSent`, `objectsDropped`, `objectsExpired`, `bytesDropped`, `bytesExpired`, `queuedObjects`, `queuedBytes`, `deliveryStallCount`, `totalDeliveryStallTime` (each stall from the last progress to the lane check, every 2 s, that sees delivery resume, or to the lane's end), `deliveryStallThreshold`; ended, `errorCode` and `reason` of a PUBLISH_DONE or REQUEST_ERROR, a PUBLISH_DONE's code as the session's draft numbers it |

Not measured, so never sent: `relay-link`'s `peer`, and a moq-fabric
link's `bytesReceived` (the fabric is one source for all its sessions) and
`sessionId` (not a MoQT session); `requests` sets without a `sessionId`,
over all sessions; `outbound-track`'s `objectsSentByPriority` and
`objectsDroppedByPriority` (at one priority they repeat the totals; at
several the relay keeps no counts by priority), its `priority` for a
track with datagrams or at several publisher priorities, its `groupsSent`
for a track with datagrams or a group on several subgroup streams, and its `deliveryMode` when both
streams and datagrams reached the track (which went to each subscriber is
not counted);
`inbound-track`'s `objectsLost`, `objectsLate`, `interarrival`, `latency`
and `groupDuration`, and its `groupsCompleted` for a track with datagrams;
and `subscription`'s `firstObjectTime` where the relay receives, or sends
datagrams, which a fanout can send past the subscription's own queue.
Byte counts of dropped objects are their payload.

### Clients' reports

With `--collect-session-analytics` the relay takes `.session/analytics` from
each client session of draft 18 or later (not from `--upstream` or moq-fabric
sessions), and sends each report object it receives as one record, in the
same scope and with the same event name. In `publish` mode, the default, its
`--session-analytics` reports ask each client for its reports and the client
PUBLISHes them; in `subscribe` mode the relay SUBSCRIBEs to them; in
`publish-then-subscribe` mode it SUBSCRIBEs to a client that has not
PUBLISHed in time (docs/session-analytics.md, "Report requests"). The body is the report as
received, bytes that are not UTF-8 replaced, never cut or scrubbed; the relay
reads only its `reportRequest` (docs/session-analytics.md) and, until one has
it, its reporter's `id`, the `session` set's `peerReporterId`. The time is its
arrival. Attributes: `report.relay` (false),
`relay.session.id` (the `session` of the events) and, with
`--otlp-session-uid`, `session_uid`.

- An object over 256 KiB is dropped, with one INFO line per session.
- On a PUBLISH, up to 4 reports are taken back to back, then one more
  each half the requested `reportInterval`; a report past that is dropped,
  with one INFO line per session, its `reportRequest` still applied. A
  final report that closely follows the last periodic one is taken.
- The relay takes one PUBLISH of the track per session at a time; it goes
  to the collector only, never into the relay's tracks. A client that ends
  it may PUBLISH again. With `--auth-key`, a token must permit PUBLISH to
  the track, as to any other.
- In `subscribe` mode, a client that refuses the SUBSCRIBE, or ends the
  track, is not asked again on that session; the session goes on. In the
  other modes a PUBLISH may still come.
- The SUBSCRIBE or PUBLISH has its events like any request, a refused
  SUBSCRIBE a `SUBSCRIBE` with status `error`. The SUBSCRIBE has its
  `inbound-track` and `subscription` sets in the relay's own reports.

## Under load

While the relay is overloaded (loop lag, CPU, network thread lateness or
delivery losses), its analytics steps down a level, 0 to 3
(docs/session-analytics.md, "Under load"). Metric Reports come every
2x `--otlp-stats-interval` at level 1 and 4x from level 2, still at
wall-clock multiples. At level 3 they hold only the `relay`, `relay-track`
and `relay-link` sets, without `queuedBytes`; the final sets of what ends
then are not made, its events still are, and clients' reports stop. From
level 1 the `relay` set has `net.marzresearch.aiomoqt.analyticsLevel`, so a
gap in session or client data shows as degraded, not missing.
