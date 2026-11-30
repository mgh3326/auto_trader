"""Wire-shaped fixtures from Binance's USD-M account and wallet account APIs.

https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/account
https://developers.binance.com/en/docs/catalog/core-trading-wallet/api/rest-api/account
"""

import hashlib

import httpx
import pytest

from app.services.brokers.binance.usdm_live_pilot.readiness import (
    UNIVERSE,
    ReadinessClient,
    ReadinessError,
)

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "refusal", "count"),
    [
        ("ready", None, 4),
        ("account_unavailable", "account_read_failed_minus_2015", 1),
        ("futures_permission_off", "futures_key_permission_required", 2),
        ("redirect", "account_read_failed", 1),
        ("wrong_account", "account_fingerprint_mismatch", 4),
        ("crossed_margin", "isolated_one_x_required", 3),
        ("hedge_mode", "one_way_mode_required", 1),
    ],
)
async def test_readiness(scenario, refusal, count):
    seen = []
    payloads = {
        "/fapi/v1/accountConfig": {
            "canTrade": True,
            "dualSidePosition": scenario == "hedge_mode",
        },
        "/sapi/v1/account/apiRestrictions": {
            "enableFutures": scenario != "futures_permission_off"
        },
        "/fapi/v1/symbolConfig": [
            {
                "symbol": symbol,
                "marginType": "CROSSED" if scenario == "crossed_margin" else "ISOLATED",
                "leverage": 1,
            }
            for symbol in sorted(UNIVERSE)
        ],
        "/fapi/v3/balance": [
            {
                "asset": "USDT",
                "availableBalance": "100.0",
                "accountAlias": "fake-account",
            }
        ],
    }

    def transport(request):
        seen.append(request)
        assert request.method == "GET"
        host = (
            "api.binance.com"
            if request.url.path.startswith("/sapi/")
            else "fapi.binance.com"
        )
        assert request.url.host == host
        assert request.url.scheme == "https"
        assert request.headers["X-MBX-APIKEY"] == "fake-key"
        assert len(request.url.params["signature"]) == 64
        if scenario == "account_unavailable":
            return httpx.Response(401, json={"code": -2015, "msg": "Invalid API-key"})
        if scenario == "redirect":
            return httpx.Response(302, headers={"Location": "https://example.org"})
        return httpx.Response(200, json=payloads[request.url.path])

    client = ReadinessClient(
        "fake-key", "fake-secret", transport=httpx.MockTransport(transport)
    )
    fingerprint = hashlib.sha256(b"fake-account").hexdigest()
    if scenario == "wrong_account":
        fingerprint = "0" * 64
    try:
        if refusal:
            with pytest.raises(ReadinessError, match=f"^{refusal}$"):
                await client.check(expected_fingerprint=fingerprint)
        else:
            result = await client.check(expected_fingerprint=fingerprint)
            assert result.fingerprint == fingerprint
            assert result.available_usdt == 100
    finally:
        await client.aclose()
    assert len(seen) == count
