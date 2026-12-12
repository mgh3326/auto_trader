"""Status shared by the MCP and stock-detail minute candle readers."""

from datetime import datetime
from decimal import Decimal
from typing import Literal, TypedDict

from pydantic import BaseModel, Field


class MinuteReadKey(TypedDict):
    market: Literal["kr", "us"]
    symbol: str
    venue: str
    session: str


class MinuteReadStatus(BaseModel):
    state: Literal["accepted", "running", "complete", "failed"]
    key: MinuteReadKey | None = None
    request_id: str | None = None
    missing_minutes: int = 0
    providers: list[str] = Field(default_factory=list)


LatestStatus = Literal[
    "ok",
    "session_closed",
    "confirmed_no_data",
    "partial",
    "unsupported",
    "provider_error",
]


class LatestQuote(BaseModel):
    status: LatestStatus
    price: Decimal | None = None
    source: str | None = None
    market_time: datetime | None = None
    first_received_at: datetime | None = None
    error_class: str | None = None
    provider_calls: int = 0


class LatestBar(BaseModel):
    market_time: datetime
    first_received_at: datetime | None
    source: str
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    value: Decimal | None


class LatestMinutes(BaseModel):
    status: LatestStatus
    state: Literal["complete", "partial"] | None = None
    bars: list[LatestBar] = Field(default_factory=list)
    missing_minutes: int = 0
    pending_minutes: int = 0
    remaining_start: datetime | None = None
    remaining_end: datetime | None = None
    request_id: str | None = None
    request_state: (
        Literal["queued", "collecting", "filled", "unsupported", "expired"] | None
    ) = None
    error_class: str | None = None
    provider_calls: int = 0


class LatestResearchRead(BaseModel):
    key: MinuteReadKey
    read_at: datetime
    quote: LatestQuote
    minute_read: LatestMinutes
    provider_calls: int
