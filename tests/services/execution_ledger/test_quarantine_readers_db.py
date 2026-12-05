"""#1175 A3 — quarantined rows are not fills for any ledger reader (test DB only).

Scenario per test: a symbol with one authoritative reconciler buy (the real
position the broker reports) plus one phantom websocket accept-notice row
(``CNTG_YN=1``). Before quarantine the phantom distorts the reader; after
quarantine the reader behaves as if the phantom never existed.

Each reader is also run once with its module's ``execution_ledger_in_effect``
patched to ``true()`` (the "filter dropped" mutant) to prove the filter is
load-bearing: the mutant sees the quarantined phantom again.

Timestamps sit in 2099-11 so this file's reconcile run is the latest KIS run
while a test runs; every row uses a random ``Q`` symbol and is deleted after.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy import delete, insert

from app.core.db import AsyncSessionLocal
from app.models import daily_plan as daily_plan_tables
from app.models import execution_ledger as execution_ledger_model
from app.models.execution_intent import ExecutionChildRequest, ExecutionIntent
from app.models.execution_ledger import ExecutionLedger, ExecutionLedgerReconcileRun
from app.schemas.execution_ledger import ExecutionLedgerUpsert
from app.services import journal_exit_correction, kis_live_p2_adapter
from app.services import kis_us_inference_expiry_service as us_inference
from app.services import protected_quantity_service as pq
from app.services.dots_history_export import reader as dots_reader
from app.services.dots_history_export.projection import Window as DotsWindow
from app.services.execution_ledger import kis_lots
from app.services.execution_ledger import quarantine as q
from app.services.execution_ledger import query_service as query_service_module
from app.services.execution_ledger import recorded_fills as recorded_fills_module
from app.services.execution_ledger import repository as repository_module
from app.services.execution_ledger.kis_lots import PositionRef
from app.services.execution_ledger.opening_lots import (
    OpeningLotCandidate,
    build_opening_lot_plan,
)
from app.services.execution_ledger.query_service import ExecutionLedgerQueryService
from app.services.execution_ledger.repository import ExecutionLedgerRepository
from app.services.market_close_digest import queries as digest_queries
from app.services.mechanical_loss_cut.positions import load_held_lots
from app.services.order_proposals import kis_leftover_inference_service as inference
from app.services.quotes_consumer import repository as quotes_repository
from app.services.retro_v1 import chain as retro_chain
from app.services.retro_v1 import plan_source as plan_source_module
from app.services.retro_v1 import retro_positions
from app.services.retro_v1.envelope import Unknowns
from app.services.retro_v1.market import MARKETS
from tests.services.execution_ledger._quarantine_fixtures import (
    purge_test_ledger_rows,
    row_kwargs,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

# 2099-11-10 14:30 KST
NOW = datetime(2099, 11, 10, 5, 30, tzinfo=UTC)
TODAY_MORNING = datetime(2099, 11, 10, 0, 30, tzinfo=UTC)  # 09:30 KST
REASON = "hk 1172: accept notice recorded as a fill"
ACTOR = "desk-operator"


@dataclass
class Scenario:
    symbol: str
    real_id: int
    phantom_id: int
    phantom_order_no: str
    phantom_side: str


class _Seed:
    def __init__(self, db) -> None:
        self.db = db
        self.symbols: set[str] = set()
        self.run_ids: list[uuid.UUID] = []

    async def scenario(
        self,
        *,
        phantom_side: str = "buy",
        phantom_venue: str = "krx",
        phantom_fill_time_basis: str | None = None,
    ) -> Scenario:
        tag = uuid.uuid4().hex[:5].upper()
        symbol = f"Q{tag}"
        self.symbols.add(symbol)
        run = ExecutionLedgerReconcileRun(
            run_id=uuid.uuid4(),
            broker="kis",
            window_start=NOW - timedelta(days=2),
            window_end=NOW - timedelta(minutes=11),
            started_at=NOW - timedelta(minutes=11),
            finished_at=NOW - timedelta(minutes=10),
            dry_run=False,
        )
        self.run_ids.append(run.run_id)
        real = ExecutionLedger(
            **ExecutionLedgerUpsert(
                **row_kwargs(
                    symbol=symbol,
                    order_no=f"R{tag}0001",
                    source="reconciler",
                    raw_payload_json=None,
                    fill_seq=0,
                    filled_qty="10",
                    filled_notional="50000",
                    filled_at=(NOW - timedelta(days=5)).isoformat(),
                )
            ).model_dump()
        )
        phantom_order_no = f"P{tag}0001"
        phantom = ExecutionLedger(
            **ExecutionLedgerUpsert(
                **row_kwargs(
                    symbol=symbol,
                    order_no=phantom_order_no,
                    side=phantom_side,
                    venue=phantom_venue,
                    filled_at_basis=phantom_fill_time_basis,
                    filled_at=TODAY_MORNING.isoformat(),
                )
            ).model_dump()
        )
        self.db.add_all([run, real, phantom])
        await self.db.flush()
        result = Scenario(
            symbol, int(real.id), int(phantom.id), phantom_order_no, phantom_side
        )
        await self.db.commit()
        return result

    async def cleanup(self) -> None:
        await purge_test_ledger_rows(self.db, ExecutionLedger.symbol.in_(self.symbols))
        await self.db.execute(
            delete(ExecutionLedgerReconcileRun).where(
                ExecutionLedgerReconcileRun.run_id.in_(self.run_ids)
            )
        )
        await self.db.commit()


@pytest_asyncio.fixture
async def seed(db_session):
    helper = _Seed(db_session)
    try:
        yield helper
    finally:
        await helper.cleanup()


async def _quarantine(db, scenario: Scenario) -> None:
    result = await q.commit_quarantine(
        db, [scenario.phantom_id], reason=REASON, actor=ACTOR
    )
    assert result.status == "committed"


def _drop_filter(monkeypatch, module) -> None:
    """The mutant: this module's reader no longer excludes quarantined rows."""
    assert hasattr(module, "execution_ledger_in_effect"), module.__name__
    monkeypatch.setattr(module, "execution_ledger_in_effect", lambda: sa.true())


async def _lots(db, scenario: Scenario) -> dict[str, Any]:
    blocks = await kis_lots.load_kis_live_kr_lot_blocks(
        db,
        [PositionRef(scenario.symbol, Decimal("10"), Decimal("5000"))],
        now=NOW,
    )
    await db.rollback()
    return blocks[scenario.symbol]


# ------------------------------------------------------------ lots (A3)


async def test_lots_provisional_listing_drops_the_quarantined_phantom(
    db_session, seed, monkeypatch
) -> None:
    scenario = await seed.scenario()
    before = await _lots(db_session, scenario)
    assert [r["broker_order_id"] for r in before["provisional_rows_excluded"]] == [
        scenario.phantom_order_no
    ]

    await _quarantine(db_session, scenario)
    after = await _lots(db_session, scenario)
    assert after["ledger_state"] == "known", after["unknown_reasons"]
    assert after["provisional_rows_excluded"] == []
    assert [lot["quantity"] for lot in after["lots"]] == ["10"]

    _drop_filter(monkeypatch, kis_lots)
    mutant = await _lots(db_session, scenario)
    assert [r["broker_order_id"] for r in mutant["provisional_rows_excluded"]] == [
        scenario.phantom_order_no
    ]


async def test_us_lots_drop_the_quarantined_row(db_session, seed, monkeypatch) -> None:
    """#1173: the KIS live US loader excludes a quarantined row from every view.

    The quarantine CLI refuses non-KR rows, so the US row is marked through the
    repository writer (the DB permits any KIS websocket row). Before quarantine
    the phantom buy is listed and blocks same-day buy evidence; after it, the
    block is as if it never existed; the "filter dropped" mutant sees it again.
    """
    tag = uuid.uuid4().hex[:5].upper()
    symbol = f"Q{tag}"
    seed.symbols.add(symbol)
    run = ExecutionLedgerReconcileRun(
        run_id=uuid.uuid4(),
        broker="kis",
        window_start=NOW - timedelta(days=2),
        window_end=NOW - timedelta(minutes=11),
        started_at=NOW - timedelta(minutes=11),
        finished_at=NOW - timedelta(minutes=10),
        dry_run=False,
    )
    seed.run_ids.append(run.run_id)
    us = {
        "venue": "NASD",
        "instrument_type": "equity_us",
        "currency": "USD",
        "filled_price": "400",
        "filled_notional": "4000",
    }
    real = ExecutionLedger(
        **ExecutionLedgerUpsert(
            **row_kwargs(
                symbol=symbol,
                order_no=f"R{tag}0001",
                source="reconciler",
                raw_payload_json=None,
                fill_seq=0,
                filled_qty="10",
                filled_at=(NOW - timedelta(days=5)).isoformat(),
                **us,
            )
        ).model_dump()
    )
    phantom_order_no = f"P{tag}0001"
    phantom = ExecutionLedger(
        **ExecutionLedgerUpsert(
            **row_kwargs(
                symbol=symbol,
                order_no=phantom_order_no,
                raw_payload_json={"tr": "H0GSCNI0", "cntg_yn": "1"},
                filled_at=(NOW - timedelta(minutes=30)).isoformat(),
                **us,
            )
        ).model_dump()
    )
    db_session.add_all([run, real, phantom])
    await db_session.commit()
    phantom_id = int(phantom.id)

    async def us_lots() -> dict[str, Any]:
        [block] = await kis_lots.load_kis_live_us_lot_blocks(
            db_session, [PositionRef(symbol, Decimal("10"), Decimal("410"))], now=NOW
        )
        await db_session.rollback()
        return block

    before = await us_lots()
    assert [r["broker_order_id"] for r in before["provisional_rows_excluded"]] == [
        phantom_order_no
    ]
    assert before["same_day_buy_evidence"]["blocking"] is True

    touched = await ExecutionLedgerRepository(db_session).mark_quarantined(
        [phantom_id], at=NOW, reason=REASON, actor=ACTOR
    )
    await db_session.commit()
    assert touched == 1

    after = await us_lots()
    assert after["ledger_state"] == "known", after["unknown_reasons"]
    assert after["provisional_rows_excluded"] == []
    assert after["same_day_buy_evidence"]["blocking"] is False
    assert [lot["quantity"] for lot in after["lots"]] == ["10"]
    assert after["sellable_by_ledger"] == "10"

    _drop_filter(monkeypatch, kis_lots)
    mutant = await us_lots()
    assert [r["broker_order_id"] for r in mutant["provisional_rows_excluded"]] == [
        phantom_order_no
    ]
    assert mutant["same_day_buy_evidence"]["blocking"] is True


async def test_dots_history_export_drops_the_quarantined_phantom(
    db_session, seed, monkeypatch
) -> None:
    """ROB-1438: the export reads in-effect rows only; the mutant sees the phantom."""
    scenario = await seed.scenario()
    window = DotsWindow(since=NOW - timedelta(days=10), until=NOW + timedelta(days=1))

    async def exported_ids() -> set[int]:
        async with AsyncSessionLocal() as session:
            try:
                sources = await dots_reader.read_sources(session, window)
            finally:
                await session.rollback()
        return {int(row["id"]) for row in sources.execution_ledger}

    assert {scenario.real_id, scenario.phantom_id} <= await exported_ids()
    await _quarantine(db_session, scenario)
    await db_session.rollback()
    after = await exported_ids()
    assert scenario.real_id in after
    assert scenario.phantom_id not in after
    _drop_filter(monkeypatch, dots_reader)
    assert scenario.phantom_id in await exported_ids()


async def _reseed(db, scenario: Scenario, cutover: datetime) -> str:
    """Run the opening-seed plan for the scenario's symbol and commit it."""
    candidate = OpeningLotCandidate(
        broker="kis",
        account_mode="live",
        venue="krx",
        instrument_type="equity_kr",
        symbol=scenario.symbol,
        raw_symbol=scenario.symbol,
        currency="KRW",
        current_qty=Decimal("10"),
        avg_price=Decimal("5000"),
    )
    repo = ExecutionLedgerRepository(db)
    plan = build_opening_lot_plan(
        candidates=[candidate],
        ledger_net_by_key=await repo.net_quantity_by_match_key_since(cutover=cutover),
        cutover=cutover,
    )
    [upsert] = plan.upserts
    status, _ = await repo.upsert_fill(upsert)
    await db.commit()
    return format(upsert.filled_qty.normalize(), "f")


async def test_lots_symbol_whose_only_mismatch_was_the_phantom_becomes_known(
    db_session, seed, monkeypatch
) -> None:
    """The one path by which a websocket phantom reaches lot net quantity.

    Lots never count websocket rows, but the opening seed is carved as
    ``broker qty - ledger net since cutover`` and that net counted every
    non-manual_import row, phantoms included. A seed carved while the phantom
    existed is one share short, so the symbol is ``quantity_mismatch``.
    Quarantine alone does not rewrite the seed row; re-running the seed plan
    (the existing operator script) with the phantom excluded does.
    """
    cutover = datetime(2099, 11, 8, tzinfo=UTC)
    scenario = await seed.scenario()
    assert await _reseed(db_session, scenario, cutover) == "9"
    before = await _lots(db_session, scenario)
    assert before["ledger_state"] == "unknown"
    # exactly the production shape: short by the phantom, which "would"
    # reconcile if it were a real pending fill
    assert before["unknown_reasons"] == [
        "quantity_mismatch_with_reference",
        "provisional_rows_pending_reconcile",
    ]

    await _quarantine(db_session, scenario)
    still_short = await _lots(db_session, scenario)
    assert still_short["unknown_reasons"] == ["quantity_mismatch_with_reference"]

    assert await _reseed(db_session, scenario, cutover) == "10"
    after = await _lots(db_session, scenario)
    assert after["ledger_state"] == "known", after["unknown_reasons"]
    assert [(lot["origin"], lot["quantity"]) for lot in after["lots"]] == [
        ("opening_seed", "10")
    ]
    assert after["sellable_by_ledger"] == "10"

    _drop_filter(monkeypatch, repository_module)
    assert await _reseed(db_session, scenario, cutover) == "9"
    mutant = await _lots(db_session, scenario)
    assert mutant["ledger_state"] == "unknown"


# ------------------------------------------- #1087 same_day_buy_evidence


async def test_1087_same_day_buy_evidence_ignores_a_quarantined_phantom_buy(
    db_session, seed, monkeypatch
) -> None:
    scenario = await seed.scenario(phantom_side="buy")
    before = await _lots(db_session, scenario)
    assert before["same_day_buy_evidence"]["blocking"] is True
    assert before["open_buy_evidence"]["blocking"] is True

    await _quarantine(db_session, scenario)
    after = await _lots(db_session, scenario)
    assert after["same_day_buy_evidence"]["blocking"] is False
    assert after["same_day_buy_evidence"]["blocking_reasons"] == []
    assert after["open_buy_evidence"]["blocking"] is False

    _drop_filter(monkeypatch, kis_lots)
    mutant = await _lots(db_session, scenario)
    assert mutant["same_day_buy_evidence"]["blocking"] is True


# -------------------------------------------- #1087 open_sell_evidence


async def test_1087_open_sell_evidence_ignores_a_quarantined_phantom_sell(
    db_session, seed, monkeypatch
) -> None:
    scenario = await seed.scenario(phantom_side="sell")
    before = await _lots(db_session, scenario)
    assert before["open_sell_evidence"]["blocking"] is True
    assert before["same_day_sell_evidence"]["blocking"] is True

    await _quarantine(db_session, scenario)
    after = await _lots(db_session, scenario)
    assert after["open_sell_evidence"]["blocking"] is False
    assert after["open_sell_evidence"]["state"] == "known"
    assert after["same_day_sell_evidence"]["blocking"] is False
    assert after["ledger_state"] == "known", after["unknown_reasons"]

    _drop_filter(monkeypatch, kis_lots)
    mutant = await _lots(db_session, scenario)
    assert mutant["open_sell_evidence"]["blocking"] is True


# ------------------------------------------------ #1112 inference facts


async def test_1112_inference_no_longer_sees_the_phantom_as_a_fill(
    db_session, seed, monkeypatch
) -> None:
    scenario = await seed.scenario()
    service = inference.KisLeftoverInferenceService(db_session)

    async def phantom_visible() -> bool:
        fills = await service._symbol_fills(scenario.symbol)
        await db_session.rollback()
        return scenario.phantom_order_no in {f.broker_order_id for f in fills}

    assert await phantom_visible() is True
    await _quarantine(db_session, scenario)
    assert await phantom_visible() is False
    # the real holding is still seen, so "holding unchanged" keeps its witness
    fills = await service._symbol_fills(scenario.symbol)
    await db_session.rollback()
    assert [f.source for f in fills] == ["reconciler"]

    _drop_filter(monkeypatch, inference)
    assert await phantom_visible() is True


# ------------------------------------------------------- fill evidence


Probe = Callable[[Any, Scenario], Awaitable[bool]]


async def _has_fill_for_order(db, s: Scenario) -> bool:
    return await ExecutionLedgerRepository(db).has_fill_for_order(
        broker="kis",
        account_mode="live",
        venue="krx",
        broker_order_id=s.phantom_order_no,
    )


async def _triage(db, s: Scenario) -> bool:
    rows = await ExecutionLedgerRepository(db).list_recent_fills_for_triage(
        after_id=s.phantom_id - 1, source=None, limit=500
    )
    return s.phantom_id in {int(r.id) for r in rows}


async def _position_before(db, s: Scenario) -> bool:
    qty, _count = await ExecutionLedgerRepository(db).position_before_fill(
        broker="kis",
        account_mode="live",
        venue="krx",
        instrument_type="equity_kr",
        symbol=s.symbol,
        currency="KRW",
        filled_at=NOW + timedelta(days=1),
        ledger_id=10**15,
    )
    return qty != Decimal("10")


async def _net_since(db, s: Scenario) -> bool:
    net = await ExecutionLedgerRepository(db).net_quantity_by_match_key_since(
        cutover=NOW - timedelta(days=30)
    )
    return net[("kis", "live", "krx", "equity_kr", s.symbol, "KRW")] != Decimal("10")


async def _query_by_symbol(db, s: Scenario) -> bool:
    page = await ExecutionLedgerQueryService(db).list_by_symbol(
        symbol=s.symbol, days=100_000
    )
    return s.phantom_id in {item.id for item in page.items}


async def _query_recent(db, s: Scenario) -> bool:
    page = await ExecutionLedgerQueryService(db).list_recent(limit=500, market="kr")
    return s.phantom_id in {item.id for item in page.items}


async def _query_today(db, s: Scenario) -> bool:
    page = await ExecutionLedgerQueryService(db).list_fills_today(now=NOW)
    return s.phantom_id in {item.id for item in page.items}


async def _query_sell_history(db, s: Scenario) -> bool:
    page = await ExecutionLedgerQueryService(db).list_sell_history(
        days=100_000, market="kr", limit=10_000
    )
    return s.phantom_id in {item.id for item in page.items}


async def _protected_drift(db, s: Scenario) -> bool:
    key = pq.normalize_protection_key(
        account_scope="kis_live", market="kr", symbol=s.symbol
    )
    net = await pq._net_execution_quantity_since(
        db, key=key, since=NOW - timedelta(days=30)
    )
    return net != Decimal("10")


async def _digest(db, s: Scenario) -> bool:
    fills = await digest_queries.SqlAlchemyDigestSources(db)._execution_fills(
        "kr", NOW - timedelta(days=1), NOW + timedelta(days=1)
    )
    return any(f.symbol == s.symbol for f in fills)


async def _quotes_own_fill(db, s: Scenario) -> bool:
    fills = await quotes_repository.QuotesConsumerRepository(db).fills_after(
        s.phantom_id - 1
    )
    return s.phantom_id in {int(f.ledger_id) for f in fills}


async def _retro_chain_fills_stmt(db, s: Scenario) -> bool:
    stmt = retro_chain.fills_stmt(
        market=MARKETS["kr"],
        symbols=[s.symbol],
        start=NOW - timedelta(days=1),
        end=NOW + timedelta(days=1),
        cap=100,
    )
    rows = list((await db.execute(stmt)).scalars().all())
    return s.phantom_id in {int(r.id) for r in rows}


async def _retro_chain_load_chain(db, s: Scenario) -> bool:
    data = await retro_chain.load_chain(
        db,
        Unknowns(),
        MARKETS["kr"],
        symbols=[s.symbol],
        lo=NOW - timedelta(days=1),
        hi=NOW + timedelta(days=1),
        include_lots=False,
    )
    return any(f.broker_order_id == s.phantom_order_no for f in data.fills)


async def _retro_chain_read_history(db, s: Scenario) -> bool:
    rows = await retro_chain.read_history(
        session=db,
        market=MARKETS["kr"],
        hi=NOW + timedelta(days=1),
        fill_symbols=[s.symbol],
    )
    return s.phantom_id in {int(r.id) for r in rows}


async def _retro_positions_read_ledger(db, s: Scenario) -> bool:
    rows = await retro_positions.read_ledger(
        session=db,
        cutoff_end=NOW + timedelta(days=1),
    )
    return s.phantom_id in {int(r.id) for r in rows}


async def _retro_positions_read_positions(db, s: Scenario) -> bool:
    resp = await retro_positions.read_retro_positions(
        session=db,
        cutoff_date=NOW.date(),
        limit=100,
    )
    match = [r for r in resp["data"] if r.get("symbol") == s.symbol]
    return bool(match and match[0].get("quantity") is None)


async def _recorded_boundary_fill(db, s: Scenario) -> bool:
    qty = await recorded_fills_module.recorded_fill_qty_for_order(
        db,
        broker="kis",
        instrument_type="equity_kr",
        symbol=s.symbol,
        side=s.phantom_side,
        currency="KRW",
        broker_order_id=s.phantom_order_no,
        order_time=TODAY_MORNING,
    )
    return qty > 0


READERS: dict[str, tuple[Probe, Any, str]] = {
    # name: (probe answering "is the phantom counted?", module to mutate, side)
    "repository.has_fill_for_order": (_has_fill_for_order, repository_module, "buy"),
    "repository.list_recent_fills_for_triage": (_triage, repository_module, "buy"),
    "repository.position_before_fill": (_position_before, repository_module, "buy"),
    "repository.net_quantity_by_match_key_since": (
        _net_since,
        repository_module,
        "buy",
    ),
    "query_service.list_recent": (_query_recent, query_service_module, "buy"),
    "query_service.list_by_symbol": (_query_by_symbol, query_service_module, "buy"),
    "query_service.list_fills_today": (_query_today, query_service_module, "buy"),
    "query_service.list_sell_history": (
        _query_sell_history,
        query_service_module,
        "sell",
    ),
    "protected_quantity._net_execution_quantity_since": (_protected_drift, pq, "buy"),
    "market_close_digest._execution_fills": (_digest, digest_queries, "buy"),
    "quotes_consumer.fills_after": (_quotes_own_fill, quotes_repository, "buy"),
    "retro_v1.chain.fills_stmt": (_retro_chain_fills_stmt, retro_chain, "buy"),
    "retro_v1.chain.load_chain": (_retro_chain_load_chain, retro_chain, "buy"),
    "retro_v1.chain.read_history": (_retro_chain_read_history, retro_chain, "buy"),
    "retro_v1.retro_positions.read_ledger": (
        _retro_positions_read_ledger,
        retro_positions,
        "buy",
    ),
    "retro_v1.retro_positions.read_retro_positions": (
        _retro_positions_read_positions,
        retro_positions,
        "buy",
    ),
    "recorded_fills.recorded_fill_qty_for_order": (
        _recorded_boundary_fill,
        recorded_fills_module,
        "buy",
    ),
}


@pytest.mark.parametrize("reader", sorted(READERS))
async def test_fill_evidence_and_report_readers_exclude_the_quarantined_phantom(
    db_session, seed, monkeypatch, reader: str
) -> None:
    probe, module, side = READERS[reader]
    scenario = await seed.scenario(phantom_side=side)

    async def counted() -> bool:
        try:
            return await probe(db_session, scenario)
        finally:
            await db_session.rollback()

    assert await counted() is True, "the phantom distorts the reader before"
    await _quarantine(db_session, scenario)
    assert await counted() is False, "the quarantined phantom is excluded"
    _drop_filter(monkeypatch, module)
    assert await counted() is True, "dropping the filter re-admits the phantom"


async def test_mechanical_loss_cut_lots_drop_the_quarantined_row(
    db_session, seed
) -> None:
    """ROB-1460: a quarantined row never becomes a position.

    This reader also keeps only authoritative sources, and only a websocket row
    can be quarantined, so the source filter would catch this row too. The
    contract still ANDs the in-effect predicate on every fill reader.
    """
    scenario = await seed.scenario()
    await _quarantine(db_session, scenario)

    lots = await load_held_lots(db_session, markets=("equity_kr",))
    await db_session.rollback()

    [lot] = [lot for lot in lots if lot.key.symbol == scenario.symbol]
    assert lot.quantity == Decimal("10")


async def test_daily_loss_monitor_drops_the_quarantined_phantom(
    db_session, seed, monkeypatch
) -> None:
    """hk 7119: a quarantined websocket row is not an unreconciled fill.

    The monitor freezes on any of today's websocket orders that no
    authoritative row covers. After quarantine the phantom is gone; the mutant
    without the in-effect filter sees it again. The real reconciler buy stays
    in the account's history.
    """
    from app.services.daily_loss_monitor import reader as loss_reader
    from app.services.daily_loss_monitor.accounts import ACCOUNTS
    from app.services.daily_loss_monitor.monitor import kst_day_start

    scenario = await seed.scenario()
    await _quarantine(db_session, scenario)
    scope = ACCOUNTS["kis_live_kr"]
    day_start = kst_day_start(NOW)
    phantom = scenario.phantom_order_no.lstrip("0")

    def flagged(orders) -> bool:
        return any(phantom in key for key in orders)

    fills = await loss_reader.load_account_fills(db_session, scope, day_start=day_start)
    await db_session.rollback()
    assert not flagged(fills.unreconciled_orders)
    assert [f.quantity for f in fills.history if f.symbol == scenario.symbol] == [
        Decimal("10")
    ]

    _drop_filter(monkeypatch, loss_reader)
    mutant = await loss_reader.load_account_fills(
        db_session, scope, day_start=day_start
    )
    await db_session.rollback()
    assert flagged(mutant.unreconciled_orders)


async def test_journal_exit_correction_drops_the_quarantined_row(
    db_session, seed
) -> None:
    """hk 5357: a quarantined sell is not found among a journal's closing-order fills.

    The reader names the fills of an order by its ledger identity and only
    authoritative sources are accepted by the planner; only a websocket row can be
    quarantined, so the source rule would catch this row too (the same position
    as the ROB-1460 reader). The contract still ANDs the in-effect predicate. The
    reconciler sell of the same symbol is found, which shows the reader is not
    simply empty.
    """
    scenario = await seed.scenario(phantom_side="sell")
    phantom_seq = int(
        (
            await db_session.execute(
                sa.select(ExecutionLedger.fill_seq).where(
                    ExecutionLedger.id == scenario.phantom_id
                )
            )
        ).scalar_one()
    )
    await _quarantine(db_session, scenario)
    sell = ExecutionLedger(
        **ExecutionLedgerUpsert(
            **row_kwargs(
                symbol=scenario.symbol,
                order_no=f"S{scenario.symbol[1:]}0001",
                side="sell",
                source="reconciler",
                raw_payload_json=None,
                fill_seq=0,
                filled_qty="3",
                filled_price="6000",
                filled_notional="18000",
                filled_at=(NOW - timedelta(hours=1)).isoformat(),
            )
        ).model_dump()
    )
    db_session.add(sell)
    await db_session.flush()
    sell_id = int(sell.id)
    sell_order_id = sell.broker_order_id
    await db_session.commit()

    journal = SimpleNamespace(account="kis")

    def cite(order_id: str, fill_seq: int) -> journal_exit_correction.Evidence:
        return journal_exit_correction.Evidence(
            journal_id=1,
            evidence_ref="hk:doc/test",
            record_order_id=order_id,
            record_closed_journal_ids=(1,),
            venue="krx",
            broker_order_id=order_id,
            fill_seq=fill_seq,
            allocated_quantity=Decimal("3"),
        )

    found = await journal_exit_correction.load_order_fills(
        db_session, journal, cite(sell_order_id, 0)
    )
    found_ids = [int(r.id) for r in found]
    await db_session.rollback()
    assert found_ids == [sell_id]

    phantom = await journal_exit_correction.load_order_fills(
        db_session, journal, cite(scenario.phantom_order_no, phantom_seq)
    )
    phantom_found = len(phantom)
    await db_session.rollback()
    assert phantom_found == 0


async def test_strategy_sleeve_fills_drop_the_quarantined_row(db_session, seed) -> None:
    """ROB-1470: a quarantined row is never a sleeve's fill.

    The sleeve reader also keeps only authoritative sources, and only a
    websocket row can be quarantined, so the source filter would catch this row
    too (the same position as the ROB-1460 reader). The contract still ANDs the
    in-effect predicate on every fill reader. The reconciler fill of the same
    sleeve is kept, which shows the reader is not simply empty.
    """
    from app.services.order_proposals import OrderProposalsService
    from app.services.order_proposals.service import RungInput
    from app.services.strategy_sleeves import store as sleeve_store
    from tests.services.strategy_sleeves.db_support import SleeveSeed

    scenario = await seed.scenario()
    await _quarantine(db_session, scenario)
    sleeves = SleeveSeed(db_session)
    try:
        sleeve = await sleeves.sleeve()
        valid_until = NOW + timedelta(days=30)
        tagged = []
        # Each rung's send row dates its order on its fill's KIS trading day,
        # so only the in-effect/source filters can drop the phantom.
        for order_no, sent_at in (
            (f"R{scenario.symbol[1:]}0001", NOW - timedelta(days=5)),
            (scenario.phantom_order_no, TODAY_MORNING),
        ):
            group = await OrderProposalsService(db_session).create_proposal(
                symbol=scenario.symbol,
                market="equity_kr",
                account_mode="kis_live",
                side="buy",
                order_type="limit",
                proposer="p",
                thesis="t",
                rungs=[RungInput(0, "buy", Decimal("10"), Decimal("5000"), None)],
                sleeve_id=sleeve.id,
                valid_until=valid_until,
                now=NOW - timedelta(days=6),
            )
            sleeves.proposal_pks.append(group.id)
            await sleeves.record_send(group, order_no, at=sent_at)
            tagged.append(group)
        # The proposals must predate the real fill (NOW - 5 days).
        await db_session.execute(
            sa.text(
                "UPDATE review.order_proposals SET created_at = :at WHERE id = ANY(:ids)"
            ),
            {"at": NOW - timedelta(days=6), "ids": [g.id for g in tagged]},
        )
        await db_session.commit()

        inputs = await sleeve_store.load_sleeve_inputs(db_session, sleeve)
        await db_session.rollback()
    finally:
        await sleeves.cleanup()

    assert [fill.ledger_id for fill in inputs.fills] == [scenario.real_id]


async def test_us_inference_excludes_quarantined_fill(db_session, seed, monkeypatch):
    tag = uuid.uuid4().hex[:5].upper()
    symbol = f"Q{tag}"
    order_no = f"P{tag}0001"
    seed.symbols.add(symbol)
    repo = ExecutionLedgerRepository(db_session)
    _, fill_id = await repo.upsert_fill(
        ExecutionLedgerUpsert(
            broker="kis",
            account_mode="live",
            venue="NASD",
            instrument_type="equity_us",
            symbol=symbol,
            raw_symbol=symbol,
            side="buy",
            broker_order_id=order_no,
            filled_qty=Decimal("1"),
            filled_price=Decimal("10"),
            filled_at=NOW,
            currency="USD",
            source="websocket",
        )
    )
    await db_session.commit()
    row = SimpleNamespace(
        id=1,
        broker="kis",
        account_scope="kis_live",
        market="us",
        status="accepted",
        lifecycle_state="accepted",
        order_kind="limit",
        trade_date=NOW,
        order_time="143000",
        filled_qty=None,
        order_no=order_no,
        symbol=symbol,
        side="buy",
        currency="USD",
    )

    async def read_counts():
        result = await us_inference._decide(db_session, row, NOW + timedelta(days=100))
        await db_session.rollback()
        return result["order_fills"], result["symbol_fills"]

    assert await read_counts() == (1, 1)
    assert (
        await repo.mark_quarantined([fill_id], at=NOW, reason=REASON, actor=ACTOR) == 1
    )
    await db_session.commit()
    assert await read_counts() == (0, 0)
    _drop_filter(monkeypatch, us_inference)
    assert await read_counts() == (1, 1)


# ------------------------------------------------- retro_v1 plan_source (hk 7013)


_PLAN_SOURCE_DAYS = {
    "fills": date(2099, 11, 10),
    "reason": date(2099, 11, 11),
}


async def _seed_plan_source(
    db, *, symbol: str, order_no: str, day: date
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, int]:
    """Plan head→version→row + v3 intent + accepted child for ``symbol``.

    Returns ``(head_id, version_id, intent_id, phantom_ledger_id)``. The
    journal guard admits child rows only as ``sending``/``refused``, so the
    fixture moves the row to ``accepted`` through the allowed transition; the
    intent ``expires_at`` stays inside the guard's real-clock window, and the
    phantom fill shares the child's KST trade day.
    """
    now = datetime.now(UTC)
    head_id = uuid.uuid4()
    version_id = uuid.uuid4()
    intent_id = uuid.uuid4()
    row_key = json.dumps(["candidate", "kr", symbol, None], separators=(",", ":"))
    await db.execute(
        insert(daily_plan_tables.heads).values(
            id=head_id, market="kr", session_date=day, cutoff_at=now
        )
    )
    await db.execute(
        insert(daily_plan_tables.versions).values(
            id=version_id,
            head_id=head_id,
            seq=1,
            kind="premarket",
            idempotency_key=f"hk7013-{symbol}",
            request_sha256="0" * 64,
            strategy_id="hk7013",
            strategy_rule_version="v1",
            policy_version="p1",
            policy_content_hash="h1",
            metadata={},
        )
    )
    await db.execute(
        insert(daily_plan_tables.rows).values(
            id=uuid.uuid4(),
            version_id=version_id,
            row_kind="candidate",
            market="kr",
            symbol=symbol,
            action="new",
            action_basis="rule",
            execution_state="executable",
            body={"side": "buy", "valid_until": "2020-01-01T00:00:00+00:00"},
        )
    )
    phantom = ExecutionLedger(
        **ExecutionLedgerUpsert(
            **row_kwargs(
                symbol=symbol,
                order_no=order_no,
                account_mode="mock",
                filled_at=now.isoformat(),
            )
        ).model_dump()
    )
    db.add(phantom)
    db.add(
        ExecutionIntent(
            id=intent_id,
            schema_version=3,
            strategy="hk7013",
            account="kis_mock",
            venue="krx",
            symbol=symbol,
            side="buy",
            max_quantity=1,
            max_notional_krw=50_000,
            limit_price_krw=5_000,
            max_slippage_bps=0,
            position_at_authorization=0,
            min_position_after=0,
            max_position_after=1,
            plan_head_id=head_id,
            plan_version=1,
            plan_row_key=row_key,
            plan_account_ref="acct_7013",
            plan_venue="KRX",
            plan_session="regular",
            plan_action="new",
            invalidation_price_krw=4_900,
            policy_version="p1",
            authorization_ref="hk7013:probe",
            expires_at=now + timedelta(hours=1),
            intent_digest="hk7013",
            created_at=now,
        )
    )
    await db.flush()
    child = ExecutionChildRequest(
        intent_id=intent_id,
        idempotency_key=f"hk7013-{symbol}",
        request_digest="d",
        action="submit",
        quantity=1,
        limit_price_krw=5_000,
        state="sending",
        created_at=now,
    )
    db.add(child)
    await db.flush()
    child.state = "accepted"
    child.broker_order_id = order_no
    child.finished_at = now
    await db.commit()
    return head_id, version_id, intent_id, int(phantom.id)


async def _plan_source(db, *, symbol: str, day: date):
    source = await plan_source_module.read_plan_source(
        db,
        Unknowns(),
        market="kr",
        day=day,
        symbols=[symbol],
        as_of=datetime.now(UTC),
    )
    await db.rollback()
    return source


async def _purge_plan_source(
    db, *, symbol: str, head_id, version_id, intent_id
) -> None:
    """Remove the fixture; the plan/intent tables refuse DELETE outright."""
    await purge_test_ledger_rows(db, ExecutionLedger.symbol == symbol)
    await db.rollback()
    await db.execute(sa.text("SET LOCAL session_replication_role = replica"))
    await db.execute(
        delete(ExecutionChildRequest).where(
            ExecutionChildRequest.intent_id == intent_id
        )
    )
    await db.execute(delete(ExecutionIntent).where(ExecutionIntent.id == intent_id))
    await db.execute(
        delete(daily_plan_tables.rows).where(daily_plan_tables.rows.c.symbol == symbol)
    )
    await db.execute(
        delete(daily_plan_tables.versions).where(
            daily_plan_tables.versions.c.id == version_id
        )
    )
    await db.execute(
        delete(daily_plan_tables.heads).where(daily_plan_tables.heads.c.id == head_id)
    )
    await db.commit()


async def test_plan_source_fills_drop_the_quarantined_phantom(
    db_session, monkeypatch
) -> None:
    """hk 7013: ``read_fills`` never counts a quarantined ledger row.

    The reader is nested in ``read_plan_source``; the probe drives the public
    entry point and reads ``filled_orders``. The ``kis_mock`` scope means only
    a ``mock`` ledger row can match, and ``mark_quarantined`` (not the
    eligibility-checked CLI) marks it — the same path the US-lots proof uses.
    """
    tag = uuid.uuid4().hex[:5].upper()
    symbol = f"Q{tag}"
    order_no = f"P{tag}0001"
    ids = None
    try:
        ids = await _seed_plan_source(
            db_session, symbol=symbol, order_no=order_no, day=_PLAN_SOURCE_DAYS["fills"]
        )

        async def counted() -> bool:
            source = await _plan_source(
                db_session, symbol=symbol, day=_PLAN_SOURCE_DAYS["fills"]
            )
            return len(source.filled_orders) == 1

        assert await counted() is True, "the phantom fill is counted before"
        assert (
            await ExecutionLedgerRepository(db_session).mark_quarantined(
                [ids[3]], at=datetime.now(UTC), reason=REASON, actor=ACTOR
            )
            == 1
        )
        await db_session.commit()
        assert await counted() is False, "the quarantined phantom is excluded"
        _drop_filter(monkeypatch, plan_source_module)
        assert await counted() is True, "dropping the filter re-admits it"
    finally:
        if ids is not None:
            await _purge_plan_source(
                db_session,
                symbol=symbol,
                head_id=ids[0],
                version_id=ids[1],
                intent_id=ids[2],
            )


async def test_plan_source_plan_reason_drops_the_quarantined_phantom(
    db_session, monkeypatch
) -> None:
    """hk 7013: through ``read_fills``, quarantine flips the derived reason.

    With the phantom counted the accepted child reads as filled
    (``source_unavailable`` — the buy happened); quarantined, the same child
    is ``unfilled`` at expiry. The "filter dropped" mutant restores the fill.
    """
    tag = uuid.uuid4().hex[:5].upper()
    symbol = f"Q{tag}"
    order_no = f"P{tag}0001"
    as_of = datetime.now(UTC)
    ids = None
    try:
        ids = await _seed_plan_source(
            db_session,
            symbol=symbol,
            order_no=order_no,
            day=_PLAN_SOURCE_DAYS["reason"],
        )

        source = await _plan_source(
            db_session, symbol=symbol, day=_PLAN_SOURCE_DAYS["reason"]
        )
        evidence = source.evidence(symbol, as_of)
        assert evidence.filled is True
        assert plan_source_module.derive_plan_reason(evidence) == "source_unavailable"

        assert (
            await ExecutionLedgerRepository(db_session).mark_quarantined(
                [ids[3]], at=datetime.now(UTC), reason=REASON, actor=ACTOR
            )
            == 1
        )
        await db_session.commit()

        source = await _plan_source(
            db_session, symbol=symbol, day=_PLAN_SOURCE_DAYS["reason"]
        )
        evidence = source.evidence(symbol, as_of)
        assert evidence.filled is False
        assert plan_source_module.derive_plan_reason(evidence) == "unfilled"

        _drop_filter(monkeypatch, plan_source_module)
        source = await _plan_source(
            db_session, symbol=symbol, day=_PLAN_SOURCE_DAYS["reason"]
        )
        assert source.evidence(symbol, as_of).filled is True
    finally:
        if ids is not None:
            await _purge_plan_source(
                db_session,
                symbol=symbol,
                head_id=ids[0],
                version_id=ids[1],
                intent_id=ids[2],
            )


async def test_p2_fill_details_exclude_quarantined_execution(
    db_session, seed, monkeypatch
) -> None:
    scenario = await seed.scenario(
        phantom_venue="NXT", phantom_fill_time_basis="broker_fill_time"
    )

    async def details():
        return await kis_live_p2_adapter.recorded_fill_details(
            symbol=scenario.symbol,
            side="buy",
            order_no=scenario.phantom_order_no,
            claimed_at=TODAY_MORNING,
            fill_price=5000,
        )

    assert "fill_time" in await details()
    await _quarantine(db_session, scenario)
    assert await details() == {}
    _drop_filter(monkeypatch, execution_ledger_model)
    assert "fill_time" in await details()


async def test_candidate_outcome_fills_drop_the_quarantined_phantom(
    db_session, seed, monkeypatch
) -> None:
    """hk 8468: a quarantined accept notice never fills a candidate's order."""
    from app.services.candidate_outcomes import readers as outcome_readers
    from app.services.candidate_outcomes import records as outcome_records

    scenario = await seed.scenario()
    key = outcome_records.order_key(
        broker="kis",
        account_mode="live",
        symbol=scenario.symbol,
        side=scenario.phantom_side,
        currency="KRW",
        order_no=scenario.phantom_order_no,
        sent_at=TODAY_MORNING,
    )

    async def filled() -> bool:
        found = await outcome_readers.read_ledger_fills(db_session, {key}, NOW)
        await db_session.rollback()
        return key in found

    assert await filled()
    await _quarantine(db_session, scenario)
    assert not await filled()
    _drop_filter(monkeypatch, outcome_readers)
    assert await filled()
