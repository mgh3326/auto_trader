"""Empty boards name their reason; excluded rows name every exclusion (hk 7584)."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.services.candidate_scoring.policy import load_policy
from app.services.candidate_scoring.ranking import Candidate, Observation
from app.services.candidate_scoring.runs import build_payload

CUTOFF = datetime(2026, 11, 30, tzinfo=UTC)
PRICE_FACTORS = ("momentum", "distance_to_support", "rsi", "volatility", "turnover")


def _observed(value: int) -> dict[str, Observation]:
    known = CUTOFF - timedelta(hours=1)
    return {
        name: Observation(Decimal(value), known, known, "fixture")
        for name in PRICE_FACTORS
    }


def test_empty_binance_boards_say_no_data_with_the_reason():
    payload = build_payload(
        {"buy": [], "sell": []},
        CUTOFF,
        "binance",
        load_policy(),
        {"holdings": "snapshot_unavailable"},
    )
    assert payload["buy"] == []
    assert payload["sell"] == []
    assert payload["board_status"]["buy"] == {
        "state": "no_data",
        "reason": "no_stored_usdm_daily_bars",
        "candidates": 0,
        "ranked": 0,
    }
    assert payload["board_status"]["sell"]["state"] == "no_data"
    assert (
        payload["board_status"]["sell"]["reason"]
        == "holdings_snapshot_unavailable_and_no_watchlist"
    )


def test_empty_sell_board_with_confirmed_holdings_is_no_sell_candidates():
    payload = build_payload(
        {"buy": [], "sell": []},
        CUTOFF,
        "kr",
        load_policy(),
        {"holdings": "snapshot_available"},
    )
    assert payload["board_status"]["sell"]["reason"] == "no_sell_candidates"
    assert payload["board_status"]["buy"]["reason"] == "no_candidate_source_rows"


def test_unranked_candidates_report_the_unavailable_reasons():
    payload = build_payload(
        {"buy": [Candidate("BTCUSDT", {})], "sell": []},
        CUTOFF,
        "binance",
        load_policy(),
        {"holdings": "snapshot_unavailable"},
    )
    status = payload["board_status"]["buy"]
    assert status["state"] == "no_data"
    assert status["reason"] == "no_ranked_candidates"
    assert status["candidates"] == 1
    assert sum(status["unavailable_reasons"].values()) == 1


def test_ranked_board_has_no_reason():
    payload = build_payload(
        {
            "buy": [
                Candidate("AAAUSDT", _observed(1)),
                Candidate("BBBUSDT", _observed(2)),
            ],
            "sell": [],
        },
        CUTOFF,
        "upbit",
        load_policy(),
    )
    status = payload["board_status"]["buy"]
    assert status == {
        "state": "ranked",
        "reason": None,
        "candidates": 2,
        "ranked": 2,
    }


def test_excluded_upbit_row_records_each_applicable_exclusion():
    known = CUTOFF - timedelta(hours=1)
    warning = Observation(Decimal(1), known, known, "upbit:warning")
    payload = build_payload(
        {
            "buy": [
                Candidate("KRW-XRP", _observed(2), warning, 0, "stablecoin"),
                Candidate("KRW-BTC", _observed(3)),
            ],
            "sell": [],
        },
        CUTOFF,
        "upbit",
        load_policy(),
    )
    rows = {row["symbol"]: row for row in payload["buy"]}
    assert rows["KRW-XRP"]["exclusion_reason"] == "market_risk"
    assert rows["KRW-XRP"]["exclusion_details"] == [
        {"reason": "market_risk", "detail": "upbit:warning"},
        {"reason": "stablecoin", "detail": "asset_classification"},
    ]
    assert rows["KRW-BTC"]["exclusion_details"] == []
