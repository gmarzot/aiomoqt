#!/usr/bin/env python3
"""aiomoqt-relay: a MoQT relay built on aiomoqt.

Relays raw QUIC and WebTransport sessions at drafts 16, 18, 20 and
22. It runs the public aiomoqt-relay, and a moq-test conformance client
and the interop runner test against it. Written in Python, it
carries less traffic than the Rust and C++ relays.

Limits:

  * Authorization only with --auth-key: SETUP and each request are
    checked against CAT grants. Per-address limits on sessions and
    requests only with --guard.
  * A per-stream send budget (--max-inflight-bytes) and a send lane per
    subscriber that sheds once its oldest unsent live object, queued or
    still in the transport, is past its deadline (its delivery timeout,
    else --max-queue-age). It is held to LANE_BYTES only with no deadline
    (--max-queue-age 0 and no delivery timeout), or while it is among those
    furthest behind and the lanes together hold more than --cache-bytes.
    A subscriber that falls further behind loses whole groups, their
    streams reset, or with no delivery timeout its subscription.
  * Per session, at most --max-namespaces-per-session namespace requests
    (PUBLISH_NAMESPACE, SUBSCRIBE_NAMESPACE, SUBSCRIBE_TRACKS) and
    --max-subscriptions-per-session SUBSCRIBEs held; past either, a
    request is refused with EXCESSIVE_LOAD (INTERNAL_ERROR at d16).
  * At --max-subscribers, or while the event loop runs over a second late
    (SATURATED_LAG_S), a session's first SUBSCRIBE is refused the same
    way, with a randomized Retry Interval. Sessions already subscribed may
    add tracks.
  * A recent-object cache bounded by memory: --cache-bytes across all
    tracks, an eighth of it per track (CACHE_BYTES), and the publisher's
    MAX_CACHE_DURATION. Past the budget the least recently used track
    loses its oldest group, taken first from tracks holding more than
    their newest CACHE_FLOOR_S seconds (at least --max-queue-age plus one
    group), never the live group of a subscribed track or the newest
    group of a catalog whose publisher is live: enough to answer a
    FETCH, standalone or joining, over what it still holds; a late
    subscriber starts at the live edge. Past CACHE_BUDGET_BYTES +
    CACHE_BYTES the largest live group is dropped and the rest of it
    goes uncached. A
    replay owed objects the cache no longer holds resets that subgroup
    stream rather than FIN it.
    Cache and lanes charge each object its payload, its properties and
    a per-record overhead (retained_object_bytes).
  * Upstream Forward State is raised for a forwarding subscriber and
    lowered again once none has forwarded for --pause-after seconds;
    --catalog-probe keeps following the catalog of a broadcast announced
    or published to this relay.
  * A track matching an --active-tracks rule is never paused: it keeps
    flowing, and cached, with no subscriber until its publisher ends it.
    One PUBLISHed with FORWARD 0 waits for its first forwarding subscriber.
  * A subscriber's send lane drops objects past their
    OBJECT_DELIVERY_TIMEOUT (§8: the smaller non-zero of the publisher's
    and the subscriber's), or with only a SUBGROUP_DELIVERY_TIMEOUT live
    objects older than --max-queue-age, resetting the subgroup with
    DELIVERY_TIMEOUT and skipping the rest of the group. A subscriber
    whose oldest unsent live object, in the lane or still in the
    transport, is past that deadline sheds whole groups, also reset with
    DELIVERY_TIMEOUT; a catalog track keeps its newest. Once the lanes
    together pass --cache-bytes, those furthest behind (oldest unsent
    arrival first) are also held to LANE_BYTES, as many as it takes to
    bring the lanes back under it, shedding with CANCELLED. A subscriber
    with no delivery timeout loses nothing (§5.2): where it would, at
    a queue age of --max-queue-age or past LANE_BYTES, its streams are reset,
    FINed ones still unsent included, and its subscription ends with
    PUBLISH_DONE TOO_FAR_BEHIND. One with a delivery timeout ends the
    same way once its queue age has stayed over --max-queue-age, or its
    delivery timeout if longer, for as long. Past the track's
    MAX_CACHE_DURATION an object is neither sent nor served from the
    cache: a request for it goes upstream.
  * A subscriber's SUBGROUP_DELIVERY_TIMEOUT (§8, the smaller non-zero of
    the publisher's and its own) resets with DELIVERY_TIMEOUT a subgroup
    stream the transport has not released that long after its FIN. A
    subscriber's delivery timeouts are not sent upstream (§10.2.3-10.2.4).
  * With --fanout (experimental, off by default), one aiopquic fanout()
    per draft profile per worker writes a subgroup's objects to the
    subscribers in step on it, and one fanout_datagram() per draft profile
    and alias per worker a track's datagrams. A subscriber joins at a
    subgroup's start, or at any datagram, if it takes every object from
    there on unchanged, its lane has nothing outstanding for that group
    or later and no byte bound, and it has not fallen behind (late, shed
    or its transport ring full) within its deadline. It leaves for its lane
    at once when any of that ends. A lane with no deadline (--max-queue-age
    0 and no timeout) has a byte bound, as do those held to LANE_BYTES over
    --cache-bytes.
    A subscriber at its link limit may get slightly less video than with
    lanes. Off with --trace-subscribers.
  * Namespace tables are in memory and global to the process.

Routing model (cross-session, single relay instance):
  - PUBLISH_NAMESPACE: record the announcing session under the
    namespace tuple, respond with the protocol's default RequestOk,
    and subscribe the announcer to
    each live track under the namespace.
  - SUBSCRIBE: find publishers that announced the namespace or a prefix
    of it (§2.4 Namespace Prefix Matching), subscribe each upstream once
    per Full Track Name, answer SUBSCRIBE_OK on the first to accept and
    fan the objects out to every downstream subscriber of that track. A
    Location's first copy is forwarded and later ones are dropped; a
    publisher joining partway into a subgroup serves from its next one.
    When the serving publisher ends, another takes over. One sending groups
    below those the copies are told apart in has restarted the track once
    the others have ended or sent nothing for a group's time: its
    subscribers get PUBLISH_DONE and it starts afresh. With no match, send
    REQUEST_ERROR with DOES_NOT_EXIST (0x10) so a conformance suite sees
    a spec-correct
    rejection. For --startup-hold seconds after start, such a SUBSCRIBE
    first waits for a publisher, so viewers that reconnect after a
    restart before their publishers are answered. A SUBSCRIBE with
    RENDEZVOUS_TIMEOUT waits up to that long (capped) at any time, for a
    local publisher or the fabric's announcement, else gets TIMEOUT.
  - PUBLISH_NAMESPACE_DONE: drop that session's hold on the namespace.
  - --upstream origins: a track pulled from one holds a paused standby
    SUBSCRIBE (Forward State 0) on each other, in --upstream order. When
    the serving origin closes, sends GOAWAY, or is silent past the
    track's span while the first standby shows newer objects, that
    standby is raised and serves, and the objects in between are
    fetched through it onto the same downstream subscriptions.
  - --upstream-resubscribe: an upstream subscription ended with
    PUBLISH_DONE TOO_FAR_BEHIND that no other publisher takes over is
    subscribed again at the live edge on the same session: at once, then
    while it keeps being ended 1, 2, 4 ... up to 30 s later. Subscribers
    with a delivery timeout keep their subscriptions across the gap; those
    without one are ended with TOO_FAR_BEHIND (§5.2).

moq-fabric (--peer, --peer-port): the relay is also a fabric node, on its
own UDP port, forwarding for other nodes. A track the fabric announces
is pulled from it when no
local publisher serves it, its objects deduplicated by Location; local
PUBLISH_NAMESPACEs and PUBLISHes are announced into the fabric with the
publisher's MoQT draft as the encoding, and a fabric subscribe to one is
served from local publishers only, its objects framed in that encoding.
The fabric subscribe is withdrawn at --pause-after like any upstream.
A withdrawn announce ends its tracks 3 s later; one lost because its
source became unreachable keeps them until a path returns.

Run on UDP/4443 with the runner's /certs convention:

  python -m aiomoqt.tools.moq_interop_relay \\
      --port 4443 \\
      --cert /certs/cert.pem --key /certs/priv.key

Transports: WebTransport by default, raw QUIC with `--quic`, or BOTH
on one port with `--dual` (per-connection ALPN dispatch via aiopquic
serve_dispatch). `--quic-port N` remains as the legacy two-listener
arrangement (second raw-QUIC listener sharing the global namespace
table) for runners that expect distinct endpoints.

Stopping: SIGTERM or SIGINT drains. From the first signal the transport
refuses new connections and the relay new sessions until it exits; it
sends GOAWAY to every session (New Session URI from
--goaway-uri, else empty: reconnect to this address), waits up to
--drain-timeout seconds (default 5 with --goaway-uri, 2 without: nothing
else accepts at this address) for them to leave, closes the rest with
GOAWAY_TIMEOUT and exits once the closes have left. A second signal
exits at once.

Draining without stopping: POST /drain on the --control socket, with
{"destination": URI, "timeout_ms": N} (defaults: --goaway-uri,
--drain-timeout), sends every session GOAWAY and closes those still here
at the deadline with GOAWAY_TIMEOUT. Until DELETE /drain the relay sends
clients that connect on to the destination, or refuses them without one.
DELETE /drain takes clients again, and the requests of those that have
not left; a session told to leave cannot be told to stay, nor get a second
GOAWAY. moq-fabric peers and --upstream sessions stay connected; the
watchdog does not probe. GET /drain reports the state.
"""

from array import array
import argparse
import asyncio
import atexit
from bisect import bisect_left, bisect_right
from collections import OrderedDict, deque
import contextlib
import copy
from fnmatch import fnmatchcase
import datetime
import faulthandler
import gc
from functools import lru_cache, partial
import heapq
import itertools
import json
import logging
import marshal
import math
from operator import attrgetter, itemgetter
from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler
import os
import queue
import random
import secrets
import signal
import socket
import sys
import time
import tomllib
import weakref
from typing import Any, NamedTuple
import urllib.parse
from collections import Counter
from types import SimpleNamespace

from aiomoqt.client import MOQTClient
from aiomoqt.server import MOQTServer, _listen_desc
from aiomoqt.types import (
    MOQT_DEFAULT_DRAFTS, D18MessageType, FilterType, GroupOrder, MOQTDraft,
    MOQTMessageType, MOQTRequestError, MOQTStreamStopped, ObjectStatus,
    ParamType,
    RequestErrorCode, SCHEDULING, SessionCloseCode, StreamResetCode,
    SubscribeDoneCode,
    parse_draft_spec, to_stream_priority,
)
from aiomoqt.delivery import (LANE_BYTES, LANE_STALL_S, MAX_OBJECT_ID,
                              DEFAULT_GROUP_ORDER_PROPERTY, FillStreams,
                              SendLane, SubgroupTimer, default_group_order,
                              live_rank, properties_charge,
                              retained_object_bytes, END_DUE)
from aiomoqt.utils.object_merge import (MIN_LOSS_SPAN_S, ArrivalClock,
                                        ObjectMerge)
from aiomoqt.messages import FetchHeader, SubgroupHeader
from aiomoqt.messages.base import MOQTMessage
from aiomoqt.messages.data import (FETCH_FLAGS_END_TIMED_OUT,
                                   FETCH_FLAGS_END_UNKNOWN, FetchObject,
                                   ObjectDatagram)
from aiomoqt.messages.fetch import _is_joining
from aiomoqt.messages.params import (RANGE_FILTERS, U64_MAX, D20ParamType,
                                     D20RequestErrorCode,
                                     LocationFilter, LocationFilterType,
                                     RangeFilter, RangeFilters, fill_range,
                                     merge_range_filters, range_filter_count,
                                     uses_location_filter)
from aiomoqt.messages.publish import Publish
from aiomoqt.messages.request import RequestError, RequestOk
from aiomoqt.messages.subscribe import Subscribe, SubscribeDone, SubscribeOk
from aiomoqt.track import (SUBGROUP_DELIVERY_TIMEOUT, PublishedTrack,
                           SubscribedTrack, _UNFILTERED, publisher_group_order,
                           resubscribe_wait,
                           _filter_window, _largest_object_param, _min_nonzero,
                           _location_window, _subscription_window)
from aiomoqt.context import (canonical_request_error, canonical_stream_reset,
                             request_error_code)
from aiomoqt.tools import relay_status
from aiomoqt.tools.relay_guard import MODES as GUARD_MODES, RelayGuard
from aiomoqt.tools.relay_sampler import FEED_KEYS, RelaySampler
from aiomoqt.moq_fabric import (FabricHop, FabricNode, FabricSource,
                             HopRetiring, node_id_format, parse_identity,
                             track_hashes)
from aiomoqt.moq_fabric.inner import draft_encoding
from aiomoqt.moq_fabric.report import node_type_text
from aiomoqt.moq_fabric.node import IDLE_TIMEOUT_S as FABRIC_IDLE_S
from aiomoqt.moq_fabric.node import KEEPALIVE_S as FABRIC_KEEPALIVE_S
from aiomoqt.moq_fabric.peering import PeerSessions
from aiomoqt.moq_fabric.wire import DEFAULT_ENCODING, DEFAULT_NODE_METRIC
from aiomoqt.moq_fabric.wire import DEFAULT_PORT as MOQ_FABRIC_PORT
from aiomoqt import __version__ as AIOMOQT_VERSION
from aiomoqt import delivery as _delivery
from aiomoqt.subgroup_fanout import (DATAGRAMS, FANOUT_MIN, FanoutTrack,
                                     available as _has_fanout, object_data)
from aiomoqt.utils.certs import (SERVER_KEY_NAMES, find_cert, find_key,
                                 server_cert_dirs)
from aiomoqt.utils.logger import (TRACE, Lazy as _Lazy, get_category_logger,
                                  get_log_level, name_text, ns_text,
                                  parse_level, set_log_handler,
                                  set_log_level, step_log_level, track_text)
from aiomoqt.utils.buffer import Buffer, BufferReadError
from aiomoqt.utils.cli import (AUTH_KEY_ENV, AUTH_TYPE_ENV, add_auth,
                               add_client_auth, add_client_cert,
                               add_fabric_node, add_help, add_logging,
                               apply_logging, auth_from_args,
                               client_auth_kwargs, client_cert_kwargs)
from aiomoqt.utils.url import (goaway_uri_fault, goaway_urls,
                               parse_relay_url)

# Version confinement. The interop runner injects DRAFT (moq-interop-runner
# PR #95) — or older MOQT_DRAFT — to pin the relay to one draft; the client
# is pinned the same way, so negotiation lands on that draft. When neither is
# set (the open-relay context, where clients offer their full version list),
# advertise the library's default drafts, highest first.
_RELAY_DRAFT_DEFAULT = (
    os.environ.get("DRAFT") or os.environ.get("MOQT_DRAFT")
    or ",".join(str(d) for d in MOQT_DEFAULT_DRAFTS)).strip()

logger = get_category_logger("relay")
control_log = get_category_logger("control")
peer_log = get_category_logger("moq_fabric")


# Cross-session announcement table: namespace tuple -> the publisher
# sessions currently advertising it. A session may announce a namespace
# more than once (sub-tests re-announce), so each session is held with a
# refcount and drops out when it reaches zero or the session closes.
_announced: dict[tuple, dict] = {}
# (id(session), request_id) -> namespace of each PUBLISH_NAMESPACE still
# held, so a withdrawal naming only the request finds its namespace.
_announce_requests: dict[tuple, tuple] = {}

# Tracks being relayed upstream->downstream, keyed by (namespace, name).
_tracks: dict[tuple, "_RelayedTrack"] = {}
# (namespace, name) -> the upstream SUBSCRIBE outstanding for it.
_establishing: dict[tuple, "_Establishing"] = {}
# (namespace, name) -> Forward State of each SUBSCRIBE held for a publisher.
_held_forwards: dict[tuple, list[bool]] = {}

# Sessions this relay dialled OUT to. An origin does not announce to us,
# so it never lands in _announced; it is tried as a fallback when no
# inbound publisher covers a namespace. Without this the relay is only
# ever a server, and the whole client leg — SETUP, SUBSCRIBE and object
# receive as a client, upstream disconnect — goes untested.
_upstreams: list = []
# Upstream URLs the relay was asked to dial; an empty list means there is
# nothing to wait for.
_upstream_urls: list = []
# client_cert/client_key the relay presents upstream and in its watchdog probe.
_client_tls: dict = {}
# id(session) -> the --upstream URL it was dialled for.
_upstream_url: dict = {}
# _link_of() key -> payload bytes sent on that relay-link by lanes that
# have ended.
_link_out_done: dict = {}
# Dialled origins' QUIC idle timeout and keep-alive: the smaller idle
# timeout of the two sides applies, so a dead origin is seen within this.
UPSTREAM_IDLE_S = 3.0
UPSTREAM_KEEPALIVE_S = 1.0
# How often tracks with a paused standby are checked for silence.
SILENCE_CHECK_S = 0.1
# Least time a probed standby has to deliver objects newer than the last.
PROBE_MIN_S = 1.0
# Delay before a failed standby SUBSCRIBE is tried again, doubling on
# each failure up to the max.
STANDBY_RETRY_S = 2.0
STANDBY_RETRY_MAX_S = 60.0
_silence_watch = None

# Redial delay for a lost upstream. Short: a subscriber arriving while
# the relay has no upstream is answered with an error, so the window
# matters more than the reconnect cost.
FETCH_RELATIVE_JOINING = 0x2
UPSTREAM_REDIAL_S = 0.5
# Longest each address is tried when a GOAWAY leaves several.
UPSTREAM_DIAL_S = 4.0
# A dialled origin that sent GOAWAY is left once it has served no track
# for this long.
UPSTREAM_LEAVE_S = 1.0
# Longest a terminal waits for upstream streams the PUBLISH_DONE counts.
TERMINAL_GRACE_S = 3.0
# How long a SUBSCRIBE waits for an upstream to (re)appear before the
# relay answers "track does not exist".
UPSTREAM_WAIT_S = 3.0
# A track whose dialled origin is lost, with no standby to take over,
# keeps its subscribers this long for an origin to come back.
UPSTREAM_HOLD_S = 30.0
# d18 SUBSCRIBE parameter (§10.2.6); 0x04 is MAX_CACHE_DURATION before d18.
RENDEZVOUS_TIMEOUT = 0x04
# Longest a SUBSCRIBE is held for a publisher, whatever it asks for.
RENDEZVOUS_MAX_S = 30.0
# Longest a joining FETCH waits for the SUBSCRIBE it names to attach.
JOINING_WAIT_S = 5.0
# A REQUEST_UPDATE to a SUBSCRIBE still pending upstream waits for its
# answer, no longer than the SUBSCRIBE itself can be held.
HELD_UPDATE_MAX_S = RENDEZVOUS_MAX_S + UPSTREAM_WAIT_S
HELD_UPDATE_POLL_S = 0.01
# Longest the relay waits for a PUBLISH after an upstream refuses its
# SUBSCRIBE as a duplicate subscription (§5.1: the PUBLISH crossed it).
PUBLISH_WAIT_S = 1.5
# Longest a fill waits on an upstream FETCH; caps FILL_TIMEOUT (§9.20.5).
FILL_UPSTREAM_S = 10.0
# Longest a SUBSCRIBE waits on an upstream FETCH for the group head the
# upstream subscription did not deliver.
BACKFILL_S = 2.0
# Most upstream FETCHes one FETCH sends for spans its cache lacks.
GAP_FETCHES = 8
# Spans fetched upstream remembered per track, so none is asked twice.
GAP_FILLED_MAX = 64
_GROUP_ENDS = (ObjectStatus.END_OF_GROUP, ObjectStatus.END_OF_TRACK)
# Longest a SUBSCRIBE that resumes a paused upstream waits for its
# REQUEST_OK and the publisher's Largest.
RESUME_REPLY_S = 1.0
# Watchdog: self-probes failed in a row before exiting, the exit status
# (EX_SOFTWARE), and the longest one probe may take.
WATCHDOG_MISSES = 3
WATCHDOG_EXIT = 70
WATCHDOG_PROBE_S = 10.0
# The probe's SETUP implementation prefix; the relay logs its sessions at
# DEBUG. One probe in WATCHDOG_FULL_EVERY relays an object; the rest only
# complete SETUP. Probe results are summarised every WATCHDOG_REPORT_S.
WATCHDOG_IMPL = "aiomoqt-watchdog/"
WATCHDOG_FULL_EVERY = 4
WATCHDOG_REPORT_S = 3600.0
# After a failed probe, how long to let a woken reader drain before
# reading the transport counters again.
WATCHDOG_KICK_S = 0.5
# Dashboard (--status-dir): write period and history kept.
STATUS_INTERVAL_S = 2.0
# Least time between a session's snapshots for a rate: two taken moments
# apart, as another reader's refresh can leave them, hold a burst or none.
_RATE_MIN_SPAN_S = STATUS_INTERVAL_S / 2
STATUS_HISTORY_S = 600
# platform.json is mostly history; its page tolerates a slower refresh.
PLATFORM_INTERVAL_S = 5.0
# sessions.json: written on every SESSIONS_EVERY-th status write, and the
# sessions or subscriptions collected per event loop turn.
SESSIONS_EVERY = 3
SESSIONS_SLICE = 200
# MSF catalog track name (§5.2.3), and the watchdog's own namespace,
# kept off the dashboard.
CATALOG_TRACK = b"catalog"
# Catalog track names: the cache keeps their newest group while the
# publisher is live, and their send lanes never shed it.
CATALOG_TRACKS = frozenset((CATALOG_TRACK, b"catalog.json"))
WATCHDOG_NS = b"aiomoqt-watchdog"
# --catalog-probe: subscribe to an announced namespace's catalog after each
# delay until one succeeds; interop test namespaces ("moq-test...") are skipped.
CATALOG_PROBE_DELAYS_S = (0.5, 2.0)
CATALOG_PROBE_SKIP = b"moq-test"
_catalog_probe = False
# --pause-after: seconds a pulled track may go with no forwarding
# subscriber before its upstream Forward State drops to 0; 0 = never.
PAUSE_AFTER_S = 60.0
_pause_after = PAUSE_AFTER_S
# --active-tracks: (namespace fields, track glob) rules; a matching track
# keeps flowing with no subscriber.
_active_rules: list = []
# --fabric-local: namespace prefixes kept off the moq-fabric.
_fabric_local: tuple = ()
# --startup-hold: seconds after start that a SUBSCRIBE no publisher can
# serve waits for one; 0 = off.
STARTUP_HOLD_S = 2.0
# Loop time the startup hold ends, None when off.
_hold_until = None
# --max-queue-age (ms): the age of its oldest unsent live object at which a
# subscription with no delivery timeout ends with TOO_FAR_BEHIND, and one
# with a delivery timeout once it stays that old, or its timeout if longer,
# for as long; the deadline of live objects with only a
# SUBGROUP_DELIVERY_TIMEOUT; 0 = none. In seconds: _max_queue_age_s.
MAX_QUEUE_AGE_MS = 5000
_max_queue_age_s = MAX_QUEUE_AGE_MS / 1000
# --upstream-resubscribe.
_upstream_resubscribe = False
# A track marks each session's bytes written once per LANE_MARK_S of its
# arrivals, wider apart when LANE_MARKS have to span a longer deadline.
LANE_MARK_S = 0.05
LANE_MARKS = 100
# --trace-subscribers: count what each subscription is sent.
_trace_subscribers = False
# --session-analytics: serve each session its `.session/analytics` track,
# with --session-analytics-interval, -sets and -delivery.
_session_analytics = False
_session_analytics_interval_s = 2.0
_session_analytics_sets = "minimal"
_session_analytics_delivery = "stream"
# Queued items up to which its reports add up `queuedBytes`.
QUEUED_BYTES_SCAN = 1000
# Per session, at most this many final sets wait for its next report, and
# ended set ids are remembered so none is reported after its final set.
VIEW_FINAL_MAX = 256
VIEW_ENDED_MAX = 256
# --fanout: in-step subscribers share one aiopquic fanout() per object.
_fanout = False
# POST /fanout off: no fanout forms. _fanout stays set, so a lane that was
# a member still counts its fanout bytes until the marks pass them.
_fanout_paused = False
# --otlp or --records-file: the relay's relay_events.RelayEvents; None when
# both are off.
_events: Any = None
# --records-file: the relay's relay_recorder.Recorder; None when off.
_records: Any = None
# --collect-session-analytics: relay_client_reports.ClientReports; None when
# off.
_client_reports: Any = None
# --collect-session-analytics-sets: the metric sets the relay asks clients
# for; None for every client set.
_collect_sets: Any = None
# Analytics load guard, on with any analytics: a level (0-3) one higher
# when any relay health input over the last ANALYTICS_WINDOW_S reaches its
# high mark, one lower once every input has stayed under its low mark for
# ANALYTICS_RECOVER_S; at most one step per ANALYTICS_STEP_S. An unknown
# input counts as healthy. Input -> (high, low):
ANALYTICS_MARKS = {
    "loop_lag": (50.0, 20.0),     # event loop lag p99, ms
    "main_cpu": (0.85, 0.70),     # share of the loop thread's time on CPU
    "host_cpu": (0.90, 0.75),     # share of host CPU busy
    "send_late": (5.0, 2.0),      # network threads' mean wake lateness, ms
    "dropped": (0.01, 0.002),     # share of objects dropped or expired
    "shed": (0.01, 0.002),        # share of bytes shed
    "stalled": (0.05, 0.01),      # share of subscriptions in delivery stall
}
_HEALTH_LABELS = {
    "loop_lag": "loop lag p99 {:.0f} ms", "main_cpu": "main thread CPU {:.0%}",
    "host_cpu": "host CPU {:.0%}", "send_late": "send late {:.1f} ms",
    "dropped": "objects dropped {:.1%}", "shed": "bytes shed {:.1%}",
    "stalled": "subscriptions stalled {:.1%}"}
ANALYTICS_RECOVER_S = 30.0
ANALYTICS_STEP_S = 5.0
ANALYTICS_WINDOW_S = 5.0
ANALYTICS_GUARD_TICK_S = 1.0
ANALYTICS_TOP_LEVEL = 3
# Per level, --session-analytics reports: (interval multiple, least
# interval in seconds, minimal sets only).
SESSION_REPORTS_AT = ((1.0, 0.0, False), (4.0, 0.0, False),
                      (4.0, 0.0, True), (4.0, 30.0, True))
# From level 1 the relay asks clients for reports this many times further
# apart; from COLLECT_PAUSE_LEVEL collection is paused.
COLLECT_SLOWER = 4
COLLECT_PAUSE_LEVEL = 3
_analytics_level = 0
# The loop-lag timer admission, status.json and the guard share; None until
# main() starts it.
_loop_lag: Any = None
# The running _AnalyticsGuard; None while off.
_analytics_guard: Any = None
# --status-dir: the _Status writer; None when off.
_status: Any = None
# The telemetry sampler every output reads, made on first use.
_sampler: Any = None
# Weak references to each server's SessionAnalytics.
_analytics_serves: list = []
# --guard: per-address limits, None when off.
_guard: RelayGuard | None = None
# Longest a shutdown waits for the OTLP collector to take the last records.
OTLP_FLUSH_S = 2.0
# At shutdown the final report runs beside the session closes, and the
# exit waits this long more for it at most.
FINAL_REPORT_GRACE_S = 0.25
# --gc-freeze: seconds without a subscriber before the full pass that
# reclaims cycles a freeze kept.
GC_IDLE_COLLECT_S = 300.0
# --records-file: size before it rotates, and the rotated files kept.
RECORDS_FILE_BYTES = 64 << 20
RECORDS_FILE_BACKUPS = 3
# --records-file: CPUs the relay may run on, read at the start.
_cpus = None
_pause_sweep = None


def _begin_startup_hold(seconds: float) -> None:
    """Hold SUBSCRIBEs for unserved tracks for `seconds` from now."""
    global _hold_until
    _hold_until = (asyncio.get_running_loop().time() + seconds
                   if seconds > 0 else None)


def _startup_hold_s() -> float:
    """Seconds left of the startup hold; 0 once over."""
    if _hold_until is None:
        return 0.0
    return max(_hold_until - asyncio.get_running_loop().time(), 0.0)


async def _await_upstream(timeout: float = None) -> bool:
    """Wait for a dialled upstream to (re)connect."""
    deadline = asyncio.get_running_loop().time() + (
        UPSTREAM_WAIT_S if timeout is None else timeout)
    while not _upstreams:
        if asyncio.get_running_loop().time() >= deadline:
            return False
        await asyncio.sleep(0.05)
    return True


async def _dial_upstream(url: str, draft, auth=None) -> None:
    """Hold a session open to an upstream origin for the process's life,
    presenting `auth` in SETUP. When it sends GOAWAY the next one is
    dialled at once (goaway_urls()); it serves until that takes over."""
    _upstream_urls.append(url)
    _watch_silence()
    loop = asyncio.get_running_loop()
    at = [url]
    held: set = set()
    try:
        while True:
            dialled = loop.time()
            goaway = loop.create_future()
            hold = asyncio.ensure_future(
                _hold_upstream(url, at, draft, auth, goaway))
            held.add(hold)
            hold.add_done_callback(held.discard)
            await asyncio.wait({hold, goaway},
                               return_when=asyncio.FIRST_COMPLETED)
            wait = UPSTREAM_REDIAL_S
            if goaway.done():
                at = goaway.result() or at
                wait = max(0.0, dialled + wait - loop.time())
            logger.info(f"RELAY: retrying upstream {url} in {wait:.1g} s"
                        + (f" at {at[0]}" if at[0] != url else ""))
            await asyncio.sleep(wait)
    finally:
        for hold in held:
            hold.cancel()
        await asyncio.gather(*held, return_exceptions=True)


async def _hold_upstream(url: str, at: list, draft, auth,
                         goaway: asyncio.Future) -> None:
    """Upstream `url`'s session, to the first address of `at` that
    answers, until it closes. Its GOAWAY sets `goaway` to where to go on
    (goaway_urls()), None for the same address."""
    for addr in at:
        ep = parse_relay_url(addr)
        # PING keeps a session with nothing to carry inside the idle timeout.
        client = MOQTClient(ep.host, ep.port, path=ep.path,
                            use_quic=ep.use_quic, verify_tls=False,
                            supported_drafts=draft,
                            keep_alive_interval=UPSTREAM_KEEPALIVE_S,
                            idle_timeout=UPSTREAM_IDLE_S, auth=auth,
                            **_client_tls)
        up = False
        try:
            async with contextlib.AsyncExitStack() as stack:
                async with asyncio.timeout(
                        UPSTREAM_DIAL_S if len(at) > 1 else None):
                    session = await stack.enter_async_context(
                        client.connect())
                    if _events is not None:
                        _events.attach(session, upstream=url)
                    await session.client_session_init()
                up = True

                def on_goaway(msg, rid, s=session, addr=addr):
                    if rid is None and not goaway.done():
                        uri = msg.new_session_uri
                        goaway.set_result(
                            goaway_urls(uri, url, addr) if uri else None)
                        _upstream_goaway(s)
                session.on_goaway = on_goaway
                _upstream_url[id(session)] = url
                _upstreams.append(session)
                logger.info(f"RELAY: upstream connected {addr} "
                            f"draft={session.negotiated_draft}")
                if session.goaway_received is not None:
                    on_goaway(session.goaway_received, None)
                _arm_dialled(session)
                for key, track in list(_tracks.items()):
                    if track.held:
                        track.rejoin(key, session)
                try:
                    await session.async_closed()
                finally:
                    if session in _upstreams:
                        _upstreams.remove(session)
                    _forget_session(session)
                    _upstream_url.pop(id(session), None)
        except Exception as e:
            logger.info(f"RELAY: upstream {addr} unavailable: "
                        f"{str(e) or type(e).__name__}")
        if up:
            return


def _rank(session) -> int:
    """`session`'s place in the --upstream list."""
    url = _upstream_url.get(id(session))
    return (_upstream_urls.index(url) if url in _upstream_urls
            else len(_upstream_urls))


def _dialled() -> list:
    """Connected dialled origins not going away, in --upstream order."""
    return sorted(_upstreams, key=_rank)


def _upstream_goaway(session) -> None:
    """A dialled origin sent GOAWAY: it takes no new requests, and each
    track it serves fails over now. With no standby a track stays on it
    until one is armed (_subscribe_warm()) or the session closes."""
    if session in _upstreams:
        _upstreams.remove(session)
    logger.info(f"RELAY: upstream {_upstream_url.get(id(session))} sent "
                f"GOAWAY: failing over its tracks")
    for key, track in list(_tracks.items()):
        for f in [f for f in track.warm if f.session is session]:
            track.drop_feed(f)
        if _upstream_session(track) is session:
            track.fail_over(key)
    _leave_later(session)


def _leave_later(session) -> None:
    """Close `session`, whose origin sent GOAWAY, in UPSTREAM_LEAVE_S if
    it serves no track then, and once no FETCH on it is open."""
    def leave():
        if not _session_live(session) or any(
                _upstream_session(t) is session for t in _tracks.values()):
            return
        if session._fetch_object_handlers:
            _leave_later(session)
            return
        session.close(SessionCloseCode.NO_ERROR, "GOAWAY received")
    asyncio.get_running_loop().call_later(UPSTREAM_LEAVE_S, leave)


def _warm_wanted(track, session) -> bool:
    """`session`, a connected dialled origin, may hold a paused standby
    of `track`, a live track served by another dialled origin."""
    return (session in _upstreams and _session_live(session)
            and not track._closed and not track.finished
            and track.pending_publish is None and track._end_at is None
            and id(_upstream_session(track)) in _upstream_url
            and not track.feeds_from(session))


def _arm_standbys(track) -> None:
    """A paused standby of `track` on each other dialled origin."""
    for session in _dialled():
        if _warm_wanted(track, session):
            _spawn(_subscribe_warm(track, session))


def _arm_dialled(session) -> None:
    """A dialled origin (re)connected: a paused standby on it of each
    track another dialled origin serves."""
    for track in list(_tracks.values()):
        if _warm_wanted(track, session):
            _spawn(_subscribe_warm(track, session))


def _watch_silence() -> None:
    global _silence_watch
    if _silence_watch is None or _silence_watch.done():
        _silence_watch = asyncio.ensure_future(_check_silence())


async def _check_silence() -> None:
    """Probe a paused standby of each track silent past its span, settle
    probes, and retry failed standby SUBSCRIBEs."""
    while _upstream_urls:
        await asyncio.sleep(SILENCE_CHECK_S)
        now = time.monotonic()
        for track in list(_tracks.values()):
            if track._clock is not None:
                track.check_silence(now)
            if track._warm_retry:
                for session in _dialled():
                    due = track._warm_retry.get(id(session))
                    if due is not None and now >= due[0] and \
                            _warm_wanted(track, session):
                        _spawn(_subscribe_warm(track, session))


def _announced_match(ns: tuple) -> list[tuple]:
    """Announced namespaces covering `ns`, longest (most specific) first.

    Namespace Prefix Matching (transport §2.4): fields are compared
    sequentially and each must match exactly; an announcement with the
    same or fewer fields than the request qualifies. So announcing
    (foo) covers a SUBSCRIBE for (foo, bar), while (foobar) does not —
    which is why this compares tuple fields and never a joined string.
    """
    hits = [a for a in _announced
            if len(a) <= len(ns) and ns[:len(a)] == a]
    return sorted(hits, key=len, reverse=True)


def _track_live(track) -> bool:
    """A track is usable while it is still producing and the session
    feeding it is still open.

    Liveness is not session-scoped alone: a track ends while its session
    stays open, and a peer's connection can linger for its whole idle
    timeout after it is done. Acking a finished track to a new
    subscriber delivers nothing.
    """
    if track.finished:
        return False
    if track.pending_publish is not None:
        return _session_live(track.pending_publish[0])
    return (track.held or _session_live(_upstream_session(track))
            or any(_session_live(f.session) for f in track.standby)
            or any(_session_live(f.session) for f in track.warm))


def _upstream_session(track):
    """The session objects arrive on: the publisher for a bare PUBLISH,
    or the session the upstream subscription was made over."""
    up = track.upstream
    if up is None:
        return None
    return up if hasattr(up, "_moqt_session_closed") else getattr(
        up, "session", None)


def _session_live(session) -> bool:
    """False once the session has closed. A relay outlives its sessions,
    so anything cached against one has to be re-checked before reuse."""
    if session is None:
        return False
    fut = getattr(session, "_moqt_session_closed", None)
    return not (fut is not None and fut.done())


def _announcers(ns: tuple) -> list:
    """Live sessions that announced `ns` or a prefix of it."""
    out, seen = [], set()
    for a in _announced_match(ns):
        # Newest announcement first: a publisher that just announced is
        # the current authority, and a predecessor that has gone away may
        # not have been observed as closed yet. Trying it first would
        # stall the subscriber for the whole upstream timeout.
        for sess in reversed(list(_announced[a])):
            if not _session_live(sess):
                _forget_session(sess)
                continue
            if id(sess) not in seen:
                seen.add(id(sess))
                out.append(sess)
    return out


def _publishers_for(ns: tuple, name=None) -> list:
    """Publisher sessions that announced `ns` or a prefix of it, then the
    origins we dialled, then the fabric when it announces the track."""
    out = _announcers(ns)
    seen = {id(s) for s in out}
    # An origin we dialled advertises nothing to us, so ask it last:
    # _establish_upstream tries candidates in turn and moves on when one
    # does not serve the track.
    for sess in _dialled():
        if id(sess) not in seen:
            seen.add(id(sess))
            out.append(sess)
    fabric = _fabric
    if fabric is not None and fabric.covers(ns, name):
        out.append(fabric.source)
    return out


def _fetch_sources(ns: tuple, track_name) -> list:
    """Sessions to FETCH a track from: the one serving it, then the
    publishers of `ns`; not the fabric, which serves no FETCH."""
    name = (track_name.encode() if isinstance(track_name, str)
            else bytes(track_name))
    track = _tracks.get((tuple(ns), name))
    owner = _track_owner(track) if track is not None else None
    pubs = [p for p in _publishers_for(ns)
            if not isinstance(p, FabricSource)]
    if isinstance(owner, FabricSource):
        owner = None
    if not _session_live(owner) or any(p is owner for p in pubs):
        return pubs
    return [owner, *pubs]


# Relay-wide cache budget (--cache-bytes).
CACHE_BUDGET_BYTES = 256 * 1024 * 1024
# Per-track cache bound: an eighth of the budget.
CACHE_BYTES = CACHE_BUDGET_BYTES // 8
# Seconds of each track's newest objects the budget takes last.
CACHE_FLOOR_S = 10.0
# Groups below where upstream delivery began that a join backfills.
BACKFILL_GROUPS = 8
# Groups behind the newest whose copy detection and stream state is kept.
STATE_GROUPS = 32
# Groups behind the newest a track tells apart, to count each once.
RECENT_GROUPS = 64
_RECENT_MASK = (1 << RECENT_GROUPS) - 1
# A track's _eog_open before it holds a stream.
_NO_EOG: frozenset = frozenset()

# Requests one session may hold open; see the module docstring.
MAX_NAMESPACES_PER_SESSION = 256
MAX_SUBSCRIPTIONS_PER_SESSION = 1024
# Retry Interval of a cap refusal: milliseconds before a retry, plus one.
CAP_RETRY_MS = 1000
# --max-subscribers, 0 = no limit; a refusal's Retry Interval spans
# ADMISSION_RETRY_MS.
ADMISSION_RETRY_MS = (5000, 15000)
MAX_SUBSCRIBERS = 0
_admission_refused = 0
# A first SUBSCRIBE is refused the same way while the event loop is
# saturated: from when the median of its last SATURATED_SAMPLES lag
# samples is over the first value, in seconds, until it is under the second.
SATURATED_LAG_S = (1.0, 0.25)
SATURATED_SAMPLES = 5
_saturated_now = False
# Admission guards keeping per-address totals of the _Tally counts.
_count_watchers: "weakref.WeakSet[Any]" = weakref.WeakSet()


class _Tally(Counter):
    """Counts by id(session) whose changes, through item assignment, del,
    pop and clear, reach _count_watchers as count `index` of
    _session_counts."""

    def __init__(self, index: int) -> None:
        super().__init__()
        self.index = index

    def _moved(self, sid: int, delta: int) -> None:
        for guard in _count_watchers:
            guard.count_changed(sid, self.index, delta)

    def __setitem__(self, sid: int, n: int) -> None:
        delta = n - dict.get(self, sid, 0)
        dict.__setitem__(self, sid, n)
        if delta and _count_watchers:
            self._moved(sid, delta)

    def __delitem__(self, elem: Any) -> None:
        n = dict.pop(self, elem, 0)
        if n and _count_watchers:
            self._moved(elem, -n)

    def pop(self, sid: int, *default: Any) -> Any:
        if sid not in self:
            return dict.pop(self, sid, *default)
        n = dict.pop(self, sid)
        if n and _count_watchers:
            self._moved(sid, -n)
        return n

    def clear(self) -> None:
        if _count_watchers:
            for sid, n in list(self.items()):
                if n:
                    self._moved(sid, -n)
        dict.clear(self)


# id(session) -> its SUBSCRIBE handlers still running.
_subscribing: Counter = _Tally(0)
# id(session) -> downstream subscriptions it holds, and namespace requests;
# the scans in _session_subscriptions/_session_namespaces correct them.
_ds_held: Counter = _Tally(0)
_ns_held: Counter = _Tally(1)
# (id(session), cap) already warned about.
_cap_warned: set = set()

# Order among data streams of one band (--stream-scheduling).
STREAM_SCHEDULING = "chain"


@lru_cache(maxsize=None)
def _band_of(priority, discipline) -> int:
    return to_stream_priority(priority, discipline=discipline)


def _stream_band(session, priority, subscriber_priority=None,
                 fetch=False) -> int:
    """Transport band for a downstream data stream of this publisher
    priority under a request of this subscriber priority; with `fetch`,
    a FETCH's, below every live band on the session."""
    if priority is None or not 0 <= priority <= 255:
        priority = 128
    sched = getattr(session, 'stream_scheduling', None) or STREAM_SCHEDULING
    table = getattr(session, 'band_table', None)
    if table is None:
        return _band_of(priority, sched)
    sub = 128 if subscriber_priority is None else subscriber_priority
    if fetch:
        return table(sub, sched, fetch=True)[priority]
    return table(sub, sched)[priority]


def _fill_place(track, d, order, start, end, largest, pub, prio=None,
                holder=None, fetch=True):
    """d's FillPlace for a joining FETCH (`fetch`) or a fill at subscriber
    priority `prio`, held as `holder`; its objects of publisher priority
    `pub` (FillStreams.place). d's lane checks make it give way."""
    session = d.session
    chain = (d.alias + 1 if d.alias is not None and getattr(
        session, 'stream_scheduling', None) == "chain" else 0)
    place = d.filling.place(
        chain, d.priority, order, d.group_order, start, end, largest,
        lambda: _stream_band(session, pub, d.priority),
        partial(_stream_band, session, pub, fetch=fetch), prio=prio,
        holder=holder, fetch=fetch, default_order=track.default_order())
    if place is not None:
        place.watched = bool(chain)
    return place


def _keep_place(d, request_id, place) -> None:
    """Move `place` with d's bands and run d's lane check now, and again
    when it moves before live: the check sets when it gives way."""
    d.filling.keep(request_id, place)
    if place is not None and place.watched:
        place.on_ahead = partial(_check_lane_now, d)
        _check_lane_now(d)


def _check_lane_now(d) -> None:
    """Run d's lane check now."""
    if d.lane is not None:
        _due_lane(d.lane, time.monotonic())


def _reband_fetch(session, request_id, band) -> None:
    """Move a served FETCH's data stream to the band it maps to now."""
    sid = (getattr(session, '_served_fetch_streams', None)
           or {}).get(request_id)
    if sid is not None:
        session.set_stream_priority(sid, band())


def _no_tx(_stream_id) -> int:
    return 0


def _stream_budget(session):
    """The per-stream send budget (--max-inflight-bytes)."""
    return getattr(getattr(session, "_session", None),
                   "tx_max_inflight_bytes", None)


def _conn_gate(session):
    """The connection's TX gate on new streams (tx_max_queued_bytes)."""
    quic = getattr(session, "_quic", None)
    gate = getattr(quic, "tx_max_queued_bytes", None)
    if gate is None:
        gate = getattr(getattr(quic, "configuration", None),
                       "tx_max_queued_bytes", None)
    return gate


def _kib(n) -> str:
    if not n:
        return "none"
    return f"{n >> 20} MiB" if n % (1 << 20) == 0 else f"{n >> 10} KiB"


def _held_by_lanes() -> int:
    """Bytes the send lanes hold. A track's lanes queue the same objects, so
    each track counts its longest queue; transport backlog is per lane."""
    queued: dict = {}
    transport = 0
    for lane in _lanes:
        if lane.bytes > queued.get(lane.track, 0):
            queued[lane.track] = lane.bytes
        transport += lane.tx_bytes
    return sum(queued.values()) + transport


def _behind_first(lane) -> tuple:
    born = lane._oldest_born()
    return (born is None, born or 0.0)


def _budget_lanes() -> None:
    """Once the lanes are over --cache-bytes, and until they are back under
    7/8 of it, hold to LANE_BYTES those furthest behind, oldest unsent
    arrival first, as many as it takes to bring them under 7/8."""
    global _lane_bytes, _lanes_over_budget
    _lane_bytes = held = _held_by_lanes()
    floor = CACHE_BUDGET_BYTES * 7 // 8
    over = held > (floor if _lanes_over_budget else CACHE_BUDGET_BYTES)
    if over != _lanes_over_budget:
        _lanes_over_budget = over
        fanout = _fanout_on()
        if over:
            logger.warning(f"RELAY: send lanes hold {held} bytes, over "
                           f"--cache-bytes: those furthest behind are back "
                           f"to {LANE_BYTES} bytes"
                           f"{', none in a fanout' if fanout else ''}"
                           f"{_stream_backlog_note()}")
        else:
            logger.info(f"RELAY: send lanes hold {held} bytes: back to "
                        f"their deadlines{' and to fanout' if fanout else ''}")
    elif not over:
        return
    excess = held - floor if over else 0
    for lane in sorted(_lanes, key=_behind_first) if over else list(_lanes):
        cut = excess > 0
        if cut:
            excess -= max(0, lane.bytes + lane.tx_bytes - LANE_BYTES)
        if cut != lane._budget_cut:
            lane._budget_cut = cut
            lane._set_bound()


def _check_lanes() -> None:
    now = time.monotonic()
    _budget_lanes()
    for lane in list(_lanes):
        lane.check(now, LANE_STALL_S)


def _due_lane(lane, at) -> None:
    """Run `lane`'s time check at `at`, in place of any earlier one set."""
    lane._time_due = at
    heapq.heappush(_lane_due, (at, next(_lane_seq), lane))
    wake = _lane_wake
    if wake is not None and at < wake[0] and not wake[1].done():
        wake[1].set_result(None)


def _time_lanes(now) -> None:
    """Run the lane time checks due by `now`."""
    due = _lane_due
    while due and due[0][0] <= now:
        at, _n, lane = heapq.heappop(due)
        if at != lane._time_due or lane not in _lanes:
            continue
        try:
            nxt = lane.check_time(now)
        except Exception:
            logger.debug("RELAY: lane time check failed", exc_info=True)
            nxt = now + LANE_STALL_S
        if nxt is not None:
            _due_lane(lane, nxt)


def _wake_lanes(fut) -> None:
    if not fut.done():
        fut.set_result(None)


async def _watch_lanes() -> None:
    """Run each send lane's time check when due, and every lane's stall
    check a few times per LANE_STALL_S."""
    global _lane_wake
    loop = asyncio.get_running_loop()
    every = min(STATUS_INTERVAL_S, LANE_STALL_S / 4)
    stall_at = time.monotonic() + every
    while True:
        now = time.monotonic()
        at = min(_lane_due[0][0], stall_at) if _lane_due else stall_at
        if at > now:
            fut = loop.create_future()
            _lane_wake = (at, fut)
            timer = loop.call_later(at - now, _wake_lanes, fut)
            try:
                await fut
            finally:
                timer.cancel()
                _lane_wake = None
            now = time.monotonic()
        _time_lanes(now)
        if now < stall_at:
            continue
        stall_at = now + every
        try:
            _check_lanes()
        except Exception:
            logger.debug("RELAY: lane check failed", exc_info=True)


def _tx_used(session):
    """The session's per-stream count of bytes queued in the transport."""
    quic = getattr(session, "_quic", None)
    return getattr(quic, "tx_data_ring_used", None) or _no_tx


# MAX_FILTER_RANGES advertised at d20+ (§9.1.6).
MAX_FILTER_RANGES = 16

# Admits no object: a track the request's TRACK_PROPERTY_FILTERs exclude.
_REJECT_ALL = RangeFilters(((D20ParamType.OBJECTID_FILTER, RangeFilter()),),)

_ds_seq = itertools.count()
_SEQ = attrgetter("seq")


class _Downstream:
    """One downstream subscription to a relayed track."""

    __slots__ = ("session", "alias", "request_id", "forward", "window",
                 "joined_at", "replaying", "location_filter", "group_order",
                 "fills", "filling", "range_params", "filters", "lane",
                 "lost", "fence", "timeout", "subgroup_timeout",
                 "objects_sent", "bytes_sent", "largest_sent", "priority",
                 "reply_start", "key", "streams_before", "fill_streams",
                 "streams_reset", "restart", "report_fixed", "seq",
                 "since", "first_at", "paused_at", "paused_s", "asked_s")

    def __init__(self, session, alias, request_id, forward=True,
                 window=_UNFILTERED, priority=None):
        self.session = session
        self.alias = alias
        self.request_id = request_id
        # Creation order; a track's `downstream` is sorted by it.
        self.seq = next(_ds_seq)
        # Monotonic s: made as its subscription is established; its first
        # object sent, None before; paused since, None while forwarding.
        self.since = time.monotonic()
        self.first_at = None
        self.paused_at = None if forward else self.since
        # Seconds paused before `paused_at`; the relay's PUBLISH to it
        # answered after this long, None for a SUBSCRIBE.
        self.paused_s = 0.0
        self.asked_s = None
        # The track's (namespace, name).
        self.key = None
        # SUBSCRIBER_PRIORITY (§5.1.1); 128 when omitted (§9.20.7).
        self.priority = 128 if priority is None else priority
        # Forward State (§5.1): objects flow only while True.
        self.forward = forward
        # Filter window (§5.1.2): (start Location, End Group or None[,
        # last Object of the End Group]).
        self.window = window
        # Start implied by the Largest its SUBSCRIBE_OK reported, when that
        # differs from the window's.
        self.reply_start = None
        # Joining Location (§5.1): Largest when Forward State became 1.
        self.joined_at = None
        # Waiting for the cache replay queued for it; live objects skip it
        # until then and reach it through the replay.
        self.replaying = False
        # d20+ Location Filter and group order, for fill ranges (§3.4).
        self.location_filter = None
        self.group_order = None
        # Fill fetch stream tasks; cancelling one resets its stream.
        self.fills: set = set()
        # Its fill and joining FETCH streams that move with its band.
        self.filling = FillStreams(session)
        # Range Filter parameters in effect (§3.3.2), and their compiled
        # form for this track; None passes every object.
        self.range_params: dict = {}
        self.filters = None
        # Its _RelayLane, created with the first object for it.
        self.lane = None
        # Groups whose replay lacked objects it was owed: their streams
        # end in a reset.
        self.lost = ()
        # The track's fence when it joined: its joining FETCH and fills
        # start after that group.
        self.fence = None
        # Its OBJECT_ and SUBGROUP_DELIVERY_TIMEOUT in ms (§8); 0 sets
        # none.
        self.timeout = 0
        self.subgroup_timeout = 0
        # Streams of the track its session was sent before it; its fill
        # streams; its subgroup streams reset.
        self.streams_before = 0
        self.fill_streams = 0
        self.streams_reset = 0
        # Called instead of ending it with TOO_FAR_BEHIND, for a peer that
        # can't be told.
        self.restart = None
        # What its lane sent, counted with --trace-subscribers.
        self.objects_sent = self.bytes_sent = 0
        self.largest_sent = None
        # --session-analytics: its set's id and fixed members.
        self.report_fixed = None

    def set_forward(self, forward: bool) -> None:
        """Its Forward State, and the time paused."""
        if forward != self.forward:
            now = time.monotonic()
            if forward and self.paused_at is not None:
                self.paused_s += now - self.paused_at
                self.paused_at = None
            elif not forward:
                self.paused_at = now
        self.forward = forward

    def pause_time(self, now: float) -> float:
        """Seconds paused up to `now`."""
        at = self.paused_at
        return self.paused_s + (0.0 if at is None else max(0.0, now - at))

    def take_timeout(self, params) -> bool:
        """Record the OBJECT_ and (d18+) SUBGROUP_DELIVERY_TIMEOUT a
        SUBSCRIBE or REQUEST_UPDATE carries; absent keeps each. True when
        one changed."""
        params = params or {}
        changed = False
        value = params.get(ParamType.DELIVERY_TIMEOUT)
        if isinstance(value, int) and value != self.timeout:
            self.timeout, changed = value, True
        value = params.get(SUBGROUP_DELIVERY_TIMEOUT)
        if (isinstance(value, int) and value != self.subgroup_timeout
                and self.session._profile.vi64):
            self.subgroup_timeout, changed = value, True
        return changed

    def set_filters(self, params, track_properties) -> None:
        self.range_params = params
        compiled = RangeFilters.from_params(params).for_track(
            track_properties)
        self.filters = (_REJECT_ALL if compiled is None
                        else compiled or None)

    def admits(self, sgid, oid, prio, exts) -> bool:
        """The object passes the Range Filters."""
        return self.filters is None or self.filters.admits(
            sgid, oid, prio, exts)

    def passes(self, group_id, object_id) -> bool:
        """Forward State 1 and inside the filter window."""
        window = self.window
        if not self.forward or (group_id, object_id) < window[0]:
            return False
        end_group = window[1]
        if end_group is None or group_id < end_group:
            return True
        return group_id == end_group and (
            len(window) < 3 or object_id <= window[2])

    def past_end(self, group_id) -> bool:
        end_group = self.window[1]
        return end_group is not None and group_id > end_group

    @property
    def start(self):
        """Start Location; {0, 0} when unfiltered (d18 §5.1.2)."""
        return self.window[0]

    @property
    def owed_from(self):
        """Where its groups must be whole or reset (§11.3.2): the start
        its reply implied, else the window's."""
        return self.window[0] if self.reply_start is None else self.reply_start


# Records per cache block; a block also seals at CACHE_BLOCK_BYTES of
# their cost.
CACHE_BLOCK_OBJECTS = 512
# Per-record fields of a block's int column: group, subgroup, object,
# priority, status, shape code, properties charge, and where its
# properties sit in the sealed block's bytes. -1 stands for None.
_STRIDE = 9
_CHARGE = 6
_PSTART = 7
CACHE_BLOCK_BYTES = 256 * 1024

_OBJECT_STATUS = {int(s): s for s in ObjectStatus}
# Sort key of a record or fetch row: (group, object).
_LOCATION = itemgetter(0, 2)
# Shape codes: -1 None, 0-7 the three stream flags as bits, 8-9 a
# datagram and its end-of-group bit, 16 and up any other shape, interned.
_FLAG_SHAPES = tuple((bool(c & 1), bool(c & 2), bool(c & 4))
                     for c in range(8))
_DGRAM_SHAPES = (("DGRAM", False), ("DGRAM", True))
_OTHER_SHAPES: list = []
_OTHER_CODES: dict = {}


def _shape_code(shape) -> int:
    if shape is None:
        return -1
    if shape.__class__ is tuple:
        if (len(shape) == 3 and shape[0].__class__ is bool
                and shape[1].__class__ is bool
                and shape[2].__class__ is bool):
            return shape[0] | shape[1] << 1 | shape[2] << 2
        if (len(shape) == 2 and shape[0] == "DGRAM"
                and shape[1].__class__ is bool):
            return 8 + shape[1]
    # Keyed with the element types too, so True and 1 stay apart.
    key = (shape, tuple(map(type, shape)) if isinstance(shape, tuple)
           else type(shape))
    code = _OTHER_CODES.get(key)
    if code is None:
        code = _OTHER_CODES[key] = 16 + len(_OTHER_SHAPES)
        _OTHER_SHAPES.append(shape)
    return code


def _shape(code):
    if code < 0:
        return None
    if code < 8:
        return _FLAG_SHAPES[code]
    if code < 16:
        return _DGRAM_SHAPES[code - 8]
    return _OTHER_SHAPES[code - 16]


def _dump_props(exts):
    """Object Properties as marshal bytes; a dict subclass as a dict."""
    if isinstance(exts, dict) and exts.__class__ is not dict:
        exts = dict(exts)
    return marshal.dumps(exts)


def _record_cost(c) -> int:
    """A cache record's retained_object_bytes."""
    return c[9]


class _GroupKeys:
    """A set of (group, n) int pairs in sorted array columns, which the
    cyclic GC does not traverse."""

    __slots__ = ("_g", "_k")

    def __init__(self) -> None:
        self._g = array("q")
        self._k = array("q")

    def __len__(self) -> int:
        return len(self._g)

    def __iter__(self):
        return zip(self._g.tolist(), self._k.tolist())

    def _find(self, g, k) -> int:
        """Index of the first pair not below (g, k)."""
        gs, ks = self._g, self._k
        i = bisect_left(gs, g)
        n = len(gs)
        while i < n and gs[i] == g and ks[i] < k:
            i += 1
        return i

    def __contains__(self, key) -> bool:
        g, k = key
        i = self._find(g, k)
        return i < len(self._g) and self._g[i] == g and self._k[i] == k

    def add(self, key) -> None:
        g, k = key
        gs, ks = self._g, self._k
        n = len(gs)
        if not n or g > gs[-1] or (g == gs[-1] and k > ks[-1]):
            gs.append(g)
            ks.append(k)
            return
        i = self._find(g, k)
        if i == n or gs[i] != g or ks[i] != k:
            gs.insert(i, g)
            ks.insert(i, k)

    def update(self, keys) -> None:
        for key in keys:
            self.add(key)

    def drop_below(self, g) -> None:
        """Forget the pairs of groups below `g`."""
        i = bisect_left(self._g, g)
        del self._g[:i]
        del self._k[:i]


class _GroupIds:
    """The cached group IDs, ascending."""

    __slots__ = ("_c",)

    def __init__(self, cache) -> None:
        self._c = cache

    def __len__(self) -> int:
        return self._c.group_count()

    def __getitem__(self, i):
        c = self._c
        n = c.group_count()
        if i < 0:
            i += n
        if not 0 <= i < n:
            raise IndexError(i)
        return c._gid[c._h + i]

    def __iter__(self):
        c = self._c
        return iter(c._gid[c._h:].tolist())


class _ObjectCache:
    """A track's cached objects: group IDs ascending, each group's
    objects in arrival order, laid out so the cyclic GC has nothing to
    traverse per object.

    Records sit in arrival order in blocks held in columns: per block an
    int array of _STRIDE fields per record, an array of arrival times,
    the payloads and the properties as marshal bytes: lists while the
    block is open; once sealed, a tuple and one bytes object. A block with no
    live record is freed. Each group is a row of array columns: its ID,
    its record count, and the sequence number and block of its first
    and last record. A group's records are those with its ID from its
    first to its last; any other record with its ID is dead. Reads
    build record tuples (_rec) as they go."""

    __slots__ = ("_cols", "_born", "_pay", "_props", "_base", "_live",
                 "bytes", "payload", "_b0", "_seq", "_nbytes", "_gid",
                 "_cnt", "_fseq", "_fblk", "_lseq", "_lblk", "_h", "_n")

    def __init__(self) -> None:
        self.clear()

    def detach(self) -> tuple:
        """Empty the cache; its blocks (payloads, columns, arrival times,
        properties), for the caller to free."""
        blocks = (self._pay, self._cols, self._born, self._props)
        self.clear()
        return blocks

    def clear(self) -> None:
        # Per block; a sealed block's lists become a tuple and bytes, a
        # freed block's entries None.
        self._cols: list = [array("q")]
        self._born: list = [array("d")]
        self._pay: list = [[]]
        self._props: list = [[]]
        # Per block: sequence number of its first record, live records.
        self._base = array("q", [0])
        self._live = array("q", [0])
        # Cost of the live records, and their payload bytes.
        self.bytes = 0
        self.payload = 0
        # Number of the first block held.
        self._b0 = 0
        self._seq = 0
        # Cost of the open block's records.
        self._nbytes = 0
        self._gid = array("q")
        self._cnt = array("q")
        self._fseq = array("q")
        self._fblk = array("q")
        self._lseq = array("q")
        self._lblk = array("q")
        # Rows before this are dropped groups.
        self._h = 0
        self._n = 0

    def __len__(self) -> int:
        return self._n

    def __bool__(self) -> bool:
        return self._n > 0

    def _rec(self, k, j) -> tuple:
        """Record `j` of held block `k`: (group, subgroup, object,
        payload, properties, priority, status, shape, arrival,
        retained_object_bytes)."""
        cols = self._cols[k]
        x = j * _STRIDE
        gid, sg, oid, pr, st, sh, charge, ps, pl = cols[x:x + _STRIDE]
        props = self._props[k]
        if props.__class__ is list:
            p = props[j]
        else:
            p = None if pl < 0 else props[ps:ps + pl]
        pay = self._pay[k][j]
        return (gid, None if sg < 0 else sg, oid, pay,
                None if p is None else marshal.loads(p),
                None if pr < 0 else pr,
                None if st < 0 else _OBJECT_STATUS.get(st, st), _shape(sh),
                self._born[k][j], retained_object_bytes(pay) + charge)

    def _cost(self, k, j) -> int:
        return (retained_object_bytes(self._pay[k][j])
                + self._cols[k][j * _STRIDE + _CHARGE])

    def _at(self, b, seq):
        """(held block, index) of a record."""
        k = b - self._b0
        return k, seq - self._base[k]

    def _locs(self, i) -> list:
        """(held block, index) of row `i`'s records, in arrival order."""
        g = self._gid[i]
        fs, ls = self._fseq[i], self._lseq[i]
        colsl, base, b0 = self._cols, self._base, self._b0
        out = []
        for k in range(self._fblk[i] - b0, self._lblk[i] - b0 + 1):
            cols = colsl[k]
            if cols is None:
                continue
            s0 = base[k]
            lo = fs - s0
            for j in range(lo if lo > 0 else 0,
                           min(ls - s0 + 1, len(cols) // _STRIDE)):
                if cols[j * _STRIDE] == g:
                    out.append((k, j))
        return out

    def _scan(self, i) -> list:
        return [self._rec(k, j) for k, j in self._locs(i)]

    def _row(self, gid) -> int:
        g = self._gid
        n = len(g)
        if n > self._h and g[n - 1] == gid:
            return n - 1
        i = bisect_left(g, gid, self._h)
        return i if i < n and g[i] == gid else -1

    def __iter__(self):
        for i in range(self._h, len(self._gid)):
            yield from self._scan(i)

    def __reversed__(self):
        for i in reversed(range(self._h, len(self._gid))):
            yield from reversed(self._scan(i))

    def __getitem__(self, i):
        """The first (0) or the last (-1) object."""
        if self._n and i == 0:
            return self._rec(*self._at(self._fblk[self._h],
                                       self._fseq[self._h]))
        if self._n and i == -1:
            return self._rec(*self._at(self._lblk[-1], self._lseq[-1]))
        raise IndexError(i)

    def head(self):
        """(group, object) of the first object."""
        k, j = self._at(self._fblk[self._h], self._fseq[self._h])
        x = j * _STRIDE
        return self._cols[k][x], self._cols[k][x + 2]

    def born(self, n):
        """Arrival of the first object of the `n`th oldest group, or of
        the last object for -1."""
        if n < 0:
            k, j = self._at(self._lblk[-1], self._lseq[-1])
        else:
            i = self._h + n
            k, j = self._at(self._fblk[i], self._fseq[i])
        return self._born[k][j]

    def group_count(self) -> int:
        return len(self._gid) - self._h

    def groups(self) -> _GroupIds:
        """Cached group IDs, ascending."""
        return _GroupIds(self)

    def group(self, gid) -> list:
        i = self._row(gid)
        return [] if i < 0 else self._scan(i)

    def group_oids(self, gid) -> list:
        """(object, status) of a group's objects, in arrival order;
        status -1 for none."""
        i = self._row(gid)
        if i < 0:
            return []
        colsl = self._cols
        return [(colsl[k][j * _STRIDE + 2], colsl[k][j * _STRIDE + 4])
                for k, j in self._locs(i)]

    def between(self, lo, hi=None) -> list:
        """Objects of groups `lo` through `hi` (None: the newest), in no
        set order."""
        return [self._rec(k, j) for k, j in self._span(lo, hi)]

    def fetch_rows(self, lo, hi=None) -> list:
        """between() as (group, subgroup, object, payload, properties,
        priority, status)."""
        out = []
        colsl, pays, propsl = self._cols, self._pay, self._props
        for k, a, b in self._ranges(lo, hi):
            props = propsl[k]
            it = iter(colsl[k][a * _STRIDE:b * _STRIDE])
            for j, pay, (gid, sg, oid, pr, st, _, _, ps, pl) in zip(
                    range(a, b), pays[k][a:b], zip(*[it] * _STRIDE)):
                p = (props[j] if props.__class__ is list
                     else None if pl < 0 else props[ps:ps + pl])
                out.append((gid, None if sg < 0 else sg, oid, pay,
                            None if p is None else marshal.loads(p),
                            None if pr < 0 else pr,
                            None if st < 0 else _OBJECT_STATUS.get(st, st)))
        return out

    def arrivals(self, lo, hi=None) -> dict:
        """(group, object) -> arrival of the objects of groups `lo`
        through `hi`."""
        out = {}
        colsl, bornl = self._cols, self._born
        for k, a, b in self._ranges(lo, hi):
            cols, born = colsl[k], bornl[k]
            for j in range(a, b):
                x = j * _STRIDE
                out[cols[x], cols[x + 2]] = born[j]
        return out

    def _span(self, lo, hi) -> list:
        """(held block, index) of the objects of groups `lo` through
        `hi`."""
        return [(k, x) for k, a, b in self._ranges(lo, hi)
                for x in range(a, b)]

    def _ranges(self, lo, hi) -> list:
        """(held block, first index, end index) runs of the objects of
        groups `lo` through `hi`."""
        g = self._gid
        i = bisect_left(g, lo, self._h)
        j = len(g) if hi is None else bisect_right(g, hi, self._h)
        if j - i < 2:
            return [(k, x, x + 1) for k, x in self._locs(i)] if j > i else []
        # The span the groups' records lie in: when it holds just as many
        # records, all are theirs; else one pass keeps those of their
        # IDs, and a count above theirs means dead ones are among them.
        fseq, lseq = self._fseq[i:j], self._lseq[i:j]
        a = i + fseq.index(min(fseq))
        m = i + lseq.index(max(lseq))
        fs, ls = self._fseq[a], self._lseq[m]
        total = sum(self._cnt[i:j])
        whole = ls - fs + 1 == total
        glo, ghi = g[i], g[j - 1]
        colsl, base, b0 = self._cols, self._base, self._b0
        runs = []
        n = 0
        for k in range(self._fblk[a] - b0, self._lblk[m] - b0 + 1):
            cols = colsl[k]
            if cols is None:
                continue
            s0 = base[k]
            first = fs - s0
            start = first if first > 0 else 0
            stop = min(ls - s0 + 1, len(cols) // _STRIDE)
            if whole:
                runs.append((k, start, stop))
                n += stop - start
                continue
            for x in range(start, stop):
                if glo <= cols[x * _STRIDE] <= ghi:
                    runs.append((k, x, x + 1))
                    n += 1
        if n != total:
            return [(k, x, x + 1) for y in range(i, j)
                    for k, x in self._locs(y)]
        return runs

    def ids_below(self, gid, n) -> list:
        """The newest `n` cached group IDs below `gid`, ascending."""
        i = bisect_left(self._gid, gid, self._h)
        return self._gid[max(self._h, i - n):i].tolist()

    def append(self, gid, sgid, oid, payload, exts, prio, status, shape,
               born, cost=None) -> int:
        """Add an object; returns its retained_object_bytes, `cost` when
        known."""
        if exts is None:
            props, charge = None, 0
        else:
            props = _dump_props(exts)
            charge = (properties_charge(exts) if cost is None
                      else cost - retained_object_bytes(payload))
        seq = self._seq
        self._seq = seq + 1
        cols = self._cols[-1]
        cols.extend((gid, -1 if sgid is None else sgid, oid,
                     -1 if prio is None else prio,
                     -1 if status is None else status,
                     -1 if shape is None else _shape_code(shape),
                     charge, 0, -1))
        k = len(self._cols) - 1
        self._born[k].append(born)
        self._pay[k].append(payload)
        self._props[k].append(props)
        self._live[k] += 1
        plen = len(payload) if payload else 0
        size = _delivery.OBJECT_RECORD_BYTES + plen + charge
        self.bytes += size
        self.payload += plen
        b = self._b0 + k
        g = self._gid
        n = len(g)
        if n > self._h and g[n - 1] == gid:
            i = n - 1
        elif n == self._h or gid > g[n - 1]:
            i = n
            g.append(gid)
            self._cnt.append(0)
            self._fseq.append(seq)
            self._fblk.append(b)
            self._lseq.append(seq)
            self._lblk.append(b)
        else:
            i = bisect_left(g, gid, self._h)
            if i == n or g[i] != gid:
                g.insert(i, gid)
                self._cnt.insert(i, 0)
                self._fseq.insert(i, seq)
                self._fblk.insert(i, b)
                self._lseq.insert(i, seq)
                self._lblk.insert(i, b)
        self._cnt[i] += 1
        self._lseq[i] = seq
        self._lblk[i] = b
        self._n += 1
        self._nbytes += size
        if (len(cols) >= CACHE_BLOCK_OBJECTS * _STRIDE
                or self._nbytes >= CACHE_BLOCK_BYTES):
            self._seal()
        return size

    def _seal(self) -> None:
        """Close the open block, freeing it when nothing in it lives."""
        if self._live[-1]:
            cols, props = self._cols[-1], self._props[-1]
            parts, pos = [], 0
            for j, p in enumerate(props):
                if p is not None:
                    cols[j * _STRIDE + _PSTART] = pos
                    cols[j * _STRIDE + _PSTART + 1] = len(p)
                    parts.append(p)
                    pos += len(p)
            self._props[-1] = b"".join(parts)
            # A tuple of untracked payloads is untracked by the first
            # collection that sees it; a list would be walked by each.
            self._pay[-1] = tuple(self._pay[-1])
        else:
            self._free(len(self._cols) - 1)
        self._cols.append(array("q"))
        self._born.append(array("d"))
        self._pay.append([])
        self._props.append([])
        self._base.append(self._seq)
        self._live.append(0)
        self._nbytes = 0
        if self._cols[0] is None:
            self._trim()

    def _free(self, k) -> None:
        self._cols[k] = self._born[k] = self._pay[k] = self._props[k] = None

    def _kill(self, k, j, cost) -> None:
        """Record `j` of held block `k`, of `cost`, is dead: its payload
        and properties are released, and the block once none is left."""
        self.bytes -= cost
        p = self._pay[k][j]
        if p:
            self.payload -= len(p)
        live = self._live
        live[k] -= 1
        if not live[k]:
            if k == len(live) - 1:
                self._seal()
            else:
                self._free(k)
                if k == 0:
                    self._trim()
            return
        pay = self._pay[k]
        if pay.__class__ is tuple:
            # Partly dead: sealed columns become lists again.
            self._pay[k] = pay = list(pay)
            self._props[k] = self._unjoin(k)
        pay[j] = None
        self._props[k][j] = None

    def _unjoin(self, k) -> list:
        """A sealed block's properties as one bytes object or None each."""
        blob, cols = self._props[k], self._cols[k]
        out = []
        for x in range(_PSTART, len(cols), _STRIDE):
            n = cols[x + 1]
            out.append(None if n < 0 else blob[cols[x]:cols[x] + n])
        return out

    def _trim(self) -> None:
        """Release the freed blocks at the front."""
        cols = self._cols
        k = 0
        while cols[k] is None:
            k += 1
        for col in (cols, self._born, self._pay, self._props, self._base,
                    self._live):
            del col[:k]
        self._b0 += k

    def _drop_row(self, i) -> None:
        cols = (self._gid, self._cnt, self._fseq, self._fblk, self._lseq,
                self._lblk)
        if i != self._h:
            for c in cols:
                del c[i]
            return
        h = self._h = i + 1
        n = len(self._gid)
        if h == n or (h >= 1024 and 2 * h >= n):
            for c in cols:
                del c[:h]
            self._h = 0

    def _pop_row(self, i, recs=False) -> list:
        """Drop row `i`: its records, or (group, object, cost) of each."""
        locs = self._locs(i)
        colsl = self._cols
        costs = [self._cost(k, j) for k, j in locs]
        if recs:
            out = [self._rec(k, j) for k, j in locs]
        else:
            out = [(colsl[k][j * _STRIDE], colsl[k][j * _STRIDE + 2], c)
                   for (k, j), c in zip(locs, costs)]
        self._n -= len(locs)
        self._drop_row(i)
        b0 = self._b0
        for (k, j), c in zip(locs, costs):
            # Killing may trim the front blocks, shifting held indexes.
            self._kill(k + b0 - self._b0, j, c)
        return out

    def _readd(self, recs) -> None:
        for r in recs:
            self.append(*r[:9], cost=r[9])

    def merge(self, new) -> None:
        """Add objects, given as append() arguments, keeping each group
        they land in in Object order."""
        for args in new:
            self.append(*args)
        for gid in {args[0] for args in new}:
            i = self._row(gid)
            oids = [self._cols[k][j * _STRIDE + 2] for k, j in self._locs(i)]
            if oids != sorted(oids):
                recs = self._pop_row(i, recs=True)
                recs.sort(key=lambda r: r[2])
                self._readd(recs)

    def popleft(self):
        """Drop the first object; returns its (group, object, cost)."""
        h = self._h
        b, s = self._fblk[h], self._fseq[h]
        k, j = self._at(b, s)
        cols = self._cols[k]
        x = j * _STRIDE
        gid = cols[x]
        cost = retained_object_bytes(self._pay[k][j]) + cols[x + _CHARGE]
        out = (gid, cols[x + 2], cost)
        self._n -= 1
        left = self._cnt[h] - 1
        if left:
            self._cnt[h] = left
            self._fblk[h], self._fseq[h] = self._next(gid, k, s + 1)
        else:
            self._drop_row(h)
        self._kill(k, j, cost)
        return out

    def _next(self, gid, k, seq):
        """(block number, sequence number) of the first record of `gid`
        at or after `seq`, which starts in held block `k`."""
        colsl, base = self._cols, self._base
        while True:
            cols = colsl[k]
            if cols is not None:
                s0 = base[k]
                for j in range(max(seq - s0, 0), len(cols) // _STRIDE):
                    if cols[j * _STRIDE] == gid:
                        return self._b0 + k, s0 + j
            k += 1

    def pop_group(self, gid) -> list:
        """Drop a group; returns (group, object, cost) of its objects."""
        i = self._row(gid)
        return [] if i < 0 else self._pop_row(i)

    def drop_through(self, last) -> list:
        """Drop the objects at or before Location `last`; returns their
        (group, object, cost)."""
        out = []
        g = self._gid
        while self._n and g[self._h] < last[0]:
            out.extend(self._pop_row(self._h))
        if self._n and g[self._h] == last[0]:
            recs = self._scan(self._h)
            if any(r[2] <= last[1] for r in recs):
                self._pop_row(self._h)
                out += [(r[0], r[2], r[9]) for r in recs if r[2] <= last[1]]
                self._readd([r for r in recs if r[2] > last[1]])
        return out

    def expired(self, oldest):
        """(Location of the newest object that arrived before `oldest`,
        or None; the earliest arrival not before it, or inf)."""
        last = None
        floor = float("inf")
        colsl, borns = self._cols, self._born
        for i in range(self._h, len(self._gid)):
            for k, j in self._locs(i):
                t = borns[k][j]
                if t < oldest:
                    loc = (colsl[k][j * _STRIDE], colsl[k][j * _STRIDE + 2])
                    if last is None or loc > last:
                        last = loc
                elif t < floor:
                    floor = t
        return last, floor


class _CacheBudget:
    """Cache bytes across all tracks, held to CACHE_BUDGET_BYTES by
    dropping the oldest group of the least recently used track, first
    from tracks above their floor."""

    def __init__(self) -> None:
        # Tracks holding cached objects, least recently used first.
        self.lru: OrderedDict = OrderedDict()
        self.bytes = 0
        self.evictions = 0
        # Live groups dropped at the hard ceiling.
        self.truncations = 0
        self._overrun = False

    def touch(self, track) -> None:
        """`track`'s cache was written, replayed or fetched from."""
        if track._cache:
            self.lru[track] = None
            self.lru.move_to_end(track)

    def forget(self, track) -> None:
        self.lru.pop(track, None)

    def enforce(self) -> None:
        while self.bytes > CACHE_BUDGET_BYTES:
            victim = next((t for t in self.lru if t._evictable()
                           and t._above_floor()), None) or next(
                (t for t in self.lru if t._evictable()), None)
            if victim is None and self.bytes > CACHE_BUDGET_BYTES + CACHE_BYTES:
                largest = max(self.lru, key=lambda t: t._cache_bytes,
                              default=None)
                if largest is not None:
                    largest._truncate_live()
                    self.truncations += 1
                    continue
            if victim is None:
                if not self._overrun:
                    self._overrun = True
                    logger.warning(
                        f"RELAY: cache {self.bytes} bytes over its "
                        f"{CACHE_BUDGET_BYTES}-byte budget: the rest is "
                        f"subscribed tracks' live groups")
                return
            victim._drop_oldest_group()
            self.evictions += 1
        self._overrun = False


_budget = _CacheBudget()

# Blocks of dropped caches, newest last, freed a slice per loop pass:
# freeing a whole track's cache at once pauses the loop for its size.
_unfreed: deque = deque()
RELEASE_SLICE_S = 0.002
_releasing = None


def _free_later(blocks) -> None:
    """Free a dropped cache's blocks (detach()) a slice per loop pass,
    newest first; at once without a running loop. Takes them as they
    are: the caller pays nothing per block."""
    global _releasing
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _unfreed.append(blocks)
    if _releasing is not loop:
        _releasing = loop
        loop.call_soon(_free_some)


def _free_some() -> None:
    global _releasing
    end = time.perf_counter() + RELEASE_SLICE_S
    while _unfreed:
        pay, *columns = _unfreed[-1]
        while pay:
            block = pay[-1]
            if block:
                if block.__class__ is not list:
                    block = pay[-1] = list(block)
                del block[-32:]
            else:
                pay.pop()
                for col in columns:
                    col.pop()
            if time.perf_counter() >= end:
                asyncio.get_running_loop().call_soon(_free_some)
                return
        _unfreed.pop()
    _releasing = None

# Send lanes still running, including those draining past their track.
_lanes: set = set()
# id(session) -> {lane: None}: the same lanes by session.
_session_lanes: dict = {}
# (time, n, lane): lane time checks, soonest first; stale once the lane's
# _time_due differs.
_lane_due: list = []
_lane_seq = itertools.count()
# (time, future) the lane timer sleeps to, None while it runs.
_lane_wake = None
# What the lanes hold, and whether that is over --cache-bytes.
_lane_bytes = 0
_lanes_over_budget = False
# The listeners' serve() handles, for the transport readout in lane warnings.
_listeners: list = []


def _tightest(*limits):
    """The smallest of the non-zero, non-None limits; None for none."""
    return min((x for x in limits if x), default=None)


def _item(gid, live, sgid, oid, payload, exts, prio, status, shape,
          encoded=None, cost=None, born=None) -> tuple:
    """A SendLane item for a relayed object, or for a stream marker when
    `oid` is None. `live` objects count against LANE_BYTES, a cache
    replay does not; `cost` is the object's retained_object_bytes, when
    already known; `born` its arrival time, None to never expire it."""
    if cost is None:
        cost = 0 if oid is None else retained_object_bytes(payload, exts)
    return (gid, cost, live, born, sgid, oid, payload, exts, prio, status,
            shape, encoded)


class _RelayDelivery:
    """A subscriber's side of a relayed track, written by its SendLane:
    streams keep the upstream (group, subgroup) structure."""

    __slots__ = ("track", "d", "session", "sid", "lane")

    def __init__(self, track, d):
        self.track = track
        self.d = d
        self.session = d.session
        self.sid = id(d.session)
        self.lane = None

    def send(self, item, end=None):
        """True once written, else the awaitable that finishes the write."""
        (gid, _cost, _live, _born, sgid, oid, payload, exts, prio, status,
         shape, encoded) = item
        track, d = self.track, self.d
        if oid is not None:
            size = len(payload or b"")
            track._objects_out += 1
            track._bytes_out += size
            if not status:
                d.objects_sent += 1
                d.bytes_sent += size
            if _born is not None:
                track._tx_born[self.sid] = _born
        if end is not None and end[5] is not None:
            track._objects_out += 1
        rest = track._forward_one(self.session, d.alias, gid, sgid, oid,
                                  payload, exts, prio, status, shape, encoded,
                                  start=d.owed_from, lost=d.lost, lane=self.lane,
                                  end=None if end is None else (end[5], end[9]))
        return True if rest is None else rest

    def send_nowait(self, item) -> object:
        """send(item) when it completes now: a live datagram, or an object
        or stream end on an open stream that the transport takes. True
        once written; None, nothing written, when it has to wait; END_DUE,
        nothing written, for a new stream whose end is queued behind."""
        (gid, _cost, live, _born, sgid, oid, payload, exts, prio, status,
         shape, encoded) = item
        if not live:
            return None
        track, d, session = self.track, self.d, self.session
        if not (shape.__class__ is tuple and shape and shape[0] == "DGRAM"
                ) and ((id(session), gid, sgid) not in track._streams
                       or (gid, sgid) in track._ends_due):
            if (_fanout and not _fanout_paused and status in _STREAM_ENDS
                    and len(track.downstream) >= FANOUT_MIN):
                # Fanout on, with viewers enough to form one: a stream end
                # leaves now, so the lane is idle when the next group
                # starts. A marker on its open stream is written with the
                # FIN; a FIN with no stream is done.
                if (id(session), gid, sgid) not in track._streams:
                    return True if oid is None and status == "END" else None
                if oid is None:
                    return None
            else:
                # A stream end queued behind leaves with the lane's last
                # write.
                if ((id(session), gid, sgid) not in track._streams
                        and (gid, sgid) in track._ends_due
                        and oid is not None and status not in _STREAM_ENDS):
                    return END_DUE
                return None
        if track._forward_one(session, d.alias, gid, sgid, oid, payload,
                              exts, prio, status, shape, encoded,
                              start=d.owed_from, lost=d.lost,
                              nowait=True) is _NOT_SENT:
            return None
        if oid is not None:
            size = len(payload or b"")
            track._objects_out += 1
            track._bytes_out += size
            if not status:
                d.objects_sent += 1
                d.bytes_sent += size
            if _born is not None:
                track._tx_born[self.sid] = _born
        return True

    def send_whole_nowait(self, item, end) -> bool:
        """Open, write and end a stream holding object `item` and the end
        `end` queued behind it, when that completes now."""
        (gid, _cost, live, _born, sgid, oid, payload, exts, prio, status,
         shape, encoded) = item
        if not live:
            return False
        track, d, session = self.track, self.d, self.session
        if track._forward_one(session, d.alias, gid, sgid, oid, payload,
                              exts, prio, status, shape, encoded,
                              start=d.owed_from, lost=d.lost,
                              end=(end[5], end[9]),
                              nowait=True) is _NOT_SENT:
            return False
        size = len(payload or b"")
        track._objects_out += 1
        track._bytes_out += size
        if not status:
            d.objects_sent += 1
            d.bytes_sent += size
        if _born is not None:
            track._tx_born[self.sid] = _born
        if end[5] is not None:
            track._objects_out += 1
        return True

    @staticmethod
    def ends_stream(item, nxt) -> bool:
        """`nxt`, queued behind object `item`, ends the subgroup stream
        `item` is written on."""
        shape = item[10]
        return (nxt[0] == item[0] and item[5] is not None
                and nxt[9] in _STREAM_ENDS and nxt[4] == item[4]
                and item[9] not in _STREAM_ENDS
                and not (shape and shape[0] == "DGRAM"))

    def reset_below(self, floor, code=StreamResetCode.CANCELLED) -> None:
        self.track._reset_streams(self.session, floor, code)

    def close_streams(self) -> None:
        self.track._close_streams(self.session)

    def final(self, status_code, reason) -> None:
        self.track._end(self.d, status_code, None, reason)

    def tx_queued(self, floor=None) -> int:
        return self.track._tx_queued(self.session, floor)

    def expire(self, group_id) -> bool:
        return self.track._expire(self.session, group_id)


class _TracedRelayDelivery(_RelayDelivery):
    """--trace-subscribers: also keeps the largest Location sent."""

    __slots__ = ()
    send_nowait = None

    def send(self, item, end=None):
        rest = super().send(item, end)
        for it in (item,) if end is None else (item, end):
            oid = it[5]
            if oid is not None:
                d = self.d
                loc = (it[0], oid)
                if d.largest_sent is None or loc > d.largest_sent:
                    d.largest_sent = loc
        return rest


class _RelayLane(SendLane):
    """One subscriber's SendLane, registered for the lane checks and the
    status page. It sheds once the oldest live object its subscriber has
    not been sent is more than `deadline` old, counting what the
    transport still holds of the track's streams: check_time(), run when
    that object reaches the deadline, marks it late, the next object
    offered confirms. By bytes, past LANE_BYTES, only without a deadline
    or while it is among the furthest behind over --cache-bytes. A failed
    write drops the subscriber."""

    log = logger
    prefix = "RELAY: "
    # Held to LANE_BYTES, being among the furthest behind over --cache-bytes.
    _budget_cut = False
    # Where _item() puts the payload.
    payload_at = 6
    # As SendLane's counters: the relay-link its session is, None for one
    # not another relay's; payload of the objects past the delivery
    # timeout, also in dropped_payload.
    link = None
    expired_payload = 0
    # Bytes held at the last shed, for its log line.
    _held_bytes = 0
    # With a delivery timeout: since when every measure of how far behind
    # it is has been over --max-queue-age, or its deadline if longer; None
    # while not.
    _far_since = None

    def __init__(self, track, d):
        writer = (_TracedRelayDelivery if _trace_subscribers
                  else _RelayDelivery)(track, d)
        self._sid = id(d.session)
        # The track's marks from this one on are the lane's own.
        self._mark0 = track._marks_n
        # Arrival time of the oldest live object held, as last read.
        self._oldest = None
        # When check_time() is due, None for never.
        self._time_due = None
        # Its deadline is a delivery timeout, not --max-queue-age.
        self.timed = False
        # The last shed's cause: byte cap, else seconds behind.
        self._capped = False
        self._behind = 0.0
        super().__init__(writer, max_bytes=LANE_BYTES)
        self.on_too_far_behind = track.too_far_behind
        writer.lane = self
        self.track = track
        # None once the lane has stopped (_ended).
        self.d: Any = d
        if _session_analytics or (_events is not None
                                  and _events.reports is not None):
            self.on_sent = self._first_sent
        self._catalog = track.key[1] in CATALOG_TRACKS
        link = _link_of(d.session)
        if link is not None:
            self.link = link
        _lanes.add(self)
        _session_lanes.setdefault(self._sid, {})[self] = None
        track._lanes.add(self)

    def _first_sent(self, item) -> None:
        """Analytics: note the first object sent, once. Not of datagrams,
        which a fanout can send past the lane."""
        if item[5] is None:
            return
        self.on_sent = None
        shape = item[10]
        if (shape.__class__ is tuple and shape and shape[0] == "DGRAM"
                or self.track._fanout_dg is not None):
            return
        d = self.d
        if d is not None:
            if d.first_at is None:
                d.first_at = time.monotonic()
            if _events is not None:
                _events.first_object(d.session, d.request_id)

    def _set_bound(self) -> None:
        # 0: no byte bound.
        self.bound = (LANE_BYTES if self._budget_cut
                      or self._deadline is None else 0)
        if self.bound:
            self.track._fanout_leave_session(self._sid, "bounded")

    @SendLane.deadline.setter
    def deadline(self, value) -> None:
        SendLane.deadline.fset(self, value)
        if self._deadline is not None:
            track = self.track
            track._mark_s = max(track._mark_s, self._deadline / LANE_MARKS)
        # The crossing may come sooner.
        _due_lane(self, time.monotonic())

    def _probe(self, floor) -> None:
        super()._probe(floor)
        if self._deadline is not None:
            self._oldest = self._oldest_born()

    def _oldest_born(self):
        """Arrival time of the oldest live object not yet sent. The
        transport sends a session's streams of the track oldest first, so
        its oldest unsent byte is `tx_bytes` before the end of what was
        written; the first of the track's marks past it gives its time, at
        most one mark late. Else the oldest queued, None for none."""
        if self.tx_bytes:
            track, sid = self.track, self._sid
            marks = track._marks
            # Older marks may hold another session's count under a reused id.
            lo = max(0, self._mark0 - track._marks_n + len(marks))
            hist = _fanout and track._fanout_hist.get(sid)
            if hist:
                born = track._fanout_oldest(sid, hist, self.tx_bytes, lo)
            else:
                unsent = track._tx_written.get(sid, 0) - self.tx_bytes
                i = bisect_right(marks, unsent, lo,
                                 key=lambda m: m[0].get(sid, 0))
                born = (marks[i][1] if i < len(marks)
                        else track._tx_born).get(sid)
            if born is not None:
                return born
        low = self._discard_below
        for it in self.items:
            if (it[0].__class__ is not str and it[3] is not None and it[2]
                    and it[0] >= low):
                return it[3]
        return None

    def _late(self, item) -> bool:
        """The oldest live object held is past the deadline at `item`'s
        arrival."""
        oldest, born = self._oldest, item[3]
        return (oldest is not None and born is not None
                and born - oldest > self._deadline)

    def check_time(self, now) -> float | None:
        """Mark the lane late if the oldest live object it holds arrived
        more than `deadline` before `now`, and let its subscription's fills
        give way to live within it (FillStreams.watch). When to check
        next: when that object reaches the deadline, else a deadline from
        now, or sooner for the fills; None without a deadline."""
        deadline = self._deadline
        if deadline is None or self.stopped:
            self.late = False
            return None
        self._probe(self.floor)
        oldest = self._oldest
        if self._stays_behind(now, 0.0 if oldest is None else now - oldest):
            return None
        if oldest is None:
            at = now + deadline
        else:
            at = oldest + deadline
            if now > at:
                # The next object offered reschedules. A fanout member
                # leaves now, so that object reaches its lane.
                self.late = True
                self.cool(now)
                self.track._fanout_leave_session(self._sid, "late")
                at = now + deadline
            elif at <= now:
                at = math.nextafter(now, math.inf)
        fills = self.d.filling
        if not fills:
            return at
        try:
            fill_at = fills.watch(now, oldest, deadline, self.timed)
        except Exception:
            logger.debug("RELAY: fill check failed", exc_info=True)
            return at
        return at if fill_at is None else max(min(at, fill_at),
                                              math.nextafter(now, math.inf))

    def _over(self, item) -> bool:
        held = self.bytes + self.tx_bytes
        if self.bound and held > self.bound:
            self._capped, self._held_bytes = True, held
            self.cut_code = StreamResetCode.CANCELLED
            self.cool(time.monotonic())
            return True
        if not self.late or self._deadline is None or item[3] is None:
            return False
        self._probe(self.floor)
        self.late = False
        if not self._late(item):
            oldest = self._oldest
            _due_lane(self, (item[3] if oldest is None else oldest)
                      + self._deadline)
            return False
        # Once shed, what is held is newer.
        _due_lane(self, item[3])
        self._capped, self._held_bytes = False, self.bytes + self.tx_bytes
        self._behind = item[3] - self._oldest
        if self._stays_behind(item[3], self._behind):
            return False
        # Past the deadline the expiry path enforces (§8).
        self.cut_code = StreamResetCode.DELIVERY_TIMEOUT
        self.cool(time.monotonic())
        return True

    def _stays_behind(self, now, behind) -> bool:
        """With a delivery timeout, a queue age of `behind` seconds at `now`:
        once every such measure has been over --max-queue-age, or its
        deadline if longer, for that long, it is ended with TOO_FAR_BEHIND,
        True."""
        limit = max(_max_queue_age_s, self._deadline or 0.0)
        if behind <= limit or not (self.may_drop and _max_queue_age_s):
            if self._far_since is not None:
                self._far_since = None
            return False
        since = self._far_since
        if since is None:
            self._far_since = now
            return False
        if now - since < limit:
            return False
        self._too_far_behind(
            f"queue age {round(behind * 1000)} ms (delivery timeout "
            f"{round(self._deadline * 1000)} ms) for "
            f"{round((now - since) * 1000)} ms, "
            f"{self.bytes + self.tx_bytes} bytes held",
            f"past --max-queue-age {round(_max_queue_age_s * 1000)} ms"
            if limit == _max_queue_age_s
            else f"past its {round(limit * 1000)} ms delivery timeout")
        return True

    def _may_shed(self) -> bool:
        # Past the deadline, MAX_CACHE_DURATION's drops too.
        return self.may_drop if self._capped else self.may_expire

    def _expires(self, item) -> bool:
        # True drops the object as expired: its payload is counted here,
        # off the send loop.
        if not super()._expires(item):
            return False
        n = len(item[self.payload_at] or b"")
        self.dropped_payload += n
        self.expired_payload += n
        return True

    def _keeps(self, item) -> bool:
        if self._catalog:
            return True
        if self.bound and self.bytes + self.tx_bytes > self.bound:
            return False
        return self._deadline is None or not self._late(item)

    def _shed_reason(self) -> str:
        if self._capped:
            why = (" (send lanes over --cache-bytes)" if self._budget_cut
                   else "")
            return (f"at its {self.bound}-byte cap{why}, {self._held_bytes} bytes "
                    f"held")
        return (f"queue age {round(self._behind * 1000)} ms "
                f"({self._limit_name()} {round(self._deadline * 1000)} ms), "
                f"{self._held_bytes} bytes held")

    def _limit_name(self) -> str:
        if self.timed:
            return "delivery timeout"
        if self._deadline == self.track._max_age_s():
            return "MAX_CACHE_DURATION"
        return "--max-queue-age"

    def _ended(self, task) -> None:
        super()._ended(task)
        # Bound to the lane: a reference cycle.
        self.on_sent = None
        if self.stopped:
            # Its delivery and downstream point back at it: once it has
            # stopped, those links only keep the session alive for a GC pass.
            writer = self.writer
            writer.lane = writer.d = self.d = None

    def _exit(self) -> None:
        _lanes.discard(self)
        mine = _session_lanes.get(self._sid)
        if mine is not None:
            mine.pop(self, None)
            if not mine:
                del _session_lanes[self._sid]
        self._time_due = None
        self.track._fanout_leave_session(self._sid, "lane ended")
        # stop() and the task's exit both land here: transfer once.
        track = self.track
        if self in track._lanes:
            track._lanes.discard(self)
            track._shed_done += self.shed_bytes
            track._dropped_done += self.shed + self.expired
            track._expired_done += self.expired
            track._dropped_payload_done += self.dropped_payload
            track._expired_payload_done += self.expired_payload
            if self.link is not None and self.d is not None:
                # Final: leaving the fanout above added what it sent.
                sent = self.d.bytes_sent
                track._relay_out_done += sent
                _link_out_done[self.link] = (_link_out_done.get(self.link, 0)
                                             + sent)
        super()._exit()

    def _who(self) -> str:
        session = self.d.session
        info = _sessions.get(id(session))
        key = self.track.key
        addr = _addr_of(session)
        peer = f"{addr[0]}:{addr[1]}" if isinstance(addr, tuple) else addr
        return (f"sub {info['id'] if info else '?'} {peer}"
                f" {track_text(key)}"
                f" request {self.d.request_id}")

    def _stall_detail(self) -> str:
        session = self.d.session
        backlog = sum(t._tx_queued(session) for t in list(_tracks.values()))
        ring = _tx_used(session)(self.sid) if self.sid is not None else 0
        return (f"tx_backlog={backlog} stream {self.sid} ring_used={ring} "
                f"(budget {_kib(_stream_budget(session))}, "
                f"conn gate {_kib(_conn_gate(session))})")

    def _woke(self) -> bool:
        if _session_live(self.d.session):
            return True
        self.track.drop_session(self.d.session)
        return False

    def _failed(self, item, error) -> bool:
        # CancelledError here is a session that ended mid-write.
        log = (logger.debug if isinstance(error, asyncio.CancelledError)
               else logger.warning)
        log(f"RELAY: forward to {self._who()} failed, dropping the "
            f"subscriber: {error!r}")
        logger.debug("RELAY: forward failure", exc_info=error)
        # A session that closed left on its own: not a drop.
        if _session_live(self.d.session):
            self.track._drops += 1
        self.track.drop_session(self.d.session)
        return False


class _Feed:
    """A further publisher's subscription to a relayed track (§7.6)."""

    __slots__ = ("sub", "ended", "props", "bound")

    def __init__(self):
        self.sub = None
        # Accepted: the handlers under its alias are its own.
        self.bound = False
        # Its subgroup streams ended, against its PUBLISH_DONE Stream Count.
        self.ended = 0
        self.props: dict = {}

    @property
    def session(self):
        return getattr(self.sub, "session", None)

    def _owns(self, session, alias) -> bool:
        """The handlers under `alias` are still this feed's."""
        return True

    def update(self, forward, reply=False):
        """REQUEST_UPDATE its Forward State; with `reply`, returns a task
        for its REQUEST_OK, else None."""
        session, rid = self.session, getattr(self.sub, "request_id", None)
        if rid is None or not _session_live(session):
            return None
        try:
            sent = session.request_update(rid, forward=forward,
                                          wait_response=reply)
        except Exception:
            logger.debug("RELAY: updating a standby upstream failed",
                         exc_info=True)
            return None
        return asyncio.ensure_future(sent) if reply else None

    def release(self, cancel=False) -> None:
        """Drop its handlers, once; with `cancel`, its request too."""
        session = self.session
        alias = getattr(self.sub, "track_alias", None)
        if not self.bound or session is None or alias is None:
            return
        self.bound = False
        if cancel and _session_live(session):
            _cancel_request(session, self.sub.request_id)
        if not self._owns(session, alias):
            return
        try:
            session.unregister_object_handler(alias)
            session.unregister_stream_end_handler(alias)
        except Exception:
            logger.debug("RELAY: releasing standby handlers failed",
                         exc_info=True)


class _PushedFeed(_Feed):
    """A further publisher's PUBLISH of a relayed track (§7.3)."""

    __slots__ = ("track", "msg", "handler")

    def __init__(self, track, session, msg):
        super().__init__()
        self.track = track
        self.msg = msg
        largest = ((msg.largest_group_id, msg.largest_object_id)
                   if getattr(msg, "content_exists", 0) else None)
        self.sub = SimpleNamespace(session=session, request_id=msg.request_id,
                                   track_alias=msg.track_alias,
                                   largest=largest)
        self.handler = self._on_object

    def _on_object(self, msg, size, ts, group_id, subgroup_id):
        self.track.on_object(msg, size, ts, group_id, subgroup_id, feed=self)

    def _owns(self, session, alias) -> bool:
        # The publisher may reuse the alias once its PUBLISH is done.
        return (getattr(session, "_object_handlers", {}).get(alias)
                is self.handler)


class _WarmFeed(_Feed):
    """A paused standby SUBSCRIBE on a dialled origin (Forward State 0):
    it carries nothing until a failover raises it."""

    __slots__ = ("rx", "until")

    def __init__(self):
        super().__init__()
        # Objects received.
        self.rx = 0
        # While probed: when the probe gives up.
        self.until = None

    @property
    def url(self):
        return _upstream_url.get(id(self.session))


class _Repair:
    """After a failover to a paused standby: the objects from `start` up
    to the feed's first live one are fetched through it, and what it
    delivers meanwhile is held."""

    __slots__ = ("feed", "start", "keep", "first", "held", "task", "budget")

    def __init__(self, feed, start, keep, budget):
        self.feed = feed
        self.start = start
        # Subgroups the lost feed left open.
        self.keep = keep
        self.first = None
        self.held: list = []
        self.task = None
        self.budget = budget


def _ignore_object(*_args, **_kw) -> None:
    """A closed track's upstream on_object."""


class _RelayedTrack(FanoutTrack):
    """Upstream subscriptions to a track, one per publisher, fanned out
    to N downstream subscribers.

    Transport §"Relays": a Full Track Name is matched exactly against
    existing upstream subscriptions, so a second downstream subscriber
    for the same track joins this fan-out instead of opening a second
    upstream SUBSCRIBE.

    Objects arrive on a synchronous callback. One task per track takes
    them in arrival order, caches and filters them, and hands each to
    every subscriber's _RelayLane, which does the writing.
    """

    log = logger
    prefix = "RELAY: "
    # Report counts, class attributes until first set: instance attributes
    # added in __init__ cost the hot paths their specialized attribute
    # loads. Payload of the objects ended lanes dropped, and of them
    # expired; payload those lanes sent to other relays.
    _dropped_payload_done = _expired_payload_done = _relay_out_done = 0
    # Distinct groups received: the newest, and a bit for each of the
    # RECENT_GROUPS up to it that arrived. Groups whose Object 0 and end
    # both arrived; upstream streams reset; copies dropped by merges
    # replaced since; gap FETCHes sent after a failover.
    _groups_seen = 0
    _top_gid = -1
    _recent = 0
    _groups_done = _resets_in = _copies_done = _repairs = 0
    # A subgroup stream arrived; the publisher priority of all of them, -1
    # for several; a group arrived on several, and the group of the last.
    _streamed = _subgroups = False
    _prio_in = _stream_gid = None
    # (group, subgroup) of upstream streams whose header says they hold
    # their group's end, until it arrives; a set once there is one.
    _eog_open: Any = _NO_EOG
    # Its feeding request's time paused, from the first pause:
    # [(id(session), request ID), paused since or None, seconds before].
    _pause_clock = None

    def __init__(self, key):
        super().__init__()
        self.key = key
        self.upstream = None
        # Other publishers' feeds, subscribed (§7.6) or PUBLISHed (§7.3):
        # all forward objects, and one takes over when the serving one ends.
        self.standby: list[_Feed] = []
        # The standby now serving as primary; None while the first
        # upstream does.
        self.feed = None
        # Sessions a standby SUBSCRIBE is outstanding on.
        self._joining: set = set()
        # Paused standbys on other dialled origins, in --upstream order.
        self.warm: list[_WarmFeed] = []
        # The paused standby raised to see whether it carries newer objects.
        self._probe = None
        # last_rx of the silence last probed: one probe per silence.
        self._probed_at = None
        # Arrivals of taken objects, sampled by the silence check once a
        # paused standby is armed, and (_objects_in, _groups_in) at the
        # last sample.
        self._clock = None
        self._seen = (0, 0)
        # A probe switches on an object past this Location.
        self._probe_from = None
        self._repair = None
        # id(session) -> (when a failed standby SUBSCRIBE on it is retried,
        # the delay that set).
        self._warm_retry: dict = {}
        # Location of the End of Track taken: nothing past it is forwarded
        # and no standby takes over.
        self._end_at = None
        # Flow B: the publisher's PUBLISH, held until someone subscribes.
        self.pending_publish = None   # (session, Publish msg)
        # Upstream Forward State is 0: answered so in PUBLISH_OK, or
        # lowered by --pause-after; a forwarding subscriber raises it.
        self.paused = False
        # Paused by --pause-after, after taking objects.
        self.lowered = False
        # Largest group before the last resume: cached groups up to it
        # are stale for subscribers joining since.
        self.fence = None
        # Each pause's gap in the cache, [first Location missing, first
        # received after the resume or None while paused].
        self._gaps = []
        # The publisher's Largest from its REQUEST_OK to the last pause.
        self.pause_largest = None
        # Task resolving to that Largest, for a resume sent before it.
        self.pause_reply = None
        # The PUBLISH serving this track, once answered.
        self.publish_msg = None
        # Loop time since which no subscriber has forwarded, else None.
        self.unwatched_since = None
        # Never paused once flowing, until its publisher ends it.
        self.active = _active_match(key)
        if self.active:
            logger.info(f"RELAY: active track {track_text(key)}: once flowing, never "
                        f"paused until its publisher ends it")
        # Resumed after a pause: the next object sets complete_from.
        self._resync = False
        self.downstream: list[_Downstream] = []
        # id(session) -> its entries in `downstream`, in join order.
        self._ds_of: dict = {}
        # Send lanes still running, including those of subscribers that
        # have left `downstream` and are draining to their PUBLISH_DONE.
        self._lanes: set = set()
        # Arrival time of the next object that marks.
        self._mark_at = 0.0
        # Seconds of arrivals between marks.
        self._mark_s = LANE_MARK_S
        self.queue = asyncio.Queue()
        # (group, subgroup) -> stream ends queued for the forward loop.
        self._ends_due: dict = {}
        self.task = None
        # A downstream SUBSCRIBE is establishing this track: an upstream
        # terminal that lands first waits in the queue for it.
        self.attaching = False
        # (id(session), group, subgroup) -> (stream_id, SubgroupHeader)
        self._streams = {}
        # id(session) -> its downstream's bands by publisher priority.
        self._bands: dict = {}
        # id(session) -> {(group, subgroup): (stream_id, header length)} of
        # the streams opened, kept past FIN until the transport has drained
        # them.
        self._tx_streams: dict = {}
        # id(session) -> SubgroupTimer, for subscribers with a
        # SUBGROUP_DELIVERY_TIMEOUT.
        self._subgroup_timers: dict = {}
        # id(session) -> subgroup streams opened (PUBLISH_DONE count)
        self._sent_streams = {}
        # Rotates where each object's per-viewer writes start.
        self._turn = 0
        # (id(session), group, subgroup) whose stream the subscriber
        # stopped: its later objects are skipped, never reopened (§11.3.2).
        self._stopped = set()
        # The same keys by id(session).
        self._stopped_of: dict = {}
        self._finished = False
        # Closed: takes no objects and never restarts its drain.
        self._closed = False
        # Alias of the PUBLISH feeding this track, on the publisher's session.
        self.publish_alias = None
        # Recent objects for FETCH and replay, bounded by bytes; a relay
        # with no cache can serve no fetch at all, and an unbounded one
        # is a leak.
        self._cache = _ObjectCache()
        self._cache_bytes = 0
        # No cached object arrived before this.
        self._born_floor = float("inf")
        # Per-group state below this group is swept on the next _prune().
        self._pruned_to = 0
        # Newest group due to sweep the state only live arrivals
        # consult, and the floor of the last sweep.
        self._state_to = 0
        self._state_floor = 0
        # Live group dropped at the relay's hard ceiling: the rest of it
        # is not cached.
        self._uncached = None
        # Group -> largest Object ID dropped from, or never put in, the
        # cache.
        self._lost = {}
        # (group, subgroup) whose upstream stream ended cleanly; a replay
        # FINs them on the subscriber it serves.
        self._ended = _GroupKeys()
        # Objects from every publisher, deduplicated by Location once a
        # standby is asked; None stands for the first upstream.
        self.merge = ObjectMerge(self._ended)
        # (group, subgroup) whose first upstream object has arrived.
        self._opened = set()
        # Alias the upstream gave this track. A publisher may reuse one
        # across successive subscriptions on a session it keeps open, so
        # the registrations under it are released when the track ends.
        self.upstream_alias = None
        # Request id of the PUBLISH serving this track, so its
        # PUBLISH_DONE is matched to the right track on a session
        # publishing more than one.
        self.upstream_request_id = None
        # Largest Location (§10.2.11): largest reported or received.
        self.largest = None
        # From here on every upstream object of a subgroup reaches the
        # relay (§11.3.2); None when unknown.
        self.complete_from = None
        # Where the upstream filter starts; {0, 0} when unfiltered.
        self.upstream_from = None
        # Some object arrived as a datagram.
        self._datagrams = False
        # (value, Largest Group when sent) of the last NEW_GROUP_REQUEST
        # sent upstream.
        self.new_group_request = None
        # (group, 0) for groups whose Object 0 arrived from upstream:
        # complete from it.
        self._heads = _GroupKeys()
        # Location -> True: a backfill FETCH cached it, its live copy is
        # dropped; False: a gap FETCH cached it, its live copy is not.
        self._backfilled = {}
        # [lo, hi] spans the cache lacked that upstream was asked for.
        self._filled = []
        # [lo, hi] spans an upstream FETCH ended without, not fetched since.
        self._cut = []
        # A FETCH is asking upstream for some of them again.
        self._cut_asked = False
        # Track Properties as last received from upstream (§8.4): sent on
        # every reply for the track, replaced whole, never merged.
        self.properties: dict = {}
        # Upstream subgroup streams ended, against the Stream Count its
        # PUBLISH_DONE reports: the terminal waits for the objects.
        self._upstream_ended = 0
        self._pending_done = None
        self._done_timer = None
        # Objects taken from upstream / written downstream, reported at
        # the terminal: a subscriber short of objects is either a relay
        # that never received them or one that never forwarded them.
        self._objects_in = 0
        self._objects_out = 0
        # --upstream-resubscribe: loop time of the last, and the wait
        # before it.
        self._resubscribed_at = None
        self._resubscribe_wait = 0.0
        # While its dialled origin is lost (hold()): the timer that ends
        # it, and whether a SUBSCRIBE on an origin back is outstanding.
        self._held: asyncio.TimerHandle | None = None
        self._rejoining = False
        # Dashboard counters: payload bytes, most subscribers at once,
        # FETCHes served, subscribers dropped on a failed write.
        self._shed_done = 0      # bytes skipped by lanes that have ended
        # Objects lanes that have ended dropped, and the expired among them.
        self._dropped_done = self._expired_done = 0
        self._bytes_in = 0
        self._bytes_out = 0
        self._peak_subs = 0
        self._fetches = 0
        # FETCH payload bytes served, by source.
        self._fetch_bytes = {"cache": 0, "upstream": 0}
        self._drops = 0
        self._groups_in = 0
        self._last_gid = None
        self.created = time.time()

    @property
    def finished(self) -> bool:
        """True once the track has reached its terminal."""
        return self._finished

    def release_upstream(self) -> None:
        """Drop this track's handlers on the serving session, so a later
        subscription reusing the alias is not answered by a dead track."""
        if self.feed is not None:
            self.feed.release()
        session = _upstream_session(self)
        if session is None or self.upstream_alias is None:
            return
        if isinstance(session, FabricSource):
            session.unsubscribe(getattr(self.upstream, "request_id", None))
            session.unregister_object_handler(self.upstream_alias)
            session.unregister_stream_end_handler(self.upstream_alias)
            session.unregister_track_end_handler(self.upstream_alias)
            self.upstream_alias = None
            return
        try:
            session.unregister_object_handler(self.upstream_alias)
            session.unregister_stream_end_handler(self.upstream_alias)
            session._timing_watch.pop(self.upstream_alias, None)
        except Exception:
            logger.debug("RELAY: releasing upstream handlers failed",
                         exc_info=True)
        self.upstream_alias = None

    def _release_standby(self) -> None:
        for f in self.standby:
            f.release(cancel=True)
        self.standby.clear()
        for f in self.warm:
            f.release(cancel=True)
            f.sub.on_object = _ignore_object
            f.sub.on_done = None
        self.warm.clear()
        self._probe = None
        rep = self._repair
        self._repair = None
        if rep is not None and rep.task is not None:
            rep.task.cancel()

    def feeds_from(self, session) -> bool:
        """`session` feeds this track, or a standby SUBSCRIBE is
        outstanding on it."""
        return (_upstream_session(self) is session
                or id(session) in self._joining
                or any(f.session is session for f in self.standby)
                or any(f.session is session for f in self.warm))

    def add_warm(self, feed) -> None:
        self.warm.append(feed)
        self.warm.sort(key=lambda f: _rank(f.session))
        if self._clock is None:
            self._clock = ArrivalClock()
            self._seen = (self._objects_in, self._groups_in)
        feed.session.register_stream_end_handler(
            feed.sub.track_alias,
            lambda g, sg, clean=True, reset_code=0, f=feed:
            self.on_warm_end(f, g, sg, clean, reset_code))

    def on_warm(self, feed, msg, size, ts, group_id, subgroup_id) -> None:
        """An object from a paused standby: dropped unless it serves the
        track, or a probe of it shows an object newer than the last."""
        feed.rx += 1
        if self._closed:
            return
        if feed is not self.feed:
            if feed is not self._probe:
                return
            gid = getattr(msg, "group_id", None)
            gid = group_id if gid is None else gid
            if (gid, msg.object_id) <= self._probe_from:
                return
            self.promote(feed, "silent")
        rep = self._repair
        if rep is None or rep.feed is not feed:
            self.on_object(msg, size, ts, group_id, subgroup_id, feed=feed)
            return
        # The parser reuses msg for the stream's next object.
        held = copy.copy(msg)
        if isinstance(held.payload, memoryview):
            held.payload = bytes(held.payload)
        rep.held.append((False, held, size, ts, group_id, subgroup_id))
        if rep.first is None:
            gid = getattr(msg, "group_id", None)
            self._repair_first(rep, (group_id if gid is None else gid,
                                     msg.object_id))

    def on_warm_end(self, feed, group_id, subgroup_id, clean=True,
                    reset_code=0) -> None:
        if feed is not self.feed:
            return
        rep = self._repair
        if rep is not None and rep.feed is feed:
            rep.held.append((True, group_id, subgroup_id, clean, reset_code))
            return
        self.on_stream_end(group_id, subgroup_id, clean, reset_code,
                           feed=feed)

    def check_silence(self, now) -> None:
        """No object for the track's span while a paused standby exists:
        raise the first to see whether it carries newer objects. A probe
        that shows none by its deadline is paused again."""
        clock = self._clock
        n, g = self._objects_in, self._groups_in
        seen_n, seen_g = self._seen
        if n != seen_n:
            self._seen = (n, g)
            clock.note(now, g - seen_g)
        p = self._probe
        if p is not None:
            if n != seen_n:
                self._end_probe("the serving feed resumed")
            elif p.until is not None and now < p.until and p in self.warm:
                return
            else:
                self._end_probe("nothing newer")
            return
        if (self._repair is not None or self.paused or self.finished
                or self._closed or self.attaching
                or self._end_at is not None):
            return
        last = clock.last_rx
        if last is None or last == self._probed_at or self._last_gid is None:
            return
        span = clock.span(MIN_LOSS_SPAN_S)
        if now - last < span:
            return
        nxt = next((f for f in self.warm if _session_live(f.session)
                    and f.session in _upstreams), None)
        if nxt is None:
            return
        self._probed_at = last
        self._probe = nxt
        g = self._last_gid
        opens = [o for k, o in self.merge.carried(self.feed) if k[0] == g]
        self._probe_from = (g, max(opens) if opens else U64_MAX)
        nxt.until = now + max(span, PROBE_MIN_S)
        nxt.update(1)
        logger.info(f"RELAY: upstream {track_text(self.key)} silent "
                    f"{now - last:.2f} s: probing the standby on {nxt.url}")

    def _end_probe(self, why) -> None:
        p, self._probe = self._probe, None
        p.until = None
        p.update(0)
        logger.info(f"RELAY: standby {track_text(self.key)} on {p.url} paused again: "
                    f"{why}")

    def promote(self, nxt, why) -> None:
        """Paused standby `nxt` takes over: its Forward State is raised,
        the lost feed is dropped, and the objects between the last taken
        and its first live one are fetched through it. Subscribers keep
        their subscriptions."""
        if self._repair is not None:
            self._repair_done(self._repair, None)
        if nxt in self.warm:
            self.warm.remove(nxt)
        probed = self._probe is nxt
        self._probe = None
        nxt.until = None
        old = self.feed
        old_session = _upstream_session(self)
        old_url = _upstream_url.get(id(old_session))
        old_rid = getattr(self.upstream, "request_id", None)
        open_ = self.merge.carried(old)
        starts = [(k[0], last + 1) for k, last in open_]
        if not starts and self._last_gid is not None:
            starts.append((self._last_gid + 1, 0))
        self.release_upstream()
        self._unlink_upstream()
        if old_rid is not None and _session_live(old_session):
            _cancel_request(old_session, old_rid)
        self.upstream = nxt.sub
        self.upstream_alias = nxt.sub.track_alias
        self.upstream_request_id = None
        self.publish_msg = None
        self.feed = nxt
        self._upstream_ended = nxt.ended
        self.properties = nxt.props
        if self._done_timer is not None:
            self._done_timer.cancel()
            self._done_timer = None
        self._pending_done = None
        self.merge.add(nxt)
        keep = {k for k, _ in open_}
        for k in self.merge.drop(old, keep):
            self.queue.put_nowait((k[0], k[1], None, None, None, None,
                                   "RESET", StreamResetCode.CANCELLED))
        if not probed:
            nxt.update(1)
        budget = self._clock.span(MIN_LOSS_SPAN_S)
        rep = self._repair = _Repair(nxt, min(starts, default=None), keep,
                                     budget)
        asyncio.get_running_loop().call_later(
            budget, self._repair_unstarted, rep)
        self._clock.last_rx = time.monotonic()
        self._ensure_drain()
        logger.info(f"RELAY: upstream {track_text(self.key)} failed over ({why}) from "
                    f"{old_url} to {nxt.url}, alias={self.upstream_alias}, "
                    f"{len(self.warm)} standby")
        _arm_standbys(self)

    def _repair_unstarted(self, rep) -> None:
        if self._repair is rep and rep.first is None:
            self._repair_done(rep, None)

    def _repair_first(self, rep, first) -> None:
        rep.first = first
        if rep.start is None or rep.start >= first:
            self._repair_done(rep, [])
            return
        rep.task = asyncio.ensure_future(_gap_fetch(self, rep))

    def _repair_done(self, rep, objs) -> None:
        """Apply the fetched objects `objs` in order, ending the subgroups
        they complete, then what the feed delivered meanwhile. With None
        the lost feed's open subgroups are reset instead."""
        if self._repair is not rep:
            return
        self._repair = None
        feed = rep.feed
        if objs is None:
            reset = [k for k in sorted(rep.keep) if self.merge.abandon(k)]
            for k in reset:
                self.queue.put_nowait((k[0], k[1], None, None, None, None,
                                       "RESET", StreamResetCode.CANCELLED))
            logger.info(f"RELAY: gap repair {track_text(self.key)} from {rep.start} "
                        f"failed: {len(reset)} subgroup(s) reset")
        elif rep.first is not None:
            touched = set(rep.keep)
            for o in sorted(objs, key=lambda o: (
                    o.group_id, o.subgroup_id or 0, o.object_id)):
                sg = o.subgroup_id or 0
                touched.add((o.group_id, sg))
                self.on_object(o, len(o.payload), None, o.group_id, sg,
                               feed=feed)
            # Fetched objects are no sample of arrival timing.
            self._seen = (self._objects_in, self._groups_in)
            # The range ends at the first live object: groups before its
            # own came whole.
            for k in sorted(touched):
                if k[0] >= rep.first[0]:
                    continue
                self.merge.adopt(feed, k)
                if self.merge.end(feed, k[0], k[1], True, self._carried):
                    self.queue.put_nowait((k[0], k[1], None, None, None,
                                           None, "END", 0))
                    self._ended.add(k)
                    self._end_due(k, 1)
            if objs:
                logger.info(f"RELAY: gap repair {track_text(self.key)} fetched "
                            f"{len(objs)} object(s) {rep.start}.."
                            f"{rep.first}")
        if feed is self.feed and not self._closed:
            for item in rep.held:
                if item[0]:
                    self.on_stream_end(*item[1:], feed=feed)
                else:
                    self.on_object(*item[1:], feed=feed)
        self._ensure_drain()

    def add_standby(self, feed) -> None:
        self.standby.append(feed)
        self.merge.add(feed)
        feed.session.register_stream_end_handler(
            feed.sub.track_alias,
            lambda g, sg, clean=True, reset_code=0, f=feed:
            self.on_stream_end(g, sg, clean, reset_code, feed=f))
        self.note_largest(feed.sub.largest)

    def _carried(self, feed) -> bool:
        """`feed` (None: the first upstream) still feeds the track."""
        if feed is None:
            return self.feed is None and _session_live(_upstream_session(self))
        return ((feed is self.feed or feed in self.standby)
                and _session_live(feed.session))

    def _uncarry(self, feed) -> None:
        """`feed` has gone: reset downstream each open subgroup no other
        publisher carries."""
        for k in self.merge.drop(feed):
            self.queue.put_nowait((k[0], k[1], None, None, None, None,
                                   "RESET", StreamResetCode.CANCELLED))
        self._ensure_drain()

    def drop_feed(self, feed) -> bool:
        """A standby's subscription or PUBLISH ended, or its session
        closed."""
        if feed in self.warm:
            self.warm.remove(feed)
            if self._probe is feed:
                self._probe = None
            feed.release(cancel=True)
            logger.info(f"RELAY: standby {track_text(self.key)} on {feed.url} lost, "
                        f"{len(self.warm)} standby")
            return True
        if feed not in self.standby:
            return False
        self.standby.remove(feed)
        feed.release()
        self._uncarry(feed)
        return True

    def fail_over(self, key, how="failed over to another publisher") -> bool:
        """The serving publisher ended: a live standby, subscribed or
        PUBLISHed, takes its place. False when there is none."""
        if self._closed or self.pending_publish is not None:
            return False
        live = [f for f in self.standby if _session_live(f.session)]
        warm = [f for f in self.warm
                if _session_live(f.session) and f.session in _upstreams]
        if self._end_at is not None:
            if live or warm:
                logger.info(f"RELAY: upstream {track_text(key)} ended after End of "
                            f"Track {self._end_at}; {len(live + warm)} "
                            f"standby not taken over, ending the track")
            return False
        if not live:
            if not warm:
                return False
            self.promote(warm[0], "origin lost")
            return True
        nxt = live[0]
        self.standby.remove(nxt)
        old = self.feed
        self.release_upstream()
        self._release_publish()
        if isinstance(nxt, _PushedFeed):
            self.upstream = nxt.session
            self.upstream_alias = None
            self.upstream_request_id = nxt.msg.request_id
            self.publish_msg = nxt.msg
            alias = nxt.msg.track_alias
        else:
            self.upstream = nxt.sub
            alias = nxt.sub.track_alias
            self.upstream_alias = alias
            self.upstream_request_id = None
            self.publish_msg = None
        self.feed = nxt
        self._upstream_ended = nxt.ended
        self.properties = nxt.props
        if self._done_timer is not None:
            self._done_timer.cancel()
            self._done_timer = None
        self._pending_done = None
        self._uncarry(old)
        logger.info(f"RELAY: upstream {track_text(key)} {how}, alias={alias}, "
                    f"{len(self.standby)} standby{_copies_note(self)}")
        return True

    def resubscribe_upstream(self, status, reason, key) -> bool:
        """--upstream-resubscribe: the serving upstream subscription ended
        TOO_FAR_BEHIND and no standby took over. Subscribe again at the
        live edge on its session; subscribers with no delivery timeout,
        which cannot be given the gap, are ended with TOO_FAR_BEHIND.
        False when it does not apply."""
        session = _upstream_session(self)
        if (not _upstream_resubscribe
                or status != SubscribeDoneCode.TOO_FAR_BEHIND
                or not isinstance(self.upstream, SubscribedTrack)
                or isinstance(session, FabricSource)
                or not _session_live(session) or self._closed
                or self._finished or self._end_at is not None
                or self.pending_publish is not None):
            return False
        wait = self._resubscribe_wait = resubscribe_wait(
            self._resubscribed_at, self._resubscribe_wait, time.monotonic())
        ended = self.end_untimed("upstream too far behind")
        logger.info(f"RELAY: upstream {track_text(key)} ended TOO_FAR_BEHIND: "
                    f"subscribing again at the live edge in {wait:g} s; "
                    f"{len(self.downstream)} subscriber(s) with a delivery "
                    f"timeout kept, {ended} without one ended")
        _spawn(_resubscribe_upstream(self, key, session, wait, reason))
        return True

    def end_untimed(self, reason, lost=False) -> int:
        """§5.2: end each subscriber with no delivery timeout, which may
        not be given a gap: TOO_FAR_BEHIND, or INTERNAL_ERROR when the
        upstream was `lost`. Returns how many."""
        n = 0
        for d in list(self.downstream):
            if self._timeout_s(d) or self._subgroup_ms(d):
                continue
            if lost:
                self._ds_remove(d)
                self._hold_priority(d, release=True)
                self._end(d, SubscribeDoneCode.INTERNAL_ERROR,
                          StreamResetCode.INTERNAL_ERROR, reason)
            else:
                self._end_too_far(d, reason)
            n += 1
        return n

    @property
    def held(self) -> bool:
        """Its dialled origin was lost; it waits for one to come back."""
        return self._held is not None

    def hold(self, key) -> bool:
        """The dialled origin serving the track was lost and no standby
        took over. Subscribers with a delivery timeout stay, and the track
        is subscribed again on the first origin up (rejoin()) within
        UPSTREAM_HOLD_S; those without one are ended with INTERNAL_ERROR.
        False when it does not apply."""
        session = _upstream_session(self)
        if (self._closed or self._finished or self._end_at is not None
                or self.pending_publish is not None
                or not isinstance(self.upstream, SubscribedTrack)
                or isinstance(session, FabricSource)
                or id(session) not in _upstream_url):
            return False
        ended = self.end_untimed("upstream lost", lost=True)
        if not self.downstream:
            return False
        self._held = asyncio.get_running_loop().call_later(
            UPSTREAM_HOLD_S, self._hold_expired, key)
        logger.info(f"RELAY: upstream {track_text(key)} lost: {len(self.downstream)} "
                    f"subscriber(s) with a delivery timeout held up to "
                    f"{UPSTREAM_HOLD_S:g} s for an origin, {ended} without "
                    f"one ended")
        for up in _dialled():
            if _session_live(up):
                self.rejoin(key, up)
                break
        return True

    def rejoin(self, key, session) -> None:
        """A held track: subscribe again at the live edge on `session`, a
        dialled origin up, taking over at once."""
        if self._held is None or self._rejoining:
            return
        self._rejoining = True
        _spawn(self._rejoin(key, session))

    async def _rejoin(self, key, session) -> None:
        try:
            if (await _subscribe_standby(self, session, again=True)
                    and self.fail_over(key, "subscribed again on "
                                       f"{_upstream_url.get(id(session))}")):
                if self._held is not None:
                    self._held.cancel()
                    self._held = None
        finally:
            self._rejoining = False

    def _hold_expired(self, key) -> None:
        self._held = None
        if self._closed or self._finished:
            return
        logger.info(f"RELAY: upstream {track_text(key)} not back in "
                    f"{UPSTREAM_HOLD_S:g} s: ending the track")
        status = SubscribeDoneCode.INTERNAL_ERROR
        if self.task is None and not self.attaching:
            self.finish(status_code=status, reason="upstream lost")
            self.close()
            _drop_track(key, self)
        else:
            self._enqueue_terminal(status, "upstream lost", key)

    def _end_too_far(self, d, reason) -> None:
        """End `d` with TOO_FAR_BEHIND: its streams reset, then
        PUBLISH_DONE; or restart it."""
        if d.restart is not None and not self._finished:
            d.restart()
            return
        if d in self.downstream:
            self._ds_remove(d)
            self._hold_priority(d, release=True)
        self._end(d, SubscribeDoneCode.TOO_FAR_BEHIND,
                  StreamResetCode.TOO_FAR_BEHIND, reason)

    def close(self) -> None:
        """Release the fan-out: stop the drain and forget its streams."""
        self._closed = True
        if self._held is not None:
            self._held.cancel()
            self._held = None
        if self._done_timer is not None:
            self._done_timer.cancel()
            self._done_timer = None
        self._pending_done = None
        self.release_upstream()
        self._release_standby()
        self._release_publish()
        if self.task is not None:
            self.task.cancel()
            self.task = None
        self._release_downstream()
        self._drop_cache()
        self._unlink_upstream()

    def _unlink_upstream(self) -> None:
        """Drop the upstream subscriptions' references back to this
        track, so a closed track is freed by reference counting."""
        for sub in (self.upstream, getattr(self.feed, "sub", None)):
            if isinstance(sub, SubscribedTrack):
                sub.on_object = _ignore_object
                sub.on_done = None

    def _release_downstream(self) -> None:
        """Forget the subscribers; lanes draining to their PUBLISH_DONE
        keep their streams, the rest stop and their open streams reset."""
        self._fanout_end_all("track ended")
        for lane in list(self._lanes):
            if not lane.final:
                lane.stop()
        draining = {id(lane.d.session) for lane in self._lanes}
        for d in self.downstream:
            if id(d.session) not in draining and _session_live(d.session):
                self._close_streams(d.session, StreamResetCode.CANCELLED)
            self._hold_priority(d, release=True)
        self._ds_clear()
        self._fanout_hist.clear()
        for k in [k for k in self._streams if k[0] not in draining]:
            self._streams.pop(k, None)
        for k in [k for k in self._tx_streams if k not in draining]:
            del self._tx_streams[k]
        for k in [k for k in self._tx_written if k not in draining]:
            del self._tx_written[k]
        for k in [k for k in self._tx_born if k not in draining]:
            del self._tx_born[k]

    def _lane(self, d) -> "_RelayLane":
        if d.lane is None:
            d.lane = _RelayLane(self, d)
            self.time_lane(d)
        return d.lane

    def _timeout_s(self, d):
        """§8: the smaller non-zero of the publisher's and `d`'s
        OBJECT_DELIVERY_TIMEOUT, in seconds; None when neither sets one."""
        pub = self.properties.get(ParamType.DELIVERY_TIMEOUT)
        ms = _min_nonzero(pub if isinstance(pub, int) else 0, d.timeout)
        return ms / 1000 if ms else None

    def default_order(self) -> int:
        """The publisher's default group order (§10.5)."""
        return default_group_order(self.properties)

    def _max_age_s(self):
        """MAX_CACHE_DURATION (§12.3; d22 §10.3) in seconds, or None."""
        ms = self.properties.get(ParamType.MAX_CACHE_DURATION)
        return ms / 1000 if isinstance(ms, int) and ms else None

    def time_lane(self, d) -> None:
        """Set `d`'s lane deadline: its delivery timeout, else
        --max-queue-age, capped by MAX_CACHE_DURATION; whether it may drop; and its subgroup
        timer."""
        timeout, age = self._timeout_s(d), self._max_age_s()
        subgroup_ms = self._subgroup_ms(d)
        lane = d.lane
        if lane is not None:
            lane.timed = bool(timeout) and (age is None or timeout <= age)
            lane.deadline = _tightest(timeout or _max_queue_age_s, age)
            aged = age is not None and lane.deadline == age
            # §5.2: drops only where a delivery timeout applies; with only a
            # SUBGROUP_DELIVERY_TIMEOUT the deadline is --max-queue-age.
            lane.may_drop = (lane.timed or bool(subgroup_ms)
                             or (aged and bool(timeout)))
            # Past MAX_CACHE_DURATION objects are dropped in any case.
            lane.may_expire = lane.may_drop or aged
        self._time_subgroups(d, subgroup_ms)

    def _subgroup_ms(self, d) -> int:
        """§8: the smaller non-zero of the publisher's and `d`'s
        SUBGROUP_DELIVERY_TIMEOUT in ms, 0 for none."""
        pub = self.properties.get(SUBGROUP_DELIVERY_TIMEOUT)
        return _min_nonzero(pub if isinstance(pub, int) else 0,
                            d.subgroup_timeout)

    def _time_subgroups(self, d, ms) -> None:
        """`d`'s SUBGROUP_DELIVERY_TIMEOUT, `ms`, on its subgroup streams."""
        timers = self._subgroup_timers
        t = timers.get(id(d.session))
        if t is not None and t.session is not d.session:
            t = None
        if t is None:
            if not ms:
                return
            t = timers[id(d.session)] = SubgroupTimer(d.session)
        t.timeout = ms / 1000 if ms else None

    def _fin(self, session, group_key) -> None:
        """A subgroup stream to `session` is FINed: start its timer."""
        timers = self._subgroup_timers
        if timers:
            t = timers.get(id(session))
            if t is not None and t.session is session:
                sent = self._tx_streams.get(id(session), {}).get(group_key)
                if sent is not None:
                    t.complete(*sent)

    def _expire_cache(self) -> None:
        """Drop cached objects past MAX_CACHE_DURATION, and every object at
        or before the newest of them, keeping the cache contiguous: their
        state is unknown (§12.3), so a request for them goes upstream."""
        age = self._max_age_s()
        if age is None or not self._cache:
            return
        oldest = time.monotonic() - age
        if self._born_floor >= oldest:
            return
        last, self._born_floor = self._cache.expired(oldest)
        if last is None:
            return
        for gid, oid, _ in self._cache.drop_through(last):
            self._note_lost(gid, oid)
        self._sync_cache()
        self._prune()

    def _expire(self, session, group_id) -> bool:
        """§8: reset the session's open streams of the group with
        DELIVERY_TIMEOUT. True, skipping the rest of the group, unless the
        track sends datagrams: those are only dropped."""
        sk = id(session)
        self._fanout_leave_session(sk, "expired")
        streamed = False
        for group_key in list(self._tx_streams.get(sk, ())):
            if group_key[0] != group_id:
                continue
            k = (sk, *group_key)
            entry = self._streams.get(k)
            if entry is not None:
                self._reset(session, group_key, StreamResetCode.DELIVERY_TIMEOUT)
                self._streams.pop(k, None)
                streamed = True
        return streamed or not self._datagrams

    def _reset(self, session, group_key, code) -> None:
        """Reset a subgroup stream opened to `session`, keeping its header:
        without it the subscriber cannot count the stream (§11.3.2)."""
        sid, header_len = self._tx_streams[id(session)][group_key]
        session.stream_reset(sid, code, reliable_size=header_len)
        ds = self._ds_of.get(id(session))
        if ds:
            ds[-1].streams_reset += 1

    def shed_bytes(self) -> int:
        """Bytes its lanes skipped, ended lanes included."""
        return self._shed_done + sum(ln.shed_bytes for ln in self._lanes)

    def _queued(self, d) -> bool:
        """`d`'s lane still holds or is writing something."""
        return d.lane is not None and not d.lane.idle

    def _drop_cache(self) -> None:
        """Empty the cache and return its bytes to the relay budget."""
        _budget.bytes -= self._cache_bytes
        _budget.forget(self)
        _free_later(self._cache.detach())
        self._cache_bytes = 0
        self._born_floor = float("inf")

    def _release_publish(self) -> None:
        """Drop the PUBLISH's handlers on the publisher's session, unless a
        newer track on that session has taken the alias."""
        session = _upstream_session(self)
        alias, self.publish_alias = self.publish_alias, None
        if session is None or alias is None:
            return
        if getattr(session, "_object_handlers", {}).get(alias) != self.on_object:
            return
        session.unregister_object_handler(alias)
        session.unregister_stream_end_handler(alias)

    def finish(self, status_code=0x2, reset_code=None, reason="track ended"):
        """Terminate downstream subscriptions (§11.4.1): FIN any open
        subgroup streams (reset them with `reset_code` when given), then
        PUBLISH_DONE on each subscription's request stream — never let
        session teardown reset them. Once; later objects are dropped."""
        if self._finished:
            return
        self._finished = True
        for d in list(self.downstream):
            if reset_code is None and self._queued(d):
                d.lane.finish(status_code, reason)
            else:
                self._end(d, status_code, reset_code, reason)

    def too_far_behind(self, lane) -> None:
        """§5.2: end `lane`'s subscription, too far behind with no
        delivery timeout: its streams reset, FINed ones still unsent
        included, then PUBLISH_DONE TOO_FAR_BEHIND."""
        d = lane.d
        if d is not None and not lane.stopped:
            # The backlog would delay what it subscribes to next.
            self._reset_streams(d.session, float("inf"),
                                StreamResetCode.TOO_FAR_BEHIND)
            self._end_too_far(d, "too far behind")

    def end_downstream(self, d) -> None:
        """A subscription whose End is behind production (§5.1.2) ends
        with PUBLISH_DONE SUBSCRIPTION_ENDED; from d20 it stays open and
        only its streams close (d22 §3.3.1). Either follows what its lane
        holds."""
        if not d.session._profile.publish_done_subscription_ended:
            if self._queued(d):
                d.lane.close_streams()
                return
            try:
                self._close_streams(d.session)
            except Exception:
                logger.debug("RELAY: closing a subscriber's streams failed",
                             exc_info=True)
            return
        if d in self.downstream:
            self._ds_remove(d)
            self._hold_priority(d, release=True)
            if self._queued(d):
                d.lane.finish(SubscribeDoneCode.SUBSCRIPTION_ENDED,
                              "subscription ended")
                return
            self._end(d, SubscribeDoneCode.SUBSCRIPTION_ENDED, None,
                      "subscription ended")

    def _close_streams(self, session, reset_code=None) -> None:
        """FIN the session's open streams, or reset them with
        `reset_code`."""
        sk = id(session)
        self._fanout_leave_session(sk, "closed")
        # Every open stream is in the session's index too.
        for group_key in list(self._tx_streams.get(sk, ())):
            k = (sk, *group_key)
            entry = self._streams.get(k)
            if entry is None:
                continue
            sid = entry[0]
            if reset_code is None:
                session.stream_write(sid, b"", end_stream=True)
                self._fin(session, group_key)
            else:
                self._reset(session, group_key, reset_code)
            self._streams.pop(k, None)
        if reset_code is not None:
            self._tx_streams.pop(sk, None)

    def _reset_streams(self, session, below,
                       code=StreamResetCode.CANCELLED) -> None:
        """Reset the session's streams of groups below `below` with `code`:
        open ones, and FINed ones the transport has not yet sent out."""
        sk = id(session)
        self._fanout_leave_session(sk, "reset")
        tx = self._tx_streams.get(sk) or {}
        used = _tx_used(session)
        open_streams = []
        for k, (sid, _header_len) in list(tx.items()):
            if k[0] >= below:
                continue
            if (sk, *k) in self._streams:
                open_streams.append(k)
                continue
            if used(sid):
                self._reset(session, k, code)
            del tx[k]
        for k in open_streams:
            self._reset(session, k, code)
            self._streams.pop((sk, *k), None)
            tx.pop(k, None)

    def _tx_queued(self, session, floor=None) -> int:
        """Bytes the transport still holds on the session's streams of
        this track, groups below `floor` excepted. Drained FINed streams
        are forgotten."""
        tx = self._tx_streams.get(id(session))
        if not tx:
            return 0
        sk = id(session)
        used = _tx_used(session)
        total = 0
        for k, (sid, _header_len) in list(tx.items()):
            n = used(sid)
            if not n and (sk, *k) not in self._streams:
                del tx[k]
            elif floor is None or k[0] >= floor:
                total += n
        return total

    def _end(self, d, status_code, reset_code, reason) -> None:
        """FIN (or reset) a subscriber's open streams, then PUBLISH_DONE.
        Objects its lane still held are dropped, so its streams are reset."""
        session, lane = d.session, d.lane
        # Its lane may be opening a stream the subscriber gets or not.
        opening = (lane is not None and lane.busy and lane.opening
                   and lane.sid is None)
        if lane is not None and lane.stop() and reset_code is None:
            reset_code = StreamResetCode.CANCELLED
        if (status_code == SubscribeDoneCode.SUBSCRIPTION_ENDED
                and not session._profile.publish_done_subscription_ended):
            # A pre-d20 upstream's code; d20 has none.
            status_code = SubscribeDoneCode.TRACK_ENDED
        try:
            self._close_streams(session, reset_code)
            session.subscribe_done(
                request_id=d.request_id, status_code=status_code,
                stream_count=(
                    session._profile.unknown_stream_count if opening else
                    max(0, self._sent_streams.get(id(session), 0)
                        - d.streams_before)),
                reason=reason)
            _view_ended(d, self, status_code, reason)
        except ConnectionError:
            logger.debug("RELAY: ending a subscription on a closed session")
        except Exception:
            closing = (not _session_live(session)
                       or getattr(session, "_close_err", None) is not None)
            if closing:
                logger.debug("RELAY: ending a subscription on a closing "
                             "session", exc_info=True)
            else:
                logger.warning("RELAY: ending a subscription failed",
                               exc_info=True)
        # Done: its cancel handler would hold this track until the
        # session closes.
        handlers = getattr(session, "_request_cancel_handlers", None)
        if handlers:
            handlers.pop(d.request_id, None)

    def _enqueue_terminal(self, status, reason, key) -> None:
        """Terminal behind everything already queued."""
        if self._done_timer is not None:
            self._done_timer.cancel()
            self._done_timer = None
        self._pending_done = None
        self.queue.put_nowait((None, None, None, None, None, None,
                               "DONE", (status, reason, key)))

    def note_upstream_done(self, status, reason, key, stream_count) -> None:
        """§10.11: PUBLISH_DONE follows every stream the publisher opened,
        but those streams and the control message race each other on the
        wire. Hold the terminal until this track has seen Stream Count
        streams end, so a subscriber is not cut off mid-track."""
        need = int(stream_count or 0)
        if self._upstream_ended >= need:
            self._enqueue_terminal(status, reason, key)
            return
        self._pending_done = (status, reason, key, need)
        logger.info(f"RELAY: PUBLISH_DONE {track_text(key)} held for "
                    f"{need - self._upstream_ended} more stream(s)")
        loop = asyncio.get_running_loop()
        self._done_timer = loop.call_later(
            TERMINAL_GRACE_S, self._force_terminal)

    def _force_terminal(self) -> None:
        if self._pending_done is None:
            return
        status, reason, key, need = self._pending_done
        logger.info(f"RELAY: PUBLISH_DONE {track_text(key)} released on grace "
                    f"({self._upstream_ended}/{need} streams)")
        self._release_done(status, reason, key)

    def _check_pending_done(self) -> None:
        if self._pending_done is None:
            return
        status, reason, key, need = self._pending_done
        if self._upstream_ended >= need:
            self._release_done(status, reason, key)

    def _release_done(self, status, reason, key) -> None:
        """The held PUBLISH_DONE: a standby takes over unless an End of
        Track came first, else the terminal."""
        if (self.standby or self.warm) and self.fail_over(key):
            return
        if self.resubscribe_upstream(status, reason, key):
            return
        self._enqueue_terminal(status, reason, key)

    def on_stream_end(self, group_id, subgroup_id, clean=True, reset_code=0,
                      feed=None):
        """Upstream ended a subgroup stream: mirror it. A FIN becomes our
        FIN (the subscriber may infer end-of-group, §11.4.2); a reset
        becomes our reset with the same code, never a FIN. A malformed
        upstream track ends every downstream subscription with
        PUBLISH_DONE MALFORMED_TRACK (§2.4.2)."""
        if not clean:
            self._resets_in += 1
            reset_code = self._canonical_reset(reset_code, feed)
        if not clean and reset_code == StreamResetCode.MALFORMED_TRACK:
            self.finish(SubscribeDoneCode.MALFORMED_TRACK,
                        reset_code=StreamResetCode.MALFORMED_TRACK,
                        reason="malformed track")
            # Nothing from this track may be served or cached (§2.4.2):
            # drop the fan-out so a later SUBSCRIBE starts clean rather
            # than joining a dead one.
            _drop_track(self.key, self)
            self.close()
            return
        k = (group_id, subgroup_id or 0)
        if self.merge.end(feed, k[0], k[1], clean, self._carried):
            self.queue.put_nowait(
                (group_id, subgroup_id or 0, None, None, None, None,
                 "END" if clean else "RESET", reset_code))
            if clean:
                self._ended.add(k)
                self._end_due(k, 1)
                if k in self._eog_open:
                    self._group_ended(k)
            elif k in self._eog_open:
                self._eog_open.discard(k)
        self._ensure_drain()
        if feed is self.feed:
            self._upstream_ended += 1
            self._check_pending_done()
        elif feed is not None:
            feed.ended += 1

    def _canonical_reset(self, wire, feed=None) -> StreamResetCode:
        """An upstream reset code by meaning, so each subscriber gets it
        encoded for its own draft; unknown codes become INTERNAL_ERROR."""
        up = _upstream_session(self) if feed is None else feed.session
        prof = getattr(up, "_profile", None)
        code = wire if prof is None else canonical_stream_reset(wire, prof)
        try:
            return StreamResetCode(code)
        except ValueError:
            return StreamResetCode.INTERNAL_ERROR

    def note_largest(self, location) -> None:
        """§10.2.11: Largest is the largest Location reported or seen."""
        if location is not None and (self.largest is None
                                     or tuple(location) > self.largest):
            self.largest = tuple(location)

    def _copy_of_head(self, feed, gid, msg) -> None:
        """§2.1: a copy of Object 0 differing in size from the one taken is
        counted and logged once per feed. The first copy stays."""
        size = len(msg.payload)
        if self.merge.head(feed, gid, size, time.monotonic(), False):
            logger.warning(f"RELAY: a publisher's copy of object {gid}.0 differs "
                           f"from the one taken ({size} vs "
                           f"{self.merge.heads[gid][0]} bytes), keeping the "
                           f"first {track_text(self.key)}")

    def on_object(self, msg, size, ts, group_id, subgroup_id, feed=None):
        """Upstream delivery callback (sync) — hand off to the drain."""
        if self._closed:
            return
        gid = getattr(msg, "group_id", None)
        gid = gid if gid is not None else group_id
        dgram = isinstance(msg, ObjectDatagram)
        if self._end_at is not None and (gid, msg.object_id) > self._end_at:
            return
        if (gid < self.merge.floor and feed is not None and self.merge.multi
                and feed in self.merge.feeds):
            self._restarting(feed, gid, msg.object_id)
        if not (self.merge.take_datagram(feed, gid, msg.object_id) if dgram
                else self.merge.take(feed, gid, subgroup_id or 0,
                                     msg.object_id)):
            if msg.object_id == 0 and self.merge.multi:
                self._copy_of_head(feed, gid, msg)
            return
        if getattr(msg, "status", None) == ObjectStatus.END_OF_TRACK:
            self._end_at = (gid, msg.object_id)
        self._objects_in += 1
        payload = bytes(msg.payload)
        self._bytes_in += len(payload)
        if gid != self._last_gid:
            self._groups_in += 1
            self._last_gid = gid
            self._group_seen(gid)
        if msg.object_id == 0:
            self._heads.add((gid, 0))
            if self.merge.multi:
                self.merge.head(feed, gid, len(payload), time.monotonic(),
                                True)
        if self._gaps and self._gaps[-1][1] is None:
            if not self.paused:
                self._gaps[-1][1] = (gid, msg.object_id)
            elif self._gaps[-1][0] == (gid, msg.object_id):
                # Sent before the pause reached the publisher.
                self._gaps[-1][0] = (gid, msg.object_id + 1)
        if self._resync:
            # Objects before this one went unsent while paused.
            self._resync = False
            self.complete_from = (gid, msg.object_id)
        if self.key[1] == CATALOG_TRACK and msg.object_id == 0:
            _note_catalog(self.key[0], payload)
        # On arrival, so a SUBSCRIBE sees it; objects for the subscriber
        # still attaching are its own and count once drained.
        if not self.attaching:
            self.note_largest((gid, msg.object_id))
        # Forward the publisher's priority, never a substitute of our
        # own: a subscriber's scheduling depends on it.
        prio = getattr(msg, "publisher_priority", None)
        if prio is None:
            prio = 128
        # Delivery mode is part of what a subscriber checks: an object
        # the publisher sent as a datagram goes out as one, with its
        # end-of-group bit, not re-framed onto a subgroup stream.
        shape = getattr(msg, "stream_flags", None)
        if dgram:
            shape = ("DGRAM", bool(getattr(msg, "end_of_group", False)))
            self._datagrams = True
        elif isinstance(shape, tuple) and shape:
            # FIRST_OBJECT holds for the object that opened the upstream
            # stream only; a downstream stream opened later must not claim it.
            key = (gid, subgroup_id or 0)
            if key in self._opened:
                shape = (False,) + tuple(shape[1:])
            else:
                self._opened.add(key)
                self._stream_seen(key, prio, shape[1])
        status = getattr(msg, "status", None)
        self.queue.put_nowait(
            (gid, subgroup_id or 0, msg.object_id,
             payload, msg.extensions or None, prio, status, shape))
        if status in _STREAM_ENDS:
            self._end_due((gid, subgroup_id or 0), 1)
            if status == ObjectStatus.END_OF_GROUP and not dgram:
                self._group_ended((gid, subgroup_id or 0))
        self._ensure_drain()

    def _group_seen(self, gid) -> None:
        """An object of group `gid` after one of another: count the group
        unless it is among the RECENT_GROUPS up to the newest."""
        top = self._top_gid
        if gid > top:
            self._groups_seen += 1
            ahead = gid - top
            self._recent = (((self._recent << ahead) | 1) & _RECENT_MASK
                            if ahead < RECENT_GROUPS else 1)
            self._top_gid = gid
        elif top - gid < RECENT_GROUPS and not (self._recent >> (top - gid)) & 1:
            self._groups_seen += 1
            self._recent |= 1 << (top - gid)

    def _stream_seen(self, key, prio, eog) -> None:
        """The first object of upstream subgroup stream `key`, with its
        publisher priority; `eog`: its header says it holds the group's
        end."""
        self._streamed = True
        if key[0] == self._stream_gid:
            self._subgroups = True
        self._stream_gid = key[0]
        if prio != self._prio_in:
            self._prio_in = prio if self._prio_in is None else -1
        if eog:
            if self._eog_open is _NO_EOG:
                self._eog_open = set()
            self._eog_open.add(key)

    def _group_ended(self, key) -> None:
        """The end of group key[0] arrived on stream `key`: the group is
        complete if its Object 0 did too."""
        if key in self._eog_open:
            self._eog_open.discard(key)
        if (key[0], 0) in self._heads:
            self._groups_done += 1

    def _restarting(self, feed, gid, oid) -> None:
        """`feed` sent (gid, oid) below the merge floor: its publisher
        restarted the track once it is the only feed left, or once every
        other has sent nothing for a group's time while it sent."""
        m = self.merge
        if len(m.feeds) > 1:
            gone = m.silent_others(feed, oid == 0, time.monotonic())
            if gone is None:
                return
            self._pass_over(feed, gone, gid)
        if feed is self.feed and m.restarted(feed, gid):
            self._restart(gid, oid)

    def _pass_over(self, feed, gone, gid) -> None:
        """The feeds `gone` sent nothing for a group's time while `feed`
        restarted the track at group `gid`: they are dropped, and `feed`
        serves."""
        logger.info(f"RELAY: {len(gone)} other publisher(s) silent past a "
                    f"group's time while one restarted at group {gid}, "
                    f"passed over {track_text(self.key)}")
        serving = self.feed
        for f in gone:
            if f is serving:
                continue
            if not self.drop_feed(f):
                self._uncarry(f)
        if serving is not feed and feed in self.standby:
            self.fail_over(self.key)

    def _restart(self, gid, oid) -> None:
        """The only publisher left restarted the track at (gid, oid), below
        the merge floor: PUBLISH_DONE ends it for its subscribers, and it
        starts afresh from that publisher, its active status kept."""
        logger.info(f"RELAY: publisher restarted at group {gid}, below group "
                    f"{self.merge.floor}, PUBLISH_DONE -> "
                    f"{len(self.downstream)} subscriber(s), track restarts "
                    f"{track_text(self.key)}")
        # Nothing queued is of use to a subscriber being ended.
        while not self.queue.empty():
            self.queue.get_nowait()
        self._ends_due.clear()
        self.finish(reason="publisher restarted")
        self._finished = False
        self._release_downstream()
        self._drop_cache()
        live = {id(lane.d.session) for lane in self._lanes}
        self._sent_streams = {k: n for k, n in self._sent_streams.items()
                              if k in live}
        self._ended = _GroupKeys()
        self._copies_done += self.merge.copies
        self.merge = ObjectMerge(self._ended)
        self._heads = _GroupKeys()
        self._opened = set()
        if self._eog_open:
            self._eog_open = set()
        self._top_gid, self._recent = -1, 0
        self._backfilled = {}
        self._filled = []
        self._cut = []
        self._fanout_seen = set()
        self._fanout_short = False
        self._lost = {}
        self._gaps = []
        self.fence = self.largest = self._end_at = self._uncached = None
        self._last_gid = self.new_group_request = None
        self._resync = False
        self._pruned_to = self._state_to = self._state_floor = 0
        self.complete_from = (gid, oid)

    def _ensure_drain(self) -> None:
        """Drain from the first object, subscribers or not; objects for a
        subscriber still attaching wait for it."""
        if self._finished or self._closed or self.attaching:
            return
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._forward_loop())
            self.task.add_done_callback(self._drain_ended)

    async def settle(self) -> None:
        """Let the drain cache what has arrived: Largest counts it
        already."""
        while (self.task is not None and not self.task.done()
               and not self.queue.empty()):
            await asyncio.sleep(0)

    def _drain_ended(self, task) -> None:
        """Only the terminal and close() may end the drain; anything else
        leaves the queue growing unread, so it is logged."""
        if self.task is not task:
            return
        err = "cancelled" if task.cancelled() else repr(task.exception())
        logger.error(f"RELAY: forwarding {track_text(self.key)} stopped: {err}")

    def add_downstream(self, session, track_alias, request_id=None,
                       forward=True, window=_UNFILTERED,
                       replay=False, priority=None) -> _Downstream:
        """Join the fan-out. With `replay`, cached objects inside the
        window go to the subscriber first, then live ones."""
        self.attaching = False
        d = _Downstream(session, track_alias, request_id, forward, window,
                        priority)
        d.key = self.key
        d.streams_before = self._sent_streams.get(id(session), 0)
        self._hold_priority(d)
        d.fence = self.fence
        if forward:
            # A joining FETCH from this subscriber backfills to here.
            d.joined_at = self.largest
        self._ds_append(d)
        self._peak_subs = max(self._peak_subs, len(self.downstream))
        if replay:
            d.replaying = True
            self.queue.put_nowait((None, None, None, None, None, None,
                                   "REPLAY", d))
        self._ensure_drain()
        return d

    def find(self, session, request_id):
        return next((d for d in self._ds_of.get(id(session), ())
                     if d.request_id == request_id), None)

    def set_priority(self, d, priority) -> None:
        """A REQUEST_UPDATE's SUBSCRIBER_PRIORITY for `d`."""
        if priority is not None and priority != d.priority:
            d.priority = priority
            self._hold_priority(d)

    # Every change to `downstream` goes through these four, which bump
    # _ds_ver.
    def _ds_append(self, d) -> None:
        self.downstream.append(d)
        self._ds_of.setdefault(id(d.session), []).append(d)
        _ds_held[id(d.session)] += 1
        self._fanout_ds_changed(added=d)

    def _ds_unlist(self, d) -> None:
        """Take `d` out of `downstream`, found by bisecting on its seq."""
        ds = self.downstream
        i = bisect_left(ds, d.seq, key=_SEQ)
        if i < len(ds) and ds[i] is d:
            del ds[i]
        else:
            ds.remove(d)

    def _ds_remove(self, d) -> None:
        self._ds_unlist(d)
        mine = self._ds_of[id(d.session)]
        mine.remove(d)
        if not mine:
            del self._ds_of[id(d.session)]
        _release(_ds_held, d.session)
        self._fanout_ds_changed(removed=(d,))

    def _ds_clear(self) -> None:
        for d in self.downstream:
            _release(_ds_held, d.session)
        self.downstream.clear()
        self._ds_of.clear()
        self._ds_ver += 1

    def _ds_drop_session(self, session) -> bool:
        """Remove the session's entries; False when it had none."""
        mine = self._ds_of.pop(id(session), None)
        if mine is None:
            return False
        for d in mine:
            self._ds_unlist(d)
        _release(_ds_held, session, len(mine))
        self._fanout_ds_changed(removed=mine)
        return True

    def _hold_priority(self, d, release=False) -> None:
        """Tell d's session the subscriber priority it is sent under, or
        that it is gone (`release`)."""
        hold = getattr(d.session, 'hold_subscriber_priority', None)
        if hold is None:
            return
        hold(d, None if release else d.priority, partial(self._reband, d))
        if release:
            d.filling.part()
            self._bands.pop(id(d.session), None)
        else:
            self._reband(d)

    def _reband(self, d) -> None:
        """d's bands from its subscriber priority; open streams move to
        them (§5.1.1), its fills' too."""
        session = d.session
        sched = (getattr(session, 'stream_scheduling', None)
                 or STREAM_SCHEDULING)
        table = session.band_table(d.priority, sched)
        if d.filling:
            d.filling.reband(d.priority)
        sk = id(session)
        if self._bands.get(sk) == table:
            return
        self._bands[sk] = table
        for k, (stream_id, header) in self._streams.items():
            if k[0] == sk:
                p = header.publisher_priority
                session.set_stream_priority(
                    stream_id, table[p if p is not None and 0 <= p <= 255
                                     else 128])

    def cancelled(self, session, request_id) -> None:
        """The subscriber ended subscription `request_id`."""
        d = self.find(session, request_id)
        if d is not None:
            _view_ended(d, self)
        self.drop_session(session)

    def drop_session(self, session):
        """Forget the session's subscriptions, lanes and streams on this
        track."""
        sk = id(session)
        self._fanout_leave_session(sk, "gone")
        lanes = _session_lanes.get(sk)
        if lanes:
            for lane in [lane for lane in lanes if lane.track is self]:
                lane.stop()
        for d in self._ds_of.get(sk, ()):
            # d22 §3.4.1: a cancelled subscription resets its fills.
            for task in list(d.fills):
                task.cancel()
            self._hold_priority(d, release=True)
        self._ds_drop_session(session)
        # A cancelled subscription's open streams must be reset.
        if _session_live(session):
            self._reset_streams(session, float("inf"))
        for group_key in self._tx_streams.pop(sk, ()):
            self._streams.pop((sk, *group_key), None)
        mine = self._stopped_of.pop(sk, None)
        if mine:
            self._stopped.difference_update(mine)
        self._sent_streams.pop(sk, None)
        t = self._subgroup_timers.pop(sk, None)
        if t is not None:
            t.cancel()
        self._tx_written.pop(sk, None)
        self._tx_born.pop(sk, None)
        self._fanout_hist.pop(sk, None)

    def _stop(self, skey) -> None:
        """The subscriber stopped stream `skey`: its later objects are
        skipped."""
        self._stopped.add(skey)
        self._stopped_of.setdefault(skey[0], set()).add(skey)

    def _unstop(self, sk, keys) -> None:
        """Session `sk`'s streams of (group, subgroup) `keys` are written
        again."""
        mine = self._stopped_of.get(sk)
        if mine is not None:
            gone = [(sk, *k) for k in keys]
            self._stopped.difference_update(gone)
            mine.difference_update(gone)
            if not mine:
                del self._stopped_of[sk]

    def _sweep_stopped(self, low) -> None:
        """Forget the stopped streams of groups below `low`."""
        self._stopped = {k for k in self._stopped if k[1] >= low}
        for sk, mine in list(self._stopped_of.items()):
            kept = {k for k in mine if k[1] >= low}
            if kept:
                self._stopped_of[sk] = kept
            else:
                del self._stopped_of[sk]

    def _end_due(self, k, n) -> None:
        n += self._ends_due.get(k, 0)
        if n > 0:
            self._ends_due[k] = n
        else:
            self._ends_due.pop(k, None)

    async def _forward_loop(self):
        while True:
            gid, sgid, oid, payload, exts, prio, status, shape = \
                await self.queue.get()
            if status in _STREAM_ENDS:
                self._end_due((gid, sgid), -1)
            if status == "DONE":
                # Terminal, in queue order: each subscriber's PUBLISH_DONE
                # follows what its lane already holds.
                code, reason, key = shape
                # Replays still queued behind the terminal go first.
                for d in list(self.downstream):
                    if d.replaying:
                        self._replay(d)
                self.finish(status_code=code, reason=reason)
                self.release_upstream()
                self._release_standby()
                self._release_publish()
                self._release_downstream()
                self._drop_cache()
                self._unlink_upstream()
                self.task = None
                _drop_track(key, self)
                return
            if self._finished:
                continue
            if status == "REPLAY":
                self._replay(shape)
                continue
            if oid is not None:
                fetched = self._backfilled.pop((gid, oid), None)
                if fetched:
                    continue
                cost = retained_object_bytes(payload, exts)
                born = time.monotonic()
                if fetched is None:
                    self._remember(gid, sgid, oid, payload, exts, prio,
                                   status, shape, cost, born)
            else:
                cost = 0
                born = None
            item = _item(gid, True, sgid, oid, payload, exts, prio, status,
                         shape, {}, cost, born)
            targets = self.downstream
            first = None
            # A track with fewer viewers than FANOUT_MIN and no fanout
            # state takes the lanes path alone.
            fanned = _fanout and (len(targets) >= FANOUT_MIN or self._fanouts
                                  or self._fanout_dg is not None)
            if fanned:
                forms = not _fanout_paused and len(targets) >= FANOUT_MIN
                key, loc = (gid, sgid), (gid, oid)
                if (shape.__class__ is tuple and shape
                        and shape[0] == "DGRAM"):
                    targets = self._fanout_datagram(
                        loc, payload, exts, prio, status, shape, forms)
                elif oid is None or status in _STREAM_ENDS:
                    self._fanout_subgroup_end(key)
                elif key in self._fanout_seen:
                    targets = self._fanout_next_object(
                        loc, key, payload, exts, born, item[11], forms)
                else:
                    first = self._fanout_first_object(
                        key, forms, key in self._ends_due)
            order = list(targets)
            if fanned and len(order) > 1:
                # On a fanout track the last write of each object moves
                # between viewers.
                k = self._turn % len(order)
                self._turn += 1
                if k:
                    order = order[k:] + order[:k]
            for d in order:
                if d.replaying:
                    continue
                if not _session_live(d.session):
                    self.drop_session(d.session)
                    continue
                out = item
                if oid is not None:
                    if d.past_end(gid):
                        self.end_downstream(d)
                        continue
                    if not d.passes(gid, oid):
                        continue
                    if not d.admits(sgid, oid, prio, exts):
                        if status not in (ObjectStatus.END_OF_GROUP,
                                          ObjectStatus.END_OF_TRACK):
                            continue
                        # A filtered-out end marker still ends its stream.
                        out = _item(gid, True, sgid, None, None, None, prio,
                                    "END", None)
                lane = self._lane(d)
                # A stream it is part way through is no place to join.
                if (first is not None and self._fanout_ready(d, loc, key)
                        and (id(d.session), *key) not in self._streams):
                    first.append(d)
                lane.offer(out)
                if (oid is not None and d.window[1] == gid and status in (
                        ObjectStatus.END_OF_GROUP, ObjectStatus.END_OF_TRACK)):
                    self.end_downstream(d)
            if first is not None:
                self._fanout_form(key, first)
            if born is not None and born >= self._mark_at:
                self.mark_lanes(born)

    def mark_lanes(self, born) -> None:
        """Mark each session's bytes written and the newest arrival among
        them, _mark_s of arrivals apart."""
        self._mark_at = born + self._mark_s
        if not self._lanes:
            return
        # LANE_MARKS span the longest deadline.
        self._mark(LANE_MARKS + 2, _fanout)

    def _fanout_ready(self, d, loc, key) -> bool:
        """`d` takes every object of fanout `key` from `loc` on, unchanged,
        and its lane is in step."""
        gid, end = loc[0], d.window[1]
        return (d.filters is None and d.forward and not d.replaying
                and d.window[0] <= loc
                # Datagrams go on past the group.
                and (end is None or (key is not DATAGRAMS and gid < end))
                and super()._fanout_ready(d, loc, key))

    def _fanout_dest(self, dests, session, stream_id=None):
        # A FabricHop's writes count the fabric session's bytes.
        if isinstance(session, FabricHop):
            return None
        return super()._fanout_dest(dests, session, stream_id)

    def _fanout_sent(self, d, objects, payload) -> None:
        d.objects_sent += objects
        d.bytes_sent += payload

    def sent(self, d) -> tuple:
        """(objects, payload bytes) `d` has been sent, by its lane and as a
        fanout member until now; status objects aside."""
        objects, payload = d.objects_sent, d.bytes_sent
        for m in self._fanout_hist.get(id(d.session), ()):
            if m.leave_n is None and m.d is d:
                v = m.variant
                objects += v.objects - m.objects0
                payload += v.payload - m.payload0
        return objects, payload

    def _fanout_who(self, d) -> str:
        return f"sub {_sessions.get(id(d.session), {}).get('id', '?')}"

    def _remember(self, gid, sgid, oid, payload, exts, prio, status,
                  shape=None, cost=None, born=None) -> None:
        """Keep one object, with its stream shape or datagram mode and
        arrival time, for a later FETCH or replay, dropping oldest past
        the bound."""
        if self._uncached is not None:
            if gid == self._uncached:
                self.note_largest((gid, oid))
                self._note_lost(gid, oid)
                return
            if gid > self._uncached:
                self._uncached = None
        if born is None:
            born = time.monotonic()
        self._cache.append(gid, sgid, oid, payload, exts, prio, status,
                           shape, born, cost)
        if born < self._born_floor:
            self._born_floor = born
        self._sync_cache()
        self.note_largest((gid, oid))
        _budget.touch(self)
        self._evict()

    def _evict(self) -> None:
        """Drop the oldest objects past CACHE_BYTES, then hold the relay
        to its budget."""
        cache = self._cache
        while cache and cache.bytes > CACHE_BYTES:
            gid, oid, _ = cache.popleft()
            self._note_lost(gid, oid)
        self._sync_cache()
        self._prune()
        _budget.enforce()

    def _sync_cache(self) -> None:
        """Charge the track and the budget what the cache holds."""
        delta = self._cache.bytes - self._cache_bytes
        self._cache_bytes += delta
        _budget.bytes += delta

    def _evictable(self) -> bool:
        """Holds a group the budget may drop: anything but the newest
        group of a track with a live subscriber, or of a catalog whose
        publisher is live."""
        n = self._cache.group_count()
        if n != 1:
            return n > 1
        if (self.key[1] in CATALOG_TRACKS
                and _session_live(_upstream_session(self))):
            return False
        return not any(_session_live(d.session) for d in self.downstream)

    def _above_floor(self) -> bool:
        """Without its oldest group the cache still spans the floor:
        CACHE_FLOOR_S, or --max-queue-age plus one group when longer."""
        cache = self._cache
        n = cache.group_count()
        if n < 2:
            return False
        newest, oldest = cache.born(-1), cache.born(0)
        floor = max(CACHE_FLOOR_S,
                    _max_queue_age_s + (newest - oldest) / (n - 1))
        return newest - cache.born(1) >= floor

    def cache_span_s(self) -> float:
        """Seconds between the oldest and the newest cached arrival."""
        if not self._cache:
            return 0.0
        return round(max(self._cache.born(-1) - self._cache.born(0), 0.0), 1)

    def _drop_oldest_group(self) -> None:
        """Drop every cached object of the oldest group, so the cache
        stays a contiguous run of the newest groups."""
        self._drop_group(self._cache.groups()[0])

    def _truncate_live(self) -> None:
        """At the relay's hard ceiling: drop the newest cached group and
        cache none of the rest of it. Live delivery is unaffected."""
        gid = self._cache.groups()[-1]
        logger.warning(
            f"RELAY: cache {_budget.bytes} bytes over its "
            f"{CACHE_BUDGET_BYTES + CACHE_BYTES}-byte ceiling: dropping "
            f"live group {gid} of {track_text(self.key)} ({self._cache_bytes} bytes)")
        self._uncached = gid
        self._drop_group(gid)

    def _note_lost(self, gid, oid) -> None:
        if oid > self._lost.get(gid, -1):
            self._lost[gid] = oid

    def _drop_group(self, gid) -> None:
        objs = self._cache.pop_group(gid)
        self._note_lost(gid, max(c[1] for c in objs))
        self._sync_cache()
        self._prune()

    def _prune(self) -> None:
        """Forget per-group state below the oldest cached group (with
        none cached, STATE_GROUPS behind the newest), and what only live
        arrivals consult below STATE_GROUPS behind the newest; an empty
        cache leaves the budget's LRU."""
        head = self._cache.head() if self._cache else None
        floor = (head[0] if head is not None
                 else self.largest[0] if self.largest else 0)
        if self._lost:
            self._lost = {g: o for g, o in self._lost.items() if g >= floor}
        if self._filled:
            self._filled = [f for f in self._filled if f[1][0] >= floor]
        if self._cut:
            self._cut = [c for c in self._cut if c[1][0] >= floor]
        if self._gaps:
            oldest = head
            self._gaps = [g for g in self._gaps if g[1] is None
                          or (oldest is not None and g[1] > oldest)]
        if head is None:
            _budget.forget(self)
            if self.largest is None:
                return
            first = max(self.largest[0] - STATE_GROUPS + 1, 0)
        else:
            first = head[0]
        newest = max(first, self.largest[0]) if self.largest else first
        if newest >= self._state_to:
            # Swept every STATE_GROUPS groups, so each holds at most
            # twice that.
            self._state_to = newest + STATE_GROUPS
            low = self._state_floor = max(first, newest - STATE_GROUPS + 1)
            self.merge.prune(low)
            self._opened = {k for k in self._opened if k[0] >= low}
            if self._eog_open:
                self._eog_open = {k for k in self._eog_open if k[0] >= low}
            self._backfilled = {k: v for k, v in self._backfilled.items()
                                if k[0] >= low}
            self._sweep_stopped(low)
            self._fanout_sweep(low)
        # Copies below the swept state cannot be told apart: dropped.
        self.merge.floor = max(first, self._state_floor)
        self.merge.base = first
        if first < self._pruned_to:
            return
        # Replays of cached groups need these. Swept once the floor has
        # moved past as many groups as are cached, so the cost per
        # object stays flat.
        self._pruned_to = first + (self._cache.group_count() or STATE_GROUPS)
        self._ended.drop_below(first)
        self._heads.drop_below(first)

    def _replay(self, d) -> None:
        """Queue on `d`'s lane the cached objects inside its window, in
        Location order, then FIN for the subgroups the publisher has
        already ended; live objects follow."""
        global _replayed
        d.replaying = False
        if d not in self.downstream:
            return
        self._expire_cache()
        d.lost = {g for g, o in self._lost.items() if (g, o) >= d.start}
        objs = sorted((c for c in self._cache.between(d.start[0],
                                                      d.window[1])
                       if d.passes(c[0], c[2])
                       and (d.filters is None
                            or d.admits(c[1], c[2], c[5], c[4]))),
                      key=lambda c: (c[0], c[1], c[2]))
        if objs:
            _budget.touch(self)
            _replayed += sum(1 for c in objs if not c[6])
        lane = self._lane(d)
        # Replays expire by OBJECT_DELIVERY_TIMEOUT or MAX_CACHE_DURATION,
        # never --max-queue-age: stamps shift by that limit minus the
        # deadline.
        limit = _tightest(self._timeout_s(d), self._max_age_s())
        shift = None if limit is None else limit - lane.deadline
        for gid, sgid, oid, payload, exts, prio, status, shape, born, cost \
                in objs:
            lane.offer(_item(gid, False, sgid, oid, payload, exts, prio,
                             status, shape, cost=cost,
                             born=None if shift is None else born + shift))
        for gid, sgid in sorted({(c[0], c[1]) for c in objs}):
            if (gid, sgid) in self._ended:
                lane.offer(_item(gid, False, sgid, None, None, None, None,
                                 "END", None))
        logger.info(f"RELAY: replaying {len(objs)} cached object(s) of "
                    f"{track_text(self.key)} to request {d.request_id}")

    def cache_covers(self, start) -> bool:
        """True when the cache still holds the start of the range. The
        oldest object is the boundary: anything before it was evicted
        and has to come from the publisher, or the subscriber gets a
        short answer with no way to tell. Subgroups of a group arrive in
        any order, so its lowest Object ID is the boundary, not its first
        arrival."""
        self._expire_cache()
        if not self._cache:
            return False
        gid = self._cache.head()[0]
        return start >= (gid, min(o for o, _ in self._cache.group_oids(gid)))

    def holds_through(self, end) -> bool:
        """The cache reaches `end`: it holds an object at or past it, the
        End of Group of `end`'s group, or End of Track."""
        if not self._cache:
            return False
        newest = self._cache.groups()[-1]
        if newest > end[0] or any(st == ObjectStatus.END_OF_TRACK for _, st
                                  in self._cache.group_oids(newest)):
            return True
        return any(oid >= end[1] or st == ObjectStatus.END_OF_GROUP
                   for oid, st in self._cache.group_oids(end[0]))

    def open_gap(self) -> None:
        """Note a pause: what is published from just past Largest, or
        from (0, 0) with none known, until objects flow again may never
        reach the cache."""
        if self._gaps and self._gaps[-1][1] is None:
            return
        start = ((0, 0) if self.largest is None
                 else (self.largest[0], self.largest[1] + 1))
        self._gaps.append([start, None])

    def crosses_gap(self, start, end) -> bool:
        """True when [start, end] (None: to the live edge) overlaps a
        pause's gap, which the cache does not cover."""
        return any((end is None or g[0] <= end)
                   and (g[1] is None or start < g[1]) for g in self._gaps)

    def group_end(self, group_id, start):
        """The last cached Location of a group, which is its END_OF_GROUP
        when held; (group, 0) when none is held, and never before
        `start`."""
        oids = [oid for oid, _ in self._cache.group_oids(group_id)]
        return max(start, (group_id, max(oids) if oids else 0))

    def arrivals(self, start, end) -> dict:
        """(group, object) -> arrival of the cached objects of the groups
        from `start` through `end`."""
        return self._cache.arrivals(start[0], None if end is None else end[0])

    def cached_range(self, start, end):
        """Cached objects within [start, end], each (group, object)
        inclusive; `end` None means to the live edge. In Location order,
        across subgroups (§3.2.1)."""
        self._expire_cache()
        out = []
        for o in self._cache.fetch_rows(start[0],
                                        None if end is None else end[0]):
            loc = (o[0], o[2])
            if loc < start or (end is not None and loc > end):
                continue
            out.append(o)
        out.sort(key=_LOCATION)
        if out:
            _budget.touch(self)
        return out

    def cache_holes(self, start, end, objs) -> list:
        """[lo, hi] spans within [start, end] the cache lacks around
        `objs`, its cached_range(start, end): Object IDs skipped within a
        group, a group's missing head with the tail of the group before
        it, and skipped groups. A group's tail before a held head counts
        as complete unless an upstream FETCH ended short of it. Spans
        already asked upstream are left out."""
        seq = [((o[0], o[2]), o[6]) for o in objs]
        before, after = self._cached_before(start), self._cached_after(end)
        if before is not None:
            seq.insert(0, before)
        if after is not None:
            seq.append((after, None))
        holes = []
        for (a, status), (b, _) in zip(seq, seq[1:]):
            if a[0] == b[0]:
                if b[1] <= a[1] + 1:
                    continue
                lo, hi = (a[0], a[1] + 1), (b[0], b[1] - 1)
            elif b[1]:
                lo = ((a[0] + 1, 0) if status in _GROUP_ENDS
                      else (a[0], a[1] + 1))
                hi = (b[0], b[1] - 1)
            elif b[0] > a[0] + 1:
                lo, hi = (a[0] + 1, 0), (b[0] - 1, U64_MAX)
            else:
                continue
            lo = max(lo, start)
            hi = hi if end is None else min(hi, end)
            if lo <= hi and not any(f[0] <= lo and hi <= f[1]
                                    for f in self._filled):
                holes.append((lo, hi))
        cut = self.cut_within(start, end)
        return _joined_spans(holes + cut) if cut else holes

    def _cached_before(self, loc):
        """(Location, status) of the last cached object before `loc`."""
        groups = list(self._cache.groups())
        i = bisect_right(groups, loc[0])
        for gid in reversed(groups[:i]):
            held = [(o, st) for o, st in self._cache.group_oids(gid)
                    if (gid, o) < loc]
            if held:
                o, st = max(held)
                return (gid, o), (None if st < 0 else st)
        return None

    def _cached_after(self, loc):
        """Location of the first cached object after `loc`."""
        if loc is None:
            return None
        groups = list(self._cache.groups())
        for gid in groups[bisect_left(groups, loc[0]):]:
            held = [o for o, _ in self._cache.group_oids(gid)
                    if (gid, o) > loc]
            if held:
                return gid, min(held)
        return None

    def note_filled(self, lo, hi) -> None:
        self._filled.append((lo, hi))
        del self._filled[:-GAP_FILLED_MAX]
        if self._cut:
            self._cut = [s for c in self._cut
                         for s in _spans_less(c, [(lo, hi)])]

    def note_cut(self, lo, hi, spans) -> None:
        """An upstream FETCH of [lo, hi] ended without `spans`."""
        for span in _spans_less((lo, hi), spans):
            self.note_filled(*span)
        self._cut = _joined_spans(self._cut + spans)[-GAP_FILLED_MAX:]

    def cut_within(self, start, end) -> list:
        """The spans of [start, end] (None: to the live edge) missing since
        an upstream FETCH ended without them, less what is cached by now."""
        cut = _clipped(self._cut, start, end) if self._cut else []
        if not cut:
            return cut
        groups = list(self._cache.groups())
        held = [((g, o), (g, o)) for g in groups[
            bisect_left(groups, cut[0][0][0]):
            bisect_right(groups, cut[-1][1][0])]
            for o, _ in self._cache.group_oids(g)]
        return [s for c in cut for s in _spans_less(c, held)]

    def cache_fetched(self, objs) -> None:
        """Cache fetch tuples the cache does not hold; a live copy that
        follows is forwarded, not cached again."""
        if not objs or self._closed or self.finished:
            return
        held = {(c[0], c[2]) for c in self._cache.between(
            objs[0][0], objs[-1][0])}
        now = time.monotonic()
        new = [(o[0], o[1], o[2], bytes(o[3] or b""), o[4] or None, o[5],
                o[6], None, now) for o in objs if (o[0], o[2]) not in held]
        if not new:
            return
        self._cache.merge(new)
        if now < self._born_floor:
            self._born_floor = now
        self._sync_cache()
        _budget.touch(self)
        for c in new:
            self._backfilled.setdefault((c[0], c[2]), False)
        self._evict()

    def _short(self, gid, start) -> bool:
        """A subscription starting at `start` is owed objects of group
        `gid` from before what upstream delivered to this relay."""
        cf = self.complete_from
        return (start is not None and cf is not None
                and max(start, (gid, 0)) < cf and (gid, 0) not in self._heads)

    def _forward_one(self, session, alias, gid, sgid, oid,
                     payload, exts, prio, status=None, shape=None,
                     encoded=None, start=None, lost=(), lane=None,
                     end=None, nowait=False):
        """Write one object downstream, opening the (group, subgroup)
        stream on first sight. Group/subgroup identity is preserved from
        upstream so the downstream sees the publisher's structure. A
        stream short of objects from `start` is reset, never FINed
        (§11.3.2). `end`, the (object id, status) of the stream end
        queued behind the object, ends the stream in the object's write.
        `lane` is told what each write awaits. None once written, else the
        awaitable that finishes the write; with `nowait`, _NOT_SENT instead
        and the stream's header state as it was."""
        if isinstance(shape, tuple) and shape and shape[0] == "DGRAM":
            prof = session._profile
            dgram = ObjectDatagram(
                track_alias=alias, group_id=gid, object_id=oid,
                publisher_priority=prio, extensions=exts,
                payload=payload or b"",
                end_of_group=bool(shape[1]),
                status=status or ObjectStatus.NORMAL)
            _send_datagram(session, dgram.serialize(prof=prof), alias, gid, oid)
            return
        skey = (id(session), gid, sgid)
        if _fanout and self._fanout_members:
            m = self._fanout_members.get(skey)
            if m is not None:
                self._fanout_leave(m, "written by its lane")
        if skey in self._stopped:
            return
        entry = self._streams.get(skey)
        if entry is None and status in ("END", "RESET"):
            return
        if status == "RESET":
            if not isinstance(shape, StreamResetCode):
                shape = StreamResetCode.INTERNAL_ERROR
            self._reset(session, (gid, sgid), shape)
            self._streams.pop(skey, None)
            return
        if entry is None:
            if nowait:
                return self._open_stream_nowait(
                    session, alias, gid, sgid, oid, payload, exts, prio,
                    status, shape, encoded, start, lost, end)
            return self._open_stream(
                session, skey, alias, gid, sgid, oid, payload, exts, prio,
                status, shape, encoded, start, lost, lane, end)
        stream_id, header = entry
        if status in ("END", ObjectStatus.END_OF_GROUP,
                      ObjectStatus.END_OF_TRACK) and (
                          gid in lost or self._short(gid, start)):
            self._reset(session, (gid, sgid), StreamResetCode.INTERNAL_ERROR)
            self._streams.pop(skey, None)
            return
        if status == "END":
            # Upstream closed the subgroup stream without a marker, so
            # the group end IS the FIN. Writing a marker here would be
            # inventing one the publisher never sent.
            session.stream_write(stream_id, b"", end_stream=True)
            self._fin(session, (gid, sgid))
            self._streams.pop(skey, None)
            return
        if status in (ObjectStatus.END_OF_GROUP, ObjectStatus.END_OF_TRACK):
            # Upstream sent an explicit marker: forward it, then FIN.
            buf = header.next_object(
                payload=b"", status=status,
                object_id=header.next_object_id if oid is None else oid)
            session.stream_write(stream_id, buf.data, end_stream=True)
            self._fin(session, (gid, sgid))
            self._count_tx(session, len(buf.data))
            self._streams.pop(skey, None)
            return
        if nowait:
            last = header.next_object_id - 1
        data = object_data(header, payload, exts, oid, encoded)
        tail = (None if end is None
                else self._end_data(header, gid, end, start, lost))
        if lane is not None:
            lane.parked, lane.sid = "object", stream_id
        wire = data if tail is None else data + tail
        ended = tail is not None
        try:
            if session.stream_write_nowait(stream_id, wire, ended,
                                           wait_at=_TX_YIELD_AT):
                tx = self._tx_written
                tx[skey[0]] = tx.get(skey[0], 0) + len(wire)
                self._wrote(session, skey, entry, end, ended)
                return None
        except MOQTStreamStopped:
            self._streams.pop(skey, None)
            self._stop(skey)
            return None
        if nowait:
            header.advance(last)
            return _NOT_SENT
        return self._write_drain(session, skey, entry, wire, end, ended)

    async def _write_drain(self, session, skey, entry, wire, end, ended):
        # Counted before the wait: the transport takes it in pieces.
        self._count_tx(session, len(wire))
        try:
            await session.stream_write_drain(entry[0], wire, end_stream=ended)
        except MOQTStreamStopped:
            # The session has reset the stream; the subscription goes on.
            self._streams.pop(skey, None)
            self._stop(skey)
            return True
        self._wrote(session, skey, entry, end, ended)
        return True

    def _count_tx(self, session, n) -> None:
        tx = self._tx_written
        tx[id(session)] = tx.get(id(session), 0) + n

    def _wrote(self, session, skey, entry, end, ended) -> None:
        if end is None:
            return
        if ended:
            self._fin(session, skey[1:])
            self._streams.pop(skey, None)
        else:
            self._reset_stream(session, skey, entry)

    async def _open_stream(self, session, skey, alias, gid, sgid, oid,
                           payload, exts, prio, status, shape, encoded,
                           start, lost, lane, end):
        """_forward_one for the write that opens a subgroup stream."""
        if lane is not None:
            lane.parked, lane.sid = "header", None
        # Mirror the upstream stream's shape: END_OF_GROUP,
        # FIRST_OBJECT and the subgroup-id mode are part of the
        # delivery semantics a subscriber checks, and re-encoding
        # with our own flags loses them.
        first_obj, eog, inherited = shape or (False, False, False)
        # A stream written whole is the same bytes for every subscriber
        # with this alias and draft: shared through `encoded`.
        whole = (end is not None and status not in _STREAM_ENDS
                 and gid not in lost and not self._short(gid, start))
        prof = session._profile
        parts = None
        if whole and encoded is not None:
            key = (alias, id(prof), end)
            parts = encoded.get(key)
        header = first = None
        if parts is not None:
            initial = b"".join(parts)
            header_len = len(parts[0])
        else:
            header = SubgroupHeader(
                track_alias=alias, group_id=gid, subgroup_id=sgid,
                publisher_priority=prio, extensions_present=True,
                end_of_group=eog, first_object=first_obj, prof=prof)
            initial = header.serialize().data
            header_len = len(initial)
            if status not in _STREAM_ENDS and (
                    whole or len(payload or b"") <= _OPEN_WITH_MAX):
                # The header and the first object open the stream together.
                first = object_data(header, payload, exts, oid, encoded)
                if whole:
                    parts = (initial, first,
                             self._end_data(header, gid, end, start, lost))
                    if encoded is not None:
                        encoded[key] = parts
                    initial = b"".join(parts)
                else:
                    initial += first
        self._count_tx(session, len(initial))
        sched = getattr(session, 'stream_scheduling', None)
        bands = self._bands.get(skey[0])
        p = 128 if prio is None else prio
        band = (bands[p] if bands is not None
                else _band_of(p if 0 <= p <= 255 else 128,
                              sched or STREAM_SCHEDULING))
        try:
            if sched == "chain":
                stream_id = await session.open_uni_stream(
                    initial=initial, priority=band, end_stream=whole,
                    chain=alias + 1, order=live_rank(gid))
            else:
                stream_id = await session.open_uni_stream(
                    initial=initial, priority=band, end_stream=whole)
        except HopRetiring:
            # The SNS moved: this subgroup goes to the new hop only.
            self._count_tx(session, -len(initial))
            self._stop(skey)
            return True
        except MOQTStreamStopped:
            self._stop(skey)
            return True
        if lane is not None:
            lane.sid = stream_id
        entry = (stream_id, header)
        if not whole:
            self._streams[skey] = entry
        self._tx_streams.setdefault(id(session), {})[(gid, sgid)] = \
            (stream_id, header_len)
        self._sent_streams[id(session)] = \
            self._sent_streams.get(id(session), 0) + 1
        if whole:
            self._fin(session, (gid, sgid))
            return True
        if first is not None:
            if end is not None:
                self._reset_stream(session, skey, entry)
            return True
        # A large first object or a status object, on the stream just opened.
        rest = self._forward_one(session, alias, gid, sgid, oid, payload,
                                 exts, prio, status, shape, encoded, start,
                                 lost, lane, end)
        return True if rest is None else await rest

    def _open_stream_nowait(self, session, alias, gid, sgid, oid, payload,
                            exts, prio, status, shape, encoded, start, lost,
                            end):
        """_open_stream for a stream written whole, without waiting: None
        once submitted, else _NOT_SENT."""
        if (end is None or status in _STREAM_ENDS or gid in lost
                or self._short(gid, start)):
            return _NOT_SENT
        first_obj, eog, _inherited = shape or (False, False, False)
        prof = session._profile
        key = (alias, id(prof), end)
        parts = None if encoded is None else encoded.get(key)
        if parts is None:
            header = SubgroupHeader(
                track_alias=alias, group_id=gid, subgroup_id=sgid,
                publisher_priority=prio, extensions_present=True,
                end_of_group=eog, first_object=first_obj, prof=prof)
            parts = (header.serialize().data,
                     object_data(header, payload, exts, oid, encoded),
                     self._end_data(header, gid, end, start, lost))
            if encoded is not None:
                encoded[key] = parts
        initial = b"".join(parts)
        sched = getattr(session, 'stream_scheduling', None)
        sk = id(session)
        bands = self._bands.get(sk)
        p = 128 if prio is None else prio
        band = (bands[p] if bands is not None
                else _band_of(p if 0 <= p <= 255 else 128,
                              sched or STREAM_SCHEDULING))
        tx = self._tx_streams.setdefault(sk, {})
        k = (gid, sgid)
        header_len = len(parts[0])

        def created(stream_id):
            if stream_id:
                tx[k] = (stream_id, header_len)
                self._fin(session, k)
        if sched == "chain":
            ok = session.open_uni_stream_nowait(
                initial=initial, priority=band, chain=alias + 1,
                order=live_rank(gid),
                on_created=created)
        else:
            ok = session.open_uni_stream_nowait(
                initial=initial, priority=band, on_created=created)
        if not ok:
            return _NOT_SENT
        self._count_tx(session, len(initial))
        self._sent_streams[id(session)] = \
            self._sent_streams.get(id(session), 0) + 1
        return None

    def _end_data(self, header, gid, end, start, lost):
        """The bytes before the FIN that ends a stream for `end`, its
        (object id, status): the upstream's marker, or nothing for a bare
        FIN. None when the stream is short and is reset instead."""
        if gid in lost or self._short(gid, start):
            return None
        oid, status = end
        if status == "END":
            return b""
        return header.next_object(
            payload=b"", status=status,
            object_id=header.next_object_id if oid is None else oid).data

    def _reset_stream(self, session, skey, entry) -> None:
        """Reset a stream short of objects (§11.3.2), if still open."""
        if self._streams.get(skey) is entry:
            self._reset(session, skey[1:], StreamResetCode.INTERNAL_ERROR)
            self._streams.pop(skey, None)


# Statuses that end a subgroup stream instead of carrying an object.
_STREAM_ENDS = ("END", ObjectStatus.END_OF_GROUP, ObjectStatus.END_OF_TRACK)
# Largest first object joined to its stream header, a copy per subscriber;
# a larger one is written after it, from the bytes all subscribers share.
_OPEN_WITH_MAX = 64 * 1024
# _forward_one(nowait=True): the transport refused the write.
_NOT_SENT = object()
# TX event ring fill past which a write takes the drained path, which yields.
_TX_YIELD_AT = 0.5


_watched: set = set()
# id(session) -> {"session", "since", "ns"}: when the dashboard first saw
# it and the namespaces it has used.
_sessions: dict[int, dict] = {}
# Short opaque session ids for the dashboard.
_session_ids = itertools.count(1)


def _caused(coro):
    """--otlp: `coro`, to run as a task, sends its requests for the request
    being handled now."""
    return coro if _events is None else _events.caused(coro)


def _uncaused():
    """--otlp: no request being handled causes what is sent within."""
    return contextlib.nullcontext() if _events is None else _events.uncaused()


def _new_session_id(session) -> int:
    """The next session id, or the one --otlp's events already use."""
    sid = None if _events is None else _events.session_id(session)
    return next(_session_ids) if sid is None else sid


def _watch_session(session, ns=None) -> None:
    """Reap everything a session owns the moment it closes.

    Liveness cannot be decided lazily at the next request: a second
    publish/subscribe cycle can arrive before the closed session has been
    observed as closed, and the stale track is then handed to the new
    subscriber, which receives nothing.
    """
    info = _sessions.get(id(session))
    if info is None:
        info = _sessions[id(session)] = {
            "session": session, "since": time.time(), "ns": set(),
            "addr": _peer_address(session), "id": _new_session_id(session)}
    if ns is not None:
        info["ns"].add(tuple(ns))
    if session in _watched:
        return
    _watched.add(session)

    async def _reap():
        try:
            await session.async_closed()
        finally:
            _watched.discard(session)
            _sessions.pop(id(session), None)
            with _uncaused():
                _forget_session(session)
            logger.debug("RELAY: session closed, state released")
            _background.discard(asyncio.current_task())

    _background.add(asyncio.create_task(_reap()))


def _peer_address(session):
    try:
        return session.peer_address
    except Exception:
        return None


def _session_id(session):
    """The session's id in --status-dir; None for one not listed there."""
    info = _sessions.get(id(session))
    return None if info is None else info["id"]


def _addr_of(session):
    """The session's (host, port), cached once known; None until then."""
    info = _sessions.get(id(session))
    if info is not None and info.get("addr"):
        return info["addr"]
    addr = _peer_address(session)
    if addr and info is not None:
        info["addr"] = addr
    return addr


def _supersede_namespace(ns: tuple, session) -> None:
    """A publisher arriving for a namespace replaces tracks cached against
    a session that has gone.

    Session close is not a usable trigger on its own: a client that
    reconnects promptly announces again before its previous session has
    been observed as closed, and the stale track would be handed to the
    next subscriber, which then receives nothing. The new announcement
    is the event that always arrives in time.
    """
    for key, track in list(_tracks.items()):
        if key[0][:len(ns)] != ns and ns[:len(key[0])] != key[0]:
            continue
        owner = _upstream_session(track) or (
            track.pending_publish[0] if track.pending_publish else None)
        # A live owner is another publisher in the same namespace.
        if (owner is not None and owner is not session
                and not _session_live(owner)):
            logger.info(f"RELAY: superseding track {track_text(key)} for a new publisher")
            track.close()
            _drop_track(key, track)


def _forget_session(session) -> None:
    """Drop everything a closing session owned: its announcements and
    its downstream subscriptions."""
    _track_subs[:] = [e for e in _track_subs if e[0] is not session]
    for k in [k for k in _track_sub_filters if k[0] == id(session)]:
        del _track_sub_filters[k]
    _ns_subs[:] = [e for e in _ns_subs if e[0] is not session]
    _ns_offered.difference_update(
        [k for k in _ns_offered if k[0] is session])
    _dgram_drops.pop(id(session), None)
    _subscribing.pop(id(session), None)
    _cap_warned.difference_update(
        [k for k in _cap_warned if k[0] == id(session)])
    for k in [k for k in _announce_requests if k[0] == id(session)]:
        del _announce_requests[k]
    for ns in list(_announced):
        if _announced[ns].pop(session, None) is not None and \
                not _announced[ns]:
            del _announced[ns]
            _retract_namespace(ns)
    _fabric_changed()
    # Its lanes' tracks, those already dropped from _tracks included.
    for lane in list(_session_lanes.get(id(session), ())):
        lane.track.drop_session(session)
    for key, track in list(_tracks.items()):
        track.drop_session(session)
        for f in [f for f in track.standby if f.session is session]:
            track.drop_feed(f)
        for f in [f for f in track.warm if f.session is session]:
            track.drop_feed(f)
        if _upstream_session(track) is session or (
                track.pending_publish is not None
                and track.pending_publish[0] is session):
            if track.fail_over(key) or track.hold(key):
                continue
            # Upstream is gone: give each subscriber a clean terminal
            # before dropping the fan-out, with the publisher's status if
            # its PUBLISH_DONE was held for streams.
            pending = track._pending_done
            if pending is not None:
                track.finish(status_code=pending[0], reason=pending[1])
            else:
                track.finish()
            track.close()
            _drop_track(key, track)
    _ds_held.pop(id(session), None)
    _ns_held.pop(id(session), None)


def _ns_tuple(namespace):
    """Normalize a namespace value (str / list / tuple of bytes-or-str)
    into a tuple of bytes for use as a dict key."""
    if isinstance(namespace, str):
        return tuple(s.encode() for s in namespace.split("/") if s)
    if isinstance(namespace, (list, tuple)):
        return tuple(
            s.encode() if isinstance(s, str) else bytes(s)
            for s in namespace
        )
    return tuple()


def _release(counter: Counter, session, n: int = 1) -> None:
    if not n:
        return
    left = counter[id(session)] - n
    if left > 0:
        counter[id(session)] = left
    else:
        counter.pop(id(session), None)


def _resync(counter: Counter, session, n: int) -> int:
    if n:
        counter[id(session)] = n
    else:
        counter.pop(id(session), None)
    return n


def _session_namespaces(session, exact: bool = False) -> int:
    """Namespace requests the session holds; `exact` counts them again."""
    if not exact:
        return _ns_held[id(session)]
    held = sum(1 for sid, _ in _announce_requests if sid == id(session))
    subs = {e[2] for table in (_ns_subs, _track_subs)
            for e in table if e[0] is session}
    return _resync(_ns_held, session, held + len(subs))


def _session_subscriptions(session, exact: bool = False) -> int:
    """SUBSCRIBEs the session has in flight or attached to a track;
    `exact` counts them again."""
    if exact:
        _resync(_ds_held, session, sum(
            1 for t in _tracks.values() for d in t.downstream
            if d.session is session))
    return _subscribing[id(session)] + _ds_held[id(session)]


def _held(count, session, cap: int) -> int:
    """count(session), counted again once it reaches `cap`."""
    n = count(session)
    return count(session, exact=True) if n >= cap else n


def _session_counts(session, exact: bool = False) -> tuple:
    """--guard: the session's (subscriptions, namespace requests)."""
    return (_session_subscriptions(session, exact),
            _session_namespaces(session, exact))


def _watch_counts(guard) -> None:
    """Keep `guard`'s per-address totals of _session_counts as they
    change."""
    _count_watchers.add(guard)
    guard.watch_counts()


def _subscriber_sessions() -> int:
    """Sessions with a SUBSCRIBE in flight or attached to a track, the
    watchdog's aside."""
    ids = set(_subscribing)
    for key, t in _tracks.items():
        if not _internal_ns(key[0]):
            ids.update(id(d.session) for d in t.downstream)
    return len(ids)


def _admits_new_subscriber() -> bool:
    return not MAX_SUBSCRIBERS or _subscriber_sessions() < MAX_SUBSCRIBERS


def _saturated() -> bool:
    """The event loop is saturated, by SATURATED_LAG_S."""
    global _saturated_now
    lag = _loop_lag
    if lag is None or len(lag.samples) < SATURATED_SAMPLES:
        return _saturated_now
    recent = sorted(itertools.islice(reversed(lag.samples),
                                     SATURATED_SAMPLES))
    late = recent[SATURATED_SAMPLES // 2]
    high, low = SATURATED_LAG_S
    if not _saturated_now and late > high:
        _saturated_now = True
        logger.warning(f"RELAY: event loop {late:.2f} s late: refusing new "
                       f"subscribers with EXCESSIVE_LOAD")
    elif _saturated_now and late < low:
        _saturated_now = False
        logger.info(f"RELAY: event loop {late:.2f} s late: admitting new "
                    f"subscribers")
    return _saturated_now


def _refused_by_load(session, msg) -> bool:
    """Refuse a session's first SUBSCRIBE at --max-subscribers or while
    the event loop is saturated. The watchdog's probe is exempt: refusing
    it would exit the relay."""
    saturated = _saturated()
    if (not (MAX_SUBSCRIBERS or saturated)
            or _internal_ns(_ns_tuple(msg.track_namespace))
            or _session_subscriptions(session)):
        return False
    if not saturated and _admits_new_subscriber():
        return False
    global _admission_refused
    _admission_refused += 1
    session._refuse_peer_request(
        msg, RequestErrorCode.EXCESSIVE_LOAD, "relay overloaded",
        retry_interval=random.randint(*ADMISSION_RETRY_MS) + 1)
    return True


def _refused_over_cap(session, msg, what: str, cap: int, held: int) -> bool:
    """Refuse `msg` with EXCESSIVE_LOAD when the session holds `cap`
    of `what`; one WARNING per session and cap."""
    if held < cap:
        return False
    if (id(session), what) not in _cap_warned:
        _cap_warned.add((id(session), what))
        logger.warning(f"RELAY: session {_addr_of(session)} holds {held} "
                       f"{what} (cap {cap}): refusing more with "
                       f"EXCESSIVE_LOAD")
    session._refuse_peer_request(
        msg, RequestErrorCode.EXCESSIVE_LOAD,
        f"too many {what} on this session", retry_interval=CAP_RETRY_MS + 1)
    return True


def _namespaces_full(session, msg) -> bool:
    return _refused_over_cap(session, msg, "namespaces",
                             MAX_NAMESPACES_PER_SESSION,
                             _held(_session_namespaces, session,
                                   MAX_NAMESPACES_PER_SESSION))


async def _on_publish_namespace(session, msg):
    """Record the announcing session, ack with default OK path."""
    if _namespaces_full(session, msg):
        return
    ns = _ns_tuple(msg.namespace)
    _watch_session(session, ns)
    _supersede_namespace(ns, session)
    if not any(_session_live(s) for s in _announced.get(ns, ())):
        # A new broadcast under this namespace: probe its catalog again.
        _catalogs.pop(ns, None)
    holders = _announced.setdefault(ns, {})
    holders[session] = holders.get(session, 0) + 1
    if (id(session), msg.request_id) not in _announce_requests:
        _ns_held[id(session)] += 1
    _announce_requests[(id(session), msg.request_id)] = ns
    # d18 has no PUBLISH_NAMESPACE_DONE: cancelling the request withdraws
    # the namespace (§3.3.2).
    session.register_request_cancel_handler(
        msg.request_id,
        lambda rid, s=session: _withdraw_namespace(s, request_id=rid))
    logger.info(f"RELAY: announce {ns_text(ns)} -> {len(holders)} publisher(s)")
    _announce_namespace(ns)
    _fabric_changed()
    session.publish_namespace_ok(msg)
    _join_live_tracks(ns, session)
    if _catalog_probe and _probe_wanted(ns):
        _spawn(_probe_catalog(ns))


async def _on_publish_namespace_done(session, msg):
    _withdraw_namespace(session, request_id=msg.request_id)


def _withdraw_namespace(session, request_id=None, ns=None) -> None:
    """Drop the hold one PUBLISH_NAMESPACE has on its namespace, at most
    once however it is withdrawn; the last hold retracts the namespace."""
    if request_id is None:
        request_id = next((rid for (sid, rid), held
                           in _announce_requests.items()
                           if sid == id(session) and held == ns), None)
    ns = _announce_requests.pop((id(session), request_id), None)
    if ns is not None:
        _release(_ns_held, session)
    holders = _announced.get(ns) if ns is not None else None
    if not holders or session not in holders:
        logger.info(f"RELAY: withdrawal of unknown namespace "
                    f"request_id={request_id}")
        return
    holders[session] -= 1
    if holders[session] <= 0:
        del holders[session]
    if not holders:
        del _announced[ns]
        _retract_namespace(ns)
        _fabric_changed()
    logger.info(f"RELAY: namespace_done {ns_text(ns)} -> "
                f"{len(_announced.get(ns, {}))} publisher(s)")


# Mandatory Track Properties (§3.7, from d18); this relay understands none.
_MANDATORY_PROPERTIES = range(0x4000, 0x8000)
_MANDATORY_REFUSAL = (RequestErrorCode.UNSUPPORTED_EXTENSION,
                      "unsupported mandatory track property")


def _track_properties(session, msg) -> dict:
    """The Track Properties a PUBLISH, SUBSCRIBE_OK or FETCH_OK carries.
    The codec lifts DEFAULT_PUBLISHER_GROUP_ORDER into group_order; a
    Descending one goes back in (omitted means Ascending)."""
    if msg is None:
        return {}
    props = dict(getattr(msg, "track_extensions", None) or {})
    if (isinstance(msg, (Publish, SubscribeOk))
            and msg.group_order == GroupOrder.DESCENDING):
        props[DEFAULT_GROUP_ORDER_PROPERTY] = int(GroupOrder.DESCENDING)
    return props


def _mandatory(session, props) -> bool:
    """`props` holds a Mandatory Track Property (§3.7): the track is
    neither processed nor forwarded."""
    return ((session.negotiated_draft or 0) >= 18
            and any(t in _MANDATORY_PROPERTIES for t in props))


def _upstream_refusal(err, profile) -> tuple:
    """An upstream REQUEST_ERROR as (RequestErrorCode, reason), for the
    downstream reply to encode in its own draft."""
    code = canonical_request_error(err.error_code, profile)
    if not isinstance(code, RequestErrorCode):
        code = RequestErrorCode.INTERNAL_ERROR
    return code, err.reason or "upstream error"


class _Establishing:
    """One upstream SUBSCRIBE in flight for a Full Track Name; every
    subscriber arriving meanwhile awaits `fut` for (fan-out, refusal)."""

    def __init__(self, key):
        self.key = key
        self.fut = asyncio.get_running_loop().create_future()
        # The publisher session the SUBSCRIBE is outstanding on.
        self.pub = None
        # Forward State of each waiting subscriber.
        self.forwards: list[bool] = []
        # subscribe() filter kwargs for the upstream SUBSCRIBE.
        self.filter: dict = {}
        # The SUBSCRIBE's NEW_GROUP_REQUEST, carried upstream (§10.2.13).
        self.params: dict = {}
        # Local publishers only: the fabric is not asked.
        self.local = False
        self.task = None

    def resolve(self, result) -> None:
        if _establishing.get(self.key) is self:
            del _establishing[self.key]
        if not self.fut.done():
            self.fut.set_result(result)


async def _establish_upstream(ns, track_name, forward=True, sub=None,
                              local=False):
    """Subscribe upstream once per Full Track Name. Returns (fan-out,
    None), or (None, the last upstream refusal or None) when no
    publisher accepts. Concurrent callers share one upstream SUBSCRIBE;
    with `local` a new one asks no fabric source.

    Transport §"Relays": with no Established upstream subscription for
    the Track, the relay subscribes to each publisher that announced the
    subscription's namespace or a prefix of it.
    """
    key = (ns, track_name)
    entry = _establishing.get(key)
    if entry is None:
        track = _tracks.get(key)
        if track is not None:
            # Reuse only a live upstream. A track cached from an earlier
            # cycle points at a closed session, and attaching a new
            # subscriber to it delivers nothing at all.
            if _track_live(track):
                return track, None
            logger.info(f"RELAY: dropping stale track {track_text(key)}")
            track.finish(reason="upstream gone")
            track.close()
            _drop_track(key, track)
        entry = _Establishing(key)
        entry.local = local
        entry.filter = _upstream_filter(sub)
        value = (getattr(sub, "parameters", None) or {}).get(
            ParamType.NEW_GROUP_REQUEST)
        if isinstance(value, int):
            entry.params = {ParamType.NEW_GROUP_REQUEST: value}
        _establishing[key] = entry
        entry.task = asyncio.create_task(_caused(_subscribe_upstream(entry)))
    entry.forwards.append(bool(forward))
    return await asyncio.shield(entry.fut)


def _upstream_filter(sub) -> dict:
    """The upstream SUBSCRIBE for a track the relay holds nothing of,
    open-ended so later subscribers can join. A filter relative to
    Largest starts at {0, 0} here (§3.1.4), so the upstream is unfiltered
    (see _filter_for); an absolute start is kept. A Relative Start is
    carried for the publisher to resolve."""
    lf = getattr(sub, "location_filter", None)
    if lf is not None and lf.type == LocationFilterType.RELATIVE_START:
        return {"location_filter": lf}
    start = (_UNFILTERED if sub is None
             else _subscription_window(sub, None))[0]
    if start == (0, 0):
        return {"filter_type": None}
    return {"filter_type": FilterType.ABSOLUTE_START,
            "start_group": start[0], "start_object": start[1]}


def _filter_for(pub, kwargs: dict) -> dict:
    """An omitted filter is unfiltered (§10.2.9). Before d20 a relative
    start is sent as Largest Object; _backfill() fetches the rest."""
    if "location_filter" in kwargs and not uses_location_filter(
            pub._profile):
        return {"filter_type": FilterType.LATEST_OBJECT}
    return kwargs


def _delivery_start(kwargs: dict, largest):
    """Where an upstream SUBSCRIBE with these subscribe() kwargs starts
    delivering, given the Largest its SUBSCRIBE_OK reported. Unfiltered
    is taken as the live edge."""
    lf = kwargs.get("location_filter")
    if lf is not None:
        return _location_window(lf, largest)[0]
    return _filter_window(kwargs.get("filter_type")
                          or FilterType.LATEST_OBJECT,
                          kwargs.get("start_group"),
                          kwargs.get("start_object"), None, largest)[0]


async def _backfill(track, msg, largest) -> None:
    """Fetch into the cache what a subscription resolved against
    `largest` is owed from before complete_from (§11.3.2): back to the
    cache's reach when the upstream filter never asked for it (§9.5.1),
    else the head of the group delivery began in. Left short when
    nothing serves it; those streams are then reset."""
    cf = track.complete_from
    if cf is None:
        return
    want = _subscription_window(msg, largest)[0]
    if want < (track.upstream_from or cf):
        # BACKFILL_GROUPS groups, by the IDs cached below cf, never
        # short of a contiguous span.
        seen = track._cache.ids_below(cf[0], BACKFILL_GROUPS - 1)
        reach = min([cf[0] - BACKFILL_GROUPS + 1, *seen[:1]])
        start = max(want, (max(0, reach), 0))
    else:
        start = max(want, (cf[0], 0))
    ns, name = track.key
    if start >= cf:
        return
    first = start
    if track.cache_covers(start):
        # Held, but for what an earlier backfill ended without.
        missing = track.cut_within(start, _before(cf))
        if not missing:
            return
        first = missing[0][0]
    if not _fetch_sources(ns, name):
        return
    # FETCH End is the last Object plus one; Object 0 is the whole group.
    end = cf if cf[1] else (cf[0] - 1, 0)
    rng = SimpleNamespace(group_order=GroupOrder.ASCENDING,
                          start_group=first[0], start_object=first[1],
                          end_group=end[0], end_object=end[1])
    _, objs, cut = await _fetch_upstream(ns, name, rng, timeout=BACKFILL_S)
    if (objs is None or (cut and not objs) or track.complete_from != cf
            or track._closed or track.finished):
        return
    held = {(c[0], c[2]) for c in track._cache.between(first[0], end[0])}
    now = time.monotonic()
    new = [(o.group_id, o.subgroup_id, o.object_id, bytes(o.payload),
            o.extensions or None, o.publisher_priority, o.status, None, now)
           for o in objs if (o.group_id, o.object_id) not in held]
    track._cache.merge(new)
    if new and now < track._born_floor:
        track._born_floor = now
    track._sync_cache()
    _budget.touch(track)
    track._evict()
    track._backfilled.update(((c[0], c[2]), True) for c in new)
    # Groups before complete_from's get no live objects: a replay ends
    # them, with a reset while complete_from is past them.
    track._ended.update((c[0], c[1]) for c in new if c[0] < cf[0])
    if cut:
        track.note_cut(first, _before(cf), cut.spans)
        logger.info(f"RELAY: backfill of {track_text(track.key)} {first}..{cf} cut "
                    f"short after {len(new)} object(s)")
        return
    if track._cut:
        track.note_filled(first, _before(cf))
    track.complete_from = start
    track.upstream_from = min(track.upstream_from or cf, start)
    logger.info(f"RELAY: backfilled {len(new)} object(s) of {track_text(track.key)} "
                f"{start}..{cf}")


def _goaway_uri(text):
    """argparse type for a New Session URI."""
    fault = goaway_uri_fault(text)
    if fault:
        raise argparse.ArgumentTypeError(f"{text!r}: expected {fault}")
    return text


def _namespace_arg(text: str) -> tuple:
    """A /-separated namespace as its fields."""
    fields = tuple(f.encode() for f in text.strip().split("/"))
    if not all(fields):
        raise argparse.ArgumentTypeError(
            f"{text!r}: namespace needs non-empty fields")
    return fields


def _active_rule(text):
    """'NS[,TRACK]' as (namespace fields, track glob). In NS, * matches one
    field and a final ** any remaining ones; an empty TRACK matches every
    track."""
    parts = [p.strip() for p in text.split(",")]
    if len(parts) > 2:
        raise argparse.ArgumentTypeError(f"{text!r}: expected NS[,TRACK]")
    ns, track = parts + [""] * (2 - len(parts))
    fields = tuple(f.encode() for f in ns.split("/"))
    if not ns or not all(fields) or b"**" in fields[:-1]:
        raise argparse.ArgumentTypeError(
            f"{text!r}: namespace needs non-empty fields, ** only last")
    return fields, track.encode()


def _active_match(key) -> bool:
    """Whether some --active-tracks rule matches `key`."""
    ns, name = key
    if isinstance(name, str):
        name = name.encode()
    for fields, glob in _active_rules:
        rest = fields[-1] == b"**"
        head = fields[:-1] if rest else fields
        if len(ns) < len(head) or (not rest and len(ns) > len(head)):
            continue
        if (all(map(fnmatchcase, ns, head))
                and (not glob or fnmatchcase(name, glob))):
            return True
    return False


def _probe_wanted(ns) -> bool:
    return (bool(ns) and not _internal_ns(ns)
            and not ns[0].startswith(CATALOG_PROBE_SKIP))


def _probing(track) -> bool:
    """--catalog-probe follows this catalog and its updates, subscriber or
    not: its broadcast is announced or published to this relay."""
    ns, name = track.key
    return (_catalog_probe and name == CATALOG_TRACK and _probe_wanted(ns)
            and (_local_published(track)
                 or any(map(_session_live, _announced.get(ns, ())))))


async def _probe_catalog_head(track) -> None:
    """Backfill the catalog's current group from its head, as a viewer's
    SUBSCRIBE would, when it was published before the relay subscribed."""
    if track.largest is None or track.key[0] in _catalogs:
        return
    g = track.largest[0]
    head = SimpleNamespace(filter_type=FilterType.ABSOLUTE_START,
                           start_group=g, start_object=0, end_group=None)
    await _backfill(track, head, track.largest)
    for c in list(track._cache.group(g)):
        if c[2] == 0:
            _note_catalog(track.key[0], c[3])
            return


async def _probe_catalog(ns) -> None:
    """Subscribe to an announced namespace's catalog as a viewer would, so
    the dashboard knows its format before anyone plays it."""
    key = (ns, CATALOG_TRACK)
    for delay in CATALOG_PROBE_DELAYS_S:
        await asyncio.sleep(delay)
        track = _tracks.get(key)
        if (not _announced_match(ns) or ns in _catalogs
                or key in _establishing
                or (track is not None and _track_live(track))):
            return
        track, refusal = await _establish_upstream(ns, CATALOG_TRACK)
        if track is None:
            reason = refusal[1] if refusal else "no publisher served it"
            logger.info(f"RELAY: catalog probe {ns_text(ns)} -> none ({reason})")
            continue
        await _probe_catalog_head(track)
        if not track.downstream:
            track.attaching = False
            track._ensure_drain()
        logger.info(f"RELAY: catalog probe {ns_text(ns)} -> "
                    f"{_catalogs.get(ns) or 'no MSF catalog yet'}")
        return


def _spawn(coro) -> None:
    """Run `coro` in the background, held until it ends."""
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)


def _drop_track(key, track) -> None:
    """Remove `track` from the table, only if `key` still maps to it."""
    if _tracks.get(key) is track:
        del _tracks[key]
        if _fabric is not None:
            _fabric.track_dropped(key, track)
            _fabric.changed()


def _live_published(key):
    """The live track a PUBLISH registered for `key`, else None."""
    track = _tracks.get(key)
    if (track is not None and _track_live(track)
            and (track.pending_publish is not None
                 or _is_session(track.upstream))):
        return track
    return None


def _is_session(obj) -> bool:
    return obj is not None and hasattr(obj, "_moqt_session_closed")


def _duplicate_refusal(err, profile) -> bool:
    """The publisher refused our SUBSCRIBE because it PUBLISHes the
    track (§5.1); NOT_SUPPORTED from d20, which drops the code."""
    code = canonical_request_error(err.error_code, profile)
    if profile.param_table >= 20:
        return code == RequestErrorCode.NOT_SUPPORTED
    return code == RequestErrorCode.DUPLICATE_SUBSCRIPTION


def _pending_subscribe_id(session, ns, track_name):
    """Request ID of our newest SUBSCRIBE for the track on `session`."""
    name = (track_name.encode() if isinstance(track_name, str)
            else bytes(track_name))
    for rid in sorted(getattr(session, "_subscriptions", {}), reverse=True):
        msgs = session._subscriptions.get(rid) or ()
        msg = msgs[0] if msgs else None
        if (isinstance(msg, Subscribe) and msg.track_name == name
                and tuple(msg.track_namespace) == tuple(ns)):
            return rid
    return None


def _cancel_upstream_subscribe(session, ns, track_name) -> None:
    rid = _pending_subscribe_id(session, ns, track_name)
    if rid is not None:
        _cancel_request(session, rid)


def _cancel_request(session, rid) -> None:
    """Cancel one of our upstream requests (§3.3.2)."""
    try:
        session.unsubscribe(rid)
    except Exception:
        logger.debug(f"RELAY: cancelling upstream request {rid} failed",
                     exc_info=True)


def _subscribe_ok_for(session, rid):
    """The SUBSCRIBE_OK `session` received for our request `rid`."""
    return next((m for m in session._subscriptions.get(rid) or ()
                 if isinstance(m, SubscribeOk)), None)


async def _subscribe_upstream(entry) -> None:
    try:
        result = await _subscribe_publishers(entry)
    except Exception:
        logger.exception(f"RELAY: upstream subscribe for {track_text(entry.key)} failed")
        result = (None, None)
    entry.resolve(result)


async def _subscribe_publishers(entry):
    key = entry.key
    ns, track_name = key
    refusal = None
    tried = []
    for pub in _publishers_for(ns, track_name):
        tried.append(pub)
        if entry.fut.done():
            break
        if isinstance(pub, FabricSource):
            if entry.local:
                continue
            return _subscribe_fabric(key, pub), None
        track = _RelayedTrack(key)
        track.attaching = True
        name = (track_name.decode() if isinstance(track_name, bytes)
                else track_name)
        # The tuple, not a "/"-joined string: an element may contain "/".
        upstream = SubscribedTrack(
            pub, ns, name,
            on_object=track.on_object,
            on_done=lambda done, t=track, k=key: _upstream_done(t, k, done))
        entry.pub = pub
        upstream_filter = _filter_for(pub, entry.filter)
        params = entry.params
        try:
            await upstream.subscribe(timeout=10.0, parameters=params,
                                     **upstream_filter)
        except Exception as e:
            if entry.fut.done():
                break
            logger.info(f"RELAY: upstream subscribe failed on {ns_text(ns)}: {e}")
            if not isinstance(e, MOQTRequestError):
                continue
            refusal = _upstream_refusal(e, pub._profile)
            if _duplicate_refusal(e, pub._profile):
                # Its PUBLISH of the track is on the way; _on_publish
                # resolves the entry when it lands.
                try:
                    await asyncio.wait_for(asyncio.shield(entry.fut),
                                           PUBLISH_WAIT_S)
                except asyncio.TimeoutError:
                    logger.info(f"RELAY: no PUBLISH of {track_text(key)} within "
                                f"{PUBLISH_WAIT_S} s of the refusal")
            continue
        _tell_admission(pub, "note_published")
        if entry.fut.done():
            # A crossing PUBLISH took over; the SUBSCRIBE was cancelled.
            if upstream.track_alias is not None:
                pub.unregister_object_handler(upstream.track_alias)
            break
        rid = getattr(upstream, "request_id", None)
        props = _track_properties(pub, _subscribe_ok_for(pub, rid))
        if _mandatory(pub, props):
            logger.info(f"RELAY: upstream subscribe {track_text(key)} -> "
                        f"UNSUPPORTED_EXTENSION {sorted(props)}")
            _cancel_request(pub, rid)
            if upstream.track_alias is not None:
                pub.unregister_object_handler(upstream.track_alias)
            refusal = _MANDATORY_REFUSAL
            continue
        owned = _live_published(key)
        if owned is not None:
            # A PUBLISH from another session landed meanwhile and owns
            # the track: never overwrite it.
            _cancel_upstream_subscribe(pub, ns, track_name)
            if upstream.track_alias is not None:
                pub.unregister_object_handler(upstream.track_alias)
            return owned, None
        track.upstream = upstream
        track.upstream_alias = upstream.track_alias
        track.properties = props
        # §10.2.11: Largest includes what the upstream SUBSCRIBE_OK reports.
        track.note_largest(upstream.largest)
        if params:
            track.new_group_request = (
                params[ParamType.NEW_GROUP_REQUEST],
                None if track.largest is None else track.largest[0])
        track.complete_from = _delivery_start(upstream_filter,
                                              upstream.largest)
        unfiltered = ("location_filter" not in upstream_filter
                      and upstream_filter.get("filter_type") is None)
        track.upstream_from = (0, 0) if unfiltered else track.complete_from
        pub.register_stream_end_handler(upstream.track_alias,
                                        track.on_stream_end)
        old = _tracks.get(key)
        if old is not None and old is not track:
            old.close()
        _tracks[key] = track
        logger.info(f"RELAY: upstream established {ns_text(ns)} track={name_text(name)} "
                    f"alias={upstream.track_alias}")
        for other in _announcers(ns):
            if all(other is not p for p in tried):
                _spawn(_subscribe_standby(track, other))
        _arm_standbys(track)
        return track, None
    return None, refusal


def _standby_wanted(track, pub) -> bool:
    """`pub` is live and not yet feeding `track`, a live track the relay
    subscribed to; a PUBLISHed track takes further publishers by PUBLISH
    only."""
    return (_session_live(pub) and not track._closed and not track.finished
            and track.pending_publish is None and track.upstream is not None
            and not _is_session(track.upstream) and not track.feeds_from(pub))


def _join_live_tracks(ns, session) -> None:
    """§7.6: the publisher of a newly announced namespace is subscribed
    to each live track under it."""
    for key, track in list(_tracks.items()):
        if key[0][:len(ns)] == ns and _standby_wanted(track, session):
            _spawn(_subscribe_standby(track, session))


async def _subscribe_standby(track, pub, again=False) -> bool:
    """§7.6: subscribe `pub`, a further publisher of the track's
    namespace, from the live edge. Its objects join the fan-out,
    deduplicated by Location (§7.3). `again`: `pub` is the serving
    session, subscribed anew. True once it is a standby."""
    if again:
        if not (_session_live(pub) and not track._closed
                and not track.finished):
            return False
    elif not _standby_wanted(track, pub):
        return False
    key = track.key
    ns, track_name = key
    name = (track_name.decode() if isinstance(track_name, bytes)
            else track_name)
    feed = _Feed()
    feed.sub = SubscribedTrack(
        pub, ns, name,
        on_object=lambda m, n, ts, g, sg, f=feed: track.on_object(
            m, n, ts, g, sg, feed=f),
        on_done=lambda done, f=feed: _upstream_done(track, key, done, f))
    # Its objects may land before the SUBSCRIBE_OK is handled here.
    track.merge.add(feed)
    track._joining.add(id(pub))
    try:
        await feed.sub.subscribe(timeout=10.0,
                                 forward=0 if track.paused else 1)
    except Exception as e:
        logger.info(f"RELAY: standby subscribe {track_text(key)} failed: {e}")
        track._uncarry(feed)
        return False
    finally:
        track._joining.discard(id(pub))
    _tell_admission(pub, "note_published")
    feed.bound = True
    rid = getattr(feed.sub, "request_id", None)
    feed.props = _track_properties(pub, _subscribe_ok_for(pub, rid))
    if (track._closed or track.finished or not _session_live(pub)
            or feed.sub.publish_done is not None
            or _mandatory(pub, feed.props)):
        feed.release(cancel=True)
        track._uncarry(feed)
        return False
    if (track.upstream_alias == feed.sub.track_alias
            and _upstream_session(track) is pub):
        # The alias is reused: its handlers are the new feed's.
        track.upstream_alias = None
        if track.feed is not None:
            track.feed.bound = False
    track.add_standby(feed)
    logger.info(f"RELAY: standby upstream established {ns_text(ns)} "
                f"track={name_text(name)} alias={feed.sub.track_alias} -> "
                f"{1 + len(track.standby)} publisher(s)")
    return True


async def _subscribe_warm(track, pub) -> None:
    """A paused standby of `track` on dialled origin `pub`: SUBSCRIBE
    with Forward State 0, raised only to take over."""
    if not _warm_wanted(track, pub):
        return
    key = track.key
    ns, track_name = key
    name = (track_name.decode() if isinstance(track_name, bytes)
            else track_name)
    feed = _WarmFeed()
    feed.sub = SubscribedTrack(
        pub, ns, name,
        on_object=lambda m, n, ts, g, sg, f=feed: track.on_warm(
            f, m, n, ts, g, sg),
        on_done=lambda done, f=feed: _upstream_done(track, key, done, f))
    track._joining.add(id(pub))
    try:
        await feed.sub.subscribe(timeout=10.0, forward=0)
    except Exception as e:
        logger.info(f"RELAY: standby subscribe {track_text(key)} on "
                    f"{_upstream_url.get(id(pub))} failed: {e}")
        if _session_live(pub):
            last = track._warm_retry.get(id(pub))
            delay = (STANDBY_RETRY_S if last is None
                     else min(last[1] * 2, STANDBY_RETRY_MAX_S))
            track._warm_retry[id(pub)] = (time.monotonic() + delay, delay)
        return
    finally:
        track._joining.discard(id(pub))
    feed.bound = True
    rid = getattr(feed.sub, "request_id", None)
    feed.props = _track_properties(pub, _subscribe_ok_for(pub, rid))
    if not _warm_wanted(track, pub) or _mandatory(pub, feed.props):
        feed.release(cancel=True)
        return
    track._warm_retry.pop(id(pub), None)
    track.add_warm(feed)
    logger.info(f"RELAY: standby {track_text(key)} armed on {feed.url} (paused), "
                f"alias={feed.sub.track_alias}, {len(track.warm)} standby")
    serving = _upstream_session(track)
    if getattr(serving, "goaway_received", None) is not None:
        track.fail_over(key)
        _leave_later(serving)


async def _gap_fetch(track, rep) -> None:
    """FETCH through the new serving origin the objects from rep.start up
    to its first live one, within the repair budget."""
    start, first = rep.start, rep.first
    # FETCH End is the last Object plus one; Object 0 is the whole group.
    end = first if first[1] else (first[0] - 1, 0)
    rng = SimpleNamespace(group_order=GroupOrder.ASCENDING,
                          start_group=start[0], start_object=start[1],
                          end_group=end[0], end_object=end[1])
    ns, name = track.key
    if isinstance(name, bytes):
        name = name.decode()
    objs = None
    track._repairs += 1
    try:
        _, objs, cut = await asyncio.wait_for(
            _fetch_one(rep.feed.session, ns, name, rng, rep.budget),
            rep.budget)
        if objs is not None and cut:
            # Kept for later FETCHes; the open subgroups are reset.
            track.cache_fetched(_fetch_rows(objs))
            track.note_cut(start, _before(first), cut.spans)
            objs = None
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.debug(f"RELAY: gap FETCH {track_text(track.key)} failed: {e!r}")
    track._repair_done(rep, objs)


def _joined_subscription(session, request_id):
    """(key, track, downstream) for this session's subscription
    `request_id`, or None."""
    if request_id is None:
        return None
    for key, track in _tracks.items():
        d = track.find(session, request_id)
        if d is not None:
            return key, track, d
    return None


def _subscribe_pending(session, request_id) -> bool:
    """The peer's SUBSCRIBE `request_id` is admitted and unanswered."""
    held = getattr(session, "_peer_requests", {}).get(request_id)
    return held is not None and held[0] is Subscribe


def _request_pending(session, request_id) -> bool:
    """Subscription `request_id` is not established yet: the peer's
    SUBSCRIBE is unanswered, or our PUBLISH offer has no subscriber
    attached."""
    return (_subscribe_pending(session, request_id)
            or (session, request_id) in _offers_pending)


def _still_wanted(session, request_id) -> bool:
    """False once the subscriber cancelled the request or closed; no
    reply is sent then."""
    if not _session_live(session):
        return False
    return _subscribe_pending(session, request_id)


async def _await_joined(session, request_id):
    """§10.12.2: hold a joining FETCH until the SUBSCRIBE it names is
    attached. None once that SUBSCRIBE is gone, the session closes, or
    JOINING_WAIT_S passes."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + JOINING_WAIT_S
    while (_subscribe_pending(session, request_id)
           and _session_live(session) and loop.time() < deadline):
        await asyncio.sleep(0.02)
        found = _joined_subscription(session, request_id)
        if found is not None:
            return found
    return None


def _copies_note(track) -> str:
    """Copy counts for a PUBLISH_DONE line, with several publishers: in
    total, then objects taken, copies dropped and lag (ms) per feed."""
    m = track.merge
    if not m.multi:
        return ""
    feeds = " ".join(f"{s.won}/{s.copies}/"
                     f"{'-' if s.lag_s is None else round(s.lag_s * 1000)}"
                     for s in m.feeds.values())
    return (f", copies dropped={m.copies} differing={m.changed}, "
            f"feeds won/copies/lag ms=[{feeds}]")


def _feed_rows(track) -> list:
    """status.json: per publisher of a track that has several, the
    objects taken from it, its copies dropped and its lag behind the
    first copy."""
    m = track.merge
    if not m.multi:
        return []
    rows = []
    for feed, s in list(m.feeds.items()):
        session = (_upstream_session(track) if feed is None
                   else feed.session)
        info = _sessions.get(id(session)) if session is not None else None
        rows.append({
            "session": info["id"] if info else None,
            "addr": (relay_status.display_addr(_addr_of(session))
                     if session is not None else None),
            "serving": feed is track.feed,
            "won": s.won, "copies": s.copies,
            "lag_ms": (None if s.lag_s is None
                       else round(s.lag_s * 1000, 2))})
    return rows


def _upstream_done(track, key, done, feed=None) -> None:
    """Upstream ended the track: a standby takes over, else FIN
    downstream streams, PUBLISH_DONE each subscriber, and drop the
    fan-out so a later SUBSCRIBE starts a fresh upstream subscription.
    A standby's own end only removes it."""
    if feed is not track.feed:
        if feed is not None and track.drop_feed(feed):
            logger.info(f"RELAY: standby upstream PUBLISH_DONE {track_text(key)} "
                        f"status={getattr(done, 'status_code', None)} -> "
                        f"{1 + len(track.standby)} publisher(s)")
        return
    req = _upstream_request(track)
    if req is not None:
        _view_feed_ended(track, req[0], req[1],
                         getattr(done, "status_code", None),
                         getattr(done, "reason", None))
    status = getattr(done, "status_code", SubscribeDoneCode.TRACK_ENDED)
    reason = getattr(done, "reason", "") or "track ended"
    logger.info(f"RELAY: upstream PUBLISH_DONE {track_text(key)} status={status} "
                f"streams={getattr(done, 'stream_count', 0)} "
                f"-> {len(track.downstream)} subscriber(s), objects "
                f"in={track._objects_in} out={track._objects_out}"
                f"{_copies_note(track)}, "
                f"upstream streams ended={track._upstream_ended}")
    need = int(getattr(done, "stream_count", 0) or 0)
    if (track.standby or track.warm) and track._upstream_ended < need:
        # Its End of Track may be on a stream still in flight: fail over,
        # or not, once Stream Count streams have ended.
        track.note_upstream_done(status, reason, key, need)
        return
    if track.fail_over(key):
        return
    _end_upstream(track, key, status, reason,
                  getattr(done, "stream_count", 0))


def _end_upstream(track, key, status, reason, stream_count=0) -> None:
    """The serving upstream ended and none takes over: subscribe again
    (--upstream-resubscribe), else end the track for its subscribers."""
    if track.task is None and not track.attaching:
        # Nothing queued and no subscriber attached.
        track.finish(status_code=status, reason=reason)
        track.close()
        _drop_track(key, track)
        return
    if track.resubscribe_upstream(status, reason, key):
        return
    track.note_upstream_done(status, reason, key, stream_count)


async def _resubscribe_upstream(track, key, session, wait, reason) -> None:
    """Subscribe `track` again at the live edge on `session` after `wait`
    s, as a standby that takes over at once; on failure the track ends
    with TOO_FAR_BEHIND."""
    if wait:
        await asyncio.sleep(wait)
    if track._closed or track.finished:
        return
    if (await _subscribe_standby(track, session, again=True)
            and track.fail_over(key, "subscribed again at the live edge")):
        track._resubscribed_at = time.monotonic()
        return
    logger.info(f"RELAY: subscribing {track_text(key)} again failed: ending the track")
    if track._closed or track.finished:
        return
    if track.task is None and not track.attaching:
        track.finish(status_code=SubscribeDoneCode.TOO_FAR_BEHIND,
                     reason=reason)
        track.close()
        _drop_track(key, track)
    else:
        track._enqueue_terminal(SubscribeDoneCode.TOO_FAR_BEHIND, reason, key)


def _published_track(session, request_id):
    """(key, track, feed) for the PUBLISH `request_id` on `session`:
    `feed` is track.feed when it serves the track, else a standby."""
    for key, track in list(_tracks.items()):
        pending = track.pending_publish
        if pending is not None and pending[0] is session and \
                getattr(pending[1], "request_id", None) == request_id:
            return key, track, track.feed
        if _upstream_session(track) is session and \
                track.upstream_request_id == request_id:
            return key, track, track.feed
        for f in track.standby:
            if (isinstance(f, _PushedFeed) and f.session is session
                    and f.msg.request_id == request_id):
                return key, track, f
    return None, None, None


async def _on_publish_done(session, msg):
    """§10.11: a publisher ends a track it PUBLISHed.

    The terminal keys off this rather than off session close, which can
    lag by the peer's whole idle timeout — a track still registered in
    that window is handed to the next subscriber, which gets nothing.
    """
    key, track, feed = _published_track(session, msg.request_id)
    if track is not None and feed is not track.feed:
        if track.drop_feed(feed):
            logger.info(f"RELAY: standby publisher PUBLISH_DONE {track_text(key)} "
                        f"status={getattr(msg, 'status_code', None)} -> "
                        f"{1 + len(track.standby)} publisher(s)")
    elif track is not None:
        _view_feed_ended(track, session, msg.request_id,
                         getattr(msg, "status_code", None),
                         getattr(msg, "reason", None))
        status = getattr(msg, "status_code", SubscribeDoneCode.TRACK_ENDED)
        reason = getattr(msg, "reason", "") or "track ended"
        logger.info(f"RELAY: publisher PUBLISH_DONE {track_text(key)} status={status} "
                    f"streams={getattr(msg, 'stream_count', 0)} -> "
                    f"{len(track.downstream)} subscriber(s), objects "
                    f"in={track._objects_in} out={track._objects_out}"
                    f"{_copies_note(track)}")
        need = int(getattr(msg, "stream_count", 0) or 0)
        if track.standby and track._upstream_ended < need:
            # As in _upstream_done: decide once its streams have ended.
            track.note_upstream_done(status, reason, key, need)
        elif track.fail_over(key):
            pass
        elif track.task is None:
            # Nothing queued and no subscriber attached.
            track.finish(status_code=status, reason=reason)
            track.close()
            _drop_track(key, track)
        else:
            track.note_upstream_done(status, reason, key,
                                     getattr(msg, "stream_count", 0))
    # The default handler releases the publisher's subgroup streams.
    await session._handle_subscribe_done(msg)


async def _on_publish(session, msg):
    """Flow B: a publisher offers a track with no prior
    PUBLISH_NAMESPACE (transport 0x1D, present in d16/d18 alike).

    The PUBLISH_OK is held while SUBSCRIBE_TRACKS subscribers are offered
    the track; otherwise it is answered with Forward State 0 until a
    subscriber wants objects (§9.5). Another session's PUBLISH of a live
    track feeds that track too (§7.3).
    """
    ns = _ns_tuple(msg.track_namespace)
    key = (ns, msg.track_name)
    props = _track_properties(session, msg)
    if _mandatory(session, props):
        logger.info(f"RELAY: publish {track_text(key)} -> UNSUPPORTED_EXTENSION "
                    f"{sorted(props)}")
        code, reason = _MANDATORY_REFUSAL
        _refuse_publish(session, msg, reason, code=code)
        return
    track = _tracks.get(key)
    entry = _establishing.get(key)
    crossing = (entry is not None and entry.pub is session
                and not entry.fut.done())
    if track is not None:
        owner = _upstream_session(track) or (
            track.pending_publish[0] if track.pending_publish else None)
        if (owner is session and not track.finished
                and not _is_session(track.upstream)
                and track.upstream is not None):
            # §5.1: our SUBSCRIBE already holds this session's
            # subscription to the track.
            logger.info(f"RELAY: publish {track_text(key)} -> DUPLICATE_SUBSCRIPTION "
                        f"(upstream subscription established)")
            _refuse_publish(session, msg, "track already subscribed")
            return
        if owner is not session and not crossing and _takes_publisher(track):
            # A held first PUBLISH is answered: feeds join an answered track.
            _answer_publish(track)
            _add_publisher(track, session, msg, props)
            return
        if track.finished or owner is not session:
            # Finished or taking no further feed: reusing it would drop
            # everything this one sends.
            logger.info(f"RELAY: retiring the track registered for {track_text(key)}")
            track.finish(reason="superseded by a new publisher")
            track.close()
            _drop_track(key, track)
            track = None
    if track is None:
        track = _RelayedTrack(key)
        _tracks[key] = track
        if msg.track_name == CATALOG_TRACK:
            _catalogs.pop(ns, None)
    if crossing:
        # §5.1: this PUBLISH crossed our SUBSCRIBE on the same session;
        # end the SUBSCRIBE and serve the waiters from the PUBLISH.
        logger.info(f"RELAY: publish {track_text(key)} crossed our upstream SUBSCRIBE; "
                    f"cancelling it")
        _cancel_upstream_subscribe(session, ns, msg.track_name)
    _watch_session(session, ns)
    track.pending_publish = (session, msg)
    track.properties = props
    # §9.20.17: the relay's Largest includes the PUBLISH's, answered or not.
    if getattr(msg, "content_exists", 0):
        track.note_largest((msg.largest_group_id, msg.largest_object_id))
    # §9.4: a bare PUBLISH is the only notice d18 prefix subscribers get
    # that this namespace exists.
    _announce_namespace(ns)
    logger.info(f"RELAY: publish {ns_text(ns)} track={name_text(msg.track_name)} "
                f"alias={msg.track_alias}")
    _fabric_changed()
    offered = _offer_to_track_subs(track)
    if crossing:
        _answer_publish(track, forward=bool(
            any(entry.forwards) or _starts_active(track, msg)))
        entry.resolve((track, None))
        return
    if track.downstream or not offered or _starts_active(track, msg):
        # With nobody to offer this track to, no reply is coming from
        # anywhere: answer now rather than hold. A publisher that
        # blocks on PUBLISH_OK before subscribing (§9.5 publish-first)
        # would otherwise deadlock — it cannot subscribe until we
        # answer, and we would not answer until it subscribed. An
        # active track flows from the start unless FORWARD is 0.
        _answer_publish(track)
        if _probing(track) and not track.downstream:
            _spawn(_probe_catalog_head(track))


def _offer_to_track_subs(track) -> bool:
    """§9.5: offer `track` to each matching SUBSCRIBE_TRACKS subscriber;
    False when there is none."""
    ns = track.key[0]
    offered = False
    for sub_session, prefix, rid in list(_track_subs):
        if (_prefix_covers(prefix, ns)
                and not _own_track(sub_session, track)
                and _track_sub_admits(sub_session, rid, track)):
            offered = True
            asyncio.create_task(_caused(
                _offer_track(sub_session, track, track.key, rid)))
    return offered


def _takes_publisher(track) -> bool:
    """`track` is live, its first PUBLISH answered or held: a further
    PUBLISH of it joins as another feed."""
    return (not track._closed and _track_live(track)
            and (track.upstream is not None
                 or track.pending_publish is not None))


def _add_publisher(track, session, msg, props) -> None:
    """§7.3: `session`'s PUBLISH feeds `track` too, deduplicated by
    Location; its PUBLISH_OK carries the track's Forward State."""
    _watch_session(session, track.key[0])
    feed = _PushedFeed(track, session, msg)
    feed.props = props
    forward = not track.paused
    # Before the handler: it replays objects that arrived ahead of it.
    track.merge.add(feed)
    session._track_aliases[msg.track_alias] = msg.request_id
    session.register_object_handler(msg.track_alias, feed.handler)
    feed.bound = True
    track.add_standby(feed)
    session.publish_ok(msg, forward=int(forward), priority=128,
                       group_order=GroupOrder.ASCENDING,
                       filter_type=FilterType.LATEST_OBJECT)
    _tell_admission(session, "note_published")
    logger.info(f"RELAY: publish {track_text(track.key)} alias={msg.track_alias} "
                f"joins as a further publisher, PUBLISH_OK "
                f"forward={int(forward)} -> {1 + len(track.standby)} "
                f"publisher(s)")


def _forwarding(track) -> bool:
    """A subscriber, attached or held for a publisher, wants objects."""
    return (any(d.forward for d in track.downstream)
            or any(_held_forwards.get(track.key, ())))


def _starts_active(track, msg) -> bool:
    """`track` is active and its PUBLISH `msg` did not set FORWARD 0, which
    holds it until a subscriber forwards (§3.1.1)."""
    return track.active and msg.forward != 0


def _answer_publish(track, forward=None) -> None:
    """Answer a held PUBLISH and start taking objects: Forward State 1
    when a subscriber forwards (§9.5) or the track starts active, else 0
    until a subscriber forwards."""
    if track.pending_publish is None or track.upstream is not None:
        return
    session, msg = track.pending_publish
    if forward is None:
        forward = bool(_forwarding(track) or _probing(track)
                       or _starts_active(track, msg))
    session._track_aliases[msg.track_alias] = msg.request_id
    _tell_admission(session, "note_published")
    session.register_object_handler(msg.track_alias, track.on_object)
    session.register_stream_end_handler(msg.track_alias, track.on_stream_end)
    track.publish_alias = msg.track_alias
    if getattr(msg, "content_exists", 0):
        track.note_largest((msg.largest_group_id, msg.largest_object_id))
    if forward:
        track.complete_from = _publish_ok_start(msg)
    # From d20 PUBLISH_OK carries only EXPIRES and Forward State follows
    # in a REQUEST_UPDATE; publish_ok() sends the draft's shape.
    session.publish_ok(msg, forward=int(forward), priority=128,
                       group_order=GroupOrder.ASCENDING,
                       filter_type=FilterType.LATEST_OBJECT)
    logger.info(f"RELAY: PUBLISH_OK forward={int(forward)} "
                f"alias={msg.track_alias}"
                + ("" if forward else " — paused until a subscriber forwards"))
    track.upstream = session
    track.upstream_request_id = msg.request_id
    track.paused = not forward
    if track.paused:
        track.open_gap()
    track.publish_msg = msg
    track.pending_publish = None
    if track.paused:
        _note_feed_pause(track, True)
    _ensure_pause_sweep()


def _new_group_outstanding(track, value) -> bool:
    """A NEW_GROUP_REQUEST of at least `value` was sent upstream and the
    Largest Group has not increased since (§10.2.13)."""
    sent = track.new_group_request
    largest = None if track.largest is None else track.largest[0]
    return sent is not None and sent[1] == largest and sent[0] >= value


def _forward_new_group(track, params) -> None:
    """Pass a subscriber's NEW_GROUP_REQUEST to the established upstream
    in a REQUEST_UPDATE (§10.2.13): when it is 0 or above the Largest
    Group, the track declares DYNAMIC_GROUPS=1, and no equal or larger
    request is outstanding."""
    value = (params or {}).get(ParamType.NEW_GROUP_REQUEST)
    if not isinstance(value, int):
        return
    largest = None if track.largest is None else track.largest[0]
    if ((value and largest is not None and value <= largest)
            or track.properties.get(ParamType.DYNAMIC_GROUPS) != 1
            or _new_group_outstanding(track, value)):
        return
    req = _upstream_request(track)
    if req is None or not _session_live(req[0]):
        return
    session, rid, _start = req
    try:
        session.request_update(
            rid, parameters={ParamType.NEW_GROUP_REQUEST: value})
    except Exception:
        logger.debug("RELAY: forwarding NEW_GROUP_REQUEST failed",
                     exc_info=True)
        return
    track.new_group_request = (value, largest)
    logger.info(f"RELAY: NEW_GROUP_REQUEST {value} for {track_text(track.key)} sent "
                f"upstream: REQUEST_UPDATE request {rid}")


def _refuse_publish(session, msg, reason, code=None) -> None:
    """Refuse a PUBLISH, by default DUPLICATE_SUBSCRIPTION (NOT_SUPPORTED
    from d20)."""
    prof = session._profile
    if code is None:
        code = (RequestErrorCode.NOT_SUPPORTED if prof.param_table >= 20
                else RequestErrorCode.DUPLICATE_SUBSCRIPTION)
    session.subscribe_error(msg.request_id, error_code=code,
                            reason=reason)


def _publish_ok_start(msg) -> tuple:
    """The Start Location of the Largest Object filter our PUBLISH_OK set
    (§5.1.2)."""
    return ((msg.largest_group_id, msg.largest_object_id + 1)
            if getattr(msg, "content_exists", 0) else (0, 0))


def _upstream_request(track):
    """(session, request id, PUBLISH_OK Start Location or None) of the
    request feeding `track`, or None."""
    up = track.upstream
    if _is_session(up):
        msg = track.publish_msg
        if msg is None:
            return None
        return up, msg.request_id, _publish_ok_start(msg)
    session = getattr(up, "session", None)
    rid = getattr(up, "request_id", None)
    if session is None or rid is None:
        return None
    return session, rid, None


def _resume_paused(track, wanted=False):
    """Raise a paused upstream's Forward State once a subscriber
    forwards, or is about to (`wanted`). With `wanted`, returns the
    awaitable reply, else None."""
    if not track.paused or not (wanted or _forwarding(track)):
        return None
    req = _upstream_request(track)
    if req is None:
        return None
    session, rid, start = req
    # A catalog may be published once: its cached group still holds.
    if (track.lowered and track.largest is not None
            and track.key[1] != CATALOG_TRACK):
        track.fence = track.largest[0]
        if track.pause_largest is not None:
            track.fence = max(track.fence, track.pause_largest[0])
    track.pause_largest = None
    track.pause_reply = None
    track.paused = track.lowered = False
    _note_feed_pause(track, False)
    track.unwatched_since = None
    if track._clock is not None:
        track._clock.last_rx = time.monotonic()
    if track._objects_in:
        track.complete_from = None
        track._resync = True
    elif track.publish_msg is not None:
        track.complete_from = start
    try:
        reply = session.request_update(rid, forward=1, wait_response=wanted)
        logger.info(f"RELAY: resumed {track_text(track.key)} upstream: REQUEST_UPDATE "
                    f"forward=1 request {rid}")
        for f in track.standby:
            f.update(1)
    except Exception:
        logger.debug("RELAY: raising the upstream forward state failed",
                     exc_info=True)
        return None
    return reply if wanted else None


# Track key -> task taking the Largest from a resume's REQUEST_OK.
_resuming: dict = {}
# Resume task -> SUBSCRIBEs waiting on it.
_resume_waiters: dict = {}


async def _resume_for(track, msg) -> None:
    """Resume a paused upstream for a forwarding SUBSCRIBE before it is
    answered, so its reply and joining FETCH resolve against the
    publisher's live Largest rather than the one at the pause or the
    PUBLISH. A SUBSCRIBE that comes while that REQUEST_OK is awaited
    waits for it too."""
    if msg.forward is not None and not msg.forward:
        return
    task = _resuming.get(track.key)
    if task is None:
        if not track.paused:
            return
        paused_at = track.pause_largest
        pause_reply = track.pause_reply if paused_at is None else None
        reply = _resume_paused(track, wanted=True)
        if reply is None:
            return
        task = asyncio.create_task(_take_live_largest(
            track, reply, paused_at, pause_reply))
        _resuming[track.key] = task
        task.add_done_callback(
            lambda t, k=track.key: _resuming.pop(k, None)
            if _resuming.get(k) is t else None)
    # Objects the resume brings are held for these subscribers, whose
    # filters resolve against the Largest the publisher reports, until
    # the last of them stops waiting.
    track.attaching = True
    _resume_waiters[task] = _resume_waiters.get(task, 0) + 1
    try:
        await asyncio.shield(task)
    finally:
        left = _resume_waiters.pop(task) - 1
        if left:
            _resume_waiters[task] = left
        else:
            track.attaching = False
            track._ensure_drain()


async def _take_live_largest(track, reply, paused_at=None,
                             pause_reply=None) -> None:
    """Note the Largest a resume's REQUEST_OK reports, waiting at most
    RESUME_REPLY_S. Past the publisher's Largest at the pause
    (`paused_at`, else what `pause_reply` resolves to), its group is live
    and the fence stops before it."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + RESUME_REPLY_S
    try:
        ok = await asyncio.wait_for(reply, RESUME_REPLY_S)
    except TimeoutError:
        logger.warning(f"RELAY: resume {track_text(track.key)}: no REQUEST_OK "
                       f"within {RESUME_REPLY_S:g} s; answering with the "
                       f"cached Largest {track.largest}")
        return
    except MOQTRequestError as e:
        logger.info(f"RELAY: resume {track_text(track.key)}: upstream refused the "
                    f"update: {e}")
        return
    live = _update_largest(ok)
    track.note_largest(live)
    if paused_at is None and pause_reply is not None:
        # The pause's REQUEST_OK precedes this one on the same request.
        try:
            paused_at = await asyncio.wait_for(
                asyncio.shield(pause_reply),
                max(deadline - loop.time(), 0))
        except TimeoutError:
            paused_at = None
        if paused_at is not None and track.fence is not None:
            track.fence = max(track.fence, paused_at[0])
    if (track.fence is not None and paused_at is not None
            and live is not None and live > tuple(paused_at)):
        track.fence = min(track.fence, live[0] - 1)

def _update_largest(reply):
    """The LARGEST_OBJECT a REQUEST_OK carries: a Location from d18, a
    length-prefixed pair of varints at d16; None without one."""
    value = (getattr(reply, "parameters", None) or {}).get(
        ParamType.LARGEST_OBJECT)
    if isinstance(value, (tuple, list)):
        return tuple(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        buf = Buffer(data=bytes(value))
        try:
            return (buf.pull_uint_var(), buf.pull_uint_var())
        except BufferReadError:
            return None
    return None


def _pause_upstream(track) -> None:
    """Lower the upstream Forward State of a track nobody forwards."""
    track.unwatched_since = None
    req = _upstream_request(track)
    if req is None or not _session_live(req[0]):
        return
    session, rid, _start = req
    try:
        with _uncaused():
            reply = session.request_update(rid, forward=0,
                                           wait_response=True)
    except Exception:
        logger.debug("RELAY: lowering the upstream forward state failed",
                     exc_info=True)
        return
    track.paused = True
    track.lowered = True
    _note_feed_pause(track, True)
    with _uncaused():
        for f in track.standby:
            f.update(0)
    track.open_gap()
    track.pause_largest = None
    track.pause_reply = asyncio.ensure_future(
        _take_pause_largest(track, reply))
    logger.info(f"RELAY: paused {track_text(track.key)} upstream, no forwarding "
                f"subscriber for {_pause_after:g} s: REQUEST_UPDATE "
                f"forward=0 request {rid}")


async def _take_pause_largest(track, reply):
    """The Largest a pause's REQUEST_OK reports, else None; noted on the
    track if it arrives while the track is still paused."""
    try:
        ok = await reply
    except Exception:
        return None
    largest = _update_largest(ok)
    if track.lowered:
        track.pause_largest = largest
    return largest


def _pausable(track) -> bool:
    """Pulled from upstream with no subscriber forwarding it, and not
    active."""
    if (track.paused or track.finished or track._closed or track.attaching
            or track.pending_publish is not None or track.upstream is None
            or track.key in _establishing or _probing(track) or track.active):
        return False
    return not (any(d.forward and _session_live(d.session)
                    for d in track.downstream)
                or any(_held_forwards.get(track.key, ())))


async def _sweep_unwatched() -> None:
    """Pause each track left unwatched for --pause-after seconds."""
    loop = asyncio.get_running_loop()
    while _pause_after > 0:
        await asyncio.sleep(min(max(_pause_after / 4, 0.02), 1.0))
        now = loop.time()
        for track in list(_tracks.values()):
            if not _pausable(track):
                track.unwatched_since = None
            elif track.unwatched_since is None:
                track.unwatched_since = now
            elif now - track.unwatched_since >= _pause_after:
                _pause_upstream(track)


def _ensure_pause_sweep() -> None:
    """Run the sweep on this loop while --pause-after is on."""
    global _pause_sweep
    if _pause_after <= 0:
        return
    loop = asyncio.get_running_loop()
    if (_pause_sweep is None or _pause_sweep.done()
            or _pause_sweep.get_loop() is not loop):
        _pause_sweep = loop.create_task(_sweep_unwatched())


def _largest_kwargs(track) -> dict:
    """SUBSCRIBE_OK Largest Location (§10.2.11); none when nothing has
    been published."""
    if track.largest is None:
        return {}
    return {"content_exists": 1,
            "largest_group_id": track.largest[0],
            "largest_object_id": track.largest[1]}


def _resolve_against(msg, seen, track):
    """The Largest a SUBSCRIBE's filter resolves against: the relay's own
    when it arrived (§3.1.4). A Relative Start arriving with none went
    upstream (_upstream_filter) and resolves against the Largest the
    publisher reported."""
    lf = getattr(msg, "location_filter", None)
    if (seen is None and lf is not None
            and lf.type == LocationFilterType.RELATIVE_START):
        return track.largest
    return seen


def _window_largest(msg, largest, track):
    """The Largest the subscription's window resolves against: `largest`,
    except that Largest Object, Next Group Start and Next Object resolve
    against the Largest the reply reports (d18 §5.1.2, d22 §3.1.4,
    §9.20.17), where a joining FETCH (d18 §10.12.2.1) or a fill (d22
    §3.4) ends, so no Object comes on both."""
    lf = getattr(msg, "location_filter", None)
    if lf is None:
        if getattr(msg, "filter_type", None) in (
                FilterType.LATEST_OBJECT, FilterType.NEXT_GROUP_START):
            return track.largest
    elif lf.type == LocationFilterType.NEXT_OBJECT:
        return track.largest
    return largest


def _publisher_known(ns: tuple, track_name) -> bool:
    """A publisher could serve this track now: it PUBLISHed the track,
    announced a covering namespace, or the relay dials an origin."""
    track = _tracks.get((ns, track_name))
    if (track is not None and _track_live(track)
            and (track.pending_publish or track.upstream)):
        return True
    return bool(_publishers_for(ns, track_name) or _upstream_urls)


def _rendezvous_s(session, msg) -> float:
    """How long to hold this SUBSCRIBE for a publisher; 0 = answer now."""
    if (session.negotiated_draft or 0) < 18:
        return 0.0
    ms = (msg.parameters or {}).get(RENDEZVOUS_TIMEOUT)
    return min(int(ms) / 1000, RENDEZVOUS_MAX_S) if ms else 0.0


async def _await_publisher(session, ns: tuple, track_name,
                           wait_s: float) -> bool:
    """Hold until a publisher for the track appears. False on expiry or
    once the subscriber's session has closed."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait_s
    while not _publisher_known(ns, track_name):
        if loop.time() >= deadline or not _session_live(session):
            return False
        await asyncio.sleep(0.05)
    return True


def _attach_subscriber(session, msg, track, largest) -> bool:
    """SUBSCRIBE_OK and join the fan-out with the SUBSCRIBE's Forward
    State and filter window, resolved against `largest` (§5.1.2); the
    reply and a joining FETCH take the Largest the relay knows now
    (§10.2.11). False when the End Group is already behind, answered
    INVALID_RANGE."""
    window = _subscription_window(msg, _window_largest(msg, largest, track))
    if (window[1] is not None and track.largest is not None
            and track.largest[0] > window[1]):
        logger.info(f"RELAY: subscribe {track_text(track.key)} -> INVALID_RANGE "
                    f"(end group {window[1]}, largest {track.largest})")
        session.subscribe_error(msg.request_id,
                                error_code=RequestErrorCode.INVALID_RANGE,
                                reason="end group already published")
        track.attaching = False
        track._ensure_drain()
        return False
    _watch_session(session, track.key[0])
    _ensure_pause_sweep()
    ok = session.subscribe_ok(request_msg=msg, **_largest_kwargs(track),
                              track_properties=track.properties)
    # FORWARD omitted means 1 (§10.2.12).
    forward = msg.forward is None or bool(msg.forward)
    # A window starting at or before Largest is served from the cache
    # first (§5.1.2: the Start MAY be less than the Largest Object);
    # unfiltered starts at {0, 0}.
    replay = track.largest is not None and window[0] <= track.largest
    d = track.add_downstream(session, ok.track_alias, msg.request_id,
                             forward=forward, window=window, replay=replay,
                             priority=getattr(msg, "priority", None))
    # A relative filter resolved before the relay knew a Largest still
    # owes only what follows the Largest the reply reports.
    told = _subscription_window(
        msg, _window_largest(msg, track.largest, track))[0]
    if told > window[0]:
        d.reply_start = told
    d.location_filter = getattr(msg, "location_filter", None)
    d.group_order = getattr(msg, "group_order", None)
    d.set_filters(merge_range_filters({}, msg.parameters or {}),
                  track.properties)
    if d.take_timeout(msg.parameters):
        track.time_lane(d)
    session.register_request_cancel_handler(
        msg.request_id, lambda rid, t=track, s=session: t.cancelled(s, rid))
    _start_fill(track, d, msg)
    return True


def _start_fill(track, d, msg) -> None:
    """Open the fill fetch stream a FILL_PARAMETERS asks for (d22 §3.4.1),
    under `msg`'s Request ID: none while paused or for an empty range,
    reset at once for one that ends at or before the fence."""
    fill = (msg.parameters or {}).get(D20ParamType.FILL_PARAMETERS)
    if (fill is None or not d.forward
            or d.session._profile.param_table < 20):
        return
    rng = fill_range(fill, d.location_filter, track.largest)
    if rng is None:
        return
    sid = id(d.session)
    track._sent_streams[sid] = track._sent_streams.get(sid, 0) + 1
    d.fill_streams += 1
    if d.fence is not None and rng[0][0] <= d.fence:
        if rng[1][0] <= d.fence:
            # Non-empty against the reply's Largest: a failure (§3.4.1).
            logger.info(f"RELAY: fill {track_text(track.key)} request {msg.request_id} "
                        f"{rng[0]}..{rng[1]} at or before fence "
                        f"{d.fence}, reset")
            task = asyncio.create_task(_fail_fill(d.session, msg.request_id))
            d.fills.add(task)
            task.add_done_callback(d.fills.discard)
            return
        rng = ((d.fence + 1, 0), rng[1])
    # FILL_PARAMETERS overrides the subscription's filters by type (§3.4).
    filters = RangeFilters.from_params(
        merge_range_filters(d.range_params, fill)).for_track(
            track.properties)
    if filters is None:
        filters = _REJECT_ALL
    task = asyncio.create_task(_caused(
        _serve_fill(track, d, msg.request_id, fill, rng, filters)))
    d.fills.add(task)
    task.add_done_callback(d.fills.discard)


async def _serve_fill(track, d, request_id, fill, rng,
                      filters=None) -> None:
    """A fill fetch stream from the cache, else from an upstream FETCH.
    Under FILL_TIMEOUT what neither holds is a Timed-Out gap (§9.20.5);
    without it, an Unknown gap where an upstream FETCH failed or was cut
    short (§3.2.3), and with nothing to send the fill fails, which is a reset
    (§3.4.1)."""
    session = d.session
    start, end = rng
    ns, name = track.key
    timeout_ms = fill.get(D20ParamType.FILL_TIMEOUT)
    order = int(fill.get(ParamType.GROUP_ORDER) or d.group_order
                or track.default_order())
    objs, source, serving = None, "cache", False
    largest = track.largest
    gapped = track.crosses_gap(start, end)

    def cached():
        # Only a range held from start to end: a short answer would
        # claim the range is complete.
        if (track.cache_covers(start) and not gapped
                and track.holds_through(end)):
            return track.cached_range(start, end) or None
        return None
    up_keys: set = set()
    unknown: list = []
    total = timeout_ms is not None
    try:
        await track.settle()
        objs = cached()
        if objs and timeout_ms != 0:
            wait = FILL_UPSTREAM_S if timeout_ms is None else min(
                timeout_ms / 1000, FILL_UPSTREAM_S)
            objs, up_keys, unknown = await _fill_gaps(
                track, objs, start, end, wait, total=total)
        elif objs:
            unknown = track.cache_holes(start, end, objs)
        if objs is None and timeout_ms != 0 and _fetch_sources(ns, name):
            wait = FILL_UPSTREAM_S if timeout_ms is None else min(
                timeout_ms / 1000, FILL_UPSTREAM_S)
            rng_msg = SimpleNamespace(
                group_order=order, start_group=start[0],
                start_object=start[1], end_group=end[0],
                end_object=0 if end[1] == U64_MAX else end[1] + 1)
            _, up, cut = await _fetch_upstream(ns, name, rng_msg,
                                               timeout=wait, total=total)
            if up is not None:
                if cut:
                    unknown = cut.spans
                if up or not cut:
                    objs, source = _fetch_rows(up), "upstream"
        if gapped and track.cache_covers(start):
            # Around the gap.
            objs = _merged(objs, track.cached_range(start, end)) or objs
        elif objs is None:
            # Cached while upstream was asked.
            objs = cached()
            if objs:
                unknown = track.cache_holes(start, end, objs)
        if unknown and not total:
            objs, unknown = _with_held(track, objs, unknown, start, end)
            objs = objs or None
        gap = tail = None
        if objs is None and timeout_ms is not None:
            # What is held, with Timed-Out gaps for a missing head or tail.
            objs = track.cached_range(start, end)
            g, o = (objs[0][0], objs[0][2]) if objs else (end[0], end[1] + 1)
            if (g, o) > start:
                gap = FetchObject(group_id=g if o else g - 1,
                                  object_id=o - 1 if o else U64_MAX,
                                  end_of_range=FETCH_FLAGS_END_TIMED_OUT)
            unknown = track.cache_holes((g, o), end, objs) if objs else []
            if objs and not track.holds_through(end):
                tail = FetchObject(group_id=end[0], object_id=end[1],
                                   end_of_range=FETCH_FLAGS_END_TIMED_OUT)
        if objs is None:
            logger.info(f"RELAY: fill {track_text(track.key)} request {request_id} "
                        f"{start}..{end} unavailable, reset")
            await _fail_fill(session, request_id)
            return
        objs = _filtered(objs, filters)
        if order == int(GroupOrder.DESCENDING):
            objs = sorted(objs, key=lambda o: (-o[0], o[2]))
        pub = objs[0][5] if objs else None
        # §3.4: SUBSCRIBER_PRIORITY in FILL_PARAMETERS ranks it (rule 1).
        prio = fill.get(ParamType.SUBSCRIBER_PRIORITY)
        holder = ('fill', request_id)
        place = _fill_place(track, d, order, start, end, largest, pub, prio,
                            holder, fetch=False)
        # §3.4: the fill inherits the subscription's delivery timeout.
        timeout = track._timeout_s(d)
        served = _counted_fetch(objs, track, source, up_keys,
                                track.arrivals(start, end) if timeout or (
                                    place is not None and place.watched)
                                else None)
        if unknown:
            served = _marked(served, unknown, order, session._profile,
                             None if tail is not None else (start, end),
                             FETCH_FLAGS_END_TIMED_OUT if total
                             else FETCH_FLAGS_END_UNKNOWN)
        served = itertools.chain(() if gap is None else (gap,), served,
                                 () if tail is None else (tail,))
        serving = True
        _keep_place(d, request_id, place)
        hold = band = None
        if place is None:
            band = partial(_stream_band, session, pub, prio)
            hold = getattr(session, 'hold_subscriber_priority', None)
            if hold is not None:
                hold(holder, prio,
                     partial(_reband_fetch, session, request_id, band))
        try:
            await session.serve_fetch(
                request_id, served, group_order=order, place=place,
                stream_priority=None if band is None else band(),
                delivery_timeout_ms=round(timeout * 1000) if timeout else None)
        finally:
            if hold is not None:
                hold(holder, None)
            if place is not None:
                place.served()
        logger.info(f"RELAY: fill {track_text(track.key)} request {request_id} served "
                    f"{len(objs)} object(s) {start}..{end} from {source}"
                    f"{_cut_note(unknown)}")
    except asyncio.CancelledError:
        pass  # serve_fetch reset the stream
    except Exception:
        logger.debug(f"RELAY: fill for request {request_id} failed",
                     exc_info=True)
        if not serving:
            await _fail_fill(session, request_id)


def _gap_spans(holes) -> list:
    """`holes` with those in one group merged, then the nearest merged
    until GAP_FETCHES remain."""
    spans = []
    for lo, hi in holes:
        if spans and spans[-1][1][0] == lo[0]:
            spans[-1] = (spans[-1][0], hi)
        else:
            spans.append((lo, hi))
    while len(spans) > GAP_FETCHES:
        i = min(range(len(spans) - 1),
                key=lambda i: (spans[i + 1][0][0] - spans[i][1][0],
                               spans[i + 1][0][1] - spans[i][1][1]))
        spans[i:i + 2] = [(spans[i][0], spans[i + 1][1])]
    return spans


def _before(loc):
    """The Location before `loc`."""
    g, o = loc
    return (g, o - 1) if o or not g else (g - 1, U64_MAX)


def _after(loc):
    """The Location after `loc`."""
    g, o = loc
    return (g + 1, 0) if o >= U64_MAX else (g, o + 1)


def _clipped(spans, start, end) -> list:
    """The parts of `spans` within [start, end] (None: no end)."""
    out = [(max(lo, start), hi if end is None else min(hi, end))
           for lo, hi in spans]
    return [s for s in out if s[0] <= s[1]]


def _joined_spans(spans) -> list:
    """`spans` in order, those that overlap or touch made one."""
    out = []
    for lo, hi in sorted(spans):
        if out and _before(lo) <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], hi))
        else:
            out.append((lo, hi))
    return out


def _spans_less(span, spans) -> list:
    """What is left of `span` without `spans`."""
    out, (at, end) = [], span
    for lo, hi in _joined_spans(_clipped(spans, *span)):
        if at < lo:
            out.append((at, _before(lo)))
        at = _after(hi)
    if at <= end:
        out.append((at, end))
    return out


def _skipped(a, b, descending) -> list:
    """The spans a FETCH response passes over between the Locations `a`
    (None: its start) and `b`."""
    lo = (0, 0) if a is None else _after(a)
    if not descending or (a is not None and a[0] == b[0]):
        return _clipped([(lo, _before(b))], (0, 0), None)
    out = [((b[0], 0), _before(b)), ((b[0] + 1, 0), (U64_MAX, U64_MAX))]
    if a is not None:
        out[1:] = [((b[0] + 1, 0), _before((a[0], 0))),
                   (lo, (a[0], U64_MAX))]
    return _clipped(out, (0, 0), None)


def _unfetched(items, lo, hi, descending, done=False) -> list:
    """The spans of [lo, hi] a FETCH response leaves unknown after `items`,
    its objects and End of Range markers; `done` once a FIN ended it."""
    spans, at = [], None
    for o in items:
        loc = (o.group_id, o.object_id)
        if o.end_of_range in (FETCH_FLAGS_END_UNKNOWN,
                              FETCH_FLAGS_END_TIMED_OUT):
            spans += [*_skipped(at, loc, descending), (loc, loc)]
        at = loc
    if done:
        pass
    elif at is None:
        spans.append((lo, hi))
    elif descending:
        spans += [(_after(at), (at[0], U64_MAX)), (lo, _before((at[0], 0)))]
    else:
        spans.append((_after(at), hi))
    return _joined_spans(_clipped(spans, lo, hi))


def _marked(served, unknown, order, prof, rng,
            flag=FETCH_FLAGS_END_UNKNOWN):
    """The FetchObjects `served`, in group order `order`, with an End of
    Range `flag` where they pass over a span of `unknown`, and after the
    last one up to the end of the range `rng` (None: not there)."""
    descending = int(order) == int(GroupOrder.DESCENDING)
    top = U64_MAX if prof.vi64 else MAX_OBJECT_ID

    def marker(loc):
        return FetchObject(group_id=loc[0], object_id=min(loc[1], top),
                           end_of_range=flag)

    def lost(spans):
        return any(_clipped(unknown, *s) for s in spans)
    at = None
    for o in served:
        loc = (o.group_id, o.object_id)
        if lost(_skipped(at, loc, descending)):
            yield marker((loc[0] + 1, U64_MAX) if descending and not loc[1]
                         else _before(loc))
        yield o
        at = loc
    if rng is not None:
        start, end = rng
        last = ((start[0], U64_MAX) if descending and start[0] < end[0]
                else end)
        if at != last and lost([*_skipped(at, last, descending),
                                (last, last)]):
            yield marker(last)


def _with_held(track, objs, unknown, start, end):
    """`objs` with the cached objects of [start, end], and the spans of
    `unknown` without them."""
    held = track.cached_range(start, end)
    at = [((o[0], o[2]), (o[0], o[2])) for o in held]
    return (_merged(objs, held),
            [s for u in unknown for s in _spans_less(u, at)])


def _cut_note(unknown) -> str:
    """For a log line: the spans a response lacks."""
    return "".join(f", {lo}..{hi} unknown" for lo, hi in unknown)


def _fetch_rows(objs) -> list:
    """Received FetchObjects as fetch tuples."""
    return [(o.group_id, o.subgroup_id, o.object_id, o.payload, o.extensions,
             o.publisher_priority, o.status) for o in objs]


def _span_request(lo, hi):
    """The range [lo, hi] as a message for _fetch_one()."""
    return SimpleNamespace(
        group_order=GroupOrder.ASCENDING, location_filter=None,
        start_group=lo[0], start_object=lo[1], end_group=hi[0],
        end_object=0 if hi[1] == U64_MAX else hi[1] + 1)


async def _fill_gaps(track, objs, start, end, timeout=10.0, total=False):
    """`objs`, cached_range(start, end), with what upstream holds of the
    spans the cache lacks, one FETCH per span; those fetched are cached.
    Returns the objects in Location order, the Locations fetched and the
    spans left unknown: upstream refused them, or its FETCH was cut short.
    While one call asks again for spans cut short, others go without them.
    `timeout` and `total` are _fetch_upstream()'s."""
    holes = track.cache_holes(start, end, objs)
    cut = track.cut_within(start, end)
    unknown = []
    if cut and track._cut_asked:
        unknown = cut
        holes = [s for h in holes for s in _spans_less(h, cut)]
    if not holes:
        return objs, set(), unknown
    spans = _gap_spans(holes)
    ns, name = track.key
    again = bool(cut) and not unknown
    track._cut_asked |= again
    try:
        results = await asyncio.gather(
            *(_fetch_upstream(ns, name, _span_request(lo, hi),
                              timeout=timeout, total=total)
              for lo, hi in spans), return_exceptions=True)
    finally:
        if again:
            track._cut_asked = False
    got, missed = [], 0
    for (lo, hi), res in zip(spans, results):
        up, cut = (None, None) if isinstance(res, BaseException) else res[1:]
        if up is None:
            missed += 1
            unknown += _clipped(holes, lo, hi)
            continue
        unknown = [s for u in unknown for s in _spans_less(u, [(lo, hi)])]
        if cut:
            left = _clipped(cut.spans, lo, hi)
            track.note_cut(lo, hi, left)
            unknown += left
        else:
            track.note_filled(lo, hi)
        got += _fetch_rows(o for o in up
                           if lo <= (o.group_id, o.object_id) <= hi)
    if missed:
        logger.info(f"RELAY: FETCH {track_text(track.key)} {start}..{end}: "
                    f"{missed} of {len(spans)} span(s) the cache lacks "
                    f"not served upstream")
    if not got:
        return objs, set(), unknown
    got.sort(key=_LOCATION)
    track.cache_fetched(got)
    return _merged(got, objs), {(o[0], o[2]) for o in got}, unknown


def _merged(objs, cached):
    """Fetch tuples from `objs` (None: none) and `cached`, one per
    Location, in Location order."""
    if not objs:
        return cached
    held = {(o[0], o[2]) for o in objs}
    return sorted([*objs, *(c for c in cached if (c[0], c[2]) not in held)],
                  key=lambda o: (o[0], o[2]))


def _filtered(objs, filters):
    """Fetch tuples (group, subgroup, object, payload, properties,
    priority, status) that pass `filters`."""
    if not filters:
        return objs
    return [o for o in objs if filters.admits(o[1], o[2], o[5], o[4])]


async def _fail_fill(session, request_id) -> None:
    """§3.4.1: a failed fill opens its stream and resets it after the
    FETCH_HEADER, which the reset keeps."""
    try:
        stream_id = await session.open_uni_stream()
        header = FetchHeader(request_id=request_id).serialize(
            prof=session._profile).data
        await session.stream_write_drain(stream_id, header)
        session.stream_reset(stream_id, StreamResetCode.INTERNAL_ERROR,
                             reliable_size=len(header))
    except Exception:
        logger.debug("RELAY: resetting a fill stream failed", exc_info=True)


async def _on_request_update(session, msg):
    """A subscriber changes its Forward State or filter: REQUEST_UPDATE
    (§10.9). Updates to anything but a relayed subscription get the
    session's default reply."""
    rid = msg.existing_request_id
    found = _joined_subscription(session, rid)
    held = _held_updates.get((session, rid))
    if (held is not None
            or (found is None and _request_pending(session, rid))):
        # Applied in arrival order once its subscription is established:
        # its reply must not overtake the SUBSCRIBE_OK, and an offer's
        # subscriber is attached a loop turn after its PUBLISH_OK.
        if held is None:
            held = _held_updates[(session, rid)] = []
            _spawn(_caused(_release_held_updates(session, rid)))
        held.append(msg)
        logger.info(f"RELAY: update request {msg.request_id} held until "
                    f"subscription {rid} is established")
        return
    if found is None:
        _update_track_sub_filters(session, rid, msg.parameters or {})
        await session._handle_request_update(msg)
        return
    _apply_update(session, msg, found)


# (session, request id) -> REQUEST_UPDATEs waiting for its subscription.
_held_updates: dict = {}
# (session, request id) of PUBLISH offers with no subscriber attached yet.
_offers_pending: set = set()


async def _release_held_updates(session, rid) -> None:
    """Answer the updates held for subscription `rid`: applied once it is
    established, else given the session's default."""
    deadline = time.monotonic() + HELD_UPDATE_MAX_S
    while (_joined_subscription(session, rid) is None
           and _request_pending(session, rid) and _session_live(session)
           and time.monotonic() < deadline):
        await asyncio.sleep(HELD_UPDATE_POLL_S)
    found = _joined_subscription(session, rid)
    for msg in _held_updates.pop((session, rid), []):
        if found is not None:
            _apply_update(session, msg, found)
        else:
            await session._handle_request_update(msg)


def _apply_update(session, msg, found) -> None:
    """Apply an update to a joined downstream subscription and answer it."""
    key, track, d = found
    # Its stream goes on from its lane.
    track._fanout_leave_session(id(d.session), "updated")
    rid = msg.existing_request_id
    if not _update_filters(session, msg, track, d):
        return
    forward = (msg.parameters or {}).get(ParamType.FORWARD)
    window = _reply_window(session, msg, track.largest)
    if window is not None:
        d.window = window
        d.reply_start = None
    lf = (msg.parameters or {}).get(ParamType.SUBSCRIPTION_FILTER)
    if isinstance(lf, LocationFilter):
        d.location_filter = lf
    if d.take_timeout(msg.parameters):
        track.time_lane(d)
    track.set_priority(d, (msg.parameters or {}).get(
        ParamType.SUBSCRIBER_PRIORITY))
    if forward is not None:
        if forward and not d.forward:
            d.joined_at = track.largest
        d.set_forward(bool(forward))
    logger.info(f"RELAY: update {track_text(key)} request {rid}: "
                f"forward={int(d.forward)} window={d.window}")
    params = ({} if track.largest is None
              else _largest_object_param(session, track.largest))
    ok = RequestOk(request_id=msg.request_id, parameters=params)
    session._send_reply(msg.request_id, ok)
    _start_fill(track, d, msg)
    _resume_paused(track)
    _forward_new_group(track, msg.parameters)


def _update_filters(session, msg, track, d) -> bool:
    """Apply a REQUEST_UPDATE's Range Filters to `d` (§3.3.2). Past
    MAX_FILTER_RANGES it fails: INVALID_FILTER, then PUBLISH_DONE
    UPDATE_FAILED (§9.5.1). False when it failed."""
    params = msg.parameters or {}
    if not any(p in RANGE_FILTERS for p in params):
        return True
    merged = merge_range_filters(d.range_params, params)
    fill = params.get(D20ParamType.FILL_PARAMETERS)
    count = range_filter_count(merged) + (
        range_filter_count(merge_range_filters(merged, fill))
        if isinstance(fill, dict) else 0)
    if count > session._max_filter_ranges:
        why = f"more than MAX_FILTER_RANGES {session._max_filter_ranges}"
        logger.info(f"RELAY: update {track_text(track.key)} request "
                    f"{msg.existing_request_id} -> INVALID_FILTER ({why})")
        session._send_on_request_stream(msg.request_id, RequestError(
            request_id=msg.request_id,
            error_code=int(D20RequestErrorCode.INVALID_FILTER),
            retry_interval=0, reason=why))
        if d in track.downstream:
            track._ds_remove(d)
            track._hold_priority(d, release=True)
        track._end(d, SubscribeDoneCode.UPDATE_FAILED, None, why)
        return False
    d.set_filters(merged, track.properties)
    return True


async def _on_subscribe(session, msg):
    """Relay a SUBSCRIBE within the session's subscription cap."""
    if _refused_over_cap(session, msg, "subscriptions",
                         MAX_SUBSCRIPTIONS_PER_SESSION,
                         _held(_session_subscriptions, session,
                               MAX_SUBSCRIPTIONS_PER_SESSION)):
        return
    if _refused_by_load(session, msg):
        return
    _subscribing[id(session)] += 1
    try:
        await _relay_subscribe(session, msg)
    finally:
        _subscribing[id(session)] -= 1
        if _subscribing[id(session)] <= 0:
            del _subscribing[id(session)]


async def _relay_subscribe(session, msg):
    """Relay a SUBSCRIBE: establish upstream, then fan out downstream."""
    ns = _ns_tuple(msg.track_namespace)

    # §10.2.6: hold for a publisher up to RENDEZVOUS_TIMEOUT, then TIMEOUT;
    # else, within the startup hold, until it ends, then refuse as usual.
    # Once one appears the SUBSCRIBE proceeds as if it had just arrived.
    rendezvous_s = _rendezvous_s(session, msg)
    wait_s = rendezvous_s or _startup_hold_s()
    if wait_s and not _publisher_known(ns, msg.track_name):
        logger.debug("RELAY: subscribe %s track=%s held up to %.3f s for "
                     "a publisher%s", _Lazy(ns_text, ns),
                     _Lazy(name_text, msg.track_name), wait_s,
                     "" if rendezvous_s else " (startup hold)")
        key = (ns, msg.track_name)
        wants = msg.forward is None or bool(msg.forward)
        _held_forwards.setdefault(key, []).append(wants)
        try:
            found = await _await_publisher(session, ns, msg.track_name, wait_s)
        finally:
            held = _held_forwards[key]
            held.remove(wants)
            if not held:
                del _held_forwards[key]
        if not found:
            if not _still_wanted(session, msg.request_id):
                return
            if rendezvous_s:
                logger.info(f"RELAY: subscribe {ns_text(ns)} "
                            f"track={name_text(msg.track_name)} "
                            f"-> ERROR (rendezvous timeout)")
                session.subscribe_error(
                    msg.request_id, error_code=RequestErrorCode.TIMEOUT,
                    reason="no publisher within the rendezvous timeout")
                return

    # Flow B first: a track already offered by PUBLISH is served from
    # that offer, no upstream SUBSCRIBE needed.
    track = _tracks.get((ns, msg.track_name))
    if track is not None and not _track_live(track):
        # Cached from an earlier cycle whose sessions have closed.
        logger.info(f"RELAY: dropping stale track {track_text((ns, msg.track_name))}")
        track.finish(reason="upstream gone")
        track.close()
        _drop_track((ns, msg.track_name), track)
        track = None
    if (track is not None and track.upstream is not None
            and (track.paused or track.key in _resuming)):
        await _resume_for(track, msg)
        # It may have been replaced meanwhile.
        track = _tracks.get((ns, msg.track_name))
    # The relay's Largest as it takes the SUBSCRIBE (§3.1.4).
    seen = None if track is None else track.largest
    if track is not None and (track.pending_publish or track.upstream):
        largest = _resolve_against(msg, seen, track)
        await _backfill(track, msg, largest)
        if _attach_subscriber(session, msg, track, largest):
            _answer_publish(track)
            _resume_paused(track)
            _forward_new_group(track, msg.parameters)
            logger.info(f"RELAY: subscribe {ns_text(ns)} track={name_text(msg.track_name)} "
                        f"-> SUBSCRIBE_OK (published track, fanout="
                        f"{len(track.downstream)})")
        return

    # A dialled origin announces nothing, so an empty announcement table
    # is not proof the track is unavailable. An upstream that has just
    # dropped is redialing, and answering DOES_NOT_EXIST in that window
    # fails every request a back-to-back test suite makes.
    if not _announced_match(ns) and not _upstreams and _upstream_urls:
        await _await_upstream()
    why = "not announced"
    if (_announced_match(ns) or _upstreams
            or _fabric_covers(ns, msg.track_name)):
        forward = msg.forward is None or bool(msg.forward)
        track, refusal = await _establish_upstream(ns, msg.track_name,
                                                   forward=forward, sub=msg)
        if not _still_wanted(session, msg.request_id):
            logger.info(f"RELAY: subscribe {ns_text(ns)} track={name_text(msg.track_name)} "
                        f"cancelled before its reply")
            return
        if track is not None:
            largest = _resolve_against(msg, seen, track)
            await _backfill(track, msg, largest)
            if _attach_subscriber(session, msg, track, largest):
                _answer_publish(track)
                _resume_paused(track)
                _forward_new_group(track, msg.parameters)
                logger.info(f"RELAY: subscribe {ns_text(ns)} "
                            f"track={name_text(msg.track_name)} -> SUBSCRIBE_OK "
                            f"(fanout={len(track.downstream)})")
            return
        if refusal is not None:
            # The publisher's own answer, in this subscriber's draft.
            code, reason = refusal
            logger.info(f"RELAY: subscribe {ns_text(ns)} track={name_text(msg.track_name)} "
                        f"-> {code.name} (upstream: {reason})")
            session.subscribe_error(msg.request_id, error_code=code,
                                    reason=reason)
            return
        why = "no publisher served it"
    logger.info(f"RELAY: subscribe {ns_text(ns)} track={name_text(msg.track_name)} "
                f"-> DOES_NOT_EXIST ({why})")
    session.subscribe_error(msg.request_id,
                            error_code=RequestErrorCode.DOES_NOT_EXIST,
                            reason="track does not exist")


def transport_settings(args) -> dict:
    """MOQTServer transport settings from the relay's flags."""
    return {"congestion_control_algorithm": args.cc_algo,
            "congestion_control_options": args.cc_options,
            "batching": args.batching,
            "max_connections": args.max_connections,
            "workers": args.workers,
            "stream_ring_cap": args.stream_ring_cap,
            "tx_max_inflight_bytes": args.max_inflight_bytes,
            "idle_timeout": args.idle_timeout,
            "auth": auth_from_args(args, listen=True,
                                   dials=bool(args.upstream)),
            **client_auth_kwargs(args)}


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="aiomoqt-relay: a MoQT relay (raw QUIC and WebTransport)",
        add_help=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--config", type=str, default=None, metavar="PATH",
                        help="Read flags from a TOML file. Keys are long "
                             "flag names: cache-bytes = 268435456, "
                             "catalog-probe = true, upstream = [\"URL\"]. "
                             "Flags on the command line override it. An "
                             "unknown key is ignored with a WARNING; a bad "
                             "value stops the relay.")
    parser.add_argument("--bind", type=str, default=None,
                        help="Bind address (default: all interfaces, IPv4 and IPv6)")
    parser.add_argument("--port", type=int, default=4443,
                        help="UDP listen port (default: 4443)")
    parser.add_argument("--cert", type=str, default=None,
                        help="TLS cert PEM "
                             "(default: /certs/cert.pem)")
    parser.add_argument("--key", type=str, default=None,
                        help="TLS key PEM "
                             "(default: /certs/priv.key)")
    parser.add_argument("--quic", action="store_true",
                        help="Serve raw QUIC instead of WebTransport")
    parser.add_argument("--dual", action="store_true",
                        help="Serve raw QUIC AND H3/WebTransport on "
                             "--port (single-port ALPN dispatch); "
                             "excludes --quic/--quic-port")
    parser.add_argument("--quic-port", type=int, default=None,
                        help="Also serve raw QUIC on this port via a "
                             "second listener in the same process "
                             "(shares the namespace table) — lets one "
                             "instance back both remote-webtransport "
                             "(--port) and remote-quic (--quic-port)")
    parser.add_argument("--draft", type=parse_draft_spec,
                        default=parse_draft_spec(_RELAY_DRAFT_DEFAULT),
                        help="MoQT draft(s) to serve: a single draft confines "
                             "negotiation to it; a list offers all of them. "
                             "Default from $DRAFT / $MOQT_DRAFT, else the "
                             "library default (MOQT_DEFAULT_DRAFTS).")
    parser.add_argument("--upstream", action="append", default=[],
                        metavar="URL",
                        help="Origin to dial for tracks no inbound "
                             "publisher serves, e.g. "
                             "moqt://host:4433/ or https://host:443/ "
                             "(aiomoqt-relay serves WebTransport at /). "
                             "Repeat for several. Without it the relay "
                             "only serves publishers that connect to it.")
    parser.add_argument("--upstream-resubscribe", action="store_true",
                        help="When an upstream subscription is ended with "
                             "TOO_FAR_BEHIND and no other publisher takes "
                             "over, subscribe again at the live edge on the "
                             "same session: at once, then while it keeps "
                             "being ended 1, 2, 4 ... up to 30 s later. "
                             "Subscribers with a delivery timeout keep their "
                             "subscriptions across the gap; those without "
                             "one are ended with TOO_FAR_BEHIND. Default: "
                             "off, the track ends for its subscribers")
    parser.add_argument("--watchdog", type=float, default=0,
                        metavar="SECONDS",
                        help="Exit, for a supervisor to restart, when the "
                             "event loop stalls for SECONDS or "
                             f"{WATCHDOG_MISSES} self-probes in a row fail "
                             "(a child process relays one object over "
                             "loopback every SECONDS; it presents "
                             "--client-cert, which --client-ca must accept). "
                             "0 = off (default).")
    parser.add_argument("--stall-trace", type=int, default=0, metavar="MS",
                        help="Log the event loop thread's Python stack when "
                             "the loop has not run for MS milliseconds, and "
                             "the stall's length when it ends. 0 = off "
                             "(default).")
    parser.add_argument("--gc-freeze", type=float, default=0,
                        metavar="SECONDS",
                        help="Freeze the heap every SECONDS, so full GC "
                             "passes walk only what the relay made since; "
                             f"after {GC_IDLE_COLLECT_S:g} s without a "
                             "subscriber, one full pass reclaims any cycle "
                             "a freeze kept. 0 = off (default).")
    parser.add_argument("--catalog-probe", action="store_true",
                        help="Subscribe to each announced or published "
                             "namespace's catalog track at once, so the "
                             "dashboard shows its MSF format before anyone "
                             "plays it. Skips namespaces starting moq-test.")
    parser.add_argument("--pause-after", type=float, default=PAUSE_AFTER_S,
                        metavar="SECONDS",
                        help="Pause a track upstream (Forward State 0) once "
                             "no subscriber has forwarded it for SECONDS; "
                             "the next subscriber resumes it. "
                             "--active-tracks matches keep flowing, and with "
                             "--catalog-probe so does the catalog of a "
                             "broadcast announced or published to this relay. "
                             f"0 = never. Default: {PAUSE_AFTER_S:g}")
    parser.add_argument("--active-tracks", action="append", default=[],
                        type=_active_rule, metavar="NS[,TRACK]",
                        help="Keep matching tracks flowing upstream, and "
                             "cached, with no subscriber until their "
                             "publisher ends them. NS is a /-separated "
                             "namespace pattern: * matches one field, a "
                             "final ** any remaining ones. TRACK is a "
                             "glob; empty matches every track. A track "
                             "PUBLISHed with FORWARD 0 waits for its first "
                             "forwarding subscriber. Repeat for several.")
    parser.add_argument("--startup-hold", type=float,
                        default=STARTUP_HOLD_S, metavar="SECONDS",
                        help="For SECONDS after start, hold a SUBSCRIBE "
                             "for a track no publisher serves until one "
                             "does, then refuse it as usual, so viewers "
                             "reconnecting after a restart before their "
                             "publishers are answered. 0 = off. Default: "
                             f"{STARTUP_HOLD_S:g}")
    parser.add_argument("--trace-subscribers", action="store_true",
                        help="Count the objects and bytes each subscription "
                             "is sent, for status and GET /sessions; off, "
                             "nothing is counted per object")
    parser.add_argument("--session-analytics", action="store_true",
                        help="Experimental, d18+: serve each session that "
                             "subscribes to it a .session/analytics track, "
                             "a JSON report about that session only every "
                             "--session-analytics-interval. Default: off")
    parser.add_argument("--session-analytics-interval", type=float,
                        default=_session_analytics_interval_s,
                        metavar="SECONDS",
                        help="--session-analytics: seconds between "
                             "reports. 1 or more suits most relays: each "
                             "report costs the relay per session, and under "
                             "load it reports less often on its own. "
                             f"Default: {_session_analytics_interval_s:g}")
    parser.add_argument("--session-analytics-sets",
                        choices=("minimal", "full"),
                        default=_session_analytics_sets,
                        help="--session-analytics: minimal, the session "
                             "set with the session UID; full, also the "
                             "transport set as the relay measures it and a "
                             "set for each of the session's subscriptions. "
                             f"Default: {_session_analytics_sets}")
    parser.add_argument("--session-analytics-delivery",
                        choices=("stream", "datagram"),
                        default=_session_analytics_delivery,
                        help="--session-analytics: datagram sends a report "
                             "that fits one QUIC datagram as a datagram, "
                             "others on a stream. Default: "
                             f"{_session_analytics_delivery}")
    parser.add_argument("--fanout", action="store_true",
                        help="Experimental: write a subgroup's later objects "
                             "to the subscribers in step on it with one "
                             "aiopquic fanout() per draft profile per "
                             "worker, and datagram objects with one "
                             "fanout_datagram(), the rest by their send "
                             "lanes. One that falls behind keeps to its lane "
                             "for its deadline; so do those furthest behind "
                             "while the lanes are over --cache-bytes, and "
                             "with --max-queue-age 0 "
                             "those with no OBJECT_DELIVERY_TIMEOUT or "
                             "MAX_CACHE_DURATION. A "
                             "subscriber at its link limit may get slightly "
                             "less video than with lanes. "
                             "POST /fanout on the --control socket "
                             "sets it while running. Needs aiopquic "
                             "with fanout(); off with --trace-subscribers. "
                             "Default: off")
    parser.add_argument("--max-queue-age", type=int,
                        default=MAX_QUEUE_AGE_MS, metavar="MS",
                        help="Longest a subscriber's queue may get, as the "
                             "age of its oldest unsent live object, queued "
                             "or still in the transport. One with no "
                             "delivery timeout loses nothing (§5.2): past "
                             "MS its subscription ends with TOO_FAR_BEHIND; "
                             "a moq-fabric peer goes on from the next group "
                             "instead. One with a delivery timeout is "
                             "ended the same way once its queue age stays "
                             "over MS, or its timeout if longer, for as "
                             "long. With only a "
                             "SUBGROUP_DELIVERY_TIMEOUT, its live objects "
                             "older than MS are dropped, the subgroup reset "
                             "with DELIVERY_TIMEOUT, and whole groups shed. "
                             "Each track's cache keeps at least MS plus one "
                             "group. Cache replays are exempt. 0 = no age "
                             "limit: a subscriber with no delivery timeout "
                             "is ended past 4 MiB held. Default: "
                             f"{MAX_QUEUE_AGE_MS}")
    parser.add_argument("--goaway-uri", type=_goaway_uri, default="",
                        metavar="URL",
                        help="New Session URI sent in GOAWAY on SIGTERM or "
                             "SIGINT, moqt:// or https:// (WebTransport "
                             "only). Default: empty, peers reconnect to "
                             "the same address")
    parser.add_argument("--drain-timeout", type=float, default=None,
                        metavar="SECONDS",
                        help="On SIGTERM or SIGINT, wait up to SECONDS "
                             "after GOAWAY for sessions to leave before "
                             "exiting; GOAWAY's Timeout carries it. "
                             f"Default: {DRAIN_TIMEOUT_S:g} with "
                             "--goaway-uri, "
                             f"{DRAIN_TIMEOUT_NO_URI_S:g} without")
    parser.add_argument("--control", type=str, default=None, metavar="PATH",
                        help="Serve HTTP on the Unix socket PATH: GET /debug "
                             "reports DEBUG logging, POST /debug sets it "
                             "(JSON body: {\"debug\": true|false}), "
                             "GET /fanout reports --fanout, POST /fanout "
                             "sets it (JSON body: {\"fanout\": true|false}), "
                             "POST /drain moves the clients off "
                             "(JSON body: destination, timeout_ms), "
                             "DELETE /drain takes clients again, GET /drain "
                             "reports it, "
                             "GET /sessions reports each session's transport "
                             "state (and, with --trace-subscribers, what each "
                             "subscription was sent); with the fabric on, "
                             "GET /moq-fabric reports the node, GET "
                             "/moq-fabric/events?since=N its events after "
                             "seq N, and POST "
                             "/moq-fabric/peer?op=add|remove|metric|restart"
                             "&host=H&port=P[&metric=M] changes its peers")
    parser.add_argument("--status-dir", type=str, default=None, metavar="DIR",
                        help="Write DIR/status.json every "
                             f"{STATUS_INTERVAL_S:g} s for the dashboard: "
                             "namespaces, tracks, subscribers, bandwidth, "
                             "host metrics. Also DIR/sessions.json (mode "
                             "0640), each session with its session_uid: "
                             "a web server must not serve it. Off by "
                             "default.")
    parser.add_argument("--log-dir", type=str, default=None, metavar="DIR",
                        help="Also log to DIR/relay.log (rotated, "
                             f"{LOG_FILE_BYTES >> 20} MB x {LOG_FILE_BACKUPS}) "
                             "and send crash and stall dumps to "
                             "DIR/crash.log. Off by default.")
    parser.add_argument("--otlp", type=str, nargs="?", const="", default=None,
                        metavar="URL",
                        help="Send the log, an event for each session and "
                             "request, and Metric Reports to the "
                             "OpenTelemetry collector at URL as OTLP/HTTP "
                             "log records (docs/otlp.md). "
                             "Without URL: $OTEL_EXPORTER_OTLP_ENDPOINT, else "
                             "http://localhost:4318. The other "
                             "OTEL_EXPORTER_OTLP_* variables apply. Off by "
                             "default.")
    parser.add_argument("--otlp-log-level", default="info",
                        choices=("error", "warning", "info", "debug", "off"),
                        help="--otlp, --records-file: lowest level of the "
                             "log lines sent; off sends events only. "
                             "Default: info")
    parser.add_argument("--otlp-stats-interval", type=float, default=5.0,
                        metavar="SECONDS",
                        help="--otlp: send a Metric Report of the relay, "
                             "its tracks and its sessions every SECONDS; "
                             "0 = never. Default: 5")
    parser.add_argument("--otlp-client-address", default="prefix",
                        choices=("full", "prefix", "none"),
                        help="--otlp, --records-file: client addresses in "
                             "events, log lines and records: in full, cut "
                             "to their /24 or /48, or left out. Default: "
                             "prefix")
    parser.add_argument("--otlp-session-uid", action="store_true",
                        help="--otlp, --records-file: put each session's "
                             "session_uid on its "
                             "events, to match clients' reports. Whoever "
                             "reads it can send reports in the session's "
                             "name: only for a private collector. Default: "
                             "off")
    parser.add_argument("--collect-session-analytics", nargs="?",
                        const="publish", default=None,
                        choices=("publish", "subscribe",
                                 "publish-then-subscribe"),
                        help="Experimental, d18+, needs --otlp or "
                             "--records-file: take each client session's "
                             ".session/analytics and hand on each report "
                             "as received: one OTLP record, one "
                             "--records-file record. publish (given alone, "
                             "or true in --config): the relay's "
                             "--session-analytics reports ask each client "
                             "for its reports, and it PUBLISHes them; needs "
                             "--session-analytics. subscribe: the relay "
                             "SUBSCRIBEs to each client's. "
                             "publish-then-subscribe: publish, and the "
                             "relay SUBSCRIBEs to a client that has not "
                             "PUBLISHed two report intervals after the "
                             "request. Default: off")
    parser.add_argument("--collect-session-analytics-sets",
                        type=_metric_sets, default=None, metavar="LIST",
                        help="--collect-session-analytics: comma-separated "
                             "metric set types the relay's request asks "
                             "each client for. Default: every set a client "
                             "reports")
    parser.add_argument("--records-file", type=str, default=None,
                        metavar="PATH",
                        help="Write the relay's telemetry records to PATH "
                             "as JSON lines, one per record: an event per "
                             "session and request, the log lines, clients' "
                             "reports and each sample's metrics "
                             "(docs/dev/relay-records.md). Rotated past "
                             f"{RECORDS_FILE_BYTES >> 20} MB, "
                             f"{RECORDS_FILE_BACKUPS} kept; mode 0640. Off "
                             "by default.")
    parser.add_argument("--records-runner", default="process",
                        choices=("process", "inline"),
                        help="--records-file: write the file from a helper "
                             "process the relay starts and restarts, its "
                             "records dropped and counted when it falls "
                             "behind (process), or from a thread of the "
                             "relay (inline). Default: process")
    parser.add_argument("--cc-algo", type=str, default="bbr",
                        help="Congestion control (bbr | bbr1 | c4 | cubic | "
                             "dcubic | fast | newreno | prague). Default: "
                             "bbr")
    parser.add_argument("--cc-options", type=str, default=None,
                        metavar="OPTS",
                        help="Option string for the congestion controller, "
                             "e.g. Q0.02: bbr sends bursts of 20 ms of "
                             "pacing rate")
    parser.add_argument("--batching", action="store_true",
                        help="When pacing holds a connection back, send up "
                             "to 10 packets at once instead of one or two")
    parser.add_argument("--max-connections", type=int, default=4096,
                        help="Most connections held at once (aiopquic "
                             ">= 0.5.1). Default: 4096")
    parser.add_argument("--workers", type=int, default=1,
                        help="picoquic worker threads sharing the port, "
                             "each with its own connections (Linux, "
                             "aiopquic with workers=). Default: 1")
    parser.add_argument("--stream-ring-cap", type=int, default=1 << 20,
                        metavar="BYTES",
                        help="Per-stream send buffer, allocated whole for "
                             "each open stream; larger objects are written "
                             "in pieces. Default: 1 MiB")
    parser.add_argument("--max-inflight-bytes", type=int, default=512 << 10,
                        metavar="BYTES",
                        help="Per-stream send budget, below "
                             "--stream-ring-cap. Default: 512 KiB")
    parser.add_argument("--cache-bytes", type=int,
                        default=CACHE_BUDGET_BYTES, metavar="BYTES",
                        help="Object cache budget across all tracks, an "
                             "eighth of it per track; past it the least "
                             "recently used tracks lose their oldest groups, "
                             "each keeping its newest 10 s while others hold "
                             "more. While send lanes hold more than this, "
                             "those furthest behind fall back to 4 MiB "
                             "each, until they are under it. Default: "
                             "256 MiB")
    parser.add_argument("--max-namespaces-per-session", type=int,
                        default=MAX_NAMESPACES_PER_SESSION, metavar="N",
                        help="PUBLISH_NAMESPACE, SUBSCRIBE_NAMESPACE and "
                             "SUBSCRIBE_TRACKS requests one session may "
                             "hold; more are refused with EXCESSIVE_LOAD. "
                             f"Default: {MAX_NAMESPACES_PER_SESSION}")
    parser.add_argument("--max-subscriptions-per-session", type=int,
                        default=MAX_SUBSCRIPTIONS_PER_SESSION, metavar="N",
                        help="SUBSCRIBEs one session may hold; more are "
                             "refused with EXCESSIVE_LOAD. Default: "
                             f"{MAX_SUBSCRIPTIONS_PER_SESSION}")
    parser.add_argument("--idle-timeout", type=float, default=None,
                        metavar="SECONDS",
                        help="QUIC idle timeout the relay offers, seconds; a "
                             "connection uses the lower of both ends'. "
                             "Default: aiopquic's, 30")
    parser.add_argument("--guard", choices=GUARD_MODES, default="off",
                        help="Per-address limits on sessions and requests, "
                             "and the --access-file entries: observe logs "
                             "and counts what it would refuse, on refuses. "
                             "Default: off")
    parser.add_argument("--access-file", type=str, default=None,
                        metavar="PATH",
                        help="TOML allow and deny entries by address, "
                             "reread within 2 s of a change (needs "
                             "--guard)")
    parser.add_argument("--max-subscribers", type=int, default=0,
                        metavar="N",
                        help="Sessions the relay serves SUBSCRIBEs for; new "
                             "ones are refused with EXCESSIVE_LOAD. "
                             "Default: 0, no limit")
    parser.add_argument("--stream-scheduling", choices=SCHEDULING,
                        default=STREAM_SCHEDULING,
                        help="Order among data streams of one priority: "
                             "chain shares the band between tracks and "
                             "keeps each track's groups in order (fifo "
                             "where aiopquic has no stream chains), fifo "
                             "gives it to the oldest stream, round_robin "
                             "shares it between all streams. Default: chain")
    parser.add_argument("--debug", action="store_true",
                        help="Enable debug logging (= --log-level debug). "
                             "SIGUSR1 steps the level at runtime: INFO, "
                             "DEBUG, TRACE, INFO")
    add_fabric_node(parser, metric=DEFAULT_NODE_METRIC)
    parser.add_argument("--peer-port", type=int, default=None, metavar="N",
                        help="moq-fabric listen port, on --bind with "
                             "--cert and --key; 0 = do not listen. The "
                             "fabric is on with --peer or --peer-port. "
                             f"Default with the fabric on: {MOQ_FABRIC_PORT}")
    parser.add_argument("--peer-idle-timeout", type=float, default=None,
                        metavar="SECONDS",
                        help="QUIC idle timeout of the moq-fabric sessions, "
                             "seconds; a session uses the lower of both "
                             "ends', so a peer's loss is noticed within it. "
                             "Keep-alive: the lower of 1 s and a third of it. "
                             f"Default: {FABRIC_IDLE_S:g}")
    parser.add_argument("--fabric-local", action="append", default=[],
                        type=_namespace_arg, metavar="NS",
                        help="Keep namespace NS, and those under it, off the "
                             "moq-fabric: not announced or served to peers, "
                             "and no peer's announce routes them. "
                             "/-separated. Repeat for several.")
    add_auth(parser)
    add_client_auth(parser)
    add_client_cert(parser)
    add_logging(parser)
    add_help(parser)
    args = _parse_with_config(parser, argv)
    if (args.watchdog > 0 and args.client_ca and args.client_auth != "optional"
            and not args.client_cert):
        parser.error("--watchdog with --client-ca: give --client-cert and "
                     "--client-key for its probe, or --client-auth optional")
    if args.drain_timeout is None:
        args.drain_timeout = (DRAIN_TIMEOUT_S if args.goaway_uri
                              else DRAIN_TIMEOUT_NO_URI_S)
    return args


def _parse_with_config(parser, argv=None):
    """Parse `argv`, filling flags it does not give from --config. Keys
    naming no flag are skipped and listed in `config_ignored`."""
    args = parser.parse_args(argv)
    args.config_ignored = []
    if args.config is None:
        return args
    try:
        with open(args.config, "rb") as f:
            table = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as e:
        parser.error(f"--config {args.config}: {e}")
    given = _given_dests(parser, argv)
    for key, value in table.items():
        action = _config_action(parser, key)
        if action is None:
            args.config_ignored.append(key)
            continue
        try:
            value = _config_value(action, value)
        except (TypeError, ValueError, argparse.ArgumentTypeError) as e:
            parser.error(f"--config {args.config}: {key}: {e}")
        if action.dest not in given:
            setattr(args, action.dest, value)
    return args


# Retired --config keys: what replaced each, for the unknown-key WARNING.
_RETIRED_KEYS = {"lag-limit": "max-queue-age, in ms"}


def _log_config_ignored(args) -> None:
    """One WARNING per --config key that names no flag."""
    for key in args.config_ignored:
        now = _RETIRED_KEYS.get(key)
        hint = f" (now {now})" if now else ""
        logger.warning(f"RELAY: --config {args.config}: unknown key '{key}' "
                       f"ignored{hint}")


def _given_dests(parser, argv) -> set:
    """Dests the command line itself sets."""
    saved = [(a, a.default) for a in parser._actions]
    for a, _ in saved:
        a.default = argparse.SUPPRESS
    try:
        return set(vars(parser.parse_args(argv)))
    finally:
        for a, default in saved:
            a.default = default


def _config_action(parser, key):
    """The action a --config key names: a long flag, not --config or
    --help."""
    for a in parser._actions:
        if (f"--{key}" in a.option_strings and a.dest != "config"
                and not isinstance(a, argparse._HelpAction)):
            return a
    return None


def _config_value(action, value):
    """A TOML value as the action would store it."""
    if isinstance(action, (argparse._StoreTrueAction,
                           argparse._StoreFalseAction,
                           argparse._StoreConstAction)):
        if not isinstance(value, bool):
            raise TypeError(f"expected true or false, got {value!r}")
        return action.const if value else action.default
    if (isinstance(value, bool) and action.nargs == "?"
            and action.choices is not None):
        # A flag whose choice is optional: true is the flag given alone.
        return action.const if value else action.default
    if isinstance(action, argparse._AppendAction) or action.nargs in (
            "*", "+") or isinstance(action.nargs, int):
        if not isinstance(value, list):
            raise TypeError(f"expected a list, got {value!r}")
        return [_config_scalar(action, v) for v in value]
    return _config_scalar(action, value)


def _config_scalar(action, value):
    """One TOML scalar through the action's type and choices."""
    kind = action.type
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise TypeError(f"expected a {getattr(kind, '__name__', 'string')}, "
                        f"got {value!r}")
    if kind is int:
        if not isinstance(value, int):
            raise TypeError(f"expected an integer, got {value!r}")
    elif kind is float:
        if isinstance(value, str):
            raise TypeError(f"expected a number, got {value!r}")
        value = float(value)
    elif kind is None or kind is str:
        if not isinstance(value, str):
            raise TypeError(f"expected a string, got {value!r}")
    else:
        value = kind(str(value))
    if action.choices is not None and value not in action.choices:
        raise ValueError(f"{value!r} is not one of "
                         f"{', '.join(map(str, action.choices))}")
    return value


# SUBSCRIBE_TRACKS subscribers: (session, prefix_tuple, request_id).
_track_subs: list = []
# (id(session), request_id) -> a SUBSCRIBE_TRACKS's Range Filter
# parameters: TRACK_PROPERTY_FILTER selects the tracks offered, the rest
# filter their objects (§3.6.1).
_track_sub_filters: dict = {}
# (session, prefix, request_id) for SUBSCRIBE_NAMESPACE subscribers sent
# NAMESPACE / NAMESPACE_DONE: d18 on, and d16 when Subscribe Options ask.
_ns_subs: list = []
# d16 SUBSCRIBE_NAMESPACE Subscribe Options.
_SUBSCRIBE_OPTIONS_NAMESPACE = 0x01
_SUBSCRIBE_OPTIONS_BOTH = 0x02


def _prefix_covers(prefix, ns) -> bool:
    """§2.4 field-wise prefix match (empty prefix matches everything)."""
    return ns[:len(prefix)] == prefix


def _own_track(session, track) -> bool:
    """From d18 SUBSCRIBE_TRACKS excludes tracks published by the
    subscriber (d22 §3.6); d16 echoes them back."""
    if not session._profile.two_level_discovery:
        return False
    pending = track.pending_publish
    return (track.feeds_from(session)
            or (pending is not None and pending[0] is session))


def _track_sub_admits(session, request_id, track) -> bool:
    """The track passes the SUBSCRIBE_TRACKS's TRACK_PROPERTY_FILTERs."""
    params = _track_sub_filters.get((id(session), request_id))
    return not params or RangeFilters.from_params(params).for_track(
        track.properties) is not None


def _update_track_sub_filters(session, request_id, params) -> None:
    """A REQUEST_UPDATE to a SUBSCRIBE_TRACKS: its filters apply to the
    tracks offered from now on."""
    key = (id(session), request_id)
    if key in _track_sub_filters and any(p in RANGE_FILTERS for p in params):
        _track_sub_filters[key] = merge_range_filters(
            _track_sub_filters[key], params)


async def _offer_track(session, track, key, request_id=None):
    """§9.5: send a PUBLISH for a held/served track to a
    SUBSCRIBE_TRACKS subscriber; on PUBLISH_OK wire it into the fan-out
    with the Forward State and filter it chose, under the Range Filters
    of SUBSCRIBE_TRACKS `request_id`."""
    if not _session_live(session):
        _forget_session(session)
        return
    ns, name = key
    # The relay's Largest as it makes the offer: the reply's filter
    # resolves against it, as a SUBSCRIBE's does (§3.1.4).
    seen = track.largest
    if track.upstream is not None and (track.paused
                                       or track.key in _resuming):
        # As for a SUBSCRIBE: resume first, so the offer carries the
        # publisher's live Largest and the subscriber takes the fence.
        await _resume_for(track, SimpleNamespace(forward=1))
        # A superseding track is offered on its own.
        if track._closed or not _session_live(session):
            return
    asked = time.monotonic()
    pub_msg = session.publish(
        namespace=ns,
        track_name=(name.decode() if isinstance(name, bytes) else name),
        forward=1, largest=track.largest,
        track_properties=track.properties)
    fut = session._loop.create_future()
    session._pending_requests[pub_msg.request_id] = fut
    # A REQUEST_UPDATE read with the PUBLISH_OK runs before this task
    # resumes; it is held until the subscriber is attached.
    offer = (session, pub_msg.request_id)
    _offers_pending.add(offer)
    try:
        try:
            reply = await session._await_response(pub_msg.request_id)
        except MOQTRequestError as e:
            logger.info(f"RELAY: PUBLISH offer declined for {track_text(key)}: {e}")
            return
        forward = getattr(reply, 'forward', None)
        if forward is None:
            # §10.2.12: FORWARD omitted from PUBLISH_OK means 1.
            forward = (getattr(reply, 'parameters', None) or {}).get(
                ParamType.FORWARD, 1)
        window = _reply_window(session, reply, seen) or _UNFILTERED
        # Cached objects inside the subscriber's window go first.
        prio = getattr(reply, 'priority', None)
        if prio is None:
            prio = (getattr(reply, 'parameters', None) or {}).get(
                ParamType.SUBSCRIBER_PRIORITY)
        d = track.add_downstream(session, pub_msg.track_alias,
                                 pub_msg.request_id, forward=bool(forward),
                                 window=window,
                                 replay=track.largest is not None,
                                 priority=prio)
        d.asked_s = d.since - asked
        d.set_filters(_track_sub_filters.get((id(session), request_id), {}),
                      track.properties)
        session.register_request_cancel_handler(
            pub_msg.request_id,
            lambda rid, t=track, s=session: t.cancelled(s, rid))
    finally:
        _offers_pending.discard(offer)
    _answer_publish(track)
    _resume_paused(track)
    logger.info(f"RELAY: PUBLISH offer accepted for {track_text(key)} "
                f"alias={pub_msg.track_alias} forward={int(bool(forward))} "
                f"(fanout={len(track.downstream)})")


def _reply_window(session, reply, largest):
    """The filter window a PUBLISH_OK or REQUEST_UPDATE asks for against
    `largest`, None when it carries no filter: fields on a decoded
    PUBLISH_OK, a parameter on an update, a Location Filter from d20."""
    if getattr(reply, "filter_type", None) is not None:
        return _filter_window(reply.filter_type, reply.start_group,
                              reply.start_object, reply.end_group, largest)
    raw = (getattr(reply, "parameters", None) or {}).get(
        ParamType.SUBSCRIPTION_FILTER)
    if raw is None:
        return None
    if isinstance(raw, LocationFilter):
        return _location_window(raw, largest)
    return _filter_window(*MOQTMessage._decode_filter(
        raw, prof=session._profile), largest)


# id(session) -> datagram objects dropped for not fitting that session.
_dgram_drops: dict = {}


def _send_datagram(session, buf, alias, gid, oid) -> None:
    """Send one datagram object, or drop it silently when it exceeds the
    session's datagram limit (0 = no datagram TX): an object keeps its
    forwarding preference, never moving to a stream."""
    wire = buf.data
    limit = session.datagram_max_payload()
    if len(wire) <= limit:
        try:
            session.send_dgram_message(buf)
            return
        except (NotImplementedError, ValueError) as e:
            why = f"{len(wire)}B: {e}"
    else:
        why = f"{len(wire)}B > {limit}B"
    drops = _dgram_drops.get(id(session), 0) + 1
    _dgram_drops[id(session)] = drops
    if drops == 1:
        logger.warning(f"RELAY: dropping datagram objects that do not fit "
                       f"this session (alias={alias}, {why})")
    else:
        logger.log(TRACE, "RELAY: datagram object %s.%s alias=%s dropped (%s)",
                   gid, oid, alias, why)


# (id(session), request_id) -> objects collected from an upstream FETCH.
_fetch_sinks: dict = {}
# Keys of the sinks that hold End of Range markers too.
_fetch_marked: set = set()


class _Cut(NamedTuple):
    """An upstream FETCH that got no reply, ended without a FIN or marked
    objects as unknown: the spans it leaves unknown, and the (code,
    reason) to refuse with when nobody replied."""
    spans: list
    error: tuple


def _install_fetch_sink(pub) -> None:
    """One per-session fetch-object callback, demultiplexed by request
    id, so several upstream fetches can run at once."""
    if getattr(pub, "_relay_fetch_sink", False):
        return
    pub._relay_fetch_sink = True

    def _on(obj, size, ts, request_id):
        sink = _fetch_sinks.get((id(pub), request_id))
        if sink is not None:
            sink.append(obj)

    def _on_gap(marker, request_id):
        key = (id(pub), request_id)
        if key in _fetch_sinks:
            _fetch_sinks[key].append(marker)
            _fetch_marked.add(key)

    pub.on_fetch_object = _on
    pub.on_fetch_gap = _on_gap


# Relay-wide FETCH payload bytes by source, including tracks with no state.
_fetch_bytes = {"cache": 0, "upstream": 0}
# The same in objects, status objects aside, and cached objects replayed
# to joining subscribers: cache lookups satisfied and not.
_fetch_objects = {"cache": 0, "upstream": 0}
_replayed = 0
# Relay-wide FETCHes served, ended tracks and tracks with no state included.
_fetch_count = 0


def _counted_fetch(objs, track, source, upstream=(), arrivals=None):
    """FetchObjects for serve_fetch(); each payload is counted once the
    next is asked for, i.e. written with the FETCH not cancelled. The
    Locations in `upstream` count as upstream whatever `source`.
    `arrivals` maps Locations to their arrival time."""
    for gid, sgid, oid, payload, exts, prio, status in objs:
        payload = payload or b""
        yield FetchObject(group_id=gid, subgroup_id=sgid, object_id=oid,
                          publisher_priority=prio, extensions=exts,
                          payload=payload, status=status,
                          arrival=(None if arrivals is None
                                   else arrivals.get((gid, oid))))
        src = "upstream" if (gid, oid) in upstream else source
        _fetch_bytes[src] += len(payload)
        if not status:
            _fetch_objects[src] += 1
        if track is not None:
            track._fetch_bytes[src] += len(payload)


def _upstream_range(pub, msg):
    """pub.fetch() range arguments for `msg`: its location_filter to a
    d20+ source, that filter's d16-d18 form to an older one (None when
    that form cannot say it), else its d16-d18 fields."""
    location_filter = getattr(msg, "location_filter", None)
    if location_filter is None:
        return {"start_group": msg.start_group or 0,
                "start_object": msg.start_object or 0,
                "end_group": msg.end_group or 0,
                "end_object": msg.end_object or 0}
    if pub._profile.fetch_location_filter:
        return {"location_filter": location_filter}
    legacy = location_filter.fetch_range()
    if legacy is None or legacy[2] is None:
        return None
    return dict(zip(("start_group", "start_object", "end_group",
                     "end_object"), legacy))


async def _fetch_sessions(ns, track_name, fabric: bool):
    """_fetch_sources(), then with `fabric` a session to each node that
    originates the track in the fabric, opened when it is reached."""
    for pub in _fetch_sources(ns, track_name):
        yield pub
    if fabric and _fabric is not None:
        async for pub in _fabric.origin_sessions(ns, track_name):
            yield pub


def _from_fabric(session) -> bool:
    """`session` is another node's, over moq-fabric node channels: what
    it asks for is not asked of the fabric again."""
    return getattr(session, "fabric_node", None) is not None


async def _fetch_upstream(ns, track_name, msg, timeout=10.0, total=False,
                          fabric=False):
    """Ask the sources of the track in turn for the range `msg` asks, each
    for what those before it left out; with `fabric`, the nodes that
    originate it in the fabric last. Returns the FETCH_OK, the objects
    and None, or the _Cut while part is missing (the FETCH_OK None when
    nobody replied); (None, None, the last upstream refusal or None) when
    nobody serves it. `timeout` is each source's, or with `total` the
    budget of them all."""
    name = (track_name.decode() if isinstance(track_name, bytes)
            else track_name)
    ok = objs = cut = refusal = None
    deadline = time.monotonic() + timeout
    async for pub in _fetch_sessions(ns, track_name, fabric):
        if cut and total:
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                break
        if ok is None:
            up_ok, got, why = await _fetch_one(pub, ns, name, msg, timeout)
            if got is None:
                refusal = why or refusal
                continue
            ok, objs, cut = up_ok, got, why
        else:
            left = []
            for lo, hi in cut.spans:
                up_ok, got, why = await _fetch_one(
                    pub, ns, name, _span_request(lo, hi), timeout)
                if up_ok is None:
                    left.append((lo, hi))
                    continue
                objs += [o for o in got
                         if lo <= (o.group_id, o.object_id) <= hi]
                if why:
                    left += why.spans
                # Past this source's End its Largest falls short.
                at = _publisher_end(up_ok)
                if at is not None and (at < hi if hi[1] != U64_MAX
                                       else at[0] < hi[0]):
                    left.append((max(lo, _after(at)), hi))
            objs.sort(key=lambda o: (o.group_id, o.object_id))
            cut = cut._replace(spans=_joined_spans(left)) if left else None
        if cut is None:
            return ok, objs, None
    if cut is not None:
        return ok, objs, cut
    return None, None, refusal


async def _fetch_one(pub, ns, name, msg, timeout):
    """FETCH the range `msg` names from `pub`: its FETCH_OK, the objects
    and None, or a _Cut when they stop short; (None, [], a _Cut) without
    a reply; (None, None, its refusal or None). A FETCH still open after
    `timeout` is cancelled."""
    if _from_fabric(pub):
        timeout = min(timeout, PEER_FETCH_TIMEOUT_S)
    rng = _upstream_range(pub, msg)
    if rng is None:
        logger.info(f"RELAY: upstream FETCH {ns_text(ns)} track={name_text(name)}: "
                    f"{msg.location_filter} has no "
                    f"draft-{pub._profile.draft} form, source skipped")
        return None, None, (RequestErrorCode.NOT_SUPPORTED,
                            "range not supported by the publisher's draft")
    _install_fetch_sink(pub)
    req = pub.fetch(
        namespace=ns,
        track_name=name,
        group_order=msg.group_order or GroupOrder.ASCENDING,
        **rng,
    )
    key = (id(pub), req.request_id)
    _fetch_sinks[key] = []
    ok, error, mandatory, done, marked = None, None, False, False, False
    try:
        ok = await pub._await_response(req.request_id, timeout=timeout)
        mandatory = _mandatory(pub, _track_properties(pub, ok))
        if not mandatory:
            done = await pub.await_fetch_done(req.request_id, timeout=timeout)
    except asyncio.CancelledError:
        if _session_live(pub):
            pub.cancel_fetch(req.request_id)
        raise
    except MOQTRequestError as e:
        error = _upstream_refusal(e, pub._profile)
        if e.response is not None:
            logger.info(f"RELAY: upstream FETCH declined on {ns_text(ns)}: {e}")
            return None, None, error
    finally:
        objs = items = _fetch_sinks.pop(key, [])
        if key in _fetch_marked:
            _fetch_marked.discard(key)
            marked = True
            objs = [o for o in items if o.end_of_range is None]
    if mandatory:
        logger.info(f"RELAY: upstream FETCH {ns_text(ns)} track={name_text(name)} -> "
                    f"UNSUPPORTED_EXTENSION")
        _cancel_request(pub, req.request_id)
        return None, None, _MANDATORY_REFUSAL
    if not done or marked:
        late = (not done and _session_live(pub)
                and pub.cancel_fetch(req.request_id))
        _note_fetched(pub, req.request_id, objs, done)
        if ok is None:
            # Without its Track Properties nothing can be used.
            objs = items = []
            lo, hi = _fetch_range(msg, None)
            hi = hi or (U64_MAX, U64_MAX)
        else:
            error = ((RequestErrorCode.TIMEOUT, "upstream FETCH timed out")
                     if late else
                     (RequestErrorCode.INTERNAL_ERROR,
                      "objects unknown upstream" if done else
                      "upstream FETCH ended early"))
            lo, hi = _fetch_range(msg, _publisher_end(ok) or (
                ok.largest_group_id, U64_MAX))
        spans = _unfetched(items, lo, hi,
                           msg.group_order == GroupOrder.DESCENDING, done)
        if spans:
            logger.info(f"RELAY: upstream FETCH {ns_text(ns)} track={name_text(name)} {lo}..{hi} "
                        f"stopped after {len(objs)} object(s): {error[1]}")
            return ok, objs, _Cut(spans, error)
    _note_fetched(pub, req.request_id, objs, True)
    logger.info(f"RELAY: upstream FETCH {ns_text(ns)} track={name_text(name)} -> "
                f"{len(objs)} object(s) end_of_track="
                f"{getattr(ok, 'end_of_track', 0)}")
    return ok, objs, None


def _note_fetched(pub, request_id, objs, clean) -> None:
    """--otlp: the data of an upstream FETCH ended."""
    if _events is not None:
        _events.fetched(pub, request_id, len(objs),
                        sum(len(o.payload or b"") for o in objs), clean)


def _publisher_end(ok):
    """An upstream FETCH_OK's End Location, inclusive; None when it gives
    none or the pre-d20 whole-group form."""
    group = getattr(ok, "largest_group_id", None)
    obj = getattr(ok, "largest_object_id", None)
    if group is None or not obj:
        return None
    return (group, obj - 1)


def _fetch_range(msg, largest):
    """(start, end) Locations a FETCH asks for, both inclusive, the end at
    most `largest`: (group, 2^64-1) for a whole End Group below it, None
    for no End with nothing published. d16-d18 End is the last Object
    plus one, Object 0 the whole End Group."""
    if getattr(msg, "location_filter", None) is not None:
        return msg.location_filter.resolve(largest, fetch=True)
    start = (msg.start_group or 0, msg.start_object or 0)
    if msg.end_group is None:
        end = None
    elif not msg.end_object:
        end = (msg.end_group, U64_MAX)
    else:
        end = (msg.end_group, msg.end_object - 1)
    if largest is not None:
        end = largest if end is None else min(end, largest)
    return start, end


async def _on_fetch(session, msg):
    """FETCH (§10.12), until the subscriber cancels it (FETCH_CANCEL, its
    request stream terminated, or STOP_SENDING on its data stream): the
    upstream FETCH or the data stream write it waits on is then
    cancelled."""
    _tell_admission(session, "fetch_started")
    task = asyncio.current_task()
    handlers = getattr(session, "_request_cancel_handlers", None)
    if task is None or handlers is None:
        try:
            await _serve_fetch_request(session, msg)
        finally:
            _tell_admission(session, "fetch_done")
        return
    rid = msg.request_id
    gone = []

    def _cancelled(_rid):
        gone.append(_rid)
        task.cancel()
    session.register_request_cancel_handler(rid, _cancelled)
    try:
        await _serve_fetch_request(session, msg)
    except asyncio.CancelledError:
        if not gone or task.uncancel():
            raise
        logger.debug(f"RELAY: FETCH {rid} cancelled by the subscriber")
    finally:
        if handlers.get(rid) is _cancelled:
            del handlers[rid]
        _tell_admission(session, "fetch_done")


def _tell_admission(session, event: str) -> None:
    """Call the session's admission's `event`(session), if it has one."""
    note = getattr(getattr(getattr(session, "_session", None), "admission",
                           None), event, None)
    if note is not None:
        note(session)


async def _serve_fetch_request(session, msg):
    """FETCH (§10.12) served from the track's recent-object cache, or
    from the publisher when the range predates it. A joining FETCH is
    resolved against its subscription and served the same way."""
    global _fetch_count
    # A joining FETCH names no track: both come from its subscription.
    ns, track_name = _ns_tuple(msg.namespace), msg.track_name
    _watch_session(session, ns or None)
    joined = None
    if _is_joining(msg.fetch_type):
        # §10.12.2: namespace, track and End Location come from the
        # associated subscription, so the backfill is contiguous with it.
        found = _joined_subscription(session, msg.joining_request_id)
        if found is None:
            found = await _await_joined(session, msg.joining_request_id)
        if found is None:
            logger.info(f"RELAY: joining FETCH for unknown subscription "
                        f"{msg.joining_request_id}")
            session.fetch_error(
                request_id=msg.request_id,
                error_code=RequestErrorCode.INVALID_JOINING_REQUEST_ID,
                reason="no such subscription")
            return
        key, track, d = found
        anchor = d.joined_at
        if not d.forward or anchor is None:
            # §10.12.2: Forward State 1 required; with no Joining Location
            # the subscription covers the track from its start.
            logger.info(f"RELAY: joining FETCH {track_text(key)} has no anchor "
                        f"(forward={int(d.forward)})")
            session.fetch_error(
                request_id=msg.request_id,
                error_code=RequestErrorCode.INVALID_RANGE,
                reason="subscription has no largest object")
            return
        start_group = int(msg.joining_start or 0)
        if int(msg.fetch_type) == FETCH_RELATIVE_JOINING:
            start_group = max(0, anchor[0] - start_group)
        if d.fence is not None and start_group <= d.fence:
            start_group = d.fence + 1
            if start_group > anchor[0]:
                logger.info(f"RELAY: joining FETCH {track_text(key)} -> INVALID_RANGE "
                            f"(nothing since the resume after group "
                            f"{d.fence})")
                session.fetch_error(
                    request_id=msg.request_id,
                    error_code=RequestErrorCode.INVALID_RANGE,
                    reason="nothing published since the resume")
                return
        msg.start_group, msg.start_object = start_group, 0
        msg.end_group, msg.end_object = anchor[0], anchor[1] + 1
        joined = track, d
        ns, track_name = key
        logger.info(f"RELAY: joining FETCH {track_text(key)} groups {start_group}.."
                    f"{anchor[0]} (anchor {anchor})")
    track = _tracks.get((ns, track_name))
    if track is not None:
        await track.settle()
    largest = None if track is None else track.largest
    start, end = _fetch_range(msg, largest)
    # d16/d18 (d18 §10.12.3): End equal to Start is a range of no objects;
    # answered here for a track known to hold Start.
    empty = (joined is None and not session._profile.fetch_location_filter
             and bool(msg.end_object)
             and (msg.end_group, msg.end_object) == start
             and largest is not None and start <= largest)
    # d20+: the range resolved against the relay's Largest (§3.2) goes
    # upstream; with none known, the filter as sent.
    up_filter, up_msg = None, msg
    if session._profile.fetch_location_filter:
        up_filter = (msg.location_filter
                     or LocationFilter.none()).resolved_fetch(largest)
        up_msg = copy.copy(msg)
        up_msg.location_filter = up_filter
    # Unclamped: while paused, Largest is stale and the range may reach
    # past it into the pause's gap.
    asked = _fetch_range(msg, None)[1]
    live = track is not None and _track_live(track)
    gapped = live and track.crosses_gap(start, asked)
    have_cache = live and track.cache_covers(start) and not gapped
    objs = track.cached_range(start, end) if have_cache else []
    source = "cache"
    up_keys: set = set()
    unknown: list = []
    if objs:
        objs, up_keys, unknown = await _fill_gaps(track, objs, start, end)
    props = track.properties if track is not None else {}
    end_of_track = 0
    if objs and objs[-1][6] == ObjectStatus.END_OF_TRACK:
        end_of_track = 1
    if not objs and not empty:
        # Only recent objects are held, so a historical range comes from
        # the publisher — which is also the only path for a track this
        # relay has never subscribed to.
        if _from_fabric(session) or not _fabric_covers(ns, track_name):
            got = await _fetch_upstream(ns, track_name, up_msg)
        else:
            got = await _fetch_upstream(ns, track_name, up_msg, fabric=True)
        up_ok, upstream, refusal = got
        if upstream is not None and refusal:
            unknown, refusal = refusal
            if up_ok is None:
                upstream = None
        if (not upstream and track is not None and _track_live(track)
                and track.cache_covers(start)
                and (not track.paused
                     or (asked is not None and track.holds_through(asked)))):
            # Cached while upstream was asked. Paused, only a range held
            # to its requested End: short, the rest would read as
            # non-existent (§3.2.2).
            objs = track.cached_range(start, end)
            if objs and not gapped:
                unknown = track.cache_holes(start, end, objs)
        if objs:
            end_of_track = int(objs[-1][6] == ObjectStatus.END_OF_TRACK)
        elif upstream is None and refusal is not None:
            code, reason = refusal
            logger.info(f"RELAY: FETCH {ns_text(ns)} track={name_text(track_name)} "
                        f"-> {code.name} (upstream: {reason})")
            session.fetch_error(request_id=msg.request_id, error_code=code,
                                reason=reason)
            return
        elif upstream is None:
            code, reason = (
                (RequestErrorCode.NOT_SUPPORTED,
                 "no FETCH of a moq-fabric track beyond the relay's cache")
                if _fabric_covers(ns, track_name) else
                (RequestErrorCode.DOES_NOT_EXIST, "track does not exist"))
            logger.info(f"RELAY: FETCH {ns_text(ns)} track={name_text(track_name)} "
                        f"-> {code.name}")
            session.fetch_error(request_id=msg.request_id, error_code=code,
                                reason=reason)
            return
        else:
            objs = _fetch_rows(upstream)
            if up_filter is not None:
                # §3.3.1: nothing outside the requested range; an
                # open-ended one ends at the source's End (its Largest).
                lo, hi = up_filter.resolve(_publisher_end(up_ok), fetch=True)
                objs = [o for o in objs if lo <= (o[0], o[2])
                        and (hi is None or (o[0], o[2]) <= hi)]
            up_keys = {(o[0], o[2]) for o in objs}
            if unknown and live:
                objs, unknown = _with_held(track, objs, unknown, start, end)
            elif gapped and track.cache_covers(start):
                objs = _merged(objs, track.cached_range(start, end))
            end_of_track = int(getattr(up_ok, 'end_of_track', 0) or 0)
            props = dict(getattr(up_ok, "track_extensions", None) or {})
            source = "upstream"
    _fetch_count += 1
    if track is not None:
        track._fetches += 1
    if track_name == CATALOG_TRACK:
        for o in objs:
            if o[2] == 0:
                _note_catalog(ns, o[3])
    order = msg.group_order or GroupOrder.ASCENDING
    # FETCH_OK End Location (d22 §9.12): the requested End, at most
    # Largest; a whole End Group ends at its last Object. From upstream,
    # the publisher's End, which counts what a FETCH stream cannot carry
    # (a trailing End of Group), at most the requested End and never
    # before the last Object served; with none served, the publisher's.
    # Never before the end of what is unknown.
    # fetch_ok() takes End as the last Object plus one at every draft.
    last = (objs[-1][0], objs[-1][2]) if objs else None
    end_loc = None
    unknown = _clipped(unknown, start, end)
    if objs:
        end_loc = last
        if source == "cache" and end is not None:
            end_loc = (end if end[1] != U64_MAX
                       else track.group_end(end[0], start))
        elif source == "upstream":
            pub = _publisher_end(up_ok)
            if pub is not None:
                end_loc = max(last, pub if end is None else min(pub, end))
    if unknown:
        end_loc = max(end_loc or start, *(hi for _, hi in unknown))
    if end_loc is not None:
        whole = (end_loc[1] == U64_MAX
                 and not session._profile.fetch_location_filter)
        end_next = (end_loc[0], 0 if whole else end_loc[1] + 1)
    elif empty:
        end_next = start
    else:
        end_next = (up_ok.largest_group_id, up_ok.largest_object_id)
        if not end_next[1] and session._profile.fetch_location_filter:
            # A d20+ End is inclusive: no whole-group form.
            end_next = (end_next[0], 1)
    session.fetch_ok(request_id=msg.request_id,
                     end_of_track=end_of_track,
                     largest_group_id=end_next[0],
                     largest_object_id=end_next[1],
                     group_order=int(order), track_extensions=props)
    # Range Filters drop objects, never the FETCH_OK End (§3.2.2).
    objs = _filtered(objs, RangeFilters.from_params(msg.parameters))
    if int(order) == int(GroupOrder.DESCENDING):
        objs = sorted(objs, key=lambda o: (-o[0], o[2]))
    prio = getattr(msg, 'subscriber_priority', None)
    prio = 128 if prio is None else prio
    holder = ('fetch', msg.request_id)
    pub = objs[0][5] if objs else None
    place = None if joined is None else _fill_place(
        joined[0], joined[1], int(order), (msg.start_group, 0),
        (msg.end_group, 0), joined[0].largest, pub, prio, holder)
    hold = None
    if place is None:
        band = partial(_stream_band, session, pub, prio, fetch=True)
        hold = getattr(session, 'hold_subscriber_priority', None)
        if hold is not None:
            hold(holder, prio,
                 partial(_reband_fetch, session, msg.request_id, band),
                 fetch=True)
    else:
        # §5.1.2 rules 3 and 4, as a fill's: d18 leaves this order open.
        band = place.band
        _keep_place(joined[1], msg.request_id, place)
    served = _counted_fetch(objs, track, source, up_keys,
                            track.arrivals(start, end) if place is not None
                            and place.watched and track is not None
                            else None)
    if unknown:
        served = _marked(served, unknown, order, session._profile,
                         (start, end_loc))
    try:
        await session.serve_fetch(
            msg.request_id, served, group_order=int(order),
            stream_priority=band(), place=place)
    finally:
        if hold is not None:
            hold(holder, None, fetch=True)
        if place is not None:
            place.served()
    n_up = sum((o[0], o[2]) in up_keys for o in objs) if up_keys else 0
    size = sum(len(o[3] or b"") for o in objs)
    if _events is not None:
        _events.fetched(session, msg.request_id, sum(
            o[6] in (None, ObjectStatus.NORMAL) for o in objs), size)
    logger.info(f"RELAY: FETCH {ns_text(ns)} track={name_text(track_name)} served "
                f"{len(objs)} object(s) {start}..{last}: {len(objs) - n_up} "
                f"from cache, {n_up} upstream, {size} B{_cut_note(unknown)}")


async def _on_subscribe_namespace(session, msg):
    """Namespace discovery (§9.4). d18 answers NAMESPACE per namespace
    under the prefix — the subscriber then asks each one for its tracks
    with SUBSCRIBE_TRACKS. d16 sends NAMESPACE, a PUBLISH per matching
    track, or both, as its Subscribe Options ask."""
    if _namespaces_full(session, msg):
        return
    prefix = _ns_tuple(msg.namespace_prefix)
    _watch_session(session, prefix)
    session.subscribe_namespace_ok(
        msg, stream_id=session._bidi_streams.get(msg.request_id))

    def _drop(rid, s=session, r=msg.request_id):
        _ns_offered.difference_update(
            [k for k in _ns_offered if k[0] is s and k[1] == r])
        held = len(_ns_subs) + len(_track_subs)
        _ns_subs[:] = [e for e in _ns_subs
                       if not (e[0] is s and e[2] == r)]
        _track_subs[:] = [e for e in _track_subs
                          if not (e[0] is s and e[2] == r)]
        if len(_ns_subs) + len(_track_subs) < held:
            _release(_ns_held, s)
    session.register_request_cancel_handler(msg.request_id, _drop)
    # Every path below holds the request in _ns_subs or _track_subs.
    _ns_held[id(session)] += 1

    if session._profile.two_level_discovery:
        _ns_subs.append((session, prefix, msg.request_id))
        for ns in _known_namespaces(prefix):
            _offer_namespace(session, msg.request_id, prefix, ns)
        logger.info(f"RELAY: subscribe-namespace prefix={ns_text(prefix)} "
                    f"(d18 discovery, subs={len(_ns_subs)})")
        return

    options = msg.subscribe_options
    if options in (_SUBSCRIBE_OPTIONS_NAMESPACE, _SUBSCRIBE_OPTIONS_BOTH):
        _ns_subs.append((session, prefix, msg.request_id))
        for ns in _known_namespaces(prefix):
            _offer_namespace(session, msg.request_id, prefix, ns)
        if options == _SUBSCRIBE_OPTIONS_NAMESPACE:
            logger.info(f"RELAY: subscribe-namespace prefix={ns_text(prefix)} "
                        f"(d16 NAMESPACE, subs={len(_ns_subs)})")
            return

    _track_subs.append((session, prefix, msg.request_id))
    logger.info(f"RELAY: subscribe-namespace prefix={ns_text(prefix)} "
                f"(publish fan-out, subs={len(_track_subs)})")
    for key, track in list(_tracks.items()):
        if _prefix_covers(prefix, key[0]) and (
                track.pending_publish or track.upstream):
            asyncio.create_task(_caused(_offer_track(session, track, key)))
    if _fabric is not None:
        for key in _fabric.track_keys(prefix):
            _spawn(_offer_from_fabric(key, session))


def _known_namespaces(prefix) -> list:
    """Namespaces the relay can serve under `prefix`: announced ones
    plus any track it already relays."""
    out, seen = [], set()
    fabric = _fabric.namespaces() if _fabric is not None else []
    for ns in list(_announced) + [key[0] for key in _tracks] + fabric:
        if ns in seen or not _prefix_covers(prefix, ns):
            continue
        seen.add(ns)
        out.append(ns)
    return out


# (session, SUBSCRIBE_NAMESPACE request id, namespace) told NAMESPACE and
# not NAMESPACE_DONE since.
_ns_offered: set = set()


def _offer_namespace(session, request_id, prefix, ns) -> None:
    """One NAMESPACE reply on the SUBSCRIBE_NAMESPACE request stream:
    the suffix under the subscribed prefix (§10.8), once while the
    namespace stays (d22 §4.2: as the set changes)."""
    key = (session, request_id, ns)
    if key in _ns_offered:
        return
    try:
        session.namespace(ns[len(prefix):], request_id=request_id)
        _ns_offered.add(key)
        if _events is not None:
            _events.count(session, request_id, "namespace_msgs")
    except Exception:
        logger.debug("RELAY: NAMESPACE offer failed", exc_info=True)


def _announce_namespace(ns) -> None:
    """Tell NAMESPACE subscribers about a namespace that just appeared."""
    for session, prefix, rid in list(_ns_subs):
        if _prefix_covers(prefix, ns) and _session_live(session):
            _offer_namespace(session, rid, prefix, ns)


def _retract_namespace(ns) -> None:
    """Tell prefix subscribers a namespace has gone (§10.8): NAMESPACE_DONE.

    The counterpart to _announce_namespace: an observer that was told a
    namespace exists otherwise goes on believing it after the last
    publisher withdraws or its session closes.
    """
    for session, prefix, rid in list(_ns_subs):
        key = (session, rid, ns)
        if key not in _ns_offered:
            continue
        _ns_offered.discard(key)
        if _session_live(session):
            try:
                session.namespace_done(ns[len(prefix):], request_id=rid)
                if _events is not None:
                    _events.count(session, rid, "namespace_done_msgs")
            except Exception:
                logger.debug("RELAY: NAMESPACE_DONE failed", exc_info=True)


async def _on_subscribe_tracks(session, msg):
    """§9.5: a SUBSCRIBE_TRACKS subscriber gets a PUBLISH for every
    matching track, present and future."""
    if _namespaces_full(session, msg):
        return
    prefix = _ns_tuple(msg.namespace_prefix)
    _watch_session(session, prefix)
    session.subscribe_tracks_ok(msg)

    def _drop(rid, s=session, r=msg.request_id):
        held = len(_track_subs)
        _track_subs[:] = [e for e in _track_subs
                          if not (e[0] is s and e[2] == r)]
        if len(_track_subs) < held:
            _release(_ns_held, s)
        _track_sub_filters.pop((id(s), r), None)
    _track_subs.append((session, prefix, msg.request_id))
    _ns_held[id(session)] += 1
    filters = merge_range_filters({}, msg.parameters or {})
    if filters:
        _track_sub_filters[(id(session), msg.request_id)] = filters
    session.register_request_cancel_handler(msg.request_id, _drop)
    logger.info(f"RELAY: subscribe-tracks prefix={ns_text(prefix)} "
                f"(subs={len(_track_subs)})")
    for key, track in list(_tracks.items()):
        if _prefix_covers(prefix, key[0]) and (
                track.pending_publish or track.upstream):
            if _own_track(session, track):
                logger.info(f"RELAY: {track_text(key)} is the subscriber's own track, "
                            f"not offered to subscribe-tracks request "
                            f"{msg.request_id}")
                continue
            if not _track_sub_admits(session, msg.request_id, track):
                logger.info(f"RELAY: {track_text(key)} filtered out of subscribe-tracks "
                            f"request {msg.request_id}")
                continue
            asyncio.create_task(_caused(
                _offer_track(session, track, key, msg.request_id)))
    if _fabric is not None:
        for key in _fabric.track_keys(prefix):
            _spawn(_offer_from_fabric(key, session, msg.request_id))


async def _on_track_status(session, msg):
    """§10.14: answer TRACK_STATUS from the relay's own table —
    TRACK_STATUS_OK (REQUEST_OK) for a served track, DOES_NOT_EXIST
    otherwise. The reply rides the request's stream at d18."""
    ns = _ns_tuple(msg.track_namespace)
    _watch_session(session, ns)
    track = _tracks.get((ns, msg.track_name))
    if ((track is None or not _track_live(track))
            and not _from_fabric(session)
            and _fabric_covers(ns, msg.track_name)):
        reply = await _fabric.track_status(ns, msg.track_name)
        if reply is not None:
            _relay_track_status(session, msg, reply)
            return
    if track is None or not _track_live(track):
        logger.info(f"RELAY: track-status {ns_text(ns)} track={name_text(msg.track_name)} "
                    f"-> DOES_NOT_EXIST")
        err = RequestError(
            request_id=msg.request_id,
            error_code=request_error_code(RequestErrorCode.DOES_NOT_EXIST,
                                          session._profile),
            retry_interval=0,
            reason="track not served here",
        )
        session._send_reply(msg.request_id, err, fin=True)
        return
    largest = track.largest
    params = ({} if largest is None
              else _largest_object_param(session, largest))
    logger.info(f"RELAY: track-status {ns_text(ns)} track={name_text(msg.track_name)} "
                f"-> OK largest={largest}")
    ok = RequestOk(request_id=msg.request_id, parameters=params,
                   track_properties=track.properties)
    session._send_reply(msg.request_id, ok, fin=True)


def _relay_track_status(session, msg, reply) -> None:
    """Answer TRACK_STATUS with a fabric origin's REQUEST_OK, or the
    MOQTRequestError it refused with."""
    ns = _ns_tuple(msg.track_namespace)
    if isinstance(reply, MOQTRequestError):
        code, reason = _upstream_refusal(reply, reply.profile)
        logger.info(f"RELAY: track-status {ns_text(ns)} track={name_text(msg.track_name)} "
                    f"-> {code.name} (origin node: {reason})")
        session._send_reply(msg.request_id, RequestError(
            request_id=msg.request_id,
            error_code=request_error_code(code, session._profile),
            retry_interval=0, reason=reason), fin=True)
        return
    largest = _update_largest(reply)
    params = ({} if largest is None
              else _largest_object_param(session, largest))
    logger.info(f"RELAY: track-status {ns_text(ns)} track={name_text(msg.track_name)} "
                f"-> OK largest={largest} (origin node)")
    session._send_reply(msg.request_id, RequestOk(
        request_id=msg.request_id, parameters=params,
        track_properties=dict(getattr(reply, "track_properties", None)
                              or {})), fin=True)


def _answered(handler):
    """Every request gets a terminal reply. A handler that raises would
    otherwise kill the control task and leave the request stream open
    with no answer, and the peer waits out its whole timeout — the shape
    of most conformance failures this relay has had."""
    async def _wrapped(session, msg):
        try:
            await handler(session, msg)
        except Exception:
            logger.exception(f"RELAY: {type(msg).__name__} handler failed")
            request_id = getattr(msg, "request_id", None)
            if request_id is None:
                return
            try:
                session._send_reply(request_id, RequestError(
                    request_id=request_id,
                    error_code=int(RequestErrorCode.INTERNAL_ERROR),
                    retry_interval=0,
                    reason="relay error"), fin=True)
            except Exception:
                logger.debug("RELAY: error reply failed", exc_info=True)
    _wrapped.__name__ = getattr(handler, "__name__", "handler")
    return _wrapped if _events is None else _events.handling(_wrapped)


def _peer_request(handler):
    """Another node's FETCH or TRACK_STATUS of a --fabric-local namespace
    is answered DOES_NOT_EXIST."""
    async def _wrapped(session, msg):
        ns = _ns_tuple(getattr(msg, "namespace", None)
                       or getattr(msg, "track_namespace", None) or ())
        if not _fabric_excluded(ns):
            await handler(session, msg)
            return
        logger.info(f"RELAY: {type(msg).__name__} {ns_text(ns)} "
                    f"track={name_text(msg.track_name)} from a fabric node "
                    f"-> DOES_NOT_EXIST (fabric-local)")
        session._send_reply(msg.request_id, RequestError(
            request_id=msg.request_id,
            error_code=request_error_code(RequestErrorCode.DOES_NOT_EXIST,
                                          session._profile),
            retry_interval=0, reason="track not served here"), fin=True)
    _wrapped.__name__ = getattr(handler, "__name__", "handler")
    return _wrapped


# --session-analytics without --otlp: the relay's reporter id for this run.
_reporter_id: str | None = None


def _analytics_name(port: int) -> str:
    """The relay's instance name, as its --otlp reports give it."""
    if _events is not None:
        return _events.name
    from aiomoqt.utils.otlp import resource_attributes
    found = resource_attributes({"service.instance.id": None,
                                 "host.name": socket.gethostname()})
    return str(found["service.instance.id"] or f"{found['host.name']}:{port}")


def _analytics_reporter_id(port: int) -> str:
    """The reporter id of the relay's --otlp reports; without them, one
    made the same way, from the instance name, once a run."""
    global _reporter_id
    from aiomoqt.tools.relay_events import reporter_id
    if _events is not None:
        reports = _events.reports
        return (reports.reporter_id if reports is not None
                else reporter_id(_events.name, _events.boot_id[:8]))
    if _reporter_id is None:
        _reporter_id = reporter_id(_analytics_name(port),
                                   secrets.token_hex(4))
    return _reporter_id


def _analytics_session_number(session) -> str:
    """A session's N in its --session-analytics set ids: random, kept
    while the session lasts, so that it tells nothing of the relay's
    other sessions."""
    _watch_session(session)
    info = _sessions[id(session)]
    n = info.get("view_n")
    if n is None:
        n = info["view_n"] = secrets.token_hex(4)
    return n


class _RelayServer(MOQTServer):
    """Gives each session a SESSION_UID, before its SETUP goes out."""

    def _adopt(self, session):
        session.session_uid = secrets.randbits(64)
        if _events is not None:
            _events.attach(session,
                           local=_addr_text(self.host or "::", self.port))
        if _draining is not None and _draining.redirect:
            _draining.arrived(session)
        return super()._adopt(session)


def _build_server(bind, port, cert, key, use_quic, draft, admission=None,
                  **transport):
    """Construct a MOQTServer with the relay's control-plane handlers.
    `transport` passes MOQTServer transport settings through."""
    server = _RelayServer(
        host=bind, port=port,
        certificate=cert, private_key=key,
        path="/",
        use_quic=use_quic,
        supported_drafts=draft,
        quiet_peers=(WATCHDOG_IMPL,),
        max_filter_ranges=MAX_FILTER_RANGES,
        admission=admission,
        **transport,
    )
    server.stream_scheduling = STREAM_SCHEDULING
    # Downstream tables are per session: one subscription to a track each.
    server._concurrent_subscribes = False
    if getattr(admission, "counts", None) is _session_counts:
        _watch_counts(admission)
    if _session_analytics:
        # Loaded now: a first subscriber's import would hold the loop.
        from aiomoqt.session_analytics import SessionAnalytics
        from aiomoqt.tools.relay_events import display_name
        serve = server.session_analytics = SessionAnalytics(
            sets=_session_view_sets,
            full=_session_analytics_sets == "full",
            interval=_session_analytics_interval_s,
            datagrams=_session_analytics_delivery == "datagram",
            reporter_id=_analytics_reporter_id(port), relay=True,
            session_number=_analytics_session_number,
            display_name=display_name(_analytics_name(port)))
        serve.scale, serve.floor, serve.minimal = SESSION_REPORTS_AT[
            _analytics_level]
        _analytics_serves[:] = [r for r in _analytics_serves
                                if r() is not None]
        _analytics_serves.append(weakref.ref(serve))
    if _client_reports is not None:
        server.register_session_handler(
            partial(_collect_reports, _client_reports))
        server.session_analytics_collector = _client_reports
    server.register_handler(
        MOQTMessageType.PUBLISH_NAMESPACE, _answered(_on_publish_namespace))
    server.register_handler(
        MOQTMessageType.PUBLISH_NAMESPACE_DONE, _on_publish_namespace_done)
    server.register_handler(
        MOQTMessageType.SUBSCRIBE, _answered(_on_subscribe))
    # Same code point as d16+ REQUEST_UPDATE.
    server.register_handler(
        MOQTMessageType.SUBSCRIBE_UPDATE, _answered(_on_request_update))
    server.register_handler(
        MOQTMessageType.PUBLISH, _answered(_on_publish))
    server.register_handler(
        MOQTMessageType.PUBLISH_DONE, _on_publish_done)
    server.register_handler(
        MOQTMessageType.TRACK_STATUS, _answered(_on_track_status))
    server.register_handler(
        MOQTMessageType.SUBSCRIBE_NAMESPACE, _answered(_on_subscribe_namespace))
    server.register_handler(
        MOQTMessageType.FETCH, _answered(_on_fetch))
    server.register_handler(
        D18MessageType.SUBSCRIBE_TRACKS, _answered(_on_subscribe_tracks))
    return server


def _collect_reports(reports, session) -> None:
    """--collect-session-analytics: ask a client session that has set up
    for its reports, until it closes. The watchdog's sessions are not
    asked."""
    sid = None if _events is None else _events.session_id(session)
    if sid is not None and reports.attach(session, sid, session.session_uid):
        session._moqt_session_closed.add_done_callback(
            lambda _closed: reports.detach(session))


def _request_reports(session) -> None:
    """With --session-analytics, the relay's reports to `session` ask for
    the client's from now on. In subscribe mode not before the client takes
    the SUBSCRIBE or PUBLISHes: a request without connectionURI asks for a
    PUBLISH."""
    if _session_analytics:
        session.report_request = _report_request()


def _report_request() -> dict:
    """The relay's `reportRequest` at the analytics level: the
    --collect-session-analytics-sets every --session-analytics-interval."""
    sets = _collect_sets
    if sets is None:
        from aiomoqt.media.analytics import CLIENT_SETS as sets
    slower = COLLECT_SLOWER if _analytics_level else 1
    return {"metricSets": list(sets),
            "reportInterval": round(_session_analytics_interval_s * 1000
                                    * slower)}


def _metric_sets(text: str) -> tuple:
    """--collect-session-analytics-sets: a comma-separated list of
    metric set types."""
    from aiomoqt.media.analytics import parse_sets
    try:
        return parse_sets(text)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e))


class _AnalyticsGuard:
    """Steps the analytics level from `lag`'s samples (a LoopLag) and the
    other health inputs from inputs(), {name: value or None}, calling
    apply(level) on each change. Nothing steps before a window of lag
    samples is in."""

    def __init__(self, lag: Any, apply, clock=time.monotonic,
                 inputs=None) -> None:
        self.lag = lag
        self.apply = apply
        self.clock = clock
        self.inputs = inputs
        self.level = 0
        # Inputs at or over their high mark at the last tick.
        self.trips: list[str] = []
        self._stepped = -math.inf
        # Since when every input has been low; None while one is not.
        self._low_since: float | None = None

    def p99_ms(self) -> float | None:
        """The lag's p99 over the last ANALYTICS_WINDOW_S, None until that
        many samples are in."""
        n = max(1, round(ANALYTICS_WINDOW_S / self.lag.interval))
        samples = self.lag.samples
        if len(samples) < n:
            return None
        p99 = relay_status.percentile(
            itertools.islice(reversed(samples), n), 99)
        return p99 * 1000

    def tick(self) -> None:
        # Read every tick: windowed inputs fill during the warm-up.
        others = self.inputs() if self.inputs is not None else {}
        p99 = self.p99_ms()
        if p99 is None:
            return
        values = {"loop_lag": p99, **others}
        known = {k: v for k, v in values.items() if v is not None}
        self.trips = [k for k, v in known.items()
                      if v >= ANALYTICS_MARKS[k][0]]
        now = self.clock()
        if any(v >= ANALYTICS_MARKS[k][1] for k, v in known.items()):
            self._low_since = None
        elif self._low_since is None:
            self._low_since = now
        if now - self._stepped < ANALYTICS_STEP_S:
            return
        if self.trips and self.level < ANALYTICS_TOP_LEVEL:
            self._step(self.level + 1, now, known, self.trips)
        elif (self.level and self._low_since is not None
              and now - self._low_since >= ANALYTICS_RECOVER_S):
            self._step(self.level - 1, now, known, list(known))
            # Each further step back needs its own low spell.
            self._low_since = now

    def _step(self, level: int, now: float, values: dict,
              shown: list) -> None:
        """Steps to `level`, logging the `shown` inputs' values."""
        self.level = level
        self._stepped = now
        logger.info(f"RELAY: analytics level {level}, " + ", ".join(
            _HEALTH_LABELS[k].format(values[k]) for k in shown))
        self.apply(level)

    async def run(self) -> None:
        while True:
            await asyncio.sleep(ANALYTICS_GUARD_TICK_S)
            try:
                self.tick()
            except Exception:
                logger.warning("RELAY: analytics guard failed", exc_info=True)


def _set_analytics_level(level: int) -> None:
    """Apply analytics level `level` to session reports, the collection of
    clients' reports and --otlp Metric Reports."""
    global _analytics_level
    was, _analytics_level = _analytics_level, level
    for ref in _analytics_serves:
        serve = ref()
        if serve is not None:
            serve.scale, serve.floor, serve.minimal = SESSION_REPORTS_AT[level]
    if _events is not None:
        _events.level = level
    reports = _client_reports
    if reports is None:
        return
    if _session_analytics and bool(was) != bool(level):
        asked = _report_request()
        for session in list(reports.sessions):
            # Not one withdrawn ({}) or not yet asked.
            if session.report_request:
                session.report_request = asked
    reports.set_forward(0 if level >= COLLECT_PAUSE_LEVEL else 1)


def _relay_sampler() -> RelaySampler:
    """The relay's telemetry sampler."""
    global _sampler
    if _sampler is None:
        _sampler = RelaySampler(sys.modules[__name__])
    return _sampler


def _live_sample():
    """The latest sample while the sampler runs, else None: the caller
    reads the relay itself."""
    return None if _sampler is None else _sampler.live()


def _sample_ms(sample, now_ms: int) -> int:
    """A metric set's timestamp for members read from `sample`: its wall
    time in ms, never after `now_ms`."""
    return min(now_ms, int(sample.wall * 1000))


class _RelayHealth:
    """The guard's inputs besides loop lag, relay-wide, each over the last
    ANALYTICS_WINDOW_S of calls, from the health record of `sample()`, the
    relay's current sample by default; None where unknown."""

    def __init__(self, sample=None) -> None:
        self.sample = sample
        n = round(ANALYTICS_WINDOW_S / ANALYTICS_GUARD_TICK_S) + 1
        window = relay_status.RatioWindow
        self.main_cpu, self.host_cpu, self.send_late = (
            window(n), window(n), window(n))
        self.dropped, self.shed = window(n), window(n)

    def __call__(self) -> dict:
        h = (self.sample() if self.sample is not None
             else _relay_sampler().current(full=False)).health
        self.main_cpu.add(h.thread_cpu, h.t)
        if h.host_busy is not None:
            self.host_cpu.add(h.host_busy, h.host_total)
        if h.late_checks is not None:
            self.send_late.add(h.late_us / 1000, h.late_checks)
        out = {"main_cpu": self.main_cpu.ratio(),
               "host_cpu": self.host_cpu.ratio(),
               "send_late": self.send_late.ratio(),
               "dropped": None, "shed": None, "stalled": None}
        if h.objects_sent is not None:
            self.dropped.add(h.objects_dropped,
                             h.objects_sent + h.objects_dropped)
            self.shed.add(h.bytes_shed, h.bytes_delivered + h.bytes_shed)
            out.update(dropped=self.dropped.ratio(), shed=self.shed.ratio(),
                       stalled=h.stalled)
        return out


def _start_loop_lag() -> None:
    """Start the loop-lag timer, once."""
    global _loop_lag
    if _loop_lag is None:
        _loop_lag = relay_status.LoopLag()
        _background.add(asyncio.create_task(_loop_lag.run()))


def _start_analytics_guard() -> None:
    """Start the loop-lag timer and the guard that reads it."""
    global _analytics_guard
    _start_loop_lag()
    _analytics_guard = _AnalyticsGuard(_loop_lag, _set_analytics_level,
                                       inputs=_RelayHealth())
    _background.add(asyncio.create_task(_analytics_guard.run()))


# Tasks kept alive for the life of the process.
_background: set = set()
_probe_seq = itertools.count()


class _ProbeTrack(PublishedTrack):
    """One object, for the watchdog's round trip."""

    async def generate(self, session, track_alias):
        sid = await session.open_uni_stream()
        hdr = SubgroupHeader(
            track_alias=track_alias, group_id=0, subgroup_id=0,
            publisher_priority=128, extensions_present=True,
            prof=session._profile)
        session.stream_write(sid, hdr.serialize().data)
        buf = hdr.next_object(payload=b"watchdog", extensions=None,
                              object_id=0)
        session.stream_write(sid, buf.data, end_stream=True)
        self._largest = (0, 0)


async def _self_probe(host, port, use_quic, draft, timeout,
                      full=True, client_cert=None, client_key=None) -> bool:
    """Complete SETUP on one loopback session or, `full`, relay one object
    from a publisher session to a subscriber session under a namespace of
    the probe's own. Sessions present `client_cert` when given."""
    ns = f"aiomoqt-watchdog/{os.getpid()}-{next(_probe_seq)}"
    impl = f"{WATCHDOG_IMPL}{AIOMOQT_VERSION}"
    got = asyncio.get_running_loop().create_future()

    def _on_object(*_):
        if not got.done():
            got.set_result(True)

    async def _round_trip():
        async with contextlib.AsyncExitStack() as stack:
            sessions = []
            for _ in range(2 if full else 1):
                client = MOQTClient(host, port, path="/", use_quic=use_quic,
                                    verify_tls=False, supported_drafts=draft,
                                    implementation=impl,
                                    auth=auth_from_args(argparse.Namespace()),
                                    client_cert=client_cert,
                                    client_key=client_key)
                s = await stack.enter_async_context(client.connect())
                await s.client_session_init()
                sessions.append(s)
            if not full:
                return
            pub, sub = sessions
            _ProbeTrack(pub, ns, "probe").attach()
            await pub.publish_namespace(namespace=ns, wait_response=True)
            await SubscribedTrack(sub, ns, "probe",
                                  on_object=_on_object).subscribe(
                                      timeout=timeout)
            await got

    try:
        await asyncio.wait_for(_round_trip(), timeout)
        return True
    except Exception as e:
        logger.warning(f"RELAY watchdog: probe failed: {e!r}")
        return False


# One self-probe; argv: host, port, use_quic (1/0), draft, timeout, full
# (1/0), client cert and key ("" for none).
_PROBE_CHILD = (
    "import asyncio, logging, sys\n"
    "from aiomoqt.tools import moq_interop_relay as r\n"
    "logging.disable(logging.INFO)\n"
    "h, p, q, d, t, f, c, k = sys.argv[1:]\n"
    "ok = asyncio.run(r._self_probe(h, int(p), q == '1', int(d), float(t),\n"
    "                               f == '1', c or None, k or None))\n"
    "sys.exit(0 if ok else 1)\n"
)


async def _probe_in_child(host, port, use_quic, draft, timeout,
                          full=True, auth=None) -> bool:
    """Run one self-probe in a child process, so a crash in the probe's
    client transport cannot take the relay down. `auth` reaches it in the
    environment, off the command line; it presents the relay's client
    certificate."""
    env = None if auth is None else {
        **os.environ, AUTH_KEY_ENV: auth.spec,
        AUTH_TYPE_ENV: str(auth.token_type)}
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", _PROBE_CHILD, host, str(port),
        "1" if use_quic else "0", str(draft), str(timeout),
        "1" if full else "0", _client_tls.get("client_cert") or "",
        _client_tls.get("client_key") or "", env=env,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    try:
        _, err = await asyncio.wait_for(proc.communicate(), timeout + 15)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        logger.warning("RELAY watchdog: probe timed out")
        return False
    if proc.returncode == 0:
        return True
    lines = (err or b"").decode(errors="replace").strip().splitlines()
    logger.warning(f"RELAY watchdog: probe failed (exit {proc.returncode})"
                   f"{': ' + lines[-1] if lines else ''}")
    return False


async def _heartbeat(stall_s: float) -> None:
    """Keep re-arming faulthandler's timer. It runs on its own C thread,
    so an event loop stuck past `stall_s` — in Python or in native code —
    gets every thread's stack dumped and the process exited."""
    while True:
        faulthandler.dump_traceback_later(
            stall_s, exit=True, file=_crash_file or sys.stderr)
        await asyncio.sleep(min(1.0, stall_s / 4))


# aiopquic counters that show the RX/TX wake state and worker progress;
# a key the installed aiopquic lacks reports null.
TRANSPORT_COUNTERS = (
    "rx_notify_pending_now", "rx_event_ring_count_now",
    "rx_overflow_depth_now", "rx_overflow_max_depth", "rx_overflow_pushed",
    "rx_event_drops", "tx_event_ring_count_now", "tx_event_ring_pops",
    "tx_worker_idle_now", "tx_wake_lost", "loop_callbacks",
    "wake_calls", "wake_skipped_coalesced", "loop_late_checks", "loop_late_us")


def _transports_of(handle) -> list:
    """Every worker's aiopquic TransportContext behind a serve() handle."""
    transports = getattr(handle, "transports", None)
    if transports:
        return list(transports)
    transport = getattr(handle, "_transport", None)
    if transport is None:
        transport = getattr(getattr(handle, "_engine", None), "_transport",
                            None)
    return [] if transport is None else [transport]


def transport_counters(handles) -> list:
    """TRANSPORT_COUNTERS of each listener's transports, one per worker."""
    out = []
    for handle in handles:
        for transport in _transports_of(handle):
            try:
                counters = transport.counters
            except Exception:
                continue
            out.append({k: counters.get(k) for k in TRANSPORT_COUNTERS})
    return out


def _late_totals(handles) -> tuple | None:
    """The network threads' wake checks and microseconds overdue, summed;
    None without the counters."""
    rows = transport_counters(handles)
    checks = sum(r["loop_late_checks"] or 0 for r in rows)
    if not checks:
        return None
    return checks, sum(r["loop_late_us"] or 0 for r in rows)


def stream_backlog(handles) -> dict:
    """aiopquic streams not yet released (process-wide) and RX events the
    listeners have not drained; None where the installed aiopquic lacks
    the counter."""
    unreleased = backlog = None
    for handle in handles:
        for transport in _transports_of(handle):
            try:
                counters = getattr(transport, "counters", None) or {}
            except Exception:
                continue
            if unreleased is None:
                unreleased = counters.get("sc_alive_total")
            for key in ("rx_event_ring_count_now", "rx_overflow_depth_now"):
                if counters.get(key) is not None:
                    backlog = (backlog or 0) + counters[key]
    return {"unreleased_streams": unreleased, "rx_backlog": backlog}


def _stream_backlog_note() -> str:
    b = stream_backlog(_listeners)
    if b["unreleased_streams"] is None and b["rx_backlog"] is None:
        return ""
    return (f"; aiopquic streams unreleased {b['unreleased_streams']}, "
            f"RX events undrained {b['rx_backlog']}")


def _kick_rx(transport) -> bool:
    """Wake asyncio's reader for the transport once, as the network thread
    does. Linux only: elsewhere the wake fd's write end is not exposed."""
    if transport is None or not sys.platform.startswith("linux"):
        return False
    try:
        os.write(transport.eventfd, (1).to_bytes(8, sys.byteorder))
    except (OSError, AttributeError):
        return False
    return True


async def _diagnose_probe_miss(handles) -> None:
    """Log the transports' RX wake state, wake each reader once, and log
    the state again: queued events draining after the kick mean a lost
    wake; staying queued means no reader is attached."""
    logger.warning(f"RELAY watchdog: probe failed; transport "
                   f"{transport_counters(handles)}")
    kicked = [_kick_rx(t) for h in handles for t in _transports_of(h)]
    await asyncio.sleep(WATCHDOG_KICK_S)
    logger.warning(f"RELAY watchdog: woke readers {kicked}; transport "
                   f"{transport_counters(handles)}")


async def _watchdog(period, host, port, use_quic, draft,
                    handles=(), auth=None) -> None:
    """Exit so the supervisor restarts the relay when it hangs or stops
    relaying: a loop stall past `period`, or WATCHDOG_MISSES self-probes
    in a row, on the newest draft, that deliver no object. Each failed
    probe logs the transports' RX wake state and wakes their readers."""
    _background.add(asyncio.create_task(_heartbeat(period)))
    newest = max(draft) if isinstance(draft, (list, tuple)) else int(draft)
    misses = 0
    ticks = ok = 0
    report_at = time.monotonic() + WATCHDOG_REPORT_S
    while True:
        await asyncio.sleep(period)
        if _draining is not None:
            # A probe would be sent on or refused.
            misses = 0
            continue
        full = ticks % WATCHDOG_FULL_EVERY == 0
        ticks += 1
        passed = await _probe_in_child(host, port, use_quic, newest,
                                       min(period, WATCHDOG_PROBE_S), full,
                                       auth)
        ok += passed
        if time.monotonic() >= report_at:
            logger.info(f"RELAY watchdog: {ok}/{ticks} probes ok in the "
                        f"last {WATCHDOG_REPORT_S / 3600:g} h")
            ticks = ok = 0
            report_at = time.monotonic() + WATCHDOG_REPORT_S
        if passed or _draining is not None:
            misses = 0
            continue
        misses += 1
        await _diagnose_probe_miss(handles)
        if misses >= WATCHDOG_MISSES:
            logger.error(f"RELAY watchdog: {misses} self-probes failed "
                         f"in a row, exiting")
            _stop_otlp()
            logging.shutdown()
            os._exit(WATCHDOG_EXIT)


# namespace -> MSF format of the last catalog object relayed for it
_catalogs: dict[tuple, str] = {}


def _internal_ns(ns) -> bool:
    """The watchdog's own namespaces."""
    return bool(ns) and ns[0] == WATCHDOG_NS


def _internal_session(info) -> bool:
    """A session that has used only watchdog namespaces."""
    return bool(info["ns"]) and all(_internal_ns(n) for n in info["ns"])


def _note_catalog(ns, payload) -> None:
    """Record the MSF format of a catalog object seen for `ns`."""
    fmt = relay_status.classify_catalog(payload)
    if fmt is not None:
        _catalogs[ns] = fmt


def _status_namespaces() -> set:
    """Namespaces on the dashboard: announced, or carrying a track."""
    return {ns for ns in list(_announced) + [k[0] for k in list(_tracks)]
            if not _internal_ns(ns)}


def _prune_catalogs() -> None:
    """Forget the formats of namespaces that have gone."""
    names = _status_namespaces()
    for ns in [n for n in _catalogs if n not in names]:
        del _catalogs[ns]


def _path_quality(session) -> dict:
    """picoquic path stats for the session's connection; {} when its
    transport has none."""
    try:
        return session._quic.path_quality() or {}
    except Exception:
        return {}


def _session_rates(cur, at, last, dt):
    """((tx, rx) bit/s, base) of a session: the change in its byte counts
    `cur` since the base, over the time between the two snapshots
    (time_us), else over the status interval `dt`. Snapshots less than
    _RATE_MIN_SPAN_S apart keep the last rates and the base. No rates on
    the first."""
    if last is None:
        return None, (cur[0], cur[1], at)
    _, base, rates = last
    if at is not None and base[2] is not None:
        span = (at - base[2]) / 1e6
        if span < _RATE_MIN_SPAN_S:
            return rates, base
    elif not dt:
        return None, (cur[0], cur[1], at)
    else:
        span = dt
    tx, rx = max(0, cur[0] - base[0]), max(0, cur[1] - base[1])
    return (round(tx * 8 / span), round(rx * 8 / span)), (cur[0], cur[1], at)


def _ns_str(ns) -> str:
    return "/".join(p.decode(errors="replace") for p in ns)


def _name_str(name) -> str:
    return (name.decode(errors="replace") if isinstance(name, bytes)
            else str(name))


def _transport(session) -> str:
    return "wt" if getattr(session, "_is_wt", False) else "quic"


def _draft(session):
    return getattr(session, "negotiated_draft", None)


def _track_owner(track):
    return _upstream_session(track) or (
        track.pending_publish[0] if track.pending_publish else None)


def _track_state(rec, flowing) -> str:
    """A track record's state on the dashboard."""
    if rec.finished:
        return "ended"
    if rec.held:
        return "held"
    if rec.paused:
        return "paused"
    return "live" if flowing else "idle"


_HISTORY_KEYS = ("t", "ingress_bps", "egress_bps", "media_in_bps",
                 "media_out_bps", "sessions", "publishers", "namespaces",
                 "subscribers", "subscriptions", "tracks",
                 "loss_pct", "rtt_p50_ms", "lag_p99_ms", "objects_in_per_s",
                 "objects_out_per_s", "groups_per_s", "groups_out_per_s",
                 "send_late_ms", "gc_max_ms",
                 "drops", "shed_bytes")
_PLATFORM_KEYS = ("t", "cpu", "cpu_user", "cpu_nice", "cpu_system",
                  "cpu_iowait", "cpu_irq", "cpu_steal", "proc_cpu",
                  "proc_user", "proc_system", "proc_rss", "mem_used",
                  "mem_buffers", "mem_cached", "rx_bps", "tx_bps",
                  "ingress_bps", "egress_bps", "udp_in", "udp_out",
                  "udp_errors", "sock_drops", "sock_rx_queue",
                  "disk_read_Bps", "disk_write_Bps", "psi_cpu", "psi_io",
                  "psi_memory", "ctxt_per_s", "lag_p99_ms")
# Tracks with their own history; a present track takes an ended one's slot.
TRACK_HISTORY_MAX = 24
# Subscribers listed per track.
TRACK_SUBSCRIBERS_MAX = 50


def _cache_efficiency():
    """Share of FETCH payload bytes served from the cache; None before any."""
    cache, upstream = _fetch_bytes["cache"], _fetch_bytes["upstream"]
    total = cache + upstream
    return round(cache / total, 4) if total else None


def _lane_delay_ms(d, in_bps: float) -> float:
    """What a downstream's lane and streams hold, in time at the track's
    input rate."""
    return round((d.bytes + d.tx_bytes) * 8000 / in_bps, 1)


async def _session_rows(sample=None) -> list[dict]:
    """sessions.json's rows from `sample`, else the live one or one taken
    now: every session of status.json with its session_uid, the namespaces
    it subscribes in and its lanes' totals."""
    if sample is None:
        sample = _live_sample() or _relay_sampler().take()
    rows: dict[int, dict] = {}
    seen = 0
    for rec in list(sample.sessions.values()):
        seen += 1
        if seen % SESSIONS_SLICE == 0:
            await asyncio.sleep(0)
        if not rec.listed:
            continue
        row = rows[rec.n] = {
            "id": rec.n, "transport": rec.transport, "draft": rec.draft,
            "since": rec.since, "watches": [], "lane_bytes": 0,
            "lane_objects": 0, "shed_objects": 0, "lane_expired": 0,
            "lane_stalls": 0, "lane_stalled_s": 0}
        if rec.uid is not None:
            row["session_uid"] = f"{rec.uid:016x}"
    subs = sample.subs
    for t in list(sample.tracks.values()):
        ns = t.names[0]
        for d in subs[t.first:t.first + t.subscribers]:
            seen += 1
            if seen % SESSIONS_SLICE == 0:
                await asyncio.sleep(0)
            row = rows.get(d.n)
            if row is None:
                continue
            if ns not in row["watches"]:
                row["watches"].append(ns)
            if not d.lane:
                continue
            row["lane_bytes"] += d.bytes + d.replay_bytes
            row["lane_objects"] += d.objects
            row["shed_objects"] += d.shed
            row["lane_expired"] += d.expired
            row["lane_stalls"] += d.stalls
            stalled = int(d.stalled_s)
            if stalled > row["lane_stalled_s"]:
                row["lane_stalled_s"] = stalled
    return list(rows.values())


_GROUP_ORDERS = {GroupOrder.ASCENDING: "ascending",
                 GroupOrder.DESCENDING: "descending"}


def _text_name(key) -> tuple:
    """A track's namespace fields and name as text; (None, None) when one
    is not UTF-8."""
    ns, name = key
    try:
        return ([f.decode() for f in ns],
                name.decode() if isinstance(name, bytes) else name)
    except UnicodeDecodeError:
        return None, None


def _queued_payload(lane):
    """Payload bytes queued on a lane; None past QUEUED_BYTES_SCAN items."""
    if len(lane.items) > QUEUED_BYTES_SCAN:
        return None
    # A control item has no group and no payload.
    return sum(len(it[6] or b"") for it in lane.items
               if it[0].__class__ is not str)


def _session_view_sets(session, n: Any, now_ms: int) -> list[dict]:
    """What the relay's `.session/analytics` reports to session `n` add to
    its session set: the final sets of subscriptions that ended since the
    last report; for each subscription the relay serves on the session,
    its `outbound-track` and `subscription` sets with the members its
    --otlp reports carry; for each of the relay's own subscriptions on
    it, its `inbound-track` and `subscription` sets. From the live
    sample, stamped with its time, else read now. Counts nothing."""
    info = _sessions.get(id(session))
    sets = [] if info is None else info.pop("view_final", None) or []
    ended = () if info is None else info.get("view_ended", ())
    downs = {d.request_id: d for d in list(session._prio_holders or ())
             if d.__class__ is _Downstream}
    sample = _live_sample()
    recs = None if sample is None else sample.by_session.get(id(session))
    if recs is None:
        sampler = _relay_sampler()
        now = time.monotonic()
        recs = [sampler.down(d, _tracks.get(d.key), d.key, None, n, now=now)
                for d in downs.values()]
        at = now_ms
        feeds = [(t, rid, *_live_counts(t)) for t, rid in _feeds_of(session)]
    else:
        at = _sample_ms(sample, now_ms)
        feeds = []
        for rec in sample.fed.get(id(session), ()):
            t = _tracks.get(rec.key)
            if t is not None and id(t) == rec.ident:
                feeds.append((t, rec.feed_rid, *_rec_counts(rec)))
    for d in recs:
        if d.fixed[0] not in ended:
            sets += _served_sets(d, n, at, downs.get(d.request_id))
    for t, rid, counts, repairs in feeds:
        if f"subscription:{n}:{rid}" not in ended:
            sets += _own_sets(t, session, rid, n, at, counts, repairs)
    return sets


# PUBLISH_DONE codes that end a subscription `done`; the others `error`.
_DONE_ENDS = frozenset((SubscribeDoneCode.TRACK_ENDED,
                        SubscribeDoneCode.SUBSCRIPTION_ENDED,
                        SubscribeDoneCode.GOING_AWAY))


def _end_of(session, code, reason) -> tuple:
    """(state, errorCode, reason) of a subscription ended by a PUBLISH_DONE
    with `code`, as the session's draft numbers it; one ended without
    a PUBLISH_DONE is `done`."""
    from aiomoqt.media.analytics import reason_text
    if code is None:
        return "done", None, None
    return ("done" if code in _DONE_ENDS else "error",
            SubscribeDone.wire_code(int(code), session._profile),
            reason_text(reason))


def _response_time(seconds: float) -> dict:
    """A `responseTime` histogram of one response."""
    from aiomoqt.media.analytics import histogram
    from aiomoqt.request_stats import RESPONSE_TIME_BOUNDS
    return histogram([round(max(0.0, seconds), 6)], RESPONSE_TIME_BOUNDS)


def _with_end(track_set: dict, sub: dict, end: tuple) -> None:
    track_set["ended"] = sub["ended"] = True
    if end[1] is not None:
        sub["errorCode"] = end[1]
    if end[2] is not None:
        sub["reason"] = end[2]


def _served_sets(d, n: Any, at: int, live=None, end=None, t=None) -> list:
    """The `outbound-track` and `subscription` sets of a subscription the
    relay serves, from `d`, its sampler record, and `live`, its
    _Downstream if still held; `t` its track if known. Final with `end`,
    (state, errorCode, reason)."""
    sub_id, fixed = d.fixed
    track_id = f"outbound-track:{n}:{d.request_id}"
    track, members = _sub_members(d)
    out = {"type": "outbound-track", "id": track_id, "timestamp": at,
           **{k: v for k, v in fixed.items() if k != "requestId"}, **track,
           "subscriptions": 0 if end else 1}
    s = {"type": "subscription", "id": sub_id, "timestamp": at, **fixed,
         "trackId": track_id, "state": "active" if end is None else end[0],
         "paused": not d.forward, "priority": d.priority}
    order = d.group_order
    if not order:
        # The publisher's, which its SUBSCRIBE_OK or PUBLISH carried.
        if t is None:
            t = _tracks.get(d.key)
        order = None if t is None else t.default_order()
    order = _GROUP_ORDERS.get(order)
    if order is not None:
        s["groupOrder"] = order
    if live is not None:
        if live.asked_s is not None:
            s["responseTime"] = _response_time(live.asked_s)
        if live.first_at is not None:
            s["firstObjectTime"] = round(max(0.0, live.first_at
                                             - live.since), 6)
        s["totalPauseTime"] = round(live.pause_time(time.monotonic()), 3)
    s.update((k, v) for k, v in members.items() if v is not None)
    if end is not None:
        _with_end(out, s, end)
    return [out, s]


def _feeds_of(session) -> list:
    """(track, request ID) of each relay subscription on `session` that
    feeds a track."""
    out = []
    for t in list(_tracks.values()):
        req = _upstream_request(t)
        if req is not None and req[0] is session:
            out.append((t, req[1]))
    return out


def _inbound_counts(objects, size, streamed, datagrams, groups, done,
                    copies, resets, largest) -> dict:
    return {"objectsReceived": objects, "bytesReceived": size,
            **_inbound_members(streamed, datagrams, groups, done, copies,
                               resets, largest, objects)}


def _rec_counts(rec) -> tuple:
    """A fed track's counted `inbound-track` members and gap FETCHes, from
    its sample record."""
    return _inbound_counts(
        rec.objects_in, rec.bytes_in, rec.streamed, rec.datagrams,
        rec.groups_seen, rec.groups_done, rec.duplicates, rec.resets_in,
        rec.largest), rec.repairs


def _live_counts(t) -> tuple:
    """As _rec_counts(), from the track."""
    return _inbound_counts(
        t._objects_in, t._bytes_in, t._streamed, t._datagrams,
        t._groups_seen, t._groups_done, t._copies_done + t.merge.copies,
        t._resets_in, t.largest), t._repairs


def _own_sets(t, session, rid, n: Any, at: int, counts: dict, repairs: int,
              end=None) -> list:
    """The `inbound-track` and `subscription` sets of the relay's own
    subscription `rid` on `session`, which feeds track `t`; `counts` its
    counted inbound-track members and `repairs` its gap FETCHes, kept
    only while it has been the track's one feed. Final with `end`, as
    _served_sets."""
    ns, name = _text_name(t.key)
    where = {k: v for k, v in (("namespace", ns), ("trackName", name),
                               ("sessionId", f"session:{n}"))
             if v is not None}
    if t.merge.multi:
        # The track's counts hold other feeds' objects too.
        counts, repairs = {}, None
    track_id = f"inbound-track:{n}:{rid}"
    inbound = {"type": "inbound-track", "id": track_id, "timestamp": at,
               **where, **counts}
    s = {"type": "subscription", "id": f"subscription:{n}:{rid}",
         "timestamp": at, **where, "trackId": track_id, "requestId": rid,
         "state": "active" if end is None else end[0],
         "paused": bool(t.paused)}
    s.update((k, v) for k, v in _own_terms(t, session, rid).items()
             if v is not None)
    if repairs is not None:
        s["repairRequestCount"] = repairs
    if end is not None:
        _with_end(inbound, s, end)
    return [inbound, s]


def _own_terms(t, session, rid) -> dict:
    """The priority and group order in effect for the relay's subscription
    `rid` on `session` that feeds `t`; its response and first object
    times, where the relay sent the request; and the time it was
    paused."""
    up = t.upstream
    out = {}
    if isinstance(up, SubscribedTrack):
        out["priority"] = up.subscriber_priority
        out["groupOrder"] = _GROUP_ORDERS.get(up.group_order)
        asked, ok = up.subscribed_at, up.established_at
        first = up.first_object_at
        if asked is not None and ok is not None:
            out["responseTime"] = _response_time(ok - asked)
        if ok is not None and first is not None:
            out["firstObjectTime"] = round(max(0.0, first - ok), 6)
    elif up is session and t.publish_msg is not None:
        msg = t.publish_msg
        if session._profile.publish_ok_expires_only:
            # Its PUBLISH_OK carries neither: the PUBLISH's.
            params = msg.parameters or {}
            prio = params.get(ParamType.SUBSCRIBER_PRIORITY)
            order = params.get(ParamType.GROUP_ORDER)
            if order not in _GROUP_ORDERS:
                order = publisher_group_order(msg)
        else:
            # As its PUBLISH_OK gives them.
            prio, order = 128, GroupOrder.ASCENDING
        out["priority"] = 128 if prio is None else prio
        out["groupOrder"] = _GROUP_ORDERS.get(order)
    out["totalPauseTime"] = _feed_pause_time(t, session, rid)
    return out


def _note_feed_pause(track, paused: bool) -> None:
    """The relay lowered, or raised, the Forward State of its subscription
    feeding `track`."""
    req = _upstream_request(track)
    feed = None if req is None else (id(req[0]), req[1])
    clock = track._pause_clock
    if clock is None or clock[0] != feed:
        if not paused:
            return
        clock = track._pause_clock = [feed, None, 0.0]
    now = time.monotonic()
    if paused:
        if clock[1] is None:
            clock[1] = now
    elif clock[1] is not None:
        clock[2] += now - clock[1]
        clock[1] = None


def _feed_pause_time(t, session, rid):
    """Seconds the relay's subscription `rid` on `session`, feeding `t`,
    has been paused; None when not known."""
    clock = t._pause_clock
    if clock is None or clock[0] != (id(session), rid):
        return None if t.paused else 0.0
    since = clock[1]
    return round(clock[2] + (0.0 if since is None
                             else max(0.0, time.monotonic() - since)), 3)


def _view_final(info: dict, sets: list) -> None:
    """Hold a subscription's final `sets` for its session's next report;
    from now on it is not reported live."""
    ended = info.get("view_ended")
    if ended is None:
        ended = info["view_ended"] = {}
    sub_id = sets[1]["id"]
    if sub_id in ended:
        return
    ended[sub_id] = None
    if len(ended) > VIEW_ENDED_MAX:
        del ended[next(iter(ended))]
    final = info.setdefault("view_final", [])
    final += sets
    if len(final) > VIEW_FINAL_MAX:
        del final[:len(final) - VIEW_FINAL_MAX]


def _view_ended(d, track, code=None, reason=None) -> None:
    """--session-analytics: the final sets of subscription `d` on `track`,
    for its session's next report; `code` and `reason` those of the
    PUBLISH_DONE that ended it, None when the subscriber did."""
    session = d.session
    served = getattr(session, "_analytics_track", None)
    info = _sessions.get(id(session))
    if served is None or info is None or d.request_id is None:
        return
    try:
        n = served.n
        rec = _relay_sampler().down(d, track, d.key, None, n)
        _view_final(info, _served_sets(rec, n, int(time.time() * 1000), d,
                                       _end_of(session, code, reason),
                                       track))
    except Exception:
        logger.debug("RELAY: final session analytics sets failed",
                     exc_info=True)


def _view_feed_ended(track, session, rid, code, reason) -> None:
    """--session-analytics: the final sets of the relay's subscription
    `rid` on `session`, which fed `track`, ended by a PUBLISH_DONE with
    `code` and `reason`."""
    served = getattr(session, "_analytics_track", None)
    info = _sessions.get(id(session))
    req = _upstream_request(track)
    if (served is None or info is None or req is None
            or req[0] is not session or req[1] != rid):
        return
    try:
        n = served.n
        _view_final(info, _own_sets(
            track, session, rid, n, int(time.time() * 1000),
            *_live_counts(track), _end_of(session, code, reason)))
    except Exception:
        logger.debug("RELAY: final session analytics sets failed",
                     exc_info=True)


class _Status:
    """The dashboard's status.json, rewritten every STATUS_INTERVAL_S, and
    platform.json, every PLATFORM_INTERVAL_S; and sessions.json, not for
    the dashboard, every SESSIONS_EVERY status writes."""

    def __init__(self, path: str, relay: dict, handles=()) -> None:
        self.path = path
        # serve() handles whose aiopquic counters platform.json carries.
        self.handles = list(handles)
        self.platform_path = os.path.join(os.path.dirname(path),
                                          "platform.json")
        self.sessions_path = os.path.join(os.path.dirname(path),
                                          "sessions.json")
        self.relay = relay
        self.host = relay_status.HostSampler(udp_port=relay.get("port"))
        # The guard's timer when it runs.
        self.lag = (relay_status.LoopLag() if _loop_lag is None
                    else _loop_lag)
        self.gc = relay_status.GcTimer.shared()
        self.gc_totals = relay_status.GcTotals()
        length = int(STATUS_HISTORY_S / STATUS_INTERVAL_S)
        self.history = relay_status.History(_HISTORY_KEYS, length)
        self.platform_history = relay_status.History(_PLATFORM_KEYS, length)
        # track id -> {series: deque}, aligned with history["t"].
        self.track_history: dict[str, dict[str, deque]] = {}
        self.platform: dict | None = None
        # Most subscribers at once: relay-wide, and per namespace while it lasts.
        self._subs_peak = 0
        self._ns_peak: dict[tuple, int] = {}
        # id(track) -> (bytes in, bytes out, drops) at the last sample.
        self._track_prev: dict[int, tuple] = {}
        # id(session) -> ((bytes sent, bytes received, packets sent, lost,
        # spurious losses), the (bytes sent, bytes received, time_us) its
        # rates are taken from, (tx, rx) bit/s).
        self._quic_prev: dict[int, tuple] = {}
        self._delivered = 0
        self._drops = 0
        self._shed = 0
        # Objects written to subscribers, and those dropped or expired.
        self._objects_sent = self._objects_dropped = 0
        self._stalled_share = None
        self._late_seen = (0, 0)
        self._last = None
        self._platform_due = 0.0
        self._writes = 0

    async def run(self) -> None:
        """Drive the relay's sampler, writing after each sample."""
        if self.lag is not _loop_lag:
            _background.add(asyncio.create_task(self.lag.run()))
        sampler = _relay_sampler()
        sampler.lag = self.lag
        await sampler.run(self._write)

    async def _write(self, sample) -> None:
        writes, self._writes = self._writes, self._writes + 1
        try:
            now = sample.t
            _prune_catalogs()
            # Written by a thread: a filesystem stall must not pause the
            # loop.
            await asyncio.to_thread(relay_status.write_json_atomic,
                                    self.path,
                                    self.snapshot(now, sample.wall, sample))
            if now >= self._platform_due:
                self._platform_due = now + PLATFORM_INTERVAL_S
                await asyncio.to_thread(relay_status.write_json_atomic,
                                        self.platform_path, self.platform)
            if writes % SESSIONS_EVERY == 0:
                rows = await _session_rows(sample)
                await asyncio.to_thread(
                    relay_status.write_sessions, self.sessions_path,
                    {"generated": time.time(),
                     "started": self.relay["started"],
                     "interval_s": SESSIONS_EVERY * STATUS_INTERVAL_S},
                    rows)
        except Exception:
            logger.warning("RELAY: status write failed", exc_info=True)

    def _send_late_ms(self):
        """How overdue the network threads' next wakes were on average since
        the last call, None without the counters or a pass to judge."""
        checks, late = _late_totals(self.handles) or (0, 0)
        seen_checks, seen_late = self._late_seen
        self._late_seen = (checks, late)
        if checks <= seen_checks:
            return None
        return round((late - seen_late) / (checks - seen_checks) / 1000, 2)

    def delivery(self) -> tuple:
        """As of the last snapshot: objects sent, objects dropped or
        expired, bytes delivered and bytes shed, all since the start; and
        the share of subscriptions in delivery stall, None without any."""
        return (self._objects_sent, self._objects_dropped, self._delivered,
                self._shed, self._stalled_share)

    def snapshot(self, now: float, wall: float, sample=None) -> dict:
        """Relay, totals, namespace, track and session tables, host
        metrics and history, from `sample`, else one taken now at `now`;
        rates are over the time since the last snapshot, None on the
        first."""
        if sample is None:
            sample = _relay_sampler().take(now, wall)
        now, wall = sample.t, sample.wall
        dt = None if self._last is None else now - self._last
        self._last = now

        def bps(delta):
            return round(delta * 8 / dt) if dt else None

        def per_s(delta):
            return round(delta / dt, 1) if dt else None

        found = sample.sessions
        subs_of = sample.subs

        def rtt_ms(sid):
            rec = found.get(sid)
            rtt = None if rec is None else rec.rtt
            return rtt / 1000 if rtt else None

        pubs, subs = set(), set()
        ns_viewers: dict[tuple, set] = {}
        tracks, prev = [], {}
        queue_ms: list[float] = []
        stalled = 0
        for t in sample.tracks.values():
            key = t.key
            (p_in, p_out, p_drops, p_obj, p_grp, p_shed, p_sent,
             p_lost) = self._track_prev.get(t.ident, (0,) * 8)
            shed, lost = t.shed_bytes, t.lost
            stalled += t.stalled
            prev[t.ident] = (t.bytes_in, t.bytes_out, t.drops, t.objects_in,
                             t.groups_in, shed, t.objects_out, lost)
            self._shed += shed - p_shed
            self._delivered += t.bytes_out - p_out
            self._drops += t.drops - p_drops
            self._objects_sent += t.objects_out - p_sent
            self._objects_dropped += lost - p_lost
            downs = subs_of[t.first:t.first + t.subscribers]
            owner = None if t.owner is None else found[t.owner]
            if owner is not None:
                pubs.add(owner.sid)
            subs.update(d.sid for d in downs)
            ns_viewers.setdefault(key[0], set()).update(d.sid for d in downs)
            up = rtt_ms(owner.sid) if owner is not None else None
            down = relay_status.percentile(
                [r for r in (rtt_ms(d.sid) for d in downs) if r is not None], 50)
            listed = []
            for d in downs[:TRACK_SUBSCRIBERS_MAX]:
                sess = found[d.sid]
                r = rtt_ms(d.sid)
                listed.append({
                    "session": d.n,
                    "transport": sess.transport, "draft": sess.draft,
                    "addr": sess.addr,
                    "rtt_ms": None if r is None else round(r, 1),
                    "forward": bool(d.forward),
                    "lane_bytes": d.bytes + d.replay_bytes,
                    "lane_objects": d.objects,
                    "lane_tx_bytes": d.tx_bytes,
                    "shed_objects": d.shed,
                    "shed_episodes": d.sheds,
                    "lane_expired": d.expired,
                    "lane_stalled_s": int(d.stalled_s),
                    "lane_stalls": d.stalls,
                    "since": sess.since,
                    **(_sent_fields(d) if _trace_subscribers else {})})
            in_bps = bps(t.bytes_in - p_in)
            if in_bps:
                queue_ms.extend(_lane_delay_ms(d, in_bps)
                                for d in downs if d.lane and d.forward)
            ns_text, name_text = t.names[0], t.names[1]
            tracks.append((key, {
                "id": "\x1f".join((ns_text, name_text)),
                "namespace": ns_text, "name": name_text,
                "subscriber_list": listed,
                "subscribers": t.subscribers,
                "forwarding": t.forwarding,
                "peak": t.peak,
                "in_bps": bps(t.bytes_in - p_in),
                "out_bps": bps(t.bytes_out - p_out),
                "bytes_in": t.bytes_in, "bytes_out": t.bytes_out,
                "objects_in": t.objects_in, "objects_out": t.objects_out,
                "fetches": t.fetches, "drops": t.drops,
                "shed_bytes": shed,
                "fetch_cache_bytes": t.fetch_cache_bytes,
                "fetch_upstream_bytes": t.fetch_upstream_bytes,
                "groups_in": t.groups_in,
                "groups_per_s": per_s(t.groups_in - p_grp),
                "objects_per_s": per_s(t.objects_in - p_obj),
                "rtt_up_ms": None if up is None else round(up, 1),
                "rtt_down_ms": None if down is None else round(down, 1),
                # One-way network estimate: half of each RTT; no queueing or buffering.
                "latency_ms": (None if up is None or down is None
                               else round((up + down) / 2, 1)),
                "largest": list(t.largest) if t.largest else None,
                "cache_groups": t.cache_groups,
                "cache_s": t.cache_s,
                "cache_bytes": t.cache_bytes,
                "state": _track_state(t, t.bytes_in > p_in),
                "active": t.active,
                "feeds": [dict(zip(FEED_KEYS, f)) for f in t.feeds],
                "origin": (f"{owner.transport} d{owner.draft}"
                           if owner is not None else None),
                "origin_addr": owner.addr if owner is not None else None,
                "origin_session": owner.n if owner is not None else None,
                "since": t.created,
            }))
        self._track_prev = prev

        spaces = {}
        for space in sample.spaces:
            ns, holders = space.ns, space.holders
            pubs.update(holders)
            last = found[holders[-1]] if holders else None
            spaces[ns] = {
                "namespace": space.text, "announced": bool(holders),
                "origin": (f"{last.transport} d{last.draft}"
                           if last is not None else None),
                "origin_addr": last.addr if last is not None else None,
                "origin_session": last.n if last is not None else None,
                "tracks": 0, "subscribers": len(ns_viewers.get(ns, ())),
                "subscriptions": 0, "in_bps": 0, "out_bps": 0,
                "bytes_out": 0, "format": space.format,
            }
        for key, row in tracks:
            sp = spaces.get(key[0])
            if sp is None:
                continue
            sp["tracks"] += 1
            sp["subscriptions"] += row["subscribers"]
            sp["in_bps"] += row["in_bps"] or 0
            sp["out_bps"] += row["out_bps"] or 0
            sp["bytes_out"] += row["bytes_out"]
            if sp["origin"] is None:
                sp["origin"] = row["origin"]
                sp["origin_addr"] = row["origin_addr"]
                sp["origin_session"] = row["origin_session"]
        self._ns_peak = {ns: max(self._ns_peak.get(ns, 0), sp["subscribers"])
                         for ns, sp in spaces.items()}
        for ns, sp in spaces.items():
            sp["peak"] = self._ns_peak[ns]

        sessions, quic = [], {}
        held = sample.held
        tx = rx = sent = lost = spurious = 0
        rtts = []
        for pq in list(found.values()):
            if not pq.listed:
                continue
            sid = pq.sid
            cur = (pq.bytes_sent or 0, pq.bytes_received or 0, pq.sent or 0,
                   pq.lost or 0, pq.spurious_losses or 0)
            at = pq.time_us
            last = self._quic_prev.get(sid)
            d = ([max(0, c - p) for c, p in zip(cur, last[0])]
                 if last is not None else [0, 0, 0, 0, 0])
            rates, base = _session_rates(cur, at, last, dt)
            quic[sid] = (cur, base, rates)
            if rates is not None:
                tx, rx = tx + rates[0], rx + rates[1]
            # Loss counts on delivery only: toward a publisher the relay sends
            # mostly ACK-only packets, which picoquic counts lost unacked, and
            # a session that also publishes can't split its count by direction.
            delivery = sid in subs and sid not in pubs
            # Real loss excludes packets declared lost and acknowledged later.
            real = max(0, d[3] - d[4])
            if delivery:
                sent, lost, spurious = sent + d[2], lost + real, spurious + d[4]
            rtt = round(pq.rtt / 1000, 2) if pq.rtt else None
            if rtt is not None:
                rtts.append(rtt)
            role = "+".join(r for r, ids in (("pub", pubs), ("sub", subs))
                            if sid in ids)
            sessions.append({
                "id": pq.n, "transport": pq.transport, "draft": pq.draft,
                "addr": pq.addr,
                "role": role or None, "since": pq.since,
                "rtt_ms": round(rtt, 1) if rtt is not None else None,
                "rtt_min_ms": (round(pq.rtt_min / 1000, 1)
                               if pq.rtt_min else None),
                "tx_bps": rates[0] if rates is not None else None,
                "rx_bps": rates[1] if rates is not None else None,
                "loss_pct": (round(100 * real / d[2], 2)
                             if delivery and d[2] else None),
                "spurious_pct": (round(100 * d[4] / d[2], 2)
                                 if delivery and d[2] else None),
                "rtt_max_ms": (round(pq.rtt_max / 1000, 1)
                               if pq.rtt_max else None),
                "cwin_bytes": pq.cwin,
                "in_transit_bytes": pq.bytes_in_transit,
                "pacing_bps": (round(pq.pacing_rate * 8)
                               if pq.pacing_rate else None),
                # picoquic's raw count, ACK-only packets toward a publisher included.
                "lost_packets": pq.lost,
                "timer_losses": pq.timer_losses,
                "spurious_losses": pq.spurious_losses,
                # The congestion controller's own report (aiopquic path_quality()).
                "cc_state": pq.cc_state,
                "cc_param": pq.cc_param,
                "namespaces": pq.namespaces,
                "subscriptions": held.get(sid, 0) + pq.subscribing,
                "dgram_drops": pq.dgram_drops,
            })
        self._quic_prev = quic

        media_in = sum(r["in_bps"] or 0 for _, r in tracks)
        media_out = sum(r["out_bps"] or 0 for _, r in tracks)
        lag = self.lag.summary()
        gc_line, long_passes = self.gc.take()
        for p in long_passes:
            logger.warning(f"RELAY gc: {relay_status.format_gc_pass(*p)}")
        rel = sample.relay
        totals = {
            "sessions": len(sessions),
            "by_draft": dict(Counter(f"d{s['draft']}" for s in sessions)),
            "by_transport": dict(Counter(s["transport"] for s in sessions)),
            "publishers": sum(1 for s in sessions
                              if (s["role"] or "").startswith("pub")),
            "namespaces": len(spaces), "tracks": len(tracks),
            # Distinct sessions; a session on several tracks counts once.
            "subscribers": len(subs),
            "subscriptions": sum(r["subscribers"] for _, r in tracks),
            "subscribers_peak": None,
            "ingress_bps": rx if dt else None,
            "egress_bps": tx if dt else None,
            "media_in_bps": media_in, "media_out_bps": media_out,
            "objects_in_per_s": (None if dt is None else round(
                sum(r["objects_per_s"] or 0 for _, r in tracks), 1)),
            "groups_per_s": (None if dt is None else round(
                sum(r["groups_per_s"] or 0 for _, r in tracks), 1)),
            # Delivered rates: each track's input rate times its subscribers.
            "objects_out_per_s": (None if dt is None else round(sum(
                (r["objects_per_s"] or 0) * r["subscribers"] for _, r in tracks), 1)),
            "groups_out_per_s": (None if dt is None else round(sum(
                (r["groups_per_s"] or 0) * r["subscribers"] for _, r in tracks), 1)),
            # Share of egress not received upstream ("CDN efficiency").
            "efficiency": (max(0.0, 1 - media_in / media_out)
                           if media_out else None),
            "delivered_bytes": self._delivered, "drops": self._drops,
            "shed_bytes": self._shed, "lane_bytes": rel.lane_bytes,
            "fetches": rel.fetches,
            "fetch_cache_bytes": rel.fetch_cache_bytes,
            "fetch_upstream_bytes": rel.fetch_upstream_bytes,
            "cache_efficiency": rel.cache_efficiency,
            "cache_budget": CACHE_BUDGET_BYTES,
            "cache_bytes": rel.cache_bytes,
            "cache_evictions": rel.cache_evictions,
            "cache_truncations": rel.cache_truncations,
            "loss_pct": round(100 * lost / sent, 2) if sent else 0.0,
            "spurious_pct": round(100 * spurious / sent, 2) if sent else 0.0,
            "rtt_p50_ms": relay_status.percentile(rtts, 50),
            "rtt_p99_ms": relay_status.percentile(rtts, 99),
            "loop_lag_ms": lag,
            "send_late_ms": self._send_late_ms(),
            "gc": gc_line,
            "gc_totals": self.gc_totals.take(now),
            "queue_ms": {"p50": relay_status.percentile(queue_ms, 50),
                         "p90": relay_status.percentile(queue_ms, 90),
                         "max": max(queue_ms, default=None)},
            "admission": {"open": rel.admission_open,
                          "refused": rel.admission_refused},
        }
        self._stalled_share = (stalled / totals["subscriptions"]
                               if totals["subscriptions"] else None)
        self._subs_peak = max(self._subs_peak, totals["subscribers"])
        totals["subscribers_peak"] = self._subs_peak
        host = dict(self.host.static, **self.host.sample(now))
        self.history.add({
            "t": round(wall), "ingress_bps": totals["ingress_bps"],
            "egress_bps": totals["egress_bps"], "media_in_bps": media_in,
            "media_out_bps": media_out, "sessions": totals["sessions"],
            "publishers": totals["publishers"],
            "namespaces": totals["namespaces"],
            "subscribers": totals["subscribers"],
            "subscriptions": totals["subscriptions"], "tracks": len(tracks),
            "loss_pct": totals["loss_pct"], "rtt_p50_ms": totals["rtt_p50_ms"],
            "lag_p99_ms": lag["p99"],
            "objects_in_per_s": totals["objects_in_per_s"],
            "objects_out_per_s": totals["objects_out_per_s"],
            "groups_per_s": totals["groups_per_s"],
            "groups_out_per_s": totals["groups_out_per_s"],
            "send_late_ms": totals["send_late_ms"],
            "gc_max_ms": gc_line["max_ms"],
            "drops": totals["drops"],
            "shed_bytes": totals["shed_bytes"],
        })
        self._add_track_history(tracks)
        self.platform = self._platform(wall, host, totals, lag)
        return {
            "generated": wall, "interval_s": STATUS_INTERVAL_S,
            "relay": dict(self.relay,
                          uptime_s=round(wall - self.relay["started"]),
                          fanout=_fanout_on()),
            "totals": totals,
            "analytics_level": _analytics_level,
            "analytics_trips": (list(_analytics_guard.trips)
                                if _analytics_guard is not None else []),
            "namespaces": sorted(spaces.values(),
                                 key=lambda r: r["namespace"]),
            "tracks": sorted((r for _, r in tracks),
                             key=lambda r: (r["namespace"], r["name"])),
            "sessions": sorted(sessions, key=lambda r: r["since"]),
            "host": {k: host.get(k) for k in (
                *self.host.static, "cpu", "mem_used", "mem_total",
                "disk_used", "disk_total", "uptime_s")},
            "history": self.history.to_json(),
            "track_history": {tid: {k: list(v) for k, v in series.items()}
                              for tid, series in self.track_history.items()},
            "moq_fabric": _fabric.report() if _fabric is not None else None,
        }

    def _add_track_history(self, tracks) -> None:
        """One point per tracked track, None for one absent this tick; a
        track absent for the whole window is dropped. With every slot
        taken, a present track (subscribed ones first) takes the slot of
        the track absent longest; a subscribed one may instead take the
        slot of a present track without subscribers."""
        length = self.history.length
        filled = len(self.history.series["t"])
        now = {row["id"]: row for _, row in tracks}
        for tid in sorted(now, key=lambda t: -(now[t]["subscribers"] or 0)):
            if tid in self.track_history:
                continue
            if len(self.track_history) >= TRACK_HISTORY_MAX:
                gone = self._free_slot(now, bool(now[tid]["subscribers"]))
                if gone is None:
                    continue
                del self.track_history[gone]
            self.track_history[tid] = {
                k: deque([None] * (filled - 1), maxlen=length)
                for k in ("subscribers", "in_bps", "out_bps")}
        for tid, series in list(self.track_history.items()):
            row = now.get(tid)
            for k, col in series.items():
                col.append(None if row is None else row[k])
            if row is None and all(v is None for v in series["subscribers"]):
                del self.track_history[tid]

    def _free_slot(self, now, subscribed):
        """The tracked track to drop for a new one, or None: one absent
        from `now`, else, for a `subscribed` newcomer, one present without
        subscribers; the one without subscribers longest first."""
        def idle(tid):
            ticks = 0
            for v in reversed(self.track_history[tid]["subscribers"]):
                if v:
                    break
                ticks += 1
            return ticks
        free = [tid for tid in self.track_history if tid not in now
                or (subscribed and not now[tid]["subscribers"])]
        return max(free, key=lambda t: (t not in now, idle(t)), default=None)

    def _platform(self, wall: float, host: dict, totals: dict,
                  lag: dict) -> dict:
        """platform.json: host detail for the platform page, with its own
        history."""
        modes = host.get("cpu_modes") or {}
        udp = host.get("udp") or {}
        sock = host.get("udp_socket") or {}
        mem = host.get("mem") or {}
        psi = host.get("psi") or {}
        proc = host.get("proc") or {}
        disks = host.get("disks") or []
        point = {
            "t": round(wall), "cpu": host.get("cpu"),
            "cpu_user": modes.get("user"), "cpu_nice": modes.get("nice"),
            "cpu_system": modes.get("system"),
            "cpu_iowait": modes.get("iowait"),
            "cpu_irq": (None if not modes else
                        round(modes["irq"] + modes["softirq"], 1)),
            "cpu_steal": modes.get("steal"),
            "proc_cpu": host.get("proc_cpu"),
            "proc_user": proc.get("user_pct"),
            "proc_system": proc.get("system_pct"),
            "proc_rss": host.get("proc_rss"),
            "mem_used": mem.get("used"), "mem_buffers": mem.get("buffers"),
            "mem_cached": mem.get("cached"),
            "rx_bps": host.get("rx_bps"), "tx_bps": host.get("tx_bps"),
            "ingress_bps": totals["ingress_bps"],
            "egress_bps": totals["egress_bps"],
            "udp_in": udp.get("InDatagrams"), "udp_out": udp.get("OutDatagrams"),
            "udp_errors": (None if not udp else round(
                udp.get("InErrors", 0) + udp.get("RcvbufErrors", 0)
                + udp.get("SndbufErrors", 0), 1)),
            "sock_drops": sock.get("drops_per_s"),
            "sock_rx_queue": sock.get("rx_queue"),
            "disk_read_Bps": (sum(d["read_Bps"] for d in disks)
                              if disks else None),
            "disk_write_Bps": (sum(d["write_Bps"] for d in disks)
                               if disks else None),
            "psi_cpu": (psi.get("cpu") or {}).get("some"),
            "psi_io": (psi.get("io") or {}).get("some"),
            "psi_memory": (psi.get("memory") or {}).get("some"),
            "ctxt_per_s": host.get("ctxt_per_s"), "lag_p99_ms": lag["p99"],
        }
        self.platform_history.add(point)
        return {
            "generated": wall, "interval_s": STATUS_INTERVAL_S,
            "relay": {"versions": self.relay.get("versions"),
                      "uptime_s": round(wall - self.relay["started"])},
            "host": host,
            "bandwidth": {"ingress_bps": totals["ingress_bps"],
                          "egress_bps": totals["egress_bps"],
                          "loss_pct": totals["loss_pct"],
                          "spurious_pct": totals["spurious_pct"]},
            "loop_lag_ms": lag,
            "transport": transport_counters(self.handles),
            "streams": stream_backlog(self.handles),
            "history": self.platform_history.to_json(),
        }


# --log-dir: relay.log rotation, and the root logger's format.
LOG_FILE_BYTES = 10 * 1024 * 1024
LOG_FILE_BACKUPS = 4
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
# faulthandler's target with --log-dir (crash.log); stderr otherwise.
_crash_file = None
# crash.log offsets before and after this run's start line, and whether
# the run before it exited cleanly.
_crash_mark: tuple[int, int, bool] | None = None
_serving = False
# The thread writing relay.log and stderr with --log-dir.
_log_listener = None


class _LogFile(RotatingFileHandler):
    """relay.log; mode 0644 across rotations for a read-only reader."""

    def _open(self):
        stream = super()._open()
        os.chmod(self.baseFilename, 0o644)
        return stream


class _MirrorFormatter(logging.Formatter):
    """Each record as stderr shows it: aiomoqt loggers have their own
    handler and format, everything else goes through the root's."""

    def __init__(self, aiomoqt_formatter):
        super().__init__(LOG_FORMAT)
        self.aiomoqt = aiomoqt_formatter

    def format(self, record):
        if not logging.getLogger(record.name).propagate:
            return self.aiomoqt.format(record)
        return super().format(record)


class _Shown(logging.Handler):
    """stderr, each record by the handler that showed it before: the
    aiomoqt loggers' own, else the root's."""

    def __init__(self, aiomoqt, root):
        super().__init__()
        self.aiomoqt = aiomoqt
        self.root = root

    def handle(self, record):
        if logging.getLogger(record.name).propagate:
            targets = self.root
        else:
            targets = () if self.aiomoqt is None else (self.aiomoqt,)
        for target in targets:
            if record.levelno >= target.level:
                target.handle(record)
        return True

    def emit(self, record):
        pass


def _freeze_startup_heap() -> None:
    """Move what startup built (modules, functions, types, the listeners)
    out of the cyclic GC's reach: later full passes walk only what the
    relay creates while serving. Frozen objects are still freed by
    reference counting."""
    gc.collect()
    gc.freeze()
    logger.info(f"RELAY: froze {gc.get_freeze_count()} startup objects "
                f"out of GC passes")


async def _gc_freezer(period: float) -> None:
    """Freeze the heap every `period` s, so full GC passes walk only what
    the relay made since; objects that die are still freed by reference
    counting. After GC_IDLE_COLLECT_S without a subscriber, one full pass
    reclaims any cycle a freeze kept."""
    loop = asyncio.get_running_loop()
    idle_since = None
    reclaimed = False
    while True:
        await asyncio.sleep(period)
        if any(t.downstream for t in _tracks.values()):
            idle_since, reclaimed = None, False
        elif idle_since is None:
            idle_since = loop.time()
        elif not reclaimed and loop.time() - idle_since >= GC_IDLE_COLLECT_S:
            reclaimed = True
            t0 = time.monotonic()
            gc.unfreeze()
            n = gc.collect()
            logger.info(f"RELAY gc: idle full pass, {n} collected in "
                        f"{(time.monotonic() - t0) * 1000:.0f} ms")
        gc.freeze()


def _stop_log_listener() -> None:
    """Write what relay.log's queue holds and end its thread."""
    global _log_listener
    listener, _log_listener = _log_listener, None
    if listener is not None:
        listener.stop()


def _versions_line() -> str:
    v = relay_status.versions()
    return f"aiomoqt {v['aiomoqt']} aiopquic {v['aiopquic']}"


def _utc_now() -> str:
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    return f"{now.isoformat(timespec='seconds')}Z"


def _crash_log_left(path: str) -> str | None:
    """What crash.log shows of a run that did not exit cleanly: its start
    line, "" when none is in the last 64 KiB; None when the last run
    exited cleanly or the file is empty."""
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.path.getsize(path) - 65536))
            lines = f.read().decode(errors="replace").splitlines()
    except OSError:
        return None
    if not lines or lines[-1].startswith("RELAY: exit "):
        return None
    return next((ln for ln in reversed(lines)
                 if ln.startswith("RELAY: start ")), "")


def _end_crash_log(clean: bool = True) -> None:
    """A clean exit takes this run's start line back out of crash.log
    when nothing followed it; otherwise, or after a run that did not exit
    cleanly, it adds an exit line."""
    global _crash_mark
    mark, _crash_mark = _crash_mark, None
    f = _crash_file
    if mark is None or f is None or not clean:
        return
    before, after, left = mark
    try:
        f.flush()
        if os.fstat(f.fileno()).st_size == after and not left:
            os.ftruncate(f.fileno(), before)
        else:
            f.write(f"RELAY: exit {_utc_now()} pid {os.getpid()}\n")
            f.flush()
    except (OSError, ValueError):
        pass


def _end_crash_log_unserved() -> None:
    """atexit: an exit before serving, as for a usage error, is clean."""
    if not _serving:
        _end_crash_log()


def _start_log_dir(log_dir: str) -> None:
    """DIR/relay.log: the stderr log, rotated; a thread writes both.
    DIR/crash.log: a start line, then faulthandler's crash and stall
    dumps (it takes one file, so they no longer reach stderr). Only a
    run that dumped or did not exit cleanly keeps its lines there."""
    global _crash_file, _crash_mark, _log_listener
    os.makedirs(log_dir, exist_ok=True)
    os.chmod(log_dir, 0o755)
    shown = next((h for h in logger.handlers
                  if type(h) is logging.StreamHandler), None)
    log_file = _LogFile(os.path.join(log_dir, "relay.log"),
                        maxBytes=LOG_FILE_BYTES, backupCount=LOG_FILE_BACKUPS)
    log_file.setFormatter(_MirrorFormatter(
        shown.formatter if shown is not None and shown.formatter
        else logging.Formatter(LOG_FORMAT)))
    # One thread writes relay.log and stderr, in order: a stalled
    # filesystem or a full stderr pipe must not pause the loop.
    root = logging.getLogger()
    root_shown = [h for h in root.handlers
                  if type(h) is logging.StreamHandler]
    for h in root_shown:
        root.removeHandler(h)
    records = queue.SimpleQueue()
    _log_listener = QueueListener(records, log_file,
                                  _Shown(shown, root_shown),
                                  respect_handler_level=True)
    _log_listener.start()
    atexit.register(_stop_log_listener)
    queued = QueueHandler(records)
    root.addHandler(queued)
    set_log_handler(queued)

    path = os.path.join(log_dir, "crash.log")
    left = _crash_log_left(path)
    _crash_file = open(path, "a")
    os.chmod(path, 0o644)
    before = os.fstat(_crash_file.fileno()).st_size
    line = f"RELAY: start {_utc_now()} pid {os.getpid()} {_versions_line()}\n"
    _crash_file.write(line)
    _crash_file.flush()
    _crash_mark = (before, before + len(line.encode()), left is not None)
    atexit.register(_end_crash_log_unserved)
    faulthandler.enable(file=_crash_file, all_threads=True)
    logger.info(f"RELAY: crash and stall dumps go to {path}")
    if left is not None:
        run = " ".join(left.split()[2:5])
        logger.warning("RELAY: the previous run"
                       f"{f' ({run})' if run else ''} did not exit "
                       f"cleanly, see {path}")


def _start_otlp(args) -> None:
    """--otlp: send the log and the sessions' events to a collector, and
    with --collect-session-analytics the clients' reports. With
    --records-file the events and reports are records too, and each
    session's close gives the sampler its final row; without --otlp they
    are only records."""
    global _events, _client_reports
    from aiomoqt.tools.relay_events import RelayEvents
    from aiomoqt.utils import otlp
    try:
        _events = RelayEvents(
            None if args.otlp is None else otlp.settings(args.otlp),
            port=args.port, version=AIOMOQT_VERSION,
            ids=_session_ids, counters=_subscription_counters,
            members=_report_members, relay_sets=_RelaySets(),
            client_address=args.otlp_client_address,
            session_uid=args.otlp_session_uid,
            interval=args.otlp_stats_interval, records=_records)
    except ValueError as e:
        sys.exit(f"error: --otlp: {e}")
    if _records is not None:
        _records.open(_events.boot_id, _events.started, _events.resource)
        _events.on_close = _relay_sampler().session_ended
    if args.collect_session_analytics:
        from aiomoqt.tools.relay_client_reports import ClientReports
        _client_reports = ClientReports(
            _events, mode=args.collect_session_analytics,
            ask=_request_reports)
        _events.peer_reporter_id = _client_reports.reporter_id
    if _events.exporter is None:
        return
    if args.otlp_log_level != "off":
        level = parse_level(args.otlp_log_level)
        shown = logger.handlers[0] if logger.handlers else None
        set_log_handler(_events.log_handler(level, then=shown))
        logging.getLogger().addHandler(_events.log_handler(level))
    _events.exporter.start()
    atexit.register(_stop_otlp)
    if args.otlp_stats_interval:
        _background.add(asyncio.create_task(_events.run()))
    logger.info(f"RELAY otlp: sending to {_events.exporter.to.url}, log "
                f"level {args.otlp_log_level}, client addresses "
                f"{args.otlp_client_address}, session_uid "
                f"{'on' if args.otlp_session_uid else 'off'}, clients' "
                f"session analytics "
                f"{'off' if _client_reports is None else _client_reports.mode}")


async def _final_report() -> None:
    """--otlp: the last Metric Report, every set in it final."""
    if _events is None or _events.reports is None:
        return
    try:
        await _events.report(final=True)
    except Exception:
        logger.warning("RELAY otlp: the final report failed", exc_info=True)


async def _final_report_done(task, grace: float = FINAL_REPORT_GRACE_S
                             ) -> None:
    """Wait at most `grace` more for the final report, else drop it."""
    done, _ = await asyncio.wait({task}, timeout=grace)
    if not done:
        task.cancel()
        logger.info("RELAY otlp: final report dropped, not done in time")


def _stop_otlp(timeout: float = OTLP_FLUSH_S) -> None:
    """Send what is queued, for up to `timeout` seconds."""
    if _events is not None and _events.exporter is not None:
        _events.exporter.close(timeout)


def _start_records(args) -> None:
    """--records-file: the relay's records to a file sink, in a helper
    process or a thread (--records-runner); the log lines from
    --otlp-log-level up."""
    global _records, _cpus
    from aiomoqt.relay_sinks import FileSink, InlineRunner
    from aiomoqt.tools.relay_observer import ProcessRunner
    from aiomoqt.tools.relay_recorder import Recorder
    path = args.records_file
    try:
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                         0o640))
    except OSError as e:
        sys.exit(f"error: --records-file {path}: {e.strerror or e}")
    if args.records_runner == "inline":
        runner = InlineRunner([FileSink(path, RECORDS_FILE_BYTES,
                                        RECORDS_FILE_BACKUPS)])
    else:
        runner = ProcessRunner([
            "--records-file", os.path.abspath(path),
            "--file-bytes", str(RECORDS_FILE_BYTES),
            "--file-backups", str(RECORDS_FILE_BACKUPS)])
    _records = Recorder(runner, client_address=args.otlp_client_address,
                        session_uid=args.otlp_session_uid)
    _cpus = _cpu_capacity()
    if args.otlp_log_level != "off":
        level = parse_level(args.otlp_log_level)
        shown = logger.handlers[0] if logger.handlers else None
        set_log_handler(_records.log_handler(level, then=shown))
        logging.getLogger().addHandler(_records.log_handler(level))
    _relay_sampler().hooks.append(_record_sample)
    _background.add(asyncio.create_task(_records.run()))
    atexit.register(_stop_records)
    where = ("a thread" if args.records_runner == "inline"
             else "a helper process")
    logger.info(f"RELAY records: writing {path} from {where}, log level "
                f"{args.otlp_log_level}, client addresses "
                f"{args.otlp_client_address}, session_uid "
                f"{'on' if args.otlp_session_uid else 'off'}")


async def _record_sample(sample) -> None:
    """--records-file: a sample's metrics, after its tick."""
    await _records.metrics(sample, (_resident_memory(), _cpus,
                                    _analytics_level))


def _stop_records(timeout: float = OTLP_FLUSH_S) -> None:
    """Hand the sinks what is waiting, for up to `timeout` seconds."""
    if _records is not None:
        _records.close(timeout)


def _subscription_counters(session, request_id, key, sending, sub) -> tuple:
    """For --otlp: the _Downstream of a subscription the relay sends (`sub`
    once known), else None, and the counters kept for it. Those of one it
    receives are the track's, on the request that feeds it."""
    track = _tracks.get(key)
    if track is None:
        return sub, {}
    if not sending:
        feed = _upstream_request(track)
        if feed is None or feed[0] is not session or feed[1] != request_id:
            return None, {}
        return None, {"objects": track._objects_in, "bytes": track._bytes_in,
                      "groups": track._groups_in}
    if sub is None:
        sub = next((d for d in session._prio_holders or ()
                    if d.__class__ is _Downstream
                    and d.request_id == request_id), None)
    sk = id(session)
    queued = track._tx_written.get(sk, 0)
    streams = track._tx_streams.get(sk) or ()
    opened = 0
    for k in streams:
        skey = (sk, *k)
        opened += skey in track._streams
        m = track._fanout_members.get(skey)
        if m is not None:
            queued += m.variant.bytes - m.base
    out = {"subgroups": track._sent_streams.get(sk, 0),
           "open_subgroups": opened, "bytes_queued": queued,
           "bytes_written": queued - track._tx_queued(session)}
    if sub is not None and _trace_subscribers:
        out["objects"], out["bytes"] = sub.objects_sent, sub.bytes_sent
    lane = None if sub is None else sub.lane
    if lane is not None:
        out.update(lane_bytes=lane.bytes + lane.replay_bytes,
                   lane_objects=lane.objects, shed_objects=lane.shed,
                   lane_expired=lane.expired, lane_stalls=lane.stalls)
    return sub, out


def _sub_members(d) -> tuple:
    """The members of a downstream record's `outbound-track` and
    `subscription` sets."""
    dropped = d.shed + d.expired
    track = {"objectsDropped": dropped, "objectsSent": d.sent_objects,
             "bytesSent": d.sent_bytes, "streamsReset": d.streams_reset}
    opened = d.streams_opened
    sent = opened or d.sent_objects
    if not d.datagrams:
        if not d.subgroups:
            # One stream per group.
            track["groupsSent"] = opened
        if sent:
            track["deliveryMode"] = "subgroup"
            if d.publisher_priority is not None:
                track["priority"] = d.publisher_priority
    elif sent and not opened:
        # Objects go out as they arrived: none on a stream, all datagrams.
        track["deliveryMode"] = "datagram"
    subscription = {
        "objectsDropped": dropped, "objectsExpired": d.expired,
        "bytesDropped": d.dropped_payload, "bytesExpired": d.expired_payload,
        "objectsSent": d.sent_objects, "bytesSent": d.sent_bytes,
        "queuedObjects": d.objects, "queuedBytes": d.queued,
        "deliveryStallCount": d.stalls,
        "totalDeliveryStallTime": round(d.stall_time + d.stalled_s, 3),
        "deliveryStallThreshold": LANE_STALL_S}
    if _trace_subscribers and d.largest_sent is not None:
        track["largestLocation"] = {"group": d.largest_sent[0],
                                    "object": d.largest_sent[1]}
    return track, subscription


def _inbound_members(streamed, datagrams, groups, done, copies, resets,
                     largest, objects) -> dict:
    """The members of an `inbound-track` set from its track's counts."""
    out = {"groupsReceived": groups, "duplicateCount": copies,
           "streamsReset": resets}
    if streamed or datagrams:
        out["deliveryMode"] = ("mixed" if streamed and datagrams
                               else "subgroup" if streamed else "datagram")
    if not datagrams:
        # A datagram group's end does not show it was received in full.
        out["groupsCompleted"] = done
    if objects and largest is not None:
        out["largestLocation"] = {"group": largest[0], "object": largest[1]}
    return out


def _report_members(session, request_id, key, sending, sub) -> tuple:
    """For --otlp reports: the _Downstream of a subscription the relay
    sends (`sub` once known), and the members the relay measures of its
    `outbound-track` and `subscription` sets. Of one it receives, the
    track's counters for its `inbound-track` set, on the request that feeds
    the track. From the live sample, with its time in ms as `timestamp` in
    each members dict; one it does not hold is read now, without."""
    sample = _live_sample()
    if not sending:
        rec = None if sample is None else sample.tracks.get(key)
        if rec is not None:
            if rec.feed_sid != id(session) or rec.feed_rid != request_id:
                return None, {}, {}
            at = int(sample.wall * 1000)
            return None, {
                "objectsReceived": rec.objects_in,
                "bytesReceived": rec.bytes_in,
                **_inbound_members(
                    rec.streamed, rec.datagrams, rec.groups_seen,
                    rec.groups_done, rec.duplicates, rec.resets_in,
                    rec.largest, rec.objects_in),
                "timestamp": at}, {"repairRequestCount": rec.repairs,
                                   "timestamp": at}
        track = _tracks.get(key)
        feed = None if track is None else _upstream_request(track)
        if feed is None or feed[0] is not session or feed[1] != request_id:
            return None, {}, {}
        return None, {
            "objectsReceived": track._objects_in,
            "bytesReceived": track._bytes_in,
            **_inbound_members(
                track._streamed, track._datagrams, track._groups_seen,
                track._groups_done, track._copies_done + track.merge.copies,
                track._resets_in, track.largest, track._objects_in)}, {
            "repairRequestCount": track._repairs}
    rec = (None if sample is None
           else sample.index.get((id(session), request_id)))
    if rec is None:
        if sub is None:
            sub = next((d for d in session._prio_holders or ()
                        if d.__class__ is _Downstream
                        and d.request_id == request_id), None)
        if sub is None:
            return None, {}, {}
        rec = _relay_sampler().down(sub, _tracks.get(key), key, None)
        return (sub, *_sub_members(rec))
    track, subscription = _sub_members(rec)
    track["timestamp"] = subscription["timestamp"] = int(sample.wall * 1000)
    return sub, track, subscription


def _relay_peer(session) -> bool:
    """A session with another relay: moq-fabric's, or an --upstream."""
    return (isinstance(session, (FabricHop, FabricSource))
            or id(session) in _upstream_url)


def _link_of(session):
    """The relay-link a subscriber's session is: ("upstream", K) on the
    K-th --upstream, ("fabric", ID) on moq-fabric session ID; else None."""
    if isinstance(session, FabricHop):
        return ("fabric", session.session_id)
    url = _upstream_url.get(id(session))
    if url is None or url not in _upstream_urls:
        return None
    return ("upstream", _upstream_urls.index(url) + 1)


def _report_session_id(session):
    n = None if _events is None else _events.session_id(session)
    return _session_id(session) if n is None else n


# No drops from live subscriptions: objects, expired, payload, expired.
_NO_DROPS = (0, 0, 0, 0)


def _cpu_capacity():
    """CPUs the relay may run on, less a cgroup v2 quota; None unknown."""
    try:
        n = float(len(os.sched_getaffinity(0)))
    except (AttributeError, OSError):
        n = float(os.cpu_count() or 0)
    try:
        with open("/sys/fs/cgroup/cpu.max") as f:
            quota, period = f.read().split()[:2]
        if quota != "max":
            q = int(quota) / int(period)
            n = min(n, q) if n else q
    except (OSError, ValueError):
        pass
    return (int(n) if n == int(n) else round(n, 2)) if n else None


def _resident_memory():
    """The relay's resident memory in bytes; None unknown."""
    try:
        with open("/proc/self/statm") as f:
            return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError):
        return None


class _RelaySets:
    """For --otlp reports, from the live sample or one taken now: the
    members of the `relay` set the relay measures, the sample's time in ms
    as `timestamp`, and its `relay-track` and `relay-link` sets, stamped
    with it, awaiting `turn()` before each track. `served` maps a track's
    key to the sessions it is sent to, other relays' aside, and
    `live_drops` to the objects its live subscriptions dropped and
    expired, then their payload bytes. A track gone since the last report
    is reported once more, ended, from the track if it is still about,
    else as last reported; its payload counts stay in the relay's. So is
    a moq-fabric link that has gone, `down`. Its `queuedBytes` is what
    waits toward moq-fabric sessions. `final`: every set ended."""

    # Members of a track set that the relay's totals keep when it goes.
    KEPT = ("bytesReceived", "bytesSent", "objectsDropped", "objectsExpired",
            "bytesDropped", "bytesExpired")

    def __init__(self):
        # Track ident -> (its creation time, its set as last reported).
        self.held: dict = {}
        # KEPT member -> its total over tracks gone.
        self.gone = dict.fromkeys(self.KEPT, 0)
        # Relay-link set id -> its set as last reported.
        self.links: dict = {}
        self.cpus = _cpu_capacity()

    async def __call__(self, now_ms: int, served: dict, turn,
                       live_drops: dict, final: bool = False) -> tuple:
        sample = _live_sample() or _relay_sampler().take()
        at = _sample_ms(sample, now_ms)
        found = sample.sessions
        sets, held = [], {}
        totals = dict.fromkeys(self.KEPT, 0)
        subscriptions = cached = 0
        publishers = set()
        for key, t in list(sample.tracks.items()):
            await turn()
            s = self._track_set(t, found, at, len(served.get(key, ())),
                                live_drops.get(key, _NO_DROPS))
            if final:
                s["ended"] = True
            held[t.ident] = (t.created, s)
            sets.append(s)
            for m in self.KEPT:
                totals[m] += s[m]
            subscriptions += t.subscribers
            cached += t.cache_payload
            owner = None if t.owner is None else found.get(t.owner)
            if owner is not None and not owner.relay_peer:
                publishers.add(owner.sid)
        gone = self.gone
        for k, (created, last) in list(self.held.items()):
            await turn()
            now = held.get(k)
            if now is not None and now[0] == created:
                continue
            t = sample.gone.get(k)
            last_set = (dict(last, subscribers=0)
                        if t is None or t.created != created
                        else self._track_set(t, found, at, 0, _NO_DROPS))
            last_set["ended"] = True
            for m in self.KEPT:
                gone[m] += last_set.get(m, 0)
            sets.append(last_set)
        self.held = {} if final else held
        for space in sample.spaces:
            await turn()
            publishers.update(sid for sid in space.holders
                              if not found[sid].relay_peer)
        sets.extend(self._links(sample.links, at, final))
        relay = sample.relay
        return {
            "timestamp": at,
            "subscriptions": subscriptions, "publishers": len(publishers),
            "tracks": len(held), "queuedBytes": sample.fabric_queued,
            **{m: gone[m] + totals[m] for m in self.KEPT},
            "cacheHits": relay.cache_hits, "cacheMisses": relay.cache_misses,
            "cachedBytes": cached,
            "totalCpuTime": round(sample.health.process_cpu, 3),
            "cpuCapacity": self.cpus,
            "residentMemory": _resident_memory()}, sets

    @staticmethod
    def _track_set(t, found: dict, now_ms: int, subscribers: int,
                   live: tuple) -> dict:
        """`t` a track record, `found` the sample's sessions; `live`:
        objects dropped, of them expired, and their payload bytes, by the
        track's live subscriptions; those of ended ones are the
        track's."""
        from aiomoqt.media.analytics import label, metric_set
        ns, name = t.names[2], t.names[3]
        source = source_id = None
        if t.fabric_fed:
            source = "relay"
            # The fabric session that brought its newest stream.
            track = _tracks.get(t.key)
            fed = (None if track is None or id(track) != t.ident
                   else getattr(track.upstream, "feed_session", None))
            if fed is not None:
                source_id = label("relay-link", "fabric", fed)
        elif t.owner is not None:
            owner = found[t.owner]
            source = "relay" if owner.relay_peer else "publisher"
            n = owner.report_n
            source_id = None if n is None else label("session", n)
        # A track made again for the same name starts its counters over.
        return metric_set(
            "relay-track", label("relay-track", "/".join([*ns, name]),
                                 int(t.created * 1000)), now_ms,
            namespace=ns, trackName=name, source=source, sourceId=source_id,
            subscribers=subscribers, objectsReceived=t.objects_in,
            bytesReceived=t.bytes_in, objectsSent=t.objects_out,
            bytesSent=t.bytes_out,
            subscriberBytesSent=max(0, t.bytes_out - t.relay_bytes_out),
            objectsDropped=t.dropped_done + live[0],
            objectsExpired=t.expired_done + live[1],
            bytesDropped=t.dropped_payload_done + live[2],
            bytesExpired=t.expired_payload_done + live[3])

    def _links(self, links, now_ms: int, final: bool = False) -> list:
        """One set per --upstream, and per moq-fabric session; a fabric
        session gone since the last report once more, `down` and ended."""
        from aiomoqt.media.analytics import label, metric_set
        out, held = [], {}
        for ln in links:
            if ln.kind == "upstream":
                s = metric_set(
                    "relay-link", label("relay-link", ln.ref), now_ms,
                    sessionId=None if ln.n is None else label("session", ln.n),
                    state=ln.state, smoothedRtt=ln.rtt,
                    bytesSent=ln.bytes_sent, bytesReceived=ln.bytes_received)
            else:
                # The fabric is one source for all its sessions: what each
                # brought in is not told apart. Not a MoQT session: no
                # session set to name.
                s = metric_set(
                    "relay-link", label("relay-link", "fabric", ln.ref),
                    now_ms, state=ln.state, smoothedRtt=ln.rtt,
                    bytesSent=ln.bytes_sent)
                held[s["id"]] = s
            out.append(s)
        for k, last in self.links.items():
            if k not in held:
                gone = dict(last, timestamp=now_ms, state="down", ended=True)
                gone.pop("smoothedRtt", None)
                out.append(gone)
        if final:
            for s in out:
                if not s.get("ended"):
                    s.update(state="down", ended=True)
            held = {}
        self.links = held
        return out


def _debug_on() -> bool:
    return (get_log_level() or logging.INFO) <= logging.DEBUG


def _step_log_level() -> None:
    """SIGUSR1: aiomoqt logging INFO -> DEBUG -> TRACE -> INFO."""
    level = step_log_level()
    logger.info(f"RELAY: log level {logging.getLevelName(level)}")


def _fanout_on() -> bool:
    return _fanout and not _fanout_paused


def _log_fanout_on() -> None:
    logger.info("RELAY: fanout on" + (
        "" if _max_queue_age_s else ", but --max-queue-age 0 keeps "
        "subscribers with no OBJECT_DELIVERY_TIMEOUT or MAX_CACHE_DURATION "
        "on their lanes"))


def _set_fanout(on: bool) -> tuple[str, dict]:
    """POST /fanout: start or stop forming fanouts. Off ends every live
    fanout; on, each subgroup that starts afterwards can form one."""
    global _fanout, _fanout_paused
    if on:
        why = ("this aiopquic has no fanout()" if not _has_fanout()
               else "off with --trace-subscribers" if _trace_subscribers
               else None)
        if why:
            return "409 Conflict", {"fanout": False, "error": why}
        _fanout, _fanout_paused = True, False
        _log_fanout_on()
    else:
        _fanout_paused = True
        ended = sum(t._fanout_end_all("switched off")
                    for t in list(_tracks.values()))
        logger.info(f"RELAY: fanout off, {ended} fanouts ended")
    return "200 OK", {"fanout": _fanout_on()}


def _set_debug(on: bool) -> None:
    """POST /debug: aiomoqt logging at DEBUG, or back to INFO."""
    set_log_level(logging.DEBUG if on else logging.INFO)
    logger.info(f"RELAY: debug logging {'on' if on else 'off'}")


def _switch_op(name: str, method: str, body: bytes) -> tuple[str, dict]:
    """GET or POST /fanout or /debug. A POST sets the state its body
    gives, {"<name>": true|false}; the state it already has changes nothing."""
    current = _fanout_on() if name == "fanout" else _debug_on()
    if method == "GET":
        return "200 OK", {name: current}
    try:
        req = json.loads(body)
    except ValueError:
        req = None
    if not (isinstance(req, dict) and set(req) == {name} and type(req[name]) is bool):
        return "400 Bad Request", {
            name: current,
            "error": f'the body must be {{"{name}": true}} or {{"{name}": false}}'}
    if req[name] == current:
        return "200 OK", {name: current}
    if name == "fanout":
        return _set_fanout(req[name])
    _set_debug(req[name])
    return "200 OK", {name: _debug_on()}


# -- moq-fabric node (--peer / --peer-port) ---------------------------

# The relay's fabric node; None while the fabric is off.
_fabric = None
FABRIC_LABEL = "aiomoqt-relay"
# A learned announce outlives its last withdraw this long, so a redial or
# a path change does not end the tracks it covers.
FABRIC_WITHDRAW_GRACE_S = 3.0
# How often an announce lost with its source is checked: once the source
# is reachable again without it, it was withdrawn.
FABRIC_UNREACHABLE_CHECK_S = 1.0
# Redial delay for a lost fabric peer.
FABRIC_REDIAL_S = 2.0
# Wait for a fabric origin's reply to FETCH or TRACK_STATUS.
PEER_FETCH_TIMEOUT_S = 6.0
# Fabric events kept for GET /moq-fabric/events, and the most one answer
# carries.
FABRIC_EVENTS = 10_000
FABRIC_EVENTS_PAGE = 1000


def _fabric_covers(ns: tuple, name=None) -> bool:
    """The fabric announces `ns` (with `name`, that track)."""
    return _fabric is not None and _fabric.covers(ns, name)


def _fabric_excluded(ns) -> bool:
    """`ns` is a --fabric-local namespace or under one."""
    return any(_prefix_covers(p, ns) for p in _fabric_local)


def _fabric_fed(track) -> bool:
    return isinstance(_upstream_session(track), FabricSource)


def _fabric_changed() -> None:
    """Local publishers or tracks changed: resync the fabric soon."""
    if _fabric is not None:
        _fabric.changed()


def _publisher_encoding(session) -> int:
    """The moq-fabric encoding of a publisher session's MoQT draft."""
    prof = getattr(session, "_profile", None)
    try:
        return draft_encoding(prof.draft)
    except (AttributeError, ValueError):
        return DEFAULT_ENCODING


def _local_published(track) -> bool:
    """A live track a local session PUBLISHed."""
    if track.finished or track._closed:
        return False
    if track.pending_publish is not None:
        return _session_live(track.pending_publish[0])
    return _is_session(track.upstream) and _session_live(track.upstream)


def _subscribe_fabric(key, source):
    """Pull `key` from the fabric: SUBSCRIBE_INFO now, objects into a new
    fan-out deduplicated by Location; no Largest is known."""
    ns, name = key
    track = _RelayedTrack(key)
    track.attaching = True
    track.merge.multi = True
    pull = source.subscribe(ns, name)
    track.upstream = pull
    track.upstream_alias = pull.track_alias
    source.register_object_handler(pull.track_alias, track.on_object)
    source.register_stream_end_handler(pull.track_alias,
                                       track.on_stream_end)
    source.register_track_end_handler(
        pull.track_alias, lambda: _fabric_track_end(track, key))
    old = _tracks.get(key)
    if old is not None and old is not track:
        old.close()
    _tracks[key] = track
    peer_log.info(f"MESH: upstream established {ns_text(ns)} "
                  f"track={name_text(name)}, hash=0x{pull.track_alias:016x}")
    return track


def _fabric_track_end(track, key) -> None:
    """A node ended `key`: so does the track here, unless another node
    announces it too and may still publish it."""
    sources = 0 if _fabric is None else _fabric.sources(*key)
    if sources > 1:
        peer_log.info(f"MESH: one of {sources} nodes ended {track_text(key)}; "
                      f"keeping the track")
        return
    _upstream_done(track, key, None)


def _track_text(key) -> str:
    return f"{_ns_str(key[0])}/{_name_str(key[1])}"


def _same_announce(a, b) -> bool:
    return (a.namespace, a.name, a.is_namespace) == (b.namespace, b.name,
                                                     b.is_namespace)


async def _offer_from_fabric(key, session=None, request_id=None) -> None:
    """§9.5: a track the fabric announces by name is offered as a local
    PUBLISH is: pulled, then offered to each matching SUBSCRIBE_TRACKS
    subscriber, or to `session`'s `request_id` only. A track already
    relayed was offered when it arrived."""
    track = _tracks.get(key)
    if track is not None and _track_live(track):
        return
    if session is None and not any(_prefix_covers(prefix, key[0])
                                   for _s, prefix, _r in _track_subs):
        return
    track, _refusal = await _establish_upstream(*key)
    if track is None or not _fabric_fed(track):
        return
    if session is None:
        _offer_to_track_subs(track)
    elif _track_sub_admits(session, request_id, track):
        await _offer_track(session, track, key, request_id)


def _addr_text(host, port) -> str:
    return f"[{host}]:{port}" if ":" in str(host) else f"{host}:{port}"


class _Egress:
    """A local track the fabric subscribes to: its FabricTrack, one hop
    per session holding an SNS for it, and the fan-out the hops are
    downstreams of (None until established)."""

    __slots__ = ("key", "ftrack", "hops", "track", "timeout_ms")

    def __init__(self, key, ftrack):
        self.key = key
        self.ftrack = ftrack
        self.hops: dict = {}
        self.track = None
        self.timeout_ms = 0
        ftrack.begun = self._begun
        ftrack.queued = self._queued
        ftrack.on_take_over = self._take_over

    def _begun(self) -> set:
        return set() if self.track is None else set(self.track._opened)

    def _queued(self, sid, subgroups) -> bool:
        """The hop's lane still holds objects of `subgroups`."""
        hop = self.hops.get(sid)
        d = (None if hop is None or self.track is None
             else self.track.find(hop, None))
        lane = None if d is None else d.lane
        return lane is not None and (lane.busy or any(
            it[0].__class__ is not str and (it[0], it[4]) in subgroups
            for it in lane.items))

    def _take_over(self, sid, subgroups) -> None:
        """The session's hop goes on with subgroups it had left to
        another."""
        hop = self.hops.get(sid)
        if hop is not None and self.track is not None:
            self.track._unstop(id(hop), subgroups)


class _Fabric:
    """The relay's moq-fabric node and its bridges to the relay tables.

    Learned announces make `source` a publisher of what they cover, last
    in _publishers_for. Local announces and PUBLISHes become fabric
    announces; a learned subscribe to one is served from local publishers
    only, through a FabricHop per session holding its SNS. The relay's
    clients are all in scope 0; other scopes pass through the node only."""

    def __init__(self, node: FabricNode):
        self.node = node
        self.source = FabricSource(node)
        # AnnounceInfo.key -> learned scope 0 announce, held through its
        # withdraw grace.
        self.announced: dict = {}
        self._expiring: dict = {}
        # Keys of announces lost with their source, kept until it returns.
        self.unreachable: set = set()
        self._check = None
        # (ns, name) -> _Egress.
        self.egress: dict = {}
        self._attaching: set = set()
        self._sync_due = False
        # Fabric session id -> objects sent on its dropped hops.
        self._tx_objects: Counter = Counter()
        node.on_announce = self._on_announce
        node.on_subscribe = self._on_subscribe
        node.on_sns = self._on_sns
        # MoQT sessions with other nodes over node channels: FETCH and
        # TRACK_STATUS to the node that originates a track.
        self.peers = (PeerSessions(node, {
            MOQTMessageType.FETCH: _answered(_peer_request(_on_fetch)),
            MOQTMessageType.TRACK_STATUS:
                _answered(_peer_request(_on_track_status)),
        }) if node.channels is not None else None)

    async def start(self) -> None:
        await self.node.start()
        self.changed()

    async def stop(self) -> None:
        """node.stop() withdraws what this node originated and closes
        every session at once; then the hops close and the relay's
        fabric-fed tracks end downstream."""
        if self.peers is not None:
            self.peers.close()
        await self.node.stop()
        if self._check is not None:
            self._check.cancel()
        for e in list(self.egress.values()):
            for sid in list(e.hops):
                self._drop_hop(e, sid)
        self.egress.clear()
        self.source.close()
        _forget_session(self.source)

    # -- learned announces --------------------------------------------

    def _covering(self, ns: tuple, name=None):
        """The learned announces of `ns` (with `name`, that track)."""
        if _fabric_excluded(ns):
            return
        if name is not None and not isinstance(name, bytes):
            name = str(name).encode()
        for ann in self.announced.values():
            if ann.is_namespace:
                if ns[:len(ann.namespace)] == ann.namespace:
                    yield ann
            elif ann.namespace == ns and (name is None or ann.name == name):
                yield ann

    def covers(self, ns: tuple, name=None) -> bool:
        return next(self._covering(ns, name), None) is not None

    def sources(self, ns: tuple, name) -> int:
        """Nodes in reach that announce the track or its namespace."""
        return len({ann.source for ann in self._covering(ns, name)
                    if ann.key not in self.unreachable})

    def origins(self, ns: tuple, name) -> list:
        """Nodes in reach that originate the track: those announcing it,
        else those announcing the longest namespace covering it."""
        anns = [a for a in self._covering(ns, name)
                if a.key not in self.unreachable]
        named = [a.source for a in anns if not a.is_namespace]
        if named:
            return list(dict.fromkeys(named))
        longest = max((len(a.namespace) for a in anns), default=0)
        return list(dict.fromkeys(a.source for a in anns
                                  if len(a.namespace) == longest))

    async def origin_sessions(self, ns: tuple, name):
        """A MoQT session to each origin of the track that accepts one."""
        if self.peers is None:
            return
        for node_id in self.origins(ns, name):
            session = await self.peers.session(node_id)
            if session is not None:
                yield session

    async def track_status(self, ns: tuple, name):
        """The first origin's REQUEST_OK to TRACK_STATUS, else the last
        MOQTRequestError an origin failed it with (its `profile` set), or
        None without an origin session."""
        refusal = None
        async for session in self.origin_sessions(ns, name):
            req = session.track_status(ns, name)
            try:
                return await session._await_response(
                    req.request_id, timeout=PEER_FETCH_TIMEOUT_S)
            except MOQTRequestError as e:
                peer_log.info(f"MESH: track-status {ns_text(ns)} "
                              f"track={name_text(name)} from "
                            f"{node_id_format(session.fabric_node)}: {e}")
                e.profile = session._profile
                refusal = e
        return refusal

    def namespaces(self) -> list:
        return list({ann.namespace for ann in self.announced.values()})

    def track_keys(self, prefix) -> list:
        """(ns, name) of each track announced by name under `prefix`."""
        return list({(a.namespace, a.name) for a in self.announced.values()
                     if not a.is_namespace
                     and _prefix_covers(prefix, a.namespace)})

    def _on_announce(self, ann, present) -> None:
        if (ann.source == self.node.node_id or ann.scope_id
                or _fabric_excluded(ann.namespace)):
            return
        key = ann.key
        if present:
            timer = self._expiring.pop(key, None)
            if timer is not None:
                timer.cancel()
            self.unreachable.discard(key)
            # Another source of it replaces one lost unreachable.
            for k in [k for k in self.unreachable
                      if _same_announce(self.announced[k], ann)]:
                self.unreachable.discard(k)
                del self.announced[k]
            fresh = key not in self.announced
            self.announced[key] = ann
            if fresh:
                peer_log.info(f"MESH: announces "
                              f"{ns_text(ann.namespace)}"
                            + (" (namespace)" if ann.is_namespace
                               else f" track={name_text(ann.name)}")
                            + f" from {node_id_format(ann.source)}"
                            f" encoding={ann.encoding}")
                if ann.namespace not in _announced:
                    _announce_namespace(ann.namespace)
                if not ann.is_namespace:
                    _spawn(_offer_from_fabric((ann.namespace, ann.name)))
        elif (key in self.announced and key not in self._expiring
                and key not in self.unreachable):
            if self._reachable(ann.source):
                self._grace(key)
                return
            # Its tracks wait for a path back; our subscribes go out on it.
            self.unreachable.add(key)
            peer_log.info(f"MESH: source "
                          f"{node_id_format(ann.source)} unreachable; keeping "
                        f"{ns_text(ann.namespace)}"
                        + (f" track={name_text(ann.name)}" if ann.name
                           else "") + " until it returns")
            if self._check is None:
                self._check = asyncio.get_running_loop().call_later(
                    FABRIC_UNREACHABLE_CHECK_S, self._check_unreachable)

    def _reachable(self, node_id) -> bool:
        return any(node_id in s.nodes for s in self.node.connected())

    def _grace(self, key) -> None:
        self._expiring[key] = asyncio.get_running_loop().call_later(
            FABRIC_WITHDRAW_GRACE_S, self._expire, key)

    def _check_unreachable(self) -> None:
        """A source back without its announce withdrew it: the grace
        starts."""
        self._check = None
        for key in list(self.unreachable):
            ann = self.announced.get(key)
            if ann is None:
                self.unreachable.discard(key)
            elif self._reachable(ann.source):
                self.unreachable.discard(key)
                self._grace(key)
        if self.unreachable and not self.node._stopping:
            self._check = asyncio.get_running_loop().call_later(
                FABRIC_UNREACHABLE_CHECK_S, self._check_unreachable)

    def _expire(self, key) -> None:
        self._expiring.pop(key, None)
        ann = self.announced.pop(key, None)
        if ann is None:
            return
        peer_log.info(f"MESH: withdrew {ns_text(ann.namespace)}"
                    + (f" track={name_text(ann.name)}" if ann.name else "")
                    + f" from {node_id_format(ann.source)}")
        for tkey, track in list(_tracks.items()):
            if not _fabric_fed(track) or self.covers(*tkey):
                continue
            if track.fail_over(tkey):
                continue
            peer_log.info(f"MESH: {track_text(tkey)} no longer announced "
                          f"-> PUBLISH_DONE to {len(track.downstream)} "
                        f"subscriber(s)")
            track.finish(reason="fabric announce withdrawn")
            track.close()
            _drop_track(tkey, track)
        ns = ann.namespace
        if ns not in _announced and ns not in self.namespaces():
            _retract_namespace(ns)

    # -- local publishers to the fabric -------------------------------

    def changed(self) -> None:
        if not self._sync_due:
            self._sync_due = True
            asyncio.get_running_loop().call_soon(self.sync)

    def sync(self) -> None:
        self._sync_due = False
        if self.node._stopping:
            return
        self._sync_announces()
        self._sync_egress()

    def _sync_announces(self) -> None:
        """Announce each live local namespace and PUBLISHed track in its
        publisher's draft (a namespace: its first live holder's);
        withdraw the rest."""
        want = {}
        for ns, holders in _announced.items():
            live = [s for s in holders if _session_live(s)]
            if live and not _internal_ns(ns) and not _fabric_excluded(ns):
                want[(ns, b"", True)] = _publisher_encoding(live[0])
        for key, track in _tracks.items():
            if (not _internal_ns(key[0]) and not _fabric_excluded(key[0])
                    and _local_published(track)):
                pub = (track.pending_publish[0]
                       if track.pending_publish is not None
                       else track.upstream)
                want[(key[0], key[1], False)] = _publisher_encoding(pub)
        have = {(a.namespace, a.name, a.is_namespace)
                for a in self.node.originated_announces()}
        for ns, name, is_ns in [k for k in want if k not in have]:
            encoding = want[(ns, name, is_ns)]
            if self.node.announce(ns, name, encoding=encoding,
                                  track=not is_ns) is None:
                continue
            peer_log.info(f"MESH: announcing {ns_text(ns)}"
                          + (" (namespace)" if is_ns
                             else f" track={name_text(name)}")
                          + f", encoding={encoding}")
        for ns, name, is_ns in have - set(want):
            self.node.withdraw_announce(ns, name, track=not is_ns)
            peer_log.info(f"MESH: withdrew {ns_text(ns)}"
                          + ("" if is_ns else f" track={name_text(name)}"))

    def _on_subscribe(self, sub, present) -> None:
        self.changed()

    def _wanted(self) -> dict:
        """(ns, name) -> delivery timeout of each track a remote node
        subscribes to with Forward 1."""
        out: dict = {}
        for sub in self.node.remote_subscribes():
            if (sub.source == self.node.node_id or not sub.forward
                    or sub.scope_id or _fabric_excluded(sub.namespace)):
                continue
            key = (sub.namespace, sub.name)
            out[key] = _min_nonzero(out.get(key, 0), sub.delivery_timeout_ms)
        return out

    def _sync_egress(self) -> None:
        wanted = self._wanted()
        for key in [k for k in self.egress if k not in wanted]:
            self._unserve(key)
        for key, timeout_ms in wanted.items():
            e = self.egress.get(key)
            if e is not None:
                e.timeout_ms = timeout_ms
                if e.track is not None and _track_live(e.track):
                    continue
                e.track = None
            if key not in self._attaching:
                self._attaching.add(key)
                _spawn(self._serve(key, timeout_ms))

    async def _local_track(self, key):
        """The live fan-out of `key` local publishers feed, established
        if needed; None when there is none or the fabric feeds it."""
        ns, name = key
        track = _tracks.get(key)
        if track is not None and _track_live(track):
            if _fabric_fed(track):
                return None
            if track.pending_publish is not None:
                _answer_publish(track, forward=True)
            if track.upstream is not None:
                return track
        if not (_announcers(ns) or _upstreams):
            return None
        track, _refusal = await _establish_upstream(ns, name, local=True)
        if track is None or _fabric_fed(track):
            return None
        return track

    async def _serve(self, key, timeout_ms) -> None:
        try:
            track = await self._local_track(key)
        finally:
            self._attaching.discard(key)
        if track is None or key not in self._wanted() or self.node._stopping:
            return
        e = self.egress.get(key)
        if e is None:
            e = self.egress[key] = _Egress(key, self.node.publish(
                key[0], key[1], announce=False,
                encoding=_publisher_encoding(_upstream_session(track))))
        e.timeout_ms = timeout_ms
        e.track = track
        peer_log.info(f"MESH: serving {track_text(key)}")
        for hop in list(e.hops.values()):
            self._add_hop(e, hop)
        self._sync_hops(e)
        if track.attaching:
            track.attaching = False
            track._ensure_drain()
        _resume_paused(track)

    def _unserve(self, key) -> None:
        e = self.egress.pop(key, None)
        if e is None:
            return
        for sid in list(e.hops):
            self._drop_hop(e, sid)
        self.node.unpublish(e.ftrack)
        peer_log.info(f"MESH: {track_text(key)} no longer subscribed")

    def _on_sns(self, ftrack, session_id, sns) -> None:
        e = self.egress.get((ftrack.origin.namespace, ftrack.origin.name))
        if e is not None and e.ftrack is ftrack:
            self._sync_hops(e)

    def _sync_hops(self, e) -> None:
        """One hop per session holding an SNS of the track, or finishing
        what it began (FabricTrack.retiring)."""
        held = e.ftrack.origin.sns
        for sid in [sid for sid in e.hops if sid not in held
                    and not e.ftrack.retiring(sid)]:
            self._drop_hop(e, sid)
        for sid in held:
            if sid in e.hops:
                continue
            hop = FabricHop(self.node, e.ftrack, sid)
            if hop.closed:
                continue
            e.hops[sid] = hop
            if e.track is not None:
                self._add_hop(e, hop)

    def _add_hop(self, e, hop, start=None) -> None:
        """Join the fan-out live, or at group `start`."""
        track = e.track
        if track.find(hop, None) is not None or track.finished:
            return
        window = _UNFILTERED if start is None else ((start, 0), None)
        d = track.add_downstream(hop, hop.track_alias, None, window=window)
        d.timeout = e.timeout_ms
        d.restart = partial(self._restart_hop, e, hop)
        peer_log.info(f"MESH: session {hop.session_id} "
                      f"({self._peer_text(hop.session_id)}) joins "
                      f"{track_text(e.key)} "
                      + ("" if start is None else f"at group {start} ")
                      + f"-> fanout={len(track.downstream)}")
        self._hop_event("hop_joined", e, hop.session_id)
        _resume_paused(track)

    def _drop_hop(self, e, sid) -> None:
        hop = e.hops.pop(sid, None)
        if hop is None:
            return
        hop.close()
        if e.track is not None:
            self._leave(e, hop)

    def _leave(self, e, hop) -> None:
        """Take `hop` out of the fan-out."""
        sid, d = hop.session_id, e.track.find(hop, None)
        if d is not None:
            self._tx_objects[sid] += d.objects_sent
        e.track.drop_session(hop)
        peer_log.info(f"MESH: session {sid} leaves {track_text(e.key)} "
                      f"-> fanout={len(e.track.downstream)}")
        self._hop_event("hop_left", e, sid)

    def _restart_hop(self, e, hop) -> None:
        """Drop what a peer too far behind is owed and go on from the next
        group: moq-fabric has no message to end its subscribe."""
        live = e.track.largest
        e.track._reset_streams(hop, float("inf"),
                               StreamResetCode.TOO_FAR_BEHIND)
        self._leave(e, hop)
        self._add_hop(e, hop, None if live is None else live[0] + 1)

    def _hop_event(self, kind, e, sid) -> None:
        self.node.record(kind, self.node.sessions.get(sid),
                         track=_track_text(e.key),
                         hash=f"0x{e.ftrack.fullname_hash:016x}",
                         fanout=len(e.track.downstream))

    def track_dropped(self, key, track) -> None:
        e = self.egress.get(key)
        if e is not None and e.track is track:
            e.track = None

    # -- peers ---------------------------------------------------------

    def _peer_text(self, sid) -> str:
        s = self.node.sessions.get(sid)
        return s.peer if s is not None else "?"

    # -- report --------------------------------------------------------

    def _hops(self):
        """(fabric session id, its downstream, egress key) per live hop."""
        for e in list(self.egress.values()):
            if e.track is None:
                continue
            for sid, hop in list(e.hops.items()):
                d = e.track.find(hop, None)
                if d is not None:
                    yield sid, d, e.key

    def _peer_rows(self) -> list:
        """node.peer_table() rows with moq-fabric's metric meanings:
        `metric` the session's configured metric (0 unset), `node_metric`
        the one this node advertises on it, `remote_metric` the peer's
        latest advertised."""
        keys = ("host", "port", "session", "origin", "alpn", "status",
                "identified",
                "contact", "remote_node_id", "srtt_us", "connect_time_us",
                "subscribe_tracks", "publishes", "active_streams",
                "tx_streams", "rx_streams", "tx_bytes", "rx_bytes",
                "tx_datagrams", "rx_datagrams", "tx_msgs", "rx_msgs",
                "tx_ctrl_bytes", "rx_ctrl_bytes")
        node = self.node
        for s in node.connected():
            node.sample_srtt(s)
        tx = Counter(self._tx_objects)
        for sid, d, _key in self._hops():
            tx[sid] += d.objects_sent
        rows = []
        for row in node.peer_table():
            out = {k: row[k] for k in keys}
            sid = row["session"]
            remote = self._remote_info(sid)
            if sid is None:
                out["metric"] = node._peer_metric.get(
                    (row["host"], row["port"]), 0)
                out["node_metric"] = max(out["metric"], node.local.metric)
            else:
                out["metric"] = node._session_metric.get(sid, 0)
                out["node_metric"] = node.advertised_metric(sid)
            out["remote_metric"] = remote.metric if remote else None
            out["node_type"] = (node_type_text(remote.node_type)
                                if remote else None)
            out["tx_objects"] = tx[sid] if sid is not None else 0
            out["rx_objects"] = self._rx_objects(sid)
            rows.append(out)
        return rows

    def _remote_info(self, sid):
        """The peer's latest NodeInfo for itself on session `sid`."""
        s = self.node.sessions.get(sid) if sid is not None else None
        if s is None or s.remote is None:
            return None
        rec = s.nodes.get(s.remote.node_id)
        return rec.body if rec is not None else s.remote

    def _rx_objects(self, sid) -> int:
        if sid is None:
            return 0
        return sum(p.per_session[sid] for p in self.source._pulls.values())

    def _closed_rows(self) -> list:
        """Closed sessions the node keeps (MAX_CLOSED_SESSIONS)."""
        rows = []
        for s in list(self.node.sessions.values()):
            if s.state != "closed":
                continue
            remote = s.remote
            rows.append({
                "session": s.id, "peer": s.peer,
                "origin": "dialed" if s.dialer else "accepted",
                "contact": remote.contact if remote else None,
                "remote_node_id": (node_id_format(remote.node_id)
                                   if remote else None),
                "up_unix_ns": s.start_unix_ns,
                "closed_unix_ns": s.closed_stamp[1] if s.closed_stamp
                else None,
                "reason": s.close_reason,
                "tx_objects": self._tx_objects[s.id],
                "rx_objects": self._rx_objects(s.id),
                "rx_streams": sum(f.streams for f in s.flows.values()),
                "rx_bytes": sum(f.bytes for f in s.flows.values()),
                "tx_msgs": dict(s.tx_msgs), "rx_msgs": dict(s.rx_msgs),
                "tx_ctrl_bytes": s.tx_ctrl_bytes,
                "rx_ctrl_bytes": s.rx_ctrl_bytes})
        return rows

    def _node_rows(self) -> list:
        """Each node's best route, with every connected session's route to
        it as `candidates`."""
        node = self.node
        if node.transit is None:
            return []

        def metric(sid, info):
            return (info.sum_metric() + node.advertised_metric(sid)
                    - node.local.metric)
        candidates: dict = {}
        for s, rec in node.learned_nodes():
            if s.state == "connected":
                info = rec.body
                candidates.setdefault(info.node_id, []).append({
                    "session": s.id, "peer": s.peer,
                    "path_metric": metric(s.id, info),
                    "hops": len(info.path) + 1})
        rows = []
        for n, sid, info in sorted(node.transit.routes()):
            s = node.sessions.get(sid)
            rows.append({"node_id": node_id_format(n),
                         "contact": info.contact,
                         "best_peer": s.peer if s is not None else None,
                         "best_session": sid,
                         "path_metric": metric(sid, info),
                         "hops": len(info.path) + 1,
                         "candidates": sorted(
                             candidates.get(n, []),
                             key=lambda c: (c["path_metric"], c["hops"],
                                            c["session"]))})
        return rows

    def _transit_rows(self) -> list:
        """One row per ingress SNS and track it carried (None before its
        first data): that track's streams and bytes; `egress` is the
        SNS's, the same on each of its rows."""
        node = self.node
        if node.transit is None:
            return []
        rows = []
        for ing in list(node.transit.ingress.values()):
            s = node.sessions.get(ing.session_id)
            egress = []
            for sid, eg in ing.egress.items():
                out = node.sessions.get(sid)
                egress.append({
                    "peer": out.peer if out is not None else None,
                    "session": sid,
                    "sns_id": eg.sns.sns_id,
                    "nodes": [node_id_format(n) for n in eg.sns.nodes],
                    "bytes": eg.bytes})
            for t in sorted(ing.hashes) or [None]:
                streams, nbytes = ing.hashes.get(t, (0, 0))
                rows.append({
                    "scope": None if t is None else t[0],
                    "fullname_hash": None if t is None else f"0x{t[1]:016x}",
                    "ingress": s.peer if s is not None else None,
                    "ingress_session": ing.session_id,
                    "sns_id": ing.sns.sns_id, "local": ing.local,
                    "egress": egress, "streams": streams,
                    "bytes": nbytes})
        return rows

    def _held_on(self, table, key) -> list:
        """Ids of the live sessions holding `key` in `table`."""
        return [s.id for s in list(self.node.sessions.values())
                if s.state != "closed" and key in getattr(s, table)]

    def _announce_rows(self) -> list:
        node = self.node
        now = asyncio.get_running_loop().time()
        rows = []
        for a in node.originated_announces():
            rows.append((a, "local", None, []))
        for key, a in self.announced.items():
            timer = self._expiring.get(key)
            if timer is not None:
                rows.append((a, "withdrawing",
                             round(max(0.0, timer.when() - now), 3),
                             self._held_on("announces", key)))
            else:
                rows.append((a, "unreachable" if key in self.unreachable
                             else "live", None,
                             self._held_on("announces", key)))
        return [{"namespace": _ns_str(a.namespace), "name": _name_str(a.name),
                 "source": node_id_format(a.source),
                 "kind": "namespace" if a.is_namespace else "track",
                 "scope": a.scope_id,
                 "encoding": a.encoding, "state": state, "grace_s": grace,
                 "learned_on": held} for a, state, grace, held in rows]

    def _track_rows(self) -> list:
        served: dict = {}
        for sid, d, key in self._hops():
            served.setdefault(key, []).append(
                {"session": sid, "objects_sent": d.objects_sent})
        rows = []
        for key, t in list(_tracks.items()):
            fed = _fabric_fed(t)
            pull = t.upstream if fed else None
            rows.append({
                "namespace": _ns_str(key[0]), "name": _name_str(key[1]),
                "fullname_hash":
                    f"0x{track_hashes(key[0], key[1]).fullname:016x}",
                "local_viewers": sum(1 for d in t.downstream
                                     if d.forward and not isinstance(
                                         d.session, FabricHop)),
                "fabric": ("none" if not fed
                           else "paused" if t.paused else "subscribed"),
                "objects_in": t._objects_in,
                "feed_session": getattr(pull, "feed_session", None),
                "served_to": served.get(key, [])})
        return rows

    def report(self) -> dict:
        node = self.node
        subs = [*node.originated_subscribes(), *node.remote_subscribes()]
        return {
            "node_id": node_id_format(node.node_id),
            "label": node.local.contact,
            "metric": node.local.metric,
            "listen": node.listen_text(),
            "node_type": node_type_text(node.local.node_type),
            "start_unix_ns": node.start_unix_ns,
            "latest_event": node.event_seq,
            "control": node.control_totals(),
            "peers": self._peer_rows(),
            "closed_sessions": self._closed_rows(),
            "nodes": self._node_rows(),
            "announces": self._announce_rows(),
            "subscribes": [{"namespace": _ns_str(s.namespace),
                            "name": _name_str(s.name),
                            "source": node_id_format(s.source),
                            "scope": s.scope_id,
                            "fullname_hash": f"0x{s.fullname_hash:016x}",
                            "learned_on": self._held_on("subscribes", s.key)}
                           for s in subs],
            "transit": self._transit_rows(),
            "tracks": self._track_rows(),
            "peer_sessions": (self.peers.sessions()
                              if self.peers is not None else None),
        }

    def events(self, query: str) -> tuple:
        """GET /moq-fabric/events?since=N: (HTTP status, body)."""
        q = urllib.parse.parse_qs(query)
        try:
            since = int(q.get("since", ["0"])[-1])
        except ValueError:
            return "400 Bad Request", {"error": "since: an event_seq"}
        node = self.node
        events = node.events_since(since, FABRIC_EVENTS_PAGE)
        return "200 OK", {
            "start_unix_ns": node.start_unix_ns,
            "next": events[-1]["event_seq"] if events else max(since, 0),
            "latest": node.event_seq, "dropped": node.events_dropped,
            "events": events}


async def _start_fabric(*, peers=(), port=MOQ_FABRIC_PORT, bind=None,
                        cert=None, key=None, node_id=None,
                        label=FABRIC_LABEL, metric=DEFAULT_NODE_METRIC,
                        **node_kw) -> _Fabric:
    """Start the relay's fabric node: dial `peers`, listen on `port`
    (0: do not)."""
    global _fabric
    node_kw.setdefault("redial_interval", FABRIC_REDIAL_S)
    node_kw.setdefault("event_ring", FABRIC_EVENTS)
    node = FabricNode(node_id=node_id, label=label, metric=metric,
                      bind=bind, port=port, cert=cert, key=key,
                      transit=True, **node_kw)
    for host, peer_port in peers:
        node.add_peer(host, peer_port)
    fabric = _Fabric(node)
    _fabric = fabric
    try:
        await fabric.start()
    except BaseException:
        _fabric = None
        await node.stop()
        raise
    return fabric


def _peer_idle_kw(idle) -> dict:
    """FabricNode idle_timeout and keep_alive_interval for
    --peer-idle-timeout."""
    if idle is None:
        return {}
    return {"idle_timeout": idle,
            "keep_alive_interval": min(FABRIC_KEEPALIVE_S, idle / 3)}


async def _stop_fabric() -> None:
    """Withdraw from the fabric and close its sessions."""
    global _fabric
    fabric, _fabric = _fabric, None
    if fabric is not None:
        await fabric.stop()
        peer_log.info("MESH: node stopped")


def _fabric_peer_op(fabric, query: str) -> tuple:
    """POST /moq-fabric/peer: (HTTP status, body)."""
    q = {k: v[-1] for k, v in urllib.parse.parse_qs(query).items()}
    op, host = q.get("op"), q.get("host")
    try:
        port = int(q["port"])
        metric = int(q["metric"]) if "metric" in q else None
    except (KeyError, ValueError):
        return "400 Bad Request", {"error": "host, port and metric: numbers"}
    if (not host or not 0 < port < 65536
            or (metric is not None and metric < 0)
            or op not in ("add", "remove", "metric", "restart")
            or (op == "metric" and metric is None)):
        return "400 Bad Request", {
            "error": "op=add|remove|metric|restart&host=H&port=P"
                     "[&metric=M]"}
    if "/" in host:
        return "400 Bad Request", {
            "error": f"host {host!r}: a name or address, not a URL"}
    node = fabric.node
    try:
        if op == "add":
            if not node.add_peer(host, port, metric):
                return "409 Conflict", {
                    "error": f"duplicate peer {_addr_text(host, port)}"}
            peer_log.info(f"MESH: peer {_addr_text(host, port)} added"
                          + ("" if (host, port) in node.peers else
                             "; accepted from that host, dialed once that "
                             "session closes"))
        elif op == "remove":
            if not node.remove_peer(host, port):
                return "404 Not Found", {"error": "no such peer"}
            peer_log.info(f"MESH: peer {_addr_text(host, port)} removed")
        elif op == "restart":
            if not node.restart_peer(host, port):
                return "404 Not Found", {"error": "no such peer"}
            peer_log.info(f"MESH: peer {_addr_text(host, port)} restarted")
        elif not node.set_peer_metric(host, port, metric):
            return "404 Not Found", {"error": "no such peer"}
    except ValueError as e:
        # The host has several peers and none at this port.
        return "409 Conflict", {"error": str(e)}
    node.record("peer_op", op=op, peer=_addr_text(host, port), metric=metric)
    return "200 OK", {"ok": True}


def _sent_fields(d) -> dict:
    return {"objects_sent": d.objects_sent, "bytes_sent": d.bytes_sent,
            "largest_sent": list(d.largest_sent) if d.largest_sent else None}


# GET /sessions: path_quality() fields in picoquic's units (bytes, bytes/s,
# packets), and its µs RTTs in ms as rtt_ms, rtt_min_ms and rtt_max_ms.
_PATH_QUALITY_RTTS = ("rtt", "rtt_min", "rtt_max")
_PATH_QUALITY_KEYS = ("cwin", "bytes_in_transit", "pacing_rate", "sent",
                      "lost", "timer_losses", "spurious_losses",
                      "bytes_sent", "bytes_received", "cc_state", "cc_param")


def _sessions_report() -> dict:
    """GET /sessions: each live session's transport state now and, with
    --trace-subscribers, what each of its subscriptions was sent."""
    subs: dict = {}
    if _trace_subscribers:
        for key, t in list(_tracks.items()):
            track = "\x1f".join((_ns_str(key[0]), _name_str(key[1])))
            for d in t.downstream:
                lane = d.lane
                subs.setdefault(id(d.session), []).append({
                    "track": track, **_sent_fields(d),
                    "lane_bytes": (lane.bytes + lane.replay_bytes
                                   if lane else 0),
                    "lane_tx_bytes": lane.tx_bytes if lane else 0,
                    "shed_objects": lane.shed if lane else 0,
                    "lane_expired": lane.expired if lane else 0})
    rows = []
    for info in list(_sessions.values()):
        s = info["session"]
        if not _session_live(s) or _internal_session(info):
            continue
        pq = _path_quality(s)
        row = {"id": info["id"], "addr": relay_status.display_addr(_addr_of(s)),
               "transport": _transport(s), "draft": _draft(s),
               **{f"{k}_ms": round(pq[k] / 1000, 1) if pq.get(k) else None
                  for k in _PATH_QUALITY_RTTS},
               **{k: pq.get(k) for k in _PATH_QUALITY_KEYS}}
        if _trace_subscribers:
            row["subscriptions"] = subs.get(id(s), [])
        rows.append(row)
    return {"time": time.time(), "trace_subscribers": _trace_subscribers,
            "sessions": rows}


# Longest request body the control socket reads.
CONTROL_BODY_MAX = 16384


async def _on_control(reader, writer) -> None:
    """One HTTP/1.1 request on the control socket."""
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5.0)
        line, *fields = head.decode("latin-1").split("\r\n")
        method, path = line.split(" ")[:2]
        target = urllib.parse.urlsplit(path)
        fabric = _fabric
        if path == "/sessions" and method == "GET":
            status, body = "200 OK", _sessions_report()
        elif target.path.startswith("/moq-fabric") and fabric is None:
            status, body = "404 Not Found", {"error": "the fabric is off"}
        elif target.path == "/moq-fabric" and method == "GET" and fabric:
            status, body = "200 OK", fabric.report()
        elif target.path == "/moq-fabric/peer" and method == "POST" and fabric:
            status, body = _fabric_peer_op(fabric, target.query)
        elif (target.path == "/moq-fabric/events" and method == "GET"
              and fabric):
            status, body = fabric.events(target.query)
        elif target.path == "/gc" and method == "GET":
            top = urllib.parse.parse_qs(target.query).get("top", ["40"])[0]
            if top.isdigit():
                status, body = "200 OK", relay_status.gc_census(int(top))
            else:
                status, body = "400 Bad Request", {"error": "top: a count"}
        elif (path == "/drain" and method in ("GET", "POST", "DELETE")
              or path in ("/fanout", "/debug") and method in ("GET", "POST")):
            named = {k.strip().lower(): v.strip() for k, _, v in
                     (f.partition(":") for f in fields)}
            size = named.get("content-length", "0")
            if "transfer-encoding" in named or not size.isdecimal():
                status, body = "400 Bad Request", {
                    "error": "a body needs a Content-Length"}
            elif int(size) > CONTROL_BODY_MAX:
                status, body = "413 Content Too Large", {
                    "error": "the body is too long"}
            else:
                data = await asyncio.wait_for(
                    reader.readexactly(int(size)), 5.0)
                status, body = (_drain_op(method, data) if path == "/drain"
                                else _switch_op(path[1:], method, data))
        else:
            status, body = "404 Not Found", {"error": "not found"}
        data = json.dumps(body).encode()
        writer.write(f"HTTP/1.1 {status}\r\nContent-Type: application/json"
                     f"\r\nContent-Length: {len(data)}\r\n"
                     f"Connection: close\r\n\r\n".encode() + data)
        await writer.drain()
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError,
            asyncio.TimeoutError, ValueError, ConnectionError):
        pass
    finally:
        writer.close()


async def _serve_control(path: str) -> None:
    """The --control socket; world-writable, for a proxy in another
    container. Its parent directory decides who can reach it."""
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
    server = await asyncio.start_unix_server(_on_control, path=path)
    os.chmod(path, 0o666)
    _background.add(server)
    logger.info(f"RELAY: control socket {path}")


# Default drain wait with a --goaway-uri successor, and without one.
DRAIN_TIMEOUT_S = 5.0
DRAIN_TIMEOUT_NO_URI_S = 2.0
# How long a client sent on to a drain's destination may stay.
REDIRECT_S = 2.0
# Longest POST /drain timeout.
DRAIN_MAX_MS = 86_400_000


def _shutdown_reason(uri: str) -> str:
    """Reason Phrase for a shutdown close; GOAWAY carries the successor URI."""
    return "relay shutting down" if uri else "relay restarting"


def _setup_done(session) -> bool:
    fut = getattr(session, "_moqt_session_setup", None)
    return (fut is not None and fut.done() and not fut.cancelled()
            and fut.result() is True)


async def _wait_closed(sessions, timeout: float) -> None:
    """Wait up to `timeout` for closed sessions' connections to leave."""
    done = [getattr(s, "_cnx_closed", None) or getattr(s, "_closed", None)
            for s in sessions]
    waits = [asyncio.ensure_future(ev.wait()) for ev in done
             if ev is not None]
    if waits:
        _, pending = await asyncio.wait(waits, timeout=timeout)
        for w in pending:
            w.cancel()


# Bound on retries while a transport's TX event ring is full.
REFUSE_RETRIES = 50
REFUSE_RETRY_S = 0.01


async def _refuse_connections(handles) -> None:
    """Have each listener's transport refuse new connections; existing
    ones keep running."""
    transports = {}
    for h in handles:
        for t in _transports_of(h):
            transports[id(t)] = t
    for t in transports.values():
        refuse = getattr(t, "set_max_connections", None)
        if refuse is None:
            logger.debug("RELAY: aiopquic lacks set_max_connections")
            return
        try:
            for _ in range(REFUSE_RETRIES):
                if refuse(0) == 0:
                    break
                await asyncio.sleep(REFUSE_RETRY_S)
            else:
                logger.warning("RELAY: refusing new connections: TX event "
                               "ring full")
        except (ConnectionError, ValueError):
            logger.debug("RELAY: refusing new connections failed",
                         exc_info=True)
    if transports:
        logger.info("RELAY: refusing new connections")


class _Drain:
    """Moves the clients off this relay. Each session gets a GOAWAY, to
    `uri` if given, and is closed with GOAWAY_TIMEOUT if it is still here
    after `timeout` seconds. Clients that connect meanwhile are refused, or
    with `redirect` sent on to `uri`, until cancel()."""

    def __init__(self, servers, uri: str, timeout: float, reason: str,
                 redirect: bool = False):
        self.servers, self.uri, self.reason = servers, uri, reason
        self.redirect = redirect and bool(uri)
        self.active = True
        self.forced = self.redirected = 0
        # The sessions open when it started and still here.
        self.held: set = set()
        # Those that connected since: the timer that closes each, None
        # while its SETUP is outstanding.
        self.sent_on: dict = {}
        # Set once they have all left or been closed.
        self.gone = asyncio.Event()
        self._loop = asyncio.get_running_loop()
        self.timeout = timeout
        self.deadline = self._loop.time() + timeout
        self._timer = None

    def start(self, why: str) -> None:
        if not self.redirect:
            for srv in self.servers:
                srv.refuse_sessions(self.reason)
        for srv in self.servers:
            for s in list(srv._live):
                if not _session_live(s):
                    continue
                if _setup_done(s):
                    self.held.add(s)
                elif self.redirect:
                    self.arrived(s)
                else:
                    srv.refuse(s)
        logger.info(f"RELAY: draining {len(self.held)} sessions on {why}, "
                    f"GOAWAY {'to ' + self.uri if self.uri else 'to this address'}"
                    f", up to {self.timeout:g} s")
        for s in list(self.held):
            s._moqt_session_closed.add_done_callback(partial(self._left, s))
            self._send_away(s, self.timeout)
        if self.held:
            self._timer = self._loop.call_at(self.deadline, self._expire)
        else:
            self._all_gone()

    def _send_away(self, session, timeout: float) -> None:
        """GOAWAY, unless it had one already: a session takes only one.
        Collection by PUBLISH stops."""
        if _client_reports is not None:
            _client_reports.stop(session)
        try:
            session.drain()
            if not session._goaway_sent:
                session.goaway(self.uri, timeout=timeout)
        except Exception:
            logger.debug("RELAY: GOAWAY failed", exc_info=True)

    def arrived(self, session) -> None:
        """Send on a client that connects during the drain: its SETUP
        completes, for the GOAWAY, and no request of it is served."""
        session.drain(everything=True)
        self.sent_on[session] = None
        session._moqt_session_setup.add_done_callback(
            partial(self._send_on, session))
        session._moqt_session_closed.add_done_callback(
            lambda _closed: self.sent_on.pop(session, None))

    def _send_on(self, session, _setup) -> None:
        if (session not in self.sent_on or not _setup_done(session)
                or not _session_live(session)):
            return
        self.redirected += 1
        self._send_away(session, REDIRECT_S)
        self.sent_on[session] = self._loop.call_later(
            REDIRECT_S, self._close, session)

    def _close(self, session) -> None:
        try:
            if _session_live(session):
                session.close(SessionCloseCode.GOAWAY_TIMEOUT, self.reason)
        except Exception:
            logger.debug("RELAY: closing a session failed", exc_info=True)

    def _left(self, session, _closed) -> None:
        self.held.discard(session)
        if not self.held and self.active:
            self._all_gone()

    def _all_gone(self) -> None:
        if self.gone.is_set():
            return
        if self._timer is not None:
            self._timer.cancel()
        if not self.forced:
            logger.info("RELAY: drained, all sessions gone")
        self.gone.set()

    def _expire(self) -> None:
        self.forced = len(self.held)
        logger.info(f"RELAY: drain timed out, {self.forced} sessions left")
        for s in list(self.held):
            self._close(s)
        self.held.clear()
        self._all_gone()

    def stop(self) -> list:
        """No further GOAWAY, deadline or redirect. Returns the sessions
        still here."""
        self.active = False
        here = [*self.held, *self.sent_on]
        for timer in (self._timer, *self.sent_on.values()):
            if timer is not None:
                timer.cancel()
        self.sent_on.clear()
        return here

    def cancel(self) -> None:
        """Take clients again, and the requests of those still here."""
        here = self.stop()
        for srv in self.servers:
            srv.accept_sessions()
        for s in here:
            s.resume()
        logger.info(f"RELAY: drain cancelled, {len(here)} sessions still "
                    f"here")

    def report(self) -> dict:
        left = max(0.0, self.deadline - self._loop.time())
        return {"state": "drained" if self.gone.is_set() else "draining",
                "sessions": len(self.held),
                "remaining_ms": 0 if self.gone.is_set() else int(left * 1000),
                "forced": self.forced, "redirected": self.redirected,
                "destination": self.uri}


async def _drain(servers, uri: str, timeout: float, why: str) -> None:
    """Drain for a shutdown, refusing new sessions; returns once every
    session has left or been closed at the deadline."""
    drain = _Drain(servers, uri, timeout, _shutdown_reason(uri))
    drain.start(why)
    held = set(drain.held)
    await drain.gone.wait()
    if drain.forced:
        await _wait_closed(held, 1.0)


# The drain POST /drain started, and what it uses: the servers, none
# before they listen and while the relay stops, and the default destination
# and timeout (s).
_draining: "_Drain | None" = None
_drain_args: tuple = ((), "", DRAIN_TIMEOUT_S)


def _drain_request(body: bytes) -> tuple[str, float]:
    """(destination, timeout in seconds) of a POST /drain body; ValueError
    says what is wrong with it."""
    _servers, uri, timeout = _drain_args
    try:
        req = json.loads(body) if body.strip() else {}
    except ValueError:
        raise ValueError("the body is not JSON") from None
    if not isinstance(req, dict):
        raise ValueError("the body is not a JSON object")
    unknown = sorted(set(req) - {"destination", "timeout_ms"})
    if unknown:
        raise ValueError(f"unknown field {unknown[0]!r}")
    if "timeout_ms" in req:
        ms = req["timeout_ms"]
        if type(ms) is not int or not 1 <= ms <= DRAIN_MAX_MS:
            raise ValueError(f"timeout_ms: 1 to {DRAIN_MAX_MS}")
        timeout = ms / 1000
    if "destination" in req:
        uri = req["destination"]
        why = goaway_uri_fault(uri)
        if why:
            raise ValueError(f"destination: {why}")
    return uri, timeout


def _drain_op(method: str, body: bytes) -> tuple[str, dict]:
    """GET, POST or DELETE /drain. A repeated POST changes nothing."""
    global _draining
    if not _drain_args[0]:
        return "409 Conflict", {"error": "the relay is starting or stopping"}
    if method == "POST" and _draining is None:
        try:
            uri, timeout = _drain_request(body)
        except ValueError as e:
            return "400 Bad Request", {"error": str(e)}
        _draining = _Drain(_drain_args[0], uri, timeout, "relay draining",
                           redirect=True)
        _draining.start("POST /drain")
    elif method == "DELETE" and _draining is not None:
        _draining.cancel()
        _draining = None
    return "200 OK", ({"state": "accepting"} if _draining is None
                      else _draining.report())


def _take_session_analytics(args) -> None:
    """--session-analytics and its settings, for _build_server."""
    global _session_analytics, _session_analytics_interval_s
    global _session_analytics_sets, _session_analytics_delivery
    global _collect_sets
    from aiomoqt.media.analytics import report_interval_ms
    try:
        report_interval_ms(args.session_analytics_interval)
    except ValueError:
        sys.exit("error: --session-analytics-interval must be finite, "
                 "1 ms or more (rounded to whole ms)")
    _session_analytics = args.session_analytics
    _session_analytics_interval_s = args.session_analytics_interval
    _session_analytics_sets = args.session_analytics_sets
    _session_analytics_delivery = args.session_analytics_delivery
    _collect_sets = args.collect_session_analytics_sets


async def main():
    global _catalog_probe, _pause_after, _max_queue_age_s, _trace_subscribers
    global _upstream_resubscribe
    global _active_rules, _fanout, _fabric_local
    global _draining, _drain_args, _status, _serving
    args = parse_args()
    if (args.collect_session_analytics and args.otlp is None
            and not args.records_file):
        sys.exit("error: --collect-session-analytics needs --otlp or "
                 "--records-file")
    if (args.collect_session_analytics in ("publish", "publish-then-subscribe")
            and not args.session_analytics):
        sys.exit(f"error: --collect-session-analytics "
                 f"{args.collect_session_analytics} needs --session-analytics, "
                 f"whose reports ask for the clients'")
    _trace_subscribers = args.trace_subscribers
    _take_session_analytics(args)
    if args.fanout and not _has_fanout():
        sys.exit("error: --fanout needs aiopquic with fanout() "
                 "(aiopquic.fanout); this aiopquic has none")
    _fanout = args.fanout and not _trace_subscribers
    _catalog_probe = args.catalog_probe
    _active_rules = args.active_tracks
    _fabric_local = tuple(args.fabric_local)
    if args.pause_after < 0:
        sys.exit("error: --pause-after must be 0 or above")
    _pause_after = args.pause_after
    if args.max_queue_age < 0:
        sys.exit("error: --max-queue-age must be 0 or above")
    _max_queue_age_s = args.max_queue_age / 1000
    _upstream_resubscribe = args.upstream_resubscribe
    if args.startup_hold < 0:
        sys.exit("error: --startup-hold must be 0 or above")
    speaks = sorted(int(d) for d in MOQTDraft)
    wanted = args.draft if isinstance(args.draft, list) else [args.draft]
    if any(d not in speaks for d in wanted):
        sys.exit(f"error: draft {','.join(map(str, wanted))} not supported; "
                 f"aiomoqt speaks {speaks}")
    log_level = apply_logging(args, default=logging.INFO)
    logging.basicConfig(
        level=log_level, stream=sys.stderr,
        format=LOG_FORMAT,
    )
    if args.log_dir:
        _start_log_dir(args.log_dir)
    if args.otlp_stats_interval < 0:
        sys.exit("error: --otlp-stats-interval must be 0 or above")
    if args.records_file:
        _start_records(args)
    if args.otlp is not None or _records is not None:
        _start_otlp(args)
    asyncio.get_running_loop().add_signal_handler(signal.SIGUSR1,
                                                  _step_log_level)
    if args.control:
        try:
            await _serve_control(args.control)
        except OSError as e:
            sys.exit(f"error: --control {args.control}: {e.strerror or e}")
    logger.info(f"RELAY: start {_versions_line()} pid {os.getpid()}")
    _log_config_ignored(args)
    if _fanout:
        _log_fanout_on()

    cert = args.cert or find_cert(server_cert_dirs())
    key = args.key or find_key(cert, SERVER_KEY_NAMES)
    if not cert or not key:
        print("Error: TLS certificate required. Use --cert and --key, or "
              "place cert.pem and key.pem in /certs or ~/.local/share/moqt",
              file=sys.stderr)
        sys.exit(2)

    if args.dual and (args.quic or args.quic_port is not None):
        print("Error: --dual excludes --quic/--quic-port (one port "
              "serves both transports)", file=sys.stderr)
        sys.exit(2)

    if not 0 < args.max_inflight_bytes < args.stream_ring_cap:
        print("Error: --max-inflight-bytes must be above 0 and below "
              "--stream-ring-cap", file=sys.stderr)
        sys.exit(2)
    if args.cache_bytes <= 0:
        print("Error: --cache-bytes must be above 0", file=sys.stderr)
        sys.exit(2)
    if args.drain_timeout < 0:
        print("Error: --drain-timeout must be 0 or more", file=sys.stderr)
        sys.exit(2)
    global CACHE_BUDGET_BYTES, CACHE_BYTES, STREAM_SCHEDULING
    CACHE_BUDGET_BYTES = args.cache_bytes
    CACHE_BYTES = CACHE_BUDGET_BYTES // 8
    if (args.max_namespaces_per_session <= 0
            or args.max_subscriptions_per_session <= 0):
        print("Error: --max-namespaces-per-session and "
              "--max-subscriptions-per-session must be above 0",
              file=sys.stderr)
        sys.exit(2)
    if args.max_subscribers < 0:
        print("Error: --max-subscribers must be 0 or more", file=sys.stderr)
        sys.exit(2)
    if args.idle_timeout is not None and args.idle_timeout <= 0:
        print("Error: --idle-timeout must be above 0", file=sys.stderr)
        sys.exit(2)
    if args.peer_port is not None and not 0 <= args.peer_port < 65536:
        sys.exit("error: --peer-port must be 0 to 65535")
    if args.peer_idle_timeout is not None and args.peer_idle_timeout <= 0:
        sys.exit("error: --peer-idle-timeout must be above 0")
    if args.node_metric < 0:
        sys.exit("error: --node-metric must be 0 or above")
    try:
        fabric_id, fabric_label = parse_identity(args.node_id, FABRIC_LABEL)
    except ValueError as e:
        sys.exit(f"error: --node-id: {e}")
    if args.access_file and args.guard == "off":
        sys.exit("error: --access-file needs --guard observe or on")
    global MAX_SUBSCRIBERS
    MAX_SUBSCRIBERS = args.max_subscribers
    global MAX_NAMESPACES_PER_SESSION, MAX_SUBSCRIPTIONS_PER_SESSION
    MAX_NAMESPACES_PER_SESSION = args.max_namespaces_per_session
    MAX_SUBSCRIPTIONS_PER_SESSION = args.max_subscriptions_per_session
    STREAM_SCHEDULING = args.stream_scheduling
    _client_tls.clear()
    _client_tls.update(client_cert_kwargs(args))
    transport = transport_settings(args)
    global _guard
    if args.guard != "off":
        _guard = RelayGuard(
            args.guard, args.access_file,
            max_connections=args.max_connections,
            cache_bytes=CACHE_BUDGET_BYTES,
            subscriptions_cap=MAX_SUBSCRIPTIONS_PER_SESSION,
            namespaces_cap=MAX_NAMESPACES_PER_SESSION,
            counts=_session_counts, status_dir=args.status_dir,
            exempt=() if args.bind in ("0.0.0.0", "::", "", None)
            else (args.bind,))
        _background.add(asyncio.create_task(_guard.run()))

    # Primary listener: WebTransport unless --quic; both with --dual.
    listeners = [(_build_server(args.bind, args.port, cert, key,
                                args.quic, args.draft, admission=_guard,
                                **transport),
                  args.port,
                  "dual raw QUIC + H3/WebTransport" if args.dual
                  else ("raw QUIC" if args.quic else "H3/WebTransport"))]

    # Optional second listener: raw QUIC on --quic-port, sharing the
    # global namespace table. One process then backs both a
    # remote-webtransport and a remote-quic interop endpoint.
    if args.quic_port is not None:
        if args.quic_port == args.port:
            print("Error: --quic-port must differ from --port (two UDP "
                  "binds can't share one port; same-port dual-ALPN would "
                  "need aiopquic support)", file=sys.stderr)
            sys.exit(2)
        listeners.append(
            (_build_server(args.bind, args.quic_port, cert, key,
                           True, args.draft, admission=_guard, **transport),
             args.quic_port, "raw QUIC"))

    handles = [await (server.serve_dual() if args.dual else server.serve())
               for server, _port, _label in listeners]
    _listeners[:] = handles
    _begin_startup_hold(args.startup_hold)
    if args.peer or args.peer_port is not None:
        await _start_fabric(
            peers=args.peer or (),
            port=MOQ_FABRIC_PORT if args.peer_port is None else args.peer_port,
            bind=args.bind, cert=cert, key=key, node_id=fabric_id,
            label=fabric_label, metric=args.node_metric,
            **_peer_idle_kw(args.peer_idle_timeout))

    # Dial origins after the listeners are up: an origin may itself be
    # waiting on us, and a failed dial retries rather than aborting.
    upstream_auth = auth_from_args(args) if args.auth_token_file else None
    _background.update(
        asyncio.create_task(_dial_upstream(url, args.draft, upstream_auth))
        for url in args.upstream)
    for url in args.upstream:
        print(f"  upstream origin: {url}")

    _background.add(asyncio.create_task(_watch_lanes()))
    _freeze_startup_heap()
    if args.gc_freeze > 0:
        _background.add(asyncio.create_task(_gc_freezer(args.gc_freeze)))
        logger.info(f"RELAY gc: freezing the heap every {args.gc_freeze:g} s")

    watchdog = None
    if args.watchdog > 0:
        host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(args.bind,
                                                        args.bind)
        # --quic and --dual serve raw QUIC on --port; otherwise WT.
        watchdog = asyncio.create_task(_watchdog(
            args.watchdog, host, args.port, args.quic or args.dual,
            args.draft, handles, transport["auth"]))
        _background.add(watchdog)

    if args.stall_trace > 0:
        _background.add(asyncio.create_task(relay_status.StallSampler(
            args.stall_trace, logger, relay_status.GcTimer.shared(),
            prefix="RELAY: ").run()))

    if (_session_analytics or _client_reports is not None
            or (_events is not None and _events.reports is not None)):
        _start_analytics_guard()
    # Admission reads it.
    _start_loop_lag()

    if args.status_dir:
        os.makedirs(args.status_dir, exist_ok=True)
        status = _Status(os.path.join(args.status_dir, "status.json"), {
            "versions": relay_status.versions(),
            "drafts": wanted,
            "port": args.port,
            "quic_port": args.quic_port,
            "transports": (["quic", "wt"] if args.dual or args.quic_port
                           else ["quic"] if args.quic else ["wt"]),
            "started": time.time() if _events is None else _events.started,
            "watchdog_s": args.watchdog,
            "workers": args.workers,
            "cache": {"track_bytes": CACHE_BYTES, "floor_s": CACHE_FLOOR_S,
                      "budget": CACHE_BUDGET_BYTES},
            "per_session": {"namespaces": MAX_NAMESPACES_PER_SESSION,
                            "subscriptions": MAX_SUBSCRIPTIONS_PER_SESSION},
            "admission": {"max_subscribers": MAX_SUBSCRIBERS},
        }, handles)
        _status = status
        _background.add(asyncio.create_task(status.run()))
    elif _analytics_guard is not None or _records is not None:
        _background.add(asyncio.create_task(_relay_sampler().run()))

    print(
        "=" * 64
        + "\n aiomoqt-relay: a MoQT relay in Python.\n"
        " CAT authorization with --auth-key; per-address limits with "
        "--guard.\n"
        + "=" * 64,
        file=sys.stderr,
    )
    for _server, port, label in listeners:
        print(f"Listening on {_listen_desc(args.bind)}, UDP port {port} "
              f"({label}, draft-{args.draft})", file=sys.stderr)
    if args.watchdog > 0:
        print(f"Watchdog: self-probe every {args.watchdog:g} s, exit after "
              f"{WATCHDOG_MISSES} misses or a {args.watchdog:g} s stall",
              file=sys.stderr)

    # SIGTERM or SIGINT drains; a second one exits at once.
    stop = asyncio.Event()
    stopped_by = []
    main_task = asyncio.current_task()

    def _on_stop(sig):
        if stop.is_set():
            logger.info(f"RELAY: {sig.name} again, exiting now")
            main_task.cancel()
            return
        stopped_by.append(sig.name)
        stop.set()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, _on_stop, sig)
    servers = [server for server, _port, _label in listeners]
    _drain_args = (servers, args.goaway_uri, args.drain_timeout)
    wait = 1.0
    _serving = True
    try:
        await stop.wait()
        if _events is not None:
            _events.stopping = True
        if watchdog is not None:
            watchdog.cancel()
        await _stop_fabric()
        await _refuse_connections(handles)
        _drain_args = ((), "", 0.0)
        if _draining is not None:
            _draining.stop()
            _draining = None
        await _drain(servers, args.goaway_uri, args.drain_timeout,
                     stopped_by[0])
    except asyncio.CancelledError:
        wait = 0
    finally:
        final = asyncio.ensure_future(_final_report()) if wait else None
        if _fabric is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(_stop_fabric(), 1.0)
        reason = _shutdown_reason(args.goaway_uri)
        for server in servers:
            server.refuse_sessions(reason)
            for s in list(server._live):
                server.refuse(s)
        await asyncio.gather(*(server.close_sessions(timeout=wait)
                               for server in servers))
        for h in handles:
            h.close()
        if final is not None:
            await _final_report_done(final)
        logger.info("RELAY: exit")
        _end_crash_log(not isinstance(sys.exception(), Exception))
        _stop_otlp(OTLP_FLUSH_S if wait else 0)
        _stop_records(OTLP_FLUSH_S if wait else 0)


def cli():
    """Console entry point (moq-interop-relay)."""
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n  Interrupted.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
