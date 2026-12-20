"""Pilot-local authorization checked by the KIS domestic transport."""

import hashlib
import hmac
import os
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Literal

from app.services.kis_live_p2_limits import P2_PRICE_CAP, p2_order_quantity

GATE = "KIS_LIVE_P2_NXT_ENABLED"


def account_reference(settings: Any, account: tuple[str, str]) -> str:
    return hmac.new(
        settings.kis_app_secret.encode(),
        f"kis_live_p2:{account[0]}:{account[1]}".encode(),
        hashlib.sha256,
    ).hexdigest()


@dataclass(slots=True)
class PilotDispatch:
    symbol: str
    side: Literal["buy", "sell"]
    price: int
    before_send: Callable[[], Awaitable[None]]
    order_no: str | None = None
    branch_no: str | None = None
    account_ref: str | None = None
    quantity: int = 1
    _started: bool = field(default=False, init=False, repr=False)


_current: ContextVar[PilotDispatch | None] = ContextVar(
    "kis_live_p2_dispatch", default=None
)


def has_pilot_dispatch() -> bool:
    return _current.get() is not None


@contextmanager
def pilot_dispatch(order: PilotDispatch, *, confirm: bool) -> Iterator[None]:
    if confirm is not True or os.environ.get(GATE) != "true":
        raise PermissionError("KIS P2 requires its live gate and explicit confirmation")
    if _current.get() is not None:
        raise RuntimeError("nested KIS P2 dispatch")
    if (order.order_no is None) != (order.branch_no is None):
        raise ValueError("P2 cancel must carry confirmed broker order and branch")
    token = _current.set(order)
    try:
        yield
    finally:
        _current.reset(token)


def current_pilot_dispatch(
    *,
    symbol: str,
    side: str,
    quantity: int,
    price: int,
    is_mock: bool,
    order_no: str | None = None,
    branch_no: str | None = None,
    account_ref: str | None = None,
) -> PilotDispatch | None:
    order = _current.get()
    if order is None:
        return None
    if (
        is_mock
        or order.account_ref is None
        or order.account_ref != account_ref
        or type(quantity) is not int
        or quantity != order.quantity
        or quantity < 1
        or type(price) is not int
        or not 0 < price <= P2_PRICE_CAP
        or (
            order.order_no is None
            and side == "buy"
            and quantity != p2_order_quantity(price)
        )
        or (symbol, side, price, order_no, branch_no)
        != (order.symbol, order.side, order.price, order.order_no, order.branch_no)
    ):
        raise PermissionError("KIS P2 dispatch does not match the authorized leg")
    return order


def pilot_send_hook(
    dispatch: PilotDispatch, original: Callable[[], Awaitable[None]] | None
) -> Callable[[], Awaitable[None]]:
    async def before_send() -> None:
        if dispatch._started or os.environ.get(GATE) != "true":
            raise PermissionError("KIS P2 mutation already attempted or disabled")
        dispatch._started = True
        if original is not None:
            await original()
        await dispatch.before_send()
        if os.environ.get(GATE) != "true":
            raise PermissionError("KIS P2 disabled before transport")

    return before_send
