# Changelog

## v0.15.0 (unreleased)

- Breaking: aiomoqt-relay `--control` POST `/fanout` and POST `/debug` set the state their JSON body gives, `{"fanout": true|false}` or `{"debug": true|false}`; a POST without that body now gets 400. They toggled, so a repeated or stale POST flipped the switch back. The relay site's switches send the state they want.
- Draft 16 is deprecated and will be removed in 0.16.0. Nothing changes in 0.15.0: it is still offered, accepted and tested.
- New document: `docs/whats-new-0.15.md`, the release by theme, with its known issues.
- aiomoqt-relay `--log-dir`: `crash.log` keeps only the runs that ended badly. A run that exits cleanly takes its `RELAY: start` line back out when nothing followed it, and adds a `RELAY: exit` line after a dump; the next start logs `RELAY: the previous run (...) did not exit cleanly` at WARNING when the run before it was killed or crashed. It kept a start line for every start.
- `moq-pub-bench` exits 69 when the peer closes its session with an error before the duration ends, as `pub_media` does, and prints the close code and reason; it exited 0. An end it was asked for (`--end-after`, `--goaway-after`, `--withdraw-after`), a signal and a close without an error still exit 0.
- aiomoqt-relay started without a certificate names `--cert` and `--key`, `cert.pem` and `key.pem`, and the directories it looks in; the message named `priv.key` and `/certs/` only.
- `moq-load-sim --help` and `moq-relay-probe --help` show the command's name in the usage line; they showed `python -m aiomoqt.tools...`.
- `MEDIA: lost feed=` names the track (`track=`): a publisher session with a video and an audio track logged the same line twice.
- `sub_media --help` says that with `-Q`/`-W` it waits for the publisher without limit and `-t` counts from its arrival.
- adaptive_bench `--mode subs --step-subs auto` picks the subscribers per worker process itself: one probe worker before the ramp, then every worker at the size that puts its Python thread at about 0.5 of a core (at most `--max-subs`, no more workers than the host's CPUs); the banner and the summary give the size and the probe's share. With any `--step-subs`, a worker whose Python thread stays over 0.8 of a core gets one WARNING. A number is used as given, and the default is still 1.
- Data that reaches a stream after a session's own `close()` logs `QUIC: stream data after close` at DEBUG, as after `_close_session()`; it logged WARNING, as after the peer's close.
- `sub_media` on an mpeg2ts track no longer drops the end of the group it joined in when the next group's stream arrives first, as happens on a path with loss: with neither `--playout-deadline` nor `--ts-playout`, once the join fill has come whole the output waits its 0.5 s hold for the rest of that group before it goes on to the next. It went on at once and dropped that rest as late (57 objects in 1 join of 8 at 1 % loss). A join onto a publisher that resumes at its next group now starts that group 0.5 s later.
- `sub_media --analyze` reports for an mpeg2ts track: `objects.late` replaces `objects.dups`, which never counted duplicates but objects that arrived behind the output and were dropped; `objects.groups_cut_short` is new, and it and the exit line's `groups cut short` now count a group whose stream was reset, whose missing end `objects.lost` cannot count. The `joined:` line is timed from the first SUBSCRIBE (it went negative after `--on-done resubscribe`). `--repair` through one relay prints `repair: N FETCHes, N objects, N expired, N skipped` for LOC, CMAF and LOCMAF tracks.
- `pub_media --ts FILE` on a regular file of 188-byte packets sends it at the pace of its PCR, as a live feed, and ends at its end; it read the file at disk speed and was done before a subscriber could join. `--no-pace` reads it at once, as before. `--loop` repeats the file with its PCR, PTS, DTS and continuity counters running on (a pass is as long as its video), so only the first pass is the file byte for byte; `--loop` with stdin, `udp://` or `srt://` is refused, where it was ignored. Those inputs and FIFOs are sent as they arrive, as before.
- `python -m aiomoqt.examples.mcp_stdio_server --help` prints what the server is and exits; it waited on stdin.
- pub_bench, sub_bench, adaptive_bench, loopback_bench and pub_server stop on SIGTERM as on Ctrl-C, so a run stopped by a supervisor or `timeout` keeps its output; sub_bench prints its results and pub_bench its totals on either, and sub_bench exits 1 when nothing arrived.
- aiomoqt-relay: a viewer that joins a paused track while another viewer's join is resuming it gets the publisher's live Largest and the head of its group, as that viewer does; it got the Largest cached before the pause, and its join lacked the group's first objects, the key frame among them.
- `sub_media --repair MS` through one relay repairs LOC, CMAF and LOCMAF tracks too, by the rules it follows with `--ha` (it was accepted there and did nothing for them): with no mpeg2ts track subscribed, the tracks come through a relay feed, and `--on-done resubscribe` subscribes a track again 0.5 s after each TOO_FAR_BEHIND.
- aiomoqt-relay `--max-queue-age MS` (relay.toml `max-queue-age`, default 5000) replaces `--lag-limit SEC`, which is gone: the same limit on a subscriber's oldest unsent live object, in whole milliseconds. Its WARNING lines say `queue age N ms` and name the limit that applies, in whole ms (`delivery timeout 500 ms`, `--max-queue-age 5000 ms` or `MAX_CACHE_DURATION D ms`), where they said `N.NN s behind (deadline D.D s)` or `(limit D.D s)`. A `--config` key that names no flag is ignored with a WARNING at startup, which names the replacement of `lag-limit`; it stopped the relay. A bad value still does.
- aiomoqt-relay ends a subscription with a delivery timeout that stays over `--max-queue-age` old (or its timeout, if longer) for as long with PUBLISH_DONE TOO_FAR_BEHIND, as it does one without, and refuses a session's first SUBSCRIBE with EXCESSIVE_LOAD and a Retry Interval while its event loop runs over a second late (`SATURATED_LAG_S`), until it is back under 0.25 s.
- A late send lane's skips, sheds, resumes and fanout join checks (`SendLane.in_step()`) cost the same at any queue length: groups are dropped from the front of its queue, an object left below its floor behind a later group's is discarded when the lane reaches it, and the join check reads counters instead of the queue. A relay track's fanout membership (a session leaving, a viewer joining `downstream`, a candidate waiting to join) costs the same however many viewers it has. aiomoqt-relay no longer stalls when thousands of viewers with a delivery timeout fall behind.
- `aiomoqt/examples/mcp_example.py`: an unmodified stdio MCP server (`mcp_stdio_server.py`), two stdio hosts and one relay through the stdio bridges, in three checked acts.
- `accept_publish()` (MCP and A2A tracks) counts the data streams that ended before the PUBLISH was accepted, as a peer publishing with forward=1 can send them; PUBLISH_DONE's Stream Count was then never met and the track's end waited out the grace.
- `aiomoqt-mcp-connect` sends a host's requests under the protocol version it answered that host's `initialize` with; they went out under the catalog's newest, which the host had not agreed to. A host naming a version the catalog does not list is answered with the newest it lists, and `initialize` waits for the first catalog where it was sent on to the server.
- `A2aAgent.send_streaming_message()` ends as soon as the streams the response's PUBLISH_DONE counts have ended, a fill's stream among them; after a fill it waited two seconds more, the fill's stream never being counted.
- `McpMoqtClient.call()` sends each request with `io.modelcontextprotocol/protocolVersion` and `io.modelcontextprotocol/clientCapabilities` in `params._meta` unless the request has them (MCP over MoQT §1.3): `protocol_version=` and `capabilities=`, by default the newest version the catalog lists and `{}`; a request sent under a version the client chose and answered -32022 goes once more under the newest version the answer lists, which later requests start from until there is a catalog. `McpMoqtServer` answers a request naming a version its catalog's `supportedVersions` lacks with error -32022 and `data` `{supported, requested}` (§3.6.3); a request naming none is served as before.
- `McpMoqtClient.start()` and `reconnect()` raise `McpError` with the request error's `code` and `reason` when SUBSCRIBE_TRACKS is refused, where the `MOQTRequestError` escaped; refused with NAMESPACE_TOO_LARGE, the client SUBSCRIBEs to each response track as it makes the request track instead (§4.2).
- MCP subscriptions carry the draft's standalone subscriber priorities (§3.5): 16 for control, tool and prompt request and response tracks, 60 for the catalog (SUBSCRIBE and FETCH); all were 128.
- `A2aAgent` puts the dialog reference (`org.ietf.agentproto/dialog-context`: the dialog ID and generation 0) in the metadata of each A2A Message it sends, in requests and in returned or streamed `message` results (PACE §8.1, §8.5); a reference the caller set is kept.
- `A2aAgent` SUBSCRIBEs to a request or response track that its SUBSCRIBE_TRACKS gets PUBLISH_SKIPPED for and takes it as a PUBLISHed one; such a request went unserved and such a response unread.
- A fill asked for with `request_update()` on a subscription the peer started with PUBLISH (d20+) is admitted under the update's Request ID, awaited by `await_fetch_done()` and counted toward PUBLISH_DONE; the session refused its stream as a fetch for an unknown request.
- A WebTransport peer that leaves gets one INFO line at the other end, its close: the request streams it ends just before the close (`MOQT: request N cancelled by stream termination`, and a served track's `TRACK: ... left` line) log at DEBUG under it, where some leaves logged them at INFO first. A request a WebTransport peer cancels while its session stays up logs its INFO line up to 0.1 s later.
- `examples/a2a_example.py` adds a second task that the client cancels, `--role worker|client|watcher` to run one role per terminal through a relay, `--task-id`, and an exit status that is non-zero when a role did not see both tasks end.
- No floors of our own on user-set values: aiomoqt-relay `--session-analytics-interval` takes any value above 0 (it refused under 1 s), pub_media `--analytics-interval`, `--session-analytics-request-interval` and `AnalyticsReporter(interval_ms=)` any above 0 (they refused or raised to 0.5 s), `pub_media --msfts-packets` any count above 0 (it refused over 5000); help and docs/session-analytics.md give the sensible range instead. Values that cannot work are refused where they enter: report intervals that are not finite or round to under 1 ms, the wire's unit (all four switches, `SessionAnalytics(interval=)`, `AnalyticsReporter`); `-P` below 1 on every tool (adaptive_bench took 0 as 1); adaptive_bench `--step-subs` below 1 and a negative `-S` (taken as 1 and 0), also in `SubsActuator`; adaptive_bench `--interval` 0 or less or not finite (the controller's tick, so 0 decided on no new reports, or failed in bw mode); moq-fabric-bench `-P` above `-g` (it was cut to `-g`). A catalog asking for reports more often than every 0.5 s is still answered every 0.5 s.
- adaptive_bench `--viewer-session-analytics {pub,sub,both}` replaces `--viewer-session-analytics` (now `sub`) and `--viewer-serve-session-analytics` (now `pub`), and `--viewer-session-analytics-interval SECONDS` (default 2) sets the published reports' interval.
- Log lines print durations with a space before the unit (`lane stalled 12 s`, `RELAY: draining 3 sessions ..., up to 5 s`), as the rest already did; nothing else in them changed.
- Duration flags state their unit in one form, `MS` or `SECONDS` (no `SEC`, `SECS` or `S`), the grid's `-t` and `-i` included; latency budgets and thresholds take whole ms (`sub_media --target-latency`, adaptive_bench `--latency-threshold` and `--join-bound`, aiomoqt-relay `--stall-trace`), adaptive_bench `-t` whole seconds as the grid's does, and relay_probe `--timeout` and `--interval` fractional seconds; `pub_media --msfts-subgroup-ms` shows `MS`, and the dashboard API's `--peers-refresh SECONDS` has help.
- aiomoqt-relay's JSON durations carry their unit: the control socket's `GET /sessions` gives `rtt_ms`, `rtt_min_ms` and `rtt_max_ms` in ms, as `status.json` does (it gave picoquic's `rtt`, `rtt_min` and `rtt_max` in µs); `status.json` `tracks[].cache_seconds` is `cache_s`; and `sessions.json` is written every third status write, so its `interval_s` says 6, not 5. Its records (`--records-file`) name theirs the same way: `sessions` `rtt_ms`, `rtt_min_ms` and `rtt_max_ms` in ms (they were `rtt`, `rtt_min` and `rtt_max` in µs), `tracks` `cache_s`, `subscriptions` `stall_time_s`, and `links` `rtt_ms` (it was `rtt`, in seconds).
- **Upgrade:** `session.goaway(timeout=)` takes float seconds, like every other `timeout=`; 0.14.1 took milliseconds. The GOAWAY Timeout field still goes out in milliseconds: `goaway(uri, timeout=5000)` becomes `goaway(uri, timeout=5)`.
- Time-valued keywords of the public API carry their unit: `MediaSubscriber`, `MediaFeeds` and `MsftsFeeds` take `repair_ms` (it was `repair_s`, in seconds), `delivery_timeout_ms` and `playout_deadline_ms`; `serve_fetch()` and `serve_fill()` take `delivery_timeout_ms` (it was `delivery_timeout`, in seconds); `TsPackager.catalog_track()` takes `target_latency_ms`; `FabricNode(keep_alive_interval=)` (it was `keepalive=`), `withdraw_originated(grace_s=)`; `CollectorSessions.aclose(grace_s=)`; `VideoTrack(gop_s=)` (it was `gop_seconds=`); the examples' `main()` take `duration_s` and `delivery_timeout_ms`. Plain `timeout=` and `interval=`, and names ending in `_timeout` or `_interval`, stay float seconds; draft-defined names (`object_delivery_timeout`, `retry_interval`, `expires`) keep the draft's milliseconds.
- Analytics report intervals are fractional seconds everywhere: aiomoqt-relay `--session-analytics-interval SECONDS` (relay.toml `session-analytics-interval`, default 2), adaptive_bench `--viewer-session-analytics-interval SECONDS`, and pub_media's `--analytics-interval SECONDS` (default 2) and the media tools' `--session-analytics-request-interval SECONDS`; those two took ms. Reports, catalogs and report requests still carry `reportInterval` in ms.
- `--delivery-timeout MS` on every tool and example that subscribes or publishes: loopback_bench, moq-fabric-bench (its moq-fabric SUBSCRIBE_INFO value, still 5000 by default) and the sub and join examples ask for it in each subscription (grid `add_delivery_timeout`); pub_bench, pub_server and the pub example set it, as pub_media does, as OBJECT_ and SUBGROUP_DELIVERY_TIMEOUT Track Properties of each track (grid `add_publisher_delivery_timeout`, which pub_media now uses). The join example's SUBSCRIBE no longer carries a hard-coded 10 ms DELIVERY_TIMEOUT (by default it asks for none), nor MAX_CACHE_DURATION, a publisher's Track Property whose number 0x04 is RENDEZVOUS_TIMEOUT from d18.
- `sub_media --on-done {stop,resubscribe}` (grid `--on-done`, default `stop`) replaces `--resubscribe`, and `--playout-deadline MS` replaces `--deadline`; adaptive_bench `--too-far-behind` and its viewer-side resubscribe are removed, so a viewer states its budget with `--delivery-timeout` and the relay applies its rules. The old names, all from release candidates, are gone.
- `--delivery-timeout MS` (grid; adaptive_bench subs mode, sub_bench, load_sim; sub_media's moves onto it) sends OBJECT_ and SUBGROUP_DELIVERY_TIMEOUT in each viewer's SUBSCRIBE and reports what it drops as shed, apart from loss; an adaptive_bench viewer the relay ends or refuses keeps its session, idle, until the controller re-adds it there (at most one group a tick, spaced by the stagger, after any Retry Interval), and only a lost session redials, after a back-off (1 s doubling to 4 s, with jitter) instead of 0.5 s.
- `McpMoqtServer` through a relay SUBSCRIBEs to a client's request track that its SUBSCRIBE_TRACKS gets PUBLISH_SKIPPED for, and answers its requests (MCP over MoQT §4.2), which went unanswered; `A2aAgent` tracks take PACE §8.5's tiers as publisher and subscriber priority, 80 for requests and responses and 112 for tasks, where all were 16 (subscribed at 128).
- Load-tool viewers (`adaptive_bench` subs mode, `load_sim`) take about a quarter less of their process's Python thread, reporting the same figures: a viewer slot waits for events instead of waking every 0.1 s, and `TrackStats` does about half the work per object and a quarter per snapshot (`TrackStats(tables=False)` for snapshot-only use); their memory no longer grows with run length (latency reservoirs only the console views read, up to 0.8 MB per viewer at 30 objects a second).
- Closed sessions, ended tracks and refused PUBLISHes are freed without a GC pass: a WebTransport session closed by its own side runs the close teardown, as over raw QUIC (its awaited requests fail at once); an ended `produce()` track lets go of its subscriber priority, fanout links and request handlers.
- aiomoqt-relay's `.session/analytics` keeps to the session's own data: only `session`, `transport`, `requests`, `outbound-track`, `inbound-track` and `subscription` sets; `inbound-track` counts only while the session has been the track's one feed (another publisher's objects and copies showed in them); set ids carry a random token for the session instead of the relay's session number; no `peerReporterId`.
- `sub_media` writing files or a pipe exits 1, with `FAIL: no objects delivered on <tracks>`, when it subscribed to tracks and no object arrived on any of them (as `--analyze` and `--ts-out` runs do); it exited 0. A run stopped by Ctrl-C or SIGTERM keeps its status.
- `aiomoqt-mcp-bridge` refuses a session below draft 20 with one `error:` line and exit 1, as `aiomoqt-mcp-connect` does, instead of a traceback.
- aiomoqt-relay's `--otlp` reports carry more draft members (docs/otlp.md): the reporter's `displayName` (`.session/analytics` too), a fabric-fed track's `sourceId`, a final `down` set for a moq-fabric link that goes, moq-fabric lanes in `queuedBytes`, a final `transport` set for a path a new one replaces, and a last report at shutdown with every set final, made while sessions close and waited for at most 0.25 s more; a subscription's `errorCode` numbers PUBLISH_DONE codes as its session's draft does, which on d16 sessions it did as d18.
- A `session` metric set is `draining` once GOAWAY has been sent or received on the session, at either end; a client's followed only a received GOAWAY and a server's only a sent one. A session's `.session/analytics` reports keep one `sequence` across a new SUBSCRIBE or PUBLISH of the track (the client's PUBLISH after the server's `{}` and a new request, the server's SUBSCRIBE after it), where they started again at 0.
- A client's exit sends every analytics track's final report and PUBLISH_DONE at once, then waits once for each session they went on, all sessions together (`session.end_analytics()`, a `MOQTClient.connect()` block, pub_media, sub_media); reports ended together share one path reading per session. They ended one after another, each waiting for its session in turn.
- A client's reports at a collection point (a server's `reportRequest` with `connectionURI`) end with a final report there, every set `ended`, when the client ends its session with `session.end_analytics()` (a `MOQTClient.connect()` block left normally), as its `.session/analytics` does; they ended with PUBLISH_DONE alone.
- aiomoqt-relay's `.session/analytics` (full, or asked for) carries the relay's whole view of the session (draft-marzot-moq-relay-analytics): `outbound-track` and `inbound-track` sets, which `metricSets` can name, the relay's own subscriptions on the session, `subscription` `trackId`, `responseTime`, `firstObjectTime`, `totalPauseTime` and a final set when one ends, and `session` `startedAt`, `goawayCount` and `peerReporterId`.
- A session that closes within a PUBLISH_DONE's grace (`PUBLISH_DONE_GRACE_S`) is freed at once: its pending grace and stream-count timers are cancelled at close instead of holding it until they fire.
- A d16/d18 FETCH whose End Location equals its Start (§10.12.3, a range of no objects) gets FETCH_OK and an empty fetch stream from a `PublishedTrack` and from aiomoqt-relay, instead of INVALID_RANGE ("end before start") or the relay's DOES_NOT_EXIST.
- aiomoqt-relay `--fabric-local NS` keeps namespace NS and those under it off the moq-fabric: not announced or served to peers, and no peer's announce routes them; a peer announcing a broader namespace could take a local publisher's track and drop its PUBLISH_DONE.
- `sub_media --analytics auto` reports on every analytics track a catalog declares, each with its own interval, sets, collector and `sequence`, as one reporter (`media.analytics.find_requests`); it reported on the first only.
- Analytics tracks follow a collection point's REDIRECT, and its GOAWAY on the track's request stream, as the same reporter with `sequence` going on (`AnalyticsReporter.moved`, `on_moved`, `media.analytics.follow_move`; pub_media and sub_media), and a client's `.session/analytics` PUBLISHes again after a GOAWAY naming no URI; a REDIRECT stopped the reports and a request GOAWAY was ignored.
- `pub_media` and `sub_media --session-analytics-request LIST` and `--session-analytics-request-interval SECONDS` ask the relay for those of its metric sets (the `reportRequest` of their `.session/analytics` reports).
- A client's `.session/analytics` PUBLISH that ends while its session stays up (the server's `{}`) is freed without a GC pass.
- A client asked for its reports at a collection point (a server's `reportRequest` with `connectionURI`, `namespace`, `trackName`) PUBLISHes them there when it verified the server and `SessionAnalytics.collector` supplies the session, `sequence` going on across moves and back to the session; unverified (`-k`) it keeps them on the session with one INFO line. `pub_media` and `sub_media` supply it, sharing an open session to that URI (`media.analytics.CollectorSessions`). A REDIRECT to the client's session PUBLISH naming another track goes the same way.
- An analytics track is moved to another URI by a REDIRECT or request GOAWAY only on a session that verified the server's certificate; with `-k` one INFO line, a GOAWAY'd track goes on where it is and a redirected one stops. A catalog's own `connectionURI` is followed as before.
- `pub_media` and `sub_media --ca-file FILE` verify the servers they dial (relays, collectors, moves) against that CA instead of the system's (`MOQTClient(ca_file=)`).
- `--analytics-allow HOST` is a grid group both media tools take (`pub_media` too): the collection points reports may go to beyond the relay's host, for catalogs, report requests and moves.
- pub_media's Metric Reports (`--analytics`, `--session-analytics`) have an `outbound-track` set for every track it publishes, with zero counts while nobody takes it (the catalog's with no counts), where a `media-source` set could name one the report lacked; each has `objectsSentByPriority`, `objectsDroppedByPriority`, `subscriptions` and `largestLocation`. They send a `subscription` set for each request the session made of one of its tracks: its state, `paused`, `priority`, `groupOrder`, `responseTime` (its PUBLISH's) and `totalPauseTime`, and a final set once it ends, with the `errorCode` and `reason` of the PUBLISH_DONE it sent or of a refused PUBLISH.
- A client ends its Metric Reports before it closes a session: `AnalyticsReporter.end()` (pub_media `--analytics`, sub_media `--analytics auto`) and `session.end_analytics()` (a client's `.session/analytics`, which pub_media and sub_media `--session-analytics` call) send a final report, every set `ended` and the `session` set `closed` with the close's `errorCode` and `reason`, then PUBLISH_DONE; they sent none. A `MOQTClient.connect()` block that exits normally calls `end_analytics()` itself, waiting at most 1 s for the report. A superseded `transport:N` set ends with its last values, a client's `session` set is `draining` after the server's GOAWAY, and a client following the server's `.session/analytics` reports its reporter id as `peerReporterId` and takes the `sessionUid` from them when SETUP had none.
- `.session/analytics` reports keep one reporter per run: pub_media and sub_media `--session-analytics` report as the reporter of their `--analytics` reports, with its id and session numbers (`session:N`), and the two routes read the same counts; sessions sharing one `SessionAnalytics` are numbered 1, 2, ... (`session_analytics.SessionNumbers`). Each session was a reporter of its own, with a new id and `session:1`. The minimal `session` set has `role`, `version` and `binding`, and every `session` set has `setupTime` from the connection's start (`session.setup_time`). Only aiomoqt-relay's reports say `relay` (`SessionAnalytics.relay`); any server's did. `adaptive_bench --viewer-session-analytics pub` (or `both`) viewers keep one reporter id across their reopened sessions; a cycled slot's next viewer gets its own.
- A session that closes before MoQT setup names in its close line the transport, the ALPN or WT-Protocol its handshake agreed, and what the client sent as far as aiopquic reports it (offered protocols, Origin, authority, path without its query, server name), escaped.
- Transport metric sets (client reports, `.session/analytics`, aiomoqt-relay's `--otlp` reports and records) carry path figures taken for that report, not those the previous report asked for, one interval old.
- `pub_media --input` reads HLS playlists itself instead of through FFmpeg: groups are numbered by media sequence, so equal groups of the renditions align (they counted key frames), an EXT-X-DISCONTINUITY re-bases the timeline at its first packet whatever the jump, and an EXT-X-MAP change with the same codec config plays on. Encrypted and packed audio segments are refused.
- `pub_media --input` keeps one timeline across an HLS discontinuity and a DASH presentation's Periods: timestamps that jump back, or ahead by more than 1 s, are re-based for every track alike, and each Period follows the last on the same timeline, a Period with another codec config or timescale ending its track with a WARNING. A jump ahead paused the publisher for its length, one back stopped the ingest with an error, and DASH played one Period.
- `aiomoqt-relay --gc-freeze SECONDS` (off by default) freezes the heap on that period, so full GC passes walk only what the relay made since, and runs one full pass after 5 minutes without a subscriber; the deploy relay.toml sets 10.
- A closed session's session-analytics report tracks (aiomoqt-relay's and the client's) let go of it at once: they left the session in a reference cycle that only a full GC pass freed, so viewers coming and going made long GC passes and event-loop stalls.
- `pub_server --fanout` serves every subscriber from one shared track, each object made once and sent through a lane per subscriber (as `loopback_bench --fanout`); `pub_server` also takes `--workers N` (picoquic worker threads, as aiomoqt-relay's) and the grid's `--batching`.
- Log lines read `LEVEL: TAG[ qualifier]: message` (`INFO:`, no padding), the tag a capital subsystem name and one colon (`RELAY:`, `MESH:` for any relay interconnect, `MOQT recv:`, `TRACK:`, `QUIC:`, `MEDIA:`, ...; aiomoqt-relay's GC warnings are `RELAY gc:`): the message starts with what happened, namespaces print as `a/b/c` with `%XX` escapes (`aiomoqt.utils.logger.ns_text`), tracks as `<namespace> track=<name>` instead of byte tuples, and moq-fabric's per-message `MESH send:` / `MESH recv:` lines are DEBUG.
- aiomoqt-relay's `--otlp` reports and `.session/analytics` subscription sets carry draft members they lacked (docs/otlp.md): cache, drop and relay-link payload counts, groups, resets, duplicates and delivery mode per track, stall time, `region` and `peerReporterId`.
- `pub_media` and `sub_media --session-analytics` serve their `.session/analytics` (d18+, off by default) on each relay session and answer aiomoqt-relay's request for it (`--collect-session-analytics`), with their `outbound-track` and `media-source`, or `inbound-track`, `subscription` and `inbound-media` sets; they sent the relay nothing by that route.
- Client metric sets carry more draft-marzot-moq-client-analytics members: `session` `startedAt` and `goawayCount` (pub_media, sub_media, `MOQTClient.session_analytics`); pub_media's `outbound-track` `deliveryMode`, `priority`, `groupsSent`, `objectsDropped` and `streamsReset`; sub_media's `inbound-track` `deliveryMode`, `groupsCompleted` and `streamsReset`, and `subscription` `paused`, `priority`, `groupOrder`, `responseTime`, `firstObjectTime`, `totalPauseTime`, and a final set with `errorCode` and `reason` once it ends.
- `pub_media --analytics` and `sub_media --analytics auto` report their session's `requests` sets (`requests:N:KIND:DIRECTION`); `sub_media` when the catalog's analytics entry asks for them, as `pub_media`'s does by default.
- Each session counts its requests by kind and direction (`session.request_stats`), and aiomoqt-relay's `.session/analytics` (full, or asked for), its `--otlp` reports and a client's own `.session/analytics` (`MOQTClient.session_analytics`) carry them as draft-marzot-moq-client-analytics `requests` sets: `count`, `succeeded`, `failed`, `cancelled`, `active`, `responseTime` and `errorCodes`.
- aiomoqt-relay's records (`--records-file`) give each session that closes a final `sessions` row in the next sample, with `ended`, the close's `error_code` and `reason`, and its counters as read at the close (path figures as last read when the connection closed first).
- aiomoqt-relay's records (`--records-file`) give each session's client reports dropped as too fast, too big and while paused (`reports_too_fast`, `reports_too_big`, `reports_paused`).
- `transport` metric sets carry `packetsSent` and `packetsReceived`, the connection's packet counts from aiopquic's `path_quality()` (`packets_sent`, `packets_received`, aiopquic 0.8.0rc7 on), absent with older aiopquic.
- aiomoqt-relay's `subscription` sets (`.session/analytics`, `--otlp`) carry the `priority` and `groupOrder` in effect, as draft-marzot-moq-client-analytics defines them: a subscription that asks for the publisher's group order has the one its SUBSCRIBE_OK or PUBLISH carries, which `.session/analytics` left out and `--otlp` could give as `ascending`, and one a PUBLISH makes without a priority has 128, which `--otlp` left out.
- A metric set's `timestamp` is when its members were read, as draft-marzot-moq-client-analytics defines it, no longer the report's time: `transport` sets take the time of their path figures (aiopquic `path_quality()` `time_us`), and aiomoqt-relay's sets from its telemetry sample take the sample's. Rates between consecutive sets jumped with the figures' age (0.18 to 0.68 Mb/s for a steady 0.44 Mb/s).
- A client's `.session/analytics` PUBLISHed at the server's request outlives the server's `reportRequest: {}` while the client's own `report_request` is set: its reports carry that request and no metric sets until the server asks again, and setting `report_request` to None meanwhile ends it with PUBLISH_DONE. It ended on `{}` whatever the client asked.
- A `.session/analytics` report that follows the peer's `reportRequest` carries its `session` set and, of the others, only the types `metricSets` names: any set the reporter has, where `subscription` used to bring every set `SessionAnalytics.sets` gives and other names none.
- Control messages crossing the wire (`MOQT send:`, `control message parsed:`) log at DEBUG, except a received GOAWAY: at INFO a session logs its setup, request outcomes and close. Setup complete names the peer's address, and aiomoqt-relay's separate `relay: session ... from` line is gone. Requests a session's close ends, and the relay's `.session/analytics` PUBLISH_DONE, log at DEBUG; a server's default refusal of an unknown track logs one INFO line.
- aiomoqt-relay `--guard` checks a SUBSCRIBE, PUBLISH or namespace request against running per-address totals; it summed over every session from the address, about 0.3 ms a request with 500 sessions behind one address. Limits and decisions are unchanged.
- aiomoqt-relay finds a departing session's subscriptions, send lanes and stopped streams on each track by the session; it went through every subscriber of every track, so each close or unsubscribe cost time in proportion to the audience.
- Experimental: `aiomoqt-relay --collect-session-analytics [publish|subscribe|publish-then-subscribe]`. `publish`, now the default (the flag alone, or `true` in `--config`), asks each client for its reports in the relay's `.session/analytics` reports from the first and takes the client's PUBLISH of its own `.session/analytics`; it needs `--session-analytics`. `subscribe` is the relay SUBSCRIBing, as before; `publish-then-subscribe` SUBSCRIBEs to a client that has not PUBLISHed two report intervals after the request, and gives way to a later PUBLISH. The relay's request asks for every client set, `environment` included (`--collect-session-analytics-sets LIST`); reports on a PUBLISH past 4 back to back and one each half the requested interval are dropped and counted, and a drain asks the client to end its PUBLISH (`reportRequest: {}`).
- `MOQTPeer.session_analytics_collector`, a `session_analytics.ReportCollector`, takes each peer's PUBLISH of its `.session/analytics` (d18+), one at a time per session, outside the track tables; without it that PUBLISH is refused, as any other `.session` request is.
- A client serving its `.session/analytics` (`MOQTClient.session_analytics`) that follows the server's reports answers their `reportRequest`: it keeps to the sets and interval asked, PUBLISHes its track when asked without `connectionURI` and the server has not subscribed, ends it on `{}`, and does not offer it again on a session that refused it.
- `pub_media --analytics-sets` asks for every client set by default, `requests`, `outbound-track`, `media-source` and `environment` included (`media.analytics.CLIENT_SETS`); `environment` is a known set.
- moq-fabric: aiomoqt-relay sends a FETCH or TRACK_STATUS for a track only the fabric carries to the node that originates it, over a MoQT session in moq-fabric node channels, and answers such sessions from other nodes out of its cache and local publishers; it answered NOT_SUPPORTED, and DOES_NOT_EXIST to TRACK_STATUS. NOT_SUPPORTED remains when no origin takes a session. `aiomoqt.moq_fabric.peering.PeerSessions` runs these sessions on any transit `FabricNode`.
- aiomoqt-relay `--records-file` is written by a helper process the relay starts, and restarts 1 to 30 s after it exits; a helper that falls behind or dies costs records, counted in the records' `relay` table (`records_dropped`, `records_helper_restarts`, ...), never the relay's event loop. `--records-runner inline` writes it from a thread of the relay, as before.
- `pub_media`'s `media-source` metric sets carry what the source gives, without `--simulate-player`: `bitrate` is the encoded bitrate (the mp4's mean, the measured TS rate or `--catalog-bitrate`), where it was the rate sent and read 0 while nobody watched; video adds `frameWidth`, `frameHeight`, `framesPerSecond`, `keyFrameInterval` (seconds, from the mp4's sync samples or `--ts-cadence`) and the frames and key frames sent (`framesEncoded`, `keyFramesEncoded`). A value the source does not give is left out. `--simulate-player` adds only a frame rate from the object rate where the source gives none.
- `.session/analytics` reports on streams, the relay's and a client's, are the objects of one group on one stream per subscription, Object IDs counting up; each report opened and closed a stream of its own. A pause, a new subscription, a stopped or reset stream, or a switch between datagrams and streams starts a new group. Datagram reports and `.session` metrics are unchanged.
- aiomoqt-relay's `PUBLISH_DONE` events (`--otlp`, `--records-file`) carry its Stream Count as `stream_count`.
- aiomoqt-relay `--records-file PATH` writes its telemetry as JSON lines, one per record: the events `--otlp` sends, its log lines, clients' reports (`--collect-session-analytics` no longer needs `--otlp`) and each sample's metrics by session, track and subscription. The records' binary format, `aiomoqt.relay_records`, is in docs/dev/relay-records.md.
- Transport metric sets carry the path's send MTU as `maxDatagramSize` (bytes of UDP payload), and the `.session` metrics snapshot as `send_mtu`, where aiopquic's `path_quality()` reports it.
- `adaptive_bench` subs mode reports a delivery shortfall after two short worker reports in a row. With ticks shorter than the 1 s report (`-j` or `-R` under 1 s), one report read on two ticks counted as two, so a second without its group's I-frame stopped `--join-rate` and `--join-burst` runs at the base audience.
- `adaptive_bench --join-rate R0` finds the most new sessions per second a relay sustains over a held audience: joiners leave and redial at R per second for `--join-rate-s` (30) seconds, each fetching the current group, and a rate counts when 99% reach a first object within `--join-bound`, confirmed three times.
- `pub_bench` and `adaptive_bench` `--audio` send 10 audio objects per group, as `pub_media` does, or `--audio-frames-per-group N`; they sent one per group (`pub_bench` took the flag, `adaptive_bench` did not). With `-D` audio stays one per group.
- A request whose stream the peer stops (STOP_SENDING) before its handler runs, the STOP_SENDING read before the request or in the same read after it, is reported cancelled and its handler does not run; a SUBSCRIBE was admitted and sent objects, and a FETCH was served.
- aiomoqt-relay's `GET /moq-fabric` counts each peer's moq-fabric control messages by type and control-stream bytes, both ways (`tx_msgs`, `rx_msgs`, `tx_ctrl_bytes`, `rx_ctrl_bytes`, on live and closed sessions), gives the totals since start (`control`), and lists every connected session's route to each node beside the best (`nodes[].candidates`).
- aiomoqt-relay measures BW in/out and each session's rates in `status.json` over the time between that session's snapshots (`time_us` from aiopquic's `path_quality()`); while another reader such as `--otlp` also refreshed them, each sample was between a hundredth and twice the real rate. Two snapshots less than 1 s apart, as a read just before the status tick can leave them, keep the last rates. Without `time_us` the status interval is used, as before.
- `aiomoqt-relay --guard observe|on` (off by default) limits each client address: live sessions (`--max-connections`/64), new sessions (300 at once, then 60 a minute), requests (50/s a session, four sessions' worth an address), concurrent FETCHes and bytes held in incomplete objects; `--access-file` allows or denies addresses, reread within 2 s. Refused sessions are closed UNAUTHORIZED, refused requests get EXCESSIVE_LOAD with a Retry Interval; `observe` only counts and logs. `MOQTServer(admission=)` takes the same per-session and per-request checks for any server.
- `pub_media --reconnect` at a relay's GOAWAY dials the address named while the old relay publishes on, and leaves the old one once the new one has answered every track, or just before the GOAWAY Timeout; it left at once. Tracks the new relay refused are offered again 1, 2, 4 ... 30 s apart. `--goaway-follow any|none|HOST[,HOST...]` limits the hosts it follows; a host not allowed, or a relay the run already publishes to, is declined: the old relay is left by the deadline and the run's relay redialled, with a GOAWAY at setup counted as a failed attempt. A relay moved to that is lost or sends GOAWAY within 30 s is left for the relay before it; one that lasts is the run's relay from then on. `--stats-json` reports each GOAWAY as a `goaway` event.
- `PublishedTrack.answered(session)` returns once the peer on `session` has accepted the track's PUBLISH, and raises `MOQTRequestError` when it was refused or not answered.
- A WebTransport or QUIC connection that closes under a running control task is logged at DEBUG; it showed as ERROR "control task failed". A datagram that closes the session is logged once, by the close line.
- `sub_media` sends Metric Reports only with `--analytics auto`; the default is now `off`, and a catalog asking no longer turns reporting on. Frames, frame size, jitter and playback modelled from object counts, the catalog or the PCR playout model are reported only with `--simulate-player`, which marks the report `net.marzresearch.aiomoqt.simulated`; `pub_media` takes its frame values from the source (below it, only a frame rate its source lacks).
- `pub_media` and `sub_media` Metric Reports follow draft-marzot-moq-client-analytics: set ids are `type:N:key`, N the reporter's session (`session:1`, `inbound-track:1:video`, `subscription:1:REQUEST_ID`), with a new transport id when picoquic starts its counters over on a new path; `session` carries `role` (no `reporter.role`) and the server's `sessionUid`; `congestionWindow`, `frameWidth`, `frameHeight`, and `repairRequestCount` on `subscription`; `inbound-track` counts distinct objects, repeats in `duplicateCount`, and for mpeg2ts the objects passed over as `objectsLost`; aiomoqt's own members carry the prefix `net.marzresearch.aiomoqt.`; `packetsSent` and RTTs before a sample are left out. A reporter keeps its id for the run and its `sequence` goes on across a GOAWAY move; both started over with each session.
- `sub_media --simulate-player` reports `playback` for LOC, CMAF and LOCMAF tracks too, where only an mpeg2ts track played out on its PCR had it: one `playback:1` for the run, its `trackIds` the current session's video and audio tracks, and its state, startup time, buffer, deadline, stalls and objects not rendered from the `--analyze` playout model run on the video track (else the audio), with or without `--analyze`; that video's `inbound-media` gets `framesDecoded`. `--target-latency` sets this model's cushion too. `targetLatency` and `liveLatency` (capture to render) are sent only for wall-clock capture times; the playout cushion, on mpeg2ts too, is `net.marzresearch.aiomoqt.playoutCushion`.
- A `produce()` DATAGRAM track's `out.write(..., end_of_group=True)` sets the object's END_OF_GROUP bit, so a receiver knows the group is complete; it was ignored on datagrams. `pub_media --datagram` audio, one frame a group by default, sets it on every audio datagram.
- aiomoqt-relay sends a group's first object, when it is over 64 KiB, to all subscribers from one buffer; it made a copy for each, which delayed the first frame of a 4K group with many viewers.
- `aiomoqt.agent.mcp.bridge` takes the server command after `--` on early Python 3.12 releases (3.12.3, as Ubuntu 24.04 ships); argparse there refused it once an option had been given.
- `sub_media` started on a relay that is draining goes on at the relay it names, at most three in a row; it stopped with "the peer sent GOAWAY". Not with `--ha`.
- `adaptive_bench` subs mode: `--viewer-session-analytics sub` has each viewer subscribe to the relay's `.session/analytics` (aiomoqt-relay `--session-analytics`), `pub` has each publish its own (for `--collect-session-analytics`) every `--viewer-session-analytics-interval SECONDS` (default 2), and `both` does both, reading the relay's report request (PUBLISH when asked, a longer interval when asked); rows and the `--report` CSV give the reports received and served per second, apart. Off by default.
- Mutual TLS over raw QUIC and WebTransport: `MOQTServer(client_ca=, client_cert_required=)` and `--client-ca`/`--client-auth optional` ask for client certificates, `MOQTClient(client_cert=, client_key=)` and `--client-cert`/`--client-key` present one, and `session.peer_certificate()` gives the peer's. aiomoqt-relay presents its certificate upstream and in its watchdog probe.
- `PublishedTrack.fetch_range()` and `FetchRefused` (`aiomoqt.track`) are public: override `fetch_range()` to decide what a FETCH is served and FETCH_OK's End Location, raising `FetchRefused` to refuse it. An override that raises anything else, or returns a whole-group End Location from d20, is answered with INTERNAL_ERROR; the FETCH went unanswered.
- aiomoqt-relay: `connect_time_us` of a moq-fabric peer, in `GET /moq-fabric` and `status.json`, is the Unix time the session connected, as moq-fabric reports it; it was how long connecting took.
- aiomoqt-relay can be drained while it runs: `POST /drain` on its `--control` socket sends its clients to another relay within a time limit, `DELETE /drain` takes clients again without a restart, and `GET /drain` reports it. `resume()` on a session undoes `drain()`, `MOQTServer.accept_sessions()` undoes `refuse_sessions()`.
- aiomoqt-relay keeps a track whose `--upstream` origin is lost, with no standby to take over: subscribers with a delivery timeout stay and get the track again once an origin is back, for up to 30 s, and those without one are ended with INTERNAL_ERROR. It ended every subscription with TRACK_ENDED, so players following the namespace never subscribed again.
- A session's records of track aliases nothing binds go once no stream has used them for 5 s, and end bounds and malformed marks are kept for at most 64 such aliases; a peer sending each stream under a new alias grew them without limit.
- `sub_media --ts-playout` keeps its delay behind live when it joins a group in progress. The first live data's arrival sets the clock, not when it is played out, which could double the delay in 0.15.0rc5. For 2 to 10 s the clock then follows live: forward as data the join held up catches up, back (a re-buffer) if live stays later than the delay. Late packets go out at once in that time, and count as late. The group's head goes out at once, for a decoder to catch up with. Live waits for the head no longer than the delay or `--playout-deadline`, which no longer cuts it short. A `joined:` status line gives the time to the first byte and key frame.
- `sub_media --analyze` on an mpeg2ts track counts delay and late packets from the first live data also when the group's head came before it; it counted from the head, and showed no late packets.
- `cancel_fetch()` also stops a fill (d20+), by the Request ID of its SUBSCRIBE or REQUEST_UPDATE; the subscription goes on.
- moq_interop_client's publish-namespace-multi-publisher-retention, on a timeout, names the session that stalled, and no longer blames the relay for the NAMESPACE_DONE that closing its own sessions causes.
- `sub_media` goes on when its relay sends GOAWAY, where it stopped: at the New Session URI over the transport in use (raw QUIC or WebTransport), then over the other, then at its own URL. An `https://` address is WebTransport only, and any scheme but that and `moqt://` is refused, in a relay's `--goaway-uri` too. The old relay delivers until the new one does, so no object is lost or repeated when both carry the broadcast. With `--ha` the relay is re-dialed at the same addresses; not with `--fec`.
- `pub_media --reconnect` keeps its transport at a GOAWAY's address, then tries the other, then the URL it was given; it kept to the address as named.
- aiomoqt-relay dials the address an `--upstream` names in GOAWAY at once and moves its tracks there, fetching what the move skipped; it stayed until the session closed and then dialled the same URL. `aiomoqt.utils.url.goaway_urls()` gives the addresses.
- A session drops datagrams that arrive after it has closed, as it does stream data; they were still parsed, delivered as objects, and logged as errors when malformed.
- aiomoqt-relay's PUBLISH_DONE counts only the streams of the subscription it ends: after an earlier one to the track on the same session it counted those too, and the subscriber waited 5 s for them before its track ended.
- aiomoqt-relay's PUBLISH_DONE gives the draft's unknown Stream Count when it ends a subscription while opening a stream for it; the count could be one short, which a subscriber may take as a protocol violation.
- A subgroup stream reset by a publisher or by aiomoqt-relay keeps its header (RESET_STREAM_AT, where the peer supports it): without it the subscriber could not count the stream, and learned of the track's end 5 s late.
- aiomoqt-relay drops nothing of a subscriber with no delivery timeout (MoQT §5.2): one that falls `--max-queue-age` behind (5000 ms), or past 4 MiB with `--max-queue-age 0` or as one of those furthest behind while the send lanes are over `--cache-bytes`, has its streams reset, finished groups still unsent included, and its subscription ended with PUBLISH_DONE TOO_FAR_BEHIND; it lost whole groups before. A subscriber with a delivery timeout is shed as before.
- aiomoqt-relay: while the send lanes are over `--cache-bytes`, only those furthest behind (oldest unsent object first) fall back to 4 MiB, as many as bring the total back under it, instead of every lane; a subscriber keeping up is not cut for a slow one.
- `sub_media --on-done resubscribe` (opt-in): a media track whose subscription is ended with TOO_FAR_BEHIND is subscribed again at the live edge, at once and then 1, 2, 4 ... 30 s apart while it keeps being ended; the gap counts as lost. `SubscribedTrack.resubscribe` does this for any subscription.
- `aiomoqt-relay --upstream-resubscribe` (opt-in): an upstream subscription ended with TOO_FAR_BEHIND that no standby takes over is subscribed again at the live edge; subscribers with a delivery timeout keep their subscriptions across the gap, those without one are ended with TOO_FAR_BEHIND.
- A FETCH cancelled (FETCH_CANCEL, or STOP_SENDING on its stream) while its stream waits for room ends `serve_fetch()` at once, with aiopquic 0.8.0 on raw QUIC; it waited for the peer to acknowledge the reset. A writer waiting on `tx_max_inflight_bytes` also stops when the peer has stopped its stream.
- aiomoqt-relay: a fill or draft 18 joining FETCH ranked before live gives way once live has waited 3/4 of the subscription's budget (delivery timeout, else `--max-queue-age`), and ends at its first object older than it.
- SUBSCRIBER_PRIORITY in FILL_PARAMETERS ranks the fill (rule 1), at aiomoqt-relay and at publishers.
- `aiomoqt.moq_fabric` also speaks `moq-fabric-02`, chosen per peer, so one fabric can mix it with `moq-fabric-01` and `moq-fabric`. A transit node forwards node channels; a channel to a node that serves none, as aiomoqt-relay, is stopped at once.
- moq-fabric: aiomoqt-relay's subscribers get the end-of-group and first-object flags a publisher on another node wrote in its subgroup headers; both were dropped.
- moq-fabric: aiomoqt-relay answers a FETCH that only the fabric could serve with NOT_SUPPORTED; it failed with "relay error" and a traceback. A range the relay holds is served as before.
- moq-fabric: aiomoqt-relay ends the streams it has open to a peer when the last subscriber there leaves. The peer kept them open for the life of the session, and once its stream limit was used up, no track reached it any more.
- moq-fabric: a track that a node reports as ended, with an END_OF_TRACK object in group 2^62-1, ends for aiomoqt-relay's subscribers with PUBLISH_DONE TRACK_ENDED once its subgroups are done, unless another node announces it too. The relay passed that object on as data, and then dropped everything the track sent later.
- moq-fabric: a withdraw of an announce that aiomoqt originates sets ANNOUNCE_INFO flags bit 1 (origin withdraw, moq-fabric#76), so relays drop every copy of it, also those passed round a loop; one a relay sends after losing the route stays unmarked. Transit nodes pass the flags on unchanged.
- moq-fabric: a peer that sets no delivery timeout and falls `--max-queue-age` behind goes on from the next group; aiomoqt-relay stopped sending it the track for good, with no word to it.
- moq-fabric: where peers form a loop, a subscriber that leaves is forgotten at once; a node could keep it listed, and aiomoqt-relay kept the track running, until the peer session closed.
- `aiomoqt.moq_fabric` carries the moq-fabric scope ID (ALPN `moq-fabric-01`) and still peers with 0.1.3 (`moq-fabric`) in scope 0; aiomoqt-relay's clients are all in scope 0.
- A refused FETCH (drafts 16 and 18) no longer leaves its completion pending: `await_fetch_done()` returns False at once instead of waiting out its timeout, and the session keeps no entry for it.
- `sub_media --ha` goes on through another relay when one refuses the catalog or a media track, also at start, where it exited 2: the catalog is joined through every relay and the first copy kept, and a refusal exits 2 only when nothing arrives within the setup timeout, naming each relay's refusal. `--ha` asks a refusing relay again on its session (0.5 s, doubling to 5 s) instead of re-dialing it. `MediaSubscriber.follow_catalog()` takes the relay key in place of `retry_s`.
- `sub_media` adds its "no publisher on '<namespace>'?" hint to a refused start only for DOES_NOT_EXIST; any other refusal is printed as the peer sent it.
- aiomoqt-relay dashboard: the version badge (now `v<version>`, its hover text adding fanout on or off) and a platform detail button sit on the title row beside the gauges; "A Marz Research Project" moves to the footer, on the front page too.
- `sub_media --ha` goes on when the publisher behind the relays restarts and numbers its groups from 0 again: from a relay's new subscription that starts below the groups kept while no other relay carries the track, or once the relays have sent only such groups for a group's time. Before, everything below the old group numbers was dropped as a stale copy. A relay that ends the track (TRACK_ENDED, as aiomoqt-relay does) still ends the run.
- `sub_media -Q/-W` goes on when the publisher process restarts and numbers its groups from 0 again; it delivered nothing until the new group numbers passed the old ones, and `--ts-playout` counted the new packets late. A track the restarted publisher does not publish yet (`pub_media --msfts` before its PSI) is asked for again while its session is up; it was refused once and never came. `MediaFeeds` and `MsftsFeeds` take `publisher_restarts` and `retry_refused`.
- aiomoqt-relay starts a subscription after the Largest its SUBSCRIBE_OK reports, also on a track it held nothing of: Next Object (drafts 20 and 22, a fill in it or added by REQUEST_UPDATE ending there), Next Group Start and Largest Object (drafts 16 and 18). A fill repeated the group's head, a joining FETCH's objects came on the subscription too, and Next Group Start began at group 0.
- A fill keeps its subscription's OBJECT_DELIVERY_TIMEOUT (drafts 20 and 22), from aiomoqt-relay and from publishers: an object that arrived longer ago is not sent, and the fill stream is reset with DELIVERY_TIMEOUT. `serve_fetch()` and `serve_fill()` take `delivery_timeout_ms`.
- Fills and joining FETCHes go among their subscription's live streams by d22 §5.1.2 rules 3 and 4, from aiomoqt-relay and from publishers under `stream_scheduling="chain"` (the default): a fill's objects of a group go before live objects of that group, and an ascending fill under an ascending subscription goes before live; a draft 18 joining FETCH at the subscription's priority is ordered the same way. Fill streams move with their subscription's priority, and a fill that names no group order takes the publisher's default.
- `pub_media` reports a refused announcement at once and stops on Ctrl-C while the stdin or FIFO it publishes from is silent; both waited for the input's next bytes.
- adaptive_bench `--join-burst 25,50,100` measures one burst of each size: the delay it adds for the viewers already watching, and the joiners' time to a key frame. `--join-cached`: joiners also ask for the current group's cached media.
- `aiomoqt-relay --otlp` presents a client certificate to an `https` collector that requires one (mutual TLS), from `OTEL_EXPORTER_OTLP_CLIENT_CERTIFICATE` and `OTEL_EXPORTER_OTLP_CLIENT_KEY`.
- `aiomoqt-relay --otlp [URL]` sends its log, and an event for each session and request with result and latency, to an OpenTelemetry collector (OTLP/HTTP JSON, no new dependency). Off by default; client addresses are cut to their network and `session_uid` left out unless asked for. See `docs/otlp.md`.
- `aiomoqt-relay --otlp` sends a Metric Report (draft-marzot-moq-relay-analytics) every `--otlp-stats-interval` seconds: the relay, its tracks and links, and each session with its subscriptions, as `moq.metric_report` records in scope `moq.analytics`, the report's JSON as body, in parts of at most 256 KiB that keep each session's sets together. A session or subscription that ends is reported once more with `ended`. `relay.schema` is `aiomoqt.v3`.
- Experimental, d18+: `aiomoqt-relay --collect-session-analytics` (needs `--otlp` or `--records-file`) hands on each client session's `.session/analytics` reports as received, with `--otlp` one `moq.metric_report` record each (`report.relay` false, `relay.session.id`). Off by default.
- Experimental: `aiomoqt-relay --session-analytics` with `--collect-session-analytics` follows each client's `reportRequest`: the sets its `metricSets` names, its `reportInterval` when longer, `{}` back to the default.
- Experimental: aiomoqt-relay analytics steps down while the relay is overloaded (loop lag, CPU, network thread lateness, delivery losses or stalls), and back once all are healthy: `--session-analytics` reports slower, then minimal; clients' reports asked for 4x apart, then paused (REQUEST_UPDATE Forward State 0); `--otlp` Metric Reports slower, then without per-session sets. One INFO line per change, naming what tripped it; the level is `analytics_level` in `status.json`, with `analytics_trips`, and `net.marzresearch.aiomoqt.analyticsLevel` in the Metric Report. See `docs/session-analytics.md`.
- aiomoqt-relay walks its tracks, lanes and sessions once every 2 s into one telemetry sample, sliced, and builds `status.json`, `sessions.json`, the `--otlp` Metric Reports, the `.session/analytics` subscription sets and the analytics guard's inputs from it, where each walked the relay itself; reports carry the latest sample's values. The guard's delivery inputs (drops, shed bytes, stalls) no longer need `--status-dir`.
- `.session/analytics` and `.session/metrics` reports of all of a server's, or a client's, sessions are sent from one task, not a timer per session; each session's interval, spread and pause behaviour are unchanged.
- aiomoqt-relay counts the objects and payload bytes it sends each subscription, always and through fanout too: `objectsSent` and `bytesSent` are in every report's subscription and outbound-track sets, status objects aside; they were sent only with `--trace-subscribers`, whose GET /sessions and status counts no longer include End of Group markers. Objects a lane dropped and expired stay in its track's and the relay's `objectsDropped` and `objectsExpired` after the lane ends.
- `SubscribedTrack.wait_closed()` and `sub_media` wait for the objects still on their way when PUBLISH_DONE or End of Track arrives, at most 5 s; a track's last objects could be lost after packet loss. `on_done` is still called at once, before `end` is set if data is outstanding. A fill whose stream opens after PUBLISH_DONE is no longer refused.
- aiomoqt-relay no longer loses objects where a joining FETCH and the subscription meet (drafts 16 and 18), and answers a FETCH or fill with objects that arrived just after it asked for a pause from its cache.
- moq-fabric: aiomoqt-relay in the middle of a path withdraws a set 2 s after its last use, so that the next relay keeps the last object of a group when the path moves.
- aiomoqt-relay `--catalog-probe` follows, with no viewer, only the catalogs of broadcasts announced or published to this relay: any other, as one that came over moq-fabric or from an `--upstream` relay, is paused after `--pause-after`. It stayed subscribed, also after its publisher had gone.
- aiomoqt-relay: a catalog published only once reaches a viewer who joins after `--pause-after` paused it; the relay held its copy back.
- aiomoqt-relay no longer passes on or caches an upstream FETCH that stalled, was reset or was refused as complete: it asks the next source for the rest, else sends what it has and marks the rest as unknown (End of Unknown Range).
- Experimental, d18+: `aiomoqt-relay --session-analytics` serves each session a `.session/analytics` track with JSON reports about that session only. See `docs/session-analytics.md`.
- `aiomoqt-relay --session-analytics` reports take the drafts' form: reporter `{id, relay: true}` with the relay's reporter id, set ids `session:N`, `transport:N`, `subscription:N:REQUEST_ID`, and the drafts' member names (`congestionWindow`, `paused`). They come every 2 s (`--session-analytics-interval`) and hold the session set with its `sessionUid` alone unless `--session-analytics-sets full` adds the transport and subscription sets, with the members `--otlp` reports carry; `--session-analytics-delivery datagram` sends a report that fits a datagram as one. `MOQTPeer.session_analytics` takes a `SessionAnalytics`.
- aiomoqt-relay sends each session a random 64-bit ID in its SETUP, drafts 18 and later (Setup Option SESSION_UID, provisional; `session.session_uid` on the client) and records it in a private `sessions.json` in `--status-dir`.
- `sub_media` on an mpeg2ts track that was paused starts at the group the publisher resumes at, not a deadline later (which `--ts-playout` kept for the whole run), and drops the join's fetched objects of an older group.
- Session log lines and close reasons call the other end "client" or "server", by who connected, instead of "peer".
- Logs leave out the query of a session's path, where a connect URL can carry a token; raw QUIC sessions logged it at INFO.
- aiomoqt-relay's `--status-dir` gives each namespace and track an `origin_session`, the `id` of its publisher's session in `sessions`, or null.
- `cancel_fetch()` works after `await_fetch_done()` timed out before the data stream opened; expired repairs were still sent in full.
- `sub_media --playout-deadline`: after a reset slice of an mpeg2ts track, the objects behind it wait until due, as behind any other gap; a slice that was only delayed was dropped. Without a deadline the order still goes on at once.
- `--arrival-log` also has a line per mpeg2ts object as it is received, before ordering, and as it is output or discarded, with the reason (`aiomoqt.media.tsplayout.ObjectLog`, `MediaSubscriber.object_log`); its PCR lines are unchanged.
- `A2aAgent.subscribe_to_task()` no longer yields an update the Task it just yielded already holds, when the subscription starts between the two.
- Experimental: Reed-Solomon FEC repair tracks for MSFTS (draft-ramadan-moq-fec-core-01, object carriage): `pub_media --fec-repair M --fec-block N` sends M repair objects per N-object block as datagrams on `<name>/repair`, listed in the catalog; `sub_media --fec` rebuilds lost objects from them (`src` "fec", `rebuilt`). `aiomoqt.media.fec`.
- `sub_media --playout-deadline MS` sets the receiver playout deadline apart from `--delivery-timeout`, the DELIVERY_TIMEOUT sent to the publisher; it defaults to `--delivery-timeout`. `MediaSubscriber`, `MediaFeeds` and `MsftsFeeds` take `playout_deadline_ms` beside `delivery_timeout_ms`.
- `sub_media`'s mpeg2ts status line adds the objects passed over, the groups cut short and the streams reset (`MediaOrder.skipped_objects`, `short_groups`; `MsftsTrackSubscriber.resets`), and every end-of-run status line prints before the session closes.
- `pub_media --msfts` delivers from the first TS packet: it sets up its sessions before reading the input, PUBLISHes with Forward State 1, holds the open group until a peer forwards (up to `--delivery-timeout`, else 2 s), and leads the first object with the packets before the first random access point (`TsPackager(lead=True)`). `--msfts-track NAME` names the track and PUBLISHes it before the PSI arrives.
- `pub_media --msfts --pub-ns` announces as soon as it connects and accepts the catalog subscription before the PAT and PMT arrive; `MediaPublisher.expect_catalog()` and `FanoutPublisher.expect_catalog()` do the same for other publishers.
- `sub_media` on an mpeg2ts track joins at the head of the open group: FILL_PARAMETERS on d20+, a joining FETCH on d16/d18 (`MsftsTrackSubscriber(fill=True)`, `filled`, `fill_late`); objects that arrive before its TS lane starts are no longer dropped.
- The `abr` extra takes cymedia 0.1.4 or later: in realtime mode a rung keeps its first group, where most NVENC rungs lost it at every start.
- `pub_media` LOC and CMAF audio defaults to 10 frames per group (was 1), so each subscriber opens a tenth of the subgroup streams; `--audio-frames-per-group 1` restores one frame per group. LOCMAF (~1 s) and `-D` audio (1) are unchanged.
- Requires aiopquic 0.8.0rc8 or later: a peer can no longer make a connection use freed memory by repeating NEW_CONNECTION_ID, an HTTP/3 or WebTransport server frees a reset stream's state at once, and a client's FIN alone on the WebTransport CONNECT stream ends its session; before 0.8.0rc7 late ACK-only packets counted as lost (a publisher session's `packetsLost`) and `transport` sets lacked the packet counts; before 0.8.0rc5 a relay can crash as sessions come and go, and before 0.8.0rc4 streams reset on a lossy path use up the receiver's stream and data limits, and delivery stops.
- `sub_bench --rendezvous-timeout SECONDS` (d18+, with `-T`) sends RENDEZVOUS_TIMEOUT on its SUBSCRIBE, so a relay holds it for a publisher not yet there; `cli.add_rendezvous()` in the shared grid.
- aiomoqt-relay's warning that the send lanes are over `--cache-bytes`, and `--status-dir`'s platform `streams`, show aiopquic's unreleased streams and undrained RX events (null on an aiopquic without the counters).
- MSF catalogs are draft-ietf-moq-msf-02 (`"version": "draft-02"`) by default; `--msf-version draft-01` on `pub_media`, `abr_ingest` and `moq-interop-client` publishes msf-01. Both versions are read.
- MSF-02 catalog fields are typed `CatalogTrack` attributes: `packagingMetadata` (`params`, `set_param()`, `parse_packaging_metadata()`), `connectionURI` (msf-01's `connectionUri` read too), `authInfo`, `accessibleWindowTime`, `keyframeSpacing`, and the encryption fields, carried only. `pub_media --video-subgroups object` / `--audio-subgroups object` signal `streamMapping=object` (msf-02 §4.1.1).
- MSF-02 delta catalogs carry `generatedAt` and `deltaUpdate` only (`Catalog.delta()` sets `generatedAt`); `MediaSubscriber` applies one with other root fields and warns once per catalog track. `validate()` checks the msf-02 per-role required fields and event timeline rules.
- LOCMAF is version 0.4 (draft-einarsson-moq-locmaf-02) by default, signaled as `packagingMetadata: "version=0.4"`; `pub_media --locmaf-version 0.3` publishes locmaf-01 (`locmafVersion`). Subscribers decode each track by the version its catalog entry signals in either form. 0.4 restores the mfhd sequence number (fields 18 and 20), rebuilds a video track without an edit list with version 1 truns, and drops boxes after a chunk's last mdat.
- LOCMAF 0.3 carries composition offsets up to 2^32-1 in a chunk with no negative offset, as a version 0 trun does (locmaf-01 §15.6); 0.4 keeps them 32-bit signed (locmaf-02 §15.6).
- `aiomoqt.media.timeline`: `event_record()` writes msf-02's `T`/`L`/`M` event index keys (msf-01's `t`/`l`/`m` with `version="draft-01"`), `event_index()` reads both, `event_timeline_track()` builds the catalog entry.
- `sub_media --delivery-timeout MS` also sets a receiver deadline, as SRT's TSBPD does: each mpeg2ts object is due its media time (its PCR, on the `--ts-playout`/`--analyze` playout clock when there is one) plus MS, and each LOC object held behind an `--ha` repair its LOC TIMESTAMP plus MS (objects with neither, their arrival). A gap is skipped once an object behind it is due, every gap then due in one step; objects before the join count as `early`, not late; `--repair`'s RTT gate counts to the same deadline. Without it the 0.5 s hold is unchanged. `aiomoqt.media.order` (`MediaOrder`, `MediaClock`; `PacketOrder` is `MediaOrder`).
- `--repair` asks only for what can still arrive in time: not after a DELIVERY_TIMEOUT reset, nor when the time before the order passes the gap is within the session's smoothed RTT (`repairs_skipped`). An mpeg2ts track's later live groups wait for a repair only within their own hold, which repaired Objects do not extend; one the order has passed is dropped (`repairs_late`); `--analyze` repair blocks gain `skipped` and `late`. Repair state is keyed by session and Request ID, so a completion across an HA switch is neither lost nor a KeyError; LOC repairs go one priority below live and are cancelled when expired.
- Publishers band a session's FETCH data streams below all of its live ones (`hold_subscriber_priority(fetch=True)`, `band_table(fetch=True)`), and reset a cancelled FETCH's data stream (FETCH_CANCEL, its request stream ended, or STOP_SENDING on the data stream) even once all of it is written, so what the transport still holds is not sent; a STOP_SENDING also stops a published track's FETCH producer. `--arrival-log` lines gain `src` (`live` or `fetch`) and `rx_ns`, the object's network arrival; `LocFrame.rx_ns` and `src`.
- `session.cancel_fetch(request_id)` cancels a FETCH this end sent (FETCH_CANCEL at d16, its request stream reset from d18) and stops its data stream; an mpeg2ts `--repair` FETCH not done by its deadline is cancelled, and is sent one subscriber priority below the subscription instead of ahead of it.
- Experimental, d18+: `session_metrics=True` (`MOQTClient`, `MOQTServer`; `--session-metrics` on `pub_media` and `sub_media`) serves each end's view of a direct session once a second on the provisional `.session/metrics` track; `session.subscribe_peer_metrics()`, `set_metrics_source()`, `metrics_snapshot()`. See `docs/session-metrics.md`.
- aiomoqt-relay with several `--upstream` origins keeps a paused standby (Forward State 0) of each track on the other origins and moves the track to the first, in the order listed, when its origin closes, sends GOAWAY, or goes silent past a group's time while the standby has newer objects, FETCHing the objects in between onto the same subscriptions; it kept the lost origin's subscription and subscribers stalled with no PUBLISH_DONE. Dialled origins use a 3 s QUIC idle timeout and 1 s keep-alive (`MOQTClient(idle_timeout=)`). A stale track the relay drops sends PUBLISH_DONE first.
- `sub_media --ha` repairs the whole groups a LOC, CMAF or LOCMAF track skips when a relay switch lands partway into a group; it FETCHed only that group's head.
- aiomoqt-relay no longer loses an object a new standby delivers while its gap FETCH runs; the next object on the same stream overwrote it.
- `--auth-token-file PATH` on every tool that takes `--auth-key`: presents an issued token (raw, `base64:` or `hex:`) in SETUP, read again at each connect; client side only (`TokenFileAuth`). aiomoqt-relay presents it to its `--upstream` origins.
- `moq-interop-client` runs the runner's MPEG-TS scenarios (`ts-carriage-integrity`, `ts-late-subscriber`, `ts-clock-step`, `ts-multi-program`, `ts-publisher-restart`): MSF mpeg2ts through the relay, graded by the runner's `check-ts.py`; the Docker target `interop-ts` carries ffmpeg, TSDuck, the checker and its fixtures. `aiomoqt.media.tspacer` reads a TS file paced to its PCR.
- `--idle-timeout SECONDS` on every tool with `--keepalive` (`pub_media`, `sub_media`, the benches): the QUIC idle timeout, negotiated as the smaller of both ends'; picoquic caps its retransmit backoff at idle/16, so a shorter one resumes delivery sooner after an outage. `--keepalive` then defaults to a third of it.
- `sub_media --delivery-timeout MS` asks the publisher for OBJECT_ and SUBGROUP_DELIVERY_TIMEOUT (d16: DELIVERY_TIMEOUT) in every media track SUBSCRIBE, so it resets a subgroup MS late instead of delivering it; `MediaSubscriber(delivery_timeout_ms=)`, `MediaFeeds` and `MsftsFeeds` too.
- `sub_media -Q/-W` takes back a publisher whose session closed: the next session to announce `-N` (`pub_media --reconnect`) gets the tracks subscribed again and the run goes on, with a status line per reconnect and their count at exit and in mpeg2ts `--analyze` rows' `reconnects`; a closed publisher session ended the run.
- `moq-interop-client`'s moq-test-* cases set up the publisher's session before the SUBSCRIBE, so a slow handshake no longer runs out the relay's rendezvous wait.
- `pub_media --analytics` sends Metric Reports (draft-marzot-moq-client-analytics, JSON draft-00) on an analytics track PUBLISHed on its session and asks subscribers for theirs with a `publishTracks` entry in every catalog it publishes: track `analytics` under `<namespace>/analytics/%reporterId%`, set by `--analytics-namespace`, `--analytics-track`, `--analytics-interval` and `--analytics-sets` (the sets asked for); `--analytics-collector URI` sets its `connectionURI`, else subscribers report on their own session. `sub_media --analytics auto` follows that request, to a `connectionURI` on the relay's host or one `--analytics-allow` names, presenting `authInfo.cat`. Reports wait while the peer holds Forward State 0. `aiomoqt.media.analytics`.
- `pub_media --ts --msfts` carries 192-octet M2TS source packets unchanged, the size taken from the input, as `mpeg2tsPacketSize: 192` with an opaque prefix; `sub_media` reads them after the prefix and writes them whole (msfts-02 §6.3, §6.10).
- `pub_media --msfts` counts a source PCR step on the PCR PID (back, over 1 s ahead, or flagged; not a wrap) and logs it once at INFO with the track and Location; the packets pass unchanged (msfts-02 §5.4). `--stats` lines and `--stats-json` tracks carry `pcr_steps`.
- Experimental: `pub_media --msfts --msfts-subgroup-ms MS` (default 0, off) starts a new subgroup, on its own stream, every MS of PCR time within a group, its Subgroup ID its first Object ID; a delivery timeout then resets one subgroup, not the rest of the group, and `sub_media` orders, repairs and merges (`--ha`) per subgroup. Avoid values of a few ms together with a delivery timeout: after an outage, delivery may not resume.
- `pub_media --msfts` names the PMT's SCTE-35 PID in `mpeg2tsScte35Pid` on a single-program track (msfts-02 §6.11).
- `pub_media --msfts` opens a group with only the PSI (PAT, CAT, PMTs) right before its random access point, or with the random access point itself; SI, null and adaptation-only packets before it stay in the previous group.
- `sub_media --ts-out` writes the catalog's PAT and PMT first when the first object has no PAT ahead of its media (msfts-02 §5.2), and its `--analyze` model takes the PMT from them.
- `pub_media --initial-group-id N` sets the first Group ID of every media track and its media timeline, so a restarted publisher numbers on above the groups a relay still holds.
- `pub_media` numbers catalog groups from the wall clock in milliseconds, the same on every relay; they counted from 0, below the groups of an earlier run.
- `pub_media` ends a clean run (signal, `-t`, end of source) with an independent catalog carrying `isComplete` and no tracks, in its own group, before End of Track (msf-01 §11.3); `Catalog.closing()`.
- `sub_media` ends with exit 0 on a catalog with `isComplete` once the tracks' data has drained, also under `--ha`; `MediaSubscriber` keeps the tracks of the catalog it ends.
- `pub_media --ts srt://HOST:PORT[?mode=listener]` reads SRT directly, for MSFTS and the demuxed tracks, through cymedia's `RawSource` (new `srt` extra: `pip install 'aiomoqt[srt]'`); an input that ends is reopened, a listener waiting for the next caller and a caller retrying from 1 s, doubling to 30 s.
- `aiomoqt.moq_fabric` speaks moq-fabric 0.1.3: ANNOUNCE_INFO carries the publisher's MoQT draft as an `encoding` byte after `flags` (16, 18, 22 or 23; `AnnounceInfo.encoding`, default 18), and one without it, or with another value, is rejected as malformed. Peers on moq-fabric 0.1.3 rejected our announces; announces from peers on earlier versions are now rejected here.
- moq-fabric objects are framed in the draft their announce names: d16, d18 or d22, with 23 framed as d22 (at d16 the inner track alias is the fullname hash cut to 62 bits). `FabricNode.announce(encoding=)` and `publish(encoding=)` choose it, and a track's objects go out in the encoding the node announced it or its namespace in; received objects are decoded in the encoding of the track's announce, else of the longest namespace announce covering it, else 18. A source keeps the first encoding stored for a name: a later announce of it in another draft is ignored (`announce()` returns None). `FabricHop` takes the track's draft; moq-fabric-probe and moq-fabric-bench take `--encoding` (default 18).
- A moq-fabric namespace and its empty-named track, which share a hash, are each kept, delivered and withdrawn: `FabricNode.announce(track=True)` and `withdraw_announce(track=)` name the track, announces are keyed by `AnnounceInfo.key` (hash, source, kind), and a peer that joins later gets the track before the namespace, both in the first encoding stored.
- aiomoqt-relay announces each local PUBLISH_NAMESPACE and PUBLISH into the fabric with its publisher's MoQT draft as the encoding (d20 as 18) and frames the objects it serves to fabric subscribers in that draft; tracks from the fabric reach its subscribers on any draft it serves. `GET /moq-fabric` and the fabric log lines show each announce's encoding.
- A fabric session that closes ends its open decoded streams for their sinks (`on_stream_end(..., "closed")`, a relay subscriber's subgroup); they were dropped without an end.
- aiomoqt-relay sends each object once, on one path, when a moq-fabric route changes, and loses none: subgroups that have begun finish under the node sets (SNS) they began with, later ones open under new sets, and a replaced set is withdrawn 2 s after its last stream. A fabric subgroup stream reset while other peers are up ends the subgroup only if no other copy follows within 1 s.
- aiomoqt-relay keeps a subgroup open when the fabric session carrying it closes, for up to 1 s, and takes it on from another session that continues it: removing or restarting a direct peer, or an on-path node stopping, lost the rest of the group in flight (about 1 s of video).
- aiomoqt-relay keeps its subscribers' fabric tracks while the announcing node is unreachable and resumes them on the same subscriptions when a path returns; it ended them 3 s after the loss. The 3 s end stays for an announce withdrawn by a reachable node, including one that comes back without it.
- aiomoqt-relay's `GET /moq-fabric` adds session ids, closed sessions with their reasons, objects sent and received per session, each track's feeding session and the fabric sessions serving it, and each announce's sessions and grace state; peer rows take moq-fabric's metric meanings (`metric` configured, 0 unset; `node_metric` advertised by this node; `remote_metric` the peer's latest), transit rows count streams and bytes per hash, and both bodies carry `start_unix_ns`; `GET /moq-fabric/events?since=N` pages the node's event log, which now numbers events (`event_seq`), keeps the latest 10,000 (`FabricNode(event_ring=)`, `events_since()`, `record()`) and records forwarded SNS, feed and subscriber moves, metric changes and peer operations.
- aiomoqt-relay `--peer-idle-timeout SECONDS` sets its moq-fabric sessions' QUIC idle timeout (default 20 s), with a keep-alive of the lower of 1 s and a third of it; `--idle-timeout` still sets only its MoQT listeners.
- aiomoqt-relay offers a track the fabric announces by name to SUBSCRIBE_TRACKS subscribers (and d16 publish fan-out) with a PUBLISH, as it does a local PUBLISH; they learned only its namespace.
- `FabricNode.publish`, `pull` and `subscribe` take an empty track name, which moq-fabric allows (`publish` announces it as a track), so aiomoqt-relay carries empty-named tracks across the fabric both ways; they raised `ValueError`.
- aiomoqt-relay's `POST /moq-fabric/peer?op=add` refuses a URL host (400) and a peer already dialed (409). `FabricNode.add_peer` returns False for a peer already dialed, changing nothing, and a peer added on a host it has accepted a session from is dialed only once that session closes, as moq-fabric does; it dialed both.
- moq-fabric peer sessions use moq-fabric's transport parameters: 20 s idle timeout, 1 s keep-alive, 2048 bidirectional and 4096 unidirectional streams, 1 MiB per stream and 16 MiB per connection; they used a 5 s idle timeout, a 1.5 s keep-alive, 512 streams each way and 16 MiB per stream. moq-fabric-probe's `--keepalive` defaults to 1 s.
- Alpha, experimental: `aiomoqt.agent.a2a`, A2A over MoQT on the A2A binding of draft-nandakumar-agentproto-pace §8.5 (-02 is current; the sections aiomoqt implements are unchanged from -01), on d20 and d22, without PACE's dialog layer: `A2aAgent` sends and serves SendMessage, SendStreamingMessage (ended by PUBLISH_DONE) and CancelTask, GetTask by FETCH and SubscribeToTask by SUBSCRIBE with a fill; `examples/a2a_example.py`. No other implementation exists to interoperate with; no API stability promise.
- Experimental: `aiomoqt.agent.mcp`, MCP over MoQT (draft-jennings-agentproto-mcp-over-moqt-01, standalone mode, d20 and d22): `McpMoqtServer`, `McpMoqtClient`, and the stdio bridges `aiomoqt-mcp-bridge` and `aiomoqt-mcp-connect`. No API stability promise.
- `session.register_publish_route(prefix, handler)` hands the peer's PUBLISHes under a namespace prefix to a handler instead of the `await_publish()` queue.
- A PUBLISH_SKIPPED answering `subscribe_tracks()` is followed by an explicit SUBSCRIBE to that track with the request's parameters, or by `subscribe_tracks(on_skipped=)`; it was only logged.
- `AgentSession.reader()` raises `AgentError` on a refused SUBSCRIBE, as `fetch()` and `Writer.start()` do on a refused FETCH or PUBLISH_NAMESPACE; it raised `MOQTRequestError`. `AgentError` gains `code` and `reason`, set from the request error.
- `aiomoqt/examples/agent_example.py`: an `aiomoqt.agent` writer and bounded reader over one loopback connection, specs from JSON.
- `sub_media --ha failover` starts on the first relay listed if it is up within 2 s, and drops an active relay that delivers no object within 3 s of its SUBSCRIBE_OK; it started on the first relay to connect, and a relay that accepted the subscription but sent nothing was kept for the setup timeout.
- `sub_media --ha` also carries LOC, CMAF and LOCMAF tracks (`--out`, `--pipe`, `--frame-log`, `--analyze`), FETCHing what failover skips with `--repair`, and takes the catalog through every relay up (`MediaFeeds`, `MediaSubscriber.follow_catalog()`).
- `sub_media URL URL [URL ...] --ha merge|failover` takes one mpeg2ts track through two or more relays as one output: merge subscribes through every relay and keeps the first copy of each Object; failover subscribes through one, keeps the others standing by in the order given, and on losing it (session closed, GOAWAY, or no Object for a group's time) switches and FETCHes what it missed. A lost relay is re-dialed and rejoins; `--keepalive` defaults to 10 s so idle standbys are not closed. `--analyze` rows gain `ha` (per relay: url, up, role, objects, copies, lag_ms; switches; repair) and count rejoins in `reconnects`. `MsftsFeeds`, `MediaSubscriber(feeds=)`; `cli.add_optional_endpoints`.
- With `--repair`, an mpeg2ts subscriber FETCHes the objects its order has waited half of `hold_s` for before skipping past them, and no longer releases a later group ahead of one still being repaired. `MsftsTrackSubscriber.repair_sources` gives other sessions to try when a FETCH is refused, cut short or empty; with `--ha` they are the other live relays, for a group one relay never had.
- `MediaPublisher` (`pub_media`, `abr_ingest`) refuses a SUBSCRIBE or FETCH outside its own namespace with DOES_NOT_EXIST. A relay routes requests for `<ns>/x` to the announcer of `<ns>` by prefix match (§2.4.2); it served them from its own track of that name, and pausing that subscription paused its broadcast for every subscriber.
- `sub_media --analyze` and `--ts-playout`: a forward PCR jump over objects known to be missing is lost media unless it puts the media more than 1 s ahead of the wall clock since the first PCR; after a stall and a catch-up burst it was rebased as a discontinuity, and every later packet scored late. A buffer late for 10 s with no packet on time re-buffers from the next object, as a player re-syncs; intervals count `rebuffers` per buffer.
- aiomoqt-relay: a FETCH or fill its cache covers only in part also gets the objects the cache lacks inside the range, FETCHed from upstream and cached; with no upstream answer it gets the cached part, as before.
- aiomoqt-relay, d20 and d22: a FETCH for a track it has not cached goes upstream as the range resolved against its Largest Location (Relative Start and Next Object were sent as group 0, and an open-ended Absolute Start failed with INTERNAL_ERROR), and only Objects inside that range are served. A PUBLISH not yet answered counts toward the Largest Location, so SUBSCRIBE_OK, TRACK_STATUS_OK and fills report and find its content.
- aiomoqt-relay restarts a track whose publisher restarts without PUBLISH_DONE: once that publisher, sending groups below those the relay still tells copies apart in, is the only one sending (publishers silent past a group's time are passed over), the track ends for its subscribers with PUBLISH_DONE and is served afresh, active status kept. With two live publishers, the one sending the higher groups keeps the track. Every object the restarted publisher sent was dropped as a copy, and an active track stalled for good.
- aiomoqt-relay serves a FETCH in bands below every live band on the subscriber's session.
- aiomoqt-relay stops serving a FETCH the subscriber cancels (FETCH_CANCEL, its request stream terminated, or STOP_SENDING on its data stream): it cancels its upstream FETCH for it, and a write waiting on the stream's budget returns at once.
- aiomoqt-relay closes, resets, expires and drops a subscriber's streams through that subscriber's own stream index; it scanned every subscriber's streams each time, so subscribers leaving a popular track cost time quadratic in their number.
- aiomoqt-relay delivers the last object of a subscriber's first group when its own upstream subscription started mid-group and the publisher has no history to fetch; the stream was reset right after that object, which discarded it.
- aiomoqt-relay `--fanout` forms fanouts when a group's End of Group marker or bare FIN arrives with the next group's first object, as publishers send them; the previous group's end held each subscriber's lane, so most groups went out per subscriber.
- aiomoqt-relay `--fanout` leaves a track with fewer viewers than a fanout needs on the lanes path: its group ends go out as with fanout off.
- aiomoqt-relay with `--fanout` starts each object's per-subscriber writes at a rotating subscriber on a fanout track, so none is always written last; a subscriber that went late or was shed joins no fanout within its deadline, and one-object subgroups (LOC audio) skip the fanout candidate checks.
- aiomoqt-relay `--fanout`: a subscriber whose transport ring is full keeps to its send lane for its deadline, as one that went late or was shed; the log says when `--cache-bytes` or `--max-queue-age 0` keeps subscribers out of fanouts.
- aiomoqt-relay: a publisher joining or rejoining partway into a subgroup, ahead of the one serving the track, serves from its next subgroup instead of leaving a hole there. status.json tracks carry `feeds` (per publisher: objects taken, copies dropped, lag behind the first copy), as does the PUBLISH_DONE line.
- `pub_media --msfts-packets N` above 7 holds a partial object up to N packets' time at the mux rate plus the longest recent arrival gap, so steady and frame-paced feeds send full objects.
- `FanoutPublisher` numbers catalog groups once for all relays, so each group holds the same object on every relay; a delta goes out as a new independent catalog.
- `pub_media --stats` and `--stats-json` report the objects and bytes sent to each relay, counted across reconnects.
- aiomoqt-relay keeps its per-group records bounded on a track whose every object is too large for its cache share, as with a small `--cache-bytes` and long CMAF fragments that end in a bare FIN; they grew with every group.
- Experimental: `MOQTSession.set_congestion_control_algorithm(name, options=None)` switches a live session's connection to another congestion control, starting from the previous window; needs aiopquic with `set_congestion_control_algorithm`.
- aiomoqt-relay `--active-tracks NS[,TRACK]` (repeatable; `active-tracks` in `--config`) keeps matching tracks flowing upstream, and cached, with no subscriber until their publisher ends them: `--pause-after` never pauses them, and one PUBLISHed with FORWARD 0 waits for its first forwarding subscriber. In NS `*` matches one field and a final `**` any remaining ones; TRACK is a glob (empty: every track). status.json tracks carry `active`.
- moq_interop_client's moq-test-* cases put the MoQT Test tuple under a per-run prefix (`moq-test/<case>/<run id>`), so another `moq-test-00` publisher on a shared relay cannot answer them; a payload mismatch shows the first bytes received.
- A data stream that makes aiomoqt close the session with PROTOCOL_VIOLATION logs, at WARNING, the stream offset and first bytes of the failing message; FETCH Group and Object ID range errors name the prior location and the delta in the reason.
- A generate() subgroup stream whose open was still in flight when its subscription ended is now counted in PUBLISH_DONE's Stream Count (§9.9) and reset; over WebTransport it went uncounted and was left open.
- From d20 a `PublishedTrack` serves several concurrent SUBSCRIBEs to it on one session (§3.1), each with its own alias, filter, Forward State, producers and PUBLISH_DONE stream count, including a SUBSCRIBE beside our own PUBLISH; they were refused with NOT_SUPPORTED. d16 and d18 still refuse a second one with DUPLICATE_SUBSCRIPTION, and aiomoqt-relay and the MSF catalog track still refuse it with NOT_SUPPORTED.
- `pub_bench --audio-frames-per-group N` puts N audio objects in each group, one subgroup stream per group, as `pub_media` does.
- A subgroup object whose length field no stream can carry, such as a second subgroup header read as an object, closes the session with PROTOCOL_VIOLATION naming the field, value and offset (a properties length makes the track malformed), instead of a raw `OverflowError` message; needs aiopquic with `LengthFieldError`.
- `sub_media --repair MS` FETCHes the mpeg2ts Objects a subscription will not deliver (the rest of a group whose stream was reset, groups skipped over) from the publisher, each FETCH for up to MS; `MsftsTrackSubscriber(repair_s=)`, `MediaSubscriber(repair_ms=)`.
- Publishers and aiomoqt-relay order a session's data streams by SUBSCRIBER_PRIORITY, then publisher priority (§5.1.2), from SUBSCRIBE, PUBLISH_OK, FETCH and REQUEST_UPDATE; streams already open move on an update. Each distinct subscriber priority on a session takes a slice of the data bands; a session whose requests share one, or send none, keeps its bands.
- Draft 14 is removed: `--draft 14` and `draft=14` are errors, `moq-00` is neither offered nor accepted, a WebTransport client offering no WT-Protocol is refused, and loopback_bench without `--draft` negotiates d22. Gone from the API: `SubscribeError`, `SubscribeUpdate`, `TrackStatusOk`, `TrackStatusError`, `PublishError`, `PublishNamespaceOk`, `PublishNamespaceError`, `SubscribeNamespaceOk`, `SubscribeNamespaceError`, `UnsubscribeNamespace`, `FetchError`, `ObjectDatagramStatus`, `SubscribeErrorCode`, `PublishErrorCode`, `MOQT_VERSIONS`, `MOQT_VERSION_DRAFT14`, `MOQT_ALPN`, `MOQT_ALPN_LEGACY`, `MOQT_ALPN_DRAFT14`, `is_draft16_or_later`, `ClientSetup.versions`, `ServerSetup.selected_version`, and the session parameters `request_update(start=, end_group=, priority=)`, `track_status(priority=, group_order=, forward=, filter_type=)`, `unsubscribe_namespace(namespace_prefix=)`, `client_setup(versions=)` and `server_setup(selected_version=)`.
- moq_interop_client reports a request that its own session's close ended, such as by the PROTOCOL_VIOLATION close §9.12 requires on a malformed FETCH_OK, as no reply before the close, instead of as the relay's REQUEST_ERROR code=0x0; `subscribe-error` and the other refusal cases no longer accept it as the relay's answer.
- A session close aiomoqt sends for the peer's error (any MoQT close code but INTERNAL_ERROR, such as PROTOCOL_VIOLATION when a peer closes its control stream) logs at WARNING instead of ERROR; ERROR is left for our own failures.
- A malformed track (§2.4.2) logs one WARNING naming the peer, the stream and the end of group or track it overran, with the count of streams reset, instead of an ERROR plus a WARNING per reset stream.
- aiomoqt-relay `--fanout` (experimental, off by default; `fanout = true` in `--config`) writes a subgroup's objects to the subscribers in step on it with one aiopquic `fanout()` per draft profile per worker, and datagram objects with one `fanout_datagram()`; the others, and all with `--trace-subscribers`, take their send lanes, and every subscriber gets the same bytes either way. Without aiopquic `fanout()` the relay refuses `--fanout` at startup.
- aiomoqt-relay `POST /fanout` on the `--control` socket (`/private/fanout`, a switch in the log viewer) turns `--fanout` on or off while the relay runs; `status.json` reports it as `relay.fanout`.
- aiomoqt-relay's `POST /moq-fabric/peer?op=remove|restart|metric` answers 409 naming the candidates when the host has several peers and none at the given port.
- aiomoqt-relay joins a moq-fabric mesh with `--peer HOST[:PORT]` (repeatable) or `--peer-port N` (default 33434; 0 = do not listen), `--node-id` and `--node-metric` (default 100); off by default. It forwards for other fabric nodes (transit), and its MoQT subscribers get tracks the fabric announces when no local publisher serves them, at any draft it serves; local PUBLISH_NAMESPACEs and PUBLISHes are announced into the fabric and served to fabric subscribers. The `--control` socket answers `GET /moq-fabric` and `POST /moq-fabric/peer?op=add|remove|metric|restart`, and `status.json` carries a `moq_fabric` section. In the grid, `add_moq_fabric` splits into `add_fabric_node` and `add_moq_fabric_listener`.
- aiomoqt-relay with the fabric on holds a SUBSCRIBE for a track no publisher serves only when it carries RENDEZVOUS_TIMEOUT: up to that long (30 s at most), served once the fabric announces the track or its namespace, else answered TIMEOUT. Without it the SUBSCRIBE is refused DOES_NOT_EXIST at once, outside `--startup-hold`, as without the fabric.
- A transit `FabricNode` forwards a live subscribe that a peer replays at its current seq, as after a session restart, one hop toward each publisher of the track, as moq-fabric does; it dropped it as a duplicate, so the publisher's side kept a stale path until the subscriber re-advertised.
- `FabricNode.remove_peer` and `set_peer_metric` match a peer's host and port exactly; a host alone matches only when the host has one session or dialed peer, and otherwise they raise `ValueError` naming the candidates.
- `--node-id LABEL` (`parse_identity`) gives the id moq-fabric derives from that name, libstdc++ `std::hash<std::string>`, the same on every start, so a restarted node rejoins under its id; without `--node-id` the id is still fresh. Such a node keeps its subscribe sequences in moq-fabric's `subscribe-seq-<label>` file, beside its TLS certificate or in the temp directory (`FabricNode(subscribe_seq_file=)`), so after a restart it continues past the sequences peers still hold; transit keeps a source's sequences until 30 s after it becomes unreachable.
- A transit `FabricNode` withdraws its route to a node from each peer that holds it but may not take the new best path, such as the session the new path arrived on: the peer kept the stale path and, after the node stopped, could route to it in a loop.
- A stopping `FabricNode` withdraws only what it originated and closes every session at once: a transit node no longer floods withdraws for the nodes, announces and subscribes it only forwarded, which made peers drop routes that another node still offered.
- `FabricNode` gains a peer API: `add_peer()`, `remove_peer()`, `set_peer_metric()` (kept across re-dials) and `peer_table()`, one row per session. A `FabricHop` whose SNS moves to another session retires: `open_uni_stream` raises `HopRetiring` while its open streams finish, at most the subscribers' delivery timeout (5 s cap), then the SNS is withdrawn and `on_sns(..., None)` follows.
- `FabricNode(transit=True)` forwards for other moq-fabric nodes: learned nodes are re-advertised with the path appended and routed by metric sum, hops, then srtt; accepted announces and subscribes are flooded; each ingress SNS maps to one egress SNS per next hop, and data is forwarded as raw chunks with only the SNS id rewritten, data before its SNS waiting in a bounded stash. When a route moves, new streams take the new hop and open ones finish on the old, also for a node's own published tracks. `set_session_metric()` sets one session's metric.
- `aiomoqt.moq_fabric` gains a relay edge API: `FabricHop` presents a fabric session's share of a published track as a d18 MoQT downstream session and `FabricSource` the fabric as an upstream publisher session; `FabricNode` dials its peers on one shared aiopquic client engine (`engine=`), binds received tracks to a sink with `pull()` / `unpull()`, reports learned announces and subscribes across sessions and each SNS change (`on_announce`, `on_subscribe`, `on_sns`), and `FabricTrack.write` no longer waits on one backpressured session before writing to the others.
- `sub_media --analyze` on a track declaring per-object wall-clock timestamps takes its end-to-end delay from them alone; a media timeline record that arrives first no longer adds a sample.
- A peer's stream reset before its subgroup header is logged at DEBUG (`aiomoqt.data`): no track can count it in a PUBLISH_DONE Stream Count (§9.9).
- WebTransport sessions no longer leave one queued event per peer-opened stream for the session's life (aiopquic `queue_new_streams`); on aiomoqt-relay a WT publisher's audio added one per frame.
- aiomoqt-relay: a track closed while its publisher's PUBLISH_DONE was held for streams (its publisher's session closed) cancels the hold, instead of keeping the closed track for TERMINAL_GRACE_S and logging "released on grace"; its subscribers get the publisher's status and reason.
- `sub_media -Q/-W [-p PORT] [--cert --key]` listens instead of dialing: the first publisher session to dial it (e.g. `pub_media --pub-ns`) is subscribed and fetched over once it announces `-N`, no relay between. `MOQTServer.register_session_handler(fn)` calls `fn(session)` as each session completes setup.
- aiomoqt-relay opens a viewer's one-object stream (an audio frame, say) from the forward step when the stream's end is already queued, with no lane task wake and, over WebTransport, no wait for the stream id (aiopquic `create_stream_nowait`). New: `open_uni_stream_nowait()`.
- A `PublishedTrack`'s `object_delivery_timeout` and `subgroup_delivery_timeout` go out as Track Properties (OBJECT_DELIVERY_TIMEOUT, and SUBGROUP_DELIVERY_TIMEOUT on d18+) in PUBLISH, SUBSCRIBE_OK, FETCH_OK and REQUEST_OK; they were enforced but not announced. A PER_OBJECT object past its delivery timeout is dropped alone instead of with the rest of its group.
- `pub_media --delivery-timeout MS` sets both delivery timeouts on every media track.
- SUBGROUP_DELIVERY_TIMEOUT is enforced on streams (§8), by publishers and by aiomoqt-relay for each subscriber: a subgroup stream the transport has not released (all data acknowledged) that long after its FIN is reset with DELIVERY_TIMEOUT. It needs aiopquic's `stream_released()`; without it the timeout is logged once as not enforced. aiomoqt-relay reads a subscriber's SUBGROUP_DELIVERY_TIMEOUT and, like OBJECT_DELIVERY_TIMEOUT, does not send it upstream.
- Logging: once a track is found malformed, its later streams are refused at DEBUG (the first ERROR line stays); the "at or past end of group" reason names what ended the group, an END_OF_GROUP object or a stream header's END_OF_GROUP bit with the header byte; aiomoqt-relay logs a PUBLISH_DONE it cannot send to a closing session at DEBUG instead of a WARNING with a traceback.
- aiomoqt-relay takes every further publisher of a track as a copy (d22 §7.3): a Location it already holds is dropped wherever the publisher's numbering sits, so a standby several groups behind no longer supersedes the track. A copy of Object 0 differing in size from the one taken is logged once per publisher, not acted on.
- Release images: `ghcr.io/gmarzot/aiomoqt:interop` is the highest release, pre-releases included, and the interop runner tracks it; `:latest` is the highest stable release, and a patch to an older line no longer moves it.
- A subscription the peer starts with PUBLISH and the application accepts with `publish_ok()` (`await_publish()`, `register_publish_route()`) is released `PUBLISH_DONE_GRACE_S` after its PUBLISH_DONE, as a SUBSCRIBE-started one is; its object handler and per-track state stayed on the session. A track alias reused within that grace no longer inherits the previous track's End of Track.
- d18+: a request stream both ends are done with is closed and returned to the transport. The subscriber FINs its side after the peer's PUBLISH_DONE and FIN (once it has replied), a refused PUBLISH's publisher FINs its side, and a withdrawn PUBLISH_NAMESPACE also stops the peer's side; a session stalled at its 513th PUBLISH (512th over WebTransport).
- An mpeg2ts track's FETCH history (`pub_media --msfts --fetch-history`) holds each object's properties rather than its frame, so the cyclic GC walks at most a properties dict per object, and an `ObjectHistory` evicts at most 2 MiB at a time; a large history stalled the publisher's event loop.
- moq_interop_client's publish-namespace-multi-publisher-retention gives a SKIP, not a failure, to a relay that keeps one publisher per namespace (§7.3) by refusing the second publisher or cancelling the first; a repeated NAMESPACE is no longer a fault.
- moq_interop_client: a moq-test datagram case that loses some but not all of its datagrams runs again, up to 3 attempts; it passes only on a clean attempt and names each earlier attempt's losses.
- Tracks of one priority on a session share its bandwidth, and each still sends its groups in order: `stream_scheduling` (`MOQTPeer`, `PublishedTrack`, aiomoqt-relay `--stream-scheduling`) gains `chain`, now the default, which puts each track's streams to a session in one aiopquic stream chain ordered by group. Under `fifo`, the previous default, audio published at video's priority went silent for seconds behind the open video group when the congestion window was the limit. Where aiopquic has no stream chains, `chain` runs as `fifo`.
- aiomoqt-relay frees a track that ends, or whose publisher session closes, by reference counting: the viewers' sessions no longer hold an ended track until they close, and a track the relay subscribed to upstream no longer forms a cycle with that subscription. Locally each ended track left about 70 objects, and each publisher restart about 300, for the next full GC pass.
- aiomoqt-relay takes further publishers of a pushed track (d22 §7.3): another session's PUBLISH of a live track feeds it too, Objects are deduplicated by Location, and the relay fails over when the serving publisher ends or disconnects. A second PUBLISH used to retire the track.
- aiomoqt-relay decides whether a standby takes over a track only once the serving publisher's PUBLISH_DONE Stream Count streams have ended: a PUBLISH_DONE that overtook the stream carrying its End of Track handed the track to the standby, past its end.
- `abr_ingest --output NS[,packaging=…][,codec=…][,rung=…]`, repeated, publishes several ladders, each under its own namespace and catalog, from one source subscription and one decode; rungs of one size, rate and codec share an encoder. `AbrLadder(codec=)` takes a codec per rung.
- aiomoqt-relay sends a prefix subscriber NAMESPACE once per namespace until it is withdrawn (d22 §4.2), instead of again on each PUBLISH_NAMESPACE or PUBLISH of it, and NAMESPACE_DONE only after a NAMESPACE. A second publisher of a namespace repeated it, which failed the interop runner's multi-publisher retention case.
- aiomoqt-relay's `status.json` carries `totals.gc_totals`: GC passes, objects collected and uncollectable per generation since start, objects pending per generation, and the frozen count. The `--control` socket answers `GET /gc[?top=N]` with the tracked objects counted by type, most first, plus the same counts; the census walks every tracked object, about 0.2 ms per 1,000.
- moq_interop_client runs more of the interop runner's cases, under the runner's names: `fetch` and `join` join the standard set, and `fetch` now needs exactly the fetched group's objects; new `fetch-descending`, `fetch-error-recovery`, `subscribe-cancel-live`, `publish-namespace-done-track` and `publish-namespace-multi-publisher-retention`; and ten more moq-test-* tuples, among them `moq-test-object-fragmentation` (one object in four 24-byte writes) and `moq-test-object-large-id` (IDs above 2^40).
- aiomoqt-relay frees a closed session by reference counting instead of leaving it to the cyclic GC: a send lane drops its task's CancelledError and its links to its delivery and downstream once it stops, a closed session clears its per-request and per-track callback tables, and a WebTransport session's `_quic` is a property instead of a reference to itself. At startup the relay freezes what it has built (`gc.freeze()`), so full GC passes walk only what it creates while serving. Locally, 800 churned sessions under load left 0.4k objects for the GC instead of 45.7k, and a full pass over the startup heap went from 25 ms to 3.4 ms.
- The tools and examples take Ctrl-C through the event loop (`aiomoqt.utils.cli.run`, in place of `asyncio.run`): the cancel lands between callbacks, so an `Event.set()` in a callback can no longer raise `InvalidStateError` on Ctrl-C. Exit codes and a second Ctrl-C's forced exit are unchanged.
- pub_media takes Ctrl-C and SIGTERM through the event loop for the whole run (`cli.run(main, sigterm=True)`): until it started publishing, Ctrl-C went through `asyncio.run`'s handler and SIGTERM raised KeyboardInterrupt wherever the interpreter was. Exit codes and the `--stats-json` `done` reason are unchanged.
- `pub_media --ts --msfts` publishes the TS packets unmodified as one MSFTS (draft-gregoire-moq-msfts-02) mpeg2ts track: `--msfts-packets` (7) to an object, sent as they arrive, groups at random access points, PAT and PMT in the catalog. An MSF media timeline track, `<name>.timeline`, carries the publisher's wall clock per group; `--timestamp-mapping` adds draft-frindell timing, an OBJECT_TIMESTAMP per object from its PCR. Tracks are named from the PAT (`program-<n>`, `mux`); a PSI change to a field the track declares ends it and publishes the next in a new catalog, group IDs going on. `--ts` also takes `udp://[@][HOST]:PORT`.
- `sub_media --ts-out URL` writes an mpeg2ts track's packets in order as objects arrive, to `udp://HOST:PORT`, a file or stdout; `--frame-log FILE` writes a JSON line per LOC frame with its payload's sha1 and arrival time.
- `sub_media --ts-playout MS` releases an mpeg2ts track's packets on its PCR behind a fixed buffer (`--ts-late drop|emit`, `--break-ms`); `--analyze` on such a track writes JSON lines: CC errors, PCR, delay variation, late packets and output breaks at 100 to 1000 ms buffers, object loss, track switches, and the delay from the publisher's wall clock; each interval line is followed by the summary so far, and the run's summary ends it. `--arrival-log FILE` logs each PCR's arrival and release. A catalog that replaces the track is followed into the next one.
- sub_media stops on SIGTERM as on Ctrl-C, printing its summaries.
- aiomoqt-relay refuses a FETCH that reaches past a paused track's cached objects when the publisher cannot serve it, passing on the publisher's refusal; it sent FETCH_OK with the End at the last object received before the pause, so the objects after it read as non-existent. A range the cache holds through its End is still served from it.
- aiomoqt-relay `--idle-timeout SECONDS` (relay.toml `idle-timeout`) sets the QUIC idle timeout it offers on every listener; `MOQTServer(idle_timeout=)` takes the same. Unset, aiopquic's 30 s default stands. A connection uses the lower of both ends' timeouts.
- aiomoqt-relay no longer offers a d18 or later SUBSCRIBE_TRACKS subscriber the tracks its own session publishes (d22 §3.6): a publisher subscribed to its own prefix got them back, and with no other subscriber its PUBLISH_OK waited until it answered them. d16 still echoes them, as its §6.1 requires.
- aiomoqt-relay applies a REQUEST_UPDATE that arrives with the PUBLISH_OK for a SUBSCRIBE_TRACKS offer; it answered NOT_SUPPORTED and ended the subscription, so a FILL_PARAMETERS update (a player's catalog fill) lost the track.
- aiomoqt-relay answers a FETCH it forwards upstream with the publisher's End Location, capped at the requested End, instead of the last Object it forwarded. The End no longer drops a trailing End of Group, which no FETCH stream carries.
- From d16, request streams (SUBSCRIBE, FETCH, SUBSCRIBE_NAMESPACE and the other requests, with their replies) take the control band instead of the session's default data band. Data at a declared priority below 128 held back the reply on a saturated path: a SUBSCRIBE_OK sent behind it never arrived and the SUBSCRIBE timed out.
- aiomoqt-relay writes `status.json`, `platform.json` and `relay.log` from threads, and with `--log-dir` its stderr log too, so a stalled filesystem or a slowly drained stderr pipe no longer pauses every session: an 809 ms stall in the status write, 118–153 ms stalls in log flushes and a 141 ms stall in a stderr write were seen live.
- aiomoqt-relay sends PUBLISH_DONE as soon as the track's last publisher ends it, when it had failed over from another publisher; it was held 3 s, past a moq-test conformance client's wait. A d16 or d18 publisher's SUBSCRIPTION_ENDED reaches a d20 or d22 subscriber as TRACK_ENDED; that subscriber got no PUBLISH_DONE.
- aiomoqt-relay frees an ended track's cache a slice per event-loop pass (2 ms at most) instead of all at once; when 1.3 GiB of cached tracks ended together, the relay's loop stalled up to 386 ms. Ending a track hands its cache over without touching its blocks, and the cache budget drops the bytes immediately.
- TrackStats counts duplicate objects (an id already received on its subgroup): `dups` in `summary()`, `dups` and `iv_dups` in `snapshot()`, printed by sub_bench. A duplicate no longer counts as a received object, as out-of-order, or toward its group, where it could hide a lost object.
- aiomoqt-relay's `status.json` `totals.fetches` counts every FETCH served since the relay started, including FETCHes on tracks that have since ended and on tracks it holds no state for; it summed only tracks still open. The INFO line for each served FETCH gives how many objects came from the cache and how many from upstream, and the payload bytes.
- `abr_ingest --source` retries a source not yet published on the relay, up to the setup timeout, at doubling intervals from 0.2 s up to 5 s; a ladder waiting on a missing source sent about five SUBSCRIBEs a second. With a listener (`-Q`/`-W`) a DOES_NOT_EXIST is final.
- aiomoqt-relay's `status.json` sessions and the control socket's `/sessions` carry `cc_state` and `cc_param`, the congestion controller's own report from aiopquic's `path_quality()` (bbr: state, flags and model bandwidth; cubic: state and W_max); null on an aiopquic without them.
- `abr_ingest --input URL` reads the source with cymedia instead of from a MoQT session: a file, or a live SRT, RTMP, RTSP or HLS input, published as tracks `video` and `audio` with the ladder. `--input-option KEY=VALUE` passes libavformat options.
- `abr_ingest --head-trace` logs, per relay, each video group's first object: when it was written, when its stream opened and when its bytes went into packets, with the connection's cwin, bytes in flight, pacing rate, RTT and losses. `PublishedTrack.trace_heads` turns it on for any track.
- Session admission with Common Access Tokens: `--auth-key KID:SECRET` makes a tool present a broad, non-expiring CAT in SETUP and makes aiomoqt-relay require one and, from d16, check each request against its scopes.
- Logs show an authorization token's length instead of its value.
- A request that fails because its session closed names the close code in its reason.
- adaptive_bench `--hold` fails a step for rising p90 only once p90 is over half the threshold.
- `abr_ingest --packaging cmaf` drops a video frame at or behind the last one, such as a group's tail arriving after the next group's key frame, as it does for audio, instead of giving it a tfdt one frame past the last: every later frame kept that lead, so a passthrough `video` ran ahead of its capture time and of the rungs.
- `abr_ingest --packaging cmaf` keeps audio tfdt on the source timeline: it steps by each frame's samples and drops a frame that arrives behind the last one, so a late frame after a gap no longer stretches every later audio object to the gap's length.
- adaptive_bench's BW mode reads its receive rate over the window each subscriber report covers, so a late report no longer doubles it and silence after a burst lowers it, and gives loss as lost / (received + lost) instead of lost / received. Objects from groups already pruned are counted without recreating loss state.
- The release regression runner fails a suite whose tool exits non-zero, including pytest's exit 5 (no tests), a loopback run that delivered no objects, printed no throughput or saw a bad payload, and an adaptive run that failed after printing a high-water.
- aiomoqt-relay no longer forwards a datagram twice when a second publisher of the track joins while that datagram is in flight.
- aiomoqt-relay counts a subscriber's shed bytes once when its send lane ends; `status.json` `shed_bytes` and the dashboard counted them twice.
- aiomoqt-relay ends a track that has forwarded its End of Track when the serving publisher ends, instead of failing over to another publisher of it: viewers got objects past the End of Track and marked the track malformed.
- `abr_ingest --packaging cmaf` publishes the source and the ladder as CMSF tracks: one CMAF chunk per object led by a `prft`, CMAF headers in the catalog.
- abr_ingest's ladder drops a source frame that arrives after a newer group has started, instead of decoding it. A group's last object landing behind the next group's first ones stalled the decoder until the next key frame, about 2 s with no rung output. The final `ladder:` line counts them as late.
- `pub_media --ts` and `--h264` keep filler data and end-of-sequence or end-of-stream NAL units in their access unit, for H.264 and H.265. A CBR source (NVENC or x264 `nal-hrd=cbr`) had each filler NAL published as a frame of its own, which decoders reject.
- adaptive_bench `--hold` backs off without dropping its audience: a failed step stops only the workers furthest behind, back to the last passing level, and the rest recover in place; every subscriber is dropped and rejoined only when a level does not recover. Lowering the subscriber count in either mode stops workers still starting up first, then those furthest behind.
- aiomoqt-relay's deploy gains a peer log: a `peers` service samples `status.json` into SQLite, and `/private/peers/` lists each IP's role, sessions and a sample of the namespaces it published or subscribed, per namespace its publisher and subscriber IPs, and daily totals.
- aiomoqt-relay's deploy gains `host/relay-ban`: bans with expiry, and allow entries, in the relay's `--access-file`; `--firewall` also drops a banned address's packets in the kernel.
- The aiomoqt-relay dashboard gains a CACHE EFF gauge after DISK: the share of FETCH bytes served from the cache over the last 10 minutes, or since start when none came in that window, in green with no warning bands (FETCH count and bytes from cache, since-start totals, cache held of its budget, watched video reach, per-track bound and evictions on hover). CPU, RAM and DISK turn amber at 75% and red at 90%. The HW line names the CPU model with its vCPU count and memory, in place of separate HW and CPU lines; the worker count and cache size show in the version badge's hover. The URL box's labels line up with NAME and HOSTNAME. The platform detail link sits on the title line. The gauges shrink to 84 px to keep the wide header longer; below 1120 px its facts stack in one column (NAME, HOSTNAME, the host facts, then the URLs) with the gauges 2x2 beside it, and below 720 px the gauges move under it.
- abr_ingest follows its source's catalog updates: the ladder waits up to 5 s for a framerate before assuming 30 fps, and framerates and passthrough bitrates the source adds later are republished. A 60 fps `pub_media --ts` source, whose first catalog has neither until it has measured them, got rungs at about 1.7× their bitrate and a passthrough track with no bitrate.
- aiomoqt-relay writes a datagram, or an object on a stream already open to the viewer, straight from the forward loop when the viewer's send lane is empty, instead of waking the lane's task for every object. New streams and cache replays still go through the lane.
- aiomoqt-relay sheds a subscriber's groups once its oldest unsent live object, queued or still in the transport, is past the deadline (`--max-queue-age` or the §8 delivery timeout), the same allowance on every track, instead of at a byte bound from the track's input rate, resetting the shed groups' streams with DELIVERY_TIMEOUT; a quiet scene no longer shrinks the lane below the next keyframe, small-object audio no longer sheds before video, and a catalog track keeps its newest group. The 4 MiB cap applies once the lanes together pass `--cache-bytes`. The shed WARNING states the time behind, the deadline and the bytes held.
- aiomoqt-relay checks how far behind each send lane is on a timer, when the oldest object the lane holds reaches its deadline, instead of on every object it forwards: a viewer keeping up costs the forward loop no lane check, and is checked about once per deadline. A shed comes at the next object once the deadline passes, within 50 ms more when the backlog is in the transport.
- load_sim prints the worst subscriber's p99 latency next to p90 on each report line, and `--report` gains a last `p99_ms` column.
- A finished FETCH's request stream is now closed by both ends: the requester FINs its half once the FETCH data stream ends and, once FETCH_OK or REQUEST_ERROR is in, sends STOP_SENDING on the other half; the publisher (or aiomoqt-relay) FINs its half after the data stream's FIN. Before, every finished FETCH kept a bidi stream open on d18 and later, so a session making many FETCHes ran out of stream credit.
- `SubscribedTrack.end` (returned by `wait_closed()`) says how a track ended: `done` with the PUBLISH_DONE code, `cancelled`, `malformed`, or `session_closed` with the close code and reason. `completed` is True only for a PUBLISH_DONE with TRACK_ENDED or SUBSCRIPTION_ENDED: a session close without PUBLISH_DONE, NO_ERROR included, no longer counts as completed. load_sim and adaptive_bench's viewers now retire on that end, so a viewer the relay closes counts as `died` in load_sim and redials in adaptive_bench, and a PUBLISH_DONE gives `ended`; before, both went unnoticed.
- adaptive_bench and load_sim qualify viewers per track. In adaptive_bench a viewer whose continuous track (audio, say) stops advancing for the keep window no longer counts as delivering; `--catalog` is exempt, and the summary gives the peak count missing a track. load_sim also fails a track below 50% of its expected objects over any 10 s window, not only over the whole run. When no interval carried a latency sample, adaptive_bench reports the high-water as throughput only with `latency unmeasured`, and leaves the CSV latency cells blank instead of 0.00; split-host runs keep negative latency down to -60 s so the baseline cancels a clock offset instead of every sample being dropped. A reaped stuck worker is terminated rather than left running, a status object no longer completes a join, and a failed redial is not picked for the next join trial.
- aiomoqt-relay resets a cancelled subscription's open data streams with CANCELLED, as every draft requires, instead of forgetting them. A viewer that left without STOP_SENDING them kept each one, and its send buffer of up to 1 MiB, until its session closed, so a viewer that kept resubscribing grew the relay's memory by hundreds of MB.
- aiomoqt-relay's `status.json` gives the garbage-collection passes of each status interval (`totals.gc`: passes per generation, total and longest time, the longest's generation; `history.gc_max_ms`) and logs a WARNING for a pass of 50 ms or more. `--stall-trace MS`, off by default, logs the event loop thread's Python stack when the loop has not run for MS milliseconds, and the stall's length when it ends.
- aiomoqt-relay's cache is bounded by memory only: `--cache-bytes` across all tracks and an eighth of it per track, with no 8-group cap, so a track with one object per group (LOC audio) keeps minutes of objects for FETCH instead of 0.17 s. Past the budget the least recently used track loses its oldest group, taken first from tracks holding more than their newest 10 s (at least `--max-queue-age` plus one group). A `catalog` or `catalog.json` track keeps its newest group while its publisher is live. `status.json` gains `tracks[].cache_s`.
- The fabric peer (`aiomoqt.moq_fabric`, `moq-fabric-probe`, `moq-fabric-bench`) follows the protocol's rename to moq-fabric: ALPN `moq-fabric`, and a namespace of several tuples hashes each tuple chained onto the hash of the ones before it, so multi-tuple tracks match other moq-fabric nodes. Nodes on the old `moq-peering` ALPN no longer peer with it.
- `moq-fabric-probe` joins a moq-fabric mesh as a leaf node: it records the nodes, announces, subscribes and SNS sets its peers send, checks each track hash, can `--announce` and `--subscribe` (control plane only) and writes a JSON report with `-o`. The code is `aiomoqt.moq_fabric`; its log category is `moq_fabric`.
- `moq-fabric-bench` sends a track into a moq-fabric mesh and measures it out: MoQT objects inside the fabric streams and datagrams as moq-fabric frames them, one SUBSCRIBE_NODE_SET per session for each subscribing node, and per track objects, loss, duplicates and latency; `--role both` puts both ends on one clock.
- aiomoqt-relay writes datagrams and objects on an open stream without a coroutine when nothing has to wait.
- aiomoqt-relay shares a one-write stream's header and end bytes across subscribers instead of encoding them per viewer.
- A raw QUIC data stream's priority goes with its first write, in one hand-off to the network thread.
- adaptive_bench takes `--audio`, `--catalog` and, with them, `-D`, as pub_bench does: it publishes those tracks and in subs mode each viewer subscribes to every track, with latency, loss and bitrate counted across them. The flags now live in the shared CLI grid.
- adaptive_bench `--join-burst B0` (subs mode): the largest burst of joins a relay serves under an audience. It holds `--max-subs` for `--base-s` (30 s), then has B joiners redial at once while `--watchers` (a 0.25 share of each group) stay; a trial passes with 99% of them getting a first object within `--join-bound` (1000 ms) and the watchers healthy. B grows from B0 to `--join-max` or the joiner pool, bisects after the first failure and must pass 3 times in a row, with `--trial-gap` (5 s) of clean watchers between trials. The summary gives a `Join trial` line per trial and the confirmed `Join burst`.
- adaptive_bench ramps with `-R`/`--ramp-rate` (new subscribers per second) and `--spread` (0 to 1, evenly spaced by default), replacing `-j` and `-S`/`--stagger`, which still work with their meaning in seconds; `--join-rate` now measures join capacity (above).
- adaptive_bench `--hold SECONDS` (subs mode): step and hold instead of ramping. Each step must hold SECONDS with p90 under the threshold and settled, no shortfall and no lost object; the first failure backs off to the last passing level, which must then hold for `--confirm` (30 s) and is held to the end of the run, or to the confirmation with `--exit sustained`. The summary's `Sustained` line is that level and how long it held, or `not demonstrated`.
- aiomoqt-relay's `status.json` gains `totals.lane_bytes`, the bytes its send lanes hold.
- aiomoqt-relay no longer counts a subscriber that closes while a write to it is in flight as a drop, so `status.json` `drops` and the dashboard's Drops tile count only live subscribers the relay dropped. Before, closing a playing viewer's tab could count as one.
- pub_bench: with `--video --audio`, `-D` sends the audio track as ObjectDatagrams while video stays on streams, as pub_media's `-D` does.
- Relay `--workers N` and `MOQTServer(workers=N)`: N picoquic worker threads share the port, each with its own connections (Linux; needs aiopquic `workers=`).
- `MediaPublisher.start()` sets up its SUBSCRIBE, PUBLISH_OK, update and FETCH handling before it announces, so a peer that subscribes as soon as it acks the namespace (or before, from d18) gets the track instead of DOES_NOT_EXIST. Seen with `pub_media --pub-ns`.
- pub_media's LOC audio with fixed grouping (`--audio-frames-per-group`) sends a group's end with its last frame, so a one-frame audio group costs one write per subscriber. `LocTrackPublisher.send_frame()` takes `end_of_group=`; the frame after an ended group opens the next group.
- adaptive_bench counts the whole groups and group tails a subscriber never got as lost; before, its loss column read 0.0% while a relay shed groups. In subs mode a subscriber that lost an object in the keep window, or (with `--role both`) has p90 over the threshold, no longer counts as delivering, so it is a shortfall and stays out of high-water: `hold (subs losing objects)` and `hold (subs over threshold)` name it, and the summary gains `Lost` and the peak of each.
- A group's last object, its END_OF_GROUP marker and the FIN leave in one stream write, at a generating publisher and through aiomoqt-relay, so a one-object group (audio, catalog) costs one write per subscriber instead of two; a PER_OBJECT stream opens with its FIN. `SubgroupDelivery.write()` and `FanoutDelivery.write()` take `end_of_group=`, `open_uni_stream()` takes `end_stream=`.
- An object larger than a stream's send ring goes out in pieces instead of failing the write; through aiomoqt-relay at its 1 MiB `--stream-ring-cap`, a 4K keyframe no longer drops the subscriber. The relay logs a subscriber it drops for a failed forward at WARNING.
- adaptive_bench subs mode runs one picoquic worker per process instead of one per subscriber, on `MOQTClient(shared_transport=)`, with one source port per subscriber. Needs aiopquic 0.8.0 on raw QUIC.
- adaptive_bench `--exit max` also ends a run at its first back-off, if that comes before the max.
- aiomoqt-relay `status.json` gains `totals.send_late_ms`, how overdue the network thread's next wake was on average, and its history, shown on the dashboard's loop lag tile. It needs aiopquic's `loop_late_us` counter, and reads null without it.
- adaptive_bench's summary gains `Delivered`, the share of the subscribed viewers' rate that arrived.
- aiomoqt-relay's `status.json` gains `shed_bytes`, the bytes shed from its send lanes, shown on the dashboard's Drops tile.
- aiomoqt-relay `--max-subscribers N`: at the limit a session's first SUBSCRIBE is refused with EXCESSIVE_LOAD and a randomized Retry Interval; sessions already subscribed may add tracks. Off by default. `status.json` gains `totals.admission` (`open`, `refused`) and `totals.queue_ms`.
- adaptive_bench and load_sim subscribers wait out a refused subscribe's Retry Interval on the same connection instead of reconnecting at once, and adaptive_bench no longer reaps a worker whose subscribers are all refused.
- adaptive_bench subs mode shows a relay's refusals: `hold (relay refusing)` in place of a bare shortfall, and a summary line with the count and reason.
- adaptive_bench subs mode reads worker reports as they arrive, so above about 25 workers per host the controller no longer acts on reports a minute old. It acts on the worst p90 across each tick, so climbs stop earlier than before; `--report` adds `tick_p90_ms`, and `worst_p90_ms` keeps its meaning. Rx covers the whole tick.
- adaptive_bench takes the shared session flags: `--cc-options`, `--batching` and `--fc-window` now reach its publisher and subscriber workers.
- `--video 4kuhd`: a video profile of 16 Mbps at 30 fps and `-g 60` (the 1080p shape scaled up); `--video 4k` is unchanged.
- Every tool and example runs with no time limit by default: no `-t` is `-t 0`, ending at Ctrl-C or when the media or session ends. Waiting for a session or catalog is still bounded: by `-t`, or 30 s without one. sub_media `-t 0` now means no limit.
- adaptive_bench holds at `--max-mbps` / `--max-subs` until `-t` is up instead of exiting there; `-t 0` or no `-t` runs until Ctrl-C, and `--exit max` ends the run on reaching max.
- relay_probe probes drafts 16, 18, 20 and 22 by default.
- aiomoqt-relay status: a subscribed track takes the chart history slot of a track without subscribers when all 24 are held, so the dashboard charts show it.
- aiomoqt-relay subscribes to every publisher of a track's namespace, including one that announces once the track is live, and merges their objects without repeating a Location; when the serving publisher ends the track or disconnects, another takes over and subscribers see no PUBLISH_DONE.
- `--batching` (session grid, aiomoqt-relay, loopback_bench; relay.toml `batching`) and `batching=` on `MOQTClient` / `MOQTServer`: when pacing holds a connection back, picoquic sends up to 10 packets at once instead of one or two. Off by default; needs aiopquic with `QuicConfiguration.batching`.
- A new subgroup stream opens with its header and first object; over WebTransport they travel with the stream create (aiopquic `create_stream(initial=)`) and leave in one send instead of two. `MOQTSession.open_uni_stream(initial=, priority=)` sets the stream priority and writes its first bytes on either transport.
- pub_media publishes several video tracks (`video`, `video_1`, …): `--mp4` repeats, and `--ts` takes every H.264/H.265 stream in the PMT. With `--timestamp-mapping` they must share frame duration and GOP length, and carry the same group and object IDs.
- pub_media `--video-alt one|each` puts the video tracks in one catalog altGroup (a ladder) or one each (views); `--video-label` sets their catalog labels.
- pub_media `--catalog-bitrate` repeats, one value per video track.
- pub_media `--loop` with several mp4s loops every track on the shortest clip, with a WARNING.
- sub_media writes `<name>.h264` per LOC video track when there are several.
- `TsDemuxer` keeps every video stream (`videos`, `video_pids`); `TsUnit.index` and `TsUnit.track` name the stream, and `TsRates` measures per track.
- pub_bench `--audio` and `--catalog` publish AAC-shaped and catalog-shaped tracks beside `--video`; a load_sim subscriber group may take `tracks: [..]`, all on one session per subscriber; packaged scenario `av-viewers`.
- moq_interop_client moq-test-* cases: the publisher waits up to 1 s for a relay to raise Forward State 0 with REQUEST_UPDATE; a downstream Stream Count that delivery never meets fails the case by name instead of timing out; a refused SUBSCRIBE leads a later timeout's message.
- Bench output: a value that rounds up to a unit's limit shows in the next unit (`10Gbps`, not `10.0Gbps`; `1.0ms`, not `1000us`); loopback_bench prints its table header after the subscriber line.
- LOC payloads in the clear are the bare frame (loc-04 §3.1.3, Secure Objects -01 §3.3): `LocTrackPublisher` and `LocTrackSubscriber` no longer send or expect the `0x0A 0x00` block; `loc_bare=` and `--loc-bare` are removed.
- `abr_ingest`: an ABR ingester in front of a relay. A LOC broadcast dials in, or is subscribed from a relay, and goes out unchanged plus an H.264 or AV1 (`--codec`) ladder encoded by cymedia (NVENC, VideoToolbox or CPU; the `abr` extra) under the same namespace and catalog, each rung on the source's group and object IDs. It reports the delay from a frame's arrival to its hand-off, per track.

## v0.14.1

- Requires aiopquic 0.7.1: a crafted version-upgrade request could hang the QUIC network thread (picoquic #2331).
- moq_interop_client: a subgroup stream the relay stops fails data-subgroup-basic, naming the group, instead of crashing the client and leaving the remaining cases unreported.
- moq_interop_client runs moq-rs-draft-18's eight moq-test-* cases under the same names: a MoQT Test tuple each, PUBLISHed with the subscriber already waiting (draft-18 and later).
- `aiomoqt/media/README.md`: a media publishing guide (sources, packaging, timing, delivery, recipes).

## v0.14.0

- pub_media `--timestamp-mapping` anchors TIMESTAMP_MAPPING at the Unix epoch (draft-marzot-moq-test-tracks): Base Group and Base Timestamp 0, Group ID = capture ticks // Group Multiplier, so a restarted publisher sends the same Track Properties; the run starts on the next video group boundary, audio on its nearest frame boundary. `--ts-cadence` holds output until then (up to one GOP).
- pub_media `--start-at USEC` starts a `--timestamp-mapping` run (`--mp4`, `--ts`) at that instant, which must be a group boundary.
- pub_media `--stats-json` with `--timestamp-mapping` emits an `anchor` event (start, and each track's timescale and multipliers) before the first object.
- pub_media `--loop --timestamp-mapping` trims the loop period to a multiple of the video group and audio frame durations, with a WARNING, so loop seams need no OBJECT_TIMESTAMP.
- pub_media LOC TIMESTAMP is the capture time rounded to the nearest µs.
- pub_media `--mp4` honours the edit list: encoder priming (AAC, Opus pre-skip) is not sent and an empty edit delays the track; an unsupported edit list is ignored with a WARNING.
- pub_media `--loop` runs every track of a clip on one period, the clip's presented duration, so audio and video no longer drift apart on each pass.
- pub_media `--timestamp-mapping`: a group that opens off schedule, as at a loop seam after a short last GOP, takes a new group ID instead of the previous one.
- pub_media `--timestamp-mapping`: mp4 audio whose times stay on a regular frame grid to within the container's rounding (e.g. 21/22 ms at a 1 ms timescale) is mapped on its frame grid in the sample rate's timescale, without a per-object OBJECT_TIMESTAMP.
- pub_media `--timestamp-mapping`: the audio Object Multiplier is the frame duration also at one frame per group, for `--mp4`, `--ts` and the tone.
- pub_media sends PUBLISH_NAMESPACE_DONE when the duration ends, as it does on SIGINT/SIGTERM.
- pub_media `-t 0` publishes until stopped; a negative `-t` is refused.
- pub_media `--catalog-audio-bitrate BPS` sets the audio track's catalog bitrate beside video's `--catalog-bitrate`.
- Draft-14: TRACK_STATUS gets TRACK_STATUS_OK or TRACK_STATUS_ERROR from a PublishedTrack, the session default and aiomoqt-relay, and the relay's fallback error reply is the request's own d14 error, instead of d16's REQUEST_OK / REQUEST_ERROR or no reply.
- A REQUEST_UPDATE that arrives in the same read as its SUBSCRIBE reaches the PublishedTrack instead of being refused as not supported.
- aiomoqt-relay `--startup-hold SEC` (default 2, 0 = off; `startup-hold` in `--config`): for SEC seconds after start, a SUBSCRIBE for a track no publisher serves waits for one and is answered when it appears, else refused as before when the window ends.
- aiomoqt-relay: offering a paused track to a SUBSCRIBE_TRACKS (or d16 SUBSCRIBE_NAMESPACE) subscriber resumes it first, as a SUBSCRIBE does, so the PUBLISH carries the live Largest and the subscription takes the resume fence.
- aiomoqt-relay: a fill whose range runs past what the cache holds asks upstream for it, else is reset, or under FILL_TIMEOUT serves what is held and a Timed-Out gap for the rest, instead of a short stream that ends cleanly.
- aiomoqt-relay `--catalog-probe` probes a namespace again when a new PUBLISH_NAMESPACE or catalog PUBLISH replaces its broadcast, so the dashboard shows the new catalog format.
- The bench tools print the CPU model, CPU count and clock in their banner and results; adaptive_bench, load_sim and sub_media `--report` CSVs add `cpu_model`, `cpu_count` and `cpu_mhz` columns.
- loopback_bench `--fanout` ends its publisher's track before the subscriber leaves, so a paced run no longer ends with a send-lane shed WARNING.
- aiomoqt-relay status: `loss_pct` toward viewers is real loss (declared lost minus acknowledged later); the new `spurious_pct` reports the rest, per session, in the totals and on the dashboard's Loss tile.
- aiomoqt-relay status: a session that both publishes and subscribes reports no `loss_pct` and stays out of the total loss, since its loss count can't be split by direction; `lost_packets` is picoquic's raw count, unacknowledged ACK-only packets toward a publisher included.
- The transport TRACE line for received request-stream data ends with ` FIN` when the peer closed the stream, so a FIN no longer reads as `len: 0`.
- A SubscribedTrack that discovers its track gets a PUBLISH_DONE that arrived while the PUBLISH was still queued (up to 1024 queued PUBLISHes), as the direct path already did.
- Over WebTransport, `request_update()` right after its request no longer raises "no request stream bound": the update waits for the request's stream to open, then follows the request in order.
- Every control message we send logs one INFO `MOQT send:` line as it is written, replies from default handlers, tracks and the relay included; a reply dropped for a cancelled request logs none.
- `MOQTSession.wait_delivered(timeout=0.5)` waits until everything written has been sent and acknowledged. pub_media's shutdown closes each session once it returns (was a fixed 0.1 s), so the close no longer drops an End of Track, FIN or PUBLISH_DONE still in flight.
- aiomoqt-relay status: each session shows `cwin_bytes`, `in_transit_bytes`, `pacing_bps`, `lost_packets`, `timer_losses`, `spurious_losses` and `rtt_max_ms`; `--trace-subscribers` (off by default) adds each subscription's `objects_sent`, `bytes_sent` and `largest_sent`; the control socket's `GET /sessions` returns these on demand.
- A `produce()` track that ends, by returning or by `end()`, sends End of Track after its last object (one past it on the open group stream, else at the next group on a new stream, or as a status datagram), then PUBLISH_DONE TRACK_ENDED; `end()` no longer resets the open group. pub_media's tracks and catalog do this on `-t` expiry and SIGINT/SIGTERM. aiomoqt-relay forwards End of Track as received (it wrote End of Group).
- `--fc-window` (session grid, loopback_bench) and `flow_control_window=` on `MOQTClient` / `MOQTServer` set the QUIC flow-control window per stream and per connection (default 16 MiB), which caps one stream at a window per RTT.
- A peer's control-message violation logs one ERROR, the close line; the handler's line and the rejected message's hex dump are DEBUG.
- `--cc-options` (session grid, aiomoqt-relay) and `congestion_control_options=` on `MOQTClient` / `MOQTServer` pass an option string to the congestion controller, e.g. `Q0.02` for bbr's send quantum; needs aiopquic with `QuicConfiguration.congestion_control_options`.
- A close the transport made itself names its cause: an idle timeout logs `connection closed: idle timeout` at INFO (was `NO_ERROR (0x0)`), another local error its picoquic name at WARNING (aiopquic `local_error`, `local_reason`).
- aiomoqt-relay: a track paused at PUBLISH records a pause gap like a later pause, so the first joiner's FETCH or fill for the open group comes from upstream instead of a short cache answer; a fill the cache answers with nothing asks upstream.
- A session logs one close line, ours included, with the peer address after the transport is gone; it has no `; reason:` part when none was given (no more `ConnectionTerminated` or `no error` placeholders), and the peer's reason is cut to 1024 bytes and escaped outside printable ASCII. A GOAWAY_TIMEOUT close we send logs INFO.
- loopback_bench `--rtt-ms`, `--link-mbps`, `--loss`: emulated link (netem) on a private network namespace's lo; needs privileges to create one.
- aiomoqt-relay honours MAX_CACHE_DURATION: an object past it is not forwarded, replayed or served from the cache (a FETCH for it goes upstream), and an explicit OBJECT_DELIVERY_TIMEOUT now also times cache replays (`--lag-limit` still does not). The per-object record charge is 224 bytes (was 192).
- aiomoqt-relay forwards a subscriber's NEW_GROUP_REQUEST: in its upstream SUBSCRIBE, or to an established upstream in a REQUEST_UPDATE when it is 0 or above the Largest Group and the track declares DYNAMIC_GROUPS=1, once while an equal or larger request is outstanding. `SubscribedTrack.subscribe(parameters=)` adds parameters to a direct SUBSCRIBE.
- aiomoqt-relay honours OBJECT_DELIVERY_TIMEOUT per subscriber (the smaller of the publisher's and the subscriber's, updated by REQUEST_UPDATE); with none set, `--lag-limit SEC` (default 5, 0 = never) drops live objects that old. Expired subgroups are reset with DELIVERY_TIMEOUT; status shows `lane_expired`.
- pub_server exits 2 when it has no TLS certificate (was 0), as aiomoqt-relay and moqtest_origin do.
- loopback_bench and adaptive_bench (loopback) generate a self-signed localhost cert when none is found; servers still require one.
- aiomoqt-relay `--drain-timeout` defaults to 2 s when `--goaway-uri` is empty, 5 s with one; GOAWAY's Timeout carries the wait. Its shutdown closes give `relay restarting`, or `relay shutting down` with a `--goaway-uri`, as the reason (WebTransport clients receive it).
- aiomoqt-relay refuses new QUIC and WebTransport connections at the transport from the first SIGTERM/SIGINT (aiopquic `set_max_connections`); existing sessions still get GOAWAY and the drain.
- pub_media gives each dial attempt 4 s (was 10 s), so a handshake lost in a relay restart costs a short retry.
- aiomoqt-relay status: `tx_worker_idle_now`, `tx_event_ring_pops` and `tx_wake_lost` from the transport.
- aiomoqt-relay status: a track at Forward State 0 reports state `paused` (was `parked`); the dashboard follows.
- A publisher's per-subscriber send lane is bounded in bytes like the relay's, 16 MiB plus what its streams still hold in the transport (was 256 objects; `PublishedTrack(lane_bytes=)`); past it the lane resets the groups it drops. `FanoutDelivery(queue_size=)` is now `max_bytes=`, and `add()` takes `gate` and `deadline` as values, updated on the lane.
- aiomoqt-relay's send lanes are the library's `SendLane`; its shed WARNING names the subscriber as the stall lines do.
- A publisher's send lane writes an object straight to the transport while it has nothing queued and the stream takes it without waiting (`MOQTSession.stream_write_nowait()`); it queues only under backpressure, so order is unchanged.
- A peer whose Forward State returns to 1 mid-group continues that group at its next object, on a new stream with FIRST_OBJECT clear, when the track's FETCH history holds the group's head (`SendLane.resume()`); otherwise it waits for the next group. Other peers are untouched.
- loopback_bench `--fanout` builds objects as the generator does; `--per-peer-props` builds their properties per subscriber, as LOC media tracks do.
- A drained stream write that fails inside the transport ends that stream (or its producer, if the session is closing) instead of returning as if it succeeded; unexpected failures log a WARNING.
- A `PublishedTrack` answers FETCH only when given `fetch_history_bytes` (was 1 MiB by default); without it FETCH is refused with NOT_SUPPORTED. The MSF catalog track keeps 64 KiB.
- pub_bench and pub_server `--fetch-history BYTES`: history kept to answer FETCH (default 0; pub_bench `--prefill` sets 1 MiB).
- pub_media `--fetch-history BYTES`: its media tracks keep that much history to answer FETCH (default 0: FETCH refused); `LocTrackPublisher` takes `fetch_history_bytes`.
- The session close line names who closed, the code (with its H3 or MoQT name), the peer address and whether MoQT setup completed; a WebTransport H3_NO_ERROR (0x100) close logs INFO, a peer error close one WARNING (no separate QUIC ERROR line), our own error close ERROR.
- Raw QUIC session closes send and record their reason phrase; a transport close is logged by its QUIC name (e.g. CONNECTION_REFUSED (0x2)), not a MoQT one. Needs aiopquic's close kind; older aiopquic keeps the MoQT names.
- Requires aiopquic 0.7.0: datagram priority, the server bind host, close kinds and reasons, the local close cause and congestion-control options need it (0.6.x silently ignored the first two).
- Draft-14 is deprecated and will be removed in 0.15.0; until then it still negotiates and stays in the default offer.
- aiomoqt-relay `--pause-after SEC` (default 60, 0 = never): a track no subscriber has forwarded for that long is paused upstream (Forward State 0) and resumed by the next subscriber; `--catalog-probe` catalogs keep flowing.
- The LOC producer keeps numbering frames while paused (Forward State 0), so its Largest keeps moving; nothing is sent or kept.
- A LOC track with a FETCH history (pub_media `--fetch-history`) keeps the group in progress while paused and resumes it mid-group, so a joiner's FETCH or fill starts on its key frame at once.
- aiomoqt-relay: a subscriber that resumes a paused track gets the publisher's live Largest (from its REQUEST_OK, waited up to 1 s), not the pre-pause one, and no objects from before the pause (or the publisher's Largest at the pause) in its joining FETCH or fill; a group the publisher went on producing while paused is served, not fenced.
- aiomoqt-relay: a d20+ fill the resume fence leaves empty is opened and reset (§3.4.1) instead of never opened.
- aiomoqt-relay: a track paused since its PUBLISH (forward=0, as after a relay restart) is resumed the same way, so its first subscriber gets the publisher's live Largest, not the PUBLISH's.
- aiomoqt-relay: an upstream FETCH that succeeds with no objects is passed on as FETCH_OK and an empty stream (a fill: an empty stream), not INVALID_RANGE or a reset.
- aiomoqt-relay: a FETCH or fill range reaching into a pause's gap is fetched from the publisher instead of answered short from the cache.
- aiomoqt-relay: a subscriber that resumes a track before the pause's REQUEST_OK arrives still gets the open group in its joining FETCH or fill, not a reset.
- aiomoqt-relay: a track that ends, gets PUBLISH_DONE or turns malformed after a newer publisher took its name no longer removes the newer track.
- aiomoqt-relay `--config PATH` reads flags from a TOML file keyed by long flag name; command-line flags override it, unknown keys and wrong types are errors. The deploy reads `relay.toml`.
- aiomoqt-relay drains on SIGTERM/SIGINT: it refuses new sessions, sends GOAWAY (`--goaway-uri`, default empty) and waits up to `--drain-timeout` before exiting; a second signal exits at once. pub_media `--reconnect` redials at once on GOAWAY, to its New Session URI if given.
- aiomoqt-relay turns away new sessions from SIGTERM until it exits, and its closes reach the peers before the transport stops; a refused session logs no ERROR. `MOQTServer.close_sessions()` also closes sessions arriving while it waits; `refuse_sessions()` turns them away from then on.
- A WT client refused during setup raises the session's close as MOQTException instead of being cancelled.
- Ending one track, or cancelling or timing out a wait on it or on `async_closed()`, no longer ends other tracks' `wait_closed()` or the session's close signal.
- `Track.request_id` and `PublishedTrack.request_id` are None until a request is assigned (were 0); request ID 0 now gets its PUBLISH_DONE.
- A peer request ID arriving after many later ones is accepted; only a repeat, or one older than the last 4096 IDs seen, closes the session (was 64 behind the largest).
- A cancelled subscription, from either side, releases its receive state after the PUBLISH_DONE grace, including timing watches, stream-end handlers and default priority.
- Track discovery accepts only a PUBLISH inside the requested namespace.
- `SubscribedTrack.unsubscribe()` cancels the subscription and ends `wait_closed()`, with `cancelled` set and `completed` False.
- `SubscribedTrack` records a PUBLISH_DONE that arrives right behind its SUBSCRIBE_OK; `wait_closed()` returned only at session end.
- adaptive_bench bw mode controls on the subscriber's own windowed p90 (it was a percentile of interval means), and an empty window reads n/a, not 0 ms; CSV latency columns are `win_*` (bw) or `worst_*` (subs).
- adaptive_bench subs mode counts a subscriber only while it receives at least half its rate, and checks the delivering total against `--shortfall-ratio`; the high-water mark counts those subscribers.
- adaptive_bench exits nonzero when it received no data or its publisher never published, and 130 when interrupted.
- `--cc-algo`, `--max-queued-bytes`, `--max-inflight-bytes` and `--keepalive` reach every adaptive_bench worker, and the budget flags now apply in load_sim, pub_media, sub_bench and sub_media (`cli.transport_kwargs`); banners show them. load_sim gains the grid's session flags.
- load_sim counts connect and setup failures as failed joins, with their cause, and a join stopped midway as neither.
- Split-host adaptive_bench (`--role sub`) acts on p90 over a running baseline, cancelling a constant clock offset.
- TrackStats and adaptive_bench keep per-group loss state for the last 64-80 groups only; with `group_loss` a skipped group id counts as a whole group lost; adaptive_bench's loopback loss is windowed; snapshots carry `dt` and `lat_n`.
- Congestion control defaults to `bbr` (BBRv3) in `MOQTClient`, `MOQTServer`, aiomoqt-relay (was `cubic`), the tools and the examples, whichever aiopquic is installed.
- Datagram tracks publish over WebTransport: `datagram_max_payload()` reports the WT session's ceiling, and `-D` is accepted over `https://`.
- aiomoqt-relay: a datagram object too large for a subscriber's session is dropped for that subscriber (it no longer raises, or falls back to streams); status counts each session's `dgram_drops`.
- Malformed input is a protocol error: a control message that does not decode, or an invalid FETCH object (formerly a stream reset), closes the session with PROTOCOL_VIOLATION and a short reason; an Object whose Properties do not parse resets its stream as a malformed track; a length past the message is refused before it is read; invalid UTF-8 in a reason phrase is replaced, not an error.
- pub_media exits 69 when no relay is reachable or every relay is lost, and 70 on an internal error or a source it cannot read (both were 1); `--help` lists the codes, and a relay that has not answered within 10 s counts as down.
- pub_media `--stats-json`: `ready` only once a relay is up.
- pub_media on SIGINT/SIGTERM: after PUBLISH_DONE on each track it withdraws an announced namespace, refuses SUBSCRIBE and FETCH arriving meanwhile, and closes its sessions, within about a second.
- pub_media `--reconnect`: a lost relay is redialled 1, 2, 4 … s apart (at most 30 s) at the draft it negotiated and published to again while the media timeline runs on; `@mtt` events `endpoint_lost` and `endpoint_up`.
- `session.drain()` refuses the peer's later SUBSCRIBE and FETCH (GOING_AWAY from d18, INTERNAL_ERROR before); `FanoutPublisher.add_session()` adds or restores a relay mid-run.
- pub_media `--ts`: a video frame is sent when its last TS packet arrives, not when the next frame starts, so LOC video latency no longer reads one frame high.
- pub_media `--ts-cadence fps=N[/D],gop=M`: a fixed-cadence `--ts` source sends TIMESCALE 1000 × fps (N for a fractional rate) and TIMESTAMP_MAPPING, with OBJECT_TIMESTAMP only off schedule.
- pub_media `--ts` catalog: framerate from `--ts-cadence` or the PES timing, bitrate from `--catalog-bitrate` or measured, instead of a fixed 2000000 and no framerate.
- pub_media `--init-data catalog|track|object` places LOC decoder config in the catalog only, a Track Property, or each group's first object; LocTrackSubscriber reads it from Track Properties too.
- pub_media `--no-catalog` publishes no catalog track (LOC only).
- pub_media `--annexb`, implied by `--no-catalog`: LOC H.264/H.265 video as Annex B with the parameter sets in every key frame, catalog codec avc3/hev1, no VIDEO_CONFIG; sub_media accepts Annex B payloads.
- Data streams use their track's publisher priority as the transport band, FIFO within a band (`MOQTPeer.stream_scheduling`, `PublishedTrack(stream_scheduling=)`, aiomoqt-relay `--stream-scheduling` select round_robin); undeclared streams sit at the neutral 128, and pub_media declares audio 64 above video 128.
- Limits on what one peer can open: a refused or cancelled request frees its state (at d18 its request stream now closes; 512 refusals used to exhaust the stream credit); d14/d16 MAX_REQUEST_ID is raised only while the peer holds under `MAX_OPEN_PEER_REQUESTS` (1000) open; aiomoqt-relay `--max-namespaces-per-session` (256) and `--max-subscriptions-per-session` (1024) refuse past them with EXCESSIVE_LOAD, and status shows each session's counts.
- aiomoqt-relay: cache and send lanes charge each object its properties and record overhead as well as its payload, the cache has a hard ceiling of `--cache-bytes` plus 32 MiB, and a send lane counts bytes its subscriber's streams still hold in the transport.
- aiomoqt-relay: a send lane that completes no write for 10 s logs one `lane stalled` WARNING naming what it waits on, and an INFO line when it moves or ends; status shows `lane_stalled_s` and `lane_stalls`.
- aiomoqt-relay: a full TX ring delays a subgroup stream's header instead of dropping it; a header that cannot be written resets its stream.
- aiomoqt-relay: each subscriber has its own bounded send lane, so a slow subscriber no longer throttles a track for the others or starves a late joiner; past the bound it loses whole groups, their streams reset; status shows each subscriber's lane depth and sheds.
- A control message that closes the session (such as a request at the MAX_REQUEST_ID ceiling) no longer logs a second close as a parse failure.
- aiomoqt-relay dashboard: a live track takes the history slot of the track ended longest, so busy relays keep charting their live tracks.
- aiomoqt-relay dashboard: every tile has a sparkline, Groups/s and Objects/s plot delivered and received on one scale, and Drops follows Loss; status history adds publishers, namespaces, drops and the delivered group and object rates.
- aiomoqt-relay: a publisher's session closing sends each namespace subscriber one NAMESPACE_DONE, not two; strict players closed the session on the second.
- aiomoqt-relay deploy: congestion control `bbr` (BBRv3) instead of the relay's `cubic` default.
- Data streams: an object spanning several chunks is parsed once its bytes have arrived, not again on every chunk.
- d20/d22 FILL_PARAMETERS: a Length-prefixed value is read as a counted block when one ends exactly at the Length, else as bare parameters (moxygen's form), so a counted block of ten or more parameters decodes.
- DEBUG logs no longer report each received stream data chunk, or the QUIC handshake completing, as an unhandled QUIC event.
- loopback_bench `--fanout`: the publisher writes through `produce()` and its per-subscriber send lane, as LOC media tracks do.
- loopback_bench and sub_bench print the interval still open when the run ends, so `-t N` reports through second N.
- SubscribedTrack discovery: a refused SUBSCRIBE_TRACKS raises its MOQTRequestError at once, and `subscribe(expected_trackname=...)` waits for that track's PUBLISH, naming the tracks offered if it times out; moq_interop_client namespace-discovery uses both.
- Interop tier: Nokia d18 and d22 on their current ports; quichemoq, moqtail d18, quicr-west WT and moxygen d14 dropped; per-relay load_sim namespace and XFAIL reasons.
- A publisher session answers SUBSCRIBE_TRACKS itself: a PUBLISH for each attached track under the prefix, and for each attached while it is open, filtered by TRACK_PROPERTY_FILTER; an application handler for the type still answers instead. PublishedTrack.publish() sends no second PUBLISH while one is bound on the session.
- Logging: a TRACE level below DEBUG holds per-object, per-chunk and wire-hex detail; category loggers `aiomoqt.control`, `.data`, `.fetch`, `.transport`, `.relay`; tools take `--log-level` and `--log CAT=LEVEL`, `AIOMOQT_LOG` the same spec; the relay's SIGUSR1 steps INFO, DEBUG, TRACE.
- aiomoqt-relay `--catalog-probe` (on in the deploy): the relay subscribes to an announced or published namespace's catalog at once, so the dashboard's play button shows before anyone plays it.
- The interop relay is now aiomoqt-relay: an `aiomoqt-relay` command (`moq-interop-relay` still works), and the deploy's container is `aiomoqt-relay`.
- aiomoqt-relay: `--cache-bytes` (default 256 MiB) caps the object cache across all tracks, evicting the least recently used track's oldest group; status totals `cache_budget`, `cache_bytes`, `cache_evictions`.
- Servers bind the address they are given (aiopquic 0.7.0): `--bind` and `MOQTServer(host=...)` default to all interfaces, IPv4 and IPv6; `0.0.0.0` is IPv4 only; an address or hostname binds only that. The image passes `--bind` only when `MOQT_BIND` is set.
- aiomoqt-relay: a REQUEST_UPDATE that arrives while its SUBSCRIBE waits on the upstream is answered after the SUBSCRIBE_OK instead of ahead of it with NOT_SUPPORTED; update replies log `MOQT send:` at INFO.
- TIMESTAMP_MAPPING's four integers are vi64 at every draft, so the value survives relays that bridge d16 and d18 sessions; d16 sessions still read the RFC 9000 form older peers send.
- `--compat missing-request-credit`: a d14/d16 peer whose SETUP has no MAX_REQUEST_ID (the Oracle relay) leaves our requests uncapped, with one WARNING, instead of capped at 0; a MAX_REQUEST_ID that arrives is still honoured. `all` includes it.
- `publish_namespace_ok()` replaces the misspelled `publish_namepace_ok()`, which stays as an alias; a d16+ SETUP send log names the draft instead of a d14 version; bench latency is marked as a clock offset when its 1st percentile is negative, so a wall-clock step no longer is.
- Timing: any TIMESTAMP_MAPPING anchor is valid, including the timestamp draft's zero-based and pre-2000 examples; sub_media `--analyze` reports a track whose computed capture times are not within a day of now as media time (no latency) with one WARNING, and defaults to `--timestamp-errors report`, so a malformed track is reported and kept rather than cancelled.
- Datagrams share the neutral data band (129) instead of picoquic's 9, so a datagram track no longer strictly outranks stream data (needs aiopquic with `set_datagram_priority`, 0.7.0).
- moq_interop_client: namespace-discovery, publish-track-only and publish-track-subscribe report SKIP, not a failure, when the relay refuses PUBLISH as NOT_SUPPORTED.
- moq_interop_client prints each TAP result as its case finishes, and when SETUP cannot complete it fails the remaining cases unrun instead of waiting out each timeout.
- aiomoqt-relay: a subscriber that joins as the publisher ends the track still gets its cached objects.
- A failed d20+ fill keeps its FETCH_HEADER on the reset (RESET_STREAM_AT), so the subscriber sees the failure at once instead of at its timeout.
- pub_server and adaptive_bench (subs mode) take `--video RES`, like pub_bench; with it `-r` is the frame rate (default 30) and `-g` the GOP length in frames (default 1 s), and `-s`, `-P` and `-D` are refused instead of ignored.
- sub_bench and loopback_bench `--verify-payload [N]` check each received object (or every Nth) against the bench layout and fail the run on a mismatch; generated objects now carry their size (`{group}.{object}.{size}|`) and video frames the counting filler.
- moq_interop_client publish-track-subscribe waits for the PUBLISH reply before subscribing, so a relay slow to answer no longer turns a pass or a NOT_SUPPORTED skip into a failure.
- pub_media stats: each track reports `forwarding`, its peers at Forward State 1 taking objects, and a subscribed track nobody forwards shows ` · paused`.
- pub_media: a lost session's catalog emitter is cancelled when the session is dropped, instead of left pending until garbage collection.

## v0.13.3

- FETCH at d16 and d18: objects carry no Object Status and status objects are not sent. aiomoqt 0.13.2 and earlier send one, so a FETCH from such a publisher that includes a status object does not parse.
- PublishedTrack: a whole-group FETCH of a group no longer in the history ends its End of Unknown Range at a valid Object ID; at d16 it failed after FETCH_OK and the FETCH hung.
- d20/d22 FILL_PARAMETERS is sent length-prefixed (Length, then a counted parameter block), as the drafts define, so join() and joining FETCH work through third-party relays; the count-only form is still read.

## v0.13.2

- pub_media: the `player:` line is printed only when `--player-base` or `AIOMOQT_PLAYER_URL` is set; the localhost default is gone.
- Bench and media stats: a negative latency within 1 ms is rounding on one clock and no longer warns or marks a clock offset.
- Relay: the listening line reports all interfaces, which is what aiopquic binds whatever `--bind` says.
- README: the subscribe and handler examples match the API. server_example: `-Q` serves raw QUIC, `-Q -W` both on one port; `--retry` is gone.
- `await_publish()` and `await_namespace()` queue at most 1024 announcements; past that the oldest is dropped, with one WARNING per run of drops.
- Fan-out: a lane that sheds objects at a group boundary resets the truncated subgroup instead of ending it with END_OF_GROUP and FIN.
- `max_object_bytes` on MOQTClient and MOQTServer (default 64 MiB): a data stream declaring a larger object gets STOP_SENDING EXCESSIVE_LOAD, and more than 4x that held in incomplete objects closes the session with INTERNAL_ERROR.
- A data stream on a track alias that nothing binds within 5 s gets STOP_SENDING CANCELLED.
- pub_media `--loop` with CMAF: tfdt follows the paced timestamps, so audio no longer drifts from video when the clip's last audio frame is short.
- Relay: the first subscriber no longer narrows the upstream subscription; Next Object with nothing cached starts at {0, 0}, unfiltered subscribers get cached objects, and an earlier start is fetched upstream.
- adaptive_bench and load_sim: worker processes ignore Ctrl-C; the parent stops them.
- Relay status: each session reports `rtt_min_ms` beside `rtt_ms`.
- Relay status: a session's `loss_pct` is null unless the relay delivers to it; publisher sessions no longer read ~60% loss from unacked ACK-only packets.
- PublishedTrack (d18): a REQUEST_UPDATE read together with the PUBLISH reply no longer has its Forward State undone by that reply, which left the track paused with subscribers waiting.
- load_sim: Ctrl-C during startup no longer hangs: the handler is installed before workers fork, and unread shard commands do not block exit.
- load_sim: an interrupted run prints its verdict and exits 130.
- loopback_bench: `--cert` without `-k` verifies against that cert, and a run with no objects exits 1.
- load_sim: Ctrl-C during startup exits 130 without a traceback.
- The `test` extra installs jsonschema, so CI runs the agent-spec tests.
- moq_interop_client `fetch` and `join`: the client publishes a live track through the relay and passes only when the FETCH or joining FETCH returns its objects; a refusal now fails.
- loopback_bench: `-k/--insecure`; it verifies the certificate when `--cert` is given without `-k`.
- adaptive_bench: latency and jitter with no samples print n/a, not 0.0us.
- load_sim: `--draft` takes 14-22 or a comma list, as the other tools do.
- Relay: an unusable `--control` path exits with a one-line error.
- adaptive_bench `--mp` and relay runs: rates divide by the time measured so far, not a fixed 5 s, so early intervals no longer read as a shortfall.
- relay_probe and moq_interop_client: Ctrl-C exits 130 without a traceback.
- PublishedTrack: a producer task that fails as the session closes is logged at DEBUG, not reported as "Task exception was never retrieved".
- `MOQTServer.close_sessions()`; the relay and pub_server close their sessions on SIGINT and SIGTERM, so peers see the close at once instead of at the idle timeout.
- Latency reports (TrackStats tools, sub_media `--analyze`/`--report`, adaptive_bench): a negative latency prints a one-time clock-offset warning and is marked "(clock offset)"; the figures are kept and show their sign.
- sub_bench exits 1 when it cannot connect or receives no objects, and `-t` bounds connecting; pub_bench exits 1 with a one-line error on a dead port, also within `-t`.
- adaptive_bench: Ctrl-C in its first half second exits cleanly instead of raising UnboundLocalError.
- pub_server: `-Q -W` serves raw QUIC and WebTransport on one port; the subscriber hint uses `-N` and lists a URL per transport.
- CLI: a short flag means one thing on every tool. adaptive_bench `-p` is now `--loopback-port` and `-l` is `--latency-threshold`; relay_probe `-f` is `--relays-file`.
- Tools and examples: `-h`, `-?` and `--help` all print help; relay_probe, moq_interop_client, moq_interop_relay and moqtest_origin gain `-?`.
- pub_media: H.265 video from `--mp4` (hvc1/hev1; loc, cmaf, locmaf) and `--ts` (stream type 0x24, parameter sets in band, catalog codec `hev1`).
- pub_media: `--stats-json` writes `@mtt <json>` events to stdout (ready, stats, endpoint_lost, done) and human output to stderr.
- pub_media: SIGTERM and SIGINT end every track with PUBLISH_DONE, drain 1 s and exit 0.
- Delivery: an object datagram over the session's datagram limit raises `DatagramTooLarge` and is never sent or streamed; a produce() track then ends with PUBLISH_DONE INTERNAL_ERROR, and pub_media exits 64.
- pub_media: `--audio-frames-per-group N` (one object per frame, N per group; a CMAF fragment of N chunks) and `--audio-subgroups group|object`.
- pub_media: `--video-subgroups object` sends each video object on its own subgroup stream (subgroup ID = object ID).
- pub_media: the stats line counts objects produced and reports frames the track discarded (waiting for a key frame, Forward State 0) as `discarded`.
- pub_media: Opus audio from `--ts` and `--mp4` (loc, cmaf, locmaf), one object per Opus packet; catalog codec `opus`.
- Relay: SUBSCRIBE_TRACKS with TRACK_PROPERTY_FILTER is offered only the tracks whose Track Properties pass it; its other Range Filters filter each resulting subscription.
- Relay: d20/d22 SETUP advertises MAX_FILTER_RANGES 16 and applies SUBGROUP, OBJECTID, PRIORITY and OBJECT_PROPERTY Range Filters per subscriber on live objects, cache replay, fill streams and FETCH; REQUEST_UPDATE replaces or removes them; `MOQTServer(max_filter_ranges=)`.
- Relay: FETCH and fill streams served from the cache send each group's objects in Object ID order across subgroups.
- Relay: a FETCH, joining FETCH or fill the cache cannot serve goes to the session that PUBLISHed the track, not only to namespace publishers.
- Fan-out: each object is encoded once per header state and the bytes shared by every peer in that state (datagrams: per alias and draft codec).
- SubscribedTrack: a timing-malformed object that arrives before SUBSCRIBE_OK is processed cancels its own track, not alias 0.
- Relay: status files are encoded with json's C encoder.
- Relay: status bit rates are integers and milliseconds carry two decimals.
- Relay: platform.json is rewritten every 5 s instead of every 2 s.
- `aiomoqt/AGENTS.md`, shipped in the wheel, is a short guide for agents using the package; the repo-root `AGENTS.md` is the contributor guide.
- pub_media: the stats line reports frames shed per relay with one relay too.
- PublishedTrack: a SUBSCRIBE, PUBLISH_OK or update that finds the peer's fan-out lane stopped replaces it instead of ignoring the duplicate.
- Fan-out: a lane whose write raises logs a warning with the track and peer, resets the open group and resumes at the next group; cancellation still ends it.
- Fan-out: a group reset while its subgroup write is suspended (PUBLISH_OK FORWARD=0 racing the first header) abandons that write instead of killing the peer's lane.
- Relay: a d20/d22 Relative Start subscription carries its Location Filter upstream; before d20 the relay fetches the current group's head from upstream, and a subgroup stream it cannot deliver whole from the subscription's start is reset, not FINed.
- PublishedTrack: a subgroup stream opening mid-group (Forward State resumed) sends the group's earlier objects from the FETCH history, or is reset when the history lacks them; `SubscribedTrack.subscribe(location_filter=…)`.
- STOP_SENDING on one subgroup stream ends that stream only: the relay and PublishedTrack skip the rest of that subgroup and keep the subscription; the write raises `MOQTStreamStopped` (a `CancelledError`) while the session lives.
- Relay: d20/d22 FILL_PARAMETERS on a SUBSCRIBE or REQUEST_UPDATE opens a fill fetch stream, from the cache or an upstream FETCH, reset when neither holds the range or reporting a Timed-Out gap under FILL_TIMEOUT; none while paused; counted in PUBLISH_DONE.
- d20/d22: a length-prefixed FILL_PARAMETERS value may hold bare parameters with no Number of Parameters, and may be empty.
- `PublishedTrack(track_properties=)`: top-level Track Properties on PUBLISH, SUBSCRIBE_OK, FETCH_OK and the TRACK_STATUS reply, beside `immutable_properties`; a type in both is refused.
- `SubscribedTrack` keeps the Track Properties of its SUBSCRIBE_OK or PUBLISH (`track_properties`, `immutable_properties`, merged `properties`, `property_duplicates`); `take_track_properties()` takes a FETCH_OK's; `MediaSubscriber.properties(name)`.
- `session.subscribe(on_reply=)`: called with the SUBSCRIBE_OK as it is parsed, before the track's first object.
- `utils.timing`: one capture-time resolver (draft-frindell-moq-timestamp-00 on a wall-clock track, then LOC TIMESTAMP without a LOC TIMESCALE, then bench 0x20); `SubscribedTrack.timing` holds the track's context.
- sub_bench, loopback_bench, adaptive_bench, load_sim, the agent reader and sub_media `--analyze`/`--report`/`--inspect` take latency from the resolver and report its source per track.
- sub_media `--analyze`: a LOC TIMESCALE seen on any object (or as a Track Property) holds for the track, so `--loc-timescale` streams no longer mix µs and ticks.
- Malformed draft-frindell-moq-timestamp properties (duplicates, wrong scope, TIMESCALE missing or 0, TIMESTAMP_ORIGIN without CLOCK_ID, a mapping that is not four integers, a timestamp outside 0..2^64-1) cancel the subscription (MOQT §12.1); `SubscribedTrack(timestamp_errors='report')` and `--timestamp-errors report` on sub_bench, loopback_bench and sub_media keep receiving and count them.
- Key-Value-Pair blocks decoded in Python (control messages, datagrams, FETCH) mark repeated types in `KeyValuePairs.duplicates`.
- Wire conformance: draft-frindell-moq-timestamp TIMESCALE, CLOCK_ID, TIMESTAMP_ORIGIN, TIMESTAMP_MAPPING and OBJECT_TIMESTAMP against hand-derived bytes at d16 and d18, valid and malformed.
- `PublishedTrack(timestamps='loc'|'frindell'|'both')` and `--timestamps` on pub_bench, loopback_bench and pub_server: generated objects can carry draft-frindell-moq-timestamp timing (paced: TIMESCALE + TIMESTAMP_MAPPING + zig-zag correction; `-r 0`: explicit OBJECT_TIMESTAMP in µs); LOC 0x10 stays the default.
- pub_media `--timestamp-mapping`: TIMESCALE and TIMESTAMP_MAPPING Track Properties on a fixed-cadence track (the mp4's own timescale, the tone at 48 kHz) with OBJECT_TIMESTAMP only off schedule, explicit OBJECT_TIMESTAMP on live and irregular-GOP sources, and a capture-time prft on each CMAF/LOCMAF group start; LOC TIMESTAMP is unchanged.
- pub_media: paced feeders share one start and wall clock.
- Relay: the object cache keeps its 8 newest groups when group IDs skip; a timestamp-numbered catalog no longer loses its previous group, which reset fills the cache could serve.
- Release regression: manual suite `moqdev-smoke` runs moq-dev's relay smoke against aiomoqt-relay in Docker.

## v0.13.1

- Relay: a track's Track Properties from PUBLISH or the upstream SUBSCRIBE_OK are cached and sent unchanged on its SUBSCRIBE_OK, PUBLISH, FETCH_OK and TRACK_STATUS replies, the newest set replacing the last; from d18 a Mandatory Track Property gets UNSUPPORTED_EXTENSION.
- Relay: the dashboard learns a namespace's catalog format only from catalog objects it relays, and no longer sends publishers TRACK_STATUS and FETCH for a `catalog` track.
- A WebTransport SETUP sent with no WT-Protocol logs the peer's address in its error line.
- Relay: a FETCH from the cache serves exactly its range (a whole End Group was cut to its first Object, and d14-d18 served one Object past the End), and FETCH_OK's End Location is the requested End, at most Largest Object; a whole End Group ends at its last Object.
- `serve_fetch()`: from d20 objects with an Object Status (a cached END_OF_GROUP) are not sent, since FETCH carries none; a FETCH that fails mid-stream resets its data stream instead of leaving it open.
- Relay: from d20 a subscription whose Location Filter production has passed keeps going with its streams closed, instead of ending with PUBLISH_DONE SUBSCRIPTION_ENDED, which d20 removed.
- Relay: a d20/d22 REQUEST_UPDATE that changes the Location Filter applies it instead of failing the update.
- Relay: a d20/d22 subscription's Location Filter bounds what it is sent, End Object and relative start included; a start at or before Largest Object replays from the cache.
- Relay: `--control PATH` serves HTTP on a Unix socket; `GET /debug` reports DEBUG logging and `POST /debug` toggles it, for a button behind the private page.
- LOC: self-describing objects carry TIMESCALE only when the track sets one; the default 1e6 made LOC read wall-clock timestamps as media time.
- pub_media: paced sources (mp4, tone, HLS/DASH ingest) stamp each frame with its scheduled wall-clock capture time instead of its send time.
- pub_media `--loc-timescale TICKS`: LOC timestamps as media time at TICKS per second, with TIMESCALE on each group's first object (every object with `--loc-codecstring`); LOC packaging only.
- Requires aiopquic >= 0.6.1: a raw-QUIC client's close no longer creates a phantom server session.
- Logging: each control message logs once at INFO, where it crosses the wire (`MOQT send:` out, `control message parsed:` in); the handlers' repeat lines, control-stream plumbing and the version-from-ALPN line are DEBUG, and `setup complete: draft-N` logs on both sides.
- `MOQTServer(quiet_peers=…)`: a session whose peer's SETUP implementation starts with a listed prefix logs below WARNING at DEBUG.
- Relay: the watchdog names itself in SETUP and its sessions log at DEBUG; three probes in four only complete SETUP; an hourly INFO line counts probes; SIGUSR1 toggles DEBUG logging.
- Relay: d16 SUBSCRIBE_NAMESPACE follows its Subscribe Options; NAMESPACE (0x01) or both (0x02) gets NAMESPACE and NAMESPACE_DONE.
- Relay: d14 namespace subscribers are forwarded PUBLISH_NAMESPACE and PUBLISH_NAMESPACE_DONE.
- Relay: a namespace whose last publisher's session closes is withdrawn from namespace subscribers.
- Publisher: a PUBLISH_OK (d16, d18) or SUBSCRIBE that omits FORWARD starts delivery, the default of 1 (§10.2.12).
- Interop client: the standard run adds subscribe-namespace-lifecycle, namespace-discovery, publish-track-only and publish-track-subscribe.
- CI: release.yml requires green CI and MoQ conformance on the release tree instead of re-running them, publishes the wheel it smoke-tested, and has a `dry_run` input; conformance runs on release branches only, and a new push cancels the run it supersedes.
- Perf: FETCH history records each published object with an append (no hashing); duplicate Locations are resolved when fetched.
- Perf: a subgroup object skips the filter check while its subscription forwards unfiltered, and is encoded with positional calls.
- Perf: an object on an open, unfiltered subgroup stream is written without a coroutine of its own.
- Perf: a received object reaches its callback without the per-object wrapper call; a raising callback still costs only that object.
- SubscribedTrack: an object that arrives before its SUBSCRIBE_OK reaches its own track; the track no longer claims the session-wide `on_object_received`, which sent such objects to whichever track subscribed last.
- `session.join(on_object=)`: the subscription's callback binds as SUBSCRIBE_OK arrives; MediaSubscriber uses it for the catalog instead of the session-wide `on_object_received`.

## v0.13.0

- Requires aiopquic >= 0.6.0 (the 0.6.0 release).
- A control message that fails to parse is logged with its first 64 bytes in hex.
- sub_media: `--analyze` interval rows use the sub_bench / loopback_bench columns; the
  summary is per-track result lines.

## v0.13.0rc2

- Interop client: data-subgroup-basic follows MoQT Test revision 2 (`moq-test` routing prefix, test tuple in the subscribed namespace).
- Publisher: the subgroups of a track start each group together, so a slow subgroup no longer drifts behind and a late subscriber gets every subgroup.
- sub_bench: Lost counts objects missing from whole groups (a lost subgroup, a stream's head or tail), not only in-stream gaps.

## v0.13.0rc1

- Requires aiopquic >= 0.6.0: servers also bind IPv6 when it is usable (IPv4 only, with a warning, when `[::]:port` cannot bind).
- Relay: `--cc-algo` defaults to cubic (about 65% more fan-out than bbr on one worker).
- Relay: the upstream SUBSCRIBE for an unfiltered subscriber omits the filter from d16 (AbsoluteStart {0, 0} at d14).
- Relay status: `platform.json` `transport[]` carries each listener's aiopquic RX wake and worker counters.
- Relay watchdog: a failed self-probe logs those counters, wakes each transport's reader once (Linux) and logs them again.
- Server: a UDP port taken on the IPv6 side ([::]:port) is a warning; IPv4 still serves.
- CI: contribution-runner sweep at d18 and d22 (runner has no d20; its d21 is moqt-21).
- URL: a moqt:// URL with an empty query keeps its `?` in the SETUP PATH (`/moq?`).
- Session: from d20, a request stream FIN'd mid-message closes the session with PROTOCOL_VIOLATION.
- Messages: a parameter outside its message's scope (e.g. inside FILL_PARAMETERS) closes before its value is decoded.
- Session: from d20, a FIN on a SUBSCRIBE_NAMESPACE or SUBSCRIBE_TRACKS stream does not cancel it; the request is answered.
- Session: from d18, `publish_namespace()` and `publish()` raise ValueError for a namespace whose first field starts with `.`.
- Messages: FILL_PARAMETERS is sent as Number of Parameters then Parameters, no Length (moq-transport PR #2015); the length-prefixed form is still read.
- Relay: each object is encoded once per stream state and shared across subscribers; `SubgroupHeader.advance()` / `encoding_state()`.

## v0.12.0

- Relay: a subscriber whose session closes under a write is dropped; forwarding for the track no longer stops, which left later subscribers with nothing and the queue growing without bound.
- Session: a reply to a request the peer already cancelled is dropped (logged at DEBUG) instead of raising.
- Relay status: FETCH payload bytes served from the cache and from upstream as `tracks[].fetch_cache_bytes` / `fetch_upstream_bytes`, relay-wide in `totals`, with `totals.cache_efficiency`.
- Relay: error replies are encoded for the subscriber's draft (d14 FETCH_ERROR used d16 codes);
  an upstream refusal reaches the subscriber with its own code and reason, not DOES_NOT_EXIST.
- `canonical_stream_reset()`: the StreamResetCode a received reset code means at a draft.
- Relay: an upstream subgroup-stream reset reaches each subscriber in its draft's code (d16 0x4 UNKNOWN_OBJECT_STATUS was sent to d18 as GOING_AWAY).
- Relay: concurrent subscribers to a track share one upstream SUBSCRIBE.
- Relay: a PUBLISH crossing its pending upstream SUBSCRIBE on that session cancels the SUBSCRIBE and is answered with the waiting subscribers' Forward State (§5.1).
- Relay: an upstream DUPLICATE_SUBSCRIPTION refusal waits up to 1.5 s for that publisher's PUBLISH.
- Relay: a PUBLISH beside an established upstream subscription on its session is refused DUPLICATE_SUBSCRIPTION.
- Relay: an upstream subscription never replaces a track a PUBLISH holds.
- Relay: no reply to a SUBSCRIBE the subscriber cancelled while it was held.
- `MOQTSession.peer_address`: the peer's (host, port), None while unknown or with an aiopquic that cannot report it.
- Relay status: peer IP addresses (no port) as `namespaces[].origin_addr`, `tracks[].origin_addr`, `tracks[].subscriber_list[].addr` and `sessions[].addr`.
- Relay: one INFO line per session with its full address when first seen.
- Relay `--log-dir DIR`: the log also goes to DIR/relay.log (10 MB x 4 rotation); crash and stall dumps go to DIR/crash.log after a start line.
- Relay: logs `relay: start aiomoqt <ver> aiopquic <ver> pid <n>` at startup.
- Relay: `--status-dir` also writes `platform.json` (host detail from /proc: CPU by mode,
  pressure, memory, disks, interfaces, UDP, the relay's socket and process) and per-track
  history and subscriber lists in `status.json`.
- Requires aiopquic >= 0.5.1.
- One publisher-role subscription per track per session: `publish()` sends no PUBLISH for a track the peer already subscribes to, a SUBSCRIBE crossing our established PUBLISH is refused (DUPLICATE_SUBSCRIPTION; NOT_SUPPORTED from d20), and a PUBLISH reply never changes a SUBSCRIBE's state.
- load_sim fails a group that subscribed but received no objects (`<< NO OBJECTS`) and prints exact `Total objects:` / `Total bytes:`.
- Interop tier: relay-pub-sub fails on zero or missing `Total objects:`.
- Bench workers with `--logdir` write aiomoqt logging to their per-process files (DEBUG with `-d`).
- load_sim runs on macOS; its event queue bound exceeded the platform semaphore limit.
- `tests/relays.json`: quicr-west gates on d18, the only draft it now serves; nokia-d18 stops gating while unreachable.
- `tests/relays.json`: aiomoqt-relay (non-gating, d18/20/22).
- Fix: d14 `request_update()` sends SUBSCRIBE_UPDATE; `start`, `end_group` and `priority` default to the request's SUBSCRIBE.
- Relay: a PUBLISH a held SUBSCRIBE waits for is answered with Forward State 1.
- Relay: the upstream SUBSCRIBE keeps the first subscriber's start (unfiltered = AbsoluteStart {0, 0}), with no End Group.
- Relay status: `subscribers` counts distinct sessions (totals, namespaces, history), `subscriptions` the per-track sum; `sessions[].id` and `tracks[].subscriber_list[].session` link them.
- `MOQTServer(stream_ring_cap=, max_connections=)`: per-stream send buffer and connection limit (aiopquic >= 0.5.1).
- Relay: `--cc-algo` (default bbr), `--max-connections` (default 4096), `--stream-ring-cap` (default 1 MiB) and `--max-inflight-bytes` (default 512 KiB).
- Relay: a publisher announcing a namespace no longer closes another live publisher's track in it; a closed track takes no further objects.
- WT-Protocol negotiation tests follow whichever selection order the installed aiopquic uses.
- d18+: a Redirect naming a track in reply to PUBLISH_NAMESPACE or SUBSCRIBE_NAMESPACE (and SUBSCRIBE_TRACKS from d20) closes with PROTOCOL_VIOLATION.
- Delivery timeouts (§8) on produce() tracks: per subscription the smaller non-zero of the track's (`object_delivery_timeout`, `subgroup_delivery_timeout`) and the subscriber's; a late object resets its subgroup with DELIVERY_TIMEOUT, no reopen, and a late datagram is dropped. d16 DELIVERY_TIMEOUT of 0 closes with PROTOCOL_VIOLATION.
- Stream resets and STOP_SENDING use stream reset codes: a finished subscription, a FETCH_ERROR and a drained PADDING stream (logged at debug) send CANCELLED, unknown or duplicate fetch streams CANCELLED, unparseable streams INTERNAL_ERROR; `stream_reset` / `stream_stop_sending` default to CANCELLED.
- d14/d16: PATH or AUTHORITY in a server SETUP, or in any SETUP over WebTransport, closes with INVALID_PATH / INVALID_AUTHORITY; `client_session_init` over WT and `server_setup` refuse to send them.
- d18+: `session.redirect(msg, ...)` refuses a request with REDIRECT; a namespace-scoped request takes no track name. pub_bench `--redirect`. A message holding a Redirect prints.
- pub_bench `--gaps`: even Group and Object IDs only, each Object with one Prior Group ID Gap or Prior Object ID Gap property.
- d18+: `session.send_padding(size, datagram=)` sends a PADDING stream (lowest send priority) or datagram of zeros; pub_bench `--padding`.
- `subscribe_error`, `fetch_error`, `stream_reset` and `stream_stop_sending` encode a named code for the negotiated draft (`request_error_code`, `stream_reset_code`, `canonical_request_error` in `context`); d14 FETCH_ERROR and d16 UNKNOWN_OBJECT_STATUS get their own values.
- A raising object, fetch-object or fetch-gap callback is caught per object; the rest of the drained batch is still delivered.
- `set_default_stream_priority` on WebTransport no longer recurses; it returns False when the transport has no context default.
- `PublishedTrack` and `LocTrackPublisher` `auth_token` default to None, and pub_bench `--auth-token` to none: a default announce carries no AUTH_TOKEN.
- An empty host in a bare `:port` URL raises ValueError; load_sim, adaptive_bench and relay_probe `--url` exit with a usage error.
- Received Track Properties are validated from d16 (was d18); malformed Immutable Properties close with PROTOCOL_VIOLATION even under `--compat lenient-extensions`.
- A WebTransport client cancelled while closing still detaches its dispatcher and stops its transport.
- The wheel no longer ships `aiomoqt/tests`.
- `AGENTS.md` ships in the package (`aiomoqt/AGENTS.md`; the repo root links to it), refreshed for 0.12.0.
- `PublishedTrack(immutable_properties=)`: sent as Immutable Properties (0x0B) in PUBLISH, SUBSCRIBE_OK, FETCH_OK and the TRACK_STATUS reply (d16+); `publish()` and `subscribe_ok()` take `track_properties`.
- `moq_interop_client.run_tests`: removed the unreachable auto-offer draft-14 fallback.
- Integration tier: loopback-bench draft × transport matrix covers d20 and d22.
- The GHCR image is multi-arch: linux/amd64 and linux/arm64.
- `tests/relays.json` follows the interop runner registry: adds red5-moq-relay (d22); moqtail moves to d18 WT; moq-dev-anon re-enabled at d18/d20 with raw QUIC; cloudflare-d14 adds WT; imquic adds d18; quichemoq enabled at d18; moxygen-fb adds d14 (non-gating); cf-d16-interop removed.
- load_sim fails a group that received under 50% of its expected objects (rate × live-subscriber-seconds while the publisher is up) and prints `expected=` per group and `Expected objects:`.
- Interop tier: relay-pub-sub also fails on a load_sim `RESULT: FAIL`, a missing `RESULT:` line, or a non-zero exit.
- A WebTransport server with no WT-Protocol that receives a d18+ SETUP on a uni stream closes with "SETUP on a uni stream with no WT-Protocol: offer moqt-NN in WT-Available-Protocols".
- Logged messages name Message Parameters from the negotiated draft's table (0x04 is RENDEZVOUS_TIMEOUT from d18); `MOQTMessage.describe(prof)`, `messages.params.param_name`.
- Integration tier: loopback-bench variants run under the runner's own interpreter, not `python` from PATH.
- `aiomoqt.agent` docstring describes what ships; it named an `aiomoqt.mcp` package and `mcp` extra that do not exist.
- WebTransport client teardown waits for the connection to close, so an error close (e.g. WT_ALPN_ERROR) is not dropped by the transport stopping.
- MediaPublisher serves a FETCH from the objects each track published, its FETCH_OK End the end of that range; MediaSubscriber ignores a catalog object older than the one applied.
- A received GOAWAY is recorded (`goaway_received`) and reported to `on_goaway(msg, request_id)`; no new request is sent after a control-stream GOAWAY. `goaway(request_id=)` sends one on a request stream (d18+).
- A SUBSCRIBE_OK or PUBLISH reusing the Track Alias of another track's Established subscription closes with DUPLICATE_TRACK_ALIAS; aliases retire when the subscription ends.
- d14/d16 FETCH_CANCEL resets the fetch stream we serve and cancels its owner; it no longer touches fetches we receive.
- d14/d16: a SETUP without MAX_REQUEST_ID allows no requests until a MAX_REQUEST_ID arrives.
- d18 replies on a request stream answer the request first, then each REQUEST_UPDATE in send order; the stream ending fails updates still waiting.
- join(): the Joining FETCH takes only AUTHORIZATION_TOKEN from `parameters`; `fetch_parameters` for the rest.
- A subgroup reopened on a new stream is accepted, and the old stream's late reset leaves it bound.
- A FIN meeting a full TX ring is queued and retried; subgroup and fetch headers wait for the ring.
- A truncated subgroup (abort, lane shed or Forward State 0, LOC pause) is reset with CANCELLED, not ended with END_OF_GROUP + FIN.
- A reset or STOP_SENDING meeting a full TX ring is queued and retried, not raised.
- `tests/relays.json`: non-gating d20/d22 targets (moxygen-fb, imquic, nokia-d22, moqtail-d22,
  stitcher-moq).
- SERVER_SETUP carries MOQT_IMPLEMENTATION at d14/d16; `implementation=` on client and server
  sets it, `None` omits it.
- WebTransport client settles its draft from the server's WT-Protocol, or d14 in-band when
  there is none and d14 was offered; otherwise it closes with WT_ALPN_ERROR and raises
  `MOQTNegotiationError`, pins included.
- Relay: a d20+ PUBLISH is answered with an EXPIRES-only PUBLISH_OK, Forward State following in
  a REQUEST_UPDATE; the PUBLISH_OK it built failed to encode.
- Relay: the default `--draft` is the library's `MOQT_DEFAULT_DRAFTS`; `$DRAFT` still pins it.
- Relay: `--status-dir DIR` writes `status.json` every 2 s for a dashboard: sessions,
  namespaces (MSF/CMSF/LOCMAF from the catalog), tracks, subscribers, bandwidth, host metrics.
- d20-d22 FETCH: standalone FETCH is sent and served, the range in LOCATION_FILTER with an
  inclusive End; `fetch(location_filter=)`.
- d20-d22 join(): SUBSCRIBE at the Next Object with FILL_PARAMETERS; joining_fetch() is a
  REQUEST_UPDATE with FILL_PARAMETERS.
- d20-d22 fill fetch streams are served from the object history (`session.serve_fill()`),
  counted in PUBLISH_DONE, and accepted on receive; an empty fill opens no stream.
- d20-d22 FILL_TIMEOUT reports objects the history dropped as End of Timed-Out Range.
- `on_fetch_gap` receives End of Range markers.
- A FETCH_OK ending before the FETCH's Start closes the session, at every draft.
- A fetch object referencing a prior Subgroup or Priority after a leading End of Range marker,
  and an empty FILL_PARAMETERS, are protocol violations.
- LOC: payload carries the private-properties block (0x0A 0x00); --loc-bare opts out.
- WebTransport: the server's `supported_drafts` order picks the draft, as raw QUIC ALPN
  does; a client offering no supported draft is refused at CONNECT (HTTP 400). Needs
  aiopquic > 0.5.0a4.
- Relay: a d18 PUBLISH_NAMESPACE cancelled by its stream, or a d16 PUBLISH_NAMESPACE_DONE
  naming only the request, withdraws the namespace and sends NAMESPACE_DONE.
- Relay: a namespace element containing "/" stays one element; it was split upstream and in
  PUBLISH offers.
- Relay: Forward State and the subscription filter apply per subscriber and REQUEST_UPDATE
  changes them; an AbsoluteRange ends with PUBLISH_DONE SUBSCRIPTION_ENDED, or INVALID_RANGE
  when its End Group is already published.
- Relay: the publisher is raised to Forward State 1 only for a forwarding subscriber (§9.5);
  Largest counts objects received before anyone subscribed (§10.2.11).
- Relay: `--watchdog SEC` exits on an event-loop stall or failed loopback self-probes, for a
  supervisor to restart; the probe runs in a child process, on the newest draft.
- Relay: a joining FETCH that arrives before its SUBSCRIBE is attached waits for it (§10.12.2);
  it was refused with INVALID_JOINING_REQUEST_ID.
- Relay: Largest includes what the upstream SUBSCRIBE_OK reports, so a track served only by
  FETCH anchors a joining FETCH; TRACK_STATUS reports Largest at d16 and d18.
- `SubscribedTrack.largest`: the Largest Location the publisher reported in SUBSCRIBE_OK or
  PUBLISH.
- Relay: an AbsoluteStart/AbsoluteRange SUBSCRIBE starting at or before Largest, or a
  SUBSCRIBE_TRACKS offer, gets the cached objects inside its window first, then live ones.
- Relay: a PUBLISH offered to a SUBSCRIBE_TRACKS subscriber carries LARGEST_OBJECT (§10.2.11).
- Relay: the cache keeps each object's stream shape and datagram mode, and a replay reuses
  them; FIRST_OBJECT is set only on a stream that opens with the subgroup's first object, so
  a subscriber joining mid-subgroup no longer gets it.
- Session: objects for a track alias not bound yet are held (bounded) and replayed on binding.
- LOCMAF packaging (draft-einarsson-moq-locmaf, `locmafVersion` 0.3; a port of Eyevinn/locmaf
  v0.1.1): `aiomoqt.media.locmaf`, `LocmafTrackPublisher`, `LocmafTrackSubscriber`.
- Catalog: `locmaf` packaging and `CatalogTrack.locmafVersion`, required exactly on locmaf tracks.
- `MediaSubscriber` subscribes a LOCMAF track only at a supported `locmafVersion` and with an init.
- `pub_media --packaging locmaf` with `--mp4` or `--input`; `--mp4` audio goes in ~1 s groups.
- `sub_media --packaging` subscribes only that packaging's tracks.
- `sub_media` writes LOCMAF tracks as fMP4 and reports each track's rejected objects.
- `sub_media` writes `<name>.mp4` when several tracks share a role.
- `sub_media --analyze` counts the bytes on the wire.
- `LocTrackPublisher._package()` and `LocTrackSubscriber._unpackage()` hooks for packagers.
- Regression: manual suite `media-locmaf` against Eyevinn's moqlivemock.
- aiopquic floor `>=0.5.0a4`.
- Fix: a WebTransport client connection releases its transport's event dispatcher on exit; each
  one kept its transport, rings and wake fd.
- d20+: SUBSCRIBE and REQUEST_UPDATE carry LOCATION_FILTER, length-prefixed at d20 and typed
  at d22; `subscribe(location_filter=)` sends the forms Filter Type cannot express.
- d20+: a subscription filter is always valid, and its end stops Objects without
  PUBLISH_DONE; `subscribe_done()` defaults to TRACK_ENDED, SUBSCRIPTION_ENDED being gone.
- d20+: PUBLISH_OK carries only EXPIRES; `publish_ok()` sends the changed FORWARD, priority
  and filter in a REQUEST_UPDATE, and `SubscribedTrack` accepts a PUBLISH through it.
- d20+: a PUBLISH answering the peer's SUBSCRIBE_TRACKS carries its FORWARD (1 when absent)
  and subscription parameters, never its AUTHORIZATION TOKEN; a REQUEST_UPDATE of FORWARD
  applies to later PUBLISHes.
- d20+: a REQUEST_UPDATE from an endpoint that may not update the request, or with a
  parameter its request type does not allow, closes with PROTOCOL_VIOLATION; so does a
  REQUEST_OK parameter outside its request's list and a PUBLISH_STATE_NOTIFY from the
  subscriber.
- d20+: REQUEST_UPDATE replies are matched in order, and `request_update()` stays within
  the peer's MAX_REQUEST_UPDATES.
- d20+: Range Filters are refused with INVALID_FILTER (no MAX_FILTER_RANGES is sent) and
  not sent past the peer's MAX_FILTER_RANGES.
- d20+: FILL_PARAMETERS on a track with Objects opens a fill fetch stream and resets it,
  counted in PUBLISH_DONE; the subscription continues.
- d20+: a second SUBSCRIBE to a track on one session is refused NOT_SUPPORTED;
  DUPLICATE_SUBSCRIPTION no longer exists.
- d20+: FETCH is not implemented: `fetch()`, `joining_fetch()` and `join()` raise
  NOT_SUPPORTED, and a peer's FETCH is answered REQUEST_ERROR NOT_SUPPORTED.
- d20+: no END_OF_GROUP past a filter's End Object; GOAWAY carries no Request ID.
- `aiomoqt.messages.params`: the d18, d20 and d22 Message Parameter tables, the
  LOCATION_FILTER and Range Filter codecs, and FILL_PARAMETERS.
- d20+ message shapes: PUBLISH_OK, FETCH, FETCH_OK (inclusive End), PUBLISH_DONE codes,
  GOAWAY, End of Timed-Out Range; `PublishSkipped` names d18's PUBLISH_BLOCKED.
- Tools: `--draft 20|22` (or a list such as `22,20,18`) on pub_bench, sub_bench,
  relay_probe, moq_interop_client, pub_server and moq_interop_relay.
- Sessions complete SETUP at d20 and d22 over raw QUIC (ALPN `moqt-20`/`-22`) and
  WebTransport (WT-Protocol), with the draft settled from the negotiation on both ends.
- d20+: PUBLISH_STATE_NOTIFY is received and logged; the peer's MAX_REQUEST_UPDATES and
  MAX_FILTER_RANGES are recorded.
- Fix: the control-message TX guard refuses to send on a draft without a type table.
- `aiomoqt.messages.d20`: SETUP with the d20 Setup Options (adds MAX_FILTER_RANGES 0x06 and
  MAX_REQUEST_UPDATES 0x08), unknown options ignored, and PUBLISH_STATE_NOTIFY (0x22).
- Drafts 20 and 22 are `MOQTDraft` members; the default offer (`MOQT_DEFAULT_DRAFTS`) is
  22, 20, 18, 16, 14 for clients and servers. Odd-numbered drafts are not supported.
- `pub_server --draft` defaults to the library offer.
- `DraftProfile` rows for d20 and d22, with `location_filter_typed` and
  `relay_forwards_publish_namespace`.
- Fix: `wire_control_type` and `profile_for` raise for a draft without a table; PUBLISH_OK
  fell back to 0x1E, reserved from d20.
- Agent `WriteStats.sent` counts objects written to each peer, not objects queued: nothing for a
  peer that is paused, filtered out or shed. `FanoutDelivery.on_sent` reports each one.
- Agent `PublishSpec.announce` (the default) announces the track's namespace once per session,
  shared by its writers, and serves SUBSCRIBEs for the track; `announce=False` sends a bare
  PUBLISH. `AgentSession.close()` withdraws the namespaces after the writers' PUBLISH_DONE.
- `session.is_announced(namespace)`; a refused PUBLISH_NAMESPACE no longer counts as announced.
- Fix: d14 `publish_namespace_done()` takes a `/`-separated namespace; it raised TypeError.
- `session.fetch(on_object=)` routes that FETCH's objects to its own handler ahead of
  `on_fetch_object`, until its stream ends or the FETCH is refused.
- `AgentSession.fetch(FetchSpec)` returns a reader over the range that is done when the fetch
  stream ends; several can run at once on one session.
- `session.subscribe(on_object=, on_done=)` registers a subscription's object and PUBLISH_DONE
  handlers before SUBSCRIBE is sent; the object handler binds to its alias as SUBSCRIBE_OK is
  parsed, and a refusal or an abandoned wait drops both.
- An agent `Reader` is done once PUBLISH_DONE has arrived and the streams it counts have ended,
  or after `PUBLISH_DONE_GRACE_S`; `Reader.ended` says which. Status objects no longer reach reads.
- Agent `Obj.value` decodes the payload as the spec's `decode` asks (bytes, UTF-8 text, JSON); a
  payload that does not decode raises `DecodeError`, and `Obj.payload` keeps the bytes.
- `AgentSession` raises `Unsupported` for spec values it would otherwise ignore: `TrackRef.relay`,
  a non-zero `delivery_timeout_ms`, a subscriber priority or group order on a publication, a
  publisher priority on a subscription, and reader `on_full` `block` or `error`.
- Fix: an agent `Writer` that drops a group's first object (`drop_new`, `drop_oldest`) drops the
  rest of that group; its later objects went out on the previous group's stream.
- Fix: agent `Writer.flush()` without `timeout=` waits the default deadline; it raised
  AttributeError.
- Fix: agent `Writer.close()` returns on a full queue, once production has ended; a write still
  waiting for room raises.
- Fix: concurrent writes on one agent `Writer` queue in the order they are numbered.
- Fix: `AgentSession` refuses new work as soon as `close()` starts.
- Fix: a publisher writing as its WebTransport stream or session is torn down ends through
  cancellation; it died with an unretrieved `ConnectionError`.
- A session's `auth_token_validator(token, msg)` refuses a d16+ peer request with the
  REQUEST_ERROR code it returns (§10.2.2); a refused REGISTER stays registered.
- USE_VALUE tokens decode to `AuthToken`, bytes carrying its Token Type, and an `AuthToken`
  is sent with its type; plain bytes are still sent as OUT_OF_BAND.
- `pub_bench`: `--token-cache BYTES` advertises MAX_AUTH_TOKEN_CACHE_SIZE, and
  `--token-reject TYPE:HEX:CODE` refuses requests carrying that token.
- CI: the adaptive-mp suites run 20 s and name their failure.
- `PublishedTrack` answers FETCH from a bounded object history (`fetch_history_bytes`,
  default 1 MiB; 0 refuses FETCH as NOT_SUPPORTED): standalone by name, joining against the
  peer's subscription, objects already dropped reported as an End of Unknown Range (§10.12).
- A FETCH on a track with no objects, starting past the Largest Object, or joining a
  subscription with Forward State 0 is refused with INVALID_RANGE (§10.12.2-3).
- `PublishedTrack.prefill(groups)` records groups as already published, for FETCH before any
  subscriber.
- Fix: production numbers groups on from the Largest group, also after an idle restart; it
  restarted at group 0, publishing a Location twice.
- Fix: a `produce()` track's SUBSCRIBE_OK reports its Largest Location; it reported none.
- Fix: REQUEST_OK to a REQUEST_UPDATE carries LARGEST_OBJECT once objects exist, and a
  `PublishedTrack` answers TRACK_STATUS with it (§10.2.11); TRACK_STATUS was NOT_SUPPORTED.
- Fix: a joining FETCH naming no subscription is refused with INVALID_JOINING_REQUEST_ID
  (it was NOT_SUPPORTED); one sent with its SUBSCRIBE is served (§10.12.2).
- Fix: an unknown FETCH type closes the session with PROTOCOL_VIOLATION (§10.12).
- `FetchObject.datagram`: the d16+ Datagram flag (0x40) is encoded and decoded.
- `session.joining_fetch(subscription_request_id, ...)` sends a joining FETCH for an
  existing subscription.
- `pub_bench`: `--prefill GROUPS` and `--no-objects`.
- Fix: a FETCH cancelled while its objects are being sent resets its data stream (§5.2).
- Fix: TRACK_STATUS at d16+ carries no delivery parameters (priority, group order, forward,
  filter), which §10.14 leaves out; one received from a peer still decodes.
- Fix: a d18 REQUEST_OK's Track Properties are read: a TRACK_STATUS_OK carrying them closed
  the session, and on any other reply they now close it with PROTOCOL_VIOLATION (§10.5).
- Fix: d18 Track Properties are checked in SUBSCRIBE_OK, PUBLISH, FETCH_OK and TRACK_STATUS_OK:
  DEFAULT_PUBLISHER_GROUP_ORDER 1-2 and DYNAMIC_GROUPS 0-1, also inside Immutable Properties,
  which must parse (§12.5-12.7).
- Fix: PUBLISH carries LARGEST_OBJECT once the track has objects (§10.2.11), and that Location
  is the subscription's Joining Location; `session.publish(largest=...)` sets it.
- Fix: a `PublishedTrack` sends only the objects a subscription's filter admits (§5.1.2): none
  before its start or past an AbsoluteRange's End Group, a group admitted part-way opens its
  stream without FIRST_OBJECT, and the range ends with PUBLISH_DONE SUBSCRIPTION_ENDED once its
  streams have closed. A REQUEST_UPDATE filter replaces the window.
- Fix: a SUBSCRIBE whose AbsoluteRange End Group is already published is refused with
  INVALID_RANGE.
- Fix: a `PublishedTrack` stops sending to a subscription whose Forward State drops to 0 (§5.1),
  and resets a subgroup stream it cuts short — on a pause or a filter update past it — instead
  of finishing it (§11.4.3).
- Fix: a failed REQUEST_UPDATE ends what it updated (§10.9.1): a track's subscription gets
  REQUEST_ERROR then PUBLISH_DONE UPDATE_FAILED (the REQUEST_ERROR used to FIN the stream), a
  FETCH being served has its data stream reset. A FETCH accepts only a priority update.
- Fix: `await_fetch_done()` called after a fetch stream ended reports how it ended; a reset
  stream read as clean.
- Fix: a SUBSCRIBE for a track whose PUBLISH from us awaits its reply is refused with
  DUPLICATE_SUBSCRIPTION (§5.1).
- Fix: a REQUEST_UPDATE moving a SUBSCRIBE_NAMESPACE or SUBSCRIBE_TRACKS prefix onto another of its
  type is refused with PREFIX_OVERLAP and ends that subscription (§10.9.1-2); an accepted move is
  recorded. `ParamType.TRACK_NAMESPACE_PREFIX` (0x34).
- Fix: d18 TRACK_NAMESPACE_PREFIX carries its Track Namespace as a length-prefixed value, as
  moxygen does; it was sent and read inline, so neither side could parse the other's.
- Fix: a d18 request carrying a Message Parameter its type does not allow closes the session
  with PROTOCOL_VIOLATION (§10.2.1); replies are not checked.
- Fix: after we send a d18 GOAWAY, every new peer request is refused with GOING_AWAY (§10.4).
- `PublishedTrack(auth_token=None)` announces without an AUTH_TOKEN.
- `pub_bench`: `--goaway-after SECONDS`, and `--auth-token` for the PUBLISH_NAMESPACE token (empty
  sends none), `--track-status` to ask for the track's status before publishing,
  `--publish-update` and `--end-after SECONDS`.
- `PublishedTrack.end()`: each subscription's streams close, then PUBLISH_DONE TRACK_ENDED.
- A d18 session answers SUBSCRIBE_NAMESPACE with NAMESPACE for each namespace it announces or
  serves tracks under the prefix, and reports later announcements and withdrawals (NAMESPACE_DONE)
  to it (§6.1).
- Fix: `publish_namespace_done(namespace=...)` at d18 finds the announcement's request; it
  withdrew nothing without a request id.
- Fix: a requester's FIN cancels its SUBSCRIBE_NAMESPACE or SUBSCRIBE_TRACKS and frees the prefix
  (§6.1); we FIN our side.
- `pub_bench`: `--withdraw-after SECONDS`, and `--second-track` to also PUBLISH `<trackname>-2`.
- aiopquic floor `>=0.5.0a2`: a WebTransport close carries its code to the peer, and a
  refused or closed WebTransport session raises a `ConnectionError` like raw QUIC.
- Fix: `pub_media --ts` stamps never run ahead of arrival; the PTS anchor follows the
  least-delayed unit, so a late first unit or a fast source clock no longer reads as negative
  latency.
- Fix: a d18 control GOAWAY whose Request ID has the wrong parity closes the session with
  INVALID_REQUEST_ID (§10.4).
- Fix: a `moqt://` or `https://` URL with an empty host is refused instead of dialling
  localhost (§3.1.1); the tools reject it as a usage error.
- Fix: when the session closes, awaited requests fail with "session closed" and awaited fetches
  end unclean, instead of waiting out their timeout; a request awaited after the close fails
  at once.
- Fix: authorization tokens follow the token cache rules (§10.2.2, §10.3.1.4): an undecodable
  Token closes the session with KEY_VALUE_FORMATTING_ERROR, a registration beyond our advertised
  MAX_AUTH_TOKEN_CACHE_SIZE with AUTH_TOKEN_CACHE_OVERFLOW (in SETUP it is used as a value), a
  repeated alias with DUPLICATE_AUTH_TOKEN_ALIAS, and an unregistered alias refuses its request.
  Registered aliases resolve to their value; REGISTER, USE_ALIAS and DELETE decode to the new
  `AuthTokenRef`.
- Fix: a raw-QUIC client's CONNECTION_CLOSE is sent before the transport stops: leaving
  `MOQTClient.connect()` gives it up to 0.3 s, an error close is sent at once, and a closing
  session sends it before failing its waiters. It was dropped whenever the app exited promptly.
- Fix: the control stream is never closed while the session lives (§3.3): a graceful close no
  longer FINs it first, and a peer's control-stream FIN closes the session with
  PROTOCOL_VIOLATION (it was INTERNAL_ERROR, or ignored when the FIN carried data).
- deps: `aiopquic>=0.5.0a1`; the CI source pin is removed.
- Fix: `verify_tls` / `-k` reach the transport. Clients verify the server's
  certificate by default (aiopquic 0.5.0a1); `verify_tls=False` / `-k` accepts any
  certificate; `MOQTClient(ca_file=...)` trusts a private CA.
- Fix: several `PublishedTrack`s on one session each get their own PUBLISH_OK, SUBSCRIBE and
  updates; before, the last track published took them all.
- `PublishedTrack.attach()` serves a track on a session without announcing it; `publish()`
  attaches before PUBLISH_NAMESPACE, so a SUBSCRIBE that overtakes the reply is served.
- A second track under a full name already published on the session is refused with
  `ValueError` instead of silently taking the first one's SUBSCRIBEs.
- Behaviour change: a SUBSCRIBE for a track the session publishes goes to that track ahead of a
  `register_handler(SUBSCRIBE)` handler, which now sees only names no track serves.
- Fix: a SUBSCRIBE for a name nothing serves is refused with DOES_NOT_EXIST instead of
  acknowledged with SUBSCRIBE_OK.
- Fix: a SUBSCRIBE for a finished track gets SUBSCRIBE_OK then PUBLISH_DONE (TRACK_ENDED)
  instead of no further reply.
- Fix: a subgroup stream that ends before its track registers a stream-end handler is
  reported when the handler registers (within 5 s), instead of never.
- Fix: `moq_interop_relay`: PUBLISH_DONE follows the last object instead of waiting 3 s when
  upstream streams end before the relay counts them; a track that ends while its first
  subscriber attaches still reaches it.
- Fix: `moq_interop_client`: a relay that never forwards PUBLISH_DONE fails
  `data-subgroup-basic` instead of crashing the run; a test that raises is reported as FAIL.
- pub_media: `--input URL` publishes HLS, DASH or anything FFmpeg opens as CMAF tracks;
  `--rendition best|all` (`all` experimental). Needs the `media` extra (PyAV).
- media: `aiomoqt.media.dash` reads DASH (PyAV ships no DASH demuxer); ingest groups follow
  its segments.
- media: `send_frame(group_id=)` opens the named group at a key frame.
- media: `set_chunk_timing()`, `strip_edit_lists()`, `init_codec_string()`,
  `hvcc_codec_string()`.
- `moq_interop_client` / `moq_interop_relay`: a pinned `DRAFT` aiomoqt cannot speak is
  reported (TAP skip-all, exit 127) or refused at start, instead of a traceback.
- Fix: STOP_SENDING on a d18 request stream no longer discards the REQUEST_ERROR or
  PUBLISH_DONE the peer sends after it; the request settles when the peer's half ends.
- Fix: after PUBLISH_DONE a subscription keeps receiving late objects and streams for
  5 s instead of stopping its open streams at once (§10.11).
- Fix: `moqt://` URLs keep their path, and native-QUIC SETUP PATH is the URI's
  path-abempty plus query (`moqt://host/anon` sent `/`; a `/` path sent `//`).
- Fix: an original publisher's d18 subgroup header sets FIRST_OBJECT (§2.2 MUST).
- Fix: a control message whose body ends short of its Length closes the session with
  PROTOCOL_VIOLATION instead of being skipped.
- Fix: a Full Track Name over 4096 bytes closes the session; at d16+ so do an empty
  namespace field, a namespace over 4096 bytes, and FORWARD, GROUP_ORDER,
  SUBSCRIBER_PRIORITY or DEFAULT_PUBLISHER_GROUP_ORDER outside their ranges (§2.4.1, §10.2).
- Fix: a d18 AbsoluteRange whose End Group passes 2^64-1 closes the session (§5.1.2).
- Fix: GROUP_ORDER `PUBLISHER_DEFAULT` (0) is omitted at d16+ instead of sent.
- Fix: a FETCH without GROUP_ORDER is served ascending, and a FETCH_OK without it keeps the
  order the FETCH asked for; both were decoded as descending (§10.2.8).
- Fix: PUBLISH_BLOCKED and a REDIRECT's track name are held to the 4096-byte Full Track Name
  limit.
- Fix: a session closed for an error puts the MoQT error code on the wire at once
  (CONNECTION_CLOSE application error, or the WebTransport session close code); it sent
  nothing until the application exited, and then code 0.
- Fix: a peer's WebTransport session close ends the MoQT session.
- Fix: a second SUBSCRIBE to a track already subscribed in the session is refused with
  DUPLICATE_SUBSCRIPTION (§5.1).
- Fix: a SUBSCRIBE_NAMESPACE or SUBSCRIBE_TRACKS prefix overlapping an active one of the same
  type is refused with PREFIX_OVERLAP (§10.18, §10.19).
- Fix: at d18 a request in the `.` or `.session` namespace is refused with DOES_NOT_EXIST before
  any application handler sees it (§3.2.1, §3.2.2).
- Fix: `MediaPublisher` answers a SUBSCRIBE for an unknown track with DOES_NOT_EXIST instead of
  no reply; `MediaSubscriber` keeps its catalog subscription when the joining FETCH is refused
  instead of subscribing twice.
- `moq_interop_client`: `data-subgroup-basic` data-plane test, in the standard set.
- `moq_interop_client`: `rendezvous-timeout` test, in the standard set; SKIP below d18.
- `moq_interop_client`: with no `--draft`/`DRAFT`, probes `18,16,14` (newest first) instead
  of `16,14,18`.
- `moq_interop_client`: TAP YAML reports per-role `sessions` (negotiated version,
  transport, ALPN, initial DCID), `implementation_version` and `test_spec_revision`;
  `duration_ms` is an integer and string values are quoted.
- `moq_interop_relay`: d18 `RENDEZVOUS_TIMEOUT` holds a SUBSCRIBE for a publisher (capped
  at 30 s), then answers `REQUEST_ERROR` `TIMEOUT`.
- Transport stream scheduling now has a defined band layout, in `aiomoqt.types`:
  0 disallowed, 2/4/6 reserved above control, 8 control streams, 9 datagrams
  (picoquic's default, untouched), 10-254 subscription data. Control streams are
  prioritised on every transport and draft; declared data is floored above the
  control band, since scheduling is strict and a greedy track below it would
  starve the session's own control stream. The wire always carries the declared
  8-bit MoQT priority unchanged — only the local mapping is banded.
- `to_stream_priority()` moved from `aiomoqt.agent.session` to `aiomoqt.types`,
  now that both the agent layer and the session need it.
- Fix: `priority_plan()["enforced"]` probes the setter the session would really
  dispatch to. On WebTransport it reported enforcement because the session
  carried the method it was being asked about.
- Fix: the MSF catalog track sends nothing at Forward State 0 and the current catalog on
  resume, resets its stream when its subscription ends, and keeps group IDs increasing
  across subscriptions.
- Fix: aliases we assign as publisher are kept apart from the peer's; an UNSUBSCRIBE no
  longer resets the streams and drops the object handler of a received track that
  shares the alias number.
- Fix: a declared stream priority now reaches the scheduler over WebTransport. The
  lookup went through `self._quic`, which on WebTransport is the session itself, so
  it found this method and recursed; `RecursionError` was caught only in the deepest
  frame, leaving every frame above to report success for a priority that never left
  the process. Raw QUIC was unaffected.
- `set_stream_priority()` reports False when the transport's event ring is full, where
  it previously returned True for a priority that was not applied.
- Fix: a received subgroup object can be printed or logged; the per-stream cached
  `ObjectHeader` was built with `__new__`, leaving `type` unset and `str()` raising.
- `set_default_stream_priority()` passthrough, for aligning the transport default with
  MoQT's neutral publisher priority. Writes the QUIC context default, shared by every
  connection on the transport.
- loopback_bench: `--bind` sets the address the subscriber dials (default `localhost`).
- Fix: adaptive_bench (relay, `--mp`), load_sim and the worker subscribers count loss and
  groups on stream delivery; their object callback dropped the group and subgroup ids.
- sub_media: `--analyze` measures delivery without decoding — latency, jitter, loss and
  reorder, group integrity, keyframe cost, bitrate, and a playout model; `--report PATH`
  writes CSV (`-` = stdout).
- Fix: a control message whose body parses past its Length closes the session with
  PROTOCOL_VIOLATION instead of consuming the next message's bytes.
- sub_media: `-i` sets the report interval; `-T` limits it to one catalog track.
- Datagram receive no longer formats debug strings (payload hex, per-object text) when
  debug logging is off; neither does the per-stream header log.
- media: `on_arrival` on `LocTrackSubscriber` and `MediaSubscriber` sees every object,
  END_OF_GROUP included, with its receive time.
- Fix: agent Writer's default `on_full="block"` waits for room instead of raising
  `QueueFull`, and `flush()` returns once `produce()` has taken every object.
- media: `chunk_decode_time()` and `init_timescale()` read CMAF tfdt and mdhd.
- Fix: TrackStats counted a reorder that filled a gap as lost, and missed a gap spanning a
  `snapshot()`.
- Fix: VideoTrack counts its first stream in PUBLISH_DONE, resets the open stream when
  cancelled, honours `_quiet`, and encodes each frame once instead of copying it twice.

## v0.11.1

Pairs with aiopquic 0.4.1. moq-test conformance: 76/76 on d16 and d18,
both transports.

- The default draft offer is now `[18, 16, 14]`, so an unpinned client or
  server negotiates d18 where the peer supports it. It was `[16, 14]`:
  derived from the d14 in-band list, which has no d18. Pin
  `supported_drafts` to keep a session off d18.
- Object timestamps use loc-04 TIMESTAMP (0x10, wall-clock µs) instead of
  the private 0x20; receivers still read 0x20. load_sim and sub_bench now
  measure latency against pub_media broadcasts.
- `register_publish_done_handler()` and `close_on_last_publish_done` for
  sessions that outlive their subscriptions.
- Fix: PUBLISH_OK and PUBLISH_ERROR resolve the sender's request. Before
  d18 an awaited publish waited out its whole timeout on a reply that had
  already arrived.
- Fix: PUBLISH_DONE ends a subscription, not the session; the default
  FETCH handler rejects rather than promising objects it never sends.
- Fix: a KVP delta type past 2^64-1 closes the session (§1.4.3).
- `py.typed`, with the externally-callable surface annotated.
- Package keywords and classifiers; `setuptools>=77` build floor, which
  the PEP 639 licence form requires to build at all.
- `AGENTS.md`: layout, test tiers, conventions and known traps.
- README: the publish example was missing an `await` and could not run;
  `recv_time_us` is named for the microseconds it carries.
- examples: the unreachable subgroup-stream generator is gone and imports
  are explicit.
- Relay: SUBSCRIBE_NAMESPACE answered (d18 NAMESPACE, pre-d18 PUBLISH
  fan-out); standalone and joining FETCH served from a bounded cache or
  the publisher; Largest Location reported; datagrams forwarded as
  datagrams; FORWARD omitted from PUBLISH_OK means 1 (§10.2.12); every
  request gets a terminal reply.
- Relay: a track that has ended is never handed to a new subscriber; a
  publisher's PUBLISH_DONE ends the track it names; a PUBLISH nobody can
  be offered is answered with Forward State 0 and raised with
  REQUEST_UPDATE once a subscriber arrives.
- CI: conformance scored against moxygen's moq-test suite per draft, with
  the full run retained so a score can be audited afterwards.

## v0.11.0

Pairs with aiopquic 0.4.0. The rc sections below carry detail.

- draft-18 conformance: wire, control- and data-plane fixes; receive-side
  MUST-close rules.
- Fix: STOP_SENDING then REQUEST_ERROR on a request stream no longer
  closes the session.
- Fix: GOAWAY on several request streams no longer closes the session.
- DEFAULT_PUBLISHER_GROUP_ORDER omitted when Ascending (PUBLISH,
  SUBSCRIBE_OK).
- Fix: subscriber churn no longer ends a publisher.
- Fan-out: one publisher, several relays (`PublishedTrack.add_session()`,
  `aiomoqt.delivery`).
- Media: LOC, MSF catalog, CMSF/CMAF; pub_media / sub_media with mp4,
  live H.264 and MPEG-TS ingest.
- LOC `codec_string` for catalog-less receivers (`--loc-codecstring`).
- `serve_dual()`: raw QUIC and WebTransport on one UDP port.
- Datagram delivery; `load_sim` load generator.
- pub_media: `--keepalive 10` and `--catalog-interval 1` by default;
  player URL cushion from `--target-latency`.
- Interop CI gates on curated endpoints; zero objects delivered is a
  failure.
- Docs: demo and bench runbooks.
- Requires aiopquic >= 0.4.0.

### Known issues
- Default `bbr1` congestion control: periodic latency spikes on paced
  flows; `--cc-algo cubic` avoids them.
- Fan-out applies one draft and config to every relay; a lost relay is
  dropped, not retried.

## v0.11.0rc6

Pairs with aiopquic 0.4.0rc1 (unchanged).

### Wire fixes
- d18 REQUEST_UPDATE keeps its own Request ID (the stream-bound id is
  no longer injected over it); the updated request rides
  `existing_request_id`; the §10.1 id checks apply to updates.
- **§10.1 request ids are checked for duplicates, not arrival order**
  (regression in rc4/rc5). Requests ride separate bidirectional streams
  and QUIC orders nothing across them, so ids a peer issued concurrently
  arrive in any order; the check used the largest id seen as a floor and
  closed the session with INVALID_REQUEST_ID. A publisher lost its
  session whenever a relay forwarded a SUBSCRIBE per track and they
  landed out of order. Ids seen are now tracked over a reorder window
  and only a genuine repeat closes.
- The type-legality guard now covers request-stream sends, so a message
  a draft does not define can never leave on any stream.
- d18 code-point renumbers (SUBSCRIBE_NAMESPACE 0x11→0x50, PUBLISH_OK
  0x1E→REQUEST_OK 0x07) live in one table used by serializers and guard.
- SUBSCRIBE_NAMESPACE/SUBSCRIBE_TRACKS acks and NAMESPACE answer on the
  request's own stream (d16 and d18); no control-stream fallback.
- Largest Location is a max, and base tracks report it (ContentExists).
- d18 FetchObject encodes an explicit Status on zero-length payloads.
- Forward State (§5.1) is honored: no objects while a peer signals
  forward=0; LOC tracks resume at a key frame in a new group.
- Raw-QUIC sessions offering several drafts hold stream bytes that
  arrive before ProtocolNegotiated and replay them under the settled
  draft (a d18 peer's control uni was classified with the d14 codec and
  reset).
- d16 status datagrams use the merged OBJECT_DATAGRAM layout (STATUS
  0x20 / DEFAULT_PRIORITY 0x08, RFC 9000 varints); they were emitted in
  the d14 shape. `DraftProfile.merged_datagram_layout` gates TX and RX.
- Status datagrams (END_OF_GROUP / END_OF_TRACK) are delivered to the
  object consumer on every draft; they were parsed and dropped.
- Malformed tracks (§2.4.2): an object at or past a known end of group
  (END_OF_GROUP status, or FIN on an END_OF_GROUP-bit stream) or end of
  track resets that track's streams with MALFORMED_TRACK, cancels the
  subscription, and refuses the track's later streams; the session
  stays up. Subgroup-stream ordering faults that used to trip an
  `assert` (session-fatal, stripped under -O) take the same path. The
  interop relay answers an upstream MALFORMED_TRACK reset with
  PUBLISH_DONE MALFORMED_TRACK downstream and stops forwarding.
- Receive-side MUST-close rules now close the session with
  PROTOCOL_VIOLATION: an unknown uni stream type (was a per-stream
  STOP_SENDING, and the subgroup-type test only masked bit 7, so
  0x110 parsed as a subgroup header); an Object Status the draft does
  not define (d14's DOES_NOT_EXIST at d16/d18, any unassigned value);
  properties on a status object, on streams and datagrams; a datagram
  PROPERTIES bit with an empty properties block; a Reason Phrase over
  1024 bytes; a Track Namespace over 32 fields (every control message
  that carries one). `DraftProfile` gains `subgroup_type_mask` and
  `object_statuses`.
- d18 terminal replies FIN our half of the request stream: REQUEST_ERROR
  from subscribe_error / fetch_error / the TRACK_STATUS fallback,
  PUBLISH_DONE from subscribe_done and PublishedTrack, and the interop
  relay's TRACK_STATUS_OK / errors (§3.3.2, §10.11, §10.14). Request
  streams no longer accumulate for the session's life.
  `_send_reply(..., fin=True)` for application handlers.
- d14/d16 MAX_REQUEST_ID is enforced (§9.5): a peer request id at or
  past our advertised ceiling closes the session with
  TOO_MANY_REQUESTS; the ceiling is raised (MAX_REQUEST_ID) before a
  well-behaved peer reaches it; our own requests stop at the peer's
  ceiling (REQUESTS_BLOCKED once, then `MOQTRequestError`) until a
  MAX_REQUEST_ID raises it, and a non-increasing MAX_REQUEST_ID is a
  protocol violation. Servers now advertise MAX_REQUEST_ID in
  SERVER_SETUP (they never did). A peer that omits the Setup parameter
  leaves us unlimited rather than the spec's zero.
- A FIN in the middle of a serialized Object closes the session with
  PROTOCOL_VIOLATION (§11.4); the partial object used to be discarded
  silently. A FIN inside the stream header stays a stream-level fault.
- Orphan data streams are reaped: a uni stream whose header has not
  parsed within 5 s (`STREAM_BIND_DEADLINE_S`) gets STOP_SENDING
  DELIVERY_TIMEOUT instead of pinning its bytes and stream credit for
  the session's life. The reaper runs once a second only while data
  streams are open.
- RequestErrorCode gains the d18 codes (GOING_AWAY, EXCESSIVE_LOAD,
  NAMESPACE_TOO_LARGE, UNSUPPORTED_EXTENSION, REDIRECT) and REQUEST_ERROR
  carries the §10.6.1 Redirect structure with REDIRECT at d18.

### Features
- Verb surface complete: `track_status()`, `request_update()` (d18 on
  the updated request's stream, its reply attributed to the update) and
  `publish_ok()` as first-class sends; the verb-matrix GAPS list is empty.
- `serve_fetch()`: general publisher FETCH-serving API (delta-coded d18
  fetch objects, group order, `fin=` control).
- moqtest origin serves standalone FETCH (fp 0-2, markers on/off,
  partial ranges, single object) green against moxygen's moqtest_client
  at d16 and d18; End Location exclusive per §10.13.
- pub_media: `--pub-ns`/`--pub-both`, `--forward {0,1}`,
  `--catalog-interval`; short pipe reads on the live H.264 path.
- pub_media `--ts`: live MPEG-TS ingest (`aiomoqt.media.mpegts`) — H.264
  and AAC on one pipe, stamped from the PES PTS, catalog republished on
  a codec-config change; every run prints its player URL (`--player-base`).
- load_sim: `viewers` scenario (headless audience against a live
  broadcast).

### Relay (`tools.moq_interop_relay`)
- Subgroup-END queue entry arity fixed (a forward loop died on the first
  upstream subgroup close).
- Stream-end handlers receive `clean` and `reset_code`; an upstream reset
  is relayed as a downstream reset with the same code, never as a FIN
  (§11.4.2: end-of-group is inferable from a FIN only).
- WT teardown grace: CONNECTION_CLOSE reaches the wire.

### Tests / CI
- Conformance: standalone fetch section (origin SUT), single-object
  multi-group case; release workflow gates on the conformance job;
  `moq-conformance-matrix.sh` runs relay and origin over raw QUIC and
  WebTransport at d16 and d18 locally.
- Servers fail at `serve()` when the UDP port is taken (the transport
  thread used to swallow EADDRINUSE behind a "Listening" line) and warn
  that a bind address other than 0.0.0.0 is not honored by the transport.
- Regression tests for the relay forward loop, REQUEST_UPDATE ids, and
  the d18 renumber table.
- A pub-sub leg that subscribes but delivers zero objects now FAILS
  unless the relay carries the compat key `zero-objects-tolerated`
  (cf-d16-interop, a known non-forwarder); `tests/relays.json`
  documents the compat keys.
- New suites for malformed tracks, the receive-side MUST-close rules,
  terminal-reply FINs, request-id credit, and the stream reaper.

## v0.11.0rc5

Pairs with aiopquic 0.4.0rc1 (unchanged).

- Reject unknown subscription filter types (§5.1.2).
- moqtest origin: the bare server-role API as a second conformance SUT
  (subscribe modes 12/12 against moxygen, gating).
- Verb-surface matrix oracle (`test_verb_matrix.py`) with a ratcheted
  GAPS list.
- load_sim accepts `--compat`.

## v0.11.0rc4

Pairs with aiopquic 0.4.0rc1 (unchanged). Strict-peer conformance sweep:

- RX dispatches exactly the control types each draft defines; unknown
  types close the session (import-time table assertion).
- Terminating a request stream cancels the request (§3.3.2).
- Peer request ids validated for parity and strict increase (§10.1).
- Stream-placement rules for control messages enforced (§3.3, §10).
- d18 Message Parameters decoded by definition; unknown is fatal.
- REQUEST_UPDATE and TRACK_STATUS answered instead of hanging the peer.
- SETUP validation (§10.3.1); GOAWAY send API and receive MUSTs (§10.4).
- §15.10.4 stream-reset code space; sibling subgroup priority.
- Relay: SUBSCRIBE_TRACKS → PUBLISH fan-out (§9.5); charter documented.

## v0.11.0rc3

Pairs with aiopquic 0.4.0rc1 (unchanged). Wire/flow sweep (rc1/rc2 are
broken against moxygen d18; do not use):

- Location parameters encoded as two bare varints (d18 §10.2).
- PUBLISH_OK / PUBLISH_DONE / relay REQUEST_ERROR ride the request
  stream; reply-class messages refused on the d18 control stream.
- PUBLISH_OK is 0x1E through d16; d18 replies with REQUEST_OK, and the
  d18 PUBLISH acceptance is correlated by request id.
- d18 GOAWAY carries Timeout and Request ID (§10.4).
- Draft-correct error replies, d18 cancellation, FETCH group order.
- d16 merged datagrams, PUBLISH_DONE code renumber, priority latch,
  FETCH prior.
- FINs are transmitted before CONNECTION_CLOSE on session close.
- CI: moq-test conformance job (d16 + d18) gating.

## v0.11.0rc2

Pairs with aiopquic 0.4.0rc1 (unchanged).

### Wire fixes

- **`LARGEST_OBJECT` (0x09), d18.** Odd type — §1.4.3 Length field is
  mandatory. Omitted on encode and decode; the Length byte was read as
  the group, shifting the Location and orphaning a byte, which then
  raised a bogus "non-compliant peer" on the trailing KVP block. Found
  against Cloudflare draft-18-interop.
- **`PUBLISH_OK`, d16 and d18.** A PUBLISH is answered with `REQUEST_OK`
  (0x07); PUBLISH_OK is the shorthand name (§10.5), and only d14 has a
  distinct message. We emitted 0x1E — an unknown control message to a
  d16+ peer, which closed the session.
- **Cancellation messages, d18.** `PUBLISH_NAMESPACE_DONE` (0x09) was
  sent on every publisher teardown. d18 has no cancellation messages —
  withdrawal is RESET_STREAM / STOP_SENDING. `send_control_message` now
  rejects any type absent from the negotiated draft's registry
  (`CONTROL_MESSAGE_TYPES`); `UNSUBSCRIBE` (0x0A) and `FETCH_CANCEL`
  (0x17) were equally reachable.
- **Subgroup stream type.** `FIRST_OBJECT` (0x40) was parsed, never
  emitted. `DEFAULT_PRIORITY` (0x20) was decoded as priority 128 rather
  than "inherited". Objects now carry their stream's flags and priority.
- **END_OF_GROUP / END_OF_TRACK** were consumed before delivery, so a
  forwarder could not see them. Delivered now; consumers filter on
  status.

### Relay (`tools.moq_interop_relay`)

Forwards objects, fans out, serves both publish flows, dials origins
with `--upstream`. Namespace matching is §2.4 prefix, field-wise, not
equality. Session state is released on close, and a new announcement
supersedes a track cached against a prior session — close alone is too
late for a prompt reconnect. Still no group cache, joining FETCH,
forward-state propagation, or PUBLISH→SUBSCRIBE_TRACKS forwarding.

### Tests

`test_spec_registry.py` transcribes the d14/d16/d18 message-type tables
independently of `aiomoqt.types` and checks the §1.4.3 odd/even Length
rule against a reader that knows only the spec. `.github/workflows/
moq-conformance.yml` runs draft-afrind-moq-test via moxygen's
`moqtest_client` against the relay, d16 and d18, from a pinned artifact.

Known: moq-test reports one inherited-priority mismatch and one stream
reset against the relay.

## v0.11.0rc1

Pre-release for MoQ community interop testing. Pairs with
**aiopquic 0.4.0rc1**. The full v0.11.0 notes land with the release.

### Features

- **`serve_dual()`** — one `MOQTServer` serving raw QUIC and
  WebTransport MoQT on a single UDP port, over aiopquic's ALPN dispatch.
  Sessions now carry their own transport identity rather than reading
  the owning peer's, which no single flag can speak for under a dual
  server.
- **Playable media pipeline.** LOC packaging (push-model publisher and
  frame subscriber), an MSF catalog model with a delta engine, MSF
  broadcast orchestration, and CMSF/CMAF packaging per
  draft-ietf-moq-cmsf. `pub_media` / `sub_media` tools publish and
  consume real mp4 (H.264, AV1 passthrough, AAC), with `--h264` live
  Annex-B ingest for an OBS/ffmpeg pipe. Catalog delivery via SUBSCRIBE
  plus joining FETCH gives late-join through a relay.
- **Datagram delivery**, a unified CLI grid, and `load_sim`, a
  scenario-driven multi-namespace load generator.
- **d18 two-step track discovery** on the client side.
- Session properties: `handshake_info`, `qlog_paths`,
  `peer_transport_parameters`, `connection_ids`, `effective_configuration`.

### Wire fixes

- **d18 control-stream reassembly.** Control messages fragmented across
  stream-data events crashed the parser; malformation is now
  distinguished from fragmentation, and control sends defer until the
  control write stream is up.
- **Track-alias registry is keyed from SUBSCRIBE_OK and never guessed.**
  The publisher-assigned alias was previously dropped, which would have
  become real object misrouting once per-track routing landed.
- **d18 codecs**: FETCH data plane (vi64 + delta relayout, §11.4.4),
  SUBSCRIPTION_FILTER internals (§5.1.2), delta-coded KVP extension
  types (§1.4.2), and the object-header extension block varint flavor.
- **LOC loc-04 property renumber** with draft-gated legacy ids: MOQT d18
  gives 0x06 and 0x02 Track scope, so emitting a timestamp under either
  as an Object Property makes the track malformed and the subscription
  is refused. d18 emits 0x10 alone; d14/d16 keep the legacy ids for the
  deployed loc-02 ecosystem. Known wrinkle: on an audio track below d18,
  `--loc01-compat` still emits 0x06, which a strict loc-01 receiver
  reads as Audio Level rather than a timestamp.
- **MSF catalog** tracks the editors' copy: the "update" delta op,
  property-carried init references, "catalog" packaging, a `draft-01`
  default version, and the catalog track outranking its media tracks.

### Packaging

- **Requires aiopquic >= 0.4.0rc1** (was >= 0.3.11), and the CI source
  pin is gone — this build resolves aiopquic from PyPI.

## v0.10.6

Pairs with aiopquic 0.3.11.

- **Fixed a false "unsolicited response" warning for fire-and-forget
  requests.** A `publish` / `publish_namespace` sent with the default
  `wait_response=False` registers no response future, so a
  protocol-compliant peer's single, correct `REQUEST_OK` had nothing to
  resolve and was logged as `unsolicited response for request_id=N` — a
  false alarm, not a wire/peer fault. `_resolve_request` now classifies:
  a response for an id we issued but are not awaiting (a fire-and-forget
  ack, or a late/duplicate reply) logs at DEBUG; only a response for an id
  we never issued WARNs. `publish` also now pre-registers its response
  future when `wait_response=True` (it did not), closing a latent loopback
  race where a fast ack could resolve before the awaiter registered —
  consistent with `subscribe` / `fetch` / `publish_namespace`. New
  `tests/test_request_lifecycle.py` (22 tests) covers request-id
  allocation, the three-way classification, `_await_response`
  success / error / timeout / race, `wait_response` vs fire-and-forget for
  both publish paths, and per-draft response correlation (d14/d16 carry the
  Request ID in-band; d18 omits it and correlates by the request stream).
- **Session-level `AUTH_TOKEN` on SETUP.**
  `client_session_init(parameters=...)` now carries an `AUTH_TOKEN`
  parameter on the control-plane SETUP; README gains an auth example. MoQT
  authorization is control-plane only (session / namespace / track); there
  is no per-object auth.
- **Import-mode-independent test cert resolution.** Test / loopback
  certificate lookup no longer depends on how the package was imported.
- **Requires aiopquic >= 0.3.11** (was >= 0.3.10) — the paired release,
  which carries the WebTransport TX use-after-free fix. The floor moves so
  the pair installs together.
- **Docs:** README note that an editable install is required for the
  test / bench workflow.

## v0.10.5 (2026-06-30)

- **Fixed draft-18 `LARGEST_OBJECT` (Location) parameter codec.** At draft-18 the
  `LARGEST_OBJECT` (0x09) parameter value is an inline Location — group + object
  varints with no length prefix — not the d16 length-prefixed form. SubscribeOk
  and Publish now encode/decode it inline (new `location_params` column on
  `DraftProfile`). Previously the generic odd-type rule read the group as a length
  and overran the buffer, so a subscriber joining a track that *already had
  objects* failed its SUBSCRIBE with "Request timed out" and the control stream
  desynced; only the first subscriber (empty track, no largest) worked. Surfaced
  by the moqx-main d18 interop regression; covered by a new wire-layout test.
- **Interop relay adapter honors draft confinement.** `moq_interop_relay` now
  reads the draft from `$DRAFT` (moq-interop-runner PR #95) / `$MOQT_DRAFT`,
  exactly like the client: a single draft confines the relay to it; when neither
  is set (the open-relay context) it advertises all of 14/16/18 so any client
  negotiates. Previously the relay only took `--draft` (default 16) and ignored
  the runner's env, so a client pinned to draft-14 could not negotiate against
  the relay (it kept offering 16/18). The docker entrypoint no longer threads
  `--draft` (both roles read the env themselves). Works unchanged against the
  current public runner.
- **Requires aiopquic >= 0.3.10** (was >= 0.3.9). The paired aiopquic release;
  no new aiopquic API is used — the floor moves so the pair installs together.
- **Retired the `MOQT_CUR_VERSION` module constant** (closes #4 follow-up). It
  was a fixed alias for `MOQT_VERSION_DRAFT14` left over from the pre-0.10.0
  module-global version context; the four remaining read sites now reference the
  draft-14 constant directly, so nothing implies a mutable "current" version.
  Per-session version state is unchanged (`self._profile` / `negotiated_draft`).
- **README accuracy + cleanup pass.** Fixed the Quick Start examples that passed
  the removed `draft_version=` kwarg (now `supported_drafts=`). Refreshed the
  relay-probe Quick Start with current output (draft-14/16/18 over raw QUIC and
  H3/WT) and corrected the Relay Probe reference: dropped the removed
  `--once`/`PROBE_ONCE`, fixed the `--interval` default (`0` = probe once), added
  `--draft`. Removed the stale "d18 FETCH is pending" limitation (shipped in
  0.10.2) and updated the interop / example tables to draft-14/16/18. Trimmed
  verbose prose, reflowed needless hard wraps, and collapsed `\`-continued shell
  commands.
- **CLI help-text accuracy.** `--draft` help in six example tools listed only
  "14, 16" → now "14, 16, or 18"; `sub_bench -t/--duration` help said
  "default: 30" but the default is 0 (run until the publisher closes);
  `relay_probe`'s module docstring described the retired two-probe design → now
  one probe per draft over the URL's transport. README example table gained the
  missing `moq_interop_relay.py` row, and a note that `-h` is `--host` (help is
  `-?`/`--help`).

## v0.10.4 (2026-06-26)

- **Cross-draft (d14/d16/d18) microbenchmarks.** New `b8_control_roundtrip`
  times encode+decode of SUBSCRIBE / SUBSCRIBE_OK / PUBLISH / PUBLISH_OK /
  REQUEST_UPDATE at all three drafts (each round-trip verified before timing),
  and `b7_framer --draft all` / `b1_parser --draft all` add cross-draft
  TX-framing and RX-parse comparisons. Each prints a relative-to-d16 summary.
  Measured: d16→d18 is parity (within ~2%) across control, framing, and parse —
  the cost step is d14→d16 (the KVP redesign). Also fixes a latent bug in
  `b7_framer` where `--draft` was ignored (the probes always built an RFC9000
  header); it now threads the per-draft profile so each draft encodes its own
  wire form.
- **Docs:** README "Developing against a locally built aiopquic" — host-tuned
  source build vs the portable PyPI wheel, the editable-first install order for a
  separate venv per repo, and how to verify the local build is actually in use.
- **`relay_probe` reworked.** Probes **draft-18** by default (was 14/16 only).
  **`--draft`** takes a single draft (`--draft 18`) or a list (`--draft 18,16`)
  probed **each individually, in order**; **`--offer`** instead offers the whole
  list in one session and reports the draft the relay negotiates. Looping is now
  controlled solely by **`--interval`** (`0` = probe once and exit [default],
  `>0` = loop), replacing `--once`. Each result line is aligned as
  `URL  QUIC|H3/WT  ✓/✗  drafts-or-reason  (elapsed-ms)` — transport-appropriate
  URL echoed (`moqt://…` / `https://…/moq-relay`), the status mark right after
  the transport, and the elapsed time on success and failure alike. A failed
  probe's reason is a short conclusion (e.g. `connection refused - no compatible
  version`, `connection refused - H3/WT not supported`); the raw error +
  handshake WARNING/ERROR logs appear only under `--debug`.

## v0.10.3 (2026-06-23)

- **draft-18 pub-sub object delivery fixed (REQUEST_UPDATE wire format).**
  draft-18 removed the `Existing Request ID` field from `REQUEST_UPDATE`
  (§10.9, Figure 12); draft-16 still carries it. Our `RequestUpdate` decoder
  read that field unconditionally, so when a subscriber arrived and the relay
  sent the *publisher* a `forward=1` `REQUEST_UPDATE`, the extra varint shifted
  the parse and a delta-coded parameter key byte was misread as a parameter
  length — a PROTOCOL_VIOLATION that closed the publisher session, which pruned
  the namespace and left every subscriber with "no such namespace" and 0
  objects. `existing_request_id` is now draft-gated (kept for d16, omitted for
  d18+ per the spec). This resolves the draft-18 pub-sub known limitation noted
  in v0.10.2. Verified live against a draft-18 moxygen relay across all four
  corners (d16/d18 × raw-QUIC / WebTransport): 3/3 subscribers, objects
  delivered. d14/d16 pub-sub is unchanged.

## v0.10.2 (2026-06-23)

- **draft-18 FETCH / joining-FETCH / FETCH_OK now use the request stream.**
  `fetch()`, the joining-fetch helper, and `fetch_ok()` were sending on the
  single control stream. At draft-18 every request opener must open its own
  bidirectional request stream (and its response returns on that stream), so
  current moxygen rejected a FETCH on the control stream with a
  PROTOCOL_VIOLATION right after SETUP. These paths now route through
  `_send_request` / `_send_reply` like SUBSCRIBE/PUBLISH. Verified live against
  a draft-18 moxygen relay: control 6/6 + `fetch` + `join` all pass. Pre-d18
  is unchanged (those routes fall back to the control stream). The d18
  parameter encoding (uint8 SUBSCRIBER_PRIORITY/GROUP_ORDER/FORWARD per
  §10.2.7/8/12) was already correct — the bug was purely the send path.
- **Known limitation (draft-18 pub-sub object delivery).** Control, FETCH, and
  JOIN interop at d18; object *delivery* does not yet — a publisher ends the
  publish at the `forward=1` trigger before streaming objects, so subscribers
  receive 0 objects. Tracked for 0.10.3. d14/d16 pub-sub is unaffected.

## v0.10.1 (2026-06-22)

- **Preference-ordered draft probe (interop client).** A single
  `moq_interop_client` invocation now probes its `supported_drafts` in
  preference order, pinning the first draft whose SETUP succeeds. One
  manifest entry therefore prefers d16 against d16-capable relays yet still
  reaches d18 against d18-only relays, with no d16→d18 regression. The
  no-`--draft` default is the preference list `[16, 14, 18]`.
- **draft-18 Fetch.** `FETCH` / `FETCH_OK` now speak the d18 wire: vi64
  varints across the body, and `FETCH_OK` (a response) drops the in-band
  Request ID per §10.1 — the same vi64 + request-id-gate shape as the other
  OK replies, not a structural rewrite (the d18 "Location"/"End Location"
  fields are the same varint pairs as d16's start/end and
  largest_group/object). Round-trip matrix tests added for both. This
  clears the d18 Fetch beta limitation noted under v0.10.0.
- **Endpoint-keyed compat (interop client).** `moq_interop_client` now
  auto-selects the opt-in tolerances a known relay needs, keyed by host, so
  the moq-interop-runner (which passes only `RELAY_URL`, no per-column
  `COMPAT`) gets the right behavior without per-column config. First entry:
  the moq-rs draft-16 Cloudflare endpoint auto-enables `lenient-extensions`
  (it emits a truncated trailing-extensions block on `SUBSCRIBE`/
  `SUBSCRIBE_OK`), closing the cf-d16 pub-sub routing path. moq-rs advertises
  no `IMPLEMENTATION` setup param, so recognition is by endpoint; explicit
  `--compat` still adds to whatever the endpoint contributes. Default-off for
  all other hosts (no global leniency).

## v0.10.0 (2026-06-21)

**draft-18 support (beta).** aiomoqt now speaks draft-18 alongside d14/d16,
over both raw QUIC and WebTransport, built on a version-dispatch refactor
(per-session draft, `CONTROL_REGISTRY` + `DraftProfile` spine). Requires
aiopquic 0.3.9 (the vi64 buffer codec — `push_vint`/`pull_vint`); dep floor
`aiopquic>=0.3.8` → `aiopquic>=0.3.9`. Internal-API breaking; no public
class-surface change.

### draft-18 support (beta) — summary

The sections below trace how it was built phase by phase; this is the
final state of the release.

- **d18 is opt-in (beta).** The no-args default offers the **stable** set
  `(16, 14)`, newest-first — an auto session never negotiates onto the beta
  d18 wire, and d14 stays in the offer for d14-only peers. Select d18
  explicitly: `supported_drafts=18` or `supported_drafts=[18, 16, 14]`.
  No env gate — the development-time `AIOMOQT_ENABLE_D18` flag is
  removed.
- **All four corners live**: d14/d16/d18 × raw QUIC / WebTransport,
  validated by in-process loopback object round-trips; loopback perf
  parity d16↔d18 (2.85–3.09 Gbps, 0% loss).
- **Wire**: out-of-band negotiation (ALPN / WT-Protocol); control over a
  pair of uni streams (symmetric `SETUP` `0x2F00`); per-request bidi
  streams with replies that drop the in-band Request ID; vi64 varints
  across control bodies and the data plane; `SUBSCRIBE_NAMESPACE`
  renumbered `0x50` plus `SUBSCRIBE_TRACKS`/`PUBLISH_BLOCKED`.
- **Beta limitations**: subscribe/publish subscription-filter and
  largest-location still use the d16 nested form; d18 Fetch is pending;
  Track-Properties extensions encode as RFC9000 varints (correct for the
  small values in use). None of these affect d14/d16.
- **Tests**: a d14/d16/d18 control-message round-trip matrix
  (`TestDraft18ControlMessages`) covers the vi64 codec, the uint8 param-value
  path, and reply-drops-request-id; alongside the d18 data-plane, setup,
  dispatch, and loopback object round-trips.

### Version selection — `supported_drafts` + `negotiated_draft`

- `MOQTClient` / `MOQTServer` take `supported_drafts`: an **int** (a single
  draft — offer only that ALPN), an **ordered list** (offer the set in the
  caller's preference order — highest mutual wins, and first-offered matters
  for relays that select the first ALPN rather than the highest), or **None**
  (the auto offer: the stable set, newest-first). It is stored as a non-empty
  list of draft numbers on `self.supported_drafts` — caller order is
  preserved for explicit lists; only the `None` auto-offer is sorted
  newest-first. The legacy `draft_version` param and field are **gone** (a
  single-element list is the pin).
- The per-session result is `session.negotiated_draft` (a draft number),
  derived from the resolved `DraftProfile` so the two can never drift; QUIC
  ALPN / WT-Protocol negotiation sets it.
- CLI: `--draft` accepts a single draft (`--draft 16`) or a comma list
  (`--draft 18,16,14`), via `parse_draft_spec`.

### Per-session draft dispatch (kills the process global)

- The process-global `context.moqt_version` and its
  `get/set_moqt_ctx_version` accessors are **deleted**. Draft flows as a
  required keyword-only argument through every `serialize` / `deserialize`,
  sourced from the per-session `negotiated_draft` (threaded as the resolved
  `prof: DraftProfile` as of Tier B, below). Concurrent
  sessions on different drafts in one event loop no longer clobber each
  other (regression: `test_concurrent_versions`).
- **Version = int draft number throughout the high/mid layers.**
  `draft_version` and the new `supported_drafts` are plain draft numbers
  (14, 16); `self._draft`, the `draft=` kwarg, and the dispatch tables
  are int-keyed. The IETF hex code and ALPN strings are materialized
  only at the wire boundary (d14 CLIENT_SETUP `versions[]`, ALPN build)
  — they no longer bleed into higher layers. Subsumes the long-pending
  int-form refactor. Draft numbers are named by the `MOQTDraft` IntEnum
  (`DRAFT_14`/`DRAFT_16`), used as the dispatch-table keys and
  `supported_drafts` defaults instead of bare literals.
- `send_control_message(msg)` / `send_stream_message(stream_id, msg)`
  now take the message object and serialize internally at `self._draft`,
  so no send site threads `draft=` — the class of "forgot the draft
  kwarg at a send site" is structurally impossible. These are
  below-the-public-API, undocumented session methods (the high-level
  `subscribe`/`publish`/`fetch`/… wrap them); only a custom handler that
  hand-built a frame and called `send_control_message(buf)` directly is
  affected — now pass the message, not a pre-serialized Buffer.

### Two table-driven dispatch mechanisms

- `CONTROL_REGISTRY[draft]` — one complete control-message table per
  draft, built from deltas (d16 = d14 base + repurposed
  0x02/0x05/0x07/0x08/0x0E, minus the d14-only points d16 dropped).
  Replaces the `is_draft16_or_later()` branch + `MOQT_D16_OVERRIDE_REGISTRY`
  overlay. Built once at class definition, read-only at runtime (no
  shared mutable cross-session state). Dispatch is a single keyed lookup;
  an unknown code point for the draft raises `MOQTProtocolViolation`.
- `DraftProfile` / `PROFILES[draft]` — named per-draft capability table
  (`setup_carries_versions`, `params_delta_coded`). Recurring spec-delta
  behaviors read intent (`profile_for(draft).params_delta_coded`) instead
  of version arithmetic; localized one-off gates keep the thin
  `is_draft16_or_later(draft)` predicate (now required-arg).

### Negotiation discipline — one `supported_drafts` list

- `MOQTClient` / `MOQTServer` accept a single `supported_drafts`
  (int | ordered list | None); a single-element list is the pin, and the
  default (`None`) offers the stable set `(16, 14)` newest-first. This
  consolidates an earlier two-attribute (`draft_version` + `supported_drafts`)
  iteration — the version fields were unified in the 0.9.13-pre
  reconciliation (see "Version selection" above; the per-session result is
  `negotiated_draft`).

### Full multi-version negotiation, both transports

Requires the aiopquic negotiation APIs (aiopquic 0.3.8). Completes the
fast-follow that was deferred above — both transports now negotiate the
draft in-band, on the client **and** the server, with no draft pin:

- **Raw QUIC.** A multi-draft client offers every supported ALPN; the
  server selects the highest mutual (aiopquic's `alpn_select_fn`); both
  ends lock `self._draft` from the negotiated ALPN (`ProtocolNegotiated`).
  A client offering several drafts now settles on a **lower** server draft
  (e.g. d14) too — the former picky-d14 limitation is gone. No common
  draft fails the connect promptly (clean `ConnectionError`) instead of
  hanging.
- **WebTransport.** The server advertises its drafts as
  `WT-Available-Protocols`; `MOQTServer` passes them via
  `serve_webtransport(wt_supported_protocols=...)`. Both client and
  server derive `self._draft` from the negotiated `WT-Protocol`
  (`negotiated_protocol`) instead of defaulting to `max(supported_drafts)`.
  No subprotocol negotiated → highest-supported fallback (session still
  opens; WT-Protocol is optional).
- `test_multi_version_handshake.py`: the three formerly-skipped matrix
  cells (multi-offer→lower draft, no-common-ALPN→clean fail, WT in-band
  read-back) are live and green.

### draft-18 dispatch tier (Phase 2 scaffold)

The structural slot for draft-18, slotting into the Phase 0.C spine — no
`is_draft18_or_later()` predicate, just one more row/key:

- `MOQTDraft.DRAFT_18 = 18` + `MOQT_VERSION_DRAFT18` (`0xff000012`);
  `moqt_version_from_draft` now validates the speakable set against
  `MOQTDraft` (so draft 18 is accepted) rather than the legacy d14 in-band
  list `MOQT_VERSIONS` (unchanged — d16+ negotiate via ALPN/WT-Protocol).
- `PROFILES[18]` (out-of-band negotiation, delta-coded params) and a
  distinct `CONTROL_REGISTRY[18]` (per-draft dict; no shared state with
  d14/d16). The registry starts from d16 and is amended with the d18 wire
  deltas as the d18 message classes land (`aiomoqt/messages/d18/`).
- **Gated during development** (removed at GA, below): `AIOMOQT_ENABLE_D18=1`
  was required to select draft 18 (`require_d18_enabled`) while the d18 wire
  was incomplete. The gate is gone in this release; d18 is offered by default.

### draft-18 data plane (Phase 4)

The d18 object wire, gated behind `AIOMOQT_ENABLE_D18`. d14/d16 paths are
byte-for-byte unchanged — the codec is selected per stream/datagram from
`DraftProfile.varint`, and the perf-critical fused object path uses the
vi64 twins that already shipped in aiopquic (Phase 1).

- **vi64 across the data plane**: the data-stream type, `SubgroupHeader`
  fields (Track Alias / Group ID / Subgroup ID), and the per-object fields
  switch to vi64 for d18. `SubgroupHeader` / `ObjectHeader` carry the draft
  and route the fused `parse/encode_object_subgroup_vi64` (hot path) or the
  vi64 field-by-field decode (Buffer slow path).
- **SUBGROUP_HEADER classification** generalized from hardcoded ranges to
  the bit-mask form `0b0XX1XXXX` (bit 4 set, bit 7 clear, SUBGROUP_ID_MODE
  != 0b11), covering the d18 ranges `0x50-0x5D` / `0x70-0x7D`, plus the new
  `FIRST_OBJECT` bit (0x40).
- **OBJECT_DATAGRAM relayout** (§11.3.1): form `0b00X0XXXX`, with
  `PROPERTIES 0x01 / END_OF_GROUP 0x02 / ZERO_OBJECT_ID 0x04 /
  DEFAULT_PRIORITY 0x08 / STATUS 0x20`. Status merges into the one
  `ObjectDatagram` family; STATUS+END_OF_GROUP and out-of-form types are
  rejected with PROTOCOL_VIOLATION.
- **PADDING** stream `0x132B3E28` / datagram `0x132B3E29` recognized and
  discarded.
- Codec round-trips covered by `test_d18_data_plane.py`. End-to-end object
  loopback + the `loopback_bench` d18≈d16 perf checkpoint are validated
  during interop/perf testing (Phase 7).

### draft-18 session establishment + control core (Phase 3)

The d18 control plane (raw QUIC first; WebTransport added later — see the
4-corner note below). d14/d16 paths are byte-for-byte unchanged — every
divergence reads a `DraftProfile` capability flag.

- **Control over a unidirectional stream pair** (§3.3) instead of a single
  bidirectional stream. Each peer opens one control write-uni beginning
  with `SETUP` and reads the peer's control read-uni; the read-uni is
  bound by peeking the leading vi64 for the `0x2F00` stream/message type
  and demuxed from data uni streams. `_control_write_stream_id` /
  `_control_read_stream_id` resolve to the single bidi id pre-d18 and to
  the distinct uni ids for d18 (`control_uni_pair` profile flag), so one
  branch point carries the whole divergence.
- **Symmetric `SETUP` (type `0x2F00`)** — `0x2F00` is both the control
  uni-stream type and the `SETUP` message type, written once at the stream
  head. Body is count-less delta-coded Key-Value-Pair Setup Options
  (§10.3) to the message Length: no version array (negotiated via ALPN),
  no parameter count, no `MAX_REQUEST_ID` option. The control Message Type
  is read/written as **vi64** for d18 (`AF 00`); the per-draft
  `CONTROL_REGISTRY` is the type authority (renumbered code points fall
  outside the contiguous enum). Length stays 16-bit.
- **Per-request bidirectional streams** (§3.3): each request (`SUBSCRIBE`,
  …) opens its own bidi stream; the response returns on that same stream.
  Responses **drop the Request ID** (`reply_has_request_id` flag) — they
  are demuxed positionally by stream, and the bound id is injected onto the
  parsed reply so handlers key on `msg.request_id` unchanged. Generalizes
  the d16 `SUBSCRIBE_NAMESPACE` bidi machinery to the request openers.
- Raw-QUIC d18 loopback: handshake over the uni pair +
  `SUBSCRIBE → SUBSCRIBE_OK → PUBLISH_DONE` round trip, replies carrying no
  Request ID.
- **Deferred to a later phase**: control-stream priority (needs new
  aiopquic transport surface) and the GOAWAY Timeout / new-Request-ID
  fields. (WebTransport d18 control landed — see below.)

### Spec-compliant bounded parsing

- `_deserialize_params` enforces the control-frame `Length` extent: a
  declared count or length that would read past it raises
  `MOQTProtocolViolation` (session close `PROTOCOL_VIOLATION`, spec §9)
  instead of a raw `BufferReadError`; the dispatcher catches it and
  closes cleanly.

### High-level API is version-agnostic

- The track abstraction (`aiomoqt/track.py`) holds no version knowledge:
  it reacts to logical message types (`isinstance(msg, RequestUpdate)`)
  and passes logical fields, letting the codec gate the wire by draft.
  Users do not encode version-specific handling.

### Hot path preserved

- The extensions/properties codec is draft-agnostic (removed the
  per-object global lookup); `ObjectHeader` and the per-object loop carry
  no draft argument. loopback_bench parity held across d14/d16 ×
  raw-QUIC/WT (~2.5–2.8 Gbps).

### Other

- Removed the unmaintained `red5_conformance` example and its test docs
  (Red5 Pro interop is untested/unverified; noted in README).

### draft-18 control message bodies (Phase 5)

- vi64 control bodies for the request / namespace / subscribe / publish
  families via a buffer-carried varint flavor: aiopquic `Buffer` /
  `StreamChain` take a `vi64` flag and `push_vint` / `pull_vint` dispatch
  the codec in C; the control dispatcher tags the buffer once per message
  from `DraftProfile.vi64`, so message bodies don't each re-resolve it.
- Even-typed parameter values that are a fixed `uint8` in d18 (FORWARD
  `0x10`, SUBSCRIBER_PRIORITY `0x20`, GROUP_ORDER `0x22`) encode as a byte,
  not a varint (`DraftProfile.uint8_params`). AUTH_TOKEN Token Type uses an
  `AuthTokenType` enum (no magic `0`).
- **Code-point renumbers**: `SUBSCRIBE_NAMESPACE` `0x11` → `0x50`; new
  `SUBSCRIBE_TRACKS` (`0x51`) and `PUBLISH_BLOCKED` (`0x0F`).
  `REQUEST_UPDATE` carries both the new and the Existing Request ID in d18
  (confirmed against the mvfst/moxygen relay).

### draft-18 GA

- The `AIOMOQT_ENABLE_D18` gate (`require_d18_enabled`) is **removed**;
  selecting d18 no longer needs an env var. d18 is **beta**, so it is
  **opt-in**, not auto-negotiated: `MOQTClient` / `MOQTServer` default
  `supported_drafts` to the stable `(16, 14)`; request d18 with
  `draft_version=18` (pin) or `supported_drafts=[18, 16, 14]` (offer). This
  keeps a no-args session on the stable wire and prevents a d18-capable peer
  from silently negotiating our beta wire on the public interop runner.

### draft-18 over WebTransport (the 4th corner)

- d18 control runs over WebTransport as well as raw QUIC. The receive demux
  and `stream_write` were already transport-agnostic; only bring-up was
  raw-QUIC-specific — it now opens the control write-uni via
  `open_uni_stream()` and per-request bidi streams via the async
  `create_stream()` path. All four corners (d14/d16/d18 × QUIC/WT) are
  exercised by a parametrized loopback object round-trip.

### Session owns version-awareness (Tier A + Tier B)

- **Tier A**: the session resolves its effective `DraftProfile` once at
  draft-lock. A `_draft` property-setter keeps `self._profile` in sync, so
  per-message code reads `self._profile` instead of calling
  `profile_for(self._draft)` each time.
- **Tier B**: `serialize` / `deserialize` take `prof: DraftProfile` instead
  of `draft: int`, across both control and data planes (the data-plane
  `SubgroupHeader` stores `prof`; `FetchObject` / `ObjectDatagram` take it).
  The codec receives the already-resolved profile and the message layer no
  longer calls `profile_for` — net fewer lines, fewer per-message lookups,
  and one abstraction to extend for future drafts. `is_draft16_or_later`
  stays for the monotonic d14↔d16 layout fork (now reads `prof.draft`);
  d14 remains fully supported.
- **Data-plane factory**: `session.subgroup_header(...)` — the data-plane
  mirror of `send_control_message` — bakes in `self._profile`, so the
  `Track` high-level API and apps never thread draft/profile. The dead
  `Track(draft=...)` constructor parameter is removed; version flows from
  the session (`MOQTClient(draft_version=)` negotiation → `self._draft`).

### GoAway

- `GoAway` gains a `MAX_URI_LENGTH` (8 KiB) bound; an over-long New Session
  URI raises with a trimmed "exceeds maximum length (8 KiB)" message on
  both encode and decode.

### Breaking (internal)

- `serialize(*, prof: DraftProfile)` / `deserialize(*, prof, buf_end)`
  require the keyword (was `draft: int`); the session threads its resolved
  `self._profile`. The data-plane `SubgroupHeader(draft=)`,
  `ObjectDatagram.serialize(draft=)`, and the `Track(draft=)` ctor parameter
  are removed (carry/resolve `prof` from the session instead).
  `context.moqt_version` + `get/set_moqt_ctx_version` removed;
  `is_draft16_or_later` / `get_major_version` require an argument;
  `draft_version` is a draft number (was the IETF hex code) and now also
  accepts an ordered list (offer); the `supported_drafts` constructor param
  is removed (use `draft_version=[...]`); session `_moqt_version` renamed
  `_draft`.

## v0.9.12 (2026-06-21)

### SUBSCRIBE: omit default-valued params (conformant "conservative sender")

- `subscribe()` now defaults `priority` / `group_order` / `forward` to `None` = "unspecified", so the **d16 SUBSCRIBE omits them from the wire** and the relay applies the protocol default (forward=true, publisher group order, default priority). aiomoqt previously always emitted all four params (`SUBSCRIBER_PRIORITY` 0x20, `GROUP_ORDER` 0x22, `FORWARD` 0x10, `SUBSCRIPTION_FILTER` 0x21) — legal but non-idiomatic; moxygen/moqx/moq-rs all omit defaults. The extra params tripped **moqtail**'s stricter parser, which silently **dropped** our multi-param SUBSCRIBE — failing `subscribe-error`, `announce-subscribe`, and `subscribe-before-announce` against it. With the filter-only subscribe, **moqtail goes 3/6 → 6/6** and every other relay (moxygen / moqx / imquic / moq-dev-rs / loopback d14+d16) is unchanged. To force a param onto the wire, pass it explicitly — a default-equal value like `forward=1` is still sent when given. The d14 path (mandatory inline fields) substitutes defaults for `None`. The same omit-defaults applies to `fetch()` and `join()` (subscriber priority / group order, and join's subscribe `forward`).

### moq_interop_client: serve the forwarded SUBSCRIBE + tolerate pending-hold

- The `announce-subscribe` publisher now **serves the relay's forwarded SUBSCRIBE** (via `PublishedTrack`), matching moxygen/moqx/moq-rs, so forward-and-wait relays can complete the downstream `SUBSCRIBE_OK`. When a relay holds the subscription pending without an eager OK (a valid forward-and-wait model), the wait timeout is accepted as a pass and annotated (`# COMPAT`) rather than failing. A real `SUBSCRIBE_ERROR` still fails.

### moq_interop_client: tighten the error-code leniency (exclude INTERNAL_ERROR 0x0)

- The 0.9.11 "any structured error = rejection" default was too broad — it accepted `INTERNAL_ERROR (0x0)`, a server fault rather than a refusal. `subscribe-error` / `subscribe-before-announce` / `join` now reject `0x0` by default (accepted only under explicit `moq-rs`/`moq-dev` compat, which use `0` as their not-found code). Spec codes and other non-spec codes (e.g. 404) are unaffected.

### Release regression: flake resistance, macOS loopback-fetch, catalog trim

- **Interop tier retries transient flakes.** A failing relay/suite is retried up to 2 extra times; a genuine fail fails every attempt, a flake recovers and is annotated `(flaky: recovered on attempt N)`. External-relay/network jitter (timeouts, the `multi_sub_bench` fixed publisher-register wait racing a relay's namespace registration) no longer reads as a real failure.
- **macOS skips `loopback-fetch`** (new `--skip-suite` flag): on macOS the native QUIC connection close stalls ~10s when a fetch stream is left un-drained at session exit — confirmed on a real macOS box (Apple M4) that it's the aiopquic/picoquic close drain over loopback, *not* pytest teardown as first assumed — tipping loopback-fetch over its timeout. The fetch logic is platform-independent (covered on Linux) and the bench matrix covers macOS loopback delivery; tracked as an aiopquic follow-up.
- **Catalog trim (#24):** disabled the no-answer / unsupported suites that will never pass — `cloudflare-d14` `relay-fetch` and `cf-d16-interop` `relay-join`/`relay-fetch`. Verified against the implementations rather than inferred from the timeout: both `cloudflare/moq-rs` and `itzmanish/moq-rs` READMEs list FETCH as "Not Soon", and the relay neither forwards nor errors a FETCH (open upstream issues cloudflare/moq-rs#57 passthrough, #58 error). Genuine conformance fails are kept (cf-d16 pub-sub routing, quicr-west fetch code=0).

## v0.9.11

### moq_interop_client: accept any structured error as a valid rejection

- `subscribe-error`, `subscribe-before-announce`, and `join` now accept **any** structured error response (SUBSCRIBE_ERROR / REQUEST_ERROR, any code) as a valid "relay refused the request" outcome **by default** — the interop assertion is that the relay *rejected*; the exact error code is now *noted*, not required. This lifts relays that reject correctly but with non-spec codes (e.g. moq-dev-rs's HTTP-style `404 "Broadcast not found"`) on the public runner, where no per-relay `--compat` flag is passed. A timeout / transport error still fails (a structured rejection ≠ silence), and spec-defined codes (TRACK_DOES_NOT_EXIST 0x04/0x10) still pass cleanly without annotation. The trailing-extensions check stays strict.

### interop catalog: cf-d16-interop compat=lenient-extensions

- Tolerate moq-rs draft-16's truncated trailing-extensions block on the `cf-d16-interop` regression target, recovering `relay-ctrl-msg` to 6/6 (COMPAT-annotated). `join`/`fetch` and `pub-sub` remain genuine fails (see issue #24). Affects our own interop regression only.

## v0.9.10

Pairs with aiopquic 0.3.8 (no aiopquic change). Bug-fix release.

### adaptive_bench: BW mode fixes (relay mode broken since 0.9.7)

- **BW relay mode delivered no data.** BW (bandwidth-ramp) mode against a relay (`-r URL`, no `--mode subs`) connected and published (`forward=0`) but **never started a subscriber**, so the relay never sent `SUBSCRIBE_UPDATE forward=1`, `rx` stayed 0, and the ramp aborted on dead-air. Root cause: the subs-mode isolated publisher (added in 0.9.7) reused the `pub_proc` variable and reset it to `None` *before* the BW start-gate, dropping BW relay runs into the subs-publisher branch — which starts a publisher but no subscriber (subscribers there come from `SubsActuator`, absent in BW mode). The subs publisher now uses distinct `subs_pub_proc` / `subs_pub_stop` names so the BW gate fires and starts both pub and sub. Also fixes the `--mp-loopback` `relay_url=None` crash (same fall-through). Subs mode and BW single-process loopback were unaffected.
- **`--mp-loopback` self-test version mismatch.** The mp-loopback self-test delivered no data and logged `_Dispatcher._drain` → `BufferReadError: read out of bounds`: its loopback-server created a `MOQTServer` with no draft (→ draft-14) while the WT subscriber auto-resolved to draft-16, so the server mis-parsed the d16 `CLIENT_SETUP` params. The loopback-server now honors a `draft`, and the self-test pins server + sub to a matching version (`--draft`, default draft-16). Verified across auto / d14 / d16.

### moq_interop_client: auto-draft fallback now covers WebTransport

- The auto-draft fallback added in 0.9.9 (probe the multi-version offer; on SETUP failure pin draft-14) was guarded to raw QUIC only, so a draft-14-only relay that stalls the d16 SETUP **over WebTransport** still failed every case. The fallback now covers **both transports**. Verified against the public moq-rs draft-14 endpoint: WT goes **0/6 → 6/6** (docker + remote), taking the moq-rs interop column from 6/18 to 18/18. draft-16 WT relays are unaffected — the probe succeeds and no fallback fires (it only adds one connect).

### moq_interop_relay: optional dual-transport (two-listener) mode

- New `--quic-port N` runs a second raw-QUIC listener alongside the default WebTransport listener in one process, sharing the global namespace table. One hosted instance can then back **both** a `remote-webtransport` (`--port`) and a `remote-quic` (`--quic-port`) endpoint in the interop runner — without same-port dual-ALPN (which would require aiopquic-level per-ALPN stack dispatch). The single-port docker registration is unchanged (one transport). The module docstring's prior claim of "both on the same port via two parallel listeners" was inaccurate and is corrected.

### Release regression: loopback draft × transport matrix

- The integration tier (which PR + main CI run) now includes `loopback_bench` smokes across **draft-14 / draft-16 × raw-QUIC / WebTransport** and an `adaptive_bench --mp-loopback` (multi-process BW pub+sub) smoke per draft. This guards our own tools against the regression classes that slipped through 0.9.7–0.9.9: session-setup / ALPN breaks (caught by the loopback_bench matrix) and the multi-process publisher/subscriber start path (caught by `--mp-loopback`, which the in-process loopback never exercised). No external relay required.

## v0.9.9 (2026-06-17)

Pairs with aiopquic 0.3.8 (no aiopquic change). Targeted follow-up to
v0.9.8 fixing bench-tool regressions; examples only, no core library
change.

### loopback_bench: explicit draft (raw-QUIC auto fix)

- `loopback_bench` gains `-D` / `--draft` (default **14**), applied to **both** the loopback publisher (server) and subscriber (client) so the raw-QUIC ALPN (`moq-00` for d14, `moqt-NN` for d16+) and the WT version match per side. Previously it passed no draft, so in raw-QUIC mode the auto client offered `["moqt-16", "moq-00"]` while the auto server offered only `moq-00`; aiopquic's server-side ALPN selection rejected the asymmetric offer and the connection closed with QUIC code 376 (`no_application_protocol`) before SERVER_SETUP — the publisher rejecting its own subscriber. This is the same "pin an explicit draft (single ALPN per side)" fix already applied to the loopback fetch/join self-tests in v0.9.8; `loopback_bench` was missed. Server-side multi-ALPN acceptance remains deferred to the version-negotiation refactor.

### adaptive_bench subs-mode controller

- **Shortfall settle gating:** a freshly-added group (one worker hosting K = `--step-subs` self-healing slots) is judged for shortfall only once **mature** (past its startup grace), so the controller no longer stalls the ramp the instant it adds a group whose K subs are still handshaking. A group that never delivers is still caught by the starve reaper.
- **Group-quantized ramp:** the subs-mode step is rounded to whole groups (floor = `--step-subs`, not 1), so ramps/probes move one whole self-healing group at a time — no 1-subscriber crawl, and no sticky sub-group holds after a back-off.
- **Setpoint quantized:** the targeted count snaps to whole groups (`workers × K`), so the reported Target equals the capacity actually hosted instead of reading below it.
- **Mature-only latency:** the p90/mean that drive the SLA back-off count only mature workers. A joining group's catch-up burst (old send-timestamps → seconds-scale p90, seen against backlog-replaying relays) no longer trips a false back-off; sustained congestion still registers once a worker matures.

### moq_interop_client: auto-draft ALPN fallback

- In auto mode (no `--draft`) on raw QUIC, the client probes the multi-version ALPN offer once and, if the handshake fails, pins **draft-14** (`moq-00`) for the run (surfaced as a `# note:` in the TAP output). A draft-14-only relay that picks the client's first offered ALPN (`moqt-16`) and refuses — rather than choosing the common `moq-00` — closes with QUIC 376 or stalls the handshake; the fallback recovers it. Verified against the public moq-rs draft-14 (Cloudflare) endpoint: auto goes **0/6 → 6/6**. Explicit `--draft` and WebTransport are unchanged. The 0.9.8 multi-version order was a global tradeoff (won d16-only relays, lost d14-strict moq-rs/xquic); this restores the d14 columns without giving up the d16 wins. General per-draft client negotiation remains the version-negotiation refactor's job.
- `--draft` also reads a `DRAFT` env var (matching the existing `RELAY_URL` / `TESTCASE` env interface); the ALPN probe's handshake timeout is 5 s (d16 relays clear it in ~0.3 s).

### Interop regression catalog (relays.json)

- `relay-join` / `relay-fetch` no longer skipped wholesale: the suites run on every reachable relay so results are honest — pass where supported, fail where not — instead of hidden behind `disabled_suites`. Verified passing on moqx / moxygen / imquic (d14+d16) and cloudflare-d14 (join); the rest report real fails/timeouts.

## v0.9.8 (2026-06-14)

Pairs with aiopquic 0.3.8; dep floor `aiopquic>=0.3.7` → `aiopquic>=0.3.8`
(needs 0.3.8's real-negotiated-ALPN reporting).

### Multi-version negotiation on auto-draft (raw QUIC)

- When no `--draft` / `draft_version` is given, the raw-QUIC client now offers **every supported version's ALPN**, newest first (`["moqt-16", "moq-00"]`), instead of only `moq-00` (draft-14). A draft-16-only peer negotiates `moqt-16`; a draft-14 peer falls back to `moq-00`; the session sets its version from whichever ALPN the peer **actually** selected (via aiopquic 0.3.8's real-negotiated-ALPN reporting — offering multiple ALPNs is only correct once the negotiated one is known, not assumed to be the first offered). Previously auto offered d14-only, so draft-16-only relays closed the connection (QUIC code 376 = `no_application_protocol`) before SERVER_SETUP — the dominant failure against d16-only peers in the public moq-interop-runner. Explicit `--draft` is unchanged. (WebTransport auto already resolves to the latest draft as of 0.9.7; d14-only WT peers still require explicit `--draft 14`.)
- Loopback fetch/join self-tests now pin an explicit draft (single ALPN per side) rather than relying on the accidental d14 auto-default; auto/multi-version negotiation is exercised against real relays. Server-side multi-ALPN acceptance (so an aiopquic server can take an auto client's multi-version offer) is deferred to the relay-column work.
- Known limitation: a draft-14-only server that selects the client's *first* offered ALPN and rejects (rather than choosing the common one) — e.g. some moq-rs draft-14 deployments — will reject the multi-version offer with `no_application_protocol`. Pass an explicit `--draft 14` for those peers. The clean fix is per-draft client registration (one pinned ALPN per target, the way moq-rs registers separate draft entries); auto offers all versions for the common case where the peer negotiates correctly.

## v0.9.7

Pairs with aiopquic 0.3.7; dep floor `aiopquic>=0.3.6` → `aiopquic>=0.3.7`.

### Saturation / stream-churn under load

- Two-budget producer model: per-stream `tx_max_inflight_bytes` (1 MiB) over aiopquic's aggregate `tx_max_queued_bytes` gate (4 MiB). Bounded RSS and latency under high group/stream churn on both transports.

### Teardown livelock fix

- Writes to a dead session/connection raise `CancelledError` instead of spinning, so producer tasks unwind promptly at shutdown (pairs with the aiopquic closed-connection suspend fix).

### Publisher lifecycle + liveness

- PUBLISH_DONE lifecycle guard: a track that has sent SubscribeDone no longer generates objects (ends "publish after done"); d16 request-id fallback when the subscribe request-id is absent.
- `keep_alive_interval` and `socket_buffer_size` passthrough to the transport.

### CLI uniformity (example tools)

- `--max-queued-bytes` / `--max-inflight-bytes` across the bench tools.
- Transport flag standardized to `-q` / `--quic` / `--use-quic`.
- `-h` = host, `-?` = help (mysql/psql convention).

### Interop

- Interop client per-case timeout hardening (absorbs WAN / cold-relay latency; ships in the GHCR image the public moq-interop-runner uses).
- Regression harness: per-relay `compat` forwarding; catalog cleanup (quicr-west → d16-only + `libquicr` compat; moqtail disabled pending a known WT path).

### Bench harness (adaptive_bench)

- Batched, self-healing subscriber workers: one process hosts K = `--step-subs` subscriptions and reopens individual drops internally — drives thousands of subscribers without one OS process per sub.
- Subs-mode publisher isolated into its own process (decoupled from the controller event loop).
- Three-timescale knobs (`--join-rate` / `--stagger` / `--interval`); loop-lag probe (`AIOMOQT_LOOP_LAG=1`); uvloop opt-in.

### Diagnostics / docs

- Diagnostic audit: removed the `AIOMOQT_MON` backpressure monitor and `DESYNC_TRACE`.
- Benchmark/performance content extracted to PERFORMANCE.md.

## v0.9.6

Pairs with [aiopquic 0.3.6](https://pypi.org/project/aiopquic/0.3.6/);
dep floor `aiopquic>=0.3.5` → `aiopquic>=0.3.6` (Lens B primitives,
per-stream typed pressure helpers, picoquic patches upstreamed,
ring-rename catch-up).

### Lens B stream_write_drain refactor + paced yield throttle

- `MOQTSession.stream_write_drain` shrunk from ~150 lines to ~55 by delegating wire-level mechanics to aiopquic's `send_stream_data_drained`. The per-stream sc->tx ring + edge-trigger drain event is in aiopquic where the rings live; aiomoqt only owns the application-layer **policy** (byte budget, latency target, cancellation). This is the backpressure-placement principle landed: aiopquic provides primitives, aiomoqt expresses intent.
- Paced-rate fall-through fix: when `track.rate` drops below the asyncio sleep precision floor (~50-200 µs on Linux/WSL2), the loop now yields `sleep(0)` 1-in-N (`_PACED_YIELD_EVERY = 32`) instead of skipping yields entirely. Skipping was starving `-P 8 -r 70K` runs and triggering BBR cwin collapse from spurious RTT spikes.
- `-r` is now an **AGGREGATE** rate across all subgroup streams (not per-stream). Per-stream emit cadence is `rate / num_subgroups`. CLI semantics now match the natural reading: `-r 80000 -P 8` means 80K obj/s total at 10K/s per stream.

### tx_max_inflight_bytes safety ceiling (16 MB default)

- `MOQTSession.DEFAULT_TX_MAX_INFLIGHT_BYTES = 16_000_000` ships as a producer-side byte-budget cap. Hysteresis: producer parks at `stream_tx_buf_used > HIGH`, resumes at `< HIGH // 2`. Without this, sustained max-rate sends could overrun aiopquic's tx ring and cascade memory growth. The 16 MB ceiling lets the typical user approach the API and get high performance with the least likelihood of crashing; advanced users can override via the constructor or `--max-inflight-bytes N` on `loopback_bench`.
- The byte-budget gate uses the typed primitive `stream_tx_buf_used(sid)` (introduced in aiopquic 0.3.6 Lens B), not a heuristic. Was a no-op in 0.3.5 because it queried the wrong primitive.

### Bounded sub_bench memory

- `sub_bench` previously held every per-object latency sample in an unbounded list, causing 5–18 GB RSS on long runs. Now keeps running stats (count, sum, sum-of-squares, min, max) + a reservoir-sampled subset (default 10K entries) for percentile estimation. RSS bounded regardless of duration.

### loopback_bench tracemalloc + post-shutdown counter dump

- `AIOMOQT_TRACEMALLOC=1` (off by default) starts tracemalloc with a baseline snapshot at +2 s after the subscriber connects and an end snapshot before cleanup. The diff localizes what GREW during steady-state operation — isolates Python-side allocation from aiopquic C-side rings.
- `AIOMOQT_TASK_DUMP=1` (off by default) also enables a final post-shutdown aiopquic counter dump after `quic_server.close()` + 500 ms drain delay. Standing diagnostic capability for future memory / lifecycle investigations.

### Catch up to aiopquic ring rename

- `tx_ring` / `rx_ring` references updated to `tx_event_ring` / `rx_event_ring` (matches aiopquic 0.3.6's nomenclature pass). `get_tx_drain_event` becomes `tx_event_ring_drain_event`.

### Utility

- `wait_cond_timeout(coro, timeout)` helper added; `track.wait_closed()` drops its `timeout` parameter (callers compose with `wait_cond_timeout` for clearer call-site semantics).

### CI hardening

- bash watchdog around `sub_bench` so the log is captured before SIGTERM hits the process.
- `pub_server -u` so the "ready on" banner reaches the log before grep races against it.
- Polling for `pub_server` ready instead of a fixed `sleep 1.5`.
- Interval table assertion replaces "Objects" summary check (interval table always emitted, summary block can be cut off by close-time signal).

### Known issues (deferred)

- Saturation-stress edge cases on the producer-side stream lifecycle (see aiopquic 0.3.6 Known Issues — pub-stream orphan at saturation, shutdown drain miss, `-P 8 -g 200` double-free). Sub-saturation workloads are clean; these manifest only at sustained max-rate.

## v0.9.5 (2026-05-26)

Pairs with [aiopquic 0.3.5](https://pypi.org/project/aiopquic/0.3.5/);
dep floor `aiopquic>=0.3.2` → `aiopquic>=0.3.5`.

### WT receiver bloat (RELEASE BLOCKER) — root cause + fix

`_WTSessionMixin._on_event` in `protocol.py` previously called `super()._on_event(ev_tuple)` for every WT event, then re-dispatched stream/datagram events via `quic_event_received` for the MoQT data path. The `super()` call enqueued `_EVT_WT_STREAM_DATA` / `_EVT_WT_STREAM_FIN` / `_EVT_WT_DATAGRAM` events into per-stream `asyncio.Queue` instances inside `WebTransportSession._stream_inbox` — but aiomoqt never consumes those queues (it routes via the QuicEvent translation path instead). Every queued event held a reference to the `memoryview` payload, which in turn pinned the underlying `aiopquic` `StreamChunk` alive. At 2.5 Gbps the leak grew ~60K chunks/sec → 5–18 GB RSS within 30–60 s.

Fix: skip `super()._on_event(ev_tuple)` for the event types we translate locally. Session-level events (ready / closed / draining / new_stream / tx_drained) still go through the base handler for their queue / Future signaling. After the fix: `chunks_alive_total` stays in single digits, RSS bounded, throughput unchanged (~2.3 Gbps), p99 latency drops from 384 ms (cliff) to 39 ms. Verified at 60 s sustained loopback with SIGUSR2 counter dumps.

### Per-session data-stream chain introspection

- `_MOQTSessionMixin._dump_data_streams(file=stderr)` walks `_data_streams` and reports per-stream `StreamChain` capacity + parse progress (`bytes_total`, `group_id`, `object_id`, parser type). Returns the dict for programmatic use.
- `aiomoqt.utils.taskdump`'s SIGUSR2 handler extended to walk live `MOQTSession` instances and emit the chain dump after the aiopquic counter dump. Tells you in one signal whether bytes are pinned at the chain layer (parser hot path) or downstream (was the diagnostic that localized the bloat above).

### WT-server d16 draft pin

`MOQTSessionWTServer.__init__` now calls `set_moqt_ctx_version(session.draft_version)` symmetrically with the raw-QUIC ALPN handler and the WT-client init path. Without it, the global `moqt_version` stayed at `MOQT_VERSION_DRAFT14` on the server, so `ClientSetup.deserialize` expected the d14 wire format (version list first) while a d16 client sent the d16 format (no version list) — observable as `BufferReadError` on the first incoming `ClientSetup`. Unblocks 2-proc WT d16; validated at 2.2-2.3 Gbps p99 75ms.

### Observability

- `--cc-algo` flag exposed on `MOQTServer` / `MOQTClient` and 11 example tools (`loopback_bench`, `pub_server`, `sub_bench`, `pub_bench`, `multi_sub_bench`, `adaptive_bench`, `relay_bench`, `pub_example`, `sub_example`, `server_example`, `join_example`). Passes through to `QuicConfiguration.congestion_control_algorithm`. Default BBR.
- `python -m aiomoqt.versions` / `aiomoqt-versions` documented in README ("Reporting issues" section). Chains through `aiopquic.versions` for full stack: aiomoqt + aiopquic + picoquic + picotls.

### Tooling

- `[tool.ruff] line-length = 100` retained as the standard (aiopquic now matches).

### Pressure-based yield in `stream_write_drain`

`PublishedTrack._generate_subgroup` previously yielded with
`asyncio.sleep(0)` every 64 objects on the unbounded-rate (`-r 0`)
path. On fast Python publish loops that count-based heuristic can
starve the picoquic worker between yields, capping throughput well
below the transport ceiling.

`MOQTSession.stream_write_drain` now performs a soft pressure-based
yield: after a successful (non-`BufferError`) write, it checks
`tx_pressure(stream_id)` and `await asyncio.sleep(0)` if pressure
exceeds 0.5. Every aiomoqt sender benefits — including third-party
publishers that drive the API directly, not just `PublishedTrack`.

The count-based `else: ... asyncio.sleep(0)` block in
`_generate_subgroup` is removed; bounded-rate (`-r N>0`) callers pace
via `asyncio.sleep(1/rate)` as before.

## v0.9.4 (2026-05-16)

Pairs with [aiopquic 0.3.2](https://pypi.org/project/aiopquic/0.3.2/);
dep floor `aiopquic>=0.3.1` → `aiopquic>=0.3.2`.

### `_extensions_decode` buf_end plumbing (d16 Track Extensions)

`_extensions_decode(with_length=False)` fell back to `buf.capacity`
(allocated size, not data length) when no end was supplied — read
past payload into uninitialized heap. Surfaced as a macOS test-order
flake where prior-test bytes shaped like a valid KVP overwrote the
real value. d16 §9.13 has no sequence terminator on Track
Extensions; the bound must come from the outer frame length.

Fix: `_extensions_decode` requires `buf_end` when `with_length=False`;
raises on overrun with diagnostic logs. Every control-message
`deserialize` now takes `buf_end: Optional[int] = None` uniformly;
the dispatcher always passes it.

### Perf

Single drain coroutine, `next_object_bytes` push API, event-driven
TX backpressure — paired with aiopquic 0.3.2's GSO send_length_max,
Cython `parse_object_subgroup`/`drain_rx_callback`, and SPSC
TX-drain wakeup.

### Test hygiene

Four stale WT `pytest.skip("WT fetch path returns empty results")`
blocks removed — the underlying picoquic_close UAF is fixed in
aiopquic 0.3.2. **195 passed / 0 skipped** (was 191/4).

### Verification

Pytest 195/0/0; regression unit + integration green; interop
`moqx-main` and `moxygen-fb` both 6/6 ctrl + 3/3 pub-sub on all
4 corners (d14/d16 × WT/raw-QUIC); linux + macOS (Apple M4) confirmed.

## v0.9.3 (2026-05-13)

Pairs with [aiopquic 0.3.1](https://pypi.org/project/aiopquic/0.3.1/);
dependency floor bumped from `aiopquic>=0.3.0` to `aiopquic>=0.3.1`.

Two stacked regressions that broke WT against every moxygen / mvfst
real relay starting in 0.9.0 (only loopback was being tested before
this release). Also picks up the receiver-side dispatch perf wins
from aiopquic 0.3.1 (Cython drain_rx coalescing, WT Queue allocation
bug, layering cleanup).

Sustained mp-loopback verification on Ryzen WSL2 (paired with
aiopquic 0.3.1, 30 s windows):

| Target | Delivered | avg lat (0.9.2 / 0.9.3) | Loss |
|---|---|---|---|
|  250 Mbps |  250 Mbps |  32 ms / **3.9 ms** | 0 |
|  500 Mbps |  506 Mbps | 567 ms / **8 ms**   | 0 |
|  980 Mbps |  987 Mbps | 3938 ms / **65 ms** | 0 |
| 1500 Mbps | 1.3-1.4 Gbps | — / ~150 ms       | 0 |

Cross-platform sanity on macOS (Apple M4):

| Target | Tx | Rx | avg lat |
|---|---|---|---|
| 250 Mbps  | 253 Mbps  | 261 Mbps  | **0.5-0.9 ms** |
| 500 Mbps  | 506 Mbps  | 526 Mbps  | **1-2 ms**     |

### Interop fixes (WT against real relays)

Both bugs were invisible in loopback testing because both ends of
the connection were aiomoqt and committed the same spec violations
symmetrically. Only real-relay interop exposed them.

**Bug 1 — `utils/url.py:91` stripped leading `/` from path**

`parsed.path.strip("/")` produced `:path: moq-relay` on the wire
instead of `:path: /moq-relay`. qh3 in 0.8.x silently re-prepended;
aiopquic does not (only normalizes empty path to "/"). Result:
HTTP/3 servers correctly rejected the malformed `:path`
pseudo-header. Fix: rstrip trailing only, then prepend `/` when
missing.

**Bug 2 — `WT-Available-Protocols` not advertised in d16+ WT**

Per moq-transport-16 §3.1: "MOQT uses ALPN in QUIC and
'WT-Available-Protocols' in WebTransport to perform version
negotiation." aiopquic was passing NULL for picowt_connect's
subprotocol arg (no `WT-Available-Protocols` header sent), so
moxygen had nothing to bind its negotiated `version_` to and fell
back to legacy CLIENT_SETUP version-array parsing, which d16
omits per spec — connection rejected.

Fix: aiopquic 0.3.1 plumbs `wt_available_protocols: list[str]`
through to `picowt_connect`. aiomoqt's `MOQTClient._connect_wt`
derives the subprotocol from the configured draft
(`["moqt-16"]` for d16+; nothing for d14 legacy WT).

**Bug 3 — Draft API conflated short int and full IETF hex**

CLI/example callers were passing the bare draft number (e.g.
`16`) into `MOQTClient(draft_version=...)`; the internal
`_moqt_version` stored that bare `16`, then compared it against
`MOQT_VERSIONS = [0xff00000e, 0xff000010]`. The comparison
always failed; ServerSetup was rejected "unsupported version
0x10".

Fix: new `moqt_version_from_draft(draft) -> int` helper in
`types.py` validates input is a recognized draft number and
normalizes to the IETF version code at the MOQTClient/MOQTServer
API boundary. Strict reject of unsupported drafts or hex form
with a clear error.

(Future refactor planned to keep draft as int throughout aiomoqt
internals, deferred from 0.9.3 — see memory note.)

### Verification matrix

All 4 corners green against local moqx (mvfst :4433 +
picoquic :4434) and public moqx-main.ci.openmoq.org:

| | raw QUIC | WebTransport |
|---|---|---|
| **d14** | ✅ pub-sub roundtrip, 0% loss | ✅ pub-sub roundtrip, 0% loss |
| **d16** | ✅ pub-sub roundtrip, 0% loss | ✅ pub-sub roundtrip, 0% loss |

Catalog-wide relay_probe (probed per-relay to avoid handshake
rate-limit artifacts): moqx-main, moxygen-fb, quicr-west,
red5-moq, moqtail, imquic, cloudflare-d14, cf-d16-interop all
respond on at least one supported transport/draft combo.

### Regression lockdown

New `aiomoqt/tests/test_interop_invariants.py` — 16 unit tests
(no network) locking down the specific wire-format invariants
where the 0.9.x bugs manifested:

- URL path leading-slash preservation
- `moqt_version_from_draft` validates input form
- ALPN derivation by draft number
- `MOQTClient` rejects unsupported drafts and hex wire form
- Supported-version set pinned

Test suite: 175 → 191 (16 new lockdowns).

### Compatibility

- `MOQTClient(draft_version=N)` now strictly accepts the draft
  number (e.g. `14`, `16`). Internal callers that previously
  passed the full IETF code (e.g. `MOQT_VERSION_DRAFT16 =
  0xff000010`) need to switch to the draft number. In-tree
  callers (tests, examples, microbench) already updated.
- No wire-format change. Existing `MOQT_VERSION_DRAFT14/16`
  constants still hold the IETF code values for internal use.

## v0.9.2 (2026-05-11)

Pairs with [aiopquic 0.3.0](https://pypi.org/project/aiopquic/0.3.0/);
dependency floor bumped from `aiopquic>=0.2.5` to `aiopquic>=0.3.0`.

The bulk of the v0.9.2 win lives in aiopquic 0.3.0 — receiver-side
durability + WT backpressure that converts data corruption under
slow-consumer conditions into honest latency growth. See the
aiopquic 0.3.0 CHANGELOG for the full architecture writeup.

aiomoqt-side changes in this release:

### Teardown-race fix (`_data_streams` tombstone set)

aiomoqt mp-loopback at end-of-bench produced 1-2 spurious
`stream-type parse failed: 0x1` rejections per run with the classic
missing-5-byte-SubgroupHeader signature. Diagnosed as a teardown
race: `_handle_subscribe_done` sent STOP_SENDING on streams still
actively receiving → publisher's reciprocal RESET_STREAM pop'd the
subscriber's `_data_streams[sid]` state → chunks already in flight
on the wire arrived after the pop → `_on_stream_data` created
fresh state with `parser=None` → parser read the next chunk's first
byte (an ObjectHeader's `0x01`, not a SubgroupHeader type byte)
and failed.

Fix: tombstone dict `_stream_torn_down` populated at every
state-pop site triggered by RESET / STOP_SENDING / UNSUBSCRIBE /
SubscribeDone / session close / natural task-done.
`_on_stream_data` checks this set first and silently drops chunks
for torn-down streams rather than recreating fresh state. Time-
based eviction (30 s window, swept at most once per second) bounds
memory in long-running sessions.

### `AIOMOQT_DESYNC_TRACE=1` debug aid

Env-gated TX / RX first-byte trace at `stream_write_drain` and
`_on_stream_data`. Resolved once at import time so the hot path is
a single Python bool test (effectively free when disabled). When
enabled, logs the first send / first chunk per stream-id with
head_hex so future similar desync investigations have an
out-of-the-box first-anchor.

### Honest sustained verification

60-second mp-loopback sustained runs against aiopquic 0.3.0 on
Ryzen WSL2 (`-P 2 -s 1024 -g 120 --mp-loopback`):

| Target | Delivered | avg latency | Loss |
|---|---|---|---|
|   83 Mbps |   83 Mbps |   5 ms | 0 / 0.6M objects |
|  249 Mbps |  249 Mbps |  32 ms | 0 / 1.8M objects |
|  490 Mbps |  493 Mbps | 567 ms | 0 / 3.6M objects |
|  980 Mbps |  534 Mbps (capped) | 3938 ms | 0 / 3.9M objects |

The 534 Mbps cap is aiomoqt's subscriber-side parse/dispatch CPU
saturation. At sub-saturation rates Phase B holds tight latency
floor; at-saturation Phase B trades latency for integrity (the
TCP trade-off). 0 lost objects across all rates — there are no
parse rejects at any sustained rate in this matrix.

Comparison to the pre-fix world (0.9.1 + aiopquic 0.2.7) at the
same harness and 15 s windows: 250M = 1-2 parse rejects per run,
500M = 2, 1000M = 4063, 1500M = 7130, 2000M = many.

### Smaller items

- `-g` / `--group-size` flag on `adaptive_bench` for tuning the
  publisher's group cadence.
- `MOQTStreamReject` raised on stream-type parse failures (the
  reject-not-abort path) lets a corrupt stream tear itself down
  without taking the whole session with it. Diagnostic-only in
  v0.9.2 (the underlying race is fixed); kept as defense-in-depth
  for whatever the next desync class turns out to be.
- README: dropped earlier suspect "5× drop" framing on
  loopback-vs-wire performance; linked the aiopquic perf breakdown
  for the honest numbers.

## v0.9.1 (2026-05-09)

`--mp-loopback` flag on `adaptive_bench` for multi-process
loopback testing (publisher + subscriber in separate processes,
real UDP loopback through kernel sockets). aiopquic floor bumped
to `>=0.2.5`. README cleanup.

## v0.9.0 (2026-05-06)

Transport migration to **aiopquic** (vendored picoquic-backed asyncio
QUIC) plus perf hardening. Pairs with [aiopquic 0.2.2](https://pypi.org/project/aiopquic/0.2.2/);
the dependency floor is `aiopquic>=0.2.2`.

### Release-blocker resolution

This release was held while a close-time segfault was investigated.
Root cause: double-close UAF in picoquic's `picoquic_close_ex`
wake-list path; fixed in aiopquic 0.2.2. aiomoqt 0.9.0 ships against
the fixed wheel — 0/100 segfaults on full pytest under release-
equivalent build (`-O3 -g`), down from 15/100 on the released 0.2.0
wheel before the fix.

### What changed beyond PR #12

- Dependency floor bumped from `aiopquic>=0.2.0` to `aiopquic>=0.2.2`
  (transitively gets the segfault fix, picoquic submodule bump
  including #2095 worker perf, WebTransport empty-path normalization,
  AB8/AB9 stress benches).
- `path` defaults updated across tests/examples: `"moq"` → `""`/`"/"`
  per the project convention. aiopquic 0.2.2 normalizes empty WT path
  to `/` so consumers don't need to think about it.
- `b7_framer.py` microbench added — TX framer hot-path measurement
  (proven NOT the bottleneck: 395K obj/s sync at 8KB single-stream).
- Adaptive bench polish: `--no-uvloop` flag, `fmt_bps` Mbps→Gbps
  cutover at 1 Gbps (was 500 Mbps), high-water = `rx delivered` (not
  commanded target), uvloop default, txQ ring-depth column,
  parallel `SubsActuator` shutdown, `mp.Queue.cancel_join_thread()`
  to avoid atexit hangs after worker terminate.

### Highlights

- **Switched transport** from qh3 to aiopquic. Major perf gain comes
  from aiopquic's pull-model TX + per-stream RX byte ring + canonical
  MAX_STREAM_DATA backpressure (no more silent drops under high load).
- **Framer-desync-under-load fixed.** The intermittent `framer desync:
  ext_len=...` parse failure that fired at sustained ≥0.5 Gbps to
  moxygen was a transport-level byte-conservation hazard in the qh3
  era; it does not reproduce on aiopquic 0.2.0. Verified by 240s `-P 4
  -t 240` adaptive_bench runs to ≥1.1 Gbps high-water with 0% loss
  across 47 samples.
- **MoQT dataclasses use `slots=True`** — measurable per-object
  hot-path savings on the parser side.
- **StreamChain rewritten in Cython** (now sourced from aiopquic);
  replaces the deque-of-memoryview chain accumulator on the receive
  path.

### API changes

- **Dependency:** `aiopquic>=0.2.0` (was `qh3`).
- **Endpoint vs path rename**: server-side `endpoint=` arg becomes
  `path=` to match the asyncio + aiopquic naming convention.
- **WebTransport bidi routing** (Phase 2): inbound bidi streams use
  `WebTransportStreamDataReceived` with a real WT stream id rather
  than the old strip-WT-header workaround. Cleaner, no longer
  duplicates control-stream logic.

### Adaptive bench (`aiomoqt.examples.adaptive_bench`)

- `-t / --duration SECONDS` hard cap.
- `--keylogfile PATH` plumbed through MP pub+sub workers (PATH.pub /
  PATH.sub for Wireshark TLS decryption).
- Jitter column + auto-discovered default trackname.
- Subscribers' `rx_mbps` aggregated correctly across MP workers
  (delta-snapshot bug fix).
- Sequence pub → sub spawn so the relay sees PUBLISH before SUBSCRIBE
  on `--mode subs`.
- Rate-split for `-P > 1`: each subgroup gets `target_mbps / P`
  (was emitting at 4× the commanded rate at -P 4 due to a forgotten
  divisor in the MP pub worker).
- Default priority 128 + duplicate-generator fix.
- `--debug` now streams subprocess logs to parent stderr.

### Hot-path strip

Removed all `AIOMOQT_DESYNC_*` env-gated forensic counters / rolling
CRCs / per-chunk hex tracing from the data-stream RX loop. They
existed during the framer-desync hunt; now that the bug is fixed in
the transport layer they're noise. Net `-170` lines from the RX hot
path. Parse-exception forensic dump (chain hex + last_obj_id +
bytes_total) preserved — only fires on actual failure.

Per-object / per-chunk `logger.debug` calls also stripped: even with
log-level filtering the f-string evaluation cost was measurable at
70K+ obj/sec.

### Other

- Control parser: replace `assert` with logged truncation handler so a
  malformed peer doesn't terminate the process.
- Logger no longer propagates aiomoqt logs to root (caller
  application's logger config wins).
- `.vscode/` untracked — per-developer IDE settings.
- `track.publish(forward=)` experimental flag for optimistic publish
  (NOT spec-supported — diagnostic only).

### Numbers (paired with aiopquic 0.2.0)

- adaptive_bench `-P 1 -t 240`: 1.1 Gbps high-water, 0% loss over 47
  samples through moxygen (mvfst).
- adaptive_bench `-P 4 -t 160`: 758 Mbps high-water, 0% loss over 31
  samples (previously crashed inside 10s with framer desync at
  -P 4).
- 179/179 aiomoqt tests pass.

### Removed / not-yet

- `qh3` transport path: removed.
- WebTransport server / multi-session H3 — still single-session-per-
  connection; multi-session deferred.
- moq-interop-runner Docker image: deferred.
