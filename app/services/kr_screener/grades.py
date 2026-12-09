"""Versioned KR grades using two within-sector rankings."""

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from itertools import groupby
from statistics import mean

from .catalog import Value

DEFINITION_VERSION = 1
MIN_PEERS = 5
MIN_INPUTS = 2

# Each entry is (Quantus input, local metric, higher is better).
# Unsupported inputs remain visible in the row's missing_inputs.
COMPONENTS: dict[str, tuple[tuple[str, str, bool], ...]] = {
    "value_grade": (
        ("per_ttm", "per", False),
        ("pbr", "pbr", False),
        ("psr_ttm", "psr", False),
        ("evebitda", "ev_ebitda", False),
        ("pfcr", "pfcr", False),
        ("dividendyield", "dividend_yield", True),
    ),
    "growth_grade": (
        ("rv_growth_yoy", "revenue_growth", True),
        ("EPS_growth", "eps_growth", True),
        ("op_growth_yoy", "operating_income_growth", True),
        ("net_profit_growth_yoy", "net_income_growth", True),
    ),
    "profit_grade": (
        ("roe_ttm", "roe", True),
        ("roic", "roic", True),
        ("gpm", "gross_margin", True),
        ("opm", "operating_margin", True),
        ("roce", "roce", True),
    ),
    "quality_grade": (
        ("fscore", "fscore", True),
        ("z_score", "z_score", True),
        ("deptRatio", "debt_ratio", False),
        ("current_ratio", "current_ratio", True),
    ),
    "momentum_grade": (
        ("momentum_3", "rs_63", True),
        ("momentum_6", "rs_126", True),
        ("momentum_12", "rs_252", True),
        ("Log_RS_200", "rs_200", True),
        ("sharpe", "sharpe_252", True),
    ),
}
COMPOSITE = "composite_grade"
GRADE_METRICS = frozenset(COMPONENTS)
_POSITIVE = {"per", "pbr", "psr", "ev_ebitda", "pfcr"}
_LETTERS = ("A+", "A", "A-", "B+", "B", "B-", "C+", "C", "D", "F")


@dataclass(frozen=True)
class GradeRow:
    symbol: str
    sector: str | None
    points: dict[str, Decimal]
    letters: dict[str, str]
    missing_inputs: dict[str, tuple[str, ...]]
    reasons: dict[str, str]


def letter(points: Decimal) -> str:
    return _LETTERS[9 - min(9, int(points // 10))]


def _percentiles(values: dict[str, Decimal]) -> dict[str, Decimal]:
    if len(values) < MIN_PEERS:
        return {}
    scores: dict[str, Decimal] = {}
    offset = 0
    for _, tied in groupby(
        sorted(values, key=values.__getitem__), key=values.__getitem__
    ):
        symbols = list(tied)
        points = Decimal(2 * offset + len(symbols) - 1) * 50 / (len(values) - 1)
        scores.update(dict.fromkeys(symbols, points))
        offset += len(symbols)
    return scores


def _numeric(values: dict[str, Value], metric: str) -> Decimal | None:
    value = values.get(metric)
    if not isinstance(value, Decimal) or not value.is_finite():
        return None
    if metric in _POSITIVE and value <= 0:
        return None
    return value


def compute_grades(universe: dict[str, dict[str, Value]]) -> list[GradeRow]:
    sectors: dict[str, list[str]] = defaultdict(list)
    rows: dict[str, GradeRow] = {}
    for symbol, values in universe.items():
        sector = values.get("sector")
        row = GradeRow(
            symbol,
            sector if isinstance(sector, str) and sector else None,
            {},
            {},
            {},
            {},
        )
        rows[symbol] = row
        if row.sector is not None:
            sectors[row.sector].append(symbol)
        for grade, inputs in COMPONENTS.items():
            row.missing_inputs[grade] = tuple(
                key for key, metric, _ in inputs if _numeric(values, metric) is None
            )
            if row.sector is None:
                row.reasons[grade] = "missing_sector"
        if row.sector is None:
            row.reasons[COMPOSITE] = "missing_sector"

    for symbols in sectors.values():
        for grade, inputs in COMPONENTS.items():
            ranked_inputs: dict[str, list[Decimal]] = defaultdict(list)
            for _, metric, higher in inputs:
                observed = {
                    symbol: value if higher else -value
                    for symbol in symbols
                    if (value := _numeric(universe[symbol], metric)) is not None
                }
                for symbol, percentile in _percentiles(observed).items():
                    ranked_inputs[symbol].append(percentile)
            eligible = {
                symbol: mean(scores)
                for symbol, scores in ranked_inputs.items()
                if len(scores) >= MIN_INPUTS
            }
            ranked = _percentiles(eligible)
            for symbol in symbols:
                row = rows[symbol]
                if symbol in ranked:
                    row.points[grade] = ranked[symbol]
                elif len(symbols) < MIN_PEERS or (symbol in eligible and not ranked):
                    row.reasons[grade] = "small_sector"
                elif len(inputs) - len(row.missing_inputs[grade]) >= MIN_INPUTS:
                    row.reasons[grade] = "insufficient_input_peers"
                else:
                    row.reasons[grade] = "missing_inputs"

        composite = {}
        for symbol in symbols:
            row = rows[symbol]
            if len(row.points) == len(COMPONENTS):
                composite[symbol] = mean(row.points.values())
        ranked = _percentiles(composite)
        for symbol in symbols:
            row = rows[symbol]
            if symbol in ranked:
                row.points[COMPOSITE] = ranked[symbol]
            elif len(symbols) < MIN_PEERS or symbol in composite:
                row.reasons[COMPOSITE] = "small_sector"
            else:
                row.reasons[COMPOSITE] = "missing_grades"

    for row in rows.values():
        row.missing_inputs[COMPOSITE] = tuple(
            key for key in COMPONENTS if key not in row.points
        )
        row.letters.update(
            {grade: letter(points) for grade, points in row.points.items()}
        )
    return list(rows.values())
