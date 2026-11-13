"""Behavioral cache regressions for independent Verification (no timing assertions)."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'runtime'))
from adapters.codex import transport as native


class CapabilityCacheTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.env = mock.patch.dict(os.environ, {
            'HOME': str(self.root), 'CODEX_HOME': str(self.root / 'codex-home'),
            'AGENT_FACTORY_HOME': str(self.root / 'runtime'), 'AF_CODEX_CAPABILITY_CACHE': '1'})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.binary = self.root / 'codex'
        self.binary.write_text('#!' + sys.executable + '\n' + '''
import json, sys
from pathlib import Path
root = Path(__file__).parent
with (root / 'probes').open('a') as stream:
    stream.write('probe\\n')
if (root / 'fail').exists():
    sys.exit(1)
out = Path(sys.argv[-1])
(out / 'v2').mkdir()
for name in ('TurnStartParams', 'ThreadStartParams', 'ThreadResumeParams'):
    (out / 'v2' / (name + '.json')).write_text(json.dumps({'properties': {'serviceTier': {}, 'outputSchema': {}, 'collaborationMode': {}}, 'definitions': {'ModeKind': {'enum': ['plan', 'default']}}}))
(out / 'v2/ModelListResponse.json').write_text(json.dumps({'definitions': {'Model': {'properties': {'serviceTiers': {}}}}}))
(out / 'v2/ThreadGoalSetParams.json').write_text(json.dumps({'definitions': {'ThreadGoalStatus': {'enum': ['active', 'paused', 'complete']}}}))
(out / 'ClientRequest.json').write_text(json.dumps(['thread/goal/set', 'thread/goal/get', 'thread/goal/clear', 'collaborationMode/list']))
''')
        self.binary.chmod(0o700)
        self.cache = self.root / 'runtime/cache/native-capabilities/capabilities.json'

    def probe(self):
        return native.inspect_capabilities(str(self.binary), refresh=True,
                                           runtime_home=self.root / 'runtime')

    def count(self):
        return len((self.root / 'probes').read_text().splitlines())

    def child(self):
        source = 'import sys; sys.path.insert(0, sys.argv[1]); from adapters.codex import transport as native_codex; native_codex.inspect_capabilities(sys.argv[2], refresh=True, runtime_home=sys.argv[3])'
        return subprocess.Popen([sys.executable, '-c', source, str(Path(__file__).resolve().parents[2] / 'runtime'),
                                 str(self.binary), str(self.root / 'runtime')], env=dict(os.environ))

    def test_missing_plan_schema_is_not_advertised_or_cached_as_supported(self):
        self.binary.write_text(self.binary.read_text().replace("collaborationMode", "unsupportedCollaboration"))
        result = self.probe()
        self.assertFalse(result["submit"]["plan"])
        self.assertTrue(result["submit"]["fast"])
        self.assertFalse(self.cache.exists())

    def test_instruction_delivery_requires_config_composition_and_injection(self):
        self.assertFalse(self.probe()["submit"]["instructionDelivery"])
        self.binary.write_text(self.binary.read_text() + '''
for name in ('ThreadStartParams', 'ThreadResumeParams'):
    path = out / 'v2' / (name + '.json')
    value = json.loads(path.read_text())
    value['properties']['developerInstructions'] = {}
    path.write_text(json.dumps(value))
(out / 'v2/ConfigReadParams.json').write_text(json.dumps({'properties': {'cwd': {}}}))
(out / 'v2/ConfigReadResponse.json').write_text(json.dumps({'definitions': {'Config': {'properties': {'developer_instructions': {}}}}}))
path = out / 'ClientRequest.json'
path.write_text(json.dumps(json.loads(path.read_text()) + ['config/read', 'thread/inject_items']))
''')
        self.assertTrue(self.probe()["submit"]["instructionDelivery"])
        self.binary.write_text(self.binary.read_text().replace("'thread/inject_items'", "'unsupported'"))
        self.assertFalse(self.probe()["submit"]["instructionDelivery"])

    def test_pure_query_does_not_create_or_change_runtime_home(self):
        runtime_home = self.root / 'runtime'
        before = runtime_home.exists()
        result = native.inspect_capabilities(str(self.binary), runtime_home=self.root / 'runtime')
        self.assertTrue(result['submit']['fast'])
        self.assertEqual(before, runtime_home.exists())

    def test_calls_and_processes_reuse_success(self):
        first = self.probe()
        self.assertTrue(first['submit']['fast'])
        first['submit']['fast'] = False
        self.assertTrue(self.probe()['submit']['fast'])
        self.assertEqual(self.child().wait(timeout=10), 0)
        self.assertEqual(self.count(), 1)

    def test_concurrent_processes_share_success(self):
        children = [self.child() for _ in range(3)]
        for child in children:
            self.assertEqual(child.wait(timeout=10), 0)
        self.assertEqual(self.count(), 1)

    def test_binary_change_and_symlink_target_invalidate(self):
        self.probe()
        self.binary.write_text(self.binary.read_text() + '\n# changed\n')
        self.probe()
        other = self.root / 'other'
        other.write_bytes(self.binary.read_bytes())
        other.chmod(0o700)
        link = self.root / 'selected'
        link.symlink_to(self.binary)
        self.assertIsNone(native.inspect_capabilities(str(link))['diagnostic'])
        self.assertEqual(self.count(), 2)
        link.unlink()
        link.symlink_to(other)
        native.inspect_capabilities(str(link))
        self.assertEqual(self.count(), 3)

    def test_expiry_future_timestamp_and_codex_home_isolation(self):
        self.probe()
        for created in (0, 10**20):
            value = json.loads(self.cache.read_text())
            value['created'] = created
            self.cache.write_text(json.dumps(value))
            self.probe()
        with mock.patch.dict(os.environ, {'CODEX_HOME': str(self.root / 'different')}):
            self.probe()
        self.assertEqual(self.count(), 4)

    def test_oversized_integer_timestamp_is_reprobed(self):
        expected = self.probe()
        self.assertIsNone(expected['diagnostic'])
        for index, created in enumerate((10**400, -(10**400)), start=2):
            with self.subTest(created=created):
                value = json.loads(self.cache.read_text())
                value['created'] = created
                self.cache.write_text(json.dumps(value))
                self.assertEqual(self.probe(), expected)
                self.assertEqual(self.count(), index)

    def test_failures_and_corruption_are_reprobed(self):
        (self.root / 'fail').touch()
        self.assertIsNotNone(self.probe()['diagnostic'])
        self.assertIsNotNone(self.probe()['diagnostic'])
        self.assertFalse(self.cache.exists())
        (self.root / 'fail').unlink()
        self.probe()
        for bad in ('not json', '[]', '{"version":1}', self.cache.read_text().replace('true', '1')):
            self.cache.write_text(bad)
            self.assertIsNone(self.probe()['diagnostic'])
        self.assertEqual(self.count(), 7)
        inconsistent = json.loads(self.cache.read_text())
        inconsistent['capabilities']['submit']['instructionDelivery'] = True
        inconsistent['capabilities']['send']['instructionDelivery'] = False
        self.cache.write_text(json.dumps(inconsistent))
        self.assertFalse(self.probe()['submit']['instructionDelivery'])
        self.assertEqual(self.count(), 8)

    def test_disabled_and_unwritable_fallback(self):
        with mock.patch.dict(os.environ, {'AF_CODEX_CAPABILITY_CACHE': '0'}):
            self.probe()
            self.probe()
        self.assertFalse(self.cache.exists())
        from storage import paths
        with mock.patch.object(paths, 'mkdir', side_effect=PermissionError('read-only cache')):
            self.probe()
        with mock.patch.object(paths, 'write', side_effect=PermissionError('read-only cache')):
            self.probe()
        self.assertEqual(self.count(), 4)

    def test_unsafe_cache_link_and_missing_executable_fall_back(self):
        outside = self.root / 'outside'
        outside.mkdir()
        cache_root = self.root / 'runtime/cache'
        cache_root.mkdir(parents=True)
        (cache_root / 'native-capabilities').symlink_to(outside)
        self.probe()
        self.assertEqual(list(outside.iterdir()), [])
        self.assertIsNotNone(native.inspect_capabilities(str(self.root / 'missing'))['diagnostic'])
        self.assertEqual(self.count(), 1)


class PrintCapabilityCacheTests(unittest.TestCase):
    def test_print_provider_cache_identity_refresh_corruption_and_failure(self):
        from adapters import claude, antigravity
        from storage import paths
        from tasks.modes import TASK_MODES
        for provider in (claude, antigravity):
            module = provider.capabilities
            name = "claude" if provider is claude else "antigravity"
            with self.subTest(provider=name), tempfile.TemporaryDirectory() as home:
                identity = {"path": name, "configDir": "first"}
                flags = {"model": True, "reasoning": True, "fast": False, "goal": True, "plan": True,
                         "instructionDelivery": True, "images": name == "claude", "worktrees": True,
                         "automaticRequestHash": True, "taskModes": list(TASK_MODES)}
                success = {"diagnostic": None, "backend": name + "-print", "schemaVersion": "0.1.0",
                           "kind": "execution-capabilities", "submit": flags, "send": dict(flags)}
                with mock.patch.object(module, "_identity", return_value=identity), \
                        mock.patch.object(module, "_probe", return_value=success) as probe:
                    first = module.inspect_capabilities(name, runtime_home=home)
                    self.assertEqual(module.inspect_capabilities(name, runtime_home=home), first)
                    self.assertEqual(probe.call_count, 1)
                    module.inspect_capabilities(name, runtime_home=home, refresh=True)
                    self.assertEqual(probe.call_count, 2)
                    identity["configDir"] = "second"
                    module.inspect_capabilities(name, runtime_home=home)
                    self.assertEqual(probe.call_count, 3)
                    cache = Path(home) / "cache/native-capabilities" / (name + ".json")
                    for created in (0, 10**20, 10**400):
                        cached = paths.read(cache)
                        cached["created"] = created
                        paths.write(cache, cached)
                        count = probe.call_count
                        self.assertEqual(module.inspect_capabilities(name, runtime_home=home), success)
                        self.assertEqual(probe.call_count, count + 1)
                    paths.write(cache, [])
                    count = probe.call_count
                    module.inspect_capabilities(name, runtime_home=home)
                    self.assertEqual(probe.call_count, count + 1)
                    for capabilities in (None, [], {}, {**success, "diagnostic": "unavailable"},
                                         {**success, "backend": "wrong-provider"},
                                         {**success, "submit": {**flags, "model": 1}},
                                         {**success, "send": {**flags, "plan": 1}},
                                         # Claude's Fast follows its CLI version; any other print provider has none.
                                         {**success, "submit": {**flags, "fast": 1 if name == "claude" else True},
                                          "send": {**flags, "fast": 1 if name == "claude" else True}},
                                         {**success, "send": {**flags, "plan": False}}):
                        cached = paths.read(cache)
                        cached["capabilities"] = capabilities
                        paths.write(cache, cached)
                        count = probe.call_count
                        self.assertEqual(module.inspect_capabilities(name, runtime_home=home), success)
                        self.assertEqual(probe.call_count, count + 1)
                    # Unsuccessful refresh must not poison the stored successful observation.
                    probe.return_value = {"diagnostic": "unavailable"}
                    module.inspect_capabilities(name, runtime_home=home, refresh=True)
                    count = probe.call_count
                    self.assertEqual(module.inspect_capabilities(name, runtime_home=home), success)
                    self.assertEqual(probe.call_count, count)
                    with mock.patch.object(paths, "write", side_effect=PermissionError("read-only")):
                        self.assertEqual(module.inspect_capabilities(name, runtime_home=home, refresh=True),
                                         {"diagnostic": "unavailable"})
                    probe.return_value = success
                    with mock.patch.object(module, "_identity", side_effect=[dict(identity), {**identity, "size": 999}]), \
                            mock.patch.object(paths, "write") as write:
                        self.assertEqual(module.inspect_capabilities(name, runtime_home=home, refresh=True), success)
                        write.assert_not_called()


if __name__ == '__main__':
    unittest.main()
