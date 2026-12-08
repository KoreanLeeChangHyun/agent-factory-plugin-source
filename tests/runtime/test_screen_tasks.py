"""The `tasks` snapshot and the `project` workflow fields of unit 30 (마무리 플러그인, runtime/screen/tasks.py).

The extension built the project's task list itself from loop and run records (`agent-client.ts` `readProjectTasks`)
and read a loop's state and its parent run to observe a workflow and run a Human decision on it (`refreshWorkflows`,
`workflowDecision`, `answerWorkflow`). These tests pin the plugin projection of those reads: the same rules
`project-tasks.ts` and those functions applied, including the cases of the extension's project-tasks tests.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import runtime_test_home  # noqa: F401  Isolate all runtime writes from the real home.
from contracts import screen as contract
from screen import project, publish, store, tasks
from storage import paths as runtime_paths
from storage import screen_changes
from storage.files import atomic_write, atomic_write_json

WORKFLOW = "flow"


class TaskListSnapshotTests(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="af-screen-tasks-")
        self.addCleanup(directory.cleanup)
        self.project = Path(directory.name) / "project"
        self.project.mkdir()
        binding = runtime_paths.resolve(self.project, create=True)
        self.agents = Path(binding["agentsRoot"])
        self.location = store.locate(self.project)

    # -------------------------------------------------------------------------------------------------- records

    def add_run(self, agent_id: str, run_id: str, *, request: str | None = None, result: str | None = None,
            receipt: dict | None = None, **state) -> Path:
        directory = self.agents / agent_id / "runs" / run_id
        directory.mkdir(parents=True, exist_ok=True)
        atomic_write_json(directory / "state.json", {"agentId": agent_id, "runId": run_id, **state})
        if request is not None:
            atomic_write(directory / "request.md", request.encode())
        if result is not None:
            atomic_write(directory / "result.md", result.encode())
        if receipt is not None:
            atomic_write_json(directory / "receipt.json", receipt)
        return directory / "state.json"

    def loop(self, agent_id: str, loop_id: str, **state) -> Path:
        path = self.agents / agent_id / "loops" / loop_id / "state.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(path, {"loopId": loop_id, **state})
        return path

    def main_run(self, run_id="original", request="Original request", **state) -> Path:
        return self.add_run("main", run_id, role="main", request=request,
                        executionPolicy={"approvalPolicy": "never", "schemaVersion": 1}, conversationId="conv-1", **state)

    def task_run(self, agent_id, run_id, role="work", task="task", **state) -> Path:
        return self.add_run(agent_id, run_id, role=role, status="completed", parentAgentId="main", parentRunId="original",
                        taskBinding={"workflowId": WORKFLOW, "taskId": task}, **state)

    def briefs(self):
        return tasks.build(self.location)[0]["briefs"]

    # -------------------------------------------------------------------------------------------------- briefs

    def test_delivered_additions_and_revisions_bind_their_exact_runs_to_source_messages(self):
        # The extension's "delivered additions and revisions bind their exact runs to source messages".
        parent = self.main_run()
        history = [{"agentId": "worker", "runId": "initial", "role": "work"},
                   {"agentId": "worker", "runId": "follow-up", "role": "work"},
                   {"agentId": "worker", "runId": "revision", "role": "work"},
                   {"agentId": "verifier", "runId": "check-follow-up", "role": "verification", "verifiedWorkRunId": "follow-up"}]
        history = [{**item, "workflowId": WORKFLOW, "taskId": "task"} for item in history]
        addition = {"taskId": "task", "continuationRunId": "follow-up", "status": "delivered",
                    "authorizationReference": "message:m2"}
        self.loop("worker", "loop", status="completed", workAgentId="worker", parentStatePath=str(parent),
                  workflow={"id": WORKFLOW, "title": "Follow-up delivery",
                            "tasks": [{"id": "task", "title": "Repeated request", "workStatus": "completed"}]},
                  dispatchHistory=history,
                  steering=[addition, addition, {**addition, "authorizationReference": "message:m2-extra"},
                            {**addition, "taskId": "another-task", "authorizationReference": "message:wrong-task"},
                            {**addition, "status": "queued", "authorizationReference": "message:not-delivered"},
                            {**{key: value for key, value in addition.items() if key != "continuationRunId"},
                             "authorizationReference": "message:unbound"},
                            {**addition, "authorizationReference": "file:unknown"}],
                  userRevisions=[{**addition, "continuationRunId": "revision", "authorizationReference": "message:m3"}])
        for item in history:
            extra = {"verifiedWorkRunId": item["verifiedWorkRunId"]} if "verifiedWorkRunId" in item else {}
            self.task_run(item["agentId"], item["runId"], item["role"], request="Exact request for " + item["runId"], **extra)
        [entry] = self.briefs()
        runs = {run["runId"]: run for run in entry["tasks"][0]["runs"]}
        self.assertNotIn("sourceMessageIds", runs["initial"], "Legacy initial runs retain parent-run ownership")
        self.assertEqual(runs["follow-up"]["sourceMessageIds"], ["m2", "m2-extra"])
        self.assertEqual(runs["revision"]["sourceMessageIds"], ["m3"])
        self.assertEqual(runs["check-follow-up"]["sourceMessageIds"], ["m2", "m2-extra"])
        self.assertTrue(all(run["parentRunId"] == "original" for run in runs.values()))
        self.assertTrue(all(run["origin"] == {"agentId": "main", "runId": "original"} for run in runs.values()))
        self.assertEqual(tasks.build(self.location)[0]["origins"],
                         {"main/original": {"agentId": "main", "runId": "original", "request": "Original request"}})
        self.assertEqual(entry["mainAgentId"], "main")
        self.assertEqual({run["request"]["availability"] for run in runs.values()}, {"recorded"})

    def test_a_brief_projects_its_tasks_commands_and_integration(self):
        parent = self.main_run()
        self.loop("worker", "loop", status="active", phase="work", workAgentId="worker", verificationAgentId="checker",
                  parentStatePath=str(parent), createdAt="2026-12-01T00:00:00Z", updatedAt="2026-12-01T00:05:00Z",
                  latestWorkRunId="w1", humanSkip=True, contract={"id": "contract-1", "version": 2, "private": "x"},
                  handoffs=[{"id": "h1", "fromAgentId": "worker", "toAgentId": "other", "reason": "r" * 2500,
                             "authorizationReference": "secret"}, {"id": "broken"}],
                  workflow={"id": WORKFLOW, "title": "Brief", "tasks": [
                      {"id": "task", "title": "One", "description": "Do it", "completionCriteria": "Done",
                       "userRevisionCount": 1, "workStatus": "completed", "verificationStatus": "pending",
                       "workRunId": "w1", "allocation": {"schemaVersion": 1, "unitReason": "small", "secret": "x",
                                                         "profile": {"id": "work", "token": "x"}, "readScope": ["a", 3],
                                                         "inputs": [{"source": "s", "confirmed": True, "other": 1}]}},
                      {"id": "bad"}]},
                  steering=[{"taskId": "task", "message": "Also this", "actor": "human", "createdAt": "2026-12-01T00:02:00Z",
                             "status": "queued"}],
                  userRevisions=[{"taskId": "task", "message": "Change", "number": 1, "baseRequestRevision": 0,
                                  "actor": "main", "createdAt": "2026-12-01T00:01:00Z", "status": "delivered",
                                  "continuationRunId": "w1"}],
                  taskWorkspaces={"task": {"repositories": [{"repositoryRoot": "/repo", "phase": "merged",
                                                             "mergeCommit": "abc"}, {"phase": "x"}]}})
        self.task_run("worker", "w1", request="r", result="# Report\n\nThe check passed with 3 tests.\n",
                      receipt={"runId": "w1", "outcome": "completed", "tests": {"run": True, "reason": "unit"},
                               "changedPaths": ["a.py", 2]},
                      executionOptions={"model": "m", "reasoningEffort": "high"}, provider="claude", attempt=1,
                      acceptedAt="2026-12-01T00:01:00Z", resultPath=str(self.agents / "worker/runs/w1/result.md"),
                      tokenUsage={"inputTokens": 5, "outputTokens": -1}, error={"code": "x"})
        [entry] = self.briefs()
        self.assertEqual(entry["contract"], {"id": "contract-1", "version": 2})
        self.assertEqual(entry["handoffs"], [{"id": "h1", "fromAgentId": "worker", "toAgentId": "other", "reason": "r" * 2000}])
        self.assertEqual((entry["status"], entry["phase"], entry["latestWorkRunId"], entry["workAgentId"], entry["loopId"]),
                         ("active", "work", "w1", "worker", "loop"))
        [task] = entry["tasks"]
        self.assertEqual(task["allocation"], {"schemaVersion": 1, "unitReason": "small", "profile": {"id": "work"},
                                              "session": {}, "readScope": ["a"], "inputs": [{"source": "s", "confirmed": True}],
                                              "dependencies": [], "sharedResources": []})
        self.assertEqual((task["workAgentId"], task["verificationAgentId"], task["verificationDisposition"]),
                         ("worker", "checker", "human-skipped"))
        self.assertEqual(task["integration"], [{"repository": "/repo", "phase": "merged", "mergeCommit": "abc"}])
        [run] = task["runs"]
        self.assertEqual(run["receipt"], {"outcome": "completed", "checksRun": True, "checks": "unit", "changedPaths": ["a.py"]})
        self.assertEqual((run["model"], run["reasoningEffort"], run["provider"], run["attempt"], run["errorCode"]),
                         ("m", "high", "claude", 1, "x"))
        self.assertEqual(run["usage"], {"inputTokens": 5, "cachedInputTokens": None, "outputTokens": None,
                                        "reasoningOutputTokens": None})
        self.assertEqual(run["result"], {"availability": "recorded", "lead": "# Report\n\nThe check passed with 3 tests.\n",
                                         "leadComplete": True})
        self.assertEqual([(command["kind"], command["status"], command.get("runId")) for command in task["commands"]],
                         [("request", "delivered", "w1"), ("revision", "delivered", "w1"), ("addition", "queued", None)])
        self.assertEqual(task["commands"][0]["sender"], "main")

    def test_results_and_receipts_bind_only_to_the_exact_run(self):
        parent = self.main_run()
        self.loop("worker", "loop", status="completed", workAgentId="worker", parentStatePath=str(parent),
                  workflow={"id": WORKFLOW, "title": "Brief", "tasks": [{"id": "task", "title": "One"}]},
                  dispatchHistory=[{"workflowId": WORKFLOW, "taskId": "task", "agentId": "worker", "runId": run_id,
                                    "role": "work"} for run_id in ("outside", "missing", "foreign", "other-task")] +
                                  [{"workflowId": WORKFLOW, "taskId": "task", "agentId": "checker", "runId": "check",
                                    "role": "verification"}])
        self.task_run("worker", "outside", resultPath="/elsewhere/result.md", requestHash="h",
                      receipt={"runId": "outside", "requestHash": "other", "outcome": "completed"})
        self.task_run("worker", "missing", resultPath=str(self.agents / "worker/runs/missing/result.md"))
        self.add_run("worker", "foreign", role="work", taskBinding={"workflowId": "another", "taskId": "task"})
        self.task_run("worker", "other-task", task="else")
        finding = {"id": "F1", "path": "a", "location": "1", "problem": "p", "evidence": "e", "correction": "c"}
        self.task_run("checker", "check", role="verification", requestHash="h", verifiedWorkRunId="outside",
                      receipt={"schemaVersion": "0.1.0", "kind": "verification-receipt", "runId": "check",
                               "verifiedRequestHash": "h", "verifiedWorkRunId": "outside", "decision": "fail",
                               "findings": [finding]})
        [entry] = self.briefs()
        runs = {run["runId"]: run for run in entry["tasks"][0]["runs"]}
        self.assertEqual(sorted(runs), ["check", "missing", "outside"])
        self.assertEqual(runs["outside"]["result"], {"availability": "error", "error": "result_path_outside_scope"})
        self.assertNotIn("receipt", runs["outside"])
        self.assertEqual(runs["missing"]["result"], {"availability": "missing"})
        self.assertEqual(runs["missing"]["request"], {"availability": "missing"})
        self.assertEqual(runs["check"]["verification"], {"decision": "fail", "verifiedWorkRunId": "outside", "findings": [finding]})

    def test_each_run_carries_the_commands_judgement(self):
        """Helper screens HT (H1/H8): one judgement per run for the work tree, the flow graph and the helper column."""
        parent = self.main_run()
        held = [{"workflowId": WORKFLOW, "taskId": "task", "agentId": "worker", "runId": run_id, "role": "work"}
                for run_id in ("asking", "working", "done", "broke")]
        self.loop("worker", "loop", status="needs-human-decision", workAgentId="worker", parentStatePath=str(parent),
                  currentChild={"agentId": "worker", "runId": "asking", "role": "work"},
                  workflow={"id": WORKFLOW, "title": "Brief", "tasks": [{"id": "task", "title": "One"}]},
                  dispatchHistory=held)
        self.add_run("worker", "asking", role="work", status="needs-human-decision", parentAgentId="main", parentRunId="original",
                     taskBinding={"workflowId": WORKFLOW, "taskId": "task"})
        self.add_run("worker", "working", role="work", status="running", parentAgentId="main", parentRunId="original",
                     taskBinding={"workflowId": WORKFLOW, "taskId": "task"})
        self.task_run("worker", "done")
        self.add_run("worker", "broke", role="work", status="failed", parentAgentId="main", parentRunId="original",
                     taskBinding={"workflowId": WORKFLOW, "taskId": "task"})
        # The same question left by a loop that has ended: nothing can answer it, so it is over, not open.
        self.loop("other", "loop", status="completed", workAgentId="other", parentStatePath=str(parent),
                  workflow={"id": "flow-2", "title": "Ended", "tasks": [{"id": "task", "title": "Two"}]},
                  dispatchHistory=[{"workflowId": "flow-2", "taskId": "task", "agentId": "other", "runId": "released",
                                    "role": "work"}])
        self.add_run("other", "released", role="work", status="needs-human-decision", parentAgentId="main",
                     parentRunId="original", taskBinding={"workflowId": "flow-2", "taskId": "task"})
        runs = {run["runId"]: run["judgement"] for brief in self.briefs() for task in brief["tasks"] for run in task["runs"]}
        self.assertEqual(runs, {
            "asking": {"active": False, "ended": False, "decisionOpen": True},
            "working": {"active": True, "ended": False, "decisionOpen": False},
            "done": {"active": False, "ended": True, "decisionOpen": False},
            "broke": {"active": False, "ended": True, "decisionOpen": False},
            "released": {"active": False, "ended": True, "decisionOpen": False}})

    def test_a_brief_keeps_its_newest_loop_and_the_runs_of_earlier_loops(self):
        parent = self.main_run()
        for loop_id, run_id, updated, title in (("loop-a", "old-run", "2026-12-01T00:00:00Z", "Old"),
                                                ("loop-b", "new-run", "2026-12-02T00:00:00Z", "New")):
            self.loop("worker", loop_id, status="completed", workAgentId="worker", parentStatePath=str(parent),
                      updatedAt=updated, createdAt=updated,
                      workflow={"id": WORKFLOW, "title": title, "tasks": [{"id": "task", "title": title}]},
                      dispatchHistory=[{"workflowId": WORKFLOW, "taskId": "task", "agentId": "worker", "runId": run_id,
                                        "role": "work"}])
            self.task_run("worker", run_id, acceptedAt=updated)
        self.loop("worker", "loop-c", status="active", createdAt="2026-12-03T00:00:00Z", workAgentId="worker",
                  workflow={"id": "second", "title": "Second", "tasks": []})
        self.loop("worker", "loop-d", status="active", workflow={"id": "../bad", "title": "x", "tasks": []})
        briefs = self.briefs()
        self.assertEqual([brief["id"] for brief in briefs], ["second", WORKFLOW])
        flow = briefs[1]
        self.assertEqual((flow["title"], flow["loopId"]), ("New", "loop-b"))
        self.assertEqual([run["runId"] for run in flow["tasks"][0]["runs"]], ["old-run", "new-run"])

    def test_the_lead_holds_what_the_summary_and_highlight_read(self):
        text = "# Title\n\n| a |\n|---|\n\nFirst prose.\n\n## Detail\n\nSecond prose 3 files.\n\nThird paragraph.\n"
        lead, complete = tasks.result_lead(text)
        self.assertEqual(lead, "# Title\n\n| a |\n|---|\n\nFirst prose.\n\n## Detail\n\nSecond prose 3 files.")
        self.assertTrue(complete)
        self.assertEqual(tasks.result_lead("> quoted only\n\n> more\n"), ("> quoted only\n\n> more\n", True))
        self.assertEqual(tasks.result_lead("one\r\n \r\ntwo\r\n\r\nthree"), ("one\r\n \r\ntwo", True))
        self.assertEqual(tasks.result_lead("x" * 50, limit=10), ("x" * 10, False))

    # ---------------------------------------------------------------------------------------- project workflows

    def test_project_workflows_carry_the_parent_run_and_decision_questions(self):
        parent = self.main_run()
        self.loop("worker", "loop", status="needs-human-decision", parentStatePath=str(parent),
                  createdAt="2026-12-01T00:00:00Z", workflow={"id": WORKFLOW, "title": "B", "tasks": []},
                  decisions={"d1": {"questionHash": "q", "taskBinding": {"taskId": "task"}, "runId": "w1"},
                             "d2": {"runId": "w2"}})
        self.loop("worker", "foreign", status="active", parentStatePath="/elsewhere/agents/main/runs/original/state.json",
                  workflow={"id": "other", "title": "B", "tasks": []})
        workflows = {item["loopId"]: item for item in project.build(self.location)[0]["workflows"]}
        self.assertEqual(workflows["loop"]["parent"], {"agentId": "main", "runId": "original", "statePath": str(parent),
                                                       "conversationId": "conv-1",
                                                       "executionPolicy": {"approvalPolicy": "never", "schemaVersion": 1}})
        self.assertEqual(workflows["loop"]["createdAt"], "2026-12-01T00:00:00Z")
        self.assertEqual(workflows["loop"]["decisionQuestions"], {"d1": {"questionHash": "q", "taskId": "task", "runId": "w1"}})
        self.assertIsNone(workflows["foreign"]["parent"], "always present: null when no Main run here (helper-ux HP)")
        for key in ("createdAt", "decisionQuestions"):
            self.assertNotIn(key, workflows["foreign"])

    def test_defect_6_a_loop_whose_parent_run_was_deleted_has_no_parent_and_the_rest_still_list(self):
        # 2026-12-02: one deleted Main run of an October session (run-…-779b7f51) made the helper list fail with ENOENT.
        parent = self.main_run()
        self.loop("worker", "kept", status="completed", parentStatePath=str(parent), workflow={"id": "kept", "tasks": []})
        deleted = self.agents / "main" / "runs" / "deleted-run" / "state.json"
        self.loop("worker", "orphan", status="completed", parentStatePath=str(deleted), workflow={"id": "orphan", "tasks": []})
        workflows = {item["loopId"]: item for item in project.build(self.location)[0]["workflows"]}
        self.assertEqual(set(workflows), {"kept", "orphan"}, "the loop of the deleted run is still listed")
        self.assertEqual(workflows["kept"]["parent"]["runId"], "original")
        self.assertIsNone(workflows["orphan"]["parent"], "no parent to observe it under; the extension skips it")

    # ------------------------------------------------------------------------------------------------ publishing

    def test_loop_and_followed_run_changes_rewrite_the_list(self):
        parent = self.main_run()
        self.loop("worker", "loop", status="active", workAgentId="worker", parentStatePath=str(parent),
                  workflow={"id": WORKFLOW, "title": "B", "tasks": [{"id": "task", "title": "T"}]},
                  dispatchHistory=[{"workflowId": WORKFLOW, "taskId": "task", "agentId": "checker", "runId": "c1",
                                    "role": "verification"}])
        run = self.task_run("checker", "c1", role="verification")
        self.add_run("bystander", "b1", role="main")
        self.assertIn(screen_changes.TASKS, os.listdir(self.location.screen_root / ".changes"))
        written = [item["path"] for item in publish.publish_changes(self.project)]
        self.assertIn("tasks.json", written)
        document = store.read(self.location.path("tasks"))
        self.assertEqual(contract.validate(document), [])
        self.assertIsNotNone(document["freshUntil"], "An active loop keeps the list fresh for a while only")
        self.assertEqual((self.location.screen_root / tasks.FOLLOWED).read_text().split(), ["checker", "worker"])
        atomic_write_json(run, {**json.loads(run.read_text()), "status": "failed"})
        self.assertIn("tasks.json", [item["path"] for item in publish.publish_changes(self.project)])
        self.assertEqual(store.read(self.location.path("tasks"))["briefs"][0]["tasks"][0]["runs"][0]["status"], "failed")
        self.add_run("bystander", "b2", role="main")
        self.assertNotIn("tasks.json", [item["path"] for item in publish.publish_changes(self.project)])

    def test_changing_run_fields_go_to_the_live_file_and_merge_into_the_full_list(self):
        """Performance D1: a heartbeat (a run's `updatedAt`) rewrites only `tasks-live.json`; `tasks.json` with it merged
        (`tasks.merged`, as the extension reads) is the list a full write gives, at each step."""
        parent = self.main_run()
        self.loop("worker", "loop", status="active", phase="work", workAgentId="worker", parentStatePath=str(parent),
                  workflow={"id": WORKFLOW, "title": "Brief", "tasks": [{"id": "task", "title": "One"}, {"id": "two"}]},
                  dispatchHistory=[{"workflowId": WORKFLOW, "taskId": "task", "agentId": "worker", "runId": "w1",
                                    "role": "work"},
                                   {"workflowId": WORKFLOW, "taskId": "two", "agentId": "worker", "runId": "w2",
                                    "role": "work"}])
        binding = {"role": "work", "parentAgentId": "main", "parentRunId": "original", "status": "running"}
        first = self.add_run("worker", "w1", taskBinding={"workflowId": WORKFLOW, "taskId": "task"},
                             updatedAt="2026-12-08T00:00:00Z", **binding)
        self.add_run("worker", "w2", taskBinding={"workflowId": WORKFLOW, "taskId": "two"}, **binding)
        path, live = self.location.path("tasks"), self.location.screen_root / tasks.LIVE
        header = set(contract.HEADER) | {"features"}

        def full_list():
            return tasks.build(self.location)[0]

        def shown():
            document = tasks.merged(store.read(path), tasks.read_live(self.location))
            return {key: value for key, value in document.items() if key not in header}

        written = tasks.publish(self.location)
        self.assertEqual(shown(), full_list())
        self.assertEqual(tasks.read_live(self.location)["runs"], {})
        self.assertEqual(tasks.read_live(self.location)["base"], written["revision"])
        inode = path.stat().st_ino
        state = json.loads(first.read_text())
        for value in ("2026-12-08T00:00:05Z", "2026-12-08T00:00:10Z"):  # Heartbeats.
            atomic_write_json(first, {**state, "updatedAt": value})
            again = tasks.publish(self.location)
            self.assertTrue(again["unchanged"])
            self.assertEqual((again["revision"], path.stat().st_ino), (written["revision"], inode))
            self.assertEqual(tasks.read_live(self.location)["runs"], {"worker/w1": {"updatedAt": value}})
            self.assertEqual(shown(), full_list())
        # A field that appears, and one that goes away, are changes of the changing fields too.
        second = self.agents / "worker" / "runs" / "w2" / "state.json"
        atomic_write_json(second, {**json.loads(second.read_text()), "updatedAt": "2026-12-08T00:00:11Z"})
        tasks.publish(self.location)
        self.assertEqual(shown(), full_list())
        atomic_write_json(first, {key: value for key, value in state.items() if key != "updatedAt"})
        tasks.publish(self.location)
        self.assertEqual(tasks.read_live(self.location)["runs"]["worker/w1"], {})
        self.assertEqual(shown(), full_list())
        # Anything else rewrites the list, whose changing fields are then current, and empties the live file.
        atomic_write_json(first, {**state, "status": "completed", "updatedAt": "2026-12-08T00:01:00Z"})
        rewritten = tasks.publish(self.location)
        self.assertEqual(rewritten["revision"], written["revision"] + 1)
        self.assertEqual({key: value for key, value in store.read(path).items() if key not in header}, full_list())
        self.assertEqual((tasks.read_live(self.location)["base"], tasks.read_live(self.location)["runs"]),
                         (rewritten["revision"], {}))
        self.assertEqual(shown(), full_list())
        # The live file's freshness is the list's: an active loop keeps it fresh, `stale` reads it, and a live file of
        # another revision is not merged.
        self.assertFalse(tasks.stale(self.location))
        self.assertIsNotNone(tasks.read_live(self.location)["freshUntil"])
        older = {**tasks.read_live(self.location), "base": rewritten["revision"] - 1, "runs": {"worker/w1": {}}}
        self.assertEqual(tasks.merged(store.read(path), older), store.read(path))
        live.unlink()
        self.assertEqual(shown(), full_list())

    def test_writers_of_two_plugin_versions_keep_each_others_equal_snapshots(self):
        """Performance H: after a release is applied, workers and loop drivers of the earlier plugin keep publishing.
        A rebuild that differs from the published list only in the writer's `pluginVersion` (and the changing run
        fields) keeps it, so two versions no longer rewrite the whole list in turn. A different body or a missing
        contract part still rewrites it, and a single version behaves as before."""
        parent = self.main_run()
        self.loop("worker", "loop", status="active", phase="work", workAgentId="worker", parentStatePath=str(parent),
                  workflow={"id": WORKFLOW, "title": "Brief", "tasks": [{"id": "task", "title": "One"}]},
                  dispatchHistory=[{"workflowId": WORKFLOW, "taskId": "task", "agentId": "worker", "runId": "w1",
                                    "role": "work"}])
        run = self.add_run("worker", "w1", role="work", parentAgentId="main", parentRunId="original", status="running",
                           taskBinding={"workflowId": WORKFLOW, "taskId": "task"}, updatedAt="2026-12-08T00:00:00Z")
        state = json.loads(run.read_text())
        tasks_path, project_path = self.location.path("tasks"), self.location.path("project")
        header = set(contract.HEADER) | {"features"}

        def version(name):
            return mock.patch.object(store, "plugin_version", return_value=name)

        def heartbeat(value):
            atomic_write_json(run, {**state, "updatedAt": value})

        def shown():
            document = tasks.merged(store.read(tasks_path), tasks.read_live(self.location))
            return {key: value for key, value in document.items() if key not in header}

        with version("1.0.0-a"):
            first = tasks.publish(self.location)
            first_project = project.publish(self.location)
        inodes = (tasks_path.stat().st_ino, project_path.stat().st_ino)
        # Single version: a heartbeat writes only the live file, an unchanged project snapshot stays.
        with version("1.0.0-a"):
            heartbeat("2026-12-08T00:00:05Z")
            self.assertTrue(tasks.publish(self.location)["unchanged"])
            self.assertTrue(project.publish(self.location)["unchanged"])
        # Two versions in turn: neither rewrites the other's equal list or project snapshot.
        for name, value in (("1.0.0-b", "2026-12-08T00:00:10Z"), ("1.0.0-a", "2026-12-08T00:00:15Z"),
                            ("1.0.0-b", "2026-12-08T00:00:20Z")):
            with version(name):
                heartbeat(value)
                self.assertTrue(tasks.publish(self.location)["unchanged"])
                self.assertTrue(project.publish(self.location)["unchanged"])
                self.assertEqual(tasks.read_live(self.location)["runs"], {"worker/w1": {"updatedAt": value}})
                self.assertEqual(shown(), tasks.build(self.location)[0])
        self.assertEqual((tasks_path.stat().st_ino, project_path.stat().st_ino), inodes)
        self.assertEqual((store.read(tasks_path)["revision"], store.read(tasks_path)["pluginVersion"]),
                         (first["revision"], "1.0.0-a"))
        self.assertEqual(store.read(project_path)["revision"], first_project["revision"])
        # An earlier plugin without the live file writes the whole list with its heartbeat; the next rebuild keeps that
        # list and puts only newer changing fields in a live file based on it.
        heartbeat("2026-12-08T00:00:25Z")
        with version("1.0.0-old"), store.locked(self.location, tasks_path):
            old = store.put(self.location, "tasks", tasks_path, tasks.build(self.location)[0], True, first["revision"] + 1)
        with version("1.0.0-b"):
            kept = tasks.publish(self.location)
            self.assertTrue(kept["unchanged"])
            self.assertEqual((kept["revision"], kept["pluginVersion"]), (old["revision"], "1.0.0-old"))
            self.assertEqual((tasks.read_live(self.location)["base"], tasks.read_live(self.location)["runs"]),
                             (old["revision"], {}))
            heartbeat("2026-12-08T00:00:30Z")
            tasks.publish(self.location)
            self.assertEqual(store.read(tasks_path)["revision"], old["revision"])
            self.assertEqual(shown(), tasks.build(self.location)[0])
            # Any other change is written, by the version that rebuilt it.
            atomic_write_json(run, {**state, "status": "completed", "updatedAt": "2026-12-08T00:00:35Z"})
            rewritten = tasks.publish(self.location)
            self.assertEqual((rewritten["revision"], rewritten["pluginVersion"]), (old["revision"] + 1, "1.0.0-b"))
            # A snapshot without a contract part this plugin writes is rewritten even with the same body.
            document = store.read(tasks_path)
            atomic_write_json(tasks_path, {**document, "features": []})
            self.assertEqual(tasks.publish(self.location)["revision"], rewritten["revision"] + 1)

    def test_refresh_writes_a_missing_list_and_show_reads_it(self):
        screen_changes.take(self.location.runtime_root)
        self.assertIn("tasks.json", [item["path"] for item in publish.refresh(self.project)["written"]])
        self.assertNotIn("tasks.json", [item["path"] for item in publish.refresh(self.project)["written"]])
        shown = publish.show(self.project, "tasks")
        self.assertEqual((shown["compatibility"], shown["snapshot"]["briefs"], shown["snapshot"]["origins"]),
                         ("current", [], {}))

    def test_project_only_refresh_checks_no_agent_snapshot(self):
        """`screen.py refresh --project-only` (unit 30, the extension's task list and workflow reads): the project-wide
        snapshots and pending marks only, never a scan of every agent's snapshot."""
        import importlib.util
        spec = importlib.util.spec_from_file_location("screen_script", Path(__file__).parents[2] / "scripts" / "screen.py")
        screen_script = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(screen_script)
        self.main_run()
        screen_changes.take(self.location.runtime_root)
        emitted = []
        screen_script.emit = emitted.append
        code = screen_script.main(["refresh", "--project-only", "--project-root", str(self.project)])
        result = emitted[0]
        self.assertEqual(code, 0)
        self.assertEqual(result["checkedAgents"], 0)
        self.assertEqual(sorted(item["path"] for item in result["written"]), ["catalog.json", "project.json", "tasks.json"])


if __name__ == "__main__":
    unittest.main()
