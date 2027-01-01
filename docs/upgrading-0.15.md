# Upgrading to aiomoqt 0.15

What changes for code, scripts and configuration written for an earlier version. 0.15.0 is the release where names and units were made consistent, so there are many renames and no aliases: an old name is refused, not silently accepted. What is new is in [whats-new-0.15.md](whats-new-0.15.md); every change is in the [CHANGELOG](../CHANGELOG.md).

## Changes that raise no error

These are the ones to check first: old code still runs and does something else.

- `session.goaway(timeout=)` is in seconds; it was milliseconds. A caller that passed 5000 now waits 5000 s.
- `SubscribedTrack.completed` is True only for a PUBLISH_DONE with TRACK_ENDED or SUBSCRIPTION_ENDED. A session that closes without PUBLISH_DONE no longer counts as completed.
- `stream_scheduling` defaults to `chain`; it was `fifo`.
- aiomoqt-relay ends a viewer that has no delivery timeout and falls `--max-queue-age` behind; it used to lose whole groups and stay subscribed.
- A tool run with no `-t` has no time limit.
- `pub_media` audio defaults to 10 frames per group; it was 1.
- `pub_media --ts FILE` sends a file at the pace of its PCR; it read it at disk speed.
- `sub_media` sends Metric Reports only with `--analytics auto`.

## Requirements, removals and behaviour

- **aiopquic 0.8.0 is required.** Older versions count late ACK-only packets as lost, can crash a relay as sessions come and go, and stop delivery on a lossy path once reset streams have used up the receiver's limits.
- **Draft 14 is removed.** `--draft 14` and `draft=14` are errors, `moq-00` is neither offered nor accepted, and a WebTransport client that offers no WT-Protocol is refused. The draft 14 message classes, error enums and session parameters are gone from the API; the CHANGELOG lists each name. Supported drafts are 16, 18, 20 and 22; draft 16 is deprecated and will be removed in 0.16.0.
- **No `-t` means no time limit**, on every tool and example. A run ends at Ctrl-C or when the media or session ends. Waiting for a session or a catalog is still bounded (by `-t`, or 30 s without one). `sub_media -t 0` now means no limit.
- **Renamed, with no alias:**
  - `aiomoqt.peering` is `aiomoqt.moq_fabric`; the tools `moq-peer-probe` and `moq-peer-bench` are `moq-fabric-probe` and `moq-fabric-bench`. Builds on the old `moq-peering` ALPN no longer peer with it.
  - `adaptive_bench` ramps with `-R`/`--ramp-rate` and `--spread`; `-j` and `-S`/`--stagger` still work. `--join-rate` now has a new meaning: it searches for the highest rate of new sessions a relay sustains.
- **Log wording changed.** Programs that read the logs need a look:
  - Lines read `LEVEL: TAG[ qualifier]: message`, with a capital subsystem tag (`RELAY:`, `MESH:`, `MOQT recv:`, `TRACK:`, `QUIC:`, `MEDIA:`). Tracks print as `<namespace> track=<name>` and namespaces as `a/b/c`.
  - Session lines say "client" or "server" where they said "peer".
  - Control messages crossing the wire log at DEBUG, except a received GOAWAY. At INFO a session logs its setup, its request outcomes and its close. aiomoqt-relay's separate `relay: session ... from` line is gone; "setup complete" names the client's address.
  - A session close caused by the other end's error logs at WARNING, not ERROR. The query of a session's path, where a token can sit, is left out of the logs.
- **Media defaults changed:**
  - LOC payloads in the clear are the bare frame; `loc_bare=` and `--loc-bare` are removed.
  - `pub_media` LOC and CMAF audio defaults to 10 frames per group (was 1). `--audio-frames-per-group 1` restores the old shape.
  - MSF catalogs are draft-ietf-moq-msf-02 by default (`--msf-version draft-01` for the old one), and LOCMAF is version 0.4 (`--locmaf-version 0.3` for the old one). Both versions are read.
  - `pub_media` numbers catalog groups from the wall clock in milliseconds; they counted from 0.
  - `sub_media` sends Metric Reports only with `--analytics auto`; a catalog asking for them no longer turns reporting on.
- **Library callers:**
  - `stream_scheduling` defaults to `chain` (was `fifo`): tracks of one priority on a session share its bandwidth.
  - `SubscribedTrack.end` says how a track ended, and `completed` is True only for a PUBLISH_DONE with TRACK_ENDED or SUBSCRIPTION_ENDED. A session close without PUBLISH_DONE no longer counts as completed.
  - `on_done` is still called at once when PUBLISH_DONE arrives, but `track.end` may not be set yet in it while the last objects are on their way.
  - `AgentSession.reader()` raises `AgentError` on a refused SUBSCRIBE; it raised `MOQTRequestError`.
  - `MediaSubscriber.follow_catalog()` takes the relay key in place of `retry_s`.
  - Entry points use `aiomoqt.utils.cli.run` in place of `asyncio.run`, so Ctrl-C lands between callbacks.
- **aiomoqt-relay behaviour:**
  - A viewer with no delivery timeout whose queue grows older than `--max-queue-age` (5000 ms) now has its subscription ended with PUBLISH_DONE TOO_FAR_BEHIND; before, it silently lost whole groups. `sub_media --on-done resubscribe` joins again at the live edge.
  - A viewer with a delivery timeout that stays behind for longer than `--max-queue-age`, or its own timeout if that is longer, is ended the same way; before, the relay kept shedding its late groups for as long as it stayed.
  - While the relay's event loop is more than 1 s late, a new session's first SUBSCRIBE is refused with EXCESSIVE_LOAD and a Retry Interval; sessions that already have a subscription are not affected.
  - The cache is bounded by memory only (`--cache-bytes`, an eighth of it per track); the 8-group cap is gone.
  - Only `moqt://` and `https://` addresses are taken in a GOAWAY and in `--goaway-uri`.
- **Images:** `ghcr.io/gmarzot/aiomoqt:latest` is the highest stable release, and `:interop` the highest release, pre-releases included.

## Renamed and re-united

One rule now holds for time values. Latency budgets and thresholds are whole milliseconds. Operator timers and intervals are seconds and may be fractional: a value that is usually a second or more reads best in seconds, and a fraction leaves room to experiment below that. Run lengths are whole seconds. A duration switch shows `MS` or `SECONDS` in its help. Library keywords, constants and JSON fields carry a unit suffix (`_ms`, `_s`), except `timeout=` and `interval=`, which are seconds. Names a draft defines keep the draft's unit. There are no aliases: an old name is refused, and an old value in a changed unit is taken in the new one.

The tools no longer keep floors of their own on what you set. A value is refused only when it cannot work: negative, zero where zero has no meaning, not finite, or too small to put on the wire (a report interval under 1 ms). The help says what range is sensible.

Switches and `relay.toml` keys:

| Tool | Was | Now |
|---|---|---|
| aiomoqt-relay | `--lag-limit SEC`, key `lag-limit`, default 5 | `--max-queue-age MS`, key `max-queue-age`, default 5000; 0 still means no limit |
| aiomoqt-relay | `--session-analytics-interval SEC`, at least 1 | `--session-analytics-interval SECONDS`, default 2, any value of 1 ms or more |
| aiomoqt-relay | `--stall-trace MS` took a fraction | whole ms |
| aiomoqt-relay | an unknown `relay.toml` key stopped the relay | it is ignored with one WARNING; `lag-limit` names its replacement and is not applied |
| sub_media | `--deadline MS` | `--playout-deadline MS`, default the delivery timeout |
| sub_media | `--resubscribe` | `--on-done resubscribe` (`--on-done stop` is the default) |
| sub_media | `--target-latency MS` took a fraction | whole ms |
| pub_media | `--analytics-interval MS`, at least 500 | `--analytics-interval SECONDS`, default 2 |
| pub_media, sub_media | `--session-analytics-request-interval MS`, at least 500 | `--session-analytics-request-interval SECONDS` |
| pub_media | `--msfts-packets` 1 to 5000 | 1 or more |
| adaptive_bench | `--too-far-behind SEC` | removed; viewers state `--delivery-timeout MS` |
| adaptive_bench | `--viewer-session-analytics` (a flag), `--viewer-serve-session-analytics SEC` | `--viewer-session-analytics {pub,sub,both}` and `--viewer-session-analytics-interval SECONDS` (with `pub` or `both`). `sub` subscribes to the relay's reports; `pub` publishes the viewer's own |
| adaptive_bench | `--latency-threshold`, `--join-bound` took a fraction of a ms; `-t` took a fraction of a second | whole ms; whole seconds |
| adaptive_bench | `--interval 0`, `--step-subs 0`, a negative `--stagger` were accepted and adjusted or failed later | refused |
| relay_probe | `--timeout`, `--interval` (and `PROBE_TIMEOUT`, `PROBE_INTERVAL`) in whole seconds | seconds, may be fractional |
| every tool with `-P/--streams` | 0 was unchecked, or taken as 1 | refused below 1; `moq-fabric-bench` refuses `-P` above `-g`, where it used the smaller silently |
| bench tools and examples | no delivery timeout switch | `--delivery-timeout MS` on adaptive_bench, sub_bench, load_sim, loopback_bench, moq-fabric-bench, pub_bench, pub_server and the pub, sub and join examples |
| join example | a hard-coded 10 ms delivery timeout and cache duration | `--delivery-timeout`, default 0; no cache duration |

Library callers:

| Was | Now |
|---|---|
| `session.goaway(timeout=)` in ms (0.14.1) | seconds, may be fractional. **A caller that passed 5000 now waits 5000 s.** |
| `MediaSubscriber`, `MediaFeeds`, `MsftsFeeds`: `repair_s=`, `delivery_timeout=`, `deadline_ms=` | `repair_ms=`, `delivery_timeout_ms=`, `playout_deadline_ms=` |
| `session.serve_fetch()`, `serve_fill()`: `delivery_timeout=` in seconds | `delivery_timeout_ms=` in ms |
| `TsPackager.catalog_track()`, `msfts.catalog_track()`: `target_latency=` | `target_latency_ms=` |
| `VideoTrack(gop_seconds=)` (0.14.1) | `VideoTrack(gop_s=)` |
| `FabricNode(keepalive=)`, `withdraw_originated(grace=)` | `keep_alive_interval=`, `grace_s=` |
| `CollectorSessions.aclose(grace=)` | `aclose(grace_s=)` |
| `AnalyticsReporter(interval_ms=)` silently raised a small value to 500 | used as given; `ValueError` below 1 ms or not finite. `SessionAnalytics(interval=)` checks the same |
| the pub, sub and join examples' `main(duration=, delivery_timeout=)` | `main(duration_s=, delivery_timeout_ms=)` |
| `utils.cli.DEFAULT_INTERVAL`, `SETUP_TIMEOUT`; the `moq_fabric.node` timing constants | the same names with `_S` |

Relay output that other programs read:

| Where | Was | Now |
|---|---|---|
| `GET /sessions` | `rtt`, `rtt_min`, `rtt_max` in µs | `rtt_ms`, `rtt_min_ms`, `rtt_max_ms` in ms, null without a sample |
| `status.json` | `tracks[].cache_seconds` | `tracks[].cache_s` |
| `sessions.json` | `interval_s` said 5 | `interval_s` is 6, as written |
| `--records-file` | sessions `rtt*` in µs, tracks `cache_seconds`, subscriptions `stall_time`, links `rtt` in s | `rtt_ms`, `rtt_min_ms`, `rtt_max_ms`, `cache_s`, `stall_time_s`, links `rtt_ms` |
| `sub_media --analyze --report` (mpeg2ts, JSON lines) | `objects.dups`, which counted objects that arrived behind the output and were dropped, never duplicates | `objects.late`; `objects.groups_cut_short` is new |

Log lines: a number and its unit are separated by a space (`12 s`, `250 ms`). The relay's slow-viewer warning gives both figures in whole ms, "queue age N ms (delivery timeout D ms)" or "(--max-queue-age D ms)", where it said "N s behind (deadline D s)". Unchanged on purpose: `status.json` `queue_ms`.
