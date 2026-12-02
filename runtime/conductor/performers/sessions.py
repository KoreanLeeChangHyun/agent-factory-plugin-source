"""Performer sessions: task ownership, serialized assignment, attempts, leases and external effects.

A mixin of `conductor.performers.Performers` (refactoring unit P4).
"""
from __future__ import annotations

import json
from contracts import status as run_status
from storage.errors import ContractError
from conductor.performers.common import SANDBOX_ORDER, LIVE_ATTEMPT, _digest, _ident, _text, _within


class Sessions:
    """Task ownership, attempt binding and leases, dead letters and the external effect ledger."""

    # -- task ownership and serialized assignment --------------------------------------------
    def register_task(self, c, delegation, token, assignment_key=None):
        """Assignment commits are serialized by the queue transaction and logged with the deciding session."""
        from conductor.queue import DELEGATION_TERMINAL
        if assignment_key is not None:
            _text(assignment_key, 'assignment_invalid', 'assignmentKey is a nonempty string', 200)
            clash = c.execute('SELECT a.delegation_id FROM assignment_log a JOIN delegations d ON d.id=a.delegation_id'
                              ' WHERE a.request_id=? AND a.assignment_key=? AND d.status NOT IN (?,?,?)',
                              (delegation['request_id'], assignment_key, *DELEGATION_TERMINAL)).fetchone()
            if clash:
                raise ContractError('assignment_conflict', 'This assignment is already owned by open delegation ' + clash[0])
        c.execute('INSERT OR IGNORE INTO task_owners VALUES(?,?,?,?,?)',
                  (delegation['id'], 1, 1, _digest(json.loads(delegation['spec'])), None))
        c.execute('INSERT INTO assignment_log(delegation_id, request_id, assignment_key, domain_id, conductor_id, slot,'
                  ' epoch, turn_id, created_at) VALUES(?,?,?,?,?,?,?,?,?)',
                  (delegation['id'], delegation['request_id'], assignment_key, self.domain_of(c, delegation['id']),
                   delegation['conductor_id'], token.get('slot'), token.get('epoch'), token.get('turnId'), self.store.clock()))
        return c.execute('SELECT seq FROM assignment_log WHERE delegation_id=?', (delegation['id'],)).fetchone()[0]

    def owner(self, c, delegation):
        row = self.store.row(c, 'SELECT * FROM task_owners WHERE delegation_id=?', delegation['id'])
        if row:
            return row
        # Delegations recorded before ownership existed start at revision 1, epoch 1; nothing is rewritten.
        c.execute('INSERT INTO task_owners VALUES(?,?,?,?,?)', (delegation['id'], 1, 1, _digest(json.loads(delegation['spec'])), None))
        return self.store.row(c, 'SELECT * FROM task_owners WHERE delegation_id=?', delegation['id'])

    def owner_view(self, c, delegation_id):
        """Read-only owner lookup for projections; legacy delegations read as revision 1, epoch 1."""
        return self.store.row(c, 'SELECT * FROM task_owners WHERE delegation_id=?', delegation_id) or {
            'task_revision': 1, 'owner_epoch': 1, 'result_attempt_id': None}

    def advance_epoch(self, c, delegation):
        owner = self.owner(c, delegation)
        c.execute('UPDATE task_owners SET owner_epoch=owner_epoch+1 WHERE delegation_id=?', (delegation['id'],))
        return owner['owner_epoch'] + 1

    def binding(self, c, attempt_id):
        return self.store.row(c, 'SELECT * FROM attempt_bindings WHERE attempt_id=?', attempt_id)

    def bind(self, c, delegation, attempt_id, *, tier='expert', not_before=None, handoff_id=None):
        """Bind a new attempt to the task owner epoch, logical performer and employment before it can start."""
        existing = self.binding(c, attempt_id)
        if existing:
            return existing
        owner = self.owner(c, delegation)
        employment = self.active(c, self.domain_of(c, delegation['id']))
        c.execute('INSERT INTO attempt_bindings(attempt_id, delegation_id, task_revision, owner_epoch, tier, performer_id,'
                  ' employment_id, not_before, handoff_id, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
                  (attempt_id, delegation['id'], owner['task_revision'], owner['owner_epoch'], tier,
                   employment['performer_id'] if employment else None, employment['id'] if employment else None,
                   not_before, handoff_id, self.store.clock()))
        return self.binding(c, attempt_id)

    def retry_attempt(self, c, delegation, attempt_number):
        """A retry is a new attempt under a new owner epoch, after the configured backoff."""
        settings = self.settings(c)
        base = settings['retryBackoffSeconds']
        delay = min(base * 2 ** max(0, attempt_number - 2), settings['retryBackoffMaxSeconds']) if base else 0
        self.advance_epoch(c, delegation)
        return self.store.clock() + delay if delay else None

    def admission(self, c, delegation):
        """Ledger reasons an attempt may not start yet; None admits it."""
        binding = self.binding(c, delegation['attempt_id'])
        if binding and binding['not_before'] and self.store.clock() < binding['not_before']:
            return 'backoff'
        domain_id = self.domain_of(c, delegation['id'])
        employment = self.active(c, domain_id)
        if domain_id and not employment and self.settings(c)['requireEmployment']:
            return 'employment-required'
        if employment:
            authority = json.loads(employment['authority'])
            spec = json.loads(delegation['spec'])
            sandbox = spec.get('executionSettings', {}).get('sandbox') or self.store.policy(c, delegation['chat_id']).get('sandbox')
            if ((spec.get('workspace') or {}).get('mode') != 'read-only' and authority.get('sandboxCeiling') and sandbox
                    and SANDBOX_ORDER.index(sandbox) > SANDBOX_ORDER.index(authority['sandboxCeiling'])):
                return 'employment-authority:sandbox'
            ceiling = authority.get('writeScopeCeiling')
            if ceiling is not None and any(not any(_within(path, root) for root in ceiling) for path in spec.get('writeScope') or []):
                return 'employment-authority:write-scope'
        if binding and binding['tier'] == 'resolver' and not self.resolver_settings(c, delegation, binding=binding):
            return 'resolver-selection-required'
        return None

    def claim(self, c, delegation, attempt, worker_id):
        """Atomic start contract: session, pinned skill manifest, memory snapshot, claim token and lease."""
        binding = self.bind(c, delegation, attempt['id'])
        if binding['claim_token']:
            return binding
        now = self.store.clock()
        domain_id = self.domain_of(c, delegation['id'])
        employment = self.active(c, domain_id)
        # The performer is resolved when the attempt starts: a replacement before start takes over new work.
        c.execute('UPDATE attempt_bindings SET performer_id=?, employment_id=? WHERE attempt_id=?',
                  (employment['performer_id'] if employment else None, employment['id'] if employment else None, attempt['id']))
        binding = self.binding(c, attempt['id'])
        owner_id = binding['performer_id'] or ('unhired:' + domain_id if domain_id else 'unbound')
        if binding['tier'] == 'resolver':
            handoff = self.store.row(c, 'SELECT * FROM resolver_handoffs WHERE id=?', binding['handoff_id'])
            session_id = 'resolve-cq-' + attempt['id'][4:]
            settings = json.loads(handoff['settings']) if handoff else None
        else:
            session_id = worker_id or 'inline-' + attempt['id'][4:]
            settings = json.loads(delegation['spec']).get('executionSettings')
        old = self.store.row(c, 'SELECT * FROM exec_sessions WHERE id=?', session_id)
        if old:
            c.execute("UPDATE exec_sessions SET owner_kind='performer', owner_id=?, domain_id=?, state='active',"
                      " current_attempt_id=?, updated_at=? WHERE id=?", (owner_id, domain_id, attempt['id'], now, session_id))
        else:
            c.execute('INSERT INTO exec_sessions VALUES(?,?,?,?,?,?,?,?,?,?)',
                      (session_id, 'performer', owner_id, domain_id, binding['tier'], json.dumps(settings), 'active',
                       attempt['id'], now, now))
        manifest = self.manifest(c, attempt['id'], delegation, binding)
        snapshot = self.snapshot(c, attempt['id'], {'kind': 'session', 'sessionId': session_id,
                                                    'performerId': binding['performer_id'], 'domainId': domain_id})
        token = _ident('claim')
        c.execute('UPDATE attempt_bindings SET session_id=?, manifest_id=?, snapshot_id=?, claim_token=?, lease_until=?,'
                  ' heartbeat_at=? WHERE attempt_id=?', (session_id, manifest['id'], snapshot['id'], token,
                                                       now + self.settings(c)['leaseSeconds'], now, attempt['id']))
        return self.binding(c, attempt['id'])

    def touch(self, c, attempt_id):
        """Any recorded worker event of the live attempt renews its lease."""
        c.execute('UPDATE attempt_bindings SET heartbeat_at=?, lease_until=? WHERE attempt_id=? AND claim_token IS NOT NULL',
                  (self.store.clock(), self.store.clock() + self.settings(c)['leaseSeconds'], attempt_id))

    def heartbeat(self, attempt_id, claim_token=None):
        with self.store.tx() as c:
            binding = self.binding(c, attempt_id)
            attempt = self.store.row(c, 'SELECT status FROM attempts WHERE id=?', attempt_id)
            if not binding or not attempt or attempt['status'] not in LIVE_ATTEMPT:
                return False
            if claim_token is not None and claim_token != binding['claim_token']:
                return False
            self.touch(c, attempt_id)
            return True

    def fence_event(self, c, delegation, attempt, payload):
        """A result is accepted only from the current attempt's live claim and owner epoch."""
        binding = self.binding(c, attempt['id'])
        if not binding:
            return None
        if attempt['status'] == 'lost':
            return 'lease-lost'
        if payload.get('ownerEpoch') is not None and payload['ownerEpoch'] != self.owner_view(c, delegation['id'])['owner_epoch']:
            return 'stale-epoch'
        if payload.get('claimToken') is not None and payload['claimToken'] != binding['claim_token']:
            return 'stale-claim'
        return None

    def settle(self, c, delegation, attempt, kind):
        """Terminal attempt: release its session, record the single result owner, emit memory intents."""
        now = self.store.clock()
        binding = self.binding(c, attempt['id'])
        if binding and binding['session_id']:
            state = 'retired' if binding['tier'] == 'resolver' else 'idle'
            c.execute('UPDATE exec_sessions SET state=?, current_attempt_id=NULL, updated_at=? WHERE id=? AND current_attempt_id=?',
                      (state, now, binding['session_id'], attempt['id']))
            if self.settings(c)['memoryRetention'] == 'expire-working':
                c.execute("UPDATE memory_entries SET status='expired' WHERE kind='working' AND scope_id=? AND status='active'",
                          (binding['session_id'],))
        if kind == 'completed':
            c.execute('UPDATE task_owners SET result_attempt_id=? WHERE delegation_id=? AND result_attempt_id IS NULL',
                      (attempt['id'], delegation['id']))
        if kind in (run_status.COMPLETED, run_status.FAILED):
            current = self.store.row(c, 'SELECT * FROM delegations WHERE id=?', delegation['id'])
            outcome = json.loads((current['result'] if kind == 'completed' else current['error']) or 'null')
            summary = outcome.get('summary') or outcome.get('message') if isinstance(outcome, dict) else None
            text = '%s: %s — %s' % ('Completed' if kind == 'completed' else 'Failed', current['title'],
                                     summary or json.dumps(outcome, ensure_ascii=False, sort_keys=True))
            self.memory_intent(c, current['chat_id'], {
                'kind': 'episodic', 'scopeKind': 'task', 'scopeId': delegation['id'],
                'domainId': self.domain_of(c, delegation['id']), 'text': text[:4000],
                'sourceRef': 'attempt:' + attempt['id'], 'writer': 'runtime', 'confidence': None,
                'retention': 'keep'}, key='episodic:%s:%s' % (attempt['id'], kind))

    def expire_leases(self):
        """Lease expiry fences the silent attempt; its later result is recorded as late and changes nothing."""
        from conductor.queue import ident
        handled = 0
        with self.store.tx() as c:
            now = self.store.clock()
            rows = [dict(r) for r in c.execute(
                'SELECT a.*, b.lease_until FROM attempts a JOIN attempt_bindings b ON b.attempt_id=a.id JOIN delegations d'
                " ON d.attempt_id=a.id WHERE a.status IN ('starting','running') AND d.status NOT IN ('awaiting-answer')"
                ' AND b.lease_until IS NOT NULL AND b.lease_until < ?', (now,))]
            for attempt in rows:
                d = self.store.row(c, 'SELECT * FROM delegations WHERE id=?', attempt['delegation_id'])
                c.execute("UPDATE attempts SET status='lost', ended_at=?, updated_at=? WHERE id=?", (now, now, attempt['id']))
                self.store.pool.release_worker(c, attempt['id'])
                self.settle(c, d, attempt, 'lost')
                error = {'code': 'lease-expired', 'retryable': True, 'message': 'No heartbeat before the lease expired'}
                self.store.event(c, d['chat_id'], 'attempt-lease-expired', {'delegation': self.store.public_delegation(c, d),
                                                                           'attemptId': attempt['id']})
                self.store.op(c, 'lease-expired', delegationId=d['id'], attemptId=attempt['id'])
                if d['cancel_requested']:
                    d = self.store.set_delegation(c, d, 'cancelled')
                    self.store.event(c, d['chat_id'], 'delegation-cancelled', {'delegation': self.store.public_delegation(c, d)})
                elif d['attempt_count'] < d['max_attempts']:
                    aid = ident('att')
                    c.execute('INSERT INTO attempts(id, delegation_id, number, status, backend, created_at, updated_at)'
                              ' VALUES(?,?,?,?,?,?,?)', (aid, d['id'], d['attempt_count'] + 1, 'pending', attempt['backend'], now, now))
                    not_before = self.retry_attempt(c, d, d['attempt_count'] + 1)
                    previous = self.binding(c, attempt['id'])
                    self.bind(c, d, aid, tier=previous['tier'] if previous else 'expert', not_before=not_before,
                              handoff_id=previous['handoff_id'] if previous else None)
                    d = self.store.set_delegation(c, d, 'dispatched', attempt_id=aid, attempt_count=d['attempt_count'] + 1,
                                                  error=json.dumps(error))
                    self.store.event(c, d['chat_id'], 'attempt-retry', {'delegation': self.store.public_delegation(c, d),
                                                                       'previousAttemptId': attempt['id'], 'error': error})
                elif not self.exhausted(c, d, attempt, error):
                    d = self.store.set_delegation(c, d, 'failed', error=json.dumps(error))
                    self.store.event(c, d['chat_id'], 'delegation-failed', {'delegation': self.store.public_delegation(c, d)})
                    self.dead_letter(c, 'attempt', attempt['id'], 'lease-expired', {'delegationId': d['id']})
                    self.settle(c, d, attempt, 'failed')
                self.store.close_questions(c, d['request_id'], 'closed-lost', delegation_id=d['id'])
                self.store.settle_request(c, d['request_id'])
                handled += 1
        return handled

    def exhausted(self, c, delegation, attempt, error):
        """Retries are spent: escalate to the resolver only when the Human enabled it and selected its settings."""
        if self.settings(c)['resolverAuto'] == 'off' or delegation['cancel_requested']:
            return False
        if c.execute('SELECT 1 FROM resolver_handoffs WHERE delegation_id=?', (delegation['id'],)).fetchone():
            return False
        if not self.resolver_settings(c, delegation):
            return False
        self.escalate(c, delegation, 'retries-exhausted:' + str((error or {}).get('code')), 'policy',
                      'performer-policy:resolverAuto', failed_attempt=attempt)
        return True

    # -- dead letters ------------------------------------------------------------------------
    def dead_letter(self, c, kind, ref, reason, detail=None):
        c.execute('INSERT OR IGNORE INTO dead_letters VALUES(?,?,?,?,?,?)',
                  ('dlq-' + _digest([kind, ref])[:24], kind, ref, reason, json.dumps(detail or {}), self.store.clock()))

    def dead_letters(self, c):
        return [{**dict(r), 'detail': json.loads(r['detail'] or '{}')} for r in c.execute('SELECT * FROM dead_letters ORDER BY created_at')]

    # -- external effects ---------------------------------------------------------------------------
    def effect_intent(self, attempt_id, target, idempotency_key, *, claim_token=None):
        """Record the intent before the external call; a stable key survives retries and session changes."""
        _text(target, 'effect_invalid', 'Effect target required', 500)
        _text(idempotency_key, 'effect_invalid', 'Idempotency key required', 200)
        with self.store.tx() as c:
            attempt = self.store.row(c, 'SELECT * FROM attempts WHERE id=?', attempt_id)
            d = attempt and self.store.row(c, 'SELECT * FROM delegations WHERE id=?', attempt['delegation_id'])
            binding = self.binding(c, attempt_id)
            if (not d or not binding or d['attempt_id'] != attempt_id or attempt['status'] not in LIVE_ATTEMPT
                    or d['cancel_requested'] or (claim_token is not None and claim_token != binding['claim_token'])):
                raise ContractError('effect_fenced', 'Only the live current attempt starts new external effects')
            owner = self.owner(c, d)
            key = 'effect-' + _digest([d['id'], owner['task_revision'], target, idempotency_key])[:24]
            old = self.store.row(c, 'SELECT * FROM effect_ledger WHERE effect_key=?', key)
            if old:
                # Never repeat a succeeded effect, and never guess the outcome of an unknown one.
                return {'effectKey': key, 'status': old['status'], 'proceed': old['status'] == 'failed'}
            now = self.store.clock()
            c.execute('INSERT INTO effect_ledger VALUES(?,?,?,?,?,?,?,?,?,?)',
                      (key, attempt_id, d['id'], owner['owner_epoch'], target, idempotency_key, 'intent', None, now, now))
            self.touch(c, attempt_id)
            return {'effectKey': key, 'status': 'intent', 'proceed': True}

    def effect_outcome(self, effect_key, status, detail=None):
        if status not in ('succeeded', 'failed', 'unknown'):
            raise ContractError('effect_invalid', 'Outcome is succeeded, failed or unknown')
        with self.store.tx() as c:
            row = self.store.row(c, 'SELECT * FROM effect_ledger WHERE effect_key=?', effect_key)
            if not row:
                raise ContractError('effect_missing', 'Unknown effect key')
            if row['status'] == 'succeeded' and status != 'succeeded':
                return {'effectKey': effect_key, 'status': 'succeeded'}  # A confirmed success is never relabelled.
            c.execute('UPDATE effect_ledger SET status=?, detail=?, updated_at=? WHERE effect_key=?',
                      ('outcome-unknown' if status == 'unknown' else status, json.dumps(detail) if detail else row['detail'],
                       self.store.clock(), effect_key))
            return {'effectKey': effect_key, 'status': 'outcome-unknown' if status == 'unknown' else status}

    def uncertain_effects(self, c):
        """After a crash, intents without an outcome become outcome-unknown and are reported, never re-run."""
        rows = [dict(r) for r in c.execute("SELECT * FROM effect_ledger WHERE status='intent'")]
        for row in rows:
            c.execute("UPDATE effect_ledger SET status='outcome-unknown', updated_at=? WHERE effect_key=?",
                      (self.store.clock(), row['effect_key']))
            d = self.store.row(c, 'SELECT chat_id FROM delegations WHERE id=?', row['delegation_id'])
            self.store.event(c, d['chat_id'] if d else None, 'effect-outcome-unknown',
                             {'effectKey': row['effect_key'], 'attemptId': row['attempt_id'], 'delegationId': row['delegation_id'],
                              'target': row['target']}, key='effect-unknown:' + row['effect_key'])
        unknown = [r[0] for r in c.execute("SELECT effect_key FROM effect_ledger WHERE status='outcome-unknown'")]
        return unknown
