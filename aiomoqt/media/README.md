# Media publishing

`aiomoqt.media` and the `pub_media` / `sub_media` tools publish and receive MSF broadcasts: a
catalog track plus audio and video tracks, packaged as LOC, CMAF or LOCMAF. This guide covers
what each source and option does; `python -m aiomoqt.tools.pub_media -h` lists every flag.

Examples use `$RELAY` for a relay URL. The scheme picks the transport: `moqt://host:port` is raw
QUIC, `https://host:port/path` (or bare `host:port`) is WebTransport.

## Sources

One source per run: `--mp4`, `--h264`, `--ts` and `--input` are exclusive. With none, the
broadcast is audio only, a synthesized tone. `--mp4` repeats for several video tracks; see
[Several video tracks](#several-video-tracks).

| Flag | Input | Video | Audio | Timing |
|---|---|---|---|---|
| `--mp4 FILE` | mp4 file | H.264, H.265, AV1 | the file's AAC or Opus; tone with `--tone` | sample tables, edit list honoured |
| `--h264 FILE\|-` | live H.264 Annex B (ffmpeg, OBS) | H.264 | tone; none with `--no-audio` | stamped on arrival |
| `--ts FILE\|-\|udp://[@][HOST]:PORT` | live MPEG-TS | H.264, H.265, every stream | AAC (ADTS), Opus: the first stream | PES timestamps |
| `--input URL` | HLS, DASH, anything else FFmpeg opens | H.264, H.265, AV1 | AAC, Opus | paced to the source timestamps |
| none | | | pcm-s16 tone at `--freq` Hz (440) | generated |

- **mp4.** Samples pass through with no decode or re-encode. Encoder priming (AAC, Opus pre-skip)
  is not sent and an empty edit delays its track; an unsupported edit list is ignored with a
  WARNING. `--loop` repeats the clip for the whole duration, every track on one period (the
  presented duration), so audio and video do not drift apart pass by pass.
- **MPEG-TS.** One pipe carries every track with the encoder's own timing. The stream head (PMT,
  codec configs) is read before any relay session opens, so start the encoder first. Make the
  muxer flush per frame, or ffmpeg packs about 300 ms of audio into one PES:
  `-f mpegts -pes_payload_size 0 -omit_video_pes_length 0 -muxdelay 0 -flush_packets 1`.
- **`--input`.** Needs PyAV: `pip install 'aiomoqt[media]'`. Publishes CMAF or LOCMAF only.
  `--rendition best` (default) takes the top video rendition; `all` takes every rendition as one
  catalog alternate group (experimental: renditions are fetched in turn, so large ladders fall
  behind real time). HLS and DASH manifests are parsed here, not by FFmpeg; PyAV reads the
  segments. Each segment is one group, numbered by the segment (the HLS media sequence), so equal
  groups of the renditions align.
  - HLS: master and media playlists, VOD, EVENT and live (started three target durations from
    the end, reloaded as RFC 8216 says), MPEG-TS and fMP4 segments, byte ranges. Audio is the
    variant's default audio rendition, else the audio muxed in it. An EXT-X-MAP change plays on
    when the codec config and timescale stay the same, else ends the track with a WARNING.
    Low-latency playlists are read as plain HLS; subtitles are ignored. Refused: encrypted
    segments, packed audio (ID3 or ADTS) segments.
  - DASH: SegmentTemplate with `$Number$` or `$Time$`, SegmentList, static and dynamic MPDs,
    UTCTiming. Periods are followed in turn on one timeline, group numbers running on; a Period
    with another codec config or timescale ends its track with a WARNING. Not supported:
    SegmentBase, encrypted DASH.
  - Discontinuities are re-based: every track runs on where it stopped, and the new content keeps
    its audio/video offset. For HLS, at each EXT-X-DISCONTINUITY; on any input, where timestamps
    go back or ahead by more than 1 s.

Short GOPs and no B-frames keep join latency low: `-g <2×fps> -sc_threshold 0 -bf 0`.

## Packaging

Catalogs are draft-ietf-moq-msf-02 (`"version": "draft-02"`); `--msf-version draft-01` publishes
msf-01 for players that read only that. Subscribers read both.

`--packaging loc|cmaf|locmaf`; default `loc`, `cmaf` with `--input`. `cmaf` and `locmaf` need
`--mp4` or `--input`.

- **loc** (draft-ietf-moq-loc-04): one object per frame, metadata and timestamps in object
  properties. The decoder config rides the catalog `initDataList` and each group's first object.
- **cmaf** (draft-ietf-moq-cmsf): each object is one CMAF chunk, a moof+mdat holding one sample.
  Groups start at key frames. The CMAF header (ftyp+moov) rides the catalog `initDataList`.
- **locmaf** (draft-einarsson-moq-locmaf-02, version 0.4, `packagingMetadata: "version=0.4"`):
  the same chunks with the moof sent as a compact header, a delta of the previous one in the
  group. Receivers rebuild the CMAF chunk byte for byte. `--locmaf-version 0.3` publishes
  locmaf-01 (`locmafVersion: "0.3"`); subscribers read both.
- **mpeg2ts** (draft-gregoire-moq-msfts-02, MSFTS), `--ts ... --msfts`: the TS packets
  themselves, unmodified, as one track named from the PAT (`program-<number>`, or `mux` for a
  multi-program stream; `-T NAME` prefixes it), `--msfts-packets` (7) to an object, sent once full
  or 5 ms after an object's first packet; above 7, plus N packets' time at the measured mux rate
  and the longest recent gap between arrivals, so a steady or frame-paced feed fills objects of
  moq2ts's 348 packets. Groups start at the first program's random
  access points, led by the PSI right before them; the PAT and PMT ride the catalog
  `initDataList`. The catalog matches moq2ts `--unmodified`, with an MSF media timeline track,
  `<name>.timeline`: a record per group at its first packet's arrival on the wall clock, 300 s
  kept. `--timestamp-mapping` adds draft-frindell timing: TIMESCALE 90 kHz, TIMESTAMP_MAPPING
  anchored at the track's start, and on every object an OBJECT_TIMESTAMP, its first packet's PCR
  time on the ingest wall clock. A PSI change to a field the track declares (program number, or
  one program against several) ends the track and publishes the next alone in a new catalog; it
  starts at the next random access point, like a live start, its group IDs going on from the
  last, and waits up to 2 s for its first subscriber.

LOC options for receivers that need something different:

| Flag | Effect |
|---|---|
| `--init-data catalog\|track\|object` | Decoder config in the catalog only, as a Track Property, or on each group's first object (default: catalog and object) |
| `--annexb` | H.264/H.265 as Annex B, parameter sets in every key frame, codec `avc3`/`hev1` |
| `--no-catalog` | No catalog track, for receivers that configure from the media; implies `--annexb` |
| `--loc-codecstring` | Every object carries its codec string and, on video, frame marking: players without a catalog |
| `--loc-timescale TICKS` | Timestamps as media time with TIMESCALE, instead of wall-clock µs |
| `--loc01-compat` | Timestamps also under loc-01's property ID |

## Groups, objects and streams

- **Video:** one group per key frame, object 0 the key frame. `--video-subgroups group`
  (default) sends each group on one subgroup stream; `object` opens a stream per object.
- **Audio:** `--audio-frames-per-group N`, 1-100 (default 10; about 1 s with locmaf). With CMAF and
  LOCMAF a group is one fragment of N one-frame chunks. `--audio-subgroups` works as for video.
- **Datagrams:** `-D` sends audio as object datagrams, one frame per group by default.
- **MSFTS subgroups (experimental):** `--msfts-subgroup-ms MS` (with `--msfts`; default 0, one
  subgroup per group) starts a new subgroup, on its own stream, every MS of PCR time within a
  group, so a delivery timeout or reset loses that subgroup, not the rest of the group. Avoid a
  few ms together with a delivery timeout: after an outage, delivery may not resume.
- **Restrictions:** locmaf needs per-group streams, so it takes neither `object` mode nor `-D`.
  `--input` takes none of these options.

## Catalog

The catalog (draft-ietf-moq-msf) is a track named `catalog`. Object 0 of a catalog group is a
complete catalog.

- `--catalog-interval SECONDS` re-sends the full catalog as a new group so later viewers can join
  (default 1; 0 sends it once at start).
- `--target-latency MS` sets `targetLatency`, from which players size their playout buffer.
- `--catalog-bitrate BPS` and `--catalog-audio-bitrate BPS` set the advertised bitrates. Default:
  the mp4's mean; `--ts` measures it and leaves it out until measured. Repeat `--catalog-bitrate`
  for each video track, in order.

## Several video tracks

`--mp4` given several times, or an MPEG-TS with several video streams, publishes one broadcast
with video tracks `video`, `video_1`, `video_2`, … in order. The first mp4 gives the audio, the
others add video only. With `--ts`, every H.264/H.265 stream in the PMT is a track, in PMT order;
audio is the first audio stream.

- `--video-alt one|each`: one catalog altGroup for all video tracks, an ABR ladder (default), or
  one per track, for views. A single video track has no altGroup.
- `--video-label TEXT` and `--catalog-bitrate BPS`, repeated, set each video track's catalog
  `label` and `bitrate` in track order; fewer values than tracks is fine.
- **Alignment.** Under `--timestamp-mapping`, tracks on the same frame duration and GOP length
  in seconds (timescales may differ) carry the same group and object IDs for one capture time.
  pub_media refuses video tracks that differ. Encode renditions from one source on a fixed
  GOP: `-g 60 -keyint_min 60 -sc_threshold 0 -bf 0`. `--ts-cadence` applies to every stream.
- **Loops.** With `--loop` every track loops on the shortest clip's duration; longer clips are
  trimmed to it with a WARNING.
- The run's start and `--start-at` follow the first video track. With cmaf or locmaf each track
  has its own CMAF header (`v0`, `v1`, …).
- `--video-alt` and `--video-label` take `--mp4` or `--ts` only.

## Timing

LOC objects carry their capture time in wall-clock µs; CMAF chunks carry decode time in the
track timescale. `--timestamp-mapping` adds draft-frindell-moq-timestamp timing:

- **Mapping.** TIMESCALE and TIMESTAMP_MAPPING are sent as Track Properties, anchored at the Unix
  epoch: Base Group and Base Timestamp 0, Group ID = capture ticks ÷ Group Multiplier. A
  restarted publisher sends the same properties and continues the same group numbering.
- **Start.** The run starts on the next video group boundary; audio starts on its nearest frame
  boundary at or after it.
- **Per-object timestamps.** OBJECT_TIMESTAMP goes only on a frame off schedule. Sources without a
  fixed cadence (live inputs without `--ts-cadence`, irregular key frames) send it on every object.
- **CMAF.** The first CMAF or LOCMAF object of each group carries a prft box.
- **Loops.** With `--loop`, the period is trimmed to a multiple of the video group and audio frame
  durations, with a WARNING, so seams need no OBJECT_TIMESTAMP.

Two options refine it:

- **`--ts-cadence fps=N[/D],gop=M`** (with `--ts`) declares the stream's fixed cadence. It implies
  `--timestamp-mapping` at TIMESCALE 1000 × fps (N for N/D) and gives the catalog its framerate. Output is held
  until each stamp comes due, which adds up to one GOP of delay at start.
- **`--start-at USEC`** (with `--timestamp-mapping` and `--mp4` or `--ts`) starts the run at that
  instant, µs since the epoch. It must be a group boundary in the future: allow a few seconds for
  the relay sessions (and, with `--ts`, the stream head) to come up.

`--no-pace` sends as fast as the transport accepts instead of pacing to the timestamps.

## Announcing, delivery and ending

- **Announcing:** a PUBLISH per track by default. `--pub-ns` sends PUBLISH_NAMESPACE only, and the
  relay forwards each SUBSCRIBE; `--pub-both` sends both.
- **Forwarding:** `--forward 0|1` sets the initial Forward State in PUBLISH: with 0, the default
  (1 with `--msfts`), nothing is sent until a subscriber asks.
- **Several relays:** list several URLs to send the same broadcast to each, from one process on
  one timeline. Relays on different drafts need a `--draft` they all accept.
- **Reconnects:** `--reconnect` redials a lost relay 1, 2, 4 … s apart (at most 30 s) and publishes
  to it again; the media timeline runs on meanwhile. A relay GOAWAY redials at once: the New
  Session URI if it gives one, over the transport in use and then over the other, then the URL given.
  `--goaway-follow any|none|HOST[,HOST...]` limits the hosts a GOAWAY may send it to (default
  `any`); a host not allowed is declined, and the tool redials its own relay.
- **Restarts:** `--initial-group-id N` sets the first Group ID of every media track and its media
  timeline, so a restarted publisher numbers on above the groups a relay still holds (not with
  `--timestamp-mapping`, except with `--msfts`).
- **FETCH:** `--fetch-history BYTES` keeps recent objects per track to answer FETCH (default 0
  refuses FETCH).
- **Ending:** at the end of `-t` (default 0, no limit), at the end of the source, or on
  SIGINT/SIGTERM, a closing catalog (`isComplete`) goes out, then each track sends End of Track,
  then PUBLISH_DONE, then PUBLISH_NAMESPACE_DONE for an announced namespace.
- **Keepalive:** `--keepalive SECONDS` (default 10) keeps a quiet connection, such as one waiting at
  forward 0, from timing out.

Transport options are shared with the other tools: `--draft`, `-k`, `--cc-algo`, `--cc-options`,
`--fc-window`, the send budgets, `--compat`, `--log-level` and `--log`.

## Automation

- **Event stream:** `--stats-json` writes one `@mtt <json>` line per event to stdout and moves
  human output to stderr. Events:
  - `ready`, once the relays are up;
  - `anchor`, with `--timestamp-mapping`: `start_us`, and each track's `timescale`,
    `group_multiplier` and `object_multiplier`;
  - `stats`, every `--stats` seconds;
  - `endpoint_lost` and `endpoint_up`;
  - `done`.
- **Player links:** `--player-base URL` (or `$AIOMOQT_PLAYER_URL`) prints a ready-to-paste player
  URL per relay at start.
- **Exit status:** 0 when the duration ends or on a signal; 2 usage error; 64 an object does not
  fit a datagram; 69 no relay reachable, or every relay lost; 70 internal error, including an
  unreadable source.

## Analytics

`pub_media --analytics` asks subscribers for Metric Reports (draft-marzot-moq-client-analytics, JSON
`draft-00`) with a catalog `publishTracks` entry, and reports its own on each relay session: one
report per group on the analytics track, Group ID the report's `generatedAt` (kept increasing),
object 0, publisher priority 255, held while the relay holds Forward State 0. Each reporter has a
random 16-hex-digit id for the run (in `pub_media`, one per relay URL), filled in for
`%reporterId%`; a member not measured as the draft defines it is left out, never zero. Reporting
is opt-in: nothing is sent unless the flags ask for it.

| Flag | Effect |
|---|---|
| `--analytics-namespace TEMPLATE` | Track namespace; `{ns}` is `-N`, `%reporterId%` required (default `{ns}/analytics/%reporterId%`) |
| `--analytics-track NAME` | Track name (default `analytics`) |
| `--analytics-interval SECONDS` | Time between reports (default 2); 0.5 or more suits most players |
| `--analytics-sets LIST` | The sets subscribers are asked for; each sends those it has (default every client set: `session,requests,transport,outbound-track,inbound-track,subscription,media-source,inbound-media,playback,environment`) |
| `--analytics-collector URI` | Subscribers report to URI (the entry's `connectionURI`) instead of on their own session |

Any of them turns `--analytics` on. `pub_media` reports `session`, `transport` (picoquic path
stats, as `.session/metrics`), `requests` (the session's requests by kind and direction), and per
media track `outbound-track` and `media-source`. `sub_media --analytics auto` follows each
analytics entry of the catalog (a catalog that asks does not turn reporting on; the default is
`off`), one track per entry, each numbering its own reports, all under the run's reporter id: the
entry's interval (at least 500 ms), only the sets listed, `session`, `transport`, `requests`
(those of the media session), and per track `inbound-track`, `subscription` and `inbound-media`.
A `connectionURI` gets a session of its own when it names the relay's host, or a host
`--analytics-allow HOST` names (`*` for any), presenting `authInfo.cat` as its CAT (`base64:` and
`hex:` decode, as token files do). Moved by its relay's GOAWAY, `sub_media` reports on the new
session as the same reporter, `sequence` going on; so does `pub_media --reconnect`.

A collection point can move one analytics track (draft-marzot-moq-client-analytics, "Redirecting
Analytics"): a REQUEST_ERROR with a Redirect to its PUBLISH, or a GOAWAY on its request stream.
Either tool goes on where it names, as the same reporter, `sequence` going on, after PUBLISH_DONE
on the old track when it had been taken: on the same session when it names no URI (a GOAWAY then
PUBLISHes the track again), else on a session to that URI, which either tool dials when it is on
the relay's host or `--analytics-allow HOST` names it (`*` for any; both tools take the flag). A
move to another URI is followed only on a session that verified the server's certificate: with
`-k` there is one INFO line, and a GOAWAY'd track goes on where it is while a redirected one
stops. `--ca-file FILE`, on both tools, verifies servers against that CA instead of the system's.
A Redirect to the same session and track name is a refusal, and a reporter moved four times in a
row without being taken stops. A plain refusal ends that track. A catalog's own `connectionURI`
is followed with or without verification, within `--analytics-allow`.

Set ids are the set type and a key, `:`-joined. N counts the reporter's sessions from 1, the same
on its `--session-analytics` reports: `session:N`,
`transport:N` (`transport:N:2` on once picoquic starts its counters over on a new path),
`requests:N:KIND:DIRECTION`, `inbound-track:N:NAME`, `inbound-media:N:NAME`,
`outbound-track:N:NAME`, `media-source:N:NAME`, `subscription:N:REQUEST_ID`, and `playback:1` for
the run. Counters count from when their set starts, `requests` from the session's start. `session` carries `role`, `setupTime` (from the connection's start), `startedAt`, `goawayCount` and, when the server's SETUP gave one, `sessionUid`; the sets of a
track carry its `namespace` and `trackName`. `session` is `draining` once the relay's GOAWAY has
arrived and, with `--session-analytics`, carries the relay's reporter id as `peerReporterId`, and
the `sessionUid` of the relay's reports when SETUP had none. A path's `transport` set ends, once more
with its last values, when picoquic starts a new path.

Before the tool closes a session, at the end of the run or leaving it after GOAWAY, its last report
is a final one: every set but `playback` `ended`, the `session` set `closed` with the close's
`errorCode` and `reason`, a subscription still open `done`; then PUBLISH_DONE. A session the relay
closes gets none.

`pub_media` sends an `outbound-track` set for every track it publishes, its counts zero while nobody
takes it; the catalog's has `subscriptions` and no counts, as its objects go past the counted
deliveries. `outbound-track` has `deliveryMode`, `priority` (the publisher priority, left out once objects
went at more than one), `groupsSent`, `objectsDropped` (shed by the send lane or past the delivery
timeout), `streamsReset` (streams the publisher reset, not those answering the relay's
STOP_SENDING), `objectsSentByPriority` and `objectsDroppedByPriority` (each subscription's objects
go at one publisher priority), `subscriptions` (requests of the session being served) and
`largestLocation`. `sub_media`'s `subscription` has `paused`, `priority` and `groupOrder` in effect
(`sub_media` sends no REQUEST_UPDATE), `responseTime` (none for a subscription taken from a PUBLISH),
`firstObjectTime` and `totalPauseTime`; once its subscription has ended, its set is sent once more
with `ended`, and with `errorCode` and `reason` when a PUBLISH_DONE ended it. `pub_media` sends a
`subscription` set per request of the session for one of its tracks, the relay's SUBSCRIBE or its
own PUBLISH (`pending` until answered): `paused`, `priority` and `groupOrder` in effect,
`responseTime` from its PUBLISH to the answer, and `totalPauseTime` since the request was
established; once the request has ended, its set is sent once more with `ended`, with the
`errorCode` and `reason` of the PUBLISH_DONE it sent or of the refusal of its PUBLISH. It has no
`firstObjectTime`.

`inbound-track` counts distinct objects; an object received again counts only in `duplicateCount`,
which is left out once the tracks come through relay feeds (`--ha`, `-Q`/`-W`, `--repair` on one
relay, or after a GOAWAY move), whose merge drops copies unseen. Its `deliveryMode` is as each
group's first object came.
`streamsReset` counts the subgroup streams the publisher reset, and `groupsCompleted` the groups
whose end came on subgroup streams that each began at their subgroup's first object (FIRST_OBJECT,
draft 18 on) and ended with a FIN; both are left out through relay feeds, and `groupsCompleted`
for a track with objects in datagrams. For an mpeg2ts track `objectsLost` counts the objects the in-order output passed over that
the packaging shows exist, and `objectsLate` those of them that arrived after; a track subscribed
again under its name goes on counting in the same set. With `--repair`, `subscription` has
`repairRequestCount`, except through relay feeds, whose FETCHes are counted per track.

By default only what aiomoqt measures is reported. `--simulate-player`, on either tool, adds values
modelled from object counts, the catalog and the PCR playout model, and marks the report with
`net.marzresearch.aiomoqt.simulated: true` in `reporter`: frames, key frames, frame rate and frame
size on `media-source` and `inbound-media`, PCR jitter on `inbound-media`, and a `playback` set: for
an mpeg2ts track played out with `--ts-playout`, its output breaks as `stallCount` and
`totalStallTime`; for LOC, CMAF and LOCMAF tracks, the `--analyze` playout model run on the video
track, else the audio (state, startup time, buffer, deadline, stalls, objects not rendered), with
`framesDecoded` on that video's `inbound-media`.

Members the draft does not define carry the prefix `net.marzresearch.aiomoqt.`: on `inbound-track`
`objectsRepaired` and `objectsRepairedLate` (with `--repair`); on `playback` `rebuffers` (re-syncs)
and `packetsLate` (TS packets past their PCR time).

`--session-analytics`, on either tool, serves the same sets, without `--simulate-player` values, on
the session's `.session/analytics` track (d18+, off by default) and answers aiomoqt-relay's request
for them (`--collect-session-analytics`): see [docs/session-analytics.md](../../docs/session-analytics.md#a-clients-own-track).
It does not depend on the catalog and works beside `--analytics`. With
`--session-analytics-request LIST` and `--session-analytics-request-interval SECONDS` its reports carry
a `reportRequest` for those of the relay's metric sets, at most that often; it reaches a relay
that takes the tool's reports (aiomoqt-relay `--collect-session-analytics`). When the relay's
request names a collection point (`connectionURI`), the tool reports there instead, on a verified
session only (not with `-k`) and where `--analytics-allow` permits: see
[docs/session-analytics.md](../../docs/session-analytics.md#reports-at-a-collection-point).

## Recipes

```bash
# Loop a clip with epoch-anchored timing until stopped
python -m aiomoqt.tools.pub_media $RELAY -N demo/clock --mp4 clip.mp4 --loop --timestamp-mapping -t 0

# The same clip as CMAF
python -m aiomoqt.tools.pub_media $RELAY -N demo/cmaf --mp4 clip.mp4 --loop --packaging cmaf -t 0

# Start at a chosen instant: a 30 fps clip with a key frame every 60 frames has 2 s groups
python -m aiomoqt.tools.pub_media $RELAY -N demo/clock --mp4 clip.mp4 --loop --timestamp-mapping -t 0 --start-at $(( ($(date +%s) / 2 + 3) * 2000000 ))

# Live SRT or OBS feed over MPEG-TS on a fixed cadence (needs aiomoqt[srt])
python -m aiomoqt.tools.pub_media $RELAY -N live/obs --ts 'srt://0.0.0.0:9000?mode=listener' --ts-cadence fps=30,gop=60 -t 0

# Re-publish HLS, or a DASH ladder as one alternate group
python -m aiomoqt.tools.pub_media $RELAY -N vod --input https://cdn.example/master.m3u8 -t 3600
python -m aiomoqt.tools.pub_media $RELAY -N abr --input https://cdn.example/live.mpd --rendition all -t 0

# One broadcast on two relays, the same group and object IDs on both (the catalog's too),
# redialing either if it drops
python -m aiomoqt.tools.pub_media moqt://relay-a:4433 moqt://relay-b:4433 -N demo/live --mp4 clip.mp4 --loop --reconnect -t 0

# An ABR ladder: renditions of one source, one altGroup, the same group and object IDs
python -m aiomoqt.tools.pub_media $RELAY -N demo/abr --mp4 720.mp4 --mp4 480.mp4 --mp4 240.mp4 --video-label 720p --video-label 480p --video-label 240p --loop --timestamp-mapping -t 0

# Two camera views on one MPEG-TS pipe, an altGroup each
ffmpeg -i 'srt://0.0.0.0:9000?mode=listener' -map 0:v:0 -map 0:v:1 -map 0:a:0 -c copy -f mpegts -pes_payload_size 0 -omit_video_pes_length 0 -muxdelay 0 -flush_packets 1 - | python -m aiomoqt.tools.pub_media $RELAY -N live/views --ts - --ts-cadence fps=30,gop=60 --video-alt each --video-label wide --video-label close -t 0

# For a player without a catalog
python -m aiomoqt.tools.pub_media $RELAY -N demo/bare --mp4 clip.mp4 --loop --no-catalog --loc-codecstring
```

## ABR ladder

`abr_ingest` sits in front of a relay. The source publisher dials it, and it publishes the source
unchanged plus an H.264 or AV1 ladder of its video, under the same namespace with one catalog. It needs
[cymedia](https://github.com/gmarzot/cymedia), an optional extra that builds against the system's
FFmpeg development files: `uv pip install 'aiomoqt[abr]'`.

```bash
python -m aiomoqt.tools.abr_ingest -Q -p 4443 -N live/x $RELAY
python -m aiomoqt.tools.pub_media moqt://localhost:4443 -k --pub-ns -N live/x --mp4 clip.mp4 --loop -t 0
```

- **Source.** LOC, announced with PUBLISH_NAMESPACE (`pub_media --pub-ns`). `--source URL`
  subscribes it from a relay instead, waiting up to the setup timeout (`-t`, else 30 s) for it to
  be published; publishing back to that relay needs another namespace, `--out-ns`. The video track (`-T`, default the catalog's first) must be H.264. Every LOC track
  passes through unchanged.
- **Rungs.** `--rung WxH:BPS`, repeated. By default, those of 1440p, 1080p, 720p, 540p, 360p and
  180p (13.5, 6.75, 3.75, 2.25, 0.9 and 0.3 Mbps) below the source height. Rung tracks are named
  `video_<height>p` and join the source video's catalog altGroup.
- **IDs.** Each rung keeps the source's group and object IDs and timestamps, with a key frame at
  each group start. A rung that falls behind ends that group early and resumes at the next group
  start, so a group never has a hole in it. Equally numbered groups line up across the source
  video and its rungs, so a player, or a stitcher building one track from several rungs, can
  switch at any group start; each rung has its own init data in the catalog. With
  `--packaging cmaf`, tfdt follows the source timestamps on every track (audio to within half a
  frame), and a frame at or behind its track's last tfdt is dropped.
- **Profiles.** `--profile nvenc` (NVDEC, `scale_cuda`, NVENC; default), `videotoolbox` (macOS,
  H.264 only) or `cpu` (software).
- **Codec.** `--codec h264` (default) or `av1`: `av1_nvenc` on `nvenc`, libaom in realtime mode
  on `cpu`. AV1 rungs carry an av1C in the catalog and a sequence header on each key frame.
  The source passes through as H.264.
- **Track Properties** pass through, timing ones to the rungs as well.
- **Packaging.** `--packaging cmaf` publishes every output track as CMSF: one CMAF chunk per object, led by a `prft` with the capture time, the CMAF header in the catalog `initDataList`. Tracks whose codec no header covers (H.264, H.265, AV1, AAC and Opus do) are left out.
- **Several outputs.** `--output NS[,packaging=loc|cmaf][,codec=h264|av1][,rung=WxH:BPS]...`,
  repeated, publishes each namespace with its own catalog from one source subscription and one
  decode: for instance an H.264 CMAF ladder for one player and an AV1 LOC one for another. Fields
  left out take `--packaging`, `--codec` and `--rung`; rungs of one size, rate and codec share an
  encoder. A source group dropped at the decoder is missing from every output.
- **Report.** Every `-i` seconds, per output track: frames, frames skipped while no subscriber
  took the track (`idle`), drops, and the delay from a source frame's arrival to its hand-off to
  the output track; rungs also show the encoder's share. `--no-ladder` passes the source
  through, to measure the hand-off alone.
- **Limits.** Publishing starts once the first source group is encoded, so the catalog is
  complete from its first object. LOC H.264 sources only. Source catalog updates and
  reconnects are not carried.

## Receiving

`sub_media` reads the catalog, subscribes every media track it describes, and writes playable
files to `--out` (default `./media-out`):
- `video.h264` (Annex B), or `<name>.h264` per track when there are several;
- `audio.aac` (ADTS) for AAC audio, as from an mp4 or MPEG-TS source, or `audio.wav` for pcm-s16
  (the tone);
- `<role>.mp4` for CMAF and LOCMAF tracks;
- `<name>.ts` for an mpeg2ts track, its packets in Group and Object order; with `--ts-out`, a
  catalog that replaces the track is followed into the next one.

`-t N` stops a run that writes files N + 5 s after its tracks are subscribed; `--analyze` and
the mpeg2ts outputs stop at N.

Its other options:

| Flag | Effect |
|---|---|
| `--pipe video\|audio` | Streams one track to stdout for a player |
| `--ts-out udp://HOST:PORT\|FILE\|-` | Writes the mpeg2ts track's packets as its objects arrive, seven to a UDP datagram; LOC tracks are refused |
| `--ts-playout MS` | With `--ts-out`: each packet at first live PCR arrival + MS + (PCR − that PCR) / 27 MHz; for the first 2 to 10 s that moves forward as live data the join held up catches up, or back (a re-buffer) if live stays later than MS, and late packets go out at once; after that a late one is dropped, or with `--ts-late emit` sent at once; a pause or missing media of `--break-ms` (200) is an output break |
| `--analyze` on an mpeg2ts track | JSON lines per `-i` interval, each followed by the summary so far, and the run's summary: TS packets, CC errors per PID, PCR interval and jitter, delay variation and the cushion for no late packet, late packets and breaks at the `--ts-playout` buffer and at 100–1000 ms, object loss, track switches, and delay from the publisher's wall clock (draft-frindell timing when the track declares it, else the media timeline track; the clocks must agree) |
| `--arrival-log FILE` | A JSON line per PCR: `pcr`, `arrival_ns`, `release_ns` |
| `--frame-log FILE` | A JSON line per LOC frame: track, group, object, key, size, `sha1` of the payload, `arrival_ns` |
| `--inspect N` | Prints wire detail for each track's first N frames |
| `--show-catalog` | Prints the catalog and every update |
| `--analyze` | Measures delivery instead of writing files: latency, jitter, loss and reorder, group integrity, a playout model; `--report` writes them as CSV |
| `--discover` | Finds the broadcast under a namespace prefix |
| `--timestamp-errors cancel\|report` | Sets what a malformed timestamp property does |
| `--analytics auto\|off`, `--simulate-player` | Metric Reports as the catalog asks, with `auto` only (default `off`), see [Analytics](#analytics) |
| `--session-analytics` | Metric Reports on the session's `.session/analytics`, as the relay asks for them, see [Analytics](#analytics) |
| `--session-analytics-request LIST`, `--session-analytics-request-interval SECONDS` | With `--session-analytics`: ask the relay for these of its metric sets, at most every SECONDS (on `pub_media` too) |
| `--analytics-allow HOST` | A collection point host reports may go to besides the relay's own (on `pub_media` too), see [Analytics](#analytics) |
| `--ca-file FILE` | Verify the servers it dials against this CA instead of the system's (on `pub_media` too) |

```bash
python -m aiomoqt.tools.sub_media $RELAY -N demo/live --analyze -t 60 -i 5 --report run.csv
```

### Deadlines, repair and redundancy

| Flag | Effect |
|---|---|
| `--delivery-timeout MS` | Sends OBJECT_ and SUBGROUP_DELIVERY_TIMEOUT in every media track SUBSCRIBE: the publisher resets a subgroup MS late instead of delivering it (default 0, none) |
| `--playout-deadline MS` | Receiver playout deadline: each mpeg2ts object, and each LOC object held behind a repair, is due its media time plus MS; a gap is skipped once an object behind it is due (default: `--delivery-timeout`; 0: a gap waits 0.5 s) |
| `--repair MS` | FETCHes the Objects the subscription will not deliver (the rest of a group whose stream was reset other than by `--delivery-timeout`, groups skipped over) while they can still arrive before the output passes them: one subscriber priority below live, only while the time left exceeds the session's smoothed RTT, each FETCH for up to MS; the publisher needs `--fetch-history`. It covers an mpeg2ts track, and LOC, CMAF and LOCMAF tracks with `--ha`, with `-Q`/`-W`, or through one relay when no mpeg2ts track is subscribed. On one relay those tracks then come through a relay feed, as with `--ha`; `--on-done resubscribe` there subscribes a track again 0.5 s after each TOO_FAR_BEHIND, and the groups it skipped are repaired as above |
| `--on-done stop\|resubscribe` | What a track does when the relay ends it with TOO_FAR_BEHIND: `stop` (default) leaves it ended; `resubscribe` subscribes it again at the live edge, at once, then 1, 2, 4 … 30 s apart while it keeps being ended, and the gap counts as lost. `resubscribe` takes one relay URL: not with `--ha` or `-Q`/`-W`, and a track taken with `--fec` stays ended |
| `URL URL … --ha merge\|failover` | Several relays carrying the broadcast, received as one: its mpeg2ts track, or its LOC, CMAF and LOCMAF tracks. `merge` subscribes through every relay and keeps the first copy of each Object; `failover` subscribes through one, keeps the others standing by in the order given, and on losing it switches and FETCHes what it missed (`--repair` defaults to 2000 ms here). A lost relay is re-dialed and rejoins; `--keepalive` defaults to 10 s |

FEC (experimental, draft-ramadan-moq-fec-core-01, object carriage): `pub_media --msfts
--fec-repair M --fec-block N` sends M Reed-Solomon repair objects per block of N objects (default
16; a block also closes 100 ms after it opens) as datagrams on `<name>/repair`, listed in the
catalog. `sub_media --fec` takes them and rebuilds up to M lost objects per block before the output
passes them; not with `--ha` or `-Q`/`-W`.

When the relay sends GOAWAY the run goes on at the New Session URI, whatever its scheme. It keeps the
transport in use (raw QUIC or WebTransport) and tries the other only if that fails, then its own URL;
it ends if none has answered 10 s after the old session closed. The old relay delivers until the new
one does, so nothing is lost or repeated when both carry the broadcast with the same Group and Object
IDs. A run with `--fec` ends with its session.

## Library

| Module | Provides |
|---|---|
| `media/broadcast.py` | `MediaPublisher`: a catalog plus media tracks on one session. `MediaSubscriber`: reads the catalog and subscribes its tracks |
| `media/catalog.py` | MSF catalog model: `Catalog`, `CatalogTrack`, `InitData`; JSON round-trip that keeps unknown fields |
| `media/loc.py` | LOC packaging: `LocTrackPublisher`, `LocTrackSubscriber`, the property IDs |
| `media/cmaf.py` | CMAF init segments and moof+mdat chunks from mp4 sample tables |
| `media/locmaf.py` | LOCMAF headers: `LocmafTrackPublisher`, `LocmafTrackSubscriber` |
| `media/sources.py` | mp4 reader (H.264, H.265, AV1; AAC, Opus; edit lists), Annex-B helpers, the pcm tone |
| `media/mpegts.py` | MPEG-TS demux to access units and audio frames, keeping the PES timestamps |
| `media/dash.py` | MPD parsing and segment addressing |
| `media/ingest.py` | PyAV ingest: any FFmpeg input to per-track CMAF chunks |
| `media/abr.py` | `AbrLadder`: an H.264 LOC track to H.264 or AV1 rungs through cymedia, on the source's IDs; `ladder_catalog()` |
| `fanout.py` | `FanoutPublisher`: one broadcast on several relays |

The top-level [README](../../README.md#api) has a short publisher and subscriber example.

## Known limits

- Several video tracks come from repeated `--mp4`, one MPEG-TS or `--input --rendition all`;
  one audio track per run.
- `--rendition all` fetches renditions in turn; large ladders fall behind real time.
- Every `--catalog-interval` resend carries a new `generatedAt`, so a player that compares it sees
  a catalog update each interval.
- With `--ts`, `-t` ends up to about 100 ms past the duration, partway into a group.
