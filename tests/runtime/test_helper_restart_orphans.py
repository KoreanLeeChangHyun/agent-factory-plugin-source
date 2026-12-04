"""helper-ux HP (2026-12-04): restarting a failed task (L17), ending an orphaned question (L4), several loops' status in
one process (L19) and the project snapshot fields the helper screens read (L2, L4, L17).

The loop fixtures are `test_agent_loop.AgentLoopContractTests`' (a fake exec runtime under a temporary project).
"""
from __future__ import annotations

import runtime_test_home  # noqa: F401  Isolate all runtime subprocesses from the real home.

import json
import unittest
from pathlib import Path

import test_agent_loop as loop_tests  # Not its class by name: pytest would collect that class here again.


class HelperRestartAndOrphanTests(unittest.TestCase):
    setUp = loop_tests.AgentLoopContractTests.setUp
    start = loop_tests.AgentLoopContractTests.start
    reconcile = loop_tests.AgentLoopContractTests.reconcile
    close = loop_tests.AgentLoopContractTests.close
    fail_work_receipt = loop_tests.AgentLoopContractTests.fail_work_receipt

    def restart(self, state, reference="chat:main-one:workflow:restart-one", actor="human"):
        args = self.agent_loop.build_parser().parse_args([
            "restart", "--project-root", str(self.root), "--work-agent", "work-agent", "--loop-id", state["loopId"],
            "--actor", actor, "--authorization-reference", reference, "--decision-evidence", "Human selected Restart"])
        return self.agent_loop.restart_loop(args)

    def saved(self, state):
        return self.agent_exec.safe_read_json(Path(state["statePath"]))

    def test_a_failed_task_restarts_once_in_a_new_work_run_keeping_the_failed_one(self):
        started = self.start(["--task-mode", "work"])
        failed_run = started["latestWorkRunId"]
        failed = self.fail_work_receipt(started)
        self.assertEqual(failed["status"], "runtime-error")
        from tasks.loop import commands
        self.assertIsNone(commands.restart_reason(self.saved(started)))
        before = len(self.runtime.dispatches)
        restarted = self.restart(failed)
        self.assertEqual(len(self.runtime.dispatches), before + 1)
        self.assertNotEqual(restarted["latestWorkRunId"], failed_run)
        revision = self.saved(started)["userRevisions"][-1]
        self.assertEqual((revision["kind"], revision["previousRunId"]), ("restart", failed_run))
        self.assertIn(failed_run, Path(self.runtime.dispatches[-1]["request_file"]).read_text())
        # The same click again (a lost acknowledgement) starts nothing; another click is refused while it runs.
        self.restart(failed)
        self.assertEqual(len(self.runtime.dispatches), before + 1)
        with self.assertRaises(self.agent_exec.ContractError) as refused:
            self.restart(failed, reference="chat:main-one:workflow:restart-two")
        self.assertEqual(refused.exception.code, "restart_not_failed")
        self.assertEqual(len(self.runtime.dispatches), before + 1)
        self.assertEqual(self.runtime.runs[("work-agent", failed_run)]["status"], "failed", "The failed run is kept")

    def test_restart_is_refused_for_a_task_that_did_not_fail(self):
        started = self.start(["--task-mode", "work"])
        with self.assertRaises(self.agent_exec.ContractError) as running:
            self.restart(started)
        self.assertEqual(running.exception.code, "restart_not_failed")
        self.runtime.complete_work("work-agent", started["latestWorkRunId"])
        completed = self.reconcile(started)
        with self.assertRaises(self.agent_exec.ContractError) as done:
            self.restart(completed)
        self.assertEqual(done.exception.code, "restart_not_failed")
        from contracts import actions
        from tasks.loop import commands
        verdict = commands.task_actions(self.saved(started), [self.saved(started)])["canRestart"]
        self.assertEqual(verdict, actions.block("restart_not_failed"))

    def test_a_question_whose_child_run_is_gone_can_be_closed_keeping_the_loop_record(self):
        started = self.start(["--task-mode", "work"])
        self.runtime.runs[("work-agent", started["latestWorkRunId"])]["status"] = "needs-human-decision"
        waiting = self.reconcile(started)
        self.assertEqual(waiting["status"], "needs-human-decision")

        def gone(agent_id, run_id):
            raise self.agent_exec.ContractError("file_not_found", "required file was not found")
        self.runtime.status = gone
        closed = self.close(waiting)
        self.assertEqual(closed["status"], "cancelled")
        self.assertEqual(closed["latestWorkRunId"], started["latestWorkRunId"])
        self.assertTrue(Path(started["statePath"]).exists())

        def broken(agent_id, run_id):
            raise self.agent_exec.ContractError("runtime_failure", "exec failed")
        self.runtime.status = broken
        state = self.saved(started)
        state.update(status="needs-human-decision")
        self.agent_exec.atomic_write_json(Path(started["statePath"]), state)
        with self.assertRaises(self.agent_exec.ContractError):
            self.close(started)  # Only a missing record proves the child cannot run; other errors still refuse.

    def test_status_many_returns_each_loops_status_document_and_errors_in_order(self):
        started = self.start(["--task-mode", "work"])
        args = self.agent_loop.build_parser().parse_args([
            "status-many", "--project-root", str(self.root), "--loop", "work-agent/" + started["loopId"],
            "--loop", "work-agent/loop-missing", "--loop", "bad"])
        batch = self.agent_loop.status_many(args)
        single = self.agent_loop.status_loop(self.agent_loop.build_parser().parse_args([
            "status", "--project-root", str(self.root), "--work-agent", "work-agent", "--loop-id", started["loopId"]]))
        self.assertEqual(batch["kind"], "loop-status-batch")
        self.assertEqual([entry["loopId"] for entry in batch["loops"]], [started["loopId"], "loop-missing", ""])
        self.assertEqual(batch["loops"][0]["status"], single)
        self.assertIn("error", batch["loops"][1])
        self.assertEqual(batch["loops"][2]["error"]["code"], "invalid_arguments")

    def test_loop_py_parses_the_new_commands(self):
        from tasks.loop import commands
        parser = self.agent_loop.build_parser()
        self.assertEqual(parser.parse_args(["status-many", "--project-root", ".", "--loop", "a/b"]).loop, ["a/b"])
        restart = parser.parse_args(["restart", "--project-root", ".", "--work-agent", "w", "--loop-id", "l", "--actor", "human",
                                     "--authorization-reference", "r", "--decision-evidence", "e"])
        self.assertEqual((restart.command, commands.COMMAND_HANDLERS["restart"]), ("restart", "restart_loop"))


class ProjectSnapshotHelperFieldsTests(unittest.TestCase):
    """`parent` always present, `orphanQuestions` and `canRestart` in the project snapshot; features and staleness."""

    def setUp(self):
        import tempfile
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "agents"

    def loop(self, agent, loop_id, **fields):
        path = self.root / agent / "loops" / loop_id / "state.json"
        path.parent.mkdir(parents=True)
        state = {"loopId": loop_id, "status": "active", "workflow": {"id": "flow-" + loop_id, "title": "Title " + loop_id,
                 "tasks": [{"id": "task-one"}]}, "execution": {"taskBinding": {"taskId": "task-one"}}, **fields}
        path.write_text(json.dumps(state))
        return path, state

    def test_parent_is_always_present_and_an_orphaned_question_is_listed_with_its_actions(self):
        from screen import project
        main_state = self.root / "main-one" / "runs" / "run-one" / "state.json"
        main_state.parent.mkdir(parents=True)
        main_state.write_text(json.dumps({"conversationId": "conversation-one"}))
        loops = [self.loop("work-a", "loop-bound", parentStatePath=str(main_state)),
                 self.loop("work-b", "loop-orphan", status="needs-human-decision", updatedAt="2026-10-05T12:36:47Z",
                           parentStatePath=str(self.root / "main-gone" / "runs" / "run-gone" / "state.json")),
                 self.loop("work-c", "loop-failed", status="runtime-error",
                           workflow={"id": "flow-c", "title": "C", "tasks": [{"id": "task-one", "workRunId": "run-c"}]})]
        parents = {}
        workflows = [project.workflow(path, state, parents) for path, state in loops]
        self.assertEqual([entry["parent"] is not None for entry in workflows], [True, False, False])
        self.assertTrue(all("parent" in entry for entry in workflows))
        orphans = project.orphan_questions(loops, workflows)
        self.assertEqual(len(orphans), 1)
        orphan = orphans[0]
        self.assertEqual((orphan["loopId"], orphan["workAgentId"], orphan["mainAgentId"], orphan["reason"]),
                         ("loop-orphan", "work-b", "main-gone", "orphan_parent_missing"))
        self.assertEqual(orphan["actions"]["canAnswer"], {"allowed": False, "reason": "orphan_parent_missing"})
        self.assertEqual(orphan["actions"]["canClose"], {"allowed": True})
        from tasks.loop import commands
        verdicts = [commands.task_actions(state, [state])["canRestart"] for _path, state in loops]
        self.assertEqual(verdicts, [{"allowed": False, "reason": "restart_not_failed"}] * 2 + [{"allowed": True}])

    def test_a_snapshot_without_this_plugins_features_is_stale(self):
        from contracts import screen as contract
        from screen import store
        document = {"kind": "project", "schemaVersion": contract.SCHEMA_VERSIONS["project"], "freshUntil": None}
        self.assertTrue(store.stale(document))
        self.assertEqual(contract.missing_features(document), list(contract.FEATURES["project"]))
        document["features"] = list(contract.FEATURES["project"])
        self.assertFalse(store.stale(document))
        self.assertEqual(contract.missing_features({"kind": "agent"}), [])
        self.assertIn("features must be a list of names", contract.validate({**document, "features": "x"}))


class PerformerLanguageTests(unittest.TestCase):
    """L13: a performer's prompt names the Human's language from the brief's quoted words."""

    def test_language_comes_from_the_title_and_goal_quote(self):
        from execution import prompts
        korean = "Title: 보조자 화면\n\n## Goal\n> 전부 진행하세요. 단, 병렬로.\n\n## Scope\nEnglish scope text only here."
        self.assertEqual(prompts.human_language(korean), "Korean")
        self.assertIn("writes Korean", prompts.language_obligation("work", korean.encode(), Path("/missing")))
        self.assertEqual(prompts.human_language("Title: 修正\n## Goal\n> バグを直して"), "Japanese")
        english = prompts.language_obligation("verification", b"Title: Fix\n## Goal\n> fix it", Path("/missing"))
        self.assertIn("language of the Human's words quoted in the request", english)
        self.assertEqual(prompts.language_obligation("main", korean.encode(), Path("/missing")), "")


if __name__ == "__main__":
    unittest.main()
