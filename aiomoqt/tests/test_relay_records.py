"""aiomoqt-relay telemetry records: every record type read back as written,
what a reader does with truncated, malformed, unknown and missing input,
the string table, the sinks and their runner, the file sink, and the
relay's recorder."""
import asyncio
import enum
import json
import logging
import math
import os
import stat
import struct
import threading
import time
from types import SimpleNamespace

import pytest

from aiomoqt import relay_records as rr
from aiomoqt.relay_records import (CLIENT_REPORT, EVENT, LOG, MAGIC, METRICS,
                                   NULL_ID, Reader, RecordError, Table,
                                   Writer, read, rows)
from aiomoqt.relay_sinks import FileSink, InlineRunner, Sink, deliver
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.tools import relay_recorder
from aiomoqt.tools.relay_recorder import Recorder
from aiomoqt.tools.relay_sampler import (DownRec, HealthRec, LinkRec,
                                         RelayRec, RelaySampler, SessionRec,
                                         TrackRec)
from aiomoqt.utils.otlp import Record

from aiomoqt.tests.test_session_uid import _fake_session, _lane, _track

BOOT = bytes.fromhex("0011223344556677")
_ALL_TYPES = Table("all", (("b", "?"), ("i", "q"), ("u", "Q"), ("f", "d"),
                           ("s", "s"), ("l", "S")))


class _Order(enum.IntEnum):
    ASCENDING = 1


def _stream(*batches, attributes=None):
    """The bytes of a stream: header, then each finish()ed batch."""
    head = Writer.header(BOOT, 1797800000.25, attributes or {})
    return head + b"".join(data for data, _ in batches)


def _one_of_each(w):
    """A batch with a record of every type."""
    b = w.batch(1_000)
    common = {"session": 3, "transport": "quic", "peer_trunc": "10.0.0.0/24"}
    b.event(1_001, (9, "INFO"), "SETUP", None, "ab" * 16, "cd" * 8, common,
            {"status": "ok", "latency_ms": 12, "class": "session"})
    b.event(1_002, (13, "WARN"), None, "relay: a line", None, None, {},
            {"logger.name": "aiomoqt.relay"}, kind=LOG)
    b.client_report(1_003, b'{"sets":[]}', 3, 0xABABABABABABABAB)
    m = b.metrics(1_004, 7, 12.5)
    t = m.table(_ALL_TYPES)
    t.add((True, -5, 5, 2.5, b.strings.id("x"),
           b.strings.list_id(("k",), ["a", "b"])))
    t.end()
    m.end()
    return b.finish()


# -- the format ---------------------------------------------------------

def test_every_record_type_reads_back():
    w = Writer()
    data, n = _one_of_each(w)
    assert n == 5 and w.seq == 5
    got = read(_stream((data, n), attributes={
        "service.name": "aiomoqt-relay", "relay.started": 1797800000250}))
    assert [r.kind for r in got] == ["stream", "event", "log",
                                     "client-report", "metrics"]
    # The strings record is the batch's first: the others follow it.
    assert [r.seq for r in got] == [0, 2, 3, 4, 5]
    stream, event, log, report, metrics = got
    assert stream.body == {
        "version": 1, "boot_id": "0011223344556677",
        "started": 1797800000.25,
        "attributes": {"service.name": "aiomoqt-relay",
                       "relay.started": 1797800000250}}
    assert event == (
        "event", 2, 1_001, {
            "severity": 9, "severity_text": "INFO", "name": "SETUP",
            "body": None, "trace_id": "ab" * 16, "span_id": "cd" * 8,
            "common": {"session": 3, "transport": "quic",
                       "peer_trunc": "10.0.0.0/24"},
            "attributes": {"status": "ok", "latency_ms": 12,
                           "class": "session"}})
    assert log.body["name"] is None and log.body["body"] == "relay: a line"
    assert log.body["common"] == {}
    assert report.body == {"session": 3, "session_uid": "abababababababab",
                           "body": b'{"sets":[]}'}
    assert metrics.time_ns == 1_004
    assert metrics.body == {"sample": 7, "t": 12.5, "tables": {"all": {
        "columns": ["b", "i", "u", "f", "s", "l"],
        "rows": [[True, -5, 5, 2.5, "x", ["a", "b"]]]}}}


def test_edge_values_read_back():
    w = Writer()
    b = w.batch(0)
    big = 1 << 70
    attrs = {
        "min": -(1 << 63), "max": (1 << 63) - 1, "big": big, "neg": -big,
        "zero": 0, "t": True, "f": False, "order": _Order.ASCENDING,
        "inf": math.inf, "negzero": -0.0, "empty": "", "uni": "ünï ☃",
        "lone": "a\udc80b", "dropped": None, "other": ("x", 1)}
    b.event(0, (1, "TRACE"), "", "", None, None, {}, attrs)
    b.client_report(1, b"", None, None)
    b.client_report(2, b"\xff\x00" * 1000, -1, 0)
    m = b.metrics(3, 0, 0.0)
    t = m.table(_ALL_TYPES)
    t.add((None, None, None, None, None, None))
    t.add((False, -(1 << 63) + 1, (1 << 64) - 2, -math.inf, NULL_ID,
           NULL_ID))
    # What does not fit is null; ints stand in for floats.
    t.add((0, 1 << 64, -1, 3, None, None))
    t.end()
    m.table(Table("empty", (("x", "q"),))).end()
    m.table(Table("no columns", ())).end()
    m.end()
    event, empty, binary, metrics = read(_stream(b.finish()))[1:]
    a = event.body["attributes"]
    assert "dropped" not in a
    assert {k: a[k] for k in ("min", "max", "big", "neg", "zero")} == {
        "min": -(1 << 63), "max": (1 << 63) - 1, "big": big, "neg": -big,
        "zero": 0}
    assert a["t"] is True and a["f"] is False and a["order"] == 1
    assert type(a["order"]) is int
    assert a["inf"] == math.inf and math.copysign(1, a["negzero"]) == -1
    assert (a["empty"], a["uni"], a["lone"]) == ("", "ünï ☃", "a\\udc80b")
    assert a["other"] == "('x', 1)"
    assert (event.body["name"], event.body["body"]) == ("", "")
    assert empty.body == {"session": None, "session_uid": None, "body": b""}
    assert binary.body["session"] == -1
    assert binary.body["session_uid"] == "0" * 16
    assert binary.body["body"] == b"\xff\x00" * 1000
    tables = metrics.body["tables"]
    assert tables["all"]["rows"] == [
        [None] * 6,
        [False, -(1 << 63) + 1, (1 << 64) - 2, -math.inf, None, None],
        [False, None, None, 3.0, None, None]]
    assert tables["empty"] == {"columns": ["x"], "rows": []}
    assert tables["no columns"] == {"columns": [], "rows": []}


def test_a_nan_float_column_reads_as_null():
    b = Writer().batch(0)
    m = b.metrics(0, 0, 0.0)
    t = m.table(Table("t", (("f", "d"),)))
    t.add((math.nan,))
    t.end()
    m.end()
    assert read(_stream(b.finish()))[1].body["tables"]["t"]["rows"] == [
        [None]]


def test_rows_by_column():
    table = {"columns": ["a", "b"], "rows": [[1, "x"], [2, None]]}
    assert rows(table) == [{"a": 1, "b": "x"}, {"a": 2, "b": None}]


def test_a_stream_read_in_any_pieces_reads_the_same():
    w = Writer()
    data = _stream(_one_of_each(w), _one_of_each(w))
    whole = read(data)
    for size in (1, 3, 7, 64, 1000):
        reader, got = Reader(), []
        for i in range(0, len(data), size):
            got += reader.feed(data[i:i + size])
        reader.close()
        assert got == whole, size
    assert [r.seq for r in whole if r.kind != "stream"] == [
        2, 3, 4, 5, 7, 8, 9, 10]


def test_truncated_input_is_an_error():
    data = _stream(_one_of_each(Writer()))
    for cut in (2, 12, 40, len(data) - 1):
        reader = Reader()
        reader.feed(data[:cut])
        with pytest.raises(RecordError, match="truncated"):
            reader.close()
    with pytest.raises(RecordError, match="truncated"):
        read(data[:-3])


def _framed(kind, body, seq=1, length=None):
    if length is None:
        length = rr.RECORD_HEAD - 4 + len(body)
    return struct.pack("<IBBQQ", length, kind, 0, seq, 0) + body


@pytest.mark.parametrize("length", [0, rr.RECORD_HEAD - 5,
                                    rr.MAX_RECORD - 3, 0xFFFFFFFF])
def test_a_length_out_of_range_is_an_error(length):
    data = Writer.header(BOOT, 0.0) + _framed(EVENT, b"", length=length)
    with pytest.raises(RecordError, match="out of range"):
        Reader().feed(data)


def test_a_reader_takes_records_up_to_its_limit():
    data = Writer.header(BOOT, 0.0) + _framed(99, b"x" * 100)
    assert Reader().feed(data)[1:] == []
    with pytest.raises(RecordError, match="out of range"):
        Reader(max_record=rr.RECORD_HEAD + 50).feed(data)


@pytest.mark.parametrize("data, error", [
    (b"XXXX" + bytes(20), "not a record stream"),
    (b"AMRX", "not a record stream"),
    (struct.pack("<4sHHI", MAGIC, 2, 0, 0), "version 2"),
    (struct.pack("<4sHHI", MAGIC, 0, 0, 0), "version 0"),
    (struct.pack("<4sHHI", MAGIC, 1, 0, rr.MAX_HEADER + 1), "out of range"),
    (struct.pack("<4sHHI", MAGIC, 1, 0, 4) + b"abcd", "malformed"),
])
def test_a_stream_that_is_not_ours_is_an_error(data, error):
    with pytest.raises(RecordError, match=error):
        Reader().feed(data)


def test_an_unknown_record_type_is_skipped():
    w = Writer()
    first, _ = _one_of_each(w)
    # A later version's record between two batches, numbered in turn.
    unknown = _framed(42, b"new" * 10, seq=w.seq + 1)
    w.seq += 1
    last, _ = _one_of_each(w)
    reader = Reader()
    got = reader.feed(Writer.header(BOOT, 0.0) + first + unknown + last)
    reader.close()
    assert reader.skipped == 1 and reader.gaps == 0 and reader.bad == 0
    assert [r.kind for r in got].count("event") == 2


@pytest.mark.parametrize("kind, body", [
    # A string the table does not hold.
    (EVENT, struct.pack("<BIII", 9, 5000, NULL_ID, NULL_ID) + b"\0\0"
     + struct.pack("<HH", 0, 0)),
    # Bytes left after the attributes.
    (LOG, struct.pack("<BIII", 9, NULL_ID, NULL_ID, NULL_ID) + b"\0\0"
     + struct.pack("<HH", 0, 0) + b"x"),
    # An attribute with an unknown tag.
    (EVENT, struct.pack("<BIII", 9, NULL_ID, NULL_ID, NULL_ID) + b"\0\0"
     + struct.pack("<HH", 0, 1) + struct.pack("<IB", 0, 77)),
    # A trace id longer than the record.
    (EVENT, struct.pack("<BIII", 9, NULL_ID, NULL_ID, NULL_ID) + b"\x40"),
    (CLIENT_REPORT, b"short"),
    # Rows past the record.
    (METRICS, struct.pack("<QdH", 0, 0.0, 1) + struct.pack("<IH", 0, 1)
     + struct.pack("<IB", 0, ord("q")) + struct.pack("<I", 10) + bytes(8)),
    # A column type no version has.
    (METRICS, struct.pack("<QdH", 0, 0.0, 1) + struct.pack("<IH", 0, 1)
     + struct.pack("<IB", 0, ord("z")) + struct.pack("<I", 0)),
])
def test_a_record_that_does_not_decode_is_skipped(kind, body):
    strings = struct.pack("<I", 1) + struct.pack("<I", 1) + b"a"
    data = (Writer.header(BOOT, 0.0) + _framed(rr.STRINGS, strings, 1)
            + _framed(kind, body, 2) + _framed(CLIENT_REPORT, struct.pack(
                "<qBQ", 1, 0, 0) + b"ok", 3))
    reader = Reader()
    got = reader.feed(data)
    assert reader.bad == 1 and reader.error.startswith(rr.KINDS[kind])
    assert [r.kind for r in got] == ["stream", "client-report"]


@pytest.mark.parametrize("body", [
    struct.pack("<I", 1) + struct.pack("<I", rr.LIST_BIT | 1)
    + struct.pack("<I", 0),
    struct.pack("<I", 1) + struct.pack("<I", 50) + b"abc",
    struct.pack("<I", 0) + b"x",
])
def test_a_bad_string_table_leaves_none(body):
    """A list entry naming itself, a string past the record, bytes after
    the table: the records after it until the next table are bad."""
    good = struct.pack("<I", 1) + struct.pack("<I", 1) + b"a"
    event = (struct.pack("<BIII", 9, 0, NULL_ID, NULL_ID) + b"\0\0"
             + struct.pack("<HH", 0, 0))
    data = (Writer.header(BOOT, 0.0) + _framed(rr.STRINGS, good, 1)
            + _framed(rr.STRINGS, body, 2) + _framed(EVENT, event, 3)
            + _framed(rr.STRINGS, good, 4) + _framed(EVENT, event, 5))
    reader = Reader()
    got = reader.feed(data)
    assert reader.bad == 2
    assert [(r.kind, r.seq) for r in got] == [("stream", 0), ("event", 5)]


# -- sequence -----------------------------------------------------------

def test_a_lost_batch_reads_as_a_gap():
    w = Writer()
    first, lost, last = _one_of_each(w), _one_of_each(w), _one_of_each(w)
    reader = Reader()
    got = reader.feed(_stream(first, last))
    gaps = [r for r in got if r.kind == "gap"]
    assert gaps == [("gap", 11, 0, {"after": 5, "missing": 5})]
    assert (reader.gaps, reader.missing) == (1, lost[1])
    # The batch after the gap reads whole: it opens with its strings.
    assert [r.kind for r in got].count("event") == 2 and reader.bad == 0


def test_records_after_a_lost_string_table_are_not_read_with_the_old_one():
    w = Writer()
    first, (data, _) = _one_of_each(w), _one_of_each(w)
    # The second batch's strings record goes missing.
    (length,) = struct.unpack_from("<I", data)
    reader = Reader()
    got = reader.feed(_stream(first) + data[4 + length:])
    assert [r.kind for r in got[5:]] == ["gap", "client-report"]
    assert reader.bad == 3 and reader.missing == 1


def test_a_sequence_going_back_is_counted():
    w = Writer()
    first = _one_of_each(w)
    w.seq = 0
    again = _one_of_each(w)
    reader = Reader()
    reader.feed(_stream(first, again))
    assert reader.reordered == 1 and reader.gaps == 0 and reader.bad == 0


def test_an_unfinished_batch_takes_no_numbers():
    w = Writer()
    b = w.batch(0)
    b.client_report(0, b"x", 1, None)
    del b
    data, n = _one_of_each(w)
    reader = Reader()
    got = reader.feed(_stream((data, n)))
    # Its strings record is 1.
    assert [r.seq for r in got] == [0, 2, 3, 4, 5] and reader.gaps == 0


# -- the string table ---------------------------------------------------

def test_each_string_is_in_a_batch_once():
    w = Writer()
    b = w.batch(0)
    common = {"session": 1, "namespace": "live", "track": "video"}
    for i in range(50):
        b.event(i, (9, "INFO"), "SUBSCRIBE", None, None, None, common,
                {"track": "video", "status": "ok", "req": i})
    m = b.metrics(0, 0, 0.0)
    t = m.table(Table("tracks", (("namespace", "S"), ("name", "s"))))
    for _ in range(3):
        t.add((b.strings.list_id(("live",), ["live"]),
               b.strings.id("video")))
    t.end()
    m.end()
    entries = b.strings.entries
    texts = [e[4:] for e in entries if not
             struct.unpack_from("<I", e)[0] & rr.LIST_BIT]
    assert len(texts) == len(set(texts))
    assert texts.count(b"video") == 1 and b"SUBSCRIBE" in texts
    data, _ = b.finish()
    assert data.count(b"SUBSCRIBE") == 1 and data.count(b"video") == 1
    got = read(_stream((data, 0)))
    assert all(r.body["common"] == common for r in got
               if r.kind == "event")
    assert got[-1].body["tables"]["tracks"]["rows"] == [
        [["live"], "video"]] * 3


def test_each_batch_has_its_own_table():
    w = Writer()
    b1 = w.batch(0)
    b1.event(0, (9, "INFO"), "A", None, None, None, {}, {"k": "one"})
    b2 = w.batch(0)
    b2.event(0, (9, "INFO"), "B", None, None, None, {}, {"k": "two"})
    got = read(_stream(b1.finish(), b2.finish()))
    assert [(r.body["name"], r.body["attributes"]) for r in got[1:]] == [
        ("A", {"k": "one"}), ("B", {"k": "two"})]


def test_common_attributes_are_packed_once_per_batch_unless_replaced():
    b = Writer().batch(0)
    common = {"session": 1}
    b.event(0, (9, "INFO"), "A", None, None, None, common, {})
    b.event(0, (9, "INFO"), "B", None, None, None, common, {})
    assert len(b._common) == 1
    # Replaced, as an observer does: packed again.
    common = {**common, "version": 22}
    b.event(0, (9, "INFO"), "C", None, None, None, common, {})
    got = read(_stream(b.finish()))
    assert [r.body["common"] for r in got[1:]] == [
        {"session": 1}, {"session": 1}, {"session": 1, "version": 22}]


# -- sinks and the runner -----------------------------------------------

class _Kept(Sink):
    def __init__(self, name=None):
        super().__init__(name)
        self.got = []
        self.flushed = self.closed = 0

    def take(self, records):
        self.got.extend(records)

    def flush(self):
        self.flushed += 1

    def close(self):
        self.closed += 1


class _Broken(_Kept):
    name = "broken"

    def take(self, records):
        raise RuntimeError("down")

    def flush(self):
        raise RuntimeError("down")


def _batches(n):
    w = Writer()
    header = Writer.header(BOOT, 0.0)
    return header, [_one_of_each(w) for _ in range(n)]


def test_deliver_counts():
    kept, broken = _Kept(), _Broken()
    assert deliver(kept, [1, 2, 3]) and kept.taken == 3
    assert not deliver(broken, [1, 2]) and broken.failed == 2
    assert broken.counters() == {"taken": 0, "dropped": 0, "failed": 2}


def test_a_failing_sink_fails_alone(caplog):
    caplog.set_level(logging.DEBUG, logger="aiomoqt.relay")
    relay.logger.addHandler(caplog.handler)
    try:
        header, batches = _batches(3)
        kept, broken = _Kept(), _Broken()
        runner = InlineRunner([broken, kept], flush_s=0.01)
        runner.start(header)
        for data, n in batches:
            runner.put(data, n)
        runner.close(5)
    finally:
        relay.logger.removeHandler(caplog.handler)
    assert [r.kind for r in kept.got].count("metrics") == 3
    assert kept.taken == len(kept.got) == 1 + 3 * 4
    assert kept.closed == 1 and kept.flushed >= 1
    assert broken.failed == kept.taken and broken.taken == 0
    warned = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warned) == 1 and "sink broken: take failed" in (
        warned[0].getMessage())
    assert broken.failures > 1


def test_the_runner_drops_the_oldest_past_its_bounds():
    header, batches = _batches(5)
    kept = _Kept()
    runner = InlineRunner([kept], max_batches=2)
    # Not started: nothing is taken while the batches are put.
    for data, n in batches:
        runner.put(data, n)
    assert (runner.dropped_batches, runner.dropped_records) == (3, 15)
    assert kept.dropped == 15 and runner.queued == 2
    runner.start(header)
    runner.close(5)
    kinds = [r.kind for r in kept.got]
    assert kinds[:2] == ["stream", "gap"]
    assert kept.got[1].body == {"after": 0, "missing": 15}
    assert kinds.count("metrics") == 2

    size = len(batches[0][0])
    runner = InlineRunner([], max_bytes=size * 2)
    for data, n in batches:
        runner.put(data, n)
    assert runner.dropped_batches == 3 and runner.queued == 2


def test_the_runner_goes_on_after_input_it_cannot_read(caplog):
    header, batches = _batches(2)
    kept = _Kept()
    runner = InlineRunner([kept])
    runner.put(b"\0\0\0\0junk", 1)
    runner.put(*batches[1])
    runner.start(header)
    runner.close(5)
    assert runner.decode_errors == 1
    assert [r.kind for r in kept.got].count("metrics") == 1


def test_close_does_not_wait_past_its_timeout():
    release = threading.Event()

    class Slow(_Kept):
        def take(self, records):
            release.wait(5)

    header, batches = _batches(1)
    runner = InlineRunner([Slow()])
    runner.start(header)
    runner.put(*batches[0])
    t0 = time.monotonic()
    runner.close(0.2)
    assert time.monotonic() - t0 < 2
    release.set()


# -- the file sink ------------------------------------------------------

def _lines(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_the_file_sink_writes_a_line_per_record(tmp_path):
    path = tmp_path / "records.jsonl"
    header, batches = _batches(2)
    sink = FileSink(str(path))
    runner = InlineRunner([sink])
    runner.start(header)
    for b in batches:
        runner.put(*b)
    runner.close(5)
    assert stat.S_IMODE(os.stat(path).st_mode) & 0o007 == 0
    lines = _lines(path)
    assert [x["type"] for x in lines] == ["stream"] + [
        "event", "log", "client-report", "metrics"] * 2
    assert lines[0]["boot_id"] == "0011223344556677"
    assert lines[1]["name"] == "SETUP" and lines[1]["seq"] == 2
    assert lines[3]["body"] == '{"sets":[]}'
    assert lines[3]["session_uid"] == "abababababababab"
    assert lines[4]["tables"]["all"]["rows"] == [
        [True, -5, 5, 2.5, "x", ["a", "b"]]]
    assert sink.taken == len(lines)


def test_the_file_sink_writes_what_json_cannot_hold(tmp_path):
    from aiomoqt.relay_records import Record as R
    path = tmp_path / "r.jsonl"
    sink = FileSink(str(path))
    sink.take([
        R("client-report", 1, 0, {"session": 1, "session_uid": None,
                                  "body": b"\xff\xfe"}),
        R("metrics", 2, 0, {"sample": 1, "t": 0.0, "tables": {"t": {
            "columns": ["f"], "rows": [[math.inf]]}}})])
    sink.close()
    report, metrics = _lines(path)
    assert "body" not in report and report["body_base64"] == "//4="
    assert metrics["tables"]["t"]["rows"] == [[None]]


def test_the_file_sink_rotates(tmp_path):
    path = tmp_path / "records.jsonl"
    header, batches = _batches(12)
    sink = FileSink(str(path), max_bytes=1500, backups=2)
    runner = InlineRunner([sink])
    runner.start(header)
    for b in batches:
        runner.put(*b)
    runner.close(5)
    names = sorted(p.name for p in tmp_path.iterdir())
    assert names == ["records.jsonl", "records.jsonl.1", "records.jsonl.2"]
    assert sink.rotations > 2
    for name in names:
        lines = _lines(tmp_path / name)
        assert lines[0]["type"] == "stream"
        assert (tmp_path / name).stat().st_size <= 1500 or len(lines) <= 2
    newest = _lines(path)
    older = _lines(tmp_path / "records.jsonl.1")
    assert newest[1]["seq"] > older[-1]["seq"]
    assert sink.failed == 0

    # Appends to a file there before, as a relay restarted.
    again = FileSink(str(path), max_bytes=1 << 20)
    again.take([rr.Record("gap", 99, 0, {"after": 1, "missing": 2})])
    again.close()
    assert _lines(path)[-1]["seq"] == 99


# -- the relay's recorder -----------------------------------------------

class _Out:
    """A runner that keeps the stream."""

    def __init__(self):
        self.data = b""
        self.counts = []
        self.closed = False

    def start(self, header):
        self.data = header + self.data

    def put(self, data, n):
        self.data += data
        self.counts.append(n)

    def close(self, timeout=0):
        self.closed = True

    def records(self):
        return read(self.data)


def _recorder(**kw):
    out = _Out()
    rec = Recorder(out, **kw)
    rec.open("0011223344556677", 1797800000.0, {"service.name": "x"})
    return rec, out


def test_the_tables_name_the_sample_fields():
    """A field the sampler adds or renames shows here first."""
    def names(table):
        return [c for c, _ in table.columns]
    assert names(relay_recorder.RELAY) == [
        *RelayRec._fields, *HealthRec._fields[1:], "resident_memory",
        "cpu_capacity", "analytics_level", "records_sent", "records_dropped",
        "records_batches_sent", "records_batches_dropped",
        "records_helper_restarts"]
    path = len(relay_recorder.PATH_COLUMNS)
    assert names(relay_recorder.SESSIONS) == [
        *SessionRec._fields[:-path], *relay_recorder.PATH_COLUMNS]
    track = set(TrackRec._fields) - {"key", "names", "first", "largest",
                                      "feeds"}
    assert set(names(relay_recorder.TRACKS)) == track | {
        "namespace", "name", "largest_group", "largest_object", "gone"}
    sub = set(DownRec._fields) - {"key", "largest_sent", "fixed",
                                  "stall_time"}
    assert set(names(relay_recorder.SUBSCRIPTIONS)) == sub | {
        "track", "largest_group", "largest_object", "stall_time_s"}


def test_duration_columns_name_their_unit():
    cols = {t.name: {c for c, _ in t.columns} for t in (
        relay_recorder.SESSIONS, relay_recorder.TRACKS,
        relay_recorder.SUBSCRIPTIONS, relay_recorder.LINKS)}
    assert {"rtt_ms", "rtt_min_ms", "rtt_max_ms"} <= cols["sessions"]
    assert "cache_s" in cols["tracks"]
    assert {"stalled_s", "stall_time_s"} <= cols["subscriptions"]
    assert "rtt_ms" in cols["links"]
    assert not {"rtt", "rtt_min", "rtt_max", "cache_seconds",
                "stall_time"} & set().union(*cols.values())


@pytest.fixture
def fake_tables(monkeypatch):
    monkeypatch.setattr(relay, "_sessions", {})
    monkeypatch.setattr(relay, "_tracks", {})
    monkeypatch.setattr(relay, "_announced", {})
    monkeypatch.setattr(relay, "_upstream_urls", [])
    monkeypatch.setattr(relay, "_fabric", None)

    def add(number, session, addr=None):
        relay._sessions[id(session)] = {
            "session": session, "since": 100.0 + number, "id": number,
            "addr": addr, "ns": set()}
        return session
    return add


def _sample(fake_tables, monkeypatch):
    a = fake_tables(1, _fake_session(uid=0xABCDEF0123456789),
                    ("203.0.113.7", 4433))
    b = fake_tables(2, _fake_session(uid=5, wt=True), ("2001:db8::1", 443))
    monkeypatch.setattr(relay, "_path_quality", lambda s: {
        "rtt": 20_000 if s is a else None, "cwin": 1 << 40, "lost": 3})
    video = relay._tracks[((b"live", b"show"), b"video")] = _track(
        (a, _lane(objects=4, bytes=400, shed=1)), (b, None))
    video.largest, video._objects_in = (7, 3), 70
    video.downstream[0].largest_sent = (6, 2)
    video.downstream[0].group_order = _Order.ASCENDING
    video.downstream[1].request_id = 4
    relay._tracks[((b"live", b"show"), b"au\xffdio")] = _track(
        (a, _lane(objects=1)))
    relay._announced[(b"live", b"show")] = [a]
    return a, b, RelaySampler(relay).take()


def test_a_sample_reads_back_as_tables(fake_tables, monkeypatch):
    monkeypatch.setattr(relay, "_client_reports", SimpleNamespace(
        drops=lambda s: (2, 1, 0) if relay._sessions[id(s)]["id"] == 1
        else (None, None, None)))
    a, b, sample = _sample(fake_tables, monkeypatch)
    sample.links = [LinkRec("upstream", 1, 3, "up", 0.025, 10, 20),
                    LinkRec("moq-fabric", 7, 4, "up", None, 5, None)]
    rec, out = _recorder(client_address="full")
    data, n = rec.metrics_now(sample, (123, 4.5, 2))
    out.put(data, n)
    (metrics,) = [r for r in out.records() if r.kind == "metrics"]
    assert metrics.body["sample"] == sample.seq
    assert metrics.time_ns == int(sample.wall * 1e9)
    t = {k: rows(v) for k, v in metrics.body["tables"].items()}
    assert set(t) == {"relay", "sessions", "tracks", "subscriptions",
                      "feeds", "links", "namespaces", "holders"}
    (r,) = t["relay"]
    assert (r["resident_memory"], r["cpu_capacity"],
            r["analytics_level"]) == (123, 4.5, 2)
    assert r["objects_sent"] == sample.health.objects_sent
    assert r["admission_open"] is True
    sessions = {s["sid"]: s for s in t["sessions"]}
    assert set(sessions) == {id(a), id(b)}
    sa, sb = sessions[id(a)], sessions[id(b)]
    assert (sa["n"], sa["listed"], sa["since"], sa["transport"]) == (
        1, True, 101.0, "quic")
    assert sb["transport"] == "wt" and sb["draft"] == 22
    assert (sa["addr"], sb["addr"]) == ("203.0.113.7", "2001:db8::1")
    assert (sa["rtt_ms"], sb["rtt_ms"], sa["cwin"], sa["lost"]) == (
        20.0, None, 1 << 40, 3)
    assert [(x["kind"], x["rtt_ms"]) for x in t["links"]] == [
        ("upstream", 25.0), ("moq-fabric", None)]
    assert sa["uid"] is None and sb["uid"] is None
    assert (sa["reports_too_fast"], sa["reports_too_big"],
            sa["reports_paused"]) == (2, 1, 0)
    assert (sb["reports_too_fast"], sb["reports_too_big"],
            sb["reports_paused"]) == (None, None, None)
    tracks = t["tracks"]
    assert [(x["namespace"], x["name"]) for x in tracks] == [
        (["live", "show"], "video"), (["live", "show"], "au\\xffdio")]
    assert (tracks[0]["largest_group"], tracks[0]["largest_object"]) == (
        7, 3)
    assert tracks[0]["objects_in"] == 70 and tracks[1]["gone"] is False
    assert tracks[1]["largest_group"] is None
    subs = t["subscriptions"]
    assert [(s["track"], s["sid"], s["request_id"]) for s in subs] == [
        (0, id(a), 0), (0, id(b), 4), (1, id(a), 0)]
    assert (subs[0]["lane"], subs[0]["objects"], subs[0]["bytes"],
            subs[0]["shed"]) == (True, 4, 400, 1)
    assert (subs[0]["largest_group"], subs[0]["largest_object"]) == (6, 2)
    assert subs[0]["group_order"] == 1 and subs[1]["group_order"] is None
    assert subs[1]["lane"] is False and subs[1]["queued"] == 0
    assert t["namespaces"] == [{"namespace": ["live", "show"],
                                "format": None}]
    assert t["holders"] == [{"namespace": 0, "sid": id(a)}]


def test_a_final_row_follows_the_live_rows_and_replaces_its_live_one(
        fake_tables, monkeypatch):
    monkeypatch.setattr(relay, "_client_reports", SimpleNamespace(
        drops=lambda s: (2, 1, 0)))
    a, b, _ = _sample(fake_tables, monkeypatch)
    sampler = RelaySampler(relay)
    sampler.session_ended(a, 3, "bye now")
    sample = sampler.take()
    # Met live too: its final row is its only one.
    assert id(a) in sample.sessions
    rec, out = _recorder()
    out.put(*rec.metrics_now(sample))
    (metrics,) = [r for r in out.records() if r.kind == "metrics"]
    sb, sa = rows(metrics.body["tables"]["sessions"])
    assert (sa["sid"], sb["sid"]) == (id(a), id(b))
    assert (sa["ended"], sa["error_code"], sa["reason"]) == (
        True, 3, "bye now")
    assert (sa["n"], sa["listed"], sa["since"], sa["rtt_ms"], sa["lost"]) == (
        1, True, 101.0, 20.0, 3)
    assert (sa["reports_too_fast"], sa["reports_too_big"],
            sa["reports_paused"]) == (2, 1, 0)
    assert (sb["ended"], sb["error_code"], sb["reason"]) == (
        False, None, None)
    # Reaped.
    del relay._sessions[id(a)]
    relay._tracks.clear()
    relay._announced.clear()
    out.put(*rec.metrics_now(sampler.take()))
    later = [r for r in out.records() if r.kind == "metrics"][-1]
    assert [s["sid"] for s in rows(later.body["tables"]["sessions"])] == [
        id(b)]


@pytest.mark.parametrize("address, shown", [
    ("full", ("203.0.113.7", "2001:db8::1")),
    ("prefix", ("203.0.113.0/24", "2001:db8::/48")),
    ("none", (None, None))])
@pytest.mark.parametrize("uid", [False, True])
def test_addresses_and_session_uids_as_configured(fake_tables, monkeypatch,
                                                  address, shown, uid):
    a, b, sample = _sample(fake_tables, monkeypatch)
    rec, out = _recorder(client_address=address, session_uid=uid)
    out.put(*rec.metrics_now(sample))
    rec.client_report(b"{}", 1, 0xABCDEF0123456789)
    rec.flush()
    metrics, report = [r for r in out.records()
                       if r.kind in ("metrics", "client-report")]
    sessions = {s["sid"]: s for s in rows(
        metrics.body["tables"]["sessions"])}
    assert (sessions[id(a)]["addr"], sessions[id(b)]["addr"]) == shown
    want = ("abcdef0123456789", "0000000000000005") if uid else (None, None)
    assert (sessions[id(a)]["uid"], sessions[id(b)]["uid"]) == want
    assert report.body["session_uid"] == want[0]


def _event(name, t, **attrs):
    return Record(t, (9, "INFO"), attrs, event=name,
                  common={"session": 1}, trace_id="ab" * 16,
                  span_id="cd" * 8)


def test_events_logs_and_reports_in_the_order_they_came():
    rec, out = _recorder()
    rec.put(_event("SETUP", 1, status="ok"))
    rec.put(Record(2, (13, "WARN"), {"logger.name": "x"}, body="a line"))
    rec.client_report(b'{"x":1}', 1, None)
    rec.put(_event("SESSION_END", 3, status="ok"))
    assert rec.flush() == 4 and rec.flush() == 0
    got = [r for r in out.records() if r.kind != "stream"]
    assert [(r.kind, r.body.get("name")) for r in got] == [
        ("event", "SETUP"), ("log", None), ("client-report", None),
        ("event", "SESSION_END")]
    assert got[1].body["body"] == "a line" and got[1].time_ns == 2
    assert (rec.batches, rec.records) == (1, 5)


def test_nothing_is_handed_on_before_open():
    out = _Out()
    rec = Recorder(out)
    rec.put(_event("SETUP", 1))
    assert rec.flush() == 0 and out.counts == []
    rec.open("00" * 8, 0.0, {})
    assert rec.flush() == 1 and out.counts == [2]


def test_flush_takes_at_most_its_limit():
    rec, out = _recorder()
    for i in range(10):
        rec.put(_event("SETUP", i))
    assert rec.flush(4) == 4 and rec.flush(4) == 4 and rec.flush(4) == 2
    assert out.counts == [5, 5, 3]


def test_waiting_items_past_the_bound_drop_the_oldest(monkeypatch, caplog):
    monkeypatch.setattr(relay_recorder, "MAX_PENDING", 5)
    rec, out = _recorder()
    for i in range(8):
        rec.put(_event("SETUP", i))
    assert rec.dropped == 3 and len(rec.pending) == 5
    rec.flush()
    assert [r.time_ns for r in out.records() if r.kind == "event"] == [
        3, 4, 5, 6, 7]


def test_an_item_that_cannot_be_packed_costs_only_itself():
    rec, out = _recorder()
    rec.put(_event("SETUP", 1))
    rec.put(Record(2, "not a severity", {}, event="BAD"))
    rec.put(_event("SESSION_END", 3))
    rec.flush()
    assert rec.failed == 1
    assert [r.body["name"] for r in out.records() if r.kind == "event"] == [
        "SETUP", "SESSION_END"]


def test_the_log_handler_takes_lines_from_its_level():
    rec, out = _recorder()
    log = logging.getLogger("test.relay.records")
    log.propagate = False
    handler = rec.log_handler(logging.INFO)
    log.addHandler(handler)
    log.setLevel(logging.DEBUG)
    try:
        log.debug("not taken")
        log.info("taken %d", 1)
        try:
            raise ValueError("boom")
        except ValueError:
            log.exception("failed")
    finally:
        log.removeHandler(handler)
    rec.flush()
    logs = [r.body for r in out.records() if r.kind == "log"]
    assert [x["body"] for x in logs] == ["taken 1", "failed"]
    assert logs[0]["severity_text"] == "INFO"
    assert logs[1]["attributes"]["exception.type"] == "ValueError"
    assert logs[1]["attributes"]["logger.name"] == "test.relay.records"


async def test_metrics_let_the_loop_in(fake_tables, monkeypatch):
    sessions = [fake_tables(i, _fake_session()) for i in range(300)]
    relay._tracks[((b"live",), b"t")] = _track(
        *((s, _lane()) for s in sessions))
    sample = RelaySampler(relay).take()
    monkeypatch.setattr(relay_recorder, "SLICE_S", 0.0)
    rec, out = _recorder()
    turns = 0

    async def count():
        nonlocal turns
        while True:
            turns += 1
            await asyncio.sleep(0)
    counter = asyncio.create_task(count())
    try:
        await rec.metrics(sample)
    finally:
        counter.cancel()
    assert turns >= 2 * 300 // relay_recorder.ROWS_PER_LOOK
    (metrics,) = [r for r in out.records() if r.kind == "metrics"]
    assert len(metrics.body["tables"]["subscriptions"]["rows"]) == 300
    assert rec.pack_s > 0
    # The same as packed at once.
    assert metrics.body == read(_stream(rec.metrics_now(sample)))[-1].body


async def test_a_failed_metrics_batch_costs_only_itself(fake_tables,
                                                        monkeypatch):
    fake_tables(1, _fake_session())
    sample = RelaySampler(relay).take()
    rec, out = _recorder()
    sample.sessions = None
    await rec.metrics(sample)
    assert rec.failed == 1 and out.counts == []
    rec.put(_event("SETUP", 1))
    rec.flush()
    assert [(r.kind, r.seq) for r in out.records()] == [
        ("stream", 0), ("event", 2)]


def test_close_hands_on_what_waits_and_closes_the_runner():
    rec, out = _recorder()
    rec.put(_event("SETUP", 1))
    rec.close()
    assert out.closed and out.counts == [2]
    rec.close()
    assert out.counts == [2]
