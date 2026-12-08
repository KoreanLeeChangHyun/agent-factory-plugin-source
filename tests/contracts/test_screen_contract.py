"""The screen snapshot contract (refactoring unit P8, runtime/contracts/screen.py).

The example files in screen_examples/ are the contract the extension reads (the workspace's cross-component test
reads the same files). These tests check that the plugin writes all five kinds exactly in the examples' shape,
the version rule, the atomic replacement, the growing `revision` and the refusal of a stale one, `refresh`, the
change marks and the event normalization. Record the examples again only for a deliberate contract change:

    python3 tests/contracts/test_screen_contract.py --record
"""
from __future__ import annotations

import sys
from pathlib import Path

# Run directly for --record as well as under pytest (pytest.ini sets the same paths).
sys.path[:0] = [str(Path(__file__).resolve().parents[2] / folder) for folder in ("runtime", "tests/support")]
import runtime_test_home  # noqa: E402,F401  Isolate all runtime writes from the real home.
import importlib.util  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import re  # noqa: E402
import tempfile  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
import unittest  # noqa: E402
from unittest import mock  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402

PLUGIN = Path(__file__).resolve().parents[2]
EXAMPLES = Path(__file__).with_name("screen_examples")

from contracts import screen as contract  # noqa: E402
from screen import events as screen_events  # noqa: E402
from screen import publish, store  # noqa: E402
from storage import paths as runtime_paths  # noqa: E402
from storage import screen_changes  # noqa: E402
from storage.errors import ContractError  # noqa: E402
from storage.files import atomic_write, atomic_write_json  # noqa: E402

STABLE = {"kind", "status", "type", "phase", "role", "stream", "itemType", "schemaVersion", "decisionKind"}
EVENTS = [{"type": "thread.started", "thread_id": "thread-one"},
          {"type": "provider.model", "provider": "codex", "model": "gpt-5.5"},
          {"type": "turn.started"},
          {"type": "native.commentary", "text": "Reading the plan"},
          {"type": "item.started", "item": {"id": "c1", "type": "command_execution", "command": "ls"}},
          {"type": "item.completed", "item": {"id": "c1", "type": "command_execution", "command": "ls", "exit_code": 0}},
          {"type": "item.completed", "item": {"id": "c2", "type": "command_execution", "command": "false", "exit_code": 1}},
          {"type": "native.delta", "stream": "final", "id": "m1", "text": "Done."},
          {"type": "unknown.event"},
          {"type": "turn.completed"}]
# A finished run's own events the history page reads (unit E4): an interview question and a generated image.
PNG = bytes([137, 80, 78, 71, 13, 10, 26, 10]) + bytes(8)
QUESTION = {"id": "q-1", "current": 1, "total": 1, "text": "Which one?", "yesNo": False, "options": [
    {"value": "a", "label": "A", "pros": "fast", "cons": "small"}, {"value": "b", "label": "B", "pros": "big", "cons": "slow"}]}
FINISHED_EVENTS = [{"type": "native.delta", "stream": "final", "id": "m1", "text": "answer"},
                   {"type": "interview.question", "question": QUESTION},
                   {"type": "item.completed", "item": {"id": "img-1", "type": "imageGeneration",
                                                       "result": __import__("base64").b64encode(PNG).decode()}}]


def shape(value, key=None):
    """Keys and value types; the vocabulary a reader branches on is kept literally."""
    if isinstance(value, dict):
        return {name: shape(item, name) for name, item in sorted(value.items())}
    if isinstance(value, list):
        return [shape(value[0])] if value else []
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return value if key == "schemaVersion" else "<number>"
    return value if key in STABLE else "<str>"


def load_exec():
    spec = importlib.util.spec_from_file_location("exec_screen_contract", PLUGIN / "scripts" / "exec.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def build_project(base: Path) -> tuple[Path, dict, dict]:
    """A Main agent with a completed and a running run, and a Work agent whose decision a live loop holds."""
    runtime = load_exec()
    project = base / "project"
    project.mkdir()
    binding = runtime_paths.resolve(project, create=True)
    agents = Path(binding["agentsRoot"])
    for agent, role in (("main-one", "main"), ("work-one", "work")):
        (agents / agent / "runs").mkdir(parents=True)
        atomic_write_json(agents / agent / "session.json", {"agentId": agent, "role": role, "provider": "codex",
                                                            "projectRoot": str(project), "sessionId": None})
    ids = {}
    for name, agent, status in (("completed", "main-one", "completed"), ("running", "main-one", None),
                                ("decision", "work-one", "needs-human-decision")):
        prepared = runtime.create_run(project_root=project, agent_id=agent, actor="main" if agent == "work-one" else "human",
                                      request=f"request {name}".encode(),
                                      session={"role": "main" if agent == "main-one" else "work", "maxAttempts": 1})
        path = Path(prepared["statePath"])
        if name in ("running", "completed"):
            lines = EVENTS if name == "running" else FINISHED_EVENTS
            atomic_write(path.parent / "events.jsonl", "".join(json.dumps(event) + "\n" for event in lines).encode())
        if status:
            atomic_write(path.parent / "result.md", b"answer\n")
            runtime.mark_terminal(path, status)
        ids[name] = path.parent.name
        time.sleep(0.002)  # Run ids sort by time.
    loop = agents / "work-one" / "loops" / "loop-one" / "state.json"
    loop.parent.mkdir(parents=True)
    atomic_write_json(loop, {"loopId": "loop-one", "status": "needs-human-decision", "verificationAgentId": "verify-one",
                             "pendingDecisionId": "decision-one",
                             "decisions": {"decision-one": {"id": "decision-one", "runId": ids["decision"]}},
                             "currentChild": {"agentId": "work-one", "runId": ids["decision"], "role": "work"},
                             "workflow": {"id": "workflow-one", "title": "Workflow one", "tasks": [{"id": "T1", "title": "Task one", "description": "Do one thing"}]}, "currentTaskId": "T1",
                             "stateRevision": 3, "updatedAt": "2026-12-01T00:00:00Z", "error": None})
    # Unit P11: the plugin's model settings and one used-up account fill the catalog's added fields.
    from tasks.models import settings
    settings.update(Path(binding["runtimeRoot"]), binding["home"], {
        "roles": {"work": {"model": "claude-opus-5-5", "reasoningEffort": "high"}}, "execution": {"workIsolation": True},
        "observedModels": {"availability": "provider-catalog-observed", "candidates": [{"id": "gpt-6-astra"}, {"id": "claude-opus-5-5"}]},
        "accountUsage": {"codex": {"weeklyUsedPercent": 97, "weeklyResetsAt": 4102444800, "reportedAt": 1764579600000}}})
    cache = Path(binding["home"]) / "cache" / "native-capabilities"
    cache.mkdir(parents=True, exist_ok=True)
    runtime_paths.write(cache / "codex.json", {"identity": "codex-1", "created": 1764600000.0, "capabilities": {
        "schemaVersion": "0.1.0", "diagnostic": None, "submit": {"model": True, "fast": True}}})
    return project, binding, ids


def publish_all(project: Path) -> store.Location:
    publish.publish_changes(project)
    publish.publish(project, include_catalog=True)
    publish.history_page(project, "main-one", limit=1, conversation="current")
    return store.locate(project)


def documents(location: store.Location, ids: dict) -> dict:
    events_path = location.path("events", "main-one", ids["running"])
    return {"agent": store.read(location.path("agent", "main-one")),
            "events": [json.loads(line) for line in events_path.read_text().splitlines()],
            # The conversation page (unit E4) is kept under the agent's history basis.
            "history": store.read(next((location.screen_root / "history" / "main-one").glob("*/*.json"))),
            "project": store.read(location.path("project")),
            "catalog": store.read(location.path("catalog")),
            # Unit 30 (마무리 플러그인): the task list the loop's state change published.
            "tasks": store.read(location.path("tasks"))}


def example(kind: str):
    if kind == "events":
        return [json.loads(line) for line in (EXAMPLES / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    return json.loads((EXAMPLES / f"{kind}.json").read_text(encoding="utf-8"))


def record() -> None:
    with tempfile.TemporaryDirectory(prefix="af-screen-examples-") as directory:
        project, binding, ids = build_project(Path(directory))
        found = documents(publish_all(project), ids)
    replacements = {binding["projectId"]: "project-0123456789abcdef0123456789abcdef",
                    ids["completed"]: "run-20261201T090000000000Z-aaaaaaaa",
                    ids["running"]: "run-20261201T090100000000Z-bbbbbbbb",
                    ids["decision"]: "run-20261201T090200000000Z-cccccccc"}
    stamp = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z")
    EXAMPLES.mkdir(exist_ok=True)
    for kind, value in found.items():
        text = json.dumps(value, ensure_ascii=False, indent=None if kind == "events" else 2, sort_keys=True)
        if kind == "events":
            text = "".join(json.dumps(line, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n" for line in value)
        for old, new in replacements.items():
            text = text.replace(old, new)
        text = stamp.sub("2026-12-01T09:00:00.000Z", text)
        name = "events.jsonl" if kind == "events" else f"{kind}.json"
        (EXAMPLES / name).write_text(text if kind == "events" else text + "\n", encoding="utf-8")
    print(f"recorded {EXAMPLES}")


class ScreenContractTests(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="af-screen-")
        self.addCleanup(self.directory.cleanup)
        self.base = Path(self.directory.name)

    def project(self):
        project, binding, ids = build_project(self.base)
        return project, binding, ids, store.locate(project)

    def test_example_files_conform_to_the_contract(self):
        for kind in contract.KINDS:
            with self.subTest(kind=kind):
                value = example(kind)
                head = value[0] if kind == "events" else value
                self.assertEqual(contract.validate(head), [])
                self.assertEqual(contract.compatibility(head), "current")
                if kind == "events":
                    for previous, line in zip(value, value[1:], strict=False):
                        self.assertEqual(contract.validate_event(line, previous["seq"]), [])

    def test_all_five_kinds_are_written_in_the_example_shape(self):
        project, _, ids, _ = self.project()
        found = documents(publish_all(project), ids)
        for kind in contract.KINDS:
            with self.subTest(kind=kind):
                if kind == "events":
                    self.assertEqual([shape(line) for line in found[kind]], [shape(line) for line in example(kind)])
                else:
                    self.assertEqual(contract.validate(found[kind]), [])
                    self.assertEqual(shape(found[kind]), shape(example(kind)))

    def test_judgement_values_follow_the_status_contract(self):
        project, _, ids, location = self.project()
        publish_all(project)
        main = store.read(location.path("agent", "main-one"))
        self.assertEqual([run["runId"] for run in main["runs"]], [ids["running"]])
        self.assertEqual(main["runs"][0]["judgement"], {"active": True, "ended": False, "decisionOpen": False})
        work = store.read(location.path("agent", "work-one"))
        self.assertEqual(work["latestRun"]["judgement"], {"active": False, "ended": False, "decisionOpen": True})
        self.assertEqual([item["runId"] for item in work["decisions"]], [ids["decision"]])
        # Once no live loop holds the decision, it is ended and no longer open (contracts.status.decision_released).
        loop = location.agents_root / "work-one" / "loops" / "loop-one" / "state.json"
        atomic_write_json(loop, {**json.loads(loop.read_text()), "status": "cancelled"})
        publish.publish_changes(project)
        work = store.read(location.path("agent", "work-one"))
        self.assertEqual(work["latestRun"]["judgement"], {"active": False, "ended": True, "decisionOpen": False})
        self.assertEqual(work["decisions"], [])
        workflows = store.read(location.path("project"))["workflows"]
        self.assertEqual([(item["loopId"], item["judgement"]["ended"]) for item in workflows], [("loop-one", True)])

    def test_reader_accepts_the_current_and_previous_version_only(self):
        for kind, version in contract.SCHEMA_VERSIONS.items():
            with self.subTest(kind=kind):
                self.assertEqual(contract.compatibility({"kind": kind, "schemaVersion": version}), "current")
                self.assertEqual(contract.compatibility({"kind": kind, "schemaVersion": version + 1}), "unsupported")
                self.assertEqual(contract.compatibility({"kind": kind, "schemaVersion": version - 1}),
                                 "previous" if version > 1 else "unsupported")
                self.assertEqual(contract.compatibility({"kind": kind, "schemaVersion": str(version)}), "unsupported")
        self.assertEqual(contract.compatibility({"kind": "unknown", "schemaVersion": 1}), "unsupported")

    def test_revision_grows_and_a_stale_revision_never_overwrites(self):
        project, _, _, location = self.project()
        publish_all(project)
        path = location.path("agent", "main-one")
        first = store.read(path)["revision"]
        publish.publish(project, agents=["main-one"])
        self.assertEqual(store.read(path)["revision"], first + 1)
        before = path.read_bytes()
        from screen import agent
        with self.assertRaises(ContractError) as refused:
            agent.publish(location, "main-one", expected_revision=first)
        self.assertEqual(refused.exception.code, "screen_revision_stale")
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(agent.publish(location, "main-one", expected_revision=first + 1)["revision"], first + 2)

    def test_an_unchanged_project_wide_snapshot_is_not_written_again(self):
        """Performance D1: a rebuild that finds the same project, tasks or catalog content keeps the published file;
        a changed body, header or a fresh window less than half left writes it."""
        project, _, _, location = self.project()
        publish_all(project)
        path = location.path("project")
        before = path.stat().st_ino, store.read(path)
        written = publish.publish(project, include_project=True, include_tasks=True, include_catalog=True)
        self.assertEqual({item["kind"]: item.get("unchanged") for item in written},
                         {"project": True, "tasks": True, "catalog": True})
        self.assertEqual((path.stat().st_ino, store.read(path)), before)
        shown = before[1]
        body = {key: value for key, value in shown.items() if key not in contract.HEADER and key != "features"}
        fresh = shown["freshUntil"] is not None
        self.assertTrue(store.unchanged(location, "project", shown, body, fresh))
        self.assertFalse(store.unchanged(location, "project", shown, {**body, "workflows": []}, fresh))
        # Performance H: another plugin version's equal snapshot is kept; other contract parts or another `background`
        # alone (published in the companion file) are not a change of their own, another set of contract parts is.
        self.assertTrue(store.unchanged(location, "project", {**shown, "pluginVersion": "0.0.0"}, body, fresh))
        self.assertTrue(store.unchanged(location, "project", shown, {**body, "background": {"heal": {"pid": 1}}}, fresh))
        self.assertFalse(store.unchanged(location, "project", {**shown, "features": ["workflowParent"]}, body, fresh))
        self.assertFalse(store.unchanged(location, "project", {**shown, "projectId": "other"}, body, fresh))
        self.assertFalse(store.unchanged(location, "agent", shown, body, fresh), "agent snapshots are always written")
        generated = store.parse_timestamp(shown["generatedAt"])
        expiring = {**shown, "freshUntil": store.timestamp(generated + timedelta(seconds=60))}
        self.assertFalse(store.unchanged(location, "project", expiring, body, True, now=generated))
        self.assertTrue(store.unchanged(location, "project", {**shown, "freshUntil": store.timestamp(
            generated + timedelta(seconds=200))}, body, True, now=generated))
        self.assertFalse(store.unchanged(location, "project", {**shown, "freshUntil": None}, body, True, now=generated))
        # JSON-different values that `==` takes as equal are a change.
        self.assertTrue(store.unchanged(location, "project", {**shown, "x": 1}, {**body, "x": 1}, fresh))
        self.assertFalse(store.unchanged(location, "project", {**shown, "x": 1}, {**body, "x": True}, fresh))
        self.assertFalse(store.unchanged(location, "project", {**shown, "x": 1}, {**body, "x": 1.0}, fresh))

    def test_snapshot_is_replaced_atomically(self):
        project, _, _, location = self.project()
        publish_all(project)
        path = location.path("project")
        original = path.open("rb")  # Held open, the original file keeps its inode while it is replaced.
        self.addCleanup(original.close)
        failures, done = [], threading.Event()

        def reader():
            while not done.is_set():
                try:
                    value = json.loads(path.read_text(encoding="utf-8"))
                    if contract.validate(value):
                        failures.append(contract.validate(value))
                except ValueError as error:
                    failures.append(str(error))

        thread = threading.Thread(target=reader)
        thread.start()
        try:
            # Every write replaces the file, also one an unchanged rebuild would keep (`store.unchanged`).
            with mock.patch.object(store, "unchanged", return_value=False):
                for _ in range(30):
                    publish.publish(project, include_project=True)
        finally:
            done.set()
            thread.join()
        self.assertEqual(failures, [])
        self.assertNotEqual(path.stat().st_ino, os.fstat(original.fileno()).st_ino)  # Renamed over, not rewritten.
        self.assertEqual(json.loads(original.read())["revision"], 1)
        self.assertEqual([item.name for item in path.parent.glob(".*.tmp")], [])

    def test_refresh_creates_missing_rewrites_stale_and_keeps_current_snapshots(self):
        project, _, _, location = self.project()
        screen_changes.take(location.runtime_root)  # Only refresh writes here.
        first = publish.refresh(project)
        self.assertEqual(sorted(item["path"] for item in first["written"]),
                         ["agents/main-one.json", "agents/work-one.json", "catalog.json", "project.json", "tasks.json"])
        second = publish.refresh(project)
        # The running Main agent's snapshot is fresh for a while, the others have no freshUntil; nothing is due.
        self.assertEqual(second["written"], [])
        main = location.path("agent", "main-one")
        value = json.loads(main.read_text())
        past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat().replace("+00:00", "Z")
        atomic_write_json(main, {**value, "freshUntil": past})
        third = publish.refresh(project, agents=["main-one"])
        self.assertEqual([item["path"] for item in third["written"]], ["agents/main-one.json"])
        self.assertEqual(store.read(main)["revision"], value["revision"] + 1)
        main.unlink()
        self.assertEqual([item["path"] for item in publish.refresh(project, agents=["main-one"])["written"]],
                         ["agents/main-one.json"])
        self.assertEqual(store.read(main)["revision"], 1)
        with self.assertRaises(ContractError):
            publish.refresh(project, agents=["missing-agent"])

    def test_state_writes_leave_marks_that_publish_consumes(self):
        project, _, ids, location = self.project()
        marks = set(screen_changes.take(location.runtime_root))
        self.assertTrue({"agent.main-one", "agent.work-one", "project"} <= marks)
        state = location.agents_root / "main-one" / "runs" / ids["running"] / "state.json"
        atomic_write_json(state, {**json.loads(state.read_text()), "status": "running"})
        self.assertEqual(screen_changes.take(location.runtime_root), ["agent.main-one"])
        atomic_write_json(state, {**json.loads(state.read_text()), "status": "running"})
        written = publish.publish_changes(project)
        self.assertEqual([item["path"] for item in written], ["agents/main-one.json"])
        self.assertEqual(store.read(location.path("agent", "main-one"))["runs"][0]["status"], "running")
        self.assertEqual(publish.publish_changes(project), [])
        # Files no snapshot shows leave no mark; an unregistered directory is ignored.
        screen_changes.note(location.agents_root / "main-one" / "runs" / ids["running"] / "heartbeat.json")
        screen_changes.note(self.base / "elsewhere" / "agents" / "x" / "session.json")
        self.assertEqual(screen_changes.take(location.runtime_root), [])
        self.assertFalse((self.base / "elsewhere").exists())

    def test_events_are_normalized_append_only_with_a_growing_seq(self):
        project, _, ids, location = self.project()
        publish_all(project)
        path = location.path("events", "main-one", ids["running"])
        lines = [json.loads(line) for line in path.read_text().splitlines()]
        self.assertEqual(lines[0]["seq"], 0)
        self.assertEqual([line["seq"] for line in lines], list(range(len(lines))))
        self.assertEqual([line["type"] for line in lines[1:]],
                         ["connected", "model", "turn", "commentary", "activity", "activity", "activity", "delta", "turn"])
        self.assertEqual([line.get("phase") for line in lines[1:] if line["type"] == "activity"],
                         ["started", "completed", "failed"])
        source = location.agents_root / "main-one" / "runs" / ids["running"] / "events.jsonl"
        before = path.read_bytes()
        with source.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"type": "native.commentary", "text": "More"}) + "\n")
            stream.write('{"type": "native.commentary", "text": "partial')  # No newline yet: not read.
        cursor = screen_events.sync(location, "main-one", ids["running"])
        self.assertEqual(cursor["seq"], len(lines))
        self.assertTrue(path.read_bytes().startswith(before))
        # A replaced source is read again from its start; seq keeps growing.
        atomic_write(source, (json.dumps({"type": "turn.started"}) + "\n").encode())
        self.assertEqual(screen_events.sync(location, "main-one", ids["running"])["seq"], len(lines) + 1)
        shown = publish.show(project, "events", agent_id="main-one", run_id=ids["running"], after=len(lines) - 1)
        self.assertEqual([line["seq"] for line in shown["events"]], [len(lines), len(lines) + 1])
        self.assertEqual(shown["compatibility"], "current")

    def test_history_pages_follow_next(self):
        project, _, ids, location = self.project()
        first = publish.history_page(project, "main-one", limit=1)
        self.assertEqual(first["page"]["next"], ids["running"])
        page = store.read(location.path("history", "main-one"))
        self.assertEqual([(entry["runId"], entry["request"]) for entry in page["entries"]], [(ids["running"], "request running")])
        second = publish.history_page(project, "main-one", before=first["page"]["next"], limit=1)
        self.assertIsNone(second["page"]["next"])
        page = store.read(location.path("history", "main-one"))
        self.assertEqual([(entry["runId"], entry["result"]) for entry in page["entries"]], [(ids["completed"], "answer\n")])
        self.assertEqual(page["revision"], 2)

    def test_loop_state_saves_publish_through_the_host_service(self):
        project, _, _, location = self.project()
        screen_changes.take(location.runtime_root)
        from runs import host as run_host
        from tasks.loop import host as loop_host
        engine = loop_host.create(runs=run_host.create(), services={
            "team": "conductor.team", "control_center": "conductor.control_center", "screen": "screen.publish"})
        path = location.agents_root / "work-one" / "loops" / "loop-one" / "state.json"
        state = json.loads(path.read_text())
        engine.save_loop_state(path, {**state, "status": "active", "statePath": str(path)})
        workflows = store.read(location.path("project"))["workflows"]
        self.assertEqual([item["status"] for item in workflows], ["active"])
        self.assertEqual(screen_changes.take(location.runtime_root), [])

    def test_screen_files_stay_inside_the_project_runtime(self):
        project, binding, _, location = self.project()
        publish_all(project)
        self.assertEqual(location.screen_root, Path(binding["runtimeRoot"]) / "screen")
        self.assertFalse(any(path.name == "screen" for path in project.rglob("*")))
        for path in location.screen_root.rglob("*"):
            if path.is_file():
                self.assertEqual(os.stat(path).st_mode & 0o077, 0, path)


if __name__ == "__main__":
    if "--record" in sys.argv:
        record()
    else:
        unittest.main()
