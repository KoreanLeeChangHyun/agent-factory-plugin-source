"""Code checker: ruff with the ratchet rules of ruff-ratchet.toml (on top of ruff.toml) against a recorded baseline.

    python3 tests/contracts/test_static_analysis.py --update   only lower or remove recorded counts after fixes
    python3 tests/contracts/test_static_analysis.py --init     record a missing baseline once

ruff.toml's rules (pyflakes, syntax errors, bugbear) have no recorded findings, so any of them fails. The added rules
(bandit security, blind except, pylint errors and warnings, complexity above 25, ...) keep today's counts per file and
rule in static_analysis.baseline.json as ceilings: see tests/support/finding_ratchet.py.
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import finding_ratchet as ratchet  # noqa: E402

BASELINE = Path(__file__).with_name("static_analysis.baseline.json")
NOTE = ("Ruff findings per file and rule under ruff-ratchet.toml (2026-12-08). Counts may only fall: "
        "python3 tests/contracts/test_static_analysis.py --update. See docs/skills/rule-plugin-development.")
RUFF = "ruff>=0.16,<0.17"


def ruff() -> list[dict]:
    command = [*ratchet.python_tool("ruff", RUFF), "check", "--no-cache", "--config", "ruff-ratchet.toml",
               "--output-format", "json", "--exit-zero", "-q"]
    run = ratchet.run_tool(command)
    if run.returncode != 0:
        raise ratchet.Unavailable(f"ruff exited {run.returncode}: {run.stderr.strip()[-300:]}")
    return [{"location": Path(item["filename"]).resolve().relative_to(ratchet.PLUGIN).as_posix(), "rule": item["code"] or "syntax",
             "line": item["location"]["row"], "message": item["message"]} for item in json.loads(run.stdout)]


class StaticAnalysisTests(unittest.TestCase):
    def test_no_ruff_finding_beyond_the_recorded_baseline(self):
        try:
            findings = ruff()
        except ratchet.Unavailable as reason:
            if ratchet.required():
                raise
            self.skipTest(str(reason))
        failure, _ = ratchet.check(BASELINE, "ruff", findings)
        self.assertEqual("", failure, "fix the new findings (or lower the baseline with --update after fixes)")

    def test_ratchet_fails_a_grown_count_and_notes_a_fallen_one(self):
        recorded = {"a.py": {"S603": 2}}
        errors, notes = ratchet.compare("ruff", {"a.py": {"S603": 3}, "b.py": {"BLE001": 1}}, recorded)
        self.assertEqual([("a.py", "S603"), ("b.py", "BLE001")], [(e["location"], e["rule"]) for e in errors])
        errors, notes = ratchet.compare("ruff", {"a.py": {"S603": 1}}, recorded)
        self.assertEqual([], errors)
        self.assertEqual(1, len(notes))
        self.assertEqual({"a.py": {"S603": 1}}, ratchet.lowered({"a.py": {"S603": 1}, "c.py": {"S110": 4}}, recorded))


if __name__ == "__main__":
    if "--init" in sys.argv or "--update" in sys.argv:
        sys.exit(ratchet.command_line(BASELINE, NOTE, {"ruff": ruff}, sys.argv))
    unittest.main()
