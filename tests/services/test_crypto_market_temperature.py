from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import crypto_market_temperature as temperature


@pytest.mark.asyncio
async def test_synthetic_upbit_breadth_reproduces_2026_12_10_components():
    end = date(2026, 12, 10)
    sessions = [end - timedelta(days=i) for i in range(400, -1, -1)]
    basis = temperature.datetime(2026, 12, 11, tzinfo=temperature.UTC)
    rows = []
    for i in range(100):
        baseline = Decimal(100 + i * 10000)
        closes = [baseline] * len(sessions)
        if i < 3:
            closes[-250:-200] = [baseline - 20] * 50
            closes[-200:-16] = [
                baseline - 20 + Decimal(35) * j / 183 for j in range(184)
            ]
            closes[-16:-1] = [baseline + 15 - j for j in range(15)]
        elif i < 25:
            closes[-250:-1] = [baseline + 20] * 249
            closes[-16:-1] = [baseline + 15 - j for j in range(15)]
        else:
            closes[-250:-1] = [baseline + 1] * 249
        if 25 <= i < 35:
            closes[-20:-2] = [baseline - 1] * 10 + [baseline + 1] * 8
            closes[-2] = baseline - 1
        elif 35 <= i < 41:
            closes[-20:-2] = [baseline + 1] * 10 + [baseline - 1] * 8
            closes[-2] = baseline - 1
        elif i >= 41:
            closes[-20:-2] = [baseline + 1] * 9 + [baseline - 1] * 9
            closes[-2] = baseline + 1
        closes[-1] = baseline
        rows.extend(
            SimpleNamespace(
                symbol=f"KRW-C{i:03}",
                session_date=day,
                close=close,
                high=baseline * 2,
                input_basis_at=basis,
                eligible_count=100,
                target_covered_count=100,
            )
            for day, close in zip(sessions, closes, strict=True)
        )
    db = SimpleNamespace(execute=AsyncMock(return_value=rows))
    snapshot = await temperature.build_snapshot(db, end)
    assert snapshot is not None
    assert {name: snapshot[name] for name in temperature.COMPONENTS} == {
        "long_trend": 3,
        "short_trend": 10,
        "rising_share": 16,
        "near_high": 0,
        "overheat_minus_oversold": -25,
    }
    assert snapshot["composite"] == 10.8
    assert snapshot["collection_coverage"] == {
        "status": "complete",
        "eligible_markets": 100,
        "target_covered_markets": 100,
    }


def test_stablecoin_base_list_is_static_and_reused():
    assert {"USDT", "USDC", "USD1", "USDE", "USDS"} <= temperature.STABLECOIN_EXCLUSIONS


@pytest.mark.asyncio
async def test_snapshot_refuses_partial_active_market_coverage(monkeypatch):
    target = date.today() - timedelta(days=1)
    basis = temperature.datetime.now(temperature.UTC)
    row = SimpleNamespace(
        symbol="KRW-BTC",
        session_date=target,
        close=Decimal("100"),
        high=Decimal("110"),
        input_basis_at=basis,
        eligible_count=2,
        target_covered_count=1,
    )
    missing = SimpleNamespace(
        symbol="KRW-ETH",
        session_date=None,
        close=None,
        high=None,
        input_basis_at=basis,
        eligible_count=2,
        target_covered_count=1,
    )
    db = SimpleNamespace(execute=AsyncMock(return_value=[row, missing]))
    snapshot = await temperature.build_snapshot(db, target)
    assert snapshot is None
