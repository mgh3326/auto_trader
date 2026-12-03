"""CI PostgreSQL check of the real append-only migration and query path."""

import importlib.util
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.services.candidate_scoring.policy import load_policy
from app.services.candidate_scoring.ranking import Candidate, Observation
from app.services.candidate_scoring.runs import (
    append_run,
    read_run,
    read_run_page,
    top_candidates,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "alembic/versions/20261130_hk7457_candidate_scoring.py"
)


def _migrate(conn, direction="upgrade", path=_MIGRATION):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with Operations.context(MigrationContext.configure(conn)):
        getattr(module, direction)()


async def test_run_round_trip_and_append_only(db_session):
    cutoff = datetime(2026, 11, 30, tzinfo=UTC)
    observed = cutoff - timedelta(hours=1)
    candidates = [
        Candidate(
            symbol,
            {
                name: Observation(Decimal(value), observed, observed, "fixture")
                for name in (
                    "momentum",
                    "rsi",
                    "volatility",
                    "distance_to_support",
                    "turnover",
                    "earnings_distance",
                    "news_direction",
                )
            },
        )
        for symbol, value in (("A", 1), ("B", 2))
    ]
    policy = load_policy()
    async with db_session.begin():
        conn = await db_session.connection()
        await conn.run_sync(_migrate)
        run_id = await append_run(
            db_session,
            "us",
            cutoff,
            {"buy": candidates, "sell": candidates},
            policy,
            {
                "holdings": "snapshot_available",
                "holdings_oldest_observed_at": observed.isoformat(),
            },
        )
        run = await read_run(db_session, "us", run_id)
        assert run is not None
        assert run["run_id"] == str(run_id)
        assert run["cutoff_at"] == run["as_of"] == cutoff.isoformat()
        assert (run["market"], run["venue"], run["session"]) == ("us", "US", "closed")
        with pytest.raises(DBAPIError, match="cannot downgrade with stored"):
            # The migration runs on this connection directly, outside the ORM's
            # lazy begin_nested setup.
            async with conn.begin_nested():
                await conn.run_sync(_migrate, "downgrade")
        assert (await read_run(db_session, "us")) == run
        assert (await read_run(db_session, "kr", run_id)) is None
        assert (await read_run(db_session, None, run_id)) == run
        page = await read_run_page(db_session, "us", limit=1, offset=0)
        (summary,) = page["runs"]
        assert summary["run_id"] == run_id
        assert summary["board_counts"] == {
            "buy": 2,
            "sell": 2,
            "cash_raising": 0,
            "futures_close": 0,
            "futures_short": 0,
        }
        assert page["next_offset"] is None
        top = top_candidates(run, 1)
        assert top["buy"][0]["symbol"] == "B"
        assert top["sell"][0]["symbol"] == "A"
        assert (
            top["buy"][0]["factors"]["momentum"]["observation"]["first_observed_at"]
            == observed.isoformat()
        )
        for sql in (
            "UPDATE review.candidate_scoring_runs SET id = id WHERE false",
            "DELETE FROM review.candidate_scoring_runs WHERE false",
            "TRUNCATE review.candidate_scoring_runs",
        ):
            with pytest.raises(
                DBAPIError, match="candidate scoring runs are append-only"
            ):
                async with db_session.begin_nested():
                    await db_session.execute(text(sql))
        await db_session.rollback()


async def test_kr_momentum_uses_collection_clock_for_rows_without_us_receipt(
    db_session,
):
    from app.models.invest_momentum_event_snapshot import InvestMomentumEventSnapshot
    from app.services.candidate_scoring.inputs import _MOMENTUM

    cutoff = datetime(2040, 4, 3, 2, tzinfo=UTC)
    observed = cutoff - timedelta(minutes=5)
    async with db_session.begin():
        for symbol, collected in (("123451", observed), ("123452", cutoff)):
            db_session.add(
                InvestMomentumEventSnapshot(
                    symbol=symbol,
                    market="kr",
                    source="naver_stock",
                    surface="kr:naver:rise",
                    order_type="up",
                    rank=1,
                    snapshot_at=observed,
                    trading_date=observed.date(),
                    collected_at=collected,
                    created_at=observed,
                    updated_at=observed,
                )
            )
        await db_session.flush()
        symbols = (
            (
                await db_session.execute(
                    _MOMENTUM,
                    {
                        "market": "kr",
                        "floor": cutoff - timedelta(days=1),
                        "cutoff": cutoff,
                    },
                )
            )
            .scalars()
            .all()
        )
        assert symbols == ["123451"]
        await db_session.rollback()


async def test_schedule_uses_persisted_version_available_before_cutoff(db_session):
    from app.models.market_events import MarketEvent
    from app.services.candidate_scoring.non_price import add_non_price

    cutoff = datetime(2026, 11, 30, 18, tzinfo=UTC)
    observed = cutoff - timedelta(minutes=5)
    values = {"SCORING_KNOWN": {}, "SCORING_REVISED": {}}
    async with db_session.begin():
        for symbol, updated in zip(values, (observed, cutoff), strict=True):
            db_session.add(
                MarketEvent(
                    source="finnhub",
                    category="earnings",
                    market="us",
                    symbol=symbol,
                    event_date=cutoff.date() + timedelta(days=3),
                    status="scheduled",
                    created_at=observed,
                    updated_at=updated,
                )
            )
        for offset, status in enumerate(("released", "cancelled")):
            db_session.add(
                MarketEvent(
                    source="wisefn",
                    category="earnings",
                    market="us",
                    symbol="SCORING_KNOWN",
                    event_date=cutoff.date() + timedelta(days=offset),
                    status=status,
                    created_at=observed,
                    updated_at=observed,
                )
            )
        await db_session.flush()
        await add_non_price(db_session, "us", cutoff, values)
        known = values["SCORING_KNOWN"]["earnings_distance"]
        assert (known.value, known.event_at, known.first_observed_at) == (
            3,
            observed,
            observed,
        )
        assert "earnings_distance" not in values["SCORING_REVISED"]
        await db_session.rollback()


async def test_news_relevance_coverage_is_unknown_after_later_judgment(db_session):
    from app.models.news import NewsArticle
    from app.models.symbol_news_relevance import SymbolNewsRelevance
    from app.services.candidate_scoring.non_price import add_non_price

    cutoff = datetime(2026, 11, 30, 18, tzinfo=UTC)
    seen = cutoff - timedelta(hours=1)
    seen_naive = seen.replace(tzinfo=None)
    async with db_session.begin():
        article = NewsArticle(
            url="https://fixture.invalid/candidate-scoring-news",
            title="Scoring fixture",
            published_at=seen,
            first_received_at=seen,
            scraped_at=seen_naive,
            created_at=seen_naive,
        )
        db_session.add(article)
        await db_session.flush()
        link = SymbolNewsRelevance(
            article_id=article.id,
            market="crypto",
            symbol="KRW-TESTSCORING",
            feed_source="fixture",
            first_seen_at=seen_naive,
            created_at=seen_naive,
            updated_at=seen_naive,
            status="pending",
        )
        db_session.add(link)
        await db_session.flush()
        values = {link.symbol: {}}
        assert await add_non_price(db_session, "upbit", cutoff, values) == {
            link.symbol: 1
        }

        link.status = "confirmed"
        link.judged_at = cutoff.replace(tzinfo=None)
        link.updated_at = link.judged_at
        await db_session.flush()
        assert await add_non_price(db_session, "upbit", cutoff, values) == {
            link.symbol: None
        }
        assert values == {link.symbol: {}}
        await db_session.rollback()


async def test_binance_discovery_uses_closed_pre_cutoff_usdt_usdm_bars(db_session):
    from app.models.crypto_candles import CryptoCandle1d
    from app.models.crypto_instruments import CryptoInstrument
    from app.services.candidate_scoring.inputs import _binance_buy_symbols

    cutoff = datetime(2026, 11, 30, 6, tzinfo=UTC)
    known = cutoff - timedelta(hours=1)
    async with db_session.begin():
        for symbol, product, quote, observed, age in (
            ("SCORINGKNOWNUSDT", "usdm_futures", "USDT", known, 14),
            ("SCORINGFUTUREUSDT", "usdm_futures", "USDT", cutoff, 14),
            ("SCORINGSPOTUSDT", "spot", "USDT", known, 14),
            ("SCORINGOTHERUSDC", "usdm_futures", "USDC", known, 14),
        ):
            instrument = CryptoInstrument(
                venue="binance",
                product=product,
                venue_symbol=symbol,
                base_asset="SCORING",
                quote_asset=quote,
                created_at=known,
                updated_at=known,
            )
            db_session.add(instrument)
            await db_session.flush()
            db_session.add(
                CryptoCandle1d(
                    instrument_id=instrument.id,
                    time=cutoff.replace(hour=0) - timedelta(days=age),
                    open=100,
                    high=100,
                    low=100,
                    close=100,
                    base_volume=10,
                    quote_volume=1000,
                    is_closed=True,
                    source="fixture",
                    ingested_at=observed,
                    first_received_at=observed,
                )
            )
        await db_session.flush()
        assert await _binance_buy_symbols(db_session, cutoff) == ["SCORINGKNOWNUSDT"]
        await db_session.rollback()


async def test_us_asset_exclusion_ignores_master_written_at_cutoff(db_session):
    from app.models.us_symbol_universe import USSymbolUniverse
    from app.services.candidate_scoring.inputs import _asset_exclusions

    cutoff = datetime(2026, 11, 30, tzinfo=UTC)
    known = cutoff - timedelta(hours=1)
    async with db_session.begin():
        for symbol, updated in (("SCOREKNOWN", known), ("SCORELATE", cutoff)):
            db_session.add(
                USSymbolUniverse(
                    symbol=symbol,
                    exchange="NYSE",
                    security_type="ETF",
                    leverage_factor=-1,
                    created_at=known,
                    updated_at=updated,
                    toss_master_updated_at=updated,
                )
            )
        await db_session.flush()
        assert await _asset_exclusions(
            db_session, "us", {"SCOREKNOWN", "SCORELATE"}, cutoff
        ) == {"SCOREKNOWN": "leveraged_or_inverse_etf"}
        await db_session.rollback()


async def test_holdings_history_uses_observation_and_storage_cutoffs(db_session):
    from app.services.candidate_scoring.inputs import _BAD_HOLDINGS_REASONS, _HOLDINGS

    cutoff = datetime(2026, 12, 1, tzinfo=UTC)
    good = cutoff - timedelta(minutes=20)
    failure = cutoff - timedelta(minutes=10)
    account = "kis:kis_live:" + "d" * 64
    migration = _MIGRATION.with_name("20261201_hk7786_scoring_holdings.py")
    async with db_session.begin():
        connection = await db_session.connection()
        await connection.run_sync(_migrate)
        await connection.run_sync(_migrate, path=migration)
        # Include a legacy empty observation with no durable publication
        # evidence and a dedicated observation whose watermark is at cutoff.
        await db_session.execute(
            text("""
                INSERT INTO review.account_value_snapshots
                    (account, market, day, observed_at, created_at,
                     holdings, cash, reasons, fx)
                VALUES (:account, 'kr', '2026-12-01', :failure, :failure,
                        '[]', '{}', '[]', '{}')
            """),
            {"account": account, "failure": failure},
        )
        for observed, watermark, reasons in (
            (good, good, "[]"),
            (failure, failure, '["holdings_read_failed"]'),
            (failure, cutoff, "[]"),
            (cutoff, cutoff - timedelta(seconds=1), "[]"),
            (failure, None, "[]"),
        ):
            snapshot_id = (
                await db_session.execute(
                    text("""
                        INSERT INTO review.candidate_scoring_holdings
                        (broker, market, account, observed_at, created_at, holdings, cash, reasons)
                        VALUES ('kis', 'kr', :account, :observed, :observed,
                                '[]', '{}', CAST(:reasons AS jsonb))
                        RETURNING id
                    """),
                    {"account": account, "observed": observed, "reasons": reasons},
                )
            ).scalar_one()
            if watermark is not None:
                await db_session.execute(
                    text("""
                        INSERT INTO review.candidate_scoring_holdings_publications
                        (snapshot_id, published_at) VALUES (:id, :watermark)
                    """),
                    {"id": snapshot_id, "watermark": watermark},
                )
        rows = (
            await db_session.execute(
                _HOLDINGS,
                {
                    "cutoff": cutoff,
                    "bad_reasons": _BAD_HOLDINGS_REASONS,
                },
            )
        ).mappings()
        row = next(row for row in rows if row["account"] == account)
        assert row["reasons"] == ["holdings_read_failed"]
        assert row["last_good_snapshot_at"] == good
        assert row["observed_at"] == failure
        await db_session.rollback()
