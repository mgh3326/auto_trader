"""Read-only USD-M position capture for candidate scoring futures_close (hk 7850).

This module lives in the one Binance package (ROB-285): it performs no HTTP
itself and issues signed GETs only through the existing P4 readiness client
(``usdm_live_pilot.readiness``): ``/fapi/v3/positionRisk`` and
``/fapi/v3/balance``. No trading, configuration-change, or user-stream calls
exist in this module.
"""

from __future__ import annotations

import hashlib
import hmac
import os
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from app.services.brokers.binance.usdm_live_pilot.readiness import (
    BALANCE_PATH,
    FUTURES_HOST,
    ReadinessClient,
)

POSITION_RISK_PATH = "/fapi/v3/positionRisk"
ACCOUNT_PATH = BALANCE_PATH

P4_FINGERPRINT_ENV = "BINANCE_USDM_LIVE_PILOT_ACCOUNT_FINGERPRINT"
P4_KEY_ENV = "BINANCE_LIVE_API_KEY"
P4_SECRET_ENV = "BINANCE_LIVE_API_SECRET"


class UsdmPositionsError(ValueError):
    """A positionRisk/balance read that cannot prove a complete position set."""


@dataclass(frozen=True)
class UsdmPosition:
    symbol: str
    side: str  # "long" | "short"
    size: Decimal  # always > 0, exact decimal


def _parse_amt(value: Any) -> Decimal | None:
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not amount.is_finite():
        return None
    return amount


def select_positions(rows: Any) -> list[UsdmPosition]:
    """Keep only proven non-zero one-way positions. Never infers empty."""
    if not isinstance(rows, list):
        raise UsdmPositionsError("positions_invalid")
    seen: set[str] = set()
    positions: list[UsdmPosition] = []
    for row in rows:
        if not isinstance(row, dict):
            raise UsdmPositionsError("positions_invalid")
        symbol = row.get("symbol")
        if not isinstance(symbol, str) or not symbol:
            raise UsdmPositionsError("positions_invalid")
        if symbol in seen:
            raise UsdmPositionsError("duplicate_position_symbol")
        seen.add(symbol)
        if row.get("positionSide") != "BOTH":
            raise UsdmPositionsError("positions_invalid")
        amount = _parse_amt(row.get("positionAmt"))
        if amount is None:
            raise UsdmPositionsError("positions_invalid")
        if amount == 0:
            continue
        positions.append(
            UsdmPosition(
                symbol=symbol,
                side="long" if amount > 0 else "short",
                size=abs(amount),
            )
        )
    return positions


def _balance_fingerprint(body: Any) -> str:
    if not isinstance(body, list):
        raise UsdmPositionsError("balance_invalid")
    usdt = [row for row in body if isinstance(row, dict) and row.get("asset") == "USDT"]
    if len(usdt) != 1:
        raise UsdmPositionsError("balance_invalid")
    alias = usdt[0].get("accountAlias")
    if not isinstance(alias, str) or not alias.strip():
        raise UsdmPositionsError("balance_invalid")
    return hashlib.sha256(alias.encode()).hexdigest()


async def load_confirmed(
    client: ReadinessClient, expected_fingerprint: str
) -> list[UsdmPosition]:
    """Read balance (account proof) then the full positionRisk array."""
    balance = await client.request(BALANCE_PATH, host=FUTURES_HOST)
    fingerprint = _balance_fingerprint(balance)
    if not hmac.compare_digest(fingerprint, expected_fingerprint):
        raise UsdmPositionsError("account_fingerprint_mismatch")
    body = await client.request(POSITION_RISK_PATH, host=FUTURES_HOST)
    return select_positions(body)


def client_from_env(transport: Any = None) -> tuple[ReadinessClient, str]:
    """Build the P4 readiness client from process settings. No network yet."""
    expected = os.environ.get(P4_FINGERPRINT_ENV, "")
    if len(expected) != 64 or any(c not in "0123456789abcdef" for c in expected):
        raise UsdmPositionsError("account_fingerprint_unavailable")
    key = os.environ.get(P4_KEY_ENV, "")
    secret = os.environ.get(P4_SECRET_ENV, "")
    if not key or not secret:
        raise UsdmPositionsError("credentials_unavailable")
    return ReadinessClient(key, secret, transport=transport), expected
