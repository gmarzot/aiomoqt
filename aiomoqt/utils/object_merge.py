"""First copy of each object of a track that several feeds carry.

A feed is one source of the same track: a publisher, or a subscription
through one relay. Every copy of a Location is the same bytes (§2.1), so
the merge takes the first to arrive and drops the rest. It does no I/O:
the caller forwards what take() accepts and mirrors the ends that end()
and drop() report.

Built for a track published to two relays, as moq2ts publishes it.
"""
from __future__ import annotations

from typing import Any, Callable, Container, Dict, List, Optional, Tuple

__all__ = ["ArrivalClock", "FeedStats", "MIN_LOSS_SPAN_S", "ObjectMerge"]

# Weight of each group's sample in a feed's smoothed lag.
LAG_GAIN = 1 / 8
# Shortest silence that loses a feed: above the jitter bursts and
# retransmission waits of a real path, below a one-second video group.
MIN_LOSS_SPAN_S = 0.5

_UNSEEN = object()


class FeedStats:
    """One feed's share of a merge: objects taken from it, copies of it
    dropped, and how far behind the first copy its Object 0s arrive,
    smoothed over groups (None before one)."""

    __slots__ = ("won", "copies", "lag_s", "differed")

    def __init__(self) -> None:
        self.won = 0
        self.copies = 0
        self.lag_s: Optional[float] = None
        self.differed = 0


class ArrivalClock:
    """When a feed's objects arrive: the last, the last Object 0, the
    smoothed group duration, and the largest gaps between objects in the
    current and the previous group. Times are seconds on any clock; fed
    per object, or by a sampler that notes the objects and groups seen
    since its last sample."""

    def __init__(self) -> None:
        self.last_rx: Optional[float] = None
        self.last_head: Optional[float] = None
        self.group_s: Optional[float] = None
        self.gap = 0.0
        self.gap_prev = 0.0

    def note(self, now: float, heads: int) -> bool:
        """Objects arrived by `now`, starting `heads` groups (a bool per
        object). True when this times the first group."""
        last = self.last_rx
        if last is not None and now - last > self.gap:
            self.gap = now - last
        self.last_rx = now
        if not heads:
            return False
        first = False
        if self.last_head is not None:
            d = (now - self.last_head) / heads
            if self.group_s is None:
                self.group_s = d
                first = True
            else:
                self.group_s += (d - self.group_s) * LAG_GAIN
        self.last_head = now
        self.gap_prev, self.gap = self.gap, 0.0
        return first

    def span(self, fallback: float) -> float:
        """No object for this long loses the feed: a group's time, or
        four of its largest object gaps if longer, at least
        MIN_LOSS_SPAN_S; `fallback` until a group is timed."""
        if self.group_s is None:
            return max(fallback, MIN_LOSS_SPAN_S)
        return max(self.group_s, 4 * max(self.gap, self.gap_prev),
                   MIN_LOSS_SPAN_S)

    def reset_timing(self) -> None:
        self.last_rx = self.last_head = self.group_s = None
        self.gap = self.gap_prev = 0.0


class ObjectMerge:
    """One track's objects from several feeds, each Location taken once.

    A subgroup is taken only from feeds carrying it from at or before the
    next object due, so no copy taken skips one still due: a feed whose
    first object of a subgroup lands past that is ignored for it, and its
    FIN does not end it. A feed added to a carried track (add()) may
    start partway into its first group, so it opens no subgroup of that
    group past its start (Object 0, or the Object whose ID is the
    Subgroup ID) while a feed that came before it is still there.
    With a single feed, take() only records.

    Feeds are any hashable values. `ended` holds the (group, subgroup)
    pairs the caller has ended.
    """

    def __init__(self, ended: Container = ()) -> None:
        self.multi = False
        self.ended = ended
        # (group, subgroup) -> [largest Object ID taken, or -1 for none;
        # feeds carrying it; feeds ignored for it, or None].
        self._subgroups: Dict[Tuple[int, int], list] = {}
        # (group, subgroup) reset downstream.
        self.reset: set = set()
        # (group, object) of datagrams taken; with one feed, the newest
        # two groups' only.
        self._dgrams: set = set()
        self._dgram_gid = -1
        # Groups below this are forgotten: a copy of one is dropped.
        self.floor = 0
        # Groups below this the caller no longer holds.
        self.base = 0
        self.copies = 0
        # Copies of an Object 0 differing in size from the one taken.
        self.changed = 0
        # Group -> (size, arrival time) of the Object 0 taken.
        self.heads: Dict[int, Tuple[int, float]] = {}
        self.feeds: Dict[Any, FeedStats] = {}
        # Feed added to a carried track -> its first group, None before
        # its first object; it leaves on its first object of a later one.
        self._joining: Dict[Any, Optional[int]] = {}
        # The feed seen before the first add().
        self._sole: Any = _UNSEEN
        # Feed sending below the floor -> (its arrivals; other feed ->
        # [objects seen from it, seconds silent while that feed sent]).
        self._quiet: Dict[Any, Tuple[ArrivalClock, Dict[Any, list]]] = {}

    def add(self, feed) -> None:
        """`feed` joins; the feeds already seen carry the track."""
        if feed in self.feeds:
            return
        if not self.multi:
            self.multi = True
            if self._sole is not _UNSEEN:
                self.feeds.setdefault(self._sole, FeedStats())
        self.feeds[feed] = FeedStats()
        self._joining[feed] = None

    def carried_by(self, feed) -> None:
        """`feed` has carried the track since before the first take()."""
        self._sole = feed

    def joining(self, feed) -> bool:
        """`feed` was added to a carried track and has not started a
        group after its first."""
        return feed in self._joining

    def _stats(self, feed) -> FeedStats:
        s = self.feeds.get(feed)
        if s is None:
            s = self.feeds[feed] = FeedStats()
        return s

    def _settle(self, feed, gid: int) -> None:
        first = self._joining[feed]
        if first is None:
            self._joining[feed] = gid
        elif gid > first:
            del self._joining[feed]

    def _opens(self, feed, sgid: int, oid: int) -> bool:
        """`feed` may open subgroup `sgid` at `oid`."""
        if oid == 0 or oid == sgid or feed not in self._joining:
            return True
        return all(f in self._joining for f in self.feeds)

    def restarted(self, feed, gid: int) -> bool:
        """`feed`, the only feed left, sent group `gid` below the floor,
        where a copy could not be told apart: its publisher started the
        track again, so it is no copy."""
        return (self.multi and gid < self.floor and len(self.feeds) == 1
                and feed in self.feeds)

    def silent_others(self, feed, head: bool, now: float) -> Optional[list]:
        """`feed` sent an object below the floor, opening a group when
        `head`, at `now` (seconds): the other feeds, once each has sent
        nothing while `feed` sent for its span (ArrivalClock.span, a
        group's time); else None. A gap of `feed`'s own past its span
        starts their silence again."""
        w = self._quiet.get(feed)
        if w is None:
            w = self._quiet[feed] = (ArrivalClock(), {})
        clock, quiet = w
        last = clock.last_rx
        dt = 0.0 if last is None else now - last
        if dt > clock.span(MIN_LOSS_SPAN_S):
            dt = 0.0
            quiet.clear()
            if clock.group_s is not None:
                clock.reset_timing()
        clock.note(now, head)
        span = clock.span(MIN_LOSS_SPAN_S)
        silent = clock.group_s is not None
        others = []
        for f, s in self.feeds.items():
            if f is feed:
                continue
            others.append(f)
            n = s.won + s.copies
            q = quiet.get(f)
            if q is None or q[0] != n:
                quiet[f] = [n, 0.0]
                silent = False
                continue
            q[1] += dt
            if q[1] < span:
                silent = False
        return others if silent and others else None

    def take(self, feed, gid: int, sgid: int, oid: int) -> bool:
        """True to forward subgroup object (gid, sgid, oid) from `feed`;
        False for a copy, or one left to another feed."""
        k = (gid, sgid)
        st = self._subgroups.get(k)
        if not self.multi:
            if st is None:
                self._subgroups[k] = [oid, {feed}, None]
                self._sole = feed
            else:
                st[1].add(feed)
                st[0] = oid
            return True
        s = self.feeds.get(feed) or self._stats(feed)
        if self._joining and feed in self._joining:
            self._settle(feed, gid)
        if gid < self.floor or k in self.ended or k in self.reset:
            pass
        elif st is None or st[0] < 0:
            if self._opens(feed, sgid, oid):
                if st is None:
                    self._subgroups[k] = [oid, {feed}, None]
                else:
                    st[0] = oid
                    st[1].add(feed)
                    st[2].discard(feed)
                s.won += 1
                return True
            if st is None:
                st = self._subgroups[k] = [-1, set(), set()]
            st[2].add(feed)
        else:
            if feed not in st[1]:
                ignored = st[2]
                if ignored is not None and feed in ignored:
                    pass
                elif oid > st[0] + 1:
                    if ignored is None:
                        st[2] = {feed}
                    else:
                        ignored.add(feed)
                else:
                    st[1].add(feed)
            if feed in st[1] and oid > st[0]:
                st[0] = oid
                s.won += 1
                return True
        s.copies += 1
        self.copies += 1
        return False

    def take_datagram(self, feed, gid: int, oid: int) -> bool:
        """True to forward datagram (gid, oid) from `feed`, the first of
        that Location."""
        key = (gid, oid)
        if not self.multi:
            if key not in self._dgrams:
                self._dgrams.add(key)
                self._sole = feed
                if gid > self._dgram_gid:
                    self._dgram_gid = gid
                    self._dgrams = {d for d in self._dgrams
                                    if d[0] >= gid - 1}
            return True
        s = self.feeds.get(feed) or self._stats(feed)
        if self._joining and feed in self._joining:
            self._settle(feed, gid)
        # Below the record, which one feed keeps for two groups, a copy
        # cannot be told apart: dropped.
        if gid < max(self.floor, self._dgram_gid - 1) or key in self._dgrams:
            s.copies += 1
            self.copies += 1
            return False
        self._dgrams.add(key)
        s.won += 1
        return True

    def head(self, feed, gid: int, size: int, now: float,
             taken: bool) -> bool:
        """Object 0 of group `gid` from `feed`, `size` bytes, arrived at
        `now` (seconds): samples the feed's lag behind the first copy.
        True the first time a copy from `feed` differs in size from the
        one taken."""
        s = self._stats(feed)
        if taken:
            self.heads[gid] = (size, now)
            first = None
            lag = 0.0
        else:
            first = self.heads.get(gid)
            if first is None:
                return False
            lag = now - first[1]
        s.lag_s = (lag if s.lag_s is None
                   else s.lag_s + (lag - s.lag_s) * LAG_GAIN)
        if first is None or first[0] == size:
            return False
        self.changed += 1
        s.differed += 1
        return s.differed == 1

    def end(self, feed, gid: int, sgid: int, clean: bool,
            live: Callable[[Any], bool]) -> bool:
        """`feed`'s stream of subgroup (gid, sgid) ended, with a FIN when
        `clean`: True to end it downstream. A FIN from a feed carrying it
        does; a reset does once no feed carrying it is `live`, and is
        recorded."""
        k = (gid, sgid)
        st = self._subgroups.get(k)
        carried = True
        if st is not None:
            carried = feed in st[1]
            st[1].discard(feed)
            if st[2]:
                st[2].discard(feed)
        if not self.multi:
            return True
        if not carried or k in self.ended or k in self.reset:
            return False
        if not clean:
            if st is not None and any(live(c) for c in st[1]):
                return False
            self.reset.add(k)
        return True

    def carried(self, feed) -> List[Tuple[Tuple[int, int], int]]:
        """The open subgroups `feed` carries, each with the largest
        Object ID taken."""
        return [(k, st[0]) for k, st in self._subgroups.items()
                if st[0] >= 0 and feed in st[1]
                and k not in self.ended and k not in self.reset]

    def adopt(self, feed, k: Tuple[int, int]) -> None:
        """`feed` carries open subgroup `k` from here on."""
        st = self._subgroups.get(k)
        if st is not None:
            st[1].add(feed)

    def abandon(self, k: Tuple[int, int]) -> bool:
        """Open subgroup `k` is given up: True to reset it downstream
        (recorded reset)."""
        if k in self.ended or k in self.reset:
            return False
        self.reset.add(k)
        return True

    def drop(self, feed, keep: Container = ()) -> List[Tuple[int, int]]:
        """`feed` is gone: the subgroups only it carried, to reset
        downstream (recorded reset); those in `keep` stay open for a
        feed carrying on from the next object due. Subgroups nothing was
        taken from are forgotten, so a remaining feed may open them."""
        self.feeds.pop(feed, None)
        self._joining.pop(feed, None)
        self._quiet.pop(feed, None)
        for _clock, quiet in self._quiet.values():
            quiet.pop(feed, None)
        out = []
        for k, st in list(self._subgroups.items()):
            if st[2]:
                st[2].discard(feed)
            if st[0] < 0:
                del self._subgroups[k]
                continue
            if feed not in st[1]:
                continue
            st[1].discard(feed)
            if st[1] or k in self.ended or k in self.reset or k in keep:
                continue
            self.reset.add(k)
            out.append(k)
        return out

    def prune(self, low: int) -> None:
        """Forget state below group `low`."""
        self._subgroups = {k: v for k, v in self._subgroups.items()
                           if k[0] >= low}
        self.reset = {k for k in self.reset if k[0] >= low}
        self._dgrams = {k for k in self._dgrams if k[0] >= low}
        self.heads = {g: v for g, v in self.heads.items() if g >= low}
