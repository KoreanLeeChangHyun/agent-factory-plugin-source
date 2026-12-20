"""The owner set of the conductor chats: one plugin record of numbers, labels, closed owners and the display limit
(refactoring unit P13, K16, K18; Q3 decision 382e6bb5: the limit is one project value every window uses).

The extension's owner window keeps its own copy until unit E9 makes it display this record; these cases pin the rules it
shows today (`owner-display.ts`, E9 characterization, hidden-owner-routing) as plugin rules.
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
from contracts import actions as action_contract
from screen import project as project_snapshot
from screen import store
from storage import paths as runtime_paths
from storage import team_messages


class OwnerSetTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.project = Path(self.temporary.name).resolve()
        binding = runtime_paths.resolve(self.project, create=True)
        self.runtime_root, self.agents = Path(binding["runtimeRoot"]), Path(binding["agentsRoot"])
        self.room = rooms.owners_room("main-ui")
        self.lanes = {name: self.agent(name) for name in ("main-ui", "main-ui-c1", "main-ui-c2", "main-ui-c3")}

    def agent(self, agent_id, role="main", status="completed"):
        run = self.agents / agent_id / "runs" / "run-1"
        run.mkdir(parents=True, exist_ok=True)
        (self.agents / agent_id / "session.json").write_text(json.dumps(
            {"agentId": agent_id, "role": role, "provider": "codex", "projectRoot": str(self.project)}))
        state = {"agentId": agent_id, "runId": "run-1", "role": role, "provider": "codex", "status": status,
                 "acceptedAt": "2026-12-03T00:00:00Z", "statePath": str(run / "state.json")}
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

    def number_all(self):
        return self.cli("numbers", "--room", self.room, "--actor", "human", "--set",
                        "A01=main-ui", "A02=main-ui-c1", "A03=main-ui-c2", "A04=main-ui-c3")

    def inbox(self, agent_id):
        return team_messages.read_messages(self.runtime_root, agent_id)

    # -- the display rule (E9 characterization, hidden-owner-routing "owner window" case) ---------------------------

    def test_the_first_open_owners_by_number_are_shown_up_to_the_limit_and_the_rest_are_hidden(self):
        display = owners.display([
            {"agentId": "a3", "number": "A03"}, {"agentId": "a1", "number": "A01"},
            {"agentId": "a2", "number": "A02", "closed": True}, {"agentId": "a4", "number": "A04"},
            {"agentId": "a1", "number": "A01"}], 2)
        self.assertEqual(display, {"count": 2, "agentIds": ["a1", "a3"], "open": 3, "hidden": ["a4"]})
        sessions = [{"agentId": "c0", "number": "A01"}, {"agentId": "c1", "number": "A02", "closed": True},
                    {"agentId": "c2", "number": "A03"}, {"agentId": "c3", "number": "A04"}]
        self.assertEqual(owners.display(sessions, 2)["hidden"], ["c3"], "a closed owner is not counted")
        self.assertEqual(owners.display(sessions, 3)["hidden"], [], "raising the limit shows the owner again")
        # An owner without a number comes after every numbered owner.
        self.assertEqual(owners.display([{"agentId": "x"}, {"agentId": "y", "number": "A09"}], 1)["hidden"], ["x"])

    # -- one record: numbers.json is absorbed ------------------------------------------------------------------------

    def test_numbers_live_in_the_one_owner_record_and_an_earlier_numbers_file_is_still_read(self):
        legacy = rooms.directory(self.runtime_root, "owners-main-old") / rooms.NUMBERS_FILE
        legacy.parent.mkdir(parents=True)
        legacy.write_text(json.dumps({"schemaVersion": 1, "numbers": {"A07": "main-old"}}))
        self.agent("main-old")
        self.assertEqual(rooms.numbers(self.runtime_root, "owners-main-old"), {"A07": "main-old"})
        recorded = self.number_all()
        # The command's output is the same as before the record (pinned by the CLI characterization).
        self.assertEqual(set(recorded) - {"schemaVersion", "kind", "command"}, {"room", "numbers"})
        self.assertFalse((rooms.directory(self.runtime_root, self.room) / rooms.NUMBERS_FILE).exists())
        record = json.loads((self.runtime_root / owners.FILE).read_text())
        self.assertEqual(record["chats"][self.room]["numbers"]["A03"], "main-ui-c2")
        self.assertEqual(rooms.mentioned(self.runtime_root, self.room, "@A03 확인", rooms.owners(self.agents, self.room)),
                         ["main-ui-c2"])
        # A new owner takes the next number of the whole project; the earlier file's numbers count too.
        self.agent("main-ui-c4")
        self.assertEqual(self.cli("owner-add", "--room", self.room, "--agent", "main-ui-c4", "--actor", "human")["number"], "A08")
        listed = self.cli("owners")["owners"]
        self.assertEqual([(chat["room"], [owner["number"] for owner in chat["owners"]]) for chat in listed["chats"]],
                         [("owners-main-old", ["A07"]), (self.room, ["A01", "A02", "A03", "A04", "A08"])])

    # -- the limit is one project value -------------------------------------------------------------------------------

    def test_the_display_limit_is_one_project_value_across_every_chat(self):
        self.agent("main-two")
        self.agent("main-two-c1")
        self.cli("numbers", "--room", "owners-main-two", "--actor", "human", "--set", "A05=main-two", "A06=main-two-c1")
        self.number_all()
        # Until the window's limit is recorded the plugin hides no one (it cannot know the window's count yet).
        self.assertEqual(owners.hidden(self.runtime_root), set())
        limited = self.cli("owner-limit", "--count", "4", "--actor", "human")
        self.assertEqual(limited["limit"], {"count": 4, "recorded": True})
        self.assertEqual(owners.hidden(self.runtime_root), {"main-two", "main-two-c1"})
        self.cli("owner-limit", "--count", "5", "--actor", "human")
        self.assertEqual(owners.hidden(self.runtime_root), {"main-two-c1"}, "a larger limit shows an owner again")
        self.assertEqual(self.cli("owner-limit", "--count", "0", "--actor", "human")["error"]["code"], "owner_limit_invalid")
        self.assertEqual(self.cli("owner-limit", "--count", "3", state=self.lanes["main-ui"])["error"]["code"],
                         "team_actor_required")

    # -- hidden-owner-routing, room case: mentions and delivery skip a hidden owner ----------------------------------

    def test_a_room_post_gives_no_copy_to_a_hidden_owner_even_when_it_names_it(self):
        self.number_all()
        self.cli("owner-limit", "--count", "3", "--actor", "human")
        self.assertEqual(rooms.members(self.agents, self.room), ["main-ui", "main-ui-c1", "main-ui-c2"])
        posted = self.cli("post", "--room", self.room, "--actor", "human", "--message", "@A04 @A02 형식 확인 @main-ui-c3")
        self.assertEqual(posted["mentions"], ["main-ui-c1"])
        self.assertEqual(sorted(posted["delivered"]), ["main-ui", "main-ui-c1", "main-ui-c2"])
        self.assertIn({"agentId": "main-ui-c3", "code": "owner_hidden"}, posted["skipped"])
        self.assertEqual(self.inbox("main-ui-c3"), [])
        # Closing a shown owner frees a place: the hidden owner is shown and receives posts again.
        self.cli("owner-close", "--room", self.room, "--agent", "main-ui-c1", "--actor", "human")
        self.assertEqual(owners.hidden(self.runtime_root), set())
        again = self.cli("post", "--room", self.room, "--actor", "human", "--message", "@A04 다시 확인")
        self.assertEqual(again["mentions"], ["main-ui-c3"])
        self.assertTrue(self.inbox("main-ui-c3"))
        # A hidden owner keeps its own work: it still reads its room and may post there.
        self.cli("owner-open", "--room", self.room, "--agent", "main-ui-c1", "--actor", "human")
        self.assertEqual(owners.hidden(self.runtime_root), {"main-ui-c3"})
        peers = self.cli("peers", "--agent", "main-ui")
        self.assertEqual({item["agentId"]: item.get("hidden", False) for item in peers["owners"]}["main-ui-c3"], True)

    # -- allowed actions: the snapshot and the commands judge alike ---------------------------------------------------

    def test_owner_actions_are_computed_by_the_function_the_commands_check(self):
        self.number_all()
        self.cli("owner-limit", "--count", "4", "--actor", "human")
        view = self.cli("owners")["owners"]
        [chat] = view["chats"]
        by_id = {owner["agentId"]: owner for owner in chat["owners"]}
        self.assertEqual(chat["actions"]["canAddOwner"], {"allowed": False, "reason": "owner_limit_reached"})
        self.assertEqual(by_id["main-ui"]["actions"]["canClose"], {"allowed": False, "reason": "owner_primary"})
        self.assertEqual(by_id["main-ui-c2"]["actions"]["canClose"], {"allowed": True})
        self.assertEqual(by_id["main-ui-c2"]["actions"]["canRename"], {"allowed": True})
        self.assertEqual(by_id["main-ui-c2"]["actions"]["canAddOwner"], chat["actions"]["canAddOwner"])
        for owner in chat["owners"]:
            self.assertEqual(action_contract.validate(owner["actions"]), [])
        # The commands refuse with the same reasons.
        self.assertEqual(self.cli("owner-add", "--room", self.room, "--agent", "main-ui-c5", "--actor", "human")["error"]["code"],
                         "owner_limit_reached")
        self.assertEqual(self.cli("owner-close", "--room", self.room, "--agent", "main-ui", "--actor", "human")["error"]["code"],
                         "owner_primary")
        self.cli("owner-close", "--room", self.room, "--agent", "main-ui-c2", "--actor", "human")
        closed = {owner["agentId"]: owner for owner in self.cli("owners")["owners"]["chats"][0]["owners"]}["main-ui-c2"]
        self.assertTrue(closed["closed"])
        self.assertEqual(closed["actions"]["canClose"], {"allowed": False, "reason": "owner_closed"})
        # Closing freed a place, so an owner may be added; a session not started yet cannot be renamed.
        added = self.cli("owner-add", "--room", self.room, "--agent", "main-ui-c5", "--actor", "human")
        self.assertEqual(added["number"], "A05")
        fresh = {owner["agentId"]: owner for owner in self.cli("owners")["owners"]["chats"][0]["owners"]}["main-ui-c5"]
        self.assertEqual(fresh["actions"]["canRename"], {"allowed": False, "reason": "owner_not_started"})
        self.assertEqual(self.cli("owner-label", "--room", self.room, "--agent", "main-ui-c5", "--label", "x",
                                  "--actor", "human")["error"]["code"], "owner_not_started")
        # Labels: set, shown, removed by an empty label; one line only.
        self.cli("owner-label", "--room", self.room, "--agent", "main-ui-c1", "--label", " UI 담당 ", "--actor", "human")
        labelled = {owner["agentId"]: owner for owner in self.cli("owners")["owners"]["chats"][0]["owners"]}
        self.assertEqual(labelled["main-ui-c1"]["label"], "UI 담당")
        self.assertEqual(self.cli("owner-label", "--room", self.room, "--agent", "main-ui-c1", "--label", "a\nb",
                                  "--actor", "human")["error"]["code"], "owner_label_invalid")
        self.cli("owner-label", "--room", self.room, "--agent", "main-ui-c1", "--label", "", "--actor", "human")
        self.assertNotIn("label", {owner["agentId"]: owner for owner in self.cli("owners")["owners"]["chats"][0]["owners"]}["main-ui-c1"])
        # An agent outside the chat is not part of its set; a run never changes the set.
        self.assertEqual(self.cli("owner-add", "--room", self.room, "--agent", "main-two-c1", "--actor", "human")["error"]["code"],
                         "owner_unknown")
        self.assertEqual(self.cli("owner-close", "--room", self.room, "--agent", "main-ui-c1",
                                  state=self.lanes["main-ui-c1"])["error"]["code"], "team_actor_required")

    # -- the project snapshot carries the set ---------------------------------------------------------------------------

    def test_the_first_owner_is_numbered_by_owner_add_even_at_the_limit(self):
        # Unit E9: the window no longer numbers owners; the chat's first session takes the project's next number too.
        self.cli("owner-limit", "--count", "1", "--actor", "human")
        first = self.cli("owner-add", "--room", self.room, "--agent", "main-ui", "--actor", "human")
        self.assertEqual(first["number"], "A01")
        self.assertEqual(self.cli("owner-add", "--room", self.room, "--agent", "main-ui", "--actor", "human")["number"], "A01")
        # An added owner is still refused at the limit.
        self.assertEqual(self.cli("owner-add", "--room", self.room, "--agent", "main-ui-c1", "--actor", "human")["error"]["code"],
                         "owner_limit_reached")
        self.cli("owner-limit", "--count", "2", "--actor", "human")
        self.assertEqual(self.cli("owner-add", "--room", self.room, "--agent", "main-ui-c1", "--actor", "human")["number"], "A02")

    def test_a_demoted_conductor_chats_owners_are_not_counted(self):
        # Unit E9 (the extension's demoteConductors, the A07 incident): the designation's demoted chats keep their numbers
        # but are no conductor chat's owners, so they neither take a place nor hide the kept conductor's owners.
        self.number_all()
        self.agent("main-old")
        self.assertEqual(self.cli("numbers", "--room", "owners-main-old", "--actor", "human", "--set", "A07=main-old")["room"], "owners-main-old")
        self.cli("owner-limit", "--count", "4", "--actor", "human")
        self.assertEqual(owners.hidden(self.runtime_root), {"main-old"})
        (self.runtime_root / "conductor.json").write_text(json.dumps({"schemaVersion": 1, "enabled": True, "chatId": "chat-ui",
            "agentId": "main-ui", "demoted": [{"chatId": "chat-old", "agentId": "main-old", "at": "2026-12-03T00:00:00Z"}]}))
        self.assertEqual(owners.hidden(self.runtime_root), set())
        view = self.cli("owners")["owners"]
        self.assertEqual([chat["room"] for chat in view["chats"]], [self.room])
        self.assertEqual(view["open"], 4)
        # Its numbers are never given again.
        self.cli("owner-limit", "--count", "5", "--actor", "human")
        self.assertEqual(self.cli("owner-add", "--room", self.room, "--agent", "main-ui-c4", "--actor", "human")["number"], "A08")

    def test_only_the_recorded_conductor_chats_owners_are_counted(self):
        # 사용자님 2026-12-05, message 7e505fb8: a deleted conductor chat's owners (A01–A07) stayed in owners.json and,
        # with no demotion recorded, took every place of the owner limit: "+" was refused and new owners were hidden.
        # Their numbers stay recorded and are never given again; only the designation decides whose owners count.
        self.number_all()
        # The deleted chat's sessions have no directory any more; their numbers were recorded while they existed.
        owners.set_numbers(self.runtime_root, "owners-main-gone", {"A05": "main-gone", "A06": "main-gone-c1", "A07": "main-gone-c2"})
        self.cli("owner-limit", "--count", "5", "--actor", "human")
        designation = self.runtime_root / "conductor.json"
        # Without a designation record every room counts, as before (no session directory is judged).
        self.assertEqual(owners.hidden(self.runtime_root), {"main-gone-c1", "main-gone-c2"})
        # The recorded conductor's first session names the one owners' room.
        designation.write_text(json.dumps({"schemaVersion": 1, "enabled": True, "chatId": "chat-ui", "agentId": "main-ui", "demoted": []}))
        self.assertEqual(owners.hidden(self.runtime_root), set())
        view = self.cli("owners")["owners"]
        self.assertEqual(([chat["room"] for chat in view["chats"]], view["open"]), ([self.room], 4))
        self.assertTrue(view["actions"]["canAddOwner"]["allowed"])
        self.assertEqual(self.cli("owner-add", "--room", self.room, "--agent", "main-ui-c4", "--actor", "human")["number"], "A08",
                         "a retired room's numbers are never given again")
        # OFF keeps the conductor's owners counted.
        designation.write_text(json.dumps({"schemaVersion": 1, "enabled": False, "chatId": "chat-ui", "agentId": "main-ui", "demoted": []}))
        self.assertEqual(self.cli("owners")["owners"]["open"], 5)
        # The conductor's session was deleted and startup repair cleared the record: no room is any conductor's.
        designation.write_text(json.dumps({"schemaVersion": 1, "enabled": False, "chatId": None, "agentId": None, "demoted": []}))
        self.assertEqual((self.cli("owners")["owners"]["open"], owners.hidden(self.runtime_root)), (0, set()))
        record = json.loads((self.runtime_root / owners.FILE).read_text())
        self.assertEqual(record["chats"]["owners-main-gone"]["numbers"], {"A05": "main-gone", "A06": "main-gone-c1", "A07": "main-gone-c2"},
                         "the records stay")
        # A chat designated before its first session started keeps the earlier rule (only demoted chats retire).
        designation.write_text(json.dumps({"schemaVersion": 1, "enabled": True, "chatId": "chat-new", "agentId": None, "demoted": []}))
        self.assertEqual(self.cli("owners")["owners"]["open"], 8)

    def test_the_project_snapshot_carries_the_owner_set(self):
        location = store.locate(self.project)
        body, _ = project_snapshot.build(location)
        self.assertNotIn("owners", body, "no owner set recorded yet: the optional field is absent")
        self.number_all()
        self.cli("owner-limit", "--count", "3", "--actor", "human")
        body, _ = project_snapshot.build(location)
        self.assertEqual(body["owners"]["limit"], {"count": 3, "recorded": True})
        self.assertEqual(body["owners"]["hidden"], ["main-ui-c3"])
        self.assertEqual(body["owners"], owners.view(self.runtime_root, self.agents))
        # The changing command marked the project snapshot, and the CLI published it.
        shown = json.loads((location.path("project")).read_text())
        self.assertEqual(shown["owners"]["limit"]["count"], 3)


if __name__ == "__main__":
    unittest.main()
