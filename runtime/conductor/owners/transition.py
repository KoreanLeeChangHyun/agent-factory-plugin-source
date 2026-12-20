"""A session's move between single and owner (사용자님 2026-12-05, messages 54b69f92 and 27b4de82).

"담당자는 지휘자에게 통제 받는 단독자": an owner is a single the conductor chat controls, and either becomes the other.
The session stays the same (agent ID, provider conversation, model); only the chat it belongs to changes
(`conductor.owners`, `joined` and `detached`). Nothing is copied: the screens show a session's runs in the chat it
belongs to now, so its questions and answers appear in one place at a time.

- `detach`: an owner leaves its conductor chat as a single. Its number, label and closed mark go, the chat's held
  target returns to `#0` when it named it, and it leaves the owners' room (the room's members are the chat's sessions).
  Its direct messages stay: a direct room is named by the two sessions alone (`conductor.rooms.direct_room`).
- `join`: a single becomes an owner of a conductor chat with the project's next number and joins its owners' room.

Neither moves a session that works now, has inputs waiting in the queue ledger or holds a pending reserved start
(`owner_busy`); the Human tries again when it has finished.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from conductor import owners as owner_set
from conductor.owners import reservations
from conductor.routing import commands as routing_commands
from conductor.routing import log as routing_log
from contracts import actions
from storage import team_messages as messages
from storage.errors import ContractError
from storage.files import AGENT_ID
from system.containment import now


def busy_reason(runtime_root: Path, agents_root: Path, agent: str) -> str | None:
    """Why a session cannot move now: it runs, inputs wait for it, or it holds a pending reserved start."""
    state = messages.latest_state(Path(agents_root) / agent)
    if state and state.get("status") not in messages.TERMINAL:
        return "owner_busy"
    if routing_commands.queued(runtime_root).get(agent):
        return "owner_busy"
    room = owner_set.room_in(runtime_root, agent)
    if reservations.listing(runtime_root, room, agent):
        return "owner_busy"
    return None


def _require_idle(runtime_root: Path, agents_root: Path, agent: str) -> None:
    reason = busy_reason(runtime_root, agents_root, agent)
    if reason:
        raise ContractError(reason, f"`{agent}` is working or has waiting inputs; try again when it has finished")


def _main_session(agents_root: Path, agent: str) -> None:
    directory = Path(agents_root) / agent
    role = (messages.latest_state(directory) or {}).get("role") or messages.session_record(directory).get("role")
    if not messages.agent_exists(Path(agents_root), agent) or role not in (None, "main"):
        raise ContractError("owner_not_single", f"`{agent}` is not a started Main session")


def detach(runtime_root: Path, agents_root: Path, primary: str, agent: str) -> dict[str, Any]:
    """Make owner `agent` of the chat whose first session is `primary` a single."""
    room = owner_set.owners_room(primary)
    if not isinstance(agent, str) or not AGENT_ID.fullmatch(agent):
        raise ContractError("owner_unknown", "Name the owner session to detach")
    if agent == primary:
        raise ContractError("owner_primary", "The chat's first session is the chat itself; it does not detach")
    _require_idle(runtime_root, agents_root, agent)

    def change(record):
        if not owner_set.belongs(record, room, agent):
            raise ContractError("owner_unknown", f"`{agent}` is not an owner session of `{room}`")
        chat = owner_set._chat(record, room)
        number = next((key for key, value in chat["numbers"].items() if value == agent), None)
        owner_set.keep_issued(record)  # Its number is never given to another session.
        chat["numbers"] = {key: value for key, value in chat["numbers"].items() if value != agent}
        chat["labels"] = {key: value for key, value in chat["labels"].items() if key != agent}
        chat["closed"] = {key: value for key, value in chat["closed"].items() if key != agent}
        cleared = chat.get("target") == agent
        if cleared:
            chat.pop("target")
        joined = dict(chat.get(owner_set.JOINED) or {})
        if agent in joined:
            joined.pop(agent)
            _set(chat, owner_set.JOINED, joined)
        else:
            _set(chat, owner_set.DETACHED, {**(chat.get(owner_set.DETACHED) or {}), agent: now()})
        return number, cleared
    number, cleared = owner_set._update(runtime_root, change)
    routing_log.record(runtime_root, primary, {"event": "detached", "agentId": agent, "number": number,
                                               **({"targetCleared": True} if cleared else {})})
    return {"kind": "owner-transition", "transition": "detach", "room": room, "primary": primary, "agentId": agent,
            "number": number, "targetCleared": cleared, "single": True}


def join(runtime_root: Path, agents_root: Path, primary: str, agent: str) -> dict[str, Any]:
    """Make single `agent` an owner of the chat whose first session is `primary`, with the project's next number."""
    room = owner_set.owners_room(primary)
    if not isinstance(agent, str) or not AGENT_ID.fullmatch(agent):
        raise ContractError("owner_unknown", "Name the single session to join")
    if agent == primary:
        raise ContractError("owner_primary", "The chat's first session is already its owner")
    _main_session(agents_root, agent)
    if owner_set.members(runtime_root, agents_root, owner_set.OWNERS_PREFIX + agent) != [agent]:
        raise ContractError("owner_has_owners", f"`{agent}` has sessions of its own; it does not join another chat")
    _require_idle(runtime_root, agents_root, agent)

    def change(record):
        current = owner_set.primary_of_record(record, agent)
        if current == primary:
            raise ContractError("owner_member", f"`{agent}` is already an owner of `{room}`")
        if current != agent:
            raise ContractError("owner_member", f"`{agent}` is an owner of another chat; detach it first")
        own = record["chats"].get(owner_set.OWNERS_PREFIX + agent, {})
        if any(value != agent for value in own.get("numbers", {}).values()) or own.get(owner_set.JOINED):
            raise ContractError("owner_has_owners", f"`{agent}` has sessions of its own; it does not join another chat")
        actions.require(actions.verdict(owner_set._add_reason(record)))
        owner_set.keep_issued(record)
        for name in record.get("retired") or ():  # A retired chat that joined it lets it go: one chat holds it at a time.
            _release(record["chats"].get(name), agent)
        chat = owner_set._chat(record, room)
        detached = dict(chat.get(owner_set.DETACHED) or {})
        if agent in detached:  # One of this chat's own sessions comes back.
            detached.pop(agent)
            _set(chat, owner_set.DETACHED, detached)
        else:
            _set(chat, owner_set.JOINED, {**(chat.get(owner_set.JOINED) or {}), agent: now()})
        number = owner_set._next_number(record)
        chat["numbers"] = dict(sorted({**chat["numbers"], number: agent}.items()))
        return number
    number = owner_set._update(runtime_root, change)
    routing_log.record(runtime_root, primary, {"event": "joined", "agentId": agent, "number": number})
    return {"kind": "owner-transition", "transition": "join", "room": room, "primary": primary, "agentId": agent,
            "number": number, "single": False}


def _release(chat: dict[str, Any] | None, agent: str) -> None:
    """Remove a joined session from a chat's record: its joined mark, number, label, closed mark and held target."""
    if not chat or agent not in (chat.get(owner_set.JOINED) or {}):
        return
    _set(chat, owner_set.JOINED, {key: value for key, value in chat[owner_set.JOINED].items() if key != agent})
    chat["numbers"] = {key: value for key, value in chat["numbers"].items() if value != agent}
    chat["labels"] = {key: value for key, value in chat["labels"].items() if key != agent}
    chat["closed"] = {key: value for key, value in chat["closed"].items() if key != agent}
    if chat.get("target") == agent:
        chat.pop("target")


def _set(chat: dict[str, Any], field: str, value: dict[str, str]) -> None:
    if value:
        chat[field] = dict(sorted(value.items()))
    else:
        chat.pop(field, None)


def detach_as(runtime_root, agents_root, identity, primary, agent, actor):
    owner_set._human(identity, actor)
    return detach(runtime_root, agents_root, primary, agent)


def join_as(runtime_root, agents_root, identity, primary, agent, actor):
    owner_set._human(identity, actor)
    return join(runtime_root, agents_root, primary, agent)
