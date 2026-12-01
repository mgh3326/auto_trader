"""When does a plan's version advance? (hk 8003)

A consumer that follows a plan (Fillwire) is retired when the version it holds is
superseded. A new batch that restates the same plan must therefore keep the
version; only a change to what the plan *does* advances it.

The execution key is every stored field that changes the order or its trigger,
price, size, life or venue. It leaves out what only explains the plan (reason,
rationale, budget, ATR, support/resistance, data cutoff, scoring ids, the input
hash): those move every batch while the order stays the same.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Final

__all__ = ["EXECUTION_FIELDS", "execution_key"]

#: Columns of ``public.level_plans`` that make up a plan's execution.
EXECUTION_FIELDS: Final[tuple[str, ...]] = (
    "state",
    "side",
    "horizon",
    "rule_version",
    "venue",
    "session",
    "account_type",
    "trigger_kind",
    "trigger_params",
    "price_method",
    "price_lower",
    "price_upper",
    "price_params",
    "quantity",
    "valid_until",
    "invalidation_price",
    "stop_price",
    "sell_target_price",
    "judgement",
    "thesis_state",
    "next_review_date",
)


def _normal(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value.normalize(), "f") if value else "0"
    if isinstance(value, datetime):
        # the same instant compares equal whatever offset it was written with
        return value.astimezone(UTC).isoformat() if value.tzinfo else value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Mapping):
        return json.dumps(value, sort_keys=True, separators=(",", ":"))
    return value


def execution_key(values: Mapping[str, Any]) -> tuple[Any, ...]:
    """The comparable execution key of one plan, from column-name values.

    Equal keys mean the same order would be sent; a missing column counts as
    ``None`` so a row stored before v2 never equals a v2 row.
    """
    return tuple(_normal(values.get(name)) for name in EXECUTION_FIELDS)
