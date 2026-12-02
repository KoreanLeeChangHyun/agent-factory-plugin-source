"""The live run display's snapshot (refactoring unit E3, runtime/screen/events.py and runs/heartbeat.py).

The extension no longer reads a running run's own files: the `events` snapshot carries everything the live display
showed from `events.jsonl` (command output, tool arguments and results, reasoning summaries, the context observation's
session and turn, the Goal's continuation, the failure message, generated images), the run worker appends new events
within `EVENTS_INTERVAL`, and the `running` transition reaches the agent snapshot when the worker reports it. The agent
snapshot counts only states whose agent and run match their folder, the identity check the extension made itself.
"""
from __future__ import annotations

import base64
import io
import json
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import runtime_test_home
from native_fixtures import runtime as rt
from contracts import screen as contract
from runs import heartbeat as run_heartbeat
from screen import agent as screen_agent
from screen import events, publish, store
from storage import paths as runtime_paths
from storage.files import atomic_write_json

PNG = bytes([137, 80, 78, 71, 13, 10, 26, 10]) + bytes(8)


def lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class LiveEventsTests(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        directory = TemporaryDirectory(prefix="af-screen-live-")
        self.addCleanup(directory.cleanup)
        self.project = Path(directory.name) / "project"
        self.project.mkdir()
        binding = runtime_paths.resolve(self.project, create=True)
        self.agents = Path(binding["agentsRoot"])
        (self.agents / "main-live" / "runs").mkdir(parents=True)
        atomic_write_json(self.agents / "main-live" / "session.json", {
            "agentId": "main-live", "role": "main", "provider": "codex", "projectRoot": str(self.project), "sessionId": None})
        self.location = store.locate(self.project)

    def new_run(self):
        prepared = rt.create_run(project_root=self.project, agent_id="main-live", actor="human", request=b"request",
                                 session={"role": "main", "maxAttempts": 1})
        return Path(prepared["statePath"])

    def append(self, state: Path, *values: dict) -> None:
        with (state.parent / "events.jsonl").open("a", encoding="utf-8") as stream:
            stream.write("".join(json.dumps(value) + "\n" for value in values))

    def synced(self, state: Path) -> list[dict]:
        events.sync(self.location, "main-live", state.parent.name)
        return lines(self.location.path("events", "main-live", state.parent.name))[1:]

    def test_activities_keep_what_the_live_display_shows(self):
        state = self.new_run()
        output = "x" * (events.OUTPUT_LIMIT + 10)
        self.append(state,
                    {"type": "item.completed", "item": {"id": "c1", "type": "command_execution", "command": "ls",
                                                        "exit_code": 0, "aggregatedOutput": output, "durationMs": 12,
                                                        "commandActions": [{"type": "read", "path": "a.txt"}]}},
                    {"type": "item.completed", "item": {"id": "t1", "type": "mcp_tool_call", "server": "s", "tool": "t",
                                                        "arguments": {"path": "a"}, "result": {"content": [{"type": "text", "text": "ok"}]}}},
                    {"type": "item.completed", "item": {"id": "r1", "type": "reasoning", "summary": ["Plan"]}},
                    {"type": "item.completed", "item": {"id": "o1", "type": "command_execution", "command": "ls",
                                                        "aggregated_output": "snake"}})
        command, tool, reasoning, snake = self.synced(state)
        self.assertEqual(len(command["output"]), events.OUTPUT_LIMIT)  # Cut here, marked as cut by the extension.
        self.assertEqual((command["commandActions"], command["durationMs"], command["exitCode"]),
                         ([{"type": "read", "path": "a.txt"}], 12, 0))
        self.assertEqual((tool["arguments"], tool["result"]), ({"path": "a"}, {"content": [{"type": "text", "text": "ok"}]}))
        self.assertEqual(reasoning["summary"], ["Plan"])
        self.assertEqual(snake["output"], "snake")

    def test_context_goal_continuation_and_failures_are_events(self):
        state = self.new_run()
        self.append(state,
                    {"type": "provider.context", "usedTokens": 10, "contextWindowTokens": 100, "session_id": "s-1",
                     "turn_id": "t-1", "providerVersion": "1.2", "estimated": False},
                    {"type": "goal.continuing"},
                    {"type": "error", "message": "quota exceeded"},
                    {"type": "turn.failed", "error": {"message": "turn broke"}},
                    {"type": "turn.failed"})
        found = [{key: value for key, value in line.items() if key != "seq"} for line in self.synced(state)]
        self.assertEqual(found, [
            {"type": "context", "usedTokens": 10, "contextWindowTokens": 100, "observedAt": None, "estimated": False,
             "source": None, "sessionId": "s-1", "turnId": "t-1", "providerVersion": "1.2"},
            {"type": "goalContinuing"},
            {"type": "error", "message": "quota exceeded"},
            {"type": "error", "message": "turn broke"},
            {"type": "error", "message": None}])
        for previous, line in zip([{"seq": 0}, *self.synced(state)], self.synced(state), strict=False):
            self.assertEqual(contract.validate_event(line, previous["seq"]), [])

    def test_generated_images_become_image_events(self):
        state = self.new_run()
        encoded = base64.b64encode(PNG).decode()
        self.append(state,
                    {"type": "item.started", "item": {"id": "img-1", "type": "imageGeneration"}},
                    {"type": "item.completed", "item": {"id": "img-1", "type": "imageGeneration", "result": encoded}},
                    {"type": "item.completed", "item": {"id": "img-2", "type": "imageGeneration", "status": "failed"}})
        found = [{key: value for key, value in line.items() if key not in ("seq", "src", "digest")} for line in self.synced(state)]
        self.assertEqual(found, [{"type": "image", "id": "img-1", "phase": "generating"},
                                 {"type": "image", "id": "img-1", "phase": "ready"},
                                 {"type": "image", "id": "img-2", "phase": "failed"}])
        ready = self.synced(state)[1]
        self.assertTrue(ready["src"].startswith("data:image/png;base64,"))

    def test_header_names_a_working_directory_other_than_the_project(self):
        state = self.new_run()
        self.append(state, {"type": "turn.started"})
        self.assertNotIn("workingDirectory", lines(self.location.path("events", "main-live", state.parent.name))[0]
                         if self.synced(state) else {})
        other = self.new_run()
        worktree = self.project.parent / "worktree"
        worktree.mkdir()
        value = json.loads(other.read_text())
        atomic_write_json(other, {**value, "workingDirectory": str(worktree)})
        self.append(other, {"type": "turn.started"})
        self.synced(other)
        self.assertEqual(lines(self.location.path("events", "main-live", other.parent.name))[0]["workingDirectory"], str(worktree))

    def test_the_worker_appends_new_events_while_the_run_writes_them(self):
        state = self.new_run()
        heartbeat = rt.Heartbeat(state.parent / "heartbeat.json", state, 60.0)
        heartbeat.start()
        try:
            self.append(state, {"type": "native.delta", "stream": "final", "id": "m1", "text": "Hel"})
            path = self.location.path("events", "main-live", state.parent.name)
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and not (path.exists() and len(lines(path)) > 1):
                time.sleep(0.01)
            self.assertEqual(lines(path)[1]["text"], "Hel")
            self.append(state, {"type": "native.delta", "stream": "final", "id": "m1", "text": "lo"})
        finally:
            heartbeat.close()
        # The last events, written just before the run ended, are appended when the worker stops.
        self.assertEqual([line.get("text") for line in lines(path)[1:]], ["Hel", "lo"])
        self.assertLess(run_heartbeat.EVENTS_INTERVAL, 0.1)

    def test_states_naming_another_agent_or_run_are_skipped(self):
        # A state that names another agent or run than its folder is not this agent's run (the extension's old check).
        agent = self.agents / "main-live"
        for folder, value in (("run-1", {"agentId": "main-live", "runId": "run-1", "status": "queued"}),
                              ("run-2", {"agentId": "different-agent", "runId": "run-2", "status": "running"}),
                              ("run-3", {"agentId": "main-live", "runId": "run-other", "status": "running"})):
            (agent / "runs" / folder).mkdir(parents=True)
            atomic_write_json(agent / "runs" / folder / "state.json", value)
        self.assertEqual([state["runId"] for state in screen_agent.run_states(agent)], ["run-1"])
        self.assertEqual(screen_agent.build(self.location, "main-live")[0]["activeRun"]["runId"], "run-1")

    def test_a_worker_of_an_unregistered_project_follows_nothing(self):
        host = Mock()
        host.screen_publish.run_events.return_value = None
        with TemporaryDirectory() as directory:
            state = Path(directory) / "runs" / "run-x" / "state.json"
            state.parent.mkdir(parents=True)
            beat = run_heartbeat.Heartbeat.__new__(run_heartbeat.Heartbeat)
            beat.runtime, beat.state_path, beat.events_sync = host, state, None
            beat._sync_events()
            beat._sync_events()
        host.screen_publish.run_events.assert_called_once_with(state)
        self.assertIsNone(publish.run_events(Path("/nonexistent/agents/a/runs/r/state.json")))


class RunningTransitionTests(unittest.TestCase):
    """The worker reports `running` to its heartbeat after the state says so, so that publish shows it (P8 limit)."""

    def test_running_is_in_the_state_when_the_heartbeat_publishes_it(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            state = rt.create_run(project_root=root, agent_id="main-order", actor="main", request=b"request",
                                  session={"role": "main", "maxAttempts": 1})
            seen = []
            heartbeat = Mock()
            heartbeat.update.side_effect = lambda **values: seen.append(
                (values["status"], json.loads(Path(state["statePath"]).read_text())["status"]))
            terminal = {"status": "completed", "resultPath": state["resultPath"], "resultText": "answer"}
            events_out = [{"type": "thread.started", "thread_id": "session-order"},
                          {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(terminal)}}]
            process = Mock(pid=101, stdin=io.StringIO(), stderr=io.StringIO(),
                           stdout=io.StringIO("".join(json.dumps(event) + "\n" for event in events_out)))
            process.wait.return_value = 0
            session = {"codex": "codex", "role": "main", "projectRoot": str(root),
                       "executionPolicy": runtime_test_home.policy("workspace-write", root),
                       "sessionId": "session-order", "startTimeout": 5, "turnTimeout": 5}
            rt.atomic_write_json(rt.session_file(root, "main-order"), session)
            with patch.object(rt.execution_preflight, "check", return_value={"passed": True}), \
                 patch.object(rt.native_codex, "inspect_capabilities", return_value={"send": {"goal": False, "fast": False, "plan": False}}), \
                 patch.object(rt, "spawn_contained_process", return_value=(process, {"pid": 101, "bootId": "f", "startTicks": 7}, 55)), \
                 patch.object(rt, "release_contained_process"), patch.object(rt, "terminate_attempt_group"):
                rt.run_codex_attempt(project_root=root, session=session, state=json.loads(Path(state["statePath"]).read_text()),
                                     attempt=1, heartbeat=heartbeat, cancel_event=threading.Event(),
                                     expected_agent_id="main-order", expected_run_id=state["runId"])
            self.assertIn(("running", "running"), seen)


if __name__ == "__main__":
    unittest.main()
