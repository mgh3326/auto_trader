"""Run the preregistered saved Quantus strategy against offline CSV extracts."""

import argparse
import csv
import json
from collections import defaultdict
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path

from research.factor_builder import (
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
    directory = parser.parse_args().input_directory

    closes: dict[date, dict[str, float]] = defaultdict(dict)
    with (directory / "closes.csv").open(encoding="utf-8") as stream:
        for row in csv.DictReader(stream):
            day = date.fromisoformat(row["session_date"])
            if date(2026, 10, 1) <= day <= date(2026, 12, 8):
                closes[day][row["symbol"]] = float(row["close_price"])
    inputs = _strategy_inputs(directory)
    result = backtest(Strategy((Factor("per", "high"),)), inputs, closes)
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
