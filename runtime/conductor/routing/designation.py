"""The project's one conductor chat (refactoring unit P14, K15): its record, ON and OFF, and its recovery.

One conductor chat per project, always titled "지휘자" (Human 2026-10-20, message 03274d73; 2026-11-25, message 776deeaa:
"지휘자는 1개여야함"). The extension kept the designation per VS Code workspace (`agentFactory.mainChat.conductorChats`,
`conductorEnabled`) and repaired it from the owner window's flow records; a workspace that lost its identity created a
second conductor (2026-11-21). The record is now `conductor.json` in the project's runtime directory, written under one
lock, so concurrent ON requests designate one chat and every window reads the same one.

- ON keeps the recorded conductor while its first session still exists (or has not started yet). Without one it takes
  the earliest conductor chat of the flow records the caller passes (`recorded_conductors`), else the requesting chat.
- A later conductor chat is demoted: it is listed under `demoted`, keeps its records and its name becomes
  "지휘자 (정리됨)" (Human 2026-11-25, message 14073c41). Nothing is deleted. Once a conductor is kept, a flow record's
  conductor chat whose session was deleted is demoted as well, so its owners are not counted beside the kept one's.
- OFF keeps the record, so the next ON reopens the same chat.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from storage import screen_changes
from storage import team_messages as messages
from storage.errors import ContractError
from storage.files import AGENT_ID, atomic_write_json, ensure_directory, file_lock, find_project_anchor, safe_read_json
from system.containment import now

FILE = "conductor.json"
LOCK = ".conductor.lock"
SCHEMA_VERSION = 1
CONDUCTOR_CHAT_TITLE = "지휘자"
# The name a chat keeps after it stops being its project's conductor: the conductor's name stays reserved.
DEMOTED_CONDUCTOR_TITLE = "지휘자 (정리됨)"
NUMBER = re.compile(r"^A(\d+)$")
LANE = re.compile(r"-c\d+$")
INFINITY = float("inf")


def rename_refusal(conductor: bool, title: str) -> str | None:
    """Why a new chat name is refused: the conductor's name is fixed, and another chat cannot take it."""
    if conductor:
        return "fixed"
    return "reserved" if (title or "").strip() == CONDUCTOR_CHAT_TITLE else None


# -- the flow records the extension kept (`agentFactory.controlCenter.messageFlows`) --------------------------------

def _order(value: Any) -> float:
    match = NUMBER.fullmatch(value or "") if isinstance(value, str) else None
    return int(match.group(1)) if match else INFINITY


def _primary(flow: Mapping[str, Any]) -> str | None:
    """The chat's primary Main session: owner sessions `<primary>-cN` share it; the lowest-numbered session decides."""
    numbers = flow.get("sessionNumbers") or {}
    sessions = list(dict.fromkeys([*numbers, *(route.get("agentId") for route in flow.get("routes") or []),
                                   *(run.get("agentId") for output in flow.get("outputs") or [] for run in output.get("runs") or [])]))
    sessions = [agent for agent in sessions if isinstance(agent, str) and agent.startswith("main-")]
    if not sessions:
        return None
    first = sorted(sessions, key=lambda agent: _order(numbers.get(agent)))[0]
    return LANE.sub("", first)


def _age(flow: Mapping[str, Any]) -> tuple[float, str]:
    """How early the chat became a conductor: its lowest owner number (A01 first), then its first recorded message."""
    number = min([_order(value) for value in (flow.get("sessionNumbers") or {}).values()], default=INFINITY)
    times = sorted(route["observedAt"] for route in flow.get("routes") or []
                   if isinstance(route.get("observedAt"), str) and route["observedAt"])
    return number, times[0] if times else "￿"


def recorded_conductors(flows: Iterable[Mapping[str, Any]], exists: Callable[[str], bool]) -> list[dict[str, str]]:
    """The conductor chats of the flow records whose primary session still exists, earliest first."""
    found = []
    for index, flow in enumerate(flows):
        agent = _primary(flow) if flow.get("sessionRole") == "conductor" else None
        if agent and isinstance(flow.get("chatId"), str) and exists(agent):
            found.append((_age(flow), index, {"chatId": flow["chatId"], "agentId": agent}))
    return [item for _age_value, _index, item in sorted(found, key=lambda value: (value[0], value[1]))]


# -- the record --------------------------------------------------------------------------------------------------------

def _empty() -> dict[str, Any]:
    return {"enabled": False, "chatId": None, "agentId": None, "designatedAt": None, "demoted": []}


def read(runtime_root: Path) -> dict[str, Any]:
    """The designation: whether the conductor is on, its chat and first session, and the demoted chats."""
    path = Path(runtime_root) / FILE
    value: Any = {}
    if path.is_file():
        try:
            value = safe_read_json(path)
        except (ContractError, OSError, ValueError):
            value = {}
    if not isinstance(value, dict):
        value = {}
    record = _empty()
    if isinstance(value.get("chatId"), str) and value["chatId"]:
        record.update(chatId=value["chatId"], enabled=value.get("enabled") is True,
                      agentId=value["agentId"] if isinstance(value.get("agentId"), str) else None,
                      designatedAt=value.get("designatedAt"))
    record["demoted"] = [item for item in value.get("demoted") or [] if isinstance(item, dict) and isinstance(item.get("chatId"), str)]
    return record


def _update(runtime_root: Path, change: Callable[[dict[str, Any]], Any]) -> Any:
    root = Path(runtime_root)
    ensure_directory(root, find_project_anchor(root))
    with file_lock(root / LOCK):
        record = read(root)
        before = dict(record, demoted=list(record["demoted"]))
        result = change(record)
        if record != before:
            atomic_write_json(root / FILE, {"schemaVersion": SCHEMA_VERSION, **record, "updatedAt": now()})
            screen_changes.mark(root, screen_changes.PROJECT)
    return result


def _ids(chat_id: str | None, agent_id: str | None) -> None:
    if not isinstance(chat_id, str) or not AGENT_ID.fullmatch(chat_id):
        raise ContractError("chat_id_invalid", "A conductor chat ID is letters, digits, '.', '_' or '-'")
    if agent_id is not None and (not isinstance(agent_id, str) or not AGENT_ID.fullmatch(agent_id)):
        raise ContractError("invalid_agent_id", "The conductor's first session is an agent ID")


def _alive(record: dict[str, Any], exists: Callable[[str], bool], deleted: frozenset[str] = frozenset()) -> bool:
    """A designated chat stays the conductor while its first session exists or has not started yet, unless the Human
    deleted the chat (`deleted`, the caller's chat list: a chat deleted before its first message has no session to lose)."""
    return bool(record["chatId"]) and record["chatId"] not in deleted and (record["agentId"] is None or exists(record["agentId"]))


def _retire(record: dict[str, Any]) -> dict[str, Any] | None:
    """Demote the recorded conductor itself (its session is gone, or an earlier conductor takes its place)."""
    if not record["chatId"] or any(item["chatId"] == record["chatId"] for item in record["demoted"]):
        return None
    item = {"chatId": record["chatId"], "agentId": record["agentId"], "at": now()}
    record["demoted"].append(item)
    return item


def _demote(record: dict[str, Any], chat_id: str, agent_id: str | None) -> dict[str, Any] | None:
    if chat_id == record["chatId"] or any(item["chatId"] == chat_id for item in record["demoted"]):
        return None
    item = {"chatId": chat_id, "agentId": agent_id, "at": now()}
    record["demoted"].append(item)
    return item


def _designate(record: dict[str, Any], exists: Callable[[str], bool], flows: list[Mapping[str, Any]],
               chat_id: str | None, agent_id: str | None, deleted: frozenset[str]) -> tuple[bool, list[dict[str, Any]]]:
    """Keep or choose the one conductor; returns whether the requesting chat became it and the chats demoted now."""
    demoted = []
    recorded = [item for item in recorded_conductors(flows, exists) if item["chatId"] not in deleted]
    if not _alive(record, exists, deleted):
        item = _retire(record)
        if item:
            demoted.append(item)
        # A requesting chat whose session is gone is designated before its first session (사용자님 2026-12-06, b74a0a48):
        # recording the deleted session again made the next repair drop the chat once it had started a new one.
        requested = {"chatId": chat_id, "agentId": agent_id if agent_id and exists(agent_id) else None} if chat_id else None
        chosen = recorded[0] if recorded else requested
        record.update(chatId=chosen["chatId"] if chosen else None, agentId=chosen["agentId"] if chosen else None,
                      designatedAt=now() if chosen else None)
        if not chosen:
            record["enabled"] = False
        if chosen and record["chatId"] in {item["chatId"] for item in record["demoted"]}:
            record["demoted"] = [item for item in record["demoted"] if item["chatId"] != record["chatId"]]
        # The same chat kept as the conductor (its deleted session replaced by its new one) is not shown as demoted.
        demoted = [item for item in demoted if item["chatId"] != record["chatId"]]
        created = bool(chosen) and not recorded
    else:
        created = False
        if record["agentId"] is None and agent_id and chat_id == record["chatId"] and exists(agent_id):
            record["agentId"] = agent_id
    _demote_others(record, flows, demoted)
    return created, demoted


def _demote_others(record: dict[str, Any], flows: list[Mapping[str, Any]], demoted: list[dict[str, Any]]) -> None:
    """Demote every other conductor chat of the flow records once one is kept, including one whose session was deleted:
    its owners must not be counted beside the kept conductor's (the extension's `demoteConductors`, unit E8)."""
    if not record["chatId"]:
        return
    for item in recorded_conductors(flows, lambda _agent: True):
        found = _demote(record, item["chatId"], item["agentId"])
        if found:
            demoted.append(found)


def _exists(agents_root: Path) -> Callable[[str], bool]:
    return lambda agent: messages.agent_exists(Path(agents_root), agent)


def turn_on(runtime_root: Path, agents_root: Path, *, chat_id: str, agent_id: str | None = None,
            flows: Iterable[Mapping[str, Any]] = (), deleted: Iterable[str] = ()) -> dict[str, Any]:
    """Turn the conductor on: reopen the recorded conductor, or designate the requesting chat when there is none.
    `deleted` are chats the Human deleted from the caller's chat list; none of them is kept or chosen."""
    _ids(chat_id, agent_id)
    flows, deleted = list(flows), frozenset(deleted)

    def change(record):
        created, demoted = _designate(record, _exists(agents_root), flows, chat_id, agent_id, deleted)
        record["enabled"] = True
        return {"created": created, "demoted": demoted}
    result = _update(runtime_root, change)
    return {"conductor": read(runtime_root), **result}


def turn_off(runtime_root: Path) -> dict[str, Any]:
    """Turn the conductor off; the record stays, so the next ON reopens the same chat."""
    def change(record):
        record["enabled"] = False
    _update(runtime_root, change)
    return read(runtime_root)


def bind(runtime_root: Path, chat_id: str, agent_id: str) -> dict[str, Any]:
    """Record the conductor chat's first session once it exists; another chat is refused."""
    _ids(chat_id, agent_id)

    def change(record):
        if record["chatId"] != chat_id:
            raise ContractError("conductor_other", "Another chat is this project's conductor")
        record["agentId"] = agent_id
    _update(runtime_root, change)
    return read(runtime_root)


def recover(runtime_root: Path, agents_root: Path, flows: Iterable[Mapping[str, Any]], deleted: Iterable[str] = ()) -> dict[str, Any]:
    """Startup repair: keep one conductor (the earliest of the flow records whose session exists, else the recorded
    one) and demote the others; ON or OFF is unchanged. A project with one recorded conductor is left unchanged.
    `deleted` are chats the Human deleted from the caller's chat list; none of them is kept."""
    flows, deleted = list(flows), frozenset(deleted)
    exists = _exists(agents_root)

    def change(record):
        before = (record["chatId"], record["agentId"], len(record["demoted"]))
        recorded = [item for item in recorded_conductors(flows, exists) if item["chatId"] not in deleted]
        demoted = []
        if recorded and record["chatId"] != recorded[0]["chatId"]:
            item = _retire(record) if _alive(record, exists, deleted) else None
            if item:
                demoted.append(item)
            record.update(chatId=recorded[0]["chatId"], agentId=recorded[0]["agentId"], designatedAt=now())
            record["demoted"] = [item for item in record["demoted"] if item["chatId"] != record["chatId"]]
        elif not _alive(record, exists, deleted):
            record.update(chatId=None, agentId=None, designatedAt=None, enabled=False)
        _demote_others(record, flows, demoted)
        return {"demoted": demoted, "changed": (record["chatId"], record["agentId"], len(record["demoted"])) != before}
    result = _update(runtime_root, change)
    return {"conductor": read(runtime_root), **result}


def view(runtime_root: Path, agents_root: Path) -> dict[str, Any] | None:
    """The designation as the project snapshot's `conductor` shows it; None when no conductor was ever designated."""
    record = read(runtime_root)
    if not record["chatId"] and not record["demoted"]:
        return None
    return {"enabled": record["enabled"] and bool(record["chatId"]), "chatId": record["chatId"], "agentId": record["agentId"],
            "title": CONDUCTOR_CHAT_TITLE, "designatedAt": record["designatedAt"],
            "started": bool(record["agentId"]) and messages.agent_exists(Path(agents_root), record["agentId"]),
            "demoted": [{**item, "title": DEMOTED_CONDUCTOR_TITLE} for item in record["demoted"]]}
