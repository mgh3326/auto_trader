"""Daily-capital portfolio metrics for the 2x2 exploration (hk 7262)."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from research.orb_rvol import metrics


def _frame(rows: list[dict]) -> pd.DataFrame:
    base = {
        "symbol": "X",
        "session": "2024-01-02",
        "n": 1,
        "status": "no_trade",
        "reason": "",
        "gross_bp": np.nan,
        "gross_bp_early": np.nan,
        "first5_ok": True,
        "first5_vol": 100.0,
    }
    out = []
    for r in rows:
        out.append({**base, **r})
    return pd.DataFrame(out)


def test_basket_daily_common_complete() -> None:
    # Two symbols; day2 has BBB incomplete -> only day1 scored.
    df = _frame(
        [
            {
                "symbol": "AAA",
                "session": "2024-01-02",
                "status": "trade",
                "gross_bp": 100.0,
            },
            {"symbol": "BBB", "session": "2024-01-02", "status": "no_trade"},
            {
                "symbol": "AAA",
                "session": "2024-01-03",
                "status": "trade",
                "gross_bp": 50.0,
            },
            {"symbol": "BBB", "session": "2024-01-03", "status": "incomplete"},
        ]
    )
    daily, scored = metrics.basket_daily(df, ["AAA", "BBB"], 10.0)
    assert list(scored) == ["2024-01-02"]
    # equal weight 0.5: AAA trade net 90, BBB no_trade 0 -> 45 bp/day
    assert daily.loc["2024-01-02"] == pytest.approx(45.0)


def test_basket_daily_gated() -> None:
    df = _frame(
        [
            {
                "symbol": "AAA",
                "session": "2024-01-02",
                "status": "trade",
                "gross_bp": 100.0,
            },
            {
                "symbol": "AAA",
                "session": "2024-01-03",
                "status": "trade",
                "gross_bp": 100.0,
            },
        ]
    )
    # Gate allows only 2024-01-03.
    daily, scored = metrics.basket_daily(
        df, ["AAA"], 10.0, gate_sessions={"AAA": {"2024-01-03"}}
    )
    assert list(scored) == ["2024-01-02", "2024-01-03"]
    assert daily.loc["2024-01-02"] == pytest.approx(0.0)  # gated out -> cash
    assert daily.loc["2024-01-03"] == pytest.approx(90.0)


def test_rule_b_daily_strict_vs_relaxed() -> None:
    rows = [
        # day1: two names, one incomplete
        {
            "symbol": "AAA",
            "session": "2024-01-02",
            "status": "trade",
            "gross_bp": 100.0,
        },
        {"symbol": "BBB", "session": "2024-01-02", "status": "incomplete"},
        # day2: all complete
        {"symbol": "AAA", "session": "2024-01-03", "status": "trade", "gross_bp": 60.0},
        {"symbol": "BBB", "session": "2024-01-03", "status": "no_trade"},
    ]
    df = _frame(rows)
    strict_daily, strict_diag = metrics.rule_b_daily(df, 10.0, strict=True)
    assert list(strict_daily.index) == ["2024-01-03"]
    assert strict_daily.loc["2024-01-03"] == pytest.approx((50.0 + 0.0) / 2)

    relaxed_daily, relaxed_diag = metrics.rule_b_daily(df, 10.0, strict=False)
    assert list(relaxed_daily.index) == ["2024-01-02", "2024-01-03"]
    # day1: only AAA evaluated -> (100-10)/1 = 90
    assert relaxed_daily.loc["2024-01-02"] == pytest.approx(90.0)
    assert relaxed_daily.loc["2024-01-03"] == pytest.approx(25.0)


def test_apply_early_exit() -> None:
    df = _frame(
        [
            {
                "symbol": "AAA",
                "session": "2024-01-02",
                "status": "trade",
                "gross_bp": 100.0,
                "gross_bp_early": 40.0,
            },
            {
                "symbol": "AAA",
                "session": "2024-01-03",
                "status": "trade",
                "gross_bp": 100.0,
                # gross_bp_early NaN -> late entry -> no_trade under variant
            },
            {
                "symbol": "AAA",
                "session": "2024-01-04",
                "status": "incomplete",
            },
        ]
    )
    early = metrics.apply_early_exit(df)
    st = early.set_index("session")["status"]
    gr = early.set_index("session")["gross_bp"]
    assert st.loc["2024-01-02"] == "trade" and gr.loc["2024-01-02"] == pytest.approx(
        40.0
    )
    assert st.loc["2024-01-03"] == "no_trade"
    assert st.loc["2024-01-04"] == "incomplete"


def test_summarize_per_year_and_hit_rate() -> None:
    daily = pd.Series({"2024-01-02": 10.0, "2024-01-03": -25.0, "2025-01-02": 20.0})
    trades = pd.DataFrame({"gross_bp": [100.0, 4.0, 30.0]})
    s = metrics.summarize(daily, trades, cost_bp=10.0, label="t")
    assert s["n_days"] == 3
    assert s["n_trades"] == 3
    # nets: 90, -6, 20 -> 2 wins
    assert s["hit_rate"] == pytest.approx(2 / 3)
    assert s["per_year_mean_bp"]["2024"] == pytest.approx(-7.5)
    assert s["per_year_mean_bp"]["2025"] == pytest.approx(20.0)
    assert s["worst_year"] == "2024"
    assert s["positive_years"] == 1 and s["n_years"] == 2
