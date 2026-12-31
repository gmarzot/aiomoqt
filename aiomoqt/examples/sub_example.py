#!/usr/bin/env python3

import argparse
import logging
import time

from aiomoqt.types import (MOQT_DEFAULT_DRAFTS, MOQTException, MOQTRequestError,
                           parse_draft_spec)
from aiomoqt.client import MOQTClient
from aiomoqt.media.broadcast import delivery_timeout_params
from aiomoqt.utils.cli import (add_delivery_timeout, add_help,
                               check_delivery_timeout, run)
from aiomoqt.utils.url import parse_relay_url
from aiomoqt.track import SubscribedTrack
from aiomoqt.utils.stats import send_time_us
from aiomoqt.utils import wait_cond_timeout
from aiomoqt.utils.logger import *


def parse_args():
    parser = argparse.ArgumentParser(description='MOQT WebTransport Client', add_help=False)
    parser.add_argument('url', metavar='URL',
                        help='Endpoint. moqt://host[:port][/path] '
                             '= raw QUIC; https://host[:port][/path] '
                             '= WebTransport; host[:port] = WebTransport.')
    parser.add_argument('-N', '--namespace', type=str, default="live/test", help='Track Namespace')
    parser.add_argument(
        '-T', '--trackname', type=str, default=None,
        help='Track Name (default: discover it via SUBSCRIBE_NAMESPACE, '
             'waiting up to 30 s for a PUBLISH whatever -t says)')
    parser.add_argument('-d', '--debug', action='store_true', help='Enable debug output')
    parser.add_argument('--quic-debug', action='store_true',  help='Enable quic debug output')
    parser.add_argument('--keylogfile', type=str, default=None, help='TLS secrets file')
    parser.add_argument('-k', '--insecure', action='store_true', help='Skip TLS certificate verification')
    parser.add_argument('--auth-token', type=str, default=None, help='Auth token')
    parser.add_argument('--draft', type=parse_draft_spec, default=None,
                        help='MoQT draft, or a comma list offered in order (default: '
                        f'{",".join(map(str, MOQT_DEFAULT_DRAFTS))})')
    parser.add_argument('--libquicr-compat', action='store_true', help='Kept for compatibility; changes nothing on the wire')
    parser.add_argument('-t', '--duration', type=int, default=0, metavar='SECONDS',
                        help='Run time in seconds; 0 (default): no limit')
    parser.add_argument('--subscribe-options', type=int, default=None,
                        help='d16 subscribe_namespace options: 0=PUBLISH, 1=NAMESPACE, 2=both')
    parser.add_argument('--cc-algo', type=str, default='bbr',
                        help='Congestion control (bbr | bbr1 | c4 | cubic | '
                             'dcubic | fast | newreno | prague). Default: bbr')
    add_delivery_timeout(parser)

    add_help(parser)
    args = parser.parse_args()
    check_delivery_timeout(parser, args)
    if args.delivery_timeout and args.trackname is None:
        parser.error('--delivery-timeout needs -T: without it the track is '
                     'discovered, with no SUBSCRIBE to carry it')
    # One positional URL replaces -h/--port/--path/-q: the scheme
    # selects the transport, exactly like the aiomoqt tools.
    _r = parse_relay_url(args.url)
    args.host, args.port = _r.host, _r.port
    args.path, args.use_quic = _r.path or "", _r.use_quic
    return args


class SimpleStats:
    """Lightweight stats for sub_example with latency tracking."""

    def __init__(self, interval: float = 5.0):
        self.interval = interval
        self.start = 0.0
        self.last_report = 0.0
        self.iv_objects = 0
        self.iv_bytes = 0
        self.iv_groups = set()
        self.iv_latencies = []
        self.total_objects = 0
        self.total_bytes = 0
        self.total_groups = set()
        self.all_latencies = []
        self._header_printed = False

    def _print_header(self):
        if self._header_printed:
            return
        self._header_printed = True
        print(f"\n  {'Interval':<12}{'Groups':<18}"
              f"{'Objects':<22}{'Bitrate':<14}{'Latency'}")
        print("  " + "─" * 72)

    def on_object(self, msg, size_bytes, recv_time_us,
                  group_id=None, subgroup_id=None):
        now = time.monotonic()
        if self.start == 0:
            self.start = now
            self.last_report = now

        self.iv_objects += 1
        self.iv_bytes += size_bytes
        if group_id is not None:
            self.iv_groups.add(group_id)
            self.total_groups.add(group_id)
        self.total_objects += 1
        self.total_bytes += size_bytes

        # Latency from the sender's wall-clock µs (LOC TIMESTAMP, or the
        # legacy 0x20). Absurd values (>10 min one-way) are clock skew or
        # stale objects.
        send_us = send_time_us(msg.extensions)
        if send_us is not None:
            latency_ms = (recv_time_us - send_us) / 1000.0
            if -1000.0 <= latency_ms <= 600_000.0:
                self.iv_latencies.append(latency_ms)
                self.all_latencies.append(latency_ms)

        if now - self.last_report >= self.interval:
            self._print_header()
            dt = now - self.last_report
            elapsed = now - self.start
            obj_s = self.iv_objects / dt
            grps = len(self.total_groups)
            grp_s = len(self.iv_groups) / dt
            mbps = (self.iv_bytes * 8) / (dt * 1e6)
            iv = f"{elapsed - dt:.0f}-{elapsed:.0f}s"
            grp_col = f"{grps} ({grp_s:.1f}/s)"
            obj_col = f"{self.total_objects:,} ({obj_s:.1f}/s)"
            lat = ""
            if self.iv_latencies:
                avg = sum(self.iv_latencies) / len(self.iv_latencies)
                lat = f"{avg:.0f} ms"
            print(f"  {iv:<12}{grp_col:<18}"
                  f"{obj_col:<22}{mbps:.2f} Mbps"
                  f"{'':>4}{lat}")
            self.iv_objects = 0
            self.iv_bytes = 0
            self.iv_groups = set()
            self.iv_latencies = []
            self.last_report = now

    def summary(self):
        if self.start == 0:
            print("  No data received.")
            return
        dur = time.monotonic() - self.start
        if dur <= 0:
            return
        obj_s = self.total_objects / dur
        grps = len(self.total_groups)
        mbps = (self.total_bytes * 8) / (dur * 1e6)
        lat_s = ""
        if self.all_latencies:
            avg = sum(self.all_latencies) / len(self.all_latencies)
            p50 = sorted(self.all_latencies)[len(self.all_latencies) // 2]
            lat_s = f", latency avg={avg:.0f}ms p50={p50:.0f}ms"
        print(f"\n  Total: {self.total_objects:,} objects, "
              f"{grps:,} groups, "
              f"{obj_s:.1f} obj/s, "
              f"{mbps:.2f} Mbps{lat_s} ({dur:.1f}s)")


async def main(host: str, port: int, path: str, namespace: str, track_name: str,
               use_quic: bool, debug: bool, quic_debug: bool, insecure: bool = False,
               auth_token: str = None, draft: int = None, libquicr_compat: bool = False,
               duration_s: int = 0,
               subscribe_options: int = None,
               cc_algo: str = 'bbr', delivery_timeout_ms: int = 0):
    log_level = logging.DEBUG if debug else logging.INFO
    set_log_level(log_level)
    logger = get_logger(__name__)

    stats = SimpleStats()
    client = MOQTClient(
        host,
        port,
        path=path,
        use_quic=use_quic,
        verify_tls=not insecure,
        supported_drafts=draft,
        libquicr_compat=libquicr_compat,
        debug=debug,
        keylog_filename=args.keylogfile,
        congestion_control_algorithm=cc_algo,
    )
    logger.info(f"MOQT app: subscribe session connecting: {client}")
    try:
        async with client.connect() as session:
            try:
                await session.client_session_init()

                track = SubscribedTrack(
                    session,
                    namespace=namespace,
                    trackname=track_name,
                    on_object=stats.on_object,
                )
                await track.subscribe(
                    subscribe_options=subscribe_options,
                    parameters=delivery_timeout_params(session,
                                                       delivery_timeout_ms))
                logger.info(f"MOQT app: subscribed to {track.fqtn}")

                if not await wait_cond_timeout(
                        track.wait_closed(), timeout=duration_s):
                    track.completed = True
                logger.info("MOQT app: exiting client session")

            except MOQTRequestError as e:
                logger.error(f"MOQT app: request error: {e}")
                session.close()
            except MOQTException as e:
                logger.error(f"MOQT app: session exception: {e}")
                session.close(e.error_code, e.reason_phrase)
            except Exception as e:
                logger.error(f"MOQT app: connection failed: {e}")
    except Exception as e:
        logger.error(f"MOQT app: connection failed: {e}")

    stats.summary()
    logger.info(f"MOQT app: subscribe session closed: {class_name(client)}")

if __name__ == "__main__":
    try:
        args = parse_args()
        run(main(
            host=args.host,
            port=args.port,
            path=args.path,
            namespace=args.namespace,
            track_name=args.trackname,
            use_quic=args.use_quic,
            debug=args.debug,
            quic_debug=args.quic_debug,
            insecure=args.insecure,
            auth_token=args.auth_token,
            draft=args.draft,
            libquicr_compat=args.libquicr_compat,
            duration_s=args.duration,
            subscribe_options=args.subscribe_options,
            cc_algo=args.cc_algo,
            delivery_timeout_ms=args.delivery_timeout,
        ), debug=args.debug)

    except KeyboardInterrupt:
        pass
