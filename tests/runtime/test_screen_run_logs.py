"""The run-log screens' record reads (unit 30 마무리 lane 1, runtime/screen/run_logs.py, `screen.py log-*`).

The extension's run-log screens (`runtime/runs/logs.ts`, `usage-analysis.ts`) opened every run file themselves. The
plugin now reads them: these tests pin what it hands over (documents with their availability, log sources in the
screen's order with their lines), that its filters only pre-select (a line the screen could show is never left out,
a line that is not JSON is always kept), the read resources it derives from provider events
(`usage-analysis.ts` `resourceEvents`), its cache, and the command's output.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import runtime_test_home  # noqa: F401  Isolate all runtime writes from the real home.
from screen import run_logs, store
from storage import paths as runtime_paths

PLUGIN = Path(__file__).resolve().parents[2]


def lines(*records) -> str:
    return "".join((record if isinstance(record, str) else json.dumps(record)) + "\n" for record in records)


class RunLogReadTests(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="af-run-logs-")
        self.addCleanup(directory.cleanup)
        self.temporary = Path(directory.name)
        self.project = self.temporary / "project"
        self.project.mkdir()
        self.agents = Path(runtime_paths.resolve(self.project, create=True)["agentsRoot"])
        self.location = store.locate(self.project)

    def run_directory(self, agent_id="worker-one", run_id="run-one", **files) -> Path:
        directory = self.agents / agent_id / "runs" / run_id
        directory.mkdir(parents=True, exist_ok=True)
        for name, content in files.items():
            name = name.replace("_", "-").replace("-md", ".md").replace("-jsonl", ".jsonl").replace("-json", ".json")
            (directory / name).write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
        return directory

    def source(self, result, name):
        return next(entry for entry in result["sources"] if entry["source"] == name)

    # ------------------------------------------------------------------------------------------------------ catalog

    def test_catalog_hands_over_each_run_document_with_its_availability(self):
        directory = self.run_directory(state_json={"agentId": "worker-one", "runId": "run-one"}, request_md="Title: Task",
                                       result_md="Done.")
        outside = self.temporary / "private.md"
        outside.write_text("PRIVATE", encoding="utf-8")
        os.symlink(outside, directory / "receipt.json")
        self.run_directory(run_id="run-two")
        (self.agents / "other").mkdir()
        os.symlink(self.temporary, self.agents / "other" / "runs")
        catalog = run_logs.catalog(self.location)
        runs = {run["runId"]: run for run in catalog["runs"]}
        first = runs["run-one"]
        self.assertEqual(json.loads(first["state"]["text"]), {"agentId": "worker-one", "runId": "run-one"})
        self.assertEqual((first["state"]["source"], first["state"]["status"]), ("state.json", "recorded"))
        self.assertEqual(first["request"]["text"], "Title: Task")
        self.assertEqual(first["result"]["text"], "Done.")
        self.assertEqual(first["receipt"], {"source": "receipt.json", "status": "error", "error": run_logs.UNSAFE})
        self.assertNotIn("PRIVATE", json.dumps(catalog))
        self.assertEqual(runs["run-two"]["state"], {"source": "state.json", "status": "missing"})
        self.assertEqual(catalog["issues"], [{"agentId": "other", "source": "runs", "status": "error", "error": run_logs.UNSAFE}])
        # The stamp changes with the file, so the extension's excerpts follow an edited result.
        stamp = first["result"]["stamp"]
        (directory / "result.md").write_text("Done again.", encoding="utf-8")
        again = next(run for run in run_logs.catalog(self.location)["runs"] if run["runId"] == "run-one")
        self.assertNotEqual(again["result"]["stamp"], stamp)

    def test_file_times_round_to_the_millisecond_like_node(self):
        directory = self.run_directory(result_md="x")
        os.utime(directory / "result.md", ns=(1_760_889_850_029_600_000, 1_760_889_850_029_600_000))
        found = run_logs.document(directory, "result.md")
        self.assertEqual(found["modifiedAt"], "2025-10-19T16:04:10.030Z")

    # ------------------------------------------------------------------------------------------------------ records

    def test_records_list_the_sources_in_the_screen_order_with_lines_times_and_completed_items(self):
        events = lines({"type": "item.started", "item": {"id": "a"}}, {"type": "item.completed", "item": {"id": "a"}})
        offset = len(lines({"type": "item.started", "item": {"id": "a"}}).encode())
        trace = lines({"event": "provider.event", "observedAt": "2026-10-15T10:00:01Z",
                       "data": {"source": {"path": "/x/events.jsonl", "offsetBytes": offset}, "observedItemDurationMs": 7}})
        directory = self.run_directory(request_md="Request", state_json={"status": "completed"}, events_jsonl=events,
                                       trace_jsonl=trace, provider_jsonl=lines({"data": {}}) + '{"cut')
        snapshot = "prompt-" + "a" * 32 + ".json"
        (directory / snapshot).write_text("{}", encoding="utf-8")
        result = run_logs.records(self.location, [("worker-one", "run-one")], run_logs.Selection())["runs"][0]
        self.assertEqual([(entry["source"], entry["record"], entry["rank"], entry["expected"], entry["status"])
                          for entry in result["sources"]],
                         [("request.md", "request", 0, "always", "recorded"), ("state.json", "state", 1, "always", "recorded"),
                          ("events.jsonl", "events", 2, "always", "recorded"), ("trace.jsonl", "trace", 3, "never", "recorded"),
                          ("provider.jsonl", "provider", 4, "never", "recorded"),
                          ("receipt.json", "receipt", 5, "when-finished", "missing"),
                          ("result.md", "result", 6, "when-finished", "missing"),
                          ("trace-error.json", "trace-error", 7, "never", "missing"),
                          (snapshot, "snapshot", 8, "always", "recorded")])
        events_entry = self.source(result, "events.jsonl")
        self.assertEqual(events_entry["completed"], ["a"])
        self.assertNotIn("observed", events_entry["lines"][0])
        self.assertEqual(events_entry["lines"][1]["observed"], {"at": "2026-10-15T10:00:01Z", "durationMs": 7})
        # The wire transcript's lines are low-level: left out unless asked for, except the line that is not JSON.
        self.assertEqual(self.source(result, "provider.jsonl")["lines"], [{"line": 2, "text": '{"cut', "tail": True}])
        asked = run_logs.records(self.location, [("worker-one", "run-one")], run_logs.Selection(low_level=True))["runs"][0]
        self.assertEqual([row["line"] for row in self.source(asked, "provider.jsonl")["lines"]], [1, 2])
        self.assertEqual(self.source(result, "request.md")["text"], "Request")

    def test_filters_only_pre_select_and_keep_every_line_the_screen_could_show(self):
        events = lines({"type": "item.completed", "item": {"id": "a", "type": "agent_message", "text": "the needle"}},
                       {"type": "item.completed", "item": {"id": "b", "type": "agent_message", "text": "hay"}},
                       {"type": "tool.r\\u0065sult", "item": {}},
                       {"type": "native.delta", "text": "x", "item": {"status": "failed"}},
                       "{not json")
        self.run_directory(state_json={"status": "running"}, events_jsonl=events)

        def kept(**filters):
            result = run_logs.records(self.location, [("worker-one", "run-one")], run_logs.Selection(**filters))["runs"][0]
            return [row["line"] for row in self.source(result, "events.jsonl")["lines"]]

        self.assertEqual(kept(), [1, 2, 3, 4, 5])
        self.assertEqual(kept(search="NEEDLE"), [1, 3, 5], "matched text, an escaped event and the line that is not JSON")
        self.assertEqual(kept(search="worker-one"), [1, 2, 3, 4, 5], "the run's IDs match every record")
        self.assertEqual(kept(search="events.jsonl"), [1, 2, 3, 4, 5], "the source name is the event of records without one")
        self.assertEqual(kept(event="native"), [3, 4, 5], "escaped event-like values are kept")
        self.assertEqual(kept(errors_only=True), [4, 5])
        self.assertEqual(kept(search="needle hay"), [1, 2, 3, 4, 5], "a search with a space can span two parts")

    def test_unchanged_sources_are_not_parsed_again_and_an_omitted_transcript_is_not_read(self):
        directory = self.run_directory(events_jsonl=lines({"type": "a"}), provider_jsonl=lines({"data": {}}, "{bad"))
        cache: dict = {}
        selection = run_logs.Selection(errors_only=True)
        first = run_logs.records(self.location, [("worker-one", "run-one")], selection, cache)["runs"][0]
        self.assertEqual(cache["worker-one/run-one/provider.jsonl"]["invalid"], [[2, False]])
        self.assertEqual(cache["worker-one/run-one/events.jsonl"]["invalid"], [])
        original = run_logs.document
        read: list[str] = []
        run_logs.document = lambda folder, name: read.append(name) or original(folder, name)
        self.addCleanup(setattr, run_logs, "document", original)
        second = run_logs.records(self.location, [("worker-one", "run-one")], selection, cache)["runs"][0]
        self.assertEqual(self.source(second, "provider.jsonl")["lines"], self.source(first, "provider.jsonl")["lines"])
        self.assertEqual(read.count("provider.jsonl"), 1, "read again only to hand over its line that is not JSON")
        (directory / "provider.jsonl").write_text(lines({"data": {}}), encoding="utf-8")
        read.clear()
        run_logs.records(self.location, [("worker-one", "run-one")], selection, cache)
        self.assertEqual(cache["worker-one/run-one/provider.jsonl"]["invalid"], [])
        read.clear()
        third = run_logs.records(self.location, [("worker-one", "run-one")], selection, cache)["runs"][0]
        self.assertNotIn("provider.jsonl", read, "an all-JSON transcript whose lines are left out is not read")
        self.assertEqual(self.source(third, "provider.jsonl")["lines"], [])

    def test_unsafe_and_missing_runs(self):
        directory = self.run_directory()
        os.symlink(self.temporary, directory.parent / "linked")
        linked = run_logs.records(self.location, [("worker-one", "linked")], run_logs.Selection())["runs"][0]
        self.assertEqual(linked["snapshots"], {"status": "error", "error": run_logs.UNSAFE})
        self.assertTrue(all(entry["status"] == "error" for entry in linked["sources"]))
        missing = run_logs.records(self.location, [("worker-one", "absent")], run_logs.Selection())["runs"][0]
        self.assertTrue(all(entry["status"] == "missing" for entry in missing["sources"]))
        with self.assertRaises(ValueError):
            run_logs.records(self.location, [("../escape", "run")], run_logs.Selection())

    def test_requests_find_the_runs_that_record_a_message_reference(self):
        self.run_directory(run_id="run-a", request_md="Hi\n[Message reference: msg-1; receivedAt: now]")
        self.run_directory(run_id="run-b", request_md="Other\n[Message reference: msg-10; receivedAt: now]")
        self.assertEqual(run_logs.requests(self.location, "msg-1")["runs"], [{"agentId": "worker-one", "runId": "run-a"}])
        with self.assertRaises(ValueError):
            run_logs.requests(self.location, "../x")

    # ---------------------------------------------------------------------------------------------- read resources

    def test_read_resources_follow_the_usage_analysis_rules(self):
        skill = "/home/u/.codex/plugins/cache/af/agent-factory/1.0/skills/convention/SKILL.md"
        completed = lambda item: {"type": "item.completed", "item": item}
        content = lines(
            completed({"id": "1", "type": "command_execution", "command": f"/bin/zsh -lc 'cat docs/a.md | head -5 {skill}'"}),
            completed({"id": "1", "type": "command_execution", "command": f"/bin/zsh -lc 'cat docs/a.md | head -5 {skill}'"}),
            completed({"id": "2", "type": "mcp_tool_call", "tool": "claude.Read", "arguments": json.dumps({"file_path": "notes.txt"})}),
            completed({"id": "3", "type": "mcp_tool_call", "tool": "Skill", "arguments": {"skill": "document"}}),
            completed({"id": "4", "type": "command_execution", "command": "cat failed.md", "exit_code": 1}),
            completed({"id": "5", "type": "command_execution", "command": "cat <<EOF > x.md"}),
            "{partial")
        resources, partial = run_logs.resource_events(content)
        self.assertTrue(partial)
        self.assertEqual(resources, [
            {"name": "docs/a.md", "kind": "document", "action": "read", "count": 1},
            {"name": "agent-factory:convention", "kind": "skill", "action": "read", "count": 1},
            {"name": "notes.txt", "kind": "document", "action": "read", "count": 1},
            {"name": "document", "kind": "skill", "action": "invoke", "count": 1}])
        self.assertEqual(run_logs.summarize_command('/usr/bin/env bash -lc "echo hi"'), "echo hi")
        self.assertEqual(run_logs.summarize_read_activity("cat /p/projects/project-" + "a" * 32 + "/agents/w/runs/r/result.md"),
                         "Read run result")

    def test_analysis_reuses_unchanged_resources_and_reports_unsafe_events(self):
        directory = self.run_directory(events_jsonl=lines({"type": "item.completed", "item": {
            "id": "1", "type": "command_execution", "command": "cat a.md"}}))
        catalog = run_logs.logs_catalog(self.location, analysis=True)
        self.assertEqual(catalog["runs"][0]["analysis"]["resources"][0]["name"], "a.md")
        cached = json.loads((self.location.screen_root / run_logs.CACHE).read_text(encoding="utf-8"))
        self.assertIn("worker-one/run-one", cached["resources"])
        (directory / "events.jsonl").unlink()
        os.symlink(self.temporary / "elsewhere.jsonl", directory / "events.jsonl")
        (self.temporary / "elsewhere.jsonl").write_text("{}", encoding="utf-8")
        again = run_logs.logs_catalog(self.location, analysis=True)["runs"][0]["analysis"]
        self.assertEqual((again["status"], again.get("resources")), ("error", None))

    # ------------------------------------------------------------------------------------------------------ command

    def test_screen_command_prints_the_reads(self):
        self.run_directory(state_json={"agentId": "worker-one", "runId": "run-one"}, events_jsonl=lines({"type": "a"}))

        def command(*args):
            return subprocess.run([sys.executable, str(PLUGIN / "scripts" / "screen.py"), *args, "--project-root", str(self.project)],
                                  capture_output=True, text=True, env={**os.environ})

        catalog = command("log-catalog")
        self.assertEqual(catalog.returncode, 0, catalog.stdout + catalog.stderr)
        self.assertEqual(json.loads(catalog.stdout)["runs"][0]["runId"], "run-one")
        records = command("log-records", "--run=worker-one/run-one", "--search=-a")
        self.assertEqual(records.returncode, 0, records.stdout + records.stderr)
        self.assertEqual(json.loads(records.stdout)["runs"][0]["agentId"], "worker-one")
        refused = command("log-records", "--run=../x/run")
        self.assertEqual((refused.returncode, json.loads(refused.stdout)["error"]["code"]), (2, "invalid_arguments"))
        self.assertEqual(json.loads(command("log-requests", "--reference=msg-1").stdout), {"runs": []})


if __name__ == "__main__":
    unittest.main()
