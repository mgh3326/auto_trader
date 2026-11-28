"""hk 7195: a 9-decimal Alpaca crypto quantity round-trips exactly (DB-backed).

Runs in CI against the real PostgreSQL schema. On main the quantity and price
columns are ``Numeric(20, 8)``, so every assertion below fails there with the
rounded value (0.000698249 -> 0.00069825). The fill is the same shape as the
2026-11-29 paper sell that the ledger rounded.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from app.models.review import AlpacaPaperOrderLedger
from app.models.trading import InstrumentType
from app.services.alpaca_paper_ledger_service import AlpacaPaperLedgerService

pytestmark = [pytest.mark.asyncio]

_COID = "hk7195-qty-precision-sell"


@pytest_asyncio.fixture(autouse=True)
async def _clean_rows(db_session):
    await db_session.execute(
        delete(AlpacaPaperOrderLedger).where(
            AlpacaPaperOrderLedger.client_order_id == _COID
        )
    )
    await db_session.commit()
    yield
    await db_session.execute(
        delete(AlpacaPaperOrderLedger).where(
            AlpacaPaperOrderLedger.client_order_id == _COID
        )
    )
    await db_session.commit()


async def test_nine_decimal_crypto_quantities_round_trip_exactly(db_session):
    svc = AlpacaPaperLedgerService(db_session)
    claim = await svc.claim_submit(
        client_order_id=_COID,
        lifecycle_correlation_id=_COID,
        execution_symbol="BTC/USD",
        execution_venue="alpaca_paper_crypto",
        instrument_type=InstrumentType.crypto,
        side="sell",
        order_type="limit",
        time_in_force="gtc",
        requested_qty=Decimal("0.000698249"),
        requested_notional=None,
        requested_price=Decimal("65000.123456789"),
        currency="USD",
        preview_payload={"symbol": "BTC/USD", "side": "sell"},
    )
    assert claim.won is True

    await svc.record_submit(
        _COID,
        {
            "id": "hk7195-broker-order",
            "status": "filled",
            "filled_qty": "0.000698249",
            "filled_avg_price": "65000.123456789",
        },
    )
    await svc.record_close(_COID, qty_delta=Decimal("0.000698249"))

    db_session.expire_all()
    row = (
        await db_session.execute(
            select(AlpacaPaperOrderLedger).where(
                AlpacaPaperOrderLedger.client_order_id == _COID,
                AlpacaPaperOrderLedger.record_kind == "execution",
            )
        )
    ).scalar_one()

    assert row.requested_qty == Decimal("0.000698249")
    assert row.requested_price == Decimal("65000.123456789")
    assert row.filled_qty == Decimal("0.000698249")
    assert row.filled_avg_price == Decimal("65000.123456789")
    assert row.qty_delta == Decimal("0.000698249")
