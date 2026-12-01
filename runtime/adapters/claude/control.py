"""Claude stop, Goal and conversation-compaction controls.

Claude's `/goal <condition>` registers a Stop hook that keeps the session working until the
condition holds; it persists in the session transcript across `--resume`. The shared
command-Goal state lives in execution.goals.

Compaction (Human request 2026-11-16, message cc65f550): Claude Code runs its `/compact` command in print mode when
it arrives as a stream-json user message on a resumed session, as `/goal` does (observed with Claude Code 2.1.325,
2026-11-16). The session keeps its ID; the stream reports `compact_boundary` with `compact_metadata.pre_tokens`/
`post_tokens` and a status event whose `compact_result` is "success" when it worked. No model turn follows, so no
tools run. It lives here, not in its own module, so every provider keeps the common adapter layout.
"""
import json
import os
import subprocess
import uuid

from adapters.claude.capabilities import MODELS
from execution.goals import (  # noqa: F401 - Claude's Goal surface
    BOUNDED_OBJECTIVE, GOAL_ROLES, MAX_OBJECTIVE_CHARACTERS, PAUSED,
    goal_command, goal_commands, goal_objective, goal_record, publish_goal,
)


def before_stop(state_path, state, *, cancel=False):
    # Nothing to negotiate: containment sends SIGTERM to the whole process group (Claude and its
    # tools included) and waits PROCESS_TERM_TIMEOUT before SIGKILL, so Claude can close its session.
    pass


class CompactionError(RuntimeError):
    pass


def compaction_command(session):
    value = [session["claude"], "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
             "--resume", session["sessionId"]]
    if session.get("model"):
        value += ["--model", MODELS.get(session["model"], session["model"])]
    return value


def compaction_environment():
    # The host's Codex thread and Claude Code nesting markers must not describe this child, as for a run.
    from hooks import orchestrator_guard
    value = {key: item for key, item in os.environ.items()
             if key not in ("CODEX_THREAD_ID", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")}
    value.pop(orchestrator_guard.ENV, None)
    return value


def read_compaction(lines, session_id):
    """Interpret the stream of one `/compact` call; raises CompactionError unless Claude reported success."""
    boundary = result = None
    outcome = error = None
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("session_id") not in (None, session_id):
            raise CompactionError("Claude resumed a different session")
        if event.get("type") == "system" and event.get("subtype") == "compact_boundary":
            boundary = event.get("compact_metadata") or {}
        elif event.get("type") == "system" and event.get("subtype") == "status" and "compact_result" in event:
            outcome = event.get("compact_result")
            error = event.get("compact_error") or event.get("error") or error
        elif event.get("type") == "result":
            result = event
    if result is not None and result.get("is_error"):
        raise CompactionError(str(result.get("result") or (result.get("errors") or ["Claude reported an error"])[0]))
    if outcome not in (None, "success") or (outcome is None and boundary is None):
        raise CompactionError(str(error or f"Claude did not compact the conversation (result {outcome!r})"))
    def tokens(name):
        value = (boundary or {}).get(name)
        return value if type(value) is int and value >= 0 else None
    return {"before": tokens("pre_tokens"), "after": tokens("post_tokens")}


def compact_conversation(session):
    """Send `/compact` to the session and wait for Claude's own result."""
    session_id = session["sessionId"]
    message = {"type": "user", "uuid": str(uuid.uuid4()), "message": {"role": "user", "content": "/compact"}}
    process = subprocess.Popen(compaction_command(session), cwd=session.get("workingDirectory", session["projectRoot"]),
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                               encoding="utf-8", env=compaction_environment())
    stdout, stderr = process.communicate(json.dumps(message, ensure_ascii=False) + "\n")
    try:
        counts = read_compaction(stdout.splitlines(), session_id)
    except CompactionError as failure:
        if process.returncode:
            raise CompactionError(f"{failure} (exit {process.returncode}: {stderr.strip()[-400:]})") from None
        raise
    if process.returncode:
        raise CompactionError(f"Claude exited with {process.returncode}: {stderr.strip()[-400:]}")
    return {"sessionId": session_id,
            "before": {"usedTokens": counts["before"]} if counts["before"] is not None else None,
            "after": {"usedTokens": counts["after"]} if counts["after"] is not None else None}
