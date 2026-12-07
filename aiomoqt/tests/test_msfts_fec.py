"""Experimental Reed-Solomon FEC for MSFTS (draft-ramadan-moq-fec-core-01,
-block-codes-01, -catalog-01): the block-codes test vectors, recovery
from every erasure pattern on small blocks, the repair object, FEC Source
Info and catalog encodings, valid and malformed, and objects withheld
from a subscriber rebuilt from datagram repair, directly and through the
relay, at drafts 20 and 22 over raw QUIC and WebTransport."""
import asyncio
import itertools
import random
import time
from types import SimpleNamespace

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.media import Catalog, CatalogTrack, InitData
from aiomoqt.media import fec
from aiomoqt.media.broadcast import (
    FecMsftsTrackPublisher, FecMsftsTrackSubscriber, MediaPublisher,
    MediaSubscriber,
)
from aiomoqt.media.fec import (
    BlockDecoder, BlockEncoder, FecConfig, FecError, ReedSolomon,
    RepairLayer, RepairObject,
)
from aiomoqt.server import MOQTServer
from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests.test_msfts import gop_stream, pack
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.types import MOQTMessageType

_h = bytes.fromhex


# -- block-codes-01 Appendix A --------------------------------------------

def test_field_vectors():
    powers = {0: 0x01, 1: 0x02, 7: 0x80, 8: 0x1d, 9: 0x3a, 254: 0x8e,
              255: 0x01}
    assert {n: fec.gf_pow(2, n) for n in powers} == powers
    assert {a: fec.gf_inv(a) for a in (0x02, 0x03, 0x1d)} == {
        0x02: 0x8e, 0x03: 0xf4, 0x1d: 0x83}


@pytest.mark.parametrize('i,j,a', [
    (0, 0, 0xf5), (0, 1, 0x53), (1, 0, 0xa6), (1, 1, 0x4e), (3, 2, 0x99),
    (31, 7, 0x31), (253, 0, 0xf4), (0, 253, 0xf7)])
def test_matrix_vectors(i, j, a):
    assert fec.cauchy(i, j) == a


def test_encode_vector():
    rs = ReedSolomon()
    assert rs.encode([_h('01'), _h('02'), _h('03'), _h('04')],
                     range(3)) == [_h('cc'), _h('ce'), _h('83')]


def test_short_block_vector():
    rs = ReedSolomon()
    src = [_h('0102'), _h('0304'), _h('0506')]
    repair = rs.encode(src, range(2))
    assert repair == [_h('d43a'), _h('d016')]
    # Equal to a full block of K = 8 whose last five symbols are zero.
    assert rs.encode(src + [bytes(2)] * 5, range(2)) == repair
    assert rs.decode({0: src[0]}, dict(enumerate(repair)), 3) == {
        1: _h('0304'), 2: _h('0506')}


def test_layers_vector():
    rs = ReedSolomon()
    src = [_h('01'), _h('02'), _h('03'), _h('04')]
    assert rs.encode(src, [2, 3]) == [_h('83'), _h('20')]
    assert rs.decode({0: src[0], 3: src[3]}, {2: _h('83'), 3: _h('20')},
                     4) == {1: _h('02'), 2: _h('03')}


def test_bound():
    with pytest.raises(FecError):
        fec.cauchy(200, 54)


@pytest.mark.parametrize('k,p', [(1, 1), (2, 2), (3, 1), (4, 3), (5, 2)])
def test_every_erasure_pattern_up_to_p(k, p):
    """Any k of the k + p symbols rebuild the block (MDS)."""
    rnd = random.Random(k * 10 + p)
    src = [bytes(rnd.getrandbits(8) for _ in range(5)) for _ in range(k)]
    rs = ReedSolomon()
    repair = rs.encode(src, range(p))
    for lost in range(1, p + 1):
        for gone in itertools.combinations(range(k + p), lost):
            have = {i: s for i, s in enumerate(src) if i not in gone}
            reps = {j: r for j, r in enumerate(repair) if k + j not in gone}
            assert rs.decode(have, reps, k) == {
                i: src[i] for i in range(k) if i not in have}, gone


def test_too_few_repair_symbols():
    rs = ReedSolomon()
    src = [b'a', b'b', b'c']
    with pytest.raises(FecError):
        rs.decode({0: src[0]}, {0: rs.encode(src, [0])[0]}, 3)


# -- object carriage: units, blocks, repair objects -----------------------

def _cfg(k=8, t=40, p=(3,)):
    return FecConfig(k, t, [RepairLayer(f'r{i}', n) for i, n in
                            enumerate(p)])


def _objects(n, rnd, sizes=(5, 30, 70, 100)):
    return [(g, o, bytes(rnd.getrandbits(8)
                         for _ in range(rnd.choice(sizes))))
            for g, o in ((i // 4, i % 4) for i in range(n))]


def _publish(cfg, objects, first_ss_id=0, vi64=True):
    """(sources, blocks) as a publisher tags and delimits `objects`."""
    enc = BlockEncoder(cfg, first_ss_id)
    sources, blocks = [], []
    for g, o, payload in objects:
        imm_len = len(fec.immutable_properties(0, vi64))
        n = fec.symbols_for(fec.UNIT_OVERHEAD + imm_len + len(payload),
                            cfg.symbol_size)
        ss, closed = enc.place(n)
        if closed:
            blocks.append(closed)
        imm = fec.immutable_properties(ss, vi64)
        sources.append((g, o, imm, payload))
        full = enc.add(fec.unit(g, o, imm, payload), n)
        if full:
            blocks.append(full)
    last = enc.close()
    if last:
        blocks.append(last)
    return enc, sources, blocks


@pytest.mark.parametrize('first', [0, (1 << 32) - 5])
def test_lost_objects_are_rebuilt_across_blocks(first):
    """Objects of 1 to 3 symbols, one lost per block, rebuilt from
    repair; the SS_ID space may wrap inside a block."""
    rnd = random.Random(first)
    cfg = _cfg()
    objects = _objects(40, rnd)
    enc, sources, blocks = _publish(cfg, objects, first)
    assert all(b.length <= cfg.source_symbols for b in blocks)
    assert sum(b.length for b in blocks) == (enc.next_ss - first) % (1 << 32)
    dec = BlockDecoder(cfg, True)
    lost, rebuilt = set(), []
    ss_of = {}
    for g, o, imm, payload in sources:
        ss_of[(g, o)] = fec.source_ss_id(imm, True)
    for b in blocks:
        inside = [s for s in sources
                  if 0 <= fec.serial_diff(ss_of[s[:2]], b.ss_start)
                  < b.length]
        victim = rnd.choice(inside)
        n = fec.symbols_for(fec.UNIT_OVERHEAD + len(victim[2])
                            + len(victim[3]), cfg.symbol_size)
        if n <= 3:
            lost.add(victim[:2])
        for s in inside:
            if s[:2] not in lost:
                assert dec.source(*s) == []
        for r in enc.repair(b):
            rebuilt += dec.repair(b.ext_start, r.encode())
    assert lost
    assert {(u.group_id, u.object_id) for u in rebuilt} == lost
    by_loc = {s[:2]: s for s in sources}
    for u in rebuilt:
        assert (u.immutable, u.payload) == by_loc[(u.group_id,
                                                   u.object_id)][2:]
    assert dec.rebuilt == len(lost) and dec.failed == 0


def test_a_complete_block_needs_no_decode():
    cfg = _cfg()
    enc, sources, blocks = _publish(cfg, _objects(4, random.Random(1),
                                                  sizes=(10,)))
    dec = BlockDecoder(cfg, True)
    for s in sources:
        dec.source(*s)
    assert [dec.repair(blocks[0].ext_start, r.encode())
            for r in enc.repair(blocks[0])] == [[], [], []]
    assert dec.rebuilt == 0


def test_repair_before_source_rebuilds_when_the_source_arrives():
    cfg = _cfg(p=(1,))
    enc, sources, blocks = _publish(cfg, _objects(3, random.Random(2),
                                                  sizes=(10,)))
    dec = BlockDecoder(cfg, True)
    (r,) = enc.repair(blocks[0])
    assert dec.repair(blocks[0].ext_start, r.encode()) == []
    assert dec.source(*sources[0]) == []
    got = dec.source(*sources[2])
    assert [(u.group_id, u.object_id) for u in got] == [sources[1][:2]]


def test_layers_combine():
    """Layer 1 alone (RS_IDs 2-3) rebuilds two lost objects."""
    cfg = _cfg(p=(2, 2))
    enc, sources, blocks = _publish(cfg, _objects(4, random.Random(3),
                                                  sizes=(10,)))
    dec = BlockDecoder(cfg, True)
    dec.source(*sources[0])
    dec.source(*sources[3])
    reps = enc.repair(blocks[0], 1)
    assert [r.rs_id for r in reps] == [2, 3]
    assert {r.rsb_length for r in reps} == {4}
    got = []
    for r in reps:
        got += dec.repair(blocks[0].ext_start, r.encode(), rs_floor=4)
    assert sorted((u.group_id, u.object_id) for u in got) == [
        s[:2] for s in sources[1:3]]


def test_passed_blocks_take_no_repair():
    cfg = _cfg(p=(1,))
    enc, sources, blocks = _publish(cfg, _objects(12, random.Random(4),
                                                  sizes=(10,)))
    dec = BlockDecoder(cfg, True)
    for s in sources:
        if s[:2] != sources[1][:2]:
            dec.source(*s)
    dec.prune(lambda g, o: (g, o) <= sources[-1][:2])
    (r,) = enc.repair(blocks[0])
    assert dec.repair(blocks[0].ext_start, r.encode()) == []
    assert dec.rebuilt == 0


def test_an_object_over_k_symbols_is_not_placed():
    enc = BlockEncoder(_cfg(k=4), 0)
    assert enc.place(5) == (None, None)
    assert enc.place(4) == (0, None)


def test_repair_object_round_trip():
    r = RepairObject((1 << 32) - 1, 8, 7, 200, b'x' * 9)
    wire = r.encode()
    assert len(wire) == 13 + 9
    assert RepairObject.decode(wire, 9) == r
    for bad in (wire[:-1], wire + b'\0'):
        with pytest.raises(FecError):
            RepairObject.decode(bad, 9)


def _repair(ss_start, rsb, rs_id, ssb, t=40):
    return RepairObject(ss_start, rsb, rs_id, ssb, bytes(t)).encode()


@pytest.mark.parametrize('group,payload', [
    (10, _repair(10, 3, 0, 0)),          # SSB_length 0
    (10, _repair(10, 3, 0, 9)),          # over K
    (10, _repair(10, 3, 3, 4)),          # RS_ID not below RSB_length
    (11, _repair(10, 3, 0, 4)),          # Group ID disagrees
    (10, _repair(10, 250, 0, 8)),        # SSB + RSB over 255
    (10, _repair(10, 3, 0, 4, t=39)),    # not 13 + T bytes
    (10, _repair(10, 1, 0, 4)),          # RSB_length under the layer's floor
])
def test_malformed_repair_is_discarded(group, payload):
    dec = BlockDecoder(_cfg(), True)
    assert dec.repair(group, payload, rs_floor=2) == []
    assert dec.discarded == 1 and not dec._blocks


def test_inconsistent_blocks_are_discarded():
    dec = BlockDecoder(_cfg(), True)
    dec.repair(100, _repair(100, 3, 0, 4))
    assert dec.repair(100, _repair(100, 3, 1, 5)) == []     # other length
    assert dec.repair(102, _repair(102, 3, 0, 4)) == []     # overlaps
    assert dec.repair(98, _repair(98, 3, 0, 4)) == []       # overlaps
    assert dec.repair((1 << 32) + 104, _repair(104, 3, 0, 4)) == []  # epoch
    assert dec.discarded == 4 and list(dec._blocks) == [100]
    dec.repair(104, _repair(104, 3, 0, 4))
    assert sorted(dec._blocks) == [100, 104]


def test_source_info_round_trip():
    assert fec.parse_source_info(fec.source_info(7)) == {0: 7}
    assert fec.parse_source_info(b'\x01\0\0\0\x05\x03\0\0\0\x09') == {
        1: 5, 3: 9}
    for vi64 in (True, False):
        imm = fec.immutable_properties((1 << 32) - 1, vi64)
        assert fec.source_ss_id(imm, vi64) == (1 << 32) - 1
        assert fec.source_ss_id(imm, vi64, instance=1) is None


@pytest.mark.parametrize('value', [
    b'', b'\0\0\0', b'\0' * 6, b'\0\0\0\0\x01',
    b'\x03\0\0\0\x01\x02\0\0\0\x01', b'\x01\0\0\0\x01\x01\0\0\0\x02'])
def test_malformed_source_info(value):
    with pytest.raises(FecError):
        fec.parse_source_info(value)


def test_malformed_immutable_properties():
    with pytest.raises(FecError):
        fec.source_ss_id(b'\x40\x85\x09\0', True)     # value past the end
    nested = b'\x0b\x01\0'                             # 0x0B inside 0x0B
    with pytest.raises(FecError):
        fec.source_ss_id(nested, True)
    assert fec.source_ss_id(b'\x02\x05', True) is None  # no FEC Source Info


def test_walk_units():
    t = 16
    a = fec.unit(1, 2, b'', b'abc')
    b = fec.unit(1, 3, b'\x02\x05', b'z' * 20)
    pad = lambda u: u + bytes(-len(u) % t)  # noqa: E731
    units = fec.walk_units(pad(a) + pad(b), t)
    assert [(u.object_id, u.payload, u.esi) for u in units] == [
        (2, b'abc', 0), (3, b'z' * 20, 2)]
    for run in (pad(a)[:-1] + b'\x01',                 # padding not zero
                pad(a)[:20],                           # payload past the run
                pad(a) + bytes(t)):                    # walk does not end
        with pytest.raises(FecError):
            fec.walk_units(run, t)


def test_rebuilt_unit_naming_another_ss_id_is_dropped():
    cfg = _cfg(p=(1,))
    enc, sources, blocks = _publish(cfg, _objects(2, random.Random(5),
                                                  sizes=(10,)))
    dec = BlockDecoder(cfg, True)
    dec.source(*sources[0])
    # Repair of a block numbered elsewhere rebuilds a unit whose FEC
    # Source Info names another SS_ID.
    oenc, _, other = _publish(cfg, _objects(2, random.Random(5),
                                            sizes=(10,)), first_ss_id=1000)
    (r,) = oenc.repair(other[0])
    forged = r._replace(ss_start=blocks[0].ss_start)
    assert dec.repair(blocks[0].ext_start, forged.encode()) == []
    assert dec.failed == 1


def test_symbol_size():
    assert fec.symbol_size(1345) == (673, 2)
    assert fec.symbol_size(1000) == (1000, 1)
    assert fec.symbol_size(13348)[1] == 13


# -- catalog-01 ---------------------------------------------------------------

def test_catalog_round_trip():
    cfg = _cfg(k=32, t=673, p=(8, 4))
    cfg.layers[0].name, cfg.layers[1].name = 'v/repair', 'v/repair/1'
    tracks = [{'name': 'v', 'packaging': 'mpeg2ts', 'fec': [cfg.instance()]},
              *cfg.repair_entries('v')]
    got = FecConfig.from_catalog('v', tracks[0]['fec'], tracks)
    assert got == cfg and got.repair_symbols == 12 and got.offset(1) == 8
    assert tracks[1]['priority'] == 240 and 'repairLayer' in tracks[2]
    entry = cfg.instance()
    assert entry['scheme'] == 'reed-solomon'
    assert entry['blockProfile'] == 'moq-object-v1'


def _catalog(**changes):
    cfg = _cfg(k=32, t=673, p=(8,))
    cfg.layers[0].name = 'v/repair'
    inst = {**cfg.instance(), **changes.pop('inst', {})}
    rep = {**cfg.repair_entries('v')[0], **changes.pop('rep', {})}
    return [inst], [{'name': 'v', 'packaging': 'mpeg2ts', 'fec': [inst]},
                    rep, *changes.pop('more', [])]


@pytest.mark.parametrize('changes', [
    dict(inst={'sourceSymbols': 250}),               # K + P over 255
    dict(inst={'symbolSize': 0}),
    dict(inst={'repairTrack': 'nowhere'}),
    dict(inst={'enhancementRepair': 1}),
    dict(rep={'repairSymbols': 4}),                   # layer 0 disagrees
    dict(rep={'symbolSize': 673}),                    # geometry on repair
    dict(rep={'priority': 100}),
    dict(rep={'instanceId': 1}),
    dict(more=[{'name': 'v/repair/2', 'packaging': 'fec-repair',
                'source': 'v', 'repairLayer': 2, 'repairSymbols': 1}]),
])
def test_catalog_violations_fail_closed(changes):
    inst, tracks = _catalog(**changes)
    with pytest.raises(FecError):
        FecConfig.from_catalog('v', inst, tracks)


@pytest.mark.parametrize('inst', [
    {'scheme': 'raptorq'}, {'blockProfile': 'iso-ssbg1-v1'},
    {'scheme': None}])
def test_unimplemented_schemes_are_unavailable(inst):
    fec_list, tracks = _catalog(inst=inst)
    assert FecConfig.from_catalog('v', fec_list, tracks) is None


# -- loopback ---------------------------------------------------------------

_DRAFTS = [20, 22]
_PORT = 33800
_HOLD_S = 1.0
# Objects per block and repair objects per block.
_BLOCK, _REPAIR = 8, 2


def _fec_stream(name, frames, packet_size=188):
    data, (starts, _) = gop_stream(6, frames=frames)
    p, objs = pack(data)
    t, s = fec.symbol_size(7 * packet_size + fec.UNIT_OVERHEAD + 7)
    cfg = FecConfig(_BLOCK * s, t, [RepairLayer(f'{name}/repair',
                                                _REPAIR * s)])
    entry = p.catalog_track(name, bitrate=1_000_000)
    entry.extra['fec'] = [cfg.instance()]
    return data, starts, objs, cfg, entry, p


def _withheld(objs):
    """Object indexes held back: one in nine, so one per block at most;
    never a group's first or last object, whose stream's end would not
    wait for it, and none in the last block, whose repair may come after
    the track's end has released everything."""
    return {i for i in range(4, len(objs) - _BLOCK, 9)
            if not objs[i].key and not objs[i + 1].key}


async def _run(pub_s, subscriber, ns, names, sliced, frames=6):
    """Publish `names` with repair on `pub_s`, subscribe on the session
    `subscriber()` returns once the namespace is announced, withhold
    objects and wait for every object; `sliced` starts a subgroup every
    three objects."""
    catalog = Catalog(generatedAt=0, tracks=[], initDataList=[])
    streams = {}
    for k, name in enumerate(names):
        data, starts, objs, cfg, entry, p = _fec_stream(name, frames + k)
        streams[name] = (objs, cfg)
        catalog.tracks.append(entry)
        catalog.tracks += [CatalogTrack.from_dict(e)
                           for e in cfg.repair_entries(name)]
        catalog.initDataList.append(InitData.from_bytes(entry.initRef,
                                                        p.init_data))
    pub = MediaPublisher(pub_s, ns, catalog)
    tracks = {}
    for name, (objs, cfg) in streams.items():
        tracks[name] = pub.add_track(FecMsftsTrackPublisher(
            pub_s, ns, name, fec=cfg, first_ss_id=(1 << 32) - 20))
        for rt in tracks[name].repair_tracks:
            pub.add_track(rt)
    await pub.start(announce_namespace=True, publish_track=False)
    sub_s = await subscriber()
    got = {n: [] for n in names}
    due = {}
    held_locs = {}

    def on_frame(n, f, g, o):
        got[n].append((g, o, f.payload, f.src, time.monotonic()))
    sub = MediaSubscriber(sub_s, ns, on_frame=on_frame, fec=True)
    await sub.start(timeout=10)
    assert all(isinstance(t, FecMsftsTrackSubscriber)
               for t in sub.tracks.values())
    for name, (objs, _) in streams.items():
        held_locs[name] = set()
        sub.tracks[name].hold = (
            lambda g, o, n=name: _hold(n, g, o, held_locs, due))
        for track in (tracks[name], *tracks[name].repair_tracks):
            deadline = time.monotonic() + 5
            while track.demand[0] == 0:
                assert time.monotonic() < deadline, track.trackname
                await asyncio.sleep(0.02)
    # Group and object of each withheld object, as the publisher numbers
    # them: groups open on key objects from 0.
    for name, (objs, _) in streams.items():
        g, o = -1, 0
        for i, obj in enumerate(objs):
            g, o = (g + 1, 0) if obj.key or g < 0 else (g, o + 1)
            if i in _withheld(objs):
                held_locs[name].add((g, o))
    for k in range(max(len(s[0]) for s in streams.values())):
        for name, (objs, _) in streams.items():
            if k < len(objs):
                await tracks[name].send_frame(
                    objs[k].payload, key_frame=objs[k].key,
                    timestamp=objs[k].at_us,
                    subgroup_start=sliced and not objs[k].key and k % 3 == 0)
        await asyncio.sleep(0.002)
    for track in tracks.values():
        await track.finish()
    deadline = time.monotonic() + 10
    while any(len(got[n]) < len(streams[n][0]) for n in names):
        assert time.monotonic() < deadline, {
            n: (len(v), sub.tracks[n].rebuilt) for n, v in got.items()}
        await asyncio.sleep(0.05)
    assert all(t.sliced == sliced for t in sub.tracks.values())
    return streams, tracks, sub, got, due, held_locs


def _hold(name, g, o, held_locs, due):
    if (g, o) in held_locs[name]:
        due[(name, g, o)] = time.monotonic() + _HOLD_S
        return _HOLD_S
    return None


def _check(streams, tracks, sub, got, due, held_locs):
    for name, (objs, cfg) in streams.items():
        rx = got[name]
        held = held_locs[name]
        assert rx and held, name
        assert [r[:2] for r in rx] == sorted(r[:2] for r in rx)
        assert [r[2] for r in rx] == [o.payload for o in objs], name
        fec_rx = {(g, o): t for g, o, _, src, t in rx if src == 'fec'}
        # More than those withheld when repair overtakes its source.
        assert held <= set(fec_rx), name
        for loc in held:
            assert fec_rx[loc] < due[(name, *loc)], (name, loc)
        t = sub.tracks[name]
        assert t.rebuilt == len(fec_rx) and t.order.skipped == 0
        assert tracks[name].repair_blocks >= len(held)
        assert tracks[name].unprotected == 0


@requires_certs
@pytest.mark.parametrize('use_quic', [True, False], ids=['quic', 'wt'])
@pytest.mark.parametrize('draft', _DRAFTS)
@pytest.mark.parametrize('sliced', [False, True], ids=['group', 'slices'])
async def test_withheld_objects_are_rebuilt_direct(sliced, draft, use_quic):
    port = _PORT + 2 * _DRAFTS.index(draft) + (not use_quic)
    server = MOQTServer(host='localhost', port=port, certificate=CERT,
                        private_key=KEY, path='/', use_quic=use_quic,
                        supported_drafts=draft)
    rx = asyncio.get_running_loop().create_future()

    async def on_publish_namespace(session, msg):
        session.publish_namespace_ok(msg)
        if not rx.done():
            rx.set_result(session)
    server.register_handler(MOQTMessageType.PUBLISH_NAMESPACE,
                            on_publish_namespace)
    handle = await server.serve()

    async def subscriber():
        # The server's end of the publisher's session.
        return await asyncio.wait_for(rx, 5)
    try:
        client = MOQTClient('localhost', port, path='/', use_quic=use_quic,
                            verify_tls=False, supported_drafts=draft)
        async with client.connect() as pub_s:
            await pub_s.client_session_init()
            result = await _run(pub_s, subscriber, f'fec/direct/{port}',
                                ['program-1'], sliced)
    finally:
        handle.close()
    _check(*result)


async def test_a_rebuilt_object_is_in_no_slice():
    """Object 6, rebuilt from slice 4, does not count as slice 0's: a
    reset of slice 0 still loses it from object 2 on."""
    _, _, objs, cfg, _, _ = _fec_stream('v', 6)
    sub = FecMsftsTrackSubscriber(
        SimpleNamespace(_profile=SimpleNamespace(vi64=True)), 'ns', 'v',
        fec=cfg, deadline_s=5.0)
    payload = objs[1].payload
    for oid, subgroup in ((0, 0), (4, 4), (1, 0), (5, 4)):
        sub._on_object(SimpleNamespace(
            status=None, group_id=1, object_id=oid, payload=payload,
            extensions={}), len(payload), 0, 1, subgroup)
    sub._place([fec.Unit(1, 6, b'', payload, 0)], 1)
    assert sub.rebuilt == 1
    assert sub._sg_top == {(1, 0): 1, (1, 4): 5}


async def test_an_object_rebuilt_from_a_fill_object_is_not_a_fill_object():
    _, _, objs, cfg, _, _ = _fec_stream('v', 6)
    got = []
    sub = FecMsftsTrackSubscriber(
        SimpleNamespace(_profile=SimpleNamespace(vi64=True)), 'ns', 'v',
        fec=cfg, on_frame=lambda f, g, o: got.append((g, o, f.src)))
    payload = objs[1].payload
    sub.fec = SimpleNamespace(
        source=lambda *_a: [fec.Unit(1, 1, b'', payload, 0)])
    sub.order.start_at(1, 0)
    sub._fill_object(SimpleNamespace(
        status=None, group_id=1, object_id=0, payload=payload,
        extensions={fec.IMMUTABLE_PROPERTIES: b''}), len(payload), 0)
    assert got == [(1, 0, 'fetch'), (1, 1, 'fec')]
    assert (sub.filled, sub.rebuilt) == (1, 1)
    assert sub._src == 'live' and not sub._filling


async def _serve_relay(port, use_quic, draft):
    relay._announced.clear()
    relay._tracks.clear()
    srv = relay._build_server('localhost', port, CERT, KEY,
                              use_quic=use_quic, draft=draft)
    for _ in range(40):
        try:
            return srv, await srv.serve()
        except OSError:
            await asyncio.sleep(0.05)
    return srv, await srv.serve()


@requires_certs
@pytest.mark.parametrize('use_quic', [True, False], ids=['quic', 'wt'])
@pytest.mark.parametrize('draft', _DRAFTS)
@pytest.mark.parametrize('sliced', [False, True], ids=['group', 'slices'])
async def test_two_tracks_rebuilt_through_the_relay(sliced, draft, use_quic):
    port = _PORT + 10 + 2 * _DRAFTS.index(draft) + (not use_quic)
    srv, handle = await _serve_relay(port, use_quic, draft)

    def client():
        return MOQTClient('localhost', port, path='/', use_quic=use_quic,
                          verify_tls=False, supported_drafts=draft)
    try:
        async with client().connect() as pub_s, client().connect() as sub_s:
            await pub_s.client_session_init()
            await sub_s.client_session_init()

            async def subscriber():
                return sub_s
            result = await _run(pub_s, subscriber, f'fec/relay/{port}',
                                ['program-1', 'program-2'], sliced)
    finally:
        await srv.close_sessions()
        handle.close()
    _check(*result)


# -- pub_media --fec-repair, sub_media --fec ------------------------------

def _pub(monkeypatch, *argv):
    from aiomoqt.tests.test_pub_media_frindell import _argv
    return _argv(monkeypatch, 'pub_media', 'moqt://localhost:1/', *argv)


def _sub(monkeypatch, *argv):
    from aiomoqt.tests.test_pub_media_frindell import _argv
    return _argv(monkeypatch, 'sub_media', 'moqt://localhost:1/', *argv)


def test_flags(monkeypatch):
    a = _pub(monkeypatch, '--ts', '-', '--msfts')
    assert (a.fec_repair, a.fec_block) == (0, 16)
    a = _pub(monkeypatch, '--ts', '-', '--msfts', '--fec-repair', '3',
             '--fec-block', '20')
    assert (a.fec_repair, a.fec_block) == (3, 20)
    assert not _sub(monkeypatch).fec
    assert _sub(monkeypatch, '--fec').fec


@pytest.mark.parametrize('argv', [
    ['--ts', '-', '--fec-repair', '2'],                  # not --msfts
    ['--fec-repair', '2'],
    ['--ts', '-', '--msfts', '--fec-block', '8'],        # without repair
    ['--ts', '-', '--msfts', '--fec-repair', '-1'],
    ['--ts', '-', '--msfts', '--fec-repair', '2', '--fec-block', '0'],
    ['--ts', '-', '--msfts', '--fec-repair', '8', '--fec-block', '120'],
])
def test_pub_media_refuses(monkeypatch, argv):
    with pytest.raises(SystemExit) as e:
        _pub(monkeypatch, *argv)
    assert e.value.code == 2


@pytest.mark.parametrize('argv', [
    ['--fec', '--ha', 'merge', 'moqt://localhost:2/'],
    ['--fec', '-Q'],
])
def test_sub_media_refuses(monkeypatch, argv):
    with pytest.raises(SystemExit) as e:
        _sub(monkeypatch, *argv)
    assert e.value.code == 2


def test_the_catalog_lists_the_repair_track(monkeypatch):
    from aiomoqt.media.msfts import TsPackager
    from aiomoqt.tools import pub_media
    data, _ = gop_stream(2, lead=False)
    p = TsPackager()
    p.feed(data, 0)
    args = _pub(monkeypatch, '--ts', '-', '--msfts', '--fec-repair', '2')
    cat = pub_media._MsftsRun(args, p, None).catalog()
    assert [t.name for t in cat.tracks] == [
        'program-1', 'program-1.timeline', 'program-1/repair']
    assert not [i for i in cat.validate() if 'packaging' in i]
    src = cat.tracks[0].to_dict()
    assert src['fec'] == [{
        'instanceId': 0, 'scheme': 'reed-solomon',
        'blockProfile': 'moq-object-v1', 'sourceSymbols': 32,
        'repairSymbols': 4, 'symbolSize': 673,
        'repairTrack': 'program-1/repair'}]
    assert cat.tracks[2].to_dict() == {
        'name': 'program-1/repair', 'packaging': 'fec-repair',
        'isLive': True, 'source': 'program-1', 'instanceId': 0,
        'repairLayer': 0, 'repairSymbols': 4, 'priority': 240}
    cfg = FecConfig.from_catalog('program-1', src['fec'],
                                 [t.to_dict() for t in cat.tracks])
    assert (cfg.source_symbols, cfg.repair_symbols) == (32, 4)


@requires_certs
@pytest.mark.parametrize('use_quic', [True, False], ids=['quic', 'wt'])
async def test_tools_rebuild_dropped_objects(monkeypatch, capsys, tmp_path,
                                             use_quic):
    """Object 3 of six groups never reaches sub_media; the output is still
    the source byte for byte, the dropped objects rebuilt."""
    from aiomoqt.tests.test_msfts_tools import _check_whole, _through_relay
    from aiomoqt.tests.test_pub_media_mtt import _paced_fifo
    first = []

    def hold(self, g, o):
        first[:] = first or [g]
        return 0 if o == 3 and first[0] < g <= first[0] + 6 else None
    monkeypatch.setattr(FecMsftsTrackSubscriber, 'hold', hold)
    data, _ = gop_stream(12, frames=10, lead=False)
    out = tmp_path / 'out.ts'
    rc = await _through_relay(
        monkeypatch, _PORT + 30 + (not use_quic), use_quic,
        ['--ts', _paced_fifo(tmp_path, data, 3), '--msfts',
         '--fec-repair', '2'],
        ['--fec', '--ts-out', str(out), '-t', '30'])
    assert rc == 0
    _check_whole(data, out.read_bytes())
    err = capsys.readouterr().err
    line = next(ln for ln in err.splitlines() if 'FEC' in ln
                and 'rebuilt' in ln)
    # More than those dropped when repair overtakes its source.
    assert int(line.split(', FEC ')[1].split()[0]) >= 6, line
