"""Old conductor records stay readable after the conductor removal (사용자님 2026-12-20, message 98f90619).

The removed conductor left `conductor.json` (its designation), `owners.json` (its owner set) with older per-room
`numbers.json` files, its owners' rooms and a queue file that also holds the conductor queue's own tables. Each still
loads through the snapshot and the CLI JSON the extension reads, read-only, and no read changes a byte of any record.
"""
from __future__ import annotations

import runtime_test_home  # noqa: F401  Isolate runtime records from the real home.

import contextlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import chat_queue as queue_cli
import messages as messages_cli
from owners import former_conductor as records
from owners.queue import sends
from screen import project as project_snapshot
from screen import store
from storage import paths as runtime_paths
from storage import team_messages

OWNERS_RECORD = {"schemaVersion": 1, "limit": 3, "issued": 4, "updatedAt": "2026-12-10T00:00:00Z", "chats": {
    "owners-main-ui": {"numbers": {"A01": "main-ui", "A02": "main-ui-c1", "A03": "main-ui-c2"},
                       "labels": {"main-ui-c1": "확장 화면"}, "closed": {"main-ui-c2": "2026-12-09T00:00:00Z"},
                       "target": "main-ui-c1", "joined": {"main-solo": "2026-12-08T00:00:00Z"}},
    "owners-main-old": {"numbers": {"A04": "main-old"}, "labels": {}, "closed": {}}}}
DESIGNATION = {"schemaVersion": 1, "enabled": True, "chatId": "chat-ui", "agentId": "main-ui",
               "designatedAt": "2026-12-01T00:00:00Z",
               "demoted": [{"chatId": "chat-old", "agentId": "main-old", "at": "2026-12-02T00:00:00Z"}]}
# Tables only the removed conductor queue wrote into the shared queue file.
CONDUCTOR_TABLES = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE chats(id TEXT PRIMARY KEY, policy TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE requests(id TEXT PRIMARY KEY, chat_id TEXT, status TEXT, version INTEGER);
INSERT INTO meta VALUES ('schemaVersion', '7');
INSERT INTO chats VALUES ('chat-ui', '{}', 1.0);
INSERT INTO requests VALUES ('request-1', 'chat-ui', 'completed', 3);
"""


class ConductorRecordTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.project = Path(temporary.name).resolve()
        binding = runtime_paths.resolve(self.project, create=True)
        self.runtime_root, self.agents = Path(binding["runtimeRoot"]), Path(binding["agentsRoot"])
        for name in ("main-ui", "main-ui-c1", "main-old", "main-solo"):
            self.session(name)
        (self.runtime_root / "owners.json").write_text(json.dumps(OWNERS_RECORD, ensure_ascii=False))
        (self.runtime_root / "conductor.json").write_text(json.dumps(DESIGNATION))
        # An owners' room the owner set never absorbed: its numbers file is still read.
        legacy = self.runtime_root / "rooms" / "owners-main-legacy"
        legacy.mkdir(parents=True)
        (legacy / "numbers.json").write_text(json.dumps({"numbers": {"A09": "main-legacy"}}))
        room = self.runtime_root / "rooms" / "owners-main-ui"
        room.mkdir(parents=True)
        self.post = {"schemaVersion": 1, "kind": "room-post", "id": "msg-20261210T000000000000Z-0a1b2c3d",
                     "room": "owners-main-ui", "from": {"agentId": "main-ui-c1", "role": "main"},
                     "text": "@A01 화면 쪽 끝났습니다", "mentions": ["main-ui"], "createdAt": "2026-12-10T00:00:00Z"}
        (room / (self.post["id"] + ".json")).write_text(json.dumps(self.post, ensure_ascii=False))

    def session(self, agent_id, role="main"):
        run = self.agents / agent_id / "runs" / "run-1"
        run.mkdir(parents=True, exist_ok=True)
        (self.agents / agent_id / "session.json").write_text(json.dumps(
            {"agentId": agent_id, "role": role, "provider": "codex", "projectRoot": str(self.project)}))
        state = {"agentId": agent_id, "runId": "run-1", "role": role, "provider": "codex", "status": "completed",
                 "acceptedAt": "2026-12-03T00:00:00Z", "statePath": str(run / "state.json")}
        (run / "state.json").write_text(json.dumps(state))
        return state

    def cli(self, module, *arguments, state=None):
        environment = {key: value for key, value in os.environ.items() if key != team_messages.PARENT_STATE_ENV}
        if state is not None:
            environment[team_messages.PARENT_STATE_ENV] = state["statePath"]
        emitted = []
        with mock.patch.dict(os.environ, environment, clear=True):
            if module is queue_cli:  # This CLI writes through its `emit`; messages.py writes to sys.stdout.
                with mock.patch.object(queue_cli, "emit", emitted.append):
                    module.main([*arguments, "--project-root", str(self.project)])
                return emitted[0]
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                module.main([*arguments, "--project-root", str(self.project)])
        return json.loads(output.getvalue())

    def recorded(self):
        """Every record file's bytes, to prove the reads changed nothing."""
        return {path: path.read_bytes() for path in sorted(self.runtime_root.rglob("*"))
                if path.is_file() and path.suffix == ".json" and "screen" not in path.parts}

    def test_the_owner_set_and_designation_load_read_only_through_the_snapshot_and_the_cli(self):
        before = self.recorded()
        body, _ = project_snapshot.build(store.locate(self.project))
        owners, conductor = body["owners"], body["formerConductor"]
        self.assertTrue(owners["readOnly"])
        self.assertEqual(owners["limit"], {"count": 3, "recorded": True})
        chats = {chat["room"]: chat for chat in owners["chats"]}
        self.assertEqual(set(chats), {"owners-main-ui", "owners-main-old", "owners-main-legacy"})
        ui = chats["owners-main-ui"]
        self.assertEqual([(entry["agentId"], entry["number"], entry["closed"]) for entry in ui["owners"]],
                         [("main-ui", "A01", False), ("main-ui-c1", "A02", False), ("main-ui-c2", "A03", True)])
        self.assertEqual(ui["owners"][1]["label"], "확장 화면")
        self.assertEqual(ui["owners"][2]["closedAt"], "2026-12-09T00:00:00Z")
        self.assertEqual(ui["target"], {"agentId": "main-ui-c1", "number": "A02"})
        self.assertEqual(ui["joined"], ["main-solo"])
        self.assertEqual([entry["started"] for entry in ui["owners"]], [True, True, False])
        # The kept conductor chat's room is current; the demoted and the other rooms were retired.
        self.assertEqual({room: chat["retired"] for room, chat in chats.items()},
                         {"owners-main-ui": False, "owners-main-old": True, "owners-main-legacy": True})
        self.assertEqual(chats["owners-main-legacy"]["owners"][0]["number"], "A09")
        self.assertTrue(all("actions" not in chat and all("actions" not in entry for entry in chat["owners"])
                            for chat in owners["chats"]), "an old record offers no action")
        self.assertEqual(conductor, {"readOnly": True, "enabled": False, "recordedEnabled": True, "chatId": "chat-ui",
                                     "agentId": "main-ui", "title": "지휘자", "designatedAt": "2026-12-01T00:00:00Z",
                                     "started": True, "demoted": [{**DESIGNATION["demoted"][0], "title": "지휘자 (정리됨)"}]})
        self.assertEqual(self.cli(messages_cli, "owners")["owners"], owners)
        self.assertEqual(self.recorded(), before, "reading changes no record")

    def test_an_old_owners_room_is_read_by_the_human_and_closed_to_runs(self):
        before = self.recorded()
        listed = {item["room"]: item for item in self.cli(messages_cli, "rooms")["rooms"]}
        self.assertEqual((listed["owners-main-ui"]["kind"], listed["owners-main-ui"]["entries"]), ("owners", 1))
        view = self.cli(messages_cli, "room", "--room", "owners-main-ui")
        self.assertEqual((view["roomKind"], view["members"]), ("owners", []))
        self.assertEqual([(entry["id"], entry["text"]) for entry in view["entries"]], [(self.post["id"], self.post["text"])])
        state = self.session("main-ui")
        denied = self.cli(messages_cli, "post", "--room", "owners-main-ui", "--message", "hello", state=state)
        self.assertEqual(denied["error"]["code"], "room_denied")
        self.assertEqual(self.recorded(), before)

    def test_a_queue_file_with_the_conductor_queue_tables_still_serves_the_ledger(self):
        path = sends.database_path(self.project)
        self.assertEqual(path.name, "conductor-queue.sqlite3", "the ledger keeps its old file name")
        with contextlib.closing(sqlite3.connect(path)) as connection:
            connection.executescript(CONDUCTOR_TABLES)
        enqueued = self.cli(queue_cli, "enqueue", "--agent", "main-ui", "--input-json",
                            json.dumps({"dispatchId": "dispatch-old-1", "text": "이어서 해 주세요"}))
        self.assertEqual((enqueued["kind"], enqueued["status"]), ("queue-input", "queued"))
        queue = self.cli(queue_cli, "queue", "--agent", "main-ui")
        self.assertEqual([item["text"] for item in queue["items"]], ["이어서 해 주세요"])
        with contextlib.closing(sqlite3.connect(path)) as connection:
            self.assertEqual(connection.execute("SELECT id, status, version FROM requests").fetchall(),
                             [("request-1", "completed", 3)], "the conductor queue's rows stay")

    def test_no_record_means_no_field(self):
        for name in ("owners.json", "conductor.json"):
            (self.runtime_root / name).unlink()
        (self.runtime_root / "rooms" / "owners-main-legacy" / "numbers.json").unlink()
        self.assertIsNone(records.owners(self.runtime_root, self.agents))
        self.assertIsNone(records.designation(self.runtime_root, self.agents))
        body, _ = project_snapshot.build(store.locate(self.project))
        self.assertNotIn("owners", body)
        self.assertNotIn("formerConductor", body)

    def test_a_malformed_record_reads_as_empty(self):
        (self.runtime_root / "owners.json").write_text("{not json")
        (self.runtime_root / "conductor.json").write_text("[]")
        self.assertEqual([chat["room"] for chat in records.owners(self.runtime_root, self.agents)["chats"]],
                         ["owners-main-legacy"])
        self.assertIsNone(records.designation(self.runtime_root, self.agents))


if __name__ == "__main__":
    unittest.main()
