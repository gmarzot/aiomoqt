"""Declarative, agent-facing API over MoQT.

Specs are plain dataclasses that round-trip through JSON, so a model can
emit one and a harness can persist it; `schema` emits their JSON Schema.
AgentSession runs them as Reader and Writer handles over a MoQT session.
`aiomoqt.agent.mcp` (experimental) carries MCP over MoQT and
`aiomoqt.agent.a2a` (alpha) A2A; nothing here imports an MCP or A2A SDK.

Provisional through 0.13.x: names and fields may change without a
deprecation cycle until the surface settles.
"""
from __future__ import annotations

from .errors import AgentError, DecodeError, SpecError, Unsupported
from .reader import Obj, ReadStats, Reader, ReadTimeout
from .session import AgentSession
from .writer import WriteRefused, WriteStats, Writer
from .spec import (
    DECODES,
    GROUP_ORDERS,
    MAPPINGS,
    ON_FULL,
    SPEC_VERSION,
    START_MODES,
    Choices,
    Doc,
    FetchSpec,
    Priority,
    PublishSpec,
    Range,
    StartAt,
    SubscribeSpec,
    TrackRef,
)

__all__ = [
    "AgentError",
    "SpecError",
    "Unsupported",
    "DecodeError",
    "ReadTimeout",
    "AgentSession",
    "Reader",
    "ReadStats",
    "Writer",
    "WriteStats",
    "WriteRefused",
    "Obj",
    "SPEC_VERSION",
    "TrackRef",
    "StartAt",
    "FetchSpec",
    "Priority",
    "SubscribeSpec",
    "PublishSpec",
    "Choices",
    "Doc",
    "Range",
    "START_MODES",
    "GROUP_ORDERS",
    "ON_FULL",
    "MAPPINGS",
    "DECODES",
]
