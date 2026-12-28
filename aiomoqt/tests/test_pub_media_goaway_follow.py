"""pub_media --reconnect at a relay's GOAWAY. --goaway-follow decides where
it may go; a move dials the relay named and leaves the old one once the new
one has answered every track; a GOAWAY it does not follow, or a move that
fails, leaves the old relay before the deadline and redials the run's relay:
the URL given, or the relay moved to once that move has lasted. A move lost
or sent GOAWAY sooner goes back to the relay it left. The relays run in this
process: one set of tables behind several listeners."""
import asyncio
import contextlib
import json
import time

import pytest

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests.test_pub_media_frindell import _argv
from aiomoqt.tests.test_pub_media_service import _until
from aiomoqt.tests.test_relay_goaway_drain import _clear_relay, _connect
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.tools import pub_media
from aiomoqt.track import PublishedTrack
from aiomoqt.types import (
    MOQTRequestError, RequestErrorCode, SessionCloseCode,
)
from aiomoqt.utils.url import (
    goaway_host_allowed, goaway_targets, local_address, parse_goaway_follow,
    parse_relay_url, url_origin,
)

_BASE_PORT = 41200
_NS = "goaway/follow"


# -- --goaway-follow -----------------------------------------------------------

@pytest.mark.parametrize("value, follow", [
    ("any", None), ("ANY", None), ("none", ()),
    ("Relay.Example., *.Example.net", ("relay.example", "*.example.net")),
    ("192.0.2.1,[2001:DB8::1]", ("192.0.2.1", "2001:db8::1")),
])
def test_the_list_parses(value, follow):
    assert parse_goaway_follow(value) == follow


@pytest.mark.parametrize("value", [
    "", "a.example,,b.example", "*", "*.", "any,a.example", "a*.example",
    "a b", "*.192.0.2.1", "a.example/x"])
def test_a_bad_list_is_refused(value):
    with pytest.raises(ValueError):
        parse_goaway_follow(value)


def test_the_option_needs_reconnect(monkeypatch, capsys):
    url = "moqt://localhost:1/"
    with pytest.raises(SystemExit) as e:
        _argv(monkeypatch, "pub_media", url, "--goaway-follow", "none")
    assert e.value.code == 2
    assert "--goaway-follow needs --reconnect" in capsys.readouterr().err
    with pytest.raises(SystemExit) as e:
        _argv(monkeypatch, "pub_media", url, "--reconnect",
              "--goaway-follow", "*")
    assert e.value.code == 2
    assert _argv(monkeypatch, "pub_media", url,
                 "--reconnect").goaway_follow is None


_LIST = ("relay.example", "*.example.net", "192.0.2.1", "2001:db8::1")


@pytest.mark.parametrize("host, allowed", [
    ("relay.example", True), ("RELAY.Example.", True),
    ("x.relay.example", False), ("a.example.net", True),
    ("a.b.example.net", True), ("example.net", False),
    ("aexample.net", False), ("192.0.2.1", True), ("192.0.2.10", False),
    ("2001:0db8:0::1", True)])
def test_hosts_allowed(host, allowed):
    assert goaway_host_allowed(host, _LIST) is allowed
    assert goaway_host_allowed(host, None)
    assert not goaway_host_allowed(host, ())


@pytest.mark.parametrize("host, local", [
    ("127.0.0.1", True), ("10.1.2.3", True), ("172.16.0.1", True),
    ("192.168.1.1", True), ("169.254.0.1", True), ("::1", True),
    ("fe80::1", True), ("fd00::1", True), ("::ffff:10.0.0.1", True),
    ("0.0.0.0", True), ("8.8.8.8", False), ("2606:4700::1111", False),
    ("relay.example", None)])
def test_local_addresses(host, local):
    assert local_address(host) is local


async def test_names_that_resolve_local():
    assert await pub_media._is_local("localhost")
    assert await pub_media._is_local("127.0.0.1")
    assert not await pub_media._is_local("8.8.8.8")


def test_the_addresses_named():
    assert goaway_targets("moqt://B.example:4433/moq?t=1",
                          "https://a.example/") == [
        "https://B.example:4433/moq?t=1", "moqt://B.example:4433/moq?t=1"]
    assert goaway_targets("", "https://a.example/") == []
    assert goaway_targets("relay is going away", "moqt://a.example/") == []
    assert url_origin("moqt://B.example:4433/moq?token=x") == (
        "moqt://b.example:4433")
    assert url_origin("https://[2001:db8::1]/moq") == (
        "https://[2001:db8::1]:443")


async def test_what_is_declined(monkeypatch):
    local = {"relay.example": False, "inside.example": True,
             "lab.example": True}

    async def is_local(host):
        return local.get(host, False)
    monkeypatch.setattr(pub_media, "_is_local", is_local)
    args = _argv(monkeypatch, "pub_media", "moqt://relay.example/",
                 "moqt://other.example:4433/", "--reconnect")
    eps = [pub_media._Endpoint(u, parse_relay_url(u), args, False)
           for u in args.url]
    ep = eps[0]

    async def why(target, follow):
        return await pub_media._declines(ep, target, eps, follow)
    assert await why("https://next.example/", None) is None
    assert await why("https://OTHER.example:4433/x", None) == (
        "this run publishes there already")
    assert await why("https://other.example/", None) is None
    assert await why("https://next.example/", ()) == "host not allowed"
    assert await why("https://next.example/", ("*.example",)) is None
    assert await why("https://inside.example/", ("*.example",)) == (
        "local address")
    assert await why("https://inside.example/", None) is None
    ep._home = "moqt://lab.example/"
    assert await why("https://inside.example/", ("*.example",)) is None


def test_a_move_that_lasts_becomes_the_relay_redialled(monkeypatch):
    a, b, b_wt = "moqt://a.example/", "moqt://b.example/", "https://b.example/"
    args = _argv(monkeypatch, "pub_media", a, "--reconnect")
    ep = pub_media._Endpoint(a, parse_relay_url(a), args, False)
    ep.url, ep.urls = b, [b, b_wt, a]
    ep.moved = (time.monotonic(), a, None)
    assert ep.home == a
    assert ep.moved is not None
    ep.moved = (time.monotonic() - pub_media._SETTLED_S, a, None)
    assert ep.home == b
    assert ep.moved is None
    assert ep.urls == [b, b_wt]


# -- relays in this process ----------------------------------------------------

@pytest.fixture
def relay_tables():
    _clear_relay()
    yield
    _clear_relay()


def _url(port, quic):
    return f"{'moqt' if quic else 'https'}://localhost:{port}/"


async def _serve(port, quic, draft):
    srv = relay._build_server("localhost", port, CERT, KEY, use_quic=quic,
                              draft=draft)
    for _ in range(40):
        try:
            return srv, await srv.serve()
        except OSError:
            await asyncio.sleep(0.05)
    return srv, await srv.serve()


async def _close(servers):
    for srv, handle in servers:
        await srv.close_sessions()
        handle.close()


def _refuse(monkeypatch, names=None, times=None):
    """Relays built from now on refuse a PUBLISH of `names` (every track
    for None), the first `times` times (always for None)."""
    orig = relay._on_publish
    seen = {}

    async def on_publish(session, msg):
        name = msg.track_name
        name = name.decode() if isinstance(name, bytes) else name
        n = seen[name] = seen.get(name, 0) + 1
        if (names is None or name in names) and (times is None
                                                 or n <= times):
            relay._refuse_publish(session, msg, "refused in test",
                                  code=RequestErrorCode.UNAUTHORIZED)
            return
        await orig(session, msg)
    monkeypatch.setattr(relay, "_on_publish", on_publish)


def _drain(srv, uri, timeout, monkeypatch=None):
    """Drain `srv` to `uri`; with `monkeypatch`, clients that connect
    meanwhile are sent on too (as POST /drain does)."""
    d = relay._Drain([srv], uri, timeout, relay._shutdown_reason(uri),
                     redirect=monkeypatch is not None)
    if monkeypatch is not None:
        monkeypatch.setattr(relay, "_draining", d)
    d.start("test")
    return d


def _drops(monkeypatch):
    """How many sessions the run publishes on as each is dropped."""
    seen = []
    drop = pub_media.FanoutPublisher.drop

    def spy(self, session):
        seen.append(len(self.sessions))
        return drop(self, session)
    monkeypatch.setattr(pub_media.FanoutPublisher, "drop", spy)
    return seen


class _Run:
    """pub_media.run() here, with its events and human output."""

    def __init__(self, monkeypatch, capsys, *argv):
        self.capsys = capsys
        self.out = self.err = ""
        args = _argv(monkeypatch, "pub_media", *argv, "-k", "--stats", "0",
                     "-N", _NS, "--reconnect", "--stats-json")
        self.task = asyncio.ensure_future(pub_media.run(args))

    def _take(self):
        got = self.capsys.readouterr()
        self.out += got.out
        self.err += got.err

    def events(self, kind=None):
        self._take()
        events = [json.loads(ln[len("@mtt "):])
                  for ln in self.out.splitlines() if ln.startswith("@mtt ")]
        return [e for e in events if kind is None or e["event"] == kind]

    def text(self):
        self._take()
        return self.err

    async def until(self, cond, timeout=15.0):
        with contextlib.suppress(AssertionError):
            await _until(lambda: cond() or self.task.done(), timeout)
        assert cond(), self.text() + "\n" + self.out

    async def end(self, timeout=30.0):
        await asyncio.wait_for(self.task, timeout)
        self._take()

    async def stop(self):
        if not self.task.done():
            self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)
        self._take()


# -- PublishedTrack.answered() ------------------------------------------------

@requires_certs
@pytest.mark.parametrize("draft", [16, 18, 22])
async def test_the_answer_to_a_publish(relay_tables, monkeypatch, draft):
    port = _BASE_PORT + {16: 0, 18: 1, 22: 2}[draft]
    _refuse(monkeypatch, {"refused"})
    servers = [await _serve(port, True, draft)]
    try:
        async with contextlib.AsyncExitStack() as stack:
            s = await _connect(stack, port, True, draft)
            ok, no, quiet = (
                PublishedTrack(s, namespace=("ans",), trackname=name,
                               object_size=64, group_size=4, rate=10)
                for name in ("ok", "refused", "quiet"))
            quiet.attach()
            await asyncio.wait_for(quiet.answered(s, 5.0), 0.5)
            await ok.publish(session=s)
            await no.publish(session=s)
            await ok.answered(s, 5.0)
            with pytest.raises(MOQTRequestError) as e:
                await no.answered(s, 1.0)
    finally:
        await _close(servers)
    if draft == 16:
        # No word of the refusal reaches the track.
        assert e.value.response is None
    else:
        assert e.value.response is not None
        assert "refused in test" in e.value.reason


# -- moves ----------------------------------------------------------------------

@requires_certs
@pytest.mark.parametrize("draft, quic", [
    (16, True), (18, False), (22, True), (22, False)],
    ids=["d16-quic", "d18-wt", "d22-quic", "d22-wt"])
async def test_a_move_dials_first_and_leaves_once_answered(
        relay_tables, monkeypatch, capsys, draft, quic):
    port = _BASE_PORT + 10 + 2 * (draft - 16) + (not quic) * 20
    a_url, b_url = _url(port, quic), _url(port + 1, quic)
    servers = [await _serve(port, quic, draft),
               await _serve(port + 1, quic, draft)]
    drops = _drops(monkeypatch)
    run = _Run(monkeypatch, capsys, a_url, "--draft", str(draft), "-t", "5",
               "--goaway-follow", "localhost")
    try:
        await run.until(lambda: run.events("ready"))
        drain = _drain(servers[0][0], b_url, 3.0)
        await run.until(lambda: run.events("endpoint_up"))
        await asyncio.wait_for(drain.gone.wait(), 3.5)
        assert not drain.forced
        await run.end()
    finally:
        await run.stop()
        await _close(servers)
    assert run.events("goaway") == [{
        "event": "goaway", "url": a_url, "to": url_origin(b_url),
        "action": "followed", "timeout_ms": 0 if draft == 16 else 3000}]
    # The new session was publishing when the old one was dropped.
    assert drops[0] == 2, drops
    assert [e["event"] for e in run.events()] == [
        "ready", "goaway", "endpoint_lost", "endpoint_up", "done"]
    assert run.events("endpoint_up")[0]["url"] == b_url
    assert run.events("done")[0]["reason"] == "duration"


@requires_certs
@pytest.mark.parametrize("follow, draft, quic", [
    ("none", 18, True), ("other.example,*.example.net", 22, False)],
    ids=["none-d18-quic", "list-d22-wt"])
async def test_a_host_not_allowed_is_declined(
        relay_tables, monkeypatch, capsys, follow, draft, quic):
    port = _BASE_PORT + 60 + 2 * (draft - 16)
    a_url, b_url = _url(port, quic), _url(port + 1, quic)
    servers = [await _serve(port, quic, draft),
               await _serve(port + 1, quic, draft)]
    run = _Run(monkeypatch, capsys, a_url, "--draft", str(draft), "-t", "8",
               "--goaway-follow", follow)
    try:
        await run.until(lambda: run.events("ready"))
        drain = _drain(servers[0][0], b_url, 2.0)
        await run.until(lambda: run.events("goaway"))
        await asyncio.wait_for(drain.gone.wait(), 2.5)
        assert not drain.forced
        assert not servers[1][0]._live
        drain.cancel()
        await run.until(lambda: run.events("endpoint_up"), 10)
        await run.end()
    finally:
        await run.stop()
        await _close(servers)
    assert run.events("goaway") == [{
        "event": "goaway", "url": a_url, "to": url_origin(b_url),
        "action": "declined", "timeout_ms": 2000,
        "reason": "host not allowed"}]
    assert run.events("endpoint_up")[0]["url"] == a_url


@requires_certs
async def test_a_relay_the_run_publishes_to_is_declined(
        relay_tables, monkeypatch, capsys):
    port = _BASE_PORT + 80
    a_url, b_url = _url(port, True), _url(port + 1, True)
    servers = [await _serve(port, True, 22), await _serve(port + 1, True, 22)]
    run = _Run(monkeypatch, capsys, a_url, b_url, "--draft", "22", "-t", "8")
    try:
        await run.until(lambda: run.events("ready"))
        assert len(servers[1][0]._live) == 1
        drain = _drain(servers[0][0], b_url, 2.0)
        await run.until(lambda: run.events("goaway"))
        await asyncio.wait_for(drain.gone.wait(), 2.5)
        assert len(servers[1][0]._live) == 1
        drain.cancel()
        await run.until(lambda: run.events("endpoint_up"), 10)
        await run.end()
    finally:
        await run.stop()
        await _close(servers)
    assert [(e["action"], e["reason"]) for e in run.events("goaway")] == [
        ("declined", "this run publishes there already")]
    assert run.events("endpoint_up")[0]["url"] == a_url


@requires_certs
async def test_tracks_refused_at_a_move_are_offered_again(
        relay_tables, monkeypatch, capsys):
    port = _BASE_PORT + 90
    a_url, b_url = _url(port, False), _url(port + 1, False)
    servers = [await _serve(port, False, 18)]
    _refuse(monkeypatch, {"audio"}, times=1)
    servers.append(await _serve(port + 1, False, 18))
    run = _Run(monkeypatch, capsys, a_url, "--draft", "18", "-t", "6",
               "--goaway-follow", "localhost")
    try:
        await run.until(lambda: run.events("ready"))
        _drain(servers[0][0], b_url, 3.0)
        await run.until(lambda: run.events("endpoint_up"))
        await run.until(lambda: f"{b_url}: audio accepted" in run.text(), 5)
        await run.end()
    finally:
        await run.stop()
        await _close(servers)
    (gw,) = run.events("goaway")
    assert (gw["action"], gw["refused"]) == ("followed", ["audio"])


@requires_certs
@pytest.mark.parametrize("draft", [16, 22])
async def test_a_move_refused_everything_comes_back(
        relay_tables, monkeypatch, capsys, draft):
    monkeypatch.setattr(pub_media, "_ANSWER_S", 1.0)
    port = _BASE_PORT + 100 + 2 * (draft - 16)
    a_url, b_url = _url(port, True), _url(port + 1, True)
    servers = [await _serve(port, True, draft)]
    _refuse(monkeypatch)
    servers.append(await _serve(port + 1, True, draft))
    run = _Run(monkeypatch, capsys, a_url, "--draft", str(draft), "-t", "8",
               "--goaway-follow", "localhost")
    try:
        await run.until(lambda: run.events("ready"))
        drain = _drain(servers[0][0], b_url, 3.0)
        await run.until(lambda: run.events("goaway"))
        await asyncio.wait_for(drain.gone.wait(), 3.5)
        assert not drain.forced
        drain.cancel()
        await run.until(lambda: run.events("endpoint_up"), 10)
        await run.end()
    finally:
        await run.stop()
        await _close(servers)
    assert [(e["action"], e["reason"]) for e in run.events("goaway")] == [
        ("came_back", "every track refused")]
    assert run.events("endpoint_up")[0]["url"] == a_url


@requires_certs
@pytest.mark.parametrize("follow", ["localhost", "none"])
async def test_a_goaway_with_no_timeout(relay_tables, monkeypatch, capsys,
                                        follow):
    port = _BASE_PORT + 120 + 2 * (follow == "none")
    a_url, b_url = _url(port, True), _url(port + 1, True)
    servers = [await _serve(port, True, 22), await _serve(port + 1, True, 22)]
    run = _Run(monkeypatch, capsys, a_url, "--draft", "22", "-t", "6",
               "--goaway-follow", follow)
    try:
        await run.until(lambda: run.events("ready"))
        (s,) = servers[0][0]._live
        t0 = time.monotonic()
        s.goaway(b_url, timeout=0)
        await run.until(lambda: run.events("endpoint_lost"))
        left = time.monotonic() - t0
        await run.until(lambda: run.events("endpoint_up"), 10)
        await run.end()
    finally:
        await run.stop()
        await _close(servers)
    (gw,) = run.events("goaway")
    assert gw["timeout_ms"] == 0
    if follow == "none":
        assert gw["action"] == "declined"
        assert left < 0.5, left
        assert run.events("endpoint_up")[0]["url"] == a_url
    else:
        assert gw["action"] == "followed"
        assert left < pub_media._DIAL_TIMEOUT_S, left
        assert run.events("endpoint_up")[0]["url"] == b_url


@requires_certs
async def test_a_goaway_at_each_redial_grows_the_backoff(
        relay_tables, monkeypatch, capsys):
    """The relay drains and sends on every client that comes back."""
    port = _BASE_PORT + 130
    a_url, b_url = _url(port, True), _url(port + 1, True)
    servers = [await _serve(port, True, 18), await _serve(port + 1, True, 18)]
    run = _Run(monkeypatch, capsys, a_url, "--draft", "18", "-t", "30",
               "--goaway-follow", "none")
    seen = []
    try:
        await run.until(lambda: run.events("ready"))
        _drain(servers[0][0], b_url, 1.0, monkeypatch)

        def more():
            n = len(run.events("goaway"))
            if n > len(seen):
                seen.extend([time.monotonic()] * (n - len(seen)))
            return n >= 4
        await run.until(more, 20)
    finally:
        await run.stop()
        await _close(servers)
    assert all(e["action"] == "declined" for e in run.events("goaway"))
    gaps = [b - a for a, b in zip(seen[1:], seen[2:])]
    assert gaps[1] > gaps[0] + 1.0, gaps


@requires_certs
async def test_a_move_lost_soon_after_comes_back(relay_tables, monkeypatch,
                                                 capsys):
    port = _BASE_PORT + 140
    a_url, b_url = _url(port, True), _url(port + 1, True)
    servers = [await _serve(port, True, 22), await _serve(port + 1, True, 22)]
    run = _Run(monkeypatch, capsys, a_url, "--draft", "22", "-t", "8",
               "--goaway-follow", "localhost")
    try:
        await run.until(lambda: run.events("ready"))
        drain = _drain(servers[0][0], b_url, 2.0)
        await run.until(lambda: run.events("endpoint_up"))
        await asyncio.wait_for(drain.gone.wait(), 2.5)
        drain.cancel()
        await servers[1][0].close_sessions()
        await run.until(lambda: len(run.events("endpoint_up")) == 2, 10)
        await run.end()
    finally:
        await run.stop()
        await _close(servers)
    assert [(e["action"], e.get("reason")) for e in run.events("goaway")] == [
        ("followed", None), ("came_back", "lost soon after")]
    assert [e["url"] for e in run.events("endpoint_up")] == [b_url, a_url]


_SOON = ["nothing", "not allowed", "allowed"]


@requires_certs
@pytest.mark.parametrize("named", _SOON)
async def test_a_goaway_soon_after_a_move_goes_back(relay_tables, monkeypatch,
                                                    capsys, named):
    port = _BASE_PORT + 150 + 3 * _SOON.index(named)
    a_url, b_url, c_url = (_url(port + i, True) for i in range(3))
    servers = [await _serve(port + i, True, 22) for i in range(3)]
    uri = {"nothing": "", "not allowed": "moqt://other.example:4433/",
           "allowed": c_url}[named]
    run = _Run(monkeypatch, capsys, a_url, "--draft", "22", "-t", "10",
               "--goaway-follow", "localhost")
    try:
        await run.until(lambda: run.events("ready"))
        drain = _drain(servers[0][0], b_url, 2.0)
        await run.until(lambda: run.events("endpoint_up"))
        await asyncio.wait_for(drain.gone.wait(), 2.5)
        drain.cancel()
        (s,) = servers[1][0]._live
        s.goaway(uri, timeout=1000)
        await run.until(lambda: len(run.events("endpoint_up")) == 2, 10)
        await run.end()
    finally:
        await run.stop()
        await _close(servers)
    assert [(e["action"], e.get("reason")) for e in run.events("goaway")] == [
        ("followed", None), ("came_back", "GOAWAY soon after")]
    back = run.events("goaway")[1]
    assert (back["url"], back["to"], back["timeout_ms"]) == (
        a_url, url_origin(b_url), 2000)
    assert [e["url"] for e in run.events("endpoint_up")] == [b_url, a_url]


_LASTS = ["lost", "nothing", "not allowed"]


@requires_certs
@pytest.mark.parametrize("then", _LASTS)
async def test_a_move_that_lasts_is_redialled(relay_tables, monkeypatch,
                                              capsys, then):
    monkeypatch.setattr(pub_media, "_SETTLED_S", 1.0)
    port = _BASE_PORT + 170 + 2 * _LASTS.index(then)
    a_url, b_url = _url(port, True), _url(port + 1, True)
    servers = [await _serve(port, True, 22), await _serve(port + 1, True, 22)]
    run = _Run(monkeypatch, capsys, a_url, "--draft", "22", "-t", "10",
               "--goaway-follow", "localhost")
    try:
        await run.until(lambda: run.events("ready"))
        drain = _drain(servers[0][0], b_url, 2.0)
        await run.until(lambda: run.events("endpoint_up"))
        await asyncio.wait_for(drain.gone.wait(), 2.5)
        drain.cancel()
        await asyncio.sleep(1.5)
        (s,) = servers[1][0]._live
        if then == "lost":
            s.close(SessionCloseCode.NO_ERROR, "lost in test")
        else:
            s.goaway("" if then == "nothing" else "moqt://other.example/",
                     timeout=1000)
        await run.until(lambda: len(run.events("endpoint_up")) == 2, 10)
        await run.end()
    finally:
        await run.stop()
        await _close(servers)
    assert [(e["action"], e.get("reason")) for e in run.events("goaway")] == [
        ("followed", None),
        *{"lost": [], "nothing": [("redial", None)],
          "not allowed": [("declined", "host not allowed")]}[then]]
    assert [e["url"] for e in run.events("endpoint_up")] == [b_url, b_url]


@requires_certs
async def test_a_failed_second_move_goes_back_one_step(
        relay_tables, monkeypatch, capsys):
    monkeypatch.setattr(pub_media, "_SETTLED_S", 1.0)
    monkeypatch.setattr(pub_media, "_ANSWER_S", 1.0)
    port = _BASE_PORT + 180
    a_url, b_url, c_url = (_url(port + i, True) for i in range(3))
    servers = [await _serve(port, True, 22), await _serve(port + 1, True, 22)]
    _refuse(monkeypatch)
    servers.append(await _serve(port + 2, True, 22))
    run = _Run(monkeypatch, capsys, a_url, "--draft", "22", "-t", "12",
               "--goaway-follow", "localhost")
    try:
        await run.until(lambda: run.events("ready"))
        drain = _drain(servers[0][0], b_url, 2.0)
        await run.until(lambda: run.events("endpoint_up"))
        await asyncio.wait_for(drain.gone.wait(), 2.5)
        drain.cancel()
        await asyncio.sleep(1.5)
        drain = _drain(servers[1][0], c_url, 3.0)
        await run.until(lambda: len(run.events("goaway")) == 2)
        await asyncio.wait_for(drain.gone.wait(), 3.5)
        drain.cancel()
        await run.until(lambda: len(run.events("endpoint_up")) == 2, 10)
        await run.end()
    finally:
        await run.stop()
        await _close(servers)
    assert [(e["action"], e.get("reason")) for e in run.events("goaway")] == [
        ("followed", None), ("came_back", "every track refused")]
    back = run.events("goaway")[1]
    assert (back["url"], back["to"]) == (b_url, url_origin(c_url))
    assert [e["url"] for e in run.events("endpoint_up")] == [b_url, b_url]
