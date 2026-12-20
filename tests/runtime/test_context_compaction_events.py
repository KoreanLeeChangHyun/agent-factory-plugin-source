"""Context usage and compaction facts every provider reports to the chat (design-main-chat 28.2, 28.3)."""
import runtime_test_home  # noqa: F401  Isolate all runtime subprocesses from the real home.
import json
import subprocess
import unittest
import uuid
from unittest import mock

from adapters.antigravity import control as agy_control
from adapters.antigravity.events import Events as AgyEvents
from adapters.claude.events import Events as ClaudeEvents
from execution.usage import context_observation

CONVERSATION = "0fa1c34d-e644-4ef6-bed3-461369b75791"


def agy_step(index, state, kind, **fields):
    return {"event": "step_update", "step_update": {"conversation_id": CONVERSATION, "step_index": index, "state": state,
                                                    "step_type": kind, **fields}}


AGY_INIT = {"event": "init", "conversation_id": CONVERSATION, "init": {"model": "Gemini Helium (Low)"}}


def agy_result(response="done", status="SUCCESS", conversation=CONVERSATION, **fields):
    return {"event": "result", "result": {"conversation_id": conversation, "status": status, "response": response, **fields}}


ANSWER = {"response": json.dumps({"status": "completed", "resultText": "done"}),
          "structured_output": {"status": "completed", "resultText": "done"}}


class ObservationTests(unittest.TestCase):
    def test_an_observation_without_window_keeps_its_size_and_leaves_the_window_unknown(self):
        observed = context_observation({"type": "provider.context", "usedTokens": 12818, "contextWindowTokens": None, "windowUnknown": True},
                                       provider="antigravity", observed_at="2026-12-21T00:00:00Z")
        self.assertEqual((observed["availability"], observed["usedTokens"], observed["contextWindowTokens"], observed["usedPercent"]),
                         ("observed", 12818, None, None))
        windowed = context_observation({"type": "provider.context", "usedTokens": 100, "contextWindowTokens": 400},
                                       provider="claude", observed_at="2026-12-21T00:00:00Z")
        self.assertEqual(windowed["usedPercent"], 25)
        missing = context_observation({"type": "provider.context", "usedTokens": 100, "contextWindowTokens": None},
                                      provider="codex", observed_at="2026-12-21T00:00:00Z")
        self.assertEqual(missing["availability"], "unknown", "a window a provider should report but did not is no observation")
        broken = context_observation({"type": "provider.context", "usedTokens": 100, "contextWindowTokens": 0},
                                     provider="claude", observed_at="2026-12-21T00:00:00Z")
        self.assertEqual((broken["availability"], broken["usedTokens"]), ("unknown", None))


class AntigravityContextTests(unittest.TestCase):
    def test_the_last_response_step_reports_its_prompt_size(self):
        events = AgyEvents(CONVERSATION, terminal=False)
        output = []
        for event in (AGY_INIT, agy_step(1, "DONE", "agent_response", text_delta="PING",
                               usage={"input_tokens": 12598, "output_tokens": 15, "cache_read_tokens": 0}),
                      agy_step(4, "DONE", "agent_response", text_delta="ok",
                               usage={"input_tokens": 2416, "output_tokens": 144, "cache_read_tokens": 10402}),
                      agy_result(**ANSWER)):
            output += events.translate(event)
        context = [item for item in output if item["type"] == "provider.context"]
        self.assertEqual(context, [{"type": "provider.context", "usedTokens": 12818, "contextWindowTokens": None, "windowUnknown": True,
                                    "session_id": CONVERSATION, "source": "antigravity-step-usage"}])

    def test_no_usage_reports_no_context(self):
        events = AgyEvents(CONVERSATION, terminal=False)
        output = [item for event in (AGY_INIT, agy_step(1, "DONE", "agent_response", text_delta="x"), agy_result(**ANSWER))
                  for item in events.translate(event)]
        self.assertFalse([item for item in output if item["type"] == "provider.context"])


AGY_SESSION = {"agy": "agy", "sessionId": CONVERSATION, "projectRoot": "/project", "model": "antigravity/gemini-helium-low"}


class AntigravitySummaryTests(unittest.TestCase):
    def setUp(self):
        self.session = dict(AGY_SESSION)

    def lines(self, *events):
        return [json.dumps(event) for event in events]

    def test_the_summary_turn_is_read_only_and_names_the_focus(self):
        command = agy_control.summary_command(self.session, "keep  the\ncode word")
        self.assertEqual(command[command.index("--conversation") + 1], CONVERSATION)
        self.assertEqual(command[command.index("--mode") + 1], "plan")
        self.assertIn("--disable-slash-commands", command)
        self.assertEqual(command[command.index("--model") + 1], "gemini-helium-low")
        self.assertTrue(command[-1].endswith("Focus the summary on: keep the code word"))
        self.assertNotIn("Focus", agy_control.summary_command(self.session)[-1])

    def test_reads_the_summary_and_its_prompt_size(self):
        summary, used = agy_control.read_summary(self.lines(
            agy_step(3, "DONE", "agent_response", text_delta="ORCHID", usage={"input_tokens": 400, "cache_read_tokens": 12000}),
            agy_result("1. The user asked to remember ORCHID.")), CONVERSATION)
        self.assertEqual((summary, used), ("1. The user asked to remember ORCHID.", 12400))

    def test_failures_are_errors(self):
        for events in ((), (agy_result(status="ERROR"),), (agy_result(conversation="other"),), (agy_result(""),)):
            with self.assertRaises(agy_control.CompactionError):
                agy_control.read_summary(self.lines(*events), CONVERSATION)

    def test_compaction_returns_a_continuation(self):
        completed = subprocess.CompletedProcess([], 0, "\n".join(self.lines(agy_result("gist"))), "")
        with mock.patch.object(agy_control.subprocess, "run", return_value=completed) as run:
            result = agy_control.compact_conversation(self.session, "focus")
        self.assertEqual(run.call_args.kwargs["cwd"], "/project")
        self.assertEqual(result, {"sessionId": None, "continue": True, "summary": "gist", "before": None, "after": None})


class ClaudeAutoCompactionTests(unittest.TestCase):
    def test_compaction_during_a_turn_is_a_context_compaction_row(self):
        session = str(uuid.uuid4())
        events = ClaudeEvents(session)
        events.translate({"type": "system", "subtype": "init", "session_id": session, "model": "claude-opus-5-5"})
        started = events.translate({"type": "system", "subtype": "status", "status": "compacting", "uuid": "u1", "session_id": session})
        ended = events.translate({"type": "system", "subtype": "compact_boundary", "uuid": "u2", "session_id": session,
                                  "compact_metadata": {"trigger": "auto", "pre_tokens": 380000, "post_tokens": 21000}})
        self.assertEqual(started, [{"type": "item.started", "item": {"id": "claude-compaction-u1", "type": "contextCompaction"}}])
        self.assertEqual(ended, [{"type": "item.completed", "item": {"id": "claude-compaction-u1", "type": "contextCompaction",
                                                                      "trigger": "auto"}}])
        self.assertEqual(events.context_tokens, 21000)
        self.assertEqual(events.translate({"type": "system", "subtype": "status", "status": None, "session_id": session}), [])


if __name__ == "__main__":
    unittest.main()
