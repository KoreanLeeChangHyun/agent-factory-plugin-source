"""Moving an idle Main conversation to another provider keeps its identity and its recorded conversation."""
import os
import shutil
import sys
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path

import runtime_test_home

from execution import provider_migration
from native_fixtures import runtime
from storage.errors import ContractError


class ProviderMigrationTests(unittest.TestCase):
    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.root = Path(self._directory.name).resolve()
        self.session = dict(agentId="main-move", role="main", projectRoot=str(self.root), sessionId="thread-old",
                            provider="claude", model="claude-opus-5-5", reasoningEffort="high", fast=False,
                            executionPolicy=runtime_test_home.policy("danger-full-access"), humanApprovalPolicy="bypass", maxAttempts=1)
        runtime.atomic_write_json(runtime.agent_directory(self.root, "main-move", create=True) / "session.json", self.session)

    def tearDown(self):
        self._directory.cleanup()

    def turn(self, request, answer, status="completed"):
        run = runtime.create_run(project_root=self.root, agent_id="main-move", actor="human", request=request.encode(),
                                 session=runtime.load_session(self.root, "main-move"))
        runtime.atomic_write(Path(run["resultPath"]), answer.encode())
        runtime.update_json(Path(run["statePath"]), Path(run["statePath"]).parent / ".state.lock", lambda value: value.update(status=status))
        return run

    def migrate(self, model="gpt-6-astra"):
        from unittest import mock
        with mock.patch("shutil.which", side_effect=lambda name: "/usr/bin/" + Path(name).name):
            return self._migrate(model)

    def _migrate(self, model):
        return provider_migration.migrate(runtime, Namespace(project_root=self.root, agent="main-move", to_model=model,
                                                             reasoning_effort="medium", authorization_reference="message:test"))

    def test_move_records_the_old_session_and_gives_the_new_one_the_verbatim_conversation(self):
        self.turn("첫 요청 <원문>", "첫 답변")
        self.turn("두 번째 요청", "두 번째 답변")
        result = self.migrate()
        self.assertEqual((result["fromProvider"], result["toProvider"], result["turns"]), ("claude", "codex", 2))
        text = Path(result["transcriptPath"]).read_text(encoding="utf-8")
        self.assertLess(text.index("첫 요청 <원문>"), text.index("첫 답변"))
        self.assertLess(text.index("첫 답변"), text.index("두 번째 요청"))
        session = runtime.load_session(self.root, "main-move")
        self.assertIsNone(session["sessionId"], "the next send starts a new provider session")
        self.assertEqual(session["model"], "gpt-6-astra")
        self.assertEqual(session["reasoningEffort"], "medium")
        self.assertEqual(session["providerHistory"][0]["fromSessionId"], "thread-old")
        self.assertEqual((session["provider"], session["backend"]), ("codex", "app-server"), "a later send without --model also uses the new provider")
        self.assertEqual(runtime.adapters.provider_for("gpt-6-astra", None, session), "codex",
                         "the cleared session no longer refuses the provider change")
        guidance = provider_migration.guidance(session)
        self.assertIn(result["transcriptPath"], guidance)
        self.assertEqual(provider_migration.guidance({**session, "sessionId": "thread-new"}), "", "only the first new-provider turn reads the record")

    def test_refusals_leave_the_conversation_unchanged(self):
        with self.assertRaises(ContractError) as same:
            self.migrate("claude-sonnet-5-5")
        self.assertEqual(same.exception.code, "migration_not_needed")
        self.turn("진행 중 요청", "", status="running")
        with self.assertRaises(ContractError) as busy:
            self.migrate()
        self.assertEqual(busy.exception.code, "session_busy")
        session = runtime.load_session(self.root, "main-move")
        self.assertEqual((session["sessionId"], session["provider"], session["model"]), ("thread-old", "claude", "claude-opus-5-5"))
        self.assertNotIn("pendingMigration", session)

    def test_move_recovers_a_removed_codex_release_from_path(self):
        from unittest import mock

        self.session["codex"] = str(self.root / "removed-release" / "codex")
        directory = runtime.agent_directory(self.root, "main-move")
        runtime.atomic_write_json(directory / "session.json", self.session)
        command = self.root / ("codex.exe" if os.name == "nt" else "codex")
        shutil.copy2(sys.executable, command)
        with mock.patch.dict(os.environ, PATH=str(self.root)):
            self._migrate("gpt-6-astra")
        self.assertEqual(runtime.load_session(self.root, "main-move")["codex"], str(command))

    def test_a_second_move_waits_until_the_first_new_session_started(self):
        self.migrate()
        with self.assertRaises(ContractError) as pending:
            self.migrate("gemini-3-pro")
        self.assertEqual(pending.exception.code, "migration_pending")


if __name__ == "__main__":
    unittest.main()
