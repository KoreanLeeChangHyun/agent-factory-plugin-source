"""Single chat 2026-12-08 (Human answer "1" to the retry question): a failed helper whose task Main gave to another
helper is shown as handed over. `loop.py start --retry-of WORK_AGENT/LOOP_ID` records the link on the new loop
(`retryOf`), only for the same Main's loop that ended in failure; the project snapshot gives the failed workflow its
`retriedBy`. Nothing is inferred from titles or names.

The loop fixtures are `test_agent_loop.AgentLoopContractTests`' (a fake exec runtime under a temporary project).
"""
from __future__ import annotations

import runtime_test_home  # noqa: F401  Isolate all runtime subprocesses from the real home.

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import test_agent_loop as loop_tests  # Not its class by name: pytest would collect that class here again.

MAIN = {"agentId": "main-one", "runId": "run-one"}


class RetryOriginTests(unittest.TestCase):
    setUp = loop_tests.AgentLoopContractTests.setUp
    start = loop_tests.AgentLoopContractTests.start
    reconcile = loop_tests.AgentLoopContractTests.reconcile
    fail_work_receipt = loop_tests.AgentLoopContractTests.fail_work_receipt

    def saved(self, state):
        return self.agent_exec.safe_read_json(Path(state["statePath"]))

    def started_by(self, state, agent_id):
        """Record the loop as started by `agent_id`'s Main run, as `loop.py start` does under AGENT_FACTORY_PARENT_STATE."""
        saved = self.saved(state)
        saved["parentStatePath"] = str(self.root / ".agent-factory" / "agents" / agent_id / "runs" / "run-one" / "state.json")
        self.agent_exec.atomic_write_json(Path(state["statePath"]), saved)

    def failed_loop(self):
        started = self.start(["--task-mode", "work"])
        failed = self.fail_work_receipt(started)
        self.assertEqual(failed["status"], "runtime-error")
        self.started_by(started, "main-one")
        return started

    def origin(self, value, parent=MAIN):
        return self.agent_loop.retry_origin(self.root, value, parent)

    def refused(self, value, parent=MAIN):
        with self.assertRaises(self.agent_exec.ContractError) as raised:
            self.origin(value, parent)
        return raised.exception

    def test_a_retry_names_the_same_mains_failed_loop(self):
        failed = self.failed_loop()
        self.assertEqual(self.origin("work-agent/" + failed["loopId"]), {"workAgentId": "work-agent", "loopId": failed["loopId"]})
        self.assertIsNone(self.origin(None))

    def test_a_retry_of_anything_else_is_refused(self):
        failed = self.failed_loop()
        value = "work-agent/" + failed["loopId"]
        for case, problem in (("no-slash", "bad"), ("missing", "work-agent/loop-0000000000000000"),
                              ("other-main", (value, {"agentId": "main-two", "runId": "run-one"})), ("no-main", (value, None))):
            with self.subTest(case=case):
                args = problem if isinstance(problem, tuple) else (problem, MAIN)
                self.assertEqual(self.refused(*args).code, "retry_origin_invalid")
        running = self.start(["--task-mode", "work"])
        self.started_by(running, "main-one")
        self.assertEqual(self.refused("work-agent/" + running["loopId"]).code, "retry_origin_invalid")

    def test_start_records_the_link_and_status_shows_it(self):
        failed = self.failed_loop()
        real = self.agent_loop.retry_origin
        # The fixture starts loops without a Main run; the link is checked as if this one came from main-one.
        with mock.patch.object(self.agent_loop, "retry_origin", side_effect=lambda root, value, _parent: real(root, value, MAIN)):
            retry = self.start(["--task-mode", "work", "--retry-of", "work-agent/" + failed["loopId"]])
        link = {"workAgentId": "work-agent", "loopId": failed["loopId"]}
        self.assertEqual(self.saved(retry)["retryOf"], link)
        self.assertEqual(retry["retryOf"], link)
        self.assertNotIn("retryOf", self.saved(failed), "The failed loop's own record is not changed")
        self.assertNotIn("retryOf", self.reconcile(failed), "A loop started without the flag shows no link")

    def test_a_start_without_a_main_run_cannot_name_a_retry(self):
        failed = self.failed_loop()
        with self.assertRaises(self.agent_exec.ContractError) as raised:
            self.start(["--task-mode", "work", "--retry-of", "work-agent/" + failed["loopId"]])
        self.assertEqual(raised.exception.code, "retry_origin_invalid")


class ProjectSnapshotRetryTests(unittest.TestCase):
    """`retryOf` on the loop that took over, `retriedBy` on the failed one, oldest first; nothing without a record."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "agents"

    def loop(self, agent, loop_id, **fields):
        path = self.root / agent / "loops" / loop_id / "state.json"
        path.parent.mkdir(parents=True)
        state = {"loopId": loop_id, "status": "completed", "workflow": {"id": "flow-" + loop_id, "title": "Same title",
                 "tasks": [{"id": "task-one"}]}, "execution": {"taskBinding": {"taskId": "task-one"}}, **fields}
        path.write_text(json.dumps(state))
        return path, state

    def test_the_failed_workflow_lists_the_loops_that_took_it_over(self):
        from screen import project
        origin = {"workAgentId": "work-a", "loopId": "loop-failed"}
        loops = [self.loop("work-a", "loop-failed", status="runtime-error", createdAt="2026-12-08T14:01:00Z"),
                 self.loop("work-c", "loop-second", createdAt="2026-12-08T15:00:00Z", retryOf=origin),
                 self.loop("work-b", "loop-first", createdAt="2026-12-08T14:16:00Z", retryOf=origin),
                 # The same title without a recorded link is not a retry.
                 self.loop("work-d", "loop-same-title", status="runtime-error", createdAt="2026-12-08T14:30:00Z"),
                 self.loop("work-e", "loop-dangling", retryOf={"workAgentId": "work-x", "loopId": "loop-gone"})]
        workflows = [project.workflow(path, state, {}) for path, state in loops]
        project.link_retries(workflows)
        by_loop = {entry["loopId"]: entry for entry in workflows}
        self.assertEqual(by_loop["loop-failed"]["retriedBy"], [{"workAgentId": "work-b", "loopId": "loop-first"},
                                                               {"workAgentId": "work-c", "loopId": "loop-second"}])
        self.assertEqual(by_loop["loop-first"]["retryOf"], origin)
        self.assertNotIn("retryOf", by_loop["loop-failed"])
        for loop_id in ("loop-first", "loop-second", "loop-same-title", "loop-dangling"):
            self.assertNotIn("retriedBy", by_loop[loop_id])

    def test_the_cli_accepts_the_flag(self):
        _exec, agent_loop = loop_tests.load_modules()
        args = agent_loop.build_parser().parse_args(["start", "--project-root", ".", "--request-file", "r.md", "--work-agent", "w",
                                                     "--retry-of", "w/loop-one"])
        self.assertEqual(args.retry_of, "w/loop-one")


if __name__ == "__main__":
    unittest.main()
