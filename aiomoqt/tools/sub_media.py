#!/usr/bin/env python3
"""LOC/MSF media subscriber — consumes an MSF broadcast and writes
playable files, or pipes one track straight into a player.

  %(prog)s moqt://localhost:4433/ -N demo/live -t 30 --out ./media-out

  # no relay: listen, and let the publisher dial in
  %(prog)s -Q -p 4433 -N demo/live --analyze -i 5
  pub_media moqt://HOST:4433/ -k -N demo/live --pub-ns --mp4 clip.mp4

With -Q/-W instead of a URL, sub_media listens and takes the first
publisher session to dial it; once that session announces -N
(PUBLISH_NAMESPACE, pub_media --pub-ns) it runs as a dialed run does.
It waits for that session without limit; -t counts from its arrival.
One publisher session at a time: when it closes, the next one to
announce -N (pub_media --reconnect) takes its place, the tracks are
subscribed again through it and the run goes on, counting a reconnect.
A restarted publisher whose groups start again below those seen is
taken from its first object; a track it does not publish yet is asked
for again, 0.5 s later and then up to every 5 s, while it is up.

Reads the catalog track, subscribes every media track it describes
(--packaging narrows to one packaging), and writes:
  <out>/video.h264   Annex-B elementary stream (SPS/PPS injected from
                     the catalog/wire decoder config at keyframes);
                     <name>.h264 when several LOC video tracks
  <out>/audio.aac    ADTS AAC (an mp4 or MPEG-TS source's audio)
  <out>/audio.wav    pcm-s16 (the tone) with header from the catalog
                     track entry
  <out>/<role>.mp4   fMP4 for CMAF and LOCMAF tracks (LOCMAF objects
                     rebuilt to CMAF chunks); <name>.mp4 when several
                     tracks share a role
  <out>/<name>.ts    the TS packets of an mpeg2ts (MSFTS) track

On exit it prints one line per track: `name: N frames, R rejected`.
It exits 1 when no object arrived on any track, unless interrupted.
A catalog with isComplete, the publisher's end of the broadcast (msf-01
§11.3), ends the run once the tracks' data has drained.

Play them:  ffplay video.h264   /   ffplay audio.aac (or audio.wav)

-t N stops a run that writes files N + 5 s after its tracks are
subscribed; --analyze and the mpeg2ts outputs stop at N.

Live piping (--pipe sends that track's raw stream to stdout, status
goes to stderr; the other track still writes to --out):

  %(prog)s URL -N demo/live --pipe video | \\
      ffplay -fflags nobuffer -flags low_delay -probesize 32 -f h264 -i -
  %(prog)s URL -N demo/live --pipe audio | \\
      ffplay -f s16le -ar 48000 -ch_layout stereo -i -

MPEG-TS out (--ts-out): the packets of one mpeg2ts track, in Group and
Object order as its objects arrive, to a file, stdout (-) or UDP, seven
packets to a datagram; with --ts-playout MS, each at its PCR time behind
an MS buffer. --analyze on that track writes a JSON line per -i interval,
each followed by the summary so far, and the run's summary at the end
(SIGTERM too): CC errors, PCR, delay variation, late packets and output
breaks at the buffer and at 100 to 1000 ms, object loss, and the delay
from the publisher's wall clock when it gives one (clocks must agree).

  %(prog)s URL -N contrib/feed --ts-out udp://127.0.0.1:6000
  %(prog)s URL -N contrib/feed --ts-out udp://127.0.0.1:6000 \\
      --ts-playout 300 --analyze -i 5 --report rx.jsonl

Several relays (--ha, two or more URLs): one broadcast that a publisher
sends to each, byte for byte with the same Group and Object IDs, as one
output: the mpeg2ts track with --ts-out, --ts-playout or
--arrival-log, else every media track it selects, to --out, --pipe,
--frame-log or --analyze. merge subscribes through every relay and
keeps the first copy of each Object (N times the bandwidth, no stall
while one is left); failover subscribes through the first relay up and
keeps the rest as standbys in the order given, switching to the first
live one when the active one is lost (its session closes, a GOAWAY, or
no Object for a group's time) and FETCHing the Objects missed. A lost
relay is re-dialed and rejoins; media tracks take the catalog through
every relay up. A publisher that restarts and numbers its groups from 0
again is taken from its new groups, once they are plainly its: a
relay's new subscription starting below the groups kept while no other
carries the track, or a group's time of nothing else from the relays.
mpeg2ts --analyze rows gain an "ha" block, one entry per relay; the exit
lines give the same per relay.

  %(prog)s moqt://relay-a:4433/ moqt://relay-b:4433/ --ha merge \
      -N contrib/feed --ts-out udp://127.0.0.1:6000 --repair 500
  %(prog)s moqt://relay-a:4433/ moqt://relay-b:4433/ --ha failover \
      -N contrib/feed --ts-out udp://127.0.0.1:6000 --analyze -i 5
  %(prog)s moqt://relay-a:4433/ moqt://relay-b:4433/ --ha merge \
      -N demo/live --out ./media-out

Frame log (--frame-log): a JSON line per LOC frame received, keyed by the
sha1 of its payload, the bytes aiomoqt's TS demuxer yields for that frame
of a pub_media --ts source.

Delivery analysis (--analyze writes no media): measures whether the
network delivered the stream well enough to play, without decoding it.
One block per -i interval, then a summary; --report adds CSV.

  %(prog)s URL -N demo/live --analyze -t 60 -i 5 --report run.csv

Latency (ts_skew) is receive wall clock minus the publisher timestamp:
it carries the clock offset between publisher and subscriber when they
run on different machines. Jitter, the playout model and cross-track
skew are built from differences and do not.

Session metrics (--session-metrics, d18+, experimental): on a direct
session each end serves its view of it on the provisional
.session/metrics track and reads the peer's; this end adds
objects_received, objects_lost, objects_late, ts_packets_late and
playout_buffer_ms where it counts them. --report rows gain local_<field>
and peer_<field> CSV columns, or a "session_metrics": {"local", "peer"}
object on each JSON line.
"""
import asyncio
import contextlib
import csv
import functools
import hashlib
import json
import math
import os
import signal
import sys
import time
import wave
import weakref
from typing import Any, Callable, Dict, Optional, Union

from aiomoqt.client import FINAL_REPORT_S, MOQTClient
from aiomoqt.request_stats import RESPONSE_TIME_BOUNDS
from aiomoqt.server import MOQTServer
from aiomoqt.session_analytics import (FinalDelivery, SessionAnalytics,
                                       SessionNumbers)
from aiomoqt.session_metrics import SNAPSHOT_FIELDS
from aiomoqt.track import SubscribedTrack, TrackEndKind
from aiomoqt.media import MediaSubscriber, MsftsTrackSubscriber
from aiomoqt.media.broadcast import (
    FAILOVER, HA_MODES, MERGE, MediaFeeds, MsftsFeeds,
)
from aiomoqt.media.catalog import (
    MEDIA_PACKAGINGS, PACKAGING_CMAF, PACKAGING_LOC, PACKAGING_LOCMAF,
    PACKAGING_MEDIA_TIMELINE, PACKAGING_MPEG2TS, Catalog,
)
from aiomoqt.media.cmaf import init_timescale
from aiomoqt.media import analytics, msfts, tsplayout
from aiomoqt.media.loc import LOC_PROP_TIMESCALE
from aiomoqt.media.msfts import MODE_ES_PACKETS, TS_PACKET
from aiomoqt.media.udp import UdpOutput, is_udp_url, parse_udp_url
from aiomoqt.messages.subscribe import SubscribeDone
from aiomoqt.types import (MOQTMessageType, MOQTRequestError,
                           RequestErrorCode, SessionCloseCode)
from aiomoqt.media.sources import (
    IvfWriter, adts_frame, as_annexb, avcc_param_sets,
)
from aiomoqt.cat import DEFAULT_TOKEN_TYPE
from aiomoqt.utils import cli as _cli
from aiomoqt.utils.certs import ensure_self_signed, find_cert, find_key
from aiomoqt.utils.media_stats import (
    CSV_FIELDS, MediaAnalysis, csv_row, format_interval, format_summary,
    interval_header, wall_clock_us,
)
from aiomoqt.utils.hostinfo import CPU_FIELDS, cpu_fields, cpu_summary
from aiomoqt.utils.logger import get_logger
from aiomoqt.utils.timing import (
    SOURCE_FRINDELL, TimestampMalformed, capture_time_us,
)
from aiomoqt.utils.url import goaway_urls, parse_relay_url
from aiomoqt.utils.workers import follow_session_analytics

logger = get_logger(__name__)

# After a closing catalog: the longest wait for the tracks to end, then
# the quiet that marks their last objects in.
_END_WAIT_S = 5.0
_END_QUIET_S = 0.3
# --ha: a lost relay is re-dialed 1, 2, 4 ... s apart, at most this.
_REDIAL_MAX_S = 30.0
# --ha: a dial that sets up no session in this long has failed.
_DIAL_TIMEOUT_S = 4.0
# After a GOAWAY without --ha: how long past the old session's end the next
# relay is looked for, the wait between tries, and how long the old relay is
# kept once the new one delivers.
_FOLLOW_S = 10.0
_FOLLOW_RETRY_S = 1.0
_HAND_OVER_TAIL_S = 1.0
# At start, without --ha: how many GOAWAYs are followed to another relay,
# and how long a refusal waits for the GOAWAY behind it.
_START_MOVES = 3
_GOAWAY_WAIT_S = 0.5
# --ha failover without --repair: how long each FETCH of the Objects a
# switch skipped may take (LOC tracks wait that long for them).
FAILOVER_REPAIR_MS = 2000
# --ha without --keepalive: PING interval that keeps an idle standby
# session under a relay's idle timeout.
HA_KEEPALIVE_S = 10.0
# -Q/-W: the feeds key of the publisher session.
_PUBLISHER = 'publisher'
# TS lane: frames kept for its track until it starts.
_EARLY_MAX = 4096


def parse_args():
    parser = _cli.make_parser(
        'LOC/MSF media subscriber (catalog-driven, writes playable '
        'files)', epilog=__doc__)
    _cli.add_optional_endpoints(parser)
    listen = parser.add_argument_group(
        'listen for the publisher (instead of a URL)')
    _cli.add_listener(listen)
    _cli.add_tls(listen)
    _cli.add_identity(parser, namespace='demo/live')
    parser.add_argument('--discover', action='store_true',
                        help='Treat -N as a namespace prefix and find the '
                             'broadcast published under it (d18). Lets a '
                             'subscriber attach to a per-run namespace '
                             'like aiomoqt/demo-<rand4> without being told '
                             'which one.')
    parser.add_argument('--packaging', choices=MEDIA_PACKAGINGS,
                        default=None,
                        help='Subscribe only catalog tracks of this '
                             'packaging (default: every media track)')
    parser.add_argument('--out', type=str, default='./media-out',
                        help='Output directory (default: ./media-out)')
    parser.add_argument('--pipe', choices=('video', 'audio'), default=None,
                        help='Stream this track raw to stdout for piping '
                             'into a player (video: Annex-B h264; audio: '
                             's16le pcm). Status moves to stderr; the '
                             'other track still writes to --out.')
    parser.add_argument('--ts-out', type=str, default=None, metavar='URL',
                        help='Write the TS packets of the mpeg2ts (MSFTS) '
                             'track to udp://HOST:PORT (seven packets a '
                             'datagram), a file, or - for stdout, in Group '
                             'and Object order as objects arrive. Subscribes '
                             'that track only, and the one a catalog '
                             'replaces it with; -T picks one of several. '
                             'LOC tracks are refused.')
    ts_group = parser.add_argument_group('MPEG-TS (mpeg2ts tracks)')
    ts_group.add_argument(
        '--ts-playout', type=int, default=None, metavar='MS',
        help='With --ts-out: release each TS packet at its PCR time behind '
             'a fixed buffer of MS: the first live PCR\'s arrival + MS + (PCR '
             '- that PCR) / 27 MHz, across PCR discontinuities. Joining '
             'partway into a group, what is already due of its start goes '
             'out at once. For the first 2 to 10 s the clock moves forward '
             'as live data the join held up catches up, or back (a '
             're-buffer) if live stays later than MS. '
             'Default: as objects arrive.')
    ts_group.add_argument(
        '--repair', type=int, default=0, metavar='MS',
        help='FETCH the Objects the subscription will not deliver (the rest '
             'of a group whose stream was reset other than by '
             '--delivery-timeout, groups skipped over) from the publisher '
             'while they can still arrive before the output passes them: '
             'one subscriber priority below live, only while the time left '
             'exceeds the smoothed RTT, each FETCH for up to MS; an mpeg2ts '
             'track\'s output waits for one no longer than its own hold. '
             'Covers an mpeg2ts track, and LOC, CMAF and LOCMAF tracks with '
             '--ha, with -Q/-W, or through one relay when no mpeg2ts track '
             'is subscribed. The publisher must keep history (pub_media '
             '--fetch-history). Default: 0, no repair')
    ts_group.add_argument(
        '--fec', action='store_true',
        help='Experimental. Take the Reed-Solomon repair tracks the '
             'catalog lists for the mpeg2ts track (pub_media --fec-repair; '
             'draft-ramadan-moq-fec-core-01) and rebuild lost objects from '
             'them before the output passes them. Not with --ha or -Q/-W, '
             'and --on-done resubscribe leaves that track out; the run '
             'ends with its session, also after a relay GOAWAY')
    ts_group.add_argument(
        '--ha', choices=HA_MODES, default=None,
        help='Several URLs: relays carrying the same broadcast, its mpeg2ts '
             'track (or with no mpeg2ts flag, its media tracks) received as '
             'one. merge: subscribe through every relay '
             'and keep the first copy of each Object. failover: subscribe '
             'through one, keep the others as standbys in the order given, '
             'switch to the first live one when it is lost and FETCH what '
             'it missed (--repair, default '
             f'{FAILOVER_REPAIR_MS} ms here). A lost relay is re-dialed '
             'and rejoins. --keepalive defaults to '
             f'{HA_KEEPALIVE_S:g} s here')
    ts_group.add_argument(
        '--ts-late', choices=('drop', 'emit'), default='drop',
        help='A packet past its release time: drop it (default) or emit it '
             'at once, as in the first 2 to 10 s of a join; counted late '
             'either way')
    ts_group.add_argument(
        '--break-ms', type=int, default=tsplayout.BREAK_MS, metavar='MS',
        help='A gap of MS or more in the released media is an output '
             f'break (default: {tsplayout.BREAK_MS})')
    ts_group.add_argument(
        '--arrival-log', type=str, default=None, metavar='FILE',
        help='Write a JSON line per PCR: pcr (27 MHz), arrival_ns and '
             'release_ns, wall clock; src (live, fetch or, with --fec, '
             'fec) and rx_ns, its '
             'object\'s network arrival, wall clock. Also a line per '
             'object as it is received, before ordering, and as it is '
             'output or discarded: event, track, group, subgroup, object, '
             'size, rx_ns, src, then at_ns and, when discarded, the reason '
             '(late, early, rejected or duplicate)')
    parser.add_argument('--frame-log', type=str, default=None,
                        metavar='FILE',
                        help='Write a JSON line per LOC frame received: '
                             'track, group, object, key, size, sha1 of the '
                             'payload (as aiomoqt\'s TS demuxer yields the '
                             'frame) and arrival_ns, wall clock')
    parser.add_argument('--show-catalog', action='store_true',
                        help='Print the full catalog JSON (and every '
                             'applied update) to stderr')
    parser.add_argument('--inspect', type=int, default=0, metavar='N',
                        help='Print per-frame wire detail for the first '
                             'N frames of each track (group/object ids, '
                             'size, key, property ids, ts_skew). ts_skew '
                             'is n/a for media-time timestamps')
    parser.add_argument('--analyze', action='store_true',
                        help='Measure delivery instead of writing media: '
                             'per track latency (ts_skew p50/p95/max), '
                             'RFC 3550 jitter, loss/reorder/duplicates, '
                             'group integrity, keyframe cost, bitrate, '
                             'and a playout model (would-be late / '
                             'underrun, buffer). ts_skew carries the '
                             'clock offset when publisher and subscriber '
                             'are on different machines; jitter does '
                             'not. --out is ignored. On an mpeg2ts track: '
                             'a JSON line per interval and a summary (TS '
                             'packets, CC errors, PCR, delay variation, '
                             'late packets and breaks at several buffers), '
                             'beside --ts-out if given.')
    parser.add_argument('--target-latency', type=int, default=None,
                        metavar='MS',
                        help='Playout cushion for --analyze and '
                             '--simulate-player; overrides the catalog '
                             'targetLatency (default: catalog, else 500)')
    _cli.add_delivery_timeout(parser)
    _cli.add_on_done(parser)
    parser.add_argument('--playout-deadline', type=int, default=None,
                        metavar='MS',
                        help='Receiver playout deadline: each mpeg2ts object '
                             '(and each LOC object held behind a repair) '
                             'is due its media time plus MS; a gap is '
                             'skipped once an object held behind it is due, '
                             'and --repair asks only for what can arrive by '
                             f'then. 0 sets none: the output waits '
                             f'{msfts.HOLD_S:g} s for a gap. Default: '
                             '--delivery-timeout')
    parser.add_argument('--report', type=str, default=None, metavar='PATH',
                        help='With --analyze: write interval and summary '
                             'rows as CSV to PATH (- = stdout); JSON lines '
                             'for an mpeg2ts track')
    _cli.add_run(parser)
    _cli.add_interval(parser)
    _cli.add_session(parser)
    _cli.add_ca_file(parser)
    _cli.add_keepalive(parser)
    _cli.add_session_metrics(parser)
    _cli.add_session_analytics(parser)
    _cli.add_session_analytics_request(parser)
    _cli.add_analytics_reporting(parser)
    _cli.add_analytics_allow(parser)
    _cli.add_timestamp_checking(parser, default=None,
                                default_help='report with --analyze, '
                                             'else cancel')
    _cli.add_logging(parser)
    _cli.add_help(parser)
    args = parser.parse_args()
    args.urls = list(args.url or [])
    args.url = args.urls[0] if args.urls else None
    _cli.check_url_vs_listener(parser, args)
    if len(args.urls) > 1 and not args.ha:
        parser.error('several URLs: give --ha merge or --ha failover')
    if args.ha:
        if len(args.urls) < 2:
            parser.error('--ha needs two or more relay URLs')
        if len(set(args.urls)) != len(args.urls):
            parser.error('--ha: each relay URL once')
        if args.ha == FAILOVER and not args.repair:
            args.repair = FAILOVER_REPAIR_MS
        if args.keepalive is None:
            args.keepalive = HA_KEEPALIVE_S
    args.listen = bool(args.quic or args.wt)
    if not (args.url or args.listen):
        parser.error('give a URL to dial, or -Q/-W to listen for the '
                     'publisher')
    for flag, on in (('--cert', args.cert), ('--key', args.key),
                     ('--client-ca', args.client_ca),
                     ('--client-auth', args.client_auth)):
        if on and not args.listen:
            parser.error(f'{flag} applies to -Q/-W only')
    if args.listen and args.discover:
        parser.error('--discover asks a relay; with -Q/-W the publisher '
                     'announces -N')
    if args.listen and args.session_analytics:
        parser.error('--session-analytics is for sessions to a relay: not '
                     'with -Q/-W')
    _cli.check_session_analytics_request(parser, args)
    if args.analyze and args.pipe:
        parser.error('--analyze writes no media; drop --pipe')
    if args.report and not args.analyze:
        parser.error('--report requires --analyze')
    if args.repair < 0:
        parser.error('--repair: milliseconds, or 0 for none')
    if args.fec and (args.ha or args.listen):
        parser.error('--fec takes one relay or publisher: not with --ha '
                     'or -Q/-W')
    if args.on_done == _cli.ON_DONE_RESUBSCRIBE and (args.ha or args.listen):
        parser.error('--on-done resubscribe takes one relay: not with --ha '
                     'or -Q/-W')
    _cli.check_delivery_timeout(parser, args)
    if args.playout_deadline is None:
        args.playout_deadline = args.delivery_timeout
    elif args.playout_deadline < 0:
        parser.error('--playout-deadline: milliseconds, or 0 for none')
    if args.ts_playout is not None:
        if args.ts_playout <= 0:
            parser.error('--ts-playout must be positive')
        if not (args.ts_out or args.analyze):
            parser.error('--ts-playout needs --ts-out or --analyze')
    if args.break_ms <= 0:
        parser.error('--break-ms must be positive')
    if args.ts_out:
        if args.packaging is not None:
            parser.error('--ts-out subscribes the mpeg2ts track; drop '
                         '--packaging')
        if args.ts_out == '-' and args.pipe:
            parser.error('--ts-out - and --pipe both write stdout')
        if is_udp_url(args.ts_out):
            try:
                parse_udp_url(args.ts_out, listen=False)
            except ValueError as e:
                parser.error(f'--ts-out: {e}')
    if args.interval <= 0:
        parser.error('-i/--interval must be > 0')
    return args


_CHUNKED = (PACKAGING_CMAF, PACKAGING_LOCMAF)


class _Writers:
    """Per-track sinks: LOC video → Annex-B .h264 (video.h264, or
    <name>.h264 when several wanted LOC video tracks), pcm audio → .wav,
    CMAF and LOCMAF → fMP4 (<role>.mp4, or <name>.mp4 when several wanted
    tracks share the role), mpeg2ts → its packets (<name>.ts). One track
    may stream raw to stdout instead (pipe_role)."""

    def __init__(self, out_dir: str, subscriber: MediaSubscriber,
                 pipe_role: str = None, wanted=None):
        self.out = out_dir
        self.sub = subscriber
        self.pipe_role = pipe_role
        self.wanted = wanted or (lambda entry: True)
        self.ts = {}
        self.ts_bytes = {}
        self.h264 = {}
        self.ivf = None
        self.wav = None
        self.aac = None
        self.cmaf = {}
        self.counts = {}
        self.pipe_closed = False
        self.closed = False

    def _pipe(self, data: bytes) -> None:
        try:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()
        except (BrokenPipeError, ValueError):
            self.pipe_closed = True

    def on_frame(self, name, frame, group_id, object_id):
        if self.closed:
            return  # late frame during teardown
        self.counts[name] = self.counts.get(name, 0) + 1
        entry = self.sub.catalog.find(name) if self.sub.catalog else None
        role = entry.role if entry else None
        if entry is not None and entry.packaging == PACKAGING_MPEG2TS:
            sink = self.ts.get(name)
            if sink is None:
                sink = self.ts[name] = open(
                    os.path.join(self.out, f'{entry.name}.ts'), 'wb',
                    buffering=0)
            sink.write(frame.payload)
            self.ts_bytes[name] = (self.ts_bytes.get(name, 0)
                                   + len(frame.payload))
            return
        if entry is not None and entry.packaging in _CHUNKED:
            # CMAF chunks pass through verbatim; init segment (CMAF
            # header) from the catalog prefixes the fMP4 sink.
            init = self.sub.catalog.resolve_init(entry)
            if self.pipe_role == role:
                if name not in self.cmaf:
                    self.cmaf[name] = sys.stdout.buffer
                    if init:
                        self._pipe(init)
                self._pipe(frame.payload)
                return
            fh = self.cmaf.get(name)
            if fh is None:
                fh = open(os.path.join(self.out,
                                       f'{self._stem(entry)}.mp4'), 'wb')
                self.cmaf[name] = fh
                if init:
                    fh.write(init)
            fh.write(frame.payload)
            return
        if role == 'video' and (entry.codec or '').startswith('av01'):
            # AV1 temporal units pass through verbatim; IVF wraps them
            # into an ffplay-playable stream (config OBUs are in-band).
            if self.pipe_role == 'video':
                if self.ivf is None:
                    self.ivf = IvfWriter(sys.stdout.buffer, entry.width,
                                         entry.height, entry.framerate)
                try:
                    self.ivf.add(frame.payload)
                    sys.stdout.buffer.flush()
                except (BrokenPipeError, ValueError):
                    self.pipe_closed = True
                return
            if self.ivf is None:
                self.ivf = IvfWriter(
                    open(os.path.join(self.out, 'video.ivf'), 'wb'),
                    entry.width, entry.height, entry.framerate)
            self.ivf.add(frame.payload)
        elif role == 'video':
            config = self.sub.tracks[name].config
            param_sets = (avcc_param_sets(config)
                          if frame.key_frame and config else b'')
            if self.pipe_role == 'video':
                self._pipe(param_sets + as_annexb(frame.payload))
                return
            fh = self.h264.get(name)
            if fh is None:
                fh = self.h264[name] = open(
                    os.path.join(self.out, f'{self._h264_stem(entry)}.h264'),
                    'wb')
            fh.write(param_sets)
            fh.write(as_annexb(frame.payload))
        elif role == 'audio' and (entry.codec or '').startswith('mp4a'):
            # Raw AAC AUs; the AudioSpecificConfig arrives via catalog
            # initRef. ADTS-wrapped output is directly playable.
            asc = self.sub.tracks[name].config
            if asc is None:
                return
            data = adts_frame(asc, frame.payload)
            if self.pipe_role == 'audio':
                self._pipe(data)
                return
            if self.aac is None:
                self.aac = open(os.path.join(self.out, 'audio.aac'), 'wb')
            self.aac.write(data)
        elif role == 'audio' and (entry.codec or '').startswith('pcm-s16'):
            if self.pipe_role == 'audio':
                self._pipe(frame.payload)
                return
            if self.wav is None:
                self.wav = wave.open(
                    os.path.join(self.out, 'audio.wav'), 'wb')
                self.wav.setnchannels(int(entry.channelConfig or 2))
                self.wav.setsampwidth(2)
                self.wav.setframerate(entry.samplerate or 48000)
            self.wav.writeframes(frame.payload)

    def _stem(self, entry) -> str:
        if entry.role is None:
            return entry.name
        peers = [t for t in self.sub.catalog.tracks
                 if t.role == entry.role and t.packaging in _CHUNKED
                 and self.wanted(t)]
        return entry.name if len(peers) > 1 else entry.role

    def _h264_stem(self, entry) -> str:
        catalog = self.sub.catalog
        peers = [t for t in (catalog.tracks if catalog else ())
                 if t.role == 'video' and t.packaging not in _CHUNKED
                 and not (t.codec or '').startswith('av01')
                 and self.wanted(t)]
        return entry.name if len(peers) > 1 else 'video'

    def close(self):
        self.closed = True
        for fh in self.h264.values():
            fh.close()
        if self.ivf:
            self.ivf.close()
        if self.wav:
            self.wav.close()
        if self.aac:
            self.aac.close()
        for fh in self.cmaf.values():
            if fh is not sys.stdout.buffer:
                fh.close()
        for sink in self.ts.values():
            sink.close()


class _StdoutSink:
    """--ts-out -: stdout, until its reader goes away."""

    def __init__(self):
        self.closed = False

    def write(self, data: bytes) -> None:
        try:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()
        except (BrokenPipeError, ValueError):
            self.closed = True

    def close(self) -> None:
        pass


def _ts_sink(dest: str, packet_size: int):
    """--ts-out: UDP, stdout or a file written unbuffered."""
    if is_udp_url(dest):
        return UdpOutput(dest, packet_size)
    if dest == '-':
        return _StdoutSink()
    return open(dest, 'wb', buffering=0)


def _pat_first(payload, size: int) -> bool:
    """A PAT packet comes before any payload unit starts on a PID from
    0x20 (a PES, or the PMT)."""
    for i in range(size - TS_PACKET, len(payload), size):
        pid = ((payload[i + 1] & 0x1F) << 8) | payload[i + 2]
        if pid == 0:
            return True
        if pid >= 0x20 and payload[i + 1] & 0x40:
            return False
    return False


class _TsLane:
    """The one mpeg2ts track a TS run subscribes: its source packets to
    --ts-out as objects arrive or, with --ts-playout, at their PCR
    times; with --analyze, --ts-playout or --arrival-log, a TsPlayout
    model of it. The catalog's PAT and PMT (`init`) go out first when
    the first object has no PAT ahead of its media (msfts-02 §5.2). When
    the catalog replaces the track (§6), the lane goes on in the next
    one once the old one ends (`switches`)."""

    def __init__(self, args):
        self.args = args
        self.name: Optional[str] = None
        self.track = None
        self.player: Optional[tsplayout.TsPlayout] = None
        self.sink = None
        self.objects = 0
        self.bytes = 0
        self.packet_size = TS_PACKET
        self.init: Optional[bytes] = None
        self._started = False
        path = getattr(args, 'arrival_log', None)
        self._log = open(path, 'w') if path else None
        self.object_log = (None if self._log is None
                           else tsplayout.ObjectLog(self._log))
        self._wake = asyncio.Event()
        self._task: Optional[asyncio.Task] = None
        self.switches = 0
        self.stale = 0
        # When the first byte, and the first group's first, went out,
        # monotonic ns.
        self.first_out: Optional[int] = None
        self.first_key: Optional[int] = None
        self._first_id: Optional[int] = None
        self._next = None
        self._parked: list = []
        self._park_timer = None
        # Frames that came before start(): its track's go out once it
        # starts.
        self._early: list = []
        # --ha or -Q/-W: the feeds; with --ha the counts at the last
        # interval.
        self.feeds: Optional[Union[MsftsFeeds, MediaFeeds]] = None
        self._ha_last: Dict[Any, int] = {}

    def start(self, entry, track, init: Optional[bytes] = None) -> None:
        args = self.args
        self.name, self.track, self.init = entry.name, track, init
        self.packet_size = entry.extra.get('mpeg2tsPacketSize', TS_PACKET)
        if args.ts_out:
            self.sink = _ts_sink(args.ts_out, self.packet_size)
        if args.analyze or args.ts_playout is not None or args.arrival_log:
            self.player = tsplayout.TsPlayout(
                args.ts_playout, late=args.ts_late, break_ms=args.break_ms,
                pcr_pid=entry.extra.get('mpeg2tsPcrPid'),
                arrival_log=self._log,
                release=args.ts_playout is not None and self.sink is not None,
                packet_size=self.packet_size, init=init)
            timing = getattr(track, 'timing', None)
            if timing is not None and timing.declared and timing.wall_clock:
                # Every object carries its time: no timeline samples.
                self.player.e2e_source = SOURCE_FRINDELL
        self._use_clock(track)
        if self.player is not None and self.player.release:
            self._task = asyncio.ensure_future(self._play())
        early, self._early = self._early, []
        for args in early:
            self.on_frame(*args)

    def follow(self, entry, track, init: Optional[bytes] = None) -> None:
        """Go on in `track` (catalog entry `entry`, initialization data
        `init`) once the current track ends, or HOLD_S after its first
        frame."""
        self._next = (entry, track, init)
        old = self.track
        if old is None or getattr(old, 'ended', True):
            self._switch()
        else:
            old.on_end = self._switch

    def _switch(self) -> None:
        if self._next is None:
            return
        entry, track, init = self._next
        self._next = None
        if self._park_timer is not None:
            self._park_timer.cancel()
            self._park_timer = None
        old = self.track
        if old is not None:
            old.on_end = None
            old.flush()
        self.name, self.track, self.init = entry.name, track, init
        self._use_clock(track)
        self._started = False
        self.switches += 1
        if self.player is not None:
            self.player.switch(init)
        _status(f"  switched to {entry.name}")
        parked, self._parked = self._parked, []
        for frame, group_id, object_id in parked:
            self.on_frame(entry.name, frame, group_id, object_id)

    def _use_clock(self, track) -> None:
        """Deadlines of the track's objects by the playout model's
        PCR clock; the track's restart restarts the model."""
        if self.player is not None and hasattr(track, 'playout_clock'):
            track.playout_clock = self.player.pcr_wall_ns
            self.player.live_pcr = lambda: track.live_pcr
            track.on_restart = self.player.restart

    def _frindell_us(self, frame, group_id, object_id) -> Optional[int]:
        """The object's draft-frindell time on the publisher's wall
        clock, µs; None when the track declares none."""
        timing = getattr(self.track, 'timing', None)
        if timing is None or not timing.declared:
            return None
        try:
            us, source = capture_time_us(timing, group_id, object_id,
                                         frame.extensions)
        except TimestampMalformed:
            return None
        return us if source == SOURCE_FRINDELL else None

    def timeline(self, name, records) -> None:
        if name == self.name and self.player is not None:
            self.player.timeline(records)

    def on_frame(self, name, frame, group_id, object_id) -> None:
        if self.track is None:
            if len(self._early) < _EARLY_MAX:
                self._early.append((name, frame, group_id, object_id))
            else:
                self.stale += 1
            return
        if name != self.name:
            nxt = self._next
            if nxt is not None and name == nxt[0].name:
                self._parked.append((frame, group_id, object_id))
                if self._park_timer is None:
                    self._park_timer = asyncio.get_running_loop().call_later(
                        msfts.HOLD_S, self._switch)
            else:
                self.stale += 1
            return
        payload = frame.payload
        self.objects += 1
        self.bytes += len(payload)
        if not self._started:
            self._started = True
            if (self.init and self.sink is not None
                    and not _pat_first(payload, self.packet_size)):
                self.sink.write(self.init)
        p = self.player
        if p is not None:
            p.push(payload, time.monotonic_ns(), group_id, object_id,
                   self._frindell_us(frame, group_id, object_id),
                   time.time_ns(), rx_ns=frame.rx_ns, src=frame.src,
                   at=frame.at_ns)
            if p.release:
                self._note_out(object_id, p.queue,
                               len(payload) // self.packet_size)
                self._wake.set()
                return
        if self.sink is not None:
            self.sink.write(payload)
        self._note_out(object_id)

    def _note_out(self, object_id: int, queue=None, packets: int = 0) -> None:
        """An object went out or, paced, its `packets` are the last of
        `queue`, or wait for a second PCR to place them."""
        if self._first_id is None:
            self._first_id = object_id
        if self.first_key is not None or (
                self.first_out is not None and object_id):
            return
        now = time.monotonic_ns()
        if self.first_out is None:
            if queue is not None and not queue:
                return
            self.first_out = now if queue is None else max(now, queue[0][0])
            if self._first_id == 0:
                self.first_key = self.first_out
                return
        if object_id == 0:
            self.first_key = (now if queue is None or len(queue) < packets
                              else max(now, queue[-packets][0]))

    async def _play(self) -> None:
        """Release the queued packets as they fall due."""
        p, sink = self.player, self.sink
        if p is None or sink is None:
            return
        while True:
            due = p.due()
            if due is None:
                self._wake.clear()
                await self._wake.wait()
                continue
            wait = (due - time.monotonic_ns()) / 1e9
            if wait > 0.0005:
                await asyncio.sleep(wait)
            data = p.pop(time.monotonic_ns() + 500_000)
            if data:
                sink.write(data)

    def report(self, kind: str, t0: float, t1: float,
               final: bool = True) -> dict:
        """An interval, or the summary: of the run, or with `final`
        False, of the intervals reported so far."""
        p = self.player
        assert p is not None
        if self.track is not None:
            p.late = self.track.order.late
            p.cut_short = self.track.order.short_groups
        body = (p.interval() if kind == 'interval' else
                p.summary() if final else p.totals())
        t = self.track
        if kind != 'interval' and t is not None and t.repair_s:
            body['repair'] = dict(fetches=t.repairs, objects=t.repaired,
                                  expired=t.repairs_expired,
                                  skipped=t.repairs_skipped,
                                  late=t.repairs_late)
        if kind != 'interval' and getattr(t, 'fec', None) is not None:
            body['fec'] = dict(rebuilt=t.rebuilt, failed=t.fec.failed,
                               discarded=t.fec.discarded)
        if self.feeds is not None:
            body['reconnects'] = self.feeds.rejoins
            if self.args.ha:
                body['ha'] = self._ha(self.feeds, kind == 'interval')
        return {"type": kind, "track": self.name, "t0": round(t0, 3),
                "t1": round(t1, 3), **body}

    def _ha(self, feeds: Union[MsftsFeeds, MediaFeeds],
            interval: bool) -> dict:
        """The --ha block: per relay its URL, whether its session is up,
        its role, Objects taken from it, copies dropped and its smoothed
        lag behind the first copy; failover switches and repair counts.
        Counts are the interval's in an interval row, else totals."""
        t = self.track
        counts: Dict[Any, int] = {'switches': feeds.switches,
                  'fetches': t.repairs if t else 0,
                  'repaired': t.repaired if t else 0,
                  'expired': t.repairs_expired if t else 0,
                  'skipped': t.repairs_skipped if t else 0,
                  'late': t.repairs_late if t else 0}
        relays = []
        for url in feeds.feeds:
            st = feeds.stats(url)
            counts[(url, 'objects')] = st['objects']
            counts[(url, 'copies')] = st['copies']
            relays.append(dict(url=url, up=feeds.role(url) != 'down',
                               role=feeds.role(url), lag_ms=st['lag_ms']))
        shown = counts
        if interval:
            last = self._ha_last
            shown = {k: v - last.get(k, 0) for k, v in counts.items()}
            self._ha_last = counts
        for r in relays:
            r['objects'] = shown[(r['url'], 'objects')]
            r['copies'] = shown[(r['url'], 'copies')]
        return dict(mode=feeds.mode, switches=shown['switches'],
                    repair=dict(fetches=shown['fetches'],
                                objects=shown['repaired'],
                                expired=shown['expired'],
                                skipped=shown['skipped'],
                                late=shown['late']),
                    relays=relays)

    def close(self) -> None:
        sink, p = self.sink, self.player
        if self._task is not None:
            self._task.cancel()
            if sink is not None and p is not None:
                rest = p.pop(1 << 62)
                if rest:
                    sink.write(rest)
        if sink is not None:
            sink.close()
        if self._log is not None and self.object_log is not None:
            self.object_log.close()
            if p is not None:
                p.flush_log()
                p.arrival_log = None
            self._log.close()


async def _follow_timeline(session, namespace, catalog, lane,
                           name: str) -> None:
    """Feed lane the MSF media timeline of track `name`, if the catalog
    has one (<name>.timeline): the publisher's
    wall clock per group."""
    entry = next((t for t in catalog.tracks
                  if t.packaging == PACKAGING_MEDIA_TIMELINE
                  and name in (t.depends or ())), None)
    if entry is None or lane.player is None:
        return

    def on_object(msg, size, recv_us, group_id, subgroup_id):
        if getattr(msg, 'status', None) not in (None, 0):
            return
        try:
            records = json.loads(bytes(msg.payload))
        except ValueError:
            return
        if isinstance(records, list):
            lane.timeline(name, records)
    track = SubscribedTrack(session, entry.namespace or namespace,
                            entry.name, on_object=on_object)
    try:
        await track.subscribe()
    except Exception as e:
        _status(f"  note: media timeline {entry.name}: {e}")


class _FrameLog:
    """--frame-log: a JSON line per LOC frame received."""

    def __init__(self, path: str, subscriber: MediaSubscriber):
        self.fh = open(path, 'w', buffering=1)
        self.sub = subscriber
        self._loc = {}

    def on_arrival(self, name, msg, recv_us, group_id, subgroup_id, frame):
        if frame is None:
            return
        loc = self._loc.get(name)
        if loc is None:
            entry = self.sub.catalog.find(name) if self.sub.catalog else None
            loc = self._loc[name] = (entry is not None
                                     and entry.packaging == PACKAGING_LOC)
        if not loc:
            return
        payload = frame.payload
        self.fh.write(json.dumps({
            'track': name, 'group': group_id, 'object': msg.object_id,
            'key': frame.key_frame, 'size': len(payload),
            'sha1': hashlib.sha1(payload).hexdigest(),
            'arrival_ns': time.time_ns()}, separators=(',', ':')) + '\n')

    def close(self) -> None:
        self.fh.close()


def _ts_out_track(args, catalog):
    """The catalog track --ts-out writes, or None with why not."""
    tracks = [t for t in catalog.tracks if args.trackname is None
              or t.name == args.trackname]
    ts = [t for t in tracks if t.packaging == PACKAGING_MPEG2TS]
    if len(ts) == 1:
        if ts[0].extra.get('mpeg2tsMode') == MODE_ES_PACKETS:
            return None, (f"track '{ts[0].name}' is es-packets, one PID; "
                          f"--ts-out needs a program or a multiplex")
        return ts[0], None
    if ts:
        return None, (f"several mpeg2ts tracks "
                      f"({', '.join(t.name for t in ts)}); pick one with -T")
    if args.trackname is not None and tracks:
        return None, (f"track '{args.trackname}' is {tracks[0].packaging}, "
                      f"not mpeg2ts")
    return None, ("no mpeg2ts track"
                  + (f" named '{args.trackname}'" if args.trackname else "")
                  + " in the catalog (tracks: "
                  + ', '.join(f'{t.name} {t.packaging}'
                              for t in catalog.tracks) + ")")


def _timestamp_policy(args) -> str:
    """--timestamp-errors, else report under --analyze (a diagnosis keeps
    the track) and cancel otherwise."""
    return args.timestamp_errors or ('report' if args.analyze else 'cancel')


def _status(*parts):
    print(*parts, file=sys.stderr)


def _now_us() -> int:
    return int(time.time() * 1_000_000)


class _Inspector:
    """--inspect: wire detail for the first N frames of each track."""

    def __init__(self, n: int):
        self.n = n
        self.counts = {}
        self.timing_of = lambda name: None

    def on_arrival(self, name, msg, recv_us, group_id, subgroup_id, frame):
        if frame is None:
            return
        c = self.counts[name] = self.counts.get(name, 0) + 1
        if c > self.n:
            return
        exts = msg.extensions or {}
        try:
            cap, src = capture_time_us(self.timing_of(name), group_id,
                                        msg.object_id, exts)
        except TimestampMalformed:
            cap, src = None, 'malformed'
        wall = (cap if src == 'frindell' else
                wall_clock_us(frame.timestamp, exts.get(LOC_PROP_TIMESCALE),
                              recv_us))
        skew = None if wall is None else round((recv_us - wall) / 1000)
        _status(f"  [{name}] g{group_id}.o{msg.object_id} "
                f"{len(frame.payload)}B key={frame.key_frame} "
                f"ts_skew_ms={skew} ts_source={src} "
                f"extra_props={sorted((frame.extensions or {}))}")


def _either(*futs) -> asyncio.Future:
    """A future resolved once any of `futs` is done."""
    out = asyncio.get_running_loop().create_future()

    def done(_f):
        if not out.done():
            out.set_result(None)
    for f in futs:
        f.add_done_callback(done)
    return out


async def _end_of_broadcast(complete: asyncio.Event, ended: Callable,
                            last_rx: list) -> None:
    """Return once a closing catalog has come and the tracks' data has
    drained: every track ended (at most _END_WAIT_S), then no object for
    _END_QUIET_S."""
    await complete.wait()
    _status("  broadcast complete")
    deadline = time.monotonic() + _END_WAIT_S
    while not ended() and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    while (time.monotonic() - last_rx[0] < _END_QUIET_S
           and time.monotonic() < deadline):
        await asyncio.sleep(0.05)


def _fan(*sinks):
    sinks = [s for s in sinks if s]
    if not sinks:
        return None

    def call(*a):
        for s in sinks:
            s(*a)
    return call


def _wanted(args, entry) -> bool:
    """Catalog track selected by -T and --packaging."""
    return ((args.trackname is None or entry.name == args.trackname)
            and (args.packaging is None or entry.packaging == args.packaging))


def _register(analysis: MediaAnalysis, catalog, entry) -> None:
    """Add a subscribed catalog track to the analysis before its first
    object can arrive."""
    cmaf = entry.packaging in _CHUNKED
    timescale = None
    if cmaf:
        init = catalog.resolve_init(entry)
        timescale = (init_timescale(init) if init else None) or entry.timescale
    analysis.add_track(entry.name, role=entry.role, timescale=timescale,
                       cmaf=cmaf, target_latency_ms=entry.targetLatency)


def _table(report, lines) -> None:
    """Analysis tables go to stdout unless the CSV report holds it."""
    out = sys.stderr if report and report[0] is sys.stdout else sys.stdout
    for line in lines:
        print(line, file=out)
    out.flush()


async def _analyze(args, analysis: MediaAnalysis, closed, report,
                   metrics=None) -> None:
    """One interval block every -i seconds for -t seconds, or until the
    session closes."""
    _table(report, [interval_header(analysis.tracks)])
    start = time.monotonic()
    end = start + args.duration if args.duration else math.inf
    k = 0
    while not closed.done() and time.monotonic() < end:
        k += 1
        due = min(start + k * args.interval, end)
        await asyncio.wait([closed], timeout=max(0.0, due - time.monotonic()))
        t0, t1, rows, skew = analysis.interval(_now_us())
        _table(report, format_interval(t0, t1, rows))
        if report:
            extra = metrics.row() if metrics is not None else []
            for r in rows:
                report[1].writerow(csv_row('interval', t0, t1, r, skew)
                                   + cpu_fields() + extra)
            report[0].flush()


def _open_report(path, csv_header: bool = True, extra=()):
    """(file, csv writer) with the header written; `-` is stdout. An
    mpeg2ts track's report is JSON lines, no header."""
    if not path:
        return None
    fh = sys.stdout if path == '-' else open(path, 'w', newline='')
    w = csv.writer(fh)
    if csv_header:
        w.writerow((*CSV_FIELDS, *CPU_FIELDS, *extra))
    return fh, w


# Fields this end adds to its session metrics, where it counts them.
_HOOK_FIELDS = ('objects_received', 'objects_lost', 'objects_late',
                'ts_packets_late', 'playout_buffer_ms')


def _metrics_hook(analysis: Optional[MediaAnalysis], lane):
    """The session metrics app hook: receive counts from the analyzer or
    the MPEG-TS playout model, only those that exist."""
    def hook() -> dict:
        out = {}
        tracks = list(analysis.tracks.values()) if analysis else []
        if tracks:
            out['objects_received'] = sum(t.objects for t in tracks)
            out['objects_lost'] = sum(t.lost for t in tracks)
            out['objects_late'] = sum(t.late for t in tracks)
            out['playout_buffer_ms'] = max(t.cushion_ms for t in tracks)
        if lane.objects:
            out['objects_received'] = lane.objects
        p = lane.player
        if p is not None:
            out['objects_lost'] = p.total.lost + p._win.lost
            if p.model is not None:
                out['ts_packets_late'] = p.model.late
            if p.buffer_ms is not None:
                out['playout_buffer_ms'] = p.buffer_ms
        return out
    return hook


class _SessionMetrics:
    """--session-metrics: this end's snapshots and the peer's latest."""

    FIELDS = (*SNAPSHOT_FIELDS, *_HOOK_FIELDS)

    def __init__(self, session, hook):
        self.session = session
        self.peer: Optional[dict] = None
        self._task: Optional[asyncio.Task] = None
        self._hook = hook
        session.set_metrics_source(hook)

    @classmethod
    def columns(cls) -> list:
        return [f'{side}_{f}' for side in ('local', 'peer')
                for f in cls.FIELDS]

    def start(self) -> None:
        self._task = asyncio.ensure_future(self._follow())

    async def _follow(self) -> None:
        try:
            await self.session.subscribe_peer_metrics(self._on_peer)
        except MOQTRequestError as e:
            _status(f"  note: the peer serves no session metrics ({e})")

    def _on_peer(self, snap: dict) -> None:
        self.peer = snap

    def nested(self) -> dict:
        return {'local': self.session.metrics_snapshot(), 'peer': self.peer}

    def row(self) -> list:
        local = self.session.metrics_snapshot() or {}
        peer = self.peer or {}
        return ([local.get(f, '') for f in self.FIELDS]
                + [peer.get(f, '') for f in self.FIELDS])

    def close(self) -> None:
        if self._task is not None:
            self._task.cancel()

    def rebind(self, session) -> None:
        """Follow a returning publisher's session."""
        self.close()
        self.session, self.peer = session, None
        session.set_metrics_source(self._hook)
        self.start()


def _finish_analysis(analysis: MediaAnalysis, start_us: int, end_us: int,
                     report, metrics=None) -> int:
    """Print the summary; exit code 1 when any track delivered nothing."""
    rows, skew = analysis.summary(end_us)
    _table(report, [*format_summary(rows, skew), f"  host: {cpu_summary()}"])
    if report:
        elapsed = (end_us - start_us) / 1e6
        extra = metrics.row() if metrics is not None else []
        for r in rows:
            report[1].writerow(csv_row('summary', 0.0, elapsed, r,
                                       skew['p50_ms']) + cpu_fields()
                               + extra)
        report[0].flush()
        if report[0] is not sys.stdout:
            report[0].close()
    if not analysis.tracks:
        _status("  FAIL: no media track subscribed")
        return 1
    silent = analysis.silent_tracks()
    if silent:
        _status(f"  FAIL: no objects delivered on {', '.join(silent)}")
        return 1
    return 0


def _ts_forced(args) -> bool:
    """A flag that only an mpeg2ts track serves."""
    return bool(args.ts_out or args.ts_playout is not None
                or args.arrival_log)


async def _ts_run(args, lane: _TsLane, closed, report,
                  metrics=None) -> None:
    """--analyze on an mpeg2ts track: a JSON line per -i interval and the
    summary so far, then the run's summary; else wait for the run to
    end."""
    out = report[0] if report else sys.stdout
    start = time.monotonic()
    end = start + args.duration if args.duration else math.inf
    k = 0
    last = 0.0
    try:
        while not closed.done() and time.monotonic() < end:
            if lane.sink is not None and getattr(lane.sink, 'closed', False):
                break
            k += 1
            due = min(start + k * args.interval, end)
            await asyncio.wait([closed],
                               timeout=max(0.0, due - time.monotonic()))
            now = time.monotonic() - start
            if lane.player is not None and args.analyze:
                extra = _nested(metrics)
                print(json.dumps({**lane.report('interval', last, now),
                                  **extra}), file=out)
                print(json.dumps({**lane.report('summary', 0.0, now, False),
                                  **extra}), file=out, flush=True)
            last = now
    except asyncio.CancelledError:
        task = asyncio.current_task()
        if task is not None:
            task.uncancel()
    if lane.player is not None and args.analyze:
        if lane.track is not None:
            lane.track.flush()
        now = time.monotonic() - start
        extra = _nested(metrics)
        if now - last > 0.001:
            print(json.dumps({**lane.report('interval', last, now),
                              **extra}), file=out, flush=True)
        print(json.dumps({**lane.report('summary', 0.0, now), **extra}),
              file=out, flush=True)
    if report and report[0] is not sys.stdout:
        report[0].close()


def _nested(metrics) -> dict:
    return {} if metrics is None else {'session_metrics': metrics.nested()}


def _listener_cert(args):
    """(cert, key): --cert/--key, else certs/, else a generated
    self-signed localhost cert."""
    cert = args.cert or find_cert()
    key = args.key or find_key(cert)
    if cert and key:
        return cert, key
    if args.cert:
        raise SystemExit(f"--cert {args.cert}: no key beside it; use --key")
    return ensure_self_signed()


def _ns(parts) -> str:
    return '/'.join(p.decode() if isinstance(p, bytes) else p for p in parts)


def _client(args, url, draft=None):
    """(relay, MOQTClient) for `url`; `draft` pins a redial to the draft
    the first session negotiated."""
    relay = parse_relay_url(url)
    client = MOQTClient(
        relay.host, relay.port, path=relay.path,
        use_quic=relay.use_quic, verify_tls=not args.insecure,
        supported_drafts=args.draft if draft is None else [draft],
        debug=args.debug, keylog_filename=args.keylogfile,
        session_metrics=args.session_metrics,
        **_cli.transport_kwargs(args),
    )
    served = getattr(args, 'served_sets', None)
    if served is not None:
        collectors = getattr(args, 'collectors', None)
        client.session_analytics = SessionAnalytics(
            sets=served, full=True, reporter_id=served.reporter_id,
            session_number=served.numbers,
            collector=(collectors.for_session(url) if collectors is not None
                       else None))
    return relay, client


def _session_up(args, session) -> None:
    """A relay session set up: with --session-analytics, ask for the
    relay's sets as --session-analytics-request does, and follow its
    reports, which carry its report request."""
    served = getattr(args, 'served_sets', None)
    if served is not None:
        request = getattr(args, 'report_request', None)
        if request is not None:
            session.report_request = dict(request)
        served.follow(session)


async def _end_analytics(session, reason: str = '',
                         delivery: Optional[FinalDelivery] = None) -> None:
    """Before `session` closes with NO_ERROR and `reason`: its own
    `.session/analytics`, if any, ends with a final report, delivered
    before it returns or by `delivery`."""
    await session.end_analytics(SessionCloseCode.NO_ERROR, reason, delivery)


async def _end_reports(reporting: Optional['_Reporting'], sessions) -> None:
    """The run is over: the final report and PUBLISH_DONE of every
    analytics track and of `sessions`' `.session/analytics` at once, then
    one wait for each session they went on; within FINAL_REPORT_S."""
    try:
        async with asyncio.timeout(FINAL_REPORT_S):
            async with FinalDelivery() as delivery:
                ends = [_end_analytics(s, '', delivery) for s in sessions]
                if reporting is not None:
                    ends.append(reporting.stop('', delivery))
                await asyncio.gather(*ends, return_exceptions=True)
    except TimeoutError:
        logger.debug(f"ANALYTICS: final reports not delivered within "
                     f"{FINAL_REPORT_S:g} s")


@contextlib.asynccontextmanager
async def _dial(args):
    relay, client = _client(args, args.url)
    _status(f"  relay: {relay}  namespace: {args.namespace}")
    async with client.connect() as session:
        await session.client_session_init()
        _session_up(args, session)
        yield session


@contextlib.asynccontextmanager
async def _closing(collectors: '_Collectors', opened):
    """The session of `opened`; the collectors' sessions close after it."""
    try:
        async with opened as session:
            yield session
    finally:
        await collectors.sessions.aclose()


@contextlib.asynccontextmanager
async def _followed(opened, follows: list, stack):
    """The session of `opened`; the _Follow put in `follows` is stopped
    before it and the sessions on `stack` close."""
    async with opened as session, stack:
        try:
            yield session
        finally:
            for f in follows:
                await f.stop()


async def _open(args, stack, urls, draft):
    """(url, session) of the first of `urls` that sets one up in
    _DIAL_TIMEOUT_S, its connection on `stack`; raises the first one's
    error when none does."""
    first: Optional[Exception] = None
    for url in urls:
        _, client = _client(args, url, draft)
        own = contextlib.AsyncExitStack()
        try:
            async with asyncio.timeout(_DIAL_TIMEOUT_S):
                session = await own.enter_async_context(client.connect())
                await session.client_session_init()
        except BaseException as e:
            await own.aclose()
            if not isinstance(e, Exception):
                raise
            first = first or e
            continue
        stack.push_async_exit(own)
        _session_up(args, session)
        return url, session
    assert first is not None
    raise first


async def _sent_away(session, e: Exception) -> bool:
    """`session`'s peer sent GOAWAY, and request error `e` follows from
    it: the refusal can arrive first."""
    if getattr(e, 'error_code', None) in (RequestErrorCode.GOING_AWAY,
                                          RequestErrorCode.INTERNAL_ERROR):
        with contextlib.suppress(asyncio.TimeoutError):
            async with asyncio.timeout(_GOAWAY_WAIT_S):
                while session.goaway_received is None:
                    await asyncio.sleep(0.02)
    return session.goaway_received is not None


async def _start(args, stack, session, sub: MediaSubscriber) -> tuple:
    """sub.start() on `session` or, when its relay sends GOAWAY first, at
    the address that names: the session in use, where to dial after it,
    and the catalog."""
    urls, moves = [args.url], 0
    while True:
        try:
            catalog = await sub.start(timeout=_cli.setup_timeout(args))
            return session, urls, catalog
        except (MOQTRequestError, asyncio.TimeoutError) as e:
            if moves == _START_MOVES or not await _sent_away(session, e):
                raise
        moves += 1
        to = goaway_urls(session.goaway_received.new_session_uri, args.url,
                         urls[0])
        # Back to the relay just left only when it names no other.
        to = [u for u in to if u != urls[0]] or to
        _status(f"  GOAWAY: going on at {to[0]}")
        await _end_analytics(session, "GOAWAY received")
        session.close(SessionCloseCode.NO_ERROR, "GOAWAY received")
        try:
            at, session = await _open(args, stack, to,
                                      session.negotiated_draft)
        except Exception as e:
            raise RuntimeError(
                f"relay {to[0]}: {str(e) or type(e).__name__}") from e
        _status(f"  relay: {at}")
        urls = [at] if at == args.url else [at, args.url]
        sub.restart(session)


class _Follow:
    """A run on one relay: when that sends GOAWAY, its tracks go on at the
    address it names (goaway_urls()). The old relay is subscribed until
    the new one delivers every track, or the old session closes. `closed`
    resolves once a session closes with nowhere to go on. `urls`: the
    session's address, then others to dial."""

    def __init__(self, args, session, sub: MediaSubscriber,
                 feeds: MediaFeeds, on_moved: Callable, urls: list):
        self.args = args
        self.sub = sub
        self.feeds = feeds
        self.on_moved = on_moved
        self.closed = asyncio.get_running_loop().create_future()
        # Where to dial, in order: after a GOAWAY that names an address,
        # goaway_urls().
        self._urls = urls
        # The address of the newest session.
        self._at = urls[0]
        # The feed in use, and the newest one.
        self._key = self._last = 0
        self._task = asyncio.ensure_future(
            self._run(session, self._watch(session)))

    async def stop(self) -> None:
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)

    def _watch(self, session) -> asyncio.Future:
        """The New Session URI of `session`'s GOAWAY, once it comes."""
        fut = asyncio.get_running_loop().create_future()

        def on_goaway(msg, request_id):
            if request_id is not None or fut.done():
                return
            fut.set_result(msg.new_session_uri or '')
            if self.sub.feeds is None:
                self.sub.through(self.feeds, 0)
        session.on_goaway = on_goaway
        if session.goaway_received is not None:
            on_goaway(session.goaway_received, None)
        return fut

    async def _run(self, session, goaway: asyncio.Future) -> None:
        async with contextlib.AsyncExitStack() as stack:
            try:
                closed = asyncio.ensure_future(session.async_closed())
                while True:
                    await _either(closed, goaway)
                    if not goaway.done():
                        return
                    nxt = await self._leave(stack, session, closed,
                                            goaway.result())
                    if nxt is None:
                        return
                    session, closed, goaway = nxt
            finally:
                self.feeds.close()
                if not self.closed.done():
                    self.closed.set_result(None)

    async def _leave(self, stack, old, closed, uri: str) -> Optional[tuple]:
        """Move off `old`: the session that took over, its closing and its
        GOAWAY; None when there is none _FOLLOW_S after `old` closed."""
        async def late():
            await asyncio.wait({closed})
            await asyncio.sleep(_FOLLOW_S)
        limit = asyncio.ensure_future(late())
        dial: Optional[asyncio.Future] = None
        try:
            while True:
                if uri:
                    self._urls = goaway_urls(uri, self.args.url, self._at)
                _status(f"  GOAWAY: going on at {self._urls[0]}")
                dial = asyncio.ensure_future(
                    self._dial(stack, old.negotiated_draft))
                await asyncio.wait({dial, limit},
                                   return_when=asyncio.FIRST_COMPLETED)
                if not dial.done():
                    return None
                new = dial.result()
                goaway = self._watch(new)
                gone = asyncio.ensure_future(new.async_closed())
                if await self._hand_over(old, closed, new, gone, goaway):
                    return new, gone, goaway
                uri = goaway.result() if goaway.done() else ''
                await asyncio.sleep(_FOLLOW_RETRY_S)
        finally:
            tasks = [t for t in (limit, dial) if t is not None]
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _dial(self, stack, draft):
        """A session to one of `_urls`, tried until one answers."""
        while True:
            try:
                url, session = await _open(self.args, stack, self._urls,
                                           draft)
            except Exception as e:
                _status(f"  relay {self._urls[0]}: "
                        f"{str(e) or type(e).__name__}")
                await asyncio.sleep(_FOLLOW_RETRY_S)
                continue
            _status(f"  relay: {url}")
            self._at = url
            return session

    async def _hand_over(self, old, closed, new, gone, goaway) -> bool:
        """Take the tracks through `new` too, and leave `old` once `new`
        delivers them all or `old` has closed. False when `new` was lost
        or sent GOAWAY before that."""
        self._last += 1
        key = self._last
        self.feeds.add(key)
        self.feeds.up(key, new)
        self.sub.catalog_via(new)
        while not (self.feeds.settled(key) or closed.done() or gone.done()
                   or goaway.done()):
            await asyncio.sleep(0.02)
        if self.feeds.settled(key) and not closed.done():
            await asyncio.wait({closed, gone}, timeout=_HAND_OVER_TAIL_S,
                               return_when=asyncio.FIRST_COMPLETED)
        if gone.done() or (goaway.done() and not self.feeds.settled(key)):
            self.feeds.down(key, "GOAWAY" if goaway.done()
                            else "session closed")
            new.close(SessionCloseCode.NO_ERROR, "not used")
            return False
        self.sub.session = new
        await self.on_moved(new)
        self.feeds.down(self._key, "GOAWAY")
        self._key = key
        # The streams cancelled end first.
        await asyncio.wait({closed}, timeout=0.1)
        if not closed.done():
            await _end_analytics(old, "GOAWAY received")
        old.close(SessionCloseCode.NO_ERROR, "GOAWAY received")
        return True


class _Relay:
    """One --ha relay URL: its session while up."""

    def __init__(self, url: str):
        self.url = url
        # Where it is dialed, in order: after a GOAWAY, goaway_urls().
        self.at = [url]
        self.session = None
        self.draft: Optional[int] = None
        self.kick = asyncio.Event()
        self.failing = False


async def _keep_relay(args, rel: _Relay,
                      feeds: Union[MsftsFeeds, MediaFeeds], first,
                      on_up: Optional[Callable] = None) -> None:
    """Dial `rel` and hand its session to `feeds`; when it is lost (it
    closes, sends GOAWAY, or `feeds` gives it up), re-dial 1, 2, 4 ... s
    apart, at most _REDIAL_MAX_S, until cancelled. A session that lasted
    longer than that is re-dialed at once."""
    loop = asyncio.get_running_loop()
    delay = 0.0
    while True:
        if delay:
            await asyncio.sleep(delay)
        delay = min(max(delay * 2, 1.0), _REDIAL_MAX_S)
        async with contextlib.AsyncExitStack() as stack:
            try:
                at, session = await _open(args, stack, rel.at, rel.draft)
            except Exception as e:
                if not rel.failing:
                    _status(f"  relay {rel.url}: "
                            f"{str(e) or type(e).__name__}")
                rel.failing = True
                continue
            rel.failing = False
            up_at = loop.time()
            if rel.draft is None:
                rel.draft = getattr(session, 'negotiated_draft', None)
            rel.kick.clear()

            def on_goaway(msg, request_id, _rel=rel, _at=at):
                if request_id is None:
                    if msg.new_session_uri:
                        _rel.at = goaway_urls(msg.new_session_uri, _rel.url,
                                              _at)
                    _rel.kick.set()
            session.on_goaway = on_goaway
            rel.session = session
            _status(f"  relay up: {rel.url} (draft-"
                    f"{session.negotiated_draft})"
                    + (f" at {at}" if at != rel.url else ''))
            if not first.done():
                first.set_result(session)
            feeds.up(rel.url, session)
            if on_up is not None:
                on_up(session)
            closed = asyncio.ensure_future(session.async_closed())
            kicked = asyncio.ensure_future(rel.kick.wait())
            try:
                await asyncio.wait({closed, kicked},
                                   return_when=asyncio.FIRST_COMPLETED)
            finally:
                closed.cancel()
                kicked.cancel()
                rel.session = None
                feeds.down(rel.url)
            _status(f"  relay lost: {rel.url}; re-dialing")
            lasted = loop.time() - up_at
            if lasted > _REDIAL_MAX_S or (lasted > 1 and rel.at[0] != at):
                delay = 0.0


@contextlib.asynccontextmanager
async def _dial_relays(args, feeds: Union[MsftsFeeds, MediaFeeds],
                       on_up: Optional[Callable] = None):
    """--ha: every relay dialed and kept; yields the first session up,
    which carries the catalog."""
    relays = {url: _Relay(url) for url in args.urls}
    feeds.on_lost = lambda url: relays[url].kick.set()
    first = asyncio.get_running_loop().create_future()
    tasks = [asyncio.ensure_future(_keep_relay(args, r, feeds, first, on_up))
             for r in relays.values()]
    _status(f"  relays ({args.ha}): {' '.join(relays)}  namespace: "
            f"{args.namespace}")
    try:
        try:
            session = await asyncio.wait_for(asyncio.shield(first),
                                             _cli.setup_timeout(args))
        except asyncio.TimeoutError:
            _status(f"  error: no relay answered within "
                    f"{_cli.setup_timeout(args)}s")
            sys.exit(2)
        yield session
    finally:
        feeds.close()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@contextlib.asynccontextmanager
async def _listen(args, feeds: MediaFeeds, on_up: Optional[Callable] = None):
    """The first publisher session to dial in, once it has announced -N;
    its tracks come through `feeds`. A session dialing in while one is up
    is closed; once it closes, the next to announce -N takes its place
    in `feeds`, on_up(session) is called, and the run goes on."""
    quic, wt = _cli.resolve_listener(args)
    cert, key = _listener_cert(args)
    loop = asyncio.get_running_loop()
    arrivals: asyncio.Queue = asyncio.Queue()
    # session -> its PUBLISH_NAMESPACE of -N.
    announced: Dict[Any, asyncio.Future] = {}
    held: list = [None]   # async_closed() of the session held
    server = MOQTServer(
        host=args.bind, port=args.port, certificate=cert,
        private_key=key, path=args.path, use_quic=quic and not wt,
        supported_drafts=args.draft, debug=args.debug,
        session_metrics=args.session_metrics,
        **_cli.transport_kwargs(args, listen=True))

    def on_session(session):
        if held[0] is not None and not held[0].done():
            announced.pop(session, None)
            session.close(SessionCloseCode.NO_ERROR,
                          "one publisher session at a time")
            return
        held[0] = asyncio.ensure_future(session.async_closed())
        announced.setdefault(session, loop.create_future())
        arrivals.put_nowait((session, held[0]))

    async def on_namespace(session, msg):
        session.publish_namespace_ok(msg)
        ns = _ns(msg.namespace)
        if ns != args.namespace:
            _status(f"  note: ignoring announced '{ns}'")
            return
        # Its PUBLISH_NAMESPACE can come before on_session().
        fut = announced.setdefault(session, loop.create_future())
        if not fut.done():
            fut.set_result(session)

    async def publisher(first: bool):
        """(session, closed) of the next session to announce -N within
        the setup timeout; one that does not is closed."""
        while True:
            session, closed = await arrivals.get()
            if first:
                _status(f"  publisher up: draft-{session.negotiated_draft}")
            ann = announced[session]
            try:
                async with asyncio.timeout(_cli.setup_timeout(args)):
                    await asyncio.wait({ann, closed},
                                       return_when=asyncio.FIRST_COMPLETED)
            except asyncio.TimeoutError:
                pass
            finally:
                announced.pop(session, None)
            if ann.done():
                return session, closed
            ann.cancel()
            if first:
                _status(f"  error: the publisher did not announce "
                        f"'{args.namespace}' within "
                        f"{_cli.setup_timeout(args)}s")
                sys.exit(2)
            session.close(SessionCloseCode.NO_ERROR,
                          f"no PUBLISH_NAMESPACE of {args.namespace}")

    async def keep(closed):
        """Hand each returning publisher session to `feeds`."""
        while True:
            await closed
            feeds.down(_PUBLISHER)
            _status("  publisher lost: waiting for it to return")
            logger.info("SUB: publisher session closed; listening")
            session, closed = await publisher(False)
            feeds.up(_PUBLISHER, session)
            if on_up is not None:
                on_up(session)
            _status(f"  publisher back: draft-{session.negotiated_draft} "
                    f"(reconnect {feeds.rejoins})")
            logger.info(f"SUB: publisher reconnect {feeds.rejoins}: "
                        f"draft-{session.negotiated_draft}")

    server.register_session_handler(on_session)
    server.register_handler(MOQTMessageType.PUBLISH_NAMESPACE, on_namespace)
    handle = await (server.serve_dual() if quic and wt else server.serve())
    keeper = None
    try:
        host = args.bind or 'localhost'
        _status(f"  listening: {'QUIC+WT' if quic and wt else 'QUIC' if quic else 'WT'}"
                f" {host}:{args.port}{args.path}  namespace: {args.namespace}")
        session, closed = await publisher(True)
        feeds.up(_PUBLISHER, session)
        keeper = asyncio.ensure_future(keep(closed))
        yield session
    finally:
        if keeper is not None:
            keeper.cancel()
            await asyncio.gather(keeper, return_exceptions=True)
        if held[0] is not None:
            held[0].cancel()
        await server.close_sessions()
        handle.close()


class _Playback:
    """The presentation of LOC, CMAF and LOCMAF tracks as a player would
    play it, for --simulate-player: the --analyze playout model run on
    the track playback renders against, the first video track
    subscribed, else the first audio track. `analysis` is the --analyze
    model, which already runs on every track; without it this runs one
    of its own on that track alone. Startup counts from `start_us`."""

    def __init__(self, analysis: Optional[MediaAnalysis], start_us: int,
                 cushion_ms: Optional[float] = None,
                 timing_of: Optional[Callable] = None):
        self.own = analysis is None
        self.analysis = analysis or MediaAnalysis(
            cushion_ms=cushion_ms, timing_of=timing_of, intervals=False)
        self.start_us = start_us
        self.name: Optional[str] = None
        self.video = False

    def select(self, catalog, entry) -> None:
        """`entry` is being subscribed."""
        if (self.video or entry.packaging not in MEDIA_PACKAGINGS
                or entry.role not in ('video', 'audio')
                or (entry.role == 'audio' and self.name is not None)):
            return
        self.name, self.video = entry.name, entry.role == 'video'
        if self.own:
            _register(self.analysis, catalog, entry)

    def on_arrival(self, name: str, *a: Any) -> None:
        if name == self.name:
            self.analysis.on_arrival(name, *a)

    def model(self):
        """The render track's playout model; None before it has a
        timed object."""
        t = self.analysis.tracks.get(self.name) if self.name else None
        return t if t is not None and t.timed else None

    def members(self, now_us: int, ended: bool = False) -> Dict[str, Any]:
        """The playback set's modelled members at `now_us`; `ended`: the
        broadcast has ended. Stalled: the playout has run out of media;
        the model counts the stall when the late object arrives."""
        t = self.model()
        if t is None or t.first_due is None:
            return {'state': 'startup'}
        buf = t.buffer_us(now_us) / 1e6
        started = now_us >= t.first_due
        dry = 'ended' if ended else 'stalled'
        state = (dry if started and not buf
                 else 'playing' if started else 'startup')
        # Capture to render: only on a wall clock, where the playout holds it.
        target = t.target_us() / 1e6 if t.wall and t.target_us() else None
        return {
            'state': state,
            'startupTime': ((t.first_due - self.start_us) / 1e6
                            if started else None),
            # A player at 1x runs dry when its buffer does.
            'bufferLevel': buf, 'deadline': buf,
            'targetLatency': target,
            'liveLatency': target if state == 'playing' else None,
            'stallCount': t.underruns, 'totalStallTime': t.stall_us / 1e6,
            'objectsNotRendered': t.late,
            analytics.ext('playoutCushion'): t.cushion_ms / 1000}


class _SubMetrics:
    """The subscriber metric sets of the reporter's session `n`, counted
    from when this is made: session, transport, and per track subscribed
    inbound-track, subscription and inbound-media; and the session's
    requests since it began. With `simulate`, the values modelled from
    object counts, the catalog and a playout model too: frames, frame
    size and jitter, and playback, for an mpeg2ts track played out on its
    PCR or from `playback` for other tracks."""

    def __init__(self, session, n: int, sub: MediaSubscriber, lane: _TsLane,
                 simulate: bool = False,
                 playback: Optional[_Playback] = None):
        self.session, self.n = session, n
        self.sessions = analytics.SessionSets(session, n)
        self.sub, self.lane, self.simulate = sub, lane, simulate
        self.playback = playback
        self.inbound = analytics.InboundCounters()
        self._rates: Dict[str, analytics.Rate] = {}
        # The last catalog with tracks: the closing one has none.
        self._catalog: Optional[Catalog] = None
        # name -> (track, its counts when this was made or it came, the
        # counts of the name's tracks before it).
        self._base = {name: (t, _track_counts(t), {})
                      for name, t in sub.tracks.items()}
        # The render track's frames decoded before this session.
        t = playback.model() if playback is not None else None
        self._decoded = (playback.name, t.on_time) if t else (None, 0)
        # Request IDs of the subscriptions whose final set went.
        self._ended: set = set()

    def view(self, simulate: bool = False,
             playback: Optional[_Playback] = None) -> '_SubMetrics':
        """These counts as another route reports them: the same sets,
        with its own rates and final sets, `simulate` and `playback`."""
        v = _SubMetrics(self.session, self.n, self.sub, self.lane, simulate,
                        playback)
        v.sessions, v.inbound = self.sessions, self.inbound
        v._base = self._base
        return v

    def _since(self, name: str, track) -> tuple:
        """(the counts of the name's tracks since this was made, those
        of `track` alone); `track` None: the last one's."""
        base = self._base.get(name)
        if track is None:
            if base is None:
                return {}, {}
            track = base[0]
        now = _track_counts(track)
        if base is None:
            base = self._base[name] = (track, dict.fromkeys(now, 0), {})
        elif base[0] is not track:
            old, start, before = base
            gone = _track_counts(old)
            before = {k: before.get(k, 0) + gone.get(k, 0) - start.get(k, 0)
                      for k in {*before, *gone}}
            base = self._base[name] = (track, dict.fromkeys(now, 0), before)
        own = {k: v - base[1].get(k, 0) for k, v in now.items()}
        total = dict(base[2])
        for k, v in own.items():
            total[k] = total.get(k, 0) + v
        return total, own

    def _subscription(self, name: str, track):
        """The subscription that carries `track` on this session: the
        track's own, or a feed's."""
        feeds = self.sub.feeds
        if feeds is None:
            return track if track.session is self.session else None
        tf = feeds.tracks.get(name) if isinstance(feeds, MediaFeeds) else feeds
        if tf is None:
            return None
        return next((f.sub for f in tf.feeds.values()
                     if f.session is self.session and f.sub is not None),
                    None)

    async def refresh(self) -> None:
        await self.sessions.refresh()

    def __call__(self, now_ms: int) -> list:
        sets = self.sessions(now_ms) + self.sessions.ended()
        sets += analytics.request_sets(self.session, self.n, now_ms)
        return sets + self.media_sets(now_ms)

    def media_sets(self, now_ms: int) -> list:
        """The sets of the tracks subscribed, and playback."""
        sets = []
        sid, n, sub = self.sessions.id, self.n, self.sub
        catalog = sub.catalog
        if catalog is not None and catalog.tracks:
            self._catalog = catalog
        catalog = self._catalog
        lane, p = self.lane, self.lane.player
        sim = self.simulate
        ext = analytics.ext
        pb = self.playback if sim else None
        played = pb.model() if pb is not None else None
        playing = []
        for name in dict.fromkeys([*sub.tracks, *self.inbound.names()]):
            track = sub.tracks.get(name)
            entry = catalog.find(name) if catalog is not None else None
            ns = (track.namespace if track is not None
                  else entry.namespace if entry is not None
                  and entry.namespace else sub.namespace)
            ref = dict(namespace=ns.split('/'), trackName=name,
                       sessionId=sid)
            it = analytics.label('inbound-track', n, name)
            snap = self.inbound.snapshot(name)
            if sub.feeds is not None:
                # The relays' merge drops repeats unseen.
                del snap['duplicateCount']
            counts, own = self._since(name, track)
            if 'lost' in counts:
                snap.update(objectsLost=counts['lost'],
                            objectsLate=counts['late'])
            if sub.feeds is None:
                # Through feeds, a track's streams are several sessions'.
                if 'reset' in counts:
                    snap['streamsReset'] = counts['reset']
                if ('completed' in counts
                        and snap.get('deliveryMode') == 'subgroup'):
                    snap['groupsCompleted'] = counts['completed']
            if 'repairs' in counts:
                snap[ext('objectsRepaired')] = counts['repaired']
                snap[ext('objectsRepairedLate')] = counts['repaired_late']
            sets.append(analytics.metric_set(
                'inbound-track', it, now_ms, **ref, **snap))
            req = (self._subscription(name, track) if track is not None
                   else None)
            if req is not None and req.request_id is not None:
                state = analytics.subscription_state(req)
                ended = state in ('done', 'error')
                if not (ended and req.request_id in self._ended):
                    sets.append(analytics.metric_set(
                        'subscription',
                        analytics.label('subscription', n, req.request_id),
                        now_ms, **ref, trackId=it, requestId=req.request_id,
                        state=state,
                        # A feed's FETCHes are counted per track, not per
                        # subscription.
                        repairRequestCount=(own.get('repairs')
                                            if sub.feeds is None else None),
                        **_subscription_members(req, ended)))
                    if ended:
                        # Its final set: sent once.
                        self._ended.add(req.request_id)
                        sets[-1]['ended'] = True
            if entry is None:
                continue
            if (track is not None and entry.role in ('video', 'audio')
                    and entry.packaging in MEDIA_PACKAGINGS):
                playing.append(it)
            rate = self._rates.setdefault(name, analytics.Rate())
            media = dict(trackId=it, kind=entry.role, codec=entry.codec,
                         bitrate=rate.take(snap['bytesReceived'], now_ms))
            if sim:
                video = (entry.role == 'video'
                         and entry.packaging != PACKAGING_MPEG2TS)
                # The MPEG-TS playout model's PCR jitter.
                jitter = (p._jitter / 1e9
                          if p is not None and name == lane.name else None)
                decoded = None
                if video and played is not None and name == pb.name:
                    was, before = self._decoded
                    decoded = played.on_time - (before if was == name else 0)
                media.update(
                    framesReceived=snap['objectsReceived'] if video else None,
                    framesDecoded=decoded, jitter=jitter,
                    frameWidth=entry.width if video else None,
                    frameHeight=entry.height if video else None)
            sets.append(analytics.metric_set(
                'inbound-media', analytics.label('inbound-media', n, name),
                now_ms, **media))
        m = p.model if p is not None else None
        if sim and m is not None and lane.name:
            sets.append(analytics.metric_set(
                'playback', analytics.label('playback', 1), now_ms,
                trackIds=[analytics.label('inbound-track', n, lane.name)],
                state='playing' if m.last is not None else 'startup',
                stallCount=m.breaks, totalStallTime=m.break_ns / 1e9,
                **{ext('playoutCushion'): p.buffer_ms / 1000,
                   ext('rebuffers'): m.rebuffers,
                   ext('packetsLate'): m.late}))
        elif pb is not None and pb.name is not None:
            entry = catalog.find(pb.name) if catalog is not None else None
            sets.append(analytics.metric_set(
                'playback', analytics.label('playback', 1), now_ms,
                trackIds=playing or None,
                renderGroup=entry.renderGroup if entry is not None else None,
                **pb.members(now_ms * 1000, ended=bool(
                    catalog is not None and catalog.isComplete))))
        return sets


class _ServedSets:
    """--session-analytics: SessionAnalytics.sets for each relay session,
    its inbound-track, subscription and inbound-media sets once the
    subscriber has its tracks (start()). Each session counts the objects
    received as --analytics does, merged across relays; modelled values
    are left out, as these reports cannot be marked simulated."""

    def __init__(self, reporter_id: str, numbers: SessionNumbers):
        # The run's reporter, as on the --analytics route.
        self.reporter_id, self.numbers = reporter_id, numbers
        self.sub: Optional[MediaSubscriber] = None
        self.lane: Optional[_TsLane] = None
        self._metrics: Dict[Any, _SubMetrics] = {}
        self._tasks: set = set()
        self._failed = False
        # The relay sessions served, while they live.
        self._sessions: weakref.WeakSet = weakref.WeakSet()

    def start(self, sub: MediaSubscriber, lane: _TsLane) -> None:
        self.sub, self.lane = sub, lane

    def follow(self, session) -> None:
        """SUBSCRIBE to `session`'s relay reports."""
        self._sessions.add(session)
        task = asyncio.ensure_future(
            follow_session_analytics(session, {'reports_rx': 0}))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def open_sessions(self) -> list:
        """The relay sessions served that are still open."""
        return [s for s in self._sessions
                if getattr(s, '_close_err', None) is None]

    def record(self, name: str, group: int, obj: int, size: int,
               subgroup: Optional[int]) -> None:
        for m in self._metrics.values():
            m.inbound.record(name, group, obj, size, subgroup)

    def restart(self, name: str) -> None:
        for m in self._metrics.values():
            m.inbound.restart(name)

    def metrics(self, session: Any) -> _SubMetrics:
        """`session`'s counts, which --analytics reads too (view()), made
        on first use; start() first."""
        m = self._metrics.get(session)
        if m is None:
            self._metrics = {s: v for s, v in self._metrics.items()
                             if getattr(s, '_close_err', None) is None}
            m = self._metrics[session] = _SubMetrics(
                session, self.numbers(session), self.sub, self.lane)
        return m

    def __call__(self, session: Any, n: int, now_ms: int) -> list:
        if self.sub is None or self._failed:
            return []
        try:
            return self.metrics(session).media_sets(now_ms)
        except Exception:
            # The session's own sets go on without these.
            self._failed = True
            logger.exception("SUB: session analytics viewer sets failed")
            return []


def _track_counts(track) -> Dict[str, int]:
    """A subscribed track's own counts: an mpeg2ts track's objects passed
    over (lost) and arriving after that (late), with repair its FETCHes,
    the objects they placed and those that came too late; and its
    subgroup streams reset and groups received whole where it tells
    them."""
    out: Dict[str, int] = {}
    order = getattr(track, 'order', None)
    if order is not None:
        out.update(lost=order.skipped_objects, late=order.lost_late)
        if getattr(track, 'repair_s', 0):
            out.update(repairs=track.repairs, repaired=track.repaired,
                       repaired_late=order.late_fetched)
    for key, name in (('reset', 'streams_reset'),
                      ('completed', 'groups_completed')):
        value = getattr(track, name, None)
        if value is not None:
            out[key] = value
    return out


_GROUP_ORDERS = {1: 'ascending', 2: 'descending'}


def _subscription_members(req, ended: bool) -> Dict[str, Any]:
    """A subscription set's members its SubscribedTrack `req` keeps: the
    values in effect, response and first-object times, time paused, and
    once `ended` by PUBLISH_DONE, its code and reason."""
    forward = getattr(req, 'forward', None)
    paused = None if forward is None else not forward
    asked = getattr(req, 'subscribed_at', None)
    took = getattr(req, 'established_at', None)
    first = getattr(req, 'first_object_at', None)
    out: Dict[str, Any] = {
        'paused': paused,
        'priority': getattr(req, 'subscriber_priority', None),
        'groupOrder': _GROUP_ORDERS.get(getattr(req, 'group_order', None))}
    if asked is not None and took is not None:
        out['responseTime'] = analytics.histogram(
            [max(took - asked, 0.0)], RESPONSE_TIME_BOUNDS)
    if took is not None and first is not None:
        out['firstObjectTime'] = round(max(first - took, 0.0), 6)
    if took is not None and paused is False:
        out['totalPauseTime'] = 0.0
    elif took is not None and paused and not ended:
        # It asked for Forward State 0 and sends no update.
        out['totalPauseTime'] = round(time.monotonic() - took, 3)
    if ended:
        end, done = getattr(req, 'end', None), getattr(req, 'publish_done',
                                                       None)
        if end is not None and end.kind is TrackEndKind.DONE:
            code, reason = end.code, end.reason
        elif end is None and done is not None:
            code, reason = done.status_code, done.reason
        else:
            code = reason = None
        prof = getattr(getattr(req, 'session', None), '_profile', None)
        if code is not None and prof is not None:
            code = SubscribeDone.wire_code(int(code), prof)
        out['errorCode'] = None if code is None else int(code)
        out['reason'] = analytics.reason_text(reason)
    return out


def _request_key(request) -> tuple:
    return (request.connection_uri, request.namespace, request.track)


class _Collectors:
    """Sessions to the collection points --analytics-allow lets reports go
    to, one per URI and authorization, shared by every analytics track
    reporting there."""

    def __init__(self, args):
        # What dialling takes from the flags; no reference to args.
        self._allow = tuple(args.analytics_allow or ())
        self._kw = _cli.transport_kwargs(args)
        self._client = dict(verify_tls=not args.insecure,
                            supported_drafts=args.draft, debug=args.debug)
        self._token_type = (getattr(args, 'auth_token_type', None)
                            or DEFAULT_TOKEN_TYPE)
        self._timeout = _cli.setup_timeout(args)
        self.sessions = analytics.CollectorSessions(self._dial)

    async def connect(self, uri: str, relay_url: Optional[str],
                      auth_info=None, own: bool = False):
        """(session, the stack that gives it back) at `uri`; `own`: with
        this end's auth, else `auth_info`'s CAT. Raises when it may not or
        cannot."""
        if not analytics.collector_allowed(uri, relay_url, self._allow):
            raise PermissionError("not the relay's host (--analytics-allow)")
        cat = (auth_info or {}).get('cat')
        return await self.sessions.acquire(
            uri, ('own',) if own else ('cat', json.dumps(cat)))

    def for_session(self, relay_url: str) -> Callable:
        """SessionAnalytics.collector for the session to `relay_url`."""
        return functools.partial(self._for_session, relay_url)

    async def _for_session(self, relay_url: str, uri: str, auth_info):
        return await self.connect(uri, relay_url, auth_info)

    async def _dial(self, uri: str, key: tuple):
        relay = parse_relay_url(uri)
        kw = dict(self._kw)
        if key[0] != 'own':
            kw['auth'] = analytics.collector_auth(
                {'cat': json.loads(key[1])}, self._token_type)
        client = MOQTClient(
            relay.host, relay.port, path=relay.path, use_quic=relay.use_quic,
            **self._client, **kw)
        stack = contextlib.AsyncExitStack()
        try:
            async with asyncio.timeout(self._timeout):
                on = await stack.enter_async_context(client.connect())
                await on.client_session_init()
        except BaseException as e:
            await stack.aclose()
            if isinstance(e, asyncio.TimeoutError):
                raise ConnectionError(f"{uri} unreachable") from None
            raise
        return on, stack


class _Reporting:
    """--analytics auto: a reporter on each analytics track the catalog
    asks for, all as the run's reporter: on the media session or, for a
    connectionURI the policy allows, on a session of its own. Each track
    numbers its reports across sessions, and goes on where its collection
    point moves it (REDIRECT, or GOAWAY on its request stream) as that
    policy allows."""

    def __init__(self, args, reporter_id: str, collectors: _Collectors):
        self.args = args
        self.reporter_id = reporter_id
        self.collectors = collectors
        # [request, reporter, the stack of its own session or None]
        self._on: list = []
        # Each request's next sequence, kept across sessions.
        self._sequences: Dict[tuple, int] = {}
        self._tasks: set = set()

    async def start(self, session, catalog, collect: Callable) -> bool:
        """Report as `catalog` asks, on `session` or the collectors it
        names; `collect()` makes a track's metric sets. False when no
        track reports."""
        args = self.args
        for request in analytics.find_requests(catalog.publishTracks,
                                               args.namespace):
            on, stack, uri = session, None, request.connection_uri
            if uri:
                try:
                    on, stack = await self._connect(
                        uri, request.auth_info, own=False)
                except Exception as e:
                    _status(f"  analytics: not reporting to {uri}: "
                            f"{str(e) or type(e).__name__}")
                    continue
            r = analytics.AnalyticsReporter(
                on, request.namespace, 'subscriber', collect(),
                track=request.track, interval_ms=request.interval_ms,
                metric_sets=request.metric_sets,
                reporter_id=self.reporter_id,
                sequence=self._sequences.get(_request_key(request), 0),
                simulated=args.simulate_player)
            await r.start()
            r.on_moved = self._moved
            self._on.append([request, r, stack])
            _status(f"  analytics: {r.fqtn} every {request.interval_ms} ms"
                    + (f" to {uri}" if uri else ""))
        return bool(self._on)

    async def _connect(self, uri: str, auth_info, own: bool):
        return await self.collectors.connect(uri, self.args.url, auth_info,
                                             own)

    def _moved(self, r) -> None:
        task = asyncio.ensure_future(self._follow(r))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _follow(self, r) -> None:
        entry = next((e for e in self._on if e[1] is r), None)
        if entry is None:
            return
        request, _, stack = entry
        own = request.connection_uri is None and request.auth_info is None
        got = await analytics.follow_move(r, functools.partial(
            self._connect, auth_info=request.auth_info, own=own))
        if got is None:
            self._on.remove(entry)
            _status(f"  analytics: {r.fqtn}: not reporting after "
                    f"{r.moved.why}")
        else:
            new, new_stack = got
            entry[1] = new
            new.on_moved = self._moved
            _status(f"  analytics: moved by {r.moved.why} to {new.fqtn}"
                    + (f" at {r.moved.uri}" if r.moved.uri else ""))
            if new_stack is None:
                return
            entry[2] = new_stack
        if stack is not None:
            await stack.aclose()

    async def stop(self, reason: str = '',
                   delivery: Optional[FinalDelivery] = None) -> None:
        """Every track's final report and PUBLISH_DONE at once, delivered
        while its session is up: before it returns, or by `delivery`,
        which then closes their own sessions. `reason`, that of the media
        session's close. Their sequences are kept for the next start()."""
        if delivery is None:
            async with FinalDelivery() as delivery:
                await self.stop(reason, delivery)
            return
        tasks = list(self._tasks)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        on, self._on = self._on, []
        try:
            await asyncio.gather(*(_final_report(r, reason, delivery)
                                   for _, r, _ in on),
                                 return_exceptions=True)
        finally:
            for request, r, stack in on:
                self._sequences[_request_key(request)] = r.sequence
                if stack is not None:
                    delivery.then(stack.aclose)


async def _final_report(r, reason: str, delivery: FinalDelivery) -> None:
    await r.finish(SessionCloseCode.NO_ERROR, reason)
    delivery.add(r.session)


async def run(args):
    _cli.apply_logging(args)
    # True: the mpeg2ts track only; None: decided by the catalog.
    ts_mode = True if _ts_forced(args) else None if args.analyze else False
    if not args.analyze and not ts_mode:
        os.makedirs(args.out, exist_ok=True)
    analysis = (MediaAnalysis(cushion_ms=args.target_latency)
                if args.analyze else None)
    report = None
    inspector = _Inspector(args.inspect) if args.inspect else None
    frame_log = None
    lane = _TsLane(args)
    sub = None
    # The counters of the session reported on, while reporting.
    counting: Optional[analytics.InboundCounters] = None
    # One reporter for the run, its sessions numbered alike on both routes.
    reporter_id = analytics.new_reporter_id()
    numbers = SessionNumbers()
    collectors = args.collectors = _Collectors(args)
    reporting = (_Reporting(args, reporter_id, collectors)
                 if args.analytics == 'auto' else None)
    served = args.served_sets = (_ServedSets(reporter_id, numbers)
                                 if args.session_analytics else None)
    complete = asyncio.Event()
    last_rx = [0.0]

    def _rx(name, msg, _recv_us, group_id, subgroup_id, frame):
        last_rx[0] = time.monotonic()
        if frame is None:
            return
        if counting is not None:
            counting.record(name, group_id, msg.object_id,
                            len(frame.payload), subgroup_id)
        if served is not None:
            served.record(name, group_id, msg.object_id, len(frame.payload),
                          subgroup_id)

    def _timing_of(name):
        track = sub.tracks.get(name) if sub is not None else None
        return track.timing if track is not None else None
    if inspector is not None:
        inspector.timing_of = _timing_of
    if analysis is not None:
        analysis.timing_of = _timing_of

    feeds = None
    listen = getattr(args, 'listen', False)
    pub_feeds: Optional[MediaFeeds] = None
    delivery_timeout = getattr(args, 'delivery_timeout', 0)
    deadline = getattr(args, 'playout_deadline', delivery_timeout)
    resubscribe = (getattr(args, 'on_done', _cli.ON_DONE_STOP)
                   == _cli.ON_DONE_RESUBSCRIBE)

    def _on_feed(feed_session):
        if lane.player is not None and sub is not None and lane.name:
            asyncio.ensure_future(_follow_timeline(
                feed_session, args.namespace, sub.catalog, lane, lane.name))
    follows: list = []
    # The one-relay feed --repair sends LOC, CMAF and LOCMAF tracks through.
    repairing: Optional[MediaFeeds] = None
    if getattr(args, 'ha', None) or listen:
        if listen:
            # The tracks follow the publisher session across reconnects.
            feeds = pub_feeds = MediaFeeds(
                FAILOVER, [_PUBLISHER], setup_timeout=_cli.setup_timeout(args),
                repair_ms=args.repair, on_subscribed=_on_feed,
                delivery_timeout_ms=delivery_timeout,
                playout_deadline_ms=deadline,
                publisher_restarts=True, retry_refused=True)
        elif ts_mode:
            feeds = MsftsFeeds(args.ha, args.urls,
                               setup_timeout=_cli.setup_timeout(args),
                               on_subscribed=_on_feed,
                               delivery_timeout_ms=delivery_timeout,
                               playout_deadline_ms=deadline,
                               publisher_restarts=True, retry_refused=True)
        else:
            feeds = MediaFeeds(args.ha, args.urls,
                               setup_timeout=_cli.setup_timeout(args),
                               repair_ms=args.repair,
                               on_subscribed=_on_feed,
                               delivery_timeout_ms=delivery_timeout,
                               playout_deadline_ms=deadline,
                               publisher_restarts=True, retry_refused=True)
        lane.feeds = feeds

    # The catalog through each relay or publisher session as it comes up.
    def _catalog_via(relay_session):
        if sub is not None:
            sub.catalog_via(relay_session)

    metrics = None

    def _publisher_back(s):
        _catalog_via(s)
        if metrics is not None:
            metrics.rebind(s)

    rc = 0
    interrupted = False
    moved_to = contextlib.AsyncExitStack()
    urls = [args.url]
    opened = _closing(collectors, _listen(args, pub_feeds, _publisher_back)
                      if pub_feeds is not None
                      else _dial_relays(args, feeds, _catalog_via)
                      if feeds is not None
                      else _followed(_dial(args), follows, moved_to))

    def _live(s):
        if pub_feeds is not None:
            return pub_feeds.feeds[_PUBLISHER].session
        return s
    t0_us = _now_us()
    async with opened as session:
        # Playback starts at the dial, or once a listener's publisher is up.
        playback = (_Playback(analysis, _now_us() if listen else t0_us,
                              args.target_latency, _timing_of)
                    if args.simulate_player and args.analytics == 'auto'
                    else None)

        def _select(entry):
            nonlocal ts_mode
            if not _wanted(args, entry) or sub is None:
                return False
            ts_entry = _ts_out_track(args, sub.catalog)[0]
            if ts_mode is None:
                ts_mode = ts_entry is not None
            if ts_mode:
                return ts_entry is entry
            if analysis is not None:
                _register(analysis, sub.catalog, entry)
            if playback is not None:
                playback.select(sub.catalog, entry)
            return True

        def _on_frame(name, frame, group_id, object_id):
            if ts_mode:
                lane.on_frame(name, frame, group_id, object_id)
            elif writers is not None:
                writers.on_frame(name, frame, group_id, object_id)

        def _analysis_arrival(*a):
            if analysis is not None and not ts_mode:
                analysis.on_arrival(*a)

        following = set()

        async def _switch_to(entry):
            if sub is None:
                return
            # A name the stream comes back to: its old track has ended.
            old = sub.tracks.get(entry.name)
            if old is not None and getattr(old, 'ended', False):
                sub.tracks.pop(entry.name)
                if counting is not None:
                    counting.restart(entry.name)
                if served is not None:
                    served.restart(entry.name)
            try:
                track = await sub.subscribe_track(entry)
            except Exception as e:
                _status(f"  error: {entry.name}: {e}")
                return
            finally:
                following.discard(entry.name)
            if track is not None:
                lane.follow(entry, track,
                            msfts.track_init(sub.catalog, entry))
                now_on = _live(session)
                if now_on is not None:
                    await _follow_timeline(now_on, args.namespace,
                                           sub.catalog, lane, entry.name)

        def _on_catalog(catalog):
            if args.show_catalog:
                _status(catalog.to_json(indent=2))
            if catalog.isComplete:
                complete.set()
            if (not ts_mode or lane.track is None or sub is None
                    or getattr(args, 'ha', None)):
                return
            entry = _ts_out_track(args, catalog)[0]
            if (entry is not None and entry.name != lane.name
                    and entry.name not in following):
                following.add(entry.name)
                asyncio.ensure_future(_switch_to(entry))

        sub = MediaSubscriber(
            session, args.namespace, discover=args.discover,
            track_filter=_select,
            timestamp_errors=_timestamp_policy(args),
            on_catalog=_on_catalog, repair_ms=args.repair,
            feeds=feeds, delivery_timeout_ms=delivery_timeout,
            playout_deadline_ms=deadline, fec=getattr(args, 'fec', False),
            resubscribe=resubscribe)
        writers = (None if args.analyze or ts_mode
                   else _Writers(args.out, sub, pipe_role=args.pipe,
                                 wanted=functools.partial(_wanted, args)))
        sub.on_frame = _on_frame
        sub.object_log = lane.object_log
        sub.playout_ms = args.ts_playout or 0
        if args.frame_log:
            frame_log = _FrameLog(args.frame_log, sub)
        sub.on_arrival = _fan(inspector and inspector.on_arrival,
                              analysis and _analysis_arrival,
                              playback and playback.own
                              and playback.on_arrival,
                              frame_log and frame_log.on_arrival, _rx)
        try:
            if feeds is None:
                session, urls, catalog = await _start(args, moved_to,
                                                      session, sub)
            else:
                catalog = await sub.start(timeout=_cli.setup_timeout(args))
        except MOQTRequestError as e:
            hint = (f" — no publisher on '{args.namespace}'?"
                    if e.error_code == RequestErrorCode.DOES_NOT_EXIST else "")
            _status(f"  error: {e}{hint}")
            sys.exit(2)
        except asyncio.TimeoutError:
            refused = ''.join(f"; {k}: {e}"
                              for k, e in sub.catalog_refusals.items())
            _status(f"  error: no catalog received on "
                    f"'{args.namespace}' within "
                    f"{_cli.setup_timeout(args)}s{refused}")
            sys.exit(2)
        except RuntimeError as e:
            _status(f"  error: {e}")
            sys.exit(2)
        _status(f"  catalog: {[t.name for t in catalog.tracks]}")
        if ts_mode and not sub.tracks:
            entry, why = _ts_out_track(args, catalog)
            flag = '--ts-out' if args.ts_out else (
                '--ts-playout' if args.ts_playout is not None
                else '--arrival-log' if args.arrival_log else '--ha')
            _status(f"  error: {flag}: " + (
                why or f"track '{entry.name}' was not subscribed: its "
                       f"MSFTS fields are invalid"))
            sys.exit(2)
        if not sub.tracks:
            _status("  error: no media catalog track"
                    + (f" named '{args.trackname}'" if args.trackname
                       else "")
                    + (f" of packaging {args.packaging}" if args.packaging
                       else ""))
            sys.exit(2)
        # One relay: the feed a GOAWAY moves the tracks onto; a track with
        # --fec repair stays with its session. With --repair and no mpeg2ts
        # track (which repairs itself) the tracks go through it from here,
        # repaired as under --ha.
        one = None
        if feeds is None and not getattr(args, 'fec', False):
            one = MediaFeeds(
                MERGE, [0], setup_timeout=_cli.setup_timeout(args),
                repair_ms=args.repair, on_subscribed=_on_feed,
                delivery_timeout_ms=delivery_timeout,
                playout_deadline_ms=deadline,
                publisher_restarts=True, retry_refused=True,
                resubscribe=resubscribe)
            if args.repair and not any(isinstance(t, MsftsTrackSubscriber)
                                       for t in sub.tracks.values()):
                sub.through(one, 0)
                repairing = one
        metrics = None
        if args.session_metrics:
            metrics = _SessionMetrics(session, _metrics_hook(analysis, lane))
            metrics.start()
        if served is not None:
            served.start(sub, lane)

        def _collect(on):
            """(a maker of a view of session `on`'s --analytics sets, one
            per catalog track, the counters _rx records in); with
            --session-analytics, views of that route's counts, which it
            records."""
            if served is not None:
                base, inbound = served.metrics(on), None
            else:
                base = _SubMetrics(on, numbers(on), sub, lane)
                inbound = base.inbound
            return (lambda: base.view(args.simulate_player, playback),
                    inbound)

        async def _report(on, catalog):
            """Report on session `on` as `catalog` asks."""
            nonlocal counting
            make, inbound = _collect(on)
            started = await reporting.start(on, catalog, make)
            counting = inbound if started else None
        if reporting is not None:
            await _report(session, catalog)
        report = _open_report(
            args.report, csv_header=not ts_mode,
            extra=_SessionMetrics.columns() if metrics is not None else ())
        if ts_mode:
            entry = _ts_out_track(args, catalog)[0]
            lane.start(entry, sub.tracks[entry.name],
                       msfts.track_init(catalog, entry))
            timeline_on = ([session] if feeds is None else
                           [f.session for f in feeds.feeds.values()
                            if f.sub is not None])
            for s in timeline_on:
                await _follow_timeline(s, args.namespace, catalog, lane,
                                       entry.name)
        if args.pipe == 'audio':
            a = catalog.find('audio')
            if a and (a.codec or '').startswith('mp4a'):
                _status("  piping ADTS aac — play with: ffplay -i -")
            else:
                layout = ('mono' if (a and a.channelConfig == '1')
                          else 'stereo')
                _status(f"  piping s16le — play with: ffplay -f s16le "
                        f"-ar {a.samplerate if a else 48000} "
                        f"-ch_layout {layout} -i -")
        elif args.pipe == 'video':
            _status("  piping h264 — play with: ffplay -fflags nobuffer "
                    "-flags low_delay -probesize 32 -f h264 -i -")

        async def _moved(now_on):
            if metrics is not None:
                metrics.rebind(now_on)
            if reporting is not None:
                with contextlib.suppress(Exception):
                    await reporting.stop("GOAWAY received")
                await _report(now_on, sub.catalog)
        if one is not None:
            follows.append(_Follow(args, session, sub, one, _moved, urls))
        # -Q/-W: the run waits out a lost publisher session.
        closed = (asyncio.get_running_loop().create_future() if listen
                  else feeds.closed if feeds is not None
                  else follows[0].closed if follows
                  else asyncio.ensure_future(session.async_closed()))

        def _ended():
            if sub.feeds is not None:
                return sub.feeds.closed.done()
            return all(getattr(t, 'end', None) is not None
                       for t in sub.tracks.values())
        ending = asyncio.ensure_future(
            _end_of_broadcast(complete, _ended, last_rx))
        stop = _either(closed, ending)
        try:
            if ts_mode:
                await _ts_run(args, lane, stop, report, metrics)
            elif analysis is not None:
                start_us = _now_us()
                analysis.start(start_us)
                try:
                    await _analyze(args, analysis, stop, report, metrics)
                finally:
                    # Summary also on Ctrl-C; late arrivals stay out of it.
                    sub.on_arrival = None
                    rc = _finish_analysis(analysis, start_us, _now_us(),
                                          report, metrics)
            else:
                try:
                    async with asyncio.timeout(
                            args.duration + 5 if args.duration else None):
                        while not writers.pipe_closed and not stop.done():
                            await asyncio.sleep(0.1)
                except asyncio.CancelledError:
                    # Ctrl-C: frame counts below still print.
                    asyncio.current_task().uncancel()
                    interrupted = True
        except asyncio.TimeoutError:
            pass
        finally:
            for fut in (closed, ending, stop):
                if not fut.done():
                    fut.cancel()
            # The sessions whose connect() block would end their reports.
            ending_on = {} if served is None else {
                id(s): s for s in served.open_sessions()}
            if feeds is None and getattr(sub.session, '_close_err',
                                         None) is None:
                ending_on.setdefault(id(sub.session), sub.session)
            with contextlib.suppress(Exception):
                await _end_reports(reporting, list(ending_on.values()))
            for track in sub.tracks.values():
                if isinstance(track, MsftsTrackSubscriber):
                    track.flush()
            if writers is not None:
                writers.close()
            lane.close()
            if metrics is not None:
                metrics.close()
            if frame_log is not None:
                frame_log.close()
            for t in list(sub.catalog_tasks):
                t.cancel()
        # Before the session closes: a peer that is gone delays that.
        if resubscribe:
            for name, track in sorted(sub.tracks.items()):
                _status(f"  {name}: subscribed again {track.resubscribes} "
                        f"times after TOO_FAR_BEHIND")
        if ts_mode:
            return _ts_status(args, lane)
        if repairing is not None:
            r = repairing.repairs()
            _status(f"  repair: {r['fetches']} FETCHes, {r['objects']} "
                    f"objects, {r['expired']} expired, {r['skipped']} "
                    f"skipped")
        for line in _feeds_lines(args, feeds):
            _status(line)
        if writers is None:
            return rc
        for name in sorted(set(writers.counts) | set(sub.tracks)):
            line = f"  {name}: {writers.counts.get(name, 0)} frames"
            track = sub.tracks.get(name)
            rejected = getattr(track, 'objects_rejected', None)
            if rejected is not None:
                line += f", {rejected} rejected"
            _status(line)
        if args.pipe is None:
            files = [os.path.basename(fh.name) for fh in writers.h264.values()]
            files += [n for n, f in (("video.ivf", writers.ivf),
                                     ("audio.wav", writers.wav),
                                     ("audio.aac", writers.aac)) if f]
            files += [os.path.basename(fh.name)
                      for fh in writers.cmaf.values()
                      if fh is not sys.stdout.buffer]
            files += [os.path.basename(fh.name) for fh in writers.ts.values()]
            _status(f"  wrote {args.out}/{{{', '.join(files)}}} — "
                    f"play each with ffplay")
        received = sum(writers.counts.values()) + sum(
            getattr(t, 'objects_rejected', None) or 0
            for t in sub.tracks.values())
        if sub.tracks and not received and not interrupted:
            _status(f"  FAIL: no objects delivered on "
                    f"{', '.join(sorted(sub.tracks))}")
            return 1
        return rc


def _ha_lines(feeds) -> list:
    """--ha exit lines: switches and rejoins (and with MediaFeeds the
    repair counts), then one line per relay."""
    head = f"  {feeds.mode}: {feeds.switches} switches, {feeds.rejoins} rejoins"
    if isinstance(feeds, MediaFeeds):
        r = feeds.repairs()
        if r['fetches']:
            head += (f", repair {r['fetches']} FETCHes, {r['objects']} "
                     f"objects, {r['expired']} expired, {r['skipped']} "
                     f"skipped")
    lines = [head]
    for url in feeds.feeds:
        st = feeds.stats(url)
        lag = '' if st['lag_ms'] is None else f", lag {st['lag_ms']} ms"
        lines.append(f"  relay {url}: {feeds.role(url)}, {st['objects']} "
                     f"objects, {st['copies']} copies{lag}")
    return lines


def _feeds_lines(args, feeds) -> list:
    """The exit lines of --ha, or the reconnect count of -Q/-W."""
    if feeds is None:
        return []
    if getattr(args, 'ha', None):
        return _ha_lines(feeds)
    return [f"  publisher: {feeds.rejoins} reconnects"]


def _ts_status(args, lane: _TsLane) -> int:
    """The TS run's last lines; 1 when no object arrived."""
    track = lane.track
    line = (f"  {lane.name}: {lane.objects} objects, "
            f"{lane.bytes // lane.packet_size} packets")
    if track is not None:
        line += (f", {track.objects_rejected} rejected, "
                 f"{track.order.late} late, {track.order.skipped} skipped")
        if track.repair_s:
            line += (f", repair {track.repairs} FETCHes, {track.repaired} "
                     f"objects, {track.repairs_expired} expired, "
                     f"{track.repairs_skipped} skipped, "
                     f"{track.repairs_late} late")
        if getattr(track, 'fec', None) is not None:
            line += f", FEC {track.rebuilt} rebuilt"
    if lane.switches:
        line += f", {lane.switches} track switches"
    feeds = lane.feeds
    p = lane.player
    if p is not None and p.model is not None:
        line += (f"; playout {p.buffer_ms} ms: {p.model.late} late, "
                 f"{p.model.breaks} breaks")
    if track is not None:
        line += (f"; {track.order.skipped_objects} objects passed over, "
                 f"{track.order.short_groups} groups cut short, "
                 f"{track.resets} streams reset")
    _status(line)
    asked = getattr(track, 'asked_at', None)
    if asked is not None and lane.first_out is not None and not lane.switches:
        def after(at):
            return ('none' if at is None
                    else f"{at / 1e6 - asked * 1000:.0f} ms")
        _status(f"  joined: first byte {after(lane.first_out)}, first key "
                f"frame {after(lane.first_key)} after SUBSCRIBE")
    for ln in _feeds_lines(args, feeds):
        _status(ln)
    if args.ts_out:
        _status(f"  wrote {args.ts_out}")
    if not lane.objects:
        _status(f"  FAIL: no objects delivered on {lane.name or 'any track'}")
        return 1
    return 0


async def _main(args):
    """run() as the program: SIGTERM stops it as Ctrl-C does, so the
    summaries still print."""
    task = asyncio.current_task()
    try:
        if task is not None:
            asyncio.get_running_loop().add_signal_handler(
                signal.SIGTERM, task.cancel)
    except (NotImplementedError, RuntimeError, ValueError):
        pass
    return await run(args)


def main():
    try:
        sys.exit(_cli.run(_main(parse_args())))
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass


if __name__ == '__main__':
    main()
