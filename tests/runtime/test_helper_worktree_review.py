"""An owner's isolated helper waits for the Human's merge or discard (design-main-chat 29.7, `workspace_review.py`).

The loop fixtures are `test_agent_loop.AgentLoopContractTests`' (a fake exec runtime under a temporary Git project).
Every Git operation runs in that temporary repository.
"""
from __future__ import annotations

import runtime_test_home  # noqa: F401  Isolate all runtime subprocesses from the real home.

import json
import unittest
from pathlib import Path
from unittest import mock

import test_agent_loop as loop_tests  # Not its class by name: pytest would collect that class here again.


class HelperWorktreeReviewTests(unittest.TestCase):
    setUp = loop_tests.AgentLoopContractTests.setUp
    reconcile = loop_tests.AgentLoopContractTests.reconcile
    init_fixture_repository = loop_tests.AgentLoopContractTests.init_fixture_repository
    isolated_brief_start = loop_tests.AgentLoopContractTests.isolated_brief_start
    isolated_checked_work = loop_tests.AgentLoopContractTests.isolated_checked_work
    workspace_plan = None

    def git(self, *arguments, check=True):
        from execution import worktrees
        return worktrees.git(self.root, *arguments, check=check).stdout.decode().strip()

    def plan(self):
        """The fixture repository on branch `feature` and a code plan without integration checks."""
        if self.workspace_plan is None:
            self.init_fixture_repository()
            self.git("checkout", "-b", "feature")
            self.workspace_plan = {"mode": "code", "repositories": [{"path": str(self.root)}]}
        return self.workspace_plan

    def held(self, write=True):
        from tasks import workspace_review
        with mock.patch.object(workspace_review, "human_review", return_value=True):
            started = self.isolated_brief_start(self.plan())
        task_id = next(iter(started["taskWorkspaces"]))
        path = Path(started["taskWorkspaces"][task_id]["path"])
        if write:
            (path / "file.txt").write_text("helper result\n")
        self.isolated_checked_work(started)
        return self.reconcile(started), task_id, path

    def decide(self, started, action):
        args = self.agent_loop.build_parser().parse_args([
            "workspace", "--project-root", str(self.root), "--work-agent", "work-agent", "--loop-id", started["loopId"],
            "--action", action, "--actor", "human", "--authorization-reference", "chat:test", "--decision-evidence", "button"])
        return self.agent_loop.review_workspace(args)

    def test_the_helper_ends_waiting_for_review_without_touching_the_target(self):
        self.plan()
        before = self.git("rev-parse", "feature")
        result, task_id, path = self.held()
        self.assertEqual(result["status"], "completed")
        value = result["taskWorkspaces"][task_id]
        self.assertEqual(value["review"]["status"], "pending")
        self.assertEqual(self.git("rev-parse", "feature"), before)
        self.assertEqual((self.root / "file.txt").read_text(), "base\n")
        self.assertTrue(path.exists())
        stored = self.agent_exec.safe_read_json(Path(result["statePath"]))
        self.assertEqual(stored["execution"]["workReview"], "human")

    def test_merge_brings_the_helpers_work_into_the_target_and_cleans_up(self):
        result, task_id, path = self.held()
        merged = self.decide(result, "merge")
        self.assertEqual(merged["workspaceReview"], {"status": "merged"})
        self.assertEqual((self.root / "file.txt").read_text(), "helper result\n")
        unit = merged["taskWorkspaces"][task_id]["repositories"][0]
        self.assertEqual(unit["phase"], "merged")
        self.assertTrue(unit["cleaned"])
        self.assertFalse(path.exists())
        self.assertEqual(self.git("show-ref", "--verify", "--quiet", "refs/heads/" + unit["branch"], check=False), "")
        self.assertEqual(merged["taskWorkspaces"][task_id]["review"]["history"][0]["action"], "merge")
        with self.assertRaises(self.agent_exec.ContractError) as raised:
            self.decide(result, "discard")
        self.assertEqual(raised.exception.code, "workspace_review_unavailable")

    def test_a_conflict_is_shown_and_stops_then_a_resolution_merges(self):
        result, task_id, path = self.held()
        (self.root / "file.txt").write_text("target changed\n")
        self.git("commit", "-am", "target")
        conflict = self.decide(result, "merge")
        self.assertEqual(conflict["workspaceReview"]["status"], "conflict")
        self.assertEqual(conflict["taskWorkspaces"][task_id]["review"]["conflictFiles"], ["file.txt"])
        self.assertEqual((self.root / "file.txt").read_text(), "target changed\n")
        (path / "file.txt").write_text("resolved\n")
        from execution import worktrees
        worktrees.git(path, "add", "file.txt")
        merged = self.decide(result, "merge")
        self.assertEqual(merged["workspaceReview"]["status"], "merged")
        self.assertEqual((self.root / "file.txt").read_text(), "resolved\n")

    def test_uncommitted_target_files_the_merge_would_change_stop_it(self):
        result, task_id, _ = self.held()
        (self.root / "file.txt").write_text("user's unsaved work\n")
        failed = self.decide(result, "merge")
        self.assertEqual(failed["workspaceReview"]["code"], "task_target_dirty")
        self.assertEqual((self.root / "file.txt").read_text(), "user's unsaved work\n")
        self.assertEqual(failed["taskWorkspaces"][task_id]["review"]["status"], "failed")

    def test_discard_removes_the_worktree_and_only_its_own_branch(self):
        self.plan()
        branches = set(self.git("for-each-ref", "--format=%(refname:short)", "refs/heads/").split())
        result, task_id, path = self.held()
        unit = result["taskWorkspaces"][task_id]["repositories"][0]
        discarded = self.decide(result, "discard")
        self.assertEqual(discarded["workspaceReview"], {"status": "discarded"})
        self.assertFalse(path.exists())
        self.assertEqual(set(self.git("for-each-ref", "--format=%(refname:short)", "refs/heads/").split()), branches)
        recorded = discarded["taskWorkspaces"][task_id]["repositories"][0]
        self.assertEqual((recorded["phase"], recorded["discardedTip"]), ("discarded", self.git("rev-parse", unit["baseCommit"])))
        self.assertEqual((self.root / "file.txt").read_text(), "base\n")

    def test_a_helper_that_changed_nothing_is_cleaned_up_at_once(self):
        self.plan()
        branches = set(self.git("for-each-ref", "--format=%(refname:short)", "refs/heads/").split())
        result, task_id, path = self.held(write=False)
        self.assertEqual(result["taskWorkspaces"][task_id]["review"]["status"], "empty")
        self.assertFalse(path.exists())
        self.assertEqual(set(self.git("for-each-ref", "--format=%(refname:short)", "refs/heads/").split()), branches)

    def test_a_helper_that_wrote_only_ignored_files_keeps_its_worktree(self):
        from tasks import workspace_review
        self.plan()
        with mock.patch.object(workspace_review, "human_review", return_value=True):
            started = self.isolated_brief_start(self.plan())
        task_id = next(iter(started["taskWorkspaces"]))
        path = Path(started["taskWorkspaces"][task_id]["path"])
        (path / "notes.md").write_text("ignored result\n")  # The fixture's .gitignore covers *.md.
        self.isolated_checked_work(started)
        result = self.reconcile(started)
        self.assertEqual(result["taskWorkspaces"][task_id]["review"]["status"], "pending")
        self.assertEqual((path / "notes.md").read_text(), "ignored result\n")
        merged = self.decide(result, "merge")
        self.assertEqual(merged["workspaceReview"], {"status": "merged"})
        self.assertEqual((path / "notes.md").read_text(), "ignored result\n")  # Never deleted by a merge that left it out.

    def test_only_the_human_decides(self):
        result, _, _ = self.held()
        args = self.agent_loop.build_parser().parse_args([
            "workspace", "--project-root", str(self.root), "--work-agent", "work-agent", "--loop-id", result["loopId"],
            "--action", "merge", "--actor", "main", "--authorization-reference", "x", "--decision-evidence", "y"])
        with self.assertRaises(self.agent_exec.ContractError) as raised:
            self.agent_loop.review_workspace(args)
        self.assertEqual(raised.exception.code, "workspace_review_unauthorized")

    def test_without_review_the_automatic_integration_is_unchanged_and_checks_stay_required(self):
        from tasks import workspaces
        with self.assertRaises(self.agent_exec.ContractError) as raised:
            self.isolated_brief_start(self.plan())
        self.assertEqual(raised.exception.code, "task_checks_required")
        self.assertEqual(workspaces.plan(self.root, {"mode": "code", "repositories": [{"path": str(self.root)}]},
                                         isolation=True, checks_required=False)["repositories"][0]["checks"], [])

    def test_review_is_for_an_owner_chats_single_brief(self):
        from tasks import workspace_review
        state_dir = self.root / "parent"
        state_dir.mkdir()
        (state_dir / "state.json").write_text(json.dumps({"executionOptions": {"taskMode": "direct"}}))
        runtime = mock.Mock(managed_parent_identity=lambda root: {"agentId": "main-one", "runId": "run-one"},
                            state_file=lambda root, agent, run: state_dir / "state.json",
                            safe_read_json=self.agent_exec.safe_read_json)
        self.assertTrue(workspace_review.human_review(runtime, self.root, True, 1))
        self.assertFalse(workspace_review.human_review(runtime, self.root, False, 1))
        self.assertFalse(workspace_review.human_review(runtime, self.root, True, 2))
        (state_dir / "state.json").write_text(json.dumps({"executionOptions": {"taskMode": "orchestrate"}}))
        self.assertFalse(workspace_review.human_review(runtime, self.root, True, 1))


if __name__ == "__main__":
    unittest.main()
