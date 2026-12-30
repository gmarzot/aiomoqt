"""Going on after a relay's GOAWAY: the addresses tried (goaway_urls()),
then sub_media, pub_media --reconnect and a relay's --upstream session
moved by relay processes that stop with --goaway-uri. Two edge relays carry
the same video and audio tracks from one hub."""
import asyncio
import json
import signal
import socket

import pytest

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._procs import free_udp_port, spawn, stop, wait_for
from aiomoqt.tests.test_msfts import gop_stream
from aiomoqt.tests.test_pub_media_frindell import _argv
from aiomoqt.tests.test_pub_media_mtt import (  # noqa: F401  (fixtures)
    _paced_fifo, h264_aac,
)
from aiomoqt.tools import moq_interop_relay, sub_media
from aiomoqt.utils.url import goaway_urls

_HOME = "https://relay.example:4433/moq"


@pytest.mark.parametrize("uri, urls", [
    ("", [_HOME]),
    (None, [_HOME]),
    ("moqt://b.example:4433/moq?x=1",
     ["https://b.example:4433/moq?x=1", "moqt://b.example:4433/moq?x=1",
      _HOME]),
    ("MOQT://[2001:db8::1]:4433/app#1:live",
     ["https://[2001:db8::1]:4433/app", "moqt://[2001:db8::1]:4433/app",
      _HOME]),
    ("https://b.example/", ["https://b.example/", _HOME]),
    (_HOME, [_HOME]),
])
def test_addresses_in_order(uri, urls, caplog):
    assert goaway_urls(uri, _HOME) == urls
    assert not caplog.records


@pytest.mark.parametrize("uri", [
    "relay is going away", "b.example:4433", "http://b.example/",
    "wt://b.example:4433", "moqt://", "moqt://b.example:port/",
    "moqt://b.example/#live", "https://b.example/#1:live",
    " moqt://b.example/", "moqt://u:p@b.example/",
])
def test_any_other_address_is_refused(uri, caplog, capsys):
    with caplog.at_level("WARNING", "aiomoqt.control"):
        assert goaway_urls(uri, _HOME) == [_HOME]
    assert [f"{uri!r} not used" in r.getMessage() for r in caplog.records] \
        == [True]
    with pytest.raises(SystemExit):
        moq_interop_relay.parse_args(["--goaway-uri", uri])
    assert f"{uri!r}: expected " in capsys.readouterr().err


def test_an_https_address_keeps_to_webtransport():
    assert goaway_urls("https://b.example/", "moqt://relay.example/") == [
        "https://b.example/", "moqt://relay.example/"]


@pytest.mark.parametrize("url, used, first", [
    (_HOME, None, "https"),
    ("relay.example:4433", None, "https"),
    ("moqt://relay.example/", None, "moqt"),
    (_HOME, "moqt://a.example/", "moqt"),
    ("moqt://relay.example/", "https://a.example/", "https"),
])
def test_the_transport_in_use_is_tried_first(url, used, first):
    other = {"https": "moqt", "moqt": "https"}[first]
    assert goaway_urls("moqt://b.example/", url, used) == [
        f"{first}://b.example/", f"{other}://b.example/", url]


class _Net:
    """Relay processes on ports of their own, and tools beside them."""

    def __init__(self, tmp_path):
        self.dir = tmp_path
        self.procs = []
        self.relays = {}
        self.port = {}

    def url(self, name, quic=True):
        return (f"{'moqt' if quic else 'https'}://127.0.0.1:"
                f"{self.port.setdefault(name, free_udp_port())}/")

    def relay(self, name, *args, listen="--dual"):
        self.url(name)
        log = self.dir / f"{name}.log"
        p = self.run(name, "moq_interop_relay", "--bind", "127.0.0.1",
                     "--port", self.port[name], listen, "--cert", CERT,
                     "--key", KEY, "--log-level", "info", *args)
        wait_for(log, "Listening on", p)
        self.relays[name] = p
        return p

    def run(self, name, tool, *args):
        p = spawn(tool, *args, log=self.dir / f"{name}.log")
        self.procs.append(p)
        return p

    def log(self, name):
        return (self.dir / f"{name}.log").read_text(errors="replace")

    async def until(self, name, marker, timeout=15.0):
        for _ in range(int(timeout / 0.05)):
            if marker in self.log(name):
                return
            await asyncio.sleep(0.05)
        raise AssertionError(f"no {marker!r} in {name}:\n{self.log(name)}")

    def close(self):
        for p in reversed(self.procs):
            stop(p)


@pytest.fixture
def net(tmp_path):
    n = _Net(tmp_path)
    yield n
    n.close()


def _publish(net, clip, *args, to="hub", quic=True):
    return net.run("pub", "pub_media", net.url(to, quic), "-k", "-N", "go/on",
                   "--mp4", clip, "--loop", "-t", "60", "--stats", "0",
                   "--pub-ns", *args)


async def _receive(net, url, draft, seconds, *args, name="sub"):
    """sub_media on `url` (or a list), and its frame log once objects are
    coming."""
    frames = net.dir / f"{name}.jsonl"
    urls = url if isinstance(url, list) else [url]
    p = net.run(name, "sub_media", *urls, "-k", "-N", "go/on", "--draft",
                draft, "-t", seconds, "--out", net.dir / name,
                "--frame-log", frames, *args)
    for _ in range(300):
        if frames.exists() and frames.stat().st_size > 4000:
            return p, frames
        await asyncio.sleep(0.05)
    raise AssertionError("no frames:\n" + net.log(name))


def _ids(frames):
    got = {}
    for line in frames.read_text().splitlines():
        d = json.loads(line)
        got.setdefault(d["track"], []).append((d["group"], d["object"]))
    return got


async def _check_whole(net, frames, ref):
    """Both tracks: every object between the first and the last that
    `ref`, a receiver on the hub since before, got, once and in order."""
    proc, all_frames = ref
    stop(proc)
    got, sent = _ids(frames), _ids(all_frames)
    assert set(got) == {"video", "audio"}, net.log("sub")
    for name, ids in got.items():
        want = [i for i in sent[name] if ids[0] <= i <= ids[-1]]
        assert len(want) > 60 and want[-1] == ids[-1], (name, len(want))
        assert ids == want, (name, sorted(set(want) ^ set(ids))[:20],
                             net.log("sub"))
    return got


@requires_certs
@pytest.mark.parametrize("draft, quic, uri_quic", [
    (16, True, False), (18, False, True), (22, False, False),
], ids=["d16-quic-named-https", "d18-wt-named-moqt", "d22-wt"])
async def test_sub_media_moves_without_a_gap(net, h264_aac,  # noqa: F811
                                             draft, quic, uri_quic):
    net.relay("hub")
    net.relay("b", "--upstream", net.url("hub"))
    a = net.relay("a", "--upstream", net.url("hub"), "--goaway-uri",
                  net.url("b", uri_quic))
    _publish(net, h264_aac)
    await net.until("pub", "publishing")
    ref = await _receive(net, net.url("hub"), draft, 60, name="ref")
    sub, frames = await _receive(net, net.url("a", quic), draft, 7)
    a.send_signal(signal.SIGTERM)
    # Every session leaves well before the 5 s drain is over.
    assert await asyncio.to_thread(a.wait, 4) == 0, net.log("a")
    assert await asyncio.to_thread(sub.wait, 30) == 0, net.log("sub")
    log = net.log("sub")
    to = net.url("b", quic and uri_quic)
    assert f"GOAWAY: going on at {to}" in log
    assert f"relay: {to}" in log
    assert "drained, all sessions gone" in net.log("a"), net.log("a")
    got = await _check_whole(net, frames, ref)
    assert got["video"][-1][0] - got["video"][0][0] > 2, log


@requires_certs
async def test_the_other_transport_is_tried(net, h264_aac):  # noqa: F811
    """A relay that speaks only raw QUIC, named to a receiver and a
    publisher on WebTransport."""
    net.relay("b", listen="--quic")
    a = net.relay("a", "--goaway-uri", net.url("b"))
    _publish(net, h264_aac, "--reconnect", to="a", quic=False)
    await net.until("pub", "publishing")
    sub, frames = await _receive(net, net.url("a", False), 18, 9)
    a.send_signal(signal.SIGTERM)
    await net.until("pub", f"reconnected: {net.url('b')} (draft-")
    assert f"error: {net.url('b', False)}" in net.log("pub")
    await net.until("sub", f"relay: {net.url('b')}")
    size = frames.stat().st_size
    assert await asyncio.to_thread(sub.wait, 30) == 0, net.log("sub")
    assert frames.stat().st_size > 2 * size, net.log("sub")


@requires_certs
async def test_the_relay_in_use_is_tried_last(net, h264_aac):  # noqa: F811
    """Nothing answers at the URI: both go back to the relay they came
    from, once it is up again."""
    # Bound and never read: no other socket can be given the port.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as held:
        held.bind(("127.0.0.1", 0))
        uri = f"moqt://127.0.0.1:{held.getsockname()[1]}/"
        a = net.relay("a", "--goaway-uri", uri, "--drain-timeout", 1)
        _publish(net, h264_aac, "--reconnect", to="a")
        await net.until("pub", "publishing")
        sub, frames = await _receive(net, net.url("a"), 18, 30)
        a.send_signal(signal.SIGTERM)
        await asyncio.to_thread(a.wait, 5)
        net.relay("a")
        await net.until("pub", f"reconnected: {net.url('a')} (draft-", 30)
        await net.until("sub", f"relay: {net.url('a')}\n", 30)
        size = frames.stat().st_size
        for _ in range(200):
            if frames.stat().st_size > size + 4000:
                break
            await asyncio.sleep(0.05)
        assert frames.stat().st_size > size + 4000, net.log("sub")


@requires_certs
async def test_sub_media_ends_when_nothing_answers(
        net, monkeypatch, capsys, h264_aac):  # noqa: F811
    monkeypatch.setattr(sub_media, "_FOLLOW_S", 1.0)
    net.relay("hub")
    a = net.relay("a", "--upstream", net.url("hub"), "--drain-timeout", 1)
    _publish(net, h264_aac)
    await net.until("pub", "publishing")
    args = _argv(monkeypatch, "sub_media", net.url("a"), "-k", "-N", "go/on",
                 "--draft", "18", "-t", "60", "--out", str(net.dir / "media"))
    sub = asyncio.ensure_future(sub_media.run(args))
    media = net.dir / "media" / "video.h264"
    for _ in range(300):
        if media.exists() and media.stat().st_size:
            break
        await asyncio.sleep(0.05)
    a.send_signal(signal.SIGTERM)
    assert await asyncio.wait_for(sub, 12) == 0
    err = capsys.readouterr().err
    assert "GOAWAY: going on at" in err, err
    counts = [int(ln.split()[1]) for ln in err.splitlines()
              if " frames, " in ln]
    assert len(counts) == 2 and min(counts) > 0, err


@requires_certs
async def test_the_old_relay_is_kept_until_the_new_one_delivers(
        net, h264_aac):  # noqa: F811
    """The relay named does not have the broadcast, then restarts and does:
    the old one, in a 15 s drain, delivers until then."""
    net.relay("hub")
    net.relay("b")
    a = net.relay("a", "--upstream", net.url("hub"), "--goaway-uri",
                  net.url("b"), "--drain-timeout", 15)
    _publish(net, h264_aac)
    await net.until("pub", "publishing")
    ref = await _receive(net, net.url("hub"), 18, 60, name="ref")
    sub, frames = await _receive(net, net.url("a"), 18, 18)
    a.send_signal(signal.SIGTERM)
    await net.until("sub", f"relay: {net.url('b')}")
    await asyncio.sleep(7)
    assert a.poll() is None, net.log("a")
    got = _ids(frames)["video"]
    stop(net.relays["b"])
    net.relay("b", "--upstream", net.url("hub"))
    assert await asyncio.to_thread(a.wait, 15) == 0, net.log("a")
    assert await asyncio.to_thread(sub.wait, 40) == 0, net.log("sub")
    assert _ids(frames)["video"][-1] > got[-1]
    assert "drained, all sessions gone" in net.log("a"), net.log("a")
    await _check_whole(net, frames, ref)


@requires_certs
async def test_ts_output_is_unbroken(net, tmp_path):
    """The mpeg2ts track's bytes across a move are one run of the source's."""
    data, _ = gop_stream(40, frames=10, lead=False)
    net.relay("hub")
    net.relay("b", "--upstream", net.url("hub"))
    a = net.relay("a", "--upstream", net.url("hub"), "--goaway-uri",
                  net.url("b"))
    net.run("pub", "pub_media", net.url("hub"), "-k", "-N", "go/on", "--ts",
            _paced_fifo(tmp_path, data, 14.0), "--msfts", "--pub-ns",
            "--stats", "0")
    await net.until("pub", "publishing")
    out = tmp_path / "out.ts"
    sub = net.run("sub", "sub_media", net.url("a"), "-k", "-N", "go/on",
                  "--draft", 18, "-t", 8, "--ts-out", out)
    for _ in range(300):
        if out.exists() and out.stat().st_size > 20_000:
            break
        await asyncio.sleep(0.05)
    before = out.stat().st_size
    a.send_signal(signal.SIGTERM)
    assert await asyncio.to_thread(sub.wait, 30) == 0, net.log("sub")
    got = out.read_bytes()
    assert len(got) > before + 20_000, net.log("sub")
    assert got in data, net.log("sub")


@requires_certs
async def test_ha_relay_goes_on_at_the_named_address(net, h264_aac):  # noqa: F811
    net.relay("hub")
    for name in "bc":
        net.relay(name, "--upstream", net.url("hub"))
    a = net.relay("a", "--upstream", net.url("hub"), "--goaway-uri",
                  net.url("c"))
    _publish(net, h264_aac)
    await net.until("pub", "publishing")
    ref = await _receive(net, net.url("hub"), 18, 60, name="ref")
    sub, frames = await _receive(net, [net.url("a"), net.url("b")], 18, 10,
                                 "--ha", "merge")
    a.send_signal(signal.SIGTERM)
    await net.until("sub", f"relay up: {net.url('a')} (draft-18) at "
                           f"{net.url('c')}")
    assert await asyncio.to_thread(sub.wait, 30) == 0, net.log("sub")
    await _check_whole(net, frames, ref)


@requires_certs
@pytest.mark.parametrize("quic", [True, False], ids=["quic", "wt"])
async def test_relay_upstream_moves_without_a_gap(net, h264_aac,  # noqa: F811
                                                  quic):
    """The edge's only --upstream drains and names another: the edge keeps
    its transport, and its subscribers every object."""
    net.relay("hub")
    net.relay("b", "--upstream", net.url("hub"))
    a = net.relay("a", "--upstream", net.url("hub"), "--goaway-uri",
                  net.url("b"))
    net.relay("edge", "--upstream", net.url("a", quic))
    _publish(net, h264_aac)
    await net.until("pub", "publishing")
    ref = await _receive(net, net.url("hub"), 18, 60, name="ref")
    sub, frames = await _receive(net, net.url("edge"), 18, 7)
    a.send_signal(signal.SIGTERM)
    assert await asyncio.to_thread(a.wait, 5) == 0, net.log("a")
    assert await asyncio.to_thread(sub.wait, 30) == 0, net.log("sub")
    log = net.log("edge")
    assert f"upstream connected {net.url('b', quic)}" in log, log
    assert "failed over" in log, log
    assert "drained, all sessions gone" in net.log("a"), net.log("a")
    await _check_whole(net, frames, ref)
