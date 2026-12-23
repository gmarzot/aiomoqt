import inspect
import os
import sys
from dataclasses import fields

import pytest

from aiomoqt.messages import MOQTMessageType
from aiomoqt.types import D16MessageType
from aiomoqt.context import get_major_version, profile_for
from aiomoqt.utils.certs import generate_self_signed


@pytest.fixture(autouse=True, scope="module")
def _release_relay_state():
    """Drop the in-process relay's module state after each test module:
    it holds closed sessions, and through them their stopped transports."""
    yield
    relay = sys.modules.get("aiomoqt.tools.moq_interop_relay")
    if relay is None:
        return
    relay._lane_due.clear()
    relay._held_updates.clear()
    relay._announced.clear()
    relay._tracks.clear()
    relay._budget = relay._CacheBudget()


@pytest.fixture(autouse=True)
def _relay_session_counts():
    """Clear the in-process relay's per-session counts before each test:
    keyed by id(session), a later session can get an earlier one's id."""
    relay = sys.modules.get("aiomoqt.tools.moq_interop_relay")
    if relay is not None:
        for held in (relay._subscribing, relay._ds_held, relay._ns_held):
            held.clear()
    yield


@pytest.fixture(autouse=True)
def _loud_session():
    """Start each test outside a quiet session's log scope: a test that
    drives a quiet peer's SETUP outside quic_event_received leaves it set."""
    from aiomoqt.utils.logger import quiet_session
    token = quiet_session.set(False)
    yield
    quiet_session.reset(token)


def pytest_configure(config):
    """Generate a self-signed loopback cert if absent so the
    test_loopback_* suites run on a fresh clone without a manual step.

    Runs at configure time (before collection) so the modules'
    cert-existence skipif sees the freshly written certs. Best-effort:
    if generation fails, the certs stay absent and those suites skip.

    Anchors on the pytest rootdir and exports AIOMOQT_TEST_CERTS_DIR so
    aiomoqt.tests._certs resolves the same directory for every importer,
    regardless of how a test module was loaded (collected top-level vs
    cross-imported via the aiomoqt.tests package vs a site-packages copy)."""
    certs_dir = os.path.realpath(os.path.join(str(config.rootpath), "certs"))
    os.environ["AIOMOQT_TEST_CERTS_DIR"] = certs_dir
    cert = os.path.join(certs_dir, "cert.pem")
    key = os.path.join(certs_dir, "key.pem")
    if os.path.exists(cert) and os.path.exists(key):
        return
    try:
        generate_self_signed(cert, key)
    except Exception:
        pass


def _serialize(obj, draft):
    """obj.serialize(), threading the resolved DraftProfile only for
    classes whose serialize takes it (control messages + FetchObject +
    SubgroupHeader/ObjectDatagram). The profile-invariant data classes
    have no prof parameter."""
    if 'prof' in inspect.signature(type(obj).serialize).parameters:
        return obj.serialize(prof=profile_for(draft))
    return obj.serialize()


def _deserialize(cls, *args, draft, **kwargs):
    """Mirror of _serialize for cls.deserialize()."""
    if 'prof' in inspect.signature(cls.deserialize).parameters:
        return cls.deserialize(*args, prof=profile_for(draft), **kwargs)
    return cls.deserialize(*args, **kwargs)


def moqt_test_id(case):
    """
    Generate a test ID from a test case tuple.
    Supports different test case formats.
    """
    if not isinstance(case, (list, tuple)):
        return str(case)

    cls = case[0]
    if not hasattr(cls, "__name__"):
        return str(cls)

    # Check if a variant name is provided (position 4)
    if len(case) > 4 and case[4]:
        return f"{cls.__name__}_{case[4]}"
    return cls.__name__

def moqt_message_serialization(cls, params, type_id=None, needs_len=False,
                               draft=16):
    """
    Test MOQT message class serialization/deserialization

    Args:
        cls: MOQT message class
        params: Dictionary of parameters to initialize the class
        type_id: Expected type id (if any)
        needs_len: Whether deserialize needs the buffer length
        draft: Draft number to (de)serialize under (default 16).
    """
    obj = cls(**params)
    buf = _serialize(obj, draft)

    buf_len = buf.tell()
    print(f"moqt_message_serialization: {cls.__name__} {buf_len}")
    buf.seek(0)

    if type_id is not None:
        id = buf.pull_uint_var()
        assert id == type_id

    # Check/strip type for typed messages
    if isinstance(type_id, MOQTMessageType):
        msg_len = buf.pull_uint16()
        buf_end = buf.tell() + msg_len
        new_obj = _deserialize(cls, buf, draft=draft, buf_end=buf_end)
    elif needs_len:
        new_obj = _deserialize(cls, buf, buf_len, draft=draft)
    else:
        new_obj = _deserialize(cls, buf, draft=draft)

    # Compare all fields from the dataclass
    for field in fields(cls):
        original_value = getattr(obj, field.name)
        new_value = getattr(new_obj, field.name)
        print(f"moqt_message_serialization: original: {original_value}  new: {new_value}")
        if isinstance(original_value, dict) or isinstance(new_value, dict):
            # Empty extensions block on the wire decodes to None — treat
            # {} and None as equivalent ("no extensions").
            if not original_value and not new_value:
                continue
            assert original_value is not None and new_value is not None, \
                f"`{field.name}`: {original_value!r} vs {new_value!r}"
            assert original_value.keys() == new_value.keys(), f"`{field.name}` keys don't match"
            for key in original_value:
                assert original_value[key] == new_value[key], f"`{field.name}` values don't match for key {key}"

        elif isinstance(original_value, tuple):
            # Handle tuples of bytes (like namespace)
            assert isinstance(new_value, tuple), f"'{field.name}' expected tuple but got {type(new_value)}"
            assert len(original_value) == len(new_value), f"'{field.name}' tuples have different lengths"

            for orig_item, new_item in zip(original_value, new_value):
                assert orig_item == new_item, f"'{field.name}'  tuple : {orig_item} != {new_item}"

        else:
            assert original_value == new_value, f"'{field.name}' doesn't match after deserialization"

    return True


def moqt_message_serialization_versioned(cls, params, type_id=None,
                                          needs_len=False, version=None,
                                          skip_fields=None):
    """Test serialization round-trip at a specific draft version.

    Args:
        version: MOQT version code (e.g. MOQT_VERSION_DRAFT16) or draft
                 number; normalized to a draft number for the codec.
        skip_fields: set of field names to skip comparison (e.g. fields
                     that are None on wire in d16 but set in the input)
    """
    draft = get_major_version(version) if version is not None else 16
    obj = cls(**params)
    buf = _serialize(obj, draft)
    buf_len = buf.tell()
    buf.seek(0)

    if type_id is not None:
        # Message Type uses the negotiated varint flavor (vi64 for d18,
        # RFC9000 otherwise); the Length stays uint16 in all drafts
        # (§10.1). pull_vint == pull_uint_var when vi64 is False, so this
        # is unchanged for d16.
        buf.vi64 = profile_for(draft).vi64
        id = buf.pull_vint()
        # d16 defines a distinct PUBLISH_OK (0x1E, §9.14); only
        # d18 replies to a PUBLISH with the universal REQUEST_OK (0x07),
        # "PUBLISH_OK" being its shorthand name there (§10.5).
        if type_id == MOQTMessageType.PUBLISH_OK and draft >= 18:
            type_id = D16MessageType.REQUEST_OK
        assert id == type_id
        msg_len = buf.pull_uint16()
        buf_end = buf.tell() + msg_len
        new_obj = _deserialize(cls, buf, draft=draft, buf_end=buf_end)
    elif needs_len:
        new_obj = _deserialize(cls, buf, buf_len, draft=draft)
    else:
        new_obj = _deserialize(cls, buf, draft=draft)

    skip = skip_fields or set()
    for field in fields(cls):
        if field.name in skip:
            continue
        original_value = getattr(obj, field.name)
        new_value = getattr(new_obj, field.name)
        if original_value is None and new_value is None:
            continue
        if isinstance(original_value, dict):
            assert (original_value or {}).keys() == (new_value or {}).keys(), \
                f"`{field.name}` keys don't match"
            for key in (original_value or {}):
                assert original_value[key] == new_value[key], \
                    f"`{field.name}` values don't match for key {key}"
        elif isinstance(original_value, tuple):
            assert isinstance(new_value, tuple)
            assert len(original_value) == len(new_value)
            for a, b in zip(original_value, new_value):
                assert a == b, f"'{field.name}' tuple mismatch"
        else:
            assert original_value == new_value, \
                f"'{field.name}' doesn't match: {original_value} != {new_value}"
    return True
