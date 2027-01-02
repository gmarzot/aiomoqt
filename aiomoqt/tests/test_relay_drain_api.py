"""The drain of a running aiomoqt-relay, on its --control socket: POST
/drain sends the clients to another relay, or away, within a time limit; GET
/drain reports it; DELETE /drain takes clients again without a restart."""
import asyncio
import contextlib
import json
import os
import signal
import socket
import tempfile
from types import SimpleNamespace

import pytest

from aiomoqt.tests._certs import requires_certs
from aiomoqt.tests._procs import free_udp_port
from aiomoqt.tests.test_goaway_follow import (  # noqa: F401  (fixtures)
    _check_whole, _publish, _receive, h264_aac, net)
from aiomoqt.tests.test_pub_media_service import _serve, _stop, _until
from aiomoqt.tests.test_relay_goaway_drain import (  # noqa: F401  (fixture)
    _NS, _connect, _publish_and_subscribe, relay_tables)
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.tools import sub_media
from aiomoqt.track import SubscribedTrack
from aiomoqt.types import (MOQTRequestError, RequestErrorCode,
                           SessionCloseCode)

_URI = "moqt://relay-next.example:4433/moq"
_PATHS = pytest.mark.parametrize("draft, use_quic", [
    (d, q) for d in (16, 18, 22) for q in (True, False)],
    ids=lambda v: v if isinstance(v, int) and v > 1 else
    "quic" if v else "wt")


@pytest.fixture
def socks():
    # macOS caps AF_UNIX paths near 104 bytes; pytest's tmp_path is longer.
    with tempfile.TemporaryDirectory(dir="/tmp") as d:
        yield lambda name: os.path.join(d, name)


async def _http(path, method, body=None):
    """(status, JSON) of a /drain request on the control socket."""
    r, w = await asyncio.open_unix_connection(path)
    data = b"" if body is None else json.dumps(body).encode()
    w.write(f"{method} /drain HTTP/1.1\r\nHost: relay\r\n"
            f"Content-Length: {len(data)}\r\n\r\n".encode() + data)
    await w.drain()
    head, _, got = (await r.read()).partition(b"\r\n\r\n")
    w.close()
    return int(head.split()[1]), json.loads(got)


def _op(method, **body):
    status, report = relay._drain_op(method, json.dumps(body).encode())
    assert status == "200 OK", report
    return report


@contextlib.asynccontextmanager
async def _draining_relay(use_quic, draft):
    """A relay in this process that _op() drains; its port and a stack for
    the clients."""
    port = free_udp_port()
    srv, handle = await _serve(port, use_quic, draft)
    relay._drain_args = ((srv,), "", 5.0)
    try:
        async with contextlib.AsyncExitStack() as stack:
            yield port, stack
    finally:
        if relay._draining is not None:
            relay._draining.stop()
        relay._draining, relay._drain_args = None, ((), "", 5.0)
        await _stop(srv, handle)


async def _subscribe(session, name="video"):
    got = []
    # As a client that goes on asking after a GOAWAY.
    session.goaway_received = None
    track = SubscribedTrack(session, _NS, name,
                            on_object=lambda msg, *a: got.append(msg))
    await track.subscribe(timeout=5)
    return got


async def _announce(session):
    session.goaway_received = None
    await session.publish_namespace(namespace=("other",), wait_response=True)


# -- clients between two relays ------------------------------------------

@requires_certs
@pytest.mark.parametrize("draft, quic", [(16, True), (18, False),
                                         (22, False), (22, True)])
async def test_clients_move_there_and_back_without_a_restart(
        net, h264_aac, draft, quic, socks):  # noqa: F811
    net.relay("hub")
    edges = {}
    for name in "ab":
        edges[name] = (net.relay(name, "--upstream", net.url("hub"),
                                 "--control", socks(name)), socks(name))
    _publish(net, h264_aac)
    await net.until("pub", "publishing")
    ref = await _receive(net, net.url("hub"), draft, 60, name="ref")
    sub, frames = await _receive(net, net.url("a", quic), draft, 14)
    for here, there in ("ab", "ba"):
        sock = edges[here][1]
        assert await _http(sock, "GET") == (200, {"state": "accepting"})
        status, report = await _http(sock, "POST", {
            "destination": net.url(there), "timeout_ms": 5000})
        assert (status, report["state"]) == (200, "draining")
        assert report["destination"] == net.url(there)
        for _ in range(80):
            _, report = await _http(sock, "GET")
            if report["state"] == "drained":
                break
            await asyncio.sleep(0.05)
        assert (report["state"], report["sessions"], report["forced"]) == (
            "drained", 0, 0), net.log(here)
        size = frames.stat().st_size
        await _until(lambda: frames.stat().st_size > size + 4000, 5)
        assert await _http(sock, "DELETE") == (200, {"state": "accepting"})
    assert await asyncio.to_thread(sub.wait, 30) == 0, net.log("sub")
    assert all(p.poll() is None for p, _ in edges.values())
    await _check_whole(net, frames, ref)
    for name in "ab":
        assert "Traceback" not in net.log(name), net.log(name)


async def _drained(net, name, socks, to):  # noqa: F811
    """Relay `name`, carrying the hub's tracks, drained towards `to`."""
    net.relay(name, "--upstream", net.url("hub"), "--control", socks(name))
    assert (await _http(socks(name), "POST", {
        "destination": to, "timeout_ms": 5000}))[0] == 200


@requires_certs
@pytest.mark.parametrize("draft, quic, to_quic", [
    (16, True, True), (18, False, True), (22, True, True),
    (22, False, False)], ids=["d16-quic", "d18-wt-named-moqt", "d22-quic",
                              "d22-wt"])
async def test_sub_media_starts_on_a_draining_relay(
        net, h264_aac, draft, quic, to_quic, socks):  # noqa: F811
    """It starts at the relay named, and later leaves that one the same way."""
    net.relay("hub")
    net.relay("c", "--upstream", net.url("hub"))
    b = net.relay("b", "--upstream", net.url("hub"), "--goaway-uri",
                  net.url("c", to_quic))
    await _drained(net, "a", socks, net.url("b", to_quic))
    _publish(net, h264_aac)
    await net.until("pub", "publishing")
    ref = await _receive(net, net.url("hub"), draft, 60, name="ref")
    sub, frames = await _receive(net, net.url("a", quic), draft, 7)
    log = net.log("sub")
    assert f"GOAWAY: going on at {net.url('b', quic)}" in log
    assert f"relay: {net.url('b', quic)}" in log
    b.send_signal(signal.SIGTERM)
    assert await asyncio.to_thread(sub.wait, 30) == 0, net.log("sub")
    assert f"relay: {net.url('c', quic)}" in net.log("sub")
    assert "error: " not in net.log("sub"), net.log("sub")
    await _check_whole(net, frames, ref)


@requires_certs
async def test_sub_media_gives_up_between_draining_relays(
        net, h264_aac, socks):  # noqa: F811
    net.relay("hub")
    for here, there in ("ab", "ba"):
        await _drained(net, here, socks, net.url(there))
    _publish(net, h264_aac)
    await net.until("pub", "publishing")
    sub = net.run("sub", "sub_media", net.url("a"), "-k", "-N", "go/on",
                  "--draft", 18, "-t", 5, "--out", net.dir / "media")
    assert await asyncio.to_thread(sub.wait, 20) == 2, net.log("sub")
    assert net.log("sub").count("GOAWAY: going on at") == 3, net.log("sub")
    assert "Traceback" not in net.log("sub"), net.log("sub")


@requires_certs
async def test_sub_media_names_the_relay_that_does_not_answer(
        net, socks):  # noqa: F811
    net.relay("hub")
    # Bound and never read: no other socket can be given the port.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as held:
        held.bind(("127.0.0.1", 0))
        gone = f"moqt://127.0.0.1:{held.getsockname()[1]}/"
        await _drained(net, "a", socks, gone)
        sub = net.run("sub", "sub_media", net.url("a"), "-k", "-N", "go/on",
                      "--draft", 18, "-t", 5, "--out", net.dir / "media")
        assert await asyncio.to_thread(sub.wait, 30) == 2, net.log("sub")
    assert f"error: relay {gone}: " in net.log("sub"), net.log("sub")
    assert "Traceback" not in net.log("sub"), net.log("sub")


@pytest.mark.parametrize("code, comes, sent_away", [
    (RequestErrorCode.GOING_AWAY, True, True),
    (RequestErrorCode.INTERNAL_ERROR, True, True),
    (RequestErrorCode.GOING_AWAY, False, False),
    (RequestErrorCode.DOES_NOT_EXIST, True, False)])
async def test_a_refusal_can_come_before_its_goaway(
        code, comes, sent_away, monkeypatch):
    monkeypatch.setattr(sub_media, "_GOAWAY_WAIT_S", 0.2)
    session = SimpleNamespace(goaway_received=None)
    if comes:
        asyncio.get_running_loop().call_later(
            0.05, setattr, session, "goaway_received", object())
    e = MOQTRequestError(error_code=int(code), reason="", retry_interval=0)
    assert await sub_media._sent_away(session, e) is sent_away


# -- one relay -----------------------------------------------------------

@requires_certs
@_PATHS
async def test_new_clients_are_sent_on(
        draft, use_quic, monkeypatch, relay_tables):  # noqa: F811
    monkeypatch.setattr(relay, "REDIRECT_S", 0.5)
    async with _draining_relay(use_quic, draft) as (port, stack):
        await _publish_and_subscribe(stack, port, use_quic, draft)
        _op("POST", destination=_URI, timeout_ms=60_000)
        late = await _connect(stack, port, use_quic, draft)
        seen = []
        late.on_goaway = lambda msg, rid: seen.append(msg)
        await _until(lambda: seen or late.goaway_received, 5)
        msg = late.goaway_received
        assert msg.new_session_uri == _URI
        if draft >= 18:
            assert msg.timeout == 500
        for ask in (_subscribe, _announce):
            with pytest.raises(MOQTRequestError) as e:
                await ask(late)
            assert e.value.error_code == (
                RequestErrorCode.GOING_AWAY if draft >= 18
                else RequestErrorCode.INTERNAL_ERROR)
        # It does not leave by itself.
        await asyncio.wait_for(late.async_closed(), 3)
        assert late._close_err[0] == SessionCloseCode.GOAWAY_TIMEOUT
        assert _op("GET")["redirected"] == 1
        assert _op("DELETE") == {"state": "accepting"}
        got = await _subscribe(await _connect(stack, port, use_quic, draft))
        await _until(lambda: got, 5)


@requires_certs
@_PATHS
async def test_without_a_destination_new_clients_are_refused(
        draft, use_quic, relay_tables):  # noqa: F811
    async with _draining_relay(use_quic, draft) as (port, stack):
        _pub, sub, _got = await _publish_and_subscribe(
            stack, port, use_quic, draft)
        report = _op("POST", timeout_ms=60_000)
        assert (report["state"], report["destination"]) == ("draining", "")
        await _until(lambda: sub.goaway_received, 5)
        assert sub.goaway_received.new_session_uri == ""
        late = None
        # Refused mid-setup, a WT client raises CancelledError.
        with contextlib.suppress(Exception, asyncio.CancelledError):
            late = await _connect(stack, port, use_quic, draft)
        if late is not None:
            await asyncio.wait_for(late.async_closed(), 1)
            assert late.goaway_received is None
        _op("DELETE")
        got = await _subscribe(await _connect(stack, port, use_quic, draft))
        await _until(lambda: got, 5)


@requires_certs
@_PATHS
async def test_a_client_still_here_goes_on_after_a_cancel(
        draft, use_quic, relay_tables):  # noqa: F811
    """It gets one GOAWAY over two drains, two tracks, and no close until
    the second one's deadline."""
    async with _draining_relay(use_quic, draft) as (port, stack):
        pub, sub, got = await _publish_and_subscribe(
            stack, port, use_quic, draft)
        seen = []
        sub.on_goaway = lambda msg, rid: seen.append(msg)
        _op("POST", destination=_URI, timeout_ms=700)
        await _until(lambda: seen, 5)
        with pytest.raises(MOQTRequestError):
            await _subscribe(sub, "other")
        assert _op("DELETE") == {"state": "accepting"}
        # Past the cancelled deadline.
        await asyncio.sleep(1.0)
        n = len(got)
        await _until(lambda: len(got) > n + 20, 10)
        assert not sub._close_err
        # The relay answers its requests again: no such track.
        with pytest.raises(MOQTRequestError) as e:
            await _subscribe(sub, "other")
        assert e.value.error_code != RequestErrorCode.GOING_AWAY
        _op("POST", destination=_URI, timeout_ms=500)
        await asyncio.wait_for(sub.async_closed(), 3)
        await asyncio.wait_for(pub.async_closed(), 3)
        report = _op("GET")
        assert (report["state"], report["sessions"], report["forced"],
                report["remaining_ms"]) == ("drained", 0, 2, 0)
    assert len(seen) == 1
    assert sub._close_err[0] == SessionCloseCode.GOAWAY_TIMEOUT


@requires_certs
@_PATHS
async def test_a_client_sent_on_stays_after_a_cancel(
        draft, use_quic, monkeypatch, relay_tables):  # noqa: F811
    monkeypatch.setattr(relay, "REDIRECT_S", 0.5)
    async with _draining_relay(use_quic, draft) as (port, stack):
        await _publish_and_subscribe(stack, port, use_quic, draft)
        _op("POST", destination=_URI, timeout_ms=60_000)
        late = await _connect(stack, port, use_quic, draft)
        await _until(lambda: late.goaway_received, 5)
        _op("DELETE")
        await asyncio.sleep(0.8)
        assert not late._close_err
        got = await _subscribe(late)
        await _until(lambda: got, 5)


@requires_certs
@pytest.mark.parametrize("draft", [16, 22])
async def test_a_cancelled_drain_leaves_the_next_one_alone(
        draft, relay_tables):  # noqa: F811
    """A client whose SETUP spans both: it is refused everything."""
    async with _draining_relay(True, draft) as (port, stack):
        srv, drains = relay._drain_args[0][0], []
        adopt = srv._adopt

        def drain_anew(session):
            adopt(session)
            if not drains:
                drains.append(relay._draining)
                _op("DELETE")
                _op("POST", destination=_URI, timeout_ms=60_000)
                drains.append(relay._draining)
            return session
        srv._adopt = drain_anew
        _op("POST", destination=_URI, timeout_ms=60_000)
        late = await _connect(stack, port, True, draft)
        await _until(lambda: late.goaway_received, 5)
        assert [d.redirected for d in drains] == [0, 1]
        with pytest.raises(MOQTRequestError):
            await _announce(late)


@requires_certs
async def test_a_second_request_changes_nothing(relay_tables):  # noqa: F811
    async with _draining_relay(True, 22) as (port, stack):
        await _publish_and_subscribe(stack, port, True, 22)
        first = _op("POST", destination=_URI, timeout_ms=60_000)
        again = _op("POST", destination="moqt://c.example/", timeout_ms=1)
        assert again["destination"] == _URI and again["sessions"] == 2
        assert again["remaining_ms"] > 50_000 and first["sessions"] == 2
        assert _op("DELETE") == _op("DELETE") == {"state": "accepting"}


@pytest.mark.parametrize("body, error", [
    (b"{", "not JSON"),
    (b"[]", "not a JSON object"),
    (b'{"service": "live"}', "unknown field 'service'"),
    (b'{"timeout_ms": 0}', "timeout_ms: 1 to 86400000"),
    (b'{"timeout_ms": 86400001}', "timeout_ms"),
    (b'{"timeout_ms": true}', "timeout_ms"),
    (b'{"timeout_ms": "5"}', "timeout_ms"),
    (b'{"destination": 5}', "a string"),
    (b'{"destination": "relay-b:4433"}', "a moqt:// or https:// URI"),
    (b'{"destination": "http://b.example/"}', "a moqt:// or https:// URI"),
    (b'{"destination": "moqt://"}', "with a host"),
    (b'{"destination": "moqt://b.example:port/"}', "a valid URI"),
    (b'{"destination": "moqt://u:p@b.example/"}', "without credentials"),
    (b'{"destination": "moqt://b.example/#x"}', "without a fragment"),
    (b'{"destination": "moqt://b.example/a b"}', "printable ASCII"),
    (b'{"destination": "moqt://b.example/%s"}' % (b"x" * 8192), "8192"),
])
async def test_a_bad_request_starts_no_drain(body, error, monkeypatch):
    monkeypatch.setattr(relay, "_drain_args", ((object(),), "", 5.0))
    status, report = relay._drain_op("POST", body)
    assert status == "400 Bad Request" and error in report["error"], report
    assert relay._draining is None


async def test_the_defaults_are_the_shutdown_options(monkeypatch):
    monkeypatch.setattr(relay, "_drain_args", ((object(),), _URI, 7.0))
    assert relay._drain_request(b"") == (_URI, 7.0)
    assert relay._drain_request(b'{"destination": ""}') == ("", 7.0)
    assert relay._drain_request(b'{"timeout_ms": 30000}') == (_URI, 30.0)


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
async def test_no_drain_while_starting_or_stopping(method):
    assert not relay._drain_args[0]
    status, report = relay._drain_op(method, b"")
    assert status == "409 Conflict" and "stopping" in report["error"]


@pytest.mark.parametrize("header, status", [
    ("Transfer-Encoding: chunked", 400), ("Content-Length: -1", 400),
    ("Content-Length: x", 400), ("Content-Length: 99999", 413)])
async def test_a_body_that_is_not_read_starts_no_drain(
        header, status, socks, monkeypatch):
    monkeypatch.setattr(relay, "_drain_args", ((object(),), "", 5.0))
    server = await asyncio.start_unix_server(relay._on_control, socks("r"))
    async with server:
        r, w = await asyncio.open_unix_connection(socks("r"))
        w.write(f"POST /drain HTTP/1.1\r\n{header}\r\n\r\n".encode())
        assert int((await r.read()).split()[1]) == status
        w.close()
    assert relay._draining is None


# -- the relay process ---------------------------------------------------

@requires_certs
@pytest.mark.parametrize("quic", [True, False], ids=["quic", "wt"])
async def test_sigterm_during_a_drain(
        net, quic, socks, relay_tables):  # noqa: F811
    """The relay stops within --drain-timeout, without a second GOAWAY."""
    sock = socks("a")
    a = net.relay("a", "--control", sock, "--drain-timeout", 1)
    async with contextlib.AsyncExitStack() as stack:
        _pub, sub, _got = await _publish_and_subscribe(
            stack, net.port["a"], quic, 22)
        seen = []
        sub.on_goaway = lambda msg, rid: seen.append(msg)
        await _http(sock, "POST", {"destination": _URI,
                                   "timeout_ms": 60_000})
        await _until(lambda: seen, 5)
        a.send_signal(signal.SIGTERM)
        assert await asyncio.to_thread(a.wait, 5) == 0, net.log("a")
        await asyncio.wait_for(sub.async_closed(), 2)
    assert len(seen) == 1
    assert sub._close_err[0] == SessionCloseCode.GOAWAY_TIMEOUT
    assert "Traceback" not in net.log("a"), net.log("a")


@requires_certs
@pytest.mark.parametrize("destination", [_URI, ""], ids=["on", "refused"])
async def test_the_watchdog_waits_out_a_drain(
        net, destination, socks):  # noqa: F811
    sock = socks("a")
    a = net.relay("a", "--control", sock, "--watchdog", 0.5)
    await _http(sock, "POST", {"destination": destination})
    await asyncio.sleep(0.5 * (relay.WATCHDOG_MISSES + 4))
    assert a.poll() is None, net.log("a")
    _, report = await _http(sock, "GET")
    assert report["state"] == "drained", report
    await _http(sock, "DELETE")
    await asyncio.sleep(2.0)
    assert a.poll() is None and "self-probes failed" not in net.log("a"), \
        net.log("a")


# -- fabric links --------------------------------------------------------

@requires_certs
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_fabric_links_stay_up(use_quic, monkeypatch):
    """A peer goes on receiving a local publisher's tracks through a drain
    and after its cancel, on the same link."""
    from aiomoqt.tests import test_relay_moq_fabric as fab
    built, build = [], relay._build_server
    monkeypatch.setattr(relay, "_build_server", lambda *a, **kw: (
        built.append(build(*a, **kw)) or built[-1]))
    port, fport = free_udp_port(), free_udp_port()
    async with fab._relay(port, use_quic, fabric_port=fport) as (
            fabric, connect):
        monkeypatch.setattr(relay, "_drain_args", (tuple(built), "", 5.0))
        pub = await connect()
        for n in fab.NAMES:
            await fab.PublishedTrack(
                pub, namespace=fab.NS, trackname=n, object_size=300,
                group_size=10, rate=100).publish(
                    announce_namespace=False, publish_track=True)
        await fab.until_published(fab.NS, fab.NAMES)
        far = fab._pub_node(fport)
        async with far:
            sinks = {n: fab._Sink() for n in fab.NAMES}
            for n in fab.NAMES:
                far.pull(fab.NS, n, sinks[n])
            (link,) = await _links(far)
            for method in ("POST", "DELETE"):
                await _until(lambda: all(len(s.got) > 20
                                         for s in sinks.values()), 5)
                _op(method)
                had = {n: len(s.got) for n, s in sinks.items()}
                await _until(lambda: all(len(s.got) > had[n] + 50
                                         for n, s in sinks.items()), 5)
                assert await _links(far) == [link]
            for s in sinks.values():
                fab._no_dups(s.got)
                fab._complete(s.got[:-10], per=10)


async def _links(node):
    await _until(lambda: node.connected(), 5)
    return [s.id for s in node.connected()]
