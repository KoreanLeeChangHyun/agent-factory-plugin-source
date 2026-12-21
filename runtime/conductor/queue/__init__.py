"""The queue ledger package: every chat input waits in `sends` until a run takes it.

The conductor queue (`Store`: conductor turns, delegations, routing and its UI projection) was removed with the
conductor (사용자님 2026-12-20, message 98f90619). Only the ledger stays; its file keeps the old name.
"""
from __future__ import annotations

from conductor.queue.sends import database_path

__all__ = ["database_path"]
