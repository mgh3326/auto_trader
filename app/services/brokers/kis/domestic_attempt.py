"""One E1 domestic mutation's broker evidence, scoped to the current call."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum


class AttemptState(StrEnum):
    NOT_DISPATCHED = "not_dispatched"
    UNKNOWN = "unknown"
    REJECTED = "rejected"


def explicit_rejection(status: object, payload: object) -> bool:
    """Only an observed 2xx, explicit business rejection with no ODNO proves it."""
    if (
        type(status) is not int
        or not 200 <= status < 300
        or not isinstance(payload, Mapping)
    ):
        return False
    rt_cd, msg_cd = payload.get("rt_cd"), payload.get("msg_cd")
    if not isinstance(rt_cd, str) or len(rt_cd) != 1 or rt_cd not in "123456789":
        return False
    if not isinstance(msg_cd, str) or not msg_cd.strip():
        return False
    output = payload.get("output")
    if output is not None and output != "" and not isinstance(output, Mapping):
        return False
    pending: list[object] = [payload]
    visited = 0
    while pending:
        visited += 1
        if visited > 256:
            return False
        item = pending.pop()
        if isinstance(item, Mapping):
            for key, value in item.items():
                if str(key).upper() in {
                    "ODNO",
                    "ORD_NO",
                    "ORDER_ID",
                    "ORDERID",
                } and value not in (None, ""):
                    return False
                if isinstance(value, (Mapping, list)):
                    pending.append(value)
        elif isinstance(item, list):
            pending.extend(item)
    return True


@dataclass
class DomesticSendAttempt:
    state: AttemptState = AttemptState.NOT_DISPATCHED
    accepted_response: bool = False
    on_http_completion: Callable[[], Awaitable[None]] | None = None

    def dispatched(self) -> None:
        self.state = AttemptState.UNKNOWN
        self.accepted_response = False

    async def http_finished(self) -> None:
        callback, self.on_http_completion = self.on_http_completion, None
        if callback is not None:
            await callback()

    def observe(self, status: object, payload: object) -> None:
        if self.state is not AttemptState.UNKNOWN:
            return
        if explicit_rejection(status, payload):
            self.state = AttemptState.REJECTED
        elif (
            type(status) is int and 200 <= status < 300 and isinstance(payload, Mapping)
        ):
            self.accepted_response = payload.get("rt_cd") == "0"


_CURRENT: ContextVar[DomesticSendAttempt | None] = ContextVar(
    "kis_domestic_attempt", default=None
)


def current_attempt() -> DomesticSendAttempt | None:
    return _CURRENT.get()


@contextmanager
def domestic_attempt() -> Iterator[DomesticSendAttempt]:
    attempt = DomesticSendAttempt()
    token = _CURRENT.set(attempt)
    try:
        yield attempt
    finally:
        _CURRENT.reset(token)
