"""The `owners` package: owner–helper coordination without the removed conductor (사용자님 2026-12-20 and 2026-12-22).

Rooms, direct messages, claims, reservations, the queue ledger, Work Unit rules, the team roster and the outbox relay
live in `runtime/owners`. Stored names that keep the conductor's word are read from `contracts.former_conductor` only,
and `runtime/conductor` holds nothing but the old import names of processes started before the move.
"""
from __future__ import annotations

import re
import subprocess
import sys
import unittest
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[2]
# Where the conductor's word may still appear in plugin code: the stored names, their reader and the old import names.
COMPATIBILITY = {"runtime/contracts/former_conductor.py", "runtime/owners/former_conductor.py", "runtime/conductor/__init__.py"}


def subcommands(script: str) -> set[str]:
    code = ("import sys; sys.path[:0] = [%r, %r]\n"
            "import argparse, importlib\n"
            "parser = importlib.import_module(%r).build_parser()\n"
            "action = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))\n"
            "print(' '.join(sorted(action.choices)))") % (str(PLUGIN / "runtime"), str(PLUGIN / "scripts"), script)
    return set(subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout.split())


class OwnersStructureTests(unittest.TestCase):
    def test_only_the_compatibility_points_name_the_conductor(self):
        found = {path.relative_to(PLUGIN).as_posix() for folder in ("runtime", "scripts") for path in (PLUGIN / folder).rglob("*")
                 if path.suffix in {".py", ".json"} and re.search(r"(?<!former)(?<!former_)conductor", path.read_text(encoding="utf-8"),
                                                                  re.IGNORECASE)}
        self.assertEqual(found - COMPATIBILITY, set())

    def test_the_old_import_names_load_the_same_modules(self):
        code = ("import sys, importlib; sys.path.insert(0, %r)\n"
                "pairs = {'conductor.queue.sends': 'owners.queue.sends', 'conductor.rooms': 'owners.rooms',\n"
                "         'conductor.performers.outbox': 'owners.outbox', 'conductor.owners.reservations': 'owners.reservations',\n"
                "         'conductor.reservations': 'owners.reservations', 'conductor.work_units': 'owners.work_units',\n"
                "         'conductor.team': 'owners.team', 'conductor.control_center': 'owners.control_center',\n"
                "         'conductor.records': 'owners.former_conductor', 'conductor.reports': 'owners.reports'}\n"
                "print(all(importlib.import_module(old) is importlib.import_module(new) for old, new in pairs.items()))\n"
                "from conductor.owners import primary_of\n"
                "from conductor import records, reports, rooms\n"
                "from conductor.queue import sends\n"
                "print(primary_of('main-a-c2'))") % str(PLUGIN / "runtime")
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.split(), ["True", "main-a"])

    def test_the_queue_package_holds_only_the_ledger(self):
        from owners import queue
        self.assertEqual(queue.__all__, ["database_path"])
        self.assertFalse(hasattr(queue, "Store"))

    def test_the_queue_cli_keeps_only_the_ledger_commands(self):
        self.assertEqual(subcommands("chat_queue"), {"enqueue", "withdraw", "promote", "queue", "take", "enqueue-take",
                                                      "start-failed", "requests"})

    def test_messages_cli_has_no_owner_numbers_or_owner_set_changes(self):
        commands = subcommands("messages")
        self.assertTrue({"numbers", "owner-add", "owner-close", "owner-open", "owner-label", "owner-limit"}.isdisjoint(commands))
        self.assertTrue({"mention", "owners", "dm", "dms", "send", "post", "room", "reserve"} <= commands)

    def test_coordination_modules_never_import_exec(self):
        code = ("import sys; sys.path.insert(0, %r)\n"
                "from owners import control_center, directs, former_conductor, outbox, reports, reservations, rooms, team, work_units, queue\n"
                "print('exec' in sys.modules)") % str(PLUGIN / "runtime")
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.strip(), "False")


if __name__ == "__main__":
    unittest.main()
