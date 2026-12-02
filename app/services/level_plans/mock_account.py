"""The kis_mock plan set: what a build knows about the mock account (hk 8051).

A level plan build normally takes its held positions from the live accounts a
scoring run ranked its sell board from. The first sell-path verification (hk 6667)
runs on the KIS mock account, which no scoring run reads, so a build can instead be
given a :class:`MockAccount`: the positions of that one account, read by
:mod:`app.services.kis_mock_level_plan_holdings` (outside this package, which may
not touch a broker) with the basis they came from.

This module is pure. A mock build keeps the operator's live watchlist out of the
plan: its rows are ``account_type`` mock whatever the watchlist says, and a symbol
the watchlist lists for live is left out of the mock batch so it cannot supersede
the live plan's version (``params.mock_account.live_listed_skipped``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Final

from app.services.level_plans import scoring
from app.services.level_plans.vocabulary import MOCK_ACCOUNT, live_batch_predicate

__all__ = [
    "ACCOUNT",
    "SUPPORTED_MARKETS",
    "STATES",
    "MockAccount",
    "live_batch_predicate",
]

#: The one mock account this build serves.
ACCOUNT: Final = MOCK_ACCOUNT
#: KIS mock trades KRX regular-session cash equities only.
SUPPORTED_MARKETS: Final = frozenset({"kr"})
#: ``ok`` and ``confirmed_empty`` are facts; the other two are a read that did not
#: happen (``unavailable``) or failed (``read_failed``), never "no holdings".
STATES: Final = ("ok", "confirmed_empty", "unavailable", "read_failed")


@dataclass(frozen=True, slots=True)
class MockAccount:
    """Held positions of the mock account, or the reason there are none to use."""

    positions: scoring.HeldPositions
    state: str
    #: Where the quantities came from (``kis_mock_balance`` or
    #: ``kis_mock_ledger_net`` basis); ``None`` when nothing could be read.
    basis: str | None = None
    observed_at: datetime | None = None
    account_ref: str | None = None
    #: Why the first-choice read was not used, when a fallback or a failure followed.
    note: str | None = None

    def __post_init__(self) -> None:
        if self.state not in STATES:
            raise ValueError(f"invalid mock account state {self.state!r}")
        if self.positions.usable != (self.state in ("ok", "confirmed_empty")):
            raise ValueError("mock account state and usability disagree")

    @property
    def record(self) -> dict[str, str | None]:
        """What the batch stores about the read (never an account number)."""
        return {
            "account": ACCOUNT,
            "holdings_state": self.state,
            "holdings_basis": self.basis,
            "holdings_observed_at": (
                None if self.observed_at is None else self.observed_at.isoformat()
            ),
            "holdings_reason": self.positions.reason,
            "holdings_note": self.note,
        }
