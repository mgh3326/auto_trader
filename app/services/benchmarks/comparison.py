"""Compare observed benchmark membership and source ranks."""

from __future__ import annotations

from collections.abc import Mapping

from app.services.benchmarks.store import BenchmarkRun


def compare_membership(
    benchmark: BenchmarkRun,
    ours: Mapping[str, int | None],
    miss_reasons: Mapping[str, str],
    *,
    ours_ranked: bool,
    theirs_ranked: bool,
    not_computable: bool = False,
) -> dict[str, object]:
    if benchmark.status == "failed" or not_computable:
        return {
            "status": "benchmark_failed"
            if benchmark.status == "failed"
            else "not_computable",
            "overlap_at_10": None,
            "overlap_all": None,
            "ours_only": None,
            "theirs_only": None
            if benchmark.status == "failed"
            else [
                {"symbol": symbol, "reason": miss_reasons.get(symbol, "not_computable")}
                for symbol in sorted({row.symbol for row in benchmark.rows})
            ],
        }

    theirs = {row.symbol for row in benchmark.rows}
    overlap_at_10 = None
    if ours_ranked and theirs_ranked:
        ours_top = {
            symbol for symbol, rank in ours.items() if rank is not None and rank <= 10
        }
        theirs_top = {
            row.symbol
            for row in benchmark.rows
            if row.rank is not None and row.rank <= 10
        }
        overlap_at_10 = len(ours_top & theirs_top)
    return {
        "status": "observed_only" if benchmark.status == "partial" else "complete",
        "overlap_at_10": overlap_at_10,
        "overlap_all": len(ours.keys() & theirs),
        "ours_only": sorted(ours.keys() - theirs),
        "theirs_only": [
            {"symbol": symbol, "reason": miss_reasons.get(symbol)}
            for symbol in sorted(theirs - ours.keys())
        ],
    }
