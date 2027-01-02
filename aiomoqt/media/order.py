"""Receiver-side reorder and deadline for a media track's objects, the
way SRT's TSBPD does it: objects go out in Group ID and Object ID order,
and the order gives up on a gap once an object held behind it is due.

Without a budget an object's deadline is HOLD_S after the order last
made progress. With one (a subscription's delivery timeout), each object
is due its media time on the receiver's clock (MediaClock, or a
packaging's own playout clock) plus the budget; an object with no usable
media time is due its arrival plus the budget.
"""
from __future__ import annotations

import bisect
import heapq
from typing import Any, Dict, List, Optional, Set, Tuple

# Longest a later group waits on the open one without a budget: long
# enough for a group tail retransmitted at a few hundred ms RTT. Its
# stream end releases it.
HOLD_S = 0.5
# For `lost_late`: the newest groups with objects passed over, and the
# runs of them kept per group.
LOST_GROUPS = 64
LOST_RUNS = 64
_INF = float('inf')


class MediaOrder:
    """Objects released in Group ID and Object ID order (MOQT §2.1),
    each as soon as that order allows.

    The first object pushed, or start_at(), sets the start. Objects of
    a later group wait while the current group is open; end_group() (its
    stream ended, or an End of Group) releases them, and so does
    timeout() once one held is past its deadline, skipping what is
    missing (`skipped`) up to every object then due, in one step. Groups
    passed to wait() are being repaired: the order stops at each until
    its end_group() or that same deadline.

    Without `budget_s` the deadline is `hold_s` after the last progress;
    a repaired object (push() with `fetched`) is never progress. With
    it, each object pushed is due its `media_at` (receiver clock, s), or
    its arrival when None, plus `budget_s`, and an object before the
    start is not late but `early`. An object behind what was released is
    dropped (`late`; `late_fetched` for a repaired one). Items are
    opaque; None stands for a rejected object.

    `skipped_objects` counts the objects timeout() and cut() pass over;
    `lost_late` those of them that arrive later, once each. The tail of
    a group left before its end is of unknown length: `short_groups`
    counts those groups.

    A group may hold several subgroups, each starting at an object
    pushed with `start`. cut() marks the rest of one as lost. With a
    budget that changes nothing: subgroups between it and the next one
    held may only be delayed, and the deadline decides. Without one the
    order goes on at the next subgroup start held, or, once nothing more
    of this group is held, at the next group's first object or subgroup
    start held."""

    def __init__(self, hold_s: float = HOLD_S,
                 budget_s: Optional[float] = None):
        self.hold_s = hold_s
        self.budget_s = budget_s or None
        self._started = False
        self._start: Tuple[int, int] = (0, 0)
        self._group = 0
        self._next = 0
        self._done = False
        self._held: Dict[int, Dict[int, Any]] = {}
        self._ended: Set[int] = set()
        self._since: Optional[float] = None
        self._waiting: Set[int] = set()
        # Held objects that came from a repair.
        self._fetched: Set[Tuple[int, int]] = set()
        # (group, object) of subgroup starts held, and of cut() points.
        self._starts: Set[Tuple[int, int]] = set()
        self._cuts: Set[Tuple[int, int]] = set()
        # With a budget: each held object's deadline, and a heap of them
        # whose stale entries are dropped as they surface.
        self._due: Dict[Tuple[int, int], float] = {}
        self._dues: List[Tuple[float, int, int]] = []
        self._last_due: Optional[float] = None
        self.late = 0
        self.late_fetched = 0
        self.early = 0
        self.skipped = 0
        self.skipped_objects = 0
        self.lost_late = 0
        self.short_groups = 0
        # group -> [(first, end)], sorted, of the objects first to end - 1
        # passed over; groups in the order passed.
        self._lost: Dict[int, List[Tuple[int, int]]] = {}

    @property
    def span(self) -> float:
        """How long an object may wait: the budget, else the hold."""
        return self.budget_s or self.hold_s

    @property
    def deadline(self) -> Optional[float]:
        """When timeout() gives up waiting; None when nothing waits."""
        if self.budget_s is None:
            return None if self._since is None else self._since + self.hold_s
        dues, due = self._dues, self._due
        while dues and due.get(dues[0][1:]) != dues[0][0]:
            heapq.heappop(dues)
        return dues[0][0] if dues else None

    @property
    def held(self) -> int:
        return sum(len(h) for h in self._held.values())

    @property
    def started(self) -> bool:
        """An object was pushed, or start_at() called."""
        return self._started

    def skip_to(self, group: int, obj: int, now: float) -> List[tuple]:
        """Stop waiting for what is missing before Location {group,
        obj}: what is held before it goes out, and the order goes on from
        there. Nothing changes once the order has passed it."""
        out: List[tuple] = []
        if not self._started or (group, obj) <= (self._group, self._next):
            return out
        held, due, fetched = self._held, self._due, self._fetched
        for g in sorted(k for k in held if k <= group):
            h = held[g]
            for o in sorted(k for k in h if (g, k) < (group, obj)):
                out.append((g, o, h.pop(o)))
                due.pop((g, o), None)
                fetched.discard((g, o))
            if not h:
                del held[g]
        if group != self._group:
            self._group, self._done = group, False
        self._next = obj
        self._settle(now, out, False)
        return out

    def ended(self, group: int) -> bool:
        """Group `group` is known to deliver nothing more."""
        return (group in self._ended or self._started
                and (group < self._group
                     or group == self._group and self._done))

    def start_at(self, group: int, obj: int) -> None:
        """Start over at Location {group, obj}, nothing held."""
        self.drain()
        self._ended.clear()
        self._waiting.clear()
        self._lost.clear()
        self._begin(group, obj)

    def _begin(self, group: int, obj: int) -> None:
        self._started = True
        self._start = (group, obj)
        self._group, self._next, self._done = group, obj, False

    def note(self, now: float, media_at: Optional[float] = None) -> None:
        """An object that went by the order: with a budget, the latest
        deadline left() falls back to."""
        if self.budget_s is not None:
            self._last_due = (now if media_at is None
                              else media_at) + self.budget_s

    def in_order(self, group: int, obj: int) -> bool:
        """push() would release this object at once."""
        return (not self._started
                or (group == self._group and obj == self._next)
                or (self._done and obj == 0 and group > self._group
                    and not any(g < group for g in self._held)
                    and not any(w < group for w in self._waiting)))

    def push(self, group: int, obj: int, item, now: float,
             fetched: bool = False, media_at: Optional[float] = None,
             start: bool = False) -> List[tuple]:
        """(group, object, item) of each object this one releases;
        `start` when it opens a subgroup other than the group's first."""
        out: List[tuple] = []
        if not self._started:
            self._begin(group, obj)
        budget = self.budget_s
        due = 0.0
        if budget is not None:
            due = (now if media_at is None else media_at) + budget
            if not fetched:
                self._last_due = due
        cur = self._group
        if group < cur or (group == cur and obj < self._next):
            if self._lost:
                self._arrived_late(group, obj)
            if budget is not None and (group, obj) < self._start:
                self.early += 1
            elif fetched:
                self.late_fetched += 1
            else:
                self.late += 1
            return out
        if group == cur and obj == self._next:
            out.append((group, obj, item))
            self._next += 1
        elif (self._done and obj == 0 and group > cur
              and not any(g < group for g in self._held)
              and not any(w < group for w in self._waiting)):
            self._group, self._next, self._done = group, 1, False
            out.append((group, obj, item))
        else:
            self._held.setdefault(group, {})[obj] = item
            if fetched:
                self._fetched.add((group, obj))
            if start:
                self._starts.add((group, obj))
            if budget is not None:
                self._due[(group, obj)] = due
                heapq.heappush(self._dues, (due, group, obj))
        self._settle(now, out, bool(out) and not fetched)
        return out

    def cut(self, group: int, first: int, now: float) -> List[tuple]:
        """Objects of `group` from `first` to the next subgroup start
        will not come."""
        out: List[tuple] = []
        if (self.budget_s is None and self._started
                and (group, first) >= (self._group, self._next)):
            self._cuts.add((group, first))
            self._settle(now, out, False)
        return out

    def wait(self, groups) -> None:
        """Objects of `groups` are still to come, from a repair."""
        self._waiting.update(g for g in groups
                             if not self._started or g >= self._group)

    def reopen(self, group: int) -> None:
        """Group `group` was ended too soon: it goes on."""
        self._ended.discard(group)
        if self._started and group == self._group:
            self._done = False

    def passed(self, group: int, obj: int) -> bool:
        """The order has released past Location {group, obj}."""
        return self._started and (group, obj) < (self._group, self._next)

    def left(self, group: int, obj: int, now: float) -> float:
        """Seconds before the order passes Location {group, obj}: 0 once
        it has. Without a budget, what is left of the hold while objects
        are held, else a whole hold. With one, until the first deadline
        of an object held past it, else the latest arrival's deadline."""
        if self.passed(group, obj):
            return 0.0
        if self.budget_s is None:
            due = self.deadline
            return self.hold_s if due is None else max(0.0, due - now)
        at = (group, obj)
        dues = [d for k, d in self._due.items() if k > at]
        due = min(dues) if dues else self._last_due
        return self.budget_s if due is None else max(0.0, due - now)

    def end_group(self, group: int, now: float,
                  short: bool = False) -> List[tuple]:
        """Group `group` delivers nothing more; `short` when it was cut
        before its end."""
        out: List[tuple] = []
        self._waiting.discard(group)
        if not self._started or group < self._group:
            return out
        self.short_groups += short
        if group == self._group:
            self._done = True
        else:
            self._ended.add(group)
        self._settle(now, out, False)
        return out

    def timeout(self, now: float) -> List[tuple]:
        """Past the deadline, skip to the next object held; with a
        budget, on past every gap before an object then due."""
        out: List[tuple] = []
        while self._held:
            due = self.deadline
            if due is None or now < due:
                break
            g = min(self._held)
            self._jump(g, min(self._held[g]))
            self.skipped += 1
            self._since = None
            self._settle(now, out, False)
            if self.budget_s is None:
                break
        return out

    def _jump(self, group: int, obj: int) -> None:
        """Go on at Location {group, obj}, counting what is passed over."""
        first = self._next if group == self._group else 0
        if obj > first:
            runs = self._lost.get(group)
            if runs is None:
                runs = self._lost[group] = []
                if len(self._lost) > LOST_GROUPS:
                    del self._lost[next(iter(self._lost))]
            runs.append((first, obj))
            if len(runs) > LOST_RUNS:
                del runs[0]
        if group == self._group:
            self.skipped_objects += obj - self._next
            self._next = obj
            return
        self.skipped_objects += obj
        self.short_groups += not self._done
        self._group, self._next, self._done = group, obj, False

    def _arrived_late(self, group: int, obj: int) -> None:
        """Count an object passed over that arrives now, once."""
        runs = self._lost.get(group)
        if runs is None:
            return
        i = bisect.bisect_right(runs, (obj, _INF)) - 1
        if i < 0 or obj >= runs[i][1]:
            return
        first, end = runs[i]
        if first == obj:
            if end == obj + 1:
                del runs[i]
                if not runs:
                    del self._lost[group]
            else:
                runs[i] = (obj + 1, end)
        elif end == obj + 1:
            runs[i] = (first, obj)
        else:
            runs[i:i + 1] = ((first, obj), (obj + 1, end))
        self.lost_late += 1

    def gap(self) -> Optional[Tuple[int, int, int]]:
        """(group, first, end) of the objects the order waits for: first
        to end - 1 of group, or to its end when end is 0; None when
        nothing is held."""
        if not self._held:
            return None
        if self._done:
            g, first = min(self._held), 0
        else:
            g, first = self._group, self._next
        h = self._held.get(g)
        return g, first, (min(h) if h else 0)

    def drain(self) -> List[tuple]:
        """Everything held, in order."""
        out = [(g, o, self._held[g][o]) for g in sorted(self._held)
               for o in sorted(self._held[g])]
        self._held.clear()
        self._fetched.clear()
        self._starts.clear()
        self._cuts.clear()
        self._due.clear()
        self._dues.clear()
        self._since = None
        return out

    def _settle(self, now: float, out: List[tuple],
                progressed: bool) -> None:
        fetched, due = self._fetched, self._due
        g0 = self._group
        while True:
            g = self._group
            h = self._held.get(g)
            while h and self._next in h:
                out.append((g, self._next, h.pop(self._next)))
                if due:
                    due.pop((g, self._next), None)
                if fetched and (g, self._next) in fetched:
                    fetched.discard((g, self._next))
                else:
                    progressed = True
                self._next += 1
            if h is not None and not h:
                del self._held[g]
                h = None
            if g in self._ended:
                self._ended.discard(g)
                self._done = True
            at = (g, self._next)
            if self._cuts and at in self._cuts:
                starts = self._starts
                nxt = (min((o for o in h if (g, o) in starts), default=None)
                       if h else None)
                if nxt is not None:
                    self._cuts.discard(at)
                    self._jump(g, nxt)
                    progressed = True
                    continue
                later = (min((k for k in self._held if k > g), default=None)
                         if h is None else None)
                if later is not None:
                    first = min(self._held[later])
                    if first == 0 or (later, first) in starts:
                        self._cuts.discard(at)
                        self._jump(later, first)
                        progressed = True
                        continue
            if self._done:
                nxt = min(self._held) if self._held else None
                gap = [w for w in self._waiting if w > g]
                if gap and (nxt is None or min(gap) < nxt):
                    self._group, self._next, self._done = min(gap), 0, False
                    continue
                if nxt is not None and 0 in self._held[nxt]:
                    self._group, self._next, self._done = nxt, 0, False
                    continue
            break
        self._ended = {e for e in self._ended if e > self._group}
        self._waiting = {w for w in self._waiting if w >= self._group}
        if fetched:
            self._fetched = {k for k in fetched if k[0] >= self._group}
        if self._group != g0 and (self._starts or self._cuts):
            at = (self._group, 0)
            self._starts = {k for k in self._starts if k >= at}
            self._cuts = {k for k in self._cuts if k >= at}
        if not self._held:
            self._since = None
            if due:
                due.clear()
            self._dues.clear()
        elif progressed or self._since is None:
            self._since = now


class MediaClock:
    """A track's media time on the receiver's clock: the media time plus
    the least arrival-minus-media offset of the last 5 to 10 s, so
    arrival jitter does not move it and a source clock that drifts, or a
    path whose delay grows, is followed within that window. An offset
    more than JUMP_S from it (a new timebase) starts over."""

    WINDOW_S = 5.0
    JUMP_S = 5.0

    def __init__(self):
        self._bucket: Optional[int] = None
        self._min = 0.0
        self._prev: Optional[float] = None

    def at(self, media_s: float, arrival: float,
           observe: bool = True) -> float:
        """`media_s` on the clock `arrival` is read on. A repaired
        object's late arrival (`observe` False) says nothing of the
        path."""
        if not observe and self._bucket is not None:
            return media_s + self._low()
        off = arrival - media_s
        bucket = int(arrival // self.WINDOW_S)
        if self._bucket is None or abs(off - self._low()) > self.JUMP_S:
            self._bucket, self._min, self._prev = bucket, off, None
        elif bucket != self._bucket:
            self._prev = self._min if bucket == self._bucket + 1 else None
            self._bucket, self._min = bucket, off
        elif off < self._min:
            self._min = off
        return media_s + self._low()

    def _low(self) -> float:
        prev = self._prev
        return self._min if prev is None else min(self._min, prev)


__all__ = ["HOLD_S", "MediaClock", "MediaOrder"]
