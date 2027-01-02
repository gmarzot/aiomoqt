"""MSFTS (draft-gregoire-moq-msfts-02): object and catalog vectors, valid
and malformed, and a catalog captured from moq2ts; the publisher's
packager against a stream built in-test from ISO 13818-1, in 188- and
192-octet packets, across source PCR steps; the subscriber's
reordering; and two mpeg2ts tracks on one session through the relay over
raw QUIC and WebTransport."""
import asyncio
import json
import logging
import os
import shutil
import struct
import subprocess
import time

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.media import (
    Catalog, CatalogTrack, InitData, MediaPublisher, MediaSubscriber,
)
from aiomoqt.media import msfts
from aiomoqt.media.msfts import (
    MsftsError, MsftsTrack, MsftsTrackPublisher, MsftsTrackSubscriber,
    PacketOrder, TsPackager, check_payload,
)
from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tools import moq_interop_relay as relay

P = 188
PMT_PID = 0x1000
VIDEO_PID = 0x100
AUDIO_PID = 0x101
SDT_PID = 0x11
NULL_PID = 0x1FFF


# -- reference muxer, from ISO 13818-1 §2.4.3 and §2.4.4 ------------------

def ts(pid, payload=b'', *, pusi=False, cc=0, rai=False, pcr=None,
       disc=False):
    """One TS packet. An adaptation field carries the flags and PCR and
    stuffs a short payload."""
    flags = (0x80 if disc else 0) | (0x40 if rai else 0) | (
        0x10 if pcr is not None else 0)
    af = b''
    if flags or len(payload) < 184:
        body = b''
        if flags or len(payload) < 183:
            body = bytes([flags])
            if pcr is not None:
                base, ext = divmod(pcr, 300)
                body += bytes([(base >> 25) & 0xFF, (base >> 17) & 0xFF,
                               (base >> 9) & 0xFF, (base >> 1) & 0xFF,
                               ((base & 1) << 7) | 0x7E | (ext >> 8),
                               ext & 0xFF])
        af_len = 183 - len(payload)
        assert af_len >= len(body)
        af = bytes([af_len]) + body + b'\xff' * (af_len - len(body))
    afc = (0x20 if af else 0) | (0x10 if payload else 0)
    pkt = bytes([0x47, (0x40 if pusi else 0) | (pid >> 8), pid & 0xFF,
                 afc | (cc & 0xF)]) + af + payload
    assert len(pkt) == P
    return pkt


def section(table_id, ext, body, version=0):
    inner = struct.pack('>HBBB', ext, 0xC1 | (version << 1), 0, 0) + body
    head = bytes([table_id]) + struct.pack('>H', 0xB000 | (len(inner) + 4))
    return head + inner + b'\x00\x00\x00\x00'


def psi(pid, sec, cc=0):
    data = b'\x00' + sec
    return ts(pid, data + b'\xff' * (184 - len(data)), pusi=True, cc=cc)


def pat(programs=((1, PMT_PID),), cc=0, version=0):
    body = b''.join(struct.pack('>HH', n, 0xE000 | p) for n, p in programs)
    return psi(0, section(0x00, 1, body, version), cc)


def pmt(streams=((0x02, VIDEO_PID), (0x03, AUDIO_PID)), pcr_pid=VIDEO_PID,
        cc=0, version=0, pid=PMT_PID, program=1):
    body = struct.pack('>HH', 0xE000 | pcr_pid, 0xF000)
    for stype, spid in streams:
        body += bytes([stype]) + struct.pack('>HH', 0xE000 | spid, 0xF000)
    return psi(pid, section(0x02, program, body, version), cc)


def sdt(cc=0):
    return psi(SDT_PID, section(0x42, 1, b'\xff\x01\xff'), cc)


def null():
    return ts(NULL_PID, b'\xff' * 184)


def pes_head(stream_id, pts, length=0):
    b = bytes([0x21 | ((pts >> 29) & 0x0E), (pts >> 22) & 0xFF,
               0x01 | ((pts >> 14) & 0xFE), (pts >> 7) & 0xFF,
               0x01 | ((pts << 1) & 0xFE)])
    return (b'\x00\x00\x01' + bytes([stream_id]) + struct.pack('>H', length)
            + bytes([0x80, 0x80, 5]) + b)


class Mux:
    """Packets with per-PID continuity counters."""

    def __init__(self):
        self.cc = {}
        self.out = []

    def put(self, pid, chunks, **kw):
        first = True
        for chunk in chunks:
            cc = self.cc.get(pid, 0)
            self.out.append(ts(pid, chunk, pusi=first and kw.get('pusi', True),
                               cc=cc, **{k: v for k, v in kw.items()
                                         if k != 'pusi' and first}))
            if chunk:   # an adaptation-only packet keeps the counter
                self.cc[pid] = (cc + 1) & 0xF
            first = False

    def raw(self, pkt):
        self.out.append(pkt)

    def pes(self, pid, es, pts, *, key=False, rai=None, pcr=None,
            stream_id=0xE0, disc=False):
        data = pes_head(stream_id, pts) + es
        chunks = [data[i:i + 184] for i in range(0, len(data), 184)]
        if rai or pcr is not None:
            # The first packet carries the adaptation field.
            room = 184 - 2 - (6 if pcr is not None else 0)
            chunks = [data[:room]] + [data[i:i + 184]
                                      for i in range(room, len(data), 184)]
        self.put(pid, chunks, rai=bool(rai), pcr=pcr, disc=disc)

    def data(self):
        return b''.join(self.out)


MPEG2_I = b'\x00\x00\x01\xb3' + b'\x14' * 8 + b'\x00\x00\x01\x00\x00\x0f'
MPEG2_P = b'\x00\x00\x01\x00\x00\x17'


def gop_stream(gops=3, frames=6, *, rai=True, lead=True, video=MPEG2_I,
               other=MPEG2_P, streams=((0x02, VIDEO_PID), (0x03, AUDIO_PID)),
               programs=((1, PMT_PID),), size=900,
               pre=('sdt', 'null', 'pcr', 'pat', 'pmt')):
    """A CBR-like stream: each GOP opens with the `pre` packets (SDT, null,
    PCR-only, PAT, the PMTs), then a key frame; audio and nulls between
    frames. Returns (bytes, packet index of each group's start: the PSI
    right before its key frame, else the key frame; of its key frame)."""
    m = Mux()
    if lead:
        m.pes(VIDEO_PID, other + b'\x55' * size, 0)      # before any PSI
        m.raw(null())
    starts = []
    raps = []
    pts = 90_000

    def table(pid, make):
        m.raw(make(m.cc.get(pid, 0)))
        m.cc[pid] = (m.cc.get(pid, 0) + 1) & 0xF

    for g in range(gops):
        run = None
        for kind in pre:
            if kind in ('pat', 'pmt'):
                run = len(m.out) if run is None else run
            else:
                run = None
            if kind == 'sdt':
                table(SDT_PID, sdt)
            elif kind == 'null':
                m.raw(null())
            elif kind == 'pcr':
                m.put(VIDEO_PID, [b''], pcr=pts * 300, pusi=False)
            elif kind == 'pat':
                table(0, lambda cc: pat(programs, cc))
            else:
                for n, pmt_pid in programs:
                    table(pmt_pid, lambda cc: pmt(streams, cc=cc, pid=pmt_pid,
                                                  program=n))
        raps.append(len(m.out))
        starts.append(raps[-1] if run is None else run)
        for f in range(frames):
            es = (video if f == 0 else other) + bytes([g, f]) * (size // 2)
            m.pes(VIDEO_PID, es, pts, rai=rai and f == 0,
                  pcr=pts * 300 if f == 0 else None)
            m.pes(AUDIO_PID, b'\xff\xfd' + bytes([f]) * 300, pts,
                  stream_id=0xC0)
            m.raw(null())
            pts += 3600
    return m.data(), (starts, raps)


def objects_of(data, groups, n):
    """The objects unmodified carriage makes: from each group start, n
    packets or through the key frame's first packet when that is longer,
    then runs of n packets, the last short."""
    starts, raps = groups
    out = []
    bounds = [s * P for s in starts] + [len(data)]
    for a, b, rap in zip(bounds, bounds[1:], raps):
        i = a
        size = max(n * P, (rap + 1) * P - a)
        while i < b:
            out.append((data[i:min(i + size, b)], i == a))
            i += size
            size = n * P
    return out


def from_first_group(data, groups):
    """The stream from its first group's start, and the indices in it."""
    k = groups[0][0]
    return data[k * P:], tuple([i - k for i in g] for g in groups)


def m2ts(data, t0=0):
    """188-octet packets as 192-octet M2TS source packets, each behind a
    four-octet stamp."""
    return b''.join(struct.pack('>I', (t0 + k * 1013) & 0x3FFFFFFF)
                    + data[i:i + P]
                    for k, i in enumerate(range(0, len(data), P)))


def pack(data, n=7, step=1316, packager=None):
    p = packager or TsPackager(n)
    out = []
    for i in range(0, len(data), step):
        out += p.feed(data[i:i + step], i)
    return p, out + p.close()


# -- object payload (§5.1) ------------------------------------------------

def test_whole_packets_pass():
    check_payload(null() * 7)
    check_payload(null())
    m2ts = b'\x12\x34\x56\x78' + null()
    check_payload(m2ts * 3, 192)


@pytest.mark.parametrize('payload,size,why', [
    (b'', 188, 'whole number'),
    (null() * 7 + b'\x47', 188, 'whole number'),
    (null()[:-1], 188, 'whole number'),
    (null() * 2 + b'\x00' + null()[1:], 188, 'packet 2 lacks'),
    (null() * 2, 192, 'whole number'),
    ((b'\x00' * 4 + null()) * 2, 188, 'whole number'),
    (b'\x47' + b'\x00' * 191, 192, 'packet 0 lacks'),
])
def test_malformed_objects_are_refused(payload, size, why):
    with pytest.raises(MsftsError, match=why):
        check_payload(payload, size)


# -- catalog (§6, §7) -----------------------------------------------------

# draft-gregoire-moq-msfts-02 §7.1, verbatim.
DRAFT_7_1 = '''{
  "version": "draft-01",
  "generatedAt": 1746104606044,
  "tracks": [
    {
      "name": "program-1-ts",
      "namespace": "live.example.com/channel/1",
      "packaging": "mpeg2ts",
      "mpeg2tsMode": "unmodified-program",
      "isLive": true,
      "targetLatency": 1000,
      "role": "video",
      "mimeType": "video/mp2t",
      "bitrate": 6000000,
      "mpeg2tsPacketSize": 188,
      "mpeg2tsProgramNumber": 1,
      "mpeg2tsPcrPid": 257,
      "mpeg2tsRandomAccess": true
    }
  ]
}'''

_TRACK = {"name": "t", "packaging": "mpeg2ts", "isLive": True,
          "mimeType": "video/mp2t", "mpeg2tsPacketSize": 188}

# The MSFTS fields of the §7.2, §7.3, §7.5 and §7.7 track objects.
DRAFT_TRACKS = [
    {**_TRACK, "mpeg2tsMode": "unmodified-program", "role": "video",
     "bitrate": 12000000, "mpeg2tsPacketSize": 192,
     "mpeg2tsProgramNumber": 1, "mpeg2tsTimestampMode": "arrival-time",
     "mpeg2tsRandomAccess": True},
    {**_TRACK, "mpeg2tsMode": "per-program", "role": "video",
     "bitrate": 6000000, "mpeg2tsProgramNumber": 1, "mpeg2tsPcrPid": 257,
     "mpeg2tsMuxRate": 6500000, "mpeg2tsRandomAccess": True},
    {**_TRACK, "mpeg2tsMode": "unmodified-multiplex", "bitrate": 20000000},
    {**_TRACK, "mpeg2tsMode": "es-packets", "role": "audio",
     "bitrate": 128000, "mpeg2tsProgramNumber": 1, "mpeg2tsPcrPid": 257,
     "mpeg2tsMuxRate": 6000000, "mpeg2tsEsPid": 258,
     "mpeg2tsRandomAccess": True},
    {**_TRACK, "mpeg2tsMode": "es-packets", "role": "pat",
     "mpeg2tsProgramNumber": 1, "mpeg2tsMuxRate": 6000000,
     "mpeg2tsEsPid": 0},
]


VECTORS = os.path.join(os.path.dirname(__file__), 'vectors', 'moq2ts')


def vector(name):
    with open(os.path.join(VECTORS, name), 'rb') as fh:
        return fh.read()


# A moq2ts --unmodified catalog, captured live: Qt sorts each object's
# keys; the initDataList follows the tracks.
MOQ2TS = vector('catalog.json').decode()


def test_draft_example_parses_clean():
    cat = Catalog.from_json(DRAFT_7_1)
    t = cat.tracks[0]
    info = MsftsTrack.from_entry(t)
    assert (info.mode, info.packet_size, info.program_number, info.pcr_pid,
            info.random_access) == ('unmodified-program', 188, 1, 257, True)
    assert cat.validate() == []
    assert json.loads(cat.to_json()) == json.loads(DRAFT_7_1)


@pytest.mark.parametrize('track', DRAFT_TRACKS,
                         ids=['7.2', '7.3', '7.5', '7.7-audio', '7.7-pat'])
def test_draft_track_objects_are_valid(track):
    t = CatalogTrack.from_dict(track)
    MsftsTrack.from_entry(t)
    assert msfts.track_issues(t) == []


def moq2ts_init():
    cat = Catalog.from_json(MOQ2TS)
    return cat.resolve_init(cat.find('program-1'))


def test_moq2ts_catalog_parses_and_resolves_its_psi():
    cat = Catalog.from_json(MOQ2TS)
    t = cat.find('program-1')
    info = MsftsTrack.from_entry(t)
    assert info.mode == 'unmodified-program' and info.pcr_pid == 100
    assert msfts.track_issues(t, cat) == []
    init = msfts.track_init(cat, t)
    check_payload(init)
    psi = msfts.Psi()
    for i in range(0, len(init), P):
        pid = ((init[i + 1] & 0x1F) << 8) | init[i + 2]
        psi.feed(init, i, pid, init[i + 1] & 0x40)
    assert psi.ready and psi.programs == [(1, 101)]
    assert psi.pcr_pid == 100 and psi.streams[0] == (0x24, 100)
    assert cat.validate() == []
    assert cat.find('program-1.timeline').depends == ['program-1']


def moq2ts_stream(gops=2):
    """The captured PAT and PMT (HEVC on PID 100 carrying the PCR, then
    audio, data and SCTE-35 PIDs), then GOPs on PID 100."""
    m = Mux()
    pts = 90_000
    init = moq2ts_init()
    for g in range(gops):
        m.raw(init[:P])
        m.raw(init[P:])
        for f in range(4):
            es = (b'\x00\x00\x01\x40\x01' if f == 0
                  else b'\x00\x00\x01\x02\x01') + bytes([g, f]) * 200
            m.pes(100, es, pts, rai=f == 0, pcr=pts * 300)
            m.raw(null())
            pts += 3600
    return m.data()


def test_our_catalog_has_moq2ts_fields():
    p, objs = pack(moq2ts_stream())
    assert sum(o.key for o in objs) == 2
    entry = p.catalog_track('program-1', bitrate=20_000_000,
                            target_latency_ms=1000)
    ours = entry.to_dict()
    theirs = Catalog.from_json(MOQ2TS).find('program-1').to_dict()
    # moq2ts sends accessibleWindowTime; we name the PMT's SCTE-35 PID
    # (msfts-02 §6.11), which moq2ts leaves out.
    theirs.pop('accessibleWindowTime')
    assert ours.pop('mpeg2tsScte35Pid') == 503
    assert ours == theirs
    assert p.init_data == moq2ts_init()


def test_a_multiplex_names_no_scte35_pid():
    data, _ = gop_stream(1, programs=((1, PMT_PID), (2, PMT_PID + 1)),
                         streams=((0x02, VIDEO_PID), (0x86, 0x1F0)))
    p, _ = pack(data)
    assert p.scte35_pid == 0x1F0
    assert 'mpeg2tsScte35Pid' not in p.catalog_track('mux').extra


_BAD = [
    ({"mpeg2tsMode": "transparent"}, "mpeg2tsMode"),
    ({"mpeg2tsMode": None}, "mpeg2tsMode"),
    ({"mpeg2tsPacketSize": 190}, "mpeg2tsPacketSize"),
    ({"mpeg2tsPacketSize": "188"}, "mpeg2tsPacketSize"),
    ({"mpeg2tsPacketSize": True}, "mpeg2tsPacketSize"),
    ({"mpeg2tsPacketSize": None}, "mpeg2tsPacketSize"),
    ({"mpeg2tsMode": "es-packets"}, "without mpeg2tsEsPid"),
    ({"mpeg2tsEsPid": 256}, "mpeg2tsEsPid on"),
    ({"mpeg2tsPcrPid": 0x2000}, "mpeg2tsPcrPid"),
    ({"mpeg2tsPcrPid": -1}, "mpeg2tsPcrPid"),
    ({"mpeg2tsScte35Pid": "500"}, "mpeg2tsScte35Pid"),
    ({"mpeg2tsProgramNumber": 0}, "mpeg2tsProgramNumber"),
    ({"mpeg2tsProgramNumber": 65536}, "mpeg2tsProgramNumber"),
    ({"mpeg2tsMuxRate": 0}, "mpeg2tsMuxRate"),
    ({"mpeg2tsMode": "per-program", "mpeg2tsMuxRate": "fast"},
     "mpeg2tsMuxRate"),
    ({"mpeg2tsSiPids": [17, 17]}, "mpeg2tsSiPids"),
    ({"mpeg2tsSiPids": 17}, "mpeg2tsSiPids"),
    ({"mpeg2tsRandomAccess": "yes"}, "mpeg2tsRandomAccess"),
    ({"mpeg2tsMode": "unmodified-program", "mpeg2tsPacketSize": 192,
      "mpeg2tsTimestampMode": 1}, "mpeg2tsTimestampMode"),
    ({"packaging": "loc"}, "packaging"),
]


@pytest.mark.parametrize('fields,why', _BAD)
def test_malformed_track_is_rejected(fields, why):
    d = {**_TRACK, "mpeg2tsMode": "unmodified-program", **fields}
    d = {k: v for k, v in d.items() if v is not None}
    t = CatalogTrack.from_dict(d)
    with pytest.raises(MsftsError, match=why):
        MsftsTrack.from_entry(t)
    assert any(why in i for i in msfts.track_issues(t))


@pytest.mark.parametrize('fields,why', [
    ({"mpeg2tsTimestampMode": "opaque"}, "188-octet"),
    ({"mpeg2tsMuxRate": 6000000}, "mpeg2tsMuxRate on"),
    ({"mpeg2tsMode": "unmodified-multiplex", "mpeg2tsSiPids": [17]},
     "mpeg2tsSiPids on"),
    ({"mpeg2tsMode": "unmodified-multiplex", "mpeg2tsRandomAccess": True},
     "no reference program"),
    ({"mpeg2tsMode": "unmodified-multiplex", "altGroup": 1}, "altGroup"),
])
def test_publisher_rule_breaks_are_reported_not_rejected(fields, why):
    t = CatalogTrack.from_dict({**_TRACK, "mpeg2tsMode": "unmodified-program",
                                **fields})
    MsftsTrack.from_entry(t)
    issues = msfts.track_issues(t)
    assert len(issues) == 1 and why in issues[0]


@pytest.mark.parametrize('size,init_ref,item', [
    (188, 'i', InitData(id='i', data='R0AAEA==')),
    (188, 'i', InitData(id='i', data='not base64!')),
    (192, 'i', InitData.from_bytes('i', pat() + pmt())),
    (188, 'i', InitData(id='i', type='timeline', data='')),
    (188, 'j', InitData.from_bytes('i', pat() + pmt())),
    (188, None, InitData.from_bytes('i', pat() + pmt())),
], ids=['partial', 'base64', 'size', 'not-inline', 'no-entry', 'no-ref'])
def test_a_subscriber_uses_only_valid_init_data(size, init_ref, item):
    t = CatalogTrack.from_dict({**_TRACK, "mpeg2tsMode": "unmodified-program",
                                "mpeg2tsPacketSize": size,
                                "initRef": init_ref})
    assert msfts.track_init(Catalog(tracks=[t], initDataList=[item]),
                            t) is None
    good = InitData.from_bytes('i', pat() + pmt())
    t.initRef = 'i'
    t.extra['mpeg2tsPacketSize'] = 188
    assert msfts.track_init(Catalog(tracks=[t], initDataList=[good]),
                            t) == pat() + pmt()


@pytest.mark.parametrize('data,why', [
    (b'\x47' * 100, 'whole number'),
    (null() + b'\x00' * 188, 'packet 1 lacks'),
])
def test_init_data_must_be_whole_packets(data, why):
    t = CatalogTrack.from_dict({**_TRACK, "mpeg2tsMode": "unmodified-program",
                                "initRef": "i", "bitrate": 1})
    cat = Catalog(tracks=[t], initDataList=[InitData.from_bytes('i', data)])
    assert any(why in i for i in cat.validate())
    cat.initDataList = [InitData(id='i', data='not base64!')]
    assert any('initialization data' in i for i in cat.validate())


# -- packager ---------------------------------------------------------------

@pytest.mark.parametrize('n', [1, 7, 20])
@pytest.mark.parametrize('step', [1316, 188 * 3 + 50, 65536])
def test_objects_are_runs_of_packets_from_each_group_start(n, step):
    data, groups = gop_stream(4)
    p, objs = pack(data, n, step)
    want = objects_of(data, groups, n)
    assert [(o.payload, o.key) for o in objs] == want
    assert p.groups == 4
    # The lead-in before the first PAT is dropped, nothing else.
    assert p.dropped == groups[0][0]
    assert data.endswith(b''.join(o.payload for o in objs))


def pids_of(payload, size=P):
    return [((payload[i + 1] & 0x1F) << 8) | payload[i + 2]
            for i in range(size - P, len(payload), size)]


@pytest.mark.parametrize('pre,head,tail', [
    (('sdt', 'pat', 'pmt'), ['pat', 'pmt'], SDT_PID),
    (('sdt', 'null', 'pcr', 'pat', 'pmt'), ['pat', 'pmt'], VIDEO_PID),
    (('sdt', 'pat', 'pmt', 'null'), [], NULL_PID),
    (('sdt', 'pat', 'pmt', 'pcr'), [], VIDEO_PID),
    (('pat', 'pmt', 'sdt'), [], SDT_PID),
    (('null', 'pat', 'null', 'pmt'), ['pmt'], NULL_PID),
], ids=['sdt-psi', 'sdt-null-pcr-psi', 'null-after-psi',
        'adaptation-after-psi', 'sdt-after-psi', 'pmt-only'])
@pytest.mark.parametrize('programs', [((1, PMT_PID),),
                                      ((1, PMT_PID), (2, PMT_PID + 1))],
                         ids=['program', 'multiplex'])
@pytest.mark.parametrize('size', [P, 192])
def test_each_group_opens_with_the_psi_right_before_its_key_frame(
        pre, head, tail, programs, size):
    data, groups = gop_stream(3, pre=pre, programs=programs)
    src = m2ts(data) if size == 192 else data
    p, objs = pack(src, step=7 * size)
    assert p.groups == 3
    psi = {'pat': [0], 'pmt': [pid for _, pid in programs]}
    lead = [pid for kind in head for pid in psi[kind]] + [VIDEO_PID]
    keys = [k for k, o in enumerate(objs) if o.key]
    assert len(keys) == 3
    for k in keys:
        assert pids_of(objs[k].payload, size)[:len(lead)] == lead
    for k in keys[1:]:
        # What precedes that PSI ends the previous group.
        assert objs[k - 1].group == objs[k].group - 1
        assert pids_of(objs[k - 1].payload, size)[-1] == tail
    strip = [(b''.join(o.payload[i + size - P:i + size]
                       for i in range(0, len(o.payload), size)), o.key)
             for o in objs]
    assert strip == objects_of(data, groups, 7)
    assert src.endswith(b''.join(o.payload for o in objs))


@pytest.mark.parametrize('stype,key,other', [
    (0x02, MPEG2_I, MPEG2_P),
    (0x02, b'\x00\x00\x01\xb8' + b'\x00' * 4, MPEG2_P),
    (0x1B, b'\x00\x00\x00\x01\x09\xf0\x00\x00\x00\x01\x67\x64',
     b'\x00\x00\x00\x01\x09\xf0\x00\x00\x00\x01\x41\x9a'),
    (0x1B, b'\x00\x00\x01\x65\x88', b'\x00\x00\x01\x41\x9a'),
    (0x24, b'\x00\x00\x00\x01\x40\x01', b'\x00\x00\x00\x01\x02\x01'),
    (0x24, b'\x00\x00\x01\x26\x01', b'\x00\x00\x01\x02\x01'),
], ids=['mpeg2-seq', 'mpeg2-gop', 'h264-sps', 'h264-idr', 'h265-vps',
        'h265-idr'])
def test_key_frames_are_found_without_the_indicator(stype, key, other):
    data, groups = gop_stream(3, rai=False, video=key, other=other,
                              streams=((stype, VIDEO_PID),
                                       (0x0F, AUDIO_PID)))
    p, objs = pack(data)
    assert p.groups == 3
    assert [(o.payload, o.key) for o in objs] == objects_of(data, groups, 7)


def test_a_frame_without_indicator_or_key_syntax_opens_no_group():
    data, _ = gop_stream(3, rai=False, video=MPEG2_P)
    p, objs = pack(data)
    assert p.groups == 0 and objs == []
    assert p.ready


def test_a_slow_feed_flushes_a_partial_object_on_time():
    data, _ = from_first_group(*gop_stream(1, lead=False))
    p = TsPackager(7, flush_s=0.005)
    head = data[:10 * P]
    objs = p.feed(head, 1_000)
    assert [len(o.payload) // P for o in objs] == [7]
    assert p.flush_due() == 1_000 + 5_000
    late = p.flush(7_000)
    assert [(len(o.payload) // P, o.key, o.at_us) for o in late] == [
        (3, False, 1_000)]
    assert p.flush_due() is None
    more = p.feed(data[10 * P:12 * P], 9_000)
    assert more == [] and p.flush_due() == 14_000


@pytest.mark.parametrize('n,rate,wait', [
    (7, 20_000_000, 5_000),       # a datagram's worth: as before
    (348, None, 5_000),           # mux rate not yet measured
    (348, 20_000_000, 5_000 + 348 * P * 8_000_000 // 20_000_000),
])
def test_a_large_object_also_waits_its_fill_time(n, rate, wait):
    data, _ = from_first_group(*gop_stream(1, lead=False))
    p = TsPackager(n)
    p.feed(data[:10 * P], 1_000)
    p.bitrate = rate
    assert p.flush_due() == 1_000 + wait


def test_a_steady_feed_fills_every_object():
    # 20 Mb/s in 7-packet datagrams, up to 2 ms late, flushed the way
    # pub_media does: only a group's last object is short.
    data, groups = from_first_group(*gop_stream(3, frames=120))
    p = TsPackager(348)
    p.bitrate = 20_000_000
    step = 7 * P
    gap = step * 8_000_000 // p.bitrate
    jitter = [0, 1_500, 300, 2_000, 0, 800]
    out, now = [], 0
    for k, i in enumerate(range(0, len(data), step)):
        now = max(now, k * gap + jitter[k % len(jitter)])
        due = p.flush_due()
        if due is not None and due < now:
            out += p.flush(due)
        out += p.feed(data[i:i + step], now)
    out += p.close()
    assert [o.payload for o in out] == [d for d, _ in
                                        objects_of(data, groups, 348)]
    assert max(len(o.payload) for o in out) == 348 * P


def test_a_feed_sent_a_frame_at_a_time_fills_every_object():
    # 20 Mb/s, each 30 fps frame's 443 packets at once (ffmpeg -re): once
    # a gap between frames is seen, only a group's last object is short.
    data, groups = gop_stream(3, frames=120)
    data = data[groups[0][0] * P:]
    p = TsPackager(348)
    p.bitrate = 20_000_000
    burst = 443 * P
    out = []
    for k, i in enumerate(range(0, len(data), burst)):
        now = k * 33_333
        due = p.flush_due()
        if due is not None and due < now:
            out += p.flush(due)
        out += p.feed(data[i:i + burst], now)
    out += p.close()
    assert b''.join(o.payload for o in out) == data
    inner = [len(o.payload) // P for o, nxt in zip(out, out[1:])
             if nxt.group == o.group]
    assert inner[:2] == [348, 95]        # before the first gap
    assert inner[2:] == [348] * len(inner[2:]) and len(inner) > 6


def test_a_flush_leaves_the_psi_run_for_its_group():
    data, groups = from_first_group(*gop_stream(3, lead=False))
    p = TsPackager(7)
    objs = []
    t = 0
    for i in range(0, len(data), 7 * P):     # a burst every 20 ms
        t += 20_000
        objs += p.feed(data[i:i + 7 * P], t)
        due = p.flush_due()
        if due is not None:
            objs += p.flush(due)
    objs += p.close()
    assert sum(o.key for o in objs) == 3
    assert b''.join(o.payload for o in objs) == data
    heads = [o.payload for o in objs if o.key]
    starts, raps = groups
    for head, start, rap in zip(heads, starts, raps):
        assert head.startswith(data[start * P:(rap + 1) * P])
    assert all(len(o.payload) <= 7 * P for o in objs)


def test_elementary_data_after_the_psi_ends_the_run():
    m = Mux()
    m.raw(pat())
    m.raw(pmt())
    m.pes(VIDEO_PID, MPEG2_I + b'\x01' * 300, 1000, rai=True)
    m.pes(VIDEO_PID, MPEG2_P + b'\x02' * 300, 4600)
    m.raw(pat(cc=1))
    m.pes(AUDIO_PID, b'\xff\xfd' + b'\x03' * 100, 4600, stream_id=0xC0)
    gop = len(m.out)
    m.pes(VIDEO_PID, MPEG2_I + b'\x04' * 300, 8200, rai=True)
    data = m.data()
    _, objs = pack(data)
    heads = [o.payload for o in objs if o.key]
    assert len(heads) == 2 and heads[1].startswith(data[gop * P:(gop + 1) * P])


def test_object_stamp_is_its_first_packet_arrival():
    data, _ = gop_stream(1, lead=False)
    p = TsPackager(7)
    a = p.feed(data[:5 * P], 100)
    b = p.feed(data[5 * P:19 * P], 200)
    assert a == [] and [o.at_us for o in b] == [100, 200]


def test_bytes_between_packets_are_skipped():
    data, (starts, _) = gop_stream(2)
    cut = starts[1] * P
    dirty = data[:cut] + b'\x00\x47\x12' + data[cut:]
    p, objs = pack(dirty)
    assert p.resyncs == 3
    assert b''.join(o.payload for o in objs) == data[starts[0] * P:]


def test_psi_and_mux_rate_for_the_catalog():
    data, _ = from_first_group(*gop_stream(1, lead=False))
    p, _ = pack(data[:6 * P])
    assert p.ready and p.mode == 'unmodified-program'
    assert (p.program_number, p.pcr_pid, p.rap_pid) == (1, VIDEO_PID,
                                                        VIDEO_PID)
    assert p.streams == [(0x02, VIDEO_PID), (0x03, AUDIO_PID)]
    assert p.init_data == data[:2 * P]
    assert not p.psi_changed
    m = Mux()
    m.raw(pmt(((0x02, VIDEO_PID),), version=1))
    p.feed(m.data(), 0)
    assert p.psi_changed and p.init_data == data[:P] + m.data()


def test_mux_rate_is_measured_between_pcrs_a_second_apart():
    p = TsPackager()
    m = Mux()
    m.raw(pat())
    m.raw(pmt())
    m.put(VIDEO_PID, [b''], pcr=0, pusi=False)
    for _ in range(999):
        m.raw(null())
    m.put(VIDEO_PID, [b''], pcr=27_000_000, pusi=False)
    p.feed(m.data(), 0)
    assert p.bitrate == 1000 * P * 8 and p.bitrate_changed


def test_a_multiplex_names_no_reference_program():
    progs = ((1, PMT_PID), (2, PMT_PID + 1))
    data, groups = gop_stream(2, programs=progs)
    starts = groups[0]
    p, objs = pack(data)
    assert p.mode == 'unmodified-multiplex' and p.groups == 2
    d = p.catalog_track('mux-1').to_dict()
    for key in ('mpeg2tsProgramNumber', 'mpeg2tsPcrPid',
                'mpeg2tsRandomAccess', 'role'):
        assert key not in d
    assert d['mpeg2tsMode'] == 'unmodified-multiplex'
    assert d['initRef'] == 'init-mux-1'
    assert p.init_data == data[starts[0] * P:(starts[0] + 2) * P]
    assert [(o.payload, o.key) for o in objs] == objects_of(data, groups, 7)


def test_long_psi_run_makes_object_0_longer():
    data, groups = gop_stream(2, programs=tuple(
        (n, PMT_PID + n) for n in range(1, 10)))
    _, objs = pack(data)
    first = [o for o in objs if o.key]
    assert len(first[0].payload) // P == 1 + 9 + 1
    assert [(o.payload, o.key) for o in objs] == objects_of(data, groups, 7)


def test_audio_only_groups_a_second_apart():
    m = Mux()
    m.raw(pat())
    m.raw(pmt(((0x03, AUDIO_PID),), pcr_pid=AUDIO_PID))
    starts = []
    for k in range(100):                      # 24 ms frames, 2.4 s
        pts = 1000 + k * 2160
        if k in (0, 42, 84):
            starts.append(len(m.out))
        m.pes(AUDIO_PID, b'\xff\xfd' + b'\x11' * 400, pts, stream_id=0xC0)
    data = m.data()
    p, objs = pack(data)
    assert p.catalog_track('program-1').role == 'audio'
    assert p.groups == 3
    keys = [i for i, o in enumerate(objs) if o.key]
    assert len(keys) == 3
    # PSI before the first frame leads the first group.
    assert b''.join(o.payload for o in objs) == data


def _ffmpeg_mpeg2(path, seconds=3):
    """The target tracks' shape at low resolution: MPEG-2 video and mp2
    in a CBR mux with null padding, PCR every 20 ms, PAT/PMT every
    100 ms, a key frame every second."""
    if shutil.which('ffmpeg') is None:
        pytest.skip('ffmpeg not installed')
    subprocess.run(
        ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y', '-f', 'lavfi',
         '-i', f'testsrc2=size=320x180:rate=25:duration={seconds}', '-f',
         'lavfi', '-i', f'sine=f=1000:sample_rate=48000:duration={seconds}',
         '-c:v', 'mpeg2video', '-b:v', '1500k', '-maxrate', '1500k',
         '-minrate', '1500k', '-bufsize', '1000k', '-g', '25', '-bf', '0',
         '-c:a', 'mp2', '-b:a', '192k', '-muxrate', '2000000',
         '-mpegts_service_id', '1', '-pat_period', '0.1', '-pcr_period', '20',
         '-f', 'mpegts', str(path)], check=True)
    return path.read_bytes()


@pytest.mark.parametrize('n', [1, 7, 20])
def test_lead_packets_open_the_first_object(n):
    """With `lead`, the packets before the first random access point lead
    object 0 of the first group, which still holds that point (§5.2)."""
    data, (starts, raps) = gop_stream(3)
    p, objs = pack(data, packager=TsPackager(n, lead=True))
    assert b''.join(o.payload for o in objs) == data
    first = objs[0]
    assert first.key and first.group == 0
    assert len(first.payload) >= (raps[0] + 1) * P
    assert p.dropped == 0 and p.groups == 3


def test_lead_keeps_the_last_lead_packets(monkeypatch):
    monkeypatch.setattr(msfts, 'LEAD_PACKETS', 3)
    data, (starts, raps) = gop_stream(2)
    p, objs = pack(data, packager=TsPackager(7, lead=True))
    k = raps[0] - 3
    assert p.dropped == k
    assert b''.join(o.payload for o in objs) == data[k * P:]
    assert objs[0].key


def test_lead_without_a_random_access_point_is_dropped_at_the_end():
    data, (starts, _) = gop_stream(1, frames=1)
    head = data[:starts[0] * P + 2 * P]
    p, objs = pack(head, packager=TsPackager(7, lead=True))
    assert objs == [] and p.dropped == len(head) // P


def test_ffmpeg_mpeg2_cbr_stream(tmp_path):
    data = _ffmpeg_mpeg2(tmp_path / 'cbr.ts')
    p, objs = pack(data)
    # The SDT before the first PAT leads no group.
    assert data[1:3] == b'\x40\x11'
    assert p.groups == 3 and p.dropped == 1
    assert b''.join(o.payload for o in objs) == data[P:]
    assert p.bitrate == 2_000_000
    assert p.streams[0][0] == 0x02 and p.rap_pid == p.streams[0][1]
    nulls = sum(1 for i in range(0, len(data), P)
                if data[i + 1] & 0x1F == 0x1F and data[i + 2] == 0xFF)
    assert nulls > 0
    for o in objs:
        if o.key:
            assert b'\x00\x00\x01\xb3' in o.payload
            # The PAT, or the key frame when other packets follow the PMT.
            assert pids_of(o.payload)[0] in (0, p.rap_pid)


# -- subscriber order ---------------------------------------------------

def test_order_releases_in_group_and_object_order():
    o = PacketOrder(hold_s=0.5)
    assert o.push(0, 0, 'a', 0) == [(0, 0, 'a')]
    assert o.push(1, 0, 'c', 0.01) == []            # next group waits
    assert o.push(0, 1, 'b', 0.02) == [(0, 1, 'b')]
    assert o.deadline == 0.52                       # progress restarts it
    assert o.end_group(0, 0.03) == [(1, 0, 'c')]
    assert o.deadline is None
    assert o.push(1, 1, 'd', 0.04) == [(1, 1, 'd')]
    assert o.push(0, 2, 'x', 0.05) == [] and o.late == 1
    assert o.end_group(1, 0.06) == []
    assert o.push(3, 0, 'e', 0.07) == [(3, 0, 'e')]  # a group may be skipped


def test_order_skips_an_open_group_after_the_hold():
    o = PacketOrder(hold_s=0.5)
    o.push(5, 0, 'a', 0)
    assert o.push(6, 0, 'b', 1.0) == [] and o.deadline == 1.5
    assert o.timeout(1.4) == []
    assert o.timeout(1.5) == [(6, 0, 'b')] and o.skipped == 1
    assert o.push(5, 1, 'late', 1.6) == [] and o.late == 1


def test_order_holds_a_gap_inside_a_group():
    o = PacketOrder(hold_s=0.5)
    o.push(0, 0, 'a', 0)
    assert o.push(0, 2, 'c', 0.1) == []
    assert o.push(0, 1, 'b', 0.2) == [(0, 1, 'b'), (0, 2, 'c')]
    assert o.push(0, 5, 'f', 0.3) == []
    assert o.timeout(0.8) == [(0, 5, 'f')]


def test_order_end_before_the_group_starts_and_rejected_objects():
    o = PacketOrder()
    o.push(0, 0, 'a', 0)
    assert o.end_group(1, 0.1) == []        # group 1 ended before it began
    o.push(2, 0, 'c', 0.2)
    assert o.push(1, 0, None, 0.3) == []    # rejected: held as a gap
    assert o.end_group(0, 0.4) == [(1, 0, None), (2, 0, 'c')]


def test_order_starts_mid_group_and_drains_in_order():
    o = PacketOrder()
    assert o.push(4, 3, 'x', 0) == [(4, 3, 'x')]
    o.push(5, 1, 'b', 0)
    o.push(5, 0, 'a', 0)
    o.push(4, 9, 'y', 0)
    assert o.drain() == [(4, 9, 'y'), (5, 0, 'a'), (5, 1, 'b')]
    assert o.held == 0 and o.deadline is None


def test_order_waits_for_a_repaired_group_within_its_hold():
    o = PacketOrder(hold_s=0.5)
    o.push(0, 0, 'a', 0)
    o.push(0, 1, 'b', 0)
    o.wait([0])                             # its stream was reset
    assert o.push(1, 0, 'c', 0.1) == [] and o.deadline == 0.6
    assert o.push(0, 2, 'r', 0.2, fetched=True) == [(0, 2, 'r')]
    assert o.deadline == 0.6
    assert o.end_group(0, 0.3) == [(1, 0, 'c')]


def test_order_stops_at_skipped_groups_under_repair():
    o = PacketOrder(hold_s=0.5)
    o.push(0, 0, 'a', 0)
    o.wait(range(1, 3))
    o.push(3, 0, 'd', 0.1)
    assert o.end_group(0, 0.2) == []        # groups 1 and 2 are on the way
    assert o.push(2, 0, 'c', 0.3) == []
    assert o.push(1, 0, 'b', 0.4) == [(1, 0, 'b')]
    assert o.end_group(1, 0.5) == [(2, 0, 'c')]
    assert o.end_group(2, 0.6) == [(3, 0, 'd')]
    o.wait([1])                             # behind the order: ignored
    assert o.end_group(3, 0.7) == []


def test_order_stops_at_a_repair_sent_after_its_group_ended():
    o = PacketOrder(hold_s=0.5)
    o.push(0, 0, 'a', 0)
    assert o.end_group(0, 0.1) == []
    o.wait(range(1, 3))
    assert o.push(3, 0, 'd', 0.2) == []
    assert o.push(1, 0, 'b', 0.3) == [(1, 0, 'b')]
    assert o.end_group(1, 0.4) == []
    assert o.end_group(2, 0.5) == [(3, 0, 'd')] and o.late == 0


def test_order_skips_a_repair_at_its_own_hold():
    o = PacketOrder(hold_s=0.5)
    o.push(0, 0, 'a', 0)
    o.wait([0])
    o.push(1, 0, 'c', 0.1)
    assert o.timeout(0.5) == []
    assert o.timeout(0.6) == [(1, 0, 'c')] and o.skipped == 1
    assert o.push(0, 1, 'r', 0.7, fetched=True) == []
    assert (o.late, o.late_fetched) == (0, 1)


def test_repaired_objects_do_not_extend_the_hold():
    o = PacketOrder(hold_s=0.5)
    o.push(0, 0, 'a', 0)
    assert o.push(0, 5, 'f', 0.1) == [] and o.deadline == 0.6
    assert o.push(0, 1, 'r1', 0.3, fetched=True) == [(0, 1, 'r1')]
    assert o.push(0, 2, 'r2', 0.4, fetched=True) == [(0, 2, 'r2')]
    assert o.deadline == 0.6                # repairs are not progress
    assert o.left(0, 3, 0.4) == pytest.approx(0.2)
    assert o.timeout(0.6) == [(0, 5, 'f')] and o.skipped == 1
    assert o.passed(0, 4) and o.left(0, 3, 0.7) == 0.0
    assert o.push(0, 3, 'r3', 0.7, fetched=True) == []
    assert o.late_fetched == 1
    # A repaired object that releases held live ones is progress for them.
    assert o.end_group(0, 0.75) == []
    assert o.push(1, 0, 'g', 0.8) == [(1, 0, 'g')]
    o.push(1, 2, 'i', 0.8)
    o.push(1, 4, 'k', 0.8)
    assert o.deadline == pytest.approx(1.3)
    assert o.push(1, 1, 'h', 0.9, fetched=True) == [(1, 1, 'h'), (1, 2, 'i')]
    assert o.deadline == pytest.approx(1.4)
    assert o.drain() == [(1, 4, 'k')]
    assert o.deadline is None and o.left(2, 0, 2.0) == 0.5


# -- two tracks on one session, through the relay -------------------------

_PORT = 32000


async def _serve(port, use_quic):
    relay._announced.clear()
    relay._tracks.clear()
    srv = relay._build_server('localhost', port, CERT, KEY,
                              use_quic=use_quic, draft=18)
    for _ in range(40):
        try:
            return srv, await srv.serve()
        except OSError:
            await asyncio.sleep(0.05)
    return srv, await srv.serve()


def _client(port, use_quic):
    return MOQTClient('localhost', port, path='/', use_quic=use_quic,
                      verify_tls=False, supported_drafts=[18])


@requires_certs
@pytest.mark.parametrize('use_quic', [True, False], ids=['quic', 'wt'])
async def test_two_mpeg2ts_tracks_on_one_session(use_quic):
    port = _PORT + (not use_quic)
    ns = f'msfts/two/{port}'
    streams = {}
    catalog = Catalog(generatedAt=0, tracks=[], initDataList=[])
    # One track of 188-octet packets and one of 192: the packet size is
    # per track.
    for name, frames, size in (('program-1', 6, 188), ('program-2', 9, 192)):
        data, (starts, _) = gop_stream(4, frames=frames)
        if size == 192:
            data = m2ts(data)
        p, objs = pack(data)
        assert p.packet_size == size
        streams[name] = (data, starts, objs, size)
        entry = p.catalog_track(name, bitrate=1_000_000)
        catalog.tracks.append(entry)
        catalog.initDataList.append(InitData.from_bytes(entry.initRef,
                                                        p.init_data))
    assert catalog.validate() == []
    got = {name: [] for name in streams}
    srv, handle = await _serve(port, use_quic)
    try:
        async with _client(port, use_quic).connect() as pub_s, \
                _client(port, use_quic).connect() as sub_s:
            await pub_s.client_session_init()
            await sub_s.client_session_init()
            pub = MediaPublisher(pub_s, ns, catalog)
            tracks = {n: pub.add_track(MsftsTrackPublisher(pub_s, ns, n))
                      for n in streams}
            await pub.start(announce_namespace=True, publish_track=False)
            sub = MediaSubscriber(
                sub_s, ns, on_frame=lambda n, f, g, o: got[n].append(
                    (g, o, f.payload)))
            await sub.start(timeout=10)
            assert set(sub.tracks) == set(streams)
            assert all(isinstance(t, MsftsTrackSubscriber)
                       for t in sub.tracks.values())
            for name, track in tracks.items():
                deadline = time.monotonic() + 5
                while track.demand[0] == 0:
                    assert time.monotonic() < deadline
                    await asyncio.sleep(0.02)
            for k in range(max(len(s[2]) for s in streams.values())):
                for name, (_, _, objs, _) in streams.items():
                    if k < len(objs):
                        await tracks[name].send_frame(
                            objs[k].payload, key_frame=objs[k].key,
                            timestamp=objs[k].at_us)
                await asyncio.sleep(0)
            for track in tracks.values():
                await track.finish()
            deadline = time.monotonic() + 10
            while any(len(got[n]) < len(streams[n][2]) for n in streams):
                assert time.monotonic() < deadline, {
                    n: len(v) for n, v in got.items()}
                await asyncio.sleep(0.05)
    finally:
        await srv.close_sessions()
        handle.close()
    for name, (data, starts, objs, size) in streams.items():
        rx = got[name]
        assert rx, name
        assert [(g, o) for g, o, _ in rx] == sorted((g, o) for g, o, _ in rx)
        assert b''.join(p for _, _, p in rx) == data[starts[0] * size:], name
        assert sub.tracks[name].packet_size == size
        assert sub.tracks[name].objects_rejected == 0
        assert sum(1 for _, o, _ in rx if o == 0) == 4


# -- PSI changes: a new track for a changed track field (§6) --------------

def changing_stream(segments, frames=6, mid=3):
    """GOPs whose PSI follows `segments`, a list of (gops, programs,
    video PID): an SDT, a null, then each segment's PAT and PMT open its
    GOPs, and the next segment's arrive mid-GOP, `mid` frames into the
    last GOP before it. Returns (bytes, [(first GOP start, change)], ...)
    per segment: the packet index of its first GOP's PAT, and of the
    changed PAT that ends it (None for the last)."""
    m = Mux()
    pts = 90_000
    marks = []

    def psi(programs, vpid):
        for n, pmt_pid in ((0, None),) + tuple(programs):
            if pmt_pid is None:
                m.raw(pat(programs, m.cc.get(0, 0)))
                m.cc[0] = (m.cc.get(0, 0) + 1) & 0xF
            else:
                m.raw(pmt(((0x02, vpid), (0x03, AUDIO_PID)), pcr_pid=vpid,
                          cc=m.cc.get(pmt_pid, 0), pid=pmt_pid, program=n))
                m.cc[pmt_pid] = (m.cc.get(pmt_pid, 0) + 1) & 0xF

    for k, (gops, programs, vpid) in enumerate(segments):
        start = len(m.out) + 2
        change = None
        for g in range(gops):
            m.raw(sdt(m.cc.get(SDT_PID, 0)))
            m.cc[SDT_PID] = (m.cc.get(SDT_PID, 0) + 1) & 0xF
            m.raw(null())
            psi(programs, vpid)
            for f in range(frames):
                if (g == gops - 1 and f == mid
                        and k + 1 < len(segments)):
                    change = len(m.out)
                    psi(segments[k + 1][1], segments[k + 1][2])
                es = (MPEG2_I if f == 0 else MPEG2_P) + bytes(
                    [k, g, f]) * 300
                m.pes(vpid, es, pts, rai=f == 0,
                      pcr=pts * 300 if f == 0 else None)
                m.pes(AUDIO_PID, b'\xff\xfd' + bytes([f]) * 300, pts,
                      stream_id=0xC0)
                m.raw(null())
                pts += 3600
        marks.append((start, change))
    return m.data(), marks


ONE = ((1, PMT_PID),)
TWO = ((1, PMT_PID), (2, PMT_PID + 1))


@pytest.mark.parametrize('segments,modes,programs', [
    ([(3, ONE, VIDEO_PID), (3, ((2, PMT_PID),), VIDEO_PID)],
     ['unmodified-program'] * 2, [1, 2]),
    ([(3, ONE, VIDEO_PID), (3, TWO, VIDEO_PID), (3, ONE, VIDEO_PID)],
     ['unmodified-program', 'unmodified-multiplex', 'unmodified-program'],
     [1, None, 1]),
], ids=['program-number', 'pat-gains-and-loses-a-program'])
def test_a_changed_track_field_starts_the_next_track(segments, modes,
                                                     programs):
    data, marks = changing_stream(segments)
    p = TsPackager(7)
    objs, entries = [], {}
    for i in range(0, len(data), 1316):
        for o in p.feed(data[i:i + 1316], i):
            objs.append(o)
            if o.track not in entries:
                entries[o.track] = p.catalog_track(f't{o.track}').to_dict()
    objs += p.close()
    assert sorted(entries) == list(range(1, len(segments) + 1))
    first = 0
    for gen, (mode, prog) in enumerate(zip(modes, programs), 1):
        assert entries[gen]['mpeg2tsMode'] == mode
        assert entries[gen].get('mpeg2tsProgramNumber') == prog
        mine = [o for o in objs if o.track == gen]
        # Its first object a group start; group IDs go on from the last
        # track's.
        assert mine[0].key
        gops = segments[gen - 1][0]
        assert [o.group for o in mine if o.key] == list(range(first,
                                                              first + gops))
        first += gops
        start, change = marks[gen - 1]
        end = len(data) if change is None else change * P
        # The old track ends before the changed PAT; the packets from it
        # to the next GOP are dropped; the next track starts at that GOP.
        assert b''.join(o.payload for o in mine) == data[start * P:end]


def test_an_es_pid_change_keeps_the_track():
    data, marks = changing_stream([(3, ONE, VIDEO_PID),
                                   (3, ONE, VIDEO_PID + 0x10)])
    p, objs = pack(data)
    assert {o.track for o in objs} == {1}
    assert p.psi_changed
    assert p.rap_pid == p.pcr_pid == VIDEO_PID + 0x10
    # Every packet from the first PAT goes on, the change's included.
    assert b''.join(o.payload for o in objs) == data[marks[0][0] * P:]
    assert sum(o.key for o in objs) == 6
    assert p.catalog_track('t').to_dict()['mpeg2tsPcrPid'] == VIDEO_PID + 0x10


def test_a_new_program_in_a_multiplex_keeps_the_track():
    three = TWO + ((3, PMT_PID + 2),)
    data, marks = changing_stream([(3, TWO, VIDEO_PID),
                                   (3, three, VIDEO_PID)])
    _, objs = pack(data)
    assert {o.track for o in objs} == {1}
    assert b''.join(o.payload for o in objs) == data[marks[0][0] * P:]


def test_key_objects_carry_their_pts():
    data, _ = gop_stream(3, lead=False)
    _, objs = pack(data)
    assert [o.pts for o in objs if o.key] == [90_000, 90_000 + 6 * 3600,
                                              90_000 + 12 * 3600]
    assert all(o.pts is None for o in objs if not o.key)


def test_objects_are_placed_on_the_pcr_timeline():
    """CBR packets, a PCR every 10th on the video PID: an object's first
    packet sits between the PCRs around it, or past the last at their
    rate."""
    m = Mux()
    m.raw(pat())
    m.raw(pmt())
    tick = 27_000                                   # 1 ms a packet
    for j in range(400):
        pcr = j * tick if j % 10 == 0 else None
        rai = j % 60 == 0
        size = 176 if pcr is not None else 182 if rai else 184
        m.out.append(ts(VIDEO_PID, b'\x05' * size, pusi=rai, cc=j & 15,
                        pcr=pcr, rai=rai))
    data = m.data()
    p = TsPackager(7)
    objs = []
    for i in range(0, len(data), 7 * P):
        objs += p.feed(data[i:i + 7 * P], i)
    objs += p.close()
    assert objs and b''.join(o.payload for o in objs) == data
    at = 0
    for o in objs:
        first = at - 2                               # packet 2 is PCR 0
        # Before a second PCR gives the rate, the first PCR's time.
        assert o.pcr == max(0, first) * tick, (first, o.pcr)
        at += len(o.payload) // P


@pytest.mark.parametrize('back,disc', [
    (True, True), (True, False), (False, True)],
    ids=['back-flagged', 'back-unflagged', 'ahead-flagged'])
def test_the_pcr_timeline_goes_on_across_a_discontinuity(back, disc):
    """At packet 200 the PCR starts over (or leaps ahead); the objects'
    PCRs go on at the rate before it."""
    m = Mux()
    m.raw(pat())
    m.raw(pmt())
    tick = 27_000
    for j in range(400):
        pcr = None
        if j % 10 == 0:
            pcr = j * tick if j < 200 else (
                (j - 200) * tick if back else (j + 5000) * tick)
        rai = j % 60 == 0
        size = 176 if pcr is not None else 182 if rai else 184
        m.out.append(ts(VIDEO_PID, b'\x05' * size, pusi=rai, cc=j & 15,
                        pcr=pcr, rai=rai, disc=disc and j == 200))
    data = m.data()
    p = TsPackager(7)
    objs = []
    for i in range(0, len(data), 7 * P):
        objs += p.feed(data[i:i + 7 * P], i)
    objs += p.close()
    at = 0
    for o in objs:
        assert o.pcr == max(0, at - 2) * tick
        at += len(o.payload) // P
    assert p.pcr_steps == 1 and b''.join(o.payload for o in objs) == data


def stepped_stream(step=None, *, gops=3, frames=6, pts0=90_000,
                   disc=False):
    """GOPs as gop_stream's, a PCR on each frame. `step` = (gop, frame,
    ticks): from that frame on, the PTS and PCR move by `ticks` (90 kHz),
    with `disc` the discontinuity_indicator on its PCR. Returns (bytes,
    each GOP's PAT, each key frame's, the step's)."""
    m = Mux()
    starts, raps, at = [], [], None
    pts = pts0
    wrap = 1 << 33
    for g in range(gops):
        m.raw(sdt(m.cc.get(SDT_PID, 0)))
        m.cc[SDT_PID] = (m.cc.get(SDT_PID, 0) + 1) & 0xF
        m.raw(null())
        starts.append(len(m.out))
        m.raw(pat(cc=m.cc.get(0, 0)))
        m.cc[0] = (m.cc.get(0, 0) + 1) & 0xF
        m.raw(pmt(cc=m.cc.get(PMT_PID, 0)))
        m.cc[PMT_PID] = (m.cc.get(PMT_PID, 0) + 1) & 0xF
        raps.append(len(m.out))
        for f in range(frames):
            flag = False
            if step is not None and (g, f) == step[:2]:
                pts += step[2]
                at, flag = len(m.out), disc
            t = pts % wrap
            es = (MPEG2_I if f == 0 else MPEG2_P) + bytes([g, f]) * 300
            m.pes(VIDEO_PID, es, t, rai=f == 0, pcr=t * 300, disc=flag)
            m.pes(AUDIO_PID, b'\xff\xfd' + bytes([f]) * 300, t,
                  stream_id=0xC0)
            m.raw(null())
            pts += 3600
    return m.data(), starts, raps, at


def _steps(caplog):
    return [r.getMessage() for r in caplog.records
            if 'source PCR step' in r.getMessage()]


@pytest.mark.parametrize('ticks,disc,size', [
    (-900_000, False, '-9960 ms'),
    (95_000, False, '+1095 ms'),
    (3600, True, '+80 ms (discontinuity_indicator)'),
], ids=['back', 'ahead', 'flagged'])
def test_a_source_pcr_step_is_counted_and_passes_unchanged(
        ticks, disc, size, caplog):
    """msfts-02 §5.4: a source discontinuity reaches the subscriber
    unchanged. Nothing is dropped and groups open at the random access
    points as without the step; it is counted and logged once."""
    data, starts, raps, at = stepped_stream((1, 3, ticks), disc=disc)
    p = TsPackager(7)
    p.name = 'program-1'
    with caplog.at_level(logging.INFO, logger='aiomoqt.media.msfts'):
        _, objs = pack(data, packager=p)
    assert [(o.payload, o.key) for o in objs] == objects_of(
        data, (starts, raps), 7)
    assert b''.join(o.payload for o in objs) == data[starts[0] * P:]
    assert [o.group for o in objs if o.key] == [0, 1, 2]
    assert p.pcr_steps == 1 and p.dropped == starts[0]
    assert _steps(caplog) == [f"MSFTS: source PCR step {size} "
                              f"at 1.{(at - starts[1]) // 7} track=program-1"]


@pytest.mark.parametrize('pts0,ticks', [
    ((1 << 33) - 7 * 3600, 0),
    (90_000, 45_000),
], ids=['wrap', 'ahead-under-1s'])
def test_a_pcr_wrap_or_a_short_step_is_no_step(pts0, ticks, caplog):
    data, starts, raps, _ = stepped_stream((1, 3, ticks), pts0=pts0)
    with caplog.at_level(logging.INFO, logger='aiomoqt.media.msfts'):
        p, objs = pack(data)
    assert p.pcr_steps == 0 and not _steps(caplog)
    assert [(o.payload, o.key) for o in objs] == objects_of(
        data, (starts, raps), 7)


def test_an_encoder_restart_passes_unchanged(caplog):
    """A second encode after the first, its PCR back at its start: the
    output is both, byte for byte; the step lands on the next group's
    key frame."""
    pre = ('sdt', 'null', 'pat', 'pmt')
    a, ga = gop_stream(2, lead=False, pre=pre)
    b, gb = gop_stream(2, lead=False, pre=pre)
    k = len(a) // P
    groups = tuple(x + [i + k for i in y] for x, y in zip(ga, gb))
    with caplog.at_level(logging.INFO, logger='aiomoqt.media.msfts'):
        p, objs = pack(a + b)
    assert b''.join(o.payload for o in objs) == (a + b)[ga[0][0] * P:]
    assert [(o.payload, o.key) for o in objs] == objects_of(a + b, groups, 7)
    assert p.pcr_steps == 1
    assert _steps(caplog) == ["MSFTS: source PCR step -240 ms "
                              "at 2.0"]


def test_m2ts_pcr_step_passes_unchanged():
    data, starts, raps, _ = stepped_stream((1, 3, -900_000))
    p, objs = pack(m2ts(data))
    assert p.packet_size == 192 and p.pcr_steps == 1
    assert b''.join(o.payload for o in objs) == m2ts(data)[starts[0] * 192:]


# -- 192-octet source packets (§5.1, §6.3, §6.10) ----------------------------

@pytest.mark.parametrize('step', [1316, 192 * 7, 100, 65536])
def test_m2ts_packets_are_carried_with_their_prefix(step):
    data, groups = gop_stream(4)
    want = objects_of(data, groups, 7)
    junk = b'\x00\x47\x11' * 30
    d192 = m2ts(data)
    p, objs = pack(junk + d192, step=step)
    assert p.packet_size == 192 and p.resyncs == len(junk)
    at = groups[0][0]
    for o, (w, key) in zip(objs, want):
        n = len(w) // P
        assert o.payload == d192[at * 192:(at + n) * 192] and o.key == key
        check_payload(o.payload, 192)
        at += n
    assert len(objs) == len(want)
    assert p.groups == 4 and p.dropped == groups[0][0]
    init = p.init_data
    check_payload(init, 192)
    assert init[4::192] == b'\x47\x47' and init[4:192] == pat()
    entry = p.catalog_track('program-1', bitrate=1_000_000)
    assert entry.extra['mpeg2tsPacketSize'] == 192
    assert 'mpeg2tsTimestampMode' not in entry.extra
    cat = Catalog(tracks=[entry], initDataList=[
        InitData.from_bytes(entry.initRef, init)])
    assert msfts.track_issues(entry, cat) == []
    assert msfts.track_init(cat, entry) == init


def test_a_short_stream_settles_its_packet_size_at_its_end():
    p = TsPackager()
    assert p.feed(pat() + pmt(), 0) == [] and p.packet_size is None
    p.close()
    assert p.packet_size == 188 and p.ready
    q = TsPackager()
    q.feed(m2ts(pat() + pmt()), 0)
    q.close()
    assert q.packet_size == 192 and q.ready
    assert q.init_data == m2ts(pat() + pmt())


def test_a_packet_size_given_is_kept():
    with pytest.raises(ValueError):
        TsPackager(packet_size=204)
    p, objs = pack(m2ts(gop_stream(2)[0]),
                   packager=TsPackager(packet_size=192))
    assert p.packet_size == 192 and p.resyncs == 0 and objs


def test_the_subscriber_rejects_partial_m2ts_packets():
    got = []
    sub = MsftsTrackSubscriber(object(), 'ns', 't', packet_size=192,
                               on_frame=lambda f, g, o: got.append(o))
    obj = type('Obj', (), {'status': None, 'extensions': None})
    for oid, payload in enumerate([m2ts(null() * 2), null() * 2,
                                   m2ts(null())[:-4], m2ts(null())]):
        m = obj()
        m.group_id, m.object_id, m.payload = 0, oid, payload
        sub._on_object(m, len(payload), 0, 0, 0)
    assert got == [0, 3] and sub.objects_rejected == 2


def test_pcr_timestamps_follow_a_wall_clock_step():
    """A PCR every 100 ms, a third arriving on time and the rest 5 ms
    late; the wall clock steps back 50 ms at 10 s and ahead 100 ms at
    20 s. A time is never later than its arrival, follows a step back
    at once and a step ahead within two 5 s windows."""
    t = msfts.PcrTimestamps(0, 0)
    w0 = 1_800_000_000_000_000
    for k in range(400):
        at = w0 + k * 100_000 + (5_000 if k % 3 else 0)
        at += (-50_000 if k >= 100 else 0) + (100_000 if k >= 200 else 0)
        us = t.wall_us(k * 2_700_000, at)
        assert us <= at
        if k < 200 or k >= 310:
            assert us >= at - 5_000, k


def test_pcr_timestamps_start_over_after_a_stall():
    """The source stops 3 s and resumes at the PCR it stopped at: the
    times after it start over at their arrival."""
    t = msfts.PcrTimestamps(0, 0)
    w0 = 1_800_000_000_000_000
    for k in range(100):
        at = w0 + k * 10_000 + (3_000_000 if k >= 50 else 0)
        pcr = (k if k < 50 else k - 1) * 270_000
        us = t.wall_us(pcr, at)
        assert us == at, k


def test_pcr_timestamps_round_trip_through_a_subscriber():
    from aiomoqt.utils.timing import (
        OBJECT_TIMESTAMP, TIMESCALE, TrackTiming, capture_time_us,
        decode_mapping, TIMESTAMP_MAPPING,
    )
    t = msfts.PcrTimestamps(first_group=12, wall0_us=1_800_000_000_000_000)
    props = t.track_properties(vi64=True)
    assert props[TIMESCALE] == 90_000
    assert decode_mapping(props[TIMESTAMP_MAPPING], True) == (
        12, 1_800_000_000_000_000 * 9 // 100, 0, 0)
    timing = TrackTiming.from_properties(props, vi64=True)
    # The first PCR at its arrival, later ones at their PCR plus the
    # window's least offset: an early one lowers it, one far ahead
    # takes its arrival.
    arrivals = [(0, 1_799_999_999_000_000), (27_000_000, 1_800_000_000_100_000),
                (54_000_000, 1_800_000_000_900_000),
                (81_000_000, 1_800_000_001_950_000),
                (10 ** 12, 1_800_000_009_000_000)]
    want = [1_799_999_999_000_000, 1_800_000_000_000_000,
            1_800_000_000_900_000, 1_800_000_001_900_000,
            1_800_000_009_000_000]
    for (pcr, at), w in zip(arrivals, want):
        us = t.wall_us(pcr, at)
        assert us == w
        exts = t.object_properties(12, 0, us)
        assert set(exts) == {OBJECT_TIMESTAMP}
        got, source = capture_time_us(timing, 12, 3, exts)
        assert source == 'frindell' and abs(got - us) <= 11
    assert t.wall_us(None, 5) == 5


def test_track_names_follow_the_pat():
    from types import SimpleNamespace as NS
    from aiomoqt.tools.pub_media import _msfts_name
    names = []
    for programs in (ONE, ((2, PMT_PID),), TWO, ONE):
        p = TsPackager(packet_size=P)
        p.feed(pat(programs), 0)
        names.append((_msfts_name(NS(trackname=None), p),
                      _msfts_name(NS(trackname='feed'), p)))
    assert names == [('program-1', 'feed-program-1'),
                     ('program-2', 'feed-program-2'),
                     ('mux', 'feed-mux'),
                     ('program-1', 'feed-program-1')]

