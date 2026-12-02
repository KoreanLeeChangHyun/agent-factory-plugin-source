import runtime_test_home  # noqa: F401 - imported for its side effect: isolates the runtime home
import domain_fixtures  # Workers are placed in a domain before dispatch.
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_agent_exec import load_module
from tasks.models import candidates as model_candidates


CANDIDATES = {"work": {"model": "gpt-6-astra", "reasoningEffort": "high", "fast": False, "selection": "conductor", "candidates": [
    {"model": "gpt-6-astra", "reasoningEffort": "high", "fast": False},
    {"model": "gpt-6.1-sol", "reasoningEffort": "medium", "fast": True}]},
    "verification": {"model": "claude-opus-5-5", "reasoningEffort": "high"}}


class CandidateResolutionTests(unittest.TestCase):
    """Registered role candidates: Main chooses with a reason, a fixed model stays, an explicit model always wins."""

    def test_settings_are_validated_and_kept_per_candidate(self):
        self.assertEqual(model_candidates.validate(CANDIDATES)["work"]["candidates"][1], {"model": "gpt-6.1-sol", "reasoningEffort": "medium", "fast": True})
        for invalid in ({"work": {"candidates": [{"reasoningEffort": "high"}]}}, {"work": {"selection": "random"}},
                        {"work": {"candidates": [{"model": "a"}, {"model": "a"}]}}, {"work": {"candidates": [{"model": "a", "imageGeneration": "maybe"}]}},
                        {"work": {"model": "a", "rank": 1}}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                model_candidates.validate(invalid)
        # Chat inference rows pass unchanged; they are not delegated roles.
        self.assertEqual(model_candidates.validate({"router": {"model": "gpt-6-luna"}})["router"], {"model": "gpt-6-luna"})

    def test_conductor_choice_keeps_the_candidates_own_effort_and_fast(self):
        record = model_candidates.resolve(CANDIDATES, "work", explicit={"model": "gpt-6.1-sol"}, reason="small focused change")
        self.assertEqual((record["source"], record["selected"], record["reason"], record["inCandidates"]),
                         ("explicit", {"model": "gpt-6.1-sol", "reasoningEffort": "medium", "fast": True}, "small focused change", True))
        with self.assertRaises(ValueError):
            model_candidates.resolve(CANDIDATES, "work", explicit={"model": "gpt-6.1-sol"})
        # Explorer and Scribe follow the Worker, then the Expert, as in the host's role settings.
        self.assertEqual(model_candidates.resolve(CANDIDATES, "explore", explicit={"model": "gpt-6-astra"}, reason="fit")["settingRole"], "work")

    def test_explicit_model_wins_and_unchosen_candidates_fall_back_to_the_first(self):
        named = model_candidates.resolve(CANDIDATES, "work", explicit={"model": "claude-fable-5-1", "reasoningEffort": "low"})
        self.assertEqual((named["source"], named["inCandidates"], named["selected"]), ("explicit", False, {"model": "claude-fable-5-1", "reasoningEffort": "low"}))
        self.assertTrue(named["warnings"])
        unchosen = model_candidates.resolve(CANDIDATES, "work")
        self.assertEqual((unchosen["source"], unchosen["selected"]["model"]), ("first-candidate", "gpt-6-astra"))
        fixed = model_candidates.resolve(CANDIDATES, "verification")
        self.assertEqual((fixed["source"], fixed["selection"], fixed["selected"]), ("human-fixed", "fixed", {"model": "claude-opus-5-5", "reasoningEffort": "high"}))
        # A role with candidates but a fixed selection keeps its own model; Main's unrelated reason is recorded only.
        pinned = {"work": {**CANDIDATES["work"], "selection": "fixed", "model": "gpt-6.1-sol", "reasoningEffort": "medium", "fast": True}}
        self.assertEqual(model_candidates.resolve(pinned, "work")["selected"], {"model": "gpt-6.1-sol", "reasoningEffort": "medium", "fast": True})
        self.assertIsNone(model_candidates.resolve({}, "work"))
        self.assertIsNone(model_candidates.resolve({"work": {"candidates": []}}, "work"))

    def test_image_tool_availability_is_never_inferred_from_a_provider(self):
        record = model_candidates.resolve(CANDIDATES, "work", explicit={"model": "gpt-6.1-sol"}, reason="needs a raster image", image_need="image-tool")
        self.assertEqual((record["imageNeed"], record["imageTool"]), ("image-tool", "unconfirmed"))
        drawing = model_candidates.resolve(CANDIDATES, "work", explicit={"model": "gpt-6.1-sol"}, reason="SVG icon in code", image_need="code-drawing")
        self.assertNotIn("imageTool", drawing)
        confirmed = {"work": {"selection": "conductor", "candidates": [{"model": "a", "imageGeneration": "confirmed"}, {"model": "b"}]}}
        self.assertEqual(model_candidates.resolve(confirmed, "work", explicit={"model": "a"}, reason="image", image_need="image-tool")["imageTool"], "confirmed")


class CandidateLoopTests(unittest.TestCase):
    """The settings captured with the Main run reach loop start, its dispatch and the stored selection record."""

    def setUp(self):
        self.runtime = load_module()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.binding = self.runtime.runtime_paths.resolve(self.root, create=True)
        domain_fixtures.place_workers(self.root, ("worker-choice", "worker-reasonless", "worker-default", "worker-named", "worker-legacy"))
        self.parent_path = self.runtime.agent_directory(self.root, "main-models", create=True) / "runs" / "run-main" / "state.json"
        env = mock.patch.dict(os.environ, {"AGENT_FACTORY_PARENT_STATE": str(self.parent_path)})
        env.start()
        self.addCleanup(env.stop)
        session = mock.patch.object(self.runtime, "load_session", return_value={"conversationId": "conversation-one"})
        session.start()
        self.addCleanup(session.stop)
        self.request = self.root / "request.md"
        self.request.write_text("Change the settings layout\n", encoding="utf-8")

    def capture(self, models):
        """The Human-facing host passes --agent-models; exec.py stores the validated value with the Main run."""
        args = self.runtime.parse_args(["submit", "--project-root", str(self.root), "--agent", "main-models", "--role", "main",
                                        "--codex", "/bin/true", "--message", "hi", "--agent-models", json.dumps(models)])
        with mock.patch.dict(os.environ):
            os.environ.pop("AGENT_FACTORY_PARENT_STATE", None)  # The Human-facing host runs Main, not a managed parent.
            options = self.runtime.requested_execution(args)
        self.runtime.atomic_write_json(self.parent_path, {"agentId": "main-models", "runId": "run-main", "role": "main", "status": "running",
            "conversationId": "conversation-one", "runtimeBinding": self.binding, "executionOptions": options})
        return options

    def start(self, worker, extra=()):
        from test_agent_loop import load_modules, FakeRuntime
        _, loop = load_modules()
        loop.runs = self.runtime
        fake = FakeRuntime(self.root, self.runtime)
        args = loop.build_parser().parse_args(["start", "--project-root", str(self.root), "--work-agent", worker, "--task-mode", "work",
                                               "--request-file", str(self.request), "--codex", "/bin/true", *extra])
        policy = {"schemaVersion": 1, "sandboxPolicy": {"type": "danger-full-access", "network_access": True}, "approvalPolicy": "never"}
        with mock.patch.object(loop, "AgentRuntime", return_value=fake), \
                mock.patch.object(self.runtime, "resolve_execution_policy", return_value=policy):
            accepted = loop.start_loop(args)
        return self.runtime.safe_read_json(Path(accepted["statePath"])), fake

    def test_host_settings_are_captured_only_from_the_human_facing_host(self):
        self.assertEqual(self.capture(CANDIDATES)["agentModels"]["work"]["selection"], "conductor")
        args = self.runtime.parse_args(["submit", "--project-root", str(self.root), "--agent", "main-models", "--role", "main",
                                        "--codex", "/bin/true", "--message", "hi", "--agent-models", json.dumps({"work": {"selection": "x"}})])
        with mock.patch.dict(os.environ), self.assertRaises(self.runtime.ContractError) as raised:
            os.environ.pop("AGENT_FACTORY_PARENT_STATE", None)
            self.runtime.requested_execution(args)
        self.assertEqual(raised.exception.code, "agent_models_invalid")
        with mock.patch.dict(os.environ, {self.runtime.execution_policy.PARENT_STATE_ENV: str(self.parent_path)}), \
                self.assertRaises(self.runtime.ContractError) as raised:
            self.runtime.requested_execution(self.runtime.parse_args(["submit", "--project-root", str(self.root), "--agent", "work-x", "--role", "work",
                "--codex", "/bin/true", "--message", "hi", "--agent-models", json.dumps(CANDIDATES)]))
        self.assertEqual(raised.exception.code, "agent_models_invalid")

    def test_main_choice_reaches_the_dispatch_with_its_reason_and_candidate_settings(self):
        self.capture(CANDIDATES)
        state, fake = self.start("worker-choice", ["--work-model", "gpt-6.1-sol", "--work-model-reason", "bounded layout fix; the lighter candidate fits"])
        selection = state["execution"]["modelSelection"]["work"]
        self.assertEqual((selection["source"], selection["selected"]["model"], selection["reason"]),
                         ("explicit", "gpt-6.1-sol", "bounded layout fix; the lighter candidate fits"))
        self.assertEqual([item["model"] for item in selection["candidates"]], ["gpt-6-astra", "gpt-6.1-sol"])
        self.assertEqual(state["execution"]["agentModels"]["work"], {"model": "gpt-6.1-sol", "reasoningEffort": "medium", "fast": True})
        self.assertEqual(fake.dispatches[0]["execution"]["agentModels"]["work"]["model"], "gpt-6.1-sol")

    def test_a_choice_among_candidates_needs_a_reason_and_no_choice_applies_the_first(self):
        self.capture(CANDIDATES)
        with self.assertRaises(self.runtime.ContractError) as raised:
            self.start("worker-reasonless", ["--work-model", "gpt-6.1-sol"])
        self.assertEqual(raised.exception.code, "model_choice_invalid")
        state, _ = self.start("worker-default")
        self.assertEqual(state["execution"]["modelSelection"]["work"]["source"], "first-candidate")
        self.assertEqual(state["execution"]["agentModels"]["work"], {"model": "gpt-6-astra", "reasoningEffort": "high", "fast": False})

    def test_explicit_model_wins_and_no_captured_settings_keep_the_old_behavior(self):
        self.capture(CANDIDATES)
        state, _ = self.start("worker-named", ["--work-model", "claude-fable-5-1"])
        self.assertEqual((state["execution"]["modelSelection"]["work"]["source"], state["execution"]["agentModels"]["work"]["model"]),
                         ("explicit", "claude-fable-5-1"))
        self.capture({})
        state, _ = self.start("worker-legacy")
        self.assertNotIn("modelSelection", state["execution"])
        self.assertEqual(state["execution"]["agentModels"]["work"], {})


if __name__ == "__main__":
    unittest.main()
