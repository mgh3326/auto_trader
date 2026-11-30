"""Persistence for record-only TradingView alert observations."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.tradingview_alert import TradingViewAlert, TradingViewAlertDuplicate
from app.schemas.tradingview_alert import TradingViewAlertPayload


async def insert_alert(
    db: AsyncSession, payload: TradingViewAlertPayload
) -> tuple[bool, datetime | None]:
    """Insert once by signal_id; append a receipt for every duplicate delivery."""
    statement = (
        insert(TradingViewAlert)
        .values(
            signal_id=payload.signal_id,
            strategy=payload.strategy,
            strategy_version=payload.strategy_version,
            symbol=payload.symbol,
            timeframe=payload.timeframe,
            bar_close=payload.bar_close,
            side=payload.side,
            price=payload.price,
            alert_fired_at=payload.alert_fired_at,
        )
        .on_conflict_do_nothing(constraint="uq_tradingview_alerts_signal_id")
        .returning(TradingViewAlert.received_at)
    )
    result = await db.execute(statement)
    received_at = result.scalar_one_or_none()
    inserted = received_at is not None
    if not inserted:
        duplicate_result = await db.execute(
            insert(TradingViewAlertDuplicate)
            .values(signal_id=payload.signal_id)
            .returning(TradingViewAlertDuplicate.received_at)
        )
        received_at = duplicate_result.scalar_one()
    await db.commit()
    return inserted, received_at


__all__ = ["insert_alert"]
