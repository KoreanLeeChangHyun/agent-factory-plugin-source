"""The periodic sweep settles a loop left `running` after its child ended, and never touches a running one.

Human decision 2026-11-15: the extension host clears such stuck loops automatically every 2 minutes,
the same step as the manual `loop.py reconcile` used before (issue #25).
"""
from __future__ import annotations

import runtime_test_home  # noqa: F401  Isolate all runtime subprocesses from the real home.

import unittest
from pathlib import Path
from unittest import mock

import test_agent_loop as base


class LoopSweepTests(base.AgentLoopContractTests):
    """Reuses the loop fixture; only the tests below run here."""

    def sweep(self, started):
        with mock.patch.object(self.agent_loop, "launch_driver") as launch:
            result = self.loop_main("sweep", started["loopId"])
        return result, launch

    def test_a_finished_child_is_settled_even_while_a_stuck_driver_holds_its_lock(self):
        started = self.start(["--task-mode", "work"])
        path = Path(started["statePath"])
        self.runtime.complete_work("work-agent", started["latestWorkRunId"])
        self.assertEqual(self.agent_exec.safe_read_json(path)["status"], "active")
        # `heal` skips a loop whose driver still holds the lock; the sweep does not.
        with self.agent_exec.file_lock(path.parent / ".driver.lock"):
            swept, launch = self.sweep(started)
        self.assertTrue(swept["swept"])
        self.assertEqual(swept["status"], "completed")
        self.assertEqual(swept["workflow"]["tasks"][0]["workStatus"], "completed")
        self.assertEqual(self.agent_exec.safe_read_json(path)["status"], "completed")
        self.assertEqual(len(self.runtime.dispatches), 1)
        launch.assert_not_called()

    def test_a_child_whose_worker_died_is_settled_through_exec(self):
        started = self.start(["--task-mode", "work"])
        run = self.runtime.runs[("work-agent", started["latestWorkRunId"])]
        run["status"] = "running"

        def worker_gone(agent_id):
            # exec marks a run whose heartbeat expired with no live process as failed.
            self.runtime.stale_checks.append(agent_id)
            run["status"] = "failed"
            return [run]

        with mock.patch.object(self.runtime, "reconcile_stale", side_effect=worker_gone):
            swept, _launch = self.sweep(started)
        self.assertTrue(swept["swept"])
        self.assertEqual(self.runtime.stale_checks, ["work-agent"])
        self.assertEqual(swept["status"], "runtime-error")
        self.assertEqual(len(self.runtime.dispatches), 1)

    def test_a_running_child_leaves_the_loop_unchanged(self):
        started = self.start()
        path = Path(started["statePath"])
        self.runtime.runs[("work-agent", started["latestWorkRunId"])]["status"] = "running"
        before = path.read_bytes()
        swept, launch = self.sweep(started)
        self.assertFalse(swept["swept"])
        self.assertEqual(swept["status"], "active")
        self.assertEqual(path.read_bytes(), before)
        # Only exec's own liveness check ran; nothing was dispatched or relaunched.
        self.assertEqual(self.runtime.stale_checks, ["work-agent"])
        self.assertEqual(len(self.runtime.dispatches), 1)
        launch.assert_not_called()

    def test_a_stopped_loop_is_not_resumed(self):
        started = self.start()
        path = Path(started["statePath"])
        state = self.agent_exec.safe_read_json(path)
        state.update(status="needs-human-decision", phase="waiting-human")
        self.agent_exec.atomic_write_json(path, state)
        self.runtime.complete_work("work-agent", started["latestWorkRunId"])
        before = path.read_bytes()
        swept, launch = self.sweep(started)
        self.assertFalse(swept["swept"])
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.runtime.stale_checks, [])
        launch.assert_not_called()


# Only the sweep cases run from this module; the inherited fixture's own tests run in test_agent_loop.
for _name in [name for name in vars(base.AgentLoopContractTests) if name.startswith("test_")]:
    setattr(LoopSweepTests, _name, None)


if __name__ == "__main__":
    unittest.main()
