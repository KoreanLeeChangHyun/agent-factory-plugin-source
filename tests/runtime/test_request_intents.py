"""Public CLI persistence, source binding, stale updates and completion evidence."""
import runtime_test_home  # noqa: F401
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from native_fixtures import runtime
from execution import intents
from execution.interview import normalize_question
from storage.errors import ContractError


class RequestIntentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="af-intent-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.session = {"schemaVersion": "0.1.0", "role": "main", "agentId": "main", "projectRoot": str(self.root), "maxAttempts": 1}
        self.run = runtime.create_run(project_root=self.root, agent_id="main", actor="human",
                                      request=b"Build for the team only. Which audience?", session=self.session)
        runtime.atomic_write_json(runtime.session_file(self.root, "main"), self.session)
        self.input = self.root / "input.json"
        self.base = [sys.executable, str(runtime.SCRIPT_PATH), "intent"]

    def cli(self, action, data=None, version=None, request="request-one", ok=True):
        args = self.base + [action, "--project-root", str(self.root), "--agent", "main"]
        if request:
            args += ["--request-id", request]
        if data is not None:
            self.input.write_text(json.dumps(data))
            args += ["--run-id", self.run["runId"], "--expected-revision", str(version), "--input-file", str(self.input)]
        done = subprocess.run(args, capture_output=True, text=True, timeout=15)
        self.assertEqual(done.returncode == 0, ok, done.stderr + done.stdout)
        return json.loads(done.stdout)

    def item(self, key="audience", kind="unknown", status="open", origin="agent"):
        return {"id": key, "kind": kind, "text": "Which audience?", "status": status,
                "origin": origin, "required": True,
                "source": {"runId": self.run["runId"], **({"quote": "team only"} if origin == "human" else {})}}

    def question(self):
        return {"itemId": "audience", "question": {"id": "audience-question", "current": 1, "total": 1,
            "text": "Choose an audience; access changes with this answer.", "options": [
                {"value": "team", "label": "Team", "pros": "Private", "cons": "Restricted"},
                {"value": "public", "label": "Public", "pros": "Reach", "cons": "Exposed"}], "yesNo": False}}

    def test_public_cli_question_answer_evidence_and_recovery(self):
        path = runtime.agent_directory(self.root, "main") / "intent.json"
        self.assertEqual(self.cli("show", request=None)["state"]["requests"], {})
        self.assertFalse(path.exists())
        criterion = self.item("access", "criterion", "confirmed", "human")
        created = self.cli("update", {"items": [self.item(), criterion]}, 0)
        self.assertEqual(created["state"]["revision"], 1)
        asked = self.cli("ask", self.question(), 1)
        link = asked["state"]["questions"]["audience-question"]["question"]["intent"]
        events = [json.loads(line) for line in Path(self.run["eventsPath"]).read_text().splitlines()]
        event = next(value for value in events if value.get("type") == "interview.question")
        self.assertEqual(normalize_question(event["question"])["question"]["intent"], link)
        reply = runtime.create_run(project_root=self.root, agent_id="main", actor="human", request=b"team", session=self.session)
        # Exercise send's actual answer capture, without a provider invocation.
        with runtime.file_lock(path.with_name(".intent.lock")):
            intents.receive_answer(runtime, self.root, "main", link, "team", reply["runId"])
            before = path.read_bytes()
            intents.receive_answer(runtime, self.root, "main", link, "team", reply["runId"])
            self.assertEqual(path.read_bytes(), before)
            with self.assertRaises(ContractError):
                intents.receive_answer(runtime, self.root, "main", link, "public", reply["runId"])
        record = self.cli("show")["state"]
        self.assertEqual(record["revision"], 3)
        self.assertEqual(record["items"]["audience"]["status"], "answered")
        self.assertEqual(record["questions"]["audience-question"]["answer"]["source"]["runId"], reply["runId"])
        self.assertFalse(self.cli("check", {"results": []}, 3)["check"]["reportedReady"])
        resolved = self.item(status="resolved")
        resolved["source"] = {"runId": reply["runId"], "quote": "team"}
        self.cli("update", {"items": [resolved]}, 3)
        self.cli("check", {"results": [{"itemId": "access", "status": "satisfied", "evidence": ""}]}, 4, ok=False)
        checked = self.cli("check", {"results": [{"itemId": "access", "status": "satisfied", "evidence": "Access configuration contains team members only"}]}, 4)
        self.assertTrue(checked["check"]["reportedReady"])
        parts = runtime.build_prompt_parts(agent_id="main", role="main", request_path=Path(reply["requestPath"]),
                                           result_path=Path(reply["resultPath"]), run_id=reply["runId"], request=b"team", task_mode="direct")
        self.assertIn('"request-one"', parts.dynamic)
        self.assertNotIn('"history"', parts.dynamic)
        closed = self.cli("update", {"closed": True}, 4)
        self.assertTrue(closed["state"]["closed"])
        self.assertEqual(len(closed["state"]["history"]), 7)

    def test_stale_revision_sources_and_changed_conditions(self):
        self.cli("update", {"items": [self.item()]}, 0)
        asked = self.cli("ask", self.question(), 1)
        link = asked["state"]["questions"]["audience-question"]["question"]["intent"]
        altered = self.item()
        altered["text"] = "Which department?"
        self.cli("update", {"items": [altered]}, 2)
        with self.assertRaisesRegex(ContractError, "changed"):
            intents.validate_answer(runtime, self.root, "main", link, "team")
        self.assertEqual(self.cli("update", {"items": [altered]}, 2, ok=False)["error"]["code"], "intent_stale")
        invented = self.item("invented", "constraint", "confirmed", "human")
        invented["source"]["quote"] = "User approved public release"
        self.cli("update", {"items": [invented]}, 3, ok=False)
        invented = self.item("assumption", "constraint", "confirmed")
        self.cli("update", {"items": [invented]}, 3, ok=False)
        self.assertEqual(self.cli("show")["state"]["items"]["audience"]["text"], "Which department?")

    def test_separate_requests_and_stale_check_invalidation(self):
        criterion = self.item("access", "criterion", "confirmed", "human")
        self.cli("update", {"items": [criterion]}, 0)
        self.cli("check", {"results": [{"itemId": "access", "status": "satisfied", "evidence": "checked"}]}, 1)
        self.cli("update", {"items": [criterion]}, 0, request="other-request")
        criterion["text"] = "Access also requires an allow list"
        updated = self.cli("update", {"items": [criterion]}, 1)
        self.assertFalse(updated["check"]["reportedReady"])
        self.assertEqual(updated["state"]["history"][0]["change"]["items"][0]["text"], "Which audience?")
        self.cli("update", {"closed": True}, 2, ok=False)
        self.assertEqual(self.cli("show", request="other-request")["state"]["revision"], 1)

    def test_linked_send_captures_answer_before_launch_and_rejects_stale_input(self):
        self.cli("update", {"items": [self.item()]}, 0)
        asked = self.cli("ask", self.question(), 1)
        link = asked["state"]["questions"]["audience-question"]["question"]["intent"]
        runtime.update_json(Path(self.run["statePath"]), Path(self.run["statePath"]).parent / ".state.lock",
                            lambda value: value.update(status="completed"))
        # Real submit/send validation with the external worker launch stubbed only.
        with mock.patch.object(runtime, "spawn_worker", return_value=123), mock.patch.object(runtime, "emit") as emitted:
            result = runtime.main(["send", "--project-root", str(self.root), "--agent", "main", "--message", "team",
                "--task-mode", "direct", "--intent-answer", json.dumps(link), "--dispatch-id", "dispatch-intent-answer"])
        self.assertEqual(result, 0, emitted.call_args_list)
        record = self.cli("show")["state"]
        self.assertEqual(record["questions"]["audience-question"]["answer"]["text"], "team")

    def test_concurrent_cli_updates_cannot_overwrite_a_new_revision(self):
        self.input.write_text(json.dumps({"items": [self.item()]}))
        args = self.base + ["update", "--project-root", str(self.root), "--agent", "main",
            "--request-id", "race", "--run-id", self.run["runId"], "--expected-revision", "0", "--input-file", str(self.input)]
        children = [subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(2)]
        outputs = [child.communicate(timeout=15) for child in children]
        self.assertEqual(sorted(child.returncode for child in children), [0, 2], outputs)
        record = self.cli("show", request="race")["state"]
        self.assertEqual(record["revision"], 1)
        self.assertEqual(len(record["history"]), 1)

    def test_reset_conversation_preserves_history_without_reusing_old_context(self):
        self.cli("update", {"items": [self.item()]}, 0)
        path = runtime.session_file(self.root, "main")
        runtime.update_json(path, path.parent / ".session-state.lock", lambda value: value.update(conversationId="new-conversation"))
        self.assertEqual(self.cli("show", request=None)["state"]["requests"], {})
        self.assertEqual(intents.prompt_context("main", Path(self.run["requestPath"])), "")
        self.cli("update", {"items": [self.item()]}, 1, ok=False)
        self.assertEqual(len(self.cli("show")["state"]["history"]), 1)

    def test_stale_send_fails_before_creating_a_run_or_launching_a_provider(self):
        self.cli("update", {"items": [self.item()]}, 0)
        asked = self.cli("ask", self.question(), 1)
        link = asked["state"]["questions"]["audience-question"]["question"]["intent"]
        self.cli("update", {"items": [self.item()]}, 2)
        state_path = Path(self.run["statePath"])
        runtime.update_json(state_path, state_path.parent / ".state.lock", lambda value: value.update(status="completed"))
        runs_before = list(state_path.parent.parent.iterdir())
        with mock.patch.object(runtime, "spawn_worker") as spawn, mock.patch.object(runtime, "emit") as emitted:
            result = runtime.main(["send", "--project-root", str(self.root), "--agent", "main", "--message", "team",
                "--task-mode", "direct", "--intent-answer", json.dumps(link)])
        self.assertEqual(result, 2)
        self.assertEqual(emitted.call_args.args[0]["error"]["code"], "intent_stale")
        spawn.assert_not_called()
        self.assertEqual(list(state_path.parent.parent.iterdir()), runs_before)


if __name__ == "__main__":
    unittest.main()
