"""Metric Reports (draft-marzot-moq-client-analytics): the report model, the
catalog's request for them, and the analytics track that carries them.

A reporter publishes one analytics track per session: one report per
group, Group ID its `generatedAt` kept strictly increasing, the report as
object 0 and the end of the group, at publisher priority 255. It is
PUBLISHed at Forward State 0 and reports only while its peer forwards;
a resumed track answers with its Largest Location. A refused PUBLISH
ends it; end() sends a final report, its sets ended, then PUBLISH_DONE. A
REDIRECT or a GOAWAY on its request stream moves it (follow_move()).

Set ids are the set type and a natural key, ':'-joined (label()). N
counts the reporter's sessions from 1, and the sets of a session carry
it: `session:N`, `transport:N`, `requests:N:KIND:DIRECTION`,
`inbound-track:N:NAME`, `subscription:N:REQUEST_ID`. Members aiomoqt adds
carry EXT_PREFIX.
"""
from __future__ import annotations

import asyncio
import bisect
import contextlib
import json
import logging
import math
import secrets
import sys
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..cat import DEFAULT_TOKEN_TYPE, decode_token_file
from ..messages import AuthToken
from ..session_metrics import refresh_path
from ..track import PublishedTrack, TrackEndKind
from ..types import MOQTRequestError
from ..utils.url import parse_relay_url
from .catalog import PACKAGING_MOQANALYTICS, CatalogTrack

logger = logging.getLogger(__name__)

ROLE = 'metrics'
JSON_MIME_TYPE = 'application/moq-analytics+json'
REPORT_VERSION = 'draft-00'
REPORTER_ID_PLACEHOLDER = '%reporterId%'
# `{ns}` stands for the broadcast namespace.
DEFAULT_NAMESPACE = '{ns}/analytics/' + REPORTER_ID_PLACEHOLDER
DEFAULT_TRACK = 'analytics'
DEFAULT_INTERVAL_MS = 2000
# A catalog asking for reports more often than this is answered this often;
# the draft lets a reporter use a longer interval than asked.
MIN_INTERVAL_MS = 500
PRIORITY = 255
# Names of members and reporter fields the draft does not define.
EXT_PREFIX = 'net.marzresearch.aiomoqt.'
# Reporter field: the report carries modelled values (--simulate-player).
SIMULATED = EXT_PREFIX + 'simulated'

# The metric set types the drafts define.
METRIC_SETS = ('session', 'requests', 'transport', 'outbound-track',
               'inbound-track', 'subscription', 'media-source',
               'inbound-media', 'playback', 'environment', 'relay')
# Every set a client reports: all but the relay's.
CLIENT_SETS = tuple(s for s in METRIC_SETS if s != 'relay')
# What a subscriber is asked for by default; it sends those it has.
VIEWER_SETS = CLIENT_SETS


def new_reporter_id() -> str:
    """16 random hex digits."""
    return secrets.token_hex(8)


def label(type_: str, *key: Any) -> str:
    """A metric set id: its type and natural key, ':'-joined."""
    return ':'.join((type_, *map(str, key)))


def ext(name: str) -> str:
    """The member name of aiomoqt's own member `name`."""
    return EXT_PREFIX + name


def metric_set(type_: str, id_: str, timestamp: int,
               **members: Any) -> Dict[str, Any]:
    """A metric set; a member that is None or a non-finite number was not
    measured and is left out, never reported as zero."""
    out: Dict[str, Any] = {'type': type_, 'id': id_, 'timestamp': timestamp}
    for key, value in members.items():
        if value is None:
            continue
        if isinstance(value, float) and not math.isfinite(value):
            continue
        out[key] = value
    return out


def namespace_problem(template: str) -> Optional[str]:
    """Why a namespace template is unusable, or None."""
    if REPORTER_ID_PLACEHOLDER not in template:
        return f'must contain {REPORTER_ID_PLACEHOLDER}'
    if '' in template.split('/'):
        return 'empty namespace field'
    return None


def fill_namespace(namespace: str, reporter_id: str) -> str:
    return namespace.replace(REPORTER_ID_PLACEHOLDER, reporter_id)


def report_interval_ms(seconds: float) -> int:
    """A report interval in seconds as reportInterval's whole ms, rounded;
    ValueError unless it is finite and rounds to 1 ms or more."""
    if not (math.isfinite(seconds) and round(seconds * 1000) >= 1):
        raise ValueError(f"report interval {seconds!r} s: needs a finite "
                         f"value of 1 ms or more")
    return round(seconds * 1000)


def parse_sets(text: str) -> Tuple[str, ...]:
    """A comma-separated list of metric set types; ValueError on an
    unknown one or an empty list."""
    sets = tuple(s.strip() for s in text.split(',') if s.strip())
    unknown = [s for s in sets if s not in METRIC_SETS]
    if not sets or unknown:
        raise ValueError(f"unknown {', '.join(unknown) or 'list'}; known: "
                         f"{', '.join(METRIC_SETS)}")
    return sets


def publish_track(namespace: str, track: str = DEFAULT_TRACK,
                  interval_ms: int = DEFAULT_INTERVAL_MS,
                  metric_sets=VIEWER_SETS,
                  collector: Optional[str] = None) -> CatalogTrack:
    """The catalog publishTracks entry asking each subscriber to report:
    on `namespace` (`%reporterId%` in place), on its own session, or with
    `collector` to that URI (msf-02 connectionURI)."""
    extra: Dict[str, Any] = {'metricSets': list(metric_sets),
                             'reportInterval': interval_ms}
    return CatalogTrack(
        namespace=namespace, name=track, packaging=PACKAGING_MOQANALYTICS,
        isLive=True, role=ROLE, mimeType=JSON_MIME_TYPE,
        connectionURI=collector, extra=extra)


@dataclass
class AnalyticsRequest:
    """Where and how reports are asked for."""
    namespace: str
    track: str = DEFAULT_TRACK
    interval_ms: int = DEFAULT_INTERVAL_MS
    # None: every set the reporter has.
    metric_sets: Optional[Tuple[str, ...]] = None
    connection_uri: Optional[str] = None
    auth_info: Optional[Dict[str, Any]] = None


def find_request(publish_tracks, catalog_namespace: Optional[str] = None
                 ) -> Optional[AnalyticsRequest]:
    """The first JSON analytics track a catalog's publishTracks asks for;
    None when there is none."""
    return next(iter(find_requests(publish_tracks, catalog_namespace)), None)


def find_requests(publish_tracks, catalog_namespace: Optional[str] = None
                  ) -> List[AnalyticsRequest]:
    """Every JSON analytics track a catalog's publishTracks asks for, in
    order; an entry naming the same track at the same place as an earlier
    one is left out."""
    out: List[AnalyticsRequest] = []
    seen = set()
    for t in publish_tracks or ():
        if (t.packaging != PACKAGING_MOQANALYTICS or t.role != ROLE
                or t.mimeType != JSON_MIME_TYPE or not t.name):
            continue
        namespace = t.namespace or catalog_namespace
        if not namespace:
            continue
        interval = t.extra.get('reportInterval')
        if (isinstance(interval, (int, float)) and not isinstance(
                interval, bool) and math.isfinite(interval)):
            interval = max(MIN_INTERVAL_MS, round(interval))
        else:
            interval = DEFAULT_INTERVAL_MS
        sets = t.extra.get('metricSets')
        sets = (tuple(s for s in sets if isinstance(s, str))
                if isinstance(sets, list) else None)
        # The draft's spellings of the msf-02 fields.
        uri = t.connectionURI or t.extra.get('connectionUri')
        key = (uri, namespace, t.name)
        if key in seen:
            continue
        seen.add(key)
        auth = t.authInfo
        if auth is None and isinstance(t.extra.get('token'), str):
            auth = {'cat': t.extra['token']}
        out.append(AnalyticsRequest(namespace, t.name, interval, sets, uri,
                                    auth if isinstance(auth, dict) else None))
    return out


def collector_allowed(uri: str, relay_url: Optional[str],
                      allow=()) -> bool:
    """Whether reports may go to `uri`: the host of `relay_url` (msf-02
    §13.6), a host in `allow`, or any with `*` there."""
    if '*' in allow:
        return True
    try:
        host = parse_relay_url(uri).host
        relay = parse_relay_url(relay_url).host if relay_url else None
    except ValueError:
        return False
    return host == relay or host in allow


class TokenAuth:
    """A fixed token presented in SETUP, as MOQTClient's `auth`."""

    def __init__(self, value: bytes, token_type: int = DEFAULT_TOKEN_TYPE):
        self.value = value
        self.token_type = int(token_type)

    def mint(self, *_args: Any, **_kwargs: Any) -> AuthToken:
        return AuthToken(self.value, self.token_type)


def collector_auth(auth_info: Optional[Dict[str, Any]],
                   token_type: int = DEFAULT_TOKEN_TYPE
                   ) -> Optional[TokenAuth]:
    """The CAT in `authInfo.cat` (a string, or the first of a list):
    UTF-8 text, or decoded after a `base64:` or `hex:` prefix, as token
    files are. None when there is none; ValueError when it does not
    decode."""
    cat = (auth_info or {}).get('cat')
    if isinstance(cat, list):
        cat = next((c for c in cat if isinstance(c, str)), None)
    if not isinstance(cat, str):
        return None
    return TokenAuth(decode_token_file(cat.encode()), token_type)


# -- session and transport sets ------------------------------------------

def session_set(session, now_ms: int, setup_s: Optional[float] = None,
                id_: str = 'S1', transport_id: str = 'T1', *,
                role: Optional[str] = None,
                session_uid: Optional[int] = None,
                lifetime: bool = False) -> Dict[str, Any]:
    """`lifetime`: with `startedAt` and `goawayCount`. `setup_s` None:
    the session's own `setup_time`."""
    draft = getattr(session, 'negotiated_draft', None)
    if setup_s is None:
        setup_s = getattr(session, 'setup_time', None)
    return metric_set(
        'session', id_, now_ms, role=role, transportId=transport_id,
        version=f'draft-{draft}' if draft else None,
        binding='webtransport' if getattr(session, '_is_wt', False)
        else 'quic',
        state=session_state(session), setupTime=setup_s,
        sessionUid=None if session_uid is None else f'{session_uid:016x}',
        peerReporterId=getattr(session, 'peer_reporter_id', None),
        **(lifetime_members(session) if lifetime else {}))


def session_state(session) -> str:
    """`closed`; `draining` once either end has sent GOAWAY on the
    session; else `established`."""
    if getattr(session, '_close_err', None) is not None:
        return 'closed'
    if (getattr(session, 'goaway_received', None) is not None
            or getattr(session, '_goaway_sent', False)):
        return 'draining'
    return 'established'


def lifetime_members(session) -> Dict[str, Any]:
    """A session set's `startedAt` (setup completed) and `goawayCount`
    (GOAWAYs received), as the session counts them."""
    return {'startedAt': getattr(session, 'started_at', None),
            'goawayCount': getattr(session, 'goaways_received', None)}


def histogram(values, bounds: Tuple[float, ...]) -> Dict[str, Any]:
    """A histogram member of `values`, in seconds."""
    counts = [0] * (len(bounds) + 1)
    for v in values:
        counts[bisect.bisect_left(bounds, v)] += 1
    out: Dict[str, Any] = {'count': len(values),
                           'sum': round(sum(values), 6)}
    if values:
        out['min'] = round(min(values), 6)
        out['max'] = round(max(values), 6)
    out['bounds'] = list(bounds)
    out['counts'] = counts
    return out


# deliveryMode by the ways objects came or went: 1 datagram, 2 subgroup.
DELIVERY_MODES = {1: 'datagram', 2: 'subgroup', 3: 'mixed'}
# The longest `reason` a set carries, in characters.
REASON_MAX = 128


def reason_text(reason: Any) -> Optional[str]:
    """A peer's reason phrase as a `reason` member: printable ASCII, at
    most REASON_MAX characters; None when empty."""
    if isinstance(reason, (bytes, bytearray, memoryview)):
        reason = bytes(reason).decode('utf-8', 'replace')
    if not reason:
        return None
    return ''.join(c if ' ' <= c <= '~' else '?'
                   for c in str(reason)[:REASON_MAX])


# Sets that outlive a session: the run's playback.
_RUN_SETS = frozenset(('playback',))


def final_sets(sets: List[Dict[str, Any]], error_code: Optional[int] = None,
               reason: Any = None) -> List[Dict[str, Any]]:
    """`sets`, changed in place, as the last report before this end
    closes their session gives them: each `ended` but the run's; the
    `session` set `closed`, with the close's `errorCode` and `reason`; a
    subscription still open `done`."""
    for s in sets:
        kind = s['type']
        if kind in _RUN_SETS:
            continue
        s['ended'] = True
        if kind == 'session':
            s['state'] = 'closed'
            if error_code is not None:
                s['errorCode'] = int(error_code)
            text = reason_text(reason)
            if text is not None:
                s['reason'] = text
        elif kind == 'subscription' and s.get('state') in ('pending',
                                                           'active'):
            s['state'] = 'done'
    return sets


def _seconds(us) -> Optional[float]:
    return None if us is None else us / 1e6


# picoquic's clock: wall time on Windows, CLOCK_MONOTONIC elsewhere.
_WALL_QUIC_TIME = sys.platform == 'win32'


def _taken_ms(pq: Dict[str, Any], now_ms: int) -> int:
    """When picoquic took the path stats `pq` (their `time_us`), in ms
    since the epoch; `now_ms` without one, and never later."""
    at = pq.get('time_us')
    if not at:
        return now_ms
    if _WALL_QUIC_TIME:
        return min(now_ms, at // 1000)
    age_us = time.clock_gettime_ns(time.CLOCK_MONOTONIC) // 1000 - at
    return now_ms - max(0, age_us) // 1000


def session_role(session) -> Optional[str]:
    """`client` or `server`: this end's role in `session`."""
    is_client = getattr(session, '_is_client', None)
    return None if is_client is None else (
        'client' if is_client else 'server')


class SessionSets:
    """The `session` and `transport` sets of a reporter's session `n`:
    `session:N`, and `transport:N` until picoquic, which counts per
    path, starts the counters over on a new path: `transport:N:2` on.
    The transport set's timestamp is when picoquic took its figures.
    `lifetime`: the session set has `startedAt` and `goawayCount`."""

    def __init__(self, session, n: int, setup_s: Optional[float] = None,
                 *, lifetime: bool = True):
        self.session, self.n, self.setup_s = session, n, setup_s
        self.lifetime = lifetime
        self.id = label('session', n)
        self._path = 1
        self._counters: tuple = ()
        # The transport set last made, and those of paths since gone.
        self._last: Optional[Dict[str, Any]] = None
        self._gone: List[Dict[str, Any]] = []
        # A snapshot refresh() read, for the next transport set.
        self._fresh: Optional[Dict[str, Any]] = None

    async def refresh(self) -> None:
        """Have the next transport set's figures taken just before."""
        s = self.session
        self._fresh = await refresh_path(s)

    def __call__(self, now_ms: int) -> List[Dict[str, Any]]:
        s = self.session
        transport = self._transport(now_ms)
        return [session_set(s, now_ms, self.setup_s, id_=self.id,
                            transport_id=transport['id'],
                            role=session_role(s),
                            session_uid=getattr(s, 'session_uid', None),
                            lifetime=self.lifetime),
                transport]

    def ended(self) -> List[Dict[str, Any]]:
        """The transport sets of paths gone since the last call, with
        their last values, `ended`; each once."""
        gone, self._gone = self._gone, []
        return gone

    def _transport(self, now_ms: int) -> Dict[str, Any]:
        pq, self._fresh = self._fresh, None
        if pq is None:
            pq = self.session._path_stats()
        counters = tuple(pq.get(k) or 0 for k in (
            'bytes_sent', 'bytes_received', 'lost'))
        if pq:
            if any(a < b for a, b in zip(counters, self._counters)):
                self._path += 1
                if self._last is not None:
                    self._gone.append({**self._last, 'ended': True})
            self._counters = counters
        path = () if self._path == 1 else (self._path,)
        # Without a sample the RTT members hold picoquic's initial values.
        rtt = pq if pq.get('rtt_sample') else {}
        pacing = pq.get('pacing_rate')
        # Packet counts, not picoquic's `sent` (packet numbers, skipped ones
        # included); absent before aiopquic 0.8.0rc7.
        out = metric_set(
            'transport', label('transport', self.n, *path),
            _taken_ms(pq, now_ms),
            sessionId=self.id, bytesSent=pq.get('bytes_sent'),
            bytesReceived=pq.get('bytes_received'),
            packetsSent=pq.get('packets_sent'),
            packetsReceived=pq.get('packets_received'),
            packetsLost=pq.get('lost'),
            latestRtt=_seconds(rtt.get('rtt_sample')),
            minRtt=_seconds(rtt.get('rtt_min')),
            smoothedRtt=_seconds(rtt.get('rtt')),
            rttVar=_seconds(rtt.get('rtt_variant')),
            congestionWindow=pq.get('cwin'),
            bytesInFlight=pq.get('bytes_in_transit'),
            availableBitrate=None if pacing is None else int(pacing) * 8,
            maxDatagramSize=pq.get('send_mtu'))
        if not pq:
            return out
        # Kept apart from what callers change.
        self._last = out
        return dict(out)


def request_sets(session: Any, n: int, now_ms: int,
                 ended: bool = False) -> List[Dict[str, Any]]:
    """The `requests` sets of session `n`, one per kind and direction it
    has had requests of, from its `request_stats`; none without them.
    `ended`: the session's final sets."""
    stats = getattr(session, 'request_stats', None)
    if stats is None:
        return []
    sid = label('session', n)
    out = []
    for t in stats.tallies.values():
        s: Dict[str, Any] = {
            'type': 'requests',
            'id': label('requests', n, t.kind, t.direction),
            'timestamp': now_ms}
        if ended:
            s['ended'] = True
        s.update(kind=t.kind, direction=t.direction, sessionId=sid,
                 count=t.count, succeeded=t.succeeded, failed=t.failed,
                 cancelled=t.cancelled, active=t.active,
                 responseTime=t.response_time())
        if t.error_codes:
            s['errorCodes'] = t.error_pairs()
        out.append(s)
    return out


def subscription_state(track) -> str:
    """A SubscribedTrack's `subscription` state."""
    end = track.end
    if end is not None:
        return ('done' if end.completed or end.kind is TrackEndKind.CANCELLED
                else 'error')
    if track.publish_done is not None:
        return 'done'
    return 'pending' if track.request_id is None else 'active'


class Rate:
    """Bits per second of a byte counter between samples."""
    __slots__ = ('bytes', 'at_ms')

    def __init__(self):
        self.bytes: Optional[int] = None
        self.at_ms = 0

    def take(self, total: int, now_ms: int) -> Optional[int]:
        prev, at = self.bytes, self.at_ms
        self.bytes, self.at_ms = total, now_ms
        if prev is None or now_ms <= at or total < prev:
            return None
        return round((total - prev) * 8000 / (now_ms - at))


class InboundCounters:
    """Per track received since the counters were made, for
    `inbound-track` sets: distinct objects, their bytes, groups, repeats
    of an object already counted, the largest location, and the delivery
    mode as each group's first object came: in a datagram (`subgroup`
    None) or on a stream."""

    # Groups remembered to tell a repeat, and a new group from an old
    # one's late object.
    RECENT = 64
    # Runs of object IDs kept per group; past it the lowest is dropped.
    RUNS = 64

    def __init__(self):
        # name -> [objects, bytes, groups, repeats, largest group, its
        # largest object, {group: [start, end, ...]}, DELIVERY_MODES key]:
        # per group the sorted runs of object IDs seen, start to end - 1.
        self._tracks: Dict[str, list] = {}

    def record(self, name: str, group: int, obj: int, size: int,
               subgroup: Optional[int] = 0) -> None:
        t = self._tracks.get(name)
        if t is None:
            t = self._tracks[name] = [0, 0, 0, 0, group, obj, {}, 0]
        runs = t[6].get(group)
        if runs is None:
            t[2] += 1
            t[7] |= 1 if subgroup is None else 2
            recent = t[6]
            recent[group] = [obj, obj + 1]
            if len(recent) > self.RECENT:
                del recent[next(iter(recent))]
        elif obj == runs[-1]:
            runs[-1] = obj + 1
        elif not self._add(runs, obj):
            t[3] += 1
            return
        t[0] += 1
        t[1] += size
        if group > t[4] or (group == t[4] and obj > t[5]):
            t[4], t[5] = group, obj

    def _add(self, runs: List[int], obj: int) -> bool:
        """Put `obj` in `runs`; False when it is there already."""
        i = bisect.bisect_right(runs, obj)
        if i & 1:
            return False
        after = i > 0 and runs[i - 1] == obj
        before = i < len(runs) and runs[i] == obj + 1
        if after and before:
            del runs[i - 1:i + 1]
        elif after:
            runs[i - 1] = obj + 1
        elif before:
            runs[i] = obj
        else:
            runs[i:i] = (obj, obj + 1)
            if len(runs) > 2 * self.RUNS:
                del runs[:2]
        return True

    def restart(self, name: str) -> None:
        """Track `name` starts over: its next objects are new, whatever
        their Locations."""
        t = self._tracks.get(name)
        if t is not None:
            t[6].clear()

    def names(self) -> List[str]:
        return list(self._tracks)

    def snapshot(self, name: str) -> Dict[str, Any]:
        t = self._tracks.get(name)
        if t is None:
            return {'objectsReceived': 0, 'bytesReceived': 0,
                    'groupsReceived': 0, 'duplicateCount': 0}
        return {'deliveryMode': DELIVERY_MODES[t[7]],
                'objectsReceived': t[0], 'bytesReceived': t[1],
                'groupsReceived': t[2], 'duplicateCount': t[3],
                'largestLocation': {'group': t[4], 'object': t[5]}}


# -- the analytics track -------------------------------------------------

Collect = Callable[[int], List[Dict[str, Any]]]

# Moves followed in a row without the collection point accepting the
# track: past it the reporter stops.
MAX_MOVES = 4


@dataclass(frozen=True)
class Move:
    """Where a collection point sends an analytics track
    (draft-marzot-moq-client-analytics, "Redirecting Analytics"): `why`
    is REDIRECT, a REQUEST_ERROR to its PUBLISH, or GOAWAY, on its
    request stream. `uri` '' is the session in use; `namespace` and
    `track` None keep the track's own."""
    why: str
    uri: str = ''
    namespace: Optional[str] = None
    track: Optional[str] = None


def _text(value: bytes) -> str:
    return bytes(value).decode()


def redirect_move(redirect) -> Optional[Move]:
    """The Move a REQUEST_ERROR's Redirect (connect URI, namespace, track
    name) names; None when a field is not UTF-8."""
    uri, namespace, name = redirect
    try:
        return Move('REDIRECT', _text(uri),
                    '/'.join(_text(f).replace('/', '\\/') for f in namespace)
                    or None, _text(name) or None)
    except UnicodeDecodeError:
        return None


class AnalyticsReporter(PublishedTrack):
    """One reporter's analytics track on one session. `collect(now_ms)`
    returns its metric sets; with `metric_sets` only those types are
    sent. `role` (publisher, subscriber) names it in log lines. To go on
    from a reporter's track on another session, pass its `reporter_id`
    and `sequence`. `simulated` marks reports that carry modelled
    values.

    A collection point's REDIRECT or GOAWAY on the track's request
    stream sets `moved` and calls `on_moved(reporter)` once; follow_move()
    goes on there. One naming another URI is followed only on a session
    that verified the server's certificate. A refused or redirected track
    stops reporting; one sent a GOAWAY reports until it is ended."""

    def __init__(self, session, namespace: str, role: str, collect: Collect,
                 track: str = DEFAULT_TRACK,
                 interval_ms: int = DEFAULT_INTERVAL_MS,
                 metric_sets: Optional[Tuple[str, ...]] = None,
                 reporter_id: Optional[str] = None, sequence: int = 0,
                 simulated: bool = False):
        self.reporter_id = reporter_id or new_reporter_id()
        super().__init__(session, fill_namespace(namespace, self.reporter_id),
                         track, priority=PRIORITY)
        self._quiet = True
        self.role = role
        self.collect = collect
        if not 1 <= interval_ms < math.inf:
            raise ValueError(f"interval_ms must be 1 or more and finite, "
                             f"not {interval_ms}")
        self.interval_ms = interval_ms
        self.interval = self.interval_ms / 1000
        self.metric_sets = metric_sets
        self.sequence = sequence
        self.simulated = simulated
        self.refused: Optional[MOQTRequestError] = None
        self.moved: Optional[Move] = None
        self.on_moved: Optional[Callable[['AnalyticsReporter'], Any]] = None
        # Moves since a collection point last accepted the track.
        self.moves = 0
        self._last_group = -1
        self._kick = asyncio.Event()
        self._paused: Optional[bool] = None
        self._closer: Optional[asyncio.Task] = None
        # end()'s (error code, reason): the next report is the final one.
        self._final: Optional[tuple] = None

    def report(self, now_ms: int) -> Dict[str, Any]:
        sets = self.collect(now_ms)
        if self.metric_sets is not None:
            sets = [s for s in sets if s['type'] in self.metric_sets]
        if self._final is not None:
            final_sets(sets, *self._final)
        reporter: Dict[str, Any] = {'id': self.reporter_id}
        if self.simulated:
            reporter[SIMULATED] = True
        return {'version': REPORT_VERSION, 'reporter': reporter,
                'generatedAt': now_ms, 'sequence': self.sequence,
                'sets': sets}

    async def start(self) -> None:
        """PUBLISH at Forward State 0; reports start when the peer
        forwards. Stops, sending nothing, when the session closes."""
        logger.info(f"ANALYTICS: {self.role} {self.reporter_id} reports "
                    f"on {self._log_name} every {self.interval * 1000:g} ms")
        await self.publish(forward=0)
        self._closer = asyncio.ensure_future(self._close_with_session())

    async def _close_with_session(self) -> None:
        await self.session.async_closed()
        self._closer = None
        self.close()

    async def produce(self, out) -> None:
        loop = asyncio.get_running_loop()
        while self.refused is None:
            self._kick.clear()
            if self._final is not None:
                # end(): the final report, then End of Track.
                if self.producing:
                    await self._send(out)
                return
            if self._note_paused(not self.producing):
                await self._kick.wait()
                continue
            if await self._send(out):
                # end() came while it was being made: it was the final one.
                return
            due = loop.time() + self.interval
            # A pause wakes the wait; the resume reports at once.
            while self.producing and self._final is None:
                self._kick.clear()
                left = due - loop.time()
                if left <= 0:
                    break
                try:
                    await asyncio.wait_for(self._kick.wait(), left)
                except TimeoutError:
                    break

    async def _send(self, out) -> bool:
        """Write the next report; True when it was the final one."""
        refresh = getattr(self.collect, 'refresh', None)
        try:
            if refresh is not None:
                await refresh()
            now_ms = int(time.time() * 1000)
            final = self._final is not None
            payload = json.dumps(self.report(now_ms),
                                 separators=(',', ':')).encode()
        except Exception:
            logger.warning("ANALYTICS: collecting metric sets failed",
                           exc_info=True)
            return False
        group = max(now_ms, self._last_group + 1)
        # Taken before the write: a write cut short leaves a gap, never a
        # repeat.
        self.sequence += 1
        self._last_group = group
        await out.write(group, 0, payload, group_start=True,
                        end_of_group=True)
        return final

    def _note_paused(self, paused: bool) -> bool:
        if paused != self._paused and self._paused is not None:
            logger.info(f"ANALYTICS: {self._log_name} "
                        + ("paused (Forward State 0)" if paused
                           else "resumed"))
        self._paused = paused
        return paused

    async def _start_generating(self, session, trigger: str, sub=None):
        await super()._start_generating(session, trigger, sub=sub)
        self._kick.set()

    def _stop_producing(self, sub=None) -> None:
        super()._stop_producing(sub)
        self._kick.set()

    def _set_forward(self, sub, forward) -> None:
        super()._set_forward(sub, forward)
        self._kick.set()

    async def _await_publish_reply(self, request_id: int, sub=None):
        fut = None if sub is None else (
            sub.session._pending_requests.get(request_id))
        await super()._await_publish_reply(request_id, sub)
        if fut is None or not fut.done() or fut.cancelled():
            return
        reply = fut.result()
        if not sub.session._is_error_response(reply):
            self.moves = 0
            return
        self.refused = MOQTRequestError(
            getattr(reply, 'error_code', 0),
            getattr(reply, 'reason', ''), response=reply)
        redirect = getattr(reply, 'redirect', None)
        move = None if redirect is None else redirect_move(redirect)
        if move is not None and (move.uri or self._renames(move)):
            if self._followable(move):
                self._move(move)
            self.close()
            return
        logger.info(f"ANALYTICS: {self._log_name} refused, not reporting: "
                    f"{self.refused}")
        self.close()

    def _renames(self, move: Move) -> bool:
        return ((move.namespace or self.namespace) != self.namespace
                or (move.track or self.trackname) != self.trackname)

    def _on_goaway(self, session, msg, request_id: int) -> None:
        """A GOAWAY on the PUBLISH's request stream: go on at its New
        Session URI, or on this session when it has none."""
        move = Move('GOAWAY', msg.new_session_uri or '')
        if self._followable(move):
            self._move(move)

    def _followable(self, move: Move) -> bool:
        """False, with one INFO line, for a move to another URI from a
        server this session did not verify: the draft follows those only
        from an authenticated peer."""
        if not move.uri or self.session._verified_server():
            return True
        logger.info(f"ANALYTICS: {self._log_name} not moved by {move.why} "
                    f"to {move.uri}: the server's certificate is not "
                    f"verified; " + ("reporting here" if move.why == 'GOAWAY'
                                     else "not reporting"))
        return False

    def _move(self, move: Move) -> None:
        if self.moved is not None:
            return
        self.moved = move
        logger.info(f"ANALYTICS: {self._log_name} moved by {move.why} to "
                    f"{move.uri or 'this session'}"
                    + (f" as {move.namespace or self.namespace} "
                       f"track={move.track or self.trackname}"
                       if self._renames(move) else ""))
        cb, self.on_moved = self.on_moved, None
        if cb is not None:
            try:
                cb(self)
            except Exception:
                logger.exception("ANALYTICS: on_moved failed")

    def close(self) -> None:
        """Stop reporting at once, sending nothing."""
        self.on_moved = None
        prod = self._production
        if prod is not None and not prod.done():
            prod.cancel()
        closer, self._closer = self._closer, None
        if closer is not None:
            closer.cancel()

    def end(self, error_code: Optional[int] = 0, reason: Any = None) -> None:
        """Stop reporting before this end closes the session: a final
        report while the peer forwards, its sets ended and the session
        set with the close's `error_code` and `reason`, then End of
        Track and PUBLISH_DONE TRACK_ENDED."""
        self.on_moved = None
        closer, self._closer = self._closer, None
        if closer is not None:
            closer.cancel()
        if self.refused is not None:
            return
        prod = self._production
        if prod is not None and not prod.done() and self._final is None:
            self._final = (error_code, reason)
            self._kick.set()
            return
        super().end()

    async def finish(self, error_code: Optional[int] = 0, reason: Any = None,
                     timeout: float = 0.5) -> None:
        """end(), then wait at most `timeout` s for every peer's
        PUBLISH_DONE to go."""
        self.end(error_code, reason)
        await self.wait_done(timeout)


async def end_moved(r: AnalyticsReporter) -> None:
    """End `r` where it was, its reports going on elsewhere: PUBLISH_DONE
    with no final report, whose ended sets would end sets that go on;
    delivered while its session is up. A refused one just stops."""
    if r.refused is not None:
        r.close()
        return
    r.on_moved = None
    closer, r._closer = r._closer, None
    if closer is not None:
        closer.cancel()
    PublishedTrack.end(r)
    await r.wait_done()
    await r.session.wait_delivered()


# connect(uri): (session, the stack that closes it) at `uri`; raises when
# the policy forbids it or nothing answers.
Connect = Callable[[str], Any]


class CollectorSessions:
    """Sessions to collection points, shared by the analytics tracks that
    report there: acquire(uri, key) gives the open one for (uri, key), or
    the one dial(uri, key) opens, with a stack that gives it back; the
    last given back closes. `key` tells apart sessions to one URI, such as
    by the authorization they present."""

    def __init__(self, dial: Callable[[str, Any], Any]):
        self._dial = dial
        # (uri, key) -> [session, its stack, users]
        self._open: Dict[tuple, list] = {}
        self._lock = asyncio.Lock()

    async def acquire(self, uri: str, key: Any = None
                      ) -> Tuple[Any, contextlib.AsyncExitStack]:
        k = (uri, key)
        async with self._lock:
            entry = self._open.get(k)
            if entry is None or getattr(entry[0], '_close_err',
                                        None) is not None:
                session, stack = await self._dial(uri, key)
                entry = self._open[k] = [session, stack, 0]
            entry[2] += 1
        out = contextlib.AsyncExitStack()
        out.push_async_callback(self._release, k, entry)
        return entry[0], out

    async def _release(self, k: tuple, entry: list) -> None:
        entry[2] -= 1
        if entry[2] > 0:
            return
        if self._open.get(k) is entry:
            del self._open[k]
        await entry[1].aclose()

    async def aclose(self, grace_s: float = 1.0) -> None:
        """Close every session once the tracks reporting there have given
        it back, or `grace_s` on."""
        deadline = time.monotonic() + grace_s
        while self._open and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        entries, self._open = list(self._open.values()), {}
        for entry in entries:
            await entry[1].aclose()


async def follow_move(r: AnalyticsReporter, connect: Connect
                      ) -> Optional[Tuple[AnalyticsReporter, Optional[
                          contextlib.AsyncExitStack]]]:
    """The reporter that goes on from `r` where its collection point
    moved it (`r.moved`), as the same reporter, `sequence` going on: on
    r's session when the move names no URI, else on the session
    `connect(uri)` gives with its stack. `r` ends with PUBLISH_DONE once
    the new session is up. None when it cannot go on there: `r` ended."""
    move = r.moved
    if move is None:
        return None
    if r.moves >= MAX_MOVES:
        logger.info(f"ANALYTICS: {r._log_name} moved {r.moves} times in a "
                    f"row, not reporting")
        await end_moved(r)
        return None
    stack = None
    session = r.session
    if move.uri:
        try:
            session, stack = await connect(move.uri)
        except Exception as e:
            logger.info(f"ANALYTICS: {r._log_name} not moved to {move.uri}: "
                        f"{str(e) or type(e).__name__}")
            await end_moved(r)
            return None
    try:
        await end_moved(r)
    except BaseException:
        if stack is not None:
            await stack.aclose()
        raise
    namespace = move.namespace or r.namespace
    track = move.track or r.trackname
    if session is r.session and not r._renames(move):
        # A GOAWAY without a URI: the same track again on this session.
        session._detach_track(r)
    new = AnalyticsReporter(
        session, namespace, r.role, r.collect, track=track,
        interval_ms=r.interval_ms, metric_sets=r.metric_sets,
        reporter_id=r.reporter_id, sequence=r.sequence,
        simulated=r.simulated)
    new.moves = r.moves + 1
    try:
        await new.start()
    except BaseException as e:
        new.close()
        if stack is not None:
            await stack.aclose()
        if not isinstance(e, Exception):
            raise
        logger.info(f"ANALYTICS: {new._log_name} not started: "
                    f"{str(e) or type(e).__name__}")
        return None
    return new, stack
