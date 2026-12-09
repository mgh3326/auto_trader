"""Load KR screener inputs strictly before a cutoff, with source basis times."""

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timezone import KST
from app.services.market_events.session_calendar import (
    next_trading_session,
    regular_session_bounds,
    trading_sessions_in_range,
)

from .catalog import METRICS, Preset, Value
from .financials import (
    _FNGUIDE_GRADE_ACCOUNTS,
    financial_metrics,
    fnguide_annual_roe,
    fnguide_grade_metrics,
    ratio,
)
from .grades import COMPONENTS, GRADE_METRICS, GradeRow, compute_grades
from .technicals import BAR_METRICS, add_rs_rank, technical_metrics

_UNIVERSE = text("""
    SELECT u.symbol, u.exchange, s.name_kr AS sector, GREATEST(u.created_at, u.updated_at) AS known_at,
           GREATEST(u.sector_updated_at, s.updated_at) AS sector_known_at
    FROM public.kr_symbol_universe AS u
    LEFT JOIN public.symbol_sectors AS s ON s.id = u.sector_id
      AND u.sector_updated_at < :cutoff AND s.updated_at < :cutoff
    WHERE u.is_active AND u.security_type = 'STOCK'
      AND u.exchange IN ('KOSPI', 'KOSDAQ')
      AND (u.list_date IS NULL OR u.list_date <= :day)
      AND (u.delist_date IS NULL OR u.delist_date > :day)
      AND GREATEST(u.created_at, u.updated_at) < :cutoff
    ORDER BY u.symbol
""")
_UNIVERSE_CHANGED = text("""
    SELECT EXISTS (
        SELECT FROM public.kr_symbol_universe
        WHERE created_at < :cutoff AND updated_at >= :cutoff
    )
""")
_OFFICIAL_COMPLETENESS = text("""
    SELECT market, max(first_received_at) AS known_at
    FROM public.krx_official_daily_market_completions
    WHERE session_date = :day AND first_received_at < :cutoff
      AND row_count > 0 AND rejected_count = 0
    GROUP BY market
""")
_OFFICIAL = text("""
    SELECT symbol, close_price AS price, market_cap, listed_shares AS shares,
           trade_value / 100000000 AS amount, volume, first_received_at AS known_at
    FROM public.krx_official_daily
    WHERE session_date = :day AND first_received_at < :cutoff
      AND symbol = ANY(:symbols)
""")
_VALUATION = text("""
    SELECT DISTINCT ON (symbol) symbol, per, pbr, roe, dividend_yield,
           GREATEST(created_at, computed_at, updated_at) AS known_at
    FROM public.market_valuation_snapshots
    WHERE market = 'kr' AND source = 'naver_finance' AND symbol = ANY(:symbols)
      AND snapshot_date <= :day AND GREATEST(created_at, computed_at, updated_at) < :cutoff
    ORDER BY symbol, snapshot_date DESC
""")
_FNGUIDE_ROE = text("""
    WITH latest AS (
        SELECT DISTINCT ON (symbol) id, symbol,
               GREATEST(fetched_at, created_at) AS known_at
        FROM public.fnguide_snapshots
        WHERE page = 'Invest' AND symbol = ANY(:symbols)
          AND observed_date <= :day AND GREATEST(fetched_at, created_at) < :cutoff
        ORDER BY symbol, observed_date DESC
    )
    SELECT s.symbol, s.known_at, v.column_label, v.item_name, v.value_text
    FROM latest AS s
    JOIN public.fnguide_values AS v ON v.snapshot_id = s.id
    WHERE v.section = 'invValueIndex' AND v.column_key IN ('VAL1', 'VAL2', 'VAL3', 'VAL4')
      AND v.item_name IN ('당기순이익(지배)', '자본총계(지배)')
      AND v.column_label ~ '^[0-9]{4}/(0[1-9]|1[0-2])$'
      AND v.column_label < to_char(CAST(:day AS date), 'YYYY/MM')
""")
_FNGUIDE_FINANCE = text("""
    WITH latest AS (
        SELECT DISTINCT ON (symbol) id, symbol,
               GREATEST(fetched_at, created_at) AS known_at
        FROM public.fnguide_snapshots
        WHERE page = 'Finance' AND symbol = ANY(:symbols)
          AND observed_date <= :day AND GREATEST(fetched_at, created_at) < :cutoff
        ORDER BY symbol, observed_date DESC, fetched_at DESC, id DESC
    )
    SELECT s.symbol, s.known_at, v.section, v.column_label, v.item_name, v.value_text
    FROM latest AS s
    JOIN public.fnguide_values AS v ON v.snapshot_id = s.id
    WHERE v.section IN ('finIncome', 'finBalance') AND v.item_name = ANY(:finance_names)
      AND v.column_key IN ('VAL1', 'VAL2', 'VAL3', 'VAL4')
      AND v.column_label ~ '^[0-9]{4}/(0[1-9]|1[0-2])$'
      AND v.column_label < to_char(CAST(:day AS date), 'YYYY/MM')
""")
_FLOW = text("""
    SELECT symbol, foreign_net, institution_net, individual_net,
           GREATEST(created_at, collected_at, updated_at) AS known_at
    FROM public.investor_flow_snapshots
    WHERE market = 'kr' AND source = 'naver_finance' AND symbol = ANY(:symbols)
      AND snapshot_date = :day AND GREATEST(created_at, collected_at, updated_at) < :cutoff
""")
_FINANCIALS = text("""
    SELECT symbol, period_type, period_end_date, revenue, net_income, gross_profit,
           dividend_per_share, raw_payload,
           GREATEST(source_collected_at, created_at, computed_at, updated_at) AS known_at
    FROM public.financial_fundamentals_snapshots
    WHERE market = 'kr' AND source = 'dart' AND symbol = ANY(:symbols)
      AND currency = 'KRW' AND data_state <> 'unavailable'
      AND filing_date <= :day AND effective_at <= :day AND period_end_date <= :day
      AND period_end_date >= :financial_start
      AND GREATEST(source_collected_at, created_at, computed_at, updated_at) < :cutoff
    ORDER BY symbol, period_end_date
""")
_BARS = text("""
    WITH version_at_cutoff AS (
        SELECT c.symbol, c.time, c.first_received_at,
               CASE WHEN c.ingested_at < :cutoff THEN c.close ELSE r.prev_close END AS close,
               CASE WHEN c.ingested_at < :cutoff THEN c.high ELSE r.prev_high END AS high,
               CASE WHEN c.ingested_at < :cutoff THEN c.low ELSE r.prev_low END AS low,
               CASE WHEN c.ingested_at < :cutoff THEN c.volume ELSE r.prev_volume END AS volume,
               CASE WHEN c.ingested_at < :cutoff THEN c.ingested_at ELSE r.prev_ingested_at END AS written_at
        FROM public.kr_candles_1d AS c
        LEFT JOIN LATERAL (
            SELECT prev_close, prev_high, prev_low, prev_volume, prev_ingested_at
            FROM public.kr_candles_1d_revisions AS r
            WHERE c.ingested_at >= :cutoff AND r.symbol = c.symbol AND r.time = c.time
              AND r.venue = c.venue AND r.observed_at >= :cutoff
            ORDER BY r.observed_at, r.id
            LIMIT 1
        ) AS r ON true
        WHERE c.venue = 'KRX' AND c.symbol = ANY(:symbols)
          AND c.time >= :bar_start AND c.time < :bar_end
    )
    SELECT symbol, (time AT TIME ZONE 'Asia/Seoul')::date AS session_date,
           close, high, low, volume, GREATEST(first_received_at, written_at) AS known_at
    FROM version_at_cutoff
    WHERE GREATEST(first_received_at, written_at) < :cutoff
      AND (written_at AT TIME ZONE 'Asia/Seoul')::date > (time AT TIME ZONE 'Asia/Seoul')::date
    ORDER BY symbol, time
""")
_VALUATION_METRICS = {"per", "pbr", "roe", "dividend_yield", "per_rev"}
_OFFICIAL_METRICS = {"market_cap", "price", "amount", "shares", "turnover"}
_FLOW_METRICS = {"frgn_net", "inst_net", "indv_net", "frgn_net_vol", "inst_net_vol"}
_FINANCIAL_METRICS = {
    key
    for key, metric in METRICS.items()
    if metric.status != "unavailable"
    and "financial_fundamentals_snapshots" in metric.source
} | {"psr_rev", "pcr_rev", "pgpr_rev", "por_rev"}


@dataclass(frozen=True)
class SessionInputs:
    day: date
    cutoff: datetime
    universe: dict[str, dict[str, Value]]
    basis: dict[str, str]
    unavailable_reason: (
        Literal["universe_coverage_unavailable", "official_market_cap_unavailable"]
        | None
    ) = None
    grades: tuple[GradeRow, ...] = ()


def session_cutoff(
    day: date, now: datetime, override: datetime | None = None
) -> datetime:
    bounds = regular_session_bounds("kr", day)
    if bounds is None or now < bounds[1]:
        raise ValueError("date must name a closed KR trading session")
    if override is not None:
        if override.utcoffset() is None or not bounds[1] <= override <= now:
            raise ValueError(
                "cutoff must be timezone-aware, at or after the session close, and no later than now"
            )
        return override
    next_session = next_trading_session("kr", day)
    next_bounds = regular_session_bounds("kr", next_session) if next_session else None
    if next_bounds is None:
        raise ValueError("next KR session is unknown")
    return min(now, next_bounds[0])


def _put(values: dict[str, Value], key: str, value: Value | None) -> None:
    if value is not None:
        values[key] = value


async def load_inputs(
    db: AsyncSession,
    day: date,
    cutoff: datetime,
    presets: tuple[Preset, ...],
    *,
    grades: bool = False,
) -> SessionInputs:
    metric_keys = {
        key
        for preset in presets
        if all(METRICS[k].status != "unavailable" for k in preset.metrics)
        for key in preset.metrics
    }
    grades = grades or bool(metric_keys & GRADE_METRICS)
    if grades:
        metric_keys.update(
            metric for components in COMPONENTS.values() for _, metric, _ in components
        )
    params: dict[str, Any] = {"day": day, "cutoff": cutoff}
    basis: dict[str, str] = {}

    async def read(source: str, statement) -> list[Mapping[str, Any]]:
        result = await db.execute(statement, params)
        # The matching SQL predicate filters the data before selection (including
        # DISTINCT ON) and before it can reach the evaluator.
        rows = list(result.mappings())
        if rows:
            basis[source] = max(row["known_at"] for row in rows).isoformat()
        return rows

    # An overwritten row can also have switched classification or deactivated.
    # Checking only rows that still match the current selector misses those cases.
    if (await db.execute(_UNIVERSE_CHANGED, params)).scalar_one():
        return SessionInputs(day, cutoff, {}, basis, "universe_coverage_unavailable")

    universe: dict[str, dict[str, Value]] = {}
    for row in await read("kr_symbol_universe", _UNIVERSE):
        values: dict[str, Value] = {"country": "KR", "exchange": row["exchange"]}
        _put(values, "sector", row["sector"])
        if row["sector"] is not None:
            known = row["sector_known_at"].isoformat()
            basis["symbol_sectors"] = max(known, basis.get("symbol_sectors", known))
        universe[row["symbol"]] = values
    if not universe:
        return SessionInputs(day, cutoff, {}, basis, "universe_coverage_unavailable")

    params["symbols"] = list(universe)
    if "market_cap" in metric_keys:
        markets = await read(
            "krx_official_daily_market_completions", _OFFICIAL_COMPLETENESS
        )
        if {row["market"] for row in markets} != {"kospi", "kosdaq"}:
            return SessionInputs(
                day, cutoff, universe, basis, "official_market_cap_unavailable"
            )

    official_prices: dict[str, Decimal] = {}
    if metric_keys & (_OFFICIAL_METRICS | _FLOW_METRICS | _FINANCIAL_METRICS):
        for row in await read("krx_official_daily", _OFFICIAL):
            values = universe[row["symbol"]]
            for key in ("price", "market_cap", "shares", "amount"):
                _put(values, key, row[key])
            if row["price"] is not None:
                official_prices[row["symbol"]] = row["price"]
            if (turnover := ratio(row["volume"], row["shares"])) is not None:
                values["turnover"] = turnover * 100
        if "market_cap" in metric_keys and not any(
            "market_cap" in item for item in universe.values()
        ):
            return SessionInputs(
                day, cutoff, universe, basis, "official_market_cap_unavailable"
            )

    bar_keys = metric_keys & BAR_METRICS
    if grades:
        bar_keys.update({"rs_63", "rs_126", "rs_252", "sharpe_252"})
    if bar_keys:
        sessions = trading_sessions_in_range("kr", day - timedelta(days=450), day)[
            -253:
        ]
        if not sessions or sessions[-1] != day:
            raise ValueError("KR lookback calendar is unavailable")
        params["bar_start"] = datetime.combine(sessions[0], time.min, tzinfo=KST)
        params["bar_end"] = datetime.combine(
            day + timedelta(days=1), time.min, tzinfo=KST
        )
        bars: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
        for row in await read("kr_candles_1d", _BARS):
            bars[row["symbol"]].append(row)
        for symbol, history in bars.items():
            values = technical_metrics(history, sessions, bar_keys)
            if symbol in official_prices:
                values.pop("price", None)
            universe[symbol].update(values)
        if "rs_rank" in bar_keys:
            add_rs_rank(universe)

    if metric_keys & _VALUATION_METRICS:
        for row in await read("market_valuation_snapshots", _VALUATION):
            values = universe[row["symbol"]]
            for key in ("per", "pbr", "roe", "dividend_yield"):
                _put(values, key, row[key])

    if "roe" in metric_keys:
        missing_roe = [
            symbol for symbol, values in universe.items() if "roe" not in values
        ]
        if missing_roe:
            params["symbols"] = missing_roe
            by_symbol: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
            for row in await read("fnguide_snapshots", _FNGUIDE_ROE):
                by_symbol[row["symbol"]].append(row)
            for symbol, facts in by_symbol.items():
                _put(universe[symbol], "roe", fnguide_annual_roe(facts))
            params["symbols"] = list(universe)

    if metric_keys & _FLOW_METRICS:
        for row in await read("investor_flow_snapshots", _FLOW):
            values = universe[row["symbol"]]
            price = official_prices.get(row["symbol"])
            for key, column in (
                ("frgn_net", "foreign_net"),
                ("inst_net", "institution_net"),
                ("indv_net", "individual_net"),
            ):
                shares = row[column]
                if shares is not None:
                    if key != "indv_net":
                        values[f"{key}_vol"] = Decimal(shares)
                    if price is not None:
                        values[key] = price * shares

    if metric_keys & _FINANCIAL_METRICS:
        params["financial_start"] = date(max(day.year - 20, 1), 1, 1)
        financials: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
        for row in await read("financial_fundamentals_snapshots", _FINANCIALS):
            financials[row["symbol"]].append(row)
        for symbol, statements in financials.items():
            values = universe[symbol]
            cap = values.get("market_cap")
            values.update(
                financial_metrics(statements, cap if isinstance(cap, Decimal) else None)
            )

    for values in universe.values():
        for name in ("per", "psr", "pcr", "pgpr", "por"):
            value = values.get(name)
            if isinstance(value, Decimal) and value > 0:
                values[f"{name}_rev"] = 1 / value
    grade_rows: tuple[GradeRow, ...] = ()
    if grades:
        params["finance_names"] = sorted({name for _, name in _FNGUIDE_GRADE_ACCOUNTS})
        finance: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
        for row in await read("fnguide_finance", _FNGUIDE_FINANCE):
            if (row["section"], row["item_name"]) in _FNGUIDE_GRADE_ACCOUNTS:
                finance[row["symbol"]].append(row)
        # Keep fallback observations local to grades. Presets with the same raw
        # metric keys continue to see the hk 8614 sources and definitions.
        grade_inputs = {symbol: values.copy() for symbol, values in universe.items()}
        for symbol, facts in finance.items():
            values = grade_inputs[symbol]
            cap = values.get("market_cap")
            for key, value in fnguide_grade_metrics(
                facts, cap if isinstance(cap, Decimal) else None
            ).items():
                values.setdefault(key, value)
        grade_rows = tuple(compute_grades(grade_inputs))
        for row in grade_rows:
            universe[row.symbol].update(
                {
                    key: value
                    for key, value in row.points.items()
                    if key in GRADE_METRICS
                }
            )
    return SessionInputs(day, cutoff, universe, basis, grades=grade_rows)
