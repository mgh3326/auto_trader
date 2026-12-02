"""Status shared by the MCP and stock-detail minute candle readers."""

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
