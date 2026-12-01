"""hk 7906 — candidates taken from a stored candidate-scoring run."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest

from app.services.level_plans import readers, scoring

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
RUN_ID = "11111111-1111-4111-8111-111111111111"
#: ``resolve`` is stubbed at the reader boundary, so no session is used.
NO_DB = cast(Any, None)


def _payload(*, sell: list[str] | None = None) -> dict[str, Any]:
    return {
        "buy": [
            {"symbol": "005930", "rank": 2, "buy_strength": "0.25"},
            {"symbol": "000270", "rank": 1, "buy_strength": "0.75"},
            {"symbol": "035420", "rank": 3, "buy_strength": None},
            {"symbol": "000660", "rank": 4, "buy_strength": "0.1"},
        ],
        "sell": [
            {"symbol": symbol, "rank": None, "reduce_basis": "-0.5"}
            for symbol in (sell if sell is not None else ["068270"])
        ],
        "cash_raising": [],
    }


def _run(**kwargs: Any) -> scoring.ScoringRun:
    return scoring.parse_run(
        {
            "id": RUN_ID,
            "market": "kr",
            "cutoff_at": NOW,
            "stored_at": NOW,
            "payload": _payload(**kwargs),
        }
    )


def test_the_run_keeps_the_exact_stored_scores() -> None:
    run = _run()
    assert [pick.symbol for pick in run.boards["buy"]] == [
        "000270",
        "005930",
        "035420",
        "000660",
    ]
    assert run.boards["buy"][0].score == "0.75"
    assert run.boards["buy"][2].score is None
    assert run.boards["sell"][0].board == "sell"


def test_watchlist_then_ranked_buys_then_the_sell_board() -> None:
    selection = scoring.select(_run(), watchlist=("000660", "051910"), limit=2)
    assert selection.symbols == ("000660", "051910", "000270", "005930", "068270")
    assert selection.picks["000270"].board == "buy"
    assert selection.picks["000270"].rank == 1
    assert selection.picks["068270"].board == "sell"


def test_a_symbol_on_both_boards_keeps_its_buy_row() -> None:
    selection = scoring.select(_run(sell=["005930"]), watchlist=(), limit=20)
    assert selection.picks["005930"].board == "buy"
    assert selection.symbols.count("005930") == 1


def test_the_nxt_filter_drops_ineligible_rows_on_every_board() -> None:
    selection = scoring.select(
        _run(), watchlist=("051910", "000660"), limit=20, eligible={"000660", "068270"}
    )
    assert selection.symbols == ("000660", "068270")
    assert set(selection.picks) == {"000660", "068270"}


@pytest.mark.asyncio
async def test_latest_without_a_recent_run_falls_back(monkeypatch) -> None:
    async def no_run(db, *, market=None, run_id=None, since=None):
        return None

    monkeypatch.setattr(readers, "scoring_run", no_run)
    resolution = await scoring.resolve(NO_DB, "kr", "latest", NOW)
    assert resolution.status == "fallback"
    assert resolution.reason == "no_recent_scoring_run"
    assert resolution.run is None


@pytest.mark.asyncio
async def test_latest_asks_the_mapped_market_only(monkeypatch) -> None:
    seen: dict = {}

    async def run_row(db, *, market=None, run_id=None, since=None):
        seen.update(market=market, run_id=run_id, since=since)
        return {
            "id": RUN_ID,
            "market": "kr",
            "cutoff_at": NOW,
            "stored_at": NOW,
            "payload": _payload(),
        }

    monkeypatch.setattr(readers, "scoring_run", run_row)
    resolution = await scoring.resolve(NO_DB, "kr_nxt", "latest", NOW)
    assert seen == {
        "market": "kr",
        "run_id": None,
        "since": NOW - timedelta(hours=6),
    }
    assert resolution.status == "used"
    assert resolution.run is not None
    assert resolution.run.run_id == RUN_ID


@pytest.mark.asyncio
async def test_a_pinned_run_of_another_market_is_not_used(monkeypatch) -> None:
    async def run_row(db, *, market=None, run_id=None, since=None):
        return {
            "id": RUN_ID,
            "market": "us",
            "cutoff_at": NOW,
            "stored_at": NOW,
            "payload": _payload(),
        }

    monkeypatch.setattr(readers, "scoring_run", run_row)
    resolution = await scoring.resolve(NO_DB, "kr", RUN_ID, NOW)
    assert (resolution.status, resolution.reason) == (
        "fallback",
        "scoring_run_market_mismatch",
    )


@pytest.mark.asyncio
async def test_a_pinned_run_that_is_gone_falls_back(monkeypatch) -> None:
    async def no_run(db, *, market=None, run_id=None, since=None):
        return None

    monkeypatch.setattr(readers, "scoring_run", no_run)
    resolution = await scoring.resolve(NO_DB, "us", RUN_ID, NOW)
    assert (resolution.status, resolution.reason) == (
        "fallback",
        "scoring_run_not_found",
    )


@pytest.mark.parametrize(
    "market,reason",
    [
        ("binance", "plan_product_unsupported"),
        ("us_day", "scoring_market_unmapped"),
    ],
)
@pytest.mark.asyncio
async def test_markets_without_a_scoring_mapping_are_skipped(
    market: str, reason: str
) -> None:
    resolution = await scoring.resolve(NO_DB, market, "latest", NOW)
    assert (resolution.status, resolution.reason) == ("skipped", reason)
    assert resolution.run is None


def test_an_unranked_buy_row_is_not_a_candidate() -> None:
    """A row the run excluded or could not score never gets a buy plan."""
    run = scoring.parse_run(
        {
            "id": RUN_ID,
            "market": "kr",
            "cutoff_at": NOW,
            "stored_at": NOW,
            "payload": {
                "buy": [
                    {"symbol": "005930", "rank": 1, "buy_strength": "1"},
                    {
                        "symbol": "068270",
                        "rank": None,
                        "buy_strength": None,
                        "exclusion_reason": "market_risk",
                        "score_unavailable_reason": "excluded",
                    },
                    {
                        "symbol": "035420",
                        "rank": None,
                        "buy_strength": None,
                        "score_unavailable_reason": "below_minimum_readiness",
                    },
                    {"symbol": "000270", "rank": 2, "buy_strength": "1/2"},
                ],
                "sell": [],
            },
        }
    )

    # ``limit`` is larger than the two ranked rows: the unranked rows that the
    # run stored behind them must still not fill the remaining slots.
    selection = scoring.select(run, limit=20)
    assert selection.symbols == ("005930", "000270")
    assert "068270" not in selection.picks
    assert "035420" not in selection.picks
