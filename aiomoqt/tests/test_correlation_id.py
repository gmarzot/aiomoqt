"""The session correlation ID: sent by clients in SETUP, taken by servers
from SETUP or the connect URL, written to aiomoqt-relay's sessions.json and
to no log or other file."""
import asyncio
import contextlib
import json
import logging
import os
import secrets
import stat
import time
from types import SimpleNamespace

import pytest
from aiopquic.asyncio import webtransport

from aiomoqt.client import MOQTClient
from aiomoqt.context import profile_for
from aiomoqt.messages import ClientSetup
from aiomoqt.messages.d18 import Setup
from aiomoqt.messages.d20 import Setup as D20Setup
from aiomoqt.protocol import _MOQTSessionMixin, _head_hex
from aiomoqt.server import MOQTServer
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.tools import relay_status
from aiomoqt.track import PublishedTrack, SubscribedTrack
from aiomoqt.types import SetupParamType
from aiomoqt.utils.buffer import Buffer
from aiomoqt.utils.logger import TRACE, _loggers, get_log_level, set_log_level
from aiomoqt.utils.url import CORRELATION_ID_PARAM, query_correlation_id

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._procs import free_udp_port, spawn, stop, wait_for

_DRAFTS = [16, 18, 20, 22]
_TRANSPORTS = pytest.mark.parametrize("use_quic", [True, False],
                                      ids=["quic", "wt"])
_ALL_DRAFTS = pytest.mark.parametrize("draft", _DRAFTS)
_OPTION = SetupParamType.CORRELATION_ID


def _query(value):
    return f"/?{CORRELATION_ID_PARAM}={value}"


def _shown(text, cid):
    """Whether text (str) shows cid, or a part of it, in any form."""
    low = text.lower()
    return (cid.hex()[:10] in low or cid.hex()[-10:] in low
            # A URL's digits in a hex dump.
            or cid.hex()[:8].encode().hex() in low
            or repr(cid)[2:-1] in text or str(list(cid))[1:-1] in text)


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


@pytest.fixture
def request_paths(monkeypatch):
    """WebTransport server sessions get `request_path`, whichever aiopquic
    is installed, from the event it makes them from."""
    spawn_session = webtransport._Dispatcher._spawn_server_session

    def with_path(self, ev):
        path = bytes(ev[2]).decode()
        spawn_session(self, ev)
        self._sessions[ev[6]].request_path = path
    monkeypatch.setattr(webtransport._Dispatcher, "_spawn_server_session",
                        with_path)


# -- parsing ------------------------------------------------------------

@pytest.mark.parametrize("path, value", [
    (_query("00" * 8), bytes(8)),
    (_query("aB" * 32).encode(), b"\xab" * 32),
    ("/live?token=x&" + _query("01" * 16)[2:] + "&z", b"\x01" * 16),
    (_query("00" * 7), None),
    (_query("00" * 33), None),
    (_query("0" * 17), None),
    (_query("zz" * 8), None),
    (_query("00 " * 8), None),
    (_query("00" * 8 + "\n"), None),
    (_query(""), None),
    ("/?" + CORRELATION_ID_PARAM, None),
    ("/?x" + CORRELATION_ID_PARAM + "=" + "00" * 8, None),
    ("/" + CORRELATION_ID_PARAM + "=" + "00" * 8, None),
    (b"/?\xff=1", None), ("/", None), ("", None), (None, None),
])
def test_query_correlation_id(path, value):
    assert query_correlation_id(path) == value


# -- logs ---------------------------------------------------------------

@pytest.mark.parametrize("draft, make", [
    (16, lambda o: ClientSetup(parameters=o)),
    (18, lambda o: Setup(options=o)), (22, lambda o: D20Setup(options=o))])
def test_setup_in_logs_leaves_the_value_out(draft, make):
    cid = secrets.token_bytes(16)
    msg = make({_OPTION: cid})
    for line in (str(msg), repr(msg), msg.describe()):
        assert not _shown(line, cid) and "16 bytes" in line
    prof = profile_for(draft)
    wire = bytes(msg.serialize(prof=prof).data)
    # A session at another draft than the peer's hides it too.
    for other in _DRAFTS:
        assert not _shown(_head_hex(Buffer(data=wire), profile_for(other)), cid)
    if draft >= 18:
        assert not _shown(_head_hex(Buffer(data=wire)), cid)
    # Behind another message in the same chunk.
    other = b"\x10\x00\x01\x00"
    line = _head_hex(Buffer(data=other + wire), prof)
    assert line.startswith(other.hex()) and not _shown(line, cid)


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

@contextlib.asynccontextmanager
async def _serve(use_quic, draft, path="/"):
    """A server; yields (its sessions as they complete setup, a coroutine
    that connects a client)."""
    port = free_udp_port()
    server = MOQTServer(host="localhost", port=port, certificate=CERT,
                        private_key=KEY, path=path, use_quic=use_quic,
                        supported_drafts=draft)
    arrived = asyncio.Queue()
    server.register_session_handler(arrived.put_nowait)
    handle = await server.serve()
    try:
        async with contextlib.AsyncExitStack() as stack:
            async def connect(path="/", cid=..., **kw):
                client = MOQTClient("localhost", port, path=path,
                                    use_quic=use_quic, verify_tls=False,
                                    supported_drafts=draft)
                s = await stack.enter_async_context(client.connect())
                if cid is not ...:
                    s.correlation_id = cid
                await s.client_session_init(timeout=5, **kw)
                return s, await asyncio.wait_for(arrived.get(), 5)
            yield connect
    finally:
        handle.close()


@requires_certs
@_TRANSPORTS
@_ALL_DRAFTS
async def test_each_session_has_its_own_value(use_quic, draft):
    async with _serve(use_quic, draft) as connect:
        a, at_a = await connect()
        b, at_b = await connect()
        own = secrets.token_bytes(8)
        c, at_c = await connect(cid=own)
        d, at_d = await connect(cid=None)
        e, at_e = await connect(parameters={_OPTION: own[::-1]})
        assert len(a.correlation_id) == len(b.correlation_id) == 16
        assert a.correlation_id != b.correlation_id
        assert at_a.correlation_id == a.correlation_id
        assert at_b.correlation_id == b.correlation_id
        assert at_c.correlation_id == c.correlation_id == own
        assert at_d.correlation_id is d.correlation_id is None
        assert at_e.correlation_id == e.correlation_id == own[::-1]


@requires_certs
@_TRANSPORTS
@pytest.mark.parametrize("value", [b"", b"1234567", bytes(33), "0" * 16])
async def test_a_client_refuses_to_send_an_invalid_value(use_quic, value):
    async with _serve(use_quic, 22) as connect:
        with pytest.raises(ValueError, match="8 to 32 bytes"):
            await connect(cid=value)


_send = _MOQTSessionMixin.send_control_message


def _send_instead(monkeypatch, value):
    """Clients put `value` in the option, as another implementation might."""

    def changed(self, msg):
        options = getattr(msg, "options", None) or getattr(
            msg, "parameters", None)
        if options and _OPTION in options:
            options[_OPTION] = value
        _send(self, msg)
    monkeypatch.setattr(_MOQTSessionMixin, "send_control_message", changed)


@requires_certs
@_TRANSPORTS
@_ALL_DRAFTS
async def test_option_and_url(use_quic, draft, request_paths, monkeypatch):
    one, two = secrets.token_bytes(16), secrets.token_bytes(32)
    with _captured() as lines:
        async with _serve(use_quic, draft) as connect:
            _, only_url = await connect(_query(one.hex().upper()), cid=None)
            _, same = await connect(_query(one.hex()), cid=one)
            assert not [m for lv, m in lines if lv >= logging.WARNING]
            _, differ = await connect(_query(one.hex()), cid=two)
            warned = [m for lv, m in lines if lv >= logging.WARNING]
            _, bad_url = await connect(_query("xyz"), cid=two)
            _, neither = await connect(_query(one.hex()[:-1]), cid=None)
            got = []
            for size in (0, 7, 33):
                _send_instead(monkeypatch, b"\x01" * size)
                got.append((await connect())[1].correlation_id)
            assert got == [None] * 3
            assert (await connect(_query(one.hex())))[1].correlation_id == one
            assert only_url.correlation_id == same.correlation_id == one
            assert differ.correlation_id == bad_url.correlation_id == two
            assert neither.correlation_id is None
    assert len(warned) == 1 and "differ" in warned[0]
    assert [m for lv, m in lines if lv >= logging.WARNING] == warned
    text = "\n".join(m for _, m in lines)
    assert "Setup(" in text and "handle control message" in text
    assert not _shown(text, one) and not _shown(text, two)


@requires_certs
@_TRANSPORTS
async def test_a_query_leaves_path_matching_alone(use_quic):
    cid = secrets.token_hex(16)
    query = _query(cid)[1:]
    async with _serve(use_quic, 22, path="/live") as connect:
        await connect("/live")
        await connect("/live" + query)
        if not use_quic:
            for path in ("/other", "/other" + query, "/livex" + query):
                with pytest.raises(Exception) as e:
                    await connect(path)
                assert not isinstance(e.value, AssertionError)
                assert cid not in str(e.value)


# -- sessions.json ------------------------------------------------------

def _lane(**kw):
    stalled = kw.pop("stalled", 0)
    return SimpleNamespace(**{
        "bytes": 0, "replay_bytes": 0, "objects": 0, "shed": 0, "expired": 0,
        "stalls": 0, "stalled_s": lambda now: stalled, **kw})


def _fake_session(cid=None, closed=False, wt=False):
    return SimpleNamespace(
        _is_wt=wt, negotiated_draft=22, correlation_id=cid,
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


def _track(*subs):
    return SimpleNamespace(downstream=[
        SimpleNamespace(session=s, lane=lane) for s, lane in subs])


async def test_session_rows(tables, monkeypatch):
    monkeypatch.setattr(relay, "SESSIONS_SLICE", 2)
    cid = b"\xab" * 16
    a = tables(1, _fake_session(cid))
    b = tables(2, _fake_session(cid, wt=True))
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
         "lane_stalled_s": 12, "correlation_id": cid.hex()},
        {"id": 2, "transport": "wt", "draft": 22, "since": 102.0,
         "watches": ["live/a"], "lane_bytes": 0, "lane_objects": 0,
         "shed_objects": 0, "lane_expired": 0, "lane_stalls": 0,
         "lane_stalled_s": 0, "correlation_id": cid.hex()}]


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
async def _client(port, use_quic, draft, path="/", cid=...):
    client = MOQTClient("127.0.0.1", port, path=path, use_quic=use_quic,
                        verify_tls=False, supported_drafts=draft)
    async with client.connect() as s:
        if cid is not ...:
            s.correlation_id = cid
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
    once, and one per transport with the value in its URL."""
    port, root, proc = _spawn_relay(tmp_path, "relay")
    want, hidden = {}, []
    try:
        wait_for(root / "out", "Listening on", proc)
        with _captured() as lines:
            async with contextlib.AsyncExitStack() as stack:
                for use_quic in (True, False):
                    kind = "quic" if use_quic else "wt"
                    for draft in _DRAFTS:
                        ns = f"corr/{kind}{draft}"
                        pub = await stack.enter_async_context(
                            _client(port, use_quic, draft))
                        await _publish(pub, ns)
                        sub = await stack.enter_async_context(
                            _client(port, use_quic, draft))
                        await SubscribedTrack(sub, ns, "t").subscribe(timeout=5)
                        want[pub.correlation_id.hex()] = (kind, draft, [])
                        want[sub.correlation_id.hex()] = (kind, draft, [ns])
                    in_url = secrets.token_bytes(16)
                    hidden.append(in_url)
                    s = await stack.enter_async_context(_client(
                        port, use_quic, 22, _query(in_url.hex()), cid=None))
                    await s.publish_namespace(namespace=f"url/{kind}",
                                              wait_response=True)
                    if use_quic:
                        want[in_url.hex()] = (kind, 22, [])
                rows = await _listed(root, 18)
                got = {r["correlation_id"]: (r["transport"], r["draft"],
                                             r["watches"])
                       for r in rows if "correlation_id" in r}
                snap = json.loads((root / "status/status.json").read_text())
                ids = {s["id"]: (s["transport"], s["draft"], s["since"])
                       for s in snap["sessions"]}
                head = json.loads(
                    (root / "status/sessions.json").read_text())
    finally:
        stop(proc)
    assert head["started"] == snap["relay"]["started"]
    # The URL's value over WebTransport depends on aiopquic.
    got.pop(hidden[1].hex(), None)
    assert got == want
    assert {r["id"]: (r["transport"], r["draft"], r["since"])
            for r in rows} == ids
    texts = _files(root)
    assert {"status.json", "platform.json", "relay.log", "out"} <= {
        p.name for p in texts}
    assert "handle control message" in texts[root / "out"]
    texts["client"] = "\n".join(m for _, m in lines)
    for cid in hidden + [bytes.fromhex(v) for v in want]:
        for where, text in texts.items():
            assert not _shown(text, cid), where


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
            cid = viewer.correlation_id
            assert len(upstream["correlation_id"]) == 32
            assert upstream["correlation_id"] not in (
                cid.hex(), pub.correlation_id.hex())
            assert cid.hex() not in json.dumps(rows)
    finally:
        if edge is not None:
            stop(edge)
        stop(origin)
    assert not any(_shown(t, cid) for t in _files(origin_root).values())
