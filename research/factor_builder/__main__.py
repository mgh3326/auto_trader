"""Run the preregistered saved Quantus strategy against offline CSV extracts."""

import argparse
import csv
import json
from dataclasses import asdict
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path

from app.services.market_events.session_calendar import trading_sessions_in_range
from research.factor_builder import (
    KST,
    Factor,
    Membership,
    MetricObservation,
    PointInTime,
    Strategy,
    backtest,
)


def _strategy_inputs(directory: Path) -> PointInTime:
    with (directory / "members.csv").open(encoding="utf-8") as stream:
        members = [
            Membership(
                row["symbol"],
                datetime.fromisoformat(row["available_at"]),
                date.fromisoformat(row["list_date"]) if row["list_date"] else None,
                date.fromisoformat(row["delist_date"]) if row["delist_date"] else None,
            )
            for row in csv.DictReader(stream)
        ]
    with (directory / "per.csv").open(encoding="utf-8") as stream:
        observations = [
            MetricObservation(
                row["symbol"],
                "per",
                date.fromisoformat(row["snapshot_date"]),
                datetime.fromisoformat(row["available_at"]),
                float(row["per"]) if row["per"] else None,
            )
            for row in csv.DictReader(stream)
        ]
    return PointInTime(members, observations)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input_directory", type=Path)
    parser.add_argument(
        "--december-fallback",
        action="store_true",
        help="Use the preregistered December-only KRX membership proxy extract",
    )
    args = parser.parse_args()
    directory = args.input_directory
    start = date(2026, 12 if args.december_fallback else 10, 1)
    end = date(2026, 12, 8)
    sessions = trading_sessions_in_range("kr", start, end)
    closes: dict[date, dict[str, float]] = {}
    listed_shares: dict[tuple[date, str], Decimal] = {}
    with (directory / "closes.csv").open(encoding="utf-8") as stream:
        for row in csv.DictReader(stream):
            day = date.fromisoformat(row["session_date"])
            if start <= day <= end:
                prices = closes.setdefault(day, {})
                symbol = row["symbol"]
                if row["close_price"]:
                    prices[symbol] = float(row["close_price"])
                if shares := row.get("listed_shares"):
                    listed_shares[day, symbol] = Decimal(shares)

    missing = sorted(set(sessions) - closes.keys())
    if not sessions or missing:
        parser.exit(
            1,
            f"Incomplete XKRX close coverage: {len(missing)} of {len(sessions)} sessions missing.\n",
        )
    inputs = _strategy_inputs(directory)
    strategy = Strategy((Factor("per", "high"),))
    if args.december_fallback:
        ranked = inputs.rank(strategy, datetime.combine(sessions[0], time(9), KST))
        selected = ranked[: strategy.holding_count]
        if not selected:
            parser.exit(1, "No eligible securities in the December fallback.\n")
        for symbol in selected:
            series = {listed_shares.get((day, symbol)) for day in sessions}
            if None in series or len(series) != 1:
                parser.exit(
                    1,
                    f"Missing or changed listed shares for {symbol}. "
                    f"Eligible: {len(ranked)}, selected: {len(selected)}.\n",
                )
    try:
        result = backtest(strategy, inputs, {day: closes[day] for day in sessions})
    except ValueError as exc:
        parser.exit(1, f"{exc}\n")
    print(
        json.dumps(
            {
                "first_session": result.nav[0][0],
                "last_session": result.nav[-1][0],
                "sessions": len(result.nav),
                "net_return": result.nav[-1][1] - 1,
                "cagr": result.cagr,
                "mdd": result.max_drawdown,
                "turnover": result.turnover,
                "rebalances": [asdict(rebalance) for rebalance in result.rebalances],
            },
            indent=2,
            default=str,
        )
    )


if __name__ == "__main__":
    main()
