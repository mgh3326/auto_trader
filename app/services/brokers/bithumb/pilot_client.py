"""Fixed-host Bithumb P5 transport, pending consolidation with hk 7391."""

import base64
import hashlib
import hmac
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from urllib.parse import urlencode
from uuid import uuid4

import httpx
from websockets.asyncio.client import ClientConnection, connect

from .pilot_policy import OrderIntent, PilotRejected

REST = "https://api.bithumb.com"
SUBMIT_PATH = "/v2/orders"
PRIVATE_WS = "wss://ws-api.bithumb.com/websocket/v2/private"


def _encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


class PilotClient:
    def __init__(self, key: str, secret: str, http: httpx.AsyncClient) -> None:
        if not key or not secret:
            raise PilotRejected("missing_BITHUMB_API_KEY_or_BITHUMB_API_SECRET")
        self._key = key
        self._secret = secret.encode()
        self._http = http

    def _auth(self, query: str = "") -> dict[str, str]:
        fields = {
            "access_key": self._key,
            "nonce": str(uuid4()),
            "timestamp": int(time.time() * 1000),
        }
        if query:
            fields["query_hash"] = hashlib.sha512(query.encode()).hexdigest()
            fields["query_hash_alg"] = "SHA512"
        header = _encode(b'{"alg":"HS256","typ":"JWT"}')
        payload = _encode(json.dumps(fields, separators=(",", ":")).encode())
        message = f"{header}.{payload}"
        signature = _encode(hmac.digest(self._secret, message.encode(), "sha256"))
        return {"Authorization": f"Bearer {message}.{signature}"}

    async def _request(
        self, method: str, path: str, params: dict[str, str], *, private: bool = True
    ) -> object:
        query = urlencode(params)
        url = httpx.URL(REST + path)
        if (
            url.scheme != "https"
            or url.host != "api.bithumb.com"
            or url.port is not None
            or url.userinfo
        ):
            raise PilotRejected("invalid_rest_endpoint")
        response = await self._http.request(
            method,
            url,
            params=params if method != "POST" else None,
            json=params if method == "POST" else None,
            headers=self._auth(query) if private else None,
            follow_redirects=False,
        )
        response.raise_for_status()
        return response.json(parse_float=Decimal)

    async def accounts(self) -> object:
        return await self._request("GET", "/v1/accounts", {})

    async def chance(self, market: str) -> object:
        return await self._request("GET", "/v1/orders/chance", {"market": market})

    async def orderbook(self, market: str) -> object:
        return await self._request(
            "GET", "/v1/orderbook", {"markets": market}, private=False
        )

    async def submit(self, claim: str, intent: OrderIntent) -> object:
        body = {
            "market": intent.market,
            "side": intent.side,
            "order_type": "limit",
            "price": format(intent.price, "f"),
            "volume": format(intent.quantity, "f"),
            "client_order_id": claim,
        }
        if intent.post_only:
            body["time_in_force"] = "post_only"
        return await self._request("POST", SUBMIT_PATH, body)

    async def query(self, claim: str) -> object:
        return await self._request("GET", "/v1/order", {"client_order_id": claim})

    async def cancel(self, claim: str) -> object:
        return await self._request("DELETE", "/v2/order", {"client_order_id": claim})

    @asynccontextmanager
    async def stream(self, market: str) -> AsyncIterator[ClientConnection]:
        # A fixed URI and an explicit redirect veto protect the Authorization header.
        if PRIVATE_WS != "wss://ws-api.bithumb.com/websocket/v2/private":
            raise PilotRejected("invalid_ws_endpoint")
        async with _PrivateConnect(
            PRIVATE_WS, additional_headers=self._auth(), proxy=None, open_timeout=5
        ) as socket:
            await socket.send(
                json.dumps(
                    [{"ticket": str(uuid4())}, {"type": "myOrder", "codes": [market]}]
                )
            )
            yield socket


class _PrivateConnect(connect):
    def process_redirect(self, exc: Exception) -> Exception:
        return exc
