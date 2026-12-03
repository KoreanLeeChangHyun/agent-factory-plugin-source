#!/usr/bin/env python3
"""Screen snapshots for the extension (refactoring unit P8): refresh them, write a history page, or show one.

The plugin writes the snapshots under the project's runtime directory (`screen/`) whenever a command, a run worker
or a loop driver changes state; the extension only reads them. `refresh` rewrites the ones that are missing or
stale (after a reconnect, or when no snapshot exists yet). Contract: runtime/contracts/screen.py.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from contracts import screen as contract  # noqa: E402
from execution.cli import JsonArgumentParser, add_project_argument  # noqa: E402
from screen import history, publish  # noqa: E402
from storage import paths as runtime_paths  # noqa: E402
from storage.errors import ContractError  # noqa: E402
from storage.files import emit, error_document  # noqa: E402


def build_parser():
    parser = JsonArgumentParser(prog="screen.py", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    refresh = commands.add_parser("refresh", help="Rewrite the missing or stale snapshots and print what was written")
    add_project_argument(refresh)
    refresh.add_argument("--agent", action="append", help="Refresh only this agent's snapshot (repeatable); "
                                                          "the project and catalog snapshots are always checked")
    refresh.add_argument("--force", action="store_true", help="Rewrite even the snapshots that are current")
    refresh.add_argument("--project-only", action="store_true",
                         help="Check only the project-wide snapshots (project, catalog, tasks), no agent snapshot; "
                              "pending change marks are still published")
    page = commands.add_parser("history", help="Write one page of an agent's conversation and print its path")
    add_project_argument(page)
    page.add_argument("--agent", required=True)
    page.add_argument("--before", help="Run ID the page ends before (the `page.next` of the previous page); "
                                       "omitted for the newest page")
    page.add_argument("--limit", type=int, default=history.DEFAULT_LIMIT, help="Runs per page")
    page.add_argument("--all", action="store_true", help="Every selected run in one page (no --limit)")
    page.add_argument("--conversation", help="Only the finished runs of this conversation: current, none or its ID "
                                             "(omitted: every run)")
    show = commands.add_parser("show", help="Print one snapshot (for events, the lines after --after)")
    add_project_argument(show)
    show.add_argument("--kind", required=True, choices=contract.KINDS)
    show.add_argument("--agent", help="Agent ID for the agent, history and events kinds")
    show.add_argument("--run-id", help="Run ID for the events kind")
    show.add_argument("--after", type=int, default=0, help="Show events with a larger seq")
    return parser


def main(argv=None):
    try:
        args = build_parser().parse_args(sys.argv[1:] if argv is None else list(argv))
        binding = runtime_paths.resolve(args.project_root, home=args.runtime_home, project_id=args.project_id)
        if not binding["registered"]:
            raise ContractError("project_uninitialized", "project has no registered runtime; use exec.py init")
        root = Path(binding["projectRoot"])
        if args.command == "refresh":
            emit(publish.refresh(root, agents=[] if args.project_only else args.agent, force=args.force))
        elif args.command == "history":
            emit(publish.history_page(root, args.agent, before=args.before, limit=None if args.all else args.limit,
                                      conversation=args.conversation))
        else:
            if args.kind in {"agent", "history", "events"} and not args.agent:
                raise ContractError("invalid_arguments", f"--agent is required for the {args.kind} kind")
            if args.kind == "events" and not args.run_id:
                raise ContractError("invalid_arguments", "--run-id is required for the events kind")
            emit(publish.show(root, args.kind, agent_id=args.agent, run_id=args.run_id, after=args.after))
        return 0
    except ContractError as error:
        emit(error_document(error.code, error.message))
        return 2
    except (OSError, ValueError) as error:
        emit(error_document("runtime_failure", str(error)))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
