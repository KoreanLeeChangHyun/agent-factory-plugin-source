"""Consumers: relay, subscription consumers (conductor, executor, UI) and the read views.

A mixin of `conductor.queue.Store` (refactoring unit P4).
"""
from __future__ import annotations

import json
from conductor import intents, pool as conductor_pool
from conductor.queue.store import (
    SCHEMA_VERSION, CLASSES, SUBSCRIPTIONS, POISON_ATTEMPTS, DELEGATION_TERMINAL, ATTEMPT_TERMINAL, ROUTES,
    SimulatedCrash, iso, require,
)


class Consumers:
    """Relay and per-subscription consumers, executor and UI subscriptions, snapshots and metrics."""

    # -- relay and consumers ------------------------------------------------------
    def publish_pending(self, limit=512):
        """Outbox relay: publish, then mark. A crash between the two republishes harmlessly."""
        c = self.connection()
        rows = [dict(r) for r in c.execute("SELECT seq, type FROM events WHERE published=0 ORDER BY seq LIMIT ?", (limit,))]
        for row in rows:
            with self.tx() as t:
                for name in ROUTES.get(row["type"], ("ui",)):
                    t.execute("INSERT OR IGNORE INTO deliveries(subscription, event_seq, status, available_at)"
                              " VALUES(?,?,?,?)", (name, row["seq"], "ready", self.clock()))
            self.fault("after-publish", seq=row["seq"])
            with self.tx() as t:
                t.execute("UPDATE events SET published=1 WHERE seq=?", (row["seq"],))
        return len(rows)

    def consume(self, subscription, handler, limit=128):
        """Apply each delivery once: consumer inbox + effects commit together, ack afterwards."""
        c = self.connection()
        now = self.clock()
        rows = [dict(r) for r in c.execute(
            "SELECT d.event_seq, d.failures, e.id, e.chat_id, e.type, e.payload, e.created_at FROM deliveries d"
            " JOIN events e ON e.seq=d.event_seq WHERE d.subscription=? AND d.status='ready' AND d.available_at<=?"
            " ORDER BY d.event_seq LIMIT ?", (subscription, now, limit))]
        after = []
        for row in rows:
            try:
                with self.tx() as t:
                    seen = t.execute("SELECT 1 FROM consumer_inbox WHERE subscription=? AND event_id=?",
                                     (subscription, row["id"])).fetchone()
                    if not seen:
                        event = {"seq": row["event_seq"], "id": row["id"], "chatId": row["chat_id"], "type": row["type"],
                                 "payload": json.loads(row["payload"]), "createdAt": row["created_at"]}
                        effect = handler(t, event)
                        if effect:
                            after.append(effect)
                        t.execute("INSERT INTO consumer_inbox(subscription, event_id, applied_at) VALUES(?,?,?)",
                                  (subscription, row["id"], self.clock()))
                self.fault("after-consume-commit", subscription=subscription, seq=row["event_seq"])
                with self.tx() as t:
                    t.execute("UPDATE deliveries SET status='acked', acked_at=? WHERE subscription=? AND event_seq=?",
                              (self.clock(), subscription, row["event_seq"]))
            except SimulatedCrash:
                raise
            except Exception as error:
                with self.tx() as t:
                    failures = row["failures"] + 1
                    quarantined = failures >= POISON_ATTEMPTS
                    t.execute("UPDATE deliveries SET failures=?, status=?, last_error=?, available_at=?"
                              " WHERE subscription=? AND event_seq=?",
                              (failures, "quarantined" if quarantined else "ready", type(error).__name__,
                               self.clock() + 0.05 * 2 ** failures, subscription, row["event_seq"]))
                    self.op(t, "delivery-failure", subscription=subscription, eventSeq=row["event_seq"],
                            error=type(error).__name__, failures=failures)
                    if quarantined:
                        self.event(t, row["chat_id"], "event-quarantined", {
                            "subscription": subscription, "eventSeq": row["event_seq"], "eventType": row["type"],
                            "error": type(error).__name__}, key="quarantine:%s:%s" % (subscription, row["event_seq"]))
        for effect in after:
            effect()
        return len(rows)

    def requeue_quarantined(self, subscription, event_seq):
        """Operator recovery after a fix: the preserved delivery becomes ready again."""
        with self.tx() as c:
            cur = c.execute("UPDATE deliveries SET status='ready', failures=0, available_at=? WHERE subscription=?"
                            " AND event_seq=? AND status='quarantined'", (self.clock(), subscription, event_seq))
            require(cur.rowcount == 1, "delivery_unknown", "No quarantined delivery for that subscription and event")
            self.op(c, "delivery-requeued", subscription=subscription, eventSeq=event_seq)
        return {"subscription": subscription, "eventSeq": event_seq, "status": "ready"}

    def quarantined(self):
        c = self.connection()
        return {"deliveries": [dict(r) for r in c.execute(
                    "SELECT d.subscription, d.event_seq AS eventSeq, d.failures, d.last_error AS lastError, e.type"
                    " FROM deliveries d JOIN events e ON e.seq=d.event_seq WHERE d.status='quarantined' ORDER BY d.event_seq")],
                "inputs": [dict(r) for r in c.execute(
                    "SELECT id, chat_id AS chatId, class, kind, failures, reason FROM inputs WHERE status='quarantined'")],
                "deadLetters": self.performers.dead_letters(c)}

    def conductor_handler(self, c, event):
        """Results return to the request's current owner, looked up at delivery time."""
        p = event["payload"]
        delegation = p.get("delegation") or {}
        request_id = delegation.get("requestId") or (p.get("request") or {}).get("id")
        req = self.row(c, "SELECT * FROM requests WHERE id=?", request_id)
        if not req:
            return None
        kind = "request-cancelled" if event["type"] == "request-cancelled" else (
            "worker-question" if event["type"] == "worker-question" else
            "result-conflict" if event["type"] == "result-conflict" else "delegation-result")
        if event["type"] in ("delegation-completed", "delegation-failed") and delegation.get("id"):
            current = self.row(c, "SELECT * FROM delegations WHERE id=?", delegation["id"])
            admission = self.result_admission(c, current) if current else None
            if admission and not admission["current"]:
                kind, p = "late-result", {**p, "admission": admission}
        self.enqueue(c, req["conductor_id"], req["id"], kind, {"eventType": event["type"], **p},
                     "event:" + event["id"], mid="mb-" + event["id"])
        return None

    # -- executor subscription ------------------------------------------------------
    def executor_handler(self, backend):
        def handle(c, event):
            d = (event["payload"].get("delegation") or {})
            row = self.row(c, "SELECT * FROM delegations WHERE id=?", d.get("id"))
            if not row:
                return None
            attempt = self.row(c, "SELECT * FROM attempts WHERE id=?", row["attempt_id"])
            if event['type'] in ('workspace-action', 'worker-answer'):
                c.execute('INSERT OR IGNORE INTO operator_effects VALUES(?,?,?)', (event['id'], json.dumps(event), 'pending'))
                return None
            if event["type"] == "delegation-cancel-requested":
                if attempt["status"] in ATTEMPT_TERMINAL:
                    return None
                if attempt["status"] == "pending":
                    # Never started: no external effect exists, so cancellation completes here.
                    c.execute("UPDATE attempts SET status='cancelled', ended_at=?, updated_at=? WHERE id=?",
                              (self.clock(), self.clock(), attempt["id"]))
                    row = self.set_delegation(c, row, "cancelled")
                    self.event(c, row["chat_id"], "delegation-cancelled", {"delegation": self.public_delegation(c, row)})
                    self.settle_request(c, row["request_id"])
                    return None
                return lambda: backend.cancel(self.attempt_context(attempt["id"]))
            if row["status"] not in ("ready", "dispatched") or attempt["status"] != "pending":
                return None
            reason = self.admission(c, row)
            if reason:
                c.execute("INSERT OR REPLACE INTO attempt_waits VALUES(?,?)", (attempt["id"], reason))
                self.event(c, row["chat_id"], "delegation-waiting", {"delegation": self.public_delegation(c, row), "reason": reason})
                return None
            worker = None
            binding = self.performers.binding(c, attempt["id"])
            if binding and binding["tier"] == "resolver":
                # The resolver is a separate internal session of the same logical performer, never a pool hire.
                worker = "resolve-cq-" + attempt["id"][4:]
            elif conductor_pool.enabled(self.policy(c, row['chat_id'])):
                worker, reason = self.pool.reserve_worker(c, row, conductor_pool.signature(self.policy(c, row['chat_id']), 'worker', json.loads(row['spec'])))
                if reason:
                    c.execute('INSERT OR REPLACE INTO attempt_waits VALUES(?,?)', (attempt['id'], reason))
                    self.event(c, row['chat_id'], 'delegation-waiting', {'delegation': self.public_delegation(c, row), 'reason': reason})
                    return None
            c.execute("DELETE FROM attempt_waits WHERE attempt_id=?", (attempt["id"],))
            spec = json.loads(row['spec'])
            if spec.get('taskMode') == 'work-verification':
                verifier, reason = self.roles.reserve_verifier(c, row, spec, worker)
                if reason:
                    self.pool.release_worker(c, row['attempt_id'])
                    c.execute('DELETE FROM attempt_workers WHERE attempt_id=?', (row['attempt_id'],))
                    c.execute('INSERT OR REPLACE INTO attempt_waits VALUES(?,?)', (row['attempt_id'], reason))
                    self.event(c, row['chat_id'], 'delegation-waiting', {'delegation': self.public_delegation(c, row), 'reason': reason})
                    return None
            c.execute("UPDATE attempts SET status='starting', updated_at=? WHERE id=?", (self.clock(), attempt["id"]))
            self.performers.claim(c, row, attempt, worker)
            if row["status"] == "ready":
                self.set_delegation(c, row, "dispatched")
            return lambda: backend.start(self.attempt_context(attempt["id"]))
        return handle

    def notify_parent(self, c, req):
        if not req.get("parent_id"):
            return
        parent = self.row(c, "SELECT * FROM requests WHERE id=?", req["parent_id"])
        if parent["status"] == "decomposed":
            self.enqueue(c, parent["conductor_id"], parent["id"], "intent-result", {"request": self.public_request(req)}, "intent-result:" + req["id"] + ":" + str(req["version"]))

    def admission(self, c, row):
        spec = json.loads(row["spec"])
        reason = self.performers.admission(c, row)
        if reason:
            return reason
        for dep in spec.get("dependencies", []):
            state = self.row(c, "SELECT status FROM requests WHERE id=?", dep)
            failed = c.execute("SELECT COUNT(*) FROM delegations WHERE request_id=? AND status IN ('failed','cancelled')", (dep,)).fetchone()[0]
            if failed:
                return 'dependency-failed:' + dep
            if not state or state["status"] != "completed":
                return "dependency:" + dep
        resolver = (self.performers.binding(c, row['attempt_id']) or {}).get('tier') == 'resolver'
        if conductor_pool.enabled(self.policy(c, row['chat_id'])):
            area = self.pool.get_area(c, 'delegation', row['id'])
            if not area:
                return 'area-required'
            if not resolver and not c.execute('SELECT 1 FROM attempt_workers WHERE attempt_id=?', (row['attempt_id'],)).fetchone():
                reason = self.pool.room(c, self.roles.pool_role(spec.get('workProfile', 'work')), area)
                if reason:
                    return reason
        active = c.execute("SELECT d.* FROM delegations d JOIN attempts a ON a.id=d.attempt_id WHERE a.status IN ('starting','running') AND d.id!=?", (row["id"],))
        for other in active:
            # Fake legacy tasks have no filesystem effects. Managed unknown scopes remain exclusive.
            if self.policy(c, row["chat_id"])["executor"] == 'fake' and not spec and not json.loads(other["spec"]):
                continue
            if intents.conflict(spec, json.loads(other["spec"])):
                return "resource:" + other["id"]
        return None

    def schedule_waiting(self):
        with self.tx() as c:
            count = 0
            for wait in list(c.execute("SELECT * FROM attempt_waits")):
                row = self.row(c, "SELECT * FROM delegations WHERE attempt_id=?", wait["attempt_id"])
                if not row or row["status"] in DELEGATION_TERMINAL:
                    c.execute("DELETE FROM attempt_waits WHERE attempt_id=?", (wait["attempt_id"],))
                elif not self.admission(c, row):
                    c.execute("DELETE FROM attempt_waits WHERE attempt_id=?", (wait["attempt_id"],))
                    self.event(c, row["chat_id"], "delegation-unblocked", {"delegation": self.public_delegation(c, row)})
                    count += 1
            return count

    def attempt_context(self, attempt_id):
        c = self.connection()
        a = self.row(c, "SELECT * FROM attempts WHERE id=?", attempt_id)
        d = self.row(c, "SELECT * FROM delegations WHERE id=?", a["delegation_id"])
        return {"attemptId": a["id"], "number": a["number"], "status": a["status"], "delegationId": d["id"],
                "requestId": d["request_id"], "chatId": d["chat_id"], "title": d["title"], "spec": json.loads(d["spec"]), "verifier": (self.row(c, "SELECT agent_id FROM attempt_verifiers WHERE attempt_id=?", attempt_id) or {}).get("agent_id"),
                "worker": self.row(c, 'SELECT p.* FROM pool_members p JOIN attempt_workers w ON w.worker_id=p.id WHERE w.attempt_id=?', a['id']),
                "cancelRequested": bool(d["cancel_requested"]), "external": json.loads(a["external"] or "null"), "policy": self.policy(c, d["chat_id"]),
                "area": self.pool.get_area(c, "delegation", d["id"]), **self.performers.attempt_view(c, a["id"])}

    def record_external(self, attempt_id, external):
        with self.tx() as c:
            c.execute("UPDATE attempts SET external=?, updated_at=? WHERE id=?",
                      (json.dumps(external, ensure_ascii=False), self.clock(), attempt_id))

    def record_observation(self, attempt_id, reason):
        with self.tx() as c:
            a = self.row(c, "SELECT * FROM attempts WHERE id=?", attempt_id)
            external = json.loads(a['external'] or '{}')
            if external.get('observation') == reason:
                return
            external['observation'] = reason
            c.execute('UPDATE attempts SET external=? WHERE id=?', (json.dumps(external), attempt_id))
            d = self.row(c, 'SELECT * FROM delegations WHERE id=?', a['delegation_id'])
            self.event(c, d['chat_id'], 'worker-observation', {'delegation': self.public_delegation(c, d), 'reason': reason})

    def record_workflow(self, attempt_id, observation):
        with self.tx() as c:
            a = self.row(c, 'SELECT * FROM attempts WHERE id=?', attempt_id)
            d = self.row(c, 'SELECT * FROM delegations WHERE id=?', a['delegation_id'])
            if d['attempt_id'] != attempt_id:
                return
            old = self.row(c, 'SELECT payload FROM workflow_observations WHERE attempt_id=?', attempt_id)
            previous = json.loads(old['payload']) if old else {}
            value = {k: observation.get(k) for k in ('verificationState', 'binding', 'activeRole', 'activeStatus', 'implementationState')}
            if previous.get('verificationState') == 'pass' and value.get('verificationState') == 'pass':
                before, after = previous.get('binding') or {}, value.get('binding') or {}
                if any(before.get(k) != after.get(k) for k in ('workRunId', 'resultRevision')) and before.get('verificationRunId') == after.get('verificationRunId'):
                    value['verificationState'] = 'revision-waiting'
            if value == previous:
                return
            c.execute('INSERT OR REPLACE INTO workflow_observations VALUES(?,?)', (attempt_id, json.dumps(value)))
            self.event(c, d['chat_id'], 'role-pools-state', self.roles.projection(c))

    def record_workspace(self, attempt_id, workspace):
        with self.tx() as c:
            a = self.row(c, "SELECT * FROM attempts WHERE id=?", attempt_id)
            external = json.loads(a["external"] or '{}')
            if external.get('workspace') == workspace:
                return
            external['workspace'] = workspace
            c.execute("UPDATE attempts SET external=? WHERE id=?", (json.dumps(external), attempt_id))
            d = self.row(c, "SELECT * FROM delegations WHERE id=?", a['delegation_id'])
            self.event(c, d['chat_id'], 'workspace-status', {'delegation': self.public_delegation(c, d)})

    # -- UI projection subscription ---------------------------------------------------
    def ui_handler(self, c, event):
        p, kind, chat = event["payload"], event["type"], event["chatId"]
        if chat is None:
            return None
        def state(key, kind_, payload):
            cur = c.execute("INSERT INTO ui_state(key, chat_id, kind, payload, version, updated_at) VALUES(?,?,?,?,?,?)"
                            " ON CONFLICT(key) DO UPDATE SET payload=excluded.payload, version=excluded.version,"
                            " updated_at=excluded.updated_at WHERE excluded.version > ui_state.version",
                            (key, chat, kind_, json.dumps(payload, ensure_ascii=False), event["seq"], self.clock()))
            if cur.rowcount:  # An older redelivered event never regresses the canonical projection.
                feed("state", key, payload)
        def feed(kind_, key, payload):
            c.execute("INSERT INTO ui_feed(chat_id, kind, key, version, payload, event_seq, event_at, applied_at)"
                      " VALUES(?,?,?,?,?,?,?,?)", (chat, kind_, key, event["seq"], json.dumps(payload, ensure_ascii=False),
                                                   event["seq"], event["createdAt"], self.clock()))
        def chat_entry(role, text, **extra):
            feed("chat", "chat:" + event["id"], {"role": role, "text": text, "eventType": kind,
                                                 "at": event["createdAt"], **extra})
        if kind == 'role-pool-control-result':
            state('role-control:' + p['commandId'], 'role-control', p)
        elif kind == 'role-pools-state':
            state('role-pools', 'role-pools', p)
        elif kind == 'performers-state':
            state('performers', 'performers', p)
        elif kind == 'responsibility-state':
            state('responsibility:' + p['requestId'], 'responsibility', p)
        elif kind == "input-accepted":
            if p["class"] == "conversation":
                chat_entry("user", p.get("text"), clientMessageId=p.get("clientMessageId"), inputId=p["inputId"],
                           acceptedAt=p["acceptedAt"], sentAt=p.get("sentAt"))
            state("input:" + p["inputId"], "input", {"inputId": p["inputId"], "class": p["class"], "status": "accepted",
                                                     "clientMessageId": p.get("clientMessageId"),
                                                     "commandId": p.get("commandId"), "acceptedAt": p["acceptedAt"]})
        elif kind in ("input-routed", "input-rejected", "input-resolved", "input-quarantined"):
            status = {"input-routed": "routed", "input-rejected": "rejected", "input-resolved": "resolved",
                      "input-quarantined": "quarantined"}[kind]
            old = self.row(c, "SELECT payload FROM ui_state WHERE key=?", "input:" + p["inputId"])
            state("input:" + p["inputId"], "input", {**(json.loads(old["payload"]) if old else {"inputId": p["inputId"]}),
                                                     "status": status, **{k: v for k, v in p.items() if k != "text"}})
            if kind == "input-rejected":
                chat_entry("notice", p.get("message"), code=p.get("code"), inputId=p["inputId"])
        elif kind == 'question-state':
            state('question:' + p['question']['id'], 'question', self.question_view(p['question']))
        elif kind == 'fixed-decisions':
            state('decisions:' + p['requestId'], 'decisions', p)
        elif kind == 'area-question':
            state('input:' + p['inputId'], 'input', {'inputId': p['inputId'], 'status': 'held', 'waitReason': 'area-required', 'catalog': p['catalog']})
            chat_entry('question', p['question'], inputId=p['inputId'], question='area', catalog=p['catalog'])
        elif kind in ("result-conflict", "input-conflict"):
            feed("ops", "ops:" + event["id"], {"eventType": kind, **{k: v for k, v in p.items() if k != "delegation"}, "at": event["createdAt"]})
            d = p.get("delegation") or {}
            chat_entry("notice", None, code=kind, requestId=d.get("requestId"), delegationId=d.get("id"), inputId=p.get("inputId"),
                       clientMessageId=p.get("clientMessageId"), detail={"conflictId": p["conflictId"], "class": p["class"]})
        elif kind == "request-revised":
            chat_entry("status", None, requestId=p["requestId"], status="revised", revision=p["revision"],
                       detail={"stoppedDelegations": p["stoppedDelegations"]})
        elif kind == "clarification-needed":
            chat_entry("question", None, inputId=p["inputId"], clientMessageId=p.get("clientMessageId"),
                       candidates=p["candidates"], question="relation")
        elif kind == "intent-plan":
            state("plan:" + p["requestId"], "plan", p)
            chat_entry("plan", None, **p)
        elif kind in ("request-created", "request-status", "request-cancelled"):
            state("request:" + p["request"]["id"], "request", p["request"])
            if kind == "request-cancelled":
                chat_entry("status", None, requestId=p["request"]["id"], status="cancelled")
        elif kind in ("conductor-created", "instance-waiting", "turn-started", "turn-ended"):
            state("conductor:" + p["conductor"]["id"], "conductor", {**p["conductor"], "lastTurnId": p.get("turnId")})
        elif kind == "owner-changed":
            chat_entry("status", None, requestId=p.get("requestId"), conductorId=p.get("conductorId") or p.get("toConductorId"),
                       status="owner-changed", detail={k: v for k, v in p.items()})
        elif kind == "conductor-reply":
            chat_entry("assistant", p["text"], requestId=p["requestId"], conductorId=p["conductorId"],
                       messageKey=p["messageKey"], chunk=p["chunk"], final=p["final"])
        elif kind == "conductor-question":
            chat_entry("question", p["text"], requestId=p["requestId"], conductorId=p["conductorId"], question="conductor", questionId=p.get("questionId"))
        elif kind in ("worker-observation", "workspace-status", "delegation-created", "delegation-waiting", "delegation-unblocked", "delegation-approved", "attempt-started", "attempt-retry",
                      "delegation-cancel-requested", "delegation-completed", "delegation-failed",
                      "delegation-cancelled", "worker-question", "resolver-engaged", "attempt-lease-expired"):
            d = p["delegation"]
            old = self.row(c, "SELECT payload FROM ui_state WHERE key=?", "worker:" + d["id"])
            previous = json.loads(old["payload"]) if old else {}
            wait = {"awaiting-approval": "approval", "ready": "dispatch", "dispatched": "worker-start",
                    "cancel-requested": "cancellation"}.get(d["status"])
            if kind == "worker-question":
                wait = "question"
                chat_entry("question", (p.get("question") or {}).get("text"), requestId=d["requestId"], delegationId=d["id"], conductorId=d["conductorId"], question="worker", detail=p.get("question"))
            if kind in ("delegation-waiting", "worker-observation"):
                wait = p["reason"]
            state("worker:" + d["id"], "worker", {**d, "progress": previous.get("progress") if kind != "attempt-retry" else None,
                                                  "waitReason": wait, "lastEvent": kind, "lastUpdateAt": event["createdAt"]})
            if kind in ("delegation-created", "delegation-approved", "delegation-completed", "delegation-failed",
                        "delegation-cancelled", "attempt-retry", "resolver-engaged"):
                chat_entry("status", None, requestId=d["requestId"], delegationId=d["id"], status=d["status"],
                           title=d["title"], version=d["version"], attemptCount=d["attemptCount"],
                           admission=d.get("admission"))
        elif kind == "attempt-progress":
            old = self.row(c, "SELECT payload FROM ui_state WHERE key=?", "worker:" + p["delegationId"])
            if old:
                current = json.loads(old["payload"])
                if current.get("attemptId") == p["attemptId"]:
                    state("worker:" + p["delegationId"], "worker", {**current, "progress": p["progress"], "waitReason": None,
                                                                    "lastEvent": kind, "lastUpdateAt": event["createdAt"]})
        elif kind in ("stale-owner-rejected", "command-rejected", "event-quarantined", "attempt-late-event",
                      "control-rejected", "turn-abandoned", "effect-outcome-unknown"):
            feed("ops", "ops:" + event["id"], {"eventType": kind, **p, "at": event["createdAt"]})
            if kind == "control-rejected":
                chat_entry("notice", None, code=p["reason"], commandId=p.get("commandId"), action=p.get("action"),
                           detail={k: p.get(k) for k in ("status", "version")})
        if kind in ('request-created', 'request-status', 'delegation-created', 'delegation-waiting', 'delegation-unblocked', 'attempt-started', 'delegation-completed', 'delegation-failed', 'delegation-cancelled', 'worker-question'):
            state('role-pools', 'role-pools', self.roles.projection(c))
        if kind in ('delegation-created', 'delegation-waiting', 'delegation-unblocked', 'attempt-started', 'attempt-retry',
                    'attempt-progress', 'delegation-completed', 'delegation-failed', 'delegation-cancelled', 'worker-question',
                    'resolver-engaged', 'attempt-lease-expired', 'conductor-created', 'owner-changed'):
            # Domain → one performer → current task → sessions; rebuilt from the ledger on every relevant event.
            state('performers', 'performers', self.performers.projection(c))
        return None

    # -- reads: snapshot, replay, metrics ------------------------------------------------
    def ui_snapshot(self, chat_id):
        c = self.connection()
        c.execute("BEGIN")
        try:
            cursor = c.execute("SELECT COALESCE(MAX(id), 0) FROM ui_feed WHERE chat_id=?", (chat_id,)).fetchone()[0]
            rows = [dict(r) for r in c.execute("SELECT key, kind, payload, version FROM ui_state WHERE chat_id=?", (chat_id,))]
            chat = [self.feed_row(dict(r)) for r in c.execute("SELECT * FROM ui_feed WHERE chat_id=? AND kind='chat' AND id<=?"
                                                             " ORDER BY id", (chat_id, cursor))]
            queue = self.queue_depths(c)
            logical = self.performers.conductor_view(c)
            role_pools = self.roles.projection(c)
            performers = self.performers.projection(c)
            employment = self.pool.configuration(c)
            members = [{'id': m['id'], 'role': m['role'], 'area': json.loads(m['area']), 'state': m['state'], 'lastUsedAt': m['last_used']}
                       for m in c.execute('SELECT * FROM pool_members ORDER BY role,id')]
        finally:
            c.execute("COMMIT")
        return {"rolePools": role_pools, "performers": performers, "logicalConductor": logical, "employment": employment, "poolMembers": members, "schemaVersion": SCHEMA_VERSION, "kind": "conductor-queue-snapshot", "chatId": chat_id, "cursor": cursor,
                "state": [{"key": r["key"], "kind": r["kind"], "version": r["version"], "payload": json.loads(r["payload"])}
                          for r in rows], "chat": chat, "queue": queue, "observedAt": iso(self.clock())}

    def ui_board(self):
        """Project-wide projection for the control center: every chat's conductors, requests and workers."""
        c = self.connection()
        c.execute("BEGIN")
        try:
            cursor = c.execute("SELECT COALESCE(MAX(id), 0) FROM ui_feed").fetchone()[0]
            rows = [dict(r) for r in c.execute("SELECT key, kind, payload, version FROM ui_state WHERE kind != 'input'")]
            queue = self.queue_depths(c)
            logical = self.performers.conductor_view(c)
            role_pools = self.roles.projection(c)
            performers = self.performers.projection(c)
            employment = self.pool.configuration(c)
            members = [{'id': m['id'], 'role': m['role'], 'area': json.loads(m['area']), 'state': m['state'], 'lastUsedAt': m['last_used']}
                       for m in c.execute('SELECT * FROM pool_members ORDER BY role,id')]
        finally:
            c.execute("COMMIT")
        return {"rolePools": role_pools, "performers": performers, "logicalConductor": logical, "employment": employment, "poolMembers": members, "schemaVersion": SCHEMA_VERSION, "kind": "conductor-queue-board", "cursor": cursor,
                "state": [{"key": r["key"], "kind": r["kind"], "version": r["version"], "payload": json.loads(r["payload"])}
                          for r in rows], "chat": [], "queue": queue, "observedAt": iso(self.clock())}

    def ui_replay(self, chat_id, after, *, coalesce=True):
        """Rows after a cursor; repeated state of one key collapses to its latest version."""
        c = self.connection()
        rows = [self.feed_row(dict(r)) for r in c.execute("SELECT * FROM ui_feed WHERE chat_id=? AND id>? ORDER BY id",
                                                         (chat_id, after))]
        if coalesce:
            last = {}
            for r in rows:
                if r["kind"] == "state" and r["version"] >= last.get(r["key"], (-1, 0))[0]:
                    last[r["key"]] = (r["version"], r["id"])
            rows = [r for r in rows if r["kind"] != "state" or last[r["key"]][1] == r["id"]]
        cursor = max([after] + [r["id"] for r in rows])
        return {"schemaVersion": SCHEMA_VERSION, "kind": "conductor-queue-replay", "chatId": chat_id, "after": after,
                "cursor": cursor, "entries": rows}

    def feed_since(self, after):
        c = self.connection()
        return [self.feed_row(dict(r)) for r in c.execute("SELECT * FROM ui_feed WHERE id>? ORDER BY id", (after,))]

    @staticmethod
    def feed_row(r):
        return {"id": r["id"], "chatId": r["chat_id"], "kind": r["kind"], "key": r["key"], "version": r["version"],
                "payload": json.loads(r["payload"]), "eventSeq": r["event_seq"], "eventAt": r["event_at"],
                "appliedAt": r["applied_at"]}

    def queue_depths(self, c):
        now = self.clock()
        result = {}
        for cls in CLASSES:
            count, oldest = c.execute("SELECT COUNT(*), MIN(accepted_at) FROM inputs WHERE status='pending' AND class=?",
                                      (cls,)).fetchone()
            result[cls] = {"depth": count, "oldestAgeMs": round((now - oldest) * 1000) if oldest else None}
        held = c.execute("SELECT COUNT(*) FROM inputs WHERE status='held'").fetchone()[0]
        mailbox = c.execute("SELECT COUNT(*), MIN(enqueued_at) FROM mailbox WHERE status='queued'").fetchone()
        result["held"] = {"depth": held}
        result["mailbox"] = {"depth": mailbox[0], "oldestAgeMs": round((now - mailbox[1]) * 1000) if mailbox[1] else None}
        result["deliveries"] = {name: c.execute("SELECT COUNT(*) FROM deliveries WHERE subscription=? AND status='ready'",
                                                (name,)).fetchone()[0] for name in SUBSCRIPTIONS}
        return result

    def metrics(self, chat_id=None):
        """Measured latencies in milliseconds from recorded timestamps; nothing is estimated."""
        c = self.connection()
        where, args = ("WHERE chat_id=?", (chat_id,)) if chat_id else ("", ())
        def summary(values):
            values = sorted(v * 1000 for v in values if v is not None and v >= 0)
            if not values:
                return {"count": 0}
            pick = lambda q: round(values[min(len(values) - 1, int(q * (len(values) - 1) + 0.5))], 2)
            return {"count": len(values), "p50": pick(0.5), "p95": pick(0.95), "max": round(values[-1], 2)}
        inputs = [dict(r) for r in c.execute("SELECT class, sent_at, accepted_at, routed_at FROM inputs " + where, args)]
        requests = [dict(r) for r in c.execute("SELECT received_at, first_response_at, final_at FROM requests " + where, args)]
        mailbox = [dict(r) for r in c.execute("SELECT kind, enqueued_at, delivered_at FROM mailbox WHERE delivered_at IS NOT NULL")]
        ui = [dict(r) for r in c.execute("SELECT event_at, applied_at FROM ui_feed " + where, args)]
        return {"schemaVersion": SCHEMA_VERSION, "kind": "conductor-queue-metrics", "unit": "ms",
                "accept": summary([i["accepted_at"] - i["sent_at"] for i in inputs if i["sent_at"]]),
                "routeDwell": {cls: summary([i["routed_at"] - i["accepted_at"] for i in inputs if i["class"] == cls
                                             and i["routed_at"]]) for cls in CLASSES},
                "conductorWait": summary([m["delivered_at"] - m["enqueued_at"] for m in mailbox]),
                "firstResponse": summary([r["first_response_at"] - r["received_at"] for r in requests if r["first_response_at"]]),
                "finalResponse": summary([r["final_at"] - r["received_at"] for r in requests if r["final_at"]]),
                "uiProjection": summary([u["applied_at"] - u["event_at"] for u in ui]),
                # Recovery and fencing observations (identifiers/codes only), counted per kind.
                "observations": {r[0]: r[1] for r in c.execute("SELECT kind, COUNT(*) FROM ops GROUP BY kind")},
                "queue": self.queue_depths(c), "observedAt": iso(self.clock())}
