"""Isolated Binance spot REST client for the default-disabled P7 pilot."""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, localcontext
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import httpx

from . import constants
from .evidence import EvidenceError, _decimal
from .guards import Book
from .journal import OrderClaim, claim_key
from .rejections import response_proof

# httpcore DEBUG output can include signed query strings and credentials.
logging.getLogger("httpcore").setLevel(logging.WARNING)

HOST = "api.binance.com"
ORDER = "/api/v3/order"
ENDPOINTS = frozenset(
    {
        ("POST", ORDER),
        ("DELETE", ORDER),
        ("GET", ORDER),
        ("GET", "/api/v3/openOrders"),
        ("GET", "/api/v3/account"),
        ("GET", "/api/v3/myTrades"),
        ("GET", "/api/v3/ticker/bookTicker"),
        ("GET", "/api/v3/exchangeInfo"),
        ("GET", "/sapi/v1/account/apiRestrictions"),
    }
)
_PUBLIC = frozenset({"/api/v3/ticker/bookTicker", "/api/v3/exchangeInfo"})
_CLIENT_ID = re.compile(r"p7-[a-f0-9]{32}\Z")
_CANCEL_ID = re.compile(r"p7c-[a-f0-9]{32}\Z")


class ClientError(ValueError):
    """Safe refusal/uncertainty code without provider or credential text."""


class PreWireRefused(ClientError):
    """The client proved locally that the HTTP send has not started."""


class ExchangeRejected(ClientError):
    """A direct documented rejection proves this request had no effect."""

    def __init__(self, proof: Mapping[str, object]) -> None:
        super().__init__("exchange_rejected")
        self.proof = dict(proof)


@dataclass(frozen=True, slots=True)
class Account:
    fingerprint: str
    balances: Mapping[str, Decimal]


@dataclass(frozen=True, slots=True)
class SendPermit:
    """Pre-send validation's book observation, after the dispatch marker commits."""

    book_request_started: float
    kst_day: date
    limit_price: Decimal | None = None


BeforeSend = Callable[[], Awaitable[bool | SendPermit]]
BeforeWire = Callable[[], Awaitable[bool]]


def _kst_today() -> date:
    return datetime.now(ZoneInfo("Asia/Seoul")).date()


class _ScrubTransport(httpx.AsyncBaseTransport):
    """Do not let httpx's request log retain signed query parameters."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self.inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            guard = request.extensions.pop("p7_wire_guard", None)
            if guard is not None:
                try:
                    permitted = await guard()
                except Exception:  # noqa: BLE001 - never enter transport on failed proof
                    permitted = False
                if permitted is not True:
                    raise PreWireRefused("wire_fence_refused")
            return await self.inner.handle_async_request(request)
        finally:
            request.url = request.url.copy_with(query=None)
            request.headers.pop("X-MBX-APIKEY", None)

    async def aclose(self) -> None:
        await self.inner.aclose()


def _confirmed(request_id: str, confirm: str) -> bool:
    try:
        claim_key(request_id)
        if not isinstance(confirm, str):
            return False
        return hmac.compare_digest(request_id.encode("ascii"), confirm.encode("ascii"))
    except (UnicodeError, ValueError):
        return False


class SpotClient:
    def __init__(
        self,
        api_key: str,
        secret: str,
        expected_fingerprint: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if (
            not isinstance(api_key, str)
            or not re.fullmatch(r"[A-Za-z0-9]{1,256}", api_key)
            or not isinstance(secret, str)
            or not re.fullmatch(r"[A-Za-z0-9]{1,256}", secret)
            or not isinstance(expected_fingerprint, str)
            or not re.fullmatch(r"[a-f0-9]{64}", expected_fingerprint)
        ):
            raise ClientError("pilot_credentials_unavailable")
        self._api_key = api_key
        self._secret = secret.encode("utf-8")
        self._expected_fingerprint = expected_fingerprint
        inner = (
            transport
            if transport is not None
            else httpx.AsyncHTTPTransport(retries=0, trust_env=False)
        )
        self._http = httpx.AsyncClient(
            transport=_ScrubTransport(inner),
            follow_redirects=False,
            trust_env=False,
            timeout=10,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _request(
        self,
        method: str,
        path: str,
        fields: Mapping[str, str],
        *,
        request_id: str = "",
        confirm: str = "",
        before_send: BeforeSend | None = None,
        before_wire: BeforeWire | None = None,
    ) -> object:
        constants.assert_limits_locked()
        if (method, path) not in ENDPOINTS:
            raise ClientError("unexpected_endpoint")
        if (
            any(
                not isinstance(key, str) or not isinstance(value, str)
                for key, value in fields.items()
            )
            or {"timestamp", "recvWindow", "signature"} & fields.keys()
        ):
            raise ClientError("request_fields_invalid")
        is_order = path == ORDER
        if is_order and (
            os.environ.get("BINANCE_SPOT_LIVE_PILOT_ENABLED") != "true"
            or not _confirmed(request_id, confirm)
        ):
            raise ClientError("order_gate_closed")
        if is_order:
            await self.readiness()
        if method in {"POST", "DELETE"} and before_send is None:
            raise ClientError("dispatch_fence_required")
        if method == "POST" and before_wire is None:
            raise ClientError("wire_fence_required")

        original_fields = dict(fields)
        permit: bool | SendPermit = False
        if before_send is not None:
            try:
                permit = await before_send()
            except Exception:  # noqa: BLE001 - a failed fence never permits a send
                pass
            if (method == "POST" and type(permit) is not SendPermit) or (
                method != "POST" and permit is not True
            ):
                raise ClientError("dispatch_fence_refused")

        if (
            method == "POST"
            and type(permit) is SendPermit
            and permit.limit_price is not None
        ):
            updated_price: Decimal | None = None
            try:
                original_price = _decimal(original_fields.get("price"), positive=True)
                quantity = _decimal(original_fields.get("quantity"), positive=True)
                updated_price = _decimal(format(permit.limit_price, "f"), positive=True)
                with localcontext() as context:
                    context.prec = 100
                    valid_reprice = (
                        original_fields.get("side") == "SELL"
                        and original_fields.get("timeInForce") == "IOC"
                        and updated_price >= original_price
                        and updated_price * quantity
                        <= constants.LOCKED_LIMITS.order_notional_usdt
                    )
            except (EvidenceError, ValueError, TypeError):
                valid_reprice = False
            if not valid_reprice or updated_price is None:
                raise PreWireRefused("repricing_invalid")
            original_fields["price"] = format(updated_price, "f")

        # Build and sign only after the potentially slow pre-send checks and
        # durable marker. A stale recvWindow must not strand a sent marker.
        params = original_fields
        signed = path not in _PUBLIC
        if signed:
            params.update(timestamp=str(time.time_ns() // 1_000_000), recvWindow="5000")
        encoded = urlencode(params)
        if signed:
            encoded += (
                "&signature="
                + hmac.digest(self._secret, encoded.encode(), "sha256").hex()
            )
        headers = {"X-MBX-APIKEY": self._api_key} if signed else {}
        if method == "GET":
            request = self._http.build_request(
                method, f"https://{HOST}{path}?{encoded}", headers=headers
            )
        else:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            request = self._http.build_request(
                method, f"https://{HOST}{path}", headers=headers, content=encoded
            )

        def valid_request() -> bool:
            url = request.url
            return (
                request.method == method
                and url.scheme == "https"
                and url.host == HOST
                and url.port is None
                and not url.userinfo
                and not url.fragment
                and url.path == path
                and (
                    url.query == encoded.encode()
                    if method == "GET"
                    else not url.query and request.content == encoded.encode()
                )
            )

        def refuse_before_wire(reason: str) -> None:
            if (method == "POST" and type(permit) is SendPermit) or (
                method == "DELETE" and permit is True
            ):
                raise PreWireRefused(reason)
            raise ClientError(reason)

        if not valid_request():
            refuse_before_wire("unexpected_request")
        if method == "POST":
            allowed = False
            try:
                if before_wire is not None:
                    allowed = await before_wire()
            except Exception:  # noqa: BLE001 - failed lease/kill reads cannot send
                pass
            if allowed is not True:
                refuse_before_wire("wire_fence_refused")
        if is_order and (
            os.environ.get("BINANCE_SPOT_LIVE_PILOT_ENABLED") != "true"
            or not _confirmed(request_id, confirm)
        ):
            refuse_before_wire("order_gate_closed")
        if method == "POST" and (
            type(permit) is not SendPermit
            or not 0
            <= time.monotonic() - permit.book_request_started
            <= constants.LOCKED_LIMITS.quote_max_age_seconds
            or permit.kst_day != _kst_today()
        ):
            refuse_before_wire("dispatch_fence_refused")
        if method == "POST":

            async def transport_guard() -> bool:
                if before_wire is None or await before_wire() is not True:
                    return False
                return (
                    os.environ.get("BINANCE_SPOT_LIVE_PILOT_ENABLED") == "true"
                    and _confirmed(request_id, confirm)
                    and type(permit) is SendPermit
                    and 0
                    <= time.monotonic() - permit.book_request_started
                    <= constants.LOCKED_LIMITS.quote_max_age_seconds
                    and permit.kst_day == _kst_today()
                )

            request.extensions["p7_wire_guard"] = transport_guard
        failed = False
        pre_wire_refused = False
        body: object = None
        rejection: Mapping[str, object] | None = None
        try:
            response = await self._http.send(request, follow_redirects=False)
            if not response.is_success:
                if method in {"POST", "DELETE"}:
                    rejection = response_proof(
                        method, response.status_code, response.content
                    )
                failed = True
            else:
                body = response.json()
        except PreWireRefused:
            pre_wire_refused = True
        except Exception:  # noqa: BLE001 - provider errors may contain signed URLs
            failed = True
        if pre_wire_refused:
            raise PreWireRefused("wire_fence_refused") from None
        if rejection is not None:
            raise ExchangeRejected(rejection)
        if failed:
            raise ClientError(
                "send_uncertain" if method in {"POST", "DELETE"} else "read_failed"
            ) from None
        return body

    async def readiness(self) -> Account:
        permissions = await self._request("GET", "/sapi/v1/account/apiRestrictions", {})
        if not isinstance(permissions, dict) or any(
            permissions.get(name) is not False
            for name in (
                "enableWithdrawals",
                "enableMargin",
                "enablePortfolioMarginTrading",
                "enableInternalTransfer",
            )
        ):
            raise ClientError("key_permissions_refused")
        if any(
            type(permissions.get(name)) is not bool
            for name in ("enableFutures", "permitsUniversalTransfer")
        ):
            raise ClientError("key_permissions_refused")
        if permissions.get("enableSpotAndMarginTrading") is not True:
            raise ClientError("spot_permission_unavailable")
        return await self._account_after_permissions()

    async def _account_after_permissions(self) -> Account:
        account = await self._request("GET", "/api/v3/account", {})
        if (
            not isinstance(account, dict)
            or account.get("canTrade") is not True
            or account.get("accountType") != "SPOT"
        ):
            raise ClientError("account_unavailable")
        uid = account.get("uid")
        if type(uid) is not int or uid <= 0:
            raise ClientError("account_identity_unknown")
        fingerprint = hashlib.sha256(str(uid).encode("ascii")).hexdigest()
        if not hmac.compare_digest(fingerprint, self._expected_fingerprint):
            raise ClientError("account_fingerprint_mismatch")
        rows = account.get("balances")
        if not isinstance(rows, list):
            raise ClientError("account_balance_unknown")
        balances: dict[str, Decimal] = {}
        tracked = {"USDT"} | {
            symbol.removesuffix("USDT") for symbol in constants.LOCKED_LIMITS.symbols
        }
        try:
            for row in rows:
                if not isinstance(row, dict):
                    raise EvidenceError("balance_invalid")
                asset = row.get("asset")
                if not isinstance(asset, str) or not asset:
                    raise EvidenceError("balance_invalid")
                if asset not in tracked:
                    continue
                if asset in balances:
                    raise EvidenceError("balance_invalid")
                balances[asset] = _decimal(row.get("free"))
        except EvidenceError:
            raise ClientError("account_balance_unknown") from None
        return Account(fingerprint, balances)

    async def book(self, symbol: str) -> Book:
        if symbol not in constants.LOCKED_LIMITS.symbols:
            raise ClientError("symbol_not_allowed")
        await self.readiness()
        started = time.monotonic()
        result = await self._request(
            "GET", "/api/v3/ticker/bookTicker", {"symbol": symbol}
        )
        try:
            if not isinstance(result, dict) or result.get("symbol") != symbol:
                raise EvidenceError("book_invalid")
            bid = _decimal(result.get("bidPrice"), positive=True)
            ask = _decimal(result.get("askPrice"), positive=True)
            _decimal(result.get("bidQty"), positive=True)
            _decimal(result.get("askQty"), positive=True)
        except EvidenceError:
            raise ClientError("book_unavailable") from None
        return Book(bid, ask, started)

    async def exchange_info(self, symbol: str) -> object:
        if symbol not in constants.LOCKED_LIMITS.symbols:
            raise ClientError("symbol_not_allowed")
        await self.readiness()
        return await self._request("GET", "/api/v3/exchangeInfo", {"symbol": symbol})

    async def open_orders(self, symbol: str) -> object:
        if symbol not in constants.LOCKED_LIMITS.symbols:
            raise ClientError("symbol_not_allowed")
        await self.readiness()
        return await self._request("GET", "/api/v3/openOrders", {"symbol": symbol})

    async def get_order(
        self,
        symbol: str,
        *,
        request_id: str,
        confirm: str,
        client_order_id: str | None = None,
        order_id: int | None = None,
    ) -> object:
        if symbol not in constants.LOCKED_LIMITS.symbols or (
            client_order_id is None
        ) == (order_id is None):
            raise ClientError("order_identity_invalid")
        if client_order_id is not None:
            if not _CLIENT_ID.fullmatch(client_order_id):
                raise ClientError("order_identity_invalid")
            fields = {"symbol": symbol, "origClientOrderId": client_order_id}
        else:
            if type(order_id) is not int or order_id < 0:
                raise ClientError("order_identity_invalid")
            fields = {"symbol": symbol, "orderId": str(order_id)}
        return await self._request(
            "GET", ORDER, fields, request_id=request_id, confirm=confirm
        )

    async def trades(self, symbol: str, order_id: int) -> list[object]:
        if (
            symbol not in constants.LOCKED_LIMITS.symbols
            or type(order_id) is not int
            or order_id < 0
        ):
            raise ClientError("order_identity_invalid")
        await self.readiness()
        result: list[object] = []
        last_id = -1
        for _ in range(20):
            # Without fromId Binance returns the most recent trades. Starting
            # at zero proves that older fills were not silently omitted.
            fields = {
                "symbol": symbol,
                "orderId": str(order_id),
                "limit": "1000",
                "fromId": str(last_id + 1),
            }
            page = await self._request("GET", "/api/v3/myTrades", fields)
            if not isinstance(page, list) or len(page) > 1000:
                raise ClientError("trade_pages_incomplete")
            for row in page:
                if (
                    not isinstance(row, dict)
                    or type(row.get("id")) is not int
                    or row["id"] <= last_id
                ):
                    raise ClientError("trade_pages_incomplete")
                last_id = row["id"]
                result.append(row)
            if len(page) < 1000:
                return result
        raise ClientError("trade_pages_incomplete")

    async def submit(
        self,
        claim: OrderClaim,
        *,
        confirm: str,
        before_send: BeforeSend,
        before_wire: BeforeWire,
    ) -> object:
        if claim.symbol == "BNBUSDT":
            raise ClientError("bnb_fee_bound_unproven")
        if not _CLIENT_ID.fullmatch(claim.key):
            raise ClientError("order_identity_invalid")
        if (
            claim.symbol not in constants.LOCKED_LIMITS.symbols
            or claim.side not in {"BUY", "SELL"}
            or claim.origin not in {"board", "fillwire"}
            or (claim.origin == "board" and claim.time_in_force != "GTC")
            or (
                claim.origin == "fillwire"
                and (claim.side != "SELL" or claim.time_in_force != "IOC")
            )
            or type(claim.price) is not Decimal
            or type(claim.quantity) is not Decimal
            or not claim.price.is_finite()
            or not claim.quantity.is_finite()
            or claim.price <= 0
            or claim.quantity <= 0
        ):
            raise ClientError("order_shape_invalid")
        with localcontext() as context:
            context.prec = 100
            if (
                claim.price * claim.quantity
                > constants.LOCKED_LIMITS.order_notional_usdt
            ):
                raise ClientError("order_notional_limit")
        fields = {
            "symbol": claim.symbol,
            "side": claim.side,
            "type": "LIMIT",
            "timeInForce": claim.time_in_force,
            "quantity": format(claim.quantity, "f"),
            "price": format(claim.price, "f"),
            "newClientOrderId": claim.key,
        }
        return await self._request(
            "POST",
            ORDER,
            fields,
            request_id=claim.request_id,
            confirm=confirm,
            before_send=before_send,
            before_wire=before_wire,
        )

    async def cancel(
        self,
        *,
        request_id: str,
        confirm: str,
        symbol: str,
        order_id: int,
        before_send: BeforeSend,
    ) -> object:
        if (
            symbol not in constants.LOCKED_LIMITS.symbols
            or type(order_id) is not int
            or order_id < 0
        ):
            raise ClientError("order_identity_invalid")
        cancel_id = claim_key(request_id, cancel=True)
        if not _CANCEL_ID.fullmatch(cancel_id):
            raise ClientError("order_identity_invalid")
        return await self._request(
            "DELETE",
            ORDER,
            {"symbol": symbol, "orderId": str(order_id), "newClientOrderId": cancel_id},
            request_id=request_id,
            confirm=confirm,
            before_send=before_send,
        )
