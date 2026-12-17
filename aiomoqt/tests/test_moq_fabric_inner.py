"""MoQT inner framing of moq-fabric data: moqx's d18 bytes both ways,
aiomoqt's own d18 decoder on what we write, moqx's quirks, bad input;
each announce encoding (d16, d18, d22, 23 as d22) round trip.

Vectors are moqx 7b67019's PeeringObject encoding (wire-spec §10.1).
"""
import pytest

from aiomoqt.messages import ObjectStatus
from aiomoqt.messages.data import ObjectDatagram, ObjectHeader, SubgroupHeader
from aiomoqt.context import profile_for
from aiomoqt.moq_fabric.inner import (DATAGRAM_MAX_INNER, MAX_OBJECT, P16,
                                   P18, P22, DatagramObject, StreamObject,
                                   SubgroupReader, SubgroupWriter,
                                   decode_datagram, draft_encoding,
                                   encode_datagram, encoding_profile,
                                   inner_alias)
from aiomoqt.moq_fabric.wire import (DataHeader, DataType, WireError,
                                  parse_data_header, rewrite_sns)
from aiomoqt.types import LOC_TIMESTAMP
from aiomoqt.utils.buffer import Buffer

H = 0xf9deacf2c69f506d   # (moq-test, live) / video

# Unscoped (moq-fabric 0.1.3) NEW_STREAM; moq-fabric-01 adds scope 0.
NEW_STREAM = "130200000001f9deacf2c69f506d8000001388"
NEW_STREAM_01 = "1b0200000001f9deacf2c69f506d00000000000000008000001388"
SG0_HEADER = "51fff9deacf2c69f506d0580"
SG7_HEADER = "55fff9deacf2c69f506d050780"
OBJ_HELLO = "00000568656c6c6f"
OBJ_WORLD = "000005776f726c64"
OBJ_EOG = "00000003"
DGRAM_OBJ0 = "04fff9deacf2c69f506d07806869"
DGRAM_OBJ3 = "00fff9deacf2c69f506d0703806869"


def _h(text):
    return bytes.fromhex(text)


def _obj(oid, payload=b"", status=ObjectStatus.NORMAL, sg=0, group=5,
         ext=None, flags=(True, False, False)):
    return StreamObject(group, sg, oid, status, ext, payload, 128, flags)


# -- moqx vectors ----------------------------------------------------

def test_subgroup_writer_matches_moqx():
    w = SubgroupWriter(H, 5, 0)
    assert w.header.hex() == SG0_HEADER
    assert w.object(0, b"hello").hex() == OBJ_HELLO
    assert w.object(1, b"world").hex() == OBJ_WORLD
    assert w.status(2, ObjectStatus.END_OF_GROUP).hex() == OBJ_EOG
    assert SubgroupWriter(H, 5, 7).header.hex() == SG7_HEADER


def test_new_stream_chunks_match_moqx():
    """chunk 1 = NEW_STREAM header + subgroup header + object 0."""
    hdr = DataHeader(DataType.NEW_STREAM, 1, H, 128, 5000).encode(False)
    w = SubgroupWriter(H, 5, 0)
    assert (hdr + w.header + w.object(0, b"hello")).hex() == (
        NEW_STREAM + SG0_HEADER + OBJ_HELLO)
    assert rewrite_sns(hdr, 18).hex() == (
        "130200000012f9deacf2c69f506d8000001388")
    hdr01 = DataHeader(DataType.NEW_STREAM, 1, H, 128, 5000).encode()
    assert (hdr01 + w.header).hex() == NEW_STREAM_01 + SG0_HEADER


@pytest.mark.parametrize("oid,hexed", [(0, DGRAM_OBJ0), (3, DGRAM_OBJ3)])
def test_datagram_matches_moqx(oid, hexed):
    assert encode_datagram(H, 7, oid, b"hi").hex() == hexed
    assert decode_datagram(_h(hexed)) == DatagramObject(
        7, oid, ObjectStatus.NORMAL, None, b"hi", 128, False)
    frame = _h("0e0000000001f9deacf2c69f506d" + hexed)
    hdr, off = parse_data_header(frame, datagram=True, scoped=False)
    assert (hdr.sns_id, hdr.fullname_hash, hdr.scope_id) == (1, H, 0)
    assert decode_datagram(frame[off:]).object_id == oid
    frame = _h("160000000001f9deacf2c69f506d0000000000000007" + hexed)
    hdr, off = parse_data_header(frame, datagram=True)
    assert (hdr.sns_id, hdr.fullname_hash, hdr.scope_id) == (1, H, 7)
    assert decode_datagram(frame[off:]).object_id == oid


def test_reader_decodes_moqx_stream_byte_by_byte():
    wire = _h(SG0_HEADER + OBJ_HELLO + OBJ_WORLD + OBJ_EOG)
    r = SubgroupReader()
    got = []
    for i in range(len(wire)):
        got += r.feed(wire[i:i + 1])
    assert got == [_obj(0, b"hello"), _obj(1, b"world"),
                   _obj(2, status=ObjectStatus.END_OF_GROUP)]
    r.finish()


def test_reader_decodes_subgroup_seven():
    got = SubgroupReader().feed(_h(SG7_HEADER + OBJ_HELLO))
    assert got == [_obj(0, b"hello", sg=7)]


@pytest.mark.parametrize("first,eog", [(True, True), (True, False),
                                       (False, True), (False, False)])
@pytest.mark.parametrize("encoding", [16, 18, 22])
def test_reader_gives_objects_the_headers_flags(encoding, first, eog):
    prof = encoding_profile(encoding)
    h = SubgroupHeader(track_alias=inner_alias(H, prof), group_id=5,
                       subgroup_id=1, extensions_present=True,
                       first_object=first, end_of_group=eog, prof=prof)
    wire = bytes(h.serialize().data) + b"".join(
        h.next_object_bytes(b"x", None, ObjectStatus.NORMAL, o)
        for o in (3, 4))
    flags = (first and encoding != 16, eog, False)
    assert SubgroupReader(encoding=encoding).feed(wire) == [
        _obj(3, b"x", sg=1, flags=flags), _obj(4, b"x", sg=1, flags=flags)]


# -- our bytes through aiomoqt's d18 decoder --------------------------

def test_aiomoqt_d18_decoder_reads_our_stream():
    w = SubgroupWriter(H, 9, 3)
    objs = [(1, b"a" * 10, {LOC_TIMESTAMP: 1794777763064534}),
            (4, b"b" * 300, None), (5, b"", None)]
    wire = w.header + b"".join(w.object(o, p, e) for o, p, e in objs[:2])
    wire += w.status(5, ObjectStatus.END_OF_TRACK)
    buf = Buffer(data=wire, vi64=True)
    stype = buf.pull_uint_vi64()
    h = SubgroupHeader.deserialize(buf, stype, prof=P18)
    assert (h.track_alias, h.group_id, h.subgroup_id, h.first_object,
            h.extensions_present) == (H, 9, 3, True, True)
    prev = None
    seen = []
    while buf.tell() < len(wire):
        o = ObjectHeader(object_id=0)
        o.deserialize_into(buf, len(wire), True, prev, True)
        prev = o.object_id
        seen.append((o.object_id, o.payload, o.extensions, o.status))
    assert seen == [(1, b"a" * 10, {LOC_TIMESTAMP: 1794777763064534},
                     ObjectStatus.NORMAL),
                    (4, b"b" * 300, None, ObjectStatus.NORMAL),
                    (5, b"", None, ObjectStatus.END_OF_TRACK)]


def test_aiomoqt_d18_decoder_reads_our_datagram():
    data = encode_datagram(H, 2, 6, b"xyz", {LOC_TIMESTAMP: 42},
                           end_of_group=True)
    buf = Buffer(data=data, vi64=True)
    dtype = buf.pull_uint_vi64()
    d = ObjectDatagram.deserialize(buf, len(data), dtype, prof=P18)
    assert (d.track_alias, d.group_id, d.object_id, d.payload,
            d.extensions, d.end_of_group) == (H, 2, 6, b"xyz",
                                              {LOC_TIMESTAMP: 42}, True)
    assert decode_datagram(data).extensions == {LOC_TIMESTAMP: 42}


# -- moqx quirks ------------------------------------------------------

def test_first_object_set_mid_subgroup():
    """moqx sets FIRST_OBJECT when it starts forwarding mid-subgroup; the
    first id is then absolute."""
    w = SubgroupWriter(H, 5, 0)
    wire = w.header + w.object(12, b"x") + w.object(13, b"y")
    assert [o.object_id for o in SubgroupReader().feed(wire)] == [12, 13]


@pytest.mark.parametrize("status", [ObjectStatus.NORMAL,
                                    ObjectStatus.END_OF_GROUP,
                                    ObjectStatus.END_OF_TRACK])
def test_statuses_moqx_sends(status):
    w = SubgroupWriter(H, 5, 0)
    tail = (w.object(0, b"p") if status == ObjectStatus.NORMAL
            else w.status(0, status))
    (obj,) = SubgroupReader().feed(w.header + tail)
    assert obj.status == status


def test_status_datagram():
    data = encode_datagram(H, 4, 9, status=ObjectStatus.END_OF_GROUP)
    assert decode_datagram(data).status == ObjectStatus.END_OF_GROUP


def test_extension_block_present_on_every_object():
    w = SubgroupWriter(H, 5, 0)
    assert w.object(0, b"z")[1] == 0x00          # empty block, length 0
    assert w.status(1, ObjectStatus.END_OF_GROUP)[1] == 0x00


# -- malformed --------------------------------------------------------

@pytest.mark.parametrize("hexed", [
    "05fff9deacf2c69f506d",      # FETCH header
    "16",                         # subgroup id mode 3 (reserved)
    "00",                         # datagram type on a stream
])
def test_reader_rejects_non_subgroup_streams(hexed):
    with pytest.raises(WireError):
        SubgroupReader().feed(_h(hexed) + b"\x00" * 16)


def test_reader_rejects_oversize_object():
    w = SubgroupWriter(H, 5, 0)
    r = SubgroupReader(max_object=100)
    with pytest.raises(WireError):
        r.feed(w.header + w.object(0, b"q" * 101))
    with pytest.raises(WireError):
        SubgroupWriter(H, 5, 0).object(0, b"q" * (MAX_OBJECT + 1))


@pytest.mark.parametrize("cut", [3, 11, 14, 18])
def test_reader_truncated_at_fin(cut):
    wire = _h(SG0_HEADER + OBJ_HELLO)[:cut]
    r = SubgroupReader()
    assert r.feed(wire) == []
    with pytest.raises(WireError):
        r.finish()


def test_reader_unknown_status_rejected():
    w = SubgroupWriter(H, 5, 0)
    with pytest.raises(WireError):
        SubgroupReader().feed(w.header + _h("00000002"))


def test_writer_needs_rising_ids():
    w = SubgroupWriter(H, 5, 0)
    w.object(3, b"a")
    with pytest.raises(ValueError):
        w.object(3, b"b")


@pytest.mark.parametrize("hexed", [
    "10fff9deacf2c69f506d0780",   # subgroup type as a datagram
    "04fff9deacf2c6",              # truncated alias
    "04",                          # type only
    "",
])
def test_datagram_rejects(hexed):
    with pytest.raises(WireError):
        decode_datagram(_h(hexed))


def test_datagram_cap():
    assert len(encode_datagram(H, 1, 1, b"d" * (DATAGRAM_MAX_INNER - 13))) \
        == DATAGRAM_MAX_INNER
    with pytest.raises(WireError):
        encode_datagram(H, 1, 1, b"d" * (DATAGRAM_MAX_INNER - 12))


# -- encodings ---------------------------------------------------------

ENCODINGS = [(16, P16, 0x11), (18, P18, 0x51), (22, P22, 0x51),
             (23, P22, 0x51)]


def test_encoding_profiles_and_publisher_drafts():
    assert [encoding_profile(e) for e, _, _ in ENCODINGS] == [
        p for _, p, _ in ENCODINGS]
    assert P22 is profile_for(22)
    with pytest.raises(WireError):
        encoding_profile(20)
    assert [draft_encoding(d) for d in (16, 18, 20, 22, 23)] == [
        16, 18, 18, 22, 23]
    with pytest.raises(ValueError):
        draft_encoding(14)


def test_d16_vectors():
    """RFC 9000 varints, no FIRST_OBJECT bit; small fields as in d18."""
    w = SubgroupWriter(H, 5, 0, encoding=16)
    assert w.header.hex() == "11f9deacf2c69f506d0580"
    assert w.object(0, b"hello").hex() == OBJ_HELLO
    assert w.status(1, ObjectStatus.END_OF_GROUP).hex() == OBJ_EOG
    assert SubgroupWriter(H, 5, 7, encoding=16).header.hex() == (
        "15f9deacf2c69f506d050780")
    assert encode_datagram(H, 7, 0, b"hi", encoding=16).hex() == (
        "04f9deacf2c69f506d07806869")


def test_d16_alias_fits_an_rfc9000_varint():
    h = 0x96a63ad613d4b4ef
    assert inner_alias(h, P16) == 0x16a63ad613d4b4ef
    assert inner_alias(h, P18) == inner_alias(h, P22) == h
    assert SubgroupWriter(h, 1, 0, encoding=16).header.hex() == (
        "11d6a63ad613d4b4ef0180")


@pytest.mark.parametrize("encoding,prof,stype", ENCODINGS)
def test_stream_round_trip_per_encoding(encoding, prof, stype):
    w = SubgroupWriter(H, 9, 0, encoding=encoding)
    objs = [(0, b"a" * 10, {LOC_TIMESTAMP: 1794777763064534}),
            (4, b"b" * 300, None)]
    wire = w.header + b"".join(w.object(o, p, e) for o, p, e in objs)
    wire += w.status(5, ObjectStatus.END_OF_GROUP)
    assert wire[0] == stype
    r = SubgroupReader(encoding=encoding)
    got = []
    for i in range(len(wire)):
        got += r.feed(wire[i:i + 1])
    r.finish()
    flags = (prof.vi64, False, False)
    assert got == [_obj(0, b"a" * 10, group=9, flags=flags,
                        ext={LOC_TIMESTAMP: 1794777763064534}),
                   _obj(4, b"b" * 300, group=9, flags=flags),
                   _obj(5, status=ObjectStatus.END_OF_GROUP, group=9,
                        flags=flags)]
    buf = Buffer(data=wire, vi64=prof.vi64)
    h = SubgroupHeader.deserialize(buf, buf.pull_vint(), prof=prof)
    assert (h.track_alias, h.group_id, h.first_object) == (
        inner_alias(H, prof), 9, prof.vi64)


@pytest.mark.parametrize("encoding,prof,stype", ENCODINGS)
def test_datagram_round_trip_per_encoding(encoding, prof, stype):
    data = encode_datagram(H, 2, 6, b"xyz", {LOC_TIMESTAMP: 42},
                           end_of_group=True, encoding=encoding)
    assert decode_datagram(data, encoding) == DatagramObject(
        2, 6, ObjectStatus.NORMAL, {LOC_TIMESTAMP: 42}, b"xyz", 128, True)
    buf = Buffer(data=data, vi64=prof.vi64)
    d = ObjectDatagram.deserialize(buf, len(data), buf.pull_vint(),
                                   prof=prof)
    assert (d.track_alias, d.payload) == (inner_alias(H, prof), b"xyz")


def test_encoding_23_is_framed_as_22():
    for build in (lambda e: SubgroupWriter(H, 5, 7, encoding=e).header,
                  lambda e: encode_datagram(H, 7, 3, b"hi", encoding=e)):
        assert build(23) == build(22) == build(18)


def test_reader_in_another_encoding_rejects_the_stream():
    w = SubgroupWriter(H, 5, 0)
    with pytest.raises(WireError):
        SubgroupReader(encoding=16).feed(w.header + w.object(0, b"hello"))
