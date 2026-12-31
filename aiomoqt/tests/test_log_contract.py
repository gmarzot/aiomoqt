"""What a session logs at INFO: setup, with the peer's address, a request's
outcome and close. Each control message logs at DEBUG once, where it
crosses the wire; transport plumbing is DEBUG too. A MOQTServer
quiet_peers session logs nothing below WARNING. Raw QUIC and
WebTransport. A duration in a log line has a space before its unit."""
import ast
import asyncio
import contextlib
import logging
import pathlib
import re

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.server import MOQTServer
from aiomoqt.track import PublishedTrack, SubscribedTrack
from aiomoqt.types import MOQTRequestError
from aiomoqt.utils.logger import _loggers, get_log_level, set_log_level

from aiomoqt.tests._certs import CERT, KEY, requires_certs

pytestmark = requires_certs

_BASE_PORT = 18400
_TRANSPORTS = pytest.mark.parametrize("use_quic", [True, False],
                                      ids=["quic", "wt"])
_DEBUG_ONLY = ("control write-uni", "control stream created",
               "version set from", "ignored unknown Setup Options")
_WIRE = "MOQT recv: "
_REFUSED = "MOQT: refusing Subscribe 0: track does not exist"


class _Records(logging.Handler):
    def __init__(self):
        super().__init__(logging.NOTSET)
        self.records = []

    def emit(self, record):
        self.records.append(record)

    def at(self, level):
        return [r.getMessage() for r in self.records if r.levelno == level]


@contextlib.contextmanager
def _captured(level):
    """Every aiomoqt record at `level` and above (they do not propagate
    to the root logger, so caplog never sees them)."""
    records, saved = _Records(), get_log_level()
    set_log_level(level)
    loggers = list(_loggers.values())
    for lg in loggers:
        lg.addHandler(records)
    try:
        yield records
    finally:
        for lg in loggers:
            lg.removeHandler(records)
        set_log_level(logging.INFO if saved is None else saved)


async def _session(port, use_quic, implementation=None):
    """SETUP, a SUBSCRIBE the server refuses, close."""
    kw = {} if implementation is None else {"implementation": implementation}
    client = MOQTClient("localhost", port, path="/", use_quic=use_quic,
                        verify_tls=False, supported_drafts=18, **kw)
    async with client.connect() as session:
        await session.client_session_init()
        with pytest.raises(MOQTRequestError):
            await session.subscribe("log/contract", "t", wait_response=True)


def _server(port, use_quic, **kw):
    return MOQTServer(host="localhost", port=port, certificate=CERT,
                      private_key=KEY, path="/", use_quic=use_quic,
                      supported_drafts=18, **kw)


def _count(messages, text):
    return sum(text in m for m in messages)


@_TRANSPORTS
@pytest.mark.asyncio
async def test_debug_logs_each_control_message_once_where_it_crosses(
        use_quic):
    port = _BASE_PORT + (not use_quic)
    server = await _server(port, use_quic).serve()
    try:
        with _captured(logging.DEBUG) as records:
            await _session(port, use_quic)
    finally:
        server.close()
    info, debug = records.at(logging.INFO), records.at(logging.DEBUG)
    kind = "raw QUIC" if use_quic else "WT"
    assert _count(info, f"set up draft-18 ({kind}) from ") == 2
    assert info.count(_REFUSED) == 1
    assert not [m for m in info if _WIRE in m or "MOQT send: " in m]
    assert not [m for m in info if any(s in m for s in _DEBUG_ONLY)]
    assert _count(debug, "MOQT send: Subscribe(") == 1
    assert _count(debug, f"{_WIRE}Subscribe(") == 1
    assert _count(debug, f"{_WIRE}Setup(") == 2
    assert _count(debug, "MOQT send: Setup(") == 2
    assert _count(debug, "MOQT send: RequestError(") == 1
    # Each message logs once on each side, and only there.
    assert _count(debug, "MOQT send: ") == _count(debug, _WIRE) == 4
    assert not [m for m in debug
                if m.startswith("MOQT: handle ")]
    parsed = [m for m in debug if _WIRE in m]
    assert all(m.count("(") == m.count(")") for m in parsed), parsed


@_TRANSPORTS
@pytest.mark.asyncio
async def test_a_quiet_peer_session_logs_nothing_below_warning(use_quic):
    port = _BASE_PORT + 2 + (not use_quic)
    server = await _server(port, use_quic, quiet_peers=("probe/",)).serve()
    try:
        with _captured(logging.INFO) as records:
            await _session(port, use_quic, implementation="probe/1")
            await _session(port, use_quic)
        with _captured(logging.DEBUG) as debug:
            await _session(port, use_quic, implementation="probe/1")
    finally:
        server.close()
    info = records.at(logging.INFO)
    assert not [m for m in info if "probe/1" in m]
    # Client side of both sessions, server side of the ordinary one only.
    assert _count(info, "set up draft-18") == 3
    assert info.count(_REFUSED) == 1
    # The server's view of the probe: its SETUP names probe/1.
    assert [m for m in debug.at(logging.DEBUG)
            if m.startswith(f"{_WIRE}Setup(") and "probe/1" in m]
    assert _REFUSED in debug.at(logging.DEBUG)


def _cancels(records, level):
    return [m for m in records.at(level) if "cancelled by" in m]


async def _until(cond, timeout=5.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not cond():
        assert loop.time() < deadline, "timed out"
        await asyncio.sleep(0.02)


@_TRANSPORTS
@pytest.mark.asyncio
async def test_a_cancel_logs_info_only_while_the_session_is_open(use_quic):
    """A SUBSCRIBE its subscriber ends mid-session logs its cancel at INFO;
    one ended by the session's close logs it at DEBUG."""
    port = _BASE_PORT + 6 + (not use_quic)
    server = _server(port, use_quic)
    peer = asyncio.get_running_loop().create_future()
    server.register_session_handler(
        lambda s: peer.done() or peer.set_result(s))
    handle = await server.serve()
    try:
        with _captured(logging.DEBUG) as records:
            client = MOQTClient("localhost", port, path="/",
                                use_quic=use_quic, verify_tls=False,
                                supported_drafts=18)
            async with client.connect() as session:
                await session.client_session_init()
                pub = await asyncio.wait_for(peer, 5)
                for name in ("a", "b"):
                    PublishedTrack(pub, namespace="log/contract",
                                   trackname=name, object_size=100,
                                   group_size=10, rate=50).attach()
                a = SubscribedTrack(session, "log/contract", "a")
                await a.subscribe(timeout=5)
                await SubscribedTrack(session, "log/contract",
                                      "b").subscribe(timeout=5)
                a.unsubscribe()
                await _until(lambda: _cancels(records, logging.INFO))
                await asyncio.sleep(0.2)
                open_info = _cancels(records, logging.INFO)
            await _until(lambda: pub._close_err is not None)
            await asyncio.sleep(0.2)
    finally:
        handle.close()
    # Each side logs the cancel of request 0 at INFO.
    assert len(open_info) == 2 and all(
        m.startswith("MOQT: request 0 cancelled by stream termination ")
        for m in open_info), open_info
    # Cancels the close causes (WT, when stream ends arrive first) are DEBUG.
    assert _cancels(records, logging.INFO) == open_info


def _left(records, level):
    return [m for m in records.at(level)
            if m.startswith("TRACK: ") and " left" in m]


@pytest.mark.asyncio
async def test_request_ends_just_before_a_wt_close_log_under_it():
    """A WT client ending its request streams just before it closes, as
    one leaving does: the server logs their cancels and each track's
    last-subscriber line at DEBUG, under the close line."""
    port = _BASE_PORT + 8
    server = _server(port, False)
    peer = asyncio.get_running_loop().create_future()
    server.register_session_handler(
        lambda s: peer.done() or peer.set_result(s))
    handle = await server.serve()
    try:
        with _captured(logging.DEBUG) as records:
            client = MOQTClient("localhost", port, path="/", use_quic=False,
                                verify_tls=False, supported_drafts=18)
            async with client.connect() as session:
                await session.client_session_init()
                pub = await asyncio.wait_for(peer, 5)
                tracks = []
                for name in ("a", "b"):
                    PublishedTrack(pub, namespace="log/contract",
                                   trackname=name, object_size=100,
                                   group_size=10, rate=50).attach()
                    tracks.append(SubscribedTrack(session, "log/contract",
                                                  name))
                    await tracks[-1].subscribe(timeout=5)
                for t in tracks:
                    t.unsubscribe()
                await asyncio.sleep(0.02)
            await _until(lambda: pub._close_err is not None)
            await asyncio.sleep(pub.REQUEST_END_HOLD_S * 2)
    finally:
        handle.close()
    assert not _cancels(records, logging.INFO), _cancels(records,
                                                          logging.INFO)
    assert not _left(records, logging.INFO), _left(records, logging.INFO)
    assert len(_cancels(records, logging.DEBUG)) >= 2
    assert _left(records, logging.DEBUG) == [
        "TRACK: last subscriber left — idling"] * 2


@_TRANSPORTS
@pytest.mark.asyncio
async def test_trace_shows_a_request_stream_fin_apart_from_its_length(
        use_quic):
    from aiomoqt.utils.logger import TRACE
    port = _BASE_PORT + 4 + (not use_quic)
    server = await _server(port, use_quic).serve()
    try:
        with _captured(TRACE) as records:
            await _session(port, use_quic)
    finally:
        server.close()
    lines = [m for m in records.at(TRACE) if "StreamDataReceived:" in m]
    # The refused SUBSCRIBE's REQUEST_ERROR carries a FIN.
    assert [m for m in lines if m.endswith(" FIN")]
    assert [m for m in lines if not m.endswith(" FIN")
            and not m.endswith(" len: 0")]


# -- duration text ------------------------------------------------------

_PACKAGE = pathlib.Path(__file__).resolve().parents[1]
_LOG_CALLS = {"debug", "info", "warning", "warn", "error", "critical",
              "exception", "log"}
_UNIT = r"(?:s|ms|us|µs)\b"
_NUMBER_UNIT = re.compile(r"(?<![\w.%{])\d+(?:\.\d+)?" + _UNIT)
_FIELD_UNIT = re.compile(r"\{[^{}]*\}" + _UNIT)
_PERCENT_UNIT = re.compile(r"%[-#0 +]*\d*(?:\.\d+)?[dfgie]" + _UNIT)


def _no_space_units(node):
    """The "<number><unit>" spots in a log call's message expression."""
    if isinstance(node, ast.JoinedStr):
        prev = None
        for v in node.values:
            if isinstance(v, ast.Constant):
                if (isinstance(prev, ast.FormattedValue)
                        and re.match(_UNIT, v.value)):
                    yield "{…}" + v.value.split()[0]
                yield from _NUMBER_UNIT.findall(v.value)
            prev = v
    elif isinstance(node, ast.Constant) and isinstance(node.value, str):
        yield from _NUMBER_UNIT.findall(node.value)
        yield from _PERCENT_UNIT.findall(node.value)
        yield from _FIELD_UNIT.findall(node.value)
    elif isinstance(node, ast.BinOp):
        yield from _no_space_units(node.left)
        yield from _no_space_units(node.right)
    elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
          and node.func.attr == "format"):
        yield from _no_space_units(node.func.value)


def test_log_durations_put_a_space_before_the_unit():
    """A log line prints a duration as "5 s" or "250 ms", never "5s"."""
    found = []
    for path in sorted(_PACKAGE.rglob("*.py")):
        if "tests" in path.relative_to(_PACKAGE).parts:
            continue
        for node in ast.walk(ast.parse(path.read_text(), str(path))):
            if not (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in _LOG_CALLS
                    and "log" in ast.unparse(node.func.value).lower()):
                continue
            args = node.args[1:] if node.func.attr == "log" else node.args
            for spot in _no_space_units(args[0]) if args else ():
                found.append(f"{path.relative_to(_PACKAGE.parent)}:"
                             f"{node.lineno}: {spot!r}")
    assert not found, "\n".join(found)
