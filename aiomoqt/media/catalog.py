"""MSF catalog model — draft-ietf-moq-msf-02 §5, reading msf-01 too.

Dataclass field names mirror the spec's JSON keys exactly (camelCase) so
serialization is identity-shaped. Unknown/custom fields round-trip via
`extra` (§5.1: parsers MUST ignore fields they don't understand).

The catalog is itself a MoQT track named "catalog" (§5.2.3, case-
sensitive); wire placement (Object 0 = independent, Objects >= 1 =
deltas, subgroup 0, joining fetch) lives with the publisher/subscriber
integration, not in this model.
"""
from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass, field, fields as _dc_fields
from typing import Any, Dict, List, Mapping, Optional, Tuple

# §5.1.1: a subscriber MUST NOT parse a version it does not understand.
# msf-01 examples use "1"; the I-D convention is "draft-XX".
MSF_VERSION_01 = "draft-01"
MSF_VERSION_02 = "draft-02"
MSF_VERSIONS = ("1", MSF_VERSION_01, MSF_VERSION_02)
# Versions a publisher emits, the default first.
MSF_EMIT_VERSIONS = (MSF_VERSION_02, MSF_VERSION_01)
MSF_VERSION = MSF_EMIT_VERSIONS[0]
_MSF01 = frozenset(("1", MSF_VERSION_01))

# §5.2.3: the catalog track's Track Name, exact and case-sensitive.
CATALOG_TRACK_NAME = "catalog"

# §5.2.4 packaging values (CMSF adds "cmaf"; "catalog" marks a track
# that is itself a catalog, msf-02 §5.6.16).
PACKAGING_LOC = "loc"
PACKAGING_CMAF = "cmaf"
PACKAGING_LOCMAF = "locmaf"   # draft-einarsson-moq-locmaf
PACKAGING_CATALOG = "catalog"
PACKAGING_MEDIA_TIMELINE = "mediatimeline"
PACKAGING_EVENT_TIMELINE = "eventtimeline"
PACKAGING_MOQLOG = "moqlog"
PACKAGING_MOQMETRICS = "moqmetrics"
PACKAGING_MOQANALYTICS = "moqanalytics"  # draft-marzot-moq-client-analytics
PACKAGING_MPEG2TS = "mpeg2ts"  # draft-gregoire-moq-msfts
PACKAGING_FEC_REPAIR = "fec-repair"  # draft-ramadan-moq-fec-catalog
# Packagings aiomoqt publishes and subscribes as media tracks.
MEDIA_PACKAGINGS = (PACKAGING_LOC, PACKAGING_CMAF, PACKAGING_LOCMAF)
_KNOWN_PACKAGING = frozenset({
    PACKAGING_LOC, PACKAGING_CMAF, PACKAGING_LOCMAF, PACKAGING_CATALOG,
    PACKAGING_MEDIA_TIMELINE, PACKAGING_EVENT_TIMELINE,
    PACKAGING_MOQLOG, PACKAGING_MOQMETRICS, PACKAGING_MOQANALYTICS,
    PACKAGING_MPEG2TS, PACKAGING_FEC_REPAIR,
})

# §5.1.7 initialization reference types.
INIT_TYPE_INLINE = "inline"
INIT_TYPE_TRACK_PROPERTY = "track-property"
INIT_TYPE_OBJECT_PROPERTY = "object-property"
_PROPERTY_INIT_TYPES = frozenset({INIT_TYPE_TRACK_PROPERTY,
                                  INIT_TYPE_OBJECT_PROPERTY})

_AV_ROLES = frozenset({"audio", "video"})

# msf-02 §5.2.4.1 Table 6: fields a loc track of each role also requires.
_LOC_ROLE_FIELDS = {
    "audio": ("codec", "bitrate", "samplerate", "channelConfig"),
    "video": ("codec", "bitrate", "framerate"),
    "audiodescription": ("codec", "samplerate", "channelConfig", "lang"),
    "signlanguage": ("codec", "framerate"),
}

# msf-02 §4.1.1 streamMapping values, a loc track's packagingMetadata key.
STREAM_MAPPING_GROUP = "group"
STREAM_MAPPING_OBJECT = "object"

# Root fields a delta update carries (msf-02 §5.3).
_DELTA_ROOT = frozenset(("generatedAt", "deltaUpdate"))


class CatalogError(ValueError):
    """Malformed catalog or invalid delta operation."""


def is_msf01(version: Optional[str]) -> bool:
    """True for an msf-01 catalog version ("1" or "draft-01")."""
    return version in _MSF01


def parse_packaging_metadata(value: Optional[str]) -> Dict[str, str]:
    """msf-02 §5.2.5 packagingMetadata ("k1=v1;k2=v2") as a dict; the
    first occurrence of a key wins, a pair without "=" is skipped."""
    out: Dict[str, str] = {}
    if not isinstance(value, str):
        return out
    for pair in value.split(";"):
        key, sep, val = pair.partition("=")
        if sep and key and key not in out:
            out[key] = val
    return out


def _metadata_token(text: str) -> bool:
    return not any(c.isspace() or c in "=;" for c in text)


def _metadata_ok(value: Any) -> bool:
    """packagingMetadata is ";"-separated key=value pairs (§5.2.5)."""
    if not isinstance(value, str):
        return False
    for pair in value.split(";"):
        key, sep, val = pair.partition("=")
        if not sep or not key or not _metadata_token(key) \
                or not _metadata_token(val):
            return False
    return True


def format_packaging_metadata(params: Mapping[str, str]) -> Optional[str]:
    """packagingMetadata for `params`, None when empty. Keys and values
    must hold no whitespace, "=" or ";" (§5.2.5)."""
    for key, val in params.items():
        if not key or not _metadata_token(key) or not _metadata_token(val):
            raise CatalogError(
                f"packagingMetadata pair {key!r}={val!r}: no whitespace, "
                f"'=' or ';' allowed")
    return ";".join(f"{k}={v}" for k, v in params.items()) or None


@dataclass
class InitData:
    """§5.1.7 initialization reference. "inline" carries base64 data;
    "track-property" / "object-property" name a property type in hex
    whose value carries the payload on the wire instead."""
    id: str
    data: str = ""
    type: str = INIT_TYPE_INLINE

    @classmethod
    def from_bytes(cls, id: str, payload: bytes) -> "InitData":
        return cls(id=id, data=base64.b64encode(payload).decode())

    @property
    def payload(self) -> Optional[bytes]:
        """Init bytes, or None when they ride an MSF_INITIALIZATION
        property rather than the catalog."""
        if self.type != INIT_TYPE_INLINE:
            return None
        return base64.b64decode(self.data)

    @property
    def property_type(self) -> Optional[int]:
        """Property type id for the property-carried reference types."""
        if self.type not in _PROPERTY_INIT_TYPES:
            return None
        try:
            return int(self.data, 16)
        except ValueError as e:
            raise CatalogError(
                f"initDataList {self.id!r}: {self.type} data "
                f"{self.data!r} is not hex") from e

    def to_dict(self) -> Dict[str, Any]:
        return {"id": self.id, "type": self.type, "data": self.data}

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "InitData":
        return cls(id=d["id"], data=d.get("data", ""),
                   type=d.get("type", "inline"))


@dataclass
class CatalogTrack:
    """§5.2 track object. None = omitted from the wire."""
    name: Optional[str] = None
    namespace: Optional[str] = None
    packaging: Optional[str] = None
    packagingMetadata: Optional[str] = None
    eventType: Optional[str] = None
    isLive: Optional[bool] = None
    targetLatency: Optional[int] = None
    buffers: Optional[Dict[str, Any]] = None
    role: Optional[str] = None
    label: Optional[str] = None
    renderGroup: Optional[int] = None
    altGroup: Optional[int] = None
    initRef: Optional[str] = None
    depends: Optional[List[str]] = None
    temporalId: Optional[int] = None
    spatialId: Optional[int] = None
    codec: Optional[str] = None
    mimeType: Optional[str] = None
    framerate: Optional[float] = None
    timescale: Optional[int] = None
    bitrate: Optional[int] = None
    avgBitrate: Optional[int] = None
    maxGopDuration: Optional[int] = None
    maxGroupDuration: Optional[int] = None
    width: Optional[int] = None
    height: Optional[int] = None
    samplerate: Optional[int] = None
    channelConfig: Optional[str] = None
    displayWidth: Optional[int] = None
    displayHeight: Optional[int] = None
    lang: Optional[str] = None
    parentName: Optional[str] = None
    parentNamespace: Optional[str] = None
    trackDuration: Optional[int] = None
    template: Optional[List[Any]] = None
    # msf-02 §5.2.37; msf-01 spelled it connectionUri.
    connectionURI: Optional[str] = None
    # msf-02 §5.2.38-41: carried, not acted on.
    encryptionScheme: Optional[str] = None
    cipherSuite: Optional[str] = None
    keyId: Optional[str] = None
    trackBaseKey: Optional[str] = None
    authInfo: Optional[Dict[str, Any]] = None
    accessibility: Optional[Any] = None
    accessibleWindowTime: Optional[int] = None
    keyframeSpacing: Optional[int] = None
    # LOCMAF 0.3 (locmaf-01); 0.4 uses packagingMetadata "version=".
    locmafVersion: Optional[str] = None
    extra: Dict[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> Tuple[Optional[str], str]:
        return (self.namespace, self.name)

    @property
    def params(self) -> Dict[str, str]:
        """packagingMetadata as a dict (§5.2.5)."""
        return parse_packaging_metadata(self.packagingMetadata)

    def set_param(self, key: str, value: Optional[str]) -> None:
        """Set one packagingMetadata key; None removes it."""
        params = self.params
        if value is None:
            params.pop(key, None)
        else:
            params[key] = value
        self.packagingMetadata = format_packaging_metadata(params)

    @property
    def stream_mapping(self) -> str:
        """A loc track's streamMapping (§4.1.1): group unless stated."""
        return self.params.get("streamMapping", STREAM_MAPPING_GROUP)

    @property
    def locmaf_version(self) -> Optional[str]:
        """A locmaf track's LOCMAF version: packagingMetadata "version"
        (locmaf-02 §5), else locmafVersion (locmaf-01)."""
        v = self.params.get("version")
        return v if v is not None else self.locmafVersion

    def set_locmaf_version(self, version: str) -> None:
        """Signal `version` as its draft does: 0.3 in locmafVersion,
        later ones in packagingMetadata."""
        if version == "0.3":
            self.set_param("version", None)
            self.locmafVersion = version
        else:
            self.locmafVersion = None
            self.set_param("version", version)

    def to_dict(self, version: Optional[str] = None) -> Dict[str, Any]:
        """JSON object; `version` is the catalog's MSF version."""
        d = {k: v for k in _TRACK_KEYS
             if (v := getattr(self, k)) is not None}
        if is_msf01(version) and "connectionURI" in d:
            d["connectionUri"] = d.pop("connectionURI")
        d.update(self.extra)
        return d

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "CatalogTrack":
        d = dict(d)
        if "connectionUri" in d:
            uri = d.pop("connectionUri")
            d.setdefault("connectionURI", uri)
        known = {k: v for k, v in d.items() if k in _TRACK_KEYS}
        extra = {k: v for k, v in d.items() if k not in _TRACK_KEYS}
        return cls(**known, extra=extra)


_TRACK_KEYS = tuple(
    f.name for f in _dc_fields(CatalogTrack) if f.name != "extra")


@dataclass
class DeltaOp:
    """§5.1.6 delta operation: op in {"add", "remove", "clone",
    "update"}."""
    op: str
    tracks: List[CatalogTrack] = field(default_factory=list)

    def to_dict(self, version: Optional[str] = None) -> Dict[str, Any]:
        return {"op": self.op,
                "tracks": [t.to_dict(version) for t in self.tracks]}

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "DeltaOp":
        return cls(op=d.get("op", ""),
                   tracks=[CatalogTrack.from_dict(t)
                           for t in d.get("tracks", [])])


@dataclass
class Catalog:
    """Root catalog (§5.1) — independent, or a delta when deltaUpdate is
    set (a delta carries only deltaUpdate and generatedAt, §5.3)."""
    version: Optional[str] = MSF_VERSION
    generatedAt: Optional[int] = None
    isComplete: Optional[bool] = None
    tracks: List[CatalogTrack] = field(default_factory=list)
    publishTracks: Optional[List[CatalogTrack]] = None
    deltaUpdate: Optional[List[DeltaOp]] = None
    initDataList: Optional[List[InitData]] = None
    extra: Dict[str, Any] = field(default_factory=dict)

    @property
    def is_delta(self) -> bool:
        return bool(self.deltaUpdate)

    @classmethod
    def delta(cls, ops: List[DeltaOp],
              generatedAt: Optional[int] = None) -> "Catalog":
        """A delta update; generatedAt defaults to now (msf-02 §5.3
        requires it)."""
        if generatedAt is None:
            generatedAt = int(time.time() * 1000)
        return cls(version=None, generatedAt=generatedAt, deltaUpdate=ops)

    def delta_extras(self) -> List[str]:
        """Root fields a delta carries beyond deltaUpdate and generatedAt
        (msf-02 §5.3 allows none)."""
        present = {"version": self.version, "isComplete": self.isComplete,
                   "tracks": self.tracks or None,
                   "publishTracks": self.publishTracks,
                   "initDataList": self.initDataList}
        return ([k for k, v in present.items() if v is not None]
                + [k for k in self.extra if k not in _DELTA_ROOT])

    @classmethod
    def closing(cls, generatedAt: Optional[int] = None,
                version: Optional[str] = MSF_VERSION) -> "Catalog":
        """The independent catalog that ends a live broadcast (§11.3):
        isComplete, no tracks."""
        return cls(version=version, generatedAt=generatedAt,
                   isComplete=True, tracks=[])

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {}
        # §5.3: a delta MUST NOT carry version or tracks. §5.1.7:
        # initDataList MUST follow tracks — emitted last.
        if not self.is_delta and self.version is not None:
            d["version"] = self.version
        if self.generatedAt is not None:
            d["generatedAt"] = self.generatedAt
        if self.isComplete:
            d["isComplete"] = True
        v = self.version
        if not self.is_delta:
            d["tracks"] = [t.to_dict(v) for t in self.tracks]
        if self.publishTracks is not None:
            d["publishTracks"] = [t.to_dict(v) for t in self.publishTracks]
        if self.is_delta:
            d["deltaUpdate"] = [op.to_dict(v) for op in self.deltaUpdate]
        d.update(self.extra)
        if self.initDataList is not None:
            d["initDataList"] = [i.to_dict() for i in self.initDataList]
        return d

    def to_json(self, indent: Optional[int] = None) -> str:
        return json.dumps(self.to_dict(), indent=indent)

    @classmethod
    def from_dict(cls, d: Dict[str, Any], *,
                  lenient: bool = False) -> "Catalog":
        known = {"version", "generatedAt", "isComplete", "tracks",
                 "publishTracks", "deltaUpdate", "initDataList"}
        is_delta = bool(d.get("deltaUpdate"))
        version = d.get("version")
        # MSF-00-era catalogs carry numeric versions; same value, same
        # meaning — normalize before the gate.
        if isinstance(version, int):
            version = str(version)
        if not is_delta and version not in MSF_VERSIONS and not lenient:
            raise CatalogError(f"unsupported MSF catalog version: {version!r}")
        return cls(
            version=version,
            generatedAt=d.get("generatedAt"),
            isComplete=d.get("isComplete"),
            tracks=[CatalogTrack.from_dict(t) for t in d.get("tracks", [])],
            publishTracks=(
                [CatalogTrack.from_dict(t) for t in d["publishTracks"]]
                if "publishTracks" in d else None),
            deltaUpdate=(
                [DeltaOp.from_dict(o) for o in d["deltaUpdate"]]
                if is_delta else None),
            initDataList=(
                [InitData.from_dict(i) for i in d["initDataList"]]
                if "initDataList" in d else None),
            extra={k: v for k, v in d.items() if k not in known},
        )

    @classmethod
    def from_json(cls, text: str, *, lenient: bool = False) -> "Catalog":
        try:
            d = json.loads(text)
        except json.JSONDecodeError as e:
            raise CatalogError(f"catalog is not valid JSON: {e}") from e
        if not isinstance(d, dict):
            raise CatalogError("catalog root must be a JSON object")
        return cls.from_dict(d, lenient=lenient)

    # -- track lookup / delta engine ----------------------------------

    def find(self, name: str,
             namespace: Optional[str] = None) -> Optional[CatalogTrack]:
        """Locate a track by name; namespace narrows when given (§5.2.2:
        an absent namespace inherits the catalog's — matched as None)."""
        matches = [t for t in self.tracks if t.name == name
                   and (namespace is None or t.namespace == namespace)]
        if len(matches) > 1:
            raise CatalogError(f"ambiguous track name {name!r}")
        return matches[0] if matches else None

    def apply(self, update: "Catalog") -> "Catalog":
        """Apply a §5.3 delta update in place (ops run sequentially,
        each against the result of the previous). Returns self."""
        if not update.is_delta:
            raise CatalogError("apply() requires a delta update catalog")
        for op in update.deltaUpdate:
            handler = {"add": self._op_add, "remove": self._op_remove,
                       "clone": self._op_clone,
                       "update": self._op_update}.get(op.op)
            if handler is None:
                raise CatalogError(f"unknown delta op: {op.op!r}")
            for t in op.tracks:
                handler(t)
        if update.generatedAt is not None:
            self.generatedAt = update.generatedAt
        if update.initDataList:
            self.initDataList = ((self.initDataList or [])
                                 + update.initDataList)
        return self

    def _op_add(self, t: CatalogTrack) -> None:
        if not t.name:
            raise CatalogError("add: track has no name")
        if any(x.key == t.key for x in self.tracks):
            raise CatalogError(f"add: track {t.key} already declared")
        self.tracks.append(t)

    def _op_update(self, t: CatalogTrack) -> None:
        """§5.1.6 "update": override a subset of an existing track's
        fields. The section requires Parent Name to key the target, but
        its own example keys by Track Name — accept either."""
        name = t.parentName or t.name
        namespace = t.parentNamespace if t.parentName else t.namespace
        if not name:
            raise CatalogError("update: track has no name or parentName")
        found = self.find(name, namespace)
        if found is None:
            raise CatalogError(f"update: unknown track {(namespace, name)}")
        merged = found.to_dict()
        overrides = t.to_dict()
        overrides.pop("parentName", None)
        overrides.pop("parentNamespace", None)
        merged.update(overrides)
        self.tracks[self.tracks.index(found)] = CatalogTrack.from_dict(merged)

    def _op_remove(self, t: CatalogTrack) -> None:
        found = self.find(t.name, t.namespace)
        if found is None:
            raise CatalogError(f"remove: unknown track {t.key}")
        self.tracks.remove(found)

    def _op_clone(self, t: CatalogTrack) -> None:
        if not t.parentName:
            raise CatalogError("clone: parentName required")
        parent = self.find(t.parentName, t.parentNamespace)
        if parent is None:
            raise CatalogError(
                f"clone: unknown parent {(t.parentNamespace, t.parentName)}")
        merged = parent.to_dict()
        overrides = t.to_dict()
        overrides.pop("parentName", None)
        overrides.pop("parentNamespace", None)
        merged.update(overrides)
        clone = CatalogTrack.from_dict(merged)
        if not t.name or clone.key == parent.key:
            raise CatalogError("clone: a new track name is required")
        if any(x.key == clone.key for x in self.tracks):
            raise CatalogError(f"clone: track {clone.key} already declared")
        self.tracks.append(clone)

    # -- helpers ------------------------------------------------------

    def resolve_init(self, track: CatalogTrack) -> Optional[bytes]:
        """Decoder init payload for a track via initRef (§5.2.13)."""
        if track.initRef is None or not self.initDataList:
            return None
        for entry in self.initDataList:
            if entry.id == track.initRef:
                return entry.payload
        raise CatalogError(f"initRef {track.initRef!r} not in initDataList")

    def validate(self, version: Optional[str] = None) -> List[str]:
        """Spec-conformance issues (empty list = clean). Advisory: parse
        stays tolerant; publishers should emit clean. A delta is checked
        against `version` (default: msf-02 rules)."""
        issues = []
        if self.is_delta:
            if is_msf01(version):
                if self.version is not None:
                    issues.append("delta update must not carry version")
                if self.tracks:
                    issues.append("delta update must not carry tracks")
            else:
                if self.generatedAt is None:
                    issues.append("delta update must carry generatedAt")
                issues.extend(f"delta update must not carry {k}"
                              for k in self.delta_extras())
            return issues
        if self.version not in MSF_VERSIONS:
            issues.append(f"unknown version {self.version!r}")
        msf01 = is_msf01(self.version)
        for t in self.tracks:
            tag = t.name or "<unnamed>"
            for req in ("name", "packaging", "isLive"):
                if getattr(t, req) is None:
                    issues.append(f"{tag}: missing required field {req}")
            if t.packaging is not None \
                    and t.packaging not in _KNOWN_PACKAGING:
                issues.append(f"{tag}: unknown packaging {t.packaging!r}")
            if t.packagingMetadata is not None \
                    and not _metadata_ok(t.packagingMetadata):
                issues.append(f"{tag}: malformed packagingMetadata "
                              f"{t.packagingMetadata!r}")
            if t.packaging == PACKAGING_LOCMAF:
                if t.locmafVersion is not None \
                        and not isinstance(t.locmafVersion, str):
                    issues.append(f"{tag}: locmafVersion must be a string")
                if t.locmaf_version is None:
                    issues.append(f"{tag}: locmaf track requires a version "
                                  f"(packagingMetadata or locmafVersion)")
                if "version" in t.params and t.initRef is None:
                    issues.append(f"{tag}: locmaf track requires initRef")
            elif t.locmafVersion is not None:
                issues.append(f"{tag}: locmafVersion on a "
                              f"{t.packaging!r} track")
            if t.targetLatency is not None and t.buffers is not None:
                issues.append(
                    f"{tag}: targetLatency and buffers are exclusive")
            if t.packaging == PACKAGING_EVENT_TIMELINE:
                need = ("eventType", "depends") if msf01 else ("eventType",)
                issues.extend(f"{tag}: event timeline requires {f}"
                              for f in need if getattr(t, f) is None)
            elif t.eventType is not None and not msf01:
                issues.append(f"{tag}: eventType on a {t.packaging!r} track")
            if t.packaging == PACKAGING_MEDIA_TIMELINE and t.depends is None:
                issues.append(f"{tag}: media timeline requires depends")
            if t.packaging == PACKAGING_MPEG2TS:
                from .msfts import track_issues
                issues.extend(f"{tag}: {i}" for i in track_issues(t, self))
                # An mpeg2ts track is a multiplex: no codec (msfts-02 §7).
                if t.role in _AV_ROLES and t.bitrate is None:
                    issues.append(f"{tag}: {t.role} track requires bitrate")
                continue
            need = ["codec", "bitrate"] if t.role in _AV_ROLES else []
            if t.role == "audio":
                need += ["samplerate", "channelConfig"]
            if not msf01 and t.packaging == PACKAGING_LOC:
                need += [f for f in _LOC_ROLE_FIELDS.get(t.role or "", ())
                         if f not in need]
            issues.extend(f"{tag}: {t.role} track requires {f}"
                          for f in need if getattr(t, f) is None)
        return issues
