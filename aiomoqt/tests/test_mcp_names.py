"""MCP over MoQT names (draft-jennings-agentproto-mcp-over-moqt-01 §2):
client IDs, the namespaces of each scope as tuples of bytes, '/' kept
inside a field, and MoQT's Full Track Name limits."""
import base64
import hashlib
import hmac

import pytest

from aiomoqt.agent.mcp import names
from aiomoqt.agent.mcp.names import (
    ClientTrack, check_full_name, client_id, client_scope, control_namespace,
    parse_client_namespace, prompt_namespace, random_client_id, server_scope,
    tool_namespace,
)


def test_client_id_is_unpadded_base64url_of_16_hmac_bytes():
    assert client_id(b"k", "srv") == b"l3oyx4D-RefDV6VRoVa0hA"
    key = bytes(range(32))
    digest = hmac.new(key, b"srv-a", hashlib.sha256).digest()[:16]
    want = base64.urlsafe_b64encode(digest).rstrip(b"=")
    assert client_id(key, b"srv-a") == client_id(key, "srv-a") == want
    assert len(want) == 22
    # Pairwise: another server, another ID.
    assert client_id(key, "srv-b") != want


def test_random_client_id_has_the_same_shape():
    a, b = random_client_id(), random_client_id()
    assert a != b and len(a) == 22
    assert len(base64.urlsafe_b64decode(a + b"==")) == 16


def test_scopes_are_tuples_of_bytes():
    cid = b"cid"
    assert server_scope("s") == (b"mcp", b"s")
    assert client_scope("s", cid) == (b"mcp", b"s", b"clients", b"cid")
    assert control_namespace("s", cid)[-1] == b"control"
    assert tool_namespace("s", cid, "fs/read") == (
        b"mcp", b"s", b"clients", b"cid", b"tools", b"fs/read")
    assert prompt_namespace("s", cid, "p") == client_scope("s", cid) + (
        b"prompts", b"p")


@pytest.mark.parametrize("ns, want", [
    (tool_namespace("s", b"c", "a/b/c"), ClientTrack(b"c", b"tools",
                                                     b"a/b/c")),
    (prompt_namespace("s", b"c", "file:///x/y"),
     ClientTrack(b"c", b"prompts", b"file:///x/y")),
    (control_namespace("s", b"c"), ClientTrack(b"c", b"control")),
    (client_scope("s", b"c"), None),
    (client_scope("s", b"c") + (b"tasks", b"t1"), None),
    (tool_namespace("other", b"c", "a"), None),
    (client_scope("s", b"c") + (b"tools",), None),
])
def test_parse_keeps_slashes_inside_a_field(ns, want):
    assert parse_client_namespace("s", ns) == want


def test_reserved_and_empty_fields_are_refused():
    with pytest.raises(ValueError):
        server_scope(".hidden")
    with pytest.raises(ValueError):
        tool_namespace("s", b"c", "")
    with pytest.raises(ValueError):
        check_full_name((b"mcp", b""), b"x")
    with pytest.raises(ValueError):
        check_full_name((b"mcp",), b"")


def test_full_track_name_limits():
    ns = tool_namespace("s", b"c", "t")
    check_full_name(ns, b"request")
    room = names.MAX_NAME_BYTES - sum(map(len, ns))
    check_full_name(ns, b"x" * room)
    with pytest.raises(ValueError, match="4096"):
        check_full_name(ns, b"x" * (room + 1))
    check_full_name((b"f",) * names.MAX_FIELDS, b"n")
    with pytest.raises(ValueError):
        check_full_name((b"f",) * (names.MAX_FIELDS + 1), b"n")
