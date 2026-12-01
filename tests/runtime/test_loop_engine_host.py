"""The loop engine's hosts (refactoring unit P2): runtime/tasks/loop runs without importing scripts/exec.py.

Other loop tests bind the loop to a test-loaded exec module; these cover the standalone hosts a real loop.py
process and runtime callers use.
"""
from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

PLUGIN = Path(__file__).resolve().parents[2]


class LoopEngineHostTests(unittest.TestCase):
    def test_standalone_hosts_bind_the_engine_to_their_own_namespace(self):
        from runs import host as run_host
        from tasks.loop import host as loop_host
        from conductor import team
        runs = run_host.create()
        engine = loop_host.create(runs=runs, services={"team": team, "control_center": "conductor.control_center"})
        self.assertIs(engine.runs, runs)
        self.assertEqual(runs.SCRIPT_PATH, PLUGIN / "scripts" / "exec.py")
        self.assertEqual(engine.LOOP_SCRIPT, PLUGIN / "scripts" / "loop.py")
        self.assertIs(engine.team, team)
        self.assertEqual(engine.control_center.__name__, "conductor.control_center")
        self.assertEqual(runs.task_modes.__name__, "tasks.modes")  # LAZY_MODULES through the host
        self.assertEqual(engine.failure_class({"code": "receipt_missing"}), "contract")
        with self.assertRaises(AttributeError):
            engine.missing_service  # noqa: B018 - only declared services resolve
        # The exec client reads the host through its bound class.
        self.assertIs(engine.AgentRuntime.host.runs, runs)
        path = Path("/nonexistent/loop-one/state.json")
        # A name patched on the loop host or on its runs host is observed by every engine function bound to it.
        with mock.patch.object(engine, "publish_progress") as publish, \
                mock.patch.object(runs, "atomic_write_json") as write, mock.patch("runs.trace.loop_transition"):
            engine.save_loop_state(path, {"loopId": "loop-one", "status": "active"})
        publish.assert_called_once()
        write.assert_called_once_with(path, {"loopId": "loop-one", "status": "active", "stateRevision": 1})

    def test_runs_host_instances_are_independent_patch_points(self):
        from runs import host as run_host
        first, second = run_host.create(), run_host.create()
        with mock.patch.object(first, "iter_agent_directories", return_value=iter(())) as patched:
            self.assertEqual(list(first.iter_run_states(Path("/nonexistent"))), [])
            patched.assert_called_once()
        self.assertIsNot(first.ACTIVE_STATES, second.ACTIVE_STATES)
        self.assertEqual(first.ACTIVE_STATES, second.ACTIVE_STATES)

    def test_loop_script_never_imports_exec(self):
        code = (
            "import importlib.util, json, sys\n"
            f"spec = importlib.util.spec_from_file_location('loop', {str(PLUGIN / 'scripts' / 'loop.py')!r})\n"
            "loop = importlib.util.module_from_spec(spec); spec.loader.exec_module(loop)\n"
            "print(json.dumps({'exec': 'exec' in sys.modules, 'script': str(loop.runs.SCRIPT_PATH),\n"
            "                  'loop': str(loop.LOOP_SCRIPT), 'bound': loop.AgentRuntime.host.runs is loop.runs}))\n")
        completed = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=True)
        observed = json.loads(completed.stdout)
        self.assertEqual(observed, {"exec": False, "script": str(PLUGIN / "scripts" / "exec.py"),
                                    "loop": str(PLUGIN / "scripts" / "loop.py"), "bound": True})


if __name__ == "__main__":
    unittest.main()
