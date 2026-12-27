"""hk 8543 — closed vocabulary and validation for the order draft box (pure).

A draft is a candidate order the operator may pick later. Saving one is not an
order and not an order request: this module validates and normalizes the
caller's values, and nothing else. Every refusal is a member of
:data:`REFUSAL_CODES`; the database repeats the closed lists below and a test
pins the two copies.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Context, Decimal, Inexact, InvalidOperation
from typing import Any, Final

from app.core.symbol import to_db_symbol, to_upbit_symbol
from app.services.daily_plan.vocabulary import ACCOUNT_MODES
from app.services.level_plans.vocabulary import (
    MARKET_VENUE_SESSIONS,
    MARKETS,
    PLAN_SESSIONS,
    QUOTE_CURRENCY,
    SYMBOL_PATTERN,
)
from app.services.level_plans.vocabulary import (
    TRIGGER_KINDS as PLAN_TRIGGER_KINDS,
)

DRAFT_KINDS: Final[tuple[str, ...]] = ("buy", "add_on", "reduce", "cash_raise")
SIDES: Final[tuple[str, ...]] = ("buy", "sell")
SOURCES: Final[tuple[str, ...]] = ("dots", "design_session", "generator", "operator")
EVENT_KINDS: Final[tuple[str, ...]] = ("withdrawn", "superseded", "skipped")
#: Events after which a version is no longer open. hk 8577 adds ``skipped``.
CLOSING_EVENT_KINDS: Final[frozenset[str]] = frozenset(
    {"withdrawn", "superseded", "skipped"}
)

#: The side a kind implies. A draft whose two fields disagree is refused.
KIND_SIDE: Final[dict[str, str]] = {
    "buy": "buy",
    "add_on": "buy",
    "reduce": "sell",
    "cash_raise": "sell",
}

#: Which markets each existing account mode can trade. The key set is
#: ``ACCOUNT_MODES``; a test pins that, so a new mode must choose its markets.
ACCOUNT_MARKETS: Final[dict[str, frozenset[str]]] = {
    "kis_live": frozenset({"kr", "kr_nxt", "us", "us_day"}),
    "toss_live": frozenset({"kr", "kr_nxt", "us", "us_day"}),
    "upbit_live": frozenset({"upbit"}),
    "kis_mock": frozenset({"kr"}),
    "kiwoom_mock": frozenset({"kr"}),
    "kiwoom_mock_us": frozenset({"us"}),
    "alpaca_paper": frozenset({"us"}),
    "nh_mock": frozenset({"kr"}),
    # Futures are not a draft market here, so this account has none.
    "kis_futures_mock": frozenset(),
}

#: Trigger kinds a draft may name. ``event`` comes from the daily plan; the
#: others are the level-plan price triggers.
TRIGGER_KINDS: Final[tuple[str, ...]] = (
    *PLAN_TRIGGER_KINDS,
    "event",
)

DRAFT_KEY_PATTERN: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
GROUP_KEY_PATTERN: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
MAX_NOTE_LENGTH: Final = 4000

REFUSAL_CODES: Final[frozenset[str]] = frozenset(
    {
        "invalid_draft_key",
        "invalid_kind",
        "invalid_side",
        "kind_side_mismatch",
        "invalid_account_mode",
        "invalid_market",
        "market_not_supported",
        "account_not_supported",
        "market_account_mismatch",
        "invalid_session",
        "session_market_mismatch",
        "invalid_symbol",
        "invalid_valid_until",
        "valid_until_past",
        "invalid_quote_time",
        "quote_incomplete",
        "invalid_number",
        "size_required",
        "non_positive_size",
        "non_positive_price",
        "reduce_basis_required",
        "invalid_trigger",
        "invalid_source",
        "invalid_source_ref",
        "invalid_group_key",
        "currency_market_mismatch",
        "invalid_created_by",
        "invalid_actor",
        "invalid_note",
        "draft_not_found",
        "draft_not_open",
        "operator_owned",
        "invalid_expected_version",
        "draft_version_changed",
    }
)


class OrderDraftRefused(Exception):
    """A closed refusal. Save, withdraw and skip decide them before a write."""

    def __init__(self, code: str, *, field: str | None = None) -> None:
        if code not in REFUSAL_CODES:
            raise ValueError(f"unknown refusal code {code!r}")
        self.code = code
        self.field = field
        super().__init__(code if field is None else f"{code}: {field}")

    def to_detail(self) -> dict[str, Any]:
        detail: dict[str, Any] = {"error": self.code}
        if self.field is not None:
            detail["field"] = self.field
        return detail


@dataclass(frozen=True, slots=True)
class DraftCommand:
    """What a caller asks to store. Values are validated by :func:`normalize`."""

    draft_key: str
    kind: str
    account_mode: str
    market: str
    symbol: str
    session: str
    side: str
    valid_until: datetime | str
    created_by: str
    source: str = "dots"
    trigger: Mapping[str, Any] | None = None
    limit_price: Decimal | str | int | None = None
    quantity: Decimal | str | int | None = None
    max_notional: Decimal | str | int | None = None
    currency: str | None = None
    target_price: Decimal | str | int | None = None
    stop_price: Decimal | str | int | None = None
    reduce_basis: str | None = None
    quote_price: Decimal | str | int | None = None
    quote_observed_at: datetime | str | None = None
    group_key: str | None = None
    source_ref: Mapping[str, Any] | None = None
    note: str | None = None


@dataclass(frozen=True, slots=True)
class NormalizedDraft:
    draft_key: str
    kind: str
    account_mode: str
    market: str
    symbol: str
    session: str
    side: str
    trigger: Mapping[str, Any] | None
    limit_price: Decimal | None
    quantity: Decimal | None
    max_notional: Decimal | None
    currency: str
    target_price: Decimal | None
    stop_price: Decimal | None
    reduce_basis: str | None
    quote_price: Decimal | None
    quote_observed_at: datetime | None
    valid_until: datetime
    group_key: str
    source: str
    source_ref: Mapping[str, Any] | None
    note: str | None
    created_by: str


def _refused(code: str, field: str) -> OrderDraftRefused:
    return OrderDraftRefused(code, field=field)


def _text(value: object, code: str, field: str) -> str:
    if not isinstance(value, str):
        raise _refused(code, field)
    cleaned = value.strip()
    if not cleaned:
        raise _refused(code, field)
    return cleaned


def _decimal(value: Decimal | str | int | None, *, field: str) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise _refused("invalid_number", field)
    try:
        parsed = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise _refused("invalid_number", field) from None
    if not parsed.is_finite():
        raise _refused("invalid_number", field)
    # Match the NUMERIC(38, 18) quantity and NUMERIC(38, 12) price/notional
    # columns without inheriting the caller's decimal precision or rounding.
    scale = 18 if field == "quantity" else 12
    quantum = Decimal((0, (1,), -scale))
    try:
        stored = parsed.quantize(
            quantum, context=Context(prec=38, traps=[Inexact, InvalidOperation])
        )
    except (Inexact, InvalidOperation):
        raise _refused("invalid_number", field) from None
    exponent = parsed.as_tuple().exponent
    return stored if isinstance(exponent, int) and exponent < -scale else parsed


def _moment(value: datetime | str, *, code: str, field: str) -> datetime:
    try:
        if isinstance(value, str):
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if isinstance(value, datetime) and value.utcoffset() is not None:
            return value.astimezone(UTC)
    except (ValueError, OverflowError):
        raise _refused(code, field) from None
    raise _refused(code, field)


def _jsonb_strings_valid(value: object) -> bool:
    if isinstance(value, str):
        # PostgreSQL JSONB cannot decode a NUL or an unpaired surrogate.
        return re.search(r"[\x00\ud800-\udfff]", value) is None
    if isinstance(value, dict):
        return all(
            _jsonb_strings_valid(key) and _jsonb_strings_valid(item)
            for key, item in value.items()
        )
    if isinstance(value, list):
        return all(_jsonb_strings_valid(item) for item in value)
    return True


def _json_mapping(value: object, *, code: str, field: str) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise _refused(code, field)
    try:
        decoded = json.loads(json.dumps(dict(value), allow_nan=False))
        if _jsonb_strings_valid(decoded):
            return decoded
    except (TypeError, ValueError, RecursionError):
        raise _refused(code, field) from None
    raise _refused(code, field)


def normalize_symbol(market: str, symbol: object) -> str:
    """Normalize with ``app/core/symbol.py`` and check the market's shape."""
    if not isinstance(symbol, str):
        raise _refused("invalid_symbol", "symbol")
    raw = symbol.strip()
    if not raw:
        raise _refused("invalid_symbol", "symbol")
    if market == "upbit":
        normalized = to_upbit_symbol(raw)
    else:
        normalized = to_db_symbol(raw)
    if not re.fullmatch(SYMBOL_PATTERN[market], normalized):
        raise _refused("invalid_symbol", "symbol")
    return normalized


def normalize(command: DraftCommand, *, now: datetime | None = None) -> NormalizedDraft:
    """Validate one command; the first failing rule names a closed code."""
    now = now or datetime.now(UTC)

    draft_key = _text(command.draft_key, "invalid_draft_key", "draft_key")
    if not DRAFT_KEY_PATTERN.fullmatch(draft_key):
        raise _refused("invalid_draft_key", "draft_key")

    if command.kind not in DRAFT_KINDS:
        raise _refused("invalid_kind", "kind")
    if command.side not in SIDES:
        raise _refused("invalid_side", "side")
    if KIND_SIDE[command.kind] != command.side:
        raise _refused("kind_side_mismatch", "side")

    if command.account_mode not in ACCOUNT_MODES:
        raise _refused("invalid_account_mode", "account_mode")
    if command.market not in MARKETS:
        raise _refused("invalid_market", "market")
    if command.market not in ACCOUNT_MARKETS.get(command.account_mode, frozenset()):
        raise _refused("market_account_mismatch", "account_mode")

    if command.session not in PLAN_SESSIONS:
        raise _refused("invalid_session", "session")
    if (command.market, command.session) not in {
        (market, session) for market, _, session in MARKET_VENUE_SESSIONS
    }:
        raise _refused("session_market_mismatch", "session")

    symbol = normalize_symbol(command.market, command.symbol)

    valid_until = _moment(
        command.valid_until, code="invalid_valid_until", field="valid_until"
    )
    if valid_until <= now:
        raise _refused("valid_until_past", "valid_until")

    quote_observed_at = (
        None
        if command.quote_observed_at is None
        else _moment(
            command.quote_observed_at,
            code="invalid_quote_time",
            field="quote_observed_at",
        )
    )

    quantity = _decimal(command.quantity, field="quantity")
    max_notional = _decimal(command.max_notional, field="max_notional")
    if quantity is None and max_notional is None:
        raise _refused("size_required", "quantity")
    if (quantity is not None and quantity <= 0) or (
        max_notional is not None and max_notional <= 0
    ):
        raise _refused("non_positive_size", "quantity")

    limit_price = _decimal(command.limit_price, field="limit_price")
    target_price = _decimal(command.target_price, field="target_price")
    stop_price = _decimal(command.stop_price, field="stop_price")
    quote_price = _decimal(command.quote_price, field="quote_price")
    if any(
        value is not None and value <= 0
        for value in (limit_price, target_price, stop_price, quote_price)
    ):
        raise _refused("non_positive_price", "limit_price")

    if (quote_price is None) != (quote_observed_at is None):
        raise _refused("quote_incomplete", "quote_price")

    reduce_basis = command.reduce_basis
    if command.kind in ("reduce", "cash_raise"):
        reduce_basis = _text(
            command.reduce_basis, "reduce_basis_required", "reduce_basis"
        )
    elif reduce_basis is not None and not isinstance(reduce_basis, str):
        raise _refused("reduce_basis_required", "reduce_basis")

    trigger = _json_mapping(command.trigger, code="invalid_trigger", field="trigger")
    if trigger is not None:
        kind = trigger.get("kind")
        if not isinstance(kind, str) or kind not in TRIGGER_KINDS:
            raise _refused("invalid_trigger", "trigger")
        params = trigger.get("params")
        if params is not None and not isinstance(params, Mapping):
            raise _refused("invalid_trigger", "trigger")

    if command.source not in SOURCES:
        raise _refused("invalid_source", "source")
    source_ref = _json_mapping(
        command.source_ref, code="invalid_source_ref", field="source_ref"
    )

    group_key = (
        draft_key
        if command.group_key is None
        else _text(command.group_key, "invalid_group_key", "group_key")
    )
    if not GROUP_KEY_PATTERN.fullmatch(group_key):
        raise _refused("invalid_group_key", "group_key")

    market_currency = QUOTE_CURRENCY[command.market]
    if command.currency is None:
        currency = market_currency
    else:
        currency = _text(command.currency, "currency_market_mismatch", "currency")
        if currency != market_currency:
            raise _refused("currency_market_mismatch", "currency")

    created_by = _text(command.created_by, "invalid_created_by", "created_by")
    if len(created_by) > 128:
        raise _refused("invalid_created_by", "created_by")

    note = command.note
    if note is not None:
        if not isinstance(note, str) or len(note) > MAX_NOTE_LENGTH:
            raise _refused("invalid_note", "note")
        note = note.strip() or None

    return NormalizedDraft(
        draft_key=draft_key,
        kind=command.kind,
        account_mode=command.account_mode,
        market=command.market,
        symbol=symbol,
        session=command.session,
        side=command.side,
        trigger=trigger,
        limit_price=limit_price,
        quantity=quantity,
        max_notional=max_notional,
        currency=currency,
        target_price=target_price,
        stop_price=stop_price,
        reduce_basis=reduce_basis,
        quote_price=quote_price,
        quote_observed_at=quote_observed_at,
        valid_until=valid_until,
        group_key=group_key,
        source=command.source,
        source_ref=source_ref,
        note=note,
        created_by=created_by,
    )
