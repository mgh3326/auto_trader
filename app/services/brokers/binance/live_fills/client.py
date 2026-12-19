"""Signed GET facade for the live fill importer."""

import hashlib
import hmac
from enum import Enum

import httpx

from app.services.brokers.binance.usdm_live_pilot.signing import (
    FUTURES_HOST,
    PERMISSION_HOST,
    ReadinessError,
    intended_request,
    request_url,
    signed_headers,
)


class Feed(Enum):
    SPOT_ACCOUNT = (PERMISSION_HOST, "/api/v3/account")
    SPOT_TRADES = (PERMISSION_HOST, "/api/v3/myTrades")
    USD_TRADES = (FUTURES_HOST, "/fapi/v1/userTrades")
    USD_POSITIONS = (FUTURES_HOST, "/fapi/v3/positionRisk")
    USD_INCOME = (FUTURES_HOST, "/fapi/v1/income")
    USD_BALANCE = (FUTURES_HOST, "/fapi/v3/balance")


class AccountFeed(Enum):
    SPOT_OPEN_ORDERS = (PERMISSION_HOST, "/api/v3/openOrders")
    USD_OPEN_ORDERS = (FUTURES_HOST, "/fapi/v1/openOrders")
    USD_OPEN_ALGO_ORDERS = (FUTURES_HOST, "/fapi/v1/openAlgoOrders")
    USD_SYMBOL_CONFIG = (FUTURES_HOST, "/fapi/v1/symbolConfig")


class BadSymbol(ReadinessError):
    """Binance rejected the requested market identifier."""


class FillClient:
    def __init__(
        self,
        key: str,
        secret: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._key = key
        self._secret = secret.encode()
        self._http = httpx.AsyncClient(
            transport=transport, follow_redirects=False, trust_env=False, timeout=10
        )

    async def get(self, feed: Feed | AccountFeed, **fields: str) -> object:
        if type(feed) not in (Feed, AccountFeed):
            raise ReadinessError("unexpected_fill_endpoint")
        host, path = feed.value
        request = self._http.build_request(
            "GET",
            request_url(host, path, fields, self._secret, signed=True),
            headers=signed_headers(self._key),
        )
        if not intended_request(request, "GET", host, path):
            raise ReadinessError("unexpected_fill_request")
        try:
            response = await self._http.send(request, follow_redirects=False)
            body = response.json()
        except (httpx.HTTPError, ValueError):
            raise ReadinessError("account_read_failed") from None
        if (
            response.status_code == 400
            and isinstance(body, dict)
            and body.get("code") == -1121
        ):
            raise BadSymbol("bad_symbol")
        if not response.is_success or (isinstance(body, dict) and "code" in body):
            raise ReadinessError("account_read_failed")
        return body

    async def verify_account(self, expected: str) -> None:
        balances = await self.get(Feed.USD_BALANCE)
        aliases = [
            row.get("accountAlias")
            for row in records(balances)
            if row.get("asset") == "USDT"
        ]
        if (
            len(aliases) != 1
            or not isinstance(aliases[0], str)
            or not aliases[0].strip()
        ):
            raise ReadinessError("account_alias_missing")
        observed = hashlib.sha256(aliases[0].encode()).hexdigest()
        if not hmac.compare_digest(observed, expected):
            raise ReadinessError("account_fingerprint_mismatch")

    async def aclose(self) -> None:
        await self._http.aclose()


def records(body: object) -> list[dict]:
    if not isinstance(body, list) or any(not isinstance(row, dict) for row in body):
        raise ReadinessError("invalid_binance_records")
    return body
