"""Owner–helper coordination: rooms, direct messages, claims, reservations, the queue ledger and Work Units.

The package keeps its old name so stored records and imports stay valid; the conductor itself (routing, designation,
owner numbers and transitions) was removed (사용자님 2026-12-20, message 98f90619). Old conductor records are read only
through `conductor.records`.
"""
from system.moved import alias

alias(__name__, {"reservations": "conductor.owners.reservations"})
