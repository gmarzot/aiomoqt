# AGENTS.md

Contributor guide for the `aiomoqt` repository. `aiomoqt` is an asyncio implementation of IETF
MoQT (Media over QUIC Transport), layered on `aiopquic` (picoquic binding). Pure Python; the
transport is a binary wheel dependency.

`aiomoqt/AGENTS.md` is a separate, shorter guide that ships in the wheel, for agents using the
installed package. Keep its API boundary and traps consistent with this file.

## Layout

| Path | What |
|---|---|
| `aiomoqt/protocol.py` | session state machine, control + data plane (~300 KB) |
| `aiomoqt/client.py`, `server.py` | `MOQTClient`; `MOQTServer.serve()` / `serve_dual()` |
| `aiomoqt/track.py` | `Track`, `PublishedTrack`, `SubscribedTrack`, `VideoTrack` |
| `aiomoqt/delivery.py` | `StreamMapping`, `ObjectHistory`, `SubgroupDelivery`, `SendLane`, `FanoutDelivery` |
| `aiomoqt/fanout.py` | `FanoutPublisher`: one MSF broadcast on several relays |
| `aiomoqt/moq_fabric/` | moq-fabric mesh (moqx, LAPS) as a leaf node: wire codec, track hashes, `FabricNode`, d18 inner framing (`inner.py`), SNS per session (`ib.py`); `moq-fabric-probe` (`tools/moq_fabric_probe.py`) observes and originates; `moq-fabric-bench` (`tools/moq_fabric_bench.py`) sends and measures a track through the fabric |
| `aiomoqt/messages/` | sans-I/O encode/decode; `messages/d18/`, `messages/d20/` for draft-specific shapes (d22 shares d20's) |
| `aiomoqt/agent/` | declarative, JSON-round-tripping specs and `AgentSession` / `Reader` / `Writer`; `agent/mcp/`: MCP over MoQT (experimental), `agent/a2a/`: A2A over MoQT (alpha), both below |
| `aiomoqt/session_metrics.py` | each end's view of a direct session on `(".session",)/metrics`, once a second (experimental, provisional name) |
| `aiomoqt/cat.py` | CAT credentials in the format moqx verifies: mint, verify, grants |
| `aiomoqt/types.py`, `context.py` | draft numbers, error codes, `DraftProfile`, `profile_for()` |
| `aiomoqt/media/` | MSF catalog (msf-02, reads msf-01), `broadcast.py` composer, LOC, CMAF, LOCMAF (0.4, reads 0.3) packaging, MPEG-TS packets as MSFTS (`msfts.py`, PCR playout and TS analysis in `tsplayout.py`, a TS file paced to its PCR in `tspacer.py`); ingest (PyAV, DASH, MPEG-TS, TS over UDP, TS over SRT via cymedia in `srt.py`) and synthetic sources; `abr.py` ABR ladder on cymedia |
| `aiomoqt/tools/` | CLI tools: pub/sub/loopback/adaptive benches, `pub_server`, `load_sim`, `pub_media` / `sub_media`, `abr_ingest`, `relay_probe`, `moq_interop_client`, `moq_interop_relay` (aiomoqt-relay), `moqtest_origin`, `relay_status`; `scenarios/` for `load_sim` |
| `aiomoqt/utils/` | CLI grid (`cli.py`), stats, URL parsing, logging, bench workers; `object_merge.py` (`ObjectMerge`: first copy of each object of a track several feeds carry, for the relay) |
| `aiomoqt/examples/` | minimal pub, sub, join, server and agent examples; ship in the wheel |
| `aiomoqt/versions.py` | `aiomoqt-versions`: aiomoqt, aiopquic, picoquic and picotls build info |
| `aiomoqt/tests/` | the pytest tree, **inside** the package dir, left out of the wheel |
| `tests/` | `release_regression_test.py` (tier runner) + `relays.json`; `contrib/` = contribution-runner sweep; `moqdev-smoke/` = moq-dev's relay smoke in Docker. No pytest files |
| `deploy/aiomoqt-relay/` | compose, nginx and runbook for the public aiomoqt-relay |
| `docs/` | bench and demo runbooks; CAT auth flows (`cat-auth.md`); `.session` metrics (`session-metrics.md`) |

## Setup

Python >= 3.12 (CI: 3.12 / 3.13 / 3.14 on linux and macos).

    uv pip install -e ".[test,media]"      # ".[dev]" adds ruff + ty

`media` (PyAV) is optional; without it the media tests skip. `test` brings `jsonschema` for the
agent-spec tests.
Install editable: the loopback suites and bench scripts resolve `certs/` relative to the working
tree. `pytest` writes `certs/` on first run; for the bench tools see README "Development".
Version comes from `setuptools_scm` (git tags): a shallow clone without tags builds as
`0.0.0+unknown`, which is why CI uses `fetch-depth: 0`.

## Tests

`tests/release_regression_test.py` is what CI runs. Tiers group suites; `--test-suite` runs
one suite directly, `--skip-suite` drops one from a selected tier.

    python tests/release_regression_test.py --test-tier unit --test-tier integration
    python tests/release_regression_test.py --test-suite loopback-fetch

`unit` = the whole pytest tree, one run. `integration` = tools, multi-process paths and the
draft × transport matrix over localhost. `interop` = live relays from `tests/relays.json`.
`bench` = measurement only. `media-locmaf` is a manual suite (named with `--test-suite` only)
against Eyevinn's public moqlivemock. `moqdev-smoke`, also manual, runs moq-dev's relay smoke
(rust, js-web and js-bun clients) in Docker against `--moqdev-relays` (default
`aiomoqt-relay`); run it on moq-test. A run with no `--test-tier` or `--test-suite` selects
every tier, **including interop**. Exit is 1 iff some suite FAILed; SKIP and XFAIL (a failure on
a non-gating relay or draft) do not gate.

Network rule: the interop tier, a bare runner run, `relay_probe`, `moq_interop_client`,
`media-locmaf` and `moqdev-smoke` reach public infrastructure. Run them from CI or a remote
host, not a laptop.

Plain pytest works too (`pytest.ini`: `testpaths = aiomoqt/tests`, `asyncio_mode=auto`):

    python -m pytest -q aiomoqt/tests

Always `python -m pytest`, never the `pytest` binary: `-m` puts cwd on `sys.path` so an
installed copy in site-packages cannot shadow the source tree and silently skip tests.

Zero objects delivered is a failure, never a pass; an assertion that cannot find its results
line fails loudly rather than vacuously. Anything with per-track or per-request state gets a
test with at least two tracks on one session, over raw QUIC and WebTransport
(`test_multi_track_publish.py`, and through the relay in `test_relay_forwarding.py`).

## CI

- `ci.yml` (pull requests, push to main): `pin-guard`; `lint` (ruff); `types` (ty, report only);
  `core` = unit + integration on the full
  matrix, macOS adding `--skip-suite loopback-fetch` (the native QUIC close stalls ~10 s on an
  un-drained fetch stream); `multi-proc` = `pub_server` against `sub_bench`; `peer-interop` =
  cloudflare `moq-rs` plus the `ghcr.io/openmoq/moqx` image; `microbenchmark`
  (continue-on-error).
- `moq-conformance.yml` (push to `gmarzot-*` dev branches, dispatch): moxygen's moq-test client
  against our relay, pinned in `.github/moxygen-pin`. It never runs on main.
- `contrib-conformance.yml` (push to one dev branch, `ci:run-conformance` label, dispatch): our
  publisher under mondain's contribution runner (`.github/contrib-runner-pin`) against
  `tests/contrib/baseline.json`; report-only. Its push branch is hardcoded: bump it every dev
  cycle.
- `interop-regression.yml` (weekly, `ci:run-interop` label, dispatch): the interop tier.
- `release.yml` (dispatch): see below.

`.github/aiopquic-pin` (`owner/repo@ref`) builds aiopquic from source so a PR can pair with an
unreleased aiopquic change. `pin-guard` hard-fails it on main or a release-labeled PR.

## Release flow

1. Work lands on the dev branch `gmarzot-X.Y.Z`, which has an open tracking PR to main.
2. Release candidates: dispatch `release.yml` on the dev branch with `N.N.NrcN` (or `a`/`b`).
3. Final release: squash-merge the tracking PR to main, then dispatch `release.yml` on main with
   `N.N.N`.
   `verify` requires a green `ci.yml` run and a green `moq-conformance.yml` run on a commit with
   the identical tree; it does not re-run them. The wheel is built once and smoke-tested, then
   tagged and published. `dry_run` stops after the smoke test.
4. Merge main back into the dev branches. Start the next dev branch from the release tag and open
   its tracking PR.

Versions: setuptools_scm describes from the last final tag (rc, a and b tags are ignored) with
`release-branch-semver`, so a dev build reports the next minor, e.g. `0.14.0.devN` after 0.13.3;
N is not meaningful. Release tags sit on squash commits that are not ancestors of the dev
branch: check releases with `git diff <commit> <tag>`, not ancestry.

## Lint and types

`[tool.ruff]` in `pyproject.toml`: `line-length = 100`, `select = ["E","F","W"]`,
`ignore = ["E501"]`, with per-file ignores for the star-import modules. CI's `lint` job runs a
pinned ruff and must pass. `types` runs a pinned `ty` and reports a count above
`.github/ty-baseline` without failing the run; lower the baseline as diagnostics are fixed.
Do not run `ruff format` across existing files: it reflows code the change never touched.

The package ships `py.typed`, so downstream `mypy --strict` follows these annotations. Keep
externally-callable defs annotated. Checking types from the repo root reports hundreds of
errors in our own internals; check against an installed wheel in a clean venv instead.
`aiopquic` ships no `py.typed`, so QUIC-facing signatures degrade to `Any` downstream.

## Conventions

**CLI grid.** `aiomoqt/utils/cli.py` defines the shared flag grid; its module docstring lists
it. `test_cli_grid.py` checks every tool in `TOOLS` and every example: a grid short flag means
only its grid meaning, and any short flag means one thing across all of them. There are no
exceptions; `moq_interop_client`'s `-r/-t/-l/-v` are the interop runner's interface, listed in
`EXTERNAL_CONTRACT` and tested against it. The `add_*` groups take no toggles: arguments set
defaults, never which flags exist (also tested). A dialed URL's
scheme selects the transport (`moqt://` raw QUIC, `https://` or bare `host:port`
WebTransport); listeners use `-Q`/`-W`, and both together serve one port via ALPN dispatch.
`-t` defaults to 0, no limit, on every tool and example (also tested); a tool may add an exit condition with `--exit COND`.
`-h`, `-?` and `--help` print help on every tool and example (`cli.add_help`; the test requires
all three). Write `-h` in docs: `-?` is a shell glob.
Entry points run their coroutine with `cli.run`, not `asyncio.run`: Ctrl-C cancels the main
task from the event loop, between callbacks (`test_cli_run.py`). Tools that install their own
SIGINT handler are listed there.

**Fan-out layering.** Peer mechanics live in `PublishedTrack` and `aiomoqt/delivery.py`.
Packagers under `aiomoqt/media/` only package and number objects; `broadcast.py` is the single
exempt composer. `test_packaging_does_not_know_about_peers` greps the media tree for
`FanoutDelivery`, `add_session`, `_subs` and friends and fails if one appears.

**Per-track routing.** `register_handler` holds one handler per message type for the whole
session, so a track that registers one takes it from every other track. Messages addressed to a
track or a request (SUBSCRIBE, PUBLISH_OK, updates) route through the session's track and
request tables (`PublishedTrack.attach()`, `_bind_request()`), which take precedence over app
handlers. `test_published_tracks_take_no_session_handler_slot` enforces this for `track.py`.

**Drafts.** 16, 18, 20 and 22 are all live; odd-numbered drafts are not supported.
Draft numbers are plain ints everywhere (`MOQTDraft`, the `draft=` kwarg, `supported_drafts`); the
IETF code `0xff0000NN` and the ALPN (`moqt-NN`) exist only at the
wire boundary. Default offer is newest-first `MOQT_DEFAULT_DRAFTS = (22, 20, 18, 16)`.
Route behavior differences through `profile_for(draft)` / `DraftProfile` in `context.py`
rather than scattering version checks. New wire shapes need a case in
`test_wire_conformance.py`, including malformed ones: aiopquic's Cython codecs and our Python
codecs can agree on valid bytes while diverging on invalid ones.

**Logging.** INFO tells a session's story, one line per event: setup (`setup complete:
draft-N`) and close; each control message where it crosses the wire (`MOQT send:` out,
`control message parsed:` in); and request or track outcomes no message carries (cancellations,
refusals, forward-state changes, `Track:` and `relay:` summaries). DEBUG is a second view of a
message already logged, transport plumbing, per-stream lifecycle (open, close, reset) and request
or track bookkeeping; its volume does not grow with the object count. TRACE (`TRACE = 5` in
`aiomoqt.utils.logger`, registered by name only) is per object, per chunk, per datagram and wire
hex: emit it as `log.log(TRACE, …)`, behind `log.isEnabledFor(TRACE)` on hot paths. WARNING is a
tolerated peer deviation, a bound hit, or a session we close for the peer's error; ERROR is a
session we end for our own failure (INTERNAL_ERROR).

Category loggers, stable names: `aiomoqt.control` (control messages, requests), `aiomoqt.data`
(subgroup streams, datagrams, objects in and out), `aiomoqt.fetch` (FETCH streams and objects),
`aiomoqt.transport` (QUIC and WebTransport events, stream ops, ALPN), `aiomoqt.relay` (the
relay), `aiomoqt.moq_fabric` (moq-fabric sessions). A line that belongs to none uses its
module logger. Tools take `--log-level {error,warning,info,debug,trace}` (`-d`/`--debug` =
`debug`) and `--log CAT=LEVEL[,…]` from the
grid (`add_logging`, `apply_logging`); `AIOMOQT_LOG` takes the same spec, where a bare `LEVEL`
sets every logger, and the flags win. `MOQTServer(quiet_peers=…)` logs a health probe's sessions
at DEBUG. The relay's SIGUSR1 steps INFO → DEBUG → TRACE → INFO; its `--control` socket's
`POST /debug` toggles DEBUG.

**Agent layer.** `aiomoqt.agent` is provisional: names and fields may change without a
deprecation cycle. Its error contract: a refused SUBSCRIBE, FETCH or PUBLISH_NAMESPACE raises
`AgentError` carrying the `MOQTRequestError`'s `code` and `reason`, raised `from` it; a spec that
does not parse raises `SpecError`; a field the runtime does not implement raises `Unsupported`
instead of being ignored. A new `AgentSession` request keeps the contract and gets a refusal test
(the stub in `test_agent_session.py`, and over QUIC and WT in `test_agent_loopback.py`).
`aiomoqt/examples/agent_example.py` is the source of the README's agent snippet and is run by
`test_agent_loopback.py`: change them together.

**MCP over MoQT (experimental).** `aiomoqt/agent/mcp/` follows
draft-jennings-agentproto-mcp-over-moqt-01, standalone mode, on d20 and d22 only (FILL_PARAMETERS,
PUBLISH_SKIPPED); no API stability promise and no MCP SDK dependency. Its stdio CLIs
(`bridge`, `connect`) are on the grid and in `test_cli_grid.py`. Inbound PUBLISHes reach it
through `register_publish_route(prefix, handler)`, so `await_publish()` users on the session
are unaffected; a PUBLISH_SKIPPED under `subscribe_tracks()` is followed by an explicit
SUBSCRIBE. Request/response tracks are PER_OBJECT so concurrent requests' groups interleave.
Tests (`test_mcp_*.py`) run every case over raw QUIC and WT at d20 and d22. aiomoqt-relay does
not enforce §9 client-scope isolation; docs say so.

**A2A over MoQT (alpha).** `aiomoqt/agent/a2a/` follows the A2A binding of
draft-nandakumar-agentproto-pace-01 §8.5 (PACE cites MoQT d23; we run it on d20 and d22),
reusing the MCP pair tracks; PACE's dialog layer is out. No other implementation exists to test
against, so docs say alpha and experimental. `examples/a2a_example.py` is on the grid.
`test_a2a_relay.py` runs the relay with `--active-tracks` for task tracks.

**CHANGELOG, commits, comments.** One short CHANGELOG line per user-visible change; commits
`area: short imperative summary`; comments say what or why in few words, never history.

## API boundary and traps

The import boundary, internals not to reach into, and user-facing traps are in
`aiomoqt/AGENTS.md`. `protocol.py` is where the session state machine belongs: extend it there
instead of driving it from outside.
