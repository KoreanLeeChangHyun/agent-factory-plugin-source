"""Characterization of how run statuses are judged where they decide an action (refactoring unit P0).

The status vocabulary has one home, runtime/contracts/status.py. These tests pin the judgments at the public entry
points (cancel, task-history deletion, agent deletion, rewind). Two judgments were wrong in phase 1 and were fixed by
P0: a decision run that no loop holds could be neither cancelled nor deleted (사용자님 decision 2026-12-01, message
a8dce6ae: both may end it, through the one predicate contracts.status.decision_released), and rewind did not treat
`cancelling` runs as busy.
"""
import runtime_test_home  # noqa: F401  Isolate all runtime subprocesses from the real home.
import importlib.util
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path

from test_agent_exec import load_module
from contracts import status as run_status
from runs import deletion
from tasks import history

PLUGIN = Path(__file__).resolve().parents[2]
RUN_STATUSES = ("accepted", "queued", "starting", "running", "cancelling",
                "completed", "needs-human-decision", "failed", "cancelled")


def load_script(name):
    spec = importlib.util.spec_from_file_location(f"characterized_{name}", PLUGIN / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class StatusJudgmentTests(unittest.TestCase):
    def setUp(self):
        self.runtime = load_module()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.runtime.runtime_paths.resolve(self.root, create=True)

    def run_in(self, status, agent="main-one", **extra):
        prepared = self.runtime.create_run(project_root=self.root, agent_id=agent, actor="human", request=b"x",
                                           session={"role": "main", "maxAttempts": 1})
        path = Path(prepared["statePath"])
        self.runtime.update_json(path, path.parent / ".state.lock", lambda value: value.update(status=status, **extra))
        return path

    def cancel(self, path):
        state = self.runtime.safe_read_json(path)
        try:
            self.runtime.command_cancel(Namespace(project_root=self.root, agent=state["agentId"], run_id=state["runId"]))
        except self.runtime.ContractError as error:
            return error.code
        return self.runtime.safe_read_json(path)["status"]

    def test_cancel_judgment_for_every_run_status(self):
        """Cancel refuses every ended run; an unstarted active run ends cancelled.

        A Main run waiting for a decision that no later message answered yet (each run here is the agent's newest when
        it is cancelled) ends cancelled whether or not the agent is busy (unit P9, K3; it was refused as run_terminal
        before). An answered one is still refused (test_allowed_actions).
        """
        observed = {status: self.cancel(self.run_in(status)) for status in RUN_STATUSES}
        self.assertEqual(observed, {
            "accepted": "cancelled", "queued": "cancelled", "starting": "cancelled", "running": "cancelled",
            "cancelling": "cancelled", "completed": "run_terminal", "needs-human-decision": "cancelled",
            "failed": "run_terminal", "cancelled": "run_terminal"})

    def test_cli_status_vocabulary_is_unchanged(self):
        """The exec host namespace's sets are read by runtime modules (runtime.ACTIVE_STATES, runtime.TERMINAL_STATES)."""
        self.assertEqual(self.runtime.ACTIVE_STATES, {"accepted", "queued", "starting", "running", "cancelling"})
        self.assertEqual(self.runtime.TERMINAL_STATES, {"completed", "needs-human-decision", "failed", "cancelled"})
        self.assertEqual(self.runtime.ACTIVE_STATES, run_status.RUN_ACTIVE)
        self.assertEqual(self.runtime.TERMINAL_STATES, run_status.RUN_TERMINAL)


class DecisionReleaseTests(unittest.TestCase):
    """The one predicate that cancel and deletion share."""

    decision = {"agentId": "work-one", "runId": "run-one", "role": "work", "status": "needs-human-decision",
           "taskBinding": {"workflowId": "flow-one", "taskId": "task-one"}}

    def loop(self, status, **extra):
        return {"status": status, "workflow": {"id": "flow-one", "tasks": [{"id": "task-one"}]}, **extra}

    def test_a_live_loop_holds_its_child_and_every_run_bound_to_its_task(self):
        for loop in (self.loop("active", currentChild={"agentId": "work-one", "runId": "run-one"}),
                     self.loop("needs-human-decision"),
                     {"status": "active", "workflow": {"id": "flow-two", "tasks": [
                         {"id": "task-two", "verificationAgentId": "work-one", "verificationRunId": "run-one"}]}}):
            self.assertTrue(run_status.loop_holds(loop, self.decision), loop)
            self.assertFalse(run_status.decision_released(self.decision, [loop]))
            self.assertFalse(run_status.run_ended(self.decision, [loop]))

    def test_an_ended_or_unrelated_loop_releases_it(self):
        for status in ("completed", "failed", "cancelled", "runtime-error"):
            self.assertTrue(run_status.decision_released(self.decision, [self.loop(status)]), status)
        other = {"status": "active", "workflow": {"id": "flow-two", "tasks": [{"id": "task-one"}]}}
        self.assertTrue(run_status.decision_released(self.decision, [other]))
        self.assertTrue(run_status.run_ended(self.decision, []))

    def test_only_a_dispatched_decision_run_can_be_released(self):
        for status in sorted(run_status.RUN_ACTIVE | run_status.ENDED):
            self.assertFalse(run_status.decision_released({**self.decision, "status": status}, []), status)
        self.assertFalse(run_status.decision_released({**self.decision, "role": "main"}, []))
        self.assertTrue(run_status.decision_released({**self.decision, "role": "verification"}, []))


class TaskHistoryJudgmentTests(unittest.TestCase):
    """delete-task on a task run that no loop holds: which child statuses count as ended."""

    def setUp(self):
        self.runtime = load_module()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.runtime.runtime_paths.resolve(self.root, create=True)
        main = self.runtime.agent_directory(self.root, "main-one", create=True)
        self.runtime.atomic_write_json(main / "session.json", {"role": "main", "sessionId": "shared"})
        self.parent = self.runtime.run_directory(self.root, "main-one", "run-parent", create=True)
        self.runtime.atomic_write_json(self.parent / "state.json", {"role": "main"})
        self.args = self.runtime.parse_args(["delete-task", "--project-root", str(self.root), "--main-agent", "main-one",
                                             "--workflow-id", "flow-one", "--task-id", "task-one", "--actor", "human",
                                             "--authorization-reference", "trash-click"])

    def child(self, status, run="run-one"):
        path = self.runtime.run_directory(self.root, "work-one", run, create=True)
        for stale in path.iterdir():
            stale.unlink()  # A previous status's run with the same identity.
        self.runtime.atomic_write_json(path / "state.json", {
            "agentId": "work-one", "runId": run, "role": "work", "status": status, "parentAgentId": "main-one",
            "parentRunId": "run-parent", "taskBinding": {"workflowId": "flow-one", "taskId": "task-one"}})
        self.runtime.atomic_write_json(self.parent / "children" / (run + ".json"), {"agentId": "work-one", "runId": run})
        return path

    def delete(self):
        try:
            history.delete(self.runtime, self.args)
        except self.runtime.ContractError as error:
            return error.code
        return "deleted"

    def test_deletion_judgment_for_every_child_status(self):
        observed = {}
        for status in ("completed", "failed", "cancelled", "runtime-error", "needs-human-decision", "running"):
            self.child(status)
            observed[status] = self.delete()
        # No loop holds the decision run, so it counts as ended (사용자님 decision 2026-12-01, message a8dce6ae).
        self.assertEqual(observed, {"completed": "deleted", "failed": "deleted", "cancelled": "deleted",
                                    "runtime-error": "deleted", "needs-human-decision": "deleted",
                                    "running": "task_delete_active"})

    def hold(self, status="needs-human-decision"):
        directory = self.runtime.agent_directory(self.root, "work-one", create=True) / "loops" / "loop-one"
        self.runtime.ensure_directory(directory, self.runtime.find_project_anchor(directory))
        self.runtime.atomic_write_json(directory / "state.json", {
            "loopId": "loop-one", "status": status, "parentStatePath": str(self.parent / "state.json"),
            "currentChild": {"role": "work", "agentId": "work-one", "runId": "run-one"},
            "workflow": {"id": "flow-one", "index": 0, "tasks": [{"id": "task-one", "workRunId": "run-one"}]}})
        return directory

    def cancel(self, selected):
        state = self.runtime.safe_read_json(selected / "state.json")
        try:
            self.runtime.command_cancel(Namespace(project_root=self.root, agent=state["agentId"], run_id=state["runId"]))
        except self.runtime.ContractError as error:
            return error.code
        return self.runtime.safe_read_json(selected / "state.json")["status"]

    def test_a_decision_run_no_loop_holds_can_be_cancelled_and_then_deleted(self):
        selected = self.child("needs-human-decision")
        self.assertEqual(self.cancel(selected), "cancelled")
        self.assertTrue(self.runtime.safe_read_json(selected / "state.json")["cancelRequested"])
        self.assertEqual(self.cancel(selected), "run_terminal")
        self.assertEqual(self.delete(), "deleted")
        self.assertFalse(selected.exists())

    def test_a_decision_run_a_live_loop_holds_stays_protected_from_cancel_and_deletion(self):
        selected = self.child("needs-human-decision")
        loop = self.hold()
        self.assertEqual(self.cancel(selected), "run_terminal")
        self.assertEqual(self.delete(), "task_delete_active")
        self.assertEqual(self.runtime.safe_read_json(selected / "state.json")["status"], "needs-human-decision")
        self.runtime.atomic_write_json(loop / "state.json", {**self.runtime.safe_read_json(loop / "state.json"),
                                                             "status": "cancelled"})
        self.assertEqual(self.cancel(selected), "cancelled")

    def test_agent_deletion_shares_the_judgment(self):
        self.child("needs-human-decision")
        self.runtime.atomic_write_json(self.runtime.agent_directory(self.root, "main-one") / "session.json", {
            "role": "main", "sessionId": "shared", "agentId": "main-one", "projectRoot": str(self.root)})
        self.runtime.atomic_write_json(self.parent / "state.json", {
            "role": "main", "agentId": "main-one", "runId": "run-parent", "status": "completed"})
        args = Namespace(project_root=self.root, agent="main-one", actor="human", authorization_reference="sidebar",
                         with_tasks=True, preview=True)
        loop = self.hold()
        with self.assertRaises(self.runtime.ContractError) as raised:
            deletion.bound_tasks(self.runtime, self.root, "main-one")
        self.assertEqual(raised.exception.code, "agent_delete_active")
        self.runtime.atomic_write_json(loop / "state.json", {**self.runtime.safe_read_json(loop / "state.json"),
                                                             "status": "cancelled"})
        self.assertEqual(deletion.bound_tasks(self.runtime, self.root, "main-one"), [("flow-one", "task-one")])
        self.assertEqual(deletion.delete(self.runtime, args), {"kind": "agent-delete-preview", "agentId": "main-one", "tasks": 1})


class RewindJudgmentTests(unittest.TestCase):
    def test_rewind_treats_every_active_run_status_as_busy(self):
        """Fixed by P0: rewind's busy set lacked `cancelling`, so it rewound while a run was still being stopped."""
        rewind, runtime = load_script("rewind"), load_module()
        self.assertLessEqual(set(runtime.ACTIVE_STATES), set(rewind.ACTIVE))


if __name__ == "__main__":
    unittest.main()
