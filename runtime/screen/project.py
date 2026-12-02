"""The `project` snapshot: the project's conductors and workflows (K10).

Conductor state is read only through the conductor's public functions (`conductor.rooms.conductors`); P4 keeps
them. Workflows are the loops' own state files, summarized with the loop judgement values.

Each workflow carries its task's allowed actions (unit P9, K20): `canStop` and the `workerCommand` a Human instruction
to its worker applies, computed by `tasks.loop.commands`, the functions `loop.py stop-task`, `steer` and `revise` check.

Unit P10 adds the optional `requests` (K31): every queue-ledger input whose request has not ended, with its stage, the
actor that acts next, the reason and whether it stalled (`conductor.queue.sends.requests`).

Unit P12 adds the optional `helpers` (K7: owner → helper → number, `tasks.helpers`) and `background` (the last
outcome of each background job, `conductor.reports.snapshot`). Unit P13 adds the optional `owners` (K16, K18): the
owner set of the conductor chats with the project's display limit, hidden owners and each owner's `canAddOwner`,
`canClose` and `canRename` (`conductor.owners.view`). Unit P14 adds the optional `conductor` (K15): the project's one
conductor chat, whether it is on and the demoted chats (`conductor.routing.designation.view`).
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from conductor import owners as owner_set, reports as background_reports, rooms
from conductor.queue import sends as queue_sends
from conductor.routing import designation as conductor_designation
from contracts import screen as contract
from screen import store
from tasks import helpers as task_helpers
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
    requests = queue_sends.requests(location.runtime_root, location.agents_root)
    if requests is not None:
        body["requests"] = requests
    numbers = task_helpers.loop_numbers(loop for _path, loop in loops)
    if numbers:
        body["helpers"] = numbers
    background = background_reports.snapshot(location.runtime_root)
    if background is not None:
        body["background"] = background
    owners = owner_set.view(location.runtime_root, location.agents_root)
    if owners is not None:
        body["owners"] = owners
    designated = conductor_designation.view(location.runtime_root, location.agents_root)
    if designated is not None:
        body["conductor"] = designated
    return body, (any(item["judgement"]["active"] for item in workflows) or any(item.get("active") for item in conductors)
                  or bool(requests))


def publish(location: store.Location, *, expected_revision: int | None = None) -> dict[str, Any]:
    return store.write(location, "project", location.path("project"), lambda: build(location),
                       expected_revision=expected_revision)
