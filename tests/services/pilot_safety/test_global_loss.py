"""Pure tests for the global-loss combiner (hk 7441)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.services.pilot_safety.caps import (
    GLOBAL_LOSS_LIMIT_KRW,
    open_position_value_cap,
)
from app.services.pilot_safety.global_loss import combine, limit_reached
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


def test_caps_are_locked_values():
    from app.services.brokers.binance.usdm_live_pilot.config import FILL_HALT
    from app.services.brokers.bithumb.pilot_policy import MAX_NOTIONAL_KRW
    from app.services.kis_live_p2_limits import P2_PRICE_CAP
    from app.services.kis_us_daymarket_pilot.limits import PRICE_CAP_USD, QUANTITY

    assert GLOBAL_LOSS_LIMIT_KRW == Decimal("1000000")
    assert open_position_value_cap("p2") == Decimal(P2_PRICE_CAP)
    assert open_position_value_cap("p4") == FILL_HALT
    assert open_position_value_cap("p5") == MAX_NOTIONAL_KRW
    assert open_position_value_cap("p6") == PRICE_CAP_USD * QUANTITY


def test_combine_sums_realized_across_currencies():
    ledgers = (
        _ledger("p2", Decimal("-100000"), "KRW"),
        _ledger("p6", Decimal("-50"), "USD"),
    )
    gl = combine(ledgers, marks={}, usd_krw=Decimal("1300"))
    assert gl.total_krw == Decimal("-165000")
    assert not limit_reached(gl)


def test_unrealized_uses_supplied_marks():
    lot = OpenLot(
        pilot="p6",
        venue="NASD",
        symbol="NVDA",
        quantity=Decimal(1),
        entry_price=Decimal("200"),
        currency="USD",
    )
    ledgers = (_ledger("p6", Decimal(0), "USD", lots=(lot,)),)
    gl = combine(
        ledgers,
        marks={("p6", "NVDA"): Decimal("150")},
        usd_krw=Decimal("1300"),
    )
    assert gl.total_krw == Decimal("-65000")


def test_missing_mark_fails_closed():
    lot = OpenLot(
        pilot="p2",
        venue="KRX",
        symbol="005930",
        quantity=Decimal(1),
        entry_price=Decimal("100"),
        currency="KRW",
    )
    gl = combine(
        (_ledger("p2", Decimal(0), "KRW", lots=(lot,)),),
        marks={},
        usd_krw=Decimal("1300"),
    )
    assert gl.total_krw is None
    assert limit_reached(gl)


@pytest.mark.parametrize(
    "fx", [None, Decimal(0), Decimal(-1), Decimal("NaN"), Decimal("Infinity")]
)
def test_invalid_fx_with_usd_component_fails_closed(fx):
    gl = combine(
        (_ledger("p6", Decimal("-10"), "USD"),),
        marks={},
        usd_krw=fx,
    )
    assert gl.total_krw is None
    assert limit_reached(gl)


def test_unreadable_ledger_fails_closed():
    gl = combine(
        (_ledger("p4", None, "USD", reasons=("journal_unreadable",)),),
        marks={},
        usd_krw=Decimal("1300"),
    )
    assert gl.total_krw is None
    assert "journal_unreadable" in gl.unknown_reasons
    assert limit_reached(gl)


def test_breach_at_limit():
    gl = combine(
        (_ledger("p2", Decimal("-1000000"), "KRW"),),
        marks={},
        usd_krw=Decimal("1300"),
    )
    assert gl.total_krw == Decimal("-1000000")
    assert limit_reached(gl)


def test_break_even_open_usd_lot_still_requires_fx():
    lot = OpenLot("p4", "binance_usdm", "BTCUSDT", Decimal(1), Decimal(100), "USD")
    gl = combine(
        (_ledger("p4", Decimal(0), "USD", (lot,)),),
        marks={("p4", "BTCUSDT"): Decimal(100)},
        usd_krw=None,
    )
    assert limit_reached(gl)
