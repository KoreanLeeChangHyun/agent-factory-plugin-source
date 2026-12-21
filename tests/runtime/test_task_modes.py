"""Bounded route and native Plan transitions for independent Verification."""
import runtime_test_home  # noqa: F401 - imported for its side effect: isolates the runtime home
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from native_fixtures import native, runtime, native_fixture
from tasks.modes import route_instruction
from execution.prompts import PromptParts


class TaskModeTests(unittest.TestCase):
    def test_new_main_default_and_explicit_dispatch_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            session = {"role": "main", "maxAttempts": 1}
            default = runtime.create_run(project_root=root, agent_id="main-default", actor="human", request=b"task", session=session)
            self.assertEqual(default["taskMode"], "direct")
            for mode in ("orchestrate", "direct", "work", "plan", "verification", "plan-work", "work-verification", "plan-work-verification"):
                state = runtime.create_run(project_root=root, agent_id="main-selected", actor="human", request=b"task", session=session,
                                           execution_options={"taskMode": mode}, dispatch_id="dispatch-" + mode, dispatch_operation="send")
                self.assertEqual(state["taskMode"], mode)
                self.assertEqual(state["dispatchTuple"]["executionOptions"], {"taskMode": mode})
                self.assertIn(mode, route_instruction(mode, "main"))
            with self.assertRaises(runtime.ContractError):
                route_instruction("pretend-plan", "main")

    def fixture(self, root, *, plan_status="planned", cancel=False, failure=False, supported=True, task_mode="plan-work-verification"):
        original, rpc, state = native_fixture(root, goal=False)
        state["role"] = "work"
        state["executionOptions"] = {"taskMode": task_mode}
        original.session["role"] = "work"
        original.session["nativeCapabilities"] = {"plan": supported}
        rpc.events = []
        call = rpc.call

        def dispatch(method, params, timeout=15):
            if method == "collaborationMode/list":
                rpc.calls.append((method, params))
                return {"data": [{"mode": "plan"}, {"mode": "default"}]}
            if method != "turn/start":
                return call(method, params, timeout)
            rpc.calls.append((method, params))
            phase = params["collaborationMode"]["mode"]
            turn_id = phase + "-turn"
            terminal = ({"status": plan_status, "plan": "Bounded implementation plan"} if phase == "plan" else
                        {"status": "completed", "resultPath": state["resultPath"], "resultText": "Implemented"})
            rpc.events.extend([
                {"method": "turn/started", "params": {"threadId": "thread-exact", "turn": {"id": turn_id}}},
                {"method": "item/completed", "params": {"threadId": "thread-exact", "turnId": turn_id,
                    "item": {"type": "agentMessage", "text": json.dumps(terminal)}}},
                {"method": "turn/completed", "params": {"threadId": "thread-exact",
                    "turn": {"id": turn_id, "status": "failed" if failure and phase == "plan" else "completed"}}},
            ])
            return {"turn": {"id": turn_id}}

        rpc.call = dispatch
        event = rpc.event

        def next_event():
            result = event()
            if cancel and result["method"] == "turn/completed":
                path = Path(state["statePath"])
                runtime.update_json(path, path.parent / ".state.lock", lambda value: value.update(cancelRequested=True))
            return result

        rpc.event = next_event
        return native.Bridge(runtime, original.session, state, rpc), rpc, state

    def test_plan_then_execution_use_one_thread_and_original_output_contract(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()) as output:
            bridge, rpc, state = self.fixture(Path(directory))
            bridge.run("original bounded request and receipt")
            turns = [params for method, params in rpc.calls if method == "turn/start"]
            self.assertEqual([turn["collaborationMode"]["mode"] for turn in turns], ["plan", "default"])
            self.assertEqual([turn["threadId"] for turn in turns], ["thread-exact", "thread-exact"])
            self.assertEqual(sum(method in ("thread/start", "thread/resume") for method, _ in rpc.calls), 1)
            self.assertEqual(turns[0]["collaborationMode"]["settings"], turns[1]["collaborationMode"]["settings"])
            self.assertEqual(turns[1]["outputSchema"], runtime.safe_read_json(Path(state["responseSchemaPath"])))
            self.assertEqual(json.loads((Path(state["statePath"]).parent / "plan.json").read_text())["status"], "planned")
            completed = [json.loads(line) for line in output.getvalue().splitlines() if json.loads(line).get("type") == "item.completed"]
            self.assertEqual(len(completed), 1)
            self.assertEqual(json.loads(completed[0]["item"]["text"])["resultText"], "Implemented")

    def test_fixed_instructions_stay_in_thread_config_across_plan_transition(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            bridge, rpc, state = self.fixture(Path(directory))
            parts = PromptParts("Fixed Work instructions", "Current request and receipt contract")
            bridge.run(parts)
            resume = next(params for method, params in rpc.calls if method == "thread/resume")
            self.assertIn(parts.fixed, resume["developerInstructions"])
            self.assertIn("Host phase contract", resume["developerInstructions"])
            turns = [params for method, params in rpc.calls if method == "turn/start"]
            self.assertEqual(len(turns), 2)
            for turn in turns:
                text = "\n".join(item.get("text", "") for item in turn["input"])
                self.assertIn(parts.dynamic, text)
                self.assertNotIn(parts.fixed, text)
                self.assertIsNone(turn["collaborationMode"]["settings"]["developer_instructions"])
            self.assertEqual(turns[-1]["outputSchema"], runtime.safe_read_json(Path(state["responseSchemaPath"])))

    def test_unresolved_human_choice_stops_without_implementation(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()) as output:
            bridge, rpc, _ = self.fixture(Path(directory), plan_status="needs-human-decision")
            bridge.run("bounded request")
            self.assertEqual(sum(method == "turn/start" for method, _ in rpc.calls), 1)
            terminal = json.loads(json.loads(output.getvalue().splitlines()[-1])["item"]["text"])
            self.assertEqual(terminal["status"], "needs-human-decision")

    def test_cancel_or_failed_plan_never_starts_execution(self):
        for failure in (False, True):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
                bridge, rpc, _ = self.fixture(Path(directory), cancel=not failure, failure=failure)
                if failure:
                    with self.assertRaises(native.NativeError):
                        bridge.run("bounded request")
                else:
                    bridge.run("bounded request")
                self.assertEqual(sum(method == "turn/start" for method, _ in rpc.calls), 1)

    def test_missing_native_support_does_not_fake_a_plan_turn(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            bridge, rpc, _ = self.fixture(Path(directory), supported=False)
            with self.assertRaisesRegex(native.NativeError, "genuine Plan"):
                bridge.run("bounded request")
            self.assertFalse(any(method == "turn/start" for method, _ in rpc.calls))


class PlanWorkTests(TaskModeTests):
    """Exercise the same native transition and stop boundaries without Verification."""

    def fixture(self, root, **kwargs):
        return super().fixture(root, task_mode="plan-work", **kwargs)

    def test_capabilities_gate_both_plan_routes(self):
        for supported in (False, True):
            with self.subTest(supported=supported), tempfile.TemporaryDirectory() as directory:
                capabilities = {"submit": {"plan": supported}, "send": {"plan": supported}}
                with mock.patch.object(native, "inspect_capabilities", return_value=capabilities), mock.patch.object(runtime, "emit") as emit:
                    runtime.main(["capabilities", "--project-root", directory])
                for operation in ("submit", "send"):
                    # Hosts drop their own conductor-mode block only when the route instruction owns it.
                    self.assertIs(emit.call_args.args[0][operation]["conductorGuidance"], True)
                    modes = emit.call_args.args[0][operation]["taskModes"]
                    self.assertIn("work", modes)
                    self.assertIn("work-verification", modes)
                    for mode in ("plan", "plan-work", "plan-work-verification"):
                        self.assertEqual(mode in modes, supported)

    def test_orchestrate_guidance_names_an_action_for_every_failure_class(self):
        # Human decision 2026-10-03: guidance only; the runtime still never re-dispatches Work.
        instruction = route_instruction("orchestrate", "main")
        for expected in ("contract - the runtime's automatic receipt recovery already ran",
                         "transient - run loop.py reconcile, read the status once more, then decide",
                         "environment - stop and report the cause to the Human",
                         "human - pass the decision to the Human",
                         "provider - report the provider's message and do not dispatch again unless the Human asks",
                         "retry a failed workLight, scribe or explore attempt once with the work profile (--work-profile work) only "
                         "when its failureClass is contract or absent",
                         # Human decision 2026-10-20, message 2159d770: no profile limits tools or writes.
                         "Every profile, explore and scribe included, runs with the run's authorized permissions; a profile limits no tools or writes."):
            self.assertIn(expected, instruction)
        for mode in ("direct", "work", "work-verification"):
            self.assertNotIn("failureClass", route_instruction(mode, "main"))
        self.assertEqual(route_instruction("orchestrate", "work"), "")

    def test_orchestrate_route_owns_the_rules_hosts_no_longer_send(self):
        # The extension omits its conductor-mode block for a runtime advertising conductorGuidance.
        instruction = route_instruction("orchestrate", "main")
        for expected in ("A single-fact web lookup is one look when one search or one read of a known page answers it; "
                         "answer it with its source.",
                         "write one request file in this run's directory starting with a `Title:` line",
                         "it becomes the task title shown to the Human",
                         "allocation taskType with the supplied modelCatalog as --model-catalog-file",
                         "without polling the child, and keep Main Goal disabled for delegated routes",
                         "a dispatch acknowledgement is not completion"):
            self.assertIn(expected, instruction)

    def test_direct_route_treats_performer_messages_as_session_turns(self):
        instruction = route_instruction("direct", "main")
        for expected in ("Direct mode (the owner works in this session itself)", "messages are turns, not task assignments",
                         "a performer/session test needs only a brief acknowledgement",
                         "Do not ask for a task assignment, helper profile or a switch to delegation mode"):
            self.assertIn(expected, instruction)

    def test_direct_route_works_itself_with_optional_parallel_helpers(self):
        # A single session may run experts as helpers like sub-agents and integrates them itself (Human decision 2026-11-10).
        instruction = route_instruction("direct", "main")
        # Simple work stays with the session; after the interview and spec, helpers take the main implementation (2026-11-14).
        for expected in ("Do simple work yourself", "write the plan/design spec yourself, then give the main implementation to helpers",
                         "independent parts in parallel only when that clearly saves time", "carries the spec's decisions, completion criteria",
                         "Start no helper for simple work, for work whose spec is not settled",
                         "loop.py start --project-root PROJECT --task-mode work", "keep doing your own part",
                         "the runtime wakes you with each result", "Check each helper's result as you would your own work",
                         "answer the Human once with the integrated result", "Start separate Verification only when the Human asks"):
            self.assertIn(expected, instruction)
        self.assertNotIn("Do not dispatch Work or Verification", instruction)
        self.assertNotIn("Relay, do not intervene", instruction)

    def test_main_guidance_reports_work_checks_without_reverification(self):
        instruction = route_instruction("plan-work", "main")
        self.assertIn("loop.py start --task-mode plan-work", instruction)
        # Main relays the result as reported and does not intervene (Human decision 2026-10-20).
        self.assertIn("Report the performer's result exactly as reported", instruction)
        self.assertIn("review implementation, rerun checks or revise the task on your own initiative", instruction)
        self.assertNotIn("compare the brief's Done", instruction)
        self.assertIn("Do not start separate Verification", instruction)
        self.assertEqual(route_instruction("plan-work", "work"), "")

    def test_orchestrate_guidance_relays_without_intervention(self):
        instruction = route_instruction("orchestrate", "main")
        for expected in ("attachments and corrections to the performer verbatim and in order",
                         "system context, not the Human's original words",
                         "preserve the Human's intentional code blocks and their whitespace",
                         "Impose no permission limits",
                         "Relay a performer's question to the Human exactly as asked",
                         "Report the performer's result exactly as reported"):
            self.assertIn(expected, instruction)
        for removed in ("e.g. no commits", "Main asks whether the original Done still holds", "compare the brief's Done"):
            self.assertNotIn(removed, instruction)

    def test_orchestrate_guidance_plans_and_follows_through(self):
        # The conductor owns a delegated request until it is finished (Human decision 2026-11-01, message 05cc11d6).
        instruction = route_instruction("orchestrate", "main")
        for expected in ("you own a delegated request until it is finished",
                         "One request may use several performers",
                         "start independent steps together and dependent ones in order, one loop per step",
                         "keeps the Human's message verbatim as Goal",
                         "Then, in this result turn, continue the plan",
                         "End each dispatching turn once the runtime accepts the step; never wait for or poll a running step",
                         "Relaying a performer's failure is your success: return status completed, not failed",
                         "loop.py revise --actor main",
                         "a second failure of the same step",
                         "the request is finished only when its plan is",
                         "gets a read-only investigation before the answer",
                         "Say unknown only after an investigation found nothing"):
            self.assertIn(expected, instruction)
        # Relay still governs content; only the follow-up rule changed.
        self.assertIn("add no requirements, constraints, prohibitions, work methods", instruction)
        self.assertNotIn("a revision goes to the performer only when the Human asks", instruction)
        # Human-selected work routes keep reporting without automatic follow-up.
        self.assertIn("a revision goes to the performer only when the Human asks", route_instruction("work", "main"))


class MessageActionTests(unittest.TestCase):
    def test_plan_only_stops_after_real_plan_and_records_read_only_receipt(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            bridge, rpc, state = TaskModeTests().fixture(Path(directory), task_mode="plan")
            run_dir = Path(state["statePath"]).parent
            state["receiptPath"] = str(run_dir / "receipt.json")
            state["receiptSchemaPath"] = str(run_dir / "receipt.schema.json")
            runtime.atomic_write_json(Path(state["receiptSchemaPath"]), runtime.receipt_schema_document(
                role="work", run_id=state["runId"], request_hash=state["requestHash"], verified_work_run_id=None))
            bridge.run("Plan only")
            turns = [params for method, params in rpc.calls if method == "turn/start"]
            self.assertEqual([turn["collaborationMode"]["mode"] for turn in turns], ["plan"])
            self.assertEqual(runtime.safe_read_json(Path(state["receiptPath"]))["changedPaths"], [])
            self.assertEqual(runtime.safe_read_json(run_dir / "plan.json")["status"], "planned")

    def test_standalone_receipt_is_request_bound_and_cannot_be_a_loop_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = runtime.create_run(project_root=root, agent_id="verify-target", actor="main",
                request=b"Inspect explicit target src/example.py", session={"role": "verification", "maxAttempts": 1},
                execution_options={"taskMode": "verification"})
            schema = runtime.safe_read_json(Path(state["receiptSchemaPath"]))
            self.assertEqual(schema["properties"]["kind"]["const"], "standalone-verification-receipt")
            self.assertNotIn("verifiedWorkRunId", schema["properties"])
            runtime.atomic_write(Path(state["resultPath"]), b"No findings")
            receipt = {"schemaVersion": "0.1.0", "kind": "standalone-verification-receipt",
                "runId": state["runId"], "requestHash": state["requestHash"], "decision": "pass", "findings": []}
            runtime.atomic_write_json(Path(state["receiptPath"]), receipt)
            runtime.validate_receipt(root, state, agent_id=state["agentId"], run_id=state["runId"])
            with self.assertRaises(runtime.ContractError):
                runtime.validate_receipt(root, {**state, "taskMode": "work-verification", "verifiedWorkRunId": "work-exact"},
                    agent_id=state["agentId"], run_id=state["runId"])
            receipt["requestHash"] = "0" * 64
            runtime.atomic_write_json(Path(state["receiptPath"]), receipt)
            with self.assertRaises(runtime.ContractError):
                runtime.validate_receipt(root, state, agent_id=state["agentId"], run_id=state["runId"])

    def test_standalone_guidance_requires_target_and_managed_verification(self):
        instruction = route_instruction("verification", "main")
        self.assertIn("explicit input first", instruction)
        self.assertIn("prior completed work in this current chat", instruction)
        self.assertIn("ask the Human", instruction)
        self.assertIn("--role verification --task-mode verification", instruction)
