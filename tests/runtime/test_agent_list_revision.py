import runtime_test_home  # noqa: F401  (isolates the runtime home)
import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from native_fixtures import runtime as rt


class AgentListRevisionTests(unittest.TestCase):
    """`exec.py list` names its revision; a caller holding it gets a small unchanged answer until a session changes."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for agent in ("main-alpha", "work-beta"):
            self.add_agent(agent)

    def add_agent(self, agent: str) -> None:
        role = agent.split("-")[0]
        rt.create_run(project_root=self.root, agent_id=agent, actor="main", request=b"list revision",
                      session={"role": role, "maxAttempts": 1})
        rt.atomic_write_json(rt.session_file(self.root, agent), {"agentId": agent, "role": role})

    def list(self, *extra: str) -> dict:
        with patch.object(rt, "emit") as emitted, redirect_stdout(io.StringIO()):
            self.assertEqual(rt.main(["list", "--project-root", str(self.root), *extra]), 0)
        return emitted.call_args.args[0]

    def assert_changed(self, revision: str) -> dict:
        document = self.list("--known-revision", revision)
        self.assertEqual(document["kind"], "agent-list")
        self.assertNotEqual(document["revision"], revision)
        return document

    def test_full_list_keeps_its_shape_and_adds_revision_and_watch(self):
        document = self.list()
        self.assertEqual(document["kind"], "agent-list")
        self.assertEqual(sorted(agent["agentId"] for agent in document["agents"]), ["main-alpha", "work-beta"])
        self.assertRegex(document["revision"], r"^[0-9a-f]{64}$")
        watch = document["watch"]
        self.assertEqual(Path(watch["root"]), rt.agent_root(self.root, create=False))
        self.assertEqual(watch["paths"], [".", "main-alpha/session.json", "work-beta/session.json"])
        # The same records give the same revision; no token keeps the old answer.
        self.assertEqual(self.list()["revision"], document["revision"])

    def test_unchanged_answer_until_a_session_is_added_changed_or_removed(self):
        revision = self.list()["revision"]
        unchanged = self.list("--known-revision", revision)
        self.assertEqual(unchanged["kind"], "agent-list-unchanged")
        self.assertEqual(unchanged["revision"], revision)
        self.assertNotIn("agents", unchanged)

        # A session record rewritten (atomic replace) is read again at once.
        session_path = rt.session_file(self.root, "work-beta")
        session = json.loads(session_path.read_text(encoding="utf-8"))
        rt.atomic_write_json(session_path, {**session, "title": "renamed"})
        changed = self.assert_changed(revision)
        self.assertEqual(next(a for a in changed["agents"] if a["agentId"] == "work-beta")["title"], "renamed")
        revision = changed["revision"]
        self.assertEqual(self.list("--known-revision", revision)["kind"], "agent-list-unchanged")

        # A new agent appears at once.
        self.add_agent("work-gamma")
        added = self.assert_changed(revision)
        self.assertIn("work-gamma", [agent["agentId"] for agent in added["agents"]])
        revision = added["revision"]

        # A deleted agent disappears at once.
        shutil.rmtree(rt.agent_root(self.root, create=False) / "work-gamma")
        removed = self.assert_changed(revision)
        self.assertNotIn("work-gamma", [agent["agentId"] for agent in removed["agents"]])
        self.assertEqual(removed["revision"], self.list()["revision"])

    def test_unknown_revision_gets_the_full_list(self):
        document = self.list("--known-revision", "0" * 64)
        self.assertEqual(document["kind"], "agent-list")
        self.assertEqual(len(document["agents"]), 2)

    def merged(self, held: dict, part: dict) -> list:
        """What a reader holding `held` has after replacing the part's named records, in the part's folder order."""
        records = dict(zip(held["agentNames"], held["agents"], strict=True))
        records.update(dict(zip(part["agentNames"], part["agents"], strict=True)))
        names = [path.split("/")[0] for path in part["watch"]["paths"][1:]]
        return [records[name] for name in names if name in records]

    def test_full_list_names_the_folder_of_each_record(self):
        broken = rt.agent_root(self.root, create=False) / "work-broken"
        broken.mkdir()
        (broken / "session.json").write_text("{", encoding="utf-8")
        document = self.list()
        self.assertEqual(document["agentNames"], ["main-alpha", "work-beta"])
        self.assertEqual([agent["agentId"] for agent in document["agents"]], document["agentNames"])
        self.assertIn("work-broken/session.json", document["watch"]["paths"])

    def test_part_prints_only_the_named_records_with_the_whole_revision(self):
        held = self.list()
        session_path = rt.session_file(self.root, "work-beta")
        session = json.loads(session_path.read_text(encoding="utf-8"))
        rt.atomic_write_json(session_path, {**session, "status": "running"})
        # A named agent is read even when the held revision is current: the caller saw its file change.
        part = self.list("--part", "--agent", "work-beta", "--known-revision", held["revision"])
        self.assertEqual(part["kind"], "agent-list-part")
        self.assertEqual(part["agentNames"], ["work-beta"])
        self.assertEqual(part["agents"][0]["status"], "running")
        full = self.list()
        self.assertEqual(part["revision"], full["revision"])
        self.assertEqual(part["watch"], full["watch"])
        self.assertEqual(self.merged(held, part), full["agents"])

    def test_part_shows_added_and_removed_agents(self):
        held = self.list()
        self.add_agent("work-gamma")
        shutil.rmtree(rt.agent_root(self.root, create=False) / "main-alpha")
        # Nothing named: only the folder changed, so the part lists the agents and no record.
        names = self.list("--part", "--known-revision", held["revision"])
        self.assertEqual(names["kind"], "agent-list-part")
        self.assertEqual(names["agents"], [])
        self.assertEqual(names["watch"]["paths"], [".", "work-beta/session.json", "work-gamma/session.json"])
        part = self.list("--part", "--agent", "work-gamma", "--agent", "main-alpha")
        self.assertEqual(part["agentNames"], ["work-gamma"], "a removed agent has no record to print")
        self.assertEqual(self.merged(held, part), self.list()["agents"])
        # Nothing named and nothing changed: the small answer.
        self.assertEqual(self.list("--part", "--known-revision", part["revision"])["kind"], "agent-list-unchanged")

    def test_agent_needs_part_and_a_valid_identity(self):
        for extra, code in ((("--agent", "work-beta"), "invalid_arguments"), (("--part", "--agent", "../escape"), "invalid_agent_id")):
            with patch.object(rt, "emit") as emitted, redirect_stdout(io.StringIO()):
                self.assertNotEqual(rt.main(["list", "--project-root", str(self.root), *extra]), 0)
            self.assertEqual(emitted.call_args.args[0]["error"]["code"], code)

    def test_same_size_rewrite_in_place_changes_the_revision(self):
        revision = self.list()["revision"]
        path = rt.session_file(self.root, "main-alpha")
        text = path.read_text(encoding="utf-8")
        info = path.stat()
        with path.open("w", encoding="utf-8") as handle:
            handle.write(text)
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000))
        self.assert_changed(revision)


if __name__ == "__main__":
    unittest.main()
