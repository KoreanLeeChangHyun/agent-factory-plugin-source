"""Claude step progress wraps Claude Code's own Task tools (contract WC-cli-feature-parity F18)."""
import runtime_test_home  # noqa: F401 - imported for its side effect: isolates the runtime home
import unittest

from adapters.claude import transport
from adapters.claude.transport import TaskProgress


def used(tool_id, name, arguments, parent=None):
    event = {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tool_id, "name": name, "input": arguments}]}}
    if parent:
        event["parent_tool_use_id"] = parent
    return event


def answered(tool_id, text, structured=None, *, error=False, parent=None):
    event = {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": tool_id, "content": text, **({"is_error": True} if error else {})}]}}
    if parent:
        event["parent_tool_use_id"] = parent
    if structured is not None:
        event["tool_use_result"] = structured
    return event


class ClaudeTaskProgressTests(unittest.TestCase):
    def call(self, tracker, tool_id, name, arguments, text, structured=None, *, error=False, parent=None):
        """The progress counts; the task list itself (`items`) is checked in test_task_list_items."""
        events = [*tracker.observe(used(tool_id, name, arguments, parent)),
                  *tracker.observe(answered(tool_id, text, structured, error=error, parent=parent))]
        return [{key: value for key, value in event.items() if key != "items"} for event in events]

    def test_task_tools_report_step_progress_from_their_results(self):
        """Shapes recorded from Claude Code 2.1.316 with CLAUDE_CODE_ENABLE_TODO_TOOLS=1."""
        tracker = TaskProgress()
        for number, subject in (("1", "Read code"), ("2", "Edit panel"), ("3", "Run checks")):
            progress = self.call(tracker, "c" + number, "TaskCreate", {"subject": subject, "description": subject},
                                 f"Task #{number} created successfully: {subject}", {"task": {"id": number, "subject": subject}})
        self.assertEqual(progress, [{"type": "plan.progress", "completed": 0, "total": 3}])
        self.assertEqual(self.call(tracker, "u1", "TaskUpdate", {"taskId": "1", "status": "completed"}, "Updated task #1 status"),
                         [{"type": "plan.progress", "completed": 1, "total": 3}])
        self.assertEqual(self.call(tracker, "u2", "TaskUpdate",
                                   {"taskId": "2", "status": "in_progress", "activeForm": "Editing the panel"},
                                   "Updated task #2 status"),
                         [{"type": "plan.progress", "completed": 1, "total": 3, "current": "Editing the panel"}])
        # A failed call, another run's task and a subagent's list change nothing.
        self.assertEqual(self.call(tracker, "u3", "TaskUpdate", {"taskId": "2", "status": "completed"}, "Task not found",
                                   error=True), [])
        self.assertEqual(self.call(tracker, "u4", "TaskUpdate", {"taskId": "9", "status": "completed"},
                                   "Updated task #9 status"), [])
        self.assertEqual(self.call(tracker, "c9", "TaskCreate", {"subject": "Nested"}, "Task #1 created successfully: Nested",
                                   parent="agent"), [])
        self.assertEqual(self.call(tracker, "u5", "TaskUpdate", {"taskId": "3", "status": "deleted"}, "Updated task #3 deleted"),
                         [{"type": "plan.progress", "completed": 1, "total": 2, "current": "Editing the panel"}])
        # Without the result text, a lone result's structured task still identifies it.
        self.assertEqual(self.call(tracker, "c4", "TaskCreate", {"subject": "Report"}, "created",
                                   {"task": {"id": "4", "subject": "Report"}}),
                         [{"type": "plan.progress", "completed": 1, "total": 3, "current": "Editing the panel"}])

    def test_runs_opt_in_and_are_asked_to_keep_the_list(self):
        self.assertEqual(transport.TODO_TOOLS_ENVIRONMENT, {"CLAUDE_CODE_ENABLE_TODO_TOOLS": "1"})
        self.assertIn("TaskCreate", transport.TASK_LIST_INSTRUCTION)
        self.assertIn("select:TaskCreate,TaskUpdate", transport.TASK_LIST_INSTRUCTION)


if __name__ == "__main__":
    unittest.main()
