"""The conductor removal (사용자님 2026-12-20, message 98f90619): no conductor routing code remains.

The `conductor` package keeps its name for the owner–helper coordination it still holds (rooms, direct messages,
claims, reservations, the queue ledger, Work Unit rules, the team roster and the outbox relay). The conductor's own
modules — its queue store and drivers, routing, designation, owner transitions, role pools and performers' employment —
are gone, and so are the CLI commands that reached them.
"""
from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[2]
REMOVED_MODULES = ("backend", "pool", "roles", "responsibility", "workflows", "runs_host", "runtime", "routing",
                   "owners/transition", "queue/store", "queue/routing", "queue/control", "queue/turns", "queue/consumers",
                   "queue/domains", "queue/intents", "performers/common", "performers/employment",
                   "performers/sessions", "performers/memory", "performers/handoff")


def subcommands(script: str) -> set[str]:
    code = ("import sys; sys.path[:0] = [%r, %r]\n"
            "import argparse, importlib\n"
            "parser = importlib.import_module(%r).build_parser()\n"
            "action = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))\n"
            "print(' '.join(sorted(action.choices)))") % (str(PLUGIN / "runtime"), str(PLUGIN / "scripts"), script)
    return set(subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout.split())


class ConductorRemovalTests(unittest.TestCase):
    def test_no_conductor_routing_module_remains(self):
        base = PLUGIN / "runtime" / "conductor"
        for name in REMOVED_MODULES:
            self.assertFalse((base / (name + ".py")).exists(), name)
            self.assertFalse((base / name).is_dir(), name)
        self.assertFalse((PLUGIN / "scripts" / "conductor.py").exists())

    def test_the_queue_package_holds_only_the_ledger(self):
        from conductor import queue
        self.assertEqual(queue.__all__, ["database_path"])
        self.assertFalse(hasattr(queue, "Store"))

    def test_the_queue_cli_keeps_only_the_ledger_commands(self):
        self.assertEqual(subcommands("conductor_queue"), {"enqueue", "withdraw", "promote", "queue", "take", "enqueue-take",
                                                          "start-failed", "requests"})

    def test_messages_cli_has_no_owner_numbers_or_owner_set_changes(self):
        commands = subcommands("messages")
        self.assertTrue({"numbers", "owner-add", "owner-close", "owner-open", "owner-label", "owner-limit"}.isdisjoint(commands))
        self.assertTrue({"mention", "owners", "dm", "dms", "send", "post", "room", "reserve"} <= commands)

    def test_coordination_modules_never_import_exec(self):
        code = ("import sys; sys.path.insert(0, %r)\n"
                "from conductor import control_center, directs, records, reports, rooms, team, work_units, queue\n"
                "from conductor.performers import outbox\n"
                "from conductor.owners import reservations\n"
                "print('exec' in sys.modules)") % str(PLUGIN / "runtime")
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.strip(), "False")


if __name__ == "__main__":
    unittest.main()
