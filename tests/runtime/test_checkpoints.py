"""File checkpoints and rewind (contract WC-cli-feature-parity F14): Claude wraps its own, others use Git snapshots."""
from __future__ import annotations

import runtime_test_home  # noqa: F401  Isolate runtime records from the real home.

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import rewind as rewind_cli
from execution import checkpoints
from storage import paths as runtime_paths


def git(repository, *arguments):
    return subprocess.run(["git", "-C", str(repository), *arguments], capture_output=True, text=True, check=True).stdout


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.project = Path(self.temporary.name).resolve()
        git(self.project, "init", "-q")
        (self.project / "a.txt").write_text("original\n")
        (self.project / "keep.txt").write_text("keep\n")
        (self.project / ".gitignore").write_text("ignored.txt\n")
        git(self.project, "add", ".")
        git(self.project, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
        self.agents = Path(runtime_paths.resolve(self.project, create=True)["agentsRoot"])

    def run_state(self, agent, run, provider="codex"):
        directory = self.agents / agent / "runs" / run
        directory.mkdir(parents=True)
        (self.agents / agent / "session.json").write_text(json.dumps(
            {"agentId": agent, "provider": provider, "projectRoot": str(self.project), "sessionId": "s-1", "claude": "claude"}))
        state = {"agentId": agent, "runId": run, "status": "completed", "statePath": str(directory / "state.json")}
        (directory / "state.json").write_text(json.dumps(state))
        return state

    def rewind(self, *arguments):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            rewind_cli.main(["files", *arguments, "--project-root", str(self.project)])
        return json.loads(output.getvalue())

    def test_snapshot_rewind_restores_only_paths_the_agents_runs_changed(self):
        index = (self.project / ".git" / "index").read_bytes()
        first = self.run_state("main-x", "run-1")
        checkpoints.capture(first, {"projectRoot": str(self.project)})
        (self.project / "a.txt").write_text("changed by run 1\n")
        (self.project / "b.txt").write_text("added by run 1\n")
        checkpoints.capture_after(first)
        second = self.run_state("main-x", "run-2")
        checkpoints.capture(second, {"projectRoot": str(self.project)})
        (self.project / "c.txt").write_text("added by run 2\n")
        checkpoints.capture_after(second)
        # The user's own edit and an ignored file are not the agent's changes.
        (self.project / "keep.txt").write_text("user edit\n")
        (self.project / "ignored.txt").write_text("ignored\n")
        self.assertEqual((self.project / ".git" / "index").read_bytes(), index, "Checkpoints never touch the user's index")
        preview = self.rewind("--agent", "main-x", "--to-run", "run-1")
        self.assertEqual((preview["mode"], preview["applied"]), ("snapshot", False))
        self.assertEqual(sorted((item["path"], item["change"]) for item in preview["files"]),
                         [("a.txt", "M"), ("b.txt", "A"), ("c.txt", "A")])
        self.assertEqual((self.project / "a.txt").read_text(), "changed by run 1\n", "A preview changes nothing")
        applied = self.rewind("--agent", "main-x", "--to-run", "run-1", "--apply")
        self.assertTrue(applied["applied"])
        self.assertEqual((self.project / "a.txt").read_text(), "original\n")
        self.assertFalse((self.project / "b.txt").exists())
        self.assertFalse((self.project / "c.txt").exists())
        self.assertEqual((self.project / "keep.txt").read_text(), "user edit\n")
        self.assertTrue((self.project / "ignored.txt").exists())
        # The state before the rewind is kept, so the rewind itself can be undone.
        safety = applied["safety"][0]
        self.assertEqual(git(self.project, "show", f"{safety['commit']}:b.txt"), "added by run 1\n")
        self.assertIn(safety["ref"], git(self.project, "for-each-ref", "--format=%(refname)"))
        self.assertEqual(git(self.project, "diff", "--cached", "--name-only"), "")

    def test_claude_rewind_wraps_its_own_checkpoints(self):
        state = self.run_state("main-c", "run-1", provider="claude")
        checkpoints.record_native(state, "claude", "message-1")
        requests = []

        def run(command, *, input, **_kwargs):
            request = json.loads(input)
            requests.append((command, request))
            response = {"canRewind": True, "filesChanged": [str(self.project / "a.txt")]}
            return subprocess.CompletedProcess(command, 0, json.dumps({"type": "control_response", "response": {
                "subtype": "success", "request_id": request["request_id"], "response": response}}) + "\n", "")
        with mock.patch.object(rewind_cli.subprocess, "run", side_effect=run):
            preview = self.rewind("--agent", "main-c", "--to-run", "run-1")
            applied = self.rewind("--agent", "main-c", "--to-run", "run-1", "--apply")
        self.assertEqual((preview["mode"], preview["files"]), ("native", [{"path": "a.txt"}]))
        self.assertTrue(applied["applied"])
        self.assertIn("Write and Edit", applied["limitation"])
        subtypes = [(request["request"]["subtype"], request["request"].get("dry_run", False), request["request"]["user_message_id"])
                    for _, request in requests]
        self.assertEqual(subtypes, [("rewind_files", True, "message-1"), ("rewind_files", True, "message-1"),
                                    ("rewind_files", False, "message-1")])
        command = requests[0][0]
        self.assertEqual(command[command.index("--resume") + 1], "s-1")
        self.assertNotIn("--model", command, "A rewind starts no model turn")

    def test_rewind_refuses_unknown_runs_busy_agents_and_runs_without_a_checkpoint(self):
        self.run_state("main-x", "run-1")
        self.assertEqual(self.rewind("--agent", "main-x", "--to-run", "run-1")["error"]["code"], "rewind_checkpoint_missing")
        self.assertEqual(self.rewind("--agent", "main-x", "--to-run", "run-9")["error"]["code"], "rewind_target_invalid")
        self.assertEqual(self.rewind("--agent", "../x", "--to-run", "run-1")["error"]["code"], "rewind_target_invalid")
        busy = self.run_state("main-y", "run-1")
        checkpoints.capture(busy, {"projectRoot": str(self.project)})
        Path(busy["statePath"]).write_text(json.dumps({**busy, "status": "running"}))
        self.assertEqual(self.rewind("--agent", "main-y", "--to-run", "run-1")["error"]["code"], "rewind_agent_busy")

    def test_only_the_latest_runs_keep_checkpoints(self):
        with mock.patch.object(checkpoints, "KEEP_RUNS", 2):
            for number in range(1, 5):
                checkpoints.capture(self.run_state("main-x", f"run-{number}"), {"projectRoot": str(self.project)})
        refs = git(self.project, "for-each-ref", "--format=%(refname)").split()
        self.assertEqual(sorted(ref.split("/")[-2] for ref in refs if "/checkpoints/" in ref), ["run-3", "run-4"])


if __name__ == "__main__":
    unittest.main()
