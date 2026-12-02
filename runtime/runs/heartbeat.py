"""Worker liveness: the heartbeat file a running worker rewrites at a fixed interval.

The host script binds `runtime` (itself) as the first argument, so its compatibility name
`runtime.Heartbeat(path, state_path, interval)` keeps the original signature and host patches of
`now` and the process identity probes apply.
"""
from __future__ import annotations

import contextlib
import os
import threading
from pathlib import Path
from typing import Any


class Heartbeat:
    def __init__(self, runtime, path: Path, state_path: Path, interval: float) -> None:
        self.runtime = runtime
        self.path = path
        self.state_path = state_path
        self.interval = interval
        self.stop_event = threading.Event()
        self.sequence = 0
        self.status = "queued"
        self.attempt = 0
        self.codex_pid: int | None = None
        self.codex_identity: dict[str, Any] | None = None
        self.worker_identity = self.runtime.process_identity(os.getpid())
        self.lock = threading.Lock()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._write()
        self.thread.start()

    def update(
        self,
        *,
        status: str,
        attempt: int,
        codex_pid: int | None,
        codex_identity: dict[str, Any] | None = None,
    ) -> None:
        with self.lock:
            self.status = status
            self.attempt = attempt
            self.codex_pid = codex_pid
            self.codex_identity = codex_identity
        self._write()
        self._publish()

    def close(self) -> None:
        self.stop_event.set()
        self.thread.join(timeout=max(1.0, self.interval * 2))
        self._write()

    def _run(self) -> None:
        while not self.stop_event.wait(self.interval):
            with contextlib.suppress(Exception):
                self._write()
            self._publish()

    def _publish(self) -> None:
        """Rewrite the screen snapshots the worker's state writes marked (P8): at each status update, and at each
        tick for the writes between them (the running transition follows its status update)."""
        with contextlib.suppress(Exception):
            self.runtime.screen_publish.publish_quietly(path=self.state_path)

    def _write(self) -> None:
        with self.lock:
            self.sequence += 1
            value = {
                "schemaVersion": self.runtime.SCHEMA_VERSION,
                "runId": self.state_path.parent.name,
                "attempt": self.attempt,
                "sequence": self.sequence,
                "status": self.status,
                "workerPid": os.getpid(),
                "workerIdentity": self.worker_identity,
                "codexPid": self.codex_pid,
                "codexIdentity": self.codex_identity,
                "observedAt": self.runtime.now(),
            }
        self.runtime.atomic_write_json(self.path, value)
        self.runtime.process_identity_status(value.get("codexIdentity"))  # result unused, but the identity probe stays: it can raise and tests patch it
