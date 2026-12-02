"""Performer hiring: reversible policy, domains, performers and employment.

A mixin of `conductor.performers.Performers` (refactoring unit P4).
"""
from __future__ import annotations

import json
import math
from storage.errors import ContractError
from conductor.performers.common import SANDBOX_ORDER, POLICY, NUMERIC, _ident, _source


class Employment:
    """Reversible policy and the employment of one logical performer per domain."""

    # -- reversible policy ---------------------------------------------------------------
    def settings(self, c):
        row = c.execute("SELECT value FROM meta WHERE key='performerPolicy'").fetchone()
        stored = json.loads(row[0]) if row else {}
        value = {k: stored.get(k, spec['default']) for k, spec in POLICY.items()}
        value.update({k: stored.get(k, default) for k, default in NUMERIC.items()})
        return value

    def configure(self, c, value, actor, source):
        if actor != 'human':
            raise ContractError('policy_protected', 'Only the Human changes undecided product policy')
        _source(source)
        if not isinstance(value, dict) or not value or set(value) - set(POLICY) - set(NUMERIC):
            raise ContractError('policy_invalid', 'Unknown performer policy setting')
        for key, item in value.items():
            if key in POLICY and item not in POLICY[key]['choices']:
                raise ContractError('policy_invalid', 'Unsupported value for ' + key)
            if key in NUMERIC and (type(item) not in (int, float) or not math.isfinite(item) or item < 0
                                   or (key == 'leaseSeconds' and item <= 0)):
                raise ContractError('policy_invalid', key + ' is a finite nonnegative number of seconds')
        row = c.execute("SELECT value FROM meta WHERE key='performerPolicy'").fetchone()
        stored = {**(json.loads(row[0]) if row else {}), **value}
        c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('performerPolicy', ?)", (json.dumps(stored),))
        self.store.op(c, 'performer-policy', keys=sorted(value), source=source)
        return self.settings(c)

    # -- domains, performers and employment ------------------------------------------------
    def domains(self):
        return [d for d in self.store.pool.catalog()['domains'] if not d.get('provisional')]

    def domain(self, domain_id):
        found = next((d for d in self.domains() if d['id'] == domain_id), None)
        if not found:
            raise ContractError('domain_missing', 'Select an existing named domain')
        return found

    def domain_of(self, c, delegation_id):
        area = self.store.pool.get_area(c, 'delegation', delegation_id)
        return area['domainId'] if area else None

    def active(self, c, domain_id):
        if not domain_id:
            return None
        row = c.execute("SELECT e.*, p.name AS performer_name FROM employments e JOIN performers p ON p.id=e.performer_id"
                        " WHERE e.domain_id=? AND e.status='active'", (domain_id,)).fetchone()
        return dict(row) if row else None

    @staticmethod
    def _authority(value):
        value = value or {}
        if not isinstance(value, dict) or set(value) - {'sandboxCeiling', 'writeScopeCeiling'}:
            raise ContractError('employment_invalid', 'Employment authority holds a sandbox ceiling and write-scope ceiling only')
        if value.get('sandboxCeiling') is not None and value['sandboxCeiling'] not in SANDBOX_ORDER:
            raise ContractError('employment_invalid', 'Unknown sandbox ceiling')
        ceiling = value.get('writeScopeCeiling')
        if ceiling is not None and (not isinstance(ceiling, list) or not all(isinstance(p, str) and p for p in ceiling)):
            raise ContractError('employment_invalid', 'Write-scope ceiling is a list of project paths')
        return {'sandboxCeiling': value.get('sandboxCeiling'), 'writeScopeCeiling': ceiling}

    @staticmethod
    def _skill_scope(value):
        value = value or {}
        if not isinstance(value, dict) or set(value) - {'skills'} or not all(isinstance(s, str) for s in value.get('skills', [])):
            raise ContractError('employment_invalid', 'Skill scope lists skill IDs; omit it to use every approved skill of the domain')
        return {'skills': sorted(set(value['skills']))} if 'skills' in value else {}

    def _employ(self, c, performer_id, domain_id, revision, authority, skill_scope, actor, source, supersedes=None):
        eid = _ident('employment')
        c.execute('INSERT INTO employments(id, performer_id, domain_id, revision, status, authority, skill_scope,'
                  ' decision_ref, actor, supersedes, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                  (eid, performer_id, domain_id, revision, 'active', json.dumps(authority), json.dumps(skill_scope),
                   source, actor, supersedes, self.store.clock()))
        return eid

    def hire(self, c, domain_id, actor, source, *, name=None, authority=None, skill_scope=None):
        """Employment is an agreement with the Human: Main and the conductor can propose, never hire."""
        if actor != 'human':
            raise ContractError('employment_requires_human', 'Hiring a domain performer needs the Human agreement')
        _source(source)
        domain = self.domain(domain_id)
        current = self.active(c, domain_id)
        if current:
            return {'performerId': current['performer_id'], 'employmentId': current['id'], 'reused': True}
        pid = _ident('performer')
        c.execute('INSERT INTO performers VALUES(?,?,?,?,?)', (pid, domain_id, name or domain['name'], self.store.clock(), source))
        eid = self._employ(c, pid, domain_id, 1, self._authority(authority), self._skill_scope(skill_scope), actor, source)
        self.store.op(c, 'performer-hired', domainId=domain_id, performerId=pid, employmentId=eid)
        return {'performerId': pid, 'employmentId': eid, 'reused': False}

    def reconfigure(self, c, domain_id, actor, source, *, authority=None, skill_scope=None):
        if actor != 'human':
            raise ContractError('employment_requires_human', 'Employment terms change only with the Human agreement')
        current = self.active(c, domain_id)
        if not current:
            raise ContractError('employment_missing', 'This domain has no active employment')
        _source(source)
        authority = self._authority(authority if authority is not None else json.loads(current['authority']))
        scope = self._skill_scope(skill_scope if skill_scope is not None else json.loads(current['skill_scope']))
        self._end(c, current['id'], 'reconfigured', source)
        eid = self._employ(c, current['performer_id'], domain_id, current['revision'] + 1, authority, scope, actor, source, current['id'])
        return {'performerId': current['performer_id'], 'employmentId': eid, 'revision': current['revision'] + 1}

    def _end(self, c, employment_id, status, source):
        c.execute('UPDATE employments SET status=?, ended_at=?, end_reason=? WHERE id=?',
                  (status, self.store.clock(), source, employment_id))

    def replace(self, c, domain_id, actor, source, *, name=None, authority=None, skill_scope=None):
        """A new logical performer takes the domain; the former one and its sessions stay in history."""
        if actor != 'human':
            raise ContractError('employment_requires_human', 'Replacing a performer needs the Human agreement')
        current = self.active(c, domain_id)
        if not current:
            raise ContractError('employment_missing', 'This domain has no active employment to replace')
        _source(source)
        self._end(c, current['id'], 'replaced', source)
        hired = self.hire(c, domain_id, actor, source, name=name,
                          authority=authority if authority is not None else json.loads(current['authority']),
                          skill_scope=skill_scope if skill_scope is not None else json.loads(current['skill_scope']))
        c.execute('UPDATE employments SET supersedes=? WHERE id=?', (current['id'], hired['employmentId']))
        cancelled = self._in_flight(c, current['id'], source) if self.settings(c)['replacement'] == 'cancel-in-flight' else []
        return {**hired, 'replacedEmploymentId': current['id'], 'cancelledDelegations': cancelled}

    def retire(self, c, domain_id, actor, source):
        if actor != 'human':
            raise ContractError('employment_requires_human', 'Retiring a performer needs the Human agreement')
        current = self.active(c, domain_id)
        if not current:
            raise ContractError('employment_missing', 'This domain has no active employment')
        _source(source)
        self._end(c, current['id'], 'retired', source)
        cancelled = self._in_flight(c, current['id'], source) if self.settings(c)['replacement'] == 'cancel-in-flight' else []
        return {'retiredEmploymentId': current['id'], 'cancelledDelegations': cancelled}

    def _in_flight(self, c, employment_id, source):
        from conductor.queue import DELEGATION_TERMINAL
        done = []
        for row in list(c.execute('SELECT d.* FROM delegations d JOIN attempt_bindings b ON b.attempt_id=d.attempt_id'
                                  ' WHERE b.employment_id=? AND d.status NOT IN (?,?,?)', (employment_id, *DELEGATION_TERMINAL))):
            self.store.cancel_delegation(c, dict(row), 'policy:' + source)
            done.append(row['id'])
        return done
