"""Commit protocol boundaries, including real direct-mode and submodule commits."""
import runtime_test_home  # noqa: F401
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from storage.errors import ContractError
from storage.files import file_lock
from storage import paths as runtime_paths
from tasks import commits
from hooks import orchestrator_guard as guard
import coordination


class MainCommitTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.repository = self.root / "repo"
        self.repository.mkdir()
        (self.repository / ".git").mkdir()
        (self.repository / "a.py").write_text("approved")
        self.work_path = self.root / "work-state.json"
        self.work = {"statePath": str(self.work_path), "agentId": "worker", "runId": "run-work",
                     "role": "work", "status": "completed", "parentAgentId": "main", "taskMode": "work"}
        self.work_path.write_text(json.dumps(self.work))
        self.main = {"role": "main", "agentId": "main", "roleBoundaryPolicy": 1}
        self.proposal = {"repository": str(self.repository), "branch": "feature", "head": "abc",
                         "paths": ["a.py"], "message": "Approved local change",
                         "contentHashes": {"a.py": hashlib.sha256(b"approved").hexdigest()},
                         "diffHash": hashlib.sha256(b"approved diff").hexdigest(),
                         "workStatePath": str(self.work_path),
                         "authority": {"decision": "approved", "source": "Human message", "time": "2026-10-07", "scope": "repo/a.py"}}
        self.calls, self.staged = [], False
        self.receipt = {"outcome": "completed", "changedPaths": ["repo/a.py"]}
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(commits, "validate_receipt", return_value=self.receipt).start()
        mock.patch.object(commits, "git", side_effect=self.git).start()

    def git(self, root, *arguments):
        self.calls.append(arguments)
        if arguments == ("rev-parse", "--show-toplevel"):
            return str(self.repository).encode()
        if arguments == ("rev-parse", "--git-common-dir"):
            return b".git"
        if arguments == ("symbolic-ref", "--short", "HEAD"):
            return b"feature"
        if arguments in (("rev-parse", "HEAD"), ("rev-parse", "--verify", "--quiet", "HEAD")):
            return b"abc"
        if arguments[:2] == ("rev-parse", "--git-path"):
            return (".git/" + arguments[2]).encode()
        if arguments[:2] == ("diff", "--binary"):
            return b"approved diff"
        if arguments[:2] == ("ls-tree", "-r"):
            return b"a.py\0"
        if arguments[:2] == ("diff", "--cached"):
            return b"a.py\0" if self.staged else b""
        if arguments[0] == "add":
            self.staged = True
        return b""

    def test_preflight_does_not_stage_or_commit(self):
        result = commits.execute(self.root, self.main, self.proposal)
        self.assertEqual(result["status"], "ready")
        self.assertFalse(any(call[0] in {"add", "commit"} for call in self.calls))

    def test_apply_uses_exact_add_and_ordinary_commit_with_hooks(self):
        result = commits.execute(self.root, self.main, self.proposal, apply=True)
        self.assertEqual(result["status"], "committed")
        mutations = [call for call in self.calls if call[0] in {"add", "commit"}]
        self.assertEqual(mutations, [("add", "--", "a.py"), ("commit", "-m", "Approved local change")])
        self.assertFalse(any(word in {"push", "reset", "restore", "rebase", "--amend", "--no-verify"}
                             for call in self.calls for word in call))

    def test_stale_branch_index_scope_hash_and_unapproved_proposals_block_before_mutation(self):
        for changed in ({"branch": "main"}, {"head": "stale"}, {"paths": ["other.py"]},
                        {"paths": ["../a.py"]}, {"diffHash": "different"},
                        {"contentHashes": {"a.py": "different"}}, {"authority": {"decision": "proposed"}},
                        {"argv": ["commit", "--amend"]}):
            self.calls.clear()
            with self.assertRaises(ContractError):
                commits.execute(self.root, self.main, {**self.proposal, **changed}, apply=True)
            self.assertFalse(any(call[0] in {"add", "commit"} for call in self.calls))
        self.staged = True
        with mock.patch.object(commits, "git", side_effect=lambda root, *args: b"a.py\0other.py\0" if args[:2] == ("diff", "--cached") else self.git(root, *args)):
            with self.assertRaises(ContractError):
                commits.execute(self.root, self.main, self.proposal, apply=True)

    def test_existing_approved_staged_set_can_be_committed(self):
        self.staged = True
        self.assertEqual(commits.execute(self.root, self.main, self.proposal, apply=True)["status"], "committed")

    def test_new_file_hash_remains_bound_before_and_after_staging(self):
        (self.repository / "new.txt").write_text("new approved content")
        self.receipt["changedPaths"].append("repo/new.txt")
        proposal = {**self.proposal, "paths": ["a.py", "new.txt"], "contentHashes": {
            **self.proposal["contentHashes"], "new.txt": hashlib.sha256(b"new approved content").hexdigest()}}
        def git_with_addition(root, *args):
            if args[:2] == ("diff", "--cached"):
                return b"a.py\0new.txt\0" if self.staged else b""
            if args[:2] == ("diff", "--binary"):
                self.assertEqual(args[-2:], ("--", "a.py"))
            return self.git(root, *args)
        with mock.patch.object(commits, "git", side_effect=git_with_addition):
            self.assertEqual(commits.execute(self.root, self.main, proposal)["status"], "ready")
            self.assertEqual(commits.execute(self.root, self.main, proposal, apply=True)["status"], "committed")

    def test_hook_failure_keeps_staged_progress_without_bypass_or_index_repair(self):
        def rejecting_hook(root, *args):
            if args[0] == "commit":
                raise ContractError("commit_git_failed", "hook failed")
            return self.git(root, *args)
        with mock.patch.object(commits, "git", side_effect=rejecting_hook):
            with self.assertRaises(ContractError):
                commits.execute(self.root, self.main, self.proposal, apply=True)
        self.assertTrue(self.staged)
        self.assertFalse(any(call[0] in {"reset", "restore"} for call in self.calls))

    def test_other_roles_and_read_only_parent_cannot_commit(self):
        for state in ({**self.main, "role": "work"}, {**self.main, "role": "verification"},
                      {**self.main, "roleBoundaryPolicy": None},
                      {**self.main, "executionPolicy": {"sandboxPolicy": {"type": "read-only"}}}):
            with self.assertRaises(ContractError):
                commits.execute(self.root, state, self.proposal, apply=True)

    def test_shared_integration_lock_serializes_index_mutation(self):
        with file_lock(self.repository / '.git/.agent-factory-integration.lock'):
            with self.assertRaises(ContractError) as error:
                commits.execute(self.root, self.main, self.proposal, apply=True)
            self.assertEqual(error.exception.code, 'lock_busy')
        self.assertFalse(any(call[0] in {'add', 'commit'} for call in self.calls))

    def test_incomplete_wrong_owner_and_verification_route_require_own_completion(self):
        for update in ({"status": "running"}, {"parentAgentId": "other"}, {"taskMode": "work-verification"},
                       {"taskWorkspace": {"mode": "code"}}):
            self.work_path.write_text(json.dumps({**self.work, **update}))
            with self.assertRaises(ContractError):
                commits.execute(self.root, self.main, self.proposal, apply=True)

    def test_verified_route_accepts_only_receipt_for_exact_work_run(self):
        self.work_path.write_text(json.dumps({**self.work, "taskMode": "work-verification"}))
        verification_path = self.root / "verification-state.json"
        verification_path.write_text(json.dumps({"statePath": str(verification_path), "role": "verification",
                                                "status": "completed", "agentId": "verifier", "runId": "verify-one"}))
        proposal = {**self.proposal, "verificationStatePath": str(verification_path)}
        for verified_run in ("run-work", "other-run"):
            with mock.patch.object(commits, "validate_receipt", side_effect=[self.receipt, {
                    "decision": "pass", "verifiedWorkRunId": verified_run}]):
                if verified_run == "run-work":
                    self.assertEqual(commits.execute(self.root, self.main, proposal)["status"], "ready")
                else:
                    with self.assertRaises(ContractError):
                        commits.execute(self.root, self.main, proposal)

    def test_recorded_human_skip_and_scribe_acceptance_use_canonical_loop(self):
        agents_root = self.root / "agents"
        loop_path = agents_root / "worker/loops/loop-one/state.json"
        loop_path.parent.mkdir(parents=True)
        loop = {"statePath": str(loop_path), "loopId": "loop-one", "status": "completed",
                "workAgentId": "worker", "latestWorkRunId": "run-work",
                "humanSkip": {"actor": "human", "authorizationReference": "Human message",
                              "decisionEvidence": "Skip requested", "recordedAt": "2026-10-07"}}
        proposal = {**self.proposal, "loopStatePath": str(loop_path)}
        self.work_path.write_text(json.dumps({**self.work, "taskMode": "work-verification"}))
        with mock.patch.object(commits.runtime_paths, "resolve", return_value={"agentsRoot": str(agents_root)}):
            loop_path.write_text(json.dumps(loop))
            self.assertEqual(commits.execute(self.root, self.main, proposal)["status"], "ready")
            self.work_path.write_text(json.dumps({**self.work, "workProfile": "scribe"}))
            # A Scribe result needs only the commit authority; legacy pending or accepted reviews do not block it.
            self.assertEqual(commits.execute(self.root, self.main, proposal)["status"], "ready")
            for status in ("pending", "accepted"):
                loop["draftReview"] = {"status": status, "workRunId": "run-work"}
                loop_path.write_text(json.dumps(loop))
                self.assertEqual(commits.execute(self.root, self.main, proposal)["status"], "ready")
            for status in ("changes-requested", "discarded"):
                loop["draftReview"] = {"status": status, "workRunId": "run-work",
                                       "authorizationReference": "Human message", "decisionEvidence": "Recorded"}
                loop_path.write_text(json.dumps(loop))
                with self.subTest(status=status), self.assertRaises(ContractError):
                    commits.execute(self.root, self.main, proposal)

    def test_symlink_change_and_existing_history_operation_are_denied(self):
        (self.repository / "a.py").unlink()
        (self.repository / "a.py").symlink_to(self.work_path)
        with self.assertRaises(ContractError):
            commits.execute(self.root, self.main, self.proposal, apply=True)
        (self.repository / "a.py").unlink()
        (self.repository / "a.py").write_text("approved")
        (self.repository / ".git/MERGE_HEAD").write_text("pending")
        with self.assertRaises(ContractError):
            commits.execute(self.root, self.main, self.proposal, apply=True)

    def test_main_guard_allows_managed_commit_but_never_raw_git_mutations(self):
        config = {"pluginRoots": [str(guard.PLUGIN_ROOT)], "writeRoot": str(self.root)}
        self.assertTrue(guard.allowed_command(f"python3 {guard.PLUGIN_ROOT}/scripts/commit.py --input {self.root}/commit.json", config, str(self.root)))
        for command in ("git add a.py", "git commit -m x", "git commit --no-verify -m x", "git commit --amend",
                        "git push", "git push --force", "git reset --hard", "git rebase main", "git branch -D main"):
            self.assertFalse(guard.allowed_command(command, config, str(self.root)), command)


class DirectCommitIntegrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.repository = self.root / "repo"
        self.repository.mkdir()
        self.init_repository(self.repository)
        (self.repository / "a.txt").write_text("before\n")
        self.git(self.repository, "add", "--", "a.txt")
        self.git(self.repository, "commit", "-m", "baseline")
        self.state_path = self.root / "state.json"
        self.main = {"role": "main", "roleBoundaryPolicy": 1, "taskMode": "direct",
                     "agentId": "main", "runId": "direct-run", "statePath": str(self.state_path)}
        self.state_path.write_text(json.dumps(self.main))
        self.evidence_path = self.root / "checks.json"

    def git(self, repository, *arguments):
        return subprocess.check_output(["git", "-C", str(repository), *arguments], stderr=subprocess.PIPE)

    def init_repository(self, repository):
        self.git(repository, "init", "-b", "main")
        self.git(repository, "config", "user.name", "Commit test")
        self.git(repository, "config", "user.email", "commit-test@example.invalid")

    def proposal(self, paths):
        own = {"mainStatePath": str(self.state_path), "agentId": "main", "runId": self.main["runId"],
               "changedPaths": ["repo/" + path for path in paths],
               "checks": [{"command": "git diff --check", "outcome": "passed"}]}
        self.evidence_path.write_text(json.dumps(own))
        head = subprocess.run(["git", "-C", str(self.repository), "rev-parse", "--verify", "--quiet", "HEAD"],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertIn(head.returncode, (0, 1))
        tracked = (set(self.git(self.repository, "ls-tree", "-r", "--name-only", "-z", "HEAD").decode().split("\0"))
                   if head.returncode == 0 else set())
        existing = [path for path in paths if path in tracked]
        diff = self.git(self.repository, "diff", "--binary", "--no-ext-diff", "--no-textconv", "HEAD", "--", *existing) if existing else b""
        hashes = {}
        for value in paths:
            path = self.repository / value
            data = self.git(path, "rev-parse", "HEAD").strip() if path.is_dir() else path.read_bytes() if path.exists() else None
            hashes[value] = hashlib.sha256(data).hexdigest() if data is not None else None
        return {"repository": str(self.repository), "branch": "main",
                "head": head.stdout.decode().strip() or None,
                "paths": paths, "contentHashes": hashes, "diffHash": hashlib.sha256(diff).hexdigest(),
                "message": "Commit direct changes", "directEvidencePath": str(self.evidence_path),
                "authority": {"decision": "approved", "source": "Human commit request",
                              "time": "2026-10-21", "scope": "all selected changes"}}

    def test_cli_initial_commit_preserves_binding_checks_hooks_and_exact_files(self):
        self.repository = self.root / "initial"
        self.repository.mkdir()
        self.init_repository(self.repository)
        (self.repository / "selected.txt").write_text("approved\n")
        (self.repository / "unselected.txt").write_text("local only\n")
        binding = runtime_paths.resolve(self.root, create=True)
        self.state_path = Path(binding["agentsRoot"]) / "main" / "runs" / "initial-run" / "state.json"
        self.state_path.parent.mkdir(parents=True)
        self.main.update({"statePath": str(self.state_path), "runId": "initial-run",
                          "status": "running", "runtimeBinding": binding})
        self.state_path.write_text(json.dumps(self.main))
        self.evidence_path = self.state_path.parent / "checks.json"
        proposal = self.proposal(["selected.txt"])
        own = json.loads(self.evidence_path.read_text())
        own["changedPaths"] = ["initial/selected.txt"]
        self.evidence_path.write_text(json.dumps(own))
        manifest = self.state_path.parent / "commit.json"
        manifest.write_text(json.dumps(proposal))
        script = Path(__file__).resolve().parents[2] / "scripts" / "commit.py"
        environment = {key: value for key, value in os.environ.items()
                       if key != guard.ENV and not key.startswith("GIT_")}

        def cli(*extra, env=None):
            result = subprocess.run([sys.executable, str(script), "--input", str(manifest), *extra],
                                    env=env or environment, capture_output=True, text=True)
            return result.returncode, json.loads(result.stdout)

        self.assertEqual(cli()[0], 2)  # No inferred or fabricated Main binding.
        arguments = ("--main-state", str(self.state_path))
        for change in ({"role": "work"}, {"taskMode": "orchestrate"}, {"status": "completed"},
                       {"cancelRequested": True}, {"runId": "other"}, {"roleBoundaryPolicy": 0}):
            self.state_path.write_text(json.dumps({**self.main, **change}))
            with self.subTest(change=change):
                self.assertEqual(cli(*arguments, "--apply")[0], 2)
        self.state_path.write_text(json.dumps(self.main))
        mismatch = {**environment, guard.ENV: json.dumps({"captureStatePath": str(self.root / "other.json")})}
        self.assertEqual(cli(*arguments, env=mismatch)[0], 2)
        forged = self.root / "forged-state.json"
        forged.write_text(json.dumps({**self.main, "statePath": str(forged)}))
        self.assertEqual(cli("--main-state", str(forged))[0], 2)
        linked = self.state_path.parent / "linked.json"
        linked.symlink_to(self.state_path)
        self.assertEqual(cli("--main-state", str(linked))[0], 2)
        preflight = cli(*arguments)
        self.assertEqual(preflight[1]["status"], "ready", preflight)
        self.assertEqual(self.git(self.repository, "diff", "--cached", "--name-only"), b"")
        hook = self.repository / ".git" / "hooks" / "pre-commit"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o700)
        self.assertEqual(cli(*arguments, "--apply")[0], 2)
        self.assertEqual(self.git(self.repository, "diff", "--cached", "--name-only"), b"selected.txt\n")
        hook.write_text("#!/bin/sh\nexit 0\n")
        self.assertEqual(cli(*arguments, "--apply")[1]["status"], "committed")
        self.assertEqual(self.git(self.repository, "ls-tree", "--name-only", "HEAD"), b"selected.txt\n")
        self.assertEqual(self.git(self.repository, "show", "HEAD:selected.txt"), b"approved\n")
        self.assertEqual(self.git(self.repository, "status", "--porcelain"), b"?? unselected.txt\n")
        self.assertEqual(cli(*arguments, "--apply")[0], 2)  # HEAD is no longer unborn.

    def test_direct_commit_preserves_unselected_files_and_binds_own_checks(self):
        (self.repository / "a.txt").write_text("after\n")
        (self.repository / "new.txt").write_text("new\n")
        (self.repository / "unselected.txt").write_text("keep local\n")
        proposal = self.proposal(["a.txt", "new.txt"])
        before = self.git(self.repository, "rev-parse", "HEAD")
        self.assertEqual(commits.execute(self.root, self.main, proposal)["status"], "ready")
        self.assertEqual(self.git(self.repository, "rev-parse", "HEAD"), before)
        self.assertEqual(self.git(self.repository, "diff", "--cached", "--name-only"), b"")
        result = commits.execute(self.root, self.main, proposal, apply=True)
        self.assertNotEqual(result["commit"], before.decode().strip())
        self.assertEqual(self.git(self.repository, "show", "HEAD:a.txt"), b"after\n")
        self.assertEqual(self.git(self.repository, "show", "HEAD:new.txt"), b"new\n")
        self.assertEqual(self.git(self.repository, "status", "--porcelain"), b"?? unselected.txt\n")

    def test_direct_evidence_cannot_bypass_routes_checks_paths_or_hashes(self):
        (self.repository / "a.txt").write_text("after\n")
        proposal = self.proposal(["a.txt"])
        own = json.loads(self.evidence_path.read_text())
        for change in ({"runId": "other-run"}, {"mainStatePath": "other-state.json"},
                       {"checks": []}, {"checks": [{"command": "failed check", "outcome": "failed"}]},
                       {"changedPaths": ["repo/other.txt"]}):
            self.evidence_path.write_text(json.dumps({**own, **change}))
            with self.subTest(change=change), self.assertRaises(ContractError):
                commits.execute(self.root, self.main, proposal, apply=True)
        self.evidence_path.write_text(json.dumps(own))
        for state, changed in (
            ({**self.main, "taskMode": "orchestrate"}, proposal),
            (self.main, {**proposal, "workStatePath": str(self.state_path)}),
            (self.main, {**proposal, "authority": {"decision": "proposed"}}),
            (self.main, {**proposal, "contentHashes": {"a.txt": "stale"}}),
        ):
            with self.subTest(state=state, changed=changed), self.assertRaises(ContractError):
                commits.execute(self.root, state, changed, apply=True)
        link = self.root / "linked-checks.json"
        link.symlink_to(self.evidence_path)
        with self.assertRaises(ContractError):
            commits.execute(self.root, self.main, {**proposal, "directEvidencePath": str(link)}, apply=True)
        self.assertEqual(self.git(self.repository, "diff", "--cached", "--name-only"), b"")

    def test_file_move_keeps_both_approved_paths(self):
        (self.repository / "a.txt").rename(self.repository / "moved.txt")
        proposal = self.proposal(["a.txt", "moved.txt"])
        self.assertEqual(commits.execute(self.root, self.main, proposal)["status"], "ready")
        # A failed attempt may already have staged the move; its deleted source is no
        # longer in the index, so retry must not try to add that missing path again.
        self.git(self.repository, "add", "--", "a.txt", "moved.txt")
        commits.execute(self.root, self.main, proposal, apply=True)
        self.assertEqual(self.git(self.repository, "show", "HEAD:moved.txt"), b"before\n")
        self.assertEqual(self.git(self.repository, "ls-tree", "--name-only", "HEAD"), b"moved.txt\n")
        self.assertEqual(self.git(self.repository, "status", "--porcelain"), b"")

    def test_submodule_reference_commits_only_clean_approved_head(self):
        source = self.root / "source"
        source.mkdir()
        self.init_repository(source)
        (source / "child.txt").write_text("before\n")
        self.git(source, "add", "--", "child.txt")
        self.git(source, "commit", "-m", "child baseline")
        self.git(self.repository, "-c", "protocol.file.allow=always", "submodule", "add", str(source), "child")
        self.git(self.repository, "commit", "-m", "track child")
        child = self.repository / "child"
        self.git(child, "config", "user.name", "Commit test")
        self.git(child, "config", "user.email", "commit-test@example.invalid")
        (child / "child.txt").write_text("after\n")
        self.git(child, "add", "--", "child.txt")
        self.git(child, "commit", "-m", "child change")
        proposal = self.proposal(["child"])
        self.assertEqual(commits.execute(self.root, self.main, proposal)["status"], "ready")
        with self.assertRaises(ContractError):
            commits.execute(self.root, self.main, {**proposal, "contentHashes": {"child": "stale"}}, apply=True)
        (child / "dirty.txt").write_text("uncommitted\n")
        with self.assertRaises(ContractError):
            commits.execute(self.root, self.main, proposal, apply=True)
        (child / "dirty.txt").unlink()
        commits.execute(self.root, self.main, proposal, apply=True)
        entry = self.git(self.repository, "ls-tree", "HEAD", "--", "child").decode()
        self.assertIn("160000 commit " + self.git(child, "rev-parse", "HEAD").decode().strip(), entry)
        self.assertEqual(self.git(self.repository, "status", "--porcelain"), b"")


class CoordinationRecordTests(unittest.TestCase):
    def test_only_main_appends_sourced_records_to_the_bound_execution_section(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run = root / "runtime/main/run"
            run.mkdir(parents=True)
            path = "docs/progress/contract-one/contract-v1.md"
            target = root / path
            target.parent.mkdir(parents=True)
            original = b"Accepted contract\n<!-- contract-execution-record -->\n## Execution\n"
            target.write_bytes(original)
            state = {"role": "main", "roleBoundaryPolicy": 1, "agentId": "main", "runId": "run-one",
                     "statePath": str(run / "state.json"), "taskAnnouncementContract": 1,
                     "runtimeBinding": {"runtimeRoot": str(root / "runtime")}}
            (run / "state.json").write_text(json.dumps(state))
            document = {"id": "flow", "title": "Contract", "contract": {
                "id": "contract-one", "version": 1, "progress": {"path": path, "owner": "main"},
                "fileOperations": [{"taskIds": ["one"], "operation": "modify", "path": path}]},
                "tasks": [{"id": "one", "title": "Task", "description": "Bound task",
                           "completionCriteria": "Own result", "requiredFileOperations": []}]}
            announcement = run / "task-announcements/flow/announcement.json"
            announcement.parent.mkdir(parents=True)
            announcement.write_text(json.dumps({"schemaVersion": 1, "kind": "task-announcement", "parentAgentId": "main",
                                               "parentRunId": "run-one", "runtimeBinding": state["runtimeBinding"], "taskList": document}))
            value = {"announcementPath": str(announcement), "record": {"kind": "waiting", "source": "run-worker",
                     "time": "2026-10-07", "scope": "one", "note": "Worker is running"}}
            result = coordination.append_record(root, state, value)
            self.assertEqual(result["path"], path)
            appended = target.read_bytes()
            self.assertTrue(appended.startswith(original))
            for changed_state, changed_value in (
                ({**state, "role": "work"}, value), ({**state, "role": "verification"}, value),
                (state, {**value, "record": {**value["record"], "status": "completed"}}),
                (state, {**value, "record": {**value["record"], "kind": "pass"}}),
            ):
                with self.assertRaises(ContractError):
                    coordination.append_record(root, changed_state, changed_value)
                self.assertEqual(target.read_bytes(), appended)
            target.unlink()
            target.symlink_to(run / "state.json")
            with self.assertRaises(ContractError):
                coordination.append_record(root, state, value)


if __name__ == "__main__":
    unittest.main()
