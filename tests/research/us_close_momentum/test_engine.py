from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal

from research.orb_replay.rules import ET, Bar
from research.us_close_momentum.engine import (
    COSTS_BP,
    evaluate_session,
    evaluate_symbol,
    summarize,
)


def _bars(
    session_date: date,
    *,
    decision_open: Decimal = Decimal("100"),
    exit_close: Decimal = Decimal("100"),
    omit_minute: int | None = None,
) -> list[Bar]:
    rows: list[Bar] = []
    start = datetime(
        session_date.year, session_date.month, session_date.day, 15, 0, tzinfo=ET
    )
    for offset in range(60):
        moment = start + timedelta(minutes=offset)
        minute = moment.hour * 60 + moment.minute
        if minute == omit_minute:
            continue
        opened = decision_open if minute == 15 * 60 + 30 else Decimal("100")
        closed = exit_close if minute == 15 * 60 + 59 else opened
        high = max(opened, closed) + Decimal("0.10")
        low = min(opened, closed) - Decimal("0.10")
        rows.append(Bar(moment, opened, high, low, closed))
    return rows


def test_positive_momentum_scores_directional_close_return_and_costs() -> None:
    scored = evaluate_session(
        "SPY",
        date(2024, 2, 2),
        _bars(
            date(2024, 2, 2),
            decision_open=Decimal("102"),
            exit_close=Decimal("103.02"),
        ),
        prior_close=Decimal("100"),
    )

    assert scored.status == "scored"
    assert scored.feature_return == Decimal("0.02")
    assert scored.label_return == Decimal("0.01")
    assert scored.large_move is True
    assert scored.directional_gross_bp == Decimal("100.00")
    assert [item.cost_bp for item in scored.costs] == list(COSTS_BP)
    assert [item.net_bp for item in scored.costs] == [
        Decimal("100.00"),
        Decimal("98.00"),
        Decimal("95.00"),
    ]


def test_negative_momentum_uses_short_direction_without_float_conversion() -> None:
    scored = evaluate_session(
        "QQQ",
        date(2024, 2, 2),
        _bars(
            date(2024, 2, 2),
            decision_open=Decimal("99"),
            exit_close=Decimal("98.01"),
        ),
        prior_close=Decimal("100"),
    )

    assert scored.directional_gross_bp == Decimal("100.00")
    assert scored.feature_return == Decimal("-0.01")


def test_missing_bar_and_previous_close_remain_unknown() -> None:
    session_date = date(2024, 2, 2)
    missing_bar = evaluate_session(
        "SPY",
        session_date,
        _bars(session_date, omit_minute=15 * 60 + 45),
        prior_close=Decimal("100"),
    )
    missing_prior = evaluate_session(
        "SPY", session_date, _bars(session_date), prior_close=None
    )

    assert (missing_bar.status, missing_bar.reason) == ("incomplete", "missing_bars")
    assert (missing_prior.status, missing_prior.reason) == (
        "incomplete",
        "missing_prior_close",
    )
    assert missing_bar.label_return is None
    assert missing_prior.feature_return is None


def test_zero_momentum_is_counted_as_non_entry_not_as_missing() -> None:
    session_date = date(2024, 2, 2)
    scored = evaluate_session(
        "SPY", session_date, _bars(session_date), prior_close=Decimal("100")
    )

    assert scored.status == "non_entry"
    assert scored.reason == "zero_momentum"
    assert scored.label_return == 0
    assert [item.net_bp for item in scored.costs] == [Decimal(0)] * len(COSTS_BP)
    summary = summarize([scored])
    assert summary["non_entry_days"] == 1
    assert summary["incomplete_sessions"] == 0


def test_symbol_evaluation_uses_previous_regular_session_close() -> None:
    prior_day = date(2024, 2, 1)
    current_day = date(2024, 2, 2)
    previous_bars = _bars(
        prior_day,
        exit_close=Decimal("101"),
    )
    current_bars = _bars(
        current_day,
        decision_open=Decimal("102"),
        exit_close=Decimal("103"),
    )

    outcomes = evaluate_symbol(
        "SPY",
        [prior_day, current_day],
        {prior_day: previous_bars, current_day: current_bars},
    )

    assert outcomes[0].reason == "missing_prior_close"
    assert outcomes[1].status == "scored"
    assert outcomes[1].prior_close == Decimal("101")
    assert outcomes[1].feature_return == Decimal(102) / Decimal(101) - 1
