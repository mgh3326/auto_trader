"""Read-only Binance account tool for the DEFAULT profile."""

import os
import re
from typing import Any

from mcp.types import ToolAnnotations

from app.core.config import settings
from app.services.brokers.binance.live_account import (
    FINGERPRINT_ENV,
    KEY_ENV,
    SECRET_ENV,
    read_account,
)
from app.services.brokers.binance.live_fills.client import FillClient


async def binance_live_get_account() -> dict[str, Any]:
    if not settings.BINANCE_LIVE_ACCOUNT_READ_ENABLED:
        return {"status": "error", "reason": "disabled"}
    credentials = {
        name: os.environ.get(name, "")
        for name in (KEY_ENV, SECRET_ENV, FINGERPRINT_ENV)
    }
    invalid = [
        name
        for name in (KEY_ENV, SECRET_ENV)
        if not re.fullmatch(r"[A-Za-z0-9]{1,256}", credentials[name])
    ]
    if not re.fullmatch(r"[0-9a-f]{64}", credentials[FINGERPRINT_ENV]):
        invalid.append(FINGERPRINT_ENV)
    if invalid:
        return {
            "status": "error",
            "reason": "configuration_unavailable",
            "settings": invalid,
        }
    client = FillClient(credentials[KEY_ENV], credentials[SECRET_ENV])
    try:
        return await read_account(client, credentials[FINGERPRINT_ENV])
    finally:
        await client.aclose()


def register(mcp: Any) -> None:
    mcp.tool(
        name="binance_live_get_account",
        description="Binance 실계좌의 Spot 잔고, USD-M 포지션과 P4 귀속, 미체결 주문을 읽습니다.",
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True),
    )(binance_live_get_account)
