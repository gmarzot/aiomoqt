"""Metric Reports against -00 of draft-marzot-moq-client-analytics and
draft-marzot-moq-relay-analytics: their CDDL, written out by hand, and the
value rules they state. `check` fails on every violation not in ALLOWED."""
import math
import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

VERSION = "draft-00"

# Reporters, by the route their reports take.
RELAY_SESSION = "relay-session"   # aiomoqt-relay on .session/analytics
RELAY_OTLP = "relay-otlp"         # aiomoqt-relay --otlp report bodies
PUB_CATALOG = "pub-catalog"       # pub_media --analytics
PUB_SESSION = "pub-session"       # pub_media --session-analytics
SUB_CATALOG = "sub-catalog"       # sub_media --analytics auto
SUB_SESSION = "sub-session"       # sub_media --session-analytics
API = "api"                       # MOQTClient.session_analytics
SERVER_SESSION = "server-session"  # MOQTServer.session_analytics, no relay
REPORTERS = (RELAY_SESSION, RELAY_OTLP, PUB_CATALOG, PUB_SESSION,
             SUB_CATALOG, SUB_SESSION, API, SERVER_SESSION)
_RELAYS = frozenset((RELAY_SESSION, RELAY_OTLP))
_SERVERS = frozenset((RELAY_SESSION, SERVER_SESSION))
# On a session-level analytics track, the only place for reportRequest.
_SESSION_TRACK = frozenset((RELAY_SESSION, PUB_SESSION, SUB_SESSION, API,
                            SERVER_SESSION))


@dataclass(frozen=True)
class Violation:
    rule: str     # see _RULES
    where: str    # a set type, or "report", "reporter", "reportRequest"
    member: str   # the member or field, "" when the rule names none
    detail: str = ""

    def __str__(self) -> str:
        return f"{self.rule} {self.where}.{self.member}: {self.detail}"


_RULES = {
    "type": "a value not of its CDDL type",
    "undefined": "a member neither defined nor an ext-key",
    "required": "a required member absent",
    "set-type": "a set type neither defined nor an ext-key",
    "json": "a number I-JSON cannot carry exactly, or not finite",
    "version": "a report version other than draft-00",
    "relay": "reporter.relay missing from a relay, or set by a client",
    "placement": "reportRequest off a session-level track, or a server's "
                 "field in a client's",
    "track-names": "namespace or trackName missing from a set of one track",
    "track-id": "media-source or inbound-media without the trackId of a "
                "track set in its report",
    "with-ended": "errorCode or reason in a set not ended",
    "priority": "outbound-track priority with objects sent at several",
    "histogram": "a histogram of the wrong shape",
    "counter-map": "counter-map keys not ascending, or a zero count",
    "id": "an id used twice in one report, or for two types",
    "reference": "a reference to a set of another type",
    "scope": "a relay view with a set of another session, a link, a track "
             "over all sessions, or the relay as a whole",
    "after-ended": "a set reported after its ended one",
    "counter": "a counter that decreased under one id",
    "bounds": "histogram bounds changed under one id",
    "sequence": "sequence not increasing",
}


@dataclass(frozen=True)
class Allowed:
    """A violation known today: `rule` broken at `where`.`member`, for
    each of `members`, by each of `reporters`. `ref` is the gap audit's
    G-number, its A-number where it has none, or "new" for one it lacks."""
    reporters: Tuple[str, ...]
    rule: str
    where: str
    members: Tuple[str, ...]
    ref: str
    note: str

    def covers(self, v: Violation, reporter: str) -> bool:
        return (reporter in self.reporters and v.rule == self.rule
                and v.where == self.where and v.member in self.members)


# Each fix deletes its entry; test_each_allowed_violation_still_occurs fails
# while an entry outlives its violation.
ALLOWED = (
    Allowed((PUB_CATALOG, PUB_SESSION), "track-id", "media-source",
            ("trackId",), "new",
            "names an outbound-track set the report lacks while no "
            "subscriber takes the track"),
    Allowed((RELAY_SESSION,), "track-names", "subscription",
            ("namespace", "trackName"), "A9",
            "left out for a name that is not UTF-8"),
)

# For each reporter ALLOWED names, "module:function" returning reports made
# by its own code.
PROBES = {
    PUB_CATALOG: "aiomoqt.tests.test_media_analytics:probe_pub_catalog",
    PUB_SESSION: "aiomoqt.tests.test_media_analytics:probe_pub_session",
    RELAY_SESSION: "aiomoqt.tests.test_session_analytics:probe_relay_session",
}


# -- value types ---------------------------------------------------------

_MAX_INT = 2 ** 53 - 1   # I-JSON


def _uint(v):
    return v.__class__ is int and 0 <= v <= _MAX_INT


def _number(v):
    return ((v.__class__ is int and -_MAX_INT <= v <= _MAX_INT)
            or (v.__class__ is float and math.isfinite(v)))


def _text(v):
    return v.__class__ is str


def _bool(v):
    return v.__class__ is bool


def _one_of(*values):
    return lambda v: v.__class__ is str and v in values


def _regexp(pattern):
    p = re.compile(pattern)
    return lambda v: _text(v) and p.fullmatch(v) is not None


def _texts(v):
    return v.__class__ is list and all(map(_text, v))


def _names(v):
    return _texts(v) and len(v) > 0


def _priority(v):
    return _uint(v) and v <= 255


def _text_map(v):
    return v.__class__ is dict and all(map(_text, v))


def _display_name(v):
    return (_text(v) and 1 <= len(v.encode()) <= 128
            and unicodedata.is_normalized("NFC", v)
            and not any(unicodedata.category(c) in ("Cc", "Cf") for c in v))


_EXT_KEY = _regexp(r"[a-z0-9-]+([.][a-z0-9-]+)+[.][A-Za-z][A-Za-z0-9-]*")


@dataclass(frozen=True)
class _M:
    """A member: its CDDL type, and whether it is cumulative (a counter
    or histogram) under one id."""
    ok: Optional[Callable[[Any], bool]]
    cumulative: bool = False
    kind: str = ""    # "histogram", "counter-map" or "location"


_COUNTER = _M(_uint, True)
_TOTAL = _M(_number, True)      # "Counter, seconds"
_SECONDS = _M(_number)
_NUMBER = _M(_number)
_UINT = _M(_uint)
_TEXT = _M(_text)
_BOOL = _M(_bool)
_PRIORITY = _M(_priority)
_HISTOGRAM = _M(None, True, "histogram")
_LOCATION = _M(None, False, "location")


def _one(*values):
    return _M(_one_of(*values))


def _counter_map(key):
    return _M(key, True, "counter-map")


# -- the CDDL ------------------------------------------------------------

_SET_COMMON = {"id": _TEXT, "timestamp": _UINT, "sources": _UINT,
               "observer": _one("self", "peer"), "ended": _BOOL}
_TRACK_REF = {"namespace": _M(_texts), "trackName": _TEXT}
_DELIVERY_MODE = _one("subgroup", "datagram", "mixed")


def _counters(*names, m=_COUNTER):
    return dict.fromkeys(names, m)


_SETS: Dict[str, Dict[str, _M]] = {
    "session": {
        "role": _one("client", "server"), "transportId": _TEXT,
        "version": _TEXT, "binding": _one("quic", "webtransport"),
        "state": _one("connecting", "established", "draining", "closed"),
        "setupTime": _SECONDS, "startedAt": _UINT, "goawayCount": _COUNTER,
        "sessionUid": _M(_regexp("[0-9a-f]{16}")), "peerReporterId": _TEXT,
        "errorCode": _UINT, "reason": _TEXT},
    "requests": {
        "kind": _TEXT, "direction": _one("outgoing", "incoming"),
        "sessionId": _TEXT,
        **_counters("count", "succeeded", "failed", "cancelled"),
        "active": _UINT, "responseTime": _HISTOGRAM,
        "errorCodes": _counter_map(_uint)},
    "transport": {
        "sessionId": _TEXT,
        **_counters("bytesSent", "bytesReceived", "packetsSent",
                    "packetsReceived", "packetsLost", "streamsOpened",
                    "datagramsSent", "datagramsReceived", "datagramsLost"),
        **dict.fromkeys(("latestRtt", "minRtt", "smoothedRtt", "rttVar"),
                        _SECONDS),
        "congestionWindow": _UINT, "bytesInFlight": _UINT,
        "maxDatagramSize": _UINT, "availableBitrate": _NUMBER,
        **_counters("totalCongestionBlockedTime", "totalFlowBlockedTime",
                    m=_TOTAL),
        "activeStreams": _UINT},
    "outbound-track": {
        **_TRACK_REF, "sessionId": _TEXT, "deliveryMode": _DELIVERY_MODE,
        "priority": _PRIORITY,
        **_counters("objectsSent", "bytesSent", "groupsSent",
                    "objectsDropped", "streamsReset"),
        "objectsSentByPriority": _counter_map(_priority),
        "objectsDroppedByPriority": _counter_map(_priority),
        "subscriptions": _UINT, "largestLocation": _LOCATION},
    "inbound-track": {
        **_TRACK_REF, "sessionId": _TEXT, "deliveryMode": _DELIVERY_MODE,
        **_counters("objectsReceived", "bytesReceived", "groupsReceived",
                    "groupsCompleted", "objectsLost", "objectsLate",
                    "duplicateCount", "streamsReset"),
        "largestLocation": _LOCATION,
        **dict.fromkeys(("interarrival", "latency", "groupDuration"),
                        _HISTOGRAM)},
    "subscription": {
        **_TRACK_REF, "sessionId": _TEXT, "trackId": _TEXT,
        "requestId": _UINT,
        "state": _one("pending", "active", "done", "error"),
        "paused": _BOOL, "priority": _PRIORITY,
        "groupOrder": _one("ascending", "descending"),
        "responseTime": _HISTOGRAM, "firstObjectTime": _SECONDS,
        "totalPauseTime": _TOTAL, "repairRequestCount": _COUNTER,
        "errorCode": _UINT, "reason": _TEXT,
        # $$subscription-members of the relay draft.
        **_counters("objectsSent", "bytesSent", "objectsDropped",
                    "bytesDropped", "objectsExpired", "bytesExpired",
                    "deliveryStallCount"),
        "queuedObjects": _UINT, "queuedBytes": _UINT,
        "totalDeliveryStallTime": _TOTAL, "deliveryStallThreshold": _SECONDS},
    "media-source": {
        "trackId": _TEXT, "kind": _TEXT, "codec": _TEXT, "bitrate": _NUMBER,
        **_counters("framesEncoded", "keyFramesEncoded"),
        "framesPerSecond": _NUMBER, "keyFrameInterval": _SECONDS,
        "frameWidth": _UINT, "frameHeight": _UINT,
        "totalEncodeTime": _TOTAL},
    "inbound-media": {
        "trackId": _TEXT, "kind": _TEXT, "codec": _TEXT, "bitrate": _NUMBER,
        **_counters("framesReceived", "framesDecoded", "keyFramesDecoded",
                    "framesDropped", "concealedSamples"),
        "framesPerSecond": _NUMBER, "totalDecodeTime": _TOTAL,
        "decodeQueue": _UINT, "renderInterval": _HISTOGRAM,
        "jitter": _SECONDS, "frameWidth": _UINT, "frameHeight": _UINT},
    "playback": {
        "trackIds": _M(_texts), "renderGroup": _UINT,
        "state": _one("startup", "playing", "paused", "stalled", "ended"),
        **dict.fromkeys(("startupTime", "bufferLevel", "targetLatency",
                         "liveLatency", "deadline"), _SECONDS),
        **_counters("stallCount", "pauseCount", "objectsNotRendered",
                    "switchCount"),
        **_counters("totalStallTime", "totalPauseTime", m=_TOTAL)},
    "environment": {
        "visible": _BOOL,
        "networkType": _one("ethernet", "wifi", "cellular", "other"),
        "downlinkEstimate": _NUMBER, "networkRttEstimate": _SECONDS,
        "saveData": _BOOL,
        "cpuPressure": _one("nominal", "fair", "serious", "critical"),
        "totalBlockedTime": _TOTAL},
    # The relay draft's.
    "relay": {
        "name": _TEXT, "region": _TEXT, "software": _TEXT,
        "startedAt": _UINT,
        **dict.fromkeys(("sessions", "subscriptions", "subscribers",
                         "publishers", "tracks", "queuedBytes",
                         "cachedBytes", "residentMemory"), _UINT),
        **_counters("bytesReceived", "bytesSent", "objectsDropped",
                    "bytesDropped", "objectsExpired", "bytesExpired",
                    "cacheHits", "cacheMisses"),
        "totalCpuTime": _TOTAL, "cpuCapacity": _NUMBER},
    "relay-track": {
        **_TRACK_REF, "source": _one("publisher", "relay"),
        "sourceId": _TEXT, "subscribers": _UINT,
        **_counters("objectsReceived", "bytesReceived", "objectsSent",
                    "bytesSent", "subscriberBytesSent", "objectsDropped",
                    "bytesDropped", "objectsExpired", "bytesExpired")},
    "relay-link": {
        "peer": _TEXT, "sessionId": _TEXT,
        "state": _one("connecting", "connected", "down"),
        "smoothedRtt": _SECONDS, **_counters("bytesSent", "bytesReceived")},
}
_REQUIRED = {"requests": ("kind", "direction")}
# Sets of one track MUST name it; relay-track names at least its namespace.
_TRACK_NAMES = {"outbound-track": ("namespace", "trackName"),
                "inbound-track": ("namespace", "trackName"),
                "subscription": ("namespace", "trackName"),
                "relay-track": ("namespace",)}
# Sets that name their track only by trackId; _REFERENCES gives its type.
_BY_TRACK_ID = frozenset(("media-source", "inbound-media"))
_ENDED_ONLY = {"session": ("errorCode", "reason"),
               "subscription": ("errorCode", "reason")}
# (set type, member): the set types it may refer to.
_REFERENCES = {
    ("session", "transportId"): {"transport"},
    ("requests", "sessionId"): {"session"},
    ("transport", "sessionId"): {"session"},
    ("outbound-track", "sessionId"): {"session"},
    ("inbound-track", "sessionId"): {"session"},
    ("subscription", "sessionId"): {"session"},
    ("subscription", "trackId"): {"inbound-track", "outbound-track"},
    ("media-source", "trackId"): {"outbound-track"},
    ("inbound-media", "trackId"): {"inbound-track"},
    ("playback", "trackIds"): {"inbound-media", "inbound-track"},
    ("relay-track", "sourceId"): {"session", "relay-link"},
    ("relay-link", "sessionId"): {"session"},
}
# What the relay's view of a session MUST NOT hold.
_NOT_IN_VIEW = frozenset(("relay", "relay-track", "relay-link",
                          "environment"))

_REPORT = {"version": _TEXT, "reporter": None, "generatedAt": _UINT,
           "sequence": _UINT, "base": _UINT, "sets": None,
           "reportRequest": None}
_REPORT_REQUIRED = ("version", "reporter", "generatedAt", "sets")
_REPORTER = {"id": _M(_regexp("[A-Za-z0-9._-]{1,64}")),
             "relay": _M(lambda v: v is True),
             "displayName": _M(_display_name), "userId": _TEXT,
             "client": _M(_text_map), "location": _M(_text_map)}
_CLIENT = {**dict.fromkeys(("appName", "appVersion", "browserName",
                            "browserVendor", "browserVersion", "osName",
                            "osVersion"), _TEXT),
           "deviceType": _one("desktop", "phone", "tablet", "tv", "other")}
_LOCATION_MAP = {"country": _M(_regexp("[A-Z]{2}")),
                 "region": _M(_regexp("[A-Z]{2}-[A-Z0-9]{1,3}"))}
_REQUEST = {"connectionURI": _TEXT, **_TRACK_REF,
            "authInfo": _M(_text_map), "metricSets": _M(_names),
            "reportInterval": _UINT, "deltaReports": _BOOL}
_SERVER_ONLY = ("connectionURI", "namespace", "trackName", "authInfo")


# -- one report ----------------------------------------------------------

class _Found:
    def __init__(self):
        self.list: List[Violation] = []

    def __call__(self, rule, where, member="", detail=""):
        assert rule in _RULES, rule
        self.list.append(Violation(rule, where, member, str(detail)[:200]))


def _members(found, where, value, rules, ext=True, required=()):
    """`value` a map of `rules`, ext-keys if `ext`, with `required`."""
    if value.__class__ is not dict:
        found("type", where, "", value)
        return
    for k in required:
        if k not in value:
            found("required", where, k)
    for k, v in value.items():
        m = rules.get(k)
        if m is not None:
            _value(found, where, k, m, v)
        elif k not in rules and not (ext and _EXT_KEY(k)):
            found("undefined", where, k, v)


def _value(found, where, k, m, v):
    if m.kind == "histogram":
        _histogram(found, where, k, v)
    elif m.kind == "counter-map":
        _pairs(found, where, k, m.ok, v)
    elif m.kind == "location":
        if (v.__class__ is not dict or set(v) != {"group", "object"}
                or not all(map(_uint, v.values()))):
            found("type", where, k, v)
    elif not m.ok(v):
        found("type", where, k, v)


def _histogram(found, where, k, v):
    if v.__class__ is not dict:
        found("type", where, k, v)
        return
    if not ({"count", "sum"} <= set(v) <= {"count", "sum", "min", "max",
                                            "bounds", "counts"}):
        found("histogram", where, k, f"fields {sorted(v)}")
    for f, ok in (("count", _uint), ("sum", _number), ("min", _number),
                  ("max", _number)):
        if f in v and not ok(v[f]):
            found("histogram", where, k, f"{f} {v[f]!r}")
    if ("bounds" in v) != ("counts" in v):
        found("histogram", where, k, "bounds without counts, or counts "
              "without bounds")
    elif "bounds" in v:
        b, c = v["bounds"], v["counts"]
        if not (b.__class__ is list and b and all(map(_number, b))
                and b == sorted(b)):
            found("histogram", where, k, f"bounds {b!r}")
        elif not (c.__class__ is list and all(map(_uint, c))
                  and len(c) == len(b) + 1):
            found("histogram", where, k, f"counts {c!r} for bounds {b!r}")
        elif sum(c) != v.get("count"):
            found("histogram", where, k, f"counts {c!r} sum to other than "
                  f"count {v.get('count')!r}")
    if ("min" in v and "max" in v and _number(v["min"])
            and _number(v["max"]) and v["min"] > v["max"]):
        found("histogram", where, k, "min above max")


def _key_order(key):
    return key.encode() if key.__class__ is str else key


def _pairs(found, where, k, key_ok, v):
    if not (v.__class__ is list and all(
            p.__class__ is list and len(p) == 2 and key_ok(p[0])
            and _uint(p[1]) for p in v)):
        found("type", where, k, v)
        return
    keys = [_key_order(p[0]) for p in v]
    if any(a >= b for a, b in zip(keys, keys[1:])):
        found("counter-map", where, k, f"keys not ascending: {v!r}")
    if any(p[1] == 0 for p in v):
        found("counter-map", where, k, f"a zero count: {v!r}")


def _json(found, v, path="report"):
    """Numbers anywhere, extensions included, as the data model allows."""
    if v.__class__ is float and not math.isfinite(v):
        found("json", path, "", v)
    elif v.__class__ is int and abs(v) > _MAX_INT:
        found("json", path, "", v)
    elif v.__class__ is dict:
        for k, x in v.items():
            _json(found, x, f"{path}.{k}")
    elif v.__class__ is list:
        for x in v:
            _json(found, x, path)


def _reporter(found, reporter, value):
    _members(found, "reporter", value, _REPORTER, required=("id",))
    if value.__class__ is not dict:
        return
    if "client" in value and value["client"].__class__ is dict:
        _members(found, "reporter.client", value["client"], _CLIENT)
    if "location" in value and value["location"].__class__ is dict:
        _members(found, "reporter.location", value["location"],
                 _LOCATION_MAP, ext=False, required=("country",))
    if (value.get("relay") is True) != (reporter in _RELAYS):
        found("relay", "reporter", "relay", value.get("relay"))


def _request(found, reporter, value):
    _members(found, "reportRequest", value, _REQUEST)
    if value.__class__ is not dict:
        return
    if "connectionURI" in value:
        for k in ("namespace", "trackName"):
            if k not in value:
                found("required", "reportRequest", k, "with connectionURI")
    else:
        for k in ("namespace", "trackName"):
            if k in value:
                found("placement", "reportRequest", k, "without "
                      "connectionURI")
    if reporter not in _SERVERS:
        for k in _SERVER_ONLY:
            if k in value:
                found("placement", "reportRequest", k, "from a client")


def _set(found, s):
    """One metric set; its type, or None when it has none."""
    if s.__class__ is not dict:
        found("type", "sets", "", s)
        return None
    t = s.get("type")
    rules = _SETS.get(t)
    if rules is None:
        if not _EXT_KEY(t):
            found("set-type", str(t), "", t)
            return None
        # extension-set: set-common<ext-key>, * tstr => any.
        _members(found, t, {k: v for k, v in s.items() if k in _SET_COMMON
                            or k == "type"},
                 {"type": None, **_SET_COMMON}, required=("id", "timestamp"))
        return t
    _members(found, t, s, {"type": None, **_SET_COMMON, **rules},
             required=("id", "timestamp", *_REQUIRED.get(t, ())))
    if "sources" not in s:
        for k in _TRACK_NAMES.get(t, ()):
            if k not in s:
                found("track-names", t, k)
    if s.get("ended") is not True:
        for k in _ENDED_ONLY.get(t, ()):
            if k in s:
                found("with-ended", t, k)
    if t == "outbound-track" and "priority" in s:
        sent = s.get("objectsSentByPriority")
        if sent.__class__ is list and len(sent) > 1:
            found("priority", t, "priority", sent)
    if t == "subscription" and "deliveryStallThreshold" not in s and (
            "deliveryStallCount" in s or "totalDeliveryStallTime" in s):
        found("required", t, "deliveryStallThreshold", "with a stall member")
    return t


def _refs(s, t):
    for (st, member), targets in _REFERENCES.items():
        if st == t and member in s:
            v = s[member]
            for ref in (v if v.__class__ is list else [v]):
                if _text(ref):
                    yield member, ref, targets


def _view(found, sets):
    """The relay's view of one session: its own sets and nothing else."""
    own = [s for s in sets if s.get("type") == "session"]
    if len(own) != 1:
        found("scope", "session", "", f"{len(own)} session sets")
    own_id = own[0].get("id") if own else None
    for s in sets:
        t = s.get("type")
        if t in _NOT_IN_VIEW:
            found("scope", t, "", s.get("id"))
        elif t == "requests" and "sessionId" not in s:
            found("scope", t, "sessionId", "over all sessions")
        elif "sessionId" in s and s["sessionId"] != own_id:
            found("scope", t, "sessionId", s["sessionId"])


def _report(found, report, reporter):
    """The rules one report can break by itself; its sets by id."""
    _json(found, report)
    if report.__class__ is not dict:
        found("type", "report", "", report)
        return {}
    _members(found, "report", report, _REPORT, required=_REPORT_REQUIRED)
    if "version" in report and report["version"] != VERSION:
        found("version", "report", "version", report["version"])
    if "reporter" in report:
        _reporter(found, reporter, report["reporter"])
    if "reportRequest" in report:
        if reporter not in _SESSION_TRACK:
            found("placement", "report", "reportRequest", "not on a "
                  "session-level track")
        _request(found, reporter, report["reportRequest"])
    sets = report.get("sets")
    if sets.__class__ is not list:
        if "sets" in report:
            found("type", "report", "sets", sets)
        return {}
    by_id: Dict[str, dict] = {}
    for s in sets:
        t = _set(found, s)
        i = s.get("id") if t is not None else None
        if not _text(i):
            continue
        if i in by_id:
            found("id", t, "id", f"{i} twice")
        by_id[i] = s
    for s in by_id.values():
        t = s["type"]
        if t in _BY_TRACK_ID and "sources" not in s:
            ref = s.get("trackId")
            if ref is None:
                found("track-id", t, "trackId", "absent")
            elif _text(ref) and ref not in by_id:
                found("track-id", t, "trackId", f"no {ref} in the report")
        for member, ref, targets in _refs(s, t):
            target = by_id.get(ref)
            if target is not None and target["type"] not in targets:
                found("reference", t, member, f"{ref} is a "
                      f"{target['type']}")
    if reporter == RELAY_SESSION:
        _view(found, [s for s in sets if s.__class__ is dict])
    return by_id


# -- a reporter's reports ------------------------------------------------

class Reports:
    """One reporter's reports, fed in order: each report alone, and the
    rules over several."""

    def __init__(self, reporter: str):
        assert reporter in REPORTERS, reporter
        self.reporter = reporter
        self._types: Dict[str, str] = {}
        self._ended: set = set()
        # (id, member): its last value, for counters and histograms.
        self._last: Dict[Tuple[str, str], Any] = {}
        self._sequence: Optional[int] = None

    def found(self, report: Dict[str, Any]) -> List[Violation]:
        """Every violation, allowed or not."""
        found = _Found()
        by_id = _report(found, report, self.reporter)
        seq = report.get("sequence") if report.__class__ is dict else None
        if _uint(seq):
            if self._sequence is not None and seq <= self._sequence:
                found("sequence", "report", "sequence",
                      f"{seq} after {self._sequence}")
            self._sequence = seq
        for i, s in by_id.items():
            self._across(found, i, s)
        return found.list

    def _across(self, found, i, s):
        t = s["type"]
        if self._types.setdefault(i, t) != t:
            found("id", t, "id", f"{i} was a {self._types[i]}")
        if i in self._ended:
            found("after-ended", t, "", i)
        if s.get("ended") is True:
            self._ended.add(i)
        rules = _SETS.get(t, {})
        for k, v in s.items():
            m = rules.get(k)
            if m is None or not m.cumulative:
                continue
            last = self._last.get((i, k))
            self._last[(i, k)] = v
            if last is None:
                continue
            if m.kind == "histogram":
                if v.__class__ is dict and last.__class__ is dict:
                    if v.get("bounds") != last.get("bounds"):
                        found("bounds", t, k, f"{last.get('bounds')} then "
                              f"{v.get('bounds')}")
                    elif _decreased(last.get("count"), v.get("count")) or any(
                            _decreased(a, b) for a, b in zip(
                                last.get("counts") or (),
                                v.get("counts") or ())):
                        found("counter", t, k, f"{i}: {last} then {v}")
            elif m.kind == "counter-map":
                if v.__class__ is list and last.__class__ is list:
                    was = {p[0]: p[1] for p in last if len(p) == 2}
                    now = {p[0]: p[1] for p in v if len(p) == 2}
                    if any(_decreased(n, now.get(key, 0))
                           for key, n in was.items()):
                        found("counter", t, k, f"{i}: {last} then {v}")
            elif _decreased(last, v):
                found("counter", t, k, f"{i}: {last} then {v}")

    def check(self, report: Dict[str, Any]) -> List[Violation]:
        """Assert no violation but those allowed; the allowed found."""
        return _split(self.found(report), self.reporter, report)


def _decreased(a, b):
    return _number(a) and _number(b) and b < a


def _split(found, reporter, report):
    allowed, bad = [], []
    for v in found:
        (allowed if any(a.covers(v, reporter) for a in ALLOWED)
         else bad).append(v)
    assert not bad, (f"{reporter} report breaks -00:\n  "
                     + "\n  ".join(map(str, bad)) + f"\nin {report!r}"[:4000])
    return allowed


def check(report: Dict[str, Any], reporter: str) -> List[Violation]:
    """One report: assert no violation but those allowed."""
    return Reports(reporter).check(report)


def check_reports(reports: Iterable[Dict[str, Any]],
                  reporter: str) -> List[Violation]:
    """A reporter's reports in order: assert no violation but those
    allowed; the allowed found."""
    stream = Reports(reporter)
    return [v for r in reports for v in stream.check(r)]


def found_in(reports: Iterable[Dict[str, Any]],
             reporter: str) -> List[Violation]:
    """Every violation in a reporter's reports, allowed or not."""
    stream = Reports(reporter)
    return [v for r in reports for v in stream.found(r)]


def report_of(sets: List[Dict[str, Any]], reporter: str,
              now_ms: int = 1) -> Dict[str, Any]:
    """A report around `sets`, to check sets made outside one."""
    who: Dict[str, Any] = {"id": "0123456789abcdef"}
    if reporter in _RELAYS:
        who["relay"] = True
    return {"version": VERSION, "reporter": who, "generatedAt": now_ms,
            "sets": sets}


def check_sets(sets: List[Dict[str, Any]], reporter: str
               ) -> List[Violation]:
    """Sets made for one report: assert no violation but those allowed."""
    return check(report_of(sets, reporter), reporter)


# -- a catalog's request -------------------------------------------------

def check_catalog_track(entry: Dict[str, Any]) -> None:
    """A publishTracks entry asking for reports: the track object rules
    of Catalog-Directed Delivery and analytics-track-fields."""
    assert entry.get("packaging") == "moqanalytics", entry
    assert entry.get("role") == "metrics", entry
    assert _text(entry.get("mimeType")), entry
    assert _bool(entry.get("isLive")), entry
    assert "%reporterId%" in entry.get("namespace", ""), entry
    for k, ok in (("metricSets", _names), ("reportInterval", _uint),
                  ("deltaReports", _bool)):
        assert k not in entry or ok(entry[k]), (k, entry)
