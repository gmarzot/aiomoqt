"""SESSION_UID: made by aiomoqt-relay for each session, sent in its SETUP
from draft 18, written to its sessions.json and to no log or other file."""
import asyncio
import contextlib
import json
import logging
import os
import secrets
import stat
import re
import time
from types import SimpleNamespace

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.context import profile_for
from aiomoqt.messages import ClientSetup, ServerSetup
from aiomoqt.messages.d18 import Setup
from aiomoqt.messages.d20 import Setup as D20Setup
from aiomoqt.protocol import _MOQTSessionMixin, _head_hex
from aiomoqt.server import MOQTServer
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.tools import relay_status
from aiomoqt.track import PublishedTrack, SubscribedTrack
from aiomoqt.types import MOQTRequestError, SetupParamType
from aiomoqt.utils.buffer import Buffer
from aiomoqt.utils.logger import TRACE, _loggers, get_log_level, set_log_level

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._procs import free_udp_port, spawn, stop, wait_for

_DRAFTS = [16, 18, 20, 22]
_TRANSPORTS = pytest.mark.parametrize("use_quic", [True, False],
                                      ids=["quic", "wt"])
_ALL_DRAFTS = pytest.mark.parametrize("draft", _DRAFTS)
_OPTION = SetupParamType.SESSION_UID


def _uid(draft=18):
    """A random value the draft's SETUP can carry."""
    return secrets.randbits(62 if draft == 16 else 64)


def _shown(text, uid):
    """Whether text (str) shows uid, or a part of it, in any form."""
    low, hx, raw = text.lower(), f"{uid:016x}", uid.to_bytes(8, "big")
    return (str(uid) in text or hx[:10] in low or hx[-10:] in low
            or hex(uid) in low or hx[:8].encode().hex() in low
            or repr(raw)[2:-1] in text or str(list(raw))[1:-1] in text)


@contextlib.contextmanager
def _captured():
    """Every aiomoqt record, TRACE included."""
    lines, saved = [], get_log_level()

    class Lines(logging.Handler):
        def emit(self, record):
            lines.append((record.levelno, self.format(record)))
    handler = Lines(logging.NOTSET)
    set_log_level(TRACE)
    loggers = list(_loggers.values())
    for lg in loggers:
        lg.addHandler(handler)
    try:
        yield lines
    finally:
        for lg in loggers:
            lg.removeHandler(handler)
        set_log_level(logging.INFO if saved is None else saved)


# -- logs ---------------------------------------------------------------

@pytest.mark.parametrize("draft, make", [
    (16, lambda o: ClientSetup(parameters=o)),
    (16, lambda o: ServerSetup(parameters=o)),
    (18, lambda o: Setup(options=o)), (22, lambda o: D20Setup(options=o))])
def test_setup_in_logs_leaves_the_value_out(draft, make):
    uid = _uid(draft)
    msg = make({_OPTION: uid})
    for line in (str(msg), repr(msg), msg.describe()):
        assert not _shown(line, uid) and "<not shown>" in line
    prof = profile_for(draft)
    wire = bytes(msg.serialize(prof=prof).data)
    # A session at another draft than the peer's hides it too.
    for other in _DRAFTS:
        assert not _shown(_head_hex(Buffer(data=wire), profile_for(other)), uid)
    if draft >= 18:
        assert not _shown(_head_hex(Buffer(data=wire)), uid)
    # Behind another message in the same chunk.
    other = b"\x10\x00\x01\x00"
    line = _head_hex(Buffer(data=other + wire), prof)
    assert line.startswith(other.hex()) and not _shown(line, uid)


@_ALL_DRAFTS
def test_other_messages_are_logged_whole(draft):
    prof = profile_for(draft)
    # A Length short of, at and past the bytes that follow it.
    for length in (0, 3, 60, 500):
        wire = b"\x05" + length.to_bytes(2, "big") + b"\x07" * 70
        assert _head_hex(Buffer(data=wire), prof) == wire[:64].hex()
        assert _head_hex(Buffer(data=wire)) == wire[:64].hex()
    for wire in (b"", b"\x05", b"\x20\x00\x10" + b"\x01" * 16):
        assert _head_hex(Buffer(data=wire)) == wire.hex()


# -- sessions -----------------------------------------------------------

class _Server(MOQTServer):
    """Gives its sessions the values of `uids` in turn, then none."""
    uids = ()

    def _adopt(self, session):
        if self.uids:
            session.session_uid, *self.uids = self.uids
        return super()._adopt(session)


def _relay_server(port, use_quic, draft):
    return relay._build_server("localhost", port, CERT, KEY,
                               use_quic=use_quic, draft=draft)


def _plain_server(port, use_quic, draft):
    return _Server(host="localhost", port=port, certificate=CERT,
                   private_key=KEY, path="/", use_quic=use_quic,
                   supported_drafts=draft)


@contextlib.asynccontextmanager
async def _serve(make, use_quic, draft, uids=()):
    """Serve make()'s server; yields a coroutine that connects a client and
    returns both ends of the session."""
    port = free_udp_port()
    server = make(port, use_quic, draft)
    server.uids = uids
    arrived = asyncio.Queue()
    server.register_session_handler(arrived.put_nowait)
    handle = await server.serve()
    try:
        async with contextlib.AsyncExitStack() as stack:
            async def connect(path="/", **kw):
                client = MOQTClient("localhost", port, path=path,
                                    use_quic=use_quic, verify_tls=False,
                                    supported_drafts=draft)
                s = await stack.enter_async_context(client.connect())
                await s.client_session_init(timeout=5, **kw)
                return s, await asyncio.wait_for(arrived.get(), 5)
            yield connect
    finally:
        handle.close()


async def _goes_on(session):
    """The session still answers a request."""
    with pytest.raises(MOQTRequestError):
        await session.subscribe("no/such", "track", wait_response=True)
    assert session._close_err is None


@requires_certs
@_TRANSPORTS
@_ALL_DRAFTS
async def test_relay_and_client_agree_on_a_value_per_session(use_quic, draft):
    """From draft 18; on draft 16 the client has none."""
    with _captured() as lines:
        async with _serve(_relay_server, use_quic, draft) as connect:
            a, at_a = await connect()
            b, at_b = await connect()
            # A client's own value changes nothing.
            theirs = _uid(draft)
            c, at_c = await connect(parameters={_OPTION: theirs})
            uids = [s.session_uid for s in (at_a, at_b, at_c)]
            got = [s.session_uid for s in (a, b, c)]
            assert got == (uids if draft >= 18 else [None] * 3)
            for uid in uids:
                assert type(uid) is int and 0 <= uid < 1 << 64
            # Random over 64 bits: all three below 2^56 is a 2^-24 chance.
            assert any(uid >> 56 for uid in uids)
            assert len({*uids, theirs}) == 4
    text = "\n".join(m for _, m in lines)
    assert "Setup(" in text and "handle control message" in text
    assert not any(_shown(text, uid) for uid in (*uids, theirs))


@requires_certs
@_TRANSPORTS
@_ALL_DRAFTS
async def test_other_servers_send_what_is_set(monkeypatch, use_quic, draft):
    """A random value and both ends of the range, then none; nothing on
    draft 16."""
    received = []
    note = _MOQTSessionMixin._note_session_uid

    def noted(self, options):
        if self._is_client:
            received.append((options or {}).get(_OPTION))
        note(self, options)
    monkeypatch.setattr(_MOQTSessionMixin, "_note_session_uid", noted)
    values = [_uid(), 0, (1 << 64) - 1]
    async with _serve(_plain_server, use_quic, draft, values) as connect:
        for value in values:
            s, at_s = await connect()
            assert at_s.session_uid == value
            want = value if draft >= 18 else None
            assert received[-1] == s.session_uid == want
            await _goes_on(s)
        s, at_s = await connect(parameters={_OPTION: _uid(draft)})
        assert s.session_uid is at_s.session_uid is None
        await _goes_on(s)


@pytest.mark.parametrize("draft, cls", [
    (18, Setup), (20, D20Setup), (22, D20Setup)])
def test_values_up_to_2_64_round_trip(draft, cls):
    prof = profile_for(draft)
    for uid in (0, 1, (1 << 62) - 1, 1 << 62, (1 << 64) - 2, (1 << 64) - 1):
        wire = Buffer(data=bytes(cls(options={_OPTION: uid})
                                 .serialize(prof=prof).data), vi64=True)
        wire.pull_vint()
        length = wire.pull_uint16()
        msg = cls.deserialize(wire, prof=prof, buf_end=wire.tell() + length)
        assert msg.options == {_OPTION: uid}


def test_draft_16_cannot_carry_64_bits():
    with pytest.raises(ValueError):
        ServerSetup(parameters={_OPTION: 1 << 62}).serialize(
            prof=profile_for(16))


@_ALL_DRAFTS
def test_clients_keep_only_an_integer_below_2_64(draft):
    def kept(options, is_client=True):
        session = SimpleNamespace(_is_client=is_client,
                                  negotiated_draft=draft, session_uid=7)
        _MOQTSessionMixin._note_session_uid(session, options)
        return session.session_uid
    for value in (0, 1, (1 << 64) - 1):
        assert kept({_OPTION: value}) == (value if draft >= 18 else None)
    for value in (-1, 1 << 64, True, 1.0, "1", b"\x01" * 8, bytes(16)):
        assert kept({_OPTION: value}) is None
    assert kept({}) is kept(None) is None
    # A server ignores the option.
    assert kept({_OPTION: 1}, is_client=False) == 7


@requires_certs
@_TRANSPORTS
async def test_logs_leave_out_the_paths_query(use_quic):
    secret = secrets.token_hex(16)
    with _captured() as lines:
        async with _serve(_plain_server, use_quic, 22) as connect:
            await connect(f"/?token={secret}")
    text = "\n".join(m for _, m in lines)
    assert "path=/?..." in text
    assert secret not in text and secret[:8].encode().hex() not in text


# -- sessions.json ------------------------------------------------------

def _lane(**kw):
    stalled = kw.pop("stalled", 0)
    return SimpleNamespace(**{
        "bytes": 0, "replay_bytes": 0, "objects": 0, "shed": 0, "expired": 0,
        "stalls": 0, "stalled_s": lambda now: stalled, "tx_bytes": 0,
        "sheds": 0, "shed_bytes": 0, "items": (), "dropped_payload": 0,
        "expired_payload": 0, "stall_time": 0.0, "link": None, **kw})


def _fake_session(uid=None, closed=False, wt=False):
    return SimpleNamespace(
        _is_wt=wt, negotiated_draft=22, session_uid=uid,
        _moqt_session_closed=SimpleNamespace(done=lambda: closed))


@pytest.fixture
def tables(monkeypatch):
    """Empty relay tables; returns add_session(id, session, ns)."""
    monkeypatch.setattr(relay, "_sessions", {})
    monkeypatch.setattr(relay, "_tracks", {})

    def add(number, session, *ns):
        relay._sessions[id(session)] = {
            "session": session, "since": 100.0 + number, "id": number,
            "addr": None, "ns": set(ns)}
        return session
    return add


class _Track(SimpleNamespace):
    """A track as the relay's sampler reads it."""


def _track(*subs):
    return _Track(
        downstream=[SimpleNamespace(
            session=s, lane=lane, request_id=0, forward=True, priority=128,
            group_order=None, objects_sent=0, bytes_sent=0,
            largest_sent=None, report_fixed=None, streams_before=0,
            fill_streams=0, streams_reset=0)
            for s, lane in subs],
        _lanes=(), _shed_done=0, _dropped_done=0, _expired_done=0,
        _dropped_payload_done=0, _expired_payload_done=0, _relay_out_done=0,
        _bytes_in=0, _bytes_out=0, _objects_in=0, _objects_out=0,
        _groups_in=0, _groups_seen=0, _groups_done=0, _resets_in=0,
        _copies_done=0, _repairs=0, _streamed=False, _datagrams=False,
        _prio_in=None, _subgroups=False, _sent_streams={}, _drops=0,
        created=0.0, finished=False,
        pending_publish=None, paused=False, active=False, upstream=None,
        _peak_subs=0, _fetches=0, _fetch_bytes={"cache": 0, "upstream": 0},
        largest=None, _cache=SimpleNamespace(groups=lambda: (), payload=0),
        cache_span_s=lambda: 0.0, _cache_bytes=0,
        merge=SimpleNamespace(multi=False, copies=0), sent=lambda d: (0, 0))


async def test_session_rows(tables, monkeypatch):
    monkeypatch.setattr(relay, "SESSIONS_SLICE", 2)
    uid, other = 0xabababababababab, 0
    a = tables(1, _fake_session(uid))
    b = tables(2, _fake_session(other, wt=True))
    tables(5, _fake_session())
    tables(3, _fake_session(closed=True))
    tables(4, _fake_session(), (relay.WATCHDOG_NS, b"x"))
    stranger = _fake_session()
    relay._tracks.update({
        ((b"live", b"a"), b"video"): _track(
            (a, _lane(bytes=5, replay_bytes=2, objects=3, shed=1, expired=4,
                      stalls=1, stalled=12.7)),
            (b, None), (stranger, _lane(bytes=9))),
        ((b"live", b"a"), b"audio"): _track(
            (a, _lane(bytes=10, objects=1, shed=2, stalls=2, stalled=3))),
        ((b"other",), b"video"): _track((a, _lane())),
        ((relay.WATCHDOG_NS,), b"t"): _track((b, _lane(bytes=7))),
    })
    assert await relay._session_rows() == [
        {"id": 1, "transport": "quic", "draft": 22, "since": 101.0,
         "watches": ["live/a", "other"], "lane_bytes": 17, "lane_objects": 4,
         "shed_objects": 3, "lane_expired": 4, "lane_stalls": 3,
         "lane_stalled_s": 12, "session_uid": "ab" * 8},
        {"id": 2, "transport": "wt", "draft": 22, "since": 102.0,
         "watches": ["live/a"], "lane_bytes": 0, "lane_objects": 0,
         "shed_objects": 0, "lane_expired": 0, "lane_stalls": 0,
         "lane_stalled_s": 0, "session_uid": "0" * 16},
        {"id": 5, "transport": "quic", "draft": 22, "since": 105.0,
         "watches": [], "lane_bytes": 0, "lane_objects": 0,
         "shed_objects": 0, "lane_expired": 0, "lane_stalls": 0,
         "lane_stalled_s": 0}]


async def test_collecting_lets_the_loop_run(tables):
    # 1,000 sessions, so no cap either.
    subs = [tables(i, _fake_session()) for i in range(1000)]
    relay._tracks[((b"live",), b"v")] = _track(*((s, _lane()) for s in subs))
    turns = 0

    async def count():
        nonlocal turns
        while True:
            turns += 1
            await asyncio.sleep(0)
    counter = asyncio.create_task(count())
    try:
        rows = await relay._session_rows()
    finally:
        counter.cancel()
    assert len(rows) == 1000
    assert turns >= 2000 // relay.SESSIONS_SLICE


@pytest.mark.parametrize("umask", [0o000, 0o022, 0o077])
def test_sessions_file_is_never_readable_by_others(tmp_path, monkeypatch,
                                                   umask):
    path = tmp_path / "sessions.json"
    for old in (path, tmp_path / "sessions.json.tmp"):
        old.write_text("old")
        old.chmod(0o666)
    modes = []

    def mode(fd):
        modes.append(stat.S_IMODE(os.fstat(fd).st_mode))
    real_open, real_dumps = os.open, json.dumps
    fds = []

    def opened(*a, **kw):
        fds.append(real_open(*a, **kw))
        mode(fds[-1])
        return fds[-1]

    def dumps(*a, **kw):
        mode(fds[-1])
        return real_dumps(*a, **kw)
    monkeypatch.setattr(relay_status.os, "open", opened)
    monkeypatch.setattr(relay_status.json, "dumps", dumps)
    rows = [{"id": i} for i in range(250)]
    saved = os.umask(umask)
    try:
        relay_status.write_sessions(str(path), {"generated": 1.5}, rows)
        relay_status.write_sessions(str(path), {"generated": 2.5}, [])
        empty = json.loads(path.read_text())
        relay_status.write_sessions(str(path), {"generated": 3.5}, rows)
    finally:
        os.umask(saved)
    assert modes and not any(m & 0o137 for m in modes), modes
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert empty == {"generated": 2.5, "sessions": []}
    assert json.loads(path.read_text()) == {"generated": 3.5, "sessions": rows}
    assert os.listdir(tmp_path) == ["sessions.json"]


# -- aiomoqt-relay as a process ------------------------------------------

def _spawn_relay(tmp_path, name, *args):
    port, root = free_udp_port(), tmp_path / name
    root.mkdir()
    proc = spawn("moq_interop_relay", "--bind", "127.0.0.1", "--port", port,
                 "--dual", "--cert", CERT, "--key", KEY, "--log-level",
                 "trace", "--status-dir", root / "status", "--log-dir",
                 root / "logs", *args, log=root / "out")
    return port, root, proc


@contextlib.asynccontextmanager
async def _client(port, use_quic, draft):
    client = MOQTClient("127.0.0.1", port, path="/", use_quic=use_quic,
                        verify_tls=False, supported_drafts=draft)
    async with client.connect() as s:
        await s.client_session_init(timeout=10)
        yield s


async def _listed(root, count, timeout=30):
    """sessions.json once it lists `count` sessions, with its mode."""
    path, found = root / "status" / "sessions.json", None
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with contextlib.suppress(FileNotFoundError):
            found = json.loads(path.read_text())
            if len(found["sessions"]) == count:
                assert stat.S_IMODE(path.stat().st_mode) == 0o640
                return found["sessions"]
        await asyncio.sleep(0.2)
    raise AssertionError(f"not {count} sessions: {found}")


def _files(root):
    """Every file under root but sessions.json, as text."""
    return {p: p.read_bytes().decode("latin-1") for p in root.rglob("*")
            if p.is_file() and p.name != "sessions.json"}


async def _publish(session, ns):
    PublishedTrack(session, namespace=ns, trackname="t", object_size=100,
                   group_size=10, rate=50).attach()
    await session.publish_namespace(namespace=ns, wait_response=True)


@requires_certs
async def test_the_relay_writes_the_value_to_sessions_json_only(tmp_path):
    """A publisher and a subscriber at each draft and transport, all at
    once. Draft 16 sessions have a value the client is not sent."""
    port, root, proc = _spawn_relay(tmp_path, "relay")
    want, d16 = {}, []
    try:
        wait_for(root / "out", "Listening on", proc)
        with _captured() as lines:
            async with contextlib.AsyncExitStack() as stack:
                for use_quic in (True, False):
                    kind = "quic" if use_quic else "wt"
                    for draft in _DRAFTS:
                        ns = f"uid/{kind}{draft}"
                        pub = await stack.enter_async_context(
                            _client(port, use_quic, draft))
                        await _publish(pub, ns)
                        sub = await stack.enter_async_context(
                            _client(port, use_quic, draft))
                        await SubscribedTrack(sub, ns, "t").subscribe(timeout=5)
                        for s, watches in ((pub, []), (sub, [ns])):
                            if draft == 16:
                                assert s.session_uid is None
                                d16.append((kind, watches))
                            else:
                                want[f"{s.session_uid:016x}"] = (
                                    kind, draft, watches)
                rows = await _listed(root, 16)
                got = {r["session_uid"]: (r["transport"], r["draft"],
                                          r["watches"]) for r in rows}
                snap = json.loads((root / "status/status.json").read_text())
                ids = {s["id"]: (s["transport"], s["draft"], s["since"])
                       for s in snap["sessions"]}
                head = json.loads(
                    (root / "status/sessions.json").read_text())
    finally:
        stop(proc)
    assert head["started"] == snap["relay"]["started"]
    assert len(got) == 16 and len(want) == 12
    assert all(re.fullmatch("[0-9a-f]{16}", uid) for uid in got)
    assert {u: v for u, v in got.items() if v[1] != 16} == want
    assert sorted((v[0], v[2]) for v in got.values() if v[1] == 16) == sorted(
        d16)
    assert {r["id"]: (r["transport"], r["draft"], r["since"])
            for r in rows} == ids
    texts = _files(root)
    assert {"status.json", "platform.json", "relay.log", "out"} <= {
        p.name for p in texts}
    assert "handle control message" in texts[root / "out"]
    texts["client"] = "\n".join(m for _, m in lines)
    for uid in (int(u, 16) for u in got):
        for where, text in texts.items():
            assert not _shown(text, uid), where


@requires_certs
async def test_an_upstream_session_has_its_own_value(tmp_path):
    origin_port, origin_root, origin = _spawn_relay(tmp_path, "origin")
    edge = None
    try:
        wait_for(origin_root / "out", "Listening on", origin)
        edge_port, edge_root, edge = _spawn_relay(
            tmp_path, "edge", "--upstream", f"moqt://127.0.0.1:{origin_port}")
        wait_for(edge_root / "out", "upstream connected", edge)
        async with (_client(origin_port, True, 22) as pub,
                    _client(edge_port, True, 22) as viewer):
            await _publish(pub, "up/live")
            await SubscribedTrack(viewer, "up/live", "t").subscribe(timeout=10)
            rows = await _listed(origin_root, 2)
            upstream = next(r for r in rows if r["watches"] == ["up/live"])
            uid = viewer.session_uid
            assert re.fullmatch("[0-9a-f]{16}", upstream["session_uid"])
            assert upstream["session_uid"] not in (
                f"{uid:016x}", f"{pub.session_uid:016x}")
            assert f"{uid:016x}" not in json.dumps(rows)
    finally:
        if edge is not None:
            stop(edge)
        stop(origin)
    for root in (origin_root, edge_root):
        for where, text in _files(root).items():
            for value in (uid, int(upstream["session_uid"], 16)):
                assert not _shown(text, value), where
