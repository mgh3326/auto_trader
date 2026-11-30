"""Shared safety layer for the live pilots (hk 7441).

Cross-pilot pieces: journal P&L readers
that mirror each pilot's own accounting, the global-loss combiner, the shared
kill ledger (``review.pilot_global_kill_events``), mark fetchers and the
fail-open Discord alert hook.

The shared check uses Decimal values and the existing exchange-rate service.
"""

from app.services.pilot_safety.global_loss import (
    GLOBAL_LOSS_LIMIT_KRW,
    GlobalLoss,
    PilotPnL,
    combine,
    limit_reached,
)
from app.services.pilot_safety.journal_pnl import (
    OpenLot,
    PilotLedger,
    read_ledgers,
)
from app.services.pilot_safety.kill_store import (
    global_kill_state,
    persist_kill,
)

__all__ = [
    "GLOBAL_LOSS_LIMIT_KRW",
    "GlobalLoss",
    "PilotPnL",
    "combine",
    "limit_reached",
    "OpenLot",
    "PilotLedger",
    "read_ledgers",
    "global_kill_state",
    "persist_kill",
]
