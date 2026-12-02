"""Characterization of the plugin's CLI JSON output and persisted record shapes (refactoring phase 1, 2026-12-01).

Installed callers and the extension parse these documents, so moving code into the new structure must not change
them. Each command runs as its own process against an isolated runtime home; the output is reduced to its shape
(keys, value types and the stable vocabulary such as kind, status and error code) and compared with the snapshot
recorded before the move. Record again only for a deliberate, reviewed contract change:

    python3 tests/contracts/test_characterization_cli.py --record
"""
from __future__ import annotations

import runtime_test_home  # noqa: F401  Isolate all runtime subprocesses from the real home.
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[2]
SNAPSHOT = Path(__file__).with_name("cli_characterization.snapshot.json")
# Values kept literally: they are the vocabulary callers branch on. Everything else is reduced to its type.
STABLE = {"kind", "status", "code", "action", "script", "provider", "command", "role", "schemaVersion", "decisionKind",
          "phase", "registered", "applied", "available", "type"}


PROJECT_ID = re.compile(r"project-[0-9a-f]{32}")


def shape(value, key=None):
    if isinstance(value, dict):
        return {("<project-id>" if PROJECT_ID.fullmatch(name) else name): shape(item, name)
                for name, item in sorted(value.items())}
    if isinstance(value, list):
        return {"<list of>": shape(value[0])} if value else []
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return value if key == "schemaVersion" else "<number>"
    return value if key in STABLE else "<str>"


class Fixture:
    """One project with a Main session and runs in each status the commands judge."""

    def __init__(self, base: Path):
        self.base = base
        self.project = base / "project"
        self.project.mkdir()
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith("AGENT_FACTORY_") or key == "AGENT_FACTORY_HOME"}
        self.env["AGENT_FACTORY_HOME"] = str(base / "home")
        self.env["AGENT_FACTORY_EXECUTION_POLICY"] = os.environ["AGENT_FACTORY_EXECUTION_POLICY"]
        self.cli("exec.py", "init")
        agents = Path(self.cli("exec.py", "location")["agentsRoot"])
        self.agents = agents
        main = agents / "main-one"
        (main / "runs").mkdir(parents=True)
        self.write(main / "session.json", {"agentId": "main-one", "role": "main", "provider": "codex",
                                           "projectRoot": str(self.project), "sessionId": "thread-one"})
        # Runs are created and ended by the runtime itself, in the fixture's own home, so their records are real.
        maker = (
            "import importlib.util, json, sys\n"
            "from pathlib import Path\n"
            f"spec = importlib.util.spec_from_file_location('exec', {str(PLUGIN / 'scripts' / 'exec.py')!r})\n"
            "runtime = importlib.util.module_from_spec(spec); spec.loader.exec_module(runtime)\n"
            "ids = {}\n"
            "for name, status in (('completed', 'completed'), ('decision', 'needs-human-decision'), ('failed', 'failed')):\n"
            "    prepared = runtime.create_run(project_root=Path(sys.argv[1]), agent_id='main-one', actor='human',\n"
            "                                  request=b'request', session={'role': 'main', 'maxAttempts': 1})\n"
            "    path = Path(prepared['statePath'])\n"
            "    runtime.atomic_write(path.parent / 'result.md', b'answer\\n')\n"
            "    runtime.mark_terminal(path, status)\n"
            "    ids[name] = path.parent.name\n"
            "print(json.dumps(ids))\n")
        made = subprocess.run([sys.executable, "-c", maker, str(self.project)], cwd=base, env=self.env,
                              capture_output=True, text=True, timeout=120)
        if made.returncode:
            raise AssertionError(f"fixture runs could not be created: {made.stderr[-800:]}")
        self.runs = json.loads(made.stdout)

    @staticmethod
    def write(path: Path, value: dict) -> None:
        path.write_text(json.dumps(value), encoding="utf-8")
        os.chmod(path, 0o600)

    def run(self, script: str, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(PLUGIN / "scripts" / script), *args, "--project-root", str(self.project)],
                              cwd=self.base, env=self.env, capture_output=True, text=True, timeout=120)

    def cli(self, script: str, *args: str) -> dict:
        completed = self.run(script, *args)
        try:
            return json.loads(completed.stdout)
        except ValueError:
            raise AssertionError(f"{script} {' '.join(args)} printed no JSON: {completed.stdout[-400:]} "
                                 f"{completed.stderr[-400:]}") from None


# Migration unit → the commands whose output pins it.
COMMANDS = {
    "P1 runs": [
        ("exec.py", "list"),
        ("exec.py", "reconcile"),
        ("exec.py", "projects"),
        ("exec.py", "status", "--agent", "main-one", "--run-id", "{completed}"),
        ("exec.py", "result", "--agent", "main-one", "--run-id", "{completed}"),
        ("exec.py", "result", "--agent", "main-one", "--run-id", "{decision}"),
        ("exec.py", "status", "--agent", "main-one", "--run-id", "run-missing"),
        ("exec.py", "cancel", "--agent", "main-one", "--run-id", "{completed}"),
        ("exec.py", "cancel", "--agent", "main-one", "--run-id", "{decision}"),
    ],
    "P2 loop": [
        ("loop.py", "status", "--work-agent", "work-none", "--loop-id", "loop-missing"),
    ],
    # Runs after the P1 commands, whose state writes the exec.py entry point publishes: the first `show` finds the
    # agent snapshot before any refresh.
    "P8 screen": [
        ("screen.py", "show", "--kind", "agent", "--agent", "main-one"),
        ("screen.py", "refresh"),
        ("screen.py", "refresh", "--agent", "main-one"),
        ("screen.py", "show", "--kind", "project"),
        ("screen.py", "show", "--kind", "catalog"),
        ("screen.py", "show", "--kind", "events", "--agent", "main-one", "--run-id", "{completed}"),
        ("screen.py", "history", "--agent", "main-one", "--limit", "2"),
        ("screen.py", "show", "--kind", "history", "--agent", "main-one"),
        ("screen.py", "show", "--kind", "agent", "--agent", "main-missing"),
        ("screen.py", "refresh", "--agent", "main-missing"),
        ("screen.py", "show", "--kind", "events", "--agent", "main-one"),
        ("screen.py", "show", "--kind", "events", "--agent", "main-one", "--run-id", "run-missing"),
    ],
    # Unit P9: `status --agent` without a run reports the run lifecycle and allowed actions (kind agent-status).
    "P9 actions": [
        ("exec.py", "status", "--agent", "main-one"),
        ("exec.py", "status", "--agent", "main-one", "--document", "state"),
    ],
    # Unit P3 moved the five document scripts' logic into runtime/documents/; their CLIs keep these outputs.
    # Braces are doubled because each part goes through str.format.
    "P3 documents": [
        ("memory.py", "list"),
        ("memory.py", "search", "--query", "refactoring"),
        ("lessons.py", "check", "--input-json", "{{}}"),
        ("lessons.py", "retrieve", "--input-json", '{{"query": "needle", "scope": "project"}}'),
        ("lessons.py", "retrieve", "--compact", "--input-json", '{{"query": "needle", "scope": "project"}}'),
        ("lessons.py", "audit", "--input-json", '{{"occurrenceIds": ["occurrence-missing"]}}'),
        ("lessons.py", "pending", "--input-json", "{{}}"),
        ("lessons.py", "brief", "--input-json", "{{}}"),
        ("lessons.py", "resolve", "--input-json", '{{"id": "lesson-missing"}}'),
        ("catalog_documents.py",),
        ("search_documents.py", "--query", "needle"),
        ("search_documents.py", "--read-path", "docs/missing.md"),
        ("sync_documents.py", "--check"),
        ("sync_documents.py", "--status"),
        ("sync_documents.py",),
        ("export_documents.py",),
    ],
    # Unit E4: the timeline reads one conversation's finished runs from the history snapshot.
    "E4 timeline": [
        ("screen.py", "history", "--agent", "main-one", "--conversation", "current", "--all"),
        # The page is kept under the agent snapshot's history basis, which the agent snapshot shows with the earlier
        # conversations (`show --kind history` keeps showing the page of every run).
        ("screen.py", "show", "--kind", "agent", "--agent", "main-one"),
        ("screen.py", "history", "--agent", "main-one", "--conversation", "../bad"),
    ],
    "P6 messages": [
        ("messages.py", "inbox", "--agent", "main-one"),
        ("messages.py", "inbox"),
    ],
    "P7 records": [
        ("operation_records.py", "query"),
    ],
}


def observe() -> dict:
    with tempfile.TemporaryDirectory(prefix="af-cli-shapes-") as directory:
        fixture = Fixture(Path(directory))
        observed = {}
        for unit, commands in COMMANDS.items():
            for command in commands:
                completed = fixture.run(*(part.format(**fixture.runs) for part in command))
                try:
                    document = json.loads(completed.stdout)
                except ValueError:
                    document = {"<no JSON>": completed.stdout[-200:]}
                observed[f"{unit}: {' '.join(command)}"] = {"exit": completed.returncode, "shape": shape(document)}
        # Persisted record shapes written by the runtime itself.
        home = Path(directory) / "home"
        observed["P1 runs: registry.json"] = {"shape": shape(json.loads((home / "registry.json").read_text()))}
        observed["P1 runs: layout.json"] = {"shape": shape(json.loads((home / "layout.json").read_text()))}
        for name, run in fixture.runs.items():
            state = json.loads((fixture.agents / "main-one" / "runs" / run / "state.json").read_text())
            observed[f"P1 runs: state.json ({name})"] = {"shape": shape(state)}
        return observed


class CliCharacterizationTests(unittest.TestCase):
    maxDiff = None

    def test_cli_output_and_record_shapes_match_the_recorded_snapshot(self):
        expected = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
        observed = observe()
        self.assertEqual(sorted(observed), sorted(expected), "the set of pinned commands changed")
        for name in expected:
            with self.subTest(command=name):
                self.assertEqual(observed[name], expected[name])


if __name__ == "__main__":
    if "--record" in sys.argv:
        SNAPSHOT.write_text(json.dumps(observe(), ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        print(f"recorded {SNAPSHOT}")
    else:
        unittest.main()
