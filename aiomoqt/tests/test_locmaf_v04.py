"""LOCMAF 0.4 (draft-einarsson-moq-locmaf-02) beside 0.3 (locmaf-01):
fields 18 and 20, the track-level canonical trun version, boxes after
or inside the moof/mdat pair, the catalog signal, and one Object pinned
byte for byte under each version.

The builders and vectors mirror a second implementation's version-04
tests, so both decode the same bytes to the same chunks."""
import random
import struct
from types import SimpleNamespace

import pytest

from aiomoqt.media.broadcast import MediaSubscriber
from aiomoqt.media.catalog import Catalog, CatalogTrack, InitData
from aiomoqt.media.locmaf import (
    FIELD_DELETED, FIELD_SEQUENCE_NUMBER as SEQ,
    FIELD_SEQUENCE_NUMBER_STEP as STEP, LOCMAF_VERSION, LOCMAF_VERSION_03,
    SUPPORTED_LOCMAF_VERSIONS, GroupState, LocmafDecoder, LocmafEncoder,
    LocmafError, LocmafMalformed, LocmafObject, TrackContext, parse_chunk,
    parse_object, reconstruct, serialize_object, _vi64, _zigzag,
)

SYNC = 0x02000000
NON_SYNC = 0x01010000
V03, V04 = LOCMAF_VERSION_03, LOCMAF_VERSION


# -- ISO BMFF builders -------------------------------------------------

def u16(v):
    return struct.pack('>H', v)


def u32(v):
    return struct.pack('>I', v & 0xFFFFFFFF)


def i32(v):
    return struct.pack('>i', v)


def box(kind, *parts):
    body = b''.join(parts)
    return u32(8 + len(body)) + kind.encode() + body


def full_box(kind, version, flags, *parts):
    return box(kind, u32(version << 24 | flags), *parts)


def build_init(handler='vide', track_id=1, timescale=90000,
               edit_list=False):
    """ftyp + moov with one avc1 (vide) or mp4a (soun) trak."""
    zeros = bytes
    if handler == 'soun':
        fields = (zeros(6) + u16(1) + u16(0) + u16(0) + u32(0) + u16(2)
                  + u16(16) + u16(0) + u16(0) + u32(48000 << 16))
        esds = full_box('esds', 0, 0, bytes((
            3, 0x19, 0, 1, 0, 4, 0x11, 0x40, 0x15, 0, 0, 0, 0, 0, 0, 0, 0,
            0, 0, 0, 5, 2, 0x12, 0x10, 6, 1, 2)))
        entry = box('mp4a', fields, esds)
        media_header = full_box('smhd', 0, 0, u32(0))
    else:
        fields = (zeros(6) + u16(1) + zeros(16) + u16(640) + u16(360)
                  + u32(0x00480000) + u32(0x00480000) + u32(0) + u16(1)
                  + zeros(32) + u16(0x18) + u16(0xFFFF))
        entry = box('avc1', fields, box('avcC', bytes(
            (1, 100, 0, 40, 0xFF, 0xE1, 0, 0, 1, 0))))
        media_header = full_box('vmhd', 0, 1, zeros(8))
    tkhd = full_box('tkhd', 0, 7, u32(0), u32(0), u32(track_id), u32(0),
                    u32(0), zeros(8), u16(0) * 4, zeros(36),
                    u32(640 << 16), u32(360 << 16))
    mdhd = full_box('mdhd', 0, 0, u32(0), u32(0), u32(timescale), u32(0),
                    u16(0x55C4), u16(0))
    hdlr = full_box('hdlr', 0, 0, u32(0), handler.encode(), zeros(12),
                    b'\0')
    stbl = box('stbl', full_box('stsd', 0, 0, u32(1), entry),
               full_box('stts', 0, 0, u32(0)), full_box('stsc', 0, 0, u32(0)),
               full_box('stsz', 0, 0, u32(0), u32(0)),
               full_box('stco', 0, 0, u32(0)))
    dinf = box('dinf', full_box('dref', 0, 0, u32(1),
                                full_box('url ', 0, 1)))
    edts = ([box('edts', full_box('elst', 0, 0, u32(1), u32(0), u32(3000),
                                  u16(1), u16(0)))] if edit_list else [])
    trak = box('trak', tkhd, *edts, box('mdia', mdhd, hdlr, box(
        'minf', media_header, dinf, stbl)))
    mvhd = full_box('mvhd', 0, 0, u32(0), u32(0), u32(1000), u32(0),
                    u32(0x00010000), u16(0x0100), zeros(10), zeros(36),
                    zeros(24), u32(track_id + 1))
    trex = full_box('trex', 0, 0, u32(track_id), u32(1), u32(0), u32(0),
                    u32(0))
    return (box('ftyp', b'iso6', u32(0), b'iso6', b'cmfc')
            + box('moov', mvhd, trak, box('mvex', trex)))


def build_chunk(samples, bmdt=0, seq=1, track_id=1, tfhd=None, trun=None,
                trun_version=None, mdat=None, pre=(), trailing=()):
    """pre boxes, moof(mfhd, traf(tfhd, tfdt v1, trun)), mdat, trailing.
    samples: (duration, size, flags, cto)."""
    tfhd = tfhd or {}
    trun = trun or dict(duration=True, size=True, flags=True,
                        cto=any(s[3] for s in samples))
    negative = (trun_version == 1 if trun_version is not None
                else any(s[3] < 0 for s in samples))
    tf_flags, tf_vals = 0x020000, []
    for bit, key in ((0x08, 'duration'), (0x10, 'size'), (0x20, 'flags')):
        if key in tfhd:
            tf_flags |= bit
            tf_vals.append(u32(tfhd[key]))
    tr_flags = 0x001
    for bit, key in ((0x100, 'duration'), (0x200, 'size'), (0x400, 'flags'),
                     (0x800, 'cto')):
        if trun.get(key):
            tr_flags |= bit

    def moof(offset):
        rows = []
        for dur, size, flags, cto in samples:
            for key, v in (('duration', u32(dur)), ('size', u32(size)),
                           ('flags', u32(flags)),
                           ('cto', i32(cto) if negative else u32(cto))):
                if trun.get(key):
                    rows.append(v)
        traf = box('traf',
                   full_box('tfhd', 0, tf_flags, u32(track_id), *tf_vals),
                   full_box('tfdt', 1, 0, struct.pack('>Q', bmdt)),
                   full_box('trun', 1 if negative else 0, tr_flags,
                            u32(len(samples)), i32(offset), *rows))
        return box('moof', full_box('mfhd', 0, 0, u32(seq)), traf)
    m = moof(len(moof(0)) + 8)
    payload = mdat if mdat is not None else bytes(sum(s[1] for s in samples))
    return b''.join(pre) + m + box('mdat', payload) + b''.join(trailing)


def ctx(version, **init):
    return TrackContext.from_init(build_init(**init), version)


def boxes(chunk):
    out, pos = [], 0
    while pos < len(chunk):
        size, kind = struct.unpack_from('>I4s', chunk, pos)
        out.append(kind.decode())
        pos += size
    return out


def mfhd_seq(chunk):
    at = chunk.index(b'mfhd')
    return struct.unpack_from('>I', chunk, at + 8)[0]


def trun_version(chunk):
    return chunk[chunk.index(b'trun') + 4]


def round_trip(group, context):
    """(objects, wires, rebuilt chunks) of one group."""
    enc, dec = GroupState(), GroupState()
    encoder = LocmafEncoder(context)
    out = []
    for i, chunk in enumerate(group):
        wire = encoder.encode(chunk, enc, i)
        obj = parse_object(wire)
        out.append((obj, wire, reconstruct(obj, dec, context, i)[0]))
    return out


def sequence_group(numbers):
    return [build_chunk([(3000, 10 + i, SYNC if i == 0 else NON_SYNC, 0)],
                        bmdt=90000 + 3000 * i, seq=n)
            for i, n in enumerate(numbers)]


# -- versions ----------------------------------------------------------

def test_versions_and_track_context():
    assert LOCMAF_VERSION == '0.4'
    assert SUPPORTED_LOCMAF_VERSIONS == ('0.4', '0.3')
    with pytest.raises(LocmafError):
        ctx('0.5')
    c = ctx(V04)
    assert (c.version, c.video, c.edit_list) == ('0.4', True, False)
    assert ctx(V03, edit_list=True).edit_list
    assert not ctx(V04, handler='soun', track_id=2, timescale=48000).video


# -- fields 18 and 20 (locmaf-02 §10.1, §12.3) -------------------------

def _full(extra=b''):
    props = _vi64(14) + _vi64(0) + _vi64(10) + _vi64(0) + extra
    return _vi64(2) + _vi64(len(props)) + props


def _delta(props):
    return _vi64(3) + _vi64(len(props)) + props


def test_field_18_parses_and_0_3_ignores_it():
    wire = _full(_vi64(SEQ) + _vi64(7))
    for version, want in ((V04, 7), (V03, 0)):
        chunk = LocmafDecoder(build_init(), version).push(0, 0, wire)
        assert mfhd_seq(chunk) == want


def test_0_4_rejects_misplaced_sequence_fields_and_0_3_ignores_them():
    full20 = _full(_vi64(STEP) + _vi64(2))
    with pytest.raises(LocmafMalformed, match='field 20'):
        LocmafDecoder(build_init(), V04).push(0, 0, full20)
    assert LocmafDecoder(build_init(), V03).push(0, 0, full20)
    for version in (V04, V03):
        dec = LocmafDecoder(build_init(), version)
        dec.push(0, 0, _full())
        delta18 = _delta(_vi64(SEQ) + _vi64(2))
        if version == V04:
            with pytest.raises(LocmafMalformed, match='field 18'):
                dec.push(0, 1, delta18)
        else:
            assert mfhd_seq(dec.push(0, 1, delta18)) == 0


def test_sequence_number_and_step_ranges():
    with pytest.raises(LocmafMalformed, match='32 bits'):
        LocmafDecoder(build_init(), V04).push(
            0, 0, _full(_vi64(SEQ) + _vi64(1 << 32)))
    dec = LocmafDecoder(build_init(), V04)
    dec.push(0, 0, _full())
    with pytest.raises(LocmafMalformed, match='step'):
        dec.push(0, 1, _delta(_vi64(STEP) + _vi64(_zigzag(1 << 31))))


def _steps(numbers):
    out = []
    for obj, _, _ in round_trip(sequence_group(numbers), ctx(V04)):
        f = obj.fields
        out.append(('full', f.get(SEQ)) if obj.full else ('step', f.get(STEP)))
        assert FIELD_DELETED not in f
    return out


def test_sequence_number_encoding():
    assert _steps([5, 6, 7, 8]) == [('full', 5), ('step', _zigzag(1)),
                                    ('step', None), ('step', None)]
    assert _steps([9, 9, 9]) == [('full', 9), ('step', None), ('step', None)]
    assert _steps([0, 0]) == [('full', None), ('step', None)]
    assert _steps([10, 11, 3, 4, 4]) == [
        ('full', 10), ('step', _zigzag(1)), ('step', _zigzag(-9)),
        ('step', _zigzag(9)), ('step', _zigzag(-1))]
    wrap = [0xFFFFFFFE, 0xFFFFFFFF, 0, 1]
    assert _steps(wrap) == [('full', 0xFFFFFFFE), ('step', _zigzag(1)),
                            ('step', None), ('step', None)]
    assert [mfhd_seq(c) for _, _, c in round_trip(
        sequence_group(wrap), ctx(V04))] == wrap


def test_deleting_field_20_resets_the_step():
    dec = LocmafDecoder(build_init(), V04)
    dec.push(0, 0, _full(_vi64(SEQ) + _vi64(5)))
    assert mfhd_seq(dec.push(0, 1, _delta(_vi64(STEP) + _vi64(
        _zigzag(1))))) == 6
    assert mfhd_seq(dec.push(0, 2, _delta(b''))) == 7
    deleted = _vi64(FIELD_DELETED) + _vi64(1) + _vi64(STEP)
    assert mfhd_seq(dec.push(0, 3, _delta(deleted))) == 7


def test_0_4_restores_sequence_numbers_and_0_3_rebuilds_zero():
    group = sequence_group([1, 2, 3, 7, 7])
    assert [mfhd_seq(c) for _, _, c in round_trip(group, ctx(V04))] == [
        1, 2, 3, 7, 7]
    v03 = round_trip(group, ctx(V03))
    assert [mfhd_seq(c) for _, _, c in v03] == [0] * 5
    assert not any(SEQ in o.fields or STEP in o.fields for o, _, _ in v03)


# -- canonical trun version (locmaf-02 §15.6) --------------------------

def _trun_version(context, cto):
    chunk = build_chunk([(3000, 4, SYNC, cto)], track_id=context.track_id)
    return trun_version(round_trip([chunk], context)[0][2])


def test_trun_version_follows_the_track_under_0_4():
    assert [_trun_version(ctx(V04), c) for c in (0, 3000, -3000)] == [1, 1, 1]
    elst = ctx(V04, edit_list=True)
    assert [_trun_version(elst, c) for c in (3000, -3000)] == [0, 1]
    audio = ctx(V04, handler='soun', track_id=2, timescale=48000)
    assert [_trun_version(audio, c) for c in (0, -1024)] == [0, 1]
    assert [_trun_version(ctx(V03), c) for c in (0, 3000, -3000)] == [0, 0, 1]


# -- boxes after or inside the moof/mdat pair (locmaf-02 §8) -----------

_SAMPLE = [(3000, 3, SYNC, 0)]
_STYP = box('styp', b'cmfc', u32(0), b'cmfc')


def test_0_4_drops_a_box_after_the_last_mdat():
    chunk = build_chunk(_SAMPLE, pre=[_STYP], trailing=[box('free')])
    obj, _, rebuilt = round_trip([chunk], ctx(V04))[0]
    assert obj.raw_boxes is None and boxes(rebuilt) == ['styp', 'moof', 'mdat']
    obj, _, rebuilt = round_trip([chunk], ctx(V03))[0]
    assert obj.raw_boxes == chunk == rebuilt


def test_a_trailing_mdat_is_never_dropped():
    chunk = build_chunk(_SAMPLE, trailing=[box('mdat', b'\1')])
    assert round_trip([chunk], ctx(V04))[0][0].raw_boxes == chunk


def test_a_box_between_moof_and_mdat_rides_whole_as_raw_boxes():
    regular = build_chunk(_SAMPLE, seq=0)
    moof_end = struct.unpack_from('>I', regular)[0]
    between = (_STYP + regular[:moof_end] + box('free')
               + regular[moof_end:])
    for version in (V04, V03):
        state = GroupState()
        encoder = LocmafEncoder(ctx(version))
        encoder.encode(regular, state, 0)
        wire = encoder.encode(between, state, 1)
        assert parse_object(wire).raw_boxes == between
        assert state.fields is None


# -- one Object pinned byte for byte -----------------------------------

# One sample of 3000 ticks, sync flags, offset 3000, sequence number 42,
# 4-byte payload.
_PROPS = (_vi64(4) + _vi64(3000) + _vi64(5) + _vi64(2) + _vi64(_zigzag(3000))
          + _vi64(8) + _vi64(SYNC) + _vi64(10) + _vi64(90000) + _vi64(14)
          + _vi64(1) + _vi64(SEQ) + _vi64(42))
_MDAT = bytes.fromhex('deadbeef')
_WIRE = _vi64(2) + _vi64(len(_PROPS)) + _PROPS + _MDAT


def _source(version):
    return build_chunk([(3000, 4, SYNC, 3000)], bmdt=90000,
                       seq=0 if version == V03 else 42,
                       trun_version=0 if version == V03 else 1,
                       tfhd=dict(duration=3000, size=4, flags=SYNC),
                       trun=dict(cto=True), mdat=_MDAT)


def test_pinned_wire_bytes():
    assert _WIRE.hex() == ('0214' '048bb8' '05029770' '08e2000000'
                           '0ac15f90' '0e01' '122a' 'deadbeef')
    obj = LocmafObject(True, {4: 3000, 5: (_zigzag(3000),), 8: SYNC,
                              10: 90000, 14: 1, SEQ: 42}, mdat=_MDAT)
    assert serialize_object(obj) == _WIRE


@pytest.mark.parametrize('version', [V04, V03])
def test_pinned_object_rebuilds_and_reencodes(version):
    assert LocmafDecoder(build_init(), version).push(0, 0, _WIRE) \
        == _source(version)
    again = LocmafEncoder(ctx(version)).encode(_source(version),
                                               GroupState(), 0)
    if version == V04:
        assert again == _WIRE
    else:
        assert SEQ not in parse_object(again).fields


def test_random_video_group_round_trips_under_both_versions():
    rng = random.Random(5)
    group = []
    for i in range(12):
        size = 50 + rng.randrange(500)
        flags = SYNC if i == 0 else NON_SYNC
        cto = (0, 6000, -3000)[i % 3]
        group.append(build_chunk(
            [(3000, size, flags, cto)], bmdt=3000 * i, seq=100 + i,
            trun_version=1, tfhd=dict(duration=3000, size=size, flags=flags),
            trun=dict(cto=cto != 0), mdat=rng.randbytes(size)))
    assert [c for _, _, c in round_trip(group, ctx(V04))] == group
    v03 = [c for _, _, c in round_trip(group, ctx(V03))]
    assert [mfhd_seq(c) for c in v03] == [0] * 12
    assert [trun_version(c) for c in v03] == [
        1 if i % 3 == 2 else 0 for i in range(12)]


# -- composition offset range (locmaf-01/-02 §15.6) ----------------------

_BIG = (0x80000000, 0xFFFFFFFF)


def _big_chunk(ctos):
    return build_chunk([(3000, 4, SYNC if i == 0 else NON_SYNC, c)
                        for i, c in enumerate(ctos)], seq=0,
                       tfhd=dict(duration=3000, size=4))


def _big_wire(version, ctos):
    """A full object carrying `ctos` as field 5, built directly."""
    obj = LocmafObject(True, {4: 3000, 5: tuple(_zigzag(c) for c in ctos),
                              6: 4, 8: SYNC, 10: 0, 14: len(ctos)},
                       mdat=bytes(4 * len(ctos)))
    return serialize_object(obj)


def test_0_3_carries_unsigned_offsets_in_a_version_0_trun():
    context = ctx(V03)
    [(obj, _, rebuilt)] = round_trip([_big_chunk(_BIG)], context)
    assert obj.raw_boxes is None
    assert tuple(obj.fields[5]) == tuple(_zigzag(c) for c in _BIG)
    assert trun_version(rebuilt) == 0
    assert parse_chunk(rebuilt, context).ctos == list(_BIG)
    out = LocmafDecoder(build_init(), V03).push(0, 0, _big_wire(V03, _BIG))
    assert trun_version(out) == 0
    assert parse_chunk(out, context).ctos == list(_BIG)


def test_0_4_keeps_offsets_signed():
    encoder = LocmafEncoder(ctx(V04, edit_list=True))
    wire = encoder.encode(_big_chunk(_BIG), GroupState(), 0)
    assert parse_object(wire).raw_boxes is not None
    assert encoder.raw_fallbacks == 1
    with pytest.raises(LocmafMalformed):
        reconstruct(parse_object(_big_wire(V04, _BIG)), GroupState(),
                    ctx(V04, edit_list=True), 0)


def test_0_3_rejects_offsets_no_trun_version_carries():
    for ctos in ((-1, 0x80000000), (1 << 32,), (-(1 << 31) - 1,)):
        with pytest.raises(LocmafMalformed):
            reconstruct(parse_object(_big_wire(V03, ctos)), GroupState(),
                        ctx(V03), 0)


# -- catalog signal (locmaf-02 §5) -------------------------------------

def test_catalog_signals_each_version_its_own_way():
    t = CatalogTrack(name='v', packaging='locmaf', initRef='v0')
    t.set_locmaf_version('0.4')
    assert t.to_dict()['packagingMetadata'] == 'version=0.4'
    assert t.locmafVersion is None and t.locmaf_version == '0.4'
    t.set_locmaf_version('0.3')
    assert t.packagingMetadata is None and t.locmafVersion == '0.3'
    assert t.locmaf_version == '0.3'


def test_catalog_validation_of_locmaf_tracks():
    base = dict(name='v', packaging='locmaf', isLive=True)
    for track, want in (
            (dict(base, packagingMetadata='version=0.4', initRef='v0'), []),
            (dict(base, locmafVersion='0.3'), []),
            (dict(base, packagingMetadata='version=0.4'),
             ['v: locmaf track requires initRef']),
            (dict(base), ['v: locmaf track requires a version '
                          '(packagingMetadata or locmafVersion)'])):
        cat = Catalog.from_dict({'version': 'draft-02', 'tracks': [track]})
        assert cat.validate() == want, track


@pytest.mark.parametrize('entry,version', [
    (dict(packagingMetadata='version=0.4'), V04),
    (dict(locmafVersion='0.3'), V03),
    (dict(packagingMetadata='streamMapping=group'), None),
    (dict(packagingMetadata='version=0.5'), None)])
def test_subscriber_picks_the_decoder_by_the_catalog_version(entry, version):
    init = build_init()
    sub = MediaSubscriber(SimpleNamespace(), 'ns')
    sub.catalog = Catalog(tracks=[CatalogTrack(
        name='v', packaging='locmaf', isLive=True, initRef='v0', **entry)],
        initDataList=[InitData.from_bytes('v0', init)])
    got = sub._locmaf_init(sub.catalog.tracks[0])
    assert (got == init) if version else got is None
