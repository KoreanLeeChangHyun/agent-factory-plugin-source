#!/usr/bin/env python3
"""One logical conductor with physical-instance pools: durable ingress, fenced turns and UI projection."""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from execution.cli import JsonArgumentParser, add_project_argument
from storage.errors import ContractError
from storage.files import emit, error_document
from conductor import queue as conductor_queue, runtime as conductor_runtime
from conductor.owners import transition as owner_transition
from conductor.queue import sends as queue_sends
from conductor.routing import commands as routing_commands, designation, infer as routing_infer
from runs import actions as run_actions
from storage import paths as runtime_paths

# The queue ledger's commands (unit P10): every chat input, with or without a conductor, waits in the ledger.
LEDGER_COMMANDS = {
    "enqueue": "Accept one chat input for an agent (idempotent by its dispatchId); it waits until a run takes it",
    "withdraw": "Withdraw an input still waiting for an agent, or dismiss one whose start failed",
    # The Human's "send now" on a waiting message (2026-12-08 interview answer 3): it leaves first once the run stops.
    "promote": "Put an input still waiting for an agent ahead of its other waiting inputs; it leaves first with the next batch",
    "queue": "An agent's queue: listed inputs with canWithdraw, why they wait and the batch that leaves next",
    "take": "Freeze the batch that may leave now under one dispatch id for exec.py send --dispatch-id",
    # One process for a send instead of `enqueue` then `take` (unit 30; E11 measured about 160 ms for the two processes).
    "enqueue-take": "Accept chat inputs for an agent in order (as enqueue), then take the batch that may leave now (as take)",
    "start-failed": "Record that a batch's send failed before any run took it",
    "requests": "Every input whose request has not ended: stage, next actor, reason and stall",
}

# Routing on the conductor queue and the project's one conductor (unit P14): the plugin decides where a chat message
# goes, writes the routing log and keeps the conductor designation.
ROUTING_COMMANDS = {
    "route": "Decide which owner of a conductor chat takes a message, log the decision and with --enqueue queue it",
    "reroute": "Move a conductor chat's queued inputs whose owner is now hidden, closed or busy to a free owner",
    "target": "A conductor chat's held target: read it, or hold #N (owner AN) or #0 (automatic) from a message or a number",
    # A session moves between single and owner (사용자님 2026-12-05, messages 54b69f92 and 27b4de82).
    "owner-detach": "Make an owner of a conductor chat a single: it leaves the chat's owners and owners' room, keeps its session",
    "owner-join": "Make a single an owner of a conductor chat with the next number; it keeps its session and records",
    "designation": "The project's one conductor chat: on or off, its chat and first session, demoted chats",
    "conductor-on": "Turn the conductor on: reopen the recorded conductor chat, or designate this chat when none is",
    "conductor-off": "Turn the conductor off; the designation stays, so ON reopens the same chat",
    "conductor-recover": "Keep one conductor among the flow records' conductor chats and demote the others",
}

DEFAULT_POLICY = {"approvalPolicy": "bypass", "reference": "development harness", "executor": "fake", "conductor": "fake"}


def build_parser():
    parser = JsonArgumentParser(prog="conductor_queue.py", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in (("responsibility", "Query required tasks, pending instructions and completion blockers"),
                       ("register-required", "Atomically register an authorized required-task manifest"),
                       ("resume-required", "Reconcile durable required tasks without launching a provider"),
                       ("role-pools", "Query canonical area role counts and exact task verification bindings"),
                       ("performers", "Query each domain's one logical performer, employment, current task, sessions and resolver state"),
                       ("memory-search", "Search memory within a reader's ownership scope; results point to their sources"),
                       ("memory-reindex", "Rebuild the memory search index from the recorded entries"),
                       ("configure-role", "Capture an existing role model and permission setting for an area"),
                       ("processing-policy", "Set the processing policy inherited only by newly accepted requests"),
                       ("hire-role", "Hire or reuse an attributed role with captured settings; native session starts on assignment"),
                       ("enroll-worker", "Adopt an explicitly attributed idle Work session with matching settings"),
                       ("pool-config", "Configure captured domain employment limits and idle reuse"),
                       ("init", "Create a chat with its captured policy (idempotent; a different policy conflicts)"),
                       ("ingest", "Accept one conversation/control/lifecycle/progress input"),
                       ("snapshot", "UI projection snapshot with its replay cursor"),
                       ("replay", "UI projection rows after a cursor; repeated state collapses to its latest version"),
                       ("metrics", "Measured accept/route/conductor/response/UI latencies and queue depths (ms)"),
                       ("quarantined", "Poison deliveries and inputs kept for operator recovery"),
                       ("requeue", "Make one quarantined delivery ready again after a fix"),
                       ("recover", "Requeue abandoned turns and list uncertain attempts (no worker is started)"),
                       ("demo", "Run a development scenario with the fake conductor and workers; prints the result"),
                       *LEDGER_COMMANDS.items(), *ROUTING_COMMANDS.items()):
        p = commands.add_parser(name, help=text)
        add_project_argument(p)
        if name in {"init", "ingest", "snapshot", "replay", "demo"}:
            p.add_argument("--chat-id", required=name != "demo", default="dev-chat" if name == "demo" else None)
        if name == "metrics":
            p.add_argument("--chat-id")
        if name in {"pool-config", "enroll-worker", "configure-role", "processing-policy", "hire-role", "register-required"}:
            p.add_argument("--input-json", required=True, help="Structured captured configuration")
        if name == "memory-search":
            p.add_argument("--reader-json", required=True, help='Reader scope, e.g. {"kind":"performer","performerId":"...","domainId":"..."}')
            p.add_argument("--query", required=True)
        if name in {"responsibility", "register-required"}:
            p.add_argument("--request-id", required=True)
        if name == "init":
            p.add_argument("--policy-json", help="Captured policy JSON; default is the fake development policy")
        if name == "ingest":
            p.add_argument("--class", dest="input_class", required=True, choices=conductor_queue.CLASSES)
            p.add_argument("--input-json", required=True, help="Input payload JSON")
        if name == "replay":
            p.add_argument("--after", type=int, default=0)
        if name == "requeue":
            p.add_argument("--subscription", required=True, choices=conductor_queue.SUBSCRIPTIONS)
            p.add_argument("--event-seq", type=int, required=True)
        if name == "demo":
            p.add_argument("--conductor-delay", type=float, default=0.6, help="Fake conductor model latency in seconds")
            p.add_argument("--checkpoint-tokens", type=int, default=4000)
            p.add_argument("--tokens-per-turn", type=int, default=9000)
            p.add_argument("--burst", type=int, default=200, help="Progress events per worker step in the flood scenario")
        if name in LEDGER_COMMANDS and name != "requests":
            p.add_argument("--agent", required=True, help="Agent whose run carries the input")
        if name == "enqueue":
            p.add_argument("--input-json", required=True,
                           help='{"dispatchId": "...", "text": "...", "messageId"?, "attachments"?: [], "execution"?: {}}')
        if name in {"withdraw", "promote"}:
            p.add_argument("--item-id", required=True, help="The input's dispatchId or messageId")
        if name == "withdraw":
            p.add_argument("--expected-revision", type=int, help="Refuse when the input changed since the screen showed it")
        if name in {"take", "enqueue-take"}:
            p.add_argument("--answer", action="store_true", help="Send the waiting inputs as the answer to the open decision")
        if name == "enqueue-take":
            p.add_argument("--input-json", action="append", default=[], dest="inputs_json", metavar="INPUT_JSON",
                           help="One input as for enqueue; repeat for several, recorded in order before the take")
        if name == "start-failed":
            p.add_argument("--dispatch-id", required=True)
            p.add_argument("--code", required=True, help="The refusal's error code")
            p.add_argument("--message", default="", help="The refusal's message")
        if name in {"route", "reroute"}:
            p.add_argument("--agent", required=True, help="The conductor chat's first session")
            p.add_argument("--chat-id", help="The chat the routing log names (default: the first session)")
            p.add_argument("--state-json", help='State the caller holds: {"owners"?: [{"agentId", "busy"?, "messages"?, ...}], '
                                                '"canAdd"?: bool, "recent"?: [], "outputs"?: []}')
        if name == "target":
            p.add_argument("--agent", required=True, help="The conductor chat's first session")
            p.add_argument("--chat-id", help="The chat the routing log names (default: the first session)")
            given = p.add_mutually_exclusive_group()
            given.add_argument("--text", help="A message; one starting with #N holds that target and returns the rest as body")
            given.add_argument("--number", type=int, help="Hold #NUMBER directly (0: automatic assignment)")
            p.add_argument("--message-id", help="The message the target came with, for the routing log")
        if name in {"owner-detach", "owner-join"}:
            p.add_argument("--agent", required=True, help="The conductor chat's first session")
            p.add_argument("--session", required=True, help="The session that moves (agent ID)")
            p.add_argument("--actor", choices=["human"], required=True, help="Only the Human moves a session")
        if name == "route":
            p.add_argument("--input-json", required=True, help='{"text", "messageId"?, "dispatchId"?, "sessionTarget"?, '
                                                               '"newSession"?, "intentAnswer"?, "execution"?: {}, ...}')
            p.add_argument("--router-answer-json", help="A router answer the caller already has (replay); no provider runs")
            p.add_argument("--router-timeout", type=float, help="Seconds before a router turn counts as stalled (default: none)")
            p.add_argument("--enqueue", action="store_true", help="Queue the message in the ledger for the chosen owner")
        if name == "conductor-on":
            p.add_argument("--chat-id", required=True, help="The chat asking to be the conductor")
            p.add_argument("--agent", help="That chat's first session, once it exists")
        if name in {"conductor-on", "conductor-recover"}:
            p.add_argument("--flows-file", required=name == "conductor-recover",
                           help="JSON list of the extension's flow records (agentFactory.controlCenter.messageFlows)")
            p.add_argument("--deleted-chat", action="append", default=[],
                           help="A chat the Human deleted from the chat list (repeatable); it is never kept or chosen")
    return parser


def ledger_command(args):
    """Run one queue-ledger command; changed snapshots are published before the document is returned."""
    binding = runtime_paths.resolve(args.project_root, home=args.runtime_home, project_id=args.project_id)
    conductor_queue.require(binding["registered"], "project_uninitialized", "Initialize the managed project first")
    agents_root = Path(binding["agentsRoot"])
    if args.command == "requests":
        return {"kind": "queue-requests", "requests": queue_sends.requests(Path(binding["runtimeRoot"]), agents_root) or []}
    ledger = queue_sends.Ledger(conductor_queue.database_path(args.project_root, runtime_home=args.runtime_home,
                                                               project_id=args.project_id))
    try:
        if args.command == "enqueue":
            result = {"kind": "queue-input", **ledger.enqueue(args.agent, json.loads(args.input_json))}
        elif args.command == "withdraw":
            result = {"kind": "queue-input", **ledger.withdraw(args.agent, args.item_id,
                                                                expected_revision=args.expected_revision)}
        elif args.command == "promote":
            result = {"kind": "queue-input", **ledger.promote(args.agent, args.item_id)}
        elif args.command == "start-failed":
            result = {"kind": "queue-start-failed", **ledger.start_failed(args.agent, args.dispatch_id, args.code, args.message)}
        elif args.command == "enqueue-take":
            result = enqueue_take(ledger, agents_root, args)
        else:
            queue_sends.require_agent(args.agent)
            agent = run_actions.load(agents_root, args.agent)
            if args.command == "take":
                result = {"kind": "queue-batch", **ledger.take(args.agent, agent, answer=args.answer)}
            else:
                result = {"kind": "queue", "agentId": args.agent, **ledger.view(args.agent, agent)}
    finally:
        ledger.close()
    if args.command != "queue":
        from screen import publish as screen_publish
        screen_publish.publish_quietly(args.project_root)
    return result


def enqueue_take(ledger, agents_root, args):
    """`enqueue` for each input in order, then `take`, on one ledger connection. The document is `take`'s batch plus
    `enqueued`, each input as `enqueue` returns it. A refused input ends the command with its refusal before the take;
    the inputs recorded before it stay recorded (enqueue is idempotent by dispatchId, so a retry records them once)."""
    queue_sends.require_agent(args.agent)
    enqueued = []
    try:
        for value in args.inputs_json:
            enqueued.append(ledger.enqueue(args.agent, json.loads(value)))
    except (ContractError, ValueError):
        if enqueued:  # The inputs recorded before the refusal are on the screen too.
            from screen import publish as screen_publish
            screen_publish.publish_quietly(args.project_root)
        raise
    batch = ledger.take(args.agent, run_actions.load(agents_root, args.agent), answer=args.answer)
    return {"kind": "queue-batch", **batch, "enqueued": enqueued}


def routing_command(args):
    """Run one routing or designation command; changed snapshots are published before the document is returned."""
    binding = runtime_paths.resolve(args.project_root, home=args.runtime_home, project_id=args.project_id)
    conductor_queue.require(binding["registered"], "project_uninitialized", "Initialize the managed project first")
    runtime_root, agents_root = Path(binding["runtimeRoot"]), Path(binding["agentsRoot"])
    flows = json.loads(Path(args.flows_file).read_text(encoding="utf-8")) if getattr(args, "flows_file", None) else []
    if args.command == "designation":
        return {"kind": "conductor-designation", "conductor": designation.view(runtime_root, agents_root)}
    if args.command == "conductor-on":
        result = {"kind": "conductor-designation", **designation.turn_on(runtime_root, agents_root, chat_id=args.chat_id,
                                                                         agent_id=args.agent, flows=flows,
                                                                         deleted=args.deleted_chat)}
    elif args.command == "conductor-off":
        result = {"kind": "conductor-designation", "conductor": designation.turn_off(runtime_root)}
    elif args.command == "conductor-recover":
        result = {"kind": "conductor-designation", **designation.recover(runtime_root, agents_root, flows,
                                                                         args.deleted_chat)}
    elif args.command in ("owner-detach", "owner-join"):
        move = owner_transition.detach_as if args.command == "owner-detach" else owner_transition.join_as
        result = move(runtime_root, agents_root, None, args.agent, args.session, args.actor)
    elif args.command == "target":
        result = routing_commands.target(runtime_root, primary=args.agent, chat_id=args.chat_id, text=args.text,
                                         value=args.number, message_id=args.message_id)
    else:
        state = json.loads(args.state_json) if args.state_json else None
        ledger = conductor_queue.database_path(args.project_root, runtime_home=args.runtime_home, project_id=args.project_id)
        if args.command == "reroute":
            result = routing_commands.reroute(runtime_root, agents_root, ledger, primary=args.agent, chat_id=args.chat_id,
                                              overrides=state)
        else:
            answer = json.loads(args.router_answer_json) if args.router_answer_json else None
            infer = ((lambda *_: answer) if args.router_answer_json else
                     (lambda *call: routing_infer.provider_infer(*call, timeout=args.router_timeout)))
            result = routing_commands.route(runtime_root, agents_root, ledger if args.enqueue else None, primary=args.agent,
                                            message=json.loads(args.input_json), chat_id=args.chat_id, overrides=state,
                                            infer=infer)
    from screen import publish as screen_publish
    screen_publish.publish_quietly(args.project_root)
    return result


def store_for(args):
    store = conductor_queue.Store(conductor_queue.database_path(args.project_root, runtime_home=args.runtime_home, project_id=args.project_id))
    store.project_root = args.project_root
    return store


def runtime_for(store, args):
    fake = conductor_runtime.FakeConductor(delay=args.conductor_delay, tokens_per_turn=args.tokens_per_turn,
                                           checkpoint_tokens=args.checkpoint_tokens)
    executors = {"fake": conductor_runtime.FakeExecutor(store),
                 "managed": conductor_runtime.ManagedExecutor(store, args.project_root)}
    conductors = {"fake": fake, "managed": conductor_runtime.ManagedConductor(args.project_root, store)}
    return conductor_runtime.Runtime(store, conductors=conductors, executors=executors)


def demo(store, args):
    """Two independent requests in parallel, a follow-up, a progress flood with a cancel, and the metrics."""
    chat = args.chat_id
    store.ensure_chat(chat, DEFAULT_POLICY)
    runtime = runtime_for(store, args)
    stop = threading.Event()
    loop = threading.Thread(target=lambda: [runtime.tick() or time.sleep(0.005) for _ in iter(stop.is_set, True)], daemon=True)
    loop.start()
    stamp = str(int(time.time() * 1000))
    send = lambda key, text, **extra: store.ingest(chat, "conversation", {"clientMessageId": key + "-" + stamp, "text": text,
                                                                         **extra}, sent_at=time.time())
    send("a", "보고서 초안 작업 2개 2초", relation="new")
    send("b", "테스트 정리 작업 3개 3초 폭주=%d" % args.burst, relation="new")

    def wait(predicate, limit=60):
        end = time.time() + limit
        while time.time() < end:
            if predicate():
                return True
            time.sleep(0.05)
        return False
    c = store.connection()
    wait(lambda: c.execute("SELECT COUNT(*) FROM delegations").fetchone()[0] >= 5)
    first = c.execute("SELECT id, version FROM requests ORDER BY created_at LIMIT 1").fetchone()
    send("a2", "첫 요청 후속: 표 형식으로 정리", requestId=first["id"])
    flood = c.execute("SELECT id, version FROM requests ORDER BY created_at DESC LIMIT 1").fetchone()
    wait(lambda: c.execute("SELECT COUNT(*) FROM inputs WHERE class='progress'").fetchone()[0] >= args.burst)
    cancel_sent = time.time()
    flood = c.execute("SELECT id, version FROM requests WHERE id=?", (flood["id"],)).fetchone()
    store.ingest(chat, "control", {"commandId": "cancel-" + stamp, "action": "cancel", "requestId": flood["id"],
                                   "expectedVersion": flood["version"]}, sent_at=cancel_sent)
    wait(lambda: c.execute("SELECT COUNT(*) FROM requests WHERE status NOT IN ('completed','cancelled')").fetchone()[0] == 0, 90)
    wait(lambda: not runtime.turns)
    stop.set()
    loop.join()
    runtime.drain(10)
    cancel = c.execute("SELECT routed_at - accepted_at FROM inputs WHERE class='control' ORDER BY seq DESC LIMIT 1").fetchone()[0]
    requests = [dict(r) for r in c.execute("SELECT id, conductor_id, status, version FROM requests WHERE chat_id=?", (chat,))]
    return {"kind": "conductor-queue-demo", "chatId": chat, "requests": requests,
            "conductors": c.execute("SELECT COUNT(*) FROM conductors WHERE chat_id=?", (chat,)).fetchone()[0],
            "progressInputs": c.execute("SELECT COUNT(*) FROM inputs WHERE class='progress'").fetchone()[0],
            "cancelRouteMs": round(cancel * 1000, 2), "metrics": store.metrics(chat)}


def main(argv=None):
    try:
        args = build_parser().parse_args(argv)
        if args.command in LEDGER_COMMANDS:
            emit(ledger_command(args))
            return 0
        if args.command in ROUTING_COMMANDS:
            emit(routing_command(args))
            return 0
        store = store_for(args)
        if args.command == 'responsibility':
            result = store.responsibility.view(store.connection(), args.request_id)
        elif args.command == 'role-pools':
            result = store.roles.projection(store.connection())
        elif args.command == 'performers':
            result = store.performers.projection(store.connection())
        elif args.command == 'memory-search':
            result = {'entries': store.performers.search(json.loads(args.reader_json), args.query)}
        elif args.command == 'memory-reindex':
            result = {'entries': store.performers.reindex()}
        elif args.command == 'resume-required':
            with store.tx() as c:
                result = {'reconciled': store.responsibility.reconcile(c)}
        elif args.command in ('configure-role', 'processing-policy', 'hire-role', 'register-required'):
            value = json.loads(args.input_json)
            with store.tx() as c:
                if args.command == 'register-required':
                    result = store.responsibility.register(c, args.request_id, value['tasks'], value['source'])
                elif args.command == 'hire-role':
                    result = store.roles.hire(c, value['area'], value['profile'], value['settings'], value['reference'])
                else:
                    store.roles.configure(c, value['areaId'], value['reference'], route=value.get('route'), profile=value.get('profile'), settings=value.get('settings'))
                    result = store.roles.projection(c)
        elif args.command == 'enroll-worker':
            value = json.loads(args.input_json)
            result = store.pool.enroll_worker(value['chatId'], value['agentId'], value['area'], value['reference'])
        elif args.command == 'pool-config':
            value = json.loads(args.input_json)
            result = store.pool.configure(value['configuration'], value['reference'])
        elif args.command == "init":
            result = store.ensure_chat(args.chat_id, json.loads(args.policy_json) if args.policy_json else DEFAULT_POLICY)
        elif args.command == "ingest":
            result = store.ingest(args.chat_id, args.input_class, json.loads(args.input_json), sent_at=time.time())
        elif args.command == "snapshot":
            result = store.ui_snapshot(args.chat_id)
        elif args.command == "replay":
            result = store.ui_replay(args.chat_id, args.after)
        elif args.command == "metrics":
            result = store.metrics(args.chat_id)
        elif args.command == "quarantined":
            result = store.quarantined()
        elif args.command == "requeue":
            result = store.requeue_quarantined(args.subscription, args.event_seq)
        elif args.command == "recover":
            result = store.recover()
        else:
            result = demo(store, args)
        emit(result)
        return 0
    except ContractError as error:
        emit(error_document(error.code, error.message))
        return 2
    except (OSError, ValueError, KeyError, TypeError) as error:
        emit(error_document("conductor_queue_input_invalid", str(error)))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
