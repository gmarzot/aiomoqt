"""Experimental FEC for MoQT objects: systematic Reed-Solomon repair
tracks (draft-ramadan-moq-fec-core-01, -block-codes-01, -catalog-01).

Object carriage (core §6.1) under the "moq-object-v1" block profile:
each source object's Protected Object Unit (§5.2) fills s(o) symbols of
T bytes, numbered by SS_ID and tagged with the FEC Source Info property
(§5.6) inside its Immutable Properties. Blocks hold at most K symbols
(§5.4); each block's repair symbols travel one per object on a repair
track (§7.5), grouped under the block's extended SS_Start (§7.6). One
FEC instance (0) per source track.

The code is "reed-solomon" (block-codes §5.1): GF(2^8) over 0x11D, a
Cauchy generator A_{i,j} = 1 / (alpha^(254-i) + alpha^j). Coders sit
behind BlockCoder so a native one can replace ReedSolomon.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from functools import lru_cache
from typing import (
    Any, Callable, Deque, Dict, Iterable, List, NamedTuple, Optional,
    Protocol, Sequence, Set, Tuple,
)
from collections import deque

from ..messages.base import MOQTMessage
from ..utils.buffer import Buffer

SCHEME_RS = "reed-solomon"
BLOCK_PROFILE = "moq-object-v1"
PACKAGING_REPAIR = "fec-repair"
FEC_SOURCE_INFO = 0x85
IMMUTABLE_PROPERTIES = MOQTMessage.IMMUTABLE_PROPERTIES
# core §11: repair shed before source (128).
REPAIR_PRIORITY = 240
# block-codes §7: K + P per instance.
RS_MAX_SYMBOLS = 255
# Repair objects of 13 + T bytes fit one datagram on a 1200-byte path.
MAX_SYMBOL_SIZE = 1100
REPAIR_HEADER = 13
# Unit fields around the Immutable Properties and payload (core §5.2).
UNIT_OVERHEAD = 22
_SS_MOD = 1 << 32
_HALF = 1 << 31
_EPOCH_MAX = 1 << 62


class FecError(ValueError):
    """Malformed FEC data or configuration."""


# -- GF(2^8) ---------------------------------------------------------------

_EXP = [0] * 512
_LOG = [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i] = _x
    _LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]
del _x, _i


def gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _EXP[_LOG[a] + _LOG[b]]


def gf_inv(a: int) -> int:
    if a == 0:
        raise ZeroDivisionError("GF(256) inverse of 0")
    return _EXP[255 - _LOG[a]]


def gf_pow(a: int, n: int) -> int:
    return 1 if n == 0 else _EXP[(_LOG[a] * n) % 255]


@lru_cache(maxsize=256)
def _mul_table(c: int) -> bytes:
    """bytes.translate table multiplying every byte by `c`."""
    if c == 0:
        return bytes(256)
    lc = _LOG[c]
    return bytes([0] + [_EXP[lc + _LOG[x]] for x in range(1, 256)])


def cauchy(i: int, j: int) -> int:
    """A_{i,j}: row i (source ESI), column j (RS_ID)."""
    if i + j >= 254:
        raise FecError(f"A[{i}][{j}] is outside the bound")
    return gf_inv(_EXP[254 - i] ^ _EXP[j])


def _scaled(acc: int, sym: bytes, c: int) -> int:
    if c == 0:
        return acc
    if c != 1:
        sym = sym.translate(_mul_table(c))
    return acc ^ int.from_bytes(sym, 'big')


class BlockCoder(Protocol):
    """A systematic block code over T-byte symbols."""

    def encode(self, symbols: Sequence[bytes],
               rs_ids: Iterable[int]) -> List[bytes]:
        """The repair symbols at `rs_ids` of the block `symbols`."""
        ...

    def decode(self, symbols: Dict[int, bytes], repairs: Dict[int, bytes],
               n: int) -> Dict[int, bytes]:
        """The source symbols missing from `symbols` (ESI -> symbol) of an
        n-symbol block, given `repairs` (RS_ID -> symbol)."""
        ...


class ReedSolomon:
    """block-codes §5.1, pure Python. Encoding costs K x P symbol
    multiplies per block; decoding (K - m) x m plus an m x m inverse for
    m missing symbols."""

    def encode(self, symbols: Sequence[bytes],
               rs_ids: Iterable[int]) -> List[bytes]:
        if not symbols:
            raise FecError("empty block")
        t = len(symbols[0])
        out = []
        for j in rs_ids:
            acc = 0
            for i, s in enumerate(symbols):
                acc = _scaled(acc, s, cauchy(i, j))
            out.append(acc.to_bytes(t, 'big'))
        return out

    def decode(self, symbols: Dict[int, bytes], repairs: Dict[int, bytes],
               n: int) -> Dict[int, bytes]:
        missing = [i for i in range(n) if i not in symbols]
        if not missing:
            return {}
        if len(repairs) < len(missing):
            raise FecError(f"{len(missing)} missing, {len(repairs)} repair")
        rows = sorted(repairs)[:len(missing)]
        t = len(repairs[rows[0]])
        # b_j = r_j + sum of the known symbols' terms.
        b = []
        for j in rows:
            acc = int.from_bytes(repairs[j], 'big')
            for i, s in symbols.items():
                acc = _scaled(acc, s, cauchy(i, j))
            b.append(acc.to_bytes(t, 'big'))
        inv = _invert([[cauchy(i, j) for i in missing] for j in rows])
        out = {}
        for k, i in enumerate(missing):
            acc = 0
            for r, bj in enumerate(b):
                acc = _scaled(acc, bj, inv[k][r])
            out[i] = acc.to_bytes(t, 'big')
        return out


def _invert(m: List[List[int]]) -> List[List[int]]:
    """Gauss-Jordan inverse over GF(256)."""
    n = len(m)
    a = [row[:] + [int(r == c) for c in range(n)] for r, row in enumerate(m)]
    for col in range(n):
        piv = next((r for r in range(col, n) if a[r][col]), None)
        if piv is None:
            raise FecError("singular matrix")
        a[col], a[piv] = a[piv], a[col]
        f = gf_inv(a[col][col])
        a[col] = [gf_mul(f, v) for v in a[col]]
        for r in range(n):
            if r != col and a[r][col]:
                g = a[r][col]
                a[r] = [v ^ gf_mul(g, w) for v, w in zip(a[r], a[col])]
    return [row[n:] for row in a]


# -- wire formats ------------------------------------------------------------

def source_info(ss_id: int) -> bytes:
    """FEC Source Info value naming instance 0 (core §5.6)."""
    return (ss_id % _SS_MOD).to_bytes(4, 'big')


def parse_source_info(value: bytes) -> Dict[int, int]:
    """Instance ID -> SS_ID of a FEC Source Info value."""
    value = bytes(value)
    if len(value) == 4:
        return {0: int.from_bytes(value, 'big')}
    if not value or len(value) % 5:
        raise FecError(f"FEC Source Info of {len(value)} bytes")
    out: Dict[int, int] = {}
    prev = -1
    for k in range(0, len(value), 5):
        inst = value[k]
        if inst <= prev:
            raise FecError("FEC Source Info instances not increasing")
        prev = inst
        out[inst] = int.from_bytes(value[k + 1:k + 5], 'big')
    if len(out) == 1 and 0 in out:
        raise FecError("FEC Source Info lists instance 0 alone")
    return out


def immutable_properties(ss_id: int, vi64: bool) -> bytes:
    """Immutable Properties value carrying only FEC Source Info."""
    buf = Buffer(capacity=64, vi64=vi64)
    MOQTMessage._extensions_encode(buf, {FEC_SOURCE_INFO: source_info(ss_id)},
                                   with_length=False)
    return bytes(buf.data_slice(0, buf.tell()))


def source_ss_id(immutable: bytes, vi64: bool,
                 instance: int = 0) -> Optional[int]:
    """SS_ID in `instance` from an Immutable Properties value: None when
    it carries none or names no such instance; FecError when it does
    not parse."""
    raw = bytes(immutable)
    try:
        props = MOQTMessage._extensions_decode(
            Buffer(data=raw, vi64=vi64), with_length=False,
            buf_end=len(raw), lenient=False) or {}
    except Exception as e:
        raise FecError(f"Immutable Properties do not parse: {e}") from None
    if IMMUTABLE_PROPERTIES in props:
        raise FecError("Immutable Properties inside Immutable Properties")
    value = props.get(FEC_SOURCE_INFO)
    if value is None:
        return None
    if not isinstance(value, (bytes, bytearray, memoryview)):
        raise FecError("FEC Source Info is not a byte value")
    return parse_source_info(value).get(instance)


def unit(group_id: int, object_id: int, immutable: bytes,
         payload: bytes) -> bytes:
    """Protected Object Unit (core §5.2), unpadded."""
    return b''.join((group_id.to_bytes(8, 'big'), object_id.to_bytes(8, 'big'),
                     len(immutable).to_bytes(2, 'big'), immutable,
                     len(payload).to_bytes(4, 'big'), payload))


def symbols_for(length: int, t: int) -> int:
    """s(o) for a unit of `length` bytes."""
    return -(-length // t)


def symbol_size(max_unit: int,
                max_symbol: int = MAX_SYMBOL_SIZE) -> Tuple[int, int]:
    """(T, s): the fewest symbols of at most `max_symbol` bytes a unit of
    `max_unit` bytes fills, and the T that splits it evenly."""
    s = symbols_for(max_unit, max_symbol)
    return symbols_for(max_unit, s), s


class Unit(NamedTuple):
    group_id: int
    object_id: int
    immutable: bytes
    payload: bytes
    esi: int


def walk_units(run: bytes, t: int) -> List[Unit]:
    """The units of a run of rebuilt symbols (core §9.2, steps 1-3);
    FecError when any check fails, so nothing of the run is delivered."""
    out = []
    pos, end = 0, len(run)
    while pos < end:
        start = pos
        if end - pos < 18:
            raise FecError("unit header past the run")
        g = int.from_bytes(run[pos:pos + 8], 'big')
        o = int.from_bytes(run[pos + 8:pos + 16], 'big')
        n = int.from_bytes(run[pos + 16:pos + 18], 'big')
        pos += 18
        if n + 4 > end - pos:
            raise FecError("Immutable Properties past the run")
        imm = run[pos:pos + n]
        pos += n
        m = int.from_bytes(run[pos:pos + 4], 'big')
        pos += 4
        if m > end - pos:
            raise FecError("payload past the run")
        payload = run[pos:pos + m]
        pos += m
        stop = start + symbols_for(pos - start, t) * t
        if stop > end or any(run[pos:stop]):
            raise FecError("unit padding is not zero")
        out.append(Unit(g, o, bytes(imm), bytes(payload), start // t))
        pos = stop
    return out


class RepairObject(NamedTuple):
    """core §7.5."""
    ss_start: int
    rsb_length: int
    rs_id: int
    ssb_length: int
    data: bytes

    def encode(self) -> bytes:
        return b''.join((self.ss_start.to_bytes(4, 'big'),
                         self.rsb_length.to_bytes(3, 'big'),
                         self.rs_id.to_bytes(3, 'big'),
                         self.ssb_length.to_bytes(3, 'big'), self.data))

    @classmethod
    def decode(cls, payload: bytes, t: int) -> "RepairObject":
        payload = bytes(payload)
        if len(payload) != REPAIR_HEADER + t:
            raise FecError(f"repair object of {len(payload)} bytes, "
                           f"not {REPAIR_HEADER + t}")
        return cls(int.from_bytes(payload[0:4], 'big'),
                   int.from_bytes(payload[4:7], 'big'),
                   int.from_bytes(payload[7:10], 'big'),
                   int.from_bytes(payload[10:13], 'big'),
                   payload[13:])


def serial_diff(a: int, b: int) -> int:
    """a - b in serial arithmetic (RFC 1982, 32 bits)."""
    d = (a - b) % _SS_MOD
    return d - _SS_MOD if d >= _HALF else d


def extend(x: int, ref: int) -> Optional[int]:
    """The 62-bit value congruent to `x` nearest `ref` (core §7.6); None
    when it is ambiguous or out of range."""
    d = (x - ref) % _SS_MOD
    if d == _HALF:
        return None
    ext = ref + (d - _SS_MOD if d > _HALF else d)
    return ext if 0 <= ext < _EPOCH_MAX else None


# -- configuration (catalog-01 §3) ----------------------------------------

@dataclass
class RepairLayer:
    name: str
    repair_symbols: int
    priority: int = REPAIR_PRIORITY


@dataclass
class FecConfig:
    """One reed-solomon instance of a source track: K source symbols of T
    bytes per block, repair layers in RS_ID order."""
    source_symbols: int
    symbol_size: int
    layers: List[RepairLayer] = field(default_factory=list)
    instance_id: int = 0

    @property
    def repair_symbols(self) -> int:
        """P, every layer's repair symbols."""
        return sum(layer.repair_symbols for layer in self.layers)

    def offset(self, index: int) -> int:
        """O_i of layer `index` (core §7.3.1)."""
        return sum(layer.repair_symbols for layer in self.layers[:index])

    def check(self) -> None:
        k, t = self.source_symbols, self.symbol_size
        if not (isinstance(k, int) and isinstance(t, int)) or k < 1 or t < 1:
            raise FecError(f"sourceSymbols {k!r}, symbolSize {t!r}")
        if not self.layers or any(
                not isinstance(lay.repair_symbols, int)
                or lay.repair_symbols < 1 for lay in self.layers):
            raise FecError("repair layers need repairSymbols >= 1")
        if k + self.repair_symbols > RS_MAX_SYMBOLS:
            raise FecError(f"K + P = {k + self.repair_symbols} over "
                           f"{RS_MAX_SYMBOLS}")

    def instance(self) -> Dict[str, Any]:
        """The source track's fec array entry."""
        return {"instanceId": self.instance_id, "scheme": SCHEME_RS,
                "blockProfile": BLOCK_PROFILE,
                "sourceSymbols": self.source_symbols,
                "repairSymbols": self.layers[0].repair_symbols,
                "symbolSize": self.symbol_size,
                "repairTrack": self.layers[0].name}

    def repair_entries(self, source: str) -> List[Dict[str, Any]]:
        """Each repair track's own catalog fields (catalog-01 §3.2)."""
        return [{"name": layer.name, "packaging": PACKAGING_REPAIR,
                 "isLive": True, "source": source,
                 "instanceId": self.instance_id, "repairLayer": i,
                 "repairSymbols": layer.repair_symbols,
                 "priority": layer.priority}
                for i, layer in enumerate(self.layers)]

    @classmethod
    def from_catalog(cls, source: str, fec: Any,
                     tracks: Sequence[Dict[str, Any]]) -> Optional["FecConfig"]:
        """Instance 0 of a source track's `fec` array, its layers resolved
        from the catalog's track entries (as dicts). None when it names
        no implemented scheme or profile (FEC unavailable); FecError when
        it breaks a validation rule (catalog-01 §5)."""
        if not isinstance(fec, list):
            return None
        inst = next((i for i in fec if isinstance(i, dict)
                     and i.get("instanceId", 0) == 0), None)
        if inst is None or inst.get("scheme") != SCHEME_RS \
                or inst.get("blockProfile") != BLOCK_PROFILE:
            return None
        if "enhancementRepair" in inst:
            raise FecError("enhancementRepair is not defined")
        base = inst.get("repairTrack")
        if not isinstance(base, str):
            raise FecError("repairTrack missing")
        by_layer: Dict[int, Dict[str, Any]] = {}
        for t in tracks:
            if t.get("packaging") != PACKAGING_REPAIR:
                continue
            named = t.get("name") == base
            if not named and t.get("source") != source:
                continue
            if t.get("instanceId", 0) != 0:
                if named:
                    raise FecError(f"{base}: instanceId is not 0")
                continue
            for geo in ("scheme", "blockProfile", "symbolSize",
                        "sourceSymbols", "fec"):
                if geo in t:
                    raise FecError(f"{t.get('name')}: {geo} on a repair track")
            idx = t.get("repairLayer", 0 if named else None)
            if not isinstance(idx, int) or (idx == 0) != named:
                raise FecError(f"{t.get('name')}: repairLayer {idx!r}")
            if idx in by_layer:
                raise FecError(f"two tracks for repair layer {idx}")
            by_layer[idx] = t
        if 0 not in by_layer:
            raise FecError(f"repairTrack {base!r} not in the catalog")
        p0 = inst.get("repairSymbols")
        if by_layer[0].get("repairSymbols", p0) != p0:
            raise FecError("layer 0 repairSymbols disagrees")
        layers = []
        for i in range(len(by_layer)):
            t = by_layer.get(i)
            if t is None:
                raise FecError(f"repair layer {i} missing")
            prio = t.get("priority", REPAIR_PRIORITY)
            if not isinstance(prio, int) or not 192 <= prio <= 255 or (
                    layers and prio < layers[-1].priority):
                raise FecError(f"{t.get('name')}: priority {prio!r}")
            layers.append(RepairLayer(t["name"], p0 if i == 0
                                      else t.get("repairSymbols"), prio))
        cfg = cls(inst.get("sourceSymbols"), inst.get("symbolSize"), layers)
        cfg.check()
        return cfg


# -- publisher ---------------------------------------------------------------

class Block(NamedTuple):
    ss_start: int
    ext_start: int
    units: List[bytes]
    length: int

    def symbols(self, t: int) -> List[bytes]:
        data = b''.join(u + bytes(symbols_for(len(u), t) * t - len(u))
                        for u in self.units)
        return [data[k:k + t] for k in range(0, len(data), t)]


class BlockEncoder:
    """Assigns SS_IDs and delimits blocks (core §5.3, §5.4): place() an
    object's symbol count before tagging it, add() its unit after."""

    def __init__(self, config: FecConfig, first_ss_id: Optional[int] = None,
                 coder: Optional[BlockCoder] = None):
        self.config = config
        self.coder = coder or ReedSolomon()
        self.next_ss = (random.getrandbits(32) if first_ss_id is None
                        else first_ss_id % _SS_MOD)
        self._ext = self.next_ss
        self._units: List[bytes] = []
        self._len = 0
        self.blocks = 0

    @property
    def open(self) -> bool:
        return bool(self._units)

    def place(self, n: int) -> Tuple[Optional[int], Optional[Block]]:
        """(SS_ID, block closed first) for an object of `n` symbols;
        SS_ID None when it cannot be protected (n > K)."""
        k = self.config.source_symbols
        if n > k:
            return None, None
        closed = self.close() if self._len > k - n else None
        return self.next_ss, closed

    def add(self, data: bytes, n: int) -> Optional[Block]:
        """The unit placed last; the block it fills, closed."""
        self._units.append(data)
        self._len += n
        self.next_ss = (self.next_ss + n) % _SS_MOD
        return self.close() if self._len == self.config.source_symbols \
            else None

    def close(self) -> Optional[Block]:
        if not self._units:
            return None
        ext = self._ext
        block = Block(ext % _SS_MOD, ext, self._units, self._len)
        self._ext += self._len
        self._units, self._len = [], 0
        self.blocks += 1
        return block

    def repair(self, block: Block, layer: int = 0) -> List[RepairObject]:
        """The repair objects of `block` on layer `layer`, Object j
        carrying RS_ID O_i + j."""
        cfg = self.config
        o = cfg.offset(layer)
        ids = range(o, o + cfg.layers[layer].repair_symbols)
        data = self.coder.encode(block.symbols(cfg.symbol_size), ids)
        return [RepairObject(block.ss_start, cfg.repair_symbols, j,
                             block.length, d) for j, d in zip(ids, data)]


# -- receiver ----------------------------------------------------------------

class _Source(NamedTuple):
    group_id: int
    object_id: int
    immutable: bytes
    payload: bytes
    n: int


class _OpenBlock:
    __slots__ = ("ss_start", "length", "rsb_length", "repairs")

    def __init__(self, ss_start: int, length: int, rsb_length: int):
        self.ss_start = ss_start
        self.length = length
        self.rsb_length = rsb_length
        self.repairs: Dict[int, bytes] = {}


class BlockDecoder:
    """Receiver state of one instance (core §9): source objects by SS_ID,
    blocks delimited by their repair objects, each decoded once it holds
    as many symbols as its length. source() and repair() return the
    units rebuilt; prune() drops blocks the receiver has passed."""

    # Open blocks held; sources are held for four times as many.
    MAX_BLOCKS = 64

    def __init__(self, config: FecConfig, vi64: bool,
                 coder: Optional[BlockCoder] = None):
        self.config = config
        self.vi64 = vi64
        self.coder = coder or ReedSolomon()
        self._src: Dict[int, _Source] = {}
        self._arrivals: Deque[Tuple[int, int, int]] = deque()
        self._blocks: Dict[int, _OpenBlock] = {}
        self._done: Deque[int] = deque(maxlen=self.MAX_BLOCKS)
        self._ref: Optional[int] = None
        self._passed: Optional[int] = None
        self.rebuilt = 0
        self.discarded = 0
        self.failed = 0
        self.expired = 0

    def source(self, group_id: int, object_id: int, immutable: bytes,
               payload: bytes) -> List[Unit]:
        """A source object as received; rebuilds whatever it completes."""
        try:
            ss = source_ss_id(immutable, self.vi64, self.config.instance_id)
        except FecError:
            return []
        if ss is None or ss in self._src:
            return []
        n = symbols_for(UNIT_OVERHEAD + len(immutable) + len(payload),
                        self.config.symbol_size)
        if n > self.config.source_symbols:
            return []
        self._src[ss] = _Source(group_id, object_id, bytes(immutable),
                                bytes(payload), n)
        self._arrivals.append((ss, group_id, object_id))
        cap = 4 * self.MAX_BLOCKS * self.config.source_symbols
        while len(self._arrivals) > cap:
            self._src.pop(self._arrivals.popleft()[0], None)
        for b in self._blocks.values():
            if 0 <= serial_diff(ss, b.ss_start) < b.length and b.repairs:
                return self._decode(b)
        return []

    def repair(self, group_id: int, payload: bytes,
               rs_floor: int = 0) -> List[Unit]:
        """A repair object of Group `group_id`; rebuilds what it can.
        `rs_floor` is O_i + P_i of the layer it came on, which RSB_length
        must not undercut."""
        cfg = self.config
        try:
            r = RepairObject.decode(payload, cfg.symbol_size)
        except FecError:
            self.discarded += 1
            return []
        if (r.ssb_length == 0 or r.ssb_length > cfg.source_symbols
                or r.rs_id >= r.rsb_length or r.rsb_length < rs_floor
                or r.ssb_length + r.rsb_length > RS_MAX_SYMBOLS
                or group_id % _SS_MOD != r.ss_start
                or group_id >= _EPOCH_MAX):
            self.discarded += 1
            return []
        if self._ref is not None and extend(r.ss_start, self._ref) != group_id:
            self.discarded += 1
            return []
        if r.ss_start in self._done or self._behind(r.ss_start, r.ssb_length):
            return []
        b = self._blocks.get(r.ss_start)
        if b is None:
            for o in self._blocks.values():
                if (serial_diff(r.ss_start, o.ss_start) % _SS_MOD < o.length
                        or serial_diff(o.ss_start, r.ss_start) % _SS_MOD
                        < r.ssb_length):
                    self.discarded += 1
                    return []
            if len(self._blocks) >= self.MAX_BLOCKS:
                self._blocks.pop(next(iter(self._blocks)))
                self.expired += 1
            b = self._blocks[r.ss_start] = _OpenBlock(
                r.ss_start, r.ssb_length, r.rsb_length)
        elif b.length != r.ssb_length:
            self.discarded += 1
            return []
        self._ref = group_id
        b.repairs.setdefault(r.rs_id, r.data)
        return self._decode(b)

    def prune(self, passed: Callable[[int, int], bool]) -> None:
        """Drop the blocks every object of which `passed(group, object)`
        says the receiver has gone past, and their sources."""
        arr = self._arrivals
        while arr and passed(arr[0][1], arr[0][2]):
            ss = arr.popleft()[0]
            if self._passed is None or serial_diff(ss, self._passed) > 0:
                self._passed = ss
        if self._passed is None:
            return
        for start in [s for s, b in self._blocks.items()
                      if self._behind(s, b.length)]:
            del self._blocks[start]
            self._done.append(start)
            self.expired += 1
        k = self.config.source_symbols
        for ss in [s for s in self._src
                   if serial_diff(self._passed, s) > k]:
            del self._src[ss]

    def _behind(self, start: int, length: int) -> bool:
        p = self._passed
        return p is not None and serial_diff(p, start) >= length

    def _decode(self, b: _OpenBlock) -> List[Unit]:
        t = self.config.symbol_size
        have: Dict[int, _Source] = {}
        covered: Set[int] = set()
        for ss, src in self._src.items():
            esi = serial_diff(ss, b.ss_start)
            if not 0 <= esi < b.length:
                continue
            span = range(esi, esi + src.n)
            if esi + src.n > b.length or covered.intersection(span):
                continue
            covered.update(span)
            have[esi] = src
        missing = b.length - len(covered)
        if missing == 0:
            self._finish(b)
            return []
        if len(b.repairs) < missing:
            return []
        symbols: Dict[int, bytes] = {}
        for esi, src in have.items():
            u = unit(src.group_id, src.object_id, src.immutable, src.payload)
            u += bytes(symbols_for(len(u), t) * t - len(u))
            for k in range(0, len(u), t):
                symbols[esi + k // t] = u[k:k + t]
        try:
            got = self.coder.decode(symbols, b.repairs, b.length)
        except FecError:
            self.failed += 1
            self._finish(b)
            return []
        self._finish(b)
        out: List[Unit] = []
        run: List[int] = []
        for esi in sorted(got) + [None]:
            if run and (esi is None or esi != run[-1] + 1):
                out += self._rebuild(b, run, got)
                run = []
            if esi is not None:
                run.append(esi)
        self.rebuilt += len(out)
        return out

    def _rebuild(self, b: _OpenBlock, run: List[int],
                 got: Dict[int, bytes]) -> List[Unit]:
        """The units of one run, checked as core §9.2 asks."""
        try:
            units = walk_units(b''.join(got[e] for e in run),
                               self.config.symbol_size)
            for u in units:
                ss = source_ss_id(u.immutable, self.vi64,
                                  self.config.instance_id)
                if ss != (b.ss_start + run[0] + u.esi) % _SS_MOD:
                    raise FecError("rebuilt unit names another SS_ID")
        except FecError:
            self.failed += 1
            return []
        return [u._replace(esi=run[0] + u.esi) for u in units]

    def _finish(self, b: _OpenBlock) -> None:
        self._blocks.pop(b.ss_start, None)
        self._done.append(b.ss_start)


__all__ = [
    "BLOCK_PROFILE", "Block", "BlockCoder", "BlockDecoder", "BlockEncoder",
    "FEC_SOURCE_INFO", "FecConfig", "FecError", "MAX_SYMBOL_SIZE",
    "PACKAGING_REPAIR", "REPAIR_PRIORITY", "RepairLayer", "RepairObject",
    "ReedSolomon", "SCHEME_RS", "UNIT_OVERHEAD", "Unit", "cauchy",
    "immutable_properties", "parse_source_info", "source_info",
    "source_ss_id", "symbol_size", "symbols_for", "unit", "walk_units",
]
