"""Preview or book Alpaca paper crypto fees in the order ledger (hk 6890).

Manual only: no scheduler. Never submits, cancels or changes an order.
Prerequisites: the app database, ``ALPACA_PAPER_CRYPTO_ENABLED`` with the
``clean`` paper profile credentials and both expected account suffixes. Preview
is the default; ``--commit`` writes through the ledger service.
"""

from __future__ import annotations

import argparse
import asyncio
import json


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    result.add_argument("--commit", action="store_true", help="write to the ledger")
    result.add_argument("--client-order-id", help="only this ledger order")
    result.add_argument(
        "--max-pages",
        type=int,
        default=100,
        help="activity pages to read (100 rows each) before giving up",
    )
    return result


async def run(
    *, commit: bool, client_order_id: str | None = None, max_pages: int = 100
) -> dict:
    from app.core.db import AsyncSessionLocal
    from app.services.alpaca_paper_account_modes import (
        ALPACA_PAPER_CRYPTO_ACCOUNT_MODE,
    )
    from app.services.alpaca_paper_crypto_fee_backfill import (
        AlpacaPaperCryptoFeeBackfill,
    )
    from app.services.alpaca_paper_ledger_service import AlpacaPaperLedgerService
    from app.services.brokers.alpaca.config import AlpacaPaperSettings
    from app.services.brokers.alpaca.service import AlpacaPaperBrokerService

    if not 1 <= max_pages <= 1000:
        raise ValueError("max-pages must be between 1 and 1000")
    settings = AlpacaPaperSettings.from_app_settings(profile="clean")
    # With both set, the broker service verifies the account before any read.
    if not (
        (settings.expected_account_id_suffix or "").strip()
        and (settings.expected_account_number_suffix or "").strip()
    ):
        raise ValueError("clean Alpaca expected account identity required")
    broker = AlpacaPaperBrokerService(settings=settings, profile="clean")
    async with AsyncSessionLocal() as db:
        ledger = AlpacaPaperLedgerService(
            db, account_mode=ALPACA_PAPER_CRYPTO_ACCOUNT_MODE
        )
        return await AlpacaPaperCryptoFeeBackfill(ledger, broker).run(
            commit=commit, client_order_id=client_order_id, max_pages=max_pages
        )


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        result = asyncio.run(
            run(
                commit=args.commit,
                client_order_id=args.client_order_id,
                max_pages=args.max_pages,
            )
        )
    except Exception as exc:  # never print transport or credential-bearing text
        print(json.dumps({"success": False, "error_class": type(exc).__name__}))
        return 2
    print(json.dumps(result, sort_keys=True))
    return int(any(item.get("write") == "failed" for item in result["items"]))


if __name__ == "__main__":
    raise SystemExit(main())
