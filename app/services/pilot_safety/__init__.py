"""Shared safety layer for the live pilots (hk 7441).

Cross-pilot pieces: per-pilot open-position value caps, journal P&L readers
that mirror each pilot's own accounting, the global-loss combiner, the shared
kill ledger (``review.pilot_global_kill_events``), mark fetchers and the
fail-open Discord alert hook.

Everything is ``Decimal``-based. Callers pass ``usd_krw`` in — this package
never calls the exchange-rate service itself.
"""

from app.services.pilot_safety.caps import (
    GLOBAL_LOSS_LIMIT_KRW,
    open_position_value_cap,
)
from app.services.pilot_safety.global_loss import (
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
    resume,
)

__all__ = [
    "GLOBAL_LOSS_LIMIT_KRW",
    "open_position_value_cap",
    "GlobalLoss",
    "PilotPnL",
    "combine",
    "limit_reached",
    "OpenLot",
    "PilotLedger",
    "read_ledgers",
    "global_kill_state",
    "persist_kill",
    "resume",
]
