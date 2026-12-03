from dataclasses import dataclass

from app.services.alpaca_paper_account_modes import account_mode_for_profile
from app.services.brokers.alpaca.endpoints import PAPER_TRADING_BASE_URL
from app.services.brokers.alpaca.exceptions import AlpacaPaperConfigurationError


@dataclass(frozen=True)
class AlpacaPaperSettings:
    api_key: str
    api_secret: str
    base_url: str = PAPER_TRADING_BASE_URL
    expected_account_id_suffix: str | None = None
    expected_account_number_suffix: str | None = None

    @classmethod
    def from_app_settings(cls, profile: str | None = None) -> "AlpacaPaperSettings":
        from app.core.config import settings

        account_mode = account_mode_for_profile(profile)
        if (
            account_mode == "alpaca_paper_crypto"
            and not settings.alpaca_paper_crypto_enabled
        ):
            raise AlpacaPaperConfigurationError(
                "ALPACA_PAPER_CRYPTO_ENABLED must be true for the clean route"
            )
        if account_mode == "alpaca_paper_lab":
            key = settings.alpaca_paper_lab_api_key
            secret_field = settings.alpaca_paper_lab_api_secret
            required_fields = (
                "alpaca_paper_lab_api_key and "
                "alpaca_paper_lab_api_secret must both be set"
            )
            expected_id = settings.alpaca_paper_lab_expected_account_id_suffix
            expected_number = settings.alpaca_paper_lab_expected_account_number_suffix
        elif account_mode == "alpaca_paper_crypto":
            key = settings.alpaca_paper_crypto_api_key
            secret_field = settings.alpaca_paper_crypto_api_secret
            required_fields = (
                "alpaca_paper_crypto_api_key and "
                "alpaca_paper_crypto_api_secret must both be set"
            )
            expected_id = settings.alpaca_paper_crypto_expected_account_id_suffix
            expected_number = (
                settings.alpaca_paper_crypto_expected_account_number_suffix
            )
        else:
            key = settings.alpaca_paper_api_key
            secret_field = settings.alpaca_paper_api_secret
            required_fields = (
                "alpaca_paper_api_key and alpaca_paper_api_secret must both be set"
            )
            expected_id = settings.alpaca_paper_expected_account_id_suffix
            expected_number = settings.alpaca_paper_expected_account_number_suffix
        secret = secret_field.get_secret_value() if secret_field is not None else None
        base_url = str(settings.alpaca_paper_base_url).rstrip("/")

        if not key or not secret:
            raise AlpacaPaperConfigurationError(required_fields)

        if account_mode == "alpaca_paper_crypto" and (
            not expected_id or not expected_number
        ):
            raise AlpacaPaperConfigurationError(
                "alpaca_paper_crypto expected account identity suffixes must both be set"
            )

        return cls(
            api_key=key,
            api_secret=secret,
            base_url=base_url,
            expected_account_id_suffix=expected_id,
            expected_account_number_suffix=expected_number,
        )


# Closed reason vocabulary for an unavailable clean crypto route (hk 7994). The
# reads report the code instead of an equity-account value or a zero. Derived
# from settings, never by parsing exception text; ``from_app_settings`` raises for
# exactly these conditions (tests keep them in step).
CRYPTO_ROUTE_REASON_FLAG_OFF = "alpaca_crypto_route_flag_off"
CRYPTO_ROUTE_REASON_CREDENTIALS_MISSING = "alpaca_crypto_route_credentials_missing"
CRYPTO_ROUTE_REASON_IDENTITY_MISSING = "alpaca_crypto_route_identity_missing"
CRYPTO_ROUTE_REASON_UNCONFIGURED = "alpaca_crypto_route_unconfigured"


def crypto_route_unavailable_reason() -> str | None:
    """Return why the clean crypto route cannot be used, or None when configured.

    Checks the same conditions as ``AlpacaPaperSettings.from_app_settings`` for
    the ``clean`` profile. Reads only the env key names; never returns a value.
    """
    from app.core.config import settings

    if not settings.alpaca_paper_crypto_enabled:
        return CRYPTO_ROUTE_REASON_FLAG_OFF
    secret = settings.alpaca_paper_crypto_api_secret
    if not settings.alpaca_paper_crypto_api_key or not (
        secret is not None and secret.get_secret_value()
    ):
        return CRYPTO_ROUTE_REASON_CREDENTIALS_MISSING
    if not (
        settings.alpaca_paper_crypto_expected_account_id_suffix
        and settings.alpaca_paper_crypto_expected_account_number_suffix
    ):
        return CRYPTO_ROUTE_REASON_IDENTITY_MISSING
    return None
