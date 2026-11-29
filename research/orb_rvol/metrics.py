"""Daily-capital portfolio metrics for the ORB exploration (hk 7262).

Definitions mirror ``research.orb_replay.capital`` on the unmerged
``wk/hk7245-orb-prereg`` branch (reimplemented here because that branch is not
merged): bp/day is computed on allocated capital — a no-trade name contributes
0 bp (cash), an incomplete name makes the day unscored under the strict rule,
and per-year means use only scored sessions. Costs are round-trip bp subtracted
from each trade's gross bp; a trade's net can go negative.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

BOOT_BLOCK = 5
BOOT_REPS = 5000
BOOT_SEED = 7262
GATE_MIN_POSITIVE_YEARS = 6
GATE_MAX_YEAR_SHARE = 0.40


def net_bp(gross_bp: float, status: str, cost_bp: float) -> float:
    """Net bp contribution of one name-day: 0 for no_trade, gross-cost for trade."""
    if status == "trade":
        return gross_bp - cost_bp
    return 0.0


def basket_daily(
    outcomes: pd.DataFrame,
    symbols: list[str],
    cost_bp: float,
    gate_sessions: dict[str, set] | None = None,
    n: int = 1,
) -> tuple[pd.Series, pd.Index]:
    """Equal-weight daily bp for a fixed symbol basket.

    A session is scored only when EVERY basket symbol is non-incomplete that
    day (common-complete sessions, as in hk 7245 ``capital.py``); incomplete
    sessions are dropped from the bp/day denominator and reported separately,
    not zeroed. Weight is 1/len(present symbols) per name (50:50 for the
    intended QQQ/NVDA pair; 100% NVDA when QQQ is absent from the corpus).

    ``gate_sessions`` optionally restricts each name's trades to a session set
    (the per-name RVOL threshold gate); gated-out names contribute 0 bp.
    ``n`` selects the consecutive-close rule (1 or 2).
    Returns (daily_bp_series, scored_sessions).
    """
    sub = outcomes[outcomes["symbol"].isin(symbols) & (outcomes["n"] == n)]
    # pivot (not pivot_table): preserves sessions whose values are all-NaN —
    # a no-trade day must still occupy its row.
    pivot_status = sub.pivot(index="session", columns="symbol", values="status")
    pivot_gross = sub.pivot(index="session", columns="symbol", values="gross_bp")
    avail = [s for s in symbols if s in pivot_status.columns]
    # A name that never trades has an all-NaN gross column — keep it as NaN
    # (never read: its status is never 'trade').
    pivot_gross = pivot_gross.reindex(columns=avail)
    present = pivot_status[avail].notna().all(axis=1) & pivot_status[avail].isin(
        ["trade", "no_trade"]
    ).all(axis=1)
    scored = pivot_status.index[present]
    if len(scored) == 0 or not avail:
        return pd.Series(dtype=float), pd.Index([])
    w = 1.0 / len(avail)
    daily = pd.Series(0.0, index=pd.Index(scored))
    scored_index = pd.Index(scored)
    for sym in avail:
        st = pivot_status.loc[scored, sym]
        gr = pivot_gross.loc[scored, sym]
        if gate_sessions is not None:
            allowed = scored_index.isin(list(gate_sessions.get(sym, set())))
            take = (st == "trade").to_numpy() & allowed
        else:
            take = (st == "trade").to_numpy()
        contrib = np.where(take, gr.to_numpy(dtype=float) - cost_bp, 0.0)
        daily = daily + w * pd.Series(contrib, index=scored)
    return daily.sort_index(), scored_index.sort_values()


def apply_early_exit(df: pd.DataFrame) -> pd.DataFrame:
    """Return a view of outcomes under the 09:45 early-stop variant.

    status becomes 'trade' only where ``gross_bp_early`` is finite (entry bar
    before 09:45); 'incomplete' is preserved; everything else is 'no_trade'.
    ``gross_bp`` is replaced by the early-exit value (NaN for non-trades).
    Works for any n.
    """
    out = df.copy()
    early_trade = out["gross_bp_early"].notna()
    out["status"] = np.select(
        [out["status"] == "incomplete", early_trade],
        ["incomplete", "trade"],
        default="no_trade",
    )
    out["gross_bp"] = out["gross_bp_early"]
    return out


def rule_b_daily(
    sel_outcomes: pd.DataFrame, cost_bp: float, strict: bool = True
) -> tuple[pd.Series, pd.DataFrame]:
    """Equal-weight daily bp over a per-session set of evaluated names.

    ``sel_outcomes`` has one row per (session, name) with ``status`` and
    ``gross_bp`` — the top-20 RVOL selections for the 'filter on' cell, or the
    full universe for 'filter off'. strict=True drops a session when ANY name
    is incomplete; strict=False drops only the incomplete names and
    renormalizes over the rest (a session with zero evaluable names is dropped
    either way). Returns (daily_bp_series, per-session diagnostics).
    """
    grp = sel_outcomes.groupby("session")
    days: dict[str, float] = {}
    diag_rows: list[dict] = []
    for session, g in grp:
        complete = g[g["status"] != "incomplete"]
        n_sel = len(g)
        if strict:
            if len(complete) != n_sel or n_sel == 0:
                diag_rows.append(
                    {"session": session, "n_sel": n_sel, "n_eval": 0, "scored": False}
                )
                continue
            eval_g = complete
        else:
            eval_g = complete
            if len(eval_g) == 0:
                diag_rows.append(
                    {"session": session, "n_sel": n_sel, "n_eval": 0, "scored": False}
                )
                continue
        vals = np.where(
            eval_g["status"] == "trade",
            eval_g["gross_bp"].to_numpy(dtype=float) - cost_bp,
            0.0,
        )
        days[session] = float(vals.sum() / len(vals))
        diag_rows.append(
            {
                "session": session,
                "n_sel": n_sel,
                "n_eval": len(eval_g),
                "n_trade": int((eval_g["status"] == "trade").sum()),
                "scored": True,
            }
        )
    diag = pd.DataFrame(diag_rows)
    daily = (
        pd.Series(days, dtype=float).sort_index() if days else pd.Series(dtype=float)
    )
    return daily, diag


def _max_drawdown(daily: pd.Series) -> float:
    """Max peak-to-trough of the cumulative bp/day curve.

    The running peak starts at 0 (initial equity), matching the hk 7245
    reference: a first-day loss counts as drawdown immediately.
    """
    if daily.empty:
        return 0.0
    cum = np.concatenate([[0.0], daily.cumsum().to_numpy(dtype=float)])
    peak = np.maximum.accumulate(cum)
    return float((peak - cum).max())


def _moving_block_bootstrap_mean_ci(
    values: np.ndarray,
    block: int = BOOT_BLOCK,
    reps: int = BOOT_REPS,
    seed: int = BOOT_SEED,
    chunk: int = 500,
) -> tuple[float, float]:
    """Circular moving-block bootstrap 95% CI for the mean (hk 7245 method).

    Replicates are drawn in chunks to bound memory (reps x n_blocks x block
    index arrays would otherwise be ~90MB at 5000 reps).
    """
    n = len(values)
    if n == 0:
        return (float("nan"), float("nan"))
    rng = np.random.default_rng(seed)
    n_blocks = int(np.ceil(n / block))
    arange = np.arange(block)
    means = np.empty(reps, dtype=np.float64)
    done = 0
    while done < reps:
        take = min(chunk, reps - done)
        starts = rng.integers(0, n, size=(take, n_blocks))
        idx = (starts[:, :, None] + arange[None, None, :]) % n
        flat = idx.reshape(take, -1)[:, :n]
        means[done : done + take] = values[flat].mean(axis=1)
        done += take
    return (float(np.percentile(means, 2.5)), float(np.percentile(means, 97.5)))


def _year_share_max(daily: pd.Series) -> float:
    """Largest single-year share of the total daily bp (gate: <= 0.40)."""
    total = float(daily.sum())
    if total <= 0 or daily.empty:
        return float("inf")
    years = pd.Index([str(s)[:4] for s in daily.index])
    year_sums = pd.Series(daily.to_numpy(), index=years).groupby(level=0).sum()
    return float((year_sums / total).max())


def jsonable(obj):
    """Recursively convert numpy scalars and non-finite floats for strict JSON.

    Non-finite floats (NaN/inf) become None — e.g. ``max_year_share`` is
    undefined when total bp <= 0 and must serialize as null, not ``Infinity``.
    """
    if isinstance(obj, dict):
        return {k: jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [jsonable(v) for v in obj]
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (np.floating, float)):
        v = float(obj)
        return v if np.isfinite(v) else None
    if isinstance(obj, (np.bool_,)):
        return bool(obj)
    return obj


def paired_delta(daily_a: pd.Series, daily_b: pd.Series) -> dict:
    """Paired per-session difference b - a on the common scored sessions.

    Used for the secondary universe comparison so the top-20-vs-all gap is
    measured on identical dates, not across different scored-session sets.
    """
    common = daily_a.index.intersection(daily_b.index)
    if len(common) == 0:
        return {
            "n_common": 0,
            "mean_diff_bp_day": None,
            "ci95_lo": None,
            "ci95_hi": None,
        }
    diff = daily_b.loc[common].to_numpy(dtype=float) - daily_a.loc[common].to_numpy(
        dtype=float
    )
    ci_lo, ci_hi = _moving_block_bootstrap_mean_ci(diff)
    return {
        "n_common": int(len(common)),
        "mean_diff_bp_day": float(diff.mean()),
        "ci95_lo": ci_lo,
        "ci95_hi": ci_hi,
    }


def summarize(
    daily: pd.Series,
    trade_rows: pd.DataFrame,
    cost_bp: float,
    label: str,
) -> dict:
    """Summarize one (rule, cost) daily-bp series.

    ``trade_rows`` are the scored-day trades for this cost (columns: session,
    gross_bp). Returns overall stats, per-year table rows, worst year and sign
    stability.
    """
    daily = daily.sort_index()
    years = pd.Index([str(s)[:4] for s in daily.index])
    per_year = (
        pd.DataFrame({"bp": daily.to_numpy(), "year": years})
        .groupby("year")["bp"]
        .agg(["mean", "count"])
    )
    year_means = per_year["mean"]
    worst_year = str(year_means.idxmin()) if len(year_means) else ""
    pos_years = int((year_means > 0).sum())
    n_years = len(year_means)

    net_trades = (
        trade_rows["gross_bp"].to_numpy(dtype=float) - cost_bp
        if len(trade_rows)
        else np.array([])
    )
    hit_rate = float((net_trades > 0).mean()) if len(net_trades) else float("nan")

    ci_lo, ci_hi = _moving_block_bootstrap_mean_ci(daily.to_numpy(dtype=float))
    year_share = _year_share_max(daily)
    gate_pass = bool(
        np.isfinite(ci_lo)
        and ci_lo > 0
        and pos_years >= GATE_MIN_POSITIVE_YEARS
        and year_share <= GATE_MAX_YEAR_SHARE
    )

    # Gate is computed on raw values above; the emitted dict is JSON-safe
    # (non-finite -> null) so results.json parses under strict JSON.
    return jsonable(
        {
            "label": label,
            "cost_bp": cost_bp,
            "n_days": int(len(daily)),
            "n_trades": int(len(trade_rows)),
            "hit_rate": hit_rate,
            "mean_bp_day": float(daily.mean()) if len(daily) else float("nan"),
            "std_bp_day": float(daily.std(ddof=1)) if len(daily) > 1 else float("nan"),
            "boot_block": BOOT_BLOCK,
            "boot_reps": BOOT_REPS,
            "ci95_lo": ci_lo,
            "ci95_hi": ci_hi,
            "max_drawdown_bp": _max_drawdown(daily),
            "total_bp": float(daily.sum()) if len(daily) else float("nan"),
            "worst_year": worst_year,
            "worst_year_mean_bp": float(year_means.min()) if n_years else float("nan"),
            "positive_years": pos_years,
            "n_years": n_years,
            "sign_stability": (pos_years / n_years) if n_years else float("nan"),
            "max_year_share": year_share,
            "paper_trial_gate": gate_pass,
            "per_year_mean_bp": {y: float(v) for y, v in year_means.items()},
            "per_year_days": {y: int(v) for y, v in per_year["count"].items()},
        }
    )
