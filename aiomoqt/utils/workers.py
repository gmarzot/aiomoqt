"""Shared multiprocessing worker for bench tools.

A subscriber worker runs one MOQTClient in its own process and posts
two message types to a multiprocessing.Queue:

  {"kind": "stats", "sub_id": N, **TrackStats.snapshot()}   — every 1 s
    (deltas over "dt"; windowed latency from "lat_n" samples)

  {"kind": "health", "sub_id": N, "state": "subscribed" |
    "subscribe_failed" | "stream_reset" | "closed",
    "detail": "...", "t"}                   — on state transitions

Each worker is GIL-isolated. Parent never shares Python objects with
children except the queue and stop_event. Config is a picklable dict.

Consumers: aiomoqt.tools.adaptive_bench (ramps subscriber count
dynamically) and aiomoqt.tools.load_sim (matrix + churn simulation).
"""
from __future__ import annotations

import asyncio
import logging
import math
import multiprocessing
import os
import random
import signal
import sys
import time
from collections import deque
from functools import partial
from typing import Any, Dict, Optional

from aiomoqt.client import MOQTClient, SharedTransport
from aiomoqt.context import canonical_request_error
from aiomoqt.media.broadcast import delivery_timeout_params
from aiomoqt.messages.base import MOQTMessage
from aiomoqt.messages.params import D20ParamType, LocationFilter
from aiomoqt.protocol import _MOQTSessionMixin
from aiomoqt.session_analytics import ANALYTICS_NAME, SessionAnalytics
from aiomoqt.track import PublishedTrack, SubscribedTrack, TrackEndKind
from aiomoqt.types import (FilterType, MOQTRequestError, ObjectStatus,
                           ParamType, RequestErrorCode, SubscribeDoneCode)
from aiomoqt.utils import join_burst
from aiomoqt.utils.url import parse_relay_url
from aiomoqt.utils.logger import (get_category_logger, set_log_handler,
                                  set_log_level)
from aiomoqt.utils.stats import TrackStats, ViewerStats, follow_shed

control_log = get_category_logger("control")


def apply_compat(compat) -> bool:
    """Apply a comma-separated compat string in this worker PROCESS.
    Sets the process-global decode/session tolerance flags; returns
    True when the client should be built with libquicr_compat. Mirrors
    moq_interop_client's --compat keys."""
    keys = {k.strip() for k in (compat or "").split(",") if k.strip()}
    if "all" in keys or "lenient-extensions" in keys:
        MOQTMessage._tolerate_trailing_extensions = True
    if "all" in keys or "missing-request-credit" in keys:
        _MOQTSessionMixin._tolerate_missing_request_credit = True
    return "all" in keys or "libquicr" in keys


# RX event ring of a batch's shared transport: the size each sub gets alone.
SHARED_RING_PER_SUB = 1 << 14
SHARED_RING_MAX = 1 << 20
SUBSCRIBE_RETRY_WINDOW_S = 30.0
SUBSCRIBE_EACH_TIMEOUT_S = 5.0
STATS_INTERVAL_S = 1.0
STOP_POLL_S = 0.1
# A slot's redial waits the first of these seconds, doubling per redial in
# a row up to the second, times U(0.5, 1.5); a subscription held
# REJOIN_RESET_S starts it over.
REJOIN_BACKOFF_S = (1.0, 4.0)
REJOIN_RESET_S = 30.0
# --too-far-behind: seconds a slot stays past it before resubscribing, and
# the randomized wait between its resubscribes.
RESUBSCRIBE_AFTER_S = 5.0
RESUBSCRIBE_EVERY_S = (10.0, 20.0)
# A slot's delivery is judged this long after its (re)subscribe, and
# counts while it receives at least DELIVERING_FLOOR of its expected rate.
SLOT_GRACE_S = 3.0
DELIVERING_FLOOR = 0.5
# A join with no first object this long after its dial has failed.
JOIN_TIMEOUT_S = 10.0
# Join latencies kept per report, per kind.
JOIN_SAMPLES_MAX = 500
# A joiner is cycled again no sooner than this after its rejoin's first object.
JOINER_DWELL_S = 1.0
# How often a batch checks for a new join trial.
TRIAL_POLL_S = 0.01

# Object statuses that carry media; markers do not complete a join.
_NORMAL = (None, ObjectStatus.NORMAL)

# Spawn context for all bench parents. Linux pins "fork": Python 3.14
# switched the Linux default to forkserver, whose by-name SemLock reopen
# in the child races parent-side queue lifetime (FileNotFoundError in
# synchronize.__setstate__). Bench parents are pure orchestrators — no
# QUIC/C threads exist pre-fork, so fork is safe. Other platforms keep
# their platform default (macOS: spawn, where fork is the unsafe choice).
if sys.platform == "linux":
    MP_CTX = multiprocessing.get_context("fork")
else:
    MP_CTX = multiprocessing.get_context()


def _setup_quiet_logging(logdir, name, debug):
    """Redirect stdout; route logs based on (logdir, debug):

      logdir + debug=True  : DEBUG level to <logdir>/<name>.log
      logdir + debug=False : INFO  level to <logdir>/<name>.log
      no logdir + debug    : DEBUG to stderr (visible in parent terminal)
      no logdir + no debug : WARNING to stderr (errors only)

    stdout always goes to /dev/null so periodic print() in subordinate
    libraries doesn't interleave with the parent's controller output.
    """
    devnull = open(os.devnull, 'w')
    sys.stdout = devnull
    if logdir:
        os.makedirs(logdir, exist_ok=True)
        logfile = os.path.join(logdir, f'{name}.log')
        lvl = logging.DEBUG if debug else logging.INFO
        logging.basicConfig(filename=logfile, force=True, level=lvl,
                            format='%(asctime)s %(levelname)s %(name)s: %(message)s')
        # aiomoqt loggers do not propagate; give them the file handler too.
        set_log_handler(logging.getLogger().handlers[0])
        set_log_level(lvl)
    else:
        lvl = logging.DEBUG if debug else logging.WARNING
        logging.basicConfig(stream=sys.stderr, force=True, level=lvl,
                            format=f'[{name}] %(asctime)s %(levelname)s %(message)s')
        set_log_level(lvl)


def _ignore_sigint():
    """The parent stops workers by event; Ctrl-C goes to the parent only."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)


def _bridge_stop_event(mp_stop_event):
    """Bridge a multiprocessing.Event into an asyncio.Event for this loop.

    mp events don't integrate with asyncio; poll on a short timer.
    """
    ev = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _poll():
        if mp_stop_event.is_set():
            ev.set()
        else:
            loop.call_later(STOP_POLL_S, _poll)

    _poll()
    return ev


def _post(q, msg):
    """Put without blocking on a full queue — drop oldest if we have to."""
    try:
        q.put(msg, block=False)
    except Exception:
        # Queue full or closed. Drop silently; consumer is lagging.
        pass


async def retry_wait(exc, stop_ev) -> bool:
    """Wait out a refused request's Retry Interval, less if stopping; False
    when it carries none. The value is milliseconds plus one."""
    interval = getattr(exc, 'retry_interval', 0)
    if not interval:
        return False
    end = time.monotonic() + (interval - 1) / 1000
    while not stop_ev.is_set():
        left = end - time.monotonic()
        if left <= 0:
            break
        await asyncio.sleep(min(STOP_POLL_S, left))
    return True


def rejoin_wait(step: int, rng=random) -> float:
    """Seconds a slot waits before its redial after `step` redials in a
    row (REJOIN_BACKOFF_S)."""
    first, cap = REJOIN_BACKOFF_S
    return min(cap, first * 2 ** min(step, 16)) * rng.uniform(0.5, 1.5)


# _slot_supervisor's _subscribe(): refused for load, so the slot goes idle.
_IDLE = object()


def _done_name(code) -> Optional[str]:
    """A PUBLISH_DONE status code's name."""
    try:
        return SubscribeDoneCode(code).name
    except (ValueError, TypeError):
        return None if code is None else str(code)


def _wake(state) -> None:
    """Have a slot act on a flag set from outside it now."""
    wake = state.get('wake')
    if wake is None:
        wake = state['wake'] = asyncio.Event()
    wake.set()


def readd_ready(state, now: float) -> bool:
    """An idle slot past its Retry Interval, not yet asked to re-add."""
    return bool(state.get('idle') and not state.get('readd')
                and state.get('readd_at', 0.0) <= now)


def refused_for_load(exc, session) -> bool:
    """A request refused with EXCESSIVE_LOAD."""
    return (isinstance(exc, MOQTRequestError)
            and canonical_request_error(exc.error_code, session._profile)
            == RequestErrorCode.EXCESSIVE_LOAD)


def track_end_waiters(tracks) -> set:
    """One wait_closed() task per track."""
    return {asyncio.ensure_future(t.wait_closed()) for t in tracks}


def _cancel_all(futs) -> None:
    for f in futs:
        if not f.done():
            f.cancel()


def _ended_cleanly(waiter) -> bool:
    return (not waiter.cancelled() and waiter.exception() is None
            and getattr(waiter.result(), 'completed', False))


async def wait_tracks_end(tracks, stop_ev) -> Optional[str]:
    """Wait for the tracks to end or stop_ev: 'ended' once every track
    completed, 'died' as soon as one ends otherwise, None on stop_ev."""
    pending = track_end_waiters(tracks)
    stop = asyncio.ensure_future(stop_ev.wait())
    try:
        while pending:
            done, _ = await asyncio.wait(pending | {stop},
                                         return_when=asyncio.FIRST_COMPLETED)
            if stop in done:
                return None
            if not all(_ended_cleanly(w) for w in done):
                return 'died'
            pending -= done
        return 'ended'
    finally:
        _cancel_all(pending | {stop})


def _stats_options(config: Dict[str, Any]) -> Dict[str, Any]:
    """TrackStats settings for a load-tool viewer from config: snapshot()
    views only; 'lat_min_us' keeps negative latency down to it, for a
    clock offset a baseline cancels."""
    opts: Dict[str, Any] = {'tables': False}
    if config.get('lat_min_us') is not None:
        opts['lat_min_us'] = int(config['lat_min_us'])
    return opts


def _transport_options(config: Dict[str, Any]) -> Dict[str, Any]:
    """Forward explicit transport settings, retaining None to disable a budget."""
    return {key: config[key] for key in (
        'congestion_control_algorithm', 'congestion_control_options',
        'batching', 'flow_control_window', 'tx_max_queued_bytes',
        'tx_max_inflight_bytes', 'keep_alive_interval', 'idle_timeout',
        'auth', 'client_cert', 'client_key',
    ) if key in config}


async def _subscriber_task(config: Dict[str, Any], mp_stop_event,
                           events_queue):
    sub_id = config['sub_id']
    relay = parse_relay_url(config['relay_url'],
                            force_quic=config.get('force_quic', False))
    client = MOQTClient(
        relay.host, relay.port,
        path=relay.path or "",
        use_quic=relay.use_quic,
        verify_tls=not config.get('insecure', False),
        supported_drafts=config.get('draft'),
        keylog_filename=config.get('keylogfile'),
        libquicr_compat=apply_compat(config.get('compat')),
        **_transport_options(config),
    )

    stop_ev = _bridge_stop_event(mp_stop_event)
    stats = TrackStats(group_loss=True, **_stats_options(config))

    def _on_object(msg, size_bytes, recv_time_us, group_id=None,
                   subgroup_id=None, *_args, **_kw):
        stats.on_object(msg, size_bytes, recv_time_us, group_id,
                        subgroup_id)

    try:
        async with client.connect() as session:
            await session.client_session_init()

            # Retry subscribe until publisher's announce propagates through
            # the relay; treat code=4 / does-not-exist / no-such-namespace
            # as "keep trying", any other error as fatal.
            deadline = time.monotonic() + SUBSCRIBE_RETRY_WINDOW_S
            track = None
            while time.monotonic() < deadline and not stop_ev.is_set():
                track = SubscribedTrack(
                    session, config['namespace'],
                    trackname=config['trackname'],
                    on_object=_on_object,
                )
                try:
                    ft = FilterType(config.get('sub_filter',
                                               FilterType.LATEST_OBJECT))
                    await track.subscribe(
                        timeout=SUBSCRIBE_EACH_TIMEOUT_S,
                        filter_type=ft,
                    )
                    break
                except Exception as e:
                    if await retry_wait(e, stop_ev):
                        deadline = time.monotonic() + SUBSCRIBE_RETRY_WINDOW_S
                        continue
                    m = str(e)
                    if ('code=4' in m or 'does not exist' in m
                            or 'no such namespace' in m):
                        await asyncio.sleep(0.3)
                        continue
                    _post(events_queue, {
                        'kind': 'health', 'sub_id': sub_id,
                        'state': 'subscribe_failed', 'detail': m,
                        't': time.monotonic(),
                    })
                    return
            else:
                _post(events_queue, {
                    'kind': 'health', 'sub_id': sub_id,
                    'state': 'subscribe_failed',
                    'detail': 'timeout waiting for publisher announce',
                    't': time.monotonic(),
                })
                return

            _post(events_queue, {
                'kind': 'health', 'sub_id': sub_id,
                'state': 'subscribed', 't': time.monotonic(),
            })

            async def _stats_loop():
                while not stop_ev.is_set():
                    await asyncio.sleep(STATS_INTERVAL_S)
                    snap = stats.snapshot()
                    snap['kind'] = 'stats'
                    snap['sub_id'] = sub_id
                    _post(events_queue, snap)

            async def _watch_track():
                end = await track.wait_closed()
                _post(events_queue, {
                    'kind': 'health', 'sub_id': sub_id,
                    'state': 'closed' if end.completed else 'stream_reset',
                    'detail': f'{end.kind.value} code={end.code} '
                              f'reason={end.reason!r}',
                    't': time.monotonic(),
                })

            stats_task = asyncio.create_task(_stats_loop())
            watch_task = asyncio.create_task(_watch_track())
            stop_task = asyncio.create_task(stop_ev.wait())
            try:
                await asyncio.wait(
                    {stats_task, watch_task, stop_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                for t in (stats_task, watch_task, stop_task):
                    t.cancel()
                for t in (stats_task, watch_task, stop_task):
                    try:
                        await t
                    except (asyncio.CancelledError, Exception):
                        pass

            # Final snapshot for totals-at-exit accounting.
            final = stats.snapshot()
            final['kind'] = 'stats'
            final['sub_id'] = sub_id
            _post(events_queue, final)
            _post(events_queue, {
                'kind': 'health', 'sub_id': sub_id,
                'state': 'closed', 't': time.monotonic(),
            })
            session.close()
    except Exception as e:
        _post(events_queue, {
            'kind': 'health', 'sub_id': sub_id,
            'state': 'subscribe_failed',
            'detail': f'connect: {e}',
            't': time.monotonic(),
        })


def sub_worker_entry(config: Dict[str, Any], mp_stop_event, events_queue):
    """Process entrypoint. Spawned via multiprocessing.Process."""
    _setup_quiet_logging(config.get('logdir'),
                         f"sub-{config['sub_id']}",
                         config.get('debug', False))
    _ignore_sigint()
    # AIOMOQT_PROFILE_SUB=<path> wraps this worker's main loop in
    # cProfile. Writes <path>.<sub_id> .prof on exit so multi-sub runs
    # don't clobber each other. Effectively free when the env is unset.
    import os as _os
    _profile_path = _os.environ.get('AIOMOQT_PROFILE_SUB')
    try:
        if _profile_path:
            import cProfile
            prof = cProfile.Profile()
            prof.enable()
            try:
                asyncio.run(_subscriber_task(config, mp_stop_event, events_queue))
            finally:
                prof.disable()
                prof.dump_stats(f"{_profile_path}.{config['sub_id']}.prof")
        else:
            asyncio.run(_subscriber_task(config, mp_stop_event, events_queue))
    except KeyboardInterrupt:
        pass


# ---------------------------------------------------------------------------
# Batched subscriber worker — one process hosts K subscriptions, each
# self-healing (redialed when its session is lost; idle on it, until
# re-added, when the relay ends or refuses it). Reports ONE aggregate
# batch_stats per interval. Lets adaptive_bench drive thousands of subs
# without one OS process per sub, while keeping the relay's view at N
# connections.
# ---------------------------------------------------------------------------

def viewer_client(config: Dict[str, Any], relay, shared=None) -> MOQTClient:
    return MOQTClient(
        relay.host, relay.port,
        path=relay.path or "",
        use_quic=relay.use_quic,
        verify_tls=not config.get('insecure', False),
        supported_drafts=config.get('draft'),
        libquicr_compat=apply_compat(config.get('compat')),
        shared_transport=shared,
        **_transport_options(config),
    )


def ask_cached(session, on_object) -> Dict[str, Any]:
    """SubscribedTrack.subscribe() arguments that also bring the current
    group up to the live edge, asked for as session.join() does: a fill from
    d20, below it a joining FETCH sent right behind the SUBSCRIBE."""
    if session._profile.fetch_location_filter:
        fill = {ParamType.LOCATION_FILTER: LocationFilter.relative(1)}
        return {'parameters': {D20ParamType.FILL_PARAMETERS: fill},
                'on_sent': lambda rid: session.register_fetch_object_handler(
                    rid, on_object)}

    def _sent(rid: int) -> None:
        fetch = session.joining_fetch(rid)
        session.register_fetch_object_handler(fetch.request_id, on_object)
    return {'on_sent': _sent}


async def follow_session_analytics(session: Any,
                                   counts: Dict[str, int]) -> None:
    """SUBSCRIBE to the peer's `.session/analytics` (d18+) and count each
    report in counts['reports_rx']. A refusal ends it with a DEBUG line."""
    if not session._profile.reserved_period_namespaces:
        return

    def _on_report(msg, *_args):
        # End of Group markers carry no payload.
        if msg.payload:
            counts['reports_rx'] += 1

    ns, name = ANALYTICS_NAME
    track = SubscribedTrack(session, "/".join(f.decode() for f in ns),
                            name.decode(), on_object=_on_report)
    track._quiet = True
    try:
        await track.subscribe(timeout=SUBSCRIBE_EACH_TIMEOUT_S)
    except Exception as e:
        control_log.debug(f"SUB: session analytics not followed: {e}")


def served_reports(state: Dict[str, Any]) -> int:
    """Reports the slot's sessions sent on their `.session/analytics`,
    served to the relay's SUBSCRIBE or PUBLISHed at its request."""
    session = state['session']
    if session is not None:
        # Held here: the session drops its tracks as it closes.
        if state['served_track'] is None:
            state['served_track'] = session._analytics_track
        offer = getattr(session, '_analytics_offer', None)
        held = state['offer_track']
        if offer is not None and offer is not held:
            if held is not None:
                state['served'] += held.sent
            state['offer_track'] = offer
    return state['served'] + sum(
        t.sent for t in (state['served_track'], state['offer_track'])
        if t is not None)


def _end_served(state: Dict[str, Any]) -> None:
    state['served'] = served_reports(state)
    state['session'] = state['served_track'] = state['offer_track'] = None


async def _slot_supervisor(config, relay, stop_ev, stats, state,
                           initial_delay, shared=None):
    """Maintain ONE subscription for the batch's lifetime: connect,
    subscribe, receive until the track closes/resets, then reopen after
    a short backoff. Runs until stop_ev. The per-slot TrackStats is
    passed in and persists across reopens, so a transient drop doesn't
    reset the batch's cumulative totals or latency window.

    state['active'] reflects whether this slot is currently subscribed;
    state['since'] is the time of its latest subscribe. Each dial is a
    join, timed into state['tally'] (see join_begin). state['cycle'] asks
    the slot to close its session and redial at once as a new viewer,
    state['resubscribe'] to resubscribe on its session.

    A track the relay ends with PUBLISH_DONE, or a SUBSCRIBE it refuses
    with EXCESSIVE_LOAD, leaves the slot idle on its session
    (state['idle'], counted in state['ended'] or state['refused']) until
    state['readd'] asks for a new SUBSCRIBE there, no sooner than the
    refusal's Retry Interval (state['readd_at']); state['readds'] counts
    them. Only a lost session redials, after rejoin_wait(). The slot
    waits for events, never on a timer: raise 'cycle', 'resubscribe' and
    'readd' with wake_slot().

    config 'delivery_timeout' (ms): sent in each SUBSCRIBE, and the
    streams it resets counted as shed (follow_shed).

    config 'session_analytics': each session, once subscribed, also
    follows the relay's `.session/analytics` into state['reports'].
    config 'serve_session_analytics' (seconds): each session serves its
    own; served_reports(state) counts them. A viewer is one reporter
    across its sessions; a cycled slot's next viewer is another.
    """
    if initial_delay > 0:
        try:
            await asyncio.wait_for(stop_ev.wait(), timeout=initial_delay)
            return
        except asyncio.TimeoutError:
            pass

    state.setdefault('wake', asyncio.Event())
    names = viewer_tracks(config)
    multi = len(names) > 1
    watch_log = state.get('watch_log')
    cached = config.get('join_cached') and not state.get('watcher', True)
    follow = config.get('session_analytics')
    serve = config.get('serve_session_analytics')
    timeout_ms = config.get('delivery_timeout') or 0
    for key, value in (('ended', 0), ('readds', 0), ('reopened', 0),
                       ('idle', False), ('idle_at', 0.0), ('readd', False),
                       ('readd_at', 0.0), ('ended_reason', None)):
        state.setdefault(key, value)

    def _on_cached(msg, *_args):
        if state['join_t0'] is not None and msg.status in _NORMAL:
            join_first_object(state, time.monotonic())

    def _callback(name):
        def _on_object(msg, size_bytes, recv_time_us, group_id=None,
                       subgroup_id=None, *_args, **_kw):
            (stats.tracks[name] if multi else stats).on_object(
                msg, size_bytes, recv_time_us, group_id, subgroup_id)
            if watch_log is not None:
                watch_log(name, msg, recv_time_us, group_id)
            if (state['join_t0'] is not None
                    and getattr(msg, 'status', None) in _NORMAL):
                join_first_object(state, time.monotonic())
        return _on_object

    async def _subscribe(session, name):
        """The subscribed track; _IDLE when refused for load; None to
        reopen the whole slot."""
        deadline = time.monotonic() + SUBSCRIBE_RETRY_WINDOW_S
        while time.monotonic() < deadline and not stop_ev.is_set():
            track = SubscribedTrack(session, config['namespace'],
                                    trackname=name, on_object=_callback(name))
            ask = ask_cached(session, _on_cached) if cached else {}
            if timeout_ms:
                ask['parameters'] = {
                    **ask.get('parameters', {}),
                    **delivery_timeout_params(session, timeout_ms)}
            try:
                ft = FilterType(config.get('sub_filter',
                                           FilterType.LATEST_OBJECT))
                await track.subscribe(
                    timeout=SUBSCRIBE_EACH_TIMEOUT_S, filter_type=ft, **ask)
                if timeout_ms:
                    follow_shed(track, stats.tracks[name] if multi else stats)
                return track
            except Exception as e:
                m = str(e)
                unpublished = ('code=4' in m or 'does not exist' in m
                               or 'no such namespace' in m)
                # A resubscribe can reach the relay ahead of its
                # unsubscribe.
                if 'already subscribed' in m:
                    await asyncio.sleep(0.3)
                    continue
                if isinstance(e, MOQTRequestError) and not unpublished:
                    state['refused'] += 1
                    state['refusing'] = True
                    state['refused_reason'] = e.reason
                if refused_for_load(e, session):
                    # The Retry Interval is milliseconds plus one.
                    retry = max(getattr(e, 'retry_interval', 0) - 1, 0)
                    state['readd_at'] = time.monotonic() + retry / 1000
                    return _IDLE
                if await retry_wait(e, stop_ev):
                    deadline = time.monotonic() + SUBSCRIBE_RETRY_WINDOW_S
                    continue
                if unpublished:
                    await asyncio.sleep(0.3)
                    continue
                return None
        return None

    # Ended or refused by the relay: idle on the session until re-added.
    def _relay_ended(session, live) -> bool:
        """Count and drop the tracks of `live` the relay ended with
        PUBLISH_DONE; True when there are some and nothing else ended."""
        ended = {n: t.end for n, t in live.items() if t.end is not None}
        if not ended or any(end.kind is not TrackEndKind.DONE
                            for end in ended.values()):
            return False
        state['ended'] += 1
        state['ended_reason'] = _done_name(next(iter(ended.values())).code)
        for name in ended:
            if timeout_ms:
                session.unregister_stream_end_handler(live[name].track_alias)
            del live[name]
        if timeout_ms:
            stats.mark_rejoin()
        return True

    async def _idle(session) -> bool:
        """Wait on the session for state['readd']; False when the session,
        the run or a cycle ends it first."""
        state['idle'], state['idle_at'] = True, time.monotonic()
        closed = asyncio.ensure_future(session.async_closed())
        try:
            while not (stop_ev.is_set() or closed.done()
                       or state.get('cycle')):
                if state['readd']:
                    state['readds'] += 1
                    return True
                await _slot_wait(state['wake'], (closed,), stop_ev)
            return False
        finally:
            closed.cancel()
            state['idle'] = state['readd'] = False

    reports = SessionAnalytics(interval=serve) if serve else None
    step = 0
    while not stop_ev.is_set():
        state['active'] = False
        redial = False
        held_from = None
        join_begin(state, time.monotonic())
        followed = None
        try:
            client = viewer_client(config, relay, shared)
            if reports is not None:
                client.session_analytics = reports
            async with client.connect() as session:
                if serve:
                    state['session'] = session
                await session.client_session_init()
                join_mark(state, 'join_setup_ms', time.monotonic())
                live = {}
                while not stop_ev.is_set():
                    idle = False
                    for name in names:
                        if name in live:
                            continue
                        track = await _subscribe(session, name)
                        if track is _IDLE:
                            idle = True
                            break
                        if track is None:
                            live = None
                            break
                        live[name] = track
                    if live is None:
                        break
                    if not idle:
                        tracks = list(live.values())
                        join_mark(state, 'join_sub_ms', time.monotonic())
                        state['active'] = True
                        state['refusing'] = False
                        state['since'] = time.monotonic()
                        if held_from is None:
                            held_from = state['since']
                        if follow and followed is None:
                            followed = asyncio.ensure_future(
                                follow_session_analytics(session,
                                                         state['reports']))
                        resubscribe = False
                        ends = track_end_waiters(tracks)
                        try:
                            while not stop_ev.is_set():
                                if any(w.done() for w in ends):
                                    break
                                if state.get('cycle'):
                                    redial = True
                                    break
                                if state['resubscribe']:
                                    # On this session, as a player would:
                                    # its congestion state carries over.
                                    state['resubscribe'] = False
                                    state['resubscribed'] += 1
                                    _cancel_all(ends)
                                    for t in tracks:
                                        t.unsubscribe()
                                        if timeout_ms:
                                            session.unregister_stream_end_handler(
                                                t.track_alias)
                                    if timeout_ms:
                                        stats.mark_rejoin()
                                    resubscribe = True
                                    break
                                await _slot_wait(state['wake'], ends, stop_ev)
                        finally:
                            _cancel_all(ends)
                        state['active'] = False
                        if resubscribe:
                            live = {}
                            continue
                        if (redial or stop_ev.is_set()
                                or not _relay_ended(session, live)):
                            break
                    if not await _idle(session):
                        redial = bool(state.get('cycle'))
                        break
                session.close()
        except Exception:
            pass
        finally:
            if followed is not None:
                followed.cancel()
            if serve:
                _end_served(state)
        if stop_ev.is_set():
            break
        join_fail(state)
        if redial:
            stats = renew_stats(state, stats)
            if reports is not None:
                reports = SessionAnalytics(interval=serve)
            continue
        state['reopened'] += 1
        if timeout_ms:
            stats.mark_rejoin()
        if (held_from is not None
                and time.monotonic() - held_from >= REJOIN_RESET_S):
            step = 0
        wait = rejoin_wait(step)
        step += 1
        try:
            await asyncio.wait_for(stop_ev.wait(), timeout=wait)
        except asyncio.TimeoutError:
            pass
    state['active'] = False


async def _slot_wait(wake, ends, stop_ev) -> None:
    """Until the slot's wake event is set, one of the `ends` futures
    completes, or stop_ev is set."""
    woke = asyncio.ensure_future(wake.wait())
    stopping = asyncio.ensure_future(stop_ev.wait())
    try:
        await asyncio.wait({woke, stopping, *ends},
                           return_when=asyncio.FIRST_COMPLETED)
    finally:
        woke.cancel()
        stopping.cancel()
        wake.clear()


def wake_slot(state, flag: str) -> None:
    """Raise a slot's 'cycle', 'resubscribe' or 'readd' flag and wake its
    supervisor (_slot_supervisor)."""
    state[flag] = True
    _wake(state)


def slot_too_far_behind(state, p90_ms, now: float, limit_ms: float) -> bool:
    """Whether an active slot's p90 is past `limit_ms`; after
    RESUBSCRIBE_AFTER_S of that, and no sooner than its next allowed time,
    asks it to resubscribe."""
    if not state['active'] or p90_ms is None or p90_ms <= limit_ms:
        state['behind_since'] = None
        return False
    if state['behind_since'] is None:
        state['behind_since'] = now
    elif (now - state['behind_since'] >= RESUBSCRIBE_AFTER_S
            and now >= state['resubscribe_at']):
        wake_slot(state, 'resubscribe')
        state['behind_since'] = None
        state['resubscribe_at'] = now + random.uniform(*RESUBSCRIBE_EVERY_S)
    return True


def slot_delivering(hist, since: float, now: float, window_s: float,
                    expected_bps: float, grace_s: float = SLOT_GRACE_S) -> bool:
    """Whether a subscribed slot received at least DELIVERING_FLOOR of
    expected_bps (bytes/s) over the last window_s, counted from its latest
    subscribe. hist holds (t, cumulative bytes) samples, oldest first. A
    slot inside its grace is not delivering yet."""
    if now - since < grace_s:
        return False
    start = max(since, now - window_s)
    base = next(((t, b) for t, b in hist if t >= start), None)
    if base is None or not hist:
        return False
    t_last, b_last = hist[-1]
    elapsed = t_last - base[0]
    if elapsed <= 0:
        return False
    return (b_last - base[1]) / elapsed >= DELIVERING_FLOOR * expected_bps


def starved_tracks(state, snap, now: float, window_s: float, sparse=(),
                   grace_s: float = SLOT_GRACE_S) -> list:
    """Record each track's cumulative object count from snap['tracks']
    and return the tracks, other than `sparse` ones, whose count did not
    advance over the last window_s counted from the slot's latest
    subscribe. None inside the grace or without per-track counts."""
    tracks = snap.get('tracks')
    if not tracks:
        return []
    th = state.setdefault('track_hist', {})
    for name, (objs, _bytes) in tracks.items():
        hist = th.setdefault(name, deque())
        hist.append((now, objs))
        while hist and hist[0][0] < now - window_s - STATS_INTERVAL_S:
            hist.popleft()
    if now - state['since'] < grace_s:
        return []
    start = max(state['since'], now - window_s)
    out = []
    for name, hist in th.items():
        if name in sparse:
            continue
        base = next(((t, o) for t, o in hist if t >= start), None)
        if base is not None and hist[-1][0] > base[0] and hist[-1][1] <= base[1]:
            out.append(name)
    return out


def judge_slot(state, snap, now: float, window_s: float, expected_bps: float,
               late_ms: float, sparse=()) -> tuple:
    """(delivering, lossy, late, starved) for a slot from its latest
    snapshot. Lossy: it lost an object, or had one shed, in the last
    window_s. Late: p90 over late_ms (0 = not judged). Starved: a track
    other than `sparse` ones stopped advancing (starved_tracks()).
    Delivering: at rate per slot_delivering(), or any rate without
    expected_bps, and none of lossy, late or starved."""
    missing = snap['loss'] + snap.get('shed', 0)
    if missing > state['lost']:
        state['lost_at'] = now
    state['lost'] = missing
    lossy = now - state['lost_at'] < window_s
    late = bool(late_ms and snap['lat_n'] and snap['lat_p90_ms'] > late_ms)
    starved = bool(starved_tracks(state, snap, now, window_s, sparse))
    at_rate = not expected_bps or slot_delivering(
        state['hist'], state['since'], now, window_s, expected_bps)
    return (at_rate and not lossy and not late and not starved,
            lossy, late, starved)


def viewer_tracks(config: Dict[str, Any]) -> list:
    """The tracks one viewer takes: the main track and any side tracks."""
    return [config['trackname'],
            *(shape[0] for shape in config.get('side_tracks', ()))]


def new_viewer_stats(config: Dict[str, Any]):
    """A slot's stats; with config 'delivery_timeout' they count shed."""
    shed = bool(config.get('delivery_timeout'))
    if not config.get('side_tracks'):
        return TrackStats(group_loss=True, shed=shed, **_stats_options(config))
    return ViewerStats(viewer_tracks(config), group_loss=True, shed=shed,
                       **_stats_options(config))


def new_slot_state(tally: dict, watcher: bool = True) -> dict:
    """A batch slot's state; tally is the batch's, shared by its slots. A
    watcher is never cycled; a joiner is (see pick_burst)."""
    return {'watcher': watcher, 'joined_at': None,
            'active': False, 'since': 0.0, 'hist': deque(),
            'lost': 0, 'lost_at': float('-inf'), 'refused': 0,
            'refusing': False, 'refused_reason': None,
            'behind_since': None, 'resubscribe_at': 0.0,
            'resubscribe': False, 'resubscribed': 0, 'reopened': 0,
            'ended': 0, 'ended_reason': None, 'readds': 0, 'idle': False,
            'idle_at': 0.0, 'readd': False, 'readd_at': 0.0,
            'carried': {'loss': 0, 'total_bytes': 0, 'total_objs': 0},
            'track_hist': {},
            'tally': tally, 'join_t0': None, 'join_setup_ms': None,
            'join_sub_ms': None, 'join_first_at': None, 'cycle': False,
            'trial_t': None, 'pick_t': None, 'wake': asyncio.Event(),
            'reports': {'reports_rx': 0}, 'session': None,
            'served_track': None, 'offer_track': None, 'served': 0}


def new_join_tally() -> dict:
    """A batch's joins since its last report: completed (first object
    received), failed, and latencies in ms from the dial; and for join
    trials, keyed by trial start t, (t, SUBSCRIBE_OK ms, first object ms)
    from the joiner's pick per completed join, t per failed join,
    (t, joiners picked), and t once a paced trial's window has ended."""
    return {'joins': 0, 'join_failed': 0, 'join_setup_ms': [],
            'join_sub_ms': [], 'join_first_ms': [],
            'trial_joins': [], 'trial_failed': [], 'trial_picked': [],
            'trial_done': []}


def take_join_tally(tally: dict) -> dict:
    """The tally's figures, resetting it."""
    out = dict(tally)
    tally.update(new_join_tally())
    return out


def _keep(samples: list, v: float) -> None:
    if len(samples) < JOIN_SAMPLES_MAX:
        samples.append(v)


def join_begin(state, now: float) -> None:
    """A slot dials: time a new join from now. Until it completes the
    slot has no joined_at, so a failed redial is not eligible."""
    state['join_t0'] = now
    state['joined_at'] = None
    state['join_setup_ms'] = state['join_sub_ms'] = state['join_first_at'] = None
    state['cycle'] = False


def join_mark(state, key: str, now: float) -> None:
    """Record a pending join's setup ('join_setup_ms') or SUBSCRIBE_OK
    ('join_sub_ms'), once. A first object seen before SUBSCRIBE_OK
    completes the join at SUBSCRIBE_OK."""
    t0 = state.get('join_t0')
    if t0 is not None and state.get(key) is None:
        state[key] = (now - t0) * 1000
        if key == 'join_sub_ms' and state.get('join_first_at') is not None:
            _join_done(state, state['join_first_at'])


def join_first_object(state, now: float) -> None:
    """A pending join's first object; completes it once SUBSCRIBE_OK is in."""
    if state['join_t0'] is None:
        return
    if state['join_sub_ms'] is None:
        if state.get('join_first_at') is None:
            state['join_first_at'] = now
        return
    _join_done(state, now)


def _join_done(state, first_t: float) -> None:
    t0 = state['join_t0']
    state['join_t0'] = None
    state['joined_at'] = first_t
    trial_t, state['trial_t'] = state.get('trial_t'), None
    pick_t, state['pick_t'] = state.get('pick_t') or trial_t, None
    tally = state.get('tally')
    if tally is not None:
        tally['joins'] += 1
        _keep(tally['join_setup_ms'], state['join_setup_ms'] or 0.0)
        _keep(tally['join_sub_ms'], state['join_sub_ms'])
        _keep(tally['join_first_ms'], (first_t - t0) * 1000)
        if trial_t is not None:
            sub_t = t0 + state['join_sub_ms'] / 1000
            tally['trial_joins'].append(
                (trial_t, (sub_t - pick_t) * 1000, (first_t - pick_t) * 1000))


def join_fail(state) -> None:
    """A pending join ends without a first object."""
    if state.get('join_t0') is None:
        return
    state['join_t0'] = None
    trial_t, state['trial_t'] = state.get('trial_t'), None
    state['pick_t'] = None
    tally = state.get('tally')
    if tally is not None:
        tally['join_failed'] += 1
        if trial_t is not None:
            tally['trial_failed'].append(trial_t)


def join_expire(state, now: float, timeout_s: float = JOIN_TIMEOUT_S) -> None:
    t0 = state.get('join_t0')
    if t0 is not None and now - t0 > timeout_s:
        join_fail(state)


def eligible(state, now: float) -> bool:
    """A joiner subscribed with its join complete, at least JOINER_DWELL_S
    after that join's first object."""
    return (not state['watcher'] and state['active'] and state['join_t0'] is None
            and not state['cycle'] and state['joined_at'] is not None
            and now - state['joined_at'] >= JOINER_DWELL_S)


def pick_burst(states, n: int, trial_t: float, now: float, rng=random,
               pick_t: Optional[float] = None) -> int:
    """Have up to n random eligible joiners redial at once for the trial
    started at trial_t, their joins timed from pick_t (default trial_t);
    returns how many."""
    ready = [s for s in states if eligible(s, now)]
    picked = rng.sample(ready, min(n, len(ready)))
    for s in picked:
        s['cycle'], s['trial_t'] = True, trial_t
        s['pick_t'] = trial_t if pick_t is None else pick_t
        s['wake'].set()
    return len(picked)


class PacedPicks:
    """One batch's share of a join-rate trial: n joiners redial, evenly
    spaced over window_s from t, each join timed from its own pick. A pick
    the pool cannot fill now stays owed until the window ends."""

    def __init__(self, t: float, n: int, window_s: float):
        self.t, self.n, self.window_s = t, n, window_s
        self.picked = 0

    def step(self, states, now: float, tally: dict, rng=random) -> bool:
        """Pick what is due by now; True once the window has ended."""
        due = min(self.n, math.floor(max(0.0, now - self.t) * self.n / self.window_s))
        if due > self.picked:
            k = pick_burst(states, due - self.picked, self.t, now, rng, pick_t=now)
            if k:
                self.picked += k
                tally['trial_picked'].append((self.t, k))
        if now >= self.t + self.window_s:
            tally['trial_done'].append(self.t)
            return True
        return False


def watcher_count(k: int, share) -> int:
    """Watchers among a batch of k: ceil(share x k), all without a share."""
    return k if share is None else min(k, math.ceil(share * k))


def renew_stats(state, old):
    """A fresh TrackStats for a cycled slot's next viewer: a leave and
    rejoin is not loss. The old one's totals carry into the report."""
    c = state['carried']
    if old is not None:
        c['loss'] += old.total_lost
        c['total_bytes'] += old.total_bytes
        c['total_objs'] += old.total_objects
        if getattr(old, 'counts_shed', False):
            for key, n in (('shed', old.total_shed),
                           ('shed_groups', old.groups_shed),
                           ('shed_streams', old.streams_shed)):
                c[key] = c.get(key, 0) + n
    state['lost'] = 0
    state['lost_at'] = float('-inf')
    if state.get('hist') is not None:
        state['hist'].clear()
    if state.get('track_hist'):
        state['track_hist'].clear()
    new_stats = state.get('new_stats')
    state['stats'] = new_stats() if new_stats else TrackStats(group_loss=True)
    return state['stats']


async def _subscriber_batch_task(config: Dict[str, Any], mp_stop_event,
                                 events_queue):
    """Host config['batch_size'] subscriptions on one event loop, each
    self-healing via _slot_supervisor. Posts one aggregate batch_stats
    event per STATS_INTERVAL_S:

      {"kind": "batch_stats", "worker_id": W, "batch_size": K,
       "active": <subscribed slots>, "delivering": <slots at rate>,
       "t", "dt", "rx_bytes", "rx_objs" (deltas over dt),
       "lat_n", "lat_p90_ms", "lat_mean_ms" (worst slot with samples),
       "jitter_ms", "loss", "total_bytes", "total_objs",
       "refused" (subscribes the relay refused so far), "refusing" (slots
       whose last subscribe it refused), "refused_reason",
       "lossy" (slots that lost an object in the window), "late" (slots
       with p90 over config 'slot_latency_ms'), "track_starved" (slots
       with a track that stopped advancing; config 'sparse_tracks' are
       exempt), "judged" (slots the health fields cover),
       "reports_rx", "reports_served" (session analytics reports received
       and served over dt), "shed", "shed_groups", "shed_streams" (with
       config 'delivery_timeout': objects, whole groups and streams the
       delivery timeout dropped, apart from "loss"), "ended", "readds",
       "reopened" (every slot's subscriptions the relay ended, re-adds,
       redials after a lost session), "ended_reason", "idle", "idle_ready"
       (slots idle now, and those of them re-addable), "readd_used"
       (re-adds config 'readd' granted that were taken or lapsed), and
       new_join_tally()'s fields}

    config 'readd' (a shared Array: re-adds granted so far, the time the
    latest grant starts) re-adds idle slots, longest idle first, one per
    config 'stagger' seconds; a grant no slot is ready for lapses.

    "loss" counts whole groups and group tails a slot never got. A slot
    is delivering per slot_delivering() against config 'per_sub_mbps'
    over config 'keep_window' seconds (without per_sub_mbps every
    subscribed slot passes that test), and only while not lossy, late
    or track-starved.

    config 'trial' (a shared Array: trial start time, joiners, and for a
    join-rate trial its window in seconds) starts a join trial
    when its time changes: that many eligible joiners redial at once
    (pick_burst), or paced over the window (PacedPicks). The first watcher_count(K, config 'watchers') slots
    are watchers; once a trial has started the health fields (all but the
    totals and the join tally) cover watchers only. "eligible" counts the
    joiners a trial could pick now.

    config 'watch_bursts': every slot only watches, and each trial posts what
    they got around it (_watch_bursts) in place of cycling joiners; "head" is
    then the main track's WatchLog.head().
    """
    worker_id = config['worker_id']
    K = max(1, int(config.get('batch_size', 1)))
    stagger = float(config.get('stagger', 0.0))
    relay = parse_relay_url(config['relay_url'],
                            force_quic=config.get('force_quic', False))
    stop_ev = _bridge_stop_event(mp_stop_event)

    per_sub_mbps = config.get('per_sub_mbps') or 0.0
    expected_bps = per_sub_mbps * 1e6 / 8
    window_s = float(config.get('keep_window', 3.0))
    behind_ms = float(config.get('too_far_behind') or 0.0) * 1000
    late_ms = float(config.get('slot_latency_ms') or 0.0)
    sparse = frozenset(config.get('sparse_tracks') or ())

    trial = config.get('trial')
    readd = config.get('readd')
    granted = {'used': 0}
    tally = new_join_tally()
    # (stats, state) per slot; stats persist across a slot's reopens, and
    # state['stats'] replaces them once it cycles.
    n_watch = watcher_count(K, config.get('watchers'))
    slots = [(new_viewer_stats(config), new_slot_state(tally, i < n_watch))
             for i in range(K)]
    serve = config.get('serve_session_analytics')
    reports = {'reports_rx': 0}
    for _, state in slots:
        state['new_stats'] = partial(new_viewer_stats, config)
        state['reports'] = reports
    log = None
    if config.get('watch_bursts'):
        log = join_burst.WatchLog(K, config['trackname'])
        for i, (_, state) in enumerate(slots):
            state['watch_log'] = partial(log.add, i)

    async def _batch_stats_loop():
        last_t = time.monotonic()
        served_before = 0
        while not stop_ev.is_set():
            await asyncio.sleep(STATS_INTERVAL_S)
            now = time.monotonic()
            agg_bytes = agg_objs = agg_iv_lost = 0
            cum_loss = total_bytes = total_objs = 0
            worst_p90 = worst_mean = None
            lat_n = 0
            jitter_sum = 0.0
            jitter_n = 0
            active = delivering = 0
            refused = refusing = 0
            refused_reason = None
            behind = resubscribed = lossy = late = judged = ready = 0
            starved_n = 0
            shed = shed_groups = shed_streams = 0
            ended = readds = reopened = idle = idle_ready = 0
            ended_reason = None
            cycling = trial is not None and trial[0] > 0
            for stats, state in slots:
                ready += eligible(state, now)
                stats = state.get('stats') or stats
                join_expire(state, now)
                snap = stats.snapshot()
                carried = state['carried']
                total_bytes += snap['total_bytes'] + carried['total_bytes']
                total_objs += snap['total_objs'] + carried['total_objs']
                ended += state['ended']
                ended_reason = state['ended_reason'] or ended_reason
                readds += state['readds']
                reopened += state['reopened']
                idle += state['idle']
                idle_ready += readd_ready(state, now)
                if cycling and not state['watcher']:
                    continue
                judged += 1
                refused += state['refused']
                refusing += state['refusing']
                refused_reason = state['refused_reason'] or refused_reason
                resubscribed += state['resubscribed']
                if behind_ms and slot_too_far_behind(
                        state, snap['lat_p90_ms'] if snap['lat_n'] else None,
                        now, behind_ms):
                    behind += 1
                agg_bytes += snap['rx_bytes']
                agg_objs += snap['rx_objs']
                agg_iv_lost += snap['iv_lost']
                cum_loss += snap['loss'] + carried['loss']
                shed += snap.get('shed', 0) + carried.get('shed', 0)
                shed_groups += (snap.get('shed_groups', 0)
                                + carried.get('shed_groups', 0))
                shed_streams += (snap.get('shed_streams', 0)
                                 + carried.get('shed_streams', 0))
                hist = state['hist']
                hist.append((now, snap['total_bytes']))
                while hist and hist[0][0] < now - window_s - STATS_INTERVAL_S:
                    hist.popleft()
                ok, lost, slow, starved = judge_slot(
                    state, snap, now, window_s, expected_bps, late_ms, sparse)
                if snap['lat_n']:
                    lat_n += snap['lat_n']
                    p90, mean = snap['lat_p90_ms'], snap['lat_mean_ms']
                    worst_p90 = p90 if worst_p90 is None else max(worst_p90, p90)
                    worst_mean = (mean if worst_mean is None
                                  else max(worst_mean, mean))
                jitter_sum += snap['jitter_ms']
                jitter_n += 1
                if state['active']:
                    active += 1
                    delivering += ok
                    lossy += lost
                    late += slow
                    starved_n += starved
            served = (sum(served_reports(state) for _, state in slots)
                      if serve else 0)
            reports_rx, reports['reports_rx'] = reports['reports_rx'], 0
            _post(events_queue, {
                'kind': 'batch_stats', 'worker_id': worker_id,
                'batch_size': K, 'active': active,
                'delivering': delivering,
                't': now, 'dt': now - last_t,
                'rx_bytes': agg_bytes, 'rx_objs': agg_objs,
                'iv_lost': agg_iv_lost, 'loss': cum_loss,
                'lat_n': lat_n,
                'lat_p90_ms': 0.0 if worst_p90 is None else worst_p90,
                'lat_mean_ms': 0.0 if worst_mean is None else worst_mean,
                'jitter_ms': jitter_sum / jitter_n if jitter_n else 0.0,
                'total_bytes': total_bytes, 'total_objs': total_objs,
                'refused': refused, 'refusing': refusing,
                'refused_reason': refused_reason,
                'behind': behind, 'resubscribed': resubscribed,
                'lossy': lossy, 'late': late, 'track_starved': starved_n,
                'judged': judged, 'eligible': ready,
                'head': log.head() if log else None,
                'reports_rx': reports_rx,
                'reports_served': served - served_before,
                'shed': shed, 'shed_groups': shed_groups,
                'shed_streams': shed_streams,
                'ended': ended, 'ended_reason': ended_reason,
                'readds': readds, 'reopened': reopened, 'idle': idle,
                'idle_ready': idle_ready, 'readd_used': granted['used'],
                **take_join_tally(tally),
            })
            last_t, served_before = now, served

    async def _trial_loop():
        states = [state for _, state in slots]
        seen = 0.0
        paced = None
        while not stop_ev.is_set():
            with trial.get_lock():
                t, n = trial[0], int(trial[1])
                window = trial[2] if len(trial) > 2 else 0.0
            now = time.monotonic()
            if t > 0 and t != seen:
                seen = t
                if window > 0:
                    paced = PacedPicks(t, n, window)
                else:
                    paced = None
                    tally['trial_picked'].append((t, pick_burst(states, n, t, now)))
            if paced is not None and paced.step(states, now, tally):
                paced = None
            await asyncio.sleep(TRIAL_POLL_S)

    async def _readd_loop():
        states = [state for _, state in slots]
        while not stop_ev.is_set():
            with readd.get_lock():
                total, start = int(readd[0]), readd[1]
            now = time.monotonic()
            if total > granted['used'] and now >= start:
                ready = [s for s in states if readd_ready(s, now)]
                if not ready:
                    granted['used'] = total
                else:
                    s = min(ready, key=lambda s: s['idle_at'])
                    s['readd'] = True
                    _wake(s)
                    granted['used'] += 1
                    await asyncio.sleep(stagger)
                    continue
            await asyncio.sleep(STOP_POLL_S)

    # One picoquic thread; one source port per sub, so a relay hashing them
    # spreads them like viewers.
    shared = SharedTransport(ring_capacity=min(SHARED_RING_MAX, SHARED_RING_PER_SUB * K),
                             sockets=K)
    supervisors = [
        asyncio.create_task(
            _slot_supervisor(config, relay, stop_ev, stats, state,
                             i * stagger, shared))
        for i, (stats, state) in enumerate(slots)
    ]
    stats_task = asyncio.create_task(_batch_stats_loop())
    if log is not None:
        supervisors.append(asyncio.create_task(_watch_bursts(
            worker_id, trial, log, [state for _, state in slots], stop_ev,
            events_queue)))
    elif trial is not None:
        supervisors.append(asyncio.create_task(_trial_loop()))
    if readd is not None:
        supervisors.append(asyncio.create_task(_readd_loop()))
    stop_task = asyncio.create_task(stop_ev.wait())
    try:
        await stop_task
    finally:
        for t in [stats_task, *supervisors]:
            t.cancel()
        for t in [stats_task, *supervisors]:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        shared.close()


def sub_batch_worker_entry(config: Dict[str, Any], mp_stop_event,
                           events_queue):
    """Process entrypoint for a batched subscriber worker."""
    _setup_quiet_logging(config.get('logdir'),
                         f"subw-{config['worker_id']}",
                         config.get('debug', False))
    _ignore_sigint()
    try:
        asyncio.run(_subscriber_batch_task(config, mp_stop_event,
                                           events_queue))
    except KeyboardInterrupt:
        pass


async def _watch_bursts(worker_id, trial, log, states, stop_ev,
                        events_queue) -> None:
    """Post a "burst_watch" report on each burst: what the watchers got
    around it (WatchLog.take) and the sessions they lost since its start."""
    done, reopened = 0.0, None
    while not stop_ev.is_set():
        before = time.monotonic()
        await asyncio.sleep(TRIAL_POLL_S)
        now = time.monotonic()
        log.lag.append((now, now - before - TRIAL_POLL_S))
        t = trial[0]
        if t <= done or now < t:
            continue
        total = sum(state['reopened'] for state in states)
        if reopened is None:
            reopened = total
        if now >= t + join_burst.COLLECT_S:
            _post(events_queue, {
                'kind': 'burst_watch', 'worker_id': worker_id, 't': t,
                'sessions_lost': total - reopened, **log.take(t)})
            done, reopened = t, None


async def _join_once(config, relay, shared, t: float, stop_ev) -> dict:
    """One viewer joins for a burst at time.monotonic() t, watches until
    LEAVE_S after it and leaves; its Joiner.record()."""
    stats = {name: TrackStats(group_loss=True, **_stats_options(config))
             for name in viewer_tracks(config)}
    cached = bool(config.get('join_cached'))
    joiner = join_burst.Joiner(config['trackname'], stats, t, cached)
    leave = t + join_burst.LEAVE_S
    stage, record = 'connect', None
    try:
        async with asyncio.timeout(leave - time.monotonic()) as limit:
            async with viewer_client(config, relay, shared).connect() as session:
                stage = 'setup'
                await session.client_session_init()
                stage = 'subscribe'
                tracks = []
                for name in stats:
                    track = SubscribedTrack(session, config['namespace'],
                                            trackname=name,
                                            on_object=partial(joiner.live, name))
                    ask = (ask_cached(session, partial(joiner.from_cache, name))
                           if cached else {})
                    await track.subscribe(filter_type=FilterType(
                        config.get('sub_filter', FilterType.LATEST_OBJECT)), **ask)
                    tracks.append(track)
                joiner.sub_ms = joiner.since_ms()
                stage = 'watch'
                limit.reschedule(None)
                waits = track_end_waiters(tracks) | {
                    asyncio.ensure_future(stop_ev.wait())}
                try:
                    ended, _ = await asyncio.wait(
                        waits, timeout=leave - time.monotonic(),
                        return_when=asyncio.FIRST_COMPLETED)
                finally:
                    _cancel_all(waits)
                if ended and not stop_ev.is_set():
                    joiner.error = 'a track ended'
                record = joiner.record()
                session.close()
    except TimeoutError:
        joiner.error = f'{stage}: not done in {join_burst.LEAVE_S:g} s'
    except Exception as e:
        joiner.error = f'{stage}: {e or type(e).__name__}'
    return record or joiner.record()


async def _joiner_batch_task(config: Dict[str, Any], mp_stop_event,
                             events_queue):
    """Host config['batch_size'] joiners, off the relay until config 'trial'
    (a shared Array: burst start time, joiners) sets a burst, then posting a
    "burst_joins" report of it."""
    relay = parse_relay_url(config['relay_url'],
                            force_quic=config.get('force_quic', False))
    stop_ev = _bridge_stop_event(mp_stop_event)
    trial = config['trial']
    done = 0.0
    while not stop_ev.is_set():
        await asyncio.sleep(TRIAL_POLL_S)
        with trial.get_lock():
            t, n = trial[0], int(trial[1])
        if t <= done:
            continue
        done = t
        # A transport per burst: no joiner resumes an earlier TLS session.
        shared = SharedTransport(
            ring_capacity=min(SHARED_RING_MAX, SHARED_RING_PER_SUB * max(1, n)),
            sockets=n)
        await asyncio.sleep(t - time.monotonic())
        joins = await asyncio.gather(*(
            _join_once(config, relay, shared, t, stop_ev) for _ in range(n)))
        shared.close()
        _post(events_queue, {'kind': 'burst_joins', 't': t, 'joins': joins,
                             'worker_id': config['worker_id']})


def joiner_batch_worker_entry(config: Dict[str, Any], mp_stop_event,
                              events_queue):
    """Process entrypoint for a batch of joiners."""
    _setup_quiet_logging(config.get('logdir'),
                         f"join-{config['worker_id']}",
                         config.get('debug', False))
    _ignore_sigint()
    asyncio.run(_joiner_batch_task(config, mp_stop_event, events_queue))


# ---------------------------------------------------------------------------
# Publisher worker — for adaptive_bench BW mode + (eventually) loopback bench
# ---------------------------------------------------------------------------

def bench_track(session, config: Dict[str, Any], *, rate: float,
                num_subgroups: int, **kwargs):
    """The bench publisher's track: a VideoTrack when config names a
    'video' profile ('video_fps', and 'group_size' as the GOP), else
    object_size x num_subgroups at `rate`."""
    from aiomoqt.track import VideoTrack
    if config.get('video'):
        return VideoTrack(session, config['namespace'], config['trackname'],
                          resolution=config['video'],
                          fps=config['video_fps'],
                          gop_size=config['group_size'])
    return PublishedTrack(session, namespace=config['namespace'],
                          trackname=config['trackname'],
                          object_size=config['object_size'],
                          group_size=config.get('group_size', 10000),
                          num_subgroups=num_subgroups, rate=rate, **kwargs)


async def _publisher_task(config: Dict[str, Any], mp_stop_event,
                          rate_queue, events_queue):
    """Connect to relay, publish a track, drive paced object generation
    at a rate controllable from the parent via rate_queue.

    rate_queue messages: {'rate_ops': float}  (objects/sec aggregate)
    events_queue stats: {'kind':'pub_stats', 't', 'tx_bytes', 'tx_objs',
                          'cumulative_bytes', 'cumulative_objs'} every 1s.
    """
    relay = parse_relay_url(config['relay_url'],
                            force_quic=config.get('force_quic', False))
    client = MOQTClient(
        relay.host, relay.port,
        path=relay.path or "",
        use_quic=relay.use_quic,
        verify_tls=not config.get('insecure', False),
        supported_drafts=config.get('draft'),
        keylog_filename=config.get('keylogfile'),
        libquicr_compat=apply_compat(config.get('compat')),
        **_transport_options(config),
    )

    stop_ev = _bridge_stop_event(mp_stop_event)
    iv_bytes = 0
    iv_objs = 0
    total_bytes = 0
    total_objs = 0

    try:
        async with client.connect() as session:
            await session.client_session_init()

            _num_sg = max(1, config.get('num_subgroups', 1))
            from aiomoqt.types import ForwardingPreference
            _fwd = (ForwardingPreference.DATAGRAM
                    if config.get('delivery') == 'datagram'
                    else ForwardingPreference.SUBGROUP)
            track = bench_track(
                session, config,
                rate=config.get('initial_rate_ops', 0.0),
                num_subgroups=_num_sg,
                forwarding=_fwd,
            )
            track._stats_header_printed = True
            track._quiet = True

            await track.publish(
                announce_namespace=config.get('pub_ns', False)
                                   or config.get('pub_both', False),
                publish_track=not config.get('pub_ns', False)
                              or config.get('pub_both', False),
            )
            for name, size, rate, datagram in config.get('side_tracks', ()):
                side = PublishedTrack(
                    session, namespace=config['namespace'], trackname=name,
                    object_size=size, rate=rate,
                    group_size=(config.get('audio_per_group') or 1
                                if name == 'audio' else 1),
                    forwarding=(ForwardingPreference.DATAGRAM if datagram
                                else ForwardingPreference.SUBGROUP))
                side._stats_header_printed = True
                side._quiet = True
                if config.get('pub_ns') and not config.get('pub_both'):
                    side.attach()
                else:
                    await side.publish(announce_namespace=False,
                                       publish_track=True)

            _post(events_queue, {
                'kind': 'pub_health', 'state': 'published',
                't': time.monotonic(),
            })

            async def _rate_listener():
                """Drain rate_queue without blocking; mutate track.rate.
                Both rate_ops on the wire and PublishedTrack.rate are
                AGGREGATE objects/sec (the track divides by
                num_subgroups in its send loop) — assign verbatim.
                """
                while not stop_ev.is_set():
                    try:
                        msg = rate_queue.get_nowait()
                        if isinstance(msg, dict) and 'rate_ops' in msg:
                            track.rate = float(msg['rate_ops'])
                    except Exception:
                        await asyncio.sleep(0.05)
                        continue

            async def _stats_loop():
                """Per-second pub stats. tx_bytes counts bytes the
                publisher has *queued* via send_stream_data; wire_bytes
                counts what picoquic has actually placed on the wire.
                The two diverge during slow-start and any time the
                publisher's queue grows beyond the cwnd."""
                nonlocal iv_bytes, iv_objs, total_bytes, total_objs
                last_total_bytes = 0
                last_total_objs = 0
                last_wire_bytes = 0
                quic = getattr(session, '_quic', None)
                while not stop_ev.is_set():
                    await asyncio.sleep(STATS_INTERVAL_S)
                    cur_bytes = getattr(track, '_total_bytes', 0)
                    cur_objs = getattr(track, '_total_sent', 0)
                    iv_bytes = cur_bytes - last_total_bytes
                    iv_objs = cur_objs - last_total_objs
                    last_total_bytes = cur_bytes
                    last_total_objs = cur_objs
                    total_bytes = cur_bytes
                    total_objs = cur_objs
                    # Wire-bytes from picoquic's internal counter. The
                    # cnx pointer is only valid while the cnx is alive;
                    # swallow anything thrown by the FFI to keep the
                    # stats loop running through teardown.
                    cur_wire = 0
                    try:
                        if quic is not None:
                            cur_wire = quic.bytes_sent
                    except (Exception, SystemError):
                        cur_wire = last_wire_bytes
                    iv_wire = max(0, cur_wire - last_wire_bytes)
                    last_wire_bytes = cur_wire
                    # Per-stream TX ring depth (bytes queued in the
                    # aiopquic SPSC ring waiting for picoquic to drain).
                    # Sum and max across all open streams. Bloat shows
                    # up here when target_tx > picoquic drain rate; if
                    # this stays small but Python memory still grows,
                    # the queueing is upstream of the ring.
                    ring_depth_sum = 0
                    ring_depth_max = 0
                    n_streams = 0
                    try:
                        if quic is not None:
                            for sid in list(quic._stream_ctxs):
                                st = quic.get_stream_buf_stats(sid)
                                if st is None:
                                    continue
                                pushed, popped = st[0], st[1]
                                depth = max(0, pushed - popped)
                                ring_depth_sum += depth
                                if depth > ring_depth_max:
                                    ring_depth_max = depth
                                n_streams += 1
                    except (Exception, SystemError):
                        pass
                    _post(events_queue, {
                        'kind': 'pub_stats',
                        't': time.monotonic(),
                        'tx_bytes': iv_bytes,
                        'tx_objs': iv_objs,
                        'wire_bytes': iv_wire,
                        'cumulative_bytes': total_bytes,
                        'cumulative_objs': total_objs,
                        'cumulative_wire_bytes': cur_wire,
                        'tx_ring_depth_bytes': ring_depth_sum,
                        'tx_ring_depth_max_bytes': ring_depth_max,
                        'tx_ring_streams': n_streams,
                    })

            # Generation is launched by track.publish()'s handler
            # chain (_on_subscribe → _start_generating → track.generate)
            # when the subscriber arrives. The worker just needs to
            # stay alive — wait on rate / stats / stop tasks; the gen
            # task lives inside the session's _tasks set.
            rate_task = asyncio.create_task(_rate_listener())
            stats_task = asyncio.create_task(_stats_loop())
            stop_task = asyncio.create_task(stop_ev.wait())
            try:
                await asyncio.wait(
                    {rate_task, stats_task, stop_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                for t in (rate_task, stats_task, stop_task):
                    t.cancel()
                for t in (rate_task, stats_task, stop_task):
                    try:
                        await t
                    except (asyncio.CancelledError, Exception):
                        pass

            _post(events_queue, {
                'kind': 'pub_health', 'state': 'closed',
                't': time.monotonic(),
            })
            session.close()
    except Exception as e:
        _post(events_queue, {
            'kind': 'pub_health', 'state': 'failed',
            'detail': f'publisher error: {e}',
            't': time.monotonic(),
        })


def pub_worker_entry(config: Dict[str, Any], mp_stop_event,
                     rate_queue, events_queue):
    """Process entrypoint. Spawned via multiprocessing.Process."""
    _setup_quiet_logging(config.get('logdir'), 'pub',
                         config.get('debug', False))
    _ignore_sigint()
    try:
        asyncio.run(_publisher_task(config, mp_stop_event,
                                     rate_queue, events_queue))
    except KeyboardInterrupt:
        pass


# ---------------------------------------------------------------------------
# Loopback server worker — adaptive_bench --mp-loopback. Acts as the
# publisher endpoint for a co-located subscriber proc; talks the same
# rate_queue / pub_stats events_queue protocol as pub_worker_entry, so
# the parent's BWActuator MP path drains both modes the same way.
# ---------------------------------------------------------------------------

async def _loopback_server_task(config: Dict[str, Any], mp_stop_event,
                                  rate_queue, events_queue):
    from aiomoqt.server import MOQTServer
    from aiomoqt.types import MOQTMessageType

    stop_ev = _bridge_stop_event(mp_stop_event)
    _num_sg = max(1, config.get('num_subgroups', 1))
    initial_rate = config.get('initial_rate_ops', 0.0)
    track_holder: Dict[str, Any] = {'track': None}

    async def _on_subscribe(session, msg):
        track = bench_track(session, config, rate=initial_rate,
                            num_subgroups=_num_sg)
        track._stats_header_printed = True
        track._quiet = True
        ok = session.subscribe_ok(request_msg=msg)
        track.track_alias = ok.track_alias
        track._generating = True
        track_holder['track'] = track
        try:
            await track.generate(session, ok.track_alias)
        finally:
            track_holder['track'] = None

    async def _rate_listener():
        while not stop_ev.is_set():
            try:
                rmsg = rate_queue.get_nowait()
                track = track_holder['track']
                if (track is not None and isinstance(rmsg, dict)
                        and 'rate_ops' in rmsg):
                    track.rate = float(rmsg['rate_ops'])
            except Exception:
                await asyncio.sleep(0.05)
                continue

    async def _stats_loop():
        last_total_bytes = 0
        last_total_objs = 0
        last_wire_bytes = 0
        while not stop_ev.is_set():
            await asyncio.sleep(STATS_INTERVAL_S)
            track = track_holder['track']
            if track is None:
                continue
            cur_bytes = getattr(track, '_total_bytes', 0)
            cur_objs = getattr(track, '_total_sent', 0)
            iv_bytes = cur_bytes - last_total_bytes
            iv_objs = cur_objs - last_total_objs
            last_total_bytes = cur_bytes
            last_total_objs = cur_objs
            cur_wire = 0
            quic = getattr(track.session, '_quic', None)
            try:
                if quic is not None:
                    cur_wire = quic.bytes_sent
            except (Exception, SystemError):
                cur_wire = last_wire_bytes
            iv_wire = max(0, cur_wire - last_wire_bytes)
            last_wire_bytes = cur_wire
            ring_depth_sum = 0
            ring_depth_max = 0
            n_streams = 0
            try:
                if quic is not None:
                    for sid in list(quic._stream_ctxs):
                        st = quic.get_stream_buf_stats(sid)
                        if st is None:
                            continue
                        pushed, popped = st[0], st[1]
                        depth = max(0, pushed - popped)
                        ring_depth_sum += depth
                        if depth > ring_depth_max:
                            ring_depth_max = depth
                        n_streams += 1
            except (Exception, SystemError):
                pass
            _post(events_queue, {
                'kind': 'pub_stats',
                't': time.monotonic(),
                'tx_bytes': iv_bytes,
                'tx_objs': iv_objs,
                'wire_bytes': iv_wire,
                'cumulative_bytes': cur_bytes,
                'cumulative_objs': cur_objs,
                'cumulative_wire_bytes': cur_wire,
                'tx_ring_depth_bytes': ring_depth_sum,
                'tx_ring_depth_max_bytes': ring_depth_max,
                'tx_ring_streams': n_streams,
            })

    server = MOQTServer(
        host=config.get('host', 'localhost'),
        port=config['port'],
        certificate=config['cert'],
        private_key=config['key'],
        path=config.get('path', ''),
        supported_drafts=config.get('draft'),
        **_transport_options(config),
    )
    server.register_handler(MOQTMessageType.SUBSCRIBE, _on_subscribe)
    await server.serve()
    _post(events_queue, {
        'kind': 'pub_health', 'state': 'published',
        't': time.monotonic(),
    })

    rate_task = asyncio.create_task(_rate_listener())
    stats_task = asyncio.create_task(_stats_loop())
    stop_task = asyncio.create_task(stop_ev.wait())
    try:
        await asyncio.wait(
            {rate_task, stats_task, stop_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
    finally:
        for t in (rate_task, stats_task, stop_task):
            t.cancel()
        for t in (rate_task, stats_task, stop_task):
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        try:
            server.close()
        except Exception:
            pass

    _post(events_queue, {
        'kind': 'pub_health', 'state': 'closed',
        't': time.monotonic(),
    })


def loopback_server_entry(config: Dict[str, Any], mp_stop_event,
                           rate_queue, events_queue):
    """Process entrypoint. Spawned via multiprocessing.Process for
    --mp-loopback mode (adaptive_bench)."""
    _setup_quiet_logging(config.get('logdir'), 'loopback-server',
                         config.get('debug', False))
    _ignore_sigint()
    try:
        asyncio.run(_loopback_server_task(config, mp_stop_event,
                                            rate_queue, events_queue))
    except KeyboardInterrupt:
        pass
