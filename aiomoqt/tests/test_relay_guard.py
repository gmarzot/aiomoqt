"""aiomoqt-relay --guard: per-address limits and the access file.

Unit tests drive RelayGuard with fake sessions and clocks; loopback tests
run the relay over raw QUIC and WebTransport with the loopback exemption
lifted, so 127.0.0.1 counts as a client address."""
import asyncio
import contextlib
import ipaddress
import itertools
import logging
import os
import random
from collections import Counter
from types import SimpleNamespace

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.messages import (Fetch, Publish, PublishNamespace, Subscribe,
                              SubscribeNamespace)
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.tools import relay_guard as g
from aiomoqt.track import PublishedTrack, SubscribedTrack
from aiomoqt.types import (MOQTException, MOQTRequestError, RequestErrorCode,
                           SessionCloseCode)

from aiomoqt.tests._certs import CERT, KEY, requires_certs


class Clock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def _session(host="203.0.113.5", port=1234, **kw):
    return SimpleNamespace(peer_address=(host, port), _track_aliases={},
                           _rx_held_bytes=0, **kw)


def _guard(mode="on", **kw):
    clock = kw.pop("clock", Clock())
    return g.RelayGuard(mode, clock=clock, wall=clock, **kw)


def _write(path, text):
    """Replace `path` by rename, as relay-ban does."""
    tmp = f"{path}.new"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, path)


# -- addresses ---------------------------------------------------------------

@pytest.mark.parametrize("host,key", [
    ("198.51.100.7", "198.51.100.7"),
    ("::ffff:198.51.100.7", "198.51.100.7"),
    ("2001:db8:1:2:3:4:5:6", "2001:db8:1:2::/64"),
    ("fe80::1%eth0", "fe80::/64"),
])
def test_address_keys(host, key):
    assert g.addr_key(g.parse_ip(host)) == key


@pytest.mark.parametrize("host", [None, "", "not-an-ip", "300.1.1.1"])
def test_unparseable_hosts_are_not_keyed(host):
    assert g.parse_ip(host) is None
    assert _guard().admit_session(_session(host), {}) is None


def test_retry_interval_bounds():
    for wait in (0.0005, 0.25, 1.0):
        for _ in range(50):
            ms = g._retry_ms(wait)
            assert int(wait * 1000) + 1 <= ms <= int(wait * 1000) + 1 + \
                g.RETRY_JITTER_MS


# -- sessions -----------------------------------------------------------------

def test_starts_bucket_refills():
    clock = Clock()
    guard = _guard(clock=clock, max_connections=1 << 20)
    for i in range(g.STARTS_BURST):
        assert guard.admit_session(_session(port=i), {}) is None
    code, _ = guard.admit_session(_session(port=99999), {})
    assert code == SessionCloseCode.UNAUTHORIZED
    clock.t += 1.0 / g.STARTS_PER_S + 1e-6
    assert guard.admit_session(_session(port=99998), {}) is None
    assert guard.admit_session(_session(port=99997), {}) is not None
    assert guard.refused["starts"] == 2


def test_live_sessions_cap_and_close():
    guard = _guard(max_connections=128)
    assert guard.live_cap == 2
    a, b, c = _session(port=1), _session(port=2), _session(port=3)
    assert guard.admit_session(a, {}) is None
    assert guard.admit_session(b, {}) is None
    assert guard.admit_session(c, {})[0] == SessionCloseCode.UNAUTHORIZED
    # A refused session leaves nothing behind.
    assert id(c) not in guard._sessions
    assert guard.request_check(c) is None
    guard.session_closed(a)
    assert guard.admit_session(c, {}) is None
    # Another address has its own count.
    assert guard.admit_session(_session("198.51.100.9"), {}) is None


def test_observe_refuses_nothing_but_counts():
    clock = Clock()
    guard = _guard("observe", clock=clock, max_connections=64)
    sessions = [_session(port=i) for i in range(5)]
    for s in sessions:
        assert guard.admit_session(s, {}) is None
    assert guard.refused["sessions"] == 4
    check = guard.request_check(sessions[0])
    assert check is not None
    for _ in range(g.REQUESTS_BURST * 3):
        assert check(sessions[0], Subscribe.__new__(Subscribe)) is None
    assert guard.refused["request rate"] > 0
    assert guard.report()["mode"] == "observe"


def test_loopback_and_exempt_skip_all_counting():
    guard = _guard(max_connections=64, exempt=["192.0.2.1"])
    for host in ("127.0.0.1", "::1", "192.0.2.1", "::ffff:127.0.0.1"):
        for port in range(3):
            s = _session(host, port)
            assert guard.admit_session(s, {}) is None
            assert guard.request_check(s) is None
    assert not guard._ledger and not guard._sessions


# -- requests -----------------------------------------------------------------

def _msg(cls):
    return cls.__new__(cls)


def test_request_rate_per_session_and_address():
    clock = Clock()
    guard = _guard(clock=clock, max_connections=1 << 20)
    s = _session()
    guard.admit_session(s, {})
    check = guard.request_check(s)
    for _ in range(g.REQUESTS_BURST):
        assert check(s, _msg(Subscribe)) is None
    code, reason, retry = check(s, _msg(Subscribe))
    assert code == RequestErrorCode.EXCESSIVE_LOAD
    assert 1 <= retry - int(1000 / g.REQUESTS_PER_S) <= g.RETRY_JITTER_MS + 1
    clock.t += 1.0 / g.REQUESTS_PER_S + 1e-6
    assert check(s, _msg(Subscribe)) is None
    # The address's own bucket holds ADDR_FACTOR sessions' bursts.
    admitted = g.REQUESTS_BURST + 1
    for i in range(g.ADDR_FACTOR):
        o = _session(port=10 + i)
        guard.admit_session(o, {})
        for _ in range(g.REQUESTS_BURST):
            admitted += guard.admit_request(o, _msg(Subscribe)) is None
    refill = 1 / g.REQUESTS_PER_S * g.REQUESTS_PER_S * g.ADDR_FACTOR
    assert admitted == int(g.REQUESTS_BURST * g.ADDR_FACTOR + refill)


def test_concurrent_fetches():
    guard = _guard(max_connections=1 << 20)
    s = _session()
    guard.admit_session(s, {})
    # Admitted but never served (cancelled before its handler) holds nothing.
    for _ in range(g.FETCHES_PER_SESSION + 5):
        assert guard.admit_request(s, _msg(Fetch)) is None
    for _ in range(g.FETCHES_PER_SESSION):
        guard.fetch_started(s)
    assert guard.admit_request(s, _msg(Fetch))[0] == \
        RequestErrorCode.EXCESSIVE_LOAD
    guard.fetch_done(s)
    assert guard.admit_request(s, _msg(Fetch)) is None
    guard.session_closed(s)
    assert guard._ledger["203.0.113.5"].fetches == 0
    guard.fetch_done(s)


def test_publish_counts_toward_the_subscription_cap():
    counts = {}
    guard = _guard(max_connections=1 << 20, subscriptions_cap=4,
                   namespaces_cap=2,
                   counts=lambda s, exact=False: counts.get(id(s), (0, 0)))
    s = _session()
    guard.admit_session(s, {})
    counts[id(s)] = (3, 0)
    s._track_aliases = {1: 1}
    assert guard.admit_request(s, _msg(Publish))[0] == \
        RequestErrorCode.EXCESSIVE_LOAD
    s._track_aliases = {}
    assert guard.admit_request(s, _msg(Publish)) is None
    # Address totals: ADDR_FACTOR times the per-session caps.
    counts[id(s)] = (4 * g.ADDR_FACTOR, 2 * g.ADDR_FACTOR)
    assert guard.admit_request(s, _msg(Subscribe)) is not None
    assert guard.admit_request(s, _msg(SubscribeNamespace)) is not None


def test_counts_are_checked_again_before_refusing():
    seen = []

    def counts(s, exact=False):
        seen.append(exact)
        return (0, 0) if exact else (1 << 20, 1 << 20)
    guard = _guard(max_connections=1 << 20, counts=counts)
    s = _session()
    guard.admit_session(s, {})
    assert guard.admit_request(s, _msg(Subscribe)) is None
    assert True in seen


# -- access file --------------------------------------------------------------

_ACCESS = """
[[allow]]
ip = "203.0.113.5/32"
why = "home"

[[deny]]
ip = "198.51.100.0/24"
until = 2099-01-01T00:00:00Z
why = "reconnect loop"
firewall = true

[[deny]]
namespace = "free-iptv/**"

[publish]
open = ["moq-test/**"]

[[limit]]
namespace = "g5/**"
egress = "50M"
"""


def test_access_file_entries_and_precedence(tmp_path):
    path = tmp_path / "access.toml"
    _write(path, _ACCESS)
    guard = _guard(access_file=str(path), max_connections=64)
    assert (len(guard.allow), len(guard.deny), guard.rules_skipped) == (1, 1, 1)
    # Allow is exempt from the live cap too.
    for port in range(3):
        assert guard.admit_session(_session(port=port), {}) is None
    code, reason = guard.admit_session(_session("198.51.100.77"), {})
    assert code == SessionCloseCode.UNAUTHORIZED
    assert guard.deny.entries[0]["hits"] == 1
    assert guard.admit_session(_session("198.51.101.1"), {}) is None


def test_inline_entries_and_naive_until(tmp_path):
    path = tmp_path / "access.toml"
    _write(path, 'allow = [ { ip = "192.0.2.10/32" } ]\n'
                 'deny = [ { ip = "198.51.100.7", until = 2000-01-01T00:00:00 },'
                 ' { ip = "198.51.100.8/32", until = "2099-01-01T00:00:00Z" } ]\n')
    clock = Clock(946684800 - 1)  # 1999-12-31T23:59:59Z
    guard = _guard(access_file=str(path), clock=clock)
    assert guard.admit_session(_session("198.51.100.7"), {}) is not None
    clock.t += 2
    assert guard.admit_session(_session("198.51.100.7", 2), {}) is None
    assert guard.admit_session(_session("198.51.100.8"), {}) is not None
    assert guard.admit_session(_session("192.0.2.10"), {}) is None


def test_broken_file_keeps_the_previous_entries(tmp_path, caplog):
    path = tmp_path / "access.toml"
    _write(path, '[[deny]]\nip = "198.51.100.0/24"\n')
    guard = _guard(access_file=str(path))
    caplog.set_level(logging.WARNING, logger="aiomoqt.relay")
    for text in ('[[deny]\nip = "x', '[[deny]]\nip = "not-an-address"\n'):
        _write(path, text)
        assert guard.reload() is False
        assert len(guard.deny) == 1 and guard.rules_error
    assert len([r for r in caplog.records
                if r.levelno == logging.WARNING]) == 2
    _write(path, "")
    assert guard.reload() is True
    assert len(guard.deny) == 0 and guard.rules_error is None


def test_missing_file_means_no_entries(tmp_path):
    path = tmp_path / "access.toml"
    guard = _guard(access_file=str(path))
    assert not guard.deny
    _write(path, '[[deny]]\nip = "198.51.100.0/24"\n')
    assert guard.reload() and len(guard.deny) == 1
    os.unlink(path)
    assert guard.reload() and not guard.deny


def test_sweep_closes_denied_sessions(tmp_path):
    path = tmp_path / "access.toml"
    closed = []
    guard = _guard(access_file=str(path))
    s = _session(_close_session=lambda code, why: closed.append(code))
    t = _session("198.51.100.9",
                 _close_session=lambda code, why: closed.append(code))
    guard.admit_session(s, {})
    guard.admit_session(t, {})
    _write(path, '[[deny]]\nip = "203.0.113.0/24"\n')
    guard.tick()
    assert closed == [SessionCloseCode.UNAUTHORIZED]


def test_allowed_session_closed_once_allow_is_gone(tmp_path):
    path = tmp_path / "access.toml"
    closed = []
    _write(path, '[[allow]]\nip = "203.0.113.5/32"\n')
    guard = _guard(access_file=str(path))
    s = _session(_close_session=lambda code, why: closed.append(code))
    assert guard.admit_session(s, {}) is None
    assert guard.request_check(s) is None and not guard._ledger
    _write(path, '[[deny]]\nip = "203.0.113.0/24"\n')
    guard.tick()
    assert closed == [SessionCloseCode.UNAUTHORIZED]
    guard.session_closed(s)
    assert not guard._allowed


def test_expired_allow_lets_a_deny_close_without_a_file_change(tmp_path):
    path = tmp_path / "access.toml"
    clock = Clock(946684800 - 10)  # 1999-12-31T23:59:50Z
    closed = []
    _write(path, '[[allow]]\nip = "203.0.113.5/32"\n'
                 'until = 2000-01-01T00:00:00Z\n'
                 '[[deny]]\nip = "203.0.113.0/24"\n')
    guard = _guard(access_file=str(path), clock=clock)
    s = _session(_close_session=lambda code, why: closed.append(code))
    assert guard.admit_session(s, {}) is None
    guard.tick()
    assert not closed
    clock.t += 20
    guard.tick()
    assert closed == [SessionCloseCode.UNAUTHORIZED]


def test_eviction_keeps_the_address_being_admitted():
    guard = _guard(max_connections=1 << 30)
    for i in range(g.LEDGER_MAX):
        guard.admit_session(_session(str(ipaddress.ip_address("10.1.0.0") + i)),
                            {})
    new = _session("198.51.100.1")
    assert guard.admit_session(new, {}) is None
    assert guard._sessions[id(new)].entry is guard._ledger["198.51.100.1"]


def test_report_is_bounded_and_written_when_changed(tmp_path):
    clock = Clock()
    guard = _guard(clock=clock, status_dir=str(tmp_path),
                   max_connections=1 << 20)
    for i in range(g.TOP_ROWS + 20):
        guard.admit_session(_session(str(ipaddress.ip_address(
            "198.51.100.0") + i)), {})
    report = guard.tick()
    assert report is not None and len(report["top"]) == g.TOP_ROWS
    for _ in range(g.REPORT_TICKS):
        assert guard.tick() is None


def test_ledger_evicts_idle_addresses():
    guard = _guard(max_connections=1 << 20)
    live = _session("10.0.0.1")
    guard.admit_session(live, {})
    for i in range(g.LEDGER_MAX + 10):
        s = _session(str(ipaddress.ip_address("10.1.0.0") + i))
        guard.admit_session(s, {})
        guard.session_closed(s)
    assert len(guard._ledger) <= g.LEDGER_MAX
    assert "10.0.0.1" in guard._ledger


def test_held_bytes_bound_resets_the_largest_holder():
    resets = []

    def holder(host, held):
        s = _session(host)
        s._rx_held_bytes = held

        def reset(reason, s=s):
            freed, s._rx_held_bytes = s._rx_held_bytes, 0
            resets.append(host)
            return freed
        s.reset_largest_held_stream = reset
        return s
    guard = _guard(cache_bytes=8 * 1000, max_connections=1 << 20)
    small, big = holder("198.51.100.1", 300), holder("198.51.100.2", 900)
    for s in (small, big):
        guard.admit_session(s, {})
    guard.bound_held()
    assert resets == ["198.51.100.2"]
    observe = _guard("observe", cache_bytes=8 * 1000)
    other = holder("198.51.100.3", 5000)
    observe.admit_session(other, {})
    observe.bound_held()
    assert resets == ["198.51.100.2"] and observe.refused["held bytes"]


# -- protocol -------------------------------------------------------------------

def _stub_session(guard, draft=16):
    """A server session's admission paths, without a transport."""
    from aiomoqt import protocol as p
    from aiomoqt.context import profile_for

    class Stub:
        _admit_request = p._ADMISSION_PENDING
        _admission_refused = False
        _ADMITTED = p._MOQTSessionMixin._ADMITTED
        _admission_refusal = p._MOQTSessionMixin._admission_refusal
        _admit_session = p._MOQTSessionMixin._admit_session
        _refusal = staticmethod(p._MOQTSessionMixin._refusal)
        peer_address = ("203.0.113.5", 1)
        _track_aliases: dict = {}
        _rx_held_bytes = 0

        def __init__(self):
            self._profile = profile_for(draft)
            self._session = SimpleNamespace(admission=guard)
            self._moqt_session_closed = asyncio.Future(
                loop=asyncio.new_event_loop())
            self.closed = []

        def _close_session(self, *why):
            self.closed.append(why)
    return Stub()


def _setup(draft):
    from aiomoqt.messages import ClientSetup
    from aiomoqt.messages.d18 import Setup
    if draft == 16:
        msg = ClientSetup.__new__(ClientSetup)
        msg.parameters = {}
    else:
        msg = Setup.__new__(Setup)
        msg.options = {}
    return msg


def test_requests_pipelined_with_setup_are_checked(monkeypatch):
    """Admission decides as SETUP is parsed: requests parsed in the same
    read, before SETUP's handler runs, are checked."""
    from aiomoqt.messages import TrackStatus
    monkeypatch.setattr(g, "REQUESTS_BURST", 3)
    s = _stub_session(_guard(max_connections=1 << 20))
    assert s._admission_refusal(_setup(16)) is None
    handlers = []
    for rid in range(0, 10, 2):
        msg = TrackStatus.__new__(TrackStatus)
        msg.request_id = rid
        handlers.append(s._admission_refusal(msg))
    assert handlers[:3] == [None] * 3 and all(handlers[3:])


@pytest.mark.parametrize("draft", [16, 22])
def test_requests_after_a_refused_setup_are_dropped(draft, tmp_path):
    from aiomoqt import protocol as p
    path = tmp_path / "access.toml"
    _write(path, '[[deny]]\nip = "203.0.113.0/24"\n')
    s = _stub_session(_guard(access_file=str(path)), draft)
    assert s._admission_refusal(_setup(draft)) is p._dropped
    assert s.closed[0][0] == SessionCloseCode.UNAUTHORIZED
    for cls in (Subscribe, Publish, Fetch, SubscribeNamespace):
        msg = _msg(cls)
        msg.request_id = 0
        assert s._admission_refusal(msg) is p._dropped


# -- relay counters -------------------------------------------------------------

def _clear_relay():
    for table in (relay._announced, relay._announce_requests, relay._tracks,
                  relay._subscribing, relay._ds_held, relay._ns_held,
                  relay._sessions):
        table.clear()
    relay._cap_warned.clear()
    relay._ns_subs.clear()
    relay._track_subs.clear()


@pytest.fixture
def lift_loopback(monkeypatch):
    monkeypatch.setattr(g, "_loopback", lambda ip: False)
    _clear_relay()
    yield
    _clear_relay()


_BASE_PORT = 26700
_TRANSPORTS = pytest.mark.parametrize("use_quic", [True, False],
                                      ids=["quic", "wt"])
_DRAFTS = pytest.mark.parametrize("draft", [16, 18, 20, 22])
_D = {16: 0, 18: 1, 20: 2, 22: 3}
# EXCESSIVE_LOAD's wire value; d16 has no such code.
_TOO_MANY = {16: 0x0, 18: 0x9, 20: 0x9, 22: 0x9}


def _port(case, draft, use_quic):
    return _BASE_PORT + 8 * case + 2 * _D[draft] + (not use_quic)


@contextlib.asynccontextmanager
async def _relay(port, draft, use_quic, guard):
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft,
                                 admission=guard)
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
            connect.server = server
            connect.stack = stack
            yield connect
    finally:
        handle.close()


def _publish(pub, names, ns="guard/live"):
    for name in names:
        PublishedTrack(pub, namespace=ns, trackname=name, object_size=100,
                       group_size=10, rate=50).attach()


async def _receiving(sub, name, ns="guard/live"):
    got = []
    track = SubscribedTrack(sub, ns, name, on_object=lambda *_: got.append(1))
    await track.subscribe(timeout=5)
    for _ in range(100):
        if got:
            break
        await asyncio.sleep(0.05)
    assert got, f"no objects on {name}"
    return got


async def _settle(cond, tries=100):
    for _ in range(tries):
        if cond():
            return True
        await asyncio.sleep(0.05)
    return cond()


@requires_certs
@_TRANSPORTS
@_DRAFTS
async def test_second_session_refused_first_keeps_receiving(
        draft, use_quic, lift_loopback):
    guard = g.RelayGuard("on", max_connections=128,
                         counts=relay._session_counts)
    async with _relay(_port(0, draft, use_quic), draft, use_quic,
                      guard) as connect:
        pub = await connect()
        _publish(pub, ["a"])
        await pub.publish_namespace(namespace="guard/live", wait_response=True)
        sub = await connect()
        got = await _receiving(sub, "a")
        with pytest.raises(MOQTException) as refused:
            await connect()
        assert refused.value.error_code == SessionCloseCode.UNAUTHORIZED
        assert len(guard._sessions) == 2
        (entry,) = guard._ledger.values()
        assert entry.live == 2 and guard.refused["sessions"] == 1
        before = len(got)
        assert await _settle(lambda: len(got) > before + 5)


@requires_certs
@_TRANSPORTS
@_DRAFTS
async def test_request_burst_refused_then_retried(draft, use_quic,
                                                  lift_loopback, monkeypatch):
    monkeypatch.setattr(g, "REQUESTS_BURST", 3)
    monkeypatch.setattr(g, "REQUESTS_PER_S", 2.0)
    guard = g.RelayGuard("on", counts=relay._session_counts)
    async with _relay(_port(1, draft, use_quic), draft, use_quic,
                      guard) as connect:
        pub = await connect()
        names = [f"t{i}" for i in range(5)]
        _publish(pub, names)
        sub = await connect()
        await pub.publish_namespace(namespace="guard/live", wait_response=True)
        for name in names[:3]:
            await sub.subscribe("guard/live", name, wait_response=True)
        with pytest.raises(MOQTRequestError) as refused:
            await sub.subscribe("guard/live", names[3], wait_response=True)
        assert refused.value.error_code == _TOO_MANY[draft]
        retry_ms = refused.value.retry_interval - 1
        assert 0 < retry_ms <= 1000 + g.RETRY_JITTER_MS + 1
        await asyncio.sleep(retry_ms / 1000)
        await sub.subscribe("guard/live", names[3], wait_response=True)


@requires_certs
@_TRANSPORTS
@_DRAFTS
async def test_denied_address_ends_its_sessions(draft, use_quic,
                                                lift_loopback, tmp_path):
    path = tmp_path / "access.toml"
    guard = g.RelayGuard("on", str(path), counts=relay._session_counts)
    async with _relay(_port(2, draft, use_quic), draft, use_quic,
                      guard) as connect:
        pub = await connect()
        _publish(pub, ["a", "b"])
        await pub.publish_namespace(namespace="guard/live", wait_response=True)
        sub = await connect()
        got_a = await _receiving(sub, "a")
        got_b = await _receiving(sub, "b")
        assert got_a and got_b
        host = next(iter(guard._ledger))
        _write(path, f'[[deny]]\nip = "{host}"\nwhy = "test"\n')
        guard.tick()
        for s in (pub, sub):
            await asyncio.wait_for(s.async_closed(), 5)
            assert s._close_err[0] == SessionCloseCode.UNAUTHORIZED
        assert await _settle(lambda: not guard._sessions
                             and not relay._ds_held and not relay._ns_held
                             and not relay._sessions)


@requires_certs
@_TRANSPORTS
@_DRAFTS
async def test_access_file_rewrite_applies_within_one_tick(
        draft, use_quic, lift_loopback, tmp_path):
    path = tmp_path / "access.toml"
    guard = g.RelayGuard("on", str(path))
    async with _relay(_port(3, draft, use_quic), draft, use_quic,
                      guard) as connect:
        first = await connect()
        host = next(iter(guard._ledger))
        _write(path, f'[[deny]]\nip = "{host}"\n')
        guard.tick()
        with pytest.raises(MOQTException) as refused:
            await connect()
        assert refused.value.error_code == SessionCloseCode.UNAUTHORIZED
        await asyncio.wait_for(first.async_closed(), 5)
        _write(path, f'[[allow]]\nip = "{host}"\n')
        guard.tick()
        await connect()


@requires_certs
@pytest.mark.parametrize("kind", ["subscribe", "publish", "fetch"])
async def test_requests_in_the_write_of_a_refused_setup_do_nothing(
        kind, lift_loopback, tmp_path, monkeypatch):
    """d16 raw QUIC: CLIENT_SETUP and a request in one write from a denied
    address. The session closes, no relay handler runs, and the relay holds
    nothing from it."""
    handled = []
    for name in ("_on_subscribe", "_on_publish", "_on_fetch"):
        async def record(session, msg, name=name):
            handled.append(name)
        monkeypatch.setattr(relay, name, record)
    path = tmp_path / "access.toml"
    _write(path, '[[deny]]\nip = "127.0.0.0/8"\n')
    guard = g.RelayGuard("on", str(path), counts=relay._session_counts)
    port = _BASE_PORT + 60 + ["subscribe", "publish", "fetch"].index(kind)
    fetches = relay._fetch_count
    server = relay._build_server("127.0.0.1", port, CERT, KEY, use_quic=True,
                                 draft=16, admission=guard)
    handle = await server.serve()
    try:
        client = MOQTClient("127.0.0.1", port, path="/", use_quic=True,
                            verify_tls=False, supported_drafts=16)
        async with client.connect() as s:
            sid = s._quic.get_next_available_stream_id(is_unidirectional=False)
            s._control_stream_id = sid
            send, sent = s._quic.send_stream_data, []
            s._quic.send_stream_data = (
                lambda stream_id, data, end_stream=False: sent.append(data))
            s.client_setup({})
            if kind == "subscribe":
                s.subscribe("guard/live", "a")
            elif kind == "publish":
                s.publish("guard/live", "a", forward=1)
            else:
                s.fetch("guard/live", "a", end_group=5)
            s._quic.send_stream_data = send
            assert len(sent) == 2
            send(stream_id=sid, data=b"".join(sent), end_stream=False)
            await asyncio.wait_for(s.async_closed(), 5)
            assert s._close_err[0] == SessionCloseCode.UNAUTHORIZED
        await asyncio.sleep(0.2)
        assert not handled
        assert guard.refused["denied"] == 1 and not guard._sessions
        assert not (relay._tracks or relay._establishing or relay._subscribing
                    or relay._announced or relay._sessions or relay._ds_held
                    or relay._ns_held)
        assert relay._fetch_count == fetches
    finally:
        handle.close()


@requires_certs
@_TRANSPORTS
async def test_counters_match_the_scans(use_quic, lift_loopback):
    draft = 18
    async with _relay(_port(4, draft, use_quic), draft, use_quic,
                      None) as connect:
        pub = await connect()
        _publish(pub, ["a", "b", "c"])
        await pub.publish_namespace(namespace="guard/live", wait_response=True)
        await pub.publish_namespace(namespace="guard/other",
                                    wait_response=True)
        subs = [await connect() for _ in range(2)]
        held = []
        for s in subs:
            for name in ("a", "b"):
                held.append((s, await s.subscribe("guard/live", name,
                                                  wait_response=True)))
            await s.subscribe_namespace("guard", wait_response=True)
        subs[0].unsubscribe(held[0][1].request_id)
        await asyncio.sleep(0.3)
        live = [i["session"] for i in relay._sessions.values()]
        assert len(live) == 3
        for s in live:
            fast = relay._session_counts(s)
            assert fast == relay._session_counts(s, exact=True), s
        assert sorted(relay._session_counts(s)[0] for s in live) == [0, 1, 2]
        assert sorted(relay._session_counts(s)[1] for s in live) == [1, 1, 2]


# -- running totals -------------------------------------------------------------

def test_tally_reports_every_change():
    got = []

    class Sink:
        def count_changed(self, sid, i, delta):
            got.append((sid, i, delta))
    t, s = relay._Tally(1), SimpleNamespace()
    sid = id(s)
    t[sid] += 1
    assert not got
    sink = Sink()
    relay._count_watchers.add(sink)
    try:
        t.clear()
        t[sid] += 2
        t[sid] -= 1
        relay._release(t, s, 0)
        relay._release(t, s)
        t[sid] += 3
        relay._resync(t, s, 5)
        relay._resync(t, s, 0)
        t[sid] += 1
        del t[sid]
        del t[sid]
        t[sid] += 4
        assert t.pop(sid) == 4 and t.pop(sid, None) is None
        t[1], t[2] = 2, 3
        t.clear()
        assert t[sid] == 0 and not t
    finally:
        relay._count_watchers.discard(sink)
    assert got == [(sid, 1, -1), (sid, 1, 2), (sid, 1, -1), (sid, 1, -1),
                   (sid, 1, 3), (sid, 1, 2), (sid, 1, -5), (sid, 1, 1),
                   (sid, 1, -1), (sid, 1, 4), (sid, 1, -4), (1, 1, 2),
                   (2, 1, 3), (1, 1, -2), (2, 1, -3)]


def _old_cap(guard, st, msg, counts):
    """The cap checks summing every session of the address on each
    request: the refusal reason or None. `counts` corrects nothing, so a
    later read here gives what an exact count found, as the relay's
    correction leaves it."""
    fixed = {}

    def read(x, exact):
        if exact:
            fixed[id(x)] = counts(x, True)
        return fixed.get(id(x)) or counts(x, False)

    def held(i, sessions, cap):
        n = 0
        for exact in (False, True):
            n = sum(read(x.session, exact)[i]
                    + (g._published(x.session) if i == 0 else 0)
                    for x in sessions)
            if n < cap:
                break
        return n
    kind = type(msg)
    if kind is Publish or kind is Subscribe:
        cap = guard.subscriptions_cap
        if kind is Publish and held(0, (st,), cap) >= cap:
            return "subscriptions"
        cap *= g.ADDR_FACTOR
        if held(0, st.entry.sessions, cap) >= cap:
            return "subscriptions"
    elif kind is SubscribeNamespace or kind is PublishNamespace:
        cap = guard.namespaces_cap * g.ADDR_FACTOR
        if held(1, st.entry.sessions, cap) >= cap:
            return "namespaces"
    return None


def _cap_refusal(guard, check, session, msg):
    """check(session, msg) and the cap it refused for, or would in
    observe."""
    before = {r: guard.refused[r] for r in ("subscriptions", "namespaces")}
    out = check(session, msg)
    hit = [r for r in before if guard.refused[r] > before[r]]
    assert len(hit) <= 1 and (out is not None) == (guard.enforce and bool(hit))
    return out, (hit[0] if hit else None)


def _recounted(e, counts):
    """e's totals counted again from its sessions."""
    return [sum(counts(st.session)[0] + g._published(st.session)
                for st in e.sessions),
            sum(counts(st.session)[1] for st in e.sessions)]


def _totals_hold(e, counts):
    """e's running totals are its sessions' counts read again, with
    published tracks as last read, never fewer than now."""
    assert all(st.pub >= g._published(st.session) for st in e.sessions)
    assert e.held == [sum(counts(st.session)[0] + st.pub
                          for st in e.sessions),
                      sum(counts(st.session)[1] for st in e.sessions)]


_COUNTED, _ALLOWED = "203.0.113.5", "198.51.100.10"
# Steps raising and lowering each total, and the others.
_RAISE = (("subscribe", "subscribe", "attach", "push", "publish", "upstream"),
          ("namespace",))
_LOWER = (("unsubscribe", "unsubscribe", "publish_done", "attach"),
          ("namespace_done",))
_OTHER = ("open", "open", "close", "drift", "tick")


@pytest.mark.parametrize("mode", ["on", "observe"])
@pytest.mark.parametrize("seed", range(4))
def test_address_totals_follow_churn(mode, seed, tmp_path):
    """Sessions of one address open, subscribe, publish, make namespace
    requests and close in random order on the relay's counts, which now
    and then drift from an exact count. After each step the address's
    running totals equal its sessions' counts, and each request, at and
    around the caps, gets _old_cap's decision. An allowed address's
    sessions stay uncounted."""
    rng = random.Random(seed)
    path = tmp_path / "access.toml"
    _write(path, f'[[allow]]\nip = "{_ALLOWED}"\n')
    scans = {}

    def scan(s):
        return scans.setdefault(id(s), [0, 0])

    def pure(s, exact=False):
        sid = id(s)
        if exact:
            return relay._subscribing[sid] + scan(s)[0], scan(s)[1]
        return relay._subscribing[sid] + relay._ds_held[sid], relay._ns_held[sid]

    def counts(s, exact=False):
        if exact:
            relay._resync(relay._ds_held, s, scan(s)[0])
            relay._resync(relay._ns_held, s, scan(s)[1])
        return pure(s)

    clock = Clock()
    guard = _guard(mode, clock=clock, access_file=str(path),
                   max_connections=1 << 20, subscriptions_cap=3,
                   namespaces_cap=2, counts=counts)
    caps = (3 * g.ADDR_FACTOR, 2 * g.ADDR_FACTOR)
    live = {_COUNTED: [], _ALLOWED: []}
    gone, inflight, decided = [], [], Counter()
    ports, aliases = itertools.count(1), itertools.count()

    def request(s, cls):
        """True when the guard admits `cls` from `s`."""
        clock.t += 1.0
        if s.peer_address[0] == _ALLOWED:
            assert guard.request_check(s) is None
            return True
        st = guard._sessions[id(s)]
        i = int(cls in (SubscribeNamespace, PublishNamespace))
        near = abs(_recounted(st.entry, pure)[i] - caps[i]) <= 2
        ref = _old_cap(guard, st, _msg(cls), pure)
        out, got = _cap_refusal(guard, guard.request_check(s), s, _msg(cls))
        assert got == ref, (cls.__name__, ref, got)
        decided[(ref, near)] += 1
        return out is None

    relay._watch_counts(guard)
    try:
        for step in range(800):
            # Mostly near a cap: up below it, down above it.
            e = guard._ledger.get(_COUNTED)
            i = rng.randrange(2)
            held = e.held[i] if e is not None else 0
            up = (0.75 if held < caps[i] else 0.5 if held <= caps[i] + 2
                  else 0.2)
            op = (rng.choice(_OTHER) if rng.random() < 0.15
                  else rng.choice((_RAISE if rng.random() < up
                                   else _LOWER)[i]))
            addr = _COUNTED if rng.random() < 0.8 else _ALLOWED
            s = rng.choice(live[addr]) if live[addr] else None
            if op == "open" or s is None:
                if len(live[addr]) < 8:
                    s = _session(addr, next(ports))
                    clock.t += 1.0
                    assert guard.admit_session(s, {}) is None
                    live[addr].append(s)
            elif op == "close":
                live[addr].remove(s)
                gone.append(s)
                inflight[:] = [x for x in inflight if x is not s]
                steps = [lambda: relay._subscribing.pop(id(s), None),
                         lambda: relay._ds_held.pop(id(s), None),
                         lambda: relay._ns_held.pop(id(s), None),
                         lambda: guard.session_closed(s)]
                rng.shuffle(steps)
                for f in steps:
                    f()
                scans.pop(id(s), None)
            elif op == "subscribe":
                if request(s, Subscribe):
                    relay._subscribing[id(s)] += 1
                    inflight.append(s)
            elif op == "attach":
                if inflight:
                    s = inflight.pop(rng.randrange(len(inflight)))
                    relay._subscribing[id(s)] -= 1
                    if relay._subscribing[id(s)] <= 0:
                        del relay._subscribing[id(s)]
                    if rng.random() < 0.8:
                        relay._ds_held[id(s)] += 1
                        scan(s)[0] += 1
            elif op == "push":
                relay._ds_held[id(s)] += 1
                scan(s)[0] += 1
            elif op == "unsubscribe":
                if scan(s)[0]:
                    relay._release(relay._ds_held, s)
                    scan(s)[0] -= 1
            elif op in ("publish", "upstream"):
                if op == "upstream" or request(s, Publish):
                    s._track_aliases[next(aliases)] = 0
                    guard.note_published(s)
            elif op == "publish_done":
                if s._track_aliases:
                    del s._track_aliases[rng.choice(list(s._track_aliases))]
            elif op == "namespace":
                if request(s, rng.choice((SubscribeNamespace,
                                          PublishNamespace))):
                    relay._ns_held[id(s)] += 1
                    scan(s)[1] += 1
            elif op == "namespace_done":
                if scan(s)[1]:
                    relay._release(relay._ns_held, s)
                    scan(s)[1] -= 1
            elif op == "drift":
                i = rng.randrange(2)
                scan(s)[i] = max(0, scan(s)[i] + rng.choice((-1, 1)))
            elif op == "tick":
                guard.tick()
            e = guard._ledger.get(_COUNTED)
            if e is not None:
                _totals_hold(e, pure)
                if op == "tick":
                    assert e.held == _recounted(e, pure)
            assert _ALLOWED not in guard._ledger
            assert not any(id(x) in guard._sessions for x in live[_ALLOWED])
    finally:
        relay._count_watchers.discard(guard)
    assert decided[("subscriptions", True)] and decided[("namespaces", True)]
    assert decided[(None, True)]


def test_stale_published_count_is_read_again_at_the_cap():
    """A published track gone unreported leaves the address's total high:
    at the cap its sessions are read again and the request admitted."""
    guard = _guard(max_connections=1 << 20, subscriptions_cap=2,
                   counts=lambda s, exact=False: (0, 0))
    guard.watch_counts()
    a, b = _session(port=1), _session(port=2)
    for s in (a, b):
        guard.admit_session(s, {})
    a._track_aliases = {i: i for i in range(2 * g.ADDR_FACTOR)}
    guard.note_published(a)
    assert guard.admit_request(b, _msg(Subscribe)) is not None
    a._track_aliases.clear()
    assert guard._ledger[_COUNTED].held[0] == 2 * g.ADDR_FACTOR
    assert guard.admit_request(b, _msg(Subscribe)) is None
    assert guard._ledger[_COUNTED].held[0] == 0


def _relay_totals_hold(guard):
    """Each address's running totals equal its sessions' relay counts with
    published tracks as last read, never fewer than now; read again as the
    tick does, they equal a full recount."""
    for e in guard._ledger.values():
        if any(st.pub < g._published(st.session) for st in e.sessions):
            return False
        counts = [relay._session_counts(st.session) for st in e.sessions]
        n1 = sum(c[1] for c in counts)
        if e.held != [sum(c[0] for c in counts)
                      + sum(st.pub for st in e.sessions), n1]:
            return False
        guard._reread_published()
        if e.held != _recounted(e, relay._session_counts):
            return False
    return True


_RELAY_STEPS = ("connect", "close") + ("subscribe",) * 4 + (
    "unsubscribe", "publish", "publish", "publish_namespace",
    "publish_namespace", "publish_namespace_done", "subscribe_namespace")


@requires_certs
@_TRANSPORTS
@pytest.mark.parametrize("mode", ["on", "observe"])
async def test_address_totals_follow_relay_churn(mode, use_quic,
                                                 lift_loopback, monkeypatch):
    """The relay's sessions from one address subscribe, unsubscribe,
    PUBLISH, make namespace requests and close in random order: after each
    step the guard's totals match the relay's counts, and each request
    gets _old_cap's decision."""
    draft = 18
    monkeypatch.setattr(g, "REQUESTS_BURST", 1 << 20)
    rng = random.Random(11)
    guard = g.RelayGuard(mode, counts=relay._session_counts,
                         max_connections=1 << 20, subscriptions_cap=3,
                         namespaces_cap=1)
    seen = []
    admit = guard.admit_request

    def checked(session, msg):
        st = guard._sessions.get(id(session))
        ref = (_old_cap(guard, st, msg,
                        lambda s, exact=False: relay._session_counts(s))
               if st is not None else None)
        out, got = _cap_refusal(guard, admit, session, msg)
        seen.append((ref, got))
        return out
    guard.admit_request = checked
    port = _port(5 + (mode == "observe"), draft, use_quic)
    async with _relay(port, draft, use_quic, guard) as connect:
        pub = await connect()
        names = [f"t{i}" for i in range(6)]
        _publish(pub, names)
        await pub.publish_namespace(namespace="guard/live", wait_response=True)
        viewers, held, announced, pushed = [], {}, {}, []
        for step in range(60):
            op = rng.choice(_RELAY_STEPS)
            v = rng.choice(viewers) if viewers else None
            try:
                async with asyncio.timeout(5):
                    if op == "connect" or v is None:
                        if len(viewers) < 4:
                            v = await connect()
                            viewers.append(v)
                            held[v], announced[v] = {}, []
                    elif op == "close":
                        viewers.remove(v)
                        v.close()
                    elif op == "subscribe":
                        free = [n for n in names if n not in held[v]]
                        if free:
                            name = rng.choice(free)
                            ok = await v.subscribe("guard/live", name,
                                                   wait_response=True)
                            held[v][name] = ok.request_id
                    elif op == "unsubscribe":
                        if held[v]:
                            name = rng.choice(sorted(held[v]))
                            v.unsubscribe(held[v].pop(name))
                    elif op == "publish":
                        track = PublishedTrack(
                            v, namespace="guard/pushed",
                            trackname=f"p{step}", object_size=100,
                            group_size=10, rate=50)
                        pushed.append(track)
                        await track.publish()
                        await track.answered(v)
                    elif op == "publish_namespace":
                        ns = f"guard/ns{step}"
                        await v.publish_namespace(namespace=ns,
                                                  wait_response=True)
                        announced[v].append(ns)
                    elif op == "publish_namespace_done":
                        if announced[v]:
                            v.publish_namespace_done(
                                namespace=announced[v].pop())
                    elif op == "subscribe_namespace":
                        await v.subscribe_namespace(f"guard/sn{step}",
                                                    wait_response=True)
            except MOQTRequestError:
                assert mode == "on"
            assert await _settle(lambda: len(guard._sessions)
                                 == 1 + len(viewers)
                                 and _relay_totals_hold(guard)), (step, op)
            for st in guard._sessions.values():
                fast = relay._session_counts(st.session)
                assert fast == relay._session_counts(st.session, exact=True)
    assert all(ref == got for ref, got in seen), seen
    refused = {ref for ref, _ in seen}
    assert {"subscriptions", "namespaces", None} <= refused, refused


@requires_certs
@_TRANSPORTS
async def test_allowed_address_is_not_counted(use_quic, lift_loopback,
                                              tmp_path):
    draft = 18
    path = tmp_path / "access.toml"
    _write(path, '[[allow]]\nip = "127.0.0.1"\n')
    guard = g.RelayGuard("on", str(path), counts=relay._session_counts,
                         max_connections=64, subscriptions_cap=1,
                         namespaces_cap=1)
    async with _relay(_port(8, draft, use_quic), draft, use_quic,
                      guard) as connect:
        pub = await connect()
        names = ["a", "b", "c"]
        _publish(pub, names)
        await pub.publish_namespace(namespace="guard/live", wait_response=True)
        for sub in [await connect() for _ in range(2)]:
            for name in names:
                await sub.subscribe("guard/live", name, wait_response=True)
            await sub.subscribe_namespace("guard", wait_response=True)
    assert not guard._ledger and not guard._sessions and not guard.refused
