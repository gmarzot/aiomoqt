"""sub_media --repair on LOC tracks through one relay, the in-process
interop relay: two tracks on one session with a group dropped on
arrival are repaired through the single relay feed, every object
delivered once; without --repair the tracks stay on the direct path and
the group is lost. --on-done resubscribe goes through the same feed."""
import asyncio
import sys

import pytest

from aiomoqt.media import MediaSubscriber
from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._procs import free_udp_port
from aiomoqt.tests.test_sub_media_ha import (
    _each_once_to_the_end, _frames, _loc_objects, _LocPublisher,
    _media_feeds, _until, _url,
)
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.tools import sub_media

_NAMES = ['v', 'a']
_GROUPS = 12
_LOST_GROUP = 4
_CASES = pytest.mark.parametrize('draft, use_quic', [
    (20, True), (20, False), (22, True), (22, False),
], ids=['d20-quic', 'd20-wt', 'd22-quic', 'd22-wt'])


class _DropGroup:
    """Drops every live object of `group` of sub_media's media tracks as
    its session receives it, ahead of any repair; FETCHed ones pass."""

    def __init__(self, monkeypatch, group):
        self.group = group
        self.dropped = set()
        self.subs = []
        start = MediaSubscriber.start

        async def started(sub, *a, **kw):
            self.subs.append(sub)
            self._wrap(sub)
            return await start(sub, *a, **kw)
        monkeypatch.setattr(MediaSubscriber, 'start', started)

    def _wrap(self, sub):
        session = sub.session
        lookup = session._object_cb

        def object_cb(alias):
            cb = lookup(alias)
            name = next((n for n, t in sub.tracks.items()
                         if t.track_alias == alias), None)
            if cb is None or name is None:
                return cb

            def drop(msg, size, recv_us, group_id, subgroup_id):
                if group_id == self.group:
                    self.dropped.add((name, group_id, msg.object_id))
                    return
                cb(msg, size, recv_us, group_id, subgroup_id)
            return drop
        session._object_cb = object_cb


async def _serve(port, use_quic, draft):
    relay._announced.clear()
    relay._tracks.clear()
    server = relay._build_server('127.0.0.1', port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    return server, await server.serve()


async def _stop(server, handle):
    await server.close_sessions()
    handle.close()
    relay._announced.clear()
    relay._tracks.clear()


def _last_in(frame_log, objects):
    """Each track's last object is in the frame log."""
    last = objects[-1][:2]
    if not frame_log.exists():
        return False
    got = {(f['track'], f['group'], f['object']) for f in _frames(frame_log)}
    return all((n, *last) in got for n in _NAMES)


async def _run(monkeypatch, tmp_path, draft, use_quic, ns, extra,
               during=None):
    """Both LOC tracks through the relay to sub_media with `extra` flags,
    stopped once each track's last object is in: (exit code, frame log,
    objects published). `during(task)` is awaited once sub_media starts."""
    objects = _loc_objects(_GROUPS)
    frame_log = tmp_path / 'frames.jsonl'
    port = free_udp_port()
    url = _url(port, use_quic)
    server, handle = await _serve(port, use_quic, draft)
    pub = sub = None
    try:
        pub = _LocPublisher(ns, _NAMES, [url], draft, use_quic, objects)
        await pub.connect(0)
        monkeypatch.setattr(sys, 'argv', [
            'sub_media', url, '-k', '--draft', str(draft), '-N', ns,
            '--out', str(tmp_path / 'out'), '--frame-log', str(frame_log),
            *extra])
        sub = asyncio.ensure_future(sub_media.run(sub_media.parse_args()))
        if during is not None:
            await during(sub)
        await _until(lambda: _last_in(frame_log, objects) or sub.done(),
                     20, "each track's last object")
        await asyncio.sleep(0.3)
        sub.cancel()
        rc = await asyncio.wait_for(sub, 10)
    finally:
        if sub is not None and not sub.done():
            sub.cancel()
            await asyncio.gather(sub, return_exceptions=True)
        if pub is not None:
            await pub.close()
        await _stop(server, handle)
    return rc, _frames(frame_log), objects


@requires_certs
@_CASES
@pytest.mark.parametrize('repair', [True, False], ids=['repair', 'direct'])
async def test_a_dropped_group_is_repaired_through_one_relay(
        monkeypatch, capsys, tmp_path, draft, use_quic, repair):
    """--repair: both tracks go through the relay feed, the dropped group
    is FETCHed and every object from the first arrives once, in order.
    Without it the tracks stay on their own subscriptions and the group
    is lost."""
    made = _media_feeds(monkeypatch)
    drop = _DropGroup(monkeypatch, _LOST_GROUP)
    rc, frames, objects = await _run(
        monkeypatch, tmp_path, draft, use_quic, f'repair/{draft}',
        ['--repair', '1500'] if repair else [])
    err = capsys.readouterr().err
    assert rc == 0, err
    lost = {(n, g, o) for n in _NAMES for g, o, _, _ in objects
            if g == _LOST_GROUP}
    # Its end-of-group marker too.
    assert lost <= drop.dropped, sorted(lost - drop.dropped)
    (sub,) = drop.subs
    feeds = made[0]
    got = [(f['track'], f['group'], f['object']) for f in frames]
    if repair:
        assert sub.feeds is feeds and set(feeds.tracks) == set(_NAMES), err
        r = feeds.repairs()
        assert r['fetches'] >= len(_NAMES), r
        assert r['objects'] >= len(lost), r
        assert (f"  repair: {r['fetches']} FETCHes, {r['objects']} objects, "
                f"{r['expired']} expired, {r['skipped']} skipped") in err, err
        _each_once_to_the_end(frames, _NAMES, objects)
        for n in _NAMES:
            mine = [(g, o) for t, g, o in got if t == n]
            assert mine == sorted(mine), n
    else:
        assert sub.feeds is None and not feeds.tracks, err
        assert "  repair: " not in err, err
        assert not lost & set(got), sorted(lost & set(got))
        for n in _NAMES:
            assert [k for k in got if k[0] == n], n


@requires_certs
@pytest.mark.parametrize('draft, use_quic', [(20, True), (22, False)],
                         ids=['d20-quic', 'd22-wt'])
async def test_too_far_behind_resubscribes_through_the_feed(
        monkeypatch, capsys, tmp_path, draft, use_quic):
    """--repair --on-done resubscribe: the relay ends one track with
    TOO_FAR_BEHIND; the feed subscribes it again and it goes on to the
    last object."""
    made = _media_feeds(monkeypatch)
    ns = f'repair-tfb/{draft}'
    ended = []

    async def end_one(_sub):
        key = (relay._ns_tuple(ns), b'v')
        await _until(lambda: key in relay._tracks
                     and relay._tracks[key].downstream
                     and made and made[0].tracks.get('v') is not None
                     and made[0].tracks['v'].track is not None
                     and made[0].tracks['v'].track._top_group is not None
                     and made[0].tracks['v'].track._top_group >= 3, 15,
                     "track v past group 3")
        track = relay._tracks[key]
        (d,) = track.downstream
        track._end_too_far(d, "test")
        ended.append(d)
    rc, frames, objects = await _run(
        monkeypatch, tmp_path, draft, use_quic, ns,
        ['--repair', '1500', '--on-done', 'resubscribe'], during=end_one)
    err = capsys.readouterr().err
    assert rc == 0, err
    assert ended, err
    feeds = made[0]
    tf = feeds.tracks['v']
    assert tf.track.track.resubscribes == 1, err
    assert feeds.tracks['a'].track.track.resubscribes == 0, err
    assert "v: subscribed again 1 times after TOO_FAR_BEHIND" in err, err
    last = objects[-1][:2]
    for n in _NAMES:
        assert (n, *last) in {(f['track'], f['group'], f['object'])
                              for f in frames}, n
