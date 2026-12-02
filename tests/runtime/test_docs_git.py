"""Git handling of the managed docs/ tree: one owned ignore block, modes and tracked-file reports."""
import subprocess

import pytest

from storage import docs_git
from storage.artifacts import DOMAINS
from storage import lessons


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@t", "HOME": str(cwd), "PATH": "/usr/bin:/bin"})


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    git(root, "init", "-q")
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    return root, runtime


def test_block_keeps_user_lines_and_migrates_legacy_rules():
    text = "custom/\n# Operational lesson bodies and generated record files remain local.\n/lessons-learned/\n"
    updated = docs_git.block(text, docs_git.DOCS_RULES, docs_git.LEGACY)
    assert updated.startswith("custom/\n\n" + docs_git.BEGIN + "\n")
    assert updated.count("/lessons-learned/") == 1 and updated.endswith(docs_git.END + "\n")
    assert docs_git.block(updated, docs_git.DOCS_RULES, docs_git.LEGACY) == updated
    assert docs_git.block(updated, None) == "custom/\n"


def test_apply_prepares_docs_and_switches_modes_without_touching_other_lines(project):
    root, runtime = project
    (root / ".gitignore").write_text("node_modules/\n")
    result = docs_git.apply(root, runtime, "project")
    assert result["mode"] == "project" and result["managed"] and result["repository"]
    assert all((root / "docs/artifact" / domain).is_dir() for domain in DOMAINS)
    assert (root / ".gitignore").read_text() == "node_modules/\n"
    assert docs_git.apply(root, runtime, "local")["managed"]
    assert "/docs/" in (root / ".gitignore").read_text()
    docs_git.apply(root, runtime, "project")
    assert (root / ".gitignore").read_text() == "node_modules/\n"


def test_status_reports_tracked_files_the_block_ignores_and_suggests_separate(project, tmp_path):
    root, runtime = project
    docs = root / "docs"
    evidence = docs / "artifact/evidence"
    evidence.mkdir(parents=True)
    git(docs, "init", "-q")
    bundle = evidence / ("run__" + "1" * 13 + "-00000000-0000-4000-8000-000000000000.zip")
    bundle.write_bytes(b"")
    (evidence / "baseline.png").write_bytes(b"")
    git(docs, "add", "-A")
    git(docs, "commit", "-qm", "initial")
    status = docs_git.status(root, None)
    assert status["mode"] is None and status["suggestedMode"] == "separate" and status["docsRepository"]
    docs_git.apply(root, runtime, "separate")
    assert docs_git.status(root, runtime)["trackedIgnored"] == ["artifact/evidence/" + bundle.name]


def test_lesson_recording_adds_no_shared_file_and_reuses_the_managed_block(project, tmp_path):
    root, runtime = project
    lessons.ensure_ignored(root, docs_git.write_text)
    assert not (root / "docs/.gitignore").exists() and (root / "docs/lessons-learned/.gitignore").is_file()
    other = tmp_path / "other"
    other.mkdir()
    docs_git.apply(other, runtime, "project")
    lessons.ensure_ignored(other, docs_git.write_text)
    assert not (other / "docs/lessons-learned/.gitignore").exists()


def test_project_mode_reports_and_removes_only_the_user_rule_that_ignores_docs(project):
    root, runtime = project
    (root / ".gitignore").write_text("node_modules/\ndocs/\n")
    assert docs_git.status(root, runtime)["conflict"] is None, "no mode recorded yet"
    found = docs_git.apply(root, runtime, "project")["conflict"]
    assert found == {"file": ".gitignore", "line": 2, "pattern": "docs/", "removable": True}
    assert docs_git.apply(root, runtime, "local")["conflict"] is None
    docs_git.apply(root, runtime, "project")
    assert docs_git.unignore(root, runtime)["conflict"] is None
    assert (root / ".gitignore").read_text() == "node_modules/\n"
    with pytest.raises(ValueError):
        docs_git.unignore(root, runtime)


def test_rules_outside_project_ignore_files_are_reported_not_removed(project):
    root, runtime = project
    (root / ".git/info/exclude").write_text("docs/\n")
    found = docs_git.apply(root, runtime, "project")["conflict"]
    assert found["removable"] is False and found["file"].endswith("exclude")
    with pytest.raises(ValueError):
        docs_git.unignore(root, runtime)


def test_init_creates_a_repository_only_where_none_exists(tmp_path):
    # Unit P16 (K27): the extension asks; the plugin runs `git init`.
    root = tmp_path / "plain"
    root.mkdir()
    assert docs_git.status(root, None)["repository"] is False
    created = docs_git.init(root, None)
    assert created["repository"] is True and created["kind"] == "docs-git" and (root / ".git").is_dir()
    head = (root / ".git/HEAD").read_text()
    assert docs_git.init(root, None)["repository"] is True and (root / ".git/HEAD").read_text() == head, "idempotent"


def test_untrack_removes_reported_files_from_the_index_only(project):
    root, runtime = project
    evidence = root / "docs/artifact/evidence"
    evidence.mkdir(parents=True)
    bundle = evidence / ("run__" + "1" * 13 + "-00000000-0000-4000-8000-000000000000.zip")
    bundle.write_bytes(b"zip")
    (root / "docs/kept.md").write_text("kept\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "initial")
    with pytest.raises(ValueError):
        docs_git.untrack(root, runtime)  # No docs mode chosen yet.
    assert docs_git.apply(root, runtime, "project")["trackedIgnored"] == ["artifact/evidence/" + bundle.name]
    result = docs_git.untrack(root, runtime)
    assert result["untracked"] == ["artifact/evidence/" + bundle.name] and result["trackedIgnored"] == []
    assert bundle.read_bytes() == b"zip", "the file stays on disk"
    listed = subprocess.run(["git", "ls-files", "docs"], cwd=root, capture_output=True, text=True, check=True).stdout
    assert listed.split() == ["docs/kept.md"]
    assert docs_git.untrack(root, runtime)["untracked"] == []


def test_untrack_in_a_separate_docs_repository(project):
    root, runtime = project
    docs = root / "docs"
    (docs / "artifact/evidence").mkdir(parents=True)
    git(docs, "init", "-q")
    bundle = docs / "artifact/evidence" / ("run__" + "2" * 13 + "-00000000-0000-4000-8000-000000000000.zip")
    bundle.write_bytes(b"")
    git(docs, "add", "-A")
    git(docs, "commit", "-qm", "initial")
    docs_git.apply(root, runtime, "separate")
    assert docs_git.untrack(root, runtime)["untracked"] == ["artifact/evidence/" + bundle.name]
    assert subprocess.run(["git", "ls-files"], cwd=docs, capture_output=True, text=True, check=True).stdout == ""
