"""Conductor turns: fenced write sinks, commands, compaction, checkpoints and recovery.

A mixin of `conductor.queue.Store` (refactoring unit P4).
"""
from __future__ import annotations

import json
from contracts import status as run_status
from execution import handoff
from conductor import intents, pool as conductor_pool
from storage.errors import ContractError
from conductor.queue.store import POISON_ATTEMPTS, DELEGATION_TERMINAL, StaleOwner, digest, ident, iso, require


class Turns:
    """Conductor turns with fenced write sinks, and recovery of abandoned turns."""

    # -- conductor turns (fenced write sinks) -------------------------------------
    def begin_turn(self, conductor_id):
        """Safe processing boundary: the queued mailbox at turn start becomes this turn's input."""
        with self.tx() as c:
            con = self.row(c, "SELECT * FROM conductors WHERE id=?", conductor_id)
            if not con or con["status"] != "idle":
                return None
            items = [dict(r) for r in c.execute("SELECT * FROM mailbox WHERE conductor_id=? AND status='queued' ORDER BY seq",
                                                (conductor_id,))]
            if not items:
                return None
            member = self.row(c, 'SELECT * FROM pool_members WHERE id=?', conductor_id)
            if member:
                # Every turn is admitted against the concurrent-turn limit, including turns of an instance that already
                # owns open requests; the instance keeps its mailbox and simply starts at the next free slot.
                reason = self.pool.room(c, 'conductor', json.loads(member['area']), excluding=conductor_id)
                if reason:
                    old = self.row(c, 'SELECT reason FROM instance_waits WHERE conductor_id=?', conductor_id)
                    if not old or old['reason'] != reason:
                        c.execute('INSERT OR REPLACE INTO instance_waits VALUES(?,?)', (conductor_id, reason))
                        self.event(c, con['chat_id'], 'instance-waiting', {'conductor': self.public_conductor(con)})
                    return None
                c.execute("UPDATE pool_members SET state='busy',last_used=? WHERE id=?", (self.clock(), conductor_id))
                if old_wait := self.row(c, 'SELECT reason FROM instance_waits WHERE conductor_id=?', conductor_id):
                    self.op(c, 'conductor-turn-admitted', conductorId=conductor_id, waited=old_wait['reason'])
            c.execute('DELETE FROM instance_waits WHERE conductor_id=?', (conductor_id,))
            tid, now = ident("turn"), self.clock()
            state = self.handoff_update(c, conductor_id, lambda s: handoff.transition(s, {
                "type": "turn-start", "slot": s["owner"], "epoch": s["epoch"], "id": tid}))
            c.execute("UPDATE conductors SET status='busy', turn_id=?, turn_started_at=? WHERE id=?", (tid, now, conductor_id))
            c.execute("UPDATE mailbox SET status='delivered', turn_id=?, delivered_at=? WHERE conductor_id=? AND status='queued'"
                      " AND seq<=?", (tid, now, conductor_id, items[-1]["seq"]))
            requests = {}
            for item in items:
                if item["request_id"] and item["request_id"] not in requests:
                    req = self.row(c, "SELECT * FROM requests WHERE id=?", item["request_id"])
                    if req["status"] == "accepted":
                        req = self.set_request(c, req, "planning")
                    requests[req["id"]] = req
            con = self.row(c, "SELECT * FROM conductors WHERE id=?", conductor_id)
            self.event(c, con["chat_id"], "turn-started", {"conductor": self.public_conductor(con), "turnId": tid,
                                                           "items": len(items)})
            context = {"conductorId": conductor_id, "chatId": con["chat_id"], "slot": state["owner"],
                       "epoch": state["epoch"], "turnId": tid, "checkpoint": json.loads(con["checkpoint"] or "null"),
                       "items": [{**{k: item[k] for k in ("id", "kind", "request_id")}, "payload": json.loads(item["payload"])}
                                 for item in items],
                       "requests": {rid: {**self.public_request(req), "delegations": self.request_delegations(c, rid)}
                                    for rid, req in requests.items()},
                       "responsibility": {rid: self.responsibility.view(c, rid) for rid in requests},
                       "fixedDecisions": [decision for rid in requests for decision in self.pool.decisions(c, rid)],
                       "areaCatalog": self.pool.catalog(),
                       "area": self.pool.get_area(c, 'conductor', conductor_id),
                       "logicalConductorId": 'logical-conductor',
                       "pendingQuestions": [self.question_view(q) for q in c.execute("SELECT * FROM questions WHERE conductor_id=? AND state='pending'", (conductor_id,))],
                       "policy": self.policy(c, con["chat_id"]),
                       "children": {rid: [self.public_request(dict(r)) for r in c.execute("SELECT * FROM requests WHERE parent_id=?", (rid,))] for rid in requests}}
        return context

    def request_delegations(self, c, request_id):
        return [self.public_delegation(c, dict(r)) for r in
                c.execute("SELECT * FROM delegations WHERE request_id=? ORDER BY created_at", (request_id,))]

    def fence(self, c, token, request_id=None, *, turn=True):
        con = self.row(c, "SELECT * FROM conductors WHERE id=?", token.get("conductorId"))
        state = json.loads(con["handoff"]) if con else None
        if not con or not handoff.authorized(state, token.get("slot"), token.get("epoch")):
            raise StaleOwner("Conductor slot/epoch is no longer the owner")
        if turn and con["turn_id"] != token.get("turnId"):
            raise StaleOwner("Turn is no longer active for this conductor")
        if request_id:
            req = self.row(c, "SELECT * FROM requests WHERE id=?", request_id)
            if not req or req["conductor_id"] != con["id"]:
                raise StaleOwner("Request is owned by another conductor")
            return con, req
        return con, None

    def rejected(self, token, error, kind, request_id=None, c=None):
        if c is None:
            with self.tx() as c:
                return self.rejected(token, error, kind, request_id, c)
        con = self.row(c, "SELECT chat_id FROM conductors WHERE id=?", token.get("conductorId"))
        stale = isinstance(error, StaleOwner)
        self.event(c, con["chat_id"] if con else None, "stale-owner-rejected" if stale else "command-rejected", {
            "conductorId": token.get("conductorId"), "slot": token.get("slot"), "epoch": token.get("epoch"),
            "turnId": token.get("turnId"), "write": kind, "requestId": request_id, "code": error.code,
            "reason": error.message})
        if not stale and request_id and error.code in ('scope_required', 'area_required', 'role_settings_required', 'role_permission_invalid'):
            req = self.row(c, 'SELECT * FROM requests WHERE id=?', request_id)
            if req:
                qid = self.question(c, request_id, token['conductorId'], 'declaration', error.message, 'rejected:' + str(token.get('turnId')) + ':' + error.code)
                self.event(c, con['chat_id'], 'conductor-question', {'requestId': request_id, 'conductorId': token['conductorId'], 'text': error.message, 'questionId': qid, 'code': error.code})
        self.op(c, "stale-owner-rejected" if stale else "command-rejected", conductorId=token.get("conductorId"),
                write=kind, requestId=request_id, code=error.code)

    def stream(self, token, request_id, text, message_key):
        """One fenced stream chunk of a conductor answer."""
        try:
            with self.tx() as c:
                con, req = self.fence(c, token, request_id)
                if req["first_response_at"] is None:
                    c.execute("UPDATE requests SET first_response_at=? WHERE id=?", (self.clock(), req["id"]))
                self.event(c, con["chat_id"], "conductor-reply", {
                    "requestId": req["id"], "conductorId": con["id"], "messageKey": message_key, "text": text,
                    "chunk": True, "final": False, "epoch": token["epoch"], "slot": token["slot"]})
        except StaleOwner as error:
            self.rejected(token, error, "stream-chunk", request_id)
            raise

    def end_turn(self, token, commands, usage=None):
        """Apply the turn's commands atomically; any stale owner token rejects the whole result."""
        try:
            with self.tx() as c:
                con, _ = self.fence(c, token)
                applied = []
                for command in commands:
                    # Each command is its own savepoint: a stale or invalid write is rejected and recorded
                    # without discarding the conductor's other legitimate results or wedging the turn.
                    c.execute("SAVEPOINT cmd")
                    try:
                        applied.append(self.apply_command(c, token, con, command))
                        c.execute("RELEASE cmd")
                    except ContractError as error:
                        c.execute("ROLLBACK TO cmd")
                        c.execute("RELEASE cmd")
                        self.rejected(token, error, command.get("type") or "command", command.get("requestId"), c)
                        applied.append({"type": command.get("type"), "requestId": command.get("requestId"),
                                        "rejected": error.code})
                now = self.clock()
                c.execute("UPDATE mailbox SET status='processed', processed_at=? WHERE turn_id=? AND status='delivered'",
                          (now, token["turnId"]))
                for item in c.execute("SELECT id FROM mailbox WHERE turn_id=? AND status='processed'", (token["turnId"],)):
                    self.handoff_update(c, con["id"], lambda s, i=item["id"]: handoff.transition(s, {
                        "type": "processed", "slot": token["slot"], "epoch": token["epoch"], "id": i}))
                state = self.handoff_update(c, con["id"], lambda s: handoff.transition(s, {
                    "type": "turn-end", "slot": token["slot"], "epoch": token["epoch"], "id": token["turnId"]}))
                c.execute("UPDATE conductors SET status='idle', turn_id=NULL, turn_started_at=NULL, usage=? WHERE id=?",
                          (json.dumps(usage) if usage else con["usage"], con["id"]))
                switched = self.compaction(c, con["id"], token, usage, state) if usage else None
                con = self.row(c, "SELECT * FROM conductors WHERE id=?", con["id"])
                self.event(c, con["chat_id"], "turn-ended", {"conductor": self.public_conductor(con), "turnId": token["turnId"],
                                                             "commands": len(applied), "switched": switched})
                return {"applied": applied, "switched": switched}
        except StaleOwner as error:
            self.rejected(token, error, "turn-result")
            raise

    def apply_command(self, c, token, con, command):
        kind, request_id = command.get("type"), command.get("requestId")
        _, req = self.fence(c, token, request_id)
        now = self.clock()
        if kind == 'register-required':
            return self.responsibility.register(c, req['id'], command.get('tasks'), 'turn:' + token['turnId'])
        if kind == 'ack-instruction':
            self.responsibility.acknowledge(c, req['id'], command.get('instructionId'), command.get('taskIds'), command.get('evidence'))
            return {'type': kind}
        if kind == "split":
            require(req["status"] in ("accepted", "planning"), "intent_plan_invalid", "Split only an unstarted request")
            require(not self.request_delegations(c, req["id"]), "intent_plan_invalid", "Do not split work already delegated")
            plan = intents.validate(command.get("intents"))
            if conductor_pool.enabled(self.policy(c, con['chat_id'])):
                for item in plan:
                    item['spec']['area'] = self.pool.area(item['spec'].get('area') or self.pool.get_area(c, 'request', req['id']))
                for item in plan:
                    area = item['spec']['area']
                    rule = self.pool.rule(c, 'worker', area)
                    same_domain = sum(other['spec']['area']['domainId'] == area['domainId'] for other in plan)
                    if rule['domainLimit'] == 1 and same_domain > 1:
                        item['parallelCandidate'] = False
                        item['admissionReason'] = 'employment-policy'

            children = {}
            for item in plan:
                child = self.create_request(c, con["chat_id"], item["title"], {"accepted_at": req["received_at"], "areaSource": "turn:" + token["turnId"]}, area=self.pool.area(item["spec"].get("area") or self.pool.get_area(c, "request", req["id"])) if conductor_pool.enabled(self.policy(c, con["chat_id"])) else None, parent=req)
                children[item["key"]] = child
                c.execute("UPDATE requests SET parent_id=? WHERE id=?", (req["id"], child["id"]))
            for item in plan:
                child = children[item["key"]]
                item = {**item, "requestId": child["id"], "dependencies": [children[k]["id"] for k in item["dependsOn"]]}
                c.execute("INSERT INTO request_intents VALUES(?,?,?)", (child["id"], req["id"], json.dumps(item, ensure_ascii=False)))
                self.event(c, con["chat_id"], "request-status", {"request": self.public_request(self.row(c, "SELECT * FROM requests WHERE id=?", child["id"]))})
                self.deliver_user(c, child, {"text": item["spec"]["goal"], "intent": item}, "intent:" + child["id"])
            payload = {"requestId": req["id"], "count": len(plan), "intents": [self.public_request(self.row(c, "SELECT * FROM requests WHERE id=?", ch["id"]))["intent"] for ch in children.values()]}
            c.execute("INSERT INTO intent_plans VALUES(?,?)", (req["id"], json.dumps(payload, ensure_ascii=False)))
            self.set_request(c, req, "decomposed")
            self.event(c, con["chat_id"], "intent-plan", payload)
            return {"type": kind, **payload}
        if kind == "reply":
            final = bool(command.get("final"))
            if final:
                require(req["status"] not in run_status.CLOSED, "request_terminal", "Request already ended")
                open_count = c.execute("SELECT COUNT(*) FROM delegations WHERE request_id=? AND status NOT IN (?,?,?)",
                                       (req["id"], *DELEGATION_TERMINAL)).fetchone()[0]
                open_count += c.execute("SELECT COUNT(*) FROM requests WHERE parent_id=? AND status NOT IN ('completed','cancelled')", (req["id"],)).fetchone()[0]
                require(open_count == 0, "delegations_open", "Final answer waits for open delegations")
                require(c.execute("SELECT COUNT(*) FROM questions WHERE request_id=? AND state='pending'", (req['id'],)).fetchone()[0] == 0,
                        'questions_open', 'Final answer waits for pending Human questions')
                self.responsibility.reconcile(c)
                require(not self.responsibility.blockers(c, req['id']), 'responsibility_open', 'Final answer waits for required work, instructions and exact completion receipts')
                for delegation in c.execute('SELECT * FROM delegations WHERE request_id=?', (req['id'],)):
                    spec = json.loads(delegation['spec'])
                    if spec.get('taskMode') == 'work-verification':
                        result = json.loads(delegation['result'] or '{}')
                        observed = self.roles.task(c, dict(delegation))
                        require(result.get('verificationState') == 'pass' and observed['verificationState'] == 'pass' and result.get('binding') == observed['binding']
                                or result.get('verificationState') == 'skipped-by-human' and (result.get('binding') or {}).get('humanSkip'),
                                'verification_open', 'Final answer waits for an exact validated Verification receipt or recorded Human skip')
            if req["first_response_at"] is None:
                c.execute("UPDATE requests SET first_response_at=? WHERE id=?", (now, req["id"]))
                if not final:
                    self.event(c, con["chat_id"], "request-status", {"request": self.public_request(
                        self.row(c, "SELECT * FROM requests WHERE id=?", req["id"]))})
            self.event(c, con["chat_id"], "conductor-reply", {
                "requestId": req["id"], "conductorId": con["id"], "messageKey": command.get("messageKey") or ident("msg"),
                "text": command.get("text", ""), "chunk": False, "final": final, "epoch": token["epoch"],
                "slot": token["slot"]})
            if final and req["status"] != "cancelling":
                self.set_request(c, self.row(c, "SELECT * FROM requests WHERE id=?", req["id"]), "completed", final_at=now)
                self.notify_parent(c, req)
            return {"type": kind, "requestId": req["id"], "final": final}
        if kind == "delegate":
            require(req["status"] in ("planning", "delegated", "awaiting-synthesis", "accepted"), "request_terminal",
                    "Delegation needs an open request")
            spec = command.get("spec") or {}
            owned = self.row(c, "SELECT payload FROM request_intents WHERE request_id=?", req["id"])
            if owned:
                # The child conductor cannot widen the committed write/resource/isolation plan.
                intent = json.loads(owned["payload"])
                spec = {**spec, **intent["spec"], "dependencies": intent["dependencies"]}

            require(isinstance(command.get("title"), str) and command["title"].strip(), "delegation_invalid", "Title required")
            policy = self.policy(c, con["chat_id"])
            if policy.get('workIsolation'):
                require((spec.get('workspace') or {}).get('mode') in ('code', 'read-only'), 'task_workspace_required', 'Work isolation requires code or read-only workspace')
            area = None
            if conductor_pool.enabled(policy):
                area = self.pool.area(spec.get('area') or self.pool.get_area(c, 'request', req['id']))
                spec['area'] = area
            require('writeScope' in spec, 'scope_required', 'Declare write paths')
            spec = self.roles.freeze(c, req, spec, area, policy)
            intents.scope_paths(spec['writeScope'])
            self.close_questions(c, req['id'], 'resolved-by-declaration', kind='declaration')
            did, aid = ident("del"), ident("att")
            spec = {**spec, "correlation": self.correlation(c, req, token, did)}
            status = "awaiting-approval" if policy["approvalPolicy"] == "required" else "ready"
            c.execute("INSERT INTO delegations(id, request_id, chat_id, conductor_id, title, spec, status, version, attempt_id,"
                      " attempt_count, max_attempts, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (did, req["id"], con["chat_id"], con["id"], command["title"], json.dumps(spec, ensure_ascii=False),
                       status, 1, aid, 1, int(policy.get("maxAttempts", 2)), now, now))
            c.execute("INSERT INTO attempts(id, delegation_id, number, status, backend, created_at, updated_at)"
                      " VALUES(?,?,?,?,?,?,?)", (aid, did, 1, "pending", policy["executor"], now, now))
            if command.get('obligationId'):
                self.responsibility.bind(c, req['id'], command['obligationId'], did)
            elif policy['executor'] == 'managed':
                registered = self.responsibility.register(c, req['id'], [{'key': 'delegation:' + did, 'title': command['title'], 'spec': spec}], 'turn:' + token['turnId'])
                automatic_id = 'required-' + digest([req['id'], 'delegation:' + did])[:24]
                automatic = next(t for t in registered['tasks'] if t['id'] == automatic_id)
                self.responsibility.bind(c, req['id'], automatic['id'], did)
            if area:
                self.pool.set_area(c, 'delegation', did, area)
            self.pool.decide(c, req['id'], 'scope', {'delegationId': did, 'writeScope': spec['writeScope'], 'area': area}, 'turn:' + token['turnId'], 'declared', did)
            d = self.row(c, "SELECT * FROM delegations WHERE id=?", did)
            # Serialized assignment record (deciding conductor session, epoch, turn) and the task's owner epoch.
            self.performers.register_task(c, d, token, command.get("assignmentKey"))
            self.performers.bind(c, d, aid)
            self.event(c, con["chat_id"], "delegation-created", {"delegation": self.public_delegation(c, d)})
            if req["status"] in ("planning", "accepted", "awaiting-synthesis"):
                self.set_request(c, req, "delegated")
            return {"type": kind, "requestId": req["id"], "delegationId": did, "status": status}
        if kind == "escalate":
            d = self.row(c, "SELECT * FROM delegations WHERE id=? AND request_id=?", command.get("delegationId"), req["id"])
            require(d is not None, "delegation_unknown", "Escalate a delegation of this request")
            require(self.performers.settings(c)["resolverAuto"] == "conductor-may-engage", "resolver_auto_disabled",
                    "Only the Human engages the resolver under the current policy; ask instead")
            return {"type": kind, "requestId": req["id"],
                    **self.performers.escalate(c, d, command.get("reason") or "", "conductor", "turn:" + token["turnId"])}
        if kind == "ask":
            qid = self.question(c, req['id'], con['id'], 'conductor', command.get('text', ''), 'turn:' + token['turnId'] + ':' + digest(command), details=command)
            self.event(c, con["chat_id"], "conductor-question", {"requestId": req["id"], "conductorId": con["id"],
                                                                 "text": command.get("text", ""), "questionId": qid})
            return {"type": kind, "requestId": req["id"]}
        raise ContractError("command_unknown", "Conductor command must be reply, delegate, escalate or ask")

    def compaction(self, c, conductor_id, token, usage, state):
        """Existing handoff reducer: observe at the turn boundary; a caught-up standby takes ownership."""
        now = iso(self.clock())
        observation = {"availability": "observed", "sessionId": state["sessions"][state["owner"]], "turnId": token["turnId"],
                       "observedAt": now, "usedTokens": usage.get("usedTokens"),
                       "contextWindowTokens": usage.get("contextWindowTokens")}
        state = self.handoff_update(c, conductor_id, lambda s: handoff.transition(s, {
            "type": "observe", "slot": s["owner"], "epoch": s["epoch"], "observation": observation,
            "turnId": token["turnId"], "now": now}))
        prep = state.get("preparation")
        if not prep or prep["status"] not in ("requested", "ready"):
            return None
        checkpoint = self.checkpoint(c, conductor_id, state)
        c.execute("UPDATE conductors SET checkpoint=? WHERE id=?", (json.dumps(checkpoint, ensure_ascii=False), conductor_id))
        state = self.handoff_update(c, conductor_id, lambda s: handoff.transition(s, {
            "type": "ready", "slot": prep["slot"], "epoch": prep["epoch"], "cursor": s["cursor"],
            "references": s["references"], "receipt": "checkpoint:" + checkpoint["hash"]}))
        before = state["owner"]
        try:
            state = self.handoff_update(c, conductor_id, lambda s: handoff.transition(s, {
                "type": "switch", "slot": s["owner"], "epoch": s["epoch"], "now": now}))
        except ContractError:
            return None  # Below the switch target: the prepared standby waits for a later boundary.
        for question in list(c.execute("SELECT * FROM questions WHERE conductor_id=? AND state='pending'", (conductor_id,))):
            c.execute('UPDATE questions SET slot=?,epoch=? WHERE id=?', (state['owner'], state['epoch'], question['id']))
            self.event(c, self.row(c, 'SELECT chat_id FROM conductors WHERE id=?', conductor_id)['chat_id'], 'question-state',
                       {'question': self.row(c, 'SELECT * FROM questions WHERE id=?', question['id'])})
        self.event(c, self.row(c, "SELECT chat_id FROM conductors WHERE id=?", conductor_id)["chat_id"], "owner-changed", {
            "conductorId": conductor_id, "fromSlot": before, "toSlot": state["owner"], "epoch": state["epoch"],
            "checkpoint": checkpoint["hash"], "reason": "compaction"})
        self.op(c, "compaction-switch", conductorId=conductor_id, epoch=state["epoch"])
        return {"fromSlot": before, "toSlot": state["owner"], "epoch": state["epoch"], "checkpoint": checkpoint["hash"]}

    def checkpoint(self, c, conductor_id, state):
        """Operational summary plus immutable confirmed records and question identities for the successor."""
        requests = [dict(r) for r in c.execute("SELECT * FROM requests WHERE conductor_id=? ORDER BY created_at", (conductor_id,))]
        body = {"conductorId": conductor_id, "cursor": state["cursor"], "processed": len(state["processed"]),
                "decisions": [{"requestId": r["id"], "title": r["title"], "status": r["status"], "version": r["version"]}
                              for r in requests],
                "pendingInputs": [{"mailboxId": m["id"], "kind": m["kind"], "requestId": m["request_id"]} for m in
                                  c.execute("SELECT * FROM mailbox WHERE conductor_id=? AND status IN ('queued','delivered')"
                                            " ORDER BY seq", (conductor_id,))],
                "fixedDecisions": [decision for r in requests for decision in self.pool.decisions(c, r["id"])],
                "pendingQuestions": [self.question_view(q) for q in c.execute("SELECT * FROM questions WHERE conductor_id=? AND state='pending'", (conductor_id,))],
                "openDelegations": [{"delegationId": d["id"], "requestId": d["request_id"], "status": d["status"],
                                     "attemptId": d["attempt_id"]} for d in
                                    c.execute("SELECT * FROM delegations WHERE conductor_id=? AND status NOT IN (?,?,?)",
                                              (conductor_id, *DELEGATION_TERMINAL))]}
        return {**body, "hash": digest(body)[:24]}

    # -- recovery -------------------------------------------------------------------------
    def abandon_turn(self, c, con, reason, *, count_failure):
        """Return a turn's undelivered work to the queue; an input failing every turn is quarantined."""
        if count_failure:
            c.execute("UPDATE mailbox SET failures=failures+1 WHERE turn_id=? AND status='delivered'", (con["turn_id"],))
            for item in [dict(r) for r in c.execute("SELECT * FROM mailbox WHERE turn_id=? AND status='delivered' AND failures>=?",
                                                    (con["turn_id"], POISON_ATTEMPTS))]:
                c.execute("UPDATE mailbox SET status='quarantined' WHERE id=?", (item["id"],))
                self.event(c, con["chat_id"], "event-quarantined", {"subscription": "conductor-turn", "mailboxId": item["id"],
                                                                    "eventType": item["kind"], "error": reason},
                           key="quarantine:mailbox:" + item["id"])
        c.execute("UPDATE mailbox SET status='queued', turn_id=NULL, delivered_at=NULL WHERE turn_id=? AND status='delivered'",
                  (con["turn_id"],))
        self.handoff_update(c, con["id"], lambda s, t=con["turn_id"]: handoff.transition(
            {**s, "tools": []}, {"type": "turn-end", "slot": s["owner"], "epoch": s["epoch"], "id": t})
            if s.get("activeTurn") == t else s)
        c.execute("UPDATE conductors SET status='idle', turn_id=NULL, turn_started_at=NULL WHERE id=?", (con["id"],))
        self.event(c, con["chat_id"], "turn-abandoned", {"conductorId": con["id"], "turnId": con["turn_id"], "reason": reason})
        self.op(c, "turn-abandoned", conductorId=con["id"], reason=reason)

    def fail_turn(self, token, reason):
        """The driver failed: the turn's inputs return to the queue unless they keep failing."""
        with self.tx() as c:
            con = self.row(c, "SELECT * FROM conductors WHERE id=?", token["conductorId"])
            if con and con["turn_id"] == token["turnId"]:
                self.abandon_turn(c, con, reason, count_failure=True)

    def recover(self):
        """After a runtime restart: requeue abandoned turns, report attempts whose start/outcome is uncertain."""
        with self.tx() as c:
            c.execute("UPDATE operator_effects SET status='pending' WHERE status IN ('running','failed')")
            abandoned = [dict(r) for r in c.execute("SELECT * FROM conductors WHERE status='busy'")]
            for con in abandoned:
                self.abandon_turn(c, con, "runtime-restart", count_failure=False)
            answers = {}
            for effect in c.execute("SELECT payload FROM operator_effects WHERE status='pending'"):
                event = json.loads(effect['payload'])
                if event['type'] == 'worker-answer':
                    delegation = event['payload']['delegation']
                    answers[delegation['attemptId']] = (delegation.get('external') or {}).get('runId')
            uncertain = []
            for attempt in c.execute("SELECT a.* FROM attempts a JOIN delegations d ON d.attempt_id=a.id WHERE a.status IN ('starting','running') AND d.status!='awaiting-answer'"):
                external = json.loads(attempt['external'] or '{}')
                if attempt['id'] in answers and external.get('runId') == answers[attempt['id']]:
                    continue  # The pending answer effect owns this paused run's continuation.
                uncertain.append(attempt['id'])
            cancels = [r[0] for r in c.execute("SELECT a.id FROM attempts a JOIN delegations d ON d.attempt_id=a.id WHERE"
                                               " d.status='cancel-requested' AND a.status IN ('starting','running')")]
            # An external effect whose outcome was not recorded before the crash is reported, never re-run.
            unknown = self.performers.uncertain_effects(c)
        return {"abandonedTurns": [con["turn_id"] for con in abandoned], "uncertainAttempts": uncertain,
                "pendingCancels": cancels, "unknownEffects": unknown}
