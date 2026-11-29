"""hk 7262 exploration runner: window parquets -> outcomes -> primary/secondary.

Reads the extracted 09:30-10:00 ET window (``research.orb_rvol.extract`` output)
and writes, under --out-dir (outside git):

- ``outcomes.parquet``   per-(symbol, session, n) ORB outcomes (audit trail)
- ``selections.parquet`` corpus-wide top-20 first-5-min RVOL selections
- ``rvol.parquet``       per-(symbol, session) RVOL values (audit trail)
- ``results.json``       all summaries + run metadata
- ``report.md``          markdown tables for the research doc

Design (operator priority update): PRIMARY = fixed QQQ+NVDA basket,
2016-2024, N in {1,2} x RVOL filter {off, >=1.0, >=1.5 sensitivity}, costs
0/10/25 bp, 50:50 daily-capital bp/day (no-signal = 0, incomplete days
excluded and reported separately), per-year and per-symbol tables. QQQ is not
in the corpus universe (499 stocks, no ETFs) so the basket runs NVDA-only —
flagged in results and the doc. SECONDARY = universe change: top-20 RVOL
names vs all names, n=1. One exit variant is also run: 09:45 ET time stop.

Usage:
    python -m research.orb_rvol.run \
        --window-dir ~/work/at-research/orb/data/window \
        --out-dir ~/work/at-research/orb/results
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import numpy as np
import pandas as pd

from research.orb_rvol import (
    extract,
    metrics,
    selection,
)
from research.orb_rvol import (
    outcomes as outcomes_mod,
)

RULE_A_SYMBOLS = ("QQQ", "NVDA")
COSTS = outcomes_mod.COSTS_BP
N_VALUES = outcomes_mod.N_VALUES
RVOL_THRESHOLDS = (None, selection.RVOL_PRIMARY, selection.RVOL_SENSITIVITY)


def iter_window_frames(window_dir: Path):
    """Yield per-file window-bar frames, refusing sealed partitions."""
    for year_dir in sorted(window_dir.iterdir()):
        if not year_dir.is_dir():
            continue
        extract.guard_year_dir(year_dir)
        for path in sorted(year_dir.glob("part-*.parquet")):
            yield path, pd.read_parquet(path)


def collect_outcomes(window_dir: Path) -> pd.DataFrame:
    frames: list[pd.DataFrame] = []
    n_files = 0
    t0 = time.time()
    for _path, df in iter_window_frames(window_dir):
        frames.append(outcomes_mod.symbol_outcomes(df))
        n_files += 1
        if n_files % 500 == 0:
            print(f"  outcomes: {n_files} files, {time.time() - t0:.0f}s", flush=True)
    out = pd.concat(frames, ignore_index=True)
    print(f"outcomes: {n_files} files -> {len(out)} rows in {time.time() - t0:.0f}s")
    return out


def trades_on_sessions(
    df: pd.DataFrame,
    scored_sessions: pd.Index,
    gate_sessions: dict[str, set] | None = None,
) -> pd.DataFrame:
    """Trade rows (status=='trade') on scored sessions, optionally gate-filtered."""
    sub = df[(df["status"] == "trade") & df["session"].isin(set(scored_sessions))]
    if gate_sessions is not None:
        mask = pd.Series(False, index=sub.index)
        for sym, gate in gate_sessions.items():
            mask |= (sub["symbol"] == sym) & sub["session"].isin(gate)
        sub = sub[mask]
    return sub[["symbol", "session", "gross_bp"]]


def thr_tag(thr: float | None) -> str:
    return "off" if thr is None else f"rvol>={thr}"


def run_basket_cells(
    outcomes: pd.DataFrame,
    basket: list[str],
    gates: dict[float, dict[str, set]],
    tag: str,
) -> list[dict]:
    """Primary comparison: basket x N x RVOL threshold x costs."""
    summaries: list[dict] = []
    for n in N_VALUES:
        frame_n = outcomes[outcomes["n"] == n]
        basket_frame = frame_n[frame_n["symbol"].isin(basket)]
        for thr in RVOL_THRESHOLDS:
            gate = gates.get(thr) if thr is not None else None
            for cost in COSTS:
                daily, scored = metrics.basket_daily(
                    frame_n, basket, cost, gate_sessions=gate, n=n
                )
                trades = trades_on_sessions(basket_frame, scored, gate)
                summaries.append(
                    metrics.summarize(
                        daily,
                        trades,
                        cost,
                        f"{tag}:n{n}:{thr_tag(thr)}:{'+'.join(basket)}",
                    )
                )
    return summaries


def run_per_symbol(outcomes: pd.DataFrame, basket: list[str], tag: str) -> list[dict]:
    """Per-symbol daily-capital stats (single-name basket = own complete days)."""
    summaries: list[dict] = []
    for sym in basket:
        for n in N_VALUES:
            frame_n = outcomes[(outcomes["n"] == n) & (outcomes["symbol"] == sym)]
            for cost in COSTS:
                daily, scored = metrics.basket_daily(frame_n, [sym], cost, n=n)
                trades = trades_on_sessions(frame_n, scored)
                summaries.append(
                    metrics.summarize(daily, trades, cost, f"{tag}:sym:{sym}:n{n}")
                )
    return summaries


def run_secondary(
    outcomes_n1: pd.DataFrame,
    sel_out: pd.DataFrame,
    tag: str,
) -> list[dict]:
    """Secondary: universe change — all names vs top-20 RVOL names (n=1)."""
    summaries: list[dict] = []
    for cost in COSTS:
        daily, diag = metrics.rule_b_daily(outcomes_n1, cost, strict=False)
        scored = pd.Index(diag.loc[diag["scored"], "session"])
        summaries.append(
            metrics.summarize(
                daily,
                trades_on_sessions(outcomes_n1, scored),
                cost,
                f"{tag}:broad_off:all",
            )
        )
    for strict in (False, True):
        skey = "relaxed" if not strict else "strict"
        for cost in COSTS:
            daily, diag = metrics.rule_b_daily(sel_out, cost, strict=strict)
            scored = pd.Index(diag.loc[diag["scored"], "session"])
            summaries.append(
                metrics.summarize(
                    daily,
                    trades_on_sessions(sel_out, scored),
                    cost,
                    f"{tag}:broad_on_top20:{skey}",
                )
            )
    return summaries


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m research.orb_rvol.run")
    parser.add_argument("--window-dir", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    args.out_dir.mkdir(parents=True, exist_ok=True)

    t0 = time.time()
    outcomes = collect_outcomes(args.window_dir)
    outcomes.to_parquet(args.out_dir / "outcomes.parquet", index=False)

    available = set(outcomes["symbol"].unique())
    basket = [s for s in RULE_A_SYMBOLS if s in available]
    missing = [s for s in RULE_A_SYMBOLS if s not in available]
    print(f"fixed basket present: {basket}; missing: {missing}")

    # RVOL panels are identical across n (first5 fields don't depend on n).
    outcomes_n1 = outcomes[outcomes["n"] == 1].reset_index(drop=True)
    symbols, sessions, ok, vol = selection.build_panels(outcomes_n1)
    rvol = selection.compute_rvol(ok, vol)
    sel = selection.select_top_k(symbols, sessions, ok, vol)
    sel.to_parquet(args.out_dir / "selections.parquet", index=False)

    # Persist RVOL values for audit (long format, defined cells only).
    si, di = np.nonzero(np.isfinite(rvol))
    rvol_df = pd.DataFrame(
        {
            "symbol": symbols[si].astype(str),
            "session": sessions[di].astype(str),
            "rvol": rvol[si, di],
        }
    )
    rvol_df.to_parquet(args.out_dir / "rvol.parquet", index=False)
    print(f"rvol cells: {len(rvol_df)}")

    gates = {
        thr: selection.rvol_gate_sessions(symbols, sessions, rvol, thr)
        for thr in (selection.RVOL_PRIMARY, selection.RVOL_SENSITIVITY)
    }
    for thr, g in gates.items():
        print(
            f"gate rvol>={thr}: {len(g)} symbols, "
            f"{sum(len(v) for v in g.values())} symbol-sessions"
        )

    sel_out = sel.merge(
        outcomes_n1[["symbol", "session", "status", "gross_bp"]],
        on=["symbol", "session"],
        how="left",
        validate="one_to_one",
    )
    if sel_out["status"].isna().any():
        raise SystemExit("selection rows without matching outcomes")

    summaries: list[dict] = []
    summaries += run_basket_cells(outcomes, basket, gates, tag="base")
    summaries += run_per_symbol(outcomes, basket, tag="base")
    summaries += run_secondary(outcomes_n1, sel_out, tag="base")

    # Single exit variant: 09:45 ET time stop, primary cells + secondary n=1.
    outcomes_early = metrics.apply_early_exit(outcomes)
    sel_out_early = sel.merge(
        outcomes_early[outcomes_early["n"] == 1][
            ["symbol", "session", "status", "gross_bp"]
        ],
        on=["symbol", "session"],
        how="left",
        validate="one_to_one",
    )
    summaries += run_basket_cells(outcomes_early, basket, gates, tag="early0945")
    summaries += run_secondary(
        outcomes_early[outcomes_early["n"] == 1], sel_out_early, tag="early0945"
    )

    # Missing-data report: per-symbol status counts (n=1) for the basket,
    # plus the corpus-wide incomplete share.
    status_counts = (
        outcomes_n1[outcomes_n1["symbol"].isin(basket)]
        .groupby(["symbol", "status"])
        .size()
        .unstack(fill_value=0)
    )
    corpus_incomplete_share = float((outcomes_n1["status"] == "incomplete").mean())
    meta = {
        "task": "hk7262",
        "corpus": "us-intraday-corpus-v1 dataset/freq=1m (2016-2024)",
        "window": "09:30-10:00 ET 1m bars",
        "survivorship_bias": "SURVIVORSHIP_BIASED=TRUE (universe frozen at 2024 top-500 dollar volume, stocks only — no ETFs)",
        "holdout": "sealed; year>=2025 partitions refused by guard",
        "primary_design": "fixed QQQ+NVDA x N{1,2} x RVOL{off,>=1.0,>=1.5} x costs{0,10,25}bp; 50:50 daily-capital bp/day",
        "secondary_design": "universe change: all names vs top-20 RVOL, n=1, relaxed+strict",
        "rule_a_symbols_requested": list(RULE_A_SYMBOLS),
        "rule_a_symbols_present": basket,
        "rule_a_symbols_missing": missing,
        "rvol_definition": "first5_vol(d) / mean(first5_vol prior 14 sessions); defined only when first5 complete on d and all prior 14; undefined -> filter-on treats as no-trade",
        "weighting": "equal weight across present basket symbols; QQQ absent -> NVDA weight 1.0 (intended 50:50 not computable)",
        "incomplete_rule": "basket cells: common-complete sessions (incomplete days excluded, counted in status_counts); broad cells: relaxed",
        "early_exit_variant": "exit at 09:45 ET bar open; entries >=09:45 become no_trade",
        "paper_trial_gate": "cost=10bp: boot5 95% lower bound of daily mean >0 AND positive_years>=6/9 AND max_year_share<=0.40",
        "n_symbols": int(outcomes_n1["symbol"].nunique()),
        "n_sessions": int(outcomes_n1["session"].nunique()),
        "n_outcome_rows": int(len(outcomes)),
        "top_k": selection.TOP_K,
        "lookback_sessions": selection.LOOKBACK,
        "costs_bp": list(COSTS),
        "runtime_s": round(time.time() - t0, 1),
    }
    meta["status_counts_n1_basket"] = {
        sym: {str(k): int(v) for k, v in row.items()}
        for sym, row in status_counts.iterrows()
    }
    meta["corpus_incomplete_share_n1"] = corpus_incomplete_share
    payload = {"meta": meta, "summaries": summaries}
    (args.out_dir / "results.json").write_text(json.dumps(payload, indent=2))

    # Markdown report for embedding into the research doc.
    lines = [
        "| cell | cost_bp | days | trades | hit_rate | mean bp/day | boot5 CI95 | worst_year | pos_years | gate@10bp |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for s in summaries:
        gate = "PASS" if (s["cost_bp"] == 10 and s["paper_trial_gate"]) else ""
        lines.append(
            f"| {s['label']} | {s['cost_bp']} | {s['n_days']} | {s['n_trades']} | "
            f"{s['hit_rate']:.3f} | {s['mean_bp_day']:.2f} | "
            f"[{s['ci95_lo']:.2f}, {s['ci95_hi']:.2f}] | {s['worst_year']} | "
            f"{s['positive_years']}/{s['n_years']} | {gate} |"
        )
    lines.append("")
    lines.append("### Per-year mean bp/day")
    years = sorted({y for s in summaries for y in s["per_year_mean_bp"]})
    lines.append("| cell | cost | " + " | ".join(years) + " |")
    lines.append("|---|---|" + "---|" * len(years))
    for s in summaries:
        row = [s["label"], str(s["cost_bp"])]
        for y in years:
            v = s["per_year_mean_bp"].get(y)
            row.append(f"{v:.2f}" if v is not None else "-")
        lines.append("| " + " | ".join(row) + " |")
    (args.out_dir / "report.md").write_text("\n".join(lines) + "\n")

    print(f"done in {time.time() - t0:.0f}s -> {args.out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
