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


def test_max_drawdown_counts_first_day_loss() -> None:
    # First-day -10 bp then flat: drawdown must be 10, not 0 (peak starts at 0).
    daily = pd.Series({"2024-01-02": -10.0, "2024-01-03": 0.0})
    s = metrics.summarize(daily, pd.DataFrame({"gross_bp": []}), 0.0, "t")
    assert s["max_drawdown_bp"] == pytest.approx(10.0)
    # And a drawdown from a positive peak still measures peak-to-trough:
    # cum = [0, 10, 4, 4] -> peak 10, trough 4 -> dd 6.
    daily2 = pd.Series({"2024-01-02": 10.0, "2024-01-03": -6.0, "2024-01-04": 0.0})
    s2 = metrics.summarize(daily2, pd.DataFrame({"gross_bp": []}), 0.0, "t")
    assert s2["max_drawdown_bp"] == pytest.approx(6.0)


def test_summarize_jsonable_nulls() -> None:
    import json

    # All-losing daily series -> total <= 0 -> max_year_share undefined.
    daily = pd.Series({"2024-01-02": -5.0, "2024-01-03": -5.0})
    s = metrics.summarize(daily, pd.DataFrame({"gross_bp": []}), 0.0, "t")
    assert s["max_year_share"] is None
    assert s["paper_trial_gate"] is False
    # Strict JSON round-trip must not raise.
    json.dumps(s, allow_nan=False)


def test_jsonable_converts_nonfinite() -> None:
    out = metrics.jsonable(
        {"a": float("nan"), "b": float("inf"), "c": {"d": np.float64(1.5)}}
    )
    assert out == {"a": None, "b": None, "c": {"d": 1.5}}


def test_paired_delta_common_sessions() -> None:
    a = pd.Series({"2024-01-02": 1.0, "2024-01-03": 2.0, "2024-01-04": 3.0})
    b = pd.Series({"2024-01-02": 2.0, "2024-01-03": 1.0})  # missing 01-04
    d = metrics.paired_delta(a, b)
    assert d["n_common"] == 2
    # diffs on common days: +1, -1 -> mean 0
    assert d["mean_diff_bp_day"] == pytest.approx(0.0)
    empty = metrics.paired_delta(a, pd.Series(dtype=float))
    assert empty["n_common"] == 0 and empty["mean_diff_bp_day"] is None


def test_run_per_symbol_emits_gated_labels() -> None:
    from research.orb_rvol import run as run_mod

    df = _frame(
        [
            {
                "symbol": "AAA",
                "session": "2024-01-02",
                "status": "trade",
                "gross_bp": 100.0,
                "first5_vol": 200.0,
            },
            {
                "symbol": "AAA",
                "session": "2024-01-03",
                "status": "trade",
                "gross_bp": 100.0,
                "first5_vol": 50.0,
            },
        ]
    )
    gates = {
        1.0: {"AAA": {"2024-01-02"}},  # only day1 passes rvol>=1.0
        1.5: {"AAA": set()},  # nothing passes rvol>=1.5
    }
    out = run_mod.run_per_symbol(df, ["AAA"], gates, tag="t")
    labels = {s["label"] for s in out}
    assert "t:sym:AAA:n1:off" in labels
    assert "t:sym:AAA:n1:rvol>=1.0" in labels
    assert "t:sym:AAA:n1:rvol>=1.5" in labels
    gated = next(
        s for s in out if s["label"] == "t:sym:AAA:n1:rvol>=1.0" and s["cost_bp"] == 0
    )
    # Only the gated-in trade counts; gated-out day contributes 0 bp cash.
    assert gated["n_trades"] == 1
    gated15 = next(
        s for s in out if s["label"] == "t:sym:AAA:n1:rvol>=1.5" and s["cost_bp"] == 0
    )
    assert gated15["n_trades"] == 0
    ungated = next(
        s for s in out if s["label"] == "t:sym:AAA:n1:off" and s["cost_bp"] == 0
    )
    assert ungated["n_trades"] == 2
