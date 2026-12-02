"""The automatic provider switch belongs to the plugin and applies to every send (refactoring unit P11, Q1).

The rule tests repeat the extension's characterization "E5 composer settings" (95% until the window resets) and the
extension's switch, so the plugin rule is fixed where it now lives. The send tests drive `exec.py submit/send` with
the worker start patched out: a send on a used-up provider runs on its fallback and says so in the ack and the notice
log; a move to another provider and the send are one command, and a refused send returns the move (K2).
"""
import runtime_test_home  # noqa: F401 - imported for its side effect: isolates the runtime home
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from adapters import catalog
from execution.providers import policy
from storage.errors import ContractError
from tasks.models import affinity, candidates
from tasks.models import settings as model_settings
from test_agent_exec import load_module

NOW = 1_764_547_200_000  # 2026-12-01T00:00:00Z in milliseconds
OBSERVED = ["gpt-6-astra", "gpt-6.1-sol", "gpt-6-luna", "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"]


class ProviderPolicyRuleTests(unittest.TestCase):
    def test_e5_a_provider_counts_as_used_up_at_95_percent_until_its_window_resets(self):
        self.assertEqual(policy.QUOTA_EXHAUSTED_PERCENT, 95)
        exhausted = policy.exhausted_providers({
            "codex": {"reportedAt": NOW, "fiveHourUsedPercent": 95, "fiveHourResetsAt": NOW / 1000 + 60},
            "claude": {"reportedAt": NOW, "weeklyUsedPercent": 94.9},
            "antigravity": {"reportedAt": NOW - 6 * 3600_000, "fiveHourUsedPercent": 100},
        }, NOW)
        self.assertEqual(exhausted, {"codex"}, "under 95% is usable; a report older than its window has refilled")
        self.assertEqual(policy.exhausted_providers({"codex": {"reportedAt": NOW, "weeklyUsedPercent": 99,
                                                               "weeklyResetsAt": NOW / 1000 - 1}}, NOW), set(),
                         "a window past its reset time has refilled")

    def test_every_role_on_a_used_up_provider_moves_to_its_fallback_and_others_keep_their_model(self):
        models = {"main": {"model": "gpt-6-astra", "reasoningEffort": "medium"}, "work": {"model": "claude-opus-5-5"},
                  "explore": {"model": "gpt-6-luna", "reasoningEffort": "medium"}, "designer": {"model": "gpt-6.1-sol"}}
        switched, switches = policy.switch_role_models(models, {"codex"}, OBSERVED, catalog=catalog)
        self.assertEqual(switched["main"], {"model": "claude-opus-5-5", "reasoningEffort": "medium", "fast": False})
        self.assertEqual(switched["explore"]["model"], "claude-haiku-5-5")
        self.assertEqual(switched["work"], {"model": "claude-opus-5-5"}, "a role on a provider with quota left is kept")
        self.assertEqual(switched["designer"], {"model": "gpt-6.1-sol"},
                         "a role without an offered fallback keeps its model and the run reports the refusal")
        self.assertEqual(switches, [{"role": "main", "from": "gpt-6-astra", "to": "claude-opus-5-5", "provider": "codex"},
                                    {"role": "explore", "from": "gpt-6-luna", "to": "claude-haiku-5-5", "provider": "codex"}])
        self.assertEqual(policy.switch_role_models(models, set(), OBSERVED, catalog=catalog), (models, []))
        self.assertIsNone(policy.fallback_model("main", {"codex"}, [], catalog=catalog), "nothing observed, nothing to switch to")

    def test_the_preview_and_the_quota_handoff_use_the_same_table(self):
        preview = policy.provider_fallback_models(OBSERVED, catalog=catalog)
        self.assertEqual(preview["main"]["codex"]["model"], "claude-opus-5-5")
        self.assertEqual(preview["main"]["claude"]["model"], "gpt-6-astra")
        self.assertEqual(preview["direct"], preview["main"], "direct sends use the primary session's fallback")
        self.assertTrue(policy.quota_handoff_allowed([{"trigger": "quota"}, {"trigger": "human"}]))
        self.assertFalse(policy.quota_handoff_allowed([{"trigger": "quota"}, {"trigger": "quota"}]))
        self.assertEqual(policy.quota_handoff_target("work", "claude", set(), OBSERVED, catalog=catalog)["model"], "gpt-6-astra")
        self.assertIsNone(policy.quota_handoff_target("work", "claude", {"codex"}, OBSERVED, catalog=catalog))

    def test_one_model_provider_rule_and_one_role_fallback_table(self):
        import adapters
        for model, provider in (("gpt-6-astra", "codex"), ("claude-opus-5-5", "claude"), ("gemini-4-argon", "antigravity"),
                                ("antigravity/claude-sonnet-5-5-high", "antigravity")):
            self.assertEqual(catalog.provider_of(model), provider)
            self.assertEqual(affinity.provider_of(model), provider)
            self.assertEqual(adapters.provider_for(model), provider)
        self.assertIs(candidates.FALLBACK, catalog.ROLE_FALLBACK)
        self.assertEqual(catalog.vendor_of("antigravity/claude-opus-5-5-high"), "anthropic")
        self.assertEqual(catalog.vendor_of("o4-mini"), "openai")
        for role, items in catalog.FALLBACK_CANDIDATES.items():
            self.assertTrue(items, role)
            self.assertEqual(len({item["model"] for item in items}), len(items), role)

    def test_account_usage_keeps_the_newer_report_and_claude_runs_record_theirs(self):
        with tempfile.TemporaryDirectory() as home:
            from adapters.claude import usage
            usage.record(home, {"type": "provider.rate_limits", "fiveHourUsedPercent": 97.5, "fiveHourResetsAt": 2_000_000_000},
                         reported_at=NOW)
            catalog.record_account_usage(home, "claude", {"fiveHourUsedPercent": 10}, reported_at=NOW - 1)
            self.assertEqual(catalog.account_usage(home)["claude"]["fiveHourUsedPercent"], 97.5, "an older report never wins")
            self.assertIsNone(usage.record(home, {"type": "provider.context"}))
            self.assertIsNone(catalog.record_account_usage(home, "codex", {"fiveHourUsedPercent": 140}), "invalid windows are not stored")


class ProviderPolicySendTests(unittest.TestCase):
    """`runs.submit` applies the policy for every caller: CLI, MCP tools, the conductor queue and the extension."""

    def setUp(self):
        self.runtime = load_module()
        capability = mock.patch.object(self.runtime.native_codex, "inspect_capabilities",
                                       return_value={"submit": {"goal": True}, "send": {"goal": True}, "diagnostic": None})
        capability.start()
        self.addCleanup(capability.stop)
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.root = Path(self._directory.name).resolve()
        binding = self.runtime.runtime_paths.resolve(self.root, create=True)
        self.home, self.runtime_root = binding["home"], Path(binding["runtimeRoot"])
        # Account windows are per runtime home, which this process's tests share.
        accounts = Path(self.home).joinpath(*catalog.ACCOUNT_USAGE)
        accounts.unlink(missing_ok=True)
        self.addCleanup(accounts.unlink, missing_ok=True)
        model_settings.update(self.runtime_root, self.home, {"observedModels": {
            "availability": "provider-catalog-observed", "candidates": [{"id": model} for model in OBSERVED]}})

    def exhaust(self, account):
        catalog.record_account_usage(self.home, account, {"weeklyUsedPercent": 99, "weeklyResetsAt": 4_000_000_000})

    def call(self, argv, new_agent):
        args = self.runtime.parse_args(argv)
        with mock.patch.object(self.runtime, "spawn_worker", return_value=123), \
                mock.patch.object(self.runtime, "emit") as emit, mock.patch("shutil.which", side_effect=lambda name: "/usr/bin/" + Path(name).name):
            self.runtime.submit(args, new_agent)
        ack = emit.call_args.args[0]
        return ack, json.loads(Path(ack["statePath"]).read_text())

    def main(self, agent, *extra):
        return self.call(["submit", "--project-root", str(self.root), "--agent", agent, "--role", "main", "--codex", "/bin/true",
                          "--claude", "/bin/true", "--message", "Answer briefly", "--task-mode", "direct", *extra], True)

    def test_a_send_on_a_used_up_provider_runs_on_the_role_fallback_and_leaves_a_notice(self):
        self.exhaust("claude")
        models = json.dumps({"work": {"model": "claude-opus-5-5", "reasoningEffort": "high"}, "verification": {"model": "gpt-6-astra"}})
        ack, state = self.main("main-switch", "--model", "claude-sonnet-5-5", "--agent-models", models)
        self.assertEqual((state["provider"], state["executionOptions"]["model"]), ("codex", "gpt-6-astra"))
        self.assertEqual(state["executionOptions"]["reasoningEffort"], "medium")
        self.assertEqual(state["executionOptions"]["agentModels"]["work"]["model"], "gpt-6-astra")
        self.assertEqual(state["executionOptions"]["agentModels"]["verification"], {"model": "gpt-6-astra"})
        self.assertEqual(ack["providerSwitch"]["exhaustedProviders"], ["claude"])
        self.assertEqual([(item["role"], item["to"]) for item in ack["providerSwitch"]["switches"]],
                         [("main", "gpt-6-astra"), ("work", "gpt-6-astra")])
        notices = policy.notices(self.runtime_root)
        self.assertEqual((len(notices), notices[0]["runId"], notices[0]["agentId"]), (1, state["runId"], "main-switch"),
                         "the switch is told off-screen too")

    def test_without_a_used_up_provider_the_send_is_unchanged(self):
        ack, state = self.main("main-plain", "--model", "claude-sonnet-5-5")
        self.assertEqual((state["provider"], state["executionOptions"]["model"]), ("claude", "claude-sonnet-5-5"))
        self.assertNotIn("providerSwitch", ack)
        self.assertEqual(policy.notices(self.runtime_root), [])

    def session(self, agent):
        policy_value = runtime_test_home.policy("danger-full-access")
        self.runtime.atomic_write_json(self.runtime.agent_directory(self.root, agent, create=True) / "session.json", dict(
            agentId=agent, role="main", projectRoot=str(self.root), sessionId="thread-old", provider="claude",
            model="claude-opus-5-5", reasoningEffort="high", fast=False, executionPolicy=policy_value,
            humanApprovalPolicy="bypass", maxAttempts=1, sandbox=policy_value["sandboxPolicy"]["type"]))

    def send(self, agent, *extra):
        return self.call(["send", "--project-root", str(self.root), "--agent", agent, "--message", "Continue",
                          "--codex", "/bin/true", *extra], False)

    def test_a_provider_move_and_the_send_are_one_command(self):
        self.session("main-move")
        with self.assertRaises(ContractError) as refused:
            self.send("main-move", "--model", "gpt-6-astra")
        self.assertEqual(refused.exception.code, "provider_session_mismatch", "without the move reference nothing moves")
        ack, state = self.send("main-move", "--model", "gpt-6-astra", "--provider-move-reference", "message:test")
        self.assertEqual((state["provider"], ack["providerSwitch"]["migration"]["fromProvider"]), ("codex", "claude"))
        session = self.runtime.load_session(self.root, "main-move")
        self.assertEqual((session["provider"], session["providerHistory"][0]["fromSessionId"]), ("codex", "thread-old"))

    def test_a_refused_send_returns_the_move(self):
        self.session("main-refused")
        with mock.patch("runs.submit._accept_run", side_effect=ContractError("request_invalid", "refused")), \
                self.assertRaises(ContractError):
            self.send("main-refused", "--model", "gpt-6-astra", "--provider-move-reference", "message:test")
        session = self.runtime.load_session(self.root, "main-refused")
        self.assertEqual((session["provider"], session["sessionId"], session["model"]), ("claude", "thread-old", "claude-opus-5-5"))
        self.assertNotIn("pendingMigration", session)
        self.assertEqual(session.get("providerHistory"), [])

    def test_a_main_conversation_on_a_used_up_provider_moves_automatically(self):
        self.session("main-auto")
        self.exhaust("claude")
        ack, state = self.send("main-auto")
        self.assertEqual((state["provider"], state["executionOptions"]["model"]), ("codex", "gpt-6-astra"))
        self.assertEqual(ack["providerSwitch"]["migration"]["authorizationReference"], policy.AUTHORIZATION)


if __name__ == "__main__":
    unittest.main()
