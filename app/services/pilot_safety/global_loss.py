"""Combine realized net pilot P&L in KRW (hk 7441)."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from app.services.pilot_safety.journal_pnl import PilotLedger

GLOBAL_LOSS_LIMIT_KRW = Decimal("1000000")

#: Ledger currencies that convert through the USD/KRW rate (USDT ≈ USD).
_USD_LIKE = frozenset({"USD", "USDT"})


@dataclass(frozen=True, slots=True)
class PilotPnL:
    pilot: str
    realized_krw: Decimal | None
    currency: str


@dataclass(frozen=True, slots=True)
class GlobalLoss:
    total_krw: Decimal | None  # None = unknown → fail closed
    per_pilot: tuple[PilotPnL, ...] = field(default_factory=tuple)
    unknown_reasons: tuple[str, ...] = field(default_factory=tuple)


def _to_krw(value: Decimal, currency: str, usd_krw: Decimal | None) -> Decimal | None:
    if currency == "KRW":
        return value
    if currency in _USD_LIKE:
        if not value:
            return Decimal(0)
        if usd_krw is None or not usd_krw.is_finite() or usd_krw <= 0:
            return None
        return value * usd_krw
    return None


def combine(ledgers: tuple[PilotLedger, ...], usd_krw: Decimal | None) -> GlobalLoss:
    """Sum realized net P&L across all pilot journals."""
    total = Decimal(0)
    unknown = False
    per_pilot: list[PilotPnL] = []
    reasons: list[str] = []

    for ledger in ledgers:
        reasons.extend(ledger.unknown_reasons)
        if ledger.realized is None:
            unknown = True
            realized_krw = None
        else:
            realized_krw = _to_krw(ledger.realized, ledger.currency, usd_krw)
            if realized_krw is None:
                unknown = True
                reasons.append(f"{ledger.pilot}:realized_fx_missing")
            else:
                total += realized_krw

        per_pilot.append(
            PilotPnL(
                pilot=ledger.pilot,
                realized_krw=realized_krw,
                currency=ledger.currency,
            )
        )

    return GlobalLoss(
        total_krw=None if unknown else total,
        per_pilot=tuple(per_pilot),
        unknown_reasons=tuple(reasons),
    )


def limit_reached(gl: GlobalLoss) -> bool:
    """Unknown counts as breach — the layer fails closed."""
    if gl.total_krw is None:
        return True
    return gl.total_krw <= -GLOBAL_LOSS_LIMIT_KRW
