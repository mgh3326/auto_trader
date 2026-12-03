"""Pure KR 200-session rule and outcome tests (hk 8231). Synthetic bars only."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from app.services.kr_swing import rules
from app.services.kr_swing.rules import Bar

START = date(2026, 1, 2)


def _bar(
    index: int,
    close: str,
    *,
    high: str | None = None,
    low: str | None = None,
    open_: str | None = None,
    value: str = "5000000000",
) -> Bar:
    c = Decimal(close)
    return Bar(
        session=START + timedelta(days=index),
        open=Decimal(open_) if open_ is not None else c,
        high=Decimal(high) if high is not None else c,
        low=Decimal(low) if low is not None else c,
        close=c,
        value=Decimal(value),
    )


def _rising(count: int, *, value: str = "5000000000") -> list[Bar]:
    """Strictly rising closes, so SMA20 > SMA60 > SMA120 holds."""
    return [_bar(i, str(100 + i), value=value) for i in range(count)]


def test_pre_registered_constants_are_locked() -> None:
    assert rules.RULE_VERSION == "kr-swing-200d-v1"
    assert rules.BREAKOUT_LOOKBACK == 200
    assert (rules.SMA_SHORT, rules.SMA_MID, rules.SMA_LONG) == (20, 60, 120)
    assert rules.VALUE_FLOOR_KRW == Decimal("3000000000")
    assert rules.GAP_CAP == Decimal("0.03")
    assert rules.TARGET_RETURN == Decimal("0.10")
    assert rules.STOP_RETURN == Decimal("-0.07")
    assert rules.ROUND_TRIP_COST == Decimal("0.0025")
    assert rules.HORIZONS == (1, 5, 20)
    assert rules.DISPLAY_ONLY_SYMBOLS == frozenset({"267260", "034020"})


def test_short_history_is_not_evaluated() -> None:
    assert rules.evaluate(_rising(120)) is None


def test_rising_series_with_breakout_is_group_a() -> None:
    bars = _rising(201)
    evaluation = rules.evaluate(bars)
    assert evaluation is not None
    assert evaluation.breakout is True
    assert evaluation.aligned is True
    assert evaluation.value_ok is True
    assert evaluation.group_a is True
    assert evaluation.group_b is True


def test_close_equal_to_prior_high_is_not_a_breakout() -> None:
    bars = _rising(200)
    last_close = bars[-1].high
    bars.append(_bar(200, str(last_close)))
    evaluation = rules.evaluate(bars)
    assert evaluation is not None
    assert evaluation.breakout is False
    assert evaluation.group_a is False


def test_low_median_value_blocks_group_a_but_not_group_b() -> None:
    bars = _rising(200, value="1000000") + [_bar(200, "400", value="1000000")]
    evaluation = rules.evaluate(bars)
    assert evaluation is not None
    assert evaluation.breakout is True
    assert evaluation.value_ok is False
    assert evaluation.group_a is False
    assert evaluation.group_b is True


def test_falling_averages_block_alignment() -> None:
    # Long decline, then a single bar that breaks the 200-session high.
    declining = [_bar(i, str(500 - i)) for i in range(200)]
    breakout = _bar(200, "520")
    evaluation = rules.evaluate(declining + [breakout])
    assert evaluation is not None
    assert evaluation.breakout is True
    assert evaluation.aligned is False
    assert evaluation.group_a is False


def test_conditions_record_decimal_strings() -> None:
    evaluation = rules.evaluate(_rising(201))
    assert evaluation is not None
    conditions = evaluation.conditions()
    assert conditions["breakout"] is True
    assert isinstance(conditions["close"], str)
    assert isinstance(conditions["median_value_krw"], str)


def test_select_control_is_deterministic_and_excludes_group_a() -> None:
    candidates = {
        "000001": (Decimal("0.30"), Decimal("9e9")),
        "000002": (Decimal("0.20"), Decimal("8e9")),
        "000003": (Decimal("0.10"), Decimal("1e9")),
        "000004": (Decimal("0.05"), Decimal("7e9")),
    }
    picked = rules.select_control(candidates, count=2, exclude=frozenset({"000001"}))
    assert "000001" not in picked
    assert len(picked) == 2
    again = rules.select_control(candidates, count=2, exclude=frozenset({"000001"}))
    assert picked == again


def test_select_control_zero_count_returns_empty() -> None:
    assert rules.select_control({"000001": (Decimal(1), Decimal(1))}, count=0) == []


def test_label_waits_for_the_horizon_to_settle() -> None:
    forward = [_bar(300 + i, "101") for i in range(3)]
    rows = rules.label(Decimal("100"), forward)
    horizons = {(row.kind, row.horizon) for row in rows}
    assert ("horizon", 1) in horizons
    assert ("horizon", 5) not in horizons
    assert ("first_touch", 20) not in horizons


def test_next_open_entry_and_net_return_after_cost() -> None:
    forward = [_bar(300, "101", open_="101", high="102", low="100")]
    (row,) = [r for r in rules.label(Decimal("100"), forward) if r.horizon == 1]
    assert row.fill_status == "filled"
    assert row.entry_price == Decimal("101")
    expected = Decimal("101") / Decimal("101") - Decimal(1) - Decimal("0.0025")
    assert row.net_return == expected


def test_open_gap_above_cap_is_unfilled_with_no_return() -> None:
    forward = [_bar(300, "120", open_="104", high="105", low="103")]
    (row,) = [r for r in rules.label(Decimal("100"), forward) if r.horizon == 1]
    assert row.fill_status == "unfilled_gap"
    assert row.entry_price is None
    assert row.net_return is None


def test_first_touch_target_stop_and_same_bar_unresolved() -> None:
    entry_bar = _bar(300, "100", open_="100", high="100", low="100")
    # Entry day plus 18 quiet sessions fill the 20-session window; the touch
    # bar is the 20th session, so it is inside the window.
    up = [_bar(301 + i, "100") for i in range(18)]
    target_hit = _bar(319, "100", high="111", low="99")
    touch_rows = rules.label(Decimal("100"), [entry_bar, *up, target_hit])
    (first,) = [r for r in touch_rows if r.kind == "first_touch"]
    assert first.touch_result == "target"

    both = _bar(319, "100", high="111", low="92")
    both_rows = rules.label(Decimal("100"), [entry_bar, *up, both])
    (unresolved,) = [r for r in both_rows if r.kind == "first_touch"]
    assert unresolved.touch_result == "unresolved"

    stop_hit = _bar(319, "100", high="101", low="92")
    stop_rows = rules.label(Decimal("100"), [entry_bar, *up, stop_hit])
    (stopped,) = [r for r in stop_rows if r.kind == "first_touch"]
    assert stopped.touch_result == "stop"


def test_first_touch_none_in_window_when_nothing_touches() -> None:
    flat = [_bar(300 + i, "100") for i in range(20)]
    (first,) = [r for r in rules.label(Decimal("100"), flat) if r.kind == "first_touch"]
    assert first.touch_result == "none_in_window"


def test_non_positive_open_is_pending_not_a_return() -> None:
    assert rules.decide_entry(Decimal("100"), _bar(300, "100", open_="0")) is None


def test_stored_entry_is_not_changed_by_a_later_revision_of_the_entry_bar() -> None:
    """A revised open across the +3% cap cannot alter the decision stored once."""
    stored = ("filled", Decimal("101"))
    forward = [
        _bar(300, "101", open_="104", high="105", low="100"),
        _bar(301, "102"),
    ]
    (row,) = [
        r
        for r in rules.label(Decimal("100"), forward, decision=stored)
        if r.horizon == 1
    ]
    assert row.fill_status == "filled"
    assert row.entry_price == Decimal("101")
