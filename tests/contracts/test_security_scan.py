"""Security checker: semgrep, secret scanning and pip-audit against a recorded baseline.

    python3 tests/contracts/test_security_scan.py --update   only lower or remove recorded counts after fixes
    python3 tests/contracts/test_security_scan.py --init     record a missing baseline once

- semgrep: the public registry rule sets p/python and p/security-audit over runtime/, scripts/ and distribution/.
- secrets: semgrep's p/secrets and p/gitleaks (the gitleaks rules) over every tracked or untracked, not ignored file of
  the work tree, so a leaked key is caught before it is committed. Git history is not scanned.
- pip-audit: known vulnerabilities of requirements.txt, per package and advisory id.
Counts per location and rule are ceilings in security_scan.baseline.json (tests/support/finding_ratchet.py). semgrep
must be installed (https://semgrep.dev/docs/getting-started/); rule sets and advisories need the network. Without them
the test is skipped here and fails in CI.
"""
from __future__ import annotations

import json
import os
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import finding_ratchet as ratchet  # noqa: E402

BASELINE = Path(__file__).with_name("security_scan.baseline.json")
NOTE = ("Security findings per location and rule (2026-12-08). Counts may only fall: "
        "python3 tests/contracts/test_security_scan.py --update. See docs/skills/rule-plugin-development.")
SOURCES = re.compile(r"^(runtime|scripts|distribution)/.*\.py$")
SKIPPED = re.compile(r"(^|/)(__pycache__|node_modules)/|\.(png|jpe?g|gif|ico|webp|woff2?|ttf|otf|zip|gz|pdf|pyc)$", re.I)
CODE_RULES = ["p/python", "p/security-audit"]
SECRET_RULES = ["p/secrets", "p/gitleaks"]


def work_tree_files() -> list[str]:
    run = ratchet.run_tool(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"])
    if run.returncode != 0:
        raise ratchet.Unavailable(f"git ls-files failed: {run.stderr.strip()}")
    files = {name for name in run.stdout.split("\0") if name}
    return sorted(name for name in files if not SKIPPED.search(name) and (ratchet.PLUGIN / name).is_file())


def semgrep_scan(configs: list[str], files: list[str]) -> list[dict]:
    command = [os.environ.get("SEMGREP", "semgrep"), "scan", "--metrics=off", "--disable-version-check", "--quiet", "--json",
               "--timeout", "0",  # a rule timing out on a busy machine would drop findings by chance
               *[part for config in configs for part in ("--config", config)], "--", *files]
    run = ratchet.run_tool(command)
    try:
        report = json.loads(run.stdout)
    except json.JSONDecodeError as error:
        raise ratchet.Unavailable(f"semgrep exited {run.returncode}: {run.stderr.strip()[-300:]}") from error
    fatal = [error for error in report.get("errors", []) if error.get("level") == "error"]
    if fatal:
        raise AssertionError(f"semgrep errors: {[error.get('message', error.get('type')) for error in fatal[:3]]}")
    return [{"location": result["path"], "rule": result["check_id"], "line": result["start"]["line"],
             "message": f"[{result['extra'].get('severity')}] {result['extra'].get('message', '').splitlines()[0][:160]}"}
            for result in report.get("results", [])]


def semgrep() -> list[dict]:
    return semgrep_scan(CODE_RULES, [name for name in work_tree_files() if SOURCES.match(name)])


def secrets() -> list[dict]:
    return semgrep_scan(SECRET_RULES, work_tree_files())


def pip_audit() -> list[dict]:
    command = [*ratchet.python_tool("pip_audit", "pip-audit"), "-r", "requirements.txt", "--format", "json",
               "--progress-spinner", "off"]
    run = ratchet.run_tool(command)
    try:
        report = json.loads(run.stdout)
    except json.JSONDecodeError as error:
        raise ratchet.Unavailable(f"pip-audit exited {run.returncode}: {run.stderr.strip()[-300:]}") from error
    return [{"location": dependency["name"], "rule": vulnerability["id"],
             "message": f"{dependency.get('version')} fixed in {vulnerability.get('fix_versions')}"}
            for dependency in report.get("dependencies", []) for vulnerability in dependency.get("vulns", [])]


TOOLS = {"semgrep": semgrep, "secrets": secrets, "pip-audit": pip_audit}


class SecurityScanTests(unittest.TestCase):
    def check_tool(self, tool: str):
        try:
            findings = TOOLS[tool]()
        except ratchet.Unavailable as reason:
            if ratchet.required():
                raise
            self.skipTest(str(reason))
        failure, _ = ratchet.check(BASELINE, tool, findings)
        self.assertEqual("", failure, "fix the new findings (or lower the baseline with --update after fixes)")

    def test_semgrep_has_no_finding_beyond_the_recorded_baseline(self):
        self.check_tool("semgrep")

    def test_work_tree_has_no_secret_beyond_the_recorded_baseline(self):
        self.check_tool("secrets")

    def test_requirements_have_no_advisory_beyond_the_recorded_baseline(self):
        self.check_tool("pip-audit")


if __name__ == "__main__":
    if "--init" in sys.argv or "--update" in sys.argv:
        sys.exit(ratchet.command_line(BASELINE, NOTE, TOOLS, sys.argv))
    unittest.main()
