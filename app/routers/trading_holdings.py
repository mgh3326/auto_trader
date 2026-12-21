"""Read-only live holdings projection for Factortrail."""

from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from fastapi import APIRouter, Response

router = APIRouter()
Market = Literal["kr", "us", "crypto"]
_ACCOUNT_LABELS = {
    "kis": "kis_live",
    "kis_live": "kis_live",
    "toss_api": "toss_live",
    "toss_live": "toss_live",
    "upbit": "upbit",
    "upbit_api": "upbit",
    "upbit_live": "upbit",
    "manual": "manual",
    "manual_holdings": "manual",
    "screenshot": "manual",
    "toss_manual": "manual",
    "pension_manual": "manual",
    "isa_manual": "manual",
    "kis_manual": "manual",
    "upbit_manual": "manual",
    "manual_unknown": "manual",
}
_ACCOUNT_MARKETS = {
    "kis_live": {"kr", "us"},
    "toss_live": {"kr", "us"},
    "upbit": {"crypto"},
}
_NUMERIC_FIELDS = {
    "quantity": "quantity",
    "average_cost": "avg_buy_price",
    "current_price": "current_price",
    "evaluation_amount": "evaluation_amount",
    "profit_loss": "profit_loss",
    "profit_rate": "profit_rate",
}


def _decimal_string(value: Any) -> str | None:
    if value is None:
        return None
    try:
        decimal = Decimal(str(value))
    except InvalidOperation:
        return None
    return format(decimal, "f") if decimal.is_finite() else None


def _position(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "symbol": raw.get("symbol"),
        "name": raw.get("name"),
        **{
            target: _decimal_string(raw.get(target, raw.get(source)))
            for target, source in _NUMERIC_FIELDS.items()
        },
        "currency": raw.get("currency"),
        "price_as_of": raw.get("price_as_of", raw.get("price_asof")),
    }


def _account(label: str) -> dict[str, Any]:
    return {"account": label, "status": "ok", "error_class": None, "positions": []}


def _project(payload: dict[str, Any], market: Market) -> list[dict[str, Any]]:
    accounts = {}
    for raw in payload.get("accounts", []):
        for position in raw.get("positions", []):
            # Manual positions inherit the MCP routing label. Use their
            # provenance first and never expose the upstream account ID.
            label = _ACCOUNT_LABELS.get(position.get("source")) or _ACCOUNT_LABELS.get(
                raw.get("account_mode"), "unknown"
            )
            account = accounts.setdefault(label, _account(label))
            account["positions"].append(_position(position))
            if position.get("price_error"):
                account.update(status="error", error_class="price_unavailable")
    for warning in payload.get("errors", []):
        if warning.get("stage") not in (None, "holdings"):
            continue
        if warning.get("market") not in (None, market):
            continue
        source = warning.get("source")
        label = _ACCOUNT_LABELS.get(source, "unknown")
        if (label in _ACCOUNT_MARKETS and market not in _ACCOUNT_MARKETS[label]) or (
            source == "upbit_manual" and market != "crypto"
        ):
            continue
        account = accounts.setdefault(label, _account(label))
        account.update(status="error", error_class="read_failed")
    return list(accounts.values())


@router.get("/trading/api/holdings")
async def get_holdings(response: Response, market: Market = "kr") -> dict[str, Any]:
    from app.mcp_server.tooling.portfolio_holdings import _get_holdings_impl

    response.headers["Cache-Control"] = "no-store"
    try:
        payload = await _get_holdings_impl(
            market=market, include_current_price=True, inventory_only=True
        )
    except Exception:
        accounts = [_account("unknown")]
        accounts[0].update(status="error", error_class="read_failed")
    else:
        accounts = _project(payload, market)
    return {
        "market": market,
        "read_at": datetime.now(UTC).isoformat(),
        "cache_age_seconds": None,
        "accounts": accounts,
    }
