"""Subscriber stream cleanup must leave other subscribers and FINed data alone,
and each reset keeps its stream's header."""
from types import SimpleNamespace

import pytest

from aiomoqt.tools import moq_interop_relay as relay
from aiomoqt.types import StreamResetCode


class _Session:
    def __init__(self):
        self.ring = {}
        self.fins = []
        self.resets = []
        self.kept = {}
        self._quic = SimpleNamespace(
            tx_data_ring_used=lambda sid: self.ring.get(sid, 0))

    def stream_write(self, sid, data, end_stream=False):
        assert data == b"" and end_stream
        self.fins.append(sid)

    def stream_reset(self, sid, code, reliable_size=0):
        self.resets.append((sid, int(code)))
        self.kept[sid] = reliable_size
        self.ring.pop(sid, None)


class _OpenStreams(dict):
    def items(self):
        raise AssertionError("subscriber cleanup traversed other subscribers' streams")


@pytest.fixture
def streams():
    track = object.__new__(relay._RelayedTrack)
    track._streams = _OpenStreams()
    track._tx_streams = {}
    track._tx_counts = {}
    track._subgroup_timers = {}
    track._datagrams = False
    track._fanout_members, track._fanouts = {}, {}
    peers = [_Session(), _Session()]
    timers = []
    for peer in peers:
        completed = []
        timers.append(completed)
        track._subgroup_timers[id(peer)] = SimpleNamespace(
            session=peer, complete=lambda sid, n, done=completed: (
                done.append(sid) if n == _header_len(sid) else None))
        tx = track._tx_streams[id(peer)] = {}
        # Two groups, each with two open subgroup streams. Stream IDs are
        # connection-local, so both peers deliberately use the same ones.
        for group, subgroup, sid in ((10, 0, 3), (10, 1, 7),
                                     (11, 0, 11), (11, 1, 15)):
            tx[group, subgroup] = (sid, _header_len(sid))
            track._streams[id(peer), group, subgroup] = (sid, None)
            peer.ring[sid] = 100
        # FINed old streams: one has unsent data, the other has drained.
        tx[9, 0], tx[9, 1] = [(sid, _header_len(sid)) for sid in (19, 23)]
        peer.ring[19] = 50
    return track, peers, timers


def _header_len(sid):
    return 5 + sid


def _peer_open(track, peer):
    return {k: track._streams[k] for k in track._streams if k[0] == id(peer)}


def test_fin_closes_only_open_streams_and_keeps_finned_backlog(streams):
    track, (peer, other), (timer, other_timer) = streams
    before = _peer_open(track, other)
    track._close_streams(peer)
    assert peer.fins == [3, 7, 11, 15] and timer == peer.fins
    assert peer.resets == [] and _peer_open(track, peer) == {}
    assert _peer_open(track, other) == before
    assert other.fins == other.resets == other_timer == []
    assert track._tx_queued(peer) == 450
    assert (9, 1) not in track._tx_streams[id(peer)]
    track._close_streams(peer)
    assert len(peer.fins) == len(timer) == 4
    peer.ring.clear()
    assert track._tx_queued(peer) == 0
    assert track._tx_streams[id(peer)] == {}
    assert len(track._tx_streams[id(other)]) == 6


def test_reset_close_removes_only_target_index_and_never_refins(streams):
    track, (peer, other), (timer, other_timer) = streams
    before = _peer_open(track, other)
    track._close_streams(peer, StreamResetCode.CANCELLED)
    assert peer.resets == [(sid, int(StreamResetCode.CANCELLED))
                           for sid in (3, 7, 11, 15)]
    assert peer.fins == timer == []
    assert peer.kept == {sid: _header_len(sid) for sid in (3, 7, 11, 15)}
    assert id(peer) not in track._tx_streams
    assert _peer_open(track, peer) == {}
    assert _peer_open(track, other) == before
    assert other.fins == other.resets == other_timer == []
    track._close_streams(peer, StreamResetCode.CANCELLED)
    assert len(peer.resets) == 4


def test_shed_resets_old_open_and_undrained_finned_streams(streams):
    track, (peer, other), (timer, other_timer) = streams
    before = _peer_open(track, other)
    track._reset_streams(peer, 11)
    # FINed backlog resets precede open-stream resets, as before.
    assert peer.resets == [(sid, int(StreamResetCode.CANCELLED))
                           for sid in (19, 3, 7)]
    assert peer.fins == timer == []
    assert set(track._tx_streams[id(peer)]) == {(11, 0), (11, 1)}
    assert {k[1:] for k in _peer_open(track, peer)} == {(11, 0), (11, 1)}
    assert _peer_open(track, other) == before
    assert other.fins == other.resets == other_timer == []
    track._reset_streams(peer, 11)
    assert len(peer.resets) == 3
    track._reset_streams(peer, float("inf"))
    assert peer.kept == {sid: _header_len(sid) for sid in (19, 3, 7, 11, 15)}
    assert track._tx_streams[id(peer)] == {}
    assert _peer_open(track, peer) == {}


def test_expiry_resets_only_the_requested_group_and_prunes_backlog(streams):
    track, (peer, other), (timer, other_timer) = streams
    before = _peer_open(track, other)
    assert track._expire(peer, 10)
    assert peer.resets == [(sid, int(StreamResetCode.DELIVERY_TIMEOUT))
                           for sid in (3, 7)]
    assert peer.kept == {sid: _header_len(sid) for sid in (3, 7)}
    assert {k[1:] for k in _peer_open(track, peer)} == {(11, 0), (11, 1)}
    assert _peer_open(track, other) == before
    assert peer.fins == timer == other.fins == other.resets == other_timer == []
    assert track._tx_queued(peer) == 250
    assert set(track._tx_streams[id(peer)]) == {(9, 0), (11, 0), (11, 1)}
    track._expire(peer, 10)
    assert len(peer.resets) == 2
    # An already-FINed stream is not an open stream to expire.
    track._expire(peer, 9)
    assert len(peer.resets) == 2
    track._datagrams = True
    assert not track._expire(peer, 999)


@pytest.mark.parametrize("operation", ["close", "shed", "expire"])
def test_failed_reset_keeps_remaining_open_streams_indexed(streams, operation):
    track, (peer, other), _ = streams
    before = _peer_open(track, other)
    reset = peer.stream_reset

    def fail_on_second_open(sid, code, **kw):
        if sid == 7:
            raise ConnectionError("temporary reset failure")
        reset(sid, code, **kw)

    def clean():
        if operation == "close":
            track._close_streams(peer, StreamResetCode.CANCELLED)
        elif operation == "shed":
            track._reset_streams(peer, 11)
        else:
            track._expire(peer, 10)

    peer.stream_reset = fail_on_second_open
    with pytest.raises(ConnectionError, match="temporary reset failure"):
        clean()
    for k, (sid, _) in _peer_open(track, peer).items():
        assert track._tx_streams[id(peer)][k[1:]][0] == sid
    peer.stream_reset = reset
    clean()
    assert (id(peer), 10, 0) not in track._streams
    assert (id(peer), 10, 1) not in track._streams
    assert _peer_open(track, other) == before


@pytest.mark.parametrize("live", [True, False])
def test_drop_session_forgets_only_its_streams(streams, live):
    track, (peer, other), _ = streams
    before = _peer_open(track, other)
    track._lanes, track.downstream, track._ds_ver = [], [], 0
    track._stopped = {(id(peer), 10, 0), (id(other), 10, 0)}
    track._ds_of = {}
    track._stopped_of = {id(peer): {(id(peer), 10, 0)},
                         id(other): {(id(other), 10, 0)}}
    track._sent_streams, track._tx_written, track._tx_born = {}, {}, {}
    track._fanout_hist = {}
    track._subgroup_timers = {}
    if not live:
        peer._moqt_session_closed = SimpleNamespace(done=lambda: True)
    track.drop_session(peer)
    assert _peer_open(track, peer) == {}
    assert id(peer) not in track._tx_streams
    assert track._stopped == {(id(other), 10, 0)}
    assert track._stopped_of == {id(other): {(id(other), 10, 0)}}
    assert peer.resets == ([(sid, int(StreamResetCode.CANCELLED))
                            for sid in (19, 3, 7, 11, 15)] if live else [])
    assert _peer_open(track, other) == before
    assert other.fins == other.resets == []
