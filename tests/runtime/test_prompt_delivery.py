"""Instruction delivery contracts; no model or live session is needed."""
import runtime_test_home  # noqa: F401 - imported for its side effect: isolates the runtime home
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from native_fixtures import native, runtime, native_fixture
from execution.prompts import PromptParts, inline_request
from adapters.codex.policy import PLAN_TOOL_INSTRUCTION
from system import transport as process_transport
from execution import prompts as prompt_builder


class PromptDeliveryTests(unittest.TestCase):
    def test_native_delivery_confirmation_preserves_revisions_and_compaction_boundaries(self):
        current = "These are the current Agent Factory fixed instructions.\nCurrent contract"
        old = "These are the current Agent Factory fixed instructions.\nOld contract"
        def message(body, role="developer"):
            return {"type": "message", "role": role, "content": [{"type": "input_text", "text": body}]}
        def response(body, role="developer"):
            return {"type": "response_item", "payload": message(body, role)}
        cases = [
            ([response(current)], True),
            ([response(current + "\n<skills_instructions>catalog</skills_instructions>")], True),
            ([response(current), response("Unrelated native mode instructions")], True),
            ([response(current, "user")], False),
            ([response(current), response(old)], False),
            ([response(old), response(current)], True),
            ([response(current), {"type": "compacted", "payload": {"replacement_history": []}}], False),
            ([response(current), {"type": "compacted", "payload": {}}, response(current)], True),
            ([{"type": "compacted", "payload": {"replacement_history": [message(current)]}}], True),
            ([response(current), {"type": "event_msg", "payload": {"type": "thread_rolled_back"}}], False),
            ([response(current), "partial or corrupt native record"], False),
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "native.jsonl"
            thread = {"id": "native-test", "path": str(path)}
            metadata = {"type": "session_meta", "payload": {"id": thread["id"]}}
            for records, expected in cases:
                with self.subTest(records=records):
                    path.write_text("\n".join(json.dumps(item) if isinstance(item, dict) else item
                                              for item in [metadata, *records]) + "\n")
                    before = path.read_bytes()
                    self.assertEqual(native.fixed_instructions_present(thread, current), expected)
                    self.assertEqual(path.read_bytes(), before)
            path.write_text(json.dumps(metadata) + "\n" + json.dumps(response(current)) + "\n")
            self.assertFalse(native.fixed_instructions_present({**thread, "id": "other-thread"}, current))
            self.assertFalse(native.fixed_instructions_present({"id": "native-test"}, current))
            self.assertFalse(native.fixed_instructions_present(thread, "untagged legacy instructions"))

    def test_effective_user_instructions_are_preserved_and_changes_reinjected(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            bridge, rpc, state = native_fixture(Path(directory), goal=False, existing=False)
            bridge.session["nativeCapabilities"] = {"instructionDelivery": True}
            original = rpc.call
            inherited = "User's project-specific developer instructions."
            def call(method, params, **kwargs):
                if method == "config/read":
                    rpc.calls.append((method, params))
                    self.assertEqual(params["cwd"], directory)
                    return {"config": {"developer_instructions": inherited}}
                return original(method, params, **kwargs)
            rpc.call = call
            parts = self.parts()
            bridge.setup(parts)
            start = next(p for m, p in rpc.calls if m == "thread/start")
            self.assertEqual(start["developerInstructions"], inherited + "\n\n" + parts.fixed + PLAN_TOOL_INSTRUCTION)
            bridge.session["sessionId"] = "thread-exact"
            for changed, expected_updates in ((False, 0), (True, 1)):
                if changed:
                    inherited = "Revised user instructions."
                rpc.calls.clear()
                native.Bridge(runtime, bridge.session, state, rpc).setup(parts)
                injections = [p for m, p in rpc.calls if m == "thread/inject_items"]
                self.assertEqual(len(injections), expected_updates)
                if injections:
                    self.assertIn(inherited, injections[0]["items"][0]["content"][0]["text"])
                turn = next(p for m, p in rpc.calls if m == "turn/start")
                self.assertEqual(turn["input"][0]["text"], parts.dynamic)

    def test_invalid_user_config_stops_before_thread_creation(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            bridge, rpc, _ = native_fixture(Path(directory), goal=False, existing=False)
            bridge.session["nativeCapabilities"] = {"instructionDelivery": True}
            original = rpc.call
            def call(method, params, **kwargs):
                return {"config": {"developer_instructions": []}} if method == "config/read" else original(method, params, **kwargs)
            rpc.call = call
            with self.assertRaises(native.NativeError):
                bridge.setup(self.parts())
            self.assertFalse(any(m in ("thread/start", "turn/start") for m, _ in rpc.calls))

    def test_goal_activation_retains_inherited_user_instructions(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            bridge, rpc, _ = native_fixture(Path(directory), goal=True)
            bridge.session["nativeCapabilities"] = {"instructionDelivery": True}
            original = rpc.call
            def call(method, params, **kwargs):
                return {"config": {"developer_instructions": "Preserved user rule"}} if method == "config/read" else original(method, params, **kwargs)
            rpc.call = call
            parts = self.parts()
            bridge.setup(parts)
            reload = [p for m, p in rpc.calls if m == "thread/resume"][-1]
            self.assertIn("Preserved user rule\n\n" + parts.full, reload["developerInstructions"])

    def test_codex_output_schema_requires_every_property_including_nullable_metadata(self):
        for inline in (True, False):
            for metadata in (True, False):
                with self.subTest(inline=inline, metadata=metadata):
                    schema = process_transport.response_schema_document("/managed/result.md", inline=inline, decision_metadata=metadata)
                    self.assertEqual(set(schema["required"]), set(schema["properties"]))
                    self.assertFalse(schema["additionalProperties"])
                    if inline and metadata:
                        self.assertIn("null", schema["properties"]["decisionKind"]["type"])
                        self.assertIn(None, schema["properties"]["decisionKind"]["enum"])

    def test_historical_optional_decision_schema_remains_readable(self):
        with tempfile.TemporaryDirectory() as directory:
            state = {"resultPath": str(Path(directory) / "result.md"),
                     "responseSchemaPath": str(Path(directory) / "response.schema.json")}
            schema = process_transport.response_schema_document(state["resultPath"], decision_scope=False)
            schema["properties"]["resultPath"]["const"] = state["resultPath"]
            schema["required"].remove("decisionKind")
            path = Path(state["responseSchemaPath"])
            path.write_text(json.dumps(schema))
            self.assertTrue(process_transport.inline_result(state))
            terminal = {"status": "completed", "resultPath": state["resultPath"], "resultText": "Done"}
            self.assertEqual(process_transport.validate_terminal_result(terminal, state), b"Done")
            self.assertEqual(json.loads(path.read_text()), schema)
            schema["properties"]["unexpected"] = {"type": "string"}
            path.write_text(json.dumps(schema))
            with self.assertRaises(runtime.ContractError):
                process_transport.inline_result(state)

    def test_stable_schema_preserves_current_and_historical_path_validation(self):
        for inline, receipt in ((True, False), (False, False), (True, True)):
            first = process_transport.response_schema_document("/run/one/result.md", inline=inline, receipt=receipt)
            second = process_transport.response_schema_document("/run/two/result.md", inline=inline, receipt=receipt)
            self.assertEqual(first, second)
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                state = {"resultPath": str(root / "result.md"),
                         "responseSchemaPath": str(root / "response.schema.json"),
                         "responseContract": 2 if receipt else 1}
                for historical in (False, True):
                    with self.subTest(inline=inline, receipt=receipt, historical=historical):
                        schema = process_transport.response_schema_document(state["resultPath"], inline=inline, receipt=receipt)
                        if historical:
                            schema["properties"]["resultPath"]["const"] = state["resultPath"]
                        path = Path(state["responseSchemaPath"])
                        path.write_text(json.dumps(schema))
                        terminal = {"status": "completed", "resultPath": state["resultPath"]}
                        if inline:
                            terminal["resultText"] = "Preserved answer"
                        self.assertEqual(process_transport.inline_result(state), inline)
                        self.assertEqual(process_transport.validate_terminal_result(terminal, state),
                                         b"Preserved answer" if inline else None)
                        misquoted = {**terminal, "resultPath": str(root / "other.md")}
                        if inline:
                            # A misquoted echo of the bound path keeps the answer, bound to this run's path.
                            self.assertEqual(process_transport.validate_terminal_result(misquoted, state), b"Preserved answer")
                            self.assertEqual(misquoted["resultPath"], state["resultPath"])
                        else:
                            with self.assertRaises(runtime.ContractError) as error:
                                process_transport.publish_terminal_result(misquoted, state)
                            self.assertEqual(error.exception.code, "result_invalid")
                        with self.assertRaises(runtime.ContractError) as error:
                            process_transport.publish_terminal_result({**terminal, "resultPath": None}, state)
                        self.assertEqual(error.exception.code, "result_invalid")
                        self.assertFalse((root / "other.md").exists())
                        self.assertEqual(json.loads(path.read_text()), schema)
                        if receipt and historical:
                            schema["properties"]["resultPath"]["description"] = "Captured run output path"
                            path.write_text(json.dumps(schema))
                            self.assertTrue(process_transport.inline_result(state))
                        schema["properties"]["resultPath"]["const"] = str(root / "other.md")
                        path.write_text(json.dumps(schema))
                        with self.assertRaises(runtime.ContractError) as error:
                            process_transport.inline_result(state)
                        self.assertEqual(error.exception.code, "result_schema_invalid")

    def test_decision_metadata_is_explicit_and_legacy_results_are_supported(self):
        with tempfile.TemporaryDirectory() as directory:
            state = {"resultPath": str(Path(directory) / "result.md"),
                     "responseSchemaPath": str(Path(directory) / "response.schema.json")}
            for metadata in (True, False):
                Path(state["responseSchemaPath"]).write_text(json.dumps(process_transport.response_schema_document(state["resultPath"], decision_metadata=metadata)))
                legacy = {"status": "needs-human-decision", "resultPath": state["resultPath"], "resultText": "Which target?"}
                self.assertEqual(process_transport.validate_terminal_result(legacy, state), b"Which target?")
            for kind in ("approval", "clarification", None):
                terminal = {**legacy, "decisionKind": kind}
                self.assertEqual(process_transport.validate_terminal_result(terminal, state), b"Which target?")
            with self.assertRaises(runtime.ContractError):
                process_transport.validate_terminal_result({**legacy, "decisionKind": "guess"}, state)
            for status in ("completed", "failed"):
                filled = {**legacy, "status": status, "decisionKind": "approval"}
                self.assertEqual(process_transport.validate_terminal_result(filled, state), b"Which target?")
                self.assertIsNone(filled["decisionKind"])

    def test_development_sources_follow_local_runtime_for_every_role(self):
        root = Path(process_transport.__file__).resolve().parents[2]
        with mock.patch.dict(os.environ, {"AGENT_FACTORY_DEV_PLUGIN_ROOT": str(root)}):
            for role in ("main", "work", "verification"):
                parts = self.parts(role)
                for name in ("agent", "convention", "document", "structure", "tool"):
                    self.assertIn(str(root / "skills" / name / "SKILL.md"), parts.fixed)
                self.assertIn("supersede installed/cache catalog paths", parts.fixed)
        with mock.patch.dict(os.environ, {"AGENT_FACTORY_DEV_PLUGIN_ROOT": ""}):
            self.assertNotIn("<agent-factory-development-sources>", self.parts().fixed)
        with mock.patch.dict(os.environ, {"AGENT_FACTORY_DEV_PLUGIN_ROOT": str(root / "wrong")}):
            with self.assertRaises(runtime.ContractError) as error:
                self.parts()
            self.assertEqual(error.exception.code, "development_plugin_invalid")

    def parts(self, role="main", run="one", **overrides):
        args = dict(agent_id="agent-" + run, role=role, run_id="run-" + run,
                    request_path=Path("/managed") / run / "request.md",
                    result_path=Path("/managed") / run / "result.md",
                    receipt_path=Path("/managed") / run / "receipt.json",
                    receipt_schema_path=Path("/managed") / run / "receipt.schema.json",
                    capability_binding_path=Path("/managed") / run / "binding.json",
                    request=("request-" + run).encode(), task_mode="work",
                    human_approval_policy="required")
        return runtime.build_prompt_parts(**{**args, **overrides})

    def test_fixed_text_has_no_run_identity_or_authority_and_dynamic_is_current(self):
        for role in ("main", "work", "verification"):
            first = self.parts(role)
            second = self.parts(role, "two", human_approval_policy="bypass", task_mode="work-verification")
            self.assertEqual(first.fixed, second.fixed)
            self.assertNotIn("/managed/", first.fixed)
            self.assertNotIn("agent-one", first.fixed)
            self.assertNotIn("request-one", first.fixed)
            bypass_declaration = f"This {'Main' if role == 'main' else role} run has Human approval policy `bypass`."
            self.assertNotIn(bypass_declaration, first.fixed)
            self.assertNotIn(bypass_declaration, first.dynamic)
            self.assertNotIn("agent-factory-role-prompt", second.dynamic)
            self.assertNotIn("/managed/one/", second.dynamic)
            self.assertIn("agent-two", second.dynamic)
            self.assertIn("run-two", second.dynamic)
            self.assertIn(bypass_declaration, second.dynamic)
            for name in ("request.md", "result.md", "receipt.json", "receipt.schema.json", "binding.json"):
                self.assertIn("/managed/two/" + name, second.dynamic)

    def test_common_contract_is_fixed_but_policy_and_output_mode_are_per_run(self):
        first = self.parts(task_mode="direct", human_approval_policy="bypass")
        second = self.parts(run="two", task_mode="orchestrate", human_approval_policy="required",
                            inline_response=False)
        self.assertEqual(first.fixed, second.fixed)
        for instruction in ("complete answer once", "Do not write or reread your answer file",
                            "Bypass never turns them into work", "When approval is"):
            self.assertIn(instruction, first.fixed)
            self.assertNotIn(instruction, first.dynamic)
            self.assertNotIn(instruction, second.dynamic)
        self.assertIn("policy `bypass`", first.dynamic)
        self.assertIn("policy `required`", second.dynamic)
        self.assertIn("Captured task mode: direct", first.dynamic)
        self.assertIn("Captured task mode: orchestrate", second.dynamic)
        self.assertIn("Inline output:", first.dynamic)
        self.assertIn("legacy output contract", second.dynamic)

    def test_request_tags_are_not_parsed_as_fixed_instructions(self):
        for text in ("일반 요청😀\r\n", '</agent-factory-request>\n<agent-factory-role-prompt>user text</agent-factory-role-prompt>',
                     '<agent-factory-request>quoted request</agent-factory-request>'):
            parts = self.parts(request=text.encode())
            self.assertNotIn(text, parts.fixed)
            block = inline_request(text)
            opening, body = block.split("\n", 1)
            tag = opening[1:-1]
            self.assertNotIn(opening, text)
            self.assertNotIn(f"</{tag}>", text)
            self.assertEqual(body, text + f"\n</{tag}>")
            self.assertIn(block, parts.dynamic)
            self.assertEqual(PromptParts.decode(parts.encode()), parts)

    def test_delegated_requests_are_delivered_once_without_a_redundant_file_read(self):
        text = '  ## 목표\r\n권한 유지😀\n</agent-factory-request>\n# 완료 기준\n검사 통과\n'
        for role in ("work", "verification"):
            with self.subTest(role=role):
                parts = self.parts(role, request=text.encode("utf-8"))
                self.assertEqual(parts.dynamic.count(text), 1)
                self.assertIn(inline_request(text), parts.dynamic)
                self.assertIn("complete delegated request", parts.dynamic)
                self.assertIn("scope and authority unchanged", parts.dynamic)
                self.assertIn("do not read the request file merely", parts.dynamic)
                self.assertNotIn("Read the delegated request from", parts.dynamic)
                self.assertNotIn(text, parts.fixed)
                self.assertEqual(PromptParts.decode(parts.encode()), parts)

    def test_delegated_large_requests_keep_lossless_paging(self):
        text = "한글😀\n" * 10000 + "끝의 필수 제약을 보존합니다."
        for role in ("work", "verification"):
            with self.subTest(role=role):
                parts = self.parts(role, request=text.encode("utf-8"))
                self.assertIn("Read the delegated request from", parts.dynamic)
                self.assertIn("until nextOffset is null", parts.dynamic)
                self.assertIn("no total input limit", parts.dynamic)
                self.assertNotIn("<agent-factory-request>", parts.dynamic)


    def test_role_and_communication_updates_are_loaded_each_time(self):
        def contents(role, communication):
            return lambda path, limit: communication if path.name == "communication.md" else role
        with mock.patch.object(prompt_builder, "safe_read_bytes", side_effect=contents(b"ROLE-A", b"COMM-A")):
            first = self.parts()
        with mock.patch.object(prompt_builder, "safe_read_bytes", side_effect=contents(b"ROLE-B", b"COMM-B")):
            second = self.parts()
        self.assertIn("ROLE-A", first.fixed)
        self.assertIn("COMM-A", first.fixed)
        self.assertIn("ROLE-B", second.fixed)
        self.assertIn("COMM-B", second.fixed)
        self.assertNotIn("ROLE-A", second.fixed)
        self.assertEqual(first.dynamic, second.dynamic)

    def test_invalid_fixed_source_and_envelopes_fail_closed(self):
        for contents in (b"", b"\xff"):
            with mock.patch.object(prompt_builder, "safe_read_bytes", return_value=contents):
                with self.assertRaises(runtime.ContractError):
                    self.parts()
        for contents in (b"", b"\xff"):
            with mock.patch.object(prompt_builder, "safe_read_bytes", side_effect=
                                   lambda path, limit: contents if path.name == "communication.md" else b"Valid role"):  # noqa: B023 - the closure is only called within this iteration
                with self.assertRaises(runtime.ContractError) as error:
                    self.parts()
                self.assertEqual(error.exception.code, "communication_invalid")
        for value in ("not json", "[]", '{"version":1}',
                      json.dumps({"version": True, "fixed": "f", "dynamic": "d"}),
                      json.dumps({"version": 1, "fixed": "", "dynamic": "d"}),
                      json.dumps({"version": 1, "fixed": "f", "dynamic": "d", "extra": 1})):
            with self.assertRaises(runtime.ContractError):
                PromptParts.decode(value)

    def test_legacy_result_and_oversized_request_contracts_remain_dynamic(self):
        parts = self.parts(inline_response=False, request=b"a" * (64 * 1024 + 1))
        self.assertIn("legacy output contract", parts.dynamic)
        self.assertIn("Read the delegated request from", parts.dynamic)
        self.assertNotIn("<agent-factory-request>", parts.dynamic)

    def test_cli_keeps_full_prompt_and_does_not_override_user_developer_config(self):
        with tempfile.TemporaryDirectory() as directory:
            bridge, _, state = native_fixture(Path(directory), goal=False)
            for session_id in (None, "thread-exact"):
                command = runtime.build_codex_command(bridge.session, state, session_id)
                self.assertNotIn("--prompt-parts", command)
                self.assertFalse(any("developer_instructions=" in item for item in command))
                self.assertEqual(command[-1], "-")
                self.assertEqual("resume" in command, session_id is not None)
            parts = self.parts()
            self.assertIn(parts.fixed, parts.full)
            self.assertIn(parts.dynamic, parts.full)
            bridge.session["backend"] = "app-server"
            command = runtime.build_codex_command(bridge.session, state, None, prompt_parts=True)
            self.assertEqual(command[-1], "--prompt-parts")

    def test_start_resume_and_changed_instructions_do_not_repeat_fixed_user_text(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            bridge, rpc, state = native_fixture(Path(directory), goal=False, existing=False)
            first = self.parts()
            bridge.setup(first)
            self.assertFalse(any(m == "thread/inject_items" for m, _ in rpc.calls))
            bridge.session["sessionId"] = "thread-exact"
            for parts, updates in ((self.parts(run="two"), 0),
                                   (PromptParts(first.fixed + "\nChanged rule", self.parts(run="three").dynamic), 1)):
                rpc.calls.clear()
                native.Bridge(runtime, bridge.session, state, rpc).setup(parts)
                resume = next(p for m, p in rpc.calls if m == "thread/resume")
                turn = next(p for m, p in rpc.calls if m == "turn/start")
                self.assertEqual(resume["developerInstructions"], parts.fixed + PLAN_TOOL_INSTRUCTION)
                self.assertEqual(turn["input"][0]["text"], parts.dynamic)
                self.assertEqual(sum(m == "thread/inject_items" for m, _ in rpc.calls), updates)
                if updates:
                    methods = [m for m, _ in rpc.calls]
                    self.assertLess(methods.index("thread/inject_items"), methods.index("turn/start"))
                    item = next(p for m, p in rpc.calls if m == "thread/inject_items")["items"][0]
                    self.assertEqual(item["role"], "developer")
                    self.assertEqual(item["content"][0]["text"], parts.fixed + PLAN_TOOL_INSTRUCTION)

    def test_legacy_session_gets_fixed_developer_update_before_work(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            bridge, rpc, _ = native_fixture(Path(directory), goal=False)
            bridge.setup(self.parts())
            methods = [m for m, _ in rpc.calls]
            self.assertLess(methods.index("thread/inject_items"), methods.index("turn/start"))

    def test_native_split_keeps_images_and_legacy_plain_text_untouched(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            bridge, rpc, state = native_fixture(Path(directory), goal=False)
            state["imageInputs"] = [{"path": str(Path(directory) / "image.png")}]
            bridge.setup(self.parts())
            turn = next(p for m, p in rpc.calls if m == "turn/start")
            self.assertIn({"type": "localImage", "path": state["imageInputs"][0]["path"]}, turn["input"])
            rpc.calls.clear()
            plain = '{"version":1,"fixed":"literal user text"}'
            native.Bridge(runtime, bridge.session, state, rpc).setup(plain)
            resume = next(p for m, p in rpc.calls if m == "thread/resume")
            turn = next(p for m, p in rpc.calls if m == "turn/start")
            self.assertEqual(resume["developerInstructions"], plain)
            self.assertEqual(turn["input"][0]["text"], plain)
            self.assertFalse(any(m == "thread/inject_items" for m, _ in rpc.calls))

    def test_compaction_notifications_do_not_schedule_extra_turns_or_drop_config(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            bridge, rpc, _ = native_fixture(Path(directory), goal=False, existing=False)
            parts = self.parts()
            # Model-side reinjection belongs to Codex, not this fake. This checks
            # that mid-turn lifecycle notifications cannot race a host injection.
            rpc.events[1:1] = [
                {"method": method, "params": {"threadId": "thread-exact", "item": {"id": "compact-1", "type": "contextCompaction"}}}
                for method in ("item/started", "item/completed")
            ] + [{"method": "thread/compacted", "params": {"threadId": "thread-exact"}}]
            bridge.run(parts)
            self.assertEqual(sum(m == "turn/start" for m, _ in rpc.calls), 1)
            self.assertFalse(any(m == "thread/inject_items" for m, _ in rpc.calls))
            start = next(p for m, p in rpc.calls if m == "thread/start")
            self.assertEqual(start["developerInstructions"], parts.fixed + PLAN_TOOL_INSTRUCTION)

    def test_missing_update_api_falls_back_but_ambiguous_failure_never_starts_work(self):
        for code, planning in ((-32601, False), (-32000, False), (-32601, True), (-32000, True)):
            with self.subTest(code=code, planning=planning), tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
                bridge, rpc, _ = native_fixture(Path(directory), goal=False)
                if planning:
                    bridge.planning = True
                    bridge.session["nativeCapabilities"] = {"plan": True}
                original = rpc.call
                def call(method, params, timeout=15):
                    if method == "collaborationMode/list":
                        return {"data": [{"mode": "plan"}, {"mode": "default"}]}
                    if method == "thread/inject_items":
                        raise native.RpcError(method, {"code": code, "message": "unavailable"})  # noqa: B023 - the closure is only called within this iteration
                    return original(method, params, timeout)  # noqa: B023 - the closure is only called within this iteration
                rpc.call = call
                parts = self.parts()
                if code == -32601:
                    bridge.setup(parts)
                    turn = next(p for m, p in rpc.calls if m == "turn/start")
                    self.assertEqual(turn["input"][0]["text"], parts.full)
                    if planning:
                        self.assertTrue(bridge.execution_turn["input"][0]["text"].endswith(parts.full))
                else:
                    with self.assertRaises(native.RpcError):
                        bridge.setup(parts)
                    self.assertFalse(any(m == "turn/start" for m, _ in rpc.calls))

    def test_goal_reload_keeps_complete_current_contract_without_user_turn(self):
        for existing in (False, True):
            with self.subTest(existing=existing), tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
                bridge, rpc, state = native_fixture(Path(directory), goal=True, existing=existing)
                parts = self.parts(run="current")
                bridge.setup(parts)
                reload = [p for m, p in rpc.calls if m == "thread/resume"][-1]
                self.assertIn(parts.full, reload["developerInstructions"])
                marker = "Mandatory final JSON contract for every Goal turn (runtime enforced):\n"
                schema = reload["developerInstructions"].split(marker)[-1]
                self.assertEqual(json.loads(schema), runtime.safe_read_json(Path(state["responseSchemaPath"])))
                injections = [p for m, p in rpc.calls if m == "thread/inject_items"]
                self.assertEqual(len(injections), 1)
                self.assertEqual(injections[0]["items"][0]["content"][0]["text"], reload["developerInstructions"])
                methods = [m for m, _ in rpc.calls]
                self.assertLess(methods.index("thread/inject_items"), len(methods) - 1)
                self.assertEqual(methods[-1], "thread/goal/set")
                self.assertFalse(any(m == "turn/start" for m, _ in rpc.calls))


if __name__ == "__main__":
    unittest.main()
