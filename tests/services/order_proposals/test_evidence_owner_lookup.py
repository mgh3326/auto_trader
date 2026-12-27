"""Order-id ownership rules for proposal-rung evidence convergence."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.mcp_server.tooling import live_order_ledger, toss_live_ledger
from app.models.order_proposals import OrderProposal, OrderProposalRung
from app.services.order_proposals.service import OrderProposalsService

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 28, 1, 0, tzinfo=UTC)


class _SqliteSession:
    """Runs the service's real statements on in-memory SQLite (no server)."""

    def __init__(self) -> None:
        engine = create_engine("sqlite://", poolclass=StaticPool)

        @event.listens_for(engine, "connect")
        def _prepare(connection, _record) -> None:
            connection.execute("ATTACH DATABASE ':memory:' AS review")
            connection.create_function("now", 0, lambda: "2026-12-28 01:00:00")

        with engine.begin() as connection:
            for model in (OrderProposal, OrderProposalRung):
                table = model.__table__
                columns = ", ".join(
                    "id INTEGER PRIMARY KEY" if column.name == "id" else column.name
                    for column in table.columns
                )
                connection.exec_driver_sql(
                    f"CREATE TABLE {table.schema}.{table.name} ({columns})"
                )
        self.sync = Session(engine, expire_on_commit=False)

    async def __aenter__(self) -> _SqliteSession:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def execute(self, statement):
        return self.sync.execute(statement)

    async def flush(self) -> None:
        self.sync.flush()

    async def commit(self) -> None:
        self.sync.commit()

    async def rollback(self) -> None:
        self.sync.rollback()

    async def refresh(self, instance) -> None:
        self.sync.refresh(instance)

    def add_rung(
        self,
        *,
        action="place",
        account_mode="upbit",
        market="crypto",
        symbol="KRW-BTC",
        state="resting",
        order=None,
        target=None,
        key=None,
        correlation=None,
        filled=None,
    ) -> OrderProposalRung:
        proposal_id = uuid.uuid4()
        group = OrderProposal(
            proposal_id=proposal_id,
            root_proposal_id=proposal_id,
            symbol=symbol,
            market=market,
            account_mode=account_mode,
            side="buy",
            order_type="limit",
            proposer="test",
            action=action,
            target_broker_order_id=target,
            lifecycle_state="submitted",
        )
        self.sync.add(group)
        self.sync.flush()
        rung = OrderProposalRung(
            proposal_pk=group.id,
            rung_index=0,
            side="buy",
            quantity=Decimal("1"),
            limit_price=Decimal("100"),
            state=state,
            broker_order_id=order,
            idempotency_key=key,
            correlation_id=correlation,
            filled_qty=None if filled is None else Decimal(str(filled)),
        )
        self.sync.add(rung)
        self.sync.flush()
        return rung


def _service(session: _SqliteSession) -> OrderProposalsService:
    return OrderProposalsService(session)  # type: ignore[arg-type]


async def _record(
    session: _SqliteSession,
    *,
    terminal_state: str = "filled",
    filled_qty: Decimal | None = Decimal("0.4"),
    **evidence: Any,
):
    return await _service(session).record_fill_evidence(
        terminal_state=terminal_state,  # type: ignore[arg-type]
        filled_qty=filled_qty,
        now=NOW,
        account_mode="upbit",
        **evidence,
    )


def _seen(rung: OrderProposalRung) -> tuple[str, Decimal | None]:
    filled = None if rung.filled_qty is None else Decimal(str(rung.filled_qty))
    return rung.state, filled


@pytest.mark.asyncio
async def test_accepting_owner_is_returned():
    session = _SqliteSession()
    owner = session.add_rung(order="order-a", key="key-a", correlation="corr-a")

    result = await _record(
        session,
        broker_order_id="order-a",
        idempotency_key="key-a",
        correlation_id="corr-a",
        terminal_state="partially_filled",
    )

    assert result is not None
    assert result.id == owner.id
    assert _seen(owner) == ("partially_filled", Decimal("0.4"))


@pytest.mark.asyncio
async def test_accepting_owner_wins_over_terminal_owner_with_same_order_id():
    session = _SqliteSession()
    old = session.add_rung(order="order-a", state="filled", filled=Decimal("1"))
    new = session.add_rung(
        order="order-a", state="resting", key="key-a", correlation="corr-a"
    )

    result = await _record(
        session,
        broker_order_id="order-a",
        idempotency_key="key-a",
        correlation_id="corr-a",
        terminal_state="partially_filled",
    )

    assert result is not None and result.id == new.id
    assert _seen(old) == ("filled", Decimal("1"))
    assert _seen(new) == ("partially_filled", Decimal("0.4"))


@pytest.mark.asyncio
async def test_pointing_rung_still_matches_when_no_owner_exists():
    session = _SqliteSession()
    pointing = session.add_rung(
        action="cancel", target="order-a", order="order-a", key="key-pointing"
    )

    result = await _record(
        session,
        broker_order_id="order-a",
        terminal_state="cancelled",
        filled_qty=None,
    )

    assert result is not None
    assert result.id == pointing.id
    assert _seen(pointing) == ("cancelled", None)


@pytest.mark.asyncio
async def test_single_null_order_id_fallback_matches_idempotency_then_correlation():
    session = _SqliteSession()
    by_key = session.add_rung(order=None, key="key-a")
    by_correlation = session.add_rung(order=None, correlation="corr-a")

    key_result = await _record(
        session,
        broker_order_id="missing-order",
        idempotency_key="key-a",
        correlation_id="no-correlation-match",
    )
    correlation_result = await _record(
        session,
        broker_order_id="missing-order",
        idempotency_key="no-key-match",
        correlation_id="corr-a",
    )

    assert key_result is not None and key_result.id == by_key.id
    assert correlation_result is not None
    assert correlation_result.id == by_correlation.id


@pytest.mark.asyncio
async def test_null_order_id_match_wins_over_other_orders_shared_key():
    session = _SqliteSession()
    by_key = session.add_rung(order=None, key="key-a")
    other = session.add_rung(order="order-b", key="key-a")

    result = await _record(
        session,
        broker_order_id="order-a",
        idempotency_key="key-a",
    )

    assert result is not None and result.id == by_key.id
    assert _seen(by_key) == ("filled", Decimal("0.4"))
    assert _seen(other) == ("resting", None)


@pytest.mark.asyncio
async def test_correlation_fallback_tried_when_key_matches_only_other_order():
    session = _SqliteSession()
    other = session.add_rung(order="order-b", key="key-a")
    by_correlation = session.add_rung(order=None, correlation="corr-a")

    result = await _record(
        session,
        broker_order_id="order-a",
        idempotency_key="key-a",
        correlation_id="corr-a",
    )

    assert result is not None and result.id == by_correlation.id
    assert _seen(other) == ("resting", None)


@pytest.mark.asyncio
async def test_key_match_for_another_order_is_refused():
    session = _SqliteSession()
    other = session.add_rung(order="order-b", key="key-a", correlation="corr-a")

    result = await _record(
        session,
        broker_order_id="order-a",
        idempotency_key="key-a",
        correlation_id="corr-a",
    )

    assert result is None
    assert _seen(other) == ("resting", None)


@pytest.mark.asyncio
async def test_ambiguous_null_order_id_key_match_is_refused_with_warning(caplog):
    session = _SqliteSession()
    first = session.add_rung(order=None, key="shared-key")
    second = session.add_rung(order=None, key="shared-key")

    with caplog.at_level(
        logging.WARNING, logger="app.services.order_proposals.repository"
    ):
        result = await _record(
            session,
            broker_order_id="evidence-order",
            idempotency_key="shared-key",
        )

    assert result is None
    assert _seen(first) == ("resting", None)
    assert _seen(second) == ("resting", None)
    assert "evidence-order" in caplog.text
    assert "2" in caplog.text


@pytest.mark.asyncio
async def test_missing_broker_order_id_keeps_existing_correlation_lookup():
    session = _SqliteSession()
    rung = session.add_rung(order="order-b", correlation="corr-a")

    result = await _record(session, correlation_id="corr-a")

    assert result is not None
    assert result.id == rung.id
    assert _seen(rung) == ("filled", Decimal("0.4"))


def _terminal_cases():
    return [
        ("cancelled", None),
        ("expired", None),
        ("partially_filled", Decimal("0.4")),
        ("filled", Decimal("0.4")),
    ]


@pytest.mark.parametrize("terminal_state,filled_qty", _terminal_cases())
@pytest.mark.asyncio
async def test_closed_owner_blocks_shared_correlation_evidence(
    terminal_state, filled_qty
):
    session = _SqliteSession()
    session.add_rung(
        state="cancelled", order="order-a", key="key-a", correlation="shared"
    )
    sibling = session.add_rung(
        state="resting", order="order-b", key="key-b", correlation="shared"
    )

    result = await _record(
        session,
        broker_order_id="order-a",
        idempotency_key="key-a",
        correlation_id="shared",
        terminal_state=terminal_state,
        filled_qty=filled_qty,
    )

    assert result is None
    assert _seen(sibling) == ("resting", None)


@pytest.mark.parametrize("terminal_state,filled_qty", _terminal_cases())
@pytest.mark.asyncio
async def test_closed_owner_blocks_shared_idempotency_evidence(
    terminal_state, filled_qty
):
    session = _SqliteSession()
    session.add_rung(
        state="cancelled", order="order-a", key="shared-key", correlation="corr-a"
    )
    sibling = session.add_rung(
        state="resting", order="order-b", key="shared-key", correlation="corr-b"
    )

    result = await _record(
        session,
        broker_order_id="order-a",
        idempotency_key="shared-key",
        correlation_id="corr-b",
        terminal_state=terminal_state,
        filled_qty=filled_qty,
    )

    assert result is None
    assert _seen(sibling) == ("resting", None)


@pytest.mark.asyncio
async def test_upbit_convergence_leaves_sibling_unchanged_when_owner_is_closed(
    monkeypatch,
):
    session = _SqliteSession()
    session.add_rung(state="cancelled", order="order-a", correlation="shared")
    sibling = session.add_rung(state="resting", order="order-b", correlation="shared")
    monkeypatch.setattr(
        live_order_ledger, "_order_session_factory", lambda: lambda: session
    )
    row = SimpleNamespace(id=1, order_no="order-a", correlation_id="shared")

    result = await live_order_ledger._converge_proposal_rung(
        row, terminal_state="filled", filled_qty=Decimal("0.4")
    )

    assert result is None
    assert _seen(sibling) == ("resting", None)


@pytest.mark.asyncio
async def test_toss_partial_convergence_leaves_sibling_unchanged_when_owner_closed(
    monkeypatch,
):
    session = _SqliteSession()
    session.add_rung(
        state="cancelled",
        account_mode="toss_live",
        market="equity_kr",
        symbol="005930",
        order="order-a",
        key="client-a",
        correlation="shared",
    )
    sibling = session.add_rung(
        state="resting",
        account_mode="toss_live",
        market="equity_kr",
        symbol="005930",
        order="order-b",
        key="client-b",
        correlation="shared",
    )
    monkeypatch.setattr(
        toss_live_ledger, "_order_session_factory", lambda: lambda: session
    )
    row = SimpleNamespace(
        id=1,
        broker_order_id="order-a",
        client_order_id="client-a",
        correlation_id="shared",
        market="equity_kr",
        symbol="005930",
    )

    result = await toss_live_ledger._converge_toss_proposal_rung(
        row, ledger_status="partial", filled_qty=Decimal("0.4")
    )

    assert result is None
    assert _seen(sibling) == ("resting", None)


@pytest.mark.asyncio
async def test_fill_intent_and_owner_lookup_keep_existing_results():
    session = _SqliteSession()
    owner = session.add_rung(order="owner-order", key="owner-key")
    service = _service(session)

    intent = await service.find_fill_intent_rows(
        broker_order_id="owner-order", account_mode="upbit"
    )
    owned = await service.find_order_rung(
        broker_order_id="owner-order",
        idempotency_key="owner-key",
        account_mode="upbit",
    )

    assert intent is not None
    assert intent[1].id == owner.id
    assert owned is not None
    assert owned[0] == owner.id

    pointing = session.add_rung(
        action="cancel", target="target-order", order="target-order"
    )
    intent = await service.find_fill_intent_rows(
        broker_order_id="target-order", account_mode="upbit"
    )
    owned = await service.find_order_rung(
        broker_order_id="target-order",
        idempotency_key=None,
        account_mode="upbit",
    )

    assert intent is not None
    assert intent[1].id == pointing.id
    assert owned is None

    assert (
        await service.find_fill_intent_rows(
            broker_order_id="missing-order", account_mode="upbit"
        )
        is None
    )
    assert (
        await service.find_order_rung(
            broker_order_id="missing-order",
            idempotency_key=None,
            account_mode="upbit",
        )
        is None
    )
