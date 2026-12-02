"""Helpers (보조자) of an owner session and their numbers (refactoring unit P12, K7).

The extension found a Main's children by reading its shell commands (`child-agent-references.ts`) and numbered them
in its own memory (`modules/chat/helper-numbers.ts`). The plugin answers both from the run and loop records:

- children: the runs whose state names the owner as `parentAgentId`, latest run per child agent.
- numbers: helpers are named after the owner session that called them: A04's first helper is A04-1, its second A04-2
  (Human decision 2026-11-10, proposal "보조자 호출 표시"). An owner's helpers are counted in the order of their first
  dispatch, so a number is never reused, and every screen that reads the same loops shows the same name. Within one
  dispatch the Work helper comes before its verifier. An unrecorded time sorts after every recorded one; ties break
  by role and then helper ID in plain code-unit order. The owner's own number (A04) is added by each screen.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable, Mapping

from storage.errors import ContractError
from storage.files import AGENT_ID, safe_read_json
from tasks.loop import maintenance

CHILD_FIELDS = ("agentId", "runId", "status", "role", "taskMode", "workProfile", "parentAgentId", "parentRunId",
                "acceptedAt", "finishedAt", "updatedAt")


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _first(left: tuple[str | None, int], right: tuple[str | None, int]) -> bool:
    """Whether `left` (time, rank) comes before `right`."""
    if left[0] != right[0]:
        return right[0] is None if left[0] is None or right[0] is None else left[0] < right[0]
    return left[1] < right[1]


def numbers(calls: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, int]]:
    """owner agent ID → helper agent ID → 1-based number, from calls `{owner, helper, at?, rank?}`."""
    first: dict[str, dict[str, tuple[str | None, int]]] = {}
    for call in calls:
        owner, helper = _text(call.get("owner")), _text(call.get("helper"))
        if not owner or not helper or owner == helper:
            continue
        helpers = first.setdefault(owner, {})
        candidate = (_text(call.get("at")), int(call.get("rank") or 0))
        known = helpers.get(helper)
        if known is None or _first(candidate, known):
            helpers[helper] = candidate

    def order(item: tuple[str, tuple[str | None, int]]):
        (helper, (at, rank)) = item
        return (at is None, at or "", rank, helper)

    return {owner: {helper: index + 1 for index, (helper, _) in enumerate(sorted(helpers.items(), key=order))}
            for owner, helpers in first.items()}


def loop_calls(owner: str | None, at: str | None, loop: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The helper calls one loop records: its Work and Verification agents and each task's."""
    if not owner:
        return []
    helpers: dict[str, int] = {}

    def add(value: Any, rank: int) -> None:
        helper = _text(value)
        if helper:
            helpers[helper] = min(helpers.get(helper, rank), rank)

    add(loop.get("workAgentId"), 0)
    add(loop.get("verificationAgentId"), 1)
    workflow = loop.get("workflow") if isinstance(loop.get("workflow"), Mapping) else {}
    for task in workflow.get("tasks") or []:
        if isinstance(task, Mapping):
            add(task.get("workAgentId"), 0)
            add(task.get("verificationAgentId"), 1)
    return [{"owner": owner, "helper": helper, "rank": rank, **({"at": at} if at else {})}
            for helper, rank in helpers.items()]


def owner_of(loop: Mapping[str, Any]) -> str | None:
    """The owner session that started a loop: the agent of its parent Main run."""
    parent = loop.get("parentStatePath")
    if isinstance(parent, str) and parent:
        parts = Path(parent).parts
        if len(parts) >= 4 and parts[-3] == "runs" and AGENT_ID.fullmatch(parts[-4]):
            return parts[-4]
    return _text(loop.get("parentAgentId"))


def loop_numbers(loops: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, int]]:
    """Helper numbers of every owner, from loop records already read."""
    return numbers(call for loop in loops for call in
                   loop_calls(owner_of(loop), _text(loop.get("dispatchedAt")) or _text(loop.get("createdAt")), loop))


def project_numbers(agents_root: Path) -> dict[str, dict[str, int]]:
    """Helper numbers of every owner in the project, from every loop record."""
    return loop_numbers(loop for _agent, _loop, _path, loop in maintenance.loops(agents_root))


def children(agents_root: Path, owner: str, helper_numbers: Mapping[str, Mapping[str, int]] | None = None
             ) -> list[dict[str, Any]]:
    """The owner's children from the run records: the latest run of each agent whose run names the owner as parent.

    Run IDs sort by their start time, so the last matching run of an agent in path order is its latest."""
    if not AGENT_ID.fullmatch(owner or ""):
        raise ContractError("invalid_agent_id", "agent id is invalid")
    latest: dict[str, dict[str, Any]] = {}
    for path in sorted(Path(agents_root).glob("*/runs/*/state.json")):
        agent_id = path.parents[2].name
        if agent_id == owner or path.is_symlink():
            continue
        try:
            state = safe_read_json(path)
        except (ContractError, OSError, ValueError):
            continue
        if isinstance(state, dict) and state.get("parentAgentId") == owner:
            latest[agent_id] = {**{field: state.get(field) for field in CHILD_FIELDS}, "agentId": agent_id}
    found = (project_numbers(agents_root) if helper_numbers is None else helper_numbers).get(owner, {})
    return [{**row, "number": found.get(agent_id)} for agent_id, row in sorted(latest.items())]


def view(agents_root: Path, owner: str | None = None) -> dict[str, Any]:
    """`background.py helpers`: every owner's helper numbers, and with an owner its children."""
    result: dict[str, Any] = {"numbers": project_numbers(agents_root)}
    if owner:
        result["owner"] = owner
        result["children"] = children(agents_root, owner, result["numbers"])
    return result
