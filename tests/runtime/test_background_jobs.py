"""Background judgements as plugin commands (refactoring unit P12: K6, K8, K19).

The extension host decided which loops to heal and sweep, which finished work to report, and when an owner's
reservation starts. `background.py` now decides; a host timer only calls it. These tests pin:

- heal and sweep pick the loops the extension picked (`driverlessCandidate`, `sweepStaleLoops`), heal each loop at most
  every 15 seconds, and run each loop command with that loop's own parent run and policy.
- one project lease: a call while a job runs answers `busy`; two hosts calling at once queue a report once.
- reports: the first run records the existing history without replaying it; a finished workflow or background child
  of the session's current conversation is queued once on the ledger for the session that dispatched it, under the
  extension's dispatch IDs; an already accepted report, another conversation and loop members are not queued.
- reservations: a due one is queued for its owner and recorded fired, once; one more than a day overdue is skipped.
- the CLI alone, without VS Code, runs every job and the project snapshot's companion file shows its outcome.
- performance H: a job's outcome alone never rewrites the 0.9 MB project snapshot; it goes to the small
  `screen/project-background.json`, and a project rewrite for another change carries the outcome current then.
"""
from __future__ import annotations

import runtime_test_home  # noqa: F401  Isolate all runtime writes and subprocesses from the real home.

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from conductor import owners, reports
from conductor.owners import reservations
from conductor.queue import sends
from screen import store
from storage import paths as runtime_paths
from storage import team_messages
from storage.files import atomic_write_json
from tasks.loop import maintenance

PLUGIN = Path(__file__).resolve().parents[2]
SCRIPT = PLUGIN / "scripts" / "background.py"
POLICY = {"schemaVersion": 1, "approvalPolicy": "never", "sandboxPolicy": {"type": "danger-full-access", "network_access": True}}


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


class FakeLoopCommand:
    """Stands in for `loop.py heal|sweep`; records each call and answers like the command."""

    def __init__(self, answer):
        self.answer, self.calls = answer, []

    def __call__(self, argv, **options):
        self.calls.append({"command": argv[2], "loop": argv[argv.index("--loop-id") + 1], "env": options["env"]})
        return subprocess.CompletedProcess(argv, 0, json.dumps(self.answer), "")


class Fixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.binding = runtime_paths.resolve(self.root, create=True)
        self.runtime_root = Path(self.binding["runtimeRoot"])
        self.agents = Path(self.binding["agentsRoot"])
        self.session("main-one", "conversation-one")
        self.parent = self.run_state("main-one", "run-0001", role="main", conversationId="conversation-one",
                                     executionPolicy=POLICY)

    def session(self, agent, conversation):
        atomic_write_json(self.agents / agent / "session.json", {"agentId": agent, "role": "main", "provider": "codex",
                                                                 "projectRoot": str(self.root), "conversationId": conversation})

    def run_state(self, agent, run_id, **fields):
        path = self.agents / agent / "runs" / run_id / "state.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        state = {"agentId": agent, "runId": run_id, "status": "completed", "statePath": str(path), **fields}
        atomic_write_json(path, state)
        return path

    def child(self, agent, run_id, status="running", **fields):
        return self.run_state(agent, run_id, **{"role": "work", "taskMode": "work", "status": status,
                                                "parentAgentId": "main-one", "parentRunId": "run-0001", **fields})

    def loop(self, agent, loop_id, status, **fields):
        path = self.agents / agent / "loops" / loop_id / "state.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(path, {"loopId": loop_id, "status": status, "phase": "work", "workAgentId": agent,
                                 "verificationAgentId": None, "statePath": str(path), "parentStatePath": str(self.parent),
                                 "workflow": {"id": f"workflow-{loop_id}", "title": loop_id, "tasks": [{"id": "T1"}]},
                                 **fields})
        return path

    def run_job(self, job, **options):
        return reports.run(self.binding, job, **options)

    def ledger_rows(self):
        ledger = sends.Ledger.for_project(self.root)
        try:
            return [dict(row) for row in ledger.connection().execute("SELECT * FROM sends ORDER BY seq")]
        finally:
            ledger.close()


class LoopMaintenanceTests(Fixture):
    def test_heal_picks_driverless_loops_once_per_15_seconds_with_their_own_parent_and_policy(self):
        self.loop("work-a", "loop-active", "active")
        self.loop("work-b", "loop-lost", "runtime-error", controlPlaneError={"code": "driver_launch_failed"})
        self.loop("work-c", "loop-failed", "runtime-error", controlPlaneError={"code": "receipt_invalid"})
        self.loop("work-d", "loop-done", "completed")
        clock, fake = Clock(), FakeLoopCommand({"status": "active"})
        with mock.patch.dict(os.environ, {maintenance.PARENT_STATE_ENV: "/inherited/state.json"}):
            result = self.run_job("heal", clock=clock, loop_runner=fake)
        self.assertEqual((result["status"], result["targets"]), ("done", 2))
        self.assertEqual(sorted(call["loop"] for call in fake.calls), ["loop-active", "loop-lost"])
        for call in fake.calls:
            self.assertEqual(call["command"], "heal")
            self.assertEqual(call["env"][maintenance.PARENT_STATE_ENV], str(self.parent))
            self.assertEqual(json.loads(call["env"][maintenance.POLICY_ENV]), POLICY)
        self.assertEqual(result["healed"], 1)  # runtime-error -> active
        clock.now += 5
        self.assertEqual(self.run_job("heal", clock=clock, loop_runner=fake)["targets"], 0)
        clock.now += maintenance.HEAL_INTERVAL_SECONDS
        self.assertEqual(self.run_job("heal", clock=clock, loop_runner=fake)["targets"], 2)

    def test_sweep_picks_active_loops_with_a_current_child_and_no_unconfirmed_dispatch(self):
        self.loop("work-a", "loop-child", "active", currentChild={"agentId": "work-a", "runId": "run-0002", "role": "work"})
        self.loop("work-b", "loop-dispatch", "active", currentChild={"agentId": "work-b", "runId": "run-0003"},
                  pendingDispatch={"dispatchId": "dispatch-x"})
        self.loop("work-c", "loop-idle", "active")
        self.loop("work-d", "loop-stopped", "runtime-error", currentChild={"agentId": "work-d", "runId": "run-0004"})
        fake = FakeLoopCommand({"status": "completed", "swept": True})
        result = self.run_job("sweep", loop_runner=fake)
        self.assertEqual([call["loop"] for call in fake.calls], ["loop-child"])
        self.assertEqual((result["targets"], result["swept"], result["loops"][0]["to"]), (1, 1, "completed"))

    def test_a_failed_loop_command_is_reported_and_does_not_stop_the_others(self):
        self.loop("work-a", "loop-a", "active")
        self.loop("work-b", "loop-b", "active")

        def runner(argv, **options):
            failing = "loop-a" in argv
            return subprocess.CompletedProcess(argv, 2 if failing else 0, json.dumps(
                {"kind": "error", "error": {"code": "loop_busy", "message": "x"}} if failing else {"status": "active"}), "")
        result = self.run_job("heal", loop_runner=runner)
        self.assertEqual([(item["loopId"], item.get("error", {}).get("code")) for item in result["loops"]],
                         [("loop-a", "loop_busy"), ("loop-b", None)])


class LeaseTests(Fixture):
    def test_a_call_while_another_job_holds_the_project_lease_answers_busy_and_changes_nothing(self):
        folder = reports.folder(self.runtime_root)
        folder.mkdir(parents=True, exist_ok=True)
        holder = subprocess.Popen([sys.executable, "-c", (
            "import sys, time; sys.path.insert(0, sys.argv[1]); from storage.files import file_lock\n"
            "from pathlib import Path\n"
            "with file_lock(Path(sys.argv[2]), blocking=False):\n    print('held', flush=True); sys.stdin.readline()"),
            str(PLUGIN / "runtime"), str(folder / ".lease")], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.kill)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        result = self.run_job("reservations")
        self.assertEqual(result["status"], "busy")
        self.assertIsNone(reports.snapshot(self.runtime_root))
        holder.communicate("\n", timeout=30)
        self.assertEqual(self.run_job("reservations")["status"], "done")
        self.assertIn("reservations", reports.snapshot(self.runtime_root))

    def test_two_hosts_calling_at_once_queue_a_finished_childs_report_once(self):
        child = self.child("work-a", "run-0002")
        self.assertEqual(self.run_job("reports")["baseline"], 0)
        state = json.loads(child.read_text())
        atomic_write_json(child, {**state, "status": "completed"})
        command = [sys.executable, str(SCRIPT), "reports", "--project-root", str(self.root)]
        environment = {key: value for key, value in os.environ.items() if key != maintenance.PARENT_STATE_ENV}
        processes = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=environment)
                     for _ in range(2)]
        outputs = [process.communicate(timeout=120) for process in processes]
        documents = [json.loads(stdout) for stdout, _stderr in outputs]
        self.assertEqual([process.returncode for process in processes], [0, 0], outputs)
        self.assertIn("done", [document["status"] for document in documents])
        self.assertTrue({document["status"] for document in documents} <= {"done", "busy"})
        rows = self.ledger_rows()
        self.assertEqual([(row["agent_id"], row["id"].startswith("dispatch-child-")) for row in rows], [("main-one", True)])
        again = self.run_job("reports")
        self.assertEqual((again["queued"], again["accepted"]), ([], []))
        self.assertEqual(len(self.ledger_rows()), 1)


class ReportTests(Fixture):
    def test_the_first_run_records_the_history_and_later_runs_queue_each_new_report_once(self):
        self.child("work-old", "run-0002", status="completed")
        self.loop("work-loop-old", "loop-old", "completed", latestWorkRunId="run-0009")
        first = self.run_job("reports")
        self.assertEqual((first["baseline"], first["queued"]), (2, []))
        self.assertEqual(self.ledger_rows(), [])
        child = self.child("work-new", "run-0003", status="completed",
                           taskBinding={"workflowId": "wf", "taskId": "T1", "title": "t", "unrelated": 1})
        loop = self.loop("work-loop", "loop-new", "needs-human-decision", latestWorkRunId="run-0004",
                         pendingDecisionId="d1", decisions={"d1": {"id": "d1", "questionHash": "q", "status": "open",
                                                                   "question": "Proceed?"}})
        second = self.run_job("reports")
        self.assertEqual(sorted(item["kind"] for item in second["queued"]), ["child", "workflow"])
        rows = {row["id"]: row for row in self.ledger_rows()}
        event = reports.stringify(["loop-new", "needs-human-decision", "run-0004", None, "d1", "q", "open"])
        identity = reports.stringify(["main-one", "work-new", "run-0003", "completed"])
        workflow_id = f"dispatch-report-{reports.digest(event)}-1"
        child_id = f"dispatch-child-{reports.digest(identity)}"
        self.assertEqual(set(rows), {workflow_id, child_id})
        workflow_text, child_text = rows[workflow_id]["text"], rows[child_id]["text"]
        self.assertTrue(workflow_text.startswith(reports.WORKFLOW_MARKER + "\n"))
        self.assertTrue(workflow_text.endswith(reports.WORKFLOW_REPORT_GUIDANCE + "\n" + reports.WORKFLOW_DECISION_GUIDANCE))
        context = json.loads(workflow_text.split("\n")[1])
        self.assertEqual((context["loopId"], context["parentAgentId"], context["parentRunId"], context["statePath"],
                          context["pendingDecision"]["question"]), ("loop-new", "main-one", "run-0001", str(loop), "Proceed?"))
        self.assertTrue(child_text.startswith(reports.CHILD_MARKER + "\n") and child_text.endswith(reports.CHILD_REPORT_GUIDANCE))
        child_context = json.loads(child_text.split("\n")[1])
        self.assertEqual((child_context["agentId"], child_context["statePath"], child_context["taskBinding"]),
                         ("work-new", str(child), {"workflowId": "wf", "taskId": "T1", "title": "t"}))
        for row in rows.values():
            self.assertEqual(json.loads(row["payload"])["execution"], {"taskMode": "direct", "deliveryId": row["id"]})
        self.assertEqual(self.run_job("reports")["queued"], [])
        # A new event of the same loop (another terminal run) is a new report.
        state = json.loads(loop.read_text())
        atomic_write_json(loop, {**state, "status": "completed", "latestWorkRunId": "run-0005", "pendingDecisionId": None})
        self.assertEqual([item["kind"] for item in self.run_job("reports")["queued"]], ["workflow"])

    def test_accepted_reports_other_conversations_direct_runs_and_loop_members_are_not_queued(self):
        self.run_job("reports")
        # Accepted already: the session has a run carrying the report's dispatch ID (the extension delivered it).
        identity = reports.stringify(["main-one", "work-done", "run-0002", "completed"])
        self.run_state("main-one", "run-0090", role="main", dispatchId=f"dispatch-child-{reports.digest(identity)}")
        self.child("work-done", "run-0002", status="completed")
        # A loop's own Work run reports through its loop, never as a background child.
        self.child("work-member", "run-0003", status="completed")
        self.loop("work-member", "loop-member", "active")
        # A direct helper run, and a child of an earlier conversation.
        self.child("work-direct", "run-0004", status="completed", taskMode="direct")
        self.run_state("main-one", "run-0005", role="main", conversationId="conversation-zero")
        self.run_state("work-old", "run-0006", role="work", taskMode="work", parentAgentId="main-one",
                       parentRunId="run-0005")
        result = self.run_job("reports")
        self.assertEqual(result["queued"], [])
        self.assertEqual(result["accepted"], [f"dispatch-child-{reports.digest(identity)}"])
        self.assertEqual(self.ledger_rows(), [])

    def test_an_internal_session_reports_to_itself_under_its_primarys_identity(self):
        self.run_job("reports")
        internal = "main-205e403e-17b9-4e84-ad9a-4647d7a75fbd-c2"
        self.session(internal, "conversation-two")
        self.run_state(internal, "run-0010", role="main", conversationId="conversation-two")
        self.run_state("work-x", "run-0011", role="work", taskMode="work", parentAgentId=internal, parentRunId="run-0010")
        queued = self.run_job("reports")["queued"]
        identity = reports.stringify(["main-205e403e-17b9-4e84-ad9a-4647d7a75fbd", "work-x", "run-0011", "completed"])
        self.assertEqual([(item["agentId"], item["dispatchId"]) for item in queued],
                         [(internal, f"dispatch-child-{reports.digest(identity)}")])


class ReservationTests(Fixture):
    def reservation(self, due, importance="normal", owner="main-one"):
        room = owners.owners_room(owner)
        folder = reservations.folder(self.runtime_root, room)
        folder.mkdir(parents=True, exist_ok=True)
        value = {"schemaVersion": 1, "id": team_messages.new_id("msg"), "room": room, "owner": owner,
                 "dueAt": due.isoformat().replace("+00:00", "Z"), "note": "check the build", "importance": importance,
                 "checkSeconds": reservations.IMPORTANCE[importance], "status": "pending", "createdAt": "2026-12-03T00:00:00Z"}
        atomic_write_json(folder / f"{value['id']}.json", value)
        time.sleep(0.001)
        return value

    def test_a_due_reservation_is_queued_for_its_owner_once_and_a_day_late_one_is_let_go(self):
        now = datetime.now(timezone.utc)
        due = self.reservation(now - timedelta(minutes=1))
        late = self.reservation(now - timedelta(hours=25))
        later = self.reservation(now + timedelta(hours=1), importance="high")
        result = self.run_job("reservations")
        self.assertEqual(([item["id"] for item in result["fired"]], [item["id"] for item in result["skipped"]],
                          [item["id"] for item in result["pending"]], result["nextCheckSeconds"]),
                         ([due["id"]], [late["id"]], [later["id"]], 5))
        rows = self.ledger_rows()
        self.assertEqual([(row["id"], row["agent_id"]) for row in rows], [(reservations.DISPATCH_PREFIX + due["id"], "main-one")])
        self.assertEqual(rows[0]["text"], reservations.start_message(due))
        self.assertTrue(rows[0]["text"].startswith(reservations.MARKER + "\n{\"id\":"))
        closed = {item["id"]: item for item in reservations.listing(self.runtime_root, owners.owners_room("main-one"),
                                                                    everything=True)}
        self.assertEqual((closed[due["id"]]["status"], closed[due["id"]]["closedBy"], closed[late["id"]]["status"]),
                         ("fired", "background", "skipped"))
        again = self.run_job("reservations")
        self.assertEqual((again["fired"], again["skipped"], len(self.ledger_rows())), ([], [], 1))

    def test_without_pending_reservations_the_caller_checks_again_in_30_seconds(self):
        self.assertEqual(self.run_job("reservations")["nextCheckSeconds"], reservations.IDLE_CHECK_SECONDS)


class BackgroundCompanionTests(Fixture):
    def test_a_job_outcome_goes_to_the_companion_file_without_rewriting_the_project_snapshot(self):
        from screen import project, publish
        location = store.locate(self.root)
        publish.refresh(self.root, force=True)
        path = location.path("project")
        shown, inode = store.read(path), path.stat().st_ino
        clock = Clock()
        for job in ("reports", "reservations", "reports"):
            clock.now += 10
            self.assertEqual(self.run_job(job, clock=clock)["status"], "done")
            written = [item["path"] for item in publish.publish_changes(self.root)]
            self.assertEqual(written, ["project-background.json"])
            self.assertEqual((store.read(path)["revision"], path.stat().st_ino), (shown["revision"], inode))
            companion = project.read_background(location)
            self.assertEqual(companion["jobs"], reports.snapshot(self.runtime_root))
            self.assertEqual((companion["kind"], companion["projectId"], companion["freshUntil"]),
                             ("project-background", location.project_id, None))
        self.assertEqual(companion["revision"], 3)
        self.assertEqual(companion["jobs"]["reports"]["lastRunAt"], reports.snapshot(self.runtime_root)["reports"]["lastRunAt"])
        # Publishing the same outcomes again writes nothing.
        self.assertTrue(project.publish_background(location)["unchanged"])
        # Another change rewrites the project snapshot, which then carries the outcomes current at that time.
        self.loop("work-a", "loop-new", "active")
        self.assertIn("project.json", [item["path"] for item in publish.publish_changes(self.root)])
        self.assertEqual(store.read(path)["background"], reports.snapshot(self.runtime_root))
        self.assertEqual(store.read(path)["revision"], shown["revision"] + 1)


class CommandLineTests(Fixture):
    def test_every_job_runs_from_the_cli_alone_and_the_companion_file_shows_its_outcome(self):
        environment = {key: value for key, value in os.environ.items() if key != maintenance.PARENT_STATE_ENV}
        for job in reports.JOBS:
            completed = subprocess.run([sys.executable, str(SCRIPT), job, "--project-root", str(self.root)],
                                       capture_output=True, text=True, timeout=120, env=environment)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            document = json.loads(completed.stdout)
            self.assertEqual((document["kind"], document["job"], document["status"]), ("background", job, "done"))
        from screen import project
        location = store.locate(self.root)
        self.assertIsNone(store.read(location.path("project")), "a job outcome alone writes no project snapshot")
        jobs = project.read_background(location)["jobs"]
        self.assertEqual(sorted(jobs), sorted(reports.JOBS))
        self.assertEqual(jobs["reports"]["outcome"], {"baseline": 0, "queued": 0, "accepted": 0})
        refused = subprocess.run([sys.executable, str(SCRIPT), "reports", "--project-root", str(self.root / "missing")],
                                 capture_output=True, text=True, timeout=60, env=environment)
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(json.loads(refused.stdout)["kind"], "error")


if __name__ == "__main__":
    unittest.main()
