"""Alpaca crypto read surfaces: symbol normalisation, reasons, no equity fallback.

Drives the real account-mode routing. Only broker network methods are patched,
so the tests prove which credentials/profile each read is built with.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import SecretStr

from app.core.config import settings
from app.core.symbol import to_alpaca_pair_symbol, to_alpaca_position_symbol
from app.mcp_server.tooling import alpaca_paper as alpaca_paper_tool
from app.mcp_server.tooling import alpaca_paper_preview as preview_tool
from app.services.brokers.alpaca.config import AlpacaPaperSettings
from app.services.brokers.alpaca.exceptions import AlpacaPaperConfigurationError
from app.services.brokers.alpaca.schemas import Position
from app.services.brokers.alpaca.service import AlpacaPaperBrokerService
from app.services.paper_cohort.venue_quotes import AlpacaCryptoQuoteClient

pytestmark = pytest.mark.unit


@pytest.fixture
def equity_only(monkeypatch):
    """Equity paper credentials present; the clean crypto route not configured."""
    monkeypatch.setattr(settings, "alpaca_paper_api_key", "equity-key")
    monkeypatch.setattr(settings, "alpaca_paper_api_secret", SecretStr("equity-secret"))
    monkeypatch.setattr(settings, "alpaca_paper_crypto_enabled", False)
    monkeypatch.setattr(settings, "alpaca_paper_crypto_api_key", None)
    monkeypatch.setattr(settings, "alpaca_paper_crypto_api_secret", None)
    monkeypatch.setattr(
        settings, "alpaca_paper_crypto_expected_account_id_suffix", None
    )
    monkeypatch.setattr(
        settings, "alpaca_paper_crypto_expected_account_number_suffix", None
    )
    return monkeypatch


@pytest.fixture
def clean_configured(monkeypatch):
    """Clean crypto route fully configured with its own credentials."""
    monkeypatch.setattr(settings, "alpaca_paper_api_key", "equity-key")
    monkeypatch.setattr(settings, "alpaca_paper_api_secret", SecretStr("equity-secret"))
    monkeypatch.setattr(settings, "alpaca_paper_crypto_enabled", True)
    monkeypatch.setattr(settings, "alpaca_paper_crypto_api_key", "crypto-key")
    monkeypatch.setattr(
        settings, "alpaca_paper_crypto_api_secret", SecretStr("crypto-secret")
    )
    monkeypatch.setattr(
        settings, "alpaca_paper_crypto_expected_account_id_suffix", "ab12"
    )
    monkeypatch.setattr(
        settings, "alpaca_paper_crypto_expected_account_number_suffix", "cd34"
    )
    return monkeypatch


# --- 1. one normaliser ------------------------------------------------------


def test_pair_and_position_forms_round_trip_through_one_normaliser() -> None:
    assert to_alpaca_pair_symbol("BTCUSD") == "BTC/USD"
    assert to_alpaca_pair_symbol("BTC/USD") == "BTC/USD"
    assert to_alpaca_pair_symbol(" eth/usd ") == "ETH/USD"
    assert to_alpaca_position_symbol("BTC/USD") == "BTCUSD"
    assert to_alpaca_position_symbol("BTCUSD") == "BTCUSD"
    # idempotent
    assert to_alpaca_pair_symbol(to_alpaca_pair_symbol("SOLUSD")) == "SOL/USD"


@pytest.mark.parametrize(
    "bad", ["BTCUSDT", "BTC/USDT", "BRK.B", "BTC-USD", "USD", "", "005930"]
)
def test_normaliser_refuses_non_alpaca_usd_shapes(bad: str) -> None:
    with pytest.raises(ValueError):
        to_alpaca_pair_symbol(bad)


# --- 2. quote client never uses equity credentials -------------------------


def test_crypto_quote_client_refuses_equity_only_credentials(equity_only) -> None:
    with pytest.raises(AlpacaPaperConfigurationError):
        AlpacaCryptoQuoteClient()


# --- 3. account reads report unavailable, never equity numbers ------------


@pytest.mark.asyncio
async def test_crypto_cash_read_is_unavailable_with_reason_not_equity(
    equity_only, monkeypatch
) -> None:
    seen: list[str] = []

    async def spy_get_cash(self):
        seen.append("called")
        raise AssertionError("equity account must not be read for crypto")

    monkeypatch.setattr(AlpacaPaperBrokerService, "get_cash", spy_get_cash)

    result = await alpaca_paper_tool.alpaca_paper_get_cash(
        account_mode="alpaca_paper_crypto"
    )

    assert seen == []
    assert result["success"] is False
    assert result["unavailable"] is True
    assert result["reason"] == "alpaca_crypto_route_flag_off"
    assert "cash" not in result
    assert "0" not in {str(v) for v in result.values()}


# --- 4. positions resolve to the asset/quote pair form --------------------


@pytest.mark.asyncio
async def test_crypto_position_surface_exposes_pair_symbol(
    clean_configured, monkeypatch
) -> None:
    async def fake_list_positions(self):
        return [
            Position(
                asset_id="x",
                symbol="BTCUSD",
                qty=Decimal("0.5"),
                avg_entry_price=Decimal("60000"),
                side="long",
            )
        ]

    monkeypatch.setattr(AlpacaPaperBrokerService, "list_positions", fake_list_positions)

    result = await alpaca_paper_tool.alpaca_paper_list_positions(
        account_mode="alpaca_paper_crypto"
    )

    assert result["positions"][0]["symbol"] == "BTCUSD"
    assert result["positions"][0]["symbol_pair"] == "BTC/USD"


@pytest.mark.asyncio
async def test_equity_position_surface_is_unchanged(
    clean_configured, monkeypatch
) -> None:
    async def fake_list_positions(self):
        return [
            Position(
                asset_id="y",
                symbol="SPY",
                qty=Decimal("1"),
                avg_entry_price=Decimal("500"),
                side="long",
            )
        ]

    monkeypatch.setattr(AlpacaPaperBrokerService, "list_positions", fake_list_positions)

    result = await alpaca_paper_tool.alpaca_paper_list_positions(
        account_mode="alpaca_paper"
    )

    assert "symbol_pair" not in result["positions"][0]


# --- 5. preview reports why account context is missing --------------------


@pytest.mark.asyncio
async def test_crypto_preview_context_unavailable_carries_reason(equity_only) -> None:
    result = await preview_tool.alpaca_paper_preview_order(
        symbol="BTC/USD",
        side="buy",
        type="limit",
        qty=Decimal("0.001"),
        limit_price=Decimal("60000"),
        time_in_force="gtc",
        asset_class="crypto",
        account_mode="alpaca_paper_crypto",
    )

    assert result["account_context"] is None
    assert result["would_exceed_buying_power"] is None
    assert result["account_context_reason"] == "alpaca_crypto_route_flag_off"


# --- 6. the routing itself never builds the equity service for crypto ----


def test_crypto_mode_routing_never_builds_default_equity_profile(equity_only) -> None:
    with pytest.raises(AlpacaPaperConfigurationError):
        alpaca_paper_tool._service_for_account_mode("alpaca_paper_crypto")


def test_crypto_settings_resolve_only_from_clean_credentials(clean_configured) -> None:
    resolved = AlpacaPaperSettings.from_app_settings(profile="clean")
    assert resolved.api_key == "crypto-key"
    assert resolved.expected_account_id_suffix == "ab12"


# --- 7. the reason vocabulary agrees with the config refusal --------------


@pytest.mark.parametrize(
    ("enabled", "key", "identity", "expected"),
    [
        (False, "k", "ab12", "alpaca_crypto_route_flag_off"),
        (True, None, "ab12", "alpaca_crypto_route_credentials_missing"),
        (True, "k", None, "alpaca_crypto_route_identity_missing"),
    ],
)
def test_reason_matches_config_refusal(
    monkeypatch, enabled, key, identity, expected
) -> None:
    from app.services.brokers.alpaca.config import crypto_route_unavailable_reason

    monkeypatch.setattr(settings, "alpaca_paper_crypto_enabled", enabled)
    monkeypatch.setattr(settings, "alpaca_paper_crypto_api_key", key)
    monkeypatch.setattr(
        settings,
        "alpaca_paper_crypto_api_secret",
        SecretStr("s") if key else None,
    )
    monkeypatch.setattr(
        settings, "alpaca_paper_crypto_expected_account_id_suffix", identity
    )
    monkeypatch.setattr(
        settings, "alpaca_paper_crypto_expected_account_number_suffix", "cd34"
    )

    assert crypto_route_unavailable_reason() == expected
    with pytest.raises(AlpacaPaperConfigurationError):
        AlpacaPaperSettings.from_app_settings(profile="clean")


def test_reason_is_none_when_clean_route_configured(clean_configured) -> None:
    from app.services.brokers.alpaca.config import crypto_route_unavailable_reason

    assert crypto_route_unavailable_reason() is None
