# Session analytics from aiomoqt-relay (experimental)

With `--session-analytics` (`session-analytics = true` in the `--config`
file; off by default), aiomoqt-relay serves each session that connects to
it a track with Metric Reports (draft-marzot-moq-client-analytics) about
that session only: what the relay measures and a client, above all one in
a browser, cannot.

- **Experimental.** Track name and members may change.
- **Provisional name.** Namespace `(".session",)`, track `analytics`
  (`aiomoqt.session_analytics.ANALYTICS_NAME`).
- **d18 and later.** At d16, with the flag off, and for any other
  `.session` name, the relay answers DOES_NOT_EXIST and the session goes on.
- **With `--auth-key`,** a token must permit SUBSCRIBE to the track, as to
  any other.

Subscribe as to any track, and skip the empty end-of-group objects:

    SubscribedTrack(session, ".session", "analytics", on_object=cb)

The relay never forwards the request, and the track is in neither its
cache, its discovery replies nor `status.json`.

## Settings

| Flag (`--config` key) | Default | |
|---|---|---|
| `--session-analytics-interval SEC` | 2 | Seconds between reports, at least 1 |
| `--session-analytics-sets minimal\|full` | minimal | What a report holds (below) |
| `--session-analytics-delivery stream\|datagram` | stream | `datagram`: a report that fits one QUIC datagram goes as one, others on a stream |

## Sending

One JSON report every `--session-analytics-interval`, only while the peer
is subscribed at Forward State 1. The second report comes up to one
interval later than that, so that sessions which subscribed together
spread out, and past 100 metric sets the interval grows in proportion. A
pause or a new subscription does not bring the next report forward.
Reports have publisher priority 255, and on streams are sent after media
whatever their subscriber priority. While one is still unsent, the next
is skipped.

On streams a subscription's reports are the objects of one open group on
one stream, Object IDs counting up from 0. A new group, on a new stream,
starts after a pause, a new subscription, a stopped or reset stream, or a
switch between datagrams and streams; its Group ID is the `generatedAt` of
its first report. A report sent as a datagram is a group of its own.

## Report

The reporter is `{"id": ..., "relay": true, "displayName": ...}`. Its id is
the relay's: that of its `--otlp` Metric Reports, else one made the same
way (instance name and 8 random hex digits) for the relay's run; its
`displayName` the instance name, as in those reports. Set ids carry the session's
number N, the one the relay's `--otlp` records and `sessions.json` use.
Members the relay cannot measure as defined are absent.

| Set | Members |
|---|---|
| `session:N` | `state` (`established`, or `draining` after GOAWAY), `sessionUid`, `startedAt`, `goawayCount` (GOAWAYs received), `peerReporterId` (with `--collect-session-analytics`, once the client's reports name it); with `transport:N` also `role` (`server`), `transportId`, `version`, `binding` |
| `transport:N`, full or asked for | `bytesSent`, `bytesReceived`, `packetsLost`, `latestRtt`, `minRtt`, `smoothedRtt`, `rttVar`, `congestionWindow`, `bytesInFlight`, `availableBitrate` (the pacing rate), `maxDatagramSize` (the path's send MTU in bytes of UDP payload, when aiopquic reports it) |
| `requests:N:KIND:DIRECTION`, full or asked for, one per request kind and direction the session has had | `kind` (`subscribe`, `fetch`, `publish`, `publish-namespace`, `subscribe-namespace`, `track-status`, `subscribe-tracks`), `direction` (`incoming`: the peer's), `sessionId`, `count`, `succeeded`, `failed`, `cancelled`, `active`, `responseTime`, `errorCodes` |
| `outbound-track:N:REQUEST_ID`, full or asked for, one per subscription the relay serves | `namespace` and `trackName` if UTF-8, `sessionId`; as in `--otlp` reports, `objectsSent`, `bytesSent`, `objectsDropped`, `streamsReset`, `groupsSent`, `deliveryMode`, `priority`, `subscriptions` (1, 0 in the final set) |
| `inbound-track:N:REQUEST_ID`, full or asked for, one per track the relay receives on the session | `namespace` and `trackName` if UTF-8, `sessionId`; as in `--otlp` reports, `objectsReceived`, `bytesReceived`, `groupsReceived`, `groupsCompleted`, `duplicateCount`, `streamsReset`, `deliveryMode`, `largestLocation` |
| `subscription:N:REQUEST_ID`, full or asked for, one per subscription the relay serves and one per subscription of its own on the session | `namespace` and `trackName` if UTF-8, `sessionId`, `trackId` (the set above), `requestId`, `state`, `paused`, `priority` and `groupOrder` in effect, `responseTime` (of a request the relay sent), `firstObjectTime`, `totalPauseTime`; one the relay serves, as in `--otlp` reports, `objectsSent`, `bytesSent`, `objectsDropped`, `objectsExpired`, `bytesDropped`, `bytesExpired` (their payload), `queuedObjects`, `queuedBytes`, `deliveryStallCount`, `totalDeliveryStallTime`, `deliveryStallThreshold`; one of its own, `repairRequestCount` |

- The transport counters are those of the connection's current path. On a
  new path they start over, under a new set id (`transport:N:2`).
- The transport figures are taken for each report, just before it is built;
  the set's `timestamp` is when picoquic took them. If they do not come
  within 20 ms, the report carries the last ones, with their own time.
- A subscription that ends while the session goes on is reported once
  more, with its track set, in the next report: `ended`, `state` `done`
  (an UNSUBSCRIBE, or PUBLISH_DONE TRACK_ENDED, SUBSCRIPTION_ENDED or
  GOING_AWAY) or `error`, and `errorCode` (the PUBLISH_DONE code as the
  session's draft numbers it) and `reason` when a PUBLISH_DONE ended it.
  The relay's own subscriptions get these when the client's PUBLISH_DONE
  ends them. Neither set is reported after that.
- The relay's own subscriptions are those feeding a track: its SUBSCRIBE
  to the client, or the client's PUBLISH. `totalPauseTime` of one counts
  the time the relay held it at Forward State 0; `firstObjectTime` and
  `responseTime` are there only for the relay's SUBSCRIBE.
- `firstObjectTime` of a subscription the relay serves is absent while
  its objects go as datagrams through a fanout.
- `objectsDropped` counts objects the relay shed or let expire before
  writing them to the transport, not those in a stream it reset later.
- `totalDeliveryStallTime` adds up each stall from the last progress to
  the lane check, every 2 s, that sees delivery resume, or to the
  subscription's end.
- `queuedObjects` and `queuedBytes` are what waits in the relay's send
  queue, without the object being written. `queuedBytes` is absent past
  1,000 queued items.
- Objects with a status, such as End of Group, count in `objectsDropped`
  and `queuedObjects`, not in `objectsSent`.
- A request counts once in `succeeded`, `failed` or `cancelled`; until
  then, and if the session closes first, it is `active`. `failed` is a
  REQUEST_ERROR, counted in `errorCodes` by its code, or a request its
  receiver ended without a reply; `cancelled`, one its sender ended first.
  `responseTime` buckets, in seconds, end at 0.01, 0.025, 0.05, 0.1, 0.25,
  0.5, 1, 2.5 and 5. REQUEST_UPDATE is not counted, nor the relay's own
  SUBSCRIBE to a client's `.session` track.
- `packetsSent` and `packetsReceived` are aiopquic's packet counts for
  the whole connection, absent before aiopquic 0.8.0rc7; a coalesced
  handshake datagram counts once when sent, so the two differ by a few.
  `bytesDropped` is absent, as the relay's count includes overhead.

`sessionUid` is the random 64-bit integer the relay makes for each session
and sends in its SETUP (an even-type Setup Option, SESSION_UID, provisional
type 0xA11C1C; `session.session_uid` on the client), as 16 lowercase
hexadecimal digits. `--status-dir`'s private `sessions.json` has it too, as
`session_uid`, so that a collector can join a client's reports with the
relay's record of the session. Keep it out of logs and public files.

## Report requests

With `--collect-session-analytics` too (see `docs/otlp.md`), the relay
follows the `reportRequest` in a client's reports on its own track
(draft-marzot-moq-client-analytics, "Report Requests"), for that session:

- `metricSets`: the `session` set, and of `transport`, `requests`,
  `outbound-track`, `inbound-track` and `subscription` those named; other
  names are ignored. Without it, as `--session-analytics-sets` sets.
- `reportInterval` (ms): used when longer than
  `--session-analytics-interval`, never when shorter.
- `deltaReports` is ignored: every report is complete.
- `{}` withdraws the request; a report without one keeps it. A value that
  is not a JSON map is ignored, with one DEBUG line per session.

The relay reads only that member, and the reporter's `id` of the
session's first report that has one (`peerReporterId` in its `session`
sets); the report goes to the collector as received.

The relay's reports carry its own request for the client's: the
`--collect-session-analytics-sets` (default every set a client reports:
`session`, `requests`, `transport`, `outbound-track`, `inbound-track`,
`subscription`, `media-source`, `inbound-media`, `playback`,
`environment`) every `--session-analytics-interval`, as
`{"metricSets": [...], "reportInterval": 2000}`, with no `connectionURI`.

- `--collect-session-analytics publish` (the default): from the first
  report on each session. The client PUBLISHes its own
  `.session/analytics`, which the relay takes.
- `--collect-session-analytics subscribe`: once the client has accepted
  the relay's SUBSCRIBE to its track; before that, a request without
  `connectionURI` would ask it to PUBLISH.
- `--collect-session-analytics publish-then-subscribe`: as `publish`, and
  the relay SUBSCRIBEs to a client that has not PUBLISHed two report
  intervals after the request, such as one that serves its track but
  does not follow the relay's reports.

The relay takes one such track per session, by PUBLISH or by SUBSCRIBE,
never both. A PUBLISH that crosses the relay's SUBSCRIBE, or follows its
`publish-then-subscribe` SUBSCRIBE, is taken and the SUBSCRIBE dropped;
a second PUBLISH, or one while a `subscribe` SUBSCRIBE holds the track,
is refused. When the relay stops collecting from a session by PUBLISH
(it drains), its next report asks `{}`, so the client ends its PUBLISH.

## A client's own track

A client serving its own track (`MOQTClient.session_analytics`, a
`SessionAnalytics`) leaves `relay` out of its reporter. Its `session` set
also has `startedAt` (when MoQT setup completed) and `goawayCount`
(GOAWAYs received). A client sends no final sets when its session ends.
If it follows the server's reports, with an object handler on its
subscription to the server's `.session/analytics`, it answers their
`reportRequest`:

- its reports keep to the `metricSets` it has (`session`, `transport`
  and `requests`), and to the `reportInterval` when longer than its own;
- asked without `connectionURI`, it PUBLISHes its track on the session
  (`session_analytics.AnalyticsOffer`), unless the server's SUBSCRIBE
  already takes it; a SUBSCRIBE that crosses the PUBLISH is served;
- `{}` ends that PUBLISH with PUBLISH_DONE, unless the client's own
  `report_request` is set: the PUBLISH then carries only that request, with
  no metric sets, until the server asks again or `report_request` is set
  to None;
- a refused PUBLISH is not offered again on the session; a request with
  a `connectionURI` is not answered.

That PUBLISH is the only one a client sends in `.session`; any other
still raises ValueError.

`pub_media` and `sub_media` do this with `--session-analytics` (off by
default) on every session they open to a relay, reconnects, GOAWAY moves
and `--ha` relays included. Beside the `session`, `transport` and
`requests` sets, their reports carry the tool's own: `pub_media`'s
`outbound-track` and `media-source`, `sub_media`'s `inbound-track`,
`subscription` and `inbound-media`, as their `--analytics` reports do
(`aiomoqt/media/README.md`) but without `--simulate-player` values, from
when publishing starts or the catalog's tracks are subscribed. Each
session is a reporter of its own, its set ids carrying N = 1. The catalog
route (`--analytics`) is separate; both can be on.

In code, `session.report_request` is what a session's own reports ask
for and `session.peer_report_request` the peer's latest.

## Under load

With any analytics on (`--session-analytics`, `--collect-session-analytics`,
or `--otlp` with a stats interval), aiomoqt-relay reads its own health every
second and steps analytics down a level while it is overloaded. Each input
is relay-wide and taken over the last 5 s:

| Input | High mark | Low mark |
|---|---|---|
| event loop lag p99, as `status.json`'s `loop_lag_ms` | 50 ms | 20 ms |
| CPU share of the event loop's thread | 85% | 70% |
| host CPU busy | 90% | 75% |
| network threads' mean wake lateness, as `send_late_ms` | 5 ms | 2 ms |
| objects dropped or expired, of those sent or dropped | 1% | 0.2% |
| bytes shed, of those delivered or shed | 1% | 0.2% |
| subscriptions in delivery stall | 5% | 1% |

All of them come from the relay's telemetry sample, taken every 2 s with or
without `--status-dir`. Analytics steps down one level when any input reaches its high mark, at
most one step every 5 s, and one level back once every input has stayed
under its low mark for 30 s. An input not known yet counts as healthy. Each
change is one INFO line naming the inputs that tripped it, with their
values. `status.json` has the level as `analytics_level` and the inputs now
at or over their high mark as `analytics_trips`. The marks are constants;
there is no flag.

| Level | Reports to each session | Collection of clients' reports |
|---|---|---|
| 0 | as set or requested | as set |
| 1 | 4x the interval | the relay's request asks for 4x `--session-analytics-interval` |
| 2 | also the session set alone, whatever the client asks for; a longer requested interval still counts | as level 1 |
| 3 | also at least 30 s apart | paused: REQUEST_UPDATE Forward State 0 on each collection, 1 again below level 3; a session that connects meanwhile is subscribed paused, a PUBLISH taken meanwhile answered paused, and reports a client sends on its PUBLISH while paused are dropped |
