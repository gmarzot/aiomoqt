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

## Sending

One JSON report per group, about once a second, only while the peer is
subscribed at Forward State 1; the Group ID is `generatedAt`. The second
report comes up to a second later than that, so that sessions which
subscribed together spread out, and past 100 metric sets the interval
grows in proportion. A pause or a new subscription does not bring the next
report forward. Reports have publisher priority 255 and are sent after
media whatever their subscriber priority. While one is still unsent, the
next is skipped.

## Report

`reporter.role` is `relay`; `reporter.id` is random per session. Members
the relay cannot measure as defined are absent.

| Set | Members |
|---|---|
| `session` | `transportId`, `version`, `binding`, `state` (`established`, or `draining` after GOAWAY), `sessionUid` |
| `transport` | `bytesSent`, `bytesReceived`, `packetsLost`, `latestRtt`, `minRtt`, `smoothedRtt`, `rttVar`, `cwnd`, `bytesInFlight`; `availableBitrate` with `--cc-algo` bbr or bbr1, their bandwidth estimate |
| `subscription`, one per subscription of the peer | `namespace` and `trackName` if UTF-8, `requestId`, `state`, `forward`, `priority`, `groupOrder` if the peer asked for one, `objectsDropped`, `queuedObjects`, `queuedBytes` |

- The transport counters are those of the connection's current path. On a
  new path they start over, under a new set `id`.
- `objectsDropped` counts objects the relay shed or let expire before
  writing them to the transport, not those in a stream it reset later.
- `queuedObjects` and `queuedBytes` are what waits in the relay's send
  queue, without the object being written. `queuedBytes` is absent past
  1,000 queued items.
- Objects with a status, such as End of Group, count as objects.
- `packetsSent` is absent: picoquic reports packet numbers used, some of
  them skipped. So are `objectsObserved`, `objectsForwarded`,
  `bytesForwarded` and `lastForwardAge`, which need a count per object
  sent, and `bytesDropped`, as the relay's count includes overhead.

`sessionUid` is the random 64-bit integer the relay makes for each session
and sends in its SETUP (an even-type Setup Option, SESSION_UID, provisional
type 0xA11C1C; `session.session_uid` on the client), as 16 lowercase
hexadecimal digits. `--status-dir`'s private `sessions.json` has it too, as
`session_uid`, so that a collector can join a client's reports with the
relay's record of the session. Keep it out of logs and public files.
