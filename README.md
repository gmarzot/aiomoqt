# aiomoqt - Media over QUIC Transport (MoQT)

`aiomoqt` is an implementation of [MoQT](https://moq-wg.github.io/moq-transport/draft-ietf-moq-transport.html) for `asyncio`, layered on [aiopquic](https://pypi.org/project/aiopquic/), a Python/Cython binding to [Christian Huitema](https://github.com/huitema)'s [picoquic](https://github.com/private-octopus/picoquic).

It follows the standard `asyncio` transport/protocol pattern via subclasses of `aiopquic.asyncio.QuicConnectionProtocol` for both raw QUIC and H3/WT sessions. Message encode/decode in `aiomoqt.messages` is sans-I/O. The session exposes APIs for all MoQT control-plane operations and supports a range of publish/subscribe workflows for both client and server roles. The package includes example clients, benchmarking and track simulation tools, a relay probe, and a [moq-interop-runner](https://github.com/englishm/moq-interop-runner)-compatible test client.

## Support matrix

| | Supported |
|---|---|
| Drafts | draft-16, draft-18, draft-20, draft-22 — negotiated newest-first, default offer `(22, 20, 18, 16)` |
| Transports | raw QUIC (ALPN `moqt-NN`), H3/WebTransport (WT-Protocol) |
| Roles | publisher, subscriber, server (origin), single-port dual-transport server |
| Data delivery | SubgroupHeader streams (TX + RX); OBJECT_DATAGRAM (TX + RX over raw QUIC and WT) |
| Control | full message set with sync/async response handling; `MOQTRequestError` is draft-independent |
| Fetch / join | FETCH, JOINING_SUBSCRIBE (relative and absolute) over both transports |
| Media | MSF catalogs; LOC packaging (draft-ietf-moq-loc); CMSF/CMAF packaging (draft-ietf-moq-cmsf) |
| Python | 3.12+ (CI: 3.12, 3.13, 3.14 on Linux and macOS) |

Draft-16 adds delta-encoded param keys, track extensions, and unified request/response. Draft-18 adds vi64 varints, a uni-stream control pair, per-request bidi streams, and Request-ID-less replies. Wire-format conformance for all four drafts is covered by `aiomoqt/tests/test_wire_conformance.py`.

New in 0.15: [docs/whats-new-0.15.md](docs/whats-new-0.15.md). Coming from an earlier version: [docs/upgrading-0.15.md](docs/upgrading-0.15.md).

## Installation

```bash
uv pip install aiomoqt    # or: pip install aiomoqt
```

Pure Python. `aiopquic` (the QUIC transport) installs as a binary wheel automatically. Prebuilt wheels exist for Linux (glibc 2.34+, RHEL 9 / Ubuntu 22.04+) and macOS arm64; other platforms build `aiopquic` from sdist and need a C toolchain — see [aiopquic install notes](https://github.com/gmarzot/aiopquic#installation).

HLS/DASH ingest (`pub_media --input`) needs PyAV, an optional extra:
`uv pip install 'aiomoqt[media]'`. Without it, `--input` exits with that hint.
The ABR ingester (`abr_ingest`) needs cymedia, an optional extra that builds against the system's
FFmpeg development files: `uv pip install 'aiomoqt[abr]'`. cymedia's
[`scripts/build-ffmpeg.sh`](https://github.com/gmarzot/cymedia/blob/main/scripts/build-ffmpeg.sh)
builds an FFmpeg with what its profiles need.

## Quick start

### 1. Verify the install and reach a relay

Report the installed stack:

```bash
python -m aiomoqt.versions
```

Probe a relay over raw QUIC:

```bash
python -m aiomoqt.tools.relay_probe --url moqt://relay.example.com:4433
# moqt://relay.example.com:4433                     QUIC   ✓  draft-16,draft-18,draft-20,draft-22  (540ms)
```

Probe the same relay over H3/WebTransport:

```bash
python -m aiomoqt.tools.relay_probe --url https://relay.example.com:4433/
# https://relay.example.com:4433/                   H3/WT  ✓  draft-16,draft-18,draft-20,draft-22  (435ms)
```

The probe exits 0 if any draft handshakes, so it drops straight into a shell conditional.

Clients verify the relay's certificate against certifi's roots; pass `-k` to accept a
self-signed one (the loopback tools do), or `MOQTClient(ca_file=...)` to trust a private CA.

### 2. Subscribe

```python
import asyncio
from aiomoqt.client import MOQTClient

def on_object(msg, size, recv_time_us, group_id=None, subgroup_id=None):
    print(f"g={group_id} obj={msg.object_id} {size}B payload={msg.payload}")

async def main():
    client = MOQTClient('relay.example.com', 443, path='/',
                        use_quic=True, supported_drafts=16)
    async with client.connect() as session:
        await session.client_session_init()
        session.on_object_received = on_object
        await session.subscribe('ns', 'track', wait_response=True)
        await session.async_closed()

asyncio.run(main())
```

### 3. Publish

```python
import asyncio
from aiomoqt.client import MOQTClient
from aiomoqt.track import PublishedTrack

class HelloTrack(PublishedTrack):
    async def produce(self, out):
        for group_id in range(60):
            await out.write(group_id, 0, b"hello", group_start=True)
            await asyncio.sleep(1)

async def main():
    client = MOQTClient('relay.example.com', 443, path='/',
                        use_quic=True, supported_drafts=16)
    async with client.connect() as session:
        await session.client_session_init()
        track = HelloTrack(session, 'ns', 'track')
        # bare PUBLISH; produce() starts when a subscriber arrives
        await track.publish()
        await track.wait_closed()

asyncio.run(main())
```

`PublishedTrack` owns stream setup, subgroup headers, object numbering, pacing, and fan-out: `produce()` numbers the sequence once however many subscribers there are. `SubscribedTrack` is the receive side. Both are in [`aiomoqt/track.py`](aiomoqt/track.py); the raw stream API underneath is the session's `open_uni_stream()` and `stream_write()` ([`aiomoqt/protocol.py`](aiomoqt/protocol.py)) and `SubgroupHeader` ([`aiomoqt/messages/data.py`](aiomoqt/messages/data.py)).

## API guide

### Control messages

Every control message takes `wait_response`:

```python
resp = await session.subscribe('ns', 'track', wait_response=True)   # awaits the response
req  = session.subscribe('ns', 'track')       # returns the SUBSCRIBE sent; response via handler
```

Register handlers for peer-initiated messages:

```python
from aiomoqt.types import MOQTMessageType

client.register_handler(MOQTMessageType.SUBSCRIBE, my_subscribe_handler)
```

A SUBSCRIBE, PUBLISH_OK or subscription update addressed to a track the session publishes goes to that track; the handler sees the rest. With no SUBSCRIBE handler, a SUBSCRIBE for a track the session does not publish is refused with DOES_NOT_EXIST.

Request failures raise `MOQTRequestError` regardless of negotiated draft.

### Tracks

| Class | Role |
|---|---|
| `PublishedTrack` | stream setup, subgroup writing, pacing, TX budget |
| `SubscribedTrack` | object reassembly, FETCH / JOIN handling |

Several tracks can share a session; each gets the control messages that name it or its requests. `publish()` announces a track (PUBLISH, PUBLISH_NAMESPACE, or both). `attach()` serves it without announcing, for tracks announced together under one namespace:

```python
for name in ('video', 'audio'):
    MyTrack(session, 'ns', name).attach()
await session.publish_namespace(namespace='ns', wait_response=True)
```

A full track name (namespace + name) serves one track per session.

`StreamMapping` selects the data-plane shape: `PER_GROUP` (subgroup stream per group) or `DATAGRAM` (one object per datagram, raw QUIC or WebTransport; the object must fit one packet).

### Auth

`AUTH_TOKEN` rides the SETUP handshake (session-level) and any request message (namespace- or track-level). Values are arbitrary bytes; the codec wraps them in the spec Token structure. Read a peer's token back from the message's `parameters`.

```python
from aiomoqt.types import SetupParamType, ParamType

await session.client_session_init(parameters={SetupParamType.AUTH_TOKEN: b"session-tok"})

await session.publish_namespace('ns', parameters={ParamType.AUTH_TOKEN: b"ns-tok"},
                                wait_response=True)

ok = await session.subscribe('ns', 'track',
                             parameters={ParamType.AUTH_TOKEN: b"track-tok"},
                             wait_response=True)
print(ok.parameters.get(ParamType.AUTH_TOKEN))
```

Auth is control-plane only; there is no per-object authentication.

For session admission with a Common Access Token, `MOQTClient(auth=CatAuth(key_id, secret))` presents a token in SETUP that grants every action and does not expire, and `MOQTServer(auth=...)` refuses a session without a valid one. The tools and aiomoqt-relay take `--auth-key KID:SECRET` (or `AIOMOQT_AUTH_KEY`) and `--auth-token-type` (default 1; it must match the relay's). A client given a token instead presents it with `--auth-token-file PATH` (`TokenFileAuth`), read again at each connect. Tokens use the format moqx verifies, so moqx and aiomoqt-relay can share a key. From d16 a server checks each request too: the SETUP token's grants or a token on the request must cover its action, namespace and track. `CatAuth.mint(actions, namespace=..., track=...)` makes a narrower token. The token flows are charted in [docs/cat-auth.md](docs/cat-auth.md).

Mutual TLS works over raw QUIC and WebTransport: `MOQTServer(client_ca=, client_cert_required=)` asks for client certificates, `MOQTClient(client_cert=, client_key=)` presents one, and `session.peer_certificate()` gives the peer's. aiomoqt-relay and the listening `sub_media` take `--client-ca FILE` (`--client-auth optional` also admits clients that send none); the dialing tools take `--client-cert FILE` and `--client-key FILE`.

## Agents

`aiomoqt.agent` is a declarative layer for programs, model-driven agents among them, that read
and write MoQT tracks. A spec (`SubscribeSpec`, `FetchSpec`, `PublishSpec`) is a dataclass that
round-trips through JSON and parses strictly, so a model can emit one as a tool call and a
harness can store it. `AgentSession` wraps one connected session and runs specs as handles on
it: `reader()` subscribes and returns a bounded `Reader` (`read(n)` or `read_group()`: N objects
or one group, then return), `fetch()` reads a past range the same way, and `writer()` returns a
push `Writer` (`write()`, and `snapshot()` to start a group). Readers and writers share the
connection.

```python
import json
from aiomoqt.agent import AgentSession, PublishSpec, SubscribeSpec

PUBLISH = '{"track": {"namespace": "agent/demo", "name": "notes"}, "group_size": 2}'
SUBSCRIBE = ('{"track": {"namespace": "agent/demo", "name": "notes"},'
             ' "decode": "json", "timeout_s": 10}')

# pub_session, sub_session: connected MoQT sessions, client or server side
async with AgentSession(pub_session) as pub, AgentSession(sub_session) as sub:
    writer = pub.writer(PublishSpec.from_dict(json.loads(PUBLISH)))
    await writer.start()                  # PUBLISH_NAMESPACE agent/demo
    reader = await sub.reader(SubscribeSpec.from_dict(json.loads(SUBSCRIBE)))
    for step in range(5):
        await writer.write({"step": step})
    for obj in await reader.read(5):      # 5 objects, or what arrived within timeout_s
        print(obj.group, obj.object_id, obj.value)
```

[`aiomoqt/examples/agent_example.py`](aiomoqt/examples/agent_example.py) is the whole program, a
server and a client in one process over loopback: `python -m aiomoqt.examples.agent_example`
(`-Q` for raw QUIC).

`aiomoqt.agent.schema.json_schema(SubscribeSpec)` emits a spec's JSON Schema (2020-12), and
`tool_schema()` a flat form for tool arguments that `from_flat()` turns back into a spec dict;
whatever the schema accepts, `from_dict()` accepts. A refused SUBSCRIBE, FETCH or
PUBLISH_NAMESPACE raises `AgentError` with the request error's `code` and `reason`; a malformed
spec raises `SpecError`, and a field the runtime does not implement raises `Unsupported` rather
than being ignored.

The API is provisional: names and fields may change without a deprecation cycle. The guide for
coding agents using the package is [`aiomoqt/AGENTS.md`](aiomoqt/AGENTS.md), which ships in the
wheel.

### MCP over MoQT (experimental)

`aiomoqt.agent.mcp` implements [draft-jennings-agentproto-mcp-over-moqt-01](https://datatracker.ietf.org/doc/draft-jennings-agentproto-mcp-over-moqt/), standalone mode, on MoQT draft-20 and draft-22: the server's catalog, read by FETCH or by SUBSCRIBE with a fill; control, tool and prompt request/response tracks in each client scope, matched by JSON-RPC id; progress; cancellation; and reconnection, after which calls in flight finish from the fill. Resource and task tracks, skills and PACE dialogs are not implemented. It is experimental, with no API stability promise. No MCP SDK is involved: two stdio bridges put unmodified MCP servers and hosts on MoQT.

```bash
# Serve a stdio MCP server through a relay
aiomoqt-mcp-bridge moqt://relay.example:4443 --server-id tools -- python my_mcp_server.py
# Give an MCP host that server: register this command as a stdio MCP server
aiomoqt-mcp-connect moqt://relay.example:4443 --server-id tools --key-file ~/.aiomoqt-mcp.key
```

**MCP demo.** `python -m aiomoqt.examples.mcp_example` runs an unmodified stdio MCP server ([`mcp_stdio_server.py`](aiomoqt/examples/mcp_stdio_server.py), standard library only), two stdio hosts and an in-process relay, and prints three acts: a tool call sent before the server exists, answered once the bridge starts; two hosts that both send JSON-RPC id 1 with the same progress token and each get only their own progress; and a client that drops its session mid-call, reconnects and gets what it missed by a fill from where it stopped, with the call run once. It exits non-zero unless every act produced what it should. The same with a relay and a bridge of your own, in three terminals:

```bash
aiomoqt-relay --port 4443 --cert certs/cert.pem --key certs/key.pem
aiomoqt-mcp-bridge https://localhost:4443 -k --server-id demo -- python -m aiomoqt.examples.mcp_stdio_server
python -m aiomoqt.examples.mcp_example https://localhost:4443 -k
```

Existing programs work the same way. The reference time server behind the bridge, with the MCP Inspector CLI as the host:

```bash
aiomoqt-mcp-bridge https://localhost:4443 -k --server-id time -- uvx mcp-server-time
npx -y @modelcontextprotocol/inspector --cli aiomoqt-mcp-connect https://localhost:4443 -k --server-id time --method tools/list
npx -y @modelcontextprotocol/inspector --cli aiomoqt-mcp-connect https://localhost:4443 -k --server-id time \
    --method tools/call --tool-name get_current_time --tool-arg timezone=UTC
```

aiomoqt-relay carries these tracks but does not enforce the draft's §9 client-scope isolation: any client of the relay can read or publish in any client scope. Use a private server ID on a relay you control.

### A2A over MoQT (alpha, experimental)

`aiomoqt.agent.a2a` carries A2A on the A2A binding of [draft-nandakumar-agentproto-pace](https://datatracker.ietf.org/doc/draft-nandakumar-agentproto-pace/) §8.5 (-02 is current; the sections aiomoqt implements are unchanged from -01), on MoQT draft-20 and draft-22, without PACE's dialog layer: `A2aAgent` sends and serves SendMessage, SendStreamingMessage (ended by PUBLISH_DONE) and CancelTask, reads a task with GetTask (FETCH) and follows it with SubscribeToTask (SUBSCRIBE with a fill). Payloads are A2A JSON-RPC unchanged. It is alpha, with no API stability promise, and no other A2A-over-MoQT implementation exists to interoperate with. `python -m aiomoqt.examples.a2a_example` runs two agents and a late joiner through an in-process relay: one task that completes, then one the client cancels.

The same demo with one role per terminal, through a relay of your own:

```bash
aiomoqt-relay --quic --port 4443 --cert certs/cert.pem --key certs/key.pem \
    --active-tracks 'pace/dialogs/*/*/a2a/task'
python -m aiomoqt.examples.a2a_example moqt://localhost:4443 -k --role worker
python -m aiomoqt.examples.a2a_example moqt://localhost:4443 -k --role watcher
python -m aiomoqt.examples.a2a_example moqt://localhost:4443 -k --role client
```

Without `--quic` the relay serves WebTransport and the URL is `https://localhost:4443`. The watcher can start before, during or after the client's run, while the worker is up: it gets each Task as it stands, then the updates up to COMPLETED and CANCELED. `--active-tracks` is what makes that true: the relay keeps the task tracks flowing and holds their latest state. Without it GetTask returns the task's first state and a late watcher is sent every update from the start. The worker serves each task id once: restart it, or pass the client and the watcher another `--task-id`. Each role exits non-zero if it did not see both tasks end as expected.

## Media

`aiomoqt.media` implements MSF catalogs (draft-ietf-moq-msf-02 by default, msf-01 with `--msf-version draft-01`; both are read) with three packagings: **LOC** (per-frame payloads, metadata in MOQ object properties), **CMSF/CMAF** (moof+mdat chunks, CMAF header in the catalog `initDataList`) and **LOCMAF** (draft-einarsson-moq-locmaf-02, version 0.4; 0.3 with `--locmaf-version 0.3`: the same chunks with each moof carried as a compact header, a delta of the previous one within a group; the receiver rebuilds a canonical CMAF chunk).

The [media guide](aiomoqt/media/README.md) covers every source, packaging, timing and delivery option, with recipes.

### Command line

Tools run until Ctrl-C or until the media or session ends; `-t SECONDS` sets a limit.

```bash
# Publish an mp4 as an MSF broadcast — LOC packaging, catalog + video + audio
python -m aiomoqt.tools.pub_media $RELAY -N demo/live --mp4 clip.mp4 --loop \
    --target-latency 500 --draft 16 -t 3600

# Keep 1 MiB of recent objects per media track to answer FETCH (default 0 refuses it)
python -m aiomoqt.tools.pub_media $RELAY -N demo/live --mp4 clip.mp4 --loop --fetch-history 1048576

# Same content, CMAF packaging (requires --mp4)
python -m aiomoqt.tools.pub_media $RELAY -N cmsf/live --mp4 clip.mp4 --packaging cmaf --loop

# Same chunks as LOCMAF (also with --input); audio rides ~1 s groups
python -m aiomoqt.tools.pub_media $RELAY -N cmsf/live --mp4 clip.mp4 --packaging locmaf --loop

# HLS or DASH (anything FFmpeg opens) as CMAF (needs aiomoqt[media]); --rendition all
# (experimental) = every video rendition as one alternate group, fetched in turn, so
# large ladders fall behind real time
python -m aiomoqt.tools.pub_media $RELAY -N vod --input https://cdn.example/master.m3u8 -t 3600

# Live H.264 Annex-B ingest (OBS / ffmpeg pipe); frames stamped on arrival
ffmpeg -i 'srt://0.0.0.0:9000?mode=listener' -map 0:v -c:v copy -f h264 - \
  | python -m aiomoqt.tools.pub_media $RELAY -N obs --h264 - --no-audio

# MPEG-TS unmodified as one mpeg2ts track (MSFTS), from its first packet; --msfts-track
# names it and PUBLISHes it before the PSI arrives (default: program-<N>)
python -m aiomoqt.tools.pub_media $RELAY -N ts/live --ts udp://@:5000 --msfts --msfts-track feed
# An MPEG-TS file as a live feed: paced by its PCR, repeated with its clocks running on
python -m aiomoqt.tools.pub_media $RELAY -N ts/live --ts clip.ts --msfts --loop
python -m aiomoqt.tools.sub_media $RELAY -N ts/live --ts-out out.ts

# Subscribe: catalog-driven, writes playable files to ./media-out
python -m aiomoqt.tools.sub_media $RELAY -N demo/live --inspect 5 --show-catalog
ffplay media-out/video.h264      # LOC → elementary stream
ffplay media-out/video.mp4       # CMAF or LOCMAF → fMP4

# No relay: sub_media listens, the publisher dials it and announces the namespace
python -m aiomoqt.tools.sub_media -Q -p 4433 -N demo/live --analyze -i 5
python -m aiomoqt.tools.pub_media moqt://localhost:4433/ -k -N demo/live --pub-ns --mp4 clip.mp4 --loop

# Only the LOCMAF tracks; the summary line per track counts rejected objects
python -m aiomoqt.tools.sub_media $RELAY -N cmsf/live --packaging locmaf -t 30

# Measure delivery instead: latency, jitter, loss, playout model; no decode, no files
python -m aiomoqt.tools.sub_media $RELAY -N demo/live --analyze -t 60 -i 5 --report run.csv

# Metric Reports (draft-marzot-moq-client-analytics): the publisher reports and asks every
# sub_media for reports every second; sub_media reports only with `--analytics auto`
python -m aiomoqt.tools.pub_media $RELAY -N demo/live --mp4 clip.mp4 --loop --analytics-interval 1
python -m aiomoqt.tools.sub_media $RELAY -N demo/live --analyze --analytics auto
```

Source material should use short GOPs and no B-frames (`-g 2×fps -sc_threshold 0 -bf 0`) for low join latency. CMAF chunks carry one sample each with no composition-time offsets, so B-frame sources will not present correctly.

`--inspect N` prints per-frame group/object ids, size, keyframe flag, `ts_skew_ms` (wire latency), and extension properties. `--show-catalog` prints the catalog JSON as subscribers receive it.

### API

```python
from aiomoqt.media import (Catalog, CatalogTrack, InitData, MediaPublisher,
                           MediaSubscriber, LocTrackPublisher, StreamMapping)

# publisher: catalog track + one LOC track per medium
catalog = Catalog(generatedAt=..., tracks=[CatalogTrack(
    name='video', packaging='loc', isLive=True, role='video',
    codec='avc1.42C01E', width=1280, height=720, initRef='v0')],
    initDataList=[InitData.from_bytes('v0', avcc_extradata)])
pub = MediaPublisher(session, 'demo/live', catalog)
video = pub.add_track(LocTrackPublisher(session, 'demo/live', 'video',
                                        config=avcc_extradata,
                                        mapping=StreamMapping.PER_GROUP))
await pub.start()
await video.send_frame(payload, key_frame=True, timestamp=epoch_us)

# subscriber: reads the catalog, subscribes every track it describes
sub = MediaSubscriber(session, 'demo/live', on_frame=handle, on_catalog=handle_catalog)
catalog = await sub.start()
```

`MediaSubscriber.start()` joins the catalog track with SUBSCRIBE + joining FETCH (msf-02 §5) so a late joiner gets the relay-cached catalog, falling back to plain SUBSCRIBE when the peer cannot serve the fetch. `on_catalog` fires on the first catalog and every applied delta.

End-to-end pipeline walkthroughs — file to browser, live OBS ingest, CMAF, cross-implementation consumers — are in [docs/demo-runbook.md](docs/demo-runbook.md). Load generation, ramps to a relay ceiling and host tuning for accurate runs are in [docs/bench-runbook.md](docs/bench-runbook.md).

## Server

```bash
# WebTransport origin
python -m aiomoqt.examples.server_example --cert cert.pem --key key.pem -p 4433

# Standalone publisher server (no relay), raw QUIC or WT
python -m aiomoqt.tools.pub_server --cert cert.pem --key key.pem -p 4433 -Q
```

`MOQTServer` serves one transport with `serve()`, or both on a single UDP port with `serve_dual()`:

```python
from aiomoqt.server import MOQTServer

server = MOQTServer('0.0.0.0', 4433, certificate='cert.pem', private_key='key.pem',
                    path='moq', supported_drafts=[18, 16])
await server.serve_dual()   # raw QUIC + H3/WT on one port
```

`serve_dual()` routes each connection by negotiated ALPN (aiopquic `serve_dispatch`): raw connections select a draft via the per-draft MoQT ALPNs, WebTransport connections via WT-Protocol. It replaces two-listener arrangements that split transports across ports.

## Tools

Each tool runs as a module (`python -m aiomoqt.tools.NAME`) and most also install a console script. Every tool prints its full option set with `-h` (also `-?` or `--help`). Bench and media tools take a positional relay URL: `moqt://host[:port]` for raw QUIC, `https://host[:port]/[path]` for H3/WebTransport.

| Module | Console script | Purpose |
|---|---|---|
| `aiomoqt.versions` | `aiomoqt-versions` | version report (aiomoqt, aiopquic, picoquic/picotls SHAs) |
| `tools.pub_media` | — | MSF/LOC/CMAF media publisher (mp4, live H.264, MPEG-TS, HLS/DASH, tone) |
| `tools.sub_media` | — | catalog-driven media subscriber; writes playable files or measures delivery (`--analyze`) |
| `tools.abr_ingest` | — | ABR ingester: a LOC broadcast in, the same broadcast plus an H.264 or AV1 ladder out, one catalog |
| `tools.pub_bench` | `moq-pub-bench` | publisher benchmark |
| `tools.sub_bench` | `moq-sub-bench` | subscriber benchmark — latency, jitter, loss |
| `tools.loopback_bench` | `moq-loopback-bench` | in-process publisher + subscriber, no relay |
| `tools.adaptive_bench` | `moq-adaptive-bench` | ramps rate or subscriber count until degradation |
| `tools.pub_server` | `moq-pub-server` | standalone publisher server; `--fanout` serves many subscribers from one track |
| `tools.load_sim` | `moq-load-sim` | multi-session load generator |
| `tools.relay_probe` | `moq-relay-probe` | relay liveness and draft-version probe |
| `tools.moq_fabric_probe` | `moq-fabric-probe` | joins a moq-fabric mesh as a leaf node: records nodes, announces, subscribes and SNS sets, checks track hashes, can `--announce` and `--subscribe` |
| `tools.moq_fabric_bench` | `moq-fabric-bench` | sends a track into a moq-fabric mesh and measures it out: objects, loss, duplicates, latency |
| `tools.moq_interop_client` | `moq-interop-client` | interop test client (TAP output) |
| `tools.moq_interop_relay` | `aiomoqt-relay`, `moq-interop-relay` | MoQT relay: raw QUIC and WebTransport, FETCH cache |
| `agent.mcp.bridge` | `aiomoqt-mcp-bridge` | serves a stdio MCP server over MoQT (experimental) |
| `agent.mcp.connect` | `aiomoqt-mcp-connect` | stdio MCP server for a host, reaching a server over MoQT (experimental) |

Examples under `aiomoqt.examples` are minimal, readable clients rather than instrumented tools:

| Module | Purpose |
|---|---|
| `examples.pub_example` | publisher over PublishedTrack / VideoTrack |
| `examples.sub_example` | subscriber |
| `examples.join_example` | SUBSCRIBE + FETCH (join mid-stream) |
| `examples.server_example` | WebTransport origin |
| `examples.agent_example` | an `aiomoqt.agent` writer and bounded reader over one loopback connection |
| `examples.a2a_example` | two A2A agents and a late joiner over MoQT (alpha) |
| `examples.mcp_example` | a stdio MCP server, two hosts and one relay through the stdio bridges (experimental) |

Common options across the pub, sub and join examples: `-N/--namespace`, `-T/--trackname`, `--draft`, `-d/--debug`, `--keylogfile`, `--delivery-timeout MS` (the sub and join examples ask for it in their SUBSCRIBE, the sub example with `-T`; the pub example sets it as its track's Track Properties); the URL's path selects the endpoint.

```bash
python -m aiomoqt.examples.pub_example moqt://relay.ex.com
python -m aiomoqt.examples.sub_example moqt://relay.ex.com
python -m aiomoqt.tools.loopback_bench -s 4096 -P 4 -t 20
python -m aiomoqt.tools.loopback_bench --fanout -s 4096 -t 20   # through the send lane
python -m aiomoqt.tools.pub_bench moqt://relay.ex.com -s 4096 -P 4 -r 120 -t 60
```

## Interop

Tested against live public relays of other implementations, at drafts 16 to 22 and over both transports, using the [moq-interop-runner](https://github.com/englishm/moq-interop-runner) cases plus a multi-subscriber pub-sub bench. How the interop tier runs is in [PERFORMANCE.md](PERFORMANCE.md#interop); the relay catalog with per-endpoint notes is [`tests/relays.json`](tests/relays.json).

### Interop client

Runs the interop runner's cases, emitting TAP: the standard control-message, FETCH, join and namespace cases, the moq-test-* tuples, and the MPEG-TS (`ts-*`) scenarios. `-l` lists them.

```bash
python -m aiomoqt.tools.moq_interop_client -r "moqt://relay.ex.com:4433"              # all, draft auto
python -m aiomoqt.tools.moq_interop_client -r "moqt://relay.ex.com:4433" --draft 16
python -m aiomoqt.tools.moq_interop_client -r "moqt://relay.ex.com:4433" -t subscribe-error
python -m aiomoqt.tools.moq_interop_client -l                                         # list cases
```

### aiomoqt-relay

`aiomoqt-relay` (module `moq_interop_relay`, also installed as `moq-interop-relay`) is a MoQT relay built on aiomoqt, serving raw QUIC and WebTransport at drafts 16 to 22. It forwards objects from an upstream publisher to downstream subscribers, fans one upstream subscription out to several subscribers, serves both publish flows (`PUBLISH_NAMESPACE` and bare `PUBLISH`), offers `PUBLISH` to `SUBSCRIBE_TRACKS` subscribers, and dials upstream origins with `--upstream`. A recent-object cache answers standalone and joining FETCH. It is bounded by memory, with no group count limit: `--cache-bytes` (default 256 MiB) across all tracks and an eighth of it per track. Past the budget the least recently used track loses its oldest group, taken first from tracks holding more than their newest 10 s, and past the budget plus an eighth of it the largest live group goes uncached. Cache and send lanes charge each object its payload, its properties and about 224 bytes of record overhead. A late subscriber starts at the live edge. For `--startup-hold` seconds after start (default 2, 0 = off), a SUBSCRIBE for a track no publisher serves yet waits for one, so viewers that reconnect after a restart before their publishers are answered, not refused. It runs the public relay at `aiomoqt-relay.marzresearch.net`, and a moq-test conformance client and the interop runner test against it.

Limits: authorization only with `--auth-key` (SETUP and, from d16, each request), and per-address limits only with `--guard` (see [Scaling and admission](#scaling-and-admission)); each subscriber's send lane sheds once its oldest unsent live object, counting what its streams still hold in the transport, is past its deadline (its delivery timeout, else `--max-queue-age`), and by bytes (4 MiB) only with no deadline (`--max-queue-age 0` and no delivery timeout) or for those furthest behind while the lanes together hold more than `--cache-bytes`. A subscriber with a delivery timeout loses whole groups, their streams reset; one with none loses nothing: its subscription ends with TOO_FAR_BEHIND once its oldest unsent live object is `--max-queue-age` old, default 5000 ms, or, with `--max-queue-age 0` or while the lanes are over `--cache-bytes`, past 4 MiB (`sub_media --on-done resubscribe` then subscribes again, and `--upstream-resubscribe` does so for the relay's own upstream subscriptions). A lane that completes no write for 10 s logs one `lane stalled` WARNING; upstream Forward State is raised for a viewer and lowered once no viewer has forwarded the track for `--pause-after` seconds (default 60, 0 = never), except for `--active-tracks` matches; a subscriber's objects older than its OBJECT_DELIVERY_TIMEOUT (the smaller of the publisher's and the subscriber's) or the track's MAX_CACHE_DURATION, or with only a SUBGROUP_DELIVERY_TIMEOUT its live objects older than `--max-queue-age`, are dropped, the subgroup reset with DELIVERY_TIMEOUT and the rest of the group skipped; past MAX_CACHE_DURATION a cached object is not served and a FETCH for it goes upstream. Written in Python, it carries less traffic than the Rust and C++ relays. Because the relay re-encodes everything it forwards, a conformance client checking those objects is checking aiomoqt's encoder, not merely its routing.

```bash
aiomoqt-relay --port 4443 \
    --cert cert.pem --key key.pem --dual     # raw QUIC + WT on one port
```

`--quic` serves raw QUIC only, `--quic-port N` runs the legacy second listener for runners that expect distinct endpoints, and `--upstream URL` (repeatable) dials an origin for tracks no inbound publisher serves — the arrangement the moq-test conformance suite expects. With several, a track pulled from one holds a paused standby on the others and, when its origin is lost, moves to the next in the order given within about a second, FETCHing what it missed.

`--peer HOST[:PORT]` (repeatable) or `--peer-port N` makes the relay a moq-fabric node as well, forwarding for other nodes; its subscribers get the tracks the fabric announces, and its local publishers are announced into the fabric. `--node-id ID|LABEL` sets the node id, `high:low` or a label whose id is the same on every start (default: a fresh id each start), and `--node-metric N` (default 100) the metric it advertises: peers prefer lower path sums, and 4294967296 routes no path through it. A FETCH or TRACK_STATUS for a track only the fabric carries goes to the node that originates it, over a MoQT session in moq-fabric node channels; another node's FETCH and TRACK_STATUS are answered the same way, from the relay's cache and local publishers, and never passed on into the fabric. Its fabric sessions use moq-fabric's 20 s idle timeout and 1 s keep-alive; `--peer-idle-timeout SECONDS` shortens them, the keep-alive becoming the lower of 1 s and a third of it, so a peer's loss is noticed within SECONDS on both ends. `--fabric-local NS` (repeatable) keeps namespace NS and those under it off the fabric: the relay neither announces nor serves them to peers, and no peer's announce routes them, so a peer announcing a broader namespace cannot take this relay's own publishers' tracks. On the `--control` socket, `GET /moq-fabric` reports the node: peer sessions (id, state, SRTT, the configured, advertised and remote metrics as moq-fabric reports them, bytes and objects each way), the last 100 closed sessions with their close reasons, routes, announces (the sessions each was learned on, and `live`, `withdrawing` with the grace left, or `unreachable`), subscribes, transit, each track's feeding session and the fabric sessions it is served on, and the node-channel sessions with other nodes (`peer_sessions`). `GET /moq-fabric/events?since=N` returns the node's events after `event_seq` N (sessions up and down, SNS sent, received and forwarded, a track's feed or fabric subscriber moving, metric changes, peer operations), up to 1000 at a time from the latest 10,000; both carry the node's `start_unix_ns`, which changes when the node restarts and its numbering starts again; `POST /moq-fabric/peer` changes peers.

To move the clients off a running relay, `POST /drain` on the `--control` socket. Every session gets a GOAWAY naming the destination and is closed if it is still there at the deadline; clients that connect meanwhile are sent on too. Without a destination clients are told to leave, and new ones refused. `DELETE /drain` takes clients again without a restart, `GET /drain` reports the state.

```bash
curl --unix-socket relay.sock -X POST http://relay/drain -d '{"destination": "moqt://relay-b.example:4433", "timeout_ms": 30000}'
curl --unix-socket relay.sock http://relay/drain            # state, sessions left, remaining_ms
curl --unix-socket relay.sock -X DELETE http://relay/drain  # cancel
```

`--status-dir DIR` writes `status.json` and `platform.json` for a dashboard, and `sessions.json`, about every 6 s, for a collector on the host. `sessions.json` lists every session in `status.json`'s `sessions` (same `id`, `transport`, `draft` and `since`) with its `session_uid`, the namespaces it `watches`, and its send lanes' totals: `lane_bytes`, `lane_objects`, `shed_objects`, `lane_expired` and `lane_stalls` summed, `lane_stalled_s` the largest. `started` is `status.json`'s `relay.started`: session ids begin again when the relay restarts. `session_uid` is a random 64-bit integer, written as 16 lowercase hexadecimal digits, that the relay makes for each session and sends to the client in its SETUP on drafts 18 and later (an even-type Setup Option, SESSION_UID, provisional type 0xA11C1C). A client that puts it in its reports lets the collector match them to the session. **A web server that serves DIR must not serve `sessions.json`**: it shows what each session watches, and whoever knows a session's `session_uid` can send reports in its name. It is written with mode 0640, so keep the web server out of the relay's group, and serve the other files by name, as `deploy/aiomoqt-relay/nginx.conf` does.

`--session-analytics` (experimental, off by default, d18 and later) serves each session that subscribes to it a `.session/analytics` track: a JSON report about that session only, every 2 s (`--session-analytics-interval`), with its session UID, and with `--session-analytics-sets full` also the transport as the relay measures it and the queue of each of its subscriptions. See [docs/session-analytics.md](docs/session-analytics.md).

`--otlp [URL]` (off by default) sends the relay's log, an event for each session and request with its result and latency, and each subscription's counters every 5 s to an OpenTelemetry collector, as OTLP log records over HTTP. A collector that is down or slow costs records, not media. See [docs/otlp.md](docs/otlp.md).

`--records-file PATH` (off by default) writes the same telemetry to PATH as JSON lines, one per record: an event per session and request, the log lines, clients' reports and each sample's metrics, rotated past 64 MB with 3 kept, mode 0640. A helper process the relay starts and restarts writes it, so a slow disk costs records, which are counted, never the event loop; `--records-runner inline` writes it from a thread of the relay instead. The record format is in [docs/dev/relay-records.md](docs/dev/relay-records.md).

`--catalog-probe` subscribes to each announced or published namespace's catalog at once, so the dashboard shows its format before anyone plays it (namespaces starting `moq-test` are skipped); with no viewer it keeps following only the catalogs of broadcasts announced or published to this relay.

#### Scaling and admission

The relay runs its event loop in Python and the QUIC work on picoquic worker threads. These flags set its size and what it admits:

| Flag | Default | Effect |
|---|---|---|
| `--workers N` | 1 | picoquic worker threads sharing the port, each with its own connections (Linux) |
| `--max-connections N` | 4096 | connections held at once |
| `--max-subscribers N` | 0, no limit | sessions served SUBSCRIBEs; a new session's first SUBSCRIBE gets EXCESSIVE_LOAD with a randomized Retry Interval |
| `--stream-ring-cap BYTES` | 1 MiB | per-stream send buffer, allocated whole for each open stream; larger objects go in pieces |
| `--cache-bytes BYTES` | 256 MiB | cache budget, an eighth of it per track; past it in the send lanes, those furthest behind are held to 4 MiB |
| `--idle-timeout SECONDS` | 30 | QUIC idle timeout offered; a connection uses the lower of both ends' |
| `--gc-freeze SECONDS` | 0, off | freezes the heap every SECONDS, so full GC passes walk only what the relay made since |
| `--stall-trace MS` | 0, off | logs the event loop thread's Python stack when the loop has not run for MS |
| `--guard off\|observe\|on` | off | per-address limits: live sessions (`--max-connections`/64), new sessions (300 at once, then 60 a minute), requests (50/s a session, four sessions' worth an address), concurrent FETCHes and bytes held in incomplete objects; `observe` only logs and counts |
| `--access-file PATH` | none | TOML allow and deny entries by address, reread within 2 s (needs `--guard`) |

Under `--guard on` a refused session is closed UNAUTHORIZED and a refused request gets EXCESSIVE_LOAD with a Retry Interval; `MOQTServer(admission=)` takes the same per-session and per-request checks for any server.

### Relay probe

Reads a relay list, performs a real CLIENT_SETUP / SERVER_SETUP handshake per (endpoint × draft), and writes a JSON status report. Accepts CLI flags, environment variables, or both (CLI overrides env).

```bash
python -m aiomoqt.tools.relay_probe --relays-file relays.json -o status.json
RELAYS_FILE=relays.json OUTPUT_FILE=status.json python -m aiomoqt.tools.relay_probe
python -m aiomoqt.tools.relay_probe --relays-file relays.json -o status.json --interval 300
```

| CLI flag | Env var | Default | Meaning |
|---|---|---|---|
| `--relays-file` | `RELAYS_FILE` | `/app/relays.json` | input relay list |
| `-o / --output-file` | `OUTPUT_FILE` | `/output/relay-status.json` | status report destination |
| `--timeout` | `PROBE_TIMEOUT` | `8` | per-probe handshake timeout (s) |
| `--interval` | `PROBE_INTERVAL` | `0` | re-probe cadence (s); `0` probes once and exits |
| `--draft` | — | all | draft(s) to probe: `--draft 18` or `--draft 18,16` (add `--offer` to offer the list in one session) |
| `--url` | — | — | probe one URL and print a line per draft; bypasses the file/report path |

## Performance

Throughput at this layer is bounded by `aiopquic`, picoquic, and the kernel UDP path beneath it. Methodology, observed figures, the paced-vs-unpaced distinction, TX budget tuning, and the full tool matrix are in [PERFORMANCE.md](PERFORMANCE.md).

## Development

```bash
git clone https://github.com/gmarzot/aiomoqt.git
cd aiomoqt
python3 -m venv .venv && source .venv/bin/activate
uv pip install -e ".[test]"    # or: pip install -e ".[test]"
python -m pytest aiomoqt/tests/
```

Install editable. The standalone bench scripts and the cross-importing loopback tests resolve `certs/` and sibling modules relative to the working tree; a non-editable install skips the loopback suites with "TLS certs not found in certs/". `pytest` generates `certs/` on first run. loopback_bench and adaptive_bench (loopback) need no setup: when they find no cert, they generate a self-signed localhost cert once into `~/.cache/aiomoqt/` (`$XDG_CACHE_HOME`), using the `openssl` CLI or the `cryptography` package. Servers (pub_server, aiomoqt-relay) never self-sign; give them `--cert`/`--key` or generate one:

```bash
mkdir -p certs && openssl req -x509 -newkey rsa:2048 -nodes -days 3650 \
  -keyout certs/key.pem -out certs/cert.pem -subj "/CN=localhost" \
  -addext "subjectAltName=DNS:localhost,IP:127.0.0.1"
```

### Building against a local aiopquic

The PyPI `aiopquic` wheel is portable (any CPU of the architecture). A locally compiled `aiopquic` is host-tuned (`-O3 -march=native -flto`, plus picotls Fusion AES-GCM on x86_64); build from source when benchmarking or targeting known hardware.

```bash
git clone https://github.com/gmarzot/aiopquic.git
cd aiopquic && git submodule update --init --recursive && ./build_picoquic.sh
```

With a separate venv per repo, install the local aiopquic into the aiomoqt venv **first**, so the dependency is already satisfied and no wheel is fetched:

```bash
# in the aiomoqt venv:
uv pip install -e ~/aiopquic    # local source, editable — BEFORE aiomoqt
uv pip install -e '.[test]'
```

Confirm which build is in use:

```bash
python -c "import aiopquic; print(aiopquic.__file__)"   # must be <repo>/src/aiopquic/…
python -m aiomoqt.versions                              # paths + picoquic/picotls SHAs
```

Both venvs must use the same Python version. C/Cython changes need a rebuild (`./build_picoquic.sh`, then `uv pip install -e ~/aiopquic`); pure-Python edits are live.

### Reporting issues

Include the version report — it captures aiomoqt, aiopquic, and the picoquic + picotls submodule SHAs aiopquic was built from:

```bash
python -m aiomoqt.versions
```

```
aiomoqt:   0.15.0rc8 (~/.venv/lib/python3.14/site-packages/aiomoqt) [2026-12-25 05:41]
aiopquic:  0.8.0rc7 (~/.venv/lib/python3.14/site-packages/aiopquic) [2026-12-25 05:41]
  - picoquic:  1.1.54.0 (2026.12.04.27cd40d-0-27cd40d9) [2026-12-04]
  - picotls:   master (e446233b) [2026-10-27]
  - openssl:   OpenSSL 3.5.10 (~/.venv/lib/python3.14/site-packages/aiopquic.libs/libcrypto-c57f3bd4.so.3.5.10)
```

## Limitations

- **`relay_probe --relays-file` and `tests/relays.json` use different schemas.** The probe expects a top-level array of `{id, name, endpoints:[{url}]}`; the interop catalog is `{relays:[{name, urls:{...}, drafts:[...]}]}`. Use `--url` for single-endpoint probes until the loader accepts both.
- **`aiomoqt-relay` authorizes only with `--auth-key` and limits clients per address only with `--guard`**; a subscriber with a delivery timeout that falls behind it loses whole groups, and one without is ended with TOO_FAR_BEHIND at `--max-queue-age`. One session holds at most `--max-namespaces-per-session` (256) namespace requests and `--max-subscriptions-per-session` (1024) SUBSCRIBEs; more are refused with EXCESSIVE_LOAD (INTERNAL_ERROR at d16). Its cache budget (`--cache-bytes`) never drops a subscribed track's live group, so live groups can exceed it by up to an eighth of it before the largest is dropped from the cache. See [aiomoqt-relay](#aiomoqt-relay).

## Contributing

Fork, branch, and open a pull request. For major changes, open an issue first.

## Resources

- [MoQT Specification](https://moq-wg.github.io/moq-transport/draft-ietf-moq-transport.html)
- [Media Over QUIC Working Group](https://datatracker.ietf.org/wg/moq/about/)
- [MoQ Interop Runner](https://github.com/englishm/moq-interop-runner)
- [OpenMOQ](https://openmoq.org/) — [github.com/openmoq](https://github.com/openmoq): the [moqx](https://github.com/openmoq/moqx) relay, and org mirrors of [aiomoqt](https://github.com/openmoq/aiomoqt) and [aiopquic](https://github.com/openmoq/aiopquic)
- [moq2ts](https://github.com/openmoq/moq2ts): MSFTS publisher and receiver (draft-gregoire-moq-msfts)
- [`aiomoqt` GitHub Repository](https://github.com/gmarzot/aiomoqt)

---

## Author

Giovanni Marzot — [gmarzot@marzresearch.net](mailto:gmarzot@marzresearch.net)

A [Marz Research](https://github.com/gmarzot) project.

## Acknowledgements

aiomoqt runs on [aiopquic](https://github.com/gmarzot/aiopquic), a Python/Cython binding to Christian Huitema's [picoquic](https://github.com/private-octopus/picoquic). We are grateful for his work and that of all the contributors to that project.

aiomoqt is actively tested and benchmarked on the [COSMOS](https://www.cosmos-lab.org/) testbed at Rutgers University's [WINLAB](https://www.winlab.rutgers.edu/). Our thanks to Marc Fiuczynski and Rich Martin of Rutgers WINLAB for their collaboration and for the use of the lab, which has helped the project a great deal.

It is also tested and benchmarked on Oracle Cloud Infrastructure (OCI) and Amazon Web Services (AWS).

This project takes inspiration from, and has benefited from the great work done by the [OpenMOQ](https://openmoq.org/) team ([github.com/openmoq](https://github.com/openmoq)), and the continued efforts of the MOQ IETF WG.

MPEG-TS carriage (MSFTS) follows [moq2ts](https://github.com/openmoq/moq2ts) (Apache-2.0), created by Paul Gregoire as the example publisher for draft-gregoire-moq-msfts. The catalog layout, the track and initData names, the media timeline track, the 348-packet objects and the two-relay publishing match its output, so the two interoperate. aiomoqt contains no moq2ts source code.
