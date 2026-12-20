"""Provider question cards, task lists and per-answer change review for Claude, Codex and Antigravity
(design-main-chat 29, docs/skills/design-main-chat/references/questions-todos-changes.md)."""
from __future__ import annotations

import runtime_test_home  # noqa: F401 - imported for its side effect: isolates the runtime home

import base64
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from adapters.antigravity.events import Events as AgyEvents
from adapters.claude import control as claude_control
from adapters.codex import control as codex_control
from adapters.plan_progress import plan_progress
from execution.conversation import checkpoints, run_changes
from execution.providers import permissions
from screen import events as screen_events
from storage import paths as runtime_paths
from storage.errors import ContractError
from test_permission_modes import Collector, prepared_run

QUESTIONS = [{"question": "Which color do you prefer?", "header": "Color", "multiSelect": False,
              "options": [{"label": "Red", "description": "Warm"}, {"label": "Blue", "description": "Cool"}]},
             {"question": "Which sizes?", "header": "Size", "multiSelect": True,
              "options": [{"label": "S"}, {"label": "M"}, {"label": "L"}]}]


def answer_later(state, decision, answers=None):
    """Play the Human: answer the run's first open request from another thread, as `exec.py permission` does."""
    directory = Path(state["statePath"]).parent

    def respond():
        for _ in range(200):
            pending = permissions.pending(directory)
            if pending:
                permissions.respond(directory, state["agentId"], state["runId"], pending[0]["id"], decision, None,
                                    directory, True, answers)
                return
            time.sleep(0.02)
    thread = threading.Thread(target=respond)
    thread.start()
    return thread


class TaskListTests(unittest.TestCase):
    def test_every_provider_list_becomes_items_with_three_statuses(self):
        claude = plan_progress([{"content": "Read", "activeForm": "Reading", "status": "completed"},
                                {"content": "Edit", "activeForm": "Editing", "status": "in_progress"}])
        self.assertEqual(claude["items"], [{"text": "Read", "status": "completed", "activeForm": "Reading"},
                                           {"text": "Edit", "status": "in_progress", "activeForm": "Editing"}])
        codex = plan_progress([{"step": "Plan", "status": "inProgress"}, {"step": "Ship", "status": "pending"}])
        self.assertEqual(codex["items"], [{"text": "Plan", "status": "in_progress"}, {"text": "Ship", "status": "pending"}])
        agy = plan_progress([{"title": "Step A", "status": "done"}, {"title": "Step B", "status": "in_progress"}])
        self.assertEqual((agy["completed"], agy["total"], agy["current"]), (1, 2, "Step B"))
        self.assertEqual([item["status"] for item in agy["items"]], ["completed", "in_progress"])
        self.assertEqual(len(plan_progress([{"content": "x" * 900, "status": "pending"}])["items"][0]["text"]), 300)

    def test_antigravity_update_steps_is_the_task_list_not_an_activity(self):
        """Shape recorded from agy 1.6.1 on 2026-12-20 (`update_steps` with `steps: [{title, status}]`)."""
        events = AgyEvents()
        events.translate({"event": "init", "conversation_id": "eb17c413-fcd0-4a9b-b0c7-97b4414730e2", "init": {}})
        step = {"step_type": "tool", "step_index": 3, "tool_name": "update_steps",
                "tool_info": {"parameters": {"steps": [{"status": "done", "title": "Step A"},
                                                       {"status": "pending", "title": "Step B"}]}}}
        self.assertEqual(events.translate({"event": "step_update", "step_update": {**step, "state": "ACTIVE"}}), [])
        done = events.translate({"event": "step_update", "step_update": {**step, "state": "DONE"}})
        self.assertEqual(done, [{"type": "plan.progress", "completed": 1, "total": 2,
                                 "items": [{"text": "Step A", "status": "completed"}, {"text": "Step B", "status": "pending"}]}])
        self.assertEqual(screen_events.normalize(done[0])[0]["items"], done[0]["items"])


class QuestionTests(unittest.TestCase):
    def test_questions_are_normalized_for_the_question_card(self):
        normalized = permissions.normalize_questions(QUESTIONS)
        self.assertEqual(normalized[0], {"id": "1", "header": "Color", "text": "Which color do you prefer?",
                                         "options": [{"label": "Red", "description": "Warm"},
                                                     {"label": "Blue", "description": "Cool"}],
                                         "multiSelect": False, "secret": False})
        self.assertTrue(normalized[1]["multiSelect"])
        self.assertIsNone(permissions.normalize_questions([]))
        self.assertIsNone(permissions.normalize_questions([{"question": " "}]))
        self.assertEqual(permissions.normalize_answers({"1": ["Blue"], "2": "S", "9": ["x"], "3": []}, normalized),
                         {"1": ["Blue"], "2": ["S"]})

    def test_claude_ask_user_question_returns_the_answers_keyed_by_question_text(self):
        with tempfile.TemporaryDirectory() as root:
            state, session = prepared_run(root, "claude-question", "bypassPermissions")
            emitted = Collector()
            approvals = claude_control.Approvals(permissions.Broker(state, session, "claude", emitted))
            request = {"subtype": "can_use_tool", "tool_name": "AskUserQuestion", "requires_user_interaction": True,
                       "input": {"questions": QUESTIONS}, "tool_use_id": "toolu_1"}
            thread = answer_later(state, "answer", {"1": ["Blue"], "2": ["S", "L"]})
            response = approvals.answer(request)
            thread.join()
            self.assertEqual(response, {"behavior": "allow", "updatedInput": {
                "questions": QUESTIONS, "answers": {"Which color do you prefer?": "Blue", "Which sizes?": "S, L"}}})
            asked = next(event for event in emitted if event["type"] == "permission.requested")["request"]
            self.assertEqual((asked["kind"], asked["category"], asked["choices"]), ("question", "question", ["answer", "decline"]))
            self.assertEqual(asked["title"], "Color")
            resolved = next(event for event in emitted if event["type"] == "permission.resolved")
            self.assertEqual(resolved["answers"], {"1": ["Blue"], "2": ["S", "L"]})
            card = screen_events.normalize(next(event for event in emitted if event["type"] == "permission.requested"))[0]
            self.assertEqual(card["request"]["questions"][1]["text"], "Which sizes?")

            thread = answer_later(state, "decline")
            refused = approvals.answer(request)
            thread.join()
            self.assertEqual(refused, {"behavior": "deny", "message": permissions.DECLINED})

    def test_claude_interactive_launch_allows_its_question_and_task_tools(self):
        self.assertNotIn("AskUserQuestion", claude_control.DISALLOWED)
        arguments = claude_control.arguments("default", [], ["mcp__agent-factory"])
        allowed = arguments[arguments.index("--allowedTools") + 1].split(",")
        self.assertTrue({"TaskCreate", "TaskUpdate", "TaskList", "TaskGet", "mcp__agent-factory"} <= set(allowed))
        self.assertIn("AskUserQuestion", claude_control.guidance("default"))

    def test_codex_request_user_input_returns_answers_by_question_id(self):
        with tempfile.TemporaryDirectory() as root:
            state, session = prepared_run(root, "codex-question", "default", provider="codex")
            approvals = codex_control.Approvals(None, permissions.Broker(state, session, "codex", Collector()))
            params = {"threadId": "t", "turnId": "u", "itemId": "i", "isBlocking": True, "questions": [
                {"id": "color", "header": "Color", "question": "Which color?", "isOther": True, "isSecret": False,
                 "options": [{"label": "Red", "description": "Warm"}, {"label": "Blue", "description": "Cool"}]},
                {"id": "name", "header": "Name", "question": "Your name?", "options": None}]}
            thread = answer_later(state, "answer", {"color": ["Blue"]})
            self.assertEqual(approvals.questions(params),
                             {"answers": {"color": {"answers": ["Blue"]}, "name": {"answers": []}}})
            thread.join()
            thread = answer_later(state, "decline")
            self.assertEqual(approvals.questions(params), {"answers": {"color": {"answers": []}, "name": {"answers": []}}})
            thread.join()

    def test_respond_refuses_plan_answers_for_a_question_and_drops_unknown_answers(self):
        with tempfile.TemporaryDirectory() as root:
            state, session = prepared_run(root, "claude-refuse", "default")
            directory = Path(state["statePath"]).parent
            broker = permissions.Broker(state, session, "claude", Collector())
            worker = threading.Thread(target=lambda: broker.question(QUESTIONS, "AskUserQuestion"))
            worker.start()
            for _ in range(200):
                if permissions.pending(directory):
                    break
                time.sleep(0.02)
            request = permissions.pending(directory)[0]
            with self.assertRaises(ContractError):
                permissions.respond(directory, state["agentId"], state["runId"], request["id"], "allow", None, directory, True)
            permissions.respond(directory, state["agentId"], state["runId"], request["id"], "answer", None, directory, True,
                                {"1": ["Red"], "unknown": ["x"]})
            worker.join()
            decision = json.loads((directory / "permissions" / f"{request['id']}.decision.json").read_text())
            self.assertEqual(decision["answers"], {"1": ["Red"]})

    def test_antigravity_says_why_it_cannot_take_answers_during_a_run(self):
        agy = permissions.capability("antigravity")
        self.assertFalse(agy["questions"])
        self.assertIn("next message", agy["reasons"]["questions"])
        self.assertTrue(permissions.capability("claude")["questions"] and permissions.capability("codex")["questions"])


def git(repository, *arguments):
    return subprocess.run(["git", "-C", str(repository), *arguments], capture_output=True, text=True, check=True).stdout


class RunChangeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.project = Path(self.temporary.name).resolve()
        git(self.project, "init", "-q")
        (self.project / "a.txt").write_text("one\ntwo\n")
        (self.project / "gone.txt").write_text("bye\n")
        git(self.project, "add", ".")
        git(self.project, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
        self.agents = Path(runtime_paths.resolve(self.project, create=True)["agentsRoot"])

    def run_directory(self, run):
        directory = self.agents / "agent-one" / "runs" / run
        directory.mkdir(parents=True)
        state = {"agentId": "agent-one", "runId": run, "status": "running", "statePath": str(directory / "state.json")}
        (directory / "state.json").write_text(json.dumps(state))
        return state, directory

    def test_a_run_lists_its_changed_files_and_their_content_before_and_after(self):
        state, directory = self.run_directory("run-1")
        checkpoints.capture(state, {"projectRoot": str(self.project)})
        (self.project / "a.txt").write_text("one\nTWO\nthree\n")
        (self.project / "new.bin").write_bytes(b"\x00\x01\xff")
        (self.project / "gone.txt").unlink()
        # While the run goes on its "after" is the working tree.
        live = run_changes.changes(directory)
        self.assertTrue(live["available"])
        self.assertFalse(live["completed"])
        checkpoints.capture_after(state)
        (self.project / "a.txt").write_text("changed later\n")  # a later edit is not this run's
        result = run_changes.changes(directory)
        self.assertEqual({row["path"]: row for row in result["files"]}, {
            "a.txt": {"path": "a.txt", "status": "M", "additions": 2, "deletions": 1},
            "gone.txt": {"path": "gone.txt", "status": "D", "additions": 0, "deletions": 1},
            "new.bin": {"path": "new.bin", "status": "A", "binary": True}})
        self.assertEqual(run_changes.content(directory, "a.txt", "before")["content"], "one\ntwo\n")
        self.assertEqual(run_changes.content(directory, "a.txt", "after")["content"], "one\nTWO\nthree\n")
        self.assertFalse(run_changes.content(directory, "gone.txt", "after")["exists"])
        binary = run_changes.content(directory, "new.bin", "after")
        self.assertEqual((binary["binary"], base64.b64decode(binary["content"])), (True, b"\x00\x01\xff"))
        with self.assertRaises(ValueError):
            run_changes.content(directory, "../outside.txt", "before")

    def test_a_run_without_a_checkpoint_says_why(self):
        _, directory = self.run_directory("run-2")
        result = run_changes.changes(directory)
        self.assertFalse(result["available"])
        self.assertIn("no file checkpoint", result["reason"])
        (directory / "checkpoint.json").write_text(json.dumps({"schemaVersion": 1, "kind": "native", "provider": "claude"}))
        self.assertIn("provider's own checkpoint", run_changes.changes(directory)["reason"])

    def test_exec_changes_command(self):
        state, _ = self.run_directory("run-3")
        checkpoints.capture(state, {"projectRoot": str(self.project)})
        (self.project / "a.txt").write_text("one\n")
        checkpoints.capture_after(state)
        script = Path(__file__).resolve().parents[2] / "scripts" / "exec.py"
        base = [sys.executable, str(script), "changes", "--project-root", str(self.project), "--agent", "agent-one",
                "--run-id", "run-3"]
        listed = json.loads(subprocess.run(base, capture_output=True, text=True, check=True).stdout)
        self.assertEqual((listed["kind"], listed["files"]),
                         ("run-changes", [{"path": "a.txt", "status": "M", "additions": 0, "deletions": 1}]))
        before = json.loads(subprocess.run([*base, "--path", "a.txt", "--side", "before"], capture_output=True, text=True,
                                           check=True).stdout)
        self.assertEqual(before["content"], "one\ntwo\n")
        refused = subprocess.run([*base, "--path", "/etc/passwd", "--side", "before"], capture_output=True, text=True)
        self.assertNotEqual(refused.returncode, 0)

if __name__ == "__main__":
    unittest.main()
