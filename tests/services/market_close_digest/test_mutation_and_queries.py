from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.services.market_close_digest.queries import merge_retro_pnl
from app.services.market_close_digest.service import run_market_close_digest
from app.services.market_close_digest.types import LedgerFill, RetroRow
from tests.services.market_close_digest.fakes import AC1_SESSION_DATE

pytestmark = pytest.mark.unit


def test_merge_retro_pnl_fills_gap_only() -> None:
    filled_at = datetime(2026, 8, 19, 20, 0, tzinfo=UTC)
    fill = LedgerFill(
        source="toss_live_order_ledger",
        broker="toss",
        symbol="AAPL",
        side="sell",
        qty=Decimal("1"),
        price=Decimal("220"),
        notional=Decimal("220"),
        pnl=None,
        pnl_pct=None,
        pnl_currency="USD",
        filled_at=filled_at,
        correlation_id="corr-a",
    )
    already = LedgerFill(
        source="toss_live_order_ledger",
        broker="toss",
        symbol="MSFT",
        side="sell",
        qty=Decimal("1"),
        price=Decimal("410"),
        notional=Decimal("410"),
        pnl=Decimal("-3.10"),
        pnl_pct=Decimal("-0.4"),
        pnl_currency="USD",
        filled_at=filled_at,
        correlation_id="corr-b",
    )
    retros = (
        RetroRow(
            symbol="AAPL",
            side="sell",
            realized_pnl=Decimal("12.30"),
            pnl_pct=Decimal("1.2"),
            pnl_currency="USD",
            correlation_id="corr-a",
            created_at=filled_at,
        ),
        RetroRow(
            symbol="MSFT",
            side="sell",
            realized_pnl=Decimal("99"),
            pnl_pct=Decimal("9"),
            pnl_currency="USD",
            correlation_id="corr-b",
            created_at=filled_at,
        ),
    )
    merged = merge_retro_pnl((fill, already), retros)
    assert merged[0].pnl == Decimal("12.30")
    assert merged[0].pnl_pct == Decimal("1.2")
    assert merged[1].pnl == Decimal("-3.10")


@pytest.mark.asyncio
async def test_sqlalchemy_digest_mutation_counter_is_zero(db_session) -> None:
    result = await run_market_close_digest(
        market="us",
        session_date=AC1_SESSION_DATE,
        session=db_session,
        send=False,
    )
    assert result.mutation_count == 0
    assert result.status in {"ok", "zero_fills"}
    assert result.sent is False


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["cancelled", "expired"])
async def test_kis_digest_counts_only_the_booked_portion_of_terminal_orders(status):
    from unittest.mock import AsyncMock, Mock

    from app.models.review import KISLiveOrderLedger
    from app.services.market_close_digest.queries import SqlAlchemyDigestSources

    filled_at = datetime(2026, 8, 19, 5, 0, tzinfo=UTC)
    row = KISLiveOrderLedger(
        symbol="047810",
        side="buy",
        status=status,
        filled_qty=Decimal("4"),
        avg_fill_price=Decimal("10"),
        quantity=Decimal("10"),
        amount=Decimal("100"),
        trade_date=filled_at,
        reconciled_at=filled_at + timedelta(days=1),
    )
    session = AsyncMock()
    session.scalars.return_value = Mock()
    session.scalars.return_value.all.return_value = [row]
    fills = await SqlAlchemyDigestSources(session)._kis_fills(
        filled_at, filled_at.replace(hour=6)
    )

    stmt = session.scalars.await_args.args[0]
    sql = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    assert "status IN ('cancelled', 'expired')" in sql
    assert "filled_qty > 0" in sql
    assert fills[0].qty == Decimal("4")
    assert fills[0].notional == Decimal("40")
    assert fills[0].filled_at == filled_at
    # The terminal arm uses the original session, independent of reconciled_at.
    terminal = sql.split("status IN ('cancelled', 'expired')", 1)[1]
    assert "trade_date >=" in terminal
    assert "reconciled_at >=" not in terminal


@pytest.mark.asyncio
async def test_live_digest_keeps_a_partly_filled_cancelled_upbit_order():
    from unittest.mock import AsyncMock, Mock

    from app.models.review import LiveOrderLedger
    from app.services.market_close_digest.queries import SqlAlchemyDigestSources

    placed_at = datetime(2026, 8, 19, 5, 0, tzinfo=UTC)
    row = LiveOrderLedger(
        broker="upbit",
        symbol="KRW-BTC",
        side="sell",
        status="cancelled",
        currency="KRW",
        filled_qty=Decimal("4"),
        avg_fill_price=Decimal("10"),
        quantity=Decimal("10"),
        amount=Decimal("100"),
        trade_date=placed_at,
        reconciled_at=placed_at + timedelta(days=1),
    )
    session = AsyncMock()
    session.scalars.return_value = Mock()
    session.scalars.return_value.all.return_value = [row]
    fills = await SqlAlchemyDigestSources(session)._live_fills(
        "crypto", placed_at, placed_at.replace(hour=6)
    )

    stmt = session.scalars.await_args.args[0]
    sql = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    arm = sql.split("status = 'cancelled'", 1)[1]
    assert "filled_qty > 0" in arm
    assert "trade_date >=" in arm
    assert "reconciled_at >=" not in arm
    assert "broker = 'upbit'" in sql
    assert (fills[0].qty, fills[0].notional) == (Decimal("4"), Decimal("40"))
    assert fills[0].filled_at == placed_at
