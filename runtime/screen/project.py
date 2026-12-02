"""The `project` snapshot: the project's conductors and workflows (K10).

Conductor state is read only through the conductor's public functions (`conductor.rooms.conductors`); P4 keeps
them. Workflows are the loops' own state files, summarized with the loop judgement values.

Each workflow carries its task's allowed actions (unit P9, K20): `canStop` and the `workerCommand` a Human instruction
to its worker applies, computed by `tasks.loop.commands`, the functions `loop.py stop-task`, `steer` and `revise` check.

The owner set (P13), conductor designation (P14), helper tree (P12), request ledger (P10) and background work
state of the contract are added by their units as optional fields.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from conductor import rooms
from contracts import screen as contract
from screen import store
from tasks.loop import commands as loop_commands
from storage.errors import ContractError
from storage.files import safe_read_json


def workflow(path: Path, loop: dict[str, Any]) -> dict[str, Any]:
    tasks = [task for task in ((loop.get("workflow") or {}).get("tasks") or []) if isinstance(task, dict)]
    current = loop.get("currentChild") if isinstance(loop.get("currentChild"), dict) else None
    return {"loopId": loop.get("loopId") or path.parent.name, "workAgentId": path.parents[2].name,
            "verificationAgentId": loop.get("verificationAgentId"), "status": loop.get("status"),
            "judgement": contract.loop_judgement(loop), "workflowId": (loop.get("workflow") or {}).get("id"),
            "taskCount": len(tasks), "currentTaskId": loop.get("currentTaskId"),
            "currentChild": {key: current.get(key) for key in ("agentId", "runId", "role")} if current else None,
            "stateRevision": loop.get("stateRevision"), "updatedAt": loop.get("updatedAt"),
            "error": loop.get("error")}


def build(location: store.Location) -> tuple[dict[str, Any], bool]:
    loops: list[tuple[Path, dict[str, Any]]] = []
    for path in sorted(location.agents_root.glob("*/loops/*/state.json")):
        try:
            loop = safe_read_json(path)
        except (ContractError, OSError, ValueError):
            continue
        loops.append((path, {**loop, "loopId": loop.get("loopId") or path.parent.name}))
    by_worker: dict[str, list[dict[str, Any]]] = {}
    for path, loop in loops:
        by_worker.setdefault(path.parents[2].name, []).append(loop)
    workflows = []
    for path, loop in loops:
        try:
            entry = workflow(path, loop)
            entry["actions"] = loop_commands.task_actions(loop, by_worker[path.parents[2].name])
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
        workflows.append(entry)
    conductors = rooms.conductors(location.agents_root)
    body = {"conductors": conductors, "workflows": workflows}
    return body, any(item["judgement"]["active"] for item in workflows) or any(item.get("active") for item in conductors)


def publish(location: store.Location, *, expected_revision: int | None = None) -> dict[str, Any]:
    return store.write(location, "project", location.path("project"), lambda: build(location),
                       expected_revision=expected_revision)
