"""hk 9124 — a buy plan's quantity is capped at 1% of the median traded value."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from app.services.level_plans import held, producer, rules, vocabulary
from app.services.level_plans.rules import Bar, PlanRequest
from tests.services.level_plans import test_held as held_fixtures
from tests.services.level_plans.test_rules import CUTOFF, EXPIRY, _bars

pytestmark = pytest.mark.unit

D = Decimal


def _request(bars: tuple[Bar, ...], **overrides) -> PlanRequest:
    base = {
        "market": "kr",
        "symbol": "005930",
        "bars": bars,
        "cutoff": CUTOFF,
        "observed_at": CUTOFF,
        "expires_at": EXPIRY,
    }
    base.update(overrides)
    return PlanRequest(**base)  # type: ignore[arg-type]


def _liquid(bars: tuple[Bar, ...]) -> tuple[Bar, ...]:
    return tuple(replace(bar, volume=D("1000000000"), value=None) for bar in bars)


def _with_values(bars: tuple[Bar, ...], value: Decimal) -> tuple[Bar, ...]:
    return tuple(replace(bar, value=value) for bar in bars)


def _limit(bars: tuple[Bar, ...], **overrides) -> Decimal:
    """The buy limit the plan computes for ``bars`` (it does not depend on volume)."""
    plan = rules.build_plan(_request(_liquid(bars), **overrides))
    assert plan.buy_limit_price is not None
    return plan.buy_limit_price


# ---- 1. the cap, its basis and whether it bound ------------------------------


def test_the_stored_value_caps_the_quantity_and_the_row_says_so() -> None:
    bars = _bars()
    limit = _limit(bars)
    # 1% of 750 x limit is 7.5 limits' worth: seven shares.
    plan = rules.build_plan(_request(_with_values(bars, limit * 750)))

    assert plan.state == "active"
    assert plan.quantity == D(7)
    assert plan.notional == limit * 7
    assert "liquidity_capped" in plan.rationale_codes
    assert "liquidity_unknown" not in plan.rationale_codes
    record = plan.liquidity.as_record()
    assert record["state"] == "known" and record["bound"] is True
    assert record["basis"] == "stored_value"
    assert record["window_bars"] == 20 and record["fraction"] == "0.01"
    assert D(record["median_traded_value"]) == limit * 750
    assert D(record["cap_value"]) == limit * D("7.5")
    assert record["cap_quantity"] == "7"
    assert D(record["budget_quantity"]) > 7


def test_close_times_volume_is_the_basis_when_no_value_is_stored() -> None:
    bars = _liquid(_bars())
    plan = rules.build_plan(_request(tuple(replace(b, volume=D(10)) for b in bars)))
    record = plan.liquidity.as_record()
    assert record["basis"] == "close_x_volume"
    last20 = sorted(b.close * 10 for b in bars[-20:])
    assert D(record["median_traded_value"]) == (last20[9] + last20[10]) / 2


def test_a_mix_of_stored_and_derived_values_is_reported_as_mixed() -> None:
    bars = list(_liquid(_bars()))
    limit = _limit(tuple(bars))
    bars[-1] = replace(bars[-1], value=limit * 10**9)
    record = rules.build_plan(_request(tuple(bars))).liquidity.as_record()
    assert record["basis"] == "mixed"


def test_the_cap_uses_only_the_last_20_completed_bars() -> None:
    bars = list(_bars())
    limit = _limit(tuple(bars))
    # Old bars are dead thin; the last 20 are liquid, so nothing binds.
    thin = [replace(b, volume=D(1), value=D(1)) for b in bars[:-20]]
    liquid = [replace(b, value=limit * 10**8) for b in bars[-20:]]
    plan = rules.build_plan(_request(tuple(thin + liquid)))
    assert plan.state == "active"
    assert plan.liquidity.as_record()["bound"] is False


def test_a_cap_above_the_budget_quantity_does_not_bind() -> None:
    bars = _bars()
    baseline = rules.build_plan(_request(_liquid(bars)))
    plan = rules.build_plan(_request(_with_values(bars, D(10) ** 15)))
    assert plan.quantity == baseline.quantity
    assert "liquidity_capped" not in plan.rationale_codes
    record = plan.liquidity.as_record()
    assert record["state"] == "known" and record["bound"] is False


def test_the_cap_is_recorded_in_the_plan_inputs_that_feed_the_hash() -> None:
    bars = _bars()
    limit = _limit(bars)
    capped = rules.build_plan(_request(_with_values(bars, limit * 750)))
    free = rules.build_plan(_request(_with_values(bars, D(10) ** 15)))

    def record(plan):
        return producer._input_record(  # noqa: SLF001
            plan=plan,
            market="kr",
            bars=bars,
            bound=None,
            daily_bound=None,
            non_price=rules.NonPriceInputs(),
            fx=None,
            cutoff=CUTOFF,
        )

    assert record(capped)["liquidity"]["bound"] is True
    assert record(free)["liquidity"]["bound"] is False
    assert producer.input_sha256(record(capped)) != producer.input_sha256(record(free))


# ---- 2. unknown is not zero --------------------------------------------------


def test_fewer_than_20_bars_cannot_be_capped() -> None:
    cap = rules.liquidity_cap("kr", _bars(count=19), D(100), D(500), None)
    assert (cap.state, cap.reason, cap.bound) == ("unknown", "insufficient_bars", False)
    assert cap.cap_quantity is None


def test_a_bar_without_a_value_or_volume_leaves_the_row_uncapped() -> None:
    bars = list(_liquid(_bars()))
    baseline = rules.build_plan(_request(tuple(bars)))
    bars[-3] = replace(bars[-3], volume=None, value=None)
    plan = rules.build_plan(_request(tuple(bars)))

    assert plan.state == "active"
    assert plan.quantity == baseline.quantity
    assert "liquidity_unknown" in plan.rationale_codes
    assert "liquidity_capped" not in plan.rationale_codes
    record = plan.liquidity.as_record()
    assert (record["state"], record["reason"]) == ("unknown", "missing_value")
    assert record["bound"] is False and record["cap_quantity"] is None


@pytest.mark.parametrize("bad", [D("-1"), D("NaN"), D("Infinity")])
def test_a_negative_or_non_finite_value_is_missing_not_zero(bad: Decimal) -> None:
    bars = list(_liquid(_bars()))
    bars[-1] = replace(bars[-1], value=bad)
    plan = rules.build_plan(_request(tuple(bars)))
    assert plan.state == "active"
    assert "liquidity_unknown" in plan.rationale_codes


def test_a_stored_zero_is_a_real_zero_and_makes_the_symbol_illiquid() -> None:
    bars = _with_values(_bars(), D(0))
    plan = rules.build_plan(_request(bars))
    assert plan.state == "watch" and plan.reason_code == "illiquid"


# ---- 3. below the venue minimum ----------------------------------------------


def test_a_cap_below_one_share_is_a_watch_row_with_the_illiquid_reason() -> None:
    bars = _bars()
    limit = _limit(bars)
    plan = rules.build_plan(_request(_with_values(bars, limit * 50)))  # cap 0.5 share

    assert plan.state == "watch" and plan.reason_code == "illiquid"
    assert plan.reason_code in vocabulary.WATCH_REASONS
    assert plan.quantity is None and plan.buy_limit_price is None
    assert "liquidity_capped" in plan.rationale_codes
    assert plan.liquidity.as_record()["cap_quantity"] == "0"


def test_a_us_row_needs_one_whole_share_too() -> None:
    bars = _bars()
    limit = _limit(bars, market="us", symbol="AAPL")
    plan = rules.build_plan(
        _request(_with_values(bars, limit * 50), market="us", symbol="AAPL")
    )
    assert plan.reason_code == "illiquid"


def test_upbit_is_capped_to_the_crypto_step_and_must_clear_5000_krw() -> None:
    bars = _bars(start="50000", step="100", half_span="400")
    limit = _limit(bars, market="upbit", symbol="KRW-BTC")
    # cap = 0.123456789 coins (floored to eight places), well above 5,000 KRW.
    value = limit * D("12.3456789")
    plan = rules.build_plan(
        _request(
            _with_values(bars, value),
            market="upbit",
            symbol="KRW-BTC",
            budget=D(10) ** 9,
        )
    )
    assert plan.state == "active"
    assert plan.quantity == D("0.12345678")
    assert "liquidity_capped" in plan.rationale_codes

    thin = rules.build_plan(
        _request(
            _with_values(bars, limit * D("0.5")),  # cap = 0.005 limits ~ < 5,000 KRW
            market="upbit",
            symbol="KRW-BTC",
            budget=D(10) ** 9,
        )
    )
    assert thin.state == "watch" and thin.reason_code == "illiquid"


# ---- 4. the closed vocabulary ------------------------------------------------


def test_the_new_codes_are_in_the_closed_vocabulary() -> None:
    for code in ("liquidity_capped", "liquidity_unknown", "illiquid"):
        assert code in vocabulary.RATIONALE_CODES
    assert "illiquid" in vocabulary.WATCH_REASONS
    assert "liquidity_capped" not in vocabulary.WATCH_REASONS
    assert "liquidity_unknown" not in vocabulary.WATCH_REASONS


# ---- 5. what stays as it was -------------------------------------------------


def test_a_mock_only_binance_row_is_not_capped() -> None:
    bars = tuple(replace(b, volume=D(1)) for b in _bars())
    plan = rules.build_plan(
        _request(bars, market="binance", symbol="BTCUSDT", budget=D(100))
    )
    assert plan.liquidity is None
    assert "liquidity_capped" not in plan.rationale_codes
    assert "liquidity_unknown" not in plan.rationale_codes
    assert plan.state == "active"


def test_a_reduce_row_is_not_capped() -> None:
    thin = tuple(replace(b, volume=D(1)) for b in held_fixtures._peak_bars())
    result = held.plan_held(held_fixtures._request(thin), held_fixtures._held())
    assert result.plan.state == "active"
    assert result.plan.v2.side == "reduce"
    assert result.plan.liquidity is None


def test_a_row_refused_before_sizing_carries_no_liquidity() -> None:
    plan = rules.build_plan(_request(_bars(count=10)))
    assert plan.reason_code == "insufficient_history" and plan.liquidity is None
