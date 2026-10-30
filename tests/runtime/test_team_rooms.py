"""Domain rooms and the conductors' project room: membership, handover, claims, change notices, signals, status."""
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
from conductor import domains, rooms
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
        self.ui = domains.create(self.runtime_root, "확장 UI", "human", "test")["domainId"]
        self.plugin = domains.create(self.runtime_root, "플러그인 런타임", "human", "test")["domainId"]
        self.main_ui = self.agent("main-ui", "main", "codex")
        self.main_plugin = self.agent("main-plugin", "main", "claude")
        self.main_common = self.agent("main-common", "main", "claude", status="completed")
        self.work_ui = self.agent("work-ui", "work", "codex", parent="main-ui")
        self.work_ui2 = self.agent("work-ui2", "work", "claude", parent="main-ui", status="completed")
        self.work_plugin = self.agent("work-plugin", "work", "codex", parent="main-plugin")
        self.label("main-ui", self.ui)
        self.label("main-plugin", self.plugin)
        self.label("main-common", domains.COMMON_ID)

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

    def label(self, agent_id, domain_id):
        domains.label_conductor(self.runtime_root, agent_id, "human", "test", domain_id=domain_id)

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

    def test_a_domain_room_holds_its_conductor_and_the_performers_it_dispatched(self):
        self.assertEqual(rooms.team_of(self.agents, "work-ui"), self.ui)
        self.assertEqual(rooms.members(self.agents, self.ui), ["main-ui", "work-ui", "work-ui2"])
        peers = self.cli("peers", state=self.work_ui)
        self.assertEqual((peers["room"], peers["roomKind"], peers["lead"]), (self.ui, "domain", "main-ui"))
        self.cli("post", "--message", "UI 필드 확정 @work-ui2", state=self.work_ui)
        [outcome] = self.relay(self.work_ui)
        self.assertEqual((outcome["room"], sorted(outcome["delivered"]), outcome["mentions"]), (self.ui, ["main-ui", "work-ui2"], ["work-ui2"]))
        # A direct message between performers stays in the domain room; the conductor receives a summary copy.
        self.cli("send", "--to", "work-ui2", "--message", "id, title, done", state=self.work_ui)
        self.relay(self.work_ui)
        entries = self.cli("room", "--room", self.ui)["entries"]
        self.assertEqual([entry["kind"] for entry in entries], ["room-post", "room-direct"])
        self.assertTrue(any(value.get("cc") and value["ccTo"] == "work-ui2" for value in self.inbox("main-ui")))

    def test_a_handover_to_a_new_session_keeps_one_domain_room(self):
        self.cli("post", "--message", "before the handover", state=self.work_ui)
        self.relay(self.work_ui)
        self.agent("main-ui", "main", "codex", status="completed")
        successor = self.agent("main-ui-c2", "main", "claude")
        self.label("main-ui-c2", self.ui)
        worker = self.agent("work-ui3", "work", "claude", parent="main-ui-c2")
        self.assertEqual(rooms.team_of(self.agents, "work-ui3"), self.ui)
        self.assertEqual(rooms.lead(self.agents, self.ui), "main-ui-c2", "the working session leads")
        self.cli("post", "--message", "after the handover", state=worker)
        self.relay(worker)
        self.assertEqual([entry["text"] for entry in self.cli("room", "--room", self.ui)["entries"]],
                         ["before the handover", "after the handover"])
        self.assertIsNone(rooms.signal_shared_domain(self.runtime_root, self.agents, successor["agentId"]),
                          "the earlier session stopped, so this is a handover, not two conductors")

    def test_a_domain_room_includes_what_its_conductor_session_kept_before_the_label(self):
        solo = self.agent("main-docs", "main", "codex")
        worker = self.agent("work-docs", "work", "claude", parent="main-docs")
        self.cli("post", "--message", "before the label", state=worker)
        self.relay(worker)
        self.assertEqual([item["room"] for item in self.cli("rooms")["rooms"]], ["main-docs"])
        docs = domains.create(self.runtime_root, "문서 관리", "human", "test")["domainId"]
        self.label("main-docs", docs)
        self.cli("post", "--message", "after the label", state=worker)
        self.relay(worker)
        self.assertEqual([entry["text"] for entry in self.cli("room", "--room", docs)["entries"]], ["before the label", "after the label"])
        [listed] = self.cli("rooms")["rooms"]
        self.assertEqual((listed["room"], listed["kind"], listed["name"], listed["entries"]), (docs, "domain", "문서 관리", 2))
        self.assertEqual(solo["agentId"], "main-docs")

    def test_claims_that_overlap_across_domains_are_reported_to_both_conductors_and_the_common_one(self):
        claimed = self.cli("claim", "--paths", "extension/static/js/chat.js", "--intent", "채팅 화면 수정", state=self.main_ui)
        self.assertEqual((claimed["status"], claimed["overlaps"]), ("outbox", []))
        self.relay(self.main_ui)
        preview = self.cli("claim", "--paths", "extension/static/js/", "--intent", "정적 파일 정리", state=self.main_plugin)
        self.assertEqual([item["domainId"] for item in preview["overlaps"]], [self.ui], "the overlap shows before it is recorded")
        [outcome] = self.relay(self.main_plugin)
        self.assertEqual(outcome["conflict"]["earlier"], 0)
        for conductor in ("main-ui", "main-plugin", "main-common"):
            [notice] = [value for value in self.inbox(conductor) if value.get("entryKind") == "conflict"]
            self.assertTrue(notice["mentioned"], conductor)
            self.assertIn("Work claims overlap", notice["text"])
        entries = self.cli("room", "--room", "project")["entries"]
        self.assertEqual([entry["kind"] for entry in entries], ["claim", "claim", "conflict"])
        self.assertEqual(entries[2]["domains"], sorted([self.ui, self.plugin]))
        # A repeated overlap between the same two domains is counted for the common-domain conductor.
        self.cli("claim", "--paths", "extension/static/js/chat.js", "--intent", "again", state=self.main_plugin)
        [again] = self.relay(self.main_plugin)
        self.assertEqual(again["conflict"]["earlier"], 1)

    def test_a_change_notice_reaches_in_full_the_conductors_whose_claims_it_touches(self):
        self.cli("claim", "--paths", "extension/src/protocol", "--intent", "프로토콜 화면 연결", state=self.main_ui)
        self.relay(self.main_ui)
        self.cli("change", "--paths", "extension/src/protocol/messages.ts", "--message", "TeamRoomSummary에 kind 추가", state=self.main_plugin)
        [outcome] = self.relay(self.main_plugin)
        self.assertEqual(outcome["affected"], ["main-ui"])
        [ui] = [value for value in self.inbox("main-ui") if value.get("entryKind") == "change"]
        [common] = [value for value in self.inbox("main-common") if value.get("entryKind") == "change"]
        self.assertEqual((ui["mentioned"], common["mentioned"]), (True, False))
        self.assertIn("Paths: extension/src/protocol/messages.ts", ui["text"])

    def test_claims_are_released_by_their_own_domain_or_the_user(self):
        self.cli("claim", "--paths", "docs/a.md", "--intent", "문서", state=self.main_ui)
        [claimed] = self.relay(self.main_ui)
        self.cli("release", "--claim", claimed["id"], state=self.main_plugin)
        [denied] = self.relay(self.main_plugin)
        self.assertEqual((denied["status"], denied["code"]), ("rejected", "claim_release_denied"))
        board = {item["domainId"]: item for item in self.cli("status", state=self.main_ui)["status"]}
        self.assertEqual([claim["id"] for claim in board[self.ui]["claims"]], [claimed["id"]])
        self.cli("release", "--all", state=self.main_ui)
        [released] = self.relay(self.main_ui)
        self.assertEqual(released["released"], [claimed["id"]])
        self.assertEqual(rooms.status(self.runtime_root, self.agents)[1]["claims"], [])
        # The user releases a stale claim by id.
        self.cli("claim", "--paths", "docs/b.md", "--intent", "문서", state=self.main_plugin)
        [stale] = self.relay(self.main_plugin)
        self.assertEqual(self.cli("release", "--claim", stale["id"], "--actor", "human")["released"], [stale["id"]])

    def test_only_labeled_conductors_use_the_project_room(self):
        self.assertEqual(self.cli("claim", "--paths", "a", "--intent", "x", state=self.work_ui)["error"]["code"], "conductor_domain_required")
        unlabeled = self.agent("main-solo", "main", "codex")
        self.assertEqual(self.cli("room", "--room", "project", state=unlabeled)["error"]["code"], "conductor_domain_required")
        self.assertEqual(self.cli("room", "--room", "project", state=self.work_ui)["error"]["code"], "conductor_domain_required")
        self.assertEqual(self.cli("claim", "--paths", "../outside", "--intent", "x", state=self.main_ui)["error"]["code"], "claim_path_invalid")
        self.assertEqual(self.cli("claim", "--paths", "/etc/passwd", "--intent", "x", state=self.main_ui)["error"]["code"], "claim_path_invalid")
        self.assertEqual(rooms.team_of(self.agents, "main-solo"), "main-solo", "an unlabeled conductor keeps its session room")

    def test_conductors_talking_directly_are_kept_in_the_project_room(self):
        self.cli("send", "--to", "main-plugin", "--message", "프로토콜 변경 순서 맞춰요", state=self.main_ui)
        self.relay(self.main_ui)
        [entry] = self.cli("room", "--room", "project")["entries"]
        self.assertEqual((entry["kind"], entry["to"]), ("room-direct", "main-plugin"))

    def test_two_conductor_sessions_working_in_one_domain_raise_one_boundary_signal(self):
        self.agent("main-ui-c3", "main", "claude")
        self.label("main-ui-c3", self.ui)
        signal = rooms.signal_shared_domain(self.runtime_root, self.agents, "main-ui-c3")
        self.assertEqual(sorted(signal["delivered"]), ["main-common", "main-plugin", "main-ui", "main-ui-c3"])
        [notice] = [value for value in self.inbox("main-common") if value.get("entryKind") == "signal"]
        self.assertTrue(notice["mentioned"])
        self.assertIn("divided wrongly", notice["text"])
        self.assertIsNone(rooms.signal_shared_domain(self.runtime_root, self.agents, "main-ui-c3"), "said once")

    def test_the_user_lists_the_project_room_first_and_domain_rooms_by_name(self):
        self.cli("post", "--message", "UI", state=self.work_ui)
        self.relay(self.work_ui)
        self.cli("post", "--room", "project", "--message", "전체 공유", state=self.main_plugin)
        self.relay(self.main_plugin)
        listed = self.cli("rooms")["rooms"]
        self.assertEqual([(item["room"], item["kind"]) for item in listed], [("project", "project"), (self.ui, "domain")])
        self.assertEqual(listed[1]["name"], "확장 UI")
        self.assertEqual((listed[0]["lastFrom"], listed[0]["lastFromName"]), ("main-plugin", "플러그인 런타임"))
        project = self.cli("room", "--room", "project")
        self.assertEqual([item["name"] for item in project["status"]], ["공통", "플러그인 런타임", "확장 UI"])

    def test_a_conductors_turn_carries_its_role_the_status_board_and_common_duties(self):
        parts = team_context.prepare(Runtime, self.project, self.main_ui, 1, PromptParts("FIXED", "DYNAMIC"))
        self.assertIn("You are the conductor of the 확장 UI domain", parts.fixed)
        self.assertNotIn("Your domain is the common domain", parts.fixed)
        self.assertIn("<agent-factory-project-status>", parts.dynamic)
        self.assertIn("- 확장 UI: conductor `main-ui` working", parts.dynamic)
        common = team_context.prepare(Runtime, self.project, self.main_common, 1, PromptParts("FIXED", "DYNAMIC"))
        self.assertIn("Your domain is the common domain", common.fixed)
        performer = team_context.prepare(Runtime, self.project, self.work_ui, 1, PromptParts("FIXED", "DYNAMIC"))
        self.assertNotIn("You are the conductor", performer.fixed)
        self.assertNotIn("<agent-factory-project-status>", performer.dynamic)


if __name__ == "__main__":
    unittest.main()
