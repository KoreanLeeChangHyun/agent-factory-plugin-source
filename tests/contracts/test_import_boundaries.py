"""Mechanical check of the plugin's module boundaries (docs/skills/design-workspace-architecture, "의존 규칙").

    python3 tests/contracts/test_import_boundaries.py --update   only remove fixed entries and lower ceilings
    python3 tests/contracts/test_import_boundaries.py --init     record today's findings (refactoring phase 1 only)

The baseline is a ratchet: a finding that is not recorded fails, a recorded one that no longer exists also fails until
--update removes it, and a recorded oversized file may shrink but never grow. Function-level imports count as well.

The layout part enforces the directory hierarchy ("디렉터리 계층과 새 코드의 위치"): code files only under known roots and
depths, no prefixed-sibling module groups, no crowded packages, and an `__init__.py` in every runtime package. Recorded
prefix groups and crowded packages are ceilings like file sizes.
"""
from __future__ import annotations

import ast
import json
import re
import sys
import unittest
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[2]
BASELINE = Path(__file__).with_name("import_boundaries.baseline.json")
SIZE_LIMIT = 800
# Target layering, lowest first: a package may import only packages of a lower rank (and itself).
# `documents` holds the document scripts' logic (migration unit P3); higher-layer services (lesson capture) are passed in.
# `screen` writes the screen snapshots (unit P8); lower layers reach it only through change marks and host services.
RANKS = {"system": 0, "storage": 1, "contracts": 2, "hooks": 3, "documents": 3, "execution": 4, "adapters": 5,
         "runs": 6, "tasks": 7, "owners": 8, "screen": 9,
         # Only the old import names of `owners`, for processes started before it moved.
         "conductor": 8}
STATUSES = {"completed", "failed", "cancelled", "needs-human-decision", "runtime-error"}
# The one home of the run and loop status vocabulary (migration unit P0).
STATUS_HOME = "runtime/contracts/status.py"
LISTS = ("imports", "scriptImports", "privateImports", "statusSets", "strayFiles", "missingEntries")
# Modules one package may hold (`__init__.py` excluded) before it must split into sub-packages.
DIRECTORY_LIMIT = 12
# Sibling modules sharing a name prefix (`queue_store`, `queue_routing`, `queue_turns`) that must become a package.
PREFIX_GROUP = 3
# Recorded counts that may only fall: file lines, prefixed-sibling group sizes and crowded package sizes.
CEILINGS = {
    "sizes": ("oversized file", "lines", f"limit {SIZE_LIMIT}"),
    "prefixGroups": ("prefixed-sibling group (make it a package)", "modules", f"groups start at {PREFIX_GROUP}"),
    "crowdedDirs": ("crowded package (split into sub-packages)", "modules", f"limit {DIRECTORY_LIMIT}"),
}
NAME = r"[a-z][a-z0-9_]*"
LAYERS = "|".join(sorted(RANKS))
# Where code files may live: runtime/<layer>/[<package>/[<sub-package>/]], flat scripts and flat test kinds.
# `distribution/` keeps its own layout; `skills/` holds documents only, so code there is never in a known place.
KNOWN_ROOTS = (
    re.compile(rf"^runtime/(?:{LAYERS})/(?:{NAME}/){{0,2}}[^/]+$"),
    re.compile(r"^scripts/[^/]+$"),
    re.compile(r"^tests/conftest\.py$"),
    re.compile(r"^tests/(?:contracts|runtime|integration|benchmarks|support)/[^/]+$"),
    re.compile(r"^distribution/"),
)
CODE_SUFFIXES = {".py", ".js", ".mjs", ".cjs", ".ts", ".sh"}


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
    layout = inspect_layout(code_files())
    return {**{key: sorted(value) for key, value in found.items()}, "sizes": sizes, **layout}


def code_files() -> list[str]:
    skipped = {"__pycache__", "node_modules", ".venv", ".git", ".pytest_cache"}
    return sorted(path.relative_to(PLUGIN).as_posix() for path in PLUGIN.rglob("*")
                  if path.is_file() and path.suffix in CODE_SUFFIXES and not skipped & set(path.relative_to(PLUGIN).parts))


def known_place(file: str) -> bool:
    return any(pattern.match(file) for pattern in KNOWN_ROOTS)


def inspect_layout(files: list[str]) -> dict:
    """Files outside the known roots, runtime packages without `__init__.py`, and prefixed-sibling groups and crowded
    packages (with their module counts) under runtime/."""
    by_directory: dict[str, list[str]] = {}
    for file in files:
        directory, _, name = file.rpartition("/")
        by_directory.setdefault(directory, []).append(name)
    prefix_groups, crowded, missing = {}, {}, []
    for directory, names in sorted(by_directory.items()):
        if not directory.startswith("runtime/"):
            continue
        if "__init__.py" not in names:
            missing.append(directory)
        modules = [name for name in names if name.endswith(".py") and name != "__init__.py"]
        if len(modules) > DIRECTORY_LIMIT:
            crowded[directory] = len(modules)
        heads: dict[str, int] = {}
        for name in modules:
            stem = name[:-3]
            head = stem.split("_")[0]
            if head != stem:
                heads[head] = heads.get(head, 0) + 1
        prefix_groups.update({f"{directory}/{head}_*": count for head, count in heads.items() if count >= PREFIX_GROUP})
    return {"strayFiles": sorted(file for file in files if not known_place(file)), "missingEntries": missing,
            "prefixGroups": prefix_groups, "crowdedDirs": crowded}


def compare(current: dict, baseline: dict) -> tuple[list[str], list[str]]:
    errors, notes = [], []
    for key in LISTS:
        recorded, present = set(baseline.get(key, [])), set(current.get(key, []))
        errors += [f"new {key} violation: {item}" for item in sorted(present - recorded)]
        errors += [f"fixed {key} entry still recorded (run --update): {item}" for item in sorted(recorded - present)]
    for key, (what, unit, limit) in CEILINGS.items():
        found, ceilings = current.get(key, {}), baseline.get(key, {})
        for item, count in sorted(found.items()):
            if item not in ceilings:
                errors.append(f"new {what}: {item} has {count} {unit} ({limit})")
            elif count > ceilings[item]:
                errors.append(f"{what} grew: {item} has {count} {unit} (recorded ceiling {ceilings[item]})")
            elif count < ceilings[item]:
                notes.append(f"{item} shrank to {count} {unit} (ceiling {ceilings[item]}; --update lowers it)")
        gone = "file is within the limit or gone" if key == "sizes" else f"{key} entry is within the limit or gone"
        errors += [f"{gone}; remove its ceiling (run --update): {item}" for item in sorted(set(ceilings) - set(found))]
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
        current = {"imports": ["runtime/storage/a.py -> owners.rooms"], "scriptImports": [], "privateImports": [],
                   "statusSets": [], "sizes": {"runtime/x.py": 900}}
        errors, _ = compare(current, {"imports": [], "sizes": {}})
        self.assertIn("new imports violation: runtime/storage/a.py -> owners.rooms", errors)
        self.assertIn("new oversized file: runtime/x.py has 900 lines (limit 800)", errors)
        errors, notes = compare({**current, "imports": [], "sizes": {"runtime/x.py": 850}},
                                {"imports": ["runtime/storage/a.py -> owners.rooms"], "sizes": {"runtime/x.py": 900}})
        self.assertEqual(errors, ["fixed imports entry still recorded (run --update): runtime/storage/a.py -> owners.rooms"])
        self.assertEqual(len(notes), 1)
        errors, _ = compare({**current, "imports": [], "sizes": {"runtime/x.py": 901}}, {"sizes": {"runtime/x.py": 900}})
        self.assertEqual(errors, ["oversized file grew: runtime/x.py has 901 lines (recorded ceiling 900)"])

    def test_layout_rules_catch_each_finding_kind(self):
        self.assertTrue(known_place("runtime/owners/queue/store.py"))
        self.assertTrue(known_place("runtime/adapters/codex/transport/rpc.py"))
        self.assertFalse(known_place("runtime/adapters/codex/transport/rpc/frames.py"))
        self.assertFalse(known_place("runtime/widgets/a.py"))
        self.assertFalse(known_place("runtime/a.py"))
        self.assertFalse(known_place("runtime/owners/Queue/a.py"))
        self.assertFalse(known_place("scripts/tools/a.py"))
        self.assertFalse(known_place("skills/tool/run.py"))
        self.assertFalse(known_place("tests/runtime/owners/test_a.py"))
        modules = [f"runtime/tasks/m{index}.py" for index in range(13)]
        found = inspect_layout(["runtime/owners/__init__.py", "runtime/owners/queue_a.py", "runtime/owners/queue_b.py",
                                "runtime/owners/queue_c.py", "runtime/screen/x/a.py", "tests/runtime/test_queue_a.py",
                                "tests/runtime/test_queue_b.py", "tests/runtime/test_queue_c.py", "runtime/tasks/__init__.py",
                                *modules])
        self.assertEqual(found["strayFiles"], [])
        self.assertEqual(found["missingEntries"], ["runtime/screen/x"])
        self.assertEqual(found["prefixGroups"], {"runtime/owners/queue_*": 3})
        self.assertEqual(found["crowdedDirs"], {"runtime/tasks": 13})
        errors, _ = compare({"prefixGroups": {"runtime/c/q_*": 3}}, {})
        self.assertEqual(errors, ["new prefixed-sibling group (make it a package): runtime/c/q_* has 3 modules (groups start at 3)"])
        errors, _ = compare({"crowdedDirs": {"runtime/t": 14}}, {"crowdedDirs": {"runtime/t": 13}})
        self.assertEqual(errors, ["crowded package (split into sub-packages) grew: runtime/t has 14 modules (recorded ceiling 13)"])
        errors, _ = compare({}, {"strayFiles": ["runtime/a.py"]})
        self.assertEqual(errors, ["fixed strayFiles entry still recorded (run --update): runtime/a.py"])


if __name__ == "__main__":
    if "--init" in sys.argv:
        write(inspect())
    elif "--update" in sys.argv:
        current, baseline = inspect(), json.loads(BASELINE.read_text(encoding="utf-8"))
        kept = {key: [item for item in baseline.get(key, []) if item in current[key]] for key in LISTS}
        for key in CEILINGS:
            kept[key] = {item: min(ceiling, current[key][item])
                         for item, ceiling in baseline.get(key, {}).items() if item in current[key]}
        write(kept)
    else:
        unittest.main()
        raise SystemExit(0)
    recorded = json.loads(BASELINE.read_text(encoding="utf-8"))
    print(", ".join(f"{len(recorded.get(key, []))} {key}" for key in (*LISTS, *CEILINGS)))
