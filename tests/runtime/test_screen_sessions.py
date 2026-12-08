"""The Main session list the Agent sidebar and its restore list read (`screen.py sessions`, runtime/screen/sessions.py)."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import runtime_test_home  # noqa: F401  Isolate all runtime writes from the real home.
from screen import sessions, store
from storage import paths as runtime_paths
from storage.files import atomic_write_json

PLUGIN = Path(__file__).resolve().parents[2]


def load_exec():
    spec = importlib.util.spec_from_file_location("exec_screen_sessions", PLUGIN / "scripts" / "exec.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SessionListTests(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="af-screen-sessions-")
        self.addCleanup(directory.cleanup)
        self.runtime = load_exec()
        self.project = Path(directory.name) / "project"
        self.project.mkdir()
        binding = runtime_paths.resolve(self.project, create=True)
        self.agents = Path(binding["agentsRoot"])
        self.location = store.locate(self.project)

    def session(self, agent_id: str, role: str = "main", **fields):
        (self.agents / agent_id / "runs").mkdir(parents=True, exist_ok=True)
        atomic_write_json(self.agents / agent_id / "session.json", {
            "agentId": agent_id, "role": role, "provider": "codex", "projectRoot": str(self.project), "sessionId": None,
            **fields})

    def add_run(self, agent_id: str, text: str, conversation: str | None = None, status: str | None = "completed",
                role: str = "main") -> str:
        session = {"role": role, "maxAttempts": 1, **({"conversationId": conversation} if conversation else {})}
        prepared = self.runtime.create_run(project_root=self.project, agent_id=agent_id, actor="human",
                                           request=text.encode(), session=session)
        path = Path(prepared["statePath"])
        if status:
            self.runtime.mark_terminal(path, status)
        time.sleep(0.002)  # Run ids sort by time.
        return path.parent.name

    def listed(self):
        return {entry["agentId"]: entry for entry in sessions.sessions(self.project)["sessions"]}

    def test_lists_main_sessions_with_state_and_first_requests(self):
        self.session("main-empty", model="gpt-x")
        self.session("main-one")
        first = self.add_run("main-one", "first question")
        self.add_run("main-one", "second")
        self.add_run("main-one", "third")
        self.add_run("main-one", "fourth")
        self.session("work-one", role="work")
        self.add_run("work-one", "helper task", role="work", status=None)
        listed = self.listed()
        self.assertEqual(sorted(listed), ["main-empty", "main-one"], "only Main sessions are listed")
        self.assertEqual({key: listed["main-empty"][key] for key in ("model", "runCount", "active", "waiting", "lastActivity",
                                                                     "requests", "workingHelpers")},
                         {"model": "gpt-x", "runCount": 0, "active": False, "waiting": False, "lastActivity": None,
                          "requests": [], "workingHelpers": 0})
        one = listed["main-one"]
        self.assertEqual((one["runCount"], one["active"], one["waiting"]), (4, False, False))
        # The first runs only, oldest first, in the form `screen.py conversations` gives them.
        self.assertEqual([item["request"] for item in one["requests"]], ["first question", "second", "third"])
        self.assertEqual(one["requests"][0]["runId"], first)
        self.assertTrue(all(set(item) == {"runId", "taskMode", "goalMode", "request"} for item in one["requests"]))
        snapshot = store.read(self.location.path("agent", "main-one"))
        self.assertEqual(one["lastActivity"], snapshot["latestRun"]["updatedAt"])

    def test_running_and_waiting_sessions(self):
        self.session("main-run")
        self.add_run("main-run", "running", status=None)
        self.session("main-ask")
        self.add_run("main-ask", "asks", status="needs-human-decision")
        listed = self.listed()
        self.assertEqual((listed["main-run"]["active"], listed["main-run"]["waiting"]), (True, False))
        self.assertEqual((listed["main-ask"]["active"], listed["main-ask"]["waiting"]), (False, True))

    def test_first_requests_follow_the_current_conversation(self):
        self.session("main-one")
        self.add_run("main-one", "old topic")
        self.session("main-one", conversationId="conv-b", conversationStartedAt=store.timestamp())
        self.add_run("main-one", "new topic", conversation="conv-b")
        self.assertEqual([item["request"] for item in self.listed()["main-one"]["requests"]], ["new topic"])
        # A conversation reset with no run yet: the newest conversation's first runs.
        self.add_run("main-one", "new follow-up", conversation="conv-b")
        self.session("main-one", conversationId="conv-c", conversationStartedAt=store.timestamp())
        self.assertEqual([item["request"] for item in self.listed()["main-one"]["requests"]], ["new topic", "new follow-up"])

    def test_counts_working_helpers(self):
        self.session("main-one")
        self.add_run("main-one", "asks for help")
        self.session("work-busy", role="work")
        self.add_run("work-busy", "busy", role="work", status=None)
        self.session("work-done", role="work")
        self.add_run("work-done", "done", role="work")
        shown = {"helpers": {"main-one": {"work-busy": 1, "work-done": 2, "work-missing": 3}}}
        with mock.patch.object(sessions, "_project", return_value=shown):
            self.assertEqual(self.listed()["main-one"]["workingHelpers"], 1)

    def test_names_the_conductor_chat_a_session_joined(self):
        self.session("main-chat")
        self.session("main-single")
        shown = {"owners": {"chats": [{"primary": "main-chat", "joined": ["main-single"], "owners": []}]}}
        with mock.patch.object(sessions, "_project", return_value=shown):
            listed = self.listed()
        self.assertEqual(listed["main-single"]["joinedChat"], "main-chat")
        self.assertNotIn("joinedChat", listed["main-chat"])

    def test_the_index_gives_what_a_full_read_gives(self):
        """Performance D1: the session and first-run facts kept in `.sessions-index.json` give the same list as reading
        every record, also after a session, a run or a conversation changes."""
        def unindexed():
            with mock.patch.object(store, "index_chain_safe", return_value=False):
                return sessions.sessions(self.project)

        def compare():
            indexed = sessions.sessions(self.project)
            self.assertEqual(indexed, unindexed())
            again = sessions.sessions(self.project)  # From the index.
            self.assertEqual(again, indexed)
            return indexed

        with mock.patch.object(store, "RACY_NS", 0):  # Files written just now count as settled.
            self.session("main-one", model="gpt-x")
            self.add_run("main-one", "first question")
            self.session("work-one", role="work")
            self.add_run("work-one", "helper task", role="work")
            compare()
            index = json.loads((self.location.screen_root / sessions.INDEX).read_text(encoding="utf-8"))
            self.assertEqual(sorted(index["entries"]), ["r:main-one", "s:main-one", "s:work-one"])
            self.add_run("main-one", "second")
            self.session("main-two")
            self.assertEqual([item["request"] for item in compare()["sessions"][0]["requests"]],
                             ["first question", "second"])
            self.session("main-one", model="gpt-y", conversationId="conv-b", conversationStartedAt=store.timestamp())
            self.add_run("main-one", "new topic", conversation="conv-b")
            listed = {entry["agentId"]: entry for entry in compare()["sessions"]}
            self.assertEqual((listed["main-one"]["model"], [item["request"] for item in listed["main-one"]["requests"]]),
                             ("gpt-y", ["new topic"]))
            self.session("work-one", role="main")  # A role change is read again.
            self.assertIn("work-one", {entry["agentId"] for entry in compare()["sessions"]})

    def test_a_file_changed_just_before_its_read_is_read_again(self):
        self.session("main-one", model="gpt-x")
        sessions.sessions(self.project)
        index = json.loads((self.location.screen_root / sessions.INDEX).read_text(encoding="utf-8")) \
            if (self.location.screen_root / sessions.INDEX).exists() else {"entries": {}}
        self.assertNotIn("s:main-one", index["entries"], "a session written within RACY_NS is not kept")

    def test_command_prints_the_list(self):
        self.session("main-one")
        self.add_run("main-one", "question")
        output = subprocess.run([sys.executable, str(PLUGIN / "scripts" / "screen.py"), "sessions",
                                 "--project-root", str(self.project)], capture_output=True, text=True, check=True,
                                env={**os.environ})
        document = json.loads(output.stdout)
        self.assertEqual((document["schemaVersion"], document["kind"]), (1, "screen-sessions"))
        self.assertEqual([entry["agentId"] for entry in document["sessions"]], ["main-one"])


if __name__ == "__main__":
    unittest.main()
