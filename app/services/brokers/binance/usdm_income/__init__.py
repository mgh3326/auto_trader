"""USD-M demo income evidence lane (hk 7369).

Read-only collection of ``GET /fapi/v1/income`` from the Binance USD-M
Futures Demo account into the append-only ``review.binance_usdm_income``
table, with per-holding-window attribution for the TREND-TSMOM lane's
funding/commission cost evidence. Scheduleless: only the manual CLI
``scripts/binance_trend_income.py`` drives it.
"""

from __future__ import annotations

from .attribution import (
    AttributedEntry,
    attribute_entries,
    attribute_entry,
    attribute_records,
    attribute_stored,
    facts_of_entries,
    summarize_positions,
)
from .collector import (
    DEFAULT_MAX_PAGES,
    IncomeClient,
    IncomeWriter,
    collect_income,
)
from .store import income_row_values, insert_income_rows, list_income_records
from .types import (
    ATTRIBUTIONS,
    INCOME_TYPES,
    HoldingWindow,
    IncomeCollectReport,
    IncomeFact,
    IncomeRecord,
    IncomeSummary,
    PositionIncomeSummary,
    UnattributedIncome,
    income_summary_to_json,
    income_time_ms_to_dt,
)

__all__ = [
    "ATTRIBUTIONS",
    "INCOME_TYPES",
    "DEFAULT_MAX_PAGES",
    "AttributedEntry",
    "HoldingWindow",
    "IncomeClient",
    "IncomeCollectReport",
    "IncomeFact",
    "IncomeRecord",
    "IncomeSummary",
    "IncomeWriter",
    "PositionIncomeSummary",
    "UnattributedIncome",
    "attribute_entries",
    "attribute_entry",
    "attribute_records",
    "attribute_stored",
    "collect_income",
    "facts_of_entries",
    "income_row_values",
    "income_summary_to_json",
    "income_time_ms_to_dt",
    "insert_income_rows",
    "list_income_records",
    "summarize_positions",
]
