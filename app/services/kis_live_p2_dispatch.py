"""Pilot-local authorization checked by the KIS domestic transport."""

import hashlib
import hmac
import os
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Literal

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
    _started: bool = field(default=False, init=False, repr=False)
    _resubmit_budget: int = field(default=0, init=False, repr=False)

    def allow_resubmit(self) -> None:
        """Re-arm the send hook for exactly one more HTTP attempt.

        Called by the order path only after a response that proves no order
        was created (a gateway throttle rejection: <500, ``rt_cd != "0"``, no
        ODNO). The attempt cap lives in the caller
        (``MAX_THROTTLE_RESUBMITS``); this only lets the one-attempt hook
        fire again. Ambiguous outcomes never reach this call.
        """
        self._resubmit_budget = 1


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
        or quantity != 1
        or type(price) is not int
        or not 0 < price <= 300_000
        or (symbol, side, price, order_no, branch_no)
        != (order.symbol, order.side, order.price, order.order_no, order.branch_no)
    ):
        raise PermissionError("KIS P2 dispatch does not match the authorized leg")
    return order


def pilot_send_hook(
    dispatch: PilotDispatch, original: Callable[[], Awaitable[None]] | None
) -> Callable[[], Awaitable[None]]:
    # Bounded resubmits re-enter the order call with the already-wrapped hook;
    # wrapping it again would consume the resubmit budget per layer instead.
    if getattr(original, "_kis_p2_dispatch", None) is dispatch:
        return original

    async def before_send() -> None:
        if dispatch._started:
            if dispatch._resubmit_budget <= 0:
                raise PermissionError("KIS P2 mutation already attempted")
            dispatch._resubmit_budget -= 1
        if os.environ.get(GATE) != "true":
            raise PermissionError("KIS P2 disabled")
        dispatch._started = True
        if original is not None:
            await original()
        await dispatch.before_send()
        if os.environ.get(GATE) != "true":
            raise PermissionError("KIS P2 disabled before transport")

    before_send._kis_p2_dispatch = dispatch  # type: ignore[attr-defined]
    return before_send
