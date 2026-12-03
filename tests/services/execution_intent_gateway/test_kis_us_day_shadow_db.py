"""CI-only verification of the migrated v4 journal."""

from datetime import datetime
from decimal import Decimal
from pathlib import Path
from runpy import run_path
from uuid import uuid4

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.db import engine
from app.models.execution_mandates import ExecutionAccountControl
from app.models.kis_us_day_shadow import KisUsDayShadowChild, KisUsDayShadowIntent
from app.models.strategy_sleeves import StrategySleeve, StrategySleeveVersion
from app.services.execution_intent_gateway.kis_us_day_shadow import KisUsDayShadowPath
from tests._run_owned_database import validate_run_owned_database_url
from tests.services.execution_intent_gateway.test_kis_us_day_shadow import (
    NOW,
    WINDOW,
    contracts,
)

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_i9_journal_replays_once_and_refuses_changed_payload() -> None:
    validate_run_owned_database_url(engine.url)
    async with engine.connect() as conn:
        transaction = await conn.begin()
        sessions = async_sessionmaker(
            bind=conn, expire_on_commit=False, join_transaction_mode="create_savepoint"
        )

        async def window_loader(_now: datetime):
            return WINDOW

        path = KisUsDayShadowPath(
            sessions, clock=lambda: NOW, window_loader=window_loader
        )
        try:
            async with sessions() as session:
                sleeve = StrategySleeve(
                    sleeve_key=f"day-{uuid4().hex}",
                    rule_id="shadow-test",
                    account_mode="kis_live",
                    market="equity_us",
                    currency="USD",
                    created_by="test",
                )
                session.add(sleeve)
                await session.flush()
                session.add(
                    StrategySleeveVersion(
                        sleeve_id=sleeve.id,
                        version=1,
                        state="shadow",
                        budget_cap=Decimal(300),
                        loss_limit=Decimal(20),
                        reason="test shadow admission",
                        set_by="test",
                    )
                )
                await session.commit()

            intent, mandate, child = contracts(sleeve.id)
            await path.store_mandate(mandate)
            await path.store_intent(intent)
            result = await path.handle(child)
            assert result.status == "shadowed"
            replay = await path.handle(child)
            assert replay.replayed is True
            assert replay.result == result.result
            assert (
                await path.handle(child.model_copy(update={"quantity": 2}))
            ).status == "conflict"
            assert await path.read(child.idempotency_key) == result
            async with sessions() as session:
                with pytest.raises(DBAPIError, match="append-only"):
                    await session.execute(
                        update(KisUsDayShadowChild)
                        .where(KisUsDayShadowChild.key == child.idempotency_key)
                        .values(status="refused")
                    )
                await session.rollback()
            async with sessions() as session:
                version = await session.scalar(
                    select(KisUsDayShadowIntent.terms).where(
                        KisUsDayShadowIntent.id == intent.intent_id
                    )
                )
                assert version is not None and version["schema_version"] == 4
            async with sessions() as session:
                with pytest.raises(DBAPIError, match="KIS US day shadow records exist"):
                    await session.execute(text(_downgrade_guard()))
        finally:
            await transaction.rollback()


def _downgrade_guard() -> str:
    path = (
        Path(__file__).resolve().parents[3]
        / "alembic/versions/20261130_hk7456_kis_us_day_shadow.py"
    )
    return str(run_path(str(path))["DOWNGRADE_GUARD"])


@pytest.mark.asyncio
async def test_i10_new_account_is_seeded_global_freeze() -> None:
    validate_run_owned_database_url(engine.url)
    async with engine.connect() as conn:
        mode = await conn.scalar(
            select(ExecutionAccountControl.mode).where(
                ExecutionAccountControl.account == "kis_live_us_day"
            )
        )
    assert mode == "GLOBAL_FREEZE"
