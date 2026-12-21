"""Usage accounting must not charge restored history or repeated notifications."""
import runtime_test_home  # noqa: F401 - imported for its side effect: isolates the runtime home
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from native_fixtures import native_fixture, runtime
from execution.usage import (SessionCost, UsageAccumulator, record_attempt, compare_orchestration,
                             context_observation, fresh_context_percent, sum_runs, dispatched_usage)
from execution.conversation import usage_report


def native_event(total, last, **extra):
    def count(n):
        return dict(inputTokens=n, cachedInputTokens=n // 2, outputTokens=n // 10,
                    reasoningOutputTokens=n // 20)
    return {"type": "token.usage", "tokenUsage": {"total": count(total), "last": count(last)}, **extra}


class TokenUsageTests(unittest.TestCase):
    def test_context_observation_requires_fresh_matching_session_and_turn(self):
        event = {"type": "provider.context", "usedTokens": 800, "contextWindowTokens": 1000,
                 "session_id": "thread", "turn_id": "turn", "estimated": True,
                 "source": "thread/tokenUsage/updated"}
        at = "2026-10-07T18:00:00+00:00"
        observation = context_observation(event, provider="codex", observed_at=at)
        def percent(**changes):
            return fresh_context_percent(observation, **{
                "now": at, "max_age_seconds": 30, "session_id": "thread", "turn_id": "turn", **changes})
        self.assertEqual(percent(), 80)
        self.assertIsNone(percent(now="2026-10-07T18:00:31+00:00"))
        self.assertIsNone(percent(now="2026-10-07T17:59:59+00:00"))
        self.assertIsNone(percent(session_id="other"))
        self.assertIsNone(percent(turn_id="next"))
        self.assertIsNone(percent(max_age_seconds=0))
        self.assertTrue(observation["estimated"])
        self.assertIsNone(observation["providerVersion"])
        for value in (None, 0, -1, True):
            unknown = context_observation({**event, "contextWindowTokens": value}, provider="codex", observed_at=at)
            self.assertEqual(unknown["availability"], "unknown")
            self.assertIsNone(unknown["usedPercent"])

    def test_comparison_keeps_subsets_retries_and_unknown_observations_separate(self):
        states = {
            'main.json': {'agentId': 'main', 'runId': 'one', 'role': 'main', 'attempt': 2,
                          'tokenUsage': dict(inputTokens=100, outputTokens=20, cachedInputTokens=40, reasoningOutputTokens=10),
                          'usageAttempts': {'1': {'inputTokens': 60}, '2': {'inputTokens': 40}}},
            'work.json': {'agentId': 'worker', 'runId': 'one', 'role': 'work'}
        }
        arm = {'messages': ['한글😀'], 'runStatePaths': list(states), 'detailReads': [{'runId': 'one', 'reason': 'constraint'}]}
        document = {'schemaVersion': 1, 'cases': [{'id': 'dependent', 'input': 'same', 'completionCriteria': 'same result',
                    'before': arm, 'after': {**arm, 'messages': ['한글😀', 'more']}}]}
        result = compare_orchestration(document, lambda path: states[str(path)])['cases'][0]
        self.assertEqual(result['before']['reportedModelUsageByRole']['main']['inputTokens'], 100)
        self.assertEqual(result['before']['reportedModelUsageByRole']['main']['outputTokens'], 20)
        self.assertIsNone(result['before']['reportedModelUsageByRole']['work']['inputTokens'])
        self.assertEqual(result['before']['runs'][0]['retryCount'], 1)
        self.assertEqual(result['staticUtf8ByteDifference'], 4)
        self.assertIsNone(result['modelTokenSavingsPercent'])
        self.assertIsNone(result['after']['quality'])
        arm['runStatePaths'].append('main.json')
        with self.assertRaises(runtime.ContractError):
            compare_orchestration(document, lambda path: states[str(path)])

    def test_resume_deduplicates_totals_and_counts_only_current_usage(self):
        usage = UsageAccumulator()
        self.assertTrue(usage.observe(native_event(1100, 100)))
        self.assertFalse(usage.observe(native_event(1100, 100)))
        self.assertTrue(usage.observe(native_event(1350, 250)))
        # A delayed replay must not look like a counter reset and get charged again.
        self.assertFalse(usage.observe(native_event(1100, 100)))
        self.assertEqual(usage.snapshot()["counterDiscontinuities"], 0)
        result = usage.snapshot()
        self.assertEqual(result["inputTokens"], 350)
        self.assertEqual(result["cachedInputTokens"], 175)
        self.assertEqual(result["outputTokens"], 35)
        self.assertEqual(result["reports"], 2)

    def test_old_replays_after_many_reports_are_not_counted_again(self):
        usage = UsageAccumulator()
        first = native_event(1100, 100)
        usage.observe(first)
        for index in range(1, 301):
            usage.observe(native_event(1100 + index * 100, 100))
        before = usage.snapshot()
        self.assertFalse(usage.observe(first))
        self.assertEqual(usage.snapshot(), before)

    def test_counter_reset_does_not_subtract_usage(self):
        usage = UsageAccumulator()
        usage.observe(native_event(1100, 100))
        usage.observe(native_event(200, 200))
        self.assertEqual(usage.snapshot()["inputTokens"], 300)
        self.assertEqual(usage.snapshot()["counterDiscontinuities"], 1)
        # The same totals in another turn can be a genuine reset, not a replay.
        usage.observe(native_event(1100, 100, turn_id="next"))
        self.assertTrue(usage.observe(native_event(200, 200, turn_id="next")))

    def test_cli_optional_counters_are_unknown_and_identified_turns_are_unique(self):
        usage = UsageAccumulator()
        event = {"type": "turn.completed", "turn_id": "one", "usage": {"input_tokens": 100, "output_tokens": 20}}
        self.assertTrue(usage.observe(event))
        self.assertFalse(usage.observe(event))
        self.assertIsNone(usage.snapshot()["cachedInputTokens"])
        self.assertIsNone(usage.snapshot()["reasoningOutputTokens"])
        self.assertEqual(usage.snapshot()["outputTokens"], 20)

    def test_malformed_and_missing_reports_do_not_become_zero_usage(self):
        usage = UsageAccumulator()
        for value in (None, [], {}, {"input_tokens": True, "output_tokens": 3},
                      {"input_tokens": -1, "output_tokens": 3},
                      {"input_tokens": 1, "cached_input_tokens": 2, "output_tokens": 3}):
            self.assertFalse(usage.observe({"type": "turn.completed", "usage": value}))
        self.assertEqual(usage.snapshot()["coverage"], "unavailable")
        self.assertIsNone(usage.snapshot()["inputTokens"])
        self.assertFalse(usage.observe(native_event(100, 200)))

    def test_attempt_snapshots_replace_not_add_and_remain_public(self):
        state = {"role": "main"}
        usage = UsageAccumulator()
        usage.observe(native_event(100, 100))
        record_attempt(state, 1, usage.snapshot())
        record_attempt(state, 1, usage.snapshot())
        record_attempt(state, 2, usage.snapshot())
        self.assertEqual(runtime.public_state(state)["tokenUsage"]["inputTokens"], 200)
        record_attempt(state, 3, UsageAccumulator().snapshot())
        self.assertIsNone(state["tokenUsage"]["inputTokens"])
        self.assertEqual(state["usageAttempts"]["1"]["inputTokens"], 100)

    def test_session_cost_takes_the_run_share_of_the_session_total(self):
        def cost(total, session="s1"):
            return {"type": "provider.cost", "session_id": session, "sessionCostUsd": total, "costBasis": "list"}
        # A session this attempt created starts at zero; later reports in the same process add their difference.
        fresh = UsageAccumulator(SessionCost(new_session=True))
        self.assertTrue(fresh.observe(cost(0.5)))
        self.assertTrue(fresh.observe(cost(0.75)))
        self.assertEqual(fresh.snapshot()["costUsd"], 0.75)
        self.assertEqual(fresh.cost.record(), {"sessionId": "s1", "sessionCostUsd": 0.75})
        # A resumed session subtracts the total its previous run left on the session file.
        resumed = UsageAccumulator(SessionCost({"sessionId": "s1", "sessionCostUsd": 0.75}))
        resumed.observe(cost(1.0))
        self.assertEqual(resumed.snapshot()["costUsd"], 0.25)
        # No baseline for a resumed session, another session's baseline, or a total that went down: unknown, not the total.
        for baseline, total in ((None, 1.0), ({"sessionId": "other", "sessionCostUsd": 0.1}, 1.0),
                                ({"sessionId": "s1", "sessionCostUsd": 2.0}, 1.0)):
            unknown = UsageAccumulator(SessionCost(baseline))
            self.assertTrue(unknown.observe(cost(total)))
            self.assertIsNone(unknown.snapshot()["costUsd"])
            self.assertEqual(unknown.snapshot()["costReports"], 1)
        for malformed in (cost(-1), cost(True), cost("1"), cost(1, session=None)):
            self.assertFalse(UsageAccumulator().observe(malformed))
        # A provider without cost reports reports none: unknown, never zero.
        silent = UsageAccumulator()
        silent.observe({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 2}})
        self.assertIsNone(silent.snapshot()["costUsd"])
        self.assertEqual(silent.snapshot()["costReports"], 0)
        self.assertIsNone(silent.snapshot()["cacheWriteInputTokens"])

    def test_attempts_and_runs_sum_cost_and_cache_writes(self):
        first = UsageAccumulator(SessionCost(new_session=True))
        first.observe({"type": "turn.completed", "turn_id": "a", "usage": {"input_tokens": 100, "cached_input_tokens": 80,
                       "output_tokens": 10, "cache_write_input_tokens": 15}})
        first.observe({"type": "provider.cost", "session_id": "s", "sessionCostUsd": 0.2})
        state = {}
        record_attempt(state, 1, first.snapshot())
        self.assertEqual(state["tokenUsage"]["costUsd"], 0.2)
        self.assertEqual(state["tokenUsage"]["cacheWriteInputTokens"], 15)
        # An attempt snapshot from before cost existed leaves the run's cost unknown.
        record_attempt(state, 2, {key: value for key, value in first.snapshot().items() if key not in ("costUsd", "cacheWriteInputTokens")})
        self.assertIsNone(state["tokenUsage"]["costUsd"])
        claude = {"reports": 1, "inputTokens": 100, "cachedInputTokens": 80, "outputTokens": 10, "reasoningOutputTokens": None,
                  "cacheWriteInputTokens": 15, "costUsd": 0.2, "costBasis": "list"}
        codex = {"reports": 2, "inputTokens": 50, "cachedInputTokens": 0, "outputTokens": 5, "reasoningOutputTokens": 1,
                 "cacheWriteInputTokens": None, "costUsd": None}
        total = sum_runs([claude, codex, None, {"reports": 0}])
        self.assertEqual((total["runs"], total["unreportedRuns"]), (2, 2))
        self.assertEqual((total["inputTokens"], total["outputTokens"], total["cachedInputTokens"]), (150, 15, 80))
        self.assertIsNone(total["reasoningOutputTokens"])
        self.assertIsNone(total["cacheWriteInputTokens"])
        self.assertEqual((total["costUsd"], total["costUnknownRuns"], total["costBasis"]), (0.2, 1, "list"))
        self.assertIsNone(sum_runs([codex])["costUsd"])
        self.assertIsNone(sum_runs([])["inputTokens"])
        loop = {"dispatchHistory": [{"agentId": "w", "runId": "r1"}, {"agentId": "w", "runId": "r1"},
                                    {"agentId": "v", "runId": "r2"}, {"agentId": "w", "runId": "gone"}]}
        runs = {("w", "r1"): {"tokenUsage": claude}, ("v", "r2"): {"tokenUsage": codex}}
        def find(agent, run):  # A deleted run's state file is missing, as `find_run` reads it.
            if (agent, run) not in runs:
                raise FileNotFoundError(run)
            return runs[(agent, run)]
        self.assertEqual(dispatched_usage(loop, find), [claude, codex, None])

    def test_conversation_usage_reports_answers_helpers_and_total(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            agents = root / "agents"
            def run(agent, run_id, conversation, usage, provider="claude"):
                path = agents / agent / "runs" / run_id / "state.json"
                path.parent.mkdir(parents=True)
                state = {"agentId": agent, "runId": run_id, "conversationId": conversation, "statePath": str(path),
                         "provider": provider, "tokenUsage": usage}
                path.write_text(json.dumps(state))
                return state
            usage = {"reports": 1, "inputTokens": 100, "cachedInputTokens": 50, "outputTokens": 10, "reasoningOutputTokens": None,
                     "cacheWriteInputTokens": 5, "costUsd": 0.1, "costReports": 1, "costBasis": "list"}
            owner = run("main-a", "run-1", "c2", usage)
            run("main-a", "run-0", "c1", usage)
            helper = run("work-b", "run-2", None, {**usage, "costUsd": None, "cacheWriteInputTokens": None}, "codex")
            loop = agents / "work-b" / "loops" / "loop-1" / "state.json"
            loop.parent.mkdir(parents=True)
            loop.write_text(json.dumps({"loopId": "loop-1", "parentStatePath": owner["statePath"],
                                        "dispatchHistory": [{"agentId": "work-b", "runId": "run-2"}]}))
            states = {(state["agentId"], state["runId"]): state for state in (owner, helper)}
            fake = type("Runtime", (), {
                "ContractError": runtime.ContractError, "AGENT_ID": runtime.AGENT_ID,
                "resolve_project_root": staticmethod(lambda value: root),
                "validate_id": staticmethod(runtime.validate_id),
                "session_file": staticmethod(lambda _root, _agent: root / "session.json"),
                "safe_read_json": staticmethod(lambda path: json.loads(Path(path).read_text())),
                "iter_run_states": staticmethod(lambda _root, agent: [json.loads(path.read_text())
                                                for path in sorted((agents / agent / "runs").glob("*/state.json"))]),
                "agent_root": staticmethod(lambda _root, create=False: agents),
                "find_run": staticmethod(lambda _root, agent, run_id: states[(agent, run_id)])})
            (root / "session.json").write_text(json.dumps({"conversationId": "c2"}))
            document = usage_report.report(fake, type("Args", (), {"project_root": str(root), "agent": "main-a", "conversation": None}))
            self.assertEqual(list(document["answers"]), ["run-1"])
            self.assertEqual(document["answers"]["run-1"]["costUsd"], 0.1)
            self.assertEqual(document["answers"]["run-1"]["provider"], "claude")
            self.assertEqual(document["helpers"]["work-b/loop-1"]["costUnknownRuns"], 1)
            self.assertIsNone(document["helpers"]["work-b/loop-1"]["costUsd"])
            self.assertEqual((document["total"]["inputTokens"], document["total"]["costUsd"], document["total"]["costUnknownRuns"]),
                             (200, 0.1, 1))

    def test_native_bridge_forwards_current_turn_usage_only(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()) as output:
            bridge, rpc, _ = native_fixture(Path(directory), goal=False)
            def notification(thread, turn):
                usage = native_event(1100, 100)["tokenUsage"]
                usage["last"]["totalTokens"] = 110
                usage["modelContextWindow"] = 1000
                return {"method": "thread/tokenUsage/updated", "params": {
                    "threadId": thread, "turnId": turn, "tokenUsage": usage}}
            rpc.events[1:1] = [notification("other", "turn-0"), notification("thread-exact", "old-turn"),
                               notification("thread-exact", "turn-0")]
            bridge.run("bounded request")
            events = [json.loads(line) for line in output.getvalue().splitlines()]
            reports = [event for event in events if event["type"] == "token.usage"]
            self.assertEqual(len(reports), 1)
            self.assertEqual(reports[0]["turn_id"], "turn-0")
            contexts = [event for event in events if event["type"] == "provider.context"]
            self.assertEqual(len(contexts), 1)
            self.assertEqual(contexts[0]["usedTokens"], 110)
            self.assertEqual(contexts[0]["contextWindowTokens"], 1000)
            self.assertEqual(contexts[0]["session_id"], "thread-exact")
