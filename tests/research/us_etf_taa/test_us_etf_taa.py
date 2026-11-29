"""Synthetic-fixture tests for hk 7339. No network, no real prices.

Every fixture is built in code with values chosen so the expected weights
follow from the rule text alone.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from research.us_etf_taa.data import REPO_ROOT, resolve_data_dir, spec_sha256
from research.us_etf_taa.engine import (
    Run,
    build_calendar,
    decision_schedule,
    rule_rebalances,
    simulate,
    summarize,
)
from research.us_etf_taa.rules import (
    ALL_TICKERS,
    BAA_CANARY,
    BAA_DEFENSE,
    DAA_CANARY,
    DAA_RISK,
    HAA_ATTACK,
    AssetView,
    baa_g12,
    daa,
    haa_balanced,
    haa_simple,
)


def view(signal: float, me_back: float = 100.0) -> AssetView:
    """Signal price with every prior month-end at ``me_back``."""
    return AssetView(signal=signal, month_end_back=dict.fromkeys(range(1, 13), me_back))


def flat(tickers: list[str], price: float = 100.0) -> dict[str, AssetView]:
    return {t: view(price) for t in dict.fromkeys(tickers)}


def test_haa_balanced_defense_when_canary_not_positive() -> None:
    views = flat(["TIP", *HAA_ATTACK, "BIL", "IEF"])
    views["TIP"] = view(90.0)  # TIP mean momentum < 0
    views["BIL"] = view(101.0)
    views["IEF"] = view(99.0)
    assert haa_balanced(views) == {"BIL": 1.0}


def test_haa_balanced_top4_and_zero_score_moves_to_defense() -> None:
    views = flat(["TIP", *HAA_ATTACK, "BIL", "IEF"])
    views["TIP"] = view(110.0)
    views["SPY"] = view(120.0)
    views["IWM"] = view(118.0)
    views["VEA"] = view(116.0)
    views["VWO"] = view(114.0)
    views["VNQ"] = view(80.0)
    views["DBC"] = view(80.0)
    views["IEF"] = view(100.0)
    views["BIL"] = view(100.5)  # defense = BIL (higher mean momentum than IEF)
    assert haa_balanced(views) == pytest.approx(
        {"SPY": 0.25, "IWM": 0.25, "VEA": 0.25, "VWO": 0.25}
    )

    # VWO drops to zero mean momentum: it is still top 4 (listing order beats
    # the other zero scores), so its 25% moves to the defense asset BIL.
    views["VWO"] = view(100.0)
    weights = haa_balanced(views)
    assert weights == pytest.approx(
        {"SPY": 0.25, "IWM": 0.25, "VEA": 0.25, "BIL": 0.25}
    )
    assert sum(weights.values()) == pytest.approx(1.0)


def test_haa_simple_requires_tip_and_spy_positive() -> None:
    views = flat(["TIP", "SPY", "BIL", "IEF"])
    views["TIP"] = view(101.0)
    views["SPY"] = view(101.0)
    assert haa_simple(views) == {"SPY": 1.0}
    views["SPY"] = view(99.0)
    views["BIL"] = view(100.2)
    views["IEF"] = view(100.5)
    assert haa_simple(views) == {"IEF": 1.0}


def test_baa_canary_triggers_defense_and_bil_swap() -> None:
    views = flat(["SPY", "VWO", "VEA", "BND", *BAA_DEFENSE, "BIL"])
    views["VEA"] = view(90.0)  # 13612W <= 0 -> defense mode
    views["TIP"] = view(130.0)  # ratio above 1
    views["GLD"] = view(120.0)  # ratio above 1
    for ticker in ("DBC", "IEF", "TLT", "LQD", "HYG"):
        views[ticker] = view(95.0)  # ratio below 1: DBC ranks third
    assert baa_g12(views) == pytest.approx({"TIP": 1 / 3, "GLD": 1 / 3, "BIL": 1 / 3})


def test_baa_attack_top6_equal_weight() -> None:
    attack = [
        "SPY",
        "QQQ",
        "IWM",
        "VGK",
        "EWJ",
        "VWO",
        "VNQ",
        "DBC",
        "GLD",
        "TLT",
        "HYG",
        "LQD",
    ]
    views = flat([*BAA_CANARY, *attack, *BAA_DEFENSE, "BIL"])
    for canary in BAA_CANARY:
        views[canary] = view(110.0)  # positive 13612W: attack mode
    weights = baa_g12(views)
    assert len(weights) == 6
    assert all(w == pytest.approx(1 / 6) for w in weights.values())


def test_daa_defense_share_follows_canary_count() -> None:
    tickers = [*DAA_CANARY, *DAA_RISK, "SHY", "IEF", "LQD"]
    views = flat(tickers)
    views["VWO"] = view(110.0)
    views["BND"] = view(110.0)
    weights = daa(views)  # no negative canary: 0% defense
    assert sum(weights.values()) == pytest.approx(1.0)
    assert "SHY" not in weights and "IEF" not in weights

    views["VWO"] = view(90.0)  # one negative canary: 50% defense
    weights = daa(views)
    assert sum(weights.get(t, 0.0) for t in ("SHY", "IEF", "LQD")) == pytest.approx(0.5)
    assert sum(weights.values()) == pytest.approx(1.0)

    views["BND"] = view(90.0)  # two negative canaries: 100% defense
    weights = daa(views)
    assert sum(weights.get(t, 0.0) for t in ("SHY", "IEF", "LQD")) == pytest.approx(1.0)


def test_tie_break_is_listing_order() -> None:
    views = flat(["TIP", *HAA_ATTACK, "BIL", "IEF"])  # every score is 0
    assert haa_balanced(views) == {"BIL": 1.0}  # TIP <= 0 -> BIL, listed first


def test_asset_view_sma_ratio_uses_12_prior_plus_signal() -> None:
    v = AssetView(signal=110.0, month_end_back=dict.fromkeys(range(1, 13), 100.0))
    assert v.sma13_ratio() == pytest.approx(110.0 / ((12 * 100.0 + 110.0) / 13.0))


def _frame(periods: int, price_fn) -> pd.DataFrame:
    dates = pd.bdate_range("2007-01-01", periods=periods)
    data = {t: [price_fn(i) for i in range(periods)] for t in ALL_TICKERS}
    return pd.DataFrame(data, index=dates)


def test_calendar_month_end_and_shifted_schedule() -> None:
    dates = pd.bdate_range("2020-01-01", "2020-03-31")
    cal = build_calendar(dates)
    jan_end = dates.get_loc(pd.Timestamp("2020-01-31"))
    assert cal.month_end_pos[(2020, 1)] == jan_end
    first = decision_schedule(cal, 0)[0]
    assert first.signal_pos == jan_end and first.trade_pos == jan_end + 1
    early = decision_schedule(cal, 2)[0]
    assert early.signal_pos == jan_end - 2 and early.trade_pos == jan_end - 1


def test_trade_is_always_after_signal() -> None:
    cal = build_calendar(_frame(400, lambda i: 100.0 + i).index)
    for decision in decision_schedule(cal, 0):
        assert decision.trade_pos == decision.signal_pos + 1


def test_missing_price_after_inception_is_an_error() -> None:
    frame = _frame(400, lambda i: 100.0 + i)
    frame.iloc[100, frame.columns.get_loc("SPY")] = np.nan
    cal = build_calendar(frame.index)
    with pytest.raises(ValueError, match="missing price"):
        rule_rebalances(frame, cal, ("SPY",), lambda views: {"SPY": 1.0}, 0)


def test_pre_inception_months_are_skipped_not_proxied() -> None:
    frame = _frame(700, lambda i: 100.0 + i)
    ief_start = 22 * 14
    frame.iloc[:ief_start, frame.columns.get_loc("IEF")] = np.nan
    cal = build_calendar(frame.index)
    rebalances, audit = rule_rebalances(
        frame, cal, ("SPY", "IEF"), lambda v: {"SPY": 1.0}, 0
    )
    assert min(rebalances) > ief_start
    assert audit[0]["trade_date"] == frame.index[min(rebalances)].date().isoformat()


def test_buy_and_hold_cost_and_no_turnover() -> None:
    dates = pd.bdate_range("2020-01-01", periods=60)
    prices = pd.DataFrame({"SPY": np.linspace(100.0, 150.0, len(dates))}, index=dates)
    cal = build_calendar(dates)
    rebalances = {pos: {"SPY": 1.0} for pos in range(0, len(dates), 21)}
    run = simulate(prices, cal, rebalances, 0, len(dates) - 1, cost_bp=30.0)
    assert run.nav.iloc[0] == pytest.approx(0.997)
    assert run.nav.iloc[-1] == pytest.approx(0.997 * 1.5)
    assert all(t == pytest.approx(0.0) for t in run.turnovers)


def test_switch_turnover_and_cost() -> None:
    dates = pd.bdate_range("2020-01-01", periods=10)
    prices = pd.DataFrame({"A": [100.0] * 10, "B": [100.0] * 10}, index=dates)
    cal = build_calendar(dates)
    run = simulate(prices, cal, {0: {"A": 1.0}, 5: {"B": 1.0}}, 0, 9, cost_bp=10.0)
    # entry buys A (cost 0.1%); the switch sells A and buys B: traded 2.0 of value
    assert run.turnovers == [pytest.approx(2.0)]
    assert run.nav.iloc[-1] == pytest.approx(0.999 * (1 - 2 * 0.001))


def test_summary_drawdown_turnover_and_partial_years() -> None:
    dates = pd.bdate_range("2020-01-02", "2021-01-29")
    values = np.ones(len(dates))
    values[10:20] = 0.5
    run = Run(
        nav=pd.Series(values, index=dates),
        turnovers=[0.1, 0.1],
        start=dates[0],
        end=dates[-1],
    )
    result = summarize(run)
    assert result["max_drawdown"] == pytest.approx(-0.5)
    assert result["turnover_annual"] == pytest.approx(1.2)
    assert result["worst_calendar_year"]["partial"] is True


def test_data_dir_inside_repo_is_refused(tmp_path) -> None:
    with pytest.raises(ValueError):
        resolve_data_dir(REPO_ROOT / "research" / "us_etf_taa" / "x")
    assert resolve_data_dir(tmp_path) == tmp_path.resolve()


def test_spec_hash_is_stable() -> None:
    assert spec_sha256() == spec_sha256()
    assert len(spec_sha256()) == 64
