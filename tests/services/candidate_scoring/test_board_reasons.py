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


def test_empty_binance_boards_name_the_reason_not_a_signal():
    payload = build_payload(
        {"buy": [], "sell": []},
        CUTOFF,
        "binance",
        load_policy(),
        {"holdings": "snapshot_unavailable"},
    )
    assert payload["buy"] == []
    assert payload["board_states"]["buy"] == {
        "state": "empty",
        "reason": "no_stored_usdm_daily_bars",
    }
    assert payload["board_states"]["futures_short"]["state"] == "empty"
    assert payload["board_states"]["futures_short"]["reason"] == (
        "no_futures_short_candidates"
    )


def test_empty_sell_board_with_confirmed_holdings_names_no_candidates():
    payload = build_payload(
        {"buy": [], "sell": []},
        CUTOFF,
        "kr",
        load_policy(),
        {"holdings": "snapshot_available"},
    )
    assert payload["board_states"]["sell"] == {
        "state": "empty",
        "reason": "no_sell_candidates",
    }
    assert payload["board_states"]["buy"] == {
        "state": "empty",
        "reason": "no_candidate_source_rows",
    }


def test_unranked_candidates_are_not_reported_as_ranked():
    payload = build_payload(
        {"buy": [Candidate("BTCUSDT", {})], "sell": []},
        CUTOFF,
        "binance",
        load_policy(),
        {"holdings": "snapshot_unavailable"},
    )
    assert payload["board_states"]["buy"] == {
        "state": "empty",
        "reason": "no_ranked_candidates",
    }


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
    assert payload["board_states"]["buy"] == {"state": "ranked", "reason": None}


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
