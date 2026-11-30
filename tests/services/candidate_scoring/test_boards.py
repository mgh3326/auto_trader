"""hk 7551: reduce, cash-raising and futures boards are separate."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.candidate_scoring import forward, inputs
from app.services.candidate_scoring.policy import load_policy
from app.services.candidate_scoring.price_factors import Bar
from app.services.candidate_scoring.ranking import Candidate, Observation
from app.services.candidate_scoring.runs import build_payload, top_candidates

CUTOFF = datetime(2026, 11, 30, tzinfo=UTC)
KNOWN = CUTOFF - timedelta(hours=1)
PRICE_FACTORS = ("momentum", "distance_to_support", "rsi", "volatility", "turnover")
FRESH = {
    "holdings": "snapshot_available",
    "holdings_oldest_observed_at": KNOWN.isoformat(),
}


def priced(value: int, turnover: int | None = None) -> dict[str, Observation]:
    factors = {
        name: Observation(Decimal(value), KNOWN, KNOWN, "fixture")
        for name in PRICE_FACTORS
    }
    if turnover is not None:
        factors["turnover"] = Observation(Decimal(turnover), KNOWN, KNOWN, "fixture")
    return factors


def mapped(rows):
    return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: rows))


def by_symbol(rows):
    return {row["symbol"]: row for row in rows}


def test_policy_v4_names_the_cash_raising_order(tmp_path: Path):
    policy = load_policy()
    assert policy.version == "v4"
    assert policy.cash_raising_order_factor == "turnover"
    source = Path(__file__).resolve().parents[3] / "config/candidate_scoring_v1.toml"
    broken = tmp_path / "policy.toml"
    broken.write_text(
        source.read_text().replace('order_factor = "turnover"', 'order_factor = "x"')
    )
    with pytest.raises(ValueError, match="cash-raising order factor"):
        load_policy(broken)


@pytest.mark.asyncio
async def test_kr_parking_holdings_only_join_the_cash_raising_board():
    db = SimpleNamespace(
        execute=AsyncMock(
            side_effect=[
                mapped([{"symbol": "357870", "allowed_side": "both"}]),
                mapped(
                    [
                        {
                            "account": "kis:test",
                            "observed_at": KNOWN,
                            "reasons": [],
                            "holdings": [
                                {
                                    "symbol": "459580",
                                    "currency": "KRW",
                                    "quantity": "3",
                                },
                                {
                                    "symbol": "005930",
                                    "currency": "KRW",
                                    "quantity": "1",
                                },
                            ],
                        }
                    ]
                ),
                SimpleNamespace(scalars=lambda: ["459580", "000660"]),
            ]
        )
    )
    boards, coverage = await inputs.symbols_at(db, "kr", CUTOFF)
    assert boards == {
        "buy": {"000660"},
        "sell": {"005930"},
        "cash_raising": {"459580"},
        "futures_close": set(),
        "futures_short": set(),
    }
    assert coverage["holdings"] == "snapshot_available"


def test_parking_is_funding_for_ranked_buys_not_a_weak_trend_sell():
    universe = {
        "buy": [Candidate("000660", priced(2)), Candidate("035420", priced(1))],
        "sell": [Candidate("005930", priced(3)), Candidate("000270", priced(1))],
        "cash_raising": [
            Candidate("459580", priced(-9, turnover=900)),
            Candidate("357870", priced(9, turnover=100)),
            # Settled after the cutoff: liquidity is unknown, so it is not ranked.
            Candidate(
                "LATE",
                {"turnover": Observation(Decimal(5), CUTOFF, CUTOFF, "late")},
            ),
        ],
    }
    payload = build_payload(universe, CUTOFF, "kr", load_policy(), FRESH)
    assert payload["policy_version"] == "v4"
    parking = {"459580", "357870", "LATE"}
    assert not parking & set(by_symbol(payload["buy"]))
    assert not parking & set(by_symbol(payload["sell"]))
    funding = by_symbol(payload["cash_raising"])
    assert [row["symbol"] for row in payload["cash_raising"]] == [
        "459580",
        "357870",
        "LATE",
    ]
    assert funding["459580"]["rank"] == 1
    assert funding["459580"]["funding_priority"] == "900"
    assert funding["459580"]["reduce_basis"] is None
    assert set(funding["459580"]["factors"]) == {"turnover"}
    assert funding["LATE"]["rank"] is None
    assert funding["LATE"]["score_unavailable_reason"] == (
        "required_factor_missing:turnover"
    )
    assert funding["459580"]["holdings_snapshot_state"] == "snapshot_available"
    assert payload["board_states"]["cash_raising"] == {
        "state": "ranked",
        "reason": None,
        "ranked_buy_candidates": 2,
    }
    assert payload["board_states"]["sell"] == {"state": "ranked", "reason": None}
    assert payload["board_states"]["futures_close"]["state"] == "not_applicable"
    assert payload["board_states"]["futures_short"]["state"] == "not_applicable"
    assert payload["futures_close"] == payload["futures_short"] == []
    assert top_candidates(payload, 1)["cash_raising"] == payload["cash_raising"][:1]


def test_no_ranked_buy_holds_the_cash_raising_board():
    universe = {
        "buy": [],
        "cash_raising": [Candidate("459580", priced(1, turnover=900))],
    }
    payload = build_payload(universe, CUTOFF, "kr", load_policy(), FRESH)
    row = payload["cash_raising"][0]
    assert row["rank"] is None
    assert row["funding_priority"] is None
    assert row["score_unavailable_reason"] == "no_ranked_buy_to_fund"
    assert payload["board_states"]["cash_raising"] == {
        "state": "held",
        "reason": "no_ranked_buy_to_fund",
        "ranked_buy_candidates": 0,
    }


@pytest.mark.parametrize(
    ("coverage", "reason"),
    [
        (
            {
                "holdings": "snapshot_available",
                "holdings_oldest_observed_at": (
                    CUTOFF - timedelta(days=7, seconds=1)
                ).isoformat(),
            },
            "holdings_snapshot_stale",
        ),
        (None, "holdings_coverage_unknown"),
    ],
)
def test_unconfirmed_holdings_hold_reduce_and_cash_raising(coverage, reason):
    universe = {
        "buy": [Candidate("000660", priced(2)), Candidate("035420", priced(1))],
        "sell": [Candidate("005930", priced(3)), Candidate("000270", priced(1))],
        "cash_raising": [Candidate("459580", priced(1, turnover=900))],
    }
    payload = build_payload(universe, CUTOFF, "kr", load_policy(), coverage)
    assert all(row["rank"] is not None for row in payload["buy"])
    for board in ("sell", "cash_raising"):
        assert payload["board_states"][board]["state"] == "held"
        assert payload["board_states"][board]["reason"] == reason
        for row in payload[board]:
            assert row["rank"] is None
            assert row["score_unavailable_reason"] == reason
    # Factors are still recorded for the held rows.
    assert by_symbol(payload["sell"])["005930"]["factors"]["rsi"]["percentile"]


def test_missing_snapshot_marks_holdings_boards_unavailable():
    payload = build_payload(
        {"buy": [Candidate("000660", priced(1))]},
        CUTOFF,
        "kr",
        load_policy(),
        {"holdings": "snapshot_unavailable"},
    )
    for board in ("sell", "cash_raising"):
        assert payload["board_states"][board]["state"] == "unavailable"
        assert payload["board_states"][board]["reason"] == (
            "holdings_snapshot_unavailable"
        )
        assert payload[board] == []


@pytest.mark.asyncio
async def test_binance_short_entries_are_not_position_closes(monkeypatch):
    monkeypatch.setattr(
        inputs, "_binance_buy_symbols", AsyncMock(return_value=["BTCUSDT"])
    )
    db = SimpleNamespace(
        execute=AsyncMock(
            side_effect=[
                mapped(
                    [
                        {"symbol": "ETHUSDT", "allowed_side": "sell"},
                        {"symbol": "SOLUSDT", "allowed_side": "buy"},
                    ]
                ),
                mapped([]),
            ]
        )
    )
    boards, coverage = await inputs.symbols_at(db, "binance", CUTOFF)
    assert boards == {
        "buy": {"BTCUSDT", "SOLUSDT"},
        "sell": set(),
        "cash_raising": set(),
        "futures_close": set(),
        "futures_short": {"BTCUSDT", "ETHUSDT"},
    }
    universe = {
        "buy": [Candidate("BTCUSDT", priced(2)), Candidate("SOLUSDT", priced(1))],
        "futures_short": [
            Candidate("BTCUSDT", priced(2)),
            Candidate("ETHUSDT", {"rsi": priced(1)["rsi"]}),
        ],
    }
    payload = build_payload(universe, CUTOFF, "binance", load_policy(), coverage)
    shorts = by_symbol(payload["futures_short"])
    assert shorts["BTCUSDT"]["short_strength"] is not None
    assert shorts["BTCUSDT"]["reduce_basis"] is None
    assert shorts["ETHUSDT"]["rank"] is None
    assert shorts["ETHUSDT"]["score_unavailable_reason"].startswith(
        "required_factor_missing:"
    )
    assert payload["futures_close"] == []
    assert payload["board_states"]["futures_close"] == {
        "state": "unavailable",
        "reason": "position_snapshot_unavailable",
    }
    assert payload["board_states"]["sell"]["state"] == "not_applicable"
    assert payload["board_states"]["cash_raising"] == {
        "state": "not_applicable",
        "reason": None,
    }
    assert payload["rules"]["futures_short"] == payload["rules"]["sell"]


def test_a_board_the_market_does_not_have_is_refused():
    with pytest.raises(ValueError, match="binance has no sell board"):
        build_payload(
            {"sell": [Candidate("BTCUSDT", priced(1))]},
            CUTOFF,
            "binance",
            load_policy(),
            {"holdings": "snapshot_unavailable"},
        )


@pytest.mark.asyncio
async def test_short_board_is_evaluated_as_a_short_and_funding_is_not(monkeypatch):
    def bar(close, at):
        return Bar(Decimal(close), Decimal(close), None, at, at, "fixture")

    next_day = CUTOFF + timedelta(days=1)
    later = CUTOFF + timedelta(days=2)
    monkeypatch.setattr(
        forward,
        "daily_bars",
        AsyncMock(return_value={"BTCUSDT": [bar(100, next_day), bar(110, later)]}),
    )
    candidates = [Candidate("BTCUSDT", priced(2)), Candidate("ETHUSDT", priced(1))]
    payload = build_payload(
        {"buy": candidates, "futures_short": candidates},
        CUTOFF,
        "binance",
        load_policy(),
        {"holdings": "snapshot_unavailable"},
    )
    report = await forward.evaluate_run(
        SimpleNamespace(),
        "binance",
        {**payload, "run_id": "fixture", "cutoff_at": CUTOFF.isoformat()},
        CUTOFF + timedelta(days=8),
    )
    first = report["horizons"]["1"]
    assert first["futures_short"]["net_forward_returns"] == {"BTCUSDT": "-41/400"}
    assert first["buy"]["net_forward_returns"] == {"BTCUSDT": "39/400"}
    assert set(first) == {"buy", "sell", "futures_short"}


def test_old_run_without_new_boards_still_lists():
    payload = build_payload(
        {"buy": [Candidate("A", priced(1))]}, CUTOFF, "upbit", load_policy(), FRESH
    )
    old = {key: payload[key] for key in ("buy", "sell")}
    assert top_candidates(old, 1) == {"buy": payload["buy"][:1], "sell": []}
