"""The ORB paper order namespace shared by the runner and retro/v1."""

from datetime import date
from typing import Literal

ORB_SYMBOLS = ("QQQ", "NVDA")
ORB_ORDER_ID_PATTERN = r"^orbp-[0-9]{8}-(QQQ|NVDA)-(entry|exit)$"
OrbLeg = Literal["entry", "exit"]


def orb_client_order_id(session: date, symbol: str, leg: OrbLeg) -> str:
    if symbol not in ORB_SYMBOLS or leg not in ("entry", "exit"):
        raise ValueError("invalid ORB symbol or leg")
    session_key = session.isoformat().replace("-", "")
    return f"orbp-{session_key}-{symbol}-{leg}"


ORB_SOURCE_KEY = "orb_source_buy_client_order_id"
