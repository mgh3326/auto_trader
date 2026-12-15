"""hk 8004 — SELECT-only readers for the level plan issuer.

``public.level_plans`` / ``public.level_plan_batches`` (hk 7464/8002) are written
only by the level plan producer. This module reads one plan row, the newest
version of a symbol, and the earlier E1 intents of one lock identity with their
journal rows. It never writes, and it imports no broker or order surface: the
ledger evidence reader (:class:`query.SqlLedgerEvidenceReader`) is injected by
the caller.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Final
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.execution_intent import ExecutionChildRequest, ExecutionIntent
from app.services.execution_intent_gateway.decisions import (
    ChildSnapshot,
    IntentSnapshot,
)
from app.services.execution_intent_gateway.store import (
    _child_snapshot,
    _intent_snapshot,
)
from app.services.level_plans import batch_link

#: The level plan markets an E1 v3 intent can bind, by the plan venue it stores.
#: ``US`` is the Toss live regular session (hk 8354). ``NXT`` (market ``kr_nxt``)
#: is bound by a live KIS intent only (hk 8288/8459) and is mapped beside it.
MARKET_OF_VENUE: Final[dict[str, str]] = {"KRX": "kr", "US": "us", "UPBIT": "upbit"}

_PLAN = text(
    """
    SELECT p.id AS plan_id, p.batch_id, p.market, p.symbol, p.plan_version,
           p.scoring_run_id, b.session_date, b.cutoff_at, p.state, p.reason_code,
           p.session, p.venue, p.account_type, p.side, p.rule_version, p.horizon,
           p.trigger_kind, p.trigger_params, p.price_method, p.price_lower,
           p.price_upper, p.quantity, p.valid_until, p.invalidation_price,
           p.mock_only, p.data_cutoff, p.price_params, p.stop_price,
           p.sell_target_price,
           CAST(p.inputs ->> 'scoring_rank' AS integer) AS scoring_rank,
           p.inputs ->> 'scoring_score' AS scoring_score,
           b.market AS batch_market,
           b.params ->> 'scoring_run_id' AS batch_run_id,
           b.params ->> 'account' AS batch_account,
           (SELECT count(*) FROM public.level_plans q
             WHERE q.batch_id = b.id
               AND q.scoring_run_id IS DISTINCT FROM
                   CAST(NULLIF(b.params ->> 'scoring_run_id', '') AS uuid)
           ) AS batch_mismatched_rows,
           (SELECT r.market FROM review.candidate_scoring_runs r
             WHERE r.id = CAST(NULLIF(b.params ->> 'scoring_run_id', '') AS uuid)
           ) AS batch_run_market
      FROM public.level_plans p
      JOIN public.level_plan_batches b ON b.id = p.batch_id
     WHERE p.id = :plan_id
    """
)

_LATEST = text(
    """
    SELECT max(plan_version)
      FROM public.level_plans
     WHERE market = :market AND symbol = :symbol
    """
)


@dataclass(frozen=True, slots=True)
class LevelPlanRow:
    """One stored level plan version, as the producer wrote it.

    A row stored before hk 8002 has every v2 field ``None``; the issuer refuses
    it rather than derive them.
    """

    plan_id: int
    batch_id: int
    market: str
    symbol: str
    plan_version: int
    scoring_run_id: UUID | None
    session_date: date
    cutoff_at: datetime
    state: str
    reason_code: str | None
    session: str | None
    venue: str | None
    account_type: str | None
    side: str | None
    rule_version: str | None
    horizon: str | None
    trigger_kind: str | None
    trigger_params: dict[str, Any] | None
    price_method: str | None
    price_lower: Decimal | None
    price_upper: Decimal | None
    quantity: Decimal | None
    valid_until: datetime | None
    invalidation_price: Decimal | None
    mock_only: bool
    data_cutoff: datetime
    #: The scoring run's rank and score for this symbol (hk 7906 writes both into the
    #: plan's inputs). ``None`` for a plan made without a scoring run: it is funded
    #: after every ranked plan (hk 8027).
    scoring_rank: int | None = None
    scoring_score: str | None = None
    #: hk 8063, a reduce row's own record of its price legs: the order price method's
    #: parameters (``stop_price``, ``max_slippage_bps``), the stop and the take-profit
    #: target. ``None`` on a buy row, which has none of them.
    price_params: dict[str, Any] | None = None
    stop_price: Decimal | None = None
    sell_target_price: Decimal | None = None
    #: hk 9129: why the row's batch is not a verified scoring batch (a closed
    #: :data:`app.services.level_plans.batch_link.LINK_ERRORS` code), read in the
    #: issuance read; ``None`` when the batch, its rows and the stored run agree.
    scoring_link_error: str | None = None


@dataclass(frozen=True, slots=True)
class PriorIntent:
    """An earlier v3 intent on the same lock identity, with its journal.

    ``batch_session_date`` is set for a level plan intent (its batch's session
    date) and ``None`` for a daily_plan-bound one.
    """

    intent: IntentSnapshot
    children: tuple[ChildSnapshot, ...]
    batch_session_date: date | None


def _uuid(value: Any) -> UUID | None:
    return None if value is None else UUID(str(value))


def _decimal(value: Any) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def _json_object(value: Any) -> dict[str, Any] | None:
    """A JSONB column as a dict, whether the driver decoded it or left it as text."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return value if isinstance(value, dict) else None


def _scoring_link_error(row: Mapping[str, Any]) -> str | None:
    """hk 9129: the batch/run link of the plan row's batch (mock sets included)."""
    if row["scoring_run_id"] is None:
        return None  # the issuer already refuses it as ``scoring_run_missing``
    facts = batch_link.BatchFacts(
        batch_id=int(row["batch_id"]),
        market=row["batch_market"],
        batch_run_id=row["batch_run_id"],
        account=row["batch_account"],
        mismatched_rows=int(row["batch_mismatched_rows"] or 0),
        run_market=row["batch_run_market"],
    )
    return batch_link.link_error(
        facts,
        plan_market=row["market"],
        expected_run_id=str(row["scoring_run_id"]),
        live_only=False,
    )


async def latest_level_plan_version(
    session: AsyncSession, *, market: str, symbol: str
) -> int | None:
    """The newest version stored for the symbol: active or watch, any batch."""
    value = (
        await session.execute(_LATEST, {"market": market, "symbol": symbol})
    ).scalar()
    return None if value is None else int(value)


class SqlLevelPlanSource:
    """Reads plan rows and the earlier intents of a lock identity."""

    def __init__(self, session_factory: Callable[[], AsyncSession]) -> None:
        self._session_factory = session_factory

    async def plan(self, plan_id: int) -> LevelPlanRow | None:
        async with self._session_factory() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            row = (
                (await session.execute(_PLAN, {"plan_id": plan_id})).mappings().first()
            )
            await session.rollback()
        if row is None:
            return None
        return LevelPlanRow(
            plan_id=int(row["plan_id"]),
            batch_id=int(row["batch_id"]),
            market=row["market"],
            symbol=row["symbol"],
            plan_version=int(row["plan_version"]),
            scoring_run_id=_uuid(row["scoring_run_id"]),
            session_date=row["session_date"],
            cutoff_at=row["cutoff_at"],
            state=row["state"],
            reason_code=row["reason_code"],
            session=row["session"],
            venue=row["venue"],
            account_type=row["account_type"],
            side=row["side"],
            rule_version=row["rule_version"],
            horizon=row["horizon"],
            trigger_kind=row["trigger_kind"],
            trigger_params=_json_object(row["trigger_params"]),
            price_method=row["price_method"],
            price_lower=_decimal(row["price_lower"]),
            price_upper=_decimal(row["price_upper"]),
            quantity=_decimal(row["quantity"]),
            valid_until=row["valid_until"],
            invalidation_price=_decimal(row["invalidation_price"]),
            mock_only=bool(row["mock_only"]),
            data_cutoff=row["data_cutoff"],
            scoring_rank=(
                None if row["scoring_rank"] is None else int(row["scoring_rank"])
            ),
            scoring_score=(
                None if row["scoring_score"] is None else str(row["scoring_score"])
            ),
            price_params=_json_object(row["price_params"]),
            stop_price=_decimal(row["stop_price"]),
            sell_target_price=_decimal(row["sell_target_price"]),
            scoring_link_error=_scoring_link_error(row),
        )

    async def latest_version(self, *, market: str, symbol: str) -> int | None:
        async with self._session_factory() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            latest = await latest_level_plan_version(
                session, market=market, symbol=symbol
            )
            await session.rollback()
        return latest

    async def intent(self, intent_id: UUID) -> IntentSnapshot | None:
        async with self._session_factory() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            row = await session.scalar(
                select(ExecutionIntent).where(ExecutionIntent.id == intent_id)
            )
            snapshot = None if row is None else _intent_snapshot(row)
            await session.rollback()
        return snapshot

    async def other_intents(
        self, *, account_ref: str, symbol: str, venue: str, exclude: UUID
    ) -> list[PriorIntent]:
        """Every other v3 intent on the lock identity, daily_plan or level plan.

        The same set ``plan_binding.SqlPlanFacts.prior_unsettled`` reads, so the
        issuer and the gateway agree on what "earlier" means.
        """
        async with self._session_factory() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            rows = list(
                await session.scalars(
                    select(ExecutionIntent)
                    .where(
                        ExecutionIntent.schema_version == 3,
                        ExecutionIntent.plan_account_ref == account_ref,
                        ExecutionIntent.symbol == symbol,
                        ExecutionIntent.plan_venue == venue,
                        ExecutionIntent.id != exclude,
                    )
                    .order_by(ExecutionIntent.created_at, ExecutionIntent.id)
                )
            )
            prior = await _prior_intents(session, rows)
            await session.rollback()
        return prior

    async def account_buy_intents(
        self, *, since: datetime, account: str = "kis_mock"
    ) -> list[PriorIntent]:
        """Every kis_mock buy intent, any symbol and any schema, still alive at ``since``.

        These are the intents that can still hold the mock account's cash (hk 8027).
        The mock account is one account, so the filter is the account, not a
        reference: an older intent without a plan binding holds cash like any other,
        and counting it can only reserve more.
        """
        async with self._session_factory() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            rows = list(
                await session.scalars(
                    select(ExecutionIntent)
                    .where(
                        ExecutionIntent.account == account,
                        ExecutionIntent.side == "buy",
                        ExecutionIntent.expires_at >= since,
                    )
                    .order_by(ExecutionIntent.created_at, ExecutionIntent.id)
                )
            )
            prior = await _prior_intents(session, rows)
            await session.rollback()
        return prior


class SqlLiveFacts:
    """hk 8274: the registry stage and the rule-A settlement, read from the DB.

    Each read is its own READ COMMITTED transaction; the registry read takes the
    registry's own advisory lock (``live_authority.SqlStrategyReader``).
    """

    def __init__(
        self,
        session_factory: Callable[[], AsyncSession],
        *,
        environment: Mapping[str, str] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._environment = os.environ if environment is None else environment

    async def strategy_live(self, strategy: str, *, market: str) -> bool:
        from app.services.execution_intent_gateway.live_authority import (
            SqlStrategyReader,
            check_live_strategy,
        )

        async with self._session_factory() as session:
            try:
                return await check_live_strategy(
                    SqlStrategyReader(session), strategy=strategy, market=market
                )
            finally:
                await session.rollback()

    async def settled(self, roots: Sequence[str]) -> Mapping[str, Any]:
        from app.services.execution_intent_gateway.kis_live_final_fill import (
            read_live_settlement,
        )

        async with self._session_factory() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            try:
                return await read_live_settlement(session, roots)
            finally:
                await session.rollback()

    def nxt_send_enabled(self) -> bool:
        """hk 8459: both default-off NXT send switches, read at each issue."""
        from app.services.execution_intent_gateway.live_authority import (
            kis_live_nxt_sendable,
        )

        return kis_live_nxt_sendable(self._environment)

    async def pilot_killed(self, *, now: datetime) -> bool:
        """hk 8459: the P2 journal's own read of its permanent ``kill`` event."""
        from app.services.kis_live_p2_journal import PilotJournal

        journal = PilotJournal(session_factory=self._session_factory)
        return (await journal.snapshot(now)).killed

    async def nxt_eligible(self, symbol: str, *, now: datetime) -> bool:
        """hk 8459: the P2 runner's rule (``kis_live_p2_adapter.nxt_eligible``),
        read here without the order adapter; a test keeps the two answers equal.
        """
        from app.services.kr_symbol_universe_service import get_kr_nxt_tradability

        async with self._session_factory() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            try:
                found = await get_kr_nxt_tradability([symbol], db=session)
            finally:
                await session.rollback()
        evidence = found.get(symbol)
        return (
            evidence is not None
            and evidence.nxt_tradable
            and not evidence.is_stale(now=now)
        )


def select_upbit_ledger_rows(
    rows: Sequence[Any],
    *,
    order_uuid: str,
    symbol: str,
    side: str,
    final: Decimal | None,
    final_state: str | None,
) -> list[Any]:
    """Select one proven representation of an Upbit final aggregate and its trades.

    The ledger keeps both forms. Only a complete, matching broker trade list can
    prove that a reconciler aggregate and its individual rows are the same fills.
    """
    from app.services.execution_ledger.normalizers import (
        _parse_filled_at,
        _upbit_trade_fill_seq,
    )
    from app.services.execution_ledger.supersede import supersede_provisional

    effective, _ = supersede_provisional(rows)
    if len(effective) < 2:
        return effective

    def raw_header(row: Any) -> dict[str, Any] | None:
        raw = getattr(row, "raw_payload_json", None)
        if not isinstance(raw, dict) or getattr(row, "source", None) != "reconciler":
            return None
        try:
            quantity = Decimal(str(raw.get("executed_volume")))
        except (ValueError, ArithmeticError):
            return None
        if (
            raw.get("uuid") != order_uuid
            or raw.get("market") != symbol
            or raw.get("side") != ("bid" if side == "buy" else "ask")
            or final_state not in {"done", "cancel"}
            or raw.get("state") != final_state
            or final is None
            or not final.is_finite()
            or quantity != final
        ):
            return None
        return raw

    aggregates = []
    for row in effective:
        if getattr(row, "fill_seq", None) != 0:
            continue
        raw = getattr(row, "raw_payload_json", None)
        if getattr(row, "source", None) == "reconciler" and isinstance(raw, dict):
            trades = raw.get("trades")
            if trades is not None and not isinstance(trades, list):
                raise ValueError("invalid Upbit trade list")
            if not trades:
                if raw_header(row) is None:
                    raise ValueError("unproven Upbit aggregate")
                aggregates.append(row)
    if not aggregates:
        # A seq=0 reconciler with an unreadable payload might be an aggregate;
        # do not silently add it to other rows.
        if any(
            getattr(row, "fill_seq", None) == 0
            and getattr(row, "source", None) == "reconciler"
            and not isinstance(getattr(row, "raw_payload_json", None), dict)
            for row in effective
        ):
            raise ValueError("ambiguous Upbit aggregate")
        return effective
    if len(aggregates) != 1 or final is None:
        raise ValueError("ambiguous Upbit aggregate")
    aggregate = aggregates[0]
    if Decimal(str(aggregate.filled_qty)) != final:
        raise ValueError("aggregate does not match final broker quantity")

    details = [row for row in effective if row is not aggregate]
    reference: dict[int, tuple[str, Decimal, Decimal, str | None]] | None = None
    seen: set[int] = set()
    for row in details:
        raw = raw_header(row)
        trades = None if raw is None else raw.get("trades")
        if not isinstance(trades, list) or not trades:
            raise ValueError("missing Upbit trade detail")
        parsed: dict[int, tuple[str, Decimal, Decimal, str | None]] = {}
        for trade in trades:
            if not isinstance(trade, dict) or not isinstance(trade.get("uuid"), str):
                raise ValueError("invalid Upbit trade")
            trade_id = trade["uuid"].strip()
            try:
                volume = Decimal(str(trade.get("volume")))
                funds = Decimal(str(trade.get("funds")))
            except (ValueError, ArithmeticError) as exc:
                raise ValueError("invalid Upbit trade volume") from exc
            seq = _upbit_trade_fill_seq(trade_id)
            trade_time = trade.get("created_at")
            if (
                not trade_id
                or not volume.is_finite()
                or volume <= 0
                or not funds.is_finite()
                or funds <= 0
                or (trade_time is not None and not isinstance(trade_time, str))
                or seq in parsed
            ):
                raise ValueError("ambiguous Upbit trades")
            parsed[seq] = (trade_id, volume, funds, trade_time)
        if sum((value[1] for value in parsed.values()), Decimal(0)) != final:
            raise ValueError("incomplete Upbit trades")
        if reference is not None and parsed != reference:
            raise ValueError("inconsistent Upbit trade lists")
        reference = parsed
        seq = getattr(row, "fill_seq", None)
        if (
            seq not in parsed
            or seq in seen
            or Decimal(str(row.filled_qty)) != parsed[seq][1]
        ):
            raise ValueError("Upbit ledger trade mismatch")
        _, volume, funds, trade_time = parsed[seq]
        try:
            # Match the existing normalizer's float calculation and the ledger's
            # Numeric(20, 8) storage, then verify the exposed price and timestamp.
            expected_price = Decimal(str(float(funds) / float(volume))).quantize(
                Decimal("0.00000001"), rounding=ROUND_HALF_UP
            )
            expected_time = _parse_filled_at(trade_time or raw.get("created_at"))
            if (
                Decimal(str(row.filled_price)) != expected_price
                or row.filled_at != expected_time
            ):
                raise ValueError("Upbit ledger trade mismatch")
        except (ArithmeticError, TypeError, ValueError) as exc:
            raise ValueError("Upbit ledger trade mismatch") from exc
        seen.add(seq)
    if reference is None or seen != set(reference):
        raise ValueError("incomplete Upbit ledger trades")
    return details


async def upbit_settled_in_session(
    session: AsyncSession, intent: IntentSnapshot, children: Sequence[ChildSnapshot]
) -> dict[str, Decimal]:
    """Only final broker evidence agreeing with the effective ledger settles a submit."""
    from app.models.execution_ledger import ExecutionLedger, execution_ledger_in_effect
    from app.models.execution_mandates import ExecutionChildOrderEvidence
    from app.services.execution_ledger.supersede import supersede_provisional
    from app.services.strategy_sleeves.store import sleeve_symbol

    submits = [child for child in children if child.action == "submit"]
    if not submits:
        return {}
    evidence = await session.scalars(
        select(ExecutionChildOrderEvidence).where(
            ExecutionChildOrderEvidence.child_id.in_(
                [child.child_id for child in submits]
            )
        )
    )
    by_id = {row.child_id: row for row in evidence}
    uuids = [str(row.order_uuid) for row in by_id.values() if row.order_uuid]
    ambiguous_uuids: set[str] = set()
    if uuids and intent.schema_version == 3:
        from app.models.execution_intent import ExecutionChildRequest, ExecutionIntent

        owners: dict[str, set[int]] = {}
        evidence_owners = await session.scalars(
            select(ExecutionChildOrderEvidence).where(
                ExecutionChildOrderEvidence.order_uuid.in_(uuids)
            )
        )
        for owner in evidence_owners:
            owners.setdefault(str(owner.order_uuid), set()).add(owner.child_id)
        journal_owners = await session.scalars(
            select(ExecutionChildRequest)
            .join(
                ExecutionIntent, ExecutionIntent.id == ExecutionChildRequest.intent_id
            )
            .where(
                ExecutionIntent.account == "upbit_live",
                ExecutionChildRequest.broker_order_id.in_(uuids),
                ExecutionChildRequest.action == "submit",
            )
        )
        for owner in journal_owners:
            owners.setdefault(str(owner.broker_order_id), set()).add(owner.id)
        ambiguous_uuids = {
            uuid for uuid, child_ids in owners.items() if len(child_ids) > 1
        }
    ledger = []
    if uuids:
        statement = select(ExecutionLedger).where(
            ExecutionLedger.broker == "upbit",
            ExecutionLedger.account_mode == "live",
            ExecutionLedger.broker_order_id.in_(uuids),
            execution_ledger_in_effect(),
        )
        if intent.schema_version != 3:
            statement = statement.where(ExecutionLedger.currency == "KRW")
        ledger = list(await session.scalars(statement))
    settled: dict[str, Decimal] = {}
    for child in submits:
        row = by_id.get(child.child_id)
        if row is None or row.broker_state not in {"done", "cancel"}:
            continue
        order_uuid = str(row.order_uuid or "").strip()
        if (
            not order_uuid
            or (child.broker_order_id and child.broker_order_id != order_uuid)
            or order_uuid in ambiguous_uuids
        ):
            continue
        try:
            filled = Decimal(str(row.executed_volume))
        except (ArithmeticError, ValueError):
            continue
        if (
            child.quantity_decimal is None
            or not filled.is_finite()
            or filled < 0
            or filled > child.quantity_decimal
        ):
            continue
        order_rows = [
            item for item in ledger if str(item.broker_order_id) == order_uuid
        ]
        if any(
            item.side != intent.side
            or item.currency != "KRW"
            or str(getattr(item.instrument_type, "value", item.instrument_type))
            != "crypto"
            or intent.symbol
            not in {
                sleeve_symbol(value, "crypto")
                for value in (item.symbol, item.raw_symbol)
                if value
            }
            or (
                intent.schema_version == 3
                and any(
                    sleeve_symbol(value, "crypto") != intent.symbol
                    for value in (item.symbol, item.raw_symbol)
                    if value
                )
            )
            for item in order_rows
        ):
            continue
        try:
            if intent.schema_version == 3:
                effective = select_upbit_ledger_rows(
                    order_rows,
                    order_uuid=order_uuid,
                    symbol=intent.symbol,
                    side=intent.side,
                    final=filled,
                    final_state=row.broker_state,
                )
            else:
                effective, _ = supersede_provisional(order_rows)
        except ValueError:
            continue
        total = sum((Decimal(str(item.filled_qty)) for item in effective), Decimal(0))
        if total != filled:
            continue
        settled[child.idempotency_key] = filled
    return settled


class SqlUpbitFacts(SqlLiveFacts):
    """Registry authority and final Upbit broker evidence for the issuer."""

    async def upbit_settled(
        self, intent: IntentSnapshot, children: Sequence[ChildSnapshot]
    ) -> dict[str, Decimal]:
        async with self._session_factory() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            try:
                return await upbit_settled_in_session(session, intent, children)
            finally:
                await session.rollback()


class SqlTossFacts:
    """hk 8354: the registry stage and the Toss settlement, read from the DB.

    The settlement is the reconciled ``review.toss_live_order_ledger`` terminal
    order detail agreeing with ``execution_ledger_in_effect``
    (:func:`toss_live_final_fill.read_toss_settlement`). Each read is its own READ
    ONLY transaction.
    """

    def __init__(self, session_factory: Callable[[], AsyncSession]) -> None:
        self._session_factory = session_factory

    async def strategy_live(self, strategy: str, *, market: str) -> bool:
        from app.services.execution_intent_gateway.live_authority import (
            SqlStrategyReader,
            check_live_strategy,
        )

        async with self._session_factory() as session:
            try:
                return await check_live_strategy(
                    SqlStrategyReader(session), strategy=strategy, market=market
                )
            finally:
                await session.rollback()

    async def settled(self, orders: Mapping[str, str]) -> Mapping[str, Any]:
        from app.services.execution_intent_gateway.toss_live_final_fill import (
            read_toss_settlement,
        )

        async with self._session_factory() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            try:
                return await read_toss_settlement(session, orders)
            finally:
                await session.rollback()


class SqlAlpacaPaperFacts:
    def __init__(self, session_factory: Callable[[], AsyncSession]) -> None:
        self._session_factory = session_factory

    async def strategy_live(self, strategy: str, *, market: str) -> bool:
        from app.services.execution_intent_gateway.live_authority import (
            SqlStrategyReader,
            check_alpaca_paper_strategy,
        )

        if market != "us":
            return False
        async with self._session_factory() as session:
            return await check_alpaca_paper_strategy(
                SqlStrategyReader(session), strategy
            )

    async def settled(self, orders: Mapping[str, str]) -> Mapping[str, Any]:
        raise RuntimeError("Alpaca paper uses paper journal evidence")


async def _prior_intents(
    session: AsyncSession, rows: Sequence[ExecutionIntent]
) -> list[PriorIntent]:
    """The journal of each intent row, and the session date of its level plan batch."""
    batch_ids = {
        row.level_plan_batch_id for row in rows if row.level_plan_batch_id is not None
    }
    dates: dict[int, date] = {}
    if batch_ids:
        found = await session.execute(
            text(
                "SELECT id, session_date FROM public.level_plan_batches "
                "WHERE id = ANY(:ids)"
            ),
            {"ids": sorted(batch_ids)},
        )
        dates = {int(i): d for i, d in found.all()}
    prior: list[PriorIntent] = []
    for row in rows:
        children = tuple(
            _child_snapshot(child)
            for child in await session.scalars(
                select(ExecutionChildRequest)
                .where(ExecutionChildRequest.intent_id == row.id)
                .order_by(ExecutionChildRequest.id)
            )
        )
        prior.append(
            PriorIntent(
                intent=_intent_snapshot(row),
                children=children,
                batch_session_date=(
                    None
                    if row.level_plan_batch_id is None
                    else dates.get(int(row.level_plan_batch_id))
                ),
            )
        )
    return prior
