"""The composer's /Skill and custom command, @ file references and image limits for every provider (design-main-chat 27)."""
import runtime_test_home  # noqa: F401 - imported for its side effect: isolates the runtime home
import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from native_fixtures import runtime
from execution.context import input_references as refs


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class CommandDiscoveryTests(unittest.TestCase):
    def test_claude_lists_project_and_user_skills_then_namespaced_commands(self):
        with tempfile.TemporaryDirectory() as directory:
            root, home = Path(directory) / "p", Path(directory) / "h"
            write(root / ".claude/skills/review/SKILL.md", "---\nname: review\ndescription: Review the diff\nargument-hint: [path]\n---\nReview $ARGUMENTS\n")
            write(root / ".claude/skills/hidden/SKILL.md", "---\ndescription: background\nuser-invocable: false\n---\nx\n")
            write(home / ".claude/skills/review/SKILL.md", "---\ndescription: user copy\n---\nx\n")
            write(home / ".claude/skills/notes/SKILL.md", "# Notes skill\nbody\n")
            write(root / ".claude/commands/frontend/component.md", "---\ndescription: >-\n  Make a\n  component\n---\nBuild $0\n")
            found = refs.commands("claude", root, root, home)
        by_name = {entry["name"]: entry for entry in found}
        self.assertEqual(list(by_name), ["review", "notes", "frontend:component"])
        self.assertEqual(by_name["review"]["scope"], "project", "the project skill wins a shared name")
        self.assertEqual(by_name["review"]["argumentHint"], "[path]")
        self.assertEqual(by_name["notes"]["description"], "Notes skill", "without a description the first line names it")
        self.assertEqual((by_name["frontend:component"]["kind"], by_name["frontend:component"]["description"]), ("command", "Make a component"))

    def test_codex_reads_agents_skills_up_to_the_repository_and_prompts_with_their_prefix(self):
        with tempfile.TemporaryDirectory() as directory:
            root, home = Path(directory) / "repo", Path(directory) / "h"
            (root / ".git").mkdir(parents=True)
            write(root / ".agents/skills/ship/SKILL.md", "---\nname: ship\ndescription: Ship it\n---\n")
            write(root / "pkg/.agents/skills/local/SKILL.md", "---\nname: local\ndescription: Local one\n---\n")
            write(home / ".codex/prompts/draftpr.md", "---\ndescription: Draft a PR\n---\nPR for $1\n")
            write(home / ".codex/prompts/nested/skip.md", "x")
            with mock.patch.dict("os.environ", {"CODEX_HOME": str(home / ".codex")}):
                found = refs.commands("codex", root, root / "pkg", home)
        self.assertEqual([entry["name"] for entry in found], ["local", "ship", "prompts:draftpr"])

    def test_antigravity_reads_agents_skills(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write(root / ".agents/skills/plan/SKILL.md", "---\nname: plan\ndescription: Plan\n---\n")
            write(root / ".claude/skills/other/SKILL.md", "---\nname: other\n---\n")
            self.assertEqual([entry["name"] for entry in refs.commands("antigravity", root, root, root / "home")], ["plan"])


class CommandExpansionTests(unittest.TestCase):
    def entries(self, root: Path, body: str, name="fix", kind_path=".claude/skills/fix/SKILL.md"):
        write(root / kind_path, "---\ndescription: d\n---\n" + body)
        return refs.commands("claude", root, root, root / "home")

    def test_skill_body_gets_claude_code_argument_placeholders(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            entries = self.entries(root, "Fix issue $ARGUMENTS[0] in $1; all: $ARGUMENTS; dir ${CLAUDE_SKILL_DIR}; cost \\$1.00\n")
            block = refs.command_block('/fix 42 "src/app ts"', entries)
        self.assertIn("<agent-factory-input-command>", block)
        self.assertIn("starts with `/fix`, a skill (project", block)
        self.assertIn('Fix issue 42 in src/app ts; all: 42 "src/app ts"; dir ' + str(root / ".claude/skills/fix"), block)
        self.assertIn("cost $1.00", block, "an escaped placeholder stays literal")

    def test_arguments_without_a_placeholder_follow_the_body(self):
        with tempfile.TemporaryDirectory() as directory:
            entries = self.entries(Path(directory), "Explain the code.\n")
            block = refs.command_block("/fix the parser", entries)
        self.assertIn("Explain the code.\n\nARGUMENTS: the parser", block)

    def test_codex_prompts_number_from_one_and_unknown_names_expand_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / "h"
            write(home / ".codex/prompts/draftpr.md", "---\ndescription: d\n---\nTitle $1, files $2\n")
            with mock.patch.dict("os.environ", {"CODEX_HOME": str(home / ".codex")}):
                entries = refs.commands("codex", Path(directory), Path(directory), home)
            self.assertIn("Title Fix, files a.py", refs.command_block("/prompts:draftpr Fix a.py", entries))
            self.assertEqual(refs.command_block("/unknown x", entries), "")
            self.assertEqual(refs.command_block("text /prompts:draftpr", entries), "")

    def test_context_reads_the_humans_words_before_appended_chat_data(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.entries(root, "Run: $ARGUMENTS\n")
            request = "/fix now please\n\n[Delegated agent model settings for this request]\n{}\n첨부 참조:\n[]"
            block = refs.context(request.encode(), "claude", root, root, home=root / "home")
        self.assertIn("Run: now please\n", block)
        self.assertNotIn("Delegated", block)


class FileReferenceTests(unittest.TestCase):
    def test_files_ranges_folders_and_quoted_paths_inside_the_working_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write(root / "src/app.ts", "\n".join(f"line {number}" for number in range(1, 21)) + "\n")
            write(root / "docs/my notes.md", "hello\n")
            write(root / "src/util.ts", "util\n")
            block = refs.references_block('see @src/app.ts#5-6, @src/app.ts#L9 and @"docs/my notes.md" in @src/ ok', root)
        self.assertIn("<agent-factory-input-references>", block)
        self.assertIn(f"- @src/app.ts#5-6: {root}/src/app.ts, lines 5-6 of 20", block)
        self.assertIn("     5\tline 5\n     6\tline 6", block)
        self.assertNotIn("line 7", block.split("@src/app.ts#L9")[0])
        self.assertIn("     9\tline 9", block)
        self.assertIn("hello", block)
        self.assertIn(f"- @src/: folder {root}/src\napp.ts\nutil.ts", block)

    def test_references_outside_missing_and_mid_word_are_not_expanded(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "work"
            write(root / "a.txt", "a\n")
            write(Path(directory) / "secret.txt", "s\n")
            (root / "link").symlink_to(Path(directory) / "secret.txt")
            text = "mail me@a.txt, @../secret.txt @/etc/passwd @link @missing.md @A03"
            self.assertEqual(refs.references(text, root), [])
            self.assertEqual(refs.references_block(text, root), "")

    def test_large_and_binary_files_are_named_for_the_tools(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "big.log").write_bytes(b"x" * (refs.MAX_INLINE_FILE_BYTES + 1))
            (root / "image.bin").write_bytes(b"\x00\x01binary")
            block = refs.references_block("@big.log @image.bin", root)
        self.assertIn("too large to include; read it with your tools", block)
        self.assertIn("is a binary file", block)
        self.assertNotIn("xxxx", block)


class ImageTests(unittest.TestCase):
    def test_each_provider_states_its_documented_image_limits(self):
        with tempfile.TemporaryDirectory() as directory:
            claude = refs.capability("claude", Path(directory))["images"]
            codex = refs.capability("codex", Path(directory))["images"]
            agy = refs.capability("antigravity", Path(directory))["images"]
        self.assertEqual((claude["delivery"], claude["maxBytes"], claude["maxDimension"], claude["maxCount"]), ("inline", 7864320, 8000, 100))
        self.assertIn("image/gif", codex["mediaTypes"])
        self.assertEqual((agy["delivery"], "image/gif" in agy["mediaTypes"], agy["maxTotalBytes"]), ("file", False, 20 * 1024 * 1024))
        self.assertIn("GIF", agy["reasons"]["image/gif"])

    def test_text_only_providers_get_the_image_paths_to_open(self):
        block = refs.image_block([{"path": "/run/images/00.png", "mediaType": "image/png"}])
        self.assertIn("attached 1 image(s)", block)
        self.assertIn("view_file", block)
        self.assertEqual(refs.image_block([]), "")

    def test_capabilities_command_reports_the_input_capability(self):
        capabilities = {"schemaVersion": "0.1.0", "kind": "execution-capabilities",
                        "submit": {"model": False, "reasoning": False, "fast": False, "goal": False},
                        "send": {"model": False, "reasoning": False, "fast": False, "goal": False}, "diagnostic": None}
        with tempfile.TemporaryDirectory() as directory:
            write(Path(directory) / ".agents/skills/ship/SKILL.md", "---\nname: ship\ndescription: Ship\n---\n")
            runtime.runtime_paths.resolve(Path(directory), create=True)
            with mock.patch.object(runtime.native_codex, "inspect_capabilities", return_value=capabilities), \
                    mock.patch.object(runtime, "require_managed_platform"), \
                    mock.patch.object(runtime, "emit") as emit, redirect_stdout(io.StringIO()):
                runtime.main(["capabilities", "--project-root", directory])
        emitted = emit.call_args.args[0]
        self.assertEqual([entry["name"] for entry in emitted["input"]["commands"]], ["ship"])
        self.assertIs(emitted["input"]["fileReferences"], True)
        self.assertEqual(emitted["input"]["images"]["delivery"], "file")


if __name__ == "__main__":
    unittest.main()
