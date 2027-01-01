#!/usr/bin/env python3
"""aiomoqt adaptive bench — feedback-driven load ramp.

bw mode ramps one publisher's rate; subs mode ramps the subscriber count
on a fixed-rate track. With no URL it is a loopback self-test (one
process, or pub and sub processes with --mp); against a relay the
publisher and subscribers always run in worker processes. A controller
reads subscriber-side samples (p90 latency, achieved throughput,
delivering subscribers) each interval and nudges one continuous
publisher, or the subscriber count, up or down. Subs mode with --hold
steps and holds instead, to the most subscribers it holds through a
confirmation with no loss and p90 under the threshold, and holds them to
the end of the run. Subs mode with --join-burst holds an audience and
has bursts of its subscribers rejoin at once, to the largest burst served
with that audience healthy; given a list of sizes it measures one burst of
each, and what it did to the viewers already watching.

Load axes are independent CLI flags: --object-size, -P streams,
--start-mbps, --step-mbps, --max-mbps. With P > 1, each subgroup gets
aggregate_ops / P so total offered load matches the commanded Mbps
regardless of parallelism.

Usage:
  python -m aiomoqt.tools.adaptive_bench
  python -m aiomoqt.tools.adaptive_bench -P 4 --step-mbps 20
  python -m aiomoqt.tools.adaptive_bench moqt://host:4433 -k --max-mbps 500
"""
import argparse
import asyncio
import csv
import json
import math
import os
import platform
import sys
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from functools import partial
from typing import Callable, Optional

from aiomoqt.client import MOQTClient
from aiomoqt.server import MOQTServer
from aiomoqt.media.analytics import report_interval_ms
from aiomoqt.session_analytics import REPORT_INTERVAL_S
from aiomoqt.track import SubscribedTrack
from aiomoqt.types import FilterType, MOQTMessageType, ObjectStatus
from aiomoqt.utils import cli as _cli
from aiomoqt.utils import join_burst as _burst
from aiomoqt.utils.certs import (REPO_CERTS_DIR, ensure_self_signed,
                                 find_cert, find_key)
from aiomoqt.utils.cli import endpoint_url
from aiomoqt.utils.format import fmt_bps, fmt_ms, fmt_ms_signed
from aiomoqt.utils.hostinfo import CPU_FIELDS, cpu_fields, cpu_summary
from aiomoqt.utils.logger import get_logger
from aiomoqt.utils.stats import (CLOCK_OFFSET_MARK, CLOCK_OFFSET_MIN_MS,
                                 KEY_PRUNE_EVERY, KEY_REORDER_SLACK,
                                 note_clock_offset, send_time_us)

# --viewer-session-analytics: what a viewer does with .session/analytics.
VIEWER_ANALYTICS = ("pub", "sub", "both")
ANALYTICS_SUB = ("sub", "both")
ANALYTICS_PUB = ("pub", "both")

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Load config: pinned axes, ramp aggregate bitrate
# ---------------------------------------------------------------------------

@dataclass
class Scenario:
    object_size: int            # bytes per MoQT object
    subgroups: int              # parallel subgroup streams (P)
    start_mbps: float           # initial aggregate commanded bitrate
    step_mbps: float            # controller ramp step
    max_mbps: float             # cap
    interval_s: float           # controller tick period
    settle_s: float             # hold last stable before stopping

    def aggregate_ops(self, mbps: float) -> float:
        return (mbps * 1e6) / (self.object_size * 8)


# ---------------------------------------------------------------------------
# Sample / shared state
# ---------------------------------------------------------------------------

@dataclass
class Sample:
    """Subscriber-observed metrics over the current rolling window."""
    t: float
    target_mbps: float       # what the controller is asking for
    rx_rate_ops: float          # objects/sec arriving at subscriber
    rx_bitrate_mbps: float      # equivalent bitrate
    mean_ms: float
    p90_ms: float
    loss_pct: float
    jitter_ms: float
    latency_known: bool = True


@dataclass
class Signal:
    """Mode-agnostic observation passed from actuator to controller.

    All the pieces the controller needs to decide 'ramp / hold /
    back-off' without knowing whether the load axis is Mbps or
    subscriber count. target/tx/rx_mbps fields are for logging only —
    the controller uses latency + loss + shortfall for decisions.
    """
    t: float
    # Controller scalar — unit matches the actuator (Mbps in bw, count in subs).
    # Used by the controller's ramp/back-off decisions.
    level: float
    latency_mean_ms: float
    latency_p90_ms: float
    loss_pct: float
    shortfall: bool
    # Logging-only fields (Mbps for uniform display):
    target_mbps: float      # controller's ask
    tx_mbps: float          # publisher-side measured (delta bytes / s)
    # subscriber-side rx (sum across active subs in subs-mode):
    rx_mbps: float
    # RFC 3550 jitter — exponential smooth of inter-arrival deviation.
    jitter_ms: float = 0.0
    # Liveness — meaningful in subs-mode; BWActuator fills defaults.
    target_subs: int = 1    # count the actuator is trying to maintain
    active_subs: int = 1    # subs currently subscribed
    delivering_subs: int = 1  # subscribed subs receiving their rate
    failed_subs: int = 0    # new subscribe/reset failures in this interval
    health: str = "ok"      # "ok" | "degraded" | "failing"
    # aiopquic SPSC TX ring depth (bytes queued in the publisher's
    # send rings, summed across streams). Sustained growth means
    # picoquic's worker isn't draining fast enough for the commanded
    # rate — bytes accumulate in our ring instead of going on the wire.
    tx_ring_depth_bytes: int = 0
    tx_ring_depth_max_bytes: int = 0
    tx_ring_streams: int = 0
    # False when no latency sample arrived: shown as n/a, not 0.
    latency_known: bool = True
    # subs-mode: worst p90 of each worker's last report. latency_p90_ms is
    # the worst across the tick, the figure the controller acts on.
    latest_p90_ms: Optional[float] = None
    # subs-mode: slots whose last subscribe the relay refused.
    refusing_subs: int = 0
    # subs-mode: slots not delivering because they lost an object in the
    # keep window, or their p90 is over the threshold.
    lossy_subs: int = 0
    late_subs: int = 0
    # subs-mode: slots with a continuous track that stopped advancing.
    starved_subs: int = 0
    # subs-mode: session analytics reports/s the viewers received and
    # served; None when not asked for.
    reports_rx_per_s: Optional[float] = None
    reports_served_per_s: Optional[float] = None
    # subs-mode, --delivery-timeout: worst share of objects shed, which
    # loss_pct then leaves out; None without one.
    shed_pct: Optional[float] = None
    # subs-mode: viewers idle on their sessions (the relay ended or refused
    # their subscription), those of them re-addable now, and since the
    # start: subscriptions the relay ended, SUBSCRIBEs it refused, re-adds.
    idle_subs: int = 0
    idle_ready: int = 0
    ended_total: int = 0
    refused_total: int = 0
    readds_total: int = 0


@dataclass
class BenchState:
    """Shared state between loader, subscriber, and controller tasks.

    Single-writer rule per field:
      rate_ops       — writer: controller
      latest/history — writer: subscriber snapshot loop
      stop/ceiling_* — writer: main or controller
    """
    rate_ops: float = 0.0           # aggregate objects/sec commanded
    target_mbps: float = 0.0        # mirror of rate_ops in Mbps
    tx_rate_mbps: float = 0.0       # writer: publisher (rolling tx rate)
    latest: Optional[Sample] = None
    history: deque = field(default_factory=lambda: deque(maxlen=64))
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    ceiling_reason: Optional[str] = None
    received_data: bool = False
    failed: bool = False


# ---------------------------------------------------------------------------
# Subscriber-side rolling-window stats
# ---------------------------------------------------------------------------

class LiveStats:
    """Rolling-window metrics collector. One instance per bench run."""

    def __init__(self, object_size: int, window_s: float = 5.0):
        self.object_size = object_size
        self.window_s = window_s
        # Each event: (monotonic_t, bytes, latency_ms_or_None, lost),
        # lost = objects found missing when this one arrived.
        self._events: deque = deque()
        # Loss tracking per (group_id, subgroup_id), for groups within
        # the stats key horizon. Auto-detect stride so multi-subgroup
        # streams (PublishedTrack strides object IDs by num_subgroups
        # per subgroup) aren't falsely reported as loss.
        self._last_seen: dict = {}
        self._stride: dict = {}
        self._newest_gid = -1
        self._prune_at = 0
        self._key_floor = -1
        # Jitter (RFC 3550)
        self._last_recv_ms = 0
        self._last_send_ms = 0
        self._jitter = 0.0
        # Shared with the SubscribedTrack; see utils.timing.
        self.timing = None

    def on_object(self, msg, size_bytes, recv_time_us,
                  group_id=None, subgroup_id=None):
        """Timestamps are microseconds since epoch on the wire;
        latency stats are float ms (sub-millisecond resolution)."""
        t = time.monotonic()

        # Skip status (non-NORMAL) objects
        is_status = (hasattr(msg, 'status')
                     and getattr(msg, 'status', ObjectStatus.NORMAL)
                     != ObjectStatus.NORMAL)

        send_us = send_time_us(getattr(msg, 'extensions', None), self.timing,
                               getattr(msg, 'group_id', group_id),
                               getattr(msg, 'object_id', None))
        latency = None
        if send_us is not None:
            raw_us = recv_time_us - send_us
            if raw_us < 0:
                note_clock_offset(raw_us / 1000.0)
            # Accept up to 10 minutes (under-load latency can exceed
            # 60s); reject negatives and varint-garbage outliers.
            if -1_000_000 <= raw_us <= 600_000_000:
                latency = raw_us / 1000.0  # float ms
                if self._last_recv_ms and self._last_send_ms:
                    d = abs((recv_time_us - self._last_recv_ms)
                            - (send_us - self._last_send_ms)) / 1000.0
                    self._jitter += (d - self._jitter) / 16.0
                self._last_recv_ms = recv_time_us
                self._last_send_ms = send_us

        lost = 0
        gid = getattr(msg, 'group_id', group_id)
        # Groups below the pruned floor stay counted but get no loss keys.
        if not is_status and (gid is None or gid >= self._key_floor):
            sid = subgroup_id if subgroup_id is not None else 0
            oid = msg.object_id
            key = (gid, sid)
            last = self._last_seen.get(key)
            if last is None:
                # First object seen on this (group, subgroup)
                self._last_seen[key] = oid
                if gid is not None and gid > self._newest_gid:
                    self._newest_gid = gid
                    if gid >= self._prune_at:
                        self._prune(gid - KEY_REORDER_SLACK)
                        self._prune_at = gid + KEY_PRUNE_EVERY
            else:
                stride = self._stride.get(key)
                if stride is None and oid > last:
                    # Auto-detect stride from second object
                    stride = oid - last
                    self._stride[key] = stride
                if stride is not None and stride > 0 and oid > last + stride:
                    # Objects missing on this subgroup's stride
                    lost = (oid - last - stride) // stride
                if oid > last:
                    self._last_seen[key] = oid
                # else: reorder/duplicate within this subgroup — ignore

        self._events.append((t, size_bytes, latency, lost))
        cutoff = t - self.window_s
        while self._events and self._events[0][0] < cutoff:
            self._events.popleft()

    def _prune(self, floor: int) -> None:
        self._key_floor = max(self._key_floor, floor)
        for d in (self._last_seen, self._stride):
            for k in [k for k in d if k[0] is not None and k[0] < floor]:
                del d[k]

    def sample(self, target_mbps: float) -> Sample:
        t = time.monotonic()
        cutoff = t - self.window_s
        while self._events and self._events[0][0] < cutoff:
            self._events.popleft()
        if not self._events:
            return Sample(t=t, target_mbps=target_mbps,
                          rx_rate_ops=0.0, rx_bitrate_mbps=0.0,
                          mean_ms=0.0, p90_ms=0.0,
                          loss_pct=0.0, jitter_ms=self._jitter,
                          latency_known=False)

        # Through now, so silence after the last arrival lowers the rate.
        window_t = max(0.01, t - max(self._events[0][0], cutoff))
        n = len(self._events)
        total_bytes = sum(e[1] for e in self._events)
        lats = sorted(e[2] for e in self._events if e[2] is not None)
        mean = sum(lats) / len(lats) if lats else 0.0
        p90 = lats[min(int(len(lats) * 0.90), len(lats) - 1)] if lats else 0.0

        lost = sum(e[3] for e in self._events)
        loss_pct = 100.0 * lost / (n + lost) if n + lost else 0.0

        return Sample(
            t=t,
            target_mbps=target_mbps,
            rx_rate_ops=n / window_t,
            rx_bitrate_mbps=(total_bytes * 8) / (window_t * 1e6),
            mean_ms=mean,
            p90_ms=p90,
            loss_pct=loss_pct,
            jitter_ms=self._jitter,
            latency_known=bool(lats),
        )


# ---------------------------------------------------------------------------
# LoadActuator: the "how do we apply a load level" abstraction
# ---------------------------------------------------------------------------

def _overlap_bytes(window, lo: float, hi: float) -> float:
    """Bytes of (t, bytes, dt) reports, each prorated by the share of its
    interval [t - dt, t] inside [lo, hi]; dt 0 counts whole."""
    total = 0.0
    for t, b, dt in window:
        if dt > 0:
            total += b * max(0.0, min(t, hi) - max(t - dt, lo)) / dt
        else:
            total += b
    return total


class BWActuator:
    """Actuator for bandwidth-ramp mode.

    Loopback (no URL, no --mp): publisher + subscriber tasks share the
    main asyncio loop; rate is mutated by writing self.state.rate_ops
    which the in-process publisher polls. Stats from the in-process
    LiveStats.

    Relay URL or --mp loopback: publisher and subscriber each run in
    their own multiprocessing.Process. Rate flows pub-ward via a
    rate_queue; stats flow back via events_queue. Latency is the one
    subscriber's own windowed p90 from its latest snapshot.
    """
    unit = "Mbps"

    def __init__(self, state: 'BenchState', stats: LiveStats,
                 scenario: Scenario,
                 shortfall_ratio: float = 0.85,
                 mp_pub_proc=None, mp_sub_proc=None,
                 mp_rate_queue=None, mp_events_queue=None,
                 mp_stop_event=None):
        self.state = state
        self.stats = stats          # used in loopback mode only
        self.scenario = scenario
        self.shortfall_ratio = shortfall_ratio
        self.min_level = scenario.start_mbps
        self.max_level = scenario.max_mbps
        self.step_floor = 0.5
        self.initial_step = scenario.step_mbps
        self.initial_level = scenario.start_mbps
        # multiprocess plumbing (None in loopback mode)
        self._pub_proc = mp_pub_proc
        self._sub_proc = mp_sub_proc
        self._rate_q = mp_rate_queue
        self._events_q = mp_events_queue
        self._stop_ev = mp_stop_event
        # rolling stats aggregated from sub-worker events
        self._mp_rx_window = []   # (t, rx_bytes, dt)
        # The one subscriber worker's latest windowed latency (its
        # TrackStats window matches _mp_window_s): (n, mean, p90).
        self._mp_lat = (0, 0.0, 0.0)
        self._mp_total_lost = 0
        self._mp_total_objs = 0
        self._mp_window_s = 5.0
        # Measurement start: the first apply(). Rates divide by the time
        # actually covered, never more than the window.
        self._mp_t0: Optional[float] = None
        # publisher rates from pub_stats events.
        # tx_bytes  = bytes the publisher queued via send_stream_data.
        # wire_bytes = bytes picoquic actually placed on the wire
        #              (slow-start + cwnd ground truth).
        self._mp_tx_window = []     # (t, tx_bytes)
        self._mp_wire_window = []   # (t, wire_bytes)
        # Latest snapshot of aiopquic SPSC TX ring depth (bytes
        # queued in the per-stream send rings, summed across streams).
        # Sustained growth = picoquic worker can't drain fast enough
        # for the commanded rate; this is the cleanest "memory bloat"
        # signal we have on the publisher side.
        self._mp_tx_ring_depth = 0
        self._mp_tx_ring_depth_max = 0
        self._mp_tx_ring_streams = 0
        # Per-sub-id latest jitter; aggregate = mean across active
        # subs so multi-sub mode reports avg-of-subs not last-of-subs.
        self._mp_jitter_per_sub: dict[int, float] = {}

    @property
    def is_mp(self) -> bool:
        return self._rate_q is not None

    async def apply(self, level: float) -> None:
        self.state.target_mbps = level
        rate_ops = self.scenario.aggregate_ops(level)
        self.state.rate_ops = rate_ops
        if self._mp_t0 is None:
            self._mp_t0 = time.monotonic()
        if self.is_mp:
            try:
                self._rate_q.put_nowait({'rate_ops': rate_ops})
            except Exception:
                pass

    def _drain_events(self) -> None:
        """Pull every available event from the worker events queue
        and update rolling windows. Called from observe()."""
        from queue import Empty
        while True:
            try:
                ev = self._events_q.get_nowait()
            except Empty:
                break
            kind = ev.get('kind')
            t = ev.get('t', time.monotonic())
            if kind == 'pub_stats':
                self._mp_tx_window.append((t, ev.get('tx_bytes', 0)))
                self._mp_wire_window.append((t, ev.get('wire_bytes', 0)))
                self._mp_tx_ring_depth = ev.get(
                    'tx_ring_depth_bytes', 0)
                self._mp_tx_ring_depth_max = ev.get(
                    'tx_ring_depth_max_bytes', 0)
                self._mp_tx_ring_streams = ev.get(
                    'tx_ring_streams', 0)
            elif kind == 'stats':
                self._mp_rx_window.append(
                    (t, ev.get('rx_bytes', 0), ev.get('dt', 0.0)))
                self._mp_lat = (ev.get('lat_n', 0),
                                ev.get('lat_mean_ms', 0.0),
                                ev.get('lat_p90_ms', 0.0))
                self._mp_total_objs += ev.get('rx_objs', 0)
                self._mp_total_lost += ev.get('iv_lost', 0)
                # Per-sub-id smoothed jitter; aggregate is averaged
                # across active subs in observe().
                jit = ev.get('jitter_ms')
                if jit is not None:
                    sid = ev.get('sub_id', 0)
                    self._mp_jitter_per_sub[sid] = jit
            # health events: no-op for stats; logged elsewhere.
        # Trim windows.
        cutoff = time.monotonic() - self._mp_window_s
        self._mp_rx_window = [e for e in self._mp_rx_window if e[0] >= cutoff]
        self._mp_tx_window = [
            (t, b) for (t, b) in self._mp_tx_window if t >= cutoff
        ]
        self._mp_wire_window = [
            (t, b) for (t, b) in self._mp_wire_window if t >= cutoff
        ]

    async def observe(self) -> Signal:
        if not self.is_mp:
            sample = self.stats.sample(
                target_mbps=self.state.target_mbps)
            shortfall = (sample.target_mbps > 0
                         and sample.rx_bitrate_mbps
                         < self.shortfall_ratio * sample.target_mbps)
            return Signal(
                t=sample.t,
                level=sample.target_mbps,
                latency_mean_ms=sample.mean_ms,
                latency_p90_ms=sample.p90_ms,
                loss_pct=sample.loss_pct,
                shortfall=shortfall,
                target_mbps=sample.target_mbps,
                tx_mbps=self.state.tx_rate_mbps,
                rx_mbps=sample.rx_bitrate_mbps,
                jitter_ms=sample.jitter_ms,
                latency_known=sample.latency_known,
            )
        # Multiprocess path
        self._drain_events()
        t = time.monotonic()
        lat_n, mean, p90 = self._mp_lat
        # tx column reports wire-bytes (picoquic ground truth); falls
        # back to queued bytes if the wire counter isn't available.
        wire_bytes = sum(b for (_, b) in self._mp_wire_window)
        if wire_bytes > 0:
            tx_bytes = wire_bytes
        else:
            tx_bytes = sum(b for (_, b) in self._mp_tx_window)
        covered = (t - self._mp_t0 if self._mp_t0 is not None
                   else self._mp_window_s)
        win = max(0.5, min(self._mp_window_s, covered))
        # Ends at the newest report: data after it is not reported yet.
        rx_end = max((e[0] for e in self._mp_rx_window), default=t)
        rx_bytes = _overlap_bytes(self._mp_rx_window, rx_end - win, rx_end)
        rx_mbps = (rx_bytes * 8) / (win * 1e6)
        tx_mbps = (tx_bytes * 8) / (win * 1e6)
        seen = self._mp_total_objs + self._mp_total_lost
        loss_pct = 100.0 * self._mp_total_lost / seen if seen else 0.0
        shortfall = (self.state.target_mbps > 0
                     and rx_mbps
                     < self.shortfall_ratio * self.state.target_mbps)
        # avg jitter across active subs (BW mode = 1 sub; subs mode = N).
        jitter_ms = (sum(self._mp_jitter_per_sub.values())
                     / len(self._mp_jitter_per_sub)
                     if self._mp_jitter_per_sub else 0.0)
        return Signal(
            t=t,
            level=self.state.target_mbps,
            latency_mean_ms=mean,
            latency_p90_ms=p90,
            loss_pct=loss_pct,
            shortfall=shortfall,
            target_mbps=self.state.target_mbps,
            tx_mbps=tx_mbps,
            rx_mbps=rx_mbps,
            jitter_ms=jitter_ms,
            tx_ring_depth_bytes=self._mp_tx_ring_depth,
            tx_ring_depth_max_bytes=self._mp_tx_ring_depth_max,
            tx_ring_streams=self._mp_tx_ring_streams,
            latency_known=lat_n > 0,
        )

    async def shutdown(self) -> None:
        if not self.is_mp:
            return
        try:
            self._stop_ev.set()
        except Exception:
            pass
        for proc in (self._pub_proc, self._sub_proc):
            if proc is None:
                continue
            try:
                proc.join(timeout=2.0)
                if proc.is_alive():
                    proc.terminate()
                    proc.join(timeout=1.0)
            except Exception:
                pass


def _hold_label(sig: Signal, default: str) -> str:
    """A shortfall hold, named by its cause when the slots report one."""
    if sig.refusing_subs:
        return "hold (relay refusing)"
    if sig.lossy_subs:
        return "hold (subs losing objects)"
    if sig.late_subs:
        return "hold (subs over threshold)"
    if sig.starved_subs:
        return "hold (subs missing a track)"
    return default


def _apportion(b: int, counts: dict, capped: bool = True) -> dict:
    """Split b over counts in proportion (largest remainder); capped, at
    most each count and their total."""
    total = sum(counts.values())
    if capped:
        b = min(b, total)
    if b <= 0 or total <= 0:
        return {}
    exact = {k: b * c / total for k, c in counts.items()}
    out = {k: int(x) for k, x in exact.items()}
    for k in sorted(counts, key=lambda k: exact[k] - out[k],
                    reverse=True)[:b - sum(out.values())]:
        out[k] += 1
    return out


# --step-subs auto. A worker's Python thread spends about OBJECT_COST_US per
# object plus PACKET_COST_US per packet of it; workers are sized for
# CPU_TARGET_SHARE of a core on that thread, where delay is still flat, and
# one at over CPU_WARN_SHARE for CPU_WARN_REPORTS reports running is warned of.
OBJECT_COST_US = 45.0
PACKET_COST_US = 3.3
PACKET_PAYLOAD_B = 1200
CPU_TARGET_SHARE = 0.5
CPU_WARN_SHARE = 0.8
CPU_WARN_REPORTS = 5
# Seconds a probe worker gets past its startup grace to report its share.
PROBE_WAIT_S = 10.0


def step_subs_estimate(obj_rate: float, mean_bytes: float, max_subs: int,
                       side_tracks: tuple = ()) -> int:
    """Subscribers whose objects take CPU_TARGET_SHARE of a core on one
    worker's Python thread, 1 to max_subs: each gets obj_rate objects/s of
    mean_bytes, and side_tracks' (name, bytes, objects/s, ...) besides."""
    us_per_s = sum(
        rate * (OBJECT_COST_US + PACKET_COST_US * math.ceil(size / PACKET_PAYLOAD_B))
        for size, rate in [(mean_bytes, obj_rate),
                           *((t[1], t[2]) for t in side_tracks)])
    if us_per_s <= 0:
        return max(1, max_subs)
    return max(1, min(max_subs, int(CPU_TARGET_SHARE * 1e6 // us_per_s)))


def usable_cpus() -> int:
    """CPUs this process may run on."""
    try:
        return len(os.sched_getaffinity(0))
    except AttributeError:
        return os.cpu_count() or 1


def bound_step_subs(k: int, max_subs: int, cpus: int) -> tuple:
    """(size, host_limited): k as a multiple of 10 from 50 up, then large
    enough that max_subs fit in cpus workers, and at most max_subs.
    host_limited: the worker count raised it."""
    if k >= 50:
        k = (k + 5) // 10 * 10
    floor = math.ceil(max_subs / max(1, cpus))
    k = max(1, k)
    return max(1, min(max_subs, max(k, floor))), floor > k


def step_subs_from_probe(subs: float, share: float, max_subs: int,
                         cpus: int) -> tuple:
    """bound_step_subs() of the size that takes CPU_TARGET_SHARE of a core,
    given that subs subscribers took share of one."""
    return bound_step_subs(round(subs * CPU_TARGET_SHARE / share), max_subs, cpus)


@dataclass
class StepSubsChoice:
    """What --step-subs auto chose: the size, the probe's subscribers and
    Python-thread share of a core (None: unusable, so the size is the
    estimate), and whether the host's CPU count raised the size."""
    size: int
    probe_subs: int
    share: Optional[float]
    host_limited: bool

    def text(self) -> str:
        how = (f"a probe worker of {self.probe_subs} used {self.share:.2f} of a core"
               if self.share is not None else
               f"the estimate, a probe worker of {self.probe_subs} gave no usable "
               f"CPU share")
        limit = ("; the host is the limit: no more workers than its CPUs"
                 if self.host_limited else "")
        return f"{self.size} per worker, chosen automatically: {how}{limit}"


def _delivering(batch: dict) -> int:
    """A batch's slots receiving their rate; 'active' from a worker
    that does not judge delivery."""
    return int(batch.get('delivering', batch.get('active', 0)))


class SubsActuator:
    """Actuator for subscriber-ramp mode.

    level == targeted count of live subscribers. Subs are hosted in
    BATCHES: each worker process runs K = --step-subs subscriptions and
    self-heals individual drops internally, so the relay still sees one
    QUIC connection per sub without one OS process per sub. apply(level)
    spawns/terminates whole workers to reach ceil(level / K). A task
    reads batch_stats events as they arrive; observe() aggregates:

      rx_mbps         = sum of per-worker rates over the tick (rx_bytes / dt)
      latency         = worst slot p90 across mature workers and the tick
      loss_pct        = max per-batch loss_pct
      active_subs     = subscribed slots
      delivering_subs = subscribed slots receiving >= half their rate
                        over the keep window (judged in the worker)
      shortfall       = for 2+ reports, mature delivering slots short of
                        the mature target, or rx_mbps under
                        shortfall_ratio x delivering_subs x per_sub_mbps;
                        or any failed_subs
      failed_subs     = subs lost to reaped (dead/silent) workers since
                        the last observe()
      reports_*_per_s = session analytics reports the viewers received
                        and served, per second over the tick

    Each worker is GIL-isolated. The publisher runs in its own process
    (spawned by the subs-mode entrypoint) so its event loop is never
    starved by the controller's batch-stats drain.
    """
    unit = "subs"
    DRAIN_INTERVAL_S = 0.1
    STALE_REPORT_S = 5.0

    def __init__(self, relay_url: str,
                 namespace: str, trackname: str,
                 draft, insecure: bool, force_quic: bool,
                 min_subs: int, max_subs: int,
                 start_subs: int, step_subs: int,
                 object_size: int, per_sub_mbps: float,
                 side_tracks: tuple = (),
                 sub_filter: FilterType = FilterType.LATEST_OBJECT,
                 interval_s: float = 5.0,
                 stagger: float = 0.1,
                 shortfall_ratio: float = 0.85,
                 transport_options: Optional[dict] = None,
                 slot_latency_ms: float = 0.0,
                 join_burst: bool = False,
                 watchers: float = 0.25,
                 join_sizes: tuple = (),
                 join_cached: bool = False,
                 sparse_tracks: tuple = (),
                 lat_min_us: Optional[int] = None,
                 session_analytics: Optional[str] = None,
                 session_analytics_interval: float = REPORT_INTERVAL_S,
                 delivery_timeout_ms: int = 0):
        if not stagger >= 0:
            raise ValueError(f"stagger must be 0 or more, not {stagger}")
        # probe_step_subs(): its choice, its samples while it runs, and its
        # workers, whose late reports are dropped.
        self.auto_step: Optional[StepSubsChoice] = None
        self._probe: Optional[list] = None
        self._probe_wids: set = set()
        # Per worker, reports running over CPU_WARN_SHARE; those warned of.
        self._cpu_over: dict = {}
        self.cpu_warned: set = set()
        # Viewers' delivery timeout in ms (0 = none).
        self.delivery_timeout_ms = delivery_timeout_ms
        # Viewers' `.session/analytics`: None, or one of VIEWER_ANALYTICS;
        # served every session_analytics_interval at least.
        self.session_analytics = session_analytics
        self.session_analytics_interval = session_analytics_interval
        # Tracks exempt from the per-track progress check (catalogs).
        self.sparse_tracks = tuple(sparse_tracks)
        # Most negative latency a slot keeps (us); None = TrackStats' own.
        self.lat_min_us = lat_min_us
        # Workers get a shared trial Array (start time, joiners, window); see
        # start_trial() and start_rate_trial(). They judge health on watchers
        # once one starts.
        self.join_burst = join_burst
        self.watchers = watchers
        self._trial_arrays: dict = {}
        self._trial: Optional[dict] = None
        # Per worker a shared Array (re-adds granted, when the latest grant
        # starts); when the last re-add granted is due (see readd()).
        self._readd_arrays: dict = {}
        self._readd_free_at = 0.0
        # Measured bursts: joiner processes beside an audience that only watches.
        self.join_sizes = tuple(join_sizes)
        self.join_cached = join_cached
        self._joiners: dict = {}    # worker_id -> (Process, stop_event, Array)
        self._burst: Optional[_burst.BurstResult] = None
        # A slot with p90 over this stops counting as delivering; 0 = off.
        self.slot_latency_ms = slot_latency_ms
        self.relay_url = relay_url
        self.namespace = namespace
        self.trackname = trackname
        self.draft = draft
        self.insecure = insecure
        self.force_quic = force_quic
        self.min_level = float(min_subs)
        self.max_level = float(max_subs)
        self.initial_level = float(start_subs)
        self.object_size = object_size
        self.per_sub_mbps = per_sub_mbps
        self.side_tracks = side_tracks
        self.sub_filter = sub_filter
        self.interval_s = interval_s
        # Seconds between consecutive handshakes in a spawn batch —
        # decoupled from interval_s so handshake spacing is tunable
        # without changing the report cadence.
        self.stagger = stagger
        self.shortfall_ratio = shortfall_ratio
        # One window for "delivering" (judged in the worker), "active"
        # and "kept" (not reaped); floored so jitter doesn't reap.
        self.keep_window = max(3.0, 1.5 * interval_s)
        self.transport_options = dict(transport_options or {})
        self._workers: dict = {}    # worker_id -> (Process, stop_event)
        self._sizes: dict = {}      # worker_id -> subscribers it hosts
        # Whether a level may end in a tail worker of fewer than K subs.
        self.partial_groups = False
        self.set_step_subs(step_subs)

        from aiomoqt.utils.workers import MP_CTX as mp
        self._mp = mp
        self._events_q = mp.Queue(maxsize=10000)
        # Starved workers told to stop, terminated if still up next observe.
        self._reaping: list = []
        self._next_worker_id = 0
        # Targeted setpoint, in SUBS — the count the controller aims for.
        # Distinct from hosted capacity (workers x K): reaping a dead
        # worker drops live subs but NOT the setpoint, so the next
        # apply() respawns. observe() reports against this, not the live
        # count, so a lost worker never silently lowers the target.
        self._targeted = float(start_subs)
        # Per-worker latest batch_stats event:
        self._latest_batch: dict = {}
        # Per-worker totals since the last observe(): rx_bytes, dt, p90.
        self._tick: dict = {}
        self._drain_task: Optional[asyncio.Task] = None
        self._oldest_report_s = 0.0
        # Per-worker refused subscribes, kept after a worker is reaped.
        self._refused: dict = {}
        self.refused_reason = None
        # Per-worker objects received and lost, kept the same way.
        self._objs: dict = {}
        self._lost: dict = {}
        # Per-worker (shed objects, groups, streams) and (subscriptions the
        # relay ended, re-adds, redials), kept the same way.
        self._shed: dict = {}
        self._viewers: dict = {}
        self.ended_reason = None
        # Lifecycle counters for summary + shortfall detection:
        self._subscribed_ever: set = set()
        self._failed_window = 0     # resets each observe()
        self._last_batch_t: dict = {}    # last batch_stats time per worker
        self._last_bytes_t: dict = {}    # last batch rx_bytes>0 per worker
        self._spawned_t: dict = {}       # spawn time per worker (grace)
        self._shortfall_streak = 0
        self._t_last_observe = time.monotonic()

    def set_step_subs(self, step_subs: int) -> None:
        """Set K, the subscribers every worker hosts, and what follows from
        it; only while no worker runs."""
        if not step_subs >= 1:
            raise ValueError(f"step_subs must be 1 or more, not {step_subs}")
        if self._workers:
            raise ValueError("step_subs cannot change while workers run")
        # A group (one worker) hosts K = step_subs self-healing subs and
        # can't be resized after spawn, so the smallest meaningful change
        # in load is ONE GROUP. Probing/ramping by less than a group is a
        # no-op until the targeted count crosses a K-boundary (apply()
        # spawns workers by ceil(target / K)). Floor the step at the group
        # size so every probe adds a whole worker that then ramps its K
        # slots up — the worker-granular form of "trend up to --step-subs".
        self.step_floor = float(max(1, int(step_subs)))
        self.initial_step = float(step_subs)
        # Each worker process hosts a BATCH of subscriptions and
        # self-heals individual drops internally. --step-subs doubles as
        # the batch size K: one worker == one group of K subs, so the
        # controller adding a group per interval spawns one worker.
        self.batch_size = int(step_subs)
        # Startup grace is a FIXED floor, not interval-scaled: QUIC
        # handshake + SUBSCRIBE is a ~constant cost (and a batch opens K
        # of them staggered), so a small --interval must not reap a
        # worker before it can come online.
        self._startup_grace = max(8.0, self.keep_window
                                  + self.batch_size * self.stagger)

    async def probe_step_subs(self, k0: int, cpus: int,
                              wait_s: float = PROBE_WAIT_S) -> StepSubsChoice:
        """Choose K before the ramp: run one worker of k0 subscribers until
        two of its reports past the startup grace show subscribers
        delivering, stop it, and set the size step_subs_from_probe() gives
        for its Python-thread share. Without those reports within wait_s
        of the grace, or with no CPU in them, K is bound_step_subs(k0)."""
        self.set_step_subs(k0)
        self._probe = []
        try:
            await self.apply(k0)
            deadline = time.monotonic() + self._startup_grace + wait_s
            while (len(self._probe) < 2 and time.monotonic() < deadline
                   and all(p.is_alive() for p, _ in self._workers.values())):
                await asyncio.sleep(self.DRAIN_INTERVAL_S)
                self._ensure_draining()
        finally:
            samples, self._probe = self._probe, None
            self._probe_wids = set(self._workers)
            await self.drop_all()
            # The probe's subscribers are not the run's.
            for seen in (self._objs, self._lost, self._shed, self._viewers,
                         self._refused, self._tick, self._subscribed_ever):
                seen.clear()
            self._oldest_report_s = 0.0
            self._targeted = self.initial_level
        share = sum(s for s, _ in samples) / len(samples) if samples else 0.0
        subs = sum(n for _, n in samples) / len(samples) if samples else 0.0
        if len(samples) >= 2 and math.isfinite(share) and share > 0:
            size, host = step_subs_from_probe(subs, share, int(self.max_level), cpus)
            choice = StepSubsChoice(size, round(subs), share, host)
        else:
            size, host = bound_step_subs(k0, int(self.max_level), cpus)
            choice = StepSubsChoice(size, k0, None, host)
            logger.warning(
                "BENCH: step-subs auto falls back to the estimate, size=%d: "
                "the probe worker reported no usable CPU share within %.0f s",
                size, self._startup_grace + wait_s)
        self.set_step_subs(choice.size)
        self.auto_step = choice
        return choice

    def _note_cpu(self, wid: int, msg: dict, now: float) -> None:
        """Take a report's Python-thread share of a core: a probe sample, or
        a count toward the one warning a worker gets."""
        share = msg['cpu_s'] / max(msg.get('dt', 1.0), 1e-3)
        if self._probe is not None:
            subs = _delivering(msg)
            if subs > 0 and now - self._spawned_t.get(wid, now) >= self._startup_grace:
                self._probe.append((share, subs))
            return
        over = self._cpu_over.get(wid, 0) + 1 if share > CPU_WARN_SHARE else 0
        self._cpu_over[wid] = over
        if over >= CPU_WARN_REPORTS and wid not in self.cpu_warned:
            self.cpu_warned.add(wid)
            logger.warning(
                "BENCH: worker %s Python thread at %.2f of a core for %d reports, "
                "its figures may run late: subs=%d, use a smaller --step-subs",
                wid, share, over, self.batch_size)

    def _reap_dead(self) -> int:
        """Remove workers whose process died or whose batch stats went
        silent, so apply() respawns replacements. Individual sub drops
        are self-healed inside the worker; only a dead/silent worker
        process reaches here. Without this a lost worker pins active <
        targeted forever and the controller holds on permanent
        shortfall."""
        now = time.monotonic()
        dead = []
        for wid, (p, _ev) in self._workers.items():
            if not p.is_alive():
                dead.append(wid)
                continue
            t = self._last_batch_t.get(wid)
            if t is not None and now - t > 15.0:
                dead.append(wid)
        for wid in dead:
            self._kill_worker(wid)
        return len(dead)

    def _drain_events(self) -> None:
        """Read the reports queued now. mp.Queue reads Empty whenever its
        pipe is momentarily dry, so one pass takes about a pipe-full however
        many wait; _drain_loop repeats it to keep up with many workers."""
        from queue import Empty
        while True:
            try:
                msg = self._events_q.get_nowait()
            except Empty:
                return
            if msg.get('kind') in ('burst_watch', 'burst_joins'):
                if self._burst is not None:
                    self._burst.take(msg)
                continue
            if msg.get('kind') != 'batch_stats':
                continue
            wid = msg.get('worker_id')
            if wid in self._probe_wids:
                continue
            now = time.monotonic()
            self._latest_batch[wid] = msg
            self._last_batch_t[wid] = now
            if msg.get('rx_bytes', 0) > 0:
                self._last_bytes_t[wid] = now
            if msg.get('active', 0) > 0:
                self._subscribed_ever.add(wid)
            if msg.get('refused', 0) > 0:
                self._refused[wid] = msg['refused']
                self.refused_reason = msg.get('refused_reason')
            self._objs[wid] = msg.get('total_objs', 0)
            self._lost[wid] = msg.get('loss', 0)
            self._shed[wid] = (msg.get('shed', 0), msg.get('shed_groups', 0),
                               msg.get('shed_streams', 0))
            self._viewers[wid] = (msg.get('ended', 0), msg.get('readds', 0),
                                  msg.get('reopened', 0))
            self.ended_reason = msg.get('ended_reason') or self.ended_reason
            if 'cpu_s' in msg:
                self._note_cpu(wid, msg, now)
            tr = self._trial
            if tr is not None:
                t = tr['t']
                for pt, n in msg.get('trial_picked', ()):
                    if pt == t:
                        tr['picked'] += n
                        tr['reported'].add(wid)
                tr['joins'] += [(s, f) for jt, s, f in msg.get('trial_joins', ()) if jt == t]
                tr['failed'] += sum(ft == t for ft in msg.get('trial_failed', ()))
                if t in msg.get('trial_done', ()):
                    tr.setdefault('done', set()).add(wid)
            self._oldest_report_s = max(self._oldest_report_s,
                                        now - msg.get('t', now))
            tick = self._tick.setdefault(
                wid, {'rx_bytes': 0, 'dt': 0.0, 'p90': None,
                      'reports_rx': 0, 'reports_served': 0})
            tick['rx_bytes'] += msg.get('rx_bytes', 0)
            tick['dt'] += msg.get('dt', 1.0)
            tick['reports_rx'] += msg.get('reports_rx', 0)
            tick['reports_served'] += msg.get('reports_served', 0)
            if (msg.get('lat_n', 0) > 0 and now - self._spawned_t.get(wid, now)
                    >= self._startup_grace):
                p90 = msg['lat_p90_ms']
                tick['p90'] = p90 if tick['p90'] is None else max(tick['p90'], p90)

    @property
    def refused_total(self) -> int:
        return sum(self._refused.values())

    @property
    def lost_total(self) -> tuple:
        """Objects (lost, received) over the run, whole groups included;
        with a delivery timeout, shed ones are in shed_total instead."""
        return sum(self._lost.values()), sum(self._objs.values())

    @property
    def shed_total(self) -> tuple:
        """(objects, whole groups, streams) the viewers' delivery timeout
        dropped over the run."""
        return tuple(sum(v) for v in zip((0, 0, 0), *self._shed.values()))

    @property
    def viewer_total(self) -> tuple:
        """(subscriptions the relay ended, re-adds, redials after a lost
        session) over the run."""
        return tuple(sum(v) for v in zip((0, 0, 0), *self._viewers.values()))

    def readd(self, n: int) -> int:
        """Grant up to n re-adds of idle viewers past their Retry Interval,
        spread over the workers holding them; the grants are spaced by the
        stagger, after those granted before, so re-adds go no faster than
        the joins did. Returns how many."""
        start = max(time.monotonic(), self._readd_free_at)
        done = 0
        for wid, arr in self._readd_arrays.items():
            if done >= n:
                break
            batch = self._latest_batch.get(wid, {})
            with arr.get_lock():
                pending = max(0, int(arr[0]) - batch.get('readd_used', 0))
                k = min(n - done, batch.get('idle_ready', 0) - pending)
                if k <= 0:
                    continue
                arr[0], arr[1] = arr[0] + k, start + done * self.stagger
            done += k
        self._readd_free_at = start + done * self.stagger
        return done

    async def _drain_loop(self) -> None:
        while True:
            self._drain_events()
            await asyncio.sleep(self.DRAIN_INTERVAL_S)

    def _ensure_draining(self) -> None:
        """Start the drain task; a failure in it surfaces here."""
        if self._drain_task is None:
            self._drain_task = asyncio.create_task(self._drain_loop())
        elif self._drain_task.done():
            self._drain_task.result()

    def _worker_cfg(self, wid: int, size: Optional[int] = None) -> dict:
        return dict(
            worker_id=wid,
            batch_size=size or self.batch_size,
            stagger=self.stagger,
            relay_url=self.relay_url,
            namespace=self.namespace,
            trackname=self.trackname,
            draft=self.draft,
            insecure=self.insecure,
            force_quic=self.force_quic,
            sub_filter=int(self.sub_filter),
            per_sub_mbps=self.per_sub_mbps,
            side_tracks=self.side_tracks,
            keep_window=self.keep_window,
            slot_latency_ms=self.slot_latency_ms,
            sparse_tracks=self.sparse_tracks,
            lat_min_us=self.lat_min_us,
            join_cached=self.join_cached,
            session_analytics=self.session_analytics,
            session_analytics_interval=self.session_analytics_interval,
            delivery_timeout_ms=self.delivery_timeout_ms,
            **self.transport_options,
        )

    def start_joiners(self) -> None:
        """The joiner processes, off the relay until their first burst."""
        from aiomoqt.utils.workers import joiner_batch_worker_entry
        for _ in range(math.ceil(max(self.join_sizes) / self.batch_size)):
            wid = self._next_worker_id
            self._next_worker_id += 1
            stop_ev, trial = self._mp.Event(), self._mp.Array('d', 2)
            p = self._mp.Process(
                target=joiner_batch_worker_entry,
                args=(dict(self._worker_cfg(wid), trial=trial), stop_ev,
                      self._events_q),
                daemon=True,
            )
            p.start()
            self._joiners[wid] = (p, stop_ev, trial)

    async def apply(self, level: float) -> None:
        self._ensure_draining()
        self._reap_dead()
        target = max(int(self.min_level), min(int(self.max_level),
                                              int(round(level))))
        full, tail = self._groups(target)
        self._targeted = float(full * self.batch_size + tail)
        # A worker can't be resized: a tail of another size is replaced.
        for wid in [w for w, n in self._sizes.items()
                    if n != self.batch_size and n != tail]:
            self._kill_worker(wid)
        fulls = [w for w in self._workers
                 if self._sizes.get(w, self.batch_size) == self.batch_size]
        has_tail = len(self._workers) > len(fulls)
        # Spawn-up is BOUNDED to one worker (one group of K) per call:
        # the controller adds a group every interval, so an unbounded
        # respawn can't fire dozens of simultaneous batches at a
        # struggling relay (the death-spiral amplifier). Each worker
        # spaces its own K handshakes internally by the stagger.
        size = (self.batch_size if len(fulls) < full
                else tail if tail and not has_tail else 0)
        if size:
            wid = self._next_worker_id
            self._next_worker_id += 1
            stop_ev = self._mp.Event()
            cfg = self._worker_cfg(wid, size)
            cfg['readd'] = self._readd_arrays[wid] = self._mp.Array('d', 2)
            if self.join_burst:
                cfg['trial'] = self._trial_arrays[wid] = self._mp.Array('d', 3)
                if self.join_sizes:
                    cfg['watch_bursts'] = True
                else:
                    cfg['watchers'] = self.watchers
            from aiomoqt.utils.workers import sub_batch_worker_entry
            p = self._mp.Process(
                target=sub_batch_worker_entry,
                args=(cfg, stop_ev, self._events_q),
                daemon=True,
            )
            p.start()
            self._workers[wid] = (p, stop_ev)
            self._sizes[wid] = size
            self._spawned_t[wid] = time.monotonic()
        for wid in [w for w in self._shed_order() if w in fulls][:max(0, len(fulls) - full)]:
            self._kill_worker(wid)

    def _groups(self, target: int) -> tuple:
        """(full workers, tail subscribers) hosting target. Whole groups
        round up, so the reported target matches what is hosted."""
        k = self.batch_size
        if self.partial_groups:
            return target // k, target % k
        max_workers = max(1, -(-int(self.max_level) // k))
        return max(1, min(max_workers, -(-target // k))), 0

    def _shed_order(self) -> list:
        """Workers in stop order: those still in startup grace, newest first,
        then the rest by their worst subscriber's p90, furthest behind first."""
        now = time.monotonic()

        def key(wid):
            t = self._spawned_t.get(wid, now)
            if now - t < self._startup_grace:
                return (0, -t)
            return (1, -self._latest_batch.get(wid, {}).get('lat_p90_ms', 0.0))
        return sorted(self._workers, key=key)

    async def drop_all(self) -> None:
        """Stop every worker at once so the relay sheds all their state."""
        self._targeted = 0.0
        for _, stop_ev in self._workers.values():
            stop_ev.set()
        for wid in list(self._workers):
            self._kill_worker(wid)

    def _eligible(self) -> dict:
        return {wid: int(self._latest_batch.get(wid, {}).get('eligible', 0))
                for wid in self._trial_arrays}

    @property
    def eligible_total(self) -> int:
        """Joiners a trial could pick, per the workers' last reports."""
        return sum(self._eligible().values())

    def start_trial(self, b: int) -> float:
        """Have b eligible joiners redial at once, spread over the workers in
        proportion to their eligible counts; returns the trial start time."""
        share = _apportion(b, self._eligible())
        t = time.monotonic()
        for wid, arr in self._trial_arrays.items():
            with arr.get_lock():
                arr[0], arr[1], arr[2] = t, share.get(wid, 0), 0.0
        self._trial = {'t': t, 'asked': set(self._trial_arrays), 'reported': set(),
                       'picked': 0, 'joins': [], 'failed': 0}
        return t

    def start_rate_trial(self, rate: float, window_s: float) -> float:
        """Have eligible joiners redial at rate per second for window_s,
        spread over the workers in proportion to their eligible counts;
        returns the trial start time."""
        share = _apportion(round(rate * window_s), self._eligible(), capped=False)
        t = time.monotonic()
        for wid, arr in self._trial_arrays.items():
            with arr.get_lock():
                arr[0], arr[1], arr[2] = t, share.get(wid, 0), window_s
        self._trial = {'t': t, 'asked': set(self._trial_arrays), 'reported': set(),
                       'done': set(), 'paced': True, 'picked': 0, 'joins': [],
                       'failed': 0}
        return t

    def trial_view(self) -> dict:
        """The open trial: joiners picked, (SUBSCRIBE_OK ms, first object ms)
        from its start per completed join (from each pick, paced), failed
        joins, and whether every worker has picked (ended its window, paced)
        and every pick has resolved."""
        tr = self._trial or {'asked': set(), 'reported': set(), 'picked': 0,
                             'joins': [], 'failed': 0}
        picked_all = tr['asked'] <= (tr['done'] if tr.get('paced') else tr['reported'])
        resolved = picked_all and len(tr['joins']) + tr['failed'] >= tr['picked']
        return dict(picked=tr['picked'], joins=list(tr['joins']), failed=tr['failed'],
                    resolved=resolved)

    def start_burst(self, b: int) -> _burst.BurstResult:
        """Have b joiners dial at once, next_start() from now; the result
        fills as the workers report."""
        heads = [m['head'] for m in self._latest_batch.values() if m.get('head')]
        head = max(heads, default=None)
        t = _burst.next_start(head, time.monotonic())
        share = _apportion(b, {wid: self.batch_size for wid in self._joiners})
        self._burst = _burst.BurstResult(
            b, t, head and head[1], self.join_cached,
            set(self._trial_arrays), set(self._joiners))
        for wid, arr in [*self._trial_arrays.items(),
                         *((w, j[2]) for w, j in self._joiners.items())]:
            with arr.get_lock():
                arr[0], arr[1] = t, share.get(wid, 0)
        return self._burst

    def _kill_worker(self, wid):
        proc, stop_ev = self._workers.pop(wid, (None, None))
        self._trial_arrays.pop(wid, None)
        self._readd_arrays.pop(wid, None)
        if proc is None:
            return
        stop_ev.set()
        # Best-effort: give it 1s to exit cleanly then terminate.
        proc.join(timeout=1.0)
        if proc.is_alive():
            proc.terminate()
            proc.join(timeout=1.0)
        self._latest_batch.pop(wid, None)
        self._last_batch_t.pop(wid, None)
        self._last_bytes_t.pop(wid, None)
        self._spawned_t.pop(wid, None)
        self._sizes.pop(wid, None)

    def settled(self) -> bool:
        """The target's workers are all up and past their startup grace."""
        now = time.monotonic()
        full, tail = self._groups(int(self._targeted))
        return (len(self._workers) >= full + bool(tail)
                and all(now - t >= self._startup_grace
                        for t in self._spawned_t.values()))

    async def observe(self) -> Signal:
        self._ensure_draining()
        self._drain_events()
        if self._oldest_report_s > self.STALE_REPORT_S:
            print(f"  warning: read a worker report "
                  f"{self._oldest_report_s:.0f}s old; figures are late")
        self._oldest_report_s = 0.0
        failed_this_window = 0
        self._finish_reaping()

        # A worker reports how many of its K slots are subscribed
        # ('active') and how many of those receive their rate
        # ('delivering'); a worker without recent bytes counts for none.
        now = time.monotonic()
        keep_window = self.keep_window
        bytes_cutoff = now - keep_window
        live_ids = [wid for wid, t in self._last_bytes_t.items()
                    if t >= bytes_cutoff and wid in self._workers]

        startup_grace = self._startup_grace
        starve_cutoff = now - keep_window
        starved = []
        for wid, (proc, stop_ev) in list(self._workers.items()):
            last_bytes = self._last_bytes_t.get(wid)
            # REAL spawn time — never refreshed by stats events, so a
            # never-delivering zombie can't make itself immortal by
            # posting zero-byte batches.
            spawned = self._spawned_t.get(wid, now)
            if last_bytes is None and (now - spawned) < startup_grace:
                continue
            # Refused or ended by the relay, not stuck: reaping would only
            # redial.
            batch = self._latest_batch.get(wid, {})
            if batch.get('refusing', 0) > 0 or batch.get('idle', 0) > 0:
                continue
            if last_bytes is None or last_bytes <= starve_cutoff:
                starved.append(wid)
        for wid in starved:
            size = self._sizes.pop(wid, self.batch_size)
            lost = self._latest_batch.get(wid, {}).get('active', size)
            proc, stop_ev = self._workers.pop(wid, (None, None))
            self._trial_arrays.pop(wid, None)
            self._readd_arrays.pop(wid, None)
            if proc is not None:
                stop_ev.set()
                self._reaping.append(proc)
            self._latest_batch.pop(wid, None)
            self._last_batch_t.pop(wid, None)
            self._last_bytes_t.pop(wid, None)
            self._spawned_t.pop(wid, None)
            failed_this_window += max(1, int(lost))

        rx_bps_total = 0.0
        worst_p90 = 0.0
        tick_p90 = None
        worst_mean = 0.0
        lat_known = False
        max_loss_pct = max_shed_pct = 0.0
        jitter_sum = 0.0
        jitter_n = 0
        active_subs = delivering_subs = 0

        self._t_last_observe = now

        for wid in live_ids:
            s = self._latest_batch.get(wid, {})
            active_subs += int(s.get('active', 0))
            delivering_subs += _delivering(s)
            # A tick shorter than the report interval may have no report.
            tick = self._tick.get(wid) or s
            rx_bps_total += tick.get('rx_bytes', 0) * 8 / max(tick.get('dt', 1.0), 1e-3)
            p90 = self._tick.get(wid, {}).get('p90')
            if p90 is not None:
                tick_p90 = p90 if tick_p90 is None else max(tick_p90, p90)
            # Latency drives the back-off, so only MATURE workers feed it:
            # a worker still in its startup grace is catching up (old
            # send-timestamps -> seconds-scale p90) and would trip the SLA
            # back-off on every group add. Sustained congestion still
            # registers once it matures.
            if (now - self._spawned_t.get(wid, now)) >= startup_grace:
                if s.get('lat_n', 0) > 0:
                    p90, mean = s['lat_p90_ms'], s['lat_mean_ms']
                    worst_p90 = p90 if not lat_known else max(worst_p90, p90)
                    worst_mean = mean if not lat_known else max(worst_mean, mean)
                    lat_known = True
            loss_ct = s.get('loss', 0)
            shed_ct = s.get('shed', 0)
            total = s.get('total_objs', 0) or 1
            seen = loss_ct + shed_ct + total
            max_loss_pct = max(max_loss_pct, 100.0 * loss_ct / seen)
            max_shed_pct = max(max_shed_pct, 100.0 * shed_ct / seen)
            jit = s.get('jitter_ms')
            if jit is not None:
                jitter_sum += jit
                jitter_n += 1

        reports_rx, reports_served = self._report_rates()
        fresh = bool(self._tick)
        self._tick.clear()
        acted_p90 = max(worst_p90, tick_p90 or 0.0)

        # Setpoint is the TARGETED count, not live capacity — reaping a
        # worker must not silently lower the target the controller ramps
        # against (else a lost worker permanently decays the run instead
        # of triggering a respawn).
        target_subs = int(self._targeted)

        # Shortfall is judged only against MATURE workers — those past
        # their startup grace. A freshly-spawned group spends its first
        # `startup_grace` bringing K slots online (staggered)
        # and self-healing the stragglers; holding it to its full K
        # immediately would read that ramp-up as a deficit and trip a
        # false shortfall the instant the controller adds a group. So a
        # still-settling group is excluded from BOTH sides of the test
        # until its slots have had time to come up. Capped at the setpoint
        # so a partial final batch isn't over-expected. A group that never
        # delivers is still caught by the starve reaper above
        # (failed_this_window), which forces the shortfall independently.
        # Mature slots count only while delivering their rate, and only the
        # slots a worker judges: its watchers while it cycles joiners.
        mature_active = 0
        mature_target = 0
        for wid in self._workers:
            if (now - self._spawned_t.get(wid, now)) < startup_grace:
                continue
            batch = self._latest_batch.get(wid, {})
            mature_active += _delivering(batch)
            mature_target += int(batch.get('judged', self._sizes.get(wid, self.batch_size)))
        mature_target = min(mature_target, target_subs)

        # Aggregate check: the delivering subs together receive their rate.
        rx_mbps = rx_bps_total / 1e6
        rx_short = (delivering_subs > 0 and rx_mbps < self.shortfall_ratio
                    * delivering_subs * self.per_sub_mbps)
        behind = mature_active < mature_target or rx_short
        # A tick with no new report re-reads the last one: not a second sample.
        if fresh:
            self._shortfall_streak = self._shortfall_streak + 1 if behind else 0
        shortfall = self._shortfall_streak >= 2 or failed_this_window > 0

        if failed_this_window > 0:
            health = "failing"
        elif behind:
            health = "degraded"
        else:
            health = "ok"

        target_mbps = target_subs * self.per_sub_mbps
        avg_jitter_ms = jitter_sum / jitter_n if jitter_n else 0.0
        return Signal(
            t=now,
            level=float(target_subs),
            latency_mean_ms=worst_mean,
            latency_p90_ms=acted_p90,
            latest_p90_ms=worst_p90,
            loss_pct=max_loss_pct,
            shortfall=shortfall,
            target_mbps=target_mbps,
            tx_mbps=target_mbps,   # single publisher; assume delivers
            rx_mbps=rx_mbps,
            jitter_ms=avg_jitter_ms,
            target_subs=target_subs,
            active_subs=active_subs,
            delivering_subs=delivering_subs,
            failed_subs=failed_this_window,
            health=health,
            latency_known=lat_known or tick_p90 is not None,
            refusing_subs=sum(self._latest_batch.get(wid, {}).get('refusing', 0)
                              for wid in self._workers),
            lossy_subs=sum(self._latest_batch.get(wid, {}).get('lossy', 0)
                           for wid in self._workers),
            late_subs=sum(self._latest_batch.get(wid, {}).get('late', 0)
                          for wid in self._workers),
            starved_subs=sum(
                self._latest_batch.get(wid, {}).get('track_starved', 0)
                for wid in self._workers),
            reports_rx_per_s=reports_rx,
            reports_served_per_s=reports_served,
            shed_pct=max_shed_pct if self.delivery_timeout_ms else None,
            idle_subs=sum(self._latest_batch.get(wid, {}).get('idle', 0)
                          for wid in self._workers),
            idle_ready=sum(self._latest_batch.get(wid, {}).get('idle_ready', 0)
                           for wid in self._workers),
            ended_total=self.viewer_total[0],
            refused_total=self.refused_total,
            readds_total=self.viewer_total[1],
        )

    def _report_rates(self) -> tuple:
        """Session analytics (received, served) reports/s over the tick,
        each None when off. A worker with no report this tick counts at
        its last one's rate."""
        follow = self.session_analytics in ANALYTICS_SUB
        serve = self.session_analytics in ANALYTICS_PUB
        if not (follow or serve):
            return None, None
        rx = served = 0.0
        for wid in self._workers:
            tick = self._tick.get(wid) or self._latest_batch.get(wid, {})
            dt = max(tick.get('dt', 1.0), 1e-3)
            rx += tick.get('reports_rx', 0) / dt
            served += tick.get('reports_served', 0) / dt
        return (rx if follow else None, served if serve else None)

    def _finish_reaping(self) -> None:
        """Terminate reaped workers still running since the last observe."""
        left = []
        for proc in self._reaping:
            if proc.is_alive():
                proc.terminate()
                proc.join(timeout=0.1)
            if proc.is_alive():
                left.append(proc)
        self._reaping = left

    async def shutdown(self) -> None:
        if self._drain_task is not None:
            self._drain_task.cancel()
            await asyncio.gather(self._drain_task, return_exceptions=True)
            self._drain_task = None
        self._tick.clear()
        # Parallel shutdown: signal all stops at once, join with one
        # shared deadline, terminate stragglers, then a final short
        # join. Serial _kill_worker at 1s each would block ~Nworkers s
        # at large fan-out and starve the asyncio loop.
        items = list(self._workers.items())
        self._workers.clear()
        items += [(wid, j[:2]) for wid, j in self._joiners.items()]
        self._joiners.clear()
        for _sid, (_p, stop_ev) in items:
            stop_ev.set()
        procs = [proc for _sid, (proc, _ev) in items] + self._reaping
        self._reaping = []
        deadline = time.monotonic() + 2.0
        for proc in procs:
            remaining = max(0.0, deadline - time.monotonic())
            proc.join(timeout=remaining)
        for proc in procs:
            if proc.is_alive():
                proc.terminate()
        for proc in procs:
            proc.join(timeout=1.0)
        self._latest_batch.clear()
        self._last_batch_t.clear()
        self._last_bytes_t.clear()
        self._spawned_t.clear()
        # Don't let the parent's atexit hook block on the events queue
        # feeder thread — workers may have left bytes pending.
        try:
            self._events_q.cancel_join_thread()
            self._events_q.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Controller: scalar P-control over a LoadActuator
# ---------------------------------------------------------------------------

# Split hosts: negative latency kept down to this (us), so the skew-safe
# baseline can cancel a clock offset instead of every sample being dropped.
SKEW_LAT_MIN_US = -60_000_000


def _report_cells(sig: Signal) -> Optional[tuple]:
    """The row's session analytics (received, served) reports/s, '-' for
    one not asked for; None when neither is."""
    rates = (sig.reports_rx_per_s, sig.reports_served_per_s)
    if rates == (None, None):
        return None
    return tuple("-" if v is None else f"{v:.1f}" for v in rates)


class AIMDController:
    """Additive-increase / multiplicative-decrease over a LoadActuator.

    Keeps probing: it backs off on a signal and resumes ramping from the
    lower level, never locking in a ceiling. Holds at the actuator's max
    level, still backing off on a signal. Ends at -t/--duration, Ctrl-C,
    or rx=0 for 3 intervals (a failure). exit_at_max also ends the run on
    reaching max, or at the first back-off if that comes sooner.

    - Every tick, observe a Signal and decide.
    - headroom = (threshold - p90) / threshold; p90 is over a running
      baseline when skew_safe.
    - Ramp: initial_step scaled by headroom (full at >= 0.5, zero at
      0.05) and shrunk by each direction flip; once the step rounds
      below step_floor, probe +step_floor only at headroom >= 0.5.
    - p90 over threshold for 2 intervals: back off by up to
      backoff_factor (less on a shallow overshoot, at most one step),
      then drain until headroom >= 0.2.
    - Shortfall: hold; sustained for 3 intervals, bw backs off toward
      the delivered rate and subs holds and respawns.
    - Loss counts whole groups and group tails never received. In subs
      mode a slot stops counting as delivering, which is a shortfall,
      while it gets under half its rate, lost an object in the keep
      window, or has p90 over the threshold.
    - high_water: the best delivered level (bw: rx Mbps; subs:
      delivering subscribers) seen with headroom >= 0.2 and no shortfall.
    - Subs: viewers the relay ended or refused wait idle on their
      sessions; a tick neither watching nor backing off nor draining
      re-adds up to one group of them (_readd) and holds the level.
    """

    BASELINE_SAMPLES = 1024
    BASELINE_MATURE = 100

    def __init__(self, actuator, state: BenchState,
                 interval_s: float, writer=None,
                 latency_threshold_ms: float = 100.0,
                 backoff_factor: float = 0.9,
                 loss_threshold_pct: float = 0.5,
                 duration_s: float | None = None,
                 exit_at_max: bool = False,
                 tick_s: float | None = None,
                 skew_safe: bool = False,
                 clock: Callable[[], float] = time.monotonic):
        # The latest observation, and the viewer totals the last row showed.
        self.last_sig: Optional[Signal] = None
        self._shown = (0, 0, 0)
        self.peak_lossy = self.peak_late = self.peak_starved = (0, 0)
        # Whether any observed interval carried a latency sample.
        self.latency_measured = False
        self.delivered_mbps = self.wanted_mbps = 0.0
        self.actuator = actuator
        self.state = state
        self.interval_s = interval_s
        # tick_s = how often we observe / decide / add a group; report_s
        # = how often we print a row + write CSV. Subs mode passes
        # tick_s=group_interval so a group is added every interval while
        # rows print every --interval. BW mode leaves tick_s=interval,
        # so every tick reports — byte-identical to the old behavior.
        self.report_s = interval_s
        self._now = clock
        self.restart(tick_s)
        self._last_report_t = 0.0
        self.writer = writer
        self._cpu = cpu_fields() if writer else []
        self.latency_threshold_ms = latency_threshold_ms
        self.backoff_factor = backoff_factor
        self.loss_threshold_pct = loss_threshold_pct
        self.duration_s = duration_s or None
        self.exit_at_max = exit_at_max
        self.held_at_max = False
        # Skew-safe: act on p90 over a running baseline (see _control_p90).
        self.skew_safe = skew_safe
        self._p90_seen: deque = deque(maxlen=self.BASELINE_SAMPLES)
        self.shortfall_streak = 0
        self.pressure_streak = 0
        self.hold_intervals = 0
        # Tracks the *delivered* metric (bw: rx_mbps; subs: active count).
        # Starts at 0 — initial_level is a *target*, not a measurement.
        self.high_water = 0.0
        self.samples = 0
        self.draining = False
        # Equilibrium learning: record every direction flip (ramp↔back-off)
        # as a pivot. Step size shrinks with pivot count, and eq_level is an
        # EWMA of pivots so later steps converge around the true ceiling.
        self.pivots: list[float] = []
        self.eq_level: float = actuator.initial_level
        self.direction: int = +1   # +1 ramping, -1 backed-off

    def restart(self, tick_s: float | None) -> None:
        """Start the run's clock, deciding every tick_s (None: every
        interval_s)."""
        self.tick_s = tick_s if (tick_s and tick_s > 0) else self.interval_s
        # Streaks are wall-clock windows; express them in ticks so the
        # dead-air / back-off / shortfall reaction times stay constant
        # when tick_s < report_s (otherwise a short group interval would
        # make a dead-air abort fire in ~2s instead of ~3 intervals).
        self._tpr = max(1, round(self.report_s / self.tick_s))
        self.t0 = self._now()

    async def _wait_tick(self) -> bool:
        """Wait one tick; True once the run is stopped."""
        try:
            await asyncio.wait_for(self.state.stop.wait(), timeout=self.tick_s)
            return True
        except asyncio.TimeoutError:
            return False

    async def run(self):
        state = self.state
        a = self.actuator

        await a.apply(a.initial_level)

        while not state.stop.is_set():
            if await self._wait_tick():
                break

            # Duration cap, checked at tick boundaries so the
            # in-progress sample completes and gets reported.
            if (self.duration_s is not None
                    and self._now() - self.t0 >= self.duration_s):
                state.ceiling_reason = (
                    f"duration cap reached ({self.duration_s:.0f}s)")
                state.stop.set()
                break

            sig = await a.observe()
            self.samples += 1
            state.received_data |= sig.rx_mbps > 0
            self.latency_measured |= sig.latency_known

            if self.samples < 2:
                self._emit(sig, "warming")
                continue

            # Dead-air guard: rx=0 for ~3 report intervals means no data
            # is flowing (subscribe failed, publisher stuck, etc.).
            # Don't climb a phantom ramp.
            if sig.rx_mbps <= 0:
                self.no_data_streak = getattr(self, 'no_data_streak', 0) + 1
                if self.no_data_streak >= 3 * self._tpr:
                    state.ceiling_reason = ("no data received — subscribe "
                                            "failed or publisher stalled")
                    state.failed = True
                    self._emit(sig, "ABORT: rx=0", force=True)
                    state.stop.set()
                    return
                self._emit(sig, "rx=0 (no data)")
                continue
            self.no_data_streak = 0

            level = sig.level  # controller's scalar, unit matches actuator

            # P-control over latency: headroom ∈ [-∞, 1].
            #   1.0 = idle (p90 = 0), 0.0 = at SLA, <0 = overshoot.
            # p90 is more sensitive than p50 — catches queue build-up
            # sooner while being less noisy than p99.
            self._tally(sig)
            headroom = (self.latency_threshold_ms - self._control_p90(sig)) \
                / self.latency_threshold_ms

            # Back off on sustained p90 overshoot; the first bad interval
            # only watches, so a transient RTT spike is not a cliff. Loss
            # does not drive the ramp directly. Shortfall holds the ramp
            # (see below).
            if sig.shortfall:
                self.shortfall_streak += 1
            else:
                self.shortfall_streak = 0
            over_p90 = headroom < 0
            if over_p90:
                self.pressure_streak += 1
                if self.pressure_streak < 2 * self._tpr:
                    self._emit(sig, "watch (p90 over)")
                    continue
                if self.exit_at_max:
                    self._end_at_ceiling(sig, "p90 over threshold")
                    return
                retreat = max(self.backoff_factor, 1.0 + headroom)
                new_level = level * retreat
                new_level = max(a.min_level, new_level)
                # Symmetric clamp with ramp: drop at most initial_step.
                new_level = max(new_level, level - a.initial_step)
                self.pressure_streak = 0
                await self._apply(new_level, sig, "back-off (p90 over)",
                                  force=True)
                self.draining = True
                continue
            self.pressure_streak = 0

            if self.draining:
                self._emit(sig, "drain")
                if headroom >= 0.2:
                    self.draining = False
                continue

            if self._readd(sig):
                # Part of the target held: no ramp in the same tick.
                self._emit(sig, "re-add")
                await a.apply(level)
                continue

            # Shortfall = delivery has fallen behind command (queue
            # building, though latency may still be under the SLA).
            # Stop ramping the MOMENT we fall behind — climbing further
            # over a growing queue only inflates the target. Hold to
            # let the relay catch up; back off only if it stays behind
            # for the sustained window.
            if sig.shortfall:
                if self.shortfall_streak < 3 * self._tpr:
                    # Onset: hold and watch. apply(level) is a reconcile
                    # (subs respawns lost workers); BW it's a no-op.
                    self._emit(sig, _hold_label(sig, "hold (watch)"))
                    await a.apply(level)
                    continue
                # Sustained — the relay isn't catching up.
                if self.exit_at_max:
                    self._end_at_ceiling(sig, "delivery short of target")
                    return
                if a.unit == "Mbps":
                    # BW: back off the target toward what's actually
                    # delivered, so Target settles at the real ceiling
                    # instead of sitting inflated over a growing TX
                    # queue. Drop by at least backoff_factor, no higher
                    # than the achieved rate; record the pivot so
                    # eq_level converges. Drain until latency recovers.
                    new_level = max(a.min_level,
                                    min(level * self.backoff_factor,
                                        sig.rx_mbps))
                    self.shortfall_streak = 0
                    await self._apply(new_level, sig,
                                      "back-off (shortfall)", force=True)
                    self.draining = True
                else:
                    # Subs: a sustained shortfall is usually a lost
                    # subscriber the reaper will replace — hold +
                    # reconcile (apply at the SAME target respawns it).
                    # Backing off here would kill more subs and
                    # re-introduce the setpoint-decay-on-loss bug.
                    self._emit(sig, _hold_label(sig, "hold (shortfall)"))
                    await a.apply(level)
                continue

            # High-water tracks the *delivered* metric (bw: rx_mbps;
            # subs: active sub count), not the commanded target —
            # a target the system can't sustain shouldn't pollute the
            # mark. Only count intervals with healthy headroom and
            # no shortfall.
            if a.unit == "Mbps":
                observed = sig.rx_mbps
            else:
                observed = float(sig.delivering_subs)
            if (observed > self.high_water
                    and headroom >= 0.2
                    and not sig.shortfall):
                self.high_water = observed
            if level >= a.max_level:
                if self.exit_at_max:
                    state.ceiling_reason = (
                        f"reached max {a.max_level:g} {a.unit}")
                    self._emit(sig, "max", force=True)
                    state.stop.set()
                    return
                self.held_at_max = True
                self._emit(sig, "hold (max)")
                await a.apply(level)
                continue
            # Gain curve: full step when headroom > 0.5, linearly taper
            # to zero at headroom = 0.05. Below that → hold.
            if headroom >= 0.5:
                latency_gain = 1.0
            elif headroom >= 0.05:
                latency_gain = (headroom - 0.05) / 0.45
            else:
                latency_gain = 0.0
            # Pivot-count gain: 1.0 → 0.71 → 0.55 → 0.45 → ... floored at 0.05.
            # Each direction flip observed shrinks the step, so later passes
            # converge inside the bracket we've already bisected.
            pivot_gain = 1.0 / (1.0 + 0.4 * len(self.pivots))
            step = a.initial_step * latency_gain * pivot_gain
            if a.unit == "subs":
                # Group-quantize: the actuator only adds whole workers, so
                # round the step to whole groups. It ramps one group/tick
                # until pivot-gain rounds it to zero, then the probe path
                # below converges — instead of sticky sub-group holds.
                step = round(step / a.step_floor) * a.step_floor
            if step < a.step_floor:
                # Held by pivot-gain convergence. If headroom is plentiful
                # (conditions clearly healthy), probe upward by step_floor
                # every few intervals — watch+clamp protect us from a bad
                # probe. Prevents the controller from sitting forever at
                # a stale equilibrium when the network has freed up.
                self.hold_intervals += 1
                if headroom >= 0.5 and self.hold_intervals >= 5 * self._tpr:
                    self.hold_intervals = 0
                    await self._apply(
                        min(a.max_level, level + a.step_floor),
                        sig, "probe"
                    )
                    continue
                self._emit(sig, "hold")
                await a.apply(level)   # reconcile (no level change)
                continue

            # Ceiling cap: once a back-off has revealed the sustainable
            # ceiling (>=1 pivot), don't ramp command past the best
            # delivered rate by more than a small margin. Hold there and
            # probe up only occasionally — otherwise the ramp re-climbs
            # to the same overshoot and crashes back every cycle (a wide
            # saw-tooth around the ceiling). A probe that delivers more
            # raises high_water, lifting the cap naturally if the path
            # frees up.
            ceiling_margin = 1.05
            if (self.pivots
                    and self.high_water > 0
                    and (level + step) > self.high_water * ceiling_margin):
                self.hold_intervals += 1
                if headroom >= 0.5 and self.hold_intervals >= 4 * self._tpr:
                    self.hold_intervals = 0
                    await self._apply(min(a.max_level, level + a.step_floor),
                                      sig, "probe (ceiling)")
                    continue
                self._emit(sig, "hold (ceiling)")
                await a.apply(level)
                continue
            self.hold_intervals = 0
            await self._apply(min(a.max_level, level + step), sig, "ramp")

    def _readd(self, sig: Signal) -> int:
        """Re-add up to one group (--step-subs) of the idle viewers past
        their Retry Interval: no more than the run's ramp joins in a tick,
        spaced by the stagger (actuator.readd()). How many."""
        readd = getattr(self.actuator, 'readd', None)
        if not sig.idle_ready or readd is None:
            return 0
        return readd(min(sig.idle_ready, int(self.actuator.step_floor)))

    def _viewer_note(self, sig: Signal) -> str:
        """Viewers live and idle, and those the relay ended or refused and
        re-adds since the last row; empty while there are none."""
        totals = (sig.ended_total, sig.refused_total, sig.readds_total)
        ended, refused, readds = (n - m for n, m in zip(totals, self._shown))
        self._shown = totals
        if not (sig.idle_subs or ended or refused or readds):
            return ""
        return (f"  [{sig.active_subs} live, {sig.idle_subs} idle; "
                f"+{ended} ended, +{refused} refused, +{readds} re-added]")

    def _tally(self, sig: Signal) -> None:
        """Totals for the summary."""
        if sig.lossy_subs > self.peak_lossy[0]:
            self.peak_lossy = (sig.lossy_subs, sig.active_subs)
        if sig.late_subs > self.peak_late[0]:
            self.peak_late = (sig.late_subs, sig.active_subs)
        if sig.starved_subs > self.peak_starved[0]:
            self.peak_starved = (sig.starved_subs, sig.active_subs)
        per_sub = getattr(self.actuator, 'per_sub_mbps', None)
        if per_sub:
            self.delivered_mbps += sig.rx_mbps
            self.wanted_mbps += sig.active_subs * per_sub

    def _control_p90(self, sig: Signal) -> float:
        """The p90 the controller acts on: absolute, or when skew-safe
        over a baseline (min p90 seen, its 1st percentile once mature)
        that cancels a constant clock offset between hosts."""
        if not self.skew_safe:
            return sig.latency_p90_ms
        if not sig.latency_known:
            return 0.0
        seen = self._p90_seen
        seen.append(sig.latency_p90_ms)
        if len(seen) < self.BASELINE_MATURE:
            baseline = min(seen)
        else:
            ordered = sorted(seen)
            baseline = ordered[len(ordered) // 100]
        return sig.latency_p90_ms - baseline

    def _end_at_ceiling(self, sig: Signal, reason: str) -> None:
        self.state.ceiling_reason = reason
        self._emit(sig, f"ceiling ({reason})", force=True)
        self.state.stop.set()

    def _emit(self, sig: Signal, action: str, force: bool = False) -> None:
        """Throttle console + CSV output to report_s. The control loop
        ticks at tick_s (the group interval in subs mode), but rows print at
        --interval; force=True always emits (terminal + back-off rows
        the user must not miss)."""
        self.last_sig = sig
        now = self._now()
        if not (force or (now - self._last_report_t) >= self.report_s):
            return
        self._last_report_t = now
        if self.writer:
            # Without a latency sample the cells are blank.
            def ms(v):
                return f"{v:.2f}" if sig.latency_known else ""
            rates = (sig.reports_rx_per_s, sig.reports_served_per_s)
            self.writer.writerow([
                f"{sig.t:.3f}",
                f"{sig.target_mbps:.2f}",
                f"{sig.tx_mbps:.2f}",
                f"{sig.rx_mbps:.2f}",
                ms(sig.latency_mean_ms),
                ms(sig.latency_p90_ms if sig.latest_p90_ms is None
                   else sig.latest_p90_ms),
                f"{sig.loss_pct:.3f}",
                *self._cpu,
                *([] if sig.latest_p90_ms is None else [ms(sig.latency_p90_ms)]),
                *([] if rates == (None, None)
                  else ["" if v is None else f"{v:.2f}" for v in rates]),
                *([] if sig.shed_pct is None else [f"{sig.shed_pct:.3f}"]),
            ])
        self._print_row(sig, action)

    async def _apply(self, new_level: float, sig: Signal, action: str,
                     force: bool = False) -> None:
        # Record a pivot whenever direction flips (ramp ↔ back-off).
        # Updates eq_level as an EWMA so future decisions converge on
        # the learned equilibrium point.
        new_direction = +1 if new_level > sig.level else -1
        if new_direction != self.direction:
            # First pivot SETS eq_level (the initial_level seed is a
            # target, not a measurement, and must not pollute the
            # learned value); later pivots refine it as an EWMA.
            if not self.pivots:
                self.eq_level = sig.level
            else:
                alpha = 0.3
                self.eq_level = ((1 - alpha) * self.eq_level
                                 + alpha * sig.level)
            self.pivots.append(sig.level)
            if len(self.pivots) > 10:
                self.pivots.pop(0)
            self.direction = new_direction
        self._emit(sig, action, force=force)
        await self.actuator.apply(new_level)

    def _print_header(self, sig: Signal) -> None:
        has_subs = self.actuator.unit == "subs"
        # Group spans — must match widths used by _print_row.
        # Target:  BW(7) + gap(2) + [Nsubs(5) + gap(2)] if subs
        # Actual:  Tx(7) + gap(2) + Rx(7) + gap(2) + [Nsubs(5) + gap(2)]
        # Latency: mean(6) + gap(2) + p90(6) + gap(2) + jitter(6)
        target_span = 7 + (3 + 5 if has_subs else 0)
        actual_span = 7 + 2 + 7 + (3 + 5 if has_subs else 0)
        latency_span = 6 + 2 + 6 + 2 + 6
        time_pad = 10
        lat_title = ("Latency (worst sub)" if has_subs
                     else "Latency (window)")
        print(
            f"  {' '*time_pad}"
            f"{'Target'.center(target_span)}    │  "
            f"{'Actual'.center(actual_span)}  │  "
            f"{lat_title.center(latency_span)}  │"
        )
        if has_subs:
            reports = ("" if _report_cells(sig) is None
                       else f"{'rpt in/s':<8}  {'rpt out/s':<9}  ")
            shed = "" if sig.shed_pct is None else "shed   "
            print(
                f"  {'time':>6}      "
                f"{'BW':<7}   {'Nsub':<5}  │  "
                f"{'Tx':<7}  {'Rx':<7}   {'Nsub':<5}  │  "
                f"{'mean':<6}  {'p90':<6}  {'jitter':<6}  │  "
                f"loss   {shed}{reports}action"
            )
        else:
            print(
                f"  {'time':>6}      "
                f"{'BW':<7}  │  "
                f"{'Tx':<7}  {'Rx':<7}  │  "
                f"{'mean':<6}  {'p90':<6}  {'jitter':<6}  │  "
                f"loss   txQ      action"
            )
        total_w = time_pad + 2 + target_span + 5 + actual_span + 5 + latency_span + 5 + 14
        print("─" * total_w)

    def _print_row(self, sig: Signal, action: str) -> None:
        if not getattr(self, '_hdr_done', False):
            self._print_header(sig)
            self._hdr_done = True
        t_rel = sig.t - self.t0
        bw = fmt_bps(sig.target_mbps * 1e6)
        tx = fmt_bps(sig.tx_mbps * 1e6)
        rx = fmt_bps(sig.rx_mbps * 1e6)
        mean = (fmt_ms_signed(sig.latency_mean_ms) if sig.latency_known
                else "n/a")
        p90 = (fmt_ms_signed(sig.latency_p90_ms) if sig.latency_known
               else "n/a")
        jit = fmt_ms(sig.jitter_ms) if sig.latency_known else "n/a"
        if (sig.latency_known
                and sig.latency_mean_ms < CLOCK_OFFSET_MIN_MS):
            action = f"{action} {CLOCK_OFFSET_MARK}"
        if self.actuator.unit == "subs":
            cells = _report_cells(sig)
            reports = ("" if cells is None
                       else f"{cells[0]:<8}  {cells[1]:<9}  ")
            shed = ("" if sig.shed_pct is None
                    else f"{f'{sig.shed_pct:.1f}%':<5}  ")
            print(
                f"  {int(round(t_rel)):>5d}s     "
                f"{bw:<7}    {sig.target_subs:<5}  │  "
                f"{tx:<7}  {rx:<7}   {sig.delivering_subs:<5}  │  "
                f"{mean:<6}  {p90:<6}  {jit:<6}  │  "
                f"{f'{sig.loss_pct:.1f}%':<5}  {shed}{reports}{action}"
                f"{self._viewer_note(sig)}",
                flush=True,
            )
        else:
            ring_kb = sig.tx_ring_depth_bytes / 1024.0
            ring_col = (f"{ring_kb:>6,.0f}KB"
                        if sig.tx_ring_streams else "      --")
            print(
                f"  {int(round(t_rel)):>5d}s     "
                f"{bw:<7}  │  "
                f"{tx:<7}  {rx:<7}  │  "
                f"{mean:<6}  {p90:<6}  {jit:<6}  │  "
                f"{f'{sig.loss_pct:.1f}%':<5}  "
                f"{ring_col}  {action}",
                flush=True,
            )


# ---------------------------------------------------------------------------
# Loopback server: consumer role, hosts the PublishedTrack.
# ---------------------------------------------------------------------------

CERT = find_cert([REPO_CERTS_DIR])
KEY = find_key(CERT)


class HoldController(AIMDController):
    """Step and hold: the most subscribers held at equilibrium (subs mode).

    Each step raises the level, waits until the new workers are past their
    startup grace (actuator.settled()), then holds hold_s. From the step on,
    a tick fails it when p90 is over the threshold, delivery falls short, a
    subscriber fails, is refused, runs late or loses an object, or the lost
    object count grows. A held step also fails while p90 is still rising:
    the mean of its last half over RISE_MIN x the threshold and over
    RISE_RATIO x its first half plus RISE_FLOOR x the threshold.

    Steps add 10% of the level while the hold's p90 stayed under 10% of the
    threshold, 5% under 25%, else one group; never less than one group. The
    first failure sheds back to the last level that passed, stopping the
    workers furthest behind; the rest stay on and must run clean for
    recover_clean_s within recover_s, plus the actuator's keep window for
    the overshoot's loss flags to age out, then pass a confirm_s hold. With
    a resolution finer than a group, the gap up to the failed level is
    probed first: its midpoint, in whole resolution units, held hold_s; a
    pass raises the floor, a failure lowers the top and sheds back to the
    floor to recover again, until the gap is one unit or less; then the
    floor is confirmed. With reset_on_stall, a level that does not recover
    first gets one reset: every subscriber dropped, reset_gap_s, then a
    rejoin, for a relay that does not shed late work.
    A confirmed level is held, still checked, until the run ends
    (exit_sustained ends it at once). A fault there, a failed confirmation
    or no recovery sheds one resolution unit lower, at most one group in
    all; without a resolution, one group lower, MAX_RETREATS times. `sustained` is (level, p90 max) of the level held to
    the end, or None, and `held_s` how long it has held since its
    confirmation began. Idle viewers are re-added every tick but a reset's,
    at most one group a tick (_readd).
    """

    MAX_RETREATS = 3
    RISE_MIN = 0.5
    RISE_RATIO = 1.25
    RISE_FLOOR = 0.05

    def __init__(self, actuator, state: BenchState, *, hold_s: float,
                 confirm_s: float, recover_s: float = 15.0,
                 recover_clean_s: float = 10.0, reset_gap_s: float = 5.0,
                 exit_sustained: bool = False, resolution: Optional[int] = None,
                 reset_on_stall: bool = False, **kw):
        super().__init__(actuator, state, **kw)
        # Subscribers the ceiling resolves to; None: one group.
        self.resolution = resolution
        self.reset_on_stall = reset_on_stall
        self.probe_top: Optional[float] = None
        self.hold_s = hold_s
        self.confirm_s = confirm_s
        self.recover_s = recover_s
        self.recover_clean_s = recover_clean_s
        self.reset_gap_s = reset_gap_s
        self.exit_sustained = exit_sustained
        self.sustained: Optional[tuple] = None
        self.held_s = 0.0
        self.last_pass: Optional[float] = None
        self.retreats = 0

    def _next_level(self, level: float, p90_max: float) -> float:
        a, thr = self.actuator, self.latency_threshold_ms
        frac = 0.10 if p90_max < 0.10 * thr else 0.05 if p90_max < 0.25 * thr else 0.0
        step = max(a.step_floor, round(level * frac / a.step_floor) * a.step_floor)
        return min(a.max_level, level + step)

    def _probe_level(self, lo: float) -> Optional[float]:
        """The level halfway from lo to probe_top in whole resolution
        units, or None once the gap is one unit or less."""
        if self.probe_top is None:
            return None
        res = self.resolution or self.actuator.step_floor
        step = max(1, int((self.probe_top - lo) // res) // 2) * res
        return lo + step if lo + step < self.probe_top else None

    def _fault(self, sig: Signal, p90: float, lost0: int) -> Optional[str]:
        if p90 > self.latency_threshold_ms:
            return "p90 over"
        for n, why in ((sig.failed_subs, "subscribers failed"),
                       (sig.refusing_subs, "relay refusing"),
                       (sig.lossy_subs, "subscribers losing objects"),
                       (sig.late_subs, "subscribers over the threshold"),
                       (sig.starved_subs, "subscribers missing a track")):
            if n:
                return why
        if sig.shortfall:
            return "delivery short"
        if self.actuator.lost_total[0] > lost0:
            return "objects lost"
        return None

    def _rising(self, p90s: list) -> bool:
        half = len(p90s) // 2
        if half < 2:
            return False
        first, last = sum(p90s[:half]) / half, sum(p90s[-half:]) / half
        thr = self.latency_threshold_ms
        return last > self.RISE_MIN * thr and last > self.RISE_RATIO * first + self.RISE_FLOOR * thr

    def _finish(self, sig: Signal, reason: str) -> None:
        self.state.ceiling_reason = reason
        self._emit(sig, reason, force=True)
        self.state.stop.set()

    async def run(self):
        state, a = self.state, self.actuator
        if self.resolution and self.resolution >= a.step_floor:
            self.resolution = None
        if hasattr(a, "partial_groups"):
            a.partial_groups = self.resolution is not None
        level = a.initial_level
        await a.apply(level)
        phase = "step"                # step | probe | reset | rejoin | recover | confirm | held
        since = clean_since = None    # hold start; recovery's clean run start
        p90s: list = []
        lost0 = a.lost_total[0]
        recover_t = rejoin_t = 0.0
        reset = False                 # this level has had its reset
        no_data = 0
        while not state.stop.is_set():
            if await self._wait_tick():
                break
            now = self._now()
            if self.duration_s is not None and now - self.t0 >= self.duration_s:
                state.ceiling_reason = (
                    f"held {self.sustained[0]:.0f} {a.unit} to the end" if self.sustained
                    else f"duration cap reached ({self.duration_s:.0f}s)")
                state.stop.set()
                break
            sig = await a.observe()
            self.samples += 1
            if phase == "reset":
                if now < rejoin_t:
                    self._emit(sig, "reset")
                    continue
                await a.apply(level)
                phase, no_data = "rejoin", 0
                self._emit(sig, f"rejoin to {level:.0f}", force=True)
                continue
            state.received_data |= sig.rx_mbps > 0
            self.latency_measured |= sig.latency_known
            if sig.rx_mbps <= 0:
                no_data += 1
                if no_data >= 3 * self._tpr:
                    state.ceiling_reason = ("no data received — subscribe "
                                            "failed or publisher stalled")
                    state.failed = True
                    self._emit(sig, "ABORT: rx=0", force=True)
                    state.stop.set()
                    return
                self._emit(sig, "rx=0 (no data)")
                continue
            no_data = 0
            self._tally(sig)
            p90 = self._control_p90(sig)
            await a.apply(level)      # reconcile: spawns the step's next worker
            self._readd(sig)

            if phase == "rejoin":
                if a.settled():
                    phase, recover_t, clean_since = "recover", now, None
                self._emit(sig, "rejoin")
                continue

            if phase == "recover":
                # Loss counted late from the overshoot does not block recovery.
                why = self._fault(sig, p90, a.lost_total[0]) or (
                    None if a.settled() else "settling")
                if why is None:
                    clean_since = clean_since or now
                    if now - clean_since >= self.recover_clean_s:
                        probe = self._probe_level(level)
                        phase, since, p90s, lost0 = ("probe" if probe else "confirm",
                                                     None, [], a.lost_total[0])
                        if probe:
                            level = probe
                            await a.apply(level)
                            self._emit(sig, f"recovered, probe {level:.0f}", force=True)
                        else:
                            self.probe_top = None
                            self._emit(sig, "recovered", force=True)
                    else:
                        self._emit(sig, "recover")
                    continue
                clean_since = None
                if now - recover_t < self.recover_s:
                    self._emit(sig, f"recover ({why})")
                    continue
                if self.reset_on_stall and not reset:
                    await a.drop_all()
                    self._emit(sig, f"no recovery, reset at {level:.0f}", force=True)
                    phase, rejoin_t, reset = "reset", self._now() + self.reset_gap_s, True
                    continue
                level = await self._retreat(sig, level, "no recovery")
                if level is None:
                    return
                phase, recover_t, reset = "recover", self._now() + a.keep_window, False
                continue

            why = self._fault(sig, p90, lost0)
            if why is None:
                if not a.settled():
                    self._emit(sig, "settle")
                    continue
                if since is None:
                    since, p90s = now, []
                p90s.append(p90)
                if phase == "held":
                    self.sustained, self.held_s = (level, max(p90s)), now - since
                    self._emit(sig, "hold (sustained)")
                    continue
                if now - since < (self.confirm_s if phase == "confirm" else self.hold_s):
                    self._emit(sig, phase if phase == "confirm" else "hold")
                    continue
                if self._rising(p90s):
                    why = "p90 still rising"
            if why:
                self.sustained = None
                if phase == "step" and self.last_pass is None:
                    self._finish(sig, f"not demonstrated: {why} at the first "
                                      f"level, {level:.0f} {a.unit}")
                    return
                if phase in ("step", "probe"):
                    if self.resolution:
                        self.probe_top = level
                    level = self.last_pass
                    await a.apply(level)
                    self._emit(sig, f"fail ({why}), back to {level:.0f}", force=True)
                else:
                    level = await self._retreat(sig, level, why)
                    if level is None:
                        return
                phase, recover_t, reset = "recover", self._now() + a.keep_window, False
                clean_since = since = None
                continue

            if phase == "confirm":
                self.sustained, self.held_s = (level, max(p90s)), now - since
                cap = f" (--max-{a.unit})" if level >= a.max_level else ""
                reason = f"equilibrium confirmed at {level:.0f} {a.unit}{cap}"
                if self.exit_sustained:
                    self._finish(sig, reason)
                    return
                phase = "held"
                self._emit(sig, reason, force=True)
                continue
            self.last_pass, held_max = level, max(p90s)
            since, p90s, lost0 = None, [], a.lost_total[0]
            if phase == "probe":
                probe = self._probe_level(level)
                if probe:
                    level = probe
                    await a.apply(level)
                    self._emit(sig, f"probe {level:.0f}", force=True)
                else:
                    phase, self.probe_top = "confirm", None
                    self._emit(sig, f"confirm {level:.0f}", force=True)
                continue
            if level >= a.max_level:
                phase = "confirm"
                self._emit(sig, "confirm (at max)", force=True)
                continue
            level = self._next_level(level, held_max)
            await a.apply(level)
            self._emit(sig, f"step to {level:.0f}", force=True)

    async def _retreat(self, sig: Signal, level: float, why: str) -> Optional[float]:
        """Shed one resolution unit lower (one group without one); None ends the run."""
        self.retreats += 1
        group = self.actuator.step_floor
        step = self.resolution or group
        most = max(1, round(group / self.resolution)) if self.resolution else self.MAX_RETREATS
        if self.retreats > most or level - step < self.actuator.min_level:
            self._finish(sig, f"not demonstrated: {why} after {self.retreats - 1} step(s) down")
            return None
        level -= step
        await self.actuator.apply(level)
        self._emit(sig, f"fail ({why}), down to {level:.0f}", force=True)
        return level


def _pctl(values, p: float) -> float:
    """Nearest-rank percentile; 0 when empty."""
    if not values:
        return 0.0
    s = sorted(values)
    return s[min(len(s) - 1, max(0, -(-len(s) * p // 100) - 1))]


@dataclass
class JoinTrial:
    """One burst of b joins, or with window_s, b joins per second over it;
    passed only once judged."""
    b: int
    bound_ms: float
    window_s: float = 0.0
    ok: int = 0                 # first object within bound_ms of the start (paced: the pick)
    picked: int = 0             # paced: joiners picked in the window
    sub_ms: list = field(default_factory=list)
    first_ms: list = field(default_factory=list)
    burst_ms: float = 0.0       # start to the last first object within bound
    fault: Optional[str] = None
    passed: bool = False

    @property
    def planned(self) -> int:
        return round(self.b * self.window_s) if self.window_s else self.b

    def judge(self, joins: list, share: float, picked: Optional[int] = None,
              pick_share: float = 1.0) -> None:
        """Take (SUBSCRIBE_OK ms, first object ms) per completed join; paced,
        the joiners picked, of which share must join in bound, and at least
        pick_share of planned picked."""
        self.sub_ms = [s for s, _ in joins]
        self.first_ms = [f for _, f in joins]
        within = [f for f in self.first_ms if f <= self.bound_ms]
        self.ok, self.burst_ms = len(within), max(within, default=0.0)
        self.picked = self.b if picked is None else picked
        if self.fault is None and self.picked < pick_share * self.planned:
            self.fault = "joiners short"
        if self.fault is None and self.ok < share * self.picked:
            self.fault = "joins late or failed"
        self.passed = self.fault is None

    def line(self) -> str:
        verdict = "passed" if self.passed else f"failed ({self.fault or 'run ended'})"
        sub, first = self.sub_ms, self.first_ms
        if self.window_s:
            head = (f"  Join trial:  R={self.b}/s for {self.window_s:g} s {verdict}, "
                    f"{self.ok}/{self.picked} joined within {self.bound_ms:g} ms, "
                    f"{self.picked} of {self.planned} picked")
        else:
            head = (f"  Join trial:  B={self.b} {verdict}, {self.ok}/{self.b} joined "
                    f"within {self.bound_ms:g} ms")
        return (f"{head}, SUBSCRIBE_OK p50/p99 "
                f"{_pctl(sub, 50):.0f}/{_pctl(sub, 99):.0f} ms, first object p50/p99 "
                f"{_pctl(first, 50):.0f}/{_pctl(first, 99):.0f} ms"
                + ("" if self.window_s else f", burst {self.burst_ms:.0f} ms"))


class JoinSearchController(HoldController):
    """Join burst: the most subscribers joining at once that a relay serves
    while an existing audience stays healthy (subs mode).

    Spawns the base audience (the max level), waits for actuator.settled()
    and holds it base_s free of HoldController's faults, judging everyone.
    A trial of B has B eligible joiners redial at once; it passes when
    JOIN_OK_SHARE of them get a first object within join_bound_ms of its
    start and no watcher fault occurs until they are all done. Between
    trials the watchers must run clean for trial_gap_s, within
    RESET_TIMEOUT_S. The search grows B by GROW (GROW_NEAR once first-object
    p99 passes half the bound), at most to join_max and the eligible pool;
    bisects after the first failure; then needs CONFIRMS passes in a row,
    stepping down 10% on a failure, MAX_STEP_DOWNS times at most. A failing
    first trial halves B down to 1. `burst` is the confirmed B or None.
    """

    JOIN_OK_SHARE = 0.99
    WHAT = "join burst"
    GROW, GROW_NEAR = 1.5, 1.2
    CONFIRMS = 3
    MAX_STEP_DOWNS = 3
    RESET_TIMEOUT_S = 30.0
    RESOLVE_SLACK_S = 5.0

    def __init__(self, actuator, state: BenchState, *, b0: int, join_max: Optional[int],
                 join_bound_ms: float, trial_gap_s: float, base_s: float, **kw):
        super().__init__(actuator, state, hold_s=base_s, confirm_s=base_s, **kw)
        self.b0, self.join_max = b0, join_max
        self.join_bound_ms, self.trial_gap_s, self.base_s = join_bound_ms, trial_gap_s, base_s
        self.trials: list = []
        self.burst: Optional[int] = None
        self.confirmed = 0
        self.cap_flag = ""
        self.not_demonstrated: Optional[str] = None
        self._sig: Optional[Signal] = None
        self._no_data = 0
        self._ended = False

    async def _tick(self) -> Optional[Signal]:
        """Wait a tick and observe; None once the run ends."""
        state, a = self.state, self.actuator
        if await self._wait_tick():
            return None
        if self.duration_s is not None and self._now() - self.t0 >= self.duration_s:
            state.ceiling_reason = f"duration cap reached ({self.duration_s:.0f}s)"
            state.stop.set()
            return None
        sig = self._sig = await a.observe()
        self.samples += 1
        state.received_data |= sig.rx_mbps > 0
        self.latency_measured |= sig.latency_known
        self._no_data = self._no_data + 1 if sig.rx_mbps <= 0 else 0
        if self._no_data >= 3 * self._tpr:
            state.failed = True
            state.ceiling_reason = "no data received — subscribe failed or publisher stalled"
            self._emit(sig, "ABORT: rx=0", force=True)
            state.stop.set()
            return None
        self._tally(sig)
        await a.apply(a.max_level)    # reconcile: spawns the next worker
        self._readd(sig)
        return sig

    def _why(self, sig: Signal, lost0: int) -> Optional[str]:
        if sig.rx_mbps <= 0:
            return "no data"
        return self._fault(sig, self._control_p90(sig), lost0)

    def _give_up(self, reason: str) -> None:
        self.not_demonstrated, self._ended = reason, True
        self._finish(self._sig, f"not demonstrated: {reason}")

    def _cap(self) -> int:
        pool = self.actuator.eligible_total
        return pool if self.join_max is None else min(self.join_max, pool)

    async def run(self):
        await self.actuator.apply(self.actuator.max_level)
        if await self._base():
            await self._search()
        if self.burst is None and self.not_demonstrated is None:
            self.not_demonstrated = "run ended"

    async def _base(self) -> bool:
        a, since = self.actuator, None
        lost0 = a.lost_total[0]
        while True:
            sig = await self._tick()
            if sig is None:
                return False
            if not a.settled():
                lost0 = a.lost_total[0]
                self._emit(sig, "settle")
                continue
            why = self._why(sig, lost0)
            if why:
                self.not_demonstrated = f"base audience did not hold: {why}"
                self._finish(sig, f"not demonstrated: base audience did not hold ({why})")
                return False
            since = since or self._now()
            if self._now() - since >= self.base_s:
                return True
            self._emit(sig, "base")

    def _amount(self, b: int) -> str:
        return str(b)

    def _label(self, b: int) -> str:
        return f"B={self._amount(b)}"

    def _start(self, b: int) -> tuple:
        """Start a trial of b; (its JoinTrial, start time, seconds it picks for)."""
        return JoinTrial(b, self.join_bound_ms), self.actuator.start_trial(b), 0.0

    def _judge(self, tr: JoinTrial, view: dict) -> None:
        tr.judge(view['joins'], self.JOIN_OK_SHARE)

    async def _trial(self, b: int) -> JoinTrial:
        """Run one trial and the reset after it; sets _ended if the run ends."""
        a = self.actuator
        lost0 = a.lost_total[0]
        tr, t0, picking_s = self._start(b)
        self.trials.append(tr)
        label = self._label(b)
        self._emit(self._sig, f"trial {label}", force=True)
        from aiomoqt.utils.workers import JOIN_TIMEOUT_S
        deadline = t0 + picking_s + JOIN_TIMEOUT_S + self.RESOLVE_SLACK_S
        while True:
            sig = await self._tick()
            if sig is None:
                tr.fault, self._ended = "run ended", True
                return tr
            tr.fault = tr.fault or self._why(sig, lost0)
            view = a.trial_view()
            if view['resolved'] or self._now() >= deadline:
                break
            self._emit(sig, f"trial {label}")
        self._judge(tr, view)
        self._emit(sig, f"{label} " + ("passed" if tr.passed else f"failed ({tr.fault})"),
                   force=True)
        await self._reset(b)
        return tr

    async def _reset(self, b: int) -> None:
        """Wait for the watchers to run clean for trial_gap_s."""
        a, start, clean = self.actuator, self._now(), None
        lost0 = a.lost_total[0]
        while True:
            sig = await self._tick()
            if sig is None:
                self._ended = True
                return
            now = self._now()
            if self._why(sig, lost0):
                clean, lost0 = None, a.lost_total[0]
            else:
                clean = clean or now
            if clean is not None and now - clean >= self.trial_gap_s:
                return
            if now - start >= self.RESET_TIMEOUT_S:
                self._give_up(f"relay did not recover after {self._label(b)}")
                return
            self._emit(sig, "reset")

    async def _search(self) -> None:
        b, failed_b = self.b0, None
        while True:
            cap = self._cap()
            if cap <= 0:
                self._give_up("no eligible joiners")
                return
            b = min(b, cap)
            last = await self._trial(b)
            if self._ended:
                return
            if last.passed:
                break
            if b <= 1:
                self._give_up(f"{self._label(1)} failed: {last.fault}")
                return
            failed_b, b = b, max(1, b // 2)
        lo, hi, capped = b, failed_b, False
        while hi is None:
            cap = self._cap()
            if lo >= cap:
                capped = True
                break
            near = _pctl(last.first_ms, 99) > 0.5 * self.join_bound_ms
            nxt = min(max(math.ceil(lo * (self.GROW_NEAR if near else self.GROW)), lo + 1), cap)
            last = await self._trial(nxt)
            if self._ended:
                return
            lo, hi = (nxt, hi) if last.passed else (lo, nxt)
        while hi is not None and hi - lo > max(1, math.ceil(0.1 * lo)):
            mid = (lo + hi) // 2
            last = await self._trial(mid)
            if self._ended:
                return
            lo, hi = (mid, hi) if last.passed else (lo, mid)
        for downs in range(self.MAX_STEP_DOWNS + 1):
            for _ in range(self.CONFIRMS):
                last = await self._trial(lo)
                if self._ended:
                    return
                if not last.passed:
                    break
            else:
                self.burst, self.confirmed = lo, self.CONFIRMS
                if capped:
                    at_max = self.join_max is not None and lo >= self.join_max
                    self.cap_flag = " (at --join-max)" if at_max else " (pool-limited)"
                self._finish(self._sig, f"{self.WHAT} of {self._amount(lo)} confirmed"
                                        f"{self.cap_flag}")
                return
            hi, lo, capped = lo, max(1, math.floor(lo * 0.9)), False
        self._give_up(f"confirmation failed after {self.MAX_STEP_DOWNS} step(s) down")


class JoinRateController(JoinSearchController):
    """Sustained join rate: the most new sessions per second a relay serves
    while an existing audience stays healthy (subs mode).

    As JoinSearchController, in joins per second: a trial of R has eligible
    joiners leave and redial as new sessions at R per second for window_s,
    evenly spaced and spread over the workers. It passes when PICK_SHARE of
    R x window_s were picked, JOIN_OK_SHARE of those got a first object
    within join_bound_ms of their pick, and no watcher fault occurred until
    they all resolved. The pool caps R at what its joiners can sustain:
    eligible / (JOINER_DWELL_S + the join bound). `burst` is the confirmed
    rate or None.
    """

    WHAT = "join rate"
    PICK_SHARE = 0.95

    def __init__(self, actuator, state: BenchState, *, window_s: float, **kw):
        super().__init__(actuator, state, **kw)
        self.window_s = window_s

    def _amount(self, r: int) -> str:
        return f"{r}/s"

    def _label(self, r: int) -> str:
        return f"R={self._amount(r)}"

    def _cap(self) -> int:
        from aiomoqt.utils.workers import JOINER_DWELL_S
        pool = self.actuator.eligible_total
        rate = int(pool / (JOINER_DWELL_S + self.join_bound_ms / 1000))
        return rate if self.join_max is None else min(self.join_max, rate)

    def _start(self, r: int) -> tuple:
        t0 = self.actuator.start_rate_trial(r, self.window_s)
        return JoinTrial(r, self.join_bound_ms, window_s=self.window_s), t0, self.window_s

    def _judge(self, tr: JoinTrial, view: dict) -> None:
        tr.judge(view['joins'], self.JOIN_OK_SHARE, picked=view['picked'],
                 pick_share=self.PICK_SHARE)

    def confirmed_trials(self) -> list:
        """The trials that confirmed the rate."""
        done = [t for t in self.trials if t.passed and t.b == self.burst]
        return done[-self.confirmed:] if self.confirmed else []


class JoinBurstController(JoinSearchController):
    """One burst of joins per size, in order, each measured (subs mode).

    The audience is the max level and only watches. It is held base_s, then
    runs clean for trial_gap_s between bursts, both at least BEFORE_S so that
    every burst has its time before. A fault during a burst is noted and the
    burst measured all the same. A burst that measured nothing, or a size
    not reached, fails the run.
    """

    RESET_TIMEOUT_S = 90.0

    def __init__(self, actuator, state: BenchState, *, sizes: tuple,
                 trial_gap_s: float, base_s: float, **kw):
        super().__init__(actuator, state, b0=sizes[0], join_max=None, join_bound_ms=0.0,
                         trial_gap_s=max(trial_gap_s, _burst.BEFORE_S),
                         base_s=max(base_s, _burst.BEFORE_S), **kw)
        self.sizes = tuple(sizes)
        self.bursts: list = []

    async def _search(self) -> None:
        for i, b in enumerate(self.sizes):
            if i:
                await self._reset(self.sizes[i - 1])
            if self._ended or not await self._measure(b):
                return
        self._finish(self._sig, f"{len(self.bursts)} bursts measured")

    async def _measure(self, b: int) -> bool:
        """False once the run ends."""
        a = self.actuator
        lost0 = a.lost_total[0]
        result = a.start_burst(b)
        self.bursts.append(result)
        self._emit(self._sig, f"burst B={b}", force=True)
        while True:
            sig = await self._tick()
            if sig is None:
                result.fault = result.fault or "run ended"
                return False
            if self._now() >= result.t:
                result.fault = result.fault or self._why(sig, lost0)
            if result.complete or self._now() >= result.t + _burst.REPORT_BY_S:
                break
            self._emit(sig, f"burst B={b}")
        for line in result.lines():
            print(line, flush=True)
        return True

    async def run(self):
        self.actuator.start_joiners()
        await super().run()
        if (len(self.bursts) < len(self.sizes)
                or any(b.invalid() for b in self.bursts)):
            self.state.failed = True


async def run_loopback_server(args, state: BenchState):
    """Server publishes bench.load at a rate controlled by state.rate_ops.

    On each SUBSCRIBE, create a PublishedTrack whose rate is driven by
    the controller via an in-process sync task that polls
    state.rate_ops and mutates track.rate.
    """

    async def _on_subscribe(session, msg):
        # PublishedTrack.rate is AGGREGATE across subgroups (the track
        # divides by num_subgroups in its send loop) — pass rate_ops
        # straight through.
        from aiomoqt.utils.workers import bench_track
        track = bench_track(
            session,
            dict(namespace=args.namespace, trackname=args.trackname,
                 object_size=args.scenario.object_size,
                 group_size=args.group_size, **_video_cfg(args)),
            rate=state.rate_ops,
            num_subgroups=args.scenario.subgroups,
        )
        # Silence the per-track stats printer — we print our own.
        track._quiet = True
        track._stats_header_printed = True
        ok = session.subscribe_ok(request_msg=msg)
        track.track_alias = ok.track_alias
        track._generating = True

        async def _rate_sync():
            last = -1.0
            last_bytes = track._total_bytes
            last_t = time.monotonic()
            tick = 0
            while not state.stop.is_set():
                await asyncio.sleep(0.05)
                if state.rate_ops != last:
                    track.rate = state.rate_ops
                    last = state.rate_ops
                tick += 1
                if tick >= 20:  # ~1s at 50ms tick
                    tick = 0
                    now = time.monotonic()
                    cur_bytes = track._total_bytes
                    dt = now - last_t
                    if dt > 0:
                        state.tx_rate_mbps = (cur_bytes - last_bytes) \
                            * 8.0 / (dt * 1e6)
                    last_t = now
                    last_bytes = cur_bytes

        sync = asyncio.create_task(_rate_sync())
        try:
            await track.generate(session, ok.track_alias)
        finally:
            sync.cancel()
            try:
                await sync
            except (asyncio.CancelledError, Exception):
                pass

    server = MOQTServer(
        host="localhost", port=args.port,
        certificate=args.cert, private_key=args.key,
        path="",
        **_cli.transport_kwargs(args, listen=True, dials=True),
    )
    server.register_handler(
        MOQTMessageType.SUBSCRIBE, partial(_on_subscribe))
    return await server.serve()


# ---------------------------------------------------------------------------
# Client: subscriber role, feeds LiveStats that the controller reads
# ---------------------------------------------------------------------------

async def run_subscriber_client(host: str, port: int, path: str,
                                use_quic: bool, verify_tls: bool,
                                args,
                                state: BenchState,
                                stats: LiveStats):
    client = MOQTClient(
        host, port,
        path=path,
        use_quic=use_quic,
        verify_tls=verify_tls,
        supported_drafts=args.draft,
        **_cli.transport_kwargs(args),
    )
    try:
        async with client.connect() as session:
            await session.client_session_init()
            deadline = time.monotonic() + 15.0
            track = None
            while time.monotonic() < deadline and not state.stop.is_set():
                track = SubscribedTrack(
                    session,
                    namespace=args.namespace,
                    trackname=args.trackname,
                    on_object=stats.on_object,
                )
                stats.timing = track.timing
                try:
                    await track.subscribe()
                    break
                except Exception as e:
                    msg = str(e)
                    if "code=4" in msg or "does not exist" in msg \
                            or "no such namespace" in msg:
                        await asyncio.sleep(0.3)
                        continue
                    raise
            else:
                print(f"  subscriber error: publisher never announced "
                      f"{args.namespace}/{args.trackname} within 15s")
                state.stop.set()
                return
            while not state.stop.is_set():
                await asyncio.sleep(0.2)
            session.close()
    except Exception as e:
        print(f"  subscriber error: {e}")
        state.stop.set()


# ---------------------------------------------------------------------------
# Main orchestrator
# ---------------------------------------------------------------------------

def _join_sizes(text: str) -> list:
    return [int(b) for b in text.split(",")]


def _step_subs(text: str):
    """argparse type: a subscriber count, or 'auto'."""
    if text == "auto":
        return text
    try:
        return int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"an integer above 0, or auto: {text!r}")


def _use_step_subs(args, k: int) -> None:
    """Set --step-subs to k, and the group interval --ramp-rate gives it."""
    args.step_subs = k
    if args.ramp_rate is not None:
        args.group_interval = k / args.ramp_rate


def parse_args():
    p = argparse.ArgumentParser(
        add_help=False,
        description="aiomoqt adaptive bench — feedback-driven bitrate ramp",
    )
    p.add_argument("-s", "--object-size", type=int, default=4096,
                   metavar="B", action=_cli.StoreGiven,
                   help="bytes per MoQT object (default: 4096)")
    p.add_argument("-P", "--streams", type=_cli.positive_int, default=1,
                   action=_cli.StoreGiven,
                   help="parallel subgroup streams (default: 1)")
    p.add_argument("-g", "--group-size", type=int, default=4096,
                   dest="group_size", action=_cli.StoreGiven,
                   help="objects per group (default: 4096)")
    _cli.add_video(p)
    _cli.add_side_tracks(p)
    p.add_argument("-D", "--datagram", action=_cli.StoreTrueGiven,
                   help="With --video --audio: the audio track as "
                        "ObjectDatagrams")
    p.add_argument("--start-mbps", type=float, default=10.0,
                   help="initial aggregate bitrate (default: 10)")
    p.add_argument("--step-mbps", type=float, default=10.0,
                   help="ramp step size (default: 10)")
    p.add_argument("--max-mbps", type=float, default=10000.0,
                   help="bw-mode cap; the run holds there until -t "
                        "(default: 10000)")
    p.add_argument("--interval", type=float, default=5.0,
                   metavar="SECONDS",
                   help="controller tick period seconds (default: 5)")
    _cli.add_session(p)
    _cli.add_keepalive(p)
    p.add_argument("-N", "--namespace", default="aiomoqt",
                   help="MoQT namespace (default: aiomoqt)")
    p.add_argument("-T", "--trackname", default=None,
                   help="MoQT trackname (default: adaptive-bench-<rand4>)")
    pub_mode = p.add_mutually_exclusive_group()
    pub_mode.add_argument("--pub-ns", action="store_true",
                          dest="pub_ns",
                          help="publish via PUB_NS only")
    pub_mode.add_argument("--pub-both", action="store_true",
                          dest="pub_both",
                          help="publish via PUB_NS+PUBLISH")
    p.add_argument("relay_url", metavar="URL", nargs="?", default=None,
                   type=endpoint_url,
                   help="Relay URL — moqt://host[:port] = raw QUIC, "
                        "https://host[:port][/path] = WebTransport. "
                        "Omit for the self-hosted loopback self-test.")
    p.add_argument("--loopback", action="store_true",
                   help="Explicitly select the loopback self-test "
                        "(the default when no URL is given)")
    p.add_argument("--loopback-port", type=int, default=None,
                   metavar="PORT",
                   help="Loopback listen port (default: 4435)")
    p.add_argument("--mp", action="store_true", dest="mp_loopback",
                   help="Loopback self-test: run publisher and subscriber "
                        "in separate processes (a single process is "
                        "GIL-bound). Relay runs always do.")
    p.add_argument("--role", choices=("both", "pub", "sub"),
                   default="both",
                   help="Which end(s) this process runs (default: both). "
                        "Splitting across hosts is subs-mode only: there "
                        "the publisher is fixed-rate and the whole "
                        "control loop lives on the subscriber side.")
    p.add_argument("--cert", default=CERT)
    p.add_argument("--key", default=KEY)
    p.add_argument("--report", metavar="PATH",
                   help="write per-sample metrics as CSV to PATH; with a list "
                        "of --join-burst sizes, also each burst's figures to "
                        "PATH.bursts.json")
    p.add_argument("--latency-threshold", type=int, default=100,
                   metavar="MS", dest="latency_threshold",
                   help="p90 latency SLA in ms; back off after 2 intervals "
                        "over (default: 100)")
    _cli.add_delivery_timeout(p)
    p.add_argument("--backoff-factor", type=float, default=0.9,
                   dest="backoff_factor", metavar="F",
                   help="multiplicative back-off factor on ceiling signal "
                        "(default: 0.9). Set closer to 1.0 for gentler steps.")
    p.add_argument("--shortfall-ratio", type=float, default=0.85,
                   dest="shortfall_ratio", metavar="R",
                   help="flag shortfall when achieved/commanded < R "
                        "(default: 0.85)")
    p.add_argument("--mode", choices=["bw", "subs"], default="bw",
                   help="ramp axis: bandwidth (default) or subscriber count")
    p.add_argument("--start-subs", type=int, default=1,
                   help="subs-mode: initial subscriber count (default: 1)")
    p.add_argument("--step-subs", type=_step_subs, default=1, metavar="N|auto",
                   help="subs-mode: subscribers per group (default: 1). "
                        "Also the batch size: one worker process hosts a "
                        "group of this many self-healing subscriptions on one "
                        "picoquic thread, each with its own source port. "
                        "auto: sized before the ramp so each worker's Python "
                        f"thread takes about {CPU_TARGET_SHARE:g} of a core, "
                        "from one probe worker of the size the track's object "
                        "rate and size suggest; no more workers than the "
                        "host's CPUs. With auto or a number, a worker that "
                        f"stays over {CPU_WARN_SHARE:g} of a core gets one "
                        "WARNING.")
    p.add_argument("--max-subs", type=int, default=200,
                   help="subs-mode: cap; the run holds there until -t "
                        "(default: 200)")
    p.add_argument("--sub-mbps", type=float, default=10.0,
                   action=_cli.StoreGiven,
                   help="subs-mode: fixed per-track publisher bitrate "
                        "(default: 10 Mbps; with --video, the profile's)")
    p.add_argument("-R", "--ramp-rate", type=float, default=None, metavar="SUBS/S",
                   help="subs-mode: new subscribers per second, added one "
                        "group (--step-subs) at a time. Default: one group "
                        "per --interval.")
    p.add_argument("--spread", type=float, default=None, metavar="F",
                   help="with --ramp-rate: share of each group's slot, 0 to "
                        "1, its joins spread over. 1 (default) spaces joins "
                        "evenly; 0 opens the group at once.")
    p.add_argument("-j", type=float, default=None, dest="group_interval",
                   metavar="SECONDS", help=argparse.SUPPRESS)
    p.add_argument("-S", "--stagger", type=float, default=None,
                   metavar="SECONDS", help=argparse.SUPPRESS)
    # CLI names from FilterType enum: kebab-case of the member name.
    # NEXT_GROUP_START → next-group-start, LATEST_OBJECT → latest-object,
    # etc. ABSOLUTE_START/RANGE are enumerated here but rejected below
    # because they require a Start Location we don't plumb yet.
    filter_choices = {
        f.name.lower().replace("_", "-"): f for f in FilterType
    }
    p.add_argument("--sub-filter",
                   choices=sorted(filter_choices),
                   default="latest-object",
                   help="subscribe filter (default: latest-object). "
                        "'next-group-start' skips current-group replay "
                        "some relays do on latest-object.")
    p.add_argument("-d", "--debug", action="store_true")
    p.add_argument("-t", "--duration", type=int, default=0,
                   metavar="SECONDS",
                   help="run time; the run ends after this many seconds, "
                        "holding at --max-mbps / --max-subs once there. "
                        "0 (default): until Ctrl-C.")
    p.add_argument("--exit", dest="exit_on", choices=("max", "sustained"),
                   default=None, metavar="COND",
                   help="also end the run on COND; -t still applies. max: "
                        "on reaching --max-mbps / --max-subs, without "
                        "holding there, or at the first back-off if that "
                        "comes sooner. sustained (with --hold): once the "
                        "level is confirmed.")
    p.add_argument("--hold", type=float, default=0, metavar="SECONDS",
                   help="subs-mode: step and hold instead of ramping. Hold "
                        "each step SECONDS, drop back to the last passing "
                        "level on the first bad tick, confirm it for "
                        "--confirm, then hold it to the end (default: 0, ramp)")
    p.add_argument("--confirm", type=float, default=30, metavar="SECONDS",
                   help="with --hold: seconds the final level must hold "
                        "to count (default: 30)")
    p.add_argument("--reset-on-stall", action="store_true",
                   help="with --hold: when a level does not recover, first drop "
                        "every viewer and rejoin, for a relay that does not shed "
                        "late work (default: step down instead)")
    p.add_argument("--resolution", type=int, default=None, metavar="N",
                   help="with --hold: after the first failed step, probe the "
                        "gap below it in halves down to N subscribers before "
                        "confirming, and step down by N after a failed "
                        "confirmation (default: a quarter of --step-subs; "
                        "--step-subs or more: whole groups, no probing)")
    p.add_argument("--join-burst", type=_join_sizes, default=None,
                   metavar="B0[,B,...]",
                   help="subs-mode: find the largest burst of subscribers joining "
                        "at once. Hold --max-subs for --base-s, then have B "
                        "joiners redial together, from B0 up, bisecting after "
                        "the first failure and confirming 3x; --start-subs is "
                        "ignored. With several sizes, measure one burst of each "
                        "in order instead: --max-subs viewers watch throughout, "
                        "and B new ones join three quarters into a group, stay "
                        "11 s and leave (default: off)")
    p.add_argument("--join-rate", type=int, default=None, metavar="R0",
                   help="subs-mode: find the most new sessions per second a relay "
                        "sustains. Hold --max-subs for --base-s, then have "
                        "joiners leave and redial as new sessions at R per second "
                        "for --join-rate-s, from R0 up, bisecting after the first "
                        "failure and confirming 3x; each joiner also asks for the "
                        "current group's cached media (as --join-cached); "
                        "--start-subs is ignored (default: off)")
    p.add_argument("--join-rate-s", type=float, default=30, metavar="SECONDS",
                   help="with --join-rate: seconds each rate is held (default: 30)")
    p.add_argument("--join-cached", action="store_true",
                   help="with --join-burst: joiners also ask for the current "
                        "group's cached media, with a joining FETCH, or a fill "
                        "from draft 20 (default: off; always on with --join-rate)")
    p.add_argument("--join-max", type=int, default=None, metavar="N",
                   help="with --join-burst: largest burst to try; with "
                        "--join-rate: highest rate (default: what the eligible "
                        "joiner pool allows)")
    p.add_argument("--join-bound", type=int, default=1000, metavar="MS",
                   help="with --join-burst or --join-rate: a join counts only "
                        "with its first object within MS of the burst, or of its "
                        "redial (default: 1000)")
    p.add_argument("--trial-gap", type=float, default=5, metavar="SECONDS",
                   help="with --join-burst or --join-rate: seconds the watchers "
                        "must run clean between trials; with --hold: seconds with "
                        "no subscribers after a failure (default: 5)")
    p.add_argument("--base-s", type=float, default=30, metavar="SECONDS",
                   help="with --join-burst or --join-rate: seconds the base "
                        "audience must hold first (default: 30)")
    p.add_argument("--watchers", type=float, default=0.25, metavar="SHARE",
                   help="with --join-burst or --join-rate: share of each group's "
                        "subscribers never cycled, whose health the trials are "
                        "judged on; the rest join (default: 0.25)")
    p.add_argument("--viewer-session-analytics", choices=VIEWER_ANALYTICS,
                   default=None,
                   help="subs mode, each viewer's .session/analytics. "
                        "sub: subscribe to the relay's reports about its "
                        "session (aiomoqt-relay --session-analytics) and "
                        "count them, per row as rpt in/s. pub: publish its "
                        "own, served to a relay that subscribes to them "
                        "(aiomoqt-relay --collect-session-analytics) and "
                        "never PUBLISHed by the viewer, counted as rpt "
                        "out/s. both: sub and pub, and the viewer reads the "
                        "relay's report request: it PUBLISHes its reports "
                        "when asked, every max(interval, the relay's ask) "
                        "(default: off)")
    p.add_argument("--viewer-session-analytics-interval", type=float,
                   default=None, metavar="SECONDS",
                   help="with --viewer-session-analytics pub or both: "
                        "seconds between a viewer's own reports; with both, "
                        "longer when the relay's reports ask for longer. "
                        "0.5 or more suits most runs: each report costs the "
                        "viewer and the relay per session "
                        f"(default: {REPORT_INTERVAL_S:g})")
    _cli.add_logging(p)
    _cli.add_help(p)
    args = p.parse_args()

    # Addressing: a URL says where to dial; loopback options say what to
    # bind. Never both — silent precedence hides which mode you got.
    if args.relay_url and (args.loopback or args.loopback_port is not None):
        p.error("--loopback/--loopback-port are self-test options and "
                "cannot be "
                "combined with a URL — a URL says where to dial, "
                "loopback options say what to bind")

    if args.duration < 0:
        p.error("-t/--duration: seconds, or 0 for no limit")
    _cli.check_delivery_timeout(p, args)
    if args.delivery_timeout and (args.mode != "subs" or args.role == "pub"):
        p.error("--delivery-timeout is for subs-mode viewers: --mode subs, "
                "not --role pub")
    if args.exit_on == "max" and args.role == "pub":
        p.error("--exit max: --role pub has no max to reach")
    auto = args.step_subs == "auto"
    if auto and (args.mode != "subs" or args.role == "pub"):
        p.error("--step-subs auto sizes the subs-mode viewer workers: "
                "--mode subs, not --role pub")
    if not auto and args.step_subs < 1:
        p.error("--step-subs: above 0")
    if not (math.isfinite(args.interval) and args.interval > 0):
        p.error("--interval: seconds, above 0 and finite")
    if args.hold < 0 or args.confirm <= 0:
        p.error("--hold and --confirm: seconds")
    if args.resolution is not None and (args.resolution < 1 or not args.hold):
        p.error("--resolution: subscribers, above 0, with --hold")
    if args.reset_on_stall and not args.hold:
        p.error("--reset-on-stall needs --hold")
    if min(args.trial_gap, args.base_s, args.join_bound) <= 0:
        p.error("--trial-gap, --base-s and --join-bound: positive")
    if not 0 < args.watchers < 1:
        p.error("--watchers: a share between 0 and 1")
    if args.ramp_rate is not None and args.ramp_rate <= 0:
        p.error("--ramp-rate: new subscribers per second, above 0")
    if args.ramp_rate is not None and args.mode != "subs":
        p.error("--ramp-rate is subs-mode only")
    if args.spread is not None and args.ramp_rate is None:
        p.error("--spread needs --ramp-rate")
    if args.spread is not None and not 0 <= args.spread <= 1:
        p.error("--spread: a share from 0 to 1")
    if args.ramp_rate is not None and (args.group_interval is not None
                                       or args.stagger is not None):
        p.error("--ramp-rate replaces -j and -S/--stagger; drop them")
    if args.ramp_rate is not None:
        args.stagger = (1.0 if args.spread is None else args.spread) / args.ramp_rate
    elif args.stagger is None:
        args.stagger = 0.1
    elif not args.stagger >= 0:
        p.error("-S/--stagger: seconds, 0 or more")
    sizes = args.join_burst or []
    args.join_sizes = tuple(sizes) if len(sizes) > 1 else ()
    args.join_burst = sizes[0] if sizes else None
    if args.join_rate is not None and args.join_burst is not None:
        p.error("--join-rate and --join-burst: one search per run")
    if args.join_cached and args.join_burst is None and args.join_rate is None:
        p.error("--join-cached needs --join-burst")
    if args.join_rate is not None:
        if args.join_rate < 1 or args.join_rate_s <= 0:
            p.error("--join-rate: at least 1 per second, over a positive --join-rate-s")
        if args.sub_filter != "latest-object":
            p.error("--join-rate joins at the latest object; drop --sub-filter")
        args.join_cached = True
    if args.join_cached and args.sub_filter != "latest-object":
        p.error("--join-cached joins at the latest object; drop --sub-filter")
    search = ("--join-burst" if args.join_burst is not None
              else "--join-rate" if args.join_rate is not None else None)
    if args.join_burst is not None:
        if min(sizes) < 1:
            p.error("--join-burst: a burst of at least 1")
        if args.join_sizes and args.join_max is not None:
            p.error("--join-max bounds the search; drop it with a list of sizes")
        if args.join_max is not None and args.join_max < args.join_burst:
            p.error("--join-max: at least --join-burst")
    if args.join_rate is not None and args.join_max is not None \
            and args.join_max < args.join_rate:
        p.error("--join-max: at least --join-rate")
    if search:
        if args.mode != "subs":
            p.error(f"{search} is subs-mode only")
        if args.hold:
            p.error(f"{search} runs its own trials; drop --hold")
        if args.exit_on:
            p.error(f"{search} ends with its result; drop --exit")
    if args.hold and args.mode != "subs":
        p.error("--hold is subs-mode only")
    if args.hold and args.exit_on == "max":
        p.error("--hold confirms its own end; use --exit sustained, not max")
    if args.exit_on == "sustained" and not args.hold:
        p.error("--exit sustained needs --hold")
    analytics = args.viewer_session_analytics
    interval = args.viewer_session_analytics_interval
    if analytics and (args.mode != "subs" or args.role == "pub"):
        p.error("--viewer-session-analytics is for subs-mode viewers: "
                "--mode subs, not --role pub")
    if interval is not None and analytics not in ANALYTICS_PUB:
        p.error("--viewer-session-analytics-interval: with "
                "--viewer-session-analytics pub or both")
    if interval is not None:
        try:
            report_interval_ms(interval)
        except ValueError:
            p.error("--viewer-session-analytics-interval: finite, "
                    "1 ms or more (rounded to whole ms)")
    if interval is None:
        args.viewer_session_analytics_interval = REPORT_INTERVAL_S

    # Splitting the run across hosts is subs-mode only. In subs mode the
    # publisher is fixed-rate and the controller's only actuator is the
    # subscriber worker count, so the whole loop closes on the sub side.
    # In bw mode the controller actuates the PUBLISHER's rate while
    # measuring at the subscriber; split those and the loop is cut.
    if args.role != "both" and args.mode == "bw":
        p.error("--role is subs-mode only: in bw mode the controller "
                "actuates the publisher's rate but measures at the "
                "subscriber, so a split run is an open loop. Use "
                "--mode subs, or run bw mode with --role both. "
                "(Planned: actuate over the MoQT control plane itself "
                "— subscribe/unsubscribe rate-encoded or additive "
                "layer tracks — so no out-of-band channel is needed.)")

    # Latency is recv_clock - peer send timestamp: split across hosts it
    # carries their clock offset, so the controller acts on p90 over a
    # running baseline instead (AIMDController skew_safe).
    args.skew_safe_signals = args.role != "both"

    args.sub_filter = filter_choices[args.sub_filter]
    if args.sub_filter in (FilterType.ABSOLUTE_START,
                           FilterType.ABSOLUTE_RANGE):
        p.error(f"--sub-filter {args.sub_filter.name.lower()} requires "
                "a Start Location which is not yet plumbed; use "
                "latest-object or next-group-start.")

    if not args.pub_ns and not args.pub_both:
        args.pub_both = True

    _cli.check_side_tracks(p, args)
    if args.datagram:
        p.error("-D applies only with --video --audio")
    if args.trackname is None:
        args.trackname = f"adaptive-bench-{uuid.uuid4().hex[:4]}"

    if args.video:
        # A profile has a fixed bitrate: nothing for bw mode to ramp.
        if args.mode != "subs":
            p.error("--video is subs-mode only: bw mode ramps the "
                    "publisher's bitrate, which a video profile fixes")
        if "sub_mbps" in _cli.given(args):
            p.error("--video sets the track's bitrate; drop --sub-mbps")
        _cli.check_video(p, args)
        args.sub_mbps = (args.object_size * 8 * args.video_fps / 1e6
                         + _cli.side_tracks_mbps(args.side_tracks))

    args.step_subs_auto = auto
    if auto:
        rate = (args.video_fps if args.video
                else args.sub_mbps * 1e6 / (8 * args.object_size))
        _use_step_subs(args, step_subs_estimate(
            rate, args.object_size, args.max_subs, tuple(args.side_tracks)))
    else:
        _use_step_subs(args, args.step_subs)

    args.scenario = Scenario(
        object_size=args.object_size,
        subgroups=args.streams,
        start_mbps=args.start_mbps,
        step_mbps=args.step_mbps,
        max_mbps=args.max_mbps,
        interval_s=args.interval,
        settle_s=15.0,
    )
    return args


def _video_cfg(args) -> dict:
    """Worker config keys for a --video publisher; empty without one."""
    if not args.video:
        return {}
    return dict(video=args.video, video_fps=args.video_fps,
                side_tracks=args.side_tracks,
                audio_per_group=args.audio_frames_per_group)


def _print_banner(args):
    sc = args.scenario
    pub_mode = ("PUB-BOTH" if args.pub_both
                else "PUB-NS" if args.pub_ns
                else "PUBLISH")
    draft_s = f"draft-{args.draft}" if args.draft else "draft-auto"
    print("─" * 68)
    print("  aiomoqt adaptive bench")
    print("─" * 68)
    print(f"  host:               {platform.node()} ({platform.machine()})")
    print(f"  cpu:                {cpu_summary()}")
    if args.relay_url:
        from aiomoqt.utils.url import parse_relay_url
        relay = parse_relay_url(args.relay_url)
        transport = "QUIC" if relay.use_quic else "H3/WebTransport"
        print(f"  relay:              {args.relay_url} ({transport}/{draft_s})")
    elif args.mp_loopback:
        print(f"  relay:              loopback self-test, mp ({draft_s})")
    else:
        print(f"  relay:              loopback self-test ({draft_s})")
    print(f"  trackname:          {args.namespace}/{args.trackname}")
    publish_parts = [pub_mode,
                     (f"video={args.video} gop={args.group_size}"
                      f" obj={sc.object_size}B mean" if args.video
                      else f"obj={sc.object_size}B"),
                     f"P={sc.subgroups}"]
    if args.mode == "subs":
        publish_parts.append(f"rate={args.sub_mbps:.1f}Mbps")
    print(f"  publish:            {', '.join(publish_parts)}")
    if args.mode == "subs":
        cli_name = args.sub_filter.name.lower().replace("_", "-")
        print(f"  subscribe filter:   {cli_name}")
    if getattr(args, "step_subs_auto", False):
        print(f"  step subs:          auto, from a probe worker of "
              f"{args.step_subs} before the ramp")
    if getattr(args, "delivery_timeout", 0):
        print(f"  delivery timeout:   {args.delivery_timeout} ms per viewer; "
              f"what it drops is counted as shed")
    if getattr(args, "hold", 0):
        res = (f"{args.resolution}" if args.resolution is not None
               else "a quarter of a group")
        print(f"  step and hold:      {args.hold:g} s per step, "
              f"{args.confirm:g} s to confirm, resolved to {res} subs")
    if getattr(args, "join_sizes", None):
        print(f"  join bursts:        {', '.join(map(str, args.join_sizes))} joining "
              f"{args.max_subs} watching, {'with' if args.join_cached else 'without'} "
              f"cached media")
    elif getattr(args, "join_rate", None):
        top = f"R={args.join_max}/s" if args.join_max else "the pool"
        print(f"  join rate:          {args.max_subs} subs (--start-subs ignored) held "
              f"{args.base_s:g} s, then {args.join_rate_s:g} s per rate from "
              f"R={args.join_rate}/s to {top}, bound {args.join_bound:g} ms, gap "
              f"{args.trial_gap:g} s, {args.watchers:.0%} watchers, cached media")
    elif getattr(args, "join_burst", None):
        top = f"B={args.join_max}" if args.join_max else "the pool"
        print(f"  join search:        {args.max_subs} subs (--start-subs ignored) held "
              f"{args.base_s:g} s, then bursts from B={args.join_burst} to {top}, "
              f"bound {args.join_bound:g} ms, gap {args.trial_gap:g} s, "
              f"{args.watchers:.0%} watchers"
              + (", cached media" if args.join_cached else ""))
    analytics = getattr(args, "viewer_session_analytics", None)
    if analytics:
        every = getattr(args, "viewer_session_analytics_interval",
                        REPORT_INTERVAL_S)
        does = (["subscribe to the relay's .session/analytics (rpt in/s)"]
                if analytics in ANALYTICS_SUB else []) + (
            [f"publish their own every {every:g} s (rpt out/s)"]
            if analytics in ANALYTICS_PUB else [])
        print(f"  session analytics:  viewers {' and '.join(does)}")
    print(f"  latency threshold:  {args.latency_threshold:.0f} ms"
          + (" over baseline (split hosts)" if args.skew_safe_signals
             else ""))
    print(f"  transport:          {_cli.describe_transport(args)}")
    print("─" * 68)
    print()
    print()


def latency_unmeasured(state: BenchState, controller) -> bool:
    """Data flowed but no interval had a latency sample, so no level the
    controller reached is latency-qualified."""
    return state.received_data and not controller.latency_measured


def _print_summary(state: BenchState, controller, samples: int, args):
    unit = controller.actuator.unit
    unmeasured = latency_unmeasured(state, controller)
    qual = " — throughput only, latency unmeasured" if unmeasured else ""
    print()
    print("═" * 68)
    if unit == "Mbps":
        from aiomoqt.utils.format import fmt_bps
        print(f"  High-water:  {fmt_bps(controller.high_water * 1e6)} "
              f"(rx delivered){qual}")
    elif not isinstance(controller, HoldController):
        print(f"  High-water:  {controller.high_water:.1f} {unit}{qual}")
    if unmeasured:
        print("  Latency:     unmeasured — no object carried a usable "
              "send timestamp")
    if isinstance(controller, JoinBurstController):
        print(f"  Measured:    {sum(not b.invalid() for b in controller.bursts)} of "
              f"{len(controller.sizes)} bursts")
    elif isinstance(controller, JoinRateController):
        for trial in controller.trials:
            print(trial.line())
        done = controller.confirmed_trials()
        if controller.burst is not None and done:
            first = [f for t in done for f in t.first_ms]
            print(f"  Join rate:   {controller.burst}/s sustained for "
                  f"{controller.window_s:g} s over {controller.actuator.max_level:.0f} "
                  f"viewers, {sum(t.picked for t in done)} new sessions, first object "
                  f"p50/p99 {_pctl(first, 50):.0f}/{_pctl(first, 99):.0f} ms "
                  f"(confirmed {controller.confirmed}x){controller.cap_flag}")
        else:
            print(f"  Join rate:   not demonstrated "
                  f"({controller.not_demonstrated or 'run ended'})")
    elif isinstance(controller, JoinSearchController):
        for trial in controller.trials:
            print(trial.line())
        if controller.burst is not None:
            print(f"  Join burst:  {controller.burst} subscribers at once "
                  f"(confirmed {controller.confirmed}x){controller.cap_flag}")
        else:
            print(f"  Join burst:  not demonstrated "
                  f"({controller.not_demonstrated or 'run ended'})")
    elif isinstance(controller, HoldController):
        if controller.sustained:
            level, p90 = controller.sustained
            print(f"  Sustained:   {level:.0f} {unit}, held "
                  f"{controller.held_s:.0f} s, p90 max {p90:.0f} ms, "
                  f"0 objects lost")
        else:
            print("  Sustained:   not demonstrated")
            if controller.last_pass is not None:
                print(f"  Last step:   {controller.last_pass:.0f} {unit} held "
                      f"{controller.hold_s:g} s, unconfirmed")
    elif controller.pivots:
        print(f"  Equilibrium: {controller.eq_level:.1f} {unit} "
              f"({len(controller.pivots)} pivots)")
    elif controller.held_at_max:
        print(f"  Equilibrium: not reached — held at max "
              f"{controller.actuator.max_level:g} {unit} with no back-off")
    else:
        print("  Equilibrium: not reached — no ramp/back-off pivot "
              "(ended while still climbing)")
    if state.ceiling_reason:
        print(f"  Reason:      {state.ceiling_reason}")
    refused = getattr(controller.actuator, 'refused_total', 0)
    if refused:
        print(f"  Refused:     {refused} subscribes by the relay "
              f"({controller.actuator.refused_reason})")
    lost_total = getattr(controller.actuator, 'lost_total', None)
    if lost_total is not None:
        lost, got = lost_total
        shed = (getattr(controller.actuator, 'shed_total', None)
                if getattr(controller.actuator, 'delivery_timeout_ms', 0) else None)
        seen = lost + got + (shed[0] if shed else 0)
        pct = 100 * lost / seen if seen else 0.0
        print(f"  Lost:        {lost} objects ({pct:.2f}%), whole groups "
              f"included" + ("; shed apart" if shed else ""))
        if shed:
            n, groups, streams = shed
            print(f"  Shed:        {n} objects ({100 * n / seen if seen else 0.0:.2f}%) "
                  f"under the delivery timeout: {groups} whole groups "
                  f"skipped, {streams} streams reset DELIVERY_TIMEOUT")
        losing = "losing objects" + (" (lost or shed)" if shed else "")
        for what, (n, of) in ((losing, controller.peak_lossy),
                              ("over the threshold", controller.peak_late),
                              ("missing a track", controller.peak_starved)):
            if n:
                print(f"  Not counted: peak {n} of {of} subscribers {what}")
    if controller.wanted_mbps:
        print(f"  Delivered:   "
              f"{100 * controller.delivered_mbps / controller.wanted_mbps:.1f}% "
              f"of the subscribed viewers' rate")
    viewers = getattr(controller.actuator, 'viewer_total', None)
    last = getattr(controller, 'last_sig', None)
    if viewers and last is not None and (any(viewers) or last.refused_total
                                         or last.idle_subs):
        ended, readds, redials = viewers
        why = getattr(controller.actuator, 'ended_reason', None)
        print(f"  Viewers:     {last.target_subs} asked, {last.active_subs} live, "
              f"{last.idle_subs} idle at the end; {ended} ended by the relay"
              + (f" ({why})" if why else "")
              + f", {last.refused_total} SUBSCRIBEs refused, {readds} re-added "
              f"on their sessions, {redials} redials after a lost session")
    auto_step = getattr(controller.actuator, 'auto_step', None)
    if auto_step is not None:
        print(f"  Step subs:   {auto_step.text()}")
    hot = getattr(controller.actuator, 'cpu_warned', None)
    if hot:
        print(f"  Workers:     {len(hot)} with the Python thread over "
              f"{CPU_WARN_SHARE:g} of a core")
    print(f"  Samples:     {samples}")
    print(f"  Host:        {cpu_summary()}")
    print("═" * 68)



async def _run_fixed_publisher(args) -> int:
    """--role pub: publish one fixed-rate track and hold it open for
    --duration. The controller lives on the --role sub host."""
    from aiomoqt.utils.workers import MP_CTX as mp
    from aiomoqt.utils.workers import pub_worker_entry

    stop = mp.Event()
    events_q = mp.Queue(maxsize=10000)
    rate_q = mp.Queue(maxsize=8)
    cfg = dict(
        relay_url=args.relay_url,
        namespace=args.namespace, trackname=args.trackname,
        draft=args.draft, insecure=args.insecure, force_quic=False,
        object_size=args.scenario.object_size,
        group_size=args.group_size,
        num_subgroups=args.scenario.subgroups,
        **_video_cfg(args),
        initial_rate_ops=args.scenario.aggregate_ops(args.sub_mbps),
        pub_ns=args.pub_ns, pub_both=args.pub_both,
        debug=args.debug,
        **_cli.transport_kwargs(args),
    )
    proc = mp.Process(target=pub_worker_entry,
                      args=(cfg, stop, rate_q, events_q), daemon=True)
    proc.start()
    print(f"  role=pub — publishing {args.namespace}/{args.trackname} "
          f"at {args.sub_mbps} Mbps; run the subscriber host with:")
    shape = (f"--video {args.video} -g {args.group_size}" if args.video
             else f"--sub-mbps {args.sub_mbps}")
    for name, *_ in args.side_tracks:
        shape += f" --{name}"
    print(f"    moq-adaptive-bench {args.relay_url} --mode subs "
          f"--role sub -N {args.namespace} -T {args.trackname} {shape}")
    published = failed = interrupted = False

    def drain_health():
        nonlocal published, failed
        from queue import Empty
        while True:
            try:
                event = events_q.get_nowait()
            except Empty:
                break
            if event.get('kind') == 'pub_stats':
                published = True
            elif event.get('kind') == 'pub_health':
                published |= event.get('state') == 'published'
                failed |= event.get('state') == 'failed'

    try:
        deadline = (time.monotonic() + args.duration
                    if args.duration else None)
        while proc.is_alive():
            drain_health()
            if failed:
                break
            if deadline and time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.5)
    except (KeyboardInterrupt, asyncio.CancelledError):
        interrupted = True
    finally:
        stop.set()
        proc.join(timeout=5.0)
        if proc.is_alive():
            proc.terminate()
            proc.join(timeout=2.0)
        drain_health()
        for q in (events_q, rate_q):
            q.cancel_join_thread()
    print("  publisher stopped")
    if interrupted:
        return 130
    return int(failed or not published or proc.exitcode != 0)


async def main():
    args = parse_args()
    _print_banner(args)

    relay_mode = args.relay_url is not None
    # Default to loopback self-test if neither mode flag given
    loopback_port = args.loopback_port or 4435
    _cli.apply_logging(args)
    if not relay_mode and not args.cert and not args.key:
        args.cert, args.key = ensure_self_signed()
    if not relay_mode and (not args.cert or not args.key):
        print("  error: TLS cert/key not found. Set --cert / --key or place "
              "cert.pem/key.pem under <project>/certs/",
              file=sys.stderr)
        return 2

    state = BenchState()
    stats = LiveStats(object_size=args.scenario.object_size,
                      window_s=max(args.scenario.interval_s, 2.0))
    state.target_mbps = args.scenario.start_mbps
    state.rate_ops = args.scenario.aggregate_ops(args.scenario.start_mbps)

    csv_file = None
    csv_writer = None
    if args.report:
        csv_file = open(args.report, "w", newline="")
        csv_writer = csv.writer(csv_file)
        # bw: the subscriber's windowed latency; subs: the worst slot's in
        # the last reports, and tick_p90_ms across the tick (acted on).
        lat_cols = (["win_mean_ms", "win_p90_ms"] if args.mode == "bw"
                    else ["worst_mean_ms", "worst_p90_ms"])
        csv_writer.writerow([
            "t_monotonic", "target_mbps", "tx_mbps", "rx_mbps",
            *lat_cols, "loss_pct", *CPU_FIELDS,
            *([] if args.mode == "bw" else ["tick_p90_ms"]),
            *(["reports_rx_per_s", "reports_served_per_s"]
              if args.viewer_session_analytics else []),
            *(["shed_pct"] if args.delivery_timeout else []),
        ])

    mp_cleanup_queues: list = []
    if args.mode == "subs":
        if not relay_mode:
            print("  error: --mode subs requires a relay URL "
                  "(loopback self-test is bw-only)", file=sys.stderr)
            return 2
        if args.role == "pub":
            # Publisher-only half of a split run: fixed-rate, no
            # controller. The subscriber host runs --role sub with the
            # same -N/-T/--sub-mbps and closes the loop there.
            return await _run_fixed_publisher(args)
        # Publisher runs fixed-rate; fold sub-mbps into scenario so the
        # in-process publisher emits at that rate.
        args.scenario.start_mbps = args.sub_mbps
        state.target_mbps = args.sub_mbps
        state.rate_ops = args.scenario.aggregate_ops(args.sub_mbps)
        actuator = SubsActuator(
            args.relay_url,
            args.namespace, args.trackname,
            args.draft, args.insecure, force_quic=False,
            min_subs=1, max_subs=args.max_subs,
            start_subs=args.start_subs, step_subs=args.step_subs,
            object_size=args.scenario.object_size,
            per_sub_mbps=args.sub_mbps,
            side_tracks=args.side_tracks,
            sub_filter=args.sub_filter,
            interval_s=args.scenario.interval_s,
            stagger=args.stagger,
            shortfall_ratio=args.shortfall_ratio,
            transport_options=_cli.transport_kwargs(args),
            # Split hosts: absolute latency carries their clock offset.
            slot_latency_ms=(0.0 if args.skew_safe_signals
                             else args.latency_threshold),
            join_burst=args.join_burst is not None or args.join_rate is not None,
            watchers=args.watchers,
            join_sizes=args.join_sizes,
            join_cached=args.join_cached,
            sparse_tracks=('catalog',) if args.catalog else (),
            lat_min_us=SKEW_LAT_MIN_US if args.skew_safe_signals else None,
            session_analytics=args.viewer_session_analytics,
            session_analytics_interval=args.viewer_session_analytics_interval,
            delivery_timeout_ms=args.delivery_timeout,
        )
    else:
        # BW mode. SP loopback runs publisher + subscriber as in-process
        # asyncio tasks (fast smoke test, GIL-bound). Relay mode and
        # --mp-loopback spawn them in separate processes so neither
        # blocks the other's loop — single-process coupling masks
        # real stack tail latency and caps throughput at one core.
        mp_loopback = (not relay_mode) and args.mp_loopback
        if relay_mode or mp_loopback:
            from aiomoqt.utils.workers import MP_CTX as mp
            from aiomoqt.utils.workers import (
                pub_worker_entry, sub_worker_entry, loopback_server_entry,
            )
            mp_stop_event = mp.Event()
            mp_rate_q = mp.Queue(maxsize=128)
            mp_events_q = mp.Queue(maxsize=10000)
            mp_cleanup_queues.extend([mp_rate_q, mp_events_q])
            if mp_loopback:
                # Server proc replaces the relay+pub_proc pair: it both
                # listens for the subscriber and generates data on
                # subscribe (acts as publisher). Sub proc connects to
                # localhost over WT.
                sub_relay_url = (
                    f"https://localhost:{loopback_port}/")
                # Self-test: server and sub must agree on a draft. The WT
                # client auto-resolves to the newest draft (d16), so pin
                # the server to match.
                mp_draft = args.draft if args.draft is not None else 16
                pub_cfg = dict(
                    host="localhost", port=loopback_port,
                    cert=args.cert, key=args.key, path="",
                    draft=mp_draft,
                    namespace=args.namespace,
                    trackname=args.trackname,
                    object_size=args.scenario.object_size,
                    group_size=args.group_size,
                    num_subgroups=args.scenario.subgroups,
                    **_video_cfg(args),
                    initial_rate_ops=args.scenario.aggregate_ops(
                        args.scenario.start_mbps),
                    debug=args.debug,
                    **_cli.transport_kwargs(args, listen=True, dials=True),
                )
                sub_cfg = dict(
                    sub_id=0,
                    relay_url=sub_relay_url,
                    namespace=args.namespace,
                    trackname=args.trackname,
                    draft=mp_draft,
                    insecure=True,  # loopback self-signed cert
                    force_quic=False,
                    sub_filter=int(FilterType.LATEST_OBJECT),
                    debug=args.debug,
                    **_cli.transport_kwargs(args),
                )
                pub_proc = mp.Process(
                    target=loopback_server_entry,
                    args=(pub_cfg, mp_stop_event, mp_rate_q, mp_events_q),
                    daemon=True,
                )
            else:
                pub_cfg = dict(
                    relay_url=args.relay_url,
                    namespace=args.namespace,
                    trackname=args.trackname,
                    draft=args.draft,
                    insecure=args.insecure,
                    force_quic=False,
                    object_size=args.scenario.object_size,
                    group_size=args.group_size,
                    num_subgroups=args.scenario.subgroups,
                    **_video_cfg(args),
                    initial_rate_ops=args.scenario.aggregate_ops(
                        args.scenario.start_mbps),
                    pub_ns=args.pub_ns,
                    pub_both=args.pub_both,
                    debug=args.debug,
                    keylogfile=(f"{args.keylogfile}.pub"
                                if args.keylogfile else None),
                    **_cli.transport_kwargs(args),
                )
                sub_cfg = dict(
                    sub_id=0,
                    relay_url=args.relay_url,
                    namespace=args.namespace,
                    trackname=args.trackname,
                    draft=args.draft,
                    insecure=args.insecure,
                    force_quic=False,
                    sub_filter=int(FilterType.LATEST_OBJECT),
                    debug=args.debug,
                    keylogfile=(f"{args.keylogfile}.sub"
                                if args.keylogfile else None),
                    **_cli.transport_kwargs(args),
                )
                pub_proc = mp.Process(
                    target=pub_worker_entry,
                    args=(pub_cfg, mp_stop_event, mp_rate_q, mp_events_q),
                    daemon=True,
                )
            sub_proc = mp.Process(
                target=sub_worker_entry,
                args=(sub_cfg, mp_stop_event, mp_events_q),
                daemon=True,
            )
        else:
            mp_stop_event = mp_rate_q = mp_events_q = None
            pub_proc = sub_proc = None
        actuator = BWActuator(
            state, stats, args.scenario,
            shortfall_ratio=args.shortfall_ratio,
            mp_pub_proc=pub_proc, mp_sub_proc=sub_proc,
            mp_rate_queue=mp_rate_q, mp_events_queue=mp_events_q,
            mp_stop_event=mp_stop_event,
        )
    # Subs mode adds a group (--step-subs) every group interval while rows
    # print every --interval; BW mode ticks at --interval (tick_s=None).
    hold = (dict(hold_s=args.hold, confirm_s=args.confirm, reset_gap_s=args.trial_gap,
                 exit_sustained=args.exit_on == "sustained", resolution=args.resolution,
                 reset_on_stall=args.reset_on_stall)
            if args.hold else {})
    kind = HoldController if hold else AIMDController
    if args.join_burst is not None:
        kind, hold = JoinSearchController, dict(
            b0=args.join_burst, join_max=args.join_max, join_bound_ms=args.join_bound,
            trial_gap_s=args.trial_gap, base_s=args.base_s)
    if args.join_rate is not None:
        kind, hold = JoinRateController, dict(
            b0=args.join_rate, join_max=args.join_max, join_bound_ms=args.join_bound,
            trial_gap_s=args.trial_gap, base_s=args.base_s, window_s=args.join_rate_s)
    if args.join_sizes:
        kind, hold = JoinBurstController, dict(
            sizes=args.join_sizes, trial_gap_s=args.trial_gap, base_s=args.base_s)
    controller = kind(
        actuator, state,
        **hold,
        interval_s=args.scenario.interval_s,
        writer=csv_writer,
        latency_threshold_ms=args.latency_threshold,
        backoff_factor=args.backoff_factor,
        duration_s=args.duration,
        exit_at_max=args.exit_on == "max",
        tick_s=(args.group_interval if args.mode == "subs" else None),
        skew_safe=args.skew_safe_signals,
    )

    server = None
    pub_task = None
    sub_task = None
    # Subs-mode isolated publisher (own process). Distinct names from the
    # BW-mode pub_proc/sub_proc above — reusing `pub_proc` here clobbered
    # the BW start gate, dropping BW relay runs into this subs branch
    # (publisher started, but no subscriber → rx stays 0).
    subs_pub_proc = None
    subs_pub_stop = None
    lag_task = None
    interrupted = False
    try:
        if relay_mode or (args.mode == "bw" and args.mp_loopback):
            if args.mode == "bw" and pub_proc is not None and sub_proc is not None:
                # Multiprocess: pub and sub each in their own process.
                # Sequence the spawn — publisher must reach 'published'
                # before the subscriber subscribes, otherwise the relay
                # races the subscribe against the announce and replies
                # SubscribeOk + SubscribeDone(upstream disconnect)
                # before the publisher's track is registered.
                pub_proc.start()
                # Wait up to 5s for pub_health: published — drain
                # events into the actuator's pre-published peek path.
                from queue import Empty
                deadline = time.monotonic() + 5.0
                published = False
                while time.monotonic() < deadline and not published:
                    try:
                        ev = mp_events_q.get(timeout=0.1)
                    except Empty:
                        continue
                    if (ev.get('kind') == 'pub_health'
                            and ev.get('state') == 'published'):
                        published = True
                        break
                    # Re-queue any non-target event so the actuator's
                    # observe() drains them later.
                    mp_events_q.put(ev)
                if not published:
                    print("  warning: publisher didn't report "
                          "'published' within 5s; subscribing anyway "
                          "— may race", file=sys.stderr)
                sub_proc.start()
                await asyncio.sleep(0.3)
            elif args.role == "sub":
                # Split run: the publisher is on the other host at a
                # fixed --sub-mbps. Nothing to spawn here; the actuator
                # ramps sub workers against the track it publishes.
                print(f"  role=sub — expecting an external publisher on "
                      f"{args.namespace}/{args.trackname} at "
                      f"{args.sub_mbps} Mbps")
            else:
                # Subs mode: publisher in its OWN process. As an
                # in-process task it shared the parent event loop with
                # the controller's per-worker stats drain; past ~600
                # subs that drain monopolized the loop (measured loop
                # lag spiking to 500ms+), starved the publisher task,
                # and the relay reset it. Isolating it removes the
                # coupling. Sub workers are still spawned by
                # SubsActuator; the publisher runs at a fixed
                # --sub-mbps rate (no rate_queue updates needed).
                from aiomoqt.utils.workers import MP_CTX as mp
                from aiomoqt.utils.workers import pub_worker_entry
                subs_pub_stop = mp.Event()
                pub_events_q = mp.Queue(maxsize=10000)
                pub_rate_q = mp.Queue(maxsize=8)
                mp_cleanup_queues.extend([pub_events_q, pub_rate_q])
                pub_cfg = dict(
                    relay_url=args.relay_url,
                    namespace=args.namespace,
                    trackname=args.trackname,
                    draft=args.draft,
                    insecure=args.insecure,
                    force_quic=False,
                    object_size=args.scenario.object_size,
                    group_size=args.group_size,
                    num_subgroups=args.scenario.subgroups,
                    **_video_cfg(args),
                    initial_rate_ops=args.scenario.aggregate_ops(
                        args.sub_mbps),
                    pub_ns=args.pub_ns,
                    pub_both=args.pub_both,
                    debug=args.debug,
                    **_cli.transport_kwargs(args),
                )
                subs_pub_proc = mp.Process(
                    target=pub_worker_entry,
                    args=(pub_cfg, subs_pub_stop, pub_rate_q, pub_events_q),
                    daemon=True,
                )
                subs_pub_proc.start()
                # Wait for 'published' before subs subscribe, else the
                # relay races subscribe against announce.
                from queue import Empty
                deadline = time.monotonic() + 5.0
                published = False
                while time.monotonic() < deadline and not published:
                    # Non-blocking poll: get_nowait + await sleep yields
                    # to the loop. A blocking get(timeout=) would stall
                    # the event loop for the whole deadline if the
                    # publisher is slow (or the relay is down).
                    try:
                        ev = pub_events_q.get_nowait()
                    except Empty:
                        await asyncio.sleep(0.1)
                        continue
                    if (ev.get("kind") == "pub_health"
                            and ev.get("state") == "published"):
                        published = True
                        break
                if not published:
                    print("  warning: publisher didn't report "
                          "'published' within 5s; subscribing anyway "
                          "— may race", file=sys.stderr)
                await asyncio.sleep(0.3)
        else:
            args.port = loopback_port  # server code still reads args.port
            server = await run_loopback_server(args, state)
            await asyncio.sleep(0.3)
            sub_task = asyncio.create_task(run_subscriber_client(
                "localhost", loopback_port, "", False, False,
                args, state, stats))

        # Loop-lag probe (AIOMOQT_LOOP_LAG=1): measures how late the
        # parent event loop services a 0.1s timer. In subs mode the
        # publisher task and the 590-worker stats drain share this one
        # loop; if lag climbs with sub count and spikes when the
        # publisher resets, the wall is single-loop tail latency
        # (harness coupling), not the pico/mvfst stacks. Prints peak +
        # mean lag each report interval.
        if os.environ.get("AIOMOQT_LOOP_LAG") == "1":
            async def _loop_lag_probe():
                period = 0.1
                report_every = args.interval
                peak = 0.0
                acc = 0.0
                n = 0
                t_last = time.monotonic()
                t_report = t_last
                while not state.stop.is_set():
                    await asyncio.sleep(period)
                    now = time.monotonic()
                    lag = (now - t_last) - period
                    t_last = now
                    if lag > 0:
                        peak = max(peak, lag)
                        acc += lag
                        n += 1
                    if now - t_report >= report_every:
                        mean = (acc / n * 1000) if n else 0.0
                        print(f"  [loop-lag] peak={peak * 1000:.1f}ms "
                              f"mean={mean:.1f}ms over {report_every:.0f}s")
                        peak = acc = 0.0
                        n = 0
                        t_report = now
            lag_task = asyncio.create_task(_loop_lag_probe())

        if args.mode == "subs" and args.step_subs_auto:
            try:
                choice = await actuator.probe_step_subs(
                    args.step_subs, usable_cpus())
            except asyncio.CancelledError:
                interrupted = True
            else:
                _use_step_subs(args, choice.size)
                controller.restart(args.group_interval)
                logger.info("BENCH: step-subs auto chose size=%d: %s",
                            choice.size, choice.text())
                print(f"  step subs:          {choice.text()}")
                print()
        if type(controller) is HoldController and args.resolution is None:
            controller.resolution = max(1, args.step_subs // 4)
        if not interrupted:
            ctrl_task = asyncio.create_task(controller.run())
            try:
                await ctrl_task
            except asyncio.CancelledError:
                interrupted = True
    finally:
        state.stop.set()
        if lag_task is not None:
            lag_task.cancel()
        for t in (sub_task, pub_task):
            if t is None:
                continue
            try:
                await asyncio.wait_for(t, timeout=5.0)
            except asyncio.TimeoutError:
                t.cancel()
            except Exception:
                pass
        try:
            await actuator.shutdown()
        except Exception:
            pass
        # Subs-mode publisher process: signal stop, then join/terminate.
        if subs_pub_stop is not None:
            try:
                subs_pub_stop.set()
            except Exception:
                pass
        if subs_pub_proc is not None:
            try:
                subs_pub_proc.join(timeout=5.0)
                if subs_pub_proc.is_alive():
                    subs_pub_proc.terminate()
                    subs_pub_proc.join(timeout=2.0)
            except Exception:
                pass
        # BW-mode mp queues: detach feeder threads so atexit doesn't
        # block on Queue.put_thread joins after a pub/sub child has
        # been terminated mid-write.
        for q in mp_cleanup_queues:
            try:
                q.cancel_join_thread()
                q.close()
            except Exception:
                pass
        if server is not None:
            server.close()
        if csv_file:
            csv_file.close()
        if args.report and args.join_sizes:
            with open(f"{args.report}.bursts.json", "w") as f:
                json.dump([b.record() for b in controller.bursts], f, indent=1)
        _print_summary(state, controller, controller.samples, args)
    if interrupted:
        return 130
    return int(state.failed or not state.received_data)


def cli():
    """Console entry point (moq-adaptive-bench)."""
    try:
        sys.exit(_cli.run(main(), sigterm=True))
    except KeyboardInterrupt:
        print("\n  Interrupted.")
        sys.exit(130)


if __name__ == "__main__":
    cli()
