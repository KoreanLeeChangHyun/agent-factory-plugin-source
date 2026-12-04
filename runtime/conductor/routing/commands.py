"""Routing on the conductor queue (refactoring unit P14, K17): a chat's owners read from the plugin's own records,
the decision (`rules.decide`), its routing log lines and the input queued in the ledger for the chosen owner.

The owners of a conductor chat are its first session and its numbered owner sessions (`conductor.owners`, `owners.json`),
with the hidden owners of the project's display limit, the closed ones and the labels; whether each is busy comes from
its latest run state, and how many inputs wait for it from the queue ledger. Its dialogue is its latest request. A
caller that holds more of the chat's state (a window's recent dialogue, an owner it is adding) passes it as overrides.
Queued inputs that wait for an owner now hidden, closed or busy move to a free owner (`reroute`), recorded as
`redistributed`.

The chat's held target (`target`): a message starting with `#N` holds owner AN as the chat's target and `#0` returns to
automatic assignment (사용자님 2026-12-05, messages 4d4c56fe and a37eb250). The command reads the text, holds the
target in the owner set, logs a `target` line and returns the rest of the message, which the caller then sends.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Mapping

from conductor import owners as owner_set
from conductor.queue import sends as queue_sends
from conductor.routing import log as routing_log
from conductor.routing import rules
from storage import team_messages as messages
from storage.errors import ContractError
from storage.files import AGENT_ID

REQUEST_EXCERPT = 2000


def queued(runtime_root: Path) -> dict[str, list[dict[str, Any]]]:
    """The inputs still queued in the ledger, by agent."""
    ledger = queue_sends.reader(runtime_root)
    if ledger is None:
        return {}
    try:
        rows = ledger.connection().execute("SELECT * FROM sends WHERE status='queued' ORDER BY seq").fetchall()
    except sqlite3.Error:
        return {}
    finally:
        ledger.close()
    found: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        found.setdefault(row["agent_id"], []).append(queue_sends.entry(row))
    return found



def _request(agents_root: Path, agent_id: str, state: Mapping[str, Any] | None) -> str | None:
    if not state or not state.get("runId"):
        return None
    path = Path(agents_root) / agent_id / "runs" / str(state["runId"]) / "request.md"
    try:
        return path.read_text(encoding="utf-8", errors="replace")[:REQUEST_EXCERPT] if path.is_file() and not path.is_symlink() else None
    except OSError:
        return None


def _order(number: str | None) -> float:
    return int(number[1:]) if isinstance(number, str) and owner_set.NUMBER.fullmatch(number) else float("inf")


def _require_primary(primary: str) -> None:
    if not isinstance(primary, str) or not AGENT_ID.fullmatch(primary) or owner_set.primary_of(primary) != primary:
        raise ContractError("invalid_agent_id", "Name the chat's first session, not one of its internal sessions")


def chat_view(runtime_root: Path, agents_root: Path, primary: str, overrides: Mapping[str, Any] | None = None) -> rules.Chat:
    """The routing view of the conductor chat whose first session is `primary`."""
    _require_primary(primary)
    overrides = dict(overrides or {})
    room = owner_set.owners_room(primary)
    record = owner_set.read(runtime_root)
    chat = record["chats"].get(room, {"numbers": {}, "labels": {}, "closed": {}})
    numbered = {agent: number for number, agent in chat["numbers"].items()}
    hidden = owner_set.hidden(runtime_root)
    agents = {primary, *numbered, *chat["labels"], *chat["closed"], *(chat.get(owner_set.JOINED) or {})}
    if Path(agents_root).is_dir():
        agents |= {path.name for path in Path(agents_root).iterdir()
                   if AGENT_ID.fullmatch(path.name) and owner_set.primary_of(path.name) == primary and path.is_dir()}
    # A session the chat detached is a single now; one it joined is its owner (`conductor.owners.transition`).
    agents = {agent for agent in agents if agent == primary or owner_set.belongs(record, room, agent)}
    waiting = queued(runtime_root)
    # A window's state may still name a session that moved; the owner set decides who belongs to the chat.
    given = {item["agentId"]: item for item in overrides.get("owners") or [] if isinstance(item, Mapping) and item.get("agentId")
             and (item["agentId"] == primary or owner_set.belongs(record, room, item["agentId"]))}
    owners = []
    for agent in sorted(agents | set(given), key=lambda name: (_order(numbered.get(name)), name != primary, name)):
        state = messages.latest_state(Path(agents_root) / agent)
        request = _request(agents_root, agent, state)
        entry = {"agentId": agent, "number": numbered.get(agent), "label": chat["labels"].get(agent),
                 "closed": agent in chat["closed"], "hidden": agent in hidden,
                 "busy": bool(state) and state.get("status") not in messages.TERMINAL,
                 "waiting": len(waiting.get(agent, [])),
                 "messages": [{"role": "user", "text": request}] if request else []}
        entry.update({key: value for key, value in given.get(agent, {}).items() if key != "agentId"})
        owners.append({key: value for key, value in entry.items() if value is not None})
    can_add = overrides.get("canAdd")
    if can_add is None:
        shown = owner_set.view(runtime_root, agents_root)
        can_add = shown is None or shown["actions"]["canAddOwner"]["allowed"]
    held = owner_set.target_of(chat)
    return rules.Chat(primary=primary, owners=owners, can_add=bool(can_add),
                      recent=list(overrides.get("recent") or []), outputs=list(overrides.get("outputs") or []),
                      target=held["agentId"] if held else None)


def _message_record(message: Mapping[str, Any], decision: Mapping[str, Any]) -> dict[str, Any]:
    fields = {key: value for key, value in decision.items() if key not in ("routing", "created", "reasonCode", "continuation", "newSession")}
    return {"event": "decided", "messageId": message.get("messageId"), **fields}


def route(runtime_root: Path, agents_root: Path, ledger_path: Path | None, *, primary: str, message: Mapping[str, Any],
          chat_id: str | None = None, overrides: Mapping[str, Any] | None = None, infer: rules.Inference | None = None) -> dict[str, Any]:
    """Decide where the message goes, log the decision and, with a ledger path, queue it for the chosen owner."""
    if not isinstance(message, Mapping) or not isinstance(message.get("text"), str) or not message["text"].strip():
        raise ContractError("request_invalid", "A message to route needs its text")
    chat = chat_view(runtime_root, agents_root, primary, overrides)
    log_id = chat_id or primary
    message_id = message.get("messageId")
    secure = message.get("secure") is True
    if message_id:
        received = {"event": "received", "messageId": message_id, "text": message["text"],
                    "attachments": len(message.get("attachments") or []), "routed": True}
        for key in ("sessionTarget", "newSession", "mentions"):
            if message.get(key):
                received[key] = message[key]
        number = rules.addressed_number(message["text"]) if not message.get("sessionTarget") and not message.get("newSession") else None
        if number:
            received["addressedNumber"] = number
        routing_log.record(runtime_root, log_id, received, hidden=secure)
    try:
        decision = rules.decide(chat, message, infer=infer)
    except ContractError as error:
        if message_id:
            routing_log.record(runtime_root, log_id, {"event": "failed", "messageId": message_id,
                                                      "reason": "routing: " + error.message})
        raise
    if message_id:
        routing_log.record(runtime_root, log_id, _message_record(message, decision))
    result: dict[str, Any] = {"kind": "routing-decision", "chatId": log_id, "primary": primary, "decision": decision}
    if ledger_path is not None:
        dispatch = message.get("dispatchId") or message.get("deliveryId")
        if not isinstance(dispatch, str) or not dispatch:
            raise ContractError("invalid_dispatch_id", "Queueing a routed message needs its dispatchId (or deliveryId)")
        execution = {**dict(message.get("execution") or {}), "routing": {**decision["routing"], "flexible": decision["flexible"]}}
        ledger = queue_sends.Ledger(ledger_path)
        try:
            result["enqueued"] = ledger.enqueue(decision["agentId"], {
                "dispatchId": dispatch, "text": message["text"], "messageId": message_id,
                "attachments": list(message.get("attachments") or []), "execution": execution})
        finally:
            ledger.close()
    return result


def reroute(runtime_root: Path, agents_root: Path, ledger_path: Path, *, primary: str, chat_id: str | None = None,
            overrides: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Move the chat's queued inputs whose owner is now hidden, closed or busy to a free owner (`ownersChanged`)."""
    chat = chat_view(runtime_root, agents_root, primary, overrides)
    sessions = {item["agentId"] for item in chat.owners}
    waiting = []
    for agent, items in queued(runtime_root).items():
        if agent not in sessions:
            continue
        for item in items:
            routing = (item.get("execution") or {}).get("routing") or {}
            execution = item.get("execution") or {}
            waiting.append({"id": item["id"], "messageId": item.get("messageId"), "agentId": agent,
                            "flexible": routing.get("flexible") is True,
                            "ownerWork": bool(execution.get("ownerWork") or execution.get("intentAnswer") or execution.get("deliveryId"))})
    moves = rules.redistribute(chat, waiting)
    ledger = queue_sends.Ledger(ledger_path)
    moved = []
    try:
        for move in moves:
            moved.append({**move, "input": ledger.retarget(move["from"], move["id"], move["to"])})
            if move.get("messageId"):
                routing_log.record(runtime_root, chat_id or primary, {"event": "redistributed", **{key: move[key] for key in
                                   ("messageId", "from", "to", "number", "reason") if move.get(key) is not None}})
    finally:
        ledger.close()
    return {"kind": "routing-moves", "chatId": chat_id or primary, "primary": primary, "moved": moved}


def target(runtime_root: Path, *, primary: str, chat_id: str | None = None, text: str | None = None,
           value: int | None = None, message_id: str | None = None) -> dict[str, Any]:
    """The chat's held target: read it, or set it from a message's leading `#N` (`text`) or from `#value`.

    A text that does not start with `#N` changes nothing (`directive` false, `body` the whole text). A refused `#N`
    (`target_unknown`, `target_closed`, `target_hidden`) changes nothing either and is raised."""
    _require_primary(primary)
    room = owner_set.owners_room(primary)
    log_id = chat_id or primary
    result: dict[str, Any] = {"kind": "routing-target", "chatId": log_id, "primary": primary}
    directive = rules.target_directive(text) if text is not None else None
    if value is None and directive is None:
        return {**result, "directive": False, "target": owner_set.target(runtime_root, room),
                **({"body": text} if text is not None else {})}
    wanted = directive["value"] if directive else value
    try:
        held = owner_set.set_target(runtime_root, room, wanted)
    except ContractError as error:
        routing_log.record(runtime_root, log_id, {"event": "target", "messageId": message_id,
                                                  "requested": owner_set.number_of(wanted) if wanted else None, "refused": error.code})
        raise
    routing_log.record(runtime_root, log_id, {"event": "target", "messageId": message_id,
                                              "from": (held["previous"] or {}).get("number"), "to": (held["target"] or {}).get("number")})
    return {**result, "directive": True, "target": held["target"], "previous": held["previous"], "changed": held["changed"],
            "body": directive["body"] if directive else ""}
