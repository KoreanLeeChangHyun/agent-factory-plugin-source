"""The conductor queue ledger: schema, constants, connections, ingress and record shapes.

The storage part of `conductor.queue.Store` (refactoring unit P4). `Ledger` holds the connection, transaction,
outbox and ingress plumbing and the public record shapes; the routing, control, turn and consumer parts are
mixins in their own modules, composed into `Store` by `conductor/queue.py`.
"""
from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from contracts import status as run_status
from conductor import (
    performers as conductor_performers,
    pool as conductor_pool,
    responsibility as conductor_responsibility,
    roles as conductor_roles,
)
from storage import paths
from storage.errors import ContractError


SCHEMA_VERSION = 1


CLASSES = ("control", "conversation", "lifecycle", "progress")


# Inputs taken per class in one router pass: every class is served on every pass, so
# a progress flood delays other classes by at most one bounded batch and never drops.
WEIGHTS = {"control": 16, "conversation": 16, "lifecycle": 32, "progress": 256}


# Queue depth reported to producers as a slow-down signal; nothing is rejected.
BACKPRESSURE_DEPTH = {"control": 64, "conversation": 64, "lifecycle": 512, "progress": 2048}


# memory applies memory-update intents after the ledger commit; it is replayable like every subscription.
SUBSCRIPTIONS = ("conductor", "executor", "ui", "memory")


POISON_ATTEMPTS = 3


OPEN_REQUEST = ("accepted", "planning", "delegated", "awaiting-synthesis", "cancelling", "decomposed", "queued-for-instance")


DELEGATION_TERMINAL = tuple(sorted(run_status.OUTCOMES))


ATTEMPT_TERMINAL = tuple(sorted(run_status.OUTCOMES | {"lost"}))


# Human controls for employment, resolver, skills, memory and undecided policy (performer ledger).
PERFORMER_ACTIONS = frozenset({"hire-performer", "reconfigure-performer", "replace-performer", "retire-performer",
                               "escalate-resolver", "configure-resolver", "configure-chat-resolver", "configure-performer-policy", "register-skill",
                               "approve-skill", "revoke-skill", "write-memory", "approve-memory", "propose-skill"})


ROUTES = {
    "delegation-created": ("executor", "ui"), "delegation-unblocked": ("executor", "ui"), "delegation-approved": ("executor", "ui"),
    "attempt-retry": ("executor", "ui"), "worker-answer": ("executor", "ui"), "workspace-action": ("executor", "ui"), "delegation-cancel-requested": ("executor", "ui"),
    "delegation-completed": ("conductor", "ui"), "delegation-failed": ("conductor", "ui"),
    "delegation-cancelled": ("conductor", "ui"), "worker-question": ("conductor", "ui"),
    "request-cancelled": ("conductor", "ui"),
    "resolver-engaged": ("executor", "ui"), "memory-update-intent": ("memory",),
    # A result whose idempotency key repeats with different content is a contradiction for the conductor to judge.
    "result-conflict": ("conductor", "ui"),
}


class StaleOwner(ContractError):
    def __init__(self, message):
        super().__init__("stale_owner", message)


class SimulatedCrash(BaseException):
    """Fault injection: abandons the process path without running cleanup handlers."""


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def ident(prefix):
    return prefix + "-" + uuid.uuid4().hex[:16]


def iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def require(condition, code, message):
    if not condition:
        raise ContractError(code, message)


def database_path(project_root, *, runtime_home=None, project_id=None):
    binding = paths.resolve(project_root, home=runtime_home, project_id=project_id)
    paths.require_ready(binding)
    require(binding["registered"], "project_uninitialized", "Initialize the managed project first")
    return Path(binding["runtimeRoot"]) / "conductor-queue.sqlite3"


SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS chats(id TEXT PRIMARY KEY, policy TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS inbox(dedup_key TEXT PRIMARY KEY, input_id TEXT NOT NULL, payload_hash TEXT NOT NULL,
  accepted_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS inputs(seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL, chat_id TEXT NOT NULL,
  class TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL, status TEXT NOT NULL, sent_at REAL,
  accepted_at REAL NOT NULL, routed_at REAL, reason TEXT, request_id TEXT, conductor_id TEXT,
  failures INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS inputs_pending ON inputs(status, class, seq);
CREATE TABLE IF NOT EXISTS conductors(id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
  status TEXT NOT NULL, handoff TEXT NOT NULL, turn_id TEXT, turn_started_at REAL, checkpoint TEXT,
  usage TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS requests(id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, conductor_id TEXT NOT NULL,
  owner_epoch INTEGER NOT NULL, parent_id TEXT, title TEXT NOT NULL, status TEXT NOT NULL, version INTEGER NOT NULL,
  received_at REAL NOT NULL, first_response_at REAL, final_at REAL, created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS mailbox(seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL,
  conductor_id TEXT NOT NULL, request_id TEXT, kind TEXT NOT NULL, payload TEXT NOT NULL, status TEXT NOT NULL,
  turn_id TEXT, enqueued_at REAL NOT NULL, delivered_at REAL, processed_at REAL, source TEXT NOT NULL,
  failures INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS mailbox_queued ON mailbox(conductor_id, status, seq);
CREATE TABLE IF NOT EXISTS delegations(id TEXT PRIMARY KEY, request_id TEXT NOT NULL, chat_id TEXT NOT NULL,
  conductor_id TEXT NOT NULL, title TEXT NOT NULL, spec TEXT NOT NULL, status TEXT NOT NULL, version INTEGER NOT NULL,
  attempt_id TEXT NOT NULL, attempt_count INTEGER NOT NULL, max_attempts INTEGER NOT NULL,
  cancel_requested INTEGER NOT NULL DEFAULT 0, result TEXT, error TEXT, created_at REAL NOT NULL,
  updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS attempts(id TEXT PRIMARY KEY, delegation_id TEXT NOT NULL, number INTEGER NOT NULL,
  status TEXT NOT NULL, backend TEXT NOT NULL, external TEXT, started_at REAL, ended_at REAL, progress TEXT,
  error TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL, chat_id TEXT,
  type TEXT NOT NULL, payload TEXT NOT NULL, created_at REAL NOT NULL, published INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS events_unpublished ON events(published, seq);
CREATE TABLE IF NOT EXISTS deliveries(subscription TEXT NOT NULL, event_seq INTEGER NOT NULL, status TEXT NOT NULL,
  failures INTEGER NOT NULL DEFAULT 0, last_error TEXT, available_at REAL NOT NULL, acked_at REAL,
  PRIMARY KEY(subscription, event_seq));
CREATE INDEX IF NOT EXISTS deliveries_ready ON deliveries(subscription, status, event_seq);
CREATE TABLE IF NOT EXISTS consumer_inbox(subscription TEXT NOT NULL, event_id TEXT NOT NULL, applied_at REAL NOT NULL,
  PRIMARY KEY(subscription, event_id));
CREATE TABLE IF NOT EXISTS ui_state(key TEXT PRIMARY KEY, chat_id TEXT NOT NULL, kind TEXT NOT NULL,
  payload TEXT NOT NULL, version INTEGER NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS ui_feed(id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL, kind TEXT NOT NULL,
  key TEXT NOT NULL, version INTEGER NOT NULL, payload TEXT NOT NULL, event_seq INTEGER NOT NULL,
  event_at REAL NOT NULL, applied_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS ui_feed_chat ON ui_feed(chat_id, id);
CREATE TABLE IF NOT EXISTS intent_plans(request_id TEXT PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS request_intents(request_id TEXT PRIMARY KEY, parent_id TEXT NOT NULL, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS operator_effects(id TEXT PRIMARY KEY, payload TEXT NOT NULL, status TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS attempt_waits(attempt_id TEXT PRIMARY KEY, reason TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ops(id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, detail TEXT NOT NULL,
  at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS request_revisions(request_id TEXT NOT NULL, revision INTEGER NOT NULL, kind TEXT NOT NULL,
  text TEXT NOT NULL, input_id TEXT, source TEXT NOT NULL, created_at REAL NOT NULL, PRIMARY KEY(request_id, revision));
CREATE TABLE IF NOT EXISTS input_conflicts(id INTEGER PRIMARY KEY AUTOINCREMENT, dedup_key TEXT NOT NULL,
  input_id TEXT NOT NULL, chat_id TEXT NOT NULL, class TEXT NOT NULL, payload_hash TEXT NOT NULL, payload TEXT NOT NULL,
  received_at REAL NOT NULL, UNIQUE(dedup_key, payload_hash));
"""


class Ledger:
    """SQLite plumbing, chats and ingress, request revisions and correlation, public record shapes."""

    def __init__(self, path, *, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        self.local = threading.local()
        self.faults = {}
        self.pool = conductor_pool.Pool(self)
        self.responsibility = conductor_responsibility.Responsibility(self)
        self.roles = conductor_roles.Roles(self)
        self.performers = conductor_performers.Performers(self)
        with self.tx() as c:
            for statement in filter(str.strip, (SCHEMA + conductor_pool.SCHEMA + conductor_responsibility.SCHEMA + conductor_roles.SCHEMA
                                                + conductor_performers.SCHEMA).split(";")):
                c.execute(statement)
            c.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('schemaVersion', ?)", (str(SCHEMA_VERSION),))
            for name in SUBSCRIPTIONS:
                c.execute("INSERT OR IGNORE INTO meta(key, value) VALUES(?, '0')", ("relay:" + name,))

    # -- plumbing -------------------------------------------------------------
    def connection(self):
        conn = getattr(self.local, "conn", None)
        if conn is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.path), isolation_level=None, timeout=60, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=60000")
            self.local.conn = conn
        return conn

    def close(self):
        conn = getattr(self.local, "conn", None)
        if conn is not None:
            conn.close()
            self.local.conn = None

    @contextlib.contextmanager
    def tx(self):
        c = self.connection()
        c.execute("BEGIN IMMEDIATE")
        try:
            yield c
        except BaseException:
            c.execute("ROLLBACK")
            raise
        else:
            c.execute("COMMIT")

    def fault(self, name, **context):
        hook = self.faults.get(name)
        if hook and hook(**context):
            raise SimulatedCrash(name)

    def event(self, c, chat_id, kind, payload, *, key=None):
        """Outbox append inside the caller's transaction; a stable key makes it idempotent."""
        eid = "ev-" + (digest([kind, key])[:24] if key else uuid.uuid4().hex[:24])
        cur = c.execute("INSERT OR IGNORE INTO events(id, chat_id, type, payload, created_at) VALUES(?,?,?,?,?)",
                        (eid, chat_id, kind, json.dumps(payload, ensure_ascii=False), self.clock()))
        return eid if cur.rowcount else None

    def op(self, c, kind, **detail):
        """Observability record: identifiers and codes only, never message text or secrets."""
        c.execute("INSERT INTO ops(kind, detail, at) VALUES(?,?,?)", (kind, json.dumps(detail, sort_keys=True), self.clock()))

    @staticmethod
    def row(c, sql, *args):
        value = c.execute(sql, args).fetchone()
        return dict(value) if value else None

    # -- chats and ingress ------------------------------------------------------
    def ensure_chat(self, chat_id, policy):
        require(isinstance(chat_id, str) and chat_id and len(chat_id) <= 200, "chat_id", "Chat ID required")
        require(policy.get("approvalPolicy") in {"bypass", "required"} and policy.get("reference"),
                "authority_missing", "Captured approval policy and authorization reference required")
        require(policy.get("executor") in {"fake", "managed"} and policy.get("conductor") in {"fake", "managed"},
                "driver_unsupported", "Conductor and executor drivers are fake or managed")
        if policy["conductor"] == "managed":
            # The LLM conductor runs through exec.py with captured settings; nothing is chosen for the Human.
            require(isinstance(policy.get("conductorSettings"), dict) and policy["conductorSettings"].get("model"),
                    "authority_missing", "Managed conductor needs the captured conductor model settings")
        if policy["executor"] == "managed":
            # Managed delegations keep the existing exec.py authority and model selection; nothing is inferred.
            require(policy.get("sandbox") in {"read-only", "workspace-write", "danger-full-access"}
                    and isinstance(policy.get("work"), dict) and policy["work"].get("model"),
                    "authority_missing", "Managed executor needs the captured sandbox and Work model settings")
        with self.tx() as c:
            old = self.row(c, "SELECT policy FROM chats WHERE id=?", chat_id)
            if old:
                require(json.loads(old["policy"]) == policy, "chat_conflict", "Existing chat keeps its captured policy")
                return {"chatId": chat_id, "policy": policy, "created": False}
            c.execute("INSERT INTO chats(id, policy, created_at) VALUES(?,?,?)",
                      (chat_id, json.dumps(policy, sort_keys=True), self.clock()))
        return {"chatId": chat_id, "policy": policy, "created": True}

    def policy(self, c, chat_id):
        value = self.row(c, "SELECT policy FROM chats WHERE id=?", chat_id)
        require(value, "chat_unknown", "Initialize the chat first")
        return json.loads(value["policy"])

    def ingest(self, chat_id, cls, payload, *, sent_at=None):
        """Accept and persist; routing happens later on the router's fair schedule."""
        require(cls in CLASSES, "input_class", "Unknown input class")
        require(isinstance(payload, dict), "input_invalid", "Payload must be an object")
        if cls == "conversation":
            require(isinstance(payload.get("text"), str) and payload["text"].strip(), "message_empty", "Text required")
            key = "chat:%s:message:%s" % (chat_id, payload.get("clientMessageId"))
            require(payload.get("clientMessageId"), "message_id", "clientMessageId required")
            require(payload.get("relation") in (None, "new", "followup"), "relation_invalid", "relation is new or followup")
            kind = "message"
        elif cls == "control":
            require(payload.get("action") in {"cancel", "approve", "resolve-input", "reassign", "answer-worker", "integrate-workspace", "cleanup-workspace", "resolve-area", "confirm-decision", "answer-question", "hire-role", "configure-area", "configure-role", "accept-area-task", "register-required", "exclude-required", "revise"} | PERFORMER_ACTIONS, "control_action",
                    "Unknown control action")
            require(payload.get("commandId"), "command_id", "commandId required")
            key, kind = "chat:%s:control:%s" % (chat_id, payload["commandId"]), payload["action"]
        else:
            for field in ("delegationId", "attemptId", "workerEventId", "kind"):
                require(isinstance(payload.get(field), str) and payload[field], "worker_event", "Missing " + field)
            require(cls != "progress" or payload["kind"] == "progress", "worker_event", "Progress class carries progress")
            require(cls != "lifecycle" or payload["kind"] in run_status.OUTCOMES | {"started", "question"},
                    "worker_event", "Unknown lifecycle kind")
            key, kind = "attempt:%s:%s" % (payload["attemptId"], payload["workerEventId"]), payload["kind"]
        value_hash = digest(payload)
        conflict = None
        with self.tx() as c:
            self.policy(c, chat_id)
            old = self.row(c, "SELECT input_id, payload_hash, accepted_at FROM inbox WHERE dedup_key=?", key)
            if old and old["payload_hash"] != value_hash:
                conflict = self.record_conflict(c, chat_id, cls, key, old["input_id"], payload, value_hash)
                if cls in ("lifecycle", "progress"):
                    # The first fact stays current; the contradiction is kept and goes to the conductor, never hidden.
                    return {"disposition": "conflict", "inputId": old["input_id"], "conflictId": conflict,
                            "acceptedAt": iso(old["accepted_at"])}
        if conflict is not None:
            raise ContractError("input_conflict", "Duplicate key with different content")
        with self.tx() as c:
            self.policy(c, chat_id)
            old = self.row(c, "SELECT input_id, payload_hash, accepted_at FROM inbox WHERE dedup_key=?", key)
            if old:
                require(old["payload_hash"] == value_hash, "input_conflict", "Duplicate key with different content")
                state = self.row(c, "SELECT status, request_id, conductor_id FROM inputs WHERE id=?", old["input_id"])
                return {"disposition": "duplicate", "inputId": old["input_id"], "acceptedAt": iso(old["accepted_at"]),
                        **({"status": state["status"]} if state else {})}
            now = self.clock()
            iid = ident("in")
            c.execute("INSERT INTO inbox(dedup_key, input_id, payload_hash, accepted_at) VALUES(?,?,?,?)",
                      (key, iid, value_hash, now))
            c.execute("INSERT INTO inputs(id, chat_id, class, kind, payload, status, sent_at, accepted_at)"
                      " VALUES(?,?,?,?,?,?,?,?)", (iid, chat_id, cls, kind, json.dumps(payload, ensure_ascii=False),
                                                   "pending", sent_at, now))
            if cls in ("conversation", "control"):
                self.event(c, chat_id, "input-accepted", {"inputId": iid, "class": cls, "kind": kind,
                                                          "clientMessageId": payload.get("clientMessageId"),
                                                          "commandId": payload.get("commandId"),
                                                          "text": payload.get("text"), "acceptedAt": now,
                                                          "sentAt": sent_at}, key=iid)
            depth = c.execute("SELECT COUNT(*) FROM inputs WHERE status='pending' AND class=?", (cls,)).fetchone()[0]
        return {"disposition": "accepted", "inputId": iid, "acceptedAt": iso(now), "class": cls,
                "queueDepth": depth, "backpressure": depth >= BACKPRESSURE_DEPTH[cls]}

    def record_conflict(self, c, chat_id, cls, key, input_id, payload, value_hash):
        """Same idempotency key, different content: keep both and make the contradiction visible once."""
        cur = c.execute("INSERT OR IGNORE INTO input_conflicts(dedup_key, input_id, chat_id, class, payload_hash, payload,"
                        " received_at) VALUES(?,?,?,?,?,?,?)", (key, input_id, chat_id, cls, value_hash,
                                                                json.dumps(payload, ensure_ascii=False), self.clock()))
        row = self.row(c, "SELECT id FROM input_conflicts WHERE dedup_key=? AND payload_hash=?", key, value_hash)
        if cur.rowcount:
            detail = {"conflictId": row["id"], "inputId": input_id, "class": cls, "kind": payload.get("kind") or payload.get("action"),
                      "clientMessageId": payload.get("clientMessageId"), "commandId": payload.get("commandId")}
            d = self.row(c, "SELECT * FROM delegations WHERE id=?", payload.get("delegationId")) if cls == "lifecycle" else None
            if d:
                self.event(c, chat_id, "result-conflict", {**detail, "attemptId": payload.get("attemptId"),
                                                           "workerEventId": payload.get("workerEventId"),
                                                           "delegation": self.public_delegation(c, d)}, key="conflict:%s" % row["id"])
            else:
                self.event(c, chat_id, "input-conflict", detail, key="conflict:%s" % row["id"])
            self.op(c, "input-conflict", conflictId=row["id"], inputId=input_id, inputClass=cls)
        return row["id"]

    # -- original request, revision and correlation -----------------------------------
    def root_request(self, c, request_id):
        req, seen = self.row(c, "SELECT * FROM requests WHERE id=?", request_id), set()
        while req and req["parent_id"] and req["id"] not in seen:
            seen.add(req["id"])
            req = self.row(c, "SELECT * FROM requests WHERE id=?", req["parent_id"]) or req
        return req

    def revision(self, c, request_id):
        """Current revision of the original request; requests recorded before revisions read as revision 1."""
        root = self.root_request(c, request_id)
        return c.execute("SELECT MAX(revision) FROM request_revisions WHERE request_id=?", (root["id"],)).fetchone()[0] or 1

    def record_revision(self, c, request_id, kind, text, source, input_id=None):
        latest = c.execute("SELECT MAX(revision) FROM request_revisions WHERE request_id=?", (request_id,)).fetchone()[0]
        # A legacy request without a recorded original keeps revision 1 as its original input.
        revision = 1 if kind == "accepted" else (latest or 1) + 1
        c.execute("INSERT INTO request_revisions(request_id, revision, kind, text, input_id, source, created_at)"
                  " VALUES(?,?,?,?,?,?,?)", (request_id, revision, kind, text, input_id, source, self.clock()))
        return revision

    def revisions(self, c, request_id):
        return [{"revision": r["revision"], "kind": r["kind"], "text": r["text"], "inputId": r["input_id"],
                 "source": r["source"], "createdAt": r["created_at"]}
                for r in c.execute("SELECT * FROM request_revisions WHERE request_id=? ORDER BY revision", (request_id,))]

    def correlation(self, c, req, token, delegation_id):
        """Identifiers that trace an assignment back to the accepted user turn and the revision it serves."""
        root = self.root_request(c, req["id"])
        turn = self.row(c, "SELECT id FROM inputs WHERE class IN ('conversation','control') AND request_id IN (?,?)"
                           " AND status IN ('routed','processed') ORDER BY seq DESC LIMIT 1", root["id"], req["id"])
        return {"rootTaskId": root["id"], "turnId": turn["id"] if turn else None, "revision": self.revision(c, req["id"]),
                "subtaskId": req["id"] if req["parent_id"] else delegation_id, "assignmentId": delegation_id,
                "conductorSessionId": "%s-%s" % (token["conductorId"], token["slot"]), "conductorTurnId": token["turnId"]}

    def result_admission(self, c, d):
        """Whether this delegation's result may change the current answer; a late result stays recorded either way."""
        spec = json.loads(d["spec"])
        revision = (spec.get("correlation") or {}).get("revision", 1)
        current = self.revision(c, d["request_id"])
        reason = "stale-revision" if revision < current else "cancel-requested" if d["cancel_requested"] else None
        return {"current": reason is None, "reason": reason, "revision": revision, "currentRevision": current}

    # -- public shapes -----------------------------------------------------------------------
    def public_request(self, r):
        owned = self.row(self.connection(), "SELECT payload FROM request_intents WHERE request_id=?", r["id"])
        return {"processing": json.loads((self.row(self.connection(), "SELECT source FROM request_processing WHERE request_id=?", r["id"]) or {}).get("source", "null")), "logicalConductorId": "logical-conductor", "conductorInstanceId": r["conductor_id"] or None, "area": self.pool.get_area(self.connection(), "request", r["id"]), "waitReason": "employment-limit" if r["status"] == "queued-for-instance" else None, "parentId": r["parent_id"], "intent": json.loads(owned["payload"]) if owned else None,"id": r["id"], "chatId": r["chat_id"], "conductorId": r["conductor_id"], "ownerEpoch": r["owner_epoch"],
                "title": r["title"], "status": r["status"], "version": r["version"], "receivedAt": r["received_at"],
                "firstResponseAt": r["first_response_at"], "finalAt": r["final_at"], "updatedAt": r["updated_at"],
                "revision": self.revision(self.connection(), r["id"]),
                # Delivered output and completion are separate: a partial answer never completes the request.
                "output": "completed" if r["status"] == "completed" else "delivered" if r["first_response_at"] is not None else "none"}

    def public_conductor(self, r):
        state = json.loads(r["handoff"])
        return {"waitReason": (self.row(self.connection(), "SELECT reason FROM instance_waits WHERE conductor_id=?", r["id"]) or {}).get("reason"), "logicalConductorId": "logical-conductor", "instanceId": r["id"], "role": "conductor-instance", "area": self.pool.get_area(self.connection(), "conductor", r["id"]), "id": r["id"], "chatId": r["chat_id"], "ordinal": r["ordinal"], "status": r["status"],
                "slot": state["owner"], "epoch": state["epoch"], "cursor": state["cursor"],
                "turnStartedAt": r["turn_started_at"], "usage": json.loads(r["usage"] or "null"),
                "preparation": copy.deepcopy(state.get("preparation")), "updatedAt": r["updated_at"]}

    def public_delegation(self, c, d):
        a = self.row(c, "SELECT * FROM attempts WHERE id=?", d["attempt_id"])
        return {"logicalConductorId": "logical-conductor", "conductorInstanceId": d["conductor_id"], "area": self.pool.get_area(c, "delegation", d["id"]), "workerId": (self.row(c, "SELECT worker_id FROM attempt_workers WHERE attempt_id=?", d["attempt_id"]) or {}).get("worker_id"), "id": d["id"], "requestId": d["request_id"], "chatId": d["chat_id"], "conductorId": d["conductor_id"],
                "title": d["title"], "status": d["status"], "version": d["version"], "attemptId": d["attempt_id"],
                "attemptCount": d["attempt_count"], "maxAttempts": d["max_attempts"],
                "cancelRequested": bool(d["cancel_requested"]), "result": json.loads(d["result"] or "null"),
                "error": json.loads(d["error"] or "null"), "attemptStatus": a["status"] if a else None,
                "external": json.loads(a["external"] or "null") if a else None, "updatedAt": d["updated_at"],
                "tier": (self.performers.binding(c, d["attempt_id"]) or {}).get("tier", "expert"),
                "performerId": (self.performers.binding(c, d["attempt_id"]) or {}).get("performer_id"),
                "correlation": self.delegation_correlation(c, d, a), "admission": self.result_admission(c, d)}

    def delegation_correlation(self, c, d, a):
        recorded = json.loads(d["spec"]).get("correlation")
        if not recorded:  # Delegations recorded before correlation existed: derive what the ledger still knows.
            root = self.root_request(c, d["request_id"]) or {"id": d["request_id"]}
            recorded = {"rootTaskId": root["id"], "turnId": None, "revision": 1, "assignmentId": d["id"],
                        "subtaskId": d["request_id"] if root["id"] != d["request_id"] else d["id"],
                        "conductorSessionId": None, "conductorTurnId": None}
        binding = self.performers.binding(c, d["attempt_id"]) or {}
        return {**recorded, "attempt": a["number"] if a else d["attempt_count"], "attemptId": d["attempt_id"],
                "performerSessionId": binding.get("session_id")}
