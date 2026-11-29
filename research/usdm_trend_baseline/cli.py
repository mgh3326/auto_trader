"""Manual CLI for the USD-M Carver baseline (hk 7301).

``fetch`` downloads the CHECKSUM-verified monthly archives through
``research.binance_archive`` (public, no credentials). ``run`` reads them,
simulates the three pre-registered variants and writes a summary plus daily
series to an output directory outside the git checkout. Nothing here places an
order, calls a broker or writes to a database.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from research.binance_archive.archive import KINDS, Kind, fetch_archives

from .constants import (
    ANNUALISATION_DAYS,
    ARCHIVE_LAST_MONTH,
    EWMAC_FAST_SPAN,
    EWMAC_SLOW_SPAN,
    EXPOSURE_CAP_MULTIPLE,
    HARD_STOP_FRACTION,
    KILL_SWITCH_CONSECUTIVE_STOPS,
    MAX_CONCURRENT_POSITIONS,
    SIGMA_STAR,
    SLIPPAGE_BPS,
    SYMBOLS,
    TAKER_FEE,
    TIME_EXIT_DAYS,
    TREND_LOOKBACK_DAYS,
    TREND_VOL_SPAN,
    VARIANTS,
    VERIFIED_WINDOW_START,
    VOL_SPAN_EWMAC,
    WARMUP_DAYS,
    WINDOW_END_EXCLUSIVE,
    WINDOW_START,
    W,
)
from .data import DataGap, Panel, load_panel
from .engine import CostModel, simulate
from .inventory import daily_complete_runs, inventory
from .metrics import summarize

REPO_ROOT = Path(__file__).resolve().parents[2]
USDM_KINDS: tuple[Kind, ...] = ("um_klines_1h", "um_markPriceKlines_1h", "fundingRate")


def _comma(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def _outside_checkout(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    if resolved == REPO_ROOT or resolved.is_relative_to(REPO_ROOT):
        raise SystemExit("output and archive roots must be outside the git checkout")
    return resolved


def _code_sha() -> str:
    """HEAD SHA plus whether the worktree differed from it at run time."""
    try:
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        ).stdout.strip()
        dirty = bool(
            subprocess.run(
                ["git", "status", "--porcelain", "--", "research", "tests"],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            ).stdout.strip()
        )
    except (OSError, subprocess.SubprocessError):
        return "unavailable"
    return f"{head}{' (dirty)' if dirty else ''}"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _basis(panel: Panel) -> dict[str, dict[str, object]]:
    """Mark-to-trade basis per symbol and UTC year, kept as its own series."""
    out: dict[str, dict[str, object]] = {}
    days = pd.to_datetime(panel.hours_ms, unit="ms", utc=True)
    years = np.asarray(days.year)
    for symbol, series in panel.series.items():
        gap = np.abs(series.mark_close / series.trade_close - 1.0)
        per_year = {}
        for year in sorted(set(years.tolist())):
            mask = years == year
            per_year[str(year)] = {
                "mean_bps": float(np.mean(gap[mask]) * 1e4),
                "max_bps": float(np.max(gap[mask]) * 1e4),
            }
        out[symbol] = {
            "mean_bps": float(np.mean(gap) * 1e4),
            "max_bps": float(np.max(gap) * 1e4),
            "by_year": per_year,
        }
    return out


def _daily_frame(result, panel: Panel) -> pd.DataFrame:
    dates = [panel.start + timedelta(days=i) for i in range(panel.days)]
    frame = pd.DataFrame(
        {
            "date": [d.isoformat() for d in dates],
            "equity": result.equity,
            "trade_pnl_cum": result.trade_pnl,
            "funding_cum": result.funding,
            "fee_cum": result.fee,
            "slippage_cum": result.slippage,
            "traded_notional_cum": result.traded_notional,
        }
    )
    for symbol, values in result.exposure.items():
        frame[f"exposure_{symbol}"] = values
    return frame


def _fetch(args: argparse.Namespace) -> int:
    if args.end_month > ARCHIVE_LAST_MONTH:
        raise SystemExit(
            f"--to must not be after {ARCHIVE_LAST_MONTH} (sealed boundary)"
        )
    kinds = _comma(args.kinds)
    unknown = sorted(set(kinds) - set(KINDS))
    if unknown:
        raise SystemExit(f"unknown kinds: {unknown}")
    results = fetch_archives(
        _outside_checkout(Path(args.root)),
        _comma(args.symbols),
        args.start_month,
        args.end_month,
        kinds,  # type: ignore[arg-type]
    )
    for item in results:
        print(
            f"{item.action}\t{item.kind}\t{item.symbol}\t{item.period}\t"
            f"{item.sha256}\t{item.bytes}\t{item.path}"
        )
    return 0


def _run(args: argparse.Namespace) -> int:
    root = _outside_checkout(Path(args.root))
    out = _outside_checkout(Path(args.out))
    out.mkdir(parents=True, exist_ok=True)
    start = date.fromisoformat(args.start)
    end = date.fromisoformat(args.end)
    try:
        panel = load_panel(root, start=start, end=end)
    except DataGap as exc:
        # Fail closed: the window is recorded as unverified and yields no returns.
        record = {
            "schema": "usdm-trend-baseline/unverified/v1",
            "experiment": "HK-7301",
            "window": {"start": start.isoformat(), "end_exclusive": end.isoformat()},
            "status": "unverified",
            "reason": str(exc),
            "code_sha": _code_sha(),
            "run_at_utc": datetime.now(UTC).isoformat(),
        }
        (out / "unverified.json").write_text(
            json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        print(json.dumps(record, sort_keys=True))
        return 3
    cost = CostModel(taker_fee=TAKER_FEE, slippage_bps=SLIPPAGE_BPS)
    summaries = {}
    for variant in VARIANTS:
        result = simulate(panel, variant, costs=cost)
        summaries[variant] = summarize(result, panel.start)
        _daily_frame(result, panel).to_csv(out / f"daily_{variant}.csv", index=False)
    basis = _basis(panel)
    provenance = panel.provenance
    summary = {
        "schema": "usdm-trend-baseline/v1",
        "experiment": "HK-7301",
        "manifest": "research/experiments/manifests/hk-7301.json",
        "code_sha": _code_sha(),
        "host": platform.node(),
        "python": sys.version.split()[0],
        "run_at_utc": datetime.now(UTC).isoformat(),
        "window": {
            "start": panel.start.isoformat(),
            "end_exclusive": end.isoformat(),
            "hours": len(panel.hours_ms),
            "warmup_days": WARMUP_DAYS,
        },
        "constants": {
            "W": W,
            "exposure_cap_multiple": EXPOSURE_CAP_MULTIPLE,
            "taker_fee": TAKER_FEE,
            "slippage_bps": SLIPPAGE_BPS,
            "ewmac": [EWMAC_FAST_SPAN, EWMAC_SLOW_SPAN],
            "vol_span_ewmac": VOL_SPAN_EWMAC,
            "sigma_star": SIGMA_STAR,
            "trend_lookback_days": TREND_LOOKBACK_DAYS,
            "trend_vol_span": TREND_VOL_SPAN,
            "hard_stop_fraction": HARD_STOP_FRACTION,
            "time_exit_days": TIME_EXIT_DAYS,
            "max_concurrent": MAX_CONCURRENT_POSITIONS,
            "kill_switch_consecutive_stops": KILL_SWITCH_CONSECUTIVE_STOPS,
            "annualisation_days": ANNUALISATION_DAYS,
        },
        "inputs": provenance,
        "inputs_sha256": hashlib.sha256(
            json.dumps(provenance, sort_keys=True).encode()
        ).hexdigest(),
        "variants": summaries,
        "basis_mark_vs_trade": basis,
    }
    text = json.dumps(summary, indent=2, sort_keys=True, default=float)
    (out / "summary.json").write_text(text + "\n", encoding="utf-8")
    summary_sha = hashlib.sha256((text + "\n").encode()).hexdigest()
    (out / "summary.sha256").write_text(
        f"{summary_sha}  summary.json\n", encoding="utf-8"
    )
    print(json.dumps({"summary": str(out / "summary.json"), "sha256": summary_sha}))
    return 0


def _inventory(args: argparse.Namespace) -> int:
    root = _outside_checkout(Path(args.root))
    start = date.fromisoformat(args.start)
    end = date.fromisoformat(args.end)
    report = inventory(root, start, end)
    report["complete_day_runs"] = daily_complete_runs(root, start, end)
    print(json.dumps(report, indent=2, sort_keys=True, default=str))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="usdm_trend_baseline")
    subs = parser.add_subparsers(dest="command", required=True)

    fetch = subs.add_parser(
        "fetch", help="download USD-M archives (public, checksum-verified)"
    )
    fetch.add_argument(
        "--root", required=True, help="archive root outside the checkout"
    )
    fetch.add_argument("--symbols", default=",".join(SYMBOLS))
    fetch.add_argument(
        "--from", dest="start_month", default=WINDOW_START.strftime("%Y-%m")
    )
    fetch.add_argument("--to", dest="end_month", default=ARCHIVE_LAST_MONTH)
    fetch.add_argument("--kinds", default=",".join(USDM_KINDS))
    fetch.set_defaults(handler=_fetch)

    run = subs.add_parser("run", help="simulate the pre-registered variants")
    run.add_argument("--root", required=True, help="archive root outside the checkout")
    run.add_argument(
        "--out", required=True, help="output directory outside the checkout"
    )
    run.add_argument(
        "--start",
        default=VERIFIED_WINDOW_START.isoformat(),
        help="window start; manifest v2 default. 2020-10-01 is the unverified full window",
    )
    run.add_argument(
        "--end",
        default=WINDOW_END_EXCLUSIVE.isoformat(),
        help="exclusive end; anything past 2025-01-01 is refused",
    )
    run.set_defaults(handler=_run)

    inv = subs.add_parser("inventory", help="read-only archive gap inventory")
    inv.add_argument("--root", required=True)
    inv.add_argument("--start", default="2020-10-01")
    inv.add_argument("--end", default=WINDOW_END_EXCLUSIVE.isoformat())
    inv.set_defaults(handler=_inventory)

    args = parser.parse_args(argv)
    return int(args.handler(args))


if __name__ == "__main__":
    raise SystemExit(main())
