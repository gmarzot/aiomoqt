"""aiomoqt load_sim — MoQT relay load SIMULATOR (not a bench).

Simulates a realistic population against a relay: a matrix of
publishers and churning per-track audiences, for exercising relay
session handling and analytics/dashboards. It reports what it did
(populations, join/leave rates, delivery sanity) — it does not
measure throughput ceilings or latency floors; use pub_bench /
sub_bench / adaptive_bench for that.

Publishers (namespaces x tracks) run on bitrate profiles with a
start/duration timeline; per-track subscriber GROUPS evolve each second:

  join   — ramp toward the group target at join_rate subs/s, tapering as
           the group fills
  churn  — fractional random departures per second, escalating as the
           stream ages (churn_rate * (1 + progress))
  exodus — accelerating departures in the final leave_early seconds of
           the publisher's scheduled duration

Departed capacity is refilled by the join engine while the stream is
live, so populations breathe rather than monotonically drain.

Process layout: one process per publisher track; subscriber groups are
sharded into host processes (--subs-per-proc each) that maintain a
dynamic set of one-connection-per-subscriber slots under command-queue
control. The relay sees each subscriber as a distinct QUIC session.

Scenario file (JSON):

  {
    "relay": "moqt://localhost:4444",          // optional; -r overrides
    "publishers": [
      {"namespace": "conf-main", "track": "keynote",
       "profile": "1080p_high",                // or bitrate_kbps [+ fps]
       "start_delay": 0, "duration": 600, "streams": 1}
    ],
    "subscribers": [                           // >1 group per track is fine
      {"namespace": "conf-main", "track": "keynote", "subs": 50,
       "join_rate": 10, "join_delay": 0, "churn_rate": 0.02,
       "leave_early": 60, "leave_rate": 5},
      {"namespace": "conf-main",               // "tracks" instead of "track":
       "tracks": ["catalog", "video", "audio"],  // all on one session
       "subs": 20, "join_rate": 2}
    ]
  }

A "tracks" group's subscriber is live once every track has subscribed and
leaves when any of them closes; its timeline follows the first track. It
expects the sum of its tracks' rates, and fails if any track falls below
the delivery floor or receives nothing.

Split roles across hosts by running the same scenario with --role pub on
the publisher box and --role sub elsewhere (start within a few seconds
of each other; the subscribe retry window absorbs the skew).

`python -m aiomoqt.tools.load_sim --example` prints a demo scenario.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import io
import json
import logging
import math
import random
import signal
import sys
import time
from collections import deque
from pathlib import Path
from typing import Any, Dict, List

from aiomoqt.client import MOQTClient
from aiomoqt.media.broadcast import delivery_timeout_params
from aiomoqt.track import SubscribedTrack
from aiomoqt.types import FilterType
from aiomoqt.utils import cli as _cli
from aiomoqt.utils.cli import endpoint_url
from aiomoqt.utils.url import parse_relay_url
from aiomoqt.utils.format import fmt_bps
from aiomoqt.utils.hostinfo import CPU_FIELDS, cpu_fields, cpu_summary
from aiomoqt.utils.stats import TrackStats, follow_shed

from aiomoqt.utils.workers import (
    _bridge_stop_event,
    _post,
    _setup_quiet_logging,
    _stats_options,
    _transport_options,
    apply_compat,
    pub_worker_entry,
    MP_CTX,
    SUBSCRIBE_RETRY_WINDOW_S,
    retry_wait,
    SUBSCRIBE_EACH_TIMEOUT_S,
    STATS_INTERVAL_S,
    wait_tracks_end,
)

TICK_S = 1.0
# Grace after the last publisher ends before the controller stops
# subscriber shards that a relay is still holding open.
SUBS_DRAIN_GRACE_S = 5.0
# A group fails below this fraction of rate x live-subscriber-seconds.
EXPECTED_FLOOR = 0.5
# Each track must also reach EXPECTED_FLOOR over every RECENT_S window
# that owed at least RECENT_MIN_OBJS objects, so one that stops mid-run fails.
RECENT_S = 10.0
RECENT_MIN_OBJS = 5
CMD_POLL_S = 0.1
# Join commands in flight count against the group target until the host
# reports an outcome; expire unanswered ones so a wedged shard can't
# block the join engine forever.
PENDING_JOIN_TTL_S = SUBSCRIBE_RETRY_WINDOW_S + 10.0

# Bitrate ladder (bits/sec, fps). Matches common media rungs; publishers
# may instead give explicit bitrate_kbps [+ fps] or object_size + rate.
PROFILES = {
    "4k":         (15_300_000, 30),
    "1080p_high": (6_200_000, 30),
    "1080p":      (4_600_000, 30),
    "720p_high":  (2_600_000, 30),
    "720p":       (1_900_000, 30),
    "480p":       (1_100_000, 30),
    "360p":       (660_000, 30),
    "mobile":     (450_000, 15),
}

EXAMPLE_SCENARIO = {
    "_comment": "load_sim demo — 3 namespaces, 6 tracks, ~200 peak subs",
    "relay": "moqt://localhost:4444",
    "publishers": [
        {"namespace": "conf-main", "track": "keynote",
         "profile": "1080p_high", "start_delay": 0, "duration": 480},
        {"namespace": "conf-main", "track": "panel",
         "profile": "720p_high", "start_delay": 10, "duration": 420},
        {"namespace": "conf-aux", "track": "qna",
         "profile": "480p", "start_delay": 45, "duration": 240},
        {"namespace": "conf-aux", "track": "field",
         "profile": "mobile", "start_delay": 30, "duration": 300},
        {"namespace": "security", "track": "cam-1",
         "profile": "720p", "start_delay": 5, "duration": 460},
        {"namespace": "security", "track": "cam-2",
         "profile": "360p", "start_delay": 20, "duration": 380},
    ],
    "subscribers": [
        {"namespace": "conf-main", "track": "keynote", "subs": 60,
         "join_rate": 8, "join_delay": 0, "churn_rate": 0.02,
         "leave_early": 60, "leave_rate": 6},
        {"namespace": "conf-main", "track": "keynote", "subs": 25,
         "join_rate": 4, "join_delay": 15, "churn_rate": 0.05,
         "leave_early": 90, "leave_rate": 4},
        {"namespace": "conf-main", "track": "panel", "subs": 30,
         "join_rate": 5, "join_delay": 5, "churn_rate": 0.02,
         "leave_early": 45, "leave_rate": 4},
        {"namespace": "conf-aux", "track": "qna", "subs": 25,
         "join_rate": 6, "join_delay": 5, "churn_rate": 0.03,
         "leave_early": 30, "leave_rate": 5},
        {"namespace": "conf-aux", "track": "field", "subs": 15,
         "join_rate": 3, "join_delay": 5, "churn_rate": 0.04,
         "leave_early": 30, "leave_rate": 3},
        {"namespace": "security", "track": "cam-1", "subs": 20,
         "join_rate": 4, "join_delay": 0, "churn_rate": 0.01,
         "leave_early": 20, "leave_rate": 3},
        {"namespace": "security", "track": "cam-2", "subs": 10,
         "join_rate": 2, "join_delay": 10, "churn_rate": 0.04,
         "leave_early": 20, "leave_rate": 2},
    ],
}


# ---------------------------------------------------------------------------
# Subscriber group host worker — one process, dynamic slot set.
# Commands on cmd_queue:  ('add', n) | ('remove', n) | ('stop',)
# Events on events_queue (all tagged group/shard):
#   {'kind':'evt','ev': 'joined'|'join_failed'|'left'|'ended'|'died', ...}
#   {'kind':'group_stats', 'live', 'dt', 'rx_bytes', 'rx_objs' (over dt),
#    'lat_p90_ms', 'lat_p99_ms', 'total_bytes', 'total_objs', ...}
#   every STATS_INTERVAL_S; with a delivery timeout also 'lost' and
#   'shed': the objects its subscribers missed, by cause
# ---------------------------------------------------------------------------

async def _slot_task(cfg, relay, slot, events_q, group, shard,
                     start_delay: float):
    """One subscriber lifetime: connect, subscribe (retrying while the
    publisher's announce propagates), receive until told to leave or the
    track ends, close. No self-heal — the controller's join engine is
    the refill path, so every death is visible as a leave+join on the
    relay, which is the point of a dashboard load test."""
    stop_ev: asyncio.Event = slot["stop"]
    if start_delay > 0:
        try:
            await asyncio.wait_for(stop_ev.wait(), timeout=start_delay)
            slot["done"] = True
            _post(events_q, {"kind": "evt", "ev": "join_cancelled",
                             "group": group, "shard": shard})
            return
        except asyncio.TimeoutError:
            pass

    def _receiver(stats: TrackStats):
        def _on_object(msg, size_bytes, recv_time_us, group_id=None,
                       subgroup_id=None, *_args, **_kw):
            stats.on_object(msg, size_bytes, recv_time_us, group_id,
                            subgroup_id)
        return _on_object

    outcome = "died"
    detail = None
    try:
        client = MOQTClient(
            relay.host, relay.port,
            path=relay.path or "",
            use_quic=relay.use_quic,
            verify_tls=not cfg.get("insecure", False),
            supported_drafts=cfg.get("draft"),
            keylog_filename=cfg.get("keylogfile"),
            libquicr_compat=apply_compat(cfg.get("compat")),
            **_transport_options(cfg),
        )
        async with client.connect() as session:
            await session.client_session_init()
            timeout_ms = cfg.get("delivery_timeout_ms") or 0
            deadline = time.monotonic() + SUBSCRIBE_RETRY_WINDOW_S
            tracks = []
            last_err = None
            for name in cfg["tracknames"]:
                stats: TrackStats = slot["stats"][name]
                subscribed = False
                while time.monotonic() < deadline and not stop_ev.is_set():
                    track = SubscribedTrack(
                        session, cfg["namespace"], trackname=name,
                        on_object=_receiver(stats),
                    )
                    stats.timing = track.timing
                    try:
                        await track.subscribe(
                            timeout=SUBSCRIBE_EACH_TIMEOUT_S,
                            filter_type=FilterType(cfg.get(
                                "sub_filter", FilterType.LATEST_OBJECT)),
                            parameters=delivery_timeout_params(
                                session, timeout_ms),
                        )
                        if timeout_ms:
                            follow_shed(track, stats)
                        subscribed = True
                        break
                    except Exception as e:
                        if await retry_wait(e, stop_ev):
                            continue
                        m = str(e)
                        last_err = m
                        # Transient: the track is not up yet, or two joins
                        # raced the relay's forwarder setup. Both clear on
                        # a retry inside the window.
                        if ("code=4" in m or "does not exist" in m
                                or "no such namespace" in m
                                or "forwarder" in m):
                            await asyncio.sleep(0.3)
                            continue
                        break
                if not subscribed:
                    break
                tracks.append(track)
            if len(tracks) < len(cfg["tracknames"]):
                # Stopped mid-join is a cancellation, not a failure.
                ev = "join_cancelled" if stop_ev.is_set() else "join_failed"
                _post(events_q, {"kind": "evt", "ev": ev,
                                 "group": group, "shard": shard,
                                 "why": last_err})
                outcome = "reported"   # finally must not post again
                session.close()
                return
            slot["live"] = True
            _post(events_q, {"kind": "evt", "ev": "joined",
                             "group": group, "shard": shard})
            outcome = await wait_tracks_end(tracks, stop_ev) or "left"
            session.close()
    except Exception as e:
        if not slot["live"]:
            outcome = ("join_cancelled" if stop_ev.is_set()
                       else "join_failed")
        # str() of some exceptions (TimeoutError) is empty.
        detail = f"{type(e).__name__}: {e}"
    finally:
        was_live = slot["live"]
        slot["live"] = False
        slot["done"] = True
        if outcome != "reported" and (
                was_live
                or outcome in ("died", "join_failed", "join_cancelled")):
            _post(events_q, {"kind": "evt", "ev": outcome,
                             "group": group, "shard": shard,
                             "why": detail})


async def _group_host_task(cfg, mp_stop_event, cmd_q, events_q):
    group = cfg["group"]
    shard = cfg["shard"]
    stagger = float(cfg.get("stagger", 0.05))
    relay = parse_relay_url(cfg["relay_url"],
                            force_quic=cfg.get("force_quic", False))
    stop_ev = _bridge_stop_event(mp_stop_event)
    slots: Dict[int, Dict[str, Any]] = {}
    next_sid = 0
    shed = bool(cfg.get("delivery_timeout_ms"))

    def _new_stats() -> TrackStats:
        opts = _stats_options(cfg)
        return (TrackStats(group_loss=True, shed=True, **opts) if shed
                else TrackStats(**opts))

    def _spawn(delay: float):
        nonlocal next_sid
        sid = next_sid
        next_sid += 1
        slot = {"stop": asyncio.Event(),
                "stats": {n: _new_stats() for n in cfg["tracknames"]},
                "live": False, "done": False, "task": None}
        slot["task"] = asyncio.create_task(
            _slot_task(cfg, relay, slot, events_q, group, shard, delay))
        slots[sid] = slot

    async def _cmd_loop():
        while not stop_ev.is_set():
            try:
                cmd = cmd_q.get_nowait()
            except Exception:
                await asyncio.sleep(CMD_POLL_S)
                continue
            if cmd[0] == "add":
                for i in range(int(cmd[1])):
                    _spawn(i * stagger)
            elif cmd[0] == "remove":
                # Live slots first (a visible leave), then pending joins.
                want = int(cmd[1])
                victims = [s for s in slots.values()
                           if s["live"] and not s["stop"].is_set()]
                if len(victims) < want:
                    victims += [s for s in slots.values()
                                if not s["live"] and not s["done"]
                                and not s["stop"].is_set()]
                for s in victims[:want]:
                    s["stop"].set()
            elif cmd[0] == "stop":
                stop_ev.set()

    reaped_bytes = 0
    reaped_objs = 0
    reaped_lost = reaped_shed = 0
    reaped_track_objs = {n: 0 for n in cfg["tracknames"]}

    async def _stats_loop():
        nonlocal reaped_bytes, reaped_objs, reaped_lost, reaped_shed
        last_t = time.monotonic()
        while not stop_ev.is_set():
            await asyncio.sleep(STATS_INTERVAL_S)
            now = time.monotonic()
            dt, last_t = now - last_t, now
            # Reap finished slots, folding their cumulative totals into
            # the group's running counters so departed subscribers keep
            # counting toward total_bytes.
            for sid in [k for k, s in slots.items() if s["done"]]:
                for name, st in slots[sid]["stats"].items():
                    snap = st.snapshot()
                    reaped_bytes += snap["total_bytes"]
                    reaped_objs += snap["total_objs"]
                    reaped_lost += snap.get("loss", 0)
                    reaped_shed += snap.get("shed", 0)
                    reaped_track_objs[name] += snap["total_objs"]
                del slots[sid]
            rx_bytes = rx_objs = live = 0
            total_bytes = reaped_bytes
            total_objs = reaped_objs
            lost, shed_objs = reaped_lost, reaped_shed
            track_objs = dict(reaped_track_objs)
            worst_p90 = worst_p99 = 0.0
            for s in slots.values():
                for name, st in s["stats"].items():
                    snap = st.snapshot()
                    rx_bytes += snap["rx_bytes"]
                    rx_objs += snap["rx_objs"]
                    total_bytes += snap["total_bytes"]
                    total_objs += snap["total_objs"]
                    lost += snap.get("loss", 0)
                    shed_objs += snap.get("shed", 0)
                    track_objs[name] += snap["total_objs"]
                    worst_p90 = max(worst_p90, snap["lat_p90_ms"])
                    worst_p99 = max(worst_p99, snap["lat_p99_ms"])
                if s["live"]:
                    live += 1
            _post(events_q, {
                "kind": "group_stats", "group": group, "shard": shard,
                "live": live, "dt": dt,
                "rx_bytes": rx_bytes, "rx_objs": rx_objs,
                "lat_p90_ms": worst_p90, "lat_p99_ms": worst_p99,
                "total_bytes": total_bytes,
                "total_objs": total_objs, "track_objs": track_objs,
                "t": time.monotonic(),
                **({"lost": lost, "shed": shed_objs} if shed else {}),
            })

    cmd_task = asyncio.create_task(_cmd_loop())
    stats_task = asyncio.create_task(_stats_loop())
    await stop_ev.wait()
    for s in slots.values():
        s["stop"].set()
    tasks = [s["task"] for s in slots.values() if s["task"]]
    if tasks:
        await asyncio.wait(tasks, timeout=5.0)
    for t in (cmd_task, stats_task, *tasks):
        t.cancel()
    for t in (cmd_task, stats_task, *tasks):
        try:
            await t
        except (asyncio.CancelledError, Exception):
            pass


def group_host_entry(cfg, mp_stop_event, cmd_q, events_q):
    """Process entrypoint for a subscriber group shard."""
    _setup_quiet_logging(cfg.get("logdir"),
                         f"grp-{cfg['group']}-{cfg['shard']}",
                         cfg.get("debug", False))
    try:
        asyncio.run(_group_host_task(cfg, mp_stop_event, cmd_q, events_q))
    except KeyboardInterrupt:
        pass


# ---------------------------------------------------------------------------
# Scenario model
# ---------------------------------------------------------------------------

class PubSpec:
    def __init__(self, cfg: dict, dscale: float):
        self.namespace = cfg["namespace"]
        self.track = cfg["track"]
        self.key = f"{self.namespace}/{self.track}"
        if "profile" in cfg:
            if cfg["profile"] not in PROFILES:
                raise ValueError(f"unknown profile {cfg['profile']!r}; "
                                 f"choose from {sorted(PROFILES)}")
            bps, fps = PROFILES[cfg["profile"]]
        else:
            bps = int(cfg["bitrate_kbps"]) * 1000
            fps = int(cfg.get("fps", 30))
        self.bps = bps
        self.fps = float(cfg.get("rate", fps))
        self.object_size = int(cfg.get("object_size",
                                       max(64, round(bps / 8 / self.fps))))
        gop_s = float(cfg.get("gop_s", 2.0))
        self.group_size = max(1, int(self.fps * gop_s))
        self.streams = int(cfg.get("streams", 1))
        self.delivery = cfg.get("delivery", "subgroup")
        if self.delivery not in ("subgroup", "datagram"):
            raise ValueError(f"{self.key}: delivery must be 'subgroup' "
                             f"or 'datagram', got {self.delivery!r}")
        if self.delivery == "datagram" and self.object_size > 1150:
            raise ValueError(
                f"{self.key}: object_size={self.object_size} too large "
                f"for datagram delivery (~1150B max — DATAGRAM frames "
                f"cannot fragment); lower the bitrate/fps or use "
                f"subgroup delivery")
        self.start_delay = float(cfg.get("start_delay", 0)) * dscale
        self.duration = float(cfg.get("duration", 300)) * dscale

    def active_at(self, t: float) -> bool:
        return self.start_delay <= t < self.start_delay + self.duration


class GroupSpec:
    """A subscriber group on one or more tracks of a namespace; the first
    track's timeline drives it."""

    def __init__(self, gid: int, cfg: dict, *pubs: PubSpec,
                 dscale: float = 1.0):
        self.gid = gid
        self.pubs = list(pubs)
        self.pub = pub = pubs[0]
        self.multi = len(pubs) > 1
        self.key = (f"{pub.namespace}/{'+'.join(p.track for p in pubs)}"
                    if self.multi else pub.key)
        self.max_subs = int(cfg["subs"])
        self.join_rate = max(1, int(cfg.get("join_rate", 10)))
        self.churn_rate = float(cfg.get("churn_rate", 0.02))
        self.leave_rate = int(cfg.get("leave_rate", 0))
        # Subscriber timings scale with --duration-scale exactly like the
        # publisher timeline they are relative to. Scaling one and not
        # the other silently reshapes the scenario.
        self.join_delay = float(cfg.get("join_delay", 0)) * dscale
        self.leave_early = float(cfg.get("leave_early", 0)) * dscale
        # An exodus window at least as long as the track means the group
        # is in exodus from t=0 — joins are suppressed for the whole run
        # and the group never populates. Clamp and say so rather than
        # silently producing an empty group.
        if self.leave_early >= pub.duration and pub.duration > 0:
            clamped = pub.duration / 2
            print(f"  warning: {self.key} group {gid}: leave_early="
                  f"{self.leave_early:.0f}s >= track duration "
                  f"{pub.duration:.0f}s — the group would be in exodus "
                  f"for the entire run and never populate; clamping to "
                  f"{clamped:.0f}s")
            self.leave_early = clamped


class PubRT:
    def __init__(self, spec: PubSpec):
        self.spec = spec
        self.proc = None
        self.stop_ev = None
        self.events_q = None
        self.rate_q = None
        self.published = False
        self.ended = False


class ShardRT:
    def __init__(self, idx: int, cap: int, proc, stop_ev, cmd_q):
        self.idx = idx
        self.cap = cap
        self.proc = proc
        self.stop_ev = stop_ev
        self.cmd_q = cmd_q
        self.live = 0
        self.pending: deque = deque()   # monotonic timestamps of sent adds
        self.stats: dict = {}

    def occupancy(self) -> int:
        return self.live + len(self.pending)


class GroupRT:
    def __init__(self, spec: GroupSpec):
        self.spec = spec
        self.shards: List[ShardRT] = []
        self.joins = self.churns = self.exodus = 0
        self.fails = self.deaths = self.ended = 0
        self.iv = {"join": 0, "leave": 0, "fail": 0}
        self.max_live = 0
        self.expected_objs = 0.0
        self.expected_track = {p.track: 0.0 for p in spec.pubs}
        # Per track: (now, delivered, owed) samples over RECENT_S, and the
        # worst window below the floor as (delivered, owed, scenario t).
        self.track_hist: Dict[str, deque] = {}
        self.track_short: Dict[str, tuple] = {}

    def live(self) -> int:
        return sum(s.live for s in self.shards)

    def pending(self) -> int:
        now = time.monotonic()
        for s in self.shards:
            while s.pending and now - s.pending[0] > PENDING_JOIN_TTL_S:
                s.pending.popleft()
        return sum(len(s.pending) for s in self.shards)

    def send_adds(self, n: int):
        for _ in range(n):
            shard = min((s for s in self.shards if s.occupancy() < s.cap),
                        key=lambda s: s.occupancy(), default=None)
            if shard is None:
                return
            shard.cmd_q.put(("add", 1))
            shard.pending.append(time.monotonic())

    def send_removes(self, n: int):
        while n > 0:
            shard = max(self.shards, key=lambda s: s.live)
            if shard.live <= 0:
                return
            take = min(n, shard.live)
            shard.cmd_q.put(("remove", take))
            n -= take


# ---------------------------------------------------------------------------
# Controller
# ---------------------------------------------------------------------------

def _resolve_scenario(name: str):
    """Packaged name or filesystem path. A bare name resolves against
    the scenarios shipped inside the package, so an installed user gets
    working defaults without a checkout."""
    cand = Path(name)
    if cand.suffix == ".json" or cand.exists() or "/" in name:
        return cand
    pkg = Path(__file__).parent / "scenarios" / f"{name}.json"
    if pkg.exists():
        return pkg
    avail = sorted(q.stem for q in (Path(__file__).parent / "scenarios")
                   .glob("*.json"))
    raise SystemExit(f"unknown scenario {name!r}; packaged: "
                     f"{', '.join(avail)} (or pass a .json path)")


def _load_scenario(name: str) -> tuple:
    path = _resolve_scenario(name)
    with open(path) as f:
        return json.load(f), path


def _tick_group(g: GroupRT, t: float, rng: random.Random):
    """One second of population evolution for one group."""
    spec = g.spec
    pub = spec.pub
    if not pub.active_at(t):
        return
    stream_time = t - pub.start_delay
    remaining = pub.duration - stream_time
    live = g.live()

    in_exodus = spec.leave_early > 0 and remaining <= spec.leave_early
    if (stream_time >= spec.join_delay and not in_exodus
            and live + g.pending() < spec.max_subs):
        fill = live / spec.max_subs
        eff = int(spec.join_rate * (1 - fill * 0.5)) + rng.randint(-2, 2)
        eff = max(1, eff)
        n = min(eff, spec.max_subs - live - g.pending())
        if n > 0:
            g.send_adds(n)
            g.joins += n

    if live > 0 and stream_time > 10:
        progress = stream_time / pub.duration
        eff = spec.churn_rate * (1 + progress)
        n = int(live * eff)
        if rng.random() < live * eff - n:
            n += 1
        if n > 0:
            g.send_removes(min(n, live))
            g.churns += n

    if spec.leave_early > 0 and 0 < remaining <= spec.leave_early:
        urgency = 1 + (spec.leave_early - remaining) / spec.leave_early
        n = min(int(spec.leave_rate * urgency), g.live())
        if n > 0:
            g.send_removes(n)
            g.exodus += n


# The first subscribe failure prints its reason; later ones are counted.
_fail_noted = False


def _drain_sub_events(events_q, groups: Dict[int, GroupRT]):
    global _fail_noted
    while True:
        try:
            msg = events_q.get_nowait()
        except Exception:
            return
        g = groups.get(msg.get("group"))
        if g is None:
            continue
        shard = g.shards[msg["shard"]]
        kind = msg["kind"]
        if kind == "group_stats":
            shard.live = msg["live"]
            shard.stats = msg
        elif kind == "evt":
            ev = msg["ev"]
            if ev == "joined":
                if shard.pending:
                    shard.pending.popleft()
                shard.live += 1
                g.iv["join"] += 1
                g.max_live = max(g.max_live, g.live())
            elif ev == "join_cancelled":
                if shard.pending:
                    shard.pending.popleft()
            elif ev == "join_failed":
                if shard.pending:
                    shard.pending.popleft()
                g.fails += 1
                g.iv["fail"] += 1
                why = msg.get("why")
                if why and not _fail_noted:
                    _fail_noted = True
                    print(f"  note: subscribe failing — {why}")
                    if any(k in why for k in (
                            "does not exist", "no such namespace",
                            "non-matching namespace",
                            # moxygen's wording for "no upstream publisher"
                            "local forwarder setup failed",
                            "upstream subscribe failed")):
                        print("        nothing is publishing that "
                              "namespace — an audience scenario rides a "
                              "live broadcast")
            elif ev in ("left", "ended", "died"):
                shard.live = max(0, shard.live - 1)
                g.iv["leave"] += 1
                if ev == "died":
                    g.deaths += 1
                elif ev == "ended":
                    g.ended += 1


def _missed(groups) -> tuple:
    """Objects (shed, lost) so far across `groups`' subscribers, with a
    delivery timeout."""
    shards = [s.stats for g in groups for s in g.shards]
    return (sum(st.get("shed", 0) for st in shards),
            sum(st.get("lost", 0) for st in shards))


def _rx_Bps(group_stats: dict) -> float:
    """A shard's latest receive rate, bytes/s."""
    return group_stats.get("rx_bytes", 0) / max(group_stats.get("dt", 1.0), 1e-3)


def _accrue_expected(groups: Dict[int, GroupRT], pubs: Dict[str, PubRT],
                     t: float, dt: float):
    """Add dt seconds of objects owed to each group's live subscribers: per
    track, its rate while it is on its timeline and, when published
    locally, confirmed and not yet ended."""
    for g in groups.values():
        live = g.live()
        for pub in g.spec.pubs:
            prt = pubs.get(pub.key)
            if not pub.active_at(t):
                continue
            if prt is not None and (not prt.published or prt.ended):
                continue
            owed = live * pub.fps * dt
            g.expected_objs += owed
            g.expected_track[pub.track] += owed


def _note_recent(groups: Dict[int, GroupRT], t: float, now: float):
    """Sample each track's delivered and owed objects; keep its worst full
    RECENT_S window below EXPECTED_FLOOR in track_short."""
    for g in groups.values():
        for pub in g.spec.pubs:
            name = pub.track
            n = sum(s.stats.get("track_objs", {}).get(name, 0)
                    for s in g.shards)
            hist = g.track_hist.setdefault(name, deque())
            hist.append((now, n, g.expected_track[name]))
            while len(hist) > 1 and hist[1][0] <= now - RECENT_S:
                hist.popleft()
            t0, n0, e0 = hist[0]
            if now - t0 < RECENT_S:
                continue
            got, owed = n - n0, g.expected_track[name] - e0
            if owed < RECENT_MIN_OBJS or got >= owed * EXPECTED_FLOOR:
                continue
            worst = g.track_short.get(name)
            if worst is None or got / owed < worst[0] / worst[1]:
                g.track_short[name] = (got, owed, t)


def _short_note(grt: "GroupRT", track: str) -> str:
    short = grt.track_short.get(track)
    if short is None:
        return ""
    got, owed, t = short
    return (f"  << BELOW {EXPECTED_FLOOR:.0%} OF EXPECTED over "
            f"{RECENT_S:.0f}s at T+{t:.0f}s ({got}/{owed:.0f})")


def _predict_egress(pubs: List[PubSpec], groups: List[GroupSpec]):
    per_track: Dict[str, int] = {}
    for gs in groups:
        for ps in gs.pubs:
            per_track[ps.key] = per_track.get(ps.key, 0) + gs.max_subs
    total = sum(per_track.get(p.key, 0) * p.bps for p in pubs)
    return total, per_track


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        add_help=False,
        prog="python -m aiomoqt.tools.load_sim",
        description="aiomoqt load_sim — MoQT load simulator "
                    "(namespaces x tracks x churning audience)")
    p.add_argument("url", metavar="URL", nargs="?", default=None,
                   type=endpoint_url,
                   help="Relay URL — overrides the scenario's 'relay'. "
                        "moqt://host[:port] = raw QUIC; "
                        "https://host[:port][/path] = WebTransport.")
    p.add_argument("-f", "--scenario-file", dest="scenario",
                   default="default", metavar="NAME|PATH",
                   help="Scenario: a packaged name (default, rich-matrix, "
                        "churn-storm, datagram-mix, viewers, av-viewers) "
                        "or a path to JSON (default: default)")
    p.add_argument("--example", action="store_true",
                   help="Print a demo scenario JSON and exit")

    p.add_argument("--role", choices=("both", "pub", "sub"), default="both",
                   help="Run publishers, subscribers, or both (default)")
    quick = p.add_argument_group(
        "quick mode",
        "Synthesize a one-track scenario instead of loading a file — "
        "the simple 'N subscribers on one track' case.")
    quick.add_argument("-N", "--namespace", type=str, default=None,
                       help="quick mode: namespace (default: aiomoqt). "
                            "With -f, rewrites every namespace in the "
                            "scenario — points a packaged audience (e.g. "
                            "'viewers') at a live broadcast.")
    quick.add_argument("-T", "--trackname", type=str, default="track",
                       help="quick mode: track name (default: track)")
    quick.add_argument("-t", "--duration", type=int, default=0,
                       metavar="SECONDS",
                       help="quick mode: run time in seconds; 0 (default): "
                            "no limit")
    quick.add_argument("--subs", type=int, default=None,
                       help="Subscriber count (enables quick mode)")
    quick.add_argument("-s", "--object-size", type=int, default=1024,
                       help="quick mode: object bytes (default: 1024)")
    quick.add_argument("-r", "--rate", type=float, default=30,
                       help="quick mode: objects/sec (default: 30)")
    quick.add_argument("-g", "--group-size", type=int, default=None,
                       help="quick mode: objects per group (default: rate)")
    quick.add_argument("--pub-both", action="store_true",
                       help="quick mode: PUB_NS + PUBLISH")
    _cli.add_delivery_timeout(p)
    p.add_argument("--compat", default=None,
                   help="comma-separated peer compat tolerances "
                        "(lenient-extensions, missing-request-credit, all), "
                        "as moq_interop_client takes them")
    _cli.add_session(p)
    p.add_argument("--duration-scale", type=float, default=1.0,
                   help="Multiply publisher start/duration timelines")
    p.add_argument("--subs-per-proc", type=int, default=100,
                   help="Max subscriber slots per host process "
                        "(default: 100)")
    p.add_argument("--stagger", type=float, default=0.05, metavar="SECONDS",
                   help="Seconds between slot opens within a host "
                        "(default: 0.05)")
    p.add_argument("-i", "--interval", type=float, default=5.0,
                   metavar="SECONDS",
                   help="Report interval seconds (default: 5)")
    p.add_argument("--report", default=None, metavar="PATH",
                   help="Write per-interval per-track CSV to PATH")
    p.add_argument("--seed", type=int, default=None,
                   help="RNG seed for reproducible churn")
    p.add_argument("--pub-ns", action="store_true",
                   help="Publishers use PUB_NS only (default: PUB_NS + "
                        "PUBLISH)")
    p.add_argument("--logdir", default=None,
                   help="Per-process debug log directory")
    p.add_argument("-d", "--debug", action="store_true")
    _cli.add_logging(p)
    _cli.add_help(p)
    args = p.parse_args(argv)
    _cli.check_delivery_timeout(p, args)
    return p, args


def _no_data_forever(groups, horizon, t) -> bool:
    """With no time limit, nothing else ends a run against a dead relay."""
    return (math.isinf(horizon) and t >= _cli.SETUP_TIMEOUT_S
            and not any(s.stats.get("total_objs", 0)
                        for g in groups.values() for s in g.shards))


def _secs(t):
    return "no limit" if math.isinf(t) else f"{t:.0f}s"


def main():
    p, args = parse_args()
    _cli.apply_logging(args, default=logging.INFO)

    if args.example:
        print(json.dumps(EXAMPLE_SCENARIO, indent=2))
        return 0

    if args.subs is not None:
        fps = args.rate or 30
        ns = args.namespace or "aiomoqt"
        scenario: Dict[str, Any] = {
            "publishers": [{
                "namespace": ns, "track": args.trackname,
                "bitrate_kbps": int(args.object_size * fps * 8 / 1000),
                "fps": fps, "object_size": args.object_size,
                "gop_s": (args.group_size / fps) if args.group_size else 1.0,
                "start_delay": 0, "duration": args.duration or math.inf,
            }],
            "subscribers": [{
                "namespace": ns, "track": args.trackname,
                "subs": args.subs, "join_rate": max(1, args.subs // 3),
                "join_delay": 0, "churn_rate": 0.0,
                "leave_early": 0, "leave_rate": 0,
            }],
        }
        scenario_path = f"(quick: {args.subs} subs x 1 track)"
    else:
        scenario, scenario_path = _load_scenario(args.scenario)
        if args.namespace:
            for c in (scenario.get("publishers", [])
                      + scenario.get("subscribers", [])):
                c["namespace"] = args.namespace
    relay_url = args.url or scenario.get("relay")
    if not relay_url:
        p.error("no relay URL: pass one as the positional "
                "argument or set 'relay' in the scenario")

    rng = random.Random(args.seed)
    pub_specs = [PubSpec(c, args.duration_scale)
                 for c in scenario.get("publishers", [])]
    by_key = {ps.key: ps for ps in pub_specs}
    group_specs = []
    for i, c in enumerate(scenario.get("subscribers", [])):
        if ("track" in c) == ("tracks" in c):
            p.error(f"subscriber group {i}: give one of 'track' or "
                    f"'tracks'")
        names = [c["track"]] if "track" in c else list(c["tracks"])
        if not names:
            p.error(f"subscriber group {i}: 'tracks' is empty")
        keys = [f"{c['namespace']}/{n}" for n in names]
        for key in keys:
            if key not in by_key:
                p.error(f"subscriber group {i} references unknown "
                        f"track {key}")
        group_specs.append(GroupSpec(i, c, *(by_key[k] for k in keys),
                                     dscale=args.duration_scale))

    total_bps, per_track_subs = _predict_egress(pub_specs, group_specs)
    horizon = max((ps.start_delay + ps.duration for ps in pub_specs),
                  default=0)
    peak_subs = sum(g.max_subs for g in group_specs)

    print("─" * 72)
    print("  aiomoqt load_sim")
    print("─" * 72)
    print(f"  relay:       {relay_url}   role={args.role}")
    print(f"  scenario:    {scenario_path}")
    print(f"  tracks:      {len(pub_specs)} across "
          f"{len({ps.namespace for ps in pub_specs})} namespaces")
    print(f"  subscribers: {peak_subs} peak target across "
          f"{len(group_specs)} groups")
    print(f"  timeline:    {_secs(horizon)} "
          f"(duration-scale {args.duration_scale:g})")
    print(f"  worst-case egress if all peaks align: "
          f"{fmt_bps(total_bps)}")
    print(f"  transport:   {_cli.describe_transport(args)}")
    if args.delivery_timeout:
        print(f"  delivery timeout: {args.delivery_timeout} ms per "
              f"subscription; what it drops is counted as shed")
    print(f"  cpu:         {cpu_summary()}")
    for ps in pub_specs:
        subs = per_track_subs.get(ps.key, 0)
        print(f"    {ps.key:<28} {fmt_bps(ps.bps):>10} x {subs:>4} subs"
              f"  T+{ps.start_delay:.0f}s..{_secs(ps.start_delay + ps.duration)}"
              f"  obj={ps.object_size}B @ {ps.fps:g}/s"
              + ("  [datagram]" if ps.delivery == "datagram" else ""))
    print("─" * 72)

    common = dict(
        relay_url=relay_url, force_quic=False, insecure=args.insecure,
        draft=args.draft, debug=args.debug, logdir=args.logdir,
        compat=args.compat, keylogfile=args.keylogfile,
        delivery_timeout_ms=args.delivery_timeout,
        **_cli.transport_kwargs(args),
    )

    stopping = no_data = False

    def _on_sigint(_sig, _frm):
        nonlocal stopping
        stopping = True

    # Before any fork: a SIGINT during fork() raises in an at-fork
    # callback, where Python discards it.
    signal.signal(signal.SIGINT, _on_sigint)

    pubs = {ps.key: PubRT(ps) for ps in pub_specs} \
        if args.role in ("both", "pub") else {}
    groups: Dict[int, GroupRT] = {}
    # 32767 = macOS SEM_VALUE_MAX; a larger bound fails with EINVAL there.
    sub_events_q = MP_CTX.Queue(maxsize=32767)
    if args.role in ("both", "sub"):
        for gs in group_specs:
            grt = GroupRT(gs)
            nshards = max(1, math.ceil(gs.max_subs / args.subs_per_proc))
            cap = math.ceil(gs.max_subs / nshards)
            for si in range(nshards):
                stop_ev = MP_CTX.Event()
                cmd_q = MP_CTX.Queue(maxsize=10000)
                cfg = dict(common, group=gs.gid, shard=si,
                           namespace=gs.pub.namespace,
                           tracknames=[ps.track for ps in gs.pubs],
                           stagger=args.stagger)
                proc = MP_CTX.Process(
                    target=group_host_entry,
                    args=(cfg, stop_ev, cmd_q, sub_events_q),
                    daemon=True)
                proc.start()
                grt.shards.append(ShardRT(si, cap, proc, stop_ev, cmd_q))
            groups[gs.gid] = grt

    csv_f = None
    if args.report:
        csv_f = open(args.report, "w")
        csv_f.write("t,namespace,track,live,target,rx_mbps,p90_ms,"
                    f"joins,leaves,fails,{','.join(CPU_FIELDS)},p99_ms\n")
        cpu_csv = _csv_line(cpu_fields())

    start = time.monotonic()
    last_report = start
    last_tick = start

    def _pub_rate_ops(ps: PubSpec) -> float:
        return ps.fps

    try:
        while True:
            now = time.monotonic()
            t = now - start

            # --- publisher timeline ---
            for prt in pubs.values():
                ps = prt.spec
                if (prt.proc is None and not prt.ended
                        and t >= ps.start_delay):
                    prt.stop_ev = MP_CTX.Event()
                    prt.events_q = MP_CTX.Queue(maxsize=1000)
                    prt.rate_q = MP_CTX.Queue(maxsize=8)
                    cfg = dict(common, namespace=ps.namespace,
                               trackname=ps.track,
                               object_size=ps.object_size,
                               group_size=ps.group_size,
                               num_subgroups=ps.streams,
                               delivery=ps.delivery,
                               initial_rate_ops=_pub_rate_ops(ps),
                               pub_ns=args.pub_ns,
                               pub_both=not args.pub_ns)
                    prt.proc = MP_CTX.Process(
                        target=pub_worker_entry,
                        args=(cfg, prt.stop_ev, prt.rate_q, prt.events_q),
                        daemon=True)
                    prt.proc.start()
                    print(f"  T+{t:>5.0f}s  pub UP    {ps.key} "
                          f"({fmt_bps(ps.bps)})")
                if prt.proc is not None and not prt.ended:
                    while True:
                        try:
                            msg = prt.events_q.get_nowait()
                        except Exception:
                            break
                        kind = msg.get("kind")
                        # pub_stats only flows after a successful
                        # publish, so it confirms too — a single missed
                        # pub_health can't flag a healthy publisher.
                        if kind == "pub_stats" or (
                                kind == "pub_health"
                                and msg.get("state") == "published"):
                            prt.published = True
                    if t >= ps.start_delay + ps.duration:
                        prt.stop_ev.set()
                        prt.ended = True
                        print(f"  T+{t:>5.0f}s  pub DOWN  {ps.key}")

            # --- subscriber population ---
            _drain_sub_events(sub_events_q, groups)
            _accrue_expected(groups, pubs, t, now - last_tick)
            last_tick = now
            if not stopping:
                _note_recent(groups, t, now)
                for grt in groups.values():
                    _tick_group(grt, t, rng)

            # --- reporting ---
            if now - last_report >= args.interval:
                last_report = now
                live_total = sum(g.live() for g in groups.values())
                rx_bps = sum(_rx_Bps(s.stats) * 8
                             for g in groups.values() for s in g.shards)
                p90 = max((s.stats.get("lat_p90_ms", 0.0)
                           for g in groups.values() for s in g.shards),
                          default=0.0)
                p99 = max((s.stats.get("lat_p99_ms", 0.0)
                           for g in groups.values() for s in g.shards),
                          default=0.0)
                pubs_up = sum(1 for prt in pubs.values()
                              if prt.proc is not None and not prt.ended)
                iv = {"join": 0, "leave": 0, "fail": 0}
                for g in groups.values():
                    for k in iv:
                        iv[k] += g.iv[k]
                        g.iv[k] = 0
                line = (f"  T+{t:>5.0f}s  subs={live_total:<5} "
                        f"(+{iv['join']}/-{iv['leave']}"
                        f"/x{iv['fail']})  rx={fmt_bps(rx_bps):<10} "
                        f"p90={p90:.0f}ms p99={p99:.0f}ms")
                if pubs:
                    line += f"  pubs={pubs_up}/{len(pubs)}"
                if args.delivery_timeout:
                    shed, lost = _missed(groups.values())
                    line += f"  shed={shed} lost={lost}"
                print(line)
                if csv_f:
                    per_track: Dict[str, list] = {}
                    for g in groups.values():
                        row = per_track.setdefault(
                            g.spec.key, [0, 0, 0, 0.0, 0.0])
                        row[0] += g.live()
                        row[1] += g.spec.max_subs
                        row[2] += sum(_rx_Bps(s.stats)
                                      for s in g.shards)
                        row[3] = max(row[3],
                                     max((s.stats.get("lat_p90_ms", 0.0)
                                          for s in g.shards), default=0.0))
                        row[4] = max(row[4],
                                     max((s.stats.get("lat_p99_ms", 0.0)
                                          for s in g.shards), default=0.0))
                    for key, row in per_track.items():
                        ns, tr = key.split("/", 1)
                        csv_f.write(f"{t:.0f},{ns},{tr},{row[0]},{row[1]},"
                                    f"{row[2] * 8 / 1e6:.2f},"
                                    f"{row[3]:.1f},,,,{cpu_csv},"
                                    f"{row[4]:.1f}\n")
                    csv_f.flush()

            # --- end conditions ---
            if _no_data_forever(groups, horizon, t):
                print(f"  no objects within {_cli.SETUP_TIMEOUT_S} s; stopping.")
                no_data = stopping = True
            pubs_done = all(prt.ended for prt in pubs.values()) if pubs \
                else t >= horizon
            # Subscribers do NOT self-terminate when a publisher stops:
            # a relay keeps the subscription open and simply delivers
            # nothing, so waiting for live==0 hangs forever against a
            # real relay (loopback hid this — there the session closed).
            # The controller owns lifecycle: once every publisher is
            # done and the drain grace has passed, tear the shards down.
            live = sum(g.live() for g in groups.values()) if groups else 0
            drained = live == 0
            past_grace = t >= horizon + SUBS_DRAIN_GRACE_S
            if stopping or (pubs_done and (drained or past_grace)):
                if pubs_done and not drained and past_grace:
                    print(f"  {live} subscriber(s) still attached "
                          f"{SUBS_DRAIN_GRACE_S:.0f}s after the last "
                          f"publisher ended — relay holds subscriptions "
                          f"open; stopping them.")
                break
            time.sleep(max(0.0, TICK_S - (time.monotonic() - now)))
    finally:
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        print("  Shutting down...")
        for prt in pubs.values():
            if prt.proc is not None and not prt.ended:
                prt.stop_ev.set()
        for grt in groups.values():
            for s in grt.shards:
                try:
                    s.cmd_q.put(("stop",))
                except Exception:
                    pass
                s.stop_ev.set()
        deadline = time.monotonic() + 8.0
        procs = [prt.proc for prt in pubs.values() if prt.proc] + \
                [s.proc for g in groups.values() for s in g.shards]
        for proc in procs:
            proc.join(timeout=max(0.1, deadline - time.monotonic()))
            if proc.is_alive():
                proc.terminate()
                proc.join(timeout=1.0)
        # Stats the shards posted before they stopped.
        _drain_sub_events(sub_events_q, groups)
        # Unread commands to a stopped shard must not block exit.
        for q in [sub_events_q] + [s.cmd_q for g in groups.values()
                                   for s in g.shards]:
            q.cancel_join_thread()
        if csv_f:
            csv_f.close()

    # --- summary + verdict ---
    lines, failed = _verdict(groups, pubs)
    print("─" * 72)
    for line in lines:
        print(line)
    if stopping and not no_data:
        return 130     # interrupted: the verdict covers a partial run
    return 1 if failed else 0


def _verdict(groups: Dict[int, "GroupRT"],
             pubs: Dict[str, "PubRT"]) -> tuple[List[str], bool]:
    """Summary lines with exact object and byte counts, and whether the run
    failed."""
    lines: List[str] = []
    failed = False
    all_objs = all_bytes = all_expected = 0
    for grt in groups.values():
        gs = grt.spec
        total_rx = sum(s.stats.get("total_bytes", 0) for s in grt.shards)
        total_objs = sum(s.stats.get("total_objs", 0) for s in grt.shards)
        expected = round(grt.expected_objs)
        all_objs += total_objs
        all_bytes += total_rx
        all_expected += expected
        note = ""
        if grt.max_live == 0:
            note = "  << NEVER JOINED"
            failed = True
        elif grt.max_live < gs.max_subs * 0.5:
            note = "  << BELOW 50% OF TARGET"
            failed = True
        elif total_rx == 0:
            note = "  << NO OBJECTS"
            failed = True
        elif total_objs < expected * EXPECTED_FLOOR:
            note = f"  << BELOW {EXPECTED_FLOOR:.0%} OF EXPECTED"
            failed = True
        elif not gs.multi and _short_note(grt, gs.pubs[0].track):
            note = _short_note(grt, gs.pubs[0].track)
            failed = True
        track_lines = []
        if gs.multi:
            for ps in gs.pubs:
                n = sum(s.stats.get("track_objs", {}).get(ps.track, 0)
                        for s in grt.shards)
                exp = round(grt.expected_track[ps.track])
                tnote = ""
                if grt.max_live and n == 0:
                    tnote = "  << NO OBJECTS"
                elif grt.max_live and n < exp * EXPECTED_FLOOR:
                    tnote = f"  << BELOW {EXPECTED_FLOOR:.0%} OF EXPECTED"
                elif grt.max_live:
                    tnote = _short_note(grt, ps.track)
                if tnote:
                    failed = True
                    note = note or f"  << {ps.track}: {tnote[5:]}"
                track_lines.append(
                    f"    {ps.track:<26} objs={n} expected={exp}{tnote}")
        missed = ""
        if any("shed" in s.stats for s in grt.shards):
            shed, lost = _missed([grt])
            missed = f"shed={shed} lost={lost} "
        lines.append(
            f"  {gs.key:<28} peak {grt.max_live:>4}/{gs.max_subs:<4} "
            f"joins={grt.joins:<5} churn={grt.churns:<5} "
            f"exodus={grt.exodus:<4} fails={grt.fails:<4} "
            f"died={grt.deaths:<4} objs={total_objs} expected={expected} "
            f"{missed}bytes={total_rx} "
            f"rx={total_rx / 1e6:.0f}MB{note}")
        lines.extend(track_lines)
    for prt in pubs.values():
        if not prt.published:
            lines.append(f"  {prt.spec.key:<28} << PUBLISHER NEVER CONFIRMED")
            failed = True
    if groups:
        lines.append(f"  Total objects: {all_objs}")
        lines.append(f"  Total bytes: {all_bytes}")
        lines.append(f"  Expected objects: {all_expected}")
    lines.append(f"  Host: {cpu_summary()}")
    lines.append(f"  {'RESULT: FAIL' if failed else 'RESULT: OK'}")
    return lines, failed


def _csv_line(values) -> str:
    """`values` as one CSV line, quoted where needed, no newline."""
    buf = io.StringIO()
    csv.writer(buf, lineterminator="").writerow(values)
    return buf.getvalue()


def _run():
    # Ctrl-C before main() installs its SIGINT handler.
    try:
        return main()
    except KeyboardInterrupt:
        return 130


def cli():
    """Console entry point (moq-load-sim)."""
    sys.exit(_run())


if __name__ == "__main__":
    sys.exit(_run())
