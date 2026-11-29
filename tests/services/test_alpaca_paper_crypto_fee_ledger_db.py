"""hk 6890: crypto fee writes against the real ledger table; runs in CI."""

from __future__ import annotations

from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from app.models.review import AlpacaPaperOrderLedger
from app.models.trading import InstrumentType
from app.services.alpaca_paper_ledger_service import AlpacaPaperLedgerService

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

_PREFIX = "rob74-crypto-hk6890-"
_FILLED = Decimal("0.0007")
_FEE = Decimal("0.000001751")
_NET = Decimal("0.000698249")


@pytest_asyncio.fixture(autouse=True)
async def _clean_rows(db_session):
    statement = delete(AlpacaPaperOrderLedger).where(
        AlpacaPaperOrderLedger.client_order_id.startswith(_PREFIX)
    )
    await db_session.execute(statement)
    await db_session.commit()
    yield
    await db_session.execute(statement)
    await db_session.commit()


def _service(db_session) -> AlpacaPaperLedgerService:
    return AlpacaPaperLedgerService(db_session, account_mode="alpaca_paper_crypto")


async def _filled_order(
    service: AlpacaPaperLedgerService,
    name: str,
    *,
    status: str = "filled",
    broker_order_id: str | None = None,
) -> int:
    coid = f"{_PREFIX}{name}"
    await service.claim_submit(
        client_order_id=coid,
        execution_symbol="BTC/USD",
        execution_venue="alpaca_paper",
        instrument_type=InstrumentType.crypto,
        side="buy",
        order_type="market",
        time_in_force="gtc",
        requested_qty=_FILLED,
    )
    row = await service.record_submit(
        coid,
        {
            "id": broker_order_id or f"broker-{name}",
            "status": status,
            "filled_qty": str(_FILLED),
            "filled_avg_price": "64000",
        },
    )
    return row.id


async def _row(db_session, ledger_id: int) -> AlpacaPaperOrderLedger:
    return (
        await db_session.execute(
            select(AlpacaPaperOrderLedger)
            .where(AlpacaPaperOrderLedger.id == ledger_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def _candidate_ids(service, **query) -> list[int]:
    """This file's candidates only; the table may hold other tests' rows."""
    rows = await service.list_crypto_fee_candidates(limit=1000, **query)
    return [row.id for row in rows if row.client_order_id.startswith(_PREFIX)]


async def _book(service, ledger_id: int, name: str, **changes) -> str:
    values = {
        "broker_order_id": f"broker-{name}",
        "filled_qty": _FILLED,
        "fee_amount": _FEE,
        "fee_currency": "BTC",
        "net_received_qty": _NET,
        **changes,
    }
    return await service.record_crypto_fee(ledger_id, **values)


async def _pending(service, ledger_id: int, name: str, reason: str) -> str:
    return await service.record_crypto_fee_pending(
        ledger_id,
        broker_order_id=f"broker-{name}",
        filled_qty=_FILLED,
        reason=reason,
    )


async def test_pending_then_booked_and_never_overwritten(db_session):
    service = _service(db_session)
    ledger_id = await _filled_order(service, "once")

    # Reasons added by the hk 6784 migration are accepted by the table.
    for reason in ("fee_pending_eod", "fee_activity_unattributable"):
        assert await _pending(service, ledger_id, "once", reason) == "pending_recorded"
    assert (
        await _pending(service, ledger_id, "once", "fee_activity_unattributable")
        == "unchanged"
    )
    assert await _book(service, ledger_id, "once") == "booked"
    row = await _row(db_session, ledger_id)
    assert (row.fee_amount, row.fee_currency, row.net_received_qty) == (
        _FEE,
        "BTC",
        _NET,
    )
    assert row.fee_evidence_reason is None and row.reconciled_at is None
    booked_at = row.updated_at

    # A later pending write, or a different value, changes nothing.
    assert await _pending(service, ledger_id, "once", "fee_pending_eod") == "unchanged"
    assert await _book(service, ledger_id, "once") == "already_booked"
    other = Decimal("0.000001750")
    assert (
        await _book(
            service,
            ledger_id,
            "once",
            fee_amount=other,
            net_received_qty=_FILLED - other,
        )
        == "booked_fee_kept"
    )
    row = await _row(db_session, ledger_id)
    assert (row.fee_amount, row.fee_evidence_reason) == (_FEE, None)
    assert row.updated_at == booked_at

    # A status refresh of the same fill keeps the booked fee.
    await service.record_status(
        f"{_PREFIX}once",
        {"status": "filled", "filled_qty": str(_FILLED), "filled_avg_price": "64000"},
    )
    assert (await _row(db_session, ledger_id)).fee_amount == _FEE


async def test_a_stale_snapshot_writes_nothing(db_session):
    service = _service(db_session)
    ledger_id = await _filled_order(service, "stale")

    moved = Decimal("0.0006")
    assert (
        await _book(
            service, ledger_id, "stale", filled_qty=moved, net_received_qty=moved - _FEE
        )
        == "stale_snapshot"
    )
    assert (
        await _book(service, ledger_id, "stale", broker_order_id="another")
        == "stale_snapshot"
    )
    row = await _row(db_session, ledger_id)
    assert (row.fee_amount, row.net_received_qty) == (None, None)


async def test_candidates_page_past_unresolved_orders(db_session):
    service = _service(db_session)
    first = await _filled_order(service, "unresolved")
    second = await _filled_order(service, "resolvable")
    await _filled_order(service, "open", status="partially_filled")
    await _pending(service, first, "unresolved", "fee_activity_unattributable")

    page = await service.list_crypto_fee_candidates(after_id=first - 1, limit=1)
    assert [row.id for row in page] == [second]
    assert await _candidate_ids(service, after_id=first) == [second]
    assert await _candidate_ids(service) == [second]
    targeted = await service.list_crypto_fee_candidates(
        client_order_id=f"{_PREFIX}unresolved"
    )
    assert [row.id for row in targeted] == [first]

    # Booking removes the current candidate; targeted review can still recheck the retired row.
    assert await _book(service, second, "resolvable") == "booked"
    assert await _candidate_ids(service) == []


async def test_broker_order_id_count_includes_retired_rows(db_session):
    service = _service(db_session)
    first = await _filled_order(
        service, "duplicate-retired", broker_order_id="broker-shared"
    )
    await _filled_order(service, "duplicate-active", broker_order_id="broker-shared")
    await _pending(service, first, "shared", "fee_activity_unattributable")

    counts = await service.count_crypto_fee_orders_by_broker_order_id({"broker-shared"})

    assert counts == {"broker-shared": 2}


async def test_a_final_reconciled_order_can_still_receive_its_fee(db_session):
    service = _service(db_session)
    ledger_id = await _filled_order(service, "final")
    await service.record_final_reconcile(f"{_PREFIX}final")

    assert await _candidate_ids(service) == [ledger_id]
    assert await _book(service, ledger_id, "final") == "booked"
