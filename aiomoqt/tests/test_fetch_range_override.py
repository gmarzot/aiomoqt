"""A publisher decides FETCH ranges by overriding
PublishedTrack.fetch_range(): it refuses with FetchRefused, narrows what
is served and sets FETCH_OK's End Location. An override that raises
anything else, or a whole-group End Location from d20, is answered with
INTERNAL_ERROR; overrides of the private names still apply. Several tracks
on one session, every draft, raw QUIC and WebTransport."""
import asyncio
import contextlib

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.server import MOQTServer
from aiomoqt.track import FetchRefused, PublishedTrack, _FetchRefused
from aiomoqt.types import MOQTMessageType, MOQTRequestError, RequestErrorCode

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._procs import free_udp_port

pytestmark = requires_certs

_NS = "fetchrange/live"
_INVALID_RANGE = int(RequestErrorCode.INVALID_RANGE)
_INTERNAL_ERROR = int(RequestErrorCode.INTERNAL_ERROR)


class _History(PublishedTrack):
    """Three groups of four objects in history; nothing live."""

    def __init__(self, session, name):
        super().__init__(session, namespace=_NS, trackname=name,
                         object_size=50, group_size=4,
                         fetch_history_bytes=1 << 20)
        self.prefill(3)

    async def _start_generating(self, session, trigger, sub=None):
        return None


class _FirstOnly(_History):
    """Refuses group 0; serves only the first object asked for and
    reports it as the End Location."""

    def fetch_range(self, session, msg):
        start, _, _ = super().fetch_range(session, msg)
        if start[0] == 0:
            raise FetchRefused(RequestErrorCode.INVALID_RANGE,
                               "group 0 is private")
        return start, start, (start[0], start[1] + 1)


class _Legacy(_History):
    """_FirstOnly through the private names."""

    def _fetch_range(self, session, msg):
        start, _, _ = super()._fetch_range(session, msg)
        if start[0] == 0:
            raise _FetchRefused(RequestErrorCode.INVALID_RANGE, "legacy")
        return start, start, (start[0], start[1] + 1)


class _Raises(_History):
    def fetch_range(self, session, msg):
        raise RuntimeError("bug in the override")


class _WholeGroup(_History):
    def fetch_range(self, session, msg):
        start, last, _ = super().fetch_range(session, msg)
        return start, last, (last[0], 0)


_TRACKS = {"plain": _History, "first": _FirstOnly, "legacy": _Legacy,
           "raises": _Raises, "whole": _WholeGroup}


@contextlib.asynccontextmanager
async def _fetcher(draft, use_quic):
    """Publish every track from a client; yield the server's session."""
    port = free_udp_port()
    got = asyncio.get_running_loop().create_future()

    async def on_namespace(session, msg):
        if not got.done():
            got.set_result(session)
        session.publish_namespace_ok(msg)

    server = MOQTServer(host="localhost", port=port, certificate=CERT,
                        private_key=KEY, path="/", use_quic=use_quic,
                        supported_drafts=draft)
    server.register_handler(MOQTMessageType.PUBLISH_NAMESPACE, on_namespace)
    handle = await server.serve()
    client = MOQTClient("localhost", port, path="/", use_quic=use_quic,
                        verify_tls=False, supported_drafts=draft)
    try:
        async with client.connect() as pub:
            await pub.client_session_init()
            for name, cls in _TRACKS.items():
                cls(pub, name).attach()
            await pub.publish_namespace(namespace=_NS, wait_response=True)
            yield await asyncio.wait_for(got, 3)
    finally:
        handle.close()


async def _fetch(srv, objects, name, start, end):
    """("ok", End Location, objects) or ("error", code, reason)."""
    try:
        ok = await asyncio.wait_for(srv.fetch(
            _NS, name, start_group=start[0], start_object=start[1],
            end_group=end[0], end_object=end[1], wait_response=True), 5)
    except MOQTRequestError as e:
        return ("error", int(e.error_code), e.reason)
    assert await srv.await_fetch_done(ok.request_id, timeout=5)
    return ("ok", (ok.largest_group_id, ok.largest_object_id),
            objects.get(ok.request_id, []))


def test_private_name_is_the_public_exception():
    assert _FetchRefused is FetchRefused


@pytest.mark.parametrize("draft", [16, 18, 20, 22])
@pytest.mark.parametrize("use_quic", [True, False], ids=["quic", "wt"])
async def test_fetch_range_override(use_quic, draft):
    async with _fetcher(draft, use_quic) as srv:
        objects = {}
        srv.on_fetch_object = lambda obj, _n, _ts, rid: objects.setdefault(
            rid, []).append((obj.group_id, obj.object_id))

        async def fetch(name, start, end):
            return await _fetch(srv, objects, name, start, end)

        assert await fetch("plain", (1, 1), (2, 2)) == (
            "ok", (2, 2), [(1, 1), (1, 2), (1, 3), (2, 0), (2, 1)])
        assert await fetch("first", (0, 0), (0, 3)) == (
            "error", _INVALID_RANGE, "group 0 is private")
        assert await fetch("legacy", (0, 0), (0, 3)) == (
            "error", _INVALID_RANGE, "legacy")
        assert (await fetch("raises", (1, 0), (1, 2)))[:2] == (
            "error", _INTERNAL_ERROR)
        whole = await fetch("whole", (1, 0), (1, 2))
        if draft >= 20:
            assert whole[:2] == ("error", _INTERNAL_ERROR)
        else:
            assert whole == ("ok", (1, 0), [(1, 0), (1, 1)])
        # The session serves on after the failed overrides.
        assert await fetch("first", (1, 1), (2, 2)) == ("ok", (1, 2), [(1, 1)])
        assert await fetch("legacy", (2, 0), (2, 3)) == ("ok", (2, 1), [(2, 0)])
