"""hk 8701 — Binance Spot Demo order service behind the ``binance_demo_*`` MCP tools.

Spot Demo only (``demo-api.binance.com``). USD-M futures demo, live Binance,
schedulers and any URL argument are out of scope: the host is fixed by the
existing allowlist inside :class:`BinanceSpotDemoExecutionClient`.

Order lifecycle (every write goes through ``BinanceDemoLedgerService``):

* **preview** — read-only. Validates symbol filters (LOT_SIZE floor, PRICE tick,
  MIN_NOTIONAL), balance, and returns an ``approval_hash`` bound to the exact
  symbol/side/type/qty/price. Writes nothing.
* **submit** — ``dry_run`` defaults to true. ``dry_run=False`` needs
  ``confirm=True`` and a valid approval hash. The ledger claim (``planned``) is
  committed BEFORE the POST; the row is then ``previewed`` → ``validated``
  (``/order/test``) → POST. A definite broker rejection closes the row
  ``cancelled``; an ambiguous result (timeout, 5xx, transport error, unreadable
  acknowledgement) leaves the row ``validated`` with ``send_state="sending"`` —
  *uncertain*. It is never re-sent: the same intent is a replay (the
  deterministic client order id already exists) and only ``get_order`` /
  ``reconcile`` can resolve it.
* **fills** are never written from a submit response. ``reconcile`` books
  ``filled`` only from broker evidence: the order query plus ``myTrades`` that
  add up to the executed quantity.
* **cancel** targets only rows this tool wrote to the ledger.

A BUY (or a SELL with no owned filled BUY root to close) is a ledger *root*,
claimed atomically with the global/per-instrument exposure cap. A SELL while an
owned BUY root of the same instrument is ``filled`` is that root's close leg
(``parent_client_order_id``), the same shape the Spot Demo smoke CLI uses.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Final

import httpx

from app.core.binance_demo_ids import e1_client_order_id
from app.core.binance_demo_lifecycle import (
    UNSENT_SEND_STATES,
    E1Operation,
    OperationReceipt,
    OperationState,
    floor_exit_price,
    is_e1,
)
from app.services.brokers.binance.demo.errors import BinanceDemoOrderNotFound
from app.services.brokers.binance.spot_demo.dto import SpotDemoOrderSubmitResult
from app.services.brokers.binance.spot_demo.execution_client import (
    BinanceSpotDemoExecutionClient,
    _spot_fee_usdt,
)
from app.services.brokers.client_order_ids import (
    BrokerClientIdTarget,
    BrokerClientOrderIdConstraintViolation,
    assert_broker_client_order_id,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

VENUE: Final[str] = "binance_spot_demo"
VENUE_HOST: Final[str] = "demo-api.binance.com"
PRODUCT: Final[str] = "spot"
METADATA_SOURCE: Final[str] = "hk8701-binance-demo-mcp"
CLIENT_ORDER_ID_PREFIX: Final[str] = "bdm"

# Locked constants: this surface adds no knob that can raise them.
MCP_GLOBAL_OPEN_ROOT_CAP: Final[int] = 3
MAX_ORDER_NOTIONAL_USDT: Final[Decimal] = Decimal("1000")
APPROVAL_TTL_SECONDS: Final[int] = 300
APPROVAL_TOKEN_VERSION: Final[str] = "bdm1"
# An order query answering "not found" is only treated as proof of absence for
# an unacknowledged send after this long (a late-processed request is rare but
# not impossible), and only when the symbol shows no trades since the send.
ABSENCE_MIN_AGE_SECONDS: Final[int] = 300

ALLOWED_SIDES: Final[frozenset[str]] = frozenset({"BUY", "SELL"})
ALLOWED_ORDER_TYPES: Final[frozenset[str]] = frozenset({"LIMIT", "MARKET"})
ALLOWED_TIME_IN_FORCE: Final[frozenset[str]] = frozenset({"GTC", "IOC", "FOK"})

_OPEN_BROKER_STATUSES: Final[frozenset[str]] = frozenset(
    {"NEW", "PARTIALLY_FILLED", "PENDING_NEW"}
)
_TERMINAL_BROKER_STATUSES: Final[frozenset[str]] = frozenset(
    {"FILLED", "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED"}
)
_RECONCILE_STATES: Final[tuple[str, ...]] = ("validated", "submitted")


class OrderRefused(Exception):
    """A request refused before any broker mutation. ``code`` is a closed token."""

    def __init__(self, code: str, message: str, **detail: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail

    def as_result(self) -> dict[str, Any]:
        return {
            "success": False,
            "source": VENUE,
            "submitted": False,
            "error_code": self.code,
            "message": self.message,
            **self.detail,
        }


#: hk 8793: returns a refusal reason to stop a claimed order just before the POST.
PreSendGuard = Callable[["AsyncSession"], Awaitable[str | None]]
ClaimAuthorization = Callable[["AsyncSession"], Awaitable[str | None]]


@dataclass(frozen=True)
class LedgerScope:
    """One DB session's ledger service plus its transaction controls."""

    ledger: Any
    commit: Callable[[], Any]
    rollback: Callable[[], Any]
    session: AsyncSession | None = None


ClientFactory = Callable[[], Any]
LedgerScopeFactory = Callable[[], AbstractAsyncContextManager[LedgerScope]]
Clock = Callable[[], datetime]


@dataclass(frozen=True)
class SymbolRules:
    symbol: str
    base_asset: str
    quote_asset: str
    step_size: Decimal
    min_qty: Decimal
    max_qty: Decimal
    tick_size: Decimal
    min_price: Decimal
    max_price: Decimal
    min_notional: Decimal
    order_types: frozenset[str]


@dataclass(frozen=True)
class OrderIntent:
    symbol: str
    side: str
    order_type: str
    qty: Decimal
    price: Decimal | None
    time_in_force: str | None
    intent_key: str | None

    def canonical(self) -> dict[str, Any]:
        return {
            "venue": VENUE,
            "symbol": self.symbol,
            "side": self.side,
            "type": self.order_type,
            "quantity": format(self.qty, "f"),
            "price": None if self.price is None else format(self.price, "f"),
            "timeInForce": self.time_in_force,
            "intent_key": self.intent_key,
        }


# --------------------------------------------------------------------------
# Pure helpers
# --------------------------------------------------------------------------
def _canonical_json(canonical: dict[str, Any]) -> str:
    return json.dumps(canonical, sort_keys=True, separators=(",", ":"))


def canonical_sha256(canonical: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(canonical).encode()).hexdigest()


def derive_client_order_id(canonical: dict[str, Any], *, now: datetime) -> str:
    """Deterministic id: the same intent on the same UTC day is the same order.

    A deliberate repeat needs a different ``intent_key`` (part of the canonical
    content) or a different day. 4 + 24 chars, inside the 36-char broker limit.
    """
    day = now.astimezone(UTC).date().isoformat()
    blob = f"{_canonical_json(canonical)}|{day}".encode()
    return f"{CLIENT_ORDER_ID_PREFIX}-{hashlib.sha256(blob).hexdigest()[:24]}"


def encode_approval_token(canonical: dict[str, Any], *, now: datetime) -> str:
    payload = json.dumps(
        {"iat": int(now.timestamp()), "canon": canonical},
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return f"{APPROVAL_TOKEN_VERSION}.{base64.urlsafe_b64encode(payload).decode().rstrip('=')}"


def verify_approval_token(
    token: str, canonical: dict[str, Any], *, now: datetime
) -> None:
    """Raise :class:`OrderRefused` unless ``token`` binds exactly ``canonical``."""
    try:
        version, _, blob = token.partition(".")
        if version != APPROVAL_TOKEN_VERSION or not blob:
            raise ValueError("version")
        obj = json.loads(base64.urlsafe_b64decode(blob + "=" * (-len(blob) % 4)))
        iat = int(obj["iat"])
        previewed = obj["canon"]
        if not isinstance(previewed, dict):
            raise ValueError("canon")
    except Exception:  # noqa: BLE001 - any malformed token is one closed answer
        raise OrderRefused(
            "invalid_approval_hash",
            "approval_hash is not a valid approval token; run binance_demo_preview_order again",
        ) from None
    if int(now.timestamp()) - iat > APPROVAL_TTL_SECONDS:
        raise OrderRefused(
            "approval_expired",
            "approval_hash expired; run binance_demo_preview_order again",
        )
    if previewed != canonical:
        keys = sorted(set(previewed) | set(canonical))
        diff = {
            key: {"previewed": previewed.get(key), "placing": canonical.get(key)}
            for key in keys
            if previewed.get(key) != canonical.get(key)
        }
        raise OrderRefused(
            "approval_hash_mismatch",
            "the order being placed does not match the previewed order",
            diff=diff,
        )


def _decimal(value: Any, *, field: str) -> Decimal:
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise OrderRefused("invalid_number", f"{field} is not a number") from None
    if not parsed.is_finite():
        raise OrderRefused("invalid_number", f"{field} must be finite")
    return parsed


def normalize_intent(
    *,
    symbol: str,
    side: str,
    order_type: str,
    qty: Any,
    price: Any = None,
    time_in_force: str | None = None,
    intent_key: str | None = None,
) -> OrderIntent:
    clean_symbol = (symbol or "").strip().upper()
    if (
        not clean_symbol.isalnum()
        or not clean_symbol.endswith("USDT")
        or len(clean_symbol) <= 4
        or len(clean_symbol) > 20
    ):
        raise OrderRefused(
            "unsupported_symbol",
            "symbol must be an alphanumeric Spot USDT pair such as BTCUSDT",
        )
    clean_side = (side or "").strip().upper()
    if clean_side not in ALLOWED_SIDES:
        raise OrderRefused("invalid_side", "side must be BUY or SELL")
    clean_type = (order_type or "").strip().upper()
    if clean_type not in ALLOWED_ORDER_TYPES:
        raise OrderRefused("invalid_order_type", "type must be LIMIT or MARKET")
    if qty is None:
        raise OrderRefused("qty_required", "qty is required")
    qty_value = _decimal(qty, field="qty")
    if qty_value <= 0:
        raise OrderRefused("invalid_number", "qty must be > 0")
    price_value: Decimal | None = None
    tif: str | None = None
    if clean_type == "LIMIT":
        if price is None:
            raise OrderRefused("price_required", "LIMIT orders require price")
        price_value = _decimal(price, field="price")
        if price_value <= 0:
            raise OrderRefused("invalid_number", "price must be > 0")
        tif = (time_in_force or "GTC").strip().upper()
        if tif not in ALLOWED_TIME_IN_FORCE:
            raise OrderRefused(
                "invalid_time_in_force",
                f"time_in_force must be one of {sorted(ALLOWED_TIME_IN_FORCE)}",
            )
    else:
        if price is not None:
            raise OrderRefused(
                "price_not_allowed", "MARKET orders must not carry price"
            )
        if time_in_force is not None:
            raise OrderRefused(
                "time_in_force_not_allowed",
                "MARKET orders must not carry time_in_force",
            )
    key: str | None = None
    if intent_key is not None:
        key = intent_key.strip()
        if not key or len(key) > 32 or not all(c.isalnum() or c in "_-" for c in key):
            raise OrderRefused(
                "invalid_intent_key", "intent_key must be 1-32 of [A-Za-z0-9_-]"
            )
    return OrderIntent(
        symbol=clean_symbol,
        side=clean_side,
        order_type=clean_type,
        qty=qty_value,
        price=price_value,
        time_in_force=tif,
        intent_key=key,
    )


def parse_symbol_rules(info: dict[str, Any]) -> SymbolRules:
    """Fail closed unless every filter this surface relies on is present."""
    if info.get("status") != "TRADING" or info.get("isSpotTradingAllowed") is False:
        raise OrderRefused("symbol_not_trading", "symbol is not currently tradable")
    filters = {
        str(item.get("filterType")): item
        for item in info.get("filters") or []
        if isinstance(item, dict)
    }
    try:
        lot = filters["LOT_SIZE"]
        price_filter = filters["PRICE_FILTER"]
        notional = filters.get("NOTIONAL") or filters["MIN_NOTIONAL"]
        return SymbolRules(
            symbol=str(info["symbol"]),
            base_asset=str(info["baseAsset"]),
            quote_asset=str(info["quoteAsset"]),
            step_size=Decimal(str(lot["stepSize"])),
            min_qty=Decimal(str(lot["minQty"])),
            max_qty=Decimal(str(lot["maxQty"])),
            tick_size=Decimal(str(price_filter["tickSize"])),
            min_price=Decimal(str(price_filter["minPrice"])),
            max_price=Decimal(str(price_filter["maxPrice"])),
            min_notional=Decimal(str(notional["minNotional"])),
            order_types=frozenset(str(t) for t in info.get("orderTypes") or []),
        )
    except (KeyError, InvalidOperation, TypeError, ValueError):
        raise OrderRefused(
            "symbol_rules_incomplete",
            "exchange filters for the symbol are missing or unreadable",
        ) from None


def _floor_to_step(value: Decimal, *, step: Decimal, base: Decimal) -> Decimal:
    if step <= 0:
        return value
    steps = ((value - base) / step).quantize(Decimal("1"), rounding=ROUND_DOWN)
    return base + steps * step


def validate_against_rules(
    intent: OrderIntent, rules: SymbolRules, *, reference_price: Decimal
) -> Decimal:
    """Return the estimated notional or raise. Never rounds a quantity up."""
    if rules.quote_asset != "USDT":
        raise OrderRefused("unsupported_symbol", "only USDT-quoted pairs are supported")
    if intent.order_type not in rules.order_types:
        raise OrderRefused(
            "order_type_not_allowed",
            f"{intent.order_type} is not allowed for {rules.symbol}",
            allowed=sorted(rules.order_types),
        )
    if intent.qty < rules.min_qty:
        raise OrderRefused(
            "qty_below_min",
            "qty is below LOT_SIZE.minQty",
            min_qty=format(rules.min_qty, "f"),
        )
    if rules.max_qty > 0 and intent.qty > rules.max_qty:
        raise OrderRefused(
            "qty_above_max",
            "qty is above LOT_SIZE.maxQty",
            max_qty=format(rules.max_qty, "f"),
        )
    if rules.step_size > 0 and (intent.qty - rules.min_qty) % rules.step_size != 0:
        floored = _floor_to_step(intent.qty, step=rules.step_size, base=rules.min_qty)
        raise OrderRefused(
            "qty_not_step_aligned",
            "qty does not fit LOT_SIZE.stepSize (it is never rounded up)",
            step_size=format(rules.step_size, "f"),
            suggested_qty=format(floored, "f"),
        )
    if intent.price is not None:
        if (
            rules.tick_size > 0
            and (intent.price - rules.min_price) % rules.tick_size != 0
        ):
            floored_price = _floor_to_step(
                intent.price, step=rules.tick_size, base=rules.min_price
            )
            raise OrderRefused(
                "price_not_tick_aligned",
                "price does not fit PRICE_FILTER.tickSize",
                tick_size=format(rules.tick_size, "f"),
                suggested_price=format(floored_price, "f"),
            )
        if intent.price < rules.min_price or (
            rules.max_price > 0 and intent.price > rules.max_price
        ):
            raise OrderRefused(
                "price_out_of_range",
                "price is outside PRICE_FILTER bounds",
            )
    notional = intent.qty * reference_price
    if notional < rules.min_notional:
        raise OrderRefused(
            "below_min_notional",
            "estimated notional is below MIN_NOTIONAL",
            min_notional=format(rules.min_notional, "f"),
            estimated_notional=format(notional, "f"),
        )
    if notional > MAX_ORDER_NOTIONAL_USDT:
        raise OrderRefused(
            "above_notional_cap",
            "estimated notional is above the locked per-order cap",
            cap_usdt=format(MAX_ORDER_NOTIONAL_USDT, "f"),
            estimated_notional=format(notional, "f"),
        )
    return notional


def classify_http_failure(exc: httpx.HTTPStatusError) -> tuple[bool, int | None, str]:
    """``(definite_rejection, broker_code, message)`` for a non-2xx answer.

    Only a 4xx (not 408) whose body carries a negative Binance error code is
    proof the order was not placed. Everything else (5xx, unparseable body,
    408) leaves the outcome unknown.
    """
    status = exc.response.status_code
    code: int | None = None
    message = ""
    try:
        body = exc.response.json()
        if isinstance(body, dict):
            raw_code = body.get("code")
            code = raw_code if isinstance(raw_code, int) else None
            message = str(body.get("msg", ""))[:200]
    except (ValueError, TypeError):
        pass
    definite = 400 <= status < 500 and status != 408 and code is not None and code < 0
    return definite, code, message


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _row_summary(row: Any) -> dict[str, Any]:
    meta = getattr(row, "extra_metadata", None) or {}
    return {
        "client_order_id": row.client_order_id,
        "lifecycle_state": row.lifecycle_state,
        "side": row.side,
        "order_type": row.order_type,
        "qty": None if row.qty is None else format(row.qty, "f"),
        "price": None if row.price is None else format(row.price, "f"),
        "broker_order_id": row.broker_order_id,
        "parent_client_order_id": row.parent_client_order_id,
        "send_state": meta.get("send_state"),
        "owned_by_mcp_tool": meta.get("source") == METADATA_SOURCE,
        "anomaly_reason": getattr(row, "anomaly_reason", None),
    }


def _redact_broker_order(order: dict[str, Any]) -> dict[str, Any]:
    keep = (
        "symbol",
        "orderId",
        "clientOrderId",
        "side",
        "type",
        "timeInForce",
        "price",
        "origQty",
        "executedQty",
        "cummulativeQuoteQty",
        "status",
        "time",
        "updateTime",
    )
    return {key: order[key] for key in keep if key in order}


# --------------------------------------------------------------------------
# Service
# --------------------------------------------------------------------------
class SpotDemoOrderService:
    """Spot Demo order operations; all collaborators injected for fake-transport tests."""

    def __init__(
        self,
        *,
        client_factory: ClientFactory,
        ledger_scope_factory: LedgerScopeFactory,
        clock: Clock | None = None,
    ) -> None:
        self._client_factory = client_factory
        self._ledger_scope_factory = ledger_scope_factory
        self._clock = clock or (lambda: datetime.now(UTC))

    # -- client ----------------------------------------------------------
    def _open_client(self) -> Any:
        from app.services.brokers.binance.errors import BinanceAdapterError

        try:
            return self._client_factory()
        except BinanceAdapterError as exc:
            raise OrderRefused(
                "demo_unavailable",
                "Binance Spot Demo is disabled or its credentials are unavailable",
                error_class=type(exc).__name__,
            ) from None

    async def _rules(self, client: Any, symbol: str) -> SymbolRules:
        try:
            info = await client.get_symbol_info(symbol=symbol)
        except ValueError:
            raise OrderRefused(
                "symbol_unavailable", "symbol is not listed on Binance Spot Demo"
            ) from None
        except Exception as exc:  # noqa: BLE001
            raise OrderRefused(
                "broker_read_failed",
                "could not read exchange filters",
                error_class=type(exc).__name__,
            ) from None
        return parse_symbol_rules(info)

    async def _reference_price(self, client: Any, intent: OrderIntent) -> Decimal:
        if intent.price is not None:
            return intent.price
        try:
            ref = await client.get_ticker_price(symbol=intent.symbol)
        except Exception as exc:  # noqa: BLE001
            raise OrderRefused(
                "broker_read_failed",
                "could not read a reference price for the MARKET order",
                error_class=type(exc).__name__,
            ) from None
        if ref <= 0:
            raise OrderRefused("broker_read_failed", "reference price is not positive")
        return ref

    async def _balance_check(
        self, client: Any, intent: OrderIntent, rules: SymbolRules, *, notional: Decimal
    ) -> dict[str, Any]:
        asset = rules.quote_asset if intent.side == "BUY" else rules.base_asset
        required = notional if intent.side == "BUY" else intent.qty
        try:
            balance = await client.get_asset_balance(asset=asset)
        except Exception as exc:  # noqa: BLE001
            return {
                "state": "unknown",
                "asset": asset,
                "required": format(required, "f"),
                "error_class": type(exc).__name__,
            }
        return {
            "state": "sufficient" if balance.free >= required else "insufficient",
            "asset": asset,
            "free": format(balance.free, "f"),
            "required": format(required, "f"),
        }

    async def _validated_context(
        self, client: Any, intent: OrderIntent
    ) -> tuple[SymbolRules, Decimal, Decimal, dict[str, Any]]:
        rules = await self._rules(client, intent.symbol)
        reference = await self._reference_price(client, intent)
        notional = validate_against_rules(intent, rules, reference_price=reference)
        balance = await self._balance_check(client, intent, rules, notional=notional)
        return rules, reference, notional, balance

    @staticmethod
    def _owned_symbol(pair: tuple[Any, Any] | None) -> tuple[Any, str]:
        if pair is None:
            raise OrderRefused(
                "not_in_ledger", "no ledger row for that client_order_id"
            )
        row, instrument = pair
        meta = row.extra_metadata or {}
        if (
            row.product != PRODUCT
            or row.venue_host != VENUE_HOST
            or meta.get("source") != METADATA_SOURCE
            or instrument is None
        ):
            raise OrderRefused(
                "not_owned_by_mcp_tool",
                "that ledger row was not written by the binance_demo_* tools",
            )
        return row, str(instrument.venue_symbol)

    @staticmethod
    async def _owned_pair(ledger: Any, client_order_id: str) -> tuple[Any, str]:
        _validate_client_order_id(client_order_id)
        row = await ledger.get_by_client_order_id(client_order_id)
        if row is None:
            raise OrderRefused(
                "not_in_ledger", "no ledger row for that client_order_id"
            )
        pairs = await ledger.rows_with_instruments_by_ids([int(row.id)])
        return SpotDemoOrderService._owned_symbol(pairs.get(int(row.id)))

    # -- preview ---------------------------------------------------------
    async def preview(self, **order: Any) -> dict[str, Any]:
        try:
            intent = normalize_intent(**order)
            client = self._open_client()
            try:
                rules, reference, notional, balance = await self._validated_context(
                    client, intent
                )
            finally:
                await client.aclose()
        except OrderRefused as exc:
            return exc.as_result() | {"preview": True}
        return self._preview_payload(intent, rules, reference, notional, balance)

    def _preview_payload(
        self,
        intent: OrderIntent,
        rules: SymbolRules,
        reference: Decimal,
        notional: Decimal,
        balance: dict[str, Any],
    ) -> dict[str, Any]:
        now = self._clock()
        canonical = intent.canonical()
        return {
            "success": True,
            "source": VENUE,
            "venue_host": VENUE_HOST,
            "preview": True,
            "submitted": False,
            "order": canonical,
            "client_order_id": derive_client_order_id(canonical, now=now),
            "estimated": {
                "reference_price": format(reference, "f"),
                "reference_basis": "limit_price"
                if intent.price is not None
                else "ticker_price",
                "notional_usdt": format(notional, "f"),
            },
            "rules": {
                "step_size": format(rules.step_size, "f"),
                "min_qty": format(rules.min_qty, "f"),
                "tick_size": format(rules.tick_size, "f"),
                "min_notional": format(rules.min_notional, "f"),
                "max_order_notional_usdt": format(MAX_ORDER_NOTIONAL_USDT, "f"),
            },
            "balance_check": balance,
            "approval_hash": encode_approval_token(canonical, now=now),
            "approval_expires_at": _iso(now + timedelta(seconds=APPROVAL_TTL_SECONDS)),
            "ledger_effect": "none: preview writes nothing and sends nothing",
        }

    # -- submit ----------------------------------------------------------
    async def submit(
        self,
        *,
        approval_hash: str | None = None,
        dry_run: bool = True,
        confirm: bool = False,
        **order: Any,
    ) -> dict[str, Any]:
        """Preview or send a manual Spot Demo order."""
        return await self._submit(
            approval_hash=approval_hash, dry_run=dry_run, confirm=confirm, **order
        )

    async def submit_e1(
        self,
        operation: E1Operation,
        *,
        approval_hash: str,
        confirm: bool,
        authorize: ClaimAuthorization,
        pre_send_guard: PreSendGuard,
        **order: Any,
    ) -> OperationReceipt:
        """Admit an E1 root or exit through the durable Spot Demo lifecycle."""
        if (
            order.get("side") != ("BUY" if operation.root_id is None else "SELL")
            or order.get("time_in_force") != "IOC"
            or order.get("order_type") != "LIMIT"
        ):
            return OperationReceipt(
                OperationState.NOT_SENT, {}, reason="lower_guard_refused"
            )
        reply = await self._submit(
            approval_hash=approval_hash,
            dry_run=False,
            confirm=confirm,
            operation=operation,
            authorize=authorize,
            pre_send_guard=pre_send_guard,
            **order,
        )
        return self._operation_receipt(reply)

    @staticmethod
    def _operation_receipt(reply: dict[str, Any]) -> OperationReceipt:
        order_id = reply.get("broker_order_id")
        if (
            reply.get("submitted") is True
            and isinstance(order_id, str)
            and order_id.isascii()
            and order_id.isdecimal()
        ):
            return OperationReceipt(
                OperationState.ACCEPTED, reply, broker_order_id=order_id
            )
        code = reply.get("error_code")
        if reply.get("status") in ("rejected", "rejected_pre_send"):
            return OperationReceipt(
                OperationState.NOT_SENT, reply, reason=reply.get("reason")
            )
        if (
            isinstance(code, str)
            and code
            in {
                "approval_expired",
                "approval_hash_mismatch",
                "approval_hash_required",
                "invalid_approval_hash",
                "invalid_client_order_id",
                "invalid_intent_key",
                "invalid_number",
                "invalid_order_type",
                "invalid_side",
                "invalid_time_in_force",
                "unsupported_symbol",
                "symbol_not_trading",
                "symbol_unavailable",
                "symbol_rules_incomplete",
                "order_type_not_allowed",
                "broker_read_failed",
                "qty_required",
                "qty_below_min",
                "qty_above_max",
                "qty_not_step_aligned",
                "price_required",
                "price_out_of_range",
                "price_outside_bound",
                "price_not_tick_aligned",
                "below_min_notional",
                "above_notional_cap",
                "account_mismatch",
                "balance_not_sufficient",
                "balance_unverified",
                "demo_unavailable",
                "exposure_slot_taken",
                "quantity_cap_exceeded",
                "root_unproven",
                "base_commission_unproven",
                "claim_ownership_lost",
                "binance_demo_symbol_has_manual_root",
                "authorization_expired",
                "strategy_not_live",
                "strategy_unavailable",
                "plan_version_stale",
                "binance_demo_root_unbound",
            }
            or reply.get("blocked_reason") == "confirmation_required"
        ):
            return OperationReceipt(OperationState.NOT_SENT, reply, reason=code)
        return OperationReceipt(OperationState.UNRESOLVED, reply)

    async def _submit(
        self,
        *,
        approval_hash: str | None,
        dry_run: bool,
        confirm: bool,
        operation: E1Operation | None = None,
        authorize: ClaimAuthorization | None = None,
        pre_send_guard: PreSendGuard | None = None,
        **order: Any,
    ) -> dict[str, Any]:
        try:
            intent = normalize_intent(**order)
            if dry_run:
                client = self._open_client()
                try:
                    rules, reference, notional, balance = await self._validated_context(
                        client, intent
                    )
                finally:
                    await client.aclose()
                payload = self._preview_payload(
                    intent, rules, reference, notional, balance
                )
                payload["dry_run"] = True
                payload["preview"] = False
                payload["blocked_reason"] = "dry_run"
                return payload
            if confirm is not True:
                return {
                    "success": False,
                    "source": VENUE,
                    "submitted": False,
                    "dry_run": False,
                    "blocked_reason": "confirmation_required",
                    "order": intent.canonical(),
                }
            if not approval_hash:
                raise OrderRefused(
                    "approval_hash_required",
                    "dry_run=False requires the approval_hash from binance_demo_preview_order",
                )
            now = self._clock()
            canonical = intent.canonical()
            verify_approval_token(approval_hash, canonical, now=now)
            client_order_id = (
                derive_client_order_id(canonical, now=now)
                if operation is None
                else operation.client_order_id
            )
            try:
                assert_broker_client_order_id(
                    target=BrokerClientIdTarget.BINANCE_SPOT_DEMO,
                    client_order_id=client_order_id,
                )
            except BrokerClientOrderIdConstraintViolation:
                raise OrderRefused(
                    "invalid_client_order_id", "derived client order id is invalid"
                ) from None
            client = self._open_client()
            try:
                if operation is not None and (
                    getattr(client, "credential_fingerprint", None)
                    != operation.fingerprint
                ):
                    raise OrderRefused("account_mismatch", "demo account changed")
                return await self._submit_confirmed(
                    client,
                    intent,
                    canonical,
                    client_order_id,
                    now,
                    operation=operation,
                    authorize=authorize,
                    pre_send_guard=pre_send_guard,
                )
            finally:
                await client.aclose()
        except OrderRefused as exc:
            return exc.as_result()

    async def _submit_confirmed(
        self,
        client: Any,
        intent: OrderIntent,
        canonical: dict[str, Any],
        client_order_id: str,
        now: datetime,
        *,
        operation: E1Operation | None = None,
        authorize: ClaimAuthorization | None = None,
        pre_send_guard: PreSendGuard | None = None,
    ) -> dict[str, Any]:
        rules, _reference, notional, balance = await self._validated_context(
            client, intent
        )
        if balance["state"] != "sufficient":
            raise OrderRefused(
                "balance_not_sufficient"
                if balance["state"] == "insufficient"
                else "balance_unverified",
                "free balance does not cover the order"
                if balance["state"] == "insufficient"
                else "could not verify the free balance; refusing to send",
                balance_check=balance,
            )
        digest = canonical_sha256(canonical)
        async with self._ledger_scope_factory() as scope:
            ledger = scope.ledger
            existing = await ledger.get_by_client_order_id(client_order_id)
            if existing is not None:
                if operation is None:
                    return self._replay_result(existing)
                if not self._same_e1_claim(existing, operation, digest):
                    return self._uncertain_result(
                        client_order_id, "OperationIdentityUnproven"
                    )
                state = (existing.extra_metadata or {}).get("send_state")
                if existing.broker_order_id:
                    return {
                        "submitted": True,
                        "replayed": True,
                        "status": existing.lifecycle_state,
                        "broker_order_id": existing.broker_order_id,
                        "client_order_id": client_order_id,
                    }
                if (
                    existing.lifecycle_state == "cancelled"
                    and state in UNSENT_SEND_STATES
                ):
                    return {
                        "status": "rejected_pre_send",
                        "replayed": True,
                        "client_order_id": client_order_id,
                    }
                return self._replay_result(existing)
            if operation is not None:
                if authorize is None or scope.session is None:
                    raise RuntimeError(
                        "E1 admission requires a transaction and authorization"
                    )
                if reason := await authorize(scope.session):
                    raise OrderRefused(reason, "E1 authorization refused")
            instrument_id = await ledger.resolve_or_create_instrument(
                venue="binance",
                product=PRODUCT,
                venue_symbol=intent.symbol,
                base_asset=rules.base_asset,
                quote_asset=rules.quote_asset,
            )
            fingerprint = getattr(client, "credential_fingerprint", None)
            if operation is not None and rules.base_asset == "BNB":
                raise OrderRefused(
                    "base_commission_unproven", "BNB fee debit could consume the base"
                )
            parent = None
            if operation is not None and operation.root_id is not None:
                parent = await ledger.get_by_client_order_id(
                    operation.root_id, for_update=True
                )
                position = await ledger.e1_position(
                    symbol=intent.symbol,
                    account_ref=f"binance_spot_demo:{operation.fingerprint}",
                    root_id=operation.root_id,
                    exclude_key=operation.child_key,
                )
                if (
                    parent is None
                    or parent.instrument_id != instrument_id
                    or position is None
                    or position.unresolved
                    or position.available < intent.qty
                ):
                    raise OrderRefused(
                        "quantity_cap_exceeded", "the bound root cannot cover the exit"
                    )
                if position.exit_price_ceiling is not None:
                    ceiling = floor_exit_price(
                        position.exit_price_ceiling,
                        min_price=rules.min_price,
                        tick_size=rules.tick_size,
                    )
                    if (
                        ceiling is None
                        or intent.price is None
                        or intent.price > ceiling
                    ):
                        raise OrderRefused(
                            "price_outside_bound",
                            "the bound root exit price ceiling is lower",
                        )
            elif intent.side == "SELL":
                root = await ledger.open_spot_mcp_root(instrument_id)
                if root is not None and is_e1(root.extra_metadata or {}):
                    raise OrderRefused("e1_root_not_manual", "E1 root owns this symbol")
                if (
                    root is not None
                    and root.side == "BUY"
                    and root.lifecycle_state == "filled"
                ):
                    parent = root
            metadata: dict[str, Any] = {
                "source": METADATA_SOURCE,
                "role": "close" if parent is not None else "open",
                "symbol": intent.symbol,
                "canonical_sha256": digest,
                "send_state": "claimed",
            }
            if isinstance(fingerprint, str) and fingerprint:
                metadata["credential_fingerprint"] = fingerprint
            if operation is not None:
                metadata.update(
                    operation_owner="e1",
                    execution_intent_id=str(operation.intent_id),
                    execution_child_id=operation.child_id,
                    execution_child_key=operation.child_key,
                )
            claim_error = await self._claim(
                scope,
                intent=intent,
                instrument_id=instrument_id,
                client_order_id=client_order_id,
                notional=notional,
                parent=parent,
                metadata=metadata,
                digest=digest,
                now=now,
            )
            if claim_error is not None:
                return claim_error
            return await self._send_claimed(
                scope,
                client,
                intent,
                client_order_id,
                operation=operation,
                pre_send_guard=pre_send_guard,
                rules=rules,
                notional=notional,
            )

    @staticmethod
    def _same_e1_claim(row: Any, operation: E1Operation, digest: str) -> bool:
        meta = row.extra_metadata or {}
        return (
            meta.get("operation_owner") == "e1"
            and meta.get("execution_intent_id") == str(operation.intent_id)
            and meta.get("execution_child_id") == operation.child_id
            and meta.get("execution_child_key") == operation.child_key
            and meta.get("credential_fingerprint") == operation.fingerprint
            and meta.get("canonical_sha256") == digest
            and row.parent_client_order_id == operation.root_id
        )

    @staticmethod
    def _replay_result(row: Any) -> dict[str, Any]:
        state = row.lifecycle_state
        uncertain = (
            state == "validated"
            and (row.extra_metadata or {}).get("send_state") == "sending"
        )
        return {
            "success": False,
            "source": VENUE,
            "submitted": False,
            "replayed": True,
            "error_code": "intent_already_claimed",
            "message": (
                "this exact intent already has a ledger row; nothing was sent. "
                + (
                    "The earlier send is UNCERTAIN: resolve it with "
                    "binance_demo_get_order / binance_demo_reconcile_orders."
                    if uncertain
                    else "Use binance_demo_get_order for its status, or a new intent_key for a deliberate repeat."
                )
            ),
            "uncertain": uncertain,
            "ledger": _row_summary(row),
        }

    async def _claim(
        self,
        scope: LedgerScope,
        *,
        intent: OrderIntent,
        instrument_id: int,
        client_order_id: str,
        notional: Decimal,
        parent: Any | None,
        metadata: dict[str, Any],
        digest: str,
        now: datetime,
    ) -> dict[str, Any] | None:
        """Commit the ``planned`` row. ``None`` means the claim is durable."""
        ledger = scope.ledger
        if parent is None:
            reservation = await ledger.reserve_root_planned(
                instrument_id=instrument_id,
                product=PRODUCT,
                venue_host=VENUE_HOST,
                client_order_id=client_order_id,
                side=intent.side,
                order_type=intent.order_type,
                qty=intent.qty,
                price=intent.price,
                notional_usdt=notional,
                extra_metadata=metadata,
                idempotency_metadata={
                    "kind": METADATA_SOURCE,
                    "canonical_sha256": digest,
                },
                global_open_root_cap=MCP_GLOBAL_OPEN_ROOT_CAP,
                now=now,
            )
            if reservation.status == "reserved":
                return None
            if reservation.status in {"replayed", "idempotency_in_progress"}:
                if reservation.row is not None:
                    return self._replay_result(reservation.row)
            raise OrderRefused(
                "exposure_slot_taken"
                if reservation.status == "exposure_slot_taken"
                else f"reservation_{reservation.status}",
                "the ledger did not grant an exposure slot for this order",
                reason=reservation.reason,
                global_open_root_cap=MCP_GLOBAL_OPEN_ROOT_CAP,
            )
        try:
            await ledger.record_planned(
                instrument_id=instrument_id,
                product=PRODUCT,
                venue_host=VENUE_HOST,
                client_order_id=client_order_id,
                side=intent.side,
                order_type=intent.order_type,
                qty=intent.qty,
                price=intent.price,
                notional_usdt=notional,
                parent_client_order_id=parent.client_order_id,
                extra_metadata=metadata,
                now=now,
            )
            await scope.commit()
        except OrderRefused:
            raise
        except Exception as exc:  # noqa: BLE001 - e.g. a concurrent identical claim
            await scope.rollback()
            raise OrderRefused(
                "claim_failed",
                "the ledger claim could not be committed; nothing was sent",
                error_class=type(exc).__name__,
            ) from None
        return None

    async def _pre_send_interruption(
        self, scope: LedgerScope, operation: E1Operation | None, intent: OrderIntent
    ) -> dict[str, Any] | None:
        if operation is None:
            return None
        cid = operation.client_order_id
        row = await scope.ledger.get_by_client_order_id(cid, for_update=True)
        if row is None or not self._same_e1_claim(
            row, operation, canonical_sha256(intent.canonical())
        ):
            return self._uncertain_result(cid, "SendingClaimChanged")
        send_state = (row.extra_metadata or {}).get("send_state")
        if row.lifecycle_state == "cancelled" and send_state in UNSENT_SEND_STATES:
            return {"status": "rejected_pre_send", "client_order_id": cid}
        return None

    async def _send_claimed(
        self,
        scope: LedgerScope,
        client: Any,
        intent: OrderIntent,
        client_order_id: str,
        *,
        operation: E1Operation | None = None,
        pre_send_guard: PreSendGuard | None = None,
        rules: SymbolRules | None = None,
        notional: Decimal,
    ) -> dict[str, Any]:
        ledger = scope.ledger
        row = None
        if interrupted := await self._pre_send_interruption(scope, operation, intent):
            return interrupted
        await ledger.record_previewed(
            client_order_id=client_order_id, now=self._clock()
        )
        await scope.commit()
        try:
            await client.order_test(
                symbol=intent.symbol,
                side=intent.side,
                order_type=intent.order_type,
                qty=intent.qty,
                price=intent.price,
                time_in_force=intent.time_in_force,
            )
        except Exception as exc:  # noqa: BLE001 - /order/test never places an order
            if interrupted := await self._pre_send_interruption(
                scope, operation, intent
            ):
                return interrupted
            await ledger.record_cancelled(
                client_order_id=client_order_id,
                now=self._clock(),
                extra_metadata_merge={
                    "send_state": "rejected_pre_send",
                    "reject_stage": "order_test",
                    "reject_error_class": type(exc).__name__,
                },
            )
            await scope.commit()
            return {
                "success": False,
                "source": VENUE,
                "submitted": False,
                "status": "rejected_pre_send",
                "error_code": "order_test_failed",
                "error_class": type(exc).__name__,
                "client_order_id": client_order_id,
                "message": "Binance /order/test refused the order; nothing was placed. "
                "Use a new intent_key to retry.",
            }
        if interrupted := await self._pre_send_interruption(scope, operation, intent):
            return interrupted
        started = self._clock()
        await ledger.record_validated(
            client_order_id=client_order_id,
            now=started,
            extra_metadata_merge={
                "send_state": "sending",
                "send_started_at": _iso(started),
            },
        )
        # The row is durably "sending" before the POST leaves the process.
        await scope.commit()
        if operation is not None:
            # Absence recovery locks this exact row before asking the broker.
            row = await ledger.get_by_client_order_id(client_order_id, for_update=True)
            if row is None or not self._same_e1_claim(
                row, operation, canonical_sha256(intent.canonical())
            ):
                return self._uncertain_result(client_order_id, "SendingClaimChanged")
            send_state = (row.extra_metadata or {}).get("send_state")
            if row.lifecycle_state == "cancelled" and send_state in UNSENT_SEND_STATES:
                return {
                    "status": "rejected_pre_send",
                    "client_order_id": client_order_id,
                }
            if row.lifecycle_state != "validated" or send_state != "sending":
                return self._uncertain_result(client_order_id, "SendingClaimChanged")
        if pre_send_guard is not None and scope.session is not None:
            try:
                balance = (
                    await self._balance_check(client, intent, rules, notional=notional)
                    if rules is not None
                    else {}
                )
                if balance.get("state") == "sufficient":
                    refusal = await pre_send_guard(scope.session)
                else:
                    refusal = (
                        "balance_not_sufficient"
                        if balance.get("state") == "insufficient"
                        else "balance_unverified"
                    )
            except Exception as exc:  # noqa: BLE001 - an unreadable guard never sends
                refusal = f"guard_unreadable:{type(exc).__name__}"
            if refusal is not None:
                await ledger.record_cancelled(
                    client_order_id=client_order_id,
                    now=self._clock(),
                    extra_metadata_merge={
                        "send_state": "rejected_pre_send",
                        "reject_stage": "pre_send_guard",
                        "reject_reason": refusal,
                    },
                )
                await scope.commit()
                return {
                    "success": False,
                    "source": VENUE,
                    "submitted": False,
                    "status": "rejected_pre_send",
                    "error_code": "pre_send_guard_refused",
                    "reason": refusal,
                    "client_order_id": client_order_id,
                    "message": "the caller's pre-send guard refused; nothing was placed.",
                }
        try:
            result = await client.submit_order(
                symbol=intent.symbol,
                side=intent.side,
                order_type=intent.order_type,
                qty=intent.qty,
                client_order_id=client_order_id,
                price=intent.price,
                time_in_force=intent.time_in_force,
                confirm=True,
            )
        except httpx.HTTPStatusError as exc:
            definite, code, message = classify_http_failure(exc)
            if definite:
                await ledger.record_cancelled(
                    client_order_id=client_order_id,
                    now=self._clock(),
                    extra_metadata_merge={
                        "send_state": "rejected",
                        "reject_stage": "submit",
                        "broker_code": code,
                        "broker_msg": message,
                    },
                )
                await scope.commit()
                return {
                    "success": False,
                    "source": VENUE,
                    "submitted": False,
                    "status": "rejected",
                    "broker_code": code,
                    "broker_message": message,
                    "client_order_id": client_order_id,
                }
            return self._uncertain_result(client_order_id, type(exc).__name__)
        except Exception as exc:  # noqa: BLE001 - timeout/transport/parse = unknown
            return self._uncertain_result(client_order_id, type(exc).__name__)
        assert isinstance(result, SpotDemoOrderSubmitResult)
        if row is not None and (
            not _matches_order(
                row, result.raw_response_redacted, intent.symbol, result.broker_order_id
            )
        ):
            return self._uncertain_result(client_order_id, "SubmitIdentityUnproven")
        if not result.broker_order_id:
            return self._uncertain_result(client_order_id, "MissingBrokerOrderId")
        try:
            await ledger.record_submitted(
                client_order_id=client_order_id,
                broker_order_id=result.broker_order_id,
                now=self._clock(),
                extra_metadata_merge={
                    "send_state": "sent",
                    "submit_status": result.status,
                },
            )
            await scope.commit()
        except Exception as exc:  # noqa: BLE001
            await scope.rollback()
            return {
                "success": False,
                "source": VENUE,
                "submitted": True,
                "status": "submitted_unrecorded",
                "client_order_id": client_order_id,
                "broker_order_id": result.broker_order_id,
                "broker_status": result.status,
                "error_class": type(exc).__name__,
                "message": "the broker accepted the order but the ledger update failed; "
                "run binance_demo_reconcile_orders to record it. Do not resend.",
            }
        return {
            "success": True,
            "source": VENUE,
            "submitted": True,
            "status": "submitted",
            "client_order_id": client_order_id,
            "broker_order_id": result.broker_order_id,
            "broker_status": result.status,
            "ledger_state": "submitted",
            "fill_booking": "not booked at submit; run binance_demo_reconcile_orders "
            "to book fills from broker evidence",
        }

    @staticmethod
    def _uncertain_result(client_order_id: str, error_class: str) -> dict[str, Any]:
        return {
            "success": False,
            "source": VENUE,
            "submitted": False,
            "status": "uncertain",
            "uncertain": True,
            "client_order_id": client_order_id,
            "error_class": error_class,
            "ledger_state": "validated",
            "message": "the send outcome is unknown. NOT resent. Resolve it with "
            "binance_demo_get_order or binance_demo_reconcile_orders.",
        }

    # -- cancel ----------------------------------------------------------
    async def cancel(
        self, *, client_order_id: str, confirm: bool = False
    ) -> dict[str, Any]:
        try:
            async with self._ledger_scope_factory() as scope:
                row, symbol = await self._owned_pair(scope.ledger, client_order_id)
                if row.lifecycle_state not in _RECONCILE_STATES:
                    raise OrderRefused(
                        "not_cancellable",
                        f"ledger state {row.lifecycle_state!r} is not cancellable",
                        ledger=_row_summary(row),
                    )
                if confirm is not True:
                    return {
                        "success": True,
                        "source": VENUE,
                        "cancelled": False,
                        "blocked_reason": "confirmation_required",
                        "target": {
                            "client_order_id": client_order_id,
                            "symbol": symbol,
                        },
                        "ledger": _row_summary(row),
                    }
                client = self._open_client()
                try:
                    return await self._cancel_confirmed(
                        scope, client, row, symbol, client_order_id
                    )
                finally:
                    await client.aclose()
        except OrderRefused as exc:
            return exc.as_result() | {"cancelled": False}

    async def _cancel_confirmed(
        self,
        scope: LedgerScope,
        client: Any,
        row: Any,
        symbol: str,
        client_order_id: str,
    ) -> dict[str, Any]:
        metadata = row.extra_metadata or {}
        e1_order = is_e1(metadata)
        if e1_order:
            if metadata.get("credential_fingerprint") != getattr(
                client, "credential_fingerprint", None
            ):
                raise OrderRefused("account_mismatch", "demo account changed")
            row = await scope.ledger.get_by_client_order_id(
                client_order_id, for_update=True
            )
            if row is None or row.lifecycle_state not in _RECONCILE_STATES:
                raise OrderRefused("not_cancellable", "the order is already settled")
            if (row.extra_metadata or {}).get("partial_cancel_receipt") is not None:
                return await self._resume_partial_cancel(scope, client, row, symbol)
        try:
            result = await client.cancel_order(
                symbol=symbol, client_order_id=client_order_id, confirm=True
            )
        except httpx.HTTPStatusError as exc:
            _definite, code, message = classify_http_failure(exc)
            return {
                "success": False,
                "source": VENUE,
                "cancelled": False,
                "error_code": "cancel_rejected_by_broker",
                "broker_code": code,
                "broker_message": message,
                "client_order_id": client_order_id,
                "message": "the order may already be filled or gone; check "
                "binance_demo_get_order / binance_demo_reconcile_orders",
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "success": False,
                "source": VENUE,
                "cancelled": False,
                "status": "cancel_uncertain",
                "error_class": type(exc).__name__,
                "client_order_id": client_order_id,
                "message": "the cancel outcome is unknown; resolve with "
                "binance_demo_reconcile_orders",
            }
        raw = result.raw_response_redacted
        executed = _safe_decimal(raw.get("executedQty"))
        if e1_order:
            if (
                not _matches_order(
                    row, raw, symbol, result.broker_order_id, cancel=True
                )
                or raw.get("status") != "CANCELED"
                or executed is None
                or executed < 0
            ):
                return self._uncertain_result(
                    client_order_id, "CancelIdentityUnproven"
                ) | {"cancelled": False}
            if executed > 0:
                original = _safe_decimal(raw.get("origQty"))
                quote = _safe_decimal(raw.get("cummulativeQuoteQty"))
                if (
                    original != row.qty
                    or executed > row.qty
                    or quote is None
                    or quote <= 0
                ):
                    return self._uncertain_result(
                        client_order_id, "CancelQuantityUnproven"
                    ) | {"cancelled": False}
                receipt = {
                    "origClientOrderId": client_order_id,
                    "symbol": symbol,
                    "side": row.side,
                    "status": "CANCELED",
                    "orderId": result.broker_order_id,
                    "origQty": format(original, "f"),
                    "executedQty": format(executed, "f"),
                    "cummulativeQuoteQty": format(quote, "f"),
                }
                try:
                    await scope.ledger.record_e1_partial_cancel(
                        client_order_id,
                        broker_order_id=result.broker_order_id,
                        receipt=receipt,
                        now=self._clock(),
                    )
                    await scope.commit()
                except Exception as exc:  # noqa: BLE001 - the broker already confirmed DELETE
                    await scope.rollback()
                    return {
                        "success": False,
                        "source": VENUE,
                        "cancelled": True,
                        "status": "cancel_confirmed_unrecorded",
                        "client_order_id": client_order_id,
                        "broker_order_id": result.broker_order_id,
                        "error_class": type(exc).__name__,
                    }
                return await self._resume_partial_cancel(scope, client, row, symbol)
        if result.status == "CANCELED" and executed == 0:
            if e1_order:
                await self._apply_cancelled(
                    scope,
                    row,
                    result.status,
                    result.broker_order_id,
                    {},
                    self._clock(),
                    apply=True,
                    client=client,
                    symbol=symbol,
                )
            else:
                await scope.ledger.record_cancelled(
                    client_order_id=client_order_id,
                    now=self._clock(),
                    extra_metadata_merge={
                        "send_state": "cancelled",
                        "cancel_evidence": {
                            "broker_status": result.status,
                            "executed_qty": "0",
                            "broker_order_id": result.broker_order_id,
                        },
                    },
                )
                await scope.commit()
            return {
                "success": True,
                "source": VENUE,
                "cancelled": True,
                "status": "cancelled",
                "client_order_id": client_order_id,
                "ledger_state": "cancelled",
            }
        return {
            "success": True,
            "source": VENUE,
            "cancelled": result.status == "CANCELED",
            "status": "cancel_requested_ledger_unchanged",
            "broker_status": result.status,
            "executed_qty": None if executed is None else format(executed, "f"),
            "client_order_id": client_order_id,
            "ledger_state": row.lifecycle_state,
            "message": "the broker reports executed quantity; run "
            "binance_demo_reconcile_orders to book the fill evidence",
        }

    async def _resume_partial_cancel(
        self, scope: LedgerScope, client: Any, row: Any, symbol: str
    ) -> dict[str, Any]:
        cid = row.client_order_id
        evidence = await self._reconcile_row(scope, client, row, symbol, apply=True)
        return {
            "success": True,
            "source": VENUE,
            "cancelled": True,
            "client_order_id": cid,
            "evidence": evidence,
        }

    # -- reads -----------------------------------------------------------
    async def get_order(self, *, client_order_id: str) -> dict[str, Any]:
        try:
            async with self._ledger_scope_factory() as scope:
                row, symbol = await self._owned_pair(scope.ledger, client_order_id)
            client = self._open_client()
            try:
                try:
                    order = await client.get_order_status(
                        symbol=symbol, client_order_id=client_order_id
                    )
                except BinanceDemoOrderNotFound:
                    return {
                        "success": True,
                        "source": VENUE,
                        "ledger": _row_summary(row),
                        "broker_order": None,
                        "broker_state": "not_found",
                        "message": "the broker has no order with this client id (yet). "
                        "For an uncertain send do not resend; use reconcile.",
                    }
                except Exception as exc:  # noqa: BLE001
                    return {
                        "success": False,
                        "source": VENUE,
                        "error_code": "broker_read_failed",
                        "error_class": type(exc).__name__,
                        "ledger": _row_summary(row),
                    }
            finally:
                await client.aclose()
            return {
                "success": True,
                "source": VENUE,
                "ledger": _row_summary(row),
                "broker_order": _redact_broker_order(order),
                "broker_state": "found",
            }
        except OrderRefused as exc:
            return exc.as_result()

    async def list_orders(
        self,
        *,
        limit: int = 20,
        lifecycle_state: str | None = None,
        include_broker_open_orders: bool = False,
    ) -> dict[str, Any]:
        capped = max(1, min(int(limit), 100))
        async with self._ledger_scope_factory() as scope:
            rows = await scope.ledger.list_recent(
                limit=capped, lifecycle_state=lifecycle_state
            )
            spot_rows = [row for row in rows if row.product == PRODUCT]
            result: dict[str, Any] = {
                "success": True,
                "source": VENUE,
                "ledger_orders": [_row_summary(row) for row in spot_rows],
            }
            if include_broker_open_orders:
                try:
                    client = self._open_client()
                except OrderRefused as exc:
                    result["broker_open_orders_error"] = exc.code
                    return result
                try:
                    open_orders = await client.get_all_open_orders()
                    listed = []
                    for order in open_orders.orders:
                        known = await scope.ledger.get_by_client_order_id(
                            order.client_order_id
                        )
                        listed.append(
                            {
                                "client_order_id": order.client_order_id,
                                "broker_order_id": order.broker_order_id,
                                "symbol": order.symbol,
                                "side": order.side,
                                "qty": format(order.qty, "f"),
                                "status": order.status,
                                "ledger_owned": known is not None,
                            }
                        )
                    result["broker_open_orders"] = listed
                except Exception as exc:  # noqa: BLE001
                    result["broker_open_orders_error"] = type(exc).__name__
                finally:
                    await client.aclose()
            return result

    async def get_balances(self, *, assets: list[str] | None = None) -> dict[str, Any]:
        try:
            client = self._open_client()
        except OrderRefused as exc:
            return exc.as_result()
        try:
            balances = await client.get_nonzero_balances()
        except Exception as exc:  # noqa: BLE001
            return {
                "success": False,
                "source": VENUE,
                "error_code": "broker_read_failed",
                "error_class": type(exc).__name__,
            }
        finally:
            await client.aclose()
        wanted = {a.strip().upper() for a in assets or [] if a and a.strip()}
        rows = [
            {
                "asset": b.asset,
                "free": format(b.free, "f"),
                "locked": format(b.locked, "f"),
            }
            for b in balances
            if not wanted or b.asset in wanted
        ]
        return {"success": True, "source": VENUE, "count": len(rows), "balances": rows}

    # -- reconcile -------------------------------------------------------
    async def reconcile(
        self,
        *,
        client_order_id: str | None = None,
        dry_run: bool = True,
        confirm: bool = False,
        limit: int = 50,
    ) -> dict[str, Any]:
        if not dry_run and confirm is not True:
            return {
                "success": False,
                "source": VENUE,
                "dry_run": False,
                "blocked_reason": "confirmation_required",
            }
        capped = max(1, min(int(limit), 200))
        try:
            client = self._open_client()
        except OrderRefused as exc:
            return exc.as_result()
        results: list[dict[str, Any]] = []
        try:
            async with self._ledger_scope_factory() as scope:
                targets = await self._reconcile_targets(
                    scope.ledger,
                    client_order_id,
                    capped,
                    fingerprint=getattr(client, "credential_fingerprint", ""),
                )
                for cid, symbol in targets:
                    row = await scope.ledger.get_by_client_order_id(cid)
                    if row is None:
                        continue
                    results.append(
                        await self._reconcile_row(
                            scope, client, row, symbol, apply=not dry_run
                        )
                    )
        except OrderRefused as exc:
            return exc.as_result()
        finally:
            await client.aclose()
        return {
            "success": True,
            "source": VENUE,
            "dry_run": dry_run,
            "count": len(results),
            "results": results,
        }

    async def _reconcile_targets(
        self, ledger: Any, client_order_id: str | None, limit: int, *, fingerprint: str
    ) -> list[tuple[str, str]]:
        if client_order_id is not None:
            row, symbol = await self._owned_pair(ledger, client_order_id)
            return [(row.client_order_id, symbol)]
        now = self._clock()
        recovery = await ledger.e1_recovery_rows(
            older_than=now - timedelta(seconds=ABSENCE_MIN_AGE_SECONDS),
            now=now,
            fingerprint=fingerprint,
            limit=limit,
        )
        rows: list[Any] = []
        for state in _RECONCILE_STATES:
            rows.extend(await ledger.list_recent(limit=200, lifecycle_state=state))
        eligible = recovery + [
            row
            for row in rows
            if row.venue_host == VENUE_HOST
            and row.product == PRODUCT
            and (row.extra_metadata or {}).get("source") == METADATA_SOURCE
            and (
                row.lifecycle_state == "submitted"
                or (row.extra_metadata or {}).get("send_state") == "sending"
            )
        ]
        unique = {row.client_order_id: row for row in eligible}
        owned = list(unique.values())[:limit]
        if not owned:
            return []
        pairs = await ledger.rows_with_instruments_by_ids([int(r.id) for r in owned])
        targets: list[tuple[str, str]] = []
        for row in owned:
            pair = pairs.get(int(row.id))
            if pair is not None and pair[1] is not None:
                targets.append((row.client_order_id, str(pair[1].venue_symbol)))
        return targets

    async def _reconcile_row(
        self,
        scope: LedgerScope,
        client: Any,
        row: Any,
        symbol: str,
        *,
        apply: bool,
    ) -> dict[str, Any]:
        cid = row.client_order_id
        out: dict[str, Any] = {
            "client_order_id": cid,
            "symbol": symbol,
            "ledger_state_before": row.lifecycle_state,
        }
        meta = row.extra_metadata or {}
        if is_e1(meta) and (
            not meta.get("credential_fingerprint")
            or getattr(client, "credential_fingerprint", None)
            != meta["credential_fingerprint"]
        ):
            out.update(action="no_change", reason="account_mismatch")
            return out
        if not is_e1(meta):
            return await self._reconcile_evidence(
                scope, client, row, symbol, out, apply=apply
            )
        try:
            if apply:
                row = await scope.ledger.get_by_client_order_id(cid, for_update=True)
            if row is None:
                out.update(action="no_change", reason="claim_already_settled")
                return out
            return await self._reconcile_e1_locked(
                scope, client, row, symbol, out, apply=apply
            )
        except Exception as exc:  # noqa: BLE001 - leave durable evidence available to retry
            if apply:
                await scope.rollback()
            out.update(
                action="error",
                reason="reconcile_failed",
                error_class=type(exc).__name__,
            )
            return out
        finally:
            if apply:
                await scope.commit()

    async def _reconcile_e1_locked(
        self,
        scope: LedgerScope,
        client: Any,
        row: Any,
        symbol: str,
        out: dict[str, Any],
        *,
        apply: bool,
    ) -> dict[str, Any]:
        metadata = row.extra_metadata or {}
        cid = row.client_order_id
        child_key = metadata.get("execution_child_key")
        if (
            not is_e1(metadata)
            or row.product != PRODUCT
            or row.venue_host != VENUE_HOST
            or metadata.get("source") != METADATA_SOURCE
            or not metadata.get("credential_fingerprint")
            or metadata["credential_fingerprint"]
            != getattr(client, "credential_fingerprint", None)
            or (
                metadata.get("operation_owner") == "e1"
                and (
                    not isinstance(child_key, str)
                    or e1_client_order_id(child_key) != cid
                )
            )
        ):
            out.update(action="no_change", reason="ownership_unproven")
            return out
        now = self._clock()
        if row.lifecycle_state in {"planned", "previewed"}:
            if (
                metadata.get("send_state") != "claimed"
                or row.broker_order_id is not None
                or metadata.get("send_started_at") is not None
                or not isinstance(row.updated_at, datetime)
                or now - row.updated_at < timedelta(seconds=ABSENCE_MIN_AGE_SECONDS)
            ):
                out.update(action="no_change", reason="pre_send_abandonment_unproven")
                return out
            out.update(action="record_cancelled", reason="aged_pre_send_claim")
            if apply:
                await scope.ledger.record_cancelled(
                    client_order_id=cid,
                    now=now,
                    extra_metadata_merge={
                        "send_state": "rejected_pre_send",
                        "reject_stage": "abandoned_claim",
                    },
                )
                out["applied"] = True
            return out
        if (
            row.lifecycle_state == "filled"
            and row.side == "BUY"
            and row.parent_client_order_id is None
        ):
            out.update(action="settle_owned_root", reason="retry_root_settlement")
            if apply:
                await self._settle_position(
                    scope, client, row, symbol, out, now, retry=True
                )
                out["applied"] = out["parent"]["closed"]
            return out
        if row.lifecycle_state not in _RECONCILE_STATES and not _legacy_cancel_id(row):
            out.update(action="no_change", reason="claim_already_settled")
            return out
        return await self._reconcile_evidence(
            scope, client, row, symbol, out, apply=apply
        )

    async def _reconcile_evidence(
        self,
        scope: LedgerScope,
        client: Any,
        row: Any,
        symbol: str,
        out: dict[str, Any],
        *,
        apply: bool,
    ) -> dict[str, Any]:
        cid = row.client_order_id
        meta = row.extra_metadata or {}
        now = self._clock()
        try:
            receipt = meta.get("partial_cancel_receipt")
            if is_e1(meta) and receipt is not None:
                broker_id = row.broker_order_id
                executed = (
                    _safe_decimal(receipt.get("executedQty"))
                    if isinstance(receipt, dict)
                    else None
                )
                if (
                    not isinstance(receipt, dict)
                    or not isinstance(broker_id, str)
                    or receipt.get("orderId") != broker_id
                    or receipt.get("status") != "CANCELED"
                    or not _matches_order(row, receipt, symbol, broker_id, cancel=True)
                    or executed is None
                    or executed <= 0
                ):
                    out.update(action="no_change", reason="partial_cancel_unproven")
                    return out
                return await self._apply_filled(
                    scope,
                    client,
                    row,
                    symbol,
                    receipt,
                    executed,
                    broker_id,
                    out,
                    now,
                    apply=apply,
                )
            try:
                order = await client.get_order_status(
                    symbol=symbol, client_order_id=cid
                )
            except BinanceDemoOrderNotFound:
                return await self._reconcile_absent(
                    scope, client, row, symbol, out, now, apply=apply
                )
            status = str(order.get("status", ""))
            executed = _safe_decimal(order.get("executedQty"))
            broker_order_id = str(order.get("orderId", ""))
            out["broker_status"] = status
            out["executed_qty"] = None if executed is None else format(executed, "f")
            if (
                executed is None
                or executed < 0
                or not broker_order_id
                or (
                    is_e1(meta)
                    and not _matches_order(row, order, symbol, broker_order_id)
                )
            ):
                out.update(action="no_change", reason="broker_payload_unreadable")
                return out
            if row.lifecycle_state == "cancelled" and is_e1(meta):
                if (
                    status != "CANCELED"
                    or executed != 0
                    or _legacy_cancel_id(row) != broker_order_id
                ):
                    out.update(action="no_change", reason="legacy_cancel_unproven")
                    return out
                out.update(action="repair_cancel_id", reason="legacy_cancel_reverified")
                if apply:
                    await scope.ledger.repair_e1_cancel_id(
                        cid, broker_order_id=broker_order_id, now=now
                    )
                    await self._settle_position(scope, client, row, symbol, out, now)
                    await scope.commit()
                    out["applied"] = True
                return out
            if status in _OPEN_BROKER_STATUSES:
                if row.lifecycle_state == "validated":
                    return await self._apply_submitted(
                        scope, row, broker_order_id, status, out, now, apply=apply
                    )
                out.update(action="no_change", reason="order_still_open")
                return out
            if status not in _TERMINAL_BROKER_STATUSES:
                out.update(action="no_change", reason="unknown_broker_status")
                return out
            if executed == 0:
                if status == "FILLED":
                    out.update(action="no_change", reason="filled_without_quantity")
                    return out
                e1_order = is_e1(meta)
                if e1_order and not (
                    broker_order_id.isascii() and broker_order_id.isdecimal()
                ):
                    out.update(action="no_change", reason="broker_payload_unreadable")
                    return out
                return await self._apply_cancelled(
                    scope,
                    row,
                    status,
                    broker_order_id if e1_order else None,
                    out,
                    now,
                    apply=apply,
                    client=client,
                    symbol=symbol,
                )
            return await self._apply_filled(
                scope,
                client,
                row,
                symbol,
                order,
                executed,
                broker_order_id,
                out,
                now,
                apply=apply,
            )
        except Exception as exc:  # noqa: BLE001 - one row never poisons the batch
            if apply:
                await scope.rollback()
            out.update(
                action="error",
                reason="reconcile_failed",
                error_class=type(exc).__name__,
            )
            return out

    async def _reconcile_absent(
        self,
        scope: LedgerScope,
        client: Any,
        row: Any,
        symbol: str,
        out: dict[str, Any],
        now: datetime,
        *,
        apply: bool,
    ) -> dict[str, Any]:
        out["broker_state"] = "not_found"
        meta = row.extra_metadata or {}
        if row.lifecycle_state != "validated" or meta.get("send_state") != "sending":
            out.update(action="no_change", reason="submitted_order_not_found_at_broker")
            return out
        started = _parse_iso(meta.get("send_started_at"))
        if started is None:
            out.update(action="no_change", reason="send_time_unknown")
            return out
        age = (now - started).total_seconds()
        out["age_seconds"] = int(age)
        if age < ABSENCE_MIN_AGE_SECONDS:
            out.update(action="no_change", reason="not_found_but_send_too_recent")
            return out
        start_ms = int((started - timedelta(seconds=60)).timestamp() * 1000)
        trades = await client.get_symbol_trades_since(
            symbol=symbol, start_time_ms=start_ms, limit=1000
        )
        if len(trades) >= 1000:
            out.update(action="no_change", reason="symbol_trades_truncated")
            return out
        if trades:
            out.update(action="no_change", reason="symbol_trades_present_since_send")
            return out
        out["action"] = "record_cancelled"
        out["reason"] = "absent_at_broker_and_no_symbol_trades"
        if apply:
            await scope.ledger.record_cancelled(
                client_order_id=row.client_order_id,
                now=now,
                extra_metadata_merge={
                    "send_state": "absent_at_broker",
                    "absence_evidence": {
                        "order_query": "-2013",
                        "symbol_trades_since_send": 0,
                        "age_seconds": int(age),
                    },
                },
            )
            if is_e1(meta):
                await self._settle_position(scope, client, row, symbol, out, now)
            await scope.commit()
            out["applied"] = True
        return out

    async def _apply_submitted(
        self,
        scope: LedgerScope,
        row: Any,
        broker_order_id: str,
        status: str,
        out: dict[str, Any],
        now: datetime,
        *,
        apply: bool,
    ) -> dict[str, Any]:
        out["action"] = "record_submitted"
        out["reason"] = "order_found_at_broker"
        if apply:
            await scope.ledger.record_submitted(
                client_order_id=row.client_order_id,
                broker_order_id=broker_order_id,
                now=now,
                extra_metadata_merge={
                    "send_state": "sent",
                    "submit_status": status,
                    "submitted_via": "reconcile",
                },
            )
            await scope.commit()
            out["applied"] = True
        return out

    async def _apply_cancelled(
        self,
        scope: LedgerScope,
        row: Any,
        status: str,
        broker_order_id: str | None,
        out: dict[str, Any],
        now: datetime,
        *,
        apply: bool,
        client: Any,
        symbol: str,
    ) -> dict[str, Any]:
        out["action"] = "record_cancelled"
        out["reason"] = f"broker_status_{status.lower()}_without_fill"
        if apply:
            await scope.ledger.record_cancelled(
                client_order_id=row.client_order_id,
                now=now,
                broker_order_id=broker_order_id,
                extra_metadata_merge={
                    "send_state": "cancelled",
                    "cancel_evidence": {"broker_status": status, "executed_qty": "0"},
                },
            )
            if is_e1(row.extra_metadata or {}):
                await self._settle_position(scope, client, row, symbol, out, now)
            await scope.commit()
            out["applied"] = True
        return out

    async def _apply_filled(
        self,
        scope: LedgerScope,
        client: Any,
        row: Any,
        symbol: str,
        order: dict[str, Any],
        executed: Decimal,
        broker_order_id: str,
        out: dict[str, Any],
        now: datetime,
        *,
        apply: bool,
    ) -> dict[str, Any]:
        status = str(order.get("status"))
        orig = _safe_decimal(order.get("origQty"))
        quote_qty = _safe_decimal(order.get("cummulativeQuoteQty"))
        metadata = row.extra_metadata or {}
        e1_order = is_e1(metadata)
        if (status == "FILLED" and orig is not None and executed != orig) or (
            e1_order and (orig is None or not 0 < executed <= orig or orig != row.qty)
        ):
            out.update(action="no_change", reason="filled_quantity_mismatch")
            return out
        if quote_qty is None or quote_qty <= 0:
            out.update(action="no_change", reason="fill_value_unreadable")
            return out
        trades = await client.get_order_trades(symbol=symbol, order_id=broker_order_id)
        if e1_order:
            trades = _exact_trades(trades, symbol, broker_order_id)
            if trades is None:
                out.update(action="no_change", reason="evidence_incomplete")
                return out
        traded = sum(
            (_safe_decimal(t.get("qty")) or Decimal("0") for t in trades), Decimal("0")
        )
        if traded != executed:
            out.update(
                action="no_change",
                reason="evidence_incomplete",
                trades_qty=format(traded, "f"),
            )
            return out
        avg_price = quote_qty / executed
        fee = _spot_fee_usdt({"fills": trades}, symbol=symbol)
        evidence = {
            "source": "cancel_receipt+myTrades"
            if e1_order and "origClientOrderId" in order
            else "order_query+myTrades",
            "broker_status": status,
            "trade_count": len(trades),
            "trade_ids": [str(t.get("id")) for t in trades[:20]],
            "observed_at": _iso(now),
        }
        merge: dict[str, Any] = {
            "send_state": "sent",
            "filled_qty": format(executed, "f"),
            "filled_avg_price": format(avg_price, "f"),
            "fill_evidence": evidence,
        }
        if e1_order:
            base = symbol.removesuffix("USDT")
            base_fee = Decimal(0)
            for trade in trades:
                commission = _safe_decimal(trade.get("commission"))
                asset = trade.get("commissionAsset")
                if commission is None or commission < 0 or not asset:
                    out.update(
                        action="no_change", reason="commission_evidence_incomplete"
                    )
                    return out
                if asset == base:
                    base_fee += commission
            net = executed - base_fee if row.side == "BUY" else executed + base_fee
            if net <= 0:
                out.update(action="no_change", reason="base_quantity_unproven")
                return out
            merge["base_net_quantity"] = format(net, "f")
        if fee is not None:
            merge["fee_usdt"] = format(fee, "f")
        out.update(
            action="record_filled",
            reason="broker_fill_evidence",
            filled_qty=format(executed, "f"),
            filled_avg_price=format(avg_price, "f"),
            fee_usdt=None if fee is None else format(fee, "f"),
            evidence=evidence,
        )
        if not apply:
            return out
        if row.lifecycle_state == "validated":
            await scope.ledger.record_submitted(
                client_order_id=row.client_order_id,
                broker_order_id=broker_order_id,
                now=now,
                extra_metadata_merge={"submitted_via": "reconcile"},
            )
        await scope.ledger.record_filled(
            client_order_id=row.client_order_id, now=now, extra_metadata_merge=merge
        )
        parent_cid = row.parent_client_order_id
        if e1_order:
            await self._settle_position(scope, client, row, symbol, out, now)
        await scope.commit()
        out["applied"] = True
        if parent_cid is not None and not e1_order:
            out["parent"] = await self._maybe_close_parent(
                scope, parent_cid, executed, now
            )
        return out

    async def _settle_position(
        self,
        scope: LedgerScope,
        client: Any,
        row: Any,
        symbol: str,
        out: dict[str, Any],
        now: datetime,
        *,
        retry: bool = False,
    ) -> None:
        meta = row.extra_metadata or {}
        root_id = row.parent_client_order_id or row.client_order_id
        rules = None
        try:
            rules = await self._rules(client, symbol)
        except (
            Exception
        ):  # The terminal order evidence still settles without a dust proof.
            pass
        reason = await scope.ledger.settle_owned_root(
            root_id,
            symbol=symbol,
            fingerprint=meta["credential_fingerprint"],
            now=now,
            step_size=None if rules is None else rules.step_size,
            min_qty=None if rules is None else rules.min_qty,
            min_notional=None if rules is None else rules.min_notional,
            max_price=None if rules is None else rules.max_price,
            min_price=None if rules is None else rules.min_price,
            tick_size=None if rules is None else rules.tick_size,
        )
        if reason is not None and reason != "not_filled":
            retry_at = (
                now + timedelta(seconds=60 if retry else 0)
                if reason == "residual_unproven"
                else None
            )
            await scope.ledger.set_e1_dust_retry(root_id, retry_at=retry_at, now=now)
        out["parent"] = {"client_order_id": root_id, "closed": reason is None}
        if reason is not None:
            out["parent"]["reason"] = reason

    async def _maybe_close_parent(
        self, scope: LedgerScope, parent_cid: str, sold: Decimal, now: datetime
    ) -> dict[str, Any]:
        parent = await scope.ledger.get_by_client_order_id(parent_cid)
        if parent is None or parent.lifecycle_state != "filled":
            return {
                "client_order_id": parent_cid,
                "closed": False,
                "reason": "not_filled",
            }
        bought = _safe_decimal((parent.extra_metadata or {}).get("filled_qty"))
        if bought is None:
            return {
                "client_order_id": parent_cid,
                "closed": False,
                "reason": "parent_fill_qty_unrecorded",
            }
        if sold < bought:
            return {
                "client_order_id": parent_cid,
                "closed": False,
                "reason": "close_leg_smaller_than_position",
            }
        await scope.ledger.record_closed(
            client_order_id=parent_cid,
            now=now,
            extra_metadata_merge={"closed_by": "hk8701_close_leg_fill"},
        )
        await scope.commit()
        return {"client_order_id": parent_cid, "closed": True}


def _legacy_cancel_id(row: Any) -> str | None:
    meta = row.extra_metadata or {}
    evidence = meta.get("cancel_evidence", {})
    if (
        row.lifecycle_state == "cancelled"
        and row.broker_order_id is None
        and is_e1(meta)
    ):
        if evidence.get("executed_qty") == "0":
            return evidence.get("broker_order_id")
    return None


def _matches_order(
    row: Any,
    payload: dict[str, Any],
    symbol: str,
    order_id: str,
    *,
    cancel: bool = False,
) -> bool:
    return (
        payload.get("symbol") == symbol
        and payload.get("side") == row.side
        and payload.get("origClientOrderId" if cancel else "clientOrderId")
        == row.client_order_id
        and order_id.isascii()
        and order_id.isdecimal()
        and int(order_id) > 0
        and (row.broker_order_id is None or row.broker_order_id == order_id)
    )


def _exact_trades(
    trades: list[dict[str, Any]],
    symbol: str,
    order_id: str,
) -> list[dict[str, Any]] | None:
    if len(trades) >= 1000:
        return None
    unique = {}
    for trade in trades:
        trade_id = str(trade.get("id", ""))
        qty = _safe_decimal(trade.get("qty"))
        if (
            not trade_id.isascii()
            or not trade_id.isdecimal()
            or trade.get("symbol") != symbol
            or str(trade.get("orderId")) != order_id
            or qty is None
            or qty <= 0
            or (trade_id in unique and unique[trade_id] != trade)
        ):
            return None
        unique[trade_id] = trade
    return list(unique.values())


def _validate_client_order_id(client_order_id: str) -> None:
    try:
        assert_broker_client_order_id(
            target=BrokerClientIdTarget.BINANCE_SPOT_DEMO,
            client_order_id=client_order_id,
        )
    except BrokerClientOrderIdConstraintViolation:
        raise OrderRefused(
            "invalid_client_order_id", "client_order_id has an invalid shape"
        ) from None


def _safe_decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def default_client_factory() -> BinanceSpotDemoExecutionClient:
    """Env-driven construction: gate, credentials and host allowlist fail closed."""
    return BinanceSpotDemoExecutionClient.from_env()


__all__ = [
    "ABSENCE_MIN_AGE_SECONDS",
    "MAX_ORDER_NOTIONAL_USDT",
    "MCP_GLOBAL_OPEN_ROOT_CAP",
    "METADATA_SOURCE",
    "LedgerScope",
    "OrderIntent",
    "OrderRefused",
    "SpotDemoOrderService",
    "SymbolRules",
    "canonical_sha256",
    "classify_http_failure",
    "default_client_factory",
    "derive_client_order_id",
    "encode_approval_token",
    "normalize_intent",
    "parse_symbol_rules",
    "validate_against_rules",
    "verify_approval_token",
]
