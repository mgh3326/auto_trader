"""Run the actual auction DDL and reader on the CI-owned PostgreSQL database."""

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy.exc import DBAPIError

from app.services.research_candles.auction_observations import read_auction_observations
from scripts.export_market_data_schema import AUCTION_REVISION, AUCTION_TABLE, ROOT
from tests._research_public import amove_to_public

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_auction_migration_replay_guards_and_reader(db_session):
    migration = ScriptDirectory(str(ROOT / "alembic")).get_revision(AUCTION_REVISION)
    connection = await db_session.connection()

    def roundtrip(conn):
        with Operations.context(MigrationContext.configure(conn)):
            if sa.inspect(conn).has_table("kr_auction_observations", schema="research"):
                migration.module.downgrade()
            migration.module.upgrade()
            migration.module.downgrade()
            assert not sa.inspect(conn).has_table(
                "kr_auction_observations", schema="research"
            )
            migration.module.upgrade()

    await connection.run_sync(roundtrip)
    insert = sa.text(f"""
        INSERT INTO {AUCTION_TABLE} (
            symbol, session_date, phase, venue, source, tr_id, frame_sha256,
            provider_time_raw, provider_time_utc, first_received_at,
            expected_price, batch_id, field_reasons
        ) VALUES (
            '005385', DATE '2026-11-30', 'close_auction', 'KRX', 'KIS', 'H0STANC0',
            repeat('a', 64), '152950', TIMESTAMPTZ '2026-11-30 06:29:50+00',
            :received_at, 12345.67890001, :batch_id,
            '{{"expected_qty":"unverified_semantics","expected_change_pct":"absent",
              "best_bid_price":"absent","best_bid_qty":"absent",
              "best_ask_price":"absent","best_ask_qty":"absent"}}'
        )
        ON CONFLICT (symbol, session_date, phase, venue, tr_id, frame_sha256)
        DO NOTHING RETURNING first_received_at
    """)
    first_receipt = datetime(2026, 11, 30, 6, 29, 51, tzinfo=UTC)
    inserted = await db_session.execute(
        insert, {"received_at": first_receipt, "batch_id": "first"}
    )
    assert inserted.scalar_one() == first_receipt
    replay = await db_session.execute(
        insert,
        {
            "received_at": datetime(2026, 11, 30, 7, tzinfo=UTC),
            "batch_id": "replay",
        },
    )
    assert replay.scalar_one_or_none() is None

    # Every rejection runs inside an explicit connection-level SAVEPOINT.
    # ``AsyncSession.begin_nested()`` alone is lazy: it only creates the
    # SAVEPOINT when a session statement first touches the connection, so a
    # failure raised through ``connection.run_sync()`` would abort the outer
    # transaction with nothing to roll back to.
    for sql in (
        f"UPDATE {AUCTION_TABLE} SET batch_id = 'changed' WHERE false",
        f"DELETE FROM {AUCTION_TABLE} WHERE false",
        f"TRUNCATE {AUCTION_TABLE}",
    ):
        with pytest.raises(DBAPIError, match="is insert-only"):
            async with connection.begin_nested():
                await connection.execute(sa.text(sql))

    def downgrade(conn):
        with Operations.context(MigrationContext.configure(conn)):
            migration.module.downgrade()

    with pytest.raises(DBAPIError, match="Refusing to drop nonempty"):
        async with connection.begin_nested():
            await connection.run_sync(downgrade)

    # hk 8716: the reader reads public; move the table the migration created.
    await amove_to_public(connection, "kr_auction_observations", replace=True)
    series = await read_auction_observations(
        db_session, "005385", date(2026, 11, 30), "close_auction"
    )
    (row,) = series.observations
    assert series.last_before_end == row
    assert row.first_received_at == first_receipt
    assert row.batch_id == "first"
    assert row.expected_price == Decimal("12345.67890001")
    assert row.expected_qty is None

    guarded = sa.text("""
        INSERT INTO public.kr_auction_observations (
            symbol, session_date, phase, venue, source, tr_id, frame_sha256,
            provider_time_raw, first_received_at, batch_id, field_reasons
        ) VALUES (
            '005385', DATE '2026-11-30', 'close_auction', :venue, 'KIS', :tr_id,
            repeat('b', 64), '152951', :received_at, 'check',
            '{"provider_time_utc":"absent","expected_price":"absent",
              "expected_qty":"absent","expected_change_pct":"absent",
              "best_bid_price":"absent","best_bid_qty":"absent",
              "best_ask_price":"absent","best_ask_qty":"absent"}'
        )
    """)
    # The integrated feed's exchange is unverified, so H0UNANC0 is refused until
    # separate evidence exists; crossed venue/feed pairs are refused too.
    for venue, tr_id in (
        ("KRX", "H0UNANC0"),
        ("NXT", "H0UNANC0"),
        ("NXT", "H0STANC0"),
        ("KRX", "H0NXANC0"),
    ):
        with pytest.raises(DBAPIError, match="violates check constraint"):
            async with connection.begin_nested():
                await connection.execute(
                    guarded,
                    {"venue": venue, "tr_id": tr_id, "received_at": first_receipt},
                )
    accepted = await connection.execute(
        guarded,
        {"venue": "NXT", "tr_id": "H0NXANC0", "received_at": first_receipt},
    )
    assert accepted.rowcount == 1
