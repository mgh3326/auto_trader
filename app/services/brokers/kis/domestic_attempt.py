"""One E1 domestic mutation's broker evidence, scoped to the current call."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from app.services.brokers.kis.order_id import normalize_broker_order_id


class AttemptState(StrEnum):
    NOT_DISPATCHED = "not_dispatched"
    UNKNOWN = "unknown"
    REJECTED = "rejected"


class LiveSendDeadlineExceeded(TimeoutError):
    """The E1 authority deadline elapsed before the HTTP attempt finished."""


class DomesticAcknowledgmentAmbiguous(RuntimeError):
    """A live order response does not prove a single order identity."""


@dataclass(frozen=True, slots=True)
class BrokerAcknowledgment:
    order_id: str
    branch_no: str | None


_ORDER_ID_KEYS = frozenset({"ODNO", "ORD_NO", "ORDER_ID", "ORDERID"})


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key in KIS response")
        result[key] = value
    return result


def _order_identifiers(payload: object) -> list[object] | None:
    identifiers: list[object] = []
    pending: list[object] = [payload]
    visited = 0
    while pending:
        visited += 1
        if visited > 256:
            return None
        item = pending.pop()
        if isinstance(item, Mapping):
            for key, value in item.items():
                if str(key).upper() in _ORDER_ID_KEYS and value not in (None, ""):
                    identifiers.append(value)
                if isinstance(value, (Mapping, list)):
                    pending.append(value)
        elif isinstance(item, list):
            pending.extend(item)
    return identifiers


def parse_domestic_ack(status: object, payload: object) -> BrokerAcknowledgment | None:
    """Accept only one consistent order identity from a successful KIS response."""
    if (
        type(status) is not int
        or not 200 <= status < 300
        or type(payload) is not dict
        or type(payload.get("rt_cd")) is not str
        or payload.get("rt_cd") != "0"
    ):
        return None
    output = payload.get("output")
    if type(output) is not dict:
        return None
    ids = _order_identifiers(payload)
    if ids is None:
        return None
    normalized: set[str] = set()
    for value in ids:
        identifier = normalize_broker_order_id(value)
        if not identifier or not identifier.isprintable():
            return None
        normalized.add(identifier)
    if len(normalized) != 1:
        return None
    output_ids = {
        normalize_broker_order_id(value)
        for key, value in output.items()
        if str(key).upper() in {"ODNO", "ORD_NO"} and value not in (None, "")
    }
    order_id = next(iter(normalized))
    if order_id not in output_ids:
        return None
    branch = normalize_broker_order_id(output.get("KRX_FWDG_ORD_ORGNO"))
    if branch is not None and not branch.isprintable():
        branch = None
    return BrokerAcknowledgment(order_id, branch)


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
    identifiers = _order_identifiers(payload)
    return identifiers is not None and not identifiers


@dataclass
class DomesticSendAttempt:
    state: AttemptState = AttemptState.NOT_DISPATCHED
    accepted_response: bool = False
    on_http_completion: Callable[[], Awaitable[None]] | None = None
    authority_timeout_seconds: float | None = None
    plan_deadline: float | None = None
    expects_order_ack: bool = False
    e1_live_cancel: bool = False
    ack_commit_required: bool = False
    requested_venue: str | None = None
    revoked: bool = False
    acknowledgment: BrokerAcknowledgment | None = None
    ack_ready: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    ack_committed: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    _response_body: bytes | None = field(default=None, repr=False)
    _response_status: int | None = field(default=None, repr=False)
    _response_observed: bool = field(default=False, repr=False)
    _strict_rejection: bool = field(default=False, repr=False)
    _strict_cancel_success: bool = field(default=False, repr=False)

    def revoke(self) -> bool:
        if self.state is not AttemptState.NOT_DISPATCHED:
            return False
        self.revoked = True
        return True

    def dispatched(self) -> None:
        if self.revoked:
            raise LiveSendDeadlineExceeded("KIS live send authority revoked")
        self.state = AttemptState.UNKNOWN
        # A Python signal handler may revoke between the first check and the
        # fence assignment. Do not cross the wire in that interleaving.
        if self.revoked:
            self.state = AttemptState.NOT_DISPATCHED
            raise LiveSendDeadlineExceeded("KIS live send authority revoked")
        self.accepted_response = False

    async def http_finished(self) -> None:
        callback, self.on_http_completion = self.on_http_completion, None
        if callback is not None:
            await callback()

    def retain_response(self, response: Any) -> None:
        """Keep the buffered response in memory before the first cleanup await."""
        if not self.expects_order_ack and not self.e1_live_cancel:
            return
        self._response_observed = True
        status = getattr(response, "status_code", None)
        if type(status) is not int or not 200 <= status < 300:
            return
        try:
            body = response.content
        except Exception:  # noqa: BLE001 - malformed response is not evidence
            return
        if type(body) is bytes:
            self._response_body = body
            self._response_status = status

    def capture_acknowledgment(self) -> None:
        """Parse retained response evidence once, including during cancellation."""
        body, self._response_body = self._response_body, None
        if body is None:
            return
        try:
            payload = json.loads(body, object_pairs_hook=_unique_json_object)
        except Exception:  # noqa: BLE001 - malformed response is not evidence
            return
        self._strict_rejection = explicit_rejection(self._response_status, payload)
        if self.e1_live_cancel:
            self._strict_cancel_success = (
                type(payload) is dict
                and type(payload.get("rt_cd")) is str
                and payload.get("rt_cd") == "0"
            )
        self._observe_ack(self._response_status, payload)

    def _observe_ack(self, status: object, payload: object) -> None:
        if not self.expects_order_ack:
            return
        ack = parse_domestic_ack(status, payload)
        if ack is not None:
            self.acknowledgment = ack
            self.ack_ready.set()

    def observe(self, status: object, payload: object) -> None:
        if self.state is not AttemptState.UNKNOWN:
            return
        if not self._response_observed:
            self._observe_ack(status, payload)
        rejected = (
            self._strict_rejection
            if self._response_observed
            else explicit_rejection(status, payload)
        )
        if rejected:
            self.state = AttemptState.REJECTED
        elif (
            type(status) is int and 200 <= status < 300 and isinstance(payload, Mapping)
        ):
            self.accepted_response = (
                self._strict_cancel_success
                if self.e1_live_cancel and self._response_observed
                else payload.get("rt_cd") == "0"
            )


_CURRENT: ContextVar[DomesticSendAttempt | None] = ContextVar(
    "kis_domestic_attempt", default=None
)


def current_attempt() -> DomesticSendAttempt | None:
    return _CURRENT.get()


@contextmanager
def domestic_attempt(
    attempt: DomesticSendAttempt | None = None,
) -> Iterator[DomesticSendAttempt]:
    attempt = attempt or DomesticSendAttempt()
    token = _CURRENT.set(attempt)
    try:
        yield attempt
    finally:
        _CURRENT.reset(token)
