"""Performer handoff: resolver settings and escalation to a resolver session.

A mixin of `conductor.performers.Performers` (refactoring unit P4).
"""
from __future__ import annotations

import json
from contracts import status as run_status
from storage.errors import ContractError
from conductor.performers.common import _digest, _text, _source


class Handoff:
    """Resolver settings and escalation handoffs."""

    # -- resolver ------------------------------------------------------------------------------------
    def configure_chat_resolver(self, c, chat_id, settings, source):
        """The chat's own Resolver selection (its settings row). Same validation as an area setting; never widens authority."""
        _source(source)
        if (not isinstance(settings, dict) or not settings.get('model') or settings.get('provider') not in ('codex', 'claude', 'antigravity')
                or set(settings) - {'model', 'provider', 'reasoningEffort', 'fast', 'sandbox', 'approvalPolicy'}):
            raise ContractError('role_setting_invalid', 'Use an explicit Resolver model/provider setting')
        policy = self.store.policy(c, chat_id)
        if settings.get('sandbox') != policy.get('sandbox') or settings.get('approvalPolicy') != policy['approvalPolicy']:
            raise ContractError('role_permission_invalid', 'Resolver permissions must match the captured chat authority')
        old = self.store.row(c, 'SELECT settings FROM chat_resolvers WHERE chat_id=?', chat_id)
        if old and json.loads(old['settings']) == settings:
            return {'configured': True, 'changed': False}
        c.execute('INSERT OR REPLACE INTO chat_resolvers VALUES(?,?,?,?)', (chat_id, json.dumps(settings, sort_keys=True), source, self.store.clock()))
        return {'configured': True, 'changed': True}

    def resolver_settings(self, c, delegation, *, binding=None):
        """Explicitly selected resolver settings only: the delegation's domain setting, then the chat policy."""
        if binding and binding['handoff_id']:
            handoff = self.store.row(c, 'SELECT settings FROM resolver_handoffs WHERE id=?', binding['handoff_id'])
            if handoff:
                return json.loads(handoff['settings'])
        area = self.store.pool.get_area(c, 'delegation', delegation['id']) or {}
        policy = self.store.policy(c, delegation['chat_id'])
        chat = self.store.row(c, 'SELECT settings FROM chat_resolvers WHERE chat_id=?', delegation['chat_id'])
        row = c.execute("SELECT settings FROM area_role_settings WHERE area_id=? AND role='resolver'", (area['domainId'],)).fetchone() if area.get('domainId') else None
        if row:
            settings = json.loads(row[0])
        else:
            raw = json.loads(chat['settings']) if chat else (policy.get('roleSettings') or {}).get('resolver')
            if not raw or not raw.get('model') or not raw.get('provider'):
                return None
            settings = {**raw, 'sandbox': raw.get('sandbox', policy.get('sandbox')),
                        'approvalPolicy': raw.get('approvalPolicy', policy['approvalPolicy'])}
        if settings.get('sandbox') != policy.get('sandbox') or settings.get('approvalPolicy') != policy['approvalPolicy']:
            return None  # A resolver never widens or changes the captured task authority.
        return settings

    def resolver_state(self, c, area, policy, chat_id=None):
        row = c.execute("SELECT settings, source FROM area_role_settings WHERE area_id=? AND role='resolver'", (area['domainId'],)).fetchone() if area.get('domainId') else None
        if row:
            return {'state': 'configured', 'settings': json.loads(row[0]), 'source': row[1], 'inheritedFrom': area['domainId']}
        chat = self.store.row(c, 'SELECT settings, source FROM chat_resolvers WHERE chat_id=?', chat_id) if chat_id else None
        if chat:
            return {'state': 'configured', 'settings': json.loads(chat['settings']), 'source': chat['source'], 'inheritedFrom': 'chat'}
        raw = ((policy or {}).get('roleSettings') or {}).get('resolver')
        if raw and raw.get('model'):
            return {'state': 'configured', 'settings': raw, 'source': 'chat-policy', 'inheritedFrom': None}
        return {'state': 'selection-required', 'settings': None, 'source': None, 'inheritedFrom': None}

    def escalate(self, c, delegation, reason, actor, source, *, failed_attempt=None):
        """Hand the same task to a resolver session of the same logical performer, keeping scope and authority."""
        from conductor.queue import ident
        _text(reason, 'resolver_reason_required', 'Record why the resolver is engaged', 1000)
        _source(source)
        if actor not in ('human', 'conductor', 'policy'):
            raise ContractError('resolver_actor_invalid', 'Resolver engagement is by the Human, conductor or enabled policy')
        d = self.store.row(c, 'SELECT * FROM delegations WHERE id=?', delegation['id'])
        req = self.store.row(c, 'SELECT * FROM requests WHERE id=?', d['request_id'])
        if req['status'] in run_status.CLOSED | {run_status.CANCELLING} or d['cancel_requested']:
            raise ContractError('resolver_target_closed', 'The request or task is closed or being cancelled')
        attempt = failed_attempt or self.store.row(c, 'SELECT * FROM attempts WHERE id=?', d['attempt_id'])
        escalatable = d['status'] in ('failed', 'awaiting-answer') or attempt['status'] in ('pending', 'failed', 'lost')
        if not escalatable:
            raise ContractError('resolver_attempt_active', 'Wait for or cancel the running attempt before engaging the resolver')
        settings = self.resolver_settings(c, d)
        if not settings:
            raise ContractError('resolver_selection_required', 'Select the resolver provider, model and effort explicitly first')
        now = self.store.clock()
        epoch = self.advance_epoch(c, d)
        aid = ident('att')
        previous = []
        for row in c.execute('SELECT * FROM attempts WHERE delegation_id=? ORDER BY number', (d['id'],)):
            binding = self.binding(c, row['id'])
            previous.append({'attemptId': row['id'], 'number': row['number'], 'status': row['status'],
                             'error': json.loads(row['error'] or 'null'), 'progress': json.loads(row['progress'] or 'null'),
                             'external': json.loads(row['external'] or 'null'),
                             'tier': binding['tier'] if binding else 'expert',
                             'manifestId': binding['manifest_id'] if binding else None,
                             'snapshotId': binding['snapshot_id'] if binding else None})
        spec = json.loads(d['spec'])
        last = self.binding(c, attempt['id'])
        bundle = {'delegationId': d['id'], 'requestId': d['request_id'], 'title': d['title'],
                  'taskRevision': self.owner(c, d)['task_revision'], 'ownerEpoch': epoch,
                  'scope': {'goal': spec.get('goal') or d['title'], 'completionCriteria': spec.get('completionCriteria'),
                            'writeScope': spec.get('writeScope', []), 'workProfile': spec.get('workProfile')},
                  'authority': {'sandbox': self.store.policy(c, d['chat_id']).get('sandbox'),
                                'approvalPolicy': self.store.policy(c, d['chat_id'])['approvalPolicy'], 'unchanged': True},
                  'previousAttempts': previous, 'failureEvidence': json.loads(d['error'] or 'null'),
                  'pinnedManifestId': last['manifest_id'] if last else None,
                  'memorySnapshotId': last['snapshot_id'] if last else None,
                  'openQuestions': [self.store.question_view(dict(q)) for q in c.execute(
                      "SELECT * FROM questions WHERE delegation_id=? AND state='pending'", (d['id'],))],
                  'uncertainEffects': [dict(r) for r in c.execute(
                      "SELECT effect_key, target, status FROM effect_ledger WHERE delegation_id=? AND status IN ('intent','outcome-unknown')", (d['id'],))],
                  'reason': reason, 'engagedBy': actor, 'source': source}
        hid = 'resolver-' + aid[4:]
        c.execute('INSERT INTO resolver_handoffs VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                  (hid, d['id'], attempt['id'], aid, reason, actor, source, json.dumps(settings), json.dumps(bundle, ensure_ascii=False),
                   _digest(bundle)[:24], now))
        c.execute('INSERT INTO attempts(id, delegation_id, number, status, backend, created_at, updated_at) VALUES(?,?,?,?,?,?,?)',
                  (aid, d['id'], d['attempt_count'] + 1, 'pending', attempt['backend'], now, now))
        self.bind(c, d, aid, tier='resolver', handoff_id=hid)
        self.store.close_questions(c, d['request_id'], 'handed-to-resolver', delegation_id=d['id'])
        approval = self.store.policy(c, d['chat_id'])['approvalPolicy'] == 'required' and actor != 'human'
        d = self.store.set_delegation(c, d, 'awaiting-approval' if approval else 'dispatched', attempt_id=aid,
                                      attempt_count=d['attempt_count'] + 1, max_attempts=d['attempt_count'] + 1)
        if req['status'] == 'awaiting-synthesis':
            self.store.set_request(c, req, 'delegated')
        self.store.pool.decide(c, d['request_id'], 'resolver', {'delegationId': d['id'], 'handoffId': hid, 'reason': reason,
                                                                'settings': {k: settings.get(k) for k in ('provider', 'model', 'reasoningEffort', 'fast')}},
                               source, 'human' if actor == 'human' else 'captured', 'resolver:' + hid)
        self.store.event(c, d['chat_id'], 'resolver-engaged', {'delegation': self.store.public_delegation(c, d), 'handoffId': hid,
                                                               'reason': reason, 'actor': actor, 'previousAttemptId': attempt['id']})
        self.store.op(c, 'resolver-engaged', delegationId=d['id'], handoffId=hid, actor=actor)
        return {'delegationId': d['id'], 'attemptId': aid, 'handoffId': hid, 'ownerEpoch': epoch,
                'status': d['status'], 'bundleHash': _digest(bundle)[:24]}

    def handoff(self, c, handoff_id):
        row = self.store.row(c, 'SELECT * FROM resolver_handoffs WHERE id=?', handoff_id)
        return {**row, 'settings': json.loads(row['settings']), 'bundle': json.loads(row['bundle'])} if row else None

    def attempt_view(self, c, attempt_id):
        """Execution contract handed to the backend with the attempt context."""
        binding = self.binding(c, attempt_id)
        if not binding:
            return {'tier': 'expert', 'binding': None, 'resolver': None, 'performerContext': None}
        manifest = self.store.row(c, 'SELECT * FROM execution_manifests WHERE id=?', binding['manifest_id']) if binding['manifest_id'] else None
        snapshot = self.restore(c, binding['snapshot_id']) if binding['snapshot_id'] else None
        resolver = self.handoff(c, binding['handoff_id']) if binding['tier'] == 'resolver' and binding['handoff_id'] else None
        return {'tier': binding['tier'],
                'binding': {'ownerEpoch': binding['owner_epoch'], 'taskRevision': binding['task_revision'],
                            'claimToken': binding['claim_token'], 'performerId': binding['performer_id'],
                            'employmentId': binding['employment_id'], 'sessionId': binding['session_id'],
                            'leaseUntil': binding['lease_until']},
                'resolver': {'agentId': binding['session_id'] or 'resolve-cq-' + attempt_id[4:], 'settings': resolver['settings'],
                             'handoffId': resolver['id'], 'bundle': resolver['bundle']} if resolver else None,
                'performerContext': {'manifest': {'id': manifest['id'], 'hash': manifest['hash'], 'skills': json.loads(manifest['skills']),
                                                  'authority': json.loads(manifest['authority'])} if manifest else None,
                                     'memorySnapshot': snapshot}}
