"""CI PostgreSQL proof that ``scan_receipts`` does not depend on its plan (hk 8674).

hk 8674 adds receipt-time indexes. The scan must return the same rows and the
same digests whether the planner scans the heap or uses those indexes, for late
commits, backfill/promote batches and the window edges.
"""

import hashlib
from datetime import UTC, datetime, timedelta
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.candidate_scoring.changes import scan_receipts
from tests.services.candidate_scoring.test_runs_db import _migrate
from tests.test_hk6145_session_minutes_migration_db import conn  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_VERSIONS = Path(__file__).resolve().parents[3] / "alembic/versions"
_MIGRATION_PATH = _VERSIONS / "20261211_hk8674_receipt_indexes.py"
_REGISTRY_MIGRATION = _VERSIONS / "20261130_hk7454_registry.py"

FLOOR = datetime(2026, 11, 30, 0, 30, tzinfo=UTC)
SINCE = datetime(2026, 11, 30, 1, 0, tzinfo=UTC)
CUTOFF = datetime(2026, 11, 30, 1, 5, tzinfo=UTC)

_BAR = """
    INSERT INTO public.kr_candles_1m (
        time, session_date_kst, symbol, venue, session_segment, source,
        open, high, low, close, volume, value, retrieved_at, batch_id
    ) VALUES (:bar, '2026-11-30', :symbol, 'KRX', 'KRX_REGULAR', 'KIS',
              1, 1, 1, 1, 1, 1, :received, :batch)
"""
_EVENT = """
    INSERT INTO public.market_events
        (category, market, event_date, source, source_event_id, symbol, symbols,
         first_received_at)
    VALUES ('earnings', :market, '2026-11-30', 'fixture', :event_id, :symbol,
            :symbols, :received)
"""


def _digest(*stamps: datetime) -> str:
    # Same text the query hashes: extract(epoch ...)::text is numeric with six
    # fractional digits (whole seconds here).
    return hashlib.md5(  # noqa: S324 - mirrors the production digest, not security
        ",".join(f"{int(stamp.timestamp())}.000000" for stamp in stamps).encode()
    ).hexdigest()


async def _seed(db: AsyncSession) -> None:
    second = timedelta(seconds=1)
    minute = timedelta(minutes=1)
    old_bar = SINCE - timedelta(days=30)
    bars = [
        # (bar time, symbol, retrieved_at, batch)
        (SINCE - 40 * minute, "HK8674A", FLOOR, "fixture"),  # floor edge: in
        (SINCE - 41 * minute, "HK8674A", FLOOR - second, "fixture"),  # just before
        (SINCE - 20 * minute, "HK8674A", SINCE - minute, "fixture"),  # prior
        (SINCE - 19 * minute, "HK8674A", SINCE, "fixture"),  # since edge: new
        (SINCE - 18 * minute, "HK8674A", CUTOFF - second, "fixture"),  # new
        (SINCE - 17 * minute, "HK8674A", CUTOFF, "fixture"),  # cutoff edge: out
        # Backfill/promote batches keep an old bar time with a fresh receipt;
        # they are receipts like any other (no batch filter in the query).
        (old_bar, "HK8674A", FLOOR + 10 * minute, "backfill-fixture"),
        (old_bar + minute, "HK8674A", FLOOR + 20 * minute, "promote-fixture"),
        # Late commit: the bar is inside the window but was received long before.
        (SINCE - 10 * minute, "HK8674A", FLOOR - 5 * minute, "fixture"),
        (SINCE - 30 * minute, "HK8674B", SINCE - 2 * minute, "fixture"),  # prior only
        (SINCE - 29 * minute, "HK8674C", FLOOR - 3 * minute, "fixture"),  # absent
    ]
    for bar, symbol, received, batch in bars:
        await db.execute(
            text(_BAR),
            {"bar": bar, "symbol": symbol, "received": received, "batch": batch},
        )
    events = [
        ("kr", "e:prior", "HK8674EV", None, FLOOR + minute),
        ("kr", "e:new", None, ["HK8674A"], SINCE + minute),
        ("us", "e:other-market", "HK8674A", None, SINCE + minute),
        ("kr", "e:before-floor", "HK8674EV", None, FLOOR - second),
        ("kr", "e:revised", "HK8674A", None, FLOOR - timedelta(days=1)),
    ]
    for market, event_id, symbol, symbols, received in events:
        await db.execute(
            text(_EVENT),
            {
                "market": market,
                "event_id": event_id,
                "symbol": symbol,
                "symbols": symbols,
                "received": received,
            },
        )
    await db.execute(
        text("""
        INSERT INTO public.market_event_revisions
            (source, category, market, source_event_id, revision_seq, content_hash,
             observed_at, provider_updated_at)
        VALUES ('fixture', 'earnings', 'kr', 'e:revised', 2, 'fixture', :seen, :seen),
               ('fixture', 'earnings', 'kr', 'e:revised', 3, 'fixture', :out, :out)
    """),
        {"seen": SINCE + 2 * minute, "out": CUTOFF},
    )


async def _scan(db: AsyncSession) -> dict[str, dict[str, tuple]]:
    result: dict[str, dict[str, tuple]] = {}
    async for name, _aliases, rows in scan_receipts(
        db, "kr", {"HK8674A", "HK8674B", "HK8674C", "HK8674EV"}, FLOOR, CUTOFF, SINCE
    ):
        result[name] = {
            row["symbol"]: (
                row["last_received_at"],
                row["new_receipt"],
                row["prior_digest"],
            )
            for row in rows
        }
    return result


async def test_scan_receipts_is_identical_for_heap_and_index_plans(conn):  # noqa: F811
    if not await conn.scalar(
        text("SELECT to_regclass('public.operator_watchlist_history')")
    ):
        await conn.run_sync(_migrate, path=_REGISTRY_MIGRATION)
    spec = spec_from_file_location("hk8674_db", _MIGRATION_PATH)
    assert spec and spec.loader
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)

    minute = timedelta(minutes=1)
    expected = {
        "public.kr_candles_1m": {
            "HK8674A": (
                CUTOFF - timedelta(seconds=1),
                True,
                _digest(
                    FLOOR, FLOOR + 10 * minute, FLOOR + 20 * minute, SINCE - minute
                ),
            ),
            "HK8674B": (SINCE - 2 * minute, False, _digest(SINCE - 2 * minute)),
        },
        "public.market_events": {
            "HK8674EV": (FLOOR + minute, False, _digest(FLOOR + minute)),
            "HK8674A": (SINCE + minute, True, None),
        },
        "public.market_event_revisions": {
            "HK8674A": (SINCE + 2 * minute, True, None),
        },
    }

    async with AsyncSession(bind=conn) as db:
        await _seed(db)

        planner = ("enable_indexscan", "enable_bitmapscan", "enable_indexonlyscan")
        for setting in planner:
            await db.execute(text(f"SET LOCAL {setting} = off"))
        heap = await _scan(db)
        for setting in planner:
            await db.execute(text(f"SET LOCAL {setting} = on"))

        await db.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_kr_candles_1m_retrieved_at ON public.kr_candles_1m (retrieved_at)"
            )
        )
        for index in migration.INDEXES:
            if index.table in {
                "market_events",
                "market_event_revisions",
            }:
                await db.execute(
                    text(
                        f"CREATE INDEX IF NOT EXISTS {index.name} "
                        f"ON {index.qualified_table} ({index.columns})"
                    )
                )
        await db.execute(text("ANALYZE public.kr_candles_1m"))
        await db.execute(text("SET LOCAL enable_seqscan = off"))
        indexed = await _scan(db)

    for scanned in (heap, indexed):
        for source, symbols in expected.items():
            assert scanned[source] == symbols, source
    assert heap == indexed
