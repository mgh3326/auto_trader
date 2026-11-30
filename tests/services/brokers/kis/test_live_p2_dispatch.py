from unittest.mock import AsyncMock

import pytest

from app.services.kis_live_p2_dispatch import (
    GATE,
    PilotDispatch,
    current_pilot_dispatch,
    pilot_dispatch,
)


def test_dispatch_accepts_the_shared_price_cap(monkeypatch):
    monkeypatch.setenv(GATE, "true")
    dispatch = PilotDispatch(
        "005930", "buy", 1_500_000, AsyncMock(), account_ref="a" * 64
    )

    with pilot_dispatch(dispatch, confirm=True):
        authorized = current_pilot_dispatch(
            symbol="005930",
            side="buy",
            quantity=1,
            price=1_500_000,
            is_mock=False,
            account_ref="a" * 64,
        )

    assert authorized is dispatch


def test_dispatch_rejects_prices_above_the_shared_cap(monkeypatch):
    monkeypatch.setenv(GATE, "true")
    dispatch = PilotDispatch(
        "005930", "buy", 1_500_001, AsyncMock(), account_ref="a" * 64
    )

    with pilot_dispatch(dispatch, confirm=True):
        with pytest.raises(PermissionError, match="does not match"):
            current_pilot_dispatch(
                symbol="005930",
                side="buy",
                quantity=1,
                price=1_500_001,
                is_mock=False,
                account_ref="a" * 64,
            )
