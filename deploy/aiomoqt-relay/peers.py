#!/usr/bin/env python3
"""aiomoqt-relay peer log, for /private/peers/.

Every INTERVAL_S, from the relay's status.json: each live session's IP, role,
transport and draft, each namespace and track an IP publishes or subscribes
to, and the bytes each IP sends and receives per hour (from the sessions'
rates), into a SQLite database. Every REPORT_S, a JSON summary with the
series and top lists the page charts. Detail older than RETAIN_DAYS is
dropped; daily totals are kept. Sessions shorter than INTERVAL_S can be missed.
"""
import calendar
import functools
import ipaddress
import json
import os
import sqlite3
import sys
import time

STATUS = os.environ.get("PEERS_STATUS", "/status/status.json")
DB = os.environ.get("PEERS_DB", "/peers/peers.db")
REPORT = os.environ.get("PEERS_REPORT", "/report/peers.json")
INTERVAL_S = 5
REPORT_S = 60
RETAIN_DAYS = 90
# Namespaces listed per IP and role, and IPs per namespace.
SAMPLE = 20
# IPs in the report, most recently seen first.
MAX_IPS = 2000
# Hourly series cover this many days; the long range is daily over RETAIN_DAYS.
HOUR_DAYS = 14
# Entries per top list and pool (all addresses, external only).
TOP = 25
PER_IP_BINS = [(1, "1"), (5, "2–5"), (20, "6–20"), (100, "21–100"), (float("inf"), "over 100")]
LENGTH_BINS = [(10, "under 10 s"), (60, "10–60 s"), (600, "1–10 min"), (3600, "10–60 min"),
               (21600, "1–6 h"), (float("inf"), "over 6 h")]

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
  relay REAL, sid INTEGER, ip TEXT, role TEXT, transport TEXT, draft INTEGER,
  since REAL, last REAL, PRIMARY KEY (relay, sid));
CREATE TABLE IF NOT EXISTS seen (
  ip TEXT, role TEXT, namespace TEXT, track TEXT, first REAL, last REAL,
  PRIMARY KEY (ip, role, namespace, track));
CREATE TABLE IF NOT EXISTS daily (
  day TEXT, ip TEXT, role TEXT, namespace TEXT,
  PRIMARY KEY (day, ip, role, namespace));
CREATE TABLE IF NOT EXISTS days (
  day TEXT PRIMARY KEY, ips INTEGER, pub_ips INTEGER, sub_ips INTEGER,
  sessions INTEGER, namespaces INTEGER);
CREATE TABLE IF NOT EXISTS traffic (
  hour INTEGER, ip TEXT, bytes_out REAL, bytes_in REAL, PRIMARY KEY (hour, ip));
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value REAL);
CREATE INDEX IF NOT EXISTS sessions_last ON sessions (last);
CREATE INDEX IF NOT EXISTS seen_last ON seen (last);
"""


def day_of(t):
    return time.strftime("%Y-%m-%d", time.gmtime(t))


@functools.lru_cache(maxsize=4096)
def is_local(ip):
    """The relay's own or a private address: loopback, RFC 1918, link-local, ULA."""
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return a.is_private or a.is_loopback or a.is_link_local


def record(db, st, now, dt):
    """One status sample: live sessions, what their IPs publish and subscribe,
    and dt seconds of each session's rates as bytes in this hour."""
    relay = (st.get("relay") or {}).get("started") or 0
    day = day_of(now)
    live = {s["id"]: s for s in st.get("sessions") or [] if s.get("addr")}
    ips = {s["addr"] for s in live.values()}
    daily = set()
    for s in live.values():
        db.execute(
            "INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?) ON CONFLICT (relay, sid) "
            "DO UPDATE SET last = excluded.last, role = excluded.role",
            (relay, s["id"], s["addr"], s.get("role") or "", s.get("transport") or "",
             s.get("draft"), s.get("since") or now, now))
        daily.add((day, s["addr"], s.get("role") or "", ""))
    hour = int(now // 3600 * 3600)
    traffic = {}
    for s in live.values():
        out, inb = (s.get("tx_bps") or 0) * dt / 8, (s.get("rx_bps") or 0) * dt / 8
        if out or inb:
            t = traffic.setdefault(s["addr"], [0.0, 0.0])
            t[0] += out
            t[1] += inb
    db.executemany(
        "INSERT INTO traffic VALUES (?,?,?,?) ON CONFLICT (hour, ip) DO UPDATE SET "
        "bytes_out = bytes_out + excluded.bytes_out, bytes_in = bytes_in + excluded.bytes_in",
        [(hour, ip, o, i) for ip, (o, i) in traffic.items()])
    seen = set()
    # A track's origin counts while a session from that IP is live; its
    # subscribers are listed by session.
    for n in st.get("namespaces") or []:
        if n.get("origin_addr") in ips:
            seen.add((n["origin_addr"], "pub", n["namespace"], ""))
    for t in st.get("tracks") or []:
        if t.get("origin_addr") in ips:
            seen.add((t["origin_addr"], "pub", t["namespace"], t["name"]))
        for x in t.get("subscriber_list") or []:
            s = live.get(x.get("session"))
            if s is not None:
                seen.add((s["addr"], "sub", t["namespace"], t["name"]))
    db.executemany(
        "INSERT INTO seen VALUES (?,?,?,?,?,?) ON CONFLICT (ip, role, namespace, track) "
        "DO UPDATE SET last = excluded.last", [(*k, now, now) for k in seen])
    daily.update((day, ip, role, ns) for ip, role, ns, _ in seen)
    db.executemany("INSERT OR IGNORE INTO daily VALUES (?,?,?,?)", daily)


def prune(db, now):
    cut = now - RETAIN_DAYS * 86400
    db.execute("DELETE FROM sessions WHERE last < ?", (cut,))
    db.execute("DELETE FROM seen WHERE last < ?", (cut,))
    db.execute("DELETE FROM daily WHERE day < ?", (day_of(cut),))
    db.execute("DELETE FROM traffic WHERE hour < ?", (cut,))


def _bin(bins, v):
    return next(i for i, (top, _) in enumerate(bins) if v <= top)


def _family(ns):
    return "/".join(ns.split("/")[:2])


def _top(rows, keys, pools=("all", "ext")):
    """The union of the TOP rows by each key, from all rows and from external ones."""
    keep = {}
    for key in keys:
        for pool in pools:
            src = [r for r in rows if pool == "all" or not r.get("local")]
            for r in sorted(src, key=lambda r: -r[key])[:TOP]:
                keep[id(r)] = r
    return list(keep.values())


def series(db, now):
    """Hourly over HOUR_DAYS and daily over RETAIN_DAYS, for all addresses and
    external ones: IPs, publishing and subscribing IPs, sessions, bytes."""
    views = ("all", "ext")
    nh = HOUR_DAYS * 24
    h0 = (int(now // 3600) - nh + 1) * 3600
    hours = {v: {k: [set() for _ in range(nh)] for k in ("ips", "pub", "sub")} for v in views}
    for v in views:
        hours[v].update(sessions=[0] * nh, out=[0.0] * nh, inb=[0.0] * nh)
    for ip, role, since, last in db.execute(
            "SELECT ip, role, since, last FROM sessions WHERE last >= ?", (h0,)):
        a, b = max(0, int((since - h0) // 3600)), min(nh - 1, int((last - h0) // 3600))
        for v in views[:1] if is_local(ip) else views:
            h = hours[v]
            for i in range(a, b + 1):
                h["ips"][i].add(ip)
                h["sessions"][i] += 1
                if "pub" in role:
                    h["pub"][i].add(ip)
                if "sub" in role:
                    h["sub"][i].add(ip)
    for hour, ip, out, inb in db.execute(
            "SELECT hour, ip, bytes_out, bytes_in FROM traffic WHERE hour >= ?", (h0,)):
        i = int((hour - h0) // 3600)
        for v in views[:1] if is_local(ip) else views:
            hours[v]["out"][i] += out
            hours[v]["inb"][i] += inb
    hourly = {"t": [h0 + 3600 * i for i in range(nh)]}
    for v in views:
        h = hours[v]
        hourly[v] = {"ips": [len(x) for x in h["ips"]], "pub": [len(x) for x in h["pub"]],
                     "sub": [len(x) for x in h["sub"]], "sessions": h["sessions"],
                     "out": [round(x) for x in h["out"]], "in": [round(x) for x in h["inb"]]}

    first_day = (db.execute("SELECT MIN(day) FROM daily").fetchone()[0]
                 or day_of(now))
    start = max(calendar.timegm(time.strptime(first_day, "%Y-%m-%d")),
                (int(now // 86400) - RETAIN_DAYS + 1) * 86400)
    day_list = [day_of(t) for t in range(int(start), int(now) + 1, 86400)]
    if day_list[-1] != day_of(now):
        day_list.append(day_of(now))
    di = {d: i for i, d in enumerate(day_list)}
    nd = len(day_list)
    keys = ("ips", "new", "pub", "sub")
    days = {v: {k: [set() for _ in range(nd)] for k in keys} for v in views}
    for v in views:
        days[v].update({k: [0] * nd for k in ("sessions", "quic", "wt", "d16", "d18", "d20", "d22")},
                       out=[0.0] * nd, inb=[0.0] * nd)
    first = dict(db.execute("SELECT ip, MIN(day) FROM daily GROUP BY ip"))
    for day, ip, role in db.execute("SELECT day, ip, role FROM daily"):
        i = di.get(day)
        if i is None:
            continue
        for v in views[:1] if is_local(ip) else views:
            d = days[v]
            d["ips"][i].add(ip)
            if first.get(ip) == day:
                d["new"][i].add(ip)
            if role == "pub":
                d["pub"][i].add(ip)
            elif role == "sub":
                d["sub"][i].add(ip)
    for since, ip, transport, draft in db.execute(
            "SELECT since, ip, transport, draft FROM sessions WHERE since >= ?", (start,)):
        i = di.get(day_of(since))
        if i is None:
            continue
        for v in views[:1] if is_local(ip) else views:
            d = days[v]
            d["sessions"][i] += 1
            if transport in ("quic", "wt"):
                d[transport][i] += 1
            if f"d{draft}" in d:
                d[f"d{draft}"][i] += 1
    for hour, ip, out, inb in db.execute(
            "SELECT hour, ip, bytes_out, bytes_in FROM traffic WHERE hour >= ?", (start,)):
        i = di.get(day_of(hour))
        if i is None:
            continue
        for v in views[:1] if is_local(ip) else views:
            days[v]["out"][i] += out
            days[v]["inb"][i] += inb
    daily = {"day": day_list}
    for v in views:
        d = days[v]
        daily[v] = {**{k: [len(x) for x in d[k]] for k in keys},
                    **{k: d[k] for k in ("sessions", "quic", "wt", "d16", "d18", "d20", "d22")},
                    "out": [round(x) for x in d["out"]], "in": [round(x) for x in d["inb"]]}
    return hourly, daily


def window(db, now, cut):
    """Top IPs, watched namespaces, namespace families and histograms since cut."""
    ips = {}
    for ip, role, since, last in db.execute(
            "SELECT ip, role, since, last FROM sessions WHERE last >= ?", (cut,)):
        e = ips.setdefault(ip, {"ip": ip, "local": is_local(ip), "sessions": 0, "seconds": 0.0,
                                "out": 0.0, "in": 0.0, "roles": set(), "last": 0.0})
        e["sessions"] += 1
        e["seconds"] += max(0.0, min(last, now) - max(since, cut))
        e["last"] = max(e["last"], last)
        e["roles"].update(r for r in (role or "").split("+") if r)
    for ip, out, inb in db.execute(
            "SELECT ip, SUM(bytes_out), SUM(bytes_in) FROM traffic WHERE hour >= ? GROUP BY ip",
            (cut - cut % 3600,)):
        e = ips.get(ip)
        if e is not None:
            e["out"], e["in"] = out or 0.0, inb or 0.0
    for e in ips.values():
        e["bytes"] = e["out"] + e["in"]
    hist = {v: {"per_ip": [0] * len(PER_IP_BINS), "length": [0] * len(LENGTH_BINS)}
            for v in ("all", "ext")}
    for e in ips.values():
        for v in ("all",) if e["local"] else ("all", "ext"):
            hist[v]["per_ip"][_bin(PER_IP_BINS, e["sessions"])] += 1
    for ip, length in db.execute(
            "SELECT ip, last - since FROM sessions WHERE last >= ?", (cut,)):
        for v in ("all",) if is_local(ip) else ("all", "ext"):
            hist[v]["length"][_bin(LENGTH_BINS, length)] += 1
    top_ips = _top(list(ips.values()), ("sessions", "seconds", "bytes"))
    for e in top_ips:
        e["roles"] = sorted(e["roles"])
        e["seconds"], e["out"], e["in"] = round(e["seconds"]), round(e["out"]), round(e["in"])
        del e["bytes"]

    names, fams = {}, {}
    for ip, role, ns in db.execute(
            "SELECT DISTINCT ip, role, namespace FROM seen WHERE last >= ?", (cut,)):
        local = is_local(ip)
        n = names.setdefault(ns, {"namespace": ns, "viewers": set(), "viewers_ext": set(),
                                  "publishers": set()})
        f = fams.setdefault(_family(ns), {"family": _family(ns), "ns": set(), "ns_ext": set(),
                                          "pubs": set(), "pubs_ext": set(),
                                          "viewers": set(), "viewers_ext": set()})
        if role == "sub":
            n["viewers"].add(ip)
            f["viewers"].add(ip)
            if not local:
                n["viewers_ext"].add(ip)
                f["viewers_ext"].add(ip)
        else:
            n["publishers"].add(ip)
            f["ns"].add(ns)
            f["pubs"].add(ip)
            if not local:
                f["ns_ext"].add(ns)
                f["pubs_ext"].add(ip)
    watched = [{"namespace": n["namespace"], "viewers": len(n["viewers"]),
                "viewers_ext": len(n["viewers_ext"]),
                "publishers": sorted(n["publishers"])[:3]} for n in names.values() if n["viewers"]]
    watched = _top(watched, ("viewers", "viewers_ext"), pools=("all",))
    families = [{"family": f["family"],
                 **{k: len(f[k]) for k in ("ns", "ns_ext", "pubs", "pubs_ext", "viewers",
                                           "viewers_ext")}} for f in fams.values()]
    families = _top(families, ("ns", "ns_ext", "viewers_ext"), pools=("all",))
    return {"ips": top_ips, "watched": watched, "families": families, "hist": hist}


def charts(db, now):
    hourly, daily = series(db, now)
    since = db.execute("SELECT value FROM meta WHERE key = 'bytes_since'").fetchone()
    return {"hours": hourly, "days": daily, "bytes_since": since[0] if since else None,
            "bins": {"per_ip": [b[1] for b in PER_IP_BINS], "length": [b[1] for b in LENGTH_BINS]},
            "windows": {"short": window(db, now, now - HOUR_DAYS * 86400),
                        "long": window(db, now, 0)}}


def summarize(db, now):
    db.execute("""
        INSERT OR REPLACE INTO days
        SELECT d.day, COUNT(DISTINCT d.ip),
               COUNT(DISTINCT CASE WHEN d.role = 'pub' THEN d.ip END),
               COUNT(DISTINCT CASE WHEN d.role = 'sub' THEN d.ip END),
               (SELECT COUNT(*) FROM sessions s
                WHERE date(s.since, 'unixepoch') = d.day),
               COUNT(DISTINCT CASE WHEN d.role = 'pub' AND d.namespace != ''
                                   THEN d.namespace END)
        FROM daily d GROUP BY d.day""")
    days = [dict(zip(("day", "ips", "pub_ips", "sub_ips", "sessions", "namespaces"), r))
            for r in db.execute("SELECT * FROM days ORDER BY day DESC")]

    peers = {}
    for ip, first, last, n, roles, transports, drafts in db.execute(
            "SELECT ip, MIN(since), MAX(last), COUNT(*), GROUP_CONCAT(DISTINCT role), "
            "GROUP_CONCAT(DISTINCT transport), GROUP_CONCAT(DISTINCT draft) "
            "FROM sessions GROUP BY ip"):
        peers[ip] = {"ip": ip, "first": first, "last": last, "sessions": n,
                     "roles": sorted(filter(None, (roles or "").split(","))),
                     "transports": sorted(filter(None, (transports or "").split(","))),
                     "drafts": sorted({int(d) for d in (drafts or "").split(",") if d}),
                     "pub": {"n": 0, "sample": []}, "sub": {"n": 0, "sample": []}}
    names = {}
    for ip, role, ns, tracks, first, last in db.execute(
            "SELECT ip, role, namespace, COUNT(NULLIF(track, '')), MIN(first), MAX(last) "
            "FROM seen GROUP BY ip, role, namespace ORDER BY MAX(last) DESC"):
        p = peers.setdefault(ip, {"ip": ip, "first": first, "last": last, "sessions": 0,
                                  "roles": [], "transports": [], "drafts": [],
                                  "pub": {"n": 0, "sample": []}, "sub": {"n": 0, "sample": []}})
        side = p[role]
        side["n"] += 1
        if len(side["sample"]) < SAMPLE:
            side["sample"].append({"namespace": ns, "tracks": tracks, "last": last})
        e = names.setdefault(ns, {"namespace": ns, "first": first, "last": last,
                                  "publishers": [], "tracks": 0, "subscribers": 0,
                                  "sub_sample": []})
        e["first"], e["last"] = min(e["first"], first), max(e["last"], last)
        if role == "pub":
            e["tracks"] = max(e["tracks"], tracks)
            if len(e["publishers"]) < SAMPLE:
                e["publishers"].append(ip)
        else:
            e["subscribers"] += 1
            if len(e["sub_sample"]) < SAMPLE:
                e["sub_sample"].append(ip)
    ip_list = sorted(peers.values(), key=lambda p: -p["last"])
    for p in ip_list:
        p["local"] = is_local(p["ip"])
    return {"generated": now, "retain_days": RETAIN_DAYS, "hour_days": HOUR_DAYS,
            "interval_s": INTERVAL_S, "ip_count": len(ip_list), "days": days,
            "ips": ip_list[:MAX_IPS],
            "namespaces": sorted(names.values(), key=lambda e: -e["last"]),
            "charts": charts(db, now)}


def write_report(report):
    tmp = REPORT + ".tmp"
    with open(tmp, "w") as f:
        json.dump(report, f, separators=(",", ":"))
    os.replace(tmp, REPORT)


def main():
    db = sqlite3.connect(DB)
    db.executescript(SCHEMA)
    db.execute("INSERT OR IGNORE INTO meta VALUES ('bytes_since', ?)", (time.time(),))
    db.commit()
    mtime = None
    reported = 0.0
    sampled = None
    while True:
        now = time.time()
        try:
            m = os.stat(STATUS).st_mtime
            if m != mtime:
                with open(STATUS) as f:
                    st = json.load(f)
                mtime = m
                # A sample stands for the time since the last, at most three intervals.
                dt = INTERVAL_S if sampled is None else min(now - sampled, 3 * INTERVAL_S)
                record(db, st, now, dt)
                db.commit()
                sampled = now
            if now - reported >= REPORT_S:
                prune(db, now)
                write_report(summarize(db, now))
                db.commit()
                reported = now
        except (OSError, ValueError, sqlite3.Error) as e:
            print(f"peers: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        time.sleep(INTERVAL_S)


if __name__ == "__main__":
    main()
