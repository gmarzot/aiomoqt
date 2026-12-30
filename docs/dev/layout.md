# Layout

What lives where in the `aiomoqt` repository.

| Path | What |
|---|---|
| `aiomoqt/protocol.py` | session state machine, control + data plane (~420 KB) |
| `aiomoqt/client.py`, `server.py` | `MOQTClient`; `MOQTServer.serve()` / `serve_dual()` |
| `aiomoqt/track.py` | `Track`, `PublishedTrack`, `SubscribedTrack`, `VideoTrack` |
| `aiomoqt/delivery.py` | `StreamMapping`, `ObjectHistory`, `SubgroupDelivery`, `SendLane`, `FanoutDelivery` |
| `aiomoqt/subgroup_fanout.py` | `FanoutTrack`: one aiopquic `fanout()` for a track's subscribers in step; the base of aiomoqt-relay's tracks |
| `aiomoqt/fanout.py` | `FanoutPublisher`: one MSF broadcast on several relays |
| `aiomoqt/moq_fabric/` | moq-fabric mesh (moqx, LAPS) as a leaf node: wire codec, track hashes, `FabricNode`, d18 inner framing (`inner.py`), SNS per session (`ib.py`); node channels this node ends (`channel.py`), and FETCH and TRACK_STATUS sessions over them (`peering.py`, QMUX in `qmux.py`); `moq-fabric-probe` (`tools/moq_fabric_probe.py`) observes and originates; `moq-fabric-bench` (`tools/moq_fabric_bench.py`) sends and measures a track through the fabric |
| `aiomoqt/messages/` | sans-I/O encode/decode; `messages/d18/`, `messages/d20/` for draft-specific shapes (d22 shares d20's) |
| `aiomoqt/agent/` | declarative, JSON-round-tripping specs and `AgentSession` / `Reader` / `Writer`; `agent/mcp/`: MCP over MoQT (experimental), `agent/a2a/`: A2A over MoQT (alpha), both below |
| `aiomoqt/session_metrics.py` | each end's view of a direct session on `(".session",)/metrics`, once a second (experimental, provisional name) |
| `aiomoqt/session_analytics.py` | aiomoqt-relay's Metric Reports to each session about itself on `(".session",)/analytics` (experimental, provisional name) |
| `aiomoqt/request_stats.py` | `RequestStats`: each session's requests by kind and direction, for `requests` metric sets |
| `aiomoqt/relay_records.py`, `relay_sinks.py` | aiomoqt-relay's telemetry records (`docs/dev/relay-records.md`) and the sinks that take them; no relay imports |
| `aiomoqt/cat.py` | CAT credentials in the format moqx verifies: mint, verify, grants |
| `aiomoqt/types.py`, `context.py` | draft numbers, error codes, `DraftProfile`, `profile_for()` |
| `aiomoqt/media/` | MSF catalog (msf-02, reads msf-01), `broadcast.py` composer, LOC, CMAF, LOCMAF (0.4, reads 0.3) packaging, MPEG-TS packets as MSFTS (`msfts.py`, PCR playout and TS analysis in `tsplayout.py`, a TS file paced to its PCR in `tspacer.py`), Reed-Solomon FEC repair tracks for MSFTS (`fec.py`, experimental); ingest (PyAV, DASH, MPEG-TS, TS over UDP, TS over SRT via cymedia in `srt.py`) and synthetic sources; `abr.py` ABR ladder on cymedia |
| `aiomoqt/tools/` | CLI tools: pub/sub/loopback/adaptive benches, `pub_server`, `load_sim`, `pub_media` / `sub_media`, `abr_ingest`, `relay_probe`, `moq_interop_client`, `moq_interop_relay` (aiomoqt-relay), `moqtest_origin`, `relay_status`, `relay_events` (the relay's `--otlp` events), `relay_recorder` (its `--records-file` records), `relay_observer` (the records' helper process), `relay_guard` (`--guard`: per-address limits and the access file), `relay_sampler` (the telemetry sample status and reports are built from), `relay_client_reports` (`--collect-session-analytics`); `scenarios/` for `load_sim` |
| `aiomoqt/utils/` | CLI grid (`cli.py`), stats, URL parsing, logging, bench workers; `otlp.py` (OTLP/HTTP log exporter); `object_merge.py` (`ObjectMerge`: first copy of each object of a track several feeds carry, for the relay) |
| `aiomoqt/examples/` | minimal pub, sub, join, server and agent examples; ship in the wheel |
| `aiomoqt/versions.py` | `aiomoqt-versions`: aiomoqt, aiopquic, picoquic and picotls build info |
| `aiomoqt/tests/` | the pytest tree, **inside** the package dir, left out of the wheel |
| `tests/` | `release_regression_test.py` (tier runner) + `relays.json`; `contrib/` = contribution-runner sweep; `moqdev-smoke/` = moq-dev's relay smoke in Docker. No pytest files |
| `deploy/aiomoqt-relay/` | compose, nginx and runbook for the public aiomoqt-relay |
| `docs/` | bench and demo runbooks; CAT auth flows (`cat-auth.md`); `.session` metrics (`session-metrics.md`) and analytics (`session-analytics.md`); the relay's OpenTelemetry export (`otlp.md`) |
