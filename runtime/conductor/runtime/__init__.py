"""Single-process runtime over the conductor queue ledger: relay, router, consumers and turns.

Drivers are pluggable: the fake conductor/executor exist for development and fault tests, the
managed executor hands delegations to the existing exec.py Work lifecycle.
"""
from __future__ import annotations

import json
import threading
import time
from storage.errors import ContractError
from conductor.queue import StaleOwner

# Driver names stay importable here; the drivers live in the modules below (refactoring unit P4).
from conductor.runtime.conductors import HANGUL, FakeConductor, CONDUCTOR_INSTRUCTIONS, parse_commands, ManagedConductor
from conductor.runtime.executors import FakeExecutor, ManagedExecutor

__all__ = [
    'HANGUL', 'FakeConductor', 'CONDUCTOR_INSTRUCTIONS', 'parse_commands', 'ManagedConductor', 'FakeExecutor',
    'ManagedExecutor', 'Runtime',
]


class Runtime:
    def __init__(self, store, *, conductor=None, conductors=None, executors=None, idle=0.02, max_idle=0.25):
        self.store = store
        # Drivers by the chat's captured policy ("fake" development driver, "managed" LLM conductor).
        self.conductors = conductors or {"fake": conductor or FakeConductor()}
        self.executors = executors or {"fake": FakeExecutor(store)}
        self.idle, self.max_idle = idle, max_idle
        self.turns = {}
        self.effects = {}
        self.lock = threading.Lock()

    def executor(self, ctx):
        return self.executors[ctx["policy"]["executor"]]

    def dispatching(self):
        runtime = self

        class Dispatch:
            def start(self, ctx):
                runtime.executor(ctx).start(ctx)

            def cancel(self, ctx):
                runtime.executor(ctx).cancel(ctx)

            def answer(self, ctx, text, command_id):
                runtime.executor(ctx).answer(ctx, text, command_id)

            def workspace(self, ctx, action, authorization):
                runtime.executor(ctx).workspace_action(ctx, action, authorization)
        return Dispatch()

    def recover(self):
        report = self.store.recover()
        for attempt in report["uncertainAttempts"]:
            ctx = self.store.attempt_context(attempt)
            self.executor(ctx).recover(ctx)
        for attempt in report["pendingCancels"]:
            ctx = self.store.attempt_context(attempt)
            self.executor(ctx).cancel(ctx)
        return report

    def tick(self):
        handled = self.store.publish_pending()
        handled += self.store.performers.expire_leases()
        handled += self.store.route_batch()
        handled += self.store.schedule_instances()
        with self.store.tx() as c:
            handled += self.store.responsibility.reconcile(c)
        handled += self.store.schedule_waiting()
        handled += self.store.consume("conductor", self.store.conductor_handler)
        handled += self.store.consume("executor", self.store.executor_handler(self.dispatching()))
        handled += self.store.consume("ui", self.store.ui_handler)
        handled += self.store.consume("memory", self.store.performers.memory_handler)
        handled += self.start_effects()
        handled += self.start_turns()
        return handled

    def start_effects(self):
        with self.store.tx() as c:
            events = [json.loads(r['payload']) for r in c.execute("SELECT payload FROM operator_effects WHERE status='pending'")]
            for event in events:
                c.execute("UPDATE operator_effects SET status='running' WHERE id=?", (event['id'],))
        for event in events:
            thread = threading.Thread(target=self.run_effect, args=(event,), daemon=True)
            self.effects[event['id']] = thread
            thread.start()
        return len(events)

    def run_effect(self, event):
        ctx = self.store.attempt_context(event['payload']['delegation']['attemptId'])
        try:
            if event['type'] == 'worker-answer':
                original = event['payload']['delegation'].get('external') or {}
                current = ctx['external'] or {}
                # A newer answer or cancellation supersedes this exact paused run.
                # Recovery observes the current accepted run; it never sends stale text.
                if not ctx['cancelRequested'] and (not original.get('runId') or current.get('runId') == original['runId']):
                    self.executor({**ctx, 'answeredQuestion': event['payload'].get('question')}).answer(ctx, event['payload']['text'], event['payload']['commandId'])
            else:
                self.executor(ctx).workspace_action(ctx, event['payload']['action'], event['payload']['authorizationReference'])
            with self.store.tx() as c:
                c.execute("UPDATE operator_effects SET status='done' WHERE id=?", (event['id'],))
        except (ContractError, OSError) as error:
            self.store.record_observation(ctx['attemptId'], 'operator-error:' + getattr(error, 'code', type(error).__name__))
            with self.store.tx() as c:
                c.execute("UPDATE operator_effects SET status='failed' WHERE id=?", (event['id'],))
            # Exact input remains pending for restart/operator recovery; no new dispatch ID.
        finally:
            self.store.close()
            self.effects.pop(event['id'], None)

    def start_turns(self):
        c = self.store.connection()
        ready = [r[0] for r in c.execute("SELECT DISTINCT c.id FROM conductors c JOIN mailbox m ON m.conductor_id=c.id"
                                         " WHERE c.status='idle' AND m.status='queued'")]
        started = 0
        for cid in ready:
            with self.lock:
                if cid in self.turns:
                    continue
            context = self.store.begin_turn(cid)
            if not context:
                continue
            thread = threading.Thread(target=self.run_turn, args=(context,), daemon=True, name="turn-" + context["turnId"])
            with self.lock:
                self.turns[cid] = thread
            thread.start()
            started += 1
        return started

    def run_turn(self, context):
        token = {k: context[k] for k in ("conductorId", "slot", "epoch", "turnId")}
        try:
            driver = self.conductors.get(context["policy"].get("conductor", "fake"))
            if driver is None:
                raise ContractError("driver_unavailable", "This runtime has no driver for the chat's conductor policy")
            commands, usage = driver.turn(context, lambda rid, text, key: self.store.stream(token, rid, text, key))
            self.store.end_turn(token, commands, usage)
        except StaleOwner:
            pass
        except Exception as error:  # Driver failure: inputs return to the mailbox, repeated failure quarantines them.
            self.store.fail_turn(token, type(error).__name__)
        finally:
            self.store.close()
            with self.lock:
                self.turns.pop(context["conductorId"], None)

    def drain(self, timeout=30.0):
        """Run until no work, live turn or live worker remains (development and tests)."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            handled = self.tick()
            busy = bool(self.turns) or bool(self.effects) or any(getattr(e, "workers", None) or getattr(e, "watchers", None)
                                           for e in self.executors.values())
            if not handled and not busy:
                c = self.store.connection()
                pending = c.execute("SELECT (SELECT COUNT(*) FROM inputs WHERE status='pending') +"
                                    " (SELECT COUNT(*) FROM events WHERE published=0) +"
                                    " (SELECT COUNT(*) FROM deliveries WHERE status='ready') +"
                                    " (SELECT COUNT(*) FROM mailbox WHERE status='queued')").fetchone()[0]
                if not pending:
                    return True
            time.sleep(0.005 if handled else self.idle)
        return False
