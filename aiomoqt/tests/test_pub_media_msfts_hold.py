"""pub_media --msfts holds a track's objects until it forwards to a peer
and then sends them from the head of the oldest group held, which is no
older than the hold; its PUBLISH carries Forward State 1 so objects go
before PUBLISH_OK; --msfts-track names the first track and prefixes
later ones."""
from types import SimpleNamespace

import pytest

from aiomoqt.media import msfts
from aiomoqt.media.msfts import TsObject
from aiomoqt.tests.test_pub_media_frindell import _argv
from aiomoqt.tools import pub_media


class _Track:
    def __init__(self):
        self.producing = False


def _run(monkeypatch, delivery_timeout=0):
    args = SimpleNamespace(delivery_timeout=delivery_timeout, trackname=None,
                           msfts_track=None)
    packager = msfts.TsPackager(lead=True)
    run = pub_media._MsftsRun(args, packager, None)
    run.track = _Track()
    run.stats[run.name] = pub_media._TrackStats()
    sent = []

    async def send(o):
        sent.append(o)
    monkeypatch.setattr(run, '_send', send)
    return run, sent


def _group(group, at_us, n=4):
    return [TsObject(bytes([group, i]), i == 0, at_us, 1, group)
            for i in range(n)]


async def test_the_first_group_waits_for_forwarding(monkeypatch):
    run, sent = _run(monkeypatch)
    now = pub_media._now_us()
    first = _group(0, now) + _group(1, now)
    for o in first:
        await run.send(o)
    assert sent == [] and run.holding
    run.track.producing = True
    await run.drain()
    assert sent == first and not run.holding
    late = _group(2, now)
    for o in late:
        await run.send(o)
    assert sent == first + late
    assert run.stats[run.name].dropped == 0


async def test_groups_past_the_hold_go(monkeypatch):
    run, sent = _run(monkeypatch)
    now = pub_media._now_us()
    old = now - int((pub_media._SWITCH_HOLD_S + 1) * 1e6)
    for o in _group(0, old) + _group(1, now):
        await run.send(o)
    run.track.producing = True
    await run.drain()
    assert sent == _group(1, now)
    assert run.stats[run.name].dropped == 4


async def test_a_held_group_past_the_hold_goes_and_the_next_head_waits(
        monkeypatch):
    run, sent = _run(monkeypatch)
    now = pub_media._now_us()
    old = now - int((pub_media._SWITCH_HOLD_S + 1) * 1e6)
    for o in _group(0, old):
        await run.send(o)
    assert run.holding and run._backlog == []
    # The rest of that group starts nothing; the next head is held.
    await run.send(TsObject(b'x', False, now, 1, 0))
    await run.send(_group(1, now)[0])
    assert run.stats[run.name].dropped == 5
    run.track.producing = True
    await run.drain()
    assert sent == _group(1, now)[:1]


async def test_the_hold_is_the_delivery_timeout(monkeypatch):
    run, sent = _run(monkeypatch, delivery_timeout=500)
    assert run.hold_s == 0.5
    now = pub_media._now_us()
    for o in _group(0, now - 700_000) + _group(1, now - 300_000):
        await run.send(o)
    run.track.producing = True
    await run.drain()
    assert [o.group for o in sent] == [1] * 4


async def test_final_drops_what_no_peer_took(monkeypatch):
    run, sent = _run(monkeypatch)
    for o in _group(0, pub_media._now_us()):
        await run.send(o)
    await run.drain(final=True)
    assert sent == [] and run._backlog == []
    assert run.stats[run.name].dropped == 4


@pytest.mark.parametrize('argv,forward', [
    (['--ts', '-', '--msfts'], 1),
    (['--ts', '-', '--msfts', '--forward', '0'], 0),
    (['--ts', '-'], 0),
    (['--ts', '-', '--forward', '1'], 1),
])
def test_msfts_publishes_with_forward_1(monkeypatch, argv, forward):
    args = _argv(monkeypatch, 'pub_media', 'moqt://localhost:1/', *argv)
    assert pub_media._forward(args) == forward


@pytest.mark.parametrize('given,prefix,generation,mode,name', [
    (None, None, 1, msfts.MODE_UNMODIFIED_PROGRAM, 'program-3'),
    (None, 'cam', 1, msfts.MODE_UNMODIFIED_PROGRAM, 'cam-program-3'),
    ('feed', None, 1, msfts.MODE_UNMODIFIED_PROGRAM, 'feed'),
    ('feed', None, 1, msfts.MODE_UNMODIFIED_MULTIPLEX, 'feed'),
    ('feed', None, 2, msfts.MODE_UNMODIFIED_PROGRAM, 'feed-program-3'),
    ('feed', None, 3, msfts.MODE_UNMODIFIED_MULTIPLEX, 'feed-mux'),
])
def test_track_names(given, prefix, generation, mode, name):
    args = SimpleNamespace(msfts_track=given, trackname=prefix)
    packager = SimpleNamespace(generation=generation, mode=mode,
                               programs=[(3, 0x100)])
    assert pub_media._msfts_name(args, packager) == name
