from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

import httpx
from pydantic import ValidationError

from app.services.brokers.alpaca.config import AlpacaPaperSettings
from app.services.brokers.alpaca.endpoints import (
    FORBIDDEN_TRADING_BASE_URLS,
    PAPER_TRADING_BASE_URL,
)
from app.services.brokers.alpaca.exceptions import (
    AlpacaPaperConfigurationError,
    AlpacaPaperEndpointError,
    AlpacaPaperIdentityMismatch,
    AlpacaPaperOrderNotFound,
    AlpacaPaperRequestError,
)
from app.services.brokers.alpaca.schemas import (
    AccountActivity,
    AccountSnapshot,
    Asset,
    CashBalance,
    Fill,
    MarketClock,
    Order,
    OrderRequest,
    Position,
)
from app.services.brokers.alpaca.transport import HTTPTransport, HttpxTransport
from app.services.brokers.client_order_ids import (
    BrokerClientIdTarget,
    assert_broker_client_order_id,
)

_ORDER_NOT_FOUND = object()


@dataclass(frozen=True)
class _UnreadableFill:
    """A malformed FILL row with only safe attribution fields retained."""

    id: str | None = None
    activity_type: str = "FILL"
    symbol: str | None = None
    qty: Any = None
    price: Any = None
    side: str | None = None
    transaction_time: datetime | None = None
    order_id: str | None = None
    cum_qty: Any = None
    leaves_qty: Any = None
    order_status: str | None = None


def _parse_fill_activity(item: Any) -> Fill | _UnreadableFill:
    try:
        return Fill.model_validate(item)
    except ValidationError:
        if not isinstance(item, dict):
            return _UnreadableFill()

    def text_field(key: str) -> str | None:
        value = item.get(key)
        return value if isinstance(value, str) else None

    def decimal_field(key: str) -> Decimal | None:
        value = item.get(key)
        if value is None or isinstance(value, bool | float):
            return None
        try:
            parsed = Decimal(str(value))
        except (ArithmeticError, ValueError):
            return None
        return parsed if parsed.is_finite() else None

    raw_time = item.get("transaction_time")
    transaction_time = raw_time if isinstance(raw_time, datetime) else None
    if transaction_time is None and isinstance(raw_time, str):
        try:
            transaction_time = datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
        except ValueError:
            pass

    # Do not keep or report the payload. Retaining this bounded set lets the
    # fee matcher conservatively identify the affected order and close it.
    return _UnreadableFill(
        id=text_field("id"),
        symbol=text_field("symbol"),
        qty=decimal_field("qty"),
        price=decimal_field("price"),
        side=text_field("side"),
        transaction_time=transaction_time,
        order_id=text_field("order_id"),
        cum_qty=decimal_field("cum_qty"),
        leaves_qty=decimal_field("leaves_qty"),
        order_status=text_field("order_status"),
    )


class AlpacaPaperBrokerService:
    def __init__(
        self,
        transport: HTTPTransport | None = None,
        settings: AlpacaPaperSettings | None = None,
        *,
        profile: str | None = None,
    ) -> None:
        if settings is None:
            settings = (
                AlpacaPaperSettings.from_app_settings()
                if profile is None
                else AlpacaPaperSettings.from_app_settings(profile=profile)
            )

        if (
            profile == "clean"
            or settings.expected_account_id_suffix is not None
            or settings.expected_account_number_suffix is not None
        ) and (
            not settings.expected_account_id_suffix
            or not settings.expected_account_number_suffix
        ):
            raise AlpacaPaperConfigurationError(
                "clean Alpaca route requires expected account identity suffixes"
            )

        if not settings.api_key or not settings.api_secret:
            raise AlpacaPaperConfigurationError(
                "alpaca_paper_api_key and alpaca_paper_api_secret must both be set"
            )

        base_url = settings.base_url.rstrip("/")

        if base_url in FORBIDDEN_TRADING_BASE_URLS:
            raise AlpacaPaperEndpointError(
                f"Forbidden trading base URL: '{base_url}'. "
                "Only the paper endpoint is allowed."
            )

        if base_url != PAPER_TRADING_BASE_URL:
            raise AlpacaPaperEndpointError(
                f"Trading base URL must be exactly '{PAPER_TRADING_BASE_URL}', "
                f"got '{base_url}'."
            )

        self._settings = settings
        self._identity_verified = False
        self._identity_check_in_progress = False
        self._transport: HTTPTransport = transport or HttpxTransport(
            base_url=base_url,
            api_key=settings.api_key,
            api_secret=settings.api_secret,
        )

    async def _request(
        self,
        method: str,
        path: str,
        **kwargs: Any,
    ) -> Any:
        skip_identity = bool(kwargs.pop("_skip_identity", False))
        lookup_order = kwargs.pop("_lookup_order", False)
        strict_lookup = kwargs.pop("_strict_lookup", False)
        if (
            not skip_identity
            and not self._identity_verified
            and (
                self._settings.expected_account_id_suffix is not None
                or self._settings.expected_account_number_suffix is not None
            )
        ):
            await self._verify_physical_identity()
        try:
            response = await self._transport.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise AlpacaPaperRequestError(str(exc)) from exc

        if lookup_order and response.status_code == 404:
            return _ORDER_NOT_FOUND

        if response.status_code >= 400:
            raise AlpacaPaperRequestError(
                f"HTTP {response.status_code}: {response.text}",
                status_code=response.status_code,
            )

        if strict_lookup and response.status_code != 200:
            return None

        if response.status_code == 204 or not response.content:
            return None

        return response.json()

    async def _verify_physical_identity(self) -> None:
        """Bind configured credentials to the configured physical account.

        The expected values are deployment configuration. They are deliberately
        not derived from ``profile`` or from a crypto/equity label.
        """
        if self._identity_verified:
            return
        if self._identity_check_in_progress:
            raise AlpacaPaperConfigurationError(
                "Alpaca account identity check re-entered"
            )
        self._identity_check_in_progress = True
        try:
            data = await self._request("GET", "/v2/account", _skip_identity=True)
            actual_id = str(data.get("id") or "").strip().lower()
            actual_number = str(data.get("account_number") or "").strip().lower()
            expected_id = (
                str(self._settings.expected_account_id_suffix or "").strip().lower()
            )
            expected_number = (
                str(self._settings.expected_account_number_suffix or "").strip().lower()
            )
            if not actual_id.endswith(expected_id) or not actual_number.endswith(
                expected_number
            ):
                raise AlpacaPaperIdentityMismatch(
                    "Alpaca account physical identity mismatch; refusing broker access"
                )
            self._identity_verified = True
        finally:
            self._identity_check_in_progress = False

    async def get_account(self) -> AccountSnapshot:
        data = await self._request("GET", "/v2/account")
        return AccountSnapshot.model_validate(data)

    async def get_cash(self) -> CashBalance:
        data = await self._request("GET", "/v2/account")
        return CashBalance(
            cash=data["cash"],
            buying_power=data["buying_power"],
        )

    async def get_clock(self) -> MarketClock:
        return MarketClock.model_validate(await self._request("GET", "/v2/clock"))

    async def get_asset(self, symbol: str) -> Asset:
        return Asset.model_validate(await self._request("GET", f"/v2/assets/{symbol}"))

    async def list_positions(self) -> list[Position]:
        data = await self._request("GET", "/v2/positions")
        if not data:
            return []
        return [Position.model_validate(item) for item in data]

    async def get_position(self, symbol: str) -> Position | None:
        """Read-only current paper position for a symbol (None if flat / 404).

        Used as the fresh sell-eligibility evidence right before a sell POST.
        Never mutates. Alpaca positions use the slashless symbol for crypto
        (e.g. BTC/USD -> BTCUSD); callers should pass the broker symbol form.
        """
        try:
            data = await self._request("GET", f"/v2/positions/{symbol}")
        except AlpacaPaperRequestError as exc:
            if getattr(exc, "status_code", None) == 404:
                return None
            raise
        if not data:
            return None
        return Position.model_validate(data)

    async def list_assets(
        self,
        *,
        status: str | None = None,
        asset_class: str | None = None,
    ) -> list[Asset]:
        params: dict[str, str] = {}
        if status is not None:
            params["status"] = status
        if asset_class is not None:
            params["asset_class"] = asset_class
        data = await self._request("GET", "/v2/assets", params=params)
        if not data:
            return []
        return [Asset.model_validate(item) for item in data]

    async def submit_order(self, request: OrderRequest) -> Order:
        body = request.model_dump(mode="json", exclude_none=True)
        if request.client_order_id is not None:
            assert_broker_client_order_id(
                target=BrokerClientIdTarget.ALPACA_PAPER,
                client_order_id=request.client_order_id,
            )
        data = await self._request("POST", "/v2/orders", json=body)
        return Order.model_validate(data)

    async def list_orders(
        self,
        *,
        status: str | None = None,
        limit: int | None = None,
    ) -> list[Order]:
        params: dict[str, str | int] = {}
        if status is not None:
            params["status"] = status
        if limit is not None:
            params["limit"] = limit
        data = await self._request("GET", "/v2/orders", params=params)
        if not data:
            return []
        return [Order.model_validate(item) for item in data]

    async def list_open_orders(self, *, symbol: str, side: str) -> list[Order]:
        """Open orders of one symbol and side, filtered by the API (hk 8212).

        ``status=open``, ``symbols`` and ``side`` are sent so a single matching
        order is enough to see it, however many other orders the account has. The
        reply must be a JSON list: a null or malformed body is an error, never an
        empty-book proof.
        """
        data = await self._request(
            "GET",
            "/v2/orders",
            params={
                "status": "open",
                "symbols": symbol,
                "side": side,
                "limit": 500,
            },
        )
        if not isinstance(data, list):
            raise AlpacaPaperRequestError("malformed open-orders response")
        return [
            order
            for order in (Order.model_validate(item) for item in data)
            if order.symbol == symbol and order.side == side
        ]

    async def cancel_order(self, order_id: str) -> None:
        await self._request("DELETE", f"/v2/orders/{order_id}")

    async def get_order(self, order_id: str) -> Order:
        data = await self._request("GET", f"/v2/orders/{order_id}")
        return Order.model_validate(data)

    async def get_order_by_client_order_id(
        self, client_order_id: str, *, report_not_found: bool = False
    ) -> Order | None:
        """Read an order; optionally distinguish endpoint 404 from empty data."""
        assert_broker_client_order_id(
            target=BrokerClientIdTarget.ALPACA_PAPER,
            client_order_id=client_order_id,
        )
        data = await self._request(
            "GET",
            "/v2/orders:by_client_order_id",
            params={"client_order_id": client_order_id},
            _lookup_order=True,
            _strict_lookup=report_not_found,
        )
        if data is _ORDER_NOT_FOUND:
            if report_not_found:
                raise AlpacaPaperOrderNotFound(
                    "Alpaca paper order lookup returned 404", status_code=404
                )
            return None
        if not data:
            return None
        return Order.model_validate(data)

    async def list_fills(
        self,
        *,
        after: datetime | None = None,
        until: datetime | None = None,
        limit: int | None = None,
        page_token: str | None = None,
        page_size: int | None = None,
        direction: str | None = None,
    ) -> list[Fill]:
        params: dict[str, str | int] = {}
        if after is not None:
            params["after"] = after.isoformat()
        if until is not None:
            params["until"] = until.isoformat()
        if page_token is not None:
            params["page_token"] = page_token
        effective_page_size = page_size if page_size is not None else limit
        if effective_page_size is not None:
            params["page_size"] = effective_page_size
        if direction is not None:
            params["direction"] = direction
        data = await self._request("GET", "/v2/account/activities/FILL", params=params)
        if not data:
            return []
        return [_parse_fill_activity(item) for item in data]

    async def list_account_activities(
        self,
        activity_type: str,
        *,
        page_token: str | None = None,
        page_size: int | None = None,
        direction: str | None = None,
    ) -> list[AccountActivity]:
        """Read one page of the fee activity feed (``CFEE`` or ``FEE`` only).

        https://docs.alpaca.markets/us/reference/getaccountactivitiesbyactivitytype-1
        """
        if activity_type not in {"CFEE", "FEE"}:
            raise ValueError("activity_type must be CFEE or FEE")
        params: dict[str, str | int] = {}
        if page_token is not None:
            params["page_token"] = page_token
        if page_size is not None:
            params["page_size"] = page_size
        if direction is not None:
            params["direction"] = direction
        data = await self._request(
            "GET", f"/v2/account/activities/{activity_type}", params=params
        )
        if not data:
            return []
        if not isinstance(data, list):
            raise AlpacaPaperRequestError("account activity response is not a list")
        return [AccountActivity.model_validate(item) for item in data]
