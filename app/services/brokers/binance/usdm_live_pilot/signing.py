"""Shared request signing and URL checks for the Binance live key."""

import hmac
import time
from urllib.parse import urlencode

import httpx

FUTURES_HOST = "fapi.binance.com"
PERMISSION_HOST = "api.binance.com"


class ReadinessError(ValueError):
    """A Binance live read failure whose message is safe to show."""


def signed_headers(key: str) -> dict[str, str]:
    return {"X-MBX-APIKEY": key}


def request_url(
    host: str,
    path: str,
    fields: dict[str, str] | None,
    secret: bytes,
    *,
    signed: bool,
) -> str:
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
    signature = hmac.digest(secret, params.encode(), "sha256").hex()
    return f"https://{host}{path}?{params}" + (
        f"&signature={signature}" if signed else ""
    )


def intended_request(request: httpx.Request, method: str, host: str, path: str) -> bool:
    url = request.url
    return (
        request.method == method
        and url.scheme == "https"
        and url.port is None
        and not url.userinfo
        and not url.fragment
        and url.host == host
        and url.path == path
    )
