"""hk 7464 — build_level_plans CLI: exit codes and the commit path."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from app.services.level_plans import producer, rules
from scripts import build_level_plans

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

NOW = datetime(2026, 11, 27, 0, 30, tzinfo=UTC)


class _Session:
    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    def begin(self) -> _Session:  # db.begin()
        return self


class _Factory(_Session):
    def __call__(self) -> _Session:
        return _Session()


def _batch(market: str = "kr") -> producer.MarketPlans:
    plan = rules.build_plan(
        rules.PlanRequest(
            market="kr",
            symbol="005930",
            bars=tuple(
                rules.Bar(
                    time=NOW - timedelta(days=40 - index),
                    open=Decimal("100") + Decimal(index) / Decimal("2"),
                    high=Decimal("100.6") + Decimal(index) / Decimal("2"),
                    low=Decimal("99.4") + Decimal(index) / Decimal("2"),
                    close=Decimal("100") + Decimal(index) / Decimal("2"),
                )
                for index in range(40)
            ),
            cutoff=NOW,
            observed_at=NOW,
            expires_at=datetime(2026, 12, 4, 14, 59, tzinfo=UTC),
        )
    )
    return producer.MarketPlans(
        market=market,
        observed_at=NOW,
        cutoff_at=NOW,
        session_date=date(2026, 11, 27),
        rules_version="level-plan-v1",
        params={"top_n": 20},
        watchlist_state="absent",
        warnings=(),
        plans=(plan,),
        inputs={"005930": {}},
    )


@pytest.mark.parametrize("value", ["kr,bogus", "bogus"])
async def test_unknown_market_refuses(value: str) -> None:
    with pytest.raises(ValueError):
        build_level_plans._markets(value)


async def test_invalid_top_n_is_a_refusal() -> None:
    args = build_level_plans.parse_args(["--top-n", "0", "--markets", "kr"])
    code, report = await build_level_plans.run(
        args, session_factory=_Factory(), now=NOW
    )
    assert code == 2
    assert report["reason"] == "invalid_top_n"


async def test_dry_run_prints_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def build_market(db, market, **kwargs):
        return _batch(market)

    async def insert_batch(db, batch):
        raise AssertionError("dry run must not write")

    monkeypatch.setattr(producer, "build_market", build_market)
    monkeypatch.setattr("app.services.level_plans.store.insert_batch", insert_batch)
    args = build_level_plans.parse_args(["--markets", "kr"])
    code, report = await build_level_plans.run(
        args, session_factory=_Factory(), now=NOW, top_n=20
    )
    assert code == 0
    assert report["status"] == "built"
    assert report["markets"]["kr"]["plans"][0]["symbol"] == "005930"
    assert "stored_batches" not in report


async def test_commit_stores_one_batch_per_market(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored: dict[str, int] = {}

    async def build_market(db, market, **kwargs):
        return _batch(market)

    async def insert_batch(db, batch):
        stored[batch.market] = len(stored) + 1
        return stored[batch.market]

    monkeypatch.setattr(producer, "build_market", build_market)
    monkeypatch.setattr("app.services.level_plans.store.insert_batch", insert_batch)
    args = build_level_plans.parse_args(["--markets", "kr,upbit", "--commit"])
    code, report = await build_level_plans.run(
        args, session_factory=_Factory(), now=NOW, top_n=20
    )
    assert code == 0
    assert report["status"] == "stored"
    assert set(report["stored_batches"]) == {"kr", "upbit"}


async def test_a_market_failure_still_builds_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def build_market(db, market, **kwargs):
        if market == "kr":
            raise RuntimeError("boom")
        return _batch(market)

    monkeypatch.setattr(producer, "build_market", build_market)
    args = build_level_plans.parse_args(["--markets", "kr,upbit"])
    code, report = await build_level_plans.run(
        args, session_factory=_Factory(), now=NOW, top_n=20
    )
    assert code == 1
    assert report["failures"] == {"kr": "RuntimeError"}
    assert "upbit" in report["markets"]
