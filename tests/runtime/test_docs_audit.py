"""The periodic documents check (unit P16, K26): schedule, due time, request text and records live in the plugin.

The schedule and due cases are the extension's former `docsAuditDue`/`parseDocsAuditSchedule` cases
(extension tests/unit/work-profiles.test.mjs), so the plugin's rule decides exactly as the extension did.
"""
from __future__ import annotations

import runtime_test_home  # noqa: F401  Isolate runtime subprocesses from the real home.
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from documents import audit
from storage import paths

PLUGIN = Path(__file__).resolve().parents[2]
HOUR, DAY = 3_600_000, 24 * 3_600_000


def local(text: str) -> int:
    """Epoch milliseconds of a naive local wall-clock time (the extension's `new Date("…T…:00")`)."""
    return int(datetime.fromisoformat(text).timestamp() * 1000)


@pytest.fixture
def new_york():
    previous = os.environ.get("TZ")
    os.environ["TZ"] = "America/New_York"
    time.tzset()
    yield
    if previous is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = previous
    time.tzset()


def test_elapsed_intervals_need_a_start_time_and_a_full_period():
    assert audit.due(None, 10 * DAY) is False
    assert audit.due({"interval": "off", "lastRunAt": 0}, 10 * DAY) is False
    assert audit.due({"interval": "daily"}, 10 * DAY) is False, "an interval without a start time never fires"
    assert audit.due({"interval": "daily", "lastRunAt": 0}, DAY - 1) is False
    assert audit.due({"interval": "daily", "lastRunAt": 0}, DAY) is True
    assert audit.due({"interval": "weekly", "lastRunAt": 0}, 6 * DAY) is False
    assert audit.due({"interval": "hourly", "lastRunAt": 0}, 100 * DAY) is False
    assert audit.due({"interval": "custom", "hours": 3, "lastRunAt": 0}, 3 * HOUR - 1) is False
    assert audit.due({"interval": "custom", "hours": 3, "lastRunAt": 0}, 3 * HOUR) is True
    assert audit.due({"interval": "daily", "lastRunAt": float("nan")}, 10 * DAY) is False
    assert audit.due({"interval": "daily", "lastRunAt": True}, 10 * DAY) is False


def test_calendar_schedules_catch_up_once_on_the_local_clock():
    daily = {"interval": "daily", "time": "09:30", "lastRunAt": local("2026-10-20T10:00")}
    assert audit.due(daily, local("2026-10-21T09:29")) is False
    assert audit.due(daily, local("2026-10-21T09:30")) is True
    assert audit.due({**daily, "lastRunAt": local("2026-10-21T09:30")}, local("2026-10-21T23:59")) is False
    assert audit.due(daily, local("2026-10-23T08:00")) is True, "an offline host catches up without a run per missed day"
    weekly = {"interval": "weekly", "time": "08:00", "weekday": 3, "lastRunAt": local("2026-10-20T10:00")}
    assert audit.due(weekly, local("2026-10-21T07:59")) is False
    assert audit.due(weekly, local("2026-10-21T08:00")) is True
    assert audit.due({**weekly, "lastRunAt": local("2026-10-21T08:01")}, local("2026-10-27T23:59")) is False
    assert audit.due({**daily, "lastRunAt": local("2026-10-21T10:00")}, local("2026-10-21T09:30")) is False, \
        "clock rollback does not duplicate a check"


def test_daylight_saving_transitions_do_not_shift_other_days(new_york):
    def at(text):
        return int(datetime.fromisoformat(text).timestamp() * 1000)
    spring = {"interval": "daily", "time": "02:30", "lastRunAt": at("2026-03-07T03:00:00-05:00")}
    assert audit.due(spring, at("2026-03-08T01:00:00-05:00")) is False
    assert audit.due(spring, at("2026-03-08T03:29:00-04:00")) is False
    assert audit.due(spring, at("2026-03-08T03:30:00-04:00")) is True, "a missing local hour moves forward"
    assert audit.due({"interval": "weekly", "time": "02:30", "weekday": 1, "lastRunAt": at("2026-03-02T02:45:00-05:00")},
                     at("2026-03-08T04:00:00-04:00")) is False
    fall = {"interval": "daily", "time": "01:30", "lastRunAt": at("2026-11-01T01:31:00-04:00")}
    assert audit.due(fall, at("2026-11-01T01:30:00-05:00")) is False, "the repeated clock hour adds no check"


def test_schedule_validation_matches_the_settings_boundary():
    for schedule in ({"interval": "custom", "hours": 3}, {"interval": "daily", "time": "00:00"},
                     {"interval": "weekly", "time": "23:59", "weekday": 0}, {"interval": "weekly"}, {"interval": "off"}):
        assert audit.parse_schedule(schedule) == schedule
    for schedule in ({"interval": "custom"}, {"interval": "custom", "hours": 0}, {"interval": "custom", "hours": 1.5},
                     {"interval": "custom", "hours": 2 ** 53 - 1}, {"interval": "daily", "time": "24:00"},
                     {"interval": "daily", "time": "09:00\n"}, {"interval": "weekly", "weekday": 7},
                     {"interval": "weekly", "weekday": -1}, {"interval": "weekly", "weekday": "1"},
                     {"interval": "weekly", "weekday": True}, {"interval": "hourly"}, None, "daily"):
        assert audit.parse_schedule(schedule) is None, schedule
    # Fields that do not apply to the interval are dropped, as the extension's parser did.
    assert audit.parse_schedule({"interval": "custom", "hours": 2, "time": "09:00", "weekday": 1}) == {"interval": "custom", "hours": 2}
    assert audit.parse_schedule({"interval": "daily", "time": "09:00", "weekday": 1, "hours": 2}) == {"interval": "daily", "time": "09:00"}


def test_request_text_is_the_plugins_in_each_language():
    assert audit.request("en").startswith("[Periodic documents check]")
    assert audit.request("ko").startswith("[정기 문서 점검]")
    assert audit.request("fr") == audit.request("en") == audit.request(None)
    assert "Change no files" in audit.request("en")


def test_schedule_and_records_live_in_the_runtime(tmp_path):
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    empty = audit.view(runtime, now=0)
    assert empty["schedule"] == {"interval": "off"} and empty["records"] == [] and empty["due"] is False
    assert empty["checkIntervalMs"] == 60_000 and "lastRunAt" not in empty
    assert not (runtime / audit.FILE).exists(), "reading creates nothing"
    start = 10 * DAY
    stored = audit.set_schedule(runtime, {"interval": "custom", "hours": 1}, now=start)
    assert stored["schedule"] == {"interval": "custom", "hours": 1} and stored["lastRunAt"] == start
    assert stored["due"] is False and audit.view(runtime, now=start + HOUR)["due"] is True
    with pytest.raises(ValueError):
        audit.set_schedule(runtime, {"interval": "hourly"}, now=start)

    refused = audit.record(runtime, "m-1", "main-one", now=start + 1)
    assert refused["accepted"] is False and refused["records"] == [], "not due yet: no record, no start time"
    accepted = audit.record(runtime, "m-1", "main-one", now=start + HOUR)
    assert accepted["accepted"] is True and accepted["lastRunAt"] == start + HOUR and accepted["due"] is False
    assert accepted["records"] == [{"messageId": "m-1", "requestedAt": start + HOUR, "agentId": "main-one"}]
    again = audit.record(runtime, "m-1", "main-one", now=start + 2 * HOUR)
    assert again["accepted"] is True and len(again["records"]) == 1, "the same message is recorded once"

    assert audit.fail(runtime, "m-1")["records"][0]["submissionFailed"] is True
    assert audit.fail(runtime, "m-missing")["records"] == audit.view(runtime, now=start)["records"]
    resolved = audit.accept(runtime, "m-1", "main-one-c1", "run-20261203T000000000000Z-0123abcd")["records"][0]
    assert resolved["agentId"] == "main-one-c1" and resolved["runId"] == "run-20261203T000000000000Z-0123abcd"
    with pytest.raises(ValueError):
        audit.accept(runtime, "m-1", "../bad", "run-x")

    off = audit.set_schedule(runtime, {"interval": "off"}, now=start + 3 * HOUR)
    assert off["schedule"] == {"interval": "off"} and "lastRunAt" not in off and len(off["records"]) == 1
    assert paths.read(runtime / audit.FILE)["kind"] == "docs-audit"


def test_extension_records_are_imported_once(tmp_path):
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    legacy = {"schedule": {"interval": "weekly", "time": "08:00", "weekday": 3, "lastRunAt": 5},
              "records": [{"messageId": "m-old", "requestedAt": 5, "agentId": "main-one", "runId": "run-old"},
                          {"messageId": "m-failed", "requestedAt": 6, "agentId": "main-one", "submissionFailed": True,
                           "status": "failed"}]}
    imported = audit.import_extension(runtime, legacy)
    assert imported["imported"] is True and imported["lastRunAt"] == 5
    assert imported["schedule"] == {"interval": "weekly", "time": "08:00", "weekday": 3}
    assert imported["records"][1] == {"messageId": "m-failed", "requestedAt": 6, "agentId": "main-one", "submissionFailed": True}, \
        "a cached status is not a record: the runtime run is its source"
    assert audit.import_extension(runtime, {"schedule": {"interval": "off"}, "records": []})["imported"] is False
    with pytest.raises(ValueError):
        audit.import_extension(tmp_path / "other", {"records": [{"messageId": "", "requestedAt": 1, "agentId": "main-one"}]})


def run_cli(project: Path, home: Path, action: str, payload: dict | None = None) -> tuple[int, dict]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("AGENT_FACTORY_")}
    env["AGENT_FACTORY_HOME"] = str(home)
    completed = subprocess.run([sys.executable, str(PLUGIN / "scripts/experience.py"), action, "--project-root", str(project),
                                "--input-json", json.dumps(payload or {})], env=env, capture_output=True, text=True, timeout=60)
    return completed.returncode, json.loads(completed.stdout)


def test_cli_exposes_the_audit_to_the_extension(tmp_path):
    project, home = tmp_path / "project", tmp_path / "home"
    project.mkdir()
    code, view = run_cli(project, home, "docs-audit", {"language": "ko"})
    assert code == 0 and view["kind"] == "project-experience" and view["action"] == "docs-audit"
    assert view["schedule"] == {"interval": "off"} and view["request"].startswith("[정기 문서 점검]")
    code, refused = run_cli(project, home, "docs-audit-set", {"interval": "daily"})
    assert code == 1 and refused["error"]["code"] == "experience_failed", "an unregistered project has no runtime records"
    paths.resolve(project, create=True, home=home)
    code, stored = run_cli(project, home, "docs-audit-set", {"interval": "custom", "hours": 1})
    assert code == 0 and stored["schedule"] == {"interval": "custom", "hours": 1} and stored["due"] is False
    code, refused = run_cli(project, home, "docs-audit-record", {"messageId": "m-1", "agentId": "main-one"})
    assert code == 0 and refused["accepted"] is False
    code, invalid = run_cli(project, home, "docs-audit-set", {"interval": "custom"})
    assert code == 1 and invalid["error"]["code"] == "experience_failed"
    code, imported = run_cli(project, home, "docs-audit-import", {"schedule": {"interval": "off"}, "records": []})
    assert code == 0 and imported["imported"] is False, "the runtime already holds the audit"


def test_agents_reach_only_the_read_actions_of_the_experience_tool():
    from execution import tool_catalog
    tool = next(item for item in tool_catalog.load()["tools"] if item["name"] == "experience")
    assert tool["effect"] == "read"
    for role, actions in tool["choiceLimits"]["action"].items():
        assert "docs-audit" in actions and not any(action.startswith("docs-audit-") for action in actions), role
