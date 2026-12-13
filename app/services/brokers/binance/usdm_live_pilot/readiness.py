"""Signed, read-only preflight for the Binance USD-M live pilot."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

import httpx

from .receipts import DEFINITIVE_ORDER_REJECTIONS

FUTURES_HOST = "fapi.binance.com"
PERMISSION_HOST = "api.binance.com"
PERMISSION_PATH = "/sapi/v1/account/apiRestrictions"
ACCOUNT_PATH = "/fapi/v1/accountConfig"
SYMBOL_PATH = "/fapi/v1/symbolConfig"
BALANCE_PATH = "/fapi/v3/balance"
READ_ENDPOINTS = frozenset(
    {
        (PERMISSION_HOST, PERMISSION_PATH),
        (PERMISSION_HOST, "/api/v3/account"),
        (PERMISSION_HOST, "/api/v3/myTrades"),
        (FUTURES_HOST, ACCOUNT_PATH),
        (FUTURES_HOST, SYMBOL_PATH),
        (FUTURES_HOST, BALANCE_PATH),
        *(
            (FUTURES_HOST, path)
            for path in (
                "/fapi/v1/order",
                "/fapi/v1/openOrders",
                "/fapi/v1/openAlgoOrders",
                "/fapi/v3/positionRisk",
                "/fapi/v1/income",
                "/fapi/v1/userTrades",
                "/fapi/v1/klines",
                "/fapi/v1/ticker/bookTicker",
                "/fapi/v1/exchangeInfo",
                "/fapi/v1/premiumIndex",
            )
        ),
    }
)
UNIVERSE = frozenset({"BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT"})
LEVERAGE = 1


class ReadinessError(ValueError):
    """A preflight failure whose message is safe to show to the operator."""


class OrderNotSent(ReadinessError):
    """The transport did not dispatch the order."""


class OrderRejected(ReadinessError):
    """Binance definitively rejected the request before accepting the order."""


@dataclass(frozen=True)
class ReadyAccount:
    fingerprint: str
    available_usdt: Decimal


class ReadinessClient:
    def __init__(
        self,
        api_key: str,
        api_secret: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._key = api_key
        self._secret = api_secret.encode()
        self._http = httpx.AsyncClient(
            transport=transport, follow_redirects=False, trust_env=False, timeout=10
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _read(self, host: str, path: str) -> object:
        return await self.request(path, host=host)

    async def request(
        self,
        path: str,
        *,
        host: str = FUTURES_HOST,
        fields: dict[str, str] | None = None,
        signed: bool = True,
        confirm: bool = False,
        quote_started: float | None = None,
        quote_time_ms: int | None = None,
        entry_deadline_ms: int | None = None,
    ) -> object:
        method = "POST" if confirm else "GET"
        if (host, path) not in READ_ENDPOINTS:
            raise ReadinessError("unexpected_endpoint")
        if confirm and (
            os.environ.get("BINANCE_USDM_LIVE_PILOT_ENABLED") != "true"
            or host != FUTURES_HOST
            or path != "/fapi/v1/order"
            or not signed
        ):
            raise OrderNotSent("send_gate_closed")
        if confirm and (
            fields is None
            or set(fields)
            != {
                "symbol",
                "side",
                "type",
                "positionSide",
                "quantity",
                "newClientOrderId",
                "reduceOnly",
                "price",
                "timeInForce",
            }
            or fields["symbol"] not in UNIVERSE
            or fields["side"] not in {"BUY", "SELL"}
            or fields["type"] != "LIMIT"
            or fields["timeInForce"] != "IOC"
            or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", fields["price"])
            or Decimal(fields["price"]) <= 0
            or fields["positionSide"] != "BOTH"
            or fields["reduceOnly"] not in {"true", "false"}
            or quote_started is None
            or (fields["reduceOnly"] == "false" and entry_deadline_ms is None)
            or not re.fullmatch(r"p4-[a-f0-9]{30}", fields["newClientOrderId"])
            or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", fields["quantity"])
            or Decimal(fields["quantity"]) <= 0
        ):
            raise OrderNotSent("order_shape_invalid")
        params = urlencode(
            {
                **(fields or {}),
                **(
                    {"timestamp": time.time_ns() // 1_000_000, "recvWindow": 5000}
                    if signed
                    else {}
                ),
            }
        )
        signature = hmac.digest(self._secret, params.encode(), "sha256").hex()
        request = self._http.build_request(
            method,
            f"https://{host}{path}?{params}"
            + (f"&signature={signature}" if signed else ""),
            headers={"X-MBX-APIKEY": self._key} if signed else {},
        )
        url = request.url
        if (
            request.method != method
            or url.scheme != "https"
            or url.port is not None
            or url.userinfo
            or url.fragment
            or url.host != host
            or url.path != path
        ):
            raise OrderNotSent("unexpected_request")
        if quote_started is not None:
            now_ms = time.time_ns() // 1_000_000
            if (
                quote_time_ms is None
                or not 0 <= now_ms - quote_time_ms <= 2000
                or not 0 <= time.monotonic() - quote_started <= 2
            ):
                raise OrderNotSent("entry_reference_stale")
            if entry_deadline_ms is not None and now_ms >= entry_deadline_ms:
                raise OrderNotSent("entry_expired")
        connect_failed = False
        write_started = False

        async def trace(event: str, _info: dict[str, object]) -> None:
            nonlocal connect_failed, write_started
            if event in {
                "connection.connect_tcp.failed",
                "connection.start_tls.failed",
            }:
                connect_failed = True
            if event.endswith(".send_request_headers.started"):
                write_started = True

        if confirm:
            request.extensions["trace"] = trace
        try:
            response = await self._http.send(request, follow_redirects=False)
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            if confirm and not write_started:
                if type(exc) is httpx.ConnectTimeout:
                    raise OrderNotSent("connect_timeout_before_request") from None
                if type(exc) is httpx.ConnectError and connect_failed:
                    raise OrderNotSent("connect_error_before_request") from None
            raise ReadinessError("account_read_failed") from None
        if confirm and response.status_code == 503 and isinstance(body, dict):
            message = body.get("msg")
            if (
                message
                == "Unknown error, please check your request or try again later."
            ):
                raise ReadinessError("account_read_failed")
            # Binance USD-M § C, -1008: "Meaning: System overload; 100% failure."
            # https://developers.binance.com/docs/derivatives/usds-margined-futures/general-info#http-503-status-message-variants--handling
            if type(body.get("code")) is int and body["code"] == -1008:
                raise OrderRejected("binance_503_overload")
            if message in (
                "Service Unavailable.",
                "Internal error; unable to process your request. Please try again.",
            ):
                raise OrderRejected("binance_503_failed")
        if (
            confirm
            and response.status_code == 400
            and isinstance(body, dict)
            and type(body.get("code")) is int
            and body["code"] in DEFINITIVE_ORDER_REJECTIONS
        ):
            raise OrderRejected(f"binance_{body['code']}")
        if isinstance(body, dict) and body.get("code") == -2015:
            raise ReadinessError("account_read_failed_minus_2015")
        if not response.is_success or (isinstance(body, dict) and "code" in body):
            raise ReadinessError("account_read_failed")
        return body

    async def check(
        self, *, expected_fingerprint: str, require_available: bool = True
    ) -> ReadyAccount:
        account = await self._read(FUTURES_HOST, ACCOUNT_PATH)
        if not isinstance(account, dict) or account.get("canTrade") is not True:
            raise ReadinessError("usd_m_trading_unavailable")
        if account.get("dualSidePosition") is not False:
            raise ReadinessError("one_way_mode_required")

        permissions = await self._read(PERMISSION_HOST, PERMISSION_PATH)
        if (
            not isinstance(permissions, dict)
            or permissions.get("enableFutures") is not True
        ):
            raise ReadinessError("futures_key_permission_required")

        configs = await self._read(FUTURES_HOST, SYMBOL_PATH)
        if not isinstance(configs, list):
            raise ReadinessError("symbol_config_invalid")
        checked: set[str] = set()
        for row in configs:
            if not isinstance(row, dict) or not isinstance(row.get("symbol"), str):
                raise ReadinessError("symbol_config_invalid")
            symbol = row["symbol"]
            if symbol not in UNIVERSE:
                continue
            if (
                symbol in checked
                or type(row.get("leverage")) is not int
                or row["leverage"] != LEVERAGE
                or row.get("marginType") != "ISOLATED"
            ):
                raise ReadinessError("isolated_one_x_required")
            checked.add(symbol)
        if checked != UNIVERSE:
            raise ReadinessError("symbol_config_incomplete")

        balances = await self._read(FUTURES_HOST, BALANCE_PATH)
        if not isinstance(balances, list) or any(
            not isinstance(row, dict) for row in balances
        ):
            raise ReadinessError("balance_invalid")
        usdt = [row for row in balances if row.get("asset") == "USDT"]
        if len(usdt) != 1:
            raise ReadinessError("balance_invalid")
        alias = usdt[0].get("accountAlias")
        available = usdt[0].get("availableBalance")
        if (
            not isinstance(alias, str)
            or not alias.strip()
            or not isinstance(available, str)
        ):
            raise ReadinessError("balance_invalid")
        fingerprint = hashlib.sha256(alias.encode()).hexdigest()
        if not hmac.compare_digest(fingerprint, expected_fingerprint):
            raise ReadinessError("account_fingerprint_mismatch")
        try:
            available_usdt = Decimal(available)
        except InvalidOperation:
            raise ReadinessError("balance_invalid") from None
        if not available_usdt.is_finite() or (
            require_available and available_usdt <= 0
        ):
            raise ReadinessError("positive_usdt_balance_required")
        return ReadyAccount(fingerprint, available_usdt)
