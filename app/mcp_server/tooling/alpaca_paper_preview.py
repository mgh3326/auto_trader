"""Side-effect-free Alpaca paper MCP order preview/validation tool (ROB-70).

alpaca_paper_preview_order is a pure validator + echo. It does NOT call
POST /v2/orders. Submission and cancellation are handled only by the explicit,
paper-only, confirm-gated ROB-73 tools; there is no Alpaca paper place_order,
replace_order, modify_order, bulk-cancel, or generic order-routing surface.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, field_validator, model_validator

from app.mcp_server.caller_input_errors import CallerInputError
from app.services.alpaca_paper_account_modes import (
    ALPACA_PAPER_ACCOUNT_MODE,
    ALPACA_PAPER_CRYPTO_ACCOUNT_MODE,
    ALPACA_PAPER_LAB_ACCOUNT_MODE,
    normalize_alpaca_paper_account_mode,
    profile_for_account_mode,
    validate_alpaca_paper_asset_class,
)
from app.services.brokers.alpaca.config import (
    CRYPTO_ROUTE_REASON_UNCONFIGURED,
    crypto_route_unavailable_reason,
)
from app.services.brokers.alpaca.exceptions import (
    AlpacaPaperConfigurationError,
    AlpacaPaperEndpointError,
    AlpacaPaperRequestError,
)
from app.services.brokers.alpaca.service import AlpacaPaperBrokerService
from app.services.brokers.client_order_ids import (
    ALPACA_PAPER_CLIENT_ORDER_ID_MAX_LENGTH,
)

if TYPE_CHECKING:
    from fastmcp import FastMCP

ALPACA_PAPER_PREVIEW_TOOL_NAMES: set[str] = {"alpaca_paper_preview_order"}
ALPACA_PAPER_CRYPTO_ALLOWED_SYMBOLS: frozenset[str] = frozenset(
    {
        "BTC/USD",
        "ETH/USD",
        "SOL/USD",
    }
)
ALPACA_PAPER_EQUITY_TIME_IN_FORCE: frozenset[str] = frozenset(
    {"day", "gtc", "ioc", "fok"}
)
ALPACA_PAPER_CRYPTO_TIME_IN_FORCE: frozenset[str] = frozenset({"gtc", "ioc"})

# Referenced by tests to confirm these methods are never called on the preview path
_FORBIDDEN_SERVICE_METHODS = ("submit_order", "cancel_order")

ServiceFactory = Callable[[], AlpacaPaperBrokerService]


def _default_preview_service_factory() -> AlpacaPaperBrokerService:
    """Build the guarded Alpaca paper service using app settings."""
    return AlpacaPaperBrokerService()


_preview_service_factory: ServiceFactory = _default_preview_service_factory


def set_alpaca_paper_preview_service_factory(factory: ServiceFactory) -> None:
    """Override the preview service factory for tests."""
    global _preview_service_factory
    _preview_service_factory = factory


def reset_alpaca_paper_preview_service_factory() -> None:
    """Restore the default preview service factory after tests."""
    global _preview_service_factory
    _preview_service_factory = _default_preview_service_factory


def _preview_service_for_account_mode(account_mode: str) -> AlpacaPaperBrokerService:
    selected = normalize_alpaca_paper_account_mode(account_mode)
    profile = profile_for_account_mode(selected)
    if (
        profile is None
        or _preview_service_factory is not _default_preview_service_factory
    ):
        return _preview_service_factory()
    return AlpacaPaperBrokerService(profile=profile)


class PreviewOrderInput(BaseModel):
    """Strict input validation model for alpaca_paper_preview_order."""

    symbol: str
    side: str
    type: str  # noqa: A003
    qty: Decimal | None = None
    notional: Decimal | None = None
    time_in_force: str | None = None
    limit_price: Decimal | None = None
    stop_price: Decimal | None = None
    client_order_id: str | None = None
    asset_class: str = "us_equity"
    # hk 6497: opt-in pre-market/after-hours eligibility (Alpaca `extended_hours`).
    extended_hours: bool = False

    @model_validator(mode="before")
    @classmethod
    def default_time_in_force_for_asset_class(cls, data: Any) -> Any:
        """Default omitted TIF per asset class before field validation.

        Alpaca accepts only gtc/ioc for crypto.  Keep the historical day default
        for US equities, but ensure omitted crypto TIF never normalizes to day.
        """
        if not isinstance(data, dict):
            return data
        raw_asset_class = str(data.get("asset_class") or "us_equity").strip().lower()
        raw_tif = data.get("time_in_force")
        if raw_tif is None or (isinstance(raw_tif, str) and not raw_tif.strip()):
            normalized = dict(data)
            normalized["time_in_force"] = (
                "gtc" if raw_asset_class == "crypto" else "day"
            )
            return normalized
        return data

    @field_validator("symbol")
    @classmethod
    def validate_symbol(cls, v: str) -> str:
        stripped = v.strip()
        if not stripped:
            raise CallerInputError("symbol must not be blank")
        if len(stripped) > 10:
            raise CallerInputError("symbol must be 1-10 characters")
        return stripped.upper()

    @field_validator("side")
    @classmethod
    def validate_side(cls, v: str) -> str:
        normalized = v.strip().lower()
        if normalized not in {"buy", "sell"}:
            raise CallerInputError("side must be 'buy' or 'sell'")
        return normalized

    @field_validator("type")
    @classmethod
    def validate_order_type(cls, v: str) -> str:
        normalized = v.strip().lower()
        if normalized not in {"market", "limit"}:
            raise CallerInputError("order type must be 'market' or 'limit'")
        return normalized

    @field_validator("qty")
    @classmethod
    def validate_qty(cls, v: Decimal | None) -> Decimal | None:
        if v is None:
            return None
        if not v.is_finite():
            raise CallerInputError("qty must be a finite number")
        if v <= 0:
            raise CallerInputError("qty must be > 0")
        return v

    @field_validator("notional")
    @classmethod
    def validate_notional(cls, v: Decimal | None) -> Decimal | None:
        if v is None:
            return None
        if not v.is_finite():
            raise CallerInputError("notional must be a finite number")
        if v <= 0:
            raise CallerInputError("notional must be > 0")
        return v

    @field_validator("stop_price")
    @classmethod
    def validate_stop_price(cls, v: Decimal | None) -> Decimal | None:
        if v is not None:
            raise CallerInputError("stop_price not supported in preview")
        return None

    @field_validator("time_in_force")
    @classmethod
    def validate_tif(cls, v: str) -> str:
        normalized = v.strip().lower()
        if normalized not in ALPACA_PAPER_EQUITY_TIME_IN_FORCE:
            allowed = ", ".join(sorted(ALPACA_PAPER_EQUITY_TIME_IN_FORCE))
            raise CallerInputError(f"time_in_force must be one of: {allowed}")
        return normalized

    @field_validator("client_order_id")
    @classmethod
    def validate_client_order_id(cls, v: str | None) -> str | None:
        if v is None:
            return None
        stripped = v.strip()
        if not stripped:
            raise CallerInputError("client_order_id must not be blank")
        if len(stripped) > ALPACA_PAPER_CLIENT_ORDER_ID_MAX_LENGTH:
            raise CallerInputError(
                "client_order_id must be <= "
                f"{ALPACA_PAPER_CLIENT_ORDER_ID_MAX_LENGTH} characters"
            )
        return stripped

    @field_validator("asset_class")
    @classmethod
    def validate_asset_class(cls, v: str) -> str:
        normalized = v.strip().lower()
        if normalized not in {"us_equity", "crypto"}:
            raise CallerInputError(
                f"asset_class '{v}' not supported in preview (us_equity or crypto only)"
            )
        return normalized

    @field_validator("limit_price")
    @classmethod
    def validate_limit_price_positive(cls, v: Decimal | None) -> Decimal | None:
        if v is not None and (not v.is_finite() or v <= 0):
            raise CallerInputError("limit_price must be > 0")
        return v

    def _validate_quantity_selection(self, has_qty: bool, has_notional: bool) -> None:
        if has_qty == has_notional:
            raise CallerInputError("exactly one of qty or notional is required")

    def _validate_crypto_rules(self) -> None:
        if self.symbol not in ALPACA_PAPER_CRYPTO_ALLOWED_SYMBOLS:
            allowed = ", ".join(sorted(ALPACA_PAPER_CRYPTO_ALLOWED_SYMBOLS))
            raise CallerInputError(f"crypto symbol must be one of: {allowed}")
        if self.type != "limit":
            raise CallerInputError("crypto preview is limit-only")
        if self.time_in_force not in ALPACA_PAPER_CRYPTO_TIME_IN_FORCE:
            allowed_tif = ", ".join(sorted(ALPACA_PAPER_CRYPTO_TIME_IN_FORCE))
            raise CallerInputError(
                f"crypto time_in_force must be one of: {allowed_tif}"
            )
        if self.limit_price is None:
            raise CallerInputError("limit_price is required for crypto limit orders")

    def _validate_extended_hours_rules(self) -> None:
        """Refuse extended-hours requests Alpaca would reject, before any network call.

        Alpaca's extended-hours order rules (docs.alpaca.markets, "Orders at
        Alpaca", fetched 2026-11-25): the order must be a limit order and the
        time_in_force must be day or gtc. This surface is narrower on purpose:
        only ``day`` is accepted, and crypto is out of scope. Fractional qty is
        documented as permitted in extended hours for exchange-listed,
        fractionable assets; that eligibility is decided by the broker, so it is
        not checked here.
        """
        if not self.extended_hours:
            return
        if self.asset_class != "us_equity":
            raise CallerInputError(
                "extended_hours is supported for us_equity orders only"
            )
        if self.type != "limit":
            raise CallerInputError("extended_hours requires type=limit")
        if self.time_in_force != "day":
            raise CallerInputError("extended_hours requires time_in_force=day")

    def _validate_equity_rules(self, has_notional: bool) -> None:
        # notional + limit type is rejected for US equities — Alpaca only
        # supports equity notional orders for market orders in this surface.
        if has_notional and self.type == "limit":
            raise CallerInputError("notional is not supported for limit orders")
        if self.type == "limit" and self.limit_price is None:
            raise CallerInputError("limit_price is required for limit orders")
        if self.type == "market" and self.limit_price is not None:
            raise CallerInputError("limit_price is not allowed for market orders")

    @model_validator(mode="after")
    def validate_cross_field_rules(self) -> PreviewOrderInput:
        has_qty = self.qty is not None
        has_notional = self.notional is not None

        self._validate_quantity_selection(has_qty, has_notional)
        if self.asset_class == "crypto":
            self._validate_crypto_rules()
        else:
            self._validate_equity_rules(has_notional)
        self._validate_extended_hours_rules()
        return self


async def alpaca_paper_preview_order(
    symbol: str,
    side: str,
    type: str,  # noqa: A002
    qty: Decimal | None = None,
    notional: Decimal | None = None,
    time_in_force: str | None = None,
    limit_price: Decimal | None = None,
    stop_price: Decimal | None = None,
    client_order_id: str | None = None,
    asset_class: str = "us_equity",
    account_mode: str = ALPACA_PAPER_ACCOUNT_MODE,
    extended_hours: bool = False,
) -> dict[str, Any]:
    """Preview and validate an Alpaca paper US equity or narrow crypto order without submitting it.

    Pure validator + echo — preview only, no side effects, does not submit.
    Does NOT call POST /v2/orders. Submission goes through the explicit,
    paper-only, confirm-gated alpaca_paper_submit_order tool; cancellation goes
    through alpaca_paper_cancel_order. Alpaca paper is never routed through
    place_order, replace_order, modify_order, bulk-cancel, or generic order
    tools.
    """
    selected = normalize_alpaca_paper_account_mode(account_mode)
    validate_alpaca_paper_asset_class(selected, asset_class)
    validated = PreviewOrderInput(
        symbol=symbol,
        side=side,
        type=type,
        qty=qty,
        notional=notional,
        time_in_force=time_in_force,
        limit_price=limit_price,
        stop_price=stop_price,
        client_order_id=client_order_id,
        asset_class=asset_class,
        extended_hours=extended_hours,
    )
    if (
        selected == ALPACA_PAPER_LAB_ACCOUNT_MODE
        and validated.asset_class != "us_equity"
    ):
        raise CallerInputError("alpaca_paper_lab supports us_equity orders only")

    order_request: dict[str, Any] = {
        "symbol": validated.symbol,
        "side": validated.side,
        "type": validated.type,
        "time_in_force": validated.time_in_force,
        "qty": str(validated.qty) if validated.qty is not None else None,
        "notional": str(validated.notional) if validated.notional is not None else None,
        "limit_price": str(validated.limit_price)
        if validated.limit_price is not None
        else None,
        "stop_price": None,
        "client_order_id": validated.client_order_id,
        "asset_class": validated.asset_class,
    }
    # hk 6497: the key appears only when true, so the default echo is unchanged.
    if validated.extended_hours:
        order_request["extended_hours"] = True

    warnings: list[str] = []
    account_context: dict[str, Any] | None = None
    context_reason: str | None = None
    estimated_cost: str | None = None
    would_exceed_buying_power: bool | None = None

    try:
        service = _preview_service_for_account_mode(selected)
        cash = await service.get_cash()
        account_context = {
            "cash": str(cash.cash),
            "buying_power": str(cash.buying_power),
        }
    except AlpacaPaperEndpointError:
        raise  # fail closed — live endpoint is never allowed
    except AlpacaPaperConfigurationError:
        if selected == ALPACA_PAPER_LAB_ACCOUNT_MODE:
            raise
        warnings.append("context_unavailable")
        context_reason = (
            crypto_route_unavailable_reason() or CRYPTO_ROUTE_REASON_UNCONFIGURED
            if selected == ALPACA_PAPER_CRYPTO_ACCOUNT_MODE
            else None
        )
    except AlpacaPaperRequestError:
        warnings.append("context_unavailable")
        context_reason = (
            "alpaca_crypto_route_request_failed"
            if selected == ALPACA_PAPER_CRYPTO_ACCOUNT_MODE
            else None
        )

    if validated.qty is not None and validated.limit_price is not None:
        cost = validated.qty * validated.limit_price
        estimated_cost = str(cost)
        would_exceed_buying_power = (
            cost > Decimal(account_context["buying_power"])
            if account_context is not None
            else None
        )
    elif validated.asset_class == "crypto" and validated.notional is not None:
        estimated_cost = str(validated.notional)
        would_exceed_buying_power = (
            validated.notional > Decimal(account_context["buying_power"])
            if account_context is not None
            else None
        )

    result: dict[str, Any] = {
        "success": True,
        "account_mode": selected,
        "source": "alpaca_paper",
        "preview": True,
        "submitted": False,
        "order_request": order_request,
        "estimated_cost": estimated_cost,
        "account_context": account_context,
        "would_exceed_buying_power": would_exceed_buying_power,
        "warnings": warnings,
    }
    # Crypto only: say why no account context exists. Equity output is unchanged.
    if selected == ALPACA_PAPER_CRYPTO_ACCOUNT_MODE and account_context is None:
        result["account_context_reason"] = context_reason
    return result


def register_alpaca_paper_preview_tools(mcp: FastMCP) -> None:
    """Register Alpaca paper order preview MCP tool."""
    _ = mcp.tool(
        name="alpaca_paper_preview_order",
        description=(
            "Preview and validate an Alpaca paper US equity or narrow crypto order "
            "without submitting it. "
            "Pure validator + echo — preview only, no side effects, does not submit. "
            "Does NOT call POST /v2/orders. "
            "Submission goes through the explicit, paper-only, confirm-gated "
            "alpaca_paper_submit_order tool; cancellation goes through "
            "alpaca_paper_cancel_order. "
            "There is no Alpaca paper place_order / replace_order / modify_order / "
            "bulk-cancel tool, and Alpaca paper is never routed through generic "
            "place_order / cancel_order / modify_order tools."
        ),
    )(alpaca_paper_preview_order)


__all__ = [
    "ALPACA_PAPER_CRYPTO_ALLOWED_SYMBOLS",
    "ALPACA_PAPER_PREVIEW_TOOL_NAMES",
    "_FORBIDDEN_SERVICE_METHODS",
    "PreviewOrderInput",
    "alpaca_paper_preview_order",
    "register_alpaca_paper_preview_tools",
    "reset_alpaca_paper_preview_service_factory",
    "set_alpaca_paper_preview_service_factory",
]
