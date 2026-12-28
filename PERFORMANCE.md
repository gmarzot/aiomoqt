# aiomoqt Performance & Benchmarks

How to benchmark the stack, what governs latency and throughput, and point-in-time observed numbers. All figures are **observations on specific hardware, not absolute capabilities** (UDP loopback rate, CPU, and scheduler move them substantially) — calibrate on your own with the commands below.

The transport-layer view (TX/RX dataflow, flow control, configuration
parameters) lives in
[aiopquic DATAFLOW.md](https://github.com/gmarzot/aiopquic/blob/main/DATAFLOW.md);
transport-layer baselines and runtime tuning (jemalloc, GSO) in
[aiopquic PERFORMANCE.md](https://github.com/gmarzot/aiopquic/blob/main/PERFORMANCE.md).

## Bench tools

| Tool | Topology | Measures |
|------|----------|----------|
| `loopback_bench` | single process, no relay | canonical stack benchmark — pub and sub share one event loop |
| `pub_server` + `sub_bench` | two processes, no relay | per-side CPU isolation; each side gets its own core(s) |
| `pub_server --fanout` + N `sub_bench` | one publisher process, N subscribers, no relay | publisher fan-out: one shared track, a send lane per subscriber; `--workers N` spreads connections over N picoquic threads |
| `pub_bench` / `sub_bench` | through a relay | end-to-end relay path; relay capacity is usually the wall |
| `adaptive_bench` | loopback or relay | rate ramp until latency/buffer growth degrades |

```bash
# Single-process loopback (no relay; -Q = raw QUIC, default WT)
python -m aiomoqt.tools.loopback_bench -P 8 -s 4096 -g 200 -t 30 -Q

# Two-process (shell 1 publisher, shell 2 subscriber). The publisher
# serves WT at "/" (-Q serves raw QUIC: dial moqt://localhost:4434); the
# subscriber needs -k for the self-signed loopback cert. -t goes on the
# subscriber here (pub_server runs until Ctrl-C). Omit -T to exercise
# track-name discovery; -N must match the server's namespace.
python -m aiomoqt.tools.pub_server -P 8 -s 4096 -g 200 -r 35000 -N aiomoqt
python -m aiomoqt.tools.sub_bench https://localhost:4434/ -N aiomoqt -k -t 30 -i 5

# One publisher process, many subscribers: run several sub_bench against
# one shared track (-P must be 1).
python -m aiomoqt.tools.pub_server --fanout --workers 4 -Q -s 4096 -g 200 -r 0

# Through a relay (the URL scheme selects the transport)
python -m aiomoqt.tools.pub_bench moqt://relay.example.com:4433 -s 4096 -P 4 -r 8000 -t 30
python -m aiomoqt.tools.sub_bench moqt://relay.example.com:4433 -i 5
```

Convention: set `-t` on the publisher only; the subscriber exits on the
track's natural close.

### Common options

| Option | Description | Default |
|--------|-------------|---------|
| `URL` | Dialing tools: `moqt://` = raw QUIC, `https://` or bare `host:port` = WebTransport | — |
| `-Q, --quic` / `-W, --wt` | Listening tools: raw QUIC / WebTransport; both = one port | WT |
| `-N, --namespace` | Track namespace | `aiomoqt` |
| `-s, --object-size` | Payload size (bytes) | 4096 |
| `-g, --group-size` | Objects per group (each group = fresh stream per subgroup) | tool-specific |
| `-P, --streams` | Parallel subgroup streams | 1 |
| `-r, --rate` | Aggregate objects/sec across all streams (0 = max) | 0 |
| `-t, --duration` | Duration seconds (publisher side) | tool-specific |
| `-i, --interval` | Report interval seconds | 5 |
| `--cc-algo` | Congestion control (bbr, bbr1, c4, cubic, newreno, ...) | bbr |
| `--draft` | MoQT draft version | tool-specific |
| `--max-queued-bytes` | Aggregate publisher TX budget, all streams | aiopquic default |
| `--max-inflight-bytes` | Per-stream publisher TX budget | aiomoqt default |

Publisher flow selection for relays that require a specific message
pattern: `--pub-ns` (PUBLISH_NAMESPACE only, wait for SUBSCRIBE),
`--pub-both` (both), default PUBLISH only.

## What governs latency: paced vs unpaced

The two runs measure different things:

- **Paced (`-r` below saturation)** measures the *stack*: how fast an
  object moves pub → wire → sub when nothing is queued. Healthy
  numbers are sub-millisecond to a few milliseconds on loopback.
- **Unpaced (`-r 0`)** measures the *TX budget*: producers run until
  backpressure parks them, so a standing queue equal to the budget sits
  in front of every object. Steady-state latency ≈ aggregate budget ÷
  drain rate — e.g. a 4 MiB budget draining at 3 Gbps ≈ 10 ms. That
  latency is the configured queue depth, not stack overhead.

Two budget parameters bound publisher run-ahead (sender-side mirrors of
QUIC's MAX_DATA / MAX_STREAM_DATA):

- `--max-queued-bytes` (aiopquic `tx_max_queued_bytes`) — aggregate
  across ALL streams; the bound that short-stream churn cannot bypass.
  Lower it for tighter unpaced latency at the cost of throughput
  headroom; 0 disables.
- `--max-inflight-bytes` (aiomoqt `tx_max_inflight_bytes`) — one
  stream's queue; fairness across streams and the binding constraint
  for long-lived single streams; 0 disables.

See aiopquic DATAFLOW.md for the full model (park/resume hysteresis,
where each budget engages, counter signatures).

## Observed numbers (point in time)

Observed on AMD Ryzen 7 PRO 7840U, WSL2, Linux 6.6, in-process
loopback (`loopback_bench`, pub and sub sharing one core pool), ~3–4 KiB
objects. **Treat as one sample of what this stack does on that
machine** — same commands on other hardware will differ, and loopback
shares CPU between both endpoints, so two-process and LAN topologies
shift the numbers again.

| scenario | throughput | latency |
|---|---|---|
| raw QUIC, 1 stream, unpaced | ~2.9 Gbps | p50 ~3 ms, p99 ~7 ms |
| raw QUIC, 8 streams, group churn (200-obj groups), unpaced | ~2.9 Gbps @ ~110 K obj/s | p50 ~5–9 ms, p99 ~12–16 ms |
| WebTransport, 8 streams, group churn, unpaced | ~3.0 Gbps @ ~90 K obj/s | p99 ~13 ms |
| paced below saturation (either transport) | (offered rate) | sub-ms to low-ms p50 |

Memory stays bounded in all of the above (RSS well under 100 MB for
the whole two-endpoint process) — sustained churn does not accumulate.

Unpaced latency in this table is dominated by the default TX budgets,
per the section above; lower budgets trade throughput stability for
latency.

## Interop

Interop against live public relays runs as the `interop` tier of
`tests/release_regression_test.py`: the
[moq-interop-runner](https://github.com/englishm/moq-interop-runner)
control-message cases plus pub-sub, discovery, join, fetch and data
checks, per relay, draft (16 to 22) and transport. The weekly
`interop-regression` workflow posts the per-relay table in its job
summary. [`tests/relays.json`](tests/relays.json) is the catalog, with
per-endpoint drafts, notes, and non-gating or disabled suites.

## Appendix: example loopback runs (single box)

Raw results from one machine, for shape — not averaged, not a
benchmark claim. `loopback_bench`, single process (publisher and
subscriber share the host), no relay.

**Box:** OCI Ampere A1 (free tier), 4 vCPU aarch64, Ubuntu, CPython
3.14.6 (no WSL). aiopquic/aiomoqt built on-box.

| transport | object | rate | result |
|---|---|---|---|
| WT  | 3100 B | max     | 1.83 Gbps, p50 14.3 ms, p99 31.8 ms, 0 loss |
| raw | 3100 B | max     | 1.99 Gbps, p50 7.2 ms,  p99 9.5 ms,  0 loss |
| raw | 2048 B | max     | 1.37 Gbps, p50 61.1 ms, p99 66.6 ms, 0 loss |
| raw | 2048 B | 80k/s   | 1.24 Gbps, p50 0.4 ms,  p99 0.5 ms,  0 loss |
| WT  | 2048 B | 80k/s   | 1.11 Gbps, p50 0.3 ms,  p99 0.6 ms,  0 loss |
| WT  | 4096 B | max, -P8 -g200 | 1.98 Gbps, p50 2.1 ms, p99 4.1 ms, 0 loss |
| raw | 4096 B | max, -P8 -g200 | 2.14 Gbps, p50 3.1 ms, p99 3.8 ms, 0 loss |

Notes on reading these:
- **Unpaced (`max`) latency is queue depth, not stack latency.** Same
  2048 B config: unpaced p50 61 ms vs paced (`-r 80000`) p50 0.4 ms —
  the difference is the TX budget the unpaced producer keeps full (see
  the paced-vs-unpaced section above), not stack overhead.
- The paced p50/p99 (~0.3–0.6 ms) is the stack's latency floor on this
  box; unpaced numbers trade that for throughput by design.
- Per-core bound: single-stream throughput here (~1.8–2.0 Gbps) is
  below x86 desktop figures — single-stream loopback is CPU-bound on
  one core, and these are small shared cores. AES-GCM also differs:
  picoquic's x86 Fusion path is unavailable on aarch64.
