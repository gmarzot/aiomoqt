"""A public keyword that takes a time names its unit: `_ms`, `_s`, `_us`
or `_ns`. `timeout` and `interval`, and names ending in `_timeout` or
`_interval`, are float seconds; a delivery timeout is the draft's
milliseconds wherever it appears, so it says `_ms`."""
import importlib
import inspect

import pytest

# The API boundary (aiomoqt/AGENTS.md), the sessions a client and a server
# get, and the documented layers beside it.
_NAMED = {
    "aiomoqt.client": ("MOQTClient", "SharedTransport"),
    "aiomoqt.server": ("MOQTServer", "Admission"),
    "aiomoqt.track": ("PublishedTrack", "SubscribedTrack", "FetchRefused",
                      "VideoTrack"),
    "aiomoqt.delivery": ("StreamMapping",),
    "aiomoqt.types": ("MOQTRequestError",),
    "aiomoqt.protocol": ("MOQTSessionQuic", "MOQTSessionWTClient",
                         "MOQTSessionWTServer"),
    "aiomoqt.session_analytics": ("SessionAnalytics", "MetricsTrack"),
    "aiomoqt.media.analytics": ("AnalyticsReporter", "CollectorSessions",
                                "publish_track"),
    "aiomoqt.media.order": ("MediaOrder",),
    "aiomoqt.examples.pub_example": ("main",),
    "aiomoqt.examples.sub_example": ("main",),
    "aiomoqt.examples.join_example": ("main",),
}
_EXPORTING = ("aiomoqt.media", "aiomoqt.agent", "aiomoqt.agent.mcp",
              "aiomoqt.agent.a2a", "aiomoqt.moq_fabric")
_TIME_WORDS = {"timeout", "interval", "deadline", "delay", "latency",
               "grace", "hold", "ttl", "expires", "keepalive", "period",
               "duration", "budget", "lag", "cushion", "repair", "rtt",
               "stagger", "backoff", "linger", "refresh", "age", "seconds",
               "sec", "secs"}
_SUFFIXES = ("_ms", "_s", "_us", "_ns")
# Draft fields in the draft's milliseconds: REQUEST_ERROR's Retry Interval,
# SUBSCRIBE_OK's Expires.
_DRAFT_NAMES = {"retry_interval", "expires"}


def _public():
    for mod, names in _NAMED.items():
        m = importlib.import_module(mod)
        for name in names:
            yield f"{mod}.{name}", getattr(m, name)
    for mod in _EXPORTING:
        m = importlib.import_module(mod)
        for name in m.__all__:
            yield f"{mod}.{name}", getattr(m, name)


def _callables(path, obj):
    if inspect.isclass(obj):
        for name, member in inspect.getmembers(obj, inspect.isfunction):
            if name == "__init__" or not name.startswith("_"):
                yield f"{path}.{name}", member
    elif inspect.isfunction(obj):
        yield path, obj


def _unitless(name):
    if name in _DRAFT_NAMES or name.endswith(_SUFFIXES):
        return False
    if not _TIME_WORDS & set(name.split("_")):
        return False
    if "delivery_timeout" in name:
        return True
    return not (name in ("timeout", "interval")
                or name.endswith(("_timeout", "_interval")))


def test_public_time_keywords_name_their_unit():
    found = set()
    for path, obj in _public():
        for where, fn in _callables(path, obj):
            for p in inspect.signature(fn).parameters:
                if _unitless(p):
                    found.add(f"{where}({p}=)")
    assert not found, "\n".join(sorted(found))


@pytest.mark.parametrize("name, unitless", [
    ("repair_s", False), ("delivery_timeout_ms", False), ("timeout", False),
    ("idle_timeout", False), ("report_interval", False), ("expires", False),
    ("delivery_timeout", True), ("deadline", True), ("grace", True),
    ("keepalive", True), ("gop_seconds", True), ("wait_response", False),
    ("holder", False)])
def test_the_rule(name, unitless):
    assert _unitless(name) is unitless
