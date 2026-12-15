"""DB boundary for the daily candle store.

This module knows about the database. It does NOT call external APIs.

Writes (hk 7095) are two statements per batch, so a stored bar's history is
provable from now on:

1. insert the new bars (``first_received_at`` = ``ingested_at``), ``DO NOTHING``
   on an existing bar;
2. for an existing bar whose values differ, and only when the source precedence
   allows the write, append one row to ``<table>_revisions`` and update the bar
   in the same statement. The stored row is locked first, so the recorded previous
   values are the ones replaced, and the revision's ``observed_at`` is the bar's
   new ``ingested_at``.

An identical rewrite writes nothing: no revision, no new ``ingested_at``. The
one exception is the settlement confirmation: when the stored write predates the
bar's settle time (KR 20:00 KST, US the XNYS regular close of the bar's date,
crypto the next UTC midnight) and
the identical value arrives from a provider request that started at or after it,
one revision of kind ``confirmation`` with equal values is appended and
``ingested_at`` advances. The write time alone proves nothing: a value fetched
before the settle time may be written after it, so a row without
``fetch_started_at`` never confirms. A confirmation changes no value, so the
source precedence does not apply to it. This repository is the only writer of the
revision tables.

hk 8568: a stored KRX bar is reconciled to ``krx_official_daily`` once the
official row of its session exists (``reconcile_kr_with_official``). It only
updates a stored bar, never inserts one, and only ``open``/``high``/``low``/
``close``; ``volume``, ``value`` and ``source`` stay as stored. Its revisions
carry a ``krx-official-`` batch id.
"""

from __future__ import annotations

import enum
import logging
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import cast
from uuid import uuid4

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import TextClause

from app.core.numeric_bind import numeric_bind
from app.services.candles_sync_common import SyncTableConfig
from app.services.daily_candles.settlement import KR_DAILY_SETTLEMENT
from app.services.market_events.session_calendar import regular_session_bounds

logger = logging.getLogger(__name__)


class MarketKey(enum.StrEnum):
    US = "us"
    KR = "kr"
    CRYPTO = "crypto"


_TABLE_CONFIGS: dict[MarketKey, SyncTableConfig] = {
    MarketKey.US: SyncTableConfig(table_name="us_candles_1d", partition_col="exchange"),
    MarketKey.KR: SyncTableConfig(table_name="kr_candles_1d", partition_col="venue"),
    # ROB-284: crypto_candles_1d no longer has a `market`/`symbol` partition;
    # identity is `(instrument_id, time)`. The partition_col entry is kept
    # only so legacy KR/US-shape config consumers don't NPE — the crypto
    # write/read paths in this class take a separate code branch and
    # resolve `(symbol, partition)` -> `instrument_id` at the boundary.
    MarketKey.CRYPTO: SyncTableConfig(
        table_name="crypto_candles_1d", partition_col="market"
    ),
}


@dataclass(frozen=True, slots=True)
class DailyCandleRow:
    time_utc: datetime
    symbol: str
    partition: str  # exchange (US) / venue (KR) / market (crypto)
    open: float
    high: float
    low: float
    close: float
    adj_close: float | None
    volume: float
    value: float
    source: str
    #: When the provider request that returned this bar started; the bar cannot
    #: be older than that. ``None`` (unknown) never confirms a stored value.
    fetch_started_at: datetime | None = None


class _RowcountResult:
    rowcount: int | None


@dataclass(frozen=True, slots=True)
class _WritePlan:
    """How one daily table is written. Columns are ``(name, SQL type)``."""

    table: str
    keys: tuple[tuple[str, str], ...]
    values: tuple[tuple[str, str], ...]
    #: Whether an existing row (``t``) may be replaced by the incoming values.
    precedence: str
    #: When the stored bar (``t``) can no longer move, as a timestamptz.
    settled_at: str


def _numeric(*names: str) -> tuple[tuple[str, str], ...]:
    return tuple((name, "numeric") for name in names)


# KR/US: a fallback row is replaceable, a primary source always wins, and a
# source may always rewrite its own row.
_SOURCE_PRECEDENCE = (
    "t.source = 'yahoo_fallback' "
    "OR CAST(:source AS text) = 'kis' "
    "OR CAST(:source AS text) = 'toss_fallback' "
    "OR CAST(:source AS text) = t.source"
)
# Crypto: the original close is kept when the row is already closed with the
# same source.
_CRYPTO_PRECEDENCE = (
    "NOT (t.is_closed = TRUE AND CAST(:is_closed AS boolean) = TRUE "
    "AND t.source = CAST(:source AS text))"
)
_SOURCE_COLUMN = (("source", "text"),)

# When a stored bar's value is final: the same bar end ``retro_v1`` reads. KR and
# crypto follow from the bar's own market date. US is that date's XNYS regular
# close (half days and DST), computed per row and bound as ``:settled_at``; it is
# NULL for a day that is not a confirmed session, which confirms nothing.
_KR_SETTLED_AT = (
    f"(CAST(t.time AT TIME ZONE 'Asia/Seoul' AS date) + TIME '{KR_DAILY_SETTLEMENT:%H:%M}') "
    "AT TIME ZONE 'Asia/Seoul'"
)
_US_SETTLED_AT = "CAST(:settled_at AS timestamptz)"
_CRYPTO_SETTLED_AT = (
    "CAST(CAST(t.time AT TIME ZONE 'UTC' AS date) + 1 AS timestamp) AT TIME ZONE 'UTC'"
)

_WRITE_PLANS: dict[MarketKey, _WritePlan] = {
    MarketKey.KR: _WritePlan(
        table="kr_candles_1d",
        keys=(("time", "timestamptz"), ("symbol", "text"), ("venue", "text")),
        values=_numeric("open", "high", "low", "close", "volume", "value")
        + _SOURCE_COLUMN,
        precedence=_SOURCE_PRECEDENCE,
        settled_at=_KR_SETTLED_AT,
    ),
    MarketKey.US: _WritePlan(
        table="us_candles_1d",
        keys=(("time", "timestamptz"), ("symbol", "text"), ("exchange", "text")),
        values=_numeric("open", "high", "low", "close", "adj_close", "volume", "value")
        + _SOURCE_COLUMN,
        precedence=_SOURCE_PRECEDENCE,
        settled_at=_US_SETTLED_AT,
    ),
    MarketKey.CRYPTO: _WritePlan(
        table="crypto_candles_1d",
        keys=(("instrument_id", "bigint"), ("time", "timestamptz")),
        values=_numeric("open", "high", "low", "close", "base_volume", "quote_volume")
        + (("is_closed", "boolean"),)
        + _SOURCE_COLUMN,
        precedence=_CRYPTO_PRECEDENCE,
        settled_at=_CRYPTO_SETTLED_AT,
    ),
}


def _us_close(
    bar_time: datetime, closes: dict[date, datetime | None]
) -> datetime | None:
    """The XNYS regular close of a US bar's date; ``closes`` caches one batch."""
    day = bar_time.astimezone(UTC).date()
    if day not in closes:
        bounds = regular_session_bounds("us", day)
        closes[day] = None if bounds is None else bounds[1]
    return closes[day]


def _build_insert_sql(plan: _WritePlan) -> TextClause:
    """Insert new bars only; the receipt time equals the first write time."""
    names = [name for name, _ in (*plan.keys, *plan.values)]
    keys = ", ".join(name for name, _ in plan.keys)
    placeholders = ", ".join(f":{name}" for name in names)
    return text(
        f"""
        INSERT INTO public.{plan.table} (
            {", ".join(names)}, ingested_at, first_received_at
        ) VALUES (
            {placeholders}, statement_timestamp(), statement_timestamp()
        )
        ON CONFLICT ({keys}) DO NOTHING
        """
    )


def _build_change_sql(
    plan: _WritePlan, *, keep: frozenset[str] = frozenset()
) -> TextClause:
    """Record and apply a change, or one settlement confirmation, of a stored bar.

    A change needs differing values and the source precedence. A confirmation
    needs equal values, a stored write from before the settle time, a provider
    request that started at or after it, and a current time at or after it; it
    advances only ``ingested_at``. Anything else writes nothing. Columns in ``keep`` are neither compared nor updated: their stored
    value is carried into the revision unchanged. ``clock_timestamp()`` is read
    after the row lock is held, so one bar's revisions never go back in time.
    """
    values = [name for name, _ in plan.values]
    written = [(name, kind) for name, kind in plan.values if name not in keep]
    key_match = " AND ".join(
        f"t.{name} = CAST(:{name} AS {kind})" for name, kind in plan.keys
    )
    stored = ", ".join(f"t.{name}" for name, _ in written)
    incoming = ", ".join(f"CAST(:{name} AS {kind})" for name, kind in written)
    differs = f"(({stored}) IS DISTINCT FROM ({incoming}))"
    keys = [name for name, _ in plan.keys]
    new_values = [
        f"held.{name}"
        if name in keep
        else f"CASE WHEN held.differs THEN CAST(:{name} AS {kind}) ELSE held.{name} END"
        for name, kind in plan.values
    ]
    log_columns = [
        *keys,
        *(f"prev_{name}" for name in values),
        "prev_ingested_at",
        *(f"new_{name}" for name in values),
        "observed_at",
        "batch_id",
        "kind",
    ]
    log_values = [
        *(f"held.{name}" for name in keys),
        *(f"held.{name}" for name in values),
        "held.ingested_at",
        *new_values,
        "clock_timestamp()",
        "CAST(:batch_id AS text)",
        "CASE WHEN held.differs THEN 'change' ELSE 'confirmation' END",
    ]
    returning = ", ".join([*keys, *(f"new_{n}" for n in values), "observed_at"])
    assignments = ", ".join(f"{name} = revision.new_{name}" for name, _ in written)
    target_match = " AND ".join(
        f"c.{name} = CAST(:{name} AS {kind}) AND c.{name} = revision.{name}"
        for name, kind in plan.keys
    )
    return text(
        f"""
        WITH held AS (
            SELECT {", ".join(f"t.{n}" for n in (*keys, *values))}, t.ingested_at,
                   {differs} AS differs
            FROM public.{plan.table} AS t
            WHERE {key_match}
              AND (
                  ({differs} AND ({plan.precedence}))
                  OR (
                      NOT {differs}
                      AND t.ingested_at < {plan.settled_at}
                      AND CAST(:fetch_started_at AS timestamptz) >= {plan.settled_at}
                      AND clock_timestamp() >= {plan.settled_at}
                  )
              )
            FOR UPDATE
        ), revision AS (
            INSERT INTO public.{plan.table}_revisions ({", ".join(log_columns)})
            SELECT {", ".join(log_values)}
            FROM held
            RETURNING {returning}
        )
        UPDATE public.{plan.table} AS c
        SET {assignments}, ingested_at = revision.observed_at
        FROM revision
        WHERE {target_match}
        """
    )


# hk 8568. The stored bar is KIS split-adjusted, the official row is the raw
# exchange price. After-hours trading cannot move an open, and a bar re-adjusted
# for a later corporate action has another one: equal opens are the condition.
_KR_OFFICIAL_PLAN = replace(
    _WRITE_PLANS[MarketKey.KR], precedence="t.open = CAST(:open AS numeric)"
)
_KR_OFFICIAL_KEPT = frozenset({"volume", "value", "source"})

# Stored KRX bars that disagree with the official row of their session. A session
# with no regular trade reports open/high/low as 0; only its close is compared.
_KR_OFFICIAL_DIFF_SQL = """
    SELECT c.time, c.symbol, c.open AS stored_open,
           o.open_price, o.high_price, o.low_price, o.close_price
    FROM public.krx_official_daily AS o
    JOIN public.kr_candles_1d AS c
      ON c.symbol = o.symbol AND c.venue = 'KRX'
     AND CAST(c.time AT TIME ZONE 'Asia/Seoul' AS date) = o.session_date
    WHERE o.session_date BETWEEN :start AND :end
      AND c.time >= :time_floor AND c.time < :time_ceiling
      AND o.close_price > 0
      AND (
          c.close <> o.close_price
          OR (
              o.open_price > 0 AND o.high_price > 0 AND o.low_price > 0
              AND (c.open, c.high, c.low)
                  IS DISTINCT FROM (o.open_price, o.high_price, o.low_price)
          )
      )
    ORDER BY c.time, c.symbol
    FOR UPDATE OF c
"""


@dataclass(frozen=True, slots=True)
class OfficialReconcileResult:
    #: Stored bars given the official open/high/low/close.
    corrected: int
    #: Differing bars left alone: the official row has no regular-session prices,
    #: or its open is not the stored open.
    left_unverified: int
    corrected_symbols: tuple[str, ...] = field(default=(), compare=False)


def _can_take_official(
    stored_open: Decimal, official: tuple[Decimal | None, ...]
) -> bool:
    return (
        all(price is not None and price > 0 for price in official)
        and stored_open == official[0]
    )


def _recent_time_floor(count: int, *, now: datetime) -> datetime:
    """Lower time bound for chunk exclusion on daily-candle reads.

    Sized generously (>= 400 days, or count*3 calendar days) so the bounded
    window never returns fewer rows than the unbounded LIMIT would for
    realistic history — chunk exclusion is a speed hint, not a data filter.
    """
    window_days = max(400, int(count) * 3)
    return now - timedelta(days=window_days)


def _crypto_venue_for_partition(partition: str) -> str:
    """Map a legacy crypto ``partition`` label to its ``crypto_instruments.venue`` value.

    Upbit quote partitions such as ``upbit_krw`` and ``upbit_usdt`` map to
    ``venue='upbit'``. Children B/C will add Binance/Alpaca mappings via
    additional rows in ``crypto_instruments``.
    """
    return "upbit" if partition == "upbit_krw" else partition.split("_")[0]


def _build_kr_us_recent_sql(partition_col: str, adj_close_select: str) -> str:
    return f"""
        SELECT time, symbol, {partition_col} AS partition,
               open, high, low, close, {adj_close_select}volume, value, source
        FROM public.{{table_name}}
        WHERE symbol = :symbol AND {partition_col} = :partition
          AND time >= :time_floor
        ORDER BY time DESC
        LIMIT :count
    """


_CRYPTO_RECENT_SQL = """
    SELECT time, :symbol AS symbol, :partition AS partition,
           open, high, low, close,
           NULL::numeric AS adj_close,
           base_volume AS volume, quote_volume AS value, source
    FROM public.crypto_candles_1d
    WHERE instrument_id = :iid
      AND time >= :time_floor
    ORDER BY time DESC
    LIMIT :count
"""


_CRYPTO_RECENT_BATCH_SQL = """
    SELECT symbol, time, open, high, low, close, adj_close,
           volume, value, source
    FROM (
        SELECT ci.venue_symbol AS symbol, c.time, c.open, c.high, c.low, c.close,
               NULL::numeric AS adj_close,
               c.base_volume AS volume, c.quote_volume AS value, c.source,
               ROW_NUMBER() OVER (
                   PARTITION BY c.instrument_id ORDER BY c.time DESC
               ) AS row_number
        FROM public.crypto_candles_1d AS c
        JOIN public.crypto_instruments AS ci ON ci.id = c.instrument_id
        WHERE c.instrument_id IN :instrument_ids
          AND c.time >= :time_floor
          AND c.is_closed = TRUE
    ) AS recent
    WHERE row_number <= :count
    ORDER BY symbol, time DESC
"""


class DailyCandlesRepository:
    def __init__(self, *, session: AsyncSession, batch_id: str | None = None) -> None:
        self._session = session
        #: Stamped on every revision this instance appends.
        self._batch_id = batch_id or f"daily-upsert-{uuid4().hex}"

    @property
    def session(self) -> AsyncSession:
        """Expose the underlying session for callers that need to run their own queries.

        Used by the daily-candle sync orchestrator for universe-resolution queries
        that should share the repository's session and transaction context.
        """
        return self._session

    @staticmethod
    def _config(market: MarketKey) -> SyncTableConfig:
        return _TABLE_CONFIGS[market]

    @staticmethod
    def _supports_adj_close(market: MarketKey) -> bool:
        return market == MarketKey.US

    async def upsert_rows(
        self,
        *,
        market: MarketKey,
        rows: list[DailyCandleRow],
        update_adj_close: bool = True,
    ) -> int:
        """Upsert daily candle rows and record every change of a stored bar.

        ``update_adj_close=False`` (US only) keeps ``adj_close`` out of the
        update and of the change comparison, so a frame without adjusted closes
        (plain Yahoo/Toss write-back) does not null existing ``yahoo_fallback``
        values. New rows still insert ``adj_close`` (as NULL).

        Returns the affected-row count the driver reports (0 for a multi-row
        batch, which asyncpg does not count).
        """
        if not rows:
            return 0

        if market == MarketKey.CRYPTO:
            # ROB-284: crypto_candles_1d uses instrument_id FK; resolve at
            # the boundary so callers continue to pass legacy (symbol,
            # partition).
            return await self._upsert_crypto_rows(rows=rows)

        cfg = self._config(market)
        keep_adj_close = self._supports_adj_close(market) and not update_adj_close
        payload: list[dict[str, object]] = []
        us_closes: dict[date, datetime | None] = {}
        for row in rows:
            entry: dict[str, object] = {
                "time": row.time_utc,
                "symbol": row.symbol,
                cfg.partition_col: row.partition,
                "open": row.open,
                "high": row.high,
                "low": row.low,
                "close": row.close,
                "volume": row.volume,
                "value": row.value,
                "source": row.source,
                "fetch_started_at": row.fetch_started_at,
            }
            if self._supports_adj_close(market):
                entry["adj_close"] = row.adj_close
            if market == MarketKey.US:
                entry["settled_at"] = _us_close(row.time_utc, us_closes)
            payload.append(entry)

        return await self._write(
            _WRITE_PLANS[market],
            payload,
            keep=frozenset({"adj_close"}) if keep_adj_close else frozenset(),
        )

    async def _write(
        self,
        plan: _WritePlan,
        payload: list[dict[str, object]],
        *,
        keep: frozenset[str] = frozenset(),
    ) -> int:
        """Insert the new bars, then record and apply the changed ones."""
        # Every KR/US/crypto daily write comes through here: a float bound to a
        # numeric column must become its exact decimal text first (see numeric_bind).
        batch = [
            {
                **{key: numeric_bind(value) for key, value in entry.items()},
                "batch_id": self._batch_id,
            }
            for entry in payload
        ]
        total = 0
        for statement in (
            _build_insert_sql(plan),
            _build_change_sql(plan, keep=keep),
        ):
            result = cast(
                "_RowcountResult",
                cast(object, await self._session.execute(statement, batch)),
            )
            total += max(int(result.rowcount or 0), 0)
        return total

    async def reconcile_kr_with_official(
        self, *, start: date, end: date
    ) -> OfficialReconcileResult:
        """Give stored KRX bars of ``[start, end]`` their official OHLC (hk 8568).

        Reads ``krx_official_daily`` and writes nothing for a session without an
        official row. Each correction appends a ``change`` revision; a second run
        finds nothing to correct. The caller commits.
        """
        result = await self._session.execute(
            text(_KR_OFFICIAL_DIFF_SQL),
            {
                "start": start,
                "end": end,
                # Chunk exclusion only; the KST date join decides the session.
                "time_floor": datetime.combine(start, time(), UTC) - timedelta(days=1),
                "time_ceiling": datetime.combine(end, time(), UTC) + timedelta(days=2),
            },
        )
        corrections: list[dict[str, object]] = []
        left_unverified = 0
        corrected_symbols: set[str] = set()
        for row in result.mappings().all():
            official = (
                row["open_price"],
                row["high_price"],
                row["low_price"],
                row["close_price"],
            )
            if not _can_take_official(row["stored_open"], official):
                left_unverified += 1
                continue
            corrected_symbols.add(row["symbol"])
            corrections.append(
                {
                    "time": row["time"],
                    "symbol": row["symbol"],
                    "venue": "KRX",
                    **dict(
                        zip(("open", "high", "low", "close"), official, strict=True)
                    ),
                    "batch_id": f"krx-official-{self._batch_id}",
                    # Not a provider response: it never confirms a stored value.
                    "fetch_started_at": None,
                }
            )
        if corrections:
            await self._session.execute(
                _build_change_sql(_KR_OFFICIAL_PLAN, keep=_KR_OFFICIAL_KEPT),
                corrections,
            )
        return OfficialReconcileResult(
            corrected=len(corrections),
            left_unverified=left_unverified,
            corrected_symbols=tuple(sorted(corrected_symbols)),
        )

    async def resolve_crypto_instrument_ids(
        self, *, symbols: list[str], partition: str
    ) -> dict[str, int]:
        """Batch-resolve legacy ``(symbol, partition)`` -> ``instrument_id``.

        Single ``SELECT ... WHERE venue_symbol IN (:symbols)`` so a fan-out over
        many crypto symbols collapses to one round-trip. Unknown symbols are
        silently absent; callers that need fail-on-unknown must look them up
        explicitly via :meth:`_resolve_instrument_id`.
        """
        normalized = sorted(
            {str(symbol).strip().upper() for symbol in symbols if symbol}
        )
        if not normalized:
            return {}
        venue = _crypto_venue_for_partition(partition)
        sql = text(
            "SELECT venue_symbol, id FROM crypto_instruments "
            "WHERE venue = :venue AND product = 'spot' "
            "AND venue_symbol IN :symbols"
        ).bindparams(bindparam("symbols", expanding=True))
        result = await self._session.execute(
            sql,
            {
                "venue": venue,
                "symbols": normalized,
            },
        )
        resolved_map = {str(row.venue_symbol): int(row.id) for row in result}
        missing = [s for s in normalized if s not in resolved_map]
        if missing:
            logger.warning(
                "Crypto instrument lookup returned incomplete results for venue=%r (partition=%r): "
                "requested %d symbols, found %d, missing %d symbol(s) (e.g. %s). "
                "Verify crypto_instruments table is seeded with venue=%r.",
                venue,
                partition,
                len(normalized),
                len(resolved_map),
                len(missing),
                missing[:5],
                venue,
            )
        return resolved_map

    async def _resolve_instrument_id(self, *, symbol: str, partition: str) -> int:
        """Single-symbol identity resolver. Raises ``LookupError`` if not seeded."""
        resolved = await self.resolve_crypto_instrument_ids(
            symbols=[symbol], partition=partition
        )
        iid = resolved.get(str(symbol).strip().upper())
        if iid is None:
            venue = _crypto_venue_for_partition(partition)
            raise LookupError(
                f"No crypto_instruments row for venue={venue!r} symbol={symbol!r}; "
                "seed the instrument before writing candles."
            )
        return iid

    async def fetch_recent_crypto_by_instrument_id(
        self,
        *,
        instrument_id: int,
        symbol: str,
        partition: str,
        count: int,
    ) -> list[DailyCandleRow]:
        """Read crypto daily candles directly by instrument_id (no identity lookup)."""
        sql = text(_CRYPTO_RECENT_SQL)
        result = await self._session.execute(
            sql,
            {
                "iid": int(instrument_id),
                "symbol": symbol,
                "partition": partition,
                "count": int(count),
                "time_floor": _recent_time_floor(int(count), now=datetime.now(UTC)),
            },
        )
        out: list[DailyCandleRow] = []
        for row in result.mappings().all():
            out.append(
                DailyCandleRow(
                    time_utc=row["time"],
                    symbol=row["symbol"],
                    partition=row["partition"],
                    open=float(row["open"]),
                    high=float(row["high"]),
                    low=float(row["low"]),
                    close=float(row["close"]),
                    adj_close=None,
                    volume=(float(row["volume"]) if row["volume"] is not None else 0.0),
                    value=float(row["value"]) if row["value"] is not None else 0.0,
                    source=row["source"],
                )
            )
        return list(reversed(out))

    async def upsert_crypto_rows_by_instrument_id(
        self, *, instrument_id: int, rows: list[DailyCandleRow]
    ) -> int:
        """Upsert crypto daily candles directly by instrument_id.

        Conflict policy preserves the original close when the existing row is
        already closed with the same source. A change that is applied appends a
        revision, as for KR/US.
        """
        if not rows:
            return 0
        payload = [
            {
                "instrument_id": int(instrument_id),
                "time": row.time_utc,
                "open": row.open,
                "high": row.high,
                "low": row.low,
                "close": row.close,
                "base_volume": row.volume,
                "quote_volume": row.value,
                "is_closed": True,
                "source": row.source,
                "fetch_started_at": row.fetch_started_at,
            }
            for row in rows
        ]
        return await self._write(_WRITE_PLANS[MarketKey.CRYPTO], payload)

    async def _upsert_crypto_rows(self, *, rows: list[DailyCandleRow]) -> int:
        if not rows:
            return 0

        # Group rows by (symbol, partition) so unique identities resolve once,
        # not once per row.
        identities_by_pair: dict[tuple[str, str], int] = {}
        for row in rows:
            pair = (str(row.symbol).strip().upper(), str(row.partition))
            if pair not in identities_by_pair:
                identities_by_pair[pair] = await self._resolve_instrument_id(
                    symbol=pair[0], partition=pair[1]
                )

        total = 0
        for (symbol, partition), iid in identities_by_pair.items():
            identity_rows = [
                row
                for row in rows
                if str(row.symbol).strip().upper() == symbol
                and str(row.partition) == partition
            ]
            total += await self.upsert_crypto_rows_by_instrument_id(
                instrument_id=iid, rows=identity_rows
            )
        return total

    async def latest_time_utc(
        self, *, market: MarketKey, symbol: str, partition: str
    ) -> datetime | None:
        if market == MarketKey.CRYPTO:
            # ROB-284: resolve instrument first; this avoids touching the
            # legacy (symbol, market) shape that the table no longer has.
            try:
                iid = await self._resolve_instrument_id(
                    symbol=symbol, partition=partition
                )
            except LookupError as exc:
                logger.warning(
                    "latest_time_utc(market=CRYPTO) failed to resolve instrument_id for symbol=%r partition=%r: %s",
                    symbol,
                    partition,
                    exc,
                )
                return None
            sql = text(
                "SELECT MAX(time) AS latest FROM public.crypto_candles_1d "
                "WHERE instrument_id = :iid"
            )
            result = await self._session.execute(sql, {"iid": iid})
            row = result.first()
            if row is None or row.latest is None:
                return None
            return row.latest

        cfg = self._config(market)
        sql = text(
            f"""
            SELECT MAX(time) AS latest
            FROM public.{cfg.table_name}
            WHERE symbol = :symbol AND {cfg.partition_col} = :partition
            """
        )
        result = await self._session.execute(
            sql, {"symbol": symbol, "partition": partition}
        )
        row = result.first()
        if row is None or row.latest is None:
            return None
        return row.latest

    async def fetch_range(
        self,
        *,
        market: MarketKey,
        symbol: str,
        partition: str,
        start: datetime,
        end: datetime,
    ) -> list[DailyCandleRow]:
        """Fetch daily candles with ``start <= time <= end`` (ascending).

        Read-only window query used for deterministic forecast resolution
        (ROB-650): unlike ``fetch_recent`` (latest-N), this returns exactly the
        rows inside the resolution window regardless of how far in the past it
        sits, so the same forecast resolves to the same outcome whenever it is
        run.
        """
        if market == MarketKey.CRYPTO:
            try:
                iid = await self._resolve_instrument_id(
                    symbol=symbol, partition=partition
                )
            except LookupError as exc:
                logger.warning(
                    "fetch_range(market=CRYPTO) failed to resolve instrument_id for symbol=%r partition=%r: %s",
                    symbol,
                    partition,
                    exc,
                )
                return []
            sql = text(
                """
                SELECT time, :symbol AS symbol, :partition AS partition,
                       open, high, low, close,
                       NULL::numeric AS adj_close,
                       base_volume AS volume, quote_volume AS value, source
                FROM public.crypto_candles_1d
                WHERE instrument_id = :iid AND time >= :start AND time <= :end
                ORDER BY time ASC
                """
            )
            result = await self._session.execute(
                sql,
                {
                    "iid": iid,
                    "symbol": symbol,
                    "partition": partition,
                    "start": start,
                    "end": end,
                },
            )
            out: list[DailyCandleRow] = []
            for row in result.mappings().all():
                out.append(
                    DailyCandleRow(
                        time_utc=row["time"],
                        symbol=row["symbol"],
                        partition=row["partition"],
                        open=float(row["open"]),
                        high=float(row["high"]),
                        low=float(row["low"]),
                        close=float(row["close"]),
                        adj_close=None,
                        volume=float(row["volume"])
                        if row["volume"] is not None
                        else 0.0,
                        value=float(row["value"]) if row["value"] is not None else 0.0,
                        source=row["source"],
                    )
                )
            return out

        cfg = self._config(market)
        adj_close_select = (
            "adj_close, " if self._supports_adj_close(market) else "NULL AS adj_close, "
        )
        sql = text(
            f"""
            SELECT time, symbol, {cfg.partition_col} AS partition,
                   open, high, low, close, {adj_close_select}volume, value, source
            FROM public.{cfg.table_name}
            WHERE symbol = :symbol AND {cfg.partition_col} = :partition
              AND time >= :start AND time <= :end
            ORDER BY time ASC
            """
        )
        result = await self._session.execute(
            sql,
            {"symbol": symbol, "partition": partition, "start": start, "end": end},
        )
        out = []
        for row in result.mappings().all():
            out.append(
                DailyCandleRow(
                    time_utc=row["time"],
                    symbol=row["symbol"],
                    partition=row["partition"],
                    open=float(row["open"]),
                    high=float(row["high"]),
                    low=float(row["low"]),
                    close=float(row["close"]),
                    adj_close=(
                        float(row["adj_close"])
                        if row["adj_close"] is not None
                        else None
                    ),
                    volume=float(row["volume"]),
                    value=float(row["value"]),
                    source=row["source"],
                )
            )
        return out

    async def fetch_range_many(
        self,
        *,
        market: MarketKey,
        symbols: list[str],
        partition: str,
        start: datetime,
        end: datetime,
    ) -> dict[str, list[DailyCandleRow]]:
        """Fetch one ``[start, end]`` window for many symbols in a constant
        number of statements.

        KR/US resolve in a single candle query (``symbol IN`` + partition +
        time bounds). Crypto needs one bounded identity lookup plus one candle
        query because its table is keyed by ``instrument_id``. Row mapping,
        ordering (time ascending) and empty-window semantics match
        ``fetch_range`` exactly — the caller slices per-symbol calendar
        windows out of the returned lists.
        """
        seen: list[str] = []
        seen_set: set[str] = set()
        for symbol in symbols:
            if symbol not in seen_set:
                seen_set.add(symbol)
                seen.append(symbol)
        out: dict[str, list[DailyCandleRow]] = {symbol: [] for symbol in seen}
        if not seen:
            return out

        if market == MarketKey.CRYPTO:
            norm_to_requested: dict[str, str] = {}
            for requested in seen:
                norm_to_requested.setdefault(str(requested).strip().upper(), requested)
            instrument_ids = await self.resolve_crypto_instrument_ids(
                symbols=seen, partition=partition
            )
            if not instrument_ids:
                return out
            by_id: dict[int, str] = {}
            for normalized, iid in instrument_ids.items():
                requested = norm_to_requested.get(normalized)
                if requested is not None:
                    by_id[iid] = requested
            sql = text(
                """
                SELECT instrument_id, time, :partition AS partition,
                       open, high, low, close,
                       NULL::numeric AS adj_close,
                       base_volume AS volume, quote_volume AS value, source
                FROM public.crypto_candles_1d
                WHERE instrument_id IN :instrument_ids
                  AND time >= :start AND time <= :end
                ORDER BY instrument_id ASC, time ASC
                """
            ).bindparams(bindparam("instrument_ids", expanding=True))
            result = await self._session.execute(
                sql,
                {
                    "instrument_ids": list(by_id),
                    "partition": partition,
                    "start": start,
                    "end": end,
                },
            )
            for row in result.mappings().all():
                symbol = by_id.get(row["instrument_id"])
                if symbol is None:
                    continue
                out[symbol].append(
                    DailyCandleRow(
                        time_utc=row["time"],
                        symbol=symbol,
                        partition=row["partition"],
                        open=float(row["open"]),
                        high=float(row["high"]),
                        low=float(row["low"]),
                        close=float(row["close"]),
                        adj_close=None,
                        volume=float(row["volume"])
                        if row["volume"] is not None
                        else 0.0,
                        value=float(row["value"]) if row["value"] is not None else 0.0,
                        source=row["source"],
                    )
                )
            return out

        cfg = self._config(market)
        adj_close_select = (
            "adj_close, " if self._supports_adj_close(market) else "NULL AS adj_close, "
        )
        sql = text(
            f"""
            SELECT time, symbol, {cfg.partition_col} AS partition,
                   open, high, low, close, {adj_close_select}volume, value, source
            FROM public.{cfg.table_name}
            WHERE symbol IN :symbols AND {cfg.partition_col} = :partition
              AND time >= :start AND time <= :end
            ORDER BY symbol ASC, time ASC
            """
        ).bindparams(bindparam("symbols", expanding=True))
        result = await self._session.execute(
            sql,
            {"symbols": seen, "partition": partition, "start": start, "end": end},
        )
        for row in result.mappings().all():
            out.setdefault(str(row["symbol"]), []).append(
                DailyCandleRow(
                    time_utc=row["time"],
                    symbol=str(row["symbol"]),
                    partition=str(row["partition"]),
                    open=float(row["open"]),
                    high=float(row["high"]),
                    low=float(row["low"]),
                    close=float(row["close"]),
                    adj_close=(
                        float(row["adj_close"])
                        if row["adj_close"] is not None
                        else None
                    ),
                    volume=float(row["volume"]),
                    value=float(row["value"]),
                    source=row["source"],
                )
            )
        return out

    async def fetch_recent(
        self, *, market: MarketKey, symbol: str, partition: str, count: int
    ) -> list[DailyCandleRow]:
        if market == MarketKey.CRYPTO:
            # ROB-284: JOIN crypto_instruments back to reconstruct the
            # legacy (symbol, partition) shape consumers expect.
            try:
                iid = await self._resolve_instrument_id(
                    symbol=symbol, partition=partition
                )
            except LookupError:
                return []
            sql = text(_CRYPTO_RECENT_SQL)
            result = await self._session.execute(
                sql,
                {
                    "iid": iid,
                    "symbol": symbol,
                    "partition": partition,
                    "count": int(count),
                    "time_floor": _recent_time_floor(int(count), now=datetime.now(UTC)),
                },
            )
            out: list[DailyCandleRow] = []
            for row in result.mappings().all():
                out.append(
                    DailyCandleRow(
                        time_utc=row["time"],
                        symbol=row["symbol"],
                        partition=row["partition"],
                        open=float(row["open"]),
                        high=float(row["high"]),
                        low=float(row["low"]),
                        close=float(row["close"]),
                        adj_close=None,
                        volume=float(row["volume"])
                        if row["volume"] is not None
                        else 0.0,
                        value=float(row["value"]) if row["value"] is not None else 0.0,
                        source=row["source"],
                    )
                )
            return list(reversed(out))

        cfg = self._config(market)
        adj_close_select = (
            "adj_close, " if self._supports_adj_close(market) else "NULL AS adj_close, "
        )
        sql = text(
            _build_kr_us_recent_sql(cfg.partition_col, adj_close_select).format(
                table_name=cfg.table_name
            )
        )
        result = await self._session.execute(
            sql,
            {
                "symbol": symbol,
                "partition": partition,
                "count": int(count),
                "time_floor": _recent_time_floor(int(count), now=datetime.now(UTC)),
            },
        )
        out = []
        for row in result.mappings().all():
            out.append(
                DailyCandleRow(
                    time_utc=row["time"],
                    symbol=row["symbol"],
                    partition=row["partition"],
                    open=float(row["open"]),
                    high=float(row["high"]),
                    low=float(row["low"]),
                    close=float(row["close"]),
                    adj_close=(
                        float(row["adj_close"])
                        if row["adj_close"] is not None
                        else None
                    ),
                    volume=float(row["volume"]),
                    value=float(row["value"]),
                    source=row["source"],
                )
            )
        return list(reversed(out))  # ascending order for consumers

    async def fetch_recent_batch(
        self,
        *,
        market: MarketKey,
        symbols: list[str],
        partition: str | None,
        count: int,
    ) -> dict[str, list[DailyCandleRow]]:
        """Read recent daily candles for many symbols in one bounded query.

        This is a read-only batch primitive for projection paths.  Unlike
        ``fetch_recent``, it never resolves or fetches one symbol at a time.
        Crypto needs one bounded identity lookup plus one candle query because
        its table is keyed by ``instrument_id``; KR/US use one windowed query.
        """
        normalized = sorted(
            {str(symbol).strip().upper() for symbol in symbols if symbol}
        )
        if not normalized:
            return {}

        out: dict[str, list[DailyCandleRow]] = {symbol: [] for symbol in normalized}
        if market == MarketKey.CRYPTO:
            instrument_ids = await self.resolve_crypto_instrument_ids(
                symbols=normalized, partition=partition or "upbit_krw"
            )
            if not instrument_ids:
                return out
            sql = text(_CRYPTO_RECENT_BATCH_SQL).bindparams(
                bindparam("instrument_ids", expanding=True)
            )
            result = await self._session.execute(
                sql,
                {
                    "instrument_ids": list(instrument_ids.values()),
                    "count": int(count),
                    "time_floor": _recent_time_floor(int(count), now=datetime.now(UTC)),
                },
            )
            for row in result.mappings().all():
                out.setdefault(str(row["symbol"]), []).append(
                    DailyCandleRow(
                        time_utc=row["time"],
                        symbol=str(row["symbol"]),
                        partition=partition or "upbit_krw",
                        open=float(row["open"]),
                        high=float(row["high"]),
                        low=float(row["low"]),
                        close=float(row["close"]),
                        adj_close=None,
                        volume=float(row["volume"] or 0.0),
                        value=float(row["value"] or 0.0),
                        source=row["source"],
                    )
                )
            for rows in out.values():
                rows.reverse()
            return out

        cfg = self._config(market)
        adj_close_select = (
            "adj_close, " if self._supports_adj_close(market) else "NULL AS adj_close, "
        )
        partition_clause = (
            f"AND {cfg.partition_col} = :partition" if partition is not None else ""
        )
        sql = text(
            f"""
            SELECT time, symbol, {cfg.partition_col} AS partition,
                   open, high, low, close, {adj_close_select}volume, value, source
            FROM (
                SELECT time, symbol, {cfg.partition_col}, open, high, low, close,
                       {"adj_close," if self._supports_adj_close(market) else ""}
                       volume, value, source,
                       ROW_NUMBER() OVER (
                           PARTITION BY symbol ORDER BY time DESC
                       ) AS row_number
                FROM public.{cfg.table_name}
                WHERE symbol IN :symbols
                  {partition_clause}
                  AND time >= :time_floor
            ) AS recent
            WHERE row_number <= :count
            ORDER BY symbol, time DESC
            """
        ).bindparams(bindparam("symbols", expanding=True))
        params: dict[str, object] = {
            "symbols": normalized,
            "count": int(count),
            "time_floor": _recent_time_floor(int(count), now=datetime.now(UTC)),
        }
        if partition is not None:
            params["partition"] = partition
        result = await self._session.execute(sql, params)
        for row in result.mappings().all():
            symbol = str(row["symbol"])
            out.setdefault(symbol, []).append(
                DailyCandleRow(
                    time_utc=row["time"],
                    symbol=symbol,
                    partition=str(row["partition"]),
                    open=float(row["open"]),
                    high=float(row["high"]),
                    low=float(row["low"]),
                    close=float(row["close"]),
                    adj_close=(
                        float(row["adj_close"])
                        if row["adj_close"] is not None
                        else None
                    ),
                    volume=float(row["volume"] or 0.0),
                    value=float(row["value"] or 0.0),
                    source=row["source"],
                )
            )
        for rows in out.values():
            rows.reverse()
        return out
