"""TrackStats figures on generated object sequences: every view matches
the figures pinned in vectors/track_stats/figures.json, and snapshots
match without tables, as the load tools' viewers keep them."""
import json
import random
from pathlib import Path

import pytest

from aiomoqt.messages.data import ObjectDatagram, ObjectHeader
from aiomoqt.types import ObjectStatus
from aiomoqt.utils import stats as st
from aiomoqt.utils import workers
from aiomoqt.utils.stats import TrackStats
from aiomoqt.utils.timing import LOC_TIMESTAMP

FIGURES = Path(__file__).parent / "vectors" / "track_stats" / "figures.json"
FPS = 30
SNAP_EVERY = 60         # objects: one snapshot each 2 s of media
ROW_EVERY = 150         # objects: one table row each 5 s
BASE_US = 1_700_000_000_000_000

# The constructors the figures were pinned with, by tool.
CONFIGS = {
    "adaptive_bench": dict(group_loss=True),
    "load_sim": dict(),
    "sub_bench": dict(windowed=False, group_loss=True),
}


def _sequence(kind, seed=7):
    """[(msg, size, recv_us, group_id, subgroup_id)] as the library hands
    them to on_object, with loss, reorder, duplicates, skipped groups,
    status markers, objects without a timestamp and latencies out of
    range or below zero. Only Random.random(), stable across Pythons."""
    rng = random.Random(seed).random
    out = []
    t = BASE_US
    groups, gop, stride = {"video": (40, 30, 1), "striped": (20, 32, 4),
                           "datagram": (40, 15, 1)}[kind]
    for g in range(groups):
        if g > 2 and rng() < 0.05:
            t += gop * 33_333
            continue
        for o in range(gop):
            t += 33_333
            r = rng()
            if r < 0.02:
                continue
            exts = None if r > 0.98 else {LOC_TIMESTAMP: t}
            lat = 20_000 + int(rng() * 30_000)
            if r < 0.025:
                lat = -int(rng() * 3_000_000)   # outside the sanity window
            elif r < 0.03:
                lat = -int(rng() * 4_000)       # negative: a clock offset
            size = 1000 + int(rng() * 3000)
            if kind == "datagram":
                item = (ObjectDatagram(track_alias=1, group_id=g, object_id=o,
                                       extensions=exts), size, t + lat, g, None)
            else:
                item = (ObjectHeader(object_id=o, extensions=exts), size,
                        t + lat, g, o % stride)
            if out and rng() < 0.03:
                out.insert(len(out) - 1, item)
            else:
                out.append(item)
            if rng() < 0.01:
                out.append(item)
        if kind != "datagram":
            out.append((ObjectHeader(object_id=gop,
                                     status=ObjectStatus.END_OF_GROUP),
                        0, t + 20_000, g, 0))
    return out


def figures(stats_cls, kind, kw, clock):
    """Every view of one stats object fed one sequence on a fake clock:
    snapshots each SNAP_EVERY objects, a table row each ROW_EVERY and the
    summary (none without tables)."""
    s = stats_cls(**kw)
    tables = kw.get("tables", True)
    snaps, rows = [], []
    for i, item in enumerate(_sequence(kind)):
        clock[0] += 1 / FPS
        s.on_object(*item)
        if i % SNAP_EVERY == SNAP_EVERY - 1:
            snaps.append(s.snapshot())
        if tables and i % ROW_EVERY == ROW_EVERY - 1:
            rows.append(s.interval_row(clock[0]))
    clock[0] += 1
    return {"snapshots": snaps, "rows": rows,
            "summary": s.summary() if tables else None}


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(st.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(st, "_clock_warned", True)
    return now


def _recorded():
    return json.loads(FIGURES.read_text())


def _json(value):
    """As the recording stored it: tuples as lists, keys as strings."""
    return json.loads(json.dumps(value))


def _pinned(got, want):
    """got's figures that the recording has; a figure added since is not
    compared."""
    if isinstance(want, dict) and isinstance(got, dict):
        return {k: got.get(k, "missing") for k in want}
    return got


@pytest.mark.parametrize("kind", ["video", "striped", "datagram"])
@pytest.mark.parametrize("tool", list(CONFIGS))
def test_every_view_reports_the_recorded_figures(tool, kind, clock):
    want = _recorded()[tool][kind]
    got = _json(figures(TrackStats, kind, CONFIGS[tool], clock))
    for view in ("snapshots", "rows"):
        assert len(got[view]) == len(want[view])
        for i, (g, w) in enumerate(zip(got[view], want[view])):
            assert _pinned(g, w) == w, f"{view}[{i}]"
    assert _pinned(got["summary"], want["summary"]) == want["summary"]


@pytest.mark.parametrize("kind", ["video", "striped", "datagram"])
@pytest.mark.parametrize("tool", ["adaptive_bench", "load_sim"])
def test_snapshots_without_tables_report_the_recorded_figures(tool, kind,
                                                              clock):
    want = _recorded()[tool][kind]["snapshots"]
    got = _json(figures(TrackStats, kind, dict(CONFIGS[tool], tables=False),
                        clock)["snapshots"])
    assert [_pinned(g, w) for g, w in zip(got, want)] == want
    assert len(got) == len(want)


def test_status_markers_count_in_no_figure(clock):
    data = [i for i in _sequence("video") if i[0].status == ObjectStatus.NORMAL]
    s = TrackStats(group_loss=True, tables=False)
    for item in data:
        s.on_object(*item)
    t = TrackStats(group_loss=True, tables=False)
    for item in _sequence("video"):
        t.on_object(*item)
    assert t.snapshot() | {"t": 0, "dt": 0} == s.snapshot() | {"t": 0, "dt": 0}


def test_load_tool_viewers_keep_snapshots_only():
    audio = ('audio', 341, 46.875, False)
    one = workers.new_viewer_stats({'trackname': 'video'})
    two = workers.new_viewer_stats({'trackname': 'video', 'side_tracks': [audio]})
    assert not one.tables and not any(t.tables for t in two.tracks.values())
    assert workers._stats_options({'lat_min_us': -5}) == {'tables': False,
                                                          'lat_min_us': -5}
