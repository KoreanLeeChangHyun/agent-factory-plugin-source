"""Owner rooms, the working owners' project room and the owners' direct rooms: membership, claims, change notices,
status, direct messages and the Human's `@이름` mentions.

Work-area domains, domain rooms and the common agent were removed (Human decision 2026-11-05, message 67c80d43); the
conductor, its owners' rooms and owner numbers were removed (사용자님 2026-12-20, message 98f90619).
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
from conductor import owners, rooms
from conductor.performers import outbox as outbox_relay
from execution import team_context
from execution.prompts import PromptParts
from storage import paths as runtime_paths
from storage import team_messages
from storage.errors import ContractError


class Runtime:
    runtime_paths = runtime_paths
    # The runs host serves the coordination layer (package `conductor`) to execution (unit P5).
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
        # A finished owner with no running helper and no claim is not working now.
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

    def test_an_owner_room_holds_the_owner_and_the_helpers_it_dispatched(self):
        self.assertEqual(rooms.team_of(self.agents, "work-ui"), "main-ui")
        self.assertEqual(rooms.team_of(self.agents, "main-ui"), "main-ui")
        self.assertEqual(rooms.members(self.agents, "main-ui"), ["main-ui", "work-ui", "work-ui2"])
        peers = self.cli("peers", state=self.work_ui)
        self.assertEqual((peers["room"], peers["roomKind"], peers["lead"]), ("main-ui", "session", "main-ui"))
        self.cli("post", "--message", "UI 필드 확정 @work-ui2", state=self.work_ui)
        [outcome] = self.relay(self.work_ui)
        self.assertEqual((outcome["room"], sorted(outcome["delivered"]), outcome["mentions"]), ("main-ui", ["main-ui", "work-ui2"], ["work-ui2"]))
        # A direct message between helpers stays in the owner's room; the owner receives a summary copy.
        self.cli("send", "--to", "work-ui2", "--message", "id, title, done", state=self.work_ui)
        self.relay(self.work_ui)
        entries = self.cli("room", "--room", "main-ui")["entries"]
        self.assertEqual([entry["kind"] for entry in entries], ["room-post", "room-direct"])
        self.assertTrue(any(value.get("cc") and value["ccTo"] == "work-ui2" for value in self.inbox("main-ui")))

    def test_the_human_mentions_another_owner_from_an_owners_chat(self):
        # 사용자님 2026-12-20 (messages 480306c6, e613610a): `@이름` in an owner's composer names that owner and does only
        # that. The mention is kept in both owners' direct conversation and waits as the named owner's next input.
        from conductor.queue import sends
        mention_id = "msg-20261220T010203000000Z-0a1b2c3d"
        sent = self.cli("mention", "--agent", "main-ui", "--to", "main-plugin", "--message", "프로토콜 변경 먼저 해 주세요",
                        "--message-id", mention_id, "--actor", "human")
        room = rooms.direct_room("main-ui", "main-plugin")
        self.assertEqual((sent["command"], sent["id"], sent["room"], sent["from"], sent["to"], sent["status"]),
                         ("mention", mention_id, room, "main-ui", "main-plugin", "queued"))
        self.assertEqual((sent["queued"]["id"], sent["queued"]["messageId"], sent["queued"]["status"]),
                         ("dispatch-mention-" + mention_id, mention_id, "queued"))
        # Both owners read it in their direct conversation; the Human's chat lists it from either side.
        mine, theirs = self.cli("dm", "--with", "main-plugin", state=self.main_ui), self.cli("dm", "--with", "main-ui", state=self.main_plugin)
        self.assertEqual(mine["entries"], theirs["entries"])
        [entry] = mine["entries"]
        self.assertEqual((entry["kind"], entry["from"], entry["chat"], entry["to"], entry["text"]),
                         ("room-mention", {"actor": "human"}, "main-ui", "main-plugin", "프로토콜 변경 먼저 해 주세요"))
        self.assertEqual(mine["members"], ["main-plugin", "main-ui"])
        self.assertEqual([(item["with"], item["lastFrom"]) for item in self.cli("dms", "--agent", "main-plugin")["conversations"]],
                         [("main-ui", "human")])
        # It waits on the named owner's queue ledger, not in a team inbox.
        queue = sends.Ledger(self.runtime_root / sends.FILE_NAME)
        self.addCleanup(queue.close)
        from runs import actions
        self.assertEqual([item["text"] for item in queue.view("main-plugin", actions.load(self.agents, "main-plugin"))["items"]],
                         ["프로토콜 변경 먼저 해 주세요"])
        self.assertEqual(self.inbox("main-plugin"), [])
        # The same id records and queues it once.
        again = self.cli("mention", "--agent", "main-ui", "--to", "main-plugin", "--message", "프로토콜 변경 먼저 해 주세요",
                         "--message-id", mention_id, "--actor", "human")
        self.assertTrue(again["queued"]["deduplicated"])
        self.assertEqual(len(self.cli("dm", "--agent", "main-ui", "--with", "main-plugin")["entries"]), 1)
        # Only the Human mentions, between two different owners; a helper is not an owner.
        self.assertEqual(self.cli("mention", "--agent", "main-ui", "--to", "main-plugin", "--message", "x",
                                  state=self.main_ui)["error"]["code"], "team_actor_invalid")
        self.assertEqual(self.cli("mention", "--agent", "main-ui", "--to", "main-plugin", "--message", "x")["error"]["code"],
                         "team_actor_required")
        self.assertEqual(self.cli("mention", "--agent", "main-ui", "--to", "work-plugin", "--message", "x",
                                  "--actor", "human")["error"]["code"], "owner_required")
        self.assertEqual(self.cli("mention", "--agent", "main-ui", "--to", "main-ui", "--message", "x",
                                  "--actor", "human")["error"]["code"], "message_recipient_unknown")
        self.assertEqual(self.cli("mention", "--agent", "main-ui", "--to", "main-missing", "--message", "x",
                                  "--actor", "human")["error"]["code"], "message_recipient_unknown")
        # An owner sees every other owner, idle ones included, to address one by name.
        peers = self.cli("peers", state=self.main_ui)
        self.assertEqual([item["agentId"] for item in peers["owners"]], ["main-old", "main-plugin"])
        self.assertNotIn("owners", self.cli("peers", state=self.work_ui))

    def test_an_owner_reserves_its_own_later_start_within_a_hard_maximum(self):
        # Human 2026-11-10 (messages bb9c0aa1, 9621b2e8): one-time reservations only, with a hard maximum.
        from conductor import reservations
        lane = self.agent("main-ui-c1", "main", "claude")
        room = owners.owners_room("main-ui")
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

    def test_the_project_room_holds_only_the_owners_working_now(self):
        self.assertEqual(rooms.members(self.agents, "project"), ["main-plugin", "main-ui"])
        # A finished owner whose helper still runs is working.
        self.agent("work-old", "work", "codex", parent="main-old")
        self.assertEqual(rooms.members(self.agents, "project"), ["main-old", "main-plugin", "main-ui"])

    def test_claims_that_overlap_are_reported_to_both_owners(self):
        claimed = self.cli("claim", "--paths", "extension/static/js/chat.js", "--intent", "채팅 화면 수정", state=self.main_ui)
        self.assertEqual((claimed["status"], claimed["overlaps"]), ("outbox", []))
        self.relay(self.main_ui)
        preview = self.cli("claim", "--paths", "extension/static/js/", "--intent", "정적 파일 정리", state=self.main_plugin)
        self.assertEqual([item["by"] for item in preview["overlaps"]], ["main-ui"], "the overlap shows before it is recorded")
        [outcome] = self.relay(self.main_plugin)
        self.assertIn("id", outcome["conflict"])
        for owner in ("main-ui", "main-plugin"):
            [notice] = [value for value in self.inbox(owner) if value.get("entryKind") == "conflict"]
            self.assertTrue(notice["mentioned"], owner)
            self.assertIn("Work claims overlap", notice["text"])
        entries = self.cli("room", "--room", "project")["entries"]
        self.assertEqual([entry["kind"] for entry in entries], ["claim", "claim", "conflict"])
        self.assertEqual(entries[2]["sessions"], ["main-plugin", "main-ui"])
        self.assertNotIn("domainId", entries[0])

    def test_a_change_notice_reaches_in_full_the_owners_whose_claims_it_touches(self):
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
        self.assertIn("from owner `main-plugin`", ui["text"])

    def test_claims_are_released_by_their_own_owner_or_the_user(self):
        self.cli("claim", "--paths", "docs/a.md", "--intent", "문서", state=self.main_ui)
        [claimed] = self.relay(self.main_ui)
        self.cli("release", "--claim", claimed["id"], state=self.main_plugin)
        [denied] = self.relay(self.main_plugin)
        self.assertEqual((denied["status"], denied["code"]), ("rejected", "claim_release_denied"))
        board = {item["owner"]: item for item in self.cli("status", state=self.main_ui)["status"]}
        self.assertEqual([claim["id"] for claim in board["main-ui"]["claims"]], [claimed["id"]])
        self.assertEqual((board["main-ui"]["helpers"], board["main-ui"]["working"]), (2, ["work-ui"]))
        self.cli("release", "--all", state=self.main_ui)
        [released] = self.relay(self.main_ui)
        self.assertEqual(released["released"], [claimed["id"]])
        self.assertEqual({item["owner"]: item["claims"] for item in rooms.status(self.runtime_root, self.agents)}["main-ui"], [])
        # The user releases a stale claim by id.
        self.cli("claim", "--paths", "docs/b.md", "--intent", "문서", state=self.main_plugin)
        [stale] = self.relay(self.main_plugin)
        self.assertEqual(self.cli("release", "--claim", stale["id"], "--actor", "human")["released"], [stale["id"]])

    def test_only_owners_use_the_project_room(self):
        self.assertEqual(self.cli("claim", "--paths", "a", "--intent", "x", state=self.work_ui)["error"]["code"], "owner_required")
        self.assertEqual(self.cli("room", "--room", "project", state=self.work_ui)["error"]["code"], "owner_required")
        self.assertEqual(self.cli("claim", "--paths", "../outside", "--intent", "x", state=self.main_ui)["error"]["code"], "claim_path_invalid")
        self.assertEqual(self.cli("claim", "--paths", "/etc/passwd", "--intent", "x", state=self.main_ui)["error"]["code"], "claim_path_invalid")

    def test_owners_talk_one_to_one_in_their_pairs_direct_room(self):
        # Human 2026-12-05 (message 54b69f92) and 2026-12-20 (435c57af): owners talk to each other one to one; the
        # conversation is named by the two sessions alone.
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
        self.assertFalse(rooms.directory(self.runtime_root, "owners-main-ui").is_dir())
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
        # An old conductor chat's lane session is an owner of its own: it talks one to one too, never in an owners' room.
        lane = self.agent("main-plugin-c1", "main", "claude")
        self.cli("send", "--to", "main-ui", "--message", "lane입니다", state=lane)
        self.relay(lane)
        self.assertEqual([item["with"] for item in self.cli("dms", "--agent", "main-ui")["conversations"]], ["main-plugin-c1", "main-plugin"])
        self.cli("send", "--to", "main-plugin", "--message", "예전 같은 채팅 담당자끼리", state=lane)
        self.relay(lane)
        self.assertEqual(len(self.cli("dm", "--agent", "main-plugin", "--with", "main-plugin-c1")["entries"]), 1)
        self.assertFalse(rooms.directory(self.runtime_root, "owners-main-plugin").is_dir())

    def test_the_user_lists_the_project_room_first_and_owner_rooms(self):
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
        self.assertEqual([item["owner"] for item in project["status"]], ["main-plugin", "main-ui"])

    def test_an_owners_turn_carries_the_project_room_only_while_another_owner_works(self):
        parts = team_context.prepare(Runtime, self.project, self.main_ui, 1, PromptParts("FIXED", "DYNAMIC"))
        self.assertIn("Other owners are working in this project now", parts.fixed)
        self.assertIn("<agent-factory-project-status>", parts.dynamic)
        self.assertIn("- owner `main-plugin` working, 1/1 helpers working", parts.dynamic)
        for removed in ("domain", "common agent", "conductor", "Conductor", "performer"):
            self.assertNotIn(removed, parts.fixed)
        helper = team_context.prepare(Runtime, self.project, self.work_ui, 1, PromptParts("FIXED", "DYNAMIC"))
        self.assertNotIn("Other owners are working", helper.fixed)
        self.assertNotIn("<agent-factory-project-status>", helper.dynamic)
        # Alone, an owner's turn carries no project room.
        self.agent("main-plugin", "main", "claude", status="completed")
        self.agent("work-plugin", "work", "codex", parent="main-plugin", status="completed")
        alone = team_context.prepare(Runtime, self.project, self.main_ui, 1, PromptParts("FIXED", "DYNAMIC"))
        self.assertNotIn("Other owners are working", alone.fixed)
        self.assertNotIn("<agent-factory-project-status>", alone.dynamic)


if __name__ == "__main__":
    unittest.main()
