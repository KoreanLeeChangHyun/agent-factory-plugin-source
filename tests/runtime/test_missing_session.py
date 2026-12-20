"""A chat bound to a session whose runtime directory was removed (Human 2026-12-06, b74a0a48).

The attached chat showed `required file was not found: .../session.json`, `agent was not found` and a raw
`FileNotFoundError` for `.dispatch.lock` from the same missing session. Every command a chat runs on open or reset
reports the one code `agent_not_found` instead, creates nothing for the missing session, and keeps the other
failures (a damaged session, an unreadable store) as they were.
"""
from __future__ import annotations

import runtime_test_home  # noqa: F401  Isolate all runtime subprocesses from the real home.

import importlib.util
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "exec.py"


def load_module():
    # `exec.py worktree` passes its own module (`sys.modules[__name__]`) to the worktree command.
    spec = importlib.util.spec_from_file_location("missing_session_exec", SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load exec runtime")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class MissingSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.module = load_module()
        self.addCleanup(sys.modules.pop, "missing_session_exec", None)
        capability = mock.patch.object(self.module.native_codex, "inspect_capabilities",
            return_value={"submit": {"goal": True, "worktrees": True}, "send": {"goal": True}, "diagnostic": None})
        capability.start()
        self.addCleanup(capability.stop)
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        with mock.patch.object(self.module, "spawn_worker", return_value=123), mock.patch.object(self.module, "emit") as emit:
            for agent in ("main-kept", "main-gone"):
                self.module.submit(self.module.parse_args([
                    "submit", "--project-root", str(self.root), "--agent", agent, "--role", "main",
                    "--message", "earlier conversation", "--codex", sys.executable]), True)
                self.module.mark_terminal(Path(emit.call_args.args[0]["statePath"]), "completed")
        self.agents = self.module.agent_directory(self.root, "main-kept").parent

    def run_cli(self, *argv: str) -> tuple[int, dict]:
        from storage import files as runtime_storage
        output = io.StringIO()
        with mock.patch.object(self.module, "emit", side_effect=lambda value: runtime_storage.emit(value, output)):
            code = self.module.main([argv[0], "--project-root", str(self.root), *argv[1:]])
        return code, json.loads(output.getvalue().strip().splitlines()[-1])

    def test_removed_session_reports_one_code_and_creates_nothing(self) -> None:
        kept = self.module.session_file(self.root, "main-kept").read_bytes()
        shutil.rmtree(self.agents / "main-gone")
        for argv in (("capabilities", "--agent", "main-gone"), ("reset-conversation", "--agent", "main-gone"),
                     ("worktree", "--agent", "main-gone", "status"), ("goal", "--agent", "main-gone", "get"),
                     ("compact-conversation", "--agent", "main-gone")):
            with self.subTest(command=argv[0]):
                code, response = self.run_cli(*argv)
                self.assertNotEqual(code, 0)
                self.assertEqual(response["error"]["code"], "agent_not_found", response)
                self.assertNotIn("Errno", response["error"]["message"])
                # No lock file, worktree record or empty session directory is created for the missing session.
                self.assertFalse((self.agents / "main-gone").exists())
        # The other session's records stay as they were and it still answers.
        self.assertEqual(self.module.session_file(self.root, "main-kept").read_bytes(), kept)
        code, response = self.run_cli("capabilities", "--agent", "main-kept")
        self.assertEqual(code, 0, response)

    def test_damaged_session_and_unreadable_store_keep_their_own_errors(self) -> None:
        # A session directory without session.json is not a deleted session (a reservation or damage): not agent_not_found.
        (self.agents / "main-gone" / "session.json").unlink()
        with self.assertRaises(self.module.ContractError) as raised:
            self.module.load_session(self.root, "main-gone")
        self.assertEqual(raised.exception.code, "file_not_found")
        # Without the project's agent store the absence is not proven either (layout or permission failure).
        with mock.patch.object(self.module, "agent_directory", return_value=self.root / "elsewhere" / "agents" / "main-x"):
            self.assertEqual(self.module.require_agent(self.root, "main-x"), self.root / "elsewhere" / "agents" / "main-x")

    def test_reset_of_an_existing_session_still_works(self) -> None:
        code, response = self.run_cli("reset-conversation", "--agent", "main-kept")
        self.assertEqual(code, 0, response)
        self.assertEqual(response["kind"], "conversation-reset")


if __name__ == "__main__":
    unittest.main()
