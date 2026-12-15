from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.core.db import get_db
from app.middleware.auth import AuthMiddleware
from app.routers import candidate_scoring
from app.services.candidate_scoring import attempts, forward, inputs
from app.services.candidate_scoring.policy import load_policy
from app.services.candidate_scoring.price_factors import Bar, price_factors
from app.services.candidate_scoring.ranking import Candidate, Observation
from app.services.candidate_scoring.runs import build_payload
from app.services.kr_session_replay import reader
from app.services.kr_session_replay.segments import at_kst
from tests.services.kr_session_replay.fixtures import DAY, DECISION, minutes_000660

CUTOFF = datetime(2026, 11, 30, tzinfo=UTC)
PRICE_FACTORS = ("momentum", "distance_to_support", "rsi", "volatility", "turnover")
# A holdings snapshot confirmed an hour before the cutoff; reduce rows can rank.
FRESH = {
    "holdings": "snapshot_available",
    "holdings_oldest_observed_at": (CUTOFF - timedelta(hours=1)).isoformat(),
}


def observed_prices(value: int) -> dict[str, Observation]:
    known = CUTOFF - timedelta(hours=1)
    return {
        name: Observation(Decimal(value), known, known, "fixture")
        for name in PRICE_FACTORS
    }


def bar(close: int, event_at: datetime, observed_at: datetime) -> Bar:
    return Bar(Decimal(close), Decimal(close), None, event_at, observed_at, "fixture")


def test_price_windows_exclude_versions_written_at_cutoff():
    bars = [
        bar(index, CUTOFF - timedelta(days=21 - index), CUTOFF - timedelta(hours=1))
        for index in range(1, 21)
    ]
    bars.append(bar(200, CUTOFF - timedelta(minutes=30), CUTOFF))
    factors = price_factors(bars, CUTOFF)
    assert set(factors) == {"distance_to_support", "momentum", "rsi", "volatility"}
    assert factors["rsi"].value == Decimal(100)
    assert factors["distance_to_support"].value == Decimal(19)
    assert factors["rsi"].event_at == CUTOFF - timedelta(days=1)
    assert factors["rsi"].first_observed_at == CUTOFF - timedelta(hours=1)


@pytest.mark.asyncio
async def test_evaluation_requires_exact_horizon_bar(monkeypatch):
    next_day = CUTOFF + timedelta(days=1)
    later_day = CUTOFF + timedelta(days=2)
    third_day = CUTOFF + timedelta(days=3)
    monkeypatch.setattr(
        forward,
        "daily_bars",
        AsyncMock(
            return_value={
                "A": [
                    bar(500, CUTOFF, CUTOFF),
                    bar(100, next_day, next_day),
                    bar(110, later_day, later_day),
                ],
                "B": [bar(100, next_day, next_day), bar(90, third_day, third_day)],
            }
        ),
    )
    candidates = [
        Candidate("A", observed_prices(2)),
        Candidate("B", observed_prices(1)),
    ]
    payload = build_payload(
        {"buy": candidates, "sell": candidates}, CUTOFF, "upbit", load_policy(), FRESH
    )
    report = await forward.evaluate_run(
        SimpleNamespace(),
        "upbit",
        {**payload, "run_id": "fixture", "cutoff_at": CUTOFF.isoformat()},
        CUTOFF + timedelta(days=8),
    )
    first = report["horizons"]["1"]
    assert first["buy"]["net_forward_returns"] == {"A": "197/2000"}
    assert first["sell"]["net_forward_returns"] == {"A": "-203/2000"}
    assert first["buy"]["missing_symbols"] == ["B"]
    assert first["buy"]["metrics"]["momentum"]["sample_size"] == 1
    assert first["buy"]["metrics"]["momentum"]["rank_ic"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("root_path", ["", "/test-prefix", "/portfolio"])
@pytest.mark.parametrize(
    ("enabled", "configured", "supplied", "status"),
    [
        (False, "fixture", "fixture", 404),
        (True, "", "fixture", 403),
        (True, "fixture", "wrong", 401),
        (True, "fixture", None, 401),
        (True, "fixture", "fixture", 200),
    ],
)
async def test_read_api_token_gates_before_session(
    monkeypatch, root_path, enabled, configured, supplied, status
):
    monkeypatch.setattr(settings, "candidate_scoring_enabled", enabled)
    monkeypatch.setattr(settings, "candidate_scoring_read_token", configured)
    read = AsyncMock(return_value={"buy": [{"symbol": "A", "rank": 1}], "sell": []})
    monkeypatch.setattr(candidate_scoring, "read_run", read)
    # The freshness block has its own tests; here only the gates are under test.
    scoring = {"market": "kr", "latest_run": None, "latest_attempt": None}
    monkeypatch.setattr(
        attempts, "read_scoring_status", AsyncMock(return_value=scoring)
    )
    app = FastAPI()
    from contextlib import nullcontext

    app.include_router(candidate_scoring.router)
    monkeypatch.setattr(candidate_scoring, "read_snapshot", lambda db: nullcontext())
    app.add_middleware(AuthMiddleware)
    calls = []

    async def fixture_session():
        calls.append("entered")
        yield object()

    app.dependency_overrides[get_db] = fixture_session
    headers = {"X-Candidate-Scoring-Read-Token": supplied} if supplied else {}
    async with AsyncClient(
        transport=ASGITransport(app=app, root_path=root_path), base_url="http://test"
    ) as client:
        response = await client.get(
            root_path + candidate_scoring.PATH,
            params={"market": "kr", "limit": 1},
            headers=headers,
        )
    assert response.status_code == status
    if status == 200:
        assert response.json() == {
            "buy": [{"symbol": "A", "rank": 1}],
            "sell": [],
            "scoring_status": scoring,
        }
        assert calls == ["entered"]
    else:
        assert not calls
        read.assert_not_awaited()


@pytest.mark.asyncio
async def test_sell_membership_keeps_proven_symbols_from_partial_holdings():
    def mapped(rows):
        return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: rows))

    observed = CUTOFF - timedelta(days=15)
    db = SimpleNamespace(
        execute=AsyncMock(
            side_effect=[
                mapped([{"symbol": "WATCH", "allowed_side": "buy"}]),
                mapped(
                    [
                        {
                            "account": "kis:kis_live:" + "a" * 64,
                            "market": "us",
                            "observed_at": observed,
                            "reasons": ["holdings_completeness_unknown"],
                            "holdings": [
                                {"symbol": "HELD", "currency": "USD", "quantity": "5"},
                                {"symbol": "ZERO", "currency": "USD", "quantity": "0"},
                                {"symbol": "KR", "currency": "KRW", "quantity": "1"},
                            ],
                        },
                        {
                            "account": "toss:toss_live:" + "b" * 64,
                            "market": "us",
                            "observed_at": CUTOFF - timedelta(hours=1),
                            "reasons": [],
                            "holdings": [],
                        },
                    ]
                ),
                SimpleNamespace(scalars=lambda: ["MOVER"]),
            ]
        ),
    )
    sides, coverage = await inputs.symbols_at(db, "us", CUTOFF)
    # Reduce rows come only from confirmed holdings, never the watchlist.
    assert sides == {
        "buy": {"WATCH", "MOVER"},
        "sell": {"HELD"},
        "cash_raising": set(),
        "futures_close": set(),
        "futures_short": set(),
    }
    assert coverage["holdings"] == "snapshot_partial"
    assert coverage["holdings_oldest_observed_at"] == observed.isoformat()
    assert next(iter(coverage["holdings_accounts"].values()))["state"] == "partial"
    payload = build_payload(
        {
            side: [Candidate(symbol, {}) for symbol in symbols]
            for side, symbols in sides.items()
        },
        CUTOFF,
        "us",
        load_policy(),
        coverage,
    )
    assert len(payload["sell"]) == 1
    for row in payload["sell"]:
        assert row["holdings_snapshot_state"] == "snapshot_partial"
        assert row["holdings_oldest_observed_at"] == observed.isoformat()
        assert row["holdings_snapshot_stale"] is True
        # Older than holdings_stale_after_days: held, not ranked.
        assert row["rank"] is None
        assert row["reduce_basis_unknown_reason"] == "holdings_snapshot_stale"
    sell = payload["board_states"]["sell"]
    assert (sell["state"], sell["reason"]) == ("held", "holdings_snapshot_stale")
    assert sell["holdings_accounts"][
        inputs._account_ref("kis:kis_live:" + "a" * 64)
    ] == {"state": "stale", "last_good_snapshot_at": None}


@pytest.mark.asyncio
async def test_binance_news_uses_crypto_scope_with_exact_symbol(monkeypatch):
    from app.services.candidate_scoring import non_price

    known = CUTOFF - timedelta(hours=1)
    fetch = AsyncMock(
        side_effect=[
            [
                {
                    "symbol": "BTCUSDT",
                    "direction": "negative",
                    "published_at": known,
                    "observed_at": known,
                    "feed_source": "fixture",
                }
            ],
            [{"symbol": "BTCUSDT", "pending_news": 2}],
        ]
    )
    monkeypatch.setattr(non_price, "_fetch", fetch)
    values = {"BTCUSDT": {}}
    pending = await non_price.add_non_price(
        SimpleNamespace(), "binance", CUTOFF, values
    )
    assert pending == {"BTCUSDT": 2}
    assert fetch.await_args.args[2]["market"] == "crypto"
    assert fetch.await_args.args[2]["symbols"] == ["BTCUSDT"]
    assert values["BTCUSDT"]["news_direction"].value == Decimal(-1)


def test_kr_horizon_uses_settlement_and_strict_cutoff():
    cutoff = datetime(2026, 11, 30, 8, tzinfo=UTC)
    first = datetime(2026, 11, 30, 11, tzinfo=UTC)
    second = first + timedelta(days=1)
    assert forward.closing_dates("kr", cutoff, 1) == [first, second]
    assert forward.closing_dates("kr", first, 0) == [second]


def test_revision_reconstructs_exactly_before_cutoff():
    from app.services.candidate_scoring.inputs import _bar_version

    first = CUTOFF - timedelta(hours=1)
    later = CUTOFF + timedelta(hours=1)
    row = {"close": Decimal(30), "ingested_at": later, "first_received_at": first}
    log = [
        {
            "observed_at": later,
            "prev_ingested_at": CUTOFF,
            "new_close": Decimal(30),
            "prev_close": Decimal(20),
        },
        {
            "observed_at": CUTOFF,
            "prev_ingested_at": first,
            "new_close": Decimal(20),
            "prev_close": Decimal(10),
        },
    ]
    assert _bar_version(row, log, ("close",), CUTOFF) == ({"close": Decimal(10)}, first)
    assert _bar_version(row, log[:1], ("close",), CUTOFF) is None
    assert _bar_version({**row, "close": Decimal(32)}, log, ("close",), CUTOFF) is None


def test_us_price_basis_requires_same_split_adjusted_collection():
    from dataclasses import replace

    entry = replace(bar(100, CUTOFF, CUTOFF), source="alpaca_iex")
    exit = replace(entry, event_at=CUTOFF + timedelta(days=1))
    assert forward._comparable("us", entry, exit)
    assert not forward._comparable("us", entry, replace(exit, source="yahoo_fallback"))
    assert not forward._comparable(
        "us", entry, replace(exit, first_observed_at=exit.event_at)
    )


def test_readiness_floor_and_unknown_reduce_basis_are_stored():
    sparse = {"momentum": observed_prices(10)["momentum"]}
    candidates = [
        Candidate("LOW", sparse, pending_news=2),
        Candidate("WELL_OBSERVED", observed_prices(2)),
        Candidate("PEER", observed_prices(1)),
        Candidate("NO_DATA", {}),
        Candidate("UNKNOWN", observed_prices(3), pending_news=None),
    ]
    payload = build_payload(
        {"buy": candidates, "sell": candidates}, CUTOFF, "upbit", load_policy(), FRESH
    )
    assert payload["minimum_rank_readiness"] == "0.5"
    buy = {row["symbol"]: row for row in payload["buy"]}
    assert buy["LOW"]["factors"]["momentum"]["percentile"] == "1"
    assert buy["LOW"]["rank"] is None
    assert buy["LOW"]["buy_strength"] is None
    assert buy["LOW"]["score_unavailable_reason"] == "required_factor_missing:rsi"
    assert buy["LOW"]["data_readiness"] == 1 / 6
    assert buy["LOW"]["pending_news"] == 2
    assert buy["NO_DATA"]["data_readiness"] == 0
    assert buy["UNKNOWN"]["score_unavailable_reason"] != "readiness_unknown"
    assert buy["UNKNOWN"]["pending_news"] is None
    assert buy["WELL_OBSERVED"]["rank"] in (1, 2)
    sell = {row["symbol"]: row for row in payload["sell"]}
    assert sell["NO_DATA"]["reduce_basis"] is None
    assert sell["NO_DATA"]["reduce_basis_unknown_reason"] == "below_minimum_readiness"
    assert sell["WELL_OBSERVED"]["reduce_basis"] is not None
    assert sell["WELL_OBSERVED"]["reduce_basis_unknown_reason"] is None

    singleton = build_payload(
        {"buy": [], "sell": candidates[1:2]}, CUTOFF, "upbit", load_policy(), FRESH
    )["sell"][0]
    assert singleton["reduce_basis_unknown_reason"] == "no_comparable_factors"


@pytest.mark.parametrize("legacy", [False, True])
def test_bar_replay_uses_captured_current_version(legacy):
    from app.services.candidate_scoring.inputs import _bar_version

    original = CUTOFF - timedelta(hours=1)
    captured = CUTOFF + timedelta(hours=1)
    concurrent = captured + timedelta(hours=1)
    row = {
        "close": Decimal(20),
        "ingested_at": captured,
        "first_received_at": None if legacy else original,
    }
    log = [
        {
            "observed_at": concurrent,
            "prev_ingested_at": captured,
            "new_close": Decimal(30),
            "prev_close": Decimal(20),
        },
        {
            "observed_at": captured,
            "prev_ingested_at": original,
            "new_close": Decimal(20),
            "prev_close": Decimal(10),
        },
    ]
    assert _bar_version(row, log, ("close",), CUTOFF) == (
        {"close": Decimal(10)},
        original,
    )


def test_pending_news_does_not_change_readiness_and_is_still_recorded():
    base = Candidate("BASE", observed_prices(5), pending_news=0)
    pending = Candidate("PENDING", observed_prices(5), pending_news=7)
    unproven = Candidate("UNPROVEN", observed_prices(5), pending_news=None)
    candidates = [base, pending, unproven]
    payload = build_payload(
        {"buy": candidates, "sell": candidates}, CUTOFF, "upbit", load_policy(), FRESH
    )
    rows = {row["symbol"]: row for row in payload["buy"]}
    assert rows["PENDING"]["data_readiness"] == rows["BASE"]["data_readiness"]
    assert rows["UNPROVEN"]["data_readiness"] == rows["BASE"]["data_readiness"]
    assert rows["PENDING"]["pending_news"] == 7
    assert rows["BASE"]["pending_news"] == 0
    assert rows["UNPROVEN"]["pending_news"] is None
    assert rows["PENDING"]["rank"] is not None
    assert rows["PENDING"]["score_unavailable_reason"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("market", "excluded", "plain", "reason"),
    [
        ("us", ["SOXS", "SPDN"], "SPY", "leveraged_or_inverse_etf"),
        ("upbit", ["KRW-USDT", "KRW-RLUSD", "KRW-USDC"], "KRW-PAXG", "stablecoin"),
    ],
)
async def test_buy_asset_exclusions_keep_rows(
    monkeypatch, market, excluded, plain, reason
):
    symbols = {*excluded, plain}
    monkeypatch.setattr(
        inputs,
        "symbols_at",
        AsyncMock(
            return_value=(
                {"buy": symbols, "sell": symbols},
                {},
            )
        ),
    )
    monkeypatch.setattr(inputs, "daily_bars", AsyncMock(return_value={}))
    monkeypatch.setattr(inputs, "price_factors", lambda *_: observed_prices(3))
    monkeypatch.setattr(inputs, "add_non_price", AsyncMock(return_value={}))
    monkeypatch.setattr(inputs, "add_provisional_factors", AsyncMock(return_value={}))
    monkeypatch.setattr(inputs, "read_chart_patterns", AsyncMock(return_value=({}, {})))
    monkeypatch.setattr(inputs, "_upbit_exclusions", AsyncMock(return_value={}))
    db = SimpleNamespace(
        scalars=AsyncMock(
            return_value=[
                SimpleNamespace(
                    symbol=symbol,
                    security_type="ETF",
                    is_common_stock=False,
                    leverage_factor=factor,
                    name_en=name,
                )
                for symbol, factor, name in [
                    ("SOXS", Decimal("-3"), ""),
                    ("SPDN", None, "Direxion S&P 500 Bear 1X Shares"),
                    ("SPY", Decimal(1), "SPDR S&P 500 ETF Trust"),
                ]
            ]
        )
    )
    universe, coverage, sources = await inputs.load_candidates(db, market, CUTOFF)
    payload = build_payload(universe, CUTOFF, market, load_policy(), coverage, sources)
    buy = {row["symbol"]: row for row in payload["buy"]}
    assert set(buy) == symbols
    assert buy[plain]["exclusion_reason"] is None
    for symbol in excluded:
        assert buy[symbol]["exclusion_reason"] == reason
        assert buy[symbol]["rank"] is None
        assert buy[symbol]["market_risk_state"] == "unknown"
    assert all(row["exclusion_reason"] is None for row in payload["sell"])


@pytest.mark.asyncio
async def test_binance_ranks_stored_usdm_bars_without_holdings(monkeypatch):
    known = CUTOFF - timedelta(minutes=5)
    rows = []
    for symbol, start in (("BTCUSDT", 100), ("ETHUSDT", 150)):
        for offset in range(20):
            rows.append(
                {
                    "symbol": symbol,
                    "time": CUTOFF - timedelta(days=21 - offset),
                    "instrument_id": symbol,
                    "venue": "binance",
                    "open": Decimal(start + offset),
                    "high": Decimal(start + offset),
                    "low": Decimal(start + offset),
                    "close": Decimal(start + offset),
                    "base_volume": Decimal(1),
                    "quote_volume": Decimal(start + offset),
                    "is_closed": True,
                    "source": "stored_usdm",
                    "ingested_at": known,
                    "first_received_at": known,
                }
            )
    empty = SimpleNamespace(mappings=lambda: SimpleNamespace(all=list))
    candles = SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: rows))
    discovered = SimpleNamespace(scalars=lambda: ["BTCUSDT", "ETHUSDT"])
    db = SimpleNamespace(
        execute=AsyncMock(side_effect=[empty, empty, discovered, candles, candles])
    )
    monkeypatch.setattr(inputs, "add_non_price", AsyncMock(return_value={}))
    monkeypatch.setattr(inputs, "add_provisional_factors", AsyncMock(return_value={}))
    monkeypatch.setattr(inputs, "read_chart_patterns", AsyncMock(return_value=({}, {})))
    universe, coverage, sources = await inputs.load_candidates(db, "binance", CUTOFF)
    payload = build_payload(
        universe, CUTOFF, "binance", load_policy(), coverage, sources
    )
    assert coverage == {"positions": "snapshot_unavailable"}
    assert payload["sell"] == []
    assert {row["symbol"] for row in payload["buy"] if row["rank"] is not None} == {
        "BTCUSDT",
        "ETHUSDT",
    }
    assert all(row["data_readiness"] == 5 / 6 for row in payload["buy"])


def test_required_buy_factor_at_cutoff_disqualifies_otherwise_ready_row():
    partial = observed_prices(3)
    partial["turnover"] = Observation(Decimal(100), CUTOFF, CUTOFF, "late")
    candidates = [
        Candidate("PARTIAL", partial),
        Candidate("COMPLETE", observed_prices(2)),
    ]
    payload = build_payload(
        {"buy": candidates, "sell": candidates}, CUTOFF, "us", load_policy(), FRESH
    )
    partial_buy = next(row for row in payload["buy"] if row["symbol"] == "PARTIAL")
    assert partial_buy["data_readiness"] == 4 / 7
    assert partial_buy["rank"] is None
    assert partial_buy["score_unavailable_reason"] == "required_factor_missing:turnover"
    assert partial_buy["factors"]["turnover"]["reason"] == "event_at_or_after_cutoff"
    assert payload["buy"][0]["symbol"] == "COMPLETE"
    assert payload["buy"][0]["rank"] == 1  # No optional inputs were supplied.
    assert all(row["rank"] is not None for row in payload["sell"])


@pytest.mark.asyncio
async def test_list_runs_returns_recent_metadata_without_board_payloads():
    from uuid import UUID

    from app.services.candidate_scoring.runs import list_runs

    cutoff = datetime(2026, 11, 30, tzinfo=UTC)
    row = {
        "id": UUID("11111111-1111-1111-1111-111111111111"),
        "market": "kr",
        "venue": "KRX",
        "session": "regular",
        "cutoff_at": cutoff,
        "stored_at": cutoff,
        "policy_version": "fixture-v1",
    }
    result = SimpleNamespace(
        mappings=lambda: SimpleNamespace(all=lambda: [row]),
    )
    db = SimpleNamespace(execute=AsyncMock(return_value=result))

    runs = await list_runs(db, "kr")

    assert runs == [
        {
            "run_id": str(row["id"]),
            "market": "kr",
            "venue": "KRX",
            "session": "regular",
            "cutoff_at": cutoff.isoformat(),
            "stored_at": cutoff.isoformat(),
            "policy_version": "fixture-v1",
        }
    ]
    assert db.execute.await_args.args[1] == {"market": "kr", "limit": 100}


@pytest.mark.asyncio
async def test_kr_scoring_uses_auction_at_receipt_and_keeps_proven_turnover(
    monkeypatch,
):
    symbol = "000660"
    history = [
        Bar(
            Decimal(1_200_000),
            Decimal(1_195_000),
            Decimal(100 + index),
            CUTOFF - timedelta(days=20 - index),
            CUTOFF - timedelta(days=20 - index) + timedelta(minutes=1),
            "kis",
        )
        for index in range(20)
    ]
    monkeypatch.setattr(inputs, "daily_bars", AsyncMock(return_value={symbol: history}))
    monkeypatch.setattr(
        inputs, "symbols_at", AsyncMock(return_value=({"buy": {symbol}}, {}))
    )
    for name in (
        "add_non_price",
        "add_provisional_factors",
        "_kr_inputs",
        "_asset_exclusions",
    ):
        monkeypatch.setattr(inputs, name, AsyncMock(return_value={}))
    monkeypatch.setattr(inputs, "read_chart_patterns", AsyncMock(return_value=({}, {})))
    monkeypatch.setattr(reader, "official_closes", AsyncMock(return_value={}))

    async def minute_bars(db, symbols, day, *, cutoff):
        return {
            symbol: [
                replace(row, revised_at=DECISION) if row.revised_at is not None else row
                for row in minutes_000660()
            ]
            if day == DAY
            else []
        }

    monkeypatch.setattr(reader, "minute_bars", minute_bars)
    early, _, _ = await inputs.load_candidates(None, "kr", at_kst(DAY, time(15)))
    late, _, _ = await inputs.load_candidates(None, "kr", DECISION)
    early_factors = early["buy"][0].factors
    late_factors = late["buy"][0].factors
    assert early_factors["momentum"].value == 0
    assert late_factors["momentum"].value == Decimal(1_240_000) / Decimal(1_200_000) - 1
    assert late_factors["momentum"].source == "auction_bar_provisional,kis"
    assert late_factors["momentum"].first_observed_at == DECISION
    assert late_factors["momentum"].unavailable_reason(DECISION) is None
    assert late_factors["turnover"] == early_factors["turnover"]


def test_run_page_from_rows_pages_without_board_payloads():
    from app.services.candidate_scoring.runs import run_page_from_rows

    cutoff = datetime(2026, 12, 1, tzinfo=UTC)

    def row(index: int, buy: int | None) -> dict:
        return {
            "run_id": f"run-{index}",
            "market": "upbit",
            "venue": "UPBIT",
            "session": "crypto_24h",
            "cutoff_at": cutoff,
            "stored_at": cutoff,
            "policy_version": "fixture-v1",
            "trigger": None,
            "price_basis_at": None,
            "price_basis": None,
            "price_basis_reason": None,
            "buy_count": buy,
            "sell_count": 0,
            "cash_raising_count": 0,
            "futures_close_count": 0,
            "futures_short_count": 0,
        }

    rows = [row(0, 3), row(1, None), row(2, 1)]

    first = run_page_from_rows(rows, limit=2, offset=0)
    assert [run["run_id"] for run in first["runs"]] == ["run-0", "run-1"]
    assert first["next_offset"] == 2
    assert first["runs"][0]["board_counts"]["buy"] == 3
    assert first["runs"][1]["board_counts"]["buy"] is None
    assert first["runs"][0]["price_basis_reason"] == "not_recorded"
    assert "trigger" not in first["runs"][0]

    last = run_page_from_rows(rows[2:], limit=2, offset=2)
    assert [run["run_id"] for run in last["runs"]] == ["run-2"]
    assert last["next_offset"] is None
