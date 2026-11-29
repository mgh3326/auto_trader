"""CLI for the hk 7339 US ETF tactical allocation replication.

    python -m research.us_etf_taa.run fetch --label explore --start 2007-01-01 --end 2021-01-01
    python -m research.us_etf_taa.run fetch --label main --start 2007-01-01 --end 2025-01-01
    python -m research.us_etf_taa.run evaluate --label main --window exploration --out RESULT.json
    python -m research.us_etf_taa.run render --results RESULT.json --manifest-sha SHA --look yes|no

Raw prices and result JSON live under --data-dir (outside the repository). A
fetch never overwrites an existing label. ``render`` writes the public markdown
report; it reads only the results JSON, so no figure is typed by hand.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from research.us_etf_taa.data import (
    DEFAULT_DATA_DIR,
    fetch,
    load_cache,
    resolve_data_dir,
    write_cache,
)
from research.us_etf_taa.evaluate import evaluate
from research.us_etf_taa.rules import RULES

RULE_LABELS = {
    "haa-balanced": "HAA balanced",
    "haa-simple": "HAA simple",
    "baa-g12": "BAA-G12",
    "daa": "DAA",
}
BENCH_LABELS = {"spy": "SPY passive", "60-40-spy-ief": "60/40 SPY/IEF"}


def _pct(value: float) -> str:
    return f"{value * 100:.2f}%"


def _strategy_row(name: str, label: str, result: dict) -> str:
    net30 = result["strategies"][name]["30bp"]
    net10 = result["strategies"][name]["10bp"]
    worst = net30["worst_calendar_year"]
    return (
        f"| {label} | {_pct(net30['cagr'])} | {_pct(net10['cagr'])} | "
        f"{_pct(net30['max_drawdown'])} | {worst['year']} {_pct(worst['return'])}"
        f"{' (partial)' if worst['partial'] else ''} | "
        f"{net30['turnover_annual']:.2f} |"
    )


def render(result: dict, manifest_sha: str, look: str) -> str:
    """Markdown report for one window. Only figures come from ``result``."""
    lines = [
        f"# hk 7339 US ETF tactical allocation replication — {result['window']} window",
        "",
        f"Experiment-Manifest-Sha256: {manifest_sha}",
        f"Experiment-Test-Look: {look}",
        "",
        f"Window {result['start']} to {result['end']} "
        f"(requested {result['requested_start'] or 'common start'} to "
        f"{result['requested_end']}). Costs are 30 bp and 10 bp per traded notional.",
        "",
        "| Strategy | CAGR 30 bp | CAGR 10 bp | Max drawdown 30 bp | "
        "Worst calendar year 30 bp | Turnover per year 30 bp (sum of \\|dw\\|) |",
        "|---|---|---|---|---|---|",
    ]
    for name, label in RULE_LABELS.items():
        lines.append(_strategy_row(name, label, result))
    for name, label in BENCH_LABELS.items():
        lines.append(_strategy_row(name, label, result))
    lines += [
        "",
        "Excess CAGR at 30 bp:",
        "",
        "| Rule | vs SPY | vs 60/40 SPY/IEF | Pass (vs SPY > 0) |",
        "|---|---|---|---|",
    ]
    for name, label in RULE_LABELS.items():
        lines.append(
            f"| {label} | {_pct(result['excess_cagr_vs_spy_30bp'][name])} | "
            f"{_pct(result['excess_cagr_vs_60_40_30bp'][name])} | "
            f"{'yes' if result['pass_rule'][name] else 'no'} |"
        )
    lines += [
        "",
        "Signal-day sensitivity (signal two sessions before month-end, trade one session before):",
        "",
        "| Rule | CAGR 30 bp | CAGR 10 bp | Max drawdown 30 bp |",
        "|---|---|---|---|",
    ]
    for name, label in RULE_LABELS.items():
        variant = result["signal_day_variant_2_sessions_early"][name]
        lines.append(
            f"| {label} | {_pct(variant['30bp']['cagr'])} | "
            f"{_pct(variant['10bp']['cagr'])} | {_pct(variant['30bp']['max_drawdown'])} |"
        )
    lines += ["", "Calendar-year returns at 30 bp (partial years marked *):", ""]
    years = sorted(result["strategies"]["spy"]["30bp"]["calendar_years"], key=int)
    header = "| Year | " + " | ".join([*RULE_LABELS.values(), "SPY", "60/40"]) + " |"
    lines += [header, "|" + "---|" * (len(RULE_LABELS) + 3)]
    for year in years:
        cells = []
        for name in [*RULES, "spy", "60-40-spy-ief"]:
            entry = result["strategies"][name]["30bp"]["calendar_years"][year]
            mark = "*" if entry["partial"] else ""
            cells.append(f"{_pct(entry['return'])}{mark}")
        lines.append(f"| {year} | " + " | ".join(cells) + " |")
    lines.append("")
    return "\n".join(lines)


def _cmd_fetch(args: argparse.Namespace) -> int:
    data_dir = resolve_data_dir(
        Path(args.data_dir) if args.data_dir else DEFAULT_DATA_DIR
    )
    frame = fetch(args.start, args.end)
    path = write_cache(
        frame,
        data_dir,
        args.label,
        {"start": args.start, "end_exclusive": args.end},
    )
    print(json.dumps({"written": str(path), "rows": int(frame.shape[0])}, indent=2))
    return 0


def _cmd_evaluate(args: argparse.Namespace) -> int:
    data_dir = resolve_data_dir(
        Path(args.data_dir) if args.data_dir else DEFAULT_DATA_DIR
    )
    frame, meta = load_cache(data_dir, args.label)
    result = evaluate(frame, args.window)
    result["data"] = {
        "label": args.label,
        "csv_sha256": meta["csv_sha256"],
        "fetched_at_utc": meta["fetched_at_utc"],
        "spec_sha256": meta["spec_sha256"],
        "yfinance_version": meta["yfinance_version"],
        "adjustment": "yfinance auto_adjust=True Close (splits and dividends)",
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    print(json.dumps({"out": str(out), "window": args.window}, indent=2))
    return 0


def _cmd_render(args: argparse.Namespace) -> int:
    result = json.loads(Path(args.results).read_text())
    print(render(result, args.manifest_sha, args.look), end="")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="research.us_etf_taa.run")
    sub = parser.add_subparsers(dest="command", required=True)

    p_fetch = sub.add_parser("fetch", help="download adjusted closes into a new label")
    p_fetch.add_argument("--label", required=True)
    p_fetch.add_argument("--start", required=True)
    p_fetch.add_argument("--end", required=True, help="exclusive end date")
    p_fetch.add_argument("--data-dir", default=None)
    p_fetch.set_defaults(func=_cmd_fetch)

    p_eval = sub.add_parser("evaluate", help="evaluate one window from a cached label")
    p_eval.add_argument("--label", required=True)
    p_eval.add_argument("--window", choices=["exploration", "test"], required=True)
    p_eval.add_argument("--data-dir", default=None)
    p_eval.add_argument("--out", required=True)
    p_eval.set_defaults(func=_cmd_evaluate)

    p_render = sub.add_parser("render", help="markdown report from a results JSON")
    p_render.add_argument("--results", required=True)
    p_render.add_argument("--manifest-sha", required=True)
    p_render.add_argument("--look", choices=["yes", "no"], required=True)
    p_render.set_defaults(func=_cmd_render)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
