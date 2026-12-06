"""moq-interop-runner MPEG-TS scenarios: the PCR-paced reader, the
scenario checks and TAP shape, and each scenario through aiomoqt-relay
on a short synthetic fixture, in one process."""
import asyncio
import time

import pytest

from aiomoqt.media.tspacer import PcrTimeline, paced, pcr_of
from aiomoqt.tools import moq_interop_client as client
from aiomoqt.tools import moq_interop_relay as relay

from aiomoqt.tests._certs import CERT, KEY, requires_certs

_BASE_PORT = 24600
_RATE = 1000            # packets per second
_PCR_EVERY = 20
_PSI_EVERY = 100
_RAP_EVERY = 250        # a group every 0.25 s
VIDEO, PMT = 0x100, 0x1000


def _crc(data: bytes) -> bytes:
    crc = 0xFFFFFFFF
    for b in data:
        crc ^= b << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7 if crc & 0x80000000
                   else crc << 1) & 0xFFFFFFFF
    return crc.to_bytes(4, "big")


def _section_packet(pid: int, body: bytes, cc: int) -> bytes:
    pkt = bytes([0x47, 0x40 | pid >> 8, pid & 0xFF, 0x10 | cc, 0]) + body
    return pkt + b"\xff" * (188 - len(pkt))


def _pat(cc, programs=((1, PMT),)) -> bytes:
    loop = b"".join(n.to_bytes(2, "big") + (0xE000 | p).to_bytes(2, "big")
                    for n, p in programs)
    sec = bytes([0x00, 0xB0, 9 + len(loop), 0, 1, 0xC1, 0, 0]) + loop
    return _section_packet(0, sec + _crc(sec), cc)


def _pmt(cc, pid=PMT, program=1, video=VIDEO) -> bytes:
    es = bytes([0x1B, 0xE0 | video >> 8, video & 0xFF, 0xF0, 0])
    sec = (bytes([0x02, 0xB0, 13 + len(es), program >> 8, program & 0xFF,
                  0xC1, 0, 0, 0xE0 | video >> 8, video & 0xFF, 0xF0, 0])
           + es)
    return _section_packet(pid, sec + _crc(sec), cc)


def _pcr_packet(pid, cc, ticks, disc=False) -> bytes:
    base, ext = divmod(ticks, 300)
    pcr = bytes([base >> 25 & 0xFF, base >> 17 & 0xFF, base >> 9 & 0xFF,
                 base >> 1 & 0xFF, (base & 1) << 7 | 0x7E | ext >> 8,
                 ext & 0xFF])
    af = bytes([0x10 | (0x80 if disc else 0)]) + pcr
    pkt = bytes([0x47, pid >> 8, pid & 0xFF, 0x20 | cc, len(af)]) + af
    return pkt + b"\xff" * (188 - len(pkt))


def _video(cc, seq, rap=False) -> bytes:
    if rap:
        pes = b"\x00\x00\x01\xe0\x00\x00\x80\x80\x05" + b"\x21\x00\x01\x00\x01"
        af = b"\x01\x40"
        head = bytes([0x47, 0x40 | VIDEO >> 8, VIDEO & 0xFF, 0x30 | cc]) + af
        body = pes + b"\x00\x00\x00\x01\x65"
    else:
        head = bytes([0x47, VIDEO >> 8, VIDEO & 0xFF, 0x10 | cc])
        body = b""
    fill = seq.to_bytes(4, "big")
    pkt = head + body
    return pkt + (fill * 47)[:188 - len(pkt)]


def _null() -> bytes:
    return bytes([0x47, 0x1F, 0xFF, 0x10]) + b"\xff" * 184


def fixture(seconds=3.0, step_at=None, step=-1000.0) -> bytes:
    """A constant-rate single-program stream: PCR every 20 packets, PAT
    and PMT every 100, a random access point every 250; with `step_at`
    the clock moves by `step` s there, unflagged."""
    cc = {0: 0, PMT: 0, VIDEO: 0}
    out = []
    offset = 0
    for i in range(int(seconds * _RATE)):
        if step_at is not None and i == int(step_at * _RATE):
            offset = int(step * 27_000_000)
        ticks = 600 * 27_000_000 + i * 27_000_000 // _RATE + offset
        k = i % _RAP_EVERY
        if i % _PSI_EVERY == 0:
            out.append(_pat(cc[0]))
            cc[0] = (cc[0] + 1) & 15
        elif i % _PSI_EVERY == 1:
            out.append(_pmt(cc[PMT]))
            cc[PMT] = (cc[PMT] + 1) & 15
        elif i % _PCR_EVERY == 2:
            out.append(_pcr_packet(VIDEO, cc[VIDEO], ticks))
        elif i % 7 == 6 and k != 3:
            out.append(_null())
        else:
            out.append(_video(cc[VIDEO], i, rap=(k == 3)))
            cc[VIDEO] = (cc[VIDEO] + 1) & 15
    return b"".join(out)


# -- PCR timeline ----------------------------------------------------------

def test_timeline_places_packets_on_the_pcr_clock():
    data = fixture(2.0)
    tl = PcrTimeline(data)
    assert tl.pcr_pid == VIDEO
    assert tl.steps == []
    # The first PCR, packet 2, is 0.
    assert tl.seconds(1) == 0.0
    assert abs(tl.seconds(1002) - 1.0) < 1e-9
    assert abs(tl.seconds(1012) - 1.01) < 1e-9
    assert abs(tl.duration - 1.997) < 1e-9
    assert tl.index_at(1.5) == 1502
    chunks = list(tl.chunks())
    assert b"".join(c for _, c in chunks) == data
    assert [s for s, _ in chunks] == sorted(s for s, _ in chunks)
    assert b"".join(c for _, c in tl.chunks(start=700)) == data[700 * 188:]


@pytest.mark.parametrize("step", [-1000.0, 16844.5])
def test_timeline_bridges_an_unflagged_clock_step(step):
    data = fixture(2.0, step_at=1.0, step=step)
    tl = PcrTimeline(data)
    assert len(tl.steps) == 1 and 1000 <= tl.steps[0] < 1000 + _PCR_EVERY
    assert abs(tl.duration - 1.997) < 1e-6
    assert b"".join(c for _, c in tl.chunks()) == data


def test_timeline_unwraps_the_pcr():
    wrap = (1 << 33) * 300
    pkts = [_pcr_packet(VIDEO, 0, (wrap - 27_000_000 + i * 270_000) % wrap)
            for i in range(200)]
    tl = PcrTimeline(b"".join(pkts), pcr_pid=VIDEO)
    assert tl.steps == []
    assert abs(tl.duration - 1.99) < 1e-6


def test_timeline_takes_the_first_programs_pcr_pid():
    other = _pcr_packet(0x300, 0, 5 * 27_000_000)
    data = (_pat(0, ((1, PMT), (3, 0x1300))) + other + _pmt(0)
            + _pcr_packet(VIDEO, 0, 27_000_000))
    assert PcrTimeline(data).pcr_pid == VIDEO
    assert pcr_of(other, 0) == 5 * 27_000_000


async def test_paced_releases_each_run_at_its_time():
    tl = PcrTimeline(fixture(0.3))
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    got, late = bytearray(), []
    async for chunk in paced(tl, t0):
        got += chunk
        n = len(got) // 188 - 1
        late.append(loop.time() - (t0 + tl.seconds(n)))
    assert bytes(got) == tl.data
    assert min(late) >= -0.001
    assert loop.time() - t0 >= tl.duration - 0.01


async def test_paced_stops_at_until_s():
    tl = PcrTimeline(fixture(1.0))
    got = bytearray()
    async for chunk in paced(tl, asyncio.get_running_loop().time() - 10,
                             until_s=0.5):
        got += chunk
    assert abs(tl.seconds(len(got) // 188 - 1) - 0.5) <= 0.021


# -- checks and TAP ------------------------------------------------------

def test_join_point_bounds():
    assert client.ts_join_point(8, 8, 8)[1] is True
    assert client.ts_join_point(9, 8, 8)[1] is True
    assert client.ts_join_point(10, 8, 8)[1] is False
    assert client.ts_join_point(7, 8, 8)[1] is False
    assert client.ts_join_point(None, 8, 8)[1] is False


def test_recovery_bound():
    assert client.ts_recovery(5000)[1] is True
    assert client.ts_recovery(5001)[1] is False
    assert client.ts_recovery(None)[1] is False


_CHECKER_OUT = """TAP version 14
1..3
ok 1 - catalog # SKIP MPEG-TS has no description track of its own
ok 2 - byte-identical (the fixture's last 9 non-null packets, from packet 0)
not ok 3 - group-starts (group 0 starts at received packet 0, not at x (y))
# media_format: mpeg-ts
# first_group: 0
# ts_decoded_frames: video 500, audio 939
# message: group-starts: oops
"""


def test_checker_output_is_parsed():
    checks, diag = client.ts_parse_checker(_CHECKER_OUT, 1)
    assert checks == [
        ("catalog", None, "MPEG-TS has no description track of its own"),
        ("byte-identical", True,
         "the fixture's last 9 non-null packets, from packet 0"),
        ("group-starts", False,
         "group 0 starts at received packet 0, not at x (y)"),
    ]
    assert diag["first_group"] == 0
    assert diag["ts_decoded_frames"] == "video 500, audio 939"


def test_a_checker_that_fails_without_a_failing_check_fails():
    checks, _ = client.ts_parse_checker("Bail out! tsp not found\n", 2)
    assert checks == [("checker", False, "exit 2: Bail out! tsp not found")]


def _log(data: bytes, per=7, group_every=None):
    """An object log for `data` cut `per` packets to an object."""
    log, g, o = [], 0, 0
    for i in range(0, len(data), per * 188):
        n = min(per * 188, len(data) - i)
        log.append((g, o, n))
        o += 1
        if group_every and o == group_every:
            g, o = g + 1, 0
    return log


def test_own_checks_accept_a_tail_without_nulls():
    data = fixture(1.0)
    pkts = [data[i:i + 188] for i in range(0, len(data), 188)]
    rx = b"".join(p for p in pkts[300:] if p[1:3] != b"\x1f\xff")
    checks = client.ts_own_checks(data, rx, _log(rx), "late")
    assert all(ok for _, ok, _ in checks), checks


def test_own_checks_fail_a_dropped_packet():
    data = fixture(1.0)
    rx = data[:188 * 500] + data[188 * 502:]
    checks = dict((n, ok) for n, ok, _ in
                  client.ts_own_checks(data, rx, _log(rx), ""))
    assert checks["byte-identical"] is False


def test_own_checks_accept_one_restart_gap_only_in_restart_mode():
    data = fixture(1.0)
    rx = data[:188 * 300] + data[188 * 600:]
    log = _log(data[:188 * 300], group_every=10) + [
        (g + 9, o, n) for g, o, n in _log(data[188 * 600:], group_every=10)]
    assert dict((n, ok) for n, ok, _ in client.ts_own_checks(
        data, rx, log, ""))["byte-identical"] is False
    checks = client.ts_own_checks(data, rx, log, "restart")
    assert all(ok for _, ok, _ in checks), checks


@pytest.mark.parametrize("log, why", [
    ([(0, 0, 188), (0, 0, 188)], "twice"),
    ([(0, 0, 188), (2, 0, 188)], "missing"),
    ([(0, 0, 188), (0, 2, 188)], "out of order"),
    ([(1, 0, 188), (0, 0, 188)], "out of order"),
])
def test_ordering_faults(log, why):
    name, ok, detail = client.ts_ordering(log, 188 * len(log))
    assert ok is False and why in detail, detail


def test_ordering_counts_bytes():
    assert client.ts_ordering([(0, 0, 188)], 376)[1] is False


def test_tap_subtests_precede_the_test_point():
    rep = client.TAPReporter()
    rep.add(client.TestResult(
        name="ts-late-subscriber", passed=False, message="join-point: x",
        subtests=[("catalog", None, "no catalog"),
                  ("byte-identical", True, "tail"),
                  ("join-point", False, "first group 11")],
        diag={"media_format": "mpeg-ts", "join_group": 8,
              "subscription_ends": ["finished"]}))
    lines = rep.report().splitlines()
    i = lines.index("# Subtest: ts-late-subscriber")
    assert lines[i:i + 6] == [
        "# Subtest: ts-late-subscriber",
        "    1..3",
        "    ok 1 - catalog # SKIP no catalog",
        "    ok 2 - byte-identical (tail)",
        "    not ok 3 - join-point (first group 11)",
        "not ok 1 - ts-late-subscriber",
    ]
    assert '  media_format: "mpeg-ts"' in lines
    assert "  join_group: 8" in lines
    assert '  subscription_ends: ["finished"]' in lines


def test_scenarios_are_dispatched_and_listed():
    for name in client.TS_TESTS:
        assert name in client.TEST_FUNCTIONS
        assert name not in client.STANDARD_TESTS


async def test_a_missing_fixture_is_skipped(tmp_path, monkeypatch):
    monkeypatch.setenv("MEDIA_FIXTURE_DIR", str(tmp_path))
    r = await client.test_ts("ts-carriage-integrity", "localhost", 1, "/",
                             True, True, False)
    assert r.skipped and r.passed and "not found" in r.skip_reason


# -- through the relay ---------------------------------------------------

async def _scenario(name, port, draft, use_quic, tmp_path, monkeypatch,
                    seconds=3.0):
    data = fixture(seconds)
    for f in ("fixture.ts", "fixture-step.ts", "fixture-mpts.ts"):
        (tmp_path / f).write_bytes(data)
    monkeypatch.setenv("MEDIA_FIXTURE_DIR", str(tmp_path))
    monkeypatch.setenv("MEDIA_TS_CHECKER", str(tmp_path / "absent.py"))
    monkeypatch.setenv("MEDIA_OUT_DIR", str(tmp_path / "out"))
    monkeypatch.setattr(client, "_TS_DRAFTS", draft)
    relay._announced.clear()
    relay._tracks.clear()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    try:
        return await client.test_ts(name, "localhost", port, "/", use_quic,
                                    True, False), data
    finally:
        handle.close()
        relay._announced.clear()
        relay._tracks.clear()


@requires_certs
@pytest.mark.parametrize("draft, use_quic", [(22, True), (18, False)],
                         ids=["d22-quic", "d18-wt"])
async def test_carriage_through_the_relay(draft, use_quic, tmp_path,
                                          monkeypatch):
    port = _BASE_PORT + (0 if use_quic else 1)
    r, data = await _scenario("ts-carriage-integrity", port, draft, use_quic,
                              tmp_path, monkeypatch)
    # No check-ts.py: this client's checks pass, the scenario is SKIP.
    assert r.skipped and "only this client's checks ran" in r.skip_reason
    assert [ok for _, ok, _ in r.subtests] == [True] * 4, r.subtests
    assert r.diag["track_end"] == "finished"
    assert r.sessions["publisher"]["moqt_version"] == f"moqt-{draft}"
    out = tmp_path / "out" / "ts-carriage-integrity"
    received = (out / "received.ts").read_bytes()
    # Everything from the first group's PSI on, byte for byte.
    assert data.endswith(received) and len(received) > len(data) * 0.95
    assert ((out / "catalog-expected.json").read_bytes()
            == (out / "catalog-received.json").read_bytes())
    sizes = sum(int(line.split()[2]) for line in
                (out / "objects.txt").read_text().splitlines())
    assert sizes == len(received)


@requires_certs
async def test_late_subscriber_joins_at_the_open_or_next_group(
        tmp_path, monkeypatch):
    monkeypatch.setattr(client, "_TS_JOIN_S", 1.1)
    r, data = await _scenario("ts-late-subscriber", _BASE_PORT + 2, 22, True,
                              tmp_path, monkeypatch)
    assert r.skipped, r.message
    checks = {n: (ok, d) for n, ok, d in r.subtests}
    assert checks["join-point"][0] is True, checks["join-point"]
    assert checks["byte-identical"][0] is True
    # Joined late, past the start; how far the sleep overshoots is the host's.
    assert r.diag["join_offset_ms"] >= 1100 and r.diag["join_group"] >= 4, r.diag


@requires_certs
async def test_publisher_restart_recovers(tmp_path, monkeypatch):
    monkeypatch.setattr(client, "_TS_RESTART_AT_S", 1.0)
    monkeypatch.setattr(client, "_TS_REDIAL_S", 1.5)
    started = time.monotonic()
    r, data = await _scenario("ts-publisher-restart", _BASE_PORT + 3, 22,
                              True, tmp_path, monkeypatch)
    assert r.skipped, r.message
    checks = {n: (ok, d) for n, ok, d in r.subtests}
    assert checks["byte-identical"][0] is True, checks["byte-identical"]
    assert checks["recovery"][0] is True, checks["recovery"]
    assert checks["ordering"][0] is True, checks["ordering"]
    assert "publisher_restart" in r.sessions
    assert time.monotonic() - started < 10
