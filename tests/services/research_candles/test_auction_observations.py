from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, Mock

import pytest
from alembic.script import ScriptDirectory
from sqlalchemy.dialects import postgresql

from app.services.research_candles.auction_observations import (
    AuctionPhase,
    read_auction_observations,
)
from scripts.export_market_data_schema import (
    AUCTION_REVISION,
    AUCTION_TABLE,
    ROOT,
    build_snapshot,
    offline_sql,
)

pytestmark = pytest.mark.unit
DAY = date(2026, 11, 30)


def test_migration_shape_and_mutation_guards():
    directory = ScriptDirectory(str(ROOT / "alembic"))
    migration = directory.get_revision(AUCTION_REVISION).module
    assert migration.revision in {rev.revision for rev in directory.walk_revisions()}
    assert len(migration.revision) <= 32
    upgrade = offline_sql(migration)
    downgrade = offline_sql(Mock(upgrade=migration.downgrade))
    table = build_snapshot()[AUCTION_TABLE]
    assert table["keys"] == [
        {
            "kind": "primary_key",
            "columns": [
                "symbol",
                "session_date",
                "phase",
                "venue",
                "tr_id",
                "frame_sha256",
            ],
        }
    ]
    for name in migration.OPTIONAL_FIELDS:
        assert table["columns"][name]["nullable"]
        assert f"jsonb_typeof(field_reasons->'{name}') = 'string'" in upgrade
    assert table["columns"]["expected_price"]["type"] == "numeric"
    assert table["columns"]["first_received_at"] == {
        "type": "timestamp with time zone",
        "nullable": False,
    }
    assert f"BEFORE UPDATE OR DELETE OR TRUNCATE ON {AUCTION_TABLE}" in upgrade
    assert "FOR EACH STATEMENT" in upgrade
    assert "ENABLE ALWAYS TRIGGER" in upgrade
    assert "rolname = 'at_app'" in upgrade
    assert "rolname = 'at_marketdata_writer'" in upgrade
    assert f"GRANT SELECT ON TABLE {AUCTION_TABLE} TO at_app;" in upgrade
    assert (
        f"GRANT SELECT, INSERT ON TABLE {AUCTION_TABLE} TO at_marketdata_writer;"
        in upgrade
    )
    # Only the two venue/feed pairs the contract proves are storable; the
    # integrated feed's exchange is unverified, so H0UNANC0 is refused.
    assert (
        "CHECK ((tr_id = 'H0STANC0' AND venue = 'KRX')\n"
        "                OR (tr_id = 'H0NXANC0' AND venue = 'NXT'))" in upgrade
    )
    assert "H0UNANC0" not in upgrade
    # hk 7488's grant replay cannot reach this table, so this revision repeats
    # the warning the writer contract keys its recovery on.
    assert (
        "RAISE WARNING 'Market-data grants skipped: at_marketdata_writer is absent'"
        in upgrade
    )
    assert f"LOCK TABLE {AUCTION_TABLE} IN ACCESS EXCLUSIVE MODE" in downgrade
    assert downgrade.index("RAISE EXCEPTION") < downgrade.index(
        f"DROP TABLE {AUCTION_TABLE}"
    )
    assert downgrade.index(f"DROP TABLE {AUCTION_TABLE}") < downgrade.index(
        "DROP FUNCTION"
    )


def observation(received_at, phase, *, venue="KRX", provider_time=None, tr_id=None):
    return {
        "symbol": "005385",
        "session_date": DAY,
        "phase": phase,
        "venue": venue,
        "source": "KIS",
        "tr_id": tr_id or ("H0STANC0" if venue == "KRX" else "H0NXANC0"),
        "frame_sha256": "a" * 64,
        "provider_time_raw": "152950",
        "provider_time_utc": provider_time,
        "first_received_at": received_at,
        "expected_price": Decimal("12345.67890001"),
        "expected_qty": None,
        "expected_change_pct": Decimal("-0.13"),
        "best_bid_price": None,
        "best_bid_qty": None,
        "best_ask_price": None,
        "best_ask_qty": None,
        "batch_id": "sample",
        "field_reasons": {"expected_qty": "unverified_semantics"},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("phase", "end", "minutes"),
    [
        ("open_auction", datetime(2026, 11, 30, 0, tzinfo=UTC), 30),
        ("close_auction", datetime(2026, 11, 30, 6, 30, tzinfo=UTC), 10),
    ],
)
async def test_reader_uses_first_receipt_and_excludes_auction_end(
    phase: AuctionPhase, end: datetime, minutes: int
):
    start = end - timedelta(minutes=minutes)
    visible = end - timedelta(seconds=4)
    rows = [
        observation(start - timedelta(seconds=1), phase),
        observation(start, phase, provider_time=start),
        observation(visible, phase),
        observation(end - timedelta(seconds=3), phase, provider_time=end),
        observation(end - timedelta(seconds=2), phase, venue="NXT"),
        observation(end, phase),
        observation(end + timedelta(seconds=1), phase, provider_time=visible),
    ]
    session = AsyncMock()
    session.execute.return_value = Mock(mappings=lambda: rows)

    series = await read_auction_observations(session, "005385", DAY, phase)

    query, params = session.execute.await_args.args
    sql = str(query.compile(dialect=postgresql.dialect()))
    assert "FROM research.kr_auction_observations" in sql
    assert "ORDER BY first_received_at" in sql
    assert params == {"symbol": "005385", "session_date": DAY, "phase": phase}
    assert len(series.observations) == len(rows)
    assert series.last_before_end == series.observations[2]
    assert series.last_before_end.first_received_at == visible
    assert series.last_before_end.expected_price == Decimal("12345.67890001")
    assert series.last_before_end.expected_qty is None
    assert (
        series.last_before_end.field_reasons["expected_qty"] == "unverified_semantics"
    )


@pytest.mark.asyncio
async def test_reader_ignores_krx_venue_rows_from_unproven_feeds():
    end = datetime(2026, 11, 30, 6, 30, tzinfo=UTC)
    rows = [
        observation(end - timedelta(minutes=2), "close_auction"),
        observation(end - timedelta(seconds=30), "close_auction", tr_id="H0UNANC0"),
    ]
    session = AsyncMock()
    session.execute.return_value = Mock(mappings=lambda: rows)

    series = await read_auction_observations(session, "005385", DAY, "close_auction")

    assert len(series.observations) == len(rows)
    assert series.last_before_end == series.observations[0]
    assert series.last_before_end.tr_id == "H0STANC0"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("day", "phase"), [(DAY, "other"), (date(2026, 11, 29), "close_auction")]
)
async def test_reader_returns_no_cutoff_without_an_auction(
    day: date, phase: AuctionPhase
):
    row = observation(datetime(2026, 11, 30, 6, 29, tzinfo=UTC), phase)
    row["session_date"] = day
    session = AsyncMock()
    session.execute.return_value = Mock(mappings=lambda: [row])
    series = await read_auction_observations(session, "005385", day, phase)
    assert len(series.observations) == 1
    assert series.last_before_end is None
