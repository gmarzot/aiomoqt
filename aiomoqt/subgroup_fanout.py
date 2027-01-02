"""One aiopquic fanout() for the subscribers of a track that are in step.

Subscribers of one subgroup whose streams are in the same state take the
same bytes: FanoutTrack hands each object to all of them in one call per
transport, and any that cannot follow goes back to its own SendLane.
Which subscribers may join, and when fanouts form, is the subclass's.
"""
from __future__ import annotations

import copy
import logging
import time
from bisect import bisect_right
from typing import Optional

from .messages.data import ObjectDatagram
from .types import ObjectStatus
from .utils.logger import get_logger

try:
    # RING_FULL: the member's own ring is full, so it has fallen behind.
    # The event ring is the worker's: full, it refuses every member.
    from aiopquic.fanout import DestSet, FANOUT_RING_FULL as RING_FULL
except ImportError:
    DestSet = None
    RING_FULL = None

logger = get_logger(__name__)

# In-step subscribers a subgroup needs for its fanout.
FANOUT_MIN = 2
# SubgroupFanout.key of a track's datagram fanout, which spans groups.
DATAGRAMS = (None, "DGRAM")


def available() -> bool:
    """Whether this aiopquic has fanout()."""
    return DestSet is not None


def object_data(header, payload, exts, oid, encoded):
    """The object's bytes on header's stream. One encoding per object per
    stream state, shared by subscribers through `encoded`."""
    state = header.encoding_state()
    data = None if encoded is None else encoded.get(state)
    if data is None:
        data = header.next_object_bytes(payload=payload, extensions=exts,
                                        object_id=oid)
        if encoded is not None:
            encoded[state] = data
    else:
        header.advance(oid)
    return data


class FanoutMember:
    """A subscriber's subgroup stream written by its variant's fanout()."""

    __slots__ = ("d", "lane", "skey", "header", "fanout", "variant",
                 "transport", "index", "base", "join_n", "leave_n",
                 "objects0", "payload0")

    def __init__(self, d, lane, skey, header, fanout, variant, transport,
                 index, base, join_n):
        self.d = d
        self.lane = lane
        self.skey = skey
        # The stream's own header, brought up to date when it leaves.
        self.header = header
        self.fanout = fanout
        self.variant = variant
        self.transport = transport
        self.index = index
        # variant.bytes at the join; track mark numbers at join and leave.
        self.base = base
        self.join_n = join_n
        self.leave_n = None
        # variant.objects and variant.payload at the join.
        self.objects0 = variant.objects
        self.payload0 = variant.payload


class FanoutVariant:
    """Members whose object bytes are the same: one draft profile and
    encoding state. One DestSet per shard transport."""

    __slots__ = ("header", "last", "dests", "n", "bytes", "born", "prof",
                 "alias", "limit", "objects", "payload")

    def __init__(self, header=None, prof=None, alias=None, limit=0):
        # None for datagrams: prof and alias give their bytes, and `limit`
        # is the smallest datagram payload limit among the members.
        self.header = self.last = None
        if header is not None:
            self.follow(header)
        self.prof = prof
        self.alias = alias
        self.limit = limit
        # transport -> (DestSet, {index: FanoutMember})
        self.dests = {}
        self.n = 0
        # Bytes written to each member, cumulative; newest object's arrival.
        self.bytes = 0
        self.born = None
        # Objects and their payload bytes written to each member, cumulative.
        self.objects = self.payload = 0

    def follow(self, header) -> None:
        """Encode from `header`'s state on. `last` is the newest Object
        every member has been written."""
        self.header = copy.copy(header)
        self.last = header._last_object_id

    def members(self) -> list:
        return [m for _ds, mine in self.dests.values() for m in mine.values()]


class SubgroupFanout:
    """One live subgroup's fanout, or a track's datagram fanout: its
    variants, the candidates still to join, and the subscribers it leaves
    to their lanes."""

    __slots__ = ("key", "pending", "outsiders", "variants", "ver", "lo",
                 "never", "recheck", "gid")

    def __init__(self, key, pending=()):
        self.key = key
        # id(d) -> d: ready at the subgroup's first object; each joins once
        # its lane has opened the stream.
        self.pending = {id(d): d for d in pending}
        # id(d) -> d: candidates (outsiders, for datagrams) to check before
        # the next object; the rest wait for their lane to go idle.
        self.recheck = dict(self.pending)
        # Datagrams: the group whose first object checked every outsider.
        self.gid = None
        # id(d) -> d: the subscribers its objects are offered to.
        self.outsiders: dict = {}
        self.variants: dict = {}
        # The track's _ds_ver that `outsiders` follows; None until the
        # fanout's first write.
        self.ver = None
        # Datagrams: the latest member start, and id(d) of subscribers
        # that cannot join.
        self.lo = (0, 0)
        self.never = set()


def add_dest(dests, session, stream_id=None):
    """Add `session`'s stream `stream_id`, or its datagrams for None, to
    its shard's DestSet in `dests` (transport -> (DestSet, {index:
    member})); (transport, (DestSet, members), index), or None when it
    cannot be added."""
    conn = getattr(session, "_quic", None)
    transport = getattr(conn, "transport", None)
    if transport is None:
        return None
    pair = dests.get(transport)
    try:
        if stream_id is None:
            if pair is None:
                pair = dests[transport] = (DestSet(transport, datagram=True),
                                           {})
            index = pair[0].add_datagram(conn)
        else:
            if pair is None:
                pair = dests[transport] = (DestSet(transport), {})
            index = pair[0].add(conn, stream_id)
    except (TypeError, ValueError):
        return None
    return None if index is None else (transport, pair, index)


class FanoutTrack:
    """A track's fanouts: the subscribers in step are written by one
    aiopquic fanout() per variant per shard, or fanout_datagram() for
    datagrams. They join by _fanout_ready() and leave by _fanout_leave();
    the rest take their SendLanes.

    The subclass keeps `key`; `downstream`, the subscribers, bumping
    `_ds_ver` when it changes; `_streams`, (id(session), group, subgroup)
    -> (stream ID, SubgroupHeader); and `_objects_out` and `_bytes_out`. A
    subscriber has `session`, `lane`, and for datagrams `alias` and
    `start`. For each object the subclass calls one of
    _fanout_first_object(), _fanout_next_object(), _fanout_datagram() and
    _fanout_subgroup_end(), then offers it to the lanes of the subscribers
    these return, and adds what those lanes write to `_tx_written` and
    `_tx_born`."""

    log = logger
    prefix = "TRACK: "
    # id(session) -> {id(d): d}: its candidates pending in a fanout or
    # waiting to join the datagram fanout; entries may be stale. Made on
    # first use.
    _fanout_cands = None

    def __init__(self):
        # id(session) -> bytes written to its streams of the track.
        self._tx_written: dict = {}
        # id(session) -> arrival time of the newest object among them.
        self._tx_born: dict = {}
        # Copies of (_tx_written, _tx_born), oldest first; _marks[0] is
        # mark number _marks_n - len(_marks).
        self._marks: list = []
        self._marks_n = 0
        # (group, subgroup) -> its SubgroupFanout; subgroups past their
        # first object.
        self._fanouts: dict = {}
        self._fanout_seen: set = set()
        # A subgroup ended at its first object, and none has run longer
        # since: first objects take no candidates.
        self._fanout_short = False
        # The datagram fanout, once a datagram object meets FANOUT_MIN
        # subscribers.
        self._fanout_dg = None
        # (id(session), group, subgroup) -> FanoutMember, while a member.
        self._fanout_members: dict = {}
        # id(session) -> its FanoutMembers the marks still span.
        self._fanout_hist: dict = {}
        # Bumped when `downstream` changes.
        self._ds_ver = 0

    def _fanout_ready(self, d, loc, key) -> bool:
        """Whether `d` may join fanout `key` at Location `loc`: its lane is
        in step. A subclass adds that `d` takes every object of it from
        there on, unchanged."""
        lane = d.lane
        return (lane is not None and lane.in_step(loc[0])
                and (id(d.session), *key) not in self._fanout_members)

    def _fanout_dest(self, dests, session, stream_id=None):
        """add_dest(), for a subclass to refuse a session."""
        return add_dest(dests, session, stream_id)

    def _fanout_who(self, d) -> str:
        return f"peer {getattr(d.session, 'peer_address', None)}"

    def _fanout_first_object(self, key, forms, ending) -> Optional[list]:
        """The first object of subgroup `key`: a list to add the candidates
        for its fanout to, for _fanout_form(); None when it gets none.
        `forms`: new fanouts may start. `ending`: its end is already
        queued, so it is written whole."""
        if not forms:
            return None
        self._fanout_seen.add(key)
        return None if ending or self._fanout_short else []

    def _fanout_form(self, key, candidates) -> None:
        if len(candidates) >= FANOUT_MIN:
            self._fanouts[key] = SubgroupFanout(key, candidates)
            for d in candidates:
                self._fanout_cand(d)

    def _fanout_cand(self, d) -> None:
        cands = self._fanout_cands
        if cands is None:
            cands = self._fanout_cands = {}
        mine = cands.get(id(d.session))
        if mine is None:
            cands[id(d.session)] = {id(d): d}
        else:
            mine[id(d)] = d

    def _fanout_wait(self, fo, d) -> None:
        """Check candidate `d` again once its lane has gone idle: until
        then it cannot have caught up. With no lane yet, at the next
        object."""
        lane = d.lane
        if lane is None:
            fo.recheck[id(d)] = d
            return
        self._fanout_cand(d)
        if lane.on_idle is None:
            lane.on_idle = self._fanout_idle

    def _fanout_idle(self, lane) -> None:
        """A waiting candidate's lane has gone idle: check its session's
        candidates before the next object."""
        lane.on_idle = None
        cands = self._fanout_cands
        mine = cands.get(id(lane.session)) if cands else None
        if not mine:
            return
        dg = self._fanout_dg
        for i, d in list(mine.items()):
            found = False
            for fo in self._fanouts.values():
                if i in fo.pending:
                    fo.recheck[i] = d
                    found = True
            if dg is not None and i in dg.outsiders:
                dg.recheck[i] = d
                found = True
            if not found:
                del mine[i]
        if not mine:
            del cands[id(lane.session)]

    def _fanout_ds_changed(self, added=None, removed=()) -> None:
        """`downstream` gained `added` or lost `removed`: bump _ds_ver,
        bringing along the fanouts that were in step with it."""
        was = self._ds_ver
        self._ds_ver = was + 1
        for fo in self._fanouts.values():
            if fo.ver == was:
                self._fanout_delta(fo, added, removed)
        fo = self._fanout_dg
        if fo is not None and fo.ver == was:
            self._fanout_delta(fo, added, removed)
        cands = self._fanout_cands
        if cands:
            for d in removed:
                mine = cands.get(id(d.session))
                if mine is not None:
                    mine.pop(id(d), None)
                    if not mine:
                        del cands[id(d.session)]

    def _fanout_delta(self, fo, added, removed) -> None:
        if added is not None:
            fo.outsiders[id(added)] = added
            if fo.key is DATAGRAMS:
                fo.recheck[id(added)] = added
        for d in removed:
            i = id(d)
            m = self._fanout_members.get((id(d.session), *fo.key))
            if m is not None and m.d is d:
                self._fanout_leave(m, "gone")
            fo.outsiders.pop(i, None)
            fo.pending.pop(i, None)
            fo.recheck.pop(i, None)
            fo.never.discard(i)
        fo.ver = self._ds_ver

    def _fanout_next_object(self, loc, key, payload, exts, born, encoded,
                            forms):
        """A later object, at `loc`, of a subgroup in `_fanout_seen`, to the
        fanout's members. Returns the subscribers left to their lanes."""
        if forms:
            self._fanout_short = False
        fo = self._fanouts.get(key)
        if fo is None:
            return self.downstream
        if fo.ver != self._ds_ver:
            self._fanout_sync(fo)
        if fo.pending:
            self._fanout_join(fo, loc)
        self._fanout_write(fo, payload, exts, loc[1], born, encoded)
        return fo.outsiders.values()

    def _fanout_subgroup_end(self, key) -> None:
        """Subgroup `key` has ended: each subscriber's stream ends on its
        own lane."""
        fo = self._fanouts.pop(key, None)
        if fo is not None:
            if fo.ver is None:
                self._fanout_short = True
            self._fanout_close(fo, "subgroup ended")

    def _fanout_datagram(self, loc, payload, exts, prio, status, shape,
                         forms):
        """A datagram object to the members of the datagram fanout. Returns
        the subscribers left to their lanes."""
        fo = self._fanout_dg
        if fo is None:
            if not forms:
                return self.downstream
            fo = self._fanout_dg = SubgroupFanout(DATAGRAMS)
        if fo.ver != self._ds_ver:
            self._fanout_sync(fo)
        self._fanout_dgram_join(fo, loc)
        # Before a member's start: all by lane.
        if loc < fo.lo:
            return self.downstream
        extra = self._fanout_dgram_write(fo, *loc, payload, exts, prio,
                                         status, shape)
        return [*fo.outsiders.values(), *extra]

    def _fanout_sweep(self, low) -> None:
        """Forget the subgroups of groups below `low`."""
        for k in [k for k in self._fanouts if k[0] < low]:
            self._fanout_close(self._fanouts.pop(k), "swept")
        self._fanout_seen = {k for k in self._fanout_seen if k[0] >= low}

    def _mark(self, keep, fanned) -> None:
        """Mark each session's bytes written and the newest arrival among
        them, keeping the last `keep` marks. `fanned`: there may be fanout
        members, whose bytes are their variant's, copied here."""
        marks = self._marks
        if fanned:
            snap = None
            if self._fanouts:
                snap = {v: (v.bytes, v.born) for fo in self._fanouts.values()
                        for v in fo.variants.values() if v.n}
            marks.append((self._tx_written.copy(), self._tx_born.copy(),
                          snap))
        else:
            marks.append((self._tx_written.copy(), self._tx_born.copy()))
        self._marks_n += 1
        if len(marks) > keep:
            del marks[0]

    def _fanout_sync(self, fo) -> None:
        """`downstream` has changed: no member or candidate that has left
        it, and the rest as outsiders."""
        fo.ver = self._ds_ver
        out = {id(d): d for d in self.downstream}
        for v in fo.variants.values():
            for m in v.members():
                if out.pop(id(m.d), None) is None:
                    self._fanout_leave(m, "gone")
        fo.outsiders = out
        pending = fo.pending
        for i in [i for i in pending if i not in out]:
            del pending[i]
            fo.recheck.pop(i, None)
        fo.never.intersection_update(out)
        if fo.key is DATAGRAMS:
            fo.gid = None

    def _fanout_join(self, fo, loc) -> None:
        """Before object `loc`: add the candidates whose lane has written
        the subgroup so far; drop those that can no longer join. Only
        those new or whose lane has gone idle since are checked."""
        check = fo.recheck
        if not check:
            return
        fo.recheck = {}
        pending = fo.pending
        for i, d in check.items():
            if i not in pending:
                continue
            if self._fanout_ready(d, loc, fo.key):
                del pending[i]
                skey = (id(d.session), *fo.key)
                entry = self._streams.get(skey)
                # None: its stream was stopped or reset.
                if entry is not None:
                    self._fanout_add(fo, d, d.lane, skey, entry)
            elif d.lane.idle:
                del pending[i]
            else:
                self._fanout_wait(fo, d)

    def _fanout_add(self, fo, d, lane, skey, entry) -> bool:
        """`d`'s open stream into the variant its header's encoding state
        selects; False when that state or the stream does not fit."""
        stream_id, header = entry
        state = header.encoding_state()
        vkey = (id(header.prof), state[:-1])
        v = fo.variants.get(vkey)
        if v is None:
            v = fo.variants[vkey] = FanoutVariant(header)
        elif not v.n:
            v.follow(header)
        elif v.header.encoding_state() != state:
            return False
        added = self._fanout_dest(v.dests, d.session, stream_id)
        if added is None:
            return False
        self._fanout_enrol(fo, d, lane, skey, header, v, added)
        return True

    def _fanout_enrol(self, fo, d, lane, skey, header, v, added) -> None:
        """`d`, added to a DestSet of variant `v`, as a member."""
        transport, pair, index = added
        m = FanoutMember(d, lane, skey, header, fo, v, transport, index,
                          v.bytes, self._marks_n)
        pair[1][index] = m
        v.n += 1
        self._fanout_members[skey] = m
        fo.outsiders.pop(id(d), None)
        hist = self._fanout_hist.get(skey[0])
        if hist is None:
            hist = self._fanout_hist[skey[0]] = []
        else:
            n0 = self._marks_n - len(self._marks)
            hist[:] = [h for h in hist if h.leave_n is None or h.leave_n > n0]
        hist.append(m)

    def _fanout_dgram_join(self, fo, loc) -> None:
        """Before datagram object `loc`: add the outsiders that can join.
        A group's first object checks them all; later ones those new, left
        or whose lane has gone idle since."""
        if loc[0] != fo.gid:
            fo.gid = loc[0]
            check = list(fo.outsiders.values())
        elif fo.recheck:
            check = list(fo.recheck.values())
        else:
            return
        fo.recheck = {}
        outsiders, never = fo.outsiders, fo.never
        for d in check:
            if id(d) in never or id(d) not in outsiders:
                continue
            if self._fanout_ready(d, loc, fo.key):
                self._fanout_add_dgram(fo, d)
            else:
                self._fanout_wait(fo, d)

    def _fanout_add_dgram(self, fo, d) -> None:
        """`d`'s datagrams into the variant of its profile and alias; a
        session without datagram TX never joins."""
        session = d.session
        try:
            limit = session.datagram_max_payload()
        except Exception:
            limit = 0
        if limit <= 0:
            fo.never.add(id(d))
            return
        prof = session._profile
        vkey = (id(prof), d.alias)
        v = fo.variants.get(vkey)
        if v is None:
            v = fo.variants[vkey] = FanoutVariant(None, prof, d.alias, limit)
        elif not v.n:
            v.limit = limit
        added = self._fanout_dest(v.dests, session)
        if added is None:
            fo.never.add(id(d))
            return
        v.limit = min(v.limit, limit)
        if d.start > fo.lo:
            fo.lo = d.start
        self._fanout_enrol(fo, d, d.lane, (id(session), *fo.key), None, v,
                           added)

    def _fanout_dgram_write(self, fo, gid, oid, payload, exts, prio, status,
                            shape) -> list:
        """The datagram object to every member; the members of a variant
        whose limit it exceeds are returned for their lanes."""
        n = 0
        extra = []
        size = len(payload or b"")
        for v in fo.variants.values():
            if not v.n:
                continue
            try:
                data = ObjectDatagram(
                    track_alias=v.alias, group_id=gid, object_id=oid,
                    publisher_priority=prio, extensions=exts,
                    payload=payload or b"", end_of_group=bool(shape[1]),
                    status=status or ObjectStatus.NORMAL
                ).serialize(prof=v.prof).data
            except Exception:
                self._fanout_empty(v, "encoding failed")
                continue
            if len(data) > v.limit:
                extra.extend(m.d for m in v.members())
                continue
            n += self._fanout_send(v, data)
            if not status:
                v.objects += 1
                v.payload += size
        if n:
            self._objects_out += n
            self._bytes_out += n * size
        return extra

    def _fanout_write(self, fo, payload, exts, oid, born, encoded) -> None:
        """The subgroup object to every member."""
        n = 0
        for v in fo.variants.values():
            if not v.n:
                continue
            try:
                data = object_data(v.header, payload, exts, oid, encoded)
            except Exception:
                # Each lane then fails it for its own subscriber.
                self._fanout_empty(v, "encoding failed")
                continue
            n += self._fanout_send(v, data)
            v.bytes += len(data)
            v.objects += 1
            v.payload += len(payload or b"")
            v.born = born
            v.last = oid
        if n:
            self._objects_out += n
            self._bytes_out += n * len(payload or b"")

    def _fanout_send(self, v, data) -> int:
        """One fanout() or fanout_datagram() of `data` per shard; how many
        members took it. A refused one leaves before it, and its lane takes
        the object."""
        n = 0
        for transport, (ds, members) in v.dests.items():
            live = len(ds)
            if not live:
                continue
            try:
                refused = (transport.fanout_datagram if v.header is None
                           else transport.fanout)(ds, data)
            except Exception:
                # Raised before any write: all of this set take lanes.
                self.log.warning(f"{self.prefix}fanout {self.key} failed",
                                 exc_info=True)
                refused = [(i, 0) for i in members]
            for index, code in refused or ():
                m = members[index]
                if code == RING_FULL:
                    m.lane.cool(time.monotonic())
                self._fanout_leave(m, f"refused ({code})")
                live -= 1
            n += live
        return n

    def _fanout_leave(self, m, why) -> None:
        """The one way out of a fanout: `m` back on its lane, with its
        stream's header state after the last object its variant wrote it
        and the bytes written for it."""
        v, sk = m.variant, m.skey[0]
        if self.log.isEnabledFor(logging.DEBUG):
            self.log.debug(
                f"{self.prefix}fanout {self.key} {m.skey[1]}.{m.skey[2]}: "
                f"{self._fanout_who(m.d)} on its lane: {why}")
        ds, members = v.dests[m.transport]
        del members[m.index]
        ds.remove(m.index)
        v.n -= 1
        del self._fanout_members[m.skey]
        m.leave_n = self._marks_n
        if v.last is not None:
            m.header.advance(v.last)
        m.fanout.outsiders[id(m.d)] = m.d
        if m.fanout.key is DATAGRAMS:
            m.fanout.recheck[id(m.d)] = m.d
        self._fanout_sent(m.d, v.objects - m.objects0, v.payload - m.payload0)
        # Kept only for the marks: no links back to the track.
        m.d = m.lane = m.fanout = None
        if v.bytes > m.base:
            tx = self._tx_written
            tx[sk] = tx.get(sk, 0) + v.bytes - m.base
            born, tb = v.born, self._tx_born
            if born is not None and (tb.get(sk) is None or born > tb[sk]):
                tb[sk] = born

    def _fanout_sent(self, d, objects: int, payload: int) -> None:
        """`d` was sent `objects` objects of `payload` bytes as a member."""

    def _fanout_empty(self, v, why) -> None:
        for m in v.members():
            self._fanout_leave(m, why)

    def _fanout_close(self, fo, why) -> None:
        for v in fo.variants.values():
            self._fanout_empty(v, why)

    def _fanout_leave_session(self, sk, why) -> None:
        """Every stream of session `sk` and its datagrams back on its lane,
        and none to join."""
        if not (self._fanout_members or self._fanouts):
            return
        for m in self._fanout_hist.get(sk, ()):
            if m.leave_n is None:
                self._fanout_leave(m, why)
        mine = self._fanout_cands.pop(sk, None) if self._fanout_cands else None
        if mine:
            dg = self._fanout_dg
            for i, d in mine.items():
                for fo in self._fanouts.values():
                    fo.pending.pop(i, None)
                    fo.recheck.pop(i, None)
                if dg is not None and i in dg.outsiders:
                    dg.recheck[i] = d

    def _fanout_end_all(self, why) -> int:
        """End every fanout of the track; returns how many ended."""
        ended = list(self._fanouts.values())
        if self._fanout_dg is not None:
            ended.append(self._fanout_dg)
        for fo in ended:
            self._fanout_close(fo, why)
        self._fanouts.clear()
        self._fanout_dg = None
        if self._fanout_cands:
            self._fanout_cands.clear()
        return len(ended)

    def _fanout_oldest(self, sid, hist, tx_bytes, lo):
        """Arrival time of the oldest object session `sid` has not been
        sent, with `tx_bytes` of its bytes still in the transport: that of
        the first mark, from index `lo`, past what has left. While a
        member, a stream's bytes are its variant's, which each mark took a
        copy of."""
        marks = self._marks
        n0 = self._marks_n - len(marks)
        hist[:] = [m for m in hist if m.leave_n is None or m.leave_n > n0]
        written = self._tx_written.get(sid, 0)
        for m in hist:
            if m.leave_n is None:
                written += m.variant.bytes - m.base

        def taken(i):
            # Members at mark i, and the variant's (bytes, born) then.
            snap = marks[i][2] if len(marks[i]) > 2 else None
            if not snap:
                return ()
            n = n0 + i
            return [(m, snap[m.variant]) for m in hist
                    if m.join_n <= n and (m.leave_n is None or n < m.leave_n)
                    and m.variant in snap]

        def written_at(i):
            return marks[i][0].get(sid, 0) + sum(s[0] - m.base
                                                 for m, s in taken(i))

        i = bisect_right(range(len(marks)), written - tx_bytes, lo,
                         key=written_at)
        if i < len(marks):
            born = marks[i][1].get(sid)
            got = [s[1] for m, s in taken(i) if s[0] > m.base]
        else:
            born = self._tx_born.get(sid)
            got = [m.variant.born for m in hist
                   if m.leave_n is None and m.variant.bytes > m.base]
        for b in got:
            if b is not None and (born is None or b > born):
                born = b
        return born
