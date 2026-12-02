"""CI-only PostgreSQL contract for KR program-trading observations (hk 8035).

Every test uses a far-future bizdate so reruns in a shared database never collide.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.services.kr_program_trading.rows import ProgramObservation, payload_digest
from app.services.kr_program_trading.store import insert_observations

RECEIVED = datetime(2026, 12, 2, 1, 0, tzinfo=UTC)


def _window() -> date:
    return date(2090, 1, 1) + timedelta(days=int(uuid4().hex[:6], 16) % 3000)


def _observation(bizdate: date, total_net: str) -> ProgramObservation:
    values = {
        "arb_buy_amount": Decimal("10"),
        "arb_sell_amount": Decimal("4"),
        "arb_net_amount": Decimal("6"),
        "nonarb_buy_amount": Decimal("3"),
        "nonarb_sell_amount": Decimal("1"),
        "nonarb_net_amount": Decimal("2"),
        "total_buy_amount": Decimal(total_net) + Decimal("5"),
        "total_sell_amount": Decimal("5"),
        "total_net_amount": Decimal(total_net),
    }
    digest = payload_digest(
        market="KOSPI",
        venue="KRX",
        bizdate=bizdate,
        period_type="DATE",
        time_bucket="",
        values=values,
    )
    return ProgramObservation(
        market="KOSPI",
        venue="KRX",
        bizdate=bizdate,
        period_type="DATE",
        time_bucket="",
        values=values,
        payload_sha256=digest,
    )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_revisions_are_append_only_and_return_to_a_value_is_recorded(
    db_session,
) -> None:
    day = _window()
    first = await insert_observations(
        db_session, [(_observation(day, "8"), RECEIVED)], batch_id="t-first"
    )
    assert first == {"inserted": 1, "unchanged": 0}
    again = await insert_observations(
        db_session, [(_observation(day, "8"), RECEIVED)], batch_id="t-same"
    )
    assert again == {"inserted": 0, "unchanged": 1}
    changed = await insert_observations(
        db_session, [(_observation(day, "9"), RECEIVED)], batch_id="t-revised"
    )
    assert changed == {"inserted": 1, "unchanged": 0}
    back = await insert_observations(
        db_session, [(_observation(day, "8"), RECEIVED)], batch_id="t-back"
    )
    assert back == {"inserted": 1, "unchanged": 0}
    seqs = (
        (
            await db_session.execute(
                text(
                    "SELECT revision_seq FROM public.kr_program_trading_observations "
                    "WHERE market='KOSPI' AND venue='KRX' AND bizdate=:d AND period_type='DATE' "
                    "AND time_bucket='' ORDER BY revision_seq"
                ),
                {"d": day},
            )
        )
        .scalars()
        .all()
    )
    assert list(seqs) == [1, 2, 3]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_update_delete_and_truncate_are_refused(db_session) -> None:
    day = _window()
    await insert_observations(
        db_session, [(_observation(day, "8"), RECEIVED)], batch_id="t-x"
    )
    with pytest.raises(DBAPIError, match="insert-only"):
        await db_session.execute(
            text(
                "UPDATE public.kr_program_trading_observations SET batch_id='x' WHERE bizdate=:d"
            ),
            {"d": day},
        )
    await db_session.rollback()
    # The rollback also removed the row, so insert it again before the DELETE probe.
    await insert_observations(
        db_session, [(_observation(day, "8"), RECEIVED)], batch_id="t-y"
    )
    with pytest.raises(DBAPIError, match="insert-only"):
        await db_session.execute(
            text("DELETE FROM public.kr_program_trading_observations WHERE bizdate=:d"),
            {"d": day},
        )
    await db_session.rollback()
    with pytest.raises(DBAPIError, match="insert-only"):
        await db_session.execute(
            text("TRUNCATE public.kr_program_trading_observations")
        )
    await db_session.rollback()
