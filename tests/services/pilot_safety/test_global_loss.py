"""Pure tests for the global-loss combiner (hk 7441)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.services.pilot_safety.global_loss import (
    GLOBAL_LOSS_LIMIT_KRW,
    combine,
    limit_reached,
)
from app.services.pilot_safety.journal_pnl import OpenLot, PilotLedger


def _ledger(
    pilot: str,
    realized: Decimal | None,
    currency: str,
    lots: tuple[OpenLot, ...] = (),
    reasons: tuple[str, ...] = (),
) -> PilotLedger:
    return PilotLedger(
        pilot=pilot,
        realized=realized,
        currency=currency,
        open_lots=lots,
        unknown_reasons=reasons,
    )


def test_global_loss_limit_is_locked():
    assert GLOBAL_LOSS_LIMIT_KRW == Decimal("1000000")


def test_combine_sums_realized_across_currencies():
    ledgers = (
        _ledger("p2", Decimal("-100000"), "KRW"),
        _ledger("p6", Decimal("-50"), "USD"),
    )
    gl = combine(ledgers, usd_krw=Decimal("1300"))
    assert gl.total_krw == Decimal("-165000")
    assert not limit_reached(gl)


def test_open_lots_do_not_require_price_marks_or_create_unrealized_loss():
    lot = OpenLot("p6", "NASD", "NVDA", Decimal(1), Decimal("1000"), "USD")
    gl = combine((_ledger("p6", Decimal("-1"), "USD", lots=(lot,)),), Decimal("1300"))
    assert gl.total_krw == Decimal("-1300")
    assert not limit_reached(gl)


@pytest.mark.parametrize(
    "fx", [None, Decimal(0), Decimal(-1), Decimal("NaN"), Decimal("Infinity")]
)
def test_invalid_fx_with_usd_component_fails_closed(fx):
    gl = combine(
        (_ledger("p6", Decimal("-10"), "USD"),),
        usd_krw=fx,
    )
    assert gl.total_krw is None
    assert limit_reached(gl)


def test_unreadable_ledger_fails_closed():
    gl = combine(
        (_ledger("p4", None, "USD", reasons=("journal_unreadable",)),),
        usd_krw=Decimal("1300"),
    )
    assert gl.total_krw is None
    assert "journal_unreadable" in gl.unknown_reasons
    assert limit_reached(gl)


def test_breach_at_limit():
    gl = combine(
        (_ledger("p2", Decimal("-1000000"), "KRW"),),
        usd_krw=Decimal("1300"),
    )
    assert gl.total_krw == Decimal("-1000000")
    assert limit_reached(gl)


def test_open_usd_lot_without_realized_pnl_needs_no_fx():
    lot = OpenLot("p4", "binance_usdm", "BTCUSDT", Decimal(1), Decimal(100), "USD")
    gl = combine((_ledger("p4", Decimal(0), "USD", (lot,)),), usd_krw=None)
    assert gl.total_krw == Decimal(0)
