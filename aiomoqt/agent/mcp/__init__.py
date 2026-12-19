"""MCP over MoQT: draft-jennings-agentproto-mcp-over-moqt-01, standalone
mode, on MoQT draft 20 or 22.

Experimental: no API stability promise; names, fields and behaviour follow
the draft and change with it.

Covered: the server-scope catalog (§2.3, §4), control, tool and prompt
request/response pairs in each client scope (§2.4-2.6, §3.3), progress,
cancellation (§3.3.3) and reconnection by fill (§3.4). Not covered:
resource and task tracks, skills, PACE dialogs, relay listing, and the
relay authorization of §9. Nothing here imports an MCP SDK: payloads are
JSON-RPC messages as dicts. `bridge` serves a stdio MCP server over MoQT;
`connect` gives a stdio MCP host a server reached over MoQT.
"""
from __future__ import annotations

from .client import McpMoqtClient
from .names import (
    ClientTrack, client_id, client_scope, clients_prefix, control_namespace,
    parse_client_namespace, prompt_namespace, random_client_id, server_scope,
    tool_namespace,
)
from .pairs import (
    McpError, PendingCall, RequestTrack, ResponseTrack, error_response,
)
from .server import McpMoqtServer

__all__ = [
    "McpMoqtClient",
    "McpMoqtServer",
    "McpError",
    "PendingCall",
    "RequestTrack",
    "ResponseTrack",
    "ClientTrack",
    "client_id",
    "random_client_id",
    "server_scope",
    "clients_prefix",
    "client_scope",
    "control_namespace",
    "tool_namespace",
    "prompt_namespace",
    "parse_client_namespace",
    "error_response",
]
