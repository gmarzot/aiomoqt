"""MSF-02 catalogs beside MSF-01: version gate, typed fields,
packagingMetadata, delta root fields, event timeline keys, validation.

Fixture JSON follows draft-ietf-moq-msf-02 §5.6 examples."""
import json
import logging
from types import SimpleNamespace

import pytest

from aiomoqt.media.broadcast import MediaSubscriber
from aiomoqt.media.catalog import (
    MSF_EMIT_VERSIONS, MSF_VERSION, MSF_VERSIONS, Catalog, CatalogError,
    CatalogTrack, DeltaOp, format_packaging_metadata, parse_packaging_metadata,
)
from aiomoqt.media.timeline import (
    event_index, event_record, event_timeline_track,
)
from aiomoqt.tools import pub_media

_VIDEO = {"name": "video", "packaging": "loc", "isLive": True,
          "role": "video", "renderGroup": 1, "codec": "avc1.64001f",
          "width": 1280, "height": 720, "framerate": 30,
          "bitrate": 1500000}
_AUDIO = {"name": "audio", "packaging": "loc", "isLive": True,
          "role": "audio", "renderGroup": 1, "codec": "opus",
          "samplerate": 48000, "channelConfig": "2", "bitrate": 32000}

# §5.6.8, §5.6.15, §5.6.17: the msf-02 track fields.
_MSF02_FIELDS = {
    "packagingMetadata": "streamMapping=object",
    "accessibleWindowTime": 30000, "keyframeSpacing": 60,
    "encryptionScheme": "moq-secure-objects",
    "cipherSuite": "aes-128-gcm-sha256", "keyId": "kid-1",
    "trackBaseKey": "AAECAwQFBgcICQoLDA0ODw==",
    "authInfo": {"cat": "%token%"},
}


def test_versions():
    assert MSF_VERSIONS == ("1", "draft-01", "draft-02")
    assert MSF_EMIT_VERSIONS == ("draft-02", "draft-01")
    assert MSF_VERSION == Catalog().version == "draft-02"
    with pytest.raises(CatalogError, match="unsupported"):
        Catalog.from_dict({"version": "draft-03", "tracks": []})


@pytest.mark.parametrize("version", ["1", "draft-01", "draft-02"])
def test_read_write_each_version(version):
    doc = {"version": version, "generatedAt": 5,
           "tracks": [dict(_VIDEO), dict(_AUDIO)]}
    cat = Catalog.from_json(json.dumps(doc))
    assert cat.version == version
    assert cat.validate() == []
    assert cat.to_dict() == doc


def test_msf02_fields_are_typed_and_round_trip():
    doc = {"version": "draft-02", "tracks": [dict(_VIDEO, **_MSF02_FIELDS)]}
    t = Catalog.from_dict(doc).tracks[0]
    assert t.extra == {}
    assert t.accessibleWindowTime == 30000 and t.keyframeSpacing == 60
    assert t.authInfo == {"cat": "%token%"}
    assert (t.encryptionScheme, t.cipherSuite, t.keyId) == (
        "moq-secure-objects", "aes-128-gcm-sha256", "kid-1")
    assert t.trackBaseKey == _MSF02_FIELDS["trackBaseKey"]
    assert t.stream_mapping == "object"
    assert Catalog.from_dict(doc).to_dict() == doc


def test_connection_uri_both_spellings():
    log = {"name": "logs", "packaging": "moqlog", "isLive": True,
           "role": "log"}
    old = Catalog.from_dict({"version": "draft-01", "tracks": [], "publishTracks": [
        dict(log, connectionUri="moqt://logs.example.com:4443")]})
    t = old.publishTracks[0]
    assert t.connectionURI == "moqt://logs.example.com:4443" and not t.extra
    assert old.to_dict()["publishTracks"][0]["connectionUri"] == t.connectionURI
    old.version = "draft-02"
    out = old.to_dict()["publishTracks"][0]
    assert out["connectionURI"] == t.connectionURI and "connectionUri" not in out


def test_catalog_packaging_and_data_role():
    cat = Catalog.from_dict({"version": "draft-02", "tracks": [
        {"name": "premium", "namespace": "sports.example.com/premium",
         "packaging": "catalog", "isLive": True},
        {"name": "telemetry", "packaging": "loc", "isLive": True,
         "role": "data"}]})
    assert [t.packaging for t in cat.tracks] == ["catalog", "loc"]
    assert cat.tracks[1].role == "data"
    assert cat.validate() == []


def test_mixed_old_and_new_catalogs_on_one_subscriber():
    sub = _subscriber()
    _feed(sub, (0, 0), {"version": "draft-01", "tracks": [dict(
        _AUDIO, connectionUri="moqt://x")]})
    assert sub.catalog.version == "draft-01"
    assert sub.catalog.tracks[0].connectionURI == "moqt://x"
    _feed(sub, (1, 0), {"version": "draft-02", "tracks": [
        dict(_VIDEO, packagingMetadata="streamMapping=object")]})
    assert sub.catalog.version == "draft-02"
    assert sub.catalog.find("video").stream_mapping == "object"


@pytest.mark.parametrize("text,want", [
    (None, {}), ("", {}),
    ("streamMapping=object", {"streamMapping": "object"}),
    ("a=1;b=2;a=3", {"a": "1", "b": "2"}),       # first occurrence wins
    ("junk;version=0.4;=x", {"version": "0.4"}),  # malformed pairs skipped
])
def test_parse_packaging_metadata(text, want):
    assert parse_packaging_metadata(text) == want


def test_format_packaging_metadata():
    assert format_packaging_metadata({}) is None
    assert format_packaging_metadata(
        {"version": "0.4", "x": "y"}) == "version=0.4;x=y"
    for bad in ({"a b": "1"}, {"a": "1;2"}, {"a": "x=y"}, {"": "1"}):
        with pytest.raises(CatalogError):
            format_packaging_metadata(bad)


def test_set_param_and_stream_mapping():
    t = CatalogTrack(name="v", packaging="loc")
    assert t.stream_mapping == "group"            # §4.1.1 default
    t.set_param("streamMapping", "object")
    t.set_param("other", "1")
    assert t.packagingMetadata == "streamMapping=object;other=1"
    t.set_param("streamMapping", None)
    t.set_param("other", None)
    assert t.packagingMetadata is None and t.stream_mapping == "group"


def test_validate_flags_malformed_packaging_metadata():
    cat = Catalog(tracks=[CatalogTrack(**dict(
        _VIDEO, packagingMetadata="streamMapping object"))])
    assert any("packagingMetadata" in i for i in cat.validate())


def test_validate_role_rules_per_version():
    video = dict(_VIDEO)
    del video["framerate"]
    signs = {"name": "sl", "packaging": "loc", "isLive": True,
             "role": "signlanguage", "codec": "avc1.64001f"}
    old = Catalog.from_dict({"version": "draft-01",
                             "tracks": [video, signs]})
    assert old.validate() == []
    new = Catalog.from_dict({"version": "draft-02",
                             "tracks": [video, signs]})
    assert new.validate() == ["video: video track requires framerate",
                              "sl: signlanguage track requires framerate"]


def test_validate_event_timeline_per_version():
    for version, want in (("draft-01", ["ev: event timeline requires "
                                        "depends"]), ("draft-02", [])):
        cat = Catalog(version=version, tracks=[event_timeline_track(
            "ev", "com.example.score", version=version)])
        assert cat.validate() == want, version
    cat = Catalog(tracks=[CatalogTrack(**dict(_VIDEO, eventType="x"))])
    assert cat.validate() == ["video: eventType on a 'loc' track"]


def test_event_timeline_track_entry():
    new = event_timeline_track("ev", "com.example.score")
    assert new.to_dict() == {"name": "ev", "packaging": "eventtimeline",
                             "isLive": True, "eventType": "com.example.score"}
    old = event_timeline_track("ev", "com.example.score", ["video"],
                               version="draft-01")
    assert old.depends == ["video"] and old.mimeType == "application/json"


def test_draft02_delta_carries_generated_at_only():
    delta = Catalog.delta([DeltaOp("remove", [CatalogTrack(name="audio")])])
    out = delta.to_dict()
    assert set(out) == {"generatedAt", "deltaUpdate"}
    assert isinstance(out["generatedAt"], int)
    assert delta.validate() == delta.validate("draft-01") == []
    cat = Catalog.from_dict({"version": "draft-02", "generatedAt": 1,
                             "tracks": [dict(_VIDEO), dict(_AUDIO)]})
    cat.apply(Catalog.from_json(delta.to_json()))
    assert [t.name for t in cat.tracks] == ["video"]
    assert cat.generatedAt == out["generatedAt"]


def test_draft02_delta_extra_root_fields():
    delta = Catalog.from_dict({"deltaUpdate": [{"op": "remove", "tracks": [
        {"name": "audio"}]}], "isComplete": True, "custom": 1})
    assert delta.delta_extras() == ["isComplete", "custom"]
    assert delta.validate() == ["delta update must carry generatedAt",
                                "delta update must not carry isComplete",
                                "delta update must not carry custom"]
    assert delta.validate("draft-01") == []


def test_subscriber_tolerates_a_deviating_delta_once(caplog):
    sub = _subscriber()
    _feed(sub, (0, 0), {"version": "draft-02", "generatedAt": 1,
                        "tracks": [dict(_VIDEO), dict(_AUDIO)]})
    caplog.set_level(logging.WARNING, logger="aiomoqt")
    with _propagating():
        _feed(sub, (0, 1), {"deltaUpdate": [{"op": "remove", "tracks": [
            {"name": "audio"}]}], "isComplete": True})
        _feed(sub, (0, 2), {"deltaUpdate": [{"op": "clone", "tracks": [
            {"parentName": "video", "name": "v2"}]}], "custom": 1})
    assert [t.name for t in sub.catalog.tracks] == ["video", "v2"]
    warned = [r for r in caplog.records if "msf-02 §5.3" in r.getMessage()]
    assert len(warned) == 1
    assert "isComplete" in warned[0].getMessage()
    assert "no generatedAt" in warned[0].getMessage()


def test_subscriber_does_not_warn_on_msf01_delta(caplog):
    sub = _subscriber()
    _feed(sub, (0, 0), {"version": "draft-01", "tracks": [dict(_VIDEO)]})
    caplog.set_level(logging.WARNING, logger="aiomoqt")
    with _propagating():
        _feed(sub, (0, 1), {"deltaUpdate": [{"op": "add", "tracks": [
            dict(_AUDIO)]}]})
    assert len(sub.catalog.tracks) == 2
    assert not [r for r in caplog.records if "§5.3" in r.getMessage()]


@pytest.mark.parametrize("version,keys", [("draft-02", "TLM"),
                                          ("draft-01", "tlm")])
def test_event_record_keys(version, keys):
    recs = [event_record("T", 1756885678361, {"score": 1}, version),
            event_record("L", (1, 0), [47.1, 8.4], version),
            event_record("m", 23051, {"class": "dog"}, version)]
    assert [next(k for k in r if k != "data") for r in recs] == list(keys)
    assert recs[1][keys[1]] == [1, 0]
    assert [event_index(r) for r in recs] == [
        ("T", 1756885678361), ("L", [1, 0]), ("M", 23051)]


def test_event_index_reads_both_spellings_and_rejects_mixes():
    assert event_index({"t": 5, "data": 0}) == ("T", 5)
    assert event_index({"L": [2, 0], "data": 0}) == ("L", [2, 0])
    for bad in ({"data": 0}, {"T": 1, "t": 1, "data": 0},
                {"T": 1, "M": 2, "data": 0}):
        with pytest.raises(ValueError):
            event_index(bad)
    with pytest.raises(ValueError):
        event_record("X", 0, None)


@pytest.mark.parametrize("version", ["draft-02", "draft-01"])
def test_pub_media_catalog_version(version):
    args = SimpleNamespace(packaging="loc", no_audio=True, msf_version=version,
                           video_subgroups="object", init_data="inline")
    video = SimpleNamespace(codec_string="avc1.64001f", config=None,
                            width=320, height=240, fps=30, avg_bitrate=None)
    cat = pub_media._build_catalog(args, video, None)
    assert cat.version == version
    assert Catalog.from_json(cat.to_json()).find("video").stream_mapping \
        == "object"


# -- helpers ---------------------------------------------------------

class _propagating:
    """aiomoqt loggers do not propagate; caplog needs them to."""

    def __enter__(self):
        self.log = logging.getLogger("aiomoqt")
        self.was, self.log.propagate = self.log.propagate, True

    def __exit__(self, *exc):
        self.log.propagate = self.was


def _subscriber():
    return MediaSubscriber(SimpleNamespace(), "ns")


def _feed(sub, at, doc):
    msg = SimpleNamespace(status=None, group_id=at[0], object_id=at[1],
                          payload=json.dumps(doc).encode())
    sub._on_catalog_object(msg, 0, 0, at[0], 0)
