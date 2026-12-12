"""hk 8004 — fakes shared by the level plan issuer and trigger tests.

No database, no broker. ``FakeSource`` answers the issuer's reads from a
``LevelTable`` (the producer's ``public.level_plans``) and the in-memory journal;
``FakeEvidence`` answers the kis_mock ledger evidence read; ``MemoryWriter`` is
``store_intent`` (same digest again is a no-op, another digest is a conflict).
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from app.schemas.execution_intent import (
    LevelPlanIntentV3,
    LevelPlanReduceIntentV3,
    LiveKisLevelPlanIntentV3,
    TossLiveLevelPlanIntentV3,
    contract_digest,
)
from app.services.execution_intent_gateway.decisions import (
    ChildSnapshot,
    IntentSnapshot,
)
from app.services.execution_intent_gateway.level_plan_funding import (
    AccountLockBusy,
    AccountLockLost,
    CashRead,
    CashUnknown,
    Funding,
    FundingEntry,
    HeldLock,
)
from app.services.execution_intent_gateway.level_plan_source import (
    LevelPlanRow,
    PriorIntent,
)
from app.services.execution_intent_gateway.plan_binding import (
    snapshot_of_level_plan,
    snapshot_of_level_plan_reduce,
)
from app.services.execution_intent_gateway.query import LedgerEvidence, LedgerOrder
from app.services.execution_intent_gateway.store import IntentConflict
from tests.services.execution_intent_gateway.support import MemoryGatewayStore

KST = ZoneInfo("Asia/Seoul")
#: 10:00 KST on a Wednesday trading day.
NOW = datetime(2026, 12, 2, 1, 0, tzinfo=UTC)
DAY = date(2026, 12, 2)
DAY_TEXT = "20261202"
SCORING_RUN = UUID("11111111-1111-4111-8111-111111111111")
ACCOUNT = "acct_" + "a" * 32
SYMBOL = "123456"


def fake_close(day: date) -> tuple[str, datetime | None]:
    """Every day is a session that closes at 15:30 KST (06:30 UTC)."""
    return "open", datetime.combine(day, time(15, 30), KST).astimezone(UTC)


def plan_row(**overrides: Any) -> LevelPlanRow:
    values: dict[str, Any] = {
        "plan_id": 90001,
        "batch_id": 4101,
        "market": "kr",
        "symbol": SYMBOL,
        "plan_version": 3,
        "scoring_run_id": SCORING_RUN,
        "session_date": DAY,
        "cutoff_at": datetime(2026, 12, 2, 0, 52, tzinfo=UTC),
        "state": "active",
        "reason_code": None,
        "session": "krx_regular",
        "venue": "KRX",
        "account_type": "mock",
        "side": "buy",
        "rule_version": "level-plan-v1",
        "horizon": "short",
        "trigger_kind": "ask_at_or_below",
        "trigger_params": {"price": "10000"},
        "price_method": "limit_at_plan",
        "price_lower": Decimal("10000"),
        "price_upper": Decimal("10200"),
        "quantity": Decimal("150"),
        "valid_until": datetime(2026, 12, 8, 14, 59, tzinfo=UTC),
        "invalidation_price": Decimal("9400"),
        "mock_only": True,
        "data_cutoff": datetime(2026, 12, 2, 0, 52, tzinfo=UTC),
    }
    values.update(overrides)
    return LevelPlanRow(**values)


class LevelTable:
    """``public.level_plans``: rows by id, newest version per (market, symbol)."""

    def __init__(self, *rows: LevelPlanRow) -> None:
        self.rows: dict[int, LevelPlanRow] = {row.plan_id: row for row in rows}
        self.reads: list[str] = []

    def add(self, **overrides: Any) -> LevelPlanRow:
        """A new version of the symbol: the next id and the next plan version."""
        symbol = overrides.get("symbol", SYMBOL)
        versions = [r.plan_version for r in self.rows.values() if r.symbol == symbol]
        values: dict[str, Any] = {
            "plan_id": max(self.rows, default=90000) + 1,
            "plan_version": max(versions, default=0) + 1,
        }
        values.update(overrides)
        row = plan_row(**values)
        self.rows[row.plan_id] = row
        return row

    def latest(self, market: str, symbol: str) -> int | None:
        versions = [
            r.plan_version
            for r in self.rows.values()
            if r.market == market and r.symbol == symbol
        ]
        return max(versions, default=None)


class FakeSource:
    """The issuer's reads over a ``LevelTable`` and the in-memory journal."""

    def __init__(
        self,
        table: LevelTable,
        store: MemoryGatewayStore,
        *,
        events: list[str] | None = None,
    ) -> None:
        self.table = table
        self.store = store
        self.events = events if events is not None else []

    async def plan(self, plan_id: int) -> LevelPlanRow | None:
        self.events.append(f"plan:{plan_id}")
        return self.table.rows.get(plan_id)

    async def latest_version(self, *, market: str, symbol: str) -> int | None:
        return self.table.latest(market, symbol)

    async def intent(self, intent_id: UUID) -> IntentSnapshot | None:
        return self.store.intents.get(intent_id)

    async def other_intents(
        self, *, account_ref: str, symbol: str, venue: str, exclude: UUID
    ) -> list[PriorIntent]:
        found = []
        for intent in self.store.intents.values():
            if (
                intent.intent_id == exclude
                or intent.schema_version != 3
                or (intent.plan_account_ref, intent.symbol, intent.plan_venue)
                != (account_ref, symbol, venue)
            ):
                continue
            session = None
            if intent.level_plan_id is not None:
                row = self.table.rows.get(intent.level_plan_id)
                session = None if row is None else row.session_date
            found.append(
                PriorIntent(
                    intent=intent,
                    children=tuple(self.store._of(intent.intent_id)),
                    batch_session_date=session,
                )
            )
        return found

    async def account_buy_intents(
        self, *, since: datetime, account: str = "kis_mock"
    ) -> list[PriorIntent]:
        found = []
        for intent in self.store.intents.values():
            if (
                intent.account != account
                or intent.side != "buy"
                or intent.expires_at < since
            ):
                continue
            session = None
            if intent.level_plan_id is not None:
                row = self.table.rows.get(intent.level_plan_id)
                session = None if row is None else row.session_date
            found.append(
                PriorIntent(
                    intent=intent,
                    children=tuple(self.store._of(intent.intent_id)),
                    batch_session_date=session,
                )
            )
        return found


class FakeEvidence:
    """The kis_mock ledger evidence: set ``ledger`` (by order root) and ``filled``."""

    def __init__(self, *, events: list[str] | None = None) -> None:
        self.ledger: dict[str, tuple[LedgerOrder, ...]] = {}
        self.filled: dict[tuple[str, str], int] = {}
        self.events = events if events is not None else []
        self.reads: list[UUID] = []

    def working(self, root: str, order_no: str, *, filled: int = 0) -> None:
        self.ledger[root] = (
            LedgerOrder(
                order_no=order_no,
                status="accepted",
                lifecycle_state="accepted",
                filled_qty=filled,
            ),
        )
        if filled:
            self.filled[(order_no, DAY_TEXT)] = filled

    def settled(self, root: str, order_no: str, *, filled: int = 0) -> None:
        """The broker confirmed a cancel (or the order was fully reconciled)."""
        self.ledger[root] = (
            LedgerOrder(
                order_no=order_no,
                status="accepted",  # the column allows accepted/rejected/unknown
                lifecycle_state="cancelled",
                filled_qty=filled,
                broker_cancel_confirmed=True,
            ),
        )
        if filled:
            self.filled[(order_no, DAY_TEXT)] = filled
        else:
            self.filled.pop((order_no, DAY_TEXT), None)

    async def read(
        self, intent: IntentSnapshot, children: Sequence[ChildSnapshot]
    ) -> LedgerEvidence:
        self.reads.append(intent.intent_id)
        self.events.append(f"read:{intent.intent_id}")
        return LedgerEvidence(
            orders_by_root=dict(self.ledger),
            filled_by_order_day=dict(self.filled),
            fill_floor_by_order_day=dict(self.filled),
        )


class MemoryWriter:
    """``SqlAlchemyGatewayStore.store_intent`` over the in-memory journal."""

    def __init__(
        self, store: MemoryGatewayStore, *, events: list[str] | None = None
    ) -> None:
        self.store = store
        self.stored: list[
            LevelPlanIntentV3
            | LevelPlanReduceIntentV3
            | LiveKisLevelPlanIntentV3
            | TossLiveLevelPlanIntentV3
        ] = []
        self.digests: dict[UUID, str] = {}
        self.events = events if events is not None else []

    async def store_intent(
        self,
        intent: (
            LevelPlanIntentV3
            | LevelPlanReduceIntentV3
            | LiveKisLevelPlanIntentV3
            | TossLiveLevelPlanIntentV3
        ),
        *,
        now: datetime,
        quote_observed_at: datetime | None = None,
        quote_max_age_seconds: int | None = None,
    ) -> None:
        digest = contract_digest(intent)
        known = self.digests.get(intent.intent_id)
        if known is not None and known != digest:
            raise IntentConflict("intent id is stored with different contents")
        if known is None:
            self.digests[intent.intent_id] = digest
            self.stored.append(intent)
            self.store.intents[intent.intent_id] = (
                snapshot_of_level_plan_reduce(intent)
                if isinstance(intent, LevelPlanReduceIntentV3)
                else snapshot_of_level_plan(intent)
            )
            self.events.append(f"store:{intent.intent_id}")


def with_plan(snapshot: IntentSnapshot, **overrides: Any) -> IntentSnapshot:
    return replace(snapshot, **overrides)


# --- funding (hk 8027) -------------------------------------------------------------


class FakeCash:
    """The account's orderable cash. ``krw`` can be changed between rounds (the
    broker debits a fill and credits a cancel); ``error`` makes the read unknown.
    """

    def __init__(
        self,
        krw: int = 1_000_000_000,
        *,
        error: str | None = None,
        read_at: datetime = NOW,
    ) -> None:
        self.krw = krw
        self.error = error
        self.read_at = read_at
        self.reads = 0

    async def read(self) -> CashRead:
        self.reads += 1
        if self.error is not None:
            raise CashUnknown(self.error)
        return CashRead(orderable_krw=self.krw, read_at=self.read_at)


class FakeLease:
    """What a round holds: ``check`` fails once the lock was lost."""

    def __init__(self, lock: FakeLock, account_ref: str) -> None:
        self._lock = lock
        self._account_ref = account_ref

    async def check(self) -> None:
        self._lock.checks += 1
        self._lock.events.append(f"check:{self._account_ref}")
        if self._lock.lost_after is not None and (
            self._lock.checks > self._lock.lost_after
        ):
            raise AccountLockLost(self._account_ref)


class FakeLock:
    """Records that a round held the account lock around its work."""

    def __init__(self, events: list[str] | None = None) -> None:
        self.events = events if events is not None else []
        self.held: list[str] = []
        #: Another round holds the account for the whole wait.
        self.busy = False
        #: ``check`` passes this many times, then the lock is lost (``None``: never).
        self.lost_after: int | None = None
        self.checks = 0

    @contextlib.asynccontextmanager
    async def hold(self, account_ref: str) -> AsyncIterator[HeldLock]:
        if self.busy:
            raise AccountLockBusy(account_ref)
        self.held.append(account_ref)
        self.events.append(f"lock:{account_ref}")
        try:
            yield FakeLease(self, account_ref)
        finally:
            self.events.append(f"unlock:{account_ref}")


class MemoryRecorder:
    def __init__(self) -> None:
        self.entries: list[FundingEntry] = []

    async def record(self, entries: Sequence[FundingEntry]) -> None:
        self.entries.extend(entries)


def make_funding(
    cash: FakeCash | None = None,
    *,
    lock: FakeLock | None = None,
    recorder: MemoryRecorder | None = None,
    account: str = "kis_mock",
) -> Funding:
    return Funding(
        cash=cash or FakeCash(),
        lock=lock or FakeLock(),
        recorder=recorder,
        account=account,
    )
