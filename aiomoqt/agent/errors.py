"""Agent-layer exceptions."""
from __future__ import annotations

from typing import Optional


class AgentError(Exception):
    """Base for every aiomoqt.agent failure.

    A refused request (SUBSCRIBE, FETCH, PUBLISH_NAMESPACE) sets `code`
    and `reason` from its MOQTRequestError; otherwise both are None.
    """

    def __init__(self, *args: object, code: Optional[int] = None,
                 reason: Optional[str] = None) -> None:
        super().__init__(*args)
        self.code = code
        self.reason = reason


class SpecError(AgentError, ValueError):
    """A spec could not be built from the supplied data.

    Subclasses ValueError so callers that already catch ValueError around
    config parsing keep working.
    """


class Unsupported(AgentError, NotImplementedError):
    """A spec sets a field to a value this runtime does not implement,
    which it would otherwise ignore."""


class DecodeError(AgentError, ValueError):
    """An object's payload does not decode as its reader's `decode` asks.
    The raw bytes stay available as `Obj.payload`."""
