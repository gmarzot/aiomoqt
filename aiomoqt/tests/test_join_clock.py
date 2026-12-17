"""The rules of a join's playout clock (aiomoqt.media.tsplayout._Join), each
on its own: PCRs in ms, as (arrival, how far behind the clock), a 300 ms
buffer."""
import pytest

from aiomoqt.media.tsplayout import JOIN_MS, RESYNC_MS, _Join

MS = 1_000_000


def _run(pcrs, buffer=300):
    """Returns the clock's moves forward and its re-buffers, each as
    (arrival, ms), and when the join ended."""
    join, moves, back, clock = _Join(buffer * MS), [], [], 0
    for at, behind in pcrs:
        by = join.add(round(at * MS), round(behind * MS) - clock)
        clock += by
        if by < 0:
            moves.append((at, round(-by / MS)))
        elif by:
            back.append((at, round(by / MS)))
        if join.over:
            return moves, back, at
    return moves, back, None


def _steady(level, until=20_000, step=10, start=0):
    return [(t, level(t)) for t in range(start, until, step)]


def test_on_time_it_ends_after_its_shortest_time():
    moves, back, end = _run(_steady(lambda t: 0))
    assert moves == back == []
    assert JOIN_MS <= end < JOIN_MS + 300


def test_it_follows_live_as_that_catches_up():
    """First behind the edge by 400 ms, then 100 ms less each 300 ms."""
    moves, _back, end = _run(_steady(lambda t: -min(400, t / 3)))
    assert sum(g for _, g in moves) == pytest.approx(400, abs=5)
    # By the latest PCR of each window: never past live.
    moved = 0
    for at, gain in moves:
        moved += gain
        assert moved <= min(400, (at - 300) / 3) + 1
    assert 1200 + 3 * 300 <= end <= 1200 + 5 * 300


def test_one_late_pcr_holds_a_window():
    """All 100 ms sooner but for one in each 300 ms."""
    moves, _back, _end = _run(_steady(
        lambda t: 0 if t % 300 == 150 or t == 0 else -100))
    assert moves == []


@pytest.mark.parametrize('period', [360, 480])
def test_a_burst_does_not_move_it(period):
    """Bursts that take 100 ms to arrive and hold `period` ms of media; the
    buffer is shorter than a period."""
    pcrs = [(n * period + i * 10, i * 10 - i * period / 10)
            for n in range(20) for i in range(10)]
    moves, back, _end = _run(pcrs)
    assert moves == back == []


def test_a_gain_below_a_twentieth_does_not_prolong_it():
    moves, _back, end = _run(_steady(lambda t: -t / 100))
    assert moves and end < JOIN_MS + 300


@pytest.mark.parametrize('rise', [100, 400, 1000, 3000])
@pytest.mark.parametrize('peak', [500, 1000])
def test_while_live_falls_behind_it_waits(rise, peak):
    """Later by `peak` ms over `rise` ms, then in time again at once."""
    moves, back, end = _run(_steady(
        lambda t: peak * t / rise if t < rise else 0))
    assert moves == back == [] and end >= max(JOIN_MS, rise)


@pytest.mark.parametrize('fall, longer', [(40, True), (4, False)])
def test_catching_up_prolongs_it(fall, longer):
    """1000 ms late from 1 s on, less by `fall` ms a window: while that is a
    real gain, it waits."""
    moves, back, end = _run(_steady(
        lambda t: 0 if t < 1000 else max(0, 1000 - (t - 1000) * fall / 300)))
    if longer:
        assert moves == back == [] and end >= 6000
    else:
        assert len(back) == 1 and back[0][1] > 900


def test_catching_up_again_after_a_move_prolongs_it():
    """Late by 1000 ms, then sooner than at first by 100, then late by 900
    and less by 40 ms a window."""
    def behind(t):
        if t < 600:
            return 1000
        return -100 if t < 1200 else max(-100, 900 - (t - 1200) * 40 / 300)
    moves, back, end = _run([(0, 0)] + _steady(behind, start=10))
    assert sum(g for _, g in moves) == 100
    assert back == [] and end > 6000


@pytest.mark.parametrize('late, rebuffer', [(250, 0), (299, 0), (400, 400)])
def test_it_rebuffers_only_if_all_came_later_than_the_buffer(late, rebuffer):
    moves, back, end = _run(_steady(lambda t: late if t >= 1000 else 0))
    assert moves == [] and sum(ms for _, ms in back) == rebuffer
    assert end < 1000 + 5 * 300 + 10 + (JOIN_MS + 300 if rebuffer else 0)


@pytest.mark.parametrize('after', [0, 300, 900])
@pytest.mark.parametrize('rate', [0.2, 1, 100])
def test_live_that_catches_up_after_a_rebuffer_is_followed(after, rate):
    """500 ms late, the same for 2 s and `after`, then less: the clock is
    back where it was."""
    moves, back, end = _run(_steady(lambda t: 0 if t < 600 else max(
        0, 500 - max(0, t - 2600 - after) * rate)))
    assert [ms for _, ms in back] == [500]
    assert sum(ms for _, ms in moves) == pytest.approx(500, abs=20)
    assert end <= RESYNC_MS


def test_it_waits_while_live_falls_behind_again_after_a_rebuffer():
    """500 ms late for good, then 600 more over 3 s, then in time."""
    _moves, back, _end = _run(_steady(lambda t: 0 if t < 600 else (
        500 + max(0, min(600, (t - 2700) / 5)) if t < 6000 else 0)))
    assert [ms for _, ms in back] == [500]


def test_it_rebuffers_by_the_soonest_of_the_last_three():
    """Windows 400, 395, 405 ms late in turn."""
    _moves, back, _end = _run(_steady(
        lambda t: 0 if t < 900 else (400, 395, 405)[t // 300 % 3]))
    assert [ms for _, ms in back] == [395]


def test_one_window_in_time_is_enough_not_to():
    _moves, back, _end = _run(_steady(
        lambda t: 0 if t < 900 else (310, 298, 312)[t // 300 % 3]))
    assert back == []


@pytest.mark.parametrize('jump', range(1900, 2400, 35))
def test_a_jump_as_it_would_end_keeps_it_open(jump):
    """It ends before the jump, or sees it through."""
    _moves, back, end = _run(_steady(lambda t: 500 if t >= jump else 0))
    if end < jump:
        assert back == []
    else:
        assert [ms for _, ms in back] == [500] and end >= jump + 3 * 300


def test_a_long_pause_fits_in_its_longest_time():
    """Nothing for 3 s, then all 3 s later."""
    _moves, back, end = _run(_steady(lambda t: 0, until=1000) + _steady(
        lambda t: 3000, start=4000))
    assert [ms for _, ms in back] == [3000] and end <= RESYNC_MS


def test_the_longest_time_ends_it_without_a_move():
    """Later and later by 200 ms a window."""
    moves, back, end = _run(_steady(lambda t: t * 2 / 3))
    assert moves == back == [] and end == RESYNC_MS
