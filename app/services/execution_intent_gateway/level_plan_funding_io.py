"""hk 8027 — the I/O behind :mod:`level_plan_funding`: lock, cash read, record.

* :class:`SqlAccountLock` — one funding round per account at a time, across
  processes: a transaction-scoped advisory lock held on a session that does nothing
  else, released by its rollback (so a crash can never leave it held). It is tried,
  not waited for, so a waiting round holds no pooled connection.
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
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, Final

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.execution_intent_gateway.level_plan_funding import (
    AccountLockBusy,
    CashRead,
    CashUnknown,
    FundingEntry,
    parse_orderable_cash,
)

logger = logging.getLogger(__name__)

LOCK_PREFIX: Final = "review.level_plan_funding:"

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


class SqlAccountLock:
    """The per-account lock, taken without waiting on a pooled connection.

    A transaction-scoped advisory lock is *tried* on a short session; a loser gives
    its connection back and sleeps before trying again, so a round that waits holds
    no connection. (A blocking ``pg_advisory_xact_lock`` would make every waiter hold
    one, and the round that holds the lock needs more connections to finish.) The
    winner keeps its session, and with it the lock, until its body ends and the
    rollback releases it. After ``timeout`` seconds the wait ends in
    :class:`AccountLockBusy`.
    """

    def __init__(
        self,
        session_factory: Callable[[], AsyncSession],
        *,
        timeout: float = 20.0,
        first_backoff: float = 0.05,
        max_backoff: float = 0.5,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._session_factory = session_factory
        self._timeout = timeout
        self._first = first_backoff
        self._max = max_backoff
        self._clock = clock
        self._sleep = sleep

    @asynccontextmanager
    async def hold(self, account_ref: str) -> AsyncIterator[None]:
        key = func.hashtextextended(f"{LOCK_PREFIX}{account_ref}", 0)
        deadline = self._clock() + self._timeout
        backoff = self._first
        while True:
            session = self._session_factory()
            try:
                got = (
                    await session.execute(select(func.pg_try_advisory_xact_lock(key)))
                ).scalar()
                if got:
                    try:
                        yield
                    finally:
                        await session.rollback()
                    return
                await session.rollback()
            finally:
                await session.close()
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
