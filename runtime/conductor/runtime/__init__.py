"""Single-process runtime over the conductor queue ledger: relay, router, consumers and turns.

One leader (an exclusive lock on the project's queue) routes and consumes; any other
process is a follower that still accepts input and streams the UI feed. Drivers are
pluggable: the fake conductor/executor exist for development and fault tests, the
managed executor hands delegations to the existing exec.py Work lifecycle.
"""
from __future__ import annotations

import contextlib
import json
import sys
import threading
import time
from storage import files
from storage.errors import ContractError
from conductor.queue import StaleOwner, iso

# Driver names stay importable here; the drivers live in the modules below (refactoring unit P4).
from conductor.runtime.conductors import HANGUL, FakeConductor, CONDUCTOR_INSTRUCTIONS, parse_commands, ManagedConductor
from conductor.runtime.executors import FakeExecutor, ManagedExecutor

__all__ = [
    'HANGUL', 'FakeConductor', 'CONDUCTOR_INSTRUCTIONS', 'parse_commands', 'ManagedConductor', 'FakeExecutor',
    'ManagedExecutor', 'Runtime', 'serve',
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


def serve(store, runtime, lock_path, *, source=sys.stdin, sink=sys.stdout, stop=None, chat_id=None):
    """Leader/follower loop with a JSON-lines command channel and live UI feed.

    Commands (stdin): ensure-chat, ingest, snapshot, board, replay, metrics, quarantined, requeue.
    Output (stdout): {"type":"reply"} per command, {"type":"feed"} for new UI rows,
    {"type":"role"} when leadership changes. Feed rows carry their projection cursor.
    """
    stop = stop or threading.Event()
    write_lock = threading.Lock()

    def write(value):
        with write_lock:
            sink.write(json.dumps(value, ensure_ascii=False) + "\n")
            sink.flush()

    def handle(line):
        try:
            message = json.loads(line)
        except ValueError:
            write({"type": "reply", "ok": False, "error": {"code": "command_invalid", "message": "JSON line required"}})
            return
        reply = {"type": "reply", "id": message.get("id")}
        try:
            op = message.get("op")
            if op == "ensure-chat":
                result = store.ensure_chat(message["chatId"], message["policy"])
            elif op == 'role-pools':
                result = store.roles.projection(store.connection())
            elif op == 'responsibility':
                result = store.responsibility.view(store.connection(), message['requestId'])
            elif op == 'resume-required':
                with store.tx() as c:
                    result = {'reconciled': store.responsibility.reconcile(c)}
            elif op == 'register-required':
                with store.tx() as c:
                    result = store.responsibility.register(c, message['requestId'], message['tasks'], message['source'])
            elif op == 'catalog':
                result = store.pool.catalog()
            elif op == 'configure-pools':
                result = store.pool.configure(message['configuration'], message['reference'])
            elif op == 'enroll-worker':
                result = store.pool.enroll_worker(message['chatId'], message['agentId'], message['area'], message['reference'])
            elif op == "ingest":
                result = store.ingest(message["chatId"], message["class"], message["payload"], sent_at=message.get("sentAt"))
            elif op == "snapshot":
                result = store.ui_snapshot(message["chatId"])
            elif op == "board":
                result = store.ui_board()
            elif op == "replay":
                result = store.ui_replay(message["chatId"], int(message.get("after", 0)))
            elif op == "metrics":
                result = store.metrics(message.get("chatId"))
            elif op == "quarantined":
                result = store.quarantined()
            elif op == "requeue":
                result = store.requeue_quarantined(message["subscription"], int(message["eventSeq"]))
            elif op == "stop":
                stop.set()
                result = {"stopping": True}
            else:
                raise ContractError("command_unknown", "Unknown op")
            write({**reply, "ok": True, "result": result})
        except ContractError as error:
            write({**reply, "ok": False, "error": {"code": error.code, "message": error.message}})
        except (KeyError, TypeError, ValueError) as error:
            write({**reply, "ok": False, "error": {"code": "command_invalid", "message": str(error)}})
        finally:
            store.close()

    def commands():
        for line in source:
            if line.strip():
                threading.Thread(target=handle, args=(line,), daemon=True).start()
        stop.set()  # The host closed the channel: this process ends with it.

    threading.Thread(target=commands, daemon=True).start()
    c = store.connection()
    cursor = c.execute("SELECT COALESCE(MAX(id), 0) FROM ui_feed").fetchone()[0]
    role, last_try, wait = "starting", 0.0, runtime.idle
    with contextlib.ExitStack() as stack:
        write({"type": "role", "role": role, "cursor": cursor, "at": iso(time.time())})
        while not stop.is_set():
            if role != "leader" and time.time() - last_try >= 1.0:
                # A follower retries leadership, so a crashed leader's work resumes in another process.
                last_try = time.time()
                try:
                    stack.enter_context(files.file_lock(lock_path, blocking=False))
                    role = "leader"
                    write({"type": "role", "role": role, "recovered": runtime.recover(), "at": iso(time.time())})
                except ContractError as error:
                    if error.code != "lock_busy":
                        raise
                    if role != "follower":
                        role = "follower"
                        write({"type": "role", "role": role, "at": iso(time.time())})
            handled = runtime.tick() if role == "leader" else 0
            rows = store.feed_since(cursor)
            if rows:
                cursor = max(r["id"] for r in rows)
                rows = [r for r in rows if not chat_id or r["chatId"] == chat_id]
                if rows:
                    write({"type": "feed", "cursor": cursor, "entries": rows, "emittedAt": time.time()})
            if handled or rows:
                wait = runtime.idle
            else:
                wait = min(runtime.max_idle, wait * 2)
                time.sleep(wait)
    return 0
