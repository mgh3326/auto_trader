"""Exact cross-sectional midrank percentiles."""

from bisect import bisect_left, bisect_right
from collections.abc import Mapping
from fractions import Fraction


def midrank_percentiles[Key](values: Mapping[Key, Fraction]) -> dict[Key, Fraction]:
    """Scale average ranks to [0, 1]. A singleton has no percentile."""
    if len(values) < 2:
        return {}
    ordered = sorted(values.values())
    return {
        key: Fraction(
            bisect_left(ordered, value) + bisect_right(ordered, value) - 1,
            2 * (len(ordered) - 1),
        )
        for key, value in values.items()
    }
