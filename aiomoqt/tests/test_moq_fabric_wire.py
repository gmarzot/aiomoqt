"""moq-fabric wire codec, byte-exact both ways, plus malformed input.

Unscoped vectors are the output of moq-fabric f10e8bc5's own serializers (its unit-test inputs), compiled with g++ 11.4 -std=c++20; ANNOUNCE_INFO vectors are 0.1.3's (5c42bb4d).
moq-fabric-01 vectors are those inputs with moq-fabric 682d64a's test scope 0x1122334455667788 laid out as its docs/relay-protocol.md gives it.
"""
import struct

import pytest
from aiopquic.buffer import Buffer

from aiomoqt.moq_fabric.session import PeerSession
from aiomoqt.moq_fabric.wire import (
    ALPN, ALPN_01, ALPN_UNSCOPED, ALPNS, CHANNEL_TYPES, ENCODINGS,
    AnnounceInfo, ChannelHeader, Connect, ConnectCode, ConnectResponse,
    ControlReader, DataHeader, DataType, MsgType, NodeInfo, NodeSet, NodeType,
    PathItem, SubscribeInfo, WireError, decode_body, decode_varint,
    encode_message, encode_varint, has_channels, is_channel, is_scoped,
    parse_channel_header, parse_data_header, reframe, rewrite_sns)

# value -> moq-fabric UintVar bytes
VARINTS = [
    (0, "00"), (63, "3f"), (64, "40"), (127, "7f"), (128, "8080"),
    (300, "812c"), (16383, "bfff"), (16384, "c04000"),
    (2097151, "dfffff"), (2097152, "e0200000"),
    ((1 << 56) - 1, "feffffffffffffff"), (1 << 56, "ff0100000000000000"),
    (0xf9deacf2c69f506d, "fff9deacf2c69f506d"),
    ((1 << 64) - 1, "ffffffffffffffffff"),
]

ID_12_34 = 51539607586
ID_1_1 = (1 << 32) | 1
ID_2_2 = (2 << 32) | 2

NODE = NodeInfo(ID_12_34, NodeType.EDGE, "hello:1234", -122.5327124,
                47.6482974, 250, (PathItem(ID_1_1, 54321, 100),
                                  PathItem(ID_2_2, 12345, 400)))
NODE_BODY = (
    "0000000c00000022010a68656c6c6f3a31323334c05ea217f5c00b1d4047d2fb68c18a79"
    "00000000000000fa010000000100000031d4000000000000640000000000000002000000"
    "0200000039300000000000009001000000000000")

CONNECT = Connect(NodeInfo(ID_12_34, NodeType.EDGE, "localhost:1234",
                           -122.5327124, 47.6482974, 100,
                           (PathItem(ID_1_1, 54321), PathItem(ID_2_2, 12345))))
CONNECT_HEX = (
    "01000100000061020000000c00000022010e6c6f63616c686f73743a31323334c05ea217"
    "f5c00b1d4047d2fb68c18a790000000000000064010000000100000031d4000000000000"
    "0000000000000000020000000200000039300000000000000000000000000000")

CONNECT_OK = ConnectResponse(ConnectCode.OK, NodeInfo(
    (50 << 32) | 60, NodeType.EDGE, "relay.m10x.org:33435", -122.53271,
    47.64829, 100, (PathItem((1 << 32) | 99, 54321),)))
CONNECT_OK_HEX = (
    "010002000000500000000000320000003c011472656c61792e6d3130782e6f72673a3333"
    "343335c05ea217ebaf10234047d2fb2aae29740000000000000064630000000100000031"
    "d40000000000000000000000000000")

# A leaf's own CONNECT: id 9.9:1, empty path, metric 2^32.
LEAF_ID = (9 << 48) | (9 << 32) | 1
CONNECT_LEAF = Connect(NodeInfo(LEAF_ID, NodeType.EDGE, "aiomoqt-peer",
                                metric=1 << 32))
CONNECT_LEAF_HEX = (
    "0100010000002f020009000900000001010c61696f6d6f71742d70656572000000000000"
    "000000000000000000000000000100000000")

SNS = NodeSet(0x1234, 127, (ID_1_1, (200 << 32) | 300))
SNS_ADV_HEX = "01000a00000017000012347f00020000000100000001000000c80000012c"
SNS_WD_HEX = "01000b0000000400001234"

ANNOUNCE = AnnounceInfo(0xff00aabbcc, 0x9876543210,
                        (b"abc", b"12345", b"third tuple",
                         b"now the final tuple"), bytes(range(9)), 0)
# ... flags, then the encoding byte (18 = 0x12).
ANNOUNCE_HEAD = (
    "000000ff00aabbcc000000987654321004000361626300053132333435000b7468697264"
    "207475706c6500136e6f77207468652066696e616c207475706c6500090001020304050607"
    "0800")
ANNOUNCE_BODY = ANNOUNCE_HEAD + "12"
ANNOUNCE_NS = AnnounceInfo(LEAF_ID, 0xf7260bfde8a2eee9, (b"demo",), b"", 1)
ANNOUNCE_NS_HEX = ("0100080000001b0009000900000001f7260bfde8a2eee901000464656d"
                   "6f00000112")


def _sub(seq, new_group):
    return SubscribeInfo(0xff00aabbcc, (b"namespace",), b"track", 0xaabbcc,
                         0x9000, 0x1234567, epoch=3, seq=seq, priority=10,
                         delivery_timeout_ms=5000, expires_ms=1000, forward=1,
                         new_group_request_id=new_group)


SUB_NG_HEX = (
    "0100060000005900030001000000ff00aabbcc0000000000aabbcc000000000000900000"
    "000000012345670a000000000000138800000000000003e8000000000000000101000000"
    "000000002a0100096e616d6573706163650005747261636b")
SUB_HEX = (
    "0100060000005100030001000000ff00aabbcc0000000000aabbcc000000000000900000"
    "000000012345670a000000000000138800000000000003e8000000000000000100010009"
    "6e616d6573706163650005747261636b")
SUB_WD_HEX = (
    "0100070000005100030002000000ff00aabbcc0000000000aabbcc000000000000900000"
    "000000012345670a000000000000138800000000000003e8000000000000000100010009"
    "6e616d6573706163650005747261636b")


# moq-fabric-01: the same messages in scope 0x1122334455667788.
SCOPE = 0x1122334455667788
ANNOUNCE_01 = AnnounceInfo(ANNOUNCE.source, ANNOUNCE.fullname_hash,
                           ANNOUNCE.namespace, ANNOUNCE.name, 0, 18, SCOPE)
ANNOUNCE_HEAD_01 = (
    "000000ff00aabbcc1122334455667788000000987654321004000361626300053132"
    "333435000b7468697264207475706c6500136e6f77207468652066696e616c207475"
    "706c65000900010203040506070800")
ANNOUNCE_BODY_01 = ANNOUNCE_HEAD_01 + "12"
ANNOUNCE_NS_01_HEX = ("010008000000230009000900000001000000000000000"
                      "0f7260bfde8a2eee901000464656d6f00000112")
SUB_NG_01_HEX = (
    "0100060000006100030001000000ff00aabbcc11223344556677880000000000aabbcc"
    "000000000000900000000000012345670a000000000000138800000000000003e80000"
    "00000000000101000000000000002a0100096e616d6573706163650005747261636b")
SUB_01_HEX = (
    "0100060000005900030001000000ff00aabbcc11223344556677880000000000aabbcc"
    "000000000000900000000000012345670a000000000000138800000000000003e80000"
    "000000000001000100096e616d6573706163650005747261636b")


def _sub01(seq, new_group):
    return SubscribeInfo(0xff00aabbcc, (b"namespace",), b"track", 0xaabbcc,
                         0x9000, 0x1234567, epoch=3, seq=seq, priority=10,
                         delivery_timeout_ms=5000, expires_ms=1000, forward=1,
                         new_group_request_id=new_group, scope_id=SCOPE)


def _h(text):
    return bytes.fromhex(text)


# -- varint ----------------------------------------------------------

@pytest.mark.parametrize("value,hexed", VARINTS)
def test_varint_both_ways(value, hexed):
    assert encode_varint(value).hex() == hexed
    assert decode_varint(_h(hexed)) == (value, len(hexed) // 2)


@pytest.mark.parametrize("value,hexed", VARINTS)
def test_varint_matches_aiopquic_vi64(value, hexed):
    buf = Buffer(capacity=16)
    buf.push_uint_vi64(value)
    assert buf.data.hex() == hexed
    assert Buffer(data=_h(hexed)).pull_uint_vi64() == value


def test_varint_accepts_non_minimal_and_rejects_truncation():
    assert decode_varint(_h("8005")) == (5, 2)
    assert decode_varint(_h("ff0000000000000005")) == (5, 9)
    for bad in ("", "80", "c040", "ff01"):
        with pytest.raises(WireError):
            decode_varint(_h(bad))
    with pytest.raises(WireError):
        encode_varint(1 << 64)


# -- control messages ------------------------------------------------

def test_node_info_body():
    assert NODE.encode().hex() == NODE_BODY
    assert NodeInfo.decode(_h(NODE_BODY)) == NODE
    assert NODE.sum_metric() == 750
    assert NodeInfo.decode(_h(NODE_BODY)).path[0].node_id == ID_1_1


@pytest.mark.parametrize("msg_type,head", [
    (MsgType.NODE_INFO_ADV, "0100040000005c"),
    (MsgType.NODE_INFO_WD, "0100050000005c"),
])
def test_node_info_messages(msg_type, head):
    wire = _h(head + NODE_BODY)
    assert encode_message(msg_type, NODE) == wire
    assert ControlReader(strict=True).feed(wire) == [(msg_type, NODE, 1)]


@pytest.mark.parametrize("msg_type,body,hexed", [
    (MsgType.CONNECT, CONNECT, CONNECT_HEX),
    (MsgType.CONNECT, CONNECT_LEAF, CONNECT_LEAF_HEX),
    (MsgType.CONNECT_RESPONSE, CONNECT_OK, CONNECT_OK_HEX),
    (MsgType.CONNECT_RESPONSE, ConnectResponse(ConnectCode.CONNECT_ERROR),
     "010002000000020001"),
    (MsgType.SNS_ADV, SNS, SNS_ADV_HEX),
    (MsgType.SNS_WD, NodeSet(0x1234), SNS_WD_HEX),
    (MsgType.ANNOUNCE_INFO_ADV, ANNOUNCE, "0100080000004c" + ANNOUNCE_BODY),
    (MsgType.ANNOUNCE_INFO_WD, ANNOUNCE, "0100090000004c" + ANNOUNCE_BODY),
    (MsgType.ANNOUNCE_INFO_ADV, ANNOUNCE_NS, ANNOUNCE_NS_HEX),
    (MsgType.SUBSCRIBE_INFO_ADV, _sub(1, 42), SUB_NG_HEX),
    (MsgType.SUBSCRIBE_INFO_ADV, _sub(1, None), SUB_HEX),
    (MsgType.SUBSCRIBE_INFO_WD, _sub(2, None), SUB_WD_HEX),
], ids=lambda v: v.name if isinstance(v, MsgType) else None)
def test_message_both_ways(msg_type, body, hexed):
    """Unscoped (moq-fabric 0.1.3)."""
    wire = _h(hexed)
    assert encode_message(msg_type, body, scoped=False) == wire
    msgs = ControlReader(strict=True, scoped=False).feed(wire)
    assert msgs == [(msg_type, body, 1)]
    assert encode_message(msg_type, msgs[0].body, scoped=False) == wire


@pytest.mark.parametrize("msg_type,body,hexed", [
    (MsgType.CONNECT, CONNECT, CONNECT_HEX),
    (MsgType.CONNECT_RESPONSE, CONNECT_OK, CONNECT_OK_HEX),
    (MsgType.SNS_ADV, SNS, SNS_ADV_HEX),
    (MsgType.SNS_WD, NodeSet(0x1234), SNS_WD_HEX),
    (MsgType.ANNOUNCE_INFO_ADV, ANNOUNCE_01, "01000800000054" + ANNOUNCE_BODY_01),
    (MsgType.ANNOUNCE_INFO_WD, ANNOUNCE_01, "01000900000054" + ANNOUNCE_BODY_01),
    (MsgType.ANNOUNCE_INFO_ADV, ANNOUNCE_NS, ANNOUNCE_NS_01_HEX),
    (MsgType.SUBSCRIBE_INFO_ADV, _sub01(1, 42), SUB_NG_01_HEX),
    (MsgType.SUBSCRIBE_INFO_ADV, _sub01(1, None), SUB_01_HEX),
], ids=lambda v: v.name if isinstance(v, MsgType) else None)
def test_message_both_ways_01(msg_type, body, hexed):
    """moq-fabric-01: scope_id after source_node_id in the info messages,
    the rest as unscoped."""
    wire = _h(hexed)
    assert encode_message(msg_type, body) == wire
    msgs = ControlReader(strict=True).feed(wire)
    assert msgs == [(msg_type, body, 1)]
    assert encode_message(msg_type, msgs[0].body) == wire


def test_announce_01_size_matches_moq_fabric():
    """moq-fabric's announce test: 76 bytes unscoped, 84 with the scope."""
    assert len(ANNOUNCE.encode(False)) == 76
    ann = AnnounceInfo(ANNOUNCE.source, ANNOUNCE.fullname_hash,
                       ANNOUNCE.namespace, ANNOUNCE.name, 1, 23, SCOPE)
    body = ann.encode()
    assert len(body) == 84 and body[-1] == 23
    assert decode_body(MsgType.ANNOUNCE_INFO_ADV, body) == ann


@pytest.mark.parametrize("hexed,msg_type", [
    (ANNOUNCE_BODY_01, MsgType.ANNOUNCE_INFO_ADV),
    (SUB_01_HEX[14:], MsgType.SUBSCRIBE_INFO_ADV),
    (SUB_NG_01_HEX[14:], MsgType.SUBSCRIBE_INFO_ADV),
])
def test_info_01_every_truncation_rejected(hexed, msg_type):
    body = _h(hexed)
    for n in range(len(body)):
        with pytest.raises(WireError):
            decode_body(msg_type, body[:n])


def test_unscoped_encode_refuses_another_scope():
    for body in (ANNOUNCE_01, _sub01(1, None)):
        with pytest.raises(WireError, match="unscoped"):
            body.encode(scoped=False)
    with pytest.raises(WireError, match="unscoped"):
        DataHeader(DataType.DATAGRAM, 1, 2, scope_id=3).encode(False)
    # Scope 0 encodes either way.
    assert ANNOUNCE.encode(False) != ANNOUNCE.encode()


def test_alpns():
    assert ALPNS == ("moq-fabric-02", "moq-fabric-01", "moq-fabric")
    assert ALPNS == (ALPN, ALPN_01, ALPN_UNSCOPED)
    assert [is_scoped(a) for a in ALPNS] == [True, True, False]
    assert [has_channels(a) for a in ALPNS] == [True, False, False]


@pytest.mark.parametrize("encoding", ENCODINGS)
def test_announce_encoding_both_ways(encoding):
    ann = AnnounceInfo(ANNOUNCE.source, ANNOUNCE.fullname_hash,
                       ANNOUNCE.namespace, ANNOUNCE.name, 0, encoding)
    body = ann.encode(False)
    assert body.hex() == ANNOUNCE_HEAD + f"{encoding:02x}"
    assert decode_body(MsgType.ANNOUNCE_INFO_ADV, body, False) == ann
    ann = AnnounceInfo(ANNOUNCE.source, ANNOUNCE.fullname_hash,
                       ANNOUNCE.namespace, ANNOUNCE.name, 0, encoding, SCOPE)
    body = ann.encode()
    assert body.hex() == ANNOUNCE_HEAD_01 + f"{encoding:02x}"
    assert decode_body(MsgType.ANNOUNCE_INFO_ADV, body) == ann


def test_keys_carry_the_scope():
    track = AnnounceInfo(7, 0x99, (b"ns",), b"", 0)
    ns = AnnounceInfo(7, 0x99, (b"ns",), b"", 1)
    assert track.key == (0, 0x99, 7, False) and ns.key == (0, 0x99, 7, True)
    scoped = AnnounceInfo(7, 0x99, (b"ns",), b"", 0, scope_id=5)
    assert scoped.key == (5, 0x99, 7, False) and scoped.track == (5, 0x99)
    sub = _sub01(1, None)
    assert sub.key == (SCOPE, 0x1234567, 0xff00aabbcc)
    assert sub.track == (SCOPE, 0x1234567)


def test_sns_nodes_go_out_ascending():
    unsorted = NodeSet(0x1234, 127, ((200 << 32) | 300, ID_1_1))
    assert encode_message(MsgType.SNS_ADV, unsorted).hex() == SNS_ADV_HEX


def test_reader_splits_and_coalesces():
    wire = _h(CONNECT_OK_HEX + SNS_ADV_HEX + ANNOUNCE_NS_HEX)
    reader = ControlReader(strict=True, scoped=False)
    got = []
    for i in range(len(wire)):
        got += reader.feed(wire[i:i + 1])
    assert [m.type for m in got] == [MsgType.CONNECT_RESPONSE, MsgType.SNS_ADV,
                                     MsgType.ANNOUNCE_INFO_ADV]
    assert reader.buffered == 0
    assert [m.type for m in ControlReader(scoped=False).feed(wire)] == [
        m.type for m in got]


# -- data headers ----------------------------------------------------

DG_01 = "16000000123400000000" "00abcdef1122334455667788"
NS_01 = ("1b02000012340000000000abcdef1122334455667788" "6400001388")


@pytest.mark.parametrize("hdr,hexed,scoped", [
    (DataHeader(DataType.DATAGRAM, 0x1234, 0xabcdef),
     "0e00000012340000000000abcdef", False),
    (DataHeader(DataType.NEW_STREAM, 0x1234, 0xabcdef, 100, 5000),
     "1302000012340000000000abcdef6400001388", False),
    (DataHeader(DataType.NEW_STREAM, 1, 0xf9deacf2c69f506d, 128, 5000),
     "130200000001f9deacf2c69f506d8000001388", False),
    (DataHeader(DataType.DATAGRAM, 0x1234, 0xabcdef, scope_id=SCOPE),
     DG_01, True),
    (DataHeader(DataType.NEW_STREAM, 0x1234, 0xabcdef, 100, 5000, SCOPE),
     NS_01, True),
    (DataHeader(DataType.NEW_STREAM, 1, 0xf9deacf2c69f506d, 128, 5000),
     "1b0200000001f9deacf2c69f506d00000000000000008000001388", True),
])
def test_data_header_both_ways(hdr, hexed, scoped):
    """moq-fabric-01: 22 and 27 bytes, scope_id after fullname_hash;
    unscoped: 14 and 19."""
    assert hdr.encode(scoped).hex() == hexed
    assert len(hexed) // 2 == (22 if scoped else 14) + 5 * (
        hdr.type == DataType.NEW_STREAM)
    datagram = hdr.type == DataType.DATAGRAM
    inner = b"\x51\xff"
    assert parse_data_header(_h(hexed) + inner, datagram=datagram,
                             scoped=scoped) == (
        hdr if not datagram else DataHeader(hdr.type, hdr.sns_id,
                                            hdr.fullname_hash,
                                            scope_id=hdr.scope_id),
        len(hexed) // 2)


# moq-fabric 7f2882e's "Serialize Data Header node channel" inputs, laid out
# as its docs/relay-protocol.md gives DATA_NODE_CHANNEL.
CHANNEL = "13%02x00001234" "0102030405060708" "07000000fa"


@pytest.mark.parametrize("dtype", sorted(CHANNEL_TYPES))
def test_channel_header_both_ways(dtype):
    hdr = ChannelHeader(dtype, 0x1234, 0x0102030405060708, 7, 250)
    wire = _h(CHANNEL % dtype)
    assert hdr.encode() == wire and len(wire) == 19
    assert is_channel(wire) and is_channel(wire[:1]) is None
    for n in range(len(wire)):
        assert parse_channel_header(wire[:n]) is None
    assert parse_channel_header(wire + b"x") == (hdr, 19)
    # A longer header's later fields are skipped.
    longer = b"\x15" + wire[1:] + b"??"
    assert parse_channel_header(longer + b"x") == (hdr, 21)
    assert rewrite_sns(wire + b"x", 18) == (
        wire[:2] + b"\0\0\0\x12" + wire[6:] + b"x")


@pytest.mark.parametrize("dtype", [0, 1, 2, 7])
def test_channel_header_rejects_other_types(dtype):
    assert not is_channel(_h(CHANNEL % dtype))
    with pytest.raises(WireError):
        parse_channel_header(_h(CHANNEL % dtype))
    with pytest.raises(WireError):
        ChannelHeader(dtype, 1, 2).encode()


def test_channel_header_rejects_a_short_length():
    with pytest.raises(WireError, match="header_len 18"):
        parse_channel_header(b"\x12" + _h(CHANNEL % 6)[1:])


@pytest.mark.parametrize("datagram", [False, True])
def test_channel_types_are_no_data_header(datagram):
    with pytest.raises(WireError, match="data type 6"):
        parse_data_header(_h(CHANNEL % 6) + bytes(20), datagram=datagram)


def test_existing_stream_has_no_header():
    assert DataHeader(DataType.EXISTING_STREAM, 1, 2).encode() == b""


@pytest.mark.parametrize("hexed,scoped", [
    ("1302000012340000000000abcdef6400001388", False), (NS_01, True)])
def test_stream_header_waits_for_its_bytes(hexed, scoped):
    wire = _h(hexed)
    for n in range(len(wire)):
        assert parse_data_header(wire[:n], scoped=scoped) is None
    assert parse_data_header(wire, scoped=scoped)[1] == len(wire)


def test_via_rewrites_sns():
    wire = _h("130200000001f9deacf2c69f506d8000001388")
    assert rewrite_sns(wire, 18).hex() == "130200000012f9deacf2c69f506d8000001388"
    assert rewrite_sns(_h(NS_01), 18).hex() == (
        "1b02000000120000000000abcdef11223344556677886400001388")
    assert rewrite_sns(_h(DG_01) + b"x", 18).hex() == (
        "16000000001200000000" "00abcdef1122334455667788" + "78")


def test_reframe_between_versions():
    """A scope 0 header re-encoded for the other wire, inner bytes copied."""
    unscoped = _h("130200000001f9deacf2c69f506d8000001388") + b"inner"
    hdr, off = parse_data_header(unscoped, scoped=False)
    scoped = reframe(unscoped, hdr, off, 18, True)
    assert scoped.hex() == ("1b0200000012f9deacf2c69f506d0000000000000000"
                            "8000001388" + b"inner".hex())
    hdr2, off2 = parse_data_header(scoped)
    assert reframe(scoped, hdr2, off2, 1, False) == unscoped
    dg = _h("0e00000012340000000000abcdef") + b"d"
    hdr, off = parse_data_header(dg, datagram=True, scoped=False)
    assert reframe(dg, hdr, off, 0x1234, True).hex() == (
        "16000000123400000000" "00abcdef0000000000000000" + "64")


@pytest.mark.parametrize("hexed,datagram,scoped", [
    ("0202", False, False),                             # header_len 2, type 2
    ("1300000012340000000000abcdef6400001388", False, False),  # type 0
    ("1301000012340000000000abcdef6400001388", False, False),  # type 1
    ("0e02000012340000000000abcdef", True, False),      # datagram of type 2
    ("0e000000", True, False),                          # datagram truncated
    # An unscoped header on a moq-fabric-01 session: header_len too short.
    ("0e00000012340000000000abcdef", True, True),
    ("1302000012340000000000abcdef6400001388", False, True),
    (DG_01[:-2], True, True),                           # datagram truncated
    ("1b00" + NS_01[4:], False, True),                  # stream of type 0
])
def test_data_header_rejects(hexed, datagram, scoped):
    with pytest.raises(WireError):
        parse_data_header(_h(hexed), datagram=datagram, scoped=scoped)


# -- malformed control input -----------------------------------------

def _header(msg_type, body, version=1):
    return struct.pack(">BHI", version, msg_type, len(body)) + body


MALFORMED = {
    # path remainder not a multiple of 24 (the library reads out of bounds)
    "path_partial": _header(MsgType.NODE_INFO_ADV, _h(NODE_BODY)[:-1]),
    # contact_len varint past the end of the body
    "contact_len": _header(MsgType.NODE_INFO_ADV,
                           _h("0000000c0000002201c0")),
    "contact_bytes": _header(MsgType.NODE_INFO_ADV,
                             _h("0000000c00000022010a68656c")),
    "node_no_metric": _header(MsgType.NODE_INFO_ADV, _h(NODE_BODY)[:40]),
    # ANNOUNCE truncated in a tuple, in the name, before the flags
    "announce_tuple": _header(MsgType.ANNOUNCE_INFO_ADV,
                              _h(ANNOUNCE_BODY)[:20]),
    "announce_name": _header(MsgType.ANNOUNCE_INFO_ADV,
                             _h(ANNOUNCE_BODY)[:-3]),
    "announce_flags": _header(MsgType.ANNOUNCE_INFO_ADV,
                              _h(ANNOUNCE_BODY)[:-2]),
    "announce_encoding": _header(MsgType.ANNOUNCE_INFO_ADV,
                                 _h(ANNOUNCE_BODY)[:-1]),
    "announce_encoding_unknown": _header(MsgType.ANNOUNCE_INFO_ADV,
                                         _h(ANNOUNCE_HEAD + "14")),
    "subscribe": _header(MsgType.SUBSCRIBE_INFO_ADV, _h(SUB_HEX)[7:-1]),
    "subscribe_head": _header(MsgType.SUBSCRIBE_INFO_ADV, _h(SUB_HEX)[7:40]),
    "connect_empty": _header(MsgType.CONNECT, b""),
    "connect_ok_no_node": _header(MsgType.CONNECT_RESPONSE, b"\x00\x00"),
    "sns_count": _header(MsgType.SNS_ADV, _h("000012347f0003" + "00" * 16)),
    "sns_wd_short": _header(MsgType.SNS_WD, b"\x00\x12"),
}


MALFORMED_01 = {
    "announce_01_head": _header(MsgType.ANNOUNCE_INFO_ADV,
                                _h(ANNOUNCE_BODY_01)[:23]),
    "announce_01_name": _header(MsgType.ANNOUNCE_INFO_ADV,
                                _h(ANNOUNCE_BODY_01)[:-3]),
    "announce_01_encoding": _header(MsgType.ANNOUNCE_INFO_ADV,
                                    _h(ANNOUNCE_BODY_01)[:-1]),
    "subscribe_01": _header(MsgType.SUBSCRIBE_INFO_ADV,
                            _h(SUB_01_HEX)[7:-1]),
    "subscribe_01_head": _header(MsgType.SUBSCRIBE_INFO_ADV,
                                 _h(SUB_01_HEX)[7:50]),
}
_CASES = ([(n, False) for n in sorted(MALFORMED)]
          + [(n, True) for n in sorted(MALFORMED_01)])


def _malformed(name):
    return MALFORMED.get(name) or MALFORMED_01[name]


@pytest.mark.parametrize("name,scoped", _CASES)
def test_malformed_strict_rejects(name, scoped):
    with pytest.raises(WireError):
        ControlReader(strict=True, scoped=scoped).feed(_malformed(name))


@pytest.mark.parametrize("name,scoped", _CASES)
def test_malformed_lenient_skips_and_counts(name, scoped):
    reader = ControlReader(scoped=scoped)
    good = _h(SNS_WD_HEX)
    msgs = reader.feed(good + _malformed(name) + good)
    assert [m.type for m in msgs] == [MsgType.SNS_WD, MsgType.SNS_WD]
    assert reader.malformed == 1 and reader.last_error


def test_unknown_type_skipped_and_counted():
    unknown = _header(42, b"future") + _header(MsgType.DATA_OBJECT, b"x")
    with pytest.raises(WireError):
        ControlReader(strict=True).feed(unknown)
    reader = ControlReader()
    msgs = reader.feed(unknown + _h(SNS_WD_HEX))
    assert [m.type for m in msgs] == [MsgType.SNS_WD]
    assert reader.unknown == 2


def test_version_other_than_1_counted_and_decoded():
    wire = _h(CONNECT_HEX)
    bad = b"\x02" + wire[1:]
    with pytest.raises(WireError):
        ControlReader(strict=True).feed(bad)
    reader = ControlReader()
    assert reader.feed(bad) == [(MsgType.CONNECT, CONNECT, 2)]
    assert reader.bad_version == 1


def test_oversize_length_discarded_without_buffering():
    reader = ControlReader(max_message_size=64)
    big = _header(MsgType.ANNOUNCE_INFO_ADV, b"\xaa" * 1000)
    good = _h(SNS_WD_HEX)
    got = []
    for i in range(0, len(big), 100):
        got += reader.feed(big[i:i + 100])
        assert reader.buffered <= 100
    got += reader.feed(good)
    assert [m.type for m in got] == [MsgType.SNS_WD]
    assert reader.oversize == 1
    with pytest.raises(WireError):
        ControlReader(strict=True, max_message_size=64).feed(big[:7])


def test_declared_length_past_the_data_waits():
    reader = ControlReader()
    assert reader.feed(_h(SNS_WD_HEX)[:-1]) == []
    assert reader.feed(_h(SNS_WD_HEX)[-1:]) == [(MsgType.SNS_WD,
                                                  NodeSet(0x1234), 1)]


@pytest.mark.parametrize("encoding", [0, 14, 17, 20, 24, 255])
def test_announce_rejects_unknown_encoding(encoding):
    body = _h(ANNOUNCE_HEAD) + bytes([encoding])
    with pytest.raises(WireError, match="not a known MoQT draft"):
        decode_body(MsgType.ANNOUNCE_INFO_ADV, body, scoped=False)
    body = _h(ANNOUNCE_HEAD_01) + bytes([encoding])
    with pytest.raises(WireError, match="not a known MoQT draft"):
        decode_body(MsgType.ANNOUNCE_INFO_ADV, body)


@pytest.mark.parametrize("cut,what", [(1, "encoding"), (2, "flags")])
def test_announce_rejects_missing_flags_or_encoding(cut, what):
    with pytest.raises(WireError, match=f"ANNOUNCE_INFO {what}"):
        decode_body(MsgType.ANNOUNCE_INFO_ADV, _h(ANNOUNCE_BODY)[:-cut],
                    scoped=False)
    with pytest.raises(WireError, match=f"ANNOUNCE_INFO {what}"):
        decode_body(MsgType.ANNOUNCE_INFO_ADV, _h(ANNOUNCE_BODY_01)[:-cut])


def test_encoders_refuse_what_cannot_be_framed():
    with pytest.raises(WireError):
        AnnounceInfo(1, 2, (b"x",), encoding=20).encode()
    with pytest.raises(WireError):
        ConnectResponse(ConnectCode.OK).encode()
    with pytest.raises(WireError):
        AnnounceInfo(1, 2, tuple(b"x" for _ in range(256))).encode()
    with pytest.raises(WireError):
        AnnounceInfo(1, 2, (b"x" * 65536,)).encode()
    with pytest.raises(WireError):
        encode_message(MsgType.SNS_ADV, NODE)


def test_trailing_bytes_after_known_fields_ignored():
    """Later library versions may append fields; the known ones still
    decode, as in the library."""
    body = _h(ANNOUNCE_BODY) + b"\x07\x07"
    assert decode_body(MsgType.ANNOUNCE_INFO_ADV, body, False) == ANNOUNCE


# -- session (sans-I/O) ----------------------------------------------

LOCAL = NodeInfo(LEAF_ID, NodeType.STUB, "aiomoqt-peer", metric=1 << 32)


def _enc(msg_type, body):
    return encode_message(msg_type, body, scoped=False)


def _dialer(alpn=ALPN_UNSCOPED):
    """The session cases below run on the unscoped wire, the vectors'."""
    s = PeerSession(LOCAL, dialer=True, alpn=alpn)
    s.start(0)
    s.take_output()
    return s


def test_dialer_ignores_bytes_off_its_control_stream():
    s = _dialer()
    assert s.control_data(4, _h(ANNOUNCE_NS_HEX)) == [] and s.stray == 1


def test_dialer_opens_with_connect():
    s = PeerSession(LOCAL, dialer=True, alpn=ALPN_UNSCOPED)
    s.start(0)
    assert s.take_output() == [encode_message(MsgType.CONNECT, Connect(LOCAL))]
    assert s.state == "connecting"


def test_acceptor_answers_connect_and_tolerates_early_sns():
    s = PeerSession(LOCAL, dialer=False, alpn=ALPN_UNSCOPED)
    events = s.control_data(0, _h(CONNECT_HEX)[:10])
    assert events == [] and s.control_stream == 0
    events = s.control_data(0, _h(CONNECT_HEX)[10:] + _h(SNS_ADV_HEX))
    assert [e.kind for e in events] == ["connected", "sns"]
    assert s.take_output() == [encode_message(
        MsgType.CONNECT_RESPONSE, ConnectResponse(ConnectCode.OK, LOCAL))]
    assert s.remote == CONNECT.node and s.sns_in[0x1234].body == SNS


def test_dialer_takes_sns_before_connect_response():
    s = PeerSession(LOCAL, dialer=True, alpn=ALPN_UNSCOPED)
    s.start(0)
    events = s.control_data(0, _h(SNS_ADV_HEX + CONNECT_OK_HEX))
    assert [e.kind for e in events] == ["sns", "connected"]
    assert s.remote == CONNECT_OK.node


def test_session_skips_bad_message_and_keeps_going():
    s = PeerSession(LOCAL, dialer=True, alpn=ALPN_UNSCOPED)
    s.start(0)
    events = s.control_data(0, _h(CONNECT_OK_HEX) + MALFORMED["announce_name"]
                            + _h(ANNOUNCE_NS_HEX))
    assert [e.kind for e in events] == ["connected", "announce"]
    assert s.reader.malformed == 1 and s.state == "connected"


def test_session_checks_hashes():
    s = _dialer()
    forged = _enc(MsgType.ANNOUNCE_INFO_ADV, ANNOUNCE)
    events = s.control_data(0, forged + _h(ANNOUNCE_NS_HEX))
    assert [(e.kind, e.hash_ok) for e in events] == [("announce", False),
                                                     ("announce", True)]
    assert s.hash_mismatches == 1


def test_subscribe_seq_rules():
    from aiomoqt.moq_fabric.hashing import track_hashes
    th = track_hashes((b"ns",), b"t")

    def sub(seq, epoch=0, forward=1):
        return _enc(MsgType.SUBSCRIBE_INFO_ADV, SubscribeInfo(
            7, (b"ns",), b"t", *th, epoch=epoch, seq=seq, forward=forward))
    s = _dialer()
    kinds = [e.kind for e in s.control_data(0, sub(5))]
    assert kinds == ["subscribe"]
    assert s.control_data(0, sub(5)) == [] and s.duplicates == 1
    assert s.control_data(0, sub(4)) == [] and s.stale == 1
    assert s.control_data(0, sub(6, epoch=1)) == [] and s.stale == 2
    events = s.control_data(0, sub(6, forward=0))
    assert [(e.kind, e.note) for e in events] == [("subscribe", "update")]
    assert s.control_data(0, sub(32775 + 6)) == [] and s.stale == 3
    wrap = _dialer()
    wrap.control_data(0, sub(65535))
    assert wrap.control_data(0, sub(0))[0].body.seq == 0


def test_self_echo_and_withdraws():
    s = _dialer()
    echo = encode_message(MsgType.NODE_INFO_ADV, LOCAL)
    assert s.control_data(0, echo) == [] and s.self_echoes == 1
    adv = encode_message(MsgType.NODE_INFO_ADV, NODE)
    wd = encode_message(MsgType.NODE_INFO_WD, NODE)
    assert [e.kind for e in s.control_data(0, adv + adv + wd + wd)] == [
        "node", "node", "node_withdrawn"]
    assert NODE.node_id not in s.nodes


def test_data_headers_counted_not_decoded():
    s = _dialer()
    head = _h("130200000001f9deacf2c69f506d8000001388")
    inner = _h("51fff9deacf2c69f506d0580000005") + b"hello"
    events = s.stream_data(3, head[:5], False)
    events += s.stream_data(3, head[5:] + inner, False)
    events += s.stream_data(3, b"world", True)
    events += s.stream_data(7, head + b"x", True)
    assert [e.kind for e in events] == ["data_first"]
    flow = s.flows[(0, 0xf9deacf2c69f506d)]
    assert (flow.streams, flow.bytes, flow.sns) == (2, len(inner) + 6, 1)
    assert s.stream_data(11, _h("1300"), True) == [] and s.bad_data == 1
    s.datagram(_h("0e00000000010000000000abcdef") + b"hi")
    assert s.flows[(0, 0xabcdef)].datagrams == 1


def test_scoped_session_keys_by_scope():
    """moq-fabric-01: the same hash in two scopes is two tracks."""
    s = _dialer(ALPN)
    assert s.scoped and s.carries(SCOPE)
    a0 = AnnounceInfo(7, 0x99, (b"ns",), b"t", 0, 18, 0)
    a5 = AnnounceInfo(7, 0x99, (b"ns",), b"t", 0, 18, 5)
    events = s.control_data(0, encode_message(MsgType.ANNOUNCE_INFO_ADV, a0)
                            + encode_message(MsgType.ANNOUNCE_INFO_ADV, a5))
    assert [e.body.scope_id for e in events] == [0, 5]
    assert set(s.announces) == {a0.key, a5.key}
    s.datagram(_h(DG_01))
    s.datagram(_h("16000000123400000000" "00abcdef0000000000000000"))
    assert set(s.flows) == {(SCOPE, 0xabcdef), (0, 0xabcdef)}


def test_unscoped_session_sends_scope_0_only():
    s = _dialer()
    assert not s.carries(5) and s.carries(0)
    s.send(MsgType.ANNOUNCE_INFO_ADV, ANNOUNCE_01)
    s.send(MsgType.SUBSCRIBE_INFO_ADV, _sub01(1, None))
    assert s.take_output() == [] and s.scope_skipped == 2
    s.send(MsgType.ANNOUNCE_INFO_ADV, ANNOUNCE)
    assert s.take_output() == [_enc(MsgType.ANNOUNCE_INFO_ADV, ANNOUNCE)]


def test_connect_response_error_is_an_event():
    s = PeerSession(LOCAL, dialer=True)
    s.start(0)
    events = s.control_data(0, _h("010002000000020001" + CONNECT_OK_HEX))
    assert [(e.kind, e.body.code) for e in events] == [("connect_error", 1)]
    # Nothing after the refusal counts, in the same chunk or a later one.
    assert s.control_data(0, _h(CONNECT_OK_HEX)) == []
    assert s.state == "connecting"
