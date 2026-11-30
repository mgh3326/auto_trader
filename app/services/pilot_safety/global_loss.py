"""Pure global-loss combiner (hk 7441).

Folds the four pilot ledgers into one KRW number: realized pnl plus mark-to-
market unrealized pnl of every open lot. Anything that cannot be priced —
an unreadable journal, a missing mark, a missing FX rate while a USD
component exists — makes the total ``None`` (unknown), and ``limit_reached``
treats unknown the same as breach: the layer fails closed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from app.services.pilot_safety.caps import GLOBAL_LOSS_LIMIT_KRW
from app.services.pilot_safety.journal_pnl import PilotLedger

#: Ledger currencies that convert through the USD/KRW rate (USDT ≈ USD).
_USD_LIKE = frozenset({"USD", "USDT"})


@dataclass(frozen=True, slots=True)
class PilotPnL:
    pilot: str
    realized_krw: Decimal | None
    unrealized_krw: Decimal | None
    currency: str
    open_lots: int


@dataclass(frozen=True, slots=True)
class GlobalLoss:
    total_krw: Decimal | None  # None = unknown → fail closed
    per_pilot: tuple[PilotPnL, ...] = field(default_factory=tuple)
    unknown_reasons: tuple[str, ...] = field(default_factory=tuple)


def _to_krw(
    value: Decimal, currency: str, usd_krw: Decimal | None, *, open_lot: bool = False
) -> Decimal | None:
    if currency == "KRW":
        return value
    if currency in _USD_LIKE:
        if not value and not open_lot:
            return Decimal(0)
        if usd_krw is None or not usd_krw.is_finite() or usd_krw <= 0:
            return None
        return value * usd_krw
    return None


def combine(
    ledgers: tuple[PilotLedger, ...],
    marks: dict[tuple[str, str], Decimal | None],
    usd_krw: Decimal | None,
) -> GlobalLoss:
    """Sum realized + unrealized across pilots, in KRW.

    ``marks`` keys are ``(pilot, symbol)`` — a ``None`` mark or a missing key
    makes that lot's unrealized unknown, hence the whole total unknown.
    ``usd_krw=None`` while any USD-denominated component exists → unknown.
    """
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

        unrealized_krw = Decimal(0)
        for lot in ledger.open_lots:
            mark = marks.get((lot.pilot, lot.symbol))
            if mark is None or not mark.is_finite() or mark <= 0:
                unknown = True
                unrealized_krw = None
                reasons.append(f"{lot.pilot}:{lot.symbol}:mark_missing")
                break
            pnl_krw = _to_krw(
                (mark - lot.entry_price) * lot.quantity,
                lot.currency,
                usd_krw,
                open_lot=True,
            )
            if pnl_krw is None:
                unknown = True
                unrealized_krw = None
                reasons.append(f"{lot.pilot}:{lot.symbol}:unrealized_fx_missing")
                break
            unrealized_krw += pnl_krw
        if unrealized_krw is not None:
            total += unrealized_krw

        per_pilot.append(
            PilotPnL(
                pilot=ledger.pilot,
                realized_krw=realized_krw,
                unrealized_krw=unrealized_krw,
                currency=ledger.currency,
                open_lots=len(ledger.open_lots),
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
