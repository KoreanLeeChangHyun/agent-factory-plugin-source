"""Versioned artifacts: files never overwritten, runtime records, plain-file listing, comments, export and native tools."""
from __future__ import annotations

import runtime_test_home  # noqa: F401  Isolate runtime records from the real home.

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import artifact as artifact_cli
from execution.tool_server import Server
from documents import artifacts as artifact_records
from storage import paths as runtime_paths
from storage import team_messages
from storage.artifacts import DOMAINS
from storage.errors import ContractError


class ArtifactBase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.project = Path(self.temporary.name).resolve()
        home = tempfile.TemporaryDirectory(prefix="af-artifact-home-")
        self.addCleanup(home.cleanup)
        isolated = mock.patch.dict(os.environ, {"AGENT_FACTORY_HOME": str(Path(home.name).resolve() / "runtime")})
        isolated.start()
        self.addCleanup(isolated.stop)
        self.binding = runtime_paths.resolve(self.project, create=True)
        self.runtime_root, self.agents = Path(self.binding["runtimeRoot"]), Path(self.binding["agentsRoot"])
        for domain in DOMAINS:
            (self.project / "docs" / "artifact" / domain).mkdir(parents=True)
        self.main = self.agent("main-a", "main", "claude", session="claude-session-1")
        self.codex = self.agent("work-b", "work", "codex", parent="main-a", session="thread-b")
        self.gemini = self.agent("work-c", "work", "antigravity", parent="work-b", session="conversation-c")

    def agent(self, agent_id, role, provider, *, parent=None, session=None):
        run = self.agents / agent_id / "runs" / "run-1"
        run.mkdir(parents=True)
        (self.agents / agent_id / "session.json").write_text(json.dumps(
            {"agentId": agent_id, "role": role, "provider": provider, "sessionId": session, "projectRoot": str(self.project)}))
        state = {"agentId": agent_id, "runId": "run-1", "role": role, "provider": provider, "status": "running",
                 "statePath": str(run / "state.json"), "runtimeBinding": self.binding, "workingDirectory": str(self.project),
                 "executionPolicy": {"schemaVersion": 1, "sandboxPolicy": {"type": "workspace-write"}, "approvalPolicy": "never"}}
        if parent:
            state["parentAgentId"] = parent
        (run / "state.json").write_text(json.dumps(state))
        return state

    def cli(self, *argv, state=None):
        environment = {key: value for key, value in os.environ.items() if key != team_messages.PARENT_STATE_ENV}
        if state is not None:
            environment[team_messages.PARENT_STATE_ENV] = state["statePath"]
        output = io.StringIO()
        # emit() binds the real stdout as its default stream, so the test captures through the module's name.
        with mock.patch.dict(os.environ, environment, clear=True), \
                mock.patch.object(artifact_cli, "emit", lambda value: output.write(json.dumps(value))):
            code = artifact_cli.main([argv[0], "--project-root", str(self.project), *argv[1:]])
        return code, json.loads(output.getvalue())


class ArtifactTests(ArtifactBase):
    def test_create_and_update_write_new_files_and_keep_every_version(self):
        code, made = self.cli("create", "--title", "Sales report", "--type", "markdown", "--content", "# v1\n", state=self.main)
        self.assertEqual(code, 0, made)
        record = made["artifact"]
        self.assertEqual(record["versions"][0]["path"], "docs/artifact/output/sales-report__v1.md")
        self.assertEqual(record["source"], {"kind": "owner", "agentId": "main-a", "runId": "run-1", "provider": "claude",
                                            "role": "main", "ownerAgentId": "main-a"})
        code, updated = self.cli("update", "--id", record["id"], "--content", "# v2\n", "--note", "longer", state=self.codex)
        self.assertEqual(code, 0, updated)
        versions = updated["artifact"]["versions"]
        self.assertEqual([v["version"] for v in versions], [1, 2])
        self.assertEqual(versions[1]["author"]["kind"], "helper")
        self.assertEqual(versions[1]["author"]["ownerAgentId"], "main-a")
        self.assertEqual((self.project / versions[0]["path"]).read_text(), "# v1\n")
        self.assertEqual((self.project / versions[1]["path"]).read_text(), "# v2\n")
        # Same content again changes nothing; a second artifact with the same title gets its own file series.
        self.assertTrue(self.cli("update", "--id", record["id"], "--content", "# v2\n", state=self.main)[1]["artifact"]["unchanged"])
        other = self.cli("create", "--title", "Sales report", "--type", "markdown", "--content", "x", state=self.main)[1]
        self.assertEqual(other["version"]["path"], "docs/artifact/output/sales-report-2__v1.md")
        # Metadata lives in the runtime, never in docs/artifact/index.json.
        self.assertTrue((self.runtime_root / "artifacts" / f"{record['id']}.json").is_file())
        self.assertFalse((self.project / "docs" / "artifact" / "index.json").exists())

    def test_an_existing_file_is_never_overwritten(self):
        taken = self.project / "docs" / "artifact" / "interactive" / "page__v2.html"
        taken.write_text("someone else's")
        record = self.cli("create", "--title", "Page", "--type", "html", "--content", "<p>1</p>", state=self.main)[1]["artifact"]
        self.assertEqual(record["versions"][0]["path"], "docs/artifact/interactive/page-2__v1.html")
        (self.project / "docs" / "artifact" / "interactive" / "page-2__v2.html").write_text("stray")
        updated = self.cli("update", "--id", record["id"], "--content", "<p>2</p>", state=self.main)[1]["artifact"]
        self.assertEqual(updated["versions"][1]["path"], "docs/artifact/interactive/page-2__v3.html")
        self.assertEqual(taken.read_text(), "someone else's")
        with self.assertRaises(ContractError):
            artifact_records._write_new(taken, b"x")

    def test_outside_a_run_only_the_user_writes(self):
        code, refused = self.cli("create", "--title", "x", "--type", "text", "--content", "x")
        self.assertEqual((code, refused["error"]["code"]), (1, "team_actor_required"))
        code, made = self.cli("create", "--title", "Notes", "--type", "text", "--content", "x", "--actor", "human")
        self.assertEqual(made["artifact"]["versions"][0]["author"], {"kind": "user"})
        code, refused = self.cli("create", "--title", "x", "--type", "text", "--content", "x", "--actor", "human", state=self.main)
        self.assertEqual(refused["error"]["code"], "team_actor_invalid")

    def test_list_merges_records_and_plain_files_with_filters(self):
        record = self.cli("create", "--title", "Flow", "--type", "svg", "--content", "<svg/>", state=self.main)[1]["artifact"]
        data = self.project / "docs" / "artifact" / "data"
        (data / "prices__v1.csv").write_text("a,b\n1,2\n")
        (data / "prices__v2.csv").write_text("a,b\n1,3\n")
        (self.project / "docs" / "artifact" / "release" / "bundle.zip").write_bytes(b"PK")
        listed = self.cli("list")[1]
        by_id = {item["id"]: item for item in listed["artifacts"]}
        self.assertEqual(listed["total"], 3)
        self.assertEqual(by_id["file:data/prices.csv"]["versionCount"], 2)
        self.assertEqual(by_id["file:data/prices.csv"]["type"], "data")
        self.assertEqual(by_id["file:release/bundle.zip"]["type"], "file")
        self.assertEqual(by_id[record["id"]]["source"]["ownerAgentId"], "main-a")
        self.assertEqual([i["id"] for i in self.cli("list", "--type", "data")[1]["artifacts"]], ["file:data/prices.csv"])
        self.assertEqual(self.cli("list", "--domain", "media", "--query", "flow")[1]["total"], 1)
        self.assertEqual(self.cli("list", "--records-only")[1]["total"], 1)
        self.assertEqual(self.cli("list", "--agent", "main-a")[1]["total"], 1)
        shown = self.cli("show", "--id", "file:data/prices.csv", "--version", "1", "--content")[1]
        self.assertEqual(shown["content"], "a,b\n1,2\n")

    def test_comment_goes_to_the_owner_and_a_revision_resolves_it(self):
        record = self.cli("create", "--title", "Plan", "--type", "markdown", "--content", "one\ntwo\n", state=self.gemini)[1]["artifact"]
        # A helper of a helper still belongs to the owner chat at the top.
        self.assertEqual(record["source"]["ownerAgentId"], "main-a")
        code, commented = self.cli("comment", "--id", record["id"], "--text", "Say three", "--excerpt", "two",
                                   "--selector", "line 2", "--actor", "human")
        self.assertEqual(code, 0, commented)
        self.assertEqual(commented["ownerAgentId"], "main-a")
        comment_id = commented["comment"]["id"]
        self.assertIn(record["id"], commented["request"])
        self.assertIn(comment_id, commented["request"])
        self.assertIn("> two", commented["request"])
        revised = self.cli("update", "--id", record["id"], "--content", "one\nthree\n", "--resolves", comment_id, state=self.main)[1]
        comment = revised["artifact"]["comments"][0]
        self.assertEqual((comment["status"], comment["resolvedBy"]["version"]), ("resolved", 2))
        reopened = self.cli("resolve", "--id", record["id"], "--comment", comment_id, "--reopen", "--actor", "human")[1]
        self.assertEqual(reopened["artifact"]["comments"][0]["status"], "open")
        missing = self.cli("update", "--id", record["id"], "--content", "z", "--resolves", "cmt-20260101T000000000000Z-00000000",
                           state=self.main)[1]
        self.assertEqual(missing["error"]["code"], "artifact_comment_not_found")

    def test_a_plain_file_is_recorded_on_first_comment_or_edit(self):
        folder = self.project / "docs" / "artifact" / "output"
        (folder / "guide__v1.md").write_text("a")
        (folder / "guide__v2.md").write_text("b")
        commented = self.cli("comment", "--id", "file:output/guide.md", "--text", "fix", "--actor", "human")[1]
        record = commented["artifact"]
        self.assertEqual([v["version"] for v in record["versions"]], [1, 2])
        self.assertEqual(record["adoptedFrom"], "file:output/guide.md")
        edited = self.cli("update", "--id", record["id"], "--content", "c", "--actor", "human")[1]["artifact"]
        self.assertEqual(edited["versions"][-1]["path"], "docs/artifact/output/guide__v3.md")
        self.assertEqual(edited["versions"][-1]["author"], {"kind": "user"})
        self.assertEqual(self.cli("list")[1]["total"], 1)

    def test_from_file_adopts_flat_artifact_files_and_copies_others(self):
        image = self.project / "docs" / "artifact" / "media" / "logo.png"
        image.write_bytes(b"\x89PNG")
        adopted = self.cli("create", "--title", "Logo", "--from-file", str(image), state=self.main)[1]["artifact"]
        self.assertEqual((adopted["type"], adopted["versions"][0]["path"]), ("image", "docs/artifact/media/logo.png"))
        again = self.cli("create", "--title", "Logo", "--from-file", str(image), state=self.main)[1]["artifact"]
        self.assertTrue(again["existing"])
        outside = Path(self.temporary.name) / "draft.svg"
        outside.write_text("<svg/>")
        copied = self.cli("create", "--title", "Icon", "--from-file", str(outside), state=self.main)[1]["artifact"]
        self.assertEqual(copied["versions"][0]["path"], "docs/artifact/media/icon__v1.svg")
        updated = self.cli("update", "--id", adopted["id"], "--from-file", str(image), state=self.main)[1]["artifact"]
        self.assertTrue(updated["unchanged"])

    def test_export_copies_without_replacing_and_validates_the_layout(self):
        record = self.cli("create", "--title", "Data", "--type", "data", "--content", '{"a": 1}', state=self.main)[1]["artifact"]
        self.assertTrue(record["versions"][0]["path"].endswith("data__v1.json"))
        target = Path(self.temporary.name) / "copy.json"
        exported = self.cli("export", "--id", record["id"], "--output", str(target), "--actor", "human")[1]
        self.assertEqual((exported["output"], target.read_text()), (str(target), '{"a": 1}'))
        self.assertEqual(self.cli("export", "--id", record["id"], "--output", str(target), "--actor", "human")[1]["error"]["code"],
                         "artifact_file_exists")
        nested = self.cli("export", "--id", record["id"], "--output", "docs/artifact/data/x/y.json", "--actor", "human")[1]
        self.assertEqual(nested["error"]["code"], "artifact_failed")

    def test_invalid_input_is_refused(self):
        self.assertEqual(self.cli("create", "--title", "x", "--type", "code", "--content", "x", state=self.main)[1]["error"]["code"],
                         "artifact_extension_required")
        self.assertEqual(self.cli("create", "--title", "x", "--type", "image", "--ext", ".txt", "--content", "x",
                                  state=self.main)[1]["error"]["code"], "artifact_extension_invalid")
        self.assertEqual(self.cli("show", "--id", "art-bad")[1]["error"]["code"], "artifact_id_invalid")
        made = self.cli("create", "--title", "Code", "--type", "code", "--ext", "py", "--content", "print(1)\n", state=self.main)[1]
        self.assertEqual(made["version"]["path"], "docs/artifact/software/code__v1.py")
        self.assertEqual(self.cli("show", "--id", made["artifact"]["id"], "--version", "9")[1]["error"]["code"],
                         "artifact_version_not_found")


class ArtifactToolTests(ArtifactBase):
    """Each provider's tool path: the same native tool runs the CLI as the calling run."""

    def call(self, host, state, name, arguments, meta=None):
        environment = {key: value for key, value in os.environ.items() if key != team_messages.PARENT_STATE_ENV}
        if state is not None:
            environment[team_messages.PARENT_STATE_ENV] = state["statePath"]
        reply = Server(host, environment=environment).handle(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": name, "arguments": arguments, **({"_meta": meta} if meta else {})}})
        self.assertIn("result", reply, reply)
        return reply["result"]

    def test_claude_codex_and_antigravity_create_through_the_native_tool(self):
        claude = self.call("claude", self.main, "artifact_create", {"title": "Claude page", "type": "html", "content": "<p>c</p>"})
        self.assertFalse(claude.get("isError"), claude)
        made = claude["structuredContent"]["artifact"]
        self.assertEqual((made["source"]["provider"], made["source"]["kind"]), ("claude", "owner"))
        codex = self.call("codex", None, "artifact_update", {"id": made["id"], "content": "<p>x</p>"}, {"threadId": "thread-b"})
        self.assertFalse(codex.get("isError"), codex)
        self.assertEqual(codex["structuredContent"]["version"]["author"]["provider"], "codex")
        gemini = self.call("antigravity", None, "artifact_create", {"title": "Gemini chart", "type": "data",
                                                                     "content": '{"chart": "bar", "labels": ["a"], "series": []}'},
                           {"antigravity.google/conversation_id": "conversation-c"})
        self.assertFalse(gemini.get("isError"), gemini)
        self.assertEqual(gemini["structuredContent"]["artifact"]["source"]["ownerAgentId"], "main-a")
        listed = self.call("codex", None, "artifact_list", {}, {"threadId": "thread-b"})["structuredContent"]
        self.assertEqual(listed["total"], 2)
        # The actor option is the Human's; no tool takes it.
        refused = self.call("claude", self.main, "artifact_create", {"title": "x", "type": "text", "content": "x", "actor": "human"})
        self.assertEqual(refused["structuredContent"]["error"]["code"], "tool_arguments_invalid")


if __name__ == "__main__":
    unittest.main()
