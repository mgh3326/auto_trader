"""Rank the executable plans of one batch using its stored scoring run."""

from collections.abc import Mapping, Sequence
from fractions import Fraction

from app.services.candidate_scoring.arm_rules import price_score


def price_only_ranks(run: Mapping) -> dict[str, int]:
    """Use the same weighted percentile mean as the stored arm comparison."""
    weights = (run.get("rules") or {}).get("buy") or {}
    scores: dict[str, Fraction] = {}
    rows: Sequence[Mapping] = run.get("buy") or ()
    # Match the producer's choice of buy row for a symbol with an add-on.
    preferred = {
        row["symbol"]
        for row in rows
        if row.get("rank") is not None and row.get("row_kind") != "add_on"
    }
    for row in rows:
        symbol = row["symbol"]
        if row.get("rank") is None or (
            row.get("row_kind") == "add_on" and symbol in preferred
        ):
            continue
        score, _ = price_score(row, weights, optional_factors=("intraday_move",))
        if score is not None:
            scores[symbol] = score
    return {
        symbol: rank
        for rank, symbol in enumerate(
            sorted(scores, key=lambda symbol: (-scores[symbol], symbol)), start=1
        )
    }
