"""Compact one Agent session's conversation now (Human request 2026-11-16, message cc65f550).

Unlike `reset-conversation`, the session keeps its provider session ID and the gist of the earlier conversation;
only its context occupancy shrinks. The next send continues from the compacted conversation. A session at work is
not compacted (`busy`), and a provider without in-place compaction reports `unsupported`. The dispatch lock is held
for the whole compaction, so a send arriving meanwhile starts after it, on the compacted conversation.
"""
from __future__ import annotations

from pathlib import Path

from storage.errors import ContractError

KIND = "conversation-compaction"


def supported(provider: str | None, adapter) -> bool:
    """Whether the provider's adapter (looked up by the caller's `adapter`) compacts a conversation in place."""
    try:
        return callable(getattr(adapter(provider or "codex"), "compact_conversation", None))
    except ContractError:
        return False


def _usage(value) -> dict | None:
    if not isinstance(value, dict):
        return None
    used, window = value.get("usedTokens"), value.get("contextWindowTokens")
    if type(used) is not int or used < 0:
        return None
    return {"usedTokens": used, **({"contextWindowTokens": window} if type(window) is int and window > 0 else {})}


def last_usage(runtime, root: Path, agent_id: str, session_id: str) -> dict | None:
    """The newest observed context usage of a run on this provider session."""
    runs = [state for state in runtime.iter_run_states(root, agent_id, strict=True) if state.get("sessionId") == session_id]
    for state in sorted(runs, key=lambda value: str(value.get("acceptedAt", "")), reverse=True):
        usage = state.get("contextUsage") or {}
        if usage.get("availability") == "observed" and usage.get("sessionId") in (None, session_id):
            found = _usage(usage)
            if found:
                return found
    return None


def compact(runtime, args) -> dict:
    root = runtime.resolve_project_root(args.project_root)
    agent_id = runtime.validate_id(args.agent, runtime.AGENT_ID, "agent_id")
    directory = runtime.agent_directory(root, agent_id)
    with runtime.file_lock(directory / ".dispatch.lock"):
        session = runtime.load_session(root, agent_id)
        provider = session.get("provider", "codex")
        session_id = session.get("sessionId")
        document = {"schemaVersion": 1, "kind": KIND, "agentId": agent_id, "provider": provider, "sessionId": session_id}
        if any(state.get("status") in runtime.ACTIVE_STATES for state in runtime.iter_run_states(root, agent_id, strict=True)):
            return {**document, "status": "busy", "reason": "The session is working; compact it after the run ends"}
        compactor = getattr(runtime.adapters.adapter(provider), "compact_conversation", None)
        if not callable(compactor):
            return {**document, "status": "unsupported", "reason": f"{provider} does not compact a conversation in place"}
        if not session_id:
            return {**document, "status": "no-conversation", "reason": "The session has no provider conversation yet"}
        before = last_usage(runtime, root, agent_id, session_id)
        started = runtime.now()
        try:
            result = compactor(session)
        except Exception as error:  # Reported to the caller; the conversation stays as it was.
            raise ContractError("compaction_failed", f"{provider} compaction failed: {error}") from error
        if result.get("sessionId") != session_id:
            raise ContractError("compaction_failed", f"{provider} compaction changed the session")
        window = (before or {}).get("contextWindowTokens") or (_usage(result.get("after")) or {}).get("contextWindowTokens")
        def counted(value):
            value = _usage(value)
            return {**value, **({"contextWindowTokens": window} if window and "contextWindowTokens" not in value else {})} if value else None
        record = {"sessionId": session_id, "provider": provider, "startedAt": started, "compactedAt": runtime.now(),
                  "before": counted(result.get("before")) or before, "after": counted(result.get("after"))}

        def remember(value):
            if value.get("sessionId") != session_id:
                return
            value["lastCompaction"] = record
            # A standby copy prepared before this compaction is older than the conversation now; it is not adopted.
            standby = value.pop("standby", None)
            if standby:
                value.setdefault("standbyHistory", []).append({**standby, "status": "discarded",
                                                               "reason": "the session was compacted", "endedAt": record["compactedAt"]})

        runtime.update_json(runtime.session_file(root, agent_id), directory / ".session-state.lock", remember)
    return {**document, "status": "compacted", **{key: record[key] for key in ("before", "after", "startedAt", "compactedAt")}}


def command(runtime, args) -> int:
    runtime.emit(compact(runtime, args))
    return 0
