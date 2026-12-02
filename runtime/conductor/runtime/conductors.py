"""Conductor drivers: the fake development conductor and the managed LLM conductor.

Moved from `conductor/runtime.py` (refactoring unit P4), which still exports these names.
"""
from __future__ import annotations

import json
import re
import threading
import time
import types
from pathlib import Path
from contracts import status as run_status
from storage.errors import ContractError
from conductor.queue import DELEGATION_TERMINAL, StaleOwner


HANGUL = re.compile("[가-힣]")


class FakeConductor:
    """Deterministic stand-in for a conductor model: interpret, plan, delegate, synthesize.

    It sleeps to imitate model latency, so inputs arriving meanwhile wait in the
    conductor's mailbox until the next turn boundary, exactly as with a real session.
    """

    def __init__(self, *, delay=0.6, chunk_delay=0.12, tokens_per_turn=9000, window=100000, checkpoint_tokens=4000):
        self.delay, self.chunk_delay = delay, chunk_delay
        self.tokens_per_turn, self.window, self.checkpoint_tokens = tokens_per_turn, window, checkpoint_tokens
        self.used = {}
        self.lock = threading.Lock()

    @staticmethod
    def plan(text, *, followup=False):
        lower = text.lower()
        count = re.search(r"(\d+)\s*(?:개|tasks?\b)|tasks?\s*=\s*(\d+)", lower)
        seconds = re.search(r"(\d+(?:\.\d+)?)\s*(?:s\b|sec|초)", lower)
        burst = re.search(r"(?:burst|폭주)\s*=?\s*(\d+)", lower)
        question = lower.rstrip().endswith("?") and not count
        # A follow-up refines the owner's plan; it adds workers only when it asks for them explicitly.
        tasks = 0 if question else int(count.group(1) or count.group(2)) if count else 0 if followup else 2
        return {"tasks": tasks, "durationMs": int(float(seconds.group(1)) * 1000) if seconds else 3000,
                "failOnce": "fail-once" in lower or "실패 1회" in text, "progressBurst": int(burst.group(1)) if burst else 0}

    def turn(self, context, stream):
        time.sleep(self.delay)
        commands = []
        for request_id, request in context["requests"].items():
            say = (lambda k, e: k) if HANGUL.search(request["title"]) else (lambda k, e: e)
            items = [item for item in context["items"] if item["request_id"] == request_id]
            delegations = request["delegations"]
            if request["status"] == "decomposed":
                children = context.get("children", {}).get(request_id, [])
                if children and all(ch["status"] in run_status.CLOSED for ch in children):
                    commands.append({"type": "reply", "requestId": request_id, "final": True,
                                     "text": say("분리된 수행 결과를 종합했습니다.", "Separated intents have finished.")})
                continue
            if request["status"] in ("cancelled", "cancelling"):
                if any(i["kind"] == "request-cancelled" for i in items):
                    commands.append({"type": "reply", "requestId": request_id,
                                     "text": say("요청 취소를 확인했습니다. 이미 끝난 수행 결과는 그대로 보존됩니다.",
                                                 "Cancellation acknowledged. Work that already finished keeps its result.")})
                continue
            commands.extend({'type': 'delegate', 'requestId': request_id, **item['payload']} for item in [i for i in items if i['kind'] == 'required-task'])
            for item in [i for i in items if i["kind"] == "user-message"]:
                if item['payload'].get('instructionId'):
                    coverage = [t['id'] for t in context.get('responsibility', {}).get(request_id, {}).get('tasks', [])]
                    commands.append({'type': 'ack-instruction', 'requestId': request_id, 'instructionId': item['payload']['instructionId'], 'taskIds': coverage, 'evidence': 'Fake driver applied exact accepted input'})
                if context.get('responsibility', {}).get(request_id, {}).get('tasks'):
                    continue
                lines = [line.split(":", 1)[1].strip() for line in item["payload"]["text"].splitlines()
                         if line.lower().startswith(("independent:", "독립:"))]
                if len(lines) > 1 and not request.get("intent") and not delegations:
                    commands.append({"type": "split", "requestId": request_id, "intents": [
                        {"key": str(n), "title": line, "reason": "explicit independent development scenario",
                         "spec": {"goal": line, "completionCriteria": line, "writeScope": [], "workspace": {"mode": "read-only"}}}
                        for n, line in enumerate(lines)]})
                    continue
                plan = self.plan(item["payload"]["text"], followup=bool(delegations))
                key = "msg-" + item["id"]
                if plan["tasks"] and not delegations:
                    text = say("요청을 이해했습니다. 작업을 %d개로 나누어 수행자에게 맡기고 결과를 종합하겠습니다." % plan["tasks"],
                               "Understood. I will split this into %d tasks for workers and combine the results." % plan["tasks"])
                elif plan["tasks"]:
                    text = say("후속 요청을 반영해 작업 %d개를 추가합니다." % plan["tasks"],
                               "Follow-up applied: adding %d tasks." % plan["tasks"])
                elif delegations:
                    text = say("후속 요청을 현재 계획에 반영했습니다.", "Follow-up applied to the current plan.")
                else:
                    text = say("답변드립니다: 이 요청은 수행자 위임 없이 지휘자가 바로 응답합니다.",
                               "Answer: this request needs no worker; the conductor replies directly.")
                for part in self.chunks(text):
                    try:
                        stream(request_id, part, key)
                    except StaleOwner:
                        return [], None  # Ownership moved during the turn: stop writing.
                    time.sleep(self.chunk_delay)
                open_delegations = [d for d in delegations if d["status"] not in DELEGATION_TERMINAL]
                commands.append({"type": "reply", "requestId": request_id, "messageKey": key, "text": text,
                                 "final": not plan["tasks"] and not open_delegations})
                commands.extend({"type": "delegate", "requestId": request_id,
                                     "title": say("작업 %d: %s" % (index + 1, request["title"]),
                                                  "Task %d: %s" % (index + 1, request["title"])),
                                     "spec": {"goal": item["payload"]["text"], "part": index + 1, "of": plan["tasks"],
                                              "durationMs": plan["durationMs"], "failOnce": plan["failOnce"] and index == 0,
                                              "workerQuestion": "ask-worker" in item["payload"]["text"], "progressBurst": plan["progressBurst"], "writeScope": [], "workspace": {"mode": "read-only"}}} for index in range(plan["tasks"]))
            # Late and conflicting results settle the plan but are never summarized as current results.
            results = [i for i in items if i["kind"] in ("delegation-result", "worker-question", "late-result", "result-conflict")]
            if results and not any(i["kind"] == "user-message" for i in items):
                states = {d["id"]: d for d in delegations}
                for item in results:
                    d = item["payload"].get("delegation") or {}
                    states[d.get("id")] = {**states.get(d.get("id"), {}), **d}
                done = [d for d in states.values() if d.get("status") in DELEGATION_TERMINAL]
                if len(done) == len(states):
                    lines = ["- %s: %s" % (d["title"], d["status"] if (d.get("admission") or {}).get("current", True)
                                           else say("반영하지 않음(%s)", "not applied (%s)") % d["admission"]["reason"])
                             for d in sorted(states.values(), key=lambda d: d["title"])]
                    commands.append({"type": "reply", "requestId": request_id, "final": True,
                                     "text": say("모든 작업이 끝났습니다. 결과를 종합합니다.\n", "All tasks finished. Summary:\n")
                                     + "\n".join(lines)})
                else:
                    commands.append({"type": "reply", "requestId": request_id,
                                     "text": say("수행 결과를 받았습니다 (%d/%d 완료)." % (len(done), len(states)),
                                                 "Received a result (%d/%d done)." % (len(done), len(states)))})
        return commands, self.usage(context)

    @staticmethod
    def chunks(text):
        words = text.split(" ")
        third = max(1, len(words) // 3)
        return [" ".join(words[i:i + third]) + (" " if i + third < len(words) else "") for i in range(0, len(words), third)]

    def usage(self, context):
        key = (context["conductorId"], context["slot"], context["epoch"])
        with self.lock:
            base = self.checkpoint_tokens if context["epoch"] else 0
            self.used[key] = self.used.get(key, base) + self.tokens_per_turn
            return {"usedTokens": self.used[key], "contextWindowTokens": self.window}


CONDUCTOR_INSTRUCTIONS = """You are a physical instance of ONE logical conductor in Agent Factory's shared chat queue, never a separate logical conductor.
The domain area is your responsibility and A/B are execution handoff slots.
Confirmed fixedDecisions are immutable, outside compression; preserve their exact values and sources.
Current pendingQuestions carry authoritative question ownership, overriding old checkpoint slot fields.
Every delegate must declare writeScope paths.
Register every authorized deliverable and mandatory follow-up using register-required (stable key, title, spec, prerequisites); delegate each required task with obligationId. Acknowledge pending instructions with ack-instruction and explicit coverage/evidence. A model turn ending is not request completion. Internal capacity/dependency waits do not require new approval. For a genuine Human decision, ask with decisionKind/decisionScope, reason, impact, target, alternatives and recommendation when available; preserve free-text answers and keep independent eligible tasks progressing. Never silently omit required follow-ups or receipts.
Every intent must have an explicit existing domainId area; ask when uncertain.
You own the requests listed under "requests": interpret them, plan, delegate bounded work to workers
and synthesize worker results into the answer. You never implement work yourself.
Before delegation, identify independent goals in each user-message. For two or more goals use
{"type":"split","requestId":ID,"intents":[{"key":TEXT,"title":TEXT,"reason":TEXT,
 "dependsOn":[KEY],"spec":{"goal":TEXT,"completionCriteria":TEXT,"writeScope":[PROJECT_RELATIVE_PATH],
 "sharedResources":[RESOURCE],"workspace":{"mode":"read-only"|"shared"|"code",
 "repositories":[{"path":PROJECT_RELATIVE_REPOSITORY,"targetBranch":BRANCH,"checks":[[EXECUTABLE,ARG]]}]}}}]}
Only split independently assessable goals. Dependencies name intent keys; do not parallelize overlapping
write scopes or shared mutable state. Code work that could run alongside another writer uses code
workspace isolation with exact repositories, existing target branches and real check argv arrays.
Shared is sequential; read-only writes nothing. Ask when goals, ownership, repositories or checks are
unclear. Never guess these from IDs. Follow-ups retain their requestId. A request with intent already
contains a bounded plan: delegate that goal without splitting again. Parent synthesis uses children.
Return ONLY one JSON object (no prose) of the form
{"commands": [ ... ]} where each command is one of
  {"type": "reply", "requestId": ID, "text": TEXT, "final": BOOLEAN}
  {"type": "delegate", "requestId": ID, "title": TEXT, "spec": {"goal": TEXT, "completionCriteria": TEXT,
     "inputs": [TEXT], "writeScope": [PATH]}}
  {"type": "ask", "requestId": ID, "text": QUESTION, "reason": TEXT, "impact": TEXT, "alternatives": [TEXT]}
  {"type": "register-required", "requestId": ID, "tasks": [{"key": KEY, "title": TEXT, "spec": SPEC, "prerequisites": [KEY]}]}
  {"type": "ack-instruction", "requestId": ID, "instructionId": ID, "taskIds": [REQUIRED_TASK_ID], "evidence": TEXT}
Use only requestIds from "requests". A final reply is allowed only when that request has no open
delegation. Integrate only "delegation-result" items whose delegation admission is current. A "late-result"
(cancelled, superseded or earlier-revision assignment) stays on record but never changes the current answer.
A "result-conflict" means one result key arrived with different content: do not pick one silently; re-judge,
re-delegate or ask. A user-message with "revision" replaces the request's direction from that revision on;
earlier revisions and the original text stay as history, and a new message without it is never a cancellation. Answer in the user's language. "checkpoint", when present, is your predecessor's confirmed
decisions, pending inputs, open delegations and processing position; continue from it."""


def parse_commands(text):
    """The conductor's committed output: one JSON object with a commands list, nothing inferred."""
    if not isinstance(text, str):
        raise ContractError("conductor_output", "Conductor returned no text")
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ContractError("conductor_output", "Conductor output has no JSON object")
    try:
        value = json.loads(text[start:end + 1])
    except ValueError as error:
        raise ContractError("conductor_output", "Conductor output is not valid JSON") from error
    commands = value.get("commands") if isinstance(value, dict) else None
    if not isinstance(commands, list) or not all(isinstance(c, dict) and c.get("type") in {"reply", "delegate", "ask", "split", "register-required", "ack-instruction"}
                                                 for c in commands):
        raise ContractError("conductor_output", "Conductor output needs an explicitly supported fenced command list")
    return commands


class ManagedConductor:
    """LLM conductor over the existing managed lifecycle: exec.py submit/send, provider adapter, policy.

    Each conductor slot (A/B of the handoff reducer) is one managed agent with its own native
    session, so a compaction switch hands the next turn to a fresh session that receives the
    checkpoint. The turn's dispatch ID is derived from the turn ID: a recovered turn finds an
    accepted run instead of submitting twice. Answers are committed whole (no token streaming).
    """

    def __init__(self, project_root, store, *, poll_seconds=1.0, backend=None):
        from conductor.backend import ManagedBackend
        self.store, self.poll = store, poll_seconds
        self.project_root = Path(project_root)
        store.project_root = self.project_root
        owner = types.SimpleNamespace(root=Path(project_root), path=store.path, chat_id="conductor-queue")
        self.backend = backend or ManagedBackend(owner)

    @staticmethod
    def agent_id(context):
        return "cq-%s-%s" % (context["conductorId"].split("-", 1)[1], context["slot"].lower())

    def request(self, context):
        policy = context["policy"]
        settings = policy["conductorSettings"]
        agent = self.agent_id(context)
        sessions = Path(self.store.path).parent / "agents" / agent / "session.json"
        payload = {k: context[k] for k in ("conductorId", "slot", "epoch", "turnId", "checkpoint", "items", "requests", "children", "fixedDecisions", "responsibility", "pendingQuestions", "areaCatalog", "area", "logicalConductorId")}
        payload["workspacePolicy"] = {"workIsolation": policy.get("workIsolation", False), "projectRoot": str(self.project_root)}
        return {"run": {"dispatchId": "cq-" + context["turnId"]},
                "session": {"agentId": agent, "managedCreated": sessions.exists(), "role": "conversation",
                            "settings": settings, "handoff": None, "area": context.get("area")},
                "message": {"kind": "question", "taskId": None,
                            "text": CONDUCTOR_INSTRUCTIONS + "\n\n" + json.dumps(payload, ensure_ascii=False)},
                "task": None,
                "policy": {"sandbox": policy.get("conductorSandbox", "read-only"),
                           "approvalPolicy": policy["approvalPolicy"], "reference": policy["reference"]}}

    def turn(self, context, stream):
        request = self.request(context)
        run = self.backend.lookup(request) or self.backend.submit(request)
        agent = request["session"]["agentId"]
        while run.get("status") not in run_status.RUN_FINISHED:
            time.sleep(self.poll)
            run = self.backend.call(["status", "--agent", agent, "--run-id", run["runId"]]).get("run") or run
        if run["status"] != "completed":
            raise ContractError("conductor_run_" + run["status"].replace("-", "_"), "Conductor run did not complete")
        text = Path(run["resultPath"]).read_text(encoding="utf-8") if run.get("resultPath") else run.get("response")
        usage = run.get("contextUsage") or {}
        observed = ({"usedTokens": usage["usedTokens"], "contextWindowTokens": usage["contextWindowTokens"]}
                    if type(usage.get("usedTokens")) is int and type(usage.get("contextWindowTokens")) is int else None)
        return parse_commands(text), observed
