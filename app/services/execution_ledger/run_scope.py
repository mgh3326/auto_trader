"""Market scope of an execution-ledger reconcile run (hk 7902).

A KIS run may read only one market.  The scope is recorded in the existing
``execution_ledger_reconcile_runs.notes`` column as ``markets=kr``,
``markets=us`` or ``markets=kr,us`` (canonical order, no migration).  A run
row without the marker predates this and covered both KIS markets.  Readers
use :func:`covers_market_clause` / :func:`run_covers_market` so a KR-only
success never makes US data look fresh, and the other way round.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any, Final

from sqlalchemy import ColumnElement, and_, or_

KIS_MARKETS: Final[tuple[str, ...]] = ("kr", "us")
SCOPE_PREFIX: Final = "markets="
_SCOPE_RE: Final = re.compile(r"(?:^|[;\s])markets=([a-z,]+)")


def normalize_markets(markets: Iterable[str]) -> tuple[str, ...]:
    """Validate a KIS market selection; return it deduplicated in canonical order."""
    requested = {m.strip().lower() for m in markets if m.strip()}
    unknown = requested - set(KIS_MARKETS)
    if unknown:
        raise ValueError(
            f"unsupported KIS market(s): {','.join(sorted(unknown))} "
            f"(choose from {','.join(KIS_MARKETS)})"
        )
    if not requested:
        raise ValueError("at least one KIS market is required")
    return tuple(m for m in KIS_MARKETS if m in requested)


def format_scope(markets: Iterable[str]) -> str:
    return SCOPE_PREFIX + ",".join(markets)


def build_notes(markets: Iterable[str], *, dry_run: bool) -> str:
    scope = format_scope(markets)
    return f"commit disabled; {scope}" if dry_run else scope


def parse_scope(notes: str | None) -> frozenset[str]:
    """Markets a KIS run covered; a row with no marker covered both (legacy)."""
    match = _SCOPE_RE.search(notes or "")
    if match is None:
        return frozenset(KIS_MARKETS)
    return frozenset(m for m in match.group(1).split(",") if m)


def run_covers_market(notes: str | None, market: str) -> bool:
    return "account_mode=mock" not in (notes or "") and market in parse_scope(notes)


def covers_market_clause(notes_column: Any, market: str) -> ColumnElement[bool]:
    """SQL twin of :func:`run_covers_market` for a ``notes`` column.

    The marker is always written in canonical order, so ``us`` appears either
    alone or after ``kr,``.
    """
    if market not in KIS_MARKETS:
        raise ValueError(f"unsupported KIS market: {market}")
    legacy = or_(notes_column.is_(None), notes_column.not_like(f"%{SCOPE_PREFIX}%"))
    if market == "kr":
        covered = or_(legacy, notes_column.like(f"%{SCOPE_PREFIX}kr%"))
    else:
        covered = or_(
            legacy,
            notes_column.like(f"%{SCOPE_PREFIX}us%"),
            notes_column.like(f"%{SCOPE_PREFIX}kr,us%"),
        )
    return and_(
        or_(notes_column.is_(None), notes_column.not_like("%account_mode=mock%")),
        covered,
    )
