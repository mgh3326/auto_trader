"""hk 7464 — pure level-plan rules."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.services.level_plans import rules
from app.services.level_plans.rules import (
    Bar,
    DailyPlanBound,
    NonPriceInputs,
    PlanRequest,
    WatchlistBound,
)

pytestmark = [pytest.mark.unit]

CUTOFF = datetime(2026, 11, 27, 0, 30, tzinfo=UTC)
EXPIRY = datetime(2026, 12, 4, 14, 59, tzinfo=UTC)


def _bars(
    count: int = 40,
    *,
    start: str = "100",
    step: str = "0.5",
    half_span: str = "0.6",
    last: datetime = CUTOFF - timedelta(days=1),
) -> tuple[Bar, ...]:
    price = Decimal(start)
    bars: list[Bar] = []
    for index in range(count):
        close = price + Decimal(step) * index
        bars.append(
            Bar(
                time=last - timedelta(days=count - 1 - index),
                open=close - Decimal("0.2"),
                high=close + Decimal(half_span),
                low=close - Decimal(half_span),
                close=close,
                volume=Decimal("1000"),
            )
        )
    return tuple(bars)


def _request(**overrides) -> PlanRequest:
    base = {
        "market": "kr",
        "symbol": "005930",
        "bars": _bars(),
        "cutoff": CUTOFF,
        "observed_at": CUTOFF,
        "expires_at": EXPIRY,
    }
    base.update(overrides)
    return PlanRequest(**base)  # type: ignore[arg-type]


def test_active_plan_has_zone_size_target_stop_and_expiry() -> None:
    plan = rules.build_plan(_request())

    assert plan.state == "active"
    assert plan.reason_code is None
    assert plan.quote_currency == "KRW"
    assert plan.buy_limit_price is not None and plan.buy_limit_price > 0
    assert plan.buy_max_price == rules.floor_tick("kr", _bars()[-1].close)
    assert plan.buy_limit_price < plan.buy_max_price
    assert plan.stop_price < plan.buy_limit_price
    assert plan.invalidation_price < plan.buy_limit_price
    assert plan.sell_target_price >= plan.buy_limit_price * Decimal("1.02")
    assert (
        plan.quantity is not None and plan.quantity == plan.quantity.to_integral_value()
    )
    assert plan.quantity >= 1
    assert plan.notional == plan.buy_limit_price * plan.quantity
    assert plan.valid_until == EXPIRY
    assert "atr_stop" in plan.rationale_codes
    assert "support_invalidation" in plan.rationale_codes
    assert plan.budget_source == "default"
    # No operator watchlist row => the plan is a mock level, not a live one.
    assert plan.mock_only is True
    assert "mock_unlisted_candidate" in plan.rationale_codes


def test_insufficient_history_is_a_watch_row() -> None:
    plan = rules.build_plan(_request(bars=_bars(count=10)))
    assert plan.state == "watch"
    assert plan.reason_code == "insufficient_history"
    assert plan.buy_limit_price is None


def test_unknown_calendar_is_a_watch_row() -> None:
    plan = rules.build_plan(_request(expires_at=None))
    assert plan.reason_code == "calendar_unknown"


def test_halted_symbol_is_a_watch_row() -> None:
    assert rules.build_plan(_request(halted=True)).reason_code == "halted_suspect"


def test_a_watch_row_never_carries_an_expiry_before_the_cutoff() -> None:
    plan = rules.build_plan(
        _request(halted=True, expires_at=CUTOFF - timedelta(minutes=1))
    )
    assert plan.state == "watch"
    assert plan.valid_until is None


def test_nxt_requires_eligibility() -> None:
    plan = rules.build_plan(_request(market="kr_nxt", nxt_eligible=False))
    assert plan.reason_code == "symbol_not_nxt_eligible"


def test_stale_bars_do_not_produce_an_active_plan() -> None:
    old = CUTOFF - timedelta(days=30)
    plan = rules.build_plan(_request(bars=_bars(last=old)))
    assert plan.reason_code == "stale_bars"


def test_budget_below_one_share_is_a_watch_row() -> None:
    plan = rules.build_plan(_request(budget=Decimal("10")))
    assert plan.reason_code == "budget_below_one_share"


def test_watchlist_side_sell_only_refuses_the_buy_zone() -> None:
    bound = WatchlistBound(
        market="kr",
        symbol="005930",
        budget_krw=Decimal("1500000"),
        allowed_side="sell",
    )
    plan = rules.build_plan(_request(watchlist=bound))
    assert plan.reason_code == "watchlist_side_sell_only"


def test_watchlist_budget_and_bounds_apply() -> None:
    close = _bars()[-1].close
    bound = WatchlistBound(
        market="kr",
        symbol="005930",
        budget_krw=Decimal("600000"),
        allowed_side="both",
        max_buy_price=rules.floor_tick("kr", close - Decimal("1.5")),
        min_sell_price=rules.ceil_tick("kr", close + Decimal("40")),
    )
    plan = rules.build_plan(_request(watchlist=bound))
    assert plan.state == "active"
    assert plan.budget_source == "watchlist"
    assert plan.budget == Decimal("600000")
    assert plan.buy_max_price <= bound.max_buy_price
    assert plan.sell_target_price >= bound.min_sell_price
    assert "watchlist_max_buy_clamped" in plan.rationale_codes
    assert "watchlist_min_sell_raised" in plan.rationale_codes


def test_watchlist_max_price_below_the_zone_is_a_watch_row() -> None:
    bound = WatchlistBound(
        market="kr",
        symbol="005930",
        budget_krw=Decimal("1500000"),
        allowed_side="both",
        max_buy_price=Decimal("1"),
    )
    plan = rules.build_plan(_request(watchlist=bound))
    assert plan.reason_code == "watchlist_max_buy_below_zone"


def test_flow_against_and_unclassified_disclosure_only_shrink_the_budget() -> None:
    base = rules.build_plan(_request())
    shrunk = rules.build_plan(
        _request(non_price=NonPriceInputs(foreign_net_5s=Decimal("-1000")))
    )
    assert shrunk.budget == base.budget * Decimal("0.5")
    assert "flow_against" in shrunk.rationale_codes
    assert shrunk.buy_limit_price == base.buy_limit_price

    both = rules.build_plan(
        _request(
            non_price=NonPriceInputs(
                foreign_net_5s=Decimal("-1000"), disclosures_recent=2
            )
        )
    )
    assert both.budget == base.budget * Decimal("0.25")
    assert "disclosure_recent_unclassified" in both.rationale_codes


def test_flow_support_and_consensus_upside_are_recorded_only() -> None:
    base = rules.build_plan(_request())
    plan = rules.build_plan(
        _request(
            non_price=NonPriceInputs(
                foreign_net_5s=Decimal("5000"), consensus_upside_pct=Decimal("15")
            )
        )
    )
    assert plan.budget == base.budget
    assert "flow_supportive" in plan.rationale_codes
    assert "consensus_upside" in plan.rationale_codes


def test_daily_plan_bound_clamps_price_and_expiry() -> None:
    close = _bars()[-1].close
    earlier = CUTOFF + timedelta(days=1)
    bound = DailyPlanBound(
        version_seq=3,
        actionable=True,
        max_buy_price=rules.floor_tick("kr", close - Decimal("1")),
        min_sell_price=None,
        valid_until=earlier,
    )
    plan = rules.build_plan(_request(daily_plan=bound))
    assert plan.state == "active"
    assert plan.buy_max_price <= bound.max_buy_price
    assert plan.valid_until == earlier
    assert "daily_plan_bounds_applied" in plan.rationale_codes


def test_an_expiry_before_the_cutoff_is_a_watch_row() -> None:
    plan = rules.build_plan(_request(expires_at=CUTOFF - timedelta(minutes=1)))
    assert plan.reason_code == "expiry_passed"


def test_a_daily_plan_expiry_before_the_cutoff_is_a_watch_row() -> None:
    bound = DailyPlanBound(
        version_seq=5,
        actionable=True,
        max_buy_price=None,
        min_sell_price=None,
        valid_until=CUTOFF - timedelta(minutes=5),
    )
    plan = rules.build_plan(_request(daily_plan=bound))
    assert plan.reason_code == "expiry_passed"


def test_daily_plan_non_actionable_row_is_a_watch_row() -> None:
    bound = DailyPlanBound(
        version_seq=4,
        actionable=False,
        max_buy_price=None,
        min_sell_price=None,
        valid_until=None,
    )
    plan = rules.build_plan(_request(daily_plan=bound))
    assert plan.reason_code == "daily_plan_row_not_actionable"


def test_volatile_bars_are_refused_by_the_risk_bound() -> None:
    bars = []
    for index in range(40):
        close = Decimal("100") + Decimal(index % 2) * Decimal("40")
        bars.append(
            Bar(
                time=CUTOFF - timedelta(days=40 - index),
                open=close,
                high=close + Decimal("20"),
                low=close - Decimal("20"),
                close=close,
            )
        )
    plan = rules.build_plan(_request(bars=tuple(bars)))
    assert plan.state == "watch"
    assert plan.reason_code == "risk_too_wide"


def test_zone_collapses_when_the_atr_is_below_one_tick() -> None:
    bars = tuple(
        Bar(
            time=CUTOFF - timedelta(days=40 - index),
            open=Decimal("100.4"),
            high=Decimal("100.42"),
            low=Decimal("100.38"),
            close=Decimal("100.4"),
        )
        for index in range(40)
    )
    plan = rules.build_plan(_request(bars=bars))
    assert plan.reason_code == "zone_empty"


def test_crypto_sizing_quantizes_to_eight_places_and_checks_minimum() -> None:
    bars = tuple(
        Bar(
            time=CUTOFF - timedelta(days=40 - index),
            open=Decimal("1000"),
            high=Decimal("1010"),
            low=Decimal("990"),
            close=Decimal("1000") + Decimal(index),
        )
        for index in range(40)
    )
    plan = rules.build_plan(
        _request(market="upbit", symbol="KRW-BTC", bars=bars, budget=Decimal("100000"))
    )
    assert plan.state == "active"
    assert plan.quantity is not None
    assert plan.quantity == plan.quantity.quantize(Decimal("1e-8"))
    assert plan.notional is not None and plan.notional >= Decimal("5000")

    tiny = rules.build_plan(
        _request(market="upbit", symbol="KRW-BTC", bars=bars, budget=Decimal("100"))
    )
    assert tiny.reason_code == "budget_below_min_notional"


def test_binance_plans_are_mock_only() -> None:
    bars = tuple(
        Bar(
            time=CUTOFF - timedelta(days=40 - index),
            open=Decimal("100"),
            high=Decimal("101"),
            low=Decimal("99"),
            close=Decimal("100") + Decimal(index) / Decimal("10"),
        )
        for index in range(40)
    )
    plan = rules.build_plan(
        _request(market="binance", symbol="BTCUSDT", bars=bars, budget=Decimal("100"))
    )
    assert plan.state == "active"
    assert plan.mock_only is True
    assert plan.quote_currency == "USDT"
    assert "mock_venue" in plan.rationale_codes


def test_unlisted_candidate_is_marked_mock_only() -> None:
    plan = rules.build_plan(_request(mock_unlisted=True))
    assert plan.mock_only is True
    assert "mock_unlisted_candidate" in plan.rationale_codes


def test_naive_timestamps_are_refused() -> None:
    with pytest.raises(ValueError):
        rules.build_plan(_request(cutoff=datetime(2026, 11, 27)))


def test_unconverted_watchlist_budget_refuses_non_krw_markets() -> None:
    bars = tuple(
        Bar(
            time=CUTOFF - timedelta(days=40 - index),
            open=Decimal("100"),
            high=Decimal("101"),
            low=Decimal("99"),
            close=Decimal("100") + Decimal(index) / Decimal("10"),
        )
        for index in range(40)
    )
    bound = WatchlistBound(
        market="us_day",
        symbol="AAPL",
        budget_krw=Decimal("1500000"),
        allowed_side="both",
    )
    plan = rules.build_plan(
        _request(market="us_day", symbol="AAPL", bars=bars, watchlist=bound)
    )
    assert plan.reason_code == "fx_unavailable"

    converted = rules.build_plan(
        _request(
            market="us_day",
            symbol="AAPL",
            bars=bars,
            watchlist=bound,
            budget=Decimal("1000"),
        )
    )
    assert converted.state == "active"
    assert converted.quote_currency == "USD"
    assert converted.budget == Decimal("1000")


def test_unknown_market_is_refused() -> None:
    with pytest.raises(ValueError):
        rules.build_plan(_request(market="forex"))


def test_atr_uses_true_range_including_gaps() -> None:
    bars = (
        Bar(CUTOFF, Decimal("10"), Decimal("11"), Decimal("9"), Decimal("10")),
        Bar(CUTOFF, Decimal("20"), Decimal("21"), Decimal("19"), Decimal("20")),
    )
    ranges = rules.true_ranges(bars)
    assert ranges[0] == Decimal("2")
    # gap from 10 to 19/21 widens the second range beyond high - low.
    assert ranges[1] == Decimal("11")


def test_us_plans_need_a_live_strategy_and_us_day_does_not() -> None:
    bars = tuple(
        Bar(
            time=CUTOFF - timedelta(days=40 - index),
            open=Decimal("100"),
            high=Decimal("101"),
            low=Decimal("99"),
            close=Decimal("100") + Decimal(index) / Decimal("10"),
            volume=Decimal("100"),
        )
        for index in range(40)
    )
    bound = WatchlistBound(
        market="us",
        symbol="AAPL",
        budget_krw=Decimal("1500000"),
        allowed_side="both",
    )

    def plan(**overrides):
        request = {
            "market": "us",
            "symbol": "AAPL",
            "bars": bars,
            "cutoff": CUTOFF,
            "observed_at": CUTOFF,
            "expires_at": CUTOFF + timedelta(days=5),
            "watchlist": bound,
            "budget": Decimal("1000"),
        }
        request.update(overrides)
        return rules.build_plan(_request(**request))

    listed = plan()
    assert listed.state == "active" and listed.mock_only is True
    assert "mock_venue" in listed.rationale_codes
    live = plan(strategy_live=True)
    assert live.mock_only is False
    assert "mock_venue" not in live.rationale_codes
    # ``us_day`` keeps its own rule: live for a listed symbol, registry or not.
    assert plan(market="us_day").mock_only is False
    # An unlisted symbol is mock whatever the registry says.
    assert plan(strategy_live=True, mock_unlisted=True).mock_only is True
