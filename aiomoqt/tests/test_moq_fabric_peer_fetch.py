"""MoQT sessions over moq-fabric node channels: FETCH and TRACK_STATUS to
another node, first over an in-memory channel link, then across a
transit node on localhost raw QUIC."""
import asyncio

import pytest

from aiomoqt.messages import RequestOk
from aiomoqt.messages.data import FetchObject
from aiomoqt.moq_fabric import peering as peering_mod
from aiomoqt.moq_fabric.channel import InChannel
from aiomoqt.moq_fabric.peering import PeerSessions
from aiomoqt.moq_fabric.qmux import (Preamble, RecordReader, Stream,
                                     TransportParameters, decode_preamble)
from aiomoqt.moq_fabric.wire import ChannelHeader, DataType
from aiomoqt.tests._certs import requires_certs
from aiomoqt.track import _largest_object_param
from aiomoqt.types import MOQTMessageType, MOQTRequestError

A, B = 0x0a0a0a0a0a0a0a0a, 0x0b0b0b0b0b0b0b0b
NS, NAME = ("peer", "fetch"), "t"
GROUPS, PER = 3, 5
_BASE_PORT = 33760


# -- an in-memory link between two nodes' channels ------------------------

class _In(InChannel):
    def __init__(self, out, header):
        self._out = out
        self.session_id, self.stream_id = 0, 0
        self.header = header
        self.on_data = self.on_reset = None
        self.ended = False
        self._held = []

    def stop(self):
        if not self.ended:
            self.ended = True
            asyncio.get_running_loop().call_soon(self._out._stopped)


class _Out:
    """A channel, delivered in order on the loop."""

    def __init__(self, src, dst, dtype):
        self.src, self.dst, self.dtype = src, dst, dtype
        self.ended = False
        self.on_stop = None
        self.bytes = bytearray()
        self.reset_code = None
        self._in = _In(self, ChannelHeader(dtype, 1, src.node_id, 1, 0))
        self._started = False

    def write(self, data, fin=False):
        if self.ended:
            return
        self.ended = fin
        self.bytes += data
        asyncio.get_running_loop().call_soon(self._deliver, bytes(data), fin)

    def reset(self, code=0):
        if not self.ended:
            self.ended = True
            self.reset_code = code
            asyncio.get_running_loop().call_soon(self._in._reset, code)

    def _deliver(self, data, fin):
        if not self._started:
            self._started = True
            take = self.dst.on_channel
            if take is None or not take(self._in):
                self._in.ended = True
                self._stopped()
                return
        self._in._data(data, fin)

    def _stopped(self):
        if not self.ended:
            self.ended = True
            if self.on_stop is not None:
                self.on_stop()


class _Channels:
    def __init__(self, node_id):
        self.node_id = node_id
        self.peer = None
        self.on_channel = None
        self.out = []

    def open(self, node_id, dtype, priority=1):
        if self.peer is None or node_id != self.peer.node_id:
            return None
        ch = _Out(self, self.peer, dtype)
        self.out.append(ch)
        return ch


class _Node:
    def __init__(self, node_id):
        self.node_id = node_id
        self.channels = _Channels(node_id)


def _pair(handlers, **kw):
    a, b = _Node(A), _Node(B)
    a.channels.peer, b.channels.peer = b.channels, a.channels
    return (PeerSessions(a, **kw), PeerSessions(b, handlers, **kw), a, b)


# -- an origin's handlers ---------------------------------------------------

def _objects(per=PER, size=50):
    return [FetchObject(group_id=g, subgroup_id=0, object_id=o,
                        publisher_priority=128,
                        payload=f"g{g}o{o}".encode() * size)
            for g in range(GROUPS) for o in range(per)]


class _Origin:
    """Serves FETCH with GROUPS groups of `per` objects; `per` large and a
    small window make one that runs long."""

    def __init__(self, per=PER, refuse=False):
        self.per, self.refuse = per, refuse
        self.fetches, self.statuses = [], []
        self.done = asyncio.Event()

    async def fetch(self, session, msg):
        self.fetches.append(msg)
        if self.refuse:
            session.fetch_error(request_id=msg.request_id, error_code=0x10,
                                reason="no such track")
            return
        session.fetch_ok(request_id=msg.request_id,
                         largest_group_id=GROUPS - 1,
                         largest_object_id=self.per)
        try:
            await session.serve_fetch(msg.request_id, _objects(self.per))
        finally:
            self.done.set()

    async def track_status(self, session, msg):
        self.statuses.append(msg)
        session._send_reply(msg.request_id, RequestOk(
            request_id=msg.request_id,
            parameters=_largest_object_param(session, (GROUPS - 1, PER - 1)),
            track_properties={}), fin=True)

    def handlers(self):
        return {MOQTMessageType.FETCH: self.fetch,
                MOQTMessageType.TRACK_STATUS: self.track_status}


async def _fetch(session, timeout=5.0):
    got = []
    session.on_fetch_object = lambda obj, size, ts, rid: got.append(obj)
    req = session.fetch(namespace=NS, track_name=NAME, start_group=0,
                        end_group=GROUPS - 1, end_object=0)
    await session._await_response(req.request_id, timeout=timeout)
    assert await session.await_fetch_done(req.request_id, timeout=timeout)
    return got


def _frames(data: bytes):
    pre, n = decode_preamble(data)
    return pre, RecordReader().push(data[n:])


async def _until(predicate, timeout=5.0):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


# -- in memory ----------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("draft", [18, 22])
async def test_fetch_and_track_status(draft):
    origin = _Origin()
    client, server, a, b = _pair(origin.handlers())
    client.client_draft = draft
    session = await client.session(B)
    assert session is not None and session.fabric_node == B
    got = await _fetch(session)
    assert [(o.group_id, o.object_id) for o in got] == [
        (g, o) for g in range(GROUPS) for o in range(PER)]
    assert bytes(got[-1].payload) == f"g{GROUPS - 1}o{PER - 1}".encode() * 50
    req = session.track_status(NS, NAME)
    ok = await session._await_response(req.request_id, timeout=5)
    assert isinstance(ok, RequestOk)
    # Every request to the node shares the session.
    assert await client.session(B) is session
    assert len(await _fetch(session)) == GROUPS * PER
    assert (client.opened, server.served) == (1, 1)
    (served,) = server._sessions.values()
    assert served.moqt.fabric_node == A
    assert served.moqt.negotiated_draft == draft


@pytest.mark.asyncio
async def test_channel_format():
    origin = _Origin()
    client, server, a, b = _pair(origin.handlers())
    session = await client.session(B)
    await _fetch(session)
    ctl, = [c for c in a.channels.out
            if c.dtype == DataType.CONTROL_SIGNALING]
    pre, frames = _frames(bytes(ctl.bytes))
    assert pre == Preamble(True, True, 0, 0xff000012)
    assert isinstance(frames[0], TransportParameters)
    sids = [f.stream_id for f in frames if isinstance(f, Stream)]
    # SETUP on the client's control stream 2, FETCH on request stream 0.
    assert sids[:2] == [2, 0]
    ctl_b, = [c for c in b.channels.out
              if c.dtype == DataType.CONTROL_SIGNALING]
    pre, frames = _frames(bytes(ctl_b.bytes))
    assert pre == Preamble(False, True, 0, 0xff000012)
    assert isinstance(frames[0], TransportParameters)
    assert [f.stream_id for f in frames if isinstance(f, Stream)][:2] == [
        3, 0]
    data, = [c for c in b.channels.out
             if c.dtype == DataType.FETCH_NEW_STREAM]
    pre, n = decode_preamble(bytes(data.bytes))
    assert pre == Preamble(False, False, 0, 0xff000012, 7)


@pytest.mark.asyncio
async def test_refused_fetch():
    client, server, a, b = _pair(_Origin(refuse=True).handlers())
    session = await client.session(B)
    req = session.fetch(namespace=NS, track_name=NAME, end_group=1)
    with pytest.raises(MOQTRequestError) as e:
        await session._await_response(req.request_id, timeout=5)
    assert e.value.response is not None
    assert not [c for c in b.channels.out
                if c.dtype == DataType.FETCH_NEW_STREAM]


@pytest.mark.asyncio
async def test_cancel_reaches_the_origin(monkeypatch):
    monkeypatch.setattr(peering_mod, "STREAM_WINDOW", 8192)
    origin = _Origin(per=1000)
    client, server, a, b = _pair(origin.handlers())
    session = await client.session(B)
    got = []
    session.on_fetch_object = lambda obj, size, ts, rid: got.append(obj)
    req = session.fetch(namespace=NS, track_name=NAME, end_group=GROUPS)
    await session._await_response(req.request_id, timeout=5)
    await _until(lambda: len(got) >= 5)
    session.cancel_fetch(req.request_id)
    await asyncio.wait_for(origin.done.wait(), 5)
    data, = [c for c in b.channels.out
             if c.dtype == DataType.FETCH_NEW_STREAM]
    await _until(lambda: data.ended)
    assert data.reset_code is not None
    assert len(got) < GROUPS * 1000
    # Only the origin's control stream is still open.
    (served,) = server._sessions.values()
    assert list(served._send) == [served._control_uni]


@pytest.mark.asyncio
async def test_flow_control_waits_for_credit(monkeypatch):
    monkeypatch.setattr(peering_mod, "STREAM_WINDOW", 1024)
    client, server, a, b = _pair(_Origin().handlers())
    session = await client.session(B)
    assert len(await _fetch(session)) == GROUPS * PER
    data, = [c for c in b.channels.out
             if c.dtype == DataType.FETCH_NEW_STREAM]
    assert len(data.bytes) > 2 * 1024


@pytest.mark.asyncio
@pytest.mark.parametrize("scope, draft", [(5, 18), (0, 16)])
async def test_another_scope_or_draft_is_refused(scope, draft):
    origin = _Origin()
    client, server, a, b = _pair(origin.handlers())
    server.scope = 0
    client.scope, client.client_draft = scope, draft
    assert await asyncio.wait_for(client.session(B, timeout=2), 3) is None
    assert server.refused == 1 and not server._sessions
    assert not client._sessions


@pytest.mark.asyncio
async def test_no_route():
    client, server, a, b = _pair(_Origin().handlers())
    assert await client.session(0x0c) is None


@pytest.mark.asyncio
async def test_lost_control_channel_fails_open_fetches(monkeypatch):
    monkeypatch.setattr(peering_mod, "STREAM_WINDOW", 8192)
    origin = _Origin(per=1000)
    client, server, a, b = _pair(origin.handlers())
    session = await client.session(B)
    req = session.fetch(namespace=NS, track_name=NAME, end_group=GROUPS)
    await session._await_response(req.request_id, timeout=5)
    ctl, = [c for c in a.channels.out
            if c.dtype == DataType.CONTROL_SIGNALING]
    ctl.reset(0)
    await asyncio.wait_for(origin.done.wait(), 5)
    await asyncio.wait_for(session.async_closed(), 5)
    assert not await session.await_fetch_done(req.request_id, timeout=1)
    await _until(lambda: not client._sessions and not server._sessions)
    # The next request opens a new session.
    again = await client.session(B)
    assert again is not None and again is not session


@pytest.mark.asyncio
async def test_idle_client_session_closes(monkeypatch):
    monkeypatch.setattr(peering_mod, "CLIENT_IDLE_S", 0.2)
    client, server, a, b = _pair(_Origin().handlers())
    session = await client.session(B)
    await _fetch(session)
    await asyncio.wait_for(session.async_closed(), 3)
    await _until(lambda: not client._sessions and not server._sessions)
    assert (await client.session(B)) is not session


@pytest.mark.asyncio
async def test_close_ends_every_session():
    client, server, a, b = _pair(_Origin().handlers())
    session = await client.session(B)
    client.close()
    await asyncio.wait_for(session.async_closed(), 3)
    await _until(lambda: not server._sessions)


# -- localhost raw QUIC, across a transit node ----------------------------

@requires_certs
@pytest.mark.asyncio
async def test_across_a_transit_node():
    from aiomoqt.tests.test_moq_fabric_transit import _dial, _listen
    port = _BASE_PORT
    t = _listen(port, "T", transit=True)
    a = _dial([port], "A", transit=True)
    b = _dial([port], "B", transit=True)
    async with t, a, b:
        await _until(lambda: len(t.connected()) == 2
                     and a.connected() and b.connected()
                     and b.node_id in a.connected()[0].nodes)
        origin = _Origin()
        client = PeerSessions(a)
        server = PeerSessions(b, origin.handlers())
        session = await client.session(b.node_id)
        assert session is not None
        assert len(await _fetch(session)) == GROUPS * PER
        req = session.track_status(NS, NAME)
        assert isinstance(await session._await_response(
            req.request_id, timeout=5), RequestOk)
        assert t.transit.channels >= 3 and t.transit.channels_refused == 0
        assert (a.channels.opened, b.channels.accepted) == (1, 1)
        client.close()
        await asyncio.wait_for(session.async_closed(), 3)
        await _until(lambda: not server._sessions)
        assert not any(s.bad_data for n in (t, a, b)
                       for s in n.sessions.values())
