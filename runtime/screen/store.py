"""Atomic, revision-checked writes of one screen snapshot file.

A snapshot is replaced through a temporary file and a rename (`storage.files.atomic_write_json`), so a reader sees
the old or the new document, never a part. Each file has a lock; a writer builds and writes under it, so the last
writer has read the newest state, and `revision` grows by one per write. A writer that read the file at an older
revision (`expected_revision`) is refused with `screen_revision_stale` and the file is left as it is.
"""
from __future__ import annotations

import contextlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from contracts import screen as contract
from runs import trace
from storage import paths as runtime_paths
from storage.errors import ContractError
from storage.files import atomic_write_json, ensure_directory, file_lock, find_project_anchor, reject_symlink


@dataclass(frozen=True)
class Location:
    """One registered project's runtime directories."""
    project_root: Path
    runtime_root: Path
    agents_root: Path
    project_id: str
    home: Path

    @property
    def screen_root(self) -> Path:
        return self.runtime_root / contract.DIRECTORY

    def path(self, kind: str, agent_id: str | None = None, run_id: str | None = None) -> Path:
        return self.screen_root / contract.relative_path(kind, agent_id, run_id)


def locate(project_root) -> Location:
    binding = runtime_paths.resolve(project_root)
    runtime_paths.require_ready(binding)
    if not binding.get("registered"):
        raise ContractError("project_uninitialized", "project has no registered runtime; use exec.py init")
    return Location(Path(binding["projectRoot"]), Path(binding["runtimeRoot"]), Path(binding["agentsRoot"]),
                    binding["projectId"], Path(binding["home"]))


def timestamp(value: datetime | None = None) -> str:
    value = value or datetime.now(timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_timestamp(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def plugin_version() -> str | None:
    return trace.resource().get("serviceVersion")


def header(location: Location, kind: str, revision: int, *, fresh: bool, generated: datetime | None = None) -> dict[str, Any]:
    generated = generated or datetime.now(timezone.utc)
    seconds = contract.FRESH_SECONDS.get(kind)
    return {"kind": kind, "schemaVersion": contract.SCHEMA_VERSIONS[kind], "revision": revision,
            "generatedAt": timestamp(generated),
            "freshUntil": timestamp(generated + timedelta(seconds=seconds)) if fresh and seconds else None,
            "pluginVersion": plugin_version(), "projectId": location.project_id,
            **({"features": list(contract.FEATURES[kind])} if kind in contract.FEATURES else {})}


def read(path: Path) -> dict[str, Any] | None:
    """The current snapshot, or None when it is missing or unreadable (it is then rebuilt)."""
    try:
        reject_symlink(path)
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, ContractError):
        return None
    return value if isinstance(value, dict) else None


def revision_of(document: dict[str, Any] | None) -> int:
    value = (document or {}).get("revision")
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def lock_path(location: Location, path: Path) -> Path:
    relative = path.relative_to(location.screen_root).as_posix().replace("/", "__")
    return location.screen_root / ".locks" / f"{relative}.lock"


@contextlib.contextmanager
def locked(location: Location, path: Path) -> Iterator[None]:
    lock = lock_path(location, path)
    ensure_directory(lock.parent, find_project_anchor(lock.parent))
    with file_lock(lock):
        yield


def write(location: Location, kind: str, path: Path, build: Callable[[], tuple[dict[str, Any], bool]], *,
          expected_revision: int | None = None) -> dict[str, Any]:
    """Build and write one snapshot under its lock; `build` returns the body and whether it can change by itself."""
    with locked(location, path):
        current = revision_of(read(path))
        if expected_revision is not None and expected_revision != current:
            raise ContractError("screen_revision_stale",
                                f"snapshot is at revision {current}, not the expected {expected_revision}")
        body, fresh = build()
        document = {**body, **header(location, kind, current + 1, fresh=fresh)}
        errors = contract.validate(document)
        if errors:
            raise ContractError("screen_contract_invalid", "; ".join(errors))
        ensure_directory(path.parent, find_project_anchor(path.parent))
        atomic_write_json(path, document)
        return document


def stale(document: dict[str, Any] | None, now: datetime | None = None) -> bool:
    """Missing, of another schema version, without a feature this plugin writes (an older plugin wrote it), or past
    its freshUntil."""
    if document is None or contract.compatibility(document) != "current" or contract.missing_features(document):
        return True
    until = parse_timestamp(document.get("freshUntil"))
    return until is not None and (now or datetime.now(timezone.utc)) > until
