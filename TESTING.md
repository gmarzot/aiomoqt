# Pre-Release Test Plan

This document is the checklist run before tagging a release. CI runs
the unit + integration tiers automatically on every PR to main; the
interop and bench tiers are owner-dispatched or run locally.

---

## Pre-Release Checklist

Before tagging a new release, run these high-level commands in order taking arguments to cover all test suites in each tier. The automated `integration` tier runs the tools over localhost loopback. Using an actual relay instance provides a higher fidelity test target for performance measurements and conformance tests.

Prerequisite: **MOQ relay instance w/ certs** (local or remote, either works). Export its URL once:

```bash
export RELAY=moqt://your-relay.example:4433

# 1. Unit + integration (CI will also run this on the PR)
python tests/release_regression_test.py --test-tier unit --test-tier integration

# 2. Interop across the active relay catalog
python tests/release_regression_test.py --test-tier interop --interop-parallel 4

# 3. Adaptive throughput bench (measurement only; not a pass/fail gate)
python tests/release_regression_test.py --test-tier bench

# 4. Docker image smoke — build, list cases, run live
docker build --build-arg VERSION=0.0.0 -t aiomoqt-test .
docker run --rm aiomoqt-test -l
docker run --rm --network host -e RELAY_URL=$RELAY aiomoqt-test --draft 16

# 5. Throughput pub/sub (d16 QUIC/WebTransport)
#    Shell A (publisher):
python -m aiomoqt.tools.pub_bench $RELAY -s 500000 -t 60 -r 30 -g 30 -k --draft 16
#    Shell B (subscriber):
python -m aiomoqt.tools.sub_bench $RELAY -k --draft 16

# 6. Multi-subscriber fanout (pub + N subs in one process)
python -m aiomoqt.tools.load_sim $RELAY --subs 30 -s 1024 -r 60 -t 60 -k --draft 16
```

Pass criteria:

- **(1)** all green. Blocking.
- **(2)** active relays green; known `unverified` / `unreachable` OK.
- **(3)** reports a ceiling without crashing. Not a gate.
- **(4)** build clean; `-l` lists the cases; live run exits 0.
- **(5)** > 100 Mbps sustained, zero loss, p50 < ~5 ms.
- **(6)** N/N subscribers ok, zero resets.

---

## Test Tiers

| Tier | Network | CI-gated | Purpose |
|------|---------|----------|---------|
| `unit` | none | yes (PR) | the entire pytest tree |
| `integration` | localhost | yes (PR) | tools, multi-process paths, draft × transport matrix |
| `interop` | public | manual / weekly | live relays in `tests/relays.json` |
| `bench` | localhost or relay | manual | adaptive throughput ceiling measurement |

`tests/perf/` is separate: it compares two builds on an idle host and gates
releases. See "Performance gate" in `docs/dev/ci-and-release.md`.

Tier ≠ suite: a tier is just a named group of suites. The runner
accepts either `--test-tier <tier>` (runs every suite in the tier)
or `--test-suite <suite>` (runs a single suite, ignoring tier).

---

## Test Suites

### `unit` tier
- **`pytest`** — the whole `aiomoqt/tests` tree in one run. Naming files individually left new test modules silently unrun, so this suite is deliberately a directory, not a list. `test_loopback_fetch.py` is excluded here and runs as its own suite so a platform can skip it.

### `integration` tier
Covers what pytest cannot reach: the tools, the multi-process paths, and the draft × transport matrix.
- **`loopback-pub-sub`** — `loopback_bench` at fixed rate; asserts throughput > 0 and zero loss. Variants: `-tiny`, `-streams`, `-paced`.
- **`loopback-bench-d{16,18,20,22}-{wt,quic}`** — session-setup / framing smoke for every draft × transport.
- **`loopback-adaptive-mp-d{16,18,20,22}`** — adaptive BW over the multi-process loopback path.
- **`loopback-adaptive-relay-quic-d22`** — adaptive BW in relay mode through a local aiomoqt-relay over raw QUIC.
- **`loopback-fetch`** — standalone `FETCH` variants: joining-relative, explicit range, invalid-range rejection, unknown request-id rejection.

### `interop` tier (per active relay × transport × draft)
- **`relay-ctrl-msg`** — 6 control-plane conformance cases (setup, announce, publish-namespace-done, subscribe-error, announce-subscribe, subscribe-before-announce). Error codes are validated to spec-defined values — `INTERNAL_ERROR (0x0)` does not pass a conformance gate.
- **`relay-pub-sub`** — 3-subscriber multi-sub bench against the relay; asserts N/N subscribers receive the published objects.
- **`relay-join`** — `SUBSCRIBE + JOINING_FETCH` probe (most relays do not implement this yet; disabled by default in the catalog).
- **`relay-fetch`** — standalone `FETCH` probe (same).
- **`relay-discovery`** — a subscriber knowing only the namespace learns the trackname. d16 answers `SUBSCRIBE_NAMESPACE` with a `PUBLISH` per track; d18 reports namespaces first (`NAMESPACE`) and answers a second request, `SUBSCRIBE_TRACKS`. The publisher announces with both `PUBLISH_NAMESPACE` and `PUBLISH`, since a relay learns a namespace exists from the former.
- **`relay-data`** — moq-interop-runner `data-subgroup-basic`: 3 groups × 5 objects through the relay on one subgroup stream per group; every object is checked for presence, subgroup, priority and payload bytes, and the downstream `PUBLISH_DONE` for `TRACK_ENDED` and its Stream Count.

### `bench` tier (manual dispatch only; not PR-gated)
- **`loopback-adaptive-bench`** — ramps rate in steps, stops on loss / p99 latency growth / throughput shortfall, reports the last stable rate.

---

## Automated runner

`tests/release_regression_test.py` drives every tier. All commands are
one-liners and chainable:

```bash
# CI path — runs on every PR to main
python tests/release_regression_test.py --test-tier unit --test-tier integration

# Single tier
python tests/release_regression_test.py --test-tier unit
python tests/release_regression_test.py --test-tier interop

# Individual suite (bypasses tier grouping)
python tests/release_regression_test.py --test-suite pytest
python tests/release_regression_test.py --test-suite loopback-pub-sub --test-suite relay-ctrl-msg

# Interop in parallel across relays
python tests/release_regression_test.py --test-tier interop --interop-parallel 4

# Interop scoped to one relay (works on disabled entries too)
python tests/release_regression_test.py --test-tier interop --only moqx-main

# Custom catalog
python tests/release_regression_test.py --catalog /path/to/my-relays.json

# Adaptive bench
python tests/release_regression_test.py --test-tier bench
```

Exit 0 iff every non-skipped test passed. `[skip]` entries (per-relay
`disabled_suites` and fully `disabled` relays) do not contribute to
pass/fail counts. Per-test logs land in a temp directory printed at
the start and end of the run.

When `$GITHUB_STEP_SUMMARY` is set (GitHub Actions), the runner also
emits a markdown summary table to the run-summary page.

---

## Relay catalog (adding and probing)

Entries live in `tests/relays.json`. Full schema:

```json
{
  "name": "short-id",
  "urls": {
    "raw-quic": "moqt://host:port",
    "h3-wt":    "https://host:port/endpoint"
  },
  "drafts": [16, 18],
  "pub_mode": "publish",
  "insecure": false,
  "disabled": false,
  "disabled_suites": ["relay-join", "relay-fetch"],
  "notes": "freeform"
}
```

| Field | Required | Meaning |
|-------|----------|---------|
| `name` | yes | id used in output and `--only` |
| `urls` | yes | map of `raw-quic` and/or `h3-wt` to full URL |
| `drafts` | yes | supported MoQT draft numbers |
| `pub_mode` | no (default `publish`) | `publish` sends only PUBLISH; `publish-ns` sends only PUBLISH_NAMESPACE; `publish-both` sends both |
| `insecure` | no (default `false`) | if `true`, pass `--tls-disable-verify` / `-k` to subprocess tools |
| `disabled` | no (default `false`) | if `true`, skip this relay entirely unless `--only` names it |
| `disabled_suites` | no | list of suite names to skip for this relay (e.g. `["relay-join", "relay-fetch"]`) |
| `gating` | no (default none) | drafts whose failures fail the job; a FAIL on any other draft is reported as XFAIL |
| `xfail_suites` | no | suites that run and report but never gate: a documented peer non-conformance the case correctly fails on |
| `compat` | no | wire tolerances passed to the tools as `--compat` (e.g. `libquicr`, `lenient-extensions`) |
| `notes` | no | freeform comment (not printed on skip lines) |

Adding a new relay — minimal recipe:

```bash
# 1. Add a stub entry
# 2. Probe it manually
python tests/release_regression_test.py --test-tier interop --only <your-name>
# 3. Based on results, tune disabled_suites or set disabled: true
```

---

## Manual runs (what the automated runner doesn't cover)

The runner covers `unit`, `integration`, `interop`, and `bench` tiers
in one invocation. The sections below are for ad-hoc investigation
against a local relay — useful during protocol work, not needed for a
release gate.

Bench tools (`pub_bench`, `sub_bench`, `loopback_bench`, `load_sim`)
auto-generate unique tracknames from test parameters to avoid
stale-cache collisions on relays that key by (namespace, trackname).

### Local relay pub/sub — d16 raw QUIC, 500 KB objects

Shell 1 (publisher):
```bash
python -m aiomoqt.tools.pub_bench moqt://your-relay.example:4433 -s 500000 -t 120 -r 30 -g 30 -k --draft 16
```

Shell 2 (subscriber):
```bash
python -m aiomoqt.tools.sub_bench moqt://your-relay.example:4433 -k --draft 16
```

Expected: ~116 Mbps, ~30 obj/s, zero loss, auto-discovered trackname.

### Local relay pub/sub — d16 raw QUIC, 1 KB × 4 streams

Shell 1:
```bash
python -m aiomoqt.tools.pub_bench moqt://your-relay.example:4433 -s 1024 -t 120 -r 120 -g 60 -P 4 -k --draft 16
```

Shell 2:
```bash
python -m aiomoqt.tools.sub_bench moqt://your-relay.example:4433 -k --draft 16
```

Expected: ~480 obj/s, ~4 Mbps, p50 latency ~1 ms.

### Local relay — d16 raw QUIC, max rate (congestion control)

Shell 1:
```bash
python -m aiomoqt.tools.pub_bench moqt://your-relay.example:4433 -s 4096 -t 120 -g 1000 -P 4 -k --draft 16
```

Shell 2:
```bash
python -m aiomoqt.tools.sub_bench moqt://your-relay.example:4433 -k --draft 16
```

Expected: sustained high throughput. Watch p99 latency and loss to
see where your local loop saturates.

---

## moq-interop-runner integration

aiomoqt ships a TAP v14-emitting client at
`aiomoqt.tools.moq_interop_client` (the same module used internally
by `relay-ctrl-msg`). The Dockerfile at the repo root builds an image
consumable by [englishm/moq-interop-runner](https://github.com/englishm/moq-interop-runner).
The published image is `ghcr.io/gmarzot/aiomoqt:<version>`, plus
`:latest` (the highest stable release) and `:interop` (the highest
release, pre-releases included; the runner's aiomoqt entries track it). No local action is required to keep this path green — the release
workflow pushes a fresh image on every tag.

## Contribution conformance (publisher)

`tests/contrib/sweep.py` scores aiomoqt's publisher under
[moq-contribution-interop-runner](https://github.com/mondain/moq-contribution-interop-runner).
The runner drives `pub_bench` through `tests/contrib/aiomoqt-adapter.sh` in every native-QUIC
scenario of one draft (`--draft 18`, the default, or `22`); the script compares the scored
requirements with that draft's entry in `tests/contrib/baseline.json`. CI runs both drafts in
`contrib-conformance.yml` on pushes to the dev branch, on PRs labelled `ci:run-conformance` and on
dispatch, report-only for now.

Build the runner at the commit in `.github/contrib-runner-pin`, then:

```bash
python tests/contrib/sweep.py --runner ../moq-contribution-interop-runner/build/moq-interop-runner --out /tmp/contrib
```

`--gate` exits 1 when a baseline row no longer passes. A fix that adds passes refreshes the
baseline with `--write-baseline` in the same commit. The adapter needs `jq`; a sweep takes
about 13 minutes.

---

## Known Issues

- Occasional corrupt timestamp extension at very high object rates
  (reassembly buffer misalignment under stress). Filtered out in
  `BenchStats`; logged as a warning.
- moqx caches by `(namespace, trackname)`; reusing a trackname after a
  publisher size/rate change yields a payload mismatch on subsequent
  subscribers. Bench tools auto-generate unique tracknames per run to
  avoid this — if you hand-roll commands against moqx, use a fresh
  `--trackname` per run.
