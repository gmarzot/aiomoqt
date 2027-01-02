"""Unit tests for aiomoqt.track — Track, PublishedTrack, SubscribedTrack."""
import asyncio
from unittest.mock import MagicMock, AsyncMock
from aiomoqt.track import Track, PublishedTrack, SubscribedTrack, TrackState


class TestTrackBase:
    """Tests for Track base class."""

    def test_init_defaults(self):
        session = MagicMock()
        t = Track(session, "live/test", "video")
        assert t.namespace == "live/test"
        assert t.trackname == "video"
        assert t.object_size == 1024
        assert t.group_size == 60
        assert t.num_subgroups == 1
        assert t.rate == 0
        assert t.state == TrackState.IDLE
        assert t.track_alias == 0

    def test_init_custom(self):
        session = MagicMock()
        t = Track(session, "bench", "500k-track",
                  object_size=500000, group_size=30,
                  num_subgroups=4, rate=30)
        assert t.object_size == 500000
        assert t.group_size == 30
        assert t.num_subgroups == 4
        assert t.rate == 30

    def test_fqtn(self):
        session = MagicMock()
        t = Track(session, "live/sports", "video")
        assert t.fqtn == "live/sports/video"

    def test_fqtn_nested_namespace(self):
        session = MagicMock()
        t = Track(session, "live/sports/nfl", "video")
        assert t.fqtn == "live/sports/nfl/video"

    def test_log_name_same_for_string_and_tuple_namespaces(self):
        session = MagicMock()
        s = Track(session, "demo space/live%", "video\nINFO: forged")
        t = Track(session, (b"demo space", b"live%"), b"video\nINFO: forged")
        assert s._log_name == t._log_name == (
            "demo%20space/live%25 track=video%0AINFO:%20forged")
        assert (Track(session, "live\\/stream1/x", "v")._log_name
                == "live%2Fstream1/x track=v")

    def test_repr(self):
        session = MagicMock()
        t = Track(session, "bench", "track")
        r = repr(t)
        assert "Track" in r
        assert "bench/track" in r
        assert "IDLE" in r

    def test_state_ordering(self):
        assert TrackState.IDLE < TrackState.ANNOUNCED
        assert TrackState.ANNOUNCED < TrackState.PUBLISHED
        assert TrackState.PUBLISHED < TrackState.SUBSCRIBED
        assert TrackState.SUBSCRIBED < TrackState.CLOSED


class TestPublishedTrack:
    """Tests for PublishedTrack."""

    def test_init(self):
        session = MagicMock()
        t = PublishedTrack(session, "bench", "track")
        assert t.priority == 128
        assert t.auth_token is None
        assert t._generating is False

    async def test_default_announce_carries_no_auth_token(self):
        from aiomoqt.media.loc import LocTrackPublisher
        from aiomoqt.tools import pub_bench
        for cls in (PublishedTrack, LocTrackPublisher):
            session = MagicMock()
            session.publish_namespace = AsyncMock()
            t = cls(session, "bench", "track")
            await t.publish(announce_namespace=True, publish_track=False)
            assert session.publish_namespace.await_args.kwargs["parameters"] == {}
        import sys
        argv, sys.argv = sys.argv, ["pub_bench", "moqt://h:4433"]
        try:
            assert not pub_bench.parse_args().auth_token
        finally:
            sys.argv = argv

    def test_init_custom_priority(self):
        session = MagicMock()
        t = PublishedTrack(session, "bench", "track", priority=255)
        assert t.priority == 255

    def test_init_custom_auth(self):
        session = MagicMock()
        t = PublishedTrack(session, "bench", "track",
                          auth_token=b"custom")
        assert t.auth_token == b"custom"

    def _pub_session(self, track_alias=0, request_id=1, draft=16):
        """Mock session configured for PublishedTrack.publish() calls."""
        session = MagicMock()
        session.negotiated_draft = draft
        session.publish_namespace = AsyncMock(return_value=MagicMock())
        pub_response = MagicMock()
        pub_response.track_alias = track_alias
        pub_response.request_id = request_id

        def publish(**kwargs):
            pub_response.forward = kwargs.get('forward')
            return pub_response
        session.publish = MagicMock(side_effect=publish)
        session.register_handler = MagicMock()
        session._peer_subscribed = MagicMock(return_value=False)
        session._publishing = MagicMock(return_value=False)
        return session

    # ----- Flow B: bare PUBLISH (default) -----

    def test_publish_flow_b_default(self):
        """Default: Flow B — bare PUBLISH, no PUB_NS."""
        async def _test():
            session = self._pub_session()
            t = PublishedTrack(session, "bench", "track")
            await t.publish()
            session.publish_namespace.assert_not_called()
            session.publish.assert_called_once_with(
                namespace="bench", track_name="track", forward=0,
                largest=None, track_properties=None)
            assert t.state == TrackState.PUBLISHED
        asyncio.run(_test())

    def test_publish_flow_b_default_d16(self):
        """d16 default: Flow B — bare PUBLISH, no PUB_NS; the session
        routes the track's name and PUBLISH request to it."""
        async def _test():
            session = self._pub_session(track_alias=42, request_id=7)
            t = PublishedTrack(session, "bench", "track")
            await t.publish()
            session.publish_namespace.assert_not_called()
            session.publish.assert_called_once()
            assert t.track_alias == 42
            assert t.request_id == 7
            assert t.state == TrackState.PUBLISHED
            session._attach_track.assert_called_once_with(t)
            session._bind_request.assert_called_once_with(
                7, t, t.subscriptions[0], alias=42)
            session.register_handler.assert_not_called()
        asyncio.run(_test())

    # ----- Flow A: PUB_NS only -----

    def test_publish_flow_a(self):
        """Flow A: PUB_NS only, no PUBLISH; waits for SUBSCRIBE."""
        async def _test():
            session = self._pub_session()
            t = PublishedTrack(session, "bench", "track")
            await t.publish(announce_namespace=True,
                            publish_track=False)
            session.publish_namespace.assert_called_once()
            session.publish.assert_not_called()
            assert t.state == TrackState.ANNOUNCED
        asyncio.run(_test())

    def test_publish_flow_a_d16(self):
        """d16 Flow A: PUB_NS only, no PUBLISH."""
        async def _test():
            session = self._pub_session()
            t = PublishedTrack(session, "bench", "track")
            await t.publish(announce_namespace=True,
                            publish_track=False)
            session.publish_namespace.assert_called_once()
            session.publish.assert_not_called()
            assert t.state == TrackState.ANNOUNCED
        asyncio.run(_test())

    # ----- d18: PUBLISH answered by REQUEST_OK on the request stream -----

    def _d18_pub_session(self, reply):
        session = self._pub_session(track_alias=42, request_id=7, draft=18)
        session._pending_requests = {}
        session._await_response = AsyncMock(return_value=reply)
        return session

    def test_publish_d18_request_ok_forward_starts_generation(self):
        """d18: the acceptance is a REQUEST_OK carrying FORWARD (0x10),
        correlated by request id — no 0x1E type dispatch exists."""
        from aiomoqt.messages.request import RequestOk
        from aiomoqt.types import ParamType

        async def _test():
            reply = RequestOk(request_id=7,
                              parameters={ParamType.FORWARD: 1})
            session = self._d18_pub_session(reply)
            session._loop = asyncio.get_running_loop()
            t = PublishedTrack(session, "bench", "track")
            t._start_generating = AsyncMock()
            await t.publish()
            await asyncio.sleep(0)
            t._start_generating.assert_awaited_once()
            assert 7 in session._pending_requests  # future pre-registered
        asyncio.run(_test())

    def test_publish_d18_request_ok_no_forward_stays_idle(self):
        from aiomoqt.messages.request import RequestOk

        async def _test():
            reply = RequestOk(request_id=7, parameters={})
            session = self._d18_pub_session(reply)
            session._loop = asyncio.get_running_loop()
            t = PublishedTrack(session, "bench", "track")
            t._start_generating = AsyncMock()
            await t.publish()
            await asyncio.sleep(0)
            t._start_generating.assert_not_awaited()
        asyncio.run(_test())

    # ----- Hybrid: both PUB_NS and PUBLISH -----

    def test_publish_hybrid(self):
        """Hybrid: PUB_NS + PUBLISH (legacy relays that want both)."""
        async def _test():
            session = self._pub_session()
            t = PublishedTrack(session, "bench", "track")
            await t.publish(announce_namespace=True,
                            publish_track=True)
            session.publish_namespace.assert_called_once()
            session.publish.assert_called_once()
            assert t.state == TrackState.PUBLISHED
        asyncio.run(_test())

    def test_publish_hybrid_d16(self):
        """d16 hybrid: PUB_NS + PUBLISH."""
        async def _test():
            session = self._pub_session()
            t = PublishedTrack(session, "bench", "track")
            await t.publish(announce_namespace=True,
                            publish_track=True)
            session.publish_namespace.assert_called_once()
            session.publish.assert_called_once()
            assert t.state == TrackState.PUBLISHED
        asyncio.run(_test())

    # ----- error cases -----

    def test_publish_both_false_raises(self):
        """publish() with both flags False is invalid."""
        async def _test():
            session = self._pub_session()
            t = PublishedTrack(session, "bench", "track")
            try:
                await t.publish(announce_namespace=False,
                                publish_track=False)
                assert False, "expected ValueError"
            except ValueError:
                pass
            session.publish_namespace.assert_not_called()
            session.publish.assert_not_called()
        asyncio.run(_test())


class TestSubscribedTrack:
    """Tests for SubscribedTrack."""

    def test_init_auto_discover(self):
        session = MagicMock()
        t = SubscribedTrack(session, "bench")
        assert t.trackname is None  # auto-discover mode

    def test_init_explicit_trackname(self):
        session = MagicMock()
        t = SubscribedTrack(session, "bench", trackname="video")
        assert t.trackname == "video"

    def test_init_with_callback(self):
        session = MagicMock()
        cb = MagicMock()
        t = SubscribedTrack(session, "bench", on_object=cb)
        assert t.on_object is cb

    # ----- Pathway A: direct SUBSCRIBE (explicit trackname) -----

    def test_subscribe_direct(self):
        """Explicit trackname → direct SUBSCRIBE, no namespace."""
        async def _test():
            session = MagicMock()
            session.subscribe_namespace = AsyncMock(
                return_value=MagicMock())
            session.await_publish = AsyncMock(
                return_value=MagicMock())
            session.subscribe = AsyncMock(return_value=MagicMock())
            session.on_object_received = None

            t = SubscribedTrack(session, "bench",
                                trackname="video")
            await t.subscribe()

            session.subscribe.assert_called_once()
            session.subscribe_namespace.assert_not_called()
            session.await_publish.assert_not_called()
            assert t.state == TrackState.SUBSCRIBED

        asyncio.run(_test())

    def test_subscribe_d16_direct(self):
        """d16 + explicit trackname → direct SUBSCRIBE, no namespace."""
        async def _test():
            session = MagicMock()
            session.subscribe_namespace = AsyncMock(
                return_value=MagicMock())
            session.await_publish = AsyncMock(
                return_value=MagicMock())
            session.subscribe = AsyncMock(return_value=MagicMock())
            session.on_object_received = None

            t = SubscribedTrack(session, "bench",
                                trackname="video")
            await t.subscribe()

            session.subscribe.assert_called_once()
            session.subscribe_namespace.assert_not_called()
            session.await_publish.assert_not_called()
            assert t.state == TrackState.SUBSCRIBED

        asyncio.run(_test())

    # ----- Pathway B: namespace discovery (trackname=None) -----

    def test_subscribe_discover(self):
        """trackname=None → subscribe_namespace, learn from PUBLISH."""
        async def _test():
            session = MagicMock()
            pub_msg = MagicMock(spec=[])
            pub_msg.track_namespace = (b"bench",)
            pub_msg.track_name = b"discovered-track"
            pub_msg.request_id = 3
            pub_msg.forward = 0
            session.subscribe_namespace = AsyncMock(
                return_value=MagicMock())
            session.await_publish = AsyncMock(return_value=pub_msg)
            session.send_control_message = MagicMock()
            session.on_object_received = None

            session._profile.two_level_discovery = False
            session.negotiated_draft = 16  # exercise real PublishOk.serialize
            t = SubscribedTrack(session, "bench")
            assert t.trackname is None
            await t.subscribe()

            session.subscribe_namespace.assert_called_once()
            session.await_publish.assert_called_once()
            assert t.trackname == "discovered-track"
            assert t.state == TrackState.SUBSCRIBED

        asyncio.run(_test())

    def test_subscribe_d16_discover(self):
        """d16 + trackname=None → subscribe_namespace, learn from PUBLISH."""
        async def _test():
            session = MagicMock()
            pub_msg = MagicMock(spec=[])
            pub_msg.track_namespace = (b"bench",)
            pub_msg.track_name = b"discovered-d16"
            pub_msg.request_id = 10
            pub_msg.forward = 0
            session.subscribe_namespace = AsyncMock(
                return_value=MagicMock())
            session.await_publish = AsyncMock(return_value=pub_msg)
            session.send_control_message = MagicMock()
            session.on_object_received = None

            session._profile.two_level_discovery = False
            session.negotiated_draft = 16  # exercise real PublishOk.serialize at d16
            t = SubscribedTrack(session, "bench")
            assert t.trackname is None
            await t.subscribe()

            session.subscribe_namespace.assert_called_once()
            session.await_publish.assert_called_once()
            assert t.trackname == "discovered-d16"
            assert t.state == TrackState.SUBSCRIBED

        asyncio.run(_test())

    def test_subscribe_discover_timeout_raises(self):
        """Discovery timeout raises, no silent fallback to direct."""
        async def _test():
            session = MagicMock()
            session.subscribe_namespace = AsyncMock(
                return_value=MagicMock())
            session.await_publish = AsyncMock(
                side_effect=asyncio.TimeoutError())
            session._profile.two_level_discovery = False
            session.subscribe = AsyncMock(return_value=MagicMock())
            session.on_object_received = None

            t = SubscribedTrack(session, "bench")
            try:
                await t.subscribe()
                assert False, "expected TimeoutError"
            except asyncio.TimeoutError:
                pass

            session.subscribe_namespace.assert_called_once()
            session.await_publish.assert_called_once()
            session.subscribe.assert_not_called()

        asyncio.run(_test())

    def test_on_object_callback_set(self):
        """on_object is bound to this track's subscription, not the
        session-wide handler."""
        async def _test():
            session = MagicMock()
            # Discovery succeeds
            pub_msg = MagicMock(spec=[])
            pub_msg.track_namespace = (b"bench",)
            pub_msg.track_name = b"track"
            pub_msg.request_id = 0
            pub_msg.forward = 0
            session.subscribe_namespace = AsyncMock(
                return_value=MagicMock())
            session.await_publish = AsyncMock(
                return_value=pub_msg)
            session.send_control_message = MagicMock()
            session.subscribe = AsyncMock(return_value=MagicMock())
            session.on_object_received = None

            cb = MagicMock()
            t = SubscribedTrack(session, "bench",
                                trackname="track",
                                on_object=cb)
            await t.subscribe()

            handler = session.subscribe.call_args.kwargs["on_object"]
            msg = MagicMock(group_id=0, object_id=0, extensions={})
            handler(msg, 1, 2, 0, 0)
            cb.assert_called_once_with(msg, 1, 2, 0, 0)
            assert session.on_object_received is None

        asyncio.run(_test())


class TestD18Discovery:
    """d18 splits discovery: SUBSCRIBE_NAMESPACE reports NAMESPACEs under
    a prefix, then SUBSCRIBE_TRACKS asks one namespace for its tracks.
    Pre-d18 the first request did both, so a broad prefix obliged the
    relay to announce every track it held."""

    def _d18_session(self, suffix=(), trackname=b"found-d18"):
        session = MagicMock()
        session._profile.two_level_discovery = True
        session.negotiated_draft = 18
        ns_msg = MagicMock(spec=[])
        ns_msg.namespace_suffix = suffix
        pub_msg = MagicMock(spec=[])
        pub_msg.track_namespace = (b"bench", *suffix)
        pub_msg.track_name = trackname
        pub_msg.request_id = 11
        pub_msg.forward = 0
        session.subscribe_namespace = AsyncMock(return_value=MagicMock())
        session.await_namespace = AsyncMock(return_value=ns_msg)
        session.subscribe_tracks = AsyncMock(return_value=MagicMock())
        session.await_publish = AsyncMock(return_value=pub_msg)
        session.send_control_message = MagicMock()
        session.on_object_received = None
        return session

    def test_d18_walks_namespace_then_tracks(self):
        async def _test():
            session = self._d18_session()
            t = SubscribedTrack(session, "bench")
            await t.subscribe()
            session.subscribe_namespace.assert_called_once()
            session.await_namespace.assert_called_once()
            # the second, d18-only step
            session.subscribe_tracks.assert_called_once()
            assert t.trackname == "found-d18"
        asyncio.run(_test())

    def test_d18_empty_suffix_means_prefix_is_the_namespace(self):
        async def _test():
            session = self._d18_session(suffix=())
            t = SubscribedTrack(session, "bench")
            await t.subscribe()
            assert session.subscribe_tracks.call_args.kwargs[
                "namespace"] == "bench"
        asyncio.run(_test())

    def test_d18_suffix_extends_the_prefix(self):
        async def _test():
            session = self._d18_session(suffix=(b"live",))
            t = SubscribedTrack(session, "bench")
            await t.subscribe()
            assert session.subscribe_tracks.call_args.kwargs[
                "namespace"] == "bench/live"
        asyncio.run(_test())

    def test_pre_d18_does_not_subscribe_tracks(self):
        """d16 must keep the single-request flow."""
        async def _test():
            session = self._d18_session()
            session._profile.two_level_discovery = False
            session.negotiated_draft = 16
            t = SubscribedTrack(session, "bench")
            await t.subscribe()
            session.await_namespace.assert_not_called()
            session.subscribe_tracks.assert_not_called()
            assert t.trackname == "found-d18"
        asyncio.run(_test())
