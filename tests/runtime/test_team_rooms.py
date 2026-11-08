"""Conductor rooms and the working conductors' project room: membership, claims, change notices and status.

Work-area domains, domain rooms and the common agent were removed (Human decision 2026-11-05, message 67c80d43).
"""
from __future__ import annotations

import runtime_test_home  # noqa: F401  Isolate runtime records from the real home.

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import messages as messages_cli
from conductor import rooms
from execution import team_context
from execution.prompts import PromptParts
from storage import paths as runtime_paths
from storage import team_messages


class Runtime:
    runtime_paths = runtime_paths


class TeamRoomTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.project = Path(self.temporary.name).resolve()
        binding = runtime_paths.resolve(self.project, create=True)
        self.runtime_root, self.agents = Path(binding["runtimeRoot"]), Path(binding["agentsRoot"])
        self.main_ui = self.agent("main-ui", "main", "codex")
        self.main_plugin = self.agent("main-plugin", "main", "claude")
        # A finished conductor with no running performer and no claim is not working now.
        self.main_old = self.agent("main-old", "main", "claude", status="completed")
        self.work_ui = self.agent("work-ui", "work", "codex", parent="main-ui")
        self.work_ui2 = self.agent("work-ui2", "work", "claude", parent="main-ui", status="completed")
        self.work_plugin = self.agent("work-plugin", "work", "codex", parent="main-plugin")

    def agent(self, agent_id, role, provider, *, parent=None, status="running", run_id="run-1"):
        run = self.agents / agent_id / "runs" / run_id
        run.mkdir(parents=True, exist_ok=True)
        (self.agents / agent_id / "session.json").write_text(json.dumps(
            {"agentId": agent_id, "role": role, "provider": provider, "model": provider + "-model", "projectRoot": str(self.project)}))
        state = {"agentId": agent_id, "runId": run_id, "role": role, "provider": provider, "status": status,
                 "acceptedAt": f"2026-10-29T00:00:{len(list(self.agents.iterdir())):02d}Z", "statePath": str(run / "state.json")}
        if parent:
            state.update(parentAgentId=parent, workProfile="workLight")
        (run / "state.json").write_text(json.dumps(state))
        return state

    def cli(self, *arguments, state=None):
        environment = {key: value for key, value in os.environ.items() if key != team_messages.PARENT_STATE_ENV}
        if state is not None:
            environment[team_messages.PARENT_STATE_ENV] = state["statePath"]
        output = io.StringIO()
        with mock.patch.dict(os.environ, environment, clear=True), contextlib.redirect_stdout(output):
            messages_cli.main([*arguments, "--project-root", str(self.project)])
        return json.loads(output.getvalue())

    def relay(self, state):
        return team_context.relay(self.runtime_root, self.agents, team_context.run_identity(state))

    def inbox(self, agent_id):
        return team_messages.read_messages(self.runtime_root, agent_id)

    def test_a_conductor_room_holds_the_conductor_and_the_performers_it_dispatched(self):
        self.assertEqual(rooms.team_of(self.agents, "work-ui"), "main-ui")
        self.assertEqual(rooms.team_of(self.agents, "main-ui"), "main-ui")
        self.assertEqual(rooms.members(self.agents, "main-ui"), ["main-ui", "work-ui", "work-ui2"])
        peers = self.cli("peers", state=self.work_ui)
        self.assertEqual((peers["room"], peers["roomKind"], peers["lead"]), ("main-ui", "session", "main-ui"))
        self.cli("post", "--message", "UI 필드 확정 @work-ui2", state=self.work_ui)
        [outcome] = self.relay(self.work_ui)
        self.assertEqual((outcome["room"], sorted(outcome["delivered"]), outcome["mentions"]), ("main-ui", ["main-ui", "work-ui2"], ["work-ui2"]))
        # A direct message between performers stays in the conductor's room; the conductor receives a summary copy.
        self.cli("send", "--to", "work-ui2", "--message", "id, title, done", state=self.work_ui)
        self.relay(self.work_ui)
        entries = self.cli("room", "--room", "main-ui")["entries"]
        self.assertEqual([entry["kind"] for entry in entries], ["room-post", "room-direct"])
        self.assertTrue(any(value.get("cc") and value["ccTo"] == "work-ui2" for value in self.inbox("main-ui")))

    def test_the_project_room_holds_only_the_conductors_working_now(self):
        self.assertEqual(rooms.members(self.agents, "project"), ["main-plugin", "main-ui"])
        # A finished conductor whose performer still runs is working.
        self.agent("work-old", "work", "codex", parent="main-old")
        self.assertEqual(rooms.members(self.agents, "project"), ["main-old", "main-plugin", "main-ui"])
        peers = self.cli("peers", state=self.main_ui)
        self.assertEqual(sorted(item["agentId"] for item in peers["conductors"]), ["main-old", "main-plugin"])
        self.assertNotIn("conductors", self.cli("peers", state=self.work_ui))

    def test_claims_that_overlap_are_reported_to_both_conductors(self):
        claimed = self.cli("claim", "--paths", "extension/static/js/chat.js", "--intent", "채팅 화면 수정", state=self.main_ui)
        self.assertEqual((claimed["status"], claimed["overlaps"]), ("outbox", []))
        self.relay(self.main_ui)
        preview = self.cli("claim", "--paths", "extension/static/js/", "--intent", "정적 파일 정리", state=self.main_plugin)
        self.assertEqual([item["by"] for item in preview["overlaps"]], ["main-ui"], "the overlap shows before it is recorded")
        [outcome] = self.relay(self.main_plugin)
        self.assertIn("id", outcome["conflict"])
        for conductor in ("main-ui", "main-plugin"):
            [notice] = [value for value in self.inbox(conductor) if value.get("entryKind") == "conflict"]
            self.assertTrue(notice["mentioned"], conductor)
            self.assertIn("Work claims overlap", notice["text"])
        entries = self.cli("room", "--room", "project")["entries"]
        self.assertEqual([entry["kind"] for entry in entries], ["claim", "claim", "conflict"])
        self.assertEqual(entries[2]["sessions"], ["main-plugin", "main-ui"])
        self.assertNotIn("domainId", entries[0])

    def test_a_change_notice_reaches_in_full_the_conductors_whose_claims_it_touches(self):
        self.agent("main-docs", "main", "codex")
        self.cli("claim", "--paths", "extension/src/protocol", "--intent", "프로토콜 화면 연결", state=self.main_ui)
        self.relay(self.main_ui)
        self.cli("change", "--paths", "extension/src/protocol/messages.ts", "--message", "TeamRoomSummary에 kind 추가", state=self.main_plugin)
        [outcome] = self.relay(self.main_plugin)
        self.assertEqual(outcome["affected"], ["main-ui"])
        [ui] = [value for value in self.inbox("main-ui") if value.get("entryKind") == "change"]
        [docs] = [value for value in self.inbox("main-docs") if value.get("entryKind") == "change"]
        self.assertEqual((ui["mentioned"], docs["mentioned"]), (True, False))
        self.assertIn("Paths: extension/src/protocol/messages.ts", ui["text"])
        self.assertIn("from conductor `main-plugin`", ui["text"])

    def test_claims_are_released_by_their_own_conductor_or_the_user(self):
        self.cli("claim", "--paths", "docs/a.md", "--intent", "문서", state=self.main_ui)
        [claimed] = self.relay(self.main_ui)
        self.cli("release", "--claim", claimed["id"], state=self.main_plugin)
        [denied] = self.relay(self.main_plugin)
        self.assertEqual((denied["status"], denied["code"]), ("rejected", "claim_release_denied"))
        board = {item["conductor"]: item for item in self.cli("status", state=self.main_ui)["status"]}
        self.assertEqual([claim["id"] for claim in board["main-ui"]["claims"]], [claimed["id"]])
        self.assertEqual((board["main-ui"]["performers"], board["main-ui"]["working"]), (2, ["work-ui"]))
        self.cli("release", "--all", state=self.main_ui)
        [released] = self.relay(self.main_ui)
        self.assertEqual(released["released"], [claimed["id"]])
        self.assertEqual({item["conductor"]: item["claims"] for item in rooms.status(self.runtime_root, self.agents)}["main-ui"], [])
        # The user releases a stale claim by id.
        self.cli("claim", "--paths", "docs/b.md", "--intent", "문서", state=self.main_plugin)
        [stale] = self.relay(self.main_plugin)
        self.assertEqual(self.cli("release", "--claim", stale["id"], "--actor", "human")["released"], [stale["id"]])

    def test_only_conductors_use_the_project_room(self):
        self.assertEqual(self.cli("claim", "--paths", "a", "--intent", "x", state=self.work_ui)["error"]["code"], "conductor_required")
        self.assertEqual(self.cli("room", "--room", "project", state=self.work_ui)["error"]["code"], "conductor_required")
        self.assertEqual(self.cli("claim", "--paths", "../outside", "--intent", "x", state=self.main_ui)["error"]["code"], "claim_path_invalid")
        self.assertEqual(self.cli("claim", "--paths", "/etc/passwd", "--intent", "x", state=self.main_ui)["error"]["code"], "claim_path_invalid")

    def test_conductors_talking_directly_are_kept_in_the_project_room(self):
        self.cli("send", "--to", "main-plugin", "--message", "프로토콜 변경 순서 맞춰요", state=self.main_ui)
        self.relay(self.main_ui)
        [entry] = self.cli("room", "--room", "project")["entries"]
        self.assertEqual((entry["kind"], entry["to"]), ("room-direct", "main-plugin"))

    def test_the_user_lists_the_project_room_first_and_conductor_rooms(self):
        self.cli("post", "--message", "UI", state=self.work_ui)
        self.relay(self.work_ui)
        self.cli("post", "--room", "project", "--message", "전체 공유", state=self.main_plugin)
        self.relay(self.main_plugin)
        listed = self.cli("rooms")["rooms"]
        self.assertEqual([(item["room"], item["kind"]) for item in listed], [("project", "project"), ("main-ui", "session")])
        self.assertEqual(listed[0]["lastFrom"], "main-plugin")
        project = self.cli("room", "--room", "project")
        self.assertEqual([item["conductor"] for item in project["status"]], ["main-plugin", "main-ui"])

    def test_a_conductors_turn_carries_the_project_room_only_while_another_conductor_works(self):
        parts = team_context.prepare(Runtime, self.project, self.main_ui, 1, PromptParts("FIXED", "DYNAMIC"))
        self.assertIn("Other conductors are working in this project now", parts.fixed)
        self.assertIn("<agent-factory-project-status>", parts.dynamic)
        self.assertIn("- conductor `main-plugin` working, 1/1 performers working", parts.dynamic)
        for removed in ("domain", "common agent"):
            self.assertNotIn(removed, parts.fixed)
        performer = team_context.prepare(Runtime, self.project, self.work_ui, 1, PromptParts("FIXED", "DYNAMIC"))
        self.assertNotIn("Other conductors are working", performer.fixed)
        self.assertNotIn("<agent-factory-project-status>", performer.dynamic)
        # Alone, a conductor's turn carries no project room.
        self.agent("main-plugin", "main", "claude", status="completed")
        self.agent("work-plugin", "work", "codex", parent="main-plugin", status="completed")
        alone = team_context.prepare(Runtime, self.project, self.main_ui, 1, PromptParts("FIXED", "DYNAMIC"))
        self.assertNotIn("Other conductors are working", alone.fixed)
        self.assertNotIn("<agent-factory-project-status>", alone.dynamic)


if __name__ == "__main__":
    unittest.main()
