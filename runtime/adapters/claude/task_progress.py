"""Step progress from Claude Code's own Task tools (contract WC-cli-feature-parity F18: wrap what the CLI offers).

Current Claude models get TaskCreate/TaskUpdate instead of TodoWrite once a session opts in
(`CLAUDE_CODE_ENABLE_TODO_TOOLS=1`). TaskCreate adds one task and its result names the assigned ID;
TaskUpdate changes one task by ID. Only main-thread calls that succeeded and tasks created in this run
are counted; an update to a task this run never saw is not guessed. Shapes were recorded from Claude Code 2.1.316.
"""
from __future__ import annotations

import re

from adapters.claude.events import tool_output
from adapters.plan_progress import plan_progress

TASK_TOOLS = ("TaskCreate", "TaskUpdate")
# TaskCreate's result text names the ID it assigned, e.g. "Task #3 created successfully: Build".
TASK_CREATED = re.compile(r"\ATask #(\S+) created\b")


class TaskProgress:
    """Follow one Claude session's Task tool calls and turn each change into a `plan.progress` event."""

    def __init__(self):
        self.calls = {}
        self.tasks = {}

    def observe(self, event):
        """`plan.progress` events for one raw stream-json event; subagent (Agent tool) calls are not counted."""
        if not isinstance(event, dict) or event.get("type") not in ("assistant", "user") or event.get("parent_tool_use_id"):
            return []
        content = (event.get("message") or {}).get("content")
        if not isinstance(content, list):
            return []
        results = [block for block in content if isinstance(block, dict) and block.get("type") == "tool_result"]
        progress = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if event["type"] == "assistant" and block.get("type") == "tool_use" and block.get("name") in TASK_TOOLS:
                arguments = block.get("input")
                self.calls[block.get("id")] = (block["name"], arguments if isinstance(arguments, dict) else {})
            elif event["type"] == "user" and block.get("type") == "tool_result":
                call = self.calls.pop(block.get("tool_use_id"), None)
                if call is None or block.get("is_error"):
                    continue
                # The structured result belongs to the whole message, so it identifies a task only for a lone result.
                structured = event.get("tool_use_result") if len(results) == 1 else None
                change = self.apply(call, tool_output(block.get("content")), structured)
                if change:
                    progress.append(change)
        return progress

    def apply(self, call, output, structured):
        name, arguments = call
        if name == "TaskCreate":
            created = TASK_CREATED.match(output)
            task = structured.get("task") if isinstance(structured, dict) else None
            task_id = created.group(1) if created else task.get("id") if isinstance(task, dict) else None
            if not isinstance(task_id, str) or not task_id:
                return None
            self.tasks[task_id] = {"content": arguments.get("subject"), "activeForm": arguments.get("activeForm"),
                                   "status": "pending"}
        else:
            task_id = str(arguments.get("taskId", ""))
            task = self.tasks.get(task_id)
            if task is None:
                return None
            if arguments.get("status") == "deleted":
                del self.tasks[task_id]
            else:
                for field, key in (("subject", "content"), ("activeForm", "activeForm"), ("status", "status")):
                    if isinstance(arguments.get(field), str):
                        task[key] = arguments[field]
        return plan_progress(list(self.tasks.values()))
