"""One MSF broadcast on several relays.

Composition only: a MediaPublisher per session for control demux, the
same track objects registered in each. Fan-out itself is in the track
and delivery layers.
"""
from __future__ import annotations

import asyncio
from typing import Dict, List

from .media.broadcast import (
    CatalogTrackPublisher, MediaPublisher, SharedGroup,
)
from .media.catalog import Catalog
from .track import PublishedTrack, TrackState


class _FanoutCatalog:
    """The catalog track across sessions: a publisher per session, its
    groups numbered here. A refresh, an update, or a relay subscribing
    or resuming opens the next group with the current catalog on every
    relay serving it, so a group holds the same object on each.
    """

    def __init__(self, members: List[CatalogTrackPublisher]):
        self.members = list(members)
        for m in self.members:
            m.shared = self
        self._catalog = self.members[0].catalog if self.members else None
        self._next_group = 0
        self._finished = False

    @property
    def state(self) -> TrackState:
        if any(m.state == TrackState.SUBSCRIBED for m in self.members):
            return TrackState.SUBSCRIBED
        return self.members[0].state if self.members else TrackState.IDLE

    @property
    def catalog(self) -> Catalog:
        return self._catalog

    @property
    def next_group(self) -> int:
        """The group a new member opens first: past every group any
        member sent, so a relay that cached them sees nothing stale."""
        return max([self._next_group, *(m.next_group for m in self.members)])

    def add(self, member: CatalogTrackPublisher) -> None:
        member.next_group = self.next_group
        member.catalog = self._catalog
        member.shared = self
        self.members.append(member)

    def open_group(self) -> None:
        """Open the next group with the current catalog on every member."""
        if self._finished or self._catalog is None:
            return
        group = SharedGroup(self.next_group, self._catalog.to_json().encode())
        self._next_group = group.group_id + 1
        for m in self.members:
            m.open_shared(group)

    async def publish_catalog(self, catalog: Catalog) -> None:
        self._catalog = catalog
        for m in self.members:
            m.catalog = catalog
        if any(m._serving() for m in self.members):
            self.open_group()

    async def publish_delta(self, delta: Catalog) -> None:
        """Applied here and sent as a new independent catalog: a delta
        would need every relay to hold the same group up to it."""
        self._catalog.apply(delta)
        await self.publish_catalog(self._catalog)

    async def finish(self) -> None:
        self._finished = True
        for m in self.members:
            await m.finish()

    def drop_session(self, session) -> None:
        """Forget the member on `session` and cancel its emitter."""
        for m in self.members:
            if m.session is session:
                self._next_group = max(self._next_group, m.next_group)
                m._stop_producing()
        self.members = [m for m in self.members if m.session is not session]


class FanoutPublisher:
    """MediaPublisher over several sessions: one namespace, one catalog,
    one set of tracks, every relay fed from the same frames."""

    def __init__(self, sessions, namespace: str, catalog: Catalog):
        self.sessions = list(sessions)
        self.namespace = namespace
        self.publishers = [MediaPublisher(s, namespace, catalog)
                           for s in self.sessions]
        self.catalog_track = _FanoutCatalog(
            [p.catalog_track for p in self.publishers])
        self.tracks: Dict[str, PublishedTrack] = {}
        # Dropped sessions a track keeps as its last subscription.
        self._gone: List = []
        self._expects_catalog = False

    @property
    def session(self):
        """The session tracks are built against; the rest are added."""
        return self.sessions[0]

    def add_track(self, track: PublishedTrack) -> PublishedTrack:
        """One track object serving every session. It holds a
        subscription per peer and numbers its objects once for all of
        them, so the same content carries the same ids on every relay."""
        for session in self.sessions[1:]:
            track.add_session(session)
        for pub in self.publishers:
            pub.add_track(track)
        self.tracks[track.trackname] = track
        return track

    async def start(self, **kw) -> None:
        await asyncio.gather(*(p.start(**kw) for p in self.publishers))

    async def publish_track(self, track: PublishedTrack) -> None:
        """Offer a track added after start() on every session."""
        await asyncio.gather(*(p.publish_track(track)
                               for p in self.publishers))

    def expect_catalog(self) -> None:
        """MediaPublisher.expect_catalog() on every session."""
        self._expects_catalog = True
        for p in self.publishers:
            p.expect_catalog()

    async def add_catalog(self, catalog: Catalog) -> None:
        """Serve `catalog` from a publisher made with none, on every
        session."""
        await self.catalog_track.publish_catalog(catalog)
        await asyncio.gather(*(p.add_catalog(catalog)
                               for p in self.publishers))

    def remove_track(self, name: str) -> None:
        """Stop routing to track `name` on every session; end it first."""
        self.tracks.pop(name, None)
        for p in self.publishers:
            p.remove_track(name)

    async def add_session(self, session, **kw) -> None:
        """Serve one more relay, or one that came back, from the same
        tracks; kw as start(). Its catalog groups follow every group sent
        before and each track numbers on, so it joins where the run is."""
        pub = MediaPublisher(session, self.namespace,
                             self.catalog_track.catalog)
        self.catalog_track.add(pub.catalog_track)
        if self._expects_catalog:
            pub.expect_catalog()
        for track in self.tracks.values():
            track.add_session(session)
            for gone in self._gone:
                track.drop_session(gone)
            track.session = track.subscriptions[0].session
            pub.add_track(track)
        self._gone.clear()
        self.sessions.append(session)
        self.publishers.append(pub)
        await pub.start(**kw)

    def drop(self, session) -> None:
        """Forget a relay whose session is gone; the rest carry on."""
        self.catalog_track.drop_session(session)
        for track in self.tracks.values():
            track.drop_session(session)
            if (session not in self._gone and any(
                    s.session is session for s in track.subscriptions)):
                self._gone.append(session)
        self.sessions = [s for s in self.sessions if s is not session]
        self.publishers = [p for p in self.publishers
                           if p.session is not session]
