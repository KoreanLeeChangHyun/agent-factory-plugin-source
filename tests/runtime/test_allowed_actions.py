"""Allowed actions and the run lifecycle (refactoring unit P9: K1, K3, K14, K20).

The plugin computes what may be done with an agent's runs, decisions, questions and tasks, and the run-lifecycle
values the extension host used to keep in memory (active run, open decision, Goal wait). The screen and the commands
use the same functions, so these tests check both: the verdicts on the agent and project snapshots and in
`exec.py status --agent`, and that each command refuses or performs exactly what its verdict says (patching the
verdict function changes the command's judgement).

The extension's single-chat characterization cases this unit settles in the plugin:

- E2 (K1): messages queued behind an interview question leave its answer usable. Phase 1 recorded it as an expected
  failure (characterization-single-chat "E2 interview gate"); here it is an ordinary plugin test.
- E2: one-click approval answers the pending decision once.
- E3 (K3, K14): stop targets the running run; a run waiting for a decision can be cancelled whether or not the agent
  is busy.
"""
import runtime_test_home  # noqa: F401  Isolate all runtime subprocesses from the real home.
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest import mock

from test_agent_exec import load_module
from contracts import actions as contract
from contracts import status as run_status
from runs import actions
from screen import agent as agent_screen
from screen import project as project_screen
from screen import store
from tasks.loop import commands as loop_commands

ALLOW = {"allowed": True}


def block(reason):
    return {"allowed": False, "reason": reason}


class Fixture(unittest.TestCase):
    def setUp(self):
        self.runtime = load_module()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.binding = self.runtime.runtime_paths.resolve(self.root, create=True)
        self.agents = Path(self.binding["agentsRoot"])
        self.session("main-one", "main", conversationId="conversation-one")

    def session(self, agent, role, **extra):
        directory = self.runtime.agent_directory(self.root, agent, create=True)
        self.runtime.atomic_write_json(directory / "session.json", {
            "agentId": agent, "role": role, "provider": "codex", "projectRoot": str(self.root), **extra})

    def run_in(self, status, agent="main-one", role="main", **extra):
        session = self.runtime.safe_read_json(self.runtime.agent_directory(self.root, agent) / "session.json")
        prepared = self.runtime.create_run(project_root=self.root, agent_id=agent, actor="human", request=b"x",
                                           session={**session, "role": role, "maxAttempts": 1})
        path = Path(prepared["statePath"])
        self.runtime.update_json(path, path.parent / ".state.lock", lambda value: value.update(status=status, **extra))
        return self.runtime.safe_read_json(path)

    def state(self, run, agent="main-one"):
        return self.runtime.safe_read_json(self.runtime.state_file(self.root, agent, run["runId"]))

    def agent(self, agent="main-one"):
        return actions.load(self.agents, agent)

    def snapshot(self, agent="main-one"):
        body, _ = agent_screen.build(store.locate(self.root), agent)
        return body

    def cancel(self, run, agent="main-one"):
        try:
            self.runtime.command_cancel(Namespace(project_root=self.root, agent=agent, run_id=run["runId"]))
        except self.runtime.ContractError as error:
            return error.code
        return self.state(run, agent)["status"]

    def status(self, agent="main-one"):
        emitted = []
        with mock.patch.object(self.runtime, "emit", emitted.append):
            self.runtime.command_status(self.runtime.parse_args(
                ["status", "--project-root", str(self.root), "--agent", agent]))
        return emitted[0]

    def ask(self, run, question_id="scope"):
        """An intent question asked by Main's run, as `exec.py intent ask` records it."""
        intent = {"agentId": "main-one", "requestId": "request-one", "questionId": question_id, "revision": 2}
        store_value = {"schemaVersion": 1, "agentId": "main-one", "requests": {"request-one": {
            "id": "request-one", "revision": 2, "closed": False, "conversationId": "conversation-one",
            "items": {"unknown-one": {"id": "unknown-one", "kind": "unknown", "status": "open"}},
            "questions": {question_id: {"itemId": "unknown-one", "runId": run["runId"], "answer": None,
                                        "question": {"id": question_id, "text": "Which scope?", "intent": intent}}},
            "history": [], "check": None}}}
        self.runtime.atomic_write_json(self.runtime.agent_directory(self.root, "main-one") / "intent.json", store_value)
        return intent


class DecisionTests(Fixture):
    def test_e2_messages_queued_behind_the_question_leave_its_answer_usable(self):
        """K1: the open decision and its question stay answerable; waiting messages are no input to the verdict.

        Messages the Human writes while the decision waits are held outside the run records (the extension's queue
        today, the queue ledger from P10). They never close the decision or block its answer: the answer goes first.
        """
        run = self.run_in("needs-human-decision", decisionKind="clarification")
        self.ask(run)
        lifecycle = actions.lifecycle(self.agent())
        self.assertEqual(lifecycle["openDecision"]["runId"], run["runId"])
        self.assertEqual(lifecycle["openDecision"]["actions"]["canAnswer"], {"allowed": True, "via": "send"})
        self.assertEqual([question["actions"]["canAnswer"] for question in lifecycle["questions"]], [ALLOW])
        snapshot = self.snapshot()
        self.assertEqual([item["runId"] for item in snapshot["decisions"]], [run["runId"]])
        self.assertTrue(snapshot["decisions"][0]["actions"]["canAnswer"]["allowed"])
        self.assertEqual(snapshot["questions"][0]["actions"]["canAnswer"], ALLOW)
        # The answer the screen allows is the one the send accepts (the same question_reason).
        intent = snapshot["questions"][0]["intent"]
        self.runtime.intents.validate_answer(self.runtime, self.root, "main-one", intent, "the plugin")

    def test_e2_one_click_approval_answers_the_pending_decision_once(self):
        run = self.run_in("needs-human-decision", decisionKind="approval")
        verdicts = actions.lifecycle(self.agent())["openDecision"]["actions"]
        self.assertEqual(verdicts["canApprove"], {"allowed": True, "via": "send"})
        # The approval is the next message of the conversation; once sent, the decision is answered.
        self.run_in("running")
        agent = self.agent()
        self.assertIsNone(actions.lifecycle(agent)["openDecision"])
        answered = actions.decision_verdicts(self.state(run), agent)
        self.assertEqual(answered["canApprove"], block("decision_answered"))
        self.assertEqual(answered["canAnswer"], block("decision_answered"))
        self.assertEqual(self.snapshot()["decisions"], [])

    def test_p10_a_response_naming_irreversible_operations_is_never_approved_by_one_click(self):
        """Moved from the extension (E2's `describeDecisionApproval`): the Human names such operations in a reply."""
        run = self.run_in("needs-human-decision", decisionKind="approval")
        result = self.runtime.agent_directory(self.root, "main-one") / "runs" / run["runId"] / "result.md"
        result.write_text("Uncommitted changes stay as they are.\nShall I run `git reset --hard origin/main`?\n",
                          encoding="utf-8")
        decision = actions.lifecycle(self.agent())["openDecision"]
        self.assertEqual(decision["actions"]["canAnswer"], {"allowed": True, "via": "send"}, "a reply still answers it")
        self.assertEqual(decision["actions"]["canApprove"], block("decision_irreversible"))
        self.assertEqual(decision["irreversible"], ["git reset --hard origin/main"])
        self.assertEqual(self.snapshot()["decisions"][0]["actions"]["canApprove"], block("decision_irreversible"))
        status = self.status()["openDecision"]
        self.assertEqual((status["actions"]["canApprove"], status["irreversible"]),
                         (block("decision_irreversible"), ["git reset --hard origin/main"]))
        self.assertEqual(contract.validate(status["actions"]), [])
        # A response without such operations keeps one-click approval and lists none.
        result.write_text("Shall I run `git checkout main` and `git restore --staged notes.md`?\n", encoding="utf-8")
        decision = actions.lifecycle(self.agent())["openDecision"]
        self.assertEqual(decision["actions"]["canApprove"], {"allowed": True, "via": "send"})
        self.assertNotIn("irreversible", decision)

    def test_irreversible_operations_match_the_extension_cases(self):
        cases = {
            "Run `git reset --hard HEAD~1`?": ["git reset --hard HEAD~1"],
            "git push --force origin main": ["git push --force origin main"],
            "git push -f origin main": ["git push -f origin main"],
            "git clean -fd": ["git clean -fd"],
            "git clean -n": [],
            "git checkout -- src/a.ts": ["git checkout -- src/a.ts"],
            "git checkout feature": [],
            "git restore src/a.ts": ["git restore src/a.ts"],
            "git restore --staged src/a.ts": [],
            "git stash drop": ["git stash drop"],
            "git branch -D old": ["git branch -D old"],
            "rm -rf build": ["rm -rf build"],
            "rm notes.md": [],
            "커밋하지 않은 변경을 삭제해도 될까요?": ["커밋하지 않은 변경을 삭제해도 될까요?"],
            "커밋하지 않은 변경은 보존합니다.": [],
            "- I will discard the uncommitted changes.": ["I will discard the uncommitted changes."],
            "Local changes are kept intact.": [],
        }
        for text, expected in cases.items():
            self.assertEqual(actions.irreversible_operations(text), expected, text)

    def test_only_an_approval_decision_can_be_approved(self):
        self.run_in("needs-human-decision", decisionKind="clarification")
        verdicts = actions.lifecycle(self.agent())["openDecision"]["actions"]
        self.assertTrue(verdicts["canAnswer"]["allowed"])
        self.assertEqual(verdicts["canApprove"], block("decision_not_approval"))

    def test_a_new_conversation_closes_the_decision(self):
        self.run_in("needs-human-decision", decisionKind="approval")
        self.session("main-one", "main", conversationId="conversation-two")
        self.assertIsNone(actions.lifecycle(self.agent())["openDecision"])

    def test_a_question_of_a_changed_request_or_with_an_answer_is_not_answerable(self):
        run = self.run_in("needs-human-decision")
        intent = self.ask(run)
        path = self.runtime.agent_directory(self.root, "main-one") / "intent.json"
        value = self.runtime.safe_read_json(path)
        value["requests"]["request-one"]["revision"] = 3
        self.runtime.atomic_write_json(path, value)
        self.assertEqual(actions.lifecycle(self.agent())["questions"][0]["actions"]["canAnswer"], block("intent_stale"))
        with self.assertRaises(self.runtime.ContractError) as raised:
            self.runtime.intents.validate_answer(self.runtime, self.root, "main-one", intent, "late")
        self.assertEqual(raised.exception.code, "intent_stale")

    def test_the_intent_answer_uses_the_question_verdict(self):
        run = self.run_in("needs-human-decision")
        intent = self.ask(run)
        with mock.patch.object(self.runtime.intents, "question_reason", return_value=("intent_invalid", "closed")), \
                self.assertRaises(self.runtime.ContractError) as raised:
            self.runtime.intents.validate_answer(self.runtime, self.root, "main-one", intent, "answer")
        self.assertEqual(raised.exception.code, "intent_invalid")

    def test_a_held_child_decision_is_answered_through_its_loop_and_stays_protected(self):
        self.session("work-one", "work")
        run = self.run_in("needs-human-decision", agent="work-one", role="work",
                          taskBinding={"workflowId": "flow-one", "taskId": "task-one"})
        loop = {"loopId": "loop-one", "status": "needs-human-decision", "pendingDecisionId": "decision-one",
                "decisions": {"decision-one": {"id": "decision-one", "runId": run["runId"]}},
                "currentChild": {"agentId": "work-one", "runId": run["runId"], "role": "work"},
                "workflow": {"id": "flow-one", "tasks": [{"id": "task-one"}]}}
        self.write_loop("work-one", loop)
        entry = actions.lifecycle(self.agent("work-one"))["openDecision"]
        self.assertEqual(entry["heldBy"], "loop-one")
        self.assertEqual(entry["actions"]["canAnswer"], {"allowed": True, "via": "loop"})
        self.assertEqual(entry["actions"]["canCancel"], block("run_terminal"))
        self.assertEqual(self.cancel(run, "work-one"), "run_terminal")
        # A loop that holds the run but no longer waits for this decision cannot take an answer.
        self.write_loop("work-one", {**loop, "pendingDispatch": {"role": "work"}})
        self.assertEqual(actions.lifecycle(self.agent("work-one"))["openDecision"]["actions"]["canAnswer"],
                         block("decision_stale"))

    def write_loop(self, agent, loop):
        path = self.agents / agent / "loops" / loop["loopId"] / "state.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        self.runtime.atomic_write_json(path, loop)
        return path


class CancelTests(Fixture):
    def test_e3_stop_targets_the_running_run(self):
        self.run_in("completed")
        running = self.run_in("accepted")
        lifecycle = actions.lifecycle(self.agent())
        self.assertEqual(lifecycle["activeRun"]["runId"], running["runId"])
        self.assertEqual(lifecycle["activeRunCount"], 1)
        snapshot = self.snapshot()
        self.assertEqual(snapshot["activeRun"]["runId"], running["runId"])
        self.assertEqual(snapshot["runs"][0]["actions"], {"canCancel": ALLOW})
        self.assertEqual(self.cancel(running), "cancelled")
        self.assertIsNone(actions.lifecycle(self.agent())["activeRun"])

    def test_k3_an_open_conversation_decision_is_cancelled_when_the_agent_is_idle(self):
        """The extension called cancel only while busy; the plugin ends a waiting decision either way."""
        run = self.run_in("needs-human-decision", decisionKind="approval")
        self.assertEqual(actions.lifecycle(self.agent())["activeRunCount"], 0)
        self.assertEqual(self.snapshot()["decisions"][0]["actions"]["canCancel"], ALLOW)
        self.assertEqual(self.cancel(run), "cancelled")
        self.assertTrue(self.state(run)["cancelRequested"])
        self.assertIsNone(actions.lifecycle(self.agent())["openDecision"])
        self.assertEqual(self.cancel(run), "run_terminal")

    def test_k3_a_released_child_decision_is_cancelled_while_its_agent_is_busy(self):
        self.session("work-one", "work")
        decision = self.run_in("needs-human-decision", agent="work-one", role="work",
                               taskBinding={"workflowId": "flow-one", "taskId": "task-one"})
        self.run_in("running", agent="work-one", role="work")
        agent = self.agent("work-one")
        self.assertEqual(actions.lifecycle(agent)["activeRunCount"], 1)
        self.assertEqual(actions.cancel_verdict(self.state(decision, "work-one"), agent), ALLOW)
        self.assertEqual(self.cancel(decision, "work-one"), "cancelled")

    def test_an_answered_conversation_decision_stays_ended(self):
        run = self.run_in("needs-human-decision")
        self.run_in("completed")
        self.assertEqual(actions.cancel_verdict(self.state(run), self.agent()), block("run_terminal"))
        self.assertEqual(self.cancel(run), "run_terminal")

    def test_cancel_uses_the_cancel_verdict(self):
        running = self.run_in("accepted")
        with mock.patch.object(actions, "cancel_verdict", return_value=block("run_terminal")) as verdict:
            self.assertEqual(self.cancel(running), "run_terminal")
        verdict.assert_called()
        self.assertEqual(self.state(running)["status"], "accepted")

    def test_a_run_that_turns_into_a_decision_during_the_cancel_stays_protected(self):
        """Judged first as running, it is re-judged under the lock without its loops and refused as before."""
        self.session("work-one", "work")
        run = self.run_in("running", agent="work-one", role="work")
        real = self.runtime.update_json

        def worker_ends_first(path, lock, change):
            real(path, lock, lambda value: value.update(status="needs-human-decision"))
            return real(path, lock, change)

        with mock.patch.object(self.runtime, "update_json", side_effect=worker_ends_first):
            self.assertEqual(self.cancel(run, "work-one"), "run_terminal")
        self.assertEqual(self.state(run, "work-one")["status"], "needs-human-decision")


class GoalTests(Fixture):
    def goal(self, action):
        args = self.runtime.parse_args(["goal", "--project-root", str(self.root), "--agent", "main-one", action])
        try:
            with mock.patch.object(self.runtime, "emit"):
                self.runtime.command_goal(args)
        except self.runtime.ContractError as error:
            return error.code
        return "accepted"

    def test_a_pending_goal_control_is_a_goal_wait_that_blocks_another_control(self):
        running = self.run_in("running", goalControl={"id": "control-one", "action": "pause"})
        lifecycle = actions.lifecycle(self.agent())
        self.assertEqual(lifecycle["goalWait"], {"runId": running["runId"], "action": "pause", "controlId": "control-one"})
        self.assertEqual(lifecycle["actions"]["canGoal"], block("goal_control_pending"))
        self.assertEqual(self.snapshot()["goalWait"]["action"], "pause")
        self.assertEqual(self.goal("clear"), "goal_control_pending")

    def test_a_refresh_is_never_a_goal_wait(self):
        self.run_in("running", goalControl={"id": "control-one", "action": "get"})
        lifecycle = actions.lifecycle(self.agent())
        self.assertIsNone(lifecycle["goalWait"])
        self.assertEqual(lifecycle["actions"]["canGoal"], ALLOW)

    def test_goal_verdict_judges_role_and_parallel_runs(self):
        self.run_in("running")
        self.run_in("running")
        self.assertEqual(actions.goal_verdict(self.agent()), block("session_busy"))
        self.assertEqual(self.goal("pause"), "session_busy")
        self.session("work-one", "work")
        self.assertEqual(actions.goal_verdict(self.agent("work-one")), block("goal_role_invalid"))

    def test_goal_reads_are_never_blocked_and_controls_use_the_goal_verdict(self):
        self.run_in("running", goalControl={"id": "control-one", "action": "pause"})
        self.assertEqual(self.goal("get"), "accepted")
        with mock.patch.object(actions, "goal_verdict", return_value=block("session_busy")) as verdict:
            self.assertEqual(self.goal("disable"), "session_busy")
        verdict.assert_called_once()


class StatusTests(Fixture):
    def test_status_without_a_run_reports_the_agent_lifecycle(self):
        self.run_in("completed")
        decision = self.run_in("needs-human-decision", decisionKind="approval")
        document = self.status()
        self.assertEqual(document["kind"], "agent-status")
        self.assertEqual(document["agentId"], "main-one")
        self.assertIsNone(document["activeRun"])
        self.assertEqual(document["openDecision"]["runId"], decision["runId"])
        self.assertIsNone(document["goalWait"])
        self.assertEqual(document["actions"], {"canGoal": ALLOW})
        self.assertEqual(contract.validate(document["actions"]), [])
        self.assertEqual(contract.validate(document["openDecision"]["actions"]), [])

    def test_status_with_a_run_keeps_its_document(self):
        run = self.run_in("completed")
        emitted = []
        with mock.patch.object(self.runtime, "emit", emitted.append):
            self.runtime.command_status(self.runtime.parse_args(
                ["status", "--project-root", str(self.root), "--agent", "main-one", "--run-id", run["runId"]]))
        self.assertEqual(set(emitted[0]), {"schemaVersion", "kind", "run", "heartbeat"})

    def test_a_document_needs_a_run(self):
        with self.assertRaises(self.runtime.ContractError) as raised:
            self.runtime.command_status(self.runtime.parse_args(
                ["status", "--project-root", str(self.root), "--agent", "main-one", "--document", "state"]))
        self.assertEqual(raised.exception.code, "invalid_arguments")


class WorkerCommandTests(unittest.TestCase):
    """K20: the command a Human instruction to a worker applies (was AC:sendWorkerCommand)."""

    def loop(self, loop_id, status, created, **extra):
        return {"loopId": loop_id, "status": status, "createdAt": created, "latestWorkRunId": f"run-{loop_id}",
                "execution": {"taskBinding": {"taskId": f"task-{loop_id}"}},
                "workflow": {"id": f"flow-{loop_id}", "tasks": [{"id": f"task-{loop_id}", "workRunId": f"run-{loop_id}"}]},
                **extra}

    def test_one_active_task_is_steered(self):
        loops = [self.loop("one", "completed", "1"), self.loop("two", "active", "2")]
        self.assertEqual(loop_commands.worker_command(loops),
                         {"allowed": True, "command": "steer", "loopId": "two", "taskId": "task-two", "runId": "run-two"})

    def test_an_idle_worker_starts_a_new_task_from_its_latest_settings(self):
        loops = [self.loop("one", "completed", "1"), self.loop("two", "failed", "2")]
        self.assertEqual(loop_commands.worker_command(loops), {"allowed": True, "command": "start", "sourceLoopId": "two"})
        self.assertEqual(loop_commands.worker_command([]), block("worker_command_unsupported"))

    def test_rework_revises_an_ended_task_of_an_idle_worker(self):
        loops = [self.loop("one", "completed", "1")]
        self.assertEqual(loop_commands.worker_command(loops, {"workflowId": "flow-one", "taskId": "task-one"}),
                         {"allowed": True, "command": "revise", "loopId": "one", "workflowId": "flow-one",
                          "taskId": "task-one", "runId": "run-one"})
        self.assertEqual(loop_commands.worker_command(loops, {"workflowId": "flow-x", "taskId": "task-one"}),
                         block("worker_rework_scope"))
        busy = [*loops, self.loop("two", "active", "2")]
        self.assertEqual(loop_commands.worker_command(busy, {"workflowId": "flow-one", "taskId": "task-one"}),
                         block("worker_rework_busy"))
        pending = [self.loop("one", "completed", "1", pendingDispatch={"role": "work"})]
        self.assertEqual(loop_commands.worker_command(pending, {"workflowId": "flow-one", "taskId": "task-one"}),
                         block("revision_unavailable"))

    def test_blocked_selections(self):
        two = [self.loop("one", "active", "1"), self.loop("two", "active", "2")]
        self.assertEqual(loop_commands.worker_command(two), block("worker_command_ambiguous"))
        unready = [self.loop("one", "active", "1", latestWorkRunId=None)]
        self.assertEqual(loop_commands.worker_command(unready), block("worker_command_not_ready"))

    def test_task_actions_stop_and_command_follow_the_loop(self):
        active, ended = self.loop("one", "active", "1"), self.loop("two", "completed", "2")
        self.assertEqual(loop_commands.task_actions(active, [active, ended])["workerCommand"]["command"], "steer")
        self.assertEqual(loop_commands.task_actions(active, [active, ended])["canStop"], ALLOW)
        self.assertEqual(loop_commands.task_actions(ended, [ended])["workerCommand"]["command"], "revise")
        self.assertEqual(loop_commands.task_actions(ended, [ended])["canStop"], block("loop_closed"))
        multi = {**active, "workflow": {"id": "flow-one", "tasks": [{"id": "a"}, {"id": "b"}]}}
        self.assertEqual(loop_commands.task_actions(multi, [multi])["canStop"], block("loop_stop_scope"))
        for value in (loop_commands.task_actions(active, [active]), loop_commands.task_actions(ended, [ended])):
            self.assertEqual(contract.validate(value), [])


class TaskCommandTests(Fixture):
    """`loop.py stop-task` and `revise` check the verdicts the project screen shows."""

    def host(self):
        from tasks.loop import host
        created = host.create(services={"team": "conductor.team", "control_center": "conductor.control_center"})
        created.public_state = lambda state, *rest: state  # The bare fixture loops lack the full public view.
        return created

    def write(self, state):
        path = self.agents / "work-one" / "loops" / state["loopId"] / "state.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        self.runtime.atomic_write_json(path, {"verificationAgentId": None, "statePath": str(path), **state})
        return path

    def test_stop_task_and_the_screen_share_stop_reason(self):
        self.session("work-one", "work")
        loop = {"loopId": "loop-one", "status": "completed", "workAgentId": "work-one", "createdAt": "1",
                "execution": {"taskBinding": {"taskId": "task-one"}},
                "workflow": {"id": "flow-one", "tasks": [{"id": "task-one", "workRunId": "run-one"}]}}
        self.write(loop)
        workflows = project_screen.build(store.locate(self.root))[0]["workflows"]
        self.assertEqual(workflows[0]["actions"]["canStop"], block("loop_closed"))
        self.assertEqual(workflows[0]["actions"]["workerCommand"]["command"], "revise")
        host = self.host()
        args = Namespace(project_root=self.root, work_agent="work-one", loop_id="loop-one", actor="human",
                         authorization_reference="click", decision_evidence="stop", workflow_id="flow-one",
                         task_id="task-one")
        self.assertEqual(loop_commands.stop_task(host, args)["status"], "completed")  # Already ended: unchanged.
        with mock.patch.object(loop_commands, "stop_reason", return_value="loop_stop_dispatch_uncertain"), \
                self.assertRaises(self.runtime.ContractError) as raised:
            loop_commands.stop_task(host, args)
        self.assertEqual(raised.exception.code, "loop_stop_dispatch_uncertain")

    def test_revise_uses_revision_reason(self):
        self.session("work-one", "work")
        self.write({"loopId": "loop-one", "status": "completed", "workAgentId": "work-one",
                    "execution": {"taskBinding": {"taskId": "task-one"}},
                    "workflow": {"id": "flow-one", "tasks": [{"id": "task-one", "workRunId": "run-one"}]}})
        args = Namespace(project_root=self.root, work_agent="work-one", loop_id="loop-one", actor="human",
                         authorization_reference="click", decision_evidence="rework", workflow_id="flow-one",
                         task_id="task-one", run_id="run-one", message="again", work_profile=None)
        with mock.patch.object(loop_commands, "revision_reason", return_value="revision_unavailable") as reason, \
                self.assertRaises(self.runtime.ContractError) as raised:
            loop_commands.revise_loop(self.host(), args)
        self.assertEqual(raised.exception.code, "revision_unavailable")
        reason.assert_called_once()


class ContractTests(unittest.TestCase):
    def test_verdict_shape_and_reasons(self):
        self.assertEqual(contract.allow(), ALLOW)
        self.assertEqual(contract.block("run_terminal"), block("run_terminal"))
        with self.assertRaises(ValueError):
            contract.block("not-a-reason")
        self.assertEqual(contract.validate({"canCancel": ALLOW, "canGoal": block("session_busy")}), [])
        self.assertEqual(contract.validate({"canFly": ALLOW}), ["unknown action: canFly"])
        self.assertEqual(contract.validate({"canGoal": {"allowed": False, "reason": "why"}}),
                         ["unknown reason for canGoal: 'why'"])

    def test_require_raises_the_reason_as_the_error_code(self):
        from storage.errors import ContractError
        with self.assertRaises(ContractError) as raised:
            contract.require(block("goal_control_pending"))
        self.assertEqual(raised.exception.code, "goal_control_pending")
        contract.require(ALLOW)

    def test_loop_awaits_matches_the_loop_answer_precondition(self):
        loop = {"status": run_status.DECISION, "pendingDecisionId": "d1", "decisions": {"d1": {"id": "d1", "runId": "r1"}},
                "currentChild": {"runId": "r1"}}
        self.assertTrue(run_status.loop_awaits(loop, "r1"))
        self.assertFalse(run_status.loop_awaits(loop, "r2"))
        self.assertFalse(run_status.loop_awaits({**loop, "status": "active"}, "r1"))
        self.assertFalse(run_status.loop_awaits({**loop, "pendingDispatch": {"role": "work"}}, "r1"))


if __name__ == "__main__":
    unittest.main()
