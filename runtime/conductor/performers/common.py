"""Performer ledger schema, undecided-policy defaults and shared helpers.

Shared by the parts of `conductor.performers.Performers` (refactoring unit P4).
"""
from __future__ import annotations

import re
from storage.errors import ContractError


SCHEMA = '''
CREATE TABLE IF NOT EXISTS performers(id TEXT PRIMARY KEY, domain_id TEXT NOT NULL, name TEXT NOT NULL,
 created_at REAL NOT NULL, created_by TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS employments(id TEXT PRIMARY KEY, performer_id TEXT NOT NULL, domain_id TEXT NOT NULL,
 revision INTEGER NOT NULL, status TEXT NOT NULL, authority TEXT NOT NULL, skill_scope TEXT NOT NULL,
 decision_ref TEXT NOT NULL, actor TEXT NOT NULL, supersedes TEXT, created_at REAL NOT NULL, ended_at REAL,
 end_reason TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS employments_one_active ON employments(domain_id) WHERE status='active';
CREATE TABLE IF NOT EXISTS exec_sessions(id TEXT PRIMARY KEY, owner_kind TEXT NOT NULL, owner_id TEXT NOT NULL,
 domain_id TEXT, tier TEXT NOT NULL, settings TEXT, state TEXT NOT NULL, current_attempt_id TEXT,
 created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS task_owners(delegation_id TEXT PRIMARY KEY, task_revision INTEGER NOT NULL,
 owner_epoch INTEGER NOT NULL, spec_hash TEXT NOT NULL, result_attempt_id TEXT);
CREATE TABLE IF NOT EXISTS assignment_log(seq INTEGER PRIMARY KEY AUTOINCREMENT, delegation_id TEXT UNIQUE NOT NULL,
 request_id TEXT NOT NULL, assignment_key TEXT, domain_id TEXT, conductor_id TEXT NOT NULL, slot TEXT,
 epoch INTEGER, turn_id TEXT, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS attempt_bindings(attempt_id TEXT PRIMARY KEY, delegation_id TEXT NOT NULL,
 task_revision INTEGER NOT NULL, owner_epoch INTEGER NOT NULL, tier TEXT NOT NULL, performer_id TEXT,
 employment_id TEXT, session_id TEXT, manifest_id TEXT, snapshot_id TEXT, claim_token TEXT, lease_until REAL,
 heartbeat_at REAL, not_before REAL, handoff_id TEXT, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS skill_revisions(id TEXT PRIMARY KEY, skill_id TEXT NOT NULL, revision INTEGER NOT NULL,
 layer TEXT NOT NULL, scope_id TEXT, source_ref TEXT NOT NULL, content_hash TEXT NOT NULL, status TEXT NOT NULL,
 origin TEXT, actor TEXT NOT NULL, approval_ref TEXT, revoked_reason TEXT, created_at REAL NOT NULL,
 updated_at REAL NOT NULL, UNIQUE(skill_id, revision));
CREATE TABLE IF NOT EXISTS execution_manifests(id TEXT PRIMARY KEY, attempt_id TEXT UNIQUE NOT NULL,
 skills TEXT NOT NULL, authority TEXT NOT NULL, hash TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS memory_entries(id TEXT PRIMARY KEY, kind TEXT NOT NULL, scope_kind TEXT NOT NULL,
 scope_id TEXT NOT NULL, domain_id TEXT, text TEXT NOT NULL, source_ref TEXT NOT NULL, observed_at REAL NOT NULL,
 writer TEXT NOT NULL, confidence REAL, supersedes TEXT, contradiction TEXT NOT NULL, retention TEXT NOT NULL,
 status TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS memory_index(term TEXT NOT NULL, entry_id TEXT NOT NULL, PRIMARY KEY(term, entry_id));
CREATE TABLE IF NOT EXISTS memory_snapshots(id TEXT PRIMARY KEY, attempt_id TEXT UNIQUE NOT NULL,
 entries TEXT NOT NULL, hash TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS effect_ledger(effect_key TEXT PRIMARY KEY, attempt_id TEXT NOT NULL,
 delegation_id TEXT NOT NULL, owner_epoch INTEGER NOT NULL, target TEXT NOT NULL, idempotency_key TEXT NOT NULL,
 status TEXT NOT NULL, detail TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS dead_letters(id TEXT PRIMARY KEY, kind TEXT NOT NULL, ref TEXT NOT NULL,
 reason TEXT NOT NULL, detail TEXT, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS chat_resolvers(chat_id TEXT PRIMARY KEY, settings TEXT NOT NULL, source TEXT NOT NULL,
 updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS resolver_handoffs(id TEXT PRIMARY KEY, delegation_id TEXT NOT NULL,
 from_attempt_id TEXT NOT NULL, to_attempt_id TEXT NOT NULL, reason TEXT NOT NULL, actor TEXT NOT NULL,
 source TEXT NOT NULL, settings TEXT NOT NULL, bundle TEXT NOT NULL, bundle_hash TEXT NOT NULL,
 created_at REAL NOT NULL);
'''


MEMORY_KINDS = ('working', 'episodic', 'semantic', 'procedural')


SKILL_LAYERS = ('platform', 'domain', 'performer')


SANDBOX_ORDER = ('read-only', 'workspace-write', 'danger-full-access')


LIVE_ATTEMPT = ('starting', 'running')


# Reversible settings for policies the Human has not decided. Each default keeps existing behavior and enables
# nothing destructive; `choices` lists every value the runtime implements.
POLICY = {
    'requireEmployment': {'default': False, 'choices': (False, True)},
    'replacement': {'default': 'keep-running', 'choices': ('keep-running', 'cancel-in-flight')},
    'skillRevocation': {'default': 'block-new-attempts', 'choices': ('block-new-attempts', 'cancel-active')},
    'memorySharing': {'default': 'domain-isolated', 'choices': ('domain-isolated', 'shared-semantic')},
    'memoryRetention': {'default': 'keep', 'choices': ('keep', 'expire-working')},
    'resolverAuto': {'default': 'off', 'choices': ('off', 'after-retries-exhausted', 'conductor-may-engage')},
}


NUMERIC = {'leaseSeconds': 900, 'retryBackoffSeconds': 0, 'retryBackoffMaxSeconds': 300}


# Decisions with no runtime switch: only the safe behavior exists until the Human decides otherwise.
FIXED = {'skillPublication': 'human-approval-only', 'externalCompensation': 'not-automatic',
         'unknownEffectOutcome': 'report-never-rerun', 'memoryDeletion': 'not-automatic',
         'resolverModel': 'explicit-selection-only'}


def _digest(value):
    from conductor.queue import digest
    return digest(value)


def _ident(prefix):
    from conductor.queue import ident
    return ident(prefix)


def _text(value, code, message, limit=4000):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ContractError(code, message)
    return value


def _source(value):
    return _text(value, 'source_required', 'Record the evidence for this change (a control command, run or decision)', 500)


def terms(text):
    return sorted({t for t in re.findall(r'\w+', text.casefold()) if len(t) >= 2})


def _within(path, root):
    path, root = path.strip('/'), root.strip('/')
    return root in ('', '.') or path == root or path.startswith(root + '/')
