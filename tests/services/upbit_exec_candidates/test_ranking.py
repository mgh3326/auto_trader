"""Relative strength vs KRW-BTC and traded value ranks (hk 7356)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.services.upbit_exec_candidates import contracts as c
from app.services.upbit_exec_candidates.ranking import (
    competition_ranks,
    score,
    select_candidates,
)
from tests.services.upbit_exec_candidates._fixtures import price_inputs

pytestmark = pytest.mark.unit


def _universe():
    return [
        # BTC: +1% over 1h, +2% over 24h.
        price_inputs(
            "KRW-BTC", end="102", start_1h="101", start_24h="100", value="900"
        ),
        # AAA: strongest, but smallest traded value.
        price_inputs("KRW-AAA", end="110", start_1h="100", start_24h="100", value="10"),
        # BBB: weaker than BTC, largest value after BTC.
        price_inputs(
            "KRW-BBB", end="100", start_1h="100", start_24h="100", value="500"
        ),
    ]


def test_relative_strength_is_percentage_points_over_btc() -> None:
    scores = score(_universe())
    btc_1h = (Decimal("102") / Decimal("101") - 1) * 100
    aaa_1h = (Decimal("110") / Decimal("100") - 1) * 100
    assert scores["KRW-AAA"].relative_strength_pp["1h"] == (aaa_1h - btc_1h).quantize(
        Decimal("0.0001")
    )
    assert scores["KRW-AAA"].relative_strength_pp["24h"] == Decimal("8.0000")
    assert scores["KRW-BTC"].relative_strength_pp["24h"] == Decimal("0.0000")
    assert scores["KRW-BBB"].relative_strength_pp["24h"] == Decimal("-2.0000")


def test_strength_and_value_ranks_disagree_and_both_are_kept() -> None:
    scores = score(_universe())
    assert scores["KRW-AAA"].strength_rank == {"1h": 1, "24h": 1}
    assert scores["KRW-AAA"].value_rank_24h == 3
    assert scores["KRW-BTC"].value_rank_24h == 1
    assert scores["KRW-BBB"].strength_rank["24h"] == 3


def test_ties_share_a_rank() -> None:
    ranks = competition_ranks(
        {
            "KRW-A": Decimal("1"),
            "KRW-B": Decimal("2"),
            "KRW-C": Decimal("2"),
            "KRW-D": None,
        }
    )
    assert ranks == {"KRW-B": 1, "KRW-C": 1, "KRW-A": 3, "KRW-D": None}


def test_unknowns_are_null_with_closed_reasons_never_zero() -> None:
    scores = score(
        [
            price_inputs("KRW-BTC", end="102", start_1h="101", start_24h="100"),
            price_inputs("KRW-NEW", end="5", start_1h="4", start_24h=None),
            price_inputs(
                "KRW-NULL", end="5", start_1h="4", start_24h="4", null_quote_volume=2
            ),
        ]
    )
    new = scores["KRW-NEW"]
    assert new.relative_strength_pp["24h"] is None
    assert new.strength_rank["24h"] is None
    assert new.unknown["return_24h"] == c.PRICE_NO_START_BAR
    assert new.traded_value_24h_krw is None
    assert new.unknown["traded_value_24h"] == c.PRICE_VALUE_COVERAGE_INCOMPLETE
    assert scores["KRW-NULL"].traded_value_24h_krw is None
    assert (
        scores["KRW-NULL"].unknown["traded_value_24h"]
        == c.PRICE_VALUE_NULL_QUOTE_VOLUME
    )


def test_missing_benchmark_leaves_every_strength_unknown() -> None:
    scores = score(
        [price_inputs("KRW-AAA", end="110", start_1h="100", start_24h="100")]
    )
    assert scores["KRW-AAA"].relative_strength_pp == {"1h": None, "24h": None}
    assert (
        scores["KRW-AAA"].unknown["relative_strength_24h"] == c.PRICE_BENCHMARK_UNKNOWN
    )
    # Traded value does not depend on the benchmark.
    assert scores["KRW-AAA"].value_rank_24h == 1


def test_candidates_are_the_union_of_top_ranks_in_market_order() -> None:
    scores = score(_universe())
    assert select_candidates(scores, 1) == ["KRW-AAA", "KRW-BTC"]
    assert select_candidates(scores, 3) == ["KRW-AAA", "KRW-BBB", "KRW-BTC"]


def test_a_non_positive_start_close_is_unknown_with_a_reason() -> None:
    scores = score(
        [
            price_inputs("KRW-BTC", end="102", start_1h="101", start_24h="100"),
            price_inputs("KRW-ZERO", end="5", start_1h="0", start_24h="4"),
        ]
    )
    assert scores["KRW-ZERO"].returns_pct["1h"] is None
    assert scores["KRW-ZERO"].unknown["return_1h"] == c.PRICE_INVALID_CLOSE


def test_a_market_without_a_recent_bar_stays_in_the_universe_unranked() -> None:
    scores = score(
        [
            price_inputs("KRW-BTC", end="102", start_1h="101", start_24h="100"),
            price_inputs("KRW-QUIET", end=None, start_1h="4", start_24h="4"),
        ]
    )
    quiet = scores["KRW-QUIET"]
    assert quiet.strength_rank == {"1h": None, "24h": None}
    assert quiet.unknown["return_1h"] == c.PRICE_NO_RECENT_BAR
