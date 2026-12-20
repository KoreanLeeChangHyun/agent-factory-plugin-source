"""Compacting one Agent's conversation now keeps its session; busy and unsupported sessions are left alone."""
import runtime_test_home  # noqa: F401  Isolate all runtime subprocesses from the real home.
import json
import queue
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest import mock

from native_fixtures import runtime
from adapters import adapter
from execution import compaction
from adapters.codex import transport
from adapters.claude import control as claude_compaction
from adapters.antigravity import control as agy_control
from execution.conversation import fork as conversation_fork
from storage.errors import ContractError


class FakeThreadRpc:
    """A Codex app-server that resumes one thread and reports its compaction."""

    def __init__(self, events, resumed="thread-a"):
        self.calls, self.events, self.resumed = [], list(events), resumed
        self.process = mock.Mock()
        self.process.poll.return_value = None

    def call(self, method, params, timeout=None):
        self.calls.append((method, params))
        return {"thread": {"id": self.resumed}} if method == "thread/resume" else {}

    def write(self, value):
        self.calls.append((value["method"], None))

    def event(self):
        if not self.events:
            raise queue.Empty
        return self.events.pop(0)


def compacted_events(thread="thread-a"):
    return [
        {"method": "turn/started", "params": {"threadId": "thread-other", "turn": {"id": "x"}}},
        {"method": "thread/tokenUsage/updated", "params": {"threadId": thread, "tokenUsage": {
            "last": {"totalTokens": 181000}, "modelContextWindow": 258000}}},
        {"method": "turn/started", "params": {"threadId": thread, "turn": {"id": "c"}}},
        {"method": "item/completed", "params": {"threadId": thread, "item": {"type": "contextCompaction"}}},
        {"method": "thread/tokenUsage/updated", "params": {"threadId": thread, "tokenUsage": {
            "last": {"totalTokens": 42000}, "modelContextWindow": 258000}}},
        {"method": "turn/completed", "params": {"threadId": thread, "turn": {"id": "c", "status": "completed"}}},
    ]


class CodexThreadCompactionTests(unittest.TestCase):
    session = {"projectRoot": "/project", "model": "model-one", "sessionId": "thread-a"}

    def test_compacts_the_current_thread_in_place_not_a_fork(self):
        rpc = FakeThreadRpc(compacted_events())
        result = transport.compact_thread(rpc, self.session, "thread-a")
        self.assertEqual(result, {"threadId": "thread-a", "before": {"usedTokens": 181000, "contextWindowTokens": 258000},
                                  "usage": {"usedTokens": 42000, "contextWindowTokens": 258000}})
        calls = dict(rpc.calls)
        self.assertEqual((calls["thread/resume"]["threadId"], calls["thread/resume"]["model"]), ("thread-a", "model-one"))
        self.assertEqual(calls["thread/compact/start"], {"threadId": "thread-a"})
        self.assertNotIn("thread/fork", calls)
        self.assertNotIn("turn/start", calls)

    def test_a_different_resumed_thread_or_failed_turn_is_an_error(self):
        with self.assertRaises(transport.NativeError):
            transport.compact_thread(FakeThreadRpc([], resumed="thread-b"), self.session, "thread-a")
        failed = [{"method": "turn/started", "params": {"threadId": "thread-a", "turn": {"id": "c"}}},
                  {"method": "turn/completed", "params": {"threadId": "thread-a", "turn": {"id": "c", "status": "failed"}}}]
        with self.assertRaises(transport.NativeError) as error:
            transport.compact_thread(FakeThreadRpc(failed), self.session, "thread-a")
        self.assertIn("Compaction did not complete", str(error.exception))

    def test_an_exited_server_is_not_treated_as_compacted(self):
        rpc = FakeThreadRpc([])
        rpc.process.poll.return_value = 1
        with self.assertRaises(transport.NativeError):
            transport.compact_thread(rpc, self.session, "thread-a")


class FakeClaudeProcess:
    def __init__(self, lines, returncode=0):
        self.lines, self.returncode, self.stdin_text = lines, returncode, None

    def communicate(self, text):
        self.stdin_text = text
        return "\n".join(json.dumps(line) for line in self.lines) + "\n", ""


def claude_stream(session_id="claude-a", result="success"):
    return [
        {"type": "system", "subtype": "status", "status": "compacting", "session_id": session_id},
        {"type": "system", "subtype": "status", "status": None, "compact_result": result, "session_id": session_id},
        *([{"type": "system", "subtype": "compact_boundary", "session_id": session_id,
            "compact_metadata": {"trigger": "manual", "pre_tokens": 23063, "post_tokens": 6183}}] if result == "success" else []),
        {"type": "result", "subtype": "success", "is_error": False, "num_turns": 0, "session_id": session_id},
    ]


class ClaudeCompactionTests(unittest.TestCase):
    session = {"projectRoot": "/project", "claude": "claude", "model": "claude-opus-5-5", "sessionId": "claude-a"}

    def run_compaction(self, lines, returncode=0):
        process = FakeClaudeProcess(lines, returncode)
        with mock.patch.object(claude_compaction.subprocess, "Popen", return_value=process) as popen:
            result = claude_compaction.compact_conversation(self.session)
        return result, process, popen

    def test_sends_compact_to_the_resumed_session(self):
        result, process, popen = self.run_compaction(claude_stream())
        command = popen.call_args.args[0]
        self.assertEqual(command[command.index("--resume") + 1], "claude-a")
        self.assertEqual(popen.call_args.kwargs["cwd"], "/project")
        message = json.loads(process.stdin_text)
        self.assertEqual(message["message"], {"role": "user", "content": "/compact"})
        self.assertEqual(result, {"sessionId": "claude-a", "before": {"usedTokens": 23063}, "after": {"usedTokens": 6183},
                                  "summary": None})

    def test_sends_instructions_and_reads_the_summary(self):
        stream = claude_stream()
        stream.insert(3, {"type": "user", "session_id": "claude-a", "message": {"role": "user", "content":
                          "This session is being continued from a previous conversation.\n\n<system-reminder>\nx\n</system-reminder>\n"
                          "Summary:\n1. Primary Request: remember ORCHID.\n\nIf you need specific details from before compaction "
                          "(like exact code snippets), read the full transcript at: /x.jsonl\nContinue the conversation from where "
                          "it left off without asking the user any further questions."}})
        stream.insert(4, {"type": "user", "session_id": "claude-a", "isReplay": True,
                          "message": {"role": "user", "content": "<local-command-stdout>Compacted </local-command-stdout>"}})
        process = FakeClaudeProcess(stream)
        with mock.patch.object(claude_compaction.subprocess, "Popen", return_value=process):
            result = claude_compaction.compact_conversation(self.session, "keep  only\nthe code word")
        self.assertEqual(json.loads(process.stdin_text)["message"]["content"], "/compact keep only the code word")
        self.assertEqual(result["summary"], "1. Primary Request: remember ORCHID.")

    def test_a_failed_or_foreign_compaction_is_an_error(self):
        with self.assertRaises(claude_compaction.CompactionError):
            self.run_compaction(claude_stream(result="failed"))
        with self.assertRaises(claude_compaction.CompactionError):
            self.run_compaction(claude_stream(session_id="claude-other"))
        with self.assertRaises(claude_compaction.CompactionError):
            self.run_compaction(claude_stream(), returncode=1)


class CompactCommandTests(unittest.TestCase):
    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.root = Path(self._directory.name).resolve()

    def tearDown(self):
        self._directory.cleanup()

    def agent(self, provider="codex", session_id="thread-a", agent="main-compact"):
        session = dict(agentId=agent, role="main", projectRoot=str(self.root), sessionId=session_id, provider=provider,
                       codex="codex", claude="claude", agy="agy", model="model-one",
                       executionPolicy=runtime_test_home.policy("danger-full-access"), humanApprovalPolicy="bypass", maxAttempts=1)
        runtime.atomic_write_json(runtime.agent_directory(self.root, agent, create=True) / "session.json", session)
        return agent

    def turn(self, agent, status="completed", used=180000):
        session = runtime.load_session(self.root, agent)
        run = runtime.create_run(project_root=self.root, agent_id=agent, actor="human", request=b"request", session=session)
        usage = {"schemaVersion": 1, "availability": "observed", "usedTokens": used, "contextWindowTokens": 258000,
                 "sessionId": session["sessionId"], "observedAt": runtime.now()}
        runtime.update_json(Path(run["statePath"]), Path(run["statePath"]).parent / ".state.lock",
                            lambda value: value.update(status=status, sessionId=session["sessionId"], contextUsage=usage))
        return run

    def compact(self, agent, instructions=None):
        return compaction.compact(runtime, Namespace(project_root=self.root, agent=agent, instructions=instructions))

    def test_codex_compacts_its_thread_and_keeps_the_session(self):
        agent = self.agent()
        self.turn(agent)
        result = {"threadId": "thread-a", "usage": {"usedTokens": 42000, "contextWindowTokens": 258000}}
        with mock.patch.object(transport, "compact_thread_process", return_value=result) as compact:
            document = self.compact(agent)
        compact.assert_called_once()
        self.assertEqual(compact.call_args.args[0]["sessionId"], "thread-a")
        self.assertEqual((document["status"], document["sessionId"], document["provider"]), ("compacted", "thread-a", "codex"))
        self.assertEqual(document["before"], {"usedTokens": 180000, "contextWindowTokens": 258000})
        self.assertEqual(document["after"], {"usedTokens": 42000, "contextWindowTokens": 258000})
        session = runtime.load_session(self.root, agent)
        self.assertEqual(session["sessionId"], "thread-a", "the next send continues the compacted thread")
        self.assertEqual(session["lastCompaction"]["after"]["usedTokens"], 42000)

    def test_claude_requests_compaction_and_takes_the_window_from_its_runs(self):
        agent = self.agent("claude", "claude-a")
        self.turn(agent, used=150000)
        with mock.patch.object(claude_compaction.subprocess, "Popen", return_value=FakeClaudeProcess(claude_stream())) as popen:
            document = self.compact(agent)
        self.assertIn("--resume", popen.call_args.args[0])
        self.assertEqual(document["status"], "compacted")
        self.assertEqual(document["before"], {"usedTokens": 23063, "contextWindowTokens": 258000}, "Claude's own count wins")
        self.assertEqual(document["after"], {"usedTokens": 6183, "contextWindowTokens": 258000})

    def test_a_working_session_is_busy_and_not_compacted(self):
        agent = self.agent()
        self.turn(agent, status="running")
        with mock.patch.object(transport, "compact_thread_process") as compact:
            document = self.compact(agent)
        compact.assert_not_called()
        self.assertEqual(document["status"], "busy")
        self.assertNotIn("lastCompaction", runtime.load_session(self.root, agent))

    def test_every_provider_compacts_and_reports_what_it_cannot_do(self):
        for provider in ("antigravity", "codex", "claude"):
            self.assertTrue(compaction.supported(provider, adapter), provider)
        claude, codex, agy = (compaction.capability(name, adapter) for name in ("claude", "codex", "antigravity"))
        self.assertEqual((claude["mode"], claude["instructions"], claude["summary"], claude["auto"]), ("in-place", True, True, True))
        self.assertEqual((codex["mode"], codex["instructions"], codex["summary"], codex["auto"]), ("in-place", False, False, True))
        self.assertIn("thread/compact/start", codex["instructionsReason"])
        self.assertEqual((agy["mode"], agy["instructions"], agy["summary"], agy["auto"]), ("continue", True, True, False))
        self.assertTrue(agy["autoReason"])
        self.assertEqual(agy["context"]["window"], False)
        self.assertTrue(claude["context"]["window"])

    def test_codex_refuses_instructions_without_compacting(self):
        agent = self.agent()
        with mock.patch.object(transport, "compact_thread_process") as compact:
            document = self.compact(agent, "focus on the tests")
        compact.assert_not_called()
        self.assertEqual(document["status"], "unsupported-instructions")
        self.assertNotIn("lastCompaction", runtime.load_session(self.root, agent))

    def test_claude_records_instructions_and_summary(self):
        agent = self.agent("claude", "claude-a")
        returned = {"sessionId": "claude-a", "before": {"usedTokens": 100}, "after": {"usedTokens": 10}, "summary": "gist"}
        with mock.patch.object(claude_compaction, "compact_conversation", return_value=returned) as compact:
            document = self.compact(agent, "focus on tests")
        self.assertEqual(compact.call_args.args[1], "focus on tests")
        self.assertEqual((document["mode"], document["instructions"], document["summary"], document["summaryAvailable"]),
                         ("in-place", "focus on tests", "gist", True))
        session = runtime.load_session(self.root, agent)
        self.assertEqual(session["sessionId"], "claude-a")
        self.assertEqual(session["lastCompaction"]["summary"], "gist")

    def test_antigravity_continues_from_its_summary_in_a_new_conversation(self):
        agent = self.agent("antigravity", "agy-a")
        run = self.turn(agent)
        returned = {"sessionId": None, "continue": True, "summary": "The user asked for ORCHID.", "before": {"usedTokens": 12818}, "after": None}
        with mock.patch.object(agy_control, "compact_conversation", return_value=returned):
            document = self.compact(agent, "keep the code word")
        self.assertEqual((document["status"], document["mode"], document["summary"]), ("compacted", "continue", "The user asked for ORCHID."))
        session = runtime.load_session(self.root, agent)
        self.assertIsNone(session["sessionId"], "the next send starts a new agy conversation")
        fork = session["forkFrom"]
        self.assertEqual((fork["kind"], fork["runId"], fork["point"], fork["sessionId"]), ("compaction", run["runId"], None, "agy-a"))
        self.assertEqual(Path(fork["history"]).read_text(encoding="utf-8"), "The user asked for ORCHID.")
        prefix = conversation_fork.history_prefix(session)
        self.assertIn("compacted at the user's request", prefix)
        self.assertIn("The user asked for ORCHID.", prefix)

    def test_a_continuation_without_summary_fails_and_changes_nothing(self):
        agent = self.agent("antigravity", "agy-a")
        with mock.patch.object(agy_control, "compact_conversation", return_value={"sessionId": None, "continue": True, "summary": ""}):
            with self.assertRaises(ContractError):
                self.compact(agent)
        self.assertEqual(runtime.load_session(self.root, agent)["sessionId"], "agy-a")

    def test_too_long_instructions_are_refused(self):
        agent = self.agent("claude", "claude-a")
        with self.assertRaises(ContractError):
            self.compact(agent, "x" * (compaction.MAX_INSTRUCTIONS + 1))

    def test_a_session_without_a_conversation_has_nothing_to_compact(self):
        agent = self.agent(session_id=None)
        with mock.patch.object(transport, "compact_thread_process") as compact:
            self.assertEqual(self.compact(agent)["status"], "no-conversation")
        compact.assert_not_called()

    def test_a_provider_failure_is_reported_and_changes_nothing(self):
        agent = self.agent()
        session = runtime.load_session(self.root, agent)
        runtime.update_json(runtime.session_file(self.root, agent), runtime.session_file(self.root, agent).parent / ".session-state.lock",
                            lambda value: value.update(standby={"id": "standby-1", "status": "ready"}))
        with mock.patch.object(transport, "compact_thread_process", side_effect=transport.NativeError("server exited")):
            with self.assertRaises(ContractError) as failure:
                self.compact(agent)
        self.assertEqual(failure.exception.code, "compaction_failed")
        after = runtime.load_session(self.root, agent)
        self.assertEqual(after["sessionId"], session["sessionId"])
        self.assertNotIn("lastCompaction", after)
        self.assertEqual(after["standby"]["status"], "ready")

    def test_a_ready_standby_copy_is_discarded_after_compaction(self):
        agent = self.agent()
        runtime.update_json(runtime.session_file(self.root, agent), runtime.session_file(self.root, agent).parent / ".session-state.lock",
                            lambda value: value.update(standby={"id": "standby-1", "status": "ready"}))
        with mock.patch.object(transport, "compact_thread_process", return_value={"threadId": "thread-a", "usage": None}):
            self.compact(agent)
        session = runtime.load_session(self.root, agent)
        self.assertNotIn("standby", session)
        self.assertEqual(session["standbyHistory"][-1]["status"], "discarded")

    def test_cli_command(self):
        agent = self.agent()
        documents = []
        with mock.patch.object(transport, "compact_thread_process", return_value={"threadId": "thread-a", "usage": None}), \
                mock.patch.object(runtime, "emit", side_effect=documents.append):
            code = runtime.main(["compact-conversation", "--project-root", str(self.root), "--agent", agent])
        self.assertEqual(code, 0)
        document = documents[-1]
        self.assertEqual((document["kind"], document["status"], document["agentId"]), ("conversation-compaction", "compacted", agent))


if __name__ == "__main__":
    unittest.main()
