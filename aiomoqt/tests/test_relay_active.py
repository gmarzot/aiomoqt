"""--active-tracks: a matching track flows upstream, and is cached, with no
subscriber and is never paused, until its publisher ends it; other tracks
stay on demand. Two tracks on one publisher session, PUBLISHed or
announced, over raw QUIC and WebTransport. A paused SUBSCRIBE pulls an
announced active track."""
import argparse
import asyncio
import contextlib

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.track import PublishedTrack

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._relay_wait import until_published

_PORT = 36100
_NS = "active/ns"
_PAUSE_S = 0.3
_GROUP = 5
_SIZES = {"video": 300, "audio": 100}
_TRANSPORTS = pytest.mark.parametrize("use_quic", [True, False],
                                      ids=["quic", "wt"])
_FLOWS = pytest.mark.parametrize("flow", ["publish", "announce"])
_DRAFTS = [18, 22]


def _port(case, draft, flow, use_quic):
    return (_PORT + 40 * case + 4 * _DRAFTS.index(draft)
            + 2 * (flow == "announce") + (not use_quic))


def _rules(*texts):
    return [relay._active_rule(t) for t in texts]


def _relayed(name):
    return relay._tracks.get(
        (tuple(p.encode() for p in _NS.split("/")), name.encode()))


def _reset():
    relay._announced.clear()
    relay._announce_requests.clear()
    relay._tracks.clear()
    relay._track_subs.clear()
    relay._catalogs.clear()


async def _until(cond, timeout=6.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not cond() and loop.time() < deadline:
        await asyncio.sleep(0.02)
    return cond()


async def _still_flowing(track, wait=0.5) -> bool:
    before = track._objects_in
    await asyncio.sleep(wait)
    return track._objects_in > before


@contextlib.asynccontextmanager
async def _relay(port, use_quic, draft, flow, rules, names):
    """Yields (publish, viewer, tracks): a relay pausing after _PAUSE_S
    with `rules`, fed `names` by one publisher session. publish(names)
    publishes them on a new session; viewer() opens a subscriber session
    and returns (session, objects by track name)."""
    _reset()
    relay._pause_after = _PAUSE_S
    relay._active_rules = rules
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    by_size = {size: name for name, size in _SIZES.items()}
    try:
        async with contextlib.AsyncExitStack() as stack:
            async def connect():
                client = MOQTClient("localhost", port, path="/",
                                    use_quic=use_quic, verify_tls=False,
                                    supported_drafts=draft)
                s = await stack.enter_async_context(client.connect())
                await s.client_session_init()
                return s

            async def publish(names):
                pub = await connect()
                tracks = {}
                for name in names:
                    tracks[name] = PublishedTrack(
                        pub, namespace=_NS, trackname=name,
                        object_size=_SIZES[name], group_size=_GROUP,
                        rate=200)
                    if flow == "publish":
                        await tracks[name].publish(announce_namespace=False,
                                                   publish_track=True)
                    else:
                        tracks[name].attach()
                if flow == "publish":
                    await until_published(_NS, names)
                else:
                    await pub.publish_namespace(namespace=_NS,
                                                wait_response=True)
                return tracks

            async def viewer():
                s = await connect()
                objects = {name: [] for name in _SIZES}

                def _on_object(msg, _size, _ts, group_id, _subgroup_id):
                    name = by_size.get(len(msg.payload or b""))
                    if name in objects:
                        objects[name].append((group_id, msg.object_id))
                s.on_object_received = _on_object
                return s, objects

            tracks = await publish(names)
            yield publish, viewer, tracks
    finally:
        relay._pause_after = relay.PAUSE_AFTER_S
        relay._active_rules = []
        handle.close()
        _reset()


@requires_certs
@pytest.mark.asyncio
@pytest.mark.parametrize("draft", _DRAFTS)
@_TRANSPORTS
async def test_an_active_track_flows_and_caches_with_no_subscriber(
        draft, use_quic):
    port = _port(0, draft, "publish", use_quic)
    async with _relay(port, use_quic, draft, "publish",
                      _rules("active/ns,video"), ("video", "audio")) as (
                          _publish, viewer, _tracks):
        video, audio = _relayed("video"), _relayed("audio")
        assert video.active is True and audio.active is False
        assert await _until(lambda: len(video._cache.groups()) >= 3), (
            "active track cached nothing with no subscriber")
        assert not video.paused
        assert audio.paused and audio._objects_in == 0

        rx, _objects = await viewer()
        got = []
        rx.on_fetch_object = lambda _obj, _n, _ts, rid: got.append(rid)
        gid = list(video._cache.groups())[1]
        ok = await asyncio.wait_for(rx.fetch(
            _NS, "video", start_group=gid, start_object=0, end_group=gid,
            end_object=0, wait_response=True), 10.0)
        assert await _until(lambda: got.count(ok.request_id) >= _GROUP)
        assert got.count(ok.request_id) == _GROUP
        assert video._fetch_bytes["cache"] > 0
        assert video._fetch_bytes["upstream"] == 0
        assert rx._close_err is None


@requires_certs
@pytest.mark.asyncio
@pytest.mark.parametrize("draft", _DRAFTS)
@_FLOWS
@_TRANSPORTS
async def test_an_active_track_is_never_paused_after_its_viewers_leave(
        draft, flow, use_quic):
    port = _port(1, draft, flow, use_quic)
    rules = _rules("active/ns,video")
    async with _relay(port, use_quic, draft, flow, rules,
                      ("video", "audio")) as (_publish, viewer, _tracks):
        rx, objects = await viewer()
        oks = [await rx.subscribe(_NS, name, forward=1, wait_response=True)
               for name in ("video", "audio")]
        assert await _until(lambda: all(objects.values())), objects
        video, audio = _relayed("video"), _relayed("audio")
        assert video.active is True and audio.active is False
        for ok in oks:
            rx.unsubscribe(ok.request_id)
        assert await _until(lambda: audio.paused), "unmatched never paused"
        await asyncio.sleep(4 * _PAUSE_S)
        assert not video.paused
        assert await _still_flowing(video), "active track stopped flowing"
        assert rx._close_err is None


@requires_certs
@pytest.mark.asyncio
@pytest.mark.parametrize("draft", _DRAFTS)
@_TRANSPORTS
async def test_the_track_ends_with_publish_done_and_republish_is_active(
        draft, use_quic):
    port = _port(2, draft, "publish", use_quic)
    async with _relay(port, use_quic, draft, "publish",
                      _rules("active/**"), ("video", "audio")) as (
                          publish, _viewer, tracks):
        old, audio = _relayed("video"), _relayed("audio")
        assert await _until(lambda: old._objects_in > 0)
        tracks["video"].end()
        assert await _until(lambda: _relayed("video") is not old), (
            "PUBLISH_DONE left the active track registered")
        assert old.finished
        assert not audio.paused and await _still_flowing(audio)

        await publish(("video",))
        new = _relayed("video")
        assert new is not old and new.active is True
        assert await _until(lambda: new._objects_in > 0), (
            "republished active track not taken with no subscriber")
        assert not new.paused


@requires_certs
@pytest.mark.asyncio
@pytest.mark.parametrize("draft", _DRAFTS)
@_TRANSPORTS
async def test_a_paused_subscribe_pulls_an_active_track_that_outlives_it(
        draft, use_quic):
    port = _port(3, draft, "announce", use_quic)
    async with _relay(port, use_quic, draft, "announce",
                      _rules("active/ns,video"), ("video", "audio")) as (
                          _publish, viewer, _tracks):
        rx, objects = await viewer()
        oks = [await rx.subscribe(_NS, name, forward=0, wait_response=True)
               for name in ("video", "audio")]
        video, audio = _relayed("video"), _relayed("audio")
        assert video.active is True and audio.active is False
        assert await _until(lambda: len(video._cache.groups()) >= 3), (
            "paused SUBSCRIBE did not pull the active track")
        assert await _until(lambda: audio.paused), "unmatched never paused"
        assert not video.paused and not objects["video"]
        rx.unsubscribe(oks[0].request_id)
        await asyncio.sleep(4 * _PAUSE_S)
        assert not video.paused
        assert await _still_flowing(video), "active track stopped flowing"
        assert rx._close_err is None


@pytest.mark.parametrize("ns,name,active", [
    ((b"live", b"y", b"cam"), b"video", True),    # rule 1
    ((b"live", b"y", b"cam"), b"audio", False),   # neither rule
    ((b"live", b"x", b"cam"), b"audio", True),    # rule 2
    ((b"live", b"x"), b"audio", True),            # ** matches no field
    ((b"live", b"y", b"cam", b"hd"), b"video", False),  # * is one field
    ((b"live", b"x", b"cam", b"hd"), b"video", False),
    ((b"other", b"x"), b"audio", False),
])
def test_any_matching_rule_makes_a_track_active(monkeypatch, ns, name,
                                                active):
    monkeypatch.setattr(relay, "_active_rules", _rules(
        "live/*/cam,v*", "live/x/**,audio"))
    assert relay._active_match((ns, name)) is active


def test_the_track_glob_narrows_a_rule(monkeypatch):
    monkeypatch.setattr(relay, "_active_rules", _rules("a/b,video*"))
    assert relay._active_match(((b"a", b"b"), b"video-hd"))
    assert not relay._active_match(((b"a", b"b"), b"audio"))
    assert not relay._active_match(((b"a", b"b", b"c"), b"video"))


@pytest.mark.parametrize("text", [
    "", "a//b", "/a", "a/**/b", "a,b,c", "a,,client", "a,b,,c"])
def test_a_malformed_rule_is_refused(text):
    with pytest.raises(argparse.ArgumentTypeError):
        relay._active_rule(text)


def test_rules_load_from_the_config_file(tmp_path, capsys):
    path = tmp_path / "relay.toml"
    path.write_text('active-tracks = ["openmoq/moq2ts/**", '
                    '"contrib/*/**,video*"]\n')
    args = relay.parse_args(["--config", str(path)])
    assert args.active_tracks == _rules(
        "openmoq/moq2ts/**", "contrib/*/**,video*")
    assert relay.parse_args([]).active_tracks == []
    path.write_text('active-tracks = ["x/**,,sometimes"]\n')
    with pytest.raises(SystemExit) as e:
        relay.parse_args(["--config", str(path)])
    assert e.value.code == 2
    assert "active-tracks" in capsys.readouterr().err
