#!/usr/bin/env python3
"""LOC/MSF media publisher — publishes an MSF broadcast (catalog +
audio, plus video from an mp4) to a relay.

  # audio-only (synthesized pcm-s16 tone), 30 s
  %(prog)s moqt://localhost:4433/ -N demo/live -t 30

  # audio + H.264 video lifted from an mp4 (no re-encode)
  %(prog)s https://relay.example/moq-relay -N demo/live --mp4 clip.mp4

  # relays that ignore bare PUBLISH: announce the namespace instead
  %(prog)s https://relay.example/ -N demo/live --mp4 clip.mp4 --pub-ns

  # the same broadcast to two relays: one process, one set of timestamps
  %(prog)s moqt://relay-a:4433/ moqt://relay-b:4433/ -N demo/live --mp4 clip.mp4

  # an ABR ladder: video (with audio), video_1 and video_2, one altGroup
  %(prog)s https://relay.example/ -N demo/abr --mp4 1080.mp4 --mp4 720.mp4 \\
    --mp4 360.mp4 --loop --timestamp-mapping

The video track sends the mp4's samples byte-for-byte as LOC canonical
payloads (loc-02 §2.1.3); the avcC extradata rides the catalog
initDataList and VIDEO_CONFIG group-start properties. Frames pace to
their timestamps (--no-pace to blast). With --annexb, or --no-catalog,
H.264/H.265 goes out as Annex B with the parameter sets in every key
frame (loc-04 §2.1.1, §2.1.4) and codec avc3/hev1.

  # live H.264 Annex-B ingest (OBS/ffmpeg pipe; frames stamped on arrival)
  ffmpeg -i INPUT -c:v copy -bsf:v h264_mp4toannexb \\
    -f h264 - | %(prog)s https://relay.example/moq-relay -N obs --h264 -

  # live MPEG-TS ingest over SRT: H.264 + AAC stamped from the PES PTS;
  # listens for an encoder and waits for the next one when it drops
  # (needs the srt extra: pip install 'aiomoqt[srt]')
  %(prog)s https://relay.example/moq-relay -N obs \\
    --ts 'srt://0.0.0.0:9000?mode=listener'

  # the same as MSFTS, calling the encoder (retries 1 s doubling to 30 s)
  %(prog)s moqt://relay.example:4433/ -N contrib/feed \\
    --ts srt://encoder.example:9000 --msfts

  # MPEG-TS contribution as MSFTS: the TS packets themselves, unmodified,
  # seven to an object as they arrive on UDP port 5000
  %(prog)s moqt://relay.example:4433/ -N contrib/feed --ts udp://@:5000 --msfts

  # an MPEG-TS file as a live MSFTS feed: sent at the pace of its PCR
  # and repeated, its timestamps and continuity counters running on
  %(prog)s moqt://relay.example:4433/ -N contrib/feed --ts clip.ts --msfts --loop

  # HLS/DASH (anything FFmpeg opens) as CMAF tracks; needs the media
  # extra: pip install 'aiomoqt[media]'. --rendition all is experimental.
  %(prog)s https://relay.example/moq-relay -N vod --input https://cdn.example/master.m3u8
  %(prog)s https://relay.example/moq-relay -N abr --input https://cdn.example/live.mpd --rendition all

With --player-base or $AIOMOQT_PLAYER_URL set, each run prints a
ready-to-paste player URL per relay. Relays on different drafts need a
--draft all of them accept.

When the duration ends, the source ends, or on SIGINT/SIGTERM, a last
catalog group carries an independent catalog with isComplete and no
tracks (msf-01 §11.3); each track then ends with End of Track, then
PUBLISH_DONE TRACK_ENDED, then PUBLISH_NAMESPACE_DONE for an announced
namespace. `-t 0` sets no duration: the run lasts until a signal.

Catalog Group IDs start at the wall clock in milliseconds and media
tracks at --initial-group-id, so a restarted publisher numbers on above
the groups a relay still holds from the last run.

Exit status: 0 when the duration ends or on SIGINT/SIGTERM; 2 for a usage
error; 64 when an object does not fit a datagram; 69 when no relay can be
reached, or every relay is lost (with --reconnect: none is back when the
duration ends); 70 for an internal error, including a source pub_media
cannot read.
"""
import argparse
import asyncio
import concurrent.futures
import contextlib
import functools
import json
import logging
import math
import os
import queue
import signal
import sys
import threading
import time
import traceback
import uuid
from fractions import Fraction
from typing import Any, Dict, List, NamedTuple, Optional, Union

from aiomoqt.cat import DEFAULT_TOKEN_TYPE
from aiomoqt.client import FINAL_REPORT_S, MOQTClient
from aiomoqt.delivery import DatagramTooLarge
from aiomoqt.fanout import FanoutPublisher
from aiomoqt.media import (
    Catalog, CatalogTrack, InitData, LocTrackPublisher, LocmafTrackPublisher,
    StreamMapping,
)
from aiomoqt.media.catalog import (
    CATALOG_TRACK_NAME, INIT_TYPE_INLINE, INIT_TYPE_OBJECT_PROPERTY,
    INIT_TYPE_TRACK_PROPERTY, MEDIA_PACKAGINGS, MSF_VERSION, PACKAGING_CMAF,
    PACKAGING_LOC, PACKAGING_LOCMAF, PACKAGING_MPEG2TS, STREAM_MAPPING_OBJECT,
)
from aiomoqt.media.cmaf import CmafChunker, chunk_decode_time, prft_box
from aiomoqt.media.ingest import INSTALL_HINT, RENDITIONS, Ingest
from aiomoqt.media.loc import LOC_PROP_AUDIO_CONFIG, LOC_PROP_VIDEO_CONFIG
from aiomoqt.media import analytics, fec, msfts
from aiomoqt.media.broadcast import (FEC_BLOCK_SPAN_S, FecMsftsTrackPublisher,
                                     set_delivery_timeout)
from aiomoqt.media.locmaf import LOCMAF_VERSION, SUPPORTED_LOCMAF_VERSIONS
from aiomoqt.media.mpegts import TsCadence, TsDemuxer, TsRates
from aiomoqt.media.timeline import (
    MediaTimeline, MediaTimelinePublisher, timeline_name, timeline_track,
)
from aiomoqt.media.tspacer import PacedTsFile
from aiomoqt.media.srt import SrtInput, SrtUnavailable, is_srt_url
from aiomoqt.media.udp import UdpInput, is_udp_url, parse_udp_url
from aiomoqt.media.sources import (
    AnnexBAssembler, HevcAnnexBAssembler, Mp4Reader, avcc_codec_string,
    hevc_sps_info, hvcc_codec_string, pcm_tone_frames, sps_dimensions,
)
from aiomoqt.messages import SubscribeDone
from aiomoqt.request_stats import RESPONSE_TIME_BOUNDS
from aiomoqt.session_analytics import (FinalDelivery, SessionAnalytics,
                                       SessionNumbers)
from aiomoqt.track import TrackState
from aiomoqt.types import MOQTRequestError
from aiomoqt.utils import cli as _cli
from aiomoqt.utils.timing import MediaTimestamps, round_us
from aiomoqt.utils.workers import apply_compat, follow_session_analytics
from aiomoqt.utils.url import (
    goaway_host_allowed, goaway_targets, local_address, parse_relay_url,
    url_origin,
)

log = logging.getLogger(__name__)

# Exit status when an object does not fit a datagram.
EXIT_DATAGRAM_TOO_LARGE = 64
# No relay reachable, or every relay lost.
EXIT_UNAVAILABLE = 69
# An internal error, including a source pub_media cannot read.
EXIT_SOFTWARE = 70

# A relay that has not answered by then is down.
_DIAL_TIMEOUT_S = 4.0
# --reconnect: redial 1, 2, 4 ... s apart, at most this.
_RECONNECT_MAX_S = 30.0
# At a GOAWAY the old session is left this long before its Timeout, or
# within _DIAL_TIMEOUT_S of it when the Timeout is 0.
_GOAWAY_MARGIN_S = 0.5
# The longest wait for the answer to each PUBLISH of a move.
_ANSWER_S = 5.0
# A session up this long resets the redial backoff, and a moved one
# makes its relay the one redialled; one lost or sent GOAWAY sooner goes
# back to the relay it left.
_SETTLED_S = 30.0
# Signal shutdown: the most spent waiting for PUBLISH_DONEs to go out.
_SHUTDOWN_DRAIN_S = 0.5

_SAMPLERATE = 48000
_CHANNELS = 2
_FRAME_MS = 20
# LOCMAF audio from --mp4 by default: ~1 s groups, so deltas carry most
# frames.
_LOCMAF_AUDIO_GROUP_US = 1_000_000
# LOC and CMAF audio by default: each group opens a subgroup stream per
# subscriber.
_AUDIO_FRAMES_PER_GROUP = 10


def parse_args():
    parser = _cli.make_parser(
        'LOC/MSF media publisher (catalog + pcm tone + optional mp4 '
        'video)', epilog=__doc__)
    _cli.add_endpoints(parser)
    # Fresh per run: a relay caches objects under a namespace, so
    # reusing one serves a later subscriber stale groups from the
    # previous broadcast. The suffix sits under a fixed prefix so a
    # subscriber can still find it by namespace discovery (§9.4)
    # without being told, and the player URL carries it verbatim.
    _cli.add_identity(
        parser, namespace=f'aiomoqt/demo-{uuid.uuid4().hex[:4]}',
        namespace_help='MoQT namespace (default: aiomoqt/demo-<rand4>, '
                       'fresh per run; pass one explicitly to pin it)')
    parser.add_argument('--mp4', action='append', default=None,
                        metavar='FILE',
                        help='Publish this mp4\'s H.264, H.265 or AV1 track '
                             'as video (samples pass through, no decode). '
                             'Repeatable: the first file gives the audio and '
                             'track video, each further one a video-only '
                             'track video_1, video_2, ...')
    parser.add_argument('--loop', action='store_true',
                        help='Loop the mp4, or the --ts file, for the full '
                             'duration')
    parser.add_argument('--h264', type=str, default=None, metavar='FILE',
                        help='Publish a live H.264 Annex-B elementary '
                             'stream ("-" = stdin, e.g. an ffmpeg/OBS '
                             'pipe); frames are stamped on arrival')
    parser.add_argument('--ts', type=str, default=None, metavar='FILE',
                        help='Publish a live MPEG-TS stream ("-" = stdin, '
                             'udp://[@][HOST]:PORT to receive datagrams, '
                             'joining HOST when it is a multicast group, or '
                             'srt://HOST:PORT[?mode=listener] to call or '
                             'listen, reopened when it ends; srt needs '
                             'aiomoqt[srt]): '
                             'H.264 or H.265 video and AAC or Opus audio, '
                             'stamped from the PES timestamps. Each video '
                             'stream is a track: video, video_1, ... in PMT '
                             'order; audio is the first audio stream. With '
                             '--msfts, the TS packets themselves. A regular '
                             'file of 188-byte packets is sent at the pace '
                             'of its PCR (--no-pace: as fast as it is read) '
                             'and ends the run at its end; with --loop it '
                             'repeats, its PCR, PTS, DTS and continuity '
                             'counters running on, so only the first pass '
                             'is the file byte for byte.')
    parser.add_argument('--msfts', action='store_true',
                        help='With --ts: publish the TS packets unmodified '
                             'as one mpeg2ts track (draft-gregoire-moq-'
                             'msfts-02, unmodified carriage), named '
                             'program-<PAT program number>, or mux for a '
                             'multi-program stream (-T NAME prefixes it; '
                             '--msfts-track NAME replaces it), '
                             'and its MSF media timeline <name>.timeline. '
                             'Groups start at the first program\'s random '
                             'access points; the PAT and PMT ride the '
                             'catalog initDataList. Packets go out as they '
                             'arrive, no pacing. A PSI change to the program '
                             'number, or from one program to several or '
                             'back, ends the track and publishes the next. '
                             'Until a subscriber takes the track, its '
                             'objects are held, those older than '
                             '--delivery-timeout (else 2 s) dropped.')
    parser.add_argument('--msfts-track', metavar='NAME', default=None,
                        help='With --msfts: the track name, as given (-T '
                             'does not apply). NAME and NAME.timeline are '
                             'PUBLISHed right after setup, before the '
                             'input\'s PSI is read; the catalog follows '
                             'once it is. A PAT change that starts a new '
                             'track names it as -T NAME would.')
    parser.add_argument('--msfts-packets', type=int,
                        default=msfts.DEFAULT_PACKETS, metavar='N',
                        help='With --msfts: TS packets per object, sent '
                             'as soon as N have arrived, or a partial '
                             f'object {msfts.FLUSH_S * 1000:g} ms after '
                             'its first packet; above '
                             f'{msfts.DEFAULT_PACKETS}, plus the time N '
                             'packets take at the measured mux rate and '
                             'the longest recent gap between arrivals, so '
                             'a steady or frame-paced feed fills every '
                             f'object (default: {msfts.DEFAULT_PACKETS}, '
                             '1316 bytes)')
    parser.add_argument('--msfts-subgroup-ms', type=int, default=0,
                        metavar='MS',
                        help='With --msfts: start a new subgroup, on its '
                             'own stream, every MS of PCR time within a '
                             'group, at an object boundary; its Subgroup '
                             'ID is its first Object ID. A delivery '
                             'timeout or a reset then loses that subgroup, '
                             'not the rest of the group (default: 0, one '
                             'subgroup per group)')
    parser.add_argument('--fec-repair', type=int, default=0, metavar='M',
                        help='Experimental. With --msfts: Reed-Solomon '
                             'repair (draft-ramadan-moq-fec-core-01, '
                             'object carriage): M repair objects per block '
                             'of --fec-block objects, sent as datagrams at '
                             'priority 240 on <name>/repair and listed in '
                             'the catalog, so a subscriber that takes them '
                             '(sub_media --fec) rebuilds up to M lost '
                             'objects per block. Default: 0, off')
    parser.add_argument('--fec-block', type=int, default=_FEC_BLOCK,
                        metavar='N',
                        help='Experimental. With --fec-repair: objects per '
                             'block; a block also closes '
                             f'{FEC_BLOCK_SPAN_S * 1000:g} ms after it opens. '
                             'Objects are cut into symbols of at most '
                             f'{fec.MAX_SYMBOL_SIZE} bytes, and a block '
                             'and its repair hold at most 255 symbols '
                             f'(default: {_FEC_BLOCK})')
    parser.add_argument('--input', type=str, default=None, metavar='URL',
                        help='Publish anything FFmpeg opens (HLS or DASH '
                             'playlist, file, ...) as CMAF tracks, paced '
                             'to its timestamps; needs PyAV '
                             f"({INSTALL_HINT})")
    parser.add_argument('--rendition', choices=RENDITIONS, default=None,
                        help='With --input: best = the top video '
                             'rendition (default); all = every video '
                             'rendition, as one catalog alternate group '
                             '(experimental: renditions are fetched in '
                             'turn, so large ladders fall behind real '
                             'time)')
    parser.add_argument('--player-base', type=str,
                        default=os.environ.get('AIOMOQT_PLAYER_URL'),
                        metavar='URL',
                        help='Player page for the URL printed at start '
                             '(default: $AIOMOQT_PLAYER_URL; no player '
                             'line when unset)')
    parser.add_argument('--packaging', choices=MEDIA_PACKAGINGS,
                        default=None,
                        help='Media packaging: loc = per-frame LOC '
                             'payloads (default); cmaf = CMAF chunks '
                             '(moof+mdat per frame, header in catalog '
                             'initDataList); locmaf = the same chunks with '
                             'compact moof headers (draft-einarsson-moq-'
                             'locmaf). cmaf and locmaf need --mp4 or '
                             '--input; --input defaults to cmaf.')
    parser.add_argument('--locmaf-version', choices=SUPPORTED_LOCMAF_VERSIONS,
                        default=LOCMAF_VERSION,
                        help='LOCMAF version with --packaging locmaf: 0.4 = '
                             'draft-einarsson-moq-locmaf-02, signaled in '
                             'packagingMetadata; 0.3 = locmaf-01, in '
                             f'locmafVersion (default: {LOCMAF_VERSION})')
    parser.add_argument('--freq', type=float, default=440.0,
                        help='Tone frequency Hz (default: 440)')
    parser.add_argument('--no-pace', action='store_true',
                        help='Send frames as fast as accepted instead '
                             'of pacing to their timestamps')
    parser.add_argument('-D', '--datagram', action='store_true',
                        help='Send the AUDIO track as ObjectDatagrams')
    parser.add_argument('--no-audio', action='store_true',
                        help='Video only — omit the audio track')
    parser.add_argument('--tone', action='store_true',
                        help='Synthesized pcm-s16 tone audio even when '
                             'the mp4 has an AAC or Opus track (default: '
                             'use the mp4\'s audio when present)')
    parser.add_argument('--target-latency', type=int, default=None,
                        metavar='MS',
                        help='Catalog targetLatency (msf-01 §5.2.8) — '
                             'players size their playout buffer from it')
    _cli.add_publisher_delivery_timeout(parser)
    parser.add_argument('--loc01-compat', action='store_true',
                        help='Also emit timestamps under loc-01\'s '
                             'property id 0x02 for players not yet on '
                             'loc-02 numbering (moq-playa)')
    parser.add_argument('--loc-codecstring', action='store_true',
                        help='Make every LOC object self-describing for '
                             'players without a catalog '
                             '(moq-encoder-player): codec string (0x11, '
                             'CODEC_STRING, loc-05) and, on video, '
                             'frame marking (0x09). Timestamps stay '
                             'wall-clock µs (no timescale).')
    parser.add_argument('--loc-timescale', type=int, default=None,
                        metavar='TICKS',
                        help='LOC timestamps as media time at TICKS per '
                             'second: TIMESCALE (0x08) on the first object '
                             'of each group, and on every object with '
                             '--loc-codecstring. Default: wall-clock µs, '
                             'no TIMESCALE. 1000000 keeps µs values.')
    pub_mode = parser.add_mutually_exclusive_group()
    pub_mode.add_argument('--pub-ns', action='store_true',
                          help='PUBLISH_NAMESPACE only; the relay forwards '
                               'each SUBSCRIBE and objects start on its '
                               'Forward State. Default: bare PUBLISH per '
                               'track (see --forward).')
    pub_mode.add_argument('--pub-both', action='store_true',
                          help='PUBLISH_NAMESPACE plus per-track PUBLISH '
                               '(relays that want both)')
    parser.add_argument('--forward', type=int, default=None, choices=(0, 1),
                        help='Initial Forward State in PUBLISH (§9.13). '
                             '0: send nothing until PUBLISH_OK, SUBSCRIBE '
                             'or an update carries forward=1. 1: start '
                             'right after PUBLISH. Default: 1 with --msfts, '
                             'else 0.')
    parser.add_argument('--no-catalog', action='store_true',
                        help='Publish no catalog track (LOC only): '
                             'receivers configure from the media; '
                             'implies --annexb')
    _cli.add_analytics_request(parser)
    _cli.add_analytics_allow(parser)
    parser.add_argument('--annexb', action='store_true',
                        help='LOC H.264/H.265 video as Annex B: start '
                             'codes instead of length prefixes, parameter '
                             'sets in every key frame instead of '
                             'VIDEO_CONFIG or catalog initData; catalog '
                             'codec avc3/hev1')
    parser.add_argument('--catalog-bitrate', type=int, action='append',
                        default=None, metavar='BPS',
                        help='Catalog bitrate of the video track (of audio '
                             'when there is no video); repeat for each video '
                             'track in order. Default: the '
                             'mp4\'s mean; --ts measures it, and the '
                             'catalog omits it until measured.')
    parser.add_argument('--catalog-audio-bitrate', type=int, default=None,
                        metavar='BPS',
                        help='Catalog bitrate of the audio track, with or '
                             'without video. Default: as for '
                             '--catalog-bitrate.')
    parser.add_argument('--video-alt', choices=('one', 'each'), default=None,
                        help='With several video tracks (--mp4, --ts): one '
                             '= one catalog altGroup for all, a ladder '
                             '(default); each = an altGroup per track, '
                             'views')
    parser.add_argument('--video-label', action='append', default=None,
                        metavar='TEXT',
                        help='Catalog label of a video track; repeat for '
                             'each video track in order (--mp4, --ts)')
    parser.add_argument('--init-data', choices=('catalog', 'track', 'object'),
                        default=None,
                        help='LOC decoder config placement: catalog = '
                             'catalog initData only; track = '
                             'VIDEO_CONFIG/AUDIO_CONFIG Track Property; '
                             'object = Object Property on each group\'s '
                             'first object. Default: catalog initData and '
                             'the Object Property. cmaf and locmaf: '
                             'catalog only.')
    parser.add_argument('--catalog-interval', type=float, default=1.0,
                        metavar='SECONDS',
                        help='Re-emit the full catalog as a new group every '
                             'SECONDS so later viewers can join (0 = '
                             'once at start; default: 1)')
    parser.add_argument('--stats', type=float, default=5.0,
                        metavar='SECONDS',
                        help='Print per-track publish metrics every SECONDS '
                             '(0 disables; default: 5)')
    parser.add_argument('--reconnect', action='store_true',
                        help='Redial a lost relay 1, 2, 4 ... s apart (at '
                             'most 30 s) at the draft it negotiated, until '
                             'the duration ends, and publish to it again; '
                             'the media timeline runs on meanwhile. At a '
                             'relay GOAWAY the address it names is dialled '
                             'over the transport in use, then the other, '
                             'while the old relay publishes on; the old '
                             'relay is left once the new one has answered '
                             'every track, or just before the GOAWAY '
                             'Timeout. Tracks the new relay refused are '
                             'offered again 1, 2, 4 ... s apart. A GOAWAY '
                             'naming no address, one --goaway-follow '
                             'declines or one naming a relay this run '
                             'already publishes to, and a move that fails, '
                             'leave the old relay by then and redial it. A '
                             'moved relay lost or sending GOAWAY within '
                             '30 s is left for the relay before it; one '
                             'that lasts is the relay redialled from then '
                             'on. '
                             'Default: a lost relay is dropped')
    _cli.add_goaway_follow(parser)
    parser.add_argument('--initial-group-id', type=_group_id, default=0,
                        metavar='N',
                        help='First Group ID of every media track (and its '
                             'media timeline); a restarted publisher passes '
                             'one above the last run\'s largest. Not with '
                             '--timestamp-mapping, whose Group IDs follow '
                             'the media timestamps, except with --msfts '
                             '(default: 0)')
    map_group = parser.add_argument_group('object mapping')
    map_group.add_argument(
        '--video-subgroups', choices=('group', 'object'), default='group',
        help='Video objects to subgroup streams: group = one subgroup '
             'stream per group (default); object = one per object, '
             'subgroup ID = object ID. Not with locmaf.')
    map_group.add_argument(
        '--audio-frames-per-group', type=int, default=None, metavar='N',
        help='Audio frames per group, 1-100, one object each (default: '
             '10; locmaf: about 1 s; --datagram: 1). cmaf and locmaf: a '
             'group is one CMAF fragment of N one-frame chunks.')
    map_group.add_argument(
        '--audio-subgroups', choices=('group', 'object'), default='group',
        help='Audio objects to subgroup streams, as --video-subgroups. '
             'Not with locmaf or --datagram.')
    ts_group = parser.add_argument_group('timestamp writing')
    ts_group.add_argument(
        '--timestamp-mapping', action='store_true',
        help='Also send draft-frindell-moq-timestamp timing: Track '
             'Properties TIMESCALE and TIMESTAMP_MAPPING (anchored at the '
             'Unix epoch, group and frame period; the run starts on a '
             'group boundary), OBJECT_TIMESTAMP only on a '
             'frame off schedule, and a prft box on the first CMAF/LOCMAF '
             'object of each group. Sources without a fixed GOP (live '
             'inputs, irregular keyframes; see --ts-cadence) send '
             'OBJECT_TIMESTAMP on every object instead. LOC timestamps '
             'are unchanged. With --msfts: TIMESCALE 90 kHz and '
             'TIMESTAMP_MAPPING anchored at the track\'s start, and on '
             'every object an OBJECT_TIMESTAMP, its first packet\'s PCR '
             'time on the ingest wall clock.')
    ts_group.add_argument(
        '--ts-cadence', type=_cadence, default=None,
        metavar='fps=N[/D],gop=M',
        help='With --ts: the stream keeps a fixed cadence, N/D frames per '
             'second and a key frame every M frames. Implies '
             '--timestamp-mapping, mapped at TIMESCALE 1000 x fps (N for '
             'a fractional rate) with OBJECT_TIMESTAMP only off schedule, '
             'and gives the catalog its framerate.')
    ts_group.add_argument(
        '--start-at', type=int, default=None, metavar='USEC',
        help='With --timestamp-mapping and --mp4 or --ts: start the run at '
             'this instant, µs since the Unix epoch. It must be a video '
             'group boundary (an audio one without video). Default: the '
             'next boundary.')
    out_group = parser.add_argument_group('machine output')
    out_group.add_argument(
        '--stats-json', action='store_true',
        help='Events as "@mtt <json>" lines on stdout (ready once a relay '
             'is up, anchor with --timestamp-mapping, stats every '
             '--stats interval, endpoint_lost, '
             'endpoint_up, done; session_metrics with --session-metrics); '
             'human output goes to stderr')
    _cli.add_run(parser)
    _cli.add_session(parser)
    _cli.add_ca_file(parser)
    _cli.add_keepalive(parser, default=10)
    _cli.add_session_metrics(parser)
    _cli.add_session_analytics(parser)
    _cli.add_session_analytics_request(parser)
    _cli.add_fetch_history(parser)
    _cli.add_compat(parser)
    _cli.add_msf_version(parser)
    _cli.add_logging(parser)
    _cli.add_help(parser)
    args = parser.parse_args()
    if args.duration < 0:
        parser.error('-t/--duration: seconds, or 0 for no limit')
    if args.duration == 0:
        args.duration = math.inf
    _cli.check_delivery_timeout(parser, args)
    if sum(bool(s) for s in (args.mp4, args.h264, args.ts, args.input)) > 1:
        parser.error('--mp4, --h264, --ts and --input are mutually exclusive')
    if is_udp_url(args.ts):
        try:
            parse_udp_url(args.ts, listen=True)
        except ValueError as e:
            parser.error(f'--ts: {e}')
    if args.msfts:
        _check_msfts(parser, args)
    elif args.msfts_packets != msfts.DEFAULT_PACKETS:
        parser.error('--msfts-packets applies to --msfts only')
    elif args.msfts_track is not None:
        parser.error('--msfts-track applies to --msfts only')
    elif args.msfts_subgroup_ms:
        parser.error('--msfts-subgroup-ms applies to --msfts only')
    _check_fec(parser, args)
    if args.input:
        if args.packaging == PACKAGING_LOC:
            parser.error('--input publishes cmaf or locmaf packaging')
        for flag, on in (('--loop', args.loop), ('--tone', args.tone),
                         ('--datagram', args.datagram),
                         ('--loc-codecstring', args.loc_codecstring)):
            if on:
                parser.error(f'{flag} does not apply to --input')
    elif args.rendition:
        parser.error('--rendition applies to --input only')
    args.packaging = args.packaging or (
        PACKAGING_CMAF if args.input else PACKAGING_LOC)
    args.rendition = args.rendition or 'best'
    if args.packaging != PACKAGING_LOC and not (args.mp4 or args.input):
        parser.error(f'--packaging {args.packaging} requires --mp4 or --input')
    if args.loc_timescale is not None and args.loc_timescale <= 0:
        parser.error('--loc-timescale must be positive')
    for flag, on in (('--loc-codecstring', args.loc_codecstring),
                     ('--annexb', args.annexb),
                     ('--loc-timescale', args.loc_timescale)):
        if on and args.packaging != PACKAGING_LOC:
            parser.error(f'{flag} applies to LOC packaging only')
    if args.datagram and args.packaging == PACKAGING_LOCMAF:
        parser.error('--datagram does not apply to locmaf: its objects '
                     'need subgroup streams')
    if args.video_subgroups == 'object':
        if args.packaging == PACKAGING_LOCMAF:
            parser.error('--video-subgroups object does not apply to '
                         'locmaf: its objects need per-group streams')
        if args.input:
            parser.error('--video-subgroups does not apply to --input')
    n = args.audio_frames_per_group
    if n is not None and not 1 <= n <= 100:
        parser.error('--audio-frames-per-group must be 1-100')
    if args.audio_subgroups == 'object':
        if args.packaging == PACKAGING_LOCMAF:
            parser.error('--audio-subgroups object does not apply to '
                         'locmaf: its objects need per-group streams')
        if args.datagram:
            parser.error('--audio-subgroups object and --datagram are '
                         'exclusive')
    if args.input and (n is not None or args.audio_subgroups != 'group'):
        parser.error('--audio-frames-per-group and --audio-subgroups do '
                     'not apply to --input')
    if args.loop and args.ts and not _ts_file(args.ts):
        parser.error('--loop with --ts needs a regular file')
    if args.ts_cadence is not None:
        if not args.ts:
            parser.error('--ts-cadence applies to --ts only')
        args.timestamp_mapping = True
    if (args.initial_group_id and args.timestamp_mapping
            and not getattr(args, 'msfts', False)):
        parser.error('--initial-group-id: --timestamp-mapping numbers '
                     'groups from the media timestamps')
    if args.start_at is not None:
        if not args.timestamp_mapping:
            parser.error('--start-at needs --timestamp-mapping')
        if not (args.mp4 or args.ts):
            parser.error('--start-at applies to --mp4 and --ts')
    for flag, bps in (*(('--catalog-bitrate', b)
                        for b in args.catalog_bitrate or ()),
                      ('--catalog-audio-bitrate', args.catalog_audio_bitrate)):
        if bps is not None and bps <= 0:
            parser.error(f'{flag} must be positive')
    if not (args.mp4 or args.ts):
        for flag, on in (('--video-alt', args.video_alt),
                         ('--video-label', args.video_label)):
            if on:
                parser.error(f'{flag} applies to --mp4 and --ts only')
        if len(args.catalog_bitrate or ()) > 1:
            parser.error('--catalog-bitrate: several values need --mp4 or '
                         '--ts')
    args.video_alt = args.video_alt or 'one'
    if args.packaging != PACKAGING_LOC:
        for flag, on in (('--no-catalog', args.no_catalog),
                         ('--init-data', args.init_data not in
                          (None, 'catalog'))):
            if on:
                parser.error(f'{flag} applies to LOC packaging only')
    if args.no_catalog and args.init_data == 'catalog':
        parser.error('--init-data catalog needs a catalog')
    _cli.check_analytics_request(parser, args)
    _cli.check_session_analytics_request(parser, args)
    if args.no_catalog and args.analytics:
        parser.error('--analytics needs a catalog')
    if 'goaway_follow' in _cli.given(args) and not args.reconnect:
        parser.error('--goaway-follow needs --reconnect')
    return args


def _check_msfts(parser, args) -> None:
    """--msfts takes --ts and no option of the LOC, CMAF or mp4 paths."""
    if not args.ts:
        parser.error('--msfts needs --ts')
    if args.msfts_packets < 1:
        parser.error('--msfts-packets must be above 0')
    if args.msfts_track is not None:
        if args.trackname:
            parser.error('--msfts-track names the track: -T does not apply')
        if args.msfts_track in ('', CATALOG_TRACK_NAME):
            parser.error(f'--msfts-track: {args.msfts_track!r} is not a '
                         f'track name')
    if args.msfts_subgroup_ms < 0:
        parser.error('--msfts-subgroup-ms: milliseconds, or 0 for none')
    for flag, on in (
            ('--packaging', args.packaging not in (None, PACKAGING_LOC)),
            ('--ts-cadence', args.ts_cadence is not None),
            ('--start-at', args.start_at is not None),
            ('--datagram', args.datagram), ('--no-catalog', args.no_catalog),
            ('--annexb', args.annexb), ('--init-data', args.init_data),
            ('--loc-codecstring', args.loc_codecstring),
            ('--loc-timescale', args.loc_timescale is not None),
            ('--loc01-compat', args.loc01_compat),
            ('--no-audio', args.no_audio), ('--tone', args.tone),
            ('--catalog-audio-bitrate',
             args.catalog_audio_bitrate is not None),
            ('--video-alt', args.video_alt), ('--video-label', args.video_label),
            ('--video-subgroups', args.video_subgroups != 'group'),
            ('--audio-subgroups', args.audio_subgroups != 'group'),
            ('--audio-frames-per-group',
             args.audio_frames_per_group is not None)):
        if on:
            parser.error(f'{flag} does not apply to --msfts')


# --fec-block default: objects per block.
_FEC_BLOCK = 16


def _check_fec(parser, args) -> None:
    """--fec-repair protects an mpeg2ts track only, within K + P <= 255."""
    if args.fec_repair < 0:
        parser.error('--fec-repair: repair objects per block, or 0 for none')
    if not args.fec_repair:
        if args.fec_block != _FEC_BLOCK:
            parser.error('--fec-block applies with --fec-repair only')
        return
    if not args.msfts:
        parser.error('--fec-repair protects MSFTS tracks only (--ts --msfts)')
    if args.fec_block < 1:
        parser.error('--fec-block must be at least 1')
    cfg = _fec_config(args, msfts.M2TS_PACKET, 'x')
    if cfg.source_symbols + cfg.repair_symbols > fec.RS_MAX_SYMBOLS:
        parser.error(f'--fec-block {args.fec_block} and --fec-repair '
                     f'{args.fec_repair} make {cfg.source_symbols} + '
                     f'{cfg.repair_symbols} symbols of '
                     f'{cfg.symbol_size} bytes; at most '
                     f'{fec.RS_MAX_SYMBOLS}')


def _fec_config(args, packet_size: int, name: str) -> fec.FecConfig:
    """K and P count symbols: each a full object's share, T the size that
    splits a full object into the fewest datagram-sized symbols."""
    largest = (args.msfts_packets * packet_size + fec.UNIT_OVERHEAD
               + len(fec.immutable_properties(0, True)))
    t, s = fec.symbol_size(largest)
    return fec.FecConfig(args.fec_block * s, t, [
        fec.RepairLayer(f'{name}/repair', args.fec_repair * s)])


def _group_id(text: str) -> int:
    try:
        n = int(text)
    except ValueError:
        n = -1
    if not 0 <= n < 1 << 62:
        raise argparse.ArgumentTypeError(f'{text!r}: not in 0..2^62-1')
    return n


def _cadence(text: str) -> TsCadence:
    try:
        return TsCadence.parse(text)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e))


# --init-data → (catalog initData type, LocTrackPublisher config_property).
_INIT_DATA = {
    None: (INIT_TYPE_INLINE, 'object'),
    'catalog': (INIT_TYPE_INLINE, None),
    'track': (INIT_TYPE_TRACK_PROPERTY, 'track'),
    'object': (INIT_TYPE_OBJECT_PROPERTY, 'object'),
}


def _init_data(args, ref: str, config: bytes, prop_id: int) -> InitData:
    """The catalog initDataList entry for a LOC track's decoder config."""
    kind = _INIT_DATA[getattr(args, 'init_data', None)][0]
    if kind == INIT_TYPE_INLINE:
        return InitData.from_bytes(ref, config)
    return InitData(id=ref, data=f'0x{prop_id:02X}', type=kind)


class _SourceError(SystemExit):
    """Exit EXIT_SOFTWARE for a source pub_media cannot use; main()
    prints the message."""

    def __init__(self, message: str):
        super().__init__(EXIT_SOFTWARE)
        self.message = message

    def __str__(self) -> str:
        return self.message


def _wt_url(relay, url: str) -> str:
    """The WebTransport URL a browser uses to reach this relay."""
    if url.startswith('https://'):
        return url
    return f"https://{relay.host}:{relay.port}{relay.path or '/moq-relay'}"


def _player_url(args, relay, url: str, draft=None) -> str:
    """The moq-playa URL that plays this run from one relay: its WT URL,
    the namespace, the draft it negotiated, and the playout target.
    LOC pins the render cushion to --target-latency."""
    q = [f"url={_wt_url(relay, url)}", f"ns={args.namespace}"]
    if draft is None:
        draft = args.draft[0] if isinstance(args.draft, list) else args.draft
    if draft is not None:
        q.append(f"v={draft}")
    q.append("catalogBootstrap=subscribe")
    if args.target_latency:
        knob = 'cushion' if args.packaging == PACKAGING_LOC else 'targetLatency'
        q.append(f"{knob}={args.target_latency}")
    return args.player_base + '?' + '&'.join(q)


def _annexb_family(args, video) -> Optional[str]:
    """'h264' or 'h265' when LOC video goes out as Annex B: --annexb, or
    --no-catalog, which leaves the parameter sets nowhere but the payload."""
    if (video is None or getattr(args, 'packaging', None) != PACKAGING_LOC
            or not (getattr(args, 'annexb', False)
                    or getattr(args, 'no_catalog', False))):
        return None
    codec = video.codec_string or ''
    if codec.startswith(('avc1', 'avc3')):
        return 'h264'
    if codec.startswith(('hvc1', 'hev1')):
        return 'h265'
    return None


def _annexb_codec(codec: str) -> str:
    """The in-band parameter set form of a codec string: avc3, hev1."""
    return {'avc1': 'avc3', 'hvc1': 'hev1'}.get(codec[:4], codec[:4]) + codec[4:]


def _video_name(index: int) -> str:
    """Track name of the index-th video track: video, video_1, ..."""
    return f'video_{index}' if index else 'video'


def _as_list(value) -> list:
    """None, one value, or a list of them, as a list."""
    if value is None:
        return []
    return list(value) if isinstance(value, (list, tuple)) else [value]


def _check_video_counts(args, n_video: int) -> None:
    """At most one --video-label and --catalog-bitrate per video track
    (one bitrate without video: audio's)."""
    labels = _as_list(getattr(args, 'video_label', None))
    if len(labels) > n_video:
        raise _usage_error(f'{len(labels)} --video-label values for '
                           f'{n_video} video track(s)')
    bps = _as_list(getattr(args, 'catalog_bitrate', None))
    if len(bps) > max(n_video, 1):
        raise _usage_error(f'{len(bps)} --catalog-bitrate values for '
                           f'{n_video} video track(s)')


def _build_catalog(args, video, audio, chunkers=None) -> Catalog:
    """`video`: None, one video view or a list, named video, video_1, ...
    in order; several share one altGroup, or (--video-alt each) take one
    each."""
    packaging = args.packaging
    chunkers = chunkers or {}
    tracks = []
    init = []
    videos = _as_list(video)
    live_ts = bool(getattr(args, 'ts', None))
    explicit = _as_list(getattr(args, 'catalog_bitrate', None))
    labels = _as_list(getattr(args, 'video_label', None))
    each = getattr(args, 'video_alt', None) == 'each'
    audio_bps = getattr(args, 'catalog_audio_bitrate', None)
    if audio is not None:
        # Opus over LOC needs no decoder description, so no initData.
        a_init = (chunkers['audio'].init_segment() if 'audio' in chunkers
                  else audio.config)
        tracks.append(CatalogTrack(
            name='audio', packaging=packaging, isLive=True, role='audio',
            renderGroup=1, codec=audio.codec_string,
            samplerate=audio.samplerate,
            channelConfig=str(audio.channels),
            bitrate=(audio_bps or (explicit[0] if explicit and not videos
                                   else None)
                     or audio.avg_bitrate or (None if live_ts else 128_000)),
            initRef='a0' if a_init else None))
        if 'audio' in chunkers:
            init.append(InitData.from_bytes('a0', a_init))
        elif a_init:
            init.append(_init_data(args, 'a0', a_init, LOC_PROP_AUDIO_CONFIG))
    elif not args.no_audio:
        tracks.append(CatalogTrack(
            name='audio', packaging='loc', isLive=True, role='audio',
            renderGroup=1, codec='pcm-s16', samplerate=_SAMPLERATE,
            channelConfig=str(_CHANNELS),
            bitrate=audio_bps or _SAMPLERATE * _CHANNELS * 16))
    for i, video in enumerate(videos):
        name, ref = _video_name(i), f'v{i}'
        cmaf = name in chunkers
        # Annex B: a decoder description would contradict the payload.
        annexb = _annexb_family(args, video) is not None
        v_config = None if annexb else video.config
        tracks.insert(i, CatalogTrack(
            name=name, packaging=packaging, isLive=True, role='video',
            label=labels[i] if i < len(labels) else None,
            renderGroup=1,
            altGroup=None if len(videos) < 2 else i + 1 if each else 1,
            codec=(_annexb_codec(video.codec_string) if annexb
                   else video.codec_string),
            width=video.width, height=video.height,
            framerate=video.fps,
            bitrate=((explicit[i] if i < len(explicit) else None)
                     or video.avg_bitrate
                     or (None if live_ts else 2_000_000)),
            initRef=ref if (cmaf or v_config) else None))
        if cmaf:
            init.append(InitData.from_bytes(
                ref, chunkers[name].init_segment()))
        elif v_config:
            init.append(_init_data(args, ref, video.config,
                                   LOC_PROP_VIDEO_CONFIG))
    if getattr(args, 'target_latency', None) is not None:
        for t in tracks:
            t.targetLatency = args.target_latency
    for t in tracks:
        if t.packaging == PACKAGING_LOCMAF:
            t.set_locmaf_version(_locmaf_version(args))
        elif t.packaging == PACKAGING_LOC and _object_mapped(args, t):
            t.set_param('streamMapping', STREAM_MAPPING_OBJECT)
    return Catalog(version=_msf_version(args),
                   generatedAt=int(time.time() * 1000), tracks=tracks,
                   initDataList=init or None)


def _msf_version(args) -> str:
    return getattr(args, 'msf_version', None) or MSF_VERSION


def _locmaf_version(args) -> str:
    return getattr(args, 'locmaf_version', None) or LOCMAF_VERSION


def _object_mapped(args, track) -> bool:
    """True for a LOC track sent one subgroup per object (msf-02
    §4.1.1 streamMapping=object)."""
    if track.role == 'audio':
        return (getattr(args, 'audio_subgroups', None) == 'object'
                and not getattr(args, 'datagram', False))
    return getattr(args, 'video_subgroups', None) == 'object'


def _analytics_namespace(args) -> str:
    return args.analytics_namespace.replace('{ns}', args.namespace)


def _analytics_track(args) -> CatalogTrack:
    """The publishTracks entry asking each subscriber to report under
    its own reporter ID; without --analytics-collector, on its own
    session."""
    return analytics.publish_track(
        _analytics_namespace(args), args.analytics_track,
        args.analytics_interval_ms, args.analytics_sets,
        args.analytics_collector)


def _build_ingest_catalog(args, ingest: Ingest) -> Catalog:
    """One cmaf (or locmaf) track per ingested stream; several video
    renditions form one alternate group (msf §5.2.12)."""
    packaging = getattr(args, 'packaging', None) or PACKAGING_CMAF
    renditions = sum(t.kind == 'video' for t in ingest.tracks)
    tracks = []
    init = []
    for i, t in enumerate(ingest.tracks):
        ref = f"i{i}"
        if t.kind == 'video':
            entry = CatalogTrack(
                name=t.name, packaging=packaging, isLive=True, role='video',
                renderGroup=1, altGroup=1 if renditions > 1 else None,
                codec=t.codec, width=t.width, height=t.height,
                framerate=t.fps, bitrate=t.bitrate or 2_000_000,
                initRef=ref)
        else:
            entry = CatalogTrack(
                name=t.name, packaging=packaging, isLive=True, role='audio',
                renderGroup=1, codec=t.codec, samplerate=t.samplerate,
                channelConfig=str(t.channels),
                bitrate=t.bitrate or 128_000, initRef=ref)
        entry.targetLatency = args.target_latency
        if packaging == PACKAGING_LOCMAF:
            entry.set_locmaf_version(_locmaf_version(args))
        tracks.append(entry)
        init.append(InitData.from_bytes(ref, t.init))
    return Catalog(version=_msf_version(args),
                   generatedAt=int(time.time() * 1000), tracks=tracks,
                   initDataList=init)


async def _open_ingest(args) -> Ingest:
    """Open --input and read until every track has its CMAF header. A
    cancelled open (Ctrl-C) stops the executor thread too."""
    stop = threading.Event()
    open_ = functools.partial(Ingest, args.input, rendition=args.rendition,
                              audio=not args.no_audio, stop=stop)
    try:
        ingest = await asyncio.get_running_loop().run_in_executor(None, open_)
    except asyncio.CancelledError:
        stop.set()
        raise
    except ImportError as e:
        raise _SourceError(f"  error: {e}")
    except Exception as e:
        raise _SourceError(f"  error: {args.input}: {type(e).__name__}: {e}")
    unknown = [t.name for t in ingest.tracks if t.codec is None]
    if unknown:
        ingest.close()
        raise _SourceError(f"  error: no codec string for {', '.join(unknown)}")
    for t in ingest.tracks:
        size = f" {t.width}x{t.height}" if t.kind == 'video' else ''
        print(f"  input {t.name}: {t.codec}{size}"
              + (f" {t.bitrate // 1000} kbps" if t.bitrate else ''))
    return ingest


async def _feed_ingest(ingest: Ingest, tracks: dict, args, stats: dict):
    """Send each CMAF chunk paced to its decode time; the first chunk
    anchors the clock, so a live input runs as far behind its edge as
    the demuxer starts."""
    start = first = wall0 = None
    try:
        async for c in ingest.chunks():
            if first is None:
                start, first = time.monotonic(), c.time_us
                wall0 = int(time.time() * 1_000_000)
            ts = c.time_us - first
            if ts > args.duration * 1_000_000:
                break
            await _pace(start, ts, not args.no_pace)
            payload = c.payload
            if c.key and getattr(args, 'timestamp_mapping', False):
                payload = _with_prft(payload, wall0 + ts)
            await _send(tracks[c.track], stats[c.track], payload, c.key,
                        timestamp=wall0 + ts, group_id=c.group_id)
    finally:
        ingest.close()
    for track in tracks.values():
        await track.finish()


class _LiveVideo:
    """Catalog-facing view of a live Annex-B source. H.265 parameter
    sets stay in band, so its codec string is hev1."""

    def __init__(self, asm: AnnexBAssembler):
        self.config = asm.config
        if isinstance(asm, HevcAnnexBAssembler):
            self.codec_string = hvcc_codec_string(self.config, 'hev1')
            info = hevc_sps_info(asm.sps)
            self.width, self.height = info['width'], info['height']
        else:
            self.codec_string = avcc_codec_string(self.config)
            self.width, self.height = sps_dimensions(asm.sps)
        self.fps = None
        self.avg_bitrate = None
        self.key_frame_interval: Optional[float] = None


def _stdin():
    """stdin apart from sys.stdin, whose close at exit aborts Python
    while another thread reads it."""
    return open(sys.stdin.fileno(), 'rb', closefd=False)


class _InputThread:
    """Runs a live input's blocking reads, in order, in a daemon thread:
    exit joins the default executor's threads, so a silent input would
    hold it up. The thread ends after the last read once this is freed."""

    def __init__(self):
        self._jobs = queue.SimpleQueue()
        threading.Thread(target=self._work, args=(self._jobs,),
                         name='pub_media-input', daemon=True).start()

    def __del__(self):
        self._jobs.put(None)

    @staticmethod
    def _work(jobs) -> None:
        while (job := jobs.get()) is not None:
            fut, fn, args = job
            if fut.set_running_or_notify_cancel():
                try:
                    fut.set_result(fn(*args))
                except BaseException as e:
                    fut.set_exception(e)
            del job, fut, fn, args

    def run(self, fn, *args) -> asyncio.Future:
        """fn(*args) in the thread, as loop.run_in_executor()."""
        fut: concurrent.futures.Future = concurrent.futures.Future()
        self._jobs.put((fut, fn, args))
        return asyncio.wrap_future(fut)


def _open_live_h264(args):
    """Read the stream until SPS+PPS arrive so the catalog can carry
    codec/config; returns (fh, assembler, frames-read-so-far, view)."""
    fh = _stdin() if args.h264 == '-' else open(args.h264, 'rb')
    asm = AnnexBAssembler()
    first = []
    while asm.config is None:
        chunk = fh.read1(65536)
        if not chunk:
            raise _SourceError('  error: h264 stream ended before SPS/PPS')
        first += asm.feed(chunk)
    return fh, asm, first, _LiveVideo(asm)


async def _feed_h264_live(track, fh, asm, first, args, stats):
    reader = _InputThread()
    deadline = time.monotonic() + args.duration
    frames = list(first)
    eof = False
    while True:
        for payload, key in frames:
            await _send(track, stats, payload, key)
        if eof or time.monotonic() >= deadline:
            break
        # read1: return on first available bytes; read(n) waits for 64 KB.
        chunk = await reader.run(fh.read1, 65536)
        if chunk:
            frames = asm.feed(chunk)
        else:
            frames, eof = asm.close(), True
    await track.finish()


class _LiveAudio:
    """Catalog-facing view of a live AAC (ADTS) or Opus audio stream."""

    def __init__(self, dmx: TsDemuxer):
        self.config = dmx.audio_asc
        self.samplerate = dmx.audio_samplerate
        self.channels = dmx.audio_channels
        self.avg_bitrate = None
        self.codec_string = ('opus' if dmx.audio_codec == 'opus'
                             else f"mp4a.40.{(self.config[0] >> 3) & 0x1F}")


def _ts_file(spec: str) -> bool:
    """--ts names a regular file: not stdin, a URL, a FIFO or a device."""
    return (spec != '-' and not is_srt_url(spec) and not is_udp_url(spec)
            and os.path.isfile(spec))


def _ts_input(spec: str, args=None):
    """--ts as a byte stream with read1(): stdin, udp://, srt://, or a
    path. With `args`, a regular file is paced by its PCR unless
    --no-pace, and repeats with --loop."""
    if args is not None and _ts_file(spec) and (args.loop or not args.no_pace):
        try:
            return PacedTsFile(spec, pace=not args.no_pace, loop=args.loop)
        except ValueError as e:
            if args.loop:
                raise _SourceError(f'  error: --ts {spec}: --loop: {e}')
            log.warning("--ts %s: %s; not paced", spec, e)
    if spec == '-':
        return _stdin()
    if is_srt_url(spec):
        try:
            return SrtInput(spec)
        except (SrtUnavailable, OSError) as e:
            raise _SourceError(f'  error: --ts {spec}: {e}')
    if is_udp_url(spec):
        try:
            return UdpInput(spec)
        except OSError as e:
            raise _SourceError(f'  error: --ts {spec}: {e}')
    return open(spec, 'rb')


def _open_live_ts(args, fh=None):
    """Read the stream until the PMT and the codec configs the catalog
    needs are in; returns (fh, demuxer, units-so-far, [video], audio)."""
    fh = fh or _ts_input(args.ts, args)
    dmx = TsDemuxer()
    first = []

    def ready():
        if not dmx.pmt_seen:
            return False
        if any(asm.config is None for asm in dmx.videos):
            return False
        want_audio = not args.no_audio and dmx.audio_pid is not None
        return not want_audio or dmx.audio_samplerate is not None

    while not ready():
        chunk = fh.read1(65536)
        if not chunk:
            raise _SourceError('  error: ts stream ended before PMT and codec configs')
        units = dmx.feed(chunk)
        if units and not first:
            dmx.to_us(units[0].pts)  # anchor at arrival, not at first send
        first += units
    videos = [_LiveVideo(asm) for asm in dmx.videos]
    audio = (_LiveAudio(dmx)
             if dmx.audio_pid is not None and not args.no_audio else None)
    if not videos and audio is None:
        raise _SourceError('  error: ts stream has no H.264/H.265 video or '
                           'AAC/Opus audio')
    return fh, dmx, first, videos, audio


async def _apply_config_change(dmx: TsDemuxer, tracks: dict, pub):
    """A new SPS/PPS or ADTS header: the track's group-start config and
    the catalog follow it, and the catalog is republished."""
    cat = pub.catalog_track.catalog
    init = {i.id: i for i in (cat.initDataList or [])
            if i.type == INIT_TYPE_INLINE} if cat is not None else {}
    for i, asm in enumerate(dmx.videos):
        name, ref = _video_name(i), f'v{i}'
        video = tracks.get(name)
        if video is None or asm.config == video.config:
            continue
        video.config = asm.config
        view = _LiveVideo(asm)
        codec = (_annexb_codec(view.codec_string) if video.annexb
                 else view.codec_string)
        if video.codec_string is not None:
            video.codec_string = codec
        for t in (cat.tracks if cat is not None else ()):
            if t.name == name:
                t.codec, t.width, t.height = codec, view.width, view.height
        if ref in init:
            init[ref].data = InitData.from_bytes(ref, view.config).data
        print(f"  {name} config changed: {view.width}x{view.height} "
              f"{codec}")
    audio = tracks.get('audio')
    entry = cat.find('audio') if cat is not None else None
    if audio is not None and (
            dmx.audio_asc != audio.config or (
                entry is not None
                and entry.channelConfig != str(dmx.audio_channels))):
        audio.config = dmx.audio_asc
        view = _LiveAudio(dmx)
        if audio.codec_string is not None:
            audio.codec_string = view.codec_string
        if entry is not None:
            entry.codec, entry.samplerate = view.codec_string, view.samplerate
            entry.channelConfig = str(view.channels)
        if 'a0' in init and view.config:
            init['a0'].data = InitData.from_bytes('a0', view.config).data
        print(f"  audio config changed: {view.codec_string} "
              f"{view.samplerate}Hz {view.channels}ch")
    await _republish(pub)


async def _republish(pub) -> None:
    cat = pub.catalog_track.catalog
    if cat is None:
        return
    cat.generatedAt = int(time.time() * 1000)
    if pub.catalog_track.state == TrackState.SUBSCRIBED:
        await pub.catalog_track.publish_catalog(cat)


async def _apply_rates(rates: TsRates, args, pub) -> None:
    """Measured frame rate and bitrates into catalog entries that lack
    them; the catalog is republished."""
    cat = pub.catalog_track.catalog
    if cat is None:
        return
    for t in cat.tracks:
        if t.role == 'video' and t.framerate is None:
            t.framerate = rates.framerates.get(t.name)
        if t.bitrate is None:
            t.bitrate = rates.bps.get(t.name)
    await _republish(pub)


async def _feed_ts_live(tracks: dict, fh, dmx: TsDemuxer, first, args,
                        stats: dict, pub, audio_per_group: int = 1,
                        clock=None):
    """Dispatch demuxed access units to their tracks with PTS-derived
    stamps; audio opens a group every `audio_per_group` frames. Catalog
    values the stream does not declare are measured from it.

    With `clock` (monotonic, wall µs), the start of a clock anchored on
    the epoch grid: units stamped before it are dropped and the rest
    paced to their stamps; mapped audio moves onto its frame grid from
    the start and opens its groups on its group grid."""
    reader = _InputThread()
    start, wall0 = clock or (time.monotonic(), None)
    deadline = start + args.duration
    a_grid = _mapped(tracks.get('audio')) if clock else None
    a_off = None
    a_group = None
    units = list(first)
    eof = False
    n_audio = 0
    rates = TsRates()
    while True:
        if dmx.config_changed:
            dmx.config_changed = False
            await _apply_config_change(dmx, tracks, pub)
        if [u for u in units if rates.add(u)]:
            await _apply_rates(rates, args, pub)
        for u in units:
            track = tracks.get(u.track)
            if track is None:
                continue
            key, end = u.key, False
            stamp = dmx.to_us(u.pts)
            if wall0 is not None:
                if stamp < wall0:
                    continue
                if u.kind == 'audio' and a_grid is not None:
                    if a_off is None:
                        a_off = _boundaries(wall0, a_grid.timescale,
                                            a_grid.object_multiplier
                                            )[1] - stamp
                    stamp = _exact(stamp + a_off)
                await _pace(start, round_us(stamp - wall0), not args.no_pace)
            if u.kind == 'audio':
                if a_grid is not None:
                    key = a_grid.group_of(stamp) != a_group
                    a_group = a_grid.group_of(stamp)
                else:
                    key = n_audio % audio_per_group == 0
                    n_audio += 1
                    end = n_audio % audio_per_group == 0
            await _send(track, stats[u.track], u.payload, key,
                        timestamp=stamp, end=end)
        if eof or time.monotonic() >= deadline:
            break
        chunk = await reader.run(fh.read1, 65536)
        if chunk:
            units = dmx.feed(chunk)
        else:
            units, eof = dmx.close(), True
    for track in tracks.values():
        await track.finish()


class _Publisher(FanoutPublisher):
    """FanoutPublisher giving each media track the --delivery-timeout and
    its first Group ID (`group_base`, see _send()); catalog groups start
    at the wall clock in ms, above any earlier run's."""

    delivery_timeout = 0
    group_base = 0

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        first = int(time.time() * 1000)
        for m in self.catalog_track.members:
            m.next_group = first

    def add_track(self, track):
        set_delivery_timeout(track, self.delivery_timeout)
        track.group_base = self.group_base
        return super().add_track(track)


# --msfts: refuse a stream with no PAT and PMT in this many packets.
_MSFTS_PSI_PACKETS = 100_000


def _now_us() -> int:
    return int(time.time() * 1_000_000)


def _open_msfts(args, fh=None, packager=None):
    """Read the stream until the PAT and the first program's PMT are in;
    returns (fh, packager, objects so far). The packets before the first
    random access point lead the first object."""
    fh = fh or _ts_input(args.ts, args)
    packager = packager or _msfts_packager(args)
    first = []
    while not packager.ready:
        if packager.packets_in > _MSFTS_PSI_PACKETS:
            raise _SourceError(f'  error: no PAT and PMT in '
                               f'{_MSFTS_PSI_PACKETS} packets of --ts')
        chunk = fh.read1(65536)
        if not chunk:
            raise _SourceError('  error: ts stream ended before PAT and PMT')
        first += packager.feed(chunk, _now_us())
    return fh, packager, first


def _msfts_packager(args) -> msfts.TsPackager:
    return msfts.TsPackager(args.msfts_packets,
                            slice_ms=args.msfts_subgroup_ms, lead=True)


def _msfts_name(args, packager) -> str:
    """--msfts-track NAME for the first track, else the name the
    stream's PSI gives: program-<PAT program number>, or mux for a
    multiplex; -T NAME or a later track's --msfts-track NAME prefixes it,
    NAME-program-N or NAME-mux."""
    given = getattr(args, 'msfts_track', None)
    if given is not None and packager.generation == 1:
        return given
    prefix = args.trackname or given
    if packager.mode == msfts.MODE_UNMODIFIED_MULTIPLEX:
        name = 'mux'
    else:
        programs = packager.programs
        name = f'program-{programs[0][0] if programs else 1}'
    return f'{prefix}-{name}' if prefix else name


# Without --delivery-timeout, a track's objects wait this long for its
# first forwarding subscriber, so a receiver that follows the catalog to
# it misses none.
_SWITCH_HOLD_S = 2.0


class _MsftsRun:
    """--msfts: the mpeg2ts track of the stream's current PSI and its
    media timeline track; with --timestamp-mapping, frindell timing on
    the media track. A PSI change to a field the track declares ends
    both and opens the next pair (msfts-02 §6), listed alone in a new
    independent catalog, its groups numbered on from the last."""

    def __init__(self, args, packager, session):
        self.args = args
        self.packager = packager
        self.session = session
        self.pub: Any = None
        self.stats: dict = {}
        self.take_name()
        self.track: Any = None
        self.timeline_track: Any = None
        self.timeline: Optional[MediaTimeline] = None
        self._timeline_stats = _TrackStats()
        # Objects held until the track forwards to a peer; None once it has.
        self._backlog: Optional[list] = []
        self.hold_s = (args.delivery_timeout / 1000 if args.delivery_timeout
                       else _SWITCH_HOLD_S)

    def take_name(self) -> None:
        """The track name and generation of the PSI read so far."""
        self.generation = self.packager.generation
        self.name = _msfts_name(self.args, self.packager)
        self.packager.name = self.name

    @property
    def named(self) -> bool:
        """The track's name is known: given, or read from the PSI."""
        return self.packager.ready or self.args.msfts_track is not None

    @property
    def fec(self) -> Optional[fec.FecConfig]:
        """--fec-repair: this generation's FEC instance."""
        if not getattr(self.args, 'fec_repair', 0):
            return None
        return _fec_config(self.args, self.packager.packet_size, self.name)

    def tracks(self) -> list:
        """This generation's published tracks."""
        return [t for t in (self.track, self.timeline_track,
                            *getattr(self.track, 'repair_tracks', ()))
                if t is not None]

    def catalog(self) -> Catalog:
        """This generation's catalog: its track, its timeline, the PAT
        and PMT."""
        explicit = _as_list(getattr(self.args, 'catalog_bitrate', None))
        entry = self.packager.catalog_track(
            self.name, bitrate=explicit[0] if explicit else None,
            target_latency_ms=self.args.target_latency)
        tracks = [entry, timeline_track(timeline_name(self.name),
                                        [self.name])]
        cfg = self.fec
        if cfg is not None:
            entry.extra['fec'] = [cfg.instance()]
            tracks += [CatalogTrack.from_dict(e)
                       for e in cfg.repair_entries(self.name)]
        return Catalog(version=_msf_version(self.args),
                       generatedAt=int(time.time() * 1000), tracks=tracks,
                       initDataList=[InitData.from_bytes(
                           entry.initRef, self.packager.init_data)])

    def add_tracks(self, pub, first_group: int = 0) -> list:
        """Build this generation's tracks into `pub`; `first_group` is the
        group its objects start at."""
        self.pub = pub
        history = self.args.fetch_history
        cfg = self.fec
        if cfg is None:
            self.track = pub.add_track(msfts.MsftsTrackPublisher(
                self.session, self.args.namespace, self.name,
                fetch_history_bytes=history))
        else:
            self.track = pub.add_track(FecMsftsTrackPublisher(
                self.session, self.args.namespace, self.name, fec=cfg,
                fetch_history_bytes=history))
            for t in self.track.repair_tracks:
                pub.add_track(t)
            print(f"  {self.name}: FEC (experimental) reed-solomon, "
                  f"{cfg.source_symbols} + {cfg.repair_symbols} symbols of "
                  f"{cfg.symbol_size} bytes per block on "
                  f"{cfg.layers[0].name}")
        if self.args.timestamp_mapping:
            self.track.frindell = msfts.PcrTimestamps(
                first_group + getattr(self.args, 'initial_group_id', 0),
                _now_us())
        self.stats[self.name] = _TrackStats()
        self.timeline = MediaTimeline()
        self.timeline_track = pub.add_track(MediaTimelinePublisher(
            self.session, self.args.namespace, timeline_name(self.name),
            fetch_history_bytes=history))
        return self.tracks()

    async def send(self, o) -> None:
        if o.track != self.generation:
            await self._next(o.track, o.group)
        held = self._backlog
        if held is not None:
            if held or o.key:
                held.append(o)
            else:
                self.stats[self.name].dropped += 1
            await self.drain()
            return
        await self._send(o)

    async def drain(self, final: bool = False) -> None:
        """Send the held objects in order once the track forwards to a
        peer. Until then the groups whose head is older than `hold_s` go,
        so what is held starts at a group head no older than that;
        `final` drops it all."""
        held = self._backlog
        if held is None:
            return
        if self.track.producing:
            self._backlog = None
            for o in held:
                await self._send(o)
            return
        n = len(held)
        if not final:
            oldest = _now_us() - int(self.hold_s * 1_000_000)
            n = next((i for i, o in enumerate(held)
                      if o.key and o.at_us >= oldest), len(held))
        if n:
            del held[:n]
            self.stats[self.name].dropped += n

    @property
    def holding(self) -> bool:
        return self._backlog is not None

    async def _send(self, o) -> None:
        self.track.pcr_steps = self.packager.pcr_steps
        frindell = getattr(self.track, 'frindell', None)
        at = o.at_us if frindell is None else frindell.wall_us(o.pcr, o.at_us)
        sent = await _send(self.track, self.stats[self.name], o.payload,
                           o.key, timestamp=at,
                           group_id=o.group if o.key else None,
                           arrival_us=o.at_us, subgroup_start=o.slice)
        if (sent and o.key and self.timeline is not None
                and o.pts is not None):
            await _send(self.timeline_track, self._timeline_stats,
                        self.timeline.add(
                            o.pts // 90,
                            o.group + getattr(self.track, 'group_base', 0), 0,
                            o.at_us // 1000),
                        True, group_id=o.group, end=True)

    async def _next(self, generation: int, first_group: int) -> None:
        """End this generation's tracks and publish the next's."""
        old = self.name
        for t in self.tracks():
            await t.finish()
            self.pub.remove_track(t.trackname)
        self.stats.pop(old, None)
        self.generation = generation
        self.name = _msfts_name(self.args, self.packager)
        self.packager.name = self.name
        self.timeline_track = self.timeline = None
        for t in self.add_tracks(self.pub, first_group):
            await self.pub.publish_track(t)
        cat = self.pub.catalog_track.catalog
        fresh = self.catalog()
        if cat is not None:
            cat.tracks, cat.initDataList = fresh.tracks, fresh.initDataList
        await _republish(self.pub)
        self._backlog = []
        print(f"  {old}: the PSI changed a track field; ended it, "
              f"publishing {self.name}")

    async def apply_change(self) -> None:
        """New PSI within the track, or a measured mux rate, into the
        catalog, republished. Track fields stay as declared (MSF §5.3);
        the initialization data follows the PSI (§6.12)."""
        packager = self.packager
        cat = self.pub.catalog_track.catalog
        entry = cat.find(self.name) if cat is not None else None
        if entry is None:
            return
        if packager.psi_changed:
            packager.psi_changed = False
            for item in cat.initDataList or ():
                if item.id == entry.initRef:
                    item.data = InitData.from_bytes(item.id,
                                                    packager.init_data).data
            print(f"  {self.name}: PSI changed, catalog initData updated")
        if packager.bitrate_changed:
            packager.bitrate_changed = False
            if entry.bitrate is None:
                entry.bitrate = packager.bitrate
        await _republish(self.pub)

    async def finish(self) -> None:
        for t in self.tracks():
            await t.finish()


# A new track's backlog checks for its subscriber this often.
_HOLD_POLL_S = 0.02


async def _feed_msfts(run: _MsftsRun, fh, first, args):
    """Send each object as the packager completes it; a partial one goes
    once it has waited the packager's flush time."""
    packager = run.packager
    deadline = time.monotonic() + args.duration
    if isinstance(fh, UdpInput):
        read = fh.read
    else:
        reader = _InputThread()
        pending = None

        async def read(timeout):
            nonlocal pending
            if pending is None:
                pending = reader.run(fh.read1, 65536)
            done, _ = await asyncio.wait({pending}, timeout=timeout)
            if not done:
                return None
            fut, pending = pending, None
            return fut.result()
    objs = list(first)
    eof = False
    while True:
        if packager.psi_changed or packager.bitrate_changed:
            await run.apply_change()
        for o in objs:
            await run.send(o)
        await run.drain()
        left = deadline - time.monotonic()
        if eof or left <= 0:
            break
        due = packager.flush_due()
        timeout = left if math.isfinite(left) else None
        if due is not None:
            wait = max(0.0, (due - _now_us()) / 1e6)
            timeout = wait if timeout is None else min(timeout, wait)
        if run.holding:
            timeout = (_HOLD_POLL_S if timeout is None
                       else min(timeout, _HOLD_POLL_S))
        chunk = await read(timeout)
        now = _now_us()
        if chunk is None:
            due = packager.flush_due()
            objs = packager.flush(now) if due is not None and now >= due else []
        elif chunk:
            objs = packager.feed(chunk, now)
        else:
            objs, eof = packager.close(), True
    if isinstance(fh, UdpInput):
        fh.close()
    # At the end of the input, what is held still waits its hold for a
    # subscriber.
    until = time.monotonic() + (run.hold_s if eof else 0.0)
    while run.holding and time.monotonic() < until:
        await asyncio.sleep(_HOLD_POLL_S)
        await run.drain()
    await run.drain(final=True)
    await run.finish()


def _cmaf_wrap(chunker: CmafChunker, video: bool):
    """_feed_mp4_track wrap: a CMAF chunk whose tfdt and duration are the
    sample's paced span in track ticks, so looping keeps tfdt on the
    pacing clock."""
    def ticks(us: int) -> int:
        return (us * chunker.timescale + 500_000) // 1_000_000

    def wrap(s, ts_us: int, end_us: Optional[int]) -> bytes:
        dt = ticks(ts_us)
        dur = s.duration if end_us is None else ticks(end_us) - dt
        return chunker.chunk(s.payload, dur, s.key_frame if video else True,
                             decode_time=dt)
    return wrap


def _with_prft(chunk: bytes, capture_us: int) -> bytes:
    """A CMAF chunk led by a prft for its first sample."""
    tfdt = chunk_decode_time(chunk)
    return chunk if tfdt is None else prft_box(capture_us, tfdt) + chunk


def _usage_error(message: str) -> SystemExit:
    print(f"pub_media: error: {message}", file=sys.stderr)
    return SystemExit(2)


def _exact(us):
    """A Fraction of whole µs as an int."""
    return int(us) if isinstance(us, Fraction) and us.denominator == 1 else us


def _boundaries(at_us, timescale: int, ticks: int):
    """(last at or before, first at or after) `at_us` of the grid every
    `ticks` at `timescale` since the Unix epoch, in µs (Fraction when not
    whole)."""
    n = Fraction(at_us) * timescale / (ticks * 1_000_000)
    return tuple(_exact(Fraction(k * ticks * 1_000_000, timescale))
                 for k in (math.floor(n), math.ceil(n)))


def _grid(*timings):
    """(timescale, group ticks) of the first mapped MediaTimestamps, the
    grid the run starts on; None when none is."""
    for m in timings:
        if m is not None and m.mapped and m.group_multiplier:
            return m.timescale, m.group_multiplier
    return None


def _check_start_at(start_at: int, grid, video: bool) -> None:
    """--start-at must lie on `grid` and ahead."""
    if grid is None:
        raise _usage_error('--start-at needs a track on a fixed cadence '
                           '(with --ts: --ts-cadence)')
    lo, hi = _boundaries(start_at, *grid)
    if lo != hi:
        def fmt(us):
            return str(us) if isinstance(us, int) else f"{float(us):.3f}"
        raise _usage_error(
            f"--start-at {start_at} is not on a "
            f"{'video' if video else 'audio'} group boundary; the nearest "
            f"are {fmt(lo)} and {fmt(hi)}")
    _check_ahead(start_at)


def _check_ahead(start_at: int) -> None:
    late = int(time.time() * 1_000_000) - start_at
    if late > 0:
        raise _usage_error(f"--start-at {start_at} is {late / 1e6:.3f} s "
                           "in the past")


def _media_clock(grid=None, start_at: Optional[int] = None):
    """(monotonic, wall-clock µs) every paced feeder starts from: now, or
    with `grid` (timescale, group ticks) `start_at` else the next group
    boundary since the Unix epoch (a Fraction when not a whole µs)."""
    now = int(time.time() * 1_000_000)
    if grid is None:
        wall0 = now
    elif start_at is not None:
        _check_ahead(start_at)
        wall0 = start_at
    else:
        wall0 = _boundaries(now, *grid)[1]
    return time.monotonic() + float(wall0 - now) / 1e6, wall0


def _audio_delay(wall0, t0: Union[int, Fraction],
                 m: MediaTimestamps) -> Fraction:
    """s to add to audio times that start at `t0` s after `wall0`, so the
    first lands on the first frame boundary of `m`'s epoch grid at or
    after wall0 plus t0's whole frames."""
    frame = Fraction(m.object_multiplier, m.timescale)
    to = _boundaries(wall0 + t0 // frame * frame * 1_000_000, m.timescale,
                     m.object_multiplier)[1]
    return Fraction(to - Fraction(wall0), 1_000_000) - t0


def _mapped(track) -> Optional[MediaTimestamps]:
    """The track's MediaTimestamps when mapped with groups, else None."""
    m = getattr(track, 'frindell', None)
    return m if m is not None and m.mapped and m.group_multiplier else None


class _SampleHead(NamedTuple):
    key_frame: bool
    duration: int


class _Cadence(NamedTuple):
    """A track mapped on a fixed cadence: ticks per sample in `timescale`,
    and samples per group."""
    timescale: int
    frame: int
    per_group: int


def _sample_cadence(samples, timescale: int, samplerate: Optional[int] = None):
    """(cadence, samples) of one pass [(sample, start s)]: on the track's
    timescale when every sample lasts the same and sync samples are evenly
    spaced. Audio (`samplerate` given) whose starts all lie within half a
    frame of a regular grid, each step within one container tick plus one
    sample of the frame, is retimed onto it, in samplerate ticks.
    Else (None, samples)."""
    if not samples:
        return None, samples
    keys = [i for i, (s, _) in enumerate(samples) if s.key_frame]
    gaps = {b - a for a, b in zip(keys, keys[1:])}
    if keys[:1] != [0] or len(gaps) > 1:
        return None, samples
    per_group = gaps.pop() if gaps else len(samples)
    starts = [t * timescale for _, t in samples]
    steps = {b - a for a, b in zip(starts, starts[1:])}
    if len(steps) <= 1:
        frame = steps.pop() if steps else Fraction(samples[0][0].duration)
        if frame > 0 and frame.denominator == 1:
            return _Cadence(timescale, int(frame), per_group), samples
    if samplerate and len(samples) > 1:
        sr = [t * samplerate for _, t in samples]
        spf = round((sr[-1] - sr[0]) / (len(sr) - 1))
        slack = Fraction(samplerate, timescale) + 1
        if spf > 0 and all(
                abs(b - a - spf) <= slack for a, b in zip(sr, sr[1:])) and all(
                2 * abs(x - sr[0] - n * spf) < spf for n, x in enumerate(sr)):
            t0 = samples[0][1]
            return _Cadence(samplerate, spf, per_group), [
                (s, t0 + Fraction(n * spf, samplerate))
                for n, (s, _) in enumerate(samples)]
    return None, samples


class _Mp4Pass:
    """One pass of an mp4 track as sent: `times`, each sample's start in s
    from the pass start, its `cadence` (None: no fixed one) and the clip's
    loop `period` (s). With `cut`, samples starting at or after the
    period are left out."""

    def __init__(self, source, period: Fraction, cut: bool = False,
                 samplerate: Optional[int] = None):
        self._source = source
        # Sample metadata only: payloads are read again on each pass.
        heads = [(_SampleHead(s.key_frame, s.duration), t)
                 for s, t in source.presented() if not cut or t < period]
        self.cadence, heads = _sample_cadence(heads, source.timescale,
                                              samplerate)
        self.times = [t for _, t in heads]
        self.period = period
        self.timescale = (self.cadence.timescale if self.cadence
                          else source.timescale)

    def samples(self):
        """(sample, start) of one pass."""
        return zip((s for s, _ in self._source.presented()), self.times)

    def trim(self, period: Fraction) -> None:
        """Loop on `period`; samples starting at or after it are left out."""
        self.times = [t for t in self.times if t < period]
        self.period = period


def _mp4_passes(reader, audio, loop: bool, align: bool = False):
    """(video, audio) _Mp4Pass of an mp4, None where absent; see
    _mp4_ladder."""
    videos, audio_pass = _mp4_ladder(
        [reader.video] if reader.video else [], audio, loop, align)
    return (videos[0] if videos else None), audio_pass


def _mp4_ladder(videos: list, audio, loop: bool, align: bool = False):
    """([video _Mp4Pass], audio _Mp4Pass or None) of mp4 tracks, looping
    on one period: the shortest video track's presented duration, with a
    WARNING when that trims a longer one, else audio's. With `loop` and
    `align`, see _align_period."""
    lead = videos or ([audio] if audio is not None else [])
    if not lead:
        return [], None
    period = min(t.presented_duration for t in lead)
    if loop and any(t.presented_duration != period for t in videos):
        log.warning("PUB: video clips of %s s all loop on the shortest, "
                    "%.3f s (--loop)", ', '.join(f'{float(t.presented_duration):.3f}'
                                        for t in videos), period)
    passes = [_Mp4Pass(t, period, loop) for t in videos]
    a_pass = (_Mp4Pass(audio, period, loop, audio.samplerate)
              if audio is not None else None)
    if loop and align:
        _align_period(passes, a_pass)
    return passes, a_pass


def _lcm(a: Fraction, b: Fraction) -> Fraction:
    return Fraction(math.lcm(a.numerator * b.denominator,
                             b.numerator * a.denominator),
                    a.denominator * b.denominator)


def _align_period(videos: List[_Mp4Pass],
                  audio: Optional[_Mp4Pass]) -> None:
    """Trim the loop period to a whole number of the least common multiple
    of the video group and audio frame durations, so that every pass
    starts on both epoch grids; kept when the clip is shorter."""
    units = []
    for video in videos:
        if video.cadence:
            c = video.cadence
            units.append(Fraction(c.frame * c.per_group, c.timescale))
    if audio is not None and audio.cadence:
        units.append(Fraction(audio.cadence.frame, audio.cadence.timescale))
    lead = videos[0] if videos else audio
    if not units or lead is None:
        return
    unit = functools.reduce(_lcm, units)
    period = lead.period
    whole = period // unit * unit
    if not whole:
        log.warning("PUB: loop seams carry OBJECT_TIMESTAMP: the clip (%.3f s) "
                    "is shorter than %.3f s, the least common multiple of the "
                    "video group and audio frame durations",
                    period, unit)
        return
    timed = next((p for p in (*videos, audio)
                  if p is not None and p.cadence), None)
    c = timed.cadence if timed is not None else None
    if c is not None and period - whole > Fraction(c.frame, c.timescale):
        log.warning("PUB: loop period trimmed from %.3f to %.3f s, a multiple "
                    "of %.3f s, so every pass starts on the group and frame "
                    "grids", period, whole, unit)
    for p in (*videos, audio):
        if p is not None:
            p.trim(whole)


def _check_cadences(passes: Dict[str, _Mp4Pass]) -> None:
    """--timestamp-mapping: every video track on one frame duration and
    GOP length in seconds, so their group and object IDs agree."""
    def shape(p):
        c = p.cadence
        return c and (Fraction(c.frame, c.timescale), c.per_group)
    shapes = {name: shape(p) for name, p in passes.items()}
    if len(set(shapes.values())) < 2:
        return

    def fmt(s):
        if s is None:
            return 'no fixed cadence'
        return f'{float(s[0]) * 1000:.3f} ms frames, {s[1]} per GOP'
    raise _usage_error(
        '--timestamp-mapping needs one frame duration and GOP length on '
        'every video track: ' + '; '.join(
            f'{name} {fmt(s)}' for name, s in shapes.items()))


def _sample_us(source) -> int:
    """Duration of an mp4 track's first sample in µs."""
    return source._stts[0][1] * 1_000_000 // source.timescale


def _audio_per_group(args, frame_us: float) -> int:
    """Audio frames per group: --audio-frames-per-group, else about 1 s of
    frames for locmaf, 1 for datagrams, 10 otherwise."""
    if args.audio_frames_per_group:
        return args.audio_frames_per_group
    if args.packaging == PACKAGING_LOCMAF:
        return math.ceil(_LOCMAF_AUDIO_GROUP_US / frame_us)
    if args.datagram:
        return 1
    return _AUDIO_FRAMES_PER_GROUP


def _frindell_for(mp4: _Mp4Pass, per_group=None):
    """MediaTimestamps for an mp4 track: mapped on its cadence at the Unix
    epoch, else explicit. `per_group` overrides the samples per group the
    sync samples give."""
    cadence = mp4.cadence
    if cadence is None:
        return MediaTimestamps(0)
    per_group = per_group or cadence.per_group
    return MediaTimestamps(0, cadence.timescale, cadence.frame * per_group,
                           cadence.frame)


def _ts_timestamps(args, dmx: TsDemuxer, first, kind: str,
                   per_group: int = 1, index: int = 0) -> MediaTimestamps:
    """MediaTimestamps for a --ts track (video: the index-th): mapped from
    --ts-cadence at the Unix epoch (audio on its frame size), else
    explicit."""
    cadence = args.ts_cadence
    if cadence is None or not any(u.kind == kind and u.index == index
                                  for u in first):
        return MediaTimestamps(0)
    if kind == 'audio':
        return cadence.audio_timestamps(
            dmx.audio_samplerate, dmx.audio_frame_samples, per_group)
    return cadence.video_timestamps()


def _anchor_ts(dmx: TsDemuxer, first, video: bool, wall0) -> None:
    """Hold the --ts clock with the first video key frame, else the first
    audio frame, at `wall0`."""
    units = [u for u in first if u.track == ('video' if video else 'audio')]
    if units:
        u = next((u for u in units if u.key), units[0])
        dmx.clock.anchor(u.pts, wall0)


async def _pace(start: float, ts_us: int, pace: bool):
    if pace:
        delay = start + ts_us / 1e6 - time.monotonic()
        if delay > 0.001:
            await asyncio.sleep(delay)


async def _send(track, stats, payload: bytes, key: bool,
                timestamp: Optional[Union[int, Fraction]] = None,
                group_id: Optional[int] = None, end: bool = False,
                arrival_us: Optional[int] = None,
                subgroup_start: bool = False):
    """Send one frame, or drop it while no subscriber has started
    generation: a paced feeder stays on the clock instead of queueing a
    backlog for a late joiner. `end` makes it its group's last frame.
    True when it was sent. `arrival_us`, when the timestamp is not the
    frame's arrival, is what its send lag counts from. `subgroup_start`
    opens a new subgroup within the group.

    LOC timestamps without a TIMESCALE property are µs since the Unix
    epoch — players schedule against the wall clock. Paced sources pass
    their scheduled capture time; a live source without its own clock is
    stamped at send time.

    A key frame's `group_id`, else the track's next group, counts from
    the track's `group_base` (--initial-group-id)."""
    if track.demand[0] == 0:
        stats.dropped += 1
        return False
    entry_us = int(time.time() * 1_000_000)
    if timestamp is None:
        timestamp = entry_us
    stamp = (timestamp * track.timescale // 1_000_000 if track.timescale
             else round_us(timestamp))
    kw = {'end_of_group': True} if end else {}
    if subgroup_start:
        kw['subgroup_start'] = True
    frindell = getattr(track, 'frindell', None)
    if frindell is not None:
        kw['capture_us'] = timestamp
        if key and group_id is None:
            group_id = frindell.group_for(timestamp)
    base = getattr(track, 'group_base', 0)
    if key and base:
        group_id = base if group_id is None else base + group_id
    await track.send_frame(payload, key_frame=key, timestamp=stamp,
                           group_id=group_id, **kw)
    # lag: how late the frame already was when we got it (source, pipe,
    # demux). tx: what handing it to the track cost us.
    stats.count(payload, round_us(entry_us - (
        timestamp if arrival_us is None else arrival_us)),
        int(time.time() * 1_000_000) - entry_us)
    if key:
        stats.groups += 1
    return True


class _TrackStats:
    """Publish-side counters: objects and bytes for the interval rate and
    bitrate, dropped for frames skipped before a subscriber arrived, and
    how far behind each frame's capture stamp it left this process.

    Send lag measures OUR delay — pacing error, demux and queueing — not
    absolute capture-to-send: a live source's stamps are anchored to
    their own arrival, so a constant upstream delay is inside the anchor
    and reads as zero. Capture-to-parse latency belongs to the receiver
    (sub_media's ts_skew_ms, the player's overlay)."""
    __slots__ = ('objects', 'bytes', 'dropped', 'groups',
                 '_lag_sum', '_lag_n', '_lag_max', '_tx_sum')

    def __init__(self):
        self.objects = 0
        self.bytes = 0
        self.dropped = 0
        self.groups = 0
        self._lag_sum = 0
        self._lag_n = 0
        self._lag_max = 0
        self._tx_sum = 0

    def count(self, payload: bytes, lag_us: int = 0, tx_us: int = 0):
        self.objects += 1
        self.bytes += len(payload)
        # Signed: negative means the stamp is AHEAD of the wall clock,
        # which a receiver reads as negative end-to-end latency.
        self._lag_sum += lag_us
        self._lag_n += 1
        if abs(lag_us) > abs(self._lag_max):
            self._lag_max = lag_us
        self._tx_sum += max(0, tx_us)

    def take_lag(self):
        """(mean lag, max lag, mean tx) in ms since the last call, or
        None when nothing was sent; resets the interval."""
        if not self._lag_n:
            return None
        out = (self._lag_sum / self._lag_n / 1000, self._lag_max / 1000,
               self._tx_sum / self._lag_n / 1000)
        self._lag_sum = self._lag_n = self._lag_max = self._tx_sum = 0
        return out


def _delivery_counts(d) -> list:
    """What a delivery sent: [objects, bytes, groups, objects dropped
    (shed or past the delivery timeout), streams reset, delivery modes
    (analytics.DELIVERY_MODES bits), {publisher priorities}, {priority:
    objects}, {priority: objects dropped}, largest Location or None]; the
    modes and priorities only once it sent an object. A delivery sends
    each object at its own publisher priority."""
    lane, sent, prio = d.lane, d.objects_sent, d.priority
    dropped = 0 if lane is None else lane.shed + lane.expired
    return [sent, d.bytes_sent, d.groups_sent, dropped, d.streams_reset,
            (1 if d.mapping is StreamMapping.DATAGRAM else 2) if sent else 0,
            {prio} if sent else set(), {prio: sent} if sent else {},
            {prio: dropped} if dropped else {}, d.largest]


def _no_counts() -> list:
    return [0, 0, 0, 0, 0, 0, set(), {}, {}, None]


def _add_counts(acc: list, counts: list) -> None:
    for i in range(5):
        acc[i] += counts[i]
    acc[5] |= counts[5]
    acc[6] |= counts[6]
    for i in (7, 8):
        for prio, count in counts[i].items():
            acc[i][prio] = acc[i].get(prio, 0) + count
    largest = counts[9]
    if largest is not None and (acc[9] is None or largest > acc[9]):
        acc[9] = largest


def _sent_members(c: list) -> Dict[str, Any]:
    """The outbound-track members of _delivery_counts() counts `c`."""
    largest = c[9]
    return dict(
        deliveryMode=analytics.DELIVERY_MODES.get(c[5]),
        # Left out once objects went at more than one.
        priority=next(iter(c[6])) if len(c[6]) == 1 else None,
        objectsSent=c[0], objectsSentByPriority=_by_priority(c[7]),
        bytesSent=c[1], groupsSent=c[2], objectsDropped=c[3],
        objectsDroppedByPriority=_by_priority(c[8]), streamsReset=c[4],
        largestLocation=None if largest is None else {
            'group': largest[0], 'object': largest[1]})


def _by_priority(counts: Dict[int, int]) -> Optional[list]:
    """A `*ByPriority` counter map: [priority, count] pairs, ascending,
    non-zero; None when empty."""
    pairs = [[p, c] for p, c in sorted(counts.items()) if c]
    return pairs or None


_GROUP_ORDERS = {1: 'ascending', 2: 'descending'}


def _sub_times(sub, rid: int, state: str) -> Dict[str, Any]:
    """A subscription set's `responseTime` (our PUBLISH `rid` to its
    answer) and `totalPauseTime` (once established), where the peer
    subscription `sub` keeps them."""
    out: Dict[str, Any] = {}
    asked, answered = sub.published_at, sub.answered_at
    if rid == sub.request_id and asked is not None and answered is not None:
        out['responseTime'] = analytics.histogram(
            [max(answered - asked, 0.0)], RESPONSE_TIME_BOUNDS)
    paused = sub.pause_time()
    if paused is not None and state != 'error':
        out['totalPauseTime'] = round(paused, 3)
    return out


def _sub_requests(sub):
    """(request ID, `subscription` state, the MOQTRequestError refusing
    it or None) of each request a peer subscription holds: the peer's
    SUBSCRIBEs and our PUBLISH, which is pending until answered; none
    once it has sent PUBLISH_DONE."""
    answer = sub.answer
    refused = (answer.result() if answer is not None and answer.done()
               and not answer.cancelled() else None)
    if isinstance(refused, MOQTRequestError) and sub.request_id is not None:
        yield sub.request_id, 'error', refused
    elif sub.done:
        return
    for rid in sorted(sub.subscribers):
        if rid == sub.request_id and refused is not None:
            continue
        pending = (rid == sub.request_id and answer is not None
                   and not answer.done())
        yield rid, 'pending' if pending else 'active', None


class _RelaySent:
    """What each relay (index = URL position) was sent per track, as
    _delivery_counts() counts it, summed over its sessions, so a
    reconnect counts on."""

    def __init__(self, endpoints):
        self.endpoints = endpoints
        # (track name, relay) -> counts of deliveries now gone.
        self._gone: Dict[tuple, list] = {}
        # id(delivery) -> ((track name, relay), delivery)
        self._live: Dict[int, tuple] = {}

    def counts(self, tracks: dict) -> Dict[tuple, list]:
        """Per (track name, relay), its deliveries' counts."""
        live = {}
        for i, ep in enumerate(self.endpoints):
            if ep.session is None:
                continue
            for name, track in tracks.items():
                for sub in getattr(track, 'subscriptions', ()):
                    d = sub.delivery
                    if sub.session is ep.session and d is not None:
                        live[id(d)] = ((name, i), d)
        for k, (key, d) in self._live.items():
            if k not in live:
                _add_counts(self._gone.setdefault(key, _no_counts()),
                            _delivery_counts(d))
        self._live = live
        out = {}
        for key, acc in self._gone.items():
            _add_counts(out.setdefault(key, _no_counts()), acc)
        for key, d in live.values():
            _add_counts(out.setdefault(key, _no_counts()),
                        _delivery_counts(d))
        return out

    def take(self, tracks: dict) -> Dict[str, List[List[int]]]:
        """Per track name, [objects, bytes] per relay."""
        out: Dict[str, List[List[int]]] = {}
        for (name, i), c in self.counts(tracks).items():
            row = out.setdefault(name, [[0, 0] for _ in self.endpoints])
            row[i][0] += c[0]
            row[i][1] += c[1]
        return out


async def _refresh_catalog(pub: FanoutPublisher, interval: float):
    """Periodically re-emit the current catalog as a new group, once a
    subscriber has started the catalog generator."""
    track = pub.catalog_track
    while True:
        await asyncio.sleep(interval)
        if track.state != TrackState.SUBSCRIBED:
            continue
        track.catalog.generatedAt = int(time.time() * 1000)
        await track.publish_catalog(track.catalog)


class _MttEvents:
    """--stats-json: one `@mtt <compact json>` line per event."""

    def __init__(self, fh):
        self.fh = fh
        self.t0 = time.monotonic()

    def emit(self, event: str, **fields) -> None:
        self.fh.write('@mtt ' + json.dumps({'event': event, **fields},
                                           separators=(',', ':')) + '\n')
        self.fh.flush()


async def _report_session_metrics(endpoints, interval: float,
                                  events: _MttEvents) -> None:
    """--session-metrics: a session_metrics event per relay session every
    `interval` s, this end's view and the peer's latest."""
    while True:
        await asyncio.sleep(interval)
        for ep in endpoints:
            if ep.session is not None:
                events.emit('session_metrics',
                            t=round(time.monotonic() - events.t0, 3),
                            url=ep.url, local=ep.session.metrics_snapshot(),
                            peer=ep.peer_metrics)


async def _report_stats(stats: dict, interval: float, pub: FanoutPublisher,
                        events: Optional[_MttEvents] = None,
                        sent: Optional[_RelaySent] = None):
    """One line per interval: per-track objects produced, object rate and
    bitrate over the interval, frames dropped before a subscriber
    arrived, frames the track discarded unnumbered (waiting for a key
    frame, Forward State 0), frames shed per relay (index = URL position)
    and, with several relays, the demand count and objects sent to each
    relay. A track with subscribers but no peer at Forward State 1 shows
    ` · paused`. `events` also gets a stats event per interval; each
    track's `forwarding` counts its peers taking objects (Forward State
    1, not idle), `sent` and `sent_bytes` what each relay was sent, over
    its reconnects."""
    t0 = time.monotonic()
    # Per name: the stats last seen and their counts; a name's new
    # stats (a returning --msfts track) count from 0.
    prev: dict = {}
    while True:
        await asyncio.sleep(interval)
        parts = []
        tracks = {}
        to_relays = sent.take(pub.tracks) if sent is not None else {}
        for name, st in list(stats.items()):
            track = pub.tracks.get(name)
            discarded = getattr(track, 'frames_dropped', 0)
            objects = st.objects - discarded
            last = prev.get(name)
            last_obj, last_bytes = ((0, 0) if last is None or last[0] is not st
                                    else last[1:])
            ops = (objects - last_obj) / interval
            kbps = (st.bytes - last_bytes) * 8 / interval / 1000
            prev[name] = (st, objects, st.bytes)
            forwarding = sum(1 for sub in getattr(track, 'subscriptions', ())
                             if sub.forward and sub.generating)
            tracks[name] = dict(objects=objects, groups=st.groups,
                                kbps=round(kbps), dropped=st.dropped,
                                discarded=discarded, forwarding=forwarding)
            steps = getattr(track, 'pcr_steps', None)
            if steps is not None:
                tracks[name]['pcr_steps'] = steps
            relays = to_relays.get(name)
            if relays is not None:
                tracks[name]['sent'] = [n for n, _ in relays]
                tracks[name]['sent_bytes'] = [b for _, b in relays]
            lag = st.take_lag()
            line = (f"{name}: {objects} obj · {ops:.0f} obj/s · {kbps:.0f} kbps"
                    + (f" · lag {lag[0]:.0f}/{lag[1]:.0f} ms" if lag else "")
                    + (f" · tx {lag[2]:.1f} ms" if lag and lag[2] >= 0.05 else "")
                    + (f" · dropped {st.dropped}" if st.dropped else "")
                    + (f" · discarded {discarded}" if discarded else "")
                    + (f" · pcr steps {steps}" if steps else ""))
            if track is not None and len(pub.sessions) > 1:
                have, total = track.demand
                line += f" · demand {have}/{total}"
            if relays is not None and len(relays) > 1:
                line += " · sent " + ",".join(
                    f"{i}:{n}" for i, (n, _) in enumerate(relays))
            if track is not None and track.demand[0] > 0 and not forwarding:
                line += " · paused"
            shed = getattr(track, 'shed', None) or {}
            if shed:
                line += " · shed " + ",".join(
                    f"{i}:{n}" for i, n in sorted(shed.items()))
            parts.append(line)
        m, s = divmod(time.monotonic() - t0, 60)
        print(f"  [pub {int(m)}:{s:06.3f}] " + " · ".join(parts))
        if events is not None:
            events.emit('stats', t=round(time.monotonic() - events.t0, 3),
                        tracks=tracks, subscribers=max(
                            (t.demand[0] for t in pub.tracks.values()),
                            default=0))


async def _feed_tone(track, args, stats: _TrackStats, clock=None,
                     per_group: int = 1, offset: Fraction = Fraction(0)):
    """Tone frames from `offset` s after the clock's start; a mapped
    track opens its groups on its epoch grid."""
    start, wall0 = clock or (time.monotonic(), int(time.time() * 1_000_000))
    m = _mapped(track)
    group = None
    for i, (payload, ts) in enumerate(pcm_tone_frames(
            duration_s=None if math.isinf(args.duration) else args.duration,
            freq=args.freq,
            samplerate=_SAMPLERATE, channels=_CHANNELS,
            frame_ms=_FRAME_MS)):
        at = _exact(ts + offset * 1_000_000)
        await _pace(start, round_us(at), not args.no_pace)
        capture = _exact(wall0 + at)
        end = False
        if m is not None:
            key, group = m.group_of(capture) != group, m.group_of(capture)
        else:
            key = i % per_group == 0
            end = (i + 1) % per_group == 0
        await _send(track, stats, payload, key, timestamp=capture, end=end)
    await track.finish()


async def _feed_mp4_track(track, mp4: _Mp4Pass, args,
                          stats: _TrackStats, *, group_frames=None,
                          wrap=None, clock=None,
                          offset: Fraction = Fraction(0)):
    """Feed an mp4 track's pass, paced to its media timestamps and stamped
    with their scheduled wall-clock capture time, exact with
    --timestamp-mapping; with --loop pass k starts at k periods, all
    `offset` s late. Groups open on sync samples, or with `group_frames`
    (audio) every that many samples, on the epoch grid when mapped.
    wrap(sample, ts_us, end_us) transforms the payload (CMAF chunking)
    given its paced span, end_us None when unknown; a group's first
    chunk is led by a prft with --timestamp-mapping. `clock` is the
    (monotonic, wall µs) start shared with the other feeders."""
    start, wall0 = clock or (time.monotonic(), int(time.time() * 1_000_000))
    exact = getattr(args, 'timestamp_mapping', False)
    prft = wrap is not None and exact
    grid = _mapped(track) if group_frames is not None else None
    times = mp4.times
    loop = args.loop and mp4.period > 0
    n = 0
    k = 0
    group = None
    while True:
        base = k * mp4.period if loop else 0
        for i, (s, t) in enumerate(mp4.samples()):
            if base + t > args.duration:
                break
            at = offset + base + t
            ts = round(at * 1_000_000)
            capture = _exact(wall0 + at * 1_000_000) if exact else wall0 + ts
            await _pace(start, ts, not args.no_pace)
            if wrap is None:
                payload = s.payload
            else:
                # A pass's last sample runs to the next pass's start.
                nxt = (offset + base + times[i + 1] if i + 1 < len(times)
                       else offset + base + mp4.period if loop else None)
                payload = wrap(s, ts, None if nxt is None
                               else round(nxt * 1_000_000))
            end = False
            if grid is not None:
                key = grid.group_of(capture) != group
                group = grid.group_of(capture)
            elif group_frames is not None:
                key = n % group_frames == 0
                n += 1
                end = n % group_frames == 0
            else:
                key = s.key_frame
            if prft and key:
                payload = _with_prft(payload, round_us(capture))
            await _send(track, stats, payload, key, timestamp=capture,
                        end=end)
        k += 1
        if not loop or k * mp4.period > args.duration:
            break
    await track.finish()


class _PubMetrics:
    """--analytics: the publisher metric sets of the endpoint's session
    `n`, counted from when this is made: session, transport, and per
    track outbound-track (what this session was sent; the catalog,
    which sends past the deliveries counted, without counts) and
    subscription (one per request this session made of it), and per
    media track media-source (what the source gives: the catalog
    entry's codec, bitrate, frame size and rate, `sources`' members over
    those, and the frames and key frames sent); and the session's
    requests since it began. With `simulate`, a frame rate modelled from
    the object rate where the source gives none."""

    def __init__(self, ep, n: int, pub: FanoutPublisher, stats: dict,
                 simulate: bool = False,
                 sources: Optional[Dict[str, dict]] = None):
        self.session, self.n = ep.session, n
        self.sessions = analytics.SessionSets(ep.session, n)
        self.pub, self.stats, self.simulate = pub, stats, simulate
        self.sources = sources or {}
        self.sent = _RelaySent([ep])
        self._frames: Dict[str, tuple] = {}
        # The last catalog with tracks: the closing one has none.
        self._catalog: Optional[Catalog] = None
        # name -> (objects, groups) the source gave before this was made.
        self._base = {name: (st.objects, st.groups)
                      for name, st in stats.items()}
        # (track name, request ID) -> (its subscription set last sent,
        # the peer subscription), and those whose final set went.
        self._subs: Dict[tuple, tuple] = {}
        self._subs_ended: set = set()

    def view(self, simulate: bool = False) -> '_PubMetrics':
        """These counts as another route reports them, with `simulate`."""
        v = _PubMetrics(_Served(self.session), self.n, self.pub, self.stats,
                        simulate, self.sources)
        v.sessions, v.sent, v._base = self.sessions, self.sent, self._base
        return v

    async def refresh(self) -> None:
        await self.sessions.refresh()

    def __call__(self, now_ms: int) -> list:
        sets = self.sessions(now_ms) + self.sessions.ended()
        sets += analytics.request_sets(self.session, self.n, now_ms)
        return sets + self.media_sets(now_ms)

    def media_sets(self, now_ms: int) -> list:
        """The outbound-track, subscription and media-source sets."""
        sets = []
        sid, n = self.sessions.id, self.n
        tracks = dict(self.pub.tracks)
        catalog = self._catalog_track()
        if catalog is not None:
            tracks.setdefault(catalog.trackname, catalog)
        subs = {name: self._subscription_sets(name, track, now_ms)
                for name, track in tracks.items()}
        counts = {name: c for (name, _), c in self.sent.counts(tracks).items()}
        for name, track in tracks.items():
            c = counts.get(name)
            if c is None and name in self.pub.tracks:
                # A media track nobody has taken yet has zero counts.
                c = _no_counts()
            sent = {} if c is None else _sent_members(c)
            sets.append(analytics.metric_set(
                'outbound-track', analytics.label('outbound-track', n, name),
                now_ms, namespace=track.namespace.split('/'),
                trackName=name, sessionId=sid, **sent,
                subscriptions=subs[name][1]))
        for name, (subscriptions, _) in subs.items():
            for s in subscriptions:
                s['trackId'] = analytics.label('outbound-track', n, name)
                sets.append(s)
        catalog = self.pub.catalog_track.catalog
        if catalog is not None and catalog.tracks:
            self._catalog = catalog
        catalog = self._catalog
        for name, st in list(self.stats.items()):
            entry = catalog.find(name) if catalog is not None else None
            if entry is None or name not in self.pub.tracks:
                continue
            media = dict(
                trackId=analytics.label('outbound-track', n, name),
                kind=entry.role, codec=entry.codec, bitrate=entry.bitrate)
            if entry.role == 'video':
                media.update(frameWidth=entry.width, frameHeight=entry.height,
                             framesPerSecond=entry.framerate)
            # An mpeg2ts object is a run of packets, not a frame.
            if entry.role == 'video' and entry.packaging != PACKAGING_MPEG2TS:
                objects, groups = self._base.setdefault(name, (0, 0))
                media.update(framesEncoded=st.objects - objects,
                             keyFramesEncoded=st.groups - groups)
                if self.simulate and entry.framerate is None:
                    media['framesPerSecond'] = self._object_rate(
                        name, st, now_ms)
            media.update(self.sources.get(name, ()))
            sets.append(analytics.metric_set(
                'media-source', analytics.label('media-source', n, name),
                now_ms, **media))
        return sets

    def _subscription_sets(self, name: str, track, now_ms: int) -> tuple:
        """(the `subscription` sets of `track` on this session, one per
        request, and how many are active). One that has ended goes once
        more, `ended`, and not again."""
        session, n = self.session, self.n
        ref = dict(namespace=track.namespace.split('/'), trackName=name,
                   sessionId=self.sessions.id)
        out, live, active = [], set(), 0
        for sub in list(getattr(track, 'subscriptions', ())):
            if sub.session is not session:
                continue
            for rid, state, error in _sub_requests(sub):
                key = (name, rid)
                if key in self._subs_ended:
                    continue
                s = analytics.metric_set(
                    'subscription', analytics.label('subscription', n, rid),
                    now_ms, **ref, requestId=rid, state=state,
                    paused=not sub.forward,
                    priority=sub.priorities.get(rid, 128),
                    groupOrder=_GROUP_ORDERS.get(track.group_order_of(sub)),
                    **_sub_times(sub, rid, state))
                if error is not None:
                    # A refused PUBLISH: its final set.
                    s.update(ended=True, errorCode=int(error.error_code))
                    reason = analytics.reason_text(error.reason)
                    if reason is not None:
                        s['reason'] = reason
                    self._subs.pop(key, None)
                    self._subs_ended.add(key)
                else:
                    self._subs[key] = (s, sub)
                    live.add(key)
                    active += state == 'active'
                out.append(s)
        for key in [k for k in self._subs if k[0] == name and k not in live]:
            # Ended since the last report: its final set, with the status of
            # our PUBLISH_DONE if one ended it.
            s, sub = self._subs.pop(key)
            self._subs_ended.add(key)
            final = {**s, 'timestamp': now_ms, 'state': 'done', 'ended': True}
            done = sub.done_status
            if done is not None and done[0] == key[1]:
                prof = getattr(session, '_profile', None)
                code = int(done[1])
                final['errorCode'] = (code if prof is None
                                      else SubscribeDone.wire_code(code, prof))
                reason = analytics.reason_text(done[2])
                if reason is not None:
                    final['reason'] = reason
            out.append(final)
        return out, active

    def _catalog_track(self):
        """The catalog track published on this session, if any."""
        cat = self.pub.catalog_track
        for t in getattr(cat, 'members', (cat,)):
            if getattr(t, 'namespace', None) is None:
                continue
            if any(s.session is self.session and (
                    s.request_id is not None
                    or s.subscribe_request_id is not None)
                   for s in getattr(t, 'subscriptions', ())):
                return t
        return None

    def _object_rate(self, name: str, st: _TrackStats,
                     now_ms: int) -> Optional[float]:
        """Objects sent per second since the last call for `name`."""
        last = self._frames.get(name)
        self._frames[name] = (st.objects, now_ms)
        if last is None or now_ms <= last[1]:
            return None
        return (st.objects - last[0]) * 1000 / (now_ms - last[1])


def _source_members(args, videos: list,
                    ingest: Optional[Ingest]) -> Dict[str, dict]:
    """--analytics: media-source members a track's source gives beyond
    its catalog entry, by track name: the video's key-frame interval, and
    no bitrate where the catalog's stands in for one the source lacks."""
    if ingest is not None:
        return {t.name: {'bitrate': None} for t in ingest.tracks
                if t.bitrate is None}
    explicit = _as_list(getattr(args, 'catalog_bitrate', None))
    out: Dict[str, dict] = {}
    for i, v in enumerate(videos):
        m = out[_video_name(i)] = {}
        if v.key_frame_interval is not None:
            m['keyFrameInterval'] = v.key_frame_interval
        if (not getattr(args, 'ts', None) and i >= len(explicit)
                and v.avg_bitrate is None):
            m['bitrate'] = None
    return out


async def _start_analytics(ep, pub: FanoutPublisher, stats: dict,
                           args, sources: Optional[Dict[str, dict]] = None
                           ) -> None:
    """--analytics: report on the endpoint's session, as the same
    reporter as on its sessions before; `sources` as _PubMetrics takes
    it."""
    if not args.analytics or ep.session is None:
        return
    n = ep.numbers(ep.session)
    # With --session-analytics, the counts that route reports.
    counts = (ep.served.metrics(ep.session, n) if ep.served is not None
              else None)
    collect = (counts.view(args.simulate_player) if counts is not None
               else _PubMetrics(ep, n, pub, stats, args.simulate_player,
                                sources))
    r = analytics.AnalyticsReporter(
        ep.session, _analytics_namespace(args), 'publisher', collect,
        track=args.analytics_track, interval_ms=args.analytics_interval_ms,
        reporter_id=ep.reporter_id, sequence=ep.sequence,
        simulated=args.simulate_player)
    try:
        await r.start()
    except Exception as e:
        print(f"  error: {ep.url}: analytics: {str(e) or type(e).__name__}")
        r.close()
        return
    r.on_moved = ep.analytics_moved
    ep.analytics = r
    print(f"  analytics: {r.fqtn} every {args.analytics_interval:g} s")


class _Served(NamedTuple):
    """The endpoint _PubMetrics reads, for one session."""
    session: Any


class _ServedSets:
    """--session-analytics: SessionAnalytics.sets for one session of
    `ep`, its outbound-track and media-source sets once the run publishes
    (`ep.media`); modelled values are left out, as these reports cannot
    be marked simulated."""

    def __init__(self, ep: '_Endpoint'):
        self.ep = ep
        self._counts: Optional[_PubMetrics] = None
        self._failed = False

    def metrics(self, session: Any, n: int) -> Optional[_PubMetrics]:
        """The session's counts once the run publishes, made on first
        use; --analytics reads them too (view())."""
        media = self.ep.media
        if self._counts is None and media is not None:
            pub, stats, sources = media
            self._counts = _PubMetrics(_Served(session), n, pub, stats,
                                       sources=sources)
        return self._counts

    def __call__(self, session: Any, n: int, now_ms: int) -> list:
        if self._failed:
            return []
        try:
            counts = self.metrics(session, n)
            return [] if counts is None else counts.media_sets(now_ms)
        except Exception:
            # The session's own sets go on without these.
            self._failed = True
            log.exception("PUB: session analytics media sets failed")
            return []


class _Dialled(NamedTuple):
    """A session _Endpoint.dial() set up, not yet in use."""
    url: str
    relay: Any
    session: Any
    stack: contextlib.AsyncExitStack
    # --session-analytics: the session's sets.
    served: Optional[_ServedSets]


class _Endpoint:
    """One relay URL: a client per dial, the live session, and the draft
    the first session negotiated, which a redial keeps."""

    def __init__(self, url: str, relay, args, libquicr: bool):
        self.url = url
        self.relay = relay
        # The relay redialled (home), and where open() dials in order:
        # after a move, the relay moved to first.
        self._home = url
        self.urls = [url]
        self.args = args
        self.libquicr = libquicr
        self.session = None
        self.draft: Optional[int] = None
        self._stack: Optional[contextlib.AsyncExitStack] = None
        # --reconnect: the session's GOAWAY.
        self._goaway: Optional[asyncio.Future] = None
        # --session-metrics: the peer's latest snapshot of this session.
        self.peer_metrics: Optional[dict] = None
        self._metrics: Optional[asyncio.Task] = None
        self.analytics: Optional[analytics.AnalyticsReporter] = None
        # --analytics: the session the relay moved the reporter to, and
        # the task that moves it.
        self._analytics_stack: Optional[contextlib.AsyncExitStack] = None
        self._analytics_move: Optional[asyncio.Task] = None
        # Sessions to collection points, shared by the tracks reporting
        # there.
        self.collectors = analytics.CollectorSessions(self._dial_collector)
        # One reporter for the run on both routes, each session numbered
        # once; --analytics numbers its reports across sessions.
        self.reporter_id = analytics.new_reporter_id()
        self.numbers = SessionNumbers()
        self.sequence = 0
        # --session-analytics: (pub, stats, sources) once publishing, the
        # session's sets, and the SUBSCRIBE to the relay's reports.
        self.media: Optional[tuple] = None
        self.served: Optional[_ServedSets] = None
        self._follow: Optional[asyncio.Task] = None
        # --reconnect: the next redial's delay, and when the session was
        # set up.
        self.retry_s = 1.0
        self.up_at: Optional[float] = None
        # A move that set the session up: (when, the URL left, its GOAWAY).
        self.moved: Optional[tuple] = None
        # Offers again the tracks the session refused at a move.
        self._offer: Optional[asyncio.Task] = None

    async def open(self):
        """The first session set up by dialling `urls` in turn, within
        _DIAL_TIMEOUT_S each, in use from now on; None, with the errors
        printed, when none answers."""
        d = await self.dial(self.urls)
        if d is None:
            return None
        self.take(d)
        return self.session

    async def dial(self, urls) -> Optional[_Dialled]:
        """The first session set up at `urls`, not yet in use; None, with
        the errors printed, when none answers."""
        for url in urls:
            d = await self._dial(url, parse_relay_url(url))
            if d is not None:
                return d
        return None

    async def _dial(self, url: str, relay) -> Optional[_Dialled]:
        args = self.args
        client = MOQTClient(
            relay.host, relay.port, path=relay.path,
            use_quic=relay.use_quic, verify_tls=not args.insecure,
            supported_drafts=([self.draft] if self.draft is not None
                              else args.draft),
            debug=args.debug, keylog_filename=args.keylogfile,
            session_metrics=args.session_metrics,
            **_cli.transport_kwargs(args),
            libquicr_compat=self.libquicr)
        served = None
        if args.session_analytics:
            served = _ServedSets(self)
            client.session_analytics = SessionAnalytics(
                sets=served, full=True, reporter_id=self.reporter_id,
                session_number=self.numbers,
                collector=self._session_collector)
        stack = contextlib.AsyncExitStack()

        async def dial():
            s = await stack.enter_async_context(client.connect())
            await s.client_session_init()
            return s
        try:
            session = await asyncio.wait_for(dial(), _DIAL_TIMEOUT_S)
        except BaseException as e:
            await stack.aclose()
            if not isinstance(e, Exception):
                raise
            print(f"  error: {url}: {str(e) or type(e).__name__}")
            return None
        request = getattr(args, 'report_request', None)
        if request is not None:
            session.report_request = dict(request)
        return _Dialled(url, relay, session, stack, served)

    def analytics_moved(self, r: analytics.AnalyticsReporter) -> None:
        """The relay moved the --analytics track: go on there."""
        if r is self.analytics and self._analytics_move is None:
            self._analytics_move = asyncio.ensure_future(
                self._follow_analytics(r))

    async def _follow_analytics(self, r: analytics.AnalyticsReporter
                                ) -> None:
        try:
            got = await analytics.follow_move(r, self._connect_collector)
        finally:
            self._analytics_move = None
        old = self._analytics_stack
        if got is None:
            self.analytics = None
            print(f"  analytics: {r.fqtn}: not reporting after "
                  f"{r.moved.why}")
        else:
            new, stack = got
            new.on_moved = self.analytics_moved
            self.analytics = new
            print(f"  analytics: moved by {r.moved.why} to {new.fqtn}"
                  + (f" at {r.moved.uri}" if r.moved.uri else ""))
            if stack is None:
                return
            self._analytics_stack = stack
        if old is not None:
            if got is None:
                self._analytics_stack = None
            await old.aclose()

    def _allowed(self, uri: str) -> None:
        if not analytics.collector_allowed(uri, self.url,
                                           self.args.analytics_allow or ()):
            raise PermissionError("not the relay's host (--analytics-allow)")

    async def _connect_collector(self, uri: str):
        """(session, the stack that gives it back) at `uri`, presenting
        this end's auth; raises when it may not or cannot."""
        self._allowed(uri)
        return await self.collectors.acquire(uri, ('own',))

    async def _session_collector(self, uri: str, auth_info):
        """SessionAnalytics.collector: as _connect_collector(), presenting
        `auth_info`'s CAT."""
        self._allowed(uri)
        cat = (auth_info or {}).get('cat')
        return await self.collectors.acquire(uri, ('cat', json.dumps(cat)))

    async def _dial_collector(self, uri: str, key: tuple):
        relay = parse_relay_url(uri)
        args = self.args
        kw = _cli.transport_kwargs(args)
        if key[0] != 'own':
            kw['auth'] = analytics.collector_auth(
                {'cat': json.loads(key[1])},
                getattr(args, 'auth_token_type', None) or DEFAULT_TOKEN_TYPE)
        client = MOQTClient(
            relay.host, relay.port, path=relay.path,
            use_quic=relay.use_quic, verify_tls=not args.insecure,
            supported_drafts=([self.draft] if self.draft is not None
                              else args.draft),
            debug=args.debug, **kw)
        stack = contextlib.AsyncExitStack()
        try:
            async with asyncio.timeout(_DIAL_TIMEOUT_S):
                session = await stack.enter_async_context(client.connect())
                await session.client_session_init()
        except BaseException:
            await stack.aclose()
            raise
        return session, stack

    def take(self, d: _Dialled) -> None:
        """Publish on the dialled session `d` from now on."""
        args = self.args
        session = d.session
        self.url, self.relay = d.url, d.relay
        self._stack, self.session = d.stack, session
        self.served = d.served
        self.up_at = time.monotonic()
        self.moved = None
        self.peer_metrics = None
        if args.session_metrics:
            self._metrics = asyncio.ensure_future(
                self._follow_metrics(session))
        if args.session_analytics:
            # Its reports carry the relay's report request.
            self._follow = asyncio.ensure_future(
                follow_session_analytics(session, {'reports_rx': 0}))
        if self.draft is None:
            self.draft = getattr(session, 'negotiated_draft', None)
        if args.reconnect:
            goaway = self._goaway = asyncio.get_running_loop().create_future()

            def on_goaway(msg, request_id):
                if request_id is None and not goaway.done():
                    goaway.set_result(msg)
            session.on_goaway = on_goaway
            if session.goaway_received is not None:
                on_goaway(session.goaway_received, None)

    @property
    def home(self) -> str:
        """The relay redialled: the URL given, or the relay moved to once
        the moved session has lasted _SETTLED_S; the one left is then
        forgotten."""
        moved = self.moved
        if moved is not None and time.monotonic() - moved[0] >= _SETTLED_S:
            self.urls = [u for u in self.urls if u != self._home]
            self._home, self.moved = self.url, None
        return self._home

    def settled(self) -> bool:
        """True once the session has been up _SETTLED_S."""
        return (self.up_at is not None
                and time.monotonic() - self.up_at >= _SETTLED_S)

    async def _follow_metrics(self, session) -> None:
        def take(snap):
            self.peer_metrics = snap
        try:
            await session.subscribe_peer_metrics(take)
        except MOQTRequestError as e:
            print(f"  note: {self.url}: no session metrics ({e})")

    async def lost(self):
        """Wait for the session to close (None) or, with --reconnect, for
        its GOAWAY (the message)."""
        closed = asyncio.ensure_future(self.session.async_closed())
        waits = {closed} if self._goaway is None else {closed, self._goaway}
        try:
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        finally:
            closed.cancel()
        if self._goaway is not None and self._goaway.done():
            return self._goaway.result()
        return None

    async def close(self) -> None:
        """Leave the session's connection, if one is open, its final
        reports on both routes sent first."""
        stack, session = self._stack, self.session
        self._stack = self.session = self.served = None
        for task in (self._metrics, self._offer, self._follow):
            if task is not None:
                task.cancel()
        self._metrics = self._offer = self._follow = None
        move, self._analytics_move = self._analytics_move, None
        if move is not None:
            move.cancel()
            await asyncio.gather(move, return_exceptions=True)
        r, self.analytics = self.analytics, None
        # _shutdown() ended them and waited.
        if (session is not None and _session_open(session)
                and not session._analytics_ended):
            try:
                async with asyncio.timeout(FINAL_REPORT_S):
                    async with FinalDelivery() as delivery:
                        await asyncio.gather(
                            _final_report(r, session, delivery),
                            session.end_analytics(delivery=delivery),
                            return_exceptions=True)
            except TimeoutError:
                log.debug(f"{self.url}: final reports not delivered within "
                          f"{FINAL_REPORT_S:g} s")
        if r is not None:
            self.sequence = r.sequence
            r.close()
        moved, self._analytics_stack = self._analytics_stack, None
        if moved is not None:
            await moved.aclose()
        if stack is not None:
            await stack.aclose()
        await self.collectors.aclose()


async def _final_report(r, session, delivery: FinalDelivery) -> None:
    """The catalog-route reporter `r`'s final report, delivered on
    `session` and, moved to a collection point, there."""
    if r is None:
        return
    await r.finish()
    delivery.add(session)
    delivery.add(r.session)


async def _close_endpoints(endpoints) -> None:
    await asyncio.gather(*(ep.close() for ep in endpoints))


def _goaway_event(events: Optional[_MttEvents], url: str, msg, action: str,
                  reason: Optional[str] = None, to: Optional[str] = None,
                  **fields) -> None:
    """--stats-json: the goaway event for GOAWAY `msg` on the session at
    `url`; `to` defaults to the address it names, scheme, host and port
    only."""
    if events is None:
        return
    if to is None:
        targets = goaway_targets(msg.new_session_uri, url)
        to = url_origin(targets[0]) if targets else None
    if reason is not None:
        fields['reason'] = reason
    events.emit('goaway', url=url, to=to, action=action,
                timeout_ms=msg.timeout or 0, **fields)


async def _redial(ep: _Endpoint, pub: FanoutPublisher, start: dict,
                  delay: Optional[float] = 1.0,
                  events: Optional[_MttEvents] = None) -> None:
    """--reconnect: dial `ep` after `delay`, or for None its backoff so
    far, then 1, 2, 4 ... s apart (at most _RECONNECT_MAX_S) until it is up
    and publishing again; cancelled when the run ends. A session that has
    a GOAWAY by then, as one from a draining relay has, is left at once and
    counts as a failed attempt."""
    if delay is not None:
        ep.retry_s = delay
    while True:
        await asyncio.sleep(ep.retry_s)
        ep.retry_s = min(max(ep.retry_s * 2, 1.0), _RECONNECT_MAX_S)
        session = await ep.open()
        if session is None:
            continue
        error = None
        if session.goaway_received is None:
            try:
                await pub.add_session(session, **start)
            except Exception as e:
                error = str(e) or type(e).__name__
            if error is None and session.goaway_received is None:
                return
            pub.drop(session)
        msg = session.goaway_received
        if msg is not None:
            print(f"  {ep.url}: GOAWAY at setup — trying again in "
                  f"{ep.retry_s:g} s")
            _goaway_event(events, ep.url, msg, 'declined', 'GOAWAY at setup')
        else:
            print(f"  error: {ep.url}: publishing again: {error}")
        await ep.close()


def _session_open(session) -> bool:
    return getattr(session, '_close_err', None) is None


def _established(sub) -> bool:
    """True while the subscription is Established: the peer's SUBSCRIBE,
    or our PUBLISH once accepted."""
    if sub.done:
        return False
    if sub.subscribe_request_id is not None:
        return True
    answer = sub.answer
    return (sub.request_id is not None and answer is not None
            and answer.done() and answer.result() is None)


def _serving(pub: FanoutPublisher, session) -> bool:
    """True while `session` holds an Established subscription to a track
    of the run."""
    tracks = [*pub.tracks.values(), *(p.catalog_track for p in pub.publishers
                                      if p.session is session)]
    return any(_established(sub) for t in tracks for sub in t.subscriptions
               if sub.session is session)


def _place(url: str) -> tuple:
    """(host, port) a relay URL reaches, over either transport."""
    relay = parse_relay_url(url)
    return relay.host.rstrip('.').lower(), relay.port


async def _is_local(host: str) -> bool:
    """True when `host` is, or resolves to, a loopback, private or
    link-local address."""
    local = local_address(host)
    if local is not None:
        return local
    try:
        infos = await asyncio.wait_for(
            asyncio.get_running_loop().getaddrinfo(host, None),
            _DIAL_TIMEOUT_S)
    except (OSError, asyncio.TimeoutError):
        return False
    return any(local_address(info[4][0]) for info in infos)


async def _declines(ep: _Endpoint, target: str, endpoints,
                    follow) -> Optional[str]:
    """Why a GOAWAY on `ep` naming `target` is not followed; None when it
    is."""
    place = _place(target)
    if any(place in (_place(other.url), _place(other.home))
           for other in endpoints if other is not ep):
        return 'this run publishes there already'
    host = parse_relay_url(target).host
    if not goaway_host_allowed(host, follow):
        return 'host not allowed'
    if (follow and await _is_local(host)
            and not await _is_local(parse_relay_url(ep.home).host)):
        return 'local address'
    return None


async def _leave(ep: _Endpoint, pub: FanoutPublisher, old, at: float,
                 go: asyncio.Event, events: Optional[_MttEvents],
                 lost: str) -> None:
    """Leave `old`, `ep`'s session, with NO_ERROR once `go` is set, its
    subscriptions have ended or it has closed, or at `at` (loop time)."""
    loop = asyncio.get_running_loop()
    while (not go.is_set() and loop.time() < at and _session_open(old)
           and _serving(pub, old)):
        await asyncio.sleep(0.05)
    if ep.session is not old:
        return
    pub.drop(old)
    for track in pub.tracks.values():
        if track.session is old:
            track.session = track.subscriptions[0].session
    if events is not None:
        events.emit('endpoint_lost', url=ep.url, reason=lost)
    await ep.close()


async def _answers(pub: FanoutPublisher, session) -> tuple:
    """(how many tracks `session` was offered, [(track, MOQTRequestError)]
    for those it refused or did not answer within _ANSWER_S)."""
    tracks = [*pub.tracks.values(), *(p.catalog_track for p in pub.publishers
                                      if p.session is session)]
    results = await asyncio.gather(
        *(t.answered(session, _ANSWER_S) for t in tracks),
        return_exceptions=True)
    refused = []
    for track, r in zip(tracks, results):
        if isinstance(r, MOQTRequestError):
            refused.append((track, r))
        elif isinstance(r, BaseException):
            raise r
    return len(tracks), refused


async def _offer_again(ep: _Endpoint, pub: FanoutPublisher, session,
                       tracks) -> None:
    """Offer `tracks`, refused on `session`, again 1, 2, 4 ... s apart (at
    most _RECONNECT_MAX_S) until each is accepted. One left unanswered is
    not offered twice."""
    p = next((p for p in pub.publishers if p.session is session), None)
    delay, left = 1.0, list(tracks)
    while left and p is not None:
        await asyncio.sleep(delay)
        delay = min(delay * 2, _RECONNECT_MAX_S)
        for track in list(left):
            try:
                await p.publish_track(track)
                await track.answered(session, _ANSWER_S)
            except MOQTRequestError as e:
                if e.response is None:
                    left.remove(track)
                    print(f"  {ep.url}: {track.trackname}: {e} — not "
                          f"offered again")
                continue
            left.remove(track)
            print(f"  {ep.url}: {track.trackname} accepted")


async def _move(ep: _Endpoint, targets: list, pub: FanoutPublisher,
                start: dict) -> tuple:
    """Dial `targets` while `ep`'s session publishes on, and offer the new
    session every track: (the session, [(track, MOQTRequestError)] for
    those it refused or left unanswered) once it has answered them all,
    else (None, why the move failed)."""
    d = None
    try:
        d = await ep.dial(targets)
        if d is None:
            return None, 'no answer'
        new = d.session
        if new.goaway_received is not None:
            return None, 'it sent GOAWAY too'
        try:
            await pub.add_session(new, **start)
        except Exception as e:
            return None, f'refused: {str(e) or type(e).__name__}'
        offered, refused = await _answers(pub, new)
        if new.goaway_received is not None or not _session_open(new):
            return None, 'it went away'
        if refused and len(refused) == offered:
            return None, 'every track refused'
        made, d = d, None
        return made, refused
    finally:
        if d is not None:
            pub.drop(d.session)
            await d.stack.aclose()


async def _on_goaway(ep: _Endpoint, msg, pub: FanoutPublisher, start: dict,
                     endpoints, args, events: Optional[_MttEvents]) -> None:
    """--reconnect: act on GOAWAY `msg` on `ep`'s session; returns once
    `ep` publishes on a session again. A named address that is allowed is
    dialled while the old session publishes on (_move()), and the old one
    left once the new one has answered every track; at the latest just
    before the GOAWAY Timeout, or within _DIAL_TIMEOUT_S when it is 0.
    Otherwise, or when the move fails, the old session is left once its
    subscriptions end, or by then, and `ep.home` redialled. On a moved
    session younger than _SETTLED_S any GOAWAY goes back to the relay
    left."""
    old, url = ep.session, ep.url
    home = ep.home
    back, ep.moved = ep.moved, None
    uri = msg.new_session_uri or ''
    loop = asyncio.get_running_loop()
    timeout = (msg.timeout or 0) / 1000
    at = loop.time() + max(timeout - _GOAWAY_MARGIN_S, 0.0)
    if ep.settled():
        ep.retry_s = 1.0
    targets = goaway_targets(uri, url)
    if back is not None:
        why = 'GOAWAY soon after'
    else:
        why = (await _declines(ep, targets[0], endpoints,
                               args.goaway_follow) if targets else None)
    follow = bool(targets) and why is None
    go = asyncio.Event()
    leaving = asyncio.ensure_future(_leave(
        ep, pub, old, loop.time() + _DIAL_TIMEOUT_S
        if follow and not timeout else at, go, events, f"GOAWAY {uri}".strip()))
    d = None
    try:
        if follow:
            d, detail = await _move(ep, targets, pub, start)
            if d is not None:
                refused = [t.trackname for t, _ in detail]
                print(f"  {url}: GOAWAY — moving to {url_origin(d.url)}")
                if refused:
                    print(f"  {url_origin(d.url)}: refused "
                          f"{', '.join(refused)}")
                _goaway_event(events, url, msg, 'followed',
                              to=url_origin(d.url),
                              **({'refused': refused} if refused else {}))
                go.set()
                await leaving
                ep.take(d)
                new, d = d.session, None
                ep.moved = (time.monotonic(), url, msg)
                ep.urls = [ep.url, *(u for u in targets if u != ep.url)]
                if home not in ep.urls:
                    ep.urls.append(home)
                again = [t for t, e in detail if e.response is not None]
                if again:
                    ep._offer = asyncio.ensure_future(
                        _offer_again(ep, pub, new, again))
                return
            why = detail
            print(f"  {url}: GOAWAY: moving to {url_origin(targets[0])} "
                  f"failed ({why}) — redialling {home}")
            _goaway_event(events, url, msg, 'came_back', why)
            if not timeout:
                go.set()
        elif back is not None:
            print(f"  {url}: GOAWAY soon after the move — going back to "
                  f"{home}")
            _goaway_event(events, back[1], back[2], 'came_back', why,
                          to=url_origin(url))
            ep.urls = [home]
        elif targets:
            print(f"  {url}: GOAWAY to {url_origin(targets[0])} declined "
                  f"({why}) — redialling {home}")
            _goaway_event(events, url, msg, 'declined', why)
        else:
            print(f"  {url}: GOAWAY — redialling")
            _goaway_event(events, url, msg, 'redial')
        await leaving
    finally:
        if d is not None:
            pub.drop(d.session)
            await d.stack.aclose()
        if not leaving.done():
            leaving.cancel()
    await _redial(ep, pub, start, delay=None, events=events)


async def _shutdown(pub: FanoutPublisher, sessions: list,
                    announced: bool, ended: bool = False,
                    reporters=()) -> None:
    """End the run in about a second: refuse new SUBSCRIBEs and
    FETCHes, the closing catalog, End of Track and PUBLISH_DONE on every
    track (`ended`: the feeders already ended them) and analytics track
    (`reporters`),
    PUBLISH_NAMESPACE_DONE for an announced namespace, then close each
    session once its peer has acknowledged all of it."""
    for s in sessions:
        s.drain()
    if pub.catalog_track.catalog is not None:
        await pub.catalog_track.publish_catalog(Catalog.closing(
            int(time.time() * 1000), pub.catalog_track.catalog.version))
    if not ended:
        for track in pub.tracks.values():
            track.end()
    for r in reporters:
        r.end()
    async with FinalDelivery() as delivery:
        await asyncio.gather(*(s.end_analytics(delivery=delivery)
                               for s in sessions))
        await pub.catalog_track.finish()
        catalogs = getattr(pub.catalog_track, "members", [pub.catalog_track])
        tracks = [*pub.tracks.values(), *catalogs, *reporters]
        # A reporter the relay moved to a session of its own ends there.
        waits = [*sessions, *(r.session for r in reporters
                              if r.session not in sessions)]
        # A subscription's PUBLISH_DONE follows its End of Track.
        deadline = time.monotonic() + _SHUTDOWN_DRAIN_S
        while time.monotonic() < deadline and not all(
                sub.done or (sub.request_id is None
                             and sub.subscribe_request_id is None)
                for track in tracks for sub in track.subscriptions
                if sub.session in waits):
            await asyncio.sleep(0.02)
        if announced:
            for s in sessions:
                s.publish_namespace_done(namespace=pub.namespace)
        for s in waits:
            delivery.add(s)
    for s in sessions:
        s.close()


_STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM)


def _on_stop_signals(loop, handler) -> list:
    """Route SIGINT and SIGTERM to `handler`; the signals installed."""
    installed = []
    for sig in _STOP_SIGNALS:
        try:
            loop.add_signal_handler(sig, handler)
        except (NotImplementedError, RuntimeError, ValueError):
            continue
        installed.append(sig)
    return installed


async def run(args):
    """Publish until the duration, a signal or an error; with
    --stats-json, human output goes to stderr and events to stdout."""
    if not getattr(args, 'stats_json', False):
        await _run(args, None)
        return
    events = _MttEvents(sys.stdout)
    reason = 'error'
    try:
        with contextlib.redirect_stdout(sys.stderr):
            reason = await _run(args, events)
    except SystemExit as e:
        reason = 'error' if e.code else 'duration'
        raise
    except (KeyboardInterrupt, asyncio.CancelledError):
        reason = 'signal'
        raise
    finally:
        events.emit('done', reason=reason)


async def _open_ts(opener, args):
    """opener(args) for --ts; an srt:// one or a file off the loop, so a
    signal ends the wait for its first bytes."""
    if not (is_srt_url(args.ts) or _ts_file(args.ts)):
        return opener(args)
    fh = _ts_input(args.ts, args)
    try:
        return await asyncio.get_running_loop().run_in_executor(
            None, opener, args, fh)
    except BaseException:
        fh.close()
        raise


async def _open_endpoints(endpoints) -> list:
    """Dial every endpoint; the ones up. A relay that cannot be reached
    is left out; the run fails only when none can."""
    await asyncio.gather(*(ep.open() for ep in endpoints))
    up = [ep for ep in endpoints if ep.session is not None]
    if not up:
        print("  error: no relay reachable")
        raise SystemExit(EXIT_UNAVAILABLE)
    return up


async def _connect_then_read(endpoints, args):
    """--msfts: open the input, set up the sessions, then read the
    input's PSI off the loop; (endpoints up, _open_msfts()). With
    --msfts-track or --pub-ns the PSI is left to _read_psi(). The
    sessions close on a failure."""
    fh = _ts_input(args.ts, args)
    try:
        up = await _open_endpoints(endpoints)
        if args.msfts_track is not None or args.pub_ns:
            return up, (fh, _msfts_packager(args), [])
        return up, await _InputThread().run(_open_msfts, args, fh)
    except BaseException:
        if isinstance(fh, (UdpInput, SrtInput, PacedTsFile)):
            fh.close()
        await _close_endpoints(endpoints)
        raise


async def _read_psi(msfts_in) -> None:
    """Read the PSI _connect_then_read() left, off the loop; the
    objects so far join its list."""
    fh, packager, first = msfts_in
    _, _, objs = await _InputThread().run(_open_msfts, None, fh, packager)
    first += objs


def _forward(args) -> int:
    """PUBLISH's Forward State: --forward, else 1 for --msfts, whose
    objects may go before PUBLISH_OK on every draft, and 0 otherwise."""
    if args.forward is not None:
        return args.forward
    return 1 if args.ts and getattr(args, 'msfts', False) else 0


async def _run(args, events: Optional[_MttEvents]) -> str:
    """The run; 'duration' or 'signal' for how it ended. Its sessions
    close however it ends."""
    endpoints: list = []
    try:
        return await _run_on(args, events, endpoints)
    finally:
        await _close_endpoints(endpoints)


async def _run_on(args, events: Optional[_MttEvents], endpoints: list) -> str:
    """_run() on `endpoints`, filled with one _Endpoint per URL."""
    _cli.apply_logging(args)
    libquicr = apply_compat(getattr(args, 'compat', ''))
    urls = args.url if isinstance(args.url, list) else [args.url]
    relays = [parse_relay_url(u) for u in urls]
    readers = [Mp4Reader(path) for path in args.mp4 or ()]
    reader = readers[0] if readers else None
    if len(readers) > 1:
        for path, r in zip(args.mp4, readers):
            if r.video is None:
                raise _SourceError(f"  error: {path}: no video track")
    videos = [r.video for r in readers if r.video is not None]
    live = _open_live_h264(args) if args.h264 else None
    if live:
        videos = [live[3]]
    endpoints += [_Endpoint(u, r, args, libquicr)
                  for u, r in zip(urls, relays)]
    msfts_on = bool(args.ts and getattr(args, 'msfts', False))
    msfts_in = msfts_run = up = None
    if msfts_on:
        args.no_audio = True
        # Sessions first: the handshake stays off the media path.
        up, msfts_in = await _connect_then_read(endpoints, args)
        msfts_run = _MsftsRun(args, msfts_in[1], None)
    ts = (await _open_ts(_open_live_ts, args) if args.ts and not msfts_on
          else None)
    ts_audio = None
    if ts:
        videos, ts_audio = ts[3], ts[4]
        if args.ts_cadence is not None:
            ts[1].clock.hold()
            c = args.ts_cadence
            for v in videos:
                v.fps = c.framerate
                v.key_frame_interval = round(float(c.gop / c.fps), 3)
        if ts_audio is None:
            args.no_audio = True
    video = videos[0] if videos else None
    _check_video_counts(args, len(videos))
    mp4_audio = (reader.audio
                 if reader and not (args.tone or args.no_audio) else None)
    chunkers = {}
    if args.packaging != PACKAGING_LOC and not args.input:
        for i, v in enumerate(videos):
            chunkers[_video_name(i)] = CmafChunker(v)
        if mp4_audio is not None:
            chunkers['audio'] = CmafChunker(mp4_audio)
        elif not args.no_audio:
            print(f"  note: {args.packaging} packaging — tone audio skipped "
                  "(no AAC or Opus track in the mp4)")
            args.no_audio = True
    annexbs = [_annexb_family(args, v) for v in videos]
    if args.annexb and (not annexbs or None in annexbs):
        print("  note: --annexb applies to H.264/H.265 video; off")
    v_codecs = [_annexb_codec(v.codec_string) if a else v.codec_string
                for v, a in zip(videos, annexbs)]
    ingest = await _open_ingest(args) if args.input else None
    if ingest is not None:
        catalog = _build_ingest_catalog(args, ingest)
    elif msfts_run is not None:
        # None until _read_psi() with --msfts-track or --pub-ns.
        catalog = msfts_run.catalog() if msfts_run.packager.ready else None
    else:
        catalog = _build_catalog(args, videos, mp4_audio or ts_audio,
                                 chunkers)
    # Republished catalogs are this object, so the entry stays in them.
    if args.analytics and catalog is not None:
        catalog.publishTracks = [_analytics_track(args)]
    sources = _source_members(args, videos, ingest)
    v_mp4s, a_mp4 = (_mp4_ladder(videos, mp4_audio, args.loop,
                                 args.timestamp_mapping)
                     if reader else ([], None))
    if args.timestamp_mapping and len(v_mp4s) > 1:
        _check_cadences({_video_name(i): p for i, p in enumerate(v_mp4s)})
    spf = _SAMPLERATE * _FRAME_MS // 1000
    a_per = _audio_per_group(
        args, _sample_us(mp4_audio) if mp4_audio is not None
        else _FRAME_MS * 1000)
    if ts is not None:
        v_times = [_ts_timestamps(args, ts[1], ts[2], 'video', index=i)
                   for i in range(len(videos))]
        a_time = _ts_timestamps(args, ts[1], ts[2], 'audio', a_per)
    else:
        v_times = [_frindell_for(p) for p in v_mp4s]
        a_time = (_frindell_for(a_mp4, a_per) if a_mp4 is not None
                  else MediaTimestamps(0, _SAMPLERATE, spf * a_per, spf))
    # The first video track gives the run its grid and --start-at check.
    v_time = v_times[0] if v_times else MediaTimestamps(0)
    # With --timestamp-mapping the run starts on the epoch grid of video,
    # else of audio.
    grid = (_grid(v_time if video is not None else None,
                  None if args.no_audio else a_time)
            if args.timestamp_mapping and ingest is None else None)
    if args.start_at is not None:
        _check_start_at(args.start_at, grid, _grid(v_time) == grid)

    print(f"  relay: {', '.join(str(r) for r in relays)}  "
          f"namespace: {args.namespace}")
    names = ([t.name for t in catalog.tracks] if catalog is not None
             else [msfts_run.name, timeline_name(msfts_run.name)]
             if msfts_run.named else ['named by the PAT and PMT'])
    print(f"  tracks: {', '.join(names)}")
    async with contextlib.AsyncExitStack() as stack:
        if ingest is not None:
            stack.callback(ingest.close)
        for opened in (msfts_in, ts):
            if opened and isinstance(opened[0], (UdpInput, SrtInput)):
                stack.callback(opened[0].close)
        stack.push_async_callback(_close_endpoints, endpoints)
        if up is None:
            up = await _open_endpoints(endpoints)
        ready = [dict(url=ep.url,
                      state='up' if ep.session is not None else 'down',
                      draft=ep.draft) for ep in endpoints]
        sessions = [ep.session for ep in up]
        if args.player_base:
            for ep in up:
                print(f"  player: "
                      f"{_player_url(args, ep.relay, ep.url, ep.draft)}")

        def _cs(codec):
            return codec if args.loc_codecstring else None
        v_map = (StreamMapping.PER_OBJECT if args.video_subgroups == 'object'
                 else StreamMapping.PER_GROUP)
        a_map = (StreamMapping.DATAGRAM if args.datagram
                 else StreamMapping.PER_OBJECT
                 if args.audio_subgroups == 'object'
                 else StreamMapping.PER_GROUP)
        session = sessions[0]
        cfg_at = _INIT_DATA[args.init_data][1]

        def _track(name, **kwargs):
            kwargs['fetch_history_bytes'] = args.fetch_history
            if args.packaging == PACKAGING_LOCMAF:
                init = catalog.resolve_init(catalog.find(name))
                return LocmafTrackPublisher(session, args.namespace, name,
                                            init=init,
                                            version=args.locmaf_version,
                                            **kwargs)
            return LocTrackPublisher(session, args.namespace, name,
                                     timescale=args.loc_timescale,
                                     config_property=cfg_at, **kwargs)
        # One start for every paced feeder.
        clock = _media_clock(grid, args.start_at)
        wall0 = clock[1]
        # Mapped audio starts on its own frame grid, within a frame of it.
        a_t0 = a_mp4.times[0] if a_mp4 is not None and a_mp4.times else 0
        a_off = (_audio_delay(wall0, a_t0, a_time)
                 if grid and a_time.mapped and ts is None else Fraction(0))

        def _timed(track, frindell):
            if args.timestamp_mapping:
                track.frindell = frindell
            return track
        pub = _Publisher(sessions, args.namespace,
                         None if args.no_catalog else catalog)
        pub.delivery_timeout = args.delivery_timeout
        pub.group_base = getattr(args, 'initial_group_id', 0)
        stats = {}
        feeders = []
        if ingest is not None:
            tracks = {}
            for t in ingest.tracks:
                tracks[t.name] = pub.add_track(_timed(
                    _track(t.name, media_kind=t.kind),
                    MediaTimestamps(wall0)))
                stats[t.name] = _TrackStats()
            feeders.append(_feed_ingest(ingest, tracks, args, stats))
        elif msfts_run is not None and msfts_in is not None:
            fh, _, first = msfts_in
            msfts_run.session, msfts_run.stats = session, stats
            if msfts_run.named:
                msfts_run.add_tracks(pub)
            feeders.append(_feed_msfts(msfts_run, fh, first, args))
        elif ts is not None:
            fh, dmx, first, _, _ = ts
            if grid is not None:
                _anchor_ts(dmx, first, video is not None and v_time.mapped,
                           wall0)
            tracks = {}
            for i, v in enumerate(videos):
                name = _video_name(i)
                tracks[name] = pub.add_track(_timed(LocTrackPublisher(
                    session, args.namespace, name, config=v.config,
                    mapping=v_map, loc01_compat=args.loc01_compat,
                    timescale=args.loc_timescale, config_property=cfg_at,
                    codec_string=_cs(v_codecs[i]), annexb=annexbs[i],
                    fetch_history_bytes=args.fetch_history),
                    v_times[i]))
                stats[name] = _TrackStats()
            if ts_audio is not None:
                tracks['audio'] = pub.add_track(_timed(LocTrackPublisher(
                    session, args.namespace, 'audio', media_kind='audio',
                    config=ts_audio.config, mapping=a_map,
                    loc01_compat=args.loc01_compat,
                    timescale=args.loc_timescale, config_property=cfg_at,
                    codec_string=_cs(ts_audio.codec_string),
                    fetch_history_bytes=args.fetch_history),
                    a_time))
                stats['audio'] = _TrackStats()
            feeders.append(_feed_ts_live(tracks, fh, dmx, first, args,
                                         stats, pub, a_per,
                                         clock if grid else None))
        elif not args.no_audio:
            audio_track = pub.add_track(_timed(_track(
                'audio', media_kind='audio',
                config=mp4_audio.config if mp4_audio is not None else None,
                mapping=a_map,
                loc01_compat=args.loc01_compat,
                codec_string=_cs(mp4_audio.codec_string
                                 if mp4_audio is not None else 'pcm-s16')),
                a_time))
            stats['audio'] = _TrackStats()
            if a_mp4 is not None:
                a_ck = chunkers.get('audio')
                feeders.append(_feed_mp4_track(
                    audio_track, a_mp4, args, stats['audio'],
                    group_frames=a_per,
                    wrap=_cmaf_wrap(a_ck, video=False) if a_ck else None,
                    clock=clock, offset=a_off))
            else:
                feeders.append(_feed_tone(audio_track, args,
                                          stats['audio'], clock=clock,
                                          per_group=a_per, offset=a_off))
        if live is not None:
            fh, asm, first, _ = live
            stats['video'] = _TrackStats()
            feeders.append(_feed_h264_live(
                pub.add_track(_timed(LocTrackPublisher(
                    session, args.namespace, 'video', config=video.config,
                    mapping=v_map, loc01_compat=args.loc01_compat,
                    timescale=args.loc_timescale, config_property=cfg_at,
                    codec_string=_cs(v_codecs[0]), annexb=annexbs[0],
                    fetch_history_bytes=args.fetch_history),
                    MediaTimestamps(wall0))),
                fh, asm, first, args, stats['video']))
        else:
            for i, (v, v_mp4) in enumerate(zip(videos, v_mp4s)):
                name = _video_name(i)
                v_ck = chunkers.get(name)
                stats[name] = _TrackStats()
                feeders.append(_feed_mp4_track(
                    pub.add_track(_timed(_track(
                        name, mapping=v_map,
                        config=None if v_ck else v.config,
                        loc01_compat=args.loc01_compat,
                        codec_string=_cs(v_codecs[i]), annexb=annexbs[i]),
                        v_times[i])),
                    v_mp4, args, stats[name],
                    wrap=_cmaf_wrap(v_ck, video=True) if v_ck else None,
                    clock=clock))
        start = dict(announce_namespace=(args.pub_ns or args.pub_both),
                     publish_track=(not args.pub_ns or args.pub_both),
                     forward=_forward(args))
        if catalog is not None:
            await pub.start(**start)
        else:
            # The catalog, and an unnamed track, follow the PSI. With
            # --pub-both the announcement waits for them.
            print("  waiting for PAT and PMT on --ts")
            if args.pub_ns:
                # Read during the announcement: objects carry read times.
                pub.expect_catalog()
                await asyncio.gather(pub.start(**start),
                                     _read_psi(msfts_in))
            else:
                if not args.pub_both:
                    await pub.start(**start)
                await _read_psi(msfts_in)
            if msfts_run.track is None:
                msfts_run.take_name()
                for t in msfts_run.add_tracks(pub):
                    await pub.publish_track(t)
            catalog = msfts_run.catalog()
            if args.analytics:
                catalog.publishTracks = [_analytics_track(args)]
            await pub.add_catalog(catalog)
            if args.pub_both:
                await pub.start(**start)
        print("  publishing...")
        for ep in endpoints:
            ep.media = (pub, stats, sources)
        for ep in up:
            await _start_analytics(ep, pub, stats, args, sources)
        if events is not None:
            events.emit('ready', endpoints=ready)
            if args.timestamp_mapping:
                events.emit('anchor', start_us=(
                    wall0 if isinstance(wall0, int) else float(wall0)),
                    tracks={name: dict(timescale=m.timescale,
                                       group_multiplier=m.group_multiplier,
                                       object_multiplier=m.object_multiplier)
                            for name, t in pub.tracks.items()
                            if (m := _mapped(t)) is not None})
        reporter = (asyncio.ensure_future(
            _report_stats(stats, args.stats, pub, events,
                          _RelaySent(endpoints)))
            if args.stats > 0 and stats else None)
        metrics_reporter = (asyncio.ensure_future(_report_session_metrics(
            endpoints, args.stats if args.stats > 0 else 1.0, events))
            if events is not None and args.session_metrics else None)
        refresher = (asyncio.ensure_future(
            _refresh_catalog(pub, args.catalog_interval))
            if args.catalog_interval > 0 and not args.no_catalog else None)
        # SIGINT and SIGTERM: _shutdown(), exit 0.
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        signals = _on_stop_signals(loop, stop.set)
        stack.callback(lambda: [loop.remove_signal_handler(sig)
                                for sig in signals])
        stopping = asyncio.ensure_future(stop.wait())
        feeders = [asyncio.ensure_future(f) for f in feeders]
        feed = asyncio.gather(*feeders)
        # An interrupted run cancels the feeders; collect that outcome so
        # Ctrl-C exits quietly instead of logging an unretrieved exception.
        feed.add_done_callback(
            lambda f: f.cancelled() or f.exception())
        live = {asyncio.ensure_future(ep.lost()): ep for ep in up}
        redial = {}
        # A relay lost mid-run is dropped, or redialled with --reconnect;
        # without it the run fails once no relay is left.
        try:
            while True:
                done, _ = await asyncio.wait(
                    {feed, stopping, *live, *redial},
                    return_when=asyncio.FIRST_COMPLETED)
                if feed in done or stopping in done:
                    break
                for fut in done:
                    if fut in redial:
                        ep = redial.pop(fut)
                        fut.result()
                        live[asyncio.ensure_future(ep.lost())] = ep
                        print(f"  reconnected: {ep.url} (draft-{ep.draft})")
                        await _start_analytics(ep, pub, stats, args, sources)
                        if events is not None:
                            events.emit('endpoint_up', url=ep.url,
                                        draft=ep.draft)
                        continue
                    ep = live.pop(fut)
                    msg = fut.result()
                    if msg is not None:
                        redial[asyncio.ensure_future(_on_goaway(
                            ep, msg, pub, start, endpoints, args,
                            events))] = ep
                        continue
                    code, reason = (getattr(ep.session, '_close_err', None)
                                    or ('?', ''))
                    if events is not None:
                        events.emit('endpoint_lost', url=ep.url,
                                    reason=f"code={code} {reason}".strip())
                    home = ep.home
                    moved, ep.moved = ep.moved, None
                    pub.drop(ep.session)
                    await ep.close()
                    lost = f"{ep.url} closed: code={code} reason='{reason}'"
                    if args.reconnect:
                        print(f"  error: {lost} — reconnecting")
                        delay = 1.0
                        if moved is not None:
                            # A move that did not last goes back.
                            _goaway_event(events, moved[1], moved[2],
                                          'came_back', 'lost soon after',
                                          to=url_origin(ep.url))
                            ep.urls, delay = [home], None
                        redial[asyncio.ensure_future(
                            _redial(ep, pub, start, delay, events))] = ep
                    elif live:
                        print(f"  error: {lost} — continuing on {len(live)}")
                    else:
                        print(f"  error: {lost}")
                        feed.cancel()
                        raise SystemExit(EXIT_UNAVAILABLE)
        finally:
            for task in (reporter, metrics_reporter, refresher, stopping,
                         *live, *redial):
                if task is not None:
                    task.cancel()
        # A session still being left after a GOAWAY ends with the run.
        here = [ep for ep in (*live.values(), *redial.values())
                if ep.session is not None and _session_open(ep.session)]
        alive = [ep.session for ep in here]
        reporters = [ep.analytics for ep in here if ep.analytics is not None]
        if stop.is_set():
            feed.cancel()
            await _shutdown(pub, alive, start['announce_namespace'],
                            reporters=reporters)
            print("  done (signal)")
            return 'signal'
        error = None if feed.cancelled() else feed.exception()
        if isinstance(error, DatagramTooLarge):
            # The track sent PUBLISH_DONE; the other feeders stop here.
            for f in feeders:
                f.cancel()
            print(f"  error: {error}")
            await asyncio.sleep(1.0)
            raise SystemExit(EXIT_DATAGRAM_TOO_LARGE)
        await feed
        if not alive:
            print("  error: no relay back when the duration ended")
            raise SystemExit(EXIT_UNAVAILABLE)
        await _shutdown(pub, alive, start['announce_namespace'], ended=True,
                        reporters=reporters)
    print("  done")
    return 'duration'


def main():
    # SIGTERM stops a run as SIGINT does, through the loop once it runs.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        _cli.run(run(parse_args()), sigterm=True)
    except KeyboardInterrupt:
        pass
    except _SourceError as e:
        print(e, file=sys.stderr)
        raise SystemExit(EXIT_SOFTWARE)
    except Exception:
        traceback.print_exc()
        raise SystemExit(EXIT_SOFTWARE)


if __name__ == '__main__':
    main()
