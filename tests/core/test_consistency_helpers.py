"""Shared market inference, calendar dates and alias policy (hk 10996)."""

from __future__ import annotations

import datetime as dt
import tomllib
from pathlib import Path

import pytest

import app.core.timezone as tz
from app.core.portfolio_links import normalize_position_market_type
from app.core.symbol import looks_like_kr_equity_code
from app.mcp_server.tooling import account_routing_tools, orders_toss_variants
from app.mcp_server.tooling.earnings_context import normalize_earnings_market
from app.mcp_server.tooling.fundamentals._financials import (
    _resolve_earnings_calendar_market,
)
from app.services import current_orders_service, fill_notification
from app.services.order_proposals import loss_cut_approval

KR_CODES = ["005930", "00680K", "0256C0", " 0256c0 "]
NOT_KR = ["GOOGLE", "A12345", "BRK.B", "KRW-BTC", "AAPL", "05930", "0059300", ""]


@pytest.mark.parametrize("code", KR_CODES)
def test_kr_codes_are_recognised(code: str) -> None:
    assert looks_like_kr_equity_code(code)


@pytest.mark.parametrize("code", [*NOT_KR, None, 5930])
def test_other_symbols_are_not_kr(code: object) -> None:
    assert not looks_like_kr_equity_code(code)


@pytest.mark.parametrize(
    ("symbol", "expected"),
    [("005930", "kr"), ("0256C0", "kr"), ("AAPL", "us"), ("GOOGLE", "us")],
)
def test_order_surfaces_infer_the_same_market(symbol: str, expected: str) -> None:
    assert orders_toss_variants._infer_market(symbol, None) == expected
    assert current_orders_service._toss_market(symbol) == expected
    assert loss_cut_approval._infer_market(symbol) == expected
    assert account_routing_tools._normalize_market(None, symbol) == expected
    assert _resolve_earnings_calendar_market(symbol, None) == expected
    assert fill_notification._looks_like_kr_symbol(symbol) is (expected == "kr")


@pytest.mark.parametrize(
    ("utc", "kst", "us"),
    [
        # 00:30 KST: the UTC host is still on the previous date.
        ("2026-12-25T15:30", "2026-12-26", "2026-12-25"),
        ("2026-12-26T00:30", "2026-12-26", "2026-12-25"),
        ("2026-12-26T14:59", "2026-12-26", "2026-12-26"),
        # 04:30 UTC is 00:30 EDT but 23:30 EST the day before.
        ("2026-07-02T04:30", "2026-07-02", "2026-07-02"),
        ("2026-12-02T04:30", "2026-12-02", "2026-12-01"),
    ],
)
def test_today_follows_the_market_not_the_host(
    monkeypatch: pytest.MonkeyPatch, utc: str, kst: str, us: str
) -> None:
    instant = dt.datetime.fromisoformat(utc).replace(tzinfo=dt.UTC)

    class _Frozen(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz)

    monkeypatch.setattr(tz, "datetime", _Frozen)
    assert tz.today_kst().isoformat() == kst
    assert tz.today_us().isoformat() == us


def test_position_links_keep_their_extra_btc_spelling() -> None:
    assert normalize_position_market_type("BTC") == "crypto"
    assert normalize_position_market_type("kospi") == "kr"
    assert normalize_position_market_type("nasdaq") == "us"
    assert normalize_position_market_type("nowhere") is None


def test_earnings_market_has_no_crypto() -> None:
    assert normalize_earnings_market("kospi") == "kr"
    assert normalize_earnings_market("nasdaq") == "us"
    assert normalize_earnings_market("crypto") is None


def test_host_timezone_lint_guard_stays_on_for_app_code() -> None:
    root = Path(__file__).resolve().parents[2]
    lint = tomllib.loads((root / "pyproject.toml").read_text())["tool"]["ruff"]["lint"]
    codes = {"DTZ002", "DTZ003", "DTZ005", "DTZ011"}
    assert codes <= set(lint["select"])
    for pattern, ignored in lint["per-file-ignores"].items():
        if codes & set(ignored):
            assert pattern.split("/")[0] in {"tests", "backtest", "research"}
