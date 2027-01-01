#!/usr/bin/env python3
"""aiomoqt publisher bench — sends timestamped MoQT objects to a relay.

  moq-pub-bench moqt://relay.example.com:4433
  moq-pub-bench https://relay.example.com/moq -s 4096 -P 4 -r 120 -t 60
  moq-pub-bench moqt://relay:4433 -D -s 1100 -r 500      # datagrams
  moq-pub-bench moqt://relay:4433 --video 1080p          # media profile
  moq-pub-bench moqt://relay:4433 --video 720p -r 30 -g 60 --audio --catalog
  moq-pub-bench moqt://relay:4433 --video 720p --audio -D   # audio as datagrams

Exit status: 0 when the duration ends, on SIGINT/SIGTERM, or when the track
ends as asked (--end-after, --goaway-after, --withdraw-after) or the peer
closes without an error; 1 for a failed connection or run; 69 when the peer
closes the session with an error before the duration ends.
"""
import argparse
import asyncio
import contextlib
import functools
import sys

from aiomoqt.client import MOQTClient
from aiomoqt.media.broadcast import set_delivery_timeout
from aiomoqt.types import (ForwardingPreference, MOQTMessageType,
                           SetupParamType)
from aiomoqt.track import PublishedTrack, VideoTrack
from aiomoqt.utils import wait_cond_timeout
from aiomoqt.utils import cli as _cli
from aiomoqt.utils.hostinfo import cpu_summary
from aiomoqt.utils.url import parse_relay_url


def _token_rule(value: str):
    """TYPE:HEX:CODE -> ((type, value bytes), code)."""
    try:
        token_type, hex_value, code = value.split(':')
        return (int(token_type, 0), bytes.fromhex(hex_value)), int(code, 0)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"{value!r}: expected TYPE:HEX:CODE, e.g. 0:6465:0x1") from None


def _token_validator(rules):
    """A session auth_token_validator refusing the listed tokens."""
    verdicts = dict(rules)

    def _validate(token, _msg):
        return verdicts.get((token.token_type, bytes(token)))
    return _validate


# Object Property types (§12.8, §12.9).
PRIOR_GROUP_ID_GAP = 0x3C
PRIOR_OBJECT_ID_GAP = 0x3E

# --fetch-history a --prefill track gets when none is given.
_PREFILL_HISTORY = 1 << 20


class _GapTrack(PublishedTrack):
    """Even Group and Object IDs only, each Object carrying the gap
    before it: Prior Group ID Gap on a Group's first Object, Prior Object
    ID Gap on the rest."""

    async def produce(self, out) -> None:
        pad = self._payload_tail()
        size = self.object_size
        interval = 1.0 / self.rate if self.rate > 0 else 0
        group_id = 0
        while True:
            for n in range(self.group_size):
                object_id = 2 * n
                props = ({PRIOR_OBJECT_ID_GAP: 1} if object_id
                         else {PRIOR_GROUP_ID_GAP: 1} if group_id else None)
                payload = (f"{group_id}.{object_id}".encode() + pad)[:size]
                await out.write(group_id, object_id, payload,
                                extensions=props, group_start=object_id == 0)
                await asyncio.sleep(interval)
            group_id += 2


class _EmptyTrack(PublishedTrack):
    """Accepts subscriptions and never publishes an object."""

    async def produce(self, out) -> None:
        await asyncio.Event().wait()


def parse_args():
    parser = _cli.make_parser(
        'aiomoqt publisher bench — MoQT benchmark sender',
        epilog="""
The URL scheme selects the transport:
  moqt://host[:port][/path]   raw QUIC
  https://host[:port][/path]  H3/WebTransport
  host[:port]                 H3/WebTransport
""")
    _cli.add_endpoint(parser)
    _cli.add_identity(parser)
    _cli.add_publisher_media(parser)
    _cli.add_run(parser)
    _cli.add_session(parser)
    _cli.add_timestamps(parser)
    _cli.add_fetch_history(parser)
    _cli.add_publisher_delivery_timeout(parser)
    pub_mode = parser.add_mutually_exclusive_group()
    pub_mode.add_argument('--pub-ns', action='store_true',
                          help='Flow A: PUB_NS only, wait for SUBSCRIBE '
                               '(no PUBLISH). Default is Flow B: bare '
                               'PUBLISH.')
    pub_mode.add_argument('--pub-both', action='store_true',
                          help='Hybrid: PUB_NS + PUBLISH (legacy relays '
                               'that want both).')
    parser.add_argument('--forward', type=int, nargs='?', const=1,
                        default=0, choices=(0, 1),
                        help='[EXPERIMENTAL] Initial Forward State in '
                             'PUBLISH (d16 §8.2). Default 0 = '
                             'spec-conservative. NOT supported by the '
                             'spec: relays reject the unsolicited uni '
                             'streams. Retained for wire experiments.')
    parser.add_argument('--token-cache', type=int, default=0,
                        metavar='BYTES',
                        help='MAX_AUTH_TOKEN_CACHE_SIZE to advertise in '
                             'SETUP, so the peer may register token '
                             'aliases (default 0: none)')
    parser.add_argument('--token-reject', type=_token_rule, action='append',
                        default=[], metavar='TYPE:HEX:CODE',
                        help='Refuse a request carrying this token (Token '
                             'Type, hex Value) with REQUEST_ERROR CODE; '
                             'repeatable')
    parser.add_argument('--auth-token', type=str, default='',
                        help='AUTH_TOKEN sent on PUBLISH_NAMESPACE '
                             '(default: none)')
    parser.add_argument('--track-status', action='store_true',
                        help='Ask the peer for the track\'s status '
                             '(TRACK_STATUS) before publishing')
    parser.add_argument('--publish-update', action='store_true',
                        help='Send one parameter-free REQUEST_UPDATE for '
                             'the PUBLISH, half a second after it')
    parser.add_argument('--end-after', type=float, default=None,
                        metavar='SECONDS',
                        help='End the track this long after publishing: '
                             'PUBLISH_DONE once its streams have closed')
    parser.add_argument('--withdraw-after', type=float, default=None,
                        metavar='SECONDS',
                        help='Withdraw the announced namespace this long '
                             'after publishing')
    parser.add_argument('--second-track', action='store_true',
                        help='Also PUBLISH <trackname>-2, whose objects '
                             'differ, with the --forward state')
    _cli.add_side_tracks(parser)
    parser.add_argument('--goaway-after', type=float, default=None,
                        metavar='SECONDS',
                        help='Send GOAWAY this long after publishing; '
                             'later requests are refused GOING_AWAY')
    parser.add_argument('--redirect', action='store_true',
                        help='Answer every SUBSCRIBE_NAMESPACE with REDIRECT '
                             'to its own prefix on this session (d18+)')
    parser.add_argument('--padding', type=int, default=0, metavar='BYTES',
                        help='After SETUP, send one PADDING stream of BYTES '
                             'zeros, and one PADDING datagram when the '
                             'peer takes datagrams (d18+)')
    content = parser.add_mutually_exclusive_group()
    content.add_argument('--prefill', type=int, default=0, metavar='GROUPS',
                         help='Hold GROUPS groups as already published, '
                              'ready for FETCH before any subscriber; '
                              'live objects follow them. Sets '
                              f'--fetch-history {_PREFILL_HISTORY} when '
                              'that is 0')
    content.add_argument('--no-objects', action='store_true',
                         help='Serve subscriptions but publish no '
                              'objects: a track with nothing published')
    content.add_argument('--gaps', action='store_true',
                         help='Publish even Group and Object IDs only, '
                              'each Object with its Prior Group ID Gap or '
                              'Prior Object ID Gap property')
    _cli.add_logging(parser)
    _cli.add_help(parser)
    args = parser.parse_args()
    _cli.check_delivery_timeout(parser, args)
    _cli.check_side_tracks(parser, args)
    _cli.check_video(parser, args)
    _cli.check_datagram(parser, args)
    if args.prefill and not args.fetch_history:
        args.fetch_history = _PREFILL_HISTORY
    if args.trackname is None:
        import uuid
        sz = args.object_size
        sz_s = (args.video if args.video
                else f"{sz // 1000}k" if sz >= 1000 else f"{sz}b")
        rate_s = f"{int(args.rate)}fps" if args.rate > 0 else "max"
        mode = "dgram" if args.datagram else f"x{args.streams}"
        args.trackname = f"{sz_s}-{rate_s}-{mode}-{uuid.uuid4().hex[:4]}"
    return args


class _SideTrack(PublishedTrack):
    """A --catalog or --audio track: no stats table of its own."""
    _quiet = True


def _side_tracks(session, args):
    """The --catalog and --audio tracks: catalog one object per group,
    audio --audio-frames-per-group."""
    tracks = []
    for name, size, rate, datagram in args.side_tracks:
        t = _SideTrack(
            session,
            namespace=args.namespace,
            trackname=name,
            object_size=size,
            group_size=(args.audio_frames_per_group if name == 'audio'
                        else 1),
            rate=rate,
            forwarding=(ForwardingPreference.DATAGRAM if datagram
                        else ForwardingPreference.SUBGROUP),
            auth_token=args.auth_token.encode() or None,
            timestamps=args.timestamps,
        )
        tracks.append(set_delivery_timeout(t, args.delivery_timeout))
    return tracks


def print_track_totals(tracks):
    """One sent-totals line per track."""
    for t in tracks:
        print(f"  {t.trackname + ':':<10} {t._total_sent:,} objects, "
              f"{t._total_groups:,} groups, {t._total_bytes:,} bytes")


def print_banner(relay, args):
    mode = ("DATAGRAM" if args.datagram
            else f"VIDEO {args.video}" if args.video
            else f"SUBGROUP x{args.streams}")
    if args.rate > 0:
        # rate is aggregate; per-stream is rate/streams (datagrams = 1 stream)
        n = 1 if args.datagram else args.streams
        per_stream = args.rate / n
        mbps = args.object_size * args.rate * 8 / 1e6
        rate_s = f"{args.rate}/s total ({per_stream:.1f}/s per stream)"
        target_s = f"{mbps:.2f} Mbps"
    else:
        rate_s = "max"
        target_s = "max"
    print("─" * 56)
    print("  aiomoqt-bench publisher")
    print("─" * 56)
    print(f"  relay:       {relay}")
    print(f"  transport:   {relay.transport_name}")
    print(f"  namespace:   {args.namespace}")
    print(f"  trackname:   {args.trackname}")
    print(f"  mode:        {mode}")
    print(f"  object size: {args.object_size} B"
          + (" mean" if args.video else ""))
    print(f"  group size:  {args.group_size} objects")
    print(f"  rate:        {rate_s}")
    print(f"  target:      {target_s}")
    side = [n for n in ('catalog', 'audio') if getattr(args, n, False)]
    if side:
        print(f"  with:        {', '.join(side)}")
    print(f"  duration:    {_cli.duration_label(args.duration)}")
    print(f"  cpu:         {cpu_summary()}")
    print("─" * 56)


EXIT_UNAVAILABLE = 69


def _closed_under_us(session, args) -> bool:
    """The peer closed the session with an error, and no switch asked for
    an early end."""
    err = session._close_err
    asked = any(a is not None for a in (
        args.end_after, args.goaway_after, args.withdraw_after))
    return (err is not None and not session._closed_by_us
            and err[0] not in (0, None) and not asked)


async def run(args):
    _cli.apply_logging(args)

    # AIOMOQT_TASK_DUMP=1 installs a SIGUSR1 handler that dumps every
    # asyncio task's stack to stderr. Useful for diagnosing hangs:
    # `kill -USR1 <pid>` while the bench is stuck. No-op when unset.
    from aiomoqt.utils.taskdump import install as _install_task_dump
    _install_task_dump()

    relay = parse_relay_url(args.url)
    print_banner(relay, args)

    client = MOQTClient(
        relay.host, relay.port,
        path=relay.path,
        use_quic=relay.use_quic,
        verify_tls=not args.insecure,
        supported_drafts=args.draft,
        debug=args.debug,
        keylog_filename=args.keylogfile,
        congestion_control_algorithm=args.cc_algo,
        congestion_control_options=args.cc_options,
        batching=bool(args.batching),
        flow_control_window=args.fc_window,
        tx_max_queued_bytes=args.max_queued_bytes,
        auth=_cli.auth_from_args(args),
        **_cli.client_cert_kwargs(args),
        **({'tx_max_inflight_bytes':
            (None if args.max_inflight_bytes == 0
             else args.max_inflight_bytes)}
           if args.max_inflight_bytes is not None else {}),
    )

    if args.redirect:
        async def _redirect(session, msg):
            session.redirect(msg, namespace=msg.namespace_prefix)
        client.register_handler(MOQTMessageType.SUBSCRIBE_NAMESPACE,
                                _redirect)

    print("  Connecting...")
    failed = unavailable = False
    side = []
    async with contextlib.AsyncExitStack() as stack:
        try:
            async with asyncio.timeout(_cli.setup_timeout(args)):
                session = await stack.enter_async_context(client.connect())
        except TimeoutError:
            print("  Connection failed: no session within "
                  f"{_cli.setup_timeout(args)}s")
            return 1
        except Exception as e:
            print(f"  Connection failed: {e}")
            return 1
        try:
            if args.token_reject:
                session.auth_token_validator = _token_validator(
                    args.token_reject)
            setup = {}
            if args.token_cache > 0:
                setup[SetupParamType.MAX_AUTH_TOKEN_CACHE_SIZE] = args.token_cache
            await session.client_session_init(parameters=setup)
            if args.padding:
                await session.send_padding(args.padding)
                if session.datagram_max_payload() >= args.padding + 8:
                    await session.send_padding(args.padding, datagram=True)
            if args.track_status:
                session.track_status(args.namespace, args.trackname)

            if args.video:
                track = VideoTrack(
                    session,
                    namespace=args.namespace,
                    trackname=args.trackname,
                    resolution=args.video,
                    fps=args.rate,
                    gop_size=args.group_size,
                    auth_token=args.auth_token.encode() or None,
                    timestamps=args.timestamps,
                    fetch_history_bytes=args.fetch_history,
                )
            else:
                track_class = (_EmptyTrack if args.no_objects
                               else _GapTrack if args.gaps
                               else PublishedTrack)
                track = track_class(
                    session,
                    namespace=args.namespace,
                    trackname=args.trackname,
                    object_size=args.object_size,
                    group_size=args.group_size,
                    num_subgroups=args.streams,
                    rate=args.rate,
                    forwarding=(ForwardingPreference.DATAGRAM
                                if args.datagram
                                else ForwardingPreference.SUBGROUP),
                    auth_token=args.auth_token.encode() or None,
                    timestamps=args.timestamps,
                    fetch_history_bytes=args.fetch_history,
                )
            set_delivery_timeout(track, args.delivery_timeout)
            if args.prefill:
                track.prefill(args.prefill)
            await track.publish(
                announce_namespace=(args.pub_ns or args.pub_both),
                publish_track=(not args.pub_ns or args.pub_both),
                forward=args.forward,
            )
            print(f"  Published '{track.fqtn}', waiting for subscriber...")
            side = _side_tracks(session, args)
            for t in side:
                if args.pub_ns and not args.pub_both:
                    t.attach()
                else:
                    await t.publish(forward=args.forward)
                print(f"  Published '{t.fqtn}'")
            if args.second_track:
                second = PublishedTrack(
                    session,
                    namespace=args.namespace,
                    trackname=f"{args.trackname}-2",
                    object_size=args.object_size + 16,
                    group_size=args.group_size,
                    num_subgroups=args.streams,
                    rate=args.rate,
                    auth_token=args.auth_token.encode() or None,
                    timestamps=args.timestamps,
                )
                set_delivery_timeout(second, args.delivery_timeout)
                await second.publish(forward=args.forward)
            loop = asyncio.get_running_loop()
            if args.goaway_after is not None:
                loop.call_later(args.goaway_after, session.goaway)
            if args.end_after is not None:
                for t in (track, *side):
                    loop.call_later(args.end_after, t.end)
            if args.withdraw_after is not None:
                loop.call_later(args.withdraw_after, functools.partial(
                    session.publish_namespace_done, namespace=args.namespace))
            if args.publish_update and not args.pub_ns:
                loop.call_later(0.5, session.request_update,
                                track.request_id)

            if not await wait_cond_timeout(
                    track.wait_closed(), timeout=args.duration):
                print(f"\n  Duration {args.duration}s reached.")
            elif _closed_under_us(session, args):
                code, reason = session._close_err
                print(f"  error: {args.url} closed: code={code} "
                      f"reason='{reason}'")
                unavailable = True
        except asyncio.CancelledError:
            # Ctrl-C or SIGTERM (cli.run): close and print the totals.
            print("\n  Interrupted.")
        except Exception as e:
            print(f"  Error: {e}")
            failed = True

    if side:
        print_track_totals([track, *side])
    print("  Done.")
    return EXIT_UNAVAILABLE if unavailable else 1 if failed else 0


def cli():
    """Console entry point (moq-pub-bench)."""
    try:
        sys.exit(_cli.run(run(parse_args()), sigterm=True))
    except KeyboardInterrupt:
        print("\n  Interrupted.")


if __name__ == "__main__":
    cli()
