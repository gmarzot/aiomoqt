# What's new in aiomoqt 0.15

aiomoqt 0.15.0 against 0.14.1, by theme: scaling the relay, reliable delivery, media publish and subscribe, analytics, and experimental agent support. What to change in existing code and scripts is in [upgrading-0.15.md](upgrading-0.15.md); every change is in the [CHANGELOG](../CHANGELOG.md).

It requires Python 3.12+ and aiopquic 0.8.0.

## 1. Scaling

- **Relay workers.** `aiomoqt-relay --workers N` (and `MOQTServer(workers=N)`) runs N picoquic worker threads that share the port, each with its own connections. Linux only.
- **Fanout (experimental, off by default).** `aiomoqt-relay --fanout` writes an object to all the viewers in step on a subgroup with one call into the transport, instead of one write per viewer. Viewers that fall behind keep to their own send lane. It can be switched while the relay runs (`POST /fanout` on the control socket). `pub_server --fanout` does the same for a publisher.
- **Cheaper writes per viewer.** A group's last object, its end marker and the stream's end leave in one write, so a one-object group (audio, a catalog) costs one write per viewer instead of two. A new stream opens with its header and first object in one send. Objects on a stream that is already open, and datagrams, are written straight from the forwarding step when nothing has to wait. A first object over 64 KiB goes to all viewers from one buffer, where a copy per viewer delayed the first frame of a 4K group.
- **Fewer and shorter garbage-collection pauses.** The relay frees closed sessions and ended tracks by reference counting instead of leaving them to the cyclic collector: locally, 800 sessions coming and going under load left 0.4k objects for the collector instead of 45.7k, and a full pass over the startup heap went from 25 ms to 3.4 ms ([#398](https://github.com/gmarzot/aiomoqt/pull/398)). `--gc-freeze SECONDS` (off by default) freezes the heap on a period, so full passes walk only what the relay made since. Closed sessions' analytics tracks no longer keep them alive until a full pass.
- **Event-loop stalls removed.** Status files and logs are written from threads: an 809 ms stall in a status write and stalls of 118 to 153 ms in log flushes were seen live before ([#389](https://github.com/gmarzot/aiomoqt/pull/389)). An ended track's cache is freed in slices of 2 ms; when 1.3 GiB of cached tracks ended together, the loop stalled up to 386 ms ([#390](https://github.com/gmarzot/aiomoqt/pull/390)). `--stall-trace MS` logs the Python stack when the loop has not run for that long, and `status.json` reports GC passes.
- **Viewers leaving cost less.** The relay finds a departing session's subscriptions and streams by the session; it used to go through every subscriber of every track, so each departure cost time in proportion to the audience.
- **Join rate.** Request streams take the control band, so a SUBSCRIBE_OK no longer waits behind data on a saturated path. `--guard` checks cost the same whatever the number of sessions behind one address (it was about 0.3 ms a request with 500, [#685](https://github.com/gmarzot/aiomoqt/pull/685)). `adaptive_bench --join-rate` and `--join-burst` measure how many new sessions per second, and how large a burst of joins, a relay serves under a watching audience.
- **Slow viewers.** The relay judges a viewer by how far behind in time it is (`--max-queue-age`, or its delivery timeout), the same on every track, not by a byte bound. While the send lanes together hold more than `--cache-bytes`, only the viewers furthest behind are cut back, so one slow viewer does not cost those keeping up. A viewer with a delivery timeout has late groups shed; one without is ended cleanly with TOO_FAR_BEHIND and can subscribe again.
- **Admission and limits.** `--max-subscribers N` refuses new viewers at the limit with a Retry Interval. `--guard observe|on` (off by default) limits each client address: sessions, new sessions per minute, requests, concurrent FETCHes and bytes held; `--access-file` allows or denies addresses.
- **Faster transport.** aiopquic 0.8.0's Linux wheels make calls inside the extension directly instead of through the dynamic linker's indirection. For example, on bare-metal lab hosts against the build before that change: one raw QUIC loopback connection went from 3.22 to 5.16 Gb/s, and aiomoqt-relay serving 2,000 viewers of a 1080p track used 3.2 process cores instead of 3.7 to 3.8. A relay with little traffic gains nothing.
- **Memory bounds.** A cancelled subscription's open streams are reset; a viewer that kept resubscribing grew the relay's memory by hundreds of MB before ([#361](https://github.com/gmarzot/aiomoqt/pull/361)). Finished request streams are closed and returned to the transport: a session stalled at its 513th PUBLISH, and one making many FETCHes ran out of stream credit.

## 2. Reliable delivery

- **Delivery timeouts end to end.** `pub_media --delivery-timeout MS` sets and announces both delivery timeouts on every media track; `sub_media --delivery-timeout MS` asks the publisher for them and uses the same figure as its own playout deadline (`--playout-deadline` sets that apart). Publishers and aiomoqt-relay reset a subgroup stream that is still not delivered that long after its end. A fill keeps its subscription's delivery timeout.
- **No objects lost when a viewer joins.** On drafts 16 and 18 a viewer that fetched the current group while subscribing could miss objects where the two meet. The relay also starts each kind of subscription after the Largest Location its reply reports, so the head of a group is not sent twice.
- **A track's last objects arrive.** After packet loss, the message that ends a track can overtake its last objects. `sub_media` and `SubscribedTrack.wait_closed()` wait for them, at most 5 s. A reset stream keeps its header, so a subscriber learns of the track's end at once instead of 5 s late.
- **Repair by FETCH.** `sub_media --repair MS` fetches the objects a subscription will not deliver (the rest of a reset group, skipped groups), only when they can still arrive in time. It covers MPEG-TS tracks and LOC, CMAF and LOCMAF tracks, through one relay too. With `--on-done resubscribe`, a viewer under repair asks again 0.5 s after each cut.
- **Joining on a lossy path.** An MPEG-TS viewer keeps the whole group it joins in when its streams arrive out of order; it could drop the end of that group. `sub_media --analyze` now says what a viewer dropped: objects that arrived too late (`objects.late`) and groups whose stream was reset (`groups cut short`, `objects.groups_cut_short`); `--repair` through one relay prints its counts for LOC, CMAF and LOCMAF tracks too.
- **FETCH through the relay is complete or says so.** A FETCH the cache covers only in part gets the rest from upstream. An upstream FETCH that stalls, is reset or is refused is no longer passed on as complete: the relay asks the next source, or marks the rest as unknown.
- **Several publishers and failover.** aiomoqt-relay takes every further publisher of a track as a copy, drops repeated objects, and moves to another publisher when the serving one ends or disconnects, without ending the track for viewers. With several `--upstream` origins it keeps a paused standby on each and fills the gap after a switch. A publisher that restarts and numbers its groups from 0 again restarts the track instead of having every object dropped as a copy.
- **Through more than one relay.** `sub_media URL URL ... --ha merge|failover` takes a broadcast through two or more relays as one output, for MPEG-TS, LOC, CMAF and LOCMAF tracks, and fetches what a switch skipped.
- **Moving between relays.** A relay can be drained while it runs (`POST /drain` on its control socket; `DELETE /drain` takes clients again). `sub_media` and `pub_media --reconnect` go on at the address a GOAWAY names; the old relay keeps delivering until the new one does. The relay does the same for its `--upstream` origins.
- **Track ends reported properly.** PUBLISH_DONE counts only the streams of the subscription it ends; a subscriber waited 5 s when it counted others. `SubscribedTrack.end` says how a track ended. `pub_media` ends a clean run with a closing catalog, and `sub_media` exits 0 on it.
- **Stream priorities.** Publishers and the relay order a session's streams by subscriber priority, then publisher priority. With the new default `chain` scheduling, audio published at video's priority no longer goes silent for seconds behind an open video group when the congestion window is the limit.
- **Experimental:** Reed-Solomon FEC repair tracks for MPEG-TS (`pub_media --fec-repair M --fec-block N`, `sub_media --fec`).

## 3. Media publish and subscribe

- **Several video tracks.** `pub_media` publishes more than one video track (`--mp4` repeats; `--ts` takes every H.264/H.265 stream), as one ladder or as separate views (`--video-alt one|each`).
- **MPEG-TS carried unchanged (MSFTS).** `pub_media --ts --msfts` publishes the TS packets unmodified as one track (draft-gregoire-moq-msfts-02), from the first packet, with groups at random access points; 192-byte M2TS packets and SCTE-35 are carried. `sub_media --ts-out` writes them in order to UDP, a file or stdout; `--ts-playout MS` releases them on their PCR behind a fixed buffer; `--analyze` measures the result without decoding.
- **MPEG-TS from a file.** `pub_media --ts FILE` sends a file at the pace of its PCR, as a live feed, and `--loop` repeats it with timestamps and continuity counters running on. It read the file at disk speed before; `--no-pace` still does. `--loop` with stdin, `udp://` or `srt://` is now refused, where it was ignored.
- **More inputs.** `pub_media --ts` takes `udp://` and, with the new `srt` extra, `srt://`. `pub_media --input` reads HLS playlists itself and keeps one timeline across an HLS discontinuity and a DASH presentation's Periods.
- **Catalog and packaging versions.** MSF-02 catalogs with typed fields, LOCMAF 0.4 (draft-einarsson-moq-locmaf-02), CMSF from `abr_ingest --packaging cmaf`, bare LOC frames. The older MSF and LOCMAF versions are still read and can still be published.
- **ABR ingest.** New tool `abr_ingest`: a broadcast goes out unchanged plus an H.264 or AV1 ladder (the `abr` extra), each rung on the source's group and object IDs. `--input URL` reads a file or a live SRT, RTMP, RTSP or HLS source; `--output`, repeated, publishes several ladders from one decode.
- **Direct publisher to subscriber.** `sub_media -Q/-W` can listen instead of dialing, with no relay between, and takes a publisher back after it restarts or reconnects.
- **Start-up.** A publisher answers subscribers from the moment it announces. `pub_media --msfts --pub-ns` announces at connect, before its input starts.
- **Security.** Mutual TLS over raw QUIC and WebTransport (`--client-ca`, `--client-cert`, `--client-key`), `--ca-file` on the media tools, session admission with Common Access Tokens (`--auth-key`, `--auth-token-file`). Logs show a token's length, not its value.

## 4. Analytics throughout the stack

Analytics in this release follows two Internet-Drafts, both at -00:

- **draft-marzot-moq-client-analytics-00**: the Metric Reports a client sends about its session (publisher, subscriber or player), and how a publisher or relay asks for them.
- **draft-marzot-moq-relay-analytics-00**: the reports a relay gives each session about that session (`.session/analytics`), and the sets a relay adds to its own Metric Reports.

The test suite checks the reports aiomoqt sends against both drafts' schemas and value rules.

- **Session IDs.** aiomoqt-relay gives each session a random 64-bit ID in its SETUP (drafts 18 and later; the option's number is provisional) and records it in a private `sessions.json`, so that a client's reports can be matched to its session.
- **Client reports.** `pub_media --analytics` and `sub_media --analytics auto` send Metric Reports (draft-marzot-moq-client-analytics) on an analytics track: session, transport, per-track, media and request sets. A publisher's catalog can ask its subscribers for reports and name where they go. Reports are ended properly before a session closes, and follow a collection point that moves.
- **Relay reports to each session (experimental, d18+).** `aiomoqt-relay --session-analytics` serves each session a `.session/analytics` track with the relay's view of that session only (draft-marzot-moq-relay-analytics), every 2 s by default (`--session-analytics-interval SECONDS`): minimal, or with transport, subscription and track sets when asked. A client can ask for the sets and interval it wants (`--session-analytics-request` on the media tools).
- **Relay collects client reports (experimental).** `aiomoqt-relay --collect-session-analytics` asks each client for its reports and takes them on the same session. `pub_media` and `sub_media --session-analytics` answer it.
- **OpenTelemetry.** `aiomoqt-relay --otlp [URL]` sends its log, an event per session and request, and a Metric Report on an interval to an OTLP collector (OTLP/HTTP JSON, no new dependency; mutual TLS supported). Off by default; client addresses are cut to their network unless asked otherwise. See `docs/otlp.md`.
- **Records file.** `aiomoqt-relay --records-file PATH` writes the same telemetry as JSON lines from a helper process, so a slow disk never costs the relay's event loop.
- **Analytics yields under load (experimental).** When the relay is overloaded, its reports slow down, then go minimal, and return once it is healthy.
- **Operator views.** `status.json` and the dashboard gain cache efficiency, GC passes, send lateness, shed bytes, per-publisher feeds and congestion-control state.
- **Player side.** G5 0.6.0+86ff215b, a browser player and broadcaster built on moq-playa, sends client analytics and shows the relay's per-session reports on both the player and the broadcaster, and sends its final reports before a relay move or close. It plays and publishes LOC, CMAF and LOCMAF over WebTransport on drafts 16, 18 and 22, and follows a relay's GOAWAY to the new relay.

## 5. Agentic support (experimental)

No API stability is promised for anything in this section.

- **MCP over MoQT.** `aiomoqt.agent.mcp` implements the core of draft-jennings-agentproto-mcp-over-moqt-01 in standalone mode, on MoQT drafts 20 and 22, over raw QUIC and WebTransport: the server catalog; control, tool and prompt request/response track pairs matched by JSON-RPC id; progress; cancellation; and a client that reconnects and recovers the responses in flight.
- **Unmodified MCP programs.** Two stdio bridges, `aiomoqt-mcp-bridge` and `aiomoqt-mcp-connect`, carry an existing MCP server and an existing MCP host over MoQT (MCP 2026-07-28, falling back to 2025-11-25).
- **A2A over MoQT (alpha).** `aiomoqt.agent.a2a` carries A2A 1.0 JSON-RPC on the track layout of the A2A binding in draft-nandakumar-agentproto-pace §8.5 (the same in -01 and -02): SendMessage, SendStreamingMessage, CancelTask, GetTask by FETCH, and SubscribeToTask by SUBSCRIBE with a fill, so a late joiner gets the task's history.
- **Demos.** `python -m aiomoqt.examples.mcp_example` runs an unmodified stdio MCP server, two hosts and a relay, and shows three things MoQT adds: a tool call sent before the server exists is answered once it starts; two hosts using the same request id each get only their own progress; a client that drops its session mid-call reconnects and gets what it missed by a fill, with the call run once. `python -m aiomoqt.examples.a2a_example --role worker|client|watcher` runs an A2A task across three terminals through aiomoqt-relay (started with `--active-tracks`): a watcher that joins mid-task gets the task as it stands and the rest, and sees a second task cancelled. `agent_example.py` shows the plain reader and writer API.
- **Not yet:**
  - MCP resource, task and skill tracks; per-client catalogs; server listing; the PACE-dialog mode.
  - Any authorization: no tokens, no principal binding, and aiomoqt-relay does not keep one client's tracks from another. Do not expose it to clients you do not trust.
  - PACE dialog control, invitations and Agent Cards; A2A cancels with its own CancelTask, not PACE CANCEL.
  - MoQT draft 23, which the PACE draft references.
  - Interoperation: both are tested only against aiomoqt itself and its relay.
- Supporting API: `session.register_publish_route()`, `subscribe_tracks(on_skipped=)`.

## Also new

- **Relay mesh (moq-fabric).** aiomoqt-relay joins a mesh of relays over moq-fabric, the relay fabric protocol of draft-evens-moq-fabric-00, speaking the `moq-fabric-02`, `moq-fabric-01` and `moq-fabric` protocol versions, chosen per peer (`--peer`, `--peer-port`, `--node-id`, `--node-metric`; off by default). It forwards for other nodes, announces its own publishers into the mesh, and serves its own subscribers the tracks the mesh announces, at any draft it serves. `--fabric-local NS` keeps a namespace off the mesh. `aiomoqt.moq_fabric.FabricNode` is the library side, and `moq-fabric-probe` and `moq-fabric-bench` join a mesh as a leaf to inspect and measure it. It has run in mixed meshes with moqx and the LAPS relay.
- **Interop.** The client and the relay are tested against the public relays of other MoQT implementations with the moq-interop-runner cases, at drafts 16 to 22 over raw QUIC and WebTransport.
- **Active tracks.** `aiomoqt-relay --active-tracks NS[,TRACK]` keeps matching tracks flowing and cached with no subscriber.
- **Congestion control (experimental).** `MOQTSession.set_congestion_control_algorithm()` switches a live session's congestion control.
- **Load generation at link speed.** On the 100 Gb/s COSMOS testbed at Rutgers WINLAB (see [Acknowledgements](#acknowledgements)), `adaptive_bench` on four load hosts subscribed 5,300 to 5,900 viewers, each on its own QUIC connection, to one 17 Mb/s video track and received 88 to 91 Gb/s, filling the link (raw QUIC, draft 18, standard 1500-byte packets; one run per level). The relay under test in that run was another implementation, not aiomoqt-relay. No object was lost and no packet was dropped at the load hosts. The load tool is not yet cheap: at that level it used about 1.7 times the CPU and 9 times the memory of a native load tool (about 7 MB per viewer). This release makes its viewers lighter ([#758](https://github.com/gmarzot/aiomoqt/pull/758)); a shared stream-data path and smaller receive buffers follow ([#739](https://github.com/gmarzot/aiomoqt/issues/739)).
- **Benches.** `adaptive_bench --hold` (step and hold), `--audio`, `--catalog`; bench viewers can state a latency budget with `--delivery-timeout MS`, as a player does; loss now counts whole groups a subscriber never got. `adaptive_bench --mode subs --step-subs auto` sizes its worker processes itself from one probe worker, so each worker's Python thread sits near half a core, and warns when a worker stays over 0.8 of a core.

## Supported drafts

MoQT drafts 16, 18, 20 and 22, over raw QUIC and WebTransport. Draft 14 is removed. Draft 16 is deprecated and will be removed in 0.16.0. Some features need a newer draft: several concurrent SUBSCRIBEs to one track on a session need draft 20 or later, and session IDs, `.session/analytics` and RENDEZVOUS_TIMEOUT need draft 18 or later.

## Known issues

Medium:
- **A second subscription with a fill loses part of the open group.** On drafts 20 and 22, when a session subscribes a second time to a track of an aiomoqt publisher with a fill or joining FETCH that ends in the open group, the rest of that group arrives on neither ([#570](https://github.com/gmarzot/aiomoqt/issues/570)).
- **aiomoqt-relay takes one subscription per track per session.** A second one is refused with NOT_SUPPORTED and the first keeps flowing; drafts 20 and 22 allow it ([#569](https://github.com/gmarzot/aiomoqt/issues/569)).
- **Delay and memory when a viewer cannot keep up.** aiomoqt-relay queues up to `--max-queue-age` (5000 ms) of a track for such a viewer, at any bitrate. On fast tracks that is seconds of delay for that viewer, and memory over `--cache-bytes` for a few seconds until the viewers furthest behind are cut back. Viewers that keep up are not affected. A lower `--max-queue-age` shortens the queue.
- **Overload.** Past what one relay process can serve, delivery degrades by rate and delay rather than stopping. While thousands of subscriptions end at once, the relay's event loop can stall for seconds. This is under investigation. For example, one relay process with 7 workers and fanout on an 8-core host served 4,000 480p viewers at full rate.
- **Agentic support has no authorization** (see [Agentic support](#5-agentic-support-experimental)).

Low:
- **Descending group order on a slow link:** when two live groups are queued at once, the older one is sent first ([#568](https://github.com/gmarzot/aiomoqt/issues/568)).
- **A subscription that ends while the relay opens a stream for it** gets the draft's "unknown" stream count, and the subscriber waits 1 s before it finishes ([#663](https://github.com/gmarzot/aiomoqt/issues/663)).
- **`--workers N` is Linux only;** a client whose address changes mid-session may be reset.
- **`pub_media --msfts --msfts-subgroup-ms`** (experimental): avoid values of a few ms together with a delivery timeout; after an outage, delivery may not resume.
- **`sub_media` at a GOAWAY:** with `--ha` the relay is re-dialed at the same addresses, and a GOAWAY is not followed with `--fec`.
- **`sub_media -t N`** runs up to 5 s longer than N when it writes files.
- **`sub_media` on a lossy path with `--playout-deadline` or `--ts-playout`:** an MPEG-TS viewer can still lose the group it joins in when its streams arrive out of order; without those switches it no longer does.
- **`sub_media --analyze` on LOC tracks under a delivery timeout:** video the timeout drops shows in no loss column, and audio can arrive later than the timeout allows after an outage.

## Acknowledgements

This release has been actively tested and benchmarked on the COSMOS testbed at Rutgers University's WINLAB. The lab runs covered the relay's behaviour at thousands of viewers, the 100 Gb/s load runs, and delivery over a path with loss and delay. Our thanks to Marc Fiuczynski and Rich Martin of Rutgers WINLAB for their collaboration and for the use of the lab, which helped this release a great deal.

It was also tested and benchmarked on Oracle Cloud Infrastructure (OCI) and Amazon Web Services (AWS).
