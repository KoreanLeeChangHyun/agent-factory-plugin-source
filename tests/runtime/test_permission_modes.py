"""Claude Code permission modes, approval cards and plan review for Claude, Codex and Antigravity (design-main-chat 26)."""
import runtime_test_home  # noqa: F401 - imported for its side effect: isolates the runtime home
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest import mock

from native_fixtures import runtime
from adapters import antigravity, claude
from adapters.antigravity import policy as agy_policy
from adapters.claude import control as claude_control
from adapters.codex import control as codex_control
from execution.providers import permissions
from execution.prompts import PromptParts
from screen import events as screen_events
from storage.errors import ContractError

FULL = {"schemaVersion": 1, "sandboxPolicy": {"type": "danger-full-access"}, "approvalPolicy": "never"}


def prepared_run(root, agent, mode, role="main", provider="claude"):
    state = runtime.create_run(project_root=Path(root), agent_id=agent, actor="main", request=b"test",
                               session={"role": role, "maxAttempts": 1, "provider": provider},
                               execution_options={"permissionMode": mode})
    session = {"claude": "/local/claude", "agy": "/local/agy", "executionPolicy": FULL, "projectRoot": root,
               "agentId": agent}
    runtime.atomic_write_json(runtime.session_file(Path(root), agent),
                              {"agentId": agent, "role": role, "conversationId": state.get("conversationId")})
    return state, session


def answer_later(state, decision, message=None, *, delay=0.05):
    """Play the Human: answer the first open request of the run from another thread."""
    directory = Path(state["statePath"]).parent

    def respond():
        for _ in range(200):
            pending = permissions.pending(directory)
            if pending:
                permissions.respond(Path(state["projectRoot"]) if "projectRoot" in state else directory, state["agentId"],
                                    state["runId"], pending[0]["id"], decision, message, directory, True)
                return
            time.sleep(delay)
    thread = threading.Thread(target=respond)
    thread.start()
    return thread


class Collector(list):
    def __call__(self, event):
        self.append(event)


class PermissionModeTests(unittest.TestCase):
    def test_modes_cycle_and_legacy_values_follow_claude_code(self):
        self.assertEqual(permissions.CYCLE, ("default", "acceptEdits", "plan", "bypassPermissions", "auto"))
        self.assertEqual({value: permissions.normalize_mode(value) for value in permissions.LEGACY},
                         {"cli-default": "default", "read-only": "default", "workspace-write": "acceptEdits",
                          "danger-full-access": "bypassPermissions", "bypass": "bypassPermissions"})
        self.assertIsNone(permissions.normalize_mode("nonsense"))

    def test_capabilities_disable_what_antigravity_print_cannot_do_with_a_reason(self):
        for provider in ("claude", "codex"):
            value = permissions.capability(provider)
            self.assertEqual(value["modes"], list(permissions.MODES))
            self.assertTrue(value["prompts"] and value["alwaysAllow"] and value["planReview"])
        agy = permissions.capability("antigravity")
        self.assertNotIn("default", agy["modes"])
        self.assertFalse(agy["prompts"])
        self.assertFalse(agy["alwaysAllow"])
        self.assertTrue(agy["planReview"])
        self.assertTrue(agy["reasons"]["default"] and agy["reasons"]["alwaysAllow"])

    def test_request_waits_for_the_human_and_records_the_decision(self):
        with tempfile.TemporaryDirectory() as root:
            state, session = prepared_run(root, "single-ask", "default")
            events = Collector()
            broker = permissions.Broker(state, session, "claude", events)
            thread = answer_later(state, "deny", "use the other file")
            decision = broker.request({"tool": "Write", "category": "edit", "path": "/x", "title": "x"})
            thread.join()
            self.assertEqual(decision, {"decision": "deny", "source": "user", "message": "use the other file"})
            self.assertEqual([event["type"] for event in events], ["permission.requested", "permission.resolved"])
            request = events[0]["request"]
            self.assertEqual(request["choices"], ["allow", "deny", "always"])
            self.assertEqual((request["agentId"], request["runId"]), (state["agentId"], state["runId"]))
            directory = Path(state["statePath"]).parent
            self.assertEqual(permissions.pending(directory), [])
            with self.assertRaises(ContractError) as closed:
                permissions.respond(Path(root), state["agentId"], state["runId"], request["id"], "allow", None, directory, True)
            self.assertEqual(closed.exception.code, "permission_request_closed")

    def test_respond_refuses_a_decision_the_request_does_not_offer(self):
        with tempfile.TemporaryDirectory() as root:
            state, session = prepared_run(root, "single-agy", "acceptEdits", provider="antigravity")
            broker = permissions.Broker(state, session, "antigravity", Collector())
            directory = Path(state["statePath"]).parent
            result = {}
            thread = threading.Thread(target=lambda: result.update(broker.request({"tool": "plan", "category": "plan", "plan": "1. x"})))
            thread.start()
            for _ in range(100):
                if permissions.pending(directory):
                    break
                time.sleep(0.02)
            request = permissions.pending(directory)[0]
            self.assertIn("default", request["disabled"], "Antigravity cannot approve edits one by one")
            for decision, code in (("default", "permission_decision_invalid"), ("allow", "permission_decision_invalid")):
                with self.assertRaises(ContractError) as refused:
                    permissions.respond(Path(root), state["agentId"], state["runId"], request["id"], decision, None, directory, True)
                self.assertEqual(refused.exception.code, code)
            with self.assertRaises(ContractError) as ended:
                permissions.respond(Path(root), state["agentId"], state["runId"], request["id"], "acceptEdits", None, directory, False)
            self.assertEqual(ended.exception.code, "permission_request_closed")
            permissions.respond(Path(root), state["agentId"], state["runId"], request["id"], "acceptEdits", None, directory, True)
            thread.join()
            self.assertEqual(result["decision"], "acceptEdits")

    def test_always_allow_rules_last_for_the_conversation_and_answer_without_asking(self):
        with tempfile.TemporaryDirectory() as root:
            state, session = prepared_run(root, "single-rules", "default", provider="codex")
            events = Collector()
            broker = permissions.Broker(state, session, "codex", events)
            broker.remember([{"provider": "codex", "category": "command", "tool": "commandExecution", "command": "npm test"}])
            self.assertEqual(broker.request({"tool": "commandExecution", "category": "command", "command": "npm test"}),
                             {"decision": "allow", "source": "rule"})
            self.assertEqual(events[-1]["source"], "rule")
            self.assertFalse(broker.matches({"tool": "commandExecution", "category": "command", "command": "rm -rf x"}))
            other = permissions.Broker({**state, "conversationId": "another"}, session, "codex", events)
            self.assertEqual(other.rules(), [], "a cleared conversation starts without the earlier rules")

    def test_mode_change_is_saved_on_the_session_and_announced(self):
        with tempfile.TemporaryDirectory() as root:
            state, session = prepared_run(root, "single-mode", "plan")
            events = Collector()
            broker = permissions.Broker(state, session, "claude", events)
            broker.set_mode("acceptEdits")
            stored = runtime.safe_read_json(runtime.session_file(Path(root), state["agentId"]))
            self.assertEqual(stored["permissionMode"], "acceptEdits")
            self.assertEqual(events, [{"type": "permission.mode", "mode": "acceptEdits"}])

    def test_cancelled_run_stops_waiting(self):
        with tempfile.TemporaryDirectory() as root:
            state, session = prepared_run(root, "single-cancel", "default")
            broker = permissions.Broker(state, session, "claude", Collector())
            path = Path(state["statePath"])
            runtime.update_json(path, path.parent / ".state.lock", lambda value: value.update({"cancelRequested": True}))
            with mock.patch.object(permissions, "POLL_SECONDS", 0.001), self.assertRaises(ContractError) as cancelled:
                broker.request({"tool": "Bash", "category": "command", "command": "ls"})
            self.assertEqual(cancelled.exception.code, "cancelled")

    def test_screen_events_carry_cards(self):
        request = {"id": "perm-1", "kind": "tool"}
        self.assertEqual(screen_events.normalize({"type": "permission.requested", "request": request}),
                         [{"type": "permissionRequest", "request": request}])
        self.assertEqual(screen_events.normalize({"type": "permission.resolved", "id": "perm-1", "decision": "allow", "source": "user"}),
                         [{"type": "permissionResolved", "id": "perm-1", "decision": "allow", "source": "user"}])
        self.assertEqual(screen_events.normalize({"type": "permission.mode", "mode": "plan"}), [{"type": "permissionMode", "mode": "plan"}])


class ClaudePermissionTests(unittest.TestCase):
    def test_interactive_launch_uses_the_stdio_permission_prompt(self):
        with tempfile.TemporaryDirectory() as root:
            for mode in ("default", "acceptEdits", "plan", "auto", "bypassPermissions"):
                state, session = prepared_run(root, f"claude-{mode.lower()}", mode)
                command, _ = claude.cli_command(session, state, PromptParts("fixed", "request"))
                with self.subTest(mode=mode):
                    self.assertEqual(command[command.index("--permission-mode") + 1], mode)
                    self.assertEqual(command[command.index("--permission-prompt-tool") + 1], "stdio")
                    self.assertNotIn("--permission-prompts", command)
                    # AskUserQuestion now reaches the chat's question card (design-main-chat 29.1).
                    self.assertEqual(command[command.index("--disallowedTools") + 1], "EnterPlanMode")
                    allowed = command[command.index("--allowedTools") + 1]
                    self.assertIn("mcp__agent-factory", allowed)
                    self.assertTrue({"TaskCreate", "TaskUpdate", "TaskList", "TaskGet"} <= set(allowed.split(",")))
            work, session = prepared_run(root, "claude-helper", "default", role="work")
            command, _ = claude.cli_command(session, work, PromptParts("fixed", "request"))
            self.assertEqual(command.count("--disallowedTools"), 1)
            self.assertEqual(command[command.index("--disallowedTools") + 1], "Workflow,EnterPlanMode")

    def test_remembered_rules_are_passed_again(self):
        with tempfile.TemporaryDirectory() as root:
            state, session = prepared_run(root, "claude-remember", "default")
            permissions.Broker(state, session, "claude", Collector()).remember(
                [{"provider": "claude", "category": "command", "tool": "Bash", "command": "npm test", "claudeRule": "Bash(npm test)"}])
            command, _ = claude.cli_command(session, state, PromptParts("fixed", "request"))
            self.assertIn("Bash(npm test)", command[command.index("--allowedTools") + 1].split(","))

    def test_delegation_and_former_runs_keep_non_interactive_permissions(self):
        with tempfile.TemporaryDirectory() as root:
            state = runtime.create_run(project_root=Path(root), agent_id="claude-former", actor="main", request=b"test",
                                       session={"role": "main", "maxAttempts": 1})
            session = {"claude": "/local/claude", "executionPolicy": FULL, "projectRoot": root}
            command, _ = claude.cli_command(session, state, PromptParts("fixed", "request"))
            self.assertNotIn("--permission-prompt-tool", command)
            self.assertEqual(command[command.index("--permission-prompts") + 1], "none")
            self.assertIsNone(claude_control.mode_for({"executionOptions": {"permissionMode": "default", "taskMode": "orchestrate"}}, None))

    def exchange(self, state, session, request, decision, message=None):
        events = Collector()
        approvals = claude_control.Approvals(permissions.Broker(state, session, "claude", events))
        stdin = io.StringIO()
        thread = answer_later(state, decision, message)
        handled = approvals.handle({"type": "control_request", "request_id": "r1", "request": request}, stdin)
        thread.join()
        self.assertTrue(handled)
        return json.loads(stdin.getvalue())["response"], events

    def test_tool_requests_are_answered_with_claude_shapes(self):
        with tempfile.TemporaryDirectory() as root:
            state, session = prepared_run(root, "claude-answers", "default")
            bash = {"subtype": "can_use_tool", "tool_name": "Bash", "input": {"command": "touch c.txt"},
                    "permission_suggestions": [{"type": "addRules", "rules": [{"toolName": "Bash", "ruleContent": "touch c.txt"}],
                                                "behavior": "allow", "destination": "localSettings"}], "tool_use_id": "t1"}
            response, events = self.exchange(state, session, bash, "allow")
            self.assertEqual(response, {"subtype": "success", "request_id": "r1",
                                        "response": {"behavior": "allow", "updatedInput": {"command": "touch c.txt"}}})
            self.assertEqual(events[0]["request"]["command"], "touch c.txt")
            self.assertEqual(events[0]["request"]["category"], "command")
            response, _ = self.exchange(state, session, bash, "deny")
            self.assertEqual(response["response"], {"behavior": "deny", "message": permissions.DENIED})
            response, _ = self.exchange(state, session, bash, "always")
            self.assertEqual(response["response"]["updatedPermissions"][0]["destination"], "session",
                             "always allow lasts for this session, not the project settings")
            rules = permissions.Broker(state, session, "claude", Collector()).rules()
            self.assertEqual(rules[0]["claudeRule"], "Bash(touch c.txt)")

    def test_exit_plan_mode_becomes_the_plan_card(self):
        with tempfile.TemporaryDirectory() as root:
            state, session = prepared_run(root, "claude-plan", "plan")
            plan = {"subtype": "can_use_tool", "tool_name": "ExitPlanMode", "input": {"plan": "1. Add README"}, "tool_use_id": "t2"}
            response, events = self.exchange(state, session, plan, "acceptEdits")
            self.assertEqual(events[0]["request"]["kind"], "plan")
            self.assertEqual(events[0]["request"]["plan"], "1. Add README")
            self.assertEqual(events[0]["request"]["choices"], ["acceptEdits", "default", "keepPlanning"])
            self.assertEqual(response["response"]["updatedPermissions"],
                             [{"type": "setMode", "mode": "acceptEdits", "destination": "session"}])
            self.assertIn({"type": "permission.mode", "mode": "acceptEdits"}, events)
            state, session = prepared_run(root, "claude-plan-more", "plan")
            response, _ = self.exchange(state, session, plan, "keepPlanning", "split step 1")
            self.assertEqual(response["response"]["behavior"], "deny")
            self.assertIn("split step 1", response["response"]["message"])

    def test_status_events_follow_the_session_mode(self):
        with tempfile.TemporaryDirectory() as root:
            state, session = prepared_run(root, "claude-status", "default")
            events = Collector()
            approvals = claude_control.Approvals(permissions.Broker(state, session, "claude", events))
            self.assertFalse(approvals.handle({"type": "system", "subtype": "status", "permissionMode": "acceptEdits"}, io.StringIO()))
            self.assertEqual(events, [{"type": "permission.mode", "mode": "acceptEdits"}])


class ClaudeGuidanceTests(unittest.TestCase):
    def test_plan_mode_asks_for_exit_plan_mode_instead_of_a_required_decision(self):
        self.assertIn("ExitPlanMode", claude_control.guidance("plan"))
        self.assertIn("Never end the run as needs-human-decision", claude_control.guidance("plan"))
        self.assertIn("do not retry it", claude_control.guidance("default"))
        self.assertEqual(claude_control.guidance(None), "")


class CodexPermissionTests(unittest.TestCase):
    def test_modes_keep_the_captured_sandbox_and_set_approvals(self):
        workspace = {"schemaVersion": 1, "sandboxPolicy": {"type": "workspace-write", "writable_roots": ["/w"]},
                     "approvalPolicy": "never"}
        self.assertEqual(codex_control.mode_policy("default", FULL, "/w")[:2], ("danger-full-access", "untrusted"))
        self.assertEqual(codex_control.mode_policy("acceptEdits", FULL, "/w")[:2], ("danger-full-access", "untrusted"))
        self.assertEqual(codex_control.mode_policy("plan", FULL, "/w")[:2], ("danger-full-access", "untrusted"))
        self.assertEqual(codex_control.mode_policy("bypassPermissions", FULL, "/w")[:2], ("danger-full-access", "never"))
        self.assertEqual(codex_control.mode_policy("bypassPermissions", workspace, "/w")[0], "workspace-write",
                         "a mode never grants more than the captured policy")
        with tempfile.TemporaryDirectory() as directory:
            config, params = codex_control.apply_mode("default", workspace, {"sandbox_mode": "danger-full-access",
                                                                             "default_permissions": ":danger-full-access"},
                                                      {"sandbox": "danger-full-access", "approvalPolicy": "never"}, directory, "/w")
            self.assertEqual((params["sandbox"], params["approvalPolicy"]), ("workspace-write", "untrusted"))
            self.assertEqual(config["sandbox_workspace_write.writable_roots"], sorted(["/w", directory]))
            self.assertNotIn("default_permissions", config)
            self.assertNotIn("approval_policy", config, "codex refuses untrusted in configuration")
            _, params = codex_control.apply_mode("default", FULL, {}, {"developerInstructions": "base"}, directory, "/w")
            self.assertIn("do not stop to ask for approval", params["developerInstructions"])
            _, params = codex_control.apply_mode("bypassPermissions", FULL, {}, {"developerInstructions": "base"}, directory, "/w")
            self.assertEqual(params["developerInstructions"], "base" + permissions.question_guidance("request_user_input"))
            config, params = codex_control.apply_mode("auto", FULL, {}, {}, directory, "/w")
            self.assertEqual((params["sandbox"], params["approvalPolicy"], params["approvalsReviewer"]),
                             ("danger-full-access", "on-request", "auto_review"))

    def test_accept_edits_answers_file_changes_and_asks_commands(self):
        with tempfile.TemporaryDirectory() as root:
            state, session = prepared_run(root, "codex-accept-edits", "acceptEdits", provider="codex")
            events = Collector()
            approvals = codex_control.Approvals(mock.Mock(), permissions.Broker(state, session, "codex", events))
            self.assertEqual(approvals.answer("item/fileChange/requestApproval", {"itemId": "item-9"}), {"decision": "accept"})
            self.assertEqual(approvals.answer("applyPatchApproval", {"callId": "c"}), {"decision": "approved"})
            self.assertEqual([event["source"] for event in events], ["rule", "rule"])
            thread = answer_later(state, "deny")
            self.assertEqual(approvals.answer("item/commandExecution/requestApproval", {"command": "rm -rf build"}), {"decision": "decline"})
            thread.join()

    def test_approval_requests_map_to_codex_decisions(self):
        with tempfile.TemporaryDirectory() as root:
            state, session = prepared_run(root, "codex-answers", "default", provider="codex")
            events = Collector()
            approvals = codex_control.Approvals(mock.Mock(), permissions.Broker(state, session, "codex", events))
            approvals.observe({"type": "fileChange", "id": "item-1", "changes": [{"path": "/w/d.txt", "diff": "d\n"}]})
            for method, params, decision, expected in (
                    ("item/fileChange/requestApproval", {"itemId": "item-1"}, "allow", {"decision": "accept"}),
                    ("item/commandExecution/requestApproval", {"command": "touch e.txt"}, "deny", {"decision": "decline"}),
                    ("item/commandExecution/requestApproval", {"command": "npm test"}, "always", {"decision": "acceptForSession"}),
                    ("execCommandApproval", {"command": ["ls"]}, "allow", {"decision": "approved"})):
                with self.subTest(method=method, decision=decision):
                    thread = answer_later(state, decision)
                    self.assertEqual(approvals.answer(method, params), expected)
                    thread.join()
            self.assertEqual(events[0]["request"]["path"], "/w/d.txt")
            self.assertEqual(events[0]["request"]["diff"], "d\n")
            self.assertIsNone(approvals.answer("item/tool/requestUserInput", {}))
            self.assertTrue(approvals.broker.matches({"category": "command", "tool": "commandExecution", "command": "npm test"}))

    def test_plan_card_shows_the_plan_without_the_proposed_plan_tag(self):
        from adapters.codex import control
        self.assertEqual(control.plan_text("<proposed_plan>\n# Add x\n\n- step\n</proposed_plan>"), "# Add x\n\n- step")
        self.assertEqual(control.plan_text("  1. plain plan\n"), "1. plain plan")

    def test_plan_turn_uses_plan_collaboration_or_an_asking_turn(self):
        bridge = mock.Mock(session={"nativeCapabilities": {"plan": True}, "reasoningEffort": "high"})
        approvals = codex_control.Approvals(bridge, mock.Mock())
        turn = approvals.plan_turn({"threadId": "t", "outputSchema": {}}, [{"type": "text", "text": "do"}], "gpt-6-luna")
        self.assertEqual(turn["collaborationMode"]["mode"], "plan")
        self.assertEqual(turn["outputSchema"], codex_control.PLAN_SCHEMA)
        bridge.session = {"nativeCapabilities": {"plan": False}}
        turn = approvals.plan_turn({"threadId": "t"}, [], "gpt-6-luna", "shorter")
        self.assertNotIn("sandboxPolicy", turn)
        self.assertEqual(turn["approvalPolicy"], "untrusted")
        self.assertIn("shorter", turn["input"][0]["text"])


class AntigravityPermissionTests(unittest.TestCase):
    def test_modes_map_to_agy_execution_modes(self):
        session = {"executionPolicy": FULL}
        self.assertEqual(agy_policy.mode_arguments("acceptEdits", session, "/w"), ["--mode", "accept-edits"])
        self.assertEqual(agy_policy.mode_arguments("auto", session, "/w"), ["--mode", "auto"])
        self.assertEqual(agy_policy.mode_arguments("bypassPermissions", session, "/w"), ["--dangerously-skip-permissions"])
        workspace = {"executionPolicy": {"schemaVersion": 1, "approvalPolicy": "never",
                                         "sandboxPolicy": {"type": "workspace-write", "writable_roots": ["/w"]}}}
        self.assertNotIn("--dangerously-skip-permissions", agy_policy.mode_arguments("bypassPermissions", workspace, "/w"))

    def test_chat_plan_mode_plans_then_executes_in_the_chosen_mode(self):
        with tempfile.TemporaryDirectory() as root:
            state, session = prepared_run(root, "agy-plan", "plan", provider="antigravity")
            command, turns = antigravity.command.cli_command(session, state, PromptParts("fixed", "request"), "plan")
            self.assertNotIn("--mode", command)
            self.assertNotIn("--dangerously-skip-permissions", command)
            self.assertIn(antigravity.command.PLAN_REQUEST, turns[0][1]["message"]["content"][0]["text"])
            command, turns = antigravity.command.cli_command(session, state, PromptParts("fixed", "request"), "execute",
                                                             mode="acceptEdits")
            self.assertEqual(command[command.index("--mode") + 1], "accept-edits")
            events = Collector()
            broker = permissions.Broker(state, session, "antigravity", events)
            thread = answer_later(state, "keepPlanning", "fewer steps")
            self.assertEqual(antigravity.transport.review_plan(broker, {"resultText": "1. x"}), ("plan", None, "fewer steps"))
            thread.join()
            thread = answer_later(state, "acceptEdits")
            self.assertEqual(antigravity.transport.review_plan(broker, {"resultText": "1. x"}), ("execute", "acceptEdits", None))
            thread.join()
            self.assertIn({"type": "permission.mode", "mode": "acceptEdits"}, events)


class HostCommandTests(unittest.TestCase):
    def test_only_the_human_facing_host_answers_or_chooses_a_mode(self):
        from runs import commands
        host = mock.Mock(ContractError=ContractError, execution_policy=mock.Mock(PARENT_STATE_ENV="AGENT_FACTORY_PARENT_STATE"))
        args = mock.Mock(project_root=Path("/tmp"), agent="a", run_id="r", request_id="perm-1", decision="allow", message=None)
        with mock.patch.dict(os.environ, {"AGENT_FACTORY_PARENT_STATE": "/tmp/state.json"}), self.assertRaises(ContractError) as refused:
            commands.command_permission(host, args)
        self.assertEqual(refused.exception.code, "permission_authority_invalid")

    def test_helpers_inherit_the_single_permission_mode(self):
        from execution import requests
        with tempfile.TemporaryDirectory() as root:
            parent = Path(root) / "state.json"
            parent.write_text(json.dumps({"executionOptions": {"permissionMode": "acceptEdits"}}))
            host = mock.Mock(ContractError=ContractError, safe_read_json=lambda path: json.loads(Path(path).read_text()),
                             execution_policy=mock.Mock(PARENT_STATE_ENV="AGENT_FACTORY_PARENT_STATE"))
            args = mock.Mock(spec=["permission_mode"], permission_mode=None)
            with mock.patch.dict(os.environ, {"AGENT_FACTORY_PARENT_STATE": str(parent)}):
                self.assertEqual(requests.requested_execution(host, args)["permissionMode"], "acceptEdits")
                args.permission_mode = "bypassPermissions"
                with self.assertRaises(ContractError) as refused:
                    requests.requested_execution(host, args)
                self.assertEqual(refused.exception.code, "permission_mode_invalid")
            args.permission_mode = "plan"
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AGENT_FACTORY_PARENT_STATE", None)
                self.assertEqual(requests.requested_execution(host, args)["permissionMode"], "plan")


if __name__ == "__main__":
    unittest.main()
