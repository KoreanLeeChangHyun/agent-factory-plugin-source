"""Assignment: version-checked control transitions (revise, cancel, reassign, performer controls).

A mixin of `conductor.queue.Store` (refactoring unit P4).
"""
from __future__ import annotations

import json
from conductor import pool as conductor_pool
from conductor.queue.store import OPEN_REQUEST, DELEGATION_TERMINAL, PERFORMER_ACTIONS, require


class Controls:
    """Control inputs applied as version-checked transitions."""

    # -- control (version-checked transitions) ---------------------------------
    def route_control(self, c, inp, p):
        chat, action = inp["chat_id"], p["action"]

        def reject(reason, **detail):
            self.event(c, chat, "control-rejected", {"inputId": inp["id"], "commandId": p["commandId"], "action": action,
                                                     "reason": reason, **detail}, key="control-rejected:" + inp["id"])
            return {"status": "processed", "reason": reason}

        if action == 'resolve-area':
            held = self.row(c, 'SELECT * FROM inputs WHERE id=? AND chat_id=?', p.get('inputId'), chat)
            require(held and held['status'] == 'held' and held['reason'] == 'area-required', 'input_not_held', 'Select the pending area question')
            area = self.pool.area(p.get('area'))
            original = json.loads(held['payload'])
            original.update(area=area, areaSource='control:' + p['commandId'])
            c.execute("UPDATE inputs SET payload=?,status='pending',reason='resolved' WHERE id=?", (json.dumps(original), held['id']))
            for question in c.execute("SELECT id FROM questions WHERE input_id=? AND kind='area' AND state='pending'", (held['id'],)):
                self.answer_question(c, question['id'], 'control:' + p['commandId'])
            self.event(c, chat, 'input-resolved', {'inputId': held['id'], 'area': area})
            return {'status': 'processed'}
        if action == "resolve-input":
            held = self.row(c, "SELECT * FROM inputs WHERE id=? AND chat_id=?", p.get("inputId"), chat)
            if not held or held["status"] != "held":
                return reject("not-held")
            require(p.get("relation") in {"new", "followup"}, "relation_invalid", "Resolve with new or followup")
            original = json.loads(held["payload"])
            original.update({"relation": p["relation"], "routingSource": "control:" + p["commandId"], **({"requestId": p["requestId"]} if p.get("requestId") else {})})
            c.execute("UPDATE inputs SET payload=?, status='pending', reason='resolved' WHERE id=?",
                      (json.dumps(original, ensure_ascii=False), held["id"]))
            self.event(c, chat, "input-resolved", {"inputId": held["id"], "relation": p["relation"],
                                                   "requestId": p.get("requestId")}, key="resolved:" + held["id"])
            return {"status": "processed", "reason": "resolved"}
        if action == 'accept-area-task':
            require(isinstance(p.get('text'), str) and p['text'].strip(), 'message_empty', 'Request text required')
            area = self.pool.area(p.get('area'))
            req = self.create_request(c, chat, p['text'], {**inp, 'processingChoice': p.get('route'), 'requestProfile': p.get('profile', 'work'), 'areaSource': 'human-control:' + p['commandId']}, area=area)
            instruction_id = self.responsibility.instruction(c, req['id'], p['text'], 'human-control:' + p['commandId']) if self.policy(c, chat)['conductor'] == 'managed' else None
            self.deliver_user(c, req, {'instructionId': instruction_id, 'text': p['text'], 'clientMessageId': p['commandId']}, 'human-control:' + p['commandId'])
            self.event(c, chat, 'role-pools-state', self.roles.projection(c))
            return {'requestId': req['id']}
        if action in PERFORMER_ACTIONS:
            result = self.performer_control(c, chat, action, p)
            self.event(c, chat, 'performers-state', self.performers.projection(c))
            return result
        if action in ('hire-role', 'configure-area', 'configure-role'):
            if action == 'hire-role':
                result = self.roles.hire(c, p.get('area'), p.get('profile'), p.get('settings'), 'human-control:' + p['commandId'])
                # The Human's explicit hire in a domain is the employment agreement for its one logical performer.
                result['employment'] = self.performers.hire(c, self.pool.area(p.get('area'))['domainId'], 'human',
                                                            'human-control:' + p['commandId'])
                self.event(c, chat, 'performers-state', self.performers.projection(c))
            else:
                self.roles.configure(c, p.get('areaId'), 'human-control:' + p['commandId'], route=p.get('route'), profile=p.get('profile'), settings=p.get('settings'))
                result = {'configured': True}
            self.event(c, chat, 'role-pools-state', self.roles.projection(c))
            return result
        if action == 'exclude-required':
            req = self.row(c, 'SELECT * FROM requests WHERE id=? AND chat_id=?', p.get('requestId'), chat)
            require(req is not None, 'request_unknown', 'Select the exact request')
            self.responsibility.exclude(c, req['id'], p.get('obligationId'), p.get('expectedTaskVersion'), p.get('reason'), 'human-control:' + p['commandId'])
            return {'status': 'processed', 'requestId': req['id']}
        if action == 'register-required':
            req = self.row(c, 'SELECT * FROM requests WHERE id=? AND chat_id=?', p.get('requestId'), chat)
            require(req and req['version'] == p.get('expectedVersion'), 'version_conflict', 'Register obligations against the observed request version')
            return self.responsibility.register(c, req['id'], p.get('tasks'), 'human-control:' + p['commandId'])
        expected = p.get("expectedVersion")
        require(type(expected) is int, "version_required", "Control needs the version the Human saw")
        if action == "revise":
            return self.revise(c, inp, p, reject)
        if action in ('confirm-decision', 'answer-question'):
            req = self.row(c, 'SELECT * FROM requests WHERE id=? AND chat_id=?', p.get('requestId'), chat)
            require(req and req['version'] == expected, 'version_conflict', 'Use the current request version')
            source = 'control:' + p['commandId']
            if action == 'confirm-decision':
                require(p.get('decisionKind') in ('approval', 'scope', 'assignment'), 'decision_invalid', 'Confirm approval, scope or assignment')
                self.pool.decide(c, req['id'], p['decisionKind'], p.get('value'), source, 'human', p['commandId'])
            else:
                question = self.row(c, "SELECT * FROM questions WHERE id=? AND request_id=? AND state='pending'", p.get('questionId'), req['id'])
                require(question and question['kind'] in ('conductor', 'declaration'), 'question_unknown', 'Select this request conductor question')
                require(isinstance(p.get('text'), str) and p['text'].strip(), 'message_empty', 'Question answer required')
                self.answer_question(c, question['id'], source)
                self.enqueue(c, req['conductor_id'], req['id'], 'user-message', {'text': p['text'], 'questionId': question['id']}, source)
            self.event(c, chat, 'fixed-decisions', {'requestId': req['id'], 'fixedDecisions': self.pool.decisions(c, req['id'])})
            return {'status': 'processed', 'requestId': req['id']}
        if action == "reassign":
            req = self.row(c, "SELECT * FROM requests WHERE id=? AND chat_id=?", p.get("requestId"), chat)
            if not req:
                return reject("unknown-target")
            if req["status"] not in OPEN_REQUEST:
                return reject("already-terminal", status=req["status"], version=req["version"])
            if req["version"] != expected:
                return reject("version-conflict", version=req["version"])
            self.reassign(c, req, p.get("toConductorId"))
            return {"status": "processed", "requestId": req["id"]}
        if p.get("delegationId"):
            d = self.row(c, "SELECT * FROM delegations WHERE id=? AND chat_id=?", p["delegationId"], chat)
            if not d:
                return reject("unknown-target")
            if action in ('integrate-workspace', 'cleanup-workspace'):
                require(d['version'] == expected and d['status'] == 'completed', 'workspace_action_invalid', 'Exact completed delegation version required')
                self.event(c, chat, 'workspace-action', {'delegation': self.public_delegation(c, d), 'action': action.split('-')[0],
                           'authorizationReference': 'human-control:' + p['commandId']}, key=p['commandId'])
                return {'status': 'processed', 'requestId': d['request_id']}
            if action == 'answer-worker':
                require(d['version'] == expected and d['status'] == 'awaiting-answer', 'worker_answer_invalid', 'Answer the current worker question')
                require(isinstance(p.get('text'), str) and p['text'].strip(), 'message_empty', 'Worker answer text required')
                pending = list(c.execute("SELECT * FROM questions WHERE delegation_id=? AND state='pending'", (d['id'],)))
                chosen = next((q for q in pending if q['id'] == p.get('questionId')), None) if p.get('questionId') else pending[0] if len(pending) == 1 else None
                require(chosen is not None, 'question_ambiguous', 'Select the exact worker question')
                self.answer_question(c, chosen['id'], 'control:' + p['commandId'])
                d = self.set_delegation(c, d, 'dispatched')
                self.event(c, chat, 'worker-answer', {'delegation': self.public_delegation(c, d), 'text': p['text'], 'commandId': p['commandId'], 'question': self.question_view(chosen)}, key=p['commandId'])
                return {'status': 'processed', 'requestId': d['request_id']}
            if d["status"] in DELEGATION_TERMINAL:
                # A finished external effect is reported as finished, never relabelled cancelled.
                return reject("already-terminal", status=d["status"], version=d["version"])
            if d["version"] != expected:
                return reject("version-conflict", status=d["status"], version=d["version"])
            if action == "approve":
                if d["status"] != "awaiting-approval":
                    return reject("not-awaiting-approval", status=d["status"], version=d["version"])
                self.pool.decide(c, d['request_id'], 'approval', {'delegationId': d['id'], 'writeScope': json.loads(d['spec']).get('writeScope'), 'expectedVersion': expected},
                                 'control:' + p['commandId'], 'human', p['commandId'])
                d = self.set_delegation(c, d, "ready")
                self.event(c, chat, "delegation-approved", {"delegation": self.public_delegation(c, d),
                                                            "commandId": p["commandId"]})
            else:
                self.cancel_delegation(c, d, p["commandId"])
            return {"status": "processed", "requestId": d["request_id"]}
        req = self.row(c, "SELECT * FROM requests WHERE id=? AND chat_id=?", p.get("requestId"), chat)
        if not req:
            return reject("unknown-target")
        require(action == "cancel", "control_action", "Approval targets a delegation")
        if req["status"] not in OPEN_REQUEST or req["status"] == "cancelling":
            return reject("already-terminal", status=req["status"], version=req["version"])
        if req["version"] != expected:
            return reject("version-conflict", status=req["status"], version=req["version"])
        req = self.set_request(c, req, "cancelling")
        for child in list(c.execute("SELECT * FROM requests WHERE parent_id=? AND status NOT IN ('completed','cancelled')", (req['id'],))):
            child = self.set_request(c, dict(child), 'cancelling')
            for delegation in list(c.execute("SELECT * FROM delegations WHERE request_id=? AND status NOT IN (?,?,?)", (child['id'], *DELEGATION_TERMINAL))):
                self.cancel_delegation(c, dict(delegation), p['commandId'])
            self.settle_request(c, child['id'])
        for d in [dict(r) for r in c.execute("SELECT * FROM delegations WHERE request_id=? AND status NOT IN (?,?,?)",
                                             (req["id"], *DELEGATION_TERMINAL))]:
            self.cancel_delegation(c, d, p["commandId"])
        self.settle_request(c, req["id"])
        return {"status": "processed", "requestId": req["id"]}

    def revise(self, c, inp, p, reject):
        """Explicit change of direction: a new revision of the original request, never an implicit cancel.

        The original and every earlier revision stay recorded. Unstarted assignments of earlier revisions are
        cancelled; running ones keep running (their interruption guarantee is an open product policy) and their
        late results are recorded without changing the current answer.
        """
        chat = inp["chat_id"]
        req = self.row(c, "SELECT * FROM requests WHERE id=? AND chat_id=?", p.get("requestId"), chat)
        if not req:
            return reject("unknown-target")
        require(isinstance(p.get("text"), str) and p["text"].strip(), "message_empty", "Revision text required")
        root = self.root_request(c, req["id"])
        if root["id"] != req["id"]:
            return reject("revise-root-only", requestId=root["id"])
        if req["status"] not in OPEN_REQUEST or req["status"] == "cancelling":
            return reject("already-terminal", status=req["status"], version=req["version"])
        if req["version"] != p["expectedVersion"]:
            return reject("version-conflict", status=req["status"], version=req["version"])
        source = "control:" + p["commandId"]
        revision = self.record_revision(c, req["id"], "revision", p["text"], source, input_id=inp["id"])
        stopped = []
        family = [req["id"]] + [r["id"] for r in c.execute("SELECT id FROM requests WHERE parent_id=?", (req["id"],))]
        # Unstarted: the current attempt has not begun (waiting for approval, admission or a worker start).
        stopped.extend(self.cancel_delegation(c, d, p["commandId"])["id"] for d in [dict(r) for r in c.execute("SELECT d.* FROM delegations d JOIN attempts a ON a.id=d.attempt_id"
                                             " WHERE d.request_id IN (%s) AND d.status IN ('awaiting-approval','ready','dispatched')"
                                             " AND a.status='pending'" % ",".join("?" * len(family)), family)])
        self.event(c, chat, "request-revised", {"requestId": req["id"], "revision": revision, "inputId": inp["id"],
                                                "commandId": p["commandId"], "stoppedDelegations": stopped,
                                                "revisions": self.revisions(c, req["id"])}, key="revised:" + inp["id"])
        instruction_id = self.responsibility.instruction(c, req["id"], p["text"], source) if self.policy(c, chat)["conductor"] == "managed" else None
        self.deliver_user(c, req, {"instructionId": instruction_id, "inputId": inp["id"], "text": p["text"], "revision": revision,
                                   "revisionKind": "revision", "supersedesRevision": revision - 1, "stoppedDelegations": stopped},
                          source, mid="mb-" + inp["id"])
        self.settle_request(c, req["id"])
        return {"status": "processed", "requestId": req["id"], "revision": revision}

    def performer_control(self, c, chat, action, p):
        """Human control commands on the performer ledger; every change names its control command as evidence."""
        source = 'human-control:' + p['commandId']
        performers = self.performers
        if action == 'hire-performer':
            return performers.hire(c, p.get('domainId'), 'human', source, name=p.get('name'), authority=p.get('authority'),
                                   skill_scope=p.get('skillScope'))
        if action == 'reconfigure-performer':
            return performers.reconfigure(c, p.get('domainId'), 'human', source, authority=p.get('authority'),
                                          skill_scope=p.get('skillScope'))
        if action == 'replace-performer':
            return performers.replace(c, p.get('domainId'), 'human', source, name=p.get('name'))
        if action == 'retire-performer':
            return performers.retire(c, p.get('domainId'), 'human', source)
        if action == 'configure-performer-policy':
            return {'policy': performers.configure(c, p.get('policy'), 'human', source)}
        if action == 'configure-resolver':
            # An explicit Human selection only; the runtime never picks a resolver model.
            self.roles.configure(c, p.get('areaId'), source, profile='resolver', settings=p.get('settings'))
            return {'configured': True, 'areaId': p.get('areaId')}
        if action == 'configure-chat-resolver':
            return performers.configure_chat_resolver(c, chat, p.get('settings'), source)
        if action == 'escalate-resolver':
            d = self.row(c, 'SELECT * FROM delegations WHERE id=? AND chat_id=?', p.get('delegationId'), chat)
            require(d is not None, 'delegation_unknown', 'Select the exact task')
            require(d['version'] == p.get('expectedVersion'), 'version_conflict', 'Engage the resolver on the task version you saw')
            return performers.escalate(c, d, p.get('reason') or 'human-request', 'human', source)
        if action == 'register-skill':
            return performers.register_skill(c, p.get('skillId'), p.get('layer'), p.get('scopeId'), p.get('sourceRef'),
                                             p.get('contentHash'), 'human', source)
        if action == 'approve-skill':
            return performers.approve_skill(c, p.get('skillRevisionId'), 'human', source)
        if action == 'revoke-skill':
            return performers.revoke_skill(c, p.get('skillRevisionId'), 'human', source, p.get('reason'))
        if action == 'propose-skill':
            return performers.propose_skill(c, p.get('entryId'), p.get('skillId'), 'human', source)
        if action == 'approve-memory':
            return performers.approve_memory(c, p.get('entryId'), 'human', source)
        entry = {**(p.get('entry') or {}), 'sourceRef': (p.get('entry') or {}).get('sourceRef') or source, 'writer': 'human'}
        return {'entryId': performers.write_memory(c, chat, entry, {'kind': 'human'}, key=source)}

    def cancel_delegation(self, c, d, command_id):
        if d["status"] in ("awaiting-approval", "awaiting-answer"):
            # Approval never started; an awaiting-answer worker already confirmed process exit.
            # Cancellation closes the pending continuation without relabelling its managed history.
            d = self.set_delegation(c, d, "cancelled", cancel_requested=1)
            c.execute("UPDATE attempts SET status='cancelled', ended_at=?, updated_at=? WHERE id=? AND status IN ('pending','running','starting')",
                      (self.clock(), self.clock(), d["attempt_id"]))
            self.close_questions(c, d['request_id'], 'cancelled', delegation_id=d['id'])
            self.pool.release_worker(c, d["attempt_id"])
            self.event(c, d["chat_id"], "delegation-cancelled", {"delegation": self.public_delegation(c, d),
                                                                 "commandId": command_id})
        elif d["status"] != "cancel-requested":
            d = self.set_delegation(c, d, "cancel-requested", cancel_requested=1)
            self.event(c, d["chat_id"], "delegation-cancel-requested", {"delegation": self.public_delegation(c, d),
                                                                        "commandId": command_id})
        return d

    def reassign(self, c, req, target=None):
        """Owner change: the request's fencing epoch advances; queued work follows the new owner."""
        if target:
            new = self.row(c, "SELECT * FROM conductors WHERE id=? AND chat_id=?", target, req["chat_id"])
            require(new and new["id"] != req["conductor_id"], "conductor_invalid", "Target conductor is not usable")
        else:
            busy = {r["conductor_id"] for r in self.open_requests(c, req["chat_id"])}
            new = next((dict(r) for r in c.execute("SELECT * FROM conductors WHERE chat_id=? AND status='idle' ORDER BY ordinal",
                                                    (req["chat_id"],)) if r["id"] not in busy), None)
            new = new or self.pick_conductor(c, req["chat_id"], area=self.pool.get_area(c, "request", req["id"]))
            require(new is not None, "employment_limit", "No eligible conductor instance; request ownership is preserved")
            if new["id"] == req["conductor_id"]:
                c.execute("UPDATE conductors SET status='idle' WHERE id=?", (new["id"],))
                new = self.pick_conductor(c, req["chat_id"], area=self.pool.get_area(c, "request", req["id"]))
        if conductor_pool.enabled(self.policy(c, req['chat_id'])):
            require((self.pool.get_area(c, 'conductor', new['id']) or {}).get('domainId') == (self.pool.get_area(c, 'request', req['id']) or {}).get('domainId'), 'area_mismatch', 'Instance responsibility must match the request area')
        old = req["conductor_id"]
        moved = [dict(r) for r in c.execute("SELECT * FROM mailbox WHERE request_id=? AND status IN ('queued','delivered')",
                                            (req["id"],))]
        for item in moved:
            c.execute("UPDATE mailbox SET status='moved' WHERE id=?", (item["id"],))
            self.enqueue(c, new["id"], req["id"], item["kind"], json.loads(item["payload"]), "moved:" + item["id"])
        new_state = json.loads(new['handoff'])
        c.execute("UPDATE questions SET conductor_id=?,slot=?,epoch=? WHERE request_id=? AND state='pending'", (new['id'], new_state['owner'], new_state['epoch'], req['id']))
        for question in c.execute("SELECT * FROM questions WHERE request_id=? AND state='pending'", (req['id'],)):
            self.event(c, req['chat_id'], 'question-state', {'question': dict(question)})
        c.execute("UPDATE delegations SET conductor_id=? WHERE request_id=?", (new["id"], req["id"]))
        c.execute("UPDATE requests SET conductor_id=?, owner_epoch=owner_epoch+1 WHERE id=?", (new["id"], req["id"]))
        # The former owner's unfinished planning is not inherited as progress: the new owner starts it again.
        status = "accepted" if req["status"] == "planning" else req["status"]
        req = self.set_request(c, self.row(c, "SELECT * FROM requests WHERE id=?", req["id"]), status)
        self.event(c, req["chat_id"], "owner-changed", {"requestId": req["id"], "fromConductorId": old,
                                                        "toConductorId": new["id"], "ownerEpoch": req["owner_epoch"],
                                                        "movedItems": len(moved)})
        self.op(c, "owner-changed", requestId=req["id"], fromConductor=old, toConductor=new["id"])
