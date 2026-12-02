"""The router's provider turn: one tool-free structured answer from the router model (refactoring unit P14).

The extension ran it through its own bot stream (`chat-inference.ts`); the plugin runs the provider CLI the adapters
use, tool-free and without a saved session: `claude -p --tools "" --json-schema …` or `codex exec --sandbox read-only
--output-schema …`. A router that cannot run on this host (no Codex or Claude model, or no CLI) raises
`semantic_unavailable`, and a turn past the caller's timeout raises `stream_stalled` after one fresh retry, so the
message still routes (`rules.FALLBACK_CODES`). No timeout is set unless the caller gives one.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Mapping

from adapters.claude.capabilities import MODELS as CLAUDE_MODELS
from adapters.claude.policy import effort as claude_effort
from storage.errors import ContractError

# One fresh attempt after a stalled turn; a second stall is reported to the caller as stream_stalled.
STALL_ATTEMPTS = 2
CODEX_MODEL = re.compile(r"^(gpt-|codex-)")


def provider_of(model: str | None) -> str | None:
    if not model:
        return None
    return "claude" if model.startswith("claude-") else "codex" if CODEX_MODEL.match(model) else None


def command(provider: str, executable: str, schema: Mapping[str, Any], execution: Mapping[str, Any], directory: Path) -> list[str]:
    model = str(execution["model"])
    effort = execution.get("reasoningEffort")
    if provider == "claude":
        value = [executable, "-p", "--output-format", "json", "--tools", "", "--no-session-persistence",
                 "--json-schema", json.dumps(schema), "--model", CLAUDE_MODELS.get(model, model)]
        return value + (["--effort", claude_effort(effort)] if claude_effort(effort) else [])
    schema_path = directory / "schema.json"
    schema_path.write_text(json.dumps(schema), encoding="utf-8")
    value = [executable, "exec", "--cd", str(directory), "--skip-git-repo-check", "--ephemeral", "--sandbox", "read-only",
             "--output-schema", str(schema_path), "--output-last-message", str(directory / "answer.json"), "--model", model,
             "-c", "features.goals=false"]
    if effort:
        value += ["-c", "model_reasoning_effort=" + json.dumps(effort)]
    if execution.get("fast") is False:
        value += ["-c", 'service_tier="default"']
    return value + ["-"]


def answer(provider: str, completed: subprocess.CompletedProcess, directory: Path) -> Any:
    if provider == "claude":
        document = json.loads(completed.stdout)
        structured = document.get("structured_output") if isinstance(document, dict) else None
        return structured if structured is not None else json.loads(document.get("result") or "null")
    return json.loads((directory / "answer.json").read_text(encoding="utf-8"))


def provider_infer(prompt: str, schema: Mapping[str, Any], execution: Mapping[str, Any], role: str, *,
                   timeout: float | None = None) -> Any:
    """Run the router turn on the model the execution names; returns the parsed JSON answer."""
    provider = provider_of(execution.get("model"))
    if not provider:
        raise ContractError("semantic_unavailable", "Semantic routing requires a selected Codex or Claude model")
    executable = shutil.which(provider)
    if not executable:
        raise ContractError("semantic_unavailable", f"The {provider} CLI is not installed on this host")
    for attempt in range(1, STALL_ATTEMPTS + 1):
        with tempfile.TemporaryDirectory(prefix="agent-factory-router-") as name:
            directory = Path(name)
            try:
                completed = subprocess.run(command(provider, executable, schema, execution, directory), input=prompt,
                                           capture_output=True, text=True, timeout=timeout, cwd=directory)
            except subprocess.TimeoutExpired:
                if attempt >= STALL_ATTEMPTS:
                    raise ContractError("stream_stalled", f"The {role} turn did not answer in {timeout} seconds") from None
                continue
            if completed.returncode:
                raise ContractError("router_failed", (completed.stderr or completed.stdout)[-400:] or f"{provider} exited {completed.returncode}")
            try:
                return answer(provider, completed, directory)
            except (OSError, ValueError, AttributeError) as error:
                raise ContractError("routing_invalid", f"The {role} answer is not JSON: {error}") from None
    raise ContractError("stream_stalled", f"The {role} turn did not answer")
