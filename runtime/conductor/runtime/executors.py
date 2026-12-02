"""Executor drivers: the fake development executor and the managed Work executor over exec.py runs.

Moved from `conductor/runtime.py` (refactoring unit P4), which still exports these names.
"""
from __future__ import annotations

import json
import threading
import time
import types
from pathlib import Path
from storage.errors import ContractError
from conductor.queue import digest


class FakeExecutor:
    """Worker pool stand-in: emits started/progress/terminal events through the same ingress."""

    def __init__(self, store, *, step_count=5):
        self.store, self.step_count = store, step_count
        self.workers, self.cancelled = {}, set()
        self.lock = threading.Lock()

    def emit(self, ctx, kind, event_id, cls="lifecycle", **data):
        try:
            return self.store.ingest(ctx["chatId"], cls, {"delegationId": ctx["delegationId"], "attemptId": ctx["attemptId"],
                                                          "workerEventId": event_id, "kind": kind, "sentAt": time.time(), **data},
                                     sent_at=time.time())
        except ContractError:
            return None

    def start(self, ctx):
        with self.lock:
            if ctx["attemptId"] in self.workers:
                return  # Redelivered start for a live attempt is idempotent.
            thread = threading.Thread(target=self.run, args=(ctx,), daemon=True, name="fake-worker-" + ctx["attemptId"])
            self.workers[ctx["attemptId"]] = thread
        thread.start()

    def run(self, ctx):
        spec, attempt = ctx["spec"], ctx["attemptId"]
        try:
            self.emit(ctx, "started", "started")
            if spec.get('workerQuestion'):
                self.emit(ctx, 'question', 'question', question={'text': 'Which output format?', 'decisionKind': 'clarification'})
                return
            steps = self.step_count
            for step in range(1, steps + 1):
                time.sleep(spec.get("durationMs", 3000) / 1000 / steps)
                if attempt in self.cancelled:
                    self.emit(ctx, "cancelled", "cancelled")
                    return
                if spec.get("failOnce") and ctx["number"] == 1 and step == steps // 2 + 1:
                    self.emit(ctx, "failed", "failed", error={"code": "fake-transient", "retryable": True,
                                                              "message": "Injected first-attempt failure"})
                    return
                for burst in range(spec.get("progressBurst", 0)):
                    self.emit(ctx, "progress", "p%d-b%d" % (step, burst), cls="progress", step="burst",
                              detail="burst %d" % burst)
                self.emit(ctx, "progress", "p%d" % step, cls="progress", step="step %d" % step,
                          detail=ctx["title"], completed=step, total=steps)
            self.emit(ctx, "completed", "completed", result={"summary": "%s done" % ctx["title"], "steps": steps, "resultPath": "fake-result:" + attempt, "receiptPath": "fake-receipt:" + attempt, "workRunId": attempt, "resultRevision": attempt})
        finally:
            self.store.close()
            with self.lock:
                self.workers.pop(attempt, None)

    def cancel(self, ctx):
        with self.lock:
            self.cancelled.add(ctx["attemptId"])
            alive = ctx["attemptId"] in self.workers
        if not alive:
            self.emit(ctx, "cancelled", "cancelled")

    def answer(self, ctx, text, command_id):
        self.emit(ctx, "completed", "answer:" + command_id, result={"summary": text})

    def recover(self, ctx):
        """A restarted runtime lost in-process workers: report it so the retry policy decides."""
        with self.lock:
            alive = ctx["attemptId"] in self.workers
        if alive:
            return
        if ctx["status"] == "starting":
            # Start never confirmed by the worker: the fake backend can start it now under the same attempt ID.
            self.start(ctx)
            return
        self.emit(ctx, "failed", "lost", error={"code": "worker-lost", "retryable": True,
                                                "message": "Runtime restarted while the worker was running"})


class ManagedExecutor:
    """Delegation → existing exec.py Work submission; taskBinding, policy and model come from the captured chat policy.

    Implemented over tasks.conductor_backend.ManagedBackend; status is observed with
    exec.py status because the managed lifecycle offers no push channel to this runtime.
    """

    def __init__(self, store, project_root, *, poll_seconds=2.0, backend=None):
        from conductor.backend import ManagedBackend
        self.store, self.poll = store, poll_seconds
        self.project_root = Path(project_root)
        store.project_root = self.project_root
        owner = types.SimpleNamespace(root=Path(project_root), path=store.path, chat_id="conductor-queue")
        self.backend = backend or ManagedBackend(owner)
        self.watchers = {}
        self.lock = threading.Lock()

    def request(self, ctx):
        policy = ctx["policy"]
        worker = ctx.get('worker')
        resolver = ctx.get('resolver') if ctx.get('tier') == 'resolver' else None
        agent = resolver['agentId'] if resolver else worker['id'] if worker else 'work-cq-' + ctx['attemptId'][4:]
        # A resolver attempt runs the Human-selected resolver settings in its own session of the same performer;
        # scope, permissions and the task binding stay those of the original task.
        settings = resolver['settings'] if resolver else ctx['spec'].get('executionSettings') or policy['work']
        settings = {k: v for k, v in settings.items() if k not in ('sandbox', 'approvalPolicy') and not (k == 'workProfile' and v == 'work')}
        area = json.loads(worker['area']) if worker else ctx.get('area')
        verification = {'agentId': ctx['verifier'], 'area': area, 'settings': ctx['spec']['verificationSettings']} if ctx.get('verifier') else None
        handoff = ({'kind': 'resolver-handoff', 'handoffId': resolver['handoffId'], 'bundle': resolver['bundle'],
                    'performer': ctx.get('performerContext'), 'binding': ctx.get('binding')} if resolver else
                   {'kind': 'performer-context', 'performer': ctx.get('performerContext'), 'binding': ctx.get('binding')}
                   if ctx.get('binding') else None)
        goal = ctx["spec"].get("goal") or ctx["title"]
        text = goal if not resolver else (
            "Resolver handoff for the same task. Continue it within the unchanged scope and permissions, using the "
            "previous attempts, failure evidence, pinned skills, memory snapshot and open items recorded in the handoff.\n\n" + goal)
        return {"verification": verification, "run": {"dispatchId": "cq-" + ctx["attemptId"]},
                "session": {"agentId": agent, "managedCreated": (Path(self.store.path).parent / "agents" / agent / "session.json").exists(), "role": "work",
                            "area": area, "settings": settings, "handoff": handoff},
                "message": {"kind": "task", "text": text},
                "task": {"id": ctx["delegationId"], "spec": {
                    "goal": ctx["spec"].get("goal") or ctx["title"], "inputs": ctx["spec"].get("inputs", []),
                    "completionCriteria": ctx["spec"].get("completionCriteria") or ctx["title"],
                    "writeScope": ctx["spec"].get("writeScope", []), "dependencies": ctx["spec"].get("dependencies", []),
                    **{k: ctx["spec"][k] for k in ("taskMode", "workProfile", "verificationSettings", "workIsolation", "executionSettings") if k in ctx["spec"]},
                    **({"workspace": ctx["spec"]["workspace"]} if "workspace" in ctx["spec"] else {})}},
                "policy": {"sandbox": "read-only" if (ctx["spec"].get("workspace") or {}).get("mode") == "read-only" else policy["sandbox"], "approvalPolicy": policy["approvalPolicy"],
                           "reference": policy["reference"]}}

    def start(self, ctx):
        with self.lock:
            if ctx["attemptId"] in self.watchers:
                return
            thread = threading.Thread(target=self.launch, args=(ctx,), daemon=True)
            self.watchers[ctx["attemptId"]] = thread
        thread.start()

    def launch(self, ctx):
        try:
            self.launch_run(ctx)
        except (ContractError, OSError) as error:
            # Submission acknowledgement can be lost after acceptance. Resolve the
            # stable dispatch key before failing or releasing a resource reservation.
            request = self.request(ctx)
            while True:
                try:
                    accepted = self.backend.lookup(request)
                    break
                except (ContractError, OSError) as observation_error:
                    self.store.record_observation(ctx['attemptId'], 'start-uncertain:' + getattr(observation_error, 'code', type(observation_error).__name__))
                    if hasattr(self.backend, 'classify_error') and self.backend.classify_error(observation_error) not in ('transient', 'provider'):
                        return  # Retain the reservation and exact dispatch; recover after the source fault is repaired.
                    time.sleep(self.poll)
            if accepted:
                external = {**accepted, 'agentId': request['session']['agentId'], 'runId': accepted['runId'], 'dispatchId': request['run']['dispatchId']}
                self.store.record_external(ctx['attemptId'], external)
                self.observe({**ctx, 'external': external})
                return
            if hasattr(self.backend, 'workspace'):
                workspace = self.backend.workspace(ctx['delegationId'])
                if workspace:
                    self.store.record_workspace(ctx['attemptId'], workspace)
            self.store.ingest(ctx["chatId"], "lifecycle", {"delegationId": ctx["delegationId"], "attemptId": ctx["attemptId"],
                "workerEventId": "start-error", "kind": "failed", "error": {"code": getattr(error, "code", "start_error"), "message": str(error), "retryable": False}})
        finally:
            self.store.close()
            with self.lock:
                self.watchers.pop(ctx["attemptId"], None)

    def launch_run(self, ctx):
        request = self.request(ctx)
        run = (ctx["external"] and ctx["external"].get("runId") and ctx["external"]) or self.backend.lookup(request)
        if not run:
            run = self.backend.submit(request)
        external = {**run, "agentId": request["session"]["agentId"], "runId": run["runId"], "dispatchId": request["run"]["dispatchId"]}
        self.store.record_external(ctx["attemptId"], external)
        row = self.store.row(self.store.connection(), 'SELECT cancel_requested FROM delegations WHERE id=?', ctx['delegationId'])
        if row['cancel_requested']:
            self.backend.workflows.cancel(external, 'human-queue-cancel:' + ctx['delegationId']) if external.get('workflow') else self.backend.call(['cancel', '--agent', external['agentId'], '--run-id', external['runId']])
        self.observe({**ctx, "external": external})

    def answer(self, ctx, text, command_id):
        if ctx['external'].get('workflow'):
            self.backend.workflows.answer(ctx['external'], text, 'human-control:' + command_id, expected_decision=(ctx.get('answeredQuestion') or {}).get('decision'))
            self.watch(ctx)
            return
        request = self.request(ctx)
        request['session']['agentId'] = ctx['external']['agentId']
        request['session']['managedCreated'] = True
        request['run']['dispatchId'] = 'cq-answer-' + command_id
        request['message']['text'] = text
        run = self.backend.lookup(request) or self.backend.submit(request)
        external = {**ctx['external'], 'runId': run['runId'], 'dispatchId': request['run']['dispatchId']}
        self.store.record_external(ctx['attemptId'], external)
        self.watch({**ctx, 'external': external})

    def workspace_action(self, ctx, action, authorization):
        try:
            self.backend.workspace_action(ctx, action, authorization)
        except (ContractError, OSError):
            pass  # The adapter records the exact retained failure; no automatic force/retry.
        workspace = self.backend.workspace(ctx['delegationId'])
        if workspace:
            self.store.record_workspace(ctx['attemptId'], workspace)

    def watch(self, ctx):
        with self.lock:
            if ctx["attemptId"] in self.watchers:
                return
            thread = threading.Thread(target=self.observe, args=(ctx,), daemon=True)
            self.watchers[ctx["attemptId"]] = thread
        thread.start()

    def observe(self, ctx):
        mapping = {"completed": "completed", "failed": "failed", "runtime-error": "failed", "cancelled": "cancelled",
                   "needs-human-decision": "question"}
        try:
            started = False
            def ingest(kind, **data):
                try:
                    self.store.ingest(ctx["chatId"], "lifecycle", {"delegationId": ctx["delegationId"],
                                                                   "attemptId": ctx["attemptId"], "workerEventId": ctx["external"]["runId"] + ":" + kind + (":" + digest(data.get("question"))[:24] if kind == "question" else ""),
                                                                   "kind": kind, **data})
                except ContractError:
                    pass  # Already recorded by an earlier observer; the ledger keeps the first fact.
            while True:
                try:
                    run = self.backend.status(ctx['external']) if hasattr(self.backend, 'status') else self.backend.call(["status", "--agent", ctx["external"]["agentId"], "--run-id", ctx["external"]["runId"]]).get("run") or {}
                    if ctx['external'].get('workflow'):
                        self.store.record_workflow(ctx['attemptId'], run)
                except (ContractError, OSError) as error:
                    self.store.record_observation(ctx["attemptId"], "observation-unavailable:" + getattr(error, "code", type(error).__name__))
                    time.sleep(self.poll)  # The managed record is the source of truth; keep observing it.
                    continue
                status = run.get("status")
                try:
                    health = self.backend.health(ctx["external"]) if hasattr(self.backend, "health") else {}
                    workspace = self.backend.workspace(ctx["delegationId"]) if hasattr(self.backend, "workspace") else None
                except (ContractError, OSError) as error:
                    self.store.record_observation(ctx["attemptId"], 'observation-unavailable:' + getattr(error, 'code', type(error).__name__))
                    time.sleep(self.poll)
                    continue
                self.store.record_observation(ctx["attemptId"], 'heartbeat-timeout' if health.get('heartbeatStale') and status not in mapping else None)
                if not health.get('heartbeatStale'):
                    self.store.performers.heartbeat(ctx['attemptId'])  # A live managed run renews the attempt lease.
                if health.get("zombie"):
                    ingest("failed", error={"code": "worker-zombie", "retryable": False,
                                            "message": "Managed process containment is confirmed empty"})
                    return
                if workspace:
                    self.store.record_workspace(ctx["attemptId"], workspace)
                progress = health.get('progress') or {}
                if isinstance(progress.get('action'), str) and progress.get('source'):
                    self.store.ingest(ctx['chatId'], 'progress', {'delegationId': ctx['delegationId'], 'attemptId': ctx['attemptId'],
                        'workerEventId': 'progress:' + digest([ctx['external']['runId'], progress]), 'kind': 'progress',
                        'step': progress['action'], 'source': progress['source']})
                if not started and status in ("running", "starting", "accepted", "queued", *mapping):
                    ingest("started")
                    started = True
                if status in mapping:
                    if hasattr(self.backend, 'health') and not health.get('stopped'):
                        self.store.record_observation(ctx['attemptId'], 'termination-unconfirmed')
                        time.sleep(self.poll)
                        continue
                    kind = mapping[status]
                    data = {"result": {"resultPath": run.get("resultPath"), "receiptPath": run.get("receiptPath"), "workspace": workspace,
                                             "integrationStatus": "awaiting-integration" if workspace and workspace.get("mode") == "code" else None}}
                    if kind == 'completed' and hasattr(self.backend, 'completion'):
                        try:
                            data['result'].update(self.backend.completion(ctx['external']))
                            if ctx['external'].get('workflow'):
                                self.store.record_workflow(ctx['attemptId'], data['result'])
                        except ContractError as error:
                            kind = 'failed'
                            data = {'error': {'code': error.code, 'message': error.message, 'retryable': False}}
                    if kind == "failed" and 'error' not in data:
                        data = {"error": {"code": (run.get("error") or {}).get("code", status), "retryable": False}}
                    if kind == "question":
                        data = {"question": {"runId": run.get("runId"), "decisionKind": run.get("decisionKind"),
                                             "text": run.get("response") or run.get("blocker"), "resultPath": run.get("resultPath")}}
                    if kind == 'question' and hasattr(self.backend, 'question'):
                        try:
                            data['question'].update(self.backend.question(ctx['external']))
                        except (ContractError, OSError) as error:
                            self.store.record_observation(ctx['attemptId'], 'observation-unavailable:' + getattr(error, 'code', type(error).__name__))
                            time.sleep(self.poll)
                            continue
                    ingest(kind, **data)
                    return
                time.sleep(self.poll)
        finally:
            self.store.close()
            with self.lock:
                self.watchers.pop(ctx["attemptId"], None)

    def cancel(self, ctx):
        external = ctx["external"] or {}
        if external.get("runId"):
            self.backend.workflows.cancel(external, "human-queue-cancel:" + ctx["delegationId"]) if external.get("workflow") else self.backend.call(["cancel", "--agent", external["agentId"], "--run-id", external["runId"]])

    def recover(self, ctx):
        if ctx["external"] and ctx["external"].get("runId"):
            self.watch(ctx)
        else:
            self.start(ctx)  # lookup by dispatch ID first: an accepted start is observed, never resubmitted
