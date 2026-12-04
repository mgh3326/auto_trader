"""Held positions of the KIS mock account for a level plan build (hk 8051).

Read-only. The first choice is the KIS mock balance read (``inquire-balance`` on the
mock host through ``KISClient(is_mock=True)``), behind the same ``KIS_MOCK_*``
configuration gate the mock tools use; it places, cancels and modifies nothing.
When that read is not available the fallback is the in-effect ``kis_mock`` rows of
the execution ledger (``ExecutionLedgerRepository``, which ANDs
``execution_ledger_in_effect()`` and applies the cross-source supersede rule): a
net quantity over a bounded window, recorded as such.

A read that fails or proves nothing is returned as an unusable
:class:`~app.services.level_plans.mock_account.MockAccount` with its reason. It is
never turned into an empty position list: only a complete balance read that lists no
position is ``confirmed_empty``.

This module lives outside ``app/services/level_plans`` because that package may not
import a broker or the ledger (``tests/services/level_plans/test_static_guard.py``).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.level_plans import mock_account as rules
from app.services.level_plans.scoring import HeldPositions

logger = logging.getLogger(__name__)

__all__ = [
    "BALANCE_BASIS",
    "LEDGER_BASIS",
    "LEDGER_WINDOW",
    "BalanceReader",
    "read_kis_mock_holdings",
    "read_confirmed_mock_quantities",
]

BALANCE_BASIS = "kis_mock_balance"
LEDGER_BASIS = "kis_mock_ledger_net"
#: The ledger net is a window, not a position history: opening lots are not in it.
LEDGER_WINDOW = timedelta(days=365)

#: ``{"rows": [...], "complete": bool}`` as ``fetch_my_stocks_with_completion``.
BalanceReader = Callable[[], Awaitable[dict[str, Any]]]


def _account_ref() -> str | None:
    from app.core.config import settings
    from app.services.mandate.account_ref import derive_account_ref

    identifier = getattr(settings, "kis_mock_account_no", None)
    return derive_account_ref(
        "kis_mock", str(identifier or ""), secret=settings.SECRET_KEY
    )


def _configured() -> bool:
    from app.core.config import validate_kis_mock_config

    return not validate_kis_mock_config()


async def _kis_mock_balance() -> dict[str, Any]:
    from app.services.brokers.kis.client import KISClient

    client = KISClient(is_mock=True)
    # The completion-proven read lives on the account client; KISClient does not
    # delegate it (hk 8086).
    try:
        return await client._account.fetch_my_stocks_with_completion(is_mock=True)
    finally:
        await client.close()


def _positive(value: object) -> Decimal | None:
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() and number > 0 else None


def _from_balance(
    payload: dict[str, Any],
) -> tuple[dict[str, Decimal] | None, str | None]:
    """Quantities of a complete balance read, or why the read proves nothing."""
    if payload.get("complete") is not True:
        return None, "kis_mock_balance_incomplete"
    rows = payload.get("rows")
    if not isinstance(rows, list):
        return None, "kis_mock_balance_unparseable"
    quantities: dict[str, Decimal] = {}
    for row in rows:
        if not isinstance(row, dict):
            return None, "kis_mock_balance_unparseable"
        symbol = str(row.get("pdno") or "").strip()
        quantity = _positive(row.get("hldg_qty"))
        if not symbol or quantity is None:
            # ``fetch_my_stocks`` drops rows with no positive quantity itself, so a
            # row that gets here without one is malformed, not a flat position.
            return None, "kis_mock_balance_unparseable"
        quantities[symbol] = quantities.get(symbol, Decimal(0)) + quantity
    return quantities, None


async def read_confirmed_mock_quantities() -> dict[str, Decimal]:
    """Read KIS mock holdings with completion evidence, without a ledger fallback."""
    if not _configured():
        raise ValueError("kis_mock_not_configured")
    quantities, reason = _from_balance(await _kis_mock_balance())
    if quantities is None:
        raise ValueError(reason)
    return quantities


async def _ledger_net(
    db: AsyncSession, now: datetime
) -> tuple[dict[str, Decimal] | None, str | None]:
    """Net KR quantities of the mock account from in-effect ledger rows."""
    from app.services.execution_ledger.repository import ExecutionLedgerRepository

    try:
        async with db.begin_nested():
            net = await ExecutionLedgerRepository(db).net_quantity_by_match_key_since(
                cutover=now - LEDGER_WINDOW
            )
    except Exception as exc:  # noqa: BLE001 - reported, never an empty list
        logger.warning("kis_mock ledger holdings read failed: %s", type(exc).__name__)
        return None, "kis_mock_ledger_read_failed"
    quantities: dict[str, Decimal] = {}
    seen = False
    for (broker, mode, _venue, instrument, symbol, currency), quantity in net.items():
        if (broker, mode, str(instrument), currency) != (
            "kis",
            "mock",
            "equity_kr",
            "KRW",
        ):
            continue
        seen = True
        if quantity < 0:
            # More sold than the window shows bought: an opening lot is outside it.
            return None, "kis_mock_ledger_net_negative"
        if quantity > 0:
            quantities[symbol] = quantities.get(symbol, Decimal(0)) + quantity
    if not seen:
        # No row says the account was ever flat, so no row proves it is.
        return None, "kis_mock_ledger_no_rows"
    return quantities, None


async def read_kis_mock_holdings(
    db: AsyncSession,
    *,
    now: datetime | None = None,
    balance_reader: BalanceReader | None = None,
    configured: Callable[[], bool] = _configured,
    account_ref: Callable[[], str | None] = _account_ref,
) -> rules.MockAccount:
    """The mock account's held positions, from the balance or else the ledger."""
    observed = (now or datetime.now(UTC)).astimezone(UTC)
    ref = account_ref()
    if ref is None:
        return _unusable("unavailable", "kis_mock_account_unidentified", None, None)

    note: str | None = None
    state = "unavailable"
    if not configured():
        note = "kis_mock_not_configured"
    else:
        try:
            payload = await (balance_reader or _kis_mock_balance)()
        except Exception as exc:  # noqa: BLE001 - class name only, never a message
            logger.warning("kis_mock balance read failed: %s", type(exc).__name__)
            note, state = "kis_mock_balance_read_failed", "read_failed"
        else:
            quantities, note = _from_balance(payload)
            if quantities is not None:
                return _usable(quantities, BALANCE_BASIS, observed, ref, None)
            state = "read_failed"

    ledger, ledger_reason = await _ledger_net(db, observed)
    if ledger is not None:
        return _usable(ledger, LEDGER_BASIS, observed, ref, note)
    return _unusable(
        state, f"{note}; {ledger_reason}" if note else ledger_reason, None, ref
    )


def _usable(
    quantities: dict[str, Decimal],
    basis: str,
    observed: datetime,
    ref: str,
    note: str | None,
) -> rules.MockAccount:
    positions = HeldPositions(
        True,
        None,
        dict(quantities),
        {symbol: ((ref, qty),) for symbol, qty in quantities.items()},
    )
    return rules.MockAccount(
        positions=positions,
        # Only a complete balance read that lists nothing is a confirmed flat account;
        # a ledger net with no open quantity is the ledger's account of it.
        state="confirmed_empty" if basis == BALANCE_BASIS and not quantities else "ok",
        basis=basis,
        observed_at=observed,
        account_ref=ref,
        note=note,
    )


def _unusable(
    state: str, reason: str | None, observed: datetime | None, ref: str | None
) -> rules.MockAccount:
    return rules.MockAccount(
        positions=HeldPositions(False, reason or "kis_mock_holdings_unavailable"),
        state=state,
        basis=None,
        observed_at=observed,
        account_ref=ref,
    )
