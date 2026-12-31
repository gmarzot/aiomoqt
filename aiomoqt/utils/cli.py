"""Shared CLI grid for aiomoqt tools — and for yours.

Every aiomoqt tool builds its parser from these groups, so one flag
means one thing everywhere. Use them when writing your own tool and you
inherit the same contract for free.

The groups take no feature toggles. That is deliberate: a helper with
`add_media(streams=False, datagram=True, ...)` centralizes only the help
TEXT while each call site still picks its own subset, so the flags drift
apart again one level up. Each group adds a fixed set of flags; its
arguments only set default values. A tool needing a different subset
asks for a different group. test_cli_grid enforces both.

THE GRID
--------
addressing
  <URL>              positional, on tools that DIAL somewhere. The
                     scheme selects the transport:
                       moqt://host[:port][/path]   raw QUIC
                       https://host[:port][/path]  WebTransport
                       host[:port]                 WebTransport
                     There is no -q: an address you dial already says
                     how to reach it. Several on tools that dial several
                     peers (add_endpoints, or add_optional_endpoints on
                     one that may listen instead).
  -Q/--quic          on tools that LISTEN (no URL to imply it); abr_ingest
                     listens for its source and dials its outputs. Both
  -W/--wt            together = serve both on one port via per-connection
                     ALPN dispatch. Neither = -W.
  --bind, -p/--port, --path      listener address. The path is shared by
                     both transports: WT CONNECT path / raw-QUIC PATH
                     setup parameter.
  --cert --key       listener TLS (add_tls; also in peering)
  --client-ca --client-auth   listener mutual TLS (add_tls, long only):
                     require client certificates signed by the CA;
                     --client-auth optional admits clients without one
  udp://[@][HOST]:PORT  MPEG-TS in or out (pub_media --ts, sub_media
                     --ts-out), not a MoQT address: no grid flag takes it.

identity          -N/--namespace  -T/--trackname
publisher media   -s/--object-size -g/--group-size -P/--streams
                  -r/--rate -D/--datagram, plus video
video             --video RES: -r = frame rate, -g = GOP frames; refuses
                  -s/-P/-D (check_video)
side tracks       --audio --audio-frames-per-group --catalog beside --video;
                  with them -D applies to --audio (check_side_tracks)
run               -t/--duration -d/--debug --no-stats
logging           --log-level --log (long only; -d/--debug = --log-level
                  debug)
interval          -i/--interval
session           --draft -k/--insecure --keylogfile --cc-algo
                  --cc-options --batching --fc-window
                  --max-queued-bytes --max-inflight-bytes --quic-debug
                  --auth-key --auth-token-file --auth-token-type
                  --client-cert --client-key (long only): the certificate
                  this end presents when it dials (mutual TLS)
server trust      --ca-file FILE (long only), on pub_media and sub_media:
                  the CA servers it dials are verified against, in place
                  of the system's (add_ca_file)
keepalive         --keepalive --idle-timeout
fetch history     --fetch-history (long only)
session metrics   --session-metrics (long only): serve this end's `.session`
                  metrics track and subscribe to the peer's (d18+,
                  experimental; a relay refuses it). Not the same as
                  aiomoqt-relay's --session-analytics, its Metric Reports to
                  each session, or --collect-session-analytics, those it
                  collects from each client
session analytics --session-analytics (long only), on clients: serve this
                  end's `.session/analytics` (d18+), as aiomoqt-relay's
                  flag of that name does, subscribe to the relay's and
                  answer its report request (PUBLISH, or its SUBSCRIBE
                  served);
                  --session-analytics-request LIST
                  --session-analytics-request-interval SECONDS (long only):
                  ask the relay for its sets
                  (add_session_analytics_request)
compat            --compat
MSF catalog       --msf-version (long only), on tools that publish a catalog
analytics         draft-marzot-moq-client-analytics Metric Reports (long only),
                  sent only when the flags ask. Catalog publishers:
                  --analytics --analytics-collector --analytics-namespace
                  --analytics-track --analytics-interval --analytics-sets
                  (add_analytics_request). Catalog subscribers:
                  --analytics auto|off (default off)
                  (add_analytics_reporting). Both: --simulate-player adds
                  modelled values, marked simulated; --analytics-allow
                  HOST, the collection points reports may go to beyond
                  the relay's host (add_analytics_allow)
payload check     --verify-payload [N] (long only)
rendezvous        --rendezvous-timeout SECONDS (long only), on tools that
                  SUBSCRIBE by track name: RENDEZVOUS_TIMEOUT (d18+), so a
                  relay holds the SUBSCRIBE for a late publisher
delivery timeout  --delivery-timeout MS (long only). On tools that SUBSCRIBE:
                  OBJECT_ and SUBGROUP_DELIVERY_TIMEOUT in each SUBSCRIBE
                  (add_delivery_timeout); the load tools count what it
                  drops as shed, apart from loss. On tools that publish:
                  the same as Track Properties of every track, for every
                  subscriber (add_publisher_delivery_timeout)
on done           --on-done {stop,resubscribe} (long only): what a viewer
                  does when the relay ends its subscription with
                  TOO_FAR_BEHIND (add_on_done)
fabric node       --peer HOST[:PORT] (repeatable) --node-id
                  --node-metric: a moq-fabric node. Dials raw QUIC, ALPN
                  moq-fabric; no -k, moq-fabric never verifies certificates.
                  aiomoqt-relay adds --peer-port and reuses its own --bind
                  --cert --key
fabric listener   --bind -p/--port --cert --key, on the fabric tools (no
                  --client-ca: moq-fabric asks for no client certificate)
fabric            fabric node + fabric listener
GOAWAY follow     --goaway-follow any|none|HOST[,HOST...] (long only), on
                  tools that follow a relay's GOAWAY: the hosts its New
                  Session URI may send them to, each exact or *.domain
help              -h/-?/--help on every tool (-? is a shell glob: quote it)
entry point       run(main) in place of asyncio.run: Ctrl-C reaches the
                  main task through the event loop, between callbacks;
                  run(main, sigterm=True) takes SIGTERM the same way

split execution (tools that can run one end or both)
  --role both|pub|sub    which end(s) this process runs
  --mp                   spread this role across processes
"""
import argparse
import asyncio
import logging
import os
import signal
import threading

from aiomoqt.cat import DEFAULT_TOKEN_TYPE, CatAuth, TokenFileAuth
from aiomoqt.moq_fabric.node import LEAF_METRIC
from aiomoqt.moq_fabric.wire import DEFAULT_PORT as MOQ_FABRIC_PORT
from aiomoqt.types import MOQT_DEFAULT_DRAFTS, parse_draft_spec
from aiomoqt.utils.logger import (CATEGORIES, LEVELS, configure_logging,
                                  parse_log_spec)
from aiomoqt.utils.url import parse_goaway_follow, parse_relay_url

# Defaults, one place. Powers of two, same on every tool.
DEFAULT_OBJECT_SIZE = 4096
DEFAULT_GROUP_SIZE = 4096
DEFAULT_INTERVAL_S = 5.0
SETUP_TIMEOUT_S = 30

# Conservative universal datagram payload cap: the 1200 B frame ceiling
# picoquic admits without consulting live path MTU, minus MoQT header
# margin. The track layer re-checks against the negotiated ceiling.
DGRAM_MAX_OBJECT = 1152

VIDEO_PROFILES = ('240p', '270p', '360p', '480p',
                  '720p', '1080p', '1440p', '4k', '4kuhd')
VIDEO_FPS = 30

AUTH_KEY_ENV = 'AIOMOQT_AUTH_KEY'
AUTH_TYPE_ENV = 'AIOMOQT_AUTH_TOKEN_TYPE'


def _note_given(namespace, dest):
    given_set = getattr(namespace, '_given', None)
    if given_set is None:
        given_set = set()
        setattr(namespace, '_given', given_set)
    given_set.add(dest)


class StoreGiven(argparse._StoreAction):
    """store, noting that the flag was given (see given())."""

    def __call__(self, parser, namespace, values, option_string=None):
        super().__call__(parser, namespace, values, option_string)
        _note_given(namespace, self.dest)


class StoreTrueGiven(argparse._StoreTrueAction):
    """store_true, noting that the flag was given (see given())."""

    def __call__(self, parser, namespace, values, option_string=None):
        super().__call__(parser, namespace, values, option_string)
        _note_given(namespace, self.dest)


def given(args):
    """Dests set on the command line by a StoreGiven/StoreTrueGiven flag."""
    return getattr(args, '_given', set())


def make_parser(description, epilog=None):
    """Parser in the house style; add_help() adds the help flags."""
    return argparse.ArgumentParser(
        add_help=False, description=description, epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter)


def add_help(p):
    """-h, -? and --help all print help. Build the parser with
    add_help=False (make_parser does) so argparse adds no -h of its own."""
    p.add_argument('-h', '-?', '--help', action='help',
                   help='Show this help message and exit')


def run(main, *, debug=None, sigterm=False):
    """asyncio.run(main), with Ctrl-C delivered through the event loop.

    asyncio.run cancels the main task from a signal handler, which can run
    mid-callback (an Event.set() then raises InvalidStateError). Here the
    first Ctrl-C cancels between callbacks and restores the default
    handler, so a second one interrupts at once. KeyboardInterrupt follows
    asyncio.run's rule: raised only if the cancel propagates out of main.
    With `sigterm`, SIGTERM is a Ctrl-C too while its handler is SIG_DFL or
    default_int_handler, which is restored after the first signal and on
    exit. Falls back to asyncio.run off the main thread, with no signal to
    take, or where the loop cannot handle signals."""
    if (asyncio._get_running_loop() is not None
            or threading.current_thread() is not threading.main_thread()):
        return asyncio.run(main, debug=debug)
    sigs = []
    if signal.getsignal(signal.SIGINT) is signal.default_int_handler:
        sigs.append(signal.SIGINT)
    prev_term = signal.getsignal(signal.SIGTERM)
    if sigterm and prev_term in (signal.SIG_DFL, signal.default_int_handler):
        sigs.append(signal.SIGTERM)
    if not sigs:
        return asyncio.run(main, debug=debug)
    with asyncio.Runner(debug=debug) as runner:
        loop = runner.get_loop()
        task = None
        interrupted = False
        added = []

        def release():
            while added:
                sig = added.pop()
                loop.remove_signal_handler(sig)
                if sig == signal.SIGTERM:
                    signal.signal(sig, prev_term)

        def on_signal():
            nonlocal interrupted
            release()
            if task is None or task.done():
                raise KeyboardInterrupt()
            interrupted = True
            task.cancel()

        try:
            for sig in sigs:
                loop.add_signal_handler(sig, on_signal)
                added.append(sig)
        except (NotImplementedError, RuntimeError, ValueError):
            release()
            return runner.run(main)
        try:
            task = loop.create_task(main)
            return loop.run_until_complete(task)
        except asyncio.CancelledError:
            if interrupted and task.uncancel() == 0:
                raise KeyboardInterrupt()
            raise
        finally:
            release()


# -- addressing ------------------------------------------------------

def endpoint_url(value):
    """argparse type for a dialled URL: refuse one the dialler would."""
    try:
        parse_relay_url(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e))
    return value


def _endpoint(p, nargs):
    p.add_argument('url', metavar='URL', nargs=nargs, type=endpoint_url,
                   help='Endpoint. moqt://host[:port][/path] = raw QUIC; '
                        'https://host[:port][/path] = WebTransport; '
                        'host[:port] = WebTransport. The scheme selects '
                        'the transport.')


def add_endpoint(p):
    """Positional URL for tools that dial. Scheme picks the transport."""
    _endpoint(p, None)


def add_optional_endpoint(p):
    """add_endpoint for tools that dial or listen: args.url may be None
    (see check_url_vs_listener)."""
    _endpoint(p, '?')


def add_endpoints(p):
    """Positional URLs for tools that dial several peers at once and do
    the same work to each. args.url is a list, one entry minimum."""
    p.add_argument('url', metavar='URL', nargs='+', type=endpoint_url,
                   help='Endpoint(s). moqt://host[:port][/path] = raw '
                        'QUIC; https://host[:port][/path] = '
                        'WebTransport; host[:port] = WebTransport. The '
                        'scheme selects the transport, per URL. Several '
                        'URLs: the same work to each.')


def add_optional_endpoints(p):
    """add_endpoints for tools that dial or listen: args.url is a list,
    empty when listening (see check_url_vs_listener)."""
    p.add_argument('url', metavar='URL', nargs='*', type=endpoint_url,
                   help='Endpoint(s). moqt://host[:port][/path] = raw '
                        'QUIC; https://host[:port][/path] = '
                        'WebTransport; host[:port] = WebTransport. The '
                        'scheme selects the transport, per URL.')


def add_listener(p, port=4433):
    """Transport + bind address for tools that listen. -Q -W together
    serve both protocols on one port (ALPN dispatch)."""
    p.add_argument('-Q', '--quic', action='store_true',
                   help='Serve raw QUIC')
    p.add_argument('-W', '--wt', action='store_true',
                   help='Serve H3/WebTransport (default if neither -Q '
                        'nor -W given). With -Q, serves both on one '
                        'port via per-connection ALPN dispatch.')
    p.add_argument('--bind', type=str, default=None,
                   help='Bind address (default: all interfaces, IPv4 and IPv6)')
    p.add_argument('-p', '--port', type=int, default=port,
                   help=f'Listen port (default: {port})')
    p.add_argument('--path', type=str, default='/',
                   help='MoQT path — WT CONNECT path and raw-QUIC '
                        'PATH setup parameter (default: /)')


def resolve_listener(args):
    """Normalize -Q/-W into (serve_quic, serve_wt). Neither = WT."""
    if not getattr(args, 'quic', False) and not getattr(args, 'wt', False):
        return False, True
    return bool(args.quic), bool(args.wt)


# -- identity --------------------------------------------------------

def add_identity(p, namespace='aiomoqt', trackname=None,
                 namespace_help=None):
    p.add_argument('-N', '--namespace', type=str, default=namespace,
                   help=namespace_help
                   or f'MoQT namespace (default: {namespace})')
    p.add_argument('-T', '--trackname', type=str, default=trackname,
                   help='MoQT track name'
                        + (f' (default: {trackname})' if trackname
                           else ' (default: tool-generated)'))


# -- media -----------------------------------------------------------

def add_publisher_media(p):
    """Fixed publisher-side media set. Subscriber tools don't call this
    — a subscriber chooses neither object shape nor rate."""
    p.add_argument('-s', '--object-size', type=int, action=StoreGiven,
                   default=DEFAULT_OBJECT_SIZE,
                   help=f'Object payload bytes '
                        f'(default: {DEFAULT_OBJECT_SIZE})')
    p.add_argument('-g', '--group-size', type=int, action=StoreGiven,
                   default=DEFAULT_GROUP_SIZE,
                   help=f'Objects per group (default: '
                        f'{DEFAULT_GROUP_SIZE}). Stream turnover rate = '
                        f'rate / group-size; lower it to exercise churn '
                        f'(e.g. -g 240 for 2 s GOPs at 120 obj/s).')
    p.add_argument('-P', '--streams', type=positive_int, default=1,
                   action=StoreGiven,
                   help='Parallel subgroup streams (default: 1)')
    p.add_argument('-r', '--rate', type=float, default=0, action=StoreGiven,
                   help='Aggregate objects/sec across all streams '
                        '(0 = max, default: max). Per-stream emit rate '
                        'is rate/streams.')
    p.add_argument('-D', '--datagram', action=StoreTrueGiven,
                   help=f'ObjectDatagrams instead of subgroup streams '
                        f'(object must fit one packet, '
                        f'<= {DGRAM_MAX_OBJECT} B)')
    add_video(p)


def add_video(p):
    """--video: a video-shaped track. Validate with check_video()."""
    p.add_argument('--video', type=str, default=None, metavar='RES',
                   choices=VIDEO_PROFILES,
                   help='Video profile: one object per frame, one GOP per '
                        'group opening on an I-frame, I/P/B frame sizes '
                        'from the resolution, one subgroup stream. -r is '
                        f'the frame rate (default: {VIDEO_FPS}) and -g the '
                        'GOP length in frames (default: 1 s of frames); '
                        'not with -s, -P or -D.')


def add_payload_check(p):
    """Subscriber side: check received objects against the bench layout
    (aiomoqt.utils.payload)."""
    p.add_argument('--verify-payload', type=int, nargs='?', const=1,
                   default=0, metavar='N',
                   help='Check each received object, or every Nth, '
                        'against the bench payload layout; a bad object '
                        'fails the run. Off by default: it adds '
                        'per-object CPU to the subscriber.')


def positive_int(value):
    """argparse type: an integer of 1 or more."""
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an integer: {value!r}")
    if n < 1:
        raise argparse.ArgumentTypeError(f"must be 1 or more: {value!r}")
    return n


def _positive_seconds(value):
    try:
        sec = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {value!r}")
    if not 0 < sec < float('inf'):
        raise argparse.ArgumentTypeError(f"must be above 0: {value!r}")
    return sec


def add_rendezvous(p):
    """Subscriber side: RENDEZVOUS_TIMEOUT on SUBSCRIBE; read it with
    rendezvous_ms()."""
    p.add_argument('--rendezvous-timeout', type=_positive_seconds,
                   default=None, metavar='SECONDS',
                   help='d18+: ask the relay to hold each SUBSCRIBE up to '
                        'SECONDS for a publisher not yet there '
                        '(RENDEZVOUS_TIMEOUT). Off by default: a relay '
                        'refuses a track with no publisher at once.')


def rendezvous_ms(args):
    """--rendezvous-timeout in integer ms, or None when off."""
    sec = getattr(args, 'rendezvous_timeout', None)
    return None if sec is None else max(round(sec * 1000), 1)


def check_rendezvous(parser, args):
    """Refuse --rendezvous-timeout when every offered draft predates 18."""
    if getattr(args, 'rendezvous_timeout', None) is None:
        return
    draft = getattr(args, 'draft', None)
    if draft is None:
        return
    offered = draft if isinstance(draft, list) else [draft]
    if max(offered) < 18:
        parser.error('--rendezvous-timeout needs draft 18 or later '
                     f'(--draft {",".join(map(str, offered))})')


def add_delivery_timeout(p, default=0):
    """Subscriber side: the delivery timeout each subscription asks for;
    validate with check_delivery_timeout()."""
    p.add_argument('--delivery-timeout', type=int, default=default,
                   metavar='MS',
                   help='The delivery timeout each subscription asks for '
                        '(MOQT §5.2): OBJECT_ and SUBGROUP_DELIVERY_TIMEOUT '
                        'in each SUBSCRIBE, d16 DELIVERY_TIMEOUT; on a '
                        'moq-fabric node, its SUBSCRIBE_INFO delivery '
                        'timeout. The publisher or relay drops objects '
                        'older than MS instead of delivering them late, '
                        'resetting their subgroup with DELIVERY_TIMEOUT and '
                        'skipping groups. 0 asks for none. '
                        'Default: %(default)s')


def add_publisher_delivery_timeout(p):
    """Publisher side: the delivery timeout of every track published, as
    Track Properties; validate with check_delivery_timeout()."""
    p.add_argument('--delivery-timeout', type=int, default=0, metavar='MS',
                   help='OBJECT_ and SUBGROUP_DELIVERY_TIMEOUT Track '
                        'Properties of each track it publishes (pub_media: '
                        'each media track; MOQT §5.2; d16: DELIVERY_TIMEOUT '
                        'only): the delivery timeout '
                        'of every subscriber, the smaller of it and the '
                        'subscriber\'s own. 0 sets none. Default: 0')


def check_delivery_timeout(parser, args):
    """Refuse a negative --delivery-timeout."""
    if args.delivery_timeout < 0:
        parser.error('--delivery-timeout: milliseconds, or 0 for none')


ON_DONE_STOP = 'stop'
ON_DONE_RESUBSCRIBE = 'resubscribe'
ON_DONE = (ON_DONE_STOP, ON_DONE_RESUBSCRIBE)


def add_on_done(p, default=ON_DONE_STOP):
    """What a viewer does when the relay ends its subscription with
    TOO_FAR_BEHIND."""
    p.add_argument('--on-done', choices=ON_DONE, default=default,
                   help='What a viewer does when the relay ends its '
                        'subscription with TOO_FAR_BEHIND. stop: it stays '
                        'ended. resubscribe: it subscribes again at the live '
                        'edge on the same session, at once, then 1, 2, 4 ... '
                        'up to 30 s apart while it keeps being ended; what '
                        'it missed counts as lost. Default: %(default)s')


# -- run / session ---------------------------------------------------

def add_run(p):
    p.add_argument('-t', '--duration', type=int, default=0,
                   metavar='SECONDS',
                   help='Run time in seconds; 0 (default): no limit')
    p.add_argument('-d', '--debug', action='store_true',
                   help='Verbose logging')
    p.add_argument('--no-stats', action='store_true',
                   help='Count objects and bytes only — no latency, '
                        'jitter, loss or group accounting. Measures the '
                        'delivery ceiling without the measurement in it.')


def setup_timeout(args):
    """Seconds to wait for a session or catalog: -t, or SETUP_TIMEOUT_S."""
    return args.duration or SETUP_TIMEOUT_S


def duration_label(seconds):
    """-t for a banner."""
    return f"{seconds}s" if seconds else "no limit"


def log_spec(value):
    """argparse type for --log: CAT=LEVEL[,CAT=LEVEL...]."""
    try:
        parse_log_spec(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e))
    return value


def add_logging(p):
    """Log levels; resolve with apply_logging()."""
    p.add_argument('--log-level', type=str.lower, choices=tuple(LEVELS),
                   default=None, metavar='LEVEL',
                   help=f'Log level: {", ".join(LEVELS)} (default: the '
                        f'tool\'s). -d/--debug = --log-level debug.')
    p.add_argument('--log', type=log_spec, action='append', default=None,
                   metavar='CAT=LEVEL[,...]',
                   help=f'Per-category levels; categories: '
                        f'{", ".join(CATEGORIES)}. Repeatable. The '
                        f'AIOMOQT_LOG environment variable takes the '
                        f'same spec; these flags win.')


def apply_logging(args, default=logging.WARNING):
    """Set levels from --log-level, -d/--debug, --log and AIOMOQT_LOG.
    Exits with the error on a bad AIOMOQT_LOG. Returns the level."""
    level = getattr(args, 'log_level', None)
    if level is None and getattr(args, 'debug', False):
        level = 'debug'
    spec = ','.join(getattr(args, 'log', None) or ())
    try:
        return configure_logging(level=level and LEVELS[level],
                                 spec=spec or None, default=default)
    except ValueError as e:
        raise SystemExit(f'error: {e}')


def add_interval(p):
    p.add_argument('-i', '--interval', type=float, default=DEFAULT_INTERVAL_S,
                   metavar='SECONDS',
                   help=f'Report interval seconds '
                        f'(default: {DEFAULT_INTERVAL_S:g})')


def _fc_window(names):
    """argparse type for --fc-window: bytes, or one of `names`."""
    if not names:
        return int

    def parse(value):
        if value in names:
            return value
        try:
            return int(value)
        except ValueError:
            raise argparse.ArgumentTypeError(
                f"bytes or {' or '.join(names)}, not {value!r}") from None
    return parse


def add_session(p, drafts=MOQT_DEFAULT_DRAFTS, fc_window_names=(),
                fc_window_help=''):
    """`drafts`, newest first: what the --draft help lists, and what the
    tool offers without --draft. `fc_window_names`: values --fc-window
    takes beside bytes, which `fc_window_help` explains."""
    p.add_argument('--draft', type=parse_draft_spec, default=None,
                   help='MoQT draft: '
                        f'{", ".join(map(str, sorted(drafts)))}; '
                        'a comma list offers several in order. Default: '
                        f'offer {",".join(map(str, drafts))}')
    p.add_argument('-k', '--insecure', action='store_true',
                   help='Accept any server certificate (self-signed relays)')
    p.add_argument('--keylogfile', type=str, default=None,
                   help='TLS secrets log (NSS Key Log Format) for '
                        'Wireshark decryption')
    p.add_argument('--cc-algo', type=str, default='bbr',
                   help='Congestion control (bbr | bbr1 | c4 | cubic | '
                        'dcubic | fast | newreno | prague). Default: bbr')
    p.add_argument('--cc-options', type=str, default=None, metavar='OPTS',
                   help='Option string for the congestion controller, e.g. '
                        'Q0.02: bbr sends bursts of 20 ms of pacing rate')
    add_batching(p)
    names = tuple(fc_window_names)
    p.add_argument('--fc-window', type=_fc_window(names), default=None,
                   metavar='|'.join(('BYTES', *names)),
                   help='QUIC flow-control window, per stream and per '
                        'connection; the receiver buffers this much per '
                        'stream. Above rate x RTT for long-RTT runs. '
                        'Default: 16 MiB'
                        + (f'. {_pct(fc_window_help)}' if fc_window_help
                           else ''))
    p.add_argument('--max-queued-bytes', type=int, default=None,
                   help='Aggregate publisher TX budget across ALL '
                        'streams. Default: aiopquic default (4 MiB). '
                        '0 disables.')
    p.add_argument('--max-inflight-bytes', type=int, default=None,
                   help='Per-stream TX budget. Default: aiomoqt default '
                        '(1 MiB). 0 disables.')
    p.add_argument('--quic-debug', action='store_true',
                   help='Verbose QUIC-layer logging')
    add_auth(p)
    add_client_cert(p)


def add_batching(p: argparse.ArgumentParser) -> None:
    """--batching; add_session includes it."""
    p.add_argument('--batching', action='store_true', default=None,
                   help='When pacing holds a connection back, send up to '
                        '10 packets at once instead of one or two')


def add_client_cert(p):
    """The certificate a dialer presents (mutual TLS)."""
    p.add_argument('--client-cert', type=str, default=None, metavar='FILE',
                   help='Client TLS certificate chain (PEM) to present to a '
                        'server that asks for one. With --client-key')
    p.add_argument('--client-key', type=str, default=None, metavar='FILE',
                   help='Key (PEM, unencrypted) of --client-cert')


def add_ca_file(p):
    """Dialers: the CA the servers they dial are verified against."""
    p.add_argument('--ca-file', type=str, default=None, metavar='FILE',
                   help='Verify the servers this end dials against this CA '
                        '(PEM) instead of the system\'s; -k verifies '
                        'nothing. Default: the system\'s')


def add_client_auth(p):
    """A listener's client-certificate check (mutual TLS)."""
    p.add_argument('--client-ca', type=str, default=None, metavar='FILE',
                   help='Require client TLS certificates signed by this CA '
                        '(PEM). Default: ask for none')
    p.add_argument('--client-auth', choices=('required', 'optional'),
                   default=None,
                   help='With --client-ca: optional also admits clients '
                        'that send no certificate. Default: required')


def _pem_file(flag, path):
    if not os.path.isfile(path):
        raise SystemExit(f"{flag}: no such file: {path}")
    return path


def client_cert_kwargs(args) -> dict:
    """MOQTClient client_cert/client_key from --client-cert/--client-key,
    and ca_file from --ca-file."""
    cert = getattr(args, 'client_cert', None)
    key = getattr(args, 'client_key', None)
    ca = getattr(args, 'ca_file', None)
    if (cert is None) != (key is None):
        raise SystemExit("--client-cert and --client-key: give both")
    kw = {} if ca is None else {'ca_file': _pem_file('--ca-file', ca)}
    if cert is None:
        return kw
    return {**kw, 'client_cert': _pem_file('--client-cert', cert),
            'client_key': _pem_file('--client-key', key)}


def client_auth_kwargs(args) -> dict:
    """MOQTServer client_ca/client_cert_required from --client-ca and
    --client-auth."""
    ca = getattr(args, 'client_ca', None)
    mode = getattr(args, 'client_auth', None)
    if ca is None:
        if mode is not None:
            raise SystemExit("--client-auth: needs --client-ca")
        return {}
    return {'client_ca': _pem_file('--client-ca', ca),
            'client_cert_required': mode != 'optional'}


def add_auth(p):
    p.add_argument('--auth-key', type=str, default=None, metavar='KID:SECRET',
                   help='Shared HMAC key for session admission: a client '
                        'presents a CAT granting everything, without expiry, '
                        'in SETUP; a listener requires one and checks each '
                        'request against its grants. Also '
                        f'{AUTH_KEY_ENV}. Default: no auth')
    p.add_argument('--auth-token-file', type=str, default=None,
                   metavar='PATH',
                   help='Present the token in PATH in SETUP instead of minting '
                        'one: raw bytes, or text starting base64: or hex:. '
                        'Read again at each connect. Client side only; not '
                        'with --auth-key')
    p.add_argument('--auth-token-type', type=int, default=None, metavar='N',
                   help="MOQT Auth Token Type of that CAT; must match the "
                        f"relay's. Also {AUTH_TYPE_ENV}. "
                        f"Default: {DEFAULT_TOKEN_TYPE}")


def auth_from_args(args, listen=False, dials=False):
    """The auth from --auth-key, --auth-token-file and --auth-token-type or
    their environment variables, or None. `listen`: for a MOQTServer, which
    takes no token file; `dials`: the tool also dials, presenting it."""
    spec = getattr(args, 'auth_key', None) or os.environ.get(AUTH_KEY_ENV)
    path = getattr(args, 'auth_token_file', None)
    if path and spec:
        raise SystemExit("--auth-token-file: not with --auth-key "
                         f"(or {AUTH_KEY_ENV})")
    if not (spec or path):
        return None
    if path and listen:
        if not dials:
            raise SystemExit("--auth-token-file: client side only; a "
                             "listener cannot verify with it")
        return None
    token_type = getattr(args, 'auth_token_type', None)
    flag = '--auth-token-file' if path else '--auth-key'
    try:
        if token_type is None:
            token_type = int(os.environ.get(AUTH_TYPE_ENV, DEFAULT_TOKEN_TYPE))
        if path:
            auth = TokenFileAuth(path, token_type)
            auth.read()
            return auth
        return CatAuth.parse(spec, token_type)
    except ValueError as e:
        raise SystemExit(f"{flag}: {e}") from None


def transport_kwargs(args, listen=False, dials=False) -> dict:
    """MOQTClient / MOQTServer transport kwargs from the --cc-algo,
    --cc-options, --batching, --fc-window, --max-queued-bytes,
    --max-inflight-bytes, --keepalive, --idle-timeout, auth and mutual TLS
    flags. An unset flag is left out so the library default applies;
    --max-inflight-bytes 0 maps to None (disabled). `listen` and `dials`
    as for auth_from_args."""
    kw = {}
    for attr, key in (('cc_algo', 'congestion_control_algorithm'),
                      ('cc_options', 'congestion_control_options'),
                      ('batching', 'batching'),
                      ('fc_window', 'flow_control_window'),
                      ('max_queued_bytes', 'tx_max_queued_bytes'),
                      ('keepalive', 'keep_alive_interval'),
                      ('idle_timeout', 'idle_timeout')):
        value = getattr(args, attr, None)
        if value is not None:
            kw[key] = value
    inflight = getattr(args, 'max_inflight_bytes', None)
    if inflight is not None:
        kw['tx_max_inflight_bytes'] = inflight or None
    auth = auth_from_args(args, listen, dials)
    if auth is not None:
        kw['auth'] = auth
    kw.update(client_auth_kwargs(args) if listen
              else client_cert_kwargs(args))
    return kw


def describe_transport(args) -> str:
    """One-line effective CC and TX budgets, for tool banners."""
    def budget(value, default):
        if value is None:
            return default
        return 'off' if value == 0 else f'{value} B'
    keepalive = getattr(args, 'keepalive', None)
    cc = getattr(args, 'cc_algo', None) or 'default'
    cc_options = getattr(args, 'cc_options', None)
    if cc_options:
        cc += f" {cc_options}"
    if getattr(args, 'batching', None):
        cc += " batching"
    return (f"cc={cc}  "
            f"queued={budget(getattr(args, 'max_queued_bytes', None), 'default')}  "
            f"inflight={budget(getattr(args, 'max_inflight_bytes', None), 'default')}  "
            f"window={getattr(args, 'fc_window', None) or 'default'}  "
            f"keepalive={'off' if not keepalive else f'{keepalive:g}s'}")


class _Keepalive(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        namespace.keepalive = values
        namespace.keepalive_given = True


class _IdleTimeout(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if values <= 0:
            parser.error(f'{option_string}: seconds, more than 0')
        namespace.idle_timeout = values
        if not getattr(namespace, 'keepalive_given', False):
            namespace.keepalive = values / 3


def add_keepalive(p, default=None):
    """--keepalive and --idle-timeout. default: keep-alive seconds, or
    None for off."""
    p.add_argument('--keepalive', type=float, default=default,
                   metavar='SECONDS', action=_Keepalive,
                   help='QUIC keep-alive interval seconds (PING), so a '
                        'flow-controlled quiet connection is not dropped '
                        'on idle timeout. 0 disables. Default: '
                        + ('off' if default is None else f'{default:g}')
                        + ', a third of --idle-timeout when that is given')
    p.add_argument('--idle-timeout', type=float, default=None,
                   metavar='SECONDS', action=_IdleTimeout,
                   help='QUIC idle timeout seconds; the connection uses '
                        'the smaller of both ends\'. picoquic caps its '
                        'retransmit backoff at idle/16, so a shorter one '
                        'resumes delivery sooner after an outage, and a '
                        'session is closed after SECONDS without a packet. '
                        'Default: the transport\'s, 30')


def add_fetch_history(p, default=0):
    """default: bytes of recent objects a published track keeps to
    answer FETCH; 0 refuses FETCH."""
    p.add_argument('--fetch-history', type=int, default=default,
                   metavar='BYTES',
                   help='Keep BYTES of recently published objects per '
                        'track to answer FETCH; 0 refuses FETCH. '
                        f'Default: {default}')


def add_session_metrics(p):
    p.add_argument('--session-metrics', action='store_true',
                   help='Experimental, d18+: serve this end\'s view of the '
                        'session (RTT, cwnd, loss, rates, objects) once a '
                        'second on the provisional .session/metrics track, '
                        'and subscribe to the peer\'s. Direct sessions only: '
                        'a relay refuses it.')


def add_session_analytics(p):
    p.add_argument('--session-analytics', action='store_true',
                   help='Experimental, d18+: serve this end\'s Metric '
                        'Reports (draft-marzot-moq-client-analytics) on '
                        'its .session/analytics track, and subscribe to the '
                        'relay\'s to answer its report request (aiomoqt-'
                        'relay --collect-session-analytics): the sets and '
                        'interval asked for, PUBLISHed when asked, else to '
                        'the relay\'s SUBSCRIBE. Default: off')


def add_session_analytics_request(p):
    """Clients serving their `.session/analytics`: the reportRequest their
    reports carry, asking the server for its metric sets."""
    p.add_argument('--session-analytics-request', type=str, default=None,
                   metavar='LIST',
                   help='With --session-analytics: ask the relay for these '
                        'comma-separated metric set types on its '
                        '.session/analytics track (reportRequest '
                        'metricSets); it sends its session set and those '
                        'of them its policy allows. Reaches a relay that '
                        'takes this end\'s reports (aiomoqt-relay '
                        '--collect-session-analytics). Default: no request')
    p.add_argument('--session-analytics-request-interval', type=float,
                   default=None, metavar='SECONDS',
                   help='With --session-analytics: ask the relay for a '
                        'report at most every SECONDS (reportRequest '
                        'reportInterval, sent in whole ms); 0.5 or more '
                        'suits most uses, and a loaded relay reports less '
                        'often. Default: the relay\'s')


def check_session_analytics_request(parser, args) -> None:
    """`args.report_request`: the map the add_session_analytics_request
    flags ask for, or None."""
    from aiomoqt.media import analytics as a
    sets = args.session_analytics_request
    interval = args.session_analytics_request_interval
    args.report_request = None
    if sets is None and interval is None:
        return
    if not args.session_analytics:
        flag = ('--session-analytics-request' if sets is not None
                else '--session-analytics-request-interval')
        parser.error(f'{flag} needs --session-analytics')
    request = {}
    if sets is not None:
        try:
            request['metricSets'] = list(a.parse_sets(sets))
        except ValueError as e:
            parser.error(f'--session-analytics-request: {e}')
    if interval is not None:
        try:
            request['reportInterval'] = a.report_interval_ms(interval)
        except ValueError:
            parser.error('--session-analytics-request-interval: finite, '
                         '1 ms or more (rounded to whole ms)')
    args.report_request = request


def _goaway_follow(value):
    try:
        return parse_goaway_follow(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from None


def add_goaway_follow(p):
    """--goaway-follow: None for any host, () for none, else a tuple of
    hosts (aiomoqt.utils.url.goaway_host_allowed())."""
    p.add_argument('--goaway-follow', type=_goaway_follow, default=None,
                   action=StoreGiven, metavar='any|none|HOST[,HOST...]',
                   help='Where a relay\'s GOAWAY may send this tool: any '
                        'host, none, or the hosts listed, each exact or '
                        '*.domain for the names under it. A host not '
                        'allowed is declined: the tool leaves that relay '
                        'and redials its own relay. With a list, a loopback, '
                        'private or link-local address is declined unless '
                        'its own relay is one too. Default: any')


def add_compat(p):
    p.add_argument('--compat', type=str, default='',
                   help='Comma-separated relay compat tolerances: '
                        'lenient-extensions (truncated trailing-'
                        'extensions block on control messages), '
                        'missing-request-credit (a d16 peer SETUP '
                        'without MAX_REQUEST_ID), all')


def add_msf_version(p):
    """The MSF version of the catalogs a tool publishes."""
    from aiomoqt.media.catalog import MSF_EMIT_VERSIONS, MSF_VERSION
    p.add_argument('--msf-version', choices=MSF_EMIT_VERSIONS,
                   default=MSF_VERSION,
                   help='MSF version of published catalogs: draft-02 = '
                        'draft-ietf-moq-msf-02, draft-01 = msf-01 for '
                        f'older players (default: {MSF_VERSION})')


def _pct(text: str) -> str:
    """`text` as argparse help, which formats % itself."""
    return text.replace('%', '%%')


def add_analytics_request(p):
    """Catalog publishers: ask subscribers for Metric Reports
    (draft-marzot-moq-client-analytics) and report on the same layout."""
    from aiomoqt.media import analytics as a
    p.add_argument('--analytics', action='store_true',
                   help='Ask subscribers for Metric Reports '
                        '(draft-marzot-moq-client-analytics) with a catalog '
                        'publishTracks entry, and report this end\'s own '
                        'on the same layout over each relay session')
    p.add_argument('--analytics-collector', type=str, default=None,
                   metavar='URI',
                   help='Subscribers report to this URI instead of on '
                        'their own session (the entry\'s connectionURI); '
                        'implies --analytics')
    p.add_argument('--analytics-namespace', type=str, default=None,
                   metavar='TEMPLATE',
                   help='Analytics track namespace; {ns} is -N, '
                        f'{_pct(a.REPORTER_ID_PLACEHOLDER)} each reporter\'s '
                        f'id and required (default: '
                        f'{_pct(a.DEFAULT_NAMESPACE)}); implies --analytics')
    p.add_argument('--analytics-track', type=str, default=None,
                   metavar='NAME',
                   help=f'Analytics track name (default: {a.DEFAULT_TRACK}); '
                        'implies --analytics')
    p.add_argument('--analytics-interval', type=float, default=None,
                   metavar='SECONDS',
                   help=f'Seconds between reports; 0.5 or more suits '
                        f'most players (default: '
                        f'{a.DEFAULT_INTERVAL_MS / 1000:g}); implies '
                        f'--analytics')
    p.add_argument('--analytics-sets', type=str, default=None,
                   metavar='LIST',
                   help='Comma-separated metric set types subscribers are '
                        'asked for; each sends those it has (default: every '
                        f'client set, {",".join(a.VIEWER_SETS)}); '
                        'implies --analytics')
    _add_simulate_player(p)


def _add_simulate_player(p):
    p.add_argument('--simulate-player', action='store_true',
                   help='Add values modelled from object counts, the '
                        'catalog or a playout model (frames, frame size, '
                        'jitter, playback) to Metric Reports, marked '
                        'simulated; for testing')


def check_analytics_request(parser, args) -> None:
    """Fill the add_analytics_request defaults; any of its flags turns
    --analytics on. `args.analytics_interval_ms`: the interval for the
    catalog's reportInterval and the reporter."""
    from aiomoqt.media import analytics as a
    given = (args.analytics_collector, args.analytics_namespace,
             args.analytics_track, args.analytics_interval,
             args.analytics_sets)
    args.analytics = args.analytics or any(v is not None for v in given)
    ns = args.analytics_namespace or a.DEFAULT_NAMESPACE
    problem = a.namespace_problem(ns)
    if problem:
        parser.error(f'--analytics-namespace: {problem}')
    args.analytics_namespace = ns
    args.analytics_track = args.analytics_track or a.DEFAULT_TRACK
    interval = args.analytics_interval
    if interval is None:
        interval = args.analytics_interval = a.DEFAULT_INTERVAL_MS / 1000
    try:
        args.analytics_interval_ms = a.report_interval_ms(interval)
    except ValueError:
        parser.error('--analytics-interval: finite, 1 ms or more '
                     '(rounded to whole ms)')
    try:
        args.analytics_sets = (a.parse_sets(args.analytics_sets)
                               if args.analytics_sets is not None
                               else a.VIEWER_SETS)
    except ValueError as e:
        parser.error(f'--analytics-sets: {e}')


def add_analytics_reporting(p):
    """Catalog subscribers: report as the catalog's analytics entry asks."""
    p.add_argument('--analytics', choices=('auto', 'off'), default='off',
                   help='auto: send Metric Reports (draft-marzot-moq-client-'
                        'analytics) where and as the catalog asks for them; '
                        'off: never, also when the catalog asks (default: '
                        'off)')
    _add_simulate_player(p)


def add_analytics_allow(p):
    """Media tools: the collection points Metric Reports may go to."""
    p.add_argument('--analytics-allow', action='append', default=None,
                   metavar='HOST',
                   help='A collection point host Metric Reports may go to '
                        'besides the relay\'s own, when a catalog, a '
                        'relay\'s report request (verified sessions only), '
                        'a REDIRECT or a GOAWAY names it; * for any. '
                        'Repeatable')


def add_split_role(p):
    """For tools that can run one end or both. --role says which end(s);
    --mp says whether to spread that role across processes; URL presence
    says whether the peer is a remote relay."""
    p.add_argument('--role', choices=('both', 'pub', 'sub'),
                   default='both',
                   help='Which end(s) this process runs (default: both)')
    p.add_argument('--mp', action='store_true',
                   help='Run this role across separate processes '
                        'instead of one')


def add_timestamps(p):
    """Publisher timing properties for generated objects."""
    g = p.add_argument_group('timestamp writing')
    g.add_argument('--timestamps', choices=('loc', 'frindell', 'both'),
                   default='loc',
                   help='Object timestamps: loc = LOC TIMESTAMP 0x10 '
                        '(default); frindell = draft-frindell-moq-'
                        'timestamp Track Properties (TIMESCALE, and with '
                        '-r a TIMESTAMP_MAPPING) plus OBJECT_TIMESTAMP '
                        '(a correction when paced, explicit with -r 0); '
                        'both = frindell plus 0x10')


def add_timestamp_checking(p, default='cancel', default_help=None):
    """Subscriber policy for timing properties that break
    draft-frindell-moq-timestamp."""
    g = p.add_argument_group('timestamp checking')
    g.add_argument('--timestamp-errors', choices=('cancel', 'report'),
                   default=default,
                   help='Malformed timestamp properties: cancel the '
                        'subscription (MOQT §12.1) or report them and keep '
                        f'receiving (default: {default_help or default})')


# -- fabric ----------------------------------------------------------

def peer_address(value):
    """argparse type for --peer HOST[:PORT], [V6]:PORT for IPv6:
    (host, port)."""
    host, port = value, str(MOQ_FABRIC_PORT)
    if value.startswith('['):
        host, sep, rest = value[1:].partition(']')
        if not sep or (rest and not rest.startswith(':')):
            raise argparse.ArgumentTypeError(f'bad peer {value!r}')
        port = rest[1:] or port
    elif value.count(':') == 1:
        host, port = value.split(':')
    if not host or not port.isdigit() or not 0 < int(port) < 65536:
        raise argparse.ArgumentTypeError(
            f'bad peer {value!r}: HOST[:PORT] or [V6]:PORT')
    return host, int(port)


def add_fabric_node(p, metric=LEAF_METRIC):
    """moq-fabric node: peers to dial and identity."""
    p.add_argument('--peer', action='append', type=peer_address,
                   default=None, metavar='HOST[:PORT]',
                   help=f'Peer to dial, raw QUIC (ALPN moq-fabric); '
                        f'repeatable. Re-dialed after a close. Default '
                        f'port {MOQ_FABRIC_PORT}')
    p.add_argument('--node-id', type=str, default=None, metavar='ID|LABEL',
                   help='Node id as high:low (each a uint32 or u16.u16, '
                        'e.g. 9.9:1), or a contact LABEL, whose id is the '
                        'one moq-fabric derives from it, the same on every '
                        "start. Default: the tool's label with a fresh id "
                        'each start')
    p.add_argument('--node-metric', type=int, default=metric,
                   help=f'Metric advertised for this node; peers prefer '
                        f'lower path sums (default: {metric}; '
                        f'{LEAF_METRIC} routes no path through it)')


def add_moq_fabric_listener(p, port=MOQ_FABRIC_PORT):
    """moq-fabric listener: address and TLS identity."""
    p.add_argument('--bind', type=str, default=None,
                   help='Bind address (default: all interfaces, IPv4 and IPv6)')
    p.add_argument('-p', '--port', type=int, default=port,
                   help=f'Listen port; 0: do not listen (default: {port})')
    _add_cert_key(p)


def add_tls(p):
    """Listener certificate and key, and its client-certificate check."""
    _add_cert_key(p)
    add_client_auth(p)


def _add_cert_key(p):
    p.add_argument('--cert', type=str, default=None,
                   help='Listener TLS certificate (default: certs/cert.pem '
                        'in the source tree, else a generated self-signed '
                        'one)')
    p.add_argument('--key', type=str, default=None,
                   help='Listener TLS key (default: beside --cert)')


def add_moq_fabric(p, port=MOQ_FABRIC_PORT):
    """A standalone moq-fabric leaf: node flags and its own listener."""
    add_fabric_node(p)
    add_moq_fabric_listener(p, port=port)


# -- validation ------------------------------------------------------

def check_datagram(parser, args):
    """-D validity: the object fits one DATAGRAM frame."""
    if not getattr(args, 'datagram', False):
        return
    size = getattr(args, 'object_size', 0)
    if size > DGRAM_MAX_OBJECT:
        parser.error(
            f'-D/--datagram: object-size {size} can never fit a DATAGRAM '
            f'frame (max ~{DGRAM_MAX_OBJECT} B; frames cannot fragment)')


# --audio: AAC at 128 kbps, 1024-sample frames at 48 kHz.
AUDIO_RATE = 48000 / 1024
AUDIO_OBJECT_SIZE = 341
CATALOG_RATE = 1.0
CATALOG_OBJECT_SIZE = 512
AUDIO_FRAMES_PER_GROUP = 10


def add_side_tracks(p):
    """--audio and --catalog: tracks beside --video."""
    p.add_argument('--audio', action='store_true',
                   help="With --video: also 'audio', "
                        f"{AUDIO_OBJECT_SIZE} B objects at {AUDIO_RATE:g}/s "
                        "(AAC, 128 kbps); with -D, as ObjectDatagrams")
    p.add_argument('--audio-frames-per-group', type=int, default=None,
                   metavar='N',
                   help='With --audio: N audio objects per group, one '
                        'subgroup stream per group, 1-100 (default: '
                        f'{AUDIO_FRAMES_PER_GROUP}; with -D, 1)')
    p.add_argument('--catalog', action='store_true',
                   help="With --video: also 'catalog', "
                        f"{CATALOG_OBJECT_SIZE} B objects at {CATALOG_RATE:g}/s, "
                        "one object per group. With --audio or --catalog, -T "
                        "defaults to 'video'")


def check_side_tracks(parser, args):
    """--audio/--catalog validity and -T's default, before check_video.
    With --video, -D applies to the --audio track. Sets args.side_tracks
    and resolves args.audio_frames_per_group."""
    side = [n for n in ('audio', 'catalog') if getattr(args, n)]
    for name in side:
        if not args.video:
            parser.error(f'--{name} needs --video')
    n = args.audio_frames_per_group
    if n is not None:
        if not args.audio:
            parser.error('--audio-frames-per-group needs --audio')
        if not 1 <= n <= 100:
            parser.error('--audio-frames-per-group must be 1-100')
    args.audio_datagram = bool(args.video and args.audio
                               and getattr(args, 'datagram', False))
    if args.audio_datagram:
        args.datagram = False
        given(args).discard('datagram')
    if args.audio and n is None:
        args.audio_frames_per_group = (1 if args.audio_datagram
                                       else AUDIO_FRAMES_PER_GROUP)
    if side and args.trackname is None:
        args.trackname = 'video'
    if args.trackname in side:
        parser.error(f"-T {args.trackname} clashes with --{args.trackname}")
    args.side_tracks = side_track_shapes(args)


def side_track_shapes(args):
    """(name, object size, objects/s, as datagrams) per side track."""
    shapes = ([('catalog', CATALOG_OBJECT_SIZE, CATALOG_RATE, False)]
              if args.catalog else [])
    if args.audio:
        shapes.append(('audio', AUDIO_OBJECT_SIZE, AUDIO_RATE,
                       args.audio_datagram))
    return shapes


def side_tracks_mbps(shapes):
    return sum(size * 8 * rate for _, size, rate, _ in shapes) / 1e6


def check_video(parser, args):
    """--video: refuse the flags a profile replaces (-s, -P, -D); -r and
    -g keep their meaning as frame rate and GOP length. Sets object_size
    to the profile's mean frame size and streams to 1."""
    if not getattr(args, 'video', None):
        return
    clash = [flag for flag, dest in (('-s', 'object_size'),
                                     ('-P', 'streams'), ('-D', 'datagram'))
             if dest in given(args)]
    if clash:
        parser.error(f"--video cannot be combined with {', '.join(clash)}: "
                     "the profile sets each frame's size and sends one "
                     "subgroup stream")
    fps = args.rate if 'rate' in given(args) else VIDEO_FPS
    if fps <= 0:
        parser.error('--video needs a frame rate: -r must be above 0')
    gop = (args.group_size if 'group_size' in given(args)
           else max(1, round(fps)))
    if gop < 1:
        parser.error('--video: -g must be at least 1 frame')
    from aiomoqt.track import VideoTrack
    if hasattr(args, 'rate'):
        args.rate = fps
    args.video_fps = fps
    args.group_size = gop
    args.streams = 1
    args.object_size = VideoTrack.mean_object_size(args.video, gop)


def check_url_vs_listener(parser, args):
    """A URL means you dial; listener flags mean you bind. Never both."""
    if not getattr(args, 'url', None):
        return
    for flag, attr in (('-Q', 'quic'), ('-W', 'wt'),
                       ('--loopback', 'loopback')):
        if getattr(args, attr, None):
            parser.error(
                f'{flag} is a listener option and cannot be combined '
                f'with a URL — a URL says where to dial, listener '
                f'options say what to bind')
