"""hk 8027 / hk 8061 — the I/O behind :mod:`level_plan_funding`: lock, cash read, record.

* :class:`SqlAccountLock` — one funding round per account at a time, across
  processes: a PostgreSQL **session-level** advisory lock on a **dedicated**
  connection, committed right after it is taken. The earlier transaction-scoped
  form kept a backend ``idle in transaction`` for the whole round, so a server
  ``idle_in_transaction_session_timeout`` shorter than the round would kill it and
  release the lock silently while the round went on (hk 8061; the same hazard the
  Telegram callback inbox documents as R30). Taking, committing, releasing and
  invalidating a possibly-locked backend are that inbox's hardened
  ``PostgresJobAdvisoryLock``; this module adds the one thing the funding round
  needs on top: :meth:`HeldLock.check`, which proves the lock is still the round's
  own by asking the same backend for its pid. The lock is *tried*, not waited for,
  so a waiting round holds no pooled connection.
* :class:`KisMockCashReader` — the configured kis_mock account's orderable cash,
  read from ``inquire-balance`` (``is_mock=True`` fixed). It reads the broker row
  itself rather than ``KISClient.inquire_domestic_cash_balance``'s summary, whose
  ``stck_cash_ord_psbl_amt`` falls back to ``0.0`` when the field is blank: a blank
  figure must stay unknown here.
* :class:`KisMockReduceQuantityReader` — the completed mock balance less open
  ledger sells, in-flight E1 sells and protected shares. Missing evidence refuses
  issuance.
* :class:`SqlFundingRecorder` — appends the decisions to
  ``review.level_plan_funding_decisions``. The record is evidence, not authority:
  a missing table or a failed insert is logged and the round carries on, because
  the intent (or its absence) is what the gateway acts on.

The broker client is imported inside the read, as the forwarder does, so importing
this module reaches no broker.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Final, Protocol

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timezone import KST, now_kst
from app.models.execution_intent import ExecutionChildRequest, ExecutionIntent
from app.models.review import KISMockOrderLedger
from app.services.execution_intent_gateway.kis_mock_forwarder import (
    order_correlation_id,
)
from app.services.execution_intent_gateway.level_plan_funding import (
    AccountLockBusy,
    AccountLockLost,
    CashRead,
    CashUnknown,
    FundingEntry,
    HeldLock,
    parse_orderable_cash,
)
from app.services.execution_intent_gateway.level_plan_issuer import LevelPlanRefused
from app.services.execution_intent_gateway.plan_binding import ledger_row_settled
from app.services.execution_intent_gateway.store import account_barrier_key
from app.services.kis_mock_level_plan_holdings import read_confirmed_mock_quantities
from app.services.order_proposals.callback_inbox.locks import PostgresJobAdvisoryLock

logger = logging.getLogger(__name__)

LOCK_PREFIX: Final = "review.level_plan_funding:"

_BACKEND_PID = text("SELECT pg_backend_pid()")
_BARRIER_WAIT = text("SELECT pg_advisory_xact_lock(CAST(:key AS bigint))")

_INSERT = text(
    """
    INSERT INTO review.level_plan_funding_decisions
        (round_id, account_ref, plan_id, plan_version, symbol, scoring_run_id,
         scoring_rank, scoring_score, requested_krw, outcome, reason, cash_krw,
         cash_read_at, reserved_krw, available_krw, intent_id, decided_at)
    VALUES
        (:round_id, :account_ref, :plan_id, :plan_version, :symbol, :scoring_run_id,
         :scoring_rank, :scoring_score, :requested_krw, :outcome, :reason, :cash_krw,
         :cash_read_at, :reserved_krw, :available_krw, :intent_id, :decided_at)
    """
)


def account_lock_key(account_ref: str) -> int:
    """The signed 64-bit advisory key of an account: a pure function of its reference."""
    digest = hashlib.sha256(f"{LOCK_PREFIX}{account_ref}".encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


class LockBackend(Protocol):
    """One attempt at the account lock. ``PostgresJobAdvisoryLock`` plus a liveness read."""

    async def try_acquire(self, key: int) -> bool: ...

    async def release(self, key: int) -> None: ...

    async def holds(self) -> bool:
        """``True`` only if the backend that took the lock is still this one."""
        ...


class AccountLockBackend(PostgresJobAdvisoryLock):
    """A session-level advisory lock that remembers which backend took it.

    A SQLAlchemy connection whose backend was killed may transparently reconnect on
    its next use, to a *new* backend that holds no lock, so "the query worked" proves
    nothing. The backend pid, read right after the lock was taken (and committed, so
    the backend is not idle in a transaction), is what a later read is compared to:
    a session-level lock lives exactly as long as the backend that took it.
    """

    def __init__(self) -> None:
        super().__init__()
        self._pid: int | None = None
        self._key: int | None = None

    def proof(self) -> tuple[int, int] | None:
        """``(key, backend pid)`` of the held lock, for the store's commit check."""
        if self._key is None or self._pid is None:
            return None
        return self._key, self._pid

    async def _read_pid(self) -> int:
        connection = self._connection
        if connection is None:
            raise RuntimeError("the lock is not held")
        pid = int((await connection.execute(_BACKEND_PID)).scalar_one())
        # Close the transaction the read opened: the backend must not sit idle in one.
        await connection.commit()
        return pid

    async def try_acquire(self, key: int) -> bool:
        if not await super().try_acquire(key):
            return False
        try:
            # Wait out any intent insert of a round that lost this lock: it holds
            # the shared barrier until its commit, so reservations read after this
            # include it (or it found the lock gone and stored nothing).
            connection = self._connection
            if connection is None:
                raise RuntimeError("the lock is not held")
            await connection.execute(_BARRIER_WAIT, {"key": account_barrier_key(key)})
            self._pid = await self._read_pid()
            self._key = key
        except BaseException:
            # The lock is taken but its owner is unknown: give it back, never keep it.
            try:
                await self.release(key)
            finally:
                self._pid = None
            raise
        return True

    async def holds(self) -> bool:
        if self._connection is None or self._pid is None:
            return False
        try:
            return await self._read_pid() == self._pid
        except Exception:  # noqa: BLE001 - a backend that cannot answer does not hold
            return False


class _Lease:
    """What a round holds while it holds the account."""

    def __init__(self, backend: LockBackend, account_ref: str) -> None:
        self._backend = backend
        self._account_ref = account_ref

    async def check(self) -> None:
        if not await self._backend.holds():
            raise AccountLockLost(self._account_ref)

    def proof(self) -> tuple[int, int] | None:
        proof = getattr(self._backend, "proof", None)
        return proof() if callable(proof) else None


class SqlAccountLock:
    """The per-account lock, taken without waiting on a pooled connection.

    The lock is *tried* on a dedicated connection; a loser gives that connection
    back before it sleeps and tries again, so a round that waits holds none. (A
    blocking ``pg_advisory_lock`` would make every waiter hold one, and the round
    that holds the lock needs more connections to finish.) The winner keeps its
    connection, and with it the lock, until the body ends; release unlocks, or
    terminates the backend when it cannot prove the unlock. After ``timeout``
    seconds the wait ends in :class:`AccountLockBusy`.

    ``backend`` makes one attempt's lock object; the default is
    :class:`AccountLockBackend`.
    """

    def __init__(
        self,
        backend: Callable[[], LockBackend] = AccountLockBackend,
        *,
        timeout: float = 20.0,
        first_backoff: float = 0.05,
        max_backoff: float = 0.5,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._backend = backend
        self._timeout = timeout
        self._first = first_backoff
        self._max = max_backoff
        self._clock = clock
        self._sleep = sleep

    @asynccontextmanager
    async def hold(self, account_ref: str) -> AsyncIterator[HeldLock]:
        key = account_lock_key(account_ref)
        deadline = self._clock() + self._timeout
        backoff = self._first
        while True:
            backend = self._backend()
            if await backend.try_acquire(key):
                try:
                    yield _Lease(backend, account_ref)
                finally:
                    await backend.release(key)
                return
            if self._clock() + backoff > deadline:
                raise AccountLockBusy(account_ref)
            await self._sleep(backoff)
            backoff = min(self._max, backoff * 2)


class KisMockCashReader:
    """The mock account's orderable cash. ``client`` is injectable for tests."""

    def __init__(
        self,
        *,
        client: Any | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._client = client
        self._clock = clock

    async def read(self) -> CashRead:
        try:
            client = self._client
            if client is None:
                from app.services.brokers.kis.client import KISClient

                client = KISClient(is_mock=True)
            summary = await client.inquire_domestic_cash_balance(is_mock=True)
        except Exception as exc:  # noqa: BLE001 - any failed read is "unknown"
            logger.warning(
                "kis_mock orderable cash read failed: error_class=%s",
                type(exc).__name__,
            )
            raise CashUnknown("cash_read_failed") from exc
        raw = summary.get("raw") if isinstance(summary, dict) else None
        return CashRead(orderable_krw=parse_orderable_cash(raw), read_at=self._clock())


async def _upbit_account_rows(
    fetch: Callable[[], Awaitable[Any]] | None,
) -> list[dict[str, Any]]:
    if fetch is None:
        from app.services.brokers.upbit.client import fetch_my_coins

        fetch = fetch_my_coins
    rows = await fetch()
    if not isinstance(rows, list) or any(
        not isinstance(row, dict) or not isinstance(row.get("currency"), str)
        for row in rows
    ):
        raise ValueError("unreadable Upbit accounts")
    return rows


def _upbit_balance(value: Any) -> Decimal:
    if value is None or isinstance(value, (bool, float)):
        raise ValueError("unreadable Upbit balance")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("unreadable Upbit balance") from exc
    if not number.is_finite() or number < 0 or number > Decimal("9000000000000000000"):
        raise ValueError("invalid Upbit balance")
    if number != number.quantize(Decimal("0.00000001")):
        raise ValueError("unrepresentable Upbit balance")
    return number.quantize(Decimal("0.00000001"))


class UpbitCashReader:
    """Read the raw KRW orderable balance, never a missing-as-zero summary."""

    def __init__(
        self,
        *,
        fetch: Callable[[], Awaitable[Any]] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._fetch = fetch
        self._clock = clock

    async def read(self) -> CashRead:
        try:
            rows = await _upbit_account_rows(self._fetch)
        except Exception as exc:  # noqa: BLE001 - failed read is unknown
            raise CashUnknown("cash_read_failed") from exc
        krw = [row for row in rows if row["currency"] == "KRW"]
        if not krw:
            raise CashUnknown("cash_field_missing")
        if len(krw) != 1:
            raise CashUnknown("cash_value_invalid")
        try:
            balance = _upbit_balance(krw[0].get("balance"))
        except (ValueError, InvalidOperation) as exc:
            raise CashUnknown("cash_value_invalid") from exc
        return CashRead(orderable_krw=int(balance), read_at=self._clock())


class UpbitPositionReader:
    """Read total and broker-orderable coin quantity from the configured account."""

    def __init__(self, *, fetch: Callable[[], Awaitable[Any]] | None = None) -> None:
        self._fetch = fetch

    async def __call__(
        self, symbol: str, position: Any = None, sellable: Any = None
    ) -> tuple[Decimal, Decimal]:
        del position, sellable  # Caller assertions do not prove broker holdings.
        try:
            rows = await _upbit_account_rows(self._fetch)
            currency = symbol.removeprefix("KRW-")
            matches = [row for row in rows if row["currency"] == currency]
            if not matches:
                return Decimal(0), Decimal(0)
            if len(matches) != 1:
                raise ValueError("ambiguous Upbit balance")
            available = _upbit_balance(matches[0].get("balance"))
            locked = _upbit_balance(matches[0].get("locked"))
            total = available + locked
            if total > Decimal("1000000000"):
                raise ValueError("invalid Upbit position")
            return total, available
        except Exception as exc:  # noqa: BLE001 - unknown is not sellable
            raise LevelPlanRefused("sellable_unproven") from exc


def _whole_shares(raw: object) -> int:
    value = Decimal(str(raw))
    if not value.is_finite() or value < 0 or value != value.to_integral_value():
        raise ValueError("invalid KIS mock share quantity")
    return int(value)


class KisMockReduceQuantityReader:
    """Read the configured mock account's holding and outstanding sell reservations."""

    def __init__(
        self,
        session_factory: Callable[[], AsyncSession],
        *,
        clock: Callable[[], datetime] = now_kst,
    ) -> None:
        self._session_factory = session_factory
        self._clock = clock

    async def __call__(
        self, symbol: str, position: int | None, sellable: int | None
    ) -> tuple[int, int]:
        now = self._clock()
        before = await self._reservations(symbol, now) if sellable is None else {}

        if position is None:
            try:
                holdings = await read_confirmed_mock_quantities()
                position = _whole_shares(holdings.get(symbol, 0))
            except Exception as exc:  # noqa: BLE001 - unknown holdings refuse issuance
                raise LevelPlanRefused("position_unproven") from exc
        if sellable is not None:
            return position, sellable

        try:
            protected = _whole_shares(await self.protected_quantity(symbol, position))
        except Exception as exc:  # noqa: BLE001 - unknown protection refuses issuance
            raise LevelPlanRefused("sellable_unproven") from exc
        if protected > position:
            raise LevelPlanRefused("protected_exceeds_position")

        # Compare reservation identities and quantities across the balance read.
        # Equal totals alone could hide a new claim replacing a filled order.
        if before != await self._reservations(symbol, now):
            raise LevelPlanRefused("sellable_unproven")
        return position, max(0, position - sum(before.values()) - protected)

    async def _reservations(
        self, symbol: str, now: datetime
    ) -> dict[tuple[str, int | str], int]:
        try:
            return await self._read_reservations(symbol, now)
        except Exception as exc:  # noqa: BLE001 - unknown reservations refuse issuance
            raise LevelPlanRefused("sellable_unproven") from exc

    async def _read_reservations(
        self, symbol: str, now: datetime
    ) -> dict[tuple[str, int | str], int]:
        child = ExecutionChildRequest
        intent = ExecutionIntent
        ledger = KISMockOrderLedger
        today = now.astimezone(KST).date()
        async with self._session_factory() as session:
            # Read claims first so a transition to the ledger remains covered.
            claims = (
                await session.scalars(
                    select(child)
                    .join(intent, child.intent_id == intent.id)
                    .where(
                        intent.account == "kis_mock",
                        intent.side == "sell",
                        intent.symbol == symbol,
                        child.action.in_(("submit", "amend")),
                        child.state.in_(("sending", "uncertain", "accepted")),
                    )
                )
            ).all()
            orders = (
                await session.scalars(
                    select(ledger).where(
                        ledger.symbol == symbol,
                        ledger.side == "sell",
                        ledger.instrument_type == "equity_kr",
                        ledger.lifecycle_state.not_in(
                            ("planned", "previewed", "failed")
                        ),
                    )
                )
            ).all()

        reservations: dict[tuple[str, int | str], int] = {}
        linked_orders: dict[str, set[str]] = {}
        for order in orders:
            if order.trade_date.astimezone(KST).date() < today:
                continue  # A KR mock DAY order cannot carry into a later KST date.
            reservations["ledger", order.id] = self._order_remaining(order)
            if order.correlation_id and order.order_no:
                linked_orders.setdefault(order.correlation_id, set()).add(
                    order.order_no
                )

        for claim in claims:
            # An unresolved send may still reach the broker. An acknowledged or
            # uncertain DAY order from an earlier date can no longer be working.
            if (
                claim.state != "sending"
                and (claim.finished_at or claim.created_at).astimezone(KST).date()
                < today
            ):
                continue
            if (
                claim.action == "amend"
                and claim.state == "uncertain"
                and claim.broker_order_id is None
                and (claim.result or {}).get("error_code")
                == "kis_mock_modify_unavailable"
            ):
                continue
            linked = linked_orders.get(order_correlation_id(claim.idempotency_key))
            covered = linked and (
                claim.broker_order_id is None or claim.broker_order_id in linked
            )
            reservations["claim", claim.idempotency_key] = (
                0 if covered else _whole_shares(claim.quantity)
            )
        return reservations

    @staticmethod
    def _order_remaining(order: KISMockOrderLedger) -> int:
        detail = order.last_reconcile_detail
        if detail is None:
            detail = {}
        if not isinstance(detail, dict):
            raise ValueError("invalid KIS mock order evidence")
        if ledger_row_settled(order.lifecycle_state, detail) or (
            order.lifecycle_state == "fill"
            and detail.get("reason_code") == "fill_detected"
        ):
            return 0
        quantity = _whole_shares(order.quantity)
        raw_filled = detail.get("attributed_fill_qty")
        if raw_filled is None and order.lifecycle_state != "fill":
            # Null is an unobserved fill; the whole possibly-open order is reserved.
            return quantity
        filled = _whole_shares(raw_filled)
        if filled > quantity:
            raise ValueError("KIS mock fill exceeds order quantity")
        return quantity - filled

    async def protected_quantity(self, symbol: str, position: int) -> Decimal:
        from app.services.protected_quantity_service import headroom_for_observation

        # The mock policy returns zero without reading any live declaration.
        headroom = await headroom_for_observation(
            account_scope="kis_mock",
            market="kr",
            symbol=symbol,
            broker_sellable=position,
            broker_held=position,
            sellable_observed=True,
            is_mock=True,
        )
        return headroom.protected_quantity


class KisLiveCashReader:
    """hk 8274: the live KIS account's orderable cash, by the hk 8027 rules.

    The raw balance row is parsed by :func:`parse_orderable_cash` (the first present
    field decides; malformed is unknown, never 0). Any failed read is unknown.
    """

    def __init__(
        self,
        *,
        client: Any | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._client = client
        self._clock = clock

    async def read(self) -> CashRead:
        try:
            client = self._client
            if client is None:
                from app.services.brokers.kis.client import KISClient

                client = KISClient(is_mock=False)
            summary = await client.inquire_domestic_cash_balance(is_mock=False)
        except Exception as exc:  # noqa: BLE001 - any failed read is "unknown"
            logger.warning(
                "kis_live orderable cash read failed: error_class=%s",
                type(exc).__name__,
            )
            raise CashUnknown("cash_read_failed") from exc
        raw = summary.get("raw") if isinstance(summary, dict) else None
        return CashRead(orderable_krw=parse_orderable_cash(raw), read_at=self._clock())


class TossLiveCashReader:
    """hk 8354: the Toss live US account's orderable cash, in whole USD cents.

    The Toss ``GET /api/v1/buying-power?currency=USD`` answer is the broker's own
    ``cashBuyingPower``. The read is the account's unit: whole cents, the unit the
    Toss intent's ``*_krw`` fields carry, so no rounding happens at either end. A
    missing field, a non-finite or negative value, or a sub-cent amount is unknown,
    never 0 (:class:`CashUnknown`).
    """

    CURRENCY: Final = "USD"

    def __init__(
        self,
        *,
        client: Any | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._client = client
        self._clock = clock

    async def read(self) -> CashRead:
        owns_client = False
        client = self._client
        try:
            if client is None:
                from app.services.brokers.toss.client import TossReadClient

                client = TossReadClient.from_settings()
                owns_client = True
            power = await client.buying_power(currency=self.CURRENCY)
        except Exception as exc:  # noqa: BLE001 - any failed read is "unknown"
            logger.warning(
                "toss_live orderable USD cash read failed: error_class=%s",
                type(exc).__name__,
            )
            raise CashUnknown("cash_read_failed") from exc
        finally:
            # A client this reader built carries its own connection pool: close it
            # so repeated issuance retains no sockets. An injected client is the
            # caller's to close.
            if owns_client:
                try:
                    await client.aclose()  # type: ignore[union-attr]
                except Exception as exc:  # noqa: BLE001 - closing is best effort
                    logger.debug(
                        "toss_live cash client close failed: error_class=%s",
                        type(exc).__name__,
                    )
        if str(power.currency or "").upper() != self.CURRENCY:
            # A reply for another currency cannot be read in this account's unit
            # (100,000 KRW is not $100,000), so the amount is not a value at all.
            logger.warning(
                "toss_live buying-power currency mismatch: got=%r", power.currency
            )
            raise CashUnknown("cash_value_invalid")
        return CashRead(
            orderable_krw=parse_cents(power.cash_buying_power),
            read_at=self._clock(),
        )


def parse_cents(value: Any) -> int:
    """``value`` as whole USD cents; anything that is not one is unknown.

    A sub-cent balance cannot be spent as a whole-cent order, but it is also not a
    value this reader may round: it is refused as ``cash_value_invalid``.
    """
    try:
        amount = Decimal(value)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise CashUnknown("cash_value_invalid") from exc
    # Finiteness before any arithmetic: ``Decimal("sNaN")`` * 100 raises.
    if not amount.is_finite() or amount < 0:
        raise CashUnknown("cash_value_invalid")
    try:
        scaled = amount * 100
    except (InvalidOperation, OverflowError) as exc:
        raise CashUnknown("cash_value_invalid") from exc
    if not scaled.is_finite() or scaled != scaled.to_integral_value():
        raise CashUnknown("cash_value_invalid")
    return int(scaled)


def _params(entry: FundingEntry) -> dict[str, Any]:
    return {
        "round_id": entry.round_id,
        "account_ref": entry.account_ref,
        "plan_id": entry.plan_id,
        "plan_version": entry.plan_version,
        "symbol": entry.symbol,
        "scoring_run_id": entry.scoring_run_id,
        "scoring_rank": entry.scoring_rank,
        "scoring_score": entry.scoring_score,
        "requested_krw": entry.requested_krw,
        "outcome": entry.outcome,
        "reason": entry.reason,
        "cash_krw": entry.cash_krw,
        "cash_read_at": entry.cash_read_at,
        "reserved_krw": entry.reserved_krw,
        "available_krw": entry.available_krw,
        "intent_id": entry.intent_id,
        "decided_at": entry.decided_at,
    }


class SqlFundingRecorder:
    def __init__(self, session_factory: Callable[[], AsyncSession]) -> None:
        self._session_factory = session_factory

    async def record(self, entries: Sequence[FundingEntry]) -> None:
        """Append one row per decision in a single transaction; never raise."""
        if not entries:
            return
        try:
            async with self._session_factory() as session:
                for entry in entries:
                    await session.execute(_INSERT, _params(entry))
                await session.commit()
        except Exception as exc:  # noqa: BLE001 - evidence only
            logger.warning(
                "level plan funding decisions not recorded: entries=%d error_class=%s",
                len(entries),
                type(exc).__name__,
            )
