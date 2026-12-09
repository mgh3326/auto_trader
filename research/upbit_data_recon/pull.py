"""Pull the public price references into ``DIR/pub`` (``python -m research.upbit_data_recon.pull --out DIR/pub``).

Upbit day (since 2026-01-01), 15m and 1m candles for the five KRW markets and
Binance USD-M 15m klines, funding history and 1h open interest for the matching
USDT perpetuals, all for 2026-11-16T00:00Z up to the fixed cut-off. GET only,
through the allow-list in ``public_http``; a manifest with sha256 per file is written.
"""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path

from . import fetch as F
from .load import MARKETS
from .public_http import make_fetch

START = datetime(2026, 11, 16, tzinfo=UTC)
END = datetime(2026, 12, 9, 5, 0, tzinfo=UTC)
DAY_HISTORY_START = datetime(2026, 1, 1, tzinfo=UTC)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    fx = make_fetch()
    manifest: dict[str, list[object]] = {}

    def keep(name: str, rows: list) -> None:
        manifest[name] = [len(rows), F.write_raw(args.out / f"{name}.json", rows)]

    for market in MARKETS:
        keep(
            f"{market}.1d",
            F.fetch_upbit_candles(fx, market, "1d", DAY_HISTORY_START, END)[0],
        )
        keep(f"{market}.15m", F.fetch_upbit_candles(fx, market, "15m", START, END)[0])
        keep(f"{market}.1m", F.fetch_upbit_candles(fx, market, "1m", START, END)[0])
        sym = market.replace("KRW-", "") + "USDT"
        keep(f"{sym}.bk15m", F.fetch_binance_klines(fx, sym, "15m", START, END)[0])
        keep(f"{sym}.funding", F.fetch_binance_funding(fx, sym, START, END)[0])
        keep(f"{sym}.oi1h", F.fetch_binance_open_interest(fx, sym, "1h", START, END)[0])
    (args.out / "manifest.json").write_text(
        json.dumps(manifest, indent=1, sort_keys=True)
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
