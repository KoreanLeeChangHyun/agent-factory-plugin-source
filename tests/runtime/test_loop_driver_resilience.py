"""A loop driver survives a plugin update and never retries a broken control plane forever.

Observed 2026-11-15: a plugin update removed the cache copy a driver started from; every exec call then
returned nothing and the driver retried `child_runtime_failure` 568 times over 4.7 hours while the
finished task still looked running.
"""
from __future__ import annotations

import runtime_test_home  # noqa: F401  Isolate all runtime subprocesses from the real home.

import io
import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

import test_agent_loop as base


def plugin_copy(cache: Path, marketplace: str, version: str, status: str | None = None) -> Path:
    """A minimal installed copy; its exec.py answers `status` like the real one when `status` is given."""
    root = cache / marketplace / "agent-factory" / version
    (root / "scripts").mkdir(parents=True)
    body = f"import json\nprint(json.dumps({{'kind': 'status', 'run': {{'status': {status!r}}}}}))\n" if status else ""
    (root / "scripts" / "exec.py").write_text(body)
    (root / "scripts" / "loop.py").write_text("")
    return root


class InstalledScriptTests(unittest.TestCase):
    def setUp(self):
        self.agent_exec, self.loop = base.load_modules()
        temporary = base.tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.cache = Path(temporary.name) / "plugins" / "cache"

    def test_status_read_succeeds_after_the_start_copy_is_removed(self):
        old = plugin_copy(self.cache, "candidate", "1.0.0-old")
        plugin_copy(self.cache, "candidate", "1.0.0-new", status="completed")
        runtime = object.__new__(self.loop.AgentRuntime)
        runtime.project_root = self.cache
        runtime.script = old / "scripts" / "exec.py"
        runtime.parent_state_path = None
        for path in (old / "scripts").iterdir():
            path.unlink()
        (old / "scripts").rmdir()
        old.rmdir()
        with mock.patch.object(self.agent_exec.runtime_paths, "arguments", return_value=[]):
            self.assertEqual(runtime.status("work-agent", "run-1"), {"status": "completed"})

    def test_newest_copy_of_the_same_marketplace_replaces_a_removed_one(self):
        old = self.cache / "candidate" / "agent-factory" / "1.0.0-old" / "scripts" / "loop.py"
        older = plugin_copy(self.cache, "candidate", "0.9")
        newer = plugin_copy(self.cache, "candidate", "1.1")
        plugin_copy(self.cache, "official", "9.9")  # Another channel's copy is never chosen.
        now = time.time()
        os.utime(older / "scripts" / "exec.py", (now - 100, now - 100))
        os.utime(newer / "scripts" / "exec.py", (now, now))
        self.assertEqual(self.loop.installed_script(old), newer / "scripts" / "loop.py")

    def test_an_intact_or_unmanaged_copy_keeps_its_path(self):
        intact = plugin_copy(self.cache, "candidate", "1.0") / "scripts" / "exec.py"
        plugin_copy(self.cache, "candidate", "2.0")
        self.assertEqual(self.loop.installed_script(intact), intact)
        # A development checkout is updated in place; nothing beside it is a replacement.
        development = self.cache.parent.parent / "workspace" / "plugin" / "scripts" / "exec.py"
        self.assertEqual(self.loop.installed_script(development), development)

    def test_without_a_replacement_the_removed_path_is_kept(self):
        removed = self.cache / "candidate" / "agent-factory" / "1.0" / "scripts" / "exec.py"
        self.assertEqual(self.loop.installed_script(removed), removed)


class ChildFailureLogTests(unittest.TestCase):
    def setUp(self):
        self.agent_exec, self.loop = base.load_modules()
        self.runtime = object.__new__(self.loop.AgentRuntime)
        self.runtime.project_root = Path("/tmp/project")
        self.runtime.script = Path("/tmp/exec.py")
        self.runtime.parent_state_path = None
        for patch in (mock.patch.object(self.loop.time, "sleep"),
                      mock.patch.object(self.agent_exec.runtime_paths, "arguments", return_value=[])):
            patch.start()
            self.addCleanup(patch.stop)

    def failed_call(self, process):
        with mock.patch.object(self.loop.subprocess, "run", return_value=process), \
             mock.patch.object(sys, "stderr", new_callable=io.StringIO) as log:
            with self.assertRaises(self.agent_exec.ContractError) as failure:
                self.runtime.call(["send", "--agent", "work-agent", "--request-file", "/private/request.md"])
        return failure.exception, log.getvalue()

    def test_child_stderr_reaches_the_driver_log_redacted_and_bounded(self):
        stderr = ("noise\n" * 2000 + "Traceback (most recent call last):\n"
                  "python3: can't open file '/cache/1.0/scripts/exec.py': [Errno 2] No such file or directory\n"
                  "api_key=sk-proj-abcdefghijklmnopqrstuvwxyz0123 Authorization: Bearer abc.def.ghi\n")
        error, log = self.failed_call(mock.Mock(returncode=2, stdout="", stderr=stderr))
        self.assertEqual(error.code, "child_runtime_failure")
        self.assertIn("Agent runtime `send` failed (exit 2, /tmp/exec.py)", log)
        self.assertIn("No such file or directory", log)
        self.assertNotIn("sk-proj-abcdefghijklmnopqrstuvwxyz0123", log)
        self.assertNotIn("abc.def.ghi", log)
        self.assertNotIn("/private/request.md", log)  # Flag values are never logged.
        self.assertLess(len(log), self.loop.CHILD_STDERR_LOG_CHARS + 300)

    def test_a_clean_error_answer_is_not_logged(self):
        answer = json.dumps({"kind": "error", "error": {"code": "dispatch_not_found", "message": "none"}})
        error, log = self.failed_call(mock.Mock(returncode=2, stdout=answer + "\n", stderr=""))
        self.assertEqual(error.code, "dispatch_not_found")
        self.assertEqual(log, "")

    def test_a_timed_out_child_is_logged(self):
        timeout = self.loop.subprocess.TimeoutExpired("exec.py", 30, stderr=b"stuck in provider start")
        with mock.patch.object(self.loop.subprocess, "run", side_effect=timeout), \
             mock.patch.object(sys, "stderr", new_callable=io.StringIO) as log:
            with self.assertRaises(self.loop.subprocess.TimeoutExpired):
                self.runtime.call(["send"])
        self.assertIn("failed (exit timeout", log.getvalue())
        self.assertIn("stuck in provider start", log.getvalue())


class DriverResilienceTests(base.AgentLoopContractTests):
    """Reuses the loop fixture; only the tests below run here."""

    def drive_args(self, started):
        return self.agent_loop.build_parser().parse_args([
            "drive", "--project-root", str(self.root), "--work-agent", "work-agent", "--loop-id", started["loopId"]])

    def drive_failing(self, started, side_effect):
        with mock.patch.object(self.agent_loop, "reconcile_loop", side_effect=side_effect) as reconcile, \
             mock.patch.object(self.agent_loop, "open_watch", return_value=None), \
             mock.patch.object(self.agent_loop.time, "sleep"), mock.patch.object(sys, "stderr", new_callable=io.StringIO):
            return self.agent_loop.drive_loop(self.drive_args(started)), reconcile

    def test_repeated_transient_failure_stops_for_heal_instead_of_retrying_forever(self):
        started = self.start()
        failure = self.agent_exec.ContractError("child_runtime_failure", "Agent runtime returned no response")
        ended, reconcile = self.drive_failing(started, failure)
        limit = self.agent_loop.TRANSIENT_RETRY_LIMIT
        self.assertEqual(reconcile.call_count, limit)
        self.assertEqual(ended["status"], "runtime-error")
        self.assertEqual(ended["controlPlaneError"]["code"], "driver_retry_exhausted")
        self.assertIn("child_runtime_failure repeated 10 times", ended["controlPlaneError"]["message"])
        self.assertEqual(self.agent_loop.failure_class(ended["controlPlaneError"]), "transient")
        stored = self.agent_exec.safe_read_json(Path(started["statePath"]))
        self.assertEqual(stored["recovery"]["consecutiveAttempts"], limit)
        # The accepted child and graph are intact: the task is not marked blocked and nothing was redispatched.
        self.assertEqual(stored["workflow"]["tasks"][0]["workStatus"], "running")
        self.assertEqual(stored["currentChild"]["runId"], started["latestWorkRunId"])
        self.assertTrue(self.agent_loop.driverless(stored))
        # `heal` takes over from the recorded run state once the control plane answers again.
        self.runtime.complete_work("work-agent", started["latestWorkRunId"])
        with mock.patch.object(self.agent_loop, "launch_driver") as launch:
            healed = self.loop_main("heal", started["loopId"])
        self.assertEqual(healed["status"], "active")
        self.assertIsNotNone(healed["latestVerificationRunId"])
        self.assertEqual([item["role"] for item in self.runtime.dispatches], ["work", "verification"])
        launch.assert_called_once()

    def test_only_consecutive_failures_of_one_code_count(self):
        started = self.start()
        limit = self.agent_loop.TRANSIENT_RETRY_LIMIT
        failure = self.agent_exec.ContractError("child_runtime_failure", "no response")
        other = self.agent_exec.ContractError("runtime_failure", "other")
        sequence = [failure] * (limit - 1) + [{"status": "active"}] + [failure] * (limit - 1) + [other] + [failure] * limit
        ended, reconcile = self.drive_failing(started, sequence)
        self.assertEqual(reconcile.call_count, len(sequence))
        self.assertEqual(ended["controlPlaneError"]["code"], "driver_retry_exhausted")

    def test_an_uncoded_host_read_failure_is_retried_and_stays_healable(self):
        # Observed 2026-12-20: registry.json was group-readable for minutes and loops stopped for good.
        started = self.start()
        failure = ValueError("registry file must be private")
        ended, reconcile = self.drive_failing(started, failure)
        self.assertEqual(reconcile.call_count, self.agent_loop.TRANSIENT_RETRY_LIMIT)
        self.assertEqual(ended["controlPlaneError"]["code"], "driver_retry_exhausted")
        stored = self.agent_exec.safe_read_json(Path(started["statePath"]))
        self.assertTrue(self.agent_loop.driverless(stored))
        self.assertEqual(stored["workflow"]["tasks"][0]["workStatus"], "running")

    def test_a_code_bug_still_stops_at_once(self):
        started = self.start()
        ended, reconcile = self.drive_failing(started, KeyError("phase"))
        self.assertEqual(reconcile.call_count, 1)
        self.assertEqual(ended["controlPlaneError"]["code"], "driver_error")

    def test_driver_replaces_itself_when_a_plugin_update_removed_its_copy(self):
        started = self.start()
        cache = self.root / "plugins" / "cache"
        removed = cache / "candidate" / "agent-factory" / "1.0-old" / "scripts" / "loop.py"
        replacement = plugin_copy(cache, "candidate", "1.0-new") / "scripts" / "loop.py"
        lock = Path(started["statePath"]).parent / ".driver.lock"

        def exec_replacement(executable, argv):
            # The new driver must be able to take the loop: this one released the driver lock first.
            self.assertFalse(self.agent_loop.driver_running(Path(started["statePath"])))
            self.assertTrue(lock.exists())

        with mock.patch.object(self.agent_loop, "LOOP_SCRIPT", removed), \
             mock.patch.object(self.agent_loop.os, "execv", side_effect=exec_replacement) as execv, \
             mock.patch.object(self.agent_loop, "reconcile_loop") as reconcile, \
             mock.patch.object(sys, "stderr", new_callable=io.StringIO) as log:
            result = self.agent_loop.drive_loop(self.drive_args(started))
        reconcile.assert_not_called()
        executable, argv = execv.call_args.args
        self.assertEqual(executable, sys.executable)
        self.assertEqual(argv[:3], [sys.executable, str(replacement), "drive"])
        self.assertEqual(argv[argv.index("--loop-id") + 1], started["loopId"])
        self.assertEqual(argv[argv.index("--project-root") + 1], str(self.root))
        self.assertIn("removed by a plugin update", log.getvalue())
        # Same loop, same state: nothing was stopped or redispatched.
        self.assertEqual(result["status"], "active")
        self.assertEqual(len(self.runtime.dispatches), 1)

    def test_driver_without_a_replacement_keeps_running_its_loop(self):
        started = self.start(["--task-mode", "work"])
        removed = self.root / "plugins" / "cache" / "candidate" / "agent-factory" / "1.0" / "scripts" / "loop.py"

        def complete_active(_seconds):
            self.runtime.complete_work("work-agent", started["latestWorkRunId"])

        with mock.patch.object(self.agent_loop, "LOOP_SCRIPT", removed), \
             mock.patch.object(self.agent_loop.os, "execv") as execv, \
             mock.patch.object(self.agent_loop.time, "sleep", side_effect=complete_active), \
             mock.patch.object(self.agent_loop, "open_watch", return_value=None):
            ended = self.agent_loop.drive_loop(self.drive_args(started))
        execv.assert_not_called()
        self.assertEqual(ended["status"], "completed")


# Only the resilience cases run from this module; the inherited fixture's own tests run in test_agent_loop.
for _name in [name for name in vars(base.AgentLoopContractTests) if name.startswith("test_")]:
    setattr(DriverResilienceTests, _name, None)


if __name__ == "__main__":
    unittest.main()
