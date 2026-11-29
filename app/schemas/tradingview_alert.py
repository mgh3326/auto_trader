"""Closed TradingView alert webhook payload and response schemas."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator

_PINE_EPOCH_MS = re.compile(r"[0-9]{1,15}\Z")
_MAX_EPOCH_MS = 253402300799999


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must include a timezone")
    return value.astimezone(UTC)


class TradingViewAlertPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    token: StrictStr = Field(min_length=1, max_length=512)
    signal_id: StrictStr = Field(min_length=1, max_length=200)
    strategy: StrictStr = Field(min_length=1, max_length=80)
    strategy_version: StrictStr = Field(min_length=1, max_length=40)
    symbol: StrictStr = Field(min_length=1, max_length=80)
    timeframe: StrictStr = Field(min_length=1, max_length=20)
    bar_close: datetime
    side: Literal["BUY", "SELL"]
    price: Decimal
    alert_fired_at: datetime

    @field_validator("bar_close", mode="before")
    @classmethod
    def pine_epoch_milliseconds(cls, value: object) -> object:
        # Pine's hidden-plot placeholder exposes time_close in epoch ms; ISO
        # timestamps from other emitters remain accepted as exchange time.
        if isinstance(value, str):
            if _PINE_EPOCH_MS.fullmatch(value):
                epoch_ms = int(value)
                if not 0 <= epoch_ms <= _MAX_EPOCH_MS:
                    raise ValueError("bar_close epoch is invalid")
                seconds, milliseconds = divmod(epoch_ms, 1000)
                try:
                    return datetime.fromtimestamp(seconds, tz=UTC).replace(
                        microsecond=milliseconds * 1000
                    )
                except (OverflowError, OSError, ValueError) as exc:
                    raise ValueError("bar_close epoch is invalid") from exc
            try:
                return datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError as exc:
                raise ValueError(
                    "bar_close must be ISO time or epoch milliseconds"
                ) from exc
        return value

    @field_validator("side", mode="before")
    @classmethod
    def pine_side_code(cls, value: object) -> object:
        # A single alertcondition uses a hidden numeric plot to encode both
        # directions while keeping its JSON message constant.
        if value == "1":
            return "BUY"
        if value == "-1":
            return "SELL"
        return value

    @field_validator("bar_close", "alert_fired_at")
    @classmethod
    def timestamps_are_aware(cls, value: datetime) -> datetime:
        return _aware_utc(value)

    @field_validator("price")
    @classmethod
    def price_is_finite_and_positive(cls, value: Decimal) -> Decimal:
        try:
            parsed = Decimal(value)
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValueError("price must be a decimal") from exc
        if not parsed.is_finite() or parsed <= 0:
            raise ValueError("price must be finite and positive")
        _, raw_digits, raw_exponent = parsed.as_tuple()
        digits = list(raw_digits)
        exponent = raw_exponent
        while digits and digits[-1] == 0:
            digits.pop()
            exponent += 1
        integer_digits = max(len(digits) + exponent, 0)
        scale = max(-exponent, 0)
        if integer_digits > 16 or scale > 12 or integer_digits + scale > 28:
            raise ValueError("price must be finite and positive")
        return parsed

    @field_validator("signal_id", "strategy", "strategy_version", "symbol", "timeframe")
    @classmethod
    def strings_are_trimmed(cls, value: str) -> str:
        if value != value.strip():
            raise ValueError("string fields must not have surrounding whitespace")
        if "\x00" in value:
            raise ValueError("string fields must not contain NUL characters")
        try:
            value.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("string fields must be valid Unicode") from exc
        return value


class TradingViewAlertResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["inserted", "already_present"]
    duplicate_count: int = Field(ge=0)
    received_at: datetime | None = None


__all__ = ["TradingViewAlertPayload", "TradingViewAlertResponse"]
