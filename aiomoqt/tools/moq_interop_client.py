#!/usr/bin/env python3
"""
MoQ Interop Test Client — implements the control-plane test cases and the
data-plane scenarios from https://github.com/englishm/moq-interop-runner

Output: TAP version 14 with YAML diagnostics, with an ISO-8601 `# date:`
header so published log files self-identify when they ran.

CLI interface matches TEST-CLIENT-INTERFACE.md spec, plus a `--compat`
flag for known-non-standard endpoints. Compat-tolerated outcomes are
annotated in TAP output (`# COMPAT` directive + `compat: true` YAML
field) so they remain visible — they are explicit acceptances of
intentional deviations, not silent passes.
"""

import argparse
import asyncio
import contextlib
import datetime
import json
import logging
import os
import secrets
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Optional

from aiomoqt.client import MOQTClient
from aiomoqt.context import canonical_request_error, profile_for
from aiomoqt.media import msfts
from aiomoqt.media.broadcast import MediaPublisher
from aiomoqt.media.catalog import (
    CATALOG_TRACK_NAME, MSF_VERSION, PACKAGING_MPEG2TS, Catalog, InitData,
)
from aiomoqt.media.tspacer import PcrTimeline, paced
from aiomoqt.messages import SubgroupHeader
from aiomoqt.messages.base import MOQTMessage
from aiomoqt.protocol import _MOQTSessionMixin
from aiomoqt.track import PublishedTrack, SubscribedTrack
from aiomoqt.tools.moqtest_origin import (
    _SERVERS as _MOQ_TEST_SENDERS, parse_namespace as parse_moq_test,
    priority_for,
)
from aiomoqt.types import (
    ParamType, FetchType, MOQTRequestError, MOQTMessageType, MOQTStreamStopped,
    RequestErrorCode, SubscribeDoneCode,
    GroupOrder, MOQTDraft, ObjectStatus, SessionCloseCode, parse_draft_spec,
    MOQT_DEFAULT_DRAFTS, D16MessageType,
)
from aiomoqt.utils.cli import (add_help, add_logging, add_msf_version,
                               apply_logging, run)

try:
    from aiomoqt import __version__ as AIOMOQT_VERSION
except Exception:
    AIOMOQT_VERSION = "unknown"

# "track not found" codes: RequestErrorCode.DOES_NOT_EXIST, and the 0x04
# peers still send for it.
TRACK_NOT_FOUND_CODES = frozenset({
    0x04,
    int(RequestErrorCode.DOES_NOT_EXIST),
})

# INTERNAL_ERROR (0x0) is not an acceptable answer to a well-formed
# request that names a non-existent track — the relay must be specific.
SUBSCRIBE_BENIGN_ERROR_CODES = frozenset({
    int(RequestErrorCode.MALFORMED_AUTH_TOKEN),
    int(RequestErrorCode.EXPIRED_AUTH_TOKEN),
    int(RequestErrorCode.DOES_NOT_EXIST),
    int(RequestErrorCode.MALFORMED_TRACK),
    int(RequestErrorCode.UNAUTHORIZED),
    int(RequestErrorCode.NOT_SUPPORTED),
    int(RequestErrorCode.TIMEOUT),
})

# INTERNAL_ERROR (0x0) is a server-side fault, not a deliberate refusal,
# so it never satisfies "did the relay reject this request?". moq-rs /
# moq-dev / libquicr use 0 as their own not-found code, so honor it under
# that compat (libquicr returns code=0 for a FETCH of a nonexistent track).
INTERNAL_ERROR_CODE = 0


def _is_refusal(code: int, compat: frozenset) -> bool:
    """Whether a structured error code counts as a valid relay refusal for
    the subscribe probes: any code except INTERNAL_ERROR
    (0x0), which signals a server fault rather than a policy decision —
    unless the endpoint's compat declares 0 as its deliberate refusal
    code (moq-rs / moq-dev / libquicr)."""
    if code != INTERNAL_ERROR_CODE:
        return True
    return (_compat_active(compat, "moq-rs")
            or _compat_active(compat, "moq-dev")
            or _compat_active(compat, "libquicr"))


# ---------------------------------------------------------------------------
# Compatibility flags
# ---------------------------------------------------------------------------
# Compat tolerates *intentional* protocol differences at specific endpoints,
# not real errors. Each tolerance is annotated in the TAP output so a
# reader can see that strict spec was not met. Real failures (connection
# refused, decode error, transport reset) are never compat-passed.
KNOWN_COMPAT_IMPLS = frozenset({
    "moq-dev",            # cdn.moq.dev /anon — returns 404 for not-found
    "moq-rs",             # cloudflare moq-rs — returns code=0 for not-found
    "moq-rs-d16",         # itzmanish/moq-rs draft-16 fork (CF endpoint)
    "libquicr",           # Cisco libquicr — accepts SUBSCRIBE to unknown tracks
    "lenient-extensions",  # tolerate truncated trailing extensions block
    "missing-request-credit",  # d16 peer SETUP without MAX_REQUEST_ID
    "all",                # enable every known compat tolerance
})

# Endpoint-derived compat tolerances (host -> keys), applied on top of
# --compat. Empty by policy: a confirmed peer non-conformance fails the
# test; tolerances are explicit --compat opt-ins only.
RELAY_COMPAT = {}


def _compat_active(compat: frozenset, key: str) -> bool:
    return "all" in compat or key in compat


def _relay_compat(host: str) -> frozenset:
    """Compat tolerances auto-selected for a known relay endpoint (host
    substring match). Lets one client image recognize a quirky relay and
    self-enable the matching opt-in tolerance with no per-column config,
    since the moq-interop-runner passes only RELAY_URL."""
    h = (host or "").lower()
    keys = set()
    for needle, ks in RELAY_COMPAT.items():
        if needle in h:
            keys |= ks
    return frozenset(keys)


def _format_exc(e: BaseException) -> str:
    """Informative exception text — preserves the class name when str(e) is empty.

    asyncio.TimeoutError, ConnectionResetError, and several aiopquic
    exceptions stringify to '', which produced empty `Failed: ` lines
    in earlier interop reports. This ensures the cause is always
    visible in the log.
    """
    if e is None:
        return "<no exception>"
    cls = type(e).__name__
    msg = str(e)
    if not msg:
        return cls
    return f"{cls}: {msg}" if cls not in msg else msg


class _NoReply(Exception):
    """A request ended by our session closing, not by the peer's answer."""


def _check_reply(e: MOQTRequestError) -> MOQTRequestError:
    """`e` if the peer sent it; _NoReply if the request failed because the
    session closed (INTERNAL_ERROR with a "session closed" reason)."""
    if (int(e.error_code) == int(RequestErrorCode.INTERNAL_ERROR)
            and str(e.reason or "").startswith("session closed")):
        raise _NoReply(f"no reply before the {e.reason}") from e
    return e


def _refused(step: str, e: MOQTRequestError) -> str:
    """A failed request for a report: the peer's refusal, or our close."""
    try:
        _check_reply(e)
    except _NoReply as closed:
        return f"{step}: {closed}"
    return f"{step} refused: code={e.error_code} {e.reason}"


async def _probe_setup_ok(host, port, path, use_quic, tls_disable_verify,
                          debug, draft=None, timeout: float = 5.0) -> bool:
    """Probe whether SETUP completes for a given offer. draft=None offers
    the auto (multi-version) set; an int single-pins one draft (one ALPN)
    — what the preference-ordered probe uses, so each attempt is
    deterministic with no multi-offer server-choice vagary. A relay that
    refuses the offer — QUIC 376 no_application_protocol, or a stalled /
    timed-out WT SETUP — fails here. Returns True iff SETUP completes,
    False on any handshake/SETUP failure. Works for both transports."""
    client = _make_client(host, port, path, use_quic,
                          tls_disable_verify, debug, supported_drafts=draft)
    try:
        async with asyncio.timeout(timeout):
            async with client.connect() as session:
                await session.client_session_init()
                session.close()
        return True
    except Exception:
        return False


def _utc_now_iso() -> str:
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _unique_suffix():
    """Short hex timestamp for unique namespace/track per run."""
    return hex(int(time.time()) & 0xFFFF)[2:]


INTEROP_NAMESPACE = f"moq-test/{_unique_suffix()}/interop"
INTEROP_TRACK = f"track-{_unique_suffix()}"

# How long the announce-subscribe subscriber waits for SUBSCRIBE_OK before
# treating the subscription as held pending — a valid forward-and-wait relay
# model (e.g. moqtail) rather than a failure. Mirrors moq-rs's 5s.
_SUBSCRIBE_WAIT = 5.0

# How long publish-track-subscribe waits for the PUBLISH reply before
# subscribing anyway.
_PUBLISH_REPLY_WAIT = 1.0

# PUBLISH_NAMESPACE parameters used by the standard tests.
# Default empty: anonymous tests should look anonymous. AUTH_TOKEN is
# added only when --auth-token / $AUTH_TOKEN is set explicitly. Some
# relays (notably cdn.moq.dev /anon) reject PUBLISH_NAMESPACE with
# any AUTH_TOKEN param on their anonymous scope.
_PUB_NS_PARAMS: dict = {}

STANDARD_TESTS = [
    "setup-only",
    "announce-only",
    "publish-namespace-done",
    "subscribe-error",
    "rendezvous-timeout",
    "announce-subscribe",
    "subscribe-before-announce",
    "data-subgroup-basic",
    "subscribe-namespace-lifecycle",
    "namespace-discovery",
    "publish-track-only",
    "publish-track-subscribe",
    "publish-namespace-done-track",
    "subscribe-cancel-live",
    "publish-namespace-multi-publisher-retention",
    "fetch",
    "fetch-descending",
    "fetch-error-recovery",
    "join",
    "moq-test-subgroup-per-group-eog",
    "moq-test-subgroup-per-group-no-eog",
    "moq-test-subgroup-per-group-nonzero-start",
    "moq-test-subgroup-per-object",
    "moq-test-subgroup-per-object-sparse-ids",
    "moq-test-two-subgroups-eog",
    "moq-test-two-subgroups-no-eog",
    "moq-test-datagram",
    "moq-test-datagram-nonzero-start",
    "moq-test-datagram-sparse-ids",
    "moq-test-datagram-eog",
    "moq-test-extensions",
    "moq-test-extensions-integer-only",
    "moq-test-extensions-variable-only",
    "moq-test-object-fragmentation",
    "moq-test-object-large-id",
    "moq-test-increments",
    "moq-test-forward-zero",
]

# Leading Track Namespace fields from --namespace-prefix.
_NS_PREFIX: tuple = ()


@dataclass
class TestResult:
    name: str
    passed: bool
    duration_ms: float = 0.0
    message: str = ""
    # Role from the test specification -> _session_meta() of that session.
    sessions: dict = field(default_factory=dict)
    # Revision of the prose specification implemented; 0 = unrecorded.
    spec_revision: int = 0
    expected: str = ""
    received: str = ""
    skipped: bool = False
    skip_reason: str = ""
    compat: bool = False        # True when result accepted under a --compat tolerance
    compat_note: str = ""       # Human-readable reason the deviation was tolerated
    wire_noncompliance_count: int = 0   # Spec-violating peer wire events tolerated during this test
    # TAP subtests as (name, True/False/None for SKIP, detail).
    subtests: list = field(default_factory=list)
    # Further YAML fields; values are JSON scalars, lists or dicts.
    diag: dict = field(default_factory=dict)


class TAPReporter:
    """Emit TAP version 14 output with run-identifying headers. Given a
    `stream`, begin() writes the header and plan there and each add() its
    result, so a run cut short keeps what it reached."""

    def __init__(self, *, target_url: str = "",
                 aiomoqt_version: str = "",
                 compat: frozenset = frozenset(),
                 stream=None):
        self.results: list[TestResult] = []
        self.target_url = target_url
        self.aiomoqt_version = aiomoqt_version
        self.compat = compat
        self.started_at = _utc_now_iso()
        self.ended_at = ""
        self.notes: list[str] = []
        self.stream = stream
        self._streaming = False

    def begin(self, planned: int) -> None:
        if self.stream is not None:
            self._write(self._header(planned))
            self._streaming = True

    def add(self, result: TestResult):
        self.results.append(result)
        if self._streaming:
            self._write(self._result_lines(len(self.results), result))

    def end(self) -> None:
        """Finish a streamed report: end time and totals."""
        self.finalize()
        if self._streaming:
            self._write([f"# ended: {self.ended_at}", *self._trailer()])

    def finalize(self):
        if not self.ended_at:
            self.ended_at = _utc_now_iso()

    def report(self) -> str:
        self.finalize()
        lines = self._header(len(self.results), ended=True)
        for i, r in enumerate(self.results, 1):
            lines += self._result_lines(i, r)
        return "\n".join(lines + self._trailer())

    def _write(self, lines: list) -> None:
        self.stream.write("\n".join(lines) + "\n")
        self.stream.flush()

    def _header(self, planned: int, ended: bool = False) -> list:
        lines = ["TAP version 14"]
        lines.append(f"# date: {self.started_at}")
        if ended:
            lines.append(f"# ended: {self.ended_at}")
        if self.target_url:
            lines.append(f"# target: {self.target_url}")
        if self.aiomoqt_version:
            lines.append(f"# version: aiomoqt/{self.aiomoqt_version}")
        if self.compat:
            lines.append(f"# compat: {','.join(sorted(self.compat))}")
        for note in self.notes:
            lines.append(f"# note: {note}")
        lines.append(f"1..{planned}")
        return lines

    def _result_lines(self, i: int, r: TestResult) -> list:
        status = "ok" if r.passed else "not ok"
        skip = f" # SKIP {r.skip_reason}" if r.skipped else ""
        tag = " # COMPAT" if r.compat and not r.skipped else ""
        lines = _subtest_lines(r) + [f"{status} {i} - {r.name}{skip}{tag}"]
        lines.append("  ---")
        lines.append(f"  duration_ms: {round(r.duration_ms)}")
        if self.aiomoqt_version:
            lines.append(
                f"  implementation_version: {_yaml_str(self.aiomoqt_version)}")
        if r.spec_revision:
            lines.append(f"  test_spec_revision: {r.spec_revision}")
        roles = {k: v for k, v in r.sessions.items() if v}
        if roles:
            lines.append("  sessions:")
            for role, meta in roles.items():
                lines.append(f"    {role}:")
                for k, v in meta.items():
                    lines.append(f"      {k}: {_yaml_str(v)}")
        if r.message:
            lines.append(f"  message: {_yaml_str(r.message)}")
        if r.expected:
            lines.append(f"  expected: {_yaml_str(r.expected)}")
        if r.received:
            lines.append(f"  received: {_yaml_str(r.received)}")
        if r.compat:
            lines.append("  compat: true")
            if r.compat_note:
                lines.append(f"  compat_note: {_yaml_str(r.compat_note)}")
        if r.wire_noncompliance_count:
            lines.append(
                f"  wire_noncompliance: {r.wire_noncompliance_count}"
            )
        lines += _yaml_fields(r.diag, "  ")
        lines.append("  ...")
        return lines

    def _trailer(self) -> list:
        total_noncompliance = sum(
            r.wire_noncompliance_count for r in self.results
        )
        if not total_noncompliance:
            return []
        return [f"# wire_noncompliance_total: trailing_extensions="
                f"{total_noncompliance}"]


def _subtest_lines(r: TestResult) -> list:
    """The TAP 14 subtest block that precedes a test point."""
    if not r.subtests:
        return []
    lines = [f"# Subtest: {r.name}", f"    1..{len(r.subtests)}"]
    for n, (name, ok, detail) in enumerate(r.subtests, 1):
        detail = " ".join(str(detail).split())
        if ok is None:
            lines.append(f"    ok {n} - {name} # SKIP {detail}")
        else:
            lines.append(f"    {'ok' if ok else 'not ok'} {n} - {name}"
                         + (f" ({detail})" if detail else ""))
    return lines


def _yaml_fields(mapping: dict, indent: str) -> list:
    lines = []
    for key, value in mapping.items():
        if isinstance(value, dict):
            lines.append(f"{indent}{key}:")
            lines += _yaml_fields(value, indent + "  ")
        else:
            lines.append(f"{indent}{key}: {json.dumps(value)}")
    return lines


def _yaml_str(value) -> str:
    """A YAML double-quoted scalar (JSON string syntax is valid YAML)."""
    return json.dumps(str(value), ensure_ascii=False)


def _session_meta(session) -> dict:
    """TAP `sessions` fields for what this session actually negotiated."""
    try:
        hi = session.handshake_info
    except Exception:
        return {}
    wt = hi.get("transport") == "webtransport"
    meta = {"transport": "webtransport-h3" if wt else "quic"}
    if hi.get("draft"):
        meta["moqt_version"] = f"moqt-{hi['draft']}"
    if hi.get("alpn"):
        meta["alpn"] = hi["alpn"]
    if wt and hi.get("wt_protocol"):
        meta["webtransport_protocol"] = hi["wt_protocol"]
    initial = (hi.get("connection_ids") or {}).get("initial")
    if initial:
        meta["quic_initial_destination_connection_id"] = initial.hex()
    return meta


def _make_client(host: str, port: int, path: str, use_quic: bool,
                 tls_disable_verify: bool, debug: bool,
                 supported_drafts: Optional[int] = None) -> MOQTClient:
    """Create a configured MOQTClient."""
    return MOQTClient(
        host, port,
        path=path,
        use_quic=use_quic,
        verify_tls=not tls_disable_verify,
        debug=debug,
        supported_drafts=supported_drafts,
    )


def _publish_reply(session, request_id: Optional[int],
                   track=None) -> asyncio.Future:
    """The future the relay's reply to our PUBLISH resolves. Take it before
    the next await. A d16 PUBLISH_OK goes to the track, not the
    session, so it resolves the future only through `track`."""
    assert request_id is not None, "PUBLISH not sent"
    fut = session._pending_requests.get(request_id)
    if fut is None:
        fut = session._loop.create_future()
        session._pending_requests[request_id] = fut
    if track is not None:
        on_ok = track._on_publish_ok

        async def _on_publish_ok(sess, msg):
            if not fut.done():
                fut.set_result(msg)
            await on_ok(sess, msg)
        track._on_publish_ok = _on_publish_ok
    return fut


def _skip_unsupported_publish(result: TestResult, reply) -> TestResult:
    """A failure becomes a SKIP when the relay refused our PUBLISH as
    NOT_SUPPORTED (0x3 in every draft's table)."""
    if reply is None or not reply.done() or reply.cancelled():
        return result
    if reply.exception() is not None or result.passed:
        return result
    msg = reply.result()
    if (not _MOQTSessionMixin._is_error_response(msg)
            or getattr(msg, "error_code", None)
            != int(RequestErrorCode.NOT_SUPPORTED)):
        return result
    return replace(result, passed=True, skipped=True,
                   skip_reason="relay does not support PUBLISH",
                   message=f"PUBLISH refused NOT_SUPPORTED: "
                           f"{getattr(msg, 'reason', '')}")


# ---------------------------------------------------------------------------
# Test implementations
# ---------------------------------------------------------------------------

async def test_setup_only(host, port, path, use_quic, tls_disable_verify,
                          debug, supported_drafts=None, compat=frozenset(),
                          timeout=5.0) -> TestResult:
    """Test 1: Connect, exchange SETUP, graceful close."""
    t0 = time.monotonic()
    sessions = {}
    client = _make_client(host, port, path, use_quic, tls_disable_verify, debug, supported_drafts=supported_drafts)
    try:
        async with asyncio.timeout(timeout):
            async with client.connect() as session:
                await session.client_session_init()
                sessions["client"] = _session_meta(session)
                session.close()
        return TestResult(
            name="setup-only", passed=True,
            duration_ms=(time.monotonic() - t0) * 1000,
            sessions=sessions,
            message="SERVER_SETUP received with compatible version",
        )
    except Exception as e:
        return TestResult(
            name="setup-only", passed=False,
            duration_ms=(time.monotonic() - t0) * 1000,
            sessions=sessions,
            message=f"Failed: {_format_exc(e)}",
            expected="SERVER_SETUP received",
            received=_format_exc(e),
        )


async def test_announce_only(host, port, path, use_quic, tls_disable_verify,
                             debug, supported_drafts=None, compat=frozenset(),
                             timeout=5.0) -> TestResult:
    """Test 2: SETUP + PUBLISH_NAMESPACE + receive OK."""
    t0 = time.monotonic()
    sessions = {}
    client = _make_client(host, port, path, use_quic, tls_disable_verify, debug, supported_drafts=supported_drafts)
    try:
        async with asyncio.timeout(timeout):
            async with client.connect() as session:
                await session.client_session_init()
                sessions["publisher"] = _session_meta(session)

                await session.publish_namespace(
                    namespace=INTEROP_NAMESPACE,
                    parameters=_PUB_NS_PARAMS,
                    wait_response=True,
                )
                session.close()
        return TestResult(
            name="announce-only", passed=True,
            duration_ms=(time.monotonic() - t0) * 1000,
            sessions=sessions,
            message="PUBLISH_NAMESPACE_OK received",
        )
    except Exception as e:
        return TestResult(
            name="announce-only", passed=False,
            duration_ms=(time.monotonic() - t0) * 1000,
            sessions=sessions,
            message=f"Failed: {_format_exc(e)}",
            expected="PUBLISH_NAMESPACE_OK",
            received=_format_exc(e),
        )


async def test_publish_namespace_done(host, port, path, use_quic,
                                      tls_disable_verify, debug,
                                      supported_drafts=None,
                                      compat=frozenset(),
                                      timeout=5.0) -> TestResult:
    """Test 3: SETUP + PUBLISH_NAMESPACE + OK + PUBLISH_NAMESPACE_DONE + close."""
    t0 = time.monotonic()
    sessions = {}
    client = _make_client(host, port, path, use_quic, tls_disable_verify, debug, supported_drafts=supported_drafts)
    try:
        async with asyncio.timeout(timeout):
            async with client.connect() as session:
                await session.client_session_init()
                sessions["publisher"] = _session_meta(session)

                response = await session.publish_namespace(
                    namespace=INTEROP_NAMESPACE,
                    parameters=_PUB_NS_PARAMS,
                    wait_response=True,
                )
                # d16 sends PUBLISH_NAMESPACE_DONE; d18 has no such
                # message and withdraws by resetting the announce's
                # request stream (§3.3.2).
                withdrew = session.publish_namespace_done(
                    namespace=INTEROP_NAMESPACE,
                    request_id=response.request_id,
                )
                how = ("PUBLISH_NAMESPACE_DONE sent" if withdrew is not None
                       else "announce stream reset")
                await asyncio.sleep(0.1)
                session.close()

        return TestResult(
            name="publish-namespace-done", passed=True,
            duration_ms=(time.monotonic() - t0) * 1000,
            sessions=sessions,
            message=f"PUBLISH_NAMESPACE_OK received, {how}",
        )
    except Exception as e:
        return TestResult(
            name="publish-namespace-done", passed=False,
            duration_ms=(time.monotonic() - t0) * 1000,
            sessions=sessions,
            message=f"Failed: {_format_exc(e)}",
            expected="PUBLISH_NAMESPACE_OK + PUBLISH_NAMESPACE_DONE",
            received=_format_exc(e),
        )


async def test_subscribe_error(host, port, path, use_quic,
                               tls_disable_verify, debug,
                               supported_drafts=None, compat=frozenset(),
                               timeout=5.0) -> TestResult:
    """Test 4: SUBSCRIBE to non-existent track, expect an error response.

    Interop policy (default): any structured error (SUBSCRIBE_ERROR /
    REQUEST_ERROR, any code) is accepted as a valid "track not found"
    rejection — the assertion is that the relay refused; the exact code
    is noted, not required (relays use non-spec codes, e.g. 404 for
    moq-dev, 0 for moq-rs). A timeout or transport error still fails.
    """
    moq_dev_compat = _compat_active(compat, "moq-dev")
    moq_rs_compat = _compat_active(compat, "moq-rs")
    libquicr_compat = _compat_active(compat, "libquicr")
    # Interop policy (default): any structured error answers the assertion
    # "did the relay refuse the bad request?" — yes. The exact code is
    # noted, not required (relays return non-spec codes like 404). A
    # timeout / transport error still fails.
    accept_any_error = True
    t0 = time.monotonic()
    sessions = {}
    client = _make_client(host, port, path, use_quic, tls_disable_verify, debug, supported_drafts=supported_drafts)
    try:
        async with asyncio.timeout(timeout):
            async with client.connect() as session:
                await session.client_session_init()
                sessions["subscriber"] = _session_meta(session)
                try:
                    await session.subscribe(
                        namespace="nonexistent/namespace",
                        track_name="test-track",
                        wait_response=True,
                    )
                    # If we get here, no error.
                    session.close()
                    if libquicr_compat:
                        return TestResult(
                            name="subscribe-error", passed=True,
                            duration_ms=(time.monotonic() - t0) * 1000,
                            sessions=sessions,
                            message=(
                                "SUBSCRIBE_OK for non-existent track accepted "
                                "(libquicr deferred-delivery policy)"
                            ),
                            expected="error response",
                            received="SUBSCRIBE_OK",
                            compat=True,
                            compat_note=(
                                "libquicr accepts SUBSCRIBE to any track "
                                "(deferred-delivery policy); does not "
                                "verify track existence at subscribe time"
                            ),
                        )
                    return TestResult(
                        name="subscribe-error", passed=False,
                        duration_ms=(time.monotonic() - t0) * 1000,
                        sessions=sessions,
                        message="Unexpected SUBSCRIBE_OK for non-existent track",
                        expected="error response",
                        received="SUBSCRIBE_OK",
                    )
                except MOQTRequestError as e:
                    session.close()
                    code = int(_check_reply(e).error_code)
                    spec_ok = code in TRACK_NOT_FOUND_CODES
                    if spec_ok:
                        return TestResult(
                            name="subscribe-error", passed=True,
                            duration_ms=(time.monotonic() - t0) * 1000,
                            sessions=sessions,
                            message=f"Error received (expected): code={e.error_code}",
                            expected="SUBSCRIBE_ERROR code=TRACK_DOES_NOT_EXIST",
                        )
                    if accept_any_error and _is_refusal(code, compat):
                        impl = "moq-rs" if moq_rs_compat else ("moq-dev" if moq_dev_compat else "relay")
                        return TestResult(
                            name="subscribe-error", passed=True,
                            duration_ms=(time.monotonic() - t0) * 1000,
                            sessions=sessions,
                            message=(
                                f"Non-spec error code={e.error_code} accepted "
                                f"as 'track not found'"
                            ),
                            expected="SUBSCRIBE_ERROR code=TRACK_DOES_NOT_EXIST (0x10)",
                            received=f"SUBSCRIBE_ERROR code={e.error_code}",
                            compat=True,
                            compat_note=(
                                f"{impl} returns non-spec error code "
                                f"{e.error_code} for not-found; spec expects "
                                f"0x10"
                            ),
                        )
                    return TestResult(
                        name="subscribe-error", passed=False,
                        duration_ms=(time.monotonic() - t0) * 1000,
                        sessions=sessions,
                        message=(
                            f"Non-conformant: expected TRACK_DOES_NOT_EXIST "
                            f"(0x10), got code={e.error_code}"
                        ),
                        expected="SUBSCRIBE_ERROR code=TRACK_DOES_NOT_EXIST",
                        received=f"SUBSCRIBE_ERROR code={e.error_code}",
                    )
    except Exception as e:
        return TestResult(
            name="subscribe-error", passed=False,
            duration_ms=(time.monotonic() - t0) * 1000,
            sessions=sessions,
            message=f"Failed: {_format_exc(e)}",
            expected="error response",
            received=_format_exc(e),
        )


# d18 SUBSCRIBE parameter (§10.2.6).
_RENDEZVOUS_TIMEOUT = 0x04


async def test_rendezvous_timeout(host, port, path, use_quic,
                                  tls_disable_verify, debug,
                                  supported_drafts=None, compat=frozenset(),
                                  timeout=5.0) -> TestResult:
    """SUBSCRIBE with RENDEZVOUS_TIMEOUT 500 ms for a track nobody
    publishes; expect REQUEST_ERROR TIMEOUT within 2 s."""
    name = "rendezvous-timeout"
    t0 = time.monotonic()
    sessions = {}
    client = _make_client(host, port, path, use_quic, tls_disable_verify,
                          debug, supported_drafts=supported_drafts)
    try:
        async with asyncio.timeout(timeout):
            async with client.connect() as session:
                await session.client_session_init()
                sessions["subscriber"] = _session_meta(session)
                draft = session.negotiated_draft
                if draft < 18:
                    session.close()
                    return TestResult(
                        name=name, passed=True, skipped=True,
                        skip_reason=f"RENDEZVOUS_TIMEOUT is draft-18; "
                                    f"negotiated draft-{draft}",
                        duration_ms=(time.monotonic() - t0) * 1000,
                        sessions=sessions)
                try:
                    async with asyncio.timeout(2.0):
                        await session.subscribe(
                            namespace="nonexistent/rendezvous",
                            track_name="test-track",
                            parameters={_RENDEZVOUS_TIMEOUT: 500},
                            wait_response=True)
                    code = None
                except MOQTRequestError as e:
                    code = int(_check_reply(e).error_code)
                session.close()
    except Exception as e:
        return TestResult(
            name=name, passed=False,
            duration_ms=(time.monotonic() - t0) * 1000,
            sessions=sessions,
            message=f"Failed: {_format_exc(e)}",
            expected="REQUEST_ERROR TIMEOUT", received=_format_exc(e))
    if code == RequestErrorCode.TIMEOUT:
        passed, msg = True, "REQUEST_ERROR TIMEOUT received"
    elif code is None:
        passed, msg = False, "SUBSCRIBE_OK for a track nobody publishes"
    else:
        passed, msg = False, f"REQUEST_ERROR code={code:#x}, expected TIMEOUT"
    return TestResult(
        name=name, passed=passed,
        duration_ms=(time.monotonic() - t0) * 1000,
        sessions=sessions, message=msg,
        expected="REQUEST_ERROR TIMEOUT")


async def _serve_forwarded_subscribe(session, msg):
    """Publisher-side handler: serve the relay's forwarded SUBSCRIBE so
    forward-and-wait relays (e.g. moqtail) complete the downstream
    SUBSCRIBE_OK. Mirrors loopback_bench's _on_subscribe and moq-rs's
    serve loop — answer SUBSCRIBE_OK and generate the track. Eager relays
    that ack the subscriber directly never forward, so this stays unused
    for them."""
    track = PublishedTrack(
        session,
        namespace=INTEROP_NAMESPACE,
        trackname=INTEROP_TRACK,
        object_size=64, group_size=10, num_subgroups=1, rate=50,
    )
    track._quiet = True
    track._stats_header_printed = True
    ok = session.subscribe_ok(request_msg=msg)
    track.track_alias = ok.track_alias
    track._generating = True
    await track.generate(session, ok.track_alias)


async def test_announce_subscribe(host, port, path, use_quic,
                                  tls_disable_verify, debug,
                                  supported_drafts=None, compat=frozenset(),
                                  timeout=10.0) -> TestResult:
    """Test 5: Two connections — publisher announces, subscriber subscribes."""
    t0 = time.monotonic()
    sessions = {}

    try:
        async with asyncio.timeout(timeout):
            # Publisher connection. Serve the relay's forwarded SUBSCRIBE
            # so forward-and-wait relays (moqtail) complete the OK.
            pub_client = _make_client(host, port, path, use_quic,
                                      tls_disable_verify, debug, supported_drafts=supported_drafts)
            pub_client.register_handler(
                MOQTMessageType.SUBSCRIBE, _serve_forwarded_subscribe)
            sub_client = _make_client(host, port, path, use_quic,
                                      tls_disable_verify, debug, supported_drafts=supported_drafts)

            async with pub_client.connect() as pub_session:
                await pub_session.client_session_init()
                sessions["publisher"] = _session_meta(pub_session)

                await pub_session.publish_namespace(
                    namespace=INTEROP_NAMESPACE,
                    parameters=_PUB_NS_PARAMS,
                    wait_response=True,
                )

                # Subscriber connection
                async with sub_client.connect() as sub_session:
                    await sub_session.client_session_init()
                    sessions["subscriber"] = _session_meta(sub_session)

                    pending_hold = False
                    try:
                        async with asyncio.timeout(_SUBSCRIBE_WAIT):
                            await sub_session.subscribe(
                                namespace=INTEROP_NAMESPACE,
                                track_name=INTEROP_TRACK,
                                wait_response=True,
                            )
                        msg = "SUBSCRIBE_OK received — relay routed subscription"
                        passed = True
                    except asyncio.TimeoutError:
                        # Forward-and-wait relays (e.g. moqtail) hold the
                        # subscription pending until the upstream publisher
                        # serves data — no eager SUBSCRIBE_OK arrives. A held
                        # subscription is a valid relay model, not a failure
                        # (moq-rs treats it the same). Annotated so the pass
                        # stays visible as a non-eager outcome. A real
                        # SUBSCRIBE_ERROR (below) is still a fail.
                        msg = ("relay holds subscription pending "
                               "(forward-and-wait); no SUBSCRIBE_OK within "
                               f"{_SUBSCRIBE_WAIT:.0f}s")
                        passed = True
                        pending_hold = True
                    except MOQTRequestError as e:
                        try:
                            _check_reply(e)
                            msg = f"SUBSCRIBE_ERROR: upstream subscribe failed: {e.reason}"
                        except _NoReply as closed:
                            msg = f"upstream subscribe: {closed}"
                        passed = False

                    sub_session.close()
                pub_session.close()

        return TestResult(
            name="announce-subscribe", passed=passed,
            duration_ms=(time.monotonic() - t0) * 1000,
            sessions=sessions,
            message=msg,
            compat=pending_hold,
            compat_note=(
                "relay held the subscription pending without an eager "
                "SUBSCRIBE_OK; accepted as a valid forward-and-wait relay "
                "model (matches moq-rs)") if pending_hold else "",
        )
    except Exception as e:
        return TestResult(
            name="announce-subscribe", passed=False,
            duration_ms=(time.monotonic() - t0) * 1000,
            sessions=sessions,
            message=f"Failed: {_format_exc(e)}",
            received=_format_exc(e),
        )


async def test_namespace_discovery(host, port, path, use_quic,
                                   tls_disable_verify, debug,
                                   supported_drafts=None,
                                   compat=frozenset(),
                                   timeout=15.0) -> TestResult:
    """Test 7: A subscriber knowing only the namespace learns the trackname.

    d16 answers SUBSCRIBE_NAMESPACE with a PUBLISH per track. d18
    reports namespaces first (NAMESPACE) and answers a second request,
    SUBSCRIBE_TRACKS, with the PUBLISH — and moved SUBSCRIBE_NAMESPACE
    from 0x11 to 0x50. SubscribedTrack walks whichever shape the
    negotiated draft requires, so this asserts the outcome, not the
    message sequence, and holds across every draft.
    """
    t0 = time.monotonic()
    sessions = {}
    reply = None
    try:
        async with asyncio.timeout(timeout):
            pub_client = _make_client(host, port, path, use_quic,
                                      tls_disable_verify, debug,
                                      supported_drafts=supported_drafts)
            pub_client.register_handler(
                MOQTMessageType.SUBSCRIBE, _serve_forwarded_subscribe)
            sub_client = _make_client(host, port, path, use_quic,
                                      tls_disable_verify, debug,
                                      supported_drafts=supported_drafts)

            async with pub_client.connect() as pub_session:
                await pub_session.client_session_init()
                sessions["publisher"] = _session_meta(pub_session)
                track = PublishedTrack(
                    pub_session,
                    namespace=INTEROP_NAMESPACE,
                    trackname=INTEROP_TRACK,
                    object_size=64, group_size=10, num_subgroups=1, rate=50,
                )
                track._quiet = True
                track._stats_header_printed = True
                # Announce the namespace as well as the track: d18
                # enumerates namespaces, and a relay learns a namespace
                # exists from PUBLISH_NAMESPACE, not from PUBLISH.
                # d16 needs the PUBLISH for the fused response.
                await track.publish(announce_namespace=True,
                                    publish_track=True)
                reply = _publish_reply(pub_session, track.request_id)

                async with sub_client.connect() as sub_session:
                    await sub_session.client_session_init()
                    sessions["subscriber"] = _session_meta(sub_session)
                    discovered = SubscribedTrack(
                        sub_session, INTEROP_NAMESPACE)
                    discovered._quiet = True
                    # The relay may offer other tracks in the namespace.
                    await discovered.subscribe(
                        timeout=timeout / 2,
                        expected_trackname=INTEROP_TRACK)
                    found = discovered.trackname
                    passed = found == INTEROP_TRACK
                    msg = (f"discovered '{found}'" if passed else
                           f"discovered '{found}', expected "
                           f"'{INTEROP_TRACK}'")
                    sub_session.close()
                pub_session.close()

        return _skip_unsupported_publish(TestResult(
            name="namespace-discovery", passed=passed,
            duration_ms=(time.monotonic() - t0) * 1000,
            sessions=sessions,
            message=msg,
            expected=f"PUBLISH announcing '{INTEROP_TRACK}'",
            received=str(found),
        ), reply)
    except Exception as e:
        return _skip_unsupported_publish(TestResult(
            name="namespace-discovery", passed=False,
            duration_ms=(time.monotonic() - t0) * 1000,
            sessions=sessions,
            message=f"Failed: {_format_exc(e)}",
            expected=f"PUBLISH announcing '{INTEROP_TRACK}'",
            received=_format_exc(e),
        ), reply)


async def test_subscribe_before_announce(host, port, path, use_quic,
                                         tls_disable_verify, debug,
                                         supported_drafts=None,
                                         compat=frozenset(),
                                         timeout=7.0) -> TestResult:
    """Test 6: Subscriber connects first, publisher 500ms later. Both outcomes valid."""
    moq_dev_compat = _compat_active(compat, "moq-dev")
    moq_rs_compat = _compat_active(compat, "moq-rs")
    # Interop policy (default): any structured error answers the assertion
    # "did the relay refuse the bad request?" — yes. The exact code is
    # noted, not required (relays return non-spec codes like 404). A
    # timeout / transport error still fails.
    accept_any_error = True
    t0 = time.monotonic()
    sessions = {}
    sub_response = None

    try:
        async with asyncio.timeout(timeout):
            sub_client = _make_client(host, port, path, use_quic,
                                      tls_disable_verify, debug, supported_drafts=supported_drafts)
            pub_client = _make_client(host, port, path, use_quic,
                                      tls_disable_verify, debug, supported_drafts=supported_drafts)

            async with sub_client.connect() as sub_session:
                await sub_session.client_session_init()
                sessions["subscriber"] = _session_meta(sub_session)

                # Subscriber sends SUBSCRIBE before publisher announces
                sub_task = asyncio.create_task(
                    sub_session.subscribe(
                        namespace=INTEROP_NAMESPACE,
                        track_name=INTEROP_TRACK,
                        wait_response=True,
                    )
                )

                # Wait 500ms then publisher connects and announces
                await asyncio.sleep(0.5)

                async with pub_client.connect() as pub_session:
                    await pub_session.client_session_init()
                    sessions["publisher"] = _session_meta(pub_session)

                    await pub_session.publish_namespace(
                        namespace=INTEROP_NAMESPACE,
                        parameters=_PUB_NS_PARAMS,
                        wait_response=True,
                    )

                    # Wait for subscriber response (may have already arrived)
                    try:
                        async with asyncio.timeout(2.0):
                            sub_response = await sub_task
                    except MOQTRequestError as e:
                        sub_response = _check_reply(e)  # a valid outcome
                    except asyncio.TimeoutError:
                        sub_response = None

                    pub_session.close()
                sub_session.close()

        # Valid outcomes: SUBSCRIBE_OK (relay buffered pre-announce sub)
        # OR a structured SUBSCRIBE_ERROR with a spec-defined code
        # (relay chose not to buffer — represented by codes like
        # TRACK_DOES_NOT_EXIST or UNINTERESTED). INTERNAL_ERROR (0x0)
        # is rejected: it signals a server-side failure, not a policy
        # choice, and should not pass a conformance test.
        compat_used = False
        compat_reason = ""
        if sub_response is None:
            msg = "Timeout waiting for subscriber response"
            passed = False
        elif isinstance(sub_response, MOQTRequestError):
            code = int(sub_response.error_code)
            spec_ok = code in SUBSCRIBE_BENIGN_ERROR_CODES
            if spec_ok:
                msg = f"Error received (valid: relay didn't buffer): code={sub_response.error_code}"
                passed = True
            elif accept_any_error and _is_refusal(code, compat):
                impl = "moq-rs" if moq_rs_compat else ("moq-dev" if moq_dev_compat else "relay")
                msg = (
                    f"Non-spec error code={sub_response.error_code} accepted "
                    f"as benign 'did not buffer'"
                )
                passed = True
                compat_used = True
                compat_reason = (
                    f"{impl} returns non-spec error code "
                    f"{sub_response.error_code} for not-found; spec "
                    f"expects a benign code"
                )
            else:
                msg = (
                    f"Non-conformant error: expected a benign code "
                    f"(TRACK_DOES_NOT_EXIST / UNAUTHORIZED / TIMEOUT / "
                    f"NOT_SUPPORTED), got code={sub_response.error_code}"
                )
                passed = False
        else:
            msg = ("SUBSCRIBE_OK received after delayed announce "
                   "(relay buffered)")
            passed = True

        return TestResult(
            name="subscribe-before-announce", passed=passed,
            duration_ms=(time.monotonic() - t0) * 1000,
            sessions=sessions,
            message=msg,
            compat=compat_used,
            compat_note=compat_reason,
        )
    except Exception as e:
        return TestResult(
            name="subscribe-before-announce", passed=False,
            duration_ms=(time.monotonic() - t0) * 1000,
            sessions=sessions,
            message=f"Failed: {_format_exc(e)}",
            received=_format_exc(e),
        )


# ---------------------------------------------------------------------------
# Data plane (docs/tests/data-plane/)
# ---------------------------------------------------------------------------

# data-subgroup-basic canonical case: one subgroup per group, as the MoQT
# Test tuple appended to the routing prefix of the subscribed namespace.
DATA_SUBGROUP_BASIC_REVISION = 2
DATA_SUBGROUP_BASIC_CASE = ("moq-test-00", "0", "0", "0", "2", "4", "5", "64",
                            "32", "2", "1", "1", "0", "-1", "-1", "0")
_DATA_GROUPS = 3
_DATA_OBJECTS = 5
_DATA_PRIORITY = 128
_DATA_FILL = b"t"
_DATA_PHASE_S = 5.0
_DATA_DELIVERY_S = 10.0
# PUBLISH_DONE Stream Count from a publisher that cannot count its streams.
_UNKNOWN_STREAM_COUNT = (1 << 62) - 1


def _run_id() -> str:
    """Run-unique namespace field: 128 random bits, lowercase hex."""
    return secrets.token_hex(16)


def _sendable(p) -> bool:
    """The MoQT Test cases this publisher serves: one subgroup per group,
    no End of Group markers, extensions or delivery timeout."""
    return (p.fp == 0 and not p.markers and p.int_ext < 0 and p.var_ext < 0
            and not p.pub_timeout)


def _data_object_size(object_id: int) -> int:
    return 64 if object_id == 0 else 32


def _as_bytes(value) -> bytes:
    return value.encode() if isinstance(value, str) else bytes(value)


def _is_normal(status) -> bool:
    return status is None or status == ObjectStatus.NORMAL


class _DataPublisher:
    """Publisher role: accepts the relay's SUBSCRIBE for one Full Track
    Name and sends the canonical case on it."""

    def __init__(self, namespace: tuple, track_name: bytes):
        self.namespace = namespace
        self.track_name = track_name
        self.request = None
        self.track_alias = None
        self.forward = None
        # The relay ended the upstream subscription (STOP_SENDING, reset
        # or UNSUBSCRIBE): there is no request stream left for PUBLISH_DONE.
        self.cancelled = False
        self.done_sent = False
        # The group whose subgroup stream is being written.
        self.group = None
        # The MoQT Test parameters the subscribed namespace selected.
        self.params = None
        self.subscribed = asyncio.Event()

    async def on_subscribe(self, session, msg):
        ns = tuple(_as_bytes(f) for f in msg.track_namespace)
        params = None
        if (ns[:len(self.namespace)] == self.namespace
                and _as_bytes(msg.track_name) == self.track_name
                and self.request is None):
            try:
                params = parse_moq_test(ns[len(self.namespace):])
            except ValueError:
                pass
        if params is None or not _sendable(params):
            session.subscribe_error(request_id=msg.request_id,
                                    error_code=RequestErrorCode.DOES_NOT_EXIST,
                                    reason="track does not exist")
            return
        self.params = params
        ok = session.subscribe_ok(request_msg=msg)
        self.request = msg
        self.track_alias = ok.track_alias
        self.forward = getattr(msg, "forward", None)
        session.register_request_cancel_handler(
            msg.request_id, lambda _rid: setattr(self, "cancelled", True))
        self.subscribed.set()

    async def send(self, session) -> int:
        """One subgroup stream per group, ended by FIN with no end-of-group
        signal, then PUBLISH_DONE. Returns the number of streams opened."""
        prof = profile_for(session.negotiated_draft)
        p = self.params
        groups = range(p.start_group, p.last_group + 1, p.g_inc)
        objects = range(p.start_object, p.last_object + 1, p.o_inc)
        streams = 0
        for group_id in groups:
            self.group = group_id
            stream_id = await session.open_uni_stream()
            streams += 1
            header = SubgroupHeader(
                track_alias=self.track_alias, group_id=group_id,
                subgroup_id=0, publisher_priority=_DATA_PRIORITY, prof=prof)
            session.stream_write(stream_id, header.serialize().data)
            for object_id in objects:
                if group_id != p.start_group or object_id != p.start_object:
                    await asyncio.sleep(p.freq_ms / 1000)
                size = p.size0 if object_id == p.start_object else p.size_gt0
                buf = header.next_object(payload=_DATA_FILL * size,
                                         object_id=object_id)
                await session.stream_write_drain(stream_id, buf.data)
            session.stream_write(stream_id, b"", end_stream=True)
        if not self.cancelled:
            session.subscribe_done(
                request_id=self.request.request_id,
                status_code=SubscribeDoneCode.TRACK_ENDED,
                stream_count=streams, reason="track ended")
            self.done_sent = True
        return streams


class _DataSubscriber:
    """Subscriber role: records every object, every stream end and the
    PUBLISH_DONE."""

    def __init__(self):
        # (group, subgroup, object, priority, status, payload)
        self.objects = []
        self.streams_ended = 0
        self.streams_reset = 0
        self.done = None
        self._changed = asyncio.Event()

    def on_object(self, msg, size, ts, group_id, subgroup_id):
        # The object header is reused across a stream: copy what is checked.
        gid = getattr(msg, "group_id", None)
        self.objects.append((
            group_id if gid is None else gid, subgroup_id, msg.object_id,
            getattr(msg, "publisher_priority", None),
            getattr(msg, "status", None), bytes(msg.payload or b"")))

    def on_stream_end(self, group_id, subgroup_id, clean=True, reset_code=0):
        self.streams_ended += 1
        if not clean:
            self.streams_reset += 1
        self._changed.set()

    def on_done(self, msg):
        self.done = msg
        self._changed.set()

    def _drained(self) -> bool:
        if self.done is None:
            return False
        count = self.done.stream_count
        return (count != _UNKNOWN_STREAM_COUNT
                and self.streams_ended >= (count or 0))

    async def drain(self, deadline: float) -> None:
        """Until PUBLISH_DONE has arrived and Stream Count streams have
        ended; with the unknown-count sentinel, until the deadline."""
        loop = asyncio.get_running_loop()
        while not self._drained():
            remaining = deadline - loop.time()
            if remaining <= 0:
                return
            self._changed.clear()
            try:
                async with asyncio.timeout(remaining):
                    await self._changed.wait()
            except TimeoutError:
                return


def _data_problems(objects) -> list:
    """Deviations from the canonical object set: bad objects in arrival
    order, then missing objects in location order."""
    problems, seen = [], set()
    for gid, sgid, oid, prio, status, payload in objects:
        if not _is_normal(status):
            continue
        loc = f"{gid}.{oid}"
        if (gid, oid) in seen:
            problems.append(f"duplicate object {loc}")
            continue
        seen.add((gid, oid))
        if gid not in range(_DATA_GROUPS) or oid not in range(_DATA_OBJECTS):
            problems.append(f"unexpected object {loc}")
            continue
        if sgid != 0:
            problems.append(f"object {loc} on subgroup {sgid}, expected 0")
        if prio != _DATA_PRIORITY:
            problems.append(
                f"object {loc} priority {prio}, expected {_DATA_PRIORITY}")
        size = _data_object_size(oid)
        if len(payload) != size:
            problems.append(f"object {loc} payload {len(payload)} bytes, "
                            f"expected {size}")
        elif payload != _DATA_FILL * size:
            problems.append(f"object {loc} payload bytes are not all 0x74")
    for gid in range(_DATA_GROUPS):
        for oid in range(_DATA_OBJECTS):
            if (gid, oid) not in seen:
                problems.append(f"missing object {gid}.{oid}")
    return problems


async def test_data_subgroup_basic(host, port, path, use_quic,
                                   tls_disable_verify, debug,
                                   supported_drafts=None,
                                   compat=frozenset()) -> TestResult:
    """data-subgroup-basic: three groups of five objects, one subgroup
    stream per group, relayed from publisher to subscriber and checked
    object by object. The publisher announces the routing prefix
    ("moq-test", name, run id); the subscriber appends the MoQT Test tuple."""
    name = "data-subgroup-basic"
    t0 = time.monotonic()
    loop = asyncio.get_running_loop()
    sessions = {}
    prefix = (*_NS_PREFIX, "moq-test", name, _run_id())
    namespace = "/".join(prefix)
    pub = _DataPublisher(tuple(f.encode() for f in prefix), b"track")
    sub = _DataSubscriber()
    pub_client = _make_client(host, port, path, use_quic, tls_disable_verify,
                              debug, supported_drafts=supported_drafts)
    pub_client.register_handler(MOQTMessageType.SUBSCRIBE, pub.on_subscribe)
    sub_client = _make_client(host, port, path, use_quic, tls_disable_verify,
                              debug, supported_drafts=supported_drafts)

    def result(passed: bool, message: str) -> TestResult:
        return TestResult(
            name=name, passed=passed,
            duration_ms=(time.monotonic() - t0) * 1000,
            sessions=sessions, spec_revision=DATA_SUBGROUP_BASIC_REVISION,
            message=message)

    step = "publisher SETUP"
    try:
        async with asyncio.timeout(_DATA_PHASE_S) as phase:
            async with pub_client.connect() as pub_session:
                await pub_session.client_session_init()
                sessions["publisher"] = _session_meta(pub_session)

                step = "PUBLISH_NAMESPACE"
                phase.reschedule(loop.time() + _DATA_PHASE_S)
                await pub_session.publish_namespace(
                    namespace=namespace, parameters=_PUB_NS_PARAMS,
                    wait_response=True)

                step = "subscriber SETUP"
                phase.reschedule(loop.time() + _DATA_PHASE_S)
                async with sub_client.connect() as sub_session:
                    await sub_session.client_session_init()
                    sessions["subscriber"] = _session_meta(sub_session)

                    # FORWARD, SUBSCRIBER_PRIORITY and SUBSCRIPTION_FILTER
                    # are omitted.
                    step = "SUBSCRIBE"
                    phase.reschedule(loop.time() + _DATA_PHASE_S)
                    track = SubscribedTrack(
                        sub_session,
                        "/".join((namespace, *DATA_SUBGROUP_BASIC_CASE)),
                        "track", on_object=sub.on_object, on_done=sub.on_done)
                    await track.subscribe(
                        forward=None, group_order=GroupOrder.ASCENDING,
                        filter_type=None)
                    sub_session.register_stream_end_handler(
                        track.track_alias, sub.on_stream_end)

                    step = "upstream SUBSCRIBE"
                    await pub.subscribed.wait()
                    if pub.forward == 0:
                        return result(False, "relay subscribed upstream "
                                             "with Forward State 0")

                    step = "object delivery"
                    deadline = loop.time() + _DATA_DELIVERY_S
                    phase.reschedule(deadline + 1.0)
                    sent = await pub.send(pub_session)
                    await sub.drain(deadline)
                    sub_session.close()
                pub_session.close()
    except TimeoutError:
        return result(False, f"timed out waiting for {step}")
    except MOQTRequestError as e:
        return result(False, _refused(step, e))
    except MOQTStreamStopped:
        return result(False, f"relay stopped the subgroup stream for group "
                             f"{pub.group}")
    except Exception as e:
        return result(False, f"{step} failed: {_format_exc(e)}")

    problems = _data_problems(sub.objects)
    done = sub.done
    if done is None:
        problems.insert(0, "no downstream PUBLISH_DONE")
    if not pub.done_sent:
        problems.insert(0, "relay cancelled the upstream subscription "
                           "before PUBLISH_DONE")
        count = "none"
    elif done is None:
        count = "none"
    else:
        count = ("unknown" if done.stream_count == _UNKNOWN_STREAM_COUNT
                 else done.stream_count)
        if done.status_code != SubscribeDoneCode.TRACK_ENDED:
            problems.insert(0, f"downstream PUBLISH_DONE status "
                               f"{done.status_code}, expected TRACK_ENDED")
        if count != "unknown" and sub.streams_ended < (count or 0):
            problems.append(f"{sub.streams_ended} of {count} downstream "
                            f"streams ended")
    received = sum(1 for o in sub.objects if _is_normal(o[4]))
    summary = (f"{received} objects received; Stream Count upstream {sent}, "
               f"downstream {count}")
    if sub.streams_reset:
        summary += f"; {sub.streams_reset} downstream stream(s) reset"
    if problems:
        return result(False, f"{problems[0]} ({len(problems)} problem(s)); "
                             f"{summary}")
    return result(True, summary)


_HISTORY_GROUP = 5          # objects per group on the relayed track
_HISTORY_WAIT_S = 5.0       # until the relay has forwarded the groups


async def _relay_history(host, port, path, use_quic, tls_disable_verify,
                         debug, supported_drafts, name, sessions, body,
                         whole=1):
    """Run `body(sub_client, namespace, first_group)` once the relay has
    forwarded `whole` complete groups, from `first_group` on, of a live
    publisher's track to a subscriber, so they are history the relay
    can serve."""
    loop = asyncio.get_running_loop()
    prefix = (*_NS_PREFIX, "moq-test", name, _run_id())
    namespace = "/".join(prefix)
    pub_client = _make_client(host, port, path, use_quic, tls_disable_verify,
                              debug, supported_drafts=supported_drafts)
    sub_client = _make_client(host, port, path, use_quic, tls_disable_verify,
                              debug, supported_drafts=supported_drafts)
    async with pub_client.connect() as pub_session:
        await pub_session.client_session_init()
        sessions["publisher"] = _session_meta(pub_session)
        # A relay may forward the FETCH here rather than serve its cache.
        track = PublishedTrack(pub_session, namespace=namespace,
                               trackname="track", object_size=64,
                               group_size=_HISTORY_GROUP, rate=50,
                               fetch_history_bytes=1 << 20)
        await track.publish(announce_namespace=True, publish_track=False)
        groups = []
        two_groups = loop.create_future()

        def on_object(msg, _size, _recv, group_id=None, *_):
            g = getattr(msg, "group_id", group_id)
            if g not in groups:
                groups.append(g)
            if len(groups) >= whole + 2 and not two_groups.done():
                two_groups.set_result(None)

        async with sub_client.connect() as sub_session:
            await sub_session.client_session_init()
            sessions["subscriber"] = _session_meta(sub_session)
            live = SubscribedTrack(sub_session, namespace, "track",
                                   on_object=on_object)
            await live.subscribe()
            await asyncio.wait_for(two_groups, _HISTORY_WAIT_S)
            # groups[0] may have been joined mid-group; groups[1] is whole.
            return await body(sub_client, namespace, groups[1])


def _history_result(name, t0, sessions, fetched, what):
    n = len(fetched)
    return TestResult(
        name=name, passed=n > 0,
        duration_ms=(time.monotonic() - t0) * 1000, sessions=sessions,
        message=(f"{n} objects received by {what}" if n
                 else f"no objects received by {what}"),
        expected="" if n else f"objects from {what}",
        received="" if n else "0 objects")


def _fetch_problems(objects, groups, descending=False) -> list:
    """Deviations of FETCH `objects` [(group, object, status)] from the
    complete `groups`: duplicate, unexpected and missing objects and,
    descending, any object not after its predecessor in that order.
    Status objects count only for the order."""
    problems, seen, prev = [], set(), None
    for gid, oid, status in objects:
        if descending and prev is not None and (
                gid > prev[0] or (gid == prev[0] and oid <= prev[1])):
            problems.append(f"object {gid}.{oid} after {prev[0]}.{prev[1]} "
                            f"in descending order")
        prev = (gid, oid)
        if not _is_normal(status):
            continue
        if (gid, oid) in seen:
            problems.append(f"duplicate object {gid}.{oid}")
            continue
        seen.add((gid, oid))
        if gid not in groups or oid not in range(_HISTORY_GROUP):
            problems.append(f"unexpected object {gid}.{oid}")
    want = {(g, o) for g in groups for o in range(_HISTORY_GROUP)}
    missing = sorted(want - seen)
    if missing:
        first = ", ".join(f"{g}.{o}" for g, o in missing[:5])
        problems.append(f"missing {len(missing)} object(s): {first}")
    return problems


def _fetch_result(name, t0, sessions, objects, groups, what,
                  descending=False):
    """Pass when `what` returned exactly the complete `groups`."""
    problems = _fetch_problems(objects, groups, descending)
    n = sum(1 for o in objects if _is_normal(o[2]))
    span = (f"group {groups[0]}" if len(groups) == 1
            else f"groups {groups[0]}-{groups[-1]}")
    summary = f"{n} objects of {span} received by {what}"
    if descending:
        summary += " in descending order"
    duration_ms = (time.monotonic() - t0) * 1000
    if not problems:
        return TestResult(name=name, passed=True, duration_ms=duration_ms,
                          sessions=sessions, message=summary)
    return TestResult(
        name=name, passed=False, duration_ms=duration_ms, sessions=sessions,
        message=f"{problems[0]} ({len(problems)} problem(s)); {summary}",
        expected=f"{len(groups) * _HISTORY_GROUP} objects of {span}",
        received=f"{n} objects")


async def _fetch_groups(session, namespace, first, last, objects,
                        group_order=None):
    """FETCH groups `first`..`last` whole, appending each object as
    (group, object, status), until the FETCH stream ends."""
    session.on_fetch_object = lambda msg, *_: objects.append(
        (msg.group_id, msg.object_id, getattr(msg, "status", None)))
    ok = await session.fetch(
        namespace=namespace, track_name="track", group_order=group_order,
        start_group=first, start_object=0, end_group=last, end_object=0,
        wait_response=True)
    await session.await_fetch_done(ok.request_id, timeout=5)


async def test_fetch(host, port, path, use_quic, tls_disable_verify,
                     debug, supported_drafts=None, compat=frozenset(),
                     timeout=15.0) -> TestResult:
    """FETCH: a standalone FETCH of a group the relay has already
    forwarded returns that group's objects, all of them and no others."""
    t0 = time.monotonic()
    sessions = {}
    fetched = []
    groups = []

    async def body(sub_client, namespace, group):
        groups.append(group)
        async with sub_client.connect() as session:
            await session.client_session_init()
            sessions["fetcher"] = _session_meta(session)
            await _fetch_groups(session, namespace, group, group, fetched)

    try:
        async with asyncio.timeout(timeout):
            await _relay_history(host, port, path, use_quic,
                                 tls_disable_verify, debug, supported_drafts,
                                 "fetch", sessions, body)
    except Exception as e:
        return TestResult(
            name="fetch", passed=False,
            duration_ms=(time.monotonic() - t0) * 1000, sessions=sessions,
            message=f"Failed: {_format_exc(e)}",
            expected="FETCH_OK and the group's objects",
            received=_format_exc(e))
    return _fetch_result("fetch", t0, sessions, fetched, groups, "the FETCH")


async def test_fetch_descending(host, port, path, use_quic,
                                tls_disable_verify, debug,
                                supported_drafts=None, compat=frozenset(),
                                timeout=15.0) -> TestResult:
    """fetch-descending: a FETCH of two complete groups in Descending
    group order returns both, the later group first, objects ascending
    within each."""
    name = "fetch-descending"
    t0 = time.monotonic()
    sessions = {}
    fetched = []
    groups = []

    async def body(sub_client, namespace, group):
        groups.extend((group, group + 1))
        async with sub_client.connect() as session:
            await session.client_session_init()
            sessions["fetcher"] = _session_meta(session)
            await _fetch_groups(session, namespace, group, group + 1,
                                fetched, group_order=GroupOrder.DESCENDING)

    try:
        async with asyncio.timeout(timeout):
            await _relay_history(host, port, path, use_quic,
                                 tls_disable_verify, debug, supported_drafts,
                                 name, sessions, body, whole=2)
    except Exception as e:
        return TestResult(
            name=name, passed=False,
            duration_ms=(time.monotonic() - t0) * 1000, sessions=sessions,
            message=f"Failed: {_format_exc(e)}",
            expected="FETCH_OK and two groups in descending order",
            received=_format_exc(e))
    return _fetch_result(name, t0, sessions, fetched, groups, "the FETCH",
                         descending=True)


# Groups past the Largest Object that fetch-error-recovery asks for.
_FETCH_BEYOND = 1000


async def test_fetch_error_recovery(host, port, path, use_quic,
                                    tls_disable_verify, debug,
                                    supported_drafts=None,
                                    compat=frozenset(),
                                    timeout=15.0) -> TestResult:
    """fetch-error-recovery: a FETCH starting past the Largest Object is
    refused with INVALID_RANGE; a valid FETCH on the same session then
    returns its whole group."""
    name = "fetch-error-recovery"
    t0 = time.monotonic()
    sessions = {}
    fetched = []
    groups = []
    refusal = []

    async def body(sub_client, namespace, group):
        groups.append(group)
        async with sub_client.connect() as session:
            await session.client_session_init()
            sessions["fetcher"] = _session_meta(session)
            beyond = group + _FETCH_BEYOND
            try:
                await session.fetch(
                    namespace=namespace, track_name="track",
                    start_group=beyond, start_object=0,
                    end_group=beyond + 1, end_object=0, wait_response=True)
                refusal.append(None)
            except MOQTRequestError as e:
                refusal.append(canonical_request_error(
                    int(_check_reply(e).error_code), session._profile))
            if refusal[0] == RequestErrorCode.INVALID_RANGE:
                await _fetch_groups(session, namespace, group, group, fetched)

    try:
        async with asyncio.timeout(timeout):
            await _relay_history(host, port, path, use_quic,
                                 tls_disable_verify, debug, supported_drafts,
                                 name, sessions, body)
    except Exception as e:
        return TestResult(
            name=name, passed=False,
            duration_ms=(time.monotonic() - t0) * 1000, sessions=sessions,
            message=f"Failed: {_format_exc(e)}",
            expected="INVALID_RANGE, then FETCH_OK and the group's objects",
            received=_format_exc(e))
    code = refusal[0] if refusal else None
    if code != RequestErrorCode.INVALID_RANGE:
        got = ("FETCH_OK" if code is None else
               f"REQUEST_ERROR code={code:#x}")
        return TestResult(
            name=name, passed=False,
            duration_ms=(time.monotonic() - t0) * 1000, sessions=sessions,
            message=f"FETCH past the Largest Object answered {got}",
            expected="REQUEST_ERROR INVALID_RANGE", received=got)
    return _fetch_result(name, t0, sessions, fetched, groups,
                         "the FETCH after INVALID_RANGE")


async def test_join(host, port, path, use_quic, tls_disable_verify,
                    debug, supported_drafts=None, compat=frozenset(),
                    timeout=15.0) -> TestResult:
    """JOIN: SUBSCRIBE plus a joining FETCH one group back, against a
    live track the relay has already forwarded, returns the earlier
    group's objects."""
    t0 = time.monotonic()
    sessions = {}
    fetched = []

    async def body(sub_client, namespace, _group):
        async with sub_client.connect() as session:
            await session.client_session_init()
            sessions["joiner"] = _session_meta(session)
            session.on_fetch_object = lambda msg, *_: fetched.append(msg)
            _, fetch_ok = await session.join(
                namespace=namespace, track_name="track",
                fetch_type=FetchType.RELATIVE_JOINING, joining_start=1,
                wait_response=True)
            await session.await_fetch_done(fetch_ok.request_id, timeout=5)

    try:
        async with asyncio.timeout(timeout):
            await _relay_history(host, port, path, use_quic,
                                 tls_disable_verify, debug, supported_drafts,
                                 "join", sessions, body)
    except Exception as e:
        return TestResult(
            name="join", passed=False,
            duration_ms=(time.monotonic() - t0) * 1000, sessions=sessions,
            message=f"Failed: {_format_exc(e)}",
            expected="SUBSCRIBE_OK, FETCH_OK and earlier objects",
            received=_format_exc(e))
    return _history_result("join", t0, sessions, fetched, "the joining FETCH")


# ---------------------------------------------------------------------------
# Namespace subscription and direct PUBLISH
# ---------------------------------------------------------------------------

SUBSCRIBE_NAMESPACE_LIFECYCLE_REVISION = 1
# d16 Subscribe Options: NAMESPACE messages, no PUBLISH.
_SUBSCRIBE_OPTIONS_NAMESPACE = 0x01
_LIFECYCLE_STEP_S = 5.0
_PUBLISHED_OBJECTS = 5


async def test_subscribe_namespace_lifecycle(host, port, path, use_quic,
                                             tls_disable_verify, debug,
                                             supported_drafts=None,
                                             compat=frozenset(),
                                             timeout=15.0) -> TestResult:
    """subscribe-namespace-lifecycle: a namespace subscriber hears
    NAMESPACE when a separate publisher publishes that namespace, then
    NAMESPACE_DONE when it is withdrawn. Draft-16 asks for NAMESPACE with
    Subscribe Options."""
    name = "subscribe-namespace-lifecycle"
    t0 = time.monotonic()
    sessions = {}
    namespace = f"{INTEROP_NAMESPACE}/{_run_id()}"
    expected = [("NAMESPACE", ()), ("NAMESPACE_DONE", ())]
    seen = []
    observed = []
    changed = asyncio.Event()

    def _record(kind):
        async def handler(session, msg):
            seen.append((kind, tuple(_as_bytes(f)
                                     for f in msg.namespace_suffix)))
            changed.set()
        return handler

    async def _until(n) -> bool:
        try:
            async with asyncio.timeout(_LIFECYCLE_STEP_S):
                while len(seen) < n:
                    changed.clear()
                    await changed.wait()
            return True
        except TimeoutError:
            return False

    def _result(passed, message, **kw):
        return TestResult(
            name=name, passed=passed,
            duration_ms=(time.monotonic() - t0) * 1000,
            sessions=sessions, message=message,
            spec_revision=SUBSCRIBE_NAMESPACE_LIFECYCLE_REVISION, **kw)

    sub_client = _make_client(host, port, path, use_quic,
                              tls_disable_verify, debug,
                              supported_drafts=supported_drafts)
    pub_client = _make_client(host, port, path, use_quic,
                              tls_disable_verify, debug,
                              supported_drafts=supported_drafts)
    try:
        async with asyncio.timeout(timeout):
            async with sub_client.connect() as sub_session:
                await sub_session.client_session_init()
                sessions["subscriber"] = _session_meta(sub_session)
                draft = sub_session.negotiated_draft
                sub_session.register_handler(
                    D16MessageType.NAMESPACE, _record("NAMESPACE"))
                sub_session.register_handler(
                    D16MessageType.NAMESPACE_DONE, _record("NAMESPACE_DONE"))
                await sub_session.subscribe_namespace(
                    namespace,
                    subscribe_options=(_SUBSCRIBE_OPTIONS_NAMESPACE
                                       if draft == 16 else 0),
                    wait_response=True)
                async with pub_client.connect() as pub_session:
                    await pub_session.client_session_init()
                    sessions["publisher"] = _session_meta(pub_session)
                    await pub_session.publish_namespace(
                        namespace=namespace, parameters=_PUB_NS_PARAMS,
                        wait_response=True)
                    if await _until(1):
                        pub_session.publish_namespace_done(
                            namespace=namespace)
                        await _until(2)
                    # Teardown can produce NAMESPACE_DONE on its own.
                    observed = list(seen)
                    pub_session.close()
                sub_session.close()
    except Exception as e:
        return _result(False, f"Failed: {_format_exc(e)}",
                       expected="NAMESPACE then NAMESPACE_DONE",
                       received=_format_exc(e))

    got = ", ".join(f"{kind} {suffix}" for kind, suffix in observed)
    if observed[:2] == expected:
        return _result(True, "NAMESPACE then NAMESPACE_DONE received")
    if not observed:
        msg = f"no NAMESPACE within {_LIFECYCLE_STEP_S:g}s"
    elif observed == expected[:1]:
        msg = (f"NAMESPACE received, no NAMESPACE_DONE within "
               f"{_LIFECYCLE_STEP_S:g}s")
    else:
        msg = f"received {got}"
    return _result(False, msg,
                   expected="NAMESPACE (), NAMESPACE_DONE ()",
                   received=got or "nothing")


async def test_publish_track_only(host, port, path, use_quic,
                                  tls_disable_verify, debug,
                                  supported_drafts=None, compat=frozenset(),
                                  timeout=5.0) -> TestResult:
    """publish-track-only: PUBLISH a track nobody subscribes to, receive
    PUBLISH_OK, end the track with PUBLISH_DONE."""
    name = "publish-track-only"
    t0 = time.monotonic()
    sessions = {}
    reply = None
    client = _make_client(host, port, path, use_quic, tls_disable_verify,
                          debug, supported_drafts=supported_drafts)
    try:
        async with asyncio.timeout(timeout):
            async with client.connect() as session:
                await session.client_session_init()
                sessions["publisher"] = _session_meta(session)
                pub_msg = session.publish(namespace=INTEROP_NAMESPACE,
                                          track_name=INTEROP_TRACK)
                reply = _publish_reply(session, pub_msg.request_id)
                await session._await_response(pub_msg.request_id)
                session.subscribe_done(
                    request_id=pub_msg.request_id,
                    status_code=SubscribeDoneCode.TRACK_ENDED,
                    stream_count=0, reason="track ended")
                await asyncio.sleep(0.1)
                session.close()
        return TestResult(
            name=name, passed=True,
            duration_ms=(time.monotonic() - t0) * 1000,
            sessions=sessions,
            message="PUBLISH_OK received, PUBLISH_DONE sent")
    except Exception as e:
        return _skip_unsupported_publish(TestResult(
            name=name, passed=False,
            duration_ms=(time.monotonic() - t0) * 1000,
            sessions=sessions,
            message=f"Failed: {_format_exc(e)}",
            expected="PUBLISH_OK",
            received=_format_exc(e)), reply)


async def test_publish_track_subscribe(host, port, path, use_quic,
                                       tls_disable_verify, debug,
                                       supported_drafts=None,
                                       compat=frozenset(),
                                       timeout=15.0) -> TestResult:
    """publish-track-subscribe: a publisher PUBLISHes a track before any
    subscriber exists; a separate subscriber then SUBSCRIBEs to it and
    must receive its objects."""
    name = "publish-track-subscribe"
    t0 = time.monotonic()
    sessions = {}
    received = []
    enough = asyncio.Event()
    reply = None

    def _on_object(msg, *_):
        received.append(msg.object_id)
        if len(received) >= _PUBLISHED_OBJECTS:
            enough.set()

    pub_client = _make_client(host, port, path, use_quic,
                              tls_disable_verify, debug,
                              supported_drafts=supported_drafts)
    sub_client = _make_client(host, port, path, use_quic,
                              tls_disable_verify, debug,
                              supported_drafts=supported_drafts)
    try:
        async with asyncio.timeout(timeout):
            async with pub_client.connect() as pub_session:
                await pub_session.client_session_init()
                sessions["publisher"] = _session_meta(pub_session)
                track = PublishedTrack(
                    pub_session,
                    namespace=INTEROP_NAMESPACE,
                    trackname=INTEROP_TRACK,
                    object_size=64, group_size=10, num_subgroups=1, rate=50,
                )
                track._quiet = True
                track._stats_header_printed = True
                await track.publish(publish_track=True)
                reply = _publish_reply(pub_session, track.request_id, track)
                # The relay holds the track only once it has answered; a
                # SUBSCRIBE on another connection can overtake the PUBLISH.
                await asyncio.wait({reply}, timeout=_PUBLISH_REPLY_WAIT)

                async with sub_client.connect() as sub_session:
                    await sub_session.client_session_init()
                    sessions["subscriber"] = _session_meta(sub_session)
                    subscribed = SubscribedTrack(
                        sub_session, INTEROP_NAMESPACE, INTEROP_TRACK,
                        on_object=_on_object)
                    subscribed._quiet = True
                    await subscribed.subscribe(timeout=_SUBSCRIBE_WAIT)
                    try:
                        async with asyncio.timeout(_DATA_DELIVERY_S):
                            await enough.wait()
                    except TimeoutError:
                        pass
                    sub_session.close()
                pub_session.close()
    except Exception as e:
        return _skip_unsupported_publish(TestResult(
            name=name, passed=False,
            duration_ms=(time.monotonic() - t0) * 1000,
            sessions=sessions,
            message=f"Failed: {_format_exc(e)}",
            expected=f"SUBSCRIBE_OK and {_PUBLISHED_OBJECTS} objects",
            received=_format_exc(e)), reply)

    passed = len(received) >= _PUBLISHED_OBJECTS
    return _skip_unsupported_publish(TestResult(
        name=name, passed=passed,
        duration_ms=(time.monotonic() - t0) * 1000,
        sessions=sessions,
        message=(f"{len(received)} objects received from the published track"
                 if passed else
                 f"{len(received)} of {_PUBLISHED_OBJECTS} objects within "
                 f"{_DATA_DELIVERY_S:g}s"),
        expected=f"{_PUBLISHED_OBJECTS} objects",
        received=f"{len(received)} objects"), reply)


# ---------------------------------------------------------------------------
# moq-test-* cases
# ---------------------------------------------------------------------------

# moq-rs-draft-18's and xquic's moq-test-client scenarios: MoQT Test tuple
# fields 1-15 (after "moq-test-00") by case name.
_LARGE_ID = 1 << 40
MOQ_TEST_CASES = {
    "moq-test-subgroup-per-group-eog":
        ("0", "0", "0", "2", "5", "5", "64", "32", "2", "1", "1", "1", "-1", "-1", "0"),
    "moq-test-subgroup-per-group-no-eog":
        ("0", "0", "0", "2", "5", "5", "64", "32", "2", "1", "1", "0", "-1", "-1", "0"),
    "moq-test-subgroup-per-group-nonzero-start":
        ("0", "6", "3", "8", "5", "5", "64", "32", "2", "1", "1", "1", "-1", "-1", "0"),
    "moq-test-subgroup-per-object":
        ("1", "0", "0", "1", "3", "4", "64", "32", "2", "1", "1", "0", "-1", "-1", "0"),
    "moq-test-subgroup-per-object-sparse-ids":
        ("1", "4", "2", "4", "8", "5", "64", "32", "2", "1", "3", "0", "-1", "-1", "0"),
    "moq-test-two-subgroups-eog":
        ("2", "0", "0", "2", "6", "6", "64", "32", "2", "1", "1", "1", "-1", "-1", "0"),
    "moq-test-two-subgroups-no-eog":
        ("2", "0", "0", "2", "6", "6", "64", "32", "2", "1", "1", "0", "-1", "-1", "0"),
    "moq-test-datagram":
        ("3", "0", "0", "2", "4", "5", "64", "32", "20", "1", "1", "0", "-1", "-1", "0"),
    "moq-test-datagram-nonzero-start":
        ("3", "6", "3", "8", "5", "5", "64", "32", "20", "1", "1", "0", "-1", "-1", "0"),
    "moq-test-datagram-sparse-ids":
        ("3", "10", "3", "24", "7", "5", "64", "32", "20", "7", "2", "0", "-1", "-1", "0"),
    "moq-test-datagram-eog":
        ("3", "0", "0", "2", "5", "5", "64", "32", "20", "1", "1", "1", "-1", "-1", "0"),
    "moq-test-extensions":
        ("0", "0", "0", "2", "5", "5", "64", "32", "2", "1", "1", "1", "1", "2", "0"),
    "moq-test-extensions-integer-only":
        ("0", "0", "0", "2", "5", "5", "64", "32", "2", "1", "1", "1", "1", "-1", "0"),
    "moq-test-extensions-variable-only":
        ("0", "0", "0", "2", "5", "5", "64", "32", "2", "1", "1", "1", "-1", "2", "0"),
    # One subgroup stream; the publisher writes the object in fragments.
    "moq-test-object-fragmentation":
        ("0", "0", "0", "0", "0", "5", "96", "96", "2", "1", "1", "0", "-1", "-1", "0"),
    "moq-test-object-large-id":
        ("0", str(_LARGE_ID), str(_LARGE_ID + 5), str(_LARGE_ID + 1),
         str(_LARGE_ID + 9), "5", "64", "32", "2", "1", "2", "0", "-1", "-1", "0"),
    "moq-test-increments":
        ("0", "10", "3", "24", "7", "3", "40", "24", "2", "7", "2", "0", "-1", "-1", "0"),
    "moq-test-forward-zero":
        ("0", "0", "0", "1", "2", "3", "64", "32", "2", "1", "1", "0", "-1", "-1", "0"),
}
# moq-test-object-fragmentation: payload bytes per stream write.
_FRAGMENT_BYTES = 24
_MOQ_TEST_FORWARD_ZERO = "moq-test-forward-zero"
_MOQ_TEST_RENDEZVOUS_MS = 5000
# The subscriber's SUBSCRIBE reaches the relay this long before the PUBLISH.
_MOQ_TEST_HEAD_START_S = 0.2
_MOQ_TEST_PHASE_S = 8.0
# Phase time kept after delivery for the grace period and the closes.
_MOQ_TEST_CLOSE_S = 1.0
# A relay can answer the PUBLISH at Forward State 0 and raise it with
# REQUEST_UPDATE once the subscription links.
_MOQ_TEST_FORWARD_WAIT_S = 1.0
# After PUBLISH_DONE: datagrams can still trail it, and with Forward State 0
# an object arriving here still fails the case.
_MOQ_TEST_GRACE_S = 0.25
# Datagrams are never retransmitted: a datagram case that lost some but not
# all of them runs again, up to this many attempts in all.
_MOQ_TEST_DATAGRAM_ATTEMPTS = 3


def _moq_test_expected(p):
    """What the generator sends for tuple `p`: the data objects and End of
    Group markers as {(group, object)}, and the Stream Count."""
    groups = range(p.start_group, p.last_group + 1, p.g_inc)
    objects = list(range(p.start_object, p.last_object + 1, p.o_inc))
    eog = objects[-1] if p.markers else None
    data = {(g, o) for g in groups for o in objects if o != eog}
    markers = {(g, eog) for g in groups} if p.markers else set()
    if p.fp == 0:
        streams = len(groups)
    elif p.fp == 1:
        streams = len(groups) * len(objects)
    elif p.fp == 2:
        both = p.objects_per_group > 1 and p.o_inc % 2 == 1
        streams = len(groups) * (2 if both else 1)
    else:
        streams = 0
    return data, markers, streams


def _moq_test_subgroup(p, object_id):
    """The subgroup the generator puts an object on; None for datagrams."""
    return {0: 0, 1: object_id, 2: object_id % 2}.get(p.fp)


def _moq_test_extension_ids(p) -> frozenset:
    ids = set()
    if p.int_ext >= 0:
        ids.add(2 * p.int_ext)
    if p.var_ext >= 0:
        ids.add(2 * p.var_ext + 1)
    return frozenset(ids)


class _MoqTestSubscriber(_DataSubscriber):
    """Also records each object's extension IDs and, on a datagram, the End
    of Group type bit. With Forward State 0, PUBLISH_DONE ends delivery."""

    def __init__(self, forward_zero: bool = False):
        super().__init__()
        self.forward_zero = forward_zero

    def _drained(self) -> bool:
        if self.forward_zero:
            return self.done is not None
        return super()._drained()

    def on_object(self, msg, size, ts, group_id, subgroup_id):
        gid = getattr(msg, "group_id", None)
        self.objects.append((
            group_id if gid is None else gid, subgroup_id, msg.object_id,
            getattr(msg, "publisher_priority", None),
            getattr(msg, "status", None), bytes(msg.payload or b""),
            frozenset(getattr(msg, "extensions", None) or ()),
            subgroup_id is None and bool(getattr(msg, "end_of_group", False))))


def _moq_test_problems(p, objects, done, streams_ended, streams_reset,
                       forward_zero) -> list:
    """Deviations from what tuple `p` should deliver; with Forward State 0,
    from no objects and Stream Count 0."""
    data, markers, streams = _moq_test_expected(p)
    if forward_zero:
        data, markers, streams = set(), set(), 0
        if objects:
            return [f"{len(objects)} object(s) delivered with Forward State 0"]
    problems = []
    ext_ids = _moq_test_extension_ids(p)
    seen, seen_eog, last_on = set(), set(), {}
    for gid, sgid, oid, prio, status, payload, exts, dgram_eog in objects:
        loc = f"{gid}.{oid}"
        want = _moq_test_subgroup(p, oid)
        if sgid != want:
            problems.append(f"object {loc} on subgroup {sgid}, expected {want}")
        elif sgid is not None:
            prev = last_on.get((gid, sgid))
            if prev is not None and oid <= prev:
                problems.append(f"object {loc} after {gid}.{prev} on "
                                f"subgroup {sgid}")
            last_on[(gid, sgid)] = oid
        if prio != priority_for(gid):
            problems.append(f"object {loc} priority {prio}, expected "
                            f"{priority_for(gid)}")
        if dgram_eog:
            problems.append(f"datagram {loc} sets the End of Group type bit")
        if status == ObjectStatus.END_OF_GROUP:
            if (gid, oid) not in markers:
                problems.append(f"unexpected End of Group at {loc}")
            seen_eog.add((gid, oid))
            continue
        if not _is_normal(status):
            problems.append(f"object {loc} with status {status}")
            continue
        if (gid, oid) in seen:
            problems.append(f"duplicate object {loc}")
            continue
        seen.add((gid, oid))
        if (gid, oid) not in data:
            problems.append(f"unexpected object {loc}")
            continue
        size = p.size0 if oid == p.start_object else p.size_gt0
        if payload != _DATA_FILL * size:
            more = ".." if len(payload) > 8 else ""
            problems.append(f"object {loc}: {len(payload)}-byte payload "
                            f"{bytes(payload[:8]).hex()}{more}, "
                            f"expected {size} bytes of {_DATA_FILL!r}")
        if exts != ext_ids:
            problems.append(f"object {loc} extensions {sorted(exts)}, "
                            f"expected {sorted(ext_ids)}")
    missing = sorted(data - seen)
    if missing:
        first = ", ".join(f"{g}.{o}" for g, o in missing[:5])
        problems.append(f"missing {len(missing)} object(s): {first}")
    for g, o in sorted(markers - seen_eog):
        problems.append(f"missing End of Group at {g}.{o}")
    if done is None:
        problems.append("no downstream PUBLISH_DONE")
    else:
        if done.status_code != SubscribeDoneCode.TRACK_ENDED:
            problems.append(f"downstream PUBLISH_DONE status "
                            f"{done.status_code}, expected TRACK_ENDED")
        if done.stream_count != streams:
            problems.append(f"downstream Stream Count {done.stream_count}, "
                            f"expected {streams}")
        elif streams_ended < streams:
            problems.append(f"{streams_ended} of {streams} downstream "
                            f"streams ended")
    if streams_reset:
        problems.append(f"{streams_reset} downstream stream(s) reset")
    return problems


async def _send_fragmented(session, alias, p) -> int:
    """One subgroup stream per group; each object goes out in stream
    writes of _FRAGMENT_BYTES payload bytes, the first also carrying the
    object header, `freq_ms` apart. Returns the stream count."""
    streams = 0
    for g in range(p.start_group, p.last_group + 1, p.g_inc):
        sid = await session.open_uni_stream()
        streams += 1
        hdr = session.subgroup_header(
            track_alias=alias, group_id=g, subgroup_id=0,
            publisher_priority=priority_for(g), extensions_present=True)
        await session.stream_write_drain(sid, hdr.serialize().data)
        for oid in range(p.start_object, p.last_object + 1, p.o_inc):
            size = p.size0 if oid == p.start_object else p.size_gt0
            data = hdr.next_object_bytes(payload=_DATA_FILL * size,
                                         object_id=oid)
            cut = len(data) - size + _FRAGMENT_BYTES
            pieces = [data[:cut]] + [data[i:i + _FRAGMENT_BYTES] for i in
                                     range(cut, len(data), _FRAGMENT_BYTES)]
            for piece in pieces:
                await session.stream_write_drain(sid, piece)
                await asyncio.sleep(p.freq_ms / 1000)
        session.stream_fin(sid)
    return streams


# Cases whose publisher writes differently from the tuple's generator.
_MOQ_TEST_SENDER_FOR = {"moq-test-object-fragmentation": _send_fragmented}


class _MoqTestTrack(PublishedTrack):
    """PUBLISHes one MoQT Test track. The tuple's objects go out once
    `ready` is set, unless the Forward State stays 0."""

    def __init__(self, session, namespace: str, track_name: str, params,
                 sender=None):
        super().__init__(session, namespace=namespace, trackname=track_name)
        self._quiet = True
        self._stats_header_printed = True
        self.params = params
        self.sender = sender or _MOQ_TEST_SENDERS[params.fp]
        self.ready = asyncio.Event()
        self.sent = asyncio.Event()
        self.forwarded = None
        self.error: Optional[BaseException] = None

    async def generate(self, session, track_alias: int):
        await self.ready.wait()
        # The PUBLISH reply's Forward State applies first.
        await asyncio.sleep(0)
        sub = self._sub_for(session)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _MOQ_TEST_FORWARD_WAIT_S
        while not sub.forward and loop.time() < deadline:
            await asyncio.sleep(0.01)
        self.forwarded = bool(sub.forward)
        try:
            if self.forwarded:
                sub.stream_count = await self.sender(
                    session, track_alias, self.params)
        except (Exception, MOQTStreamStopped) as e:
            self.error = e
        finally:
            self.sent.set()


def _retrieved(task: asyncio.Future) -> None:
    if not task.cancelled():
        task.exception()


def _subscribe_refusal(task) -> Optional[str]:
    """The relay's refusal of the SUBSCRIBE `task` sent, if it ended so;
    not a failure from our own session close."""
    if task is None or not task.done() or task.cancelled():
        return None
    e = task.exception()
    if not isinstance(e, MOQTRequestError) or e.response is None:
        return None
    return f"SUBSCRIBE refused: code={e.error_code} {e.reason}"


async def _run_moq_test(name: str, host: str, port: int, path: str,
                        use_quic: bool, tls_disable_verify: bool, debug: bool,
                        supported_drafts=None) -> TestResult:
    """One attempt, or up to _MOQ_TEST_DATAGRAM_ATTEMPTS while a datagram
    case only loses datagrams; the message names each earlier loss."""
    t0 = time.monotonic()
    losses: list[str] = []
    for attempt in range(1, _MOQ_TEST_DATAGRAM_ATTEMPTS + 1):
        r, lost = await _moq_test_attempt(name, host, port, path, use_quic,
                                          tls_disable_verify, debug,
                                          supported_drafts)
        if not lost or attempt == _MOQ_TEST_DATAGRAM_ATTEMPTS:
            break
        losses.append(f"attempt {attempt}: {', '.join(lost)}")
    if not losses:
        return r
    earlier = "; ".join(losses)
    if lost:
        message = (f"{r.message}; datagrams lost on all {attempt} attempts "
                   f"({earlier})")
    else:
        message = (f"{r.message} (attempt {attempt} of "
                   f"{_MOQ_TEST_DATAGRAM_ATTEMPTS}; datagrams lost on "
                   f"{earlier})")
    return replace(r, message=message,
                   duration_ms=(time.monotonic() - t0) * 1000)


async def _moq_test_attempt(name: str, host: str, port: int, path: str,
                            use_quic: bool, tls_disable_verify: bool,
                            debug: bool, supported_drafts
                            ) -> tuple[TestResult, list]:
    """Subscriber first: SUBSCRIBE with RENDEZVOUS_TIMEOUT to the tuple
    under the routing prefix ("moq-test", name, run id), then a second
    session PUBLISHes the same track and sends the tuple's objects; the
    subscriber checks what the relay delivers. Both sessions are set up
    before the SUBSCRIBE, so a slow handshake does not spend the
    rendezvous wait. Also returns the problems when they are only some
    lost datagrams, else []."""
    t0 = time.monotonic()
    loop = asyncio.get_running_loop()
    sessions = {}
    fields = ("moq-test-00", *MOQ_TEST_CASES[name])
    params = parse_moq_test(fields)
    forward_zero = name == _MOQ_TEST_FORWARD_ZERO
    namespace = "/".join((*_NS_PREFIX, "moq-test", name, _run_id(), *fields))
    track_name = f"moq-test-{secrets.token_hex(8)}"
    sub = _MoqTestSubscriber(forward_zero)
    pub_track = reply = subscribing = None
    sub_client = _make_client(host, port, path, use_quic, tls_disable_verify,
                              debug, supported_drafts=supported_drafts)
    pub_client = _make_client(host, port, path, use_quic, tls_disable_verify,
                              debug, supported_drafts=supported_drafts)

    def result(passed: bool, message: str, lost=(),
               **kw) -> tuple[TestResult, list]:
        return _skip_unsupported_publish(TestResult(
            name=name, passed=passed,
            duration_ms=(time.monotonic() - t0) * 1000,
            sessions=sessions, message=message, **kw), reply), list(lost)

    step = "subscriber SETUP"
    phase_end = loop.time() + _MOQ_TEST_PHASE_S
    try:
        async with asyncio.timeout_at(phase_end):
            async with sub_client.connect() as sub_session:
                await sub_session.client_session_init()
                sessions["subscriber"] = _session_meta(sub_session)
                draft = sub_session.negotiated_draft
                if draft < 18:
                    sub_session.close()
                    return result(True, "", skipped=True,
                                  skip_reason=f"RENDEZVOUS_TIMEOUT is "
                                              f"draft-18; negotiated "
                                              f"draft-{draft}")
                step = "publisher SETUP"
                async with pub_client.connect() as pub_session:
                    await pub_session.client_session_init()
                    sessions["publisher"] = _session_meta(pub_session)
                    step = "SUBSCRIBE"
                    track = SubscribedTrack(sub_session, namespace,
                                            track_name,
                                            on_object=sub.on_object,
                                            on_done=sub.on_done)
                    track._quiet = True
                    # None omits FORWARD and the filter on the wire.
                    omit: dict[str, Any] = {
                        "forward": 0 if forward_zero else None,
                        "filter_type": None}
                    subscribing = asyncio.ensure_future(track.subscribe(
                        parameters={
                            _RENDEZVOUS_TIMEOUT: _MOQ_TEST_RENDEZVOUS_MS},
                        **omit))
                    subscribing.add_done_callback(_retrieved)
                    await asyncio.wait({subscribing},
                                       timeout=_MOQ_TEST_HEAD_START_S)
                    if subscribing.done():
                        subscribing.result()

                    step = "PUBLISH"
                    pub_track = _MoqTestTrack(
                        pub_session, namespace, track_name, params,
                        sender=_MOQ_TEST_SENDER_FOR.get(name))
                    await pub_track.publish(publish_track=True, forward=1)
                    request_id = pub_track.request_id
                    if request_id is None:
                        return result(False, "PUBLISH not sent")
                    reply = _publish_reply(pub_session, request_id, pub_track)
                    msg = await reply
                    if _MOQTSessionMixin._is_error_response(msg):
                        return result(False, f"PUBLISH refused: code="
                                             f"{msg.error_code:#x} "
                                             f"{getattr(msg, 'reason', '')}")
                    step = "SUBSCRIBE_OK"
                    await subscribing
                    sub_session.register_stream_end_handler(
                        track.track_alias, sub.on_stream_end)

                    step = "object delivery"
                    pub_track.ready.set()
                    await pub_track.sent.wait()
                    pub_track._send_publish_done(pub_session)
                    await sub.drain(phase_end - _MOQ_TEST_CLOSE_S)
                    if forward_zero or params.fp == 3:
                        await asyncio.sleep(_MOQ_TEST_GRACE_S)
                    sub_session.close()
                pub_session.close()
    except TimeoutError:
        timed_out = f"timed out waiting for {step}"
        refusal = _subscribe_refusal(subscribing)
        return result(False, f"{refusal}; {timed_out}" if refusal
                      else timed_out)
    except MOQTRequestError as e:
        return result(False, _refused(step, e))
    except Exception as e:
        return result(False, f"{step} failed: {_format_exc(e)}")
    finally:
        if pub_track is not None:
            pub_track.ready.set()

    problems = _moq_test_problems(params, sub.objects, sub.done,
                                  sub.streams_ended, sub.streams_reset,
                                  forward_zero)
    if pub_track.error is not None:
        problems.insert(0, f"publisher: {_format_exc(pub_track.error)}")
    elif pub_track.forwarded is False and not forward_zero:
        problems.insert(0, "relay left the PUBLISH at Forward State 0")
    data, markers, streams = _moq_test_expected(params)
    received = sum(1 for o in sub.objects if _is_normal(o[4]))
    eogs = sum(1 for o in sub.objects if o[4] == ObjectStatus.END_OF_GROUP)
    count = "none" if sub.done is None else sub.done.stream_count
    if forward_zero:
        summary = (f"{received} objects with Forward State 0; "
                   f"Stream Count {count}")
        if pub_track.forwarded:
            summary += "; relay took the PUBLISH at Forward State 1"
    else:
        summary = (f"objects {received}/{len(data)}, End of Group "
                   f"{eogs}/{len(markers)}, Stream Count {count}/{streams}")
    if problems:
        lost = problems if params.fp == 3 and sub.objects and all(
            x.startswith("missing ") for x in problems) else ()
        return result(False, f"{problems[0]} ({len(problems)} problem(s)); "
                             f"{summary}", lost=lost)
    return result(True, summary)


def _moq_test_case(name: str):
    async def case(host, port, path, use_quic, tls_disable_verify, debug,
                   supported_drafts=None, compat=frozenset()) -> TestResult:
        return await _run_moq_test(name, host, port, path, use_quic,
                                   tls_disable_verify, debug,
                                   supported_drafts=supported_drafts)
    case.__name__ = "test_" + name.replace("-", "_")
    case.__doc__ = f"{name}: MoQT Test tuple {'/'.join(MOQ_TEST_CASES[name])}"
    return case


# ---------------------------------------------------------------------------
# Track and namespace lifecycle
# ---------------------------------------------------------------------------

# publish-namespace-done-track: one 1-byte object on one subgroup stream.
_DONE_TRACK_CASE = ("moq-test-00", "0", "0", "0", "0", "0", "1", "1", "1",
                    "0", "1", "1", "0", "-1", "-1", "0")
# How long the observer waits, once the publisher has closed, for a
# PUBLISH_DONE not yet seen.
_DONE_TRAIL_S = 1.0


def _namespace_options(draft: int) -> int:
    """Subscribe Options asking for NAMESPACE messages: d16 needs them;
    later drafts send NAMESPACE only."""
    return _SUBSCRIBE_OPTIONS_NAMESPACE if draft == 16 else 0


async def test_publish_namespace_done_track(host, port, path, use_quic,
                                            tls_disable_verify, debug,
                                            supported_drafts=None,
                                            compat=frozenset(),
                                            timeout=15.0) -> TestResult:
    """publish-namespace-done-track: a publisher PUBLISHes a track in its
    announced namespace, delivers one object, ends the track with
    PUBLISH_DONE and its Stream Count, then withdraws the namespace. An
    independent observer subscribed to the namespace and the track sees
    NAMESPACE, the object and PUBLISH_DONE, then NAMESPACE_DONE."""
    name = "publish-namespace-done-track"
    t0 = time.monotonic()
    loop = asyncio.get_running_loop()
    sessions = {}
    namespace = "/".join((*_NS_PREFIX, "moq-test", name, _run_id()))
    params = parse_moq_test(_DONE_TRACK_CASE)
    sub = _MoqTestSubscriber()
    events = []
    changed = asyncio.Event()
    pub_track = reply = None

    def _event(kind):
        events.append(kind)
        changed.set()

    def _record(kind):
        async def handler(session, msg):
            suffix = tuple(_as_bytes(f) for f in msg.namespace_suffix)
            _event(kind if not suffix else f"{kind} {suffix}")
        return handler

    def _on_done(msg):
        sub.on_done(msg)
        _event("PUBLISH_DONE")

    async def _until(kind, wait=_LIFECYCLE_STEP_S) -> bool:
        try:
            async with asyncio.timeout(wait):
                while kind not in events:
                    changed.clear()
                    await changed.wait()
            return True
        except TimeoutError:
            return False

    def result(passed, message, **kw):
        return _skip_unsupported_publish(TestResult(
            name=name, passed=passed,
            duration_ms=(time.monotonic() - t0) * 1000,
            sessions=sessions, message=message, **kw), reply)

    obs_client = _make_client(host, port, path, use_quic, tls_disable_verify,
                              debug, supported_drafts=supported_drafts)
    pub_client = _make_client(host, port, path, use_quic, tls_disable_verify,
                              debug, supported_drafts=supported_drafts)
    step = "observer SETUP"
    try:
        async with asyncio.timeout(timeout):
            async with obs_client.connect() as obs:
                await obs.client_session_init()
                sessions["observer"] = _session_meta(obs)
                draft = obs.negotiated_draft
                obs.register_handler(D16MessageType.NAMESPACE,
                                     _record("NAMESPACE"))
                obs.register_handler(D16MessageType.NAMESPACE_DONE,
                                     _record("NAMESPACE_DONE"))
                step = "publisher SETUP"
                async with pub_client.connect() as pub:
                    await pub.client_session_init()
                    sessions["publisher"] = _session_meta(pub)
                    step = "PUBLISH_NAMESPACE"
                    announced = await pub.publish_namespace(
                        namespace=namespace, parameters=_PUB_NS_PARAMS,
                        wait_response=True)
                    step = "SUBSCRIBE_NAMESPACE"
                    await obs.subscribe_namespace(
                        namespace, subscribe_options=_namespace_options(draft),
                        wait_response=True)
                    if not await _until("NAMESPACE"):
                        return result(False, f"no NAMESPACE within "
                                             f"{_LIFECYCLE_STEP_S:g}s")
                    step = "PUBLISH"
                    pub_track = _MoqTestTrack(pub, namespace, "test-track",
                                              params)
                    await pub_track.publish(publish_track=True, forward=1)
                    reply = _publish_reply(pub, pub_track.request_id,
                                           pub_track)
                    msg = await reply
                    if _MOQTSessionMixin._is_error_response(msg):
                        return result(False, f"PUBLISH refused: code="
                                             f"{msg.error_code:#x} "
                                             f"{getattr(msg, 'reason', '')}")
                    step = "SUBSCRIBE"
                    track = SubscribedTrack(obs, namespace, "test-track",
                                            on_object=sub.on_object,
                                            on_done=_on_done)
                    track._quiet = True
                    await track.subscribe(timeout=_SUBSCRIBE_WAIT)
                    obs.register_stream_end_handler(track.track_alias,
                                                    sub.on_stream_end)
                    step = "object delivery"
                    pub_track.ready.set()
                    await pub_track.sent.wait()
                    pub_track._send_publish_done(pub)
                    await sub.drain(loop.time() + _DATA_DELIVERY_S)
                    step = "NAMESPACE_DONE"
                    pub.publish_namespace_done(
                        namespace=namespace, request_id=announced.request_id)
                    await _until("NAMESPACE_DONE")
                    pub.close()
                # A relay may send it when the publisher's session ends:
                # reported out of order, not missing.
                await _until("PUBLISH_DONE", _DONE_TRAIL_S)
                obs.close()
    except TimeoutError:
        return result(False, f"timed out waiting for {step}")
    except MOQTRequestError as e:
        return result(False, _refused(step, e))
    except Exception as e:
        return result(False, f"{step} failed: {_format_exc(e)}")
    finally:
        if pub_track is not None:
            pub_track.ready.set()

    problems = _moq_test_problems(params, sub.objects, sub.done,
                                  sub.streams_ended, sub.streams_reset, False)
    if pub_track.error is not None:
        problems.insert(0, f"publisher: {_format_exc(pub_track.error)}")
    elif pub_track.forwarded is False:
        problems.insert(0, "relay left the PUBLISH at Forward State 0")
    want = ["NAMESPACE", "PUBLISH_DONE", "NAMESPACE_DONE"]
    firsts = [events.index(k) if k in events else -1 for k in want]
    extra = [e for e in events if e not in want]
    if extra:
        problems.append(f"observer saw {extra[0]}")
    elif -1 in firsts or firsts != sorted(firsts):
        problems.append(f"observer saw {', '.join(events) or 'nothing'}, "
                        f"expected {', '.join(want)} in that order")
    received = sum(1 for o in sub.objects if _is_normal(o[4]))
    count = "none" if sub.done is None else sub.done.stream_count
    summary = (f"objects {received}/1, Stream Count {count}/1; observer saw "
               f"{', '.join(events) or 'nothing'}")
    if problems:
        return result(False, f"{problems[0]} ({len(problems)} problem(s)); "
                             f"{summary}",
                      expected=", ".join(want),
                      received=", ".join(events) or "nothing")
    return result(True, summary)


_CANCEL_AFTER = 2
# How long the cancelled subscriber keeps listening.
_CANCEL_SETTLE_S = 1.0
# Allowance beyond one RTT for objects the relay sent before the cancel
# reached it.
_CANCEL_INFLIGHT_S = 0.1


async def test_subscribe_cancel_live(host, port, path, use_quic,
                                     tls_disable_verify, debug,
                                     supported_drafts=None,
                                     compat=frozenset(),
                                     timeout=15.0) -> TestResult:
    """subscribe-cancel-live: a subscriber to a live track (an object
    every 20 ms) cancels after two objects; no object the relay sends
    after the cancel reaches it."""
    name = "subscribe-cancel-live"
    t0 = time.monotonic()
    loop = asyncio.get_running_loop()
    sessions = {}
    namespace = "/".join((*_NS_PREFIX, "moq-test", name, _run_id()))
    before, after = [], []
    cancelled = asyncio.Event()
    cancel_at = None
    live = None
    window = _CANCEL_INFLIGHT_S

    def on_object(msg, _size, _recv, group_id=None, *_):
        nonlocal cancel_at
        loc = (getattr(msg, "group_id", group_id), msg.object_id)
        if cancel_at is not None:
            after.append((*loc, loop.time() - cancel_at))
            return
        before.append(loc)
        if len(before) == _CANCEL_AFTER:
            cancel_at = loop.time()
            if live is not None:
                live.unsubscribe()
            cancelled.set()

    def result(passed, message, **kw):
        return TestResult(name=name, passed=passed,
                          duration_ms=(time.monotonic() - t0) * 1000,
                          sessions=sessions, message=message, **kw)

    pub_client = _make_client(host, port, path, use_quic, tls_disable_verify,
                              debug, supported_drafts=supported_drafts)
    sub_client = _make_client(host, port, path, use_quic, tls_disable_verify,
                              debug, supported_drafts=supported_drafts)
    step = "publisher SETUP"
    try:
        async with asyncio.timeout(timeout):
            async with pub_client.connect() as pub:
                await pub.client_session_init()
                sessions["publisher"] = _session_meta(pub)
                step = "PUBLISH_NAMESPACE"
                track = PublishedTrack(pub, namespace=namespace,
                                       trackname="track", object_size=64,
                                       group_size=6, rate=50)
                track._quiet = True
                track._stats_header_printed = True
                await track.publish(announce_namespace=True,
                                    publish_track=False)
                step = "subscriber SETUP"
                async with sub_client.connect() as sub:
                    await sub.client_session_init()
                    sessions["subscriber"] = _session_meta(sub)
                    step = "SUBSCRIBE"
                    live = SubscribedTrack(sub, namespace, "track",
                                           on_object=on_object)
                    live._quiet = True
                    await live.subscribe(timeout=_SUBSCRIBE_WAIT)
                    step = f"{_CANCEL_AFTER} objects"
                    async with asyncio.timeout(_DATA_DELIVERY_S):
                        await cancelled.wait()
                    rtt_us = sub.handshake_info.get("rtt_us") or 0
                    window += rtt_us / 1e6
                    await asyncio.sleep(_CANCEL_SETTLE_S)
                    sub.close()
                pub.close()
    except TimeoutError:
        return result(False, f"timed out waiting for {step}",
                      expected=f"{_CANCEL_AFTER} objects, then none",
                      received=f"{len(before)} objects")
    except MOQTRequestError as e:
        return result(False, _refused(step, e))
    except Exception as e:
        return result(False, f"{step} failed: {_format_exc(e)}")

    late = [a for a in after if a[2] > window]
    flight = len(after) - len(late)
    summary = (f"{len(before)} objects before the cancel, {len(late)} after "
               f"it, {flight} in flight within {window * 1000:.0f} ms")
    if late:
        g, o, at = late[0]
        return result(False, f"object {g}.{o} arrived {at * 1000:.0f} ms "
                             f"after the cancel; {summary}",
                      expected="no object after the cancel",
                      received=f"{len(late)} objects")
    return result(True, summary)


PUBLISH_NAMESPACE_RETENTION_REVISION = 1
_RETENTION_S = 8.0
_RETENTION_NAMES = (b"shared", b"sync")


class _NamespaceLog:
    """One namespace subscriber's NAMESPACE / NAMESPACE_DONE, checked as
    they arrive: each suffix one of _RETENTION_NAMES, a removal only of a
    present name and only once `removable` holds it, no offer of a name in
    `withdrawn`. A repeated NAMESPACE is allowed."""

    def __init__(self, role: str, withdrawn=()):
        self.role = role
        self.present: set = set()
        self.seen: list = []
        self.removable: set = set()
        self.withdrawn = frozenset(withdrawn)
        self.problems: list = []
        self._changed = asyncio.Event()

    def handler(self, available: bool):
        async def on_message(session, msg):
            suffix = tuple(_as_bytes(f) for f in msg.namespace_suffix)
            self.record(suffix, available)
        return on_message

    def record(self, suffix: tuple, available: bool) -> None:
        kind = "NAMESPACE" if available else "NAMESPACE_DONE"
        label = "/".join(f.decode(errors="replace") for f in suffix)
        self.seen.append(f"{kind} {label}")
        self._changed.set()
        if len(suffix) != 1 or suffix[0] not in _RETENTION_NAMES:
            self.problems.append(f"{self.role}: {kind} for unexpected "
                                 f"suffix {suffix}")
            return
        name = suffix[0]
        if available and name in self.withdrawn:
            self.problems.append(f"{self.role}: {kind} {label} after its "
                                 f"withdrawal")
        if not available and name not in self.present:
            self.problems.append(f"{self.role}: {kind} {label} while absent")
        elif not available and name not in self.removable:
            self.problems.append(f"{self.role}: premature {kind} {label}")
        if available:
            self.present.add(name)
        else:
            self.present.discard(name)

    async def until(self, kind: str, name: bytes) -> bool:
        want = f"{kind} {name.decode()}"
        try:
            async with asyncio.timeout(_LIFECYCLE_STEP_S):
                while want not in self.seen:
                    self._changed.clear()
                    await self._changed.wait()
            return True
        except TimeoutError:
            return False


async def test_publish_namespace_multi_publisher_retention(
        host, port, path, use_quic, tls_disable_verify, debug,
        supported_drafts=None, compat=frozenset()) -> TestResult:
    """publish-namespace-multi-publisher-retention: two publishers
    announce one namespace; once the second withdraws, the relay still
    offers it to new namespace subscribers, and withdraws it from all of
    them only when the first leaves.

    A relay that keeps one publisher per namespace (§7.3: it refuses the
    second, or cancels the first) gets a SKIP, unless a subscriber saw
    the namespace withdrawn while its publisher still held it."""
    name = "publish-namespace-multi-publisher-retention"
    t0 = time.monotonic()
    sessions = {}
    prefix = "/".join((*_NS_PREFIX, "moq-test", name, _run_id()))
    shared, sync = (f"{prefix}/{n.decode()}" for n in _RETENTION_NAMES)
    logs = {}
    opened = {}
    displaced = []      # the relay cancelled publisher_1's PUBLISH_NAMESPACE
    refused = None      # the relay's refusal of publisher_2's shared
    withdrawing = False

    def on_cancel(request_id):
        # Our own withdrawal can end the stream too.
        if not withdrawing:
            displaced.append(request_id)

    def result(passed, message, **kw):
        return TestResult(
            name=name, passed=passed,
            duration_ms=(time.monotonic() - t0) * 1000, sessions=sessions,
            spec_revision=PUBLISH_NAMESPACE_RETENTION_REVISION,
            message=message, **kw)

    def problems():
        found = [p for log in logs.values() for p in log.problems]
        if displaced:
            found = [p for p in found
                     if not p.endswith("premature NAMESPACE_DONE shared")]
        return found

    def seen():
        return "; ".join(f"{r}: {', '.join(log.seen) or 'nothing'}"
                         for r, log in logs.items())

    def one_publisher():
        """The SKIP for a relay that kept one publisher of shared."""
        if displaced:
            why = "cancelled publisher_1's PUBLISH_NAMESPACE"
        elif refused is not None:
            why = (f"refused publisher_2: code={refused.error_code} "
                   f"{refused.reason}")
        else:
            return None
        return result(True, f"relay {why}; {seen()}", skipped=True,
                      skip_reason="relay keeps one publisher per namespace "
                                  "(d22 §7.3)")

    def failed(message, retention=False):
        """retention: a failure that cancelling publisher_1 explains."""
        found = problems()
        if retention and displaced and not found:
            return one_publisher()
        return result(False, f"{found[0]}; {message}" if found else message,
                      expected="shared retained until publisher_1 withdraws",
                      received=seen())

    stack = contextlib.AsyncExitStack()
    step = "observer SETUP"
    try:
        async with asyncio.timeout(_RETENTION_S):

            async def connect(role):
                nonlocal step
                step = f"{role} SETUP"
                client = _make_client(host, port, path, use_quic,
                                      tls_disable_verify, debug,
                                      supported_drafts=supported_drafts)
                session = await stack.enter_async_context(client.connect())
                await session.client_session_init()
                sessions[role] = _session_meta(session)
                opened[role] = session
                return session

            async def watch(role, withdrawn=()):
                """A SUBSCRIBE_NAMESPACE for the run prefix."""
                nonlocal step
                session = await connect(role)
                step = f"{role} SUBSCRIBE_NAMESPACE"
                draft = session.negotiated_draft
                log = logs[role] = _NamespaceLog(role, withdrawn)
                session.register_handler(D16MessageType.NAMESPACE,
                                         log.handler(True))
                session.register_handler(D16MessageType.NAMESPACE_DONE,
                                         log.handler(False))
                await session.subscribe_namespace(
                    prefix, subscribe_options=_namespace_options(draft),
                    wait_response=True)
                return log

            async def until(log, kind, name):
                nonlocal step
                step = f"{log.role} waiting for {kind} {name.decode()}"
                return await log.until(kind, name)

            watched = await watch("observer")

            first = await connect("publisher_1")
            step = "publisher_1 PUBLISH_NAMESPACE"
            first_ok = await first.publish_namespace(
                namespace=shared, parameters=_PUB_NS_PARAMS,
                wait_response=True)
            first.register_request_cancel_handler(first_ok.request_id,
                                                  on_cancel)
            if not await until(watched, "NAMESPACE", b"shared"):
                return failed("observer: no NAMESPACE shared from "
                              "publisher_1")

            second = await connect("publisher_2")
            step = "publisher_2 PUBLISH_NAMESPACE"
            try:
                shared_ok = await second.publish_namespace(
                    namespace=shared, parameters=_PUB_NS_PARAMS,
                    wait_response=True)
            except MOQTRequestError as e:
                _check_reply(e)
                refused, shared_ok = e, None
            sync_ok = await second.publish_namespace(
                namespace=sync, parameters=_PUB_NS_PARAMS, wait_response=True)
            if not await until(watched, "NAMESPACE", b"sync"):
                return failed("observer: no NAMESPACE sync from "
                              "publisher_2")

            step = "publisher_2 withdrawal"
            watched.removable.add(b"sync")
            if displaced:
                watched.removable.add(b"shared")
            for ns, ok in ((shared, shared_ok), (sync, sync_ok)):
                if ok is not None:
                    second.publish_namespace_done(
                        namespace=second._make_namespace_tuple(ns),
                        request_id=ok.request_id)
            if not await until(watched, "NAMESPACE_DONE", b"sync"):
                return failed("observer: no NAMESPACE_DONE sync after "
                              "publisher_2 withdrew")
            if displaced:
                return failed("relay cancelled publisher_1's "
                              "PUBLISH_NAMESPACE", retention=True)

            late = [await watch(role, withdrawn=(b"sync",))
                    for role in ("subscriber_1", "subscriber_2")]
            for log in late:
                if not await until(log, "NAMESPACE", b"shared"):
                    return failed(f"{log.role}: no NAMESPACE shared "
                                  f"retained from publisher_1",
                                  retention=True)
            if b"shared" not in watched.present:
                return failed("observer: shared gone before publisher_1 "
                              "withdrew", retention=True)

            step = "publisher_1 withdrawal"
            withdrawing = True
            for log in logs.values():
                log.removable.add(b"shared")
            first.publish_namespace_done(
                namespace=first._make_namespace_tuple(shared),
                request_id=first_ok.request_id)
            for log in logs.values():
                if not await until(log, "NAMESPACE_DONE", b"shared"):
                    return failed(f"{log.role}: no NAMESPACE_DONE shared "
                                  f"after publisher_1 withdrew")
            ended = [r for r, s in opened.items()
                     if s._moqt_session_closed.done()]
            for session in opened.values():
                session.close()
    except TimeoutError:
        return failed(f"timed out at {step} (limit {_RETENTION_S:g}s)")
    except MOQTRequestError as e:
        return failed(_refused(step, e))
    except Exception as e:
        return failed(f"{step} failed: {_format_exc(e)}")
    finally:
        # After the verdict: closing publisher_1 withdraws shared.
        await stack.aclose()

    if ended:
        return failed(f"session(s) ended early: {', '.join(ended)}")
    found = problems()
    if found:
        return failed(f"{len(found)} problem(s)")
    skip = one_publisher()
    if skip is not None:
        return skip
    return result(True, "shared retained after publisher_2 withdrew; both "
                        "late subscribers saw it, and all three saw its "
                        "NAMESPACE_DONE when publisher_1 withdrew")


# ---------------------------------------------------------------------------
# MPEG-TS media scenarios (docs/tests/media/ts-*.md)
# ---------------------------------------------------------------------------
# One process publishes the runner's fixture through the relay as MSF
# mpeg2ts (unmodified carriage, msfts.TsPackager), paced to its PCR, and
# subscribes to it with MsftsTrackSubscriber; check-ts.py grades what
# arrived. Without check-ts.py, TSDuck or ffprobe the checks this client
# can make run, and a scenario that passes them is reported SKIP.

TS_REVISION = 1
# test id -> (fixture, check-ts.py flags)
TS_SCENARIOS = {
    "ts-carriage-integrity": ("fixture.ts", ()),
    "ts-late-subscriber": ("fixture.ts", ("--late-join",)),
    "ts-clock-step": ("fixture-step.ts", ("--expect-step",)),
    "ts-multi-program": ("fixture-mpts.ts", ("--programs", "3")),
    "ts-publisher-restart": ("fixture.ts", ("--restart-at", "8")),
}
TS_TESTS = list(TS_SCENARIOS)
TS_PACKAGING = "msf-mpeg2ts"
# Drafts tried in turn until the publisher's SETUP completes; --draft or
# DRAFT replaces them.
TS_DRAFTS = (22, 18)
_TS_DRAFTS: Any = None
_TS_MSF_VERSION: Any = None
_TS_SETUP_S = 5.0
_TS_END_S = 10.0          # delivery deadline after the fixture's end
_TS_QUIET_S = 0.5         # streams drain this long after the track ends
_TS_JOIN_S = 8.5
_TS_RESTART_AT_S = 8.0
_TS_REDIAL_S = 9.0
_TS_RESTART_DEADLINE_S = 40.0
_TS_RECOVERY_S = 5.0
_TS_RETRY_S = 0.2         # between a refused or ended subscription and the next
# Seconds of the fixture the catalog's PSI and mux rate are read from.
_TS_PROBE_S = 3.0
_TS_NULL_PID = 0x1FFF
_TS_CHECK_TIMEOUT_S = 120.0


def _ts_pid(p) -> int:
    return ((p[1] & 0x1F) << 8) | p[2]


def _ts_packets(data) -> list:
    return [bytes(data[i:i + 188]) for i in range(0, len(data) - 187, 188)]


class _TsPublisher:
    """The publisher role: the fixture's catalog and mpeg2ts track under
    one announced namespace. Group IDs are the packager's plus
    `group_base`; objects before the relay subscribes are dropped, as a
    live source's are."""

    def __init__(self, session, namespace: str, timeline,
                 group_base: int = 0):
        probe = msfts.TsPackager()
        probe.feed(timeline.data[:timeline.index_at(_TS_PROBE_S) * 188], 0)
        if not probe.ready:
            raise ValueError("no PAT and PMT in the fixture's first "
                             f"{_TS_PROBE_S:g} s")
        self.name = ("mux" if probe.mode == msfts.MODE_UNMODIFIED_MULTIPLEX
                     else f"program-{probe.programs[0][0]}")
        entry = probe.catalog_track(self.name)
        self.catalog = Catalog(
            version=_TS_MSF_VERSION or MSF_VERSION,
            generatedAt=int(time.time() * 1000), tracks=[entry],
            initDataList=[InitData.from_bytes(entry.initRef,
                                              probe.init_data)])
        self.catalog_bytes = self.catalog.to_json().encode()
        self.session = session
        self.timeline = timeline
        self.group_base = group_base
        self.packager = msfts.TsPackager()
        self.track = msfts.MsftsTrackPublisher(session, namespace, self.name)
        self.media = MediaPublisher(session, namespace, self.catalog)
        # Above any catalog group a relay holds from an earlier publisher.
        self.media.catalog_track.next_group = int(time.time() * 1000)
        self.media.add_track(self.track)
        self.objects_sent = 0
        self.objects_dropped = 0

    @property
    def group(self) -> Optional[int]:
        """The highest Group ID opened, sent or not."""
        g = self.packager.group_id
        return None if g < 0 else self.group_base + g

    async def start(self) -> None:
        await self.media.start(announce_namespace=True, publish_track=False)

    async def feed(self, t0: float, start: int = 0,
                   until_s: Optional[float] = None) -> None:
        """Send packets `start` on from fixture time T0 = `t0`; up to
        `until_s` and stop, else to the end and end the track."""
        packager = self.packager
        async for chunk in paced(self.timeline, t0, start=start,
                                 until_s=until_s):
            now = int(time.time() * 1_000_000)
            due = packager.flush_due()
            objs = packager.flush(now) if due is not None and now >= due else []
            objs += packager.feed(chunk, now)
            for o in objs:
                await self._send(o)
        if until_s is not None:
            return
        for o in packager.close():
            await self._send(o)
        await self.track.finish()
        await self.media.catalog_track.finish()

    async def _send(self, o) -> None:
        if self.track.demand[0] == 0:
            self.objects_dropped += 1
            return
        await self.track.send_frame(
            o.payload, key_frame=o.key,
            group_id=self.group_base + o.group if o.key else None)
        self.objects_sent += 1


class _TsReceiver:
    """The subscriber role: the catalog object as received, and the TS
    track reassembled as check-ts.py reads it: `data` the payloads in
    Group and Object order (MsftsTrackSubscriber's), `log` one
    (group, object, bytes added) per object in arrival order."""

    def __init__(self, session, namespace: str):
        self.session = session
        self.namespace = namespace
        self.catalog_bytes: Optional[bytes] = None
        self._catalog_seen = asyncio.Event()
        self.data = bytearray()
        self.log: list = []
        self.sub = None
        self._recorded = None
        self.subscriptions: list = []
        self.first_rx: dict = {}      # group -> loop time of its first object
        self.last_rx = 0.0
        self.changed = asyncio.Event()

    async def take_catalog(self) -> Catalog:
        def on_object(msg, size, ts, group_id, subgroup_id):
            if (self.catalog_bytes is None
                    and _is_normal(getattr(msg, "status", None))):
                self.catalog_bytes = bytes(msg.payload)
                self._catalog_seen.set()
        track = SubscribedTrack(self.session, self.namespace,
                                CATALOG_TRACK_NAME, on_object=on_object)
        await track.subscribe(forward=None, group_order=GroupOrder.ASCENDING,
                              filter_type=None)
        await asyncio.wait_for(self._catalog_seen.wait(), _TS_SETUP_S)
        return Catalog.from_json(self.catalog_bytes.decode())

    async def subscribe(self, name: str) -> None:
        """SUBSCRIBE the TS track with the common subscription stimulus."""
        sub = msfts.MsftsTrackSubscriber(
            self.session, self.namespace, name, on_frame=self._frame,
            on_arrival=self._arrival)
        self.sub = sub
        sub.on_end = self.changed.set
        await sub.subscribe(forward=None, group_order=GroupOrder.ASCENDING,
                            filter_type=None)

    @property
    def ended(self) -> bool:
        sub = self.sub
        return sub is not None and (sub.ended or sub.end is not None)

    def end_text(self) -> str:
        """How the current subscription ended (TAP track_end)."""
        sub = self.sub
        if sub is None:
            return "not subscribed"
        end = sub.end
        if end is not None and end.completed:
            return "finished"
        if end is not None:
            text = f"{end.kind.value} code {end.code}"
            return f"{text}: {end.reason}" if end.reason else text
        if sub.ended:
            return "finished"
        return "not ended by the deadline"

    def record_end(self) -> None:
        """Note how the current subscription ended, once."""
        if self.sub is not None and self.sub is not self._recorded:
            self._recorded = self.sub
            self.subscriptions.append(self.end_text())

    def _frame(self, frame, group_id, object_id) -> None:
        self.data += frame.payload

    def _arrival(self, msg, recv_us, group_id, subgroup_id, frame) -> None:
        if not _is_normal(getattr(msg, "status", None)):
            return
        now = asyncio.get_running_loop().time()
        self.first_rx.setdefault(group_id, now)
        self.last_rx = now
        self.log.append((group_id, msg.object_id,
                         0 if frame is None else len(frame.payload)))
        self.changed.set()

    def flush(self) -> None:
        if self.sub is not None:
            self.sub.flush()


class _TsRun:
    """What one scenario run produced, for the checks."""

    def __init__(self):
        self.draft: Optional[int] = None
        self.sessions: dict = {}
        self.error = ""
        self.receiver: Optional[_TsReceiver] = None
        self.catalog_expected: Optional[bytes] = None
        self.join_group = None
        self.join_group_ok = None
        self.join_offset_ms = None
        self.recovery_ms = None
        self.subscriptions: list = []
        self.groups_published = 0


async def _ts_wait(receiver: _TsReceiver, deadline: float,
                   done=lambda: True) -> None:
    """Until the track has ended and its streams have been quiet for
    _TS_QUIET_S (and `done()`), or `deadline`."""
    loop = asyncio.get_running_loop()
    while loop.time() < deadline:
        if (receiver.ended and done()
                and loop.time() - receiver.last_rx >= _TS_QUIET_S):
            return
        receiver.changed.clear()
        try:
            async with asyncio.timeout(min(_TS_QUIET_S / 2,
                                           deadline - loop.time())):
                await receiver.changed.wait()
        except TimeoutError:
            pass


async def _ts_connect(client, run: _TsRun, role: str):
    """Enter `client`'s session and complete SETUP."""
    cm = client.connect()
    session = await cm.__aenter__()
    try:
        async with asyncio.timeout(_TS_SETUP_S):
            await session.client_session_init()
    except BaseException:
        with contextlib.suppress(Exception):
            await cm.__aexit__(None, None, None)
        raise
    run.sessions[role] = _session_meta(session)
    return cm, session


async def _ts_close(cm, session, abrupt: bool = False) -> None:
    with contextlib.suppress(Exception):
        if abrupt:
            # CONNECTION_CLOSE with an error: no PUBLISH_DONE, no GOAWAY.
            session.close(SessionCloseCode.INTERNAL_ERROR, "restart")
        else:
            session.close()
    with contextlib.suppress(Exception):
        await cm.__aexit__(None, None, None)


async def _ts_session(name: str, timeline, namespace: str, draft: int,
                      connect) -> _TsRun:
    """One run of a carriage scenario (all but ts-publisher-restart) at
    `draft`; `run.error` says what stopped it."""
    loop = asyncio.get_running_loop()
    run = _TsRun()
    run.draft = draft
    late = name == "ts-late-subscriber"
    step = "publisher SETUP"
    pub_cm = sub_cm = None
    feeder = None
    try:
        pub_cm, pub_session = await _ts_connect(connect(draft), run,
                                                "publisher")
        publisher = _TsPublisher(pub_session, namespace, timeline)
        run.catalog_expected = publisher.catalog_bytes
        step = "PUBLISH_NAMESPACE"
        async with asyncio.timeout(_TS_SETUP_S):
            await publisher.start()
        step = "subscriber SETUP"
        sub_cm, sub_session = await _ts_connect(connect(draft), run,
                                                "subscriber")
        receiver = _TsReceiver(sub_session, namespace)
        run.receiver = receiver
        step = "catalog"
        catalog = await receiver.take_catalog()
        track = next((t.name for t in catalog.tracks
                      if t.packaging == PACKAGING_MPEG2TS), None)
        if track is None:
            raise ValueError("the catalog lists no mpeg2ts track")
        if not late:
            step = "SUBSCRIBE"
            async with asyncio.timeout(_TS_SETUP_S):
                await receiver.subscribe(track)
                while publisher.track.demand[0] == 0:
                    await asyncio.sleep(0.01)
        step = "delivery"
        t0 = loop.time()
        feeder = asyncio.ensure_future(publisher.feed(t0))
        if late:
            await asyncio.sleep(max(0.0, t0 + _TS_JOIN_S - loop.time()))
            step = "SUBSCRIBE"
            run.join_group = publisher.group
            run.join_offset_ms = round((loop.time() - t0) * 1000)
            async with asyncio.timeout(_TS_SETUP_S):
                await receiver.subscribe(track)
            run.join_group_ok = publisher.group
            step = "delivery"
        deadline = t0 + timeline.duration + _TS_END_S
        await _ts_wait(receiver, deadline, feeder.done)
        if feeder.done() and feeder.exception() is not None:
            raise feeder.exception()
        receiver.flush()
        run.groups_published = publisher.packager.groups
    except TimeoutError:
        run.error = f"timed out waiting for {step}"
    except MOQTRequestError as e:
        run.error = _refused(step, e)
    except Exception as e:
        run.error = f"{step} failed: {_format_exc(e)}"
    finally:
        if feeder is not None and not feeder.done():
            feeder.cancel()
        if sub_cm is not None:
            await _ts_close(sub_cm, sub_session)
        if pub_cm is not None:
            await _ts_close(pub_cm, pub_session)
    return run


async def _ts_restart_session(timeline, namespace: str, draft: int,
                              connect) -> _TsRun:
    """ts-publisher-restart at `draft`: the publisher's connection closes
    at T0 + 8 s, a new one publishes from 9 s with its Group IDs above
    the first's, and the subscriber subscribes again whenever its
    subscription is refused or ends, until the track ends or T0 + 40 s."""
    loop = asyncio.get_running_loop()
    run = _TsRun()
    run.draft = draft
    step = "publisher SETUP"
    pub_cm = sub_cm = None
    second = {}
    tasks = []
    try:
        pub_cm, pub_session = await _ts_connect(connect(draft), run,
                                                "publisher")
        first = _TsPublisher(pub_session, namespace, timeline)
        run.catalog_expected = first.catalog_bytes
        step = "PUBLISH_NAMESPACE"
        async with asyncio.timeout(_TS_SETUP_S):
            await first.start()
        step = "subscriber SETUP"
        sub_cm, sub_session = await _ts_connect(connect(draft), run,
                                                "subscriber")
        receiver = _TsReceiver(sub_session, namespace)
        run.receiver = receiver
        step = "catalog"
        catalog = await receiver.take_catalog()
        track = next(t.name for t in catalog.tracks
                     if t.packaging == PACKAGING_MPEG2TS)
        step = "SUBSCRIBE"
        async with asyncio.timeout(_TS_SETUP_S):
            await receiver.subscribe(track)
            while first.track.demand[0] == 0:
                await asyncio.sleep(0.01)
        step = "delivery"
        t0 = loop.time()
        finished = asyncio.Event()

        async def restart():
            nonlocal pub_cm
            await first.feed(t0, until_s=_TS_RESTART_AT_S)
            cm, pub_cm = pub_cm, None
            await _ts_close(cm, pub_session, abrupt=True)
            await asyncio.sleep(max(0.0, t0 + _TS_REDIAL_S - loop.time()))
            cm2, session2 = await _ts_connect(connect(draft), run,
                                              "publisher_restart")
            second["cm"], second["session"] = cm2, session2
            pub = _TsPublisher(session2, namespace, timeline,
                               group_base=(first.group or 0) + 1)
            second["base"] = pub.group_base
            async with asyncio.timeout(_TS_SETUP_S):
                await pub.start()
            second["announced"] = loop.time()
            await pub.feed(t0, start=timeline.index_at(_TS_REDIAL_S))
            finished.set()

        async def resubscribe():
            # The first subscription is up; each one that ends, or a
            # SUBSCRIBE refused, is followed by another.
            while True:
                await _ts_wait(receiver, t0 + _TS_RESTART_DEADLINE_S)
                if not receiver.ended or loop.time() >= (
                        t0 + _TS_RESTART_DEADLINE_S):
                    return
                receiver.record_end()
                if finished.is_set():
                    return
                while loop.time() < t0 + _TS_RESTART_DEADLINE_S:
                    await asyncio.sleep(_TS_RETRY_S)
                    try:
                        await receiver.subscribe(track)
                        break
                    except MOQTRequestError as e:
                        receiver.subscriptions.append(
                            f"refused: {_refused('SUBSCRIBE', e)}")

        feeder = asyncio.ensure_future(restart())
        tasks = [feeder, asyncio.ensure_future(resubscribe())]
        done, _ = await asyncio.wait(
            tasks, timeout=_TS_RESTART_DEADLINE_S,
            return_when=asyncio.FIRST_EXCEPTION)
        for t in done:
            if t.exception() is not None:
                step = "restart"
                raise t.exception()
        receiver.flush()
        receiver.record_end()
        run.subscriptions = receiver.subscriptions
        base = second.get("base")
        rx = (None if base is None else
              min((at for g, at in receiver.first_rx.items() if g >= base),
                  default=None))
        if rx is not None and "announced" in second:
            run.recovery_ms = round((rx - second["announced"]) * 1000)
    except TimeoutError:
        run.error = f"timed out waiting for {step}"
    except MOQTRequestError as e:
        run.error = _refused(step, e)
    except Exception as e:
        run.error = f"{step} failed: {_format_exc(e)}"
    finally:
        for t in tasks:
            if not t.done():
                t.cancel()
        if sub_cm is not None:
            await _ts_close(sub_cm, sub_session)
        if pub_cm is not None:
            await _ts_close(pub_cm, pub_session)
        if "cm" in second:
            await _ts_close(second["cm"], second["session"])
    return run


def ts_join_point(first_group, join_group, join_group_ok) -> tuple:
    """ts-late-subscriber join-point: the lowest Group ID received is in
    [G, G' + 1]."""
    if None in (first_group, join_group, join_group_ok):
        return ("join-point", False,
                f"first group {first_group}, groups open at SUBSCRIBE "
                f"{join_group} and SUBSCRIBE_OK {join_group_ok}")
    return ("join-point", join_group <= first_group <= join_group_ok + 1,
            f"first group {first_group}; {join_group} open at SUBSCRIBE, "
            f"{join_group_ok} at SUBSCRIBE_OK")


def ts_recovery(recovery_ms) -> tuple:
    """ts-publisher-restart recovery: the new publisher's first object
    within 5 s of its PUBLISH_NAMESPACE."""
    if recovery_ms is None:
        return ("recovery", False, "no object of the restarted publisher")
    return ("recovery", recovery_ms <= _TS_RECOVERY_S * 1000,
            f"{recovery_ms} ms after the new PUBLISH_NAMESPACE")


def ts_parse_checker(output: str, status: int) -> tuple:
    """(checks, diagnostics) from check-ts.py's TAP: checks as
    (name, True/False/None for SKIP, detail)."""
    checks, diag = [], {}
    for line in output.splitlines():
        if line.startswith("# ") and ": " in line:
            key, value = line[2:].split(": ", 1)
            if key.isidentifier():
                try:
                    diag[key] = json.loads(value)
                except ValueError:
                    diag[key] = value
            continue
        ok = line.startswith("ok ")
        if not (ok or line.startswith("not ok ")):
            continue
        rest = line.split(" - ", 1)[1] if " - " in line else ""
        if " # SKIP" in rest:
            name, reason = rest.split(" # SKIP", 1)
            checks.append((name.strip(), None, reason.strip()))
            continue
        name, _, detail = rest.partition(" (")
        checks.append((name.strip(), ok, detail[:-1] if detail.endswith(")")
                       else detail))
    if not checks or (status != 0 and not any(c[1] is False for c in checks)):
        last = output.strip().splitlines()[-1] if output.strip() else "no output"
        checks.append(("checker", False, f"exit {status}: {last}"))
    return checks, diag


def ts_own_checks(fixture: bytes, received: bytes, log: list,
                  mode: str) -> list:
    """The checks this client makes without check-ts.py: byte-identical
    (non-null packets a tail of the fixture's; with `mode` "late" any
    tail, "restart" a head to the gap then a tail), ordering,
    packet-alignment and transport-errors. Null packets kept are not
    placed."""
    fx = [p for p in _ts_packets(fixture) if _ts_pid(p) != _TS_NULL_PID]
    rx_all = _ts_packets(received)
    rx = [p for p in rx_all if _ts_pid(p) != _TS_NULL_PID]
    checks = []
    k = len(fx) - len(rx)
    if not rx:
        checks.append(("byte-identical", False, "nothing received"))
    elif k >= 0 and fx[k:] == rx:
        checks.append(("byte-identical", True,
                       f"the fixture's last {len(rx)} non-null packets"))
    elif mode == "restart":
        start = fx.index(rx[0]) if rx[0] in fx else None
        run = 0
        while (start is not None and run < len(rx)
               and start + run < len(fx) and rx[run] == fx[start + run]):
            run += 1
        rest = rx[run:]
        ok = start is not None and bool(rest) and fx[len(fx) - len(rest):] == rest
        checks.append(("byte-identical", ok,
                       f"{run} packets from fixture packet {start}, then the "
                       f"last {len(rest)}" if ok else
                       "not a head of the fixture then a tail"))
    else:
        start = fx.index(rx[0]) if rx[0] in fx else None
        bad = None if start is None else next(
            (i for i in range(min(len(rx), len(fx) - start))
             if rx[i] != fx[start + i]), None)
        checks.append(("byte-identical", False,
                       "the first packet received is not in the fixture"
                       if start is None else
                       f"received non-null packet {bad} differs" if bad is not None
                       else "does not run to the fixture's end"))
    checks.append(ts_ordering(log, len(received), mode == "restart"))
    aligned = (bool(received) and len(received) % 188 == 0
               and all(p[0] == 0x47 for p in rx_all))
    split = next(((g, o) for g, o, n in log if n % 188), None)
    checks.append(("packet-alignment", aligned and split is None,
                   f"{len(rx_all)} packets" if aligned and split is None
                   else "not whole 188-byte packets"))
    errors = sum(1 for p in rx_all if p[1] & 0x80)
    checks.append(("transport-errors", bool(rx_all) and errors == 0,
                   f"{errors} packets with transport_error_indicator set"))
    return checks


def ts_ordering(log: list, total: int, restart: bool = False) -> tuple:
    """The area's ordering rule over the object log; with `restart`
    within each part, split at the first backward or skipping jump."""
    if not log:
        return ("ordering", False, "no object received")
    if sum(n for _, _, n in log) != total:
        return ("ordering", False, "the object log does not account for "
                                   "the received bytes")
    parts = [log]
    if restart:
        opened = []
        for i, (g, o, _) in enumerate(log):
            if g not in opened:
                if opened and g > opened[-1] + 1:
                    parts = [log[:i], log[i:]]
                    break
                opened.append(g)
    for part in parts:
        seen, due, opened = set(), {}, []
        for g, o, _ in part:
            if (g, o) in seen:
                return ("ordering", False, f"group {g} object {o} twice")
            seen.add((g, o))
            if g not in due:
                if opened and (g < opened[-1] or o != 0):
                    return ("ordering", False,
                            f"group {g} object {o} opens out of order")
                if opened and g > opened[-1] + 1:
                    return ("ordering", False, f"group {opened[-1] + 1} "
                                               f"missing")
                opened.append(g)
            elif o != due[g] or g < opened[-1] - 1:
                return ("ordering", False,
                        f"group {g} object {o} out of order")
            due[g] = o + 1
    return ("ordering", True, f"{len(log)} objects in order")


async def _ts_check(checker: str, args: list) -> tuple:
    proc = await asyncio.create_subprocess_exec(
        sys.executable, checker, *args, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(),
                                        _TS_CHECK_TIMEOUT_S)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return "check-ts.py timed out", 2
    return out.decode(errors="replace"), proc.returncode


def _ts_checker() -> tuple:
    """(path to check-ts.py, why it cannot run or "")."""
    checker = os.environ.get("MEDIA_TS_CHECKER", "/app/check-ts.py")
    if not os.path.isfile(checker):
        return checker, f"check-ts.py not found at {checker}"
    missing = [t for t in ("tsp", "ffprobe") if shutil.which(t) is None]
    if missing:
        return checker, f"{' and '.join(missing)} not found"
    return checker, ""


def _ts_case(name: str):
    async def test(host, port, path, use_quic, tls_disable_verify, debug,
                   supported_drafts=None, compat=frozenset()) -> TestResult:
        return await test_ts(name, host, port, path, use_quic,
                             tls_disable_verify, debug)
    test.__name__ = "test_" + name.replace("-", "_")
    return test


async def test_ts(name, host, port, path, use_quic, tls_disable_verify,
                  debug) -> TestResult:
    """One MPEG-TS scenario: the run, then check-ts.py on what arrived."""
    t0 = time.monotonic()
    fixture_name, flags = TS_SCENARIOS[name]
    fixture = Path(os.environ.get("MEDIA_FIXTURE_DIR", "/app/fixture"),
                   fixture_name)
    run_id = os.environ.get("MEDIA_RUN_ID") or _run_id()
    namespace = "/".join((*_NS_PREFIX, "moq-test", name, run_id))
    diag = {"media_format": "mpeg-ts", "ts_packaging": TS_PACKAGING,
            "run_id": run_id}

    def result(passed, message="", checks=(), sessions=None, skip=""):
        return TestResult(
            name=name, passed=passed, skipped=bool(skip), skip_reason=skip,
            duration_ms=(time.monotonic() - t0) * 1000, message=message,
            sessions=sessions or {}, spec_revision=TS_REVISION,
            subtests=list(checks), diag=diag)

    if not fixture.is_file():
        return result(True, skip=f"fixture {fixture} not found "
                                 f"(MEDIA_FIXTURE_DIR)")
    timeline = PcrTimeline(fixture.read_bytes())

    def connect(draft):
        return _make_client(host, port, path, use_quic, tls_disable_verify,
                            debug, supported_drafts=draft)

    drafts = _TS_DRAFTS if _TS_DRAFTS is not None else TS_DRAFTS
    for draft in ([drafts] if isinstance(drafts, int) else drafts):
        if name == "ts-publisher-restart":
            run = await _ts_restart_session(timeline, namespace, draft,
                                            connect)
        else:
            run = await _ts_session(name, timeline, namespace, draft,
                                    connect)
        if run.sessions.get("publisher"):
            break
    if run.error:
        return result(False, run.error, sessions=run.sessions)

    rx = run.receiver
    received = bytes(rx.data)
    diag["track_end"] = (rx.end_text() if name != "ts-publisher-restart"
                         else (run.subscriptions or ["?"])[-1])
    extra = []
    if name == "ts-late-subscriber":
        first = min((g for g, _, _ in rx.log), default=None)
        extra.append(ts_join_point(first, run.join_group, run.join_group_ok))
        diag.update(join_group=run.join_group,
                    join_group_ok=run.join_group_ok,
                    join_offset_ms=run.join_offset_ms)
    else:
        diag["join_offset_ms"] = 0
    if name == "ts-publisher-restart":
        extra.append(ts_recovery(run.recovery_ms))
        diag.update(recovery_ms=run.recovery_ms,
                    subscriptions=len(run.subscriptions),
                    subscription_ends=run.subscriptions)

    keep = os.environ.get("MEDIA_OUT_DIR")
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(keep, name) if keep else Path(tmp)
        out.mkdir(parents=True, exist_ok=True)
        (out / "received.ts").write_bytes(received)
        (out / "objects.txt").write_text(
            "".join(f"{g} {o} {n}\n" for g, o, n in rx.log))
        (out / "catalog-expected.json").write_bytes(run.catalog_expected or b"")
        (out / "catalog-received.json").write_bytes(rx.catalog_bytes or b"")
        checker, why = _ts_checker()
        if why:
            mode = ("late" if name == "ts-late-subscriber" else
                    "restart" if name == "ts-publisher-restart" else "")
            checks = ts_own_checks(fixture.read_bytes(), received, rx.log,
                                   mode) + extra
            failed = next((c for c in checks if c[1] is False), None)
            if failed:
                return result(False, f"{failed[0]}: {failed[2]}", checks,
                              run.sessions)
            return result(True, checks=checks, sessions=run.sessions,
                          skip=f"{why}: only this client's checks ran")
        output, status = await _ts_check(checker, [
            "--fixture", str(fixture), "--received", str(out / "received.ts"),
            "--objects", str(out / "objects.txt"),
            "--catalog-expected", str(out / "catalog-expected.json"),
            "--catalog-received", str(out / "catalog-received.json"),
            *flags])
    if os.environ.get("VERBOSE", "").lower() in ("1", "true"):
        print(output, end="", file=sys.stderr)
    checks, found = ts_parse_checker(output, status)
    found.pop("message", None)
    diag.update(found)
    checks += extra
    failed = next((c for c in checks if c[1] is False), None)
    if failed:
        return result(False, f"{failed[0]}: {failed[2]}", checks,
                      run.sessions)
    if not any(c[1] is True for c in checks):
        return result(True, checks=checks, sessions=run.sessions,
                      skip="no check could be made")
    return result(True, checks=checks, sessions=run.sessions)


TS_TEST_FUNCTIONS = {name: _ts_case(name) for name in TS_SCENARIOS}


# ---------------------------------------------------------------------------
# Test dispatch
# ---------------------------------------------------------------------------

TEST_FUNCTIONS = {
    "setup-only": test_setup_only,
    "announce-only": test_announce_only,
    "publish-namespace-done": test_publish_namespace_done,
    "subscribe-error": test_subscribe_error,
    "rendezvous-timeout": test_rendezvous_timeout,
    "announce-subscribe": test_announce_subscribe,
    "subscribe-before-announce": test_subscribe_before_announce,
    "data-subgroup-basic": test_data_subgroup_basic,
    "namespace-discovery": test_namespace_discovery,
    "fetch": test_fetch,
    "join": test_join,
    "fetch-descending": test_fetch_descending,
    "fetch-error-recovery": test_fetch_error_recovery,
    "subscribe-namespace-lifecycle": test_subscribe_namespace_lifecycle,
    "publish-track-only": test_publish_track_only,
    "publish-track-subscribe": test_publish_track_subscribe,
    "publish-namespace-done-track": test_publish_namespace_done_track,
    "subscribe-cancel-live": test_subscribe_cancel_live,
    "publish-namespace-multi-publisher-retention":
        test_publish_namespace_multi_publisher_retention,
    **{name: _moq_test_case(name) for name in MOQ_TEST_CASES},
    **TS_TEST_FUNCTIONS,
}


def parse_relay_url(url: str):
    """Parse relay URL into (host, port, path, use_quic). Thin tuple
    wrapper around aiomoqt.utils.url.parse_relay_url (which normalizes
    the WT :path)."""
    from aiomoqt.utils.url import parse_relay_url as _parse
    r = _parse(url)
    return r.host, r.port, r.path or "", r.use_quic


def parse_compat(raw: str) -> frozenset:
    """Parse comma-separated --compat / $COMPAT value into a normalized set."""
    if not raw:
        return frozenset()
    parts = {p.strip().lower() for p in raw.split(",") if p.strip()}
    unknown = parts - KNOWN_COMPAT_IMPLS
    if unknown:
        print(
            f"# warning: unknown --compat values ignored: "
            f"{','.join(sorted(unknown))} "
            f"(known: {','.join(sorted(KNOWN_COMPAT_IMPLS))})",
            file=sys.stderr,
        )
    return frozenset(parts & KNOWN_COMPAT_IMPLS)


def parse_args():
    parser = argparse.ArgumentParser(
        description="MoQ Interop Test Client (aiomoqt)",
        add_help=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Environment variables: RELAY_URL, TESTCASE, MOQT_DRAFT, "
            "TLS_DISABLE_VERIFY, VERBOSE, COMPAT, "
            "NAMESPACE_PREFIX, AUTH_TOKEN. MPEG-TS scenarios: "
            "MEDIA_FIXTURE_DIR, MEDIA_TS_CHECKER, MEDIA_RUN_ID, "
            "MEDIA_OUT_DIR (keep each scenario's capture), MEDIA_SEQUENTIAL, "
            "MEDIA_SUITE=ts (run and list only the MPEG-TS scenarios)"
        ),
    )
    parser.add_argument("-r", "--relay", type=str,
                        default=os.environ.get("RELAY_URL", "https://localhost"),
                        help="Relay URL (default: $RELAY_URL or https://localhost)")
    parser.add_argument("-t", "--test", type=str,
                        default=os.environ.get("TESTCASE", None),
                        help="Run specific test case")
    parser.add_argument("-l", "--list", action="store_true",
                        help="List available test cases")
    parser.add_argument("-v", "--verbose", action="store_true",
                        default=os.environ.get("VERBOSE", "").lower() in ("1", "true"),
                        help="Verbose output")
    parser.add_argument("--tls-disable-verify", action="store_true",
                        default=os.environ.get("TLS_DISABLE_VERIFY", "").lower() in ("1", "true"),
                        help="Skip TLS certificate verification")
    parser.add_argument("--debug", action="store_true",
                        help="Enable debug logging to stderr")
    # DRAFT is what the interop runner injects; MOQT_DRAFT is accepted
    # too so a harness setting it does not silently fall back to probing.
    draft_env = next((os.environ[k] for k in ("DRAFT", "MOQT_DRAFT")
                      if os.environ.get(k, "").strip()), None)
    parser.add_argument(
        "--draft", type=parse_draft_spec,
        default=parse_draft_spec(draft_env) if draft_env else None,
        help="MoQT draft, e.g. 18 or draft-18 (single = strict pin) or a "
             "comma list 20,18,16 (preference-ordered probe: pin the first "
             "whose SETUP completes) (env: DRAFT, MOQT_DRAFT). Default: "
             f"probe {','.join(map(str, MOQT_DEFAULT_DRAFTS))}")
    parser.add_argument(
        "--compat", type=str, default=os.environ.get("COMPAT", ""),
        help=(
            "Comma-separated list of compatibility tolerances for known "
            "non-standard endpoints. Known: "
            + ",".join(sorted(KNOWN_COMPAT_IMPLS))
            + ". Tolerated outcomes are annotated with '# COMPAT' in TAP "
              "output and 'compat: true' in the YAML block."
        ),
    )
    parser.add_argument(
        "--namespace-prefix", type=str,
        default=os.environ.get("NAMESPACE_PREFIX", ""),
        help=(
            "Prefix segment(s) prepended to the test namespace. "
            "Required for relays that scope publish/subscribe "
            "permission by namespace prefix (e.g. cdn.moq.dev /anon "
            "permits only 'anon/*'). Default empty."
        ),
    )
    parser.add_argument(
        "--auth-token", type=str,
        default=os.environ.get("AUTH_TOKEN", ""),
        help=(
            "Send the given token as the AUTH_TOKEN parameter on "
            "PUBLISH_NAMESPACE messages. Default empty (no AUTH_TOKEN "
            "sent); some anonymous-scope relays reject any AUTH_TOKEN."
        ),
    )
    add_msf_version(parser)
    add_logging(parser)
    add_help(parser)
    return parser.parse_args()


async def run_tests(tests: list[str], host: str, port: int, path: str,
                    use_quic: bool, tls_disable_verify: bool,
                    debug: bool, supported_drafts: int = None,
                    compat: frozenset = frozenset(),
                    reporter: TAPReporter = None) -> TAPReporter:
    if reporter is None:
        reporter = TAPReporter(compat=compat)
    # Per-test namespace slot. Stricter relays (e.g. itzmanish/moq-rs)
    # cache PUBLISH_NAMESPACE_DONE state, so a later test that
    # reannounces the same namespace gets `code=0 reason=done` back.
    # Append the test name as a final segment so each test owns its
    # own announce slot.
    global INTEROP_NAMESPACE
    base_namespace = INTEROP_NAMESPACE
    # A draft list is a preference order: pin the first draft whose
    # single-ALPN SETUP completes. An int pins strictly.
    effective_draft = supported_drafts
    if isinstance(supported_drafts, (list, tuple)):
        # Preference-ordered probe (e.g. --draft 20,18,16 / DRAFT=20,18,16):
        # pin the FIRST draft whose single-ALPN SETUP completes. Each attempt
        # is a deterministic single-ALPN offer, with no multi-offer
        # server-choice vagary.
        effective_draft = None
        for d in supported_drafts:
            if await _probe_setup_ok(host, port, path, use_quic,
                                     tls_disable_verify, debug, draft=d):
                effective_draft = d
                reporter.notes.append(f"preference probe pinned draft-{d}")
                break
        if effective_draft is None:
            effective_draft = supported_drafts[-1]
            reporter.notes.append(
                "preference probe: no offered draft reached SETUP; "
                f"trying draft-{effective_draft}")
    reporter.begin(len(tests))
    # The MPEG-TS scenarios play 20 s each in namespaces of their own: they
    # run at once, unless MEDIA_SEQUENTIAL is set.
    ts_running = {}
    ts_selected = [t for t in tests if t in TS_SCENARIOS]
    if (len(ts_selected) > 1 and os.environ.get(
            "MEDIA_SEQUENTIAL", "").lower() not in ("1", "true")):
        ts_running = {t: asyncio.ensure_future(TEST_FUNCTIONS[t](
            host, port, path, use_quic, tls_disable_verify, debug))
            for t in ts_selected}
    # Set once SETUP cannot complete: the remaining cases fail unrun.
    no_setup = ""
    for i, test_name in enumerate(tests):
        fn = TEST_FUNCTIONS.get(test_name)
        if fn is None:
            reporter.add(TestResult(
                name=test_name, passed=True, skipped=True,
                skip_reason="Unknown test case",
            ))
            continue
        if no_setup:
            result = TestResult(name=test_name, passed=False,
                                message=f"not run: {no_setup}")
            reporter.add(result)
            print(f"  [FAIL] {result.name}: {result.message}",
                  file=sys.stderr)
            continue
        INTEROP_NAMESPACE = f"{base_namespace}/{test_name}"
        nc_before = MOQTMessage._trailing_extensions_truncation_count
        try:
            if test_name in ts_running:
                result = await ts_running.pop(test_name)
            else:
                result = await fn(host, port, path, use_quic,
                                  tls_disable_verify, debug,
                                  supported_drafts=effective_draft,
                                  compat=compat)
        except (Exception, MOQTStreamStopped) as e:
            result = TestResult(name=test_name, passed=False,
                                message=f"test raised {_format_exc(e)}")
        nc_delta = (
            MOQTMessage._trailing_extensions_truncation_count - nc_before
        )
        result.wire_noncompliance_count = nc_delta
        # If the test owed its pass to wire tolerance (and wasn't
        # already annotated by a per-test compat policy), surface the
        # acceptance the same way moq-dev tolerances are surfaced.
        if (
            nc_delta > 0
            and result.passed
            and not result.compat
            and MOQTMessage._tolerate_trailing_extensions
        ):
            result.compat = True
            result.compat_note = (
                f"peer sent {nc_delta} non-compliant trailing "
                f"extensions block(s); tolerated via "
                f"--compat lenient-extensions"
            )
        reporter.add(result)
        # Print progress to stderr if verbose
        status = "PASS" if result.passed else "FAIL"
        tag = " (COMPAT)" if result.compat else ""
        print(f"  [{status}{tag}] {result.name}: {result.message}", file=sys.stderr)
        # A second attempt confirms SETUP cannot complete.
        if (test_name == "setup-only" and not result.passed
                and i < len(tests) - 1
                and not await _probe_setup_ok(
                    host, port, path, use_quic, tls_disable_verify, debug,
                    draft=effective_draft)):
            no_setup = ("SETUP did not complete: "
                        f"{result.received or result.message}")
    return reporter


def main():
    args = parse_args()
    ts_suite = os.environ.get("MEDIA_SUITE", "").lower() == "ts"

    if args.list:
        for name in (TS_TESTS if ts_suite else TEST_FUNCTIONS):
            print(name)
        sys.exit(0)

    # A pinned draft we cannot speak is "not supported" (exit 127), not a
    # failure of every case; drafts we cannot speak drop out of a probe list.
    if args.draft is not None:
        speaks = sorted(int(d) for d in MOQTDraft)
        wanted = args.draft if isinstance(args.draft, list) else [args.draft]
        usable = [d for d in wanted if d in speaks]
        if not usable:
            print("TAP version 14")
            print(f"1..0 # SKIP draft {','.join(map(str, wanted))} not "
                  f"supported; aiomoqt speaks {speaks}")
            sys.exit(127)
        if isinstance(args.draft, list):
            args.draft = usable
    global _TS_DRAFTS, _TS_MSF_VERSION
    _TS_DRAFTS = args.draft
    _TS_MSF_VERSION = args.msf_version

    # Configure logging
    log_level = apply_logging(args)
    logging.basicConfig(level=log_level, stream=sys.stderr,
                        format="%(levelname)s %(name)s: %(message)s")

    host, port, path, use_quic = parse_relay_url(args.relay)
    compat = parse_compat(args.compat)
    # Auto-select endpoint-keyed tolerances (e.g. moq-rs-d16's truncated
    # trailing-extensions) so the runner needs no per-column COMPAT. Explicit
    # --compat still adds to whatever the endpoint contributes.
    relay_compat = _relay_compat(host)
    if relay_compat - compat:
        print(
            f"# Compat (auto for {host}): "
            f"{','.join(sorted(relay_compat - compat))}",
            file=sys.stderr,
        )
    compat = compat | relay_compat

    # Plumb the wire-tolerance flag into the deserializer module
    # before any session is created. Without this the parser stays
    # strict and a malformed extensions block raises through the
    # control-message dispatcher (default policy).
    if _compat_active(compat, "lenient-extensions"):
        MOQTMessage._tolerate_trailing_extensions = True
    if _compat_active(compat, "missing-request-credit"):
        _MOQTSessionMixin._tolerate_missing_request_credit = True

    # Apply namespace prefix and auth-token, if set, before the
    # tests capture INTEROP_NAMESPACE / _PUB_NS_PARAMS from module
    # scope. Both flags default off so anonymous tests look anonymous.
    global INTEROP_NAMESPACE, _PUB_NS_PARAMS, _NS_PREFIX
    prefix = args.namespace_prefix.strip("/")
    if prefix:
        INTEROP_NAMESPACE = f"{prefix}/{INTEROP_NAMESPACE}"
        _NS_PREFIX = tuple(prefix.split("/"))
    if args.auth_token:
        _PUB_NS_PARAMS = {
            ParamType.AUTH_TOKEN: args.auth_token.encode(),
        }

    # Public API takes the draft NUMBER (16, 18, ...). MOQTClient
    # normalizes to the wire form internally; pass args.draft through.
    # No explicit draft (the moq-interop-runner invokes us with RELAY_URL
    # but no DRAFT): probe newest first and pin the first draft whose SETUP
    # completes. An explicit --draft/DRAFT single int pins strictly; an
    # explicit list sets a custom probe order.
    supported_drafts = (args.draft if args.draft is not None
                        else list(MOQT_DEFAULT_DRAFTS))

    if args.verbose:
        transport = "QUIC" if use_quic else "WebTransport"
        draft_str = f" draft-{args.draft}" if args.draft else ""
        print(f"# Relay: {args.relay} ({host}:{port}/{path} via {transport}{draft_str})",
              file=sys.stderr)
        print(f"# Namespace: {INTEROP_NAMESPACE}", file=sys.stderr)
        if args.auth_token:
            print("# Auth: AUTH_TOKEN set", file=sys.stderr)
        if compat:
            print(f"# Compat: {','.join(sorted(compat))}", file=sys.stderr)

    reporter = TAPReporter(
        target_url=args.relay,
        aiomoqt_version=AIOMOQT_VERSION,
        compat=compat,
        stream=sys.stdout,
    )

    # Select tests
    if args.test:
        if args.test not in TEST_FUNCTIONS:
            print(reporter.report())  # emits headers + 1..0
            print(f"not ok 1 - {args.test} # SKIP unsupported test case")
            sys.exit(127)
        tests = [args.test]
    else:
        tests = TS_TESTS if ts_suite else STANDARD_TESTS

    try:
        run(
            run_tests(tests, host, port, path, use_quic,
                      args.tls_disable_verify, args.debug,
                      supported_drafts=supported_drafts,
                      compat=compat,
                      reporter=reporter)
        )
    except KeyboardInterrupt:
        print("\n# Interrupted.", file=sys.stderr)
        sys.exit(130)

    reporter.end()

    # Exit code
    all_passed = all(r.passed for r in reporter.results)
    sys.exit(0 if all_passed else 1)


def cli():
    """Console entry point (moq-interop-client)."""
    main()


if __name__ == "__main__":
    cli()
