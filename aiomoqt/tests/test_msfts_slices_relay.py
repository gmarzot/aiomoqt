"""MSFTS slice subgroups through the interop relay: pub_media
--msfts-subgroup-ms to sub_media byte for byte; two sliced tracks on one
session, a slice reset by the publisher's delivery timeout lost alone or
repaired by FETCH, a delayed one kept behind a reset one; two publishers
merged, one joining ahead partway into a group."""
import asyncio
import contextlib
import time

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.server import MOQTServer
from aiomoqt.messages import SubgroupHeader
from aiomoqt.types import MOQTMessageType, StreamResetCode
from aiomoqt.tests._certs import CERT, KEY
from aiomoqt.media.msfts import MsftsTrackSubscriber, TS_PACKET
from aiomoqt.track import PublishedTrack
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.tools import pub_media, sub_media
from aiomoqt.tests._certs import requires_certs
from aiomoqt.tests.test_delivery_timeout import _stall_once
from aiomoqt.tests.test_msfts import _ffmpeg_mpeg2
from aiomoqt.tests.test_msfts_tools import _past_catalog_psi
from aiomoqt.tests.test_pub_media_frindell import _argv
from aiomoqt.tests.test_pub_media_mtt import _paced_fifo
from aiomoqt.tests.test_pub_media_service import _serve, _stop, _until, _url
from aiomoqt.tests import test_relay_forwarding as rf

_PORT = 38200
_TRANSPORTS = pytest.mark.parametrize('use_quic', [True, False],
                                      ids=['quic', 'wt'])
_DRAFTS = pytest.mark.parametrize('draft', [18, 22])


@requires_certs
@_DRAFTS
@_TRANSPORTS
async def test_sliced_ts_round_trips_byte_for_byte(monkeypatch, tmp_path,
                                                   draft, use_quic):
    data = _ffmpeg_mpeg2(tmp_path / 'cbr.ts', seconds=4)
    out = tmp_path / 'out.ts'
    port = _PORT + 2 * (draft == 22) + (not use_quic)
    url = _url(port, use_quic)
    ns = f'slices/{port}'
    seen = set()
    orig = MsftsTrackSubscriber._on_object

    def spy(self, msg, size, recv_us, group_id, subgroup_id):
        seen.add((group_id, subgroup_id))
        orig(self, msg, size, recv_us, group_id, subgroup_id)
    monkeypatch.setattr(MsftsTrackSubscriber, '_on_object', spy)
    pub_args = _argv(monkeypatch, 'pub_media', url, '-k', '--draft',
                     str(draft), '-t', '20', '--pub-ns', '-N', ns, '--stats',
                     '0', '--ts', _paced_fifo(tmp_path, data, 4), '--msfts',
                     '--msfts-subgroup-ms', '100')
    sub_args = _argv(monkeypatch, 'sub_media', url, '-k', '--draft',
                     str(draft), '-N', ns, '--ts-out', str(out), '-t', '30')
    srv, handle = await _serve(port, use_quic, draft)
    try:
        pub = asyncio.ensure_future(pub_media.run(pub_args))
        await _until(lambda: relay._announced or pub.done(), 10)
        sub = asyncio.ensure_future(sub_media.run(sub_args))
        await asyncio.wait_for(pub, 35)
        await asyncio.sleep(0.5)
        sub.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            assert await sub == 0
    finally:
        await _stop(srv, handle)
    got = out.read_bytes()
    assert got, "no objects delivered"
    assert data.endswith(_past_catalog_psi(got, data))
    # Subgroups past 0 crossed the relay: several per group.
    groups = {g for g, _ in seen}
    assert len(seen) >= 5 * len(groups), sorted(seen)


# -- two sliced tracks on one session ------------------------------------

_NS = 'slices/two'
_GROUPS = 20
_PER_GROUP = 10
_SLICE = 5


def _payload(g, o):
    return b'\x47' + bytes([g, o]) + bytes(TS_PACKET - 3)


class _Sliced(PublishedTrack):
    """_GROUPS groups of _PER_GROUP objects, a subgroup every _SLICE."""

    async def produce(self, out):
        for g in range(_GROUPS):
            for o in range(_PER_GROUP):
                start = o and o % _SLICE == 0
                if start:
                    await out.write(g, o, _payload(g, o), subgroup_start=True)
                else:
                    await out.write(g, o, _payload(g, o),
                                    group_start=o == 0)
                await asyncio.sleep(0.01)


async def _two_tracks(port, use_quic, draft, repair=False):
    """Both tracks pushed through the relay and received on one session,
    the publisher's writes held 0.3 s under a 100 ms delivery timeout;
    returns each track's (subscriber, objects released in order)."""
    srv, handle = await _serve(port, use_quic, draft)
    names = ('a', 'b')
    got = {n: [] for n in names}
    subs = {}
    try:
        async with contextlib.AsyncExitStack() as stack:
            pc = MOQTClient('localhost', port, path='/', use_quic=use_quic,
                            verify_tls=False, supported_drafts=draft)
            ps = await stack.enter_async_context(pc.connect())
            await ps.client_session_init()
            for n in names:
                t = _Sliced(ps, _NS, n, object_size=TS_PACKET,
                            fetch_history_bytes=1 << 20)
                t.object_delivery_timeout = 100
                t.attach()
            await ps.publish_namespace(namespace=_NS, wait_response=True)
            sc = MOQTClient('localhost', port, path='/', use_quic=use_quic,
                            verify_tls=False, supported_drafts=draft)
            ss = await stack.enter_async_context(sc.connect())
            await ss.client_session_init()
            _stall_once(ps, after=24, seconds=0.3)
            for n in names:
                subs[n] = MsftsTrackSubscriber(
                    ss, _NS, n, repair_s=2.0 if repair else 0.0,
                    on_frame=lambda f, g, o, n=n: got[n].append(
                        (g, o, bytes(f.payload))))
                await subs[n].subscribe()
            total = _GROUPS * _PER_GROUP
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if all(len(v) >= total or (not repair and v
                                           and v[-1][:2] == (_GROUPS - 1,
                                                             _PER_GROUP - 1))
                       for v in got.values()):
                    break
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.6)
    finally:
        await _stop(srv, handle)
    return {n: (subs[n], got[n]) for n in names}


@requires_certs
@_DRAFTS
@_TRANSPORTS
async def test_a_timed_out_slice_is_lost_alone(draft, use_quic):
    port = _PORT + 10 + 2 * (draft == 22) + (not use_quic)
    res = await _two_tracks(port, use_quic, draft, repair=False)
    every = [(g, o) for g in range(_GROUPS) for o in range(_PER_GROUP)]
    lost_any = False
    for n, (sub, got) in res.items():
        locs = [(g, o) for g, o, _p in got]
        assert locs, f"{n}: no objects delivered"
        assert locs == sorted(set(locs)), n
        assert all(p == _payload(g, o) for g, o, p in got)
        missing = sorted(set(every) - set(locs))
        lost_any |= bool(missing)
        # What is lost is the tail of a slice: from a missing object to
        # its slice's end.
        for g, o in missing:
            end = (o // _SLICE + 1) * _SLICE
            assert all((g, k) in missing for k in range(o, end)), (n, g, o)
        assert sub.sliced and sub.order.late == 0
        # Delivery went on after the loss, the last group whole.
        assert all((_GROUPS - 1, o) in locs for o in range(_PER_GROUP)), n
    assert lost_any, "the stall cost nothing; the test proves nothing"


@requires_certs
@_DRAFTS
@_TRANSPORTS
async def test_a_timed_out_slice_is_not_repaired(draft, use_quic):
    """A slice the subscriber sees reset with DELIVERY_TIMEOUT is too late
    to FETCH: it is cut. A gap it cannot attribute may be FETCHed. The
    rest arrives in order, byte-exact."""
    port = _PORT + 20 + 2 * (draft == 22) + (not use_quic)
    server = MOQTServer(host='localhost', port=port, certificate=CERT,
                        private_key=KEY, path='/', use_quic=use_quic,
                        supported_drafts=draft)
    rx = {}

    async def on_publish_namespace(session, msg):
        rx['session'] = session
        session.publish_namespace_ok(msg)
    server.register_handler(MOQTMessageType.PUBLISH_NAMESPACE,
                            on_publish_namespace)
    handle = await server.serve()
    names = ('a', 'b')
    got = {n: [] for n in names}
    resets = {n: [] for n in names}
    spans = {n: [] for n in names}
    subs = {}
    last = [(_GROUPS - 1, o) for o in range(_PER_GROUP)]
    try:
        client = MOQTClient('localhost', port, path='/', use_quic=use_quic,
                            verify_tls=False, supported_drafts=draft)
        async with client.connect() as ps:
            await ps.client_session_init()
            for n in names:
                t = _Sliced(ps, _NS, n, object_size=TS_PACKET,
                            fetch_history_bytes=1 << 20)
                t.object_delivery_timeout = 100
                t.attach()
            await ps.publish_namespace(namespace=_NS, wait_response=True)
            _stall_once(ps, after=24, seconds=0.3)
            fetch = rx['session'].fetch

            def recorded(namespace, track, **kw):
                spans[track].append((kw['start_group'], kw['start_object'],
                                     kw['end_group'], kw['end_object']))
                return fetch(namespace, track, **kw)
            rx['session'].fetch = recorded
            for n in names:
                sub = subs[n] = MsftsTrackSubscriber(
                    rx['session'], _NS, n, repair_s=2.0,
                    on_frame=lambda f, g, o, n=n: got[n].append(
                        (g, o, bytes(f.payload))))
                ended = sub._stream_ended

                def note(g, sg, clean=True, reset_code=0, n=n, ended=ended):
                    if not clean:
                        resets[n].append((g, sg, reset_code))
                    ended(g, sg, clean, reset_code)
                sub._stream_ended = note
                await sub.subscribe()
            deadline = time.monotonic() + 20
            while (any([(g, o) for g, o, _ in got[n][-_PER_GROUP:]] != last
                       for n in names)
                   and time.monotonic() < deadline):
                await asyncio.sleep(0.05)
    finally:
        handle.close()
    for n in names:
        sub = subs[n]
        locs = [(g, o) for g, o, _ in got[n]]
        dt = [(g, sg) for g, sg, c in resets[n]
              if c == StreamResetCode.DELIVERY_TIMEOUT]
        state = dict(track=n, got=len(locs), resets=resets[n],
                     spans=spans[n], late=sub.order.late,
                     skipped=sub.order.skipped)
        assert sub.sliced and (dt or spans[n]), state
        assert sub.resets == len(resets[n]), state
        for g, sg in dt:
            assert not any(
                (fg, fo) <= (g, sg) and (g < lg or (g == lg and (
                    not eo or sg < eo))) for fg, fo, lg, eo in spans[n]), state
        assert locs == sorted(set(locs)) and locs[-_PER_GROUP:] == last, state
        assert all(p == _payload(g, o) for g, o, p in got[n]), state


class _ResetAndDelayed(PublishedTrack):
    """Groups of 12 objects in slices at 0, 4 and 8: slice 0 is reset
    after object 1, and slice 4 is sent last."""

    groups = 8

    async def generate(self, session, track_alias):
        async def write(g, sg, oids, end=False):
            sid = await session.open_uni_stream()
            hdr = SubgroupHeader(
                track_alias=track_alias, group_id=g, subgroup_id=sg,
                publisher_priority=128, extensions_present=True,
                prof=session._profile)
            session.stream_write(sid, hdr.serialize().data)
            for o in oids:
                session.stream_write(sid, hdr.next_object(
                    payload=_payload(g, o), object_id=o).data,
                    end_stream=end and sg != 8 and o == oids[-1])
            if end and sg == 8:
                session.stream_write(sid, hdr.end_group(object_id=12).data,
                                     end_stream=True)
            return sid
        for g in range(self.groups):
            first = await write(g, 0, (0, 1))
            await write(g, 8, range(8, 12), end=True)
            await asyncio.sleep(0.04)
            session.stream_reset(first, StreamResetCode.DELIVERY_TIMEOUT)
            await asyncio.sleep(0.04)
            await write(g, 4, range(4, 8), end=True)
            await asyncio.sleep(0.02)
        await asyncio.sleep(1.0)


@requires_certs
@_DRAFTS
@_TRANSPORTS
async def test_a_delayed_slice_behind_a_reset_one_is_delivered(draft,
                                                               use_quic):
    """With a receiver deadline only what the reset took is missing, on
    two tracks of one session."""
    port = _PORT + 40 + 2 * (draft == 22) + (not use_quic)
    server = MOQTServer(host='localhost', port=port, certificate=CERT,
                        private_key=KEY, path='/', use_quic=use_quic,
                        supported_drafts=draft)
    names = ('a', 'b')
    got = {n: [] for n in names}
    subs = {}
    ready = asyncio.get_running_loop().create_future()

    async def on_publish_namespace(session, msg):
        session.publish_namespace_ok(msg)
        ready.set_result(session)
    server.register_handler(MOQTMessageType.PUBLISH_NAMESPACE,
                            on_publish_namespace)
    handle = await server.serve()
    want = [(g, o) for g in range(_ResetAndDelayed.groups)
            for o in range(12) if o not in (2, 3)]
    try:
        client = MOQTClient('localhost', port, path='/', use_quic=use_quic,
                            verify_tls=False, supported_drafts=draft)
        async with client.connect() as ps:
            await ps.client_session_init()
            for n in names:
                _ResetAndDelayed(ps, _NS, n, object_size=TS_PACKET).attach()
            await ps.publish_namespace(namespace=_NS, wait_response=True)
            rx = await asyncio.wait_for(ready, 5)
            for n in names:
                subs[n] = MsftsTrackSubscriber(
                    rx, _NS, n, deadline_s=0.4,
                    on_frame=lambda f, g, o, n=n: got[n].append(
                        (g, o, bytes(f.payload))))
                # Slice 8 can arrive first: the order would start there.
                subs[n].order.start_at(0, 0)
                await subs[n].subscribe()
            deadline = time.monotonic() + 15
            while (any(len(got[n]) < len(want) for n in names)
                   and time.monotonic() < deadline):
                await asyncio.sleep(0.05)
    finally:
        handle.close()
    for n in names:
        assert [(g, o) for g, o, _p in got[n]] == want, n
        assert all(p == _payload(g, o) for g, o, p in got[n]), n
        order = subs[n].order
        assert subs[n].resets == _ResetAndDelayed.groups, n
        assert (order.late, order.skipped_objects) == (
            0, 2 * _ResetAndDelayed.groups), n


# -- two publishers ---------------------------------------------------------

class _ClockedSlices(rf._Clocked):
    """_Clocked in two subgroups per group, 0-1 and 2-3; a publisher
    `joining` sends only the second subgroup of its first group."""

    joining = False

    async def generate(self, session, track_alias):
        from aiomoqt.types import SUBGROUP_ID_FIRST_OBJ
        loop = asyncio.get_running_loop()
        sub = self._sub_for(session)
        start = self.epoch + self.lag
        group = max(1, int((loop.time() - start) / rf._MP_PERIOD) + 1)
        first = True
        while not sub.done and relay._session_live(session):
            await asyncio.sleep(max(0.0, start + group * rf._MP_PERIOD
                                    - loop.time()))
            if sub.done or not relay._session_live(session):
                return
            if not sub.forward:
                group += 1
                continue
            try:
                for sg in (0, 2):
                    if first and self.joining and sg == 0:
                        continue
                    sid = await session.open_uni_stream()
                    hdr = SubgroupHeader(
                        track_alias=track_alias, group_id=group,
                        subgroup_id=sg, publisher_priority=128,
                        extensions_present=True, prof=session._profile,
                        subgroup_id_mode=SUBGROUP_ID_FIRST_OBJ)
                    session.stream_write(sid, hdr.serialize().data)
                    for i in (sg, sg + 1):
                        buf = hdr.next_object(
                            payload=b'%d.%d' % (group, i), object_id=i)
                        await session.stream_write_drain(
                            sid, buf.data, end_stream=i == sg + 1)
            except Exception:
                return
            first = False
            self._largest = (group, rf._MP_OBJECTS - 1)
            group += 1


@requires_certs
@_DRAFTS
@_TRANSPORTS
async def test_publishers_merge_slices_one_joining_ahead_midgroup(
        draft, use_quic):
    port = _PORT + 30 + 2 * (draft == 22) + (not use_quic)
    rf._reset_relay_state()
    srv = relay._build_server('localhost', port, CERT, KEY,
                              use_quic=use_quic, draft=draft)
    handle = await srv.serve()
    epoch = asyncio.get_running_loop().time()
    pubs = []
    try:
        # The first publisher a third of a group behind the second.
        pubs.append(await rf._mp_pusher(port, use_quic, draft, epoch,
                                        lag=rf._MP_PERIOD / 3,
                                        cls=_ClockedSlices))
        await rf.until_published(rf._MP_NS, rf._MP_TRACKS)
        async with contextlib.AsyncExitStack() as stack:
            rx = rf._MpRx()
            await rx.subscribe(port, use_quic, draft, stack)
            assert await rf._until(lambda: all(rx.groups(n) >= 4
                                               for n in rf._MP_TRACKS))
            joined_at = max(g for objs in rx.objects.values()
                            for g, _sg, _o in objs)
            _ClockedSlices.joining = True
            try:
                pubs.append(await rf._mp_pusher(port, use_quic, draft, epoch,
                                                cls=_ClockedSlices))
                assert await rf._until(lambda: all(
                    len(t.standby) == 1 for t in rf._mp_tracks()))
            finally:
                _ClockedSlices.joining = False
            assert await rf._until(lambda: all(
                t.merge.copies for t in rf._mp_tracks()))
            seen = {n: rx.groups(n) for n in rf._MP_TRACKS}
            assert await rf._until(lambda: all(rx.groups(n) >= seen[n] + 6
                                               for n in rf._MP_TRACKS))
            rx.assert_clean()
            rx.assert_complete_after(joined_at)
            # The publisher ahead carries what follows its join.
            for t in rf._mp_tracks():
                assert any(s.won for k, s in t.merge.feeds.items()
                           if k is not None), t.merge.feeds
    finally:
        for cm, _s, _t in pubs:
            await cm.__aexit__(None, None, None)
        handle.close()
        rf._reset_relay_state()
