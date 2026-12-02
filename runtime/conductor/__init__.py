"""The conductor layer. Modules moved into sub-packages keep their old import names (D2, unit P12)."""
from system.moved import alias

alias(__name__, {"intents": "conductor.queue.intents", "domains": "conductor.queue.domains",
                 "reservations": "conductor.owners.reservations"})
