"""Trade-journal lookup helpers shared by the US action-report modules.

They live apart from ``action_classifier`` because that module must stay
unwired: only this package's ``__init__`` may import it.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.core.symbol import to_db_symbol


def _journal_value(journal: Mapping[str, Any] | Any | None, *keys: str) -> Any:
    if journal is None:
        return None
    for key in keys:
        if isinstance(journal, Mapping):
            value = journal.get(key)
        else:
            value = getattr(journal, key, None)
        if value is not None:
            return value
    return None


def _journal_map(
    journals_by_symbol: Mapping[str, Mapping[str, Any] | Any] | None,
) -> dict[str, Mapping[str, Any] | Any]:
    return {
        to_db_symbol(symbol.upper()): journal
        for symbol, journal in (journals_by_symbol or {}).items()
        if symbol
    }
