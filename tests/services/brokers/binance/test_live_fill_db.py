"""CI-only round trip through the production migration, writer and reader."""

from dataclasses import replace
from decimal import Decimal

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import engine
from app.services.brokers.binance.live_fills.collector import parse_fill
from app.services.brokers.binance.live_fills.reader import list_fills
from app.services.brokers.binance.live_fills.writer import insert_fills
from tests._run_owned_database import validate_run_owned_database_url
from tests.services.brokers.binance.test_live_fill_migration import load_migration
from tests.services.brokers.binance.test_live_fills import ACCOUNT, TIME, spot_trade

validate_run_owned_database_url(engine.url)
pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_live_fill_postgres_round_trip():
    migration = load_migration()
    async with engine.connect() as conn, conn.begin() as transaction:
        await conn.execute(text("CREATE SCHEMA IF NOT EXISTS review"))

        def apply(sync_conn):
            with Operations.context(MigrationContext.configure(sync_conn)):
                migration.upgrade()

        await conn.run_sync(apply)
        fill = replace(
            parse_fill(spot_trade(), ACCOUNT, "spot", "BTCUSDT", TIME),
            origin="manual",
        )
        async with AsyncSession(bind=conn) as session:
            await insert_fills(session, [fill])
            await insert_fills(session, [replace(fill, price=Decimal("1"))])
            assert await list_fills(session, "spot", "BTCUSDT", TIME, "manual") == [
                fill
            ]
            assert await list_fills(session, origin="p4") == []
            for mutation in (
                "UPDATE review.binance_live_fills SET price = 2",
                "DELETE FROM review.binance_live_fills",
                "TRUNCATE review.binance_live_fills",
            ):
                with pytest.raises(DBAPIError) as error:
                    async with session.begin_nested():
                        await session.execute(text(mutation))
                assert getattr(error.value.orig, "sqlstate", None) == "23001"

        def downgrade(sync_conn):
            with Operations.context(MigrationContext.configure(sync_conn)):
                migration.downgrade()

        with pytest.raises(DBAPIError) as error:
            async with conn.begin_nested():
                await conn.run_sync(downgrade)
        assert getattr(error.value.orig, "sqlstate", None) == "23001"
        await transaction.rollback()
