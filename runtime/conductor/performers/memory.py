"""Performer skills and memory: skill revisions, manifests, memory entries, search and snapshots.

A mixin of `conductor.performers.Performers` (refactoring unit P4).
"""
from __future__ import annotations

import json
import re
from storage.errors import ContractError
from conductor.performers.common import MEMORY_KINDS, SKILL_LAYERS, _digest, _text, _source, terms


class Knowledge:
    """Skill revisions and execution manifests, memory entries, search index and snapshots."""

    # -- skills --------------------------------------------------------------------------------
    def register_skill(self, c, skill_id, layer, scope_id, source_ref, content_hash, actor, source, *, origin=None):
        """Register a skill revision as a candidate; only the Human approves it for execution."""
        _text(skill_id, 'skill_invalid', 'Skill ID required', 200)
        _text(source_ref, 'skill_invalid', 'Skill source path or URI required', 1000)
        if not isinstance(content_hash, str) or not re.fullmatch(r'[0-9a-f]{16,64}', content_hash):
            raise ContractError('skill_invalid', 'Skill content hash required')
        if layer not in SKILL_LAYERS or (layer == 'platform') != (scope_id is None):
            raise ContractError('skill_invalid', 'Platform skills have no scope; domain and performer skills name theirs')
        if actor not in ('human', 'ai', 'runtime'):
            raise ContractError('skill_invalid', 'Unknown actor')
        _source(source)
        same = self.store.row(c, 'SELECT * FROM skill_revisions WHERE skill_id=? AND content_hash=? AND layer=? AND scope_id IS ?',
                              skill_id, content_hash, layer, scope_id)
        if same:
            return {'skillRevisionId': same['id'], 'revision': same['revision'], 'status': same['status'], 'reused': True}
        revision = (c.execute('SELECT MAX(revision) FROM skill_revisions WHERE skill_id=?', (skill_id,)).fetchone()[0] or 0) + 1
        rid = 'skillrev-' + _digest([skill_id, revision])[:20]
        now = self.store.clock()
        c.execute('INSERT INTO skill_revisions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                  (rid, skill_id, revision, layer, scope_id, source_ref, content_hash, 'candidate', origin, actor, None, None, now, now))
        return {'skillRevisionId': rid, 'revision': revision, 'status': 'candidate', 'reused': False}

    def approve_skill(self, c, revision_id, actor, source):
        if actor != 'human':
            raise ContractError('skill_publication_requires_human', 'Skills are published only by the Human')
        row = self.store.row(c, 'SELECT * FROM skill_revisions WHERE id=?', revision_id)
        if not row or row['status'] != 'candidate':
            raise ContractError('skill_invalid', 'Approve an existing candidate revision')
        c.execute("UPDATE skill_revisions SET status='approved', approval_ref=?, updated_at=? WHERE id=?",
                  (_source(source), self.store.clock(), revision_id))
        return {'skillRevisionId': revision_id, 'status': 'approved'}

    def revoke_skill(self, c, revision_id, actor, source, reason):
        if actor != 'human':
            raise ContractError('skill_revocation_requires_human', 'Skills are revoked by the Human')
        row = self.store.row(c, 'SELECT * FROM skill_revisions WHERE id=?', revision_id)
        if not row or row['status'] == 'revoked':
            raise ContractError('skill_invalid', 'Revoke an existing active or candidate revision')
        _source(source)
        c.execute("UPDATE skill_revisions SET status='revoked', revoked_reason=?, updated_at=? WHERE id=?",
                  (_text(reason, 'skill_invalid', 'Revocation reason required', 500), self.store.clock(), revision_id))
        cancelled = []
        if self.settings(c)['skillRevocation'] == 'cancel-active':
            from conductor.queue import DELEGATION_TERMINAL
            for row in list(c.execute('SELECT d.*, m.skills FROM delegations d JOIN attempt_bindings b ON b.attempt_id=d.attempt_id'
                                      ' JOIN execution_manifests m ON m.id=b.manifest_id JOIN attempts a ON a.id=d.attempt_id'
                                      " WHERE a.status IN ('starting','running') AND d.status NOT IN (?,?,?)", DELEGATION_TERMINAL)):
                if any(s['revisionId'] == revision_id for s in json.loads(row['skills'])):
                    self.store.cancel_delegation(c, {k: row[k] for k in row.keys() if k != 'skills'}, 'skill-revoked:' + revision_id)
                    cancelled.append(row['id'])
        return {'skillRevisionId': revision_id, 'status': 'revoked', 'cancelledDelegations': cancelled}

    def manifest(self, c, attempt_id, delegation, binding):
        """Pin approved skill revisions for this attempt: platform, then domain, then this performer's own."""
        existing = self.store.row(c, 'SELECT * FROM execution_manifests WHERE attempt_id=?', attempt_id)
        if existing:
            return existing
        domain_id = self.domain_of(c, delegation['id'])
        employment = self.store.row(c, 'SELECT * FROM employments WHERE id=?', binding['employment_id']) if binding['employment_id'] else None
        allowed = set(json.loads(employment['skill_scope']).get('skills', [])) if employment and json.loads(employment['skill_scope']).get('skills') is not None else None
        chosen = {}
        for row in c.execute("SELECT * FROM skill_revisions WHERE status='approved' ORDER BY revision"):
            fits = (row['layer'] == 'platform' or (row['layer'] == 'domain' and row['scope_id'] == domain_id)
                    or (row['layer'] == 'performer' and binding['performer_id'] and row['scope_id'] == binding['performer_id']))
            if not fits or (allowed is not None and row['layer'] != 'platform' and row['skill_id'] not in allowed):
                continue
            chosen[(row['layer'], row['skill_id'])] = row  # The latest approved revision of each skill.
        skills = [{'revisionId': r['id'], 'skillId': r['skill_id'], 'revision': r['revision'], 'layer': r['layer'],
                   'scopeId': r['scope_id'], 'sourceRef': r['source_ref'], 'contentHash': r['content_hash']}
                  for r in sorted(chosen.values(), key=lambda r: (SKILL_LAYERS.index(r['layer']), r['skill_id']))]
        spec = json.loads(delegation['spec'])
        policy = self.store.policy(c, delegation['chat_id'])
        authority = {'writeScope': spec.get('writeScope', []), 'sandbox': policy.get('sandbox'),
                     'approvalPolicy': policy['approvalPolicy'], 'employmentId': binding['employment_id'],
                     # Precedence: platform safety > employment/task authority > domain > performer > memory.
                     'precedence': ['platform', 'authority', 'domain', 'performer', 'procedural-memory'],
                     'skillsGrantAuthority': False}
        mid = 'manifest-' + attempt_id[4:]
        c.execute('INSERT INTO execution_manifests VALUES(?,?,?,?,?,?)',
                  (mid, attempt_id, json.dumps(skills), json.dumps(authority), _digest([skills, authority])[:24], self.store.clock()))
        return self.store.row(c, 'SELECT * FROM execution_manifests WHERE id=?', mid)

    def propose_skill(self, c, entry_id, skill_id, actor, source):
        """Experience → procedural memory → skill candidate; publication stays a separate Human approval."""
        entry = self.store.row(c, 'SELECT * FROM memory_entries WHERE id=?', entry_id)
        if not entry or entry['kind'] != 'procedural' or entry['status'] not in ('active', 'candidate'):
            raise ContractError('skill_invalid', 'Only a recorded procedural memory entry becomes a skill candidate')
        layer, scope = ('performer', entry['scope_id']) if entry['scope_kind'] == 'performer' else ('domain', entry['domain_id'])
        return self.register_skill(c, skill_id, layer, scope, 'memory:' + entry_id, _digest(entry['text'])[:40], actor, source,
                                   origin='memory:' + entry_id)

    # -- memory ----------------------------------------------------------------------------------
    def _validate_entry(self, c, entry):
        if not isinstance(entry, dict) or entry.get('kind') not in MEMORY_KINDS:
            raise ContractError('memory_invalid', 'Memory kind is working, episodic, semantic or procedural')
        _text(entry.get('text'), 'memory_invalid', 'Memory text required')
        _text(entry.get('sourceRef'), 'memory_provenance_required', 'Every memory entry names its source record', 500)
        _text(entry.get('writer'), 'memory_invalid', 'Writer required', 200)
        scope = {'working': ('session',), 'episodic': ('task', 'request'), 'semantic': ('domain',),
                 'procedural': ('performer', 'domain')}[entry['kind']]
        if entry.get('scopeKind') not in scope or not isinstance(entry.get('scopeId'), str) or not entry['scopeId']:
            raise ContractError('memory_scope_invalid', '%s memory belongs to a %s' % (entry['kind'], ' or '.join(scope)))
        confidence = entry.get('confidence')
        if confidence is not None and (type(confidence) not in (int, float) or not 0 <= confidence <= 1):
            raise ContractError('memory_invalid', 'Confidence is a number from 0 to 1 or null')

    def _authorize_write(self, writer, entry):
        """Owner scopes: a session writes its working memory; shared kinds from non-Human writers are candidates."""
        kind = writer.get('kind')
        if entry['kind'] == 'working':
            if kind != 'session' or writer.get('sessionId') != entry['scopeId']:
                raise ContractError('memory_scope_denied', 'Working memory is written only by its own session')
            return 'active'
        if kind == 'human':
            return 'active'
        if kind in ('performer', 'session') and entry.get('domainId') != writer.get('domainId'):
            raise ContractError('memory_scope_denied', 'A performer writes only its own domain memory')
        if entry['kind'] == 'procedural' and entry['scopeKind'] == 'performer' and writer.get('performerId') != entry['scopeId'] and kind != 'runtime':
            raise ContractError('memory_scope_denied', 'Performer procedural memory belongs to that performer')
        if entry['kind'] == 'episodic':
            return 'active'
        return 'candidate'  # Semantic and procedural knowledge needs Human approval before it is shared as active.

    def write_memory(self, c, chat_id, entry, writer, *, key=None):
        """Memory changes are outbox intents; the memory subscription applies them idempotently after commit."""
        self._validate_entry(c, entry)
        status = self._authorize_write(writer, entry)
        return self.memory_intent(c, chat_id, {**entry, 'writer': entry['writer'], 'status': status}, key=key)

    def memory_intent(self, c, chat_id, entry, *, key=None):
        self._validate_entry(c, entry)
        entry = {'status': 'active', 'contradiction': 'none', 'retention': 'keep', 'supersedes': None,
                 'observedAt': self.store.clock(), **entry}
        entry['id'] = 'mem-' + _digest(['memory', key or [entry['sourceRef'], entry['kind'], entry['scopeId'], entry['text']]])[:24]
        self.store.event(c, chat_id, 'memory-update-intent', {'entry': entry}, key='memory:' + entry['id'])
        return entry['id']

    def memory_handler(self, c, event):
        if event['type'] != 'memory-update-intent':
            return None
        e = event['payload']['entry']
        cur = c.execute('INSERT OR IGNORE INTO memory_entries VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                        (e['id'], e['kind'], e['scopeKind'], e['scopeId'], e.get('domainId'), e['text'], e['sourceRef'],
                         e['observedAt'], e['writer'], e.get('confidence'), e.get('supersedes'), e['contradiction'],
                         e['retention'], e['status'], self.store.clock()))
        if cur.rowcount:
            if e.get('supersedes'):
                c.execute("UPDATE memory_entries SET status='superseded' WHERE id=? AND status IN ('active','candidate','contested')",
                          (e['supersedes'],))
            for term in terms(e['text']):
                c.execute('INSERT OR IGNORE INTO memory_index VALUES(?,?)', (term, e['id']))
        return None

    def correct_memory(self, c, chat_id, entry_id, text, writer, source):
        """A correction is a new entry that supersedes the old one; the original text stays recorded."""
        old = self.store.row(c, 'SELECT * FROM memory_entries WHERE id=?', entry_id)
        if not old:
            raise ContractError('memory_missing', 'Correct an applied memory entry')
        entry = {'kind': old['kind'], 'scopeKind': old['scope_kind'], 'scopeId': old['scope_id'], 'domainId': old['domain_id'],
                 'text': text, 'sourceRef': _source(source), 'writer': writer.get('id') or writer['kind'],
                 'confidence': old['confidence'], 'retention': old['retention'], 'supersedes': entry_id}
        return self.write_memory(c, chat_id, entry, writer, key='correct:%s:%s' % (entry_id, _digest(text)))

    def contradict_memory(self, c, first_id, second_id, source):
        rows = [self.store.row(c, 'SELECT * FROM memory_entries WHERE id=?', i) for i in (first_id, second_id)]
        if not all(rows) or first_id == second_id:
            raise ContractError('memory_missing', 'Name two applied memory entries')
        _source(source)
        for row, other in ((rows[0], second_id), (rows[1], first_id)):
            c.execute("UPDATE memory_entries SET contradiction=? WHERE id=?", ('contested-with:' + other, row['id']))
        return {'contested': [first_id, second_id]}

    def approve_memory(self, c, entry_id, actor, source):
        if actor != 'human':
            raise ContractError('memory_approval_requires_human', 'Shared semantic and procedural memory is approved by the Human')
        _source(source)
        cur = c.execute("UPDATE memory_entries SET status='active' WHERE id=? AND status='candidate'", (entry_id,))
        if not cur.rowcount:
            raise ContractError('memory_invalid', 'Approve an applied candidate entry')
        return {'entryId': entry_id, 'status': 'active'}

    def readable(self, c, reader, row, settings=None):
        kind = reader.get('kind')
        if row['status'] in ('expired', 'rejected'):
            return False
        if kind == 'human':
            return True
        if row['kind'] == 'working':
            return kind == 'session' and reader.get('sessionId') == row['scope_id']
        if kind == 'conductor':
            return True
        if kind not in ('performer', 'session'):
            return False
        same = row['domain_id'] is not None and row['domain_id'] == reader.get('domainId')
        if row['kind'] == 'semantic' and not same:
            settings = settings or self.settings(c)
            return settings['memorySharing'] == 'shared-semantic' and row['status'] == 'active'
        if row['kind'] == 'procedural' and row['scope_kind'] == 'performer':
            return row['scope_id'] == reader.get('performerId')
        return same

    def search(self, reader, query, *, include_inactive=False):
        """Lexical index lookup filtered by the reader's ownership scope; results point back to sources."""
        wanted = terms(_text(query, 'memory_query', 'Query text required', 1000))
        c = self.store.connection()
        settings = self.settings(c)
        rows = [dict(r) for r in c.execute('SELECT * FROM memory_entries ORDER BY observed_at DESC, id')]
        if wanted:
            hits = None
            for term in wanted:
                ids = {r[0] for r in c.execute('SELECT entry_id FROM memory_index WHERE term=?', (term,))}
                hits = ids if hits is None else hits & ids
            rows = [r for r in rows if r['id'] in hits]
        return [self.public_memory(r) for r in rows if self.readable(c, reader, r, settings)
                and (include_inactive or r['status'] in ('active', 'candidate'))]

    def reindex(self):
        """The search index is a projection: rebuild it from the entries at any time."""
        with self.store.tx() as c:
            c.execute('DELETE FROM memory_index')
            count = 0
            for row in c.execute('SELECT id, text FROM memory_entries'):
                for term in terms(row['text']):
                    c.execute('INSERT OR IGNORE INTO memory_index VALUES(?,?)', (term, row['id']))
                count += 1
            self.store.op(c, 'memory-reindexed', entries=count)
        return count

    def snapshot(self, c, attempt_id, reader):
        existing = self.store.row(c, 'SELECT * FROM memory_snapshots WHERE attempt_id=?', attempt_id)
        if existing:
            return existing
        settings = self.settings(c)
        entries = [{'id': r['id'], 'kind': r['kind'], 'status': r['status'], 'hash': _digest(r['text'])[:16],
                    'sourceRef': r['source_ref']}
                   for r in c.execute("SELECT * FROM memory_entries WHERE status IN ('active','candidate') ORDER BY observed_at, id")
                   if self.readable(c, reader, r, settings)]
        sid = 'snapshot-' + attempt_id[4:]
        c.execute('INSERT INTO memory_snapshots VALUES(?,?,?,?,?)',
                  (sid, attempt_id, json.dumps(entries), _digest(entries)[:24], self.store.clock()))
        return self.store.row(c, 'SELECT * FROM memory_snapshots WHERE id=?', sid)

    def restore(self, c, snapshot_id):
        """Return a snapshot's entries as recorded, flagging later corrections instead of rewriting them."""
        row = self.store.row(c, 'SELECT * FROM memory_snapshots WHERE id=?', snapshot_id)
        if not row:
            raise ContractError('snapshot_missing', 'Unknown memory snapshot')
        restored = []
        for item in json.loads(row['entries']):
            entry = self.store.row(c, 'SELECT * FROM memory_entries WHERE id=?', item['id'])
            later = self.store.row(c, 'SELECT id FROM memory_entries WHERE supersedes=?', item['id'])
            restored.append({**item, 'text': entry['text'] if entry else None, 'currentStatus': entry['status'] if entry else 'missing',
                             'supersededBy': later['id'] if later else None,
                             'contradiction': entry['contradiction'] if entry else None})
        return {'snapshotId': snapshot_id, 'attemptId': row['attempt_id'], 'hash': row['hash'], 'entries': restored}

    @staticmethod
    def public_memory(r):
        return {'id': r['id'], 'kind': r['kind'], 'scopeKind': r['scope_kind'], 'scopeId': r['scope_id'],
                'domainId': r['domain_id'], 'text': r['text'], 'sourceRef': r['source_ref'], 'observedAt': r['observed_at'],
                'writer': r['writer'], 'confidence': r['confidence'], 'supersedes': r['supersedes'],
                'contradictionState': r['contradiction'], 'retentionClass': r['retention'], 'status': r['status']}
