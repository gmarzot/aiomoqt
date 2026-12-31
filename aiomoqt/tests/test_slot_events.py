"""A load-tool viewer slot (_slot_supervisor) waits for events, not on a
timer: subscribed, or idle after the relay ends its track, it does
nothing; a flag raised with wake_slot(), the too-far-behind check, its
track's end and stop each act at once; a lost session redials after the
back-off."""
import asyncio
import time
from types import SimpleNamespace

from aiomoqt.track import TrackEnd, TrackEndKind
from aiomoqt.types import SubscribeDoneCode
from aiomoqt.utils import workers
from aiomoqt.utils.stats import TrackStats

_RELAY = SimpleNamespace(host='127.0.0.1', port=4433, path='', use_quic=True)
_CONFIG = {'namespace': 'ns', 'trackname': 't'}
PROMPT_S = 0.25          # "at once": no timer between; generous for CI


class _Session:
    async def client_session_init(self):
        pass

    def close(self):
        pass

    async def async_closed(self):
        await asyncio.Event().wait()


class _Rig:
    """Fake client and tracks for one slot, recording dials, SUBSCRIBEs
    and waits; a track ends when its `ended` is set."""

    def __init__(self, monkeypatch):
        self.dials, self.subscribes, self.tracks = [], [], []
        self.waits = 0
        rig = self

        class Client:
            def connect(self):
                rig.dials.append(time.monotonic())
                return self

            async def __aenter__(self):
                return _Session()

            async def __aexit__(self, *exc):
                return False

        class Track:
            end = None              # SubscribedTrack's, until it ends
            track_alias = 0

            def __init__(self, *args, **kwargs):
                self.ended = asyncio.Event()
                rig.tracks.append(self)

            async def subscribe(self, **kwargs):
                rig.subscribes.append(time.monotonic())

            async def wait_closed(self):
                await self.ended.wait()
                return SimpleNamespace(completed=False)

            def unsubscribe(self):
                self.ended.set()

            def done(self):
                """PUBLISH_DONE from the relay."""
                self.end = TrackEnd(TrackEndKind.DONE,
                                    SubscribeDoneCode.TOO_FAR_BEHIND)
                self.ended.set()

        real_wait = workers._slot_wait

        async def counted(*args):
            rig.waits += 1
            await real_wait(*args)

        monkeypatch.setattr(workers, 'MOQTClient', lambda *a, **kw: Client())
        monkeypatch.setattr(workers, 'SubscribedTrack', Track)
        monkeypatch.setattr(workers, '_slot_wait', counted)

    def start(self, watcher=True):
        self.stop = asyncio.Event()
        self.state = workers.new_slot_state(workers.new_join_tally(), watcher)
        self.task = asyncio.create_task(workers._slot_supervisor(
            _CONFIG, _RELAY, self.stop, TrackStats(), self.state, 0))
        return self.state

    async def close(self):
        self.stop.set()
        t0 = time.monotonic()
        await asyncio.wait_for(self.task, 5)
        return time.monotonic() - t0


async def _until(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return time.monotonic()
        await asyncio.sleep(0.002)
    raise AssertionError('condition not met')


async def test_a_subscribed_slot_waits_once_and_stops_at_once(monkeypatch):
    rig = _Rig(monkeypatch)
    state = rig.start()
    await _until(lambda: state['active'] and rig.waits)
    await asyncio.sleep(0.5)
    assert rig.waits == 1, 'woken with nothing to do'
    assert await rig.close() < PROMPT_S
    assert len(rig.dials) == 1 and not state['active']


async def test_a_resubscribe_raised_with_wake_slot_acts_at_once(monkeypatch):
    rig = _Rig(monkeypatch)
    state = rig.start()
    await _until(lambda: state['active'] and rig.waits)
    t0 = time.monotonic()
    workers.wake_slot(state, 'resubscribe')
    t1 = await _until(lambda: len(rig.subscribes) == 2 and state['active'])
    assert t1 - t0 < PROMPT_S
    assert state['resubscribed'] == 1 and len(rig.dials) == 1
    await rig.close()


async def test_the_too_far_behind_check_wakes_the_slot(monkeypatch):
    rig = _Rig(monkeypatch)
    state = rig.start()
    await _until(lambda: state['active'] and rig.waits)
    assert workers.slot_too_far_behind(state, 900.0, 100.0, 500.0)
    assert len(rig.subscribes) == 1
    t0 = time.monotonic()
    workers.slot_too_far_behind(state, 900.0, 100.0 + workers.RESUBSCRIBE_AFTER_S,
                                500.0)
    t1 = await _until(lambda: state['resubscribed'] == 1 and state['active'])
    assert t1 - t0 < PROMPT_S and len(rig.dials) == 1
    await rig.close()


async def test_a_cycle_redials_at_once(monkeypatch):
    rig = _Rig(monkeypatch)
    state = rig.start(watcher=False)
    await _until(lambda: state['active'] and rig.waits)
    t0 = time.monotonic()
    workers.wake_slot(state, 'cycle')
    t1 = await _until(lambda: len(rig.dials) == 2 and state['active'])
    assert t1 - t0 < PROMPT_S
    await rig.close()


async def test_a_track_end_redials_after_the_back_off(monkeypatch):
    rig = _Rig(monkeypatch)
    state = rig.start()
    await _until(lambda: state['active'] and rig.waits)
    t0 = time.monotonic()
    rig.tracks[-1].ended.set()
    t1 = await _until(lambda: not state['active'])
    assert t1 - t0 < PROMPT_S, 'end noticed late'
    t2 = await _until(lambda: len(rig.dials) == 2 and state['active'])
    assert 0.45 <= t2 - t0 <= 2.0, 'no back-off before the redial'
    assert state['reopened'] == 1
    await rig.close()


async def test_a_relay_end_idles_until_a_readd_raised_with_wake_slot(
        monkeypatch):
    rig = _Rig(monkeypatch)
    state = rig.start()
    await _until(lambda: state['active'] and rig.waits)
    rig.tracks[-1].done()
    await _until(lambda: state['idle'])
    waits = rig.waits
    await asyncio.sleep(0.5)
    assert rig.waits == waits, 'woken while idle with nothing to do'
    t0 = time.monotonic()
    workers.wake_slot(state, 'readd')
    t1 = await _until(lambda: state['active'] and len(rig.subscribes) == 2)
    assert t1 - t0 < PROMPT_S
    assert len(rig.dials) == 1 and state['readds'] == 1
    assert await rig.close() < PROMPT_S
