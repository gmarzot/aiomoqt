# Load and benchmarking runbook

Finding where a relay stops coping, and saying so with numbers. A
feedback-driven ramp on one axis at a time, from a loopback self-test
that needs no setup up to a split run with the publisher beside the
relay and the load generator a network hop away.

Companion to [demo-runbook.md](demo-runbook.md), which covers real media
through the same stack.

## Before anything: paste this in every shell

```
cd $HOME/Projects/moq/aiomoqt
source .venv/bin/activate
export RELAY_WT=https://moqx-main.ci.openmoq.org:4433/moq-relay
export RELAY_QUIC=moqt://moqx-main.ci.openmoq.org:4433/moq-relay
export ASSETS=$HOME/Projects/moq/media-assets
```

Every `python -m aiomoqt.tools.…` line below needs that venv.

**No namespace is set by hand, and there is no `NS` to export.** Two
flows need a pair to agree, and each handles it without one:

- **Flow B** — `pub_bench` and `sub_bench` both default `-N` to
  `aiomoqt`, so omitting it on both makes them meet. `-T v1080p` on both
  is what actually picks the track out.
- **Flow E** — `pub_media` mints `aiomoqt/demo-<rand4>` and prints it.
  Paste that one printed namespace into the audience. `load_sim`
  rewrites the scenario to whatever `-N` it is given; it has no prefix
  discovery, so this is the one copy in the whole runbook.

moqx-main is shared. If someone else is benching, give flow B's pair a
namespace of your own — the same `-N aiomoqt/<something>` on both lines
— rather than sharing the default.

## Hosts, by role

Nothing here is tied to particular machines. A run needs at most two:

| Role | What it runs | Notes |
|---|---|---|
| **relay host** | the relay under test, plus the fixed-rate publisher in a split run | Co-locating the publisher keeps ingest off the network so the measurement is of egress and fan-out. |
| **load host** | subscribers and, in a split run, the whole control loop | One network hop from the relay, which is the path a real subscriber takes. |

Use a **dedicated pair for measured numbers**. Shared CI machines are
fine for functional runs — flows A, B, C and E below — but they build,
test and serve at unpredictable times, and a benchmark that shares a box
with a compiler is not a benchmark. Keep the pair matched in shape; an
asymmetric pair measures the smaller half.

## Host tuning

**Skip this and the numbers are fiction.** Half of it does not survive a
reboot or a resize and reverts silently, so an untuned host still
produces a plausible-looking result.

The settings for relay and load hosts alike (kernel buffers, NIC queues and
qdisc, MTU, connection tracking, CPU placement, load-host limits) are in
moq-test-harness's [HOST-TUNING.md](https://github.com/gmarzot/moq-test-harness/blob/main/HOST-TUNING.md). Its
`bin/testbed-tune.sh` applies them, and `--check` reports them. Two matter
most here: `fq_codel`, not `fq`, because a relay serves every subscriber from
one UDP socket; and checking again after every reboot or resize.

### Emulated RTT

- **Between two hosts.** `netem` installs as the *root* qdisc and would
  otherwise discard the tuned `fq_codel`, so attach `fq_codel` as its child
  rather than replacing it. netem's own
  queue has to hold a full delay-bandwidth product or it drops on its
  own: at 10 Gbps and 50 ms that is around 60k packets.

  ```
  tc qdisc add dev $IF root handle 1: netem delay <ms>ms limit 200000
  tc qdisc add dev $IF parent 1:1 handle 10: fq_codel limit 200000 flows 65536 \
      target 20ms interval 200ms memory_limit 536870912 noecn
  ```

  Applied on both hosts, so the resulting RTT is twice the one-way value.

- **On one host.** `loopback_bench --rtt-ms MS` re-runs
  itself in a private network namespace and puts `netem delay MS/2` on
  that namespace's `lo`; the host's network is untouched. `--link-mbps`
  adds a rate cap and `--loss` random loss. One qdisc carries both
  directions, so the cap and the loss also hit ACKs, and its queue is
  deep (200000 packets): the cap models a deep buffer. It needs
  privileges to create a network namespace: unprivileged user
  namespaces (`unshare -rn`), or run the bench under `sudo`. Without
  them it exits 2. One stream carries at most one flow-control window
  per RTT (16 MiB: 2.7 Gbps at 50 ms, 0.9 Gbps at 150 ms); raise it with
  `--fc-window`, or cap the link below it with `--link-mbps` so that
  congestion control sets the rate.

### Verify before trusting a number

Run `testbed-tune.sh --check`, or the commands in HOST-TUNING.md §7,
immediately before a measured sweep. It changes nothing and reports what is
actually set.

### Load-host density

Every aiomoqt tool gives each subscriber its own QUIC session. They differ in
what subscribers share:

| tool | per process | per subscriber |
|---|---|---|
| `adaptive_bench --mode subs` | `--step-subs` subscribers on one picoquic worker | its own connection and source port |
| `load_sim` | up to `--subs-per-proc` (100) subscriber slots | its own client: its own picoquic worker and socket |
| `sub_bench`, `sub_media` | one session | |

- **A shared worker is far cheaper** than one per subscriber. A tool of your
  own gets it with `MOQTClient(shared_transport=SharedTransport(sockets=N))`:
  one picoquic worker and, on Linux, N source ports taken in turn. Give it one
  socket per session. Sessions on one port hash to one relay worker thread and
  one queue at every hop (HOST-TUNING.md §4). On macOS they share one port.
- **`--step-subs` is also the ramp's step** in flow D: workers start and stop
  whole, so a larger batch packs more subscribers per process and moves the
  ramp in coarser steps.
- **`--step-subs auto` sizes the workers itself.** A worker is one Python
  thread and one picoquic thread, and its subscribers' delay stays flat while
  the Python thread is under about half a core. Before the ramp the tool runs
  one probe worker of the size the track's object rate and size suggest, reads
  that thread's share of a core, stops the worker, and runs every worker at
  the size that share puts at 0.5 of a core: a multiple of 10 from 50 up, at
  most `--max-subs`, and large enough that `--max-subs` fit in no more workers
  than the CPUs the tool may run on. The banner and the summary give the size and the
  probe's share. The probe joins at the run's own spacing, so it lasts the
  worker's startup grace (8 s, longer for a large or slowly joined worker)
  and a few seconds; without a usable share in 10 s more, the suggested size
  is used and a WARNING says so. With any size, a worker whose Python thread
  stays over 0.8 of a core gets one WARNING, and the summary counts them.
- **`load_sim` runs a picoquic worker thread per subscriber,** so on a large
  audience the thread, process and task limits in HOST-TUNING.md §4 bind
  first.
- **`--fc-window`** (16 MiB, per stream and per connection) bounds what each
  subscriber can buffer. It fills only when a subscriber falls behind, but
  size RAM and `udp_mem` for the worst case a run provokes.
- **`--max-queued-bytes` and `--max-inflight-bytes` are publisher send
  budgets** (aggregate, default 4 MiB; per stream, default 1 MiB), not
  receive queues.
- Keep each load host's busiest worker under the headroom in HOST-TUNING.md
  §4: a ramp measures an overloaded load host as readily as the relay.

### Congestion control

`--cc-algo` selects it: bbr, bbr1, c4, cubic, dcubic, fast, newreno, prague.
Since 0.14.0 (with aiopquic 0.7.0) the default is bbr (BBRv3) in every
tool, the examples and aiomoqt-relay; before that the relay defaulted to
cubic.
**Label every result with the algorithm actually used.**
"BBR" does not name the same algorithm across implementations, and a
cubic control run is the one posture every stack shares.

**Use bbr for playback over real paths, not cubic.** cubic, newreno and
dcubic are loss-based: they read every lost packet as congestion and cut
the window. On a long-RTT path with some real loss (Wi-Fi, a busy peering
link) the window is cut faster than it regrows, which takes many RTTs at
long RTT, so the rate settles below what the path carries and can fall
below the video's bitrate, which stalls playback. bbr paces to the
measured bandwidth and RTT and does not back off on scattered losses.
Loopback and a clean LAN hide the difference: there they measure CPU
cost, not congestion control. Compare algorithms on the real path.

**`--cc-options` for fan-out relays.** `--cc-options OPTS` passes an
option string to the controller; the session-flag tools and aiomoqt-relay
take it (`cc-options` in the relay's `--config` TOML). For bbr,
`Q<ratio>` sets the send quantum, the burst it may send at once as a
fraction of a second of pacing rate: `Q0.02` is 20 ms. A relay serving
many subscribers pays CPU per paced packet; a larger quantum sends fewer,
larger bursts, which raises how many subscribers one relay process can
carry at the cost of burstier traffic per subscriber. Measure it on your
relay and path before adopting it, and label results with it like the
algorithm:

```
aiomoqt-relay --port 4443 --cert cert.pem --key key.pem --cc-algo bbr --cc-options Q0.02
```

## Leave no trace

Tuning a host is half the job; handing it back clean is the other half.
**An untuned host produces a plausible-looking result, and so does a host
still carrying someone else's emulated delay.** The second is worse,
because it is invisible: nothing in the output says the path had 50 ms
bolted onto it, and the next person to use the box — or CI — inherits it
silently.

This has already happened here once. Both CI boxes had to have netem
removed after a sweep and were only declared clean once the path was
verified back to 0.38 ms with the native `mq` qdisc.

### After every run

- **Kill the processes first.** Publishers, subscribers, relays and any
  worker processes the ramp spawned. A ramp interrupted mid-flight can
  leave subscriber workers holding sessions open.
- **Remove the emulated delay.** This is the one that matters most. If
  the lab's script applied it, re-running it with the delay set to zero
  clears it; otherwise drop the root qdisc, which also takes netem with
  it and returns the interface to the kernel default:
  ```
  sudo tc qdisc del dev $IF root
  ```
- **Put the device settings back.** Transmit queue length to its original
  value, RPS off (`rps_cpus` to 0 and `net.core.rps_sock_flow_entries`
  to 0). NIC queue counts and ring sizes set with `ethtool -L` and `-G`
  persist until reboot, so either record the originals before changing
  them or plan on rebooting the box.
- **Leave the persistent sysctls alone.** The buffer and backlog settings
  in `/etc/sysctl.d/` are deliberate, shared, and survive reboot by
  design. They are configuration, not residue.

### Verify clean, do not assume

The same discipline as before a run: re-read rather than trust. Check
that the qdisc is back to the host's native one, that a ping between the
pair is back to its native sub-millisecond figure rather than whatever
the sweep emulated, and that no bench processes are still alive. Record
the clean RTT and qdisc name for the pair somewhere, so "back to normal"
is a number you can compare against instead of a feeling.

## What the synthetic load looks like

A **flat stream** is uniform objects at a fixed rate: `-s` object size,
`-r` rate, `-g` objects per group. A **video profile** models a GOP
instead — an I-frame opens each group, then a repeating B/P pattern — so
the large first object per group makes relay scheduling and subscriber
buffering behave the way they do under real media.

`VideoTrack.PROFILES`, and the cost at the default 30 fps, where a
one-second GOP is 1 I-frame, 20 B and 9 P under the `ibp` pattern:

| Profile | I | P | B | avg object | Mbps @ 30 fps |
|---|---|---|---|---|---|
| 240p | 8,000 | 1,500 | 800 | 1,250 | 0.30 |
| 270p | 13,000 | 2,000 | 1,000 | 1,700 | 0.41 |
| 360p | 26,000 | 4,000 | 2,000 | 3,400 | 0.82 |
| 480p | 40,000 | 6,000 | 3,000 | 5,133 | 1.23 |
| 720p | 80,000 | 12,000 | 6,000 | 10,266 | 2.46 |
| 1080p | 200,000 | 25,000 | 10,000 | 20,833 | 5.00 |
| 1440p | 350,000 | 40,000 | 18,000 | 35,666 | 8.56 |
| 4k | 600,000 | 60,000 | 30,000 | 58,000 | 13.92 |
| 4kuhd | 744,000 | 93,000 | 37,200 | 77,500 | 18.60 |

`4kuhd` is the 1080p shape scaled to 16.0 Mbps at a two-second GOP (`-g 60`), as 1080p
is 4.30 Mbps there.

**Rate does not scale with frame rate.** `-r` sets fps; at 60 fps the
same single I-frame amortises over twice as many frames, so the average
object falls and 1080p lands at 8.60 Mbps rather than 10. The three frame
sizes are individually overridable through `VideoTrack`, so the first
object of a group can be made as large or small as the question needs.

**There is no synthetic audio.** The bench tools are video-shaped only.
Audio lives in the media runbook, as a pcm-s16 tone or real AAC.

**Every payload byte follows from the object's location.** A generated
object is `{group}.{object}.{size}|` (a video frame:
`{group}.{object}.{size}.{type}|`), then the 0..255 counting pattern, cut
to size. `--verify-payload` on sub_bench and loopback_bench checks each
received object against that and fails the run on a mismatch, so objects
swapped, shifted, truncated or corrupted on the way show up. The check
costs the subscriber about 0.4 µs per 1–4 KiB object and 3.6 µs per
200 KB frame (Ryzen 7 PRO 7840U), so leave it off for ceiling runs, or
pass `--verify-payload N` to check every Nth object.

## A — loopback self-test

One process hosting both ends and its own relay. Nothing to set up and
nothing external to blame; this is the number that says the machine and
the build are healthy before anything else means much.

```
python -m aiomoqt.tools.adaptive_bench -t 60
```

No URL selects the loopback self-test. `-P 4 --step-mbps 20` for
parallel subgroup streams and a larger ramp step.

## Loopback ceiling — moq-loopback-bench

`loopback_bench` (console script `moq-loopback-bench`) runs a publisher
as a server and a subscriber dialing it, in one process, with no relay.
It measures what the Python stack and aiopquic deliver on this machine:
the build and host health check, and the number to compare across
builds.

```
python -m aiomoqt.tools.loopback_bench -Q --draft 18 -s 4096 -t 20
python -m aiomoqt.tools.loopback_bench -Q --draft 18 -s 16384 -P 4 -r 60 -t 20
python -m aiomoqt.tools.loopback_bench --draft 18 --fanout -s 4096 -t 20
python -m aiomoqt.tools.loopback_bench -Q --draft 18 --rtt-ms 50 -r 200 -t 10
```

- `-Q` raw QUIC, else H3/WebTransport. `--draft` applies to both ends
  (default: the default offer, which negotiates draft 22).
- `-s` object size, `-r` aggregate objects/s (0 = as fast as it goes),
  `-P` parallel subgroup streams, `-g` objects per group, `-t` seconds
  (0 or absent: no limit), `-i` report interval.
- `-D` sends ObjectDatagrams instead of streams (object at most ~1150 B);
  run it at the same `-s` and `-r` as a stream run to compare the two.
- `--fanout` publishes through `produce()` and the per-subscriber send
  lane, the path LOC media tracks take; `--per-peer-props` adds
  per-subscriber object properties.
- `--no-stats` counts objects and bytes only, for the delivery ceiling;
  `--verify-payload` checks each payload.
- `--rtt-ms`, `--link-mbps`, `--loss` emulate a link (see Host tuning).
- `--cc-algo`, `--cc-options`, `--fc-window`, `--max-queued-bytes` and
  `--max-inflight-bytes` set the transport as on the other tools.

It prints a results block (objects, throughput, latency percentiles,
jitter, loss) and exits 1 when no object arrived or a payload check
failed. The publisher and subscriber share one Python event loop,
so a loopback figure is a CPU figure: quote it with the `cpu:` line.

## B — fixed-rate pair at a video profile

No ramp: one publisher at a chosen resolution and one subscriber
measuring it. This is the controlled point measurement to compare across
builds.

```
python -m aiomoqt.tools.pub_bench "$RELAY_QUIC" -T v1080p --video 1080p --draft 18 -k -t 120
```

```
python -m aiomoqt.tools.sub_bench "$RELAY_QUIC" -T v1080p --draft 18 -t 120 -i 5
```

Nothing to set: both tools default to namespace `aiomoqt`, so they meet
there, and `-T v1080p` on both is what selects the track.


- `--video` takes I/P/B frame sizes from the resolution: one object per
  frame, one GOP per group opening on the I-frame, one subgroup stream.
  `-r` stays objects per second, so it is the frame rate (default 30), and
  `-g` stays objects per group, so it is the GOP length in frames (default
  one second of frames): `--video 1080p -r 60 -g 120` is 60 fps with 2 s
  GOPs. pub_bench, pub_server and adaptive_bench subs mode all take it.
- `--audio` and `--catalog` add those tracks beside `--video` on `pub_bench` and
  `adaptive_bench`. Catalog sends one object per group; audio sends
  `--audio-frames-per-group` (default 10, as pub_media), and `-D` sends it as
  ObjectDatagrams, one per group.
  In `adaptive_bench --mode subs` each viewer takes every track, with loss and worst
  latency across them counted in its checks.
- Otherwise `--video` refuses `-s`, `-P` and `-D`: the profile sets each frame's
  size, sends one stream, and its I-frames are far past the 1152-byte
  one-packet datagram ceiling. Flat alternative: `-s 4096 -r 120 -g 240`,
  which is 2 s groups at 120 objects per second. Stream turnover is rate
  divided by group size, so lower `-g` to exercise churn.
- `--no-stats` counts objects and bytes only, measuring the delivery
  ceiling without the measurement in it.

**Observed**, 1080p profile against the deployed moqx relay over raw
QUIC on 2026-09-15 — a shared CI box over the WAN, so the latency is
mostly path RTT rather than relay cost:

```
publisher   1,113 objects, 38 GOPs, 30/s, 5.0 Mbps   I/P/B 200KB/25KB/10KB
subscriber    899 objects, 30 groups, 5.05 Mbps
            latency p50 40.3  p95 49.3  p99 128.7 ms   jitter 4.15 ms
            lost 0 (0.00%)   out-of-order 0
```

The measured 5.05 Mbps against the table's computed 5.00 is the profile
arithmetic confirming itself end to end.

## C — bandwidth ramp (single host)

The publisher's rate is nudged up every interval until the subscriber's
samples say stop.

```
python -m aiomoqt.tools.adaptive_bench "$RELAY_QUIC" -k --draft 18 --start-mbps 10 --step-mbps 10 --max-mbps 500 --latency-threshold 100 -t 300 --report bw-ramp.csv
```

Against a relay the publisher and subscriber always run in separate
processes. `--mp` matters only for the loopback self-test (flow A), where
one Python process is GIL-bound and can be what you measure.

Latency is the subscriber's p90 over its last 5 s. The controller backs
off when it stays over `--latency-threshold` (default 100 ms) for two
intervals. A
shortfall, achieved below `--shortfall-ratio` (0.85) of
commanded, holds the ramp and backs off once it lasts three intervals.
Back-off multiplies by `--backoff-factor` (0.9; closer to 1.0 for gentler
steps). At `--max-mbps` the run holds, still backing off, until `-t`
seconds are up; `-t 0` or no `-t` runs until Ctrl-C. `--exit max` ends the
run on reaching max instead, and `-t` still applies. A run that receives
nothing exits nonzero.

**Set the threshold relative to the path RTT.** Absolute latency
includes the path, and the ramp takes full steps only while p90 is under
half the threshold; once it has backed off, it probes upward only then.
On a 49 ms path a 100 ms threshold freezes the ramp well below the
relay's ceiling. Use about 250 ms against a remote relay.

**Bandwidth mode cannot be split across hosts.** The controller actuates
the publisher while measuring at the subscriber, so separating them with
no channel between leaves an open loop. The tool refuses rather than
returning a number that looks fine.

## D — subscriber ramp, split across hosts

The fan-out question rather than the bitrate one. Splitting works here
because the publisher is fixed-rate and the whole control loop lives on
the subscriber side.

On the **relay host**, publisher only, no controller, publishing into the
local relay so ingest stays off the network:

```
python -m aiomoqt.tools.adaptive_bench moqt://127.0.0.1:4433 -k --draft 18 --mode subs --role pub -N perf -T subs-ramp --sub-mbps 10 -s 4096
```

On the **load host**:

```
python -m aiomoqt.tools.adaptive_bench "$RELAY_QUIC" -k --draft 18 --mode subs --role sub -N perf -T subs-ramp --sub-mbps 10 -s 4096 --start-subs 1 --step-subs 5 --max-subs 200 -R 0.5 --spread 0.05 --sub-filter next-group-start -t 300 --report subs-ramp.csv
```

It prints what it is waiting for:
`role=sub — expecting an external publisher on perf/subs-ramp at 10 Mbps`.

**Both sides need the same `-N`, `-T` and `--sub-mbps`**, and `-T`
defaults to a random suffix, so it has to be pinned explicitly. For a
video-shaped track, give both sides `--video RES` (and the same `-g`) in
place of `--sub-mbps` and `-s`; the profile sets the bitrate.

Ramp knobs:

| Flag | Meaning |
|---|---|
| `--step-subs` | subscribers per group, and the batch size: one worker process hosts a group. `auto`: chosen before the ramp from a probe worker (Load-host density) |
| `-R` / `--ramp-rate` | new subscribers per second, added one `--step-subs` group at a time. Default: one group per `--interval` |
| `--spread` | share of each group's slot, 0 to 1, its joins spread over. 1 (default) spaces joins evenly; 0 opens the group at once |
| `--sub-filter` | `next-group-start` skips the current-group replay some relays do on `latest-object`, the default |

A subscriber counts toward the high-water mark only while it receives at
least half of `--sub-mbps`, judged over the last few seconds and 3 s
after its latest subscribe. Fewer such subscribers than the mature
target, or a total below `--shortfall-ratio` of their combined rate, is a
shortfall; a lossy or starved subscriber is not counted as capacity. The
latency threshold works as in flow C, so set it from the path RTT here
too.

The ramp holds at `--max-subs`, still backing off, until `-t` seconds are
up; `-t 0` or no `-t` runs until Ctrl-C. `--exit max` ends the run on
reaching max instead, and `-t` still applies. For a fixed audience with no
ramp use `load_sim --subs N` (flow E).

`--hold SECONDS` measures an equilibrium instead of a ramp. Each step is
held SECONDS and passes only if every tick stays under the threshold with no
shortfall, no lossy, late or refused subscriber and no lost object, and, once
p90 is over half the threshold, it has stopped rising. Steps add 10% while
p90 is under a tenth of the threshold, 5% under a quarter, then one group.
The first failure sheds back to
the last passing level, stopping the subscriber workers furthest behind (those
still starting up first); the rest stay on and must run clean for 10 s within
15 s, plus 1.5 intervals for the overshoot's loss flags to clear, then hold
for `--confirm` (30 s). A level that does not recover gets one reset: every
subscriber dropped, `--trial-gap` (5 s), then a rejoin, for a relay that does
not shed late work. A confirmed level is held, still checked, until `-t`, so
subscriber hosts running side by side end together; a fault there, a failed
confirmation or no recovery after the reset sheds one group lower and confirms
again. `--exit sustained` ends the run at the
confirmation instead. The summary's `Sustained` line is the level held to
the end and for how long, or `not demonstrated`.

`--join-burst B0` measures the largest burst of joins a relay serves while
an audience stays healthy. The first `--watchers` share (0.25) of each
group's subscribers are watchers, never cycled; the rest are joiners. It
holds `--max-subs` (`--start-subs` is ignored) for `--base-s` (30 s) under
the `--hold` checks on everyone. A trial of B then has B joiners close their
session and redial at once, spread across the workers. It passes when 99% of
them get a first object within `--join-bound` (1000 ms) of the burst and the
watchers stay clean until every join is done or timed out. Between trials the
watchers must run clean for `--trial-gap` (5 s), within 30 s or the search
ends. B grows by half from B0 (by a fifth once first-object p99 passes half
the bound), up to `--join-max` and the eligible joiners; the first failure
starts a bisection, and the result must then pass 3 times in a row, stepping
down 10% on a failure, 3 times at most. A failing first trial halves B down
to 1. Keep `--interval` and `-j` near 1 s so trials are watched closely. The
summary prints a `Join trial` line per trial and `Join burst: N subscribers
at once (confirmed 3x)`, marked `(at --join-max)` or `(pool-limited)` when a
cap stopped the search without a failure, or `not demonstrated`.

`--join-burst 25,50,100,200`, a list of sizes, measures one burst of each in
that order instead of searching. `--max-subs` viewers watch throughout. The
joiners run in processes of their own, off the relay until their burst: they
dial at once three quarters into a group, watch for 11 s and leave. Each burst
prints, and `--report PATH` writes to `PATH.bursts.json`:

- the watchers' worst and p99 delay over every track, by send time, in the
  30 s before, the 5 s after and the 5 s after that, and the objects one
  watcher got and another did not;
- the joiners' time to their first whole key frame (the first object of a
  `-T` group), how many never got one, failed joins by cause, and objects lost;
- how late the watchers' own event loops ran. When that rises with the burst,
  the load host is the limit, not the relay.

Run the publisher on the load host, or on one with its clock in step. For the
relay's side of it, sample `loop_lag_ms` and `send_late_ms` from the relay's
`--status-dir`.

`--join-cached`, with one size or a list, has the joiners also ask for the
current group's cached media, as `session.join()` does: a joining FETCH on
drafts 16 and 18, a fill from draft 20.

`--join-rate R0` measures the most new sessions per second a relay sustains
over a held audience. After `--max-subs` has held for `--base-s`, joiners
leave and redial as new sessions at R per second for `--join-rate-s` (30)
seconds, each also asking for the current group's cached media. A rate
passes when 99% of its joins get a first object within `--join-bound` of
their redial and the `--watchers` stay clean. R grows from R0 to `--join-max`
or what the joiner pool allows, bisects after the first failure and must
pass 3 times.

`--viewer-session-analytics sub` has each viewer also subscribe to the
relay's `.session/analytics` about its session (aiomoqt-relay
`--session-analytics`); `pub` has each publish its own, served to a relay
running `--collect-session-analytics` and never PUBLISHed by the viewer,
every `--viewer-session-analytics-interval` (default 2 s); `both` does both,
and a viewer then reads the relay's report request: it PUBLISHes its reports
when asked, and at the longer interval when the relay asks for one. Rows and the `--report` CSV give the reports received
and served per second, apart.

**Latency comes from the object's LOC timestamp** (property 0x10,
wall-clock µs): pub_bench and pub_media both stamp it, so an audience run
against a live broadcast reports real delivery latency. pub_media
`--loc-codecstring` adds a TIMESCALE, which makes the timestamp media
time — latency then reads 0.

**Absolute latency is not trustworthy across hosts.** It is the
receiver's clock minus the sender's timestamp, so a split run carries the
hosts' clock offset. Whenever the role is not `both`, adaptive_bench
measures p90 over a running baseline — the lowest p90 seen, its 1st
percentile once it has 100 samples — which cancels a constant offset.
The threshold is then the queueing delay allowed over that baseline, and
the banner says so. A clock that drifts during the run still leaks in.

### Viewers with a latency budget

`--delivery-timeout MS` (adaptive_bench subs mode, sub_bench with `-T`,
load_sim, loopback_bench, the sub and join examples) puts OBJECT_ and
SUBGROUP_DELIVERY_TIMEOUT in each viewer's SUBSCRIBE, as a player stating
its budget does: an overloaded relay sheds what is late instead of
carrying the viewer to its `--max-queue-age`. What it
drops is reported apart from loss: a `shed` column per row, and a `Shed:`
summary line (objects, whole groups skipped, streams reset with
DELIVERY_TIMEOUT). adaptive_bench still counts a viewer with objects shed
in the keep window as not delivering, as one with loss. Objects count once
their group settles (two newer groups in), so for short runs keep groups
short (`-g`, `--video`). moq-fabric-bench's subscriber puts it in its
moq-fabric SUBSCRIBE_INFO, 5000 by default as before; 0 asks for none.

On the publishing tools (pub_bench, pub_server, pub_media, the pub example)
the same flag is the publisher's delivery timeout: OBJECT_ and
SUBGROUP_DELIVERY_TIMEOUT Track Properties on each track, which every
subscriber receives and a relay applies, the smaller of it and the
subscriber's own. pub_bench and pub_server without `--fanout` send the
properties but do not drop by them themselves: their per-subscriber
generator has no send lane, which `produce()` tracks (`--fanout`) and
relays have.

A viewer whose subscription the relay ends (PUBLISH_DONE, such as
TOO_FAR_BEHIND) or refuses with EXCESSIVE_LOAD keeps its session and waits
idle. The controller re-adds idle viewers with a new SUBSCRIBE on their
sessions, as part of the level it holds: at most one group (`--step-subs`)
a tick, spaced by the stagger, so never faster than the run's groups first
joined, and none before a refusal's Retry Interval. The ramp re-adds
instead of growing on a tick it would neither watch, back off nor drain;
`--hold` and the join searches re-add every tick. A row with any of it
ends `[M live, K idle; +E ended, +R refused, +A re-added]` (since the last
row), and the summary's `Viewers:` line gives the totals. Only a lost
session redials: after 1 s, doubling to 4 s, times 0.5 to 1.5, starting
over once a subscription has held 30 s.

## E — scenario load and churn

`load_sim` is the shaped counterpart to the ramp: namespaces by tracks,
cohorts that join late and leave early, and an audience that can ride on
a real broadcast instead of a synthetic one.

Standalone, where the scenario supplies both ends:

```
python -m aiomoqt.tools.load_sim "$RELAY_WT" -f rich-matrix --draft 18 -k --report loadsim.csv
```

Packaged scenarios are `default`, `rich-matrix` (namespaces by tracks),
`churn-storm` (join and leave pressure), `datagram-mix` (mixed delivery
modes), `viewers` and `av-viewers`. `--seed` makes the churn reproducible.
`--subs-per-proc` caps subscriber slots per host process, default 100.
The one-track case needs no scenario file at all:
`--subs 50 -N load-$(date +%H%M%S) -r 30 -s 4096 -t 120`.

`av-viewers` is the 180-viewer hold with each viewer on catalog, video
and audio over one session, against pub_bench's standard video track:

```
python -m aiomoqt.tools.pub_bench "$RELAY_WT" --video 720p -r 30 -g 60 --audio --catalog -k --draft 18 -t 480
python -m aiomoqt.tools.load_sim "$RELAY_WT" -f av-viewers --role sub --draft 18 -k -i 5
```

`viewers` is an audience and nothing else: `--role sub` drops the
scenario's own publishers, so **it needs a broadcast already running or
every subscribe fails**. Two shells.

Shell 1 — the broadcast. It mints its own namespace and prints it as
`namespace: aiomoqt/demo-<rand4>`:

```
python -m aiomoqt.tools.pub_media "$RELAY_WT" --draft 18 -k --pub-both --mp4 "$ASSETS/bbb-1080p-2500k.mp4" --loop --keepalive 10 --catalog-interval 1 --target-latency 200 -t 600
```

Shell 2 — the audience. Paste the namespace Shell 1 printed:

```
python -m aiomoqt.tools.load_sim "$RELAY_WT" -f viewers --role sub -N aiomoqt/demo-XXXX --draft 18 -k -i 5
```

Observed on 2026-09-15 against the deployed moqx relay (the load
host's hardware was not recorded): subscribers climb to 42–43 of the 43 target,
`rx` settles at 21–44 Mbps and the failure counter stays at `x0`. If
subs stays at 0 and `x` climbs, nothing is publishing that namespace —
the tool now prints the reason on the first failure.

`viewers` is 43 subscribers across video, audio and catalog: a steady
low-churn cohort that keeps the audience above zero, and a second cohort
joining at 10 s that churns at 8 %. Real browser tabs can watch the same
namespace at the same time.

## Where the numbers come from

| Surface | What it shows |
|---|---|
| relay stats | Whatever the relay under test exposes. For moqx that is a Grafana overview: sessions, ingress and egress bandwidth, fan-out ratio, subscribers, drops, loss, latency, and QUIC connections, streams, goodput and RTT. The relay's own account of the run. |
| `--report PATH` | Per-sample CSV from adaptive_bench (in subs mode, `worst_p90_ms` is the worst sub in the last reports and `tick_p90_ms` the worst across the tick, which the controller acts on), per-interval per-track CSV from load_sim. The artifact to keep and diff across builds. |
| `AIOPQUIC_QLOG_DIR=<dir>` | Standard qlog traces of the QUIC layer: congestion control, RTT, loss. Free to the run. |
| `--keylogfile PATH` | TLS secrets for Wireshark. Under `--mp` each worker writes `PATH.pub.<pid>` and `PATH.sub.<pid>`, combined when decrypting. |

Record the tuning state, the congestion control algorithm and the
emulated RTT alongside every result. Without those three a number cannot
be compared with another number. The hardware is recorded for you: the
bench tools (pub_bench, sub_bench, loopback_bench, adaptive_bench,
load_sim, pub_server, sub_media `--analyze`) print the CPU model, CPU
count and clock in their banner (`cpu:`) and results (`Host:`), and
`--report` CSVs carry them as `cpu_model`, `cpu_count` and `cpu_mhz`
columns.
