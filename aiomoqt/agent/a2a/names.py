"""Track names of the A2A binding of draft-nandakumar-agentproto-pace
(§4.1.2, §8.5; -02 is current, these sections unchanged from -01): under
a dialog, each agent publishes

    (pace, dialogs, <dialog-id>, <agent-id>, a2a, request)  -- <request-id>
    (pace, dialogs, <dialog-id>, <agent-id>, a2a, response) -- <request-id>
    (pace, dialogs, <dialog-id>, <agent-id>, a2a, task)     -- <task-id>
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from ..mcp.names import Field, Namespace, as_field, check_full_name

PACE = b"pace"
DIALOGS = b"dialogs"
A2A = b"a2a"
REQUEST = b"request"
RESPONSE = b"response"
TASK = b"task"
CATEGORIES = (REQUEST, RESPONSE, TASK)


def dialog_prefix(dialog_id: Field) -> Namespace:
    """(pace, dialogs, <dialog-id>): what each participant sends
    SUBSCRIBE_TRACKS for (§4.1.2)."""
    return (PACE, DIALOGS, as_field(dialog_id))


def a2a_namespace(dialog_id: Field, agent_id: Field,
                  category: bytes) -> Namespace:
    """(pace, dialogs, <dialog-id>, <agent-id>, a2a, <category>)."""
    if category not in CATEGORIES:
        raise ValueError(f"no A2A category {category!r}")
    return dialog_prefix(dialog_id) + (as_field(agent_id), A2A, category)


def full_name(dialog_id: Field, agent_id: Field, category: bytes,
              name: Field):
    """(namespace, track name), checked against MoQT's limits."""
    ns = a2a_namespace(dialog_id, agent_id, category)
    track = as_field(name)
    check_full_name(ns, track)
    return ns, track


@dataclass(frozen=True)
class A2aTrack:
    """An A2A track in a dialog: its publisher, category and name."""
    agent_id: bytes
    category: bytes
    name: bytes


def parse(dialog_id: Field, namespace: Namespace,
          name: bytes) -> Optional[A2aTrack]:
    """The A2A track a Full Track Name names, None when it names none."""
    prefix = dialog_prefix(dialog_id)
    ns = tuple(bytes(f) for f in namespace)
    rest = ns[len(prefix):]
    if (ns[:len(prefix)] != prefix or len(rest) != 3 or rest[1] != A2A
            or rest[2] not in CATEGORIES or not name):
        return None
    return A2aTrack(rest[0], rest[2], bytes(name))
