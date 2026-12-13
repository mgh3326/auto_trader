"""Signed GET facade for the live fill importer."""

import hashlib
import hmac
from enum import Enum

from app.services.brokers.binance.usdm_live_pilot.readiness import (
    FUTURES_HOST,
    PERMISSION_HOST,
    ReadinessClient,
    ReadinessError,
)


class Feed(Enum):
    SPOT_ACCOUNT = (PERMISSION_HOST, "/api/v3/account")
    SPOT_TRADES = (PERMISSION_HOST, "/api/v3/myTrades")
    USD_TRADES = (FUTURES_HOST, "/fapi/v1/userTrades")
    USD_POSITIONS = (FUTURES_HOST, "/fapi/v3/positionRisk")
    USD_INCOME = (FUTURES_HOST, "/fapi/v1/income")
    USD_BALANCE = (FUTURES_HOST, "/fapi/v3/balance")


class FillClient:
    def __init__(self, signer: ReadinessClient) -> None:
        self._signer = signer

    async def get(self, feed: Feed, **fields: str) -> object:
        if type(feed) is not Feed:
            raise ReadinessError("unexpected_fill_endpoint")
        host, path = feed.value
        return await self._signer.request(
            path, host=host, fields=fields, signed=True, confirm=False
        )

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
        await self._signer.aclose()


def records(body: object) -> list[dict]:
    if not isinstance(body, list) or any(not isinstance(row, dict) for row in body):
        raise ReadinessError("invalid_binance_records")
    return body
