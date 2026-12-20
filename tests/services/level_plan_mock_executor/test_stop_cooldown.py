"""Journal attribution and fill timing for the cross-version entry cooldown."""

from datetime import timedelta

import pytest

from app.services.level_plan_mock_executor.journal import (
    leg_intent,
    stop_cooldown_until,
)

from .helpers import NOW, D, FakeRecorder, plan

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_stop_cooldown_scope_and_first_proven_fill():
    recorder = FakeRecorder()
    venue = "alpaca_paper"
    account = "paper-A"
    origin = plan()

    async def stop(seq, quantity, stamp, *, broker_time=None, origin=origin):
        row = await recorder.record(
            leg_intent(
                venue=venue,
                account_ref=account,
                plan=origin,
                leg="stop",
                seq=seq,
                side="sell",
                qty=D("2"),
                price=D("95"),
                recorded_at=NOW,
                arm="full_score",
            )
        )
        row.meta.update(filled_qty=quantity, fill_observed_at=stamp.isoformat())
        if broker_time is not None:
            row.meta["filled_at"] = broker_time.isoformat()

    await stop(0, "0", NOW - timedelta(hours=2))
    await stop(1, "1", NOW + timedelta(minutes=2), broker_time=NOW)
    await stop(2, "1", NOW + timedelta(hours=1))
    await stop(0, "2", NOW - timedelta(hours=1), origin=plan(plan_id=10, version=3))

    scope = {
        "venue": venue,
        "account_ref": account,
        "strategy_id": "level_plan.v1.full_score",
        "symbol": origin.symbol,
    }
    rows = list(recorder.rows.values())
    assert stop_cooldown_until(rows, **scope) == NOW + timedelta(hours=24)
    for key, other in {
        "venue": "binance_spot_demo",
        "account_ref": "paper-B",
        "strategy_id": "level_plan.v1.price_only",
        "symbol": "BTCUSDT",
    }.items():
        assert stop_cooldown_until(rows, **{**scope, key: other}) is None
