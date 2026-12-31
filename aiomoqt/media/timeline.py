"""MSF timeline tracks (draft-ietf-moq-msf-02 §7, §8). Media timeline:
records of [media ms, [group, object], wall-clock ms], each group's
first object holding every record still in the accessible window
(§7.3). Event timeline records: helpers for both index key spellings."""
from __future__ import annotations

import json
from collections import deque
from typing import Any, Deque, List, Optional, Tuple

from .catalog import (
    CatalogTrack, MSF_VERSION, PACKAGING_EVENT_TIMELINE,
    PACKAGING_MEDIA_TIMELINE, is_msf01,
)
from .loc import LocTrackPublisher

# Records kept, by wall clock, as moq2ts's --accessible-window default.
ACCESSIBLE_WINDOW_S = 300
MIME_TYPE = "application/json"


def timeline_name(track: str) -> str:
    """The name of a track's media timeline track."""
    return f"{track}.timeline"


def timeline_track(name: str, depends: List[str]) -> CatalogTrack:
    """The catalog entry of a live media timeline track (§7.2)."""
    return CatalogTrack(name=name, packaging=PACKAGING_MEDIA_TIMELINE,
                        isLive=True, depends=list(depends),
                        mimeType=MIME_TYPE)


# msf-02 §8.2 index keys: wallclock ms, [group, object], media ms;
# msf-01 §8.1 spelled them t/l/m.
EVENT_INDEX_KEYS = ("T", "L", "M")


def event_record(index: str, value: Any, data: Any,
                 version: Optional[str] = MSF_VERSION) -> dict:
    """One event timeline record, its index key spelled for `version`."""
    key = index.upper()
    if key not in EVENT_INDEX_KEYS:
        raise ValueError(f"event index {index!r} is not T, L or M")
    if key == "L":
        value = list(value)
    return {key.lower() if is_msf01(version) else key: value, "data": data}


def event_index(record: dict) -> Tuple[str, Any]:
    """(T, L or M, value) of a record in either spelling; ValueError
    unless it has exactly one index."""
    found = [(k.upper(), record[k]) for k in ("T", "L", "M", "t", "l", "m")
             if k in record]
    if len(found) != 1:
        raise ValueError(f"event record needs exactly one index key, has "
                         f"{len(found)}")
    return found[0]


def event_timeline_track(name: str, event_type: str,
                         depends: Optional[List[str]] = None,
                         version: Optional[str] = MSF_VERSION
                         ) -> CatalogTrack:
    """The catalog entry of a live event timeline track. depends is
    optional at msf-02 (§8.3); msf-01 (§8.2) wants it and a mimeType."""
    return CatalogTrack(name=name, packaging=PACKAGING_EVENT_TIMELINE,
                        isLive=True, eventType=event_type,
                        depends=list(depends) if depends else None,
                        mimeType=MIME_TYPE if is_msf01(version) else None)


class MediaTimeline:
    """The records of one media track, `window_s` of them by wall clock."""

    def __init__(self, window_s: float = ACCESSIBLE_WINDOW_S):
        self.window_ms = int(window_s * 1000)
        self.records: Deque[list] = deque()

    def add(self, media_ms: int, group: int, obj: int,
            wall_ms: int) -> bytes:
        """Add a record; the independent timeline that carries it."""
        self.records.append([media_ms, [group, obj], wall_ms])
        while (len(self.records) > 1
               and self.records[0][2] < wall_ms - self.window_ms):
            self.records.popleft()
        return json.dumps(list(self.records),
                          separators=(',', ':')).encode()


class MediaTimelinePublisher(LocTrackPublisher):
    """Publishes a media timeline track: send_frame() with the payload
    MediaTimeline.add() returns, one object a group; no properties."""

    def __init__(self, session, namespace: str, trackname: str, *,
                 fetch_history_bytes: int = 0, priority: int = 128):
        super().__init__(session, namespace, trackname, config_property=None,
                         media_kind='timeline', queue_size=64,
                         priority=priority,
                         fetch_history_bytes=fetch_history_bytes)

    def _timestamp_ids(self, session) -> tuple:
        return ()
