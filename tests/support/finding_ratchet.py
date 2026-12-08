"""Baseline ratchet shared by the code checker (test_static_analysis.py) and the security checker (test_security_scan.py).

A tool reports findings as dicts with `location` (a repository file, or a package for dependency audits), `rule`, `line`
and `message`. The baseline records, per tool, how many findings each location has per rule. A count above the recorded
one fails; a count below it is a note until `--update` lowers it. `--update` only lowers or removes entries and `--init`
records a missing baseline once, so a new finding is never accepted silently: fix it, or edit the baseline by hand in the
same commit and say why in the commit message.

A tool that cannot run here (not installed, offline) is skipped; in CI (`CI=true`) or with `AF_CHECK_REQUIRED=1` it
fails instead.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterable
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[2]


class Unavailable(Exception):
    """The tool cannot run in this environment (not installed, no network)."""


def required() -> bool:
    return os.environ.get("CI") == "true" or os.environ.get("AF_CHECK_REQUIRED") == "1"


def count(findings: Iterable[dict]) -> dict[str, dict[str, int]]:
    counts: dict[str, dict[str, int]] = {}
    for finding in findings:
        rules = counts.setdefault(finding["location"], {})
        rules[finding["rule"]] = rules.get(finding["rule"], 0) + 1
    return counts


def compare(tool: str, current: dict, recorded: dict) -> tuple[list[dict], list[str]]:
    """Errors for counts above the record, notes for counts below it."""
    errors, notes = [], []
    for location in sorted(set(current) | set(recorded)):
        now, then = current.get(location, {}), recorded.get(location, {})
        for rule in sorted(set(now) | set(then)):
            found, ceiling = now.get(rule, 0), then.get(rule, 0)
            if found > ceiling:
                errors.append({"tool": tool, "location": location, "rule": rule, "count": found, "ceiling": ceiling})
            elif found < ceiling:
                notes.append(f"{tool} {location} {rule}: {found} (recorded {ceiling}; --update lowers it)")
    return errors, notes


def lowered(current: dict, recorded: dict) -> dict:
    """The record lowered to today's counts; nothing is ever added."""
    out: dict[str, dict[str, int]] = {}
    for location, rules in recorded.items():
        for rule, ceiling in rules.items():
            found = min(ceiling, current.get(location, {}).get(rule, 0))
            if found:
                out.setdefault(location, {})[rule] = found
    return out


def total(section: dict) -> int:
    return sum(sum(rules.values()) for rules in section.values())


def serialize(baseline: dict, tools: Iterable[str]) -> str:
    """One line per location keeps the file short and its diffs readable."""
    tools = list(tools)
    lines = ["{", f' "note": {json.dumps(baseline["note"], ensure_ascii=False)},']
    for tool_index, tool in enumerate(tools):
        section = baseline.get(tool, {})
        lines.append(f" {json.dumps(tool)}: {{")
        locations = sorted(section)
        for index, location in enumerate(locations):
            rules = {rule: section[location][rule] for rule in sorted(section[location])}
            comma = "," if index < len(locations) - 1 else ""
            lines.append(f"  {json.dumps(location)}: {json.dumps(rules, separators=(',', ':'))}{comma}")
        lines.append(" }" + ("," if tool_index < len(tools) - 1 else ""))
    lines.append("}")
    return "\n".join(lines) + "\n"


def describe(errors: list[dict], findings: list[dict]) -> str:
    """Failure text: each grown count with the tool's current findings of that rule in that location."""
    lines = []
    for error in errors:
        lines.append(f"new {error['tool']} finding: {error['location']} {error['rule']}: "
                     f"{error['count']} (recorded {error['ceiling']})")
        matches = [f for f in findings if f["location"] == error["location"] and f["rule"] == error["rule"]][:10]
        lines += [f"  {f['location']}:{f.get('line') or ''} {f.get('message') or ''}".rstrip() for f in matches]
    return "\n".join(lines)


def check(baseline_path: Path, tool: str, findings: list[dict]) -> tuple[str, list[str]]:
    """Failure text ('' when the tool is within its record) and notes for one tool."""
    recorded = json.loads(baseline_path.read_text(encoding="utf-8")).get(tool, {})
    errors, notes = compare(tool, count(findings), recorded)
    return describe(errors, findings), notes


def command_line(baseline_path: Path, note: str, tools: dict[str, Callable[[], list[dict]]], argv: list[str]) -> int:
    """`--init` records a missing baseline, `--update` lowers it; otherwise reports like the test does."""
    init, update = "--init" in argv, "--update" in argv
    if init and baseline_path.exists():
        print("baseline exists; use --update (it only lowers entries)", file=sys.stderr)
        return 1
    stored = json.loads(baseline_path.read_text(encoding="utf-8")) if baseline_path.exists() else {"note": note}
    result, failed = {"note": stored.get("note", note)}, False
    for tool, run in tools.items():
        recorded = stored.get(tool, {})
        try:
            findings = run()
        except Unavailable as reason:
            result[tool] = recorded
            print(f"{tool} could not run: {reason}", file=sys.stderr)
            failed = failed or init or required()
            continue
        current = count(findings)
        result[tool] = current if init else lowered(current, recorded) if update else recorded
        errors, notes = compare(tool, current, result[tool])
        for line in notes[:20]:
            print(f"note: {line}")
        if errors:
            print(describe(errors, findings), file=sys.stderr)
            failed = True
        print(f"{tool}: {'%d new' % len(errors) if errors else 'ok'} (recorded {total(result[tool])}, now {total(current)})")
    if init or update:
        baseline_path.write_text(serialize(result, tools), encoding="utf-8")
        print(f"{'recorded' if init else 'lowered'} baseline {json.dumps({tool: total(result[tool]) for tool in tools})}")
    return 1 if failed else 0


def run_tool(arguments: list[str], *, cwd: Path = PLUGIN, timeout: int = 600) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(arguments, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False)
    except FileNotFoundError as error:
        raise Unavailable(f"{arguments[0]} is not installed") from error


def python_tool(module: str, requirement: str) -> list[str]:
    """The tool from this interpreter's environment, else from PATH, else an isolated `uv run` environment."""
    probe = subprocess.run([sys.executable, "-c", f"import {module}"], capture_output=True, check=False)
    if probe.returncode == 0:
        return [sys.executable, "-m", module]
    executable = module.replace("_", "-")
    if shutil.which(executable):
        return [executable]
    if shutil.which("uv"):
        return ["uv", "run", "-q", "--no-project", "--with", requirement, executable]
    raise Unavailable(f"{executable} is not installed and uv is unavailable")
