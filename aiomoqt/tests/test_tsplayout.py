"""PCR-locked playout and TS analysis (aiomoqt.media.tsplayout) against
synthetic PCR schedules: release times, late and lost objects and the
breaks they make, the buffers recomputed in one run, PCR discontinuities
and wrap, CC errors, 192-octet source packets, initialization data, and
the JSON lines' schema."""
import io
import json
import os
import random

import jsonschema
import pytest

from aiomoqt.media.tsplayout import BUFFERS_MS, TsPlayout
from aiomoqt.tests.test_msfts import m2ts, null, ts

MS = 1_000_000
BASE = 10 ** 12
PID = 0x100
SCHEMA = os.path.join(os.path.dirname(__file__), 'vectors',
                      'ts_analysis_schema.json')


def cbr(n, *, every=10, start=0, jump=None):
    """n packets on PID, one a millisecond on the PCR clock, a PCR on
    every `every`-th. `jump` = (index, ticks, discontinuity flag) moves
    the PCR from that packet on."""
    out = []
    for j in range(n):
        pcr = None
        disc = False
        if j % every == 0:
            pcr = start + j * 27_000
            if jump is not None and j >= jump[0]:
                pcr += jump[1]
                disc = jump[2] and j == jump[0]
            pcr %= (1 << 33) * 300
        out.append(ts(PID, b'\x11' * (176 if pcr is not None else 184),
                      cc=j & 15, pcr=pcr, disc=disc))
    return out


def objects(pkts, size=7):
    return [b''.join(pkts[i:i + size]) for i in range(0, len(pkts), size)]


def feed(p, objs, avail_ms, skip=(), start=0):
    """Object k (from `start`) available at BASE + avail_ms(k) ms."""
    for k, o in enumerate(objs, start):
        if k in skip:
            continue
        p.push(o, BASE + int(avail_ms(k) * MS), 0, k)


def _on_time(k):
    return 7 * k + 6                 # its last packet's send time


def _stalled(k):
    # Object 300 is 400 ms late; the ones behind it wait for it.
    return max(_on_time(k), _on_time(300) + 400) if k >= 300 else _on_time(k)


LOST = range(100, 143)               # 301 ms of packets


# -- release ----------------------------------------------------------------

def test_packets_are_released_at_their_pcr_time():
    p = TsPlayout(100)
    pkts = cbr(70)
    feed(p, objects(pkts), _on_time)
    anchor = BASE + 6 * MS           # the first PCR's arrival
    assert p.due() == anchor + 100 * MS
    assert p.pop(anchor + 100 * MS - 1) == b''
    assert p.pop(anchor + 100 * MS) == pkts[0]
    assert p.pop(anchor + 109 * MS) == b''.join(pkts[1:10])
    assert p.pop(anchor + 10 ** 6 * MS) == b''.join(pkts[10:])
    assert p.due() is None


@pytest.mark.parametrize('late', ['drop', 'emit'])
def test_late_and_lost_objects_make_exactly_the_expected_breaks(late):
    p = TsPlayout(100, late=late)
    feed(p, objects(cbr(3000)), _stalled, skip=LOST)
    s = p.summary()
    anchor = BASE + 6 * MS
    # Late: packets 2100.. due before the stall ends, at 2500 ms.
    assert {b: c['late'] for b, c in s['buffers'].items()} == {
        '100': 300, '200': 200, '300': 100, '500': 0, '1000': 0}
    # The loss: packet 699 (due 799 ms) to 1001 (due 1101 ms). The stall:
    # 2099 (due 2199 ms) to what follows at 2500 ms; at 200 ms 2299 to
    # 2500; at 300 ms or more under 200 ms.
    assert {b: (c['breaks'], c['break_ms'])
            for b, c in s['buffers'].items()} == {
        '100': (2, 603.0), '200': (2, 503.0), '300': (1, 302.0),
        '500': (1, 302.0), '1000': (1, 302.0)}
    play = s['playout']
    assert (play['late'], play['breaks'], play['break_ms']) == (300, 2, 603.0)
    assert play['break_list'] == [
        {'start_ns': anchor + 799 * MS, 'duration_ms': 302.0},
        {'start_ns': anchor + 2199 * MS, 'duration_ms': 301.0}]
    assert p.dropped == (300 if late == 'drop' else 0)
    assert s['objects'] == {'received': 386, 'lost': 43, 'dups': 0,
                            'groups': 1, 'groups_missing': 0}
    assert s['cc_errors'] == {str(PID): 1}
    released = []
    while p.due() is not None:
        released.append(p.pop(p.due()))
    assert len(b''.join(released)) // 188 == 3000 - 301 - p.dropped


def test_one_run_answers_every_buffer():
    rng = random.Random(7)
    jitter = [rng.expovariate(1 / 40) for _ in range(500)]
    objs = objects(cbr(3500))
    one = TsPlayout(None)
    feed(one, objs, lambda k: _on_time(k) + jitter[k], skip=range(200, 230))
    got = one.summary()['buffers']
    for ms in BUFFERS_MS:
        alone = TsPlayout(ms)
        feed(alone, objs, lambda k: _on_time(k) + jitter[k],
             skip=range(200, 230))
        play = alone.summary()['playout']
        assert got[str(ms)] == {k: play[k] for k in (
            'late', 'breaks', 'break_ms', 'rebuffers')}, ms
    assert got['100']['late'] > got['1000']['late']


def test_a_missing_object_is_placed_by_the_next_pcr():
    p = TsPlayout(100)
    pkts = cbr(80)
    objs = objects(pkts)
    feed(p, objs, _on_time, skip={3})   # packets 21-27 lost
    anchor = BASE + 6 * MS
    out = []
    while p.due() is not None:
        out.append((p.due() - anchor - 100 * MS) // MS)
        p.pop(p.due())
    assert out == [j for j in range(80) if not 21 <= j <= 27]


# -- PCR ------------------------------------------------------------------

@pytest.mark.parametrize('jump', [(500, 270_000_000, True),
                                  (500, -27_000_000 * 300, False)],
                         ids=['forward-flagged', 'backward'])
def test_pcr_discontinuity_is_rebased(jump):
    p = TsPlayout(100)
    feed(p, objects(cbr(1400, jump=jump)), _on_time)
    s = p.summary()
    assert s['pcr']['discontinuities'] == 1
    assert s['playout']['late'] == 0 and s['playout']['breaks'] == 0
    assert s['buffers']['100']['breaks'] == 0


def _held_then_lost(k):
    # Objects 300-400 arrive in a burst at 4 s, 1.2 s behind; 401-614
    # (1.5 s of media) never arrive; 615 on are on time again.
    return 4000 if 300 <= k <= 400 else _on_time(k)


def test_missing_media_after_a_catch_up_burst_is_lost_not_rebased():
    p = TsPlayout(300)
    objs = objects(cbr(7000))
    feed(p, objs[:615], _held_then_lost, skip=range(401, 615))
    stall = p.interval()
    assert stall['buffers']['1000']['late'] > 0
    feed(p, objs[615:], _on_time, start=615)
    after = p.interval()
    assert after['pcr']['discontinuities'] == 0
    assert {b: c['late'] for b, c in after['buffers'].items()} == {
        str(b): 0 for b in BUFFERS_MS}
    assert after['playout']['late'] == 0


def _late_from_300(k):
    # From object 300 on, every object arrives 1.5 s behind.
    return _on_time(k) + 1500 if k >= 300 else _on_time(k)


def test_lateness_without_end_rebuffers_each_buffer_once():
    p = TsPlayout(300)
    objs = objects(cbr(15_000))
    late = _late_from_300
    feed(p, objs[:2000], late)
    first = p.interval()
    assert {b: c['rebuffers'] for b, c in first['buffers'].items()} == {
        str(b): 1 for b in BUFFERS_MS}
    assert first['playout']['rebuffers'] == 1
    assert all(c['breaks'] >= 1 for c in first['buffers'].values())
    feed(p, objs[2000:], late, start=2000)
    rest = p.interval()
    assert {b: (c['late'], c['rebuffers']) for b, c in rest['buffers'].items()} == {
        str(b): (0, 0) for b in BUFFERS_MS}


def test_pcr_wrap_is_not_a_discontinuity():
    start = (1 << 33) * 300 - 27_000 * 500
    p = TsPlayout(100)
    feed(p, objects(cbr(1400, start=start)), _on_time)
    s = p.summary()
    assert s['pcr']['discontinuities'] == 0
    assert s['pcr']['interval_ms'] == {'mean': 10.0, 'max': 10.0}
    assert s['playout']['breaks'] == 0 and s['playout']['late'] == 0


def test_delay_and_cushion():
    p = TsPlayout(None)
    # Every object on time but one, 50 ms late.
    feed(p, objects(cbr(700)), lambda k: 7 * k + (50 if k == 40 else 0))
    s = p.summary()
    assert s['delay_ms']['p0'] == 0.0 and s['delay_ms']['p50'] == 0.1
    assert s['delay_ms']['p100'] == pytest.approx(50.1)
    assert s['cushion_ms'] == {'p999': pytest.approx(50.1),
                               'p100': pytest.approx(50.1)}
    assert s['pcr']['jitter_ms'] > 0


# -- CC -----------------------------------------------------------------

def test_cc_errors_per_pid():
    a, b = 0x101, 0x102
    pkts = []
    for j in range(40):
        if j != 17:                                    # one lost on a
            pkts.append(ts(a, b'\x01' * 184, cc=j & 15))
        pkts.append(ts(b, b'\x02' * 184, cc=j & 15))
        if j == 5:
            pkts.append(ts(b, b'\x02' * 184, cc=j & 15))  # a duplicate
        pkts.append(ts(b, b'', cc=j & 15, pcr=j * 27_000))  # no payload
        pkts.append(null())
    pkts.append(ts(a, b'\x01' * 182, cc=3, disc=True))  # flagged: no error
    pkts.append(ts(a, b'\x01' * 184, cc=9))              # an error
    p = TsPlayout(None, pcr_pid=b)
    for k, o in enumerate(objects(pkts)):
        p.push(o, BASE + k * MS, 0, k)
    s = p.summary()
    assert s['cc_errors'] == {str(a): 2}
    assert s['cc_errors_total'] == 2 and s['cc_dups'] == 1
    assert s['ts_packets'] == len(pkts)
    assert s['pcr']['pid'] == b and s['pcr']['count'] == 40


# -- objects, wall clocks, logs, schema ---------------------------------

def test_object_loss_groups_and_end_to_end_delay():
    p = TsPlayout(None, wall_offset_ns=5 * MS)
    pkts = objects(cbr(140))
    p.push(pkts[0], BASE, 0, 0, wall_us=(BASE - 20 * MS) // 1000)
    p.push(pkts[1], BASE + MS, 0, 1)
    p.push(pkts[2], BASE + 2 * MS, 0, 3)                 # one lost
    p.push(pkts[3], BASE + 3 * MS, 2, 1)                 # group 1, 2.0
    s = p.summary()
    assert s['objects'] == {'received': 4, 'lost': 2, 'dups': 0,
                            'groups': 2, 'groups_missing': 1}
    assert s['e2e_ms']['source'] == 'frindell'
    assert s['e2e_ms']['samples'] == 1
    assert s['e2e_ms']['p100'] == pytest.approx(25.1)

    q = TsPlayout(None, wall_offset_ns=0)
    q.push(pkts[0], BASE, 7, 0)
    q.timeline([[0, [7, 0], (BASE - 30 * MS) // MS], [40, [8, 0], 0]])
    q.timeline([[0, [7, 0], (BASE - 30 * MS) // MS]])    # repeated: once
    q.timeline([[40, [8, 0], (BASE - 10 * MS) // MS]])
    q.push(pkts[1], BASE + 5 * MS, 8, 0)
    e2e = q.summary()['e2e_ms']
    assert e2e['source'] == 'media-timeline' and e2e['samples'] == 2
    assert e2e['p100'] == pytest.approx(30.1)


def test_a_long_media_timeline_dates_every_group():
    # The publisher's window (300 s) outgrows the receiver's 256 records:
    # each update repeats it whole, and every new group still gets its
    # sample.
    q = TsPlayout(None, wall_offset_ns=0)
    pkt = objects(cbr(7))[0]
    recs = []
    for g in range(400):
        q.push(pkt, BASE + g * 1000 * MS, g, 0)
        recs = (recs + [[g * 1000, [g, 0], (BASE + g * 1000 * MS) // MS
                         - 20]])[-300:]
        q.timeline(recs)
    e2e = q.summary()['e2e_ms']
    assert e2e['samples'] == 400
    assert e2e['p50'] == pytest.approx(20, abs=0.5)


def test_totals_are_the_intervals_so_far():
    p = TsPlayout(300, wall_offset_ns=1)
    objs = objects(cbr(700))
    feed(p, objs[:50], _on_time)
    first = p.interval()
    assert p.totals()['ts_packets'] == first['ts_packets']
    feed(p, objs[50:], lambda k: _on_time(k + 50))
    assert p.totals()['ts_packets'] == first['ts_packets']
    assert p.summary()['ts_packets'] == 700


def test_arrival_log_has_a_line_per_pcr():
    log = io.StringIO()
    p = TsPlayout(200, arrival_log=log, wall_offset_ns=7)
    for k, o in enumerate(objects(cbr(100))):
        p.push(o, BASE + _on_time(k) * MS, 0, k, rx_ns=5_000 + k,
               src='fetch' if k % 3 == 0 else 'live')
    lines = [json.loads(ln) for ln in log.getvalue().splitlines()]
    assert len(lines) == 10
    anchor = BASE + 6 * MS + 7
    for k, rec in enumerate(lines):
        assert set(rec) == {'pcr', 'arrival_ns', 'release_ns', 'src',
                            'rx_ns'}
        assert rec['pcr'] == k * 10 * 27_000
        assert rec['release_ns'] == anchor + 200 * MS + k * 10 * MS
        assert rec['arrival_ns'] >= anchor
        obj = k * 10 // 7                   # the object its PCR rides
        assert rec['rx_ns'] == 5_000 + obj
        assert rec['src'] == ('fetch' if obj % 3 == 0 else 'live')
    log = io.StringIO()
    feed(TsPlayout(200, arrival_log=log), objects(cbr(20)), _on_time)
    rec = json.loads(log.getvalue().splitlines()[0])
    assert rec['src'] is None and rec['rx_ns'] is None


def _joined(p, age_ms, live_ms, start=0, at=BASE):
    """Push a join into `p`: `age_ms` of 1 packet/ms media fetched at
    `at`, then `live_ms` more, live, on time; the first live PCR is known
    beforehand. Returns each packet's release time after `at`, in ms."""
    objs = objects(cbr(age_ms + live_ms, start=start))
    raw = start + age_ms * 27_000
    p.live_pcr = lambda: (raw % ((1 << 33) * 300), at, PID)
    fetched = age_ms // 7
    for k, o in enumerate(objs):
        on = at + max(0, (k + 1) * 7 - 1 - age_ms) * MS
        p.push(o, on if k >= fetched else at, 3, k,
               src='live' if k >= fetched else 'fetch')
    return [(t - at) / MS for t, _ in p.queue]


@pytest.mark.parametrize('start', [0, (1 << 33) * 300 - 400 * 27_000],
                         ids=['', 'wrap'])
def test_a_join_catches_up_at_once_then_keeps_the_delay(start):
    p = TsPlayout(300)
    out = _joined(p, 840, 700, start=start)
    assert len(out) == 1540
    # Packet k is due k - 840 + 300 ms after the join; none waits longer,
    # and those due before it go out with it.
    for k, t in enumerate(out):
        assert t == pytest.approx(max(0, k - 540), abs=1), k
    assert (p.model.late, p.model.breaks, p.dropped) == (0, 0, 0)
    assert not any(m.late or m.breaks for m in p.models.values())


def test_a_join_within_the_delay_is_paced_throughout():
    out = _joined(TsPlayout(2000), 840, 700)
    for k, t in enumerate(out):
        assert t == pytest.approx(k - 840 + 2000, abs=1), k


def test_a_join_without_a_live_pcr_is_timed_from_its_first():
    p = TsPlayout(300)
    for k, o in enumerate(objects(cbr(70))):
        p.push(o, BASE, 3, k, src='fetch')
    assert (p.queue[0][0] - BASE) / MS == 300


def _behind(p, late_ms, pid=PID):
    """Push 2.1 s of live media into `p`, object k `late_ms(k)` behind the
    live edge `p` is given. Returns each release after the edge, in ms."""
    p.live_pcr = lambda: (0, BASE, pid)
    for k, o in enumerate(objects(cbr(2100))):
        p.push(o, BASE + (_on_time(k) + late_ms(k)) * MS, 3, k, src='live')
    return [(t - BASE) / MS for t, _ in p.queue]


def test_live_objects_late_in_the_join_go_out_at_once():
    """The delay behind live grows to 450 ms over the first 350, then
    shrinks to 0: nothing is dropped, and the set delay holds after it."""
    def late(k):
        at = 7 * k
        return 200 + at * 250 // 350 if at < 350 else max(
            0, 450 - (at - 350) * 4 // 5)
    p = TsPlayout(300)
    out = _behind(p, late)
    assert len(out) == 2100
    assert (p.model.late, p.model.breaks, p.dropped) == (0, 0, 0)
    for k, t in enumerate(out):
        o = k // 7
        assert t == pytest.approx(max(k + 300, _on_time(o) + late(o)), abs=1)
    assert max(t - k for k, t in enumerate(out)) > 440
    assert all(t - k == pytest.approx(300, abs=1)
               for k, t in enumerate(out) if k > 700)


def test_packets_before_the_first_pcr_are_part_of_the_join():
    p = TsPlayout(300)
    p.live_pcr = lambda: (40 * 27_000, BASE, PID)
    for k, o in enumerate(objects(cbr(700, every=40)[5:])):
        p.push(o, BASE + (7 * k + 400) * MS, 3, k, src='live')
    assert len(p.queue) == 695 and (p.model.late, p.dropped) == (0, 0)


def test_after_the_join_late_objects_are_dropped_again():
    p = TsPlayout(300)
    out = _behind(p, lambda k: 400 if k == 250 else 100)
    assert p.model.late == p.dropped == 7 and len(out) == 2093


def test_a_join_that_never_catches_up_ends():
    p = TsPlayout(300)
    p.live_pcr = lambda: (0, BASE, PID)
    for k, o in enumerate(objects(cbr(11_900))):
        p.push(o, BASE + (_on_time(k) + 500) * MS, 3, k, src='live')
    assert p.dropped == pytest.approx(1900, abs=10)


def test_another_program_s_pcr_is_no_clock():
    p = TsPlayout(300)
    out = _behind(p, lambda k: 200, pid=PID + 1)
    assert out[0] == pytest.approx(206 + 300, abs=1)


def test_a_late_repair_after_the_join_still_counts():
    p = TsPlayout(100)
    objs = objects(cbr(700))
    for k, o in enumerate(objs[:50]):
        p.push(o, BASE + _on_time(k) * MS, 3, k, src='live')
    p.push(objs[50], BASE + (_on_time(50) + 400) * MS, 3, 50, src='fetch')
    assert p.model.late == 7 and p.dropped == 7


def test_report_lines_match_the_schema():
    with open(SCHEMA) as fh:
        schema = json.load(fh)
    for buffer_ms in (None, 300):
        p = TsPlayout(buffer_ms, wall_offset_ns=1)
        objs = objects(cbr(3000))
        lines = []
        for k, o in enumerate(objs):
            if k in LOST:
                continue
            p.push(o, BASE + int(_stalled(k) * MS), 0, k,
                   wall_us=BASE // 1000)
            if k % 100 == 99:
                lines.append({'type': 'interval', 'track': 'program-1',
                              't0': 0, 't1': 1, **p.interval()})
        lines.append({'type': 'interval', 'track': 'program-1', 't0': 0,
                      't1': 1, **p.interval()})
        lines.append({'type': 'summary', 'track': 'program-1', 't0': 0,
                      't1': 1, **p.summary()})
        for line in lines:
            jsonschema.validate(json.loads(json.dumps(line)), schema)
        total = lines[-1]
        assert total['ts_packets'] == sum(x['ts_packets']
                                          for x in lines[:-1])
        assert total['buffers']['100']['late'] == sum(
            x['buffers']['100']['late'] for x in lines[:-1])
    empty = {'type': 'summary', 'track': 't', 't0': 0, 't1': 0,
             **TsPlayout(None).summary()}
    jsonschema.validate(empty, schema)


def test_wall_clock_is_read_per_object():
    """A wall clock that steps against the monotonic one moves only the
    objects after the step."""
    log = io.StringIO()
    p = TsPlayout(100, arrival_log=log)
    objs = objects(cbr(70))
    wall = BASE * 3
    for k, o in enumerate(objs):
        step = 20 * MS if k >= 5 else 0
        at = BASE + _on_time(k) * MS
        p.push(o, at, 0, k, wall_us=(wall + at - BASE - MS) // 1000,
               wall_ns=wall + at - BASE + step)
    e2e = p.summary()['e2e_ms']
    assert e2e['samples'] == 10
    assert (e2e['p50'], e2e['p100']) == (pytest.approx(1.1),
                                         pytest.approx(21.1))
    recs = [json.loads(ln) for ln in log.getvalue().splitlines()]
    assert recs[0]['arrival_ns'] == wall + 6 * MS
    # The last PCR, packet 60, is in object 8.
    assert recs[-1]['arrival_ns'] == wall + _on_time(8) * MS + 20 * MS
    assert recs[-1]['release_ns'] - recs[-1]['arrival_ns'] == (
        6 * MS + 100 * MS + 60 * MS - _on_time(8) * MS)



def test_the_pmt_names_the_pcr_pid():
    from aiomoqt.tests.test_msfts import pat, pmt
    other = 0x200
    head = pat() + pmt(((0x02, other),), pcr_pid=other)
    pkts = []
    for j in range(200):
        pcr = j * 27_000 if j % 10 == 0 else None
        pkts.append(ts(other, b'\x11' * (176 if pcr is not None else 184),
                       cc=j & 15, pcr=pcr))
        pkts.append(ts(PID, b'', cc=0, pcr=10 ** 12))   # a decoy PCR
    p = TsPlayout(100, pcr_pid=PID)          # the catalog said PID
    p.push(head, BASE, 0, 0)
    for k, o in enumerate(objects(pkts, 14), 1):
        p.push(o, BASE + int(_on_time(k) * MS), 0, k)
    s = p.summary()
    assert s['pcr']['pid'] == other and s['pcr']['count'] == 20
    assert s['pcr']['interval_ms'] == {'mean': 10.0, 'max': 10.0}


def test_a_switch_starts_the_next_track_clean():
    p = TsPlayout(300)
    a = objects(cbr(700))
    for k, o in enumerate(a):
        p.push(o, BASE + _on_time(k) * MS, 3, k)
    # The next track: groups from 0, its counters restarted mid-span.
    b = objects(cbr(700, start=700 * 27_000))
    p.switch()
    for k, o in enumerate(b[20:]):
        p.push(o, BASE + (_on_time(len(a)) + 140 + 7 * k) * MS, 0, k)
    s = p.summary()
    assert s['switches'] == 1
    assert s['cc_errors_total'] == 0
    assert s['objects']['lost'] == 0 and s['objects']['groups_missing'] == 0
    assert s['objects']['groups'] == 2
    assert s['playout']['late'] == 0
    assert s['pcr']['discontinuities'] == 0


def test_m2ts_packets_are_read_after_their_prefix_and_released_whole():
    pkts = cbr(3000)
    p188, p192 = TsPlayout(100), TsPlayout(100, packet_size=192)
    feed(p188, objects(pkts), _stalled, skip=LOST)
    feed(p192, [m2ts(o, k * 7000) for k, o in enumerate(objects(pkts))],
         _stalled, skip=LOST)
    out = []
    while p192.due() is not None:
        assert p192.due() == p188.due()
        out.append((p192.pop(p192.due()), p188.pop(p188.due())))
    assert all(len(a) == len(b) // 188 * 192 for a, b in out)
    assert all(a[4::192] == b'\x47' * (len(a) // 192) for a, _ in out)
    assert p188.due() is None
    assert p192.summary() == p188.summary()
    with pytest.raises(ValueError):
        TsPlayout(100, packet_size=204)


def test_initialization_data_names_the_pcr_pid_before_the_stream():
    from aiomoqt.tests.test_msfts import pat, pmt
    other = 0x200
    pkts = []
    for j in range(200):
        pcr = j * 27_000 if j % 10 == 0 else None
        pkts.append(ts(other, b'\x11' * (176 if pcr is not None else 184),
                       cc=j & 15, pcr=pcr))
        pkts.append(ts(PID, b'', cc=0, pcr=10 ** 12))   # a decoy PCR
    for size, wrap in ((188, bytes), (192, m2ts)):
        init = wrap(pat() + pmt(((0x02, other),), pcr_pid=other))
        p = TsPlayout(100, pcr_pid=PID, packet_size=size, init=init)
        for k, o in enumerate(objects(pkts, 14)):
            p.push(wrap(o), BASE + int(_on_time(k) * MS), 0, k)
        s = p.summary()
        assert s['pcr']['pid'] == other and s['pcr']['count'] == 20, size
        assert s['ts_packets'] == 400
    # Initialization data that is not whole packets is left unused.
    p = TsPlayout(100, pcr_pid=PID, init=b'\x47' * 100)
    assert p.pcr_pid == PID
