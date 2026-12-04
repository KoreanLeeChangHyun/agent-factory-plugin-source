"""The `history` snapshot fields the extension's timeline reads (refactoring unit E4, runtime/screen/history.py).

The extension no longer reads run files for conversation history: the page selects one conversation's finished
runs, carries each run's Goal mode, interview questions and generated images, the earlier conversations and the
fork source. These are the rules `AgentFactoryClient.history/conversations` applied before (agent-client.ts).
"""
from __future__ import annotations

import base64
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
from screen import agent as screen_agent
from contracts import screen as contract
from screen import history, images, publish, store
from storage import screen_changes
from storage import paths as runtime_paths
from storage.errors import ContractError
from storage.files import atomic_write, atomic_write_json

PLUGIN = Path(__file__).resolve().parents[2]
PNG = bytes([137, 80, 78, 71, 13, 10, 26, 10]) + bytes(8)
JPEG = b"\xff\xd8\xff" + bytes(8)
QUESTION = {"id": "q-1", "current": 1, "total": 1, "text": "Which?", "yesNo": False, "options": []}


def load_exec():
    spec = importlib.util.spec_from_file_location("exec_screen_history", PLUGIN / "scripts" / "exec.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class HistorySnapshotTests(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="af-screen-history-")
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.runtime = load_exec()
        self.project = self.base / "project"
        self.project.mkdir()
        binding = runtime_paths.resolve(self.project, create=True)
        self.agents = Path(binding["agentsRoot"])
        self.location = store.locate(self.project)

    def session(self, agent_id: str, **fields):
        (self.agents / agent_id / "runs").mkdir(parents=True, exist_ok=True)
        atomic_write_json(self.agents / agent_id / "session.json", {
            "agentId": agent_id, "role": "main", "provider": "codex", "projectRoot": str(self.project), "sessionId": None,
            **fields})

    def add_run(self, agent_id: str, conversation: str | None, status: str | None = "completed", events=(),
            options=None) -> str:
        session = {"role": "main", "maxAttempts": 1, **({"conversationId": conversation} if conversation else {})}
        prepared = self.runtime.create_run(project_root=self.project, agent_id=agent_id, actor="human",
                                           request=f"request {conversation}".encode(), session=session,
                                           **({"execution_options": options} if options else {}))
        path = Path(prepared["statePath"])
        if events:
            atomic_write(path.parent / "events.jsonl", "".join(line if isinstance(line, str) else json.dumps(line) + "\n"
                                                               for line in events).encode())
        if status:
            atomic_write(path.parent / "result.md", b"answer\n")
            self.runtime.mark_terminal(path, status)
        time.sleep(0.002)  # Run ids sort by time.
        return path.parent.name

    def page(self, agent_id="main-one", **options):
        document = history.publish(self.location, agent_id, **options)
        return store.read(history.page_path(self.location, document, options.get("conversation"), options.get("before"),
                                            options.get("limit", history.DEFAULT_LIMIT)))

    def test_a_conversation_page_holds_its_finished_runs_oldest_last(self):
        self.session("main-one", conversationId="conv-old")
        old = [self.add_run("main-one", "conv-old") for _ in range(2)]
        self.session("main-one", conversationId="conv-new")
        new = [self.add_run("main-one", "conv-new") for _ in range(3)]
        running = self.add_run("main-one", "conv-new", status=None)
        page = self.page(conversation="current", limit=2)
        self.assertEqual([entry["runId"] for entry in page["entries"]], [new[2], new[1]])
        self.assertEqual(page["page"]["next"], new[1])
        self.assertEqual(page["conversation"], {"id": "conv-new", "current": "conv-new"})
        older = self.page(conversation="current", limit=2, before=page["page"]["next"])
        self.assertEqual([entry["runId"] for entry in older["entries"]], [new[0]])
        self.assertIsNone(older["page"]["next"])
        archived = self.page(conversation="conv-old", limit=50)
        self.assertEqual([entry["runId"] for entry in archived["entries"]], [old[1], old[0]])
        everything = self.page(conversation="current", limit=None)
        self.assertEqual([entry["runId"] for entry in everything["entries"]], new[::-1])
        self.assertIsNone(everything["page"]["limit"])
        self.assertNotIn(running, [entry["runId"] for entry in everything["entries"]])
        # Without a conversation the page keeps every run, as before unit E4.
        self.assertEqual(self.page(limit=1)["entries"][0]["runId"], running)
        self.assertEqual(self.page(conversation="none", limit=5)["entries"], [])
        with self.assertRaises(ContractError):
            self.page(conversation="../bad")

    def test_earlier_conversations_count_finished_runs(self):
        self.session("main-one")
        self.add_run("main-one", None)
        self.session("main-one", conversationId="conv-a")
        first = self.add_run("main-one", "conv-a")
        self.add_run("main-one", "conv-a")
        self.add_run("main-one", "conv-a", status=None)
        self.session("main-one", conversationId="conv-b")
        self.add_run("main-one", "conv-b")
        groups = self.page(conversation="current")["conversations"]
        self.assertEqual([(group["conversationId"], group["runCount"]) for group in groups], [("conv-a", 2), (None, 1)])
        state = json.loads((self.agents / "main-one" / "runs" / first / "state.json").read_text())
        self.assertEqual(groups[0]["startedAt"], state["acceptedAt"])

    def test_conversation_requests_list_each_finished_runs_request(self):
        # single-uiux H: the chat's conversation list is titled and searched by these requests (`screen.py conversations`).
        self.session("main-one")
        none = self.add_run("main-one", None)
        self.session("main-one", conversationId="conv-a")
        first = self.add_run("main-one", "conv-a", options={"goalMode": True})
        second = self.add_run("main-one", "conv-a")
        self.add_run("main-one", "conv-a", status=None)
        (self.agents / "main-one" / "runs" / second / "request.md").unlink()
        self.session("main-one", conversationId="conv-b")
        self.add_run("main-one", "conv-b")
        screen_before = sorted(str(path) for path in self.location.screen_root.rglob("*"))
        listed = history.conversation_requests(self.location, "main-one")
        self.assertEqual((listed["kind"], listed["agentId"]), ("screen-conversations", "main-one"))
        # The same groups as the agent snapshot, each with its finished runs' requests oldest first; the current
        # conversation and running runs are left out, and a missing request is null.
        groups = [{key: value for key, value in group.items() if key != "requests"} for group in listed["conversations"]]
        self.assertEqual(groups, screen_agent.conversations(list(screen_agent.run_states(self.agents / "main-one")), "conv-b"))
        self.assertEqual([[(item["runId"], item["request"], item["goalMode"]) for item in group["requests"]]
                          for group in listed["conversations"]],
                         [[(first, "request conv-a", True), (second, None, False)], [(none, "request None", False)]])
        self.assertTrue(all(set(item) == {"runId", "taskMode", "goalMode", "request"}
                            for group in listed["conversations"] for item in group["requests"]))
        self.assertEqual(sorted(str(path) for path in self.location.screen_root.rglob("*")), screen_before,
                         "listing writes no snapshot")
        # The basis is the agent snapshot's historyBasis for the same records.
        self.assertEqual(listed["basis"], screen_agent.build(self.location, "main-one")[0]["historyBasis"])
        # The command prints the same document.
        output = subprocess.run([sys.executable, str(PLUGIN / "scripts" / "screen.py"), "conversations", "--agent", "main-one",
                                 "--project-root", str(self.project)], capture_output=True, text=True, check=True,
                                env={**os.environ})
        self.assertEqual(json.loads(output.stdout), listed)
        refused = subprocess.run([sys.executable, str(PLUGIN / "scripts" / "screen.py"), "conversations", "--agent", "../x",
                                  "--project-root", str(self.project)], capture_output=True, text=True, env={**os.environ})
        self.assertEqual(refused.returncode, 2)
        self.assertEqual(json.loads(refused.stdout)["error"]["code"], "invalid_agent_id")

    def test_entries_carry_goal_mode_questions_and_images(self):
        self.session("main-one", conversationId="conv-one")
        lines = ["\n", json.dumps({"type": "interview.question", "question": QUESTION}) + "\n", "not json\n",
                 {"type": "item.completed", "item": {"id": "img-1", "type": "imageGeneration",
                                                     "result": "data:image/png;base64," + base64.b64encode(PNG).decode()}},
                 {"type": "item.started", "item": {"id": "img-2", "type": "image_generation_call"}},
                 {"type": "item.completed", "item": {"id": "tool-1", "type": "mcp_tool_call", "server": "agent-factory",
                                                     "tool": "imagegen", "result": {"content": [
                                                         {"type": "image", "data": base64.b64encode(JPEG).decode()},
                                                         {"type": "image", "data": "%%"}]}}},
                 {"type": "item.completed", "item": {"id": "read-1", "type": "mcp_tool_call", "tool": "read_image",
                                                     "result": base64.b64encode(PNG).decode()}}]
        run_id = self.add_run("main-one", "conv-one", events=lines, options={"goalMode": True})
        entry = self.page(conversation="current")["entries"][0]
        self.assertEqual(entry["runId"], run_id)
        self.assertIs(entry["goalMode"], True)
        self.assertEqual(entry["conversationId"], "conv-one")
        self.assertEqual(entry["interviewQuestions"], [{"line": 1, "question": QUESTION}])
        self.assertEqual([(image["id"], image["phase"]) for image in entry["images"]],
                         [("img-1", "ready"), ("img-2", "failed"), ("tool-1", "ready"), ("tool-1:1", "failed")])
        self.assertEqual(entry["images"][0]["src"], "data:image/png;base64," + base64.b64encode(PNG).decode())
        self.assertTrue(entry["images"][2]["src"].startswith("data:image/jpeg;base64,"))
        self.assertEqual(len(entry["images"][0]["digest"]), 64)

    def test_saved_images_are_read_only_inside_known_roots(self):
        run_directory = self.base / "run"
        run_directory.mkdir()
        (self.project / "inside.png").write_bytes(PNG)
        outside = self.base / "outside.png"
        outside.write_bytes(PNG)
        event = lambda path: {"type": "item.completed", "item": {"id": "i", "type": "imageGeneration", "savedPath": path}}  # noqa: E731
        self.assertEqual(images.from_event(event("inside.png"), self.project, run_directory)[0]["phase"], "ready")
        self.assertEqual(images.from_event(event(outside.as_uri()), self.project, run_directory)[0]["phase"], "failed")
        self.assertEqual(images.from_event(event("missing.png"), self.project, run_directory)[0]["phase"], "failed")
        codex = self.base / "codex"
        (codex / "generated_images").mkdir(parents=True)
        (codex / "generated_images" / "made.png").write_bytes(PNG)
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(codex)}):
            found = images.from_event(event(str(codex / "generated_images" / "made.png")), self.project, run_directory)
        self.assertEqual(found[0]["phase"], "ready")

    def test_a_conversation_page_refuses_a_linked_run_file(self):
        self.session("main-one", conversationId="conv-one")
        first = self.add_run("main-one", "conv-one")
        second = self.add_run("main-one", "conv-one")
        runs = self.agents / "main-one" / "runs"
        (runs / second / "request.md").unlink()
        (runs / second / "request.md").symlink_to(runs / first / "result.md")
        with self.assertRaises(ContractError) as raised:
            self.page(conversation="current")
        self.assertEqual(raised.exception.code, "runtime_path_unsafe")
        # A page of every run (unit P8) keeps showing the run without the linked text.
        self.assertIsNone(self.page(limit=1)["entries"][0]["request"])

    def test_a_fork_names_its_source_page(self):
        self.session("main-source", conversationId="conv-source")
        fork_run = self.add_run("main-source", "conv-source")
        later = self.add_run("main-source", "conv-source")
        self.session("main-fork", conversationId="conv-fork", forkFrom={"agentId": "main-source", "runId": fork_run})
        self.add_run("main-fork", "conv-fork")
        self.assertEqual(self.page("main-fork", conversation="current")["fork"], {
            "agentId": "main-source", "runId": fork_run, "available": True, "conversationId": "conv-source", "before": later})
        self.session("main-fork", conversationId="conv-fork", forkFrom={"agentId": "main-gone", "runId": fork_run})
        self.assertEqual(self.page("main-fork", conversation="current")["fork"],
                         {"agentId": "main-gone", "runId": fork_run, "available": False})
        self.session("main-fork", conversationId="conv-fork")
        self.assertIsNone(self.page("main-fork", conversation="current")["fork"])

    def test_a_conversation_reset_while_reading_is_refused(self):
        self.session("main-one", conversationId="conv-one")
        self.add_run("main-one", "conv-one")
        states = screen_agent.run_states

        def reset_meanwhile(directory):
            yield from states(directory)
            self.session("main-one", conversationId="conv-two")

        with mock.patch.object(screen_agent, "run_states", reset_meanwhile), self.assertRaises(ContractError) as raised:
            self.page(conversation="current")
        self.assertEqual(raised.exception.code, "screen_history_conversation_changed")
        self.assertEqual(str(raised.exception.message), history.CHANGED)

    def test_conversation_pages_are_kept_under_the_agent_snapshot_basis(self):
        # Unit E4: the extension reads a page under the agent snapshot's historyBasis without starting screen.py.
        self.session("main-one", conversationId="conv-old")
        self.add_run("main-one", "conv-old")
        self.session("main-one", conversationId="conv-one")
        first = self.add_run("main-one", "conv-one")
        result = publish.history_page(self.project, "main-one", limit=50, conversation="current")
        shown = store.read(self.location.path("agent", "main-one"))
        self.assertEqual(shown["historyBasis"], result["basis"])
        self.assertEqual([group["conversationId"] for group in shown["conversations"]], ["conv-old"])
        self.assertEqual(Path(result["path"]), self.location.screen_root / "history" / "main-one" / result["basis"]
                         / (contract.page_key("current", None, 50) + ".json"))
        self.assertEqual(screen_changes.take(self.location.runtime_root), [], "the pending marks were published first")
        # Another request is another file under the same basis; the same request rewrites its own file.
        every = publish.history_page(self.project, "main-one", limit=None, conversation="current")
        self.assertEqual(Path(every["path"]).parent, Path(result["path"]).parent)
        self.assertNotEqual(every["path"], result["path"])
        # A finished run changes the basis: the agent snapshot shows the new one and earlier pages are removed.
        second = self.add_run("main-one", "conv-one")
        publish.publish_changes(self.project)
        changed = store.read(self.location.path("agent", "main-one"))["historyBasis"]
        self.assertNotEqual(changed, result["basis"])
        # The publish rewrote the two viewed pages under the new basis, so a screen reads them without asking.
        folder = self.location.screen_root / "history" / "main-one" / changed
        self.assertEqual(sorted(path.name for path in folder.glob("*.json")),
                         sorted(contract.page_key("current", None, limit) + ".json" for limit in (50, None)))
        self.assertEqual([entry["runId"] for entry in store.read(folder / (contract.page_key("current", None, None) + ".json"))["entries"]],
                         [second, first])
        again = publish.history_page(self.project, "main-one", limit=50, conversation="current")
        self.assertEqual(again["basis"], changed)
        self.assertFalse(Path(result["path"]).parent.exists())
        self.assertEqual([entry["runId"] for entry in store.read(Path(again["path"]))["entries"]], [second, first])
        self.assertEqual(store.read(Path(again["path"]))["basis"], changed)

    def test_a_page_writes_the_older_pages_it_leads_to(self):
        # A reader scrolling back reads the older pages as files (unit E4): one request writes the whole chain.
        self.session("main-one", conversationId="conv-one")
        ids = [self.add_run("main-one", "conv-one") for _ in range(5)]
        result = publish.history_page(self.project, "main-one", limit=2, conversation="current")
        folder = Path(result["path"]).parent
        chain, before = [], None
        while True:
            page = store.read(folder / (contract.page_key("current", before, 2) + ".json"))
            chain.append([entry["runId"] for entry in page["entries"]])
            before = page["page"]["next"]
            if not before:
                break
        self.assertEqual(chain, [ids[:2:-1], ids[2:0:-1], ids[:1]])
        self.assertEqual(len(list(folder.glob("*.json"))), 3)

    def test_an_active_runs_progress_keeps_the_basis_and_its_end_changes_it(self):
        self.session("main-one", conversationId="conv-one")
        self.add_run("main-one", "conv-one")
        idle = screen_agent.history_basis(*self.inputs())
        running = self.add_run("main-one", "conv-one", status=None)
        started = screen_agent.history_basis(*self.inputs())
        self.assertNotEqual(started, idle, "a new run counts")
        state = self.agents / "main-one" / "runs" / running / "state.json"
        atomic_write_json(state, {**json.loads(state.read_text()), "status": "running", "activity": {"text": "reading"}})
        self.assertEqual(screen_agent.history_basis(*self.inputs()), started, "progress of an active run does not count")
        self.runtime.mark_terminal(state, "completed")
        self.assertNotEqual(screen_agent.history_basis(*self.inputs()), started, "its end does")

    def inputs(self):
        directory = self.agents / "main-one"
        return json.loads((directory / "session.json").read_text()), list(screen_agent.run_states(directory))

    def test_the_page_brings_a_missing_or_behind_agent_snapshot_up_to_date(self):
        self.session("main-one", conversationId="conv-one")
        self.add_run("main-one", "conv-one")
        screen_changes.take(self.location.runtime_root)  # No marks and no agent snapshot.
        result = publish.history_page(self.project, "main-one", limit=1, conversation="current")
        self.assertEqual(store.read(self.location.path("agent", "main-one"))["historyBasis"], result["basis"])
        # A state written without a mark (a lost hint) still gets the snapshot of the page's basis.
        self.add_run("main-one", "conv-one")
        screen_changes.take(self.location.runtime_root)
        result = publish.history_page(self.project, "main-one", limit=1, conversation="current")
        self.assertEqual(store.read(self.location.path("agent", "main-one"))["historyBasis"], result["basis"])

    def test_cli_selects_a_conversation_and_every_run(self):
        self.session("main-one", conversationId="conv-one")
        ids = [self.add_run("main-one", "conv-one") for _ in range(3)]
        env = {key: value for key, value in os.environ.items()}
        output = subprocess.run([sys.executable, str(PLUGIN / "scripts" / "screen.py"), "history", "--project-root",
                                 str(self.project), "--agent", "main-one", "--conversation", "current", "--all"],
                                capture_output=True, text=True, env=env, check=False)
        self.assertEqual(output.returncode, 0, output.stdout + output.stderr)
        result = json.loads(output.stdout)
        self.assertEqual((result["kind"], result["entries"], result["page"]["limit"]), ("screen-history", 3, None))
        document = json.loads(Path(result["path"]).read_text())
        self.assertEqual([entry["runId"] for entry in document["entries"]], ids[::-1])
        self.assertEqual(publish.history_page(self.project, "main-one", limit=1, conversation="current")["page"]["next"], ids[2])


if __name__ == "__main__":
    unittest.main()
