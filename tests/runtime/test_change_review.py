"""Accepting or reverting one run's change to a file or hunk (design-main-chat 29.6), in a temporary Git repository."""
from __future__ import annotations

import runtime_test_home  # noqa: F401 - imported for its side effect: isolates the runtime home

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from execution.conversation import change_review, checkpoints, run_changes
from storage import paths as runtime_paths

NOW = "2026-12-21T00:00:00Z"


def git(repository, *arguments):
    return subprocess.run(["git", "-C", str(repository), *arguments], capture_output=True, text=True, check=True).stdout


class ChangeReviewTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.project = Path(self.temporary.name).resolve()
        git(self.project, "init", "-q")
        (self.project / "a.txt").write_text("".join(f"line {n}\n" for n in range(1, 21)))
        (self.project / "keep.txt").write_text("keep\n")
        git(self.project, "add", ".")
        git(self.project, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
        self.head = git(self.project, "rev-parse", "HEAD").strip()
        self.agents = Path(runtime_paths.resolve(self.project, create=True)["agentsRoot"])

    def run_changing(self, run, change):
        directory = self.agents / "agent-one" / "runs" / run
        directory.mkdir(parents=True)
        state = {"agentId": "agent-one", "runId": run, "status": "running", "statePath": str(directory / "state.json")}
        (directory / "state.json").write_text(json.dumps(state))
        checkpoints.capture(state, {"projectRoot": str(self.project)})
        change()
        checkpoints.capture_after(state)
        return directory

    def two_hunks(self):
        lines = (self.project / "a.txt").read_text().splitlines(keepends=True)
        lines[1] = "LINE 2\n"
        lines[17] = "LINE 18\n"
        (self.project / "a.txt").write_text("".join(lines))

    def review(self, directory, path, decision, hunk=None):
        return run_changes.review(directory, path, decision=decision, hunk=hunk, now=NOW)

    def test_hunks_split_the_runs_change_like_git(self):
        directory = self.run_changing("run-1", self.two_hunks)
        found = self.review(directory, "a.txt", None)["hunks"]
        self.assertEqual([(item["afterStart"], item["afterLines"]) for item in found], [(1, 1), (17, 1)])

    def test_reverting_one_hunk_keeps_the_other_and_is_recorded(self):
        directory = self.run_changing("run-2", self.two_hunks)
        result = self.review(directory, "a.txt", "revert", hunk=1)
        self.assertEqual(result["status"], "reverted")
        text = (self.project / "a.txt").read_text()
        self.assertIn("LINE 2\n", text)
        self.assertIn("line 18\n", text)
        accepted = self.review(directory, "a.txt", "accept", hunk=0)
        self.assertEqual(accepted["status"], "accepted")
        listed = {row["path"]: row for row in run_changes.changes(directory)["files"]}
        self.assertEqual(listed["a.txt"]["review"], {"hunks": {"1": "reverted", "0": "accepted"}})
        record = json.loads((directory / change_review.REVIEW_FILE).read_text())
        self.assertEqual([(item["decision"], item.get("hunk"), item["status"]) for item in record["decisions"]],
                         [("revert", 1, "reverted"), ("accept", 0, "accepted")])
        # The user's history and refs are never touched.
        self.assertEqual(git(self.project, "rev-parse", "HEAD").strip(), self.head)

    def test_reverting_a_whole_file_restores_added_and_deleted_files(self):
        def change():
            (self.project / "new.txt").write_text("new\n")
            (self.project / "keep.txt").unlink()
            os.chmod(self.project / "a.txt", 0o755)
        directory = self.run_changing("run-3", change)
        self.assertEqual(self.review(directory, "new.txt", "revert")["status"], "reverted")
        self.assertFalse((self.project / "new.txt").exists())
        self.assertEqual(self.review(directory, "keep.txt", "revert")["status"], "reverted")
        self.assertEqual((self.project / "keep.txt").read_text(), "keep\n")
        self.assertEqual(self.review(directory, "a.txt", "revert")["status"], "reverted")
        self.assertFalse(os.access(self.project / "a.txt", os.X_OK))
        self.assertEqual(self.review(directory, "keep.txt", "revert")["status"], "unchanged")
        self.assertEqual(run_changes.changes(directory)["files"][0]["review"]["decision"], "reverted")

    def test_a_later_change_elsewhere_is_kept_while_the_runs_change_is_taken_back(self):
        directory = self.run_changing("run-4", self.two_hunks)
        text = (self.project / "a.txt").read_text().replace("line 10\n", "line ten, edited later\n")
        (self.project / "a.txt").write_text(text)
        result = self.review(directory, "a.txt", "revert")
        self.assertEqual((result["status"], result.get("merged")), ("reverted", True))
        self.assertEqual((self.project / "a.txt").read_text(),
                         "".join(f"line {n}\n" for n in range(1, 21)).replace("line 10\n", "line ten, edited later\n"))

    def test_an_overlapping_later_change_stops_with_the_conflict_and_writes_nothing(self):
        directory = self.run_changing("run-5", self.two_hunks)
        later = (self.project / "a.txt").read_text().replace("LINE 2\n", "LINE 2, edited again\n")
        (self.project / "a.txt").write_text(later)
        result = self.review(directory, "a.txt", "revert", hunk=0)
        self.assertEqual((result["status"], result["reason"]), ("conflict", "overlap"))
        self.assertIn("<<<<<<< current", result["merged"])
        self.assertEqual((self.project / "a.txt").read_text(), later)
        record = json.loads((directory / change_review.REVIEW_FILE).read_text())["decisions"][-1]
        self.assertEqual(record["status"], "conflict")
        self.assertNotIn("merged", record)
        # A conflict is not a decision: the file stays unreviewed.
        self.assertNotIn("review", run_changes.changes(directory)["files"][0])

    def test_a_running_run_and_an_unchanged_file_cannot_be_reviewed(self):
        directory = self.agents / "agent-one" / "runs" / "run-6"
        directory.mkdir(parents=True)
        state = {"agentId": "agent-one", "runId": "run-6", "status": "running", "statePath": str(directory / "state.json")}
        checkpoints.capture(state, {"projectRoot": str(self.project)})
        with self.assertRaisesRegex(ValueError, "has not ended"):
            self.review(directory, "a.txt", "revert")
        checkpoints.capture_after(state)
        with self.assertRaisesRegex(ValueError, "did not change"):
            self.review(directory, "keep.txt", "accept")

    def test_exec_changes_review_is_refused_inside_an_agent_run(self):
        self.run_changing("run-7", self.two_hunks)
        script = Path(__file__).resolve().parents[2] / "scripts" / "exec.py"
        base = [sys.executable, str(script), "changes", "--project-root", str(self.project), "--agent", "agent-one",
                "--run-id", "run-7", "--path", "a.txt"]
        hunks = json.loads(subprocess.run([*base, "--hunks"], capture_output=True, text=True, check=True).stdout)
        self.assertEqual(len(hunks["hunks"]), 2)
        environment = {**os.environ, "AGENT_FACTORY_PARENT_STATE": str(self.project / "state.json")}
        refused = subprocess.run([*base, "--review", "revert"], capture_output=True, text=True, env=environment)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("change_review_invalid", refused.stdout)
        done = json.loads(subprocess.run([*base, "--review", "revert", "--hunk", "0"], capture_output=True, text=True,
                                         check=True, env={key: value for key, value in os.environ.items()
                                                          if key != "AGENT_FACTORY_PARENT_STATE"}).stdout)
        self.assertEqual(done["status"], "reverted")


if __name__ == "__main__":
    unittest.main()
