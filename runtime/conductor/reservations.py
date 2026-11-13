"""Owner reservations: an owner of a conductor chat reserves one later start of itself (Human 2026-11-10, messages
bb9c0aa1 and 9621b2e8).

A reservation is one-time; repeating schedules are a different feature. Every owner has a hard maximum of pending
reservations, and a reservation lies between one minute and one day ahead. The chat (the extension) starts the owner
when its reservation is due and records it fired, or skipped when the chat was closed for more than a day past it. The
user sees every reservation in the chat and may cancel any of them. Each reservation has an importance that sets how
closely the chat watches its time: high every 5 seconds, normal every 10, low every 30 (Human 2026-11-10, message
3c7c9976). A reserved start grants no authority: the owner
acts only within work the user already asked of it.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from conductor import rooms
from storage import team_messages as messages
from storage.errors import ContractError
from storage.files import atomic_write_json, ensure_directory, find_project_anchor, safe_read_json
from system.containment import now

FOLDER = "reservations"
MAX_PENDING = 3
MIN_AHEAD = timedelta(minutes=1)
MAX_AHEAD = timedelta(hours=24)
# A run's outbox is relayed within seconds; the window allows for that delay.
RELAY_GRACE = timedelta(minutes=5)
NOTE_LIMIT = 500
# How often the chat checks a pending reservation's time, by its importance.
IMPORTANCE = {"high": 5, "normal": 10, "low": 30}
DEFAULT_IMPORTANCE = "normal"
PENDING, FIRED, SKIPPED, CANCELLED = "pending", "fired", "skipped", "cancelled"
FINISHED = (FIRED, SKIPPED)


def _time(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError) as error:
        raise ContractError("reservation_time_invalid", f"`{value}` is not an ISO 8601 time") from error
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed.astimezone(timezone.utc)


def _text(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def due_time(minutes: int | None, at: str | None, current: datetime | None = None) -> str:
    """The reserved time from `--in MINUTES` or `--at TIME`, inside the allowed window."""
    current = current or datetime.now(timezone.utc)
    if (minutes is None) == (at is None):
        raise ContractError("reservation_time_required", "Give --in MINUTES or --at TIME")
    due = current + timedelta(minutes=minutes) if minutes is not None else _time(at)
    if due - current < MIN_AHEAD - timedelta(seconds=1) or due - current > MAX_AHEAD:
        raise ContractError("reservation_time_invalid", "A reservation lies between 1 minute and 24 hours ahead")
    return _text(due)


def _owner_room(agents_root: Path, owner: str) -> str:
    """The owners' room of a Main owner; anyone else cannot reserve."""
    if not owner or rooms.team_of(agents_root, owner) != owner:
        raise ContractError("reservation_denied", "Only an owner (Main) session of a conductor chat reserves its own start")
    room = rooms.owners_room(owner)
    if owner not in rooms.owners(agents_root, room):
        raise ContractError("reservation_denied", "Only an owner (Main) session of a conductor chat reserves its own start")
    return room


def folder(runtime_root: Path, room: str) -> Path:
    if rooms.kind(room) != "owners":
        raise ContractError("room_invalid", "Reservations belong to an owners' room")
    return rooms.directory(runtime_root, room) / FOLDER


def listing(runtime_root: Path, room: str, owner: str | None = None, everything: bool = False) -> list[dict[str, Any]]:
    """The room's reservations, soonest first: pending ones, or every one with everything."""
    path = folder(runtime_root, room)
    if not path.is_dir():
        return []
    found = []
    for item in sorted(path.glob("msg-*.json")):
        if item.is_symlink():
            continue
        try:
            value = safe_read_json(item)
        except (ContractError, OSError, ValueError):
            continue
        if not isinstance(value, dict) or not isinstance(value.get("dueAt"), str):
            continue
        if (owner and value.get("owner") != owner) or (not everything and value.get("status") != PENDING):
            continue
        found.append(value)
    return sorted(found, key=lambda value: value["dueAt"])


def check(runtime_root: Path, agents_root: Path, owner: str, due: str, note: str,
          importance: str = DEFAULT_IMPORTANCE) -> str:
    """Validate a reservation before it is written; returns the owners' room."""
    room = _owner_room(agents_root, owner)
    if importance not in IMPORTANCE:
        raise ContractError("reservation_importance_invalid", "Importance is high, normal or low")
    if not isinstance(note, str) or not note.strip() or len(note) > NOTE_LIMIT:
        raise ContractError("reservation_note_invalid", f"Say in 1 to {NOTE_LIMIT} characters what the start is for")
    current = datetime.now(timezone.utc)
    when = _time(due)
    if when < current - RELAY_GRACE or when - current > MAX_AHEAD + RELAY_GRACE:
        raise ContractError("reservation_time_invalid", "A reservation lies between 1 minute and 24 hours ahead")
    if len(listing(runtime_root, room, owner)) >= MAX_PENDING:
        raise ContractError("reservation_limit", f"An owner holds at most {MAX_PENDING} pending reservations; cancel one first")
    return room


def add(runtime_root: Path, agents_root: Path, sender: dict[str, Any], due: str, note: str,
        reservation_id: str | None = None, importance: str = DEFAULT_IMPORTANCE) -> dict[str, Any]:
    """Record a reservation of the sender's own later start."""
    owner = sender.get("agentId") or ""
    if reservation_id:
        for value in listing(runtime_root, rooms.owners_room(owner), owner, everything=True) if owner else []:
            if value.get("id") == reservation_id:
                return {"reservation": value, "duplicate": True}
    room = check(runtime_root, agents_root, owner, due, note, importance)
    value = {"schemaVersion": messages.SCHEMA_VERSION, "id": reservation_id or messages.new_id("msg"), "room": room,
             "owner": owner, "dueAt": _text(_time(due)), "note": note.strip(), "importance": importance,
             "checkSeconds": IMPORTANCE[importance], "status": PENDING, "createdAt": now()}
    path = folder(runtime_root, room)
    ensure_directory(path, find_project_anchor(path))
    atomic_write_json(path / f"{value['id']}.json", value)
    return {"reservation": value, "duplicate": False}


def _find(runtime_root: Path, room: str, reservation_id: str) -> tuple[Path, dict[str, Any]]:
    if not messages.MESSAGE_ID.fullmatch(reservation_id or ""):
        raise ContractError("reservation_unknown", f"No reservation `{reservation_id}`")
    path = folder(runtime_root, room) / f"{reservation_id}.json"
    if not path.is_file() or path.is_symlink():
        raise ContractError("reservation_unknown", f"No reservation `{reservation_id}`")
    return path, safe_read_json(path)


def _close(runtime_root: Path, room: str, reservation_id: str, status: str, owner: str | None = None,
           by: str = "human") -> dict[str, Any]:
    path, value = _find(runtime_root, room, reservation_id)
    if owner and value.get("owner") != owner:
        raise ContractError("reservation_denied", "An owner cancels only its own reservations")
    if value.get("status") != PENDING:
        return {"reservation": value, "changed": False}
    value = {**value, "status": status, "closedAt": now(), "closedBy": by}
    atomic_write_json(path, value)
    return {"reservation": value, "changed": True}


def cancel(runtime_root: Path, agents_root: Path, room: str | None, reservation_id: str,
           sender: dict[str, Any] | None = None) -> dict[str, Any]:
    """Cancel a pending reservation: an owner its own, the user any."""
    if sender and sender.get("agentId"):
        owner = sender["agentId"]
        return _close(runtime_root, _owner_room(agents_root, owner), reservation_id, CANCELLED, owner, by=owner)
    if not room:
        raise ContractError("room_required", "Name the owners' room with --room")
    return _close(runtime_root, room, reservation_id, CANCELLED)


def finish(runtime_root: Path, room: str, reservation_id: str, status: str) -> dict[str, Any]:
    """The chat records that it started the owner (fired) or let a long-overdue reservation go (skipped)."""
    if status not in FINISHED:
        raise ContractError("reservation_status_invalid", "A reservation ends fired or skipped")
    return _close(runtime_root, room, reservation_id, status, by="chat")
