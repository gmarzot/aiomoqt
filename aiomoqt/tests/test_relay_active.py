"""--active-tracks: a matching track flows upstream, and is cached, with no
subscriber and is never paused, until its publisher ends it; other tracks
stay on demand. Two tracks on one publisher session, PUBLISHed or
announced, over raw QUIC and WebTransport. A paused SUBSCRIBE pulls an
announced active track; one PUBLISHed with FORWARD=0 waits for a forwarding
subscriber."""
import argparse
import asyncio
import contextlib
import time

import pytest

from aiomoqt.client import MOQTClient
from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.track import PublishedTrack
from aiomoqt.types import ParamType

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


def _spy(track):
    """What the publisher's `track` receives from the relay: each SUBSCRIBE's
    Forward State, each REQUEST_UPDATE's Forward State, each cancel."""
    seen = {"subscribe": [], "update": [], "cancel": []}
    on_subscribe, on_update = track._on_subscribe, track._on_request_update
    on_cancel = track._on_request_cancelled

    async def subscribe(session, msg):
        seen["subscribe"].append(1 if msg.forward is None else msg.forward)
        return await on_subscribe(session, msg)

    async def update(session, msg):
        forward = (msg.parameters or {}).get(ParamType.FORWARD)
        if forward is not None:
            seen["update"].append(forward)
        return await on_update(session, msg)

    def cancel(request_id, sub=None):
        seen["cancel"].append(request_id)
        return on_cancel(request_id, sub)

    track._on_subscribe, track._on_request_update = subscribe, update
    track._on_request_cancelled = cancel
    return seen


async def _fetch_group(rx, gid):
    """Objects a standalone FETCH of group `gid` of video returns."""
    got = []
    rx.on_fetch_object = lambda _obj, _n, _ts, rid: got.append(rid)
    ok = await asyncio.wait_for(rx.fetch(
        _NS, "video", start_group=gid, start_object=0, end_group=gid,
        end_object=0, wait_response=True), 10.0)
    await _until(lambda: got.count(ok.request_id) >= _GROUP)
    return got.count(ok.request_id)


@contextlib.asynccontextmanager
async def _relay(port, use_quic, draft, flow, rules, names,
                 forward=("video",)):
    """Yields (publish, viewer, tracks, spies, status): a relay pausing
    after _PAUSE_S with `rules`, fed `names` by one publisher session.
    publish(names) publishes them on a new session, PUBLISHing the names in
    `forward` with FORWARD=1 and the rest with 0; viewer() opens a
    subscriber session and returns (session, objects by track name);
    spies[name] is _spy() of the latest publisher track; status() is a
    status.json snapshot."""
    _reset()
    relay._pause_after = _PAUSE_S
    relay._active_rules = rules
    server = relay._build_server("localhost", port, CERT, KEY,
                                 use_quic=use_quic, draft=draft)
    handle = await server.serve()
    by_size = {size: name for name, size in _SIZES.items()}
    spies = {}

    def status():
        return relay._Status("status.json", {"started": time.time()}, [handle]
                             ).snapshot(asyncio.get_running_loop().time(),
                                        time.time())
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
                        await tracks[name].publish(
                            announce_namespace=False, publish_track=True,
                            forward=int(name in forward))
                    else:
                        tracks[name].attach()
                spies.update({n: _spy(tracks[n]) for n in names})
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
            yield publish, viewer, tracks, spies, status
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
                          _publish, viewer, _tracks, spies, status):
        video, audio = _relayed("video"), _relayed("audio")
        assert video.active is True and audio.active is False
        assert await _until(lambda: len(video._cache.groups()) >= 3), (
            "active track cached nothing with no subscriber")
        assert not video.paused
        assert audio.paused and audio._objects_in == 0
        assert 0 not in spies["video"]["update"]
        rows = {t["name"]: t["active"] for t in status()["tracks"]}
        assert rows == {"video": True, "audio": False}

        rx, _objects = await viewer()
        gid = list(video._cache.groups())[1]
        assert await _fetch_group(rx, gid) == _GROUP
        assert video._fetch_bytes["cache"] > 0
        assert video._fetch_bytes["upstream"] == 0
        assert rx._close_err is None


@requires_certs
@pytest.mark.asyncio
@pytest.mark.parametrize("draft", _DRAFTS)
@_FLOWS
@_TRANSPORTS
async def test_no_forward_0_reaches_the_publisher_as_subscribers_leave(
        draft, flow, use_quic):
    """A forwarding then a paused subscriber leave both tracks: the active
    track's publisher gets no FORWARD=0, the unlisted sibling's does."""
    port = _port(1, draft, flow, use_quic)
    rules = _rules("active/ns,video")
    async with _relay(port, use_quic, draft, flow, rules,
                      ("video", "audio")) as (
                          _publish, viewer, _tracks, spies, _status):
        fwd, objects = await viewer()
        held, held_objects = await viewer()
        names = ("video", "audio")
        fwd_oks = [await fwd.subscribe(_NS, n, forward=1, wait_response=True)
                   for n in names]
        held_oks = [await held.subscribe(_NS, n, forward=0,
                                         wait_response=True) for n in names]
        assert await _until(lambda: all(objects.values())), objects
        video, audio = _relayed("video"), _relayed("audio")
        assert video.active is True and audio.active is False
        spies["audio"]["update"].clear()
        for ok in fwd_oks:
            fwd.unsubscribe(ok.request_id)
        await asyncio.sleep(4 * _PAUSE_S)
        for ok in held_oks:
            held.unsubscribe(ok.request_id)
        assert await _until(lambda: audio.paused), "unmatched never paused"
        await asyncio.sleep(4 * _PAUSE_S)
        assert 0 in spies["audio"]["update"], "sibling never sent FORWARD=0"
        assert 0 not in spies["video"]["update"]
        assert not spies["video"]["cancel"]
        assert not video.paused
        assert await _still_flowing(video), "active track stopped flowing"
        assert not any(held_objects.values())
        assert fwd._close_err is None and held._close_err is None


@requires_certs
@pytest.mark.asyncio
@pytest.mark.parametrize("draft", _DRAFTS)
@_TRANSPORTS
async def test_the_track_ends_with_publish_done_and_republish_is_active(
        draft, use_quic):
    port = _port(2, draft, "publish", use_quic)
    async with _relay(port, use_quic, draft, "publish",
                      _rules("active/**"), ("video", "audio"),
                      forward=("video", "audio")) as (
                          publish, _viewer, tracks, _spies, _status):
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
async def test_forward_0_holds_an_active_track_until_a_subscriber_forwards(
        draft, use_quic):
    """A paused SUBSCRIBE does not start it; a forwarding one does, and it
    keeps flowing once both leave."""
    port = _port(4, draft, "publish", use_quic)
    async with _relay(port, use_quic, draft, "publish",
                      _rules("active/ns,video"), ("video", "audio"),
                      forward=()) as (
                          _publish, viewer, _tracks, spies, status):
        video = _relayed("video")
        assert video.active is True
        held, held_objects = await viewer()
        held_ok = await held.subscribe(_NS, "video", forward=0,
                                       wait_response=True)
        await asyncio.sleep(4 * _PAUSE_S)
        assert video.paused and video._objects_in == 0, (
            "FORWARD=0 active track flowed before a subscriber forwarded")
        assert 1 not in spies["video"]["update"]
        rows = {t["name"]: t["active"] for t in status()["tracks"]}
        assert rows == {"video": True, "audio": False}

        fwd, objects = await viewer()
        fwd_ok = await fwd.subscribe(_NS, "video", forward=1,
                                     wait_response=True)
        assert await _until(lambda: objects["video"]), (
            "forwarding subscriber got nothing")
        assert spies["video"]["update"] == [1]

        fwd.unsubscribe(fwd_ok.request_id)
        held.unsubscribe(held_ok.request_id)
        await asyncio.sleep(4 * _PAUSE_S)
        assert spies["video"]["update"] == [1], "publisher was paused again"
        assert not spies["video"]["cancel"]
        assert not video.paused
        assert await _still_flowing(video), "active track stopped flowing"
        assert not held_objects["video"]
        assert fwd._close_err is None and held._close_err is None


@requires_certs
@pytest.mark.asyncio
@pytest.mark.parametrize("draft", _DRAFTS)
@_TRANSPORTS
async def test_a_paused_subscribe_pulls_an_active_track_that_outlives_it(
        draft, use_quic):
    port = _port(3, draft, "announce", use_quic)
    async with _relay(port, use_quic, draft, "announce",
                      _rules("active/ns,video"), ("video", "audio")) as (
                          _publish, viewer, tracks, spies, _status):
        rx, objects = await viewer()
        oks = [await rx.subscribe(_NS, name, forward=0, wait_response=True)
               for name in ("video", "audio")]
        video, audio = _relayed("video"), _relayed("audio")
        assert video.active is True and audio.active is False
        assert spies["video"]["subscribe"] == [1]
        assert await _until(lambda: len(video._cache.groups()) >= 3), (
            "paused SUBSCRIBE did not pull the active track")
        assert await _until(lambda: audio.paused), "unmatched never paused"
        assert not video.paused and not objects["video"]

        rx.unsubscribe(oks[0].request_id)
        left = video.largest[0]
        await asyncio.sleep(4 * _PAUSE_S)
        assert not spies["video"]["cancel"], "pulled track unsubscribed"
        assert 0 not in spies["video"]["update"]
        assert not video.paused
        assert await _still_flowing(video), "active track stopped flowing"

        late, late_objects = await viewer()
        gid = next(g for g in video._cache.groups() if g > left)
        assert await _fetch_group(late, gid) == _GROUP
        assert video._fetch_bytes["cache"] > 0
        assert video._fetch_bytes["upstream"] == 0

        joined = video.largest[0]
        await late.subscribe(_NS, "video", forward=1, wait_response=True)
        assert await _until(lambda: any(
            g > joined for g, _ in late_objects["video"])), (
            "joining subscriber got no next group")
        assert spies["video"]["subscribe"] == [1], "second upstream SUBSCRIBE"

        tracks["video"].end()
        assert await _until(lambda: _relayed("video") is not video), (
            "PUBLISH_DONE left the pulled track registered")
        assert video.finished
        assert rx._close_err is None and late._close_err is None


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
