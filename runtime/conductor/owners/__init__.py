"""The owner set of the project's conductor chats (refactoring unit P13, K16, K18) and, in `reservations`, the owners'
reserved starts (D2, unit P12).

One record, `owners.json` in the project's runtime directory, holds per owners' room (`owners-<primary>`) the owners'
numbers (`A01` …, unique across the project), their labels and which owners are closed, and the project's display
limit. The limit is one project value: every window and device shows the same owners and routing follows it (Q3,
decision 382e6bb5). The open owners past the limit, in number order, are hidden ("숨긴 담당자", Human 2026-11-25, message
c405bef5): room mentions and room delivery skip them; they keep their own work. Until a limit is recorded the plugin
hides no one, because it cannot know the count a window shows. The record absorbs the rooms' `numbers.json` files: a
room without a record entry still reads its earlier file, and every write goes to the record.

The extension keeps its own copy until unit E9 displays this record (project snapshot `owners`). Each owner carries
`canAddOwner`, `canClose` and `canRename`, computed by the functions the `messages.py owner-*` commands check.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Iterable, Mapping

from contracts import actions
from storage import screen_changes
from storage import team_messages as messages
from storage.errors import ContractError
from storage.files import AGENT_ID, atomic_write_json, ensure_directory, file_lock, find_project_anchor, safe_read_json
from system.containment import now

FILE = "owners.json"
LOCK = ".owners.lock"
SCHEMA_VERSION = 1
# The count an owner window starts with (extension owner-display, `flowSessionLimit` default).
DEFAULT_LIMIT = 5
OWNERS_PREFIX = "owners-"
# An internal Main session of a chat: `<primary>-c<N>` (extension session-controller.ts INTERNAL_SESSION).
LANE = re.compile(r"^(.+)-c(\d+)$")
NUMBER = re.compile(r"^A\d{2,3}$")
# Earlier per-room number files, read while a room has no record entry.
NUMBERS_FILE = "numbers.json"
LABEL_LIMIT = 200
# The project's conductor designation (conductor/routing/designation.py, unit P14), read for its demoted chats.
DESIGNATION_FILE = "conductor.json"


def primary_of(agent_id: str) -> str:
    """The chat's primary Main session: itself, or the session an internal `-c<N>` session belongs to."""
    match = LANE.fullmatch(agent_id or "")
    return match.group(1) if match else agent_id


def owners_room(agent_id: str) -> str:
    """The owners' room of the conductor chat a Main session belongs to."""
    return OWNERS_PREFIX + primary_of(agent_id)


def _room(room: str) -> str:
    if not isinstance(room, str) or not room.startswith(OWNERS_PREFIX) or not AGENT_ID.fullmatch(room):
        raise ContractError("room_invalid", "The owner set is kept per owners' room, owners-<primary agent id>")
    return room


def _order(number: str | None) -> float:
    return int(number[1:]) if number and NUMBER.fullmatch(number) else float("inf")


def display(sessions: Iterable[Mapping[str, Any]], count: int | None) -> dict[str, Any]:
    """Which owners are shown: the first open owners by number, up to the limit; the open owners past it are hidden.
    A closed owner is not counted. Without a recorded limit every open owner is shown."""
    ordered = sorted(sessions, key=lambda session: _order(session.get("number")))
    open_ids = list(dict.fromkeys(session["agentId"] for session in ordered if not session.get("closed")))
    shown = open_ids if count is None else open_ids[:count]
    return {"count": count, "agentIds": shown, "open": len(open_ids), "hidden": open_ids[len(shown):]}


# -- the record ----------------------------------------------------------------------------------------------------

def _legacy(runtime_root: Path) -> dict[str, dict[str, str]]:
    """The earlier `rooms/<owners room>/numbers.json` files, by room."""
    base = Path(runtime_root) / "rooms"
    found: dict[str, dict[str, str]] = {}
    if not base.is_dir() or base.is_symlink():
        return found
    for folder in sorted(base.glob(OWNERS_PREFIX + "*")):
        path = folder / NUMBERS_FILE
        if not AGENT_ID.fullmatch(folder.name) or folder.is_symlink() or not path.is_file() or path.is_symlink():
            continue
        try:
            value = safe_read_json(path)
        except (ContractError, OSError, ValueError):
            continue
        numbers = _numbers(value.get("numbers") if isinstance(value, dict) else None)
        if numbers:
            found[folder.name] = numbers
    return found


def _numbers(value: Any) -> dict[str, str]:
    return {key: agent for key, agent in (value if isinstance(value, dict) else {}).items()
            if isinstance(key, str) and NUMBER.fullmatch(key) and isinstance(agent, str) and AGENT_ID.fullmatch(agent)}


def _strings(value: Any) -> dict[str, str]:
    return {key: item for key, item in (value if isinstance(value, dict) else {}).items()
            if isinstance(key, str) and AGENT_ID.fullmatch(key) and isinstance(item, str)}


def _stored(runtime_root: Path) -> dict[str, Any]:
    path = Path(runtime_root) / FILE
    if not path.is_file():
        return {}
    try:
        value = safe_read_json(path)
    except (ContractError, OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _retired(runtime_root: Path) -> set[str]:
    """The owners' rooms of the chats the designation demoted (unit E8): they keep their record but are no conductor
    chat's owners any more, so they are not counted, hidden or shown (the extension's `demoteConductors`, unit E9)."""
    path = Path(runtime_root) / DESIGNATION_FILE
    try:
        value = safe_read_json(path) if path.is_file() else {}
    except (ContractError, OSError, ValueError):
        return set()
    if not isinstance(value, dict):
        return set()
    current = value.get("agentId") if isinstance(value.get("agentId"), str) else None
    return {owners_room(item["agentId"]) for item in value.get("demoted") or []
            if isinstance(item, dict) and isinstance(item.get("agentId"), str) and AGENT_ID.fullmatch(item["agentId"])
            and item["agentId"] != current}


def read(runtime_root: Path) -> dict[str, Any]:
    """The owner set: the recorded limit (or None) and per owners' room its numbers, labels and closed owners.
    `retired` names the rooms of demoted conductor chats, which `_sessions` and `view` leave out."""
    value = _stored(runtime_root)
    limit = value.get("limit")
    chats = {}
    for room, chat in (value.get("chats") if isinstance(value.get("chats"), dict) else {}).items():
        if isinstance(room, str) and room.startswith(OWNERS_PREFIX) and AGENT_ID.fullmatch(room) and isinstance(chat, dict):
            chats[room] = {"numbers": _numbers(chat.get("numbers")), "labels": _strings(chat.get("labels")),
                           "closed": _strings(chat.get("closed"))}
    for room, numbers in _legacy(runtime_root).items():
        chats.setdefault(room, {"numbers": numbers, "labels": {}, "closed": {}})
    return {"limit": limit if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0 else None,
            "chats": dict(sorted(chats.items())), "retired": _retired(runtime_root)}


def _update(runtime_root: Path, change) -> dict[str, Any]:
    """Apply `change(record)` under the project's owner lock, write the record and mark the project snapshot."""
    root = Path(runtime_root)
    ensure_directory(root, find_project_anchor(root))
    with file_lock(root / LOCK):
        record = read(runtime_root)
        result = change(record)
        atomic_write_json(root / FILE, {"schemaVersion": SCHEMA_VERSION,
                                        **({"limit": record["limit"]} if record["limit"] else {}),
                                        "chats": record["chats"], "updatedAt": now()})
    screen_changes.mark(root, screen_changes.PROJECT)
    return result


def _chat(record: dict[str, Any], room: str) -> dict[str, Any]:
    return record["chats"].setdefault(room, {"numbers": {}, "labels": {}, "closed": {}})


def numbers(runtime_root: Path, room: str) -> dict[str, str]:
    """The owner numbers of an owners' room; empty when none were recorded."""
    return dict(read(runtime_root)["chats"].get(room, {}).get("numbers", {}))


def set_numbers(runtime_root: Path, room: str, assignments: Mapping[str, str]) -> dict[str, str]:
    """Replace a room's numbers with the ones its chat shows (`messages.py numbers`; the caller checks the owners)."""
    ordered = dict(sorted(assignments.items()))

    def change(record):
        _chat(record, _room(room))["numbers"] = ordered
    _update(runtime_root, change)
    return ordered


# -- which owners are shown ------------------------------------------------------------------------------------------

def _sessions(record: dict[str, Any]) -> list[dict[str, Any]]:
    found = []
    for room, chat in record["chats"].items():
        if room in record.get("retired", ()):
            continue
        numbered = {agent: number for number, agent in chat["numbers"].items()}
        for agent in sorted({*numbered, *chat["labels"], *chat["closed"]}):
            found.append({"agentId": agent, "number": numbered.get(agent), "closed": agent in chat["closed"]})
    return found


def hidden(runtime_root: Path) -> set[str]:
    """The open owners past the project's recorded limit; nobody before a limit is recorded."""
    record = read(runtime_root)
    return set(display(_sessions(record), record["limit"])["hidden"])


# -- allowed actions -------------------------------------------------------------------------------------------------

def _add_reason(record: dict[str, Any]) -> str | None:
    shown = display(_sessions(record), record["limit"])
    return "owner_limit_reached" if record["limit"] is not None and shown["open"] >= record["limit"] else None


def _close_reason(record: dict[str, Any], room: str, agent: str) -> str | None:
    chat = record["chats"].get(room, {"numbers": {}, "closed": {}})
    if agent == primary_of(agent):
        return "owner_primary"
    if agent in chat["closed"]:
        return "owner_closed"
    return None


def _rename_reason(agents_root: Path, agent: str) -> str | None:
    return None if messages.agent_exists(agents_root, agent) else "owner_not_started"


def _owner_actions(record: dict[str, Any], agents_root: Path, room: str, agent: str, add: dict[str, Any]) -> dict[str, Any]:
    return {"canAddOwner": add, "canClose": actions.verdict(_close_reason(record, room, agent)),
            "canRename": actions.verdict(_rename_reason(agents_root, agent))}


def view(runtime_root: Path, agents_root: Path) -> dict[str, Any] | None:
    """The owner set as the project snapshot's `owners` shows it; None when no owner set is recorded."""
    record = read(runtime_root)
    if not set(record["chats"]) - record["retired"] and record["limit"] is None:
        return None
    shown = display(_sessions(record), record["limit"])
    add = actions.verdict(_add_reason(record))
    chats = []
    for room, chat in record["chats"].items():
        if room in record["retired"]:
            continue
        numbered = {agent: number for number, agent in chat["numbers"].items()}
        entries = []
        for agent in sorted({*numbered, *chat["labels"], *chat["closed"]}, key=lambda name: (_order(numbered.get(name)), name)):
            entry = {"agentId": agent, "number": numbered.get(agent), "closed": agent in chat["closed"],
                     "hidden": agent in shown["hidden"], "started": messages.agent_exists(agents_root, agent),
                     "actions": _owner_actions(record, agents_root, room, agent, add)}
            if agent in chat["labels"]:
                entry["label"] = chat["labels"][agent]
            if agent in chat["closed"]:
                entry["closedAt"] = chat["closed"][agent]
            entries.append(entry)
        chats.append({"room": room, "primary": room[len(OWNERS_PREFIX):], "owners": entries, "actions": {"canAddOwner": add}})
    return {"limit": {"count": record["limit"], "recorded": record["limit"] is not None}, "open": shown["open"],
            "shown": shown["agentIds"], "hidden": shown["hidden"], "actions": {"canAddOwner": add}, "chats": chats}


# -- changes (Human only; `messages.py owner-*`) ----------------------------------------------------------------------

def _human(identity: dict[str, Any] | None, actor: str | None) -> None:
    if identity is not None or actor != "human":
        raise ContractError("team_actor_required", "Only the Human's chat changes the owner set, with --actor human")


def _member(room: str, agent: str) -> str:
    """An agent of the room's chat: its primary session or one of its `-c<N>` sessions."""
    if not isinstance(agent, str) or not AGENT_ID.fullmatch(agent) or owners_room(agent) != room:
        raise ContractError("owner_unknown", f"`{agent}` is not an owner session of `{room}`")
    return agent


def _next_number(record: dict[str, Any]) -> str:
    highest = max((_order(number) for chat in record["chats"].values() for number in chat["numbers"]), default=0)
    return "A" + str(int(highest) + 1).zfill(2)


def add(runtime_root: Path, room: str, agent: str) -> dict[str, Any]:
    """Number an owner session of a chat at once, before its first message; a numbered owner keeps its number.

    The chat's primary session is its first owner and is numbered the same way when the chat first shows it (unit E9);
    it is the chat itself, not an added owner, so the display limit does not refuse it."""
    room, agent = _room(room), _member(_room(room), agent)

    def change(record):
        chat = _chat(record, room)
        known = next((number for number, value in chat["numbers"].items() if value == agent), None)
        if known:
            return known
        if agent != primary_of(agent):
            actions.require(actions.verdict(_add_reason(record)))
        number = _next_number(record)
        chat["numbers"] = dict(sorted({**chat["numbers"], number: agent}.items()))
        return number
    return {"room": room, "agentId": agent, "number": _update(runtime_root, change)}


def set_closed(runtime_root: Path, room: str, agent: str, closed: bool) -> dict[str, Any]:
    """Close or reopen a numbered owner session; the chat's primary session stays open."""
    room, agent = _room(room), _member(_room(room), agent)

    def change(record):
        chat = _chat(record, room)
        if agent not in chat["numbers"].values():
            raise ContractError("owner_unknown", f"`{agent}` has no number in `{room}`")
        if closed:
            actions.require(actions.verdict(_close_reason(record, room, agent)))
            chat["closed"] = {**chat["closed"], agent: now()}
        elif agent not in chat["closed"]:
            raise ContractError("owner_not_closed", f"`{agent}` is not closed")
        else:
            chat["closed"] = {key: value for key, value in chat["closed"].items() if key != agent}
        return agent in chat["closed"]
    return {"room": room, "agentId": agent, "closed": _update(runtime_root, change)}


def set_label(runtime_root: Path, agents_root: Path, room: str, agent: str, label: str) -> dict[str, Any]:
    """Name the area an owner session is responsible for; an empty label removes it."""
    room, agent = _room(room), _member(_room(room), agent)
    if not isinstance(label, str) or re.search(r"[\r\n\0]", label) or len(label.strip()) > LABEL_LIMIT:
        raise ContractError("owner_label_invalid", f"A label is one line of at most {LABEL_LIMIT} characters")
    actions.require(actions.verdict(_rename_reason(agents_root, agent)))
    text = label.strip()

    def change(record):
        labels = {key: value for key, value in _chat(record, room)["labels"].items() if key != agent}
        if text:
            labels[agent] = text
        _chat(record, room)["labels"] = dict(sorted(labels.items()))
    _update(runtime_root, change)
    return {"room": room, "agentId": agent, "label": text or None}


def set_limit(runtime_root: Path, count: int) -> dict[str, Any]:
    """Record the project's display limit, the number of open owners every window shows."""
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        raise ContractError("owner_limit_invalid", "The owner limit is a whole number of 1 or more")

    def change(record):
        record["limit"] = count
    _update(runtime_root, change)
    return {"limit": {"count": count, "recorded": True}}


def add_as(runtime_root, identity, room, agent, actor):
    _human(identity, actor)
    return add(runtime_root, room, agent)


def close_as(runtime_root, identity, room, agent, closed, actor):
    _human(identity, actor)
    return set_closed(runtime_root, room, agent, closed)


def label_as(runtime_root, agents_root, identity, room, agent, label, actor):
    _human(identity, actor)
    return set_label(runtime_root, agents_root, room, agent, label)


def limit_as(runtime_root, identity, count, actor):
    _human(identity, actor)
    return set_limit(runtime_root, count)


def view_of(runtime_root: Path, agents_root: Path) -> dict[str, Any]:
    """`messages.py owners`: the set as the project snapshot shows it (read-only, for anyone)."""
    return {"owners": view(runtime_root, agents_root)}
