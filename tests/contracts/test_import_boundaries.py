"""Mechanical check of the plugin's module boundaries (docs/skills/design-workspace-architecture, "의존 규칙").

    python3 tests/contracts/test_import_boundaries.py --update   only remove fixed entries and lower ceilings
    python3 tests/contracts/test_import_boundaries.py --init     record today's findings (refactoring phase 1 only)

The baseline is a ratchet: a finding that is not recorded fails, a recorded one that no longer exists also fails until
--update removes it, and a recorded oversized file may shrink but never grow. Function-level imports count as well.
"""
from __future__ import annotations

import ast
import json
import sys
import unittest
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[2]
BASELINE = Path(__file__).with_name("import_boundaries.baseline.json")
SIZE_LIMIT = 800
# Target layering, lowest first: a package may import only packages of a lower rank (and itself).
# `documents` is the target home of the document scripts' logic (migration unit P3); it does not exist yet.
RANKS = {"system": 0, "storage": 1, "contracts": 2, "hooks": 3, "documents": 3, "execution": 4, "adapters": 5,
         "runs": 6, "tasks": 7, "conductor": 8}
STATUSES = {"completed", "failed", "cancelled", "needs-human-decision", "runtime-error"}
# The one home of the run and loop status vocabulary (migration unit P0).
STATUS_HOME = "runtime/contracts/status.py"
LISTS = ("imports", "scriptImports", "privateImports", "statusSets")


def python_files(directory: Path) -> list[Path]:
    return sorted(path for path in directory.rglob("*.py") if "__pycache__" not in path.parts)


def inspect() -> dict:
    runtime, scripts = PLUGIN / "runtime", PLUGIN / "scripts"
    script_names = {path.stem for path in scripts.glob("*.py")}
    found = {key: set() for key in LISTS}
    sizes: dict[str, int] = {}
    status_counts: dict[str, int] = {}
    for path in python_files(runtime) + python_files(scripts):
        relative = path.relative_to(PLUGIN).as_posix()
        text = path.read_text(encoding="utf-8")
        lines = text.count("\n") + (0 if text.endswith("\n") or not text else 1)
        if lines > SIZE_LIMIT:
            sizes[relative] = lines
        tree = ast.parse(text, filename=relative)
        in_runtime = relative.startswith("runtime/")
        package = path.relative_to(runtime).parts[0] if in_runtime else None
        for node in ast.walk(tree):
            modules: list[tuple[str, list[str]]] = []
            if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                modules.append((node.module, [alias.name for alias in node.names]))
            elif isinstance(node, ast.Import):
                modules.extend((alias.name, []) for alias in node.names)
            for module, names in modules:
                head = module.split(".")[0]
                if head in RANKS:
                    if in_runtime and head != package and RANKS[head] >= RANKS.get(package, -1):
                        found["imports"].add(f"{relative} -> {module}")
                    if head != package and any(name.startswith("_") and not name.startswith("__") for name in names):
                        found["privateImports"].add(f"{relative} -> {module}." + ",".join(sorted(
                            name for name in names if name.startswith("_"))))
                elif head in script_names and head != path.stem:
                    # Runtime code must not depend on CLI scripts; scripts stay thin shells over the runtime.
                    found["scriptImports"].add(f"{relative} -> {head}")
            if relative != STATUS_HOME and isinstance(node, (ast.Set, ast.List, ast.Tuple)):
                listed = {item.value for item in node.elts if isinstance(item, ast.Constant) and isinstance(item.value, str)}
                if len(listed & STATUSES) >= 2:
                    status_counts[relative] = status_counts.get(relative, 0) + 1
    found["statusSets"] = {f"{file} x{count}" for file, count in status_counts.items()}
    return {**{key: sorted(value) for key, value in found.items()}, "sizes": sizes}


def compare(current: dict, baseline: dict) -> tuple[list[str], list[str]]:
    errors, notes = [], []
    for key in LISTS:
        recorded, present = set(baseline.get(key, [])), set(current[key])
        errors += [f"new {key} violation: {item}" for item in sorted(present - recorded)]
        errors += [f"fixed {key} entry still recorded (run --update): {item}" for item in sorted(recorded - present)]
    ceilings = baseline.get("sizes", {})
    for file, lines in sorted(current["sizes"].items()):
        if file not in ceilings:
            errors.append(f"new oversized file: {file} has {lines} lines (limit {SIZE_LIMIT})")
        elif lines > ceilings[file]:
            errors.append(f"oversized file grew: {file} has {lines} lines (recorded ceiling {ceilings[file]})")
        elif lines < ceilings[file]:
            notes.append(f"{file} shrank to {lines} lines (ceiling {ceilings[file]}; --update lowers it)")
    errors += [f"file is within the limit or gone; remove its ceiling (run --update): {file}"
               for file in sorted(set(ceilings) - set(current["sizes"]))]
    return errors, notes


def write(value: dict) -> None:
    value = {**value, "note": "Recorded debt of refactoring phase 1 (2026-12-01). Entries may only be removed; "
                              "see docs/skills/design-workspace-architecture."}
    BASELINE.write_text(json.dumps(value, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")


class ImportBoundaryTests(unittest.TestCase):
    def test_no_boundary_violation_beyond_the_recorded_baseline(self):
        errors, _notes = compare(inspect(), json.loads(BASELINE.read_text(encoding="utf-8")))
        self.assertEqual(errors, [], "\n".join(errors))

    def test_rules_catch_each_violation_kind(self):
        current = {"imports": ["runtime/storage/a.py -> conductor.rooms"], "scriptImports": [], "privateImports": [],
                   "statusSets": [], "sizes": {"runtime/x.py": 900}}
        errors, _ = compare(current, {"imports": [], "sizes": {}})
        self.assertIn("new imports violation: runtime/storage/a.py -> conductor.rooms", errors)
        self.assertIn("new oversized file: runtime/x.py has 900 lines (limit 800)", errors)
        errors, notes = compare({**current, "imports": [], "sizes": {"runtime/x.py": 850}},
                                {"imports": ["runtime/storage/a.py -> conductor.rooms"], "sizes": {"runtime/x.py": 900}})
        self.assertEqual(errors, ["fixed imports entry still recorded (run --update): runtime/storage/a.py -> conductor.rooms"])
        self.assertEqual(len(notes), 1)
        errors, _ = compare({**current, "imports": [], "sizes": {"runtime/x.py": 901}}, {"sizes": {"runtime/x.py": 900}})
        self.assertEqual(errors, ["oversized file grew: runtime/x.py has 901 lines (recorded ceiling 900)"])


if __name__ == "__main__":
    if "--init" in sys.argv:
        write(inspect())
    elif "--update" in sys.argv:
        current, baseline = inspect(), json.loads(BASELINE.read_text(encoding="utf-8"))
        kept = {key: [item for item in baseline.get(key, []) if item in current[key]] for key in LISTS}
        kept["sizes"] = {file: min(ceiling, current["sizes"][file])
                         for file, ceiling in baseline.get("sizes", {}).items() if file in current["sizes"]}
        write(kept)
    else:
        unittest.main()
        raise SystemExit(0)
    recorded = json.loads(BASELINE.read_text(encoding="utf-8"))
    print(", ".join(f"{len(recorded[key])} {key}" for key in LISTS), f"{len(recorded['sizes'])} size ceilings")
