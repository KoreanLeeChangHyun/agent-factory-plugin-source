"""Assignment: route each input to a request, conductor instance and delegation lifecycle.

A mixin of `conductor.queue.Store` (refactoring unit P4).
"""
from __future__ import annotations

import json
from contracts import status as run_status
from execution import handoff
from conductor import pool as conductor_pool
from storage.errors import ContractError
from conductor.queue.store import (
    CLASSES, WEIGHTS, POISON_ATTEMPTS, OPEN_REQUEST, DELEGATION_TERMINAL, ATTEMPT_TERMINAL, PERFORMER_ACTIONS,
    SimulatedCrash, digest, ident, require,
)


class Router:
    """Router pass, conversation routing, conductor instances, questions and the executor lifecycle."""

    # -- router ---------------------------------------------------------------
    def route_batch(self, weights=None):
        weights = weights or WEIGHTS
        handled = 0
        for cls in CLASSES:
            c = self.connection()
            ids = [r[0] for r in c.execute("SELECT id FROM inputs WHERE status='pending' AND class=? ORDER BY seq LIMIT ?",
                                           (cls, weights[cls]))]
            if not ids:
                continue
            if cls == "progress":
                handled += self.route_progress(ids)
            else:
                for iid in ids:
                    self.route_one(iid)
                    handled += 1
        return handled

    def route_one(self, iid):
        try:
            with self.tx() as c:
                inp = self.row(c, "SELECT * FROM inputs WHERE id=?", iid)
                if not inp or inp["status"] != "pending":
                    return
                payload = json.loads(inp["payload"])
                handler = {"conversation": self.route_conversation, "control": self.route_control,
                           "lifecycle": self.route_lifecycle}[inp["class"]]
                outcome = handler(c, inp, payload) or {}
                if inp['class'] == 'control' and payload.get('action') in ('hire-role','configure-area','configure-role','accept-area-task', *PERFORMER_ACTIONS):
                    self.event(c, inp['chat_id'], 'role-pool-control-result', {'commandId': payload['commandId'], 'outcome': outcome}, key='role-control:' + payload['commandId'])
                c.execute("UPDATE inputs SET status=?, routed_at=?, reason=?, request_id=COALESCE(?, request_id),"
                          " conductor_id=COALESCE(?, conductor_id) WHERE id=?",
                          (outcome.get("status", "processed"), self.clock(), outcome.get("reason"),
                           outcome.get("requestId"), outcome.get("conductorId"), iid))
        except ContractError as error:
            with self.tx() as c:
                inp = self.row(c, "SELECT chat_id, class, kind FROM inputs WHERE id=?", iid)
                c.execute("UPDATE inputs SET status='rejected', routed_at=?, reason=? WHERE id=?",
                          (self.clock(), error.code, iid))
                self.event(c, inp["chat_id"], "input-rejected", {"inputId": iid, "class": inp["class"],
                                                                 "kind": inp["kind"], "code": error.code,
                                                                 "message": error.message}, key="rejected:" + iid)
        except SimulatedCrash:
            raise
        except Exception as error:  # Poison input: isolate after bounded retries, keep the record.
            with self.tx() as c:
                inp = self.row(c, "SELECT chat_id, failures FROM inputs WHERE id=?", iid)
                failures = inp["failures"] + 1
                status = "quarantined" if failures >= POISON_ATTEMPTS else "pending"
                c.execute("UPDATE inputs SET failures=?, status=?, reason=? WHERE id=?",
                          (failures, status, type(error).__name__, iid))
                self.op(c, "input-failure", inputId=iid, error=type(error).__name__, failures=failures)
                if status == "quarantined":
                    self.event(c, inp["chat_id"], "input-quarantined", {"inputId": iid, "error": type(error).__name__},
                               key="quarantine:" + iid)

    def open_requests(self, c, chat_id):
        return [dict(r) for r in c.execute("SELECT * FROM requests WHERE chat_id=? AND status IN (%s) ORDER BY created_at"
                                           % ",".join("?" * len(OPEN_REQUEST)), (chat_id, *OPEN_REQUEST))]

    def route_conversation(self, c, inp, p):
        chat = inp["chat_id"]
        if p.get("requestId"):
            req = self.row(c, "SELECT * FROM requests WHERE id=? AND chat_id=?", p["requestId"], chat)
            require(req, "request_unknown", "Follow-up names an unknown request")
            require(req["status"] != "cancelled", "request_cancelled", "Start a new request after cancellation")
            if req["status"] == "completed":
                req = self.set_request(c, req, "accepted")
        else:
            opened = self.open_requests(c, chat)
            if p.get("relation") == "followup" and len(opened) == 1:
                req = opened[0]
            elif p.get("relation") == "new" or not opened:
                area = None
                if conductor_pool.enabled(self.policy(c, chat)):
                    try:
                        area = self.pool.area(p.get('area'))
                    except ContractError:
                        qid = self.question(c, None, None, 'area', 'Select a domain before hiring', 'input:' + inp['id'], input_id=inp['id'])
                        self.event(c, chat, 'area-question', {'inputId': inp['id'], 'clientMessageId': p.get('clientMessageId'),
                                   'questionId': qid, 'question': 'Select a domain before hiring', 'catalog': self.pool.catalog()}, key='area:' + inp['id'])
                        return {'status': 'held', 'reason': 'area-required'}
                req = self.create_request(c, chat, p["text"], {**inp, "areaSource": p.get("areaSource"), "processingChoice": p.get("processingChoice")}, area=area)
            else:
                # Ambiguous reference: never attribute arbitrarily. The input stays durable and visible.
                self.event(c, chat, "clarification-needed", {
                    "inputId": inp["id"], "clientMessageId": p.get("clientMessageId"),
                    "candidates": [{"requestId": r["id"], "title": r["title"], "status": r["status"],
                                    "version": r["version"]} for r in opened]}, key="clarify:" + inp["id"])
                return {"status": "held", "reason": "relation-ambiguous"}
        if conductor_pool.enabled(self.policy(c, chat)) and req['conductor_id']:
            current = self.row(c, 'SELECT * FROM conductors WHERE id=?', req['conductor_id'])
            if current['chat_id'] != chat:
                c.execute("UPDATE requests SET conductor_id='',owner_epoch=owner_epoch+1 WHERE id=?", (req['id'],))
                req = self.set_request(c, self.row(c, 'SELECT * FROM requests WHERE id=?', req['id']), 'queued-for-instance')
        if req["status"] == "decomposed":
            children = [dict(r) for r in c.execute("SELECT * FROM requests WHERE parent_id=?", (req["id"],))]
            self.event(c, chat, "clarification-needed", {"inputId": inp["id"], "clientMessageId": p.get("clientMessageId"),
                       "candidates": [{"requestId": r["id"], "title": r["title"], "status": r["status"], "version": r["version"]}
                                      for r in children]}, key="clarify:" + inp["id"])
            return {"status": "held", "reason": "intent-target-ambiguous"}
        if p.get('routingSource'):
            self.pool.decide(c, req['id'], 'assignment', {'inputId': inp['id'], 'requestId': req['id'], 'relation': p.get('relation')}, p['routingSource'], 'human', 'route:' + inp['id'])
        if p.get('requiredTasks'):
            self.responsibility.register(c, req['id'], p['requiredTasks'], 'input:' + inp['id'])
        instruction_id = self.responsibility.instruction(c, req['id'], p['text'], 'input:' + inp['id']) if p.get('requestId') or p.get('requiredTasks') or self.policy(c, chat)['conductor'] == 'managed' else None
        self.deliver_user(c, req, {
            "instructionId": instruction_id, "inputId": inp["id"], "text": p["text"], "clientMessageId": p.get("clientMessageId")},
            "input:" + inp["id"], mid="mb-" + inp["id"])
        self.event(c, chat, "input-routed", {"inputId": inp["id"], "clientMessageId": p.get("clientMessageId"),
                                             "requestId": req["id"], "conductorId": req["conductor_id"],
                                             "acceptedAt": inp["accepted_at"]}, key="routed:" + inp["id"])
        return {"status": "routed", "requestId": req["id"], "conductorId": req["conductor_id"]}

    def create_request(self, c, chat, text, inp, *, area=None, parent=None):
        conductor = self.pick_conductor(c, chat, area=area, parent=parent)
        now = self.clock()
        rid = ident("req")
        title = " ".join(text.split())
        title = title if len(title) <= 80 else title[:79] + "…"  # display label; the full text stays in the input
        c.execute("INSERT INTO requests(id, chat_id, conductor_id, owner_epoch, title, status, version, received_at,"
                  " created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                  (rid, chat, conductor["id"] if conductor else "", 1, title, "accepted" if conductor else "queued-for-instance", 1, inp["accepted_at"], now, now))
        self.record_revision(c, rid, "accepted", text, "input:" + inp["id"] if inp.get("id") else inp.get("areaSource") or "request:" + rid,
                             input_id=inp.get("id"))
        if area:
            self.pool.set_area(c, "request", rid, area)
            self.pool.decide(c, rid, "assignment", area, inp.get("areaSource") or "input:" + str(inp.get("id", rid)), "declared" if str(inp.get("areaSource", "")).startswith("turn:") else "human", "area")
        policy = self.policy(c, chat)
        self.pool.decide(c, rid, "authorization", {"approvalPolicy": policy["approvalPolicy"], "reference": policy["reference"]}, policy["reference"], "captured", "authorization")
        self.roles.capture(c, rid, area, inp.get("processingChoice"), "input:" + str(inp.get("id", rid)), profile=inp.get("requestProfile") or (policy.get("work") or {}).get("workProfile", "work"))
        req = self.row(c, "SELECT * FROM requests WHERE id=?", rid)
        self.event(c, chat, "request-created", {"request": self.public_request(req)}, key="request:" + rid)
        return req

    def pick_conductor(self, c, chat, *, area=None, parent=None):
        """Allocate or reuse a physical instance; every instance belongs to the same logical conductor."""
        if conductor_pool.enabled(self.policy(c, chat)):
            if not area:
                raise ContractError('area_required', 'Conductor instance needs a declared domain')
            self.refresh_instances(c)
            signature = conductor_pool.signature(self.policy(c, chat), "conductor")
            if parent:
                con = self.row(c, 'SELECT * FROM conductors WHERE id=?', parent['conductor_id'])
                owned = self.pool.get_area(c, 'conductor', con['id']) if con else None
                if owned and owned['domainId'] == area['domainId']:
                    return con  # Child planning shares the parent's physical instance at the next safe turn boundary.
            if self.pool.room(c, 'conductor', area):
                return None
            member = self.pool.idle(c, 'conductor', area, signature, chat_id=chat)
            if member:
                c.execute("UPDATE pool_members SET state='busy',last_used=? WHERE id=?", (self.clock(), member['id']))
                c.execute('UPDATE conductors SET chat_id=? WHERE id=?', (chat, member['id']))
                return self.row(c, 'SELECT * FROM conductors WHERE id=?', member['id'])
            if self.pool.room(c, 'conductor', area):
                return None
            retired = self.pool.idle(c, 'conductor', area, signature, retired=True, chat_id=chat)
            if retired:
                c.execute("UPDATE pool_members SET state='busy',last_used=? WHERE id=?", (self.clock(), retired['id']))
                c.execute('UPDATE conductors SET chat_id=? WHERE id=?', (chat, retired['id']))
                return self.row(c, 'SELECT * FROM conductors WHERE id=?', retired['id'])
        busy = {r["conductor_id"] for r in self.open_requests(c, chat)}
        for row in c.execute("SELECT * FROM conductors WHERE chat_id=? ORDER BY ordinal", (chat,)):
            if not area and row["id"] not in busy and row["status"] == "idle":
                return dict(row)
        ordinal = c.execute("SELECT COUNT(*) FROM conductors WHERE chat_id=?", (chat,)).fetchone()[0] + 1
        cid = ident("cond")
        policy = self.policy(c, chat)
        compaction = policy.get("compaction") or {}
        state = handoff.configure(sessions={"A": cid + "-A", "B": cid + "-B"},
                                  prepare_percent=compaction.get("preparePercent", 60),
                                  target_percent=compaction.get("targetPercent", 75),
                                  max_age_seconds=compaction.get("maxAgeSeconds", 300),
                                  references=["conductor-queue:" + cid])
        now = self.clock()
        c.execute("INSERT INTO conductors(id, chat_id, ordinal, status, handoff, created_at, updated_at)"
                  " VALUES(?,?,?,?,?,?,?)", (cid, chat, ordinal, "idle", json.dumps(state), now, now))
        if area:
            self.pool.set_area(c, 'conductor', cid, area)
            self.pool.member(c, cid, 'conductor', area, signature, 'busy')
        row = self.row(c, "SELECT * FROM conductors WHERE id=?", cid)
        self.event(c, chat, "conductor-created", {"conductor": self.public_conductor(row)}, key="conductor:" + cid)
        return row

    def refresh_instances(self, c):
        for member in list(c.execute("SELECT * FROM pool_members WHERE role='conductor' AND state='busy'")):
            con = self.row(c, 'SELECT * FROM conductors WHERE id=?', member['id'])
            busy = c.execute("SELECT COUNT(*) FROM requests WHERE conductor_id=? AND status IN ('accepted','planning','delegated','awaiting-synthesis','cancelling')", (member['id'],)).fetchone()[0]
            if con and con['status'] == 'idle' and not busy:
                c.execute("UPDATE pool_members SET state='idle',last_used=? WHERE id=?", (self.clock(), member['id']))

    def deliver_user(self, c, req, payload, source, *, mid=None):
        if not req['conductor_id']:
            previous = self.row(c, 'SELECT message FROM request_waits WHERE request_id=?', req['id'])
            messages = json.loads(previous['message']) if previous else []
            message = {'payload': payload, 'source': source, 'mid': mid}
            if not any(item['source'] == source for item in messages):
                messages.append(message)
            c.execute('INSERT OR REPLACE INTO request_waits VALUES(?,?)', (req['id'], json.dumps(messages)))
            return
        self.enqueue(c, req['conductor_id'], req['id'], 'user-message', payload, source, mid=mid)

    def schedule_instances(self):
        with self.tx() as c:
            self.refresh_instances(c)
            handled = self.pool.retire_idle(c)
            for wait in list(c.execute("SELECT w.* FROM request_waits w JOIN requests r ON r.id=w.request_id ORDER BY r.received_at,r.id")):
                req = self.row(c, 'SELECT * FROM requests WHERE id=?', wait['request_id'])
                if req['status'] == 'cancelled':
                    c.execute('DELETE FROM request_waits WHERE request_id=?', (req['id'],))
                    continue
                area = self.pool.get_area(c, 'request', req['id'])
                con = self.pick_conductor(c, req['chat_id'], area=area)
                if not con:
                    continue
                c.execute('UPDATE requests SET conductor_id=? WHERE id=?', (con['id'], req['id']))
                req = self.set_request(c, self.row(c, 'SELECT * FROM requests WHERE id=?', req['id']), 'accepted')
                for message in json.loads(wait['message']):
                    self.deliver_user(c, req, message['payload'], message['source'], mid=message['mid'])
                    if message['payload'].get('inputId'):
                        self.event(c, req['chat_id'], 'input-routed', {'inputId': message['payload']['inputId'], 'clientMessageId': message['payload'].get('clientMessageId'), 'requestId': req['id'], 'conductorId': con['id']})
                c.execute('DELETE FROM request_waits WHERE request_id=?', (req['id'],))
                handled += 1
            return handled

    def enqueue(self, c, conductor_id, request_id, kind, payload, source, *, mid=None):
        mid = mid or ident("mb")
        cur = c.execute("INSERT OR IGNORE INTO mailbox(id, conductor_id, request_id, kind, payload, status, enqueued_at,"
                        " source) VALUES(?,?,?,?,?,?,?,?)", (mid, conductor_id, request_id, kind,
                                                             json.dumps(payload, ensure_ascii=False), "queued",
                                                             self.clock(), source))
        if cur.rowcount:
            self.handoff_update(c, conductor_id, lambda s: handoff.transition(s, {
                "type": "event", "slot": s["owner"], "epoch": s["epoch"], "id": mid, "reference": "mailbox:" + mid,
                "kind": kind}))
        return mid

    def handoff_update(self, c, conductor_id, change):
        row = self.row(c, "SELECT handoff FROM conductors WHERE id=?", conductor_id)
        state = change(json.loads(row["handoff"]))
        c.execute("UPDATE conductors SET handoff=?, updated_at=? WHERE id=?", (json.dumps(state), self.clock(), conductor_id))
        return state

    def set_request(self, c, req, status, **extra):
        fields = {"status": status, "version": req["version"] + 1, "updated_at": self.clock(), **extra}
        c.execute("UPDATE requests SET %s WHERE id=?" % ", ".join(k + "=?" for k in fields), (*fields.values(), req["id"]))
        new = self.row(c, "SELECT * FROM requests WHERE id=?", req["id"])
        self.event(c, req["chat_id"], "request-status", {"request": self.public_request(new)})
        return new

    def set_delegation(self, c, d, status, **extra):
        fields = {"status": status, "version": d["version"] + 1, "updated_at": self.clock(), **extra}
        c.execute("UPDATE delegations SET %s WHERE id=?" % ", ".join(k + "=?" for k in fields), (*fields.values(), d["id"]))
        return self.row(c, "SELECT * FROM delegations WHERE id=?", d["id"])

    def question_view(self, row):
        stored = self.row(self.connection(), 'SELECT payload FROM question_details WHERE id=?', row['id'])
        return {**json.loads(stored['payload'] if stored else '{}'), 'id': row['id'], 'requestId': row['request_id'], 'inputId': row['input_id'], 'delegationId': row['delegation_id'],
                'logicalConductorId': 'logical-conductor', 'conductorInstanceId': row['conductor_id'],
                'slot': row['slot'], 'epoch': row['epoch'], 'kind': row['kind'], 'state': row['state'], 'text': row['text'], 'source': row['source']}

    def question(self, c, request_id, conductor_id, kind, text, source, *, input_id=None, delegation_id=None, details=None):
        qid = 'question-' + digest([request_id, input_id, delegation_id, source])[:24]
        con = self.row(c, 'SELECT * FROM conductors WHERE id=?', conductor_id) if conductor_id else None
        state = json.loads(con['handoff']) if con else {}
        c.execute('INSERT OR IGNORE INTO questions VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                  (qid, request_id, input_id, delegation_id, conductor_id, state.get('owner'), state.get('epoch'), kind, 'pending', text, source))
        if details:
            kept = {k: details.get(k) for k in ('decisionKind', 'decisionScope', 'reason', 'impact', 'alternatives', 'recommendation', 'decision', 'target')}
            c.execute('INSERT OR IGNORE INTO question_details VALUES(?,?)', (qid, json.dumps(kept)))
        # Values are structural identity and actual text; no question merging or output ordering here.
        row = self.row(c, 'SELECT * FROM questions WHERE id=?', qid)
        self.event(c, con['chat_id'] if con else self.row(c, 'SELECT chat_id FROM inputs WHERE id=?', input_id)['chat_id'],
                   'question-state', {'question': row})
        return qid

    def answer_question(self, c, qid, source):
        row = self.row(c, "SELECT * FROM questions WHERE id=? AND state='pending'", qid)
        require(row, 'question_unknown', 'Select the current pending question')
        c.execute("UPDATE questions SET state='answered' WHERE id=?", (qid,))
        chat = self.row(c, 'SELECT chat_id FROM requests WHERE id=?', row['request_id']) if row['request_id'] else self.row(c, 'SELECT chat_id FROM inputs WHERE id=?', row['input_id'])
        self.event(c, chat['chat_id'], 'question-state', {'question': self.row(c, 'SELECT * FROM questions WHERE id=?', qid), 'answerSource': source})

    def close_questions(self, c, request_id, status, *, delegation_id=None, kind=None):
        for row in list(c.execute("SELECT * FROM questions WHERE request_id=? AND state='pending'", (request_id,))):
            if delegation_id is not None and row['delegation_id'] != delegation_id:
                continue
            if kind is not None and row['kind'] != kind:
                continue
            c.execute('UPDATE questions SET state=? WHERE id=?', (status, row['id']))
            chat = self.row(c, 'SELECT chat_id FROM requests WHERE id=?', request_id)['chat_id']
            self.event(c, chat, 'question-state', {'question': self.row(c, 'SELECT * FROM questions WHERE id=?', row['id'])})

    # -- executor lifecycle -------------------------------------------------------
    def route_lifecycle(self, c, inp, p):
        d = self.row(c, "SELECT * FROM delegations WHERE id=? AND chat_id=?", p["delegationId"], inp["chat_id"])
        a = self.row(c, "SELECT * FROM attempts WHERE id=?", p["attemptId"])
        require(d and a and a["delegation_id"] == d["id"], "attempt_unknown", "Event names an unknown attempt")
        kind, now = p["kind"], self.clock()
        status = {"started": "running", "completed": "completed", "failed": "failed", "cancelled": "cancelled"}.get(kind)
        fenced = self.performers.fence_event(c, d, a, p) if a["id"] == d["attempt_id"] else None
        if fenced:
            # A lost lease or an older owner epoch keeps its record but never decides the attempt or task result.
            self.event(c, d["chat_id"], "attempt-late-event", {"delegationId": d["id"], "attemptId": a["id"],
                                                               "currentAttemptId": d["attempt_id"], "kind": kind,
                                                               "reason": fenced})
            self.op(c, "late-attempt-event", delegationId=d["id"], attemptId=a["id"], eventKind=kind, reason=fenced)
            return {"status": "processed", "reason": fenced, "requestId": d["request_id"]}
        if status and a["status"] not in ATTEMPT_TERMINAL:
            c.execute("UPDATE attempts SET status=?, started_at=COALESCE(started_at, ?), ended_at=?, error=?, updated_at=?"
                      " WHERE id=?", (status, now, now if status in ATTEMPT_TERMINAL else None,
                                      json.dumps(p.get("error")) if p.get("error") else None, now, a["id"]))
        if a["id"] != d["attempt_id"]:
            # A late event of a superseded attempt is kept but cannot overwrite the current attempt.
            self.event(c, d["chat_id"], "attempt-late-event", {"delegationId": d["id"], "attemptId": a["id"],
                                                               "currentAttemptId": d["attempt_id"], "kind": kind})
            self.op(c, "late-attempt-event", delegationId=d["id"], attemptId=a["id"], eventKind=kind)
            return {"status": "processed", "reason": "stale-attempt", "requestId": d["request_id"]}
        if d["status"] in DELEGATION_TERMINAL:
            return {"status": "processed", "reason": "already-terminal", "requestId": d["request_id"]}
        self.performers.touch(c, a["id"])
        if kind == "started":
            if d["status"] in ("ready", "dispatched"):
                d = self.set_delegation(c, d, "running")
            self.event(c, d["chat_id"], "attempt-started", {"delegation": self.public_delegation(c, d)})
        elif kind == "question":
            qid = self.question(c, d['request_id'], d['conductor_id'], 'worker', (p.get('question') or {}).get('text'),
                                'worker:' + p['workerEventId'], delegation_id=d['id'], details=p.get('question'))
            question = p.get('question') or {}
            if question.get('decisionKind') == 'approval' and question.get('decisionScope') == 'task-execution' and self.policy(c, d['chat_id'])['approvalPolicy'] == 'bypass':
                retries = c.execute("SELECT COUNT(*) FROM fixed_decisions WHERE request_id=? AND kind='captured-authorization-resume'", (d['request_id'],)).fetchone()[0]
                if retries < int(self.policy(c, d['chat_id']).get('maxAttempts', 2)):
                    self.answer_question(c, qid, 'captured-task-policy')
                    self.pool.decide(c, d['request_id'], 'captured-authorization-resume', {'questionId': qid}, self.policy(c, d['chat_id'])['reference'], 'captured', qid)
                    self.event(c, d['chat_id'], 'worker-answer', {'delegation': self.public_delegation(c, d), 'text': 'Continue the already authorized bounded task under the captured bypass policy. Preserve credentials, scope and permissions.', 'commandId': 'captured-' + qid}, key='captured-' + qid)
                    return {'status': 'processed', 'reason': 'captured-policy-resume', 'requestId': d['request_id']}
            d = self.set_delegation(c, d, "awaiting-answer")
            self.event(c, d["chat_id"], "worker-question", {"delegation": self.public_delegation(c, d),
                                                            "question": {**(p.get("question") or {}), "questionId": qid}})
        elif kind == "completed":
            # Completion that wins a race with cancellation stays completed; cancelRequested records the race.
            d = self.set_delegation(c, d, "completed", result=json.dumps(p.get("result"), ensure_ascii=False))
            self.event(c, d["chat_id"], "delegation-completed", {"delegation": self.public_delegation(c, d)})
        elif kind == "cancelled":
            d = self.set_delegation(c, d, "cancelled")
            self.event(c, d["chat_id"], "delegation-cancelled", {"delegation": self.public_delegation(c, d)})
        else:
            error = p.get("error") or {}
            if error.get("retryable") and not d["cancel_requested"] and d["attempt_count"] < d["max_attempts"]:
                aid = ident("att")
                c.execute("INSERT INTO attempts(id, delegation_id, number, status, backend, created_at, updated_at)"
                          " VALUES(?,?,?,?,?,?,?)", (aid, d["id"], d["attempt_count"] + 1, "pending", a["backend"], now, now))
                previous = self.performers.binding(c, a["id"])
                self.performers.bind(c, d, aid, tier=previous["tier"] if previous else "expert",
                                     not_before=self.performers.retry_attempt(c, d, d["attempt_count"] + 1),
                                     handoff_id=previous["handoff_id"] if previous else None)
                d = self.set_delegation(c, d, "dispatched", attempt_id=aid, attempt_count=d["attempt_count"] + 1,
                                        error=json.dumps(error, ensure_ascii=False))
                self.event(c, d["chat_id"], "attempt-retry", {"delegation": self.public_delegation(c, d),
                                                              "previousAttemptId": a["id"], "error": error})
            elif self.performers.exhausted(c, d, self.row(c, "SELECT * FROM attempts WHERE id=?", a["id"]), error):
                self.pool.release_worker(c, a["id"])
                self.performers.settle(c, d, a, "failed-escalated")
                self.settle_request(c, d["request_id"])
                return {"status": "processed", "reason": "resolver-engaged", "requestId": d["request_id"]}
            else:
                d = self.set_delegation(c, d, "failed", error=json.dumps(error, ensure_ascii=False))
                self.event(c, d["chat_id"], "delegation-failed", {"delegation": self.public_delegation(c, d)})
                if error.get("retryable") and not d["cancel_requested"]:
                    self.performers.dead_letter(c, "delegation", d["id"], "retries-exhausted", {"attemptId": a["id"], "error": error})
        if kind in run_status.OUTCOMES:
            self.close_questions(c, d['request_id'], 'closed-' + kind, delegation_id=d['id'])
            self.pool.release_worker(c, a['id'])
            self.performers.settle(c, d, a, kind if d['attempt_id'] == a['id'] else 'superseded')
        self.settle_request(c, d["request_id"])
        return {"status": "processed", "requestId": d["request_id"]}

    def route_progress(self, ids):
        """Coalesce a burst per attempt: every raw input stays recorded, the latest drives the projection."""
        with self.tx() as c:
            rows = [dict(r) for r in c.execute("SELECT * FROM inputs WHERE id IN (%s) AND status='pending' ORDER BY seq"
                                               % ",".join("?" * len(ids)), ids)]
            latest = {}
            for row in rows:
                latest[json.loads(row["payload"])["attemptId"]] = row
            now = self.clock()
            for row in rows:
                p = json.loads(row["payload"])
                if latest[p["attemptId"]] is not row:
                    c.execute("UPDATE inputs SET status='processed', routed_at=?, reason='coalesced' WHERE id=?", (now, row["id"]))
                    continue
                a = self.row(c, "SELECT * FROM attempts WHERE id=?", p["attemptId"])
                d = self.row(c, "SELECT * FROM delegations WHERE id=?", p["delegationId"])
                reason = None
                if not a or not d or a["delegation_id"] != d["id"]:
                    reason = "attempt-unknown"
                elif a["id"] != d["attempt_id"] or d["status"] in DELEGATION_TERMINAL or a["status"] in ATTEMPT_TERMINAL:
                    reason = "stale-attempt"
                else:
                    progress = {"step": p.get("step"), "detail": p.get("detail"), "at": now, "sentAt": p.get("sentAt"), "source": p.get("source")}
                    if type(p.get("completed")) is int and type(p.get("total")) is int and 0 <= p["completed"] <= p["total"]:
                        progress.update(completed=p["completed"], total=p["total"])  # numeric only when measured
                    c.execute("UPDATE attempts SET progress=?, updated_at=? WHERE id=?",
                              (json.dumps(progress, ensure_ascii=False), now, a["id"]))
                    self.performers.touch(c, a["id"])
                    self.event(c, d["chat_id"], "attempt-progress", {"delegationId": d["id"], "attemptId": a["id"],
                                                                     "progress": progress})
                c.execute("UPDATE inputs SET status='processed', routed_at=?, reason=? WHERE id=?", (now, reason, row["id"]))
        return len(rows)

    def settle_request(self, c, request_id):
        req = self.row(c, "SELECT * FROM requests WHERE id=?", request_id)
        rows = [r["status"] for r in c.execute("SELECT status FROM delegations WHERE request_id=?", (request_id,))]
        children = [r['status'] for r in c.execute('SELECT status FROM requests WHERE parent_id=?', (request_id,))]
        if any(s not in DELEGATION_TERMINAL for s in rows) or any(s not in run_status.CLOSED for s in children):
            return req
        if not rows and not children and req['status'] != 'cancelling':
            return req
        if req["status"] == "cancelling":
            req = self.set_request(c, req, "cancelled", final_at=self.clock())
            self.close_questions(c, req["id"], "cancelled")
            self.event(c, req["chat_id"], "request-cancelled", {"request": self.public_request(req)})
            self.notify_parent(c, req)
            if req.get('parent_id'):
                self.settle_request(c, req['parent_id'])
        elif req["status"] in ("delegated", "planning", "accepted"):
            req = self.set_request(c, req, "awaiting-synthesis")
        return req
