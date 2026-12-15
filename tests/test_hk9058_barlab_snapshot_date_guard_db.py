"""Database behavior tests for the hk 9058 snapshot-date guard."""

from datetime import timedelta
from decimal import Decimal

import pytest
import sqlalchemy as sa
from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError

from app.models.invest_screener_snapshot import InvestScreenerSnapshot


@pytest.mark.asyncio
async def test_snapshot_guard_allows_one_day_ahead_and_rejects_later_dates(db_session):
    allowed_symbol = "9058_GUARD_OK"
    rejected_symbol = "9058_GUARD_BAD"
    symbols = {allowed_symbol, rejected_symbol}
    await db_session.execute(
        delete(InvestScreenerSnapshot).where(InvestScreenerSnapshot.symbol.in_(symbols))
    )
    await db_session.commit()
    seoul_today = await db_session.scalar(
        sa.text("SELECT (now() AT TIME ZONE 'Asia/Seoul')::date")
    )
    assert seoul_today is not None

    try:
        db_session.add(
            InvestScreenerSnapshot(
                market="kr",
                symbol=allowed_symbol,
                snapshot_date=seoul_today + timedelta(days=1),
                latest_close=Decimal("1.000000"),
                closes_window=[1],
                source="kis",
            )
        )
        await db_session.commit()

        with pytest.raises(IntegrityError):
            await db_session.execute(
                sa.update(InvestScreenerSnapshot)
                .where(InvestScreenerSnapshot.symbol == allowed_symbol)
                .values(snapshot_date=seoul_today + timedelta(days=2))
            )
            await db_session.commit()
        await db_session.rollback()

        with pytest.raises(IntegrityError):
            db_session.add(
                InvestScreenerSnapshot(
                    market="kr",
                    symbol=rejected_symbol,
                    snapshot_date=seoul_today + timedelta(days=2),
                    latest_close=Decimal("1.000000"),
                    closes_window=[1],
                    source="kis",
                )
            )
            await db_session.commit()
        await db_session.rollback()
    finally:
        await db_session.rollback()
        await db_session.execute(
            delete(InvestScreenerSnapshot).where(
                InvestScreenerSnapshot.symbol.in_(symbols)
            )
        )
        await db_session.commit()
