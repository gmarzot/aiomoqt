"""The node channel preamble and the QMUX records a channel session's
control channel carries, checked against the byte vectors of the LAPS
relay's peering tests."""
import pytest

from aiomoqt.moq_fabric.qmux import (MAX_RECORD, MAX_STREAM_CHUNK,
                                     ConnectionClose, MaxStreamData,
                                     Preamble, QmuxError, RecordReader,
                                     RecordWriter, ResetStream, StopSending,
                                     Stream, TransportParameters,
                                     decode_preamble, encode_quic_varint,
                                     encode_records, peek_quic_varint,
                                     stream_frames)

D18 = 0xff000012


def _read(data: bytes, chunk: int) -> list:
    reader, frames = RecordReader(), []
    for i in range(0, len(data), chunk):
        frames += reader.push(data[i:i + chunk])
    return frames


@pytest.mark.parametrize("value", [0, 63, 64, 16383, 16384, 2**30 - 1,
                                   2**30, 2**62 - 1])
def test_varints_round_trip(value):
    enc = encode_quic_varint(value)
    assert peek_quic_varint(enc, 0) == (value, len(enc))
    assert peek_quic_varint(enc[:-1], 0) is None


def test_preamble_vectors():
    control = Preamble(True, True, 0, D18)
    assert control.encode() == bytes.fromhex("010300c0000000ff000012")
    stream = Preamble(False, False, 300, D18, 7)
    assert stream.encode() == bytes.fromhex("0100412cc0000000ff00001207")
    for pre in (control, stream):
        enc = pre.encode()
        assert decode_preamble(enc + b"\xaa") == (pre, len(enc))


def test_preamble_waits_for_all_of_it():
    enc = Preamble(False, False, 0, D18, 3).encode()
    for size in range(len(enc)):
        assert decode_preamble(enc[:size]) is None


@pytest.mark.parametrize("data", [b"\x02", b"\x01\x04\x00\x00"])
def test_preamble_unknown_version_or_flag(data):
    with pytest.raises(QmuxError):
        decode_preamble(data)


def test_transport_parameters_vector():
    window = 4 * 1024 * 1024
    assert encode_records([TransportParameters(window, window, window)]) == (
        bytes.fromhex("1bff5153300d0a0d0a12050480400000060480400000"
                      "070480400000"))


@pytest.mark.parametrize("chunk", [1, 5, 1 << 20])
def test_frames_round_trip_across_chunks(chunk):
    frames = [TransportParameters(1, 0, 70000), Stream(4, b"fetch"),
              Stream(4, b"", True), ResetStream(8, 1, 42),
              StopSending(8, 1), MaxStreamData(7, 1 << 30),
              ConnectionClose(3, "bye")]
    assert _read(encode_records(frames), chunk) == frames


def test_reader_skips_unused_frames_and_reads_every_stream_form():
    # PADDING, PING, MAX_DATA, MAX_STREAMS, DATA_BLOCKED,
    # STREAM_DATA_BLOCKED, QX_PING, STREAM with offset and length, then
    # STREAM without length running to the record's end.
    record = bytes([0x00, 0x01, 0x10, 0x05, 0x12, 0x07, 0x14, 0x09, 0x15,
                    0x02, 0x03, 0x95, 0x22, 0x8C, 0x06, 0x01, 0x0E, 0x02,
                    0x05, 0x02]) + b"hi" + bytes([0x09, 0x06]) + b"end"
    frames = _read(bytes([len(record)]) + record, 1 << 20)
    assert frames == [Stream(2, b"hi"), Stream(6, b"end", True)]


@pytest.mark.parametrize("data", [b"\x01\x20", b"\x80\x00\x40\x00"])
def test_reader_rejects_unknown_frames_and_oversized_records(data):
    with pytest.raises(QmuxError):
        _read(data, 1 << 20)


def test_records_stay_within_the_limit():
    w = RecordWriter()
    for _ in range(3):
        w.add(Stream(0, b"\x5a" * MAX_STREAM_CHUNK))
        w.add(MaxStreamData(3, 100))
    data = w.take()
    pos = records = 0
    while pos < len(data):
        size, start = peek_quic_varint(data, pos)
        assert size <= MAX_RECORD
        pos = start + size
        records += 1
    assert (pos, records) == (len(data), 3)
    assert len(_read(data, 1 << 20)) == 6


def test_stream_data_is_split_to_fit_records():
    data = bytes(range(256)) * 200
    frames = list(stream_frames(5, data, True))
    assert all(len(f.data) <= MAX_STREAM_CHUNK for f in frames)
    assert [f.fin for f in frames] == [False] * (len(frames) - 1) + [True]
    assert b"".join(f.data for f in frames) == data
    assert _read(encode_records(frames), 1000) == frames
