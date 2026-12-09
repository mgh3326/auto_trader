"""CI-only PostgreSQL verification of the screener's as-of input selection."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.services.kr_screener.catalog import PRESETS
from app.services.kr_screener.evaluation import evaluate
from app.services.kr_screener.inputs import load_inputs


@pytest.mark.integration
@pytest.mark.asyncio
async def test_late_arrivals_and_revisions_are_excluded_before_selecting_latest(
    db_session,
):
    day = date(2090, 1, 5)
    cutoff = datetime(2090, 1, 6, tzinfo=UTC)
    before = cutoff - timedelta(hours=1)
    after = cutoff + timedelta(hours=1)
    for symbol, known in (("999991", before), ("999992", after)):
        await db_session.execute(
            text("""
            INSERT INTO public.kr_symbol_universe
                (symbol, name, exchange, security_type, nxt_eligible, is_active, created_at, updated_at)
            VALUES (:symbol, 'PIT test', 'KOSPI', 'STOCK', false, true, :known, :known)
        """),
            {"symbol": symbol, "known": known},
        )
    for observed, updated, per in (
        (day - timedelta(days=1), before, 5),
        (day, cutoff, 30),
        (day + timedelta(days=1), before, 60),
    ):
        await db_session.execute(
            text("""
            INSERT INTO public.market_valuation_snapshots
                (symbol, market, source, snapshot_date, per, roe, created_at, computed_at, updated_at)
            VALUES ('999991', 'kr', 'naver_finance', :day, :per, 20, :known, :known, :updated)
        """),
            {"day": observed, "per": per, "known": before, "updated": updated},
        )
    await db_session.execute(
        text("""
        INSERT INTO public.krx_official_daily
            (symbol, session_date, market, market_cap, source, first_received_at)
        VALUES ('999991', :day, 'kospi', 1000000, 'krx_open_api', :known)
    """),
        {"day": day, "known": before},
    )
    preset = PRESETS["low_per_high_roe"]
    result = await load_inputs(db_session, day, cutoff, (preset,))
    assert "999992" not in result.universe
    assert result.universe["999991"]["per"] == Decimal("5")
    assert result.basis["market_valuation_snapshots"] == before.isoformat()
    assert evaluate(preset, result.universe).decisions["999991"].status == "passed"
    await db_session.rollback()
