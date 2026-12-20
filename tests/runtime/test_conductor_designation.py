"""One conductor chat per project as a plugin record (refactoring unit P14, K15).

The extension keeps the designation in workspace state (`agentFactory.mainChat.conductorChats`, `conductorEnabled`) and
repairs it from the owner window's flow records (`conductor-chat.ts`, `chat-panel-manager.ts`). These cases pin the same
rules in `conductor.routing.designation`: the "E8 conductor" characterizations (names, rename refusals, the order of
recorded conductors) and the conductor-recovery cases, including concurrent ON on a fresh project. Unit E8 makes the
extension show this record.
"""
from __future__ import annotations

import runtime_test_home  # noqa: F401  Isolate runtime records from the real home.

import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import conductor_queue as queue_cli
from conductor.routing import designation
from screen import project as project_snapshot
from screen import store
from storage import paths as runtime_paths


def flow(chat_id, numbers, observed=None):
    return {"chatId": chat_id, "sessionRole": "conductor", "sessionNumbers": numbers,
            "routes": [{"observedAt": observed}] if observed else []}


# The original conductor holds A01-A06; the chat created by mistake holds A07 (extension conductor-recovery fixture).
ORIGINAL = flow("f3803963", {f"main-0775{suffix}": f"A0{index + 1}" for index, suffix in
                             enumerate(["", "-c1", "-c2", "-c3", "-c4", "-c5"])}, "2026-11-19T13:00:00Z")
DUPLICATE = flow("3afb09dc", {"main-83c0": "A07"}, "2026-11-24T19:10:00Z")


class NamesTests(unittest.TestCase):
    def test_the_conductor_chats_names_and_rename_refusals_are_fixed(self):
        # The extension "E8 conductor" characterization, same values.
        self.assertEqual(designation.CONDUCTOR_CHAT_TITLE, "지휘자")
        self.assertEqual(designation.DEMOTED_CONDUCTOR_TITLE, "지휘자 (정리됨)")
        self.assertEqual(designation.rename_refusal(True, "anything"), "fixed")
        self.assertEqual(designation.rename_refusal(False, "지휘자"), "reserved")
        self.assertEqual(designation.rename_refusal(False, " 지휘자 "), "reserved")
        self.assertIsNone(designation.rename_refusal(False, "my chat"))

    def test_recorded_conductors_are_ordered_by_lowest_owner_number_then_first_message_and_deleted_ones_drop_out(self):
        flows = [flow("late", {"main-l": "A07"}, "2026-11-24T00:00:00Z"),
                 flow("early", {"main-e": "A01", "main-e-c1": "A02"}, "2026-11-19T00:00:00Z"),
                 {"chatId": "single", "sessionRole": "single", "sessionNumbers": {}}, flow("gone", {"main-g": "A03"})]
        self.assertEqual(designation.recorded_conductors(flows, lambda agent: agent != "main-g"),
                         [{"chatId": "early", "agentId": "main-e"}, {"chatId": "late", "agentId": "main-l"}])

    def test_the_primary_session_comes_from_numbers_routes_or_outputs(self):
        record = {"chatId": "c", "sessionRole": "conductor", "sessionNumbers": {},
                  "routes": [{"agentId": "main-r-c2"}], "outputs": [{"runs": [{"agentId": "work-1"}]}]}
        self.assertEqual(designation.recorded_conductors([record], lambda agent: True), [{"chatId": "c", "agentId": "main-r"}])


class DesignationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.project = Path(self.temporary.name).resolve()
        binding = runtime_paths.resolve(self.project, create=True)
        self.runtime_root, self.agents = Path(binding["runtimeRoot"]), Path(binding["agentsRoot"])

    def agent(self, agent_id):
        run = self.agents / agent_id / "runs" / "run-1"
        run.mkdir(parents=True, exist_ok=True)
        (self.agents / agent_id / "session.json").write_text(json.dumps({"agentId": agent_id, "role": "main"}))
        (run / "state.json").write_text(json.dumps({"agentId": agent_id, "runId": "run-1", "status": "completed"}))

    def on(self, chat_id, agent_id=None, flows=()):
        return designation.turn_on(self.runtime_root, self.agents, chat_id=chat_id, agent_id=agent_id, flows=flows)

    def test_concurrent_on_requests_on_a_fresh_project_designate_one_conductor(self):
        results, barrier = [], threading.Barrier(4)

        def request(chat_id):
            barrier.wait()
            results.append(self.on(chat_id))
        threads = [threading.Thread(target=request, args=("panel-" + str(index),)) for index in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        chosen = {result["conductor"]["chatId"] for result in results}
        self.assertEqual(len(chosen), 1, results)
        self.assertEqual(sum(result["created"] for result in results), 1, "only one request creates the conductor")
        self.assertEqual(designation.read(self.runtime_root)["chatId"], chosen.pop())
        self.assertTrue(designation.read(self.runtime_root)["enabled"])

    def test_on_reopens_the_recorded_conductor_and_creates_no_new_one(self):
        self.agent("main-0775")
        first = self.on("f3803963", "main-0775")
        again = self.on("new-panel")
        self.assertTrue(first["created"])
        self.assertEqual((again["conductor"]["chatId"], again["created"]), ("f3803963", False))

    def test_on_recovers_the_earliest_recorded_conductor_from_the_flow_records_when_the_designation_is_empty(self):
        for agent in [*ORIGINAL["sessionNumbers"], *DUPLICATE["sessionNumbers"]]:
            self.agent(agent)
        result = self.on("new-panel", flows=[DUPLICATE, ORIGINAL])
        self.assertEqual((result["conductor"]["chatId"], result["conductor"]["agentId"], result["created"]),
                         ("f3803963", "main-0775", False))
        self.assertEqual([item["chatId"] for item in result["demoted"]], ["3afb09dc"], "the later one is demoted")
        self.assertTrue(self.agents.joinpath("main-83c0").is_dir(), "the demoted chat's records are kept")

    def test_a_conductor_designated_after_its_predecessor_was_deleted_demotes_the_old_record(self):
        # Extension conductor-recovery "case 2": the deleted conductor's owners must not be counted beside the new one's.
        result = self.on("new-panel", flows=[ORIGINAL])
        self.assertEqual((result["conductor"]["chatId"], result["created"]), ("new-panel", True))
        self.assertEqual([(item["chatId"], item["agentId"]) for item in result["demoted"]], [("f3803963", "main-0775")])
        self.assertEqual(designation.recover(self.runtime_root, self.agents, [ORIGINAL])["changed"], False)

    def test_a_deleted_conductor_chat_is_never_kept_even_before_its_first_session(self):
        self.on("deleted-panel")
        replaced = designation.turn_on(self.runtime_root, self.agents, chat_id="new-panel", deleted=["deleted-panel"])
        self.assertEqual((replaced["conductor"]["chatId"], replaced["created"]), ("new-panel", True))
        self.assertEqual([item["chatId"] for item in replaced["demoted"]], ["deleted-panel"])
        for agent in ORIGINAL["sessionNumbers"]:
            self.agent(agent)
        kept = designation.recover(self.runtime_root, self.agents, [ORIGINAL], deleted=["f3803963"])
        self.assertEqual(kept["conductor"]["chatId"], "new-panel", "a deleted recorded conductor is not taken back")

    def test_recover_without_a_kept_conductor_demotes_nothing(self):
        repaired = designation.recover(self.runtime_root, self.agents, [ORIGINAL])
        self.assertEqual((repaired["conductor"]["chatId"], repaired["demoted"]), (None, []))

    def test_a_recorded_conductor_whose_session_no_longer_exists_is_not_recovered(self):
        result = self.on("new-panel", flows=[ORIGINAL])
        self.assertEqual((result["conductor"]["chatId"], result["created"]), ("new-panel", True))
        designation.bind(self.runtime_root, "new-panel", "main-gone")
        replaced = self.on("other-panel")
        self.assertEqual((replaced["conductor"]["chatId"], replaced["created"]), ("other-panel", True),
                         "a designated conductor whose session was deleted is replaced")
        self.assertEqual(replaced["demoted"], [{"chatId": "new-panel", "agentId": "main-gone", "at": replaced["demoted"][0]["at"]}])

    def test_a_conductor_chat_whose_session_was_deleted_is_designated_without_it_and_follows_its_new_session(self):
        # 사용자님 2026-12-06 (b74a0a48): chat f3803963 kept main-0775 after the session directory was removed; ON
        # recorded the deleted session again, so the chat's new session was never recorded and the next repair dropped it.
        result = self.on("f3803963", "main-0775", flows=[ORIGINAL])
        self.assertEqual((result["conductor"]["chatId"], result["conductor"]["agentId"]), ("f3803963", None))
        self.assertEqual(result["demoted"], [], "the chat that stays the conductor is not shown as demoted")
        self.assertEqual(designation.read(self.runtime_root)["demoted"], [])
        # Its next message starts a new session, which the designation records (the extension's bind is an ON).
        self.agent("main-new")
        followed = self.on("f3803963", "main-new", flows=[ORIGINAL])
        self.assertEqual((followed["conductor"]["chatId"], followed["conductor"]["agentId"], followed["demoted"]),
                         ("f3803963", "main-new", []))
        # A restart's repair keeps it: its session exists now.
        repaired = designation.recover(self.runtime_root, self.agents, [ORIGINAL])
        self.assertEqual((repaired["conductor"]["chatId"], repaired["conductor"]["agentId"], repaired["changed"]),
                         ("f3803963", "main-new", False))

    def test_a_designation_naming_a_deleted_session_follows_the_chats_new_session(self):
        self.agent("main-old")
        self.on("panel-a", "main-old")
        import shutil
        shutil.rmtree(self.agents / "main-old")
        self.agent("main-new")
        followed = self.on("panel-a", "main-new")
        self.assertEqual((followed["conductor"]["chatId"], followed["conductor"]["agentId"]), ("panel-a", "main-new"))
        self.assertEqual(followed["demoted"], [])
        self.assertEqual(designation.read(self.runtime_root)["demoted"], [])

    def test_a_live_designated_session_is_kept_and_a_missing_one_is_never_recorded(self):
        self.agent("main-a")
        self.agent("main-b")
        self.on("panel-a", "main-a")
        # The recorded session still exists: another session of the chat does not replace it.
        self.assertEqual(self.on("panel-a", "main-b")["conductor"]["agentId"], "main-a")
        # A chat designated before its first session (a normal reservation) records no deleted session.
        self.on("panel-b")
        designation.turn_off(self.runtime_root)
        (self.runtime_root / "conductor.json").unlink()
        self.assertEqual(self.on("panel-c", "main-gone")["conductor"]["agentId"], None)
        self.assertEqual(self.on("panel-c", "main-gone")["conductor"]["agentId"], None)
        self.assertEqual(self.on("panel-c", "main-b")["conductor"]["agentId"], "main-b")

    def test_recover_with_two_conductor_chats_keeps_the_earlier_one_and_is_unchanged_on_repeat(self):
        for agent in [*ORIGINAL["sessionNumbers"], *DUPLICATE["sessionNumbers"]]:
            self.agent(agent)
        self.on("3afb09dc", "main-83c0")
        repaired = designation.recover(self.runtime_root, self.agents, [ORIGINAL, DUPLICATE])
        self.assertEqual(repaired["conductor"]["chatId"], "f3803963")
        self.assertTrue(repaired["changed"])
        self.assertEqual([item["chatId"] for item in repaired["demoted"]], ["3afb09dc"])
        repeat = designation.recover(self.runtime_root, self.agents, [ORIGINAL, DUPLICATE])
        self.assertFalse(repeat["changed"], "a project with one recorded conductor is left unchanged")
        self.assertEqual(len(designation.read(self.runtime_root)["demoted"]), 1)

    def test_off_keeps_the_record_and_on_reopens_the_same_chat(self):
        self.agent("main-a")
        self.on("panel-a", "main-a")
        off = designation.turn_off(self.runtime_root)
        self.assertEqual((off["enabled"], off["chatId"]), (False, "panel-a"))
        self.assertEqual(self.on("panel-b")["conductor"]["chatId"], "panel-a")

    def test_the_project_snapshot_carries_the_designation_only_once_one_is_recorded(self):
        location = store.locate(self.project)
        body, _active = project_snapshot.build(location)
        self.assertNotIn("conductor", body)
        self.agent("main-a")
        self.on("panel-a", "main-a")
        body, _active = project_snapshot.build(location)
        self.assertEqual({key: body["conductor"][key] for key in ("enabled", "chatId", "agentId", "title")},
                         {"enabled": True, "chatId": "panel-a", "agentId": "main-a", "title": "지휘자"})
        designation.turn_off(self.runtime_root)
        body, _active = project_snapshot.build(location)
        self.assertEqual((body["conductor"]["enabled"], body["conductor"]["chatId"]), (False, "panel-a"))

    def cli(self, *arguments):
        emitted = []
        with mock.patch.object(queue_cli, "emit", emitted.append):
            queue_cli.main([*arguments, "--project-root", str(self.project)])
        return emitted[-1]

    def test_the_on_off_and_designation_commands(self):
        self.assertIsNone(self.cli("designation")["conductor"])
        on = self.cli("conductor-on", "--chat-id", "panel-a")
        self.assertEqual((on["conductor"]["chatId"], on["created"]), ("panel-a", True))
        self.assertEqual(self.cli("conductor-on", "--chat-id", "panel-b")["conductor"]["chatId"], "panel-a")
        self.assertFalse(self.cli("conductor-off")["conductor"]["enabled"])
        self.assertEqual(self.cli("designation")["conductor"]["chatId"], "panel-a")
        flows = self.project / "flows.json"
        flows.write_text(json.dumps([ORIGINAL]))
        self.agent("main-0775")
        recovered = self.cli("conductor-recover", "--flows-file", str(flows))
        self.assertEqual(recovered["conductor"]["chatId"], "f3803963")


if __name__ == "__main__":
    unittest.main()
