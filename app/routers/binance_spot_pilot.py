"""Authenticated HTTP surface for the Binance spot manual pilot."""

from __future__ import annotations

import os
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.core.config import settings
from app.services.brokers.binance.spot_live_pilot import constants
from app.services.brokers.binance.spot_live_pilot.admission import Admission
from app.services.brokers.binance.spot_live_pilot.client import ClientError, SpotClient
from app.services.brokers.binance.spot_live_pilot.evidence import effective_limit_price
from app.services.brokers.binance.spot_live_pilot.filters import FilterError
from app.services.brokers.binance.spot_live_pilot.guards import Refused
from app.services.brokers.binance.spot_live_pilot.journal import (
    Journal,
    OrderClaim,
    open_journal,
)
from app.services.brokers.binance.spot_live_pilot.operations import (
    Confirmation,
    OperationRefused,
    PilotOperations,
)
from app.services.brokers.binance.spot_live_pilot.projection import (
    ProjectionError,
    project,
)

router = APIRouter(
    prefix="/trading/api/binance-spot-pilot", tags=["binance-spot-pilot"]
)
_REQUEST_ID = r"^[A-Za-z0-9_-]{1,64}$"
_DECIMAL = r"^[0-9]+(?:\.[0-9]+)?$"


class OrderBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(pattern=_REQUEST_ID)
    symbol: str = Field(min_length=1, max_length=16)
    side: str = Field(pattern=r"^(BUY|SELL)$")
    limit_price: str = Field(pattern=_DECIMAL, max_length=60)
    qty: str = Field(pattern=_DECIMAL, max_length=60)
    rationale: str | None = Field(default=None, max_length=4000)
    line_ref: str | None = Field(default=None, max_length=200)
    line_price: str | None = Field(default=None, pattern=_DECIMAL, max_length=60)


class CancelBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(pattern=_REQUEST_ID)


def _origin(request: Request) -> str:
    origin = request.scope.get("state", {}).get("binance_spot_pilot_origin")
    if origin not in {"board", "fillwire"}:
        raise HTTPException(status_code=403, detail={"reason": "pilot_auth_required"})
    return origin


def _confirmation(request: Request, request_id: str) -> Confirmation:
    values = request.headers.getlist("X-Binance-Spot-Pilot-Confirm")
    confirmation = Confirmation(request_id, values[0] if len(values) == 1 else "")
    try:
        confirmation.check()
    except OperationRefused:
        raise HTTPException(
            status_code=409, detail={"reason": "order_gate_closed"}
        ) from None
    return confirmation


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


def _limits() -> dict[str, Any]:
    constants.assert_limits_locked()
    limits = constants.LOCKED_LIMITS
    return {
        "order_notional_usdt": str(limits.order_notional_usdt),
        "orders_per_kst_day": limits.orders_per_kst_day,
        "held_cost_and_open_buys_usdt": str(limits.held_cost_and_open_buys_usdt),
        "daily_realized_loss_usdt": str(limits.daily_realized_loss_usdt),
        "buy_end_exclusive_utc": limits.buy_end_exclusive_utc.isoformat(),
        "symbols": sorted(limits.symbols),
    }


@asynccontextmanager
async def _runtime(*, lease: bool = True) -> AsyncGenerator[tuple[Journal, SpotClient]]:
    fingerprint = os.environ.get("BINANCE_SPOT_LIVE_PILOT_ACCOUNT_FINGERPRINT", "")
    client = SpotClient(
        os.environ.get("BINANCE_SPOT_LIVE_PILOT_API_KEY", ""),
        os.environ.get("BINANCE_SPOT_LIVE_PILOT_API_SECRET", ""),
        fingerprint,
    )
    try:
        # Key permissions and account identity are checked before DB access.
        await client.readiness()
        async with open_journal(
            settings.DATABASE_URL, fingerprint, lease=lease
        ) as journal:
            yield journal, client
    finally:
        await client.aclose()


def _orders(events: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for claim in events:
        if claim.get("kind") != "claim":
            continue
        key = claim["event_key"]
        observations = [
            row
            for row in events
            if row.get("kind") == "observation" and row.get("event_key") == key
        ]
        outcomes = [
            row
            for row in events
            if row.get("kind") == "outcome" and row.get("event_key") == key
        ]
        dispatch = next(
            (
                row
                for row in events
                if row.get("kind") == "dispatch" and row.get("event_key") == key
            ),
            None,
        )
        status = (
            observations[-1]["details"].get("status") if observations else "uncertain"
        )
        if (
            not observations
            and outcomes
            and outcomes[-1]["details"].get("status") in {"not_sent", "rejected"}
        ):
            status = outcomes[-1]["details"]["status"]
        rows.append(
            {
                "client_order_id": key,
                "request_id": claim["request_id"],
                "symbol": claim["symbol"],
                "side": claim["side"],
                "origin": claim["origin"],
                "time_in_force": claim["time_in_force"],
                "limit_price": str(effective_limit_price(claim, dispatch)),
                "qty": str(claim["quantity"]),
                "rationale": claim["rationale"],
                "line_ref": claim["line_ref"],
                "line_price": str(claim["line_price"])
                if claim.get("line_price") is not None
                else None,
                "status": status,
                "fills": [
                    dict(row["details"])
                    for row in events
                    if row.get("kind") == "fill" and row.get("event_key") == key
                ],
            }
        )
    return rows


@router.post("/orders")
async def order(
    body: OrderBody, request: Request, response: Response
) -> dict[str, Any]:
    _no_store(response)
    origin = _origin(request)
    confirmation = _confirmation(request, body.request_id)
    if body.symbol not in constants.LOCKED_LIMITS.symbols:
        raise HTTPException(status_code=409, detail={"reason": "symbol_not_allowed"})
    if body.symbol == "BNBUSDT":
        raise HTTPException(
            status_code=409, detail={"reason": "bnb_fee_bound_unproven"}
        )
    if Decimal(body.limit_price) <= 0 or Decimal(body.qty) <= 0:
        raise HTTPException(status_code=409, detail={"reason": "order_terms_invalid"})
    if origin == "board":
        if (
            body.rationale is None
            or len(body.rationale.strip()) < 10
            or body.line_ref is not None
            or body.line_price is not None
        ):
            raise HTTPException(
                status_code=409, detail={"reason": "rationale_required"}
            )
    elif body.side != "SELL":
        raise HTTPException(status_code=409, detail={"reason": "fillwire_sell_only"})
    elif (
        body.line_ref is None
        or not body.line_ref.strip()
        or body.line_price is None
        or body.rationale is None
        or not body.rationale.strip()
    ):
        raise HTTPException(
            status_code=409, detail={"reason": "line_authority_required"}
        )
    claim = OrderClaim(
        request_id=body.request_id,
        symbol=body.symbol,
        side=body.side,
        origin=origin,
        time_in_force="GTC" if origin == "board" else "IOC",
        price=Decimal(body.limit_price),
        quantity=Decimal(body.qty),
        rationale=body.rationale,
        line_ref=body.line_ref,
        line_price=Decimal(body.line_price) if body.line_price is not None else None,
        details={},
    )
    try:
        async with _runtime() as (journal, client):
            return await Admission(journal, client).place(claim, confirmation)
    except (
        ClientError,
        FilterError,
        Refused,
        ProjectionError,
        OperationRefused,
    ) as exc:
        raise HTTPException(status_code=409, detail={"reason": str(exc)}) from None
    except Exception:  # noqa: BLE001 - never expose DB or provider exceptions
        raise HTTPException(
            status_code=503, detail={"reason": "pilot_unavailable"}
        ) from None


@router.post("/orders/{client_order_id}/cancel")
async def cancel(
    client_order_id: str, body: CancelBody, request: Request, response: Response
) -> dict[str, Any]:
    _no_store(response)
    _origin(request)
    confirmation = _confirmation(request, body.request_id)
    try:
        async with _runtime() as (journal, client):
            return await PilotOperations(journal, client).cancel(
                client_order_id, confirmation
            )
    except (ClientError, OperationRefused) as exc:
        raise HTTPException(status_code=409, detail={"reason": str(exc)}) from None
    except Exception:  # noqa: BLE001 - never expose DB or provider exceptions
        raise HTTPException(
            status_code=503, detail={"reason": "pilot_unavailable"}
        ) from None


@router.get("/orders")
async def orders(request: Request, response: Response) -> dict[str, Any]:
    _no_store(response)
    _origin(request)
    try:
        async with _runtime(lease=False) as (journal, _client):
            events = await journal.events()
            project(events, now=datetime.now(UTC))
            return {"orders": _orders(events)}
    except (ClientError, ProjectionError) as exc:
        raise HTTPException(status_code=409, detail={"reason": str(exc)}) from None
    except Exception:  # noqa: BLE001 - never expose DB or provider exceptions
        raise HTTPException(
            status_code=503, detail={"reason": "pilot_unavailable"}
        ) from None


@router.get("/status")
async def status(request: Request, response: Response) -> dict[str, Any]:
    _no_store(response)
    _origin(request)
    try:
        async with _runtime(lease=False) as (journal, _client):
            snapshot = project(await journal.events(), now=datetime.now(UTC))
            return {
                "ready": True,
                "reason": None,
                "killed": await journal.killed(),
                "orders_today": snapshot.orders_today,
                "held_base": {
                    key: str(value) for key, value in snapshot.held_base.items()
                },
                "open_buy_cost_usdt": str(snapshot.open_buy_cost_usdt),
                "held_cost_usdt": str(snapshot.held_cost_usdt)
                if snapshot.held_cost_usdt is not None
                else None,
                "realized_pnl_today_usdt": str(snapshot.realized_pnl_today_usdt)
                if snapshot.realized_pnl_today_usdt is not None
                else None,
                "uncertain_symbols": sorted(snapshot.uncertain_symbols),
                "limits": _limits(),
            }
    except ClientError as exc:
        return {
            "ready": False,
            "reason": str(exc),
            "killed": None,
            "orders_today": None,
            "held_base": None,
            "limits": _limits(),
        }
    except Exception:  # noqa: BLE001 - never expose DB or provider exceptions
        raise HTTPException(
            status_code=503, detail={"reason": "pilot_unavailable"}
        ) from None
