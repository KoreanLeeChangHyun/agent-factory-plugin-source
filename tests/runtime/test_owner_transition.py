"""A session moves between single and owner (사용자님 2026-12-05, messages 54b69f92 and 27b4de82).

The same session (agent ID, conversation, model) changes only the chat it belongs to: a detached owner leaves its chat's
owners, numbers, held target and owners' room and keeps its direct messages; a joined single gets the next number, joins
the owners' room and keeps its direct messages; neither moves while it works or has inputs waiting.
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

import conductor_queue as queue_cli
import messages as messages_cli
from conductor import owners, rooms
from conductor.owners import reservations, transition
from conductor.performers import outbox as outbox_relay
from conductor.queue import sends as queue_sends
from conductor.routing import commands as routing_commands
from execution import team_context
from storage import paths as runtime_paths
from storage import team_messages
from storage.errors import ContractError

PRIMARY = "main-chat"
NUMBERS = {"A01": "main-chat", "A02": "main-chat-c1", "A03": "main-chat-c2"}


class OwnerTransitionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.project = Path(self.temporary.name).resolve()
        binding = runtime_paths.resolve(self.project, create=True)
        self.runtime_root, self.agents = Path(binding["runtimeRoot"]), Path(binding["agentsRoot"])
        self.states = {agent: self.agent(agent) for agent in (*NUMBERS.values(), "main-solo")}
        self.room = owners.owners_room(PRIMARY)
        owners.set_numbers(self.runtime_root, self.room, NUMBERS)

    def agent(self, agent_id, status="completed", role="main"):
        run = self.agents / agent_id / "runs" / "run-1"
        run.mkdir(parents=True, exist_ok=True)
        (self.agents / agent_id / "session.json").write_text(json.dumps(
            {"agentId": agent_id, "role": role, "provider": "claude", "projectRoot": str(self.project)}))
        state = {"agentId": agent_id, "runId": "run-1", "role": role, "provider": "claude", "status": status,
                 "acceptedAt": "2026-12-05T00:00:00Z", "statePath": str(run / "state.json")}
        (run / "state.json").write_text(json.dumps(state))
        (run / "request.md").write_text("question of " + agent_id)
        return state

    def queue_cli(self, *arguments):
        emitted = []
        with mock.patch.object(queue_cli, "emit", emitted.append):
            queue_cli.main([*arguments, "--project-root", str(self.project)])
        return emitted[-1]

    def messages_cli(self, *arguments, state=None):
        environment = {key: value for key, value in os.environ.items() if key != team_messages.PARENT_STATE_ENV}
        if state is not None:
            environment[team_messages.PARENT_STATE_ENV] = state["statePath"]
        output = io.StringIO()
        with mock.patch.dict(os.environ, environment, clear=True), contextlib.redirect_stdout(output):
            messages_cli.main([*arguments, "--project-root", str(self.project)])
        return json.loads(output.getvalue())

    def send(self, sender, to, text):
        """A run's direct message, relayed as the runtime does."""
        state = {**self.states[sender], "status": "running"}
        Path(state["statePath"]).write_text(json.dumps(state))
        self.messages_cli("send", "--to", to, "--message", text, state=state)
        outbox_relay.relay(self.runtime_root, self.agents, team_context.run_identity(state))
        Path(state["statePath"]).write_text(json.dumps(self.states[sender]))

    def chat(self):
        view = owners.view(self.runtime_root, self.agents)
        return next(item for item in view["chats"] if item["room"] == self.room)

    def routed(self):
        return [item["agentId"] for item in routing_commands.chat_view(self.runtime_root, self.agents, PRIMARY).owners]

    def log(self):
        return [json.loads(line) for path in sorted((self.runtime_root / "routing").glob("*.jsonl"))
                for line in path.read_text().splitlines()]

    def test_a_detached_owner_leaves_the_chat_room_and_routing_and_is_a_single(self):
        self.assertIn("main-chat-c1", rooms.owners(self.agents, self.room))
        result = self.queue_cli("owner-detach", "--agent", PRIMARY, "--session", "main-chat-c1", "--actor", "human")
        self.assertEqual((result["transition"], result["agentId"], result["number"], result["single"]),
                         ("detach", "main-chat-c1", "A02", True))
        chat = self.chat()
        self.assertEqual([(owner["agentId"], owner["number"]) for owner in chat["owners"]],
                         [("main-chat", "A01"), ("main-chat-c2", "A03")])
        self.assertEqual(chat["detached"], ["main-chat-c1"])
        # The same session is now the first session of its own chat: its records show there.
        self.assertEqual(owners.primary_in(self.runtime_root, "main-chat-c1"), "main-chat-c1")
        self.assertNotIn("main-chat-c1", rooms.owners(self.agents, self.room))
        self.assertNotIn("main-chat-c1", self.routed())
        stale = {"owners": [{"agentId": "main-chat-c1", "busy": False}]}
        self.assertNotIn("main-chat-c1", [item["agentId"] for item in routing_commands.chat_view(
            self.runtime_root, self.agents, PRIMARY, stale).owners], "a window's stale state does not bring it back")
        self.assertEqual(owners.members(self.runtime_root, self.agents, self.room), ["main-chat", "main-chat-c2"])
        self.assertEqual(self.log()[-1], {**self.log()[-1], "event": "detached", "agentId": "main-chat-c1", "number": "A02"})
        # A detached session is no longer an owner the owner commands change.
        self.assertEqual(self.messages_cli("owner-close", "--room", self.room, "--agent", "main-chat-c1", "--actor", "human")
                         ["error"]["code"], "owner_unknown")

    def test_detaching_the_held_target_returns_the_chat_to_automatic_assignment(self):
        owners.set_target(self.runtime_root, self.room, 2)
        self.assertEqual(owners.target(self.runtime_root, self.room)["agentId"], "main-chat-c1")
        result = transition.detach(self.runtime_root, self.agents, PRIMARY, "main-chat-c1")
        self.assertTrue(result["targetCleared"])
        self.assertIsNone(owners.target(self.runtime_root, self.room))
        self.assertTrue(self.log()[-1]["targetCleared"])

    def test_a_session_that_works_or_has_waiting_inputs_does_not_move(self):
        self.agent("main-chat-c1", status="running")
        with self.assertRaises(ContractError) as refused:
            transition.detach(self.runtime_root, self.agents, PRIMARY, "main-chat-c1")
        self.assertEqual(refused.exception.code, "owner_busy")
        self.agent("main-chat-c1")
        ledger = queue_sends.Ledger(queue_sends.database_path(self.project))
        try:
            ledger.enqueue("main-chat-c1", {"dispatchId": "d-1", "text": "다음 질의"})
            ledger.enqueue("main-solo", {"dispatchId": "d-2", "text": "단독 질의"})
        finally:
            ledger.close()
        refused = self.queue_cli("owner-detach", "--agent", PRIMARY, "--session", "main-chat-c1", "--actor", "human")
        self.assertEqual(refused["error"]["code"], "owner_busy")
        self.assertEqual(self.queue_cli("owner-join", "--agent", PRIMARY, "--session", "main-solo", "--actor", "human")
                         ["error"]["code"], "owner_busy")
        # Nothing changed.
        self.assertEqual(owners.numbers(self.runtime_root, self.room), NUMBERS)
        self.assertNotIn("detached", self.chat())

    def test_a_pending_reserved_start_holds_the_owner_in_its_chat(self):
        due = reservations.due_time(5, None)
        reservations.add(self.runtime_root, self.agents, {"agentId": "main-chat-c2", "role": "main"}, due, "확인")
        with self.assertRaises(ContractError) as refused:
            transition.detach(self.runtime_root, self.agents, PRIMARY, "main-chat-c2")
        self.assertEqual(refused.exception.code, "owner_busy")

    def test_the_first_session_and_unknown_sessions_do_not_detach(self):
        for agent, code in ((PRIMARY, "owner_primary"), ("main-solo", "owner_unknown"), ("main-other-c1", "owner_unknown")):
            with self.subTest(agent=agent), self.assertRaises(ContractError) as refused:
                transition.detach(self.runtime_root, self.agents, PRIMARY, agent)
            self.assertEqual(refused.exception.code, code)
        self.assertEqual(self.queue_cli("owner-detach", "--agent", PRIMARY, "--session", "main-chat-c1")["error"]["code"],
                         "invalid_arguments", "only the Human moves a session")

    def test_a_joined_single_gets_the_next_number_and_joins_the_room_and_routing(self):
        self.assertNotIn("main-solo", rooms.owners(self.agents, self.room))
        result = self.queue_cli("owner-join", "--agent", PRIMARY, "--session", "main-solo", "--actor", "human")
        self.assertEqual((result["transition"], result["agentId"], result["number"], result["single"]),
                         ("join", "main-solo", "A04", False))
        chat = self.chat()
        self.assertEqual(chat["joined"], ["main-solo"])
        self.assertEqual(next(owner for owner in chat["owners"] if owner["agentId"] == "main-solo")["number"], "A04")
        self.assertEqual(owners.primary_in(self.runtime_root, "main-solo"), PRIMARY)
        self.assertIn("main-solo", rooms.owners(self.agents, self.room))
        self.assertIn("main-solo", self.routed())
        # Its earlier question is its routing dialogue now, as any owner's latest request.
        dialogue = next(item for item in routing_commands.chat_view(self.runtime_root, self.agents, PRIMARY).owners
                        if item["agentId"] == "main-solo")["messages"]
        self.assertEqual(dialogue, [{"role": "user", "text": "question of main-solo"}])
        # The owners address it by its number; a held target may name it.
        self.assertEqual(rooms.resolve_recipient(self.runtime_root, self.agents, "main-chat-c2", "A04"), "main-solo")
        self.assertEqual(owners.set_target(self.runtime_root, self.room, 4)["target"]["agentId"], "main-solo")
        # Joined twice, or into a second chat, is refused.
        with self.assertRaises(ContractError) as again:
            transition.join(self.runtime_root, self.agents, PRIMARY, "main-solo")
        self.assertEqual(again.exception.code, "owner_member")
        self.agent("main-other")
        with self.assertRaises(ContractError) as elsewhere:
            transition.join(self.runtime_root, self.agents, "main-other", "main-solo")
        self.assertEqual(elsewhere.exception.code, "owner_member")
        # Detached again, it is a single once more; the number is gone.
        back = transition.detach(self.runtime_root, self.agents, PRIMARY, "main-solo")
        self.assertEqual(back["number"], "A04")
        self.assertEqual(owners.primary_in(self.runtime_root, "main-solo"), "main-solo")
        self.assertNotIn("joined", self.chat())
        # A number once issued is not issued again, though no session holds it now: an old `@A04` names no other session.
        self.assertEqual(transition.join(self.runtime_root, self.agents, PRIMARY, "main-solo")["number"], "A05")
        self.assertEqual(owners.read(self.runtime_root)["issued"], 5)

    def test_an_owner_detached_and_joined_back_is_the_same_session_with_a_new_number(self):
        transition.detach(self.runtime_root, self.agents, PRIMARY, "main-chat-c1")
        result = transition.join(self.runtime_root, self.agents, PRIMARY, "main-chat-c1")
        self.assertEqual((result["agentId"], result["number"]), ("main-chat-c1", "A04"))
        chat = self.chat()
        self.assertNotIn("detached", chat)
        self.assertNotIn("joined", chat, "its own session comes back without being recorded as joined")
        self.assertIn("main-chat-c1", rooms.owners(self.agents, self.room))
        # A detached owner may join another conductor chat as well.
        self.agent("main-other")
        transition.detach(self.runtime_root, self.agents, PRIMARY, "main-chat-c1")
        transition.join(self.runtime_root, self.agents, "main-other", "main-chat-c1")
        self.assertEqual(owners.primary_in(self.runtime_root, "main-chat-c1"), "main-other")
        self.assertIn("main-chat-c1", rooms.owners(self.agents, owners.owners_room("main-other")))
        self.assertNotIn("main-chat-c1", rooms.owners(self.agents, self.room))

    def test_a_number_given_back_by_a_record_without_issued_is_never_given_again(self):
        # 사용자님 2026-12-05, message 7e505fb8: a record written before `issued` existed (owners.json of the project) has no
        # `issued`; detaching its highest owner must not let the next owner take that number.
        self.assertEqual(owners.read(self.runtime_root)["issued"], 0)
        transition.detach(self.runtime_root, self.agents, PRIMARY, "main-chat-c2")
        self.assertEqual(owners.read(self.runtime_root)["issued"], 3)
        self.assertEqual(transition.join(self.runtime_root, self.agents, PRIMARY, "main-solo")["number"], "A04")

    def test_only_a_started_main_single_without_sessions_of_its_own_joins(self):
        self.agent("work-x", role="work")
        self.agent("main-solo-c1")
        for agent, code in (("work-x", "owner_not_single"), ("main-nobody", "owner_not_single"),
                            ("main-solo", "owner_has_owners"), (PRIMARY, "owner_primary")):
            with self.subTest(agent=agent), self.assertRaises(ContractError) as refused:
                transition.join(self.runtime_root, self.agents, PRIMARY, agent)
            self.assertEqual(refused.exception.code, code)

    def test_the_display_limit_refuses_a_join_as_it_refuses_another_owner(self):
        owners.set_limit(self.runtime_root, 3)
        with self.assertRaises(ContractError) as refused:
            transition.join(self.runtime_root, self.agents, PRIMARY, "main-solo")
        self.assertEqual(refused.exception.code, "owner_limit_reached")

    def test_direct_messages_stay_with_the_pair_across_moves_and_owners_room_traffic_follows_membership(self):
        dm = rooms.direct_room("main-chat-c1", "main-solo")
        self.send("main-chat-c1", "main-solo", "단독자에게 묻습니다")
        before = rooms.read(self.runtime_root, dm, None)[0]
        self.assertEqual(len(before), 1)
        # While owners of one chat, the owner and its chat's first session talk in the owners' room.
        self.assertFalse(rooms.separate_chats(self.agents, "main-chat", "main-chat-c1"))
        transition.detach(self.runtime_root, self.agents, PRIMARY, "main-chat-c1")
        self.assertEqual(rooms.read(self.runtime_root, dm, None)[0], before, "the direct messages stay")
        # Now a single, it talks to its former chat one to one, in their pair's direct room.
        self.assertTrue(rooms.separate_chats(self.agents, "main-chat", "main-chat-c1"))
        self.send("main-chat-c1", "main-chat", "이제 단독자입니다")
        self.assertEqual(len(rooms.read(self.runtime_root, rooms.direct_room("main-chat", "main-chat-c1"), None)[0]), 1)
        # The single joins: its direct messages with main-chat-c1 stay; with the chat's owners it shares the owners' room.
        transition.join(self.runtime_root, self.agents, PRIMARY, "main-solo")
        self.assertEqual(rooms.read(self.runtime_root, dm, None)[0], before)
        self.assertFalse(rooms.separate_chats(self.agents, "main-chat-c2", "main-solo"))
        self.send("main-solo", "main-chat-c2", "담당자끼리")
        entries = rooms.read(self.runtime_root, self.room, None)[0]
        self.assertEqual([(entry["from"]["agentId"], entry["to"]) for entry in entries], [("main-solo", "main-chat-c2")])
        peers = rooms.peers(self.agents, "main-solo")
        self.assertEqual(peers["ownersRoom"], self.room)
        self.assertIn("main-solo", [item["agentId"] for item in peers["owners"]])


if __name__ == "__main__":
    unittest.main()


class RetiredChatMembershipTests(unittest.TestCase):
    """사용자님 2026-12-06 (b74a0a48): a single that joined the conductor chat stayed that chat's owner after the chat was
    deleted or demoted, so routing, its screens and a new join followed a chat that no longer exists."""

    setUp, agent, routed = OwnerTransitionTests.setUp, OwnerTransitionTests.agent, OwnerTransitionTests.routed

    def designate(self, agent, chat_id="chat-1", demoted=()):
        (self.runtime_root / "conductor.json").write_text(json.dumps(
            {"schemaVersion": 1, "chatId": chat_id, "agentId": agent, "enabled": bool(chat_id), "designatedAt": None,
             "demoted": [{"chatId": "chat-" + item, "agentId": item} for item in demoted], "updatedAt": "2026-12-06T00:00:00Z"}))

    def test_a_single_joined_to_a_deleted_conductor_chat_is_a_single_again_and_can_join_the_next(self):
        self.designate(PRIMARY)
        self.assertEqual(transition.join(self.runtime_root, self.agents, PRIMARY, "main-solo")["number"], "A04")
        self.assertEqual(rooms.chat_of(self.agents, "main-solo"), PRIMARY)
        # The conductor chat's session is deleted and startup repair clears the designation (designation.recover).
        import shutil
        shutil.rmtree(self.agents / PRIMARY)
        self.designate(None, chat_id=None)
        stored = json.loads((self.runtime_root / owners.FILE).read_text())
        self.assertEqual(owners.primary_in(self.runtime_root, "main-solo"), "main-solo")
        self.assertEqual(rooms.chat_of(self.agents, "main-solo"), "main-solo")
        self.assertNotIn("main-solo", rooms.owners(self.agents, self.room))
        self.assertNotIn("main-solo", self.routed())
        # Nothing is rewritten by reading: the record keeps the deleted chat's entries.
        self.assertEqual(json.loads((self.runtime_root / owners.FILE).read_text()), stored)
        # The next conductor chat takes it with a new number; the deleted chat's record lets it go.
        self.agent("main-next")
        self.designate("main-next", chat_id="chat-2")
        result = transition.join(self.runtime_root, self.agents, "main-next", "main-solo")
        self.assertEqual(result["number"], "A05")
        self.assertEqual(owners.primary_in(self.runtime_root, "main-solo"), "main-next")
        old = owners.read(self.runtime_root)["chats"][self.room]
        self.assertNotIn("joined", old)
        self.assertNotIn("main-solo", old["numbers"].values())
        # The deleted chat's own sessions keep their numbers and labels.
        self.assertEqual(old["numbers"], NUMBERS)

    def test_a_demoted_conductor_chats_joined_single_returns_while_the_current_chats_owners_stay(self):
        self.agent("main-next")
        self.designate(PRIMARY)
        transition.join(self.runtime_root, self.agents, PRIMARY, "main-solo")
        self.agent("main-kept")
        transition.join(self.runtime_root, self.agents, PRIMARY, "main-kept")
        # The current conductor chat keeps the single it joined.
        self.assertEqual(owners.primary_in(self.runtime_root, "main-kept"), PRIMARY)
        # Another chat becomes the conductor; the earlier one is demoted.
        self.designate("main-next", chat_id="chat-2", demoted=(PRIMARY,))
        self.assertEqual(owners.primary_in(self.runtime_root, "main-solo"), "main-solo")
        self.assertEqual(owners.primary_in(self.runtime_root, "main-kept"), "main-kept")
        # Its own internal sessions are still its own (they are not singles).
        self.assertEqual(owners.primary_in(self.runtime_root, "main-chat-c1"), PRIMARY)
        # Turning the designation back restores the joined owners from the kept record.
        self.designate(PRIMARY)
        self.assertEqual(owners.primary_in(self.runtime_root, "main-solo"), PRIMARY)
