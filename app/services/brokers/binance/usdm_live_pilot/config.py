"""Process environment settings for the manual USD-M pilot."""

from datetime import UTC, datetime
from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

P4_ACCOUNT_FINGERPRINT_ENV = "BINANCE_USDM_LIVE_PILOT_ACCOUNT_FINGERPRINT"
P4_EVENTS_TABLE = "review.binance_usdm_pilot_events"
P4_VENUE = "binance_usdm"
UNIVERSE = frozenset({"BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT"})
INCOME_START = datetime(2026, 11, 30, tzinfo=UTC)


class PilotSettings(BaseSettings):
    model_config = SettingsConfigDict(case_sensitive=True)

    key: SecretStr = Field(validation_alias="BINANCE_LIVE_API_KEY")
    secret: SecretStr = Field(validation_alias="BINANCE_LIVE_API_SECRET")
    database_url: SecretStr | None = Field(
        default=None, validation_alias="DATABASE_URL"
    )
    fingerprint: str = Field(
        pattern=r"^[0-9a-f]{64}$",
        validation_alias=P4_ACCOUNT_FINGERPRINT_ENV,
    )
    receipt_dir: Path | None = Field(
        default=None, validation_alias="BINANCE_USDM_LIVE_PILOT_RECEIPT_DIR"
    )
    position_limit: int = Field(
        default=2, ge=1, le=4, validation_alias="BINANCE_USDM_LIVE_PILOT_POSITION_LIMIT"
    )
