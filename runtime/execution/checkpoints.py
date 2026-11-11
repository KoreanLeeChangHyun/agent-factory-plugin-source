"""File checkpoints of agent runs (contract WC-cli-feature-parity F14: wrap what the CLIs offer, build the rest).

Claude Code keeps its own file checkpoints; a Claude run records the request message ID that its native
`rewind_files` control request restores to. Codex (its `thread/revert` changes only conversation history) and
Antigravity have none, so before such a run starts Agent Factory stores the working tree of the run's Git
repository, and of each initialized submodule, as a commit under `refs/agent-factory/checkpoints/`. It uses a
copy of the index, so the user's index, working tree and branches never change. Restoring writes the checkpoint
content back for every path that differs (and removes files added since) after storing the current state the
same way, so a rewind can itself be undone. Git-ignored files are outside every checkpoint.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from storage.files import atomic_write_json, safe_read_json

CHECKPOINT_FILE = "checkpoint.json"
REF_PREFIX = "refs/agent-factory/checkpoints/"
# Checkpoints kept per agent and repository; older runs' refs are removed so Git can collect their objects.
KEEP_RUNS = 30
IDENTITY = {"GIT_AUTHOR_NAME": "Agent Factory", "GIT_AUTHOR_EMAIL": "agent-factory@localhost",
            "GIT_COMMITTER_NAME": "Agent Factory", "GIT_COMMITTER_EMAIL": "agent-factory@localhost"}


def git(repository: Path, *arguments: str, environment: dict[str, str] | None = None, check: bool = True) -> str:
    result = subprocess.run(["git", "-C", str(repository), *arguments], capture_output=True, text=True,
                            env={**os.environ, **IDENTITY, **(environment or {})}, check=False)
    if check and result.returncode:
        raise RuntimeError(f"git {' '.join(arguments[:2])} failed: {result.stderr.strip()[-400:]}")
    return result.stdout


def repositories(directory: Path) -> list[Path]:
    """The Git repository holding a directory and its initialized submodules, outermost first."""
    try:
        top = Path(git(directory, "rev-parse", "--show-toplevel").strip())
    except (RuntimeError, OSError):
        return []
    found = [top]
    try:
        status = git(top, "submodule", "status", "--recursive")
    except RuntimeError:
        return found
    for line in status.splitlines():
        parts = line[1:].split() if line and not line.startswith("-") else []
        if len(parts) >= 2 and (top / parts[1] / ".git").exists():
            found.append(top / parts[1])
    return found


def snapshot(repository: Path, ref: str, message: str) -> str:
    """Commit the repository's current working tree under `ref` without touching its index or work tree."""
    head = git(repository, "rev-parse", "--verify", "--quiet", "HEAD", check=False).strip() or None
    index = Path(git(repository, "rev-parse", "--git-path", "index").strip())
    index = index if index.is_absolute() else repository / index
    with tempfile.TemporaryDirectory(prefix="agent-factory-checkpoint-") as directory:
        temporary = Path(directory) / "index"
        if index.is_file():
            shutil.copyfile(index, temporary)  # Keeps the stat cache, so only changed files are hashed again.
        environment = {"GIT_INDEX_FILE": str(temporary)}
        if not index.is_file() and head:
            git(repository, "read-tree", head, environment=environment)
        git(repository, "add", "-A", "--", ".", environment=environment)
        tree = git(repository, "write-tree", environment=environment).strip()
    commit = git(repository, "commit-tree", tree, *(["-p", head] if head else []), "-m", message).strip()
    git(repository, "update-ref", ref, commit)
    return commit


def prune(repository: Path, agent: str) -> None:
    """Keep the checkpoints of the agent's latest KEEP_RUNS runs in this repository."""
    refs = git(repository, "for-each-ref", "--format=%(refname)", f"{REF_PREFIX}{agent}/").split()
    runs = sorted({ref[len(f"{REF_PREFIX}{agent}/"):].split("/", 1)[0] for ref in refs})
    old = set(runs[:-KEEP_RUNS])
    for ref in refs:
        if ref[len(f"{REF_PREFIX}{agent}/"):].split("/", 1)[0] in old:
            git(repository, "update-ref", "-d", ref)


def capture(state: dict[str, Any], session: dict[str, Any]) -> dict[str, Any] | None:
    """Store the files a run may change, once per run, before its first attempt; never blocks the run."""
    working = session.get("workingDirectory") or session.get("projectRoot")
    if not state.get("statePath") or not working:
        return None
    run_directory = Path(state["statePath"]).parent
    path = run_directory / CHECKPOINT_FILE
    if path.exists() or not run_directory.is_dir():
        return None
    working = Path(working)
    agent, run = state.get("agentId"), state.get("runId")
    record: dict[str, Any] = {"schemaVersion": 1, "kind": "snapshot", "repositories": []}
    try:
        for repository in repositories(working):
            ref = f"{REF_PREFIX}{agent}/{run}/before"
            record["repositories"].append({"path": str(repository), "ref": ref,
                                           "commit": snapshot(repository, ref, f"Agent Factory checkpoint before {agent} {run}")})
            prune(repository, agent)
    except (RuntimeError, OSError, ValueError) as error:
        record["error"] = str(error)[:500]
    try:
        atomic_write_json(path, record)
    except OSError:
        return None
    return record


def capture_after(state: dict[str, Any]) -> None:
    """Store the run's end state too, so a rewind restores only the paths runs changed; never raises."""
    if not state.get("statePath"):
        return
    path = Path(state["statePath"]).parent / CHECKPOINT_FILE
    try:
        record = safe_read_json(path) if path.is_file() else None
        if not record or record.get("kind") != "snapshot" or record.get("completed") or not record.get("repositories"):
            return
        for repository in record["repositories"]:
            ref = repository["ref"].rsplit("/", 1)[0] + "/after"
            repository["after"] = snapshot(Path(repository["path"]), ref, f"Agent Factory checkpoint after {state.get('agentId')} {state.get('runId')}")
        record["completed"] = True
        atomic_write_json(path, record)
    except (RuntimeError, OSError, ValueError, KeyError):
        return


def touched(repository: dict[str, Any]) -> set[str] | None:
    """Paths one run changed in a repository, or None when its end state was not stored."""
    if not repository.get("after"):
        return None
    fields = git(Path(repository["path"]), "diff", "--no-renames", "--ignore-submodules=all", "--name-only", "-z",
                 repository["commit"], repository["after"]).split("\0")
    return {path for path in fields if path}


def record_native(state: dict[str, Any], provider: str, user_message_id: str) -> None:
    """A provider-kept checkpoint: the request message the provider restores files to."""
    if not state.get("statePath"):
        return
    path = Path(state["statePath"]).parent / CHECKPOINT_FILE
    if path.parent.is_dir() and not path.exists():
        try:
            atomic_write_json(path, {"schemaVersion": 1, "kind": "native", "provider": provider, "userMessageId": user_message_id})
        except OSError:
            return


def read(run_directory: Path) -> dict[str, Any] | None:
    path = run_directory / CHECKPOINT_FILE
    return safe_read_json(path) if path.is_file() else None


def changed_paths(repository: Path, commit: str) -> list[dict[str, str]]:
    """Paths whose current content differs from the checkpoint, as Git name-status rows."""
    with tempfile.TemporaryDirectory(prefix="agent-factory-checkpoint-") as directory:
        temporary = Path(directory) / "index"
        index = Path(git(repository, "rev-parse", "--git-path", "index").strip())
        index = index if index.is_absolute() else repository / index
        if index.is_file():
            shutil.copyfile(index, temporary)
        environment = {"GIT_INDEX_FILE": str(temporary)}
        git(repository, "add", "-A", "--", ".", environment=environment)
        current = git(repository, "write-tree", environment=environment).strip()
    fields = git(repository, "diff", "--no-renames", "--ignore-submodules=all", "--name-status", "-z", commit, current).split("\0")
    pairs = [fields[index:index + 2] for index in range(0, len(fields) - 1, 2)]
    return [{"status": status, "path": path} for status, path in pairs if status and path]


def restore(repository: Path, commit: str, rows: list[dict[str, str]]) -> None:
    """Write the checkpoint content back for the given paths; paths added since are removed."""
    for row in rows:
        target = repository / row["path"]
        if row["status"].startswith("A"):
            if target.is_file() or target.is_symlink():
                target.unlink()
            continue
        mode = git(repository, "ls-tree", commit, "--", row["path"]).split(" ", 1)[0]
        data = subprocess.run(["git", "-C", str(repository), "cat-file", "blob", f"{commit}:{row['path']}"],
                              capture_output=True, check=True).stdout
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink() or (mode == "120000" and target.exists()):
            target.unlink()
        if mode == "120000":
            os.symlink(data.decode("utf-8", "surrogateescape"), target)
            continue
        target.write_bytes(data)
        target.chmod(0o755 if mode == "100755" else 0o644)
