"""Binance 실계좌 체결을 읽고, --commit에서만 체결 증거를 저장합니다."""

import argparse
import asyncio
import os
from datetime import UTC, datetime, timedelta

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.services.brokers.binance.live_fills.attribution import (
    attribute,
    load_pilot_orders,
)
from app.services.brokers.binance.live_fills.client import (
    BadSymbol,
    Feed,
    FillClient,
    records,
)
from app.services.brokers.binance.live_fills.collector import (
    collect_symbol,
    income_symbols,
    known_symbols,
    spot_symbols,
    token,
    usdm_retention_start,
)
from app.services.brokers.binance.live_fills.types import Product
from app.services.brokers.binance.live_fills.writer import insert_fills
from app.services.brokers.binance.usdm_live_pilot.config import PilotSettings
from app.services.brokers.binance.usdm_live_pilot.signing import ReadinessError

INVALID_RESPONSE = (ValueError, KeyError, OverflowError)


async def collect(
    client: FillClient,
    account: str,
    products: tuple[Product, ...],
    explicit: set[str],
    since: datetime,
    until: datetime,
    sessions: async_sessionmaker[AsyncSession] | None,
) -> int:
    failed = False
    for product in products:
        symbols = known_symbols(product, explicit)
        sources = ("계좌 잔액",) if product == "spot" else ("포지션", "손익 내역")
        for source in sources:
            try:
                if source == "계좌 잔액":
                    symbols.update(spot_symbols(await client.get(Feed.SPOT_ACCOUNT)))
                elif source == "포지션":
                    positions = records(await client.get(Feed.USD_POSITIONS))
                    symbols.update({token(row["symbol"]) for row in positions})
                else:
                    symbols.update(await income_symbols(client, since, until))
            except INVALID_RESPONSE:
                print(f"{product} {source} 종목 탐색 실패")
                failed = True

        for symbol in sorted(symbols):
            try:
                fills = await collect_symbol(
                    client, account, product, symbol, since, until
                )
                if sessions is not None and fills:
                    pilot = None
                    if product == "usdm":
                        pilot = await load_pilot_orders(sessions, account, symbol)
                    attributed = [attribute(fill, pilot) for fill in fills]
                    async with sessions.begin() as session:
                        await insert_fills(session, attributed)
            except (*INVALID_RESPONSE, SQLAlchemyError, OSError) as exc:
                if (
                    isinstance(exc, BadSymbol)
                    and product == "spot"
                    and symbol not in explicit
                ):
                    continue
                reason = (
                    str(exc) if isinstance(exc, ReadinessError) else type(exc).__name__
                )
                print(f"{product} {symbol} 수집 실패 ({reason})")
                failed = True
                continue
            print(f"{product} {symbol} 체결 {len(fills)}건")
    return int(failed)


async def run(
    settings: PilotSettings,
    products: tuple[Product, ...],
    symbols: set[str],
    since: datetime,
    until: datetime,
    commit: bool,
) -> int:
    key = settings.key.get_secret_value()
    secret = settings.secret.get_secret_value()
    if not key.strip() or not secret.strip():
        raise ReadinessError("credentials_missing")
    url = settings.database_url.get_secret_value() if settings.database_url else ""
    if commit and not url.startswith("postgresql+asyncpg://"):
        raise ReadinessError("postgresql_database_url_required")

    client = FillClient(key, secret)
    try:
        await client.verify_account(settings.fingerprint)
        if not commit:
            return await collect(
                client, settings.fingerprint, products, symbols, since, until, None
            )

        engine = create_async_engine(url)
        try:
            return await collect(
                client,
                settings.fingerprint,
                products,
                symbols,
                since,
                until,
                async_sessionmaker(engine),
            )
        finally:
            await engine.dispose()
    finally:
        await client.aclose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--product", choices=("spot", "usdm", "all"), default="all")
    parser.add_argument("--since", metavar="ISO")
    parser.add_argument("--symbols", nargs="+", default=[])
    parser.add_argument("--commit", action="store_true")
    args = parser.parse_args(argv)
    if os.environ.get("BINANCE_LIVE_FILLS_ENABLED") != "true":
        print("수집 거부 (BINANCE_LIVE_FILLS_ENABLED)")
        return 2

    now = datetime.now(UTC)
    try:
        since = (
            datetime.fromisoformat(args.since)
            if args.since
            else now - timedelta(days=1)
        )
        if (
            since.utcoffset() is None
            or not datetime(1970, 1, 1, tzinfo=UTC) <= since <= now
        ):
            raise ReadinessError("invalid_since")
        symbols = {token(symbol.upper()) for symbol in args.symbols}
        if args.product != "spot" and since < usdm_retention_start(now):
            raise ReadinessError("usdm_trade_history_outside_retention")
        settings = PilotSettings()
        products: tuple[Product, ...] = (
            ("spot", "usdm") if args.product == "all" else (args.product,)
        )
        return asyncio.run(run(settings, products, symbols, since, now, args.commit))
    except ValidationError:
        print("수집 거부 (Binance 키 또는 계좌 지문 설정 오류)")
    except (ValueError, SQLAlchemyError) as exc:
        reason = str(exc) if isinstance(exc, ReadinessError) else type(exc).__name__
        print(f"수집 거부 ({reason})")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
