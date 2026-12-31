"""aiomoqt-relay telemetry sampler: the records of one walk against the
relay's state, rates and shares between consecutive samples, slicing, and
the outputs built from a live sample against those read at once."""
import asyncio
import contextlib
import gc
import time
from types import SimpleNamespace

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.track import PublishedTrack, SubscribedTrack
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.tools import relay_sampler, relay_status
from aiomoqt.tools.relay_sampler import RelaySampler

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._procs import free_udp_port
from aiomoqt.tests.test_relay_status import _clear_relay
from aiomoqt.tests.test_session_uid import _fake_session, _lane, _track

_NS = "sample/live"
_TRANSPORTS = pytest.mark.parametrize("use_quic", [True, False],
                                      ids=["quic", "wt"])


@pytest.fixture
def tables():
    _clear_relay()
    yield
    _clear_relay()


async def _until(cond, timeout=6.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not cond():
        assert loop.time() < deadline, "timed out"
        await asyncio.sleep(0.02)


def _lanes_up():
    downs = [d for t in relay._tracks.values() for d in t.downstream]
    return (len(relay._tracks) == 2 and len(downs) == 4
            and all(d.lane is not None and d.lane.done for d in downs))


@contextlib.asynccontextmanager
async def _two_tracks(use_quic, follow=False):
    """A relay in this process, a publisher of video and audio, and viewers
    of both, of video and of audio; with `follow`, the viewer of both and
    the publisher follow their `.session/analytics`."""
    port = free_udp_port()
    server = relay._build_server("127.0.0.1", port, CERT, KEY,
                                 use_quic=use_quic, draft=22)
    handle = await server.serve()
    try:
        async with contextlib.AsyncExitStack() as stack:
            async def connect():
                client = MOQTClient("127.0.0.1", port, path="/",
                                    use_quic=use_quic, verify_tls=False,
                                    supported_drafts=22)
                s = await stack.enter_async_context(client.connect())
                await s.client_session_init()
                return s
            pub = await connect()
            for name in ("video", "audio"):
                PublishedTrack(pub, namespace=_NS, trackname=name,
                               object_size=200, group_size=10,
                               rate=100).attach()
            await pub.publish_namespace(namespace=_NS, wait_response=True)
            both, video, audio = (await connect(), await connect(),
                                  await connect())
            for s, names in ((both, ("video", "audio")), (video, ("video",)),
                             (audio, ("audio",))):
                for name in names:
                    await SubscribedTrack(s, _NS, name).subscribe(timeout=5)
            if follow:
                for s in (both, pub):
                    await SubscribedTrack(s, ".session", "analytics"
                                          ).subscribe(timeout=5)
            await _until(_lanes_up)

            def end_of(viewer):
                return next(s for s in server._live
                            if s.session_uid == viewer.session_uid)
            yield SimpleNamespace(pub=pub, viewers=(both, video, audio),
                                  handle=handle, end_of=end_of)
    finally:
        handle.close()


@requires_certs
@_TRANSPORTS
async def test_a_sample_holds_the_relay_state(use_quic, tables):
    async with _two_tracks(use_quic) as r:
        s = RelaySampler(relay).take()
        # Read with no turn of the loop since the sample.
        listed = [rec for rec in s.sessions.values() if rec.listed]
        assert sorted(rec.n for rec in listed) == sorted(
            i["id"] for i in relay._sessions.values())
        assert {rec.transport for rec in listed} == {
            "quic" if use_quic else "wt"}
        assert {rec.uid for rec in listed} == {
            v.session_uid for v in (r.pub, *r.viewers)}
        owner = relay._track_owner(next(iter(relay._tracks.values())))
        assert set(s.tracks) == set(relay._tracks)
        for key, t in relay._tracks.items():
            rec = s.tracks[key]
            assert rec.ident == id(t) and rec.owner == id(owner)
            assert rec.names[:2] == (_NS, key[1].decode())
            assert (rec.bytes_in, rec.bytes_out, rec.objects_in,
                    rec.objects_out, rec.groups_in, rec.drops) == (
                t._bytes_in, t._bytes_out, t._objects_in, t._objects_out,
                t._groups_in, t._drops)
            assert rec.subscribers == rec.forwarding == len(t.downstream)
            downs = s.subs[rec.first:rec.first + rec.subscribers]
            assert [(d.sid, d.request_id) for d in downs] == [
                (id(d.session), d.request_id) for d in t.downstream]
            for got, d in zip(downs, t.downstream):
                lane = d.lane
                assert (got.objects, got.bytes, got.tx_bytes, got.shed,
                        got.expired, got.stalls) == (
                    lane.objects, lane.bytes, lane.tx_bytes, lane.shed,
                    lane.expired, lane.stalls)
                assert (got.sent_objects, got.sent_bytes) == t.sent(d)
                assert got.queued == relay._queued_payload(lane)
                assert got.n == relay._session_id(d.session)
                assert s.index[(got.sid, got.request_id)] is got
        # The viewer of both tracks holds two downstreams.
        assert sorted(s.held.values()) == [1, 1, 2]
        (space,) = s.spaces
        assert (space.text, space.holders) == (_NS, (id(owner),))
        # A first sample's totals are the tracks' counts.
        assert s.health.objects_sent == sum(
            t._objects_out for t in relay._tracks.values())
        assert s.health.stalled == 0.0


@requires_certs
@_TRANSPORTS
async def test_rates_and_shares_come_from_consecutive_samples(
        use_quic, tables, tmp_path):
    async with _two_tracks(use_quic) as r:
        sampler = RelaySampler(relay)
        status = relay._Status(str(tmp_path / "status.json"),
                               {"started": time.time()}, [r.handle])
        first = sampler.take()
        assert status.snapshot(first.t, first.wall, first)["totals"][
            "ingress_bps"] is None
        await asyncio.sleep(0.3)
        second = sampler.take()
        snap = status.snapshot(second.t, second.wall, second)
    dt = second.t - first.t
    rows = {row["name"]: row for row in snap["tracks"]}
    for key, now in second.tracks.items():
        was, row = first.tracks[key], rows[key[1].decode()]
        assert row["in_bps"] == round((now.bytes_in - was.bytes_in) * 8 / dt)
        assert row["out_bps"] == round(
            (now.bytes_out - was.bytes_out) * 8 / dt)
        assert row["objects_per_s"] == round(
            (now.objects_in - was.objects_in) / dt, 1)
        assert row["in_bps"] > 0
    h0, h1 = first.health, second.health
    assert h1.main_cpu == pytest.approx(
        (h1.thread_cpu - h0.thread_cpu) / (h1.t - h0.t))
    assert h1.objects_sent - h0.objects_sent == sum(
        second.tracks[k].objects_out - first.tracks[k].objects_out
        for k in second.tracks) > 0
    assert h1.dropped_share == 0.0


@requires_certs
@_TRANSPORTS
async def test_outputs_from_the_live_sample_match_a_read_at_once(
        use_quic, tables, tmp_path, monkeypatch):
    """status.json, sessions.json, the report members and relay-wide sets
    and the `.session/analytics` subscription sets: the same from a
    sample as read at once from the same state, the report members from
    the sample with its time."""
    monkeypatch.setattr(relay, "_session_analytics", True)
    monkeypatch.setattr(relay, "_session_analytics_sets", "full")
    async with _two_tracks(use_quic, follow=True) as r:
        await _until(lambda: r.end_of(r.viewers[0])._analytics_track.sent)
        ends = [r.end_of(v) for v in r.viewers]
        pub = r.end_of(r.pub)

        def untimed(members, stamps):
            for m in members:
                if "timestamp" in m:
                    stamps.add(m.pop("timestamp"))
            return members

        async def outputs():
            out = {"sets": [], "members": [], "inbound": []}
            stamps = set()
            for end in (*ends, pub):
                n = relay._analytics_session_number(end)
                out["sets"].append(relay._session_view_sets(end, n, 5))
            for end in ends:
                for d in list(end._prio_holders):
                    if d.__class__ is relay._Downstream:
                        out["members"].append(untimed(relay._report_members(
                            end, d.request_id, d.key, True, None)[1:],
                            stamps))
            for key, t in relay._tracks.items():
                rid = relay._upstream_request(t)[1]
                sub, *members = relay._report_members(pub, rid, key, False,
                                                      None)
                out["inbound"].append((sub, *untimed(members, stamps)))

            async def turn():
                pass
            members, sets = await relay._RelaySets()(5, {}, turn, {})
            for k in ("totalCpuTime", "residentMemory"):
                members.pop(k)
            out["relay"] = (members, sets)
            out["rows"] = await relay._session_rows()
            snap = relay._Status(str(tmp_path / "status.json"),
                                 {"started": 0.0}, [r.handle]).snapshot(
                0.0, 0.0)
            out["status"] = {k: snap[k] for k in ("tracks", "sessions",
                                                  "namespaces")}
            out["totals"] = {k: v for k, v in snap["totals"].items()
                             if k not in ("loop_lag_ms", "gc", "gc_totals",
                                          "send_late_ms")}
            return out, stamps
        sample = relay._relay_sampler().take()
        assert sample.by_session[id(ends[0])]
        monkeypatch.setattr(relay, "_live_sample", lambda: sample)
        real_take = relay._relay_sampler().take
        monkeypatch.setattr(relay._relay_sampler(), "take",
                            lambda *a, **kw: sample)
        from_sample, sampled = await outputs()
        monkeypatch.setattr(relay, "_live_sample", lambda: None)
        monkeypatch.setattr(relay._relay_sampler(), "take", real_take)
        read, read_at = await outputs()
    assert from_sample["sets"][0] and from_sample["members"]
    # The publisher's: the relay's own subscriptions, from the sample.
    assert sample.fed[id(pub)]
    assert {s["type"] for s in from_sample["sets"][-1]} == {
        "inbound-track", "subscription"}
    assert sampled == {int(sample.wall * 1000)} and not read_at
    for k in read:
        assert from_sample[k] == read[k], k


@requires_certs
async def test_the_status_loop_drives_the_sampler(tables, tmp_path,
                                                  monkeypatch):
    monkeypatch.setattr(relay, "STATUS_INTERVAL_S", 0.05)
    written = []
    monkeypatch.setattr(relay_status, "write_json_atomic",
                        lambda path, obj: written.append(obj))
    background = set(relay._background)
    async with _two_tracks(True) as r:
        status = relay._Status(str(tmp_path / "status.json"),
                               {"started": time.time()}, [r.handle])
        sampler = relay._relay_sampler()
        assert relay._live_sample() is None
        runner = asyncio.create_task(status.run())
        try:
            await _until(lambda: relay._live_sample() is not None)
            seq = sampler.latest.seq
            await _until(lambda: sampler.latest.seq >= seq + 3)
        finally:
            runner.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await runner
            for task in set(relay._background) - background:
                task.cancel()
                relay._background.discard(task)
        assert relay._live_sample() is None
    statuses = [w for w in written if "totals" in w]
    assert len(statuses) >= 3
    assert statuses[-1]["totals"]["subscriptions"] == 4
    assert statuses[-1]["totals"]["media_in_bps"] > 0


@pytest.fixture
def fake_tables(monkeypatch):
    """Empty relay tables; returns add(number, session)."""
    monkeypatch.setattr(relay, "_sessions", {})
    monkeypatch.setattr(relay, "_tracks", {})
    monkeypatch.setattr(relay, "_announced", {})

    def add(number, session):
        relay._sessions[id(session)] = {
            "session": session, "since": 100.0 + number, "id": number,
            "addr": None, "ns": set()}
        return session
    return add


async def test_a_tick_lets_the_loop_in_and_takes_the_same_records(
        fake_tables, monkeypatch):
    sessions = [fake_tables(i, _fake_session()) for i in range(500)]
    for k in range(2):
        relay._tracks[((b"live",), b"t%d" % k)] = _track(
            *((s, _lane(objects=k)) for s in sessions))
    monkeypatch.setattr(relay_sampler, "SLICE_S", 0.0)
    turns = 0

    async def count():
        nonlocal turns
        while True:
            turns += 1
            await asyncio.sleep(0)
    counter = asyncio.create_task(count())
    try:
        ticked = await RelaySampler(relay).tick(full=True)
    finally:
        counter.cancel()
    # A step per session and per track, and one per 64 downstreams.
    assert turns >= 500 + 2 + 1000 // 64
    taken = RelaySampler(relay).take()
    assert ticked.subs == taken.subs and ticked.tracks == taken.tracks
    assert list(ticked.sessions.values()) == list(taken.sessions.values())


async def test_the_health_record_reads_each_input(fake_tables, monkeypatch):
    monkeypatch.setattr(relay, "_status", None)
    t = SimpleNamespace(wall=0.0, cpu=0.0)
    host = [(0, 100)]
    monkeypatch.setattr(relay_status, "cpu_jiffies", lambda: host[0])
    rows = [{"loop_late_checks": 100, "loop_late_us": 0}]
    monkeypatch.setattr(relay, "transport_counters", lambda handles: rows)
    sampler = RelaySampler(relay, clock=lambda: t.wall, cpu=lambda: t.cpu)
    viewer = fake_tables(1, _fake_session())
    lane = _lane(stalled=0)
    track = relay._tracks[((b"live",), b"v")] = _track((viewer, lane))
    track._objects_out, track._bytes_out = 100, 10_000
    first = sampler.take(full=False).health
    assert (first.host_busy, first.host_total) == host[0]
    assert (first.late_checks, first.late_us) == (100, 0)
    assert (first.objects_sent, first.bytes_delivered) == (100, 10_000)
    assert first.main_cpu is None and first.stalled == 0.0
    t.wall, t.cpu = 2.0, 1.0
    host[0] = (80, 200)
    rows[0] = {"loop_late_checks": 300, "loop_late_us": 1_200_000}
    track._objects_out, track._bytes_out = 190, 19_000
    track._dropped_done, track._shed_done = 10, 1000
    track._lanes = (_lane(stalled=3),)
    h = sampler.take(full=False).health
    assert (h.main_cpu, h.host_cpu, h.send_late_ms) == (0.5, 0.8, 6.0)
    assert (h.dropped_share, h.shed_share) == (0.1, 0.1)
    assert h.stalled == 1.0
    # Without --status-dir, the guard has every input.
    health = relay._RelayHealth(lambda: sampler.take(full=False))
    t.wall, t.cpu = 4.0, 1.5
    got = health()
    assert got["dropped"] is None and got["stalled"] == 1.0
    t.wall = 5.0
    track._objects_out, track._dropped_done = 280, 20
    got = health()
    assert got["dropped"] == 0.1 and got["main_cpu"] == 0.0


async def test_a_track_gone_from_the_table_is_read_while_it_lives(
        fake_tables, monkeypatch):
    monkeypatch.setattr(relay, "_upstream_urls", [])
    monkeypatch.setattr(relay, "_fabric", None)
    sampler = RelaySampler(relay)
    monkeypatch.setattr(relay, "_relay_sampler", lambda: sampler)
    key = ((b"live",), b"v")
    track = relay._tracks[key] = _track()
    track.created, track._objects_in, track._bytes_in = 1797800000.0, 5, 500
    sets = relay._RelaySets()

    async def turn():
        pass
    _, out = await sets(1, {}, turn, {})
    assert [x.get("ended") for x in out] == [None]
    del relay._tracks[key]
    track._objects_in, track._bytes_in = 7, 700
    members, out = await sets(2, {}, turn, {})
    (final,) = out
    assert final["ended"] and final["objectsReceived"] == 7
    assert members["bytesReceived"] == 700
    assert id(track) in sampler.latest.gone
    del track, final, out
    gc.collect()
    assert not sampler.take().gone


async def test_a_closing_session_gives_the_next_sample_one_final_record(
        fake_tables, monkeypatch):
    """Read at the close, handed over once by tick() or take(), apart from
    `sessions`; none for the watchdog's or an unlisted session."""
    monkeypatch.setattr(relay, "_client_reports", None)
    monkeypatch.setattr(relay, "_path_quality",
                        lambda s: {"rtt": 5, "bytes_sent": 100})
    a, b = fake_tables(1, _fake_session()), fake_tables(2, _fake_session())
    watchdog = fake_tables(3, _fake_session())
    relay._sessions[id(watchdog)]["ns"].add((relay.WATCHDOG_NS, b"x"))
    sampler = RelaySampler(relay)
    sampler.session_ended(a, 3, "bye now")
    sampler.session_ended(watchdog, 0, None)
    sampler.session_ended(_fake_session(), 0, None)
    ticked = await sampler.tick(full=True)
    (rec,) = ticked.ended.values()
    assert (rec.sid, rec.n, rec.listed, rec.ended) == (id(a), 1, True, True)
    assert (rec.error_code, rec.reason, rec.rtt, rec.bytes_sent) == (
        3, "bye now", 5, 100)
    assert set(ticked.sessions) == {id(a), id(b)}
    assert not any(r.ended or r.error_code or r.reason
                   for r in ticked.sessions.values())
    assert not sampler.take().ended
    sampler.session_ended(b, 0, None)
    assert list(sampler.take().ended) == [id(b)]
    assert not sampler.take().ended


def test_a_session_record_ends_with_the_path_figures_in_order():
    fields = relay_sampler.SessionRec._fields
    assert fields[-len(relay_sampler.PATH_KEYS):] == relay_sampler.PATH_KEYS


async def test_the_guard_is_given_each_sessions_bytes_since_the_last_read(
        fake_tables, monkeypatch):
    noted = []
    monkeypatch.setattr(relay, "_guard", SimpleNamespace(
        note_bytes=lambda s, sent, received: noted.append(
            (s, sent, received))))
    a, b = fake_tables(1, _fake_session()), fake_tables(2, _fake_session())
    counts = {id(a): [1000, 100], id(b): [50, 5]}
    monkeypatch.setattr(relay, "_path_quality", lambda s: {
        "bytes_sent": counts[id(s)][0], "bytes_received": counts[id(s)][1]})
    sampler = RelaySampler(relay)
    sampler.take()
    assert noted == [(a, 1000, 100), (b, 50, 5)]
    counts[id(a)] = [1500, 160]
    noted.clear()
    sampler.take(full=False)
    # No path read without status.json: nothing to note.
    assert noted == []
    sampler.take()
    assert noted == [(a, 500, 60), (b, 0, 0)]


async def test_a_link_counts_the_payload_over_it(fake_tables, monkeypatch):
    """An --upstream link: payload of the tracks it feeds, from tick to
    tick, and of what lanes on its session sent, ended ones included; the
    latter is the tracks' payload to other relays."""
    up = fake_tables(1, _fake_session())
    up._path_stats = lambda: {}
    viewer = fake_tables(2, _fake_session())
    monkeypatch.setattr(relay, "_upstream_urls", ["moqt://origin"])
    monkeypatch.setattr(relay, "_upstream_url", {id(up): "moqt://origin"})
    monkeypatch.setattr(relay, "_upstreams", [up])
    monkeypatch.setattr(relay, "_link_out_done", {("upstream", 1): 40})
    monkeypatch.setattr(relay, "_fabric", None)
    fed = relay._tracks[((b"a",), b"fed")] = _track()
    fed.upstream, fed._bytes_in, fed.publish_msg = up, 1000, None
    to_link = _lane(link=("upstream", 1))
    to_link.d = SimpleNamespace(session=up)
    to_viewer = _lane()
    to_viewer.d = SimpleNamespace(session=viewer)
    sent = relay._tracks[((b"a",), b"sent")] = _track()
    sent._lanes, sent._relay_out_done = (to_link, to_viewer), 60
    sent.sent = lambda d: (3, 300 if d is to_link.d else 900)
    sampler = RelaySampler(relay)
    s = sampler.take()
    (link,) = s.links
    assert (link.bytes_sent, link.bytes_received) == (340, 1000)
    assert s.tracks[((b"a",), b"sent")].relay_bytes_out == 360
    fed._bytes_in = 1500
    (link,) = sampler.take().links
    assert (link.bytes_sent, link.bytes_received) == (340, 1500)
    (out,) = relay._RelaySets()._links([link], 5)
    assert (out["bytesSent"], out["bytesReceived"]) == (340, 1500)
    # Fed by another source now: what follows is not the link's.
    fed.upstream, fed._bytes_in = viewer, 2000
    (link,) = sampler.take().links
    assert link.bytes_received == 1500
