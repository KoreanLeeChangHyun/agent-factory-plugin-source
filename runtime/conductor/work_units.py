"""Work Unit rules and the queue adapter for the existing task-owned Work Unit lifecycle.

The rules (refactoring unit P15, K32 and K33) are the plugin's one place for a Work Unit's branch name, its
check, the merge targets and preview, and the default-branch evidence. `exec.py worktree` reaches them through
the runs host (`runtime.work_units`), because execution may not import conductor; the extension only shows them.

No automatic commit, integration or cleanup. Those effects require an explicit
operator action and exact delegation; failures preserve the state and workspace.
"""
import hashlib
import re
import unicodedata
from pathlib import Path

from execution import worktrees
from storage import files
from storage.errors import ContractError
from tasks import workspaces
from conductor.queue import digest
from conductor.intents import scope_paths
from conductor import runs_host

BRANCH_PROBLEMS = {
    "work_unit_branch": "Enter a valid Work Unit name and Git branch name",
    "work_unit_branch_exists": "That branch already exists in this repository; enter a different name",
}
# The branches the default-branch notice is about (the extension's rule, unchanged).
DEFAULT_BRANCHES = ("main", "master")
# Reflog entries that confirm a finished merge or push; resets and fetches never count.
COMPLETED_OPERATION = re.compile(r"\t(?:merge .*:|update by push(?:\s|$))")


def unit_branch(name):
    """The branch a Work Unit name gets: the NFC name's letters, digits, `_` and `-`, other runs as one `-`."""
    slug = re.sub(r"[^\w-]+", "-", unicodedata.normalize("NFC", name.strip()))
    return slug.strip("-") or "work"


def branch_problem(root, branch):
    """The code of what keeps `branch` from becoming a new Work Unit branch in `root`, or None."""
    if not branch or worktrees.git(root, "check-ref-format", "refs/heads/" + branch, check=False).returncode:
        return "work_unit_branch"
    if worktrees.git(root, "show-ref", "--verify", "--quiet", "refs/heads/" + branch, check=False).returncode == 0:
        return "work_unit_branch_exists"
    return None


def check_branch(root, name, branch):
    problem = "work_unit_branch" if not (name or "").strip() else branch_problem(root, branch)
    if problem:
        raise ContractError(problem, BRANCH_PROBLEMS[problem])


def branch_choice(root, name, branch=None):
    """What creating a Work Unit named `name` in `root` would use, and whether it can (read-only)."""
    name = (name or "").strip()
    branch = branch or (unit_branch(name) if name else "")
    problem = "work_unit_branch" if not name else branch_problem(root, branch)
    return {"schemaVersion": 1, "kind": "work-unit-branch", "repository": str(root), "name": name, "branch": branch,
            "valid": problem is None, **({"error": {"code": problem, "message": BRANCH_PROBLEMS[problem]}} if problem else {})}


def merge_targets(branches, branch, target=None):
    """The branches a Work Unit may merge into: every other branch, the recorded target first."""
    return sorted((item for item in branches if item != branch), key=lambda item: item != target)


def check_target(root, branch, target):
    if target == branch or worktrees.git(root, "show-ref", "--verify", "--quiet", "refs/heads/" + target, check=False).returncode:
        raise ContractError("work_unit_target", "Select an existing target branch other than the Work Unit branch")


def merge_preview(session, target=None):
    """The merge targets and the change summary a merge of the conversation's Work Unit into `target` brings."""
    value = session.get("worktree") or {}
    if not value.get("workUnit") or value.get("cleaned"):
        raise ContractError("work_unit_merge_missing", "This conversation has no Work Unit to merge")
    root = worktrees.repository_root(session)
    branches = worktrees.git(root, "for-each-ref", "--format=%(refname:short)", "refs/heads/").stdout.decode().splitlines()
    target = target or value["targetBranch"]
    check_target(root, value["branch"], target)
    diff = worktrees.git(root, "diff", "--stat", f"refs/heads/{target}...refs/heads/{value['branch']}", "--").stdout.decode("utf-8", "replace").strip()
    return {"schemaVersion": 1, "kind": "work-unit-merge-preview", "agentId": session["agentId"], "repository": str(root),
            "branch": value["branch"], "target": target, "recordedTarget": value["targetBranch"],
            "targets": merge_targets(branches, value["branch"], value["targetBranch"]), "diffStat": diff, "empty": not diff}


def completed_operations(reflog):
    """The reflog lines of confirmed merges and pushes, sorted."""
    return sorted(line for line in reflog.split("\n") if COMPLETED_OPERATION.search(line))


def default_branch_evidence(root):
    """Evidence for the default-branch notice of one checkout (K33), or None without Git evidence.

    `key` names the repository (its common Git directory) and `operations` are the confirmed merges and pushes
    so far; a new operation since the notice was shown means the work there finished.
    """
    def text(*arguments):
        result = worktrees.git(root, *arguments, check=False)
        return result.stdout.decode("utf-8", "replace").strip() if result.returncode == 0 else None
    common = text("rev-parse", "--path-format=absolute", "--git-common-dir")
    branch = text("symbolic-ref", "--short", "HEAD")
    reflog = text("reflog", "show", "--all", "--date=iso-strict", "--format=%gD%x09%gs%x09%H")
    if common is None or branch is None or reflog is None:
        return None
    return {"key": hashlib.sha256(common.encode()).hexdigest(), "branch": branch, "onDefaultBranch": branch in DEFAULT_BRANCHES,
            "operations": completed_operations(reflog)}


class WorkUnits:
    def __init__(self, root, queue_path):
        self.root, self.queue_path = Path(root), Path(queue_path)

    def state_path(self, task_id):
        return self.queue_path.parent / 'worktrees' / ('cq-' + task_id) / 'state.json'

    def prepare(self, request):
        runtime = runs_host.get()
        task = request['task']
        plan = task['spec'].get('workspace')
        if plan is None:
            return None  # Existing sequential shared-checkout submission.
        path = self.state_path(task['id'])
        path.parent.mkdir(parents=True, exist_ok=True)
        with files.file_lock(path.with_suffix('.lock')):
            if path.exists():
                state = files.safe_read_json(path)
                if state['requestHash'] != digest(task):
                    raise ContractError('task_workspace_binding', 'Recovered workspace belongs to a different task spec')
            else:
                normalized = workspaces.plan(self.root, plan, isolation=plan['mode'] == 'code')
                if normalized['mode'] == 'code':
                    roots = [unit['relativePath'] for unit in normalized['repositories']]
                    scopes = scope_paths(task['spec'].get('writeScope', ['.']))
                    if any(not any(root == '.' or scope == root or scope.startswith(root + '/') for root in roots) for scope in scopes):
                        raise ContractError('task_workspace_scope', 'Code write scope must be contained in the selected repositories')
                flow = 'conductor-' + hashlib.sha256(('conductor-queue:' + task['id']).encode()).hexdigest()[:32]
                state = {'schemaVersion': 1, 'kind': 'conductor-queue-workspace', 'loopId': 'cq-' + task['id'], 'projectRoot': str(self.root), 'statePath': str(path),
                         'workAgentId': request['session']['agentId'], 'requestHash': digest(task),
                         'execution': {'workspacePlan': normalized, 'taskMode': 'work',
                             'taskBinding': {'taskId': task['id'], 'workflowId': flow, 'workAgentId': request['session']['agentId']}}}
            save = lambda: files.atomic_write_json(path, state)
            save()
            try:
                workspaces.prepare(runtime, state, path, save)
                value = state.get('taskWorkspaces', {}).get(task['id'])
                if value:
                    value.pop('error', None)
                    save()
            except (ContractError, OSError) as error:
                value = state.get('taskWorkspaces', {}).get(task['id'])
                if value:
                    value['phase'] = 'creation-failed'
                    value['error'] = {'code': getattr(error, 'code', 'workspace_error'), 'message': str(error)}
                    save()
                raise
            return Path(state['execution']['taskWorkspacePath'])

    def snapshot(self, task_id):
        path = self.state_path(task_id)
        if not path.exists():
            return None
        state = files.safe_read_json(path)
        return state.get('taskWorkspaces', {}).get(task_id) or state.get('taskContexts', {}).get(task_id)

    def action(self, task_id, action, *, work=None, receipt=None, authorization=None):
        runtime = runs_host.get()
        if not authorization:
            raise ContractError('authority_missing', 'Exact operator authorization reference required')
        path = self.state_path(task_id)
        with files.file_lock(path.with_suffix('.lock')):
            state = files.safe_read_json(path)
            value = state.get('taskWorkspaces', {}).get(task_id)
            if not value:
                raise ContractError('task_workspace_missing', 'This task has no isolated Work Unit')
            save = lambda: files.atomic_write_json(path, state)
            state['operatorAuthorization'] = {'action': action, 'reference': authorization, 'taskId': task_id}
            save()
            try:
                if action == 'integrate':
                    result = workspaces.integrate(runtime, state, work, receipt, save, cleanup_after=False)
                elif action == 'cleanup':
                    workspaces.cleanup(runtime, state, value, save)
                    result = {'status': 'cleanup-pending' if any(u.get('cleanupPending') for u in value['repositories']) else 'cleaned'}
                else:
                    raise ContractError('command_unknown', 'Select integrate or cleanup')
                return {**result, 'workspace': self.snapshot(task_id)}
            except (ContractError, OSError) as error:
                value['error'] = {'code': getattr(error, 'code', 'workspace_error'), 'message': str(error)}
                save()
                raise
