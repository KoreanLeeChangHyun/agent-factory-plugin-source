import json
import multiprocessing
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from storage import paths as runtime_paths
from storage.errors import ContractError
from conductor import domains

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def runtime_root(home, code):
    """Writes are confined to a pinned managed runtime, so tests bind a real isolated one."""
    code.mkdir(parents=True, exist_ok=True)
    return Path(runtime_paths.resolve(code, create=True, home=home)["runtimeRoot"])


def _concurrent_ai_link(home, code, index):
    domains.link_dispatch(runtime_root(Path(home), Path(code)), f"work-{index}", "shared area", f"run-{index}")


class ProjectDomainTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name) / "home"
        self.code = Path(self.temporary.name) / "project-a"
        self.root = runtime_root(self.home, self.code)

    def test_main_proposes_and_only_the_human_accepts_merges_archives_or_deletes(self):
        proposed = domains.link_dispatch(self.root, "work-a", "Control screen", "run-1")["domainId"]
        target = domains.link_dispatch(self.root, "work-b", "Extension UI", "run-2")["domainId"]
        listed = {item["id"]: item for item in domains.read(self.root)["domains"]}
        self.assertTrue(listed[proposed]["proposed"] and listed[target]["proposed"])
        for call in (lambda: domains.accept(self.root, target, "ai", "run-3"),
                     lambda: domains.merge(self.root, proposed, target, "ai", "run-3"),
                     lambda: domains.archive(self.root, target, "ai", "run-3"),
                     lambda: domains.delete(self.root, target, "ai", "run-3")):
            with self.assertRaises(ContractError) as refused:
                call()
            self.assertEqual(refused.exception.code, "domain_protected")
        domains.accept(self.root, target, "human", "control-center")
        self.assertNotIn("proposed", next(d for d in domains.read(self.root)["domains"] if d["id"] == target))

        # Merge moves workers and keeps the merged names linked; Main's later dispatch under the old name reuses it.
        merged = domains.merge(self.root, proposed, target, "human", "control-center")
        document = domains.read(self.root)
        self.assertEqual(merged["movedAgents"], ["work-a"])
        self.assertEqual([d["id"] for d in document["domains"] if not d.get("common")], [target])
        self.assertEqual(next(d for d in document["domains"] if d["id"] == target)["aliases"], ["Control screen"])
        self.assertEqual(document["assignments"]["work-a"]["domainId"], target)
        self.assertEqual(domains.link_dispatch(self.root, "work-c", "control screen", "run-4")["domainId"], target)
        self.assertEqual(document["history"][-1]["action"], "merge")
        self.assertEqual(document["mergedDomains"][proposed]["mergedInto"], target)
        self.assertEqual(domains.resolve(document, proposed)["id"], target, "a recorded merged ID follows the merge")

        # Archive keeps members but refuses new placements; restore reopens it.
        domains.archive(self.root, target, "human", "control-center")
        with self.assertRaises(ContractError) as closed:
            domains.link_dispatch(self.root, "work-d", "Extension UI", "run-5")
        self.assertEqual(closed.exception.code, "domain_archived")
        self.assertIsNone(domains.membership(domains.read(self.root), "work-a"), "archived members stay placed")
        domains.archive(self.root, target, "human", "control-center", restore=True)
        domains.link_dispatch(self.root, "work-d", "Extension UI", "run-5")

        # Only an empty domain is deleted; a merge target must be a different, open domain.
        empty = domains.create(self.root, "Spare", "human", "control-center")["domainId"]
        with self.assertRaises(ContractError) as busy:
            domains.delete(self.root, target, "human", "control-center")
        self.assertEqual(busy.exception.code, "domain_in_use")
        with self.assertRaises(ContractError) as invalid:
            domains.merge(self.root, target, target, "human", "control-center")
        self.assertEqual(invalid.exception.code, "domain_merge_invalid")
        domains.delete(self.root, empty, "human", "control-center")
        self.assertNotIn(empty, [d["id"] for d in domains.read(self.root)["domains"]])
        self.assertIsNone(domains.resolve(domains.read(self.root), empty))

        # A chain of merges still resolves the first ID to the domain that holds its workers now.
        final = domains.create(self.root, "Product UI", "human", "control-center")["domainId"]
        domains.merge(self.root, target, final, "human", "control-center")
        document = domains.read(self.root)
        self.assertEqual(document["mergedDomains"][proposed]["mergedInto"], final)
        self.assertEqual(domains.resolve(document, proposed)["id"], final)
        self.assertEqual(document["assignments"]["work-a"]["domainId"], final)

    def test_human_create_classify_rename_and_move_persist_with_history(self):
        created = domains.create(self.root, "extension UI", "human", "control-center")
        domain_id = created["domainId"]
        domains.assign(self.root, "work-legacy", domain_id, "human", "control-center", created["revision"])
        renamed = domains.rename(self.root, domain_id, "Extension surfaces", "human", "control-center")
        other = domains.create(self.root, "plugin runtime", "human", "control-center")
        domains.assign(self.root, "work-legacy", other["domainId"], "human", "control-center")
        stored = domains.read(self.root)  # A fresh read stands in for reload/restart.
        self.assertEqual(stored["assignments"]["work-legacy"]["domainId"], other["domainId"])
        first = next(item for item in stored["domains"] if item["id"] == domain_id)
        self.assertEqual((first["name"], first["aliases"]), ("Extension surfaces", ["extension UI"]))
        self.assertEqual(domains.find(stored, "EXTENSION ui")["id"], domain_id, "Former names keep recorded tasks linked")
        self.assertEqual([event["action"] for event in stored["history"]], ["create", "assign", "rename", "create", "assign"])
        self.assertTrue(all(event["actor"] == "human" and event["source"] for event in stored["history"]))
        self.assertGreater(stored["revision"], renamed["revision"])

    def test_names_are_validated_and_never_duplicated_or_merged(self):
        first = domains.create(self.root, "extension UI", "human", "control-center")["domainId"]
        second = domains.create(self.root, "plugin runtime", "human", "control-center")["domainId"]
        for name in ("", " padded", "two\nlines", "x" * 81, None):
            with self.subTest(name=name), self.assertRaises(ContractError):
                domains.create(self.root, name, "human", "control-center")
        with self.assertRaises(ContractError) as taken:
            domains.create(self.root, "Extension  UI", "human", "control-center")
        self.assertEqual(taken.exception.code, "domain_name_taken")
        with self.assertRaises(ContractError) as merge:
            domains.rename(self.root, second, "extension ui", "human", "control-center")
        self.assertEqual(merge.exception.code, "domain_name_taken")
        reused = domains.create(self.root, "EXTENSION UI", "ai", "run-1")
        self.assertEqual((reused["domainId"], reused["reused"]), (first, True))
        self.assertEqual(len([d for d in domains.read(self.root)["domains"] if not d.get("common")]), 2)
        for actor, source in (("robot", "x"), ("human", " ")):
            with self.subTest(actor=actor), self.assertRaises(ContractError):
                domains.create(self.root, "new", actor, source)
        with self.assertRaises(ContractError):
            domains.assign(self.root, "../escape", first, "human", "control-center")
        with self.assertRaises(ContractError):
            domains.assign(self.root, "work-a", "domain-0000000000ff", "human", "control-center")

    def test_ai_reuses_or_creates_but_never_overrides_human_edits(self):
        link = domains.link_dispatch(self.root, "work-new", "plugin runtime", "loop one")
        self.assertEqual((link["reused"], link["assigned"], link["member"]), (False, True, True))
        again = domains.link_dispatch(self.root, "work-other", "Plugin Runtime", "loop two")
        self.assertEqual((again["domainId"], again["reused"]), (link["domainId"], True))
        ai_named = link["domainId"]
        domains.rename(self.root, ai_named, "runtime core", "ai", "run-3")  # Main may rename its own domain.
        domains.rename(self.root, ai_named, "Plugin runtime", "human", "control-center")
        with self.assertRaises(ContractError) as renamed:
            domains.rename(self.root, ai_named, "runtime", "ai", "run-4")
        self.assertEqual(renamed.exception.code, "domain_protected")
        human = domains.create(self.root, "extension UI", "human", "control-center")["domainId"]
        domains.assign(self.root, "work-new", human, "human", "control-center")
        protected = domains.link_dispatch(self.root, "work-new", "plugin runtime", "loop three")
        self.assertEqual((protected["assigned"], protected["protectedDomainId"], protected["member"]), (False, human, True))
        with self.assertRaises(ContractError) as moved:
            domains.assign(self.root, "work-new", ai_named, "ai", "run-5")
        self.assertEqual(moved.exception.code, "domain_protected")
        stored = domains.read(self.root)
        self.assertEqual(stored["assignments"]["work-new"]["domainId"], human)
        self.assertEqual(next(item for item in stored["domains"] if item["id"] == ai_named)["name"], "Plugin runtime")

    def test_no_write_leaves_a_worker_without_a_real_domain(self):
        human = domains.create(self.root, "extension UI", "human", "control-center")
        domains.assign(self.root, "work-a", human["domainId"], "human", "control-center")
        before = (self.root / domains.FILE).read_text()
        for actor in ("human", "ai"):
            with self.subTest(actor=actor), self.assertRaises(ContractError) as unplaced:
                domains.assign(self.root, "work-a" if actor == "human" else "work-b", None, actor, "x")
            self.assertEqual(unplaced.exception.code, "domain_membership_required")
        # Names that mean "no domain" are refused for everyone; Main must also avoid catch-all names.
        for name in ("미분류", "Unclassified", "무소속", "UNASSIGNED", "none"):
            for actor in ("human", "ai"):
                with self.subTest(name=name, actor=actor), self.assertRaises(ContractError) as reserved:
                    domains.create(self.root, name, actor, "x")
                self.assertEqual(reserved.exception.code, "domain_name_reserved")
        for name in ("기타", "기본", "Default", "misc", "General"):
            with self.subTest(name=name), self.assertRaises(ContractError) as catch_all:
                domains.link_dispatch(self.root, "work-c", name, "loop one")
            self.assertEqual(catch_all.exception.code, "domain_name_reserved")
        with self.assertRaises(ContractError) as rename:
            domains.rename(self.root, human["domainId"], "미분류", "human", "control-center")
        self.assertEqual(rename.exception.code, "domain_name_reserved")
        with self.assertRaises(ContractError) as missing:
            domains.assign(self.root, "work-b", "domain-0000000000ff", "ai", "x")
        self.assertEqual(missing.exception.code, "domain_missing")
        self.assertEqual((self.root / domains.FILE).read_text(), before, "Refused writes change nothing")
        self.assertNotIn("work-c", domains.read(self.root)["assignments"])
        # The Human's own name for a work area is theirs; only Main is held to a specific area.
        self.assertFalse(domains.create(self.root, "Other tools", "human", "control-center")["reused"])

        def drop_domain(document):
            document["domains"] = [item for item in document["domains"] if item["id"] != human["domainId"]]
            return {}

        def drop_member(document):
            document["assignments"].pop("work-a")
            return {}
        for change, code in ((drop_domain, "domain_in_use"), (drop_member, "domain_membership_required")):
            with self.subTest(change=change.__name__), self.assertRaises(ContractError) as kept:
                domains._mutate(self.root, None, change)
            self.assertEqual(kept.exception.code, code)
        self.assertEqual(domains.read(self.root)["assignments"]["work-a"]["domainId"], human["domainId"])

    def write_legacy_store(self):
        """A store written before membership was required, plus worker records the runtime already holds."""
        human = {"actor": "human", "at": "2026-10-01T00:00:00Z", "source": "control-center"}
        ai = {"actor": "ai", "at": "2026-10-01T00:00:00Z", "source": "loop old"}
        document = domains.empty()
        document["revision"] = 7
        document["domains"] = [
            {"id": "domain-aaaaaaaaaaaa", "name": "Extension surfaces", "aliases": ["extension UI"], "createdBy": human, "nameSetBy": human},
            {"id": "domain-bbbbbbbbbbbb", "name": "미분류", "aliases": [], "provisional": True, "createdBy": human, "nameSetBy": human}]
        document["assignments"] = {
            "work-placed": {"domainId": "domain-aaaaaaaaaaaa", "setBy": human},
            "work-human-null": {"domainId": None, "setBy": human},
            "work-in-provisional": {"domainId": "domain-bbbbbbbbbbbb", "setBy": ai},
            "work-dangling": {"domainId": "domain-cccccccccccc", "setBy": ai}}
        document["removedWorkers"] = {"work-removed": {"removedBy": human}}
        document["history"] = [{**human, "action": "create", "domainId": "domain-aaaaaaaaaaaa", "name": "extension UI", "revision": 1}]
        (self.root / domains.FILE).write_text(json.dumps(document))

        def worker(agent_id, role="work", runs=(), loops=()):
            directory = self.root / "agents" / agent_id
            directory.mkdir(parents=True)
            (directory / "session.json").write_text(json.dumps({"agentId": agent_id, "role": role}))
            for index, name in enumerate(runs):
                (directory / "runs" / f"run-{index}").mkdir(parents=True)
                allocation = {} if name is None else {"domain": name}
                (directory / "runs" / f"run-{index}" / "state.json").write_text(json.dumps({"taskBinding": {"allocation": allocation}}))
            for index, name in enumerate(loops):
                (directory / "loops" / f"loop-{index}").mkdir(parents=True)
                (directory / "loops" / f"loop-{index}" / "state.json").write_text(json.dumps(
                    {"status": "completed", "workflow": {"tasks": [{"id": "task-1", "allocation": {"domain": name}}]}}))
        worker("work-old-ui", runs=["EXTENSION ui", None], loops=["extension UI"])  # One area, by a former name.
        worker("work-old-docs", runs=["docs site"])  # One area not in the list yet.
        worker("work-old-mixed", runs=["docs site", "plugin runtime"])  # Ambiguous: two areas.
        worker("work-old-none", runs=[None])  # No recorded area at all.
        worker("work-old-reserved", runs=["미분류"])  # A recorded "no domain" name is no evidence.
        worker("verify-old", role="verification", runs=["plugin runtime"])
        worker("work-human-null", runs=["plugin runtime"])
        worker("work-removed", runs=[None])
        worker("main-0000", role="main", runs=["plugin runtime"])  # Main is not a worker.
        return document

    def test_legacy_entries_are_kept_reported_and_recovered_only_from_evidence(self):
        original = self.write_legacy_store()
        reasons = {item["agentId"]: item["reason"] for item in domains.unresolved(self.root)}
        self.assertEqual(reasons, {
            "work-human-null": "legacy-unclassified", "work-in-provisional": "unnamed-domain", "work-dangling": "missing-domain",
            "work-old-ui": "unassigned", "work-old-docs": "unassigned", "work-old-mixed": "unassigned", "work-old-none": "unassigned",
            "work-old-reserved": "unassigned", "verify-old": "unassigned", "work-removed": "unassigned"})
        self.assertTrue(next(item for item in domains.unresolved(self.root) if item["agentId"] == "work-removed")["removed"],
                        "Removed workers stay visible as unresolved, never hidden")
        preview = domains.recover(self.root, "ai", "run-recover", dry_run=True)
        self.assertEqual(json.loads((self.root / domains.FILE).read_text()), original, "A dry run writes nothing")
        self.assertEqual({item["agentId"] for item in preview["recovered"]}, {"work-old-ui", "work-old-docs", "verify-old"})
        with self.assertRaises(ContractError) as stale:
            domains.recover(self.root, "ai", "run-recover", expected_revision=6)
        self.assertEqual(stale.exception.code, "domain_conflict")
        recovered = domains.recover(self.root, "ai", "run-recover", expected_revision=7)
        stored = domains.read(self.root)
        placed = {item["agentId"]: item for item in recovered["recovered"]}
        self.assertEqual(placed["work-old-ui"]["domainId"], "domain-aaaaaaaaaaaa", "A former name reuses the renamed domain")
        self.assertIn("run run-0", placed["work-old-ui"]["evidence"])
        docs = domains.find(stored, "docs site")
        self.assertEqual((stored["assignments"]["work-old-docs"]["domainId"], docs["createdBy"]["source"]), (docs["id"], "run-recover"))
        self.assertEqual(stored["assignments"]["verify-old"]["domainId"], domains.find(stored, "plugin runtime")["id"])
        left = {item["agentId"]: item for item in recovered["unresolved"]}
        self.assertEqual(set(left), {"work-human-null", "work-in-provisional", "work-dangling", "work-old-mixed", "work-old-none",
                                     "work-old-reserved", "work-removed"})
        self.assertEqual(left["work-old-mixed"]["candidates"], ["docs site", "plugin runtime"])
        self.assertEqual(left["work-human-null"]["candidates"], ["plugin runtime"], "Evidence is offered, not applied over the Human")
        # Every original entry, domain and history event is preserved as it was.
        for agent_id, entry in original["assignments"].items():
            self.assertEqual(stored["assignments"][agent_id], entry)
        self.assertEqual([d for d in stored["domains"] if not d.get("common")][:2], original["domains"])
        self.assertEqual(stored["history"][0], original["history"][0])
        self.assertEqual(stored["removedWorkers"], original["removedWorkers"])
        self.assertEqual(domains.recover(self.root, "ai", "run-again")["recovered"], [], "Recovery is idempotent")

        # Explicit choices resolve the rest; Main still cannot override the Human's legacy choice.
        with self.assertRaises(ContractError) as protected:
            domains.assign(self.root, "work-human-null", docs["id"], "ai", "run-x")
        self.assertEqual(protected.exception.code, "domain_protected")
        self.assertFalse(domains.link_dispatch(self.root, "work-human-null", "docs site", "loop x")["member"])
        with self.assertRaises(ContractError) as unnamed:
            domains.assign(self.root, "work-old-none", "domain-bbbbbbbbbbbb", "human", "control-center")
        self.assertEqual(unnamed.exception.code, "domain_name_required")
        domains.assign(self.root, "work-human-null", docs["id"], "human", "control-center")
        domains.assign(self.root, "work-dangling", docs["id"], "ai", "run-x")
        domains.link_dispatch(self.root, "work-old-mixed", "plugin runtime", "run-x")
        domains.rename(self.root, "domain-bbbbbbbbbbbb", "Release tooling", "human", "control-center")
        remaining = {item["agentId"] for item in domains.unresolved(self.root)}
        self.assertEqual(remaining, {"work-old-none", "work-old-reserved", "work-removed"})

    def test_cli_refuses_unclassified_options_and_reports_unresolved_workers(self):
        home = Path(self.temporary.name) / "cli-home-2"
        project = Path(self.temporary.name) / "code-2"
        project.mkdir()
        environment = {**os.environ, "AGENT_FACTORY_HOME": str(home)}

        def run(*arguments):
            output = subprocess.run([sys.executable, str(SCRIPTS / arguments[0]), *arguments[1:], "--project-root", str(project)],
                                    capture_output=True, text=True, env=environment, check=False)
            return output.returncode, json.loads(output.stdout)

        def code_of(document):
            return document["error"]["code"] if isinstance(document.get("error"), dict) else document.get("code")
        self.assertEqual(run("exec.py", "init")[0], 0)
        code, created = run("domains.py", "create", "--actor", "human", "--source", "control-center", "--name", "extension UI")
        self.assertEqual(code, 0)
        for arguments in (("create", "--actor", "human", "--source", "control-center", "--placeholder"),
                          ("assign", "--actor", "human", "--source", "control-center", "--agent", "work-a", "--unclassified")):
            with self.subTest(command=arguments[0]):
                code, error = run("domains.py", *arguments)
                self.assertEqual((code, code_of(error)), (1, "domain_membership_required"))
        code, error = run("domains.py", "link", "--actor", "ai", "--source", "run-1", "--agent", "work-a", "--name", "미분류")
        self.assertEqual((code, code_of(error)), (1, "domain_name_reserved"))
        code, error = run("domains.py", "assign", "--actor", "human", "--source", "control-center", "--agent", "work-a")
        self.assertEqual((code, code_of(error)), (1, "invalid_arguments"))
        code, listed = run("domains.py", "list")
        self.assertEqual((code, listed["unresolved"], listed["domains"]["revision"]), (0, [], created["revision"]))
        runtime = Path(runtime_paths.resolve(project, home=home)["runtimeRoot"])
        (runtime / "agents" / "work-old" / "runs" / "run-1").mkdir(parents=True)
        (runtime / "agents" / "work-old" / "session.json").write_text(json.dumps({"agentId": "work-old", "role": "work"}))
        (runtime / "agents" / "work-old" / "runs" / "run-1" / "state.json").write_text(json.dumps({"taskBinding": {"allocation": {"domain": "Extension UI"}}}))
        code, listed = run("domains.py", "list")
        self.assertEqual(listed["unresolved"], [{"agentId": "work-old", "reason": "unassigned"}])
        code, preview = run("domains.py", "recover", "--actor", "ai", "--source", "run-2", "--dry-run")
        self.assertEqual((code, preview["dryRun"], preview["domains"]["revision"]), (0, True, created["revision"]))
        code, recovered = run("domains.py", "recover", "--actor", "ai", "--source", "run-2", "--expected-revision", str(created["revision"]))
        self.assertEqual((code, recovered["recovered"][0]["domainId"], recovered["unresolved"]), (0, created["domainId"], []))
        code, listed = run("domains.py", "list")
        self.assertEqual((listed["unresolved"], listed["domains"]["assignments"]["work-old"]["domainId"]), ([], created["domainId"]))

    def test_stale_revision_conflicts_and_concurrent_writers_lose_nothing(self):
        first = domains.create(self.root, "extension UI", "human", "control-center")
        domains.create(self.root, "plugin runtime", "ai", "run-1")
        with self.assertRaises(ContractError) as stale:
            domains.rename(self.root, first["domainId"], "UI", "human", "control-center", first["revision"])
        self.assertEqual(stale.exception.code, "domain_conflict")
        self.assertEqual(domains.find(domains.read(self.root), "extension UI")["id"], first["domainId"])
        context = multiprocessing.get_context("spawn")
        with context.Pool(4) as pool:
            pool.starmap(_concurrent_ai_link, [(str(self.home), str(self.code), index) for index in range(8)])
        stored = domains.read(self.root)
        self.assertEqual([item["name"] for item in stored["domains"]].count("shared area"), 1)
        self.assertEqual(len([agent for agent in stored["assignments"] if agent.startswith("work-")]), 8)
        self.assertEqual(stored["revision"], 2 + 1 + 8)

    def test_remove_worker_hides_only_stopped_workers_and_keeps_their_records(self):
        agent = self.root / "agents" / "work-done"
        (agent / "runs" / "run-1").mkdir(parents=True)
        (agent / "runs" / "run-1" / "state.json").write_text(json.dumps({"status": "completed"}))
        (agent / "runs" / "run-1" / "result.md").write_text("result kept")
        busy = self.root / "agents" / "work-busy"
        (busy / "loops" / "loop-1").mkdir(parents=True)
        (busy / "loops" / "loop-1" / "state.json").write_text(json.dumps({"status": "active"}))
        running = self.root / "agents" / "work-running"
        (running / "runs" / "run-2").mkdir(parents=True)
        (running / "runs" / "run-2" / "state.json").write_text(json.dumps({"status": "cancelling"}))
        removed = domains.remove_worker(self.root, "work-done", "human", "control-center")
        self.assertTrue(removed["removed"])
        again = domains.remove_worker(self.root, "work-done", "human", "control-center")
        self.assertEqual(again["revision"], removed["revision"], "A repeated removal changes nothing")
        for agent_id in ("work-busy", "work-running"):
            with self.subTest(agent=agent_id), self.assertRaises(ContractError) as error:
                domains.remove_worker(self.root, agent_id, "human", "control-center")
            self.assertEqual(error.exception.code, "worker_running")
        with self.assertRaises(ContractError):
            domains.remove_worker(self.root, "work-done-2", "ai", "run-1")
        with self.assertRaises(ContractError) as stale:
            domains.remove_worker(self.root, "work-other", "human", "control-center", removed["revision"] - 1)
        self.assertEqual(stale.exception.code, "domain_conflict")
        stored = domains.read(self.root)
        self.assertEqual(list(stored["removedWorkers"]), ["work-done"])
        self.assertEqual(stored["removedWorkers"]["work-done"]["removedBy"]["actor"], "human")
        self.assertEqual((agent / "runs" / "run-1" / "result.md").read_text(), "result kept", "Records stay")
        legacy = runtime_root(self.home, Path(self.temporary.name) / "legacy")
        document = domains.empty(); document.pop("removedWorkers")
        (legacy / domains.FILE).write_text(json.dumps(document))
        self.assertEqual(domains.read(legacy)["removedWorkers"], {}, "Stores without removals still read")
        domains.ensure_active(self.root, "work-other")
        with self.assertRaises(ContractError) as refused:
            domains.ensure_active(self.root, "work-done")
        self.assertEqual(refused.exception.code, "worker_removed")

    def test_removed_session_limit_fields_are_dropped_and_history_kept(self):
        created = domains.create(self.root, "Coordination", "human", "control-center")
        document = json.loads((self.root / domains.FILE).read_text())
        document["domains"][0]["maxSessions"] = 1
        document["sessionPools"] = {created["domainId"]: ["work-a"]}
        document["history"].append({"actor": "human", "at": "2026-10-20T00:00:00Z", "source": "control-center",
                                    "action": "capacity", "domainId": created["domainId"], "maxSessions": 1})
        (self.root / domains.FILE).write_text(json.dumps(document))
        read = domains.read(self.root)
        self.assertNotIn("sessionPools", read)
        self.assertNotIn("maxSessions", read["domains"][0])
        domains.rename(self.root, created["domainId"], "Coordination work", "human", "control-center")
        stored = json.loads((self.root / domains.FILE).read_text())
        self.assertNotIn("sessionPools", stored)
        self.assertNotIn("maxSessions", stored["domains"][0])
        self.assertIn("capacity", [event["action"] for event in stored["history"]], "Earlier settings stay in the history")

    def test_projects_are_separate_and_invalid_stores_are_rejected(self):
        domains.create(self.root, "extension UI", "human", "control-center")
        other = runtime_root(self.home, Path(self.temporary.name) / "project-b")
        self.assertNotEqual(other, self.root)
        self.assertEqual([d["name"] for d in domains.read(other)["domains"]], [domains.COMMON_NAME])
        (other / domains.FILE).write_text(json.dumps({"schemaVersion": 9}))
        with self.assertRaises(ContractError):
            domains.create(other, "x", "human", "control-center")
        self.assertEqual(json.loads((other / domains.FILE).read_text()), {"schemaVersion": 9}, "Failed writes leave the store unchanged")

    def test_cli_round_trip_in_an_isolated_runtime(self):
        home = Path(self.temporary.name) / "cli-home"
        project = Path(self.temporary.name) / "code"
        project.mkdir()
        environment = {**os.environ, "AGENT_FACTORY_HOME": str(home)}

        def run(*arguments):
            output = subprocess.run([sys.executable, str(SCRIPTS / arguments[0]), *arguments[1:], "--project-root", str(project)],
                                    capture_output=True, text=True, env=environment, check=False)
            return output.returncode, json.loads(output.stdout)
        self.assertEqual(run("exec.py", "init")[0], 0)
        code, created = run("domains.py", "create", "--actor", "human", "--source", "control-center", "--name", "extension UI")
        self.assertEqual(code, 0)
        code, linked = run("domains.py", "link", "--actor", "ai", "--source", "run-1", "--agent", "work-a", "--name", "Extension UI")
        self.assertEqual((code, linked["domainId"], linked["reused"]), (0, created["domainId"], True))
        code, error = run("domains.py", "rename", "--actor", "ai", "--source", "run-2", "--domain-id", created["domainId"], "--name", "UI")
        self.assertEqual((code, error["error"]["code"] if isinstance(error.get("error"), dict) else error.get("code")), (1, "domain_protected"))
        code, listed = run("domains.py", "list")
        self.assertEqual(listed["domains"]["assignments"]["work-a"]["domainId"], created["domainId"])


    def test_every_project_has_one_common_domain_that_is_never_deleted(self):
        listed = domains.read(self.root)
        self.assertEqual([(d["id"], d["name"], d.get("common")) for d in listed["domains"]],
                         [(domains.COMMON_ID, domains.COMMON_NAME, True)], "Listed before any write")
        self.assertFalse((self.root / domains.FILE).exists(), "Reading writes nothing")
        # Usable at once: Main reuses it by name and places workers in it; the first write stores it.
        linked = domains.link_dispatch(self.root, "work-a", "공통", "run-1")
        self.assertEqual((linked["domainId"], linked["reused"]), (domains.COMMON_ID, True))
        stored = json.loads((self.root / domains.FILE).read_text())
        self.assertEqual([d["id"] for d in stored["domains"] if d.get("common")], [domains.COMMON_ID])
        other = domains.create(self.root, "Docs", "human", "control-center")["domainId"]
        for call in (lambda: domains.delete(self.root, domains.COMMON_ID, "human", "control-center"),
                     lambda: domains.merge(self.root, domains.COMMON_ID, other, "human", "control-center")):
            with self.subTest(call=call), self.assertRaises(ContractError) as kept:
                call()
            self.assertEqual(kept.exception.code, "domain_common_protected")
        with self.assertRaises(ContractError) as renamed:
            domains.rename(self.root, domains.COMMON_ID, "Shared", "ai", "run-2")
        self.assertEqual(renamed.exception.code, "domain_protected")
        # The Human may rename it; it stays the one common domain, and no second one appears.
        domains.rename(self.root, domains.COMMON_ID, "Shared work", "human", "control-center")
        document = domains.read(self.root)
        self.assertEqual([(d["id"], d["name"]) for d in document["domains"] if d.get("common")], [(domains.COMMON_ID, "Shared work")])
        self.assertEqual(domains.find(document, domains.COMMON_NAME)["id"], domains.COMMON_ID, "The former name stays linked")

    def test_an_existing_domain_with_the_common_name_becomes_the_common_domain(self):
        # A store written before the common domain existed, holding the Human's own "공통" domain.
        by = {"actor": "human", "at": "2026-10-01T00:00:00Z", "source": "control-center"}
        made = {"id": "domain-aaaaaaaaaaaa", "name": "공통", "aliases": [], "createdBy": by, "nameSetBy": by}
        (self.root / domains.FILE).write_text(json.dumps({**domains.empty(), "domains": [made], "revision": 3}))
        listed = domains.read(self.root)["domains"]
        self.assertEqual([(d["id"], d.get("common")) for d in listed], [(made["id"], True)])

    def _main_session(self, agent_id):
        directory = self.root / "agents" / agent_id
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "session.json").write_text(json.dumps({"agentId": agent_id, "role": "main"}))

    def test_conductor_sessions_are_labeled_with_domains_and_human_labels_win(self):
        for agent_id in ("main-chat", "main-chat-c1", "main-chat-c2", "main-other"):
            self._main_session(agent_id)
        (self.root / "agents" / "work-a").mkdir(parents=True)
        (self.root / "agents" / "work-a" / "session.json").write_text(json.dumps({"role": "work"}))
        listed = domains.conductors(self.root, "main-chat-c2")
        self.assertEqual((listed["primary"], [s["agentId"] for s in listed["sessions"]]),
                         ("main-chat", ["main-chat", "main-chat-c1", "main-chat-c2"]))
        # Main labels by name (reused, or created as proposed) or by ID; a worker is not a conductor session.
        first = domains.label_conductor(self.root, "main-chat", "ai", "run-1", name="Extension UI")["domainId"]
        domains.label_conductor(self.root, "main-chat-c1", "ai", "run-1", domain_id=domains.COMMON_ID)
        self.assertTrue(next(d for d in domains.read(self.root)["domains"] if d["id"] == first)["proposed"])
        with self.assertRaises(ContractError) as worker:
            domains.label_conductor(self.root, "work-a", "ai", "run-1", name="Extension UI")
        self.assertEqual(worker.exception.code, "conductor_unknown")
        with self.assertRaises(ContractError) as several:
            domains.label_conductor(self.root, "main-chat", "ai", "run-1", name="x", clear=True)
        self.assertEqual(several.exception.code, "domain_label_invalid")
        labels = {s["agentId"]: s.get("name") for s in domains.conductors(self.root, "main-chat")["sessions"]}
        self.assertEqual(labels, {"main-chat": "Extension UI", "main-chat-c1": domains.COMMON_NAME, "main-chat-c2": None})
        # The Human's label is protected from Main; the Human may change or clear it.
        docs = domains.create(self.root, "Docs", "human", "control-center")["domainId"]
        domains.label_conductor(self.root, "main-chat-c2", "human", "control-center", domain_id=docs)
        for call in (lambda: domains.label_conductor(self.root, "main-chat-c2", "ai", "run-2", name="Extension UI"),
                     lambda: domains.label_conductor(self.root, "main-chat-c2", "ai", "run-2", clear=True)):
            with self.subTest(call=call), self.assertRaises(ContractError) as protected:
                call()
            self.assertEqual(protected.exception.code, "domain_protected")
        self.assertEqual(domains.label_conductor(self.root, "main-chat-c2", "ai", "run-2", domain_id=docs)["domainId"], docs)
        # A labeled domain is not deleted from under its sessions; a merge carries the labels along.
        with self.assertRaises(ContractError) as in_use:
            domains.delete(self.root, docs, "human", "control-center")
        self.assertEqual(in_use.exception.code, "domain_in_use")
        merged = domains.merge(self.root, first, docs, "human", "control-center")
        self.assertEqual(merged["relabeledConductors"], ["main-chat"])
        self.assertEqual(domains.read(self.root)["conductors"]["main-chat"]["domainId"], docs)
        domains.label_conductor(self.root, "main-chat-c2", "human", "control-center", clear=True)
        self.assertNotIn("main-chat-c2", domains.read(self.root)["conductors"])
        self.assertEqual(domains.read(self.root)["history"][-1]["action"], "unlabel-conductor")

    def test_conductor_commands_run_from_the_cli(self):
        self._main_session("main-cli")
        command = [sys.executable, str(SCRIPTS / "domains.py"), "--project-root", str(self.code), "--runtime-home", str(self.home)]
        labeled = subprocess.run(command[:2] + ["label-conductor"] + command[2:] + ["--actor", "ai", "--source", "run-1",
                                 "--agent", "main-cli", "--name", "공통"], capture_output=True, text=True, check=False)
        self.assertEqual(labeled.returncode, 0, labeled.stdout + labeled.stderr)
        self.assertEqual(json.loads(labeled.stdout)["domainId"], domains.COMMON_ID)
        listed = subprocess.run(command[:2] + ["conductors"] + command[2:] + ["--agent", "main-cli"],
                                capture_output=True, text=True, check=False)
        self.assertEqual(json.loads(listed.stdout)["sessions"], [{"agentId": "main-cli", "domainId": domains.COMMON_ID,
                                                                 "name": domains.COMMON_NAME,
                                                                 "setBy": json.loads(listed.stdout)["sessions"][0]["setBy"]}])

if __name__ == "__main__":
    unittest.main()
