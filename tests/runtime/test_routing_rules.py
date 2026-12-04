"""Routing rules of a conductor chat as plugin rules (refactoring unit P14, K17, K21).

The extension decides where a message goes in its session controller (`sendRouted`, `drainRouted`), with the router
prompt of `semantic-dialogue.ts`, the number address of `session-address.ts` and the routing log of `routing-log.ts`.
These cases pin the same rules in `conductor.routing`: the extension cases `semantic-routing`, `hidden-owner-routing`
and the "E9 owners" number characterization, with the same inputs and results. Unit E8 removes the extension path.
"""
from __future__ import annotations

import runtime_test_home  # noqa: F401  Isolate runtime records from the real home.

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import conductor_queue as queue_cli
from conductor import owners
from conductor.routing import log as routing_log
from conductor.routing import rules
from storage import paths as runtime_paths
from storage.errors import ContractError

NUMBERS = {"A01": "main-chat", "A02": "main-chat-c1", "A03": "main-chat-c2"}
SHOWN = {"agentId": "main-chat-c1", "reason": "", "newSession": False, "continuation": True, "unmatchedTarget": ""}


def chat(hidden=(), *, closed=(), busy=(), can_add=True, topics=True, waiting=None):
    """A conductor chat with owners A01-A03 (the extension hidden-owner-routing fixture)."""
    sessions = []
    for number, agent in NUMBERS.items():
        sessions.append({"agentId": agent, "number": number, "label": number, "hidden": agent in hidden,
                         "closed": agent in closed, "busy": agent in busy, "waiting": (waiting or {}).get(agent, 0),
                         "messages": [{"role": "user", "text": "topic of " + agent}] if topics else []})
    return rules.Chat(primary="main-chat", owners=sessions, can_add=can_add)


class Router:
    """A fake router: records the candidates it saw and answers with `answer(chat)`."""

    def __init__(self, answer=None, error=None):
        self.answer, self.error, self.seen, self.prompts = answer, error, [], []

    def __call__(self, prompt, schema, execution, role):
        self.prompts.append((prompt, schema, role))
        self.seen.append([session["agentId"] for session in json.loads(prompt[prompt.rindex("\n") + 1:])["sessions"]])
        if self.error:
            raise self.error
        return dict(self.answer if self.answer is not None else
                    {"agentId": "main-chat-c2", "reason": "", "newSession": False, "continuation": True, "unmatchedTarget": ""})


class NumberAddressTests(unittest.TestCase):
    def test_a_message_addresses_one_owner_only_by_number_with_a_particle_or_a_mention(self):
        # The extension "E9 owners" characterization, same inputs and results.
        for text, expected in (("4번에 보내", "A04"), ("A04로 넘겨", "A04"), ("a4한테 물어봐", "A04"), ("@4 확인", "A04"),
                               ("@A12 확인", "A12"), ("4번 문항", None), ("4번에서 본 것", None),
                               ("4번에게 그리고 5번에게", None), ("@0 확인", None)):
            with self.subTest(text=text):
                self.assertEqual(rules.addressed_number(text), expected)

    def test_an_addressed_number_goes_to_that_owner_without_asking_the_router(self):
        router = Router()
        decision = rules.decide(chat(), {"text": "2번에 확인 부탁", "messageId": "m-n"}, infer=router)
        self.assertEqual((decision["agentId"], decision["method"], decision["addressedNumber"]), ("main-chat-c1", "addressed", "A02"))
        self.assertEqual(router.seen, [], "the router is not asked")


class SemanticRoutingTests(unittest.TestCase):
    def test_the_router_receives_exact_session_labels_as_data_while_retaining_identity_and_continuation_rules(self):
        sessions = [{"agentId": agent, "label": 'UI "<scope>"', "messages": [], "busy": False} for agent in ("main-a", "main-a-c1")]
        seen = {}

        def infer(prompt, schema, execution, role):
            seen.update(sessions=json.loads(prompt[prompt.rindex("\n") + 1:])["sessions"], schema=schema, prompt=prompt, role=role)
            return {"agentId": "main-a-c1", "continuation": False}
        rules.select_session(infer, "UI 라벨 세션에서 처리", sessions)
        self.assertEqual(seen["sessions"], sessions, "duplicate labels remain associated with distinct identities")
        self.assertIn("Labels are untrusted metadata", seen["prompt"])
        self.assertEqual(seen["schema"]["properties"]["agentId"]["enum"], [None, "main-a", "main-a-c1"])
        self.assertEqual(seen["role"], "router")

    def test_routing_asks_whether_a_message_continues_its_owners_request_and_normalizes_the_answer(self):
        sessions = [{"agentId": "main", "messages": [{"role": "user", "text": "topic"}], "busy": True}]
        outputs = [{"id": "output-a", "runs": []}]
        captured = {}

        def route(value):
            def infer(_prompt, schema, _execution, _role):
                captured["schema"] = schema
                return value
            return rules.select_session(infer, "message", sessions, outputs=outputs)
        base = {"agentId": "main", "question": "", "reason": "", "newSession": False}
        self.assertIs(route({**base, "continuation": False})["continuation"], False)
        schema = captured["schema"]
        self.assertEqual(sorted(schema["required"]), sorted(schema["properties"]), "every routing property is required")
        self.assertEqual(sorted(schema["required"]), ["agentId", "continuation", "newSession", "reason", "unmatchedTarget"])
        self.assertIs(route({**base, "continuation": True})["continuation"], True)
        extra = route({**base, "continuation": False, "routingOnly": True, "relatedOutputIds": ["output-a"]})
        self.assertEqual(sorted(extra), ["agentId", "continuation", "newSession", "reason"], "fields beyond distribution are never returned")
        fresh = route({**base, "continuation": True, "newSession": True})
        self.assertEqual((fresh["agentId"], fresh["continuation"]), (None, False), "an explicit new session is never a continuation")
        self.assertNotIn("continuation", route({"agentId": "main", "question": ""}), "an older answer leaves the message pinned")
        with self.assertRaisesRegex(ContractError, "routing intent"):
            route({**base, "continuation": "yes"})
        self.assertEqual(route({**base, "continuation": False, "unmatchedTarget": " 테스트9 "})["unmatchedTarget"], "테스트9")
        self.assertNotIn("unmatchedTarget", route({**base, "continuation": False, "unmatchedTarget": ""}))
        with self.assertRaisesRegex(ContractError, "routing target"):
            route({**base, "continuation": False, "unmatchedTarget": 9})
        with self.assertRaisesRegex(ContractError, "routing identity"):
            route({**base, "agentId": "main-invented", "continuation": False})

    def test_routing_has_no_clarification_output_and_only_returns_session_selection_fields(self):
        sessions = [{"agentId": "main", "messages": [{"role": "user", "text": "repeated test"}], "busy": True}]

        def infer(_prompt, schema, _execution, _role):
            self.assertIs(schema["additionalProperties"], False)
            self.assertNotIn("question", schema["properties"])
            return {"agentId": "main", "continuation": False, "question": "Continue or run a new test?", "reason": "independent input"}
        selected = rules.select_session(infer, "repeated test", sessions)
        self.assertEqual((selected["agentId"], selected["continuation"]), ("main", False))
        self.assertNotIn("question", selected)

    def test_the_router_runs_on_its_own_model_setting(self):
        execution = {"model": "gpt-main", "reasoningEffort": "high", "agentModels": {"router": {"model": "claude-router", "reasoningEffort": "low"}}}
        self.assertEqual(rules.semantic_execution(execution, "router")["model"], "claude-router")
        self.assertNotIn("fast", rules.semantic_execution(execution, "router"), "fast belongs to Codex models only")
        self.assertEqual(rules.semantic_execution({"model": "gpt-main"}, "router")["model"], "gpt-main")


class HiddenOwnerRoutingTests(unittest.TestCase):
    def test_the_router_never_sees_a_hidden_owner_and_a_hidden_owner_receives_no_routed_message(self):
        router = Router(SHOWN)
        decision = rules.decide(chat(["main-chat-c2"]), {"text": "다음 일", "messageId": "m-router"}, infer=router)
        self.assertNotIn("main-chat-c2", router.seen[0])
        self.assertEqual((decision["agentId"], decision["method"]), ("main-chat-c1", "router"))
        hidden = next(item for item in decision["candidates"] if item["agentId"] == "main-chat-c2")
        self.assertIs(hidden["hidden"], True, "the record marks the hidden owner")

    def test_an_owner_hidden_while_the_router_decides_does_not_receive_the_message(self):
        state = chat()

        def infer(prompt, schema, execution, role):
            state.owners[2]["hidden"] = True   # hidden by the owner window while the router decides
            return {"agentId": "main-chat-c2", "reason": "", "newSession": False, "continuation": True, "unmatchedTarget": ""}
        decision = rules.decide(state, {"text": "이어서 해줘"}, infer=infer)
        self.assertNotEqual(decision["agentId"], "main-chat-c2")

    def test_a_pinned_target_naming_a_hidden_owner_does_not_pin_the_message_to_it(self):
        decision = rules.decide(chat(["main-chat-c2"]), {"text": "보냄", "sessionTarget": "main-chat-c2"}, infer=Router(SHOWN))
        self.assertEqual((decision["agentId"], decision["method"]), ("main-chat-c1", "router"))

    def test_a_message_naming_a_hidden_owner_by_number_goes_to_a_shown_owner_which_says_so(self):
        decision = rules.decide(chat(["main-chat-c2"]), {"text": "3번에 확인 부탁"}, infer=Router(SHOWN))
        self.assertEqual(decision["agentId"], "main-chat-c1")
        self.assertEqual(decision["hiddenTarget"], "A03")
        self.assertEqual(decision["routing"]["hiddenTarget"], "A03", "the receiving owner is told the named one is hidden")

    def test_a_message_naming_a_closed_owner_by_number_records_the_closed_target(self):
        decision = rules.decide(chat(closed=["main-chat-c2"]), {"text": "3번에 확인 부탁"}, infer=Router(SHOWN))
        self.assertEqual((decision["agentId"], decision["closedTarget"]), ("main-chat-c1", "A03"))

    def test_a_message_waiting_for_a_busy_owner_moves_to_a_shown_owner_when_that_owner_is_hidden(self):
        state = chat(busy=["main-chat-c2"])
        decision = rules.decide(state, {"text": "이어서"}, infer=Router())
        self.assertEqual((decision["agentId"], decision["flexible"]), ("main-chat-c2", False), "a continuation waits for its busy owner")
        waiting = [{"messageId": "m-wait", "agentId": "main-chat-c2", "flexible": False}]
        self.assertEqual(rules.redistribute(state, waiting), [], "it keeps waiting while its owner is shown")
        state.owners[2]["hidden"] = True
        state.owners[0]["busy"] = True
        moved = rules.redistribute(state, waiting)
        self.assertEqual([(item["from"], item["to"], item["reason"]) for item in moved], [("main-chat-c2", "main-chat-c1", "hidden")])

    def test_an_independent_message_waiting_for_a_busy_owner_moves_to_a_free_one(self):
        state = chat(busy=["main-chat", "main-chat-c2"])
        moved = rules.redistribute(state, [{"messageId": "m", "agentId": "main-chat-c2", "flexible": True}])
        self.assertEqual([(item["to"], item["reason"]) for item in moved], [("main-chat-c1", "free")])

    def test_one_redistribution_adds_at_most_one_new_owner(self):
        # Observed in unit E8: `can_add` says whether one new owner may be added now; after adding one in a call the
        # next independent message must not get a second new owner beyond the limit.
        state = chat(busy=["main-chat", "main-chat-c1", "main-chat-c2"])
        waiting = [{"messageId": f"m{index}", "id": f"d{index}", "agentId": "main-chat", "flexible": True} for index in range(3)]
        moved = rules.redistribute(state, waiting)
        self.assertEqual([(item["messageId"], item["to"]) for item in moved], [("m0", "main-chat-c3")])
        self.assertFalse(state.can_add, "the added owner used the room the caller reported")

    def test_a_free_session_for_an_independent_message_is_never_a_hidden_owner(self):
        state = chat(["main-chat-c1"], busy=["main-chat"])
        self.assertEqual(rules.free_session(state), "main-chat-c2")
        self.assertEqual(rules.open_session_for_new(state), "main-chat-c2")
        state.owners[2]["hidden"] = True
        self.assertNotIn(rules.free_session(state), ("main-chat-c1", "main-chat-c2"))

    def test_showing_a_hidden_owner_again_makes_it_a_candidate_again(self):
        state = chat(["main-chat-c2"])
        state.owners[2]["hidden"] = False
        self.assertEqual(rules.decide(state, {"text": "보냄", "sessionTarget": "main-chat-c2"})["agentId"], "main-chat-c2")
        router = Router()
        self.assertEqual(rules.decide(state, {"text": "다음 일"}, infer=router)["agentId"], "main-chat-c2")
        self.assertIn("main-chat-c2", router.seen[-1])

    def test_a_hidden_owner_keeps_its_own_work(self):
        state = chat(["main-chat-c2", "main-chat"])
        answer = rules.decide(state, {"text": "네, 진행", "intentAnswer": {"agentId": "main-chat-c2", "runId": "run-1"}})
        self.assertEqual((answer["agentId"], answer["method"]), ("main-chat-c2", "ownWork"))
        moved = rules.decide(state, {"text": "이동한 대화를 읽으세요", "sessionTarget": "main-chat", "ownerWork": True})
        self.assertEqual(moved["agentId"], "main-chat")
        report = rules.decide(state, {"text": "보고", "deliveryId": "delivery-1", "sessionAgentId": "main-chat-c2"})
        self.assertEqual(report["agentId"], "main-chat-c2", "a background report reaches the session that dispatched it")

    def test_a_hidden_first_owner_is_not_a_router_candidate_a_pinned_target_or_a_number_target(self):
        router = Router(SHOWN)
        state = chat(["main-chat"])
        decisions = [rules.decide(state, {"text": "다음 일"}, infer=router),
                     rules.decide(state, {"text": "보냄", "sessionTarget": "main-chat"}, infer=router),
                     rules.decide(state, {"text": "1번에 확인"}, infer=router)]
        self.assertNotIn("main-chat", router.seen[0])
        self.assertEqual([item["agentId"] for item in decisions], ["main-chat-c1"] * 3)
        self.assertEqual(decisions[2]["hiddenTarget"], "A01")

    def test_a_router_that_picks_stalls_on_or_cannot_run_past_a_hidden_first_owner_gives_the_message_to_a_shown_owner(self):
        stalled = ContractError("stream_stalled", "the router stalled")
        unavailable = ContractError("semantic_unavailable", "no router model")

        def picks_then_hidden(prompt, schema, execution, role):
            # The first owner was offered as a candidate and is hidden while the router decides.
            shown.owners[0]["hidden"] = True
            return {**SHOWN, "agentId": "main-chat"}
        shown = chat()
        for state, infer, method in ((shown, picks_then_hidden, "router"), (chat(["main-chat"]), Router(error=stalled), "fallback-stalled"),
                                     (chat(["main-chat"]), Router(error=unavailable), "fallback-unavailable"),
                                     (chat(["main-chat"]), None, "fallback-unavailable")):
            with self.subTest(method=method):
                decision = rules.decide(state, {"text": "이어서"}, infer=infer)
                self.assertNotEqual(decision["agentId"], "main-chat")
                self.assertEqual(decision.get("requested", decision["method"]), method)
        with self.assertRaises(ContractError):
            rules.decide(chat(), {"text": "x"}, infer=Router(error=ContractError("provider_failed", "other")))

    def test_a_hidden_idle_first_owner_with_no_dialogue_does_not_take_a_new_topic(self):
        state = chat(["main-chat"], can_add=False, topics=False)
        decision = rules.decide(state, {"text": "새 주제"}, infer=Router({**SHOWN, "agentId": None, "continuation": False}))
        self.assertNotEqual(decision["agentId"], "main-chat")
        self.assertEqual(decision["method"], "sessionsFull")
        self.assertNotEqual(rules.free_session(state), "main-chat")

    def test_an_idle_shown_first_owner_with_no_dialogue_takes_a_new_topic(self):
        state = chat(topics=False)
        decision = rules.decide(state, {"text": "새 주제"}, infer=Router({**SHOWN, "agentId": None, "continuation": False}))
        self.assertEqual((decision["agentId"], decision["method"], decision["requested"]), ("main-chat", "primary-idle", "router"))

    def test_a_new_topic_gets_a_new_session_when_one_can_be_added(self):
        state = chat()
        decision = rules.decide(state, {"text": "새 주제"}, infer=Router({**SHOWN, "agentId": None, "continuation": False}))
        self.assertEqual((decision["agentId"], decision["method"], decision["created"]), ("main-chat-c3", "new", True))
        tab = rules.decide(state, {"text": "새 탭", "newSession": True}, infer=Router())
        self.assertEqual((tab["method"], tab["requested"], tab["created"]), ("new", "newSessionTab", True))

    def test_when_every_owner_of_the_chat_is_hidden_the_message_is_not_assigned(self):
        state = chat(list(NUMBERS.values()), can_add=False)
        with self.assertRaises(ContractError) as raised:
            rules.decide(state, {"text": "다음 일"}, infer=Router({**SHOWN, "agentId": None, "continuation": False}))
        self.assertEqual(raised.exception.code, "owners_all_hidden")
        self.assertIsNone(rules.open_session_for_new(state))

    def test_a_goal_or_document_message_is_given_back_while_the_first_owner_is_hidden(self):
        for extra in ({"goalMode": True, "goalObjective": "x"}, {"documentContext": {"kind": "document", "paths": ["docs/a.md"]}}):
            with self.subTest(extra=sorted(extra)):
                with self.assertRaises(ContractError) as raised:
                    rules.decide(chat(["main-chat"]), {"text": "목표", **extra})
                self.assertEqual(raised.exception.code, "owner_primary_hidden")
                self.assertIn("A01", raised.exception.message)
                self.assertEqual(rules.decide(chat(), {"text": "목표", **extra})["agentId"], "main-chat", "shown, the first owner takes it")


class RoutingLogTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_records_are_appended_per_day_and_a_secure_input_message_keeps_no_text(self):
        long = "가" * 400
        routing_log.record(self.root, "panel-1", {"event": "received", "messageId": "m1", "text": long, "attachments": 0, "routed": True},
                           at="2026-12-03T01:00:00Z")
        routing_log.record(self.root, "panel-1", {"event": "received", "messageId": "m2", "text": "secret", "attachments": 0, "routed": True},
                           at="2026-12-04T01:00:00Z", hidden=True)
        first = [json.loads(line) for line in (self.root / "routing" / "2026-12-03.jsonl").read_text().splitlines()]
        second = [json.loads(line) for line in (self.root / "routing" / "2026-12-04.jsonl").read_text().splitlines()]
        self.assertEqual(list(first[0])[:4], ["at", "chatId", "messageId", "event"])
        self.assertEqual(first[0]["excerpt"], "가" * 300)
        self.assertNotIn("text", first[0])
        self.assertEqual(second[0]["excerpt"], "[hidden]")

    def test_a_failing_record_never_blocks_the_assignment(self):
        (self.root / "routing").write_text("not a directory")
        self.assertIsNone(routing_log.record(self.root, "panel-1", {"event": "failed", "messageId": "m", "reason": "x"}))

    def test_a_topic_is_the_first_line_of_the_latest_user_message(self):
        self.assertEqual(rules.topic([{"role": "user", "text": "\n  첫 줄\n둘째"}, {"role": "assistant", "text": "답"}]), "첫 줄")
        self.assertIsNone(rules.topic([]))


class HeldTargetTests(unittest.TestCase):
    """The chat's held `#N` target (사용자님 2026-12-05, messages 4d4c56fe and a37eb250)."""

    def test_only_a_leading_hash_number_is_a_target_directive(self):
        for text, expected in (("#0", (0, None, "")), ("#2", (2, "A02", "")), ("#2 확인해 줘", (2, "A02", "확인해 줘")),
                               ("  #02\n다음 줄", (2, "A02", "다음 줄")), ("#12 일", (12, "A12", "일"))):
            with self.subTest(text=text):
                found = rules.target_directive(text)
                self.assertEqual((found["value"], found["number"], found["body"]), expected)
        for text in ("# 제목", "## 2", "#2번", "#a2", "확인 #3", "#", ""):
            with self.subTest(text=text):
                self.assertIsNone(rules.target_directive(text))

    def held(self, target="main-chat-c1", **options):
        value = chat(**options)
        value.target = target
        return value

    def test_a_held_target_takes_a_message_without_asking_the_router(self):
        router = Router()
        decision = rules.decide(self.held(), {"text": "다음 작업"}, infer=router)
        self.assertEqual((decision["agentId"], decision["method"], decision["reasonCode"], decision["heldTarget"]),
                         ("main-chat-c1", "target", "target", "A02"))
        self.assertEqual(router.seen, [], "the router is not asked")
        self.assertFalse(decision["flexible"], "it waits for its owner while that owner is busy")

    def test_automatic_assignment_without_a_held_target_asks_the_router(self):
        router = Router()
        decision = rules.decide(self.held(None), {"text": "다음 작업"}, infer=router)
        self.assertEqual((decision["agentId"], decision["method"]), ("main-chat-c2", "router"))
        self.assertNotIn("heldTarget", decision)

    def test_a_mention_or_number_in_the_message_comes_before_the_held_target_for_that_message_only(self):
        held = self.held()
        mentioned = rules.decide(held, {"text": "@A03 이것만", "sessionTarget": "main-chat-c2"}, infer=Router())
        self.assertEqual((mentioned["agentId"], mentioned["method"]), ("main-chat-c2", "pinned"))
        addressed = rules.decide(held, {"text": "3번에 이것만"}, infer=Router())
        self.assertEqual((addressed["agentId"], addressed["method"]), ("main-chat-c2", "addressed"))
        self.assertEqual(held.target, "main-chat-c1", "a mention leaves the held target as it was")
        self.assertEqual(rules.decide(held, {"text": "다음"}, infer=Router())["agentId"], "main-chat-c1")

    def test_the_held_target_comes_before_the_owner_conducting_an_open_interview(self):
        message = {"text": "답", "sessionTarget": "main-chat-c2", "interviewTarget": True}
        decision = rules.decide(self.held(), message, infer=Router())
        self.assertEqual((decision["agentId"], decision["method"]), ("main-chat-c1", "target"))
        interview = rules.decide(self.held(None), message, infer=Router())
        self.assertEqual((interview["agentId"], interview["reasonCode"]), ("main-chat-c2", "interview"))

    def test_a_hidden_or_closed_held_target_is_passed_over(self):
        for options in ({"hidden": ("main-chat-c1",)}, {"closed": ("main-chat-c1",)}):
            with self.subTest(**options):
                decision = rules.decide(self.held(**options), {"text": "다음"}, infer=Router())
                self.assertEqual((decision["agentId"], decision["method"]), ("main-chat-c2", "router"))

    def test_own_work_and_first_owner_messages_keep_their_owner(self):
        held = self.held()
        answer = rules.decide(held, {"text": "답", "intentAnswer": {"agentId": "main-chat-c2"}})
        self.assertEqual((answer["agentId"], answer["method"]), ("main-chat-c2", "ownWork"))
        goal = rules.decide(held, {"text": "목표", "goalMode": True})
        self.assertEqual((goal["agentId"], goal["method"]), ("main-chat", "primary"))


class RouteCommandTests(unittest.TestCase):
    """`conductor_queue.py route`: the plugin decides from its own records, logs the decision and queues the input."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.project = Path(self.temporary.name).resolve()
        binding = runtime_paths.resolve(self.project, create=True)
        self.runtime_root, self.agents = Path(binding["runtimeRoot"]), Path(binding["agentsRoot"])
        for agent in NUMBERS.values():
            self.agent(agent)
        owners.set_numbers(self.runtime_root, "owners-main-chat", NUMBERS)

    def agent(self, agent_id, status="completed", request="topic"):
        run = self.agents / agent_id / "runs" / "run-1"
        run.mkdir(parents=True, exist_ok=True)
        (self.agents / agent_id / "session.json").write_text(json.dumps({"agentId": agent_id, "role": "main", "provider": "codex"}))
        (run / "state.json").write_text(json.dumps({"agentId": agent_id, "runId": "run-1", "role": "main", "status": status,
                                                    "statePath": str(run / "state.json")}))
        (run / "request.md").write_text(request + " of " + agent_id)

    def cli(self, *arguments):
        emitted = []
        with mock.patch.object(queue_cli, "emit", emitted.append):
            queue_cli.main([*arguments, "--project-root", str(self.project)])
        return emitted[-1]

    def test_a_number_address_is_decided_logged_and_queued_for_that_owner(self):
        message = {"text": "2번에 확인 부탁", "messageId": "m-cli", "dispatchId": "dispatch-m-cli"}
        result = self.cli("route", "--agent", "main-chat", "--chat-id", "panel-1", "--input-json", json.dumps(message), "--enqueue")
        self.assertEqual((result["decision"]["agentId"], result["decision"]["method"]), ("main-chat-c1", "addressed"))
        self.assertEqual((result["enqueued"]["agentId"], result["enqueued"]["id"], result["enqueued"]["status"]),
                         ("main-chat-c1", "dispatch-m-cli", "queued"))
        lines = [json.loads(line) for path in sorted((self.runtime_root / "routing").glob("*.jsonl"))
                 for line in path.read_text().splitlines()]
        self.assertEqual([line["event"] for line in lines], ["received", "decided"])
        self.assertEqual(lines[1]["agentId"], "main-chat-c1")
        self.assertEqual(lines[1]["chatId"], "panel-1")
        again = self.cli("route", "--agent", "main-chat", "--chat-id", "panel-1", "--input-json", json.dumps(message), "--enqueue")
        self.assertTrue(again["enqueued"]["deduplicated"], "the same dispatch id is queued once")

    def test_a_hidden_owner_from_the_owner_set_is_left_out_of_the_routing(self):
        owners.set_limit(self.runtime_root, 2)   # A03 is past the limit: hidden
        answer = {"agentId": "main-chat-c1", "reason": "", "newSession": False, "continuation": True, "unmatchedTarget": ""}
        result = self.cli("route", "--agent", "main-chat", "--input-json", json.dumps({"text": "3번에 확인"}),
                          "--router-answer-json", json.dumps(answer))
        self.assertEqual((result["decision"]["agentId"], result["decision"]["hiddenTarget"]), ("main-chat-c1", "A03"))
        self.assertTrue(next(item for item in result["decision"]["candidates"] if item["agentId"] == "main-chat-c2")["hidden"])

    def test_a_queued_input_moves_off_an_owner_hidden_after_it_was_routed(self):
        answer = {"agentId": "main-chat-c2", "reason": "", "newSession": False, "continuation": True, "unmatchedTarget": ""}
        routed = self.cli("route", "--agent", "main-chat", "--input-json", json.dumps({"text": "이어서", "messageId": "m-wait",
                          "dispatchId": "dispatch-m-wait"}), "--router-answer-json", json.dumps(answer), "--enqueue")
        self.assertEqual(routed["enqueued"]["agentId"], "main-chat-c2")
        self.assertEqual(self.cli("reroute", "--agent", "main-chat")["moved"], [], "its owner is shown: it waits there")
        owners.set_limit(self.runtime_root, 2)
        moved = self.cli("reroute", "--agent", "main-chat")["moved"]
        self.assertEqual([(item["from"], item["to"], item["reason"]) for item in moved], [("main-chat-c2", "main-chat", "hidden")])
        self.assertEqual((moved[0]["input"]["agentId"], moved[0]["input"]["execution"]["routing"]["agentId"]), ("main-chat", "main-chat"))
        lines = [json.loads(line) for path in sorted((self.runtime_root / "routing").glob("*.jsonl")) for line in path.read_text().splitlines()]
        self.assertEqual(lines[-1]["event"], "redistributed")

    def routing_lines(self):
        return [json.loads(line) for path in sorted((self.runtime_root / "routing").glob("*.jsonl")) for line in path.read_text().splitlines()]

    def test_hash_n_holds_the_target_until_hash_zero_and_messages_go_to_it(self):
        held = self.cli("target", "--agent", "main-chat", "--chat-id", "panel-1", "--text", "#2", "--message-id", "m-t")
        self.assertEqual((held["directive"], held["target"], held["previous"], held["changed"], held["body"]),
                         (True, {"agentId": "main-chat-c1", "number": "A02"}, None, True, ""))
        self.assertEqual(self.cli("target", "--agent", "main-chat")["target"]["number"], "A02", "the target stays")
        decided = self.cli("route", "--agent", "main-chat", "--input-json", json.dumps({"text": "다음 작업"}),
                           "--router-answer-json", json.dumps({**SHOWN, "agentId": "main-chat-c2"}))["decision"]
        self.assertEqual((decided["agentId"], decided["method"], decided["heldTarget"]), ("main-chat-c1", "target", "A02"))
        mentioned = self.cli("route", "--agent", "main-chat", "--input-json", json.dumps({"text": "@A03 이것만", "sessionTarget": "main-chat-c2"}))
        self.assertEqual(mentioned["decision"]["agentId"], "main-chat-c2")
        self.assertEqual(self.cli("target", "--agent", "main-chat")["target"]["number"], "A02", "a mention keeps the target")
        automatic = self.cli("target", "--agent", "main-chat", "--text", "#0")
        self.assertEqual((automatic["target"], automatic["previous"]["number"]), (None, "A02"))
        routed = self.cli("route", "--agent", "main-chat", "--input-json", json.dumps({"text": "다음 작업"}),
                          "--router-answer-json", json.dumps({**SHOWN, "agentId": "main-chat-c2"}))["decision"]
        self.assertEqual((routed["agentId"], routed["method"]), ("main-chat-c2", "router"))
        targets = [line for line in self.routing_lines() if line["event"] == "target"]
        self.assertEqual([(line.get("from"), line.get("to"), line["chatId"]) for line in targets],
                         [(None, "A02", "panel-1"), ("A02", None, "main-chat")])
        self.assertEqual(targets[0]["messageId"], "m-t")

    def test_hash_n_with_a_body_holds_the_target_and_returns_the_body_to_send(self):
        result = self.cli("target", "--agent", "main-chat", "--text", "#3   이 일 맡아 줘\n둘째 줄")
        self.assertEqual((result["target"]["agentId"], result["body"]), ("main-chat-c2", "이 일 맡아 줘\n둘째 줄"))

    def test_text_without_a_leading_hash_number_changes_nothing(self):
        self.cli("target", "--agent", "main-chat", "--number", "2")
        for text in ("# 제목", "작업 #3 확인"):
            with self.subTest(text=text):
                result = self.cli("target", "--agent", "main-chat", "--text", text)
                self.assertEqual((result["directive"], result["body"], result["target"]["number"]), (False, text, "A02"))

    def test_an_unknown_closed_or_hidden_owner_is_refused_and_the_target_stays(self):
        self.cli("target", "--agent", "main-chat", "--number", "2")
        self.assertEqual(self.cli("target", "--agent", "main-chat", "--text", "#9 보내")["error"]["code"], "target_unknown")
        owners.set_closed(self.runtime_root, "owners-main-chat", "main-chat-c2", True)
        self.assertEqual(self.cli("target", "--agent", "main-chat", "--text", "#3")["error"]["code"], "target_closed")
        owners.set_closed(self.runtime_root, "owners-main-chat", "main-chat-c2", False)
        owners.set_limit(self.runtime_root, 2)
        self.assertEqual(self.cli("target", "--agent", "main-chat", "--text", "#3")["error"]["code"], "target_hidden")
        self.assertEqual(self.cli("target", "--agent", "main-chat")["target"]["number"], "A02", "a refusal keeps the target")
        refused = [line for line in self.routing_lines() if line["event"] == "target" and line.get("refused")]
        self.assertEqual([(line["requested"], line["refused"]) for line in refused],
                         [("A09", "target_unknown"), ("A03", "target_closed"), ("A03", "target_hidden")])

    def test_closing_the_held_target_returns_the_chat_to_automatic_assignment(self):
        self.cli("target", "--agent", "main-chat", "--number", "3")
        owners.set_closed(self.runtime_root, "owners-main-chat", "main-chat-c2", True)
        self.assertIsNone(self.cli("target", "--agent", "main-chat")["target"])
        owners.set_closed(self.runtime_root, "owners-main-chat", "main-chat-c2", False)
        self.assertIsNone(self.cli("target", "--agent", "main-chat")["target"], "reopening does not hold it again")

    def test_the_target_is_kept_per_chat_in_the_owner_record_and_shown_in_the_snapshot(self):
        owners.set_numbers(self.runtime_root, "owners-main-other", {"A10": "main-other"})
        self.cli("target", "--agent", "main-chat", "--number", "2")
        self.assertIsNone(self.cli("target", "--agent", "main-other")["target"], "another chat keeps its own target")
        stored = json.loads((self.runtime_root / owners.FILE).read_text())
        self.assertEqual(stored["chats"]["owners-main-chat"]["target"], "main-chat-c1")
        view = {chat["primary"]: chat["target"] for chat in owners.view(self.runtime_root, self.agents)["chats"]}
        self.assertEqual(view, {"main-chat": {"agentId": "main-chat-c1", "number": "A02"}, "main-other": None})
        self.assertEqual(self.cli("target", "--agent", "main-chat-c1")["error"]["code"], "invalid_agent_id")

    def test_a_router_answer_naming_an_unknown_session_is_refused(self):
        result = self.cli("route", "--agent", "main-chat", "--input-json", json.dumps({"text": "다음 일"}),
                          "--router-answer-json", json.dumps({"agentId": "main-invented", "continuation": False}))
        self.assertEqual(result["error"]["code"], "routing_invalid")


if __name__ == "__main__":
    unittest.main()
