"""Session-level analytics track (experimental).

The server end of a session serves its peer Metric Reports
(draft-marzot-moq-client-analytics) about that session alone, on a track
in the reserved `.session` namespace: a `session` set, a `transport` set
and the sets MOQTPeer.session_analytics adds. The name is provisional.

It runs as the metrics track does (session_metrics), with these
differences: the Group ID is the report's `generatedAt`, the streams sit
below every media stream whatever the subscriber priority, and reports
keep their distance across a pause or a new subscription.
"""
import json
import random
import secrets
import time
from typing import Any, Dict, List

from .media.analytics import (REPORT_VERSION, _seconds, metric_set,
                              new_reporter_id, session_set)
from .session_metrics import (INTERVAL_S, SESSION_NAMESPACE, FullTrackName,
                              MetricsTrack)
from .types import STREAM_BAND_PADDING

# Provisional Full Track Name.
ANALYTICS_NAME: FullTrackName = (SESSION_NAMESPACE, b"analytics")

REFERENCE_BYTES = 16
# Past this many metric sets a report's interval grows in proportion.
SETS_PER_INTERVAL = 100
# Congestion controllers whose `cc_param` is their bandwidth estimate in
# bytes per second.
_BANDWIDTH_MODELS = ("bbr", "bbr1")


class AnalyticsTrack(MetricsTrack):
    """The session's analytics track, served only to its own peer."""

    full_name = ANALYTICS_NAME
    paced = True

    def __init__(self, session, interval: float = INTERVAL_S):
        super().__init__(session, interval)
        self.stream_priority = STREAM_BAND_PADDING - 1
        # `sessionReference`: whoever holds it can find the session's
        # records, so it is never logged.
        self.reference = secrets.token_hex(REFERENCE_BYTES)
        self.reporter_id = new_reporter_id()
        self._group = -1
        self._sets = 0
        self._counters: tuple = ()
        self._paths = 1

    def _hold_priority(self, sub, release: bool = False) -> None:
        """Its fixed band takes no part in ranking the session's
        subscriber priorities."""

    def _set_forward(self, sub, forward) -> None:
        super()._set_forward(sub, forward)
        # A pause stops the timer at once.
        self._kick.set()

    def _takes_object(self, out) -> bool:
        # One unsent report at a time: on a full link the next would only
        # queue behind it.
        return all(lane.idle and not lane.writer.tx_queued()
                   for lane in out.lanes)

    def _next_group(self) -> int:
        return self._group

    def _next_interval(self) -> float:
        wait = self.interval * max(1.0, self._sets / SETS_PER_INTERVAL)
        if self.sent == 1:
            # Sessions that subscribed together spread over the interval.
            wait += random.uniform(0, self.interval)
        return wait

    def payload(self) -> bytes:
        return json.dumps(self.report(int(time.time() * 1000)),
                          separators=(",", ":")).encode()

    def report(self, now_ms: int) -> Dict[str, Any]:
        session = self._subs[0].session
        transport = self._transport_set(session, now_ms)
        own = session_set(session, now_ms, transport_id=transport["id"])
        if session._goaway_sent:
            own["state"] = "draining"
        if session.correlation_id:
            own["correlationId"] = session.correlation_id.hex()
        own["sessionReference"] = self.reference
        sets: List[Dict[str, Any]] = [
            own, transport,
            *session._session.session_analytics(session, now_ms)]
        self._sets = len(sets)
        self._group = max(now_ms, self._group + 1)
        return {"version": REPORT_VERSION,
                "reporter": {"id": self.reporter_id, "role": "relay"},
                "generatedAt": now_ms, "sequence": self.sent, "sets": sets}

    def _transport_set(self, session, now_ms: int) -> Dict[str, Any]:
        pq = session._path_stats()
        counters = tuple(pq.get(k) or 0 for k in (
            "bytes_sent", "bytes_received", "lost"))
        if pq:
            # picoquic counts per path: on a new one the counters restart,
            # and so does the set.
            if any(a < b for a, b in zip(counters, self._counters)):
                self._paths += 1
            self._counters = counters
        # Without a sample the RTT members hold picoquic's initial values.
        rtt = pq if pq.get("rtt_sample") else {}
        bandwidth = (pq.get("cc_param") if getattr(
            session._session, "congestion_control_algorithm", None)
            in _BANDWIDTH_MODELS else None)
        return metric_set(
            "transport", f"T{self._paths}", now_ms, sessionId="S1",
            bytesSent=pq.get("bytes_sent"),
            bytesReceived=pq.get("bytes_received"),
            packetsLost=pq.get("lost"),
            latestRtt=_seconds(rtt.get("rtt_sample")),
            minRtt=_seconds(rtt.get("rtt_min")),
            smoothedRtt=_seconds(rtt.get("rtt")),
            rttVar=_seconds(rtt.get("rtt_variant")),
            cwnd=pq.get("cwin"), bytesInFlight=pq.get("bytes_in_transit"),
            availableBitrate=bandwidth * 8 if bandwidth else None)
