"""DB Securities REST snapshots and mock-port market-data subscriptions."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from types import MappingProxyType
from typing import TYPE_CHECKING

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

if TYPE_CHECKING:
    from app.core.config import Settings
    from app.services.redis_token_manager import RedisTokenManager

REST_ORIGIN = "https://openapi.dbsec.co.kr:8443"
WS_URL = "wss://openapi.dbsec.co.kr:17070/websocket"
TOKEN_PATH = "/oauth2/token"
_TOKEN_REJECTIONS = ("IGW00121", "IGW00122", "IGW00123")
REST_PATHS = MappingProxyType(
    {"FOPRICE": "/api/v1/quote/kr-futureoption/inquiry/price"}
)
NIGHT_FIELDS = MappingProxyType(
    {
        "F40": ("prpr", "CntgVol", "AcmlVol"),
        "F41": tuple(
            f"{prefix}{level}"
            for prefix in ("askp", "bidp", "AskpRsqn", "BidpRsqn")
            for level in range(1, 6)
        ),
    }
)
DAY_FIELDS = ("Prpr", "Bidp1", "Askp1", "AcmlVol", "HtsOtstStplQty")

# WebSocket debug output would include the token in the subscription frame.
_WS_LOGGER = logging.Logger(__name__ + ".websocket", level=logging.WARNING)
_WS_LOGGER.addHandler(logging.NullHandler())


class DBSECError(Exception):
    """Boundary failure with a message safe to display."""


class _NoRedirectConnection(connect):
    def process_redirect(self, exc: Exception) -> Exception:
        return exc


@dataclass(frozen=True)
class Observation:
    api_id: str
    symbol: str
    first_received_at: datetime
    provider_date: date | None
    provider_time: time | None
    values: dict[str, str]


@dataclass(frozen=True)
class DBSECConfig:
    enabled: str
    app_key: str = field(repr=False)
    app_secret: str = field(repr=False)
    issuance_mode: str = "self"

    @classmethod
    def from_settings(cls, settings: Settings) -> DBSECConfig:
        return cls(
            settings.dbsec_marketdata_enabled,
            settings.dbsec_app_key.get_secret_value() if settings.dbsec_app_key else "",
            settings.dbsec_app_secret.get_secret_value()
            if settings.dbsec_app_secret
            else "",
            settings.broker_token_issuance_mode,
        )

    def check(self) -> None:
        missing = [
            name
            for name, ready in (
                ("DBSEC_MARKETDATA_ENABLED", self.enabled == "true"),
                ("DBSEC_APP_KEY", bool(self.app_key.strip())),
                ("DBSEC_APP_SECRET", bool(self.app_secret.strip())),
            )
            if not ready
        ]
        if missing:
            raise DBSECError(", ".join(missing))


def validate_symbol(symbol: str) -> None:
    if re.fullmatch(r"[A-Z0-9]{8}", symbol) is None:
        raise DBSECError("Expected an eight-character DB Securities contract code")


def _check_destination(url: httpx.URL, *, websocket: bool, path: str) -> None:
    scheme, port = ("wss", 17070) if websocket else ("https", 8443)
    if (
        (url.scheme, url.host, url.port) != (scheme, "openapi.dbsec.co.kr", port)
        or url.raw_path != path.encode()
        or url.userinfo
        or url.fragment
    ):
        raise DBSECError("DB Securities destination rejected")


def _values(payload: dict, fields: tuple[str, ...]) -> dict[str, str]:
    values = {
        name: value
        for name in fields
        if isinstance(value := payload.get(name), str)
        and re.fullmatch(r"[+-]?[0-9]+(?:\.[0-9]+)?", value)
    }
    if not values:
        raise DBSECError("DB Securities market data has no documented numeric fields")
    return values


class DBSECClient:
    def __init__(
        self, config: DBSECConfig, *, transport: httpx.AsyncBaseTransport | None = None
    ):
        self._config = config
        self._transport = transport
        self._tokens: RedisTokenManager | None = None

    async def __aenter__(self) -> DBSECClient:
        self._config.check()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        if self._tokens is not None:
            await self._tokens.close()

    async def _post(
        self, api_id: str, *, symbol: str | None = None, token: str | None = None
    ) -> tuple[dict, datetime]:
        self._config.check()
        path = TOKEN_PATH if api_id == "oauth" else REST_PATHS.get(api_id)
        if path is None:
            raise DBSECError("DB Securities REST operation rejected")
        url = httpx.URL(REST_ORIGIN + path)
        _check_destination(url, websocket=False, path=path)
        async with httpx.AsyncClient(
            transport=self._transport,
            follow_redirects=False,
            trust_env=False,
            timeout=10,
        ) as client:
            if api_id == "oauth":
                request = client.build_request(
                    "POST",
                    url,
                    data={
                        "grant_type": "client_credentials",
                        "appkey": self._config.app_key,
                        "appsecretkey": self._config.app_secret,
                        "scope": "oob",
                    },
                )
            else:
                request = client.build_request(
                    "POST",
                    url,
                    headers={
                        "authorization": f"Bearer {token}",
                        "cont_yn": "N",
                        "cont_key": "",
                    },
                    json={"In": {"InputCondMrktDivCode": "KF", "InputIscd1": symbol}},
                )
            _check_destination(request.url, websocket=False, path=path)
            try:
                response = await client.send(request, follow_redirects=False)
                received = datetime.now(UTC)
                payload = response.json()
            except (httpx.HTTPError, ValueError):
                raise DBSECError("DB Securities REST request failed") from None
        if (
            token is not None
            and response.status_code == 400
            and isinstance(payload, dict)
            and payload.get("rsp_cd") in _TOKEN_REJECTIONS
        ):
            if self._tokens is not None and self._config.issuance_mode == "self":
                await self._tokens.clear_token(failed_token=token)
            raise DBSECError("DB Securities cached token rejected")
        if not response.is_success:
            raise DBSECError("DB Securities REST request failed")
        if not isinstance(payload, dict):
            raise DBSECError("Invalid DB Securities REST response")
        return payload, received

    async def _issue_token(self) -> tuple[str, int]:
        payload, _ = await self._post("oauth")
        token, ttl = payload.get("access_token"), payload.get("expires_in")
        if isinstance(ttl, str) and re.fullmatch(r"[0-9]{1,8}", ttl):
            ttl = int(ttl)
        if not isinstance(token, str) or not token or type(ttl) is not int or ttl <= 60:
            raise DBSECError("Invalid DB Securities OAuth response")
        return token, ttl

    async def _get_token(self) -> str:
        self._config.check()
        if self._tokens is None:
            from app.services.redis_token_manager import RedisTokenManager

            key_hash = hashlib.sha256(self._config.app_key.encode()).hexdigest()
            self._tokens = RedisTokenManager(f"dbsec:marketdata:{key_hash}")
        if self._config.issuance_mode != "self":
            token = await self._tokens.get_token(force_redis_check=True)
            if token is None:
                raise DBSECError(
                    "DB Securities token cache miss in read-only issuance mode"
                )
            return token
        return await self._tokens.refresh_token_with_lock(self._issue_token)

    async def day_quote(self, symbol: str) -> Observation:
        validate_symbol(symbol)
        self._config.check()
        _check_destination(
            httpx.URL(REST_ORIGIN + REST_PATHS["FOPRICE"]),
            websocket=False,
            path=REST_PATHS["FOPRICE"],
        )
        payload, received = await self._post(
            "FOPRICE", symbol=symbol, token=await self._get_token()
        )
        out = payload.get("Out")
        if payload.get("rsp_cd") != "00000" or not isinstance(out, dict):
            raise DBSECError("DB Securities day quote rejected")
        return Observation(
            "FOPRICE", symbol, received, None, None, _values(out, DAY_FIELDS)
        )

    async def night_stream(self, symbol: str) -> AsyncIterator[Observation]:
        validate_symbol(symbol)
        self._config.check()
        url = httpx.URL(WS_URL)
        _check_destination(url, websocket=True, path="/websocket")
        token = await self._get_token()
        _check_destination(url, websocket=True, path="/websocket")
        try:
            async with _NoRedirectConnection(
                WS_URL, proxy=None, max_size=65536, logger=_WS_LOGGER
            ) as ws:
                for api_id in NIGHT_FIELDS:
                    _check_destination(url, websocket=True, path="/websocket")
                    await ws.send(
                        json.dumps(
                            {
                                "header": {"token": token, "tr_type": "1"},
                                "body": {"tr_cd": api_id, "tr_key": f"EK{symbol}"},
                            }
                        )
                    )
                    await asyncio.sleep(0.1)
                async for raw in ws:
                    received = datetime.now(UTC)
                    observation = decode_night(raw, symbol, received)
                    if observation is not None:
                        yield observation
        except (OSError, WebSocketException, ValueError):
            raise DBSECError("DB Securities night stream failed") from None


def decode_night(
    raw: str | bytes, symbol: str, received: datetime
) -> Observation | None:
    message = json.loads(raw)
    if not isinstance(message, dict):
        raise DBSECError("Invalid DB Securities WebSocket frame")
    header, body = message.get("header") or {}, message.get("body") or {}
    if not isinstance(header, dict) or not isinstance(body, dict):
        raise DBSECError("Invalid DB Securities WebSocket envelope")
    code = header.get("rsp_cd") or body.get("rsp_cd") or message.get("rsp_cd")
    if code is not None:
        if code not in ("0", "00000"):
            raise DBSECError("DB Securities night subscription rejected")
        return None
    api_id = header.get("tr_cd") or body.get("tr_cd")
    if (
        not isinstance(api_id, str)
        or api_id not in NIGHT_FIELDS
        or body.get("ShrnIscd") != symbol
    ):
        return None
    hour = body.get("BsopHour")
    day = body.get("BsopDate") if api_id == "F40" else None
    if (
        not isinstance(hour, str)
        or re.fullmatch(r"[0-9]{6}", hour) is None
        or (
            api_id == "F40"
            and (not isinstance(day, str) or re.fullmatch(r"[0-9]{8}", day) is None)
        )
    ):
        raise DBSECError("Invalid DB Securities provider clock")
    return Observation(
        api_id,
        symbol,
        received,
        datetime.strptime(day, "%Y%m%d").date() if day is not None else None,
        datetime.strptime(hour, "%H%M%S").time(),
        _values(body, NIGHT_FIELDS[api_id]),
    )
