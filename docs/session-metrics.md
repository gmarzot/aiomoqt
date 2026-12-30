# Session metrics (experimental)

Each end of a direct MoQT session can publish its own view of that
session once a second, and read the peer's, much as each end of an SRT
link reports its statistics. The view is carried on a track in the
reserved `.session` namespace (d22 §6.5, §2.4.3 and §16.10; d18
§3.2.1-2): the MoQT implementation manages it, not the application.

- **Experimental.** Off by default; field names may change.
- **Provisional name.** Namespace `(".session",)`, track `metrics`. No
  `.session` names are registered yet (the registry is Specification
  Required); `aiomoqt.session_metrics.METRICS_NAME` holds it.
- **d18 and later.** At d16 `.session` is not reserved and the option
  does nothing.
- **Direct sessions only.** A relay must not forward `.session` requests:
  aiomoqt-relay refuses them with DOES_NOT_EXIST, so through a relay each
  end gets no metrics track. Its own view of a session is on another
  track: [session-analytics.md](session-analytics.md).

## Turning it on

    MOQTClient(..., session_metrics=True)
    MOQTServer(..., session_metrics=True)

    session.set_metrics_source(lambda: {"objects_received": n})
    await session.subscribe_peer_metrics(on_snapshot)   # on_snapshot(dict)
    session.metrics_snapshot()                           # this end, now

With it on, the session admits exactly a SUBSCRIBE for
`.session/metrics`; any other `.session` name, an empty name, other
request types and namespace requests under `.session` are refused with
DOES_NOT_EXIST, as they are with it off. A peer that does not serve the
track refuses the SUBSCRIBE the same way (`MOQTRequestError`), and the
session goes on. Applications cannot publish under `.session`
(`ValueError`).

The track sends one object per group, one group per second, at
publisher priority 255, only while the peer is subscribed: no timer runs
and nothing is sent otherwise.

## Snapshot

Compact JSON. A field whose source reports nothing is absent.

| Field | Meaning |
|---|---|
| `t_ms` | wall clock, ms since the Unix epoch |
| `draft`, `transport` | negotiated draft; `quic` or `webtransport` |
| `rtt_us`, `rtt_min_us`, `rtt_var_us` | smoothed, minimum and variation of RTT |
| `cwnd_bytes`, `bytes_in_flight` | congestion window and bytes in flight |
| `send_mtu` | the path's send MTU, bytes of UDP payload, when aiopquic reports it |
| `pacing_rate_bps` | pacing rate, bits per second |
| `send_rate_bps`, `recv_rate_bps` | bits per second sent and received over the last interval |
| `packets_sent`, `packets_lost`, `timer_losses`, `spurious_losses` | QUIC packet counters |
| `bytes_sent`, `bytes_received` | QUIC byte counters |
| `objects_sent`, `objects_shed`, `objects_expired`, `streams_expired` | send side, over the tracks this session serves |

The app hook's keys follow; they never replace the session's.
`sub_media` adds `objects_received`, `objects_lost`, `objects_late`,
`ts_packets_late` and `playout_buffer_ms` where it counts them. There is
no PTO or retransmit count: the transport does not report one.

## Tools

`--session-metrics` on `pub_media` and `sub_media` turns it on, serves
this end's track and subscribes to the peer's.

- `sub_media --analyze --report PATH`: CSV rows gain `local_<field>` and
  `peer_<field>` columns for the fields above; mpeg2ts JSON lines gain
  `"session_metrics": {"local": {...}, "peer": {...}}`.
- `pub_media --stats-json`: an `@mtt` event per session every `--stats`
  interval (1 s with `--stats 0`):
  `{"event":"session_metrics","t":...,"url":...,"local":{...},"peer":{...}}`.

      sub_media -Q -p 4433 -N demo/live --session-metrics --analyze -i 1 --report rx.csv
      pub_media moqt://HOST:4433/ -k -N demo/live --pub-ns --session-metrics --stats-json
