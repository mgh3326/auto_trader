"""Fixed-origin, GET-only Bithumb HTTP transport and JWT authentication."""

import hashlib
import json
import time
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum
from typing import Any
from uuid import uuid4

import httpx
import jwt

REST_ORIGIN = "https://api.bithumb.com"
PRIVATE_WS_URL = "wss://ws-api.bithumb.com/websocket/v2/private"


class ReadEndpoint(Enum):
    ORDERBOOK = "/v1/orderbook"
    TRADES = "/v1/trades/ticks"
    CANDLES = "/v1/candles/minutes/1"
    VIRTUAL_WARNING = "/v1/market/virtual_asset_warning"
    MARKET_WARNING = "/v1/market/all"
    ACCOUNTS = "/v1/accounts"
    WALLET = "/v1/status/wallet"
    FEES = "/v1/orders/chance"


_PRIVATE = frozenset({ReadEndpoint.ACCOUNTS, ReadEndpoint.WALLET, ReadEndpoint.FEES})


class BithumbError(RuntimeError):
    """Safe-to-report error without provider response or authorization data."""


def decode_payload(raw: str | bytes) -> Any:
    def reject_constant(_: str) -> None:
        raise ValueError("non-finite JSON number")

    return json.loads(raw, parse_float=Decimal, parse_constant=reject_constant)


class Credentials:
    def __init__(self, key: str, secret: str) -> None:
        if not key or not secret:
            raise BithumbError("BITHUMB_API_KEY and BITHUMB_API_SECRET are required")
        self._key = key
        self._secret = secret

    @classmethod
    def from_settings(cls) -> "Credentials":
        from app.core.config import settings

        return cls(
            settings.bithumb_api_key.get_secret_value(),
            settings.bithumb_api_secret.get_secret_value(),
        )

    def headers(self, query: bytes = b"") -> dict[str, str]:
        claims: dict[str, str | int] = {
            "access_key": self._key,
            "nonce": str(uuid4()),
            "timestamp": time.time_ns() // 1_000_000,
        }
        if query:
            claims.update(
                query_hash=hashlib.sha512(query).hexdigest(), query_hash_alg="SHA512"
            )
        return {
            "Authorization": f"Bearer {jwt.encode(claims, self._secret, algorithm='HS256')}"
        }


class Reader:
    def __init__(self, credentials: Credentials | None = None) -> None:
        self._credentials = credentials
        self._http = httpx.AsyncClient(
            follow_redirects=False,
            trust_env=False,
            timeout=15.0,
        )

    async def __aenter__(self) -> "Reader":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self._http.aclose()

    async def read(self, endpoint: ReadEndpoint, **params: str) -> tuple[datetime, Any]:
        if type(endpoint) is not ReadEndpoint:
            raise BithumbError("invalid Bithumb read endpoint")
        request = self._http.build_request(
            "GET", REST_ORIGIN + endpoint.value, params=params
        )
        url = request.url
        if (
            url.scheme != "https"
            or url.host != "api.bithumb.com"
            or url.port not in (None, 443)
            or url.userinfo
            or url.path != endpoint.value
        ):
            raise BithumbError("invalid Bithumb HTTP destination")
        if endpoint in _PRIVATE:
            if self._credentials is None:
                raise BithumbError("Bithumb private read requires credentials")
            request.headers.update(self._credentials.headers(url.query))
        try:
            response = await self._http.send(request, follow_redirects=False)
        except httpx.HTTPError:
            raise BithumbError(f"Bithumb {endpoint.name} transport failed") from None
        received = datetime.now(UTC)
        if not response.is_success:
            raise BithumbError(
                f"Bithumb {endpoint.name} returned HTTP {response.status_code}"
            )
        try:
            return received, decode_payload(response.content)
        except ValueError:
            raise BithumbError(
                f"Bithumb {endpoint.name} returned invalid JSON"
            ) from None
