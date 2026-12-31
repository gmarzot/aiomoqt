# AGENTS.md

Guide for agents using the installed `aiomoqt` package: an asyncio implementation of IETF MoQT
(Media over QUIC Transport) over `aiopquic` (picoquic binding).

## API boundary

Import from `aiomoqt.client` (`MOQTClient`, `SharedTransport`), `aiomoqt.server` (`MOQTServer`), `aiomoqt.track`
(`PublishedTrack`, `SubscribedTrack`, `FetchRefused`), `aiomoqt.delivery` (`StreamMapping`), `aiomoqt.media`
(its `__all__`), `aiomoqt.types` (`MOQTMessageType`, `ParamType`, `SetupParamType`,
`MOQTRequestError`), `aiomoqt.messages` when building frames explicitly, and `aiomoqt.agent`
(its `__all__`; see Agent API below).

`MOQTServer(admission=)` takes an `aiomoqt.server.Admission`: `admit_session()` may refuse a session at
SETUP, `request_check()` gives the check run on each request of one it admits, and `session_closed()` is
called when that session ends.

Do not reach into `_MOQTSessionMixin` or the other `_`-prefixed classes in `protocol.py`,
`session._*` attributes, `track._production` / `track._out` / `_start_generating`, or
`aiomoqt.utils.workers`. Prefer the track layer over hand-driving the session:
`PublishedTrack` owns stream setup, subgroup writing, pacing and the TX budget;
`SubscribedTrack` owns reassembly and FETCH/JOIN. The package ships `py.typed`.

## Agent API

`aiomoqt.agent` (its `__all__`) is the agent-facing API: declarative specs (`SubscribeSpec`,
`FetchSpec`, `PublishSpec`) that round-trip through JSON, run by `AgentSession` on one connection
as bounded `Reader` and push `Writer` handles. `aiomoqt.agent.schema.json_schema()` and
`tool_schema()` emit the specs' JSON Schema. `python -m aiomoqt.examples.agent_example` runs it
over loopback (`-Q` for raw QUIC). It is provisional: names and fields may change without a
deprecation cycle. `aiomoqt.agent.mcp` is MCP over MoQT, experimental, and `aiomoqt.agent.a2a`
A2A over MoQT, alpha (both below).

Every `aiomoqt.agent` exception is an `AgentError`. A refused SUBSCRIBE (`reader()`), FETCH (`fetch()`) or
PUBLISH_NAMESPACE (`Writer.start()`) raises `AgentError` whose `code` and `reason` are the
`MOQTRequestError`'s (also its `__cause__`); they are None on other failures. A spec that does not
parse raises `SpecError` (a `ValueError`); a field set to a value the runtime does not implement
raises `Unsupported` (a `NotImplementedError`) instead of being ignored.

## Drafts

MoQT drafts 16, 18, 20 and 22 are supported; odd-numbered drafts are not. Draft numbers are
plain ints (`draft=18`, `supported_drafts=[18, 16]`). Clients offer newest-first
`MOQT_DEFAULT_DRAFTS = (22, 20, 18, 16)` unless told otherwise; tools take `--draft`.

## CLI tools

Console scripts: `moq-pub-bench`, `moq-sub-bench`, `moq-loopback-bench`, `moq-adaptive-bench`,
`moq-pub-server`, `moq-load-sim`, `moq-relay-probe`, `moq-fabric-probe` (a leaf node on a
moq-fabric mesh), `moq-fabric-bench` (sends and measures a track through one),
`moq-interop-client`, `aiomoqt-relay` (also `moq-interop-relay`), `aiomoqt-versions`,
`aiomoqt-mcp-bridge` and `aiomoqt-mcp-connect` (MCP over MoQT, below). Others run as
modules: `python -m aiomoqt.tools.pub_media` / `sub_media` (MSF media; `sub_media -Q/-W` listens
for a publisher that dials it with `--pub-ns`, and takes it back when it redials after a lost session;
`--delivery-timeout MS` asks the publisher to drop what it can't deliver in time, and `--playout-deadline MS` (default: the delivery timeout) makes each
mpeg2ts object (and each LOC object behind an `--ha` repair) due its media time plus MS on the
receiver (`aiomoqt.media.order`, a gap skipped once an object behind it is due); `--ts --msfts` and
`--ts-out` carry MPEG-TS as MSFTS, `--ts-playout` plays it out on its PCR, `--repair` FETCHes what
the subscription missed while it can still arrive in time (not after a `--delivery-timeout` reset;
live objects wait for it no longer than their own deadline, or a 0.5 s hold without one), `--arrival-log` marks each PCR live or fetch with its network arrival and logs each object as received, then output or discarded, `URL URL --ha merge|failover` takes it, or the LOC/CMAF tracks, through several relays as one; experimental
`pub_media --fec-repair M` adds Reed-Solomon repair tracks to an MSFTS track (datagrams,
draft-ramadan-moq-fec-core-01) and `sub_media --fec` rebuilds lost objects from them
(`aiomoqt.media.fec`); `--input` ingest needs
the `media` extra),
`aiomoqt.tools.abr_ingest` (ABR ladder; needs the `abr` extra), `aiomoqt.tools.moqtest_origin`.
`pub_media --analytics` (`--analytics-namespace`, `-track`, `-interval`, `-sets`, `-collector`) sends
draft-marzot-moq-client-analytics Metric Reports on its session and asks subscribers for theirs;
`sub_media --analytics auto` reports on each analytics track the catalog asks for (default `off`: a
catalog alone does not turn it on; `--analytics-allow HOST` for a collector off the relay's host);
both follow a collection point's REDIRECT or request-stream GOAWAY (`AnalyticsReporter.on_moved`,
`follow_move()`); `pub_media`'s
media-source sets take bitrate, frame size and rate, key-frame interval and frame counts from the
source; `--simulate-player` adds modelled frames, frame size, jitter and playback (`pub_media`: only
a frame rate its source lacks), marked simulated; `aiomoqt.media.analytics`.
Published MSF catalogs are draft-02 (draft-ietf-moq-msf-02); `--msf-version draft-01` on the tools
that publish one emits msf-01. LOCMAF is 0.4 (draft-einarsson-moq-locmaf-02);
`pub_media --locmaf-version 0.3` emits locmaf-01. Both forms of each are read.

Most tools share one flag grid from `aiomoqt.utils.cli` (listed in its module docstring):
`-N` namespace, `-T` trackname, `-s` object size, `-g` group size, `-P` streams, `-r` rate,
`-t` duration (0 or absent: no limit), `-i` interval, `-k` insecure, `-d` debug, `-D` datagram, `-p` port, `--draft`.
A dialed URL's scheme selects the transport: `moqt://host:port/path` is raw QUIC,
`https://host:port/path` or bare `host:port` is WebTransport. Listeners take `-Q` (raw QUIC),
`-W` (WebTransport), or both on one port. `moq-interop-client` follows the interop runner's
flags instead. `-h` (also `-?`, `--help`) prints help on every tool.

## Session metrics (experimental)

`MOQTClient(session_metrics=True)` / `MOQTServer(session_metrics=True)` (tools: `--session-metrics` on
`pub_media` and `sub_media`) makes each end serve its own view of the session once a second as JSON on
`(".session",)/metrics`: path stats, send counters and what `session.set_metrics_source(fn)` adds.
`session.subscribe_peer_metrics(cb)` reads the peer's; `session.metrics_snapshot()` returns this end's.
d18 and later, direct sessions only: relays refuse `.session` requests. The name is provisional
(`aiomoqt.session_metrics.METRICS_NAME`); see `docs/session-metrics.md`.

aiomoqt-relay answers one `.session` SUBSCRIBE, with `--session-analytics` (experimental, off by default,
d18 and later): `(".session",)/analytics`, JSON Metric Reports about the subscribing session only. Read it
with a `SubscribedTrack`; a relay without it refuses with DOES_NOT_EXIST. With `--collect-session-analytics`
(`publish` by default) those reports ask the client for its own, and the relay takes one PUBLISH of
`(".session",)/analytics` per session (`MOQTPeer.session_analytics_collector`); any other `.session` PUBLISH
is refused. A client with `MOQTClient.session_analytics` that follows those reports PUBLISHes its own when
asked; it sends no other `.session` PUBLISH. Its final report, every set ended, goes when a
`MOQTClient.connect()` block exits normally; a session closed any other way sends it only after
`await session.end_analytics()`. Its `session.report_request` (tools: `--session-analytics-request LIST`,
`--session-analytics-request-interval SECONDS`) asks for the relay's sets. A server request naming a collection
point (`connectionURI`) is followed only on a verified session, through `SessionAnalytics.collector` (the
tools: within `--analytics-allow`), as are analytics-track moves to another URI; `pub_media` and
`sub_media --ca-file FILE` set the CA they verify against. See `docs/session-analytics.md`.

## Session UID

aiomoqt-relay sends a random 64-bit SESSION_UID Setup Option (provisional type 0xA11C1C, one integer) in its
SETUP on drafts 18 and later, a new one per session, and keeps it in its private `sessions.json` as 16 hex
digits. A client reads it as `session.session_uid`, an int, after `client_session_init()` (None if the server
sent none, or on draft 16) and can put it in its reports, to link them to the relay's record of the session.
Other servers send none unless `session_uid` is set on the session before its SETUP goes out. Clients never
send it. Never log or publish it.

## MCP over MoQT (experimental)

`aiomoqt.agent.mcp` implements draft-jennings-agentproto-mcp-over-moqt-01, standalone mode, on
MoQT draft 20 or 22 (older drafts raise `McpError`): `McpMoqtServer(server_id, handler)` serves
the catalog and answers request tracks, through a relay (`attach(session)`) or directly
(`serve(moqt_server)`); `McpMoqtClient(session, server_id, key=)` sends JSON-RPC requests as
dicts with `call()`, `cancel()` and, on a new session, `reconnect()`. Resource and task tracks,
skills and PACE dialogs are not implemented; no MCP SDK is imported. Experimental: no API
stability promise. `aiomoqt-mcp-bridge URL --server-id ID -- CMD` serves a stdio MCP server;
`aiomoqt-mcp-connect URL --server-id ID` is a stdio MCP server for a host.
`python -m aiomoqt.examples.mcp_example` runs both around `examples/mcp_stdio_server.py`, a
stdlib-only stdio server, and exits non-zero unless its three acts pass. Namespaces are tuples
of bytes and track names bytes, since tool names and URIs may contain `/`. aiomoqt-relay does
not enforce the draft's §9 client-scope isolation: any of its clients can read or publish in any
client scope.

## A2A over MoQT (alpha, experimental)

`aiomoqt.agent.a2a` implements the A2A binding of draft-nandakumar-agentproto-pace §8.5 (-02 is
current; the sections aiomoqt implements are unchanged from -01) on MoQT draft 20 or 22, without
PACE's dialog layer: agents of one dialog ID publish
`(pace, dialogs, D, agent, a2a, request|response|task) -- id`. `A2aAgent(session, dialog_id,
agent_id, handler=)` sends `send_message()`, `send_streaming_message()` (ends at the response
track's PUBLISH_DONE), `cancel_task()`, `get_task(agent, id)` (FETCH) and
`subscribe_to_task(agent, id)` (SUBSCRIBE with a fill); with `handler` it serves requests,
creating tasks through `ctx.create_task()`. Alpha: no API stability promise, and nothing else
speaks A2A over MoQT yet. aiomoqt-relay pauses a track nobody subscribes to, so it holds task
state for GetTask and late joiners only with `--active-tracks 'pace/dialogs/*/*/a2a/task'`.

## Logging

Levels: ERROR, WARNING, INFO (one line per session event: setup, close, each request's outcome),
DEBUG (control messages as they cross the wire, transport plumbing, per-stream lifecycle; bounded
however many objects flow) and TRACE
(`aiomoqt.utils.logger.TRACE`, 5: per object, per chunk, per datagram, wire hex). Category
loggers, stable names: `aiomoqt.control`, `aiomoqt.data`, `aiomoqt.fetch`, `aiomoqt.transport`,
`aiomoqt.relay`, `aiomoqt.moq_fabric`; other lines use module loggers (`aiomoqt.protocol`, ...).
Each message starts with a capital subsystem tag and one colon: `MOQT:`, `MOQT send:`, `MOQT recv:`,
`QUIC:`, `RELAY:`, `MESH:` (relay interconnect), `TRACK:`, `MEDIA:`, … Namespaces print as
`a/b/c` (`aiomoqt.utils.logger.ns_text`). aiomoqt loggers do not propagate to the root logger: attach a handler with
`aiomoqt.utils.logger.set_log_handler()`.

Tools take `--log-level {error,warning,info,debug,trace}` (`-d` = `debug`) and `--log
CAT=LEVEL[,...]`, e.g. `--log data=trace`. The `AIOMOQT_LOG` environment variable takes the same
spec, plus a bare `LEVEL` for every logger (`AIOMOQT_LOG=debug,data=trace`); tool flags win. In
code: `set_log_level(level)` and `set_logger_levels({"data": "trace"})`, or
`configure_logging(level, spec)`. `moq-interop-relay` steps INFO → DEBUG → TRACE → INFO on
SIGUSR1.

## Known traps

- Time units: `timeout=` and `interval=` (and names ending in `_timeout`/`_interval`) are float
  seconds, `session.goaway(timeout=)` included; other time keywords say their unit (`repair_ms`,
  `delivery_timeout_ms`, `grace_s`). Draft-defined names keep the draft's ms
  (`object_delivery_timeout`, `MOQTRequestError.retry_interval`). Tool flags show `MS` or `SECONDS`.
- TLS: clients verify the relay's certificate by default. A self-signed relay needs `-k` /
  `verify_tls=False`; a private CA goes in `ca_file=`.
- Mutual TLS: `MOQTServer(client_ca=)` refuses clients without a certificate it signed
  (`client_cert_required=False` admits them without identity); `MOQTClient(client_cert=,
  client_key=)` presents one. Read it with `session.peer_certificate()` in a
  `register_session_handler` handler; `server.refuse(session)` turns it away. aiomoqt-relay's
  `--watchdog` probe presents `--client-cert`, so `--client-ca` must accept it.
- Congestion control: the default is `bbr` (BBRv3) everywhere: `MOQTClient`, `MOQTServer`,
  `aiomoqt-relay`, the tools and the examples, whichever aiopquic is installed.
  `congestion_control_algorithm=None` defers to a passed `configuration` or to aiopquic's own
  default. `--cc-algo` takes `bbr`, `bbr1`, `c4`, `cubic`, `dcubic`, `fast`, `newreno`,
  `prague` and `reno` (aiopquic's alias of `newreno`). `--cc-options` /
  `congestion_control_options=` passes an option string to that algorithm, e.g. `Q0.02` for bbr's send quantum.
  `session.set_congestion_control_algorithm(name, options=None)` switches a live session's
  connection, starting from its previous window; False if not applied.
  `--batching` / `batching=True` lets paced sends release up to 10 packets
  at once (off by default; needs aiopquic with `QuicConfiguration.batching`).
- Flow-control window: 16 MiB per stream and per connection, so one stream carries at most
  16 MiB per RTT (2.7 Gbps at 50 ms). `--fc-window` / `flow_control_window=` raises it; the
  receiver buffers that much per stream.
- Loopback timing: picoquic's BBRv3 is reported to freeze cwnd below 128 µs RTT (upstream
  #2118), not reproduced on the current pin. Use `cubic` or `newreno` for loopback timing runs.
- Stream scheduling: `stream_scheduling` (`MOQTPeer`, `PublishedTrack`, aiomoqt-relay
  `--stream-scheduling`) defaults to `chain`: tracks of one priority share a session's bandwidth
  and each sends its groups in order. It needs aiopquic with stream chains and runs as `fifo`
  (the oldest stream takes the band) without them. A track given `stream_priority` is not chained.
- Priorities: a request's SUBSCRIBER_PRIORITY orders its streams before publisher priority. With k
  distinct subscriber priorities on one session the data bands split k ways, so publisher priorities
  resolve more coarsely; a track given `stream_priority` keeps that band whatever either says.
- Many sessions in one process: `MOQTClient(shared_transport=SharedTransport(sockets=N))` puts them on
  one picoquic worker, far cheaper than one each. Give it one socket per session on Linux: sessions sharing
  a source port all land on one worker thread of a relay that hashes ports to threads (mvfst).
- FETCH: a `PublishedTrack` keeps no object history unless given `fetch_history_bytes`, and
  refuses FETCH (NOT_SUPPORTED) without one; the MSF catalog track keeps 64 KiB.
- FETCH range: override `PublishedTrack.fetch_range()` to decide what a FETCH is served and
  FETCH_OK's End Location, raising `FetchRefused` to refuse it; its docstring has the contract.
- Ending a track: a `produce()` track sends End of Track after its last object, then
  PUBLISH_DONE TRACK_ENDED, when `produce()` returns or on `end()`; `end()` cancels `produce()`
  at its next await, so keep each object's write whole. A generator track (no `produce()`)
  resets its open streams on `end()` and sends no End of Track.
- `moq-relay-probe --relays-file` reads its own relay-list schema; use `--url` for a single probe.
- Ctrl-C under `asyncio.run` cancels the main task wherever the interpreter is, so a callback
  can fail mid-way (an `Event.set()` raising `InvalidStateError`). `aiomoqt.utils.cli.run(main)`
  takes its place and cancels from the event loop instead.
- `aiomoqt-relay` (also `moq-interop-relay`) is a MoQT relay in Python: a recent-object cache
  bounded by memory only (all tracks under one `--cache-bytes` budget, an eighth of it per track,
  no group cap, least recently used evicted first; objects charged payload, properties and record
  overhead) for FETCH and JOIN; authorization only with `--auth-key` (SETUP and, from d16, each
  request), per-address limits only with `--guard`; a per-stream TX budget
  and a bounded send lane per subscriber, shedding whole groups (streams reset) from one that falls
  behind (with the experimental `--fanout`, off by default, subscribers in step share one aiopquic
  `fanout()` per subgroup object and one `fanout_datagram()` per datagram object; one at its link
  limit may get slightly less video, and one that went late, was shed or had its transport ring full
  joins no fanout within its deadline), and logging a `lane stalled` WARNING for one that makes no
  progress for 10 s;
  per-session caps on namespace requests and SUBSCRIBEs (`--max-namespaces-per-session`,
  `--max-subscriptions-per-session`), refused past them with EXCESSIVE_LOAD; tracks no subscriber
  has forwarded for `--pause-after` (60 s) paused upstream until the next one, except
  `--active-tracks` matches; objects past the OBJECT_DELIVERY_TIMEOUT or MAX_CACHE_DURATION
  dropped with their subgroup reset; a subscriber with no delivery timeout loses nothing, and
  is ended with TOO_FAR_BEHIND once its oldest unsent live object is `--max-queue-age`
  (5000 ms) old, or past 4 MiB with `--max-queue-age 0` or while the lanes are over
  `--cache-bytes` (to come back, set `SubscribedTrack.resubscribe`, or
  `sub_media --on-done resubscribe`; `--upstream-resubscribe` for the relay's own upstream
  subscriptions);
  cached objects past MAX_CACHE_DURATION are fetched upstream, not served. Its module docstring
  has the details.
