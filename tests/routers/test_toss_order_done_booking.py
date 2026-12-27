"""hk 11172 — Toss finished events, with no broker or external database."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import JSON, MetaData, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.review import TossLiveOrderLedger

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.mark.parametrize("order_id", ["A", None])
async def test_order_scope_and_sweep(monkeypatch, order_id):
    from app.mcp_server.tooling import toss_live_ledger as ledger

    engine = create_async_engine(
        "sqlite+aiosqlite://",
        execution_options={"schema_translate_map": {"review": None}},
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    # Keep the real ORM queries. Only the SQLite DDL needs a portable JSON type.
    table = TossLiveOrderLedger.__table__.to_metadata(MetaData())
    for column in table.columns:
        if isinstance(column.type, JSONB):
            column.type = JSON()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(table.create)
        async with sessions() as db:
            for index, key in enumerate(("B", "A"), 1):
                db.add(
                    TossLiveOrderLedger(
                        id=index,
                        trade_date=datetime.now(UTC),
                        operation_kind="place",
                        market="kr",
                        symbol="005930",
                        side="buy",
                        order_type="limit",
                        client_order_id=key,
                        broker_order_id=key,
                        status="anomaly",
                        requires_manual_review=True,
                        last_reconcile_error={"status_code": 503},
                    )
                )
            await db.commit()

        repair = AsyncMock(return_value={})
        sweep = AsyncMock(return_value={"ran": True})
        one = AsyncMock(return_value={"action": "booked", "verdict": "filled"})
        monkeypatch.setattr(ledger, "_order_session_factory", lambda: sessions)
        monkeypatch.setattr(
            ledger, "_repair_terminal_toss_proposal_projections", repair
        )
        monkeypatch.setattr(ledger, "run_resting_rung_sweep", sweep)
        monkeypatch.setattr(ledger, "_reconcile_one_toss_row", one)
        monkeypatch.setattr(
            ledger.TossReadClient,
            "from_settings",
            lambda: SimpleNamespace(aclose=AsyncMock()),
        )
        monkeypatch.setattr(
            ledger.TossBatchEvidenceSource, "build", AsyncMock(return_value=None)
        )
        if order_id:
            result = await ledger.toss_reconcile_orders_impl(
                order_id=order_id, dry_run=False, rung_sweep=False, limit=1
            )
            sweep.assert_not_awaited()
        else:
            result = await ledger.toss_reconcile_orders_impl(dry_run=False)
            sweep.assert_awaited_once_with(dry_run=False)
        assert result["proposal_rung_sweep"] == {"ran": order_id is None}
        assert repair.await_args.kwargs["order_id"] == order_id
        expected = ["A"] if order_id else ["B", "A"]
        assert [
            call.args[0].broker_order_id for call in one.await_args_list
        ] == expected
        assert result["reopened"]["reopened"] == len(expected)
        async with sessions() as db:
            rows = await db.scalars(
                select(TossLiveOrderLedger).order_by(TossLiveOrderLedger.id)
            )
            assert [row.status for row in rows] == [
                "anomaly" if order_id else "accepted",
                "accepted",
            ]
    finally:
        await engine.dispose()
