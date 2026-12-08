"""File checkpoints and rewind (contract WC-cli-feature-parity F14; Human 2026-12-08 interview answer 5).

Every run stores a snapshot in the project's runtime storage; the user's repository is only read."""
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
from adapters import claude as claude_adapter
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
        (self.project / ".git" / "info" / "exclude").write_text("excluded.log\n")
        binding = runtime_paths.resolve(self.project, create=True)
        self.agents, self.runtime = Path(binding["agentsRoot"]), Path(binding["runtimeRoot"])

    def run_state(self, agent, run, provider="codex", conversation="conversation-1"):
        directory = self.agents / agent / "runs" / run
        directory.mkdir(parents=True)
        session = self.agents / agent / "session.json"
        if not session.exists():
            session.write_text(json.dumps({"agentId": agent, "provider": provider, "projectRoot": str(self.project),
                                           "sessionId": "s-1", "claude": "claude", "conversationId": conversation}))
        state = {"agentId": agent, "runId": run, "status": "completed", "statePath": str(directory / "state.json"),
                 "conversationId": conversation}
        (directory / "state.json").write_text(json.dumps(state))
        (directory / "request.md").write_text(f"question {run}")
        (directory / "result.md").write_text(f"answer {run}")
        return state

    def finished_run(self, agent, run, change, provider="antigravity"):
        state = self.run_state(agent, run, provider)
        checkpoints.capture(state, {"projectRoot": str(self.project)})
        change()
        checkpoints.capture_after(state)
        return state

    def cli(self, command, *arguments):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            rewind_cli.main([command, *arguments, "--project-root", str(self.project)])
        return json.loads(output.getvalue())

    def rewind(self, *arguments):
        return self.cli("files", *arguments)

    def user_repository(self):
        """Everything of the user's repository a checkpoint must leave alone."""
        objects = sorted(str(path.relative_to(self.project / ".git" / "objects"))
                         for path in (self.project / ".git" / "objects").rglob("*") if path.is_file())
        return ((self.project / ".git" / "index").read_bytes(), git(self.project, "for-each-ref"),
                git(self.project, "log", "--all", "--oneline"), git(self.project, "status", "--porcelain=v1", "--ignored"), objects)

    def test_snapshots_live_in_runtime_storage_and_never_touch_the_users_repository(self):
        (self.project / "a.txt").write_text("user work in progress\n")
        (self.project / "excluded.log").write_text("excluded by info/exclude\n")
        before = self.user_repository()
        state = self.finished_run("main-x", "run-1", lambda: (self.project / "b.txt").write_text("added\n"))
        record = checkpoints.read(Path(state["statePath"]).parent)
        store = Path(record["repositories"][0]["store"])
        self.assertTrue(store.is_relative_to(self.runtime / "checkpoints"), store)
        self.assertNotIn("refs/agent-factory", git(self.project, "for-each-ref"))
        # Only b.txt was added since the run started; the status line changed, nothing else of Git did.
        index, refs, log, _status, objects = self.user_repository()
        self.assertEqual((index, refs, log, objects), before[:3] + before[4:])
        tree = subprocess.run(["git", "--git-dir", str(store), "ls-tree", "-r", "--name-only", record["repositories"][0]["after"]],
                              capture_output=True, text=True, check=True).stdout.split()
        self.assertEqual(sorted(tree), [".gitignore", "a.txt", "b.txt", "keep.txt"], "Ignored and excluded files stay out")

    def test_the_store_reads_the_repositorys_objects_and_a_rewind_refuses_a_pruned_one(self):
        state = self.finished_run("main-x", "run-1", lambda: (self.project / "a.txt").write_text("changed\n"))
        store = Path(checkpoints.read(Path(state["statePath"]).parent)["repositories"][0]["store"])
        self.assertEqual((store / "objects" / "info" / "alternates").read_text().strip(), str(self.project / ".git" / "objects"))
        # a.txt's original content is a committed blob: the store holds no copy of it.
        blob = git(self.project, "rev-parse", "HEAD:a.txt").strip()
        self.assertFalse((store / "objects" / blob[:2] / blob[2:]).exists())
        # The user rewrites history and prunes it: the checkpoint can no longer bring a.txt back, and nothing changes.
        (self.project / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
        result = self.rewind("--agent", "main-x", "--to-run", "run-1", "--apply")
        self.assertEqual(result["error"]["code"], "rewind_checkpoint_missing")
        self.assertIn("a.txt", result["error"]["message"])
        self.assertEqual((self.project / "a.txt").read_text(), "changed\n")

    def test_snapshot_rewind_restores_only_paths_the_agents_runs_changed(self):
        def first():
            (self.project / "a.txt").write_text("changed by run 1\n")
            (self.project / "b.txt").write_text("added by run 1\n")
        self.finished_run("main-x", "run-1", first)
        self.finished_run("main-x", "run-2", lambda: (self.project / "c.txt").write_text("added by run 2\n"))
        # The user's own edit and an ignored file are not the agent's changes.
        (self.project / "keep.txt").write_text("user edit\n")
        (self.project / "ignored.txt").write_text("ignored\n")
        before = self.user_repository()
        preview = self.rewind("--agent", "main-x", "--to-run", "run-1")
        self.assertEqual((preview["mode"], preview["applied"], preview["conflicts"]), ("snapshot", False, []))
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
        # The state before the rewind is kept in the runtime store, so the rewind itself can be undone.
        safety = applied["safety"][0]
        shown = subprocess.run(["git", "--git-dir", safety["store"], "show", f"{safety['commit']}:b.txt"],
                               capture_output=True, text=True, check=True).stdout
        self.assertEqual(shown, "added by run 1\n")
        self.assertEqual(self.user_repository()[1:3], before[1:3], "No ref or commit of the user's repository changed")
        self.assertTrue(applied["rewindId"].startswith("rewind-"))

    def test_a_path_changed_again_after_the_agents_last_run_is_a_conflict_and_stays(self):
        def first():
            (self.project / "a.txt").write_text("changed by run 1\n")
            (self.project / "b.txt").write_text("added by run 1\n")
        self.finished_run("main-x", "run-1", first)
        # Another session edits a.txt after the run ended.
        (self.project / "a.txt").write_text("edited by another session\n")
        preview = self.rewind("--agent", "main-x", "--to-run", "run-1")
        self.assertEqual([item["path"] for item in preview["files"]], ["b.txt"])
        self.assertEqual(preview["conflicts"], [{"path": "a.txt", "change": "M"}])
        self.rewind("--agent", "main-x", "--to-run", "run-1", "--apply")
        self.assertEqual((self.project / "a.txt").read_text(), "edited by another session\n")
        self.assertFalse((self.project / "b.txt").exists())

    def test_checkpoint_rewinds_files_and_conversation_and_undo_puts_both_back(self):
        self.finished_run("main-x", "run-1", lambda: (self.project / "a.txt").write_text("run 1\n"))
        self.finished_run("main-x", "run-2", lambda: (self.project / "a.txt").write_text("run 2\n"))
        session_path = self.agents / "main-x" / "session.json"
        preview = self.cli("checkpoint", "--agent", "main-x", "--to-run", "run-2")
        self.assertEqual((preview["applied"], preview["files"]["files"], preview["conversation"]["undoneRuns"]),
                         (False, [{"path": "a.txt", "change": "M"}], ["run-2"]))
        self.assertEqual(json.loads(session_path.read_text())["conversationId"], "conversation-1", "A preview changes nothing")
        applied = self.cli("checkpoint", "--agent", "main-x", "--to-run", "run-2", "--apply")
        self.assertEqual((self.project / "a.txt").read_text(), "run 1\n")
        session = json.loads(session_path.read_text())
        self.assertNotEqual(session["conversationId"], "conversation-1")
        self.assertIsNone(session["sessionId"])
        undo = self.cli("undo", "--agent", "main-x", "--rewind-id", applied["rewindId"])
        self.assertEqual((undo["applied"], undo["files"]["files"], undo["conversation"]["restorable"]),
                         (False, [{"path": "a.txt", "change": "M"}], True))
        self.assertEqual((self.project / "a.txt").read_text(), "run 1\n", "An undo preview changes nothing")
        done = self.cli("undo", "--agent", "main-x", "--rewind-id", applied["rewindId"], "--apply")
        self.assertTrue(done["conversation"]["restored"])
        self.assertEqual((self.project / "a.txt").read_text(), "run 2\n")
        session = json.loads(session_path.read_text())
        self.assertEqual((session["conversationId"], session["sessionId"]), ("conversation-1", "s-1"))
        self.assertNotIn("forkFrom", session)
        self.assertEqual(self.cli("undo", "--agent", "main-x", "--rewind-id", applied["rewindId"])["error"]["code"],
                         "rewind_already_undone")

    def test_undo_keeps_files_changed_since_and_a_conversation_continued_since(self):
        self.finished_run("main-x", "run-1", lambda: (self.project / "a.txt").write_text("run 1\n"))
        self.finished_run("main-x", "run-2", lambda: ((self.project / "a.txt").write_text("run 2\n"),
                                                      (self.project / "b.txt").write_text("run 2\n")))
        applied = self.cli("checkpoint", "--agent", "main-x", "--to-run", "run-2", "--apply")
        (self.project / "a.txt").write_text("edited after the rewind\n")
        conversation = json.loads((self.agents / "main-x" / "session.json").read_text())["conversationId"]
        run = self.agents / "main-x" / "runs" / "run-3"
        run.mkdir()
        (run / "state.json").write_text(json.dumps({"agentId": "main-x", "runId": "run-3", "status": "completed",
                                                    "conversationId": conversation}))
        done = self.cli("undo", "--agent", "main-x", "--rewind-id", applied["rewindId"], "--apply")
        self.assertEqual((done["files"]["files"], done["files"]["conflicts"]),
                         ([{"path": "b.txt", "change": "A"}], [{"path": "a.txt", "change": "M"}]))
        self.assertEqual(((self.project / "a.txt").read_text(), (self.project / "b.txt").read_text()),
                         ("edited after the rewind\n", "run 2\n"))
        self.assertEqual(done["conversation"], {"restorable": False, "reason": "sent_since"})

    def test_checkpoint_refuses_a_question_outside_the_current_conversation(self):
        self.finished_run("main-x", "run-1", lambda: None)
        session_path = self.agents / "main-x" / "session.json"
        session_path.write_text(json.dumps({**json.loads(session_path.read_text()), "conversationId": "conversation-2"}))
        preview = self.cli("checkpoint", "--agent", "main-x", "--to-run", "run-1")
        self.assertEqual(preview["conversation"]["error"]["code"], "edit_target_stale")
        self.assertEqual(self.cli("checkpoint", "--agent", "main-x", "--to-run", "run-1", "--apply")["error"]["code"],
                         "edit_target_stale")

    def test_claude_runs_store_a_snapshot_too(self):
        state = self.run_state("main-c", "run-1", provider="claude")
        with mock.patch("execution.goals.prepare_command_goal"), mock.patch.object(claude_adapter, "validate"):
            claude_adapter.prepare({"projectRoot": str(self.project)}, state, {})
        checkpoints.record_native(state, "claude", "message-1")
        self.assertEqual(checkpoints.read(Path(state["statePath"]).parent)["kind"], "snapshot",
                         "The snapshot also covers shell-command changes, so it is kept")

    def test_records_from_before_the_store_are_still_restored_from_the_repository(self):
        state = self.run_state("main-x", "run-1")
        commit = git(self.project, "commit-tree", git(self.project, "write-tree").strip(), "-m", "old").strip()
        ref = "refs/agent-factory/checkpoints/main-x/run-1/before"
        git(self.project, "update-ref", ref, commit)
        (Path(state["statePath"]).parent / "checkpoint.json").write_text(json.dumps(
            {"schemaVersion": 1, "kind": "snapshot", "repositories": [{"path": str(self.project), "ref": ref, "commit": commit}]}))
        (self.project / "a.txt").write_text("changed\n")
        self.rewind("--agent", "main-x", "--to-run", "run-1", "--apply")
        self.assertEqual((self.project / "a.txt").read_text(), "original\n")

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
        self.assertEqual(self.cli("undo", "--agent", "main-x", "--rewind-id", "../x")["error"]["code"], "rewind_target_invalid")
        busy = self.run_state("main-y", "run-1")
        checkpoints.capture(busy, {"projectRoot": str(self.project)})
        Path(busy["statePath"]).write_text(json.dumps({**busy, "status": "running"}))
        self.assertEqual(self.rewind("--agent", "main-y", "--to-run", "run-1")["error"]["code"], "rewind_agent_busy")

    def test_only_the_latest_runs_keep_checkpoints(self):
        with mock.patch.object(checkpoints, "KEEP_RUNS", 2):
            for number in range(1, 5):
                state = self.run_state("main-x", f"run-{number}")
                checkpoints.capture(state, {"projectRoot": str(self.project)})
        store = checkpoints.read(Path(state["statePath"]).parent)["repositories"][0]["store"]
        refs = subprocess.run(["git", "--git-dir", store, "for-each-ref", "--format=%(refname)"],
                              capture_output=True, text=True, check=True).stdout.split()
        self.assertEqual(sorted(ref.split("/")[-2] for ref in refs if "/checkpoints/" in ref), ["run-3", "run-4"])


if __name__ == "__main__":
    unittest.main()
