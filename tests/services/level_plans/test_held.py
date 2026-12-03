"""hk 8024 — a held symbol gets one reduce, hold or watch row (no database).

Table-driven over :func:`app.services.level_plans.held.plan_held` with hand-built
daily bars. The expected numbers are worked out by hand in the comments of
``_peak_bars`` (KRX ticks: 10 KRW between 5,000 and 20,000).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from app.services.candidate_scoring.arm_rules import COST_BPS
from app.services.level_plans import held, trigger_rules, v2
from app.services.level_plans.rules import (
    Bar,
    DailyPlanBound,
    PlanRequest,
    WatchlistBound,
)
from app.services.level_plans.vocabulary import RATIONALE_CODES, WATCH_REASONS

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 2, 0, 30, tzinfo=UTC)
SESSION = date(2026, 12, 2)
EXPIRY = datetime(2026, 12, 8, 14, 59, tzinfo=UTC)
D = Decimal


def _bars(*, high=D(10050), low=D(9950), close=D(10000), overrides=None, now=NOW):
    """40 flat daily bars (one a day, the last the day before the cutoff)."""
    overrides = overrides or {}
    out = []
    for index in range(40):
        bar = {"high": high, "low": low, "close": close, "open": close}
        bar.update(overrides.get(index, {}))
        out.append(
            Bar(
                time=now - timedelta(days=40 - index),
                open=bar["open"],
                high=bar["high"],
                low=bar["low"],
                close=bar["close"],
                volume=D(100),
            )
        )
    return tuple(out)


def _peak_bars(now=NOW):
    """A swing high 10,900 (bar 25) above the last close 10,000, a swing low 9,800.

    The last 14 true ranges are 13 x 100 and one 250 (bar 33, low 9,800), so
    ATR = 1550 / 14 = 110.714...; stop = floor_tick(9800 - ATR/2) = 9,740;
    invalidation = floor_tick(9800 - ATR) = 9,680; the protective floor =
    ceil_tick(9740 x 0.99) = 9,650.
    """
    return _bars(
        overrides={25: {"high": D(10900)}, 33: {"low": D(9800)}},
        now=now,
    )


def _request(bars=None, **overrides) -> PlanRequest:
    base = {
        "market": "kr",
        "symbol": "234567",
        "bars": bars if bars is not None else _peak_bars(),
        "cutoff": NOW,
        "observed_at": NOW,
        "expires_at": EXPIRY,
    }
    base.update(overrides)
    return PlanRequest(**base)


def _held(**overrides) -> held.HeldContext:
    base = {
        "held_quantity": D(120),
        "account_quantities": (("kis:aaaaaaaaaaaaaaaa", D(120)),),
        "reserved_quantity": D(20),
        "session_date": SESSION,
    }
    base.update(overrides)
    return held.HeldContext(**base)


# ---- a held symbol with a strong basis: one reduce row ---------------------


def test_a_strong_basis_gives_a_reduce_row_with_the_basis_recorded() -> None:
    result = held.plan_held(_request(), _held())
    plan, record = result.plan, result.record

    assert plan.state == "active" and plan.reason_code is None
    # a reduce row has no buy zone and its order is the reduce method
    assert (plan.buy_limit_price, plan.buy_max_price) == (None, None)
    assert plan.quantity == D(100)  # held 120 less 20 on open sell orders
    assert plan.sell_target_price == D(10900)
    assert plan.stop_price == D(9740) and plan.invalidation_price == D(9680)
    assert plan.notional == D(100) * D(10900)
    assert plan.valid_until == EXPIRY
    fields = plan.v2
    assert (fields.side, fields.horizon) == ("reduce", "short")
    assert fields.rule_version == trigger_rules.RULE_VERSION
    assert fields.trigger_kind == "bid_target_or_stop"
    assert fields.trigger_params["target_price"] == "10900"
    assert fields.trigger_params["stop_price"] == "9740"
    assert fields.trigger_params["min_bid_depth"] == "100"
    assert fields.price_method == "limit_at_bid"
    assert (fields.price_lower, fields.price_upper) == (D(9650), D(10900))
    assert fields.price_params == {"stop_price": "9740", "max_slippage_bps": "100"}
    assert {"held_reduce", "swing_resistance", "atr_stop"} <= set(plan.rationale_codes)

    take_profit = record["take_profit"]
    assert take_profit["price_basis"] == "swing_resistance"
    assert take_profit["basis_price"] == "10900"
    assert take_profit["basis_known_at"] == (NOW - timedelta(days=1)).isoformat()
    # (10900 - 10000) / 10000 = 9%, less the 25 bp KR cost
    assert take_profit["gross_return"] == "0.09"
    assert take_profit["cost_bps"] == "25" and take_profit["net_return"] == "0.0875"
    assert take_profit["min_net_return"] == "0.02"
    assert (take_profit["weak_basis"], take_profit["net_below_minimum"]) == (
        False,
        False,
    )
    assert record["stop"]["stop_price"] == "9740"
    assert record["stop"]["price_basis"] == "swing_support"
    assert record["decision"] == "reduce" and record["reason"] is None
    # the decision table is stated on the row
    assert record["table"] == {
        "cost_bps": "25",
        "min_net_return": "0.02",
        "max_slippage_bps": "100",
        "prior_high_bars": "20",
    }
    # take-profit and stop are separate conditions; a thesis break is a third
    assert record["thesis"]["source"] == "none_recorded"
    assert record["thesis"]["state"] == "unreviewed"
    quantity = record["quantity"]
    assert quantity["held"] == "120" and quantity["reserved_sell"] == "20"
    assert quantity["reservation_state"] == "known" and quantity["planned"] == "100"
    assert quantity["accounts"] == [
        {"account_ref": "kis:aaaaaaaaaaaaaaaa", "quantity": "120"}
    ]


def test_the_cost_in_the_table_is_the_candidate_scoring_figure_per_market() -> None:
    assert held.decision_table("kr")["cost_bps"] == str(COST_BPS["kr"])
    assert held.decision_table("kr_nxt")["cost_bps"] == str(COST_BPS["kr"])
    assert held.decision_table("us")["cost_bps"] == str(COST_BPS["us"])
    assert held.decision_table("us_day")["cost_bps"] == str(COST_BPS["us"])
    assert held.decision_table("upbit")["cost_bps"] == str(COST_BPS["upbit"])
    assert held.decision_table("upbit")["min_net_return"] == "0.015"
    assert held.decision_table("kr")["min_net_return"] == "0.02"


def test_the_target_follows_the_prior_high_when_no_swing_high_stands_above() -> None:
    # No swing high, but bar 38's high 10,500 is the highest of the last 20 bars.
    bars = _bars(overrides={38: {"high": D(10500)}})
    result = held.plan_held(_request(bars), _held())
    assert result.record["take_profit"]["price_basis"] == "recent_range_target"
    assert result.record["take_profit"]["basis_price"] == "10500"
    assert result.plan.sell_target_price == D(10500)
    assert result.plan.state == "active"


def test_a_watchlist_minimum_sell_raises_the_target_and_keeps_the_basis() -> None:
    bound = WatchlistBound(
        market="kr",
        symbol="234567",
        budget_krw=D(1_000_000),
        allowed_side="both",
        min_sell_price=D(11000),
    )
    result = held.plan_held(_request(watchlist=bound), _held())
    assert result.plan.sell_target_price == D(11000)
    assert "watchlist_min_sell_raised" in result.plan.rationale_codes
    assert result.record["take_profit"]["price_basis"] == "swing_resistance"
    assert result.plan.mock_only is False  # a listed symbol


def test_an_unlisted_symbol_is_mock_only() -> None:
    assert held.plan_held(_request(), _held()).plan.mock_only is True


# ---- hold: weak basis, low net return, an intact long-term thesis ----------


def _assert_hold(result, detail: str, *, thesis="unreviewed", review="2026-12-09"):
    plan = result.plan
    assert plan.state == "watch" and plan.reason_code == "long_horizon_hold"
    assert plan.reason_detail == detail
    assert (plan.quantity, plan.notional) == (None, None)
    fields = plan.v2
    assert (fields.side, fields.horizon) == ("reduce", "long")
    assert (fields.trigger_kind, fields.price_method) == (None, None)
    assert fields.judgement == "hold" and fields.thesis_state == thesis
    assert fields.next_review_date == review
    assert result.record["decision"] == "hold" and result.record["reason"] == detail


def test_a_weak_price_basis_is_a_hold_not_an_order() -> None:
    # Every high is at or below the last close: no observed price above it, so the
    # only target left is an ATR multiple of the close.
    bars = _bars(high=D(10000), low=D(9900))
    result = held.plan_held(_request(bars), _held())
    _assert_hold(result, "held_weak_price_basis")
    assert "held_weak_price_basis" in result.plan.rationale_codes
    take_profit = result.record["take_profit"]
    assert take_profit["price_basis"] == "atr_target_fallback"
    assert take_profit["weak_basis"] is True
    # the legs are still recorded so the reason for the hold can be read
    assert result.record["stop"]["stop_price"]


def test_a_net_return_below_the_minimum_is_a_hold() -> None:
    # A swing high only 1% above the close: net 1% - 0.25% = 0.75% < 2%.
    bars = _bars(overrides={25: {"high": D(10100)}, 33: {"low": D(9800)}})
    result = held.plan_held(_request(bars), _held())
    _assert_hold(result, "held_net_return_below_minimum")
    take_profit = result.record["take_profit"]
    assert (
        take_profit["net_below_minimum"] is True and take_profit["weak_basis"] is False
    )
    assert take_profit["net_return"] == "0.0075"


@pytest.mark.parametrize(
    ("thesis", "review"), [("intact", "2026-12-16"), ("unreviewed", "2026-12-09")]
)
def test_a_declared_long_term_thesis_that_holds_is_a_hold_whatever_the_price(
    thesis: str, review: str
) -> None:
    # The strong basis would make this a reduce row; the long-term thesis holds.
    result = held.plan_held(_request(), _held(thesis_state=thesis))
    _assert_hold(result, "thesis_intact", thesis=thesis, review=review)
    assert result.record["thesis"]["source"] == "operator_declared"
    assert result.record["thesis"]["judgement"] == "hold"
    assert result.record["take_profit"]["target_price"] == "10900"


@pytest.mark.parametrize(
    ("thesis", "judgement", "review"),
    [("weakened", "reduce", "2026-12-09"), ("broken", "exit", "2026-12-03")],
)
def test_a_weakened_or_broken_thesis_keeps_the_price_legs_and_records_the_judgement(
    thesis: str, judgement: str, review: str
) -> None:
    result = held.plan_held(_request(), _held(thesis_state=thesis))
    assert result.plan.state == "active"
    assert result.plan.v2.side == "reduce" and result.plan.v2.horizon == "short"
    recorded = result.record["thesis"]
    assert (recorded["state"], recorded["judgement"]) == (thesis, judgement)
    assert recorded["next_review_date"] == review
    assert recorded["source"] == "operator_declared"


def test_a_weakened_thesis_with_a_weak_basis_is_a_watch_row_not_a_hold() -> None:
    bars = _bars(high=D(10000), low=D(9900))
    result = held.plan_held(_request(bars), _held(thesis_state="weakened"))
    plan = result.plan
    assert plan.state == "watch" and plan.reason_code == "held_weak_price_basis"
    assert (plan.v2.horizon, plan.v2.judgement) == ("short", None)
    assert result.record["decision"] == "watch"
    assert result.record["thesis"]["judgement"] == "reduce"


# ---- quantity ---------------------------------------------------------------


def test_quantity_is_the_held_quantity_net_of_open_sell_orders() -> None:
    result = held.plan_held(_request(), _held(reserved_quantity=D(45)))
    assert result.plan.quantity == D(75)
    assert result.plan.v2.trigger_params["min_bid_depth"] == "75"


def test_an_unread_reservation_keeps_the_held_quantity_and_says_so() -> None:
    result = held.plan_held(
        _request(),
        _held(
            reserved_quantity=None, reservation_reason="sell_reservation_read_failed"
        ),
    )
    assert result.plan.quantity == D(120)
    assert "held_sell_reservation_unread" in result.plan.rationale_codes
    quantity = result.record["quantity"]
    assert quantity["reservation_state"] == "unknown"
    assert quantity["reservation_reason"] == "sell_reservation_read_failed"
    assert quantity["reserved_sell"] is None


@pytest.mark.parametrize("reserved", [D(120), D(500)])
def test_a_fully_reserved_position_is_a_watch_row(reserved: Decimal) -> None:
    result = held.plan_held(_request(), _held(reserved_quantity=reserved))
    assert result.plan.state == "watch"
    assert result.plan.reason_code == "held_fully_reserved"
    assert result.plan.v2.trigger_kind is None


@pytest.mark.parametrize("quantity", [None, D(0)])
def test_an_unknown_held_quantity_is_a_watch_row(quantity) -> None:
    result = held.plan_held(_request(), _held(held_quantity=quantity))
    assert result.plan.reason_code == "held_quantity_unknown"
    assert result.plan.state == "watch"


def test_a_fraction_of_a_share_is_not_an_order_on_an_equity_market() -> None:
    result = held.plan_held(
        _request(), _held(held_quantity=D("1.6"), reserved_quantity=D("1.0"))
    )
    assert result.plan.reason_code == "budget_below_one_share"
    assert result.plan.reason_detail == "held_quantity_below_one_unit"


def test_an_equity_quantity_is_floored_to_whole_shares() -> None:
    result = held.plan_held(
        _request(), _held(held_quantity=D("10.9"), reserved_quantity=D(0))
    )
    assert result.plan.quantity == D(10)


# ---- bounds and data refusals ---------------------------------------------


def test_a_buy_only_watchlist_symbol_gets_no_sell_plan() -> None:
    bound = WatchlistBound(
        market="kr", symbol="234567", budget_krw=D(1_000_000), allowed_side="buy"
    )
    result = held.plan_held(_request(watchlist=bound), _held())
    assert result.plan.reason_code == "watchlist_side_buy_only"
    assert result.plan.state == "watch"


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"halted": True}, "halted_suspect"),
        ({"expires_at": None}, "calendar_unknown"),
        ({"expires_at": NOW - timedelta(hours=1)}, "expiry_passed"),
        ({"bars": _bars()[:10]}, "insufficient_history"),
        (
            {
                "bars": tuple(
                    replace(b, time=b.time - timedelta(days=30)) for b in _bars()
                )
            },
            "stale_bars",
        ),
        ({"market": "kr_nxt", "nxt_eligible": False}, "symbol_not_nxt_eligible"),
    ],
    ids=lambda v: v if isinstance(v, str) else "",
)
def test_unusable_market_data_is_a_short_watch_row_with_a_closed_reason(
    overrides: dict, reason: str
) -> None:
    result = held.plan_held(_request(**overrides), _held())
    plan = result.plan
    assert plan.state == "watch" and plan.reason_code == reason
    assert reason in WATCH_REASONS
    assert (plan.v2.side, plan.v2.horizon) == ("reduce", "short")
    assert plan.v2.trigger_kind is None
    assert result.record["decision"] == "watch"
    # the quantity block is kept so the held amount is not lost
    assert result.record["quantity"]["held"] == "120"


def test_a_daily_plan_minimum_sell_and_expiry_bound_the_row() -> None:
    bound = DailyPlanBound(
        version_seq=3,
        actionable=False,  # a buy-side gate: it does not stop a reduce
        max_buy_price=None,
        min_sell_price=D(11200),
        valid_until=EXPIRY - timedelta(days=2),
    )
    result = held.plan_held(_request(daily_plan=bound), _held())
    assert result.plan.state == "active"
    assert result.plan.sell_target_price == D(11200)
    assert result.plan.valid_until == EXPIRY - timedelta(days=2)


def test_an_unknown_market_or_symbol_is_a_programming_error() -> None:
    with pytest.raises(ValueError, match="invalid_symbol"):
        held.plan_held(_request(symbol="not-a-code"), _held())
    with pytest.raises(ValueError, match="naive_timestamp"):
        held.plan_held(_request(cutoff=NOW.replace(tzinfo=None)), _held())


# ---- crypto ----------------------------------------------------------------


def _upbit(bars) -> PlanRequest:
    return PlanRequest(
        market="upbit",
        symbol="KRW-BTC",
        bars=bars,
        cutoff=NOW,
        observed_at=NOW,
        expires_at=NOW + timedelta(days=3),
    )


def test_a_crypto_quantity_keeps_eight_places_and_the_minimum_order() -> None:
    bars = _bars(
        high=D(100_000_000),
        low=D(99_000_000),
        close=D(100_000_000),
        overrides={25: {"high": D(110_000_000)}, 33: {"low": D(98_000_000)}},
    )
    result = held.plan_held(
        _upbit(bars), _held(held_quantity=D("0.12345678901"), reserved_quantity=D(0))
    )
    assert result.plan.state == "active"
    assert result.plan.quantity == D("0.12345678")
    # a dust position below the 5,000 KRW minimum is not an order
    dust = held.plan_held(
        _upbit(bars), _held(held_quantity=D("0.00001"), reserved_quantity=D(0))
    )
    assert dust.plan.reason_code == "budget_below_min_notional"


# ---- the vocabulary the rows use is closed ---------------------------------


def test_every_code_a_held_row_can_carry_is_in_the_closed_vocabulary() -> None:
    cases = [
        held.plan_held(_request(), _held()),
        held.plan_held(_request(), _held(reserved_quantity=None)),
        held.plan_held(_request(), _held(thesis_state="intact")),
        held.plan_held(_request(_bars(high=D(10000), low=D(9900))), _held()),
        held.plan_held(_request(), _held(held_quantity=None)),
        held.plan_held(_request(), _held(reserved_quantity=D(500))),
    ]
    for result in cases:
        assert set(result.plan.rationale_codes) <= set(RATIONALE_CODES)
        if result.plan.reason_code is not None:
            assert result.plan.reason_code in WATCH_REASONS
    assert v2.derive_reduce_watch  # exported
