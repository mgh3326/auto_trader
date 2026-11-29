"""Process environment settings for the manual USD-M pilot."""

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class PilotSettings(BaseSettings):
    model_config = SettingsConfigDict(case_sensitive=True)

    key: SecretStr = Field(validation_alias="BINANCE_LIVE_API_KEY")
    secret: SecretStr = Field(validation_alias="BINANCE_LIVE_API_SECRET")
    database_url: SecretStr | None = Field(
        default=None, validation_alias="DATABASE_URL"
    )
    fingerprint: str = Field(
        pattern=r"^[0-9a-f]{64}$",
        validation_alias="BINANCE_USDM_LIVE_PILOT_ACCOUNT_FINGERPRINT",
    )
