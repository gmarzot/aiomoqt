"""A2A over MoQT: the A2A binding of draft-nandakumar-agentproto-pace
§8.5 (-02 is current; the sections used here are unchanged from -01), on
MoQT draft 20 or 22 (PACE -01 cites draft 23; aiomoqt keeps no odd
drafts).

Alpha and experimental: no API stability promise. PACE's dialog layer
(control operations, generations, invitations, authorization) is not
implemented: the A2A tracks sit under a dialog ID the agents agree on.
No other A2A-over-MoQT implementation exists to interoperate with.
Payloads are A2A JSON-RPC messages and objects unchanged; nothing here
imports an A2A SDK.
"""
from __future__ import annotations

from .agent import (
    CANCELED, COMPLETED, SUBMITTED, TERMINAL, WORKING, A2aAgent, A2aError,
    A2aTask, RequestContext,
)
from .names import A2aTrack, a2a_namespace, dialog_prefix, parse

__all__ = [
    "A2aAgent",
    "A2aTask",
    "A2aError",
    "RequestContext",
    "A2aTrack",
    "dialog_prefix",
    "a2a_namespace",
    "parse",
    "SUBMITTED",
    "WORKING",
    "COMPLETED",
    "CANCELED",
    "TERMINAL",
]
