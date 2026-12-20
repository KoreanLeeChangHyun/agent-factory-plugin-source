"""Output styles, side questions and recaps for every provider (design-main-chat 31)."""
import runtime_test_home  # noqa: F401  Isolate all runtime subprocesses from the real home.
import json
import os
import subprocess
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest import mock

from native_fixtures import runtime
from adapters import side_questions as provider_side
from adapters.claude import command as claude_command
from adapters.claude.policy import settings_arguments
from execution import requests as execution_requests
from execution.context import output_styles
from execution.conversation import side_questions
from storage.errors import ContractError


def completed(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


class OutputStyleTests(unittest.TestCase):
    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        base = Path(self._directory.name).resolve()
        self.root, self.home = base / "project", base / "home"
        (self.root / ".git").mkdir(parents=True)
        self.working = self.root / "packages" / "app"
        self.working.mkdir(parents=True)

    def tearDown(self):
        self._directory.cleanup()

    def style(self, folder, name, text):
        path = folder / ".claude" / "output-styles" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_lists_claude_code_styles_with_the_closest_custom_style_winning(self):
        self.style(self.root, "pirate.md", "---\nname: Pirate\ndescription: Root pirate\n---\nSay arr.")
        self.style(self.working, "pirate.md", "---\nname: Pirate\ndescription: Close pirate\nkeep-coding-instructions: true\n---\nSay ahoy.")
        self.style(self.home, "terse.md", "Be terse.")
        self.style(self.home, "broken.md", "---\nname: [unclosed\n")
        items = output_styles.styles(self.root, self.working, self.home)
        names = [item["name"] for item in items]
        self.assertEqual(names[:5], ["default", "Proactive", "Concise", "Explanatory", "Learning"])
        pirate = next(item for item in items if item["name"] == "Pirate")
        self.assertEqual((pirate["description"], pirate["source"], pirate["keepCodingInstructions"]), ("Close pirate", "project", True))
        terse = next(item for item in items if item["name"] == "terse")
        self.assertEqual((terse["source"], terse["keepCodingInstructions"]), ("user", False), "the file name names a style without frontmatter")
        self.assertIn("broken", names, "a broken frontmatter loads under the file name")
        self.assertEqual(output_styles.find("pIrAtE", self.root, self.working, self.home)["body"], "Say ahoy.")

    def test_the_default_follows_claude_settings_in_claude_order(self):
        self.assertEqual(output_styles.default_style(self.root, self.home), "default")
        (self.home / ".claude").mkdir(parents=True)
        (self.home / ".claude" / "settings.json").write_text('{"outputStyle": "Concise"}', encoding="utf-8")
        self.assertEqual(output_styles.default_style(self.root, self.home), "Concise")
        (self.root / ".claude").mkdir(exist_ok=True)
        (self.root / ".claude" / "settings.local.json").write_text('{"outputStyle": "Learning", "awaySummaryEnabled": false}', encoding="utf-8")
        self.assertEqual(output_styles.default_style(self.root, self.home), "Learning")
        capability = output_styles.capability("codex", self.root, self.working, self.home)
        self.assertEqual(capability["outputStyles"]["application"], "prompt")
        self.assertIn("reason", capability["outputStyles"])
        self.assertEqual(capability["sessionRecap"], {"supported": True, "auto": False})
        self.assertNotIn("body", json.dumps(capability["outputStyles"]["items"]))
        self.assertEqual(output_styles.capability("claude", self.root, home=self.home)["outputStyles"]["application"], "native")

    def test_codex_and_antigravity_get_the_style_instructions_after_the_request(self):
        self.style(self.root, "pirate.md", "---\nname: Pirate\n---\nAlways start with Arr!")
        block = output_styles.prompt_block("Pirate", self.root, self.root, self.home)
        self.assertIn('<agent-factory-output-style name="Pirate">', block)
        self.assertIn("Always start with Arr!", block)
        self.assertIn("★ Insight", output_styles.prompt_block("explanatory", self.root, home=self.home))
        self.assertIn("TODO(human)", output_styles.prompt_block("Learning", self.root, home=self.home))
        self.assertEqual(output_styles.prompt_block("default", self.root, home=self.home), "")
        self.assertEqual(output_styles.prompt_block("missing", self.root, home=self.home), "")
        self.assertEqual(output_styles.prompt_block(None, self.root, home=self.home), "", "no choice and no setting is Default")

    def test_claude_applies_the_style_itself_in_its_one_settings_payload(self):
        settings = json.loads(settings_arguments(fast=False, output_style="Explanatory")[1])
        self.assertEqual(settings["outputStyle"], "Explanatory")
        self.assertNotIn("outputStyle", json.loads(settings_arguments()[1]), "a chat without a choice keeps Claude's own setting")
        self.assertIn("output_style=style", Path(claude_command.__file__).read_text(encoding="utf-8"), "runs pass the chat's style")

    def test_a_helper_inherits_its_single_s_style_and_cannot_choose_another(self):
        parent = Path(self._directory.name) / "parent-state.json"
        parent.write_text(json.dumps({"executionOptions": {"outputStyle": "Learning"}}), encoding="utf-8")
        args = Namespace(output_style=None, permission_mode=None)
        self.assertNotIn("outputStyle", execution_requests.requested_execution(runtime, args))
        self.assertEqual(execution_requests.requested_execution(runtime, Namespace(output_style="Concise"))["outputStyle"], "Concise")
        with self.assertRaises(ContractError):
            execution_requests.requested_execution(runtime, Namespace(output_style="bad/name"))
        with mock.patch.dict(os.environ, {runtime.execution_policy.PARENT_STATE_ENV: str(parent)}):
            self.assertEqual(execution_requests.requested_execution(runtime, args)["outputStyle"], "Learning")
            with self.assertRaises(ContractError) as error:
                execution_requests.requested_execution(runtime, Namespace(output_style="Concise"))
        self.assertEqual(error.exception.code, "output_style_invalid")


SESSION = {"projectRoot": "/project", "claude": "claude", "codex": "codex", "agy": "agy", "model": "model-one"}


class ProviderSideQuestionTests(unittest.TestCase):
    session = SESSION

    def test_claude_forks_its_session_without_saving_it_or_tools(self):
        with mock.patch.object(provider_side.subprocess, "run", return_value=completed('{"result": "mango", "is_error": false}\n')) as run:
            answer = provider_side.answer("claude", {**self.session, "sessionId": "s-1"}, "Q?", "unused")
        mode = provider_side.mode("claude", {**self.session, "sessionId": "s-1"})
        command = run.call_args.args[0]
        self.assertEqual((mode, answer), ("fork", "mango"))
        for flag in ("--resume", "--fork-session", "--no-session-persistence"):
            self.assertIn(flag, command)
        self.assertEqual(command[command.index("--tools") + 1], "", "no tools")
        self.assertEqual(command[-2:], ["--", "Q?"], "the conversation is the forked session, not text")

    def test_a_claude_session_without_conversation_gets_the_text(self):
        with mock.patch.object(provider_side.subprocess, "run", return_value=completed('{"result": "ok"}')) as run:
            provider_side.answer("claude", self.session, "Q?", "History\n")
        self.assertNotIn("--resume", run.call_args.args[0])
        self.assertEqual(run.call_args.args[0][-1], "History\nQ?")
        self.assertEqual(provider_side.mode("claude", self.session), "transcript")

    def test_codex_answers_once_in_an_ephemeral_read_only_exec(self):
        stream = "\n".join([json.dumps({"type": "turn.started"}),
                            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "papaya"}})])
        with mock.patch.object(provider_side.subprocess, "run", return_value=completed(stream)) as run:
            answer = provider_side.answer("codex", {**self.session, "sessionId": "t-1"}, "Q?", "History\n")
        command = run.call_args.args[0]
        self.assertEqual(answer, "papaya")
        self.assertEqual(command[1:3], ["exec", "--ephemeral"])
        self.assertEqual(command[command.index("--sandbox") + 1], "read-only")
        self.assertEqual(run.call_args.kwargs["input"], "History\nQ?")
        self.assertEqual(provider_side.mode("codex", {"sessionId": "t-1"}), "transcript")

    def test_antigravity_answers_once_in_plan_mode(self):
        stream = json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "kiwi\n", "conversation_id": "c"}})
        with mock.patch.object(provider_side.subprocess, "run", return_value=completed(stream)) as run:
            answer = provider_side.answer("antigravity", {**self.session, "model": "gemini-3-pro"}, "Q?", "History\n")
        command = run.call_args.args[0]
        self.assertEqual(answer, "kiwi")
        self.assertEqual(command[command.index("--mode") + 1], "plan")
        self.assertNotIn("--conversation", command, "the answer never joins the chat's agy conversation")
        self.assertEqual(command[-1], "History\nQ?")

    def test_failures_name_the_provider_s_reason(self):
        with mock.patch.object(provider_side.subprocess, "run", return_value=completed("", 1, "not logged in")):
            with self.assertRaises(provider_side.SideQuestionError) as error:
                provider_side.answer("codex", self.session, "Q?", "")
        self.assertIn("not logged in", str(error.exception))
        failed = json.dumps({"event": "result", "result": {"status": "ERROR", "error": "quota"}})
        with mock.patch.object(provider_side.subprocess, "run", return_value=completed(failed)):
            with self.assertRaises(provider_side.SideQuestionError):
                provider_side.answer("antigravity", self.session, "Q?", "")
        with self.assertRaises(provider_side.SideQuestionError):
            provider_side.answer("other", self.session, "Q?", "")


class SideQuestionCommandTests(unittest.TestCase):
    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.root = Path(self._directory.name).resolve()

    def tearDown(self):
        self._directory.cleanup()

    def agent(self, provider="codex", session_id="thread-a", agent="main-side"):
        session = dict(agentId=agent, role="main", projectRoot=str(self.root), sessionId=session_id, provider=provider,
                       codex="codex", claude="claude", agy="agy", model="model-one", conversationId="conv-1",
                       executionPolicy=runtime_test_home.policy("danger-full-access"), humanApprovalPolicy="bypass", maxAttempts=1)
        runtime.atomic_write_json(runtime.agent_directory(self.root, agent, create=True) / "session.json", session)
        return agent

    def turn(self, agent, request, answer, status="completed", conversation="conv-1"):
        session = runtime.load_session(self.root, agent)
        run = runtime.create_run(project_root=self.root, agent_id=agent, actor="human", request=request.encode(), session=session)
        directory = Path(run["statePath"]).parent
        (directory / "result.md").write_text(answer, encoding="utf-8")
        runtime.update_json(Path(run["statePath"]), directory / ".state.lock",
                            lambda value: value.update(status=status, conversationId=conversation))
        return run

    def ask(self, agent, question=None, recap=False):
        return side_questions.ask(runtime, Namespace(project_root=self.root, agent=agent, question=question, recap=recap))

    def test_answers_from_the_conversation_text_without_recording_a_run(self):
        agent = self.agent()
        self.turn(agent, "The secret word is papaya.", "Noted.")
        self.turn(agent, "Old conversation", "Old answer", conversation="conv-0")
        self.turn(agent, "Still working", "", status="running")
        runs_before = sorted(path.name for path in (runtime.agent_directory(self.root, agent) / "runs").iterdir())
        with mock.patch.object(runtime.adapters, "side_question", return_value=("transcript", " papaya ")) as ask:
            document = self.ask(agent, "What is the secret word?")
        provider, session, prompt, text = ask.call_args.args
        self.assertEqual(provider, "codex")
        self.assertIn("The secret word is papaya.", text)
        self.assertNotIn("Old conversation", text, "only this conversation counts")
        self.assertIn("do not use any tools", prompt)
        self.assertTrue(prompt.endswith("What is the secret word?"))
        self.assertEqual(session["projectRoot"], str(self.root))
        self.assertEqual((document["status"], document["answer"], document["mode"]), ("answered", "papaya", "transcript"))
        self.assertEqual(sorted(path.name for path in (runtime.agent_directory(self.root, agent) / "runs").iterdir()), runs_before)

    def test_a_recap_is_one_line_of_at_most_400_characters(self):
        agent = self.agent()
        self.turn(agent, "Fix the login bug", "Fixed it.")
        with mock.patch.object(runtime.adapters, "side_question", return_value=("transcript", "line one\nline two " + "x" * 500)):
            document = self.ask(agent, recap=True)
        self.assertTrue(document["recap"])
        self.assertNotIn("\n", document["answer"])
        self.assertEqual(len(document["answer"]), 400)

    def test_without_a_conversation_or_question_nothing_runs(self):
        agent = self.agent(session_id=None)
        with mock.patch.object(runtime.adapters, "side_question") as ask:
            self.assertEqual(self.ask(agent, "Q?")["status"], "no-conversation")
        ask.assert_not_called()
        with self.assertRaises(ContractError):
            self.ask(agent)
        with self.assertRaises(ContractError):
            self.ask(agent, "x" * 2001)

    def test_a_provider_failure_is_a_contract_error(self):
        agent = self.agent("claude", "claude-a")
        with mock.patch.object(runtime.adapters, "side_question", side_effect=provider_side.SideQuestionError("boom")):
            with self.assertRaises(ContractError) as error:
                self.ask(agent, "Q?")
        self.assertEqual(error.exception.code, "side_question_failed")

    def test_cli_parses_the_command_and_submit_takes_the_style(self):
        from execution import cli
        args = cli.build_parser().parse_args(["side-question", "--project-root", str(self.root), "--agent", "main-side", "--recap"])
        self.assertEqual((args.command, args.agent, args.recap, args.question), ("side-question", "main-side", True, None))
        submit = cli.build_parser().parse_args(["send", "--project-root", str(self.root), "--agent", "main-side", "--output-style", "Explanatory", "--message", "hi"])
        self.assertEqual(submit.output_style, "Explanatory")

if __name__ == "__main__":
    unittest.main()
