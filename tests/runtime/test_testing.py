"""Public test-tool behavior: real processes, immutable expectations and persistent browsers."""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from urllib.request import Request, urlopen

from storage import paths

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/testing.py"


class TestingHarnessTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.root = self.base / "project"
        self.root.mkdir()
        self.home = self.base / "home"
        paths.resolve(self.root, create=True, home=self.home)
        self.sessions = []
        self.addCleanup(self.stop_sessions)
        self.app = self.root / "app.py"
        self.app.write_text("import os,json,sys\nfrom pathlib import Path\np=Path(os.environ['AF_TEST_DATA_DIR'])/'state.json'\np.write_text(json.dumps({'value':sys.argv[1]}))\n")

    def stop_sessions(self):
        for session in self.sessions:
            self.call("finish", session=session, allow_failure=True)

    def call(self, command, data=None, *, session=None, extra=(), allow_failure=False):
        argv = [sys.executable, str(SCRIPT), command]
        if command != "catalog":
            argv += ["--project-root", str(self.root), "--runtime-home", str(self.home)]
        if session:
            argv += ["--session", session]
        if data is not None:
            argv += ["--input-json", json.dumps(data)]
        finished = subprocess.run([*argv, *extra], capture_output=True, text=True, timeout=90,
                                  env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        result = json.loads(finished.stdout)
        if not allow_failure:
            self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
        return finished.returncode, result

    def manifest(self):
        return {"schemaVersion": 1, "name": "Command persistence", "build": {"files": ["app.py"]},
                "environment": {"kind": "command"},
                "scenarios": [{"id": "save", "title": "Save setting", "checks": [{"id": "value", "operator": "equals", "expected": "saved",
                               "probe": {"kind": "file", "path": "${dataDir}/state.json", "jsonPointer": "/value"}}]}]}

    def start(self, manifest=None):
        filename = self.base / "manifest.json"
        filename.write_text(json.dumps(manifest or self.manifest()))
        _, state = self.call("start", extra=("--file", str(filename)))
        self.sessions.append(state["session"])
        self.assertEqual(state["executionStatus"], "ready", state)
        return state

    def action(self, session, value):
        return self.call("act", {"scenario": "save", "action": "exec", "argv": [sys.executable, "app.py", value]}, session=session)

    def test_saved_profile_changes_do_not_rewrite_a_running_session(self):
        manifest = self.manifest()
        _, settings = self.call("configure", manifest, extra=("--profile", "save-setting"))
        self.assertEqual(settings["profiles"][0]["manifest"], manifest)
        _, state = self.call("start", extra=("--profile", "save-setting"))
        session = state["session"]
        self.sessions.append(session)
        manifest["scenarios"][0]["checks"][0]["expected"] = "changed-after-start"
        self.call("configure", manifest, extra=("--profile", "save-setting"))
        self.action(session, "saved")
        _, result = self.call("check", {"scenario": "save", "check": "value"}, session=session)
        self.assertEqual(result["verdict"], "passed")
        _, status = self.call("status", session=session)
        self.assertEqual(status["scenarios"][0]["checks"][0]["expected"], "saved")
        code, error = self.call("configure", manifest, extra=("--profile", "../outside"), allow_failure=True)
        self.assertEqual((code, error["error"]["code"]), (1, "invalid_profile"))

    def test_catalog_is_complete_and_schema_matches_runtime_rejections(self):
        _, catalog = self.call("catalog")
        self.assertEqual({item["name"] for item in catalog["tools"]}, {"test." + name for name in ("start", "observe", "act", "inspect", "check", "reset", "review", "finish", "doctor", "setup", "environments", "configure")})
        _, configure = self.call("catalog", extra=("--tool", "test.configure"))
        self.assertEqual(configure["tools"][0]["invocation"]["profileOption"], "--profile")
        self.assertEqual(catalog["drivers"]["command"]["actions"], ["exec"])
        state = self.start()
        code, error = self.call("check", {"scenario": "save", "check": "value", "actual": "saved"}, session=state["session"], allow_failure=True)
        self.assertEqual((code, error["error"]["code"]), (1, "invalid_input"))

    def test_real_command_failures_reset_and_unchecked_review_remain_visible(self):
        seed = self.root / "seed"
        seed.mkdir()
        (seed / "state.json").write_text(json.dumps({"value": "initial"}))
        manifest = self.manifest()
        manifest["environment"]["seed"] = "seed"
        state = self.start(manifest)
        session = state["session"]
        check = {"scenario": "save", "check": "value"}
        _, result = self.call("check", check, session=session)
        self.assertEqual(result["verdict"], "unverified")
        self.action(session, "saved")
        _, passed = self.call("check", check, session=session)
        self.assertEqual(passed["actual"], "saved")
        self.assertEqual(passed["verdict"], "passed")
        self.action(session, "wrong")
        _, changed = self.call("status", session=session)
        self.assertEqual(changed["checks"], {}, "a mutation invalidates the scenario's old pass")
        code, failed = self.call("check", check, session=session, allow_failure=True)
        self.assertEqual((code, failed["verdict"]), (2, "failed"))
        failure_evidence = Path(failed["evidence"])
        (seed / "state.json").write_text(json.dumps({"value": "changed outside the session"}))
        self.call("reset", session=session)
        self.assertTrue(failure_evidence.exists())
        _, fresh = self.call("inspect", {"probe": {"kind": "file", "path": "${dataDir}/state.json"}}, session=session)
        self.assertEqual(json.loads(fresh["value"]), {"value": "initial"}, "reset uses the original frozen seed")
        self.action(session, "saved")
        self.call("check", check, session=session)
        _, report = self.call("finish", session=session)
        self.assertEqual((report["automationVerdict"], report["humanVerdict"], report["outcome"]), ("passed", "pending", "unverified"))
        self.assertEqual(report["scenarios"][0]["humanReview"]["verdict"], "pending")
        self.assertTrue(Path(report["report"]).exists())
        self.assertFalse(any(self.root.glob(".agent-factory*")))

    def test_build_and_manifest_changes_invalidate_previous_passes(self):
        for change in ("build", "manifest"):
            with self.subTest(change=change):
                state = self.start()
                self.action(state["session"], "saved")
                self.call("check", {"scenario": "save", "check": "value"}, session=state["session"])
                if change == "build":
                    self.app.write_text(self.app.read_text() + "\n# changed build\n")
                else:
                    frozen = Path(state["manifest"])
                    data = json.loads(frozen.read_text())
                    data["scenarios"][0]["checks"][0]["expected"] = "wrong"
                    paths.write(frozen, data)
                code, result = self.call("inspect", {"probe": {"kind": "file", "path": "app.py"}}, session=state["session"], allow_failure=True)
                self.assertEqual(code, 1)
                self.assertEqual(result["error"]["code"], change + "_changed")
                _, report = self.call("finish", session=state["session"])
                self.assertEqual(report["outcome"], "unverified")

    def test_human_review_pauses_mutation_and_records_separate_verdict(self):
        state = self.start()
        session = state["session"]
        self.action(session, "saved")
        self.call("check", {"scenario": "save", "check": "value"}, session=session)
        _, review = self.call("review", session=session)
        code, result = self.action_paused(session)
        self.assertEqual((code, result["error"]["code"]), (1, "human_review_active"))
        req = Request(review["reviewUrl"] + "action", data=json.dumps({"action": "verdict", "scenario": "save", "verdict": "passed", "note": "Auxiliary review transport check"}).encode(), headers={"Content-Type": "application/json"})
        with urlopen(req, timeout=5) as response:
            self.assertEqual(json.load(response)["source"], "review-console")
        _, report = self.call("finish", session=session)
        self.assertEqual((report["automationVerdict"], report["humanVerdict"], report["outcome"]), ("passed", "passed", "passed"))

    def action_paused(self, session):
        return self.call("act", {"scenario": "save", "action": "exec", "argv": [sys.executable, "app.py", "changed"]}, session=session, allow_failure=True)

    @unittest.skipIf(os.name == "nt", "SIGKILL recovery scenario is POSIX-specific")
    def test_supervisor_loss_is_unverified_and_finish_recovers_owned_processes(self):
        manifest = self.manifest()
        manifest["environment"]["argv"] = [sys.executable, "-c", "import time; time.sleep(300)"]
        state = self.start(manifest)
        os.kill(state["supervisor"]["pid"], signal.SIGKILL)
        code, observed = self.call("status", session=state["session"], allow_failure=True)
        self.assertEqual(code, 1)
        self.assertEqual(observed["executionStatus"], "interrupted")
        _, result = self.call("finish", session=state["session"])
        self.assertEqual(result["outcome"], "unverified")

    @unittest.skipUnless(os.environ.get("PLAYWRIGHT_MODULE"), "Set PLAYWRIGHT_MODULE to opt into the installed real browser")
    def test_browser_survives_calls_and_reload_and_reset_clears_profile(self):
        page = self.root / "index.html"
        page.write_text('<title>Persistence</title><label>Setting<input id="setting"></label><button id="save">Save</button><script>setting.value=localStorage.getItem("value")||"";save.onclick=()=>localStorage.setItem("value",setting.value)</script>')
        manifest = self.manifest()
        manifest["build"]["files"] = ["index.html"]
        manifest["environment"] = {"kind": "browser", "url": page.as_uri()}
        manifest["scenarios"][0]["checks"][0]["probe"] = {"kind": "browser", "selector": "#setting", "property": "value"}
        state = self.start(manifest)
        session = state["session"]
        for action in ({"action": "fill", "selector": "#setting", "text": "saved"}, {"action": "click", "selector": "#save"}, {"action": "reload"}):
            self.call("act", {"scenario": "save", **action}, session=session)
        _, result = self.call("check", {"scenario": "save", "check": "value"}, session=session)
        self.assertEqual(result["verdict"], "passed")
        _, observed = self.call("observe", session=session)
        self.assertEqual(observed["captureKind"], "live-browser-viewport")
        self.assertTrue(Path(observed["screenshot"]).read_bytes().startswith(b"\x89PNG"))
        self.call("reset", session=session)
        _, fresh = self.call("inspect", {"probe": {"kind": "browser", "selector": "#setting", "property": "value"}}, session=session)
        self.assertEqual(fresh["value"], "")
        self.assertTrue(list(Path(state["directory"]).glob("trace-*.zip")))


class StartSetupTests(unittest.TestCase):
    """Unit P15 (K35): `start` itself does the setup a session needs; the caller no longer decides it."""

    def setUp(self):
        from types import SimpleNamespace
        from execution.testing import environment
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.environment = environment
        self.args = SimpleNamespace(runtime_home=Path(temporary.name) / "home", project_root=Path(temporary.name))
        self.managed = Path(temporary.name) / "home" / "tools" / "testing" / "node_modules" / "playwright"

    def decide(self, manifest, *, ready=False, found=None):
        from unittest import mock
        missing = self.environment.ContractError("playwright_unavailable", "none")
        with mock.patch.object(self.environment, "doctor", return_value={"ready": ready}) as doctor, \
                mock.patch.object(self.environment, "setup", return_value={"kind": "test-dependencies", "ready": True}) as setup, \
                mock.patch("system.browser.playwright_module", side_effect=[missing] if found is None else [str(found)]):
            return self.environment.start_setup(self.args, manifest), doctor.called, setup.called

    def test_only_a_browser_session_without_tools_installs(self):
        command = {"environment": {"kind": "command"}}
        self.assertEqual(self.decide(command), (None, False, False))
        browser = {"environment": {"kind": "browser", "url": "file:///x"}}
        self.assertEqual(self.decide(browser, ready=True), (None, True, False))
        self.assertEqual(self.decide({"environment": {**browser["environment"], "playwrightModule": "/own"}}), (None, False, False))
        # The project's own Playwright is used as before; nothing installs.
        self.assertEqual(self.decide(browser, found=self.args.project_root / "node_modules" / "playwright"), (None, True, False))
        result, _, installed = self.decide(browser)
        self.assertTrue(installed)
        self.assertEqual(result["kind"], "test-dependencies")
        # The recommended folder exists but is not ready (a missing Chromium): setup repairs it.
        self.assertTrue(self.decide(browser, found=self.managed)[2])
        self.assertEqual(self.decide("not a manifest"), (None, False, False))


class SupervisorServerTests(unittest.TestCase):
    def test_a_reply_in_flight_is_written_before_the_server_process_ends(self):
        # `finish` shuts the supervisor down from its own request and replies after. The child below does the same with
        # a delayed reply and ends as soon as serve_forever returns; the reply must still arrive (2026-12-21).
        child = """
import sys, threading, time
from http.server import BaseHTTPRequestHandler
from execution.testing.supervisor import SupervisorServer
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        threading.Thread(target=self.server.shutdown, daemon=True).start()
        time.sleep(0.5)
        self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.write(b"ok")
    def log_message(self, *args):
        pass
server = SupervisorServer(("127.0.0.1", 0), Handler)
print(server.server_port, flush=True)
try:
    server.serve_forever(poll_interval=0.05)
finally:
    server.server_close()
"""
        runtime = Path(__file__).resolve().parents[2] / "runtime"
        process = subprocess.Popen([sys.executable, "-c", child], stdout=subprocess.PIPE, text=True,
                                   env={**os.environ, "PYTHONPATH": str(runtime) + os.pathsep + os.environ.get("PYTHONPATH", "")})
        self.addCleanup(process.kill)
        port = int(process.stdout.readline())
        with urlopen(f"http://127.0.0.1:{port}/", timeout=10) as response:
            self.assertEqual(response.read(), b"ok")
        self.assertEqual(process.wait(timeout=10), 0)


if __name__ == "__main__":
    unittest.main()
