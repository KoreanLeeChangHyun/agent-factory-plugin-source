"""Owner session names kept after the conductor removal and, in `reservations`, the owners' reserved starts.

An owner (담당자) is a Main session; the helpers (보조자) it dispatches are performer runs. The conductor's owner set
(numbers, labels, closed and hidden owners, the held `#N` target and moves between chats) was removed (사용자님
2026-12-20, message 98f90619); its record is read only through `conductor.records`.

Two names stay because stored records use them. An internal session `<primary>-c<N>` of an old conductor chat belongs
to `<primary>` (`primary_of`), and an owner's reservations are kept in the room folder `owners-<primary>`
(`owners_room`), where earlier reservations already wait.
"""
from __future__ import annotations

import re

OWNERS_PREFIX = "owners-"
# An internal Main session of an old conductor chat: `<primary>-c<N>` (extension session-controller.ts INTERNAL_SESSION).
LANE = re.compile(r"^(.+)-c(\d+)$")


def primary_of(agent_id: str) -> str:
    """The chat's first session: itself, or the session an internal `-c<N>` session belongs to."""
    match = LANE.fullmatch(agent_id or "")
    return match.group(1) if match else agent_id


def owners_room(agent_id: str) -> str:
    """The room folder that keeps an owner's reservations (`owners-<primary>`, the name earlier records use)."""
    return OWNERS_PREFIX + primary_of(agent_id)
