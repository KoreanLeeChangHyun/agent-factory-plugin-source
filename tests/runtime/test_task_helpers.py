"""Helper numbers and children from the records (refactoring unit P12, K7; the extension's helper-numbers E7 cases).

The extension numbered helpers in its own memory (`modules/chat/helper-numbers.ts`) and found children by reading the
Main's shell commands. `tasks.helpers` answers both from the loop and run records; these cases are the extension's
`helper-numbers.test.mjs` cases with the same inputs and expected numbers.
"""
from __future__ import annotations

import runtime_test_home  # noqa: F401  Isolate all runtime writes from the real home.

import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import background as background_cli
from storage import paths as runtime_paths
from conductor import reports
from storage.files import atomic_write_json
from tasks import helpers
from tasks.loop import maintenance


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


class IndexTests(RecordTests):
    """`<runtimeRoot>/.helpers-index.json` (performance N): only changed records are read again, and every added,
    changed or removed record shows in the very next answer."""

    def setUp(self):
        super().setUp()
        # Records written by the test are as new as the read; treat them as settled so the index keeps them.
        racy = mock.patch.object(helpers, "RACY_NS", 0)
        racy.start()
        self.addCleanup(racy.stop)
        self.index_path = self.agents.parent / helpers.INDEX_FILE

    def reads(self, owner="main-a04"):
        """The view and the records it read from their files."""
        read = []
        original = helpers.safe_read_json

        def counted(path):
            read.append(str(Path(path).relative_to(self.agents)))
            return original(path)

        with mock.patch.object(helpers, "safe_read_json", counted):
            return helpers.view(self.agents, owner), read

    def summary(self, view):
        return view["numbers"], [(child["agentId"], child["runId"], child["status"], child["number"])
                                 for child in view["children"]]

    def test_unchanged_records_come_from_the_index_and_every_change_shows_in_the_next_answer(self):
        self.run_state("work-a", "run-0002", parentAgentId="main-a04", parentRunId="run-0001")
        self.loop("work-a", "loop-1", "main-a04", "run-0001", at(1))
        first, read = self.reads()
        self.assertEqual(sorted(read), ["work-a/loops/loop-1/state.json", "work-a/runs/run-0002/state.json"])
        self.assertTrue(self.index_path.is_file())
        self.assertEqual(self.reads(), (first, []))

        # Added: a run and a loop.
        self.run_state("explore-b", "run-0003", parentAgentId="main-a04", parentRunId="run-0001", status="running")
        self.loop("explore-b", "loop-2", "main-a04", "run-0001", at(5))
        added, read = self.reads()
        self.assertEqual(sorted(read), ["explore-b/loops/loop-2/state.json", "explore-b/runs/run-0003/state.json"])
        self.assertEqual(self.summary(added), ({"main-a04": {"work-a": 1, "explore-b": 2}},
                                               [("explore-b", "run-0003", "running", 2), ("work-a", "run-0002", "completed", 1)]))

        # Changed: the run finished; the loop now dates before the other.
        self.run_state("explore-b", "run-0003", parentAgentId="main-a04", parentRunId="run-0001", status="completed")
        self.loop("explore-b", "loop-2", "main-a04", "run-0001", at(0))
        changed, read = self.reads()
        self.assertEqual(sorted(read), ["explore-b/loops/loop-2/state.json", "explore-b/runs/run-0003/state.json"])
        self.assertEqual(self.summary(changed), ({"main-a04": {"explore-b": 1, "work-a": 2}},
                                                 [("explore-b", "run-0003", "completed", 1), ("work-a", "run-0002", "completed", 2)]))

        # Removed: the loop and the run disappear, and the index forgets them.
        (self.agents / "explore-b" / "loops" / "loop-2" / "state.json").unlink()
        (self.agents / "explore-b" / "runs" / "run-0003" / "state.json").unlink()
        removed, read = self.reads()
        self.assertEqual((read, self.summary(removed)), ([], ({"main-a04": {"work-a": 1}}, [("work-a", "run-0002", "completed", 1)])))
        self.assertEqual(sorted(json.loads(self.index_path.read_text())["entries"]),
                         ["loop/work-a/loop-1", "run/work-a/run-0002"])

    def test_the_answer_equals_a_full_read_and_a_read_without_owner_keeps_the_run_entries(self):
        self.run_state("work-a", "run-0002", parentAgentId="main-a04", parentRunId="run-0001")
        self.run_state("other", "run-0004", parentAgentId="main-z99", parentRunId="run-0009")
        self.run_state("plain", "run-0005")
        self.loop("work-a", "loop-1", "main-a04", "run-0001", at(1), verificationAgentId="verify-v")
        with mock.patch.object(helpers.RecordIndex, "save"):
            full = helpers.view(self.agents, "main-a04")  # Never saved: every record read from its file.
        self.assertEqual(self.reads()[0], full)
        self.assertEqual(helpers.view(self.agents), {"numbers": full["numbers"]})
        self.assertEqual(self.reads(), (full, []))

    def test_a_record_changed_just_before_the_read_is_read_again_next_time(self):
        self.run_state("work-a", "run-0002", parentAgentId="main-a04", parentRunId="run-0001")
        with mock.patch.object(helpers, "RACY_NS", 10 ** 15):
            self.reads()
        self.assertEqual(self.reads()[1], ["work-a/runs/run-0002/state.json"])

    def test_a_damaged_or_foreign_index_is_rebuilt_and_a_changed_relocation_record_drops_it(self):
        self.run_state("work-a", "run-0002", parentAgentId="main-a04", parentRunId="run-0001")
        expected, _read = self.reads()
        for content in ("{", json.dumps({"schemaVersion": 99, "entries": {}})):
            self.index_path.write_text(content)
            self.assertEqual(self.reads(), (expected, ["work-a/runs/run-0002/state.json"]))
            self.assertEqual(self.reads(), (expected, []))
        relocation = self.agents.parent / "relocation.json"
        relocation.write_text("{}")
        try:
            self.assertEqual(helpers.RecordIndex(self.agents).known, {})
        finally:
            relocation.unlink()

    def test_linked_folders_and_files_are_skipped_as_the_reader_refused_them(self):
        self.run_state("work-a", "run-0002", parentAgentId="main-a04", parentRunId="run-0001")
        os.symlink(self.agents / "work-a", self.agents / "linked-agent")
        os.symlink(self.agents / "work-a" / "runs" / "run-0002", self.agents / "work-a" / "runs" / "run-0003")
        target = self.run_state("explore-b", "run-0009", parentAgentId="main-a04", parentRunId="run-0001")
        (self.agents / "explore-b" / "runs" / "run-0010").mkdir()
        os.symlink(target, self.agents / "explore-b" / "runs" / "run-0010" / "state.json")
        hidden = self.run_state(".hidden", "run-0001", parentAgentId="main-a04", parentRunId="run-0001")
        found = [(agent, run) for agent, run, _path, _info in maintenance.record_files(self.agents, "runs")]
        self.assertEqual(found, [(".hidden", "run-0001"), ("explore-b", "run-0009"), ("work-a", "run-0002")])
        self.assertTrue(hidden.is_file())
        self.assertEqual([child["agentId"] for child in self.reads()[0]["children"]], [".hidden", "explore-b", "work-a"])

    def test_the_helpers_document_keeps_the_background_schema_version(self):
        self.assertEqual(helpers.SCHEMA_VERSION, reports.SCHEMA_VERSION)


if __name__ == "__main__":
    unittest.main()
