from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.core.db import get_db
from app.middleware.auth import AuthMiddleware
from app.routers.tradingview_alerts import router
from app.schemas.tradingview_alert import TradingViewAlertPayload

_PATH = "/trading/api/tradingview/alerts"
_BODY = {
    "token": "secret",
    "signal_id": "tv-btc-20261101-00-buy",
    "strategy": "TREND-TSMOM",
    "strategy_version": "v1",
    "symbol": "BINANCE:BTCUSDT.P",
    "timeframe": "240",
    "bar_close": "1793491200000",
    "side": "1",
    "price": "100000.25",
    "alert_fired_at": "2026-11-01T00:00:03Z",
}


def _app(*, db_calls: list[int]) -> FastAPI:
    app = FastAPI()
    app.include_router(router)

    async def fake_db():
        db_calls.append(1)
        yield object()

    app.dependency_overrides[get_db] = fake_db
    app.add_middleware(AuthMiddleware)
    return app


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        settings, "TRADINGVIEW_ALERT_INGEST_ENABLED", "true", raising=False
    )
    monkeypatch.setattr(
        settings, "TRADINGVIEW_ALERT_INGEST_TOKEN", "secret", raising=False
    )


@pytest.mark.asyncio
async def test_disabled_returns_404_before_db(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        settings, "TRADINGVIEW_ALERT_INGEST_ENABLED", "True", raising=False
    )
    calls: list[int] = []
    async with AsyncClient(
        transport=ASGITransport(app=_app(db_calls=calls)), base_url="https://test"
    ) as client:
        response = await client.post(_PATH, json=_BODY)
    assert response.status_code == 404
    assert calls == []


@pytest.mark.asyncio
async def test_missing_and_wrong_body_token_fail_before_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []
    app = _app(db_calls=calls)
    monkeypatch.setattr(settings, "TRADINGVIEW_ALERT_INGEST_TOKEN", "", raising=False)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as client:
        missing = await client.post(_PATH, json=_BODY)
        monkeypatch.setattr(
            settings, "TRADINGVIEW_ALERT_INGEST_TOKEN", "secret", raising=False
        )
        wrong = await client.post(_PATH, json={**_BODY, "token": "nope"})
    assert missing.status_code == 403
    assert wrong.status_code == 401
    assert calls == []


@pytest.mark.asyncio
async def test_body_cap_and_closed_schema_fail_before_db() -> None:
    calls: list[int] = []
    async with AsyncClient(
        transport=ASGITransport(app=_app(db_calls=calls)), base_url="https://test"
    ) as client:
        oversized = await client.post(_PATH, content=b" " * 4097)
        unknown = await client.post(_PATH, json={**_BODY, "unexpected": True})
    assert oversized.status_code == 413
    assert unknown.status_code == 422
    assert calls == [1]


@pytest.mark.asyncio
async def test_malformed_unicode_and_deep_json_are_auth_failures() -> None:
    calls: list[int] = []
    deep_json = (
        b'{"token":"secret","unknown":' + b"[" * 1200 + b"0" + b"]" * 1200 + b"}"
    )
    surrogate_json = b'{"token":"\\ud800"}'
    async with AsyncClient(
        transport=ASGITransport(app=_app(db_calls=calls)), base_url="https://test"
    ) as client:
        deep = await client.post(_PATH, content=deep_json)
        surrogate = await client.post(_PATH, content=surrogate_json)
    assert deep.status_code in {401, 422}
    assert surrogate.status_code == 401
    assert calls == [1]


@pytest.mark.asyncio
async def test_insert_and_duplicate_response_never_expose_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.routers import tradingview_alerts

    outcomes = iter(
        [
            (True, datetime(2026, 11, 1, tzinfo=UTC)),
            (False, None),
        ]
    )

    async def insert_alert(_db: object, payload: TradingViewAlertPayload):
        assert payload.token == "secret"
        return next(outcomes)

    monkeypatch.setattr(
        tradingview_alerts.tradingview_alerts, "insert_alert", insert_alert
    )
    calls: list[int] = []
    async with AsyncClient(
        transport=ASGITransport(app=_app(db_calls=calls)), base_url="https://test"
    ) as client:
        first = await client.post(_PATH, json=_BODY)
        duplicate = await client.post(_PATH, json=_BODY)
    assert first.status_code == duplicate.status_code == 200
    assert first.json()["status"] == "inserted"
    assert duplicate.json()["status"] == "already_present"
    assert duplicate.json()["duplicate_count"] == 1
    assert "token" not in first.text + duplicate.text


@pytest.mark.asyncio
async def test_duplicate_service_result_stays_already_present() -> None:
    from app.services.tradingview_alerts import insert_alert

    duplicate_received_at = datetime(2026, 11, 1, 0, 0, 5, tzinfo=UTC)

    class Result:
        def __init__(self, value: datetime | None):
            self.value = value

        def scalar_one_or_none(self) -> datetime | None:
            return self.value

        def scalar_one(self) -> datetime:
            assert self.value is not None
            return self.value

    class Session:
        def __init__(self) -> None:
            self.calls = 0
            self.committed = False

        async def execute(self, _statement: object) -> Result:
            self.calls += 1
            return Result(None if self.calls == 1 else duplicate_received_at)

        async def commit(self) -> None:
            self.committed = True

    session = Session()
    inserted, received_at = await insert_alert(
        session, TradingViewAlertPayload.model_validate_json(json.dumps(_BODY))
    )
    assert inserted is False
    assert received_at == duplicate_received_at
    assert session.calls == 2
    assert session.committed is True


def test_tradingview_fixed_point_plot_values_normalize_without_numeric_rounding() -> (
    None
):
    payload = TradingViewAlertPayload.model_validate_json(
        json.dumps(
            {
                **_BODY,
                "bar_close": "1793491200000.00",
                "side": "1.00",
                "price": "1.000000000001",
            }
        )
    )
    assert payload.bar_close == datetime(2026, 11, 1, tzinfo=UTC)
    assert payload.side == "BUY"
    # This price cannot fit the storage scale and must be refused rather than
    # rounded to zero by PostgreSQL NUMERIC(28, 12).
    with pytest.raises(ValueError):
        TradingViewAlertPayload.model_validate_json(
            json.dumps({**_BODY, "price": "0.0000000000001"})
        )
    with pytest.raises(ValueError):
        TradingViewAlertPayload.model_validate_json(
            json.dumps(
                {
                    **_BODY,
                    "price": "1234567890123456.1234567890123",
                }
            )
        )
