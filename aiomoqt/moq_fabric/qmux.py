"""The byte formats of a MoQT session over moq-fabric node channels.

Each node channel opens with a preamble that binds it to a session. A
session's control channels carry QMUX records (draft-ietf-quic-qmux): a
size, then QUIC frames. All integers here are QUIC variable-length
integers, not the MoQT ones in wire.py. The format is the one moq-fabric
relays document as peering-fetch.md.
"""
from dataclasses import dataclass
from typing import Iterator, List, Optional, Tuple, Union

PREAMBLE_VERSION = 1
FLAG_FROM_CLIENT = 0x01
FLAG_CONTROL = 0x02

# Largest record a peer reads without a max_record_size parameter.
MAX_RECORD = 16382
# Stream bytes that fit in one record with the STREAM frame's header.
MAX_STREAM_CHUNK = MAX_RECORD - 17

FRAME_PADDING = 0x00
FRAME_PING = 0x01
FRAME_RESET_STREAM = 0x04
FRAME_STOP_SENDING = 0x05
FRAME_STREAM = 0x08
FRAME_MAX_DATA = 0x10
FRAME_MAX_STREAM_DATA = 0x11
FRAME_MAX_STREAMS_BIDI = 0x12
FRAME_MAX_STREAMS_UNI = 0x13
FRAME_DATA_BLOCKED = 0x14
FRAME_STREAM_DATA_BLOCKED = 0x15
FRAME_STREAMS_BLOCKED_BIDI = 0x16
FRAME_STREAMS_BLOCKED_UNI = 0x17
FRAME_CONNECTION_CLOSE = 0x1C
FRAME_CONNECTION_CLOSE_APP = 0x1D
FRAME_DATAGRAM_NO_LENGTH = 0x30
FRAME_DATAGRAM = 0x31
FRAME_TRANSPORT_PARAMETERS = 0x3F5153300D0A0D0A
FRAME_QX_PING = 0x15228C06
FRAME_QX_PONG = 0x15228C07

_STREAM_FIN = 0x01
_STREAM_LEN = 0x02
_STREAM_OFF = 0x04

TP_MAX_STREAM_DATA_BIDI_LOCAL = 0x05
TP_MAX_STREAM_DATA_BIDI_REMOTE = 0x06
TP_MAX_STREAM_DATA_UNI = 0x07
# Transport parameters QMUX does not allow.
_TP_PROHIBITED = {0x00, 0x02, 0x03, *range(0x0A, 0x11)}

# Frames read and dropped: their varint fields.
_SKIP_FIELDS = {
    FRAME_MAX_DATA: 1, FRAME_MAX_STREAMS_BIDI: 1, FRAME_MAX_STREAMS_UNI: 1,
    FRAME_DATA_BLOCKED: 1, FRAME_STREAMS_BLOCKED_BIDI: 1,
    FRAME_STREAMS_BLOCKED_UNI: 1, FRAME_QX_PING: 1, FRAME_QX_PONG: 1,
    FRAME_STREAM_DATA_BLOCKED: 2,
}


class QmuxError(ValueError):
    """Malformed preamble, record or frame."""


# -- QUIC varint ----------------------------------------------------------

def encode_quic_varint(value: int) -> bytes:
    if value < 0x40:
        return bytes((value,))
    if value < 0x4000:
        return (value | 0x4000).to_bytes(2, "big")
    if value < 0x40000000:
        return (value | 0x80000000).to_bytes(4, "big")
    if value < 0x4000000000000000:
        return (value | 0xC000000000000000).to_bytes(8, "big")
    raise QmuxError(f"varint {value} too large")


def peek_quic_varint(buf, pos: int) -> Optional[Tuple[int, int]]:
    """(value, next position), or None when `buf` ends inside it."""
    if pos >= len(buf):
        return None
    first = buf[pos]
    size = 1 << (first >> 6)
    if pos + size > len(buf):
        return None
    value = first & 0x3F
    for i in range(1, size):
        value = (value << 8) | buf[pos + i]
    return value, pos + size


def _read(buf, pos: int) -> Tuple[int, int]:
    got = peek_quic_varint(buf, pos)
    if got is None:
        raise QmuxError("truncated varint")
    return got


# -- channel preamble -----------------------------------------------------

@dataclass(frozen=True)
class Preamble:
    """The start of a node channel. `stream_id` is present only on a
    stream channel (not `control`)."""
    from_client: bool
    control: bool
    scope: int
    moqt_version: int
    stream_id: int = 0

    def encode(self) -> bytes:
        flags = ((FLAG_FROM_CLIENT if self.from_client else 0)
                 | (FLAG_CONTROL if self.control else 0))
        out = bytes((PREAMBLE_VERSION, flags))
        out += encode_quic_varint(self.scope)
        out += encode_quic_varint(self.moqt_version)
        if not self.control:
            out += encode_quic_varint(self.stream_id)
        return out


def decode_preamble(buf) -> Optional[Tuple[Preamble, int]]:
    """(preamble, its length), or None until all of it has arrived.
    Raises QmuxError for an unknown version or flag."""
    if not buf:
        return None
    if buf[0] != PREAMBLE_VERSION:
        raise QmuxError(f"channel preamble version {buf[0]}")
    if len(buf) < 2:
        return None
    flags = buf[1]
    if flags & ~(FLAG_FROM_CLIENT | FLAG_CONTROL):
        raise QmuxError(f"channel preamble flags 0x{flags:02x}")
    control = bool(flags & FLAG_CONTROL)
    scope = peek_quic_varint(buf, 2)
    version = scope and peek_quic_varint(buf, scope[1])
    if not version:
        return None
    pos, stream_id = version[1], 0
    if not control:
        got = peek_quic_varint(buf, pos)
        if got is None:
            return None
        stream_id, pos = got
    return Preamble(bool(flags & FLAG_FROM_CLIENT), control, scope[0],
                    version[0], stream_id), pos


# -- frames ---------------------------------------------------------------

@dataclass(frozen=True)
class TransportParameters:
    """Initial stream flow control windows; 0 leaves one out."""
    max_stream_data_bidi_local: int = 0
    max_stream_data_bidi_remote: int = 0
    max_stream_data_uni: int = 0


@dataclass(frozen=True)
class Stream:
    stream_id: int
    data: bytes
    fin: bool = False


@dataclass(frozen=True)
class ResetStream:
    stream_id: int
    error_code: int
    final_size: int


@dataclass(frozen=True)
class StopSending:
    stream_id: int
    error_code: int


@dataclass(frozen=True)
class MaxStreamData:
    stream_id: int
    maximum: int


@dataclass(frozen=True)
class ConnectionClose:
    error_code: int
    reason: str = ""


Frame = Union[TransportParameters, Stream, ResetStream, StopSending,
              MaxStreamData, ConnectionClose]


def encode_frame(frame: Frame) -> bytes:
    v = encode_quic_varint
    if isinstance(frame, Stream):
        kind = FRAME_STREAM | _STREAM_LEN | (_STREAM_FIN if frame.fin else 0)
        return (v(kind) + v(frame.stream_id) + v(len(frame.data))
                + bytes(frame.data))
    if isinstance(frame, MaxStreamData):
        return v(FRAME_MAX_STREAM_DATA) + v(frame.stream_id) + v(frame.maximum)
    if isinstance(frame, ResetStream):
        return (v(FRAME_RESET_STREAM) + v(frame.stream_id)
                + v(frame.error_code) + v(frame.final_size))
    if isinstance(frame, StopSending):
        return v(FRAME_STOP_SENDING) + v(frame.stream_id) + v(frame.error_code)
    if isinstance(frame, ConnectionClose):
        reason = frame.reason.encode()
        return (v(FRAME_CONNECTION_CLOSE_APP) + v(frame.error_code)
                + v(len(reason)) + reason)
    if isinstance(frame, TransportParameters):
        payload = b""
        for tp_id, value in ((TP_MAX_STREAM_DATA_BIDI_LOCAL,
                              frame.max_stream_data_bidi_local),
                             (TP_MAX_STREAM_DATA_BIDI_REMOTE,
                              frame.max_stream_data_bidi_remote),
                             (TP_MAX_STREAM_DATA_UNI,
                              frame.max_stream_data_uni)):
            if value:
                enc = v(value)
                payload += v(tp_id) + v(len(enc)) + enc
        return v(FRAME_TRANSPORT_PARAMETERS) + v(len(payload)) + payload
    raise QmuxError(f"no encoding for {frame!r}")


def stream_frames(stream_id: int, data: bytes, fin: bool) -> Iterator[Stream]:
    """`data` as STREAM frames that each fit a record."""
    view = memoryview(data)
    while len(view) > MAX_STREAM_CHUNK:
        yield Stream(stream_id, bytes(view[:MAX_STREAM_CHUNK]))
        view = view[MAX_STREAM_CHUNK:]
    yield Stream(stream_id, bytes(view), fin)


class RecordWriter:
    """Packs frames into records of at most MAX_RECORD bytes."""

    def __init__(self):
        self._out = bytearray()
        self._record = bytearray()

    def add(self, frame: Frame) -> None:
        enc = encode_frame(frame)
        if len(enc) > MAX_RECORD:
            raise QmuxError("frame larger than a record")
        if len(self._record) + len(enc) > MAX_RECORD:
            self._close()
        self._record += enc

    def take(self) -> bytes:
        """The records added so far."""
        self._close()
        out, self._out = bytes(self._out), bytearray()
        return out

    def _close(self) -> None:
        if self._record:
            self._out += encode_quic_varint(len(self._record)) + self._record
            self._record = bytearray()


def encode_records(frames) -> bytes:
    w = RecordWriter()
    for frame in frames:
        w.add(frame)
    return w.take()


class RecordReader:
    """Splits control channel bytes, in any chunks, into frames. Frames a
    session does not use are read and dropped."""

    def __init__(self):
        self._buf = bytearray()

    def push(self, data) -> List[Frame]:
        """The frames of every record completed by `data`."""
        self._buf += data
        frames: List[Frame] = []
        pos = 0
        while True:
            got = peek_quic_varint(self._buf, pos)
            if got is None:
                break
            size, start = got
            if size > MAX_RECORD:
                raise QmuxError(f"record of {size} bytes")
            if len(self._buf) - start < size:
                break
            frames += _parse_record(bytes(self._buf[start:start + size]))
            pos = start + size
        del self._buf[:pos]
        return frames


def _parse_record(rec: bytes) -> List[Frame]:
    out: List[Frame] = []
    pos = 0

    def take(n: int) -> bytes:
        nonlocal pos
        if len(rec) - pos < n:
            raise QmuxError("truncated frame")
        chunk = rec[pos:pos + n]
        pos += n
        return chunk

    while pos < len(rec):
        kind, pos = _read(rec, pos)
        if FRAME_STREAM <= kind <= FRAME_STREAM | 0x07:
            sid, pos = _read(rec, pos)
            if kind & _STREAM_OFF:
                # Frames on a channel arrive in order: the offset adds nothing.
                _, pos = _read(rec, pos)
            if kind & _STREAM_LEN:
                length, pos = _read(rec, pos)
            else:
                length = len(rec) - pos
            out.append(Stream(sid, take(length), bool(kind & _STREAM_FIN)))
        elif kind in (FRAME_PADDING, FRAME_PING):
            continue
        elif kind == FRAME_RESET_STREAM:
            sid, pos = _read(rec, pos)
            code, pos = _read(rec, pos)
            size, pos = _read(rec, pos)
            out.append(ResetStream(sid, code, size))
        elif kind == FRAME_STOP_SENDING:
            sid, pos = _read(rec, pos)
            code, pos = _read(rec, pos)
            out.append(StopSending(sid, code))
        elif kind == FRAME_MAX_STREAM_DATA:
            sid, pos = _read(rec, pos)
            maximum, pos = _read(rec, pos)
            out.append(MaxStreamData(sid, maximum))
        elif kind in _SKIP_FIELDS:
            for _ in range(_SKIP_FIELDS[kind]):
                _, pos = _read(rec, pos)
        elif kind in (FRAME_CONNECTION_CLOSE, FRAME_CONNECTION_CLOSE_APP):
            code, pos = _read(rec, pos)
            if kind == FRAME_CONNECTION_CLOSE:
                _, pos = _read(rec, pos)
            length, pos = _read(rec, pos)
            out.append(ConnectionClose(
                code, take(length).decode(errors="replace")))
        elif kind == FRAME_DATAGRAM_NO_LENGTH:
            pos = len(rec)
        elif kind == FRAME_DATAGRAM:
            length, pos = _read(rec, pos)
            take(length)
        elif kind == FRAME_TRANSPORT_PARAMETERS:
            length, pos = _read(rec, pos)
            out.append(_parse_transport_parameters(take(length)))
        else:
            raise QmuxError(f"unknown QMUX frame type 0x{kind:x}")
    return out


def _parse_transport_parameters(payload: bytes) -> TransportParameters:
    values = {}
    pos = 0
    while pos < len(payload):
        tp_id, pos = _read(payload, pos)
        length, pos = _read(payload, pos)
        if len(payload) - pos < length:
            raise QmuxError("truncated transport parameter")
        if tp_id in _TP_PROHIBITED:
            raise QmuxError(f"transport parameter 0x{tp_id:x} not allowed")
        raw = payload[pos:pos + length]
        pos += length
        if tp_id in (TP_MAX_STREAM_DATA_BIDI_LOCAL,
                     TP_MAX_STREAM_DATA_BIDI_REMOTE, TP_MAX_STREAM_DATA_UNI):
            got = peek_quic_varint(raw, 0)
            if got is None or got[1] != len(raw):
                raise QmuxError("malformed transport parameter")
            values[tp_id] = got[0]
    return TransportParameters(
        values.get(TP_MAX_STREAM_DATA_BIDI_LOCAL, 0),
        values.get(TP_MAX_STREAM_DATA_BIDI_REMOTE, 0),
        values.get(TP_MAX_STREAM_DATA_UNI, 0))
