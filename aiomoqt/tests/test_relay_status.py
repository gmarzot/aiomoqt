"""aiomoqt-relay dashboard status: host metrics from /proc, MSF catalog
classification, and the relay's status snapshot end to end."""
import asyncio
import contextlib
import gc
import json
import logging
import os
import sys
import threading
import time
import weakref
from collections import deque
from types import SimpleNamespace

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.media.broadcast import CatalogTrackPublisher
from aiomoqt.media.catalog import Catalog, CatalogTrack
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.tools import relay_status
from aiomoqt.tools.relay_sampler import HealthRec
from aiomoqt.track import PublishedTrack, SubscribedTrack
from aiomoqt.types import FilterType, MOQTMessageType

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._procs import free_udp_port

_PORT = 17500
_NS = "status/live"
_TRANSPORTS = pytest.mark.parametrize("use_quic", [True, False],
                                      ids=["quic", "wt"])


# -- host metrics --------------------------------------------------------

_ARM_CPUINFO = """processor\t: 0
BogoMIPS\t: 50.00
CPU implementer\t: 0x41
CPU architecture: 8
CPU part\t: 0xd0c

processor\t: 1
CPU implementer\t: 0x41
CPU part\t: 0xd0c
"""

_NET_DEV = """Inter-|   Receive                            |  Transmit
 face |bytes    packets errs drop fifo frame compressed multicast|bytes
    lo: {lo} 1 0 0 0 0 0 0 {lo} 1 0 0 0 0 0 0
  eth0: {rx} 1 0 0 0 0 0 0 {tx} 1 0 0 0 0 0 0
docker0: {lo} 1 0 0 0 0 0 0 {lo} 1 0 0 0 0 0 0
veth12ab: {lo} 1 0 0 0 0 0 0 {lo} 1 0 0 0 0 0 0
"""


def _write_proc(root, *, cpu, cores, rx, tx, lo, udp, ticks):
    """A /proc tree: `cpu` and each of `cores` are (busy, idle) jiffies,
    `udp` is (InErrors, RcvbufErrors), `ticks` is (utime, stime)."""
    (root / "net").mkdir(parents=True, exist_ok=True)
    (root / "self").mkdir(exist_ok=True)
    stat = [f"cpu {cpu[0]} 0 0 {cpu[1]} 0 0 0 0 0 0"]
    stat += [f"cpu{i} {b} 0 0 {i_} 0 0 0 0 0 0"
             for i, (b, i_) in enumerate(cores)]
    (root / "stat").write_text("\n".join(stat) + "\nintr 1 2 3\n")
    (root / "net/dev").write_text(_NET_DEV.format(rx=rx, tx=tx, lo=lo))
    (root / "net/snmp").write_text(
        "Ip: Forwarding DefaultTTL\nIp: 1 64\n"
        "Udp: InDatagrams NoPorts InErrors OutDatagrams RcvbufErrors\n"
        f"Udp: 5 0 {udp[0]} 5 {udp[1]}\n")
    (root / "meminfo").write_text("MemTotal: 1000 kB\nMemAvailable: 250 kB\n")
    (root / "loadavg").write_text("0.50 0.25 0.10 1/100 1234\n")
    (root / "uptime").write_text("12345.6 1000.0\n")
    (root / "cpuinfo").write_text(_ARM_CPUINFO)
    fields = ["0"] * 40
    fields[0] = "S"
    fields[11], fields[12] = str(ticks[0]), str(ticks[1])
    fields[17], fields[21] = "7", "256"
    (root / "self/stat").write_text("4321 (py thon) " + " ".join(fields))


def test_host_sampler_rates_between_samples(tmp_path):
    proc = tmp_path / "proc"
    release = tmp_path / "os-release"
    release.write_text('NAME="Ubuntu"\nPRETTY_NAME="Ubuntu 22.04.5 LTS"\n')
    _write_proc(proc, cpu=(100, 900), cores=[(50, 450), (50, 450)],
                rx=1000, tx=2000, lo=10, udp=(10, 4), ticks=(100, 50))
    h = relay_status.HostSampler(
        proc=str(proc), os_release=[str(tmp_path / "missing"), str(release)])
    assert h.static["cpu_model"] == "Neoverse-N1"
    assert h.static["cores"] == 2
    assert h.static["os"] == "Ubuntu 22.04.5 LTS"

    first = h.sample(10.0)
    assert first["cpu"] is None and first["rx_bps"] is None
    assert first["mem_used"] == 750 * 1024
    assert first["load"] == [0.5, 0.25, 0.1]
    assert first["proc_threads"] == 7
    assert first["proc_rss"] == 256 * os.sysconf("SC_PAGE_SIZE")

    # Two seconds on: loopback, docker and veth traffic must not count.
    _write_proc(proc, cpu=(300, 1100), cores=[(200, 500), (100, 600)],
                rx=251_000, tx=127_000, lo=10**9, udp=(30, 10),
                ticks=(250, 100))
    s = h.sample(12.0)
    assert s["cpu"] == 50.0
    assert s["cpu_cores"] == [75.0, 25.0]
    assert s["rx_bps"] == 1_000_000
    assert s["tx_bps"] == 500_000
    assert (s["udp_in_errors"], s["udp_rcvbuf_errors"]) == (10, 3)
    hz = os.sysconf("SC_CLK_TCK")
    assert s["proc_cpu"] == round(100 * 200 / hz / 2, 1)
    assert s["disk_total"] >= s["disk_used"] > 0


def _write_platform_proc(root, step):
    """A /proc tree for the platform detail; `step` 0 then 1 is 2 s apart."""
    k = step
    (root / "net").mkdir(parents=True, exist_ok=True)
    (root / "self/fd").mkdir(parents=True, exist_ok=True)
    (root / "pressure").mkdir(exist_ok=True)
    for i in range(3):
        (root / f"self/fd/{i}").write_text("")
    user, system, idle, iowait, irq, softirq = (
        100 + 200 * k, 50 + 100 * k, 800 + 600 * k, 20 + 50 * k,
        5 + 25 * k, 5 + 25 * k)
    (root / "stat").write_text(
        f"cpu {user} 10 {system} {idle} {iowait} {irq} {softirq} 0 0 0\n"
        f"cpu0 {user} 10 {system} {idle} {iowait} {irq} {softirq} 0 0 0\n"
        f"intr {500 + 1000 * k} 1 2 3\nctxt {1000 + 2000 * k}\n"
        f"processes {10 + 10 * k}\nprocs_running 3\nprocs_blocked 1\n")
    (root / "pressure/cpu").write_text(
        "some avg10=1.50 avg60=0.00 avg300=0.00 total=10\n"
        "full avg10=0.25 avg60=0.00 avg300=0.00 total=1\n")
    (root / "pressure/io").write_text(
        "some avg10=0.10 avg60=0.00 avg300=0.00 total=1\n")
    (root / "diskstats").write_text(
        f"   8       0 sda {100 + 200 * k} 0 {2000 + 20480 * k} 0 "
        f"{50 + 100 * k} 0 {4000 + 4096 * k} 0 0 {100 + 1000 * k} 0\n"
        "   8       1 sda1 9 0 9 0 9 0 9 0 0 9 0\n"
        "   7       0 loop0 9 0 9 0 9 0 9 0 0 9 0\n")
    (root / "net/dev").write_text(
        "Inter-|   Receive\n face |bytes\n"
        f"    lo: 9 9 0 0 0 0 0 0 9 9 0 0 0 0 0 0\n"
        f"  eth0: {1000 + 250000 * k} {10 + 200 * k} {2 * k} 0 0 0 0 0 "
        f"{2000 + 125000 * k} {20 + 100 * k} 0 {4 * k} 0 0 0 0\n"
        f"docker0: 9 9 0 0 0 0 0 0 9 9 0 0 0 0 0 0\n")
    (root / "net/snmp").write_text(
        "Udp: InDatagrams NoPorts InErrors OutDatagrams RcvbufErrors SndbufErrors\n"
        f"Udp: {100 + 200 * k} 0 {10 + 20 * k} {80 + 200 * k} {4 + 6 * k} 0\n")
    (root / "net/snmp6").write_text(
        f"Udp6InDatagrams {50 + 100 * k}\nUdp6OutDatagrams 0\n")
    (root / "net/udp").write_text(
        "   sl  local_address rem_address   st tx_queue rx_queue tr tm->when "
        "retrnsmt   uid  timeout inode ref pointer drops\n"
        "    1: 00000000:115B 00000000:0000 07 00000010:00000200 00:00000000 "
        f"00000000     0        0 12345 2 0000000000000000 {7 + 20 * k}\n"
        "    2: 00000000:0035 00000000:0000 07 00000000:00000000 00:00000000 "
        "00000000     0        0 12346 2 0000000000000000 99\n")
    (root / "meminfo").write_text(
        "MemTotal: 1000 kB\nMemFree: 200 kB\nMemAvailable: 500 kB\n"
        "Buffers: 50 kB\nCached: 150 kB\nSReclaimable: 50 kB\n"
        "SwapTotal: 100 kB\nSwapFree: 40 kB\n")
    fields = ["0"] * 40
    fields[0] = "S"
    fields[11], fields[12] = str(100 + 200 * k), str(50 + 100 * k)
    fields[17], fields[21] = "4", "100"
    (root / "self/stat").write_text("77 (relay) " + " ".join(fields))
    (root / "self/status").write_text(
        f"voluntary_ctxt_switches:\t{100 + 200 * k}\n"
        f"nonvoluntary_ctxt_switches:\t{10 + 20 * k}\n")


def test_host_sampler_platform_detail(tmp_path):
    proc = tmp_path / "proc"
    _write_platform_proc(proc, 0)
    h = relay_status.HostSampler(proc=str(proc), os_release=[], udp_port=4443)
    first = h.sample(10.0)
    assert first["udp_socket"] == {"port": 4443, "tx_queue": 16,
                                   "rx_queue": 512, "drops": 7,
                                   "drops_per_s": None}
    assert first["psi"] == {"cpu": {"some": 1.5, "full": 0.25},
                            "io": {"some": 0.1}, "memory": {}}
    assert first["mem"]["used"] == 550 * 1024
    assert first["mem"]["cached"] == 200 * 1024
    assert first["mem"]["swap_used"] == 60 * 1024
    assert (first["procs_running"], first["procs_blocked"]) == (3, 1)
    assert first["proc"]["fds"] == 3

    _write_platform_proc(proc, 1)
    s = h.sample(12.0)
    assert s["cpu_modes"] == {"user": 20.0, "nice": 0.0, "system": 10.0,
                              "idle": 60.0, "iowait": 5.0, "irq": 2.5,
                              "softirq": 2.5, "steal": 0.0}
    assert (s["ctxt_per_s"], s["intr_per_s"], s["forks_per_s"]) == (
        1000.0, 500.0, 5.0)
    # Whole disks only: the partition and the loop device are left out.
    assert s["disks"] == [{"name": "sda", "read_iops": 100.0,
                           "read_Bps": 5242880.0, "write_iops": 50.0,
                           "write_Bps": 1048576.0, "busy_pct": 50.0}]
    assert [i["name"] for i in s["ifaces"]] == ["eth0"]
    eth0 = s["ifaces"][0]
    assert (eth0["rx_bps"], eth0["tx_bps"]) == (1_000_000, 500_000)
    assert (eth0["rx_pps"], eth0["tx_pps"]) == (100, 50)
    assert (eth0["errs_per_s"], eth0["drops_per_s"]) == (1, 2)
    # IPv4 and IPv6 UDP together.
    assert s["udp"] == {"InDatagrams": 150.0, "OutDatagrams": 100.0,
                        "InErrors": 10.0, "RcvbufErrors": 3.0,
                        "SndbufErrors": 0.0, "NoPorts": 0.0}
    assert s["udp_socket"]["drops_per_s"] == 10.0
    hz = os.sysconf("SC_CLK_TCK")
    assert s["proc"]["user_pct"] == round(100 * 200 / hz / 2, 1)
    assert s["proc"]["system_pct"] == round(100 * 100 / hz / 2, 1)
    assert (s["proc"]["ctx_vol_per_s"], s["proc"]["ctx_invol_per_s"]) == (
        100.0, 10.0)


@pytest.mark.parametrize("cpuinfo,model", [
    ("processor\t: 0\nmodel name\t: AMD EPYC 7J13\n", "AMD EPYC 7J13"),
    ("CPU implementer\t: 0x41\nCPU part\t: 0xfff\n", "ARM 0x41/0xfff"),
])
def test_cpu_model(cpuinfo, model):
    assert relay_status.parse_cpu_model(cpuinfo) == model


@pytest.mark.parametrize("packagings,label", [
    (["loc", "loc"], "MSF"),
    (["cmaf", "cmaf"], "CMSF"),
    (["locmaf"], "LOCMAF"),
    (["cmaf", "loc"], "CMSF+MSF"),
    (["mediatimeline"], None),
])
def test_classify_catalog(packagings, label):
    doc = {"version": 1,
           "tracks": [{"name": f"t{i}", "packaging": p}
                      for i, p in enumerate(packagings)]}
    assert relay_status.classify_catalog(json.dumps(doc).encode()) == label


@pytest.mark.parametrize("payload", [
    b"\x00\x01binary", b"[1, 2]", b'{"version": 1}',
    b'{"deltaUpdate": [{"op": "add"}], "tracks": [{"packaging": "loc"}]}',
])
def test_classify_catalog_rejects_non_catalogs(payload):
    assert relay_status.classify_catalog(payload) is None


def test_history_series_stay_aligned():
    h = relay_status.History(("t", "a"), 3)
    for i in range(4):
        h.add({"t": i, "a": i * 10} if i != 2 else {"t": i})
    assert h.to_json() == {"t": [1, 2, 3], "a": [10, None, 30]}


def test_percentile_is_nearest_rank():
    values = list(range(1, 101))
    assert relay_status.percentile(values, 50) == 50
    assert relay_status.percentile(values, 99) == 99
    assert relay_status.percentile(values, 100) == 100
    assert relay_status.percentile([], 50) is None


def test_write_json_atomic(tmp_path):
    path = tmp_path / "status.json"
    relay_status.write_json_atomic(str(path), {"a": [1, 2]})
    relay_status.write_json_atomic(str(path), {"b": None})
    assert json.loads(path.read_text()) == {"b": None}
    assert os.listdir(tmp_path) == ["status.json"]
    assert path.stat().st_mode & 0o777 == 0o644


def test_write_json_atomic_uses_c_encoder(tmp_path, monkeypatch):
    # json.dump always runs the pure-Python encoder.
    def no_dump(*args, **kwargs):
        raise AssertionError("json.dump called")
    monkeypatch.setattr(relay_status.json, "dump", no_dump)
    path = tmp_path / "status.json"
    relay_status.write_json_atomic(str(path), {"a": [1.5, None]})
    assert path.read_text() == '{"a":[1.5,null]}'


@pytest.mark.parametrize("addr,shown", [
    (("203.0.113.7", 51234), "203.0.113.7"),
    ("198.51.100.255", "198.51.100.255"),
    (("::ffff:203.0.113.7", 443), "203.0.113.7"),
    (("2001:db8:abcd:12::1", 4433), "2001:db8:abcd:12::1"),
    ("2001:0db8:0000:0001::", "2001:db8:0:1::"),
    ("fe80::1%eth0", "fe80::1"),
    (None, None), ("", None), ("not-an-ip", None),
])
def test_display_addr(addr, shown):
    assert relay_status.display_addr(addr) == shown


def test_peer_address_is_none_without_transport_support():
    from types import SimpleNamespace
    from aiomoqt.protocol import _MOQTSessionMixin
    prop = _MOQTSessionMixin.peer_address.fget
    old = SimpleNamespace(_is_wt=False, _quic=object())
    assert prop(old) is None
    wt = SimpleNamespace(_is_wt=True, _transport=object(), cnx_ptr=1)
    assert prop(wt) is None
    quic = SimpleNamespace(_is_wt=False, _quic=SimpleNamespace(
        peer_address=lambda: ("192.0.2.1", 4433)))
    assert prop(quic) == ("192.0.2.1", 4433)


def test_versions_names_the_stack():
    v = relay_status.versions()
    assert set(v) == {"aiomoqt", "aiopquic", "picoquic", "python"}


# -- relay status, end to end -------------------------------------------

def _catalog(packaging):
    return Catalog(tracks=[CatalogTrack(
        name="video", packaging=packaging, isLive=True,
        codec="avc1.42001f", width=640, height=360, framerate=30)])


def _clear_relay():
    for table in (relay._announced, relay._announce_requests, relay._tracks,
                  relay._sessions, relay._catalogs):
        table.clear()
    relay._ns_subs.clear()
    relay._track_subs.clear()


@pytest.fixture
def relay_tables():
    _clear_relay()
    yield
    _clear_relay()


@contextlib.asynccontextmanager
async def _relay(port, use_quic, draft):
    """A relay; yields a coroutine that connects one more session."""
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    try:
        async with contextlib.AsyncExitStack() as stack:
            async def connect():
                client = MOQTClient("localhost", port, path="/",
                                    use_quic=use_quic, verify_tls=False,
                                    supported_drafts=draft)
                s = await stack.enter_async_context(client.connect())
                await s.client_session_init()
                return s
            connect.handle = handle
            yield connect
    finally:
        handle.close()


@requires_certs
@_TRANSPORTS
async def test_snapshot_reports_namespaces_tracks_and_sessions(
        use_quic, relay_tables, tmp_path, monkeypatch):
    # Rates from snapshots 0.3 s apart: the third read's pairs with the
    # first's (time_us); the second's was taken just after the first read.
    monkeypatch.setattr(relay, "_RATE_MIN_SPAN_S", 0.1)
    # Two tracks on one publisher, two subscribers, and a session that
    # used only the watchdog's namespace, which the dashboard leaves out.
    port = _PORT + (not use_quic)
    async with _relay(port, use_quic, 18) as connect:
        pub = await connect()
        CatalogTrackPublisher(pub, _NS, _catalog("loc")).attach()
        PublishedTrack(pub, namespace=_NS, trackname="video",
                       object_size=200, group_size=10, rate=200).attach()
        await pub.publish_namespace(namespace=_NS, wait_response=True)
        probe = await connect()
        await probe.publish_namespace(namespace="aiomoqt-watchdog/1-0",
                                      wait_response=True)
        sub1, sub2 = await connect(), await connect()
        await SubscribedTrack(sub1, _NS, "catalog").subscribe(timeout=5)
        await SubscribedTrack(sub1, _NS, "video").subscribe(timeout=5)
        await SubscribedTrack(sub2, _NS, "video").subscribe(timeout=5)

        ns = relay._ns_tuple(_NS)
        for _ in range(150):
            video = relay._tracks.get((ns, b"video"))
            if (relay._catalogs.get(ns) and video is not None
                    and video._bytes_out):
                break
            await asyncio.sleep(0.02)
        else:
            pytest.fail("no catalog classified or video relayed")

        status = relay._Status(str(tmp_path / "status.json"),
                               {"started": time.time()}, [connect.handle])
        loop = asyncio.get_running_loop()
        for _ in range(3):
            snap = status.snapshot(loop.time(), time.time())
            await asyncio.sleep(0.3)

    totals = snap["totals"]
    assert totals["sessions"] == 3
    assert totals["by_draft"] == {"d18": 3}
    assert totals["by_transport"] == {("quic" if use_quic else "wt"): 3}
    assert totals["publishers"] == 1
    assert totals["ingress_bps"] > 0 and totals["egress_bps"] > 0
    assert totals["rtt_p50_ms"] is not None
    assert totals["admission"] == {"open": True, "refused": 0}
    assert totals["queue_ms"]["p50"] is not None
    assert sorted(s["role"] for s in snap["sessions"]) == [
        "pub", "sub", "sub"]
    # What each session holds against its per-session caps.
    assert sorted((s["role"], s["namespaces"], s["subscriptions"])
                  for s in snap["sessions"]) == [
        ("pub", 1, 0), ("sub", 0, 1), ("sub", 0, 2)]

    assert [r["namespace"] for r in snap["namespaces"]] == [_NS]
    space = snap["namespaces"][0]
    assert space["format"] == "MSF"
    # sub1 on two tracks counts once as a subscriber, twice as subscriptions.
    assert (space["tracks"], space["subscribers"], space["subscriptions"]) == (
        2, 2, 3)
    assert space["announced"]
    assert space["peak"] == 2
    assert totals["subscribers_peak"] >= totals["subscribers"] == 2
    assert totals["subscriptions"] == 3
    assert snap["history"]["subscribers"][-1] == 2
    assert snap["history"]["subscriptions"][-1] == 3
    assert totals["groups_per_s"] > 0
    assert snap["history"]["groups_per_s"][-1] == totals["groups_per_s"]

    tracks = {r["name"]: r for r in snap["tracks"]}
    assert set(tracks) == {"catalog", "video"}
    assert tracks["catalog"]["subscribers"] == 1
    assert (tracks["video"]["subscribers"], tracks["video"]["peak"]) == (2, 2)
    assert tracks["video"]["bytes_out"] > tracks["video"]["bytes_in"] > 0
    assert tracks["video"]["state"] == "live"
    assert tracks["video"]["out_bps"] > 0
    video = tracks["video"]
    assert video["groups_in"] > 0
    assert video["groups_per_s"] > 0 and video["objects_per_s"] > 0
    assert None not in (video["rtt_up_ms"], video["rtt_down_ms"], video["latency_ms"])
    assert totals["objects_in_per_s"] > 0
    # Two video subscribers: delivered exceeds received.
    assert totals["objects_out_per_s"] > totals["objects_in_per_s"]
    assert totals["groups_out_per_s"] > totals["groups_per_s"]
    hist = snap["history"]
    assert (hist["publishers"][-1], hist["namespaces"][-1]) == (1, 1)
    for k in ("objects_out_per_s", "groups_out_per_s", "drops"):
        assert hist[k][-1] == totals[k], k

    # Each video subscriber is listed with its session.
    assert [(s["transport"], s["draft"], s["forward"])
            for s in tracks["video"]["subscriber_list"]] == [
        ("quic" if use_quic else "wt", 18, True)] * 2
    ids = {s["role"]: [] for s in snap["sessions"]}
    for s in snap["sessions"]:
        ids[s["role"]].append(s["id"])
    assert len({s["id"] for s in snap["sessions"]}) == 3
    listed = {s["session"] for t in tracks.values()
              for s in t["subscriber_list"]}
    assert listed == set(ids["sub"])
    assert [video["origin_session"], space["origin_session"]] == ids["pub"] * 2
    assert all(s["rtt_ms"] is not None for s in tracks["video"]["subscriber_list"])
    history = snap["track_history"][tracks["video"]["id"]]
    assert history["subscribers"][-1] == 2 and history["out_bps"][-1] > 0
    assert len(history["subscribers"]) == len(snap["history"]["t"])
    assert set(snap["host"]) >= {"cpu", "mem_used", "disk_used", "os"}
    platform = status.platform
    assert platform["history"]["t"] == snap["history"]["t"]
    assert platform["bandwidth"]["egress_bps"] == totals["egress_bps"]
    assert "cpu_modes" in platform["host"] and "ifaces" in platform["host"]
    (transport,) = platform["transport"]
    assert set(transport) == set(relay.TRANSPORT_COUNTERS)
    assert transport["loop_callbacks"] > 0
    assert platform["streams"]["unreleased_streams"] is not None
    assert platform["streams"]["rx_backlog"] is not None

    # Peer addresses, never a port.
    local = {"127.0.0.1", "::1"}
    assert {s["addr"] for s in snap["sessions"]} <= local
    assert None not in {s["addr"] for s in snap["sessions"]}
    assert {video["origin_addr"], space["origin_addr"]} <= local
    assert {s["addr"] for s in video["subscriber_list"]} <= local

    relay_status.write_json_atomic(status.path, snap)
    with open(status.path) as f:
        assert json.load(f)["totals"]["sessions"] == 3


@requires_certs
@pytest.mark.parametrize("draft", [18, 22])
@_TRANSPORTS
async def test_status_loop_sends_publishers_no_requests(
        draft, use_quic, relay_tables, monkeypatch, tmp_path):
    # A namespace the dashboard lists stays unclassified until a catalog
    # object is relayed; the relay never asks its publisher for one.
    monkeypatch.setattr(relay, "STATUS_INTERVAL_S", 0.1)
    port = _PORT + 2 + 2 * (draft == 22) + (not use_quic)
    async with _relay(port, use_quic, draft) as connect:
        pub = await connect()
        asked = []

        async def record(session, msg):
            asked.append(msg)
        for t in (MOQTMessageType.TRACK_STATUS, MOQTMessageType.FETCH,
                  MOQTMessageType.SUBSCRIBE):
            pub.register_handler(t, record)
        await pub.publish_namespace(namespace=_NS, wait_response=True)
        ns = relay._ns_tuple(_NS)

        background = set(relay._background)
        status = relay._Status(str(tmp_path / "status.json"),
                               {"started": time.time()}, [connect.handle])
        runner = asyncio.create_task(status.run())
        try:
            await asyncio.sleep(1.0)
        finally:
            runner.cancel()
            for task in set(relay._background) - background:
                task.cancel()
                relay._background.discard(task)
        assert asked == []
        with open(status.path) as f:
            (space,) = json.load(f)["namespaces"]
        assert space["namespace"] == _NS and space["format"] is None
        assert ns not in relay._catalogs
        assert pub._close_err is None


# -- dashboard schema ----------------------------------------------------

_SCHEMA = os.path.join(os.path.dirname(__file__), "vectors",
                       "relay_status_schema.json")
# Keys that are data (track ids, drafts, interfaces), not schema.
_DATA_KEYED = ("track_history", "by_draft", "by_transport")


async def _delivery_window(status, timeout=3.0):
    """A snapshot whose window saw the relay send to a subscriber. The
    first snapshot only sets the baseline; a slow host can send nothing
    in one short window."""
    loop = asyncio.get_running_loop()
    status.snapshot(loop.time(), time.time())
    deadline = loop.time() + timeout
    while True:
        await asyncio.sleep(0.3)
        snap = status.snapshot(loop.time(), time.time())
        if loop.time() > deadline or any(
                "sub" in (s["role"] or "") and s["tx_bps"]
                for s in snap["sessions"]):
            return snap


@requires_certs
async def test_session_loss_only_on_delivery(relay_tables, tmp_path, monkeypatch):
    # A publisher session carries mostly unacked ACK-only packets from the
    # relay; picoquic counts them lost, so its loss_pct must stay null.
    real = relay._path_quality

    def lossy(session):
        pq = dict(real(session))
        pq["lost"] = pq.get("sent", 0) // 2
        return pq
    monkeypatch.setattr(relay, "_path_quality", lossy)
    async with _relay(_PORT + 9, True, 18) as connect:
        pub = await connect()
        PublishedTrack(pub, namespace=_NS, trackname="video",
                       object_size=200, group_size=10, rate=200).attach()
        await pub.publish_namespace(namespace=_NS, wait_response=True)
        sub = await connect()
        await SubscribedTrack(sub, _NS, "video").subscribe(timeout=5)
        status = relay._Status(str(tmp_path / "status.json"),
                               {"started": time.time()}, [connect.handle])
        snap = await _delivery_window(status)
    by_role = {s["role"]: s for s in snap["sessions"]}
    assert by_role["pub"]["loss_pct"] is None
    assert by_role["sub"]["loss_pct"] is not None
    for s in snap["sessions"]:
        assert 0 <= s["rtt_min_ms"] <= s["rtt_ms"], s



@requires_certs
async def test_viewer_loss_excludes_spurious(relay_tables, tmp_path, monkeypatch):
    # Declared lost but acknowledged later is spurious, not loss.
    real = relay._path_quality

    def lossy(session):
        pq = dict(real(session))
        n = pq.get("sent", 0)
        pq.update(sent=4 * n, lost=2 * n, spurious_losses=n)
        return pq
    monkeypatch.setattr(relay, "_path_quality", lossy)
    async with _relay(_PORT + 12, True, 18) as connect:
        pub = await connect()
        PublishedTrack(pub, namespace=_NS, trackname="video",
                       object_size=200, group_size=10, rate=200).attach()
        await pub.publish_namespace(namespace=_NS, wait_response=True)
        sub = await connect()
        await SubscribedTrack(sub, _NS, "video").subscribe(timeout=5)
        status = relay._Status(str(tmp_path / "status.json"),
                               {"started": time.time()}, [connect.handle])
        snap = await _delivery_window(status)
    viewer = next(s for s in snap["sessions"] if s["role"] == "sub")
    assert viewer["loss_pct"] == 25.0, viewer
    assert viewer["spurious_pct"] == 25.0, viewer
    assert snap["totals"]["loss_pct"] == viewer["loss_pct"]
    assert snap["totals"]["spurious_pct"] == viewer["spurious_pct"]


@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
@pytest.mark.parametrize("report", [{"cc_state": 0x10003, "cc_param": 2_240_000}, {}],
                         ids=["reported", "absent"])
async def test_sessions_carry_the_congestion_controllers_report(
        relay_tables, tmp_path, monkeypatch, use_quic, report):
    # aiopquic's path_quality() cc_state and cc_param, null on a build without them.
    real = relay._path_quality

    def observed(session):
        pq = {k: v for k, v in real(session).items() if k not in ("cc_state", "cc_param")}
        return {**pq, **report}
    monkeypatch.setattr(relay, "_path_quality", observed)
    async with _relay(free_udp_port(), use_quic, 22) as connect:
        pub = await connect()
        PublishedTrack(pub, namespace=_NS, trackname="video",
                       object_size=200, group_size=10, rate=200).attach()
        await pub.publish_namespace(namespace=_NS, wait_response=True)
        sub = await connect()
        await SubscribedTrack(sub, _NS, "video").subscribe(timeout=5)
        status = relay._Status(str(tmp_path / "status.json"),
                               {"started": time.time()}, [connect.handle])
        snap = await _delivery_window(status)
        rows = relay._sessions_report()["sessions"]
    want = (report.get("cc_state"), report.get("cc_param"))
    assert len(snap["sessions"]) == 2 and len(rows) == 2, (snap["sessions"], rows)
    for row in (*snap["sessions"], *rows):
        assert (row["cc_state"], row["cc_param"]) == want, row


@requires_certs
async def test_publishing_subscriber_reports_no_loss(relay_tables, tmp_path,
                                                     monkeypatch):
    # One loss count per connection: a session that publishes and subscribes
    # can't split it, so it reports no loss_pct and stays out of the total.
    real = relay._path_quality

    def lossy(session):
        pq = dict(real(session))
        pq["lost"] = pq.get("sent", 0) // 2
        return pq
    monkeypatch.setattr(relay, "_path_quality", lossy)
    async with _relay(_PORT + 11, True, 18) as connect:
        pub = await connect()
        PublishedTrack(pub, namespace=_NS, trackname="video",
                       object_size=200, group_size=10, rate=200).attach()
        await pub.publish_namespace(namespace=_NS, wait_response=True)
        both = await connect()
        PublishedTrack(both, namespace="status/both", trackname="audio",
                       object_size=100, group_size=10, rate=100).attach()
        await both.publish_namespace(namespace="status/both", wait_response=True)
        await SubscribedTrack(both, _NS, "video").subscribe(timeout=5)
        status = relay._Status(str(tmp_path / "status.json"),
                               {"started": time.time()}, [connect.handle])
        snap = await _delivery_window(status)
    by_role = {s["role"]: s for s in snap["sessions"]}
    assert set(by_role) == {"pub", "pub+sub"}, by_role.keys()
    assert by_role["pub+sub"]["loss_pct"] is None
    assert by_role["pub+sub"]["lost_packets"] > 0
    assert snap["totals"]["loss_pct"] == 0.0


class _Snapshots:
    """One session's path_quality() as aiopquic serves it: the last
    snapshot taken. A call asks for a new one, taken _FILL_S later, unless
    one is already on its way. Bytes arrive in bursts _BURST_S apart."""

    _FILL_S = 0.003
    _BURST_S = 0.05

    def __init__(self, rate, stamped):
        self.rate, self.stamped = rate, stamped
        self.snap, self.due = None, None

    def _take(self, t):
        sent = int(self.rate * (t // self._BURST_S) * self._BURST_S)
        snap = {"bytes_sent": sent, "bytes_received": sent // 10}
        if self.stamped:
            snap["time_us"] = round(t * 1e6)
        return snap

    def read(self, t):
        if self.due is not None and self.due <= t:
            self.snap, self.due = self._take(self.due), None
        if self.due is None:
            self.due = t + self._FILL_S
        return self.snap or {}


@requires_certs
@pytest.mark.parametrize("stamped", [True, False], ids=["time_us", "none"])
async def test_rates_hold_when_another_reader_refreshes_the_snapshot(
        relay_tables, tmp_path, monkeypatch, stamped):
    # Status every 2 s; another reader (OTLP) every 5 s, just before the
    # status read when both fall due together.
    rates = (1_000_000, 250_000)
    clock = [0.0]

    async with _relay(_PORT + 20 + stamped, True, 18) as connect:
        for i in range(len(rates)):
            s = await connect()
            # The relay lists a session from its first request.
            await s.publish_namespace(namespace=("bw", str(i)),
                                      wait_response=True)
        live = [i["session"] for i in relay._sessions.values()]
        assert len(live) == len(rates)
        snaps = {id(s): _Snapshots(r, stamped) for s, r in zip(live, rates)}
        monkeypatch.setattr(relay, "_path_quality",
                            lambda session: snaps[id(session)].read(clock[0]))
        status = relay._Status(str(tmp_path / "status.json"),
                               {"started": time.time()}, [connect.handle])
        events = sorted([(2.0 * k, "status") for k in range(1, 31)]
                        + [(5.0 * k - 0.01, "other") for k in range(1, 13)])
        seen = []
        for t, who in events:
            clock[0] = t
            if who == "other":
                for s in live:
                    snaps[id(s)].read(t)
            else:
                seen.append(status.snapshot(t, time.time()))
    egress = [snap["totals"]["egress_bps"] for snap in seen[2:]]
    want = 8 * sum(rates)
    if not stamped:
        # Over the status interval alone, each sample is off.
        assert max(egress) > 1.4 * want and min(egress) < 0.7 * want, egress
        return
    assert all(abs(e - want) <= 0.05 * want for e in egress), egress
    for snap in seen[2:]:
        for s in snap["sessions"]:
            assert any(abs(s["tx_bps"] - 8 * r) <= 0.05 * 8 * r
                       for r in rates), snap["sessions"]


_KINDS = ((dict, "object"), (list, "array"), (str, "string"), (bool, "bool"),
          (int, "int"), (float, "float"))


def _schema(obj, path="", out=None):
    """{path: sorted non-null JSON types}; list items share one path."""
    out = {} if out is None else out
    kinds = out.setdefault(path, [])
    kind = next((name for t, name in _KINDS if isinstance(obj, t)), None)
    if kind and kind not in kinds:
        kinds.append(kind)
        kinds.sort()
    if isinstance(obj, dict):
        wild = path.rsplit(".", 1)[-1] in _DATA_KEYED
        for k, v in obj.items():
            _schema(v, f"{path}.{'*' if wild else k}", out)
    elif isinstance(obj, list):
        for v in obj:
            _schema(v, f"{path}[]", out)
    return out


def _parent(path):
    return path[:-2] if path.endswith("[]") else path.rsplit(".", 1)[0]


def _under_empty_list(path, schema):
    """`path` lies in list items that `schema` never saw."""
    i = path.find("[]")
    while i != -1:
        if path[:i + 2] not in schema:
            return True
        i = path.find("[]", i + 2)
    return False


@pytest.mark.skipif(not sys.platform.startswith("linux"),
                    reason="the host sampler's fields come from /proc")
@requires_certs
async def test_snapshot_schema_unchanged(relay_tables, tmp_path):
    # Keys, nesting and types as the dashboard reads them; only a count or a
    # bit rate may turn from float to int.
    async with _relay(_PORT + 8, True, 18) as connect:
        pub = await connect()
        PublishedTrack(pub, namespace=_NS, trackname="video",
                       object_size=200, group_size=10, rate=200).attach()
        await pub.publish_namespace(namespace=_NS, wait_response=True)
        sub = await connect()
        await SubscribedTrack(sub, _NS, "video").subscribe(timeout=5)
        status = relay._Status(str(tmp_path / "status.json"),
                               {"started": time.time()}, [connect.handle])
        loop = asyncio.get_running_loop()
        status.snapshot(loop.time(), time.time())
        await asyncio.sleep(0.3)
        snap = status.snapshot(loop.time(), time.time())
    got = {"status": _schema(snap), "platform": _schema(status.platform)}
    if os.environ.get("AIOMOQT_REGEN_SCHEMA"):
        with open(_SCHEMA, "w") as f:
            json.dump(got, f, indent=1, sort_keys=True)
    with open(_SCHEMA) as f:
        want = json.load(f)
    for doc in want:
        old, new = want[doc], got[doc]
        # Host-dependent lists (disks, interfaces) may be empty on either side.
        for a, b in ((old, new), (new, old)):
            for path in a:
                if path and _parent(path) in b and b[_parent(path)] \
                        and not _under_empty_list(path, b):
                    assert path in b, f"{doc}{path}"
        for path in set(old) & set(new):
            o, n = old[path], new[path]
            if o and n and o != n:
                widened = set(n) - set(o) == {"int"} or set(o) - set(n) == {"float"}
                assert widened and path.rstrip("[]").endswith(_INT_OK), (doc, path, o, n)
    for doc, obj in (("status", snap), ("platform", status.platform)):
        _assert_rounded(obj, doc)


_INT_OK = ("bps", "Bps", "subscribers", "subscriptions", "tracks", "sessions")


def _assert_rounded(obj, path):
    """Bit rates are ints and milliseconds have at most 2 decimals."""
    items = (obj.items() if isinstance(obj, dict)
             else enumerate(obj) if isinstance(obj, list) else ())
    for k, v in items:
        key = path if isinstance(k, int) else f"{path}.{k}"
        if isinstance(v, (dict, list)):
            _assert_rounded(v, key)
        elif isinstance(v, float):
            assert not key.endswith(("bps", "Bps")), key
            if "_ms" in key:
                assert v == round(v, 2), (key, v)


def test_loop_lag_summary_is_rounded():
    lag = relay_status.LoopLag()
    lag.samples.extend([0.0012345, 0.0098765])
    assert lag.summary() == {"p50": 1.23, "p99": 9.88, "max": 9.88}


# -- analytics load guard -----------------------------------------------

_MARKS = {"loop_lag": (50.0, 20.0), "main_cpu": (0.85, 0.70),
          "host_cpu": (0.90, 0.75), "send_late": (5.0, 2.0),
          "dropped": (0.01, 0.002), "shed": (0.01, 0.002),
          "stalled": (0.05, 0.01)}


@pytest.fixture
def guard(monkeypatch, caplog):
    """A guard on a fake LoopLag and clock, with these thresholds, its
    other inputs as set in `values`, and run(ms, seconds): ticks 1 s
    apart, each after a second of `ms` lag samples, returning the (time,
    level) of each step."""
    for name, value in (("ANALYTICS_RECOVER_S", 30.0),
                        ("ANALYTICS_STEP_S", 5.0),
                        ("ANALYTICS_WINDOW_S", 5.0)):
        monkeypatch.setattr(relay, name, value)
    monkeypatch.setattr(relay, "ANALYTICS_MARKS", _MARKS)
    lag = SimpleNamespace(interval=0.1, samples=deque(maxlen=600))
    clock = SimpleNamespace(t=0.0)
    levels = []
    values = {}
    g = relay._AnalyticsGuard(lag, levels.append, lambda: clock.t,
                              inputs=lambda: dict(values))
    g.values = values

    def run(ms, seconds):
        steps = []
        for _ in range(seconds):
            clock.t += 1
            lag.samples.extend([ms / 1000] * 10)
            n = len(levels)
            g.tick()
            steps += [(clock.t, level) for level in levels[n:]]
        return steps
    g.run_for = run
    # A tool run in-process earlier may have left aiomoqt at WARNING.
    level = relay.logger.level
    relay.logger.setLevel(logging.INFO)
    relay.logger.addHandler(caplog.handler)
    try:
        yield g
    finally:
        relay.logger.removeHandler(caplog.handler)
        relay.logger.setLevel(level)


def _level_lines(caplog):
    return [r for r in caplog.records
            if r.getMessage().startswith("relay: analytics level")]


def test_the_guard_steps_down_once_per_step_time(guard, caplog):
    # Nothing before a window of samples is in.
    assert guard.run_for(80, 4) == []
    assert guard.run_for(80, 16) == [(5, 1), (10, 2), (15, 3)]
    assert guard.run_for(80, 20) == [] and guard.level == 3
    lines = _level_lines(caplog)
    assert [r.getMessage() for r in lines] == [
        f"relay: analytics level {n}, loop lag p99 80 ms" for n in (1, 2, 3)]
    assert {r.levelno for r in lines} == {logging.INFO}


def test_the_guard_holds_between_the_thresholds(guard, caplog):
    guard.run_for(80, 5)
    assert guard.run_for(30, 120) == [] and guard.level == 1
    assert len(_level_lines(caplog)) == 1


def test_the_guard_steps_back_after_each_low_spell(guard, caplog):
    guard.run_for(80, 15)
    # The window is all low from t=20; each step back takes 30 s more.
    assert guard.run_for(5, 100) == [(50, 2), (80, 1), (110, 0)]
    assert len(_level_lines(caplog)) == 6
    assert _level_lines(caplog)[-1].getMessage() == (
        "relay: analytics level 0, loop lag p99 5 ms")


def test_lag_over_the_low_mark_starts_the_spell_again(guard):
    guard.run_for(80, 5)
    # Low in the window from t=10, until 25 ms at t=30.
    assert guard.run_for(5, 24) == []
    assert guard.run_for(25, 1) == []
    # Out of the window at t=35: back 30 s later.
    assert guard.run_for(5, 34) == []
    assert guard.run_for(5, 1) == [(65, 0)]


# Per input: a value over its high mark, between its marks, under its low.
_OVER = {"main_cpu": 0.95, "host_cpu": 0.97, "send_late": 8.0,
         "dropped": 0.03, "shed": 0.02, "stalled": 0.1}
_BETWEEN = {"main_cpu": 0.8, "host_cpu": 0.8, "send_late": 3.0,
            "dropped": 0.005, "shed": 0.005, "stalled": 0.03}
_UNDER = {"main_cpu": 0.3, "host_cpu": 0.4, "send_late": 0.5,
          "dropped": 0.0, "shed": 0.001, "stalled": 0.0}
_SHOWN = {"main_cpu": "main thread CPU 95%", "host_cpu": "host CPU 97%",
          "send_late": "send late 8.0 ms", "dropped": "objects dropped 3.0%",
          "shed": "bytes shed 2.0%", "stalled": "subscriptions stalled 10.0%"}


@pytest.mark.parametrize("name", list(_OVER))
def test_each_input_alone_steps_the_guard_down_and_back(guard, caplog, name):
    guard.values[name] = _OVER[name]
    assert guard.run_for(5, 10) == [(5, 1), (10, 2)]
    assert guard.trips == [name]
    assert [r.getMessage() for r in _level_lines(caplog)] == [
        f"relay: analytics level {n}, {_SHOWN[name]}" for n in (1, 2)]
    guard.values[name] = _BETWEEN[name]
    assert guard.run_for(5, 60) == [] and guard.trips == []
    guard.values[name] = _UNDER[name]
    assert guard.run_for(5, 61) == [(101, 1), (131, 0)]
    back = _level_lines(caplog)[-1].getMessage()
    assert back.startswith("relay: analytics level 0, loop lag p99 5 ms, ")
    assert back.count(", ") == 2, back


def test_one_input_recovering_holds_while_another_is_not_low(guard):
    guard.values.update(host_cpu=0.97, send_late=0.5)
    assert guard.run_for(5, 5) == [(5, 1)]
    guard.values.update(host_cpu=0.4, send_late=3.0)
    assert guard.run_for(5, 120) == [] and guard.level == 1
    # Over its own high mark, the other steps it down further.
    guard.values["send_late"] = 6.0
    assert guard.run_for(5, 1) == [(126, 2)]
    guard.values["send_late"] = 0.5
    assert guard.run_for(5, 61) == [(157, 1), (187, 0)]


def test_the_line_names_each_input_over_its_mark(guard, caplog):
    guard.values.update(main_cpu=0.95, host_cpu=0.8, send_late=8.0)
    assert guard.run_for(80, 5) == [(5, 1)]
    assert guard.trips == ["loop_lag", "main_cpu", "send_late"]
    assert _level_lines(caplog)[-1].getMessage() == (
        "relay: analytics level 1, loop lag p99 80 ms, main thread CPU 95%, "
        "send late 8.0 ms")


def test_unknown_inputs_count_as_healthy(guard):
    guard.values.update(dict.fromkeys(_OVER))
    assert guard.run_for(5, 30) == []
    assert guard.run_for(80, 1) == [(31, 1)] and guard.trips == ["loop_lag"]
    # The lag window is all low from t=36.
    assert guard.run_for(5, 40) == [(66, 0)]


def test_a_ratio_window_is_growth_over_its_last_points():
    w = relay_status.RatioWindow(3)
    w.add(0, 0)
    assert w.ratio() is None
    w.add(1, 10)
    assert w.ratio() == 0.1
    w.add(1, 10)
    w.add(5, 20)
    assert w.ratio() == 0.4
    w.add(5, 20)
    w.add(5, 20)
    assert w.ratio() is None


def test_relay_health_reads_each_input(monkeypatch):
    monkeypatch.setattr(relay, "ANALYTICS_WINDOW_S", 2.0)
    t = SimpleNamespace(wall=0.0, cpu=0.0)
    host = [(0, 0)]
    late = [(100, 0)]
    delivery = [(None,) * 5]

    def sample():
        sent, dropped, delivered, shed, stalled = delivery[0]
        return SimpleNamespace(health=HealthRec(
            t=t.wall, thread_cpu=t.cpu, host_busy=host[0][0],
            host_total=host[0][1], late_checks=late[0][0],
            late_us=late[0][1], objects_sent=sent, objects_dropped=dropped,
            bytes_delivered=delivered, bytes_shed=shed, stalled=stalled))
    health = relay._RelayHealth(sample)
    names = ("main_cpu", "host_cpu", "send_late", "dropped", "shed",
             "stalled")
    assert health() == dict.fromkeys(names)
    t.wall, t.cpu = 1.0, 0.5
    host[0] = (80, 100)
    late[0] = (300, 1_200_000)
    assert health() == dict(zip(names, (0.5, 0.8, 6.0, None, None, None)))
    # Delivery once the sample has it.
    host[0] = (90, 200)
    delivery[0] = (990, 10, 9900, 100, 0.25)
    t.wall, t.cpu = 2.0, 0.75
    assert health() == dict(zip(names, (0.375, 0.45, 6.0, None, None, 0.25)))
    delivery[0] = (1980, 20, 19800, 200, 0.0)
    assert health() == dict(zip(names, (0.25, 0.1, None, 0.01, 0.01, 0.0)))


def test_relay_health_leaves_the_status_lateness_alone(monkeypatch,
                                                         tmp_path):
    rows = [{"loop_late_checks": 100, "loop_late_us": 200_000}]
    monkeypatch.setattr(relay, "transport_counters", lambda handles: rows)
    status = relay._Status(str(tmp_path / "status.json"), {"started": 0}, [])
    health = relay._RelayHealth()
    assert status._send_late_ms() == 2.0
    health()
    rows[0] = {"loop_late_checks": 300, "loop_late_us": 1_400_000}
    health()
    assert status._send_late_ms() == 6.0
    assert health.send_late.ratio() == 6.0


@requires_certs
async def test_the_status_pass_totals_drops_and_stalls(relay_tables,
                                                       tmp_path):
    async with _relay(free_udp_port(), True, 22) as connect:
        pub = await connect()
        PublishedTrack(pub, namespace=_NS, trackname="video",
                       object_size=200, group_size=10, rate=200).attach()
        await pub.publish_namespace(namespace=_NS, wait_response=True)
        sub = await connect()
        await SubscribedTrack(sub, _NS, "video").subscribe(timeout=5)
        status = relay._Status(str(tmp_path / "status.json"),
                               {"started": time.time()}, [connect.handle])
        await _delivery_window(status)
        sent, dropped, delivered, shed, stalled = status.delivery()
        assert sent > 0 and delivered > 0
        assert (dropped, shed, stalled) == (0, 0, 0.0)
        (lane,) = [d.lane for t in relay._tracks.values()
                   for d in t.downstream]
        lane.shed += 3
        lane.expired += 2
        lane._stalled = True
        loop = asyncio.get_running_loop()
        status.snapshot(loop.time(), time.time())
        assert status.delivery()[1] == 5
        assert status.delivery()[4] == 1.0


def test_a_level_reaches_every_analytics_part(monkeypatch):
    from aiomoqt.media.analytics import CLIENT_SETS
    from aiomoqt.session_analytics import SessionAnalytics
    from aiomoqt.tools.relay_client_reports import ClientReports, _Collection
    serves = [SessionAnalytics(), SessionAnalytics()]
    events = SimpleNamespace(level=0)
    reports = ClientReports(SimpleNamespace(client_report=None))
    class Session:
        def __init__(self, asked):
            self.report_request = asked
    accepted, waiting = Session({"reportInterval": 2000}), Session(None)
    for n, s in enumerate((accepted, waiting)):
        reports.sessions[s] = _Collection(n)
    monkeypatch.setattr(relay, "_analytics_serves",
                        [weakref.ref(s) for s in serves])
    monkeypatch.setattr(relay, "_analytics_level", 0)
    monkeypatch.setattr(relay, "_events", events)
    monkeypatch.setattr(relay, "_client_reports", reports)
    monkeypatch.setattr(relay, "_session_analytics", True)
    monkeypatch.setattr(relay, "_session_analytics_interval", 2.0)
    monkeypatch.setattr(relay, "_collect_sets", None)
    for level, interval, forward in ((1, 8000, 1), (2, 8000, 1),
                                     (3, 8000, 0), (0, 2000, 1)):
        relay._set_analytics_level(level)
        assert relay._analytics_level == events.level == level
        for s in serves:
            assert (s.scale, s.floor, s.minimal) == (
                relay.SESSION_REPORTS_AT[level])
        assert accepted.report_request == {
            "metricSets": list(CLIENT_SETS), "reportInterval": interval}
        assert waiting.report_request is None
        assert reports.forward == forward
    assert relay.SESSION_REPORTS_AT[0] == (1.0, 0.0, False)


async def test_status_shares_the_guards_lag_timer_and_shows_the_level(
        relay_tables, monkeypatch, tmp_path):
    monkeypatch.setattr(relay, "STATUS_INTERVAL_S", 0.05)
    monkeypatch.setattr(relay_status, "write_json_atomic",
                        lambda path, obj: None)
    monkeypatch.setattr(relay, "_loop_lag", None)
    monkeypatch.setattr(relay, "_analytics_guard", None)
    monkeypatch.setattr(relay, "_analytics_level", 0)
    monkeypatch.setattr(relay, "_analytics_serves", [])
    background = set(relay._background)
    loop = asyncio.get_running_loop()
    try:
        relay._start_analytics_guard()
        started = set(relay._background) - background
        assert len(started) == 2
        status = relay._Status(str(tmp_path / "status.json"),
                               {"started": time.time()})
        assert status.lag is relay._loop_lag
        runner = asyncio.create_task(status.run())
        await asyncio.sleep(0.3)
        runner.cancel()
        # No second timer.
        assert set(relay._background) - background == started
        assert status.lag.samples
        assert status.snapshot(loop.time(), time.time())[
            "analytics_level"] == 0
        relay._set_analytics_level(2)
        assert status.snapshot(loop.time(), time.time())[
            "analytics_level"] == 2
        assert relay._analytics_guard.trips == []
        relay._analytics_guard.trips = ["host_cpu", "send_late"]
        assert status.snapshot(loop.time(), time.time())[
            "analytics_trips"] == ["host_cpu", "send_late"]
    finally:
        for task in set(relay._background) - background:
            task.cancel()
            relay._background.discard(task)


async def test_platform_written_less_often_than_status(
        relay_tables, monkeypatch, tmp_path):
    monkeypatch.setattr(relay, "STATUS_INTERVAL_S", 0.05)
    monkeypatch.setattr(relay, "PLATFORM_INTERVAL_S", 0.5)
    written = []
    monkeypatch.setattr(relay_status, "write_json_atomic",
                        lambda path, obj: written.append(os.path.basename(path)))
    background = set(relay._background)
    status = relay._Status(str(tmp_path / "status.json"),
                           {"started": time.time()})
    runner = asyncio.create_task(status.run())
    try:
        await asyncio.sleep(0.8)
    finally:
        runner.cancel()
        for task in set(relay._background) - background:
            task.cancel()
            relay._background.discard(task)
    assert written[:2] == ["status.json", "platform.json"]
    assert written.count("platform.json") <= 2
    assert written.count("status.json") >= 6


async def test_a_slow_status_write_does_not_pause_the_loop(
        relay_tables, monkeypatch, tmp_path):
    monkeypatch.setattr(relay, "STATUS_INTERVAL_S", 0.05)
    main = threading.get_ident()
    writers = []

    def slow_write(path, obj):
        writers.append(threading.get_ident())
        time.sleep(0.3)
    monkeypatch.setattr(relay_status, "write_json_atomic", slow_write)
    background = set(relay._background)
    status = relay._Status(str(tmp_path / "status.json"),
                           {"started": time.time()})
    runner = asyncio.create_task(status.run())
    loop = asyncio.get_running_loop()
    late = 0.0
    try:
        for _ in range(40):
            t = loop.time()
            await asyncio.sleep(0.02)
            late = max(late, loop.time() - t - 0.02)
    finally:
        runner.cancel()
        for task in set(relay._background) - background:
            task.cancel()
            relay._background.discard(task)
    assert len(writers) >= 2 and main not in writers, writers
    assert late < 0.1, late


def _tick(status, rows):
    """One status tick carrying these track rows."""
    status.history.add({"t": time.time()})
    status._add_track_history([(None, r) for r in rows])


def _row(tid, subs=1):
    return {"id": tid, "subscribers": subs, "in_bps": 1000, "out_bps": 1000 * subs}


def test_live_tracks_take_history_slots_from_ended_ones(tmp_path):
    # Ended tracks keep their history only while slots are free: a live
    # track takes the slot of the track gone longest.
    status = relay._Status(str(tmp_path / "status.json"), {"started": time.time()})
    cap = relay.TRACK_HISTORY_MAX
    old = [_row(f"old\x1f{i}") for i in range(cap)]
    _tick(status, old)
    _tick(status, old[1:])
    _tick(status, [])
    new = [_row(f"new\x1f{i}", subs=i % 2) for i in range(3)]
    _tick(status, new)
    hist = status.track_history
    assert len(hist) == cap
    assert all(r["id"] in hist for r in new)
    assert "old\x1f0" not in hist
    assert list(hist["new\x1f1"]["subscribers"])[-1] == 1


def test_live_tracks_keep_their_slots(tmp_path):
    status = relay._Status(str(tmp_path / "status.json"), {"started": time.time()})
    cap = relay.TRACK_HISTORY_MAX
    live = [_row(f"live\x1f{i}") for i in range(cap)]
    _tick(status, live)
    _tick(status, live + [_row("late")])
    assert len(status.track_history) == cap
    assert "late" not in status.track_history


def test_subscribed_tracks_take_slots_from_idle_ones(tmp_path):
    # Present tracks without subscribers hold every slot: a subscribed
    # newcomer takes the slot of the one idle longest, an idle one waits.
    status = relay._Status(str(tmp_path / "status.json"), {"started": time.time()})
    cap = relay.TRACK_HISTORY_MAX
    _tick(status, [_row(f"idle\x1f{i}", subs=int(i > 0)) for i in range(cap)])
    idle = [_row(f"idle\x1f{i}", subs=0) for i in range(cap)]
    _tick(status, idle)
    _tick(status, idle + [_row("quiet", subs=0), _row("bench", subs=70)])
    hist = status.track_history
    assert len(hist) == cap
    assert "idle\x1f0" not in hist and "quiet" not in hist
    assert list(hist["bench"]["subscribers"])[-1] == 70


# -- --trace-subscribers and GET /sessions ---------------------------------

class _ThreeGroups(PublishedTrack):
    """Three groups of three objects once `go` is set; the track stays
    open, so the relay keeps its subscribers."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.go = asyncio.Event()

    async def produce(self, out):
        await self.go.wait()
        for group_id in range(3):
            for object_id in range(3):
                await out.write(group_id, object_id, b"x" * 64,
                                group_start=object_id == 0)
        await asyncio.Event().wait()


@requires_certs
@_TRANSPORTS
async def test_trace_subscribers_counts_what_each_subscription_is_sent(
        use_quic, relay_tables, monkeypatch, tmp_path):
    monkeypatch.setattr(relay, "_trace_subscribers", True)
    names = ("video", "audio")
    async with _relay(free_udp_port(), use_quic, 22) as connect:
        pub = await connect()
        tracks = {n: _ThreeGroups(pub, namespace=_NS, trackname=n,
                                  object_size=64, group_size=3, rate=0)
                  for n in names}
        for t in tracks.values():
            t.attach()
        await pub.publish_namespace(namespace=_NS, wait_response=True)
        got = {}
        for i in range(2):
            s = await connect()
            for n in names:
                ok = await s.subscribe(_NS, n, forward=1,
                                       filter_type=FilterType.LATEST_OBJECT,
                                       wait_response=True)
                got[i, n] = 0

                def count(*_, key=(i, n)):
                    got[key] += 1
                s.register_object_handler(ok.track_alias, count)
        for t in tracks.values():
            t.go.set()
        # 3 groups of 3 objects and End of Group on the two closed groups.
        async with asyncio.timeout(10):
            while any(v < 11 for v in got.values()):
                await asyncio.sleep(0.02)
        await asyncio.sleep(0.2)
        report = relay._sessions_report()
        lanes_of = [d for t in relay._tracks.values() for d in t.downstream]
        status = relay._Status(str(tmp_path / "status.json"),
                               {"started": time.time()}, [connect.handle])
        snap = status.snapshot(asyncio.get_running_loop().time(), time.time())
    assert report["trace_subscribers"] is True
    sent = {}
    for row in report["sessions"]:
        for sub in row.get("subscriptions", ()):
            sent.setdefault(sub["track"].split("\x1f")[-1], []).append(
                sub["objects_sent"])
    # Status objects (End of Group) are not counted.
    for n in names:
        assert sorted(sent[n]) == [9, 9], (n, sent, got)
        assert sorted(got[i, n] for i in range(2)) == [11, 11], got
    assert all(type(d.lane.writer) is relay._TracedRelayDelivery
               for d in lanes_of), lanes_of
    listed = {t["name"]: t["subscriber_list"] for t in snap["tracks"]}
    for n in names:
        assert sorted(r["objects_sent"] for r in listed[n]) == [9, 9]
        assert all(r["largest_sent"] == [2, 2] and r["bytes_sent"] == 9 * 64
                   for r in listed[n]), listed[n]


@requires_certs
async def test_untraced_relay_counts_nothing_per_object(relay_tables):
    # Off, a subscription's writer is the plain delivery: nothing extra runs
    # per object.
    assert relay._trace_subscribers is False
    async with _relay(free_udp_port(), True, 22) as connect:
        pub = await connect()
        PublishedTrack(pub, namespace=_NS, trackname="video", object_size=64,
                       group_size=5, rate=200).attach()
        await pub.publish_namespace(namespace=_NS, wait_response=True)
        got = asyncio.Event()
        sub = await connect()
        await sub.subscribe(_NS, "video", forward=1,
                            on_object=lambda *_: got.set(), wait_response=True)
        await asyncio.wait_for(got.wait(), 5)
        lanes = [d.lane for t in relay._tracks.values() for d in t.downstream]
        report = relay._sessions_report()
    assert lanes and all(type(lane.writer) is relay._RelayDelivery
                         for lane in lanes), lanes
    assert report["trace_subscribers"] is False
    assert all("subscriptions" not in row for row in report["sessions"])


def test_send_lateness_is_the_mean_since_the_last_read(tmp_path, monkeypatch):
    status = relay._Status(str(tmp_path / "status.json"), {"started": 0}, [])
    rows = [{"loop_late_checks": 100, "loop_late_us": 200_000}]
    monkeypatch.setattr(relay, "transport_counters", lambda handles: rows)
    assert status._send_late_ms() == 2.0   # 2 ms a pass since the start
    rows[0] = {"loop_late_checks": 300, "loop_late_us": 1_400_000}
    assert status._send_late_ms() == 6.0   # the last interval only
    assert status._send_late_ms() is None  # no pass since


def test_send_lateness_is_null_on_an_aiopquic_without_it(tmp_path, monkeypatch):
    status = relay._Status(str(tmp_path / "status.json"), {"started": 0}, [])
    monkeypatch.setattr(relay, "transport_counters", lambda handles: [
        {"loop_late_checks": None, "loop_late_us": None}])
    assert status._send_late_ms() is None


class _Handle:
    def __init__(self, *counters):
        self.transports = [SimpleNamespace(counters=c) if c is not None
                           else SimpleNamespace() for c in counters]


def test_stream_backlog_sums_transports_and_tolerates_old_aiopquic():
    row = {"sc_alive_total": 7, "rx_event_ring_count_now": 3,
           "rx_overflow_depth_now": 2}
    assert relay.stream_backlog([_Handle(row, dict(row))]) == {
        "unreleased_streams": 7, "rx_backlog": 10}
    assert relay.stream_backlog([_Handle({"loop_callbacks": 1}, None)]) == {
        "unreleased_streams": None, "rx_backlog": None}


def test_lane_budget_warning_carries_the_stream_backlog(monkeypatch, caplog):
    class _Lane:
        track, bytes, tx_bytes, _budget_cut = "t", 2000, 0, False

        def _oldest_born(self):
            return None

        def _set_bound(self):
            pass

    lane = _Lane()
    monkeypatch.setattr(relay, "_lanes", {lane})
    monkeypatch.setattr(relay, "_lanes_over_budget", False)
    monkeypatch.setattr(relay, "CACHE_BUDGET_BYTES", 1000)
    monkeypatch.setattr(relay, "_listeners", [_Handle(
        {"sc_alive_total": 7, "rx_event_ring_count_now": 3,
         "rx_overflow_depth_now": 2})])
    with caplog.at_level(logging.WARNING):
        relay._budget_lanes()
    assert "streams unreleased 7, RX events undrained 5" in caplog.text


# -- GC timing and --stall-trace -------------------------------------------

def test_gc_timer_counts_a_forced_collection():
    timer = relay_status.GcTimer(warn_ms=0)
    try:
        timer.take()
        gc.collect()
        line, long = timer.take()
    finally:
        timer.close()
    assert timer._callback not in gc.callbacks
    assert line["passes"][2] >= 1 and line["max_gen"] is not None
    assert 0 <= line["max_ms"] <= line["total_ms"]
    gen2 = [p for p in long if p[1] == 2]
    assert gen2, long
    assert relay_status.format_gc_pass(*gen2[-1]).startswith("GC gen2 pass ")


@pytest.mark.skipif(not sys.platform.startswith("linux"),
                    reason="the host sampler's fields come from /proc")
def test_status_carries_the_gc_passes_since_the_last_snapshot(
        relay_tables, tmp_path):
    status = relay._Status(str(tmp_path / "status.json"),
                           {"started": time.time()})
    status.snapshot(time.monotonic(), time.time())
    gc.collect()
    snap = status.snapshot(time.monotonic(), time.time())
    line = snap["totals"]["gc"]
    assert line["passes"][2] >= 1 and line["max_ms"] is not None, line
    assert snap["history"]["gc_max_ms"][-1] == line["max_ms"]


def test_status_carries_the_gc_totals(relay_tables, tmp_path):
    status = relay._Status(str(tmp_path / "status.json"),
                           {"started": time.time()})
    gc.collect()
    totals = status.snapshot(time.monotonic(), time.time())["totals"]
    t = totals["gc_totals"]
    assert t["collections"][2] >= 1, t
    assert all(len(t[k]) == 3 for k in ("collections", "collected",
                                         "uncollectable", "pending")), t
    assert t["frozen"] == gc.get_freeze_count()


def test_gc_totals_reads_the_frozen_count_once_a_minute():
    totals = relay_status.GcTotals()
    assert totals.take(100.0)["frozen"] == gc.get_freeze_count()
    keep = [{} for _ in range(1000)]
    gc.freeze()
    try:
        assert totals.take(130.0)["frozen"] < gc.get_freeze_count()
        assert totals.take(160.0)["frozen"] == gc.get_freeze_count()
    finally:
        gc.unfreeze()
    del keep


class _CensusMarker:
    pass


def test_gc_census_counts_tracked_objects_by_type():
    keep = [_CensusMarker() for _ in range(3000)]
    census = relay_status.gc_census(top=60)
    names = dict(census["top"])
    assert names[f"{__name__}._CensusMarker"] >= 3000, census["top"][:5]
    assert len(census["top"]) <= 60
    assert census["tracked"] >= sum(names.values())
    assert len(census["generations"]) == 3
    assert census["frozen"] == gc.get_freeze_count()
    del keep


def _block_the_loop(seconds):
    time.sleep(seconds)


async def test_stall_trace_logs_the_stalled_stack(caplog):
    log = logging.getLogger("stall_trace_test")
    caplog.set_level(logging.WARNING, logger=log.name)
    sampler = relay_status.StallSampler(100, log)
    task = asyncio.create_task(sampler.run())
    try:
        await asyncio.sleep(0.1)
        _block_the_loop(0.4)
        await asyncio.sleep(0.2)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    lines = [r.getMessage() for r in caplog.records if r.name == log.name]
    at = [i for i, m in enumerate(lines) if "_block_the_loop" in m]
    assert len(at) == 1 and lines[at[0]].startswith("loop stalled "), lines
    assert any(m.startswith("loop stall ended after ")
               for m in lines[at[0] + 1:]), lines


def test_stall_trace_is_off_by_default():
    assert relay.parse_args([]).stall_trace == 0
    assert relay.parse_args(["--stall-trace", "150"]).stall_trace == 150
