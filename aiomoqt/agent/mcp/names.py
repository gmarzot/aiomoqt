"""Track names of draft-jennings-agentproto-mcp-over-moqt-01 §2.

Namespaces are tuples of bytes and track names bytes throughout: a tool
name or resource URI may contain '/', which stays inside its field (§1.2).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from typing import Optional, Tuple, Union

MCP = b"mcp"
CLIENTS = b"clients"
CONTROL = b"control"
TOOLS = b"tools"
PROMPTS = b"prompts"
CATALOG = b"catalog"
REQUEST = b"request"
RESPONSE = b"response"

# MoQT d22 §8.7.
MAX_FIELDS = 32
MAX_NAME_BYTES = 4096

Field = Union[str, bytes]
Namespace = Tuple[bytes, ...]


def as_field(value: Field) -> bytes:
    """A namespace field or track name as bytes: str as UTF-8."""
    data = value.encode() if isinstance(value, str) else bytes(value)
    if not data:
        raise ValueError("an empty namespace field or track name")
    return data


def client_id(key: bytes, server_id: Field) -> bytes:
    """§2.2: base64url of the first 16 bytes of HMAC-SHA256(key,
    server-id), unpadded (22 characters)."""
    digest = hmac.new(key, as_field(server_id), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest[:16]).rstrip(b"=")


def random_client_id() -> bytes:
    """§2.2: a random 128-bit client ID, encoded as client_id() does."""
    return base64.urlsafe_b64encode(secrets.token_bytes(16)).rstrip(b"=")


def server_scope(server_id: Field) -> Namespace:
    """(mcp, <server-id>): the catalog's namespace."""
    sid = as_field(server_id)
    if sid.startswith(b"."):
        raise ValueError("a server ID may not begin with '.'")
    return (MCP, sid)


def clients_prefix(server_id: Field) -> Namespace:
    """(mcp, <server-id>, clients): every client scope of a server."""
    return server_scope(server_id) + (CLIENTS,)


def client_scope(server_id: Field, cid: Field) -> Namespace:
    """(mcp, <server-id>, clients, <client-id>)."""
    return clients_prefix(server_id) + (as_field(cid),)


def control_namespace(server_id: Field, cid: Field) -> Namespace:
    return client_scope(server_id, cid) + (CONTROL,)


def tool_namespace(server_id: Field, cid: Field, tool: Field) -> Namespace:
    return client_scope(server_id, cid) + (TOOLS, as_field(tool))


def prompt_namespace(server_id: Field, cid: Field,
                     prompt: Field) -> Namespace:
    return client_scope(server_id, cid) + (PROMPTS, as_field(prompt))


def check_full_name(namespace: Namespace, name: bytes) -> None:
    """Raise ValueError unless the Full Track Name fits MoQT's limits: at
    most 32 non-empty fields and 4,096 bytes with the track name."""
    if not 1 <= len(namespace) <= MAX_FIELDS:
        raise ValueError(f"{len(namespace)} namespace fields, not "
                         f"1..{MAX_FIELDS}")
    if not name or not all(namespace):
        raise ValueError("an empty namespace field or track name")
    size = sum(len(f) for f in namespace) + len(name)
    if size > MAX_NAME_BYTES:
        raise ValueError(f"Full Track Name of {size} bytes exceeds "
                         f"{MAX_NAME_BYTES}")


@dataclass(frozen=True)
class ClientTrack:
    """A request/response pair's place in a client scope: `kind` is
    CONTROL, TOOLS or PROMPTS, `name` the tool or prompt (None for
    control)."""
    client_id: bytes
    kind: bytes
    name: Optional[bytes] = None


def parse_client_namespace(server_id: Field,
                           namespace: Namespace) -> Optional[ClientTrack]:
    """The pair a client-scope namespace names, None when it names none."""
    prefix = clients_prefix(server_id)
    ns = tuple(bytes(f) for f in namespace)
    if ns[:len(prefix)] != prefix:
        return None
    rest = ns[len(prefix):]
    if len(rest) == 2 and rest[1] == CONTROL:
        return ClientTrack(rest[0], CONTROL)
    if len(rest) == 3 and rest[1] in (TOOLS, PROMPTS):
        return ClientTrack(rest[0], rest[1], rest[2])
    return None
