"""Compare a TradingView trade export with an AT replay of the same rule.

    uv run python -m research.tradingview.compare_exports \\
        --rule trend_tsmom --symbol BTCUSDT \\
        --bars bars_4h.csv --export "BTCUSDT.P 4h trades.csv" \\
        --export-tz UTC

The export is a TradingView Strategy Tester "List of trades" CSV; the bars CSV
is ``time,open,high,low,close[,volume]`` (bar-end, timezone-aware). The exit
code is 0 whenever a comparison ran, however many trades differ, and 2 for an
input or contract error (an unknown export column, an unparsable value, an
unknown rule). The last stdout line is always one JSON summary object.

Trades are paired with the *nearest* unused export trade of the same side whose
entry is within ``--match-window-days`` (default 7) of the AT entry; anything
outside that window stays unmatched, so an unrelated trade is reported as
missing + extra instead of being accepted as agreement. A pair whose entry or
exit time differs by more than ``--time-tolerance-seconds`` (default 86400) is a
``time_mismatch`` and counts in the headline number.

TradingView ``strategy.*`` fills are backtester simulation, never broker fills.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from .bars import BarCsvError, read_bars_csv
from .export_csv import (
    ExportFormatError,
    ExportTrades,
    TvTrade,
    read_trades_csv,
    resolve_export_timezone,
)
from .replay import RULES, ReplayResult, ReplayTrade, replay

REPORT = "tradingview-vs-at/v1"
EXIT_OK = 0
EXIT_INPUT_ERROR = 2
DEFAULT_MATCH_WINDOW_DAYS = 7.0
#: One day: absorbs a chart timezone offset or a bar-open/bar-close label
#: difference, while a trade displaced by more than a day is reported.
DEFAULT_TIME_TOLERANCE_SECONDS = 86400.0


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


def _iso(value: datetime) -> str:
    return _utc(value).isoformat()


def _decimal(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def _seconds(left: datetime, right: datetime) -> float:
    return (_utc(left) - _utc(right)).total_seconds()


def _trade_row(index: int, at: ReplayTrade, tv: TvTrade) -> dict[str, Any]:
    entry_delta = tv.entry_price - at.entry_price
    exit_delta = tv.exit_price - at.exit_price
    pnl_delta = (
        tv.profit - at.pnl if tv.profit is not None and at.pnl is not None else None
    )
    return {
        "index": index,
        "side": at.side,
        "at_entry_time": _iso(at.entry_time),
        "tv_entry_time": _iso(tv.entry_time),
        "entry_time_delta_seconds": _seconds(tv.entry_time, at.entry_time),
        "at_entry_price": _decimal(at.entry_price),
        "tv_entry_price": _decimal(tv.entry_price),
        "entry_price_delta": _decimal(entry_delta),
        "at_exit_time": _iso(at.exit_time),
        "tv_exit_time": _iso(tv.exit_time),
        "exit_time_delta_seconds": _seconds(tv.exit_time, at.exit_time),
        "at_exit_price": _decimal(at.exit_price),
        "tv_exit_price": _decimal(tv.exit_price),
        "exit_price_delta": _decimal(exit_delta),
        "at_quantity": _decimal(at.quantity),
        "tv_quantity": _decimal(tv.quantity),
        "at_pnl": _decimal(at.pnl),
        "tv_pnl": _decimal(tv.profit),
        "pnl_delta": _decimal(pnl_delta),
        "at_exit_reason": at.exit_reason,
        "notes": list(at.notes),
    }


def compare_trades(
    replay_result: ReplayResult,
    export: ExportTrades,
    *,
    tolerance: Decimal = Decimal(0),
    match_window_seconds: float = DEFAULT_MATCH_WINDOW_DAYS * 86400.0,
    time_tolerance_seconds: float = DEFAULT_TIME_TOLERANCE_SECONDS,
) -> dict[str, Any]:
    """Pair each AT trade with the nearest same-side export trade in the window."""
    at_trades = sorted(replay_result.trades, key=lambda trade: trade.entry_time)
    tv_trades = list(export.trades)
    used = [False] * len(tv_trades)
    matched: list[tuple[ReplayTrade, TvTrade]] = []
    missing: list[ReplayTrade] = []
    for at in at_trades:
        best: int | None = None
        best_delta: float | None = None
        for index, tv in enumerate(tv_trades):
            if used[index] or tv.side != at.side:
                continue
            delta = abs(_seconds(tv.entry_time, at.entry_time))
            if delta > match_window_seconds:
                continue
            if best_delta is None or delta < best_delta:
                best, best_delta = index, delta
        if best is None:
            missing.append(at)
            continue
        used[best] = True
        matched.append((at, tv_trades[best]))
    matched.sort(key=lambda pair: pair[0].entry_time)
    extra = [tv for index, tv in enumerate(tv_trades) if not used[index]]

    rows: list[dict[str, Any]] = []
    price_mismatches = 0
    time_mismatches = 0
    for index, (at, tv) in enumerate(matched, start=1):
        row = _trade_row(index, at, tv)
        price_mismatch = (
            abs(tv.entry_price - at.entry_price) > tolerance
            or abs(tv.exit_price - at.exit_price) > tolerance
        )
        time_mismatch = (
            abs(row["entry_time_delta_seconds"]) > time_tolerance_seconds
            or abs(row["exit_time_delta_seconds"]) > time_tolerance_seconds
        )
        row["price_mismatch"] = price_mismatch
        row["time_mismatch"] = time_mismatch
        price_mismatches += int(price_mismatch)
        time_mismatches += int(time_mismatch)
        rows.append(row)

    mismatches = len(missing) + len(extra) + price_mismatches + time_mismatches
    return {
        "report": REPORT,
        "rule": replay_result.rule,
        "symbol": replay_result.symbol,
        "at_trades": len(at_trades),
        "tv_trades": len(tv_trades),
        "matched": len(matched),
        "missing_in_export": len(missing),
        "extra_in_export": len(extra),
        "price_mismatches": price_mismatches,
        "time_mismatches": time_mismatches,
        "mismatches": mismatches,
        "tolerance": str(tolerance),
        "match_window_seconds": match_window_seconds,
        "time_tolerance_seconds": time_tolerance_seconds,
        "open_export_entries": export.open_entries,
        "at_open_positions_at_end": len(replay_result.open_positions),
        "trades": rows,
        "missing": [
            {
                "side": at.side,
                "entry_time": _iso(at.entry_time),
                "entry_price": _decimal(at.entry_price),
                "exit_time": _iso(at.exit_time),
                "exit_price": _decimal(at.exit_price),
                "exit_reason": at.exit_reason,
            }
            for at in missing
        ],
        "extra": [
            {
                "side": tv.side,
                "entry_time": _iso(tv.entry_time),
                "entry_price": _decimal(tv.entry_price),
                "exit_time": _iso(tv.exit_time),
                "exit_price": _decimal(tv.exit_price),
                "profit": _decimal(tv.profit),
            }
            for tv in extra
        ],
    }


def _print_report(report: dict[str, Any], *, quote_currency: str | None) -> None:
    print(
        f"AT {report['rule']} {report['symbol']}: {report['at_trades']} closed"
        f" trade(s), {report['at_open_positions_at_end']} open at the end"
    )
    currency = f" ({quote_currency})" if quote_currency else ""
    open_entries = report["open_export_entries"]
    suffix = f", {open_entries} open entry row(s) ignored" if open_entries else ""
    print(f"TradingView export: {report['tv_trades']} trade(s){currency}{suffix}")
    print(
        f"matched {report['matched']}, missing in export"
        f" {report['missing_in_export']}, extra in export"
        f" {report['extra_in_export']}, price mismatches"
        f" {report['price_mismatches']}, time mismatches"
        f" {report['time_mismatches']}"
    )
    for row in report["trades"]:
        suffix = f" ({', '.join(row['notes'])})" if row["notes"] else ""
        print(
            f"  #{row['index']} {row['side']}: entry Δ {row['entry_price_delta']}"
            f" exit Δ {row['exit_price_delta']} pnl Δ {row['pnl_delta']}"
            f" exit {row['at_exit_reason']}{suffix}"
        )
    if report["mismatches"]:
        print(f"RESULT: {report['mismatches']} mismatch(es)")
    else:
        print("RESULT: 0 mismatches")


def _decimal_arg(value: str) -> Decimal:
    try:
        parsed = Decimal(value)
    except InvalidOperation as error:
        raise argparse.ArgumentTypeError(f"not a decimal: {value!r}") from error
    if not parsed.is_finite() or parsed < 0:
        raise argparse.ArgumentTypeError("tolerance must be a finite non-negative")
    return parsed


def _non_negative(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"not a number: {value!r}") from error
    if not math.isfinite(parsed) or parsed < 0:
        raise argparse.ArgumentTypeError("value must be a finite non-negative")
    return parsed


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Compare a TradingView trade export with an AT replay."
    )
    parser.add_argument("--rule", required=True, choices=RULES)
    parser.add_argument("--symbol", required=True)
    parser.add_argument("--bars", required=True, help="bars CSV (bar-end, UTC)")
    parser.add_argument("--export", dest="export_path", required=True)
    parser.add_argument("--market", default=None, help="level_plan market")
    parser.add_argument("--budget", type=_decimal_arg, default=None)
    parser.add_argument(
        "--export-tz",
        default=None,
        help="timezone for export dates without an offset (IANA, UTC or +HH:MM)",
    )
    parser.add_argument("--tolerance", type=_decimal_arg, default=Decimal(0))
    parser.add_argument(
        "--match-window-days",
        type=_non_negative,
        default=DEFAULT_MATCH_WINDOW_DAYS,
        help="pair only trades whose entries are this close (default 7 days)",
    )
    parser.add_argument(
        "--time-tolerance-seconds",
        type=_non_negative,
        default=DEFAULT_TIME_TOLERANCE_SECONDS,
        help="entry/exit time difference counted as a time mismatch (default 1 day)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        match_window_seconds = args.match_window_days * 86400.0
        if not math.isfinite(match_window_seconds) or not math.isfinite(
            args.time_tolerance_seconds
        ):
            raise ValueError(
                "match window and time tolerance must be finite after "
                "conversion to seconds"
            )
        bars = read_bars_csv(args.bars)
        export = read_trades_csv(
            args.export_path,
            export_tz=(
                resolve_export_timezone(args.export_tz)
                if args.export_tz is not None
                else None
            ),
        )
        result = replay(
            args.rule,
            bars,
            symbol=args.symbol,
            market=args.market,
            budget=args.budget,
        )
        report = compare_trades(
            result,
            export,
            tolerance=args.tolerance,
            match_window_seconds=match_window_seconds,
            time_tolerance_seconds=args.time_tolerance_seconds,
        )
    except (BarCsvError, ExportFormatError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        print(json.dumps({"report": REPORT, "error": str(error)}, sort_keys=True))
        return EXIT_INPUT_ERROR
    report["bars"] = str(args.bars)
    report["export"] = str(args.export_path)
    _print_report(report, quote_currency=export.quote_currency)
    print(json.dumps(report, sort_keys=True, default=str))
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
