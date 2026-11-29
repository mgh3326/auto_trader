"""Top-20 first-5-min RVOL selection (hk 7262)."""

from __future__ import annotations

import numpy as np
import pandas as pd

from research.orb_rvol import selection


def _sessions(n: int, start: str = "2024-01-02") -> list[str]:
    return [
        (pd.Timestamp(start) + pd.offsets.BDay(i)).date().isoformat() for i in range(n)
    ]


def _outcomes_rows(
    symbol_vols: dict[str, list[float | None]], sessions: list[str]
) -> pd.DataFrame:
    """Build n=1 outcome rows; vol None -> first5 incomplete."""
    rows = []
    for sym, vols in symbol_vols.items():
        assert len(vols) == len(sessions)
        for ses, v in zip(sessions, vols, strict=True):
            ok = v is not None
            rows.append(
                {
                    "symbol": sym,
                    "session": ses,
                    "n": 1,
                    "status": "no_trade",
                    "gross_bp": np.nan,
                    "first5_ok": ok,
                    "first5_vol": v if ok else np.nan,
                }
            )
    return pd.DataFrame(rows)


def test_eligibility_requires_14_prior_ok_sessions() -> None:
    sessions = _sessions(20)
    # AAA has volume every day; BBB only from session 10 onward.
    aaa = [100.0] * 20
    bbb = [None] * 10 + [100.0] * 10
    df = _outcomes_rows({"AAA": aaa, "BBB": bbb}, sessions)
    symbols, ses_idx, ok, vol = selection.build_panels(df)
    sel = selection.select_top_k(symbols, ses_idx, ok, vol, top_k=1, lookback=14)
    # AAA eligible from index 14; BBB needs 14 ok priors -> index 24 (beyond).
    assert sel["symbol"].tolist() == ["AAA"] * 6
    assert sel["session"].tolist() == sessions[14:20]


def test_rvol_ranking_and_top_k() -> None:
    sessions = _sessions(15)
    # Day 14 volumes: BBB highest RVOL (spike vs flat prior), AAA mid, CCC low.
    vols = {
        "AAA": [100.0] * 14 + [200.0],
        "BBB": [100.0] * 14 + [500.0],
        "CCC": [100.0] * 14 + [150.0],
    }
    df = _outcomes_rows(vols, sessions)
    symbols, ses_idx, ok, vol = selection.build_panels(df)
    sel = selection.select_top_k(symbols, ses_idx, ok, vol, top_k=2, lookback=14)
    day14 = sel[sel["session"] == sessions[14]].sort_values("rank")
    assert day14["symbol"].tolist() == ["BBB", "AAA"]
    assert day14["rvol"].tolist() == [5.0, 2.0]
    assert day14["rank"].tolist() == [1, 2]


def test_no_selection_when_fewer_than_lookback() -> None:
    sessions = _sessions(14)
    df = _outcomes_rows({"AAA": [100.0] * 14}, sessions)
    symbols, ses_idx, ok, vol = selection.build_panels(df)
    sel = selection.select_top_k(symbols, ses_idx, ok, vol)
    assert sel.empty


def test_zero_prior_mean_excludes() -> None:
    sessions = _sessions(15)
    # ZZZ had zero volume in all prior sessions -> prior mean 0 -> ineligible.
    vols = {
        "ZZZ": [0.0] * 14 + [100.0],
        "AAA": [100.0] * 14 + [100.0],
    }
    df = _outcomes_rows(vols, sessions)
    symbols, ses_idx, ok, vol = selection.build_panels(df)
    sel = selection.select_top_k(symbols, ses_idx, ok, vol, top_k=5, lookback=14)
    day14 = sel[sel["session"] == sessions[14]]
    assert day14["symbol"].tolist() == ["AAA"]
