"""hk 8568: stored KRX daily bars take the official OHLC, without a database.

The fake session answers the two statements the repository sends: the difference
read and the revision-logged change. Their behaviour on PostgreSQL is covered by
``tests/services/daily_candles/test_daily_candle_receipts_db.py`` in CI.
"""

from __future__ import annotations

import argparse
import inspect
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.daily_candles.repository import (
    DailyCandlesRepository,
    OfficialReconcileResult,
)
from app.services.daily_candles.sync_service import (
    DailyCandleSyncService,
)
from scripts import collect_krx_official_daily as cli

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

SESSION = date(2026, 12, 4)
BAR_TIME = datetime(2026, 12, 4, tzinfo=UTC)
PRICES = ("open", "high", "low", "close")


def _prices(*values: int) -> dict[str, Decimal]:
    return dict(zip(PRICES, map(Decimal, values), strict=True))


def _stored(**prices: Decimal) -> dict[str, Any]:
    return {
        **_prices(189_000, 191_500, 187_900, 190_900),
        "volume": Decimal("1000"),
        "value": Decimal("190900000"),
        "source": "kis",
        **prices,
    }


class _Store:
    """In-memory ``kr_candles_1d`` + ``krx_official_daily`` behind a session."""

    def __init__(
        self,
        *,
        bars: dict[tuple[str, date], dict[str, Any]],
        official: dict[tuple[str, date], dict[str, Decimal]],
    ) -> None:
        self.bars = bars
        self.official = official
        self.revisions: list[dict[str, Any]] = []
        self.statements: list[str] = []
        self.commit = AsyncMock()
        self.rollback = AsyncMock()

    async def execute(self, statement: Any, params: Any) -> Any:
        sql = " ".join(str(statement).split())
        self.statements.append(sql)
        if sql.startswith("SELECT c.time"):
            return self._differences(params)
        assert "INSERT INTO public.kr_candles_1d_revisions" in sql
        assert "t.open = CAST(:open AS numeric)" in sql
        for entry in params:
            self._change(entry)
        return SimpleNamespace(rowcount=-1)

    def _differences(self, params: dict[str, Any]) -> Any:
        rows = []
        for (symbol, day), official in self.official.items():
            bar = self.bars.get((symbol, day))
            if bar is None or not params["start"] <= day <= params["end"]:
                continue
            traded = all(official[name] > 0 for name in PRICES)
            if bar["close"] == official["close"] and not (
                traded and any(bar[n] != official[n] for n in PRICES)
            ):
                continue
            rows.append(
                {
                    "time": datetime.combine(day, datetime.min.time(), UTC),
                    "symbol": symbol,
                    "stored_open": bar["open"],
                    **{f"{name}_price": official[name] for name in PRICES},
                }
            )
        return SimpleNamespace(
            mappings=lambda: SimpleNamespace(all=lambda: rows),
        )

    def _change(self, entry: dict[str, Any]) -> None:
        bar = self.bars[(entry["symbol"], entry["time"].date())]
        if bar["open"] != entry["open"] or all(bar[n] == entry[n] for n in PRICES):
            return
        self.revisions.append(
            {
                "symbol": entry["symbol"],
                "kind": "change",
                "batch_id": entry["batch_id"],
                **{f"prev_{n}": bar[n] for n in PRICES},
                **{f"new_{n}": entry[n] for n in PRICES},
            }
        )
        bar.update({n: entry[n] for n in PRICES})


def _samsung() -> _Store:
    return _Store(
        bars={("005930", SESSION): _stored()},
        official={("005930", SESSION): _prices(189_000, 191_000, 187_900, 188_800)},
    )


async def _reconcile(store: _Store) -> OfficialReconcileResult:
    repository = DailyCandlesRepository(session=store, batch_id="batch")
    return await repository.reconcile_kr_with_official(start=SESSION, end=SESSION)


async def test_the_official_close_replaces_the_stored_one_with_one_revision() -> None:
    store = _samsung()

    assert await _reconcile(store) == OfficialReconcileResult(1, 0)

    bar = store.bars[("005930", SESSION)]
    assert (bar["close"], bar["high"]) == (Decimal(188_800), Decimal(191_000))
    # Only prices move.
    assert (bar["volume"], bar["value"], bar["source"]) == (
        Decimal("1000"),
        Decimal("190900000"),
        "kis",
    )
    (revision,) = store.revisions
    assert revision["kind"] == "change"
    assert revision["prev_close"] == Decimal(190_900)
    assert revision["new_close"] == Decimal(188_800)
    assert revision["batch_id"] == "krx-official-batch"


async def test_a_second_reconcile_writes_nothing() -> None:
    store = _samsung()
    await _reconcile(store)
    store.statements.clear()

    assert await _reconcile(store) == OfficialReconcileResult(0, 0)

    assert len(store.revisions) == 1
    assert [sql.split()[0] for sql in store.statements] == ["SELECT"]


async def test_a_session_without_an_official_row_writes_nothing() -> None:
    store = _Store(bars={("005930", SESSION): _stored()}, official={})

    assert await _reconcile(store) == OfficialReconcileResult(0, 0)

    assert store.bars[("005930", SESSION)]["close"] == Decimal(190_900)
    assert store.revisions == []
    assert [sql.split()[0] for sql in store.statements] == ["SELECT"]


async def test_an_official_row_without_a_stored_bar_creates_no_bar() -> None:
    store = _Store(bars={}, official=_samsung().official)

    assert await _reconcile(store) == OfficialReconcileResult(0, 0)

    assert store.bars == {}


@pytest.mark.parametrize(
    "official",
    [
        # A later split re-adjusted the stored bar: the raw official open differs.
        _prices(378_000, 382_000, 375_800, 377_600),
        # No regular-session trade: the exchange reports open/high/low as zero.
        _prices(0, 0, 0, 188_800),
    ],
)
async def test_a_bar_the_official_open_cannot_vouch_for_is_left_alone(
    official: dict[str, Decimal],
) -> None:
    store = _Store(
        bars={("005930", SESSION): _stored()},
        official={("005930", SESSION): official},
    )

    assert await _reconcile(store) == OfficialReconcileResult(0, 1)

    assert store.bars[("005930", SESSION)] == _stored()
    assert store.revisions == []


async def test_the_write_goes_through_the_repository_and_never_inserts_a_bar() -> None:
    store = _samsung()
    await _reconcile(store)

    writes = [sql for sql in store.statements if not sql.startswith("SELECT c.time")]
    (write,) = writes
    assert "INSERT INTO public.kr_candles_1d (" not in write
    assert "UPDATE public.kr_candles_1d AS c SET open = " in write
    # The callers hold no SQL of their own for the candle tables.
    for caller in (cli, inspect.getmodule(DailyCandleSyncService)):
        source = inspect.getsource(caller)
        assert "UPDATE public.kr_candles_1d" not in source
        assert "INSERT INTO public.kr_candles_1d" not in source


def _service(repository: Any) -> DailyCandleSyncService:
    service = DailyCandleSyncService(
        repository=repository,
        kis_kr_fetcher=AsyncMock(),
        kis_us_fetcher=AsyncMock(),
        yahoo_us_fetcher=AsyncMock(),
        upbit_crypto_fetcher=AsyncMock(),
        kst_today=lambda: date(2026, 12, 7),
    )
    service._resolve_universe = AsyncMock(return_value=[])
    return service


async def test_the_kr_sync_reconciles_the_recent_settled_sessions() -> None:
    repository = MagicMock()
    repository.session.commit = AsyncMock()
    repository.reconcile_kr_with_official = AsyncMock(
        return_value=OfficialReconcileResult(corrected=2, left_unverified=1)
    )

    result = await _service(repository).sync_market_universe(
        market="kr", horizon_bars=10
    )

    repository.reconcile_kr_with_official.assert_awaited_once_with(
        start=date(2026, 11, 16), end=date(2026, 12, 6)
    )
    repository.session.commit.assert_awaited_once()
    assert result["official_reconcile"] == {"corrected": 2, "left_unverified": 1}


async def test_the_crypto_sync_does_not_reconcile() -> None:
    repository = MagicMock()
    repository.reconcile_kr_with_official = AsyncMock()

    result = await _service(repository).sync_market_universe(
        market="crypto", horizon_bars=10
    )

    repository.reconcile_kr_with_official.assert_not_awaited()
    assert "official_reconcile" not in result


@pytest.mark.parametrize(
    ("status", "reconciled"), [("ok", 1), ("not_published_yet", 0)]
)
async def test_the_collector_reconciles_only_after_official_rows_landed(
    monkeypatch: pytest.MonkeyPatch, status: str, reconciled: int
) -> None:
    store = _samsung()
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=store)
    context.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setenv(cli.KEY_ENV, "synthetic-key")
    monkeypatch.setattr("app.core.db.AsyncSessionLocal", lambda: context)
    monkeypatch.setattr(
        cli,
        "collect_official_daily",
        AsyncMock(return_value={"status": status, "error_code": None, "exit_code": 4}),
    )

    monkeypatch.setattr(
        "app.services.daily_indicators.refresh_daily_indicators",
        AsyncMock(return_value=0),
    )

    await cli.run(
        argparse.Namespace(date=SESSION, commit=True, markets=("kospi", "kosdaq"))
    )

    assert len(store.revisions) == reconciled
    assert store.commit.await_count == reconciled
