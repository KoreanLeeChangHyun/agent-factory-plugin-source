"""Helper numbers and children from the records (refactoring unit P12, K7; the extension's helper-numbers E7 cases).

The extension numbered helpers in its own memory (`modules/chat/helper-numbers.ts`) and found children by reading the
Main's shell commands. `tasks.helpers` answers both from the loop and run records; these cases are the extension's
`helper-numbers.test.mjs` cases with the same inputs and expected numbers.
"""
from __future__ import annotations

import runtime_test_home  # noqa: F401  Isolate all runtime writes from the real home.

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import background as background_cli
from storage import paths as runtime_paths
from storage.files import atomic_write_json
from tasks import helpers


def at(minute):
    return datetime(2026, 11, 10, 19, minute, tzinfo=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def workflow_calls(workflows):
    return [call for flow in workflows for call in helpers.loop_calls(
        flow.get("parentAgentId"), flow.get("dispatchedAt") or flow.get("createdAt"), flow)]


class NumberTests(unittest.TestCase):
    def test_each_owner_numbers_its_helpers_by_first_dispatch_and_a_reused_helper_keeps_its_number(self):
        numbers = helpers.numbers([
            {"owner": "main-a04", "helper": "explore-b", "at": at(5)},
            {"owner": "main-a04", "helper": "work-a", "at": at(1)},
            {"owner": "main-a04", "helper": "work-a", "at": at(9)},
            {"owner": "main-a02", "helper": "work-c", "at": at(3)},
            {"owner": "main-a04", "helper": "scribe-d"},
        ])
        self.assertEqual(numbers, {"main-a04": {"work-a": 1, "explore-b": 2, "scribe-d": 3}, "main-a02": {"work-c": 1}})

    def test_equal_dispatch_times_break_ties_by_helper_id(self):
        self.assertEqual(helpers.numbers([{"owner": "o", "helper": "z", "at": at(1)}, {"owner": "o", "helper": "a", "at": at(1)}]),
                         {"o": {"a": 1, "z": 2}})

    def test_the_work_helper_comes_before_its_verifier_and_an_owner_is_never_its_own_helper(self):
        workflows = [
            {"loopId": "loop-2", "parentAgentId": "main-a04", "workAgentId": "explore-b", "dispatchedAt": at(5),
             "workflow": {"tasks": [{"id": "t"}]}},
            {"loopId": "loop-1", "parentAgentId": "main-a04", "workAgentId": "work-a", "verificationAgentId": "verify-v",
             "createdAt": at(1), "workflow": {"tasks": [{"id": "t", "workAgentId": "work-a"}]}},
            {"loopId": "loop-3", "parentAgentId": "main-a04", "workAgentId": "main-a04", "createdAt": at(7)},
        ]
        self.assertEqual(helpers.numbers(workflow_calls(workflows)), {"main-a04": {"work-a": 1, "verify-v": 2, "explore-b": 3}})

    def test_a_loop_without_a_recorded_owner_names_no_helper(self):
        self.assertEqual(helpers.numbers(workflow_calls([{"loopId": "l", "workAgentId": "w", "workflow": {"tasks": []}}])), {})


class RecordTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.binding = runtime_paths.resolve(self.root, create=True)
        self.agents = Path(self.binding["agentsRoot"])

    def run_state(self, agent, run_id, **fields):
        path = self.agents / agent / "runs" / run_id / "state.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(path, {"agentId": agent, "runId": run_id, "status": "completed", **fields})
        return path

    def loop(self, agent, loop_id, parent_agent, parent_run, created, **fields):
        path = self.agents / agent / "loops" / loop_id / "state.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(path, {"loopId": loop_id, "status": "completed", "workAgentId": agent, "createdAt": created,
                                 "parentStatePath": str(self.agents / parent_agent / "runs" / parent_run / "state.json"),
                                 **fields})

    def test_children_and_numbers_come_from_the_run_and_loop_records_without_any_shell_command(self):
        self.run_state("main-a04", "run-0001", role="main")
        self.run_state("work-a", "run-0002", parentAgentId="main-a04", parentRunId="run-0001", taskMode="work", role="work")
        self.run_state("work-a", "run-0005", parentAgentId="main-a04", parentRunId="run-0001", taskMode="work", role="work",
                       status="running")
        self.run_state("explore-b", "run-0003", parentAgentId="main-a04", parentRunId="run-0001", taskMode="explore")
        self.run_state("other", "run-0004", parentAgentId="main-z99", parentRunId="run-0009")
        self.loop("work-a", "loop-1", "main-a04", "run-0001", at(1), verificationAgentId="verify-v")
        self.loop("explore-b", "loop-2", "main-a04", "run-0001", at(5))
        self.assertEqual(helpers.project_numbers(self.agents), {"main-a04": {"work-a": 1, "verify-v": 2, "explore-b": 3}})
        children = helpers.children(self.agents, "main-a04")
        self.assertEqual([(child["agentId"], child["runId"], child["status"], child["number"]) for child in children],
                         [("explore-b", "run-0003", "completed", 3), ("work-a", "run-0005", "running", 1)])
        emitted = []
        with mock.patch.object(background_cli, "emit", emitted.append):
            code = background_cli.main(["helpers", "--project-root", str(self.root), "--agent", "main-a04"])
        document = emitted[0]
        self.assertEqual((code, document["kind"], document["numbers"]["main-a04"]["explore-b"], len(document["children"])),
                         (0, "background-helpers", 3, 2))


if __name__ == "__main__":
    unittest.main()
