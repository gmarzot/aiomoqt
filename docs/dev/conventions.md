# Conventions

The full rules behind the summary in `AGENTS.md`.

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

**Time units.** Latency budgets and thresholds (delivery timeouts, playout deadlines, latency
SLAs) are integer milliseconds; operator timers and intervals are fractional seconds; run
lengths (`-t`) are integer seconds. A duration flag's metavar is `MS` or `SECONDS`, nothing else
(`test_cli_grid.py`). JSON fields and constants carry a unit suffix (`rtt_ms`, `uptime_s`,
`STATUS_INTERVAL_S`), and so do public keywords (`repair_ms`, `grace_s`), except
`timeout=`/`interval=` and names ending in `_timeout`/`_interval`, which are float seconds
(`test_api_time_units.py`). A wire or draft-defined name keeps the draft's unit
(`object_delivery_timeout`, `retry_interval`, `reportInterval`). Log lines put a space before
the unit, `5 s`, `250 ms` (`test_log_contract.py`).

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
draft-N`, with the peer's address) and close; the outcome of each request or track event
(`RELAY:` and `TRACK:` outcomes, cancellations, refusals, forward-state changes); and a received
GOAWAY. A control message where it crosses the wire (`MOQT send:` out, `MOQT recv:` in, and
moq-fabric's `MESH send:` / `MESH recv:`) is DEBUG: the outcome line is its INFO view. DEBUG also holds transport plumbing, per-stream
lifecycle (open, close, reset) and request or track bookkeeping; its volume does not grow with
the object count. TRACE (`TRACE = 5` in
`aiomoqt.utils.logger`, registered by name only) is per object, per chunk, per datagram and wire
hex: emit it as `log.log(TRACE, …)`, behind `log.isEnabledFor(TRACE)` on hot paths. WARNING is a
tolerated peer deviation, a bound hit, or a session we close for the peer's error; ERROR is a
session we end for our own failure (INTERNAL_ERROR).

A line is `LEVEL: TAG[ qualifier]: message`: the subsystem in capitals, an optional lowercase
qualifier from the tag's list, then one colon, so the text before the first `: ` of the message
is always the tag. The message says what happened first, then details (`track=`, `stream=`,
`key=value`), and a cause last after `: `; it never starts with a subject or label and a colon.
Tags follow the category: `MOQT` (control, data, fetch, protocol; qualifiers `send`, `recv`,
`session`, `server`, `wire`, `stream(N)`, `datagram`), `QUIC` / `WT` (transport), `RELAY`
(`guard`, `watchdog`, `otlp`, `records`, `gc`), `MESH` (any relay interconnect,
protocol-neutral: `send`, `recv`, `transit`, `chunk`; session lines name the protocol as
`proto=`), `TRACK` (`head`), `MEDIA` or the format (`MSFTS`, `LOCMAF`,
`CATALOG`, …), `MCP`/`A2A`/`AGENT`, and tool tags (`ORIGIN`, `PROBE`, `SUB`, `PUB`). The level,
not the tag, marks an error. Namespaces and track names print through
`aiomoqt.utils.logger.ns_text()` / `name_text()` / `track_text()`: fields joined by `/`, with
`%`, `/`, whitespace, control characters and bytes that are not UTF-8 as `%XX`; a track is
`<namespace> track=<name>` (`Track._log_name`).

Category loggers, stable names: `aiomoqt.control` (control messages, requests), `aiomoqt.data`
(subgroup streams, datagrams, objects in and out), `aiomoqt.fetch` (FETCH streams and objects),
`aiomoqt.transport` (QUIC and WebTransport events, stream ops, ALPN), `aiomoqt.relay` (the
relay), `aiomoqt.moq_fabric` (moq-fabric sessions). A line that belongs to none uses its
module logger. Tools take `--log-level {error,warning,info,debug,trace}` (`-d`/`--debug` =
`debug`) and `--log CAT=LEVEL[,…]` from the
grid (`add_logging`, `apply_logging`); `AIOMOQT_LOG` takes the same spec, where a bare `LEVEL`
sets every logger, and the flags win. `MOQTServer(quiet_peers=…)` logs a health probe's sessions
at DEBUG. The relay's SIGUSR1 steps INFO → DEBUG → TRACE → INFO; its `--control` socket's
`POST /debug` sets DEBUG from its body, `{"debug": true}` or `false`.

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
draft-nandakumar-agentproto-pace §8.5 (-02 is current; the sections we implement are unchanged
from -01, which cites MoQT d23; we run it on d20 and d22), reusing the MCP pair tracks; PACE's dialog layer is out. No other implementation exists to test
against, so docs say alpha and experimental. `examples/a2a_example.py` is on the grid.
`test_a2a_relay.py` runs the relay with `--active-tracks` for task tracks.

**CHANGELOG, commits, comments.** One short CHANGELOG line per user-visible change; commits
`area: short imperative summary`; comments say what or why in few words, never history.

## Lint and types

`[tool.ruff]` in `pyproject.toml`: `line-length = 100`, `select = ["E","F","W"]`,
`ignore = ["E501"]`, with per-file ignores for the star-import modules. CI's `lint` job runs a
pinned ruff and must pass. `types` runs a pinned `ty` and reports a count above
`.github/ty-baseline` as a warning, never a failure; lower the baseline as diagnostics are fixed.
Do not run `ruff format` across existing files: it reflows code the change never touched.

The package ships `py.typed`, so downstream `mypy --strict` follows these annotations. Keep
externally-callable defs annotated. Checking types from the repo root reports hundreds of
errors in our own internals; check against an installed wheel in a clean venv instead.
`aiopquic` ships no `py.typed`, so QUIC-facing signatures degrade to `Any` downstream.
