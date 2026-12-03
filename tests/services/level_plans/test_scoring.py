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


# ---- hk 8005: buy exclusions and holdings state -----------------------------


def _excluding_run(
    *, sell: tuple[str, ...] = (), board_states: dict[str, Any] | None = None
) -> scoring.ScoringRun:
    return scoring.parse_run(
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
                        "exclusion_reason": "market_risk",
                        "score_unavailable_reason": "excluded",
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
                    {"symbol": "000270", "rank": None},
                ],
                "sell": [
                    {"symbol": symbol, "rank": None, "reduce_basis": "-0.5"}
                    for symbol in sell
                ],
                "board_states": board_states or {},
            },
        }
    )


def test_a_watchlisted_symbol_the_run_excluded_is_recorded_not_planned() -> None:
    selection = scoring.select(
        _excluding_run(),
        watchlist=("068270", "035420", "459580", "000270"),
        limit=20,
    )
    assert selection.excluded == {
        "068270": "market_risk",
        "035420": "required_factor_missing:momentum",
        "459580": "stable_list",
        "000270": "not_ranked",
    }
    assert selection.held_excluded == {}
    # They are still listed (so the producer records a watch row) but none of
    # them carries a board pick.
    assert set(selection.excluded) <= set(selection.symbols)
    assert not set(selection.excluded) & set(selection.picks)


def test_a_held_excluded_symbol_keeps_its_reduce_plan() -> None:
    selection = scoring.select(
        _excluding_run(sell=("068270",)), watchlist=("068270",), limit=20
    )
    assert selection.excluded == {}
    assert selection.held_excluded == {"068270": "market_risk"}
    assert selection.picks["068270"].board == "sell"
    assert selection.symbols.count("068270") == 1


def test_a_held_excluded_symbol_off_the_watchlist_is_recorded_too() -> None:
    selection = scoring.select(_excluding_run(sell=("035420",)), limit=20)
    assert selection.held_excluded == {"035420": "required_factor_missing:momentum"}
    assert selection.excluded == {}


def test_an_excluded_symbol_off_the_watchlist_is_still_not_a_candidate() -> None:
    selection = scoring.select(_excluding_run(), watchlist=(), limit=20)
    assert selection.symbols == ("005930",)
    assert selection.excluded == {}


def test_a_nxt_ineligible_excluded_symbol_is_dropped() -> None:
    selection = scoring.select(
        _excluding_run(), watchlist=("068270",), limit=20, eligible={"005930"}
    )
    assert "068270" not in selection.symbols
    assert selection.excluded == {}


@pytest.mark.parametrize(
    ("states", "expected"),
    [
        ({}, "not_recorded"),
        ({"sell": {"state": "not_applicable", "reason": None}}, "not_applicable"),
        (
            {
                "sell": {
                    "state": "unavailable",
                    "reason": "holdings_read_failed",
                    "holdings_accounts": {"a": {"state": "read_failed"}},
                }
            },
            "read_failed",
        ),
        (
            {
                "sell": {
                    "state": "empty",
                    "reason": None,
                    "holdings_accounts": {
                        "a": {"state": "ok"},
                        "b": {"state": "read_failed"},
                    },
                }
            },
            "read_failed",
        ),
        (
            {
                "sell": {
                    "state": "unavailable",
                    "reason": "holdings_snapshot_unavailable",
                }
            },
            "unavailable",
        ),
        (
            {"sell": {"state": "held", "reason": "holdings_snapshot_stale"}},
            "unconfirmed",
        ),
        (
            {
                "sell": {
                    "state": "empty",
                    "reason": "confirmed_empty",
                    "holdings_accounts": {"a": {"state": "confirmed_empty"}},
                }
            },
            "confirmed_empty",
        ),
        (
            {"sell": {"state": "ranked", "reason": None}},
            "ok",
        ),
    ],
)
def test_holdings_state_keeps_a_failed_read_apart_from_zero_holdings(
    states: dict[str, Any], expected: str
) -> None:
    assert scoring.holdings_state(_excluding_run(board_states=states)) == expected


def _buy_run(buy: list[dict[str, Any]]) -> scoring.ScoringRun:
    return scoring.parse_run(
        {
            "id": RUN_ID,
            "market": "kr",
            "cutoff_at": NOW,
            "stored_at": NOW,
            "payload": {"buy": buy, "sell": [], "cash_raising": []},
        }
    )


def test_a_pre_hk8079_buy_row_carries_no_row_kind() -> None:
    assert _run().boards["buy"][0].row_kind is None


def test_a_new_entry_row_and_an_add_on_row_for_one_symbol_yield_one_candidate() -> None:
    run = _buy_run(
        [
            {
                "symbol": "005930",
                "rank": 3,
                "buy_strength": "0.5",
                "row_kind": "add_on",
            },
            {
                "symbol": "005930",
                "rank": 2,
                "buy_strength": "0.25",
                "row_kind": "new_entry",
            },
            {
                "symbol": "000270",
                "rank": 1,
                "buy_strength": "0.75",
                "row_kind": "new_entry",
            },
        ]
    )
    selection = scoring.select(run, watchlist=(), limit=20)
    assert selection.symbols == ("000270", "005930")
    assert selection.picks["005930"].row_kind == "new_entry"
    assert selection.picks["005930"].score == "0.25"


def test_an_add_on_row_is_the_candidate_when_no_new_entry_row_is_ranked() -> None:
    run = _buy_run(
        [{"symbol": "005930", "rank": 1, "buy_strength": "0.5", "row_kind": "add_on"}]
    )
    selection = scoring.select(run, watchlist=(), limit=20)
    assert selection.symbols == ("005930",)
    assert selection.picks["005930"].row_kind == "add_on"


def test_an_unranked_new_entry_row_does_not_exclude_a_ranked_add_on_symbol() -> None:
    run = _buy_run(
        [
            {
                "symbol": "005930",
                "rank": None,
                "buy_strength": None,
                "row_kind": "new_entry",
                "exclusion_reason": "market_risk",
            },
            {
                "symbol": "005930",
                "rank": 1,
                "buy_strength": "0.5",
                "row_kind": "add_on",
            },
        ]
    )
    selection = scoring.select(run, watchlist=("005930",), limit=20)
    assert selection.symbols == ("005930",)
    assert "005930" not in selection.excluded
    assert selection.picks["005930"].row_kind == "add_on"
