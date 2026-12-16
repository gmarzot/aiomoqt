"""Going on after a relay's GOAWAY: the addresses tried (goaway_urls()),
then sub_media, pub_media --reconnect and a relay's --upstream session
moved by relay processes that stop with --goaway-uri. Two edge relays carry
the same video and audio tracks from one hub."""
import asyncio
import json
import signal

import pytest

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._procs import free_udp_port, spawn, stop, wait_for
from aiomoqt.tests.test_msfts import gop_stream
from aiomoqt.tests.test_pub_media_frindell import _argv
from aiomoqt.tests.test_pub_media_mtt import (  # noqa: F401  (fixtures)
    _paced_fifo, h264_aac,
)
from aiomoqt.tools import sub_media
from aiomoqt.utils.url import goaway_urls

_HOME = "https://relay.example:4433/moq"


@pytest.mark.parametrize("uri, urls", [
    ("", [_HOME]),
    (None, [_HOME]),
    ("moqt://b.example:4433/moq?x=1",
     ["moqt://b.example:4433/moq?x=1", "https://b.example:4433/moq?x=1",
      _HOME]),
    ("https://b.example/", ["https://b.example/", "moqt://b.example/",
                            _HOME]),
    ("MOQT://[2001:db8::1]:4433/app#1:live",
     ["moqt://[2001:db8::1]:4433/app", "https://[2001:db8::1]:4433/app",
      _HOME]),
    ("wt://b.example:4433", ["https://b.example:4433", "moqt://b.example:4433",
                             _HOME]),
    (_HOME, [_HOME, "moqt://relay.example:4433/moq"]),
    ("relay is going away", [_HOME]),
    ("moqt://", [_HOME]),
    ("moqt://b.example:port/", [_HOME]),
])
def test_addresses_in_order(uri, urls):
    assert goaway_urls(uri, _HOME) == urls


class _Net:
    """Relay processes on ports of their own, and tools beside them."""

    def __init__(self, tmp_path):
        self.dir = tmp_path
        self.procs = []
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


def _publish(net, clip, *args, to="hub"):
    return net.run("pub", "pub_media", net.url(to), "-k", "-N", "go/on",
                   "--mp4", clip, "--loop", "-t", "60", "--stats", "0",
                   "--pub-ns", *args)


async def _receive(net, url, draft, seconds, *args):
    """sub_media on `url` (or a list), and its frame log once objects are
    coming."""
    frames = net.dir / "frames.jsonl"
    urls = url if isinstance(url, list) else [url]
    p = net.run("sub", "sub_media", *urls, "-k", "-N", "go/on", "--draft",
                draft, "-t", seconds, "--out", net.dir / "media",
                "--frame-log", frames, *args)
    for _ in range(300):
        if frames.exists() and frames.stat().st_size > 4000:
            return p, frames
        await asyncio.sleep(0.05)
    raise AssertionError("no frames:\n" + net.log("sub") + net.log("hub"))


def _check_whole(frames, log):
    """Both tracks: every object between the first and the last, once and
    in order."""
    got = {}
    for line in frames.read_text().splitlines():
        d = json.loads(line)
        got.setdefault(d["track"], []).append((d["group"], d["object"]))
    assert set(got) == {"video", "audio"}, log
    for name, ids in got.items():
        assert ids == sorted(set(ids)), (name, log)
        groups = {}
        for g, o in ids:
            groups.setdefault(g, []).append(o)
        ks = sorted(groups)
        assert ks == list(range(ks[0], ks[-1] + 1)), (name, ks, log)
        # The clip's last group is shorter: sizes repeat, holes do not.
        for k in ks[1:-1]:
            assert groups[k] == list(range(len(groups[k]))), (name, k, log)
        sizes = [len(groups[k]) for k in ks[1:-1]]
        assert len(set(sizes)) <= 2, (name, sizes, log)
    return got


@requires_certs
@pytest.mark.parametrize("draft, quic, uri_quic", [
    (16, True, False), (18, False, True), (22, False, False),
], ids=["d16-quic-to-https", "d18-wt-to-moqt", "d22-wt"])
async def test_sub_media_moves_without_a_gap(net, h264_aac,  # noqa: F811
                                             draft, quic, uri_quic):
    net.relay("hub")
    net.relay("b", "--upstream", net.url("hub"))
    a = net.relay("a", "--upstream", net.url("hub"), "--goaway-uri",
                  net.url("b", uri_quic))
    _publish(net, h264_aac)
    await net.until("pub", "publishing")
    sub, frames = await _receive(net, net.url("a", quic), draft, 7)
    a.send_signal(signal.SIGTERM)
    # Every session leaves well before the 5 s drain is over.
    assert await asyncio.to_thread(a.wait, 4) == 0, net.log("a")
    assert await asyncio.to_thread(sub.wait, 30) == 0, net.log("sub")
    log = net.log("sub")
    assert f"GOAWAY: going on at {net.url('b', uri_quic)}" in log
    assert f"relay: {net.url('b', uri_quic)}" in log
    assert "drained, all sessions gone" in net.log("a"), net.log("a")
    got = _check_whole(frames, log)
    assert got["video"][-1][0] - got["video"][0][0] > 2, log


@requires_certs
async def test_the_other_transport_is_tried(net, h264_aac):  # noqa: F811
    """An https URI for a relay that speaks only raw QUIC, to a receiver
    and to a publisher."""
    net.relay("b", listen="--quic")
    a = net.relay("a", "--goaway-uri", net.url("b", False))
    _publish(net, h264_aac, "--reconnect", to="a")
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
    uri = f"moqt://127.0.0.1:{free_udp_port()}/"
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
    await asyncio.sleep(2)
    a.send_signal(signal.SIGTERM)
    assert await asyncio.wait_for(sub, 12) == 0
    err = capsys.readouterr().err
    assert "GOAWAY: going on at" in err and " frames, 0 rejected" in err, err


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
    sub, frames = await _receive(net, [net.url("a"), net.url("b")], 18, 10,
                                 "--ha", "merge")
    a.send_signal(signal.SIGTERM)
    await net.until("sub", f"relay up: {net.url('a')} (draft-18) at "
                           f"{net.url('c')}")
    assert await asyncio.to_thread(sub.wait, 30) == 0, net.log("sub")
    _check_whole(frames, net.log("sub"))


@requires_certs
@pytest.mark.parametrize("quic", [True, False], ids=["quic", "wt"])
async def test_relay_upstream_moves_without_a_gap(net, h264_aac,  # noqa: F811
                                                  quic):
    """The edge's only --upstream drains and names another: subscribers at
    the edge keep every object."""
    net.relay("hub")
    net.relay("b", "--upstream", net.url("hub"))
    a = net.relay("a", "--upstream", net.url("hub"), "--goaway-uri",
                  net.url("b", quic))
    net.relay("edge", "--upstream", net.url("a", quic))
    _publish(net, h264_aac)
    await net.until("pub", "publishing")
    sub, frames = await _receive(net, net.url("edge"), 18, 7)
    a.send_signal(signal.SIGTERM)
    assert await asyncio.to_thread(a.wait, 5) == 0, net.log("a")
    assert await asyncio.to_thread(sub.wait, 30) == 0, net.log("sub")
    log = net.log("edge")
    assert f"upstream connected {net.url('b', quic)}" in log, log
    assert "failed over" in log, log
    assert "drained, all sessions gone" in net.log("a"), net.log("a")
    _check_whole(frames, net.log("sub") + log)
