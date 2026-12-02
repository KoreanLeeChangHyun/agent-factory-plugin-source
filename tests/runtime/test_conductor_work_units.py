"""Work Unit rules in one plugin place (refactoring unit P15, K32 and K33): branch name and check, merge targets and
preview, default-branch evidence. The cases come from the extension's work-unit-context and work-unit-git rule cases."""
from __future__ import annotations

import runtime_test_home  # noqa: F401
from pathlib import Path
import subprocess
import tempfile
import unittest

from conductor import work_units
from storage.errors import ContractError


class WorkUnitRuleTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.root = self.base / "repo"
        self.root.mkdir()
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        (self.root / "file").write_text("base")
        self.git("add", ".")
        self.git("commit", "-m", "base")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True, text=True).stdout.strip()

    def test_derive_a_stable_branch_from_one_task_name_without_duplicate_suffixes(self):
        self.assertEqual(work_units.unit_branch(" My task "), "My-task")
        self.assertEqual(work_units.unit_branch("로그인 수정 / API"), "로그인-수정-API")
        self.assertEqual(work_units.unit_branch("feature..@{x}.lock"), "feature-x-lock")
        self.assertEqual(work_units.unit_branch("***"), "work")
        # NFC: a decomposed Hangul name gives the same branch as the composed one.
        self.assertEqual(work_units.unit_branch("가 b"), "가-b")
        self.assertEqual(work_units.unit_branch("a_b-c"), "a_b-c")

    def test_real_repository_branch_collision_and_invalid_names(self):
        self.assertEqual(work_units.branch_problem(self.root, "main"), "work_unit_branch_exists")
        self.assertIsNone(work_units.branch_problem(self.root, "feature"))
        self.assertEqual(work_units.branch_problem(self.root, "bad name"), "work_unit_branch")
        self.assertEqual(work_units.branch_problem(self.root, "@{-1}"), "work_unit_branch")
        self.assertEqual(work_units.branch_problem(self.root, ""), "work_unit_branch")
        with self.assertRaisesRegex(ContractError, "already exists"):
            work_units.check_branch(self.root, "main", "main")
        with self.assertRaises(ContractError) as raised:
            work_units.check_branch(self.root, "  ", "feature")
        self.assertEqual(raised.exception.code, "work_unit_branch")
        choice = work_units.branch_choice(self.root, " My task ")
        self.assertEqual((choice["name"], choice["branch"], choice["valid"]), ("My task", "My-task", True))
        taken = work_units.branch_choice(self.root, "x", "main")
        self.assertEqual((taken["valid"], taken["error"]["code"]), (False, "work_unit_branch_exists"))

    def test_merge_targets_put_the_recorded_target_first_and_leave_the_unit_out(self):
        self.assertEqual(work_units.merge_targets(["a", "main", "unit", "dev"], "unit", "dev"), ["dev", "a", "main"])
        self.assertEqual(work_units.merge_targets(["a", "unit"], "unit", "missing"), ["a"])
        with self.assertRaisesRegex(ContractError, "existing target branch"):
            work_units.check_target(self.root, "unit", "unit")
        with self.assertRaisesRegex(ContractError, "existing target branch"):
            work_units.check_target(self.root, "unit", "missing")
        work_units.check_target(self.root, "unit", "main")

    def test_merge_preview_summarizes_the_units_changes_against_the_target(self):
        self.git("checkout", "-b", "unit")
        (self.root / "file").write_text("unit")
        self.git("commit", "-am", "unit")
        self.git("checkout", "main")
        self.git("branch", "dev")
        session = {"agentId": "main-one", "projectRoot": str(self.root),
                   "worktree": {"workUnit": True, "branch": "unit", "targetBranch": "dev", "repositoryRoot": str(self.root)}}
        preview = work_units.merge_preview(session)
        self.assertEqual((preview["target"], preview["targets"], preview["empty"]), ("dev", ["dev", "main"], False))
        self.assertIn("1 file changed", preview["diffStat"])
        self.assertEqual(work_units.merge_preview(session, "main")["target"], "main")
        with self.assertRaises(ContractError) as raised:
            work_units.merge_preview({**session, "worktree": None})
        self.assertEqual(raised.exception.code, "work_unit_merge_missing")

    def test_only_confirmed_push_and_merge_reflogs_reset_a_notice_never_reset_or_fetch(self):
        self.assertEqual(work_units.completed_operations("HEAD@{date}\treset: moving to HEAD~1\ta\norigin/main@{date}\tfetch origin: fast-forward\tb"), [])
        self.assertEqual(len(work_units.completed_operations("origin/main@{date}\tupdate by push\ta\nHEAD@{date}\tmerge feature: Fast-forward\tb")), 2)

    def test_real_repository_push_evidence_and_reset_distinction(self):
        before = work_units.default_branch_evidence(self.root)
        self.assertEqual((before["branch"], before["onDefaultBranch"], before["operations"]), ("main", True, []))
        self.git("init", "--bare", str(self.base / "remote.git"))
        self.git("remote", "add", "origin", str(self.base / "remote.git"))
        self.git("push", "-u", "origin", "main")
        pushed = work_units.default_branch_evidence(self.root)
        self.assertEqual(before["key"], pushed["key"])
        self.assertEqual(len(pushed["operations"]), 1)
        self.git("reset", "--soft", "HEAD")
        self.assertEqual(work_units.default_branch_evidence(self.root)["operations"], pushed["operations"])
        self.git("checkout", "-b", "feature")
        (self.root / "file").write_text("feature")
        self.git("commit", "-am", "feature")
        self.assertFalse(work_units.default_branch_evidence(self.root)["onDefaultBranch"])
        self.git("checkout", "main")
        self.git("merge", "feature")
        self.assertGreater(len(work_units.default_branch_evidence(self.root)["operations"]), len(pushed["operations"]))
        # A detached checkout or a folder outside Git gives no evidence, so nothing is inferred.
        self.git("checkout", "--detach")
        self.assertIsNone(work_units.default_branch_evidence(self.root))
        outside = self.base / "plain"
        outside.mkdir()
        self.assertIsNone(work_units.default_branch_evidence(outside))


if __name__ == "__main__":
    unittest.main()
