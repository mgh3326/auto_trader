from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.services.kr_signals import coin
from app.services.kr_signals.pipeline import SignalsRefused

DAY = date(2026, 12, 12)


def bar(base, day, index, *, closed=True):
    price = Decimal(100 + index)
    stamp = datetime.combine(day, time.min, UTC)
    return SimpleNamespace(
        symbol=f"KRW-{base}",
        base_asset=base,
        status="active",
        time=stamp,
        open=price,
        high=price,
        low=price,
        close=price,
        base_volume=Decimal(30 if day == DAY else 10),
        is_closed=closed,
        ingested_at=stamp + timedelta(days=1),
        first_received_at=None,
    )


@pytest.mark.asyncio
async def test_coin_session_plan_uses_utc_and_shared_rules():
    sessions = coin.session_window(DAY)
    assert sessions[0] == date(2025, 12, 12)
    assert sessions[-2:] == (date(2026, 12, 11), DAY)
    rows = [bar("BTC", day, i) for i, day in enumerate(sessions)] + [
        bar("ETH", day, i) for i, day in enumerate(sessions[-199:])
    ]
    rows += [bar("USDT", DAY, 1), bar("BTC", DAY + timedelta(days=1), 999)]
    db = AsyncMock()
    db.execute.return_value = Mock(all=Mock(return_value=rows))
    with pytest.raises(SignalsRefused, match="session_not_settled"):
        await coin.plan_session(db, DAY, today=DAY)
    db.execute.assert_not_awaited()
    plan = await coin.plan_session(db, DAY, today=DAY + timedelta(days=1))
    assert db.execute.await_args.args[1]["end"] == datetime(2026, 12, 13, tzinfo=UTC)
    assert not plan.backfilled
    assert plan.counts["universe"] == 2
    assert plan.result.undeterminable["high52"]["insufficient_history"] == ["KRW-ETH"]
    assert plan.result.undeterminable["rs"]["insufficient_history"] == ["KRW-ETH"]
    assert {(e.symbol, e.signal, e.stage) for e in plan.result.events} == {
        ("KRW-BTC", "high52", "breakout"),
        ("KRW-BTC", "vol", "breakout"),
        ("KRW-ETH", "vol", "breakout"),
    }
    assert plan.counts["rs"]["checked"] == 1


def test_coin_open_candle_does_not_count_as_coverage():
    with pytest.raises(SignalsRefused, match="collection_incomplete"):
        coin.plan_rows(
            [bar("BTC", DAY, 5, closed=False)],
            coin.session_window(DAY),
            DAY + timedelta(days=1),
        )
