# `screen.py` usage

Generated from argparse by `distribution/tool_usage.py`; do not edit by hand.
Rules for when and why to run it stay in the owning Skill listed in [SKILL.md](../../SKILL.md).

Every subcommand with options also accepts: `--project-root PROJECT_ROOT`, `--runtime-home RUNTIME_HOME`, `--project-id PROJECT_ID`.

## `refresh`: Rewrite the missing or stale snapshots and print what was written
- `--agent AGENT`: Refresh only this agent's snapshot (repeatable); the project and catalog snapshots are always checked
- `--force`: Rewrite even the snapshots that are current
- `--project-only`: Check only the project-wide snapshots (project, catalog, tasks), no agent snapshot; pending change marks are still published

## `history`: Write one page of an agent's conversation and print its path
Required: `--agent AGENT`
- `--before BEFORE`: Run ID the page ends before (the `page.next` of the previous page); omitted for the newest page
- `--limit LIMIT`: Runs per page
- `--all`: Every selected run in one page (no --limit)
- `--conversation CONVERSATION`: Only the finished runs of this conversation: current, none or its ID (omitted: every run)

## `show`: Print one snapshot (for events, the lines after --after)
Required: `--kind {agent,events,history,project,catalog,tasks}`
- `--agent AGENT`: Agent ID for the agent, history and events kinds
- `--run-id RUN_ID`: Run ID for the events kind
- `--after AFTER`: Show events with a larger seq
