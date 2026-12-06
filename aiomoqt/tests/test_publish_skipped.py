"""PUBLISH_SKIPPED (d22 §3.6.3): a track the publisher will not PUBLISH under
a SUBSCRIBE_TRACKS is subscribed explicitly, with the request's parameters,
or by the request's on_skipped callback. Two tracks on one session, over raw
QUIC and WebTransport."""
import asyncio
import contextlib

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.delivery import StreamMapping
from aiomoqt.messages import PublishBlocked
from aiomoqt.server import MOQTServer
from aiomoqt.track import PublishedTrack
from aiomoqt.types import D18MessageType

from aiomoqt.tests._certs import CERT, KEY, requires_certs

pytestmark = requires_certs

_BASE_PORT = 37240
_DRAFTS = (20, 22)
_PREFIX = (b"skip", b"me")
_TRACKS = ((b"a",), b"t1"), ((b"b", b"c"), b"t2")


def _cases():
    return pytest.mark.parametrize(
        "draft, use_quic", [(d, q) for d in _DRAFTS for q in (True, False)],
        ids=[f"d{d}-{'quic' if q else 'wt'}" for d in _DRAFTS
             for q in (True, False)])


def _port(offset, draft, use_quic):
    return _BASE_PORT + offset + 2 * _DRAFTS.index(draft) + (not use_quic)


class _Objects(PublishedTrack):
    mapping = StreamMapping.PER_GROUP

    async def produce(self, out):
        name = self.trackname
        await out.write(0, 0, name + b".0", group_start=True)
        await out.write(0, 1, name + b".1")
        await asyncio.Event().wait()


async def _on_tracks(session, msg):
    session.subscribe_tracks_ok(msg)
    for suffix, name in _TRACKS:
        session._send_on_request_stream(
            msg.request_id,
            PublishBlocked(namespace_suffix=suffix, track_name=name))


@contextlib.asynccontextmanager
async def _peers(port, use_quic, draft):
    """Yields the client session; the server serves _TRACKS and answers
    SUBSCRIBE_TRACKS with PUBLISH_SKIPPED for each."""
    def _serve(session):
        for suffix, name in _TRACKS:
            _Objects(session, _PREFIX + suffix, name).attach()

    server = MOQTServer(host="localhost", port=port, certificate=CERT,
                        private_key=KEY, path="/", use_quic=use_quic,
                        supported_drafts=draft)
    server.register_handler(D18MessageType.SUBSCRIBE_TRACKS, _on_tracks)
    server.register_session_handler(_serve)
    handle = await server.serve()
    try:
        client = MOQTClient("localhost", port, path="/", use_quic=use_quic,
                            verify_tls=False, supported_drafts=draft)
        async with client.connect() as rx:
            await rx.client_session_init()
            yield rx
    finally:
        handle.close()


async def _until(cond):
    for _ in range(250):
        if cond():
            return
        await asyncio.sleep(0.02)


_WANT = {b"t1": [b"t1.0", b"t1.1"], b"t2": [b"t2.0", b"t2.1"]}


@_cases()
async def test_a_skipped_track_is_subscribed_explicitly(draft, use_quic):
    async with _peers(_port(0, draft, use_quic), use_quic, draft) as rx:
        got = {}
        rx.on_object_received = (
            lambda m, *_: got.setdefault(bytes(m.payload)[:2], []).append(
                bytes(m.payload)))
        await rx.subscribe_tracks(_PREFIX, wait_response=True)
        await _until(lambda: got == _WANT)
        assert got == _WANT
        assert rx._close_err is None


@_cases()
async def test_on_skipped_subscribes_instead(draft, use_quic):
    async with _peers(_port(10, draft, use_quic), use_quic, draft) as rx:
        skipped, got, unrouted = [], {}, []

        async def on_skipped(ns, name):
            skipped.append((ns, name))
            await rx.subscribe(
                ns, name, wait_response=True,
                on_object=lambda m, *_: got.setdefault(name, []).append(
                    bytes(m.payload)))
        rx.on_object_received = lambda m, *_: unrouted.append(m)
        await rx.subscribe_tracks(_PREFIX, wait_response=True,
                                  on_skipped=on_skipped)
        await _until(lambda: got == _WANT)
        assert got == _WANT and not unrouted
        assert sorted(skipped) == sorted(
            (_PREFIX + suffix, name) for suffix, name in _TRACKS)
        assert rx._close_err is None
