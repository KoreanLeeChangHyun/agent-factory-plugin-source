"""The routing log (refactoring unit P14, K21: whoever routes writes the log).

The distributor's decision record (Human 2026-11-15, message 10a88815: "분배자 제대로 하는지 로그로 기록하고 사후 분석"):
append-only JSON lines, one file per UTC day, `routing/<YYYY-MM-DD>.jsonl` in the project's runtime directory — the
place and line shape the extension's `routing-log.ts` writes, so one record holds both until unit E8 removes that writer.
Nothing is rotated or deleted. A record never changes or delays the assignment: a write failure costs only its record.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

DIRECTORY = "routing"
EXCERPT_CHARS = 300
HIDDEN_TEXT = "[hidden]"


def excerpt(text: str, hidden: bool) -> str:
    """The stored message excerpt: at most 300 characters, or `[hidden]` for a secure-input message."""
    return HIDDEN_TEXT if hidden else (text or "")[:EXCERPT_CHARS]


def timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def line(chat_id: str, event: Mapping[str, Any], at: str, *, hidden: bool = False) -> dict[str, Any]:
    """One record line: time, chat, message and event first; the message text becomes its excerpt."""
    fields = {key: value for key, value in event.items() if key not in ("event", "messageId")}
    if "text" in fields:
        text = fields.pop("text")
        fields["excerpt"] = excerpt(text if event.get("event") == "received" else "", hidden)
    return {"at": at, "chatId": chat_id, "messageId": event.get("messageId"), "event": event.get("event"), **fields}


def record(runtime_root: Path, chat_id: str, event: Mapping[str, Any], *, at: str | None = None,
           hidden: bool = False) -> Path | None:
    """Append one record; the file it went to, or None when it could not be written (never raises)."""
    at = at or timestamp()
    try:
        directory = Path(runtime_root) / DIRECTORY
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = directory / (at[:10] + ".jsonl")
        text = json.dumps(line(chat_id, event, at, hidden=hidden), ensure_ascii=False) + "\n"
        descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            os.write(descriptor, text.encode("utf-8"))
        finally:
            os.close(descriptor)
        return path
    except (OSError, TypeError, ValueError):
        return None
