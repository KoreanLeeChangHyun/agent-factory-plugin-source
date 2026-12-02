"""One logical conductor with pooled physical instances over a durable SQLite queue.

Every accepted input commits its inbox/dedup key, canonical state transition and
outbox event in one transaction. The relay and the per-subscription consumers are
at-least-once; a consumer inbox key makes redelivery harmless. Conductor, executor
and UI projection are separate subscriptions, so no event is lost to a competing
consumer. Conductor ownership reuses the execution.handoff owner/epoch reducer and
every conductor write sink (delegation, state, stream chunk, final answer) is fenced.
"""
from __future__ import annotations


# The module's names stay importable here; the code lives in the modules below (refactoring unit P4).
from conductor.queue.store import (
    SCHEMA_VERSION,
    CLASSES,
    WEIGHTS,
    BACKPRESSURE_DEPTH,
    SUBSCRIPTIONS,
    POISON_ATTEMPTS,
    OPEN_REQUEST,
    DELEGATION_TERMINAL,
    ATTEMPT_TERMINAL,
    PERFORMER_ACTIONS,
    ROUTES,
    StaleOwner,
    SimulatedCrash,
    digest,
    ident,
    iso,
    require,
    database_path,
    SCHEMA,
    Ledger,
)
from conductor.queue.routing import Router
from conductor.queue.control import Controls
from conductor.queue.turns import Turns
from conductor.queue.consumers import Consumers

__all__ = [
    'SCHEMA_VERSION', 'CLASSES', 'WEIGHTS', 'BACKPRESSURE_DEPTH', 'SUBSCRIPTIONS', 'POISON_ATTEMPTS',
    'OPEN_REQUEST', 'DELEGATION_TERMINAL', 'ATTEMPT_TERMINAL', 'PERFORMER_ACTIONS', 'ROUTES', 'StaleOwner',
    'SimulatedCrash', 'digest', 'ident', 'iso', 'require', 'database_path', 'SCHEMA', 'Store',
]


class Store(Ledger, Router, Controls, Turns, Consumers):
    """One SQLite file per project; a connection per thread, IMMEDIATE write transactions."""
