from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction

from app.services.candidate_scoring.evaluation import diagnostics, net_returns
from app.services.candidate_scoring.ranking import (
    Candidate,
    FactorRule,
    Observation,
    rank_candidates,
)

CUTOFF = datetime(2026, 11, 30, tzinfo=UTC)
BEFORE = CUTOFF - timedelta(days=1)


def observation(value: str, observed_at: datetime = BEFORE) -> Observation:
    return Observation(Decimal(value), BEFORE, observed_at, "fixture")


def test_rank_excludes_future_knowledge_and_preserves_observed_zero():
    rules = {name: FactorRule(Decimal(1), 1) for name in ("momentum", "flow")}
    results = rank_candidates(
        [
            Candidate(
                "A", {"momentum": observation("0"), "flow": observation("4", CUTOFF)}
            ),
            Candidate("B", {"momentum": observation("2")}),
            Candidate("C", {"momentum": observation("2"), "flow": observation("7")}),
            Candidate("D", {"momentum": observation("100")}, observation("1")),
        ],
        CUTOFF,
        rules,
    )
    assert [(row.symbol, row.rank, row.score) for row in results] == [
        ("B", 1, Fraction(3, 4)),
        ("C", 1, Fraction(3, 4)),
        ("A", 3, Fraction(0)),
        ("D", None, None),
    ]
    assert results[0].factors["flow"].reason == "missing"
    assert results[1].factors["flow"].reason == "insufficient_coverage"
    assert results[2].factors["flow"].reason == "observed_at_or_after_cutoff"
    assert results[2].factors["flow"].observation is None
    assert results[3].exclusion == observation("1")


def test_deciles_and_rank_ic_use_net_signed_returns():
    scores = {str(index): Fraction(index) for index in range(10)}
    prices = {str(index): (Decimal(100), Decimal(100 - index)) for index in range(10)}
    returns = net_returns(prices, "sell", Decimal(10))
    stats = diagnostics(scores, returns)
    assert returns["0"] == Fraction(-1, 1000)
    assert stats.sample_size == 10
    assert stats.rank_ic == 1
    assert stats.decile_spread == Fraction(9, 100)
