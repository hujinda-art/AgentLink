"""Shared validation and errors for the local session protocols."""

import hashlib
from dataclasses import dataclass


ACTIVE_STATUSES = "('queued','resumable','running','overdue','waiting_subtask','buffered','needs_clarification','extension_requested','suspended','taken_over')"


def request_limit(path):
    if path in ("/sessions/delegate-many", "/sessions/graph/request", "/sessions/dispatch-task"):
        return 1024 * 1024
    return 64 * 1024


class SessionConflict(Exception):
    pass


class TopologyChanged(SessionConflict):
    pass


class DispatchRequestConflict(SessionConflict):
    pass


def _text(value, label, *, required=True, limit=10000):
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise ValueError(f"{label} 必须是长度不超过 {limit} 的有效文本")
    return value.strip()


def _digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass(frozen=True)
class PanelTreeRoot:
    """Internal panel principal. Never parsed from a client token."""
    session_id: str
    operator: bool = False


@dataclass(frozen=True)
class PanelMember:
    """Internal identity for a user-selected Graph sender, never accepted from JSON."""
    session_id: str
    graph_id: str
    operator: bool = False
