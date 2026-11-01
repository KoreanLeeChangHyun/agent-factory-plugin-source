"""Local tool server: catalog, protocol, caller identity, role and policy checks, and real command execution."""
from __future__ import annotations

import runtime_test_home  # noqa: F401  Isolate runtime records from the real home.

import io
import json
import os
import tempfile
import unittest
from unittest import mock
import subprocess
from pathlib import Path

from execution import tool_catalog
from execution.tool_server import Server, ToolError
from storage import paths as runtime_paths
from storage import team_messages


class ToolServerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.project = Path(self.temporary.name).resolve()
        # Session lookup scans every project in the runtime home; other tests in this worker reuse these session ids.
        home = tempfile.TemporaryDirectory(prefix="af-tool-server-home-")
        self.addCleanup(home.cleanup)
        isolated = mock.patch.dict(os.environ, {"AGENT_FACTORY_HOME": str(Path(home.name).resolve() / "runtime")})
        isolated.start()
        self.addCleanup(isolated.stop)
        binding = runtime_paths.resolve(self.project, create=True)
        self.binding = binding
        self.runtime_root, self.agents = Path(binding["runtimeRoot"]), Path(binding["agentsRoot"])
        self.main = self.agent("main-a", "main", "claude", session="claude-session-1")
        self.work = self.agent("work-b", "work", "codex", parent="main-a", session="thread-b")
        self.explore = self.agent("explore-c", "work", "antigravity", parent="main-a", session="conversation-c", profile="explore")

    def agent(self, agent_id, role, provider, *, parent=None, session=None, profile=None, status="running", sandbox="workspace-write"):
        run = self.agents / agent_id / "runs" / "run-1"
        run.mkdir(parents=True)
        (self.agents / agent_id / "session.json").write_text(json.dumps(
            {"agentId": agent_id, "role": role, "provider": provider, "sessionId": session, "projectRoot": str(self.project)}))
        state = {"agentId": agent_id, "runId": "run-1", "role": role, "provider": provider, "status": status,
                 "statePath": str(run / "state.json"), "runtimeBinding": self.binding, "workingDirectory": str(self.project),
                 "executionPolicy": {"schemaVersion": 1, "sandboxPolicy": {"type": sandbox}, "approvalPolicy": "never"}}
        if parent:
            state["parentAgentId"] = parent
        if profile:
            state["workProfile"] = profile
        (run / "state.json").write_text(json.dumps(state))
        return state

    def server(self, host, state=None):
        environment = {key: value for key, value in os.environ.items() if key != team_messages.PARENT_STATE_ENV}
        if state is not None:
            environment[team_messages.PARENT_STATE_ENV] = state["statePath"]
        return Server(host, environment=environment)

    def call(self, server, name, arguments=None, meta=None):
        reply = server.handle({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                               "params": {"name": name, "arguments": arguments or {}, **({"_meta": meta} if meta else {})}})
        self.assertIn("result", reply, reply)
        return reply["result"]

    def test_catalog_is_current_and_covers_every_role(self):
        catalog = tool_catalog.load()
        names = [tool["name"] for tool in catalog["tools"]]
        self.assertEqual(len(names), len(set(names)))
        for role in tool_catalog.EVERYONE:
            self.assertTrue(any(role in tool["roles"] for tool in catalog["tools"]), role)
        send = next(tool for tool in catalog["tools"] if tool["name"] == "messages_send")
        self.assertNotIn("project_root", send["inputSchema"]["properties"])
        self.assertNotIn("actor", send["inputSchema"]["properties"])
        self.assertEqual(send["inputSchema"]["required"], ["to"])

    def test_both_protocol_generations_are_answered(self):
        server = self.server("claude", self.main)
        legacy = server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
        self.assertEqual(legacy["result"]["protocolVersion"], "2025-06-18")
        current = server.handle({"jsonrpc": "2.0", "id": 2, "method": "server/discover", "params": {}})
        self.assertIn("2026-07-28", current["result"]["supportedVersions"])
        listed = server.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})["result"]
        self.assertEqual(len(listed["tools"]), len(tool_catalog.load()["tools"]))
        self.assertTrue(next(tool for tool in listed["tools"] if tool["name"] == "memory_search")["annotations"]["readOnlyHint"])
        self.assertIsNone(server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertEqual(server.handle({"jsonrpc": "2.0", "id": 4, "method": "nope"})["error"]["code"], -32601)

    def test_antigravity_lists_nothing_outside_an_agent_factory_run(self):
        self.assertEqual(self.server("antigravity").listed(), [])
        self.assertTrue(self.server("antigravity", self.explore).listed())

    def test_the_caller_comes_from_the_provider_never_from_arguments(self):
        # Codex: the thread id in the call metadata names the run; its shared app server environment is ignored.
        codex = self.server("codex", self.main)
        self.assertEqual(codex.identify({"threadId": "thread-b"})["agentId"], "work-b")
        with self.assertRaises(ToolError):
            codex.identify({})
        # Antigravity: the conversation id; Claude: the parent state the runtime set for this server.
        self.assertEqual(self.server("antigravity").identify({"antigravity.google/conversation_id": "conversation-c"})["agentId"], "explore-c")
        self.assertEqual(self.server("claude", self.main).identify({})["agentId"], "main-a")
        with self.assertRaises(ToolError) as refused:
            self.server("claude").identify({})
        self.assertEqual(refused.exception.code, "tool_caller_unknown")
        ended = self.agent("done-d", "work", "codex", parent="main-a", session="thread-d", status="completed")
        with self.assertRaises(ToolError) as inactive:
            self.server("codex").identify({"threadId": "thread-d"})
        self.assertEqual((inactive.exception.code, ended["status"]), ("tool_caller_inactive", "completed"))

    def test_role_and_policy_are_checked_before_anything_runs(self):
        work = self.server("codex")
        denied = self.call(work, "loop_start", {"work_agent": "x", "request_file": "y"}, {"threadId": "thread-b"})
        self.assertEqual((denied["isError"], denied["structuredContent"]["error"]["code"]), (True, "tool_role_denied"))
        explore = self.server("antigravity", self.explore)
        refused = self.call(explore, "evidence_capture", {})
        self.assertEqual(refused["structuredContent"]["error"]["code"], "tool_role_denied")
        lessons = self.call(self.server("claude", self.main), "lessons", {"action": "record", "input_json": "{}"})
        self.assertEqual(lessons["structuredContent"]["error"]["code"], "tool_choice_denied")
        reader = self.agent("reader-e", "work", "codex", parent="main-a", session="thread-e", sandbox="read-only")
        blocked = self.call(self.server("codex"), "sync_documents", {}, {"threadId": "thread-e"})
        self.assertEqual((blocked["structuredContent"]["error"]["code"], reader["agentId"]), ("tool_policy_denied", "reader-e"))
        unknown = self.call(work, "messages_send", {"to": "main-a", "message": "x", "actor": "human"}, {"threadId": "thread-b"})
        self.assertEqual(unknown["structuredContent"]["error"]["code"], "tool_arguments_invalid")

    def test_arguments_rebuild_the_exact_command_line(self):
        tools = {tool["name"]: tool for tool in tool_catalog.load()["tools"]}
        self.assertEqual(Server.argv(tools["messages_send"], {"to": "main-a", "message": "hi", "reply_to": None}),
                         ["send", "--to", "main-a", "--message", "hi"])
        self.assertEqual(Server.argv(tools["lessons"], {"action": "retrieve", "input_json": {"query": "q"}})[:1], ["retrieve"])
        self.assertIn('{"query": "q"}', Server.argv(tools["lessons"], {"action": "retrieve", "input_json": {"query": "q"}}))
        with self.assertRaises(ToolError):
            Server.argv(tools["messages_send"], {"message": "missing recipient"})
        # Exclusive groups: a required group needs exactly one member, any group at most one.
        with self.assertRaises(ToolError) as none_given:
            Server.argv(tools["messages_send"], {"to": "main-a"})
        self.assertIn("exactly one of: message, message_file", str(none_given.exception))
        with self.assertRaises(ToolError):
            Server.argv(tools["messages_send"], {"to": "main-a", "message": "x", "message_file": "/tmp/x"})
        with self.assertRaises(ToolError):
            Server.argv(tools["search_documents"], {"query": "q", "compact": True, "pretty": True})

    def test_a_call_runs_the_real_command_as_the_calling_run(self):
        server = self.server("codex")
        sent = self.call(server, "messages_send", {"to": "main-a", "message": "Fields agreed"}, {"threadId": "thread-b"})
        self.assertFalse(sent["isError"], sent)
        self.assertEqual(sent["structuredContent"]["status"], "outbox")
        outbox = list((Path(self.work["statePath"]).parent / "outbox").glob("msg-*.json"))
        self.assertEqual(len(outbox), 1)
        team = self.call(self.server("claude", self.main), "messages_peers")
        self.assertEqual([member["agentId"] for member in team["structuredContent"]["members"]], ["explore-c", "main-a", "work-b"])
        searched = self.call(server, "memory_search", {"query": "nothing"}, {"threadId": "thread-b"})
        self.assertEqual(searched["structuredContent"]["entries"], [])

    def test_codex_forwards_what_the_commands_behind_the_tools_need(self):
        from adapters.codex import policy as codex_policy
        from execution import tool_server_launch
        config = codex_policy.tool_server_config()
        forwarded = json.loads(next(item.split("=", 1)[1] for item in config if ".env_vars=" in item))
        # loop.py needs the systemd user manager for its durable driver; the run identity is never forwarded.
        for name in ("AGENT_FACTORY_HOME", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "AGENT_FACTORY_DEV_PLUGIN_ROOT"):
            self.assertIn(name, forwarded)
        for name in ("AGENT_FACTORY_PARENT_STATE", "AGENT_FACTORY_EXECUTION_POLICY"):
            self.assertNotIn(name, forwarded)
        self.assertEqual(forwarded, list(tool_server_launch.FORWARDED_ENVIRONMENT))

    def test_image_tool_returns_mcp_images_and_enforces_generation_permissions(self):
        png = "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAIAAAAlC+aJAAAAeklEQVR4nO3PUQkAIBTAwBfFqEY0kiH8OITBAtxm7fN1wwUNaEEDWtCAFjSgBQ1oQQNa0IAWNKAFDWhBA1rQgBY0oAUNaEEDWtCAFjSgBQ1oQQNa0IAWNKAFDWhBA1rQgBY0oAUNaEEDWtCAFjSgBQ1oQQNa0IAWPHYBtJsBWtavFqcAAAAASUVORK5CYII="
        self.main["taskMode"] = "direct"
        Path(self.main["statePath"]).write_text(json.dumps(self.main))
        server = self.server("claude", self.main)
        output = {"kind": "generated-images", "images": [{"mimeType": "image/png", "data": png}]}
        with mock.patch("execution.tool_server.subprocess.run", return_value=subprocess.CompletedProcess([], 0, json.dumps(output), "")):
            response = self.call(server, "imagegen", {"prompt": "tree"})
        self.assertFalse(response["isError"], response)
        self.assertEqual(response["content"][1], {"type": "image", "mimeType": "image/png", "data": png})
        self.assertEqual(response["structuredContent"], {"kind": "generated-images", "count": 1})
        self.assertEqual(self.call(server, "imagegen", {"prompt": "tree", "command": "evil"})["isError"], True)
        failure = {"kind": "error", "error": {"code": "image_chatgpt_login_required", "message": "Sign in to Codex"}}
        with mock.patch("execution.tool_server.subprocess.run", return_value=subprocess.CompletedProcess([], 1, json.dumps(failure), "")):
            missing = self.call(server, "imagegen", {"prompt": "tree"})
        self.assertEqual(missing["structuredContent"]["error"]["code"], "image_chatgpt_login_required")
        for mode, sandbox in (("orchestrate", "danger-full-access"), ("plan", "workspace-write"), ("direct", "read-only")):
            self.main["taskMode"] = mode
            self.main["executionPolicy"]["sandboxPolicy"]["type"] = sandbox
            Path(self.main["statePath"]).write_text(json.dumps(self.main))
            denied = self.call(server, "imagegen", {"prompt": "tree"})
            self.assertEqual(denied["structuredContent"]["error"]["code"], "tool_policy_denied")
        denied = self.call(self.server("antigravity", self.explore), "imagegen", {"prompt": "tree"})
        self.assertEqual(denied["structuredContent"]["error"]["code"], "tool_role_denied")

    def test_the_server_speaks_json_lines(self):
        server = self.server("claude", self.main)
        reader = io.StringIO(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\nnot json\n")
        writer = io.StringIO()
        server.serve(reader, writer)
        self.assertEqual(json.loads(writer.getvalue()), {"jsonrpc": "2.0", "id": 1, "result": {}})


if __name__ == "__main__":
    unittest.main()
