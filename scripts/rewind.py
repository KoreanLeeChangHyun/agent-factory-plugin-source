#!/usr/bin/env python3
"""Rewind the files an agent changed, or its conversation, back to before one of its runs.

Everything that run and the agent's later runs changed is undone. Claude agents use Claude Code's own file
checkpoints (`rewind_files`), which restore only files changed through its Write/Edit tools. Other providers keep no
file checkpoints, so Agent Factory restores the Git snapshot it stored before the run, after storing the current
state the same way so the rewind can be undone. Without --apply this only previews the files that would change.
`conversation` restarts the conversation from the end of the run before it instead: Claude and Codex fork
their own session there, other providers continue from the earlier conversation as text; undone runs stay recorded.
An edit is one command (unit P10, K11): `conversation --edit-id … --apply --send-file <input.json>` rewinds and puts the
edited message in the agent's queue ledger under `dispatch-edit-<edit id>`; replaying the edit never queues it twice.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from system import cache_bytecode
cache_bytecode()
from contracts import status as run_status  # noqa: E402
from execution.conversation import checkpoints, fork as conversation_fork  # noqa: E402
from execution.cli import JsonArgumentParser, add_project_argument  # noqa: E402
from storage import paths as runtime_paths  # noqa: E402
from storage.errors import ContractError  # noqa: E402
from storage.files import AGENT_ID, emit, error_document, file_lock, safe_read_json, update_json  # noqa: E402
from system.containment import now  # noqa: E402

# A run still being stopped (`cancelling`) is busy as well: its process may still change files.
ACTIVE = run_status.RUN_ACTIVE
CLAUDE_LIMITATION = "Claude restores only files changed by its Write and Edit tools; shell-command changes stay."
# Claude Code process markers of a host session must not describe the rewind process.
HOST_MARKERS = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CODEX_THREAD_ID")


def build_parser():
    parser = JsonArgumentParser(prog="rewind.py", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    files = commands.add_parser("files", help="Preview or restore files to their state before one of an agent's runs")
    add_project_argument(files)
    files.add_argument("--agent", required=True, help="Agent whose runs changed the files")
    files.add_argument("--to-run", required=True, help="Run to undo, together with every later run of the agent")
    files.add_argument("--apply", action="store_true", help="Restore the files; without it only the preview is returned")
    conversation = commands.add_parser("conversation", help="Continue an agent's conversation from before one of its runs")
    add_project_argument(conversation)
    conversation.add_argument("--agent", required=True, help="Agent whose conversation is rewound")
    conversation.add_argument("--to-run", required=True, help="Run to undo in the conversation, together with every later run")
    conversation.add_argument("--edit-id", help="Stable edit request ID; replaying it never rewinds twice")
    conversation.add_argument("--apply", action="store_true", help="Rewind; without it only the preview is returned")
    conversation.add_argument("--send-file", type=Path,
                              help='Edited message to queue after the rewind: {"text", "messageId"?, "attachments"?, "execution"?}; '
                                   "needs --edit-id and --apply")
    return parser


def edited_message(args) -> dict | None:
    """The edited message of `--send-file`, read before anything is rewound."""
    if args.command != "conversation" or getattr(args, "send_file", None) is None:
        return None
    if not args.edit_id or not args.apply:
        raise ContractError("edit_request_invalid", "--send-file needs --edit-id and --apply")
    message = safe_read_json(args.send_file)
    if not isinstance(message, dict) or not isinstance(message.get("text"), str) or not message["text"].strip():
        raise ContractError("request_invalid", "the edited message needs its text")
    return {key: message[key] for key in ("text", "messageId", "attachments", "execution") if key in message}


def queue_edit(args, project_root: Path, message: dict) -> dict:
    """Put the edited message in the agent's queue ledger; the same edit id finds the first record."""
    from conductor.queue import sends as queue_sends  # noqa: E402  The ledger is needed only for an edit.
    ledger = queue_sends.Ledger.for_project(project_root, runtime_home=args.runtime_home, project_id=args.project_id)
    try:
        return ledger.enqueue(args.agent, {**message, "dispatchId": f"dispatch-edit-{args.edit_id}"})
    finally:
        ledger.close()


def rewind_conversation(args, project_root: Path, agents_root: Path, agent_directory: Path, session: dict) -> dict:
    """Serialize an edit/rewind with sends and duplicate edit requests."""
    with file_lock(agent_directory / ".dispatch.lock"):
        return _rewind_conversation(args, project_root, agents_root, agent_directory,
                                    safe_read_json(agent_directory / "session.json"))


def _rewind_conversation(args, project_root: Path, agents_root: Path, agent_directory: Path, session: dict) -> dict:
    edit_id = getattr(args, "edit_id", None)
    if edit_id and (not AGENT_ID.fullmatch(edit_id) or not args.apply):
        raise ContractError("edit_request_invalid", "An edit ID requires --apply and a valid identifier")
    previous = (session.get("conversationEdits") or {}).get(edit_id)
    if edit_id and isinstance(previous, dict) and previous.get("id") == edit_id:
        if previous.get("runId") != args.to_run:
            raise ContractError("edit_request_invalid", "The edit ID already names another run")
        if previous["result"]["conversationId"] != session.get("conversationId"):
            raise ContractError("edit_request_superseded", "A later conversation change superseded this edit")
        return previous["result"]
    for path in (agent_directory / "runs").glob("*/state.json"):
        if safe_read_json(path).get("status") in ACTIVE:
            raise ContractError("rewind_agent_busy", "Wait until the agent's running work finishes")
    goal = session.get("goal")
    if session.get("goalError") or (isinstance(goal, dict) and goal.get("status") == "active"):
        raise ContractError("goal_active", "Pause or cancel the active Goal before rewinding the conversation")
    target = safe_read_json(agent_directory / "runs" / args.to_run / "state.json")
    if edit_id and target.get("conversationId") != session.get("conversationId"):
        fork = session.get("forkFrom") or {}
        boundary = safe_read_json(agent_directory / "runs" / str(fork.get("runId", "")) / "state.json")
        if not (fork.get("agentId") == args.agent and args.to_run <= fork.get("runId", "")
                and boundary.get("conversationId") == target.get("conversationId")):
            raise ContractError("edit_target_stale", "This message is no longer in the current conversation")
    started = now()
    plan = conversation_fork.rewind(agents_root, project_root, args.agent, args.to_run, started,
                                    f"conversation-{uuid.uuid4().hex}", write=args.apply)
    undone = sorted(path.name for path in (agent_directory / "runs").iterdir() if path.is_dir() and path.name >= args.to_run
                    and safe_read_json(path / "state.json").get("conversationId") == safe_read_json(
                        agent_directory / "runs" / args.to_run / "state.json").get("conversationId"))
    if edit_id and target.get("conversationId") != session.get("conversationId"):
        undone = sorted(set(undone) | {path.name for path in (agent_directory / "runs").iterdir()
                         if path.is_dir() and safe_read_json(path / "state.json").get("conversationId") == session.get("conversationId")})
    result = {"mode": plan["mode"], "from": plan["from"], "undoneRuns": undone,
              **({"conversationId": plan["conversationId"], "startedAt": started} if args.apply else {})}
    if args.apply:
        def change(value):
            value.update(sessionId=None, conversationId=plan["conversationId"], conversationStartedAt=started)
            if edit_id:
                value.setdefault("conversationEdits", {})[edit_id] = {"id": edit_id, "runId": args.to_run, "result": result}
            if plan["forkFrom"]:
                value["forkFrom"] = plan["forkFrom"]
            else:
                value.pop("forkFrom", None)
            for key in ("backend", "goal", "goalObservedAt", "goalError"):
                value.pop(key, None)
        update_json(agent_directory / "session.json", agent_directory / ".session-state.lock", change)
    return result


def claude_rewind(session: dict, user_message_id: str, apply: bool) -> dict:
    """Ask Claude Code to rewind its own checkpoints in the agent's session; no model turn starts."""
    session_id = session.get("sessionId")
    if not session_id:
        raise ContractError("rewind_session_missing", "The agent has no Claude session to rewind")
    request_id = f"rewind-{uuid.uuid4()}"
    request = {"type": "control_request", "request_id": request_id,
               "request": {"subtype": "rewind_files", "user_message_id": user_message_id, **({} if apply else {"dry_run": True})}}
    environment = {key: value for key, value in os.environ.items() if key not in HOST_MARKERS}
    environment["CLAUDE_CODE_ENABLE_SDK_FILE_CHECKPOINTING"] = "1"
    result = subprocess.run([session.get("claude") or "claude", "-p", "--input-format", "stream-json", "--output-format",
                             "stream-json", "--verbose", "--resume", session_id],
                            input=json.dumps(request) + "\n", capture_output=True, text=True, encoding="utf-8",
                            cwd=session.get("workingDirectory") or session["projectRoot"], env=environment, timeout=300, check=False)
    for line in result.stdout.splitlines():
        try:
            message = json.loads(line)
        except ValueError:
            continue
        response = message.get("response") if message.get("type") == "control_response" else None
        if isinstance(response, dict) and response.get("request_id") == request_id:
            if response.get("subtype") != "success":
                raise ContractError("rewind_failed", str(response.get("error") or "Claude could not rewind the files"))
            return response.get("response") or {}
    raise ContractError("rewind_failed", (result.stderr or "Claude returned no rewind response").strip()[-600:])


def main(argv=None):
    try:
        args = build_parser().parse_args(sys.argv[1:] if argv is None else list(argv))
        project_root = args.project_root.resolve()
        binding = runtime_paths.resolve(project_root, home=args.runtime_home, project_id=args.project_id)
        if not binding["registered"]:
            raise ContractError("project_uninitialized", "project has no registered runtime")
        if not AGENT_ID.match(args.agent) or not checkpoints_run_id(args.to_run):
            raise ContractError("rewind_target_invalid", "Invalid agent or run ID")
        agent_directory = Path(binding["agentsRoot"]) / args.agent
        if not (agent_directory / "session.json").is_file():
            raise ContractError("rewind_target_invalid", "The agent does not exist")
        session = safe_read_json(agent_directory / "session.json")
        if session.get("agentId") != args.agent or session.get("projectRoot") != str(project_root):
            raise ContractError("rewind_target_invalid", "The agent does not belong to this project")
        run_directory = agent_directory / "runs" / args.to_run
        if not (run_directory / "state.json").is_file():
            raise ContractError("rewind_target_invalid", "The run does not exist")
        for state_path in (agent_directory / "runs").glob("*/state.json"):
            if safe_read_json(state_path).get("status") in ACTIVE:
                raise ContractError("rewind_agent_busy", "Wait until the agent's running work finishes")
        if args.command == "conversation":
            message = edited_message(args)
            result = {"schemaVersion": 1, "kind": "rewind-conversation-result", "agentId": args.agent, "runId": args.to_run,
                      "applied": args.apply, **rewind_conversation(args, project_root, Path(binding["agentsRoot"]), agent_directory, session)}
            if message is not None:
                result["queued"] = queue_edit(args, project_root, message)
                from screen import publish as screen_publish  # noqa: E402
                screen_publish.publish_quietly(project_root)
            emit(result, sys.stdout)
            return 0
        checkpoint = checkpoints.read(run_directory)
        if not checkpoint:
            raise ContractError("rewind_checkpoint_missing", "This run has no file checkpoint (it ran before checkpoints existed)")
        result = {"schemaVersion": 1, "kind": "rewind-result", "agentId": args.agent, "runId": args.to_run, "applied": args.apply}
        if checkpoint.get("kind") == "native":
            # The preview names the files; an applied rewind reports none, so the preview runs first either way.
            preview = claude_rewind(session, checkpoint["userMessageId"], False)
            if preview.get("canRewind") is False:
                raise ContractError("rewind_unavailable", str(preview.get("error") or "Claude cannot rewind to this run"))
            if args.apply:
                applied = claude_rewind(session, checkpoint["userMessageId"], True)
                if applied.get("canRewind") is False:
                    raise ContractError("rewind_failed", str(applied.get("error") or "Claude could not rewind the files"))
            result.update(mode="native", provider="claude", limitation=CLAUDE_LIMITATION,
                          files=[{"path": relative(Path(path), project_root)} for path in preview.get("filesChanged") or []])
        else:
            if checkpoint.get("error") or not checkpoint.get("repositories"):
                raise ContractError("rewind_checkpoint_missing", checkpoint.get("error") or "The run's folder is not in a Git repository")
            files, safety = [], []
            # Only paths this run or a later run of the agent changed are restored; the user's other edits stay.
            later = [checkpoints.read(directory) for directory in sorted((agent_directory / "runs").iterdir())
                     if directory.is_dir() and directory.name >= args.to_run]
            for repository in checkpoint["repositories"]:
                root = Path(repository["path"])
                rows = checkpoints.changed_paths(root, repository["commit"])
                changed: set[str] = set()
                for record in later:
                    for entry in (record or {}).get("repositories", []) if (record or {}).get("kind") == "snapshot" else []:
                        if entry.get("path") == repository["path"]:
                            paths = checkpoints.touched(entry)
                            changed |= paths if paths is not None else {row["path"] for row in checkpoints.changed_paths(root, entry["commit"])}
                rows = [row for row in rows if row["path"] in changed]
                if args.apply and rows:
                    ref = f"{repository['ref'].rsplit('/', 1)[0]}/rewound-{now().replace(':', '').replace('.', '')}"
                    safety.append({"path": str(root), "ref": ref,
                                   "commit": checkpoints.snapshot(root, ref, f"Agent Factory state before rewinding {args.agent} {args.to_run}")})
                    checkpoints.restore(root, repository["commit"], rows)
                files += [{"path": relative(root / row["path"], project_root), "change": row["status"][0]} for row in rows]
            result.update(mode="snapshot", files=files, **({"safety": safety} if safety else {}))
        emit(result, sys.stdout)
        return 0
    except (ContractError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        emit(error_document(getattr(error, "code", "rewind_failed"), str(error)), sys.stdout)
        return 1


def relative(path: Path, project_root: Path) -> str:
    return str(path.relative_to(project_root)) if path.is_absolute() and path.is_relative_to(project_root) else str(path)


def checkpoints_run_id(value: str) -> bool:
    return isinstance(value, str) and value.startswith("run-") and AGENT_ID.match(value) is not None


if __name__ == "__main__":
    raise SystemExit(main())
