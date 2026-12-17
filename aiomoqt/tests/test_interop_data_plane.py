"""moq-interop-runner data-plane scenarios: our interop client against
aiomoqt-relay, in one process."""
import asyncio
import contextlib
import io
import os
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from aiomoqt.tools import moq_interop_client as client
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.types import (MOQTStreamStopped, ObjectStatus, RequestErrorCode,
                           StreamResetCode)

from aiomoqt.tests._certs import CERT, KEY, requires_certs

_BASE_PORT = 15700


async def _run(port, draft, use_quic):
    relay._announced.clear()
    relay._tracks.clear()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    try:
        return await client.test_data_subgroup_basic(
            "localhost", port, "/", use_quic, True, False,
            supported_drafts=draft)
    finally:
        handle.close()
        relay._announced.clear()
        relay._tracks.clear()


@requires_certs
@pytest.mark.asyncio
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
@pytest.mark.parametrize("draft", [16, 18, 20, 22])
async def test_canonical_case_through_the_relay(draft, use_quic):
    port = _BASE_PORT + 2 * draft + (0 if use_quic else 1)
    r = await _run(port, draft, use_quic)
    assert r.passed, r.message
    assert r.message.startswith("15 objects received"), r.message
    assert r.spec_revision == client.DATA_SUBGROUP_BASIC_REVISION
    transport = "quic" if use_quic else "webtransport-h3"
    for role in ("publisher", "subscriber"):
        assert r.sessions[role]["moqt_version"] == f"moqt-{draft}"
        assert r.sessions[role]["transport"] == transport


@requires_certs
@pytest.mark.asyncio
async def test_an_object_the_relay_drops_fails_the_case(monkeypatch):
    forward = relay._RelayedTrack._forward_one

    def drop_1_3(self, session, alias, gid, sgid, oid, *args, **kw):
        if (gid, oid) != (1, 3):
            return forward(self, session, alias, gid, sgid, oid, *args, **kw)

    monkeypatch.setattr(relay._RelayedTrack, "_forward_one", drop_1_3)
    r = await _run(_BASE_PORT + 1, 18, True)
    assert not r.passed
    assert r.message.startswith("missing object 1.3 "), r.message


def _canonical():
    return [(g, 0, o, 128, ObjectStatus.NORMAL, b"t" * (64 if o == 0 else 32))
            for g in range(3) for o in range(5)]


def test_verifier_accepts_the_canonical_set():
    assert client._data_problems(_canonical()) == []


def test_verifier_ignores_status_objects():
    eog = (0, 0, 5, 128, ObjectStatus.END_OF_GROUP, b"")
    assert client._data_problems(_canonical() + [eog]) == []


def test_verifier_reports_each_deviation():
    objs = _canonical()
    del objs[5]                                                 # 1.0
    objs[1] = (0, None, 1, 128, ObjectStatus.NORMAL, b"t" * 32)  # datagram
    objs[2] = (0, 0, 2, 200, ObjectStatus.NORMAL, b"t" * 32)
    objs[3] = (0, 0, 3, 128, ObjectStatus.NORMAL, b"t" * 31)
    objs[4] = (0, 0, 4, 128, ObjectStatus.NORMAL, b"u" * 32)
    objs += [objs[0], (3, 0, 0, 128, ObjectStatus.NORMAL, b"t" * 64)]
    assert client._data_problems(objs) == [
        "object 0.1 on subgroup None, expected 0",
        "object 0.2 priority 200, expected 128",
        "object 0.3 payload 31 bytes, expected 32",
        "object 0.4 payload bytes are not all 0x74",
        "duplicate object 0.0",
        "unexpected object 3.0",
        "missing object 1.0",
    ]


def test_tap_yaml_block():
    rep = client.TAPReporter(aiomoqt_version="1.2.3")
    rep.add(client.TestResult(
        name="data-subgroup-basic", passed=False, duration_ms=12.6,
        message='missing object 1.3: "x"', spec_revision=1,
        sessions={"publisher": {"moqt_version": "moqt-18",
                                "transport": "quic"},
                  "subscriber": {}}))
    lines = rep.report().splitlines()
    i = lines.index("not ok 1 - data-subgroup-basic")
    assert lines[i + 1:] == [
        "  ---",
        "  duration_ms: 13",
        '  implementation_version: "1.2.3"',
        "  test_spec_revision: 1",
        "  sessions:",
        "    publisher:",
        '      moqt_version: "moqt-18"',
        '      transport: "quic"',
        '  message: "missing object 1.3: \\"x\\""',
        "  ...",
    ]


class _FakeSession:
    """Just enough of a session for _DataPublisher."""
    negotiated_draft = 18

    def __init__(self):
        self.cancel, self.done, self._sid = {}, [], 3

    def subscribe_ok(self, request_msg):
        return SimpleNamespace(track_alias=0)

    def register_request_cancel_handler(self, request_id, callback):
        self.cancel[request_id] = callback

    async def open_uni_stream(self):
        self._sid += 4
        return self._sid

    def stream_write(self, sid, data, end_stream=False):
        pass

    async def stream_write_drain(self, sid, data):
        pass

    def subscribe_done(self, **kw):
        self.done.append(kw)


async def _publish(cancel_first):
    pub = client._DataPublisher((b"ns",), b"track")
    s = _FakeSession()
    await pub.on_subscribe(s, SimpleNamespace(
        track_namespace=(b"ns", *(f.encode() for f in client.DATA_SUBGROUP_BASIC_CASE)),
        track_name=b"track", request_id=7,
        forward=None))
    if cancel_first:
        s.cancel[7](7)
    return pub, s, await pub.send(s)


@pytest.mark.asyncio
async def test_publisher_sends_publish_done_with_its_stream_count():
    pub, s, streams = await _publish(cancel_first=False)
    assert streams == 3 and pub.done_sent
    assert [d["stream_count"] for d in s.done] == [3]


@pytest.mark.asyncio
async def test_a_cancel_after_publish_done_is_not_a_failure():
    # Ending the request stream once PUBLISH_DONE is out is cleanup.
    pub, s, _ = await _publish(cancel_first=False)
    s.cancel[7](7)
    assert pub.done_sent


@pytest.mark.asyncio
async def test_publisher_skips_publish_done_once_the_relay_cancels():
    # A relay that ends the upstream subscription leaves no request
    # stream for PUBLISH_DONE; the case reports that instead of crashing.
    pub, s, streams = await _publish(cancel_first=True)
    assert streams == 3 and not pub.done_sent and s.done == []


@requires_certs
@pytest.mark.asyncio
async def test_a_relay_that_withholds_publish_done_fails_the_case(monkeypatch):
    # libquicr never forwards PUBLISH_DONE downstream.
    monkeypatch.setattr(relay._RelayedTrack, "_enqueue_terminal",
                        lambda self, *args: None)
    monkeypatch.setattr(client, "_DATA_DELIVERY_S", 1.0)
    r = await _run(_BASE_PORT + 3, 18, True)
    assert not r.passed
    assert r.message.startswith("no downstream PUBLISH_DONE"), r.message


@requires_certs
@pytest.mark.asyncio
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_a_relay_that_stops_a_subgroup_stream_fails_the_case(
        monkeypatch, use_quic):
    on_object = relay._RelayedTrack.on_object
    stopped = []

    def stop_group_0(self, msg, size, ts, group_id, subgroup_id):
        if not stopped:
            session = relay._upstream_session(self)
            for sid, state in session._data_streams.items():
                if state.group_id == 0:
                    session.stream_stop_sending(sid)
                    stopped.append(sid)
        on_object(self, msg, size, ts, group_id, subgroup_id)

    monkeypatch.setattr(relay._RelayedTrack, "on_object", stop_group_0)
    # 50 ms between objects: the STOP_SENDING lands while group 0 is open.
    case = list(client.DATA_SUBGROUP_BASIC_CASE)
    case[9] = "50"
    monkeypatch.setattr(client, "DATA_SUBGROUP_BASIC_CASE", tuple(case))
    r = await _run(_BASE_PORT + 5 + (0 if use_quic else 1), 18, use_quic)
    assert stopped
    assert not r.passed
    assert r.message == "relay stopped the subgroup stream for group 0", r.message


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [AttributeError, MOQTStreamStopped])
async def test_a_test_that_raises_fails_and_the_run_continues(monkeypatch, exc):
    async def _raises(*args, **kw):
        raise exc()

    async def _passes(*args, **kw):
        return client.TestResult(name="passes", passed=True)

    monkeypatch.setattr(client, "TEST_FUNCTIONS",
                        {"raises": _raises, "passes": _passes})
    rep = await client.run_tests(["raises", "passes"], "localhost", 1, "/",
                                 True, True, False, supported_drafts=18)
    assert [(r.name, r.passed) for r in rep.results] == [
        ("raises", False), ("passes", True)]
    assert exc.__name__ in rep.results[0].message


def _result(name, passed=True, **kw):
    async def case(*args, **kwargs):
        return client.TestResult(name=name, passed=passed, **kw)
    return case


@pytest.mark.asyncio
async def test_results_stream_as_each_case_finishes(monkeypatch):
    out = io.StringIO()
    seen = []

    async def second(*args, **kw):
        seen.append(out.getvalue())
        return client.TestResult(name="second", passed=False, message="x")

    monkeypatch.setattr(client, "TEST_FUNCTIONS",
                        {"first": _result("first"), "second": second})
    rep = client.TAPReporter(aiomoqt_version="1.2.3", stream=out)
    await client.run_tests(["first", "second"], "localhost", 1, "/",
                           True, True, False, supported_drafts=18,
                           reporter=rep)
    rep.end()
    before = seen[0].splitlines()
    assert before[0] == "TAP version 14"
    assert "1..2" in before and "ok 1 - first" in before
    assert "not ok 2 - second" not in before
    streamed = out.getvalue().splitlines()
    assert streamed[-1].startswith("# ended: ")
    report = rep.report().splitlines()
    assert ([ln for ln in streamed if not ln.startswith("# ended: ")]
            == [ln for ln in report if not ln.startswith("# ended: ")])


@pytest.mark.asyncio
async def test_no_setup_fails_the_remaining_cases_unrun(monkeypatch):
    ran = []

    async def case(*args, **kw):
        ran.append(1)
        return client.TestResult(name="announce-only", passed=True)

    async def unreachable(*args, **kw):
        return False

    monkeypatch.setattr(client, "TEST_FUNCTIONS", {
        "setup-only": _result("setup-only", False,
                              message="Failed: TimeoutError",
                              received="TimeoutError"),
        "announce-only": case, "fetch": case})
    monkeypatch.setattr(client, "_probe_setup_ok", unreachable)
    rep = await client.run_tests(["setup-only", "announce-only", "fetch"],
                                 "localhost", 1, "/", True, True, False,
                                 supported_drafts=18)
    assert ran == []
    unrun = "not run: SETUP did not complete: TimeoutError"
    assert [(r.name, r.passed, r.message) for r in rep.results[1:]] == [
        ("announce-only", False, unrun), ("fetch", False, unrun)]


@pytest.mark.asyncio
async def test_a_failed_setup_that_probes_ok_runs_the_rest(monkeypatch):
    async def reachable(*args, **kw):
        return True

    monkeypatch.setattr(client, "TEST_FUNCTIONS", {
        "setup-only": _result("setup-only", False),
        "announce-only": _result("announce-only")})
    monkeypatch.setattr(client, "_probe_setup_ok", reachable)
    rep = await client.run_tests(["setup-only", "announce-only"],
                                 "localhost", 1, "/", True, True, False,
                                 supported_drafts=18)
    assert [(r.name, r.passed) for r in rep.results] == [
        ("setup-only", False), ("announce-only", True)]


def test_an_unreachable_relay_reports_every_case_promptly():
    env = {k: v for k, v in os.environ.items()
           if k not in ("DRAFT", "MOQT_DRAFT", "TESTCASE", "RELAY_URL")}
    t0 = time.monotonic()
    r = subprocess.run(
        [sys.executable, "-m", "aiomoqt.tools.moq_interop_client",
         "-r", "moqt://127.0.0.1:9", "--draft", "18"],
        env=env, capture_output=True, text=True, timeout=110)
    elapsed = time.monotonic() - t0
    assert r.returncode == 1
    assert elapsed < 60, elapsed
    lines = r.stdout.splitlines()
    n = len(client.STANDARD_TESTS)
    assert f"1..{n}" in lines
    results = [ln for ln in lines if ln.startswith(("ok ", "not ok "))]
    assert len(results) == n
    assert all(ln.startswith("not ok ") for ln in results)
    assert lines[-1].startswith("# ended: ")


@requires_certs
@pytest.mark.asyncio
async def test_the_case_rides_below_a_moq_test_routing_prefix(monkeypatch):
    # PUBLISH_NAMESPACE carries ("moq-test", name, run id); the
    # upstream SUBSCRIBE carries that prefix plus the 16-field MoQT Test tuple.
    seen = []
    on_subscribe = client._DataPublisher.on_subscribe

    async def spy(self, session, msg):
        seen.append(tuple(bytes(f) for f in msg.track_namespace))
        await on_subscribe(self, session, msg)
    monkeypatch.setattr(client._DataPublisher, "on_subscribe", spy)
    announced = []
    on_ns = relay._on_publish_namespace

    async def ns_spy(session, msg):
        announced.append(relay._ns_tuple(msg.namespace))
        return await on_ns(session, msg)
    monkeypatch.setattr(relay, "_on_publish_namespace", ns_spy)
    r = await _run(_BASE_PORT + 3, 18, True)
    assert r.passed, r.message
    (prefix,) = announced
    assert prefix[:2] == (b"moq-test", b"data-subgroup-basic") and len(prefix) == 3
    (ns,) = seen
    assert ns[:3] == prefix and len(ns) == 19
    assert ns[3:] == tuple(f.encode() for f in client.DATA_SUBGROUP_BASIC_CASE)


@pytest.mark.parametrize("suffix", [
    ("moq-test-00", "1", "0", "0", "2", "4", "5", "64", "32", "2", "1", "1",
     "0", "-1", "-1", "0"),                       # one subgroup per object
    ("moq-test-00", "0", "0", "0", "2", "4", "5", "64", "32", "2", "1", "1",
     "1", "-1", "-1", "0"),                       # End of Group markers
    ("not-moq-test",),
])
@pytest.mark.asyncio
async def test_a_case_this_publisher_cannot_serve_is_refused(suffix):
    prefix = (b"moq-test", b"data-subgroup-basic", b"run")
    pub = client._DataPublisher(prefix, b"track")
    refused = []
    session = SimpleNamespace(
        subscribe_error=lambda **kw: refused.append(kw),
        subscribe_ok=lambda **kw: pytest.fail("accepted"))
    msg = SimpleNamespace(request_id=4, track_name=b"track",
                          track_namespace=(*prefix, *(f.encode() for f in suffix)))
    await pub.on_subscribe(session, msg)
    assert refused and refused[0]["request_id"] == 4
    assert pub.request is None


async def _run_case(case, port, draft, use_quic):
    relay._announced.clear()
    relay._tracks.clear()
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    try:
        return await case("localhost", port, "/", use_quic, True, False,
                          supported_drafts=draft)
    finally:
        await server.close_sessions()
        handle.close()
        relay._announced.clear()
        relay._tracks.clear()


_HISTORY = ["fetch", "join", "fetch-descending", "fetch-error-recovery"]
# Objects each FETCH case must return: whole groups of five.
_FETCHED = {"fetch": 5, "fetch-descending": 10, "fetch-error-recovery": 5}


@requires_certs
@pytest.mark.asyncio
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
@pytest.mark.parametrize("draft", [16, 18, 20, 22])
@pytest.mark.parametrize("name", _HISTORY)
async def test_history_cases_deliver_objects(name, draft, use_quic):
    port = (_BASE_PORT + 100 + 2 * draft + (0 if use_quic else 1)
            + 50 * _HISTORY.index(name))
    r = await _run_case(client.TEST_FUNCTIONS[name], port, draft, use_quic)
    assert r.passed, r.message
    n = int(r.message.split()[0])
    assert n == _FETCHED.get(name, n) and n > 0, r.message


@requires_certs
@pytest.mark.asyncio
@pytest.mark.parametrize("name", _HISTORY)
async def test_history_case_without_objects_fails(monkeypatch, name):
    # A structured refusal fails: the case needs objects.
    async def refuse(session, msg):
        session.fetch_error(msg.request_id, RequestErrorCode.DOES_NOT_EXIST,
                            "no history")

    monkeypatch.setattr(relay, "_on_fetch", refuse)
    port = _BASE_PORT + 96 + _HISTORY.index(name)
    r = await _run_case(client.TEST_FUNCTIONS[name], port, 18, True)
    assert not r.passed, r.message


def _whole(*groups):
    return [(g, o, ObjectStatus.NORMAL) for g in groups for o in range(5)]


def test_fetch_verifier_accepts_whole_groups_and_status_objects():
    eog = [(2, 5, ObjectStatus.END_OF_GROUP)]
    assert client._fetch_problems(_whole(2) + eog, [2]) == []
    descending = _whole(3) + _whole(2)
    assert client._fetch_problems(descending, [2, 3], descending=True) == []


def test_fetch_verifier_reports_each_deviation():
    objs = _whole(1)
    del objs[3]
    objs += [objs[0], (2, 0, ObjectStatus.NORMAL)]
    assert client._fetch_problems(objs, [1]) == [
        "duplicate object 1.0", "unexpected object 2.0",
        "missing 1 object(s): 1.3"]


def test_fetch_verifier_checks_descending_order():
    ascending = _whole(2) + _whole(3)
    assert client._fetch_problems(ascending, [2, 3], descending=True) == [
        "object 3.0 after 2.4 in descending order"]
    swapped = _whole(3) + _whole(2)
    swapped[0], swapped[1] = swapped[1], swapped[0]
    assert client._fetch_problems(swapped, [2, 3], descending=True) == [
        "object 3.0 after 3.1 in descending order"]


@requires_certs
@pytest.mark.asyncio
async def test_fetch_error_recovery_needs_invalid_range(monkeypatch):
    # The relay refuses the FETCH past Largest with another code.
    on_fetch = relay._on_fetch

    async def wrong_code(session, msg):
        if (msg.start_group or 0) < client._FETCH_BEYOND:
            return await on_fetch(session, msg)
        session.fetch_error(msg.request_id, RequestErrorCode.DOES_NOT_EXIST,
                            "no such range")

    monkeypatch.setattr(relay, "_on_fetch", wrong_code)
    r = await _run_case(client.test_fetch_error_recovery, _BASE_PORT + 95,
                        18, True)
    assert not r.passed
    assert r.message == ("FETCH past the Largest Object answered "
                         "REQUEST_ERROR code=0x10"), r.message


_LIFECYCLE = ["subscribe-cancel-live", "publish-namespace-done-track",
              "publish-namespace-multi-publisher-retention"]


def _lifecycle_port(name, draft, use_quic):
    return (24400 + 20 * _LIFECYCLE.index(name) + 2 * (draft - 14)
            + (0 if use_quic else 1))


@requires_certs
@pytest.mark.asyncio
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
@pytest.mark.parametrize("draft", [16, 18, 20, 22])
async def test_subscribe_cancel_live_through_the_relay(draft, use_quic):
    name = "subscribe-cancel-live"
    r = await _run_case(client.TEST_FUNCTIONS[name],
                        _lifecycle_port(name, draft, use_quic), draft, use_quic)
    assert r.passed, r.message
    assert r.message.startswith("2 objects before the cancel, 0 after it"), \
        r.message
    assert set(r.sessions) == {"publisher", "subscriber"}


@requires_certs
@pytest.mark.asyncio
@pytest.mark.parametrize("draft", [16, 18])
async def test_a_relay_that_keeps_forwarding_after_a_cancel_fails(
        monkeypatch, draft):
    # UNSUBSCRIBE (d16) or the request stream's reset (d18) is ignored.
    monkeypatch.setattr(relay._RelayedTrack, "drop_session",
                        lambda self, session: None)
    r = await _run_case(client.test_subscribe_cancel_live,
                        _BASE_PORT + 93 + (draft - 16) // 2, draft, True)
    assert not r.passed
    assert "after the cancel; 2 objects before the cancel" in r.message, \
        r.message


@requires_certs
@pytest.mark.asyncio
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
@pytest.mark.parametrize("draft", [16, 18, 20, 22])
async def test_publish_namespace_done_track_through_the_relay(draft,
                                                              use_quic):
    name = "publish-namespace-done-track"
    r = await _run_case(client.TEST_FUNCTIONS[name],
                        _lifecycle_port(name, draft, use_quic), draft, use_quic)
    assert r.passed, r.message
    assert r.message.startswith("objects 1/1, Stream Count 1/1; observer "
                                "saw NAMESPACE"), r.message
    assert r.message.endswith("PUBLISH_DONE, NAMESPACE_DONE"), r.message
    assert set(r.sessions) == {"observer", "publisher"}


@requires_certs
@pytest.mark.asyncio
async def test_done_track_fails_when_publish_done_trails_the_withdrawal(
        monkeypatch):
    # The relay holds PUBLISH_DONE until the publisher's session ends.
    monkeypatch.setattr(relay._RelayedTrack, "_enqueue_terminal",
                        lambda self, *args: None)
    monkeypatch.setattr(client, "_DATA_DELIVERY_S", 1.0)
    r = await _run_case(client.test_publish_namespace_done_track,
                        _BASE_PORT + 92, 18, True)
    assert not r.passed
    assert ("NAMESPACE_DONE, PUBLISH_DONE, expected NAMESPACE, PUBLISH_DONE, "
            "NAMESPACE_DONE in that order") in r.message, r.message


@requires_certs
@pytest.mark.asyncio
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
@pytest.mark.parametrize("draft", [16, 18, 20, 22])
async def test_retention_through_the_relay(draft, use_quic):
    name = "publish-namespace-multi-publisher-retention"
    r = await _run_case(client.TEST_FUNCTIONS[name],
                        _lifecycle_port(name, draft, use_quic), draft, use_quic)
    assert r.passed and not r.skipped, f"{r.message} | {r.received}"
    assert r.spec_revision == client.PUBLISH_NAMESPACE_RETENTION_REVISION
    assert set(r.sessions) == {"observer", "publisher_1", "publisher_2",
                               "subscriber_1", "subscriber_2"}



def _one_publisher_relay(monkeypatch, cancel_first=False, retract=False):
    """Our relay keeping one publisher per namespace (§7.3): it cancels
    the earlier PUBLISH_NAMESPACE, or refuses the later one and, with
    `retract`, also withdraws the namespace from its subscribers."""
    original = relay._on_publish_namespace

    async def one_publisher(session, msg):
        ns = relay._ns_tuple(msg.namespace)
        others = [s for s in relay._announced.get(ns, ()) if s is not session]
        if others and not cancel_first:
            session._refuse_peer_request(msg, RequestErrorCode.NOT_SUPPORTED,
                                         "Namespace already published")
            if retract:
                relay._retract_namespace(ns)
            return
        for old in others:
            for (sid, rid), held in list(relay._announce_requests.items()):
                if sid == id(old) and held == ns:
                    old.stream_stop_sending(old._bidi_streams[rid],
                                            StreamResetCode.CANCELLED)
                    relay._withdraw_namespace(old, request_id=rid)
        await original(session, msg)

    monkeypatch.setattr(relay, "_on_publish_namespace", one_publisher)


@requires_certs
@pytest.mark.asyncio
@pytest.mark.parametrize("draft", [18, 22])
async def test_retention_skips_a_relay_that_cancels_the_first_publisher(
        monkeypatch, draft):
    _one_publisher_relay(monkeypatch, cancel_first=True)
    r = await _run_case(client.test_publish_namespace_multi_publisher_retention,
                        _BASE_PORT + 101 + (draft == 22), draft, True)
    assert r.skipped, f"{r.message} | {r.received}"
    assert r.skip_reason == "relay keeps one publisher per namespace (d22 §7.3)"
    assert r.message.startswith(
        "relay cancelled publisher_1's PUBLISH_NAMESPACE; observer: "
        "NAMESPACE shared, NAMESPACE_DONE shared, NAMESPACE shared"), r.message


@requires_certs
@pytest.mark.asyncio
@pytest.mark.parametrize("draft", [18, 22])
async def test_retention_skips_a_relay_that_refuses_the_second_publisher(
        monkeypatch, draft):
    _one_publisher_relay(monkeypatch)
    r = await _run_case(client.test_publish_namespace_multi_publisher_retention,
                        _BASE_PORT + 103 + (draft == 22), draft, True)
    assert r.skipped, f"{r.message} | {r.received}"
    assert r.message.startswith(
        "relay refused publisher_2: code=3 Namespace already published; "), \
        r.message
    assert set(r.sessions) == {"observer", "publisher_1", "publisher_2",
                               "subscriber_1", "subscriber_2"}


@requires_certs
@pytest.mark.asyncio
async def test_retention_fails_a_refusal_that_withdraws_the_namespace(
        monkeypatch):
    # publisher_1 still holds the namespace the relay withdrew.
    _one_publisher_relay(monkeypatch, retract=True)
    r = await _run_case(client.test_publish_namespace_multi_publisher_retention,
                        _BASE_PORT + 105, 22, True)
    assert not r.passed and not r.skipped
    assert r.message.startswith("observer: premature NAMESPACE_DONE shared; "), \
        r.message


@requires_certs
@pytest.mark.asyncio
async def test_retention_names_the_session_that_stalled(monkeypatch):
    # subscriber_2's session never sets up; closing the others at the
    # timeout withdraws shared, which is not the relay's fault.
    make_client = client._make_client
    made = []

    class _Stalled:
        @contextlib.asynccontextmanager
        async def connect(self):
            await asyncio.Event().wait()
            yield

    def stall_fifth(*args, **kw):
        made.append(args)
        return _Stalled() if len(made) == 5 else make_client(*args, **kw)

    monkeypatch.setattr(client, "_make_client", stall_fifth)
    monkeypatch.setattr(client, "_RETENTION_S", 2.0)
    r = await _run_case(client.test_publish_namespace_multi_publisher_retention,
                        _BASE_PORT + 107, 18, False)
    assert not r.passed and not r.skipped
    assert r.message == "timed out at subscriber_2 SETUP (limit 2s)", \
        r.message
    assert "NAMESPACE_DONE shared" not in r.received, r.received


@requires_certs
@pytest.mark.asyncio
async def test_retention_names_the_announcement_it_waited_for(monkeypatch):
    until = client._NamespaceLog.until

    async def withheld(self, kind, name):
        if self.role == "subscriber_1":
            await asyncio.Event().wait()
        return await until(self, kind, name)

    monkeypatch.setattr(client._NamespaceLog, "until", withheld)
    monkeypatch.setattr(client, "_RETENTION_S", 2.0)
    r = await _run_case(client.test_publish_namespace_multi_publisher_retention,
                        _BASE_PORT + 108, 18, False)
    assert not r.passed and not r.skipped
    assert r.message == ("timed out at subscriber_1 waiting for NAMESPACE "
                         "shared (limit 2s)"), r.message


def test_namespace_log_reports_each_deviation():
    log = client._NamespaceLog("subscriber_1", withdrawn=(b"sync",))
    log.record((b"shared",), True)
    log.record((b"shared",), True)
    log.record((b"other",), True)
    log.record((b"sync",), False)
    log.record((b"shared",), False)
    log.removable.add(b"shared")
    log.record((b"shared",), False)
    log.record((b"sync",), True)
    assert log.problems == [
        "subscriber_1: NAMESPACE for unexpected suffix (b'other',)",
        "subscriber_1: NAMESPACE_DONE sync while absent",
        "subscriber_1: premature NAMESPACE_DONE shared",
        "subscriber_1: NAMESPACE_DONE shared while absent",
        "subscriber_1: NAMESPACE sync after its withdrawal",
    ]
