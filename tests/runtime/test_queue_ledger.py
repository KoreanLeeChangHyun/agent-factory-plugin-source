"""The queue ledger (refactoring unit P10: K1, K2, K5, K11, K31, O3).

Every chat input waits in the plugin's queue ledger (`conductor.queue.sends`) until a run takes it. These tests pin the
extension behaviour the ledger takes over, so E11 can reduce `chat-queue` to display and input delivery:

- E1 queue (characterization-single-chat "E1 queue"): inputs sent during a run wait in order, a withdrawal removes
  exactly one, and the rest leave as one batch; only inputs with the same action and settings share a run (batchBoundary).
- E2 decisions (K1): a Human turn that ends in a question holds the queue; the next input is the answer and goes first;
  an explicit answer sends the waiting inputs together, once; a background report's question does not hold the queue.
- start-failed-query (K2): a send refused before any run took it is a failed start in the plugin's record; a retry is a
  new input; "not now" refusals keep the batch queued.
- request-ledger (K31): the stall thresholds (not started for 2 minutes, active work without progress for 30 minutes),
  and a request waiting for the Human is never stalled.
- K11: an edit is rewind and send in one command; a fork without an id gets one from the plugin.
"""
from __future__ import annotations

import runtime_test_home  # noqa: F401  Isolate all runtime subprocesses from the real home.

import contextlib
import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import conductor_queue as queue_cli
import fork as fork_cli
import rewind as rewind_cli
from conductor.queue import sends
from runs import actions
from runs import submit as run_submit
from screen import agent as agent_screen
from screen import project as project_screen
from screen import store
from storage import paths as runtime_paths
from storage.errors import ContractError
from storage.files import atomic_write_json

BLOCK = lambda reason: {"allowed": False, "reason": reason}  # noqa: E731
ALLOW = {"allowed": True}


def iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


class Fixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        binding = runtime_paths.resolve(self.root, create=True)
        self.runtime_root = Path(binding["runtimeRoot"])
        self.agents = Path(binding["agentsRoot"])
        self.clock = Clock()
        self.ledger = sends.Ledger.for_project(self.root, clock=self.clock)
        self.addCleanup(self.ledger.close)
        self.session("main-one")
        self.count = 0

    def session(self, agent):
        directory = self.agents / agent
        (directory / "runs").mkdir(parents=True, exist_ok=True)
        atomic_write_json(directory / "session.json", {"agentId": agent, "role": "main", "provider": "codex",
                                                       "projectRoot": str(self.root), "conversationId": "conversation-one"})

    def run_state(self, status, *, agent="main-one", dispatch=None, result=None, **extra):
        """A run record as the runtime writes it; run ids sort by acceptance time."""
        self.count += 1
        run_id = f"run-{self.count:04d}"
        directory = self.agents / agent / "runs" / run_id
        directory.mkdir(parents=True)
        state = {"agentId": agent, "runId": run_id, "role": "main", "status": status, "conversationId": "conversation-one",
                 "updatedAt": iso(self.clock.now), **({"dispatchId": dispatch} if dispatch else {}), **extra}
        atomic_write_json(directory / "state.json", state)
        if result is not None:
            (directory / "result.md").write_text(result, encoding="utf-8")
        return state

    def finish(self, state, status, **extra):
        path = self.agents / state["agentId"] / "runs" / state["runId"] / "state.json"
        value = {**json.loads(path.read_text()), "status": status, "updatedAt": iso(self.clock.now), **extra}
        atomic_write_json(path, value)
        return value

    def send(self, text, key=None, **execution):
        self.clock.now += 1
        key = key or f"dispatch-{text}"
        return self.ledger.enqueue("main-one", {"dispatchId": key, "messageId": f"m-{text}", "text": text,
                                                "execution": execution})

    def agent(self, agent="main-one"):
        return actions.load(self.agents, agent)

    def take(self, **options):
        return self.ledger.take("main-one", self.agent(), **options)

    def texts(self, batch):
        return [item["text"] for item in batch["items"]]

    def withdraw_code(self, item_id):
        try:
            self.ledger.withdraw("main-one", item_id)
        except ContractError as error:
            return error.code
        return "withdrawn"


class QueueTests(Fixture):
    def test_e1_inputs_during_a_run_wait_in_order_withdrawal_removes_one_and_the_rest_leave_as_one_batch(self):
        first = self.send("first")
        batch = self.take()
        self.assertEqual((self.texts(batch), batch["hold"], batch["recovered"]), (["first"], None, False))
        self.assertTrue(batch["dispatchId"].startswith(sends.DISPATCH_PREFIX))
        running = self.run_state("running", dispatch=batch["dispatchId"])
        for text in ("kept", "withdrawn", "last"):
            self.send(text)
        self.assertEqual(self.take(), {"agentId": "main-one", "dispatchId": None, "items": [], "recovered": False,
                                       "hold": "run_active"})
        view = self.ledger.view("main-one", self.agent())
        self.assertEqual([item["text"] for item in view["items"]], ["kept", "withdrawn", "last"], "first was taken by a run")
        self.assertEqual(view["hold"], "run_active")
        self.assertEqual(self.withdraw_code("m-withdrawn"), "withdrawn")
        self.assertEqual(self.withdraw_code("m-withdrawn"), "queue_item_withdrawn", "a second withdrawal finds nothing")
        self.assertEqual(self.withdraw_code("m-unknown"), "queue_item_missing")
        self.assertEqual(self.withdraw_code(first["id"]), "queue_item_started")
        self.finish(running, "completed")
        batch = self.take()
        self.assertEqual(self.texts(batch), ["kept", "last"], "the waiting inputs leave as one batch")
        self.assertEqual(self.withdraw_code("m-kept"), "queue_item_dispatching")
        self.assertEqual(self.take()["dispatchId"], batch["dispatchId"], "a repeated take offers the same batch")
        self.run_state("running", dispatch=batch["dispatchId"])
        self.assertEqual(self.ledger.view("main-one", self.agent())["items"], [])

    def test_send_now_promotes_a_waiting_input_ahead_of_the_others(self):
        """The Human's "send now" (2026-12-08 interview answer 3): the input leaves first once the run stops."""
        running = self.run_state("running", dispatch="dispatch-queue-before")
        self.send("older", model="m1")
        self.send("other", model="m2")
        self.send("chosen", model="m2")
        promoted = self.ledger.promote("main-one", "m-chosen")
        self.assertEqual((promoted["text"], promoted["status"]), ("chosen", "queued"))
        view = self.ledger.view("main-one", self.agent())
        self.assertEqual([item["text"] for item in view["items"]], ["chosen", "older", "other"], "the screen lists it first")
        self.finish(running, "cancelled")
        first = self.take()
        self.assertEqual(self.texts(first), ["chosen"], "its settings differ from the next one's, so it leaves alone")
        self.assertEqual(self.withdraw_code("m-chosen"), "queue_item_dispatching")
        with self.assertRaises(ContractError) as refused:
            self.ledger.promote("main-one", "m-chosen")
        self.assertEqual(refused.exception.code, "queue_item_dispatching", "a batch already took it")
        with self.assertRaises(ContractError) as missing:
            self.ledger.promote("main-one", "m-unknown")
        self.assertEqual(missing.exception.code, "queue_item_missing")
        self.finish(self.run_state("running", dispatch=first["dispatchId"]), "completed")
        self.assertEqual(self.texts(self.take()), ["older"], "the rest keep their arrival order")

    def test_send_now_leads_the_batch_it_shares_with_inputs_of_the_same_settings(self):
        running = self.run_state("running", dispatch="dispatch-queue-before")
        for text in ("a", "b", "c"):
            self.send(text)
        self.ledger.promote("main-one", "dispatch-c")
        self.finish(running, "cancelled")
        self.assertEqual(self.texts(self.take()), ["c", "a", "b"])

    def test_only_inputs_with_the_same_action_and_settings_share_a_run(self):
        self.send("a", model="m1")
        self.send("b", model="m1")
        self.send("c", model="m2")
        self.send("d", model="m2", intentAnswer={"questionId": "q"})
        first = self.take()
        self.assertEqual(self.texts(first), ["a", "b"])
        self.finish(self.run_state("running", dispatch=first["dispatchId"]), "completed")
        second = self.take()
        self.assertEqual(self.texts(second), ["c"], "an intent answer leaves alone")
        self.finish(self.run_state("running", dispatch=second["dispatchId"]), "completed")
        self.assertEqual(self.texts(self.take()), ["d"])
        self.assertEqual(sends.boundary([{"execution": {}}, {"execution": {"taskMode": "direct"}},
                                         {"execution": {"fast": True}}]), 2)
        self.assertEqual(sends.boundary([{"execution": {"goalMode": True, "goalObjective": "x"}},
                                         {"execution": {"goalMode": True, "goalObjective": "y"}}]), 1)

    def test_enqueue_is_idempotent_by_dispatch_id(self):
        first = self.send("same", key="dispatch-one")
        again = self.send("same", key="dispatch-one")
        self.assertEqual((first["deduplicated"], again["deduplicated"], again["id"]), (False, True, first["id"]))
        with self.assertRaises(ContractError) as raised:
            self.send("other", key="dispatch-one")
        self.assertEqual(raised.exception.code, "dispatch_id_collision")
        for key in ("dispatch-queue-x", "../x", "dispatch-"):
            with self.assertRaises(ContractError) as raised:
                self.send("bad", key=key)
            self.assertEqual(raised.exception.code, "invalid_dispatch_id", key)

    def test_a_goal_control_being_applied_holds_the_queue(self):
        self.run_state("running", goalControl={"action": "pause", "id": "control-1"})
        self.send("later")
        self.assertEqual(self.take()["hold"], "run_active")


class DecisionHoldTests(Fixture):
    def asked(self, **extra):
        self.send("first")
        batch = self.take()
        run = self.run_state("running", dispatch=batch["dispatchId"])
        self.send("queued")
        self.clock.now += 5
        return self.finish(run, "needs-human-decision", decisionKind="clarification", finishedAt=iso(self.clock.now), **extra)

    def test_e2_a_human_turn_that_ends_in_a_question_holds_the_queue_until_an_explicit_answer(self):
        self.asked()
        self.assertEqual(self.take()["hold"], "decision_pending")
        self.assertEqual(self.ledger.view("main-one", self.agent())["hold"], "decision_pending")
        answer = self.take(answer=True)
        self.assertEqual(self.texts(answer), ["queued"])
        repeated = self.take(answer=True)
        self.assertEqual((repeated["dispatchId"], repeated["recovered"]), (answer["dispatchId"], True),
                         "the batch is already on its way")

    def test_k1_the_next_input_answers_the_decision_first_and_alone(self):
        self.asked()
        self.send("answer")
        self.send("after")
        batch = self.take()
        self.assertEqual(self.texts(batch), ["answer"], "the answer goes first, without the inputs held before it")
        answered = self.run_state("running", dispatch=batch["dispatchId"])
        self.assertIsNone(actions.lifecycle(self.agent())["openDecision"], "a later run answered the decision")
        self.finish(answered, "completed")
        self.assertEqual(self.texts(self.take()), ["queued", "after"])

    def test_a_background_reports_question_lets_the_waiting_inputs_answer_it(self):
        self.ledger.enqueue("main-one", {"dispatchId": "dispatch-report", "text": "report",
                                         "execution": {"deliveryId": "delivery-1"}})
        batch = self.take()
        run = self.run_state("running", dispatch=batch["dispatchId"])
        self.send("human")
        self.finish(run, "needs-human-decision", decisionKind="clarification", finishedAt=iso(self.clock.now))
        self.assertEqual(self.texts(self.take()), ["human"])


class StartFailureTests(Fixture):
    def submit(self, batch, error):
        runtime = SimpleNamespace(resolve_project_root=lambda value: self.root, queue_sends=sends)
        args = SimpleNamespace(project_root=self.root, agent="main-one", dispatch_id=batch["dispatchId"])
        with mock.patch.object(run_submit, "accept", side_effect=error):
            with self.assertRaises(ContractError) as raised:
                run_submit.submit(runtime, args, False)
        return raised.exception

    def test_a_send_refused_before_any_run_is_a_failed_start_in_the_plugin_record(self):
        self.send("answer")
        batch = self.take()
        error = self.submit(batch, ContractError("provider_unavailable", "codex executable was not found"))
        self.assertEqual(error.code, "provider_unavailable", "the refusal is raised unchanged")
        view = self.ledger.view("main-one", self.agent())
        [item] = view["items"]
        self.assertEqual((item["status"], item["error"]), ("failed", {"code": "provider_unavailable",
                                                                      "message": "codex executable was not found"}))
        self.assertIsNone(view["hold"], "a failed input waits nowhere")
        self.assertEqual(view["next"], [])
        self.assertEqual(item["actions"]["canWithdraw"], ALLOW, "the Human may dismiss it")
        [request] = sends.requests(self.runtime_root, self.agents)
        self.assertEqual([request[key] for key in ("stage", "next", "reason", "detail", "stalled")],
                         ["failed", "user", "start-failed", "codex executable was not found", False])
        # A retry is a new input: it waits normally and leaves without the old error.
        self.send("answer", key="dispatch-answer-retry")
        retry = self.take()
        self.assertEqual([(item["text"], item["status"], "error" in item) for item in retry["items"]],
                         [("answer", "dispatching", False)])
        self.assertEqual(self.withdraw_code(batch["items"][0]["id"]), "withdrawn")
        self.assertEqual([request["reason"] for request in sends.requests(self.runtime_root, self.agents)], ["dispatching"])

    def test_a_not_now_refusal_keeps_the_batch_queued(self):
        self.send("later")
        batch = self.take()
        self.submit(batch, ContractError("session_busy", "An accepted or active run already owns this exact session"))
        [item] = self.ledger.view("main-one", self.agent())["items"]
        self.assertEqual((item["status"], item["dispatchId"], "error" in item), ("queued", None, False))
        self.assertEqual(self.texts(self.take()), ["later"])

    def test_defect_5_a_batch_offered_again_waits_longer_each_time_and_fails_after_the_limit(self):
        # 2026-12-02 13:07–13:11Z: a report whose send never reached a run nor recorded its refusal was sent 344 times.
        self.send("report", key="dispatch-report-a-1", deliveryId="dispatch-report-a-1")
        first = self.take()
        self.assertEqual(self.texts(first), ["report"])
        self.send("human")
        again = self.take()
        self.assertEqual((again["dispatchId"], again["recovered"]), (first["dispatchId"], True), "the first repeat is at once")
        offers, waits = 2, []
        while True:
            held = self.take()
            self.assertEqual((held["hold"], held["items"]), ("retry_wait", []), "no offer before its retry wait")
            waits.append(held["retryAt"] - self.clock.now)
            self.clock.now = held["retryAt"]
            again = self.take()
            if again["dispatchId"] != first["dispatchId"]:
                break
            offers += 1
            self.assertTrue(again["recovered"])
        self.assertEqual(offers, sends.RETRY_LIMIT, "offered at most RETRY_LIMIT times")
        self.assertEqual(waits, [2.0, 4.0, 8.0, 16.0], "each wait doubles")
        self.assertEqual(self.texts(again), ["human"], "the inputs behind it go on")
        report = next(item for item in self.ledger.view("main-one", self.agent())["items"] if item["text"] == "report")
        self.assertEqual((report["status"], report["error"]["code"]), ("failed", sends.RETRY_EXHAUSTED))
        self.assertEqual(report["actions"]["canWithdraw"], ALLOW, "kept and listed, the Human may dismiss it")
        self.assertEqual([sends.retry_delay(n) for n in (1, 2, 7, 9)], [0.0, 2.0, sends.RETRY_MAX_SECONDS, sends.RETRY_MAX_SECONDS])

    def test_defect_5_the_retry_wait_is_a_request_reason_and_a_not_now_refusal_starts_the_count_again(self):
        self.send("report")
        batch = self.take()
        self.take()
        self.assertEqual(self.take()["hold"], "retry_wait")
        [request] = sends.requests(self.runtime_root, self.agents, now=self.clock.now)
        self.assertEqual((request["stage"], request["reason"]), ("not-started", "dispatching"))
        self.submit(batch, ContractError("session_busy", "An accepted or active run already owns this exact session"))
        retaken = self.take()
        self.assertEqual((self.texts(retaken), retaken["recovered"]), (["report"], False), "taken at once, a fresh offer")
        self.assertTrue(self.take()["recovered"], "the count starts again: its first repeat is at once")
        self.assertEqual(self.take()["hold"], "retry_wait")

    def test_defect_5_an_older_ledger_file_gains_the_retry_columns(self):
        self.ledger.close()
        path = self.ledger.path
        path.unlink(missing_ok=True)
        path.parent.mkdir(parents=True, exist_ok=True)
        import sqlite3
        old = sqlite3.connect(str(path))
        old.executescript(sends.SCHEMA.replace(",\n  offers INTEGER NOT NULL DEFAULT 0, retry_at REAL", ""))
        old.execute("INSERT INTO sends(id, agent_id, text, payload, status, batch_id, accepted_at, updated_at, revision) "
                    "VALUES('dispatch-old', 'main-one', 'old', '{}', 'dispatching', 'dispatch-queue-old', 1, 1, 1)")
        old.commit()
        old.close()
        reader = sends.reader(self.runtime_root)
        self.assertEqual(reader.view("main-one", self.agent())["next"], ["dispatch-old"], "a reader of the old file works")
        reader.close()
        recovered = self.take()
        self.assertEqual((recovered["dispatchId"], recovered["recovered"]), ("dispatch-queue-old", True))
        self.take()
        self.assertEqual(self.take()["hold"], "retry_wait")

    def test_other_dispatch_ids_never_touch_the_ledger_and_the_host_serves_it(self):
        runtime = SimpleNamespace(resolve_project_root=lambda value: self.root, queue_sends=None)
        args = SimpleNamespace(project_root=self.root, agent="main-one", dispatch_id="dispatch-other")
        with mock.patch.object(run_submit, "accept", side_effect=ContractError("x", "y")):
            with self.assertRaises(ContractError):
                run_submit.submit(runtime, args, False)
        from test_agent_exec import load_module
        self.assertIs(load_module().queue_sends, sends)

    def test_the_cli_records_a_failure_reported_by_the_caller(self):
        self.send("pinned")
        batch = self.take()
        document = self.cli("start-failed", "--agent", "main-one", "--dispatch-id", batch["dispatchId"],
                            "--code", "provider_move_failed", "--message", "codex executable was not found")
        self.assertEqual((document["kind"], document["retained"], document["items"][0]["status"]),
                         ("queue-start-failed", False, "failed"))

    def test_enqueue_take_records_inputs_and_takes_the_batch_in_one_command(self):
        """Unit 30 (from E11): one process instead of `enqueue` then `take`, with the same records and batch."""
        inputs = [json.dumps({"dispatchId": f"dispatch-input-{name}", "messageId": f"m-{name}", "text": name})
                  for name in ("first", "second")]
        arguments = ["enqueue-take", "--agent", "main-one", "--input-json", inputs[0], "--input-json", inputs[1]]
        running = self.run_state("running")
        held = self.cli(*arguments)
        self.assertEqual((held["kind"], held["hold"], held["items"], held["dispatchId"]),
                         ("queue-batch", "run_active", [], None))
        self.assertEqual([(item["id"], item["status"], item["deduplicated"]) for item in held["enqueued"]],
                         [("dispatch-input-first", "queued", False), ("dispatch-input-second", "queued", False)])
        self.finish(running, "completed")
        taken = self.cli(*arguments)  # A repeated send records each input once and then takes them together.
        self.assertEqual([item["deduplicated"] for item in taken["enqueued"]], [True, True])
        self.assertEqual(([item["text"] for item in taken["items"]], taken["hold"], taken["recovered"]),
                         (["first", "second"], None, False))
        self.assertTrue(taken["dispatchId"].startswith("dispatch-queue-"))
        self.assertEqual(self.cli("enqueue-take", "--agent", "main-one")["dispatchId"], taken["dispatchId"])  # take alone
        refused = self.cli("enqueue-take", "--agent", "main-one", "--input-json", json.dumps(
            {"dispatchId": "dispatch-input-third", "text": "third"}), "--input-json", json.dumps({"dispatchId": "bad id"}))
        self.assertEqual(refused["error"]["code"], "invalid_dispatch_id")
        self.assertEqual(self.ledger.view("main-one", self.agent())["items"][-1]["id"], "dispatch-input-third")

    def cli(self, *arguments):
        emitted = []
        with mock.patch.object(queue_cli, "emit", emitted.append):
            queue_cli.main([*arguments, "--project-root", str(self.root)])
        return emitted[0]


class RequestLedgerTests(Fixture):
    def test_stall_thresholds_follow_the_extension_request_ledger(self):
        self.assertEqual((sends.NOT_STARTED_STALL_SECONDS, sends.ACTIVE_STALL_SECONDS), (120, 1800))
        self.send("idle")
        stage = lambda: {item["messageId"]: item for item in sends.requests(self.runtime_root, self.agents,
                                                                            now=self.clock.now)}
        self.assertEqual([stage()["m-idle"][key] for key in ("stage", "reason", "next", "stalled")],
                         ["not-started", "queued", "agent", False])
        self.clock.now += 121
        self.assertTrue(stage()["m-idle"]["stalled"], "nothing holds it and nothing took it")
        batch = self.take()
        self.assertEqual((stage()["m-idle"]["reason"], stage()["m-idle"]["stalled"]), ("dispatching", False))
        self.clock.now += 121
        self.assertTrue(stage()["m-idle"]["stalled"], "a batch on its way that no run took")
        run = self.run_state("running", dispatch=batch["dispatchId"])
        self.assertEqual([stage()["m-idle"][key] for key in ("stage", "runId", "stalled")], ["running", run["runId"], False])
        self.send("waiting")
        self.assertEqual([stage()["m-waiting"][key] for key in ("reason", "stalled")], ["run-active", False])
        self.clock.now += 1801
        self.assertTrue(stage()["m-idle"]["stalled"], "active work without progress for 30 minutes")
        self.assertFalse(stage()["m-waiting"]["stalled"], "an input behind a running run waits for that run")
        self.finish(run, "needs-human-decision", decisionKind="clarification", finishedAt=iso(self.clock.now))
        self.clock.now += 10_000
        self.assertEqual([stage()["m-idle"][key] for key in ("stage", "next", "stalled")],
                         ["needs-human-decision", "user", False])
        self.assertEqual([stage()["m-waiting"][key] for key in ("reason", "next", "stalled")],
                         ["decision-pending", "user", False], "the Human's turn is never a stall")
        self.finish(run, "completed")
        self.assertNotIn("m-idle", stage(), "an ended request leaves the ledger view")


class SnapshotTests(Fixture):
    def test_the_agent_and_project_snapshots_carry_the_ledger_only_when_it_lists_something(self):
        location = store.locate(self.root)
        body, _ = agent_screen.build(location, "main-one")
        self.assertNotIn("queue", body)
        self.assertNotIn("requests", project_screen.build(location)[0])
        self.send("one")
        body, active = agent_screen.build(location, "main-one")
        self.assertTrue(active, "a waiting input keeps the snapshot fresh")
        self.assertEqual([item["text"] for item in body["queue"]["items"]], ["one"])
        self.assertEqual(body["queue"]["items"][0]["actions"], {"canWithdraw": ALLOW})
        self.assertEqual((body["queue"]["hold"], body["queue"]["next"]), (None, ["dispatch-one"]))
        before = body["queue"]["revision"]
        self.take()
        body, _ = agent_screen.build(location, "main-one")
        self.assertGreater(body["queue"]["revision"], before)
        self.assertEqual(body["queue"]["items"][0]["actions"], {"canWithdraw": BLOCK("queue_item_dispatching")})
        self.assertEqual([item["reason"] for item in project_screen.build(location)[0]["requests"]], ["dispatching"])
        marks = sorted(path.name for path in (self.runtime_root / "screen" / ".changes").iterdir())
        self.assertEqual(marks, ["agent.main-one", "project"], "ledger changes mark the snapshots they change")

    def test_readers_never_create_the_ledger(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        binding = runtime_paths.resolve(Path(temp.name), create=True)
        self.assertIsNone(sends.requests(Path(binding["runtimeRoot"]), Path(binding["agentsRoot"])))
        self.assertFalse((Path(binding["runtimeRoot"]) / "conductor-queue.sqlite3").exists())


class EditAndForkTests(Fixture):
    def rewind(self, *arguments):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            rewind_cli.main(["conversation", *arguments, "--project-root", str(self.root)])
        return json.loads(output.getvalue())

    def test_k11_an_edit_is_rewind_and_send_in_one_command(self):
        self.run_state("completed")
        target = self.run_state("completed")
        message = self.root / "edit.json"
        message.write_text(json.dumps({"text": "edited", "messageId": "m-edited", "execution": {"model": "m1"}}))
        common = ("--agent", "main-one", "--to-run", target["runId"], "--send-file", str(message))
        self.assertEqual(self.rewind(*common, "--apply")["error"]["code"], "edit_request_invalid", "an edit needs its id")
        self.assertEqual(self.rewind(*common, "--edit-id", "edit-1")["error"]["code"], "edit_request_invalid")
        result = self.rewind(*common, "--edit-id", "edit-1", "--apply")
        self.assertEqual((result["kind"], result["undoneRuns"]), ("rewind-conversation-result", [target["runId"]]))
        self.assertEqual((result["queued"]["id"], result["queued"]["text"], result["queued"]["status"]),
                         ("dispatch-edit-edit-1", "edited", "queued"))
        replay = self.rewind(*common, "--edit-id", "edit-1", "--apply")
        self.assertEqual((replay["conversationId"], replay["queued"]["deduplicated"]), (result["conversationId"], True))
        self.assertEqual([item["text"] for item in self.ledger.view("main-one", self.agent())["items"]], ["edited"])

    def test_k11_a_fork_without_an_id_gets_one_from_the_plugin(self):
        source = self.run_state("completed")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            fork_cli.main(["create", "--from-agent", "main-one", "--from-run", source["runId"],
                           "--project-root", str(self.root)])
        document = json.loads(output.getvalue())
        self.assertEqual(document["kind"], "fork-result")
        self.assertRegex(document["agentId"], r"^main-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
        self.assertTrue((self.agents / document["agentId"] / "session.json").is_file())


if __name__ == "__main__":
    unittest.main()
