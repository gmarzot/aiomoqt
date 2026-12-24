"""aiomoqt-relay --guard: per-address limits on sessions and requests, an
access file of allow and deny entries, and a bound on bytes held in
incomplete objects. Checks run once per session at SETUP and once per
request; nothing runs per object."""
import asyncio
import contextlib
import heapq
import ipaddress
import json
import logging
import os
import random
import time
import tomllib
from collections import Counter, OrderedDict, deque
from datetime import date, datetime, timezone
from typing import Any, Callable, Dict, Iterable, Optional, Tuple

from aiomoqt.messages import (Fetch, Publish, PublishNamespace, Subscribe,
                              SubscribeNamespace, SubscribeTracks)
from aiomoqt.types import RequestErrorCode, SessionCloseCode

logger = logging.getLogger("aiomoqt.relay")

MODES = ("off", "observe", "on")

# Session starts per address: a burst of STARTS_BURST, refilled at
# STARTS_PER_S.
STARTS_BURST = 300
STARTS_PER_S = 1.0
# Requests per session; an address gets ADDR_FACTOR times each limit.
REQUESTS_PER_S = 50.0
REQUESTS_BURST = 100
ADDR_FACTOR = 4
FETCHES_PER_SESSION = 16
FETCHES_PER_ADDR = 64
CAP_RETRY_MS = 1000
RETRY_JITTER_MS = 100
LEDGER_MAX = 4096
DAY_S = 86400
TICK_S = 2.0
TOP_ROWS = 50
# access.json is rebuilt every REPORT_TICKS ticks.
REPORT_TICKS = 5
LOG_EVERY_S = 60.0
# Streams reset per tick by the incomplete-object bound.
MAX_RESETS = 8

_IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
Refusal = Tuple[int, str]


def parse_ip(host: Any) -> Optional[_IPAddress]:
    """An IP address from a host string, an IPv4-mapped IPv6 address as
    IPv4; None when unparseable."""
    if not host:
        return None
    try:
        ip = ipaddress.ip_address(str(host).split("%")[0])
    except ValueError:
        return None
    if ip.version == 6 and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _loopback(ip: _IPAddress) -> bool:
    return ip.is_loopback


def addr_key(ip: _IPAddress) -> str:
    """The ledger key for an address: IPv4 whole, IPv6 by its /64."""
    if ip.version == 4:
        return str(ip)
    return str(ipaddress.ip_network(f"{ip}/64", strict=False))


def _until(value: Any) -> Optional[float]:
    """An entry's `until` as a UTC timestamp; naive times are UTC."""
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    elif isinstance(value, date) and not isinstance(value, datetime):
        value = datetime(value.year, value.month, value.day)
    if not isinstance(value, datetime):
        raise ValueError(f"until: {value!r} is not a time")
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.timestamp()


class NetSet:
    """Entries keyed by network, matched by longest prefix."""

    def __init__(self, entries: Iterable[dict] = ()) -> None:
        self.entries = list(entries)
        self._by_len: Dict[Tuple[int, int], Dict[int, dict]] = {}
        for e in self.entries:
            net = e["net"]
            self._by_len.setdefault((net.version, net.prefixlen), {})[
                int(net.network_address)] = e
        # Longest prefix first.
        self._lens = sorted(self._by_len, key=lambda k: -k[1])

    def __len__(self) -> int:
        return len(self.entries)

    def match(self, ip: _IPAddress, now: float) -> Optional[dict]:
        bits = 32 if ip.version == 4 else 128
        n = int(ip)
        for version, plen in self._lens:
            if version != ip.version:
                continue
            e = self._by_len[(version, plen)].get(
                n >> (bits - plen) << (bits - plen))
            if e is not None and (e["until"] is None or e["until"] > now):
                return e
        return None


def load_access(path: str) -> Tuple[NetSet, NetSet, int]:
    """Allow and deny entries from the access file (TOML), and how many
    entries it holds that name no `ip`. Raises on a file it cannot use."""
    with open(path, "rb") as f:
        table = tomllib.load(f)
    sets, skipped = [], 0
    for name in ("allow", "deny"):
        entries = table.get(name, [])
        if not isinstance(entries, list):
            raise ValueError(f"{name}: not a list of entries")
        parsed = []
        for raw in entries:
            if not isinstance(raw, dict):
                raise ValueError(f"{name}: {raw!r} is not an entry")
            if "ip" not in raw:
                skipped += 1
                continue
            try:
                net = ipaddress.ip_network(str(raw["ip"]), strict=False)
                until = _until(raw.get("until"))
            except ValueError as e:
                raise ValueError(f"{name}: {raw.get('ip')!r}: {e}") from None
            parsed.append({"net": net, "until": until,
                           "why": str(raw.get("why", "")), "hits": 0})
        sets.append(NetSet(parsed))
    return sets[0], sets[1], skipped


def _take(level: float, last: float, now: float, rate: float,
          burst: float) -> Tuple[bool, float, float]:
    """A token bucket's (taken, new level, seconds until a token)."""
    level = min(burst, level + (now - last) * rate)
    if level >= 1:
        return True, level - 1, 0.0
    return False, level, (1 - level) / rate


def _retry_ms(wait_s: float) -> int:
    return int(wait_s * 1000) + 1 + random.randint(0, RETRY_JITTER_MS)


def _write_private(path: str, obj: dict) -> None:
    """Replace `path` whole with `obj` as JSON, readable by owner and group."""
    tmp = f"{path}.tmp"
    with contextlib.suppress(FileNotFoundError):
        os.unlink(tmp)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)
    with open(fd, "w") as f:
        os.fchmod(fd, 0o640)
        f.write(json.dumps(obj, separators=(",", ":")))
    os.replace(tmp, path)


class _Entry:
    """One address in the ledger."""
    __slots__ = ("key", "live", "level", "last", "rlevel", "rlast",
                 "fetches", "sessions", "held", "hours", "started",
                 "refused", "bytes_out", "bytes_in", "seen")

    def __init__(self, key: str, now: float, wall: float) -> None:
        self.key = key
        self.live = 0
        self.level, self.last = float(STARTS_BURST), now
        self.rlevel = float(REQUESTS_BURST * ADDR_FACTOR)
        self.rlast = now
        self.fetches = 0
        self.sessions: set = set()
        # The sum of its sessions' _Sess.held.
        self.held = [0, 0]
        # [hour, started, bytes out, bytes in, {reason: n}], 24 at most.
        self.hours: deque = deque()
        self.started = self.bytes_out = self.bytes_in = 0
        self.refused: Counter = Counter()
        self.seen = wall


class _Sess:
    """An admitted session counted against its address."""
    __slots__ = ("session", "entry", "level", "last", "fetches", "held",
                 "pub")

    def __init__(self, session: Any, entry: _Entry, now: float) -> None:
        self.session = session
        self.entry = entry
        self.level, self.last = float(REQUESTS_BURST), now
        self.fetches = 0
        # (subscriptions + published tracks, namespace requests): the last
        # read plus count_changed() since; pub, published tracks then.
        self.held = [0, 0]
        self.pub = 0


class RelayGuard:
    """MOQTServer admission for the relay. `observe` records what it would
    refuse and refuses nothing; `on` refuses. `counts(session, exact)`
    gives the session's (subscriptions, namespace requests), counted
    again when `exact`.

    After watch_counts() the caller reports every change of `counts` to
    count_changed(), and each address's totals are kept as they change.
    Published tracks are read at the session's SUBSCRIBE or PUBLISH, at
    note_published() and each tick: a stale total is high, never low. A
    total at its cap, or any while unwatched, is summed over the address's
    sessions, then exactly."""

    def __init__(self, mode: str = "observe", access_file: Optional[str] = None,
                 *, max_connections: int = 4096, cache_bytes: int = 256 << 20,
                 subscriptions_cap: int = 1024, namespaces_cap: int = 256,
                 counts: Optional[Callable[[Any], Tuple[int, int]]] = None,
                 status_dir: Optional[str] = None,
                 exempt: Iterable[str] = (),
                 clock: Callable[[], float] = time.monotonic,
                 wall: Callable[[], float] = time.time) -> None:
        if mode not in ("observe", "on"):
            raise ValueError(f"guard mode {mode!r}: observe or on")
        self.mode = mode
        self.enforce = mode == "on"
        self.access_file = access_file
        self.live_cap = max(1, max_connections // 64)
        self.held_cap = cache_bytes // 8
        self.subscriptions_cap = subscriptions_cap
        self.namespaces_cap = namespaces_cap
        self.counts = counts
        self.report_path = (os.path.join(status_dir, "access.json")
                            if status_dir else None)
        self.exempt = {ip for ip in map(parse_ip, exempt) if ip is not None}
        self.clock, self.wall = clock, wall
        self.allow, self.deny = NetSet(), NetSet()
        self.rules_skipped = 0
        self.rules_loaded: Optional[float] = None
        self.rules_error: Optional[str] = None
        self._mtime: Optional[tuple] = None
        self._ledger: "OrderedDict[str, _Entry]" = OrderedDict()
        self._sessions: Dict[int, _Sess] = {}
        self._watched = False
        # Sessions an allow entry admitted uncounted, for later deny entries.
        self._allowed: Dict[int, Any] = {}
        # When the next entry's `until` passes.
        self._next_expiry: Optional[float] = None
        # Refusals since start, by reason.
        self.refused: Counter = Counter()
        # (address, reason) -> [last INFO time, refusals since].
        self._logged: Dict[Tuple[str, str], list] = {}
        self._last_report: Optional[dict] = None
        self._ticks = -1
        if access_file:
            self.reload(force=True)

    # -- admission ------------------------------------------------------

    def admit_session(self, session: Any, options: Dict) -> Optional[Refusal]:
        ip = parse_ip((getattr(session, "peer_address", None) or (None,))[0])
        if ip is None or _loopback(ip) or ip in self.exempt:
            return None
        now, wall = self.clock(), self.wall()
        if self.allow.match(ip, wall) is not None:
            self._allowed[id(session)] = session
            return None
        key = addr_key(ip)
        e = self._entry(key, now, wall)
        denied = self.deny.match(ip, wall)
        if denied is not None:
            denied["hits"] += 1
            if self._refuse(e, "denied", wall):
                return SessionCloseCode.UNAUTHORIZED, "address denied"
        elif e.live >= self.live_cap:
            if self._refuse(e, "sessions", wall):
                return (SessionCloseCode.UNAUTHORIZED,
                        "too many sessions from this address")
        else:
            ok, e.level, _ = _take(e.level, e.last, now, STARTS_PER_S,
                                   STARTS_BURST)
            e.last = now
            if not ok and self._refuse(e, "starts", wall):
                return (SessionCloseCode.UNAUTHORIZED,
                        "too many new sessions from this address")
        e.live += 1
        self._slot(e, wall)[1] += 1
        e.started += 1
        st = self._sessions[id(session)] = _Sess(session, e, now)
        e.sessions.add(st)
        if self.counts is not None:
            self._read(st)
        return None

    def request_check(self, session: Any) -> Optional[Callable]:
        return self.admit_request if id(session) in self._sessions else None

    def admit_request(self, session: Any,
                      msg: Any) -> Optional[Tuple[int, str, int]]:
        st = self._sessions.get(id(session))
        if st is None:
            return None
        e = st.entry
        now = self.clock()
        ok, st.level, wait = _take(st.level, st.last, now, REQUESTS_PER_S,
                                   REQUESTS_BURST)
        st.last = now
        if ok:
            ok, e.rlevel, wait = _take(e.rlevel, e.rlast, now,
                                       REQUESTS_PER_S * ADDR_FACTOR,
                                       REQUESTS_BURST * ADDR_FACTOR)
            e.rlast = now
            if not ok:
                st.level = min(REQUESTS_BURST, st.level + 1)
        if not ok:
            return self._refuse_request(e, "request rate", wait)
        kind = type(msg)
        if kind is Fetch:
            if (st.fetches >= FETCHES_PER_SESSION
                    or e.fetches >= FETCHES_PER_ADDR):
                return self._refuse_request(e, "fetches", 0)
            return None
        if self.counts is None:
            return None
        if kind is Publish or kind is Subscribe:
            cap = self.subscriptions_cap
            n = self._read(st)[0]
            if (kind is Publish and n >= cap
                    and self._read(st, True)[0] >= cap):
                return self._refuse_request(e, "subscriptions", 0)
            cap *= ADDR_FACTOR
            if self._addr_held(e, 0, cap) >= cap:
                return self._refuse_request(e, "subscriptions", 0)
        elif kind in (SubscribeNamespace, SubscribeTracks, PublishNamespace):
            cap = self.namespaces_cap * ADDR_FACTOR
            if self._addr_held(e, 1, cap) >= cap:
                return self._refuse_request(e, "namespaces", 0)
        return None

    def _addr_held(self, e: _Entry, i: int, cap: int) -> int:
        """The address's subscriptions and published tracks (i 0) or
        namespace requests (i 1); at `cap`, or unwatched, summed over its
        sessions, then exactly if still at it."""
        n = e.held[i]
        if n < cap and self._watched:
            return n
        for exact in (False, True):
            n = self._recount(e, exact)[i]
            if n < cap:
                break
        return n

    def _recount(self, e: _Entry, exact: bool) -> list:
        """Read each of the address's sessions again; its totals."""
        n0 = n1 = 0
        for st in e.sessions:
            held = self._read(st, exact)
            n0 += held[0]
            n1 += held[1]
        e.held[0], e.held[1] = n0, n1
        return e.held

    def _read(self, st: _Sess, exact: bool = False) -> list:
        """The session's counts and published tracks read again into its
        and its address's totals; st.held."""
        c = self.counts(st.session, exact)
        st.pub = pub = _published(st.session)
        held, total = st.held, st.entry.held
        d0, d1 = c[0] + pub - held[0], c[1] - held[1]
        held[0] += d0
        held[1] += d1
        total[0] += d0
        total[1] += d1
        return held

    def watch_counts(self) -> None:
        """The caller reports every change of `counts` to count_changed()
        from now on."""
        self._watched = True
        if self.counts is not None:
            for e in {st.entry for st in self._sessions.values()}:
                self._recount(e, False)

    def count_changed(self, sid: int, i: int, delta: int) -> None:
        """Count `i` of the session with id `sid` moved by `delta`."""
        st = self._sessions.get(sid)
        if st is not None:
            st.held[i] += delta
            st.entry.held[i] += delta

    def note_published(self, session: Any) -> None:
        """The relay took a track from the session."""
        st = self._sessions.get(id(session))
        if st is not None and self.counts is not None:
            self._read(st)

    def _reread_published(self) -> None:
        for st in self._sessions.values():
            pub = _published(st.session)
            if pub != st.pub:
                d, st.pub = pub - st.pub, pub
                st.held[0] += d
                st.entry.held[0] += d

    def fetch_started(self, session: Any) -> None:
        """The relay serves a FETCH of the session."""
        st = self._sessions.get(id(session))
        if st is not None:
            st.fetches += 1
            st.entry.fetches += 1

    def fetch_done(self, session: Any) -> None:
        """A FETCH fetch_started() counted has ended."""
        st = self._sessions.get(id(session))
        if st is not None and st.fetches > 0:
            st.fetches -= 1
            st.entry.fetches = max(0, st.entry.fetches - 1)

    def session_closed(self, session: Any) -> None:
        self._allowed.pop(id(session), None)
        st = self._sessions.pop(id(session), None)
        if st is None:
            return
        e = st.entry
        e.live = max(0, e.live - 1)
        e.fetches = max(0, e.fetches - st.fetches)
        e.sessions.discard(st)
        e.held[0] -= st.held[0]
        e.held[1] -= st.held[1]
        e.seen = self.wall()

    def note_bytes(self, session: Any, sent: int, received: int) -> None:
        """Bytes the relay sent to and received from a session since the
        last sample."""
        st = self._sessions.get(id(session))
        if st is None or not (sent or received):
            return
        e = st.entry
        slot = self._slot(e, self.wall())
        slot[2] += sent
        slot[3] += received
        e.bytes_out += sent
        e.bytes_in += received

    # -- ledger ---------------------------------------------------------

    def _entry(self, key: str, now: float, wall: float) -> _Entry:
        e = self._ledger.get(key)
        if e is None:
            if len(self._ledger) >= LEDGER_MAX:
                self._evict()
            e = self._ledger[key] = _Entry(key, now, wall)
        else:
            self._ledger.move_to_end(key)
            e.seen = wall
        return e

    def _evict(self) -> None:
        """Drop the least recently seen idle addresses, an eighth at a time."""
        drop = []
        for key, e in self._ledger.items():
            if len(drop) >= LEDGER_MAX // 8:
                break
            if not e.live:
                drop.append(key)
        for key in drop:
            del self._ledger[key]

    def _slot(self, e: _Entry, wall: float) -> list:
        hour = int(wall // 3600)
        hours = e.hours
        if not hours or hours[-1][0] != hour:
            self._roll(e, hour)
            hours.append([hour, 0, 0, 0, {}])
        return hours[-1]

    @staticmethod
    def _roll(e: _Entry, hour: int) -> None:
        """Take hours older than a day out of e's totals."""
        hours = e.hours
        while hours and hours[0][0] <= hour - 24:
            _, started, out, rx, refused = hours.popleft()
            e.started -= started
            e.bytes_out -= out
            e.bytes_in -= rx
            e.refused.subtract(refused)
            for reason in [r for r, n in e.refused.items() if n <= 0]:
                del e.refused[reason]

    def _refuse(self, e: _Entry, reason: str, wall: float) -> bool:
        """Record a refusal; True when it is enforced."""
        self.refused[reason] += 1
        slot = self._slot(e, wall)
        slot[4][reason] = slot[4].get(reason, 0) + 1
        e.refused[reason] += 1
        self._log(e.key, reason, wall)
        return self.enforce

    def _refuse_request(self, e: _Entry, reason: str,
                        wait_s: float) -> Optional[Tuple[int, str, int]]:
        if not self._refuse(e, reason, self.wall()):
            return None
        return (RequestErrorCode.EXCESSIVE_LOAD, _REASONS[reason],
                _retry_ms(wait_s or CAP_RETRY_MS / 1000))

    def _log(self, key: str, reason: str, wall: float) -> None:
        verb = "refused" if self.enforce else "would refuse"
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug(f"relay: guard {verb} {key}: {reason}")
        seen = self._logged.get((key, reason))
        if seen is None:
            self._logged[(key, reason)] = [wall, 0]
            logger.info(f"relay: guard {verb} {key}: {reason}")
        elif wall - seen[0] >= LOG_EVERY_S:
            logger.info(f"relay: guard {verb} {key}: {reason} "
                        f"({seen[1] + 1} in {wall - seen[0]:.0f} s)")
            seen[0], seen[1] = wall, 0
        else:
            seen[1] += 1

    # -- access file ----------------------------------------------------

    def reload(self, force: bool = False) -> bool:
        """Reread the access file if it changed; True when rules changed."""
        if not self.access_file:
            return False
        try:
            st = os.stat(self.access_file)
            mtime = (st.st_ino, st.st_mtime_ns, st.st_size)
        except FileNotFoundError:
            mtime = None
        if mtime == self._mtime and not force:
            return False
        self._mtime = mtime
        if mtime is None:
            if self.allow or self.deny or force:
                logger.info(f"relay: guard: no access file "
                            f"{self.access_file}: no allow or deny entries")
            self._apply(NetSet(), NetSet(), 0)
            return True
        try:
            allow, deny, skipped = load_access(self.access_file)
        except (OSError, ValueError, tomllib.TOMLDecodeError) as e:
            self.rules_error = str(e)
            logger.warning(f"relay: guard: access file {self.access_file}: "
                           f"{e}; keeping the previous entries")
            return False
        self._apply(allow, deny, skipped)
        logger.info(f"relay: guard: access file loaded, {len(allow)} allow, "
                    f"{len(deny)} deny")
        return True

    def _apply(self, allow: NetSet, deny: NetSet, skipped: int) -> None:
        self.allow, self.deny = allow, deny
        self.rules_skipped = skipped
        self.rules_loaded = self.wall()
        self.rules_error = None
        self._next_expiry = self._expiry_after(self.rules_loaded)

    def _expiry_after(self, wall: float) -> Optional[float]:
        return min((e["until"] for e in self.allow.entries + self.deny.entries
                    if e["until"] is not None and e["until"] > wall),
                   default=None)

    def sweep(self) -> int:
        """Close admitted sessions a deny entry now matches; how many."""
        if not self.enforce or not self.deny:
            return 0
        wall = self.wall()
        closed = 0
        sessions = [(st.session, st.entry) for st in self._sessions.values()]
        sessions += [(s, None) for s in self._allowed.values()]
        for session, e in sessions:
            ip = parse_ip((getattr(session, "peer_address", None)
                           or (None,))[0])
            if (ip is None or self.allow.match(ip, wall) is not None
                    or self.deny.match(ip, wall) is None):
                continue
            if e is not None:
                self._refuse(e, "denied", wall)
            session._close_session(SessionCloseCode.UNAUTHORIZED,
                                   "address denied")
            closed += 1
        return closed

    # -- incomplete objects ---------------------------------------------

    def bound_held(self) -> None:
        """Reset the streams holding most incomplete-object bytes while the
        relay's total or one address's is over its bound."""
        per_addr: Dict[_Entry, list] = {}
        total = 0
        for st in self._sessions.values():
            held = getattr(st.session, "_rx_held_bytes", 0)
            if held:
                total += held
                per_addr.setdefault(st.entry, []).append([held, st])
        if not total:
            return
        resets = 0
        if total > self.held_cap:
            pool = sorted((h for hs in per_addr.values() for h in hs),
                          key=lambda h: -h[0])
            for h in pool:
                if total <= self.held_cap or resets >= MAX_RESETS:
                    break
                total -= self._reset(h, "held bytes")
                resets += 1
        for e, hs in per_addr.items():
            held = sum(h[0] for h in hs)
            for h in sorted(hs, key=lambda h: -h[0]):
                if held <= self.held_cap // 2 or resets >= MAX_RESETS:
                    break
                held -= self._reset(h, "held bytes")
                resets += 1

    def _reset(self, h: list, reason: str) -> int:
        held, st = h
        if not self._refuse(st.entry, reason, self.wall()):
            return held
        freed = st.session.reset_largest_held_stream(
            "incomplete objects over the relay's bound")
        h[0] -= freed
        return freed

    # -- report ---------------------------------------------------------

    def report(self) -> dict:
        """access.json: mode, limits, entries, counters, busiest addresses."""
        wall = self.wall()
        hour = int(wall // 3600)
        recent = (e for e in self._ledger.values()
                  if e.live or e.seen > wall - DAY_S)
        top = heapq.nlargest(
            TOP_ROWS, recent,
            key=lambda e: (e.live, sum(e.refused.values()), e.started,
                           e.bytes_out))
        rows = []
        for e in top:
            self._roll(e, hour)
            rows.append({"addr": e.key, "live": e.live,
                         "started_24h": e.started,
                         "refused_24h": dict(e.refused),
                         "bytes_out_24h": e.bytes_out,
                         "bytes_in_24h": e.bytes_in,
                         "fetches": e.fetches, "seen": int(e.seen)})

        def entries(ns: NetSet) -> list:
            return [{"ip": str(x["net"]),
                     "until": (datetime.fromtimestamp(x["until"], timezone.utc)
                               .isoformat().replace("+00:00", "Z")
                               if x["until"] is not None else None),
                     "why": x["why"], "hits": x["hits"],
                     "active": x["until"] is None or x["until"] > wall}
                    for x in ns.entries]
        return {
            "mode": self.mode,
            "limits": {
                "sessions_per_addr": self.live_cap,
                "starts_burst": STARTS_BURST,
                "starts_per_min": int(STARTS_PER_S * 60),
                "requests_per_s": REQUESTS_PER_S,
                "requests_burst": REQUESTS_BURST,
                "addr_factor": ADDR_FACTOR,
                "fetches_per_session": FETCHES_PER_SESSION,
                "fetches_per_addr": FETCHES_PER_ADDR,
                "held_bytes": self.held_cap,
            },
            "rules": {"file": self.access_file, "loaded": self.rules_loaded,
                      "error": self.rules_error,
                      "skipped": self.rules_skipped},
            "allow": entries(self.allow),
            "deny": entries(self.deny),
            "refused": dict(self.refused),
            "addresses": len(self._ledger),
            "sessions": len(self._sessions),
            "top": rows,
        }

    def tick(self) -> Optional[dict]:
        """The 2 s timer's work; the report when it changed."""
        wall = self.wall()
        if self.reload():
            self.sweep()
        elif self._next_expiry is not None and wall >= self._next_expiry:
            self._next_expiry = self._expiry_after(wall)
            self.sweep()
        self.bound_held()
        if self.counts is not None:
            self._reread_published()
        if len(self._logged) > LEDGER_MAX:
            self._logged = {k: v for k, v in self._logged.items()
                            if wall - v[0] < LOG_EVERY_S}
        self._ticks += 1
        if self.report_path is None or self._ticks % REPORT_TICKS:
            return None
        report = self.report()
        if report == self._last_report:
            return None
        self._last_report = report
        return report

    async def run(self) -> None:
        while True:
            try:
                report = self.tick()
                if report is not None:
                    await asyncio.to_thread(_write_private, self.report_path,
                                            dict(report, generated=self.wall()))
            except Exception:
                logger.exception("relay: guard tick failed")
            await asyncio.sleep(TICK_S)


_REASONS = {
    "request rate": "requests too fast",
    "fetches": "too many fetches from this address",
    "subscriptions": "too many subscriptions",
    "namespaces": "too many namespace requests from this address",
}


def _published(session: Any) -> int:
    """Tracks the session sends us."""
    return len(getattr(session, "_track_aliases", ()))
