"""The conductor package's split (refactoring unit P4).

`conductor.queue.Store` and `conductor.performers.Performers` are composed of mixins in their own modules, and the
runtime drivers live in their own modules; each is a package (`queue/`, `performers/`, `runtime/`) whose `__init__`
keeps every name the original module defined. Conductor services
read run records through one shared runs host (`conductor.runs_host`), never by importing scripts/exec.py.
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PLUGIN = Path(__file__).resolve().parents[2]


def own_methods(cls):
    return {name for name, value in vars(cls).items() if callable(value) or isinstance(value, staticmethod)}


class ConductorSplitTests(unittest.TestCase):
    def assert_composed(self, composed, expected_parts):
        parts = composed.__mro__[1:-1]
        self.assertEqual([part.__name__ for part in parts], expected_parts)
        seen = {}
        for part in parts:
            for name in own_methods(part):
                # A method defined in two parts would be silently shadowed by the earlier one.
                self.assertNotIn(name, seen, "%s is defined in %s and %s" % (name, seen.get(name), part.__name__))
                seen[name] = part.__name__

    def test_store_and_performers_are_composed_without_shadowed_methods(self):
        from conductor import queue, performers
        self.assert_composed(queue.Store, ["Ledger", "Router", "Controls", "Turns", "Consumers"])
        self.assert_composed(performers.Performers, ["Employment", "Sessions", "Knowledge", "Handoff"])
        self.assertEqual(own_methods(queue.Store), set())  # the facade adds no behaviour
        self.assertIn("__init__", own_methods(queue.Ledger))
        self.assertIn("__init__", own_methods(performers.Performers))

    def test_original_modules_keep_their_names(self):
        from conductor import queue, performers, runtime
        from conductor.queue import store as queue_store
        from conductor.performers import common as performer_common
        from conductor.runtime import conductors as runtime_conductors, executors as runtime_executors
        for module, names in (
                (queue, ["Store", "StaleOwner", "SimulatedCrash", "POISON_ATTEMPTS", "SUBSCRIPTIONS", "CLASSES",
                         "DELEGATION_TERMINAL", "ATTEMPT_TERMINAL", "PERFORMER_ACTIONS", "ROUTES", "SCHEMA",
                         "digest", "ident", "iso", "require", "database_path"]),
                (performers, ["Performers", "SCHEMA", "POLICY", "NUMERIC", "FIXED", "MEMORY_KINDS", "terms",
                              "_digest", "_ident", "_text", "_source", "_within"]),
                (runtime, ["Runtime", "serve", "FakeConductor", "ManagedConductor", "parse_commands",
                           "CONDUCTOR_INSTRUCTIONS", "HANGUL", "FakeExecutor", "ManagedExecutor"])):
            for name in names:
                self.assertTrue(hasattr(module, name), "%s.%s" % (module.__name__, name))
            self.assertTrue(set(names) <= set(module.__all__))
        # Re-exports are the same objects, so an identity or isinstance check behaves as before.
        self.assertIs(queue.StaleOwner, queue_store.StaleOwner)
        self.assertIs(performers.SCHEMA, performer_common.SCHEMA)
        self.assertIs(runtime.ManagedConductor, runtime_conductors.ManagedConductor)
        self.assertIs(runtime.ManagedExecutor, runtime_executors.ManagedExecutor)

    def test_store_still_creates_its_ledger(self):
        from conductor import queue
        with tempfile.TemporaryDirectory() as directory:
            store = queue.Store(Path(directory) / "conductor-queue.sqlite3")
            try:
                tables = {row[0] for row in store.connection().execute("SELECT name FROM sqlite_master WHERE type='table'")}
            finally:
                store.close()
        self.assertTrue({"inputs", "events", "employments"} <= tables)


class ConductorRunsHostTests(unittest.TestCase):
    def test_one_standalone_host_per_process(self):
        from conductor import runs_host
        with mock.patch.object(runs_host, "HOST", None):
            first = runs_host.get()
            self.assertIs(runs_host.get(), first)
            self.assertIsNot(first, sys.modules.get("exec"))
            self.assertEqual(first.SCRIPT_PATH, PLUGIN / "scripts" / "exec.py")
            for name in ("find_run", "validate_receipt", "safe_read_bytes", "load_session", "heartbeat_stale", "AGENT_ID"):
                self.assertTrue(hasattr(first, name), name)

    def test_conductor_services_read_runs_through_the_bound_host(self):
        from conductor import runs_host
        from conductor.backend import ManagedBackend
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "result.md").write_text("Bounded result")
            raw = {"resultPath": str(root / "result.md"), "decisionKind": None, "decisionScope": None}
            fake = SimpleNamespace(find_run=mock.Mock(return_value=raw), safe_read_bytes=lambda path, limit: path.read_bytes())
            backend = ManagedBackend(SimpleNamespace(root=root, path=root / "conductor-queue.sqlite3"))
            with mock.patch.object(runs_host, "HOST", fake):
                value = backend.question({"agentId": "work-one", "runId": "run-one"})
        fake.find_run.assert_called_once_with(root, "work-one", "run-one")
        self.assertEqual(value["text"], "Bounded result")

    def test_conductor_process_never_imports_exec(self):
        code = ("import sys; sys.path.insert(0, %r)\n"
                "from conductor import backend, roles, workflows, work_units, queue, runtime, rooms, runs_host\n"
                "runs_host.get()\n"
                "print('exec' in sys.modules)") % str(PLUGIN / "runtime")
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.strip(), "False")


if __name__ == "__main__":
    unittest.main()
