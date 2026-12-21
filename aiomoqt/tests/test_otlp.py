"""OTLP export: the settings from the environment, the JSON sent, and a
collector that is down, hangs, refuses or comes back."""
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import time

import pytest

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._otlp import HOSTILE, Collector, best_of_three, plain
from aiomoqt.utils import otlp
from aiomoqt.utils.certs import generate_self_signed
from aiomoqt.utils.logger import TRACE

_LOG = logging.getLogger("test.otlp")
_INFO = otlp.severity(logging.INFO)


@pytest.fixture(autouse=True)
def _quick(monkeypatch):
    monkeypatch.setattr(otlp, "RETRY_MIN_S", 0.05)


@pytest.fixture
def collector():
    with Collector() as c:
        yield c


def _exporter(url, env=None, **kw):
    """Started; closed by the caller or left to its daemon thread."""
    to = otlp.settings(url, env or {})._replace(
        timeout=kw.pop("timeout", 5.0))
    to = to._replace(gzip=kw.pop("gzip", False),
                     ca_file=kw.pop("ca_file", None))
    kw.setdefault("flush_s", 0.05)
    e = otlp.LogExporter(to, {"service.name": "svc", "n": 7, "none": None},
                         scope="s", version="1", log=_LOG, **kw)
    e.start()
    return e


def _event(i=0, name="SUBSCRIBE"):
    return otlp.Record(time.time_ns(), _INFO, {"i": i}, event=name)


def _dead_url():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{s.getsockname()[1]}"


# -- settings -----------------------------------------------------------

@pytest.mark.parametrize("endpoint, env, url", [
    ("", {}, "http://localhost:4318/v1/logs"),
    ("http://c:4318", {}, "http://c:4318/v1/logs"),
    ("http://c:4318/v1/logs", {}, "http://c:4318/v1/logs"),
    ("https://c/otlp/", {}, "https://c/otlp/v1/logs"),
    ("", {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://e:1"}, "http://e:1/v1/logs"),
    # The logs endpoint is used as it is, and the flag wins over both.
    ("", {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://e:1",
          "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": "http://l:2/x"}, "http://l:2/x"),
    ("http://c:4318", {"OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": "http://l:2/x"},
     "http://c:4318/v1/logs"),
])
def test_endpoint(endpoint, env, url):
    assert otlp.settings(endpoint, env).url == url


def test_the_environment_sets_headers_timeout_and_compression():
    to = otlp.settings("http://c", {
        "OTEL_EXPORTER_OTLP_HEADERS": "authorization=Bearer%20k, x-a=1",
        "OTEL_EXPORTER_OTLP_TIMEOUT": "2500",
        "OTEL_EXPORTER_OTLP_LOGS_TIMEOUT": "1500",
        "OTEL_EXPORTER_OTLP_COMPRESSION": "none",
        "OTEL_EXPORTER_OTLP_CERTIFICATE": "/ca.pem"})
    assert to.headers == {"authorization": "Bearer k", "x-a": "1"}
    assert (to.timeout, to.gzip, to.ca_file) == (1.5, False, "/ca.pem")
    assert otlp.settings("http://c", {})[1:] == (
        {}, 10.0, True, None, None, None)


@pytest.fixture
def client_files(tmp_path):
    """A self-signed client certificate and its key."""
    cert, key = str(tmp_path / "client.pem"), str(tmp_path / "client.key")
    generate_self_signed(cert, key)
    return cert, key


def _client_env(cert, key, logs=""):
    return {f"OTEL_EXPORTER_OTLP_{logs}CLIENT_CERTIFICATE": cert,
            f"OTEL_EXPORTER_OTLP_{logs}CLIENT_KEY": key}


def test_the_environment_sets_a_client_certificate(client_files):
    cert, key = client_files
    to = otlp.settings("https://c", {**_client_env("/other.pem", "/other.key"),
                                     **_client_env(cert, key, "LOGS_")})
    assert (to.client_cert, to.client_key) == (cert, key)
    # Not used without TLS.
    to = otlp.settings("http://c", _client_env("/none.pem", "/none.key"))
    assert (to.client_cert, to.client_key) == (None, None)


@pytest.mark.parametrize("files, error", [
    (("client.pem", ""), "OTEL_EXPORTER_OTLP_CLIENT_CERTIFICATE needs "
                         "OTEL_EXPORTER_OTLP_CLIENT_KEY"),
    (("", "client.key"), "OTEL_EXPORTER_OTLP_CLIENT_KEY needs "
                         "OTEL_EXPORTER_OTLP_CLIENT_CERTIFICATE"),
    (("missing.pem", "client.key"), "No such file or directory"),
    (("client.pem", "client.pem"), "cannot load"),
    (("client.pem", "other.key"), "KEY_VALUES_MISMATCH"),
    (("client.pem", "encrypted.key"), "the key is encrypted"),
])
def test_a_bad_client_certificate_is_refused(files, error, client_files,
                                             tmp_path):
    generate_self_signed(str(tmp_path / "other.pem"),
                         str(tmp_path / "other.key"))
    if "encrypted.key" in files:
        if not shutil.which("openssl"):
            pytest.skip("needs the openssl CLI")
        subprocess.run(["openssl", "pkey", "-in", client_files[1], "-aes256",
                        "-passout", "pass:pw", "-out",
                        str(tmp_path / "encrypted.key")],
                       check=True, capture_output=True)
    env = _client_env(*(str(tmp_path / f) if f else "" for f in files))
    with pytest.raises(ValueError, match=error):
        otlp.settings("https://c", env)


@pytest.mark.parametrize("endpoint, env", [
    ("ftp://c", {}), ("c:4318", {}), ("http://", {}), ("http://c:99999", {}),
    ("http://user:secret@c", {}), ("http://c?key=secret", {}),
    ("", {"OTEL_EXPORTER_OTLP_PROTOCOL": "grpc"}),
    ("", {"OTEL_EXPORTER_OTLP_TIMEOUT": "soon"}),
    ("", {"OTEL_EXPORTER_OTLP_COMPRESSION": "zstd"}),
    ("", {"OTEL_EXPORTER_OTLP_HEADERS": "secret"}),
])
def test_bad_settings_are_refused_without_showing_credentials(endpoint, env):
    with pytest.raises(ValueError) as e:
        otlp.settings(endpoint, env)
    assert "secret" not in str(e.value)


def test_resource_attributes_from_the_environment():
    assert otlp.resource_attributes(
        {"service.name": "a", "host.name": "h"},
        {"OTEL_RESOURCE_ATTRIBUTES": "host.name=edge-1,region=us%2Deast",
         "OTEL_SERVICE_NAME": "b"}) == {
             "service.name": "b", "host.name": "edge-1", "region": "us-east"}


# -- records ------------------------------------------------------------

def test_records_are_otlp_json(collector):
    e = _exporter(collector.url)
    e.put(otlp.Record(
        1_700_000_000_000_000_001, otlp.severity(logging.ERROR),
        {"count": 2**63, "flag": True, "ratio": 0.5, "text": "é\x00",
         "absent": None},
        event="FETCH", common={"session": 4}, trace_id="ab" * 16,
        span_id="cd" * 8))
    e.put(otlp.Record(5, _INFO, {"logger.name": "x"}, body="hello"))
    e.close(5)
    (path, headers, body), = collector.requests
    assert path == "/v1/logs" and headers["Content-Type"] == "application/json"
    resource, = body["resourceLogs"]
    assert plain(resource["resource"]["attributes"]) == {
        "service.name": "svc", "n": 7}
    events, lines = resource["scopeLogs"]
    assert events["scope"] == {"name": "s.events", "version": "1"}
    assert lines["scope"]["name"] == "s.log"
    event, = events["logRecords"]
    assert event.pop("observedTimeUnixNano").isdigit()
    assert event == {
        "timeUnixNano": "1700000000000000001", "severityNumber": 17,
        "severityText": "ERROR", "eventName": "FETCH",
        "traceId": "ab" * 16, "spanId": "cd" * 8,
        "attributes": [
            {"key": "session", "value": {"intValue": "4"}},
            {"key": "event.name", "value": {"stringValue": "FETCH"}},
            {"key": "seq", "value": {"intValue": "1"}},
            {"key": "count", "value": {"intValue": str(2**63)}},
            {"key": "flag", "value": {"boolValue": True}},
            {"key": "ratio", "value": {"doubleValue": 0.5}},
            {"key": "text", "value": {"stringValue": "é\x00"}}]}
    line, = lines["logRecords"]
    assert line["body"] == {"stringValue": "hello"}
    assert "eventName" not in line


def test_batches_share_one_connection(collector):
    e = _exporter(collector.url, batch_records=10, flush_s=30)
    for i in range(25):
        e.put(_event(i))
    collector.wait(lambda c: len(c.requests) >= 2)
    e.close(5)
    assert [len(b["resourceLogs"][0]["scopeLogs"][0]["logRecords"])
            for _, _, b in collector.requests] == [10, 10, 5]
    assert [a["i"] for _, a in collector.events()] == list(range(25))
    assert [a["seq"] for _, a in collector.events()] == list(range(1, 26))
    assert collector.connections == 1 and (e.sent, e.dropped) == (25, 0)


def test_a_record_with_its_own_scope_is_sent_as_it_is(collector):
    """Its body neither cut nor scrubbed, its attributes alone."""
    e = _exporter(collector.url)
    body = "x 203.0.113.7 token=abc " * 200
    e.put(otlp.Record(7, _INFO, {"a": 1}, body=body, event="E",
                      scope="moq.analytics"))
    e.put(_event(1))
    e.close(5)
    (_, _, sent), = collector.requests
    events, scoped = sent["resourceLogs"][0]["scopeLogs"]
    assert scoped["scope"] == {"name": "moq.analytics"}
    record, = scoped["logRecords"]
    assert len(body) > otlp.MAX_TEXT
    assert (record["body"], record["eventName"]) == ({"stringValue": body},
                                                     "E")
    assert plain(record["attributes"]) == {"a": 1}
    assert plain(events["logRecords"][0]["attributes"])["seq"] == 1


def test_a_quoted_body_is_not_escaped_again(collector, monkeypatch):
    """Copied as it is: the exporter's thread holds the interpreter for no
    escape of it."""
    escaped = []
    escape = otlp._quote
    monkeypatch.setattr(otlp, "_quote",
                        lambda text: escaped.append(len(text)) or escape(text))
    body = json.dumps({"a": 'x\\"y' * 50_000})
    e = _exporter(collector.url)
    e.put(otlp.Record(7, _INFO, {}, body=escape(body), event="E",
                      scope="s.r", quoted=True))
    e.close(5)
    record, = collector.records()
    assert record["body"]["stringValue"] == body
    assert escaped and max(escaped) < 100


def test_batches_are_bounded_in_bytes(collector):
    """A record larger than the bound goes alone."""
    e = _exporter(collector.url, batch_bytes=100_000, flush_s=30)
    for i in range(10):
        e.put(otlp.Record(i, _INFO, {}, body="x" * 30_000, event="E",
                          scope="s.r"))
    e.put(otlp.Record(11, _INFO, {}, body="y" * 200_000, event="E",
                      scope="s.r"))
    e.put(_event())
    e.close(5)
    assert [sum(len(s["logRecords"]) for s in b["resourceLogs"][0][
        "scopeLogs"]) for _, _, b in collector.requests] == [3, 3, 3, 1, 1, 1]
    assert (e.sent, e.dropped) == (12, 0)


def test_gzip(collector):
    e = _exporter(collector.url, gzip=True)
    e.put(_event(3))
    e.close(5)
    assert collector.requests[0][1]["Content-Encoding"] == "gzip"
    assert collector.events()[0][1]["i"] == 3


@requires_certs
def test_https_checks_the_certificate(caplog):
    with Collector(tls=(CERT, KEY)) as c:
        for ca_file, sent in ((None, 0), (CERT, 1)):
            e = _exporter(c.url, ca_file=ca_file)
            e.put(_event())
            e.close(0.5 if ca_file is None else 5)
            assert len(c.events()) == sent
    assert "SSLCertVerificationError" in caplog.text


@requires_certs
def test_https_presents_the_client_certificate(client_files):
    """A collector that requires one takes the batch only with it."""
    with Collector(tls=(CERT, KEY), client_ca=client_files[0]) as c:
        for env, sent in (({}, 0), (_client_env(*client_files), 1)):
            e = _exporter(c.url, env, ca_file=CERT)
            e.put(_event())
            e.close(0.5 if not env else 5)
            assert (len(c.events()), e.sent) == (sent, sent)


@requires_certs
def test_a_key_made_unusable_later_fails_the_connection(client_files,
                                                        tmp_path):
    """The batch is retried and goes once the key is good again."""
    if not shutil.which("openssl"):
        pytest.skip("needs the openssl CLI")
    cert, key = client_files
    good = open(key, "rb").read()
    with Collector(tls=(CERT, KEY), client_ca=cert) as c:
        e = _exporter(c.url, _client_env(cert, key), ca_file=CERT)
        locked = str(tmp_path / "locked.key")
        subprocess.run(["openssl", "pkey", "-in", key, "-aes256", "-passout",
                        "pass:pw", "-out", locked], check=True,
                       capture_output=True)
        os.replace(locked, key)
        e.put(_event())
        time.sleep(0.5)
        assert (e.sent, e.dropped) == (0, 0)
        open(key, "wb").write(good)
        e.close(5)
        assert (len(c.events()), e.sent, e.dropped) == (1, 1, 0)


# -- a collector in trouble ---------------------------------------------

def test_a_busy_collector_gets_the_batch_again(collector):
    collector.script.extend([(503, {}, b""), (429, {"Retry-After": 1}, b"")])
    e = _exporter(collector.url)
    e.put(_event())
    t0 = time.monotonic()
    collector.wait(lambda c: len(c.requests) == 3)
    assert time.monotonic() - t0 > 1.0
    e.close(5)
    assert (e.sent, e.dropped) == (1, 0)
    assert collector.requests[0][2] == collector.requests[2][2]


def test_a_refused_batch_is_dropped_and_reported(collector, caplog):
    collector.script.append((400, {}, b"no"))
    e = _exporter(collector.url)
    e.put(_event(1))
    e.put(_event(2))
    collector.wait(lambda c: c.requests)
    time.sleep(0.2)
    e.put(_event(3))
    e.close(5)
    assert len(collector.requests) == 2
    (_, kept), (name, lost) = collector.events()[-2:]
    assert kept["i"] == 3
    assert name == "LOG_DROPPED" and lost["dropped"] == 2
    assert collector.records()[-1]["severityText"] == "WARN"
    assert (e.sent, e.dropped) == (1, 2)
    assert "HTTP 400; 2 records dropped" in caplog.text


def test_records_a_partial_success_rejects_count_as_dropped(collector):
    collector.script.append(
        (200, {}, b'{"partialSuccess":{"rejectedLogRecords":"1"}}'))
    e = _exporter(collector.url)
    e.put(_event(1))
    e.put(_event(2))
    e.close(5)
    assert (e.sent, e.dropped) == (1, 1)


def test_an_idle_connection_the_collector_closed_is_not_a_failure(collector,
                                                                  caplog):
    collector.script.append("leave")
    e = _exporter(collector.url)
    for i in range(2):
        e.put(_event(i))
        collector.wait(lambda c: len(c.requests) == i + 1)
        time.sleep(0.1)
    e.close(5)
    assert collector.connections == 2
    assert (e.sent, e.dropped) == (2, 0) and not caplog.text


def test_a_dead_collector_costs_the_caller_nothing(caplog):
    """put() stays quick, the queue stays bounded with the newest records,
    and the log says so once."""
    e = _exporter(_dead_url(), queue_records=1000, batch_records=100)
    took = []
    for i in range(20_000):
        t0 = time.perf_counter()
        e.put(_event(i))
        took.append(time.perf_counter() - t0)
    assert sorted(took)[len(took) * 99 // 100] < 0.001
    time.sleep(0.3)
    assert len(e._queue) <= 1000 and e.dropped >= 18_900
    assert e._queue[-1][0].attributes["i"] == 19_999
    t0 = time.monotonic()
    e.close(0.3)
    assert time.monotonic() - t0 < 1.0
    warned = [r for r in caplog.records if "records dropped" in r.message]
    assert len(warned) == 1 and "ConnectionRefusedError" in warned[0].message


@pytest.mark.parametrize("char", ["x", "é", "😀"], ids=["1", "2", "4"])
@pytest.mark.parametrize("where", ["body", "exception.message"])
def test_the_queue_is_bounded_in_bytes(char, where):
    """However many bytes a character takes."""
    e = _exporter(_dead_url(), queue_bytes=100_000, batch_records=10_000)
    text = char * 10_000
    for _ in range(100):
        e.put(otlp.Record(0, _INFO, {} if where == "body" else {where: text},
                          body=text if where == "body" else ""))
    held = sum(sys.getsizeof(r.body) + sum(map(sys.getsizeof,
                                               r.attributes.values()))
               for r, _ in e._queue)
    assert held < 100_000 and e.dropped > 90
    e.close(0)


def test_a_hung_collector_costs_a_timeout(collector, caplog):
    collector.script.append("hang")
    e = _exporter(collector.url, timeout=0.2)
    e.put(_event(1))
    collector.wait(lambda c: len(c.requests) == 2)
    e.close(5)
    assert (e.sent, e.dropped) == (1, 0)
    assert "TimeoutError" in caplog.text


def test_close_sends_what_was_queued_during_a_post(collector):
    for n in range(50):
        e = _exporter(collector.url, flush_s=0.001)
        for i in range(3):
            e.put(_event(i))
            time.sleep(0.001)
        e.close(5)
        assert e.sent == 3


def test_close_stops_at_its_deadline(collector):
    collector.script.extend(["hang"] * 10)
    e = _exporter(collector.url, timeout=30)
    e.put(_event())
    collector.wait(lambda c: c.requests)
    t0 = time.monotonic()
    e.close(0.3)
    assert time.monotonic() - t0 < 1.0


def test_a_collector_that_comes_back_gets_what_was_queued(caplog):
    caplog.set_level(logging.INFO)
    url = _dead_url()
    e = _exporter(url)
    e.put(_event(1))
    # The collector comes up only after a send has failed.
    deadline = time.monotonic() + 5
    while not any(r.levelno == logging.WARNING for r in caplog.records):
        assert time.monotonic() < deadline
        time.sleep(0.02)
    e.put(_event(2))
    with Collector(int(url.rpartition(":")[2])) as c:
        c.wait(lambda c: len(c.events()) == 2)
        e.close(5)
    assert (e.sent, e.dropped) == (2, 0)
    assert "takes records again" in caplog.text


def test_retries_end(collector, monkeypatch):
    monkeypatch.setattr(otlp, "RETRY_TOTAL_S", 0.6)
    collector.script.extend([(503, {}, b"")] * 100)
    e = _exporter(collector.url)
    e.put(_event())
    deadline = time.monotonic() + 5
    while not e.dropped:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    tried = len(collector.requests)
    time.sleep(0.5)
    assert 2 < tried == len(collector.requests)
    e.close(1)


# -- text ---------------------------------------------------------------

@pytest.mark.parametrize("text, secret", [
    ("path /moq?token=s3cret&x=1 refused", "s3cret"),
    ("GET https://h/x?jwt=s3cret", "s3cret"),
    ("token=s3cret", "s3cret"), ("auth_token: 's3cret x'", "s3cret"),
    ("{'password': b's3cret'}", "s3cret"),
    ("Authorization: Bearer s3cret", "s3cret"),
    ("authorization: s3cret", "s3cret"),
    ("authorization: Basic s3cret", "s3cret"),
    ("token: s3cret-of-some-length", "s3cret"),
    ("token=ab%2Bs3cret", "s3cret"),
    ("secret='s3cret without an end", "s3cret"),
    ("moqt://user:s3cret@host/x", "s3cret"),
    *((before + "eyJhbGciOi.eyJzdWIi.c2ln" + after, "Ii.c2")
      for before, after in (("", ""), ("=", "&x"), ("'", "'"), ("/", "/x"),
                            ("got ", " here"), ("x-", ""), ("v1.", ".x"))),
])
def test_scrub_removes_secrets(text, secret):
    assert secret not in otlp.scrubber()(text)


@pytest.mark.parametrize("text", [
    "invalid authorization token signature", "token: expired",
    "token=AuthToken(<9 bytes>, token_type=0)", "aiomoqt.relay 1.2.3",
    "relay: session quic d22 from 203.0.113.7:50312"])
def test_scrub_keeps_the_rest(text):
    assert otlp.scrubber()(text) == text


@pytest.mark.parametrize("addresses", ["full", "prefix", "none"])
@pytest.mark.parametrize("shape", HOSTILE)
def test_scrub_takes_linear_time(shape, addresses):
    """64 KB take some 10 to 150 ms; in quadratic time, tens of seconds."""
    scrub, text = otlp.scrubber(addresses), HOSTILE[shape](65535)
    assert best_of_three(scrub, text) < 3.0


@pytest.mark.parametrize("secret, shown", [
    ("token=" + "s3cret" * 9, "s3"), ("token='" + "s3 cret " * 9 + "'", "s3"),
    ("Bearer " + "s3/cret" * 9, "s3"), ("eyJ" + "s3cret." * 9, "s3"),
    ("/x?" + "s3cret&" * 9, "s3"), ("2001:db8:1:77:77:77:77:7", "77"),
    ("203.0.113.77", "77"), ("2600:1700:abcd:ef01::9abc:def0:51234", "ef01"),
    ("2600:1700:abcd:ef01:1:2:9abc:def0:443", "ef01")])
def test_a_cut_lets_no_part_of_a_secret_through(secret, shown):
    """Wherever the cut falls in it."""
    scrub = otlp.scrubber("prefix")
    for at in range(len(secret) + 2):
        text = "x" * 50 + " " + secret + " y" * 99
        kept = scrub(otlp.cut(text, 51 + at))
        assert shown not in kept and kept.startswith("x" * 50), kept
        assert kept.endswith("[cut]") or "[removed]" in kept


def test_cut():
    assert otlp.cut("a b", 3) == "a b"
    assert otlp.cut("ab cd", 4) == "ab  [cut]"
    assert otlp.cut("abcde", 4) == " [cut]"
    assert otlp.cut_utf8("ab cd", 5) == "ab cd"
    assert otlp.cut_utf8("ab cd efghij", 11) == "ab  [cut]"
    assert otlp.cut_head("ab\ncd\nef", 99) == "ab\ncd\nef"
    assert otlp.cut_head("ab\ncd\nef\ngh", 10) == " [cut]\ngh"


@pytest.mark.parametrize("char", ["x", "é", "€", "😀"])
def test_cut_utf8_counts_bytes(char):
    for n in range(1, 700):
        text = (char * 3 + " ") * n
        kept = otlp.cut_utf8(text, otlp.MAX_TEXT)
        assert len(kept.encode()) <= otlp.MAX_TEXT
        assert kept == text or (kept.endswith(otlp.CUT)
                                and text.startswith(kept[:-len(otlp.CUT)]))
    tail = otlp.cut_head("\n".join([char * 80] * 99), otlp.MAX_TEXT)
    assert len(tail.encode()) <= otlp.MAX_TEXT
    marker, *lines = tail.split("\n")
    assert marker == otlp.CUT and lines
    assert all(line == char * 80 for line in lines)


# Each with a part that must not be shown, under "prefix" and "none".
_STRADDLING = [
    ("[2600:1700:abcd:ef01::9]:443", "ef01"),
    ("2600:1700:abcd:ef01::9abc:def0", "ef01"),
    ("2600:1700:abcd:ef01::9abc:def0:51234", "ef01"),
    ("2600:1700:abcd:ef01:1:2:9abc:def0", "ef01"),
    ("2600:1700:abcd:ef01:1:2:9abc:def0:443", "ef01"),
    ("fe80::abcd:1234%eth0", "abcd"), ("203.0.113.77", "113.77"),
    ("203.0.113.77:50312", "113.77"), ("::ffff:203.0.113.77:5", "113.77"),
    ("token=" + "s3cret" * 9, "s3"), ("token='" + "s3 cret " * 9 + "'", "s3"),
    ("Bearer " + "s3/cret" * 9, "s3"), ("authorization: Basic s3cret", "s3"),
    ("eyJhbGciOi.eyJzdWIi.s3cret", "s3"), ("/x?" + "s3cret&" * 9, "s3"),
    ("moqt://user:s3cret@host/x", "s3"), ("token: s3/" + "cret" * 9, "s3"),
]


@pytest.mark.parametrize("filler", ["x", "é", "😀"])
@pytest.mark.parametrize("secret, shown", _STRADDLING)
def test_the_2_kb_cut_lets_no_part_of_a_secret_through(secret, shown, filler):
    """Wherever the cut falls in it, after characters of 1, 2 or 4 bytes."""
    limit, size = otlp.MAX_TEXT, len(secret.encode())
    for mode in ("prefix", "none"):
        scrub = otlp.scrubber(mode)
        for at in range(size + 2):
            lead = limit - at
            text = filler * (lead // len(filler.encode()) - 1) + " "
            text += " " * (lead - len(text.encode())) + secret + " y" * 99
            kept = scrub(otlp.cut_utf8(text, limit))
            assert shown not in kept, (mode, at, kept[-80:])


def test_a_cut_line_says_how_long_it_was(collector):
    e = _exporter(collector.url, scrub=otlp.scrubber("prefix"))
    handler = otlp.LogHandler(e)
    long = "relay: viewer 2600:1700:abcd:ef01::9abc:def0:51234 " * 99
    for text in (long, "short"):
        handler.handle(_LOG.makeRecord("x", logging.INFO, "", 0, text, (),
                                       None))
    e.close(5)
    cut, short = collector.lines()
    body = cut["body"]["stringValue"]
    assert body.endswith(otlp.CUT) and len(body.encode()) <= otlp.MAX_TEXT + 99
    assert "ef01" not in body
    assert cut["attributes"]["log.body.original_length"] == len(long)
    assert "log.body.original_length" not in short["attributes"]


def test_an_address_candidate_needs_a_colon():
    assert not otlp._IPV6.findall("deadbeef cafe 0123456789abcdef \\xab\\xcd")
    assert otlp._IPV6.findall("x fe80::1 y") and otlp._IPV6.findall(".2001:db8::5")


@pytest.mark.parametrize("text, prefix, none", [
    ("from 203.0.113.7:50312", "from 203.0.113.0/24", "from [address]"),
    ("('203.0.113.7', 5)", "('203.0.113.0/24', 5)", "('[address]', 5)"),
    ("to [2001:db8:1:2::7]:443;", "to 2001:db8:1::/48;", "to [address];"),
    ("2001:db8::5 left", "2001:db8::/48 left", "[address] left"),
    ("::ffff:203.0.113.7", "203.0.113.0/24", "[address]"),
    ("addr:203.0.113.7;", "addr:203.0.113.0/24;", "addr:[address];"),
    ("addr:2001:db8:1:2::7.", "addr:2001:db8:1::/48.", "addr:[address]."),
    ("fe80::1%eth0 up", "fe80::/48 up", "[address] up"),
    *((f"viewer {host}:{port} shed", "viewer 2600:1700:abcd::/48 shed",
       "viewer [address] shed")
      for host in ("2600:1700:abcd:ef01::9abc:def0",
                   "2600:1700:abcd:ef01:1:2:9abc:def0")
      for port in ("5", "43", "443", "4433", "51234")),
    ("::ffff:203.0.113.7:50312", "203.0.113.0/24", "[address]"),
    ("2001:db8:1:2::7/64", "2001:db8:1::/48", "[address]"),
    # Nobody's address, or none at all.
    *((t, t, t) for t in ("127.0.0.1:4443", "[::]:4443", "::1:4443",
                          "[::1]:4433", "at 12:34:56.789",
                          "group 4:12 of 1.2.3", "aiopquic 0.8.0rc4")),
])
def test_scrub_addresses(text, prefix, none):
    assert otlp.scrubber("full")(text) == text
    assert otlp.scrubber("prefix")(text) == prefix
    assert otlp.scrubber("none")(text) == none


# -- logging ------------------------------------------------------------

@pytest.mark.parametrize("shape", HOSTILE)
def test_a_hostile_log_line_is_sent_in_time(shape, collector):
    e = _exporter(collector.url, scrub=otlp.scrubber("prefix"))
    handler = otlp.LogHandler(e)
    for text in (HOSTILE[shape](16000), HOSTILE[shape](65535)):
        handler.handle(_LOG.makeRecord("x", logging.INFO, "", 0, text, (),
                                       None))
    t0 = time.monotonic()
    collector.wait(lambda c: len(c.lines()) == 2)
    assert time.monotonic() - t0 < 5.0
    e.close(5)
    assert all(len(r["body"]["stringValue"]) < 3 * otlp.MAX_TEXT
               for r in collector.lines())


class _Seen(logging.Handler):
    def __init__(self, level):
        super().__init__(level)
        self.seen = []

    def emit(self, record):
        self.seen.append(record.getMessage())


def test_log_handler_sends_lines_with_their_exception(collector):
    e = _exporter(collector.url, scrub=otlp.scrubber("prefix"))
    log = logging.getLogger("test.otlp.lines")
    log.propagate = False
    log.setLevel(TRACE)
    then = _Seen(logging.DEBUG)
    handler = otlp.LogHandler(e, logging.INFO, then,
                              lambda: ({"session": 3}, "ab" * 16, "cd" * 8))
    log.addHandler(handler)
    try:
        log.log(TRACE, "object")
        log.debug("detail")
        log.info("from %s", "203.0.113.7:99")
        try:
            raise ValueError("bad token=s3cret")
        except ValueError:
            log.exception("failed")
    finally:
        log.removeHandler(handler)
    e.close(5)
    assert then.seen == ["detail", "from 203.0.113.7:99", "failed"]
    info, failed = collector.lines()
    assert info["body"]["stringValue"] == "from 203.0.113.0/24"
    assert info["attributes"] == {"session": 3,
                                  "logger.name": "test.otlp.lines"}
    assert info["traceId"] == "ab" * 16
    assert (failed["severityNumber"], failed["severityText"]) == (17, "ERROR")
    a = failed["attributes"]
    assert a["exception.type"] == "ValueError"
    assert a["exception.message"] == "bad token=[removed]"
    assert a["exception.stacktrace"].startswith("Traceback")
    assert "s3cret" not in str(collector.requests)
