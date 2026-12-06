"""The Main session list (`screen.py sessions`): what the Agent sidebar and its restore list show of every Main session.

The sidebar lists the chats a person keeps and the sessions that need them now; the rest are found by their first
question in the restore list (사용자님 2026-12-06, answer "1"). One call reads every Main session, so the extension
starts one process per refresh instead of one per session. Each entry carries:

- `runCount`, `active` (a run is running), `waiting` (an open decision or interview question waits for the person) and
  `lastActivity` (the newest run's last update), from the agent snapshot, the values every other screen shows.
- `requests`: the request text of the first runs of the session's current conversation (of its newest conversation
  when the current one has no run yet), oldest first, as `screen.py conversations` gives them. The extension takes the
  person's first question from them as it titles the conversation list; a request that is no question (a background
  notification) is skipped there, so the first few are given rather than one.
- `workingHelpers`: how many of the session's helpers (the project snapshot's `helpers`) have a running run.
- `joinedChat`: when the session joined a conductor chat as its owner (the owner set's `joined`), that chat's primary
  session.

Snapshots that are missing or stale are rewritten first, as `screen.py refresh` would; nothing else is written.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from screen import agent, history, project, publish, store
from storage.errors import ContractError
from storage.files import AGENT_ID, safe_read_json

# The first runs whose requests are given: enough to pass a background notification that opened a conversation.
FIRST_REQUESTS = 3


def _snapshot(location: store.Location, agent_id: str) -> dict[str, Any]:
    document = store.read(location.path("agent", agent_id))
    return agent.publish(location, agent_id) if store.stale(document) else document


def _state(directory: Path, run_id: str) -> dict[str, Any] | None:
    """One run's state as `agent.run_states` reads it; None when unreadable or another run's."""
    path = directory / "runs" / run_id / "state.json"
    if path.parent.is_symlink() or not path.is_file():
        return None
    try:
        value = safe_read_json(path)
    except (ContractError, OSError, ValueError):
        return None
    return value if value.get("agentId") == directory.name and value.get("runId") == run_id else None


def _conversation(state: dict[str, Any] | None) -> str | None:
    value = (state or {}).get("conversationId")
    return value if isinstance(value, str) else None


def _boundary(started: Any) -> str:
    """The run id prefix of a conversation start (`run-YYYYmmddTHHMMSS…`, ids sort by time); "" when unknown."""
    parsed = store.parse_timestamp(started)
    return "run-" + parsed.strftime("%Y%m%dT%H%M%S") if parsed else ""


def _first_requests(directory: Path, session: dict[str, Any]) -> list[dict[str, Any]]:
    """The first runs of the current conversation (of the newest one when the current has no run), oldest first.

    Run ids sort by time and a conversation's runs follow its start, so only runs from that start are read, and only
    until enough are found; a session with many runs is not read in full."""
    runs = directory / "runs"
    if not runs.is_dir() or runs.is_symlink():
        return []
    ids = sorted(item.name for item in runs.iterdir() if item.is_dir() and not item.is_symlink())
    current = _conversation(session)
    boundary = _boundary(session.get("conversationStartedAt")) if current else ""
    chosen = []
    for run_id in ids:
        if run_id < boundary:
            continue
        state = _state(directory, run_id)
        if state and _conversation(state) == current:
            chosen.append(state)
            if len(chosen) == FIRST_REQUESTS:
                break
    if not chosen:
        # The current conversation has no run yet: the newest conversation's first runs, read back from the newest.
        newest = next((state for state in map(lambda run_id: _state(directory, run_id), reversed(ids)) if state), None)
        if newest is None:
            return []
        for run_id in reversed(ids):
            state = _state(directory, run_id)
            if state is None:
                continue
            if _conversation(state) != _conversation(newest):
                break
            chosen.insert(0, state)
        chosen = chosen[:FIRST_REQUESTS]
    entries = []
    for state in chosen:
        options = state.get("executionOptions")
        entries.append({"runId": state.get("runId"), "taskMode": state.get("taskMode"),
                        "goalMode": isinstance(options, dict) and options.get("goalMode") is True,
                        "request": history._text(directory / "runs" / str(state.get("runId")) / "request.md")})
    return entries


def _last_activity(snapshot: dict[str, Any]) -> str | None:
    latest = snapshot.get("latestRun") if isinstance(snapshot.get("latestRun"), dict) else {}
    for key in ("updatedAt", "finishedAt", "startedAt", "acceptedAt"):
        if isinstance(latest.get(key), str):
            return latest[key]
    return None


def _project(location: store.Location) -> dict[str, Any]:
    """The project snapshot, rewritten first when it is missing or stale."""
    shown = store.read(location.path("project"))
    return project.publish(location) if store.stale(shown) else shown


def _helpers(document: dict[str, Any]) -> dict[str, Any]:
    """The owner → helper → number map (`project.helpers`)."""
    value = document.get("helpers")
    return value if isinstance(value, dict) else {}


def _joined(document: dict[str, Any]) -> dict[str, str]:
    """Each session that joined a conductor chat as its owner, with that chat's primary session (`owners.chats`)."""
    owners = document.get("owners") if isinstance(document.get("owners"), dict) else {}
    chats = owners.get("chats") if isinstance(owners.get("chats"), list) else []
    return {agent_id: chat["primary"] for chat in chats if isinstance(chat, dict) and isinstance(chat.get("primary"), str)
            for agent_id in (chat.get("joined") if isinstance(chat.get("joined"), list) else []) if isinstance(agent_id, str)}


def sessions(project_root) -> dict[str, Any]:
    publish.publish_changes(project_root)
    location = store.locate(project_root)
    shown = _project(location)
    helpers, joined = _helpers(shown), _joined(shown)
    working: dict[str, bool] = {}

    def helper_working(agent_id: str) -> bool:
        if agent_id not in working:
            directory = location.agents_root / agent_id
            working[agent_id] = bool(AGENT_ID.fullmatch(agent_id) and directory.is_dir() and not directory.is_symlink()
                                     and _snapshot(location, agent_id).get("activeRunCount"))
        return working[agent_id]

    entries = []
    for directory in sorted(location.agents_root.iterdir(), key=lambda path: path.name):
        if not AGENT_ID.fullmatch(directory.name) or not directory.is_dir() or directory.is_symlink():
            continue
        session = history._session(directory)
        if session.get("role") != "main":
            continue
        snapshot = _snapshot(location, directory.name)
        latest = snapshot.get("latestRun") if isinstance(snapshot.get("latestRun"), dict) else {}
        judgement = latest.get("judgement") if isinstance(latest.get("judgement"), dict) else {}
        owned = helpers.get(directory.name) if isinstance(helpers.get(directory.name), dict) else {}
        entries.append({
            "agentId": directory.name,
            **({"model": session["model"]} if isinstance(session.get("model"), str) and session["model"] else {}),
            "runCount": int(snapshot.get("runCount") or 0),
            "active": bool(snapshot.get("activeRunCount")),
            "waiting": bool(snapshot.get("openDecision") or snapshot.get("questions") or judgement.get("decisionOpen")),
            "lastActivity": _last_activity(snapshot),
            "requests": _first_requests(directory, session),
            "workingHelpers": sum(1 for helper in owned if helper_working(helper)),
            **({"joinedChat": joined[directory.name]} if directory.name in joined else {}),
        })
    return {"schemaVersion": 1, "kind": "screen-sessions", "sessions": entries}
