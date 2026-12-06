"""ObjectMerge: one copy of each Location from several feeds, and none
skipped when a feed joins partway into a subgroup."""
import random

import pytest

from aiomoqt.utils.object_merge import (MIN_LOSS_SPAN_S, ArrivalClock,
                                        ObjectMerge)

A, B = "a", "b"


def _carried_by(first=A, groups=(0,)):
    """A merge `first` has fed alone, objects 0-3 of each of `groups`."""
    m = ObjectMerge()
    for g in groups:
        for o in range(4):
            assert m.take(first, g, 0, o)
    return m


def _live(*feeds):
    return lambda f: f in feeds


def test_a_single_feed_is_only_recorded():
    m = _carried_by(groups=range(3))
    assert not m.multi and m.copies == 0 and not m.feeds
    assert m._subgroups[(2, 0)][0] == 3
    assert m.take(A, 2, 0, 1)
    assert m.end(A, 2, 0, False, _live())


def test_the_first_copy_wins():
    m = _carried_by(groups=(5,))
    m.add(B)
    assert not m.take(B, 5, 0, 3)
    assert m.take(B, 6, 0, 0) and m.take(B, 6, 0, 1)
    assert not m.take(A, 6, 0, 0) and not m.take(A, 6, 0, 1)
    assert m.take(A, 6, 0, 2)
    assert not m.take(B, 6, 0, 2)
    assert (m.feeds[A].won, m.feeds[A].copies) == (1, 2)
    assert (m.feeds[B].won, m.feeds[B].copies) == (2, 2)
    assert m.copies == 4


def test_a_feed_joining_ahead_mid_subgroup_is_ignored_for_it():
    m = ObjectMerge()
    for o in range(4):
        assert m.take(A, 5, 0, o)
    m.add(B)
    # B starts at 6: taking it would leave 4 and 5 to no one.
    assert not m.take(B, 5, 0, 6)
    assert [o for o in range(4, 9) if m.take(A, 5, 0, o)] == [4, 5, 6, 7, 8]
    assert not m.take(B, 5, 0, 9)
    assert not m.end(B, 5, 0, True, _live(A, B))
    assert m.take(A, 5, 0, 9)
    assert m.end(A, 5, 0, True, _live(A, B))
    # Its next subgroup it opens.
    assert m.take(B, 6, 0, 0)


def test_a_feed_joining_behind_mid_subgroup_carries_it():
    m = ObjectMerge()
    for o in range(4):
        assert m.take(A, 5, 0, o)
    m.add(B)
    assert not m.take(B, 5, 0, 1)
    assert not m.take(B, 5, 0, 3)
    # A stalls; B overtakes with the next object due.
    assert m.take(B, 5, 0, 4)
    assert not m.take(A, 5, 0, 4)


def test_a_joining_feed_opens_no_subgroup_partway_into_its_first_group():
    m = _carried_by(groups=(5,))
    m.add(B)
    # Group 6 may have started before B joined.
    assert not m.take(B, 6, 0, 2)
    assert [o for o in range(4) if m.take(A, 6, 0, o)] == [0, 1, 2, 3]
    assert not m.take(B, 6, 0, 3)
    # From its next group it is settled.
    assert m.take(B, 7, 0, 2)


def test_a_joining_feed_opens_at_object_zero():
    m = _carried_by(groups=(5,))
    m.add(B)
    assert m.take(B, 6, 0, 0)
    assert not m.take(A, 6, 0, 0)


def test_a_joining_feed_alone_opens_where_it_starts():
    m = _carried_by(groups=(5,))
    m.add(B)
    assert not m.take(B, 6, 0, 2)
    # A goes before it opened group 6: B is all there is.
    assert m.drop(A) == [(5, 0)]
    assert m.take(B, 6, 0, 3)
    assert not m.take(B, 6, 0, 3)


def test_a_reset_ends_a_subgroup_once_no_live_feed_carries_it():
    m = _carried_by(groups=(5,))
    m.add(B)
    assert not m.take(B, 5, 0, 2)
    assert not m.end(A, 5, 0, False, _live(A, B))
    assert m.take(B, 5, 0, 4)
    assert m.end(B, 5, 0, False, _live(A, B))
    assert (5, 0) in m.reset
    assert not m.take(A, 5, 0, 5)


def test_a_fin_ends_it_once():
    m = _carried_by(groups=(5,))
    m.add(B)
    assert not m.take(B, 5, 0, 3)
    assert m.end(B, 5, 0, True, _live(A, B))
    m.ended = {(5, 0)}
    assert not m.end(A, 5, 0, True, _live(A, B))
    assert not m.take(A, 5, 0, 4)


def test_drop_resets_what_only_that_feed_carried():
    m = _carried_by(groups=(5,))
    m.add(B)
    assert not m.take(B, 5, 0, 7)
    assert m.take(B, 6, 0, 0)
    assert not m.take(A, 6, 0, 0)
    assert m.drop(A) == [(5, 0)]
    assert m.reset == {(5, 0)} and A not in m.feeds
    assert not m.take(B, 5, 0, 8)
    assert m.drop(B) == [(6, 0)]


def test_a_handover_keeps_open_subgroups_for_the_next_object():
    """A feed taking over a lost one's open subgroup carries it from the
    next object due; one left unrepaired is reset once."""
    m = _carried_by(groups=(5, 6))
    assert m.end(A, 5, 0, True, lambda f: True)
    m.ended = {(5, 0)}
    assert m.carried(A) == [((6, 0), 3)]
    m.add(B)
    assert m.drop(A, keep={(6, 0)}) == []
    assert not m.take(B, 6, 0, 3)
    assert m.take(B, 6, 0, 4)
    m.adopt(B, (6, 0))
    assert m.end(B, 6, 0, True, lambda f: True)
    assert m.take(B, 7, 0, 0)
    assert m.abandon((7, 0)) and not m.abandon((7, 0))
    assert not m.take(B, 7, 0, 1)


def test_arrival_clock_span():
    c = ArrivalClock()
    assert c.span(2.0) == 2.0 and c.span(0.1) == MIN_LOSS_SPAN_S
    for g in range(3):
        for o in range(10):
            c.note(g * 1.0 + o * 0.1, o == 0)
    assert c.group_s == pytest.approx(1.0)
    assert c.span(9.0) == pytest.approx(1.0)
    c.note(2.0 + 0.9 + 0.5, False)
    assert c.span(9.0) == pytest.approx(2.0)


def test_datagrams_are_deduplicated_exactly():
    m = ObjectMerge()
    assert m.take_datagram(A, 1, 0) and m.take_datagram(A, 1, 0)
    m.add(B)
    assert not m.take_datagram(B, 1, 0)
    assert m.take_datagram(B, 1, 1)
    assert not m.take_datagram(A, 1, 1)
    assert (m.feeds[B].won, m.feeds[A].copies) == (1, 1)


def test_lag_is_sampled_at_object_zero():
    m = _carried_by(groups=(5,))
    m.add(B)
    for g in range(6, 14):
        assert not m.head(A, g, 10, g, True)
        assert not m.head(B, g, 10, g + 0.04, False)
    assert m.feeds[A].lag_s == 0.0
    assert m.feeds[B].lag_s == pytest.approx(0.04)
    assert not m.head(B, 99, 10, 0.0, False)


def test_a_differing_copy_counts_each_and_reports_the_first():
    m = _carried_by(groups=(5,))
    m.add(B)
    m.head(A, 6, 10, 0.0, True)
    m.head(A, 7, 10, 0.0, True)
    assert m.head(B, 6, 11, 0.0, False)
    assert not m.head(B, 7, 12, 0.0, False)
    assert m.changed == 2 and m.feeds[B].differed == 2


def test_prune_forgets_old_groups():
    m = _carried_by(groups=range(10))
    m.add(B)
    m.take_datagram(B, 9, 0)
    m.head(A, 9, 1, 0.0, True)
    m.prune(9)
    m.floor = 9
    assert {k[0] for k in m._subgroups} == {9}
    assert not m.take(B, 8, 0, 0)


def test_a_restart_is_any_group_below_the_floor():
    # A sparse track's cache holds groups far below the floor: base stays
    # low while every copy below the floor is dropped.
    m = _carried_by(groups=range(100))
    m.add(B)
    m.base, m.floor = 0, 69
    assert not m.restarted(B, 8)
    m.drop(A)
    assert m.restarted(B, 8) and m.restarted(B, 68)
    assert not m.restarted(B, 69) and not m.restarted(A, 8)


def _restarting(m, feed, groups, objects=10, period=0.5, t0=0.0,
                others=()):
    """`feed` sends `objects` per group spread over `period` from `t0`,
    below the floor, each of `others` an object after each of them; the
    first time and result silent_others() returned something, else
    (None, None)."""
    for g in range(groups):
        for o in range(objects):
            now = t0 + g * period + o * period / objects
            m.take(feed, g, 0, o)
            for f in others:
                m.take(f, 500 + g, 0, o)
            gone = m.silent_others(feed, o == 0, now)
            if gone is not None:
                return now, gone
    return None, None


def test_feeds_silent_past_a_group_are_passed_over():
    m = _carried_by(groups=range(100, 200))
    m.add(B)
    m.floor = 169
    at, gone = _restarting(m, B, groups=4)
    assert gone == [A]
    assert at == pytest.approx(0.5, abs=0.06)


def test_a_feed_still_sending_is_not_passed_over():
    m = _carried_by(groups=range(100, 200))
    m.add(B)
    m.floor = 169
    assert _restarting(m, B, groups=6, others=(A,)) == (None, None)


def test_a_sparse_feed_waits_its_span():
    # One object per group: the span is four of its gaps.
    m = _carried_by(groups=range(100, 200))
    m.add(B)
    m.floor = 169
    at, gone = _restarting(m, B, groups=8, objects=1, period=1.0)
    assert gone == [A] and at == pytest.approx(5.0)


def test_a_gap_of_the_restarting_feed_starts_silence_over():
    m = _carried_by(groups=range(100, 200))
    m.add(B)
    m.floor = 169
    assert _restarting(m, B, groups=3, others=(A,)) == (None, None)
    # Both quiet for 30 s; B resumes alone.
    at, gone = _restarting(m, B, groups=4, t0=30.0)
    assert gone == [A] and at == pytest.approx(30.5, abs=0.06)
    m.drop(A)
    assert not m._quiet[B][1]


@pytest.mark.parametrize("seed", range(40))
def test_no_object_is_skipped_or_repeated(seed):
    # The same track from a feed that never stops and from feeds ahead of
    # it that join partway into groups, go silent and leave once the feed
    # behind has caught up: what is taken is every object once, in order
    # on each subgroup.
    rnd = random.Random(seed)
    groups, per = 12, 6
    lag = rnd.uniform(0.5, 4.0)
    events = []

    def stream(feed, lo, hi, late):
        for n in range(lo, hi):
            g, o = divmod(n, per)
            events.append((n + late + rnd.uniform(0, 0.4), 0, feed, g, o))
            if o == per - 1:
                events.append((n + late + 0.5, 1, feed, g, None))

    stream(A, 0, groups * per, lag)
    joins = sorted(rnd.sample(range(per, groups * per - per), 4))
    for j, (lo, hi) in enumerate(zip(joins[::2], joins[1::2])):
        feed = (B, j)
        events.append((lo - 0.01, -1, feed, None, None))
        stream(feed, lo, hi, 0.0)
        events.append((hi + lag + 1 + rnd.uniform(0, per), 2, feed, None,
                       None))
    m = ObjectMerge()
    ended = m.ended = set()
    live = {A}
    taken = {}
    for _t, kind, feed, g, o in sorted(events, key=lambda e: e[:2]):
        if kind == -1:
            m.add(feed)
            live.add(feed)
        elif kind == 2:
            live.discard(feed)
            assert m.drop(feed) == []
        elif kind == 1:
            if m.end(feed, g, 0, True, live.__contains__):
                ended.add((g, 0))
        elif m.take(feed, g, 0, o):
            taken.setdefault(g, []).append(o)
    assert taken == {g: list(range(per)) for g in range(groups)}, taken
    assert ended == {(g, 0) for g in range(groups)}
