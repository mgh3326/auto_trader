"""hk 7464 — producer assembly with stubbed readers (no database)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.candidate_scoring.inputs import HeldAccount
from app.services.kr_session_replay import reader
from app.services.kr_session_replay.segments import at_kst
from app.services.level_plans import producer, readers, scoring, store
from app.services.level_plans.rules import Bar, DailyPlanBound, WatchlistBound
from tests.services.kr_session_replay.fixtures import (
    DAY,
    DECISION,
    OFFICIAL_000660,
    daily_history,
    minutes_000660,
)
from tests.services.level_plans.test_held import _peak_bars

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

NOW = datetime(2026, 11, 27, 0, 30, tzinfo=UTC)
HELD_REF = "kis:0123456789abcdef"
HELD_AT = NOW - timedelta(hours=2)
#: The run's own holdings state for one good account (hk 8024): the stored account
#: state carries the snapshot instant the quantities must match.
GOOD_STATES = {
    "sell": {
        "state": "ranked",
        "reason": None,
        "holdings_accounts": {
            HELD_REF: {"state": "ok", "last_good_snapshot_at": HELD_AT.isoformat()}
        },
    }
}
SESSION = date(2026, 11, 27)
EXPIRY = datetime(2026, 12, 4, 14, 59, tzinfo=UTC)


def _bars() -> tuple[Bar, ...]:
    return tuple(
        Bar(
            time=NOW - timedelta(days=40 - index),
            open=Decimal("100") + Decimal(index) / Decimal("2"),
            high=Decimal("100.6") + Decimal(index) / Decimal("2"),
            low=Decimal("99.4") + Decimal(index) / Decimal("2"),
            close=Decimal("100") + Decimal(index) / Decimal("2"),
            volume=Decimal("100000000"),
        )
        for index in range(40)
    )


def _patch(monkeypatch: pytest.MonkeyPatch, **overrides) -> None:
    async def session_date_for(market: str, cutoff: datetime) -> date:
        return SESSION

    async def valid_until_for(market: str, session: date, cutoff: datetime) -> datetime:
        return EXPIRY

    async def watchlist_bounds(db, market: str):
        return None

    async def candidates_for(db, market: str, **kwargs):
        return ["005930"]

    async def bars_for(db, market: str, symbols, *, cutoff):
        return {symbol: _bars() for symbol in symbols}

    async def halted_symbols(db, symbols):
        return set()

    async def non_price_inputs(
        db, market, symbols, *, cutoff, session_date, closes=None
    ):
        return {}

    async def daily_plan_bounds(db, session_date, symbols):
        return {}

    async def exchange_rate(now):
        return Decimal("1500"), "toss", now

    async def held_accounts(db, market, cutoff):
        return [
            HeldAccount(
                ref=HELD_REF,
                observed_at=HELD_AT,
                complete=True,
                quantities={"068270": Decimal("120")},
            )
        ]

    async def sell_reservations(db, market, cutoff):
        return readers.SellReservations(True, None, {"068270": Decimal("20")})

    async def live_strategy_ids(db, market: str):
        return frozenset()

    for name, function in {
        "session_date_for": session_date_for,
        "valid_until_for": valid_until_for,
        "watchlist_bounds": watchlist_bounds,
        "candidates_for": candidates_for,
        "bars_for": bars_for,
        "halted_symbols": halted_symbols,
        "non_price_inputs": non_price_inputs,
        "daily_plan_bounds": daily_plan_bounds,
        "exchange_rate": exchange_rate,
        "held_accounts": held_accounts,
        "sell_reservations": sell_reservations,
        "live_strategy_ids": live_strategy_ids,
    }.items():
        monkeypatch.setattr(
            producer.readers, name, overrides.get(name, function), raising=True
        )


async def test_registry_absent_makes_every_plan_mock_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch(monkeypatch)
    batch = await producer.build_market(None, "kr", top_n=20, now=NOW)

    assert batch.watchlist_state == "absent"
    assert "registry_absent" in batch.warnings
    plan = batch.plans[0]
    assert plan.state == "active"
    # Without an operator watchlist row there is no live-eligible symbol.
    assert plan.mock_only is True
    assert "mock_unlisted_candidate" in plan.rationale_codes
    assert plan.budget_source == "default"
    assert batch.inputs["005930"]["bars"]["count"] == 40
    assert batch.inputs["005930"]["watchlist"] is None


async def test_listed_symbol_uses_the_watchlist_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bound = WatchlistBound(
        market="kr",
        symbol="005930",
        budget_krw=Decimal("600000"),
        allowed_side="both",
    )

    async def watchlist_bounds(db, market: str):
        return {"005930": bound}

    _patch(monkeypatch, watchlist_bounds=watchlist_bounds)
    batch = await producer.build_market(None, "kr", top_n=20, now=NOW)

    plan = batch.plans[0]
    assert batch.watchlist_state == "present"
    assert plan.budget_source == "watchlist"
    assert plan.mock_only is False
    assert batch.inputs["005930"]["watchlist"]["budget_krw"] == "600000"


async def test_unlisted_candidate_is_marked_mock_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = WatchlistBound(
        market="kr",
        symbol="000660",
        budget_krw=Decimal("600000"),
        allowed_side="both",
    )

    async def watchlist_bounds(db, market: str):
        return {"000660": other}

    _patch(monkeypatch, watchlist_bounds=watchlist_bounds)
    batch = await producer.build_market(None, "kr", top_n=20, now=NOW)

    plan = batch.plans[0]
    assert plan.mock_only is True
    assert "mock_unlisted_candidate" in plan.rationale_codes


async def test_a_malformed_candidate_symbol_is_skipped_not_fatal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def candidates_for(db, market: str, **kwargs):
        return ["005930", "bad-symbol"]

    _patch(monkeypatch, candidates_for=candidates_for)
    batch = await producer.build_market(None, "kr", top_n=20, now=NOW)

    assert [plan.symbol for plan in batch.plans] == ["005930"]
    assert "invalid_symbols_skipped" in batch.warnings


async def test_us_watchlist_budget_is_converted_with_the_stored_rate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bound = WatchlistBound(
        market="us_day",
        symbol="AAPL",
        budget_krw=Decimal("1500000"),
        allowed_side="both",
    )

    async def watchlist_bounds(db, market: str):
        return {"AAPL": bound}

    async def candidates_for(db, market: str, **kwargs):
        return ["AAPL"]

    _patch(
        monkeypatch,
        watchlist_bounds=watchlist_bounds,
        candidates_for=candidates_for,
    )
    batch = await producer.build_market(None, "us_day", top_n=20, now=NOW)

    plan = batch.plans[0]
    assert "fx_converted_budget" in batch.warnings
    assert plan.quote_currency == "USD"
    assert plan.budget == Decimal("1000")
    assert plan.budget_source == "watchlist"
    assert batch.inputs["AAPL"]["fx"]["usd_krw"] == "1500"


async def test_us_regular_plans_are_mock_only_without_a_live_strategy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bound = WatchlistBound(
        market="us",
        symbol="AAPL",
        budget_krw=Decimal("1500000"),
        allowed_side="both",
    )

    async def watchlist_bounds(db, market: str):
        return {"AAPL": bound}

    async def candidates_for(db, market: str, **kwargs):
        return ["AAPL"]

    _patch(
        monkeypatch, watchlist_bounds=watchlist_bounds, candidates_for=candidates_for
    )
    batch = await producer.build_market(None, "us", top_n=20, now=NOW)

    plan = batch.plans[0]
    assert plan.state == "active"
    assert plan.mock_only is True
    assert "mock_venue" in plan.rationale_codes


@pytest.mark.parametrize(
    "live",
    [
        # The rule version the store writes to the row (v2.derive_buy) is the id
        # the issuer checks — this one must make the plan live.
        frozenset({"level_plan.level-plan-v2-rule-1"}),
        # The batch rules version alone is not what the row carries.
        frozenset({"level_plan.level-plan-v1"}),
        frozenset({"other"}),
    ],
)
async def test_us_regular_plans_follow_the_registry_live_strategy(
    monkeypatch: pytest.MonkeyPatch, live: frozenset[str]
) -> None:
    bound = WatchlistBound(
        market="us",
        symbol="AAPL",
        budget_krw=Decimal("1500000"),
        allowed_side="both",
    )
    asked: list[str] = []

    async def watchlist_bounds(db, market: str):
        return {"AAPL": bound}

    async def candidates_for(db, market: str, **kwargs):
        return ["AAPL"]

    async def live_strategy_ids(db, market: str):
        asked.append(market)
        return live

    _patch(
        monkeypatch,
        watchlist_bounds=watchlist_bounds,
        candidates_for=candidates_for,
        live_strategy_ids=live_strategy_ids,
    )
    batch = await producer.build_market(None, "us", top_n=20, now=NOW)

    plan = batch.plans[0]
    # The row's own rule version is what the issuer reads; a batch-version entry
    # alone leaves the row mock, so the issuer never sees a row it must refuse.
    is_live = "level_plan.level-plan-v2-rule-1" in live
    assert asked == ["us"]
    assert plan.mock_only is not is_live
    assert ("mock_venue" in plan.rationale_codes) is not is_live


async def test_us_day_plans_are_unchanged_by_the_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bound = WatchlistBound(
        market="us_day",
        symbol="AAPL",
        budget_krw=Decimal("1500000"),
        allowed_side="both",
    )

    async def watchlist_bounds(db, market: str):
        return {"AAPL": bound}

    async def candidates_for(db, market: str, **kwargs):
        return ["AAPL"]

    async def live_strategy_ids(db, market: str):
        return frozenset({"level_plan.level-plan-v2-rule-1"})

    _patch(
        monkeypatch,
        watchlist_bounds=watchlist_bounds,
        candidates_for=candidates_for,
        live_strategy_ids=live_strategy_ids,
    )
    batch = await producer.build_market(None, "us_day", top_n=20, now=NOW)

    # ``us_day`` was not always-mock before hk 8354 and is not gated now: its rows
    # keep exactly the value they had (live for a listed symbol), and the registry
    # is never asked for it.
    assert batch.plans[0].mock_only is False


async def test_kr_plans_do_not_ask_the_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[str] = []

    async def live_strategy_ids(db, market: str):
        asked.append(market)
        return frozenset({"level_plan.level-plan-v2-rule-1"})

    _patch(monkeypatch, live_strategy_ids=live_strategy_ids)
    batch = await producer.build_market(None, "kr", top_n=20, now=NOW)
    assert asked == []
    assert batch.plans[0].mock_only is True  # no watchlist row in this harness


async def test_a_registry_read_failure_plans_mock_levels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bound = WatchlistBound(
        market="us",
        symbol="AAPL",
        budget_krw=Decimal("1500000"),
        allowed_side="both",
    )

    async def watchlist_bounds(db, market: str):
        return {"AAPL": bound}

    async def candidates_for(db, market: str, **kwargs):
        return ["AAPL"]

    async def no_live(db, market: str):
        return frozenset()

    _patch(
        monkeypatch,
        watchlist_bounds=watchlist_bounds,
        candidates_for=candidates_for,
        live_strategy_ids=no_live,
    )
    batch = await producer.build_market(None, "us", top_n=20, now=NOW)
    assert batch.plans[0].mock_only is True


async def test_unavailable_fx_keeps_the_plan_out_of_the_zone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bound = WatchlistBound(
        market="us_day",
        symbol="AAPL",
        budget_krw=Decimal("1500000"),
        allowed_side="both",
    )

    async def watchlist_bounds(db, market: str):
        return {"AAPL": bound}

    async def candidates_for(db, market: str, **kwargs):
        return ["AAPL"]

    async def no_rate(now):
        return None

    _patch(
        monkeypatch,
        watchlist_bounds=watchlist_bounds,
        candidates_for=candidates_for,
        exchange_rate=no_rate,
    )
    batch = await producer.build_market(None, "us_day", top_n=20, now=NOW)

    assert "fx_unavailable" in batch.warnings
    assert batch.plans[0].state == "watch"
    assert batch.plans[0].reason_code == "fx_unavailable"


@pytest.fixture(autouse=True)
def _offline_binance(monkeypatch):
    from app.services.brokers.binance import public_daily

    async def grids(symbols):
        return {
            symbol: public_daily.SpotGrid(
                Decimal("0.01"), Decimal(0), Decimal("0.001"), Decimal(0)
            )
            for symbol in symbols
        }

    monkeypatch.setattr(public_daily, "fetch_spot_grids", grids)
    monkeypatch.setattr(readers, "binance_demo_positions", AsyncMock(return_value={}))


@pytest.mark.parametrize(
    ("ceiling", "operator_min", "expected"),
    [
        (None, "11000.0004", None),
        ("10800.0004", None, "10800"),
        ("9700", None, "watch"),
        ("10800", "10800.0004", "watch"),
    ],
)
@pytest.mark.parametrize("tick", ["0.01", "0.001"])
async def test_binance_e1_inventory_wins_over_buy_candidate(
    monkeypatch, tick, ceiling, operator_min, expected
):
    from app.core.binance_demo_lifecycle import OwnedPosition
    from app.services.brokers.binance import public_daily
    from app.services.brokers.binance.demo.ledger import BinanceDemoLedgerService
    from app.services.brokers.binance.demo.ledger.repository import (
        BinanceDemoLedgerRepository,
    )

    d = Decimal
    roots = [
        ("BTCUSDT", "0" * 16, "e1"),
        ("ETHUSDT", "0" * 16, "manual"),
    ]
    db = MagicMock()
    db.execute = AsyncMock(return_value=SimpleNamespace(all=lambda: roots))
    proof = AsyncMock(
        side_effect=[
            OwnedPosition(
                "e1",
                d("0.01237"),
                d("0.002"),
                d("0.005"),
                True,
                exit_price_ceiling=d(ceiling) if ceiling else None,
            ),
            None,
        ]
    )
    monkeypatch.setattr(BinanceDemoLedgerRepository, "e1_position", proof)
    monkeypatch.setattr(
        readers,
        "binance_demo_positions",
        lambda db: BinanceDemoLedgerService(db).open_e1_spot_positions(),
    )
    watchlist = {
        "BTCUSDT": WatchlistBound(
            "binance",
            "BTCUSDT",
            allowed_side="both",
            budget_krw=d("100000"),
            min_sell_price=d(operator_min) if operator_min else None,
        )
    }
    _patch(monkeypatch, watchlist_bounds=AsyncMock(return_value=watchlist))
    monkeypatch.setattr(producer, "_utcnow", lambda: NOW)
    monkeypatch.setattr(
        producer,
        "_binance_inputs",
        AsyncMock(
            side_effect=lambda symbols: (
                {symbol: _peak_bars(NOW) for symbol in symbols},
                NOW,
                NOW,
                [],
            )
        ),
    )
    monkeypatch.setattr(
        public_daily,
        "fetch_usdt_spot_candidates",
        AsyncMock(return_value=[public_daily.BinanceSpotCandidate("ETHUSDT", d(1))]),
    )
    monkeypatch.setattr(
        public_daily,
        "fetch_spot_grids",
        AsyncMock(
            return_value={
                symbol: public_daily.SpotGrid(d(tick), d(0), d(".001"), d(0))
                for symbol, _, _ in roots
            }
        ),
    )

    batch = await producer.build_market(db, "binance", top_n=2, now=NOW)

    reduce, buy = batch.plans
    assert reduce.symbol == "BTCUSDT" and reduce.v2.side == "reduce"
    if expected == "watch":
        assert reduce.state == "watch"
        assert reduce.reason_detail == "binance_exit_price_ceiling_conflict"
        return
    assert reduce.state == "active"
    assert reduce.quantity == d("0.010")
    assert batch.inputs["BTCUSDT"]["held"]["quantity"]["held"] == "0.01037"
    assert reduce.sell_target_price == (
        d(expected) if expected else d("11000") + d(tick)
    )
    for price in (reduce.stop_price, reduce.invalidation_price, reduce.v2.price_lower):
        assert price % d(tick) == 0
    assert reduce.v2.price_upper == reduce.sell_target_price
    if ceiling is not None:
        assert (
            reduce.v2.price_lower
            <= reduce.stop_price
            < reduce.sell_target_price
            <= d(ceiling)
        )
    assert buy.symbol == "ETHUSDT" and buy.state == "active"
    assert buy.v2 is None
    for price in (
        buy.buy_limit_price,
        buy.buy_max_price,
        buy.sell_target_price,
        buy.stop_price,
        buy.invalidation_price,
    ):
        assert price % d(tick) == 0
    assert buy.quantity % d(".001") == 0
    assert proof.await_count == 2


@pytest.mark.parametrize("held_read_failed", [False, True])
async def test_binance_unread_exchange_info_yields_watch(monkeypatch, held_read_failed):
    from app.core.binance_demo_lifecycle import OwnedPosition
    from app.services.brokers.binance import public_daily

    _patch(monkeypatch)
    monkeypatch.setattr(
        producer, "_binance_inputs", AsyncMock(return_value=({}, NOW, NOW, []))
    )
    monkeypatch.setattr(
        public_daily, "fetch_usdt_spot_candidates", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        public_daily, "fetch_spot_grids", AsyncMock(side_effect=TimeoutError)
    )
    monkeypatch.setattr(
        readers,
        "binance_demo_positions",
        AsyncMock(
            side_effect=TimeoutError if held_read_failed else None,
            return_value={
                "BTCUSDT": OwnedPosition(
                    "e1", Decimal(1), Decimal(0), Decimal(0), False
                )
            },
        ),
    )

    batch = await producer.build_market(
        None, "binance", top_n=1, now=NOW, configured_symbols=["BTCUSDT"]
    )

    (plan,) = batch.plans
    assert plan.state == "watch" and plan.reason_code == "price_missing"
    assert plan.reason_detail == "binance_exchange_info_unavailable"
    assert "binance_exchange_info_unavailable" in batch.warnings
    if held_read_failed:
        assert "binance_demo_positions_read_failed" in batch.warnings
        assert "held" not in batch.params and plan.v2 is None
    else:
        assert plan.v2.side == "reduce"


async def test_binance_uses_public_bars_and_every_plan_is_mock_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.brokers.binance.public_daily import DailyKline

    async def fetch_daily_klines(symbols, *, limit=120):
        return (
            {
                symbol: tuple(
                    DailyKline(
                        open_time=bar.time,
                        close_time=bar.time + timedelta(days=1),
                        open=bar.open,
                        high=bar.high,
                        low=bar.low,
                        close=bar.close,
                        volume=bar.volume,
                    )
                    for bar in _bars()
                )
                for symbol in symbols
            },
            NOW,
            {},
        )

    async def candidates_for(db, market: str, **kwargs):
        return list(producer.BINANCE_UNIVERSE)

    from app.services.brokers.binance.public_daily import BinanceSpotCandidate

    async def fetch_universe(limit):
        return tuple(
            BinanceSpotCandidate(symbol, Decimal(100 - index))
            for index, symbol in enumerate(producer.BINANCE_UNIVERSE[:limit])
        )

    _patch(monkeypatch, candidates_for=candidates_for)
    monkeypatch.setattr(
        "app.services.brokers.binance.public_daily.fetch_daily_klines",
        fetch_daily_klines,
    )
    monkeypatch.setattr(
        "app.services.brokers.binance.public_daily.fetch_usdt_spot_candidates",
        fetch_universe,
    )
    batch = await producer.build_market(None, "binance", top_n=4, now=NOW)

    assert [plan.symbol for plan in batch.plans] == list(producer.BINANCE_UNIVERSE)
    assert all(plan.mock_only for plan in batch.plans)
    assert "bar_source_errors" not in batch.warnings
    assert batch.inputs["BTCUSDT"]["candidate_sources"] == ["demo_24h_quote_volume"]


async def test_binance_universe_failure_falls_back_and_records_provenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.brokers.binance.public_daily import DailyKline

    async def fetch_daily_klines(symbols, *, limit=120):
        return (
            {
                symbol: tuple(
                    DailyKline(
                        open_time=bar.time,
                        close_time=bar.time + timedelta(days=1),
                        open=bar.open,
                        high=bar.high,
                        low=bar.low,
                        close=bar.close,
                        volume=bar.volume,
                    )
                    for bar in _bars()
                )
                for symbol in symbols
            },
            NOW,
            {},
        )

    async def fail_universe(limit):
        raise TimeoutError("public ticker unavailable")

    _patch(monkeypatch)
    monkeypatch.setattr(
        "app.services.brokers.binance.public_daily.fetch_daily_klines",
        fetch_daily_klines,
    )
    monkeypatch.setattr(
        "app.services.brokers.binance.public_daily.fetch_usdt_spot_candidates",
        fail_universe,
    )

    batch = await producer.build_market(None, "binance", top_n=20, now=NOW)

    assert [plan.symbol for plan in batch.plans] == list(producer.BINANCE_UNIVERSE)
    assert "binance_universe_read_failed" in batch.warnings
    assert batch.inputs["BTCUSDT"]["candidate_sources"] == ["fallback_fixed_universe"]


async def test_binance_plans_use_the_read_start_as_their_cutoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.brokers.binance.public_daily import DailyKline

    async def fetch_daily_klines(symbols, *, limit=120):
        return (
            {
                symbol: tuple(
                    DailyKline(
                        open_time=bar.time,
                        close_time=bar.time + timedelta(days=1),
                        open=bar.open,
                        high=bar.high,
                        low=bar.low,
                        close=bar.close,
                        volume=bar.volume,
                    )
                    for bar in _bars()
                )
                for symbol in symbols
            },
            NOW,
            {},
        )

    async def candidates_for(db, market: str, **kwargs):
        return ["BTCUSDT"]

    _patch(monkeypatch, candidates_for=candidates_for)
    monkeypatch.setattr(
        "app.services.brokers.binance.public_daily.fetch_daily_klines",
        fetch_daily_klines,
    )
    monkeypatch.setattr(
        "app.services.brokers.binance.public_daily.fetch_usdt_spot_candidates",
        AsyncMock(return_value=[]),
    )
    # The read starts an hour before it finishes; the bar that closes inside
    # that hour must not enter the plan.
    monkeypatch.setattr(producer, "_utcnow", lambda: NOW - timedelta(hours=1))

    batch = await producer.build_market(
        None, "binance", top_n=1, now=NOW, configured_symbols=["BTCUSDT"]
    )

    assert batch.cutoff_at == NOW - timedelta(hours=1)
    assert batch.observed_at == NOW
    assert batch.inputs["BTCUSDT"]["bars"]["count"] == 39


async def test_calendar_gap_is_reported_per_market(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def session_date_for(market: str, cutoff: datetime) -> date:
        if market == "kr":
            raise readers.CalendarUnavailable("calendar_unknown")
        return SESSION

    async def candidates_for(db, market: str, **kwargs):
        return []

    _patch(monkeypatch)
    monkeypatch.setattr(producer.readers, "session_date_for", session_date_for)
    monkeypatch.setattr(producer.readers, "candidates_for", candidates_for)
    batches, failures = await producer.build_all(
        None, ["kr", "upbit"], top_n=5, now=NOW
    )

    # crypto session dates come from UTC, so only kr fails on the calendar.
    assert "kr" in failures
    assert [batch.market for batch in batches] == ["upbit"]


async def test_candidates_cap_includes_watchlist_symbols_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    async def watchlist_bounds(db, market: str):
        return {
            "005930": WatchlistBound(
                market="kr",
                symbol="005930",
                budget_krw=Decimal("600000"),
                allowed_side="both",
            )
        }

    async def candidates_for(db, market: str, **kwargs):
        captured.update(kwargs)
        return ["005930"]

    _patch(
        monkeypatch,
        watchlist_bounds=watchlist_bounds,
        candidates_for=candidates_for,
    )
    await producer.build_market(None, "kr", top_n=3, now=NOW)
    assert captured["limit"] == 3
    assert captured["watchlist"] is not None


async def test_a_nonempty_daily_plan_bound_is_serialized_not_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bound = DailyPlanBound(
        version_seq=7,
        actionable=False,
        max_buy_price=None,
        min_sell_price=None,
        valid_until=None,
        actions=("trim",),
    )

    async def daily_plan_bounds(db, session_date, symbols):
        return {"005930": bound} if "005930" in symbols else {}

    _patch(monkeypatch, daily_plan_bounds=daily_plan_bounds)
    batch = await producer.build_market(None, "kr", top_n=20, now=NOW)

    plan = batch.plans[0]
    assert plan.state == "watch"
    assert plan.reason_code == "daily_plan_row_not_actionable"
    record = batch.inputs["005930"]["daily_plan"]
    assert record["actionable"] is False
    assert record["actions"] == ["trim"]
    assert record["version_seq"] == 7


async def test_input_digest_is_canonical() -> None:
    first = {"b": 1, "a": "x"}
    second = {"a": "x", "b": 1}
    assert producer.input_sha256(first) == producer.input_sha256(second)
    assert len(producer.input_sha256(first)) == 64


async def test_kr_plan_input_snapshot_survives_official_close_receipt(monkeypatch):
    read_bars = readers.bars_for
    symbol = "000660"
    _patch(
        monkeypatch,
        bars_for=read_bars,
        candidates_for=AsyncMock(return_value=[symbol]),
    )
    monkeypatch.setattr(
        readers,
        "_rows",
        AsyncMock(
            return_value=[
                SimpleNamespace(
                    symbol=symbol,
                    time=bar.time,
                    close=bar.close,
                    open=bar.open,
                    high=bar.high,
                    low=bar.low,
                    volume=bar.volume,
                )
                for bar in daily_history()
            ]
        ),
    )

    async def minute_bars(db, symbols, day, *, cutoff):
        return {symbol: minutes_000660() if day == DAY else []}

    monkeypatch.setattr(reader, "minute_bars", minute_bars)
    official_rows = {}
    monkeypatch.setattr(
        reader, "official_closes", AsyncMock(return_value=official_rows)
    )
    before = await producer.build_market(None, "kr", top_n=1, now=at_kst(DAY, time(15)))
    frozen = await producer.build_market(None, "kr", top_n=1, now=DECISION)
    db = SimpleNamespace(
        execute=AsyncMock(
            return_value=SimpleNamespace(
                scalar_one=lambda: 1,
                # no stored plan for the symbol yet (the version lookup)
                mappings=lambda: SimpleNamespace(first=lambda: None),
            )
        )
    )
    await store.insert_batch(db, frozen)
    writes = [
        call.args[1]
        for call in db.execute.await_args_list
        if "INSERT INTO public.level_plans" in str(call.args[0])
    ]
    assert len(writes) == 1
    saved = writes[0]
    snapshot = saved["inputs"]
    digest = saved["input_sha256"]
    assert frozen.plans[0].state == "active"
    assert "close_basis" not in before.inputs[symbol]["bars"]
    assert frozen.inputs[symbol]["bars"]["last_close"] == "1240000"
    assert frozen.inputs[symbol]["bars"]["close_basis"] == "auction_bar_provisional"

    official_rows[symbol] = replace(
        OFFICIAL_000660,
        close=Decimal(1_245_000),
        open=Decimal(1_221_000),
        high=Decimal(1_246_000),
        low=Decimal(1_220_000),
    )
    during = await producer.build_market(None, "kr", top_n=1, now=DECISION)
    assert producer.canonical_inputs(during.inputs[symbol]) == snapshot
    after = await producer.build_market(
        None,
        "kr",
        top_n=1,
        now=OFFICIAL_000660.first_received_at + timedelta(seconds=1),
    )
    assert after.inputs[symbol]["bars"]["last_close"] == "1245000"
    assert after.inputs[symbol]["bars"]["close_basis"] == "official_daily"
    assert saved["inputs"] == snapshot
    assert saved["input_sha256"] == digest
    assert producer.input_sha256(during.inputs[symbol]) == digest
    assert producer.input_sha256(after.inputs[symbol]) != digest


# ---- hk 7906: candidates from a stored candidate-scoring run ---------------

RUN_ID = "11111111-1111-4111-8111-111111111111"


def _scoring_run(
    *, sell: tuple[str, ...] = ("068270",), board_states: dict | None = None
) -> scoring.ScoringRun:
    return scoring.parse_run(
        {
            "id": RUN_ID,
            "market": "kr",
            "cutoff_at": NOW,
            "stored_at": NOW,
            "payload": {
                "buy": [
                    {"symbol": "005930", "rank": 2, "buy_strength": "0.25"},
                    {"symbol": "000270", "rank": 1, "buy_strength": "0.75"},
                    {"symbol": "035420", "rank": 3, "buy_strength": None},
                    {"symbol": "000660", "rank": 4, "buy_strength": "0.1"},
                ],
                "sell": [
                    {"symbol": symbol, "rank": None, "reduce_basis": "-0.5"}
                    for symbol in sell
                ],
                "board_states": GOOD_STATES if board_states is None else board_states,
            },
        }
    )


async def test_scoring_run_candidates_follow_the_boards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bound = WatchlistBound(
        market="kr",
        symbol="051910",
        budget_krw=Decimal("600000"),
        allowed_side="both",
    )

    async def watchlist_bounds(db, market: str):
        return {"051910": bound}

    _patch(monkeypatch, watchlist_bounds=watchlist_bounds)
    batch = await producer.build_market(
        None, "kr", top_n=3, now=NOW, scoring_run=_scoring_run()
    )

    assert [plan.symbol for plan in batch.plans] == [
        "051910",
        "000270",
        "005930",
        "035420",
        "068270",
    ]
    assert batch.params["scoring_run_id"] == RUN_ID
    buy = batch.inputs["000270"]
    assert buy["scoring_run_id"] == RUN_ID
    assert buy["scoring_board"] == "buy"
    assert buy["scoring_rank"] == 1
    assert buy["scoring_score"] == "0.75"
    sell = batch.inputs["068270"]
    assert (sell["scoring_board"], sell["scoring_rank"]) == ("sell", None)
    # A watchlist symbol the run does not rank carries no run link.
    assert "scoring_run_id" not in batch.inputs["051910"]


async def test_declared_symbols_do_not_replace_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch(monkeypatch)
    batch = await producer.build_market(
        None,
        "kr",
        top_n=20,
        now=NOW,
        configured_symbols=("000660",),
        scoring_run=_scoring_run(),
    )

    # ``000660`` is a ranked buy row here, so it is present — through the run,
    # not because it was declared, and the batch says the declaration was unused.
    assert "declared_symbols_ignored" in batch.warnings
    assert batch.inputs["000660"]["scoring_board"] == "buy"


async def test_kr_nxt_keeps_only_the_nxt_eligible_symbols(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def nxt_eligible_symbols(db, symbols):
        return {"000270", "068270"}

    _patch(monkeypatch)
    monkeypatch.setattr(readers, "nxt_eligible_symbols", nxt_eligible_symbols)
    batch = await producer.build_market(
        None, "kr_nxt", top_n=20, now=NOW, scoring_run=_scoring_run()
    )

    assert [plan.symbol for plan in batch.plans] == ["000270", "068270"]


# ---- hk 8005: run exclusions never become buy plans -------------------------


def _excluding_run(
    *,
    sell: tuple[str, ...] = (),
    board_states: dict | None = None,
    buy: list[dict] | None = None,
) -> scoring.ScoringRun:
    return scoring.parse_run(
        {
            "id": RUN_ID,
            "market": "kr",
            "cutoff_at": NOW,
            "stored_at": NOW,
            "payload": {
                "buy": buy
                if buy is not None
                else [
                    {"symbol": "005930", "rank": 1, "buy_strength": "1"},
                    {
                        "symbol": "068270",
                        "rank": None,
                        "exclusion_reason": "market_risk",
                    },
                    {
                        "symbol": "035420",
                        "rank": None,
                        "score_unavailable_reason": "required_factor_missing:momentum",
                    },
                    {
                        "symbol": "459580",
                        "rank": None,
                        "exclusion_reason": "stable_list",
                    },
                ],
                "sell": [
                    {"symbol": symbol, "rank": None, "reduce_basis": "-0.5"}
                    for symbol in sell
                ],
                "board_states": board_states or {},
            },
        }
    )


def _listed(monkeypatch: pytest.MonkeyPatch, *symbols: str) -> None:
    bounds = {
        symbol: WatchlistBound(
            market="kr",
            symbol=symbol,
            budget_krw=Decimal("600000"),
            allowed_side="both",
        )
        for symbol in symbols
    }

    async def watchlist_bounds(db, market: str):
        return bounds

    _patch(monkeypatch, watchlist_bounds=watchlist_bounds)


@pytest.mark.parametrize(
    ("symbol", "reason"),
    [
        ("068270", "market_risk"),
        ("035420", "required_factor_missing:momentum"),
        ("459580", "stable_list"),
    ],
)
async def test_a_watchlisted_symbol_the_run_excluded_gets_no_buy_plan(
    monkeypatch: pytest.MonkeyPatch, symbol: str, reason: str
) -> None:
    _listed(monkeypatch, symbol)
    batch = await producer.build_market(
        None, "kr", top_n=20, now=NOW, scoring_run=_excluding_run()
    )

    plan = next(plan for plan in batch.plans if plan.symbol == symbol)
    assert plan.state == "watch"
    assert plan.reason_code == "scoring_run_excluded"
    assert plan.reason_detail == reason
    assert plan.buy_limit_price is None and plan.quantity is None
    record = batch.inputs[symbol]["scoring_buy_exclusion"]
    assert record == {"scoring_run_id": RUN_ID, "reason": reason, "outcome": "watch"}
    # The ranked buy row is still an ordinary plan.
    assert next(p for p in batch.plans if p.symbol == "005930").state == "active"


async def test_a_held_excluded_symbol_is_judged_as_a_held_position(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _listed(monkeypatch, "068270")
    batch = await producer.build_market(
        None,
        "kr",
        top_n=20,
        now=NOW,
        scoring_run=_excluding_run(sell=("068270",), board_states=GOOD_STATES),
    )

    plan = next(plan for plan in batch.plans if plan.symbol == "068270")
    # the symbol the run kept off its buy board is never a buy plan; it is a held
    # position, here a hold because the flat test bars give no price above the close
    assert plan.buy_limit_price is None
    assert plan.reason_code == "long_horizon_hold"
    record = batch.inputs["068270"]
    assert record["scoring_board"] == "sell"
    assert record["scoring_buy_exclusion"]["outcome"] == "reduce"
    assert record["scoring_buy_exclusion"]["reason"] == "market_risk"
    assert record["held"]["decision"] == "hold"


async def test_a_holdings_read_failure_is_not_confirmed_zero_holdings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch(monkeypatch)
    failed = await producer.build_market(
        None,
        "kr",
        top_n=20,
        now=NOW,
        scoring_run=_excluding_run(
            board_states={
                "sell": {
                    "state": "unavailable",
                    "reason": "holdings_read_failed",
                    "holdings_accounts": {"a": {"state": "read_failed"}},
                }
            }
        ),
    )
    empty = await producer.build_market(
        None,
        "kr",
        top_n=20,
        now=NOW,
        scoring_run=_excluding_run(
            board_states={
                "sell": {
                    "state": "empty",
                    "reason": "confirmed_empty",
                    "holdings_accounts": {"a": {"state": "confirmed_empty"}},
                }
            }
        ),
    )

    assert failed.params["holdings_state"] == "read_failed"
    assert "holdings_read_failed" in failed.warnings
    assert empty.params["holdings_state"] == "confirmed_empty"
    assert not any(w.startswith("holdings_") for w in empty.warnings)


async def test_screener_builds_carry_no_scoring_exclusion_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch(monkeypatch)
    batch = await producer.build_market(None, "kr", top_n=3, now=NOW)
    assert "holdings_state" not in batch.params
    assert "scoring_buy_exclusion" not in batch.inputs["005930"]


# ---- hk 8024: held positions of the sell board ------------------------------


def _held_run(board_states: dict | None = None) -> scoring.ScoringRun:
    return _excluding_run(
        sell=("068270",),
        board_states=GOOD_STATES if board_states is None else board_states,
        buy=[{"symbol": "005930", "rank": 1, "buy_strength": "1"}],
    )


#: hk 9124: the peak fixture's own volume (100) is a thin stock whose liquidity cap
#: would bind every buy row. The producer tests that are about something else read
#: the same bars with a liquid volume so the cap does not move their numbers.
LIQUID_VOLUME = Decimal("100000000")


def _liquid_peak_bars(now: datetime) -> tuple[Bar, ...]:
    return tuple(replace(bar, volume=LIQUID_VOLUME) for bar in _peak_bars(now))


def _peak_patch(monkeypatch: pytest.MonkeyPatch, **overrides) -> None:
    async def bars_for(db, market: str, symbols, *, cutoff):
        return {symbol: _liquid_peak_bars(NOW) for symbol in symbols}

    _patch(monkeypatch, bars_for=bars_for, **overrides)


async def test_a_held_symbol_with_a_confirmed_read_gets_a_reduce_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _peak_patch(monkeypatch)
    batch = await producer.build_market(
        None, "kr", top_n=20, now=NOW, scoring_run=_held_run()
    )

    plan = next(plan for plan in batch.plans if plan.symbol == "068270")
    assert plan.state == "active" and plan.v2.side == "reduce"
    assert plan.quantity == Decimal(100)  # 120 held less 20 on open sell orders
    assert (plan.buy_limit_price, plan.buy_max_price) == (None, None)
    held = batch.inputs["068270"]["held"]
    assert held["decision"] == "reduce"
    assert held["quantity"]["accounts"] == [
        {"account_ref": HELD_REF, "quantity": "120"}
    ]
    assert held["take_profit"]["price_basis"] == "swing_resistance"
    # the batch counts what it made; the ranked buy row is an ordinary buy plan
    assert batch.params["held"] == {
        "sell_symbols": 1,
        "reduce_rows": 1,
        "hold_rows": 0,
        "watch_rows": 0,
        "reservation_state": "known",
        "reservation_reason": None,
    }
    assert next(p for p in batch.plans if p.symbol == "005930").v2 is None
    assert "held_reduce_skipped" not in batch.warnings


@pytest.mark.parametrize(
    ("states", "reason", "holdings_state"),
    [
        (
            {
                "sell": {
                    "state": "unavailable",
                    "reason": "holdings_read_failed",
                    "holdings_accounts": {HELD_REF: {"state": "read_failed"}},
                }
            },
            "holdings_read_failed",
            "read_failed",
        ),
        (
            {
                "sell": {
                    "state": "held",
                    "reason": "holdings_snapshot_stale",
                    "holdings_accounts": {HELD_REF: {"state": "stale"}},
                }
            },
            "holdings_unconfirmed",
            "unconfirmed",
        ),
        (
            {
                "sell": {
                    "state": "unavailable",
                    "reason": "holdings_snapshot_unavailable",
                }
            },
            "holdings_unavailable",
            "unavailable",
        ),
        ({}, "holdings_not_recorded", "not_recorded"),
    ],
    ids=["read_failed", "stale", "unavailable", "not_recorded"],
)
async def test_an_unconfirmed_holdings_read_yields_no_reduce_rows_and_says_why(
    monkeypatch: pytest.MonkeyPatch, states: dict, reason: str, holdings_state: str
) -> None:
    async def never(*args, **kwargs):
        raise AssertionError("holdings must not be read for an unusable run")

    _peak_patch(monkeypatch, held_accounts=never, sell_reservations=never)
    batch = await producer.build_market(
        None, "kr", top_n=20, now=NOW, scoring_run=_held_run(states)
    )

    # no row for the held symbol, not even an empty "no holdings" one
    assert [plan.symbol for plan in batch.plans] == ["005930"]
    assert "068270" not in batch.inputs
    assert batch.params["holdings_state"] == holdings_state
    assert batch.params["held"] == {
        "sell_symbols": 1,
        "rows": 0,
        "skipped_reason": reason,
        "skipped_symbols": ["068270"],
    }
    assert "held_reduce_skipped" in batch.warnings


async def test_quantities_that_are_not_the_runs_snapshot_are_not_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def other_snapshot(db, market, cutoff):
        return [
            HeldAccount(
                ref=HELD_REF,
                observed_at=HELD_AT + timedelta(minutes=5),  # not the run's read
                complete=True,
                quantities={"068270": Decimal("999")},
            )
        ]

    _peak_patch(monkeypatch, held_accounts=other_snapshot)
    batch = await producer.build_market(
        None, "kr", top_n=20, now=NOW, scoring_run=_held_run()
    )

    assert "068270" not in batch.inputs
    assert batch.params["held"]["skipped_reason"] == "holdings_snapshot_mismatch"


async def test_a_failed_holdings_query_is_reported_not_an_empty_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def boom(db, market, cutoff):
        raise RuntimeError("db down")

    _peak_patch(monkeypatch, held_accounts=boom)
    batch = await producer.build_market(
        None, "kr", top_n=20, now=NOW, scoring_run=_held_run()
    )

    assert batch.params["held"]["skipped_reason"] == "holdings_snapshot_unread"
    assert "068270" not in batch.inputs


async def test_unreadable_sell_reservations_keep_the_held_quantity_with_a_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def unread(db, market, cutoff):
        return readers.SellReservations(False, "sell_reservation_read_failed")

    _peak_patch(monkeypatch, sell_reservations=unread)
    batch = await producer.build_market(
        None, "kr", top_n=20, now=NOW, scoring_run=_held_run()
    )

    plan = next(plan for plan in batch.plans if plan.symbol == "068270")
    assert plan.quantity == Decimal(120)
    assert "held_sell_reservation_unread" in plan.rationale_codes
    assert batch.params["held"]["reservation_state"] == "unknown"
    assert batch.params["held"]["reservation_reason"] == "sell_reservation_read_failed"
    quantity = batch.inputs["068270"]["held"]["quantity"]
    assert (
        quantity["reservation_state"] == "unknown" and quantity["reserved_sell"] is None
    )


async def test_a_declared_long_term_thesis_turns_the_row_into_a_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _peak_patch(monkeypatch)
    batch = await producer.build_market(
        None,
        "kr",
        top_n=20,
        now=NOW,
        scoring_run=_held_run(),
        long_term_theses={"068270": "intact"},
    )

    plan = next(plan for plan in batch.plans if plan.symbol == "068270")
    assert plan.state == "watch" and plan.reason_code == "long_horizon_hold"
    assert (plan.v2.judgement, plan.v2.thesis_state) == ("hold", "intact")
    assert plan.v2.next_review_date == "2026-12-11"  # session 2026-11-27 + 14 days
    assert batch.params["held"]["hold_rows"] == 1


async def test_a_thesis_state_outside_the_vocabulary_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _peak_patch(monkeypatch)
    with pytest.raises(ValueError, match="invalid_thesis_state"):
        await producer.build_market(
            None,
            "kr",
            top_n=20,
            now=NOW,
            scoring_run=_held_run(),
            long_term_theses={"068270": "great"},
        )


async def test_a_run_without_held_symbols_reads_no_holdings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def never(*args, **kwargs):
        raise AssertionError("no sell-board symbol, nothing to read")

    _peak_patch(monkeypatch, held_accounts=never, sell_reservations=never)
    run = _excluding_run(
        sell=(),
        board_states={
            "sell": {
                "state": "empty",
                "reason": "confirmed_empty",
                "holdings_accounts": {HELD_REF: {"state": "confirmed_empty"}},
            }
        },
        buy=[{"symbol": "005930", "rank": 1, "buy_strength": "1"}],
    )
    batch = await producer.build_market(None, "kr", top_n=20, now=NOW, scoring_run=run)
    assert batch.params["held"] == {"sell_symbols": 0}
    assert batch.params["holdings_state"] == "confirmed_empty"


def _buy_run(buy: list[dict]) -> scoring.ScoringRun:
    return scoring.parse_run(
        {
            "id": RUN_ID,
            "market": "kr",
            "cutoff_at": NOW,
            "stored_at": NOW,
            "payload": {
                "buy": buy,
                "sell": [],
                "board_states": GOOD_STATES,
            },
        }
    )


async def test_a_symbol_with_both_buy_rows_yields_one_plan_from_the_new_entry_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch(monkeypatch)
    run = _buy_run(
        [
            {
                "symbol": "005930",
                "rank": 2,
                "buy_strength": "0.25",
                "row_kind": "new_entry",
            },
            {
                "symbol": "005930",
                "rank": 3,
                "buy_strength": "0.2",
                "row_kind": "add_on",
            },
            {
                "symbol": "000270",
                "rank": 1,
                "buy_strength": "0.75",
                "row_kind": "new_entry",
            },
        ]
    )
    batch = await producer.build_market(None, "kr", top_n=5, now=NOW, scoring_run=run)

    symbols = [plan.symbol for plan in batch.plans]
    assert symbols.count("005930") == 1
    assert batch.inputs["005930"]["scoring_row_kind"] == "new_entry"
    assert batch.inputs["005930"]["scoring_rank"] == 2
    assert batch.inputs["005930"]["scoring_score"] == "0.25"
    assert batch.inputs["000270"]["scoring_row_kind"] == "new_entry"


async def test_one_symbols_rule_failure_keeps_the_batch_and_is_a_watch_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # hk 8494: a rule computation that raises for one symbol must not abort the
    # market. That symbol is a watch row with a closed reason; the others are built.
    from app.services.level_plans.vocabulary import WATCH_REASONS

    async def candidates_for(db, market: str, **kwargs):
        return ["005930", "000660"]

    _patch(monkeypatch, candidates_for=candidates_for)
    real_build_plan = producer.build_plan

    def failing_for_one(request):
        if request.symbol == "000660":
            raise ValueError("price must be a finite positive Decimal")
        return real_build_plan(request)

    monkeypatch.setattr(producer, "build_plan", failing_for_one)
    batch = await producer.build_market(None, "kr", top_n=20, now=NOW)

    plans = {plan.symbol: plan for plan in batch.plans}
    assert set(plans) == {"005930", "000660"}
    assert plans["005930"].state == "active"
    failed = plans["000660"]
    assert failed.state == "watch"
    assert failed.reason_code == "plan_computation_failed"
    assert failed.reason_code in WATCH_REASONS
    assert failed.buy_limit_price is None and failed.stop_price is None
    assert batch.params["plan_computation_failures"] == {
        "reason": "plan_computation_failed",
        "symbols": ["000660"],
    }
    assert "plan_computation_failed" in batch.warnings
    # the failed symbol's input record is still written for the batch
    assert "000660" in batch.inputs


async def test_a_held_symbol_failure_keeps_a_reduce_side_watch_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.level_plans import held as held_rules

    _peak_patch(monkeypatch)
    real_plan_held = held_rules.plan_held

    def failing_held_plan(request, context):
        if request.symbol == "068270":
            raise ValueError("held rule failure")
        return real_plan_held(request, context)

    monkeypatch.setattr(held_rules, "plan_held", failing_held_plan)
    batch = await producer.build_market(
        None, "kr", top_n=20, now=NOW, scoring_run=_held_run()
    )

    plan = next(plan for plan in batch.plans if plan.symbol == "068270")
    assert plan.state == "watch"
    assert plan.reason_code == "plan_computation_failed"
    assert plan.v2 is not None and plan.v2.side == "reduce"
    assert batch.inputs["068270"]["held"] == {
        "decision": "watch",
        "reason": "plan_computation_failed",
    }


@pytest.mark.parametrize(
    ("source", "allowed_side", "has_bars", "expected"),
    [
        ("excluded_sell_board", "buy", True, "accumulate"),
        ("excluded_buy_only", "buy", True, "accumulate"),
        ("sell_board", "buy", True, "accumulate"),
        ("screener", "buy", True, "accumulate"),
        ("excluded_sell_board", "buy", False, "watch"),
        ("screener", "buy", False, "watch"),
        ("screener_stale", "buy", True, "ordinary_buy"),
        ("screener_incomplete", "buy", True, "ordinary_buy"),
        ("sell_board", "both", True, "held"),
        ("sell_board", "sell", True, "held"),
        ("sell_board", None, True, "held"),
        ("unheld", "buy", True, "excluded"),
        ("kr", "buy", True, "held"),
    ],
)
async def test_operator_declared_accumulation(
    monkeypatch: pytest.MonkeyPatch, source, allowed_side, has_bars, expected
) -> None:
    market, symbol = ("kr", "068270") if source == "kr" else ("upbit", "KRW-BTC")
    budget = Decimal("600000")
    bound = (
        WatchlistBound(
            market=market, symbol=symbol, budget_krw=budget, allowed_side=allowed_side
        )
        if allowed_side is not None
        else None
    )
    holdings = {} if source == "unheld" else {symbol: Decimal(120)}
    patch = {
        "watchlist_bounds": AsyncMock(return_value={symbol: bound} if bound else {}),
        "held_accounts": AsyncMock(
            return_value=[
                HeldAccount(
                    HELD_REF,
                    NOW - timedelta(days=365)
                    if source == "screener_stale"
                    else HELD_AT,
                    source != "screener_incomplete",
                    holdings,
                )
            ]
        ),
        "candidates_for": AsyncMock(return_value=[symbol]),
        "bars_for": AsyncMock(return_value={symbol: _bars() if has_bars else ()}),
    }
    _patch(monkeypatch, **patch)
    exclusion = (
        "market_risk" if source.startswith("excluded") or source == "unheld" else None
    )
    run = (
        None
        if source.startswith("screener")
        else replace(
            _excluding_run(
                sell=() if source in ("excluded_buy_only", "unheld") else (symbol,),
                board_states=GOOD_STATES,
                buy=[{"symbol": symbol, "rank": None, "exclusion_reason": exclusion}]
                if exclusion
                else [],
            ),
            market=market,
        )
    )

    batch = await producer.build_market(
        None, market, top_n=20, now=NOW, scoring_run=run
    )

    (plan,) = batch.plans
    record = batch.inputs[symbol]
    if expected in ("accumulate", "watch"):
        assert record["accumulation"] == {
            "declared_by": "operator_watchlist",
            "scoring_buy_exclusion": exclusion,
        }
        if exclusion is not None:
            assert record["scoring_buy_exclusion"] == {
                "scoring_run_id": RUN_ID,
                "reason": exclusion,
                "outcome": "buy" if expected == "accumulate" else "watch",
            }
        assert "operator_accumulation" in plan.rationale_codes
        assert not plan.mock_only
        assert plan.v2 is None  # the store projects the ordinary buy rule
        db = SimpleNamespace(
            execute=AsyncMock(
                return_value=SimpleNamespace(
                    scalar_one=lambda: 1,
                    mappings=lambda: SimpleNamespace(first=lambda: None),
                )
            )
        )
        await store.insert_batch(db, batch)
        (row,) = [
            call.args[1]
            for call in db.execute.await_args_list
            if call.args[0] is store._INSERT_PLAN
        ]
        assert row["side"] == "buy"
        assert row["account_type"] == "live"
        if expected == "accumulate":
            assert plan.state == "active"
            assert plan.budget == budget and plan.budget_source == "watchlist"
            assert plan.quantity == (budget / plan.buy_limit_price).quantize(
                Decimal("0.00000001"), rounding="ROUND_DOWN"
            )
        else:
            assert plan.state == "watch" and plan.reason_code == "insufficient_history"
            assert plan.quantity is None
    else:
        assert "accumulation" not in record
        if expected == "held":
            assert plan.v2.side == "reduce"
            assert "held" in record
            if market == "kr":
                assert plan.reason_code == "watchlist_side_buy_only"
        elif expected == "excluded":
            assert plan.reason_code == "scoring_run_excluded"
        else:
            assert plan.state == "active" and plan.v2 is None
