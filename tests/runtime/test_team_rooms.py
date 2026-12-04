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
from conductor.performers import outbox as outbox_relay
from execution import team_context
from execution.prompts import PromptParts
from storage import paths as runtime_paths
from storage import team_messages
from storage.errors import ContractError


class Runtime:
    runtime_paths = runtime_paths
    # The runs host serves the conductor layer to execution (unit P5).
    conductor_rooms = rooms
    performer_outbox = outbox_relay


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
        return outbox_relay.relay(self.runtime_root, self.agents, team_context.run_identity(state))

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

    def test_a_conductor_chat_owners_room_holds_every_owner_session_idle_ones_included(self):
        # Human decision 2026-11-10 (message e5114790): the owners of one conductor chat share a room.
        lane = self.agent("main-ui-c1", "main", "claude")
        idle = self.agent("main-ui-c2", "main", "codex", status="completed")
        self.agent("work-lane", "work", "codex", parent="main-ui-c1")
        room = rooms.owners_room("main-ui-c2")
        self.assertEqual((room, rooms.kind(room), rooms.primary_of("main-ui-c2")), ("owners-main-ui", "owners", "main-ui"))
        self.assertEqual(rooms.members(self.agents, room), ["main-ui", "main-ui-c1", "main-ui-c2"])
        self.assertIsNone(rooms.lead(self.agents, room))
        peers = self.cli("peers", state=lane)
        self.assertEqual((peers["ownersRoom"], [item["agentId"] for item in peers["owners"]]), (room, ["main-ui", "main-ui-c1", "main-ui-c2"]))
        self.assertEqual({item["agentId"]: item["status"] for item in peers["owners"]}["main-ui-c2"], "idle")
        # An owner posts with --room owners; every other owner, the idle one too, receives it, never the performers.
        posted = self.cli("post", "--room", "owners", "--message", "chat.js 세션 탭 부분 수정 중 @main-ui-c2", state=lane)
        self.assertEqual((posted["room"], posted["status"]), (room, "outbox"))
        [outcome] = self.relay(lane)
        self.assertEqual((outcome["room"], sorted(outcome["delivered"]), outcome["mentions"]), (room, ["main-ui", "main-ui-c2"], ["main-ui-c2"]))
        self.assertEqual(self.inbox("work-lane"), [])
        # A direct message between two owners of the chat is kept in the owners' room, not the project room.
        self.cli("send", "--to", "main-ui-c2", "--message", "A03, 저장 형식 바꾸셨나요?", state=lane)
        self.relay(lane)
        entries = self.cli("room", "--room", room)["entries"]
        self.assertEqual([entry["kind"] for entry in entries], ["room-post", "room-direct"])
        self.assertEqual(self.cli("room", "--room", "owners", state=idle)["room"], room)
        self.assertFalse(rooms.directory(self.runtime_root, rooms.PROJECT).is_dir())
        # Another chat's owner and a performer cannot use this room; the Human names it.
        denied = self.cli("post", "--room", room, "--message", "x", state=self.main_plugin)
        self.assertEqual(denied["error"]["code"], "room_denied")
        self.assertEqual(self.cli("post", "--room", "owners", "--message", "x", state=self.work_ui)["error"]["code"], "conductor_required")
        human = self.cli("post", "--room", room, "--actor", "human", "--message", "A02는 문서만 맡아 주세요")
        self.assertEqual((human["status"], sorted(human["delivered"])), ("posted", ["main-ui", "main-ui-c1", "main-ui-c2"]))
        listed = self.cli("rooms")["rooms"]
        self.assertEqual([(item["room"], item["kind"]) for item in listed][:1], [(room, "owners")])

    def test_owners_call_each_other_by_the_numbers_the_chat_shows(self):
        # Human 2026-11-10 (message 7ad508f1): an owner names another owner as the user does, "@A03".
        lane = self.agent("main-ui-c1", "main", "claude")
        self.agent("main-ui-c2", "main", "codex", status="completed")
        room = rooms.owners_room("main-ui")
        # Only the Human's chat records the numbers; an owner run cannot.
        self.assertEqual(self.cli("numbers", "--room", room, "--set", "A01=main-ui", state=lane)["error"]["code"], "team_actor_required")
        self.assertEqual(self.cli("numbers", "--room", room, "--actor", "human", "--set", "A09=work-ui")["error"]["code"], "owner_number_unknown")
        recorded = self.cli("numbers", "--room", room, "--actor", "human", "--set", "A01=main-ui", "A02=main-ui-c1", "A03=main-ui-c2")
        self.assertEqual(recorded["numbers"], {"A01": "main-ui", "A02": "main-ui-c1", "A03": "main-ui-c2"})
        self.assertEqual(rooms.mentioned(self.runtime_root, room, "@A03 확인, @2 도, me@A01 아님", rooms.members(self.agents, room)), ["main-ui-c1", "main-ui-c2"])
        self.cli("post", "--room", "owners", "--message", "@A03 저장 형식 확인해 주세요", state=lane)
        [outcome] = self.relay(lane)
        self.assertEqual(outcome["mentions"], ["main-ui-c2"])
        # A 1:1 message may name its recipient by number; the room keeps it as a direct message to that owner.
        self.cli("send", "--to", "A03", "--message", "끝나면 @A01 에게도 알려 주세요", state=lane)
        self.relay(lane)
        direct = [entry for entry in self.cli("room", "--room", room)["entries"] if entry["kind"] == "room-direct"]
        self.assertEqual([(entry["to"], entry.get("mentions")) for entry in direct], [("main-ui-c2", ["main-ui"])])
        # The numbers file is not a room entry.
        self.assertTrue(all(entry["id"].startswith("msg-") for entry in self.cli("room", "--room", room)["entries"]))

    def test_an_owner_reserves_its_own_later_start_within_a_hard_maximum(self):
        # Human 2026-11-10 (messages bb9c0aa1, 9621b2e8): one-time reservations only, with a hard maximum.
        from conductor import reservations
        lane = self.agent("main-ui-c1", "main", "claude")
        room = rooms.owners_room("main-ui")
        for minutes, importance in ((5, "high"), (10, "normal"), (15, "low")):
            reserved = self.cli("reserve", "--in", str(minutes), "--note", f"{minutes}분 뒤 빌드 확인", "--importance", importance, state=lane)
            self.assertEqual(reserved["status"], "outbox")
            [outcome] = self.relay(lane)
            self.assertEqual((outcome["kind"], outcome["status"]), ("reserve", "recorded"))
        # The fourth pending one is refused before it is written, and again when relayed.
        self.assertEqual(self.cli("reserve", "--in", "20", "--note", "넷째", state=lane)["error"]["code"], "reservation_limit")
        with self.assertRaises(ContractError) as raised:
            reservations.add(self.runtime_root, self.agents, {"agentId": "main-ui-c1"}, reservations.due_time(20, None), "넷째")
        self.assertEqual(raised.exception.code, "reservation_limit")
        # Outside 1 minute to 24 hours, or with no note, nothing is reserved.
        self.assertEqual(self.cli("reserve", "--in", "0", "--note", "x", state=lane)["error"]["code"], "reservation_time_invalid")
        self.assertEqual(self.cli("reserve", "--in", str(25 * 60), "--note", "x", state=lane)["error"]["code"], "reservation_time_invalid")
        # Performers and the Human cannot reserve an owner's start.
        self.assertEqual(self.cli("reserve", "--in", "5", "--note", "x", state=self.work_ui)["error"]["code"], "reservation_denied")
        self.assertEqual(self.cli("reserve", "--in", "5", "--note", "x")["error"]["code"], "reservation_denied")
        # Importance sets how closely the chat watches the time (Human 2026-11-10, message 3c7c9976).
        self.assertIn("error", self.cli("reserve", "--in", "5", "--note", "x", "--importance", "urgent", state=lane))
        self.assertEqual(self.relay(lane), [], "An invalid importance writes nothing")
        listed = self.cli("reservations", state=lane)
        self.assertEqual([(item["importance"], item["checkSeconds"]) for item in listed["reservations"]], [("high", 5), ("normal", 10), ("low", 30)])
        self.assertEqual(([item["note"] for item in listed["reservations"]], listed["maxPending"]), (["5분 뒤 빌드 확인", "10분 뒤 빌드 확인", "15분 뒤 빌드 확인"], 3))
        first, second, third = [item["id"] for item in listed["reservations"]]
        # The owner cancels its own; another owner cannot; the user cancels any; the chat records a start once.
        self.cli("unreserve", "--id", first, state=lane)
        self.assertEqual(self.relay(lane)[0]["changed"], True)
        other = self.agent("main-ui-c2", "main", "codex")
        self.cli("unreserve", "--id", second, state=other)
        self.assertEqual(self.relay(other)[0]["code"], "reservation_denied")
        self.assertEqual(self.cli("unreserve", "--room", room, "--id", second)["error"]["code"], "team_actor_required")
        self.assertEqual(self.cli("unreserve", "--room", room, "--id", second, "--actor", "human")["reservation"]["status"], "cancelled")
        self.assertEqual(self.cli("reservation-done", "--room", room, "--id", third, "--status", "fired", state=lane)["error"]["code"], "team_actor_required")
        done = self.cli("reservation-done", "--room", room, "--id", third, "--status", "fired", "--actor", "human")
        self.assertEqual((done["reservation"]["status"], done["changed"]), ("fired", True))
        self.assertEqual(self.cli("reservation-done", "--room", room, "--id", third, "--status", "skipped", "--actor", "human")["changed"], False)
        self.assertEqual(self.cli("reservations", "--room", room)["reservations"], [])
        self.assertEqual(len(self.cli("reservations", "--room", room, "--all")["reservations"]), 3)
        # Reservations are not room entries.
        self.assertEqual(self.cli("room", "--room", room)["entries"], [])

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

    def test_singles_talk_one_to_one_in_their_pairs_direct_room(self):
        # Human 2026-12-05 (message 54b69f92): Main sessions of different chats talk only one to one; the conversation is
        # named by the two sessions alone, so it stays when either later becomes an owner or a single again (27b4de82).
        room = rooms.direct_room("main-ui", "main-plugin")
        self.assertEqual((room, rooms.kind(room)), (rooms.direct_room("main-plugin", "main-ui"), "direct"))
        sent = self.cli("send", "--to", "main-plugin", "--message", "프로토콜 변경 순서 맞춰요 @main-old", state=self.main_ui)
        self.assertEqual(sent["status"], "outbox")
        self.relay(self.main_ui)
        [received] = self.inbox("main-plugin")
        self.assertEqual(received["text"], "프로토콜 변경 순서 맞춰요 @main-old")
        self.cli("send", "--to", "main-ui", "--message", "좋아요, 제가 먼저 할게요", "--reply-to", received["id"], state=self.main_plugin)
        self.relay(self.main_plugin)
        # Nothing lands in a group room; both sides read the same conversation.
        self.assertFalse(rooms.directory(self.runtime_root, rooms.PROJECT).is_dir())
        self.assertFalse(rooms.directory(self.runtime_root, rooms.owners_room("main-ui")).is_dir())
        mine, theirs = self.cli("dm", "--with", "main-plugin", state=self.main_ui), self.cli("dm", "--with", "main-ui", state=self.main_plugin)
        self.assertEqual((mine["room"], mine["roomKind"], mine["members"]), (room, "direct", ["main-plugin", "main-ui"]))
        self.assertEqual(mine["entries"], theirs["entries"])
        self.assertEqual([(entry["kind"], entry["from"]["agentId"], entry["to"]) for entry in mine["entries"]],
                         [("room-direct", "main-ui", "main-plugin"), ("room-direct", "main-plugin", "main-ui")])
        self.assertNotIn("mentions", mine["entries"][0])
        self.assertEqual(set(mine["profiles"]), {"main-ui", "main-plugin"})
        # The Human's chat lists a session's conversations and reads one from either side.
        listed = self.cli("dms", "--agent", "main-plugin")
        self.assertEqual([(item["room"], item["with"], item["entries"], item["lastFrom"]) for item in listed["conversations"]],
                         [(room, "main-ui", 2, "main-plugin")])
        self.assertEqual(listed["profiles"]["main-ui"]["provider"], "codex")
        self.assertEqual(self.cli("dm", "--agent", "main-plugin", "--with", "main-ui")["entries"], mine["entries"])
        self.assertEqual(self.cli("room", "--room", room)["entries"], mine["entries"])
        self.assertEqual(self.cli("dms", "--agent", "main-old")["conversations"], [])
        empty = self.cli("dm", "--agent", "main-old", "--with", "main-ui")
        self.assertEqual((empty["entries"], empty["roomKind"]), ([], "direct"))
        # A direct room takes no posts; a third session neither reads it nor another session's list.
        self.assertEqual(self.cli("post", "--room", room, "--actor", "human", "--message", "x")["error"]["code"], "room_denied")
        self.assertEqual(self.cli("room", "--room", room, state=self.main_old)["error"]["code"], "room_denied")
        self.assertEqual(self.cli("dms", "--agent", "main-ui", state=self.main_plugin)["error"]["code"], "room_denied")
        self.assertEqual(self.cli("dms")["error"]["code"], "team_agent_required")
        # The conversation belongs to the pair, not to their roles: an owner's lane of another chat has its own.
        lane = self.agent("main-plugin-c1", "main", "claude")
        self.cli("send", "--to", "main-ui", "--message", "A02입니다", state=lane)
        self.relay(lane)
        self.assertEqual([item["with"] for item in self.cli("dms", "--agent", "main-ui")["conversations"]], ["main-plugin-c1", "main-plugin"])
        self.cli("send", "--to", "main-plugin", "--message", "같은 채팅 담당자끼리", state=lane)
        self.relay(lane)
        self.assertEqual(len(self.cli("room", "--room", rooms.owners_room("main-plugin"))["entries"]), 1)

    def test_the_user_lists_the_project_room_first_and_conductor_rooms(self):
        self.cli("post", "--message", "UI", state=self.work_ui)
        self.relay(self.work_ui)
        self.cli("post", "--room", "project", "--message", "전체 공유", state=self.main_plugin)
        self.relay(self.main_plugin)
        self.cli("send", "--to", "main-ui", "--message", "DM", state=self.main_plugin)
        self.relay(self.main_plugin)
        listed = self.cli("rooms")["rooms"]
        self.assertEqual([(item["room"], item["kind"]) for item in listed],
                         [("project", "project"), (rooms.direct_room("main-ui", "main-plugin"), "direct"), ("main-ui", "session")])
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
