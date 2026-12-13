"""The live pilot's risk envelope is an operator decision, not configuration."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest

from app.services.brokers.binance.spot_live_pilot import constants


def test_locked_envelope() -> None:
    constants.assert_limits_locked()
    assert constants.LOCKED_LIMITS.order_notional_usdt == Decimal("200")
    assert constants.LOCKED_LIMITS.orders_per_kst_day == 20
    assert constants.LOCKED_LIMITS.symbols == frozenset(
        {"BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "BNBUSDT", "DOGEUSDT"}
    )
    assert dict(constants.LOCKED_LIMITS.disabled_symbols) == {
        "BNBUSDT": "bnb_fee_bound_unproven"
    }


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("symbols", frozenset({"BTCUSDT", "UNAUTHORIZEDUSDT"})),
        ("disabled_symbols", ()),
        ("order_notional_usdt", Decimal("201")),
        ("orders_per_kst_day", 21),
        ("held_cost_and_open_buys_usdt", Decimal("601")),
        ("daily_realized_loss_usdt", Decimal("51")),
        (
            "buy_end_exclusive_utc",
            constants.LOCKED_LIMITS.buy_end_exclusive_utc + timedelta(seconds=1),
        ),
        ("quote_max_age_seconds", 6),
        ("buy_ask_factor", Decimal("1.006")),
        ("sell_bid_factor", Decimal("0.994")),
        ("exit_bid_factor", Decimal("0.997")),
        ("exit_line_factor", Decimal("0.98")),
    ],
)
def test_mutated_envelope_is_refused(monkeypatch, field, value) -> None:
    monkeypatch.setattr(
        constants, "LOCKED_LIMITS", replace(constants.LOCKED_LIMITS, **{field: value})
    )
    with pytest.raises(RuntimeError, match="pilot_limits_changed"):
        constants.assert_limits_locked()
