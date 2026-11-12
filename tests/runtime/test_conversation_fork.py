"""Conversation forks wrap each provider's own session forking, with earlier text as the fallback (F04)."""
from __future__ import annotations

import runtime_test_home  # noqa: F401  Isolate runtime records from the real home.

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

import fork as fork_cli
import rewind as rewind_cli
from adapters.antigravity import command as agy_command
from execution import conversation_fork
from execution.prompts import PromptParts
from storage import paths as runtime_paths


def receive(body):
    return json.dumps({"event": "provider.message", "data": {"direction": "receive", "body": body}})


class ConversationForkTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.project = Path(self.temporary.name).resolve()
        binding = runtime_paths.resolve(self.project, create=True)
        self.agents = Path(binding["agentsRoot"])

    def source(self, provider, runs):
        agent = "main-source"
        directory = self.agents / agent
        directory.mkdir(parents=True)
        (directory / "session.json").write_text(json.dumps(
            {"agentId": agent, "provider": provider, "role": "main", "sessionId": "session-latest", "model": "m",
             "projectRoot": str(self.project), "reasoningEffort": "high", "conversationId": "conversation-1"}))
        for run_id, status, request, result, journal, *conversation in runs:
            run = directory / "runs" / run_id
            run.mkdir(parents=True)
            (run / "state.json").write_text(json.dumps({"agentId": agent, "runId": run_id, "status": status,
                                                        "sessionId": "session-1",
                                                        "conversationId": conversation[0] if conversation else "conversation-1"}))
            (run / "request.md").write_text(request + "\n\n[Chat proposal references; chat data, not Human text]\n{}")
            (run / "result.md").write_text(result)
            (run / "provider.jsonl").write_text("\n".join(journal) + "\n")
        return agent

    def fork(self, *arguments):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            fork_cli.main(["create", *arguments, "--project-root", str(self.project)])
        return json.loads(output.getvalue())

    def test_claude_fork_points_at_the_runs_last_main_assistant_message(self):
        journal = [receive({"type": "assistant", "uuid": "a-1", "session_id": "session-1"}),
                   receive({"type": "assistant", "uuid": "sub-1", "session_id": "session-1", "parent_tool_use_id": "t"}),
                   receive({"type": "assistant", "uuid": "a-2", "session_id": "session-1"}),
                   receive({"type": "assistant", "uuid": "other", "session_id": "session-old"})]
        source = self.source("claude", [("run-1", "completed", "Remember APPLE", "OK", journal),
                                        ("run-2", "completed", "Remember BANANA", "OK", [])])
        result = self.fork("--from-agent", source, "--from-run", "run-1", "--agent", "main-fork")
        self.assertEqual((result["mode"], result["provider"]), ("native", "claude"))
        session = json.loads((self.agents / "main-fork" / "session.json").read_text())
        self.assertIsNone(session["sessionId"])
        self.assertEqual((session["agentId"], session["model"], session["reasoningEffort"]), ("main-fork", "m", "high"))
        self.assertEqual(session["forkFrom"]["point"], {"assistantUuid": "a-2"})
        self.assertEqual((session["forkFrom"]["sessionId"], session["forkFrom"]["runId"]), ("session-1", "run-1"))
        # The source is unchanged and a native fork adds no earlier text.
        self.assertEqual(json.loads((self.agents / source / "session.json").read_text())["sessionId"], "session-latest")
        self.assertEqual(conversation_fork.history_prefix(session), "")
        self.assertIsNone(conversation_fork.pending({**session, "sessionId": "session-new"}))

    def test_codex_fork_points_at_the_runs_last_completed_turn(self):
        journal = [receive({"method": "turn/completed", "params": {"threadId": "session-1", "turn": {"id": "turn-1"}}}),
                   receive({"method": "turn/completed", "params": {"threadId": "session-1", "turn": {"id": "turn-2"}}}),
                   receive({"method": "turn/completed", "params": {"threadId": "other", "turn": {"id": "turn-x"}}})]
        source = self.source("codex", [("run-1", "completed", "Do it", "Done", journal)])
        self.assertEqual(self.fork("--from-agent", source, "--from-run", "run-1", "--agent", "main-fork")["mode"], "native")
        session = json.loads((self.agents / "main-fork" / "session.json").read_text())
        self.assertEqual(session["forkFrom"]["point"], {"turnId": "turn-2"})

    def test_provider_without_forking_gets_the_conversation_up_to_the_run_as_text(self):
        source = self.source("antigravity", [("run-1", "completed", "Remember APPLE", "Remembered APPLE", []),
                                             ("run-2", "failed", "Broken", "", []),
                                             ("run-3", "needs-human-decision", "Remember BANANA", "Which list?", []),
                                             ("run-4", "completed", "Remember CHERRY", "OK", [])])
        self.assertEqual(self.fork("--from-agent", source, "--from-run", "run-3", "--agent", "main-fork")["mode"], "history")
        session = json.loads((self.agents / "main-fork" / "session.json").read_text())
        prefix = conversation_fork.history_prefix(session)
        for text in ("Remember APPLE", "Remembered APPLE", "Remember BANANA", "Which list?"):
            self.assertIn(text, prefix)
        for text in ("Broken", "CHERRY", "Chat proposal references"):
            self.assertNotIn(text, prefix)
        state = {"responseSchemaPath": str(self.project / "schema.json"), "role": "main",
                 "statePath": str(self.agents / "main-fork" / "runs" / "run-9" / "state.json")}
        (self.project / "schema.json").write_text(json.dumps({"type": "object"}))
        full = {"schemaVersion": 1, "sandboxPolicy": {"type": "danger-full-access"}, "approvalPolicy": "never"}
        _, turns = agy_command.cli_command({**session, "agy": "agy", "executionPolicy": full}, state, PromptParts("FIXED", "NOW"))
        text = turns[-1][1]["message"]["content"][0]["text"]
        self.assertLess(text.index("Remembered APPLE"), text.index("NOW"))

    def test_fork_text_holds_only_the_fork_runs_conversation(self):
        source = self.source("antigravity", [("run-1", "completed", "Before the clear", "Old", [], "conversation-0"),
                                             ("run-2", "completed", "Remember APPLE", "OK", [])])
        self.fork("--from-agent", source, "--from-run", "run-2", "--agent", "main-fork")
        prefix = conversation_fork.history_prefix(json.loads((self.agents / "main-fork" / "session.json").read_text()))
        self.assertIn("Remember APPLE", prefix)
        self.assertNotIn("Before the clear", prefix)

    def rewind(self, *arguments):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            rewind_cli.main(["conversation", *arguments, "--project-root", str(self.project)])
        return json.loads(output.getvalue())

    def test_conversation_rewind_restarts_from_the_run_before_and_keeps_the_undone_runs(self):
        journal = lambda uuid: [receive({"type": "assistant", "uuid": uuid, "session_id": "session-1"})]
        source = self.source("claude", [("run-1", "completed", "Remember APPLE", "OK", journal("a-1")),
                                        ("run-2", "completed", "Remember BANANA", "OK", journal("a-2")),
                                        ("run-3", "completed", "Remember CHERRY", "OK", journal("a-3"))])
        preview = self.rewind("--agent", source, "--to-run", "run-3")
        self.assertEqual((preview["applied"], preview["mode"], preview["from"]["runId"], preview["undoneRuns"]),
                         (False, "native", "run-2", ["run-3"]))
        session_path = self.agents / source / "session.json"
        self.assertEqual(json.loads(session_path.read_text())["sessionId"], "session-latest", "A preview changes nothing")
        applied = self.rewind("--agent", source, "--to-run", "run-3", "--apply")
        session = json.loads(session_path.read_text())
        self.assertIsNone(session["sessionId"])
        self.assertEqual(session["conversationId"], applied["conversationId"])
        self.assertEqual((session["forkFrom"]["agentId"], session["forkFrom"]["runId"], session["forkFrom"]["point"]),
                         (source, "run-2", {"assistantUuid": "a-2"}))
        self.assertTrue((self.agents / source / "runs" / "run-3" / "state.json").is_file(), "Undone runs stay recorded")
        # Rewinding the first run of the new conversation continues from where it began.
        run = self.agents / source / "runs" / "run-4"
        run.mkdir()
        (run / "state.json").write_text(json.dumps({"agentId": source, "runId": "run-4", "status": "completed",
                                                    "sessionId": "session-2", "conversationId": session["conversationId"]}))
        again = self.rewind("--agent", source, "--to-run", "run-4", "--apply")
        self.assertEqual((again["from"]["runId"], again["undoneRuns"]), ("run-2", ["run-4"]))
        # The first run of a conversation that began fresh leaves an empty conversation.
        empty = self.rewind("--agent", source, "--to-run", "run-1", "--apply")
        self.assertEqual((empty["mode"], empty["from"]), ("empty", None))
        self.assertNotIn("forkFrom", json.loads(session_path.read_text()))

    def test_edit_replay_keeps_the_same_conversation_and_preserves_archived_runs(self):
        source = self.source("claude", [("run-1", "completed", "APPLE", "OK", []),
                                        ("run-2", "completed", "BANANA", "OK", [])])
        first = self.rewind("--agent", source, "--to-run", "run-2", "--edit-id", "edit-1", "--apply")
        path = self.agents / source / "session.json"
        before = path.read_bytes()
        self.assertEqual(self.rewind("--agent", source, "--to-run", "run-2", "--edit-id", "edit-1", "--apply"), first)
        self.assertEqual(path.read_bytes(), before, "Retry must not create another conversation")
        self.assertEqual(first["undoneRuns"], ["run-2"])
        self.assertTrue((self.agents / source / "runs" / "run-2" / "request.md").is_file())
        wrong = self.rewind("--agent", source, "--to-run", "run-1", "--edit-id", "edit-1", "--apply")
        self.assertEqual(wrong["error"]["code"], "edit_request_invalid")
        self.assertEqual(path.read_bytes(), before)
        # A second edit may change an inherited prefix. The old request cannot rewind it again.
        second = self.rewind("--agent", source, "--to-run", "run-1", "--edit-id", "edit-2", "--apply")
        self.assertNotEqual(second["conversationId"], first["conversationId"])
        after = path.read_bytes()
        stale = self.rewind("--agent", source, "--to-run", "run-2", "--edit-id", "edit-1", "--apply")
        self.assertEqual(stale["error"]["code"], "edit_request_superseded")
        self.assertEqual(path.read_bytes(), after)

    def test_only_a_finished_run_of_this_project_forks_into_a_new_agent(self):
        source = self.source("claude", [("run-1", "running", "Busy", "", []), ("run-2", "completed", "Done", "OK", [])])
        for arguments, code in ((("--from-run", "run-1", "--agent", "main-fork"), "fork_run_unfinished"),
                                (("--from-run", "run-9", "--agent", "main-fork"), "fork_run_invalid"),
                                (("--from-run", "../x", "--agent", "main-fork"), "fork_run_invalid"),
                                (("--from-run", "run-2", "--agent", source), "fork_agent_invalid"),
                                (("--from-run", "run-2", "--agent", "../escape"), "fork_agent_invalid")):
            self.assertEqual(self.fork("--from-agent", source, *arguments)["error"]["code"], code, arguments)
        self.assertEqual(self.fork("--from-agent", source, "--from-run", "run-2", "--agent", "main-fork")["mode"], "history")
        self.assertEqual(self.fork("--from-agent", source, "--from-run", "run-2", "--agent", "main-fork")["error"]["code"],
                         "fork_agent_exists")


if __name__ == "__main__":
    unittest.main()
