"""The tools tree's one writer (refactoring unit P15, K25): layout, the pinned managed install, the shared lock and
the test-tool setup going through it. The install cases come from the extension's managed-tools rule cases."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from system import tools
from execution.testing import environment

PLUGIN = Path(__file__).resolve().parents[2]


class ToolsTreeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "tools"

    def test_the_tree_has_one_recommended_place_per_platform_under_the_home(self):
        self.assertEqual(tools.root("/home/u/.agent-factory"), Path("/home/u/.agent-factory/tools"))
        self.assertEqual(tools.software_paths(Path("/r"), "linux"), {"python": Path("/r/env/bin/python3"), "git": Path("/r/env/bin/git"),
                                                                       "node": Path("/r/env/bin/node"), "npm": Path("/r/env/bin/npm")})
        self.assertEqual(tools.software_paths(Path("/r"), "win32")["python"], Path("/r/env/python.exe"))
        places = tools.testing_paths(Path("/r"))
        self.assertEqual((places["playwright"], places["browsers"]), (Path("/r/testing/node_modules/playwright"), Path("/r/browsers")))
        # The test tools the runtime detects and the browser driver uses are the same places.
        self.assertEqual(environment.tools_home("/h"), Path("/h/tools/testing"))

    def test_the_pins_match_the_extensions_bootstrap(self):
        source = (PLUGIN.parent / "extension" / "src" / "infrastructure" / "agent-factory" / "providers" / "managed-tools.ts")
        if not source.exists():
            self.skipTest("the extension checkout is not beside this plugin")
        text = source.read_text(encoding="utf-8")
        self.assertIn(f'MICROMAMBA_RELEASE = "{tools.MICROMAMBA_RELEASE}"', text)
        pinned = dict(re.findall(r'"([a-z0-9]+-[a-z0-9]+)": \{ asset: "[^"]+", sha256: "([0-9a-f]{64})"', text))
        self.assertEqual(pinned, {key: value[1] for key, value in tools.MICROMAMBA_ASSETS.items()})
        self.assertIn('MANAGED_PACKAGES = ["python=3.12", "git", "nodejs=22", "pyyaml"]', text)
        self.assertIn('".install.lock"', text)

    def test_the_install_verifies_the_pinned_micromamba_creates_the_environment_and_cleans_its_cache(self):
        binary = b"micromamba"
        calls, steps = [], []
        # The real asset table is pinned; a wrong download is refused before anything runs.
        with self.assertRaisesRegex(tools.ToolError, "checksum mismatch"):
            tools.install_software(self.root, platform="linux", arch="x64", fetch=lambda url: binary, run=lambda *a: calls.append("run"))
        self.assertEqual(calls, [])
        self.assertFalse((self.root / tools.INSTALL_LOCK).exists(), "the lock is released after a failure")
        paths = tools.software_paths(self.root, "linux")

        def run(argv, environment, log):
            calls.append([argv[0].endswith("micromamba"), *argv[1:]])
            self.assertEqual(environment["MAMBA_ROOT_PREFIX"], str(self.root / "mamba"))
            if argv[1] == "create":
                for path in paths.values():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text("")
        # A binary whose digest is not the pinned one is downloaded again and refused.
        (self.root / "bin" / "micromamba").write_bytes(binary)
        with self.assertRaisesRegex(tools.ToolError, "checksum mismatch"):
            tools.install_software(self.root, platform="linux", arch="x64", fetch=lambda url: binary, run=run)
        with self.assertRaisesRegex(tools.ToolError, "No managed tools"):
            tools.install_software(self.root, platform="sunos", arch="x64", run=run)

        def offline(url):
            raise OSError("no network in this test")
        with self.assertRaisesRegex(OSError, "no network in this test"):
            tools.install_software(self.root, platform="linux", arch="x64", on_step=steps.append, fetch=offline, run=run)
        self.assertEqual(steps, ["download"])
        self.assertFalse(tools.software_complete(self.root, "linux"))
        # With the pinned binary in place, the install creates the environment from conda-forge and cleans the cache.
        pinned = hashlib.sha256(binary).hexdigest()
        with mock.patch.dict(tools.MICROMAMBA_ASSETS, {"linux-x64": ("micromamba-linux-64", pinned)}):
            calls.clear(); steps.clear()
            result = tools.install_software(self.root, platform="linux", arch="x64", on_step=steps.append, fetch=offline, run=run)
        self.assertEqual(steps, ["environment", "cleanup"])
        self.assertEqual(calls[0][:5], [True, "create", "-y", "-p", str(self.root / "env")])
        self.assertEqual(calls[0][-7:], ["--override-channels", "-c", "conda-forge", *tools.MANAGED_PACKAGES])
        self.assertEqual(calls[1], [True, "clean", "-a", "-y"])
        self.assertTrue(result["complete"])
        self.assertEqual(result["steps"], ["environment", "cleanup"])
        self.assertTrue((self.root / "install.log").read_text().startswith("Agent Factory tools install "))
        # A repair of a complete environment installs into it; a partial one is replaced, not patched.
        with mock.patch.dict(tools.MICROMAMBA_ASSETS, {"linux-x64": ("micromamba-linux-64", pinned)}):
            calls.clear()
            tools.install_software(self.root, platform="linux", arch="x64", fetch=offline, run=run)
            self.assertEqual(calls[0][1], "install")
            paths["npm"].unlink()
            calls.clear()
            tools.install_software(self.root, platform="linux", arch="x64", fetch=offline, run=run)
            self.assertEqual(calls[0][1], "create")

    def test_an_existing_complete_environment_is_reported_and_only_missing_executables_fall_through(self):
        paths = tools.software_paths(self.root, "linux")
        paths["python"].parent.mkdir(parents=True)
        paths["python"].write_text(""); paths["git"].write_text("")
        self.assertEqual(tools.existing_software(self.root, "linux"), {"python": paths["python"], "git": paths["git"]})
        self.assertFalse(tools.software_complete(self.root, "linux"))
        paths["node"].write_text(""); paths["npm"].write_text("")
        self.assertTrue(tools.software_complete(self.root, "linux"))
        status = tools.status(self.root, "linux")
        self.assertTrue(status["complete"])
        self.assertEqual(status["software"]["git"], {"path": str(paths["git"]), "available": True})
        self.assertFalse(status["installing"])

    def test_one_install_at_a_time_shares_the_bootstraps_lock_and_a_dead_ones_lock_expires(self):
        self.root.mkdir()
        lock = self.root / tools.INSTALL_LOCK
        lock.write_text("4242")
        with self.assertRaisesRegex(tools.ToolError, "Another window is installing") as raised:
            with tools.install_lock(self.root):
                pass
        self.assertEqual(raised.exception.code, "tools_install_busy")
        self.assertTrue(tools.status(self.root)["installing"])
        old = time.time() - tools.STALE_LOCK - 5
        os.utime(lock, (old, old))
        with tools.install_lock(self.root):
            self.assertEqual(lock.read_text(), str(os.getpid()))
        self.assertFalse(lock.exists())

    def test_the_cli_reports_the_tree_and_refuses_a_busy_install(self):
        home = self.root.parent / "home"
        env = {key: value for key, value in os.environ.items() if not key.startswith("AGENT_FACTORY_")}
        def cli(*args):
            done = subprocess.run([sys.executable, str(PLUGIN / "scripts" / "tools.py"), *args, "--runtime-home", str(home)],
                                  capture_output=True, text=True, timeout=60, env=env)
            return done.returncode, json.loads(done.stdout)
        code, status = cli("status")
        self.assertEqual((code, status["kind"], status["complete"]), (0, "managed-tools", False))
        self.assertEqual(status["root"], str(home / "tools"))
        self.assertFalse((home / "tools").exists(), "status writes nothing")
        (home / "tools").mkdir(parents=True)
        (home / "tools" / tools.INSTALL_LOCK).write_text("1")
        code, refused = cli("install")
        self.assertEqual((code, refused["error"]["code"]), (1, "tools_install_busy"))

    def test_test_tool_setup_writes_only_through_the_tools_module(self):
        home = self.root.parent / "home"
        args = SimpleNamespace(runtime_home=home, project_root=self.root.parent)
        not_ready = {"ready": False, "dependencies": [{"id": "node", "available": True}, {"id": "playwright", "available": False},
                                                      {"id": "chromium", "available": False}]}
        ready = {**not_ready, "ready": True}
        with mock.patch.object(environment, "doctor", side_effect=[not_ready, ready]), \
                mock.patch.object(environment, "node_probe", return_value=("/usr/bin/node", "v22.0.0")), \
                mock.patch.object(environment.shutil, "which", return_value="/usr/bin/npm"), \
                mock.patch.object(tools, "install_playwright") as playwright, \
                mock.patch.object(tools, "install_chromium") as chromium, \
                mock.patch("system.browser.playwright_module", return_value="/m/playwright"):
            self.assertIs(environment.setup(args), ready)
        self.assertEqual(playwright.call_args.args[0], home / "tools")
        self.assertEqual(chromium.call_args.args[:2], ("/usr/bin/node", "/m/playwright"))
        self.assertTrue((home / "tools" / "testing" / ".setup.lock").exists())
        # A failure of the tools module reaches the caller as the runtime's error document code.
        with mock.patch.object(environment, "doctor", return_value=not_ready), \
                mock.patch.object(environment, "node_probe", side_effect=environment.ContractError("node_unavailable", "x")), \
                mock.patch.object(tools, "install_node", side_effect=tools.ToolError("unsupported_platform", "no node")):
            with self.assertRaises(environment.ContractError) as raised:
                environment.setup(args)
        self.assertEqual(raised.exception.code, "unsupported_platform")

    def test_no_other_runtime_module_composes_the_tools_tree(self):
        # The tree's layout is spelled in system/tools.py alone; everything else asks it for paths.
        offenders = []
        for path in sorted((PLUGIN / "runtime").rglob("*.py")):
            if path.name == "tools.py" and path.parent.name == "system":
                continue
            text = path.read_text(encoding="utf-8")
            if re.search(r'/ "tools"|"tools" /|\.install\.lock|\.setup\.lock|/ "browsers"', text):
                offenders.append(str(path.relative_to(PLUGIN)))
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
