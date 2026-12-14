"""Shared candle table helpers.

분봉 읽기 경로의 캐시 채움 INSERT(``kr_intraday``, ``us_intraday_candles_read_service``),
일봉 저장소의 테이블 설정, 애널리스트 컨센서스의 보유 종목 합집합이 쓴다.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import cast

from sqlalchemy import Date, DateTime, Numeric, Text, column, table
from sqlalchemy.dialects.postgresql import Insert, insert


@dataclass(frozen=True, slots=True)
class SyncTableConfig:
    """Market-specific table metadata for candle sync SQL generation."""

    table_name: str  # e.g. "kr_candles_1m", "us_candles_1m"
    partition_col: str  # e.g. "venue", "exchange"


def build_insert_sql(cfg: SyncTableConfig) -> Insert:
    partition = cfg.partition_col
    day = "session_date_kst" if partition == "venue" else "session_date"
    candles = table(
        cfg.table_name,
        column("time", DateTime(timezone=True)),
        column("symbol", Text),
        column(partition, Text),
        *(
            column(name, Numeric(asdecimal=False))
            for name in ("open", "high", "low", "close", "volume", "value")
        ),
        column(day, Date),
        column("session_segment", Text),
        column("source", Text),
        column("retrieved_at", DateTime(timezone=True)),
        column("batch_id", Text),
        schema="public",
    )
    return (
        insert(candles)
        .on_conflict_do_nothing(index_elements=["time", "symbol", partition])
        .returning(candles.c.time)
    )


def build_symbol_union(
    kis_holdings: Sequence[object],
    manual_holdings: Sequence[object],
    *,
    holdings_field: str,
    normalize_fn: Callable[[object], str | None],
) -> set[str]:
    symbols: set[str] = set()

    for item in kis_holdings:
        raw = (
            cast(dict[str, object], item).get(holdings_field)
            if isinstance(item, dict)
            else getattr(item, holdings_field, None)
        )
        symbol = normalize_fn(raw)
        if symbol is not None:
            symbols.add(symbol)

    for holding in manual_holdings:
        symbol = normalize_fn(getattr(holding, "ticker", None))
        if symbol is not None:
            symbols.add(symbol)

    return symbols
