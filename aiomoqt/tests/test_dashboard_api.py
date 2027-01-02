"""deploy/aiomoqt-relay/dashboard_api.py: routes, paging, the stream, and no client address on
any public route."""
import asyncio
import ipaddress
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[2] / "deploy" / "aiomoqt-relay"
if not (DEPLOY / "dashboard_api.py").exists():
    pytest.skip("deploy/aiomoqt-relay is not in this tree", allow_module_level=True)
sys.path.insert(0, str(DEPLOY))
import dashboard_api as api  # noqa: E402
import peers  # noqa: E402

NS = "test/live"
FED = "fabric/feed"
ADDRS = ("192.0.2.10", "198.51.100.7", "2001:db8::42", "203.0.113.5")


def status(now, samples=5):
    t = [int(now) - 2 * i for i in range(samples - 1, -1, -1)]
    ramp = list(range(samples))
    sub = lambda sid, tr, d, addr: {  # noqa: E731
        "session": sid, "transport": tr, "draft": d, "addr": addr, "rtt_ms": 20.0,
        "forward": True, "since": now - 50, "lane_bytes": 0}
    track = lambda ns, name, subs, addr: {  # noqa: E731
        "id": f"{ns}\x1f{name}", "namespace": ns, "name": name, "subscribers": len(subs),
        "subscriber_list": subs, "peak": 2, "in_bps": 1000, "out_bps": 2000 * len(subs),
        "groups_per_s": 1.0, "objects_per_s": 30.0, "state": "live", "cache_s": 4.0,
        "cache_bytes": 5000, "origin": "quic d22", "origin_addr": addr, "origin_session": 1,
        "feeds": [{"peer": addr}]}
    subs = [sub(2, "wt", 18, ADDRS[1]), sub(3, "quic", 22, ADDRS[2])]
    return {
        "generated": now, "interval_s": 2.0,
        "relay": {"versions": {"aiomoqt": "0.15.0"}, "drafts": [22, 18], "port": 4443,
                  "started": now - 100, "uptime_s": 100, "cache": {"budget": 1 << 30},
                  "upstream": f"moqt://{ADDRS[3]}:4443"},
        "totals": {"sessions": 3, "publishers": 1, "subscribers": 2, "subscriptions": 2,
                   "namespaces": 2, "tracks": 3, "loop_lag_ms": {"p50": 0.5, "p99": 2.0},
                   "gc": {"max_ms": 1.0}},
        "namespaces": [
            {"namespace": NS, "announced": True, "origin": "quic d22", "origin_addr": ADDRS[0],
             "origin_session": 1, "tracks": 2, "subscribers": 2, "format": "MSF"},
            {"namespace": FED, "announced": False, "origin": None, "origin_addr": ADDRS[3],
             "tracks": 1, "subscribers": 0}],
        "tracks": [track(NS, "video", subs, ADDRS[0]), track(NS, "audio", subs[:1], ADDRS[0]),
                   track(FED, "video", [], ADDRS[3])],
        "sessions": [
            {"id": 1, "transport": "quic", "draft": 22, "addr": ADDRS[0], "role": "pub",
             "since": now - 90, "tx_bps": 100, "rx_bps": 8000},
            {"id": 2, "transport": "wt", "draft": 18, "addr": ADDRS[1], "role": "sub",
             "since": now - 50, "tx_bps": 4000, "rx_bps": 100},
            {"id": 3, "transport": "quic", "draft": 22, "addr": ADDRS[2], "role": "sub",
             "since": now - 50, "tx_bps": 4000, "rx_bps": 100}],
        "host": {"cpu": 5.0, "cores": 4, "mem_used": 1, "mem_total": 4, "ifaddr": ADDRS[0]},
        "history": {"t": t, "ingress_bps": ramp, "subscribers": ramp},
        "track_history": {f"{NS}\x1fvideo": {"subscribers": ramp, "in_bps": ramp,
                                              "out_bps": ramp}},
        "moq_fabric": {"peers": [{"host": ADDRS[3]}],
                       "tracks": [{"namespace": FED, "name": "video", "fabric": "in"}]},
    }


def write(path, obj):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj))
    os.replace(tmp, path)


@pytest.fixture
def store(tmp_path):
    now = time.time()
    st = status(now)
    write(tmp_path / "status.json", st)
    write(tmp_path / "platform.json", {"generated": now, "host": {"cpu": 5.0},
                                       "history": {"t": st["history"]["t"],
                                                   "cpu": [1, 2, 3, 4, 5]}})
    db = sqlite3.connect(tmp_path / "peers.db")
    db.executescript(peers.SCHEMA)
    peers.record(db, st, now - 10, 5)
    peers.record(db, st, now, 5)
    peers.update_days(db, now)
    db.commit()
    db.close()
    return api.FileStore(tmp_path, tmp_path / "peers.db")


async def get(store, path):
    url = api.urlsplit(path)
    query = {k: v[-1] for k, v in api.parse_qs(url.query, keep_blank_values=True).items()}
    status, body, *_ = await api.Server(store).route(url.path, query)
    assert status == 200
    return json.loads(body)


def addresses(obj):
    """Keys and strings in obj that are, or hold as a URL host, an IP address."""
    if isinstance(obj, dict):
        return [a for k, v in obj.items() for a in addresses(k) + addresses(v)]
    if isinstance(obj, list):
        return [a for v in obj for a in addresses(v)]
    if not isinstance(obj, str):
        return []
    host = api.urlsplit(obj).hostname if "://" in obj else obj
    try:
        ipaddress.ip_address(host or "")
        return [obj]
    except ValueError:
        return []


PUBLIC = ("/api/relay", "/api/relay?since=0", "/api/tracks?since=0",
          f"/api/tracks?ns={NS}&since=0", "/api/platform?since=0")


async def test_no_public_route_carries_a_client_address(store):
    hub = api.Hub(store)
    bodies = [(p, await get(store, p)) for p in PUBLIC]
    bodies += [(f"stream {ns}", json.loads(hub.event(store.live(), ns).decode()[6:]))
               for ns in (None, NS, FED)]
    for path, body in bodies:
        text = json.dumps(body)
        assert not [a for a in ADDRS if a in text], path
        assert not addresses(body), path
    # The same addresses are in the fixture's private views.
    for path in ("/private/api/sessions/live", "/private/api/clients"):
        text = json.dumps(await get(store, path))
        assert ADDRS[0] in text and ADDRS[2] in text


async def test_relay_view(store):
    r = await get(store, "/api/relay")
    assert "history" not in r and "sessions" in r
    assert r["sessions"]["pub"] == {"n": 1, "transports": {"quic": 1}, "drafts": {"22": 1}}
    assert r["sessions"]["sub"] == {"n": 2, "transports": {"wt": 1, "quic": 1},
                                    "drafts": {"18": 1, "22": 1}}
    assert {n["namespace"]: n["fabric"] for n in r["namespaces"]} == {NS: False, FED: True}
    assert r["track_summary"] == {"live": 3, "fabric": 1, "video_reach": [4.0, 4.0]}
    # Totals older relays lack, from the tracks.
    assert r["totals"]["groups_out_per_s"] == 3.0
    t = store.live().st["history"]["t"]
    h = (await get(store, f"/api/relay?since={t[2]}"))["history"]
    assert h == {"t": t[3:], "ingress_bps": [3, 4], "subscribers": [3, 4]}
    assert len((await get(store, "/api/relay?since=0"))["history"]["t"]) == 5


async def test_tracks_paged_sorted_scoped(store):
    t = await get(store, f"/api/tracks?ns={NS}&sort=-out_bps&since=0")
    assert t["ns"] == NS and t["total"] == 2 and [r["name"] for r in t["items"]] == ["video", "audio"]
    assert list(t["history"]["tracks"]) == [f"{NS}\x1fvideo"]
    assert t["items"][0]["subscriber_list"][0] == {
        "transport": "wt", "draft": 18, "rtt_ms": 20.0, "forward": True,
        "since": t["items"][0]["subscriber_list"][0]["since"]}
    t = await get(store, "/api/tracks?sort=name&limit=1&offset=1")
    assert (t["total"], t["matched"], t["offset"], t["limit"]) == (3, 3, 1, 1)
    assert [r["name"] for r in t["items"]] == ["video"]
    assert (await get(store, "/api/tracks?limit=100000"))["limit"] == 500
    for bad in ("sort=addr", "limit=x", "offset=-1"):
        with pytest.raises(api.ApiError) as e:
            await get(store, f"/api/tracks?{bad}")
        assert e.value.status == 400


async def test_private_routes_match_the_peer_log(store, tmp_path):
    db = sqlite3.connect(tmp_path / "peers.db")
    ref = peers.charts(db, time.time())
    c = await get(store, "/private/api/clients")
    assert {x["ip"] for x in c["items"]} == set(ADDRS[:3])
    assert c["items"][0].keys() == {"ip", "first", "last", "sessions", "roles", "transports",
                                    "drafts", "pub", "sub", "local"}
    assert (await get(store, "/private/api/clients?q=nothing-here"))["matched"] == 0
    hit = await get(store, f"/private/api/clients?q={NS}")
    assert {x["ip"] for x in hit["items"]} == set(ADDRS[:3])
    n = await get(store, "/private/api/namespaces")
    assert [x["namespace"] for x in n["items"]] == [NS]
    d = await get(store, "/private/api/days")
    today = db.execute("SELECT ips FROM days ORDER BY day DESC").fetchone()[0]
    assert d["ip_count"] == 3 and d["items"][0]["ips"] == today == 3
    assert {"new", "quic", "wt", "out", "in"} <= d["items"][0].keys()
    short = await get(store, "/private/api/charts")
    long = await get(store, "/private/api/charts?range=long")
    assert "hours" in short and "hours" not in long
    assert short["window"] == ref["windows"]["short"]
    assert long["days"] == ref["days"]
    live = await get(store, "/private/api/sessions/live?sort=-id&limit=1")
    assert live["items"][0]["addr"] == ADDRS[2]


async def test_status_parsed_once_per_change(store, tmp_path, monkeypatch):
    loads = []
    real = api.json.load
    monkeypatch.setattr(api.json, "load", lambda f: loads.append(1) or real(f))
    for _ in range(5):
        await get(store, "/api/relay")
    write(tmp_path / "status.json", status(time.time() + 2))
    for _ in range(5):
        await get(store, "/api/tracks")
    assert len(loads) == 2


async def request(sock, raw):
    reader, writer = await asyncio.open_unix_connection(sock)
    writer.write(raw)
    head = await reader.readuntil(b"\r\n\r\n")
    return reader, writer, head.decode()


@pytest.fixture
def sock():
    # macOS caps AF_UNIX paths near 104 bytes; pytest's tmp_path is longer.
    with tempfile.TemporaryDirectory(dir="/tmp") as d:
        yield os.path.join(d, "api.sock")


async def test_http_and_stream(store, tmp_path, sock):
    # A stall fails at the await that stalled, not at pytest's per-test timeout.
    async with asyncio.timeout(30):
        server = api.Server(store, static=None)
        srv = await asyncio.start_unix_server(server.handle, sock)
        try:
            r, w, head = await request(sock, b"GET /api/relay HTTP/1.1\r\nHost: x\r\n\r\n")
            assert head.startswith("HTTP/1.1 200") and "Cache-Control: max-age=1" in head
            n = int(next(x for x in head.split("\r\n") if x.startswith("Content-Length")).split()[1])
            assert json.loads(await r.readexactly(n))["relay"]["port"] == 4443
            w.write(b"POST /api/relay HTTP/1.1\r\n\r\n")
            assert (await r.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 405")
            w.close()
            _, w, head = await request(sock, b"GET /private/api/days HTTP/1.0\r\n\r\n")
            assert head.startswith("HTTP/1.1 200") and "private" in head
            w.close()

            r, w, head = await request(sock, f"GET /api/relay/stream?ns={NS} HTTP/1.1\r\n\r\n".encode())
            assert "text/event-stream" in head
            assert await r.readuntil(b"\n\n") == b"retry: 2000\n\n"
            first = json.loads((await r.readuntil(b"\n\n"))[6:])
            assert first["tracks"]["ns"] == NS and len(first["relay"]["history"]["t"]) == api.TAIL
            server.hub.tick()
            assert await r.readuntil(b"\n\n") == api.Hub.PING
            # Two seconds after the fixture's status, whatever the clock reads now.
            t0 = json.loads((tmp_path / "status.json").read_text())["generated"]
            write(tmp_path / "status.json", status(t0 + 2, samples=6))
            server.hub.tick()
            nxt = json.loads((await r.readuntil(b"\n\n"))[6:])
            assert nxt["relay"]["history"]["t"][-1] == first["relay"]["history"]["t"][-1] + 2
            w.close()

            (tmp_path / "status.json").unlink()
            _, w, head = await request(sock, b"GET /api/relay HTTP/1.1\r\n\r\n")
            assert head.startswith("HTTP/1.1 503")
            w.close()
        finally:
            srv.close()
            await srv.wait_closed()


async def test_peer_log_unreadable_is_503(tmp_path):
    shutil.copy(__file__, tmp_path / "peers.db")
    store = api.FileStore(tmp_path, tmp_path / "peers.db")
    with pytest.raises(api.ApiError) as e:
        await api.Server(store).route("/private/api/days", {})
    assert e.value.status == 503


def test_peers_refresh_states_its_unit():
    (act,) = [a for a in api.make_parser()._actions if a.dest == "peers_refresh"]
    assert act.metavar == "SECONDS" and "SECONDS" in act.help
    assert api.make_parser().parse_args(["--peers-refresh", "2.5"]).peers_refresh == 2.5
