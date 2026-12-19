"""Read the fingerprint-bound live account through the shared signed GET client."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.services.brokers.binance.live_fills.client import (
    AccountFeed,
    Feed,
    FillClient,
    records,
)
from app.services.brokers.binance.usdm_live_pilot.config import P4_EVENTS_TABLE
from app.services.brokers.binance.usdm_live_pilot.signing import ReadinessError

KEY_ENV = "BINANCE_LIVE_API_KEY"
SECRET_ENV = "BINANCE_LIVE_API_SECRET"
FINGERPRINT_ENV = "BINANCE_USDM_LIVE_PILOT_ACCOUNT_FINGERPRINT"


def _decimal(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", value):
        raise ReadinessError("invalid_decimal")
    return value


def _string(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ReadinessError("invalid_string")
    return value


def _time(value: object) -> int:
    if type(value) is not int or value < 0:
        raise ReadinessError("invalid_timestamp")
    return value


def _spot_balances(body: object) -> dict:
    if not isinstance(body, dict) or body.get("accountType") != "SPOT":
        raise ReadinessError("invalid_spot_account")
    balances = []
    for row in records(body.get("balances")):
        asset = _string(row.get("asset"))
        free, locked = _decimal(row.get("free")), _decimal(row.get("locked"))
        if Decimal(free) < 0 or Decimal(locked) < 0:
            raise ReadinessError("invalid_balance")
        if Decimal(free) or Decimal(locked):
            balances.append({"asset": asset, "free": free, "locked": locked})
    return {"data": balances, "updateTime": _time(body.get("updateTime"))}


def _positions(body: object) -> list[dict]:
    positions = []
    for row in records(body):
        amount = _decimal(row.get("positionAmt"))
        if not Decimal(amount):
            continue
        side = "long" if Decimal(amount) > 0 else "short"
        if row.get("positionSide") not in ("BOTH", side.upper()):
            raise ReadinessError("invalid_position_side")
        positions.append(
            {
                "symbol": _string(row.get("symbol")),
                "side": side,
                "positionAmt": amount,
                **{
                    field: _decimal(row.get(field))
                    for field in (
                        "entryPrice",
                        "markPrice",
                        "unRealizedProfit",
                        "liquidationPrice",
                    )
                },
                "updateTime": _time(row.get("updateTime")),
            }
        )
    return positions


def _orders(body: object, *, algo: bool = False, spot: bool = False) -> dict:
    orders = []
    for row in records(body):
        reduce_only = None if spot else row.get("reduceOnly")
        if not spot and type(reduce_only) is not bool:
            raise ReadinessError("invalid_reduce_only")
        side = _string(row.get("side"))
        if side not in {"BUY", "SELL"}:
            raise ReadinessError("invalid_order_side")
        orders.append(
            {
                "symbol": _string(row.get("symbol")),
                "side": side,
                "type": _string(row.get("orderType" if algo else "type")),
                "price": _decimal(row.get("price")),
                "stopPrice": (
                    None
                    if spot and "stopPrice" not in row
                    else _decimal(row.get("triggerPrice" if algo else "stopPrice"))
                ),
                "origQty": _decimal(row.get("quantity" if algo else "origQty")),
                # The open algo endpoint reports the trigger and child order ID
                # but does not guarantee a child execution quantity.
                "executedQty": (
                    None
                    if algo and "executedQty" not in row
                    else _decimal(row.get("executedQty"))
                ),
                "reduceOnly": reduce_only,
                "time": _time(row.get("createTime" if algo else "time")),
                "updateTime": (
                    _time(row["updateTime"]) if "updateTime" in row else None
                ),
            }
        )
    return {"data": orders}


async def _p4_events(fingerprint: str) -> dict[str, dict] | None:
    from app.core.db import AsyncSessionLocal

    try:
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                text(
                    f"SELECT event_key, details FROM {P4_EVENTS_TABLE} "
                    "WHERE fingerprint = :account AND kind IN ('claim', 'outcome')"
                ),
                {"account": fingerprint},
            )
            return dict(result.tuples().all())
    except (SQLAlchemyError, OSError, TimeoutError):
        return None


def _owner(position: dict, events: dict[str, dict] | None) -> str:
    if events is None:
        return "unknown"
    expected_side = "BUY" if position["side"] == "long" else "SELL"
    open_sizes = []
    for name, claim in events.items():
        if not name.startswith("claim:"):
            continue
        if not isinstance(claim, dict):
            return "unknown"
        if (
            claim.get("symbol") != position["symbol"]
            or claim.get("side") != expected_side
        ):
            continue
        if claim.get("exit") is True:
            continue
        try:
            key = _string(claim.get("key"))
            entry = events.get(f"outcome:{key}")
            if (
                claim.get("exit") is not False
                or name != f"claim:{key}"
                or entry is None
            ):
                return "unknown"
            remaining = Decimal(_decimal(entry.get("qty")))
            if remaining < 0 or remaining > Decimal(_decimal(claim.get("qty"))):
                return "unknown"
            if remaining == 0:
                continue
            for exit_name, exit_claim in events.items():
                if (
                    exit_name.startswith("claim:")
                    and exit_claim.get("entry_key") == key
                ):
                    exit_key = _string(exit_claim.get("key"))
                    outcome = events.get(f"outcome:{exit_key}")
                    if not isinstance(outcome, dict):
                        return "unknown"
                    exit_size = Decimal(_decimal(outcome.get("qty")))
                    if exit_size < 0 or exit_size > Decimal(
                        _decimal(exit_claim.get("qty"))
                    ):
                        return "unknown"
                    remaining -= exit_size
            if remaining < 0:
                return "unknown"
            if remaining > 0:
                open_sizes.append(remaining)
        except (ReadinessError, AttributeError):
            return "unknown"
    if not open_sizes:
        return "manual"
    if len(open_sizes) == 1 and open_sizes[0] == abs(Decimal(position["positionAmt"])):
        return "p4"
    return "unknown"


async def _read_part(
    client: FillClient, feed: Feed | AccountFeed, parse: Callable[[object], dict]
) -> dict:
    try:
        return {"status": "ok", **parse(await client.get(feed))}
    except ReadinessError:
        return {"status": "error", "reason": "read_failed"}


async def _read_positions(client: FillClient, fingerprint: str) -> dict:
    try:
        positions = _positions(await client.get(Feed.USD_POSITIONS))
        if positions:
            configurations = records(await client.get(AccountFeed.USD_SYMBOL_CONFIG))
            symbols = {position["symbol"] for position in positions}
            by_symbol = {}
            for config in configurations:
                symbol = _string(config.get("symbol"))
                if symbol not in symbols:
                    continue
                leverage = config.get("leverage")
                margin_type = config.get("marginType")
                if (
                    symbol in by_symbol
                    or type(leverage) is not int
                    or leverage <= 0
                    or margin_type not in ("CROSSED", "ISOLATED")
                ):
                    raise ReadinessError("invalid_symbol_configuration")
                by_symbol[symbol] = (str(leverage), margin_type)
            if by_symbol.keys() != symbols:
                raise ReadinessError("incomplete_symbol_configuration")
            events = await _p4_events(fingerprint)
            for position in positions:
                position["leverage"], position["marginType"] = by_symbol[
                    position["symbol"]
                ]
                position["owner"] = _owner(position, events)
    except ReadinessError:
        return {"status": "error", "reason": "read_failed"}
    return {"status": "ok", "data": positions}


async def read_account(client: FillClient, fingerprint: str) -> dict[str, Any]:
    try:
        await client.verify_account(fingerprint)
    except ReadinessError as exc:
        reason = (
            "account_fingerprint_mismatch"
            if exc.args == ("account_fingerprint_mismatch",)
            else "account_verification_failed"
        )
        return {
            "status": "error",
            "reason": reason,
            "fetched_at": datetime.now(UTC).isoformat(),
        }

    result = {
        "status": "verified",
        "spot": {
            "balances": await _read_part(client, Feed.SPOT_ACCOUNT, _spot_balances),
            "open_orders": await _read_part(
                client,
                AccountFeed.SPOT_OPEN_ORDERS,
                lambda body: _orders(body, spot=True),
            ),
        },
        "usdm": {
            "positions": await _read_positions(client, fingerprint),
            "open_orders": await _read_part(
                client, AccountFeed.USD_OPEN_ORDERS, _orders
            ),
            "open_algo_orders": await _read_part(
                client,
                AccountFeed.USD_OPEN_ALGO_ORDERS,
                lambda body: _orders(body, algo=True),
            ),
        },
    }
    return {**result, "fetched_at": datetime.now(UTC).isoformat()}
