"""One-to-one conversations between Main sessions of different chats (Human 2026-12-05, message 54b69f92).

Singles talk to each other only one to one. Their direct messages are the team messages `messages.py send` already
records, kept in the pair's direct room (`conductor.rooms.direct_room`, `dm-<hash>`), which the two agent ids alone name:
the conversation stays when either session later changes between single and owner (message 27b4de82). This module lists
a session's conversations and reads one of them, for the session itself and for the Human's chat, which shows them.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from conductor import rooms
from storage import team_messages as messages
from storage.errors import ContractError
from storage.files import AGENT_ID, reject_symlink


def _agent(agents_root: Path, identity: dict[str, Any] | None, agent: str | None) -> str:
    """Whose conversations: a run's own, or outside a run the session the Human names."""
    own = (identity or {}).get("agentId")
    if identity is not None and agent not in (None, own):
        raise ContractError("room_denied", "A run reads only its own direct conversations")
    agent = own or agent
    if not agent:
        raise ContractError("team_agent_required", "Outside an agent run, name the session with --agent")
    if not messages.agent_exists(agents_root, agent):
        raise ContractError("message_recipient_unknown", f"No agent `{agent}` exists in this project")
    return agent


def conversations(runtime_root: Path, agent: str) -> list[dict[str, Any]]:
    """The session's direct conversations, the newest activity first."""
    base = Path(runtime_root) / "rooms"
    if not base.is_dir():
        return []
    reject_symlink(base)
    found = []
    for folder in sorted(base.iterdir()):
        if not rooms.DIRECT.fullmatch(folder.name) or folder.is_symlink() or not folder.is_dir():
            continue
        pair = rooms.participants(runtime_root, folder.name)
        if agent not in pair or len(pair) != 2:
            continue
        newest, _ = rooms.read(runtime_root, folder.name, 1)
        last = newest[-1] if newest else {}
        found.append({"room": folder.name, "with": next(name for name in pair if name != agent),
                      "entries": len(rooms.entry_paths(folder)),
                      "lastAt": last.get("createdAt"), "lastFrom": (last.get("from") or {}).get("agentId"),
                      "lastText": " ".join(str(last.get("text") or "").split())[:rooms.ROOM_PREVIEW_CHARS]})
    return sorted(found, key=lambda value: str(value.get("lastAt") or ""), reverse=True)


def list_of(runtime_root: Path, agents_root: Path, identity: dict[str, Any] | None, agent: str | None) -> dict[str, Any]:
    """`messages.py dms`: the session's direct conversations with who each other session is."""
    agent = _agent(agents_root, identity, agent)
    listed = conversations(runtime_root, agent)
    profiles = {item["with"]: rooms.profile(agents_root, item["with"]) for item in listed}
    return {"agentId": agent, "conversations": listed, "profiles": {name: value for name, value in profiles.items() if value}}


def view_of(runtime_root: Path, agents_root: Path, identity: dict[str, Any] | None, agent: str | None, other: str,
            limit: int) -> dict[str, Any]:
    """`messages.py dm`: the session's conversation with another session; empty while neither has written."""
    agent = _agent(agents_root, identity, agent)
    if not AGENT_ID.fullmatch(other or "") or other == agent:
        raise ContractError("message_recipient_unknown", "--with names another session of this project")
    if limit < 0:
        raise ContractError("room_limit_invalid", "--limit is 0 or more")
    room = rooms.direct_room(agent, other)
    if not rooms.directory(runtime_root, room).is_dir():
        profiles = {name: rooms.profile(agents_root, name) for name in (agent, other)}
        return {"room": room, "roomKind": "direct", "members": [], "entries": [], "with": other,
                "profiles": {name: value for name, value in profiles.items() if value}}
    return {**rooms.view(runtime_root, agents_root, identity, room, limit), "with": other}
