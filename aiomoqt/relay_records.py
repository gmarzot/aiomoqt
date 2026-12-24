"""aiomoqt-relay's telemetry records: the binary stream the relay writes and
any reader takes. docs/dev/relay-records.md specifies it.

A stream is a header, then records. Each record is length-prefixed and
carries a type, a sequence number (from 1, one per record in the stream) and
a wall-clock time. Text is held in a string table that a `strings` record
sets and the records after it name by index, until the next one; a writer
opens each batch with one. The Writer packs with struct into its buffers;
the Reader unpacks to plain Python values. Nothing here imports the relay.
"""
import math
import struct
from typing import (Any, Dict, List, Mapping, NamedTuple, Optional, Sequence,
                    Tuple)

MAGIC = b"AMRR"
VERSION = 1
# Longest record, and longest stream header, a reader takes.
MAX_RECORD = 1 << 28
MAX_HEADER = 1 << 16

# Record types.
STRINGS, EVENT, METRICS, CLIENT_REPORT, LOG = 1, 2, 3, 4, 5
KINDS = {STRINGS: "strings", EVENT: "event", METRICS: "metrics",
         CLIENT_REPORT: "client-report", LOG: "log"}

# Nulls of fixed-width fields; a float's is NaN.
NULL_ID = 0xFFFFFFFF
NULL_INT = -(1 << 63)
NULL_UINT = (1 << 64) - 1
NULL_BOOL = 0xFF

# Tags of typed values: attributes of events, log lines and the header.
V_NULL, V_FALSE, V_TRUE, V_INT, V_FLOAT, V_STR, V_BIGINT = range(7)

# Metrics column types and their struct codes.
COLUMN_CODES = {"?": "B", "q": "q", "Q": "Q", "d": "d", "s": "I", "S": "I"}

# A string table entry that is a list of earlier entries.
LIST_BIT = 1 << 31

_HEAD = struct.Struct("<4sHHI")         # magic, version, flags, length
_HEAD_BODY = struct.Struct("<8sdH")     # boot id, started, attributes
# Length of what follows it, type, flags, sequence, time in ns.
_RECORD = struct.Struct("<IBBQQ")
RECORD_HEAD = _RECORD.size
_SEQ_AT = 6
_U8 = struct.Struct("<B")
_U16 = struct.Struct("<H")
_U32 = struct.Struct("<I")
_Q = struct.Struct("<Q")
_I64 = struct.Struct("<q")
_F64 = struct.Struct("<d")
# Severity number and text, name, body.
_OTLP = struct.Struct("<BIII")
_COUNTS = struct.Struct("<HH")
_KV0 = struct.Struct("<IB")
_KVI = struct.Struct("<IBq")
_KVF = struct.Struct("<IBd")
_KVS = struct.Struct("<IBI")
# Session number, flags (1: SESSION_UID follows), SESSION_UID.
_REPORT = struct.Struct("<qBQ")
# Sample sequence, sample monotonic time, tables.
_METRICS = struct.Struct("<QdH")
_TABLE = struct.Struct("<IH")
_COLUMN = struct.Struct("<IB")

_INT_MIN, _INT_MAX = -(1 << 63), (1 << 63) - 1


class RecordError(ValueError):
    """Input that is not a record stream this reader can go on with."""


def _utf8(text: str) -> bytes:
    return text.encode("utf-8", "backslashreplace")


def _ids(raw: Optional[str]) -> bytes:
    """A trace or span id as bytes: hex text, as OTLP writes it."""
    if not raw:
        return b""
    try:
        return bytes.fromhex(raw)
    except ValueError:
        return _utf8(raw)


# -- writing ------------------------------------------------------------

class Table(NamedTuple):
    """A metrics table's name and (column, type) pairs."""
    name: str
    columns: Tuple[Tuple[str, str], ...]

    @property
    def codes(self) -> str:
        return "".join(t for _, t in self.columns)


class Strings:
    """A batch's string table: each text, and each list of texts, once."""

    __slots__ = ("ids", "lists", "entries", "size")

    def __init__(self) -> None:
        self.ids: Dict[str, int] = {}
        self.lists: Dict[Any, int] = {}
        self.entries: List[bytes] = []
        self.size = 4

    def id(self, text: Optional[str]) -> int:
        """`text`'s index; NULL_ID for None."""
        if text is None:
            return NULL_ID
        i = self.ids.get(text)
        if i is None:
            data = _utf8(text)
            i = self.ids[text] = len(self.entries)
            self.entries.append(_U32.pack(len(data)) + data)
            self.size += 4 + len(data)
        return i

    def list_id(self, key: Any, texts: Sequence[str]) -> int:
        """The index of the list `texts`, the same for the same `key`
        within the batch."""
        i = self.lists.get(key)
        if i is None:
            ids = [self.id(t) for t in texts]
            i = self.lists[key] = len(self.entries)
            self.entries.append(_U32.pack(LIST_BIT | len(ids))
                                + struct.pack(f"<{len(ids)}I", *ids))
            self.size += 4 + 4 * len(ids)
        return i

    def pack(self) -> bytes:
        return _U32.pack(len(self.entries)) + b"".join(self.entries)


def _value(tag_key: int, v: Any, strings: Strings) -> bytes:
    """One typed attribute; `v` is not None."""
    if v is True or v is False:
        return _KV0.pack(tag_key, V_TRUE if v else V_FALSE)
    if isinstance(v, int):
        if _INT_MIN <= v <= _INT_MAX:
            return _KVI.pack(tag_key, V_INT, v)
        return _KVS.pack(tag_key, V_BIGINT, strings.id(f"{v:d}"))
    if isinstance(v, float):
        return _KVF.pack(tag_key, V_FLOAT, v)
    return _KVS.pack(tag_key, V_STR, strings.id(
        v if v.__class__ is str else str(v)))


def _attributes(table: Mapping[str, Any], strings: Strings
                ) -> Tuple[bytes, int]:
    """`table` as typed key-value pairs, None values left out."""
    sid = strings.id
    out = [_value(sid(k), v, strings) for k, v in table.items()
           if v is not None]
    return b"".join(out), len(out)


def _coerce(row: Sequence[Any], codes: str) -> list:
    """`row` with each value made to fit its column, None as the column's
    null; what cannot be made to fit is null."""
    out = []
    for v, c in zip(row, codes):
        try:
            if c == "?":
                v = NULL_BOOL if v is None else 1 if v else 0
            elif c == "q":
                v = NULL_INT if v is None else int(v)
                if not _INT_MIN <= v <= _INT_MAX:
                    v = NULL_INT
            elif c == "Q":
                v = NULL_UINT if v is None else int(v)
                if not 0 <= v <= NULL_UINT:
                    v = NULL_UINT
            elif c == "d":
                v = math.nan if v is None else float(v)
            else:
                v = NULL_ID if v is None else int(v)
                if not 0 <= v <= NULL_ID:
                    v = NULL_ID
        except (TypeError, ValueError, OverflowError):
            v = {"?": NULL_BOOL, "q": NULL_INT, "Q": NULL_UINT,
                 "d": math.nan}.get(c, NULL_ID)
        out.append(v)
    return out


class Rows:
    """The rows of one table being packed: add() each, then end()."""

    __slots__ = ("batch", "_pack", "size", "codes", "_count_at", "count")

    def __init__(self, batch: "Batch", table: Table, count_at: int) -> None:
        self.batch = batch
        packer = struct.Struct("<" + "".join(COLUMN_CODES[c]
                                             for c in table.codes))
        self._pack = packer.pack_into
        self.size = packer.size
        self.codes = table.codes
        self._count_at = count_at
        self.count = 0

    def add(self, row: Sequence[Any]) -> None:
        """One row, a value per column: strings as Strings ids, None or
        the column's null where there is no value."""
        b = self.batch
        off = b.used
        end = off + self.size
        if end > len(b.buf):
            b.grow(self.size)
        try:
            self._pack(b.buf, off, *row)
        except (struct.error, TypeError):
            if len(row) != len(self.codes):
                raise
            self._pack(b.buf, off, *_coerce(row, self.codes))
        b.used = end
        self.count += 1

    def extend(self, rows: Sequence[Sequence[Any]]) -> None:
        """add() each of `rows`."""
        b = self.batch
        size = self.size
        off = b.used
        if off + size * len(rows) > len(b.buf):
            b.grow(size * len(rows))
        pack, buf = self._pack, b.buf
        for row in rows:
            try:
                pack(buf, off, *row)
            except (struct.error, TypeError):
                if len(row) != len(self.codes):
                    raise
                pack(buf, off, *_coerce(row, self.codes))
            off += size
        b.used = off
        self.count += len(rows)

    def end(self) -> None:
        _U32.pack_into(self.batch.buf, self._count_at, self.count)


class Metrics:
    """A metrics record being packed: table() each table, then end()."""

    __slots__ = ("batch", "start", "time_ns", "sample", "t", "tables")

    def __init__(self, batch: "Batch", time_ns: int, sample: int,
                 t: float) -> None:
        self.batch = batch
        self.start = batch.reserve(RECORD_HEAD + _METRICS.size)
        self.time_ns, self.sample, self.t = time_ns, sample, t
        self.tables = 0

    def table(self, table: Table) -> Rows:
        b = self.batch
        sid = b.strings.id
        head = [_TABLE.pack(sid(table.name), len(table.columns))]
        head.extend(_COLUMN.pack(sid(name), ord(code))
                    for name, code in table.columns)
        head.append(_U32.pack(0))
        data = b"".join(head)
        off = b.reserve(len(data))
        b.buf[off:off + len(data)] = data
        self.tables += 1
        return Rows(b, table, off + len(data) - 4)

    def end(self) -> None:
        b = self.batch
        _RECORD.pack_into(b.buf, self.start, b.used - self.start - 4,
                          METRICS, 0, 0, self.time_ns)
        _METRICS.pack_into(b.buf, self.start + RECORD_HEAD, self.sample,
                           self.t, self.tables)
        b.starts.append(self.start)


class Batch:
    """Records packed into one buffer behind the strings record that opens
    them. finish() numbers them and returns the batch's bytes; a batch
    dropped unfinished takes no numbers."""

    __slots__ = ("writer", "time_ns", "strings", "buf", "used", "starts",
                 "_common")

    def __init__(self, writer: "Writer", time_ns: int,
                 buf: Optional[bytearray] = None) -> None:
        self.writer = writer
        self.time_ns = time_ns
        self.strings = Strings()
        self.buf = bytearray(1 << 12) if buf is None else buf
        self.used = 0
        # Offset of each record.
        self.starts: List[int] = []
        # id(common attributes) -> (them, packed, count), for this batch.
        self._common: Dict[int, tuple] = {}

    def __len__(self) -> int:
        return len(self.starts)

    def grow(self, need: int) -> None:
        self.buf.extend(bytes(max(need, len(self.buf))))

    def reserve(self, n: int) -> int:
        off = self.used
        if off + n > len(self.buf):
            self.grow(n)
        self.used = off + n
        return off

    def _put(self, kind: int, time_ns: int, *parts: bytes) -> None:
        """A record of `parts`, whole: nothing is left of one that fails."""
        size = sum(map(len, parts))
        off = self.reserve(RECORD_HEAD + size)
        buf = self.buf
        _RECORD.pack_into(buf, off, RECORD_HEAD - 4 + size, kind, 0, 0,
                          time_ns)
        at = off + RECORD_HEAD
        for p in parts:
            buf[at:at + len(p)] = p
            at += len(p)
        self.starts.append(off)

    def event(self, time_ns: int, severity: Tuple[int, str],
              name: Optional[str], body: Optional[str],
              trace_id: Optional[str], span_id: Optional[str],
              common: Mapping[str, Any], attributes: Mapping[str, Any],
              kind: int = EVENT) -> None:
        """An event, or with `kind` LOG a log line: OTLP's fields, the
        attributes shared between records (`common`) apart."""
        s = self.strings
        number, text = severity
        cached = self._common.get(id(common))
        if cached is None or cached[0] is not common:
            cached = self._common[id(common)] = (
                common, *_attributes(common, s))
        attrs, count = _attributes(attributes, s)
        trace, span = _ids(trace_id), _ids(span_id)
        self._put(kind, time_ns, _OTLP.pack(number, s.id(text), s.id(name),
                                            s.id(body)),
                  _U8.pack(len(trace)), trace, _U8.pack(len(span)), span,
                  _COUNTS.pack(cached[2], count), cached[1], attrs)

    def client_report(self, time_ns: int, body: bytes,
                      session_id: Optional[int],
                      session_uid: Optional[int]) -> None:
        """A client's report as received, on the relay's session
        `session_id`."""
        self._put(CLIENT_REPORT, time_ns, _REPORT.pack(
            NULL_INT if session_id is None else session_id,
            0 if session_uid is None else 1,
            0 if session_uid is None else session_uid), body)

    def metrics(self, time_ns: int, sample: int, t: float) -> Metrics:
        """A metrics record of sample number `sample`, taken at monotonic
        time `t`."""
        return Metrics(self, time_ns, sample, t)

    def finish(self) -> Tuple[bytes, int]:
        """The batch's bytes, strings record first, and its records."""
        w = self.writer
        seq = w.seq + 1
        strings = self.strings.pack()
        head = _RECORD.pack(RECORD_HEAD - 4 + len(strings), STRINGS, 0, seq,
                            self.time_ns)
        buf = self.buf
        for n, off in enumerate(self.starts, seq + 1):
            _Q.pack_into(buf, off + _SEQ_AT, n)
        count = len(self.starts) + 1
        w.seq = seq + count - 1
        return b"".join((head, strings, memoryview(buf)[:self.used])), count


def first_seq(batch: bytes) -> int:
    """The sequence number of a finished batch's first record."""
    return _Q.unpack_from(batch, _SEQ_AT)[0]


def _header_value(v: Any) -> bytes:
    if v is None:
        return _U8.pack(V_NULL)
    if v is True or v is False:
        return _U8.pack(V_TRUE if v else V_FALSE)
    if isinstance(v, int) and _INT_MIN <= v <= _INT_MAX:
        return _U8.pack(V_INT) + _I64.pack(v)
    if isinstance(v, float):
        return _U8.pack(V_FLOAT) + _F64.pack(v)
    data = _utf8(f"{v:d}" if isinstance(v, int) else str(v))
    return (_U8.pack(V_BIGINT if isinstance(v, int) else V_STR)
            + _U32.pack(len(data)) + data)


class Writer:
    """A stream's header and batches; `seq` is the last record's number."""

    def __init__(self) -> None:
        self.seq = 0

    @staticmethod
    def header(boot_id: bytes, started: float,
               attributes: Mapping[str, Any] = {}) -> bytes:
        """The stream header: the relay's 8-byte boot id, its start (Unix
        seconds) and attributes."""
        parts = [_HEAD_BODY.pack(bytes(boot_id[:8]).ljust(8, b"\0"),
                                 started, len(attributes))]
        for k, v in attributes.items():
            key = _utf8(str(k))
            parts.append(_U16.pack(len(key)) + key + _header_value(v))
        body = b"".join(parts)
        if len(body) > MAX_HEADER:
            raise ValueError("record stream header too long")
        return _HEAD.pack(MAGIC, VERSION, 0, len(body)) + body

    def batch(self, time_ns: int, buf: Optional[bytearray] = None) -> Batch:
        """A batch at `time_ns`, packed in `buf` if given."""
        return Batch(self, time_ns, buf)


# -- reading ------------------------------------------------------------

class Record(NamedTuple):
    """A record as read. `kind` is a type's name, "stream" for the header
    (seq 0) or "gap" for records missing before `seq`."""
    kind: str
    seq: int
    time_ns: int
    body: Any


def rows(table: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """A metrics table's rows as dicts by column."""
    names = table["columns"]
    return [dict(zip(names, r)) for r in table["rows"]]


def _bool(v: int) -> Optional[bool]:
    return None if v == NULL_BOOL else bool(v)


def _int(v: int) -> Optional[int]:
    return None if v == NULL_INT else v


def _uint(v: int) -> Optional[int]:
    return None if v == NULL_UINT else v


def _float(v: float) -> Optional[float]:
    return None if v != v else v


class Reader:
    """Unpacks a stream fed in pieces of any size. feed() returns the
    records it completes; close() raises RecordError if a record is left
    unfinished. A wrong magic or version, or a length out of range, raises
    RecordError: nothing after it can be found. A record of an unknown type
    is skipped (`skipped`), and one whose body does not decode is too
    (`bad`, `error` the last reason). A jump in the sequence (`gaps`,
    `missing` records in all) reads as a "gap" record, and one back counts
    in `reordered`; either forgets the string table until the next strings
    record."""

    def __init__(self, max_record: int = MAX_RECORD) -> None:
        self.max_record = max_record
        self.header: Optional[Dict[str, Any]] = None
        self.last_seq = 0
        self.records = self.skipped = self.bad = 0
        self.gaps = self.missing = self.reordered = 0
        self.error: Optional[str] = None
        self._buf = bytearray()
        self._at = 0
        self._table: Optional[List[Any]] = None
        self._structs: Dict[str, Tuple[struct.Struct, list]] = {}

    def feed(self, data: bytes) -> List[Record]:
        buf = self._buf
        buf += data
        out: List[Record] = []
        pos = 0
        if self.header is None:
            pos = self._read_header(out)
            if self.header is None:
                return out
        size = len(buf)
        while size - pos >= 4:
            (length,) = _U32.unpack_from(buf, pos)
            if not RECORD_HEAD - 4 <= length <= self.max_record - 4:
                raise RecordError(
                    f"record at byte {self._at + pos}: length {length} "
                    f"out of range")
            end = pos + 4 + length
            if end > size:
                break
            _, kind, _flags, seq, t = _RECORD.unpack_from(buf, pos)
            self._sequence(seq, out)
            self.records += 1
            self._record(kind, seq, t,
                         bytes(buf[pos + RECORD_HEAD:end]), out)
            pos = end
        del buf[:pos]
        self._at += pos
        return out

    def close(self) -> None:
        if self._buf:
            raise RecordError(
                f"truncated: {len(self._buf)} bytes of an unfinished "
                f"{'header' if self.header is None else 'record'} at byte "
                f"{self._at}")

    def resync(self) -> None:
        """Forget what is buffered and the string table: the next feed()
        starts at a record."""
        self._at += len(self._buf)
        self._buf.clear()
        self._table = None

    def _read_header(self, out: List[Record]) -> int:
        buf = self._buf
        if len(buf) < _HEAD.size:
            if buf and not MAGIC.startswith(bytes(buf[:4])):
                raise RecordError(f"not a record stream: {bytes(buf[:4])!r}")
            return 0
        magic, version, _flags, length = _HEAD.unpack_from(buf, 0)
        if magic != MAGIC:
            raise RecordError(f"not a record stream: {magic!r}")
        if version != VERSION:
            raise RecordError(f"record stream version {version}; this "
                              f"reader takes version {VERSION}")
        if length > MAX_HEADER:
            raise RecordError(f"stream header length {length} out of range")
        end = _HEAD.size + length
        if len(buf) < end:
            return 0
        try:
            boot, started, count = _HEAD_BODY.unpack_from(buf, _HEAD.size)
            p = _HEAD.size + _HEAD_BODY.size
            attributes = {}
            for _ in range(count):
                (n,) = _U16.unpack_from(buf, p)
                key = bytes(buf[p + 2:p + 2 + n]).decode("utf-8", "replace")
                p += 2 + n
                attributes[key], p = self._header_value(buf, p)
            if p > end:
                raise ValueError("attributes past the header")
        except (struct.error, ValueError, KeyError) as e:
            raise RecordError(f"malformed stream header: {e}") from None
        self.header = {"version": version, "boot_id": boot.hex(),
                       "started": started, "attributes": attributes}
        out.append(Record("stream", 0, int(started * 1e9), self.header))
        return end

    @staticmethod
    def _header_value(buf: bytearray, p: int) -> Tuple[Any, int]:
        (tag,) = _U8.unpack_from(buf, p)
        p += 1
        if tag == V_NULL:
            return None, p
        if tag in (V_FALSE, V_TRUE):
            return tag == V_TRUE, p
        if tag == V_INT:
            return _I64.unpack_from(buf, p)[0], p + 8
        if tag == V_FLOAT:
            return _F64.unpack_from(buf, p)[0], p + 8
        if tag in (V_STR, V_BIGINT):
            (n,) = _U32.unpack_from(buf, p)
            text = bytes(buf[p + 4:p + 4 + n]).decode("utf-8", "replace")
            return (int(text) if tag == V_BIGINT else text), p + 4 + n
        raise ValueError(f"unknown value tag {tag}")

    def _sequence(self, seq: int, out: List[Record]) -> None:
        last = self.last_seq
        if seq != last + 1:
            if seq > last + 1:
                self.gaps += 1
                self.missing += seq - last - 1
                out.append(Record("gap", seq, 0, {
                    "after": last, "missing": seq - last - 1}))
            else:
                self.reordered += 1
            self._table = None
        self.last_seq = seq

    def _record(self, kind: int, seq: int, t: int, body: bytes,
                out: List[Record]) -> None:
        try:
            if kind == STRINGS:
                self._table = None
                self._table = self._strings(body)
                return
            if kind in (EVENT, LOG):
                value: Any = self._event(body)
            elif kind == METRICS:
                value = self._metrics(body)
            elif kind == CLIENT_REPORT:
                value = self._client_report(body)
            else:
                self.skipped += 1
                return
        except (struct.error, ValueError, IndexError, KeyError,
                TypeError) as e:
            self.bad += 1
            self.error = (f"{KINDS.get(kind, kind)} record {seq}: "
                          f"{type(e).__name__}: {e}")
            return
        out.append(Record(KINDS[kind], seq, t, value))

    @staticmethod
    def _strings(body: bytes) -> List[Any]:
        (count,) = _U32.unpack_from(body, 0)
        p, table = 4, []
        for i in range(count):
            (n,) = _U32.unpack_from(body, p)
            p += 4
            if n & LIST_BIT:
                n &= ~LIST_BIT
                ids = struct.unpack_from(f"<{n}I", body, p)
                p += 4 * n
                if any(j >= i for j in ids):
                    raise ValueError(f"list entry {i} names a later entry")
                table.append(tuple(table[j] for j in ids))
            else:
                if p + n > len(body):
                    raise ValueError(f"string entry {i} past the record")
                table.append(body[p:p + n].decode("utf-8", "replace"))
                p += n
        if p != len(body):
            raise ValueError(f"{len(body) - p} bytes after the strings")
        return table

    def _text(self, i: int) -> Any:
        if i == NULL_ID:
            return None
        if self._table is None:
            raise ValueError("no string table")
        return self._table[i]

    def _attributes(self, body: bytes, p: int, count: int
                    ) -> Tuple[Dict[str, Any], int]:
        out = {}
        text = self._text
        for _ in range(count):
            key, tag = _KV0.unpack_from(body, p)
            p += 5
            if tag in (V_FALSE, V_TRUE):
                v: Any = tag == V_TRUE
            elif tag == V_NULL:
                v = None
            elif tag == V_INT:
                v = _I64.unpack_from(body, p)[0]
                p += 8
            elif tag == V_FLOAT:
                v = _F64.unpack_from(body, p)[0]
                p += 8
            elif tag in (V_STR, V_BIGINT):
                v = text(_U32.unpack_from(body, p)[0])
                p += 4
                if tag == V_BIGINT:
                    v = int(v)
            else:
                raise ValueError(f"unknown value tag {tag}")
            out[text(key)] = v
        return out, p

    def _event(self, body: bytes) -> Dict[str, Any]:
        number, text, name, value = _OTLP.unpack_from(body, 0)
        p = _OTLP.size
        ids = []
        for _ in range(2):
            n = body[p]
            if p + 1 + n > len(body):
                raise ValueError("trace or span id past the record")
            ids.append(body[p + 1:p + 1 + n].hex() if n else None)
            p += 1 + n
        common_n, attrs_n = _COUNTS.unpack_from(body, p)
        p += _COUNTS.size
        common, p = self._attributes(body, p, common_n)
        attributes, p = self._attributes(body, p, attrs_n)
        if p != len(body):
            raise ValueError(f"{len(body) - p} bytes after the attributes")
        return {"severity": number, "severity_text": self._text(text),
                "name": self._text(name), "body": self._text(value),
                "trace_id": ids[0], "span_id": ids[1], "common": common,
                "attributes": attributes}

    @staticmethod
    def _client_report(body: bytes) -> Dict[str, Any]:
        session, flags, uid = _REPORT.unpack_from(body, 0)
        return {"session": _int(session),
                "session_uid": f"{uid:016x}" if flags & 1 else None,
                "body": body[_REPORT.size:]}

    def _converters(self, codes: str) -> Tuple[struct.Struct, list]:
        found = self._structs.get(codes)
        if found is None:
            text = self._text
            by = {"?": _bool, "q": _int, "Q": _uint, "d": _float,
                  "s": text, "S": lambda i: _list(text(i))}
            try:
                found = (struct.Struct("<" + "".join(
                    COLUMN_CODES[c] for c in codes)), [by[c] for c in codes])
            except KeyError as e:
                raise ValueError(f"unknown column type {e}") from None
            self._structs[codes] = found
        return found

    def _metrics(self, body: bytes) -> Dict[str, Any]:
        sample, t, count = _METRICS.unpack_from(body, 0)
        p = _METRICS.size
        tables: Dict[str, Any] = {}
        for _ in range(count):
            name, ncols = _TABLE.unpack_from(body, p)
            p += _TABLE.size
            columns, codes = [], []
            for _ in range(ncols):
                cid, code = _COLUMN.unpack_from(body, p)
                p += _COLUMN.size
                columns.append(self._text(cid))
                codes.append(chr(code))
            (nrows,) = _U32.unpack_from(body, p)
            p += 4
            packer, convs = self._converters("".join(codes))
            end = p + packer.size * nrows
            if end > len(body):
                raise ValueError(f"table {self._text(name)!r}: {nrows} rows "
                                 f"past the record")
            if packer.size:
                got = [[f(v) for f, v in zip(convs, row)]
                       for row in packer.iter_unpack(body[p:end])]
            else:
                got = [[] for _ in range(nrows)]
            tables[self._text(name)] = {"columns": columns, "rows": got}
            p = end
        if p != len(body):
            raise ValueError(f"{len(body) - p} bytes after the tables")
        return {"sample": sample, "t": t, "tables": tables}


def _list(v: Any) -> Optional[list]:
    if v is None:
        return None
    if not isinstance(v, tuple):
        raise ValueError("a list column names a string")
    return list(v)


def read(data: bytes) -> List[Record]:
    """The records of a whole stream; RecordError if it ends inside one."""
    reader = Reader()
    out = reader.feed(data)
    reader.close()
    return out
