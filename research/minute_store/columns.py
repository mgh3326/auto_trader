"""Column order of the research tables; the single source for row tuples."""

from __future__ import annotations

from typing import Final

KR_COLUMNS: Final = (
    "venue",
    "symbol",
    "time_utc",
    "session_date",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "value",
    "value_reason",
    "value_basis",
    "session_segment",
    "source",
    "adjustment",
    "is_padding",
    "venue_pure",
    "batch_id",
    "fetched_at",
)
US_COLUMNS: Final = (
    "venue",
    "symbol",
    "time_utc",
    "session_date",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "trade_count",
    "vwap",
    "session_segment",
    "source",
    "batch_id",
    "fetched_at",
)
LOAD_COLUMNS: Final = (
    "corpus",
    "file_key",
    "target_table",
    "status",
    "rows_expected",
    "rows_read",
    "rows_inserted",
    "reason",
    "batch_id",
)
TABLE_COLUMNS: Final = {"kr_minute_bars": KR_COLUMNS, "us_minute_bars": US_COLUMNS}
TABLE_CONFLICT: Final = {
    "kr_minute_bars": ("venue", "symbol", "time_utc", "source"),
    "us_minute_bars": ("symbol", "time_utc", "source"),
}
