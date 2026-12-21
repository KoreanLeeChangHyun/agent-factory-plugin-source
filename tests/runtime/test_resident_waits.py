"""Resident loops wait on changes instead of re-reading unchanged records (performance part D2, 2026-12-08).

- `system.watch`: a write to a watched name wakes a waiter at once; other names do not.
- The run worker's event follower appends events on a write without polling, and keeps polling without a watch; a
  heartbeat tick publishes only when a state write left a change mark, while the heartbeat file is still rewritten.
- The loop driver, while a child runs, reconciles on the child's status change or a loop state change, not on the
  child's other state writes, never more often than its cycle, sees a missed notification within one cycle and keeps
  its stale-child check.
- The team roster reads each unchanged record from its index and gives the same views as a full read.
- The team inbox hook re-reads only queued or changed messages and still delivers each queued message whole, once.
"""
from __future__ import annotations

import runtime_test_home  # noqa: F401  Isolate runtime records from the real home.

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from system import watch as file_watch

import test_agent_loop as base


def _write(path: Path, value) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value), encoding="utf-8")
    os.replace(temporary, path)


@unittest.skipIf(file_watch.open_watch() is None, "inotify is unavailable on this OS")
class WatchTests(unittest.TestCase):
    def test_a_write_to_a_watched_name_wakes_the_waiter_and_other_names_do_not(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            watch = file_watch.open_watch()
            self.addCleanup(watch.close)
            self.assertTrue(watch.add(folder, ("events.jsonl",)))
            (folder / "heartbeat.json").write_text("{}")
            self.assertFalse(watch.wait(0.05))
            threading.Timer(0.05, lambda: (folder / "events.jsonl").write_text("line\n")).start()
            started = time.monotonic()
            self.assertTrue(watch.wait(5))
            self.assertLess(time.monotonic() - started, 2)

    def test_wake_ends_a_wait_from_another_thread(self):
        watch = file_watch.open_watch()
        self.addCleanup(watch.close)
        threading.Timer(0.05, watch.wake).start()
        started = time.monotonic()
        self.assertTrue(watch.wait(5))
        self.assertLess(time.monotonic() - started, 2)

    def test_signature_changes_with_each_atomic_write(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            self.assertIsNone(file_watch.signature(path))
            _write(path, {"status": "running"})
            first = file_watch.signature(path)
            _write(path, {"status": "running"})
            self.assertNotEqual(file_watch.signature(path), first)


class HeartbeatTests(unittest.TestCase):
    def setUp(self):
        from native_fixtures import runtime as rt
        from runs import heartbeat as run_heartbeat
        from screen import store
        from storage import paths as runtime_paths
        from storage.files import atomic_write_json
        self.rt, self.run_heartbeat, self.store = rt, run_heartbeat, store
        directory = tempfile.TemporaryDirectory(prefix="af-resident-")
        self.addCleanup(directory.cleanup)
        self.project = Path(directory.name) / "project"
        self.project.mkdir()
        agents = Path(runtime_paths.resolve(self.project, create=True)["agentsRoot"])
        (agents / "main-wait" / "runs").mkdir(parents=True)
        atomic_write_json(agents / "main-wait" / "session.json", {
            "agentId": "main-wait", "role": "main", "provider": "codex", "projectRoot": str(self.project), "sessionId": None})
        prepared = rt.create_run(project_root=self.project, agent_id="main-wait", actor="human", request=b"request",
                                 session={"role": "main", "maxAttempts": 1})
        self.state = Path(prepared["statePath"])
        self.snapshot = store.locate(self.project).path("events", "main-wait", self.state.parent.name)

    def append(self, text):
        with (self.state.parent / "events.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"type": "native.delta", "stream": "final", "id": "m1", "text": text}) + "\n")

    def shown(self, text, seconds=3.0):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self.snapshot.exists() and f'"{text}"' in self.snapshot.read_text(encoding="utf-8"):
                return True
            time.sleep(0.002)
        return False

    def follow(self, watch_available):
        patch = (mock.patch.object(self.run_heartbeat.file_watch, "open_watch", return_value=None)
                 if not watch_available else mock.patch.object(self.run_heartbeat, "EVENTS_WATCH_FALLBACK", 60.0))
        with patch:
            heartbeat = self.rt.Heartbeat(self.state.parent / "heartbeat.json", self.state, 60.0)
            heartbeat.start()
            try:
                time.sleep(0.05)
                started = time.monotonic()
                self.append("first")
                self.assertTrue(self.shown("first"))
                # With the fallback at 60 s, only the write's notification can show it this soon.
                self.assertLess(time.monotonic() - started, 1.0)
                self.append("last")
            finally:
                heartbeat.close()
        self.assertIn('"last"', self.snapshot.read_text(encoding="utf-8"))

    @unittest.skipIf(file_watch.open_watch() is None, "inotify is unavailable on this OS")
    def test_a_write_to_the_event_log_wakes_the_follower(self):
        self.follow(watch_available=True)

    def test_without_a_watch_the_follower_polls_as_before(self):
        self.follow(watch_available=False)

    def test_a_tick_publishes_only_a_waiting_change_mark_and_always_rewrites_the_heartbeat(self):
        from storage import screen_changes
        runtime = mock.Mock(SCHEMA_VERSION=1, now=mock.Mock(side_effect=["t1", "t2", "t3"]))
        runtime.process_identity.return_value = None
        beat = self.run_heartbeat.Heartbeat(runtime, self.state.parent / "heartbeat.json", self.state, 0.01)
        runtime_root = self.state.parents[4]
        for name in screen_changes.take(runtime_root):
            self.assertTrue(name)  # Marks left by creating the run; the test starts without any.
        beat._write()
        beat._tick_publish()
        runtime.screen_publish.publish_quietly.assert_not_called()
        screen_changes.mark(runtime_root, screen_changes.agent_mark("main-wait"))
        beat._write()
        beat._tick_publish()
        runtime.screen_publish.publish_quietly.assert_called_once_with(path=self.state)
        self.assertEqual(runtime.atomic_write_json.call_count, 2)  # Liveness is rewritten on every tick.


class FakeWatch:
    """A watch that never notifies: the driver must find changes by comparing files each cycle."""

    def __init__(self):
        self.waits = []

    def add(self, directory, names=None):
        return True

    def wait(self, timeout):
        self.waits.append(timeout)
        time.sleep(timeout)
        return False

    def close(self):
        pass


class DriverWaitTests(unittest.TestCase):
    """Uses the loop fixture's setup with a real (or never-notifying) watch instead of a patched sleep."""

    setUp = base.AgentLoopContractTests.setUp
    start = base.AgentLoopContractTests.start

    def drive_with(self, started, watch, events, cycle=0.2, stale=60.0):
        args = self.agent_loop.build_parser().parse_args(["drive", "--project-root", str(self.root),
            "--work-agent", "work-agent", "--loop-id", started["loopId"]])
        calls = []
        reconcile = self.agent_loop.reconcile_loop

        def counted(arguments):
            calls.append(time.monotonic())
            return reconcile(arguments)

        timers = [threading.Timer(delay, action) for delay, action in events]
        with mock.patch.object(self.agent_loop, "open_watch", return_value=watch), \
             mock.patch.object(self.agent_loop, "reconcile_loop", side_effect=counted), \
             mock.patch.object(self.agent_loop, "RECONCILE_SECONDS", cycle), \
             mock.patch.object(self.agent_loop, "STALE_CHECK_SECONDS", stale):
            for timer in timers:
                timer.start()
            try:
                ended = self.agent_loop.drive_loop(args)
            finally:
                for timer in timers:
                    timer.cancel()
        return ended, calls

    def same_status_write(self, started):
        run = self.runtime.runs[("work-agent", started["latestWorkRunId"])]
        self.runtime.persist({**run, "usage": {"tokens": 1}})  # A running worker's usage write.

    @unittest.skipIf(file_watch.open_watch() is None, "inotify is unavailable on this OS")
    def test_a_status_change_wakes_the_driver_and_other_state_writes_do_not(self):
        started = self.start(["--task-mode", "work"])
        finished = []

        def complete():
            finished.append(time.monotonic())
            self.runtime.complete_work("work-agent", started["latestWorkRunId"])

        events = [(0.4, lambda: self.same_status_write(started)), (0.8, lambda: self.same_status_write(started)),
                  (1.2, complete)]
        ended, calls = self.drive_with(started, file_watch.open_watch(), events, cycle=0.2)
        self.assertEqual(ended["status"], "completed")
        # One reconcile while the child ran, one after its status changed; the usage writes reconciled nothing.
        self.assertEqual(len(calls), 2)
        self.assertLess(calls[1] - finished[0], 1.0)

    def test_a_missed_notification_is_seen_within_one_cycle(self):
        started = self.start(["--task-mode", "work"])
        watch = FakeWatch()
        finished = []

        def complete():
            finished.append(time.monotonic())
            self.runtime.complete_work("work-agent", started["latestWorkRunId"])

        ended, calls = self.drive_with(started, watch, [(0.3, complete)], cycle=0.1)
        self.assertEqual(ended["status"], "completed")
        self.assertEqual(len(calls), 2)
        self.assertLessEqual(max(watch.waits), 0.1)
        self.assertLess(calls[1] - finished[0], 0.1 + 0.5)

    def test_changes_never_reconcile_more_often_than_the_cycle(self):
        started = self.start(["--task-mode", "work"])
        watch = FakeWatch()

        def flip():
            run = self.runtime.runs[("work-agent", started["latestWorkRunId"])]
            run["status"] = "running" if run["status"] != "running" else "starting"
            self.runtime.persist(run)

        events = [(0.05 * step, flip) for step in range(1, 12)] + [
            (0.7, lambda: self.runtime.complete_work("work-agent", started["latestWorkRunId"]))]
        ended, calls = self.drive_with(started, watch, events, cycle=0.25)
        self.assertEqual(ended["status"], "completed")
        gaps = [later - earlier for earlier, later in zip(calls, calls[1:], strict=False)]
        self.assertTrue(gaps and min(gaps) >= 0.25 - 0.01, gaps)

    def test_the_stale_child_check_keeps_its_interval_while_nothing_changes(self):
        started = self.start(["--task-mode", "work"])
        ended, calls = self.drive_with(started, FakeWatch(), [
            (0.9, lambda: self.runtime.complete_work("work-agent", started["latestWorkRunId"]))], cycle=0.05, stale=0.3)
        self.assertEqual(ended["status"], "completed")
        self.assertGreaterEqual(len(self.runtime.stale_checks), 2)
        # Each stale check is followed by a reconcile; nothing else reconciled while the child ran unchanged.
        self.assertLessEqual(len(calls), len(self.runtime.stale_checks) + 2)


class RosterIndexTests(unittest.TestCase):
    def setUp(self):
        import project_fixtures  # The loop fixtures dispatch into a registered project.
        self.agent_exec, self.agent_loop = base.load_modules()
        from conductor import team
        self.team = team
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runtime = base.FakeRuntime(self.root, self.agent_exec)
        patch = mock.patch.object(self.agent_loop, "AgentRuntime", return_value=self.runtime)
        patch.start()
        self.addCleanup(patch.stop)
        project_fixtures.register(self.root)
        for name, agent in (("one", "idx-worker"), ("two", "idx-other")):
            request = self.root / f"{name}.md"
            request.write_text(f"Goal: {name}\n", encoding="utf-8")
            self.agent_loop.start_loop(self.agent_loop.build_parser().parse_args([
                "start", "--project-root", str(self.root), "--request-file", str(request), "--work-agent", agent,
                "--task-mode", "work", "--codex", "/bin/true", "--receipt-recovery", "manual"]))
        self.index = Path(self.agent_exec.runtime_paths.resolve(self.root)["runtimeRoot"]) / self.team.INDEX_FILE

    def views(self):
        roster = self.team.roster(self.agent_exec, self.root)
        history = self.team.history(self.agent_exec, self.root, "idx-worker")
        candidates = self.team.candidates(self.agent_exec, self.root, {"role": "work"})
        for value in (history["worker"], *roster["workers"]):
            value.pop("observedAt", None)
        candidates.pop("checkedAt", None)
        return roster, history, candidates

    def reads(self):
        read = self.team._read
        calls = []

        def counted(runtime, path, problems, **identity):
            calls.append(Path(path))
            return read(runtime, path, problems, **identity)

        return calls, mock.patch.object(self.team, "_read", side_effect=counted)

    def test_unchanged_records_come_from_the_index_with_the_same_views(self):
        self.index.unlink(missing_ok=True)
        calls, patch = self.reads()
        with patch:
            full = self.views()
            first = len(calls)
            self.assertTrue(self.index.exists())
            again = self.views()
        self.assertEqual(full, again)
        self.assertGreater(first, 0)
        self.assertEqual(len(calls), first)  # The two later views of the first call read everything once.
        calls.clear()
        run = self.runtime.runs[("idx-worker", "run-1")]
        self.runtime.complete_work("idx-worker", "run-1")
        with patch:
            changed = self.views()
        self.assertEqual({path.name for path in calls}, {"state.json"})
        self.assertEqual({path.parent.name for path in calls}, {"run-1"})
        self.index.unlink()
        with patch:
            self.assertEqual(self.views(), changed)  # A full read gives the same views.
        worker = next(item for item in changed[0]["workers"] if item["agentId"] == "idx-worker")
        self.assertEqual(worker["latestRun"]["status"], run["status"])

    def test_an_unreadable_record_is_still_a_problem_and_a_pending_migration_bypasses_the_index(self):
        self.views()
        state = self.agent_exec.agent_root(self.root) / "idx-other" / "runs" / "run-2" / "state.json"
        state.write_text("{not json", encoding="utf-8")
        roster = self.team.roster(self.agent_exec, self.root)
        self.assertEqual([item["runId"] for item in roster["problems"]], ["run-2"])
        session = self.agent_exec.agent_root(self.root) / "idx-worker" / "session.json"
        pending = os.open(self.index.parent / "migration-pending.json", os.O_WRONLY | os.O_CREAT, 0o600)
        os.write(pending, b"{}")
        os.close(pending)
        index = self.team._Index(self.agent_exec, self.root)
        self.assertIsNone(index.path)  # A pending migration never takes records from the index.
        calls, patch = self.reads()
        with patch:
            index.read(self.agent_exec, session, os.lstat(session), [], agentId="idx-worker", kind="session")
        self.assertEqual(calls, [session])


class InboxIndexTests(unittest.TestCase):
    def setUp(self):
        from hooks import team_inbox
        self.inbox_module = team_inbox
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.state = root / "agents" / "worker" / "runs" / "run-1" / "state.json"
        self.state.parent.mkdir(parents=True)
        self.inbox = root / "messages" / "worker"
        self.inbox.mkdir(parents=True)
        for number in range(6):
            _write(self.inbox / f"msg-{number:02d}.json", {"id": f"msg-{number:02d}", "text": f"delivered {number}",
                                                            "status": "delivered", "from": {"actor": "runtime"}})
        self.long = "x" * 20000
        _write(self.inbox / "msg-10.json", {"id": "msg-10", "text": self.long, "status": "queued",
                                            "from": {"actor": "runtime"}})

    def scan(self):
        loads = json.loads
        opened = []

        def counted(text, *args, **kwargs):
            opened.append(text)
            return loads(text, *args, **kwargs)

        with mock.patch.object(self.inbox_module.json, "loads", side_effect=counted):
            values = self.inbox_module.queued(self.inbox, set(), self.state.parent)
        return values, opened

    def test_only_queued_or_changed_messages_are_read_again_and_each_is_whole(self):
        values, opened = self.scan()
        self.assertEqual([value["id"] for value in values], ["msg-10"])
        self.assertEqual(values[0]["text"], self.long)
        self.assertEqual(len(opened), 7)
        values, opened = self.scan()
        self.assertEqual([value["text"] for value in values], [self.long])
        self.assertEqual(len(opened), 2)  # The index and the queued message; delivered ones are skipped.
        _write(self.inbox / "msg-03.json", {"id": "msg-03", "text": "queued again", "status": "queued",
                                            "from": {"actor": "runtime"}})
        values, _opened = self.scan()
        self.assertEqual([value["id"] for value in values], ["msg-03", "msg-10"])
        self.assertEqual(values, self.inbox_module.queued(self.inbox, set()))  # Same as a full read.

    def test_take_delivers_each_message_once(self):
        message = "y" * 5000  # Within the hook's own context limit (`LIMIT`), so it is shown whole.
        _write(self.inbox / "msg-10.json", {"id": "msg-10", "text": message, "status": "queued",
                                            "from": {"actor": "runtime"}})
        text, ids = self.inbox_module.take(self.state, "hook")
        self.assertEqual(ids, ["msg-10"])
        self.assertIn(message, text)
        again, ids = self.inbox_module.take(self.state, "hook")
        self.assertEqual((again, ids), (None, []))


if __name__ == "__main__":
    unittest.main()
