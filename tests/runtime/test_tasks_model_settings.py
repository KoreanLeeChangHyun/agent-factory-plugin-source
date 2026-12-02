"""The plugin owns the applied model, provider and execution settings (refactoring unit P11: K13, K22, K24, K30, Q2).

`settings.py import` takes the extension's former values once and without loss, `set` changes them with a revision,
`show` and the catalog snapshot report them with the fallback tables and the switch state, and the send path and the
conductor read the defaults they hold.
"""
import runtime_test_home  # noqa: F401 - imported for its side effect: isolates the runtime home
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from storage.errors import ContractError
from tasks.models import settings
from test_agent_exec import load_module
from test_conductor_queue import QueueTest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "settings.py"
EXTENSION_VALUES = {
    "kind": "extension-settings", "schemaVersion": 1,
    "roleDefaults": {"main": {"model": "gpt-6-astra", "reasoningEffort": "medium"},
                     "work": {"model": "claude-opus-5-5", "reasoningEffort": "high", "fast": False},
                     "verification": {"model": "gpt-6-astra", "reasoningEffort": "ultra-bad"},
                     "fastByRoleModel": {"work": {"claude-opus-5-5": True}}},
    "sessionModels": {"main-one": {"model": "claude-sonnet-5-5", "helpers": {"work": {"model": "gpt-6.1-sol"}}}},
    "workIsolation": True, "sessionWorkIsolation": {"main-two": False},
    "accountUsage": {"claude": {"weeklyUsedPercent": 40, "reportedAt": 1_764_547_200_000}},
    "modelCatalog": {"availability": "provider-catalog-observed", "candidates": [{"id": "gpt-6-astra"}, {"id": "claude-opus-5-5"}]},
    "agentSets": [{"id": "factory-maestro", "name": "Maestro"}],
}


class ModelSettingsTests(unittest.TestCase):
    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.root = Path(self._directory.name).resolve()
        from storage import paths
        binding = paths.resolve(self.root, create=True)
        self.home, self.runtime_root = binding["home"], Path(binding["runtimeRoot"])
        # Account windows are per runtime home, which this process's tests share.
        accounts = Path(self.home) / "cache" / "account-usage.json"
        accounts.unlink(missing_ok=True)
        self.addCleanup(accounts.unlink, missing_ok=True)

    def test_import_takes_the_extension_values_once_without_loss(self):
        result = settings.import_values(self.runtime_root, self.home, EXTENSION_VALUES)
        self.assertEqual(result["status"], "imported")
        self.assertEqual(json.loads(Path(result["path"]).read_text(encoding="utf-8")), EXTENSION_VALUES, "the payload is kept verbatim")
        self.assertEqual(result["unmapped"], ["agentSets"], "named sets stay the extension's input templates (Q2)")
        self.assertEqual([item["field"] for item in result["skipped"]], ["roles.verification"], "an invalid value is listed, not lost")
        self.assertEqual(result["accountsRecorded"], ["claude"])
        stored = settings.load(self.runtime_root)
        self.assertEqual(stored["roles"]["work"], {"model": "claude-opus-5-5", "reasoningEffort": "high", "fast": False})
        self.assertEqual(stored["fastModes"]["byRoleModel"], {"work": {"claude-opus-5-5": True}})
        self.assertEqual(stored["sessions"]["main-one"]["helpers"]["work"], {"model": "gpt-6.1-sol"})
        self.assertEqual(settings.work_isolation(self.runtime_root, "main-one"), True)
        self.assertEqual(settings.work_isolation(self.runtime_root, "main-two"), False, "an agent's own choice wins")
        again = settings.import_values(self.runtime_root, self.home, {**EXTENSION_VALUES, "workIsolation": False})
        self.assertEqual((again["status"], again["revision"]), ("already-imported", stored["revision"]))
        settings.update(self.runtime_root, self.home, {"roles": {"main": {"model": "claude-opus-5-5"}}})
        forced = settings.import_values(self.runtime_root, self.home, EXTENSION_VALUES, force=True)
        self.assertIn("roles.main", forced["applied"], "--force lets the payload replace plugin values")

    def test_an_import_never_overwrites_a_value_the_plugin_holds(self):
        settings.update(self.runtime_root, self.home, {"execution": {"workIsolation": False}})
        result = settings.import_values(self.runtime_root, self.home, EXTENSION_VALUES)
        self.assertNotIn("execution.workIsolation", result["applied"])
        self.assertIs(settings.work_isolation(self.runtime_root, None), False)

    def test_set_validates_merges_removes_and_guards_the_revision(self):
        first = settings.update(self.runtime_root, self.home, {"roles": {"work": {"model": "gpt-6-astra"}},
                                                               "hire": {"work": {"model": "gpt-6-astra", "provider": "codex",
                                                                                 "sandbox": "workspace-write", "approvalPolicy": "bypass"}}})
        self.assertEqual((first["revision"], first["applied"]), (1, ["roles.work", "hire.work"]))
        self.assertEqual(settings.hire_default(self.runtime_root, "work")["model"], "gpt-6-astra")
        with self.assertRaises(ContractError) as stale:
            settings.update(self.runtime_root, self.home, {"roles": {"work": None}}, expected_revision=0)
        self.assertEqual(stale.exception.code, "model_settings_stale")
        removed = settings.update(self.runtime_root, self.home, {"roles": {"work": None}}, expected_revision=1)
        self.assertEqual((removed["revision"], settings.load(self.runtime_root)["roles"]), (2, {}))
        for invalid in ({"roles": {"work": {"model": ""}}}, {"hire": {"work": {"model": "x", "provider": "codex"}}},
                        {"execution": {"workIsolation": "on"}}, {"unknown": {}}, {"sessions": {"bad id!": {"model": "x"}}}):
            with self.subTest(invalid=invalid), self.assertRaises(ContractError) as raised:
                settings.update(self.runtime_root, self.home, invalid)
            self.assertEqual(raised.exception.code, "model_settings_invalid")
        self.assertEqual(settings.load(self.runtime_root)["revision"], 2, "a refused change writes nothing")

    def test_overview_reports_models_tables_usage_and_switch_state(self):
        settings.import_values(self.runtime_root, self.home, EXTENSION_VALUES)
        overview = settings.overview(self.runtime_root, self.home)
        self.assertEqual([(item["id"], item["provider"], item["vendor"]) for item in overview["models"]],
                         [("gpt-6-astra", "codex", "openai"), ("claude-opus-5-5", "claude", "anthropic")])
        self.assertEqual(overview["roleFallback"]["explore"], "workLight")
        self.assertEqual(overview["providerSwitch"]["quotaExhaustedPercent"], 95)
        self.assertEqual(overview["providerSwitch"]["fallbacks"]["main"]["codex"]["model"], "claude-opus-5-5")
        self.assertEqual(overview["accountUsage"]["claude"]["weeklyUsedPercent"], 40)


class SettingsCommandTests(unittest.TestCase):
    """The CLI keeps the JSON contract and rewrites the catalog snapshot after a change."""

    def test_show_set_import_and_the_catalog_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            runtime = load_module()
            runtime.runtime_paths.resolve(root, create=True)

            def run(*argv):
                completed = subprocess.run([sys.executable, str(SCRIPT), *argv, "--project-root", str(root)] if argv[0] == "show"
                                           else [sys.executable, str(SCRIPT), argv[0], "--project-root", str(root), *argv[1:]],
                                           capture_output=True, text=True, check=False)
                return completed.returncode, json.loads(completed.stdout)

            code, changed = run("set", "--json", json.dumps({"execution": {"workIsolation": True}}))
            self.assertEqual((code, changed["kind"], changed["revision"]), (0, "model-settings-update", 1))
            code, imported = run("import", "--json", json.dumps(EXTENSION_VALUES))
            self.assertEqual((code, imported["status"]), (0, "imported"))
            code, shown = run("show")
            self.assertEqual((code, shown["kind"], shown["settings"]["execution"]["workIsolation"]), (0, "model-settings", True))
            code, refused = run("set", "--json", "[]")
            self.assertEqual((code, refused["error"]["code"] if "error" in refused else refused.get("code")), (2, "model_settings_invalid"))
            snapshot = json.loads((Path(runtime.runtime_paths.resolve(root)["runtimeRoot"]) / "screen" / "catalog.json").read_text())
            self.assertEqual(snapshot["settings"]["revision"], 2)
            self.assertEqual(snapshot["providerSwitch"]["quotaExhaustedPercent"], 95)
            self.assertIn("fallbackCandidates", snapshot)


class MainDefaultTests(unittest.TestCase):
    """A Main send that captured no Work isolation takes the project's (K30); a captured toggle is kept."""

    def test_work_isolation_default(self):
        runtime = load_module()
        capability = mock.patch.object(runtime.native_codex, "inspect_capabilities",
                                       return_value={"submit": {"goal": True}, "send": {"goal": True}, "diagnostic": None})
        with tempfile.TemporaryDirectory() as directory, capability:
            binding = runtime.runtime_paths.resolve(directory, create=True)
            settings.update(Path(binding["runtimeRoot"]), binding["home"], {"execution": {"workIsolation": True}})

            def submit(agent, *extra):
                args = runtime.parse_args(["submit", "--project-root", directory, "--agent", agent, "--role", "main",
                                           "--codex", "/bin/true", "--message", "Plan it", *extra])
                with mock.patch.object(runtime, "spawn_worker", return_value=123), mock.patch.object(runtime, "emit") as emit:
                    runtime.submit(args, True)
                return json.loads(Path(emit.call_args.args[0]["statePath"]).read_text())["executionOptions"]

            self.assertIs(submit("main-default")["workIsolation"], True)
            self.assertIs(submit("main-captured", "--work-isolation", "off")["workIsolation"], False)


class HireDefaultTests(QueueTest):
    """A role-pool hire that names no settings uses the project's hiring default (K22)."""

    def test_hire_without_settings_uses_the_default(self):
        with self.store.tx() as c:
            with self.assertRaises(ContractError) as missing:
                self.store.roles.hire(c, self.area, 'work', None, 'Human role selection')
        self.assertEqual(missing.exception.code, 'role_setting_invalid', "without a default the hire is refused as before")
        default = {'model': 'stub', 'provider': 'codex', 'reasoningEffort': 'medium', 'fast': False,
                   'sandbox': 'workspace-write', 'approvalPolicy': 'bypass'}
        settings.update(self.db.parent, None, {'hire': {'work': default}})
        with self.store.tx() as c:
            hired = self.store.roles.hire(c, self.area, 'work', None, 'Human role selection')
        row = self.one('SELECT settings FROM role_member_settings WHERE agent_id=?', hired['agentId'])
        self.assertEqual(json.loads(row['settings']), default)


if __name__ == "__main__":
    unittest.main()
