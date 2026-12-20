"""The chat's /skills, /mcp and /hooks for every provider and hook runs as chat activity (design-main-chat 30)."""
import runtime_test_home  # noqa: F401 - imported for its side effect: isolates the runtime home
import http.server
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from adapters import hook_runs
from adapters.antigravity.events import Events as AgyEvents
from adapters.codex import control as codex_control
from adapters.extensions import inventory as extensions, mcp_probe, mcp_servers

SERVER = """
import json, sys
for line in sys.stdin:
    message = json.loads(line)
    if "id" not in message:
        continue
    if message["method"] == "initialize":
        result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "t", "version": "1"}}
    elif message["method"] == "tools/list":
        result = {"tools": [{"name": "echo", "description": "Echo the text"}, {"name": "add"}]}
    else:
        result = {}
    print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
"""


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class Folders(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root, self.home = Path(directory.name) / "project", Path(directory.name) / "home"
        self.root.mkdir()
        self.home.mkdir()
        self.server = write(Path(directory.name) / "server.py", SERVER)
        patcher = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "", "CODEX_HOME": ""})
        patcher.start()
        self.addCleanup(patcher.stop)


class ProbeTests(Folders):
    def test_a_stdio_server_is_started_initialized_and_asked_for_its_tools(self):
        result = mcp_probe.probe({"transport": "stdio", "command": sys.executable, "args": [str(self.server)]}, self.root)
        self.assertEqual(result["status"], "connected")
        self.assertEqual(result["toolCount"], 2)
        self.assertEqual(result["tools"][0], {"name": "echo", "description": "Echo the text"})

    def test_a_missing_command_fails_with_its_reason(self):
        result = mcp_probe.probe({"transport": "stdio", "command": str(self.root / "missing")}, self.root)
        self.assertEqual(result["status"], "failed")
        self.assertTrue(result["detail"])

    def test_http_401_means_the_server_needs_a_sign_in_and_json_answers_list_tools(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 - http.server's name
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path == "/locked":
                    self.send_response(401)
                    self.end_headers()
                    return
                result = {"tools": [{"name": "search"}]} if body.get("method") == "tools/list" else {"capabilities": {}}
                payload = json.dumps({"jsonrpc": "2.0", "id": body.get("id"), "result": result}).encode() if "id" in body else b""
                self.send_response(200 if payload else 202)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        self.assertEqual(mcp_probe.probe({"transport": "http", "url": base + "/locked"}, self.root)["status"], "needs-auth")
        open_server = mcp_probe.probe({"transport": "http", "url": base + "/mcp"}, self.root)
        self.assertEqual((open_server["status"], open_server["toolCount"]), ("connected", 1))
        self.assertEqual(mcp_probe.probe({"transport": "http", "url": "file:///etc/passwd"}, self.root)["status"], "failed")

    def test_configuration_variables_expand_with_defaults(self):
        self.assertEqual(mcp_probe.expand(["${A}", "${MISSING:-x}", "${MISSING}"], {"A": "1"}), ["1", "x", "${MISSING}"])


class ClaudeTests(Folders):
    def state(self):
        return json.loads((self.home / ".claude.json").read_text())

    def test_user_local_and_project_servers_are_listed_and_switched_in_the_project_lists(self):
        write(self.home / ".claude.json", json.dumps({"numStartups": 7, "mcpServers": {"tools": {"command": sys.executable, "args": [str(self.server)]}},
                                                      "projects": {str(self.root): {"allowedTools": ["Read"], "mcpServers": {"local": {"command": "x"}}}}}))
        write(self.root / ".mcp.json", json.dumps({"mcpServers": {"shared": {"type": "http", "url": "https://example.invalid/mcp"}}}))
        listed = mcp_servers.listing("claude", self.root, self.home)
        by_name = {entry["name"]: entry for entry in listed["servers"]}
        self.assertEqual([by_name[name]["scope"] for name in ("tools", "local", "shared")], ["user", "local", "project"])
        self.assertTrue(by_name["agent-factory"]["protected"])
        self.assertNotIn("definition", by_name["tools"])
        mcp_servers.toggle("claude", self.root, self.home, "tools", False)
        mcp_servers.toggle("claude", self.root, self.home, "shared", False)
        project = self.state()["projects"][str(self.root)]
        local = json.loads((self.root / ".claude/settings.local.json").read_text())
        self.assertEqual((project["disabledMcpServers"], local["disabledMcpjsonServers"]), (["tools"], ["shared"]))
        self.assertNotIn("disabledMcpjsonServers", project)
        self.assertEqual((self.state()["numStartups"], project["allowedTools"]), (7, ["Read"]))
        self.assertFalse({entry["name"]: entry for entry in mcp_servers.listing("claude", self.root, self.home)["servers"]}["tools"]["enabled"])
        mcp_servers.toggle("claude", self.root, self.home, "tools", True)
        self.assertEqual(self.state()["projects"][str(self.root)]["disabledMcpServers"], [])
        # Switching a `.mcp.json` server on also approves it, as Claude's first-run prompt does.
        self.assertFalse({entry["name"]: entry for entry in mcp_servers.listing("claude", self.root, self.home)["servers"]}["shared"]["enabled"])
        mcp_servers.toggle("claude", self.root, self.home, "shared", True)
        local = json.loads((self.root / ".claude/settings.local.json").read_text())
        self.assertEqual((local["disabledMcpjsonServers"], local["enabledMcpjsonServers"]), ([], ["shared"]))
        with self.assertRaisesRegex(ValueError, "cannot be switched off"):
            mcp_servers.toggle("claude", self.root, self.home, "agent-factory", False)

    def test_claude_mcp_list_supplies_status_and_claude_ai_connectors(self):
        text = ("Checking MCP server health…\n\nclaude.ai Gmail: https://gmail.invalid/mcp - ✔ Connected\n"
                "tools: python3 server.py - ✘ Failed to connect\nremote: https://r.invalid - ! Needs authentication\n")
        listed = mcp_servers.parse_claude_list(text)
        self.assertEqual(listed["claude.ai Gmail"][0], "connected")
        self.assertEqual(listed["tools"][0], "failed")
        self.assertEqual(listed["remote"][0], "needs-auth")

    def test_hooks_come_from_the_settings_files_and_agent_factory_hooks_are_internal(self):
        write(self.home / ".claude/settings.json", json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "notify"}]}]}}))
        write(self.root / ".claude/settings.json", json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "guard.sh"}]}]}}))
        worktree = self.root.parent / "worktree"
        write(worktree / ".claude/settings.json", json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "elsewhere"}]}]}}))
        self.assertIn("elsewhere", [item["command"] for item in extensions.hooks("claude", self.root, worktree, self.home, None)["items"]])
        listed = extensions.hooks("claude", self.root, self.root, self.home, None)
        user = [item for item in listed["items"] if not item.get("internal")]
        self.assertEqual([(item["event"], item.get("matcher"), item["command"], item["source"]) for item in user],
                         [("Stop", None, "notify", "user"), ("PreToolUse", "Bash", "guard.sh", "project")])
        self.assertTrue(all(item["reason"] for item in listed["items"] if item.get("internal")))
        write(self.root / ".claude/settings.local.json", json.dumps({"disableAllHooks": True}))
        self.assertFalse(any(item["enabled"] for item in extensions.hooks("claude", self.root, self.root, self.home, None)["items"] if not item.get("internal")))


class OtherProviderTests(Folders):
    def test_antigravity_servers_switch_through_agy_and_plugin_servers_stay_with_their_plugin(self):
        config = self.home / ".gemini/config"
        write(config / "mcp_config.json", json.dumps({"mcpServers": {"fs": {"command": "fs-server"}, "off": {"url": "https://x.invalid", "disabled": True}}}))
        write(config / "plugins/kit/mcp_config.json", json.dumps({"mcpServers": {"kit": {"command": "kit"}}}))
        write(config / "plugins/agent-factory-1-guard/mcp_config.json", json.dumps({"mcpServers": {"agent-factory": {"command": "af"}}}))
        by_name = {entry["name"]: entry for entry in mcp_servers.listing("antigravity", self.root, self.home)["servers"]}
        self.assertEqual(sorted(by_name), ["agent-factory", "fs", "kit", "off"])
        self.assertFalse(by_name["off"]["enabled"])
        self.assertIs(by_name["kit"]["toggle"], False)
        agy = write(self.root / "agy", f"#!{sys.executable}\nimport sys, pathlib\npathlib.Path(sys.argv[0]).with_suffix('.log').write_text(' '.join(sys.argv[1:]))\n")
        agy.chmod(0o755)
        mcp_servers.toggle("antigravity", self.root, self.home, "fs", False, executables={"agy": str(agy)})
        self.assertEqual(agy.with_suffix(".log").read_text(), "mcp disable fs")
        with self.assertRaisesRegex(ValueError, "agy plugin disable kit"):
            mcp_servers.toggle("antigravity", self.root, self.home, "kit", False, executables={"agy": str(agy)})

    def test_antigravity_hooks_keep_their_names_and_switches_and_mark_agent_factory_plugins(self):
        write(self.root / ".agents/hooks.json", json.dumps({"lint": {"enabled": False, "PostToolUse": [{"matcher": "run_command", "hooks": [{"command": "lint"}]}]}}))
        write(self.home / ".gemini/config/plugins/agent-factory-1-guard/hooks.json", json.dumps({"inbox": {"PreInvocation": [{"type": "command", "command": "py inbox"}]}}))
        items = extensions.hooks("antigravity", self.root, self.root, self.home, None)["items"]
        self.assertEqual([(item["name"], item["event"], item["enabled"], item["source"]) for item in items],
                         [("lint", "PostToolUse", False, "project"), ("inbox", "PreInvocation", True, "agent-factory")])
        self.assertTrue(items[1]["internal"])

    def test_codex_hooks_carry_their_trust_and_drop_agent_factorys_session_guard(self):
        from hooks import orchestrator_guard
        session = SimpleNamespace(hooks=lambda cwd: [
            {"eventName": "preToolUse", "matcher": "Bash", "command": "check.sh", "source": "user", "sourcePath": "/h/hooks.json",
             "enabled": True, "trustStatus": "untrusted", "handlerType": "command"},
            {"eventName": "preToolUse", "command": orchestrator_guard.HOOK_COMMAND, "source": "sessionFlags", "enabled": True, "trustStatus": "trusted"}])
        items = extensions.hooks("codex", self.root, self.root, self.home, session)["items"]
        self.assertEqual((items[0]["event"], items[0]["trust"], items[0]["source"]), ("PreToolUse", "untrusted", "user"))
        self.assertEqual([item.get("internal") for item in items], [None, True])

    def test_codex_status_reports_tools_sign_in_and_errors(self):
        self.assertEqual(mcp_servers._codex_status({"tools": {"b": {}, "a": {"description": "A"}}, "authStatus": "oAuth"}),
                         {"status": "connected", "toolCount": 2, "tools": [{"name": "a", "description": "A"}, {"name": "b"}]})
        self.assertEqual(mcp_servers._codex_status({"tools": {}, "authStatus": "notLoggedIn"})["status"], "needs-auth")
        self.assertEqual(mcp_servers._codex_status({"tools": {}, "toolsError": "handshake failed"})["status"], "failed")


class SkillTests(Folders):
    def test_each_skill_names_the_providers_that_read_it_and_whether_the_model_may_choose_it(self):
        write(self.root / ".claude/skills/deploy/SKILL.md", "---\nname: deploy\ndescription: Ship it\ndisable-model-invocation: true\n---\nx\n")
        write(self.root / ".agents/skills/review/SKILL.md", "---\nname: review\ndescription: Review\n---\nx\n")
        write(self.root / ".agents/skills/quiet/SKILL.md", "---\nname: quiet\ndescription: Q\n---\nx\n")
        write(self.root / ".agents/skills/quiet/agents/openai.yaml", "policy:\n  allow_implicit_invocation: false\n")
        with mock.patch("adapters.antigravity.command.SKILLS_ROOT", self.root / "none"):
            items = {item["name"]: item for item in extensions.skills("claude", self.root, self.root, self.home)["items"]}
            codex = {item["name"]: item for item in extensions.skills("codex", self.root, self.root, self.home)["items"]}
        self.assertEqual((items["deploy"]["providers"], items["deploy"]["modelInvocation"], items["deploy"]["available"]), (["claude"], False, True))
        self.assertEqual((items["review"]["providers"], items["review"]["available"]), (["codex", "antigravity"], False))
        self.assertTrue(items["review"]["reason"])
        self.assertEqual((codex["review"]["available"], codex["quiet"]["modelInvocation"]), (True, False))


class HookRunTests(unittest.TestCase):
    def test_claude_hook_responses_become_rows_only_when_they_block_fail_or_print(self):
        blocked = hook_runs.claude({"type": "system", "subtype": "hook_response", "hook_id": "h1", "hook_event": "PreToolUse",
                                    "hook_name": "PreToolUse:Bash", "stdout": "", "stderr": "no\n", "exit_code": 2, "outcome": "error"})
        self.assertEqual(blocked["item"]["type"], "hook_run")
        self.assertEqual((blocked["item"]["outcome"], blocked["item"]["output"], blocked["item"]["exitCode"]), ("blocked", "no", 2))
        printed = hook_runs.claude({"type": "system", "subtype": "hook_response", "hook_event": "UserPromptSubmit", "stdout": "hi\n", "exit_code": 0, "outcome": "success"})
        self.assertEqual(printed["item"]["outcome"], "success")
        self.assertIsNone(hook_runs.claude({"type": "system", "subtype": "hook_response", "hook_event": "Stop", "stdout": "", "exit_code": 0, "outcome": "success"}))
        inbox = json.dumps({"hookSpecificOutput": {"additionalContext": hook_runs.INTERNAL_MARK + " while this run works."}})
        self.assertIsNone(hook_runs.claude({"type": "system", "subtype": "hook_response", "hook_event": "PostToolUse", "stdout": inbox, "exit_code": 0}))

    def test_codex_runs_keep_their_status_and_skip_session_flag_hooks(self):
        run = hook_runs.codex({"run": {"id": "r", "eventName": "preToolUse", "status": "blocked", "source": "user",
                                       "entries": [{"kind": "stop", "text": "denied by policy"}]}})
        self.assertEqual((run["item"]["event"], run["item"]["outcome"], run["item"]["output"]), ("PreToolUse", "blocked", "denied by policy"))
        self.assertIsNone(hook_runs.codex({"run": {"id": "r", "eventName": "stop", "status": "completed", "source": "user", "entries": []}}))
        self.assertIsNone(hook_runs.codex({"run": {"id": "r", "eventName": "preToolUse", "status": "blocked", "source": "sessionFlags", "entries": []}}))

    def test_antigravity_reports_a_denying_pre_tool_hook_through_the_tool_error(self):
        translator = AgyEvents("c")
        events = translator.step({"conversation_id": "c", "step_index": 2, "state": "ERROR", "step_type": "tool", "tool_name": "run_command",
                                  "tool_info": {"name": "run_command", "error": {"type": "TOOL_ERROR", "message": "tool call denied by pre-tool hook: blocked by test hook"}}})
        hooks = [event["item"] for event in events if event.get("item", {}).get("type") == "hook_run"]
        self.assertEqual([(item["event"], item["outcome"], item["output"]) for item in hooks], [("PreToolUse", "blocked", "blocked by test hook")])


class CodexMcpApprovalTests(unittest.TestCase):
    def approvals(self, decision):
        broker = mock.Mock(state={}, mode=None)
        broker.request.return_value = {"decision": decision}
        return codex_control.Approvals(mock.Mock(), broker), broker

    def test_an_mcp_tool_approval_uses_the_approval_card(self):
        approvals, broker = self.approvals("always")
        params = {"serverName": "fs", "message": "Allow fs to read?", "mode": "form", "requestedSchema": {"type": "object", "properties": {}},
                  "_meta": {"codex_approval_kind": "mcp_tool_call", "tool_name": "read"}}
        self.assertEqual(approvals.answer("mcpServer/elicitation/request", params), {"action": "accept", "content": {}})
        self.assertEqual(broker.request.call_args[0][0]["tool"], "mcp__fs__read")
        broker.remember.assert_called_once_with([{"provider": "codex", "category": "tool", "tool": "mcp__fs__read"}])
        denied, _broker = self.approvals("deny")
        self.assertEqual(denied.answer("mcpServer/elicitation/request", params), {"action": "decline"})
        self.assertIsNone(denied.answer("mcpServer/elicitation/request", {"serverName": "fs", "_meta": {}}))


if __name__ == "__main__":
    unittest.main()
