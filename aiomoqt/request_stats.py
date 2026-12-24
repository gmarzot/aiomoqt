"""A session's requests counted by kind and direction, for `requests`
metric sets (draft-marzot-moq-client-analytics). The session feeds
RequestStats its control messages and withdrawals; it never acts on them.

A request is counted once in `succeeded` (any reply but REQUEST_ERROR),
`failed` (REQUEST_ERROR, or dropped by its receiver without a reply) or
`cancelled` (withdrawn by its sender before a reply), and is `active`
until then. Replies to requests not open, such as those to REQUEST_UPDATE,
are ignored. close() freezes the counts: requests unanswered then stay
active. The server's SUBSCRIBE for a client's `.session` track is not
counted at either end.
"""
from __future__ import annotations

import bisect
import time
from typing import Any, Dict, List, Optional, Tuple

from .messages import (
    Fetch, FetchOk, Publish, PublishNamespace, PublishNamespaceCancel,
    PublishNamespaceDone, PublishOk, RequestError, RequestOk, Subscribe,
    SubscribeDone, SubscribeNamespace, SubscribeOk, SubscribeTracks,
    TrackStatus,
)

# Upper bounds of the responseTime buckets, in seconds.
RESPONSE_TIME_BOUNDS = (0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0)

KINDS = {Subscribe: 'subscribe', Fetch: 'fetch', Publish: 'publish',
         PublishNamespace: 'publish-namespace',
         SubscribeNamespace: 'subscribe-namespace',
         TrackStatus: 'track-status', SubscribeTracks: 'subscribe-tracks'}

_OPEN, _OK, _ERROR, _END = range(4)
_ACTIONS = {
    **dict.fromkeys(KINDS, _OPEN),
    **dict.fromkeys((SubscribeOk, PublishOk, FetchOk, RequestOk), _OK),
    RequestError: _ERROR,
    # PUBLISH_DONE and the namespace withdrawals end a request still
    # unanswered.
    **dict.fromkeys((SubscribeDone, PublishNamespaceDone,
                     PublishNamespaceCancel), _END)}


class RequestTally:
    """The requests of one kind in one direction."""

    __slots__ = ('kind', 'direction', 'incoming', 'count', 'succeeded',
                 'failed', 'cancelled', 'error_codes', 'times', 'time_sum',
                 'time_min', 'time_max', 'buckets')

    def __init__(self, kind: str, incoming: bool):
        self.kind = kind
        self.incoming = incoming
        self.direction = 'incoming' if incoming else 'outgoing'
        self.count = self.succeeded = self.failed = self.cancelled = 0
        # REQUEST_ERROR code -> requests that failed with it.
        self.error_codes: Dict[int, int] = {}
        self.times = 0
        self.time_sum = 0.0
        self.time_min = self.time_max = 0.0
        self.buckets = [0] * (len(RESPONSE_TIME_BOUNDS) + 1)

    @property
    def active(self) -> int:
        return self.count - self.succeeded - self.failed - self.cancelled

    def response_time(self) -> Dict[str, Any]:
        """The responseTime histogram, in seconds."""
        out: Dict[str, Any] = {'count': self.times,
                               'sum': round(self.time_sum, 6)}
        if self.times:
            out['min'] = round(self.time_min, 6)
            out['max'] = round(self.time_max, 6)
        out['bounds'] = list(RESPONSE_TIME_BOUNDS)
        out['counts'] = list(self.buckets)
        return out

    def error_pairs(self) -> List[List[int]]:
        """errorCodes as [code, count] pairs, codes ascending."""
        return [[code, n] for code, n in sorted(self.error_codes.items())]


class RequestStats:
    """One session's request counts; `tallies` by (kind, incoming)."""

    __slots__ = ('tallies', '_open', '_client', '_closed')

    def __init__(self, is_client: bool):
        self.tallies: Dict[Tuple[str, bool], RequestTally] = {}
        # Request ID -> (its tally, when it was sent or received). Client
        # and server IDs differ in parity: one table holds both.
        self._open: Dict[int, Tuple[RequestTally, float]] = {}
        self._client = is_client
        self._closed = False

    def received(self, msg: Any) -> None:
        action = _ACTIONS.get(msg.__class__)
        if action is not None:
            self._message(action, msg, True)

    def sent(self, msg: Any) -> None:
        action = _ACTIONS.get(msg.__class__)
        if action is not None:
            self._message(action, msg, False)

    def withdrew(self, request_id: Optional[int]) -> None:
        """This end ended a request without its reply."""
        entry = self._open.pop(request_id, None)
        if entry is not None:
            self._end(entry[0], not entry[0].incoming)

    def cancelled(self, request_id: Optional[int]) -> None:
        """The peer ended a request without its reply."""
        entry = self._open.pop(request_id, None)
        if entry is not None:
            self._end(entry[0], entry[0].incoming)

    def close(self) -> None:
        """The session closed: the counts stay as they are."""
        self._closed = True
        self._open.clear()

    def _message(self, action: int, msg: Any, rx: bool) -> None:
        rid = msg.request_id
        if action == _OPEN:
            if self._closed or rid is None:
                return
            if (msg.__class__ is Subscribe and rx == self._client
                    and _session_level(msg)):
                return
            key = (KINDS[msg.__class__], rx)
            tally = self.tallies.get(key)
            if tally is None:
                tally = self.tallies[key] = RequestTally(*key)
            tally.count += 1
            self._open[rid] = (tally, time.monotonic())
            return
        entry = self._open.get(rid)
        if entry is None:
            return
        tally = entry[0]
        if action == _END:
            del self._open[rid]
            # Ended by its sender when the message comes from the same end.
            self._end(tally, rx == tally.incoming)
            return
        if rx == tally.incoming:
            # Replies come from the request's receiver.
            return
        del self._open[rid]
        if action == _OK:
            tally.succeeded += 1
        else:
            tally.failed += 1
            code = int(msg.error_code or 0)
            tally.error_codes[code] = tally.error_codes.get(code, 0) + 1
        took = time.monotonic() - entry[1]
        if tally.times:
            if took < tally.time_min:
                tally.time_min = took
            elif took > tally.time_max:
                tally.time_max = took
        else:
            tally.time_min = tally.time_max = took
        tally.times += 1
        tally.time_sum += took
        tally.buckets[bisect.bisect_left(RESPONSE_TIME_BOUNDS, took)] += 1

    @staticmethod
    def _end(tally: RequestTally, by_sender: bool) -> None:
        if by_sender:
            tally.cancelled += 1
        else:
            tally.failed += 1


def _session_level(msg: Subscribe) -> bool:
    ns = msg.track_namespace
    return bool(ns) and ns[0][:1] in (b'.', '.')
