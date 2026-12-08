"""The run and session projections of unit 30 lane 2 (runtime/screen/runs.py, `screen.py runs` and `find-runs`).

The extension read an agent's `session.json` and its runs' state, request, result and record files itself
(`agent-client.ts`); these tests pin what the plugin now prints instead, with the rules those reads applied.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import runtime_test_home  # noqa: F401  Isolate all runtime writes from the real home.
from screen import project, runs, store
from storage import paths as runtime_paths
from storage import screen_changes
from storage.errors import ContractError
from storage.files import atomic_write, atomic_write_json

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


class RunProjectionTests(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="af-screen-runs-")
        self.addCleanup(directory.cleanup)
        self.project = Path(directory.name) / "project"
        self.project.mkdir()
        binding = runtime_paths.resolve(self.project, create=True)
        self.agents = Path(binding["agentsRoot"])
        self.location = store.locate(self.project)

    def add_run(self, agent_id, run_id, *, request=None, result=None, receipt=None, **state):
        directory = self.agents / agent_id / "runs" / run_id
        directory.mkdir(parents=True, exist_ok=True)
        atomic_write_json(directory / "state.json", {"agentId": agent_id, "runId": run_id, **state})
        if request is not None:
            atomic_write(directory / "request.md", request.encode())
        if result is not None:
            atomic_write(directory / "result.md", result.encode())
        if receipt is not None:
            atomic_write_json(directory / "receipt.json", receipt)
        return directory

    def session(self, agent_id, **fields):
        (self.agents / agent_id).mkdir(parents=True, exist_ok=True)
        atomic_write_json(self.agents / agent_id / "session.json", {"agentId": agent_id, **fields})

    def loop(self, agent_id, loop_id, **state):
        path = self.agents / agent_id / "loops" / loop_id / "state.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(path, {"loopId": loop_id, **state})
        return path

    def test_a_run_shows_its_fields_model_settings_and_dispatch_binding_only(self):
        self.add_run("worker", "run-1", role="work", status="running", conversationId="conv", sessionId="thread",
                     executionOptions={"model": "m", "reasoningEffort": "high", "guidance": "long text"},
                     dispatchTuple={"taskBinding": {"taskId": "t"}, "other": 1}, workerPid=7,
                     contextUsage={"usedTokens": 5, "contextWindowTokens": 10})
        answer = runs.runs(self.project, runs_asked=["worker/run-1", "worker/run-2"])
        first, second = answer["runs"]
        self.assertEqual(first["run"]["executionOptions"], {"model": "m", "reasoningEffort": "high"})
        self.assertEqual(first["run"]["dispatchTuple"], {"taskBinding": {"taskId": "t"}})
        self.assertEqual(first["run"]["conversationId"], "conv")
        self.assertEqual(first["run"]["contextUsage"]["usedTokens"], 5)
        self.assertNotIn("workerPid", first["run"])
        self.assertEqual(second, {"agentId": "worker", "runId": "run-2", "found": False,
                                  "resultFile": str(self.agents / "worker" / "runs" / "run-2" / "result.md")})

    def test_a_state_naming_another_run_gets_no_card_or_task_loop(self):
        self.add_run("worker", "run-1", status="completed")
        atomic_write_json(self.agents / "worker" / "runs" / "run-1" / "state.json",
                          {"agentId": "worker", "runId": "other", "status": "completed", "error": {"message": "x"}})
        entry = runs.runs(self.project, runs_asked=["worker/run-1"], with_card=True, loop=True)["runs"][0]
        # The extension checks the names where it relies on them; the plugin attaches no other run's evidence.
        self.assertEqual((entry["found"], entry["run"]["runId"]), (True, "other"))
        self.assertNotIn("card", entry)
        self.assertIsNone(entry["loop"])

    def test_the_card_binds_the_receipt_to_the_exact_request_and_reads_the_report_beginning(self):
        result_path = self.agents / "worker" / "runs" / "run-1" / "result.md"
        self.add_run("worker", "run-1", role="work", status="completed", requestHash="hash", resultPath=str(result_path),
                     result="# Done\n\nThe change landed.\n", error={"message": "late warning"},
                     receipt={"runId": "run-1", "requestHash": "hash", "outcome": "completed", "changedPaths": ["a.py"],
                              "tests": {"run": True, "reason": "unit"}})
        card = runs.runs(self.project, runs_asked=["worker/run-1"], with_card=True)["runs"][0]["card"]
        self.assertEqual(card["receipt"], {"outcome": "completed", "checksRun": True, "checks": "unit", "changedPaths": ["a.py"]})
        self.assertEqual(card["error"], "late warning")
        self.assertEqual(card["result"]["availability"], "recorded")
        self.assertIn("The change landed.", card["result"]["lead"])
        # Another request's receipt is not this run's.
        self.add_run("worker", "run-2", role="work", status="completed", requestHash="other",
                     receipt={"runId": "run-2", "requestHash": "hash", "outcome": "completed"})
        self.assertNotIn("receipt", runs.runs(self.project, runs_asked=["worker/run-2"], with_card=True)["runs"][0]["card"])

    def test_documents_files_and_a_result_outside_its_run(self):
        own = self.agents / "worker" / "runs" / "run-1" / "result.md"
        self.add_run("worker", "run-1", status="completed", resultPath=str(own), request="Do it", result="Report")
        self.add_run("worker", "run-2", status="failed", resultPath=str(own))
        answer = runs.runs(self.project, runs_asked=["worker/run-1", "worker/run-2"], request=True, result=True, with_files=True)
        first, second = answer["runs"]
        self.assertEqual(first["request"], {"availability": "recorded", "text": "Do it"})
        self.assertEqual(first["result"], {"availability": "recorded", "text": "Report", "path": str(own)})
        self.assertEqual([item["name"] for item in first["files"]], ["request.md", "state.json", "result.md"])
        # A document is the run folder's own; the extension compares the path the runtime named with `path`.
        self.assertEqual(second["result"], {"availability": "missing", "path": str(own.parents[1] / "run-2" / "result.md")})
        self.assertEqual(second["request"], {"availability": "missing"})
        # The card reads only a report the state names as its own.
        card = runs.runs(self.project, runs_asked=["worker/run-2"], with_card=True)["runs"][0]["card"]
        self.assertEqual(card["result"], {"availability": "error"})
        # A linked run folder is not read through.
        os.symlink(own.parent, self.agents / "worker" / "runs" / "run-3")
        linked = runs.runs(self.project, runs_asked=["worker/run-3"], result=True)["runs"][0]
        self.assertEqual(linked["result"]["availability"], "error")
        # Nor are its record files listed: a linked folder is refused, as the extension refused it (`teamRunDocument`).
        with self.assertRaises(ContractError) as refused:
            runs.runs(self.project, runs_asked=["worker/run-3"], with_files=True)
        self.assertEqual(refused.exception.code, "run_record_invalid")

    def test_latest_is_the_newest_run_with_a_status(self):
        self.add_run("worker", "run-20261201T000000Z-a", status="completed")
        self.add_run("worker", "run-20261202T000000Z-b", status="running")
        self.add_run("worker", "run-20261203T000000Z-c", status="")
        latest = runs.runs(self.project, latest=["worker", "nobody"])["latest"]
        self.assertEqual(latest["worker"]["runId"], "run-20261202T000000Z-b")
        self.assertEqual(latest["nobody"], {"found": False})

    def test_a_session_shows_its_worktree_and_the_compaction_of_its_current_provider_session(self):
        self.session("main", role="main", sessionId="thread-2", conversationId="conv", updatedAt="2026-12-01T00:00:00Z",
                     worktree={"phase": "active", "path": "/tree", "branch": "b"},
                     lastCompaction={"sessionId": "thread-2", "compactedAt": "2026-12-01T01:00:00Z",
                                     "after": {"usedTokens": 100, "contextWindowTokens": 1000}})
        self.session("old", role="main", sessionId="thread-3",
                     lastCompaction={"sessionId": "thread-1", "compactedAt": "2026-12-01T01:00:00Z", "after": {"usedTokens": 1}})
        sessions = runs.runs(self.project, sessions=["main", "old", "gone"])["sessions"]
        main = sessions["main"]["session"]
        self.assertEqual(main["worktree"], {"phase": "active", "path": "/tree"})
        self.assertEqual(main["compactedContext"], {"compactedAt": "2026-12-01T01:00:00Z", "usedTokens": 100, "contextWindowTokens": 1000})
        self.assertEqual((main["agentId"], main["role"], main["conversationId"]), ("main", "main", "conv"))
        self.assertNotIn("compactedContext", sessions["old"]["session"])
        self.assertEqual(sessions["gone"], {"found": False})

    def test_revisions_are_read_after_the_pending_marks_are_published(self):
        self.add_run("worker", "run-1", status="running")
        first = runs.runs(self.project, latest=["worker"])["revisions"]["worker"]
        self.assertIsInstance(first, int)
        self.assertEqual(runs.runs(self.project, latest=["worker"])["revisions"]["worker"], first)
        screen_changes.mark(self.location.runtime_root, screen_changes.agent_mark("worker"))
        self.assertGreater(runs.runs(self.project, latest=["worker"])["revisions"]["worker"], first)
        self.assertFalse((self.location.screen_root / ".changes" / "agent.worker").exists())

    def test_a_request_finds_its_task_loop_and_falls_back_to_a_loop_of_the_same_main(self):
        binding = {"workflowId": "flow", "taskId": "task"}
        parent = str(self.agents / "main" / "runs" / "original" / "state.json")
        self.loop("worker", "loop-1", workflow={"id": "flow", "tasks": [{"id": "task"}]}, parentStatePath=parent,
                  dispatchHistory=[{"runId": "run-1"}], steering=[{"taskId": "task", "message": "more"}], other=1)
        self.add_run("worker", "run-1", taskBinding=binding)
        self.add_run("verifier", "run-2", taskBinding=binding, parentAgentId="main")
        self.add_run("stranger", "run-3", taskBinding=binding, parentAgentId="someone-else")
        found = runs.runs(self.project, runs_asked=["worker/run-1", "verifier/run-2", "stranger/run-3"], loop=True)["runs"]
        self.assertEqual(found[0]["loop"], {"workAgentId": "worker", "loopId": "loop-1", "dispatchHistory": [{"runId": "run-1"}],
                                            "steering": [{"taskId": "task", "message": "more"}]})
        self.assertEqual(found[1]["loop"]["loopId"], "loop-1")
        self.assertIsNone(found[2]["loop"])

    def test_find_runs_finds_message_references_and_engine_reports_in_one_chats_sessions(self):
        self.session("main", role="main", updatedAt="2026-12-02T00:00:00Z")
        self.session("main-c1", role="main", updatedAt="2026-12-01T00:00:00Z")
        self.session("other", role="main")
        self.add_run("main", "run-20261201T000000Z-a", request="Hello\n[Message reference: m1; receivedAt: x]")
        report = "[Engine workflow result — not a new Human request]\n" + json.dumps({"parentRunId": "run-20261201T000000Z-a"})
        self.add_run("main-c1", "run-20261201T010000Z-b", request=report)
        self.add_run("other", "run-20261201T020000Z-c", request="[Message reference: m2; receivedAt: x]")
        found = runs.find_runs(self.project, agents=["main", "main-c1"], messages=["m1", "m2"],
                               report_parents=["run-20261201T000000Z-a"])
        self.assertEqual(found["messages"], {"m1": {"agentId": "main", "runId": "run-20261201T000000Z-a"}})
        self.assertEqual(found["reports"], {"run-20261201T000000Z-a": {"agentId": "main-c1", "runId": "run-20261201T010000Z-b"}})
        everywhere = runs.find_runs(self.project, agents=["main", "main-c1", "other"], messages=["m2"])
        self.assertEqual(everywhere["messages"]["m2"]["agentId"], "other")
        # An unreadable record is no proof that a message was never accepted.
        (self.agents / "other" / "runs" / "run-20261201T020000Z-c" / "request.md").unlink()
        with self.assertRaises(ContractError):
            runs.find_runs(self.project, agents=["other"], messages=["m3"])
        self.assertEqual(runs.find_runs(self.project, agents=["other"], report_parents=["run-x"])["reports"], {})

    def test_find_runs_from_the_request_index_gives_what_reading_every_request_gives(self):
        """Performance D1: `find_runs` (request facts kept in `.request-index.json`) and the full read of the requests
        (`_find_runs_read`, the earlier implementation) find the same runs, also after records change."""
        report = "[Engine workflow result — not a new Human request]\n" + json.dumps({"parentRunId": "run-20261201T000000Z-a"})

        def both(agents, messages=(), parents=()):
            indexed = runs.find_runs(self.project, agents=agents, messages=messages, report_parents=parents)
            again = runs.find_runs(self.project, agents=agents, messages=messages, report_parents=parents)
            full = runs._find_runs_read(self.location, list(agents), list(messages), set(parents))
            self.assertEqual(indexed, again)
            self.assertEqual(indexed, full)
            return indexed

        with mock.patch.object(store, "RACY_NS", 0):
            self.session("main", role="main")
            self.session("main-c1", role="main")
            self.add_run("main", "run-20261201T000000Z-a", request="Hello\n[Message reference: m1; receivedAt: x]\n"
                                                              "[Message reference: m4; receivedAt: y]")
            self.add_run("main-c1", "run-20261201T010000Z-b", request=report)
            self.add_run("main-c1", "run-20261201T020000Z-c", request="[Message reference: m2; receivedAt: x]")
            agents = ["main", "main-c1"]
            self.assertEqual(sorted(both(agents, ["m1", "m2", "m4", "missing"])["messages"]), ["m1", "m2", "m4"])
            self.assertEqual(both(agents, [], ["run-20261201T000000Z-a"])["reports"]["run-20261201T000000Z-a"]["runId"],
                             "run-20261201T010000Z-b")
            self.assertTrue((self.location.screen_root / runs.REQUEST_INDEX).is_file())
            # A changed request, a new run and a reference form the index does not keep.
            self.add_run("main-c1", "run-20261201T020000Z-c", request="[Message reference: m3; receivedAt: x]")
            self.add_run("main", "run-20261201T030000Z-d", request="[Message reference: m2; receivedAt: z]")
            self.assertEqual(both(agents, ["m2", "m3"])["messages"],
                             {"m2": {"agentId": "main", "runId": "run-20261201T030000Z-d"},
                              "m3": {"agentId": "main-c1", "runId": "run-20261201T020000Z-c"}})
            self.add_run("main", "run-20261201T040000Z-e", request="[Message reference: odd ref; receivedAt: z]")
            self.assertEqual(both(agents, ["odd ref"])["messages"]["odd ref"]["runId"], "run-20261201T040000Z-e")
            # An unreadable record still stops a message search, as the full read does.
            (self.agents / "main" / "runs" / "run-20261201T000000Z-a" / "request.md").unlink()
            with self.assertRaises(ContractError):
                runs.find_runs(self.project, agents=["main"], messages=["m9"])
            with self.assertRaises(ContractError):
                runs._find_runs_read(self.location, ["main"], ["m9"], set())

    def test_loop_state_paths_and_the_project_workflow_settings(self):
        path = self.loop("worker", "loop-1", workflow={"id": "flow", "tasks": [{"id": "a"}, {"id": "b"}]},
                         execution={"agentModels": {"work": {"model": "m", "reasoningEffort": "low"}, "verification": {}},
                                    "agentPermissions": {"work": {"humanApprovalPolicy": "bypass"}},
                                    "workProfile": "work", "executionPolicy": {"approvalPolicy": "never"}, "secret": "x"})
        loops = runs.runs(self.project, loop_states=["worker/loop-1", "worker/loop-2"])["loops"]
        self.assertEqual(loops[0], {"workAgentId": "worker", "loopId": "loop-1", "found": True, "statePath": str(path)})
        self.assertFalse(loops[1]["found"])
        entry = project.workflow(path, {"loopId": "loop-1", **json.loads(path.read_text())})
        self.assertEqual(entry["taskIds"], ["a", "b"])
        self.assertEqual(entry["execution"], {"agentModels": {"work": {"model": "m", "reasoningEffort": "low"}},
                                              "agentPermissions": {"work": {"humanApprovalPolicy": "bypass"}},
                                              "workProfile": "work", "executionPolicy": {"approvalPolicy": "never"}})

    def test_the_command_prints_the_projection_and_refuses_a_malformed_pair(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("screen_cli", SCRIPTS / "screen.py")
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        self.add_run("worker", "run-1", status="completed")
        emitted = []
        cli.emit = emitted.append
        self.assertEqual(cli.main(["runs", "--project-root", str(self.project), "--run", "worker/run-1"]), 0)
        self.assertEqual(emitted[-1]["runs"][0]["run"]["status"], "completed")
        self.assertEqual(cli.main(["runs", "--project-root", str(self.project), "--run", "worker"]), 2)
        self.assertEqual(emitted[-1]["error"]["code"], "invalid_arguments")

if __name__ == "__main__":
    unittest.main()
