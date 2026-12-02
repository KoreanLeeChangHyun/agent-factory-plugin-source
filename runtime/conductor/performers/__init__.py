"""Domain performers, employment, execution sessions, skills, memory, effects and resolver handoffs.

One logical performer per domain is the stable identity; employment is the Human-agreed contract that binds it to
the domain; sessions and attempts are replaceable execution resources inside it. A session count, a model or an
attempt count is never a performer count. Every write here runs inside the caller's queue transaction, so the task
ledger, these facts and the outbox commit together and a queue ack follows them. Memory search indexes and UI
projections are rebuildable views; they never replace the ledger, recorded decisions or execution facts.

Undecided product policy is a reversible setting with an explicit default that enables nothing new: no automatic
deletion, no cross-domain sharing, no automatic skill publication, no external compensation and no forced
cancellation on replacement or skill revocation. Resolver models are never chosen here.
"""
from __future__ import annotations

import json

# The module's names stay importable here; the code lives in the modules below (refactoring unit P4).
from conductor.performers.common import (
    SCHEMA,
    MEMORY_KINDS,
    SKILL_LAYERS,
    SANDBOX_ORDER,
    LIVE_ATTEMPT,
    POLICY,
    NUMERIC,
    FIXED,
    _digest,
    _ident,
    _text,
    _source,
    terms,
    _within,
)
from conductor.performers.employment import Employment
from conductor.performers.sessions import Sessions
from conductor.performers.memory import Knowledge
from conductor.performers.handoff import Handoff

__all__ = [
    'SCHEMA', 'MEMORY_KINDS', 'SKILL_LAYERS', 'SANDBOX_ORDER', 'LIVE_ATTEMPT', 'POLICY', 'NUMERIC', 'FIXED',
    '_digest', '_ident', '_text', '_source', 'terms', '_within', 'Performers',
]


class Performers(Employment, Sessions, Knowledge, Handoff):
    def __init__(self, store):
        self.store = store

    # -- projections -----------------------------------------------------------------------------------
    def conductor_view(self, c):
        """One logical conductor; its physical instances and their A/B sessions are listed, never counted as conductors."""
        sessions = []
        for row in c.execute('SELECT * FROM conductors ORDER BY created_at, ordinal'):
            state = json.loads(row['handoff'])
            for slot, native in sorted(state.get('sessions', {}).items()):
                sessions.append({'instanceId': row['id'], 'slot': slot, 'sessionRef': native, 'owner': state.get('owner') == slot,
                                 'epoch': state.get('epoch'), 'status': row['status'] if state.get('owner') == slot else 'standby',
                                 'turnId': row['turn_id'] if state.get('owner') == slot else None, 'chatId': row['chat_id']})
        assignments = c.execute('SELECT COUNT(*), MAX(seq) FROM assignment_log').fetchone()
        return {'id': 'logical-conductor', 'instanceCount': c.execute('SELECT COUNT(*) FROM conductors').fetchone()[0],
                'sessions': sessions, 'assignmentCount': assignments[0], 'lastAssignmentSeq': assignments[1]}

    def projection(self, c):
        """Control-center rows: each domain shows exactly one logical performer (or that none is hired)."""
        from conductor.queue import DELEGATION_TERMINAL
        domains = []
        policy_rows = {r['id']: json.loads(r['policy']) for r in c.execute('SELECT id, policy FROM chats')}
        default_policy = next(iter(policy_rows.values()), None)
        for domain in self.domains():
            employment = self.active(c, domain['id'])
            delegations = [dict(r) for r in c.execute(
                "SELECT d.* FROM delegations d JOIN entity_areas a ON a.kind='delegation' AND a.id=d.id"
                " WHERE json_extract(a.area, '$.domainId')=? ORDER BY d.updated_at DESC, d.id", (domain['id'],))]
            current = next((d for d in delegations if d['status'] not in DELEGATION_TERMINAL), None)
            recent = next((d for d in delegations if d['status'] in DELEGATION_TERMINAL), None)
            history = [{'employmentId': r['id'], 'performerId': r['performer_id'], 'performerName': r['name'],
                        'revision': r['revision'], 'status': r['status'], 'decisionRef': r['decision_ref'], 'actor': r['actor'],
                        'createdAt': r['created_at'], 'endedAt': r['ended_at'], 'endReason': r['end_reason']}
                       for r in c.execute('SELECT e.*, p.name FROM employments e JOIN performers p ON p.id=e.performer_id'
                                          ' WHERE e.domain_id=? ORDER BY e.created_at, e.revision', (domain['id'],))]
            sessions = []
            owner = employment['performer_id'] if employment else 'unhired:' + domain['id']
            for row in c.execute("SELECT * FROM exec_sessions WHERE owner_id=? ORDER BY created_at, id", (owner,)):
                task = None
                if row['current_attempt_id']:
                    d = self.store.row(c, 'SELECT d.id, d.title FROM delegations d JOIN attempts a ON a.delegation_id=d.id WHERE a.id=?',
                                       row['current_attempt_id'])
                    task = {'delegationId': d['id'], 'title': d['title'], 'attemptId': row['current_attempt_id']} if d else None
                settings = json.loads(row['settings'] or 'null') or {}
                sessions.append({'id': row['id'], 'tier': row['tier'], 'state': row['state'], 'task': task,
                                 'settings': {k: settings.get(k) for k in ('provider', 'model', 'reasoningEffort', 'fast')},
                                 'updatedAt': row['updated_at']})
            area = {'domainId': domain['id']}
            chat_id = (current or recent or {}).get('chat_id') or next(iter(policy_rows), None)
            policy = policy_rows.get(chat_id) if chat_id else default_policy
            domains.append({'domainId': domain['id'], 'domainName': domain['name'],
                            'employment': {'id': employment['id'], 'revision': employment['revision'], 'status': 'active',
                                           'decisionRef': employment['decision_ref'], 'authority': json.loads(employment['authority']),
                                           'skillScope': json.loads(employment['skill_scope']), 'hiredAt': employment['created_at']} if employment else None,
                            'status': 'hired' if employment else 'unhired',
                            'performer': {'id': employment['performer_id'], 'name': employment['performer_name']} if employment else None,
                            'currentTask': self._task_view(c, current) if current else None,
                            'recentResult': self._task_view(c, recent) if recent else None,
                            'sessions': sessions, 'history': history,
                            'resolver': self.resolver_state(c, area, policy, chat_id)})
        return {'domains': domains, 'conductor': self.conductor_view(c), 'policy': self.settings(c), 'fixedPolicy': FIXED,
                'deadLetters': len(self.dead_letters(c)),
                'skills': [{'id': r['id'], 'skillId': r['skill_id'], 'revision': r['revision'], 'layer': r['layer'],
                            'scopeId': r['scope_id'], 'status': r['status'], 'origin': r['origin']}
                           for r in c.execute('SELECT * FROM skill_revisions ORDER BY skill_id, revision')]}

    def _task_view(self, c, d):
        attempt = self.store.row(c, 'SELECT * FROM attempts WHERE id=?', d['attempt_id'])
        binding = self.binding(c, d['attempt_id'])
        wait = self.store.row(c, 'SELECT reason FROM attempt_waits WHERE attempt_id=?', d['attempt_id'])
        question = c.execute("SELECT 1 FROM questions WHERE delegation_id=? AND state='pending'", (d['id'],)).fetchone()
        spec = json.loads(d['spec'])
        reason = (wait['reason'] if wait else 'question' if question else
                  {'awaiting-approval': 'approval', 'ready': 'dispatch', 'dispatched': 'worker-start',
                   'cancel-requested': 'cancellation', 'awaiting-answer': 'question'}.get(d['status']))
        result = json.loads(d['result'] or 'null')
        return {'delegationId': d['id'], 'requestId': d['request_id'], 'chatId': d['chat_id'], 'title': d['title'],
                'goal': spec.get('goal') or d['title'], 'status': d['status'], 'version': d['version'],
                'stage': attempt['status'] if attempt else None, 'waitReason': reason,
                'attemptId': d['attempt_id'], 'attemptCount': d['attempt_count'], 'tier': binding['tier'] if binding else 'expert',
                'ownerEpoch': self.owner_view(c, d['id'])['owner_epoch'], 'taskRevision': self.owner_view(c, d['id'])['task_revision'],
                'progress': json.loads(attempt['progress'] or 'null') if attempt else None,
                'summary': result.get('summary') if isinstance(result, dict) else None,
                'error': json.loads(d['error'] or 'null'), 'updatedAt': d['updated_at'],
                'resolverHandoffs': [r[0] for r in c.execute('SELECT id FROM resolver_handoffs WHERE delegation_id=? ORDER BY created_at', (d['id'],))]}
