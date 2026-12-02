"""The runs host the conductor reads run records through (refactoring unit P4).

Conductor services look up runs, validate receipts, check that a run has ended, read the team roster and bind
isolated Work Units through the runs layer. They used to `import exec` (scripts/exec.py) for that; runtime packages
never import scripts (design-workspace-architecture), so they share one standalone host per process instead, made
by `runs.host.create()` on first use.

A test that patches run-layer names for the conductor binds its own host: `mock.patch.object(runs_host, "HOST", host)`.
"""
from __future__ import annotations

import threading

HOST = None
_LOCK = threading.Lock()


def get():
    """This process's runs host, created once and shared by every conductor service."""
    global HOST
    if HOST is None:
        with _LOCK:
            if HOST is None:
                # Loaded on first use, as `import exec` was: importing a conductor module stays light.
                from runs import host as run_host
                HOST = run_host.create()
    return HOST
