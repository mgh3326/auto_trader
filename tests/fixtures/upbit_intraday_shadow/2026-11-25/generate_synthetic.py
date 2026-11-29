"""Generate invented 15-minute candles for the frozen shadow replay tests."""

from __future__ import annotations

import csv
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).parent
START = datetime(2026, 11, 22, 15, 0, tzinfo=UTC)
END = datetime(2026, 11, 25, 9, 15, tzinfo=UTC)
GAPS = {"KRW-BTC": {80}, "KRW-XRP": {150}, "KRW-SAHARA": {65, 66, 190}}
BASE = {"KRW-BTC": 100_000, "KRW-XRP": 100, "KRW-SAHARA": 0.5}


def close_at(market: str, local: datetime, previous: float) -> tuple[float, float]:
    label = local.astimezone(UTC) + timedelta(hours=9)
    md = label.strftime("%m-%d %H:%M")
    if market == "KRW-BTC" and md in {"11-25 10:30", "11-25 16:30"}:
        return (90_000 if md.endswith("10:30") else 80_000), 300_000_000
    if market == "KRW-XRP" and md == "11-25 10:30":
        return 90, 300_000_000
    if market == "KRW-XRP" and md == "11-25 17:30":
        return 110, 300_000_000
    if market == "KRW-SAHARA" and md in {"11-25 09:00", "11-25 09:15"}:
        return (0.4 if md.endswith("09:00") else 0.3), 6_000
    return previous, 40_000_000 if market != "KRW-SAHARA" else 1_000


def main() -> None:
    markets = ("KRW-BTC", "KRW-XRP", "KRW-SAHARA")
    counts: dict[str, int] = {}
    for market in markets:
        base = float(BASE[market])
        previous = base
        rows = []
        count = int((END - START).total_seconds() // 900) + 1
        for index in range(count):
            if index in GAPS[market]:
                continue
            opened = START + timedelta(minutes=15 * index)
            close, quote = close_at(market, opened, previous)
            spread = max(abs(previous) * 0.002, 0.01 if market == "KRW-SAHARA" else 1)
            high = max(previous, close) + spread
            low = max(0.0001, min(previous, close) - spread)
            volume = quote / max(close, 0.0001)
            rows.append(
                {
                    "time_utc": opened.strftime("%Y-%m-%dT%H:%M:%S"),
                    "open": f"{previous:.8f}",
                    "high": f"{high:.8f}",
                    "low": f"{low:.8f}",
                    "close": f"{close:.8f}",
                    "volume": f"{volume:.8f}",
                    "quote_volume": f"{quote:.8f}",
                }
            )
            previous = close
        with (ROOT / f"{market}.csv").open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(
                stream, fieldnames=rows[0].keys(), lineterminator="\n"
            )
            writer.writeheader()
            writer.writerows(rows)
        counts[market] = len(rows)
    (ROOT / "market_all.json").write_text(
        json.dumps(
            [
                {
                    "market": market,
                    "korean_name": f"테스트종목{index}",
                    "english_name": f"Synthetic {index}",
                    "market_event": {
                        "warning": False,
                        "caution": {
                            "PRICE_FLUCTUATIONS": False,
                            "TRADING_VOLUME_SOARING": market == "KRW-SAHARA",
                            "DEPOSIT_AMOUNT_SOARING": market == "KRW-SAHARA",
                            "GLOBAL_PRICE_DIFFERENCES": False,
                            "CONCENTRATION_OF_SMALL_ACCOUNTS": False,
                        },
                    },
                }
                for index, market in enumerate(markets, start=1)
            ],
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (ROOT / "meta.json").write_text(
        json.dumps(
            {
                "source": "synthetic generator; Upbit public endpoint shape only",
                "market_event_fetched_at": "2026-11-25T09:40:00Z",
                "window_utc": [START.isoformat(), END.isoformat()],
                "rows": counts,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
