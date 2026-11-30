"""hk 7464 — level-plan read API gating and payload."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.core.db import get_db
from app.middleware.auth import AuthMiddleware
from app.routers.level_plans import router
from app.services.level_plans import service

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

PATH = "/trading/api/level-plans"
HEADER = "X-Level-Plans-Token"
TOKEN = "level-plan-secret"


class _FakeSession:
    """The read service is stubbed; the session only proves no DB use."""

    def __init__(self) -> None:
        self.executed = 0

    async def execute(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover
        self.executed += 1
        raise AssertionError("read service must be stubbed")


def _build_app(db: Any) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    app.add_middleware(AuthMiddleware)
    app.dependency_overrides[get_db] = lambda: db
    return app


async def _get(db: Any, *, headers: dict[str, str] | None, params: dict | None = None):
    app = _build_app(db)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as client:
        return await client.get(
            PATH, headers=headers or {}, params=params or {"market": "kr"}
        )


@pytest.fixture(autouse=True)
def armed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "LEVEL_PLANS_ENABLED", True, raising=False)
    monkeypatch.setattr(settings, "LEVEL_PLANS_TOKEN", TOKEN, raising=False)
    monkeypatch.setattr(settings, "LEVEL_PLANS_TOKEN_HEADER", HEADER, raising=False)


async def test_gate_off_answers_404_before_the_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "LEVEL_PLANS_ENABLED", False, raising=False)
    db = _FakeSession()
    reply = await _get(db, headers={HEADER: TOKEN})
    assert reply.status_code == 404
    assert db.executed == 0


async def test_unset_token_is_403(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "LEVEL_PLANS_TOKEN", "", raising=False)
    reply = await _get(_FakeSession(), headers={HEADER: "whatever"})
    assert reply.status_code == 403


async def test_wrong_token_is_401_and_the_db_is_untouched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _FakeSession()
    reply = await _get(db, headers={HEADER: "nope"})
    assert reply.status_code == 401
    assert db.executed == 0


async def test_no_batch_is_reported_not_invented(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def read_current(db, market, *, state=None, symbol=None):
        return None

    monkeypatch.setattr(service, "read_current", read_current)
    reply = await _get(_FakeSession(), headers={HEADER: TOKEN})
    assert reply.status_code == 200
    assert reply.json() == {"success": False, "error": "no_batch", "market": "kr"}


async def test_current_plans_are_returned_with_exact_decimal_strings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "market": "kr",
        "generated_at": "2026-11-27T00:30:00+00:00",
        "cutoff_at": "2026-11-27T00:30:00+00:00",
        "session_date": "2026-11-27",
        "rules_version": "level-plan-v1",
        "params": {"top_n": 20, "watchlist_state": "present"},
        "watchlist_state": "present",
        "warnings": [],
        "plan_count": 1,
        "plans": [
            {
                "symbol": "005930",
                "plan_version": 2,
                "state": "active",
                "reason_code": None,
                "rationale_codes": ["atr_stop", "support_invalidation"],
                "quote_currency": "KRW",
                "buy_limit_price": "118000",
                "buy_max_price": "120000",
                "quantity": "12",
                "notional": "1416000",
                "sell_target_price": "128800",
                "stop_price": "114500",
                "invalidation_price": "112000",
                "valid_until": "2026-12-04T23:59:00+09:00",
                "budget": "1416000",
                "budget_source": "watchlist",
                "data_cutoff": "2026-11-27T00:30:00+00:00",
                "last_bar_at": "2026-11-26T23:59:00+00:00",
                "mock_only": False,
                "atr": "2400",
                "support_price": "116000",
                "resistance_price": "128000",
                "reason_detail": None,
                "input_sha256": "0" * 64,
            }
        ],
    }
    seen: dict[str, Any] = {}

    async def read_current(db, market, *, state=None, symbol=None):
        seen.update({"market": market, "state": state, "symbol": symbol})
        return payload

    monkeypatch.setattr(service, "read_current", read_current)
    reply = await _get(
        _FakeSession(),
        headers={HEADER: TOKEN},
        params={"market": "kr", "state": "active", "symbol": "005930"},
    )
    assert reply.status_code == 200
    body = reply.json()
    assert body["plans"][0]["buy_limit_price"] == "118000"
    assert body["plans"][0]["valid_until"] == "2026-12-04T23:59:00+09:00"
    assert seen == {"market": "kr", "state": "active", "symbol": "005930"}


async def test_the_route_markets_match_the_vocabulary() -> None:
    from typing import get_args

    from app.routers.level_plans import PlanMarket
    from app.services.level_plans.vocabulary import MARKETS

    assert set(get_args(PlanMarket)) == set(MARKETS)


async def test_unknown_market_is_a_422() -> None:
    reply = await _get(
        _FakeSession(), headers={HEADER: TOKEN}, params={"market": "forex"}
    )
    assert reply.status_code == 422
