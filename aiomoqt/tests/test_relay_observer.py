"""aiomoqt-relay's records helper: the file it writes is the inline
runner's; the hop keeps its framing through partial writes, queues the
batches behind them up to a bound and drops the rest; the relay restarts a
helper that dies, after a gap and with a new stream, is never held up by
one that stops reading, and stops its helper at exit."""
import asyncio
import json
import logging
import os
import re
import signal
import socket
import threading
import time

import pytest

from aiomoqt import relay_records as rr
from aiomoqt.relay_records import Reader, Table, Writer, rows
from aiomoqt.relay_sinks import FileSink, InlineRunner
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.tools.relay_observer import ProcessRunner, observe
from aiomoqt.tools.relay_recorder import Recorder
from aiomoqt.utils.otlp import Record

from aiomoqt.tests._certs import requires_certs
from aiomoqt.tests._procs import stop
from aiomoqt.tests.test_relay_otlp import _relay, _visit
from aiomoqt.tests.test_relay_records import BOOT, _one_of_each

_BIG = Table("big", (("i", "q"),))


def _big(w, n=200_000):
    """A batch of one metrics record of `n` rows, 8 bytes each."""
    b = w.batch(1)
    m = b.metrics(1, 1, 0.0)
    t = m.table(_BIG)
    t.extend([(i,) for i in range(n)])
    t.end()
    m.end()
    return b.finish()


def _lines(path, strict=True):
    """The file's records, none if it is not there; with `strict` off,
    lines that do not parse (one cut short by a killed helper) aside."""
    out = []
    if not path.exists():
        return out
    for line in path.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            if strict:
                raise
    return out


def _event(name, t):
    return Record(t, (9, "INFO"), {}, event=name, common={"session": 1})


def _wait(ready, timeout=15.0):
    deadline = time.monotonic() + timeout
    while not ready():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.005)


async def _until(ready, timeout=15.0):
    async with asyncio.timeout(timeout):
        while not ready():
            await asyncio.sleep(0.01)


def _drain(runner):
    """poll() until nothing is left to send, as the relay's timer does."""
    _wait(lambda: runner.poll() or not runner.pending)


def _stopped(pid):
    """SIGSTOP `pid` and return once it has stopped."""
    os.kill(pid, signal.SIGSTOP)
    os.waitpid(pid, os.WUNTRACED)


@pytest.fixture
def relay_log(caplog):
    caplog.set_level(logging.DEBUG, logger="aiomoqt.relay")
    relay.logger.addHandler(caplog.handler)
    yield caplog
    relay.logger.removeHandler(caplog.handler)


# -- the helper and the file --------------------------------------------

def test_the_helper_writes_what_the_inline_runner_writes(tmp_path):
    w = Writer()
    header = Writer.header(BOOT, 1797800000.5, {"service.name": "x"})
    batches = ([_one_of_each(w) for _ in range(3)] + [_big(w)]
               + [_one_of_each(w) for _ in range(3)])
    inline = tmp_path / "inline.jsonl"
    runner = InlineRunner([FileSink(str(inline))])
    runner.start(header)
    for b in batches:
        runner.put(*b)
    runner.close(5)

    path = tmp_path / "helper.jsonl"
    # A buffer smaller than the big batch: it goes in parts, by poll().
    helper = ProcessRunner(["--records-file", str(path)],
                           socket_bytes=1 << 16)
    helper.start(header)
    parts = 0
    for b in batches:
        parts += helper.pending > 0
        _drain(helper)
        helper.put(*b)
    _drain(helper)
    pid = helper.proc.pid
    _wait(lambda: path.exists() and path.stat().st_size)
    assert os.getpriority(os.PRIO_PROCESS, pid) == min(
        19, os.getpriority(os.PRIO_PROCESS, 0) + 19)
    helper.close(5)
    assert parts > 0
    assert (helper.batches, helper.dropped_batches) == (len(batches), 0)
    assert helper.records == sum(n for _, n in batches)
    assert path.read_text() == inline.read_text()
    assert [x["type"] for x in _lines(path)].count("metrics") == 7


class _Sock:
    """A socket that takes `room` bytes, then would block."""

    def __init__(self):
        self.room = 0
        self.got = bytearray()
        self.closed = False

    def send(self, data):
        n = min(len(data), self.room)
        if not n:
            raise BlockingIOError
        self.got += data[:n]
        self.room -= n
        return n

    def fileno(self):
        return -1

    def close(self):
        self.closed = True


class _Proc:
    pid = 4242

    def __init__(self, code=None):
        self.code = code

    def poll(self):
        return self.code

    def kill(self):
        self.code = -9

    def wait(self, timeout=None):
        return self.code


@pytest.mark.parametrize("cut", [1, 4, rr.RECORD_HEAD + 1, -1])
def test_a_partial_write_keeps_its_rest_and_the_framing(cut):
    w = Writer()
    header = Writer.header(BOOT, 0.0)
    b1, b2, b3, b4, b5, b6 = (_one_of_each(w) for _ in range(6))
    size = len(b1[0])
    sock = _Sock()
    # Room for what is being sent and one batch behind it.
    runner = ProcessRunner([], max_backlog=2 * size - 1,
                           spawn=lambda *a: (_Proc(), sock))
    sock.room = 10
    runner.start(header)
    assert runner.pending == len(header) - 10
    runner.put(*b1)
    assert runner.pending == len(header) - 10 + size
    runner.put(*b2)
    sent = cut % size
    sock.room = len(header) - 10 + size + sent
    runner.put(*b3)
    assert runner.pending == size - sent
    runner.put(*b4)
    runner.put(*b5)
    assert runner.pending == 2 * size - sent
    sock.room = 1 << 20
    runner.put(*b6)
    assert runner.pending == 0
    assert (runner.batches, runner.records) == (4, 4 * b1[1])
    assert (runner.dropped_batches, runner.dropped_records) == (
        2, b2[1] + b5[1])

    reader = Reader()
    got = reader.feed(bytes(sock.got))
    reader.close()
    assert reader.bad == 0 and reader.skipped == 0
    batch = ["event", "log", "client-report", "metrics"]
    assert [r.kind for r in got] == (["stream"] + batch + ["gap"]
                                     + batch * 2 + ["gap"] + batch)
    assert got[5].body == {"after": 5, "missing": 5}
    assert got[14].body == {"after": 20, "missing": 5}


def test_what_waits_when_the_helper_dies_is_dropped():
    w = Writer()
    b1, b2, b3 = (_one_of_each(w) for _ in range(3))
    afters, socks, procs = [], [], []

    def spawn(args, after, size):
        afters.append(after)
        socks.append(_Sock())
        procs.append(_Proc())
        socks[-1].room = 1 << 20
        return procs[-1], socks[-1]
    runner = ProcessRunner([], restart_s=(0.01, 0.01), spawn=spawn)
    runner.start(Writer.header(BOOT, 0.0))
    runner.put(*b1)
    socks[0].room = 3
    runner.put(*b2)
    runner.put(*b3)
    procs[0].code = -9
    runner.poll()
    assert runner.pending == 0 and socks[0].closed
    assert (runner.batches, runner.dropped_batches) == (1, 2)
    _wait(lambda: runner.poll() or runner.proc is not None)
    # The new helper reads on from the last batch sent whole.
    assert afters == [0, b1[1]]
    runner.close(1)


def test_a_helper_that_does_not_start_is_tried_again(relay_log):
    tries = []

    def spawn(args, after, size):
        tries.append(after)
        if len(tries) < 4:
            raise OSError("no processes")
        return _Proc(), _Sock()
    runner = ProcessRunner([], restart_s=(0.01, 0.04), spawn=spawn)
    runner.start(b"")
    runner.put(*_one_of_each(Writer()))
    _wait(lambda: runner.poll() or runner.proc is not None)
    assert len(tries) == 4 and runner.dropped_batches == 1
    assert runner.restarts == 0
    waits = re.findall(r"restarting in (\S+) s", relay_log.text)
    assert waits == ["0.01", "0.02", "0.04"]
    assert "helper did not start: no processes" in relay_log.text

    # Exits back to back wait longer each time, up to the longest.
    for _ in range(3):
        runner.proc.code = 1
        runner.poll()
        _wait(lambda: runner.poll() or runner.proc is not None)
    waits = re.findall(r"restarting in (\S+) s", relay_log.text)
    assert waits[3:] == ["0.04", "0.04", "0.04"]
    # One that ran the longest wait is restarted after the first again.
    time.sleep(0.05)
    runner.proc.code = 1
    runner.poll()
    assert re.findall(r"restarting in (\S+) s", relay_log.text)[-1] == "0.01"
    assert "helper pid 4242 exited with code 1" in relay_log.text
    assert runner.restarts == 3
    assert "helper pid 4242 started, restart 3" in relay_log.text


def _pair():
    ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    return ours, theirs


def test_the_helper_flushes_and_closes_at_the_end(tmp_path):
    path = tmp_path / "r.jsonl"
    ours, theirs = _pair()
    done = []
    sink = FileSink(str(path))
    t = threading.Thread(target=lambda: done.append(
        observe(theirs, [sink], flush_s=60)))
    t.start()
    w = Writer()
    w.seq = 41
    batches = [_one_of_each(w) for _ in range(3)]
    ours.sendall(Writer.header(BOOT, 0.0))
    for data, _ in batches:
        ours.sendall(data)
    _wait(lambda: sink.taken == 2 + 3 * 4)
    assert path.stat().st_size == 0
    ours.close()
    t.join(5)
    assert done == [0] and sink._file is None
    lines = _lines(path)
    assert [x["type"] for x in lines] == ["stream", "gap"] + [
        "event", "log", "client-report", "metrics"] * 3
    assert lines[1]["after"] == 0 and lines[1]["missing"] == 41


def test_the_helper_takes_up_after_the_last_record_sent(tmp_path):
    path = tmp_path / "r.jsonl"
    ours, theirs = _pair()
    w = Writer()
    w.seq = 41
    ours.sendall(Writer.header(BOOT, 0.0) + _one_of_each(w)[0])
    ours.close()
    assert observe(theirs, [FileSink(str(path))], after=41) == 0
    assert [x["type"] for x in _lines(path)] == [
        "stream", "event", "log", "client-report", "metrics"]


def test_the_helper_stops_on_a_stream_it_cannot_read(tmp_path, relay_log):
    path = tmp_path / "r.jsonl"
    ours, theirs = _pair()
    ours.sendall(Writer.header(BOOT, 0.0) + b"\0\0\0\0junk")
    assert observe(theirs, [FileSink(str(path))]) == 2
    ours.close()
    # Read in one piece with the junk, the header may go with it.
    assert [x["type"] for x in _lines(path)] in ([], ["stream"])
    assert "out of range" in relay_log.text

    # A stream that ends inside a record: what came before it is kept.
    ours, theirs = _pair()
    data, _ = _one_of_each(Writer())
    ours.sendall(Writer.header(BOOT, 0.0) + data + data[:9])
    ours.close()
    assert observe(theirs, [FileSink(str(path))]) == 0
    assert "stream ended: truncated" in relay_log.text
    assert [x["type"] for x in _lines(path)][-5:] == [
        "stream", "event", "log", "client-report", "metrics"]


def test_a_new_file_starts_on_a_line_of_its_own(tmp_path):
    path = tmp_path / "r.jsonl"
    path.write_text('{"type":"stream"}\n{"type":"me')
    sink = FileSink(str(path))
    sink.take([rr.Record("gap", 9, 0, {"after": 1, "missing": 7})])
    sink.close()
    assert _lines(path, strict=False) == [
        {"type": "stream"},
        {"type": "gap", "seq": 9, "time_ns": 0, "after": 1, "missing": 7}]


# -- supervision --------------------------------------------------------

def _recorder(path, **kw):
    runner = ProcessRunner(["--records-file", str(path)], **kw)
    rec = Recorder(runner)
    rec.open("0011223344556677", 1797800000.0, {})
    return rec, runner


async def test_a_helper_that_dies_is_restarted_after_a_gap(tmp_path,
                                                         relay_log):
    path = tmp_path / "r.jsonl"
    rec, runner = _recorder(path, restart_s=(0.3, 1.0))
    task = asyncio.create_task(rec.run())
    try:
        rec.put(_event("SETUP", 1))
        await _until(lambda: path.exists() and "SETUP" in path.read_text())
        first = runner.proc.pid
        os.kill(first, signal.SIGKILL)
        await _until(lambda: runner.proc is None)
        rec.put(_event("SUBSCRIBE", 2))
        await _until(lambda: runner.dropped_batches == 1)
        await _until(lambda: runner.proc is not None)
        rec.put(_event("SESSION_END", 3))
        await _until(lambda: runner.batches == 2)
    finally:
        task.cancel()
        rec.close(5)
    assert runner.restarts == 1 and runner.dropped_records == 2
    assert rec.counters() == (4, 2, 2, 1, 1)
    lines = _lines(path)
    kinds = [x["type"] for x in lines]
    assert kinds == ["stream", "event", "stream", "gap", "event"]
    assert lines[0] == lines[2]
    assert (lines[3]["after"], lines[3]["missing"]) == (2, 2)
    assert [x["name"] for x in lines if x["type"] == "event"] == [
        "SETUP", "SESSION_END"]
    text = relay_log.text
    assert f"helper pid {first} exited with signal 9; restarting in 0.3 s" \
        in text
    assert re.search(r"helper pid \d+ started, restart 1", text)


async def test_a_stopped_helper_never_holds_up_the_loop(tmp_path,
                                                        relay_log):
    path = tmp_path / "r.jsonl"
    size = len(_big(Writer(), 50_000)[0])
    # Room for the batch being sent and one behind it.
    rec, runner = _recorder(path, socket_bytes=1 << 16,
                            max_backlog=2 * size - 1)
    task = asyncio.create_task(rec.run())
    lag = [0.0]

    async def ticks():
        last = time.monotonic()
        while True:
            await asyncio.sleep(0.001)
            now = time.monotonic()
            lag[0] = max(lag[0], now - last)
            last = now
    try:
        await _until(lambda: runner.proc and not runner.pending)
        # Packed ahead: packing is the loop's work, not the hop's.
        batches = [_big(rec.writer, 50_000) for _ in range(10)]
        pid = runner.proc.pid
        _stopped(pid)
        ticker = asyncio.create_task(ticks())
        puts = []
        for data, n in batches:
            t0 = time.monotonic()
            runner.put(data, n)
            puts.append(time.monotonic() - t0)
            await asyncio.sleep(0.05)
        ticker.cancel()
        assert runner.pending > size and runner.batches == 0
        assert runner.dropped_batches == 8
        assert max(puts) < 0.05 and lag[0] < 0.25, (puts, lag)
        assert "helper not keeping up" in relay_log.text
        os.kill(pid, signal.SIGCONT)
        await _until(lambda: not runner.pending)
        rec.put(_event("SESSION_END", 3))
        await _until(lambda: runner.batches == 3)
    finally:
        task.cancel()
        rec.close(5)
    lines = _lines(path)
    assert [x["type"] for x in lines] == ["stream", "metrics", "metrics",
                                          "gap", "event"]
    assert len(lines[1]["tables"]["big"]["rows"]) == 50_000
    assert lines[3]["missing"] == 8 * 2


async def test_small_batches_behind_a_big_one_all_arrive(tmp_path):
    """A batch larger than the send buffer, then small ones put while it
    goes: they wait behind it, none dropped; and close() sends what still
    waits."""
    path = tmp_path / "r.jsonl"
    w = Writer()
    runner = ProcessRunner(["--records-file", str(path)],
                           socket_bytes=1 << 16)
    runner.start(Writer.header(BOOT, 0.0))
    await _until(lambda: not runner.pending)

    def wave():
        big = _big(w)
        runner.put(*big)
        runner.put(*_one_of_each(w))
        # The socket took a part of the big one: the small one waits.
        assert runner.pending > len(big[0]) // 2
        for _ in range(19):
            runner.put(*_one_of_each(w))
    for _ in range(2):
        wave()
        await _until(lambda: not runner.pending)
    wave()
    runner.close(5)
    assert runner.dropped_batches == 0 and runner.batches == 3 * 21
    lines = _lines(path)
    assert [x["type"] for x in lines].count("metrics") == 3 * 21
    assert "gap" not in [x["type"] for x in lines]
    seqs = [x["seq"] for x in lines[1:]]
    assert seqs == sorted(seqs) and lines[-1]["seq"] == w.seq


def test_close_kills_a_helper_that_does_not_exit(tmp_path, relay_log):
    path = tmp_path / "r.jsonl"
    rec, runner = _recorder(path)
    proc = runner.proc
    _wait(lambda: not runner.pending)
    _stopped(proc.pid)
    t0 = time.monotonic()
    rec.close(0.3)
    assert time.monotonic() - t0 < 2
    assert proc.returncode == -signal.SIGKILL
    assert f"helper pid {proc.pid} did not exit within 0.3 s; killed" in (
        relay_log.text)


# -- in the relay -------------------------------------------------------

def _helper_pids(log):
    return [int(p) for p in re.findall(
        r"relay: records: helper pid (\d+) started", log.read_text())]


@requires_certs
async def test_the_relay_restarts_a_helper_that_dies(tmp_path):
    path = tmp_path / "records.jsonl"
    proc, port, log = _relay(tmp_path, "--records-file", path)
    try:
        await _until(lambda: _helper_pids(log))
        await _visit(port)
        await _until(lambda: path.exists() and any(
            x["type"] == "metrics" for x in _lines(path, strict=False)))
        (first,) = _helper_pids(log)
        os.kill(first, signal.SIGKILL)
        await _until(lambda: "exited with signal 9" in log.read_text())
        # Serving on while no helper runs.
        await _visit(port)
        await _until(lambda: len(_helper_pids(log)) == 2)

        def restarted():
            for x in reversed(_lines(path, strict=False)):
                if x["type"] == "metrics":
                    (r,) = rows(x["tables"]["relay"])
                    return r["records_helper_restarts"] == 1 and r
        await _until(restarted)
        second = _helper_pids(log)[1]
    finally:
        stop(proc)
    assert proc.returncode == 0
    with pytest.raises(ProcessLookupError):
        os.kill(second, 0)
    r = restarted()
    assert r["records_dropped"] >= 1 and r["records_batches_dropped"] >= 1
    assert r["records_sent"] > 0 and r["records_batches_sent"] > 0
    lines = _lines(path, strict=False)
    heads = [i for i, x in enumerate(lines) if x["type"] == "stream"]
    assert len(heads) == 2
    assert lines[heads[0]]["boot_id"] == lines[heads[1]]["boot_id"]
    gap = lines[heads[1] + 1]
    assert gap["type"] == "gap" and gap["missing"] >= 1
    # Those the killed helper had not written are before the gap.
    assert lines[heads[1] - 1]["seq"] <= gap["after"]
    logs = [x["body"] for x in lines if x["type"] == "log"]
    assert logs[-1] == "relay: exit"
    assert "Traceback" not in log.read_text()
