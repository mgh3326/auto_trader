"""hk 7464 — producer assembly with stubbed readers (no database)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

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

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

NOW = datetime(2026, 11, 27, 0, 30, tzinfo=UTC)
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
            volume=Decimal("100"),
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


async def test_us_regular_plans_are_mock_only_even_when_listed(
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

    _patch(monkeypatch, candidates_for=candidates_for)
    monkeypatch.setattr(
        "app.services.brokers.binance.public_daily.fetch_daily_klines",
        fetch_daily_klines,
    )
    batch = await producer.build_market(None, "binance", top_n=4, now=NOW)

    assert [plan.symbol for plan in batch.plans] == list(producer.BINANCE_UNIVERSE)
    assert all(plan.mock_only for plan in batch.plans)
    assert "bar_source_errors" not in batch.warnings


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
    # The read starts an hour before it finishes; the bar that closes inside
    # that hour must not enter the plan.
    monkeypatch.setattr(producer, "_utcnow", lambda: NOW - timedelta(hours=1))

    batch = await producer.build_market(None, "binance", top_n=1, now=NOW)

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


def _scoring_run(*, sell: tuple[str, ...] = ("068270",)) -> scoring.ScoringRun:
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


async def test_a_held_excluded_symbol_may_still_get_a_reduce_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _listed(monkeypatch, "068270")
    batch = await producer.build_market(
        None, "kr", top_n=20, now=NOW, scoring_run=_excluding_run(sell=("068270",))
    )

    plan = next(plan for plan in batch.plans if plan.symbol == "068270")
    assert plan.state == "active"
    assert plan.reason_code is None
    record = batch.inputs["068270"]
    assert record["scoring_board"] == "sell"
    assert record["scoring_buy_exclusion"]["outcome"] == "reduce"
    assert record["scoring_buy_exclusion"]["reason"] == "market_risk"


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
