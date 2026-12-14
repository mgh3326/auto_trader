"""hk 8716 against a throwaway PostgreSQL (CI only; every DDL is rolled back).

The legacy layout is built by the creator migrations (all still ``CREATE TABLE
research.<name>``), then the 8716 migration runs. The tests prove that
* the tables moved to ``public`` and a ``security_invoker`` view stays in ``research``;
* each Fillwire INSERT shape (fillwire@2becb9a) works through its compat view, and
  the insert-only guards still hold;
* the view carries the same privileges as the table, relation and column level;
* the downgrade restores the layout.
"""

from __future__ import annotations

import importlib.util
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

REPO = Path(__file__).resolve().parents[1]
VERSIONS = REPO / "alembic" / "versions"
MIGRATION = VERSIONS / "20261213_hk8716_research_public.py"

# Creator migrations, in dependency order. They still create research.<name>.
CREATORS = (
    "20261124_hk6148_futures_minutes.py",
    "20261126_hk6757_kr_auction_revisions.py",
    "20261129_hk7360_us_pfwd.py",
    "20261129_hk7406_tradingview_alerts.py",
    "20261130_hk7543_auction_obs.py",
    "20261201_hk7826_toss_flow_tables.py",
    "20261204_hk8231_kr_swing.py",
    "20261209_hk8600_kr_signals.py",
    "20261209_hk8601_kr_intraday.py",
)
# These two creators use a plain CREATE FUNCTION, so a leftover must go first.
PLAIN_FUNCTIONS = (
    "research.kr_auction_observations_reject_mutation()",
    "research.reject_toss_flow_mutation()",
)

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

T0 = datetime(2026, 12, 11, 7, 0, tzinfo=UTC)
SHA = "a" * 64


def _load(path: Path):
    spec = importlib.util.spec_from_file_location(f"hk8716_{path.stem}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MOVE = _load(MIGRATION)
NAMES = [name for name, _kind in MOVE.TABLES]


def _run(sync_connection, module, step: str) -> None:
    with Operations.context(MigrationContext.configure(sync_connection)):
        getattr(module, step)()


def _build_legacy(sync_connection) -> None:
    for name in NAMES:
        for schema in ("research", "public"):
            kind = sync_connection.execute(
                text(
                    "SELECT c.relkind::text FROM pg_class c JOIN pg_namespace n "
                    "ON n.oid = c.relnamespace "
                    "WHERE n.nspname = :s AND c.relname = :n"
                ),
                {"s": schema, "n": name},
            ).scalar()
            if kind == "v":
                sync_connection.execute(text(f"DROP VIEW {schema}.{name} CASCADE"))
            elif kind in ("r", "p"):
                sync_connection.execute(text(f"DROP TABLE {schema}.{name} CASCADE"))
    sync_connection.execute(text("CREATE SCHEMA IF NOT EXISTS research"))
    for function in PLAIN_FUNCTIONS:
        sync_connection.execute(text(f"DROP FUNCTION IF EXISTS {function} CASCADE"))
    for creator in CREATORS:
        _run(sync_connection, _load(VERSIONS / creator), "upgrade")
    # The minute table the auction-revision INSERT ... SELECT reads (hk 8715 layout).
    sync_connection.execute(text("DROP TABLE IF EXISTS research.kr_candles_1m CASCADE"))
    sync_connection.execute(
        text(
            "CREATE TABLE research.kr_candles_1m ("
            "time_utc timestamptz NOT NULL, symbol text NOT NULL, venue text NOT NULL, "
            "open numeric, high numeric, low numeric, close numeric, volume numeric, "
            "value numeric, retrieved_at timestamptz, batch_id text)"
        )
    )
    # Anything that re-materialised a public.<name> copy after the first pass —
    # the bootstrap's Base.metadata.create_all owns public.tradingview_* under
    # the new model shape — must go before the move's preflight check.
    for name in NAMES:
        sync_connection.execute(text(f"DROP TABLE IF EXISTS public.{name} CASCADE"))


@pytest_asyncio.fixture
async def moved():
    from app.core.db import engine
    from tests._run_owned_database import validate_run_owned_database_url

    validate_run_owned_database_url(engine.url)
    async with engine.connect() as connection:
        try:
            await connection.run_sync(_build_legacy)
            # Column privileges to PUBLIC: the view must carry them as well.
            await connection.execute(
                text(
                    "GRANT SELECT (id) ON research.toss_investor_ranking_snapshots TO PUBLIC"
                )
            )
            await connection.execute(
                text("GRANT SELECT, INSERT ON research.toss_sector_members TO PUBLIC")
            )
            await connection.run_sync(_run, MOVE, "upgrade")
            yield connection
        finally:
            await connection.rollback()


async def _relkind(connection, schema: str, name: str) -> str | None:
    return (
        await connection.execute(
            text(
                "SELECT c.relkind::text FROM pg_class c JOIN pg_namespace n "
                "ON n.oid = c.relnamespace WHERE n.nspname = :s AND c.relname = :n"
            ),
            {"s": schema, "n": name},
        )
    ).scalar()


async def test_tables_moved_and_views_left_behind(moved) -> None:
    for name in NAMES:
        assert await _relkind(moved, "public", name) == "r", name
        if name in MOVE.BRIDGED:
            # The named-constraint insert shape needs a real compat table.
            assert await _relkind(moved, "research", name) == "r", name
            continue
        assert await _relkind(moved, "research", name) == "v", name
        options = (
            await moved.execute(
                text(
                    "SELECT reloptions::text FROM pg_class WHERE oid = to_regclass(:n)"
                ),
                {"n": f"research.{name}"},
            )
        ).scalar()
        assert "security_invoker=true" in options, name
    # Triggers, constraints and the guard function followed the table.
    triggers = (
        await moved.execute(
            text(
                "SELECT count(*) FROM pg_trigger t WHERE t.tgrelid = "
                "'public.toss_investor_ranking_snapshots'::regclass AND NOT t.tgisinternal"
            )
        )
    ).scalar_one()
    assert triggers >= 1


async def test_view_privileges_equal_table_privileges(moved) -> None:
    relation_sql = """
        SELECT a.grantee::text, a.privilege_type, a.is_grantable
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        CROSS JOIN LATERAL aclexplode(c.relacl) a
        WHERE n.nspname = :schema AND c.relname = :name
          AND a.grantee <> c.relowner
          AND a.privilege_type IN ('SELECT', 'INSERT', 'UPDATE', 'DELETE')
    """
    column_sql = """
        SELECT at.attname::text, x.grantee::text, x.privilege_type, x.is_grantable
        FROM pg_attribute at
        JOIN pg_class c ON c.oid = at.attrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        CROSS JOIN LATERAL aclexplode(at.attacl) x
        WHERE n.nspname = :schema AND c.relname = :name
          AND at.attnum > 0 AND at.attacl IS NOT NULL
          AND x.privilege_type IN ('SELECT', 'INSERT', 'UPDATE')
    """
    seen_relation = seen_column = 0
    for name in NAMES:
        for sql in (relation_sql, column_sql):
            table = {
                tuple(row)
                for row in (
                    await moved.execute(text(sql), {"schema": "public", "name": name})
                ).all()
            }
            view = {
                tuple(row)
                for row in (
                    await moved.execute(text(sql), {"schema": "research", "name": name})
                ).all()
            }
            assert view == table, (name, sql[:40])
            if sql is relation_sql:
                seen_relation += len(table)
            else:
                seen_column += len(table)
    # The PUBLIC grants above guarantee that this comparison is not vacuous.
    assert seen_relation >= 2
    assert seen_column >= 1


async def test_fillwire_toss_investor_shape(moved) -> None:
    snapshot_sql = text(
        "INSERT INTO research.toss_investor_ranking_snapshots "
        "(market, investor, side, ranked_at, first_received_at, provisional, "
        "row_count, source) VALUES (:market, :investor, :side, :ranked_at, "
        ":received, :provisional, :row_count, :source) "
        "ON CONFLICT DO NOTHING RETURNING id"
    )
    params = {
        "market": "KR",
        "investor": "foreign",
        "side": "buy",
        "ranked_at": T0,
        "received": T0 + timedelta(seconds=3),
        "provisional": True,
        "row_count": 2,
        "source": "toss_openapi",
    }
    snapshot_id = (await moved.execute(snapshot_sql, params)).scalar_one()
    assert (await moved.execute(snapshot_sql, params)).first() is None  # conflict
    rows = json.dumps(
        [
            {
                "rank": 1,
                "symbol": "005930",
                "amount_krw": "123456789",
                "currency": "KRW",
            },
            {"rank": 2, "symbol": "000660", "amount_krw": "5", "currency": "KRW"},
        ]
    )
    await moved.execute(
        text(
            "INSERT INTO research.toss_investor_ranking_rows "
            "(snapshot_id, rank, symbol, amount_krw, currency) "
            "SELECT CAST(:sid AS bigint), rank, symbol, amount_krw, currency "
            "FROM jsonb_to_recordset(CAST(:rows AS jsonb)) "
            "AS r(rank int, symbol text, amount_krw numeric, currency text)"
        ),
        {"sid": snapshot_id, "rows": rows},
    )
    count = (
        await moved.execute(
            text("SELECT count(*) FROM public.toss_investor_ranking_rows")
        )
    ).scalar_one()
    assert count == 2
    # Reading through the old name sees the same rows.
    through_view = (
        await moved.execute(
            text("SELECT count(*) FROM research.toss_investor_ranking_rows")
        )
    ).scalar_one()
    assert through_view == 2


async def test_fillwire_toss_sector_tree_shape(moved) -> None:
    version_sql = text(
        "INSERT INTO research.toss_sector_tree_versions (fetched_at, content_sha256) "
        "VALUES (:fetched, :sha) ON CONFLICT DO NOTHING RETURNING id"
    )
    version_id = (
        await moved.execute(version_sql, {"fetched": T0, "sha": SHA})
    ).scalar_one()
    assert (
        await moved.execute(version_sql, {"fetched": T0, "sha": SHA})
    ).first() is None
    # Parent and child in one statement: the self-referencing foreign key.
    sectors = json.dumps(
        [
            {"sector_id": "S1", "name": "Tech", "parent_id": None, "level": 0},
            {"sector_id": "S2", "name": "Chips", "parent_id": "S1", "level": 1},
        ]
    )
    await moved.execute(
        text(
            "INSERT INTO research.toss_sectors "
            "(version_id, sector_id, name, parent_id, level) "
            "SELECT CAST(:vid AS bigint), sector_id, name, parent_id, level "
            "FROM jsonb_to_recordset(CAST(:rows AS jsonb)) "
            "AS r(sector_id text, name text, parent_id text, level smallint)"
        ),
        {"vid": version_id, "rows": sectors},
    )
    members = json.dumps([{"sector_id": "S2", "symbols": ["000660", "005930"]}])
    await moved.execute(
        text(
            "INSERT INTO research.toss_sector_members (version_id, sector_id, symbol) "
            "SELECT CAST(:vid AS bigint), r.sector_id, s.symbol "
            "FROM jsonb_to_recordset(CAST(:rows AS jsonb)) "
            "AS r(sector_id text, symbols jsonb) "
            "CROSS JOIN LATERAL jsonb_array_elements_text(r.symbols) AS s(symbol)"
        ),
        {"vid": version_id, "rows": members},
    )
    assert (
        await moved.execute(text("SELECT count(*) FROM public.toss_sector_members"))
    ).scalar_one() == 2


async def test_fillwire_toss_sector_ranking_shape(moved) -> None:
    latest_sql = text(
        "SELECT content_sha256, first_received_at "
        "FROM research.toss_sector_ranking_snapshots "
        "WHERE market = :market AND ranking_type = :kind AND duration = :duration "
        "ORDER BY first_received_at DESC, id DESC LIMIT 1"
    )
    key = {"market": "KR", "kind": "TOP_GAINERS", "duration": "1d"}
    assert (await moved.execute(latest_sql, key)).first() is None
    snapshot_id = (
        await moved.execute(
            text(
                "INSERT INTO research.toss_sector_ranking_snapshots "
                "(market, ranking_type, duration, provider_time, provider_time_reason, "
                "first_received_at, content_sha256, source) VALUES "
                "(:market, :kind, :duration, NULL, 'not_provided', :received, :sha, "
                "'toss_openapi') RETURNING id"
            ),
            {**key, "received": T0, "sha": SHA},
        )
    ).scalar_one()
    rows = json.dumps(
        [
            {
                "rank": 1,
                "sector_id": "S1",
                "name": "Tech",
                "change_rate": "1.25",
                "trading_amount": None,
                "market_cap": "100",
                "currency": "KRW",
            }
        ]
    )
    await moved.execute(
        text(
            "INSERT INTO research.toss_sector_ranking_rows "
            "(snapshot_id, rank, sector_id, name, change_rate, trading_amount, "
            "market_cap, currency) "
            "SELECT CAST(:sid AS bigint), rank, sector_id, name, change_rate, "
            "trading_amount, market_cap, currency "
            "FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS r(rank int, "
            "sector_id text, name text, change_rate numeric, trading_amount numeric, "
            "market_cap numeric, currency text)"
        ),
        {"sid": snapshot_id, "rows": rows},
    )
    latest = (await moved.execute(latest_sql, key)).one()
    assert latest.content_sha256 == SHA


async def test_fillwire_auction_observation_shape(moved) -> None:
    sql = text(
        "INSERT INTO research.kr_auction_observations (symbol, session_date, phase, "
        "venue, source, tr_id, frame_sha256, provider_time_raw, provider_time_utc, "
        "first_received_at, expected_price, expected_qty, expected_change_pct, "
        "best_bid_price, best_bid_qty, best_ask_price, best_ask_qty, batch_id, "
        "field_reasons) VALUES (:symbol, :day, 'open_auction', 'KRX', 'KIS', "
        "'H0STANC0', :sha, '085950', :provider, :received, 70000, 10, 1.5, 69900, 5, "
        "70100, 6, 'b1', CAST(:reasons AS jsonb)) "
        "ON CONFLICT (symbol, session_date, phase, venue, tr_id, frame_sha256) "
        "DO NOTHING"
    )
    params = {
        "symbol": "005930",
        "day": date(2026, 12, 11),
        "sha": SHA,
        "provider": T0,
        "received": T0 + timedelta(seconds=1),
        "reasons": "{}",
    }
    first = await moved.execute(sql, params)
    assert first.rowcount == 1
    replay = await moved.execute(sql, {**params, "received": T0 + timedelta(hours=1)})
    assert replay.rowcount == 0
    kept = (
        await moved.execute(
            text("SELECT first_received_at FROM public.kr_auction_observations")
        )
    ).scalar_one()
    assert kept == T0 + timedelta(seconds=1)
    # The insert-only trigger travelled with the table.
    with pytest.raises(DBAPIError):
        async with moved.begin_nested():
            await moved.execute(text("DELETE FROM research.kr_auction_observations"))


async def test_fillwire_auction_minute_revision_shape(moved) -> None:
    bar = {"t": T0, "s": "005930", "v": "KRX"}
    await moved.execute(
        text(
            "INSERT INTO research.kr_candles_1m (time_utc, symbol, venue, open, high, "
            "low, close, volume, value, retrieved_at, batch_id) VALUES "
            "(:t, :s, :v, 1, 1, 1, 1, 1, 1, :retrieved, 'live-1')"
        ),
        {**bar, "retrieved": T0 + timedelta(minutes=1)},
    )
    sql = text(
        "INSERT INTO research.kr_auction_minute_revisions (time_utc, symbol, venue, "
        "open, high, low, close, volume, value, revised_at) "
        "SELECT time_utc, symbol, venue, CAST(:o AS numeric), CAST(:h AS numeric), "
        "CAST(:l AS numeric), CAST(:c AS numeric), CAST(:vol AS numeric), "
        "CAST(:val AS numeric), :revised "
        "FROM research.kr_candles_1m "
        "WHERE (time_utc, symbol, venue) = (:t, :s, :v) AND retrieved_at < :revised "
        "AND batch_id NOT ILIKE '%backfill%' AND batch_id NOT ILIKE 'promote-%' "
        "ON CONFLICT (time_utc, symbol, venue) DO NOTHING"
    )
    params = {
        **bar,
        "o": "2",
        "h": "2",
        "l": "2",
        "c": "2",
        "vol": "3",
        "val": "6",
        "revised": T0 + timedelta(minutes=5),
    }
    assert (await moved.execute(sql, params)).rowcount == 1
    assert (await moved.execute(sql, params)).rowcount == 0
    assert (
        await moved.execute(
            text("SELECT count(*) FROM public.kr_auction_minute_revisions")
        )
    ).scalar_one() == 1


async def test_futures_ingest_shape(moved) -> None:
    sql = text(
        "INSERT INTO research.kr_futures_candles_1m (time_utc, symbol, product, "
        "contract_month, roll_state, session_segment, session_date, source, open, "
        "high, low, close, volume, retrieved_at, batch_id) VALUES (:t, 'MF200.2612', "
        "'MF200', '2612', 'front', 'FUT_DAY', :day, 'KIS', 1, 1, 1, 1, 1, :received, "
        "'b') ON CONFLICT (time_utc, symbol) DO NOTHING"
    )
    params = {"t": T0, "day": date(2026, 12, 11), "received": T0}
    assert (await moved.execute(sql, params)).rowcount == 1
    assert (
        await moved.execute(sql, {**params, "received": T0 + timedelta(hours=1)})
    ).rowcount == 0
    kept = (
        await moved.execute(
            text("SELECT retrieved_at FROM public.kr_futures_candles_1m")
        )
    ).scalar_one()
    assert kept == T0


async def test_previous_image_named_conflict_insert(moved) -> None:
    # The pre-move image writes research.tradingview_alerts with ON CONFLICT
    # ON CONSTRAINT; the bridged compat table must keep that shape working.
    alert = (
        "INSERT INTO research.tradingview_alerts "
        "(signal_id, strategy, strategy_version, symbol, timeframe, bar_close, "
        "side, price, alert_fired_at) "
        "VALUES (:sig, 'x', 'v1', 'BTCUSDT', '4h', :t, 'buy', 1, :t) "
        "ON CONFLICT ON CONSTRAINT uq_tradingview_alerts_signal_id "
        "DO NOTHING RETURNING received_at"
    )
    first = (
        await moved.execute(text(alert), {"sig": "s-prev", "t": T0})
    ).scalar_one_or_none()
    assert first is not None
    # The bridge forwarded it: public holds the row, research kept its own copy
    # so the old image's dedup and rollback reads still see it.
    assert (
        await moved.execute(text("SELECT count(*) FROM public.tradingview_alerts"))
    ).scalar_one() == 1
    assert (
        await moved.execute(text("SELECT count(*) FROM research.tradingview_alerts"))
    ).scalar_one() == 1
    # A duplicate delivery reports zero inserted rows — the writer's
    # inserted/duplicate branch keeps working.
    assert (
        await moved.execute(text(alert), {"sig": "s-prev", "t": T0})
    ).scalar_one_or_none() is None
    # A signal the new image already recorded reports as duplicate too: the
    # bridge hits the public conflict and the row is not stored in research.
    await moved.execute(
        text(
            "INSERT INTO public.tradingview_alerts (signal_id, strategy, "
            "strategy_version, symbol, timeframe, bar_close, side, price, "
            "alert_fired_at) VALUES ('s-new', 'x', 'v1', 'BTCUSDT', '4h', :t, "
            "'buy', 1, :t)"
        ),
        {"t": T0},
    )
    assert (
        await moved.execute(text(alert), {"sig": "s-new", "t": T0})
    ).scalar_one_or_none() is None
    assert (
        await moved.execute(
            text(
                "SELECT count(*) FROM research.tradingview_alerts "
                "WHERE signal_id = 's-new'"
            )
        )
    ).scalar_one() == 0
    # The receipt insert the writer issues on the duplicate path still lands.
    await moved.execute(
        text(
            "INSERT INTO research.tradingview_alert_duplicates (signal_id) "
            "VALUES ('s-prev')"
        )
    )
    assert (
        await moved.execute(
            text(
                "SELECT count(*) FROM public.tradingview_alert_duplicates "
                "WHERE signal_id = 's-prev'"
            )
        )
    ).scalar_one() == 1


async def test_reader_and_app_views_read_the_moved_rows(moved) -> None:
    await moved.execute(
        text(
            "INSERT INTO public.tradingview_alerts (signal_id, strategy, "
            "strategy_version, symbol, timeframe, bar_close, side, price, "
            "alert_fired_at) VALUES ('s1', 'x', 'v1', 'BTCUSDT', '4h', :t, 'buy', 1, :t)"
        ),
        {"t": T0},
    )
    assert (
        await moved.execute(text("SELECT count(*) FROM public.tradingview_alerts"))
    ).scalar_one() == 1
    # Its compat object is the bridged table, not a view over public.
    assert (
        await moved.execute(text("SELECT count(*) FROM research.tradingview_alerts"))
    ).scalar_one() == 0
    # The reader names stay selectable even with no rows.
    for name in (
        "kr_signal_definitions",
        "kr_signal_runs",
        "kr_signal_events",
        "kr_signal_provisional",
        "kr_swing_signals",
        "kr_swing_outcomes",
    ):
        await moved.execute(text(f"SELECT * FROM research.{name} LIMIT 1"))


async def test_downgrade_restores_the_layout(moved) -> None:
    await moved.run_sync(_run, MOVE, "downgrade")
    for name in NAMES:
        assert await _relkind(moved, "research", name) == "r", name
        assert await _relkind(moved, "public", name) is None, name
    # The data path works again under the old name.
    await moved.execute(
        text(
            "INSERT INTO research.toss_sector_tree_versions (fetched_at, content_sha256) "
            "VALUES (:t, :sha)"
        ),
        {"t": T0, "sha": SHA},
    )
