"""hk 7859: CI PostgreSQL check of the event direction reads.

Every row is written with explicit ``created_at``/``updated_at`` before the
cutoff: the server default is the wall clock at insert time, which is later than
the historical cutoffs used here, and the module (like ``non_price``) only
accepts rows that were written before the cutoff. Each scenario runs in one
transaction that is rolled back, so the rows never leak into other tests.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import text

from app.services.candidate_scoring import event_direction as ed

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

ET = ZoneInfo("America/New_York")
KR = ZoneInfo("Asia/Seoul")
US_CUTOFF = datetime(2026, 11, 30, 10, 0, tzinfo=ET)
KR_CUTOFF = datetime(2026, 11, 30, 10, 0, tzinfo=KR)


class _Rollback(Exception):
    pass


@asynccontextmanager
async def _isolated(db) -> AsyncIterator[None]:
    try:
        async with db.begin():
            yield
            raise _Rollback
    except _Rollback:
        pass


async def _event(
    db,
    *,
    category,
    market,
    event_date,
    symbol,
    source_event_id,
    status,
    created,
    raw,
    source="benzinga",
    received=None,
):
    return (
        await db.execute(
            text(
                """
                INSERT INTO public.market_events
                    (category, market, event_date, source, source_event_id,
                     symbol, status, first_received_at, published_at,
                     raw_payload_json, created_at, updated_at)
                VALUES (:category, :market, :event_date, :source, :source_id,
                        :symbol, :status, :received, NULL, CAST(:raw AS jsonb),
                        :created, :created)
                RETURNING id
                """
            ),
            {
                "category": category,
                "market": market,
                "event_date": event_date,
                "source": source,
                "source_id": source_event_id,
                "symbol": symbol,
                "status": status,
                "created": created,
                "received": received if received is not None else created,
                "raw": raw,
            },
        )
    ).scalar_one()


async def _value(db, *, event_id, metric, actual, forecast, previous, created):
    await db.execute(
        text(
            """
            INSERT INTO public.market_event_values
                (event_id, metric_name, period, actual, forecast, previous, unit,
                 created_at, updated_at)
            VALUES (:event_id, :metric, NULL, :actual, :forecast, :previous,
                    'USD', :created, :created)
            """
        ),
        {
            "event_id": event_id,
            "metric": metric,
            "actual": actual,
            "forecast": forecast,
            "previous": previous,
            "created": created,
        },
    )


async def test_us_analyst_rating_and_price_target(db_session):
    created = datetime(2026, 11, 25, 21, 0, tzinfo=UTC)
    async with _isolated(db_session):
        event_id = await _event(
            db_session,
            category="analyst_rating",
            market="us",
            event_date=date(2026, 11, 25),
            symbol="HK7859A",
            source_event_id="hk7859:rating:Hk7859A",
            status="released",
            created=created,
            raw='{"action_company": "Maintains", "action_pt": "Raises", '
            '"rating_prior": "Buy", "rating_current": "Buy", "time": "14:52:07"}',
        )
        await _value(
            db_session,
            event_id=event_id,
            metric="price_target",
            actual=Decimal("300"),
            forecast=None,
            previous=Decimal("260"),
            created=created,
        )
        result = await ed.event_direction(db_session, ["HK7859A"], "us", US_CUTOFF)
        value = result["HK7859A"]
        assert (value.direction, value.source) == (1, ed.SOURCE_BENZINGA_ANALYST)
        assert value.event_ref and value.event_ref.startswith("evt-")
        # The provider clock ("14:52:07" New York) is the observed time.
        assert value.observed_at == datetime(2026, 11, 25, 19, 52, 7, tzinfo=UTC)
        assert value.received_at == created


async def test_us_analyst_insight_reads_value_rows_for_an_uncovered_symbol(db_session):
    created = datetime(2026, 11, 27, 21, 0, tzinfo=UTC)
    async with _isolated(db_session):
        event_id = await _event(
            db_session,
            category="analyst_insight",
            market="us",
            event_date=date(2026, 11, 27),
            symbol="HK7918A",
            source_event_id="hk7918:insight:Hk7918A",
            status="released",
            created=created,
            # Raw says "Maintains"; the stored value row (hk 7917) wins.
            raw='{"action": "Maintains", "rating": "Buy", '
            '"analyst_insights": "narrative is never read"}',
        )
        for metric, text_value in (("action", "Downgrades"), ("rating", "Sell")):
            await db_session.execute(
                text(
                    """
                    INSERT INTO public.market_event_values
                        (event_id, metric_name, period, actual, unit, value_details,
                         created_at, updated_at)
                    VALUES (:event_id, :metric, NULL, NULL, NULL,
                            CAST(:details AS jsonb), :created, :created)
                    """
                ),
                {
                    "event_id": event_id,
                    "metric": metric,
                    "details": json.dumps({"value": text_value}),
                    "created": created,
                },
            )
        result = await ed.event_direction(db_session, ["HK7918A"], "us", US_CUTOFF)
        value = result["HK7918A"]
        assert (value.direction, value.source) == (-1, ed.SOURCE_BENZINGA_INSIGHT)
        assert value.event_ref and value.event_ref.startswith("evt-")
        assert value.received_at == created


async def test_us_row_received_after_the_cutoff_is_excluded(db_session):
    written = datetime(2026, 11, 27, 21, 0, tzinfo=UTC)
    late = datetime(2026, 11, 30, 16, 0, tzinfo=UTC)  # one hour after the cutoff
    async with _isolated(db_session):
        await _event(
            db_session,
            category="analyst_rating",
            market="us",
            event_date=date(2026, 11, 27),
            symbol="HK7859B",
            source_event_id="hk7859:rating:Hk7859B",
            status="released",
            created=written,
            received=late,
            raw='{"action_company": "Upgrades", "rating_prior": "Hold", '
            '"rating_current": "Buy"}',
        )
        result = await ed.event_direction(db_session, ["HK7859B"], "us", US_CUTOFF)
        assert result["HK7859B"].missing


async def test_us_earnings_beat_is_read_from_the_values(db_session):
    created = datetime(2026, 11, 27, 23, 0, tzinfo=UTC)
    async with _isolated(db_session):
        event_id = await _event(
            db_session,
            category="earnings",
            market="us",
            event_date=date(2026, 11, 27),
            symbol="HK7859C",
            source_event_id="hk7859:earnings:Hk7859C",
            status="released",
            created=created,
            raw='{"time": "amc"}',
        )
        await _value(
            db_session,
            event_id=event_id,
            metric="eps",
            actual=Decimal("2.10"),
            forecast=Decimal("2.00"),
            previous=None,
            created=created,
        )
        result = await ed.event_direction(db_session, ["HK7859C"], "us", US_CUTOFF)
        value = result["HK7859C"]
        assert (value.direction, value.source) == (1, "benzinga:earnings")


async def test_kr_goal_price_series_uses_the_same_broker(db_session):
    async with _isolated(db_session):
        for dedup, published, goal, received in (
            (
                "hk7859:naver:prev",
                "2026-11-20",
                "100000",
                datetime(2026, 11, 20, 8, 0, tzinfo=KR),
            ),
            (
                "hk7859:naver:current",
                "2026-11-27",
                "120000",
                datetime(2026, 11, 27, 8, 0, tzinfo=KR),
            ),
        ):
            await db_session.execute(
                text(
                    """
                    INSERT INTO public.research_reports
                        (dedup_key, report_type, source, analyst,
                         published_date, published_at_text, first_received_at,
                         symbol_candidates, created_at, updated_at)
                    VALUES (:dedup, 'equity_research', 'naver_research',
                            '미래에셋증권', :published_date, :published_text,
                            :received, CAST(:candidates AS jsonb),
                            :received, :received)
                    ON CONFLICT (dedup_key) DO NOTHING
                    """
                ),
                {
                    "dedup": dedup,
                    "published_date": date.fromisoformat(published),
                    "published_text": published,
                    "received": received.astimezone(UTC),
                    "candidates": (
                        '[{"symbol": "HK7859D", "market": "kr", '
                        '"source": "naver_research", "broker_code": '
                        f'"미래에셋증권", "goal_price": "{goal}"' + "}]"
                    ),
                },
            )
        # hk 8010: most stored reports carry a JSON null (not SQL NULL) in
        # symbol_candidates; jsonb_array_elements on that scalar failed the
        # whole KR scoring run. Such a row is simply not a candidate.
        await db_session.execute(
            text(
                """
                INSERT INTO public.research_reports
                    (dedup_key, report_type, source, analyst, published_date,
                     published_at_text, first_received_at, symbol_candidates,
                     created_at, updated_at)
                VALUES ('hk8010:naver:json-null', 'market_research',
                        'naver_research', '미래에셋증권', DATE '2026-11-27',
                        '2026-11-27', :received, 'null'::jsonb, :received,
                        :received)
                ON CONFLICT (dedup_key) DO NOTHING
                """
            ),
            {"received": datetime(2026, 11, 27, 8, 0, tzinfo=KR).astimezone(UTC)},
        )
        result = await ed.event_direction(db_session, ["HK7859D"], "kr", KR_CUTOFF)
        value = result["HK7859D"]
        assert (value.direction, value.source) == (1, ed.SOURCE_NAVER_ANALYST)
        assert value.event_ref and value.event_ref.startswith("rr-")


async def test_absent_toss_store_is_skipped(db_session):
    async with _isolated(db_session):
        result = await ed.event_direction(db_session, ["005930"], "kr", KR_CUTOFF)
        assert result["005930"].missing


async def test_toss_store_filters_late_receipt_and_ingestion_before_ranking(db_session):
    from app.models.toss_ai_signals import TossAISignal

    symbol = "HK7909"
    async with _isolated(db_session):
        for label, direction, observed_minutes, received_minutes, ingested_minutes in (
            ("available", "BUY", -30, -25, -20),
            ("late-receipt", "SELL", -10, 1, 3),
            ("late-ingestion", "SELL", -5, -2, 2),
        ):
            db_session.add(
                TossAISignal(
                    trace_id=f"hk7909-{label}",
                    symbol=symbol,
                    product_code=symbol,
                    base_date=KR_CUTOFF.date(),
                    signal_direction=direction,
                    observed_at=KR_CUTOFF + timedelta(minutes=observed_minutes),
                    first_received_at=KR_CUTOFF + timedelta(minutes=received_minutes),
                    ingested_at=KR_CUTOFF + timedelta(minutes=ingested_minutes),
                    source="toss_ai_capture",
                    keywords=[],
                    issue_payload={},
                    related_payload={},
                )
            )
        await db_session.flush()
        result = await ed.event_direction(db_session, [symbol], "kr", KR_CUTOFF)
        signal = result[symbol]
        assert (signal.direction, signal.source) == (1, ed.SOURCE_TOSS_AI)
        assert signal.event_ref == f"toss-ai:2026-11-30:{symbol}"
