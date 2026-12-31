#!/usr/bin/env python3
"""dashboard-api: what the aiomoqt-relay pages draw, as JSON over HTTP on a unix socket.

Public routes under /api/ never carry client addresses; routes under /private/api/ sit behind
nginx's private login. FileStore reads the relay's status.json and platform.json and peers.py's
SQLite database, each parsed once per change.
"""
import argparse
import asyncio
import json
import mimetypes
import os
import signal
import sqlite3
import sys
import time
from http import HTTPStatus
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import peers

INTERVAL_S = 2.0
# Samples of history per stream event; a page that missed more catches up with ?since.
TAIL = 3
MAX_STREAMS = 200
# A stream with more unsent bytes than this is dropped.
MAX_BUFFERED = 1 << 20
# peers.db changes every 5 s; its views are rebuilt at most this often.
PEERS_REFRESH_S = 60.0
IDLE_S = 30.0
# Rows per page of the private lists, at most.
MAX_ROWS = 10000
PUBLIC_CACHE = "max-age=1"
PRIVATE_CACHE = "private, max-age=10"

RELAY_KEYS = ("versions", "drafts", "port", "quic_port", "transports", "started", "uptime_s",
              "watchdog_s", "workers", "fanout", "cache", "per_session", "admission")
HOST_KEYS = ("cpu_model", "cores", "arch", "kernel", "os", "cpu", "mem_used", "mem_total",
             "disk_used", "disk_total", "uptime_s")
NS_KEYS = ("namespace", "announced", "origin", "tracks", "subscribers", "subscriptions",
           "in_bps", "out_bps", "bytes_out", "format", "peak")
TRACK_KEYS = ("id", "namespace", "name", "subscribers", "forwarding", "peak", "in_bps", "out_bps",
              "bytes_out", "fetches", "drops", "groups_per_s", "objects_per_s", "rtt_up_ms",
              "rtt_down_ms", "latency_ms", "largest", "cache_groups", "cache_s",
              "cache_bytes", "state", "origin", "since")
SUB_KEYS = ("transport", "draft", "rtt_ms", "forward", "since")
SUBS_LISTED = 12
TRACK_SORT = ("namespace", "name", "subscribers", "peak", "in_bps", "out_bps", "groups_per_s",
              "objects_per_s", "latency_ms", "since")


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def pick(d, keys):
    d = d or {}
    return {k: d[k] for k in keys if k in d}


def cut(v, i):
    """Every list in v, nested in dicts at any depth, from index i."""
    if isinstance(v, list):
        return v[i:]
    return {k: cut(x, i) for k, x in v.items()} if isinstance(v, dict) else v


def tail(hist, since=None, n=None):
    """A series dict ({t: [...], key: [...]}, nested at any depth): samples newer than since,
    or the last n."""
    t = hist.get("t") or []
    i = max(0, len(t) - n) if n is not None else next(
        (j for j, x in enumerate(t) if x > since), len(t))
    return cut(hist, i)


class Live:
    """One status.json snapshot and the views built from it, each once."""

    def __init__(self, st):
        self.st = st
        self.generated = st.get("generated")
        self._memo = {}

    def memo(self, key, build):
        if key not in self._memo:
            self._memo[key] = build()
        return self._memo[key]


class JsonFile:
    """A JSON file, read again only when its inode, size or mtime changes."""

    def __init__(self, path, wrap=lambda x: x):
        self.path, self.wrap, self.key, self.value = path, wrap, None, None

    def get(self):
        try:
            s = os.stat(self.path)
        except OSError:
            self.key = self.value = None
            return None
        key = (s.st_ino, s.st_size, s.st_mtime_ns)
        if key != self.key:
            self.key = key
            try:
                with open(self.path, "rb") as f:
                    self.value = self.wrap(json.load(f))
            except (OSError, ValueError) as e:
                print(f"dashboard-api: {self.path}: {e}", file=sys.stderr, flush=True)
        return self.value


class FileStore:
    """The relay's status files and peers.db. A store gives live() (status.json as a Live),
    platform() and peers()."""

    def __init__(self, status_dir, peers_db, peers_refresh=PEERS_REFRESH_S):
        self._status = JsonFile(Path(status_dir) / "status.json", Live)
        self._platform = JsonFile(Path(status_dir) / "platform.json")
        self.peers_db, self.peers_refresh = peers_db, peers_refresh
        self._peers, self._peers_key, self._peers_task = None, None, None
        self._peers_at = float("-inf")

    def live(self):
        return self._status.get()

    def platform(self):
        return self._platform.get()

    async def peers(self):
        """The peer log's views; a stale copy is served while a fresh one builds."""
        try:
            s = os.stat(self.peers_db)
            key = (s.st_ino, s.st_mtime_ns)
        except OSError:
            return self._peers
        wait = self.peers_refresh if self._peers is not None else 5.0
        if (key != self._peers_key and self._peers_task is None
                and time.monotonic() - self._peers_at >= wait):
            self._peers_task = asyncio.create_task(self._rebuild(key))
        if self._peers is None and self._peers_task is not None:
            await asyncio.shield(self._peers_task)
        return self._peers

    async def _rebuild(self, key):
        try:
            self._peers = await asyncio.to_thread(read_peers, self.peers_db)
            self._peers_key = key
        except (sqlite3.Error, OSError) as e:
            print(f"dashboard-api: {self.peers_db}: {e}", file=sys.stderr, flush=True)
        finally:
            self._peers_at = time.monotonic()
            self._peers_task = None


def _client(ip, first, last, n=0, roles=None, transports=None, drafts=None):
    split = lambda v: sorted(filter(None, (v or "").split(",")))  # noqa: E731
    return {"ip": ip, "first": first, "last": last, "sessions": n, "roles": split(roles),
            "transports": split(transports), "drafts": sorted({int(d) for d in split(drafts)}),
            "pub": {"n": 0, "sample": []}, "sub": {"n": 0, "sample": []}}


def read_peers(path):
    """What /stats/peers.json gives the Clients page, from peers.db opened read-only."""
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    try:
        now = time.time()
        days = [dict(zip(("day", "ips", "pub_ips", "sub_ips", "sessions", "namespaces"), r))
                for r in db.execute("SELECT * FROM days ORDER BY day DESC")]
        clients = {r[0]: _client(*r) for r in db.execute(
            "SELECT ip, MIN(since), MAX(last), COUNT(*), GROUP_CONCAT(DISTINCT role), "
            "GROUP_CONCAT(DISTINCT transport), GROUP_CONCAT(DISTINCT draft) "
            "FROM sessions GROUP BY ip")}
        names = {}
        for ip, role, ns, tracks, first, last in db.execute(
                "SELECT ip, role, namespace, COUNT(NULLIF(track, '')), MIN(first), MAX(last) "
                "FROM seen GROUP BY ip, role, namespace ORDER BY MAX(last) DESC"):
            side = clients.setdefault(ip, _client(ip, first, last))[role]
            side["n"] += 1
            if len(side["sample"]) < peers.SAMPLE:
                side["sample"].append({"namespace": ns, "tracks": tracks, "last": last})
            e = names.setdefault(ns, {"namespace": ns, "first": first, "last": last,
                                      "publishers": [], "tracks": 0, "subscribers": 0,
                                      "sub_sample": []})
            e["first"], e["last"] = min(e["first"], first), max(e["last"], last)
            if role == "pub":
                e["tracks"] = max(e["tracks"], tracks)
                if len(e["publishers"]) < peers.SAMPLE:
                    e["publishers"].append(ip)
            else:
                e["subscribers"] += 1
                if len(e["sub_sample"]) < peers.SAMPLE:
                    e["sub_sample"].append(ip)
        for p in clients.values():
            p["local"] = peers.is_local(p["ip"])
        charts = peers.charts(db, now)
    finally:
        db.close()
    D, idx = charts["days"], {d: i for i, d in enumerate(charts["days"]["day"])}
    for d in days:
        i = idx.get(d["day"])
        d.update({k: None if i is None else D["all"][k][i]
                  for k in ("new", "quic", "wt", "out", "in")})
    return {"generated": now, "retain_days": peers.RETAIN_DAYS, "hour_days": peers.HOUR_DAYS,
            "interval_s": peers.INTERVAL_S, "days": days,
            "clients": sorted(clients.values(), key=lambda p: -p["last"]),
            "namespaces": sorted(names.values(), key=lambda e: -e["last"]), "charts": charts}


# -- views ------------------------------------------------------------------------------------

def _num(query, name, default, top):
    v = query.get(name)
    if v in (None, ""):
        return default
    try:
        n = float(v) if name == "since" else int(v)
    except ValueError:
        raise ApiError(400, f"{name} must be a number") from None
    if n < 0:
        raise ApiError(400, f"{name} must not be negative")
    return min(n, top)


def paged(items, query, sort_keys, match=None, limit=100, top=500):
    """Filtered by ?q (match(row, q)), sorted by ?sort (a key, '-' first for descending; missing
    values last) and paged by ?limit and ?offset."""
    q = (query.get("q") or "").strip().lower()
    rows = [r for r in items if match(r, q)] if q and match else list(items)
    sort = query.get("sort") or ""
    if sort:
        key = sort.lstrip("-")
        if key not in sort_keys:
            raise ApiError(400, f"sort must be one of {', '.join(sort_keys)}")
        has = [r for r in rows if r.get(key) is not None]
        has.sort(key=lambda r: r[key], reverse=sort.startswith("-"))
        rows = has + [r for r in rows if r.get(key) is None]
    n, off = _num(query, "limit", limit, top), _num(query, "offset", 0, len(rows))
    return {"total": len(items), "matched": len(rows), "offset": off, "limit": n,
            "items": rows[off:off + n]}


def _mix(sessions, role):
    """Sessions in a role, by transport and by draft."""
    out = {"n": 0, "transports": {}, "drafts": {}}
    for s in sessions:
        if role in (s.get("role") or ""):
            out["n"] += 1
            for k, v in (("transports", s.get("transport")), ("drafts", str(s.get("draft")))):
                out[k][v] = out[k].get(v, 0) + 1
    return out


def _fabric_only(st):
    """Namespaces with no publisher here whose every track comes over moq-fabric."""
    fed = {(t.get("namespace"), t.get("name"))
           for t in (st.get("moq_fabric") or {}).get("tracks") or []
           if t.get("fabric") not in (None, "", "none")}
    every = {}
    for t in st.get("tracks") or []:
        ns = t.get("namespace")
        every[ns] = every.get(ns, True) and (ns, t.get("name")) in fed
    return {n["namespace"] for n in st.get("namespaces") or []
            if not n.get("announced") and every.get(n.get("namespace"))}


def relay_view(live):
    """Header, gauges, tiles and the namespace table: no addresses, no per-session rows."""
    st = live.st
    tracks, sessions = st.get("tracks") or [], st.get("sessions") or []
    fabric = _fabric_only(st)
    T = dict(st.get("totals") or {})
    # Older relays lack these totals: the same figures from the tracks and sessions.
    fan = lambda k: sum((t.get(k) or 0) * (t.get("subscribers") or 0) for t in tracks)  # noqa: E731
    T.setdefault("groups_per_s", sum(t.get("groups_per_s") or 0 for t in tracks))
    T.setdefault("groups_out_per_s", fan("groups_per_s"))
    T.setdefault("objects_out_per_s", fan("objects_per_s"))
    if "subscriptions" not in T:
        T["subscriptions"] = T.get("subscribers")
        T["subscribers"] = _mix(sessions, "sub")["n"]
    reach = [t["cache_s"] for t in tracks
             if "video" in (t.get("name") or "").lower() and (t.get("subscribers") or 0) > 0
             and (t.get("cache_bytes") or 0) > 0 and t.get("cache_s") is not None]
    return {"generated": live.generated, "interval_s": st.get("interval_s"),
            "relay": pick(st.get("relay"), RELAY_KEYS), "host": pick(st.get("host"), HOST_KEYS),
            "totals": T, "sessions": {r: _mix(sessions, r) for r in ("pub", "sub")},
            "track_summary": {
                "live": sum(1 for t in tracks if t.get("state") == "live"),
                "fabric": sum(1 for t in tracks if t.get("namespace") in fabric),
                "video_reach": [min(reach), max(reach)] if reach else None},
            "namespaces": [{**pick(n, NS_KEYS), "fabric": n.get("namespace") in fabric}
                           for n in st.get("namespaces") or []]}


def track_rows(live):
    return [{**pick(t, TRACK_KEYS),
             "subscriber_list": [pick(x, SUB_KEYS)
                                 for x in (t.get("subscriber_list") or [])[:SUBS_LISTED]]}
            for t in live.st.get("tracks") or []]


def relay_body(live, query, n=None):
    body = dict(live.memo("relay", lambda: relay_view(live)))
    if n is not None or query.get("since") is not None:
        body["history"] = tail(live.st.get("history") or {}, _num(query, "since", 0, 1e12), n)
    return body


def tracks_body(live, query, n=None):
    rows = live.memo("tracks", lambda: track_rows(live))
    ns = query.get("ns")
    if ns is not None:
        rows = [r for r in rows if r["namespace"] == ns]
    body = {"generated": live.generated, "ns": ns,
            **paged(rows, query, TRACK_SORT, limit=100, top=500)}
    if n is not None or query.get("since") is not None:
        th = live.st.get("track_history") or {}
        hist = {"t": (live.st.get("history") or {}).get("t") or [],
                "tracks": {r["id"]: th[r["id"]] for r in body["items"] if r["id"] in th}}
        body["history"] = tail(hist, _num(query, "since", 0, 1e12), n)
    return body


def need(x, what="status"):
    if x is None:
        raise ApiError(503, f"{what} unavailable")
    return x


# -- routes -----------------------------------------------------------------------------------

def r_platform(store, query):
    p = dict(need(store.platform(), "platform"))
    hist = p.pop("history", None) or {}
    if query.get("since") is not None:
        p["history"] = tail(hist, _num(query, "since", 0, 1e12))
    return p


def r_sessions(store, query):
    live = need(store.live())
    return {"generated": live.generated, **paged(
        live.st.get("sessions") or [], query,
        ("id", "addr", "role", "transport", "draft", "since", "rtt_ms", "tx_bps", "rx_bps",
         "loss_pct"),
        lambda s, q: any(q in str(s.get(k, "")).lower()
                         for k in ("addr", "role", "transport", "draft", "id")))}


def _peers_meta(p):
    return {k: p[k] for k in ("generated", "retain_days", "hour_days", "interval_s")}


async def r_clients(store, query):
    p = need(await store.peers(), "peer log")
    hit = lambda c, q: q in c["ip"].lower() or any(  # noqa: E731
        q in s["namespace"].lower() for side in ("pub", "sub") for s in c[side]["sample"])
    return {**_peers_meta(p), **paged(p["clients"], query, ("last", "first", "sessions", "ip"),
                                      hit, limit=200, top=MAX_ROWS)}


async def r_namespaces(store, query):
    p = need(await store.peers(), "peer log")
    hit = lambda n, q: any(q in x.lower() for x in  # noqa: E731
                           (n["namespace"], *n["publishers"], *n["sub_sample"]))
    return {**_peers_meta(p), **paged(
        p["namespaces"], query, ("last", "first", "subscribers", "tracks", "namespace"), hit,
        limit=200, top=MAX_ROWS)}


async def r_days(store, query):
    p = need(await store.peers(), "peer log")
    return {**_peers_meta(p), "ip_count": len(p["clients"]),
            **paged(p["days"], query, ("day",), limit=90, top=1000)}


async def r_charts(store, query):
    p = need(await store.peers(), "peer log")
    c, rng = p["charts"], query.get("range") or "short"
    if rng not in ("short", "long"):
        raise ApiError(400, "range must be short or long")
    out = {**_peers_meta(p), "range": rng, "bins": c["bins"], "bytes_since": c["bytes_since"],
           "window": c["windows"][rng]}
    # Short: hourly series, and the daily ones over the same days.
    if rng == "short":
        out["hours"] = c["hours"]
        out["days"] = cut(c["days"], max(0, len(c["days"]["day"]) - p["hour_days"]))
    else:
        out["days"] = c["days"]
    return out


ROUTES = {"/api/relay": (lambda store, q: relay_body(need(store.live()), q), PUBLIC_CACHE),
          "/api/tracks": (lambda store, q: tracks_body(need(store.live()), q), PUBLIC_CACHE),
          "/api/platform": (r_platform, PUBLIC_CACHE),
          "/private/api/clients": (r_clients, PRIVATE_CACHE),
          "/private/api/namespaces": (r_namespaces, PRIVATE_CACHE),
          "/private/api/days": (r_days, PRIVATE_CACHE),
          "/private/api/charts": (r_charts, PRIVATE_CACHE),
          "/private/api/sessions/live": (r_sessions, PRIVATE_CACHE)}


# -- stream -----------------------------------------------------------------------------------

def dumps(obj):
    return json.dumps(obj, separators=(",", ":"))


class Hub:
    """/api/relay/stream: every INTERVAL_S, one status read for all streams; an event per new
    snapshot (the relay view, and the tracks of the stream's ?ns), else a ping."""

    PING = b"event: ping\ndata: {}\n\n"

    def __init__(self, store):
        # writer -> [ns, generated last sent]
        self.store, self.streams = store, {}

    def event(self, live, ns):
        relay = live.memo("relay-event", lambda: dumps(relay_body(live, {}, TAIL)))
        tracks = "null" if ns is None else live.memo(
            ("tracks-event", ns), lambda: dumps(tracks_body(live, {"ns": ns, "limit": "500"}, TAIL)))
        return f'data: {{"relay":{relay},"tracks":{tracks}}}\n\n'.encode()

    def send(self, w, live):
        s = self.streams[w]
        if live is None or live.generated == s[1]:
            w.write(self.PING)
        else:
            w.write(self.event(live, s[0]))
            s[1] = live.generated

    def tick(self):
        if not self.streams:
            return
        live = self.store.live()
        for w in list(self.streams):
            if w.transport.is_closing() or w.transport.get_write_buffer_size() > MAX_BUFFERED:
                w.close()
                self.streams.pop(w, None)
            else:
                self.send(w, live)

    async def run(self):
        while True:
            await asyncio.sleep(INTERVAL_S)
            self.tick()

    async def serve(self, reader, writer, query):
        if len(self.streams) >= MAX_STREAMS:
            raise ApiError(503, "too many streams")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                     b"Cache-Control: no-store\r\nX-Accel-Buffering: no\r\n"
                     b"Connection: close\r\n\r\nretry: 2000\n\n")
        self.streams[writer] = [query.get("ns"), None]
        self.send(writer, self.store.live())
        try:
            while await reader.read(4096):
                pass
        finally:
            self.streams.pop(writer, None)


# -- HTTP -------------------------------------------------------------------------------------

def response(status, body, ctype="application/json", cache="no-store", keep=True, head=False,
             location=None):
    hdr = [f"HTTP/1.1 {status} {HTTPStatus(status).phrase}", f"Content-Type: {ctype}",
           f"Content-Length: {len(body)}", f"Cache-Control: {cache}"]
    if location:
        hdr.append(f"Location: {location}")
    if not keep:
        hdr.append("Connection: close")
    return "\r\n".join(hdr + ["", ""]).encode() + (b"" if head else body)


def static_file(root, path):
    """A file under root for --static: the path, or its index.html."""
    p = (root / path.lstrip("/")).resolve()
    if root not in p.parents and p != root:
        return None, None
    if p.is_dir():
        if not path.endswith("/"):
            return 301, path + "/"
        p = p / "index.html"
    if not p.is_file():
        return None, None
    return 200, p


class Server:
    def __init__(self, store, static=None):
        self.store, self.hub = store, Hub(store)
        self.static = Path(static).resolve() if static else None

    async def route(self, path, query):
        if path in ROUTES:
            fn, cache = ROUTES[path]
            body = fn(self.store, query)
            if asyncio.iscoroutine(body):
                body = await body
            return 200, dumps(body).encode(), "application/json", cache, None
        if self.static and not path.startswith(("/api/", "/private/api/")):
            code, p = static_file(self.static, path)
            if code == 301:
                return 301, b"", "text/plain", "no-store", p
            if code == 200:
                ctype = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
                return 200, p.read_bytes(), ctype, "no-store", None
        raise ApiError(404, "not found")

    async def handle(self, reader, writer):
        try:
            while True:
                line = await asyncio.wait_for(reader.readline(), IDLE_S)
                if not line:
                    break
                close, n = False, 0
                while (h := await asyncio.wait_for(reader.readline(), IDLE_S)) not in (
                        b"\r\n", b"\n", b""):
                    k, _, v = h.decode("latin-1").partition(":")
                    close |= k.strip().lower() == "connection" and v.strip().lower() == "close"
                    if (n := n + 1) > 100:
                        raise ConnectionError("too many headers")
                try:
                    method, target, version = line.decode("latin-1").split()
                except ValueError:
                    writer.write(response(400, b'{"error":"bad request"}', keep=False))
                    break
                # Anything but GET or HEAD may carry a body this server does not read.
                keep = version == "HTTP/1.1" and not close and method in ("GET", "HEAD")
                url = urlsplit(target)
                path = unquote(url.path)
                query = {k: v[-1] for k, v in parse_qs(url.query, keep_blank_values=True).items()}
                location = None
                try:
                    if method not in ("GET", "HEAD"):
                        raise ApiError(405, "GET only")
                    if path == "/api/relay/stream":
                        await self.hub.serve(reader, writer, query)
                        break
                    status, body, ctype, cache, location = await self.route(path, query)
                except ApiError as e:
                    status, ctype, cache = e.status, "application/json", "no-store"
                    body = dumps({"error": str(e)}).encode()
                writer.write(response(status, body, ctype, cache, keep, method == "HEAD", location))
                await writer.drain()
                if not keep:
                    break
        except (ConnectionError, TimeoutError, ValueError):
            pass
        finally:
            writer.close()


async def main(args):
    store = FileStore(args.status_dir, args.peers_db, args.peers_refresh)
    server = Server(store, args.static)
    if args.port:
        srv = await asyncio.start_server(server.handle, "127.0.0.1", args.port)
    else:
        try:
            os.unlink(args.socket)
        except FileNotFoundError:
            pass
        srv = await asyncio.start_unix_server(server.handle, args.socket)
        # nginx's workers run as another user.
        os.chmod(args.socket, 0o666)
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    hub = asyncio.create_task(server.hub.run())
    await stop.wait()
    # Without waiting on open streams and idle connections.
    srv.close()
    hub.cancel()
    for w in list(server.hub.streams):
        w.close()


def make_parser():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--socket", default="/run/dashboard-api/api.sock")
    ap.add_argument("--port", type=int, help="listen on 127.0.0.1:PORT instead, for local testing")
    ap.add_argument("--static", metavar="DIR", help="also serve the site from DIR (local testing)")
    ap.add_argument("--status-dir", default="/status")
    ap.add_argument("--peers-db", default="/peers/peers.db")
    ap.add_argument("--peers-refresh", type=float, default=PEERS_REFRESH_S, metavar="SECONDS",
                    help="rebuild the peer log views from peers.db at most every SECONDS "
                         f"(default: {PEERS_REFRESH_S:g})")
    return ap


if __name__ == "__main__":
    asyncio.run(main(make_parser().parse_args()))
