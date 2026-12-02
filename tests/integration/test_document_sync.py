"""Ownership, conflict, interruption and explicit CLI contracts for document sync."""

import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from test_document_export import package

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/sync_documents.py"


def test_status_classifies_changes_and_guarded_recovery_preserves_copies(tmp_path):
    source = package(tmp_path, "skills")
    original = "# Base\n\none\n\ntwo\n\nthree\n"
    (source / "SKILL.md").write_text(original)
    assert run(tmp_path).returncode == 0
    target = tmp_path / ".codex/skills/info-example/SKILL.md"
    target.write_text(original.replace("one", "ONE"))
    (source / "SKILL.md").write_text(original.replace("one", "ONE").replace("three", "THREE"))
    before = manifest(tmp_path).read_bytes()
    report = json.loads(run(tmp_path, "--status", "--host", "codex").stdout)
    row = report['hosts'][0]
    assert row['files'][0]['kind'] == 'already-incorporated'
    assert row['sessionRevision'] is None
    assert manifest(tmp_path).read_bytes() == before
    stale = report['planId']
    target.write_text(original.replace('two', 'TWO'))
    result = run(tmp_path, '--reconcile', '--host', 'codex', '--expect-plan', stale)
    assert result.returncode == 1 and 'Stale' in result.stderr
    assert target.read_text() == original.replace('two', 'TWO')
    report = json.loads(run(tmp_path, '--status', '--host', 'codex').stdout)
    assert report['hosts'][0]['files'][0]['kind'] == 'mergeable'
    saved = target.read_bytes()
    result = run(tmp_path, '--reconcile', '--host', 'codex', '--expect-plan', report['planId'])
    assert result.returncode == 0, result.stderr
    backup = tmp_path / json.loads(result.stdout)['changes'][0]['path']
    assert (backup / 'skills/info-example/SKILL.md').read_bytes() == saved
    assert target.read_bytes() == (source / 'SKILL.md').read_bytes()
    assert json.loads(run(tmp_path, '--status', '--host', 'codex').stdout)['hosts'][0]['state'] == 'current'


@pytest.mark.parametrize(('source_text', 'target_text', 'kind'), [
    ('new', 'base', 'source-update'), ('base', 'local', 'destination-only'),
    ('new', 'new', 'converged'), ('new', 'local', 'conflict'),
])
def test_file_status_does_not_silently_adopt_content(tmp_path, source_text, target_text, kind):
    source = package(tmp_path, 'skills') / 'SKILL.md'
    source.write_text('base')
    assert run(tmp_path, '--host', 'codex').returncode == 0
    target = tmp_path / '.codex/skills/info-example/SKILL.md'
    source.write_text(source_text); target.write_text(target_text)
    report = json.loads(run(tmp_path, '--status', '--host', 'codex').stdout)
    assert report['hosts'][0]['files'][0]['kind'] == kind
    if kind != 'source-update':
        assert run(tmp_path, '--host', 'codex').returncode == 1
        assert target.read_text() == target_text


def test_legacy_baseline_missing_and_unowned_status(tmp_path):
    source = package(tmp_path, 'skills') / 'SKILL.md'
    source.write_text('base')
    assert run(tmp_path, '--host', 'codex').returncode == 0
    shutil.rmtree(tmp_path / '.codex/.document-sync/baselines')
    source.write_text('new')
    target = tmp_path / '.codex/skills/info-example/SKILL.md'
    target.write_text('local')
    row = json.loads(run(tmp_path, '--status', '--host', 'codex').stdout)['hosts'][0]
    assert row['files'][0]['kind'] == 'baseline-unavailable'
    manifest(tmp_path).unlink()
    row = json.loads(run(tmp_path, '--status', '--host', 'codex').stdout)['hosts'][0]
    assert all(item['kind'] == 'unowned' for item in row['files'])


def test_changes_between_hosts_never_report_mixed_success(tmp_path, monkeypatch):
    from documents import sync  # The CLI's logic (unit P3); patches must reach it.
    source = package(tmp_path, 'skills') / 'SKILL.md'
    source.write_text('version one')
    sync.sync(tmp_path, hosts=('codex', 'claude'))
    source.write_text('version two')
    original = sync.sync_host
    def interleaved(root, host, **options):
        result = original(root, host, **options)
        if host == 'codex' and not options.get('dry_run'):
            source.write_text('version three')
        return result
    monkeypatch.setattr(sync, 'sync_host', interleaved)
    with pytest.raises(ValueError, match='Source changed'):
        sync.sync(tmp_path, hosts=('codex', 'claude'))
    assert (tmp_path / '.codex/skills/info-example/SKILL.md').read_text() == 'version two'
    assert (tmp_path / '.claude/skills/info-example/SKILL.md').read_text() == 'version two'
    assert sync.status(tmp_path, hosts=('codex', 'claude'))['hosts'][1]['state'] == 'recovery-required'
    batch_path = tmp_path / '.claude/.document-sync/batch.json'
    partial = batch_path.read_bytes()
    monkeypatch.setattr(sync, 'sync_host', original)
    changes = sync.sync(tmp_path, hosts=('codex', 'claude'), reconcile=True)
    backup = next(tmp_path / change['path'] for change in changes if change['action'] == 'backup')
    assert (backup / 'batch.json').read_bytes() == partial
    assert all(row['state'] == 'current' for row in sync.status(tmp_path, hosts=('codex', 'claude'))['hosts'])


@pytest.mark.parametrize('timing', ['before-output', 'after-output'])
def test_destination_change_keeps_journal_and_reports_incomplete(tmp_path, monkeypatch, timing):
    from documents import sync  # The CLI's logic (unit P3); patches must reach it.
    source = package(tmp_path, 'skills') / 'SKILL.md'
    sync.sync(tmp_path, hosts=('codex',))
    source.write_text('new')
    target = tmp_path / '.codex/skills/info-example/SKILL.md'
    original = sync.atomic_write
    def interleaved(path, content):
        original(path, content)
        if (timing == 'before-output' and path.name == 'pending.json') or (timing == 'after-output' and path == target):
            target.write_text('concurrent edit')
    monkeypatch.setattr(sync, 'atomic_write', interleaved)
    with pytest.raises(ValueError, match='Destination changed'):
        sync.sync(tmp_path, hosts=('codex',))
    assert target.read_text() == 'concurrent edit'
    assert manifest(tmp_path).with_name('pending.json').exists()


def test_status_bridge_reads_existing_hosts_only(tmp_path):
    from execution.experience import operate
    from storage.errors import ContractError
    package(tmp_path, 'skills')
    assert operate(tmp_path, 'sync-status', {})['hosts'] == []
    assert not (tmp_path / '.codex').exists()
    assert run(tmp_path, '--host', 'codex').returncode == 0
    data = operate(tmp_path, 'sync-status', {})
    assert [(row['host'], row['state']) for row in data['hosts']] == [('codex', 'current')]
    (tmp_path / '.claude').mkdir()
    data = operate(tmp_path, 'sync-status', {})
    assert data['syncHosts'] == ['codex']
    assert data['syncPlanId'] == json.loads(run(tmp_path, '--status', '--host', 'codex').stdout)['planId']
    with pytest.raises(ContractError):
        operate(tmp_path, 'sync-status', {'reconcile': True})


def run(root, *args):
    return subprocess.run([sys.executable, str(SCRIPT), "--project-root", str(root), *args],
                          text=True, capture_output=True)


def manifest(root):
    return root / ".codex/.document-sync/manifest.json"


def test_managed_updates_and_source_file_deletion(tmp_path):
    source = package(tmp_path, "skills")
    assert run(tmp_path).returncode == 0
    target = tmp_path / ".codex/skills/info-example"
    (source / "SKILL.md").write_text("updated")
    (source / "assets/data.bin").unlink()
    result = run(tmp_path)
    assert result.returncode == 0, result.stderr
    assert (target / "SKILL.md").read_text() == "updated"
    assert not (target / "assets/data.bin").exists()
    assert json.loads(run(tmp_path).stdout)["changes"] == []


@pytest.mark.parametrize("change", ["edit", "addition", "deletion", "shape", "empty_directory"])
@pytest.mark.parametrize("remove_source", [False, True])
def test_independent_changes_block_all_mutations(tmp_path, change, remove_source):
    source = package(tmp_path, "skills")
    assert run(tmp_path).returncode == 0
    target = tmp_path / ".codex/skills/info-example"
    state_before = manifest(tmp_path).read_bytes()
    file = target / "SKILL.md"
    if change == "edit":
        file.write_text("human edit")
    elif change == "addition":
        (target / "local.txt").write_text("human file")
    elif change == "empty_directory":
        (target / "local-dir").mkdir()
    elif change == "deletion":
        file.unlink()
    else:
        file.unlink()
        file.mkdir()
    if remove_source:
        shutil.rmtree(source)
    else:
        (source / "assets/data.bin").write_bytes(b"source update")
    other = tmp_path / "docs/skills/info-other"
    other.mkdir()
    (other / "SKILL.md").write_text("new package")
    result = run(tmp_path)
    assert result.returncode == 1
    assert "Independent destination change" in result.stderr
    assert manifest(tmp_path).read_bytes() == state_before
    assert not (tmp_path / ".codex/skills/info-other").exists()
    assert (target / "assets/data.bin").read_bytes() == bytes(range(256))
    if change == "edit":
        assert file.read_text() == "human edit"
    elif change == "addition":
        assert (target / "local.txt").read_text() == "human file"
    elif change == "empty_directory":
        assert (target / "local-dir").is_dir()
    elif change == "deletion":
        assert not file.exists()
    else:
        assert file.is_dir()


@pytest.mark.parametrize("identical", [False, True])
def test_legacy_collision_is_never_adopted(tmp_path, identical):
    source = package(tmp_path, "skills")
    target = tmp_path / ".codex/skills/info-example"
    shutil.copytree(source, target)
    if not identical:
        (target / "SKILL.md").write_text("legacy")
    before = (target / "SKILL.md").read_bytes()
    assert run(tmp_path).returncode == 1
    assert (target / "SKILL.md").read_bytes() == before
    assert not manifest(tmp_path).exists()


def test_unowned_files_survive_owned_package_removal_and_empty_source(tmp_path):
    source = package(tmp_path, "skills")
    unowned = tmp_path / ".codex/skills/personal"
    unowned.mkdir(parents=True)
    (unowned / "SKILL.md").write_text("personal")
    loose = unowned.parent / "notes.txt"
    loose.write_text("loose")
    assert run(tmp_path).returncode == 0
    shutil.rmtree(source)
    assert run(tmp_path).returncode == 0
    assert not (unowned.parent / "info-example").exists()
    assert (unowned / "SKILL.md").read_text() == "personal"
    assert loose.read_text() == "loose"
    assert json.loads(manifest(tmp_path).read_text())["entries"] == {}


@pytest.mark.parametrize("missing_manifest", [False, True])
def test_missing_source_is_noop_even_with_managed_destination(tmp_path, missing_manifest):
    package(tmp_path, "skills")
    assert run(tmp_path).returncode == 0
    if missing_manifest:
        manifest(tmp_path).unlink()
    shutil.rmtree(tmp_path / "docs/skills")
    assert json.loads(run(tmp_path).stdout) == {"changes": []}
    assert (tmp_path / ".codex/skills/info-example/SKILL.md").is_file()


@pytest.mark.parametrize("empty_source", [False, True])
def test_lost_manifest_never_claims_or_deletes_old_output(tmp_path, empty_source):
    source = package(tmp_path, "skills")
    assert run(tmp_path).returncode == 0
    manifest(tmp_path).unlink()
    if empty_source:
        shutil.rmtree(source)
    result = run(tmp_path)
    assert result.returncode == (0 if empty_source else 1)
    assert (tmp_path / ".codex/skills/info-example/SKILL.md").is_file()


@pytest.mark.parametrize("bad", [
    "{", "[]", '{"version":1,"entries":{},"extra":true}',
    '{"version":true,"entries":{}}', '{"version":1,"entries":{},"entries":{}}',
    *[json.dumps({"version": 1, "entries": {name: "dir"}})
      for name in ("../escape", "/absolute", "a/../../escape", "a//b", "a/./b", "C:/escape", "a\\b")],
    json.dumps({"version": 1, "entries": {"info-example": "dir", "info-example/SKILL.md": "bad-hash"}}),
])
def test_corrupt_manifest_fails_closed(tmp_path, bad):
    source = package(tmp_path, "skills")
    assert run(tmp_path).returncode == 0
    before = (source / "SKILL.md").read_bytes()
    manifest(tmp_path).write_text(bad)
    shutil.rmtree(source)
    result = run(tmp_path)
    assert result.returncode == 1
    assert (tmp_path / ".codex/skills/info-example/SKILL.md").read_bytes() == before
    assert manifest(tmp_path).read_text() == bad


@pytest.mark.parametrize("location", ["manifest", "state", "owned_file", "owned_directory"])
def test_symlink_boundaries_preserve_external_content(tmp_path, location):
    source = package(tmp_path, "skills")
    assert run(tmp_path).returncode == 0
    external = tmp_path / "external"
    external.mkdir()
    (external / "keep").write_text("safe")
    if location == "manifest":
        path = manifest(tmp_path)
    elif location == "state":
        path = manifest(tmp_path).parent
    elif location == "owned_file":
        path = tmp_path / ".codex/skills/info-example/SKILL.md"
    else:
        path = tmp_path / ".codex/skills/info-example/assets"
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink()
    path.symlink_to(external, target_is_directory=True)
    shutil.rmtree(source)
    assert run(tmp_path).returncode == 1
    assert path.is_symlink()
    assert (external / "keep").read_text() == "safe"


@pytest.mark.parametrize("phase", ["journal", "output", "manifest"])
def test_interrupted_mutation_blocks_retry_without_adoption(tmp_path, phase):
    package(tmp_path, "skills")
    code = r"""
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import sync_documents  # noqa: F401  Puts runtime/ on the path.
from documents import sync
original = sync.atomic_write
phase = sys.argv[3]
def interrupted(path, content):
    original(path, content)
    if ((phase == "journal" and path.name == "pending.json")
        or (phase == "output" and path.name == "SKILL.md")
        or (phase == "manifest" and path.name == "manifest.json")):
        os._exit(73)
sync.atomic_write = interrupted
sync.sync(Path(sys.argv[2]))
"""
    stopped = subprocess.run([sys.executable, "-c", code, str(SCRIPT.parent), str(tmp_path), phase])
    assert stopped.returncode == 73
    pending = manifest(tmp_path).with_name("pending.json")
    journal = pending.read_bytes()
    output = tmp_path / ".codex/skills/info-example/SKILL.md"
    if output.exists():
        output.write_text("human recovery edit")
    result = run(tmp_path)
    assert result.returncode == 1
    assert "Interrupted document sync" in result.stderr
    assert pending.read_bytes() == journal
    if output.exists():
        assert output.read_text() == "human recovery edit"
    result = run(tmp_path, "--reconcile")
    assert result.returncode == 0, result.stderr
    backup = tmp_path / json.loads(result.stdout)["changes"][0]["path"]
    assert (backup / "pending.json").read_bytes() == journal
    assert output.read_bytes() == (tmp_path / "docs/skills/info-example/SKILL.md").read_bytes()
    assert not pending.exists()
    assert json.loads(run(tmp_path).stdout)["changes"] == []


def test_no_bundled_auto_hooks():
    assert not (ROOT / "hooks/hooks.json").exists()
    for manifest in (ROOT / "distribution/hosts").glob("*/.*-plugin/plugin.json"):
        assert "hooks" not in json.loads(manifest.read_text())
    result = subprocess.run([sys.executable, str(SCRIPT), "--hook"], text=True, capture_output=True)
    assert result.returncode != 0


def test_author_then_explicit_sync_preserves_existing_skill(tmp_path):
    existing = tmp_path / ".codex/skills/personal/SKILL.md"
    existing.parent.mkdir(parents=True)
    existing.write_text("User-owned skill")
    source = package(tmp_path, "skills")
    target = tmp_path / ".codex/skills/info-example/SKILL.md"
    assert not target.exists()
    result = run(tmp_path)
    assert result.returncode == 0, result.stderr
    assert target.read_bytes() == (source / "SKILL.md").read_bytes()
    (source / "SKILL.md").write_text("Revised project document")
    assert target.read_text() != "Revised project document"
    result = run(tmp_path)
    assert result.returncode == 0, result.stderr
    assert target.read_text() == "Revised project document"
    assert existing.read_text() == "User-owned skill"


def test_cli_runs_from_relocated_document_skill(tmp_path):
    installed = tmp_path / "installed plugin"
    shutil.copytree(ROOT / "skills/document", installed / "skills/document",
                    ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(ROOT / "scripts", installed / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
    # An installed plugin ships runtime/ beside scripts/; the CLI's logic lives there (unit P3).
    shutil.copytree(ROOT / "runtime", installed / "runtime", ignore=shutil.ignore_patterns("__pycache__"))
    project = tmp_path / "consumer"
    project.mkdir()
    source = package(project, "skills")
    result = subprocess.run([sys.executable, str(installed / "scripts/sync_documents.py"),
                             "--project-root", str(project)], cwd=tmp_path, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    assert (project / ".codex/skills/info-example/SKILL.md").read_bytes() == (source / "SKILL.md").read_bytes()


@pytest.mark.parametrize("kind", ["source_link", "target_link", "locked", "lock_link"])
def test_unsafe_inputs_preserve_documents(tmp_path, kind):
    source = package(tmp_path, "skills")
    state = tmp_path / ".codex/.document-sync"
    state.mkdir(parents=True)
    if kind == "source_link":
        (source / "link").symlink_to(tmp_path / "missing")
    elif kind == "target_link":
        (tmp_path / ".codex/skills").symlink_to(tmp_path / "missing")
    elif kind == "lock_link":
        (state / "lock").symlink_to(tmp_path / "missing")
    else:
        (state / "lock").mkdir()
    result = run(tmp_path)
    assert result.returncode == 1
    assert not (tmp_path / ".codex/skills").exists()


@pytest.mark.parametrize("stop_method", ["terminate", "kill"])
def test_sync_excludes_live_owner_and_recovers_after_forced_exit(tmp_path, stop_method):
    import time

    source = package(tmp_path, "skills")
    state = tmp_path / ".codex/.document-sync"
    state.mkdir(parents=True)
    ready = tmp_path / "owner-ready"
    code = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from sync_documents import locked
with locked(Path(sys.argv[2])):
    Path(sys.argv[3]).touch()
    time.sleep(60)
"""
    owner = subprocess.Popen([sys.executable, "-c", code, str(SCRIPT.parent),
                              str(state), str(ready)])
    try:
        deadline = time.monotonic() + 5
        while not ready.exists() and owner.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists(), "Lock owner did not start"
        result = run(tmp_path)
        assert result.returncode == 1
        assert "already running" in result.stderr
        assert not (tmp_path / ".codex/skills").exists()
        getattr(owner, stop_method)()
        owner.wait(timeout=5)
        assert (state / "lock").is_file()
        result = run(tmp_path)
        assert result.returncode == 0, result.stderr
        assert (tmp_path / ".codex/skills/info-example/SKILL.md").read_bytes() == (source / "SKILL.md").read_bytes()
        # Normal completion must release the lock as well, without unlinking it.
        assert json.loads(run(tmp_path).stdout) == {"changes": []}
        assert (state / "lock").is_file()
    finally:
        if owner.poll() is None:
            owner.kill()
        owner.wait(timeout=5)


def test_managed_shape_changes_and_preserves_other_codex_content(tmp_path):
    source = package(tmp_path, "skills")
    assert run(tmp_path).returncode == 0
    config = tmp_path / ".codex/config.toml"
    config.write_text("preserve")
    target = tmp_path / ".codex/skills/info-example"
    (source / "assets/data.bin").unlink()
    (source / "assets/data.bin").mkdir()
    (source / "assets/data.bin/nested").write_text("new")
    (source / "assets/empty").rmdir()
    (source / "assets/empty").write_text("now a file")
    assert run(tmp_path).returncode == 0
    assert (target / "assets/data.bin/nested").read_text() == "new"
    assert (target / "assets/empty").read_text() == "now a file"
    assert config.read_text() == "preserve"


def test_sync_projects_only_skills(tmp_path):
    source = package(tmp_path, "skills")
    for kind in ("original", "processed"):
        ignored = package(tmp_path, kind)
        (ignored / "SKILL.md").unlink()
        (ignored / "assets/link").symlink_to(tmp_path / "missing")
    result = run(tmp_path)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / ".codex/skills/info-example/SKILL.md").read_bytes() == (source / "SKILL.md").read_bytes()
    for kind in ("original", "processed"):
        assert not (tmp_path / ".codex" / kind).exists()
        assert (tmp_path / "docs" / kind / "info-example/assets/data.bin").read_bytes() == bytes(range(256))


def test_original_and_processed_only_project_is_noop(tmp_path):
    for kind in ("original", "processed"):
        package(tmp_path, kind)
    result = run(tmp_path)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"changes": []}
    assert not (tmp_path / ".codex").exists()


def test_sync_preserves_unmapped_codex_roots(tmp_path):
    source = package(tmp_path, "skills")
    for kind in ("original", "processed"):
        package(tmp_path, kind)
        target = tmp_path / ".codex" / kind
        target.mkdir(parents=True)
        (target / "existing.txt").write_text("independent")
    assert run(tmp_path).returncode == 0
    (source / "SKILL.md").write_text("updated")
    assert run(tmp_path).returncode == 0
    for kind in ("original", "processed"):
        target = tmp_path / ".codex" / kind
        assert (target / "existing.txt").read_text() == "independent"
        assert not (target / "info-example").exists()


@pytest.mark.parametrize("kind", ["manifest", "lock"])
def test_non_regular_state_is_rejected_without_blocking(tmp_path, kind):
    import os
    if not hasattr(os, "mkfifo"):
        pytest.skip("FIFO fixture requires POSIX")
    package(tmp_path, "skills")
    state = tmp_path / ".codex/.document-sync"
    state.mkdir(parents=True)
    os.mkfifo(state / ("manifest.json" if kind == "manifest" else "lock"))
    result = subprocess.run([sys.executable, str(SCRIPT), "--project-root", str(tmp_path)],
                            text=True, capture_output=True, timeout=5)
    assert result.returncode == 1
    assert not (tmp_path / ".codex/skills").exists()


def test_preflight_collision_does_not_update_other_owned_package(tmp_path):
    source = package(tmp_path, "skills")
    assert run(tmp_path).returncode == 0
    target = tmp_path / ".codex/skills/info-example/SKILL.md"
    before = target.read_bytes()
    (source / "SKILL.md").write_text("pending update")
    second = tmp_path / "docs/skills/other"
    second.mkdir()
    (second / "SKILL.md").write_text("new")
    unowned = tmp_path / ".codex/skills/other"
    shutil.copytree(second, unowned)
    result = run(tmp_path)
    assert result.returncode == 1
    assert "Unowned destination" in result.stderr
    assert target.read_bytes() == before
    assert (unowned / "SKILL.md").read_text() == "new"


@pytest.mark.parametrize("state", ["missing", "corrupt", "managed"])
def test_reconcile_preserves_backup_and_unrelated_packages(tmp_path, state):
    source = package(tmp_path, "skills")
    assert run(tmp_path).returncode == 0
    target = tmp_path / ".codex/skills/info-example"
    (target / "SKILL.md").write_text("local version")
    (target / "local.txt").write_text("destination only")
    (target / "assets/data.bin").unlink()
    personal = tmp_path / ".codex/skills/personal"
    personal.mkdir()
    (personal / "keep").write_text("personal")
    if state == "missing":
        manifest(tmp_path).unlink()
    elif state == "corrupt":
        manifest(tmp_path).write_text("broken JSON")
    assert run(tmp_path).returncode == 1
    result = run(tmp_path, "--reconcile")
    assert result.returncode == 0, result.stderr
    backup = tmp_path / json.loads(result.stdout)["changes"][0]["path"]
    assert (backup / "skills/info-example/SKILL.md").read_text() == "local version"
    assert (backup / "skills/info-example/local.txt").read_text() == "destination only"
    if state == "corrupt":
        assert (backup / "manifest.json").read_text() == "broken JSON"
    assert (target / "SKILL.md").read_bytes() == (source / "SKILL.md").read_bytes()
    assert (target / "assets/data.bin").read_bytes() == (source / "assets/data.bin").read_bytes()
    assert not (target / "local.txt").exists()
    assert (personal / "keep").read_text() == "personal"
    assert json.loads(run(tmp_path).stdout)["changes"] == []


def test_reconcile_identical_legacy_export_creates_ownership(tmp_path):
    source = package(tmp_path, "skills")
    target = tmp_path / ".codex/skills/info-example"
    shutil.copytree(source, target)
    result = run(tmp_path, "--reconcile")
    assert result.returncode == 0, result.stderr
    assert manifest(tmp_path).is_file()
    (source / "SKILL.md").write_text("next update")
    assert run(tmp_path).returncode == 0
    assert (target / "SKILL.md").read_text() == "next update"


def test_reconcile_corrupt_manifest_empty_source_preserves_unknown_output(tmp_path):
    (tmp_path / "docs/skills").mkdir(parents=True)
    manifest(tmp_path).parent.mkdir(parents=True)
    manifest(tmp_path).write_text("broken")
    target = tmp_path / ".codex/skills/unknown"
    target.mkdir(parents=True)
    (target / "keep").write_text("safe")
    result = run(tmp_path, "--reconcile")
    assert result.returncode == 0, result.stderr
    assert json.loads(manifest(tmp_path).read_text())["entries"] == {}
    assert (target / "keep").read_text() == "safe"


def test_reconcile_backup_failure_does_not_replace_documents(tmp_path):
    source = package(tmp_path, "skills")
    target = tmp_path / ".codex/skills/info-example"
    shutil.copytree(source, target)
    (target / "SKILL.md").write_text("keep me")
    state = manifest(tmp_path).parent
    state.mkdir()
    (state / "backups").write_text("blocking file")
    result = run(tmp_path, "--reconcile")
    assert result.returncode != 0
    assert (target / "SKILL.md").read_text() == "keep me"
    assert not manifest(tmp_path).exists()
    assert not (state / "pending.json").exists()


def test_source_change_during_copy_leaves_recoverable_journal(tmp_path):
    source = package(tmp_path, "skills")
    code = r"""
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import sync_documents  # noqa: F401  Puts runtime/ on the path.
from documents import sync
root = Path(sys.argv[2])
original = sync.atomic_write
def mutate_source(path, content):
    original(path, content)
    if path == root / '.codex/skills/info-example/SKILL.md':
        (root / 'docs/skills/info-example/SKILL.md').write_text('new source')
sync.atomic_write = mutate_source
try:
    sync.sync(root)
except ValueError as error:
    print(error)
    sys.exit(1)
"""
    result = subprocess.run([sys.executable, "-c", code, str(SCRIPT.parent), str(tmp_path)],
                            capture_output=True, text=True)
    assert result.returncode == 1
    assert "Source changed" in result.stdout
    assert manifest(tmp_path).with_name("pending.json").exists()
    result = run(tmp_path, "--reconcile")
    assert result.returncode == 0, result.stderr
    assert (tmp_path / ".codex/skills/info-example/SKILL.md").read_bytes() == (source / "SKILL.md").read_bytes()
    assert json.loads(run(tmp_path).stdout)["changes"] == []


def test_linked_references_and_assets_sync_without_changing_links(tmp_path):
    source = package(tmp_path, 'skills')
    (source / 'references').mkdir()
    entry = '# Entry\n\n- [Detail](references/detail.md)\n'
    detail = '# Detail\n\n- [Data](../assets/data.bin)\n'
    (source / 'SKILL.md').write_text(entry)
    (source / 'references/detail.md').write_text(detail)
    result = run(tmp_path)
    assert result.returncode == 0, result.stderr
    target = tmp_path / '.codex/skills/info-example'
    assert (target / 'SKILL.md').read_text() == entry
    assert (target / 'references/detail.md').read_text() == detail
    assert (target / 'assets/data.bin').read_bytes() == (source / 'assets/data.bin').read_bytes()
    (source / 'references/detail.md').write_text(detail + '- Updated detail\n')
    assert run(tmp_path).returncode == 0
    assert (target / 'references/detail.md').read_bytes() == (source / 'references/detail.md').read_bytes()
    assert json.loads(run(tmp_path).stdout)['changes'] == []


def test_every_host_receives_the_same_output_and_a_conflict_blocks_all_hosts(tmp_path):
    source = package(tmp_path, "skills")
    assert run(tmp_path).returncode == 0
    for host in (".codex", ".claude", ".agents"):
        assert (tmp_path / host / "skills/info-example/SKILL.md").read_bytes() == (source / "SKILL.md").read_bytes()
        assert (tmp_path / host / ".document-sync/manifest.json").is_file()
    clean = run(tmp_path, "--check")
    assert clean.returncode == 0 and json.loads(clean.stdout) == {
        "hosts": ["codex", "claude", "antigravity"], "outdated": [], "errors": []}
    # An independent edit under .claude blocks every host, so the three copies never diverge.
    (tmp_path / ".claude/skills/info-example/SKILL.md").write_text("edited")
    (source / "SKILL.md").write_text("# 변경\n", encoding="utf-8")
    checked = run(tmp_path, "--check")
    assert checked.returncode == 1
    report = json.loads(checked.stdout)
    assert report["outdated"] == ["codex", "antigravity"] and report["errors"][0].startswith("claude:")
    result = run(tmp_path)
    assert result.returncode == 1 and "claude:" in result.stderr and "No host changed" in result.stderr
    for host in (".codex", ".agents"):
        assert (tmp_path / host / "skills/info-example/SKILL.md").read_bytes() != (source / "SKILL.md").read_bytes()
    assert (tmp_path / ".claude/skills/info-example/SKILL.md").read_text() == "edited"
    # Reconcile uses docs/skills as authoritative and brings all three back together.
    assert run(tmp_path, "--reconcile").returncode == 0
    for host in (".codex", ".claude", ".agents"):
        assert (tmp_path / host / "skills/info-example/SKILL.md").read_text(encoding="utf-8") == "# 변경\n"
    assert json.loads(run(tmp_path, "--check").stdout)["outdated"] == []
    selected = subprocess.run([sys.executable, str(SCRIPT), "--project-root", str(tmp_path), "--host", "antigravity",
                               "--check"], text=True, capture_output=True)
    assert selected.returncode == 0
    assert json.loads(selected.stdout) == {"hosts": ["antigravity"], "outdated": [], "errors": []}


def test_selected_host_does_not_create_unselected_host_paths(tmp_path):
    source = package(tmp_path, "skills")
    result = run(tmp_path, "--host", "antigravity")
    assert result.returncode == 0, result.stderr
    assert (tmp_path / ".agents/skills/info-example/SKILL.md").read_bytes() == (source / "SKILL.md").read_bytes()
    assert not (tmp_path / ".codex").exists()
    assert not (tmp_path / ".claude").exists()


def test_status_reports_when_each_host_copy_was_last_synced(tmp_path):
    # Unit P16 (K29): the plugin reports the sync time; the extension no longer reads the files' clocks.
    import os
    from datetime import datetime, timezone
    package(tmp_path, "skills")
    (tmp_path / ".codex").mkdir()
    before = json.loads(run(tmp_path, "--status", "--host", "codex").stdout)["hosts"][0]
    assert "lastSyncedAt" not in before, "a copy never synced has no time"
    assert run(tmp_path, "--host", "codex").returncode == 0
    os.utime(manifest(tmp_path), ns=(1_700_000_000_123_456_789, 1_700_000_000_123_456_789))
    batch = manifest(tmp_path).with_name("batch.json")
    if batch.exists():
        os.utime(batch, ns=(1_600_000_000_000_000_000, 1_600_000_000_000_000_000))
    row = json.loads(run(tmp_path, "--status", "--host", "codex").stdout)["hosts"][0]
    assert row["lastSyncedAt"] == "2023-11-14T22:13:20.123Z", "the newer of manifest and batch, in ISO milliseconds"
    assert datetime.fromisoformat(row["lastSyncedAt"].replace("Z", "+00:00")) == \
        datetime.fromtimestamp(1_700_000_000.123, timezone.utc)
