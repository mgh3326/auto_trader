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

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.execution_intent_gateway.level_plan_funding import (
    AccountLockBusy,
    AccountLockLost,
    CashRead,
    CashUnknown,
    FundingEntry,
    HeldLock,
    parse_orderable_cash,
)
from app.services.order_proposals.callback_inbox.locks import PostgresJobAdvisoryLock

logger = logging.getLogger(__name__)

LOCK_PREFIX: Final = "review.level_plan_funding:"

_BACKEND_PID = text("SELECT pg_backend_pid()")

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
            self._pid = await self._read_pid()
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
