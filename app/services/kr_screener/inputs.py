"""Load KR screener inputs strictly before a cutoff, with source basis times."""

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import TextClause, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timezone import KST
from app.services.market_events.session_calendar import (
    next_trading_session,
    previous_trading_session,
    regular_session_bounds,
    trading_sessions_in_range,
)
from app.services.technical_rating import DEFINITION_VERSION as TECHNICAL_RATING_VERSION

from .catalog import METRICS, Preset, Value
from .financials import (
    _FNGUIDE_GRADE_ACCOUNTS,
    financial_metrics,
    fnguide_annual_roe,
    fnguide_grade_metrics,
)
from .fnguide import fnguide_metrics, reporting_series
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
_FACT_KEY = (
    "symbol, category, account_code, account_name, account_group, qualifier,"
    " period_end, period_scope"
)
#: When the confirming observation reached us: the page's fetch and write times and the
#: confirmation row's own write time.
_RECEIVED = "GREATEST(o.fetched_at, o.created_at, c.created_at)"
#: The commit time of the confirmation's transaction. A live confirmation's is its own
#: xmin (needs ``track_commit_timestamp``); a backfilled one's is the legacy snapshot's
#: commit, kept on the observation, and only for a fact whose legacy value rows all shared
#: that snapshot's transaction (``legacy_cell_proven``). NULL means unprovable, and
#: ``GREATEST`` ignores NULL, so the CASE below returns NULL in that case instead of
#: falling back to the receive/write times.
_COMMIT_AT = """CASE
                   WHEN o.backfilled THEN
                       CASE WHEN c.legacy_cell_proven IS TRUE
                            THEN o.source_committed_at END
                   WHEN current_setting('track_commit_timestamp') = 'on'
                       THEN pg_xact_commit_timestamp(c.xmin)
               END"""
_KNOWN_COMMITTED = f"""CASE
                   WHEN {_COMMIT_AT} IS NULL THEN NULL
                   ELSE GREATEST({_RECEIVED}, {_COMMIT_AT})
               END"""
#: The value of each fact is the one its latest eligible *confirmation* names: eligible =
#: the confirming observation is dated on or before the session day, was received and
#: written before the cutoff and (committed reads) committed before it. The eligibility
#: filter runs before the latest confirmation per fact is chosen, so a newer confirmation
#: that is not yet provable never hides an older one that is. Order is the confirming
#: observation's date (the confirmation id only breaks a tie), never the revision number.
_LEGACY_COMMIT = """CASE WHEN current_setting('track_commit_timestamp') = 'on'
                            THEN pg_xact_commit_timestamp(s.xmin) END"""
_LEGACY_RECEIVED = "GREATEST(s.fetched_at, s.created_at)"
_FACT_SQL = """
    WITH dart_accounts(sheet, code, category, account_name, account_group) AS (VALUES
            ('IS', 'ifrs-full_Revenue', 'income', '매출액(수익)', ''),
            ('IS', 'ifrs-full_GrossProfit', 'income', '매출총이익', ''),
            ('IS', 'dart_OperatingIncomeLoss', 'income', '영업이익', ''),
            ('IS', 'ifrs-full_ProfitLoss', 'income', '당기순이익', ''),
            ('OFS/IS', 'ifrs-full_ProfitLoss', 'income', '(지배주주지분)당기순이익', ''),
            ('OFS/IS', 'ifrs-full_ProfitLoss', 'valuation_index', '당기순이익(지배)', ''),
            ('IS', 'ifrs-full_ProfitLossAttributableToOwnersOfParent', 'income', '(지배주주지분)당기순이익', ''),
            ('IS', 'ifrs-full_ProfitLossAttributableToOwnersOfParent', 'valuation_index', '당기순이익(지배)', ''),
            ('IS', 'ifrs-full_ProfitLossBeforeTax', 'income', '법인세비용차감전계속사업이익', ''),
            ('IS', 'ifrs-full_IncomeTaxExpenseContinuingOperations', 'income', '법인세비용', ''),
            ('IS', 'ifrs-full_BasicEarningsLossPerShare', 'valuation_index', 'EPS', '3'),
            ('BS', 'ifrs-full_Assets', 'balance', '자산총계', ''),
            ('BS', 'ifrs-full_EquityAttributableToOwnersOfParent', 'balance', '지배주주지분', ''),
            ('BS', 'ifrs-full_EquityAttributableToOwnersOfParent', 'valuation_index', '자본총계(지배)', ''),
            ('BS', 'ifrs-full_Equity', 'balance', '자본총계', ''),
            ('OFS/BS', 'ifrs-full_Equity', 'balance', '지배주주지분', ''),
            ('OFS/BS', 'ifrs-full_Equity', 'valuation_index', '자본총계(지배)', ''),
            ('BS', 'ifrs-full_Liabilities', 'balance', '부채총계', ''),
            ('BS', 'ifrs-full_CurrentAssets', 'balance', '유동자산', ''),
            ('BS', 'ifrs-full_CurrentLiabilities', 'balance', '유동부채', ''),
            ('BS', 'ifrs-full_CashAndCashEquivalents', 'balance', '현금및현금성자산', ''),
            ('CF', 'ifrs-full_CashFlowsFromUsedInOperatingActivities', 'cashflow', '영업활동으로인한현금흐름', '')
    ), visible AS (
        SELECT r.symbol, r.category, r.account_code, r.account_name, r.account_group,
               r.qualifier, r.period_end, r.period_scope, r.value, r.source, r.unit,
               o.observed_date AS confirmed_date, c.id AS confirmation_id,
               substring(o.source_url from '[?]rcpNo=([0-9]{{14}})$') AS filing,
               {known} AS known_at
        FROM public.financial_statement_confirmations AS c
        JOIN public.collection_observations AS o ON o.id = c.observation_id
        JOIN public.financial_statement_values AS r ON r.id = c.value_id
        WHERE o.source = r.source AND r.source IN ('fnguide', 'opendart')
          AND r.symbol = ANY(:symbols)
          AND o.observed_date <= :day
          AND {received} < :cutoff
          AND ((r.source = 'fnguide' AND ({where}))
               OR (r.source = 'opendart' AND r.unit = 'KRW'
                   AND split_part(r.qualifier, '|', 3) IN (SELECT code FROM dart_accounts)))
    ), latest AS (
        SELECT DISTINCT ON (source, {key}) *
        FROM visible
        WHERE known_at < :cutoff
        ORDER BY source, {key}, confirmed_date DESC, confirmation_id DESC
    ), dart_mapped AS (
        SELECT r.symbol, r.known_at, m.category, m.account_name, m.account_group,
               r.period_end, r.period_scope,
               CASE WHEN m.account_name = 'EPS' THEN r.value ELSE r.value * 0.00000001 END AS value,
               split_part(r.qualifier, '|', 1) AS division,
               split_part(r.qualifier, '|', 4) NOT LIKE 'comparative/%' AS direct,
               r.filing, r.confirmed_date
        FROM latest r
        JOIN dart_accounts m
          ON m.code = split_part(r.qualifier, '|', 3)
         AND (m.sheet = split_part(r.qualifier, '|', 2)
              OR (m.sheet = 'IS' AND split_part(r.qualifier, '|', 2) = 'CIS')
              OR (split_part(r.qualifier, '|', 1) = 'OFS'
                  AND m.sheet = 'OFS/' || CASE split_part(r.qualifier, '|', 2)
                           WHEN 'CIS' THEN 'IS' ELSE split_part(r.qualifier, '|', 2) END))
        WHERE r.source = 'opendart' AND r.unit = 'KRW' AND r.value IS NOT NULL
    ), dart_ranked AS (
        SELECT *, dense_rank() OVER (
            PARTITION BY symbol, category, account_name, account_group, period_end, period_scope, division
            ORDER BY direct DESC, filing DESC NULLS LAST, confirmed_date DESC
        ) AS filing_rank
        FROM dart_mapped
    ), dart AS (
        SELECT symbol, max(known_at) AS known_at, category, account_name,
               account_group, period_end, period_scope, min(value) AS value, division
        FROM dart_ranked WHERE filing_rank = 1
        GROUP BY symbol, category, account_name, account_group, period_end, period_scope, division
        HAVING count(DISTINCT value) = 1
    ), legacy_pages AS (
        SELECT s.id, s.symbol, s.observed_date, s.xmin AS page_xid, {legacy_known} AS known_at
        FROM public.fnguide_snapshots s
        WHERE s.page IN ('Finance', 'Invest') AND s.symbol = ANY(:symbols)
          AND s.observed_date <= :day AND {legacy_received} < :cutoff
          {legacy_commit_filter}
    ), legacy_cells AS (
        SELECT s.symbol, s.known_at, s.observed_date, s.id, v.item_code,
               btrim(regexp_replace('|' || v.item_qualifier || '|',
                     '[|](SEQ|GRP_CD)=[^|]*(?=[|])', '', 'g'), '|') AS item_qualifier,
               CASE v.section WHEN 'finIncome' THEN 'income' WHEN 'finBalance' THEN 'balance'
                    WHEN 'finCashFlow' THEN 'cashflow' WHEN 'invValueIndex' THEN 'valuation_index'
                    WHEN 'invDividend' THEN 'dividend' END AS category,
               v.item_name AS account_name,
               COALESCE(substring(v.item_qualifier from '(?:^|[|])GRP_CD=([^|]*)'), '') AS account_group,
               CAST(to_date(left(v.column_label, 7), 'YYYY/MM') + interval '1 month - 1 day' AS date) AS period_end,
               CASE WHEN v.section LIKE 'fin%' AND v.column_key IN ('VAL4', 'VAL5')
                      OR v.section = 'invValueIndex' AND v.column_key = 'VAL5'
                    THEN 'interim' ELSE 'annual' END AS period_scope,
               CAST(v.value_text AS numeric) AS value
        FROM legacy_pages s
        JOIN public.fnguide_values v ON v.snapshot_id = s.id AND v.xmin = s.page_xid
        WHERE v.column_key IN ('VAL1', 'VAL2', 'VAL3', 'VAL4', 'VAL5')
          AND v.column_label ~ '^[1-9][0-9]{{3}}/(0[1-9]|1[0-2])( [(](최근분기|전년동기)[)])?$'
    ), legacy AS (
        SELECT DISTINCT ON (symbol, category, account_name, item_code, account_group, item_qualifier, period_end, period_scope)
               symbol, known_at, category, account_name, account_group, period_end, period_scope, value
        FROM legacy_cells r WHERE ({where})
        ORDER BY symbol, category, account_name, item_code, account_group, item_qualifier, period_end, period_scope,
                 observed_date DESC, id DESC
    ), candidates AS (
        SELECT r.symbol, r.known_at, r.category, r.account_name, r.account_group,
               r.period_end, r.period_scope, r.value, 'fnguide' AS basis, 1 AS priority
        FROM latest r WHERE r.source = 'fnguide'
        UNION ALL
        SELECT r.*, 'fnguide' AS basis, 0 AS priority FROM legacy r WHERE ({where})
        UNION ALL
        SELECT r.symbol, r.known_at, r.category, r.account_name, r.account_group,
               r.period_end, r.period_scope, r.value, r.division AS basis, 1 AS priority
        FROM dart r WHERE ({where})
    ), preferred AS (
        SELECT *, max(priority) OVER (
            PARTITION BY symbol, category, account_name, account_group, period_end, period_scope, basis
        ) AS best
        FROM candidates
    )
    SELECT symbol, known_at, category, account_name, account_group, period_end,
           period_scope, value, basis
    FROM preferred WHERE priority = best
"""


def _facts_sql(where: str, *, committed: bool) -> TextClause:
    return text(
        _FACT_SQL.format(
            known=_KNOWN_COMMITTED if committed else _RECEIVED,
            received=_RECEIVED,
            where=where,
            key=_FACT_KEY,
            legacy_known=(
                f"GREATEST({_LEGACY_RECEIVED}, {_LEGACY_COMMIT})"
                if committed
                else _LEGACY_RECEIVED
            ),
            legacy_received=_LEGACY_RECEIVED,
            legacy_commit_filter=f"AND {_LEGACY_COMMIT} < :cutoff" if committed else "",
        )
    )


_BEFORE_MONTH = "r.period_end < CAST(date_trunc('month', CAST(:day AS date)) AS date)"
_FNGUIDE_ROE = _facts_sql(
    "r.category = 'valuation_index' AND r.period_scope = 'annual'"
    " AND r.account_name IN ('당기순이익(지배)', '자본총계(지배)')"
    f" AND {_BEFORE_MONTH}",
    committed=False,
)
_FNGUIDE = _facts_sql(
    "(r.category = 'income' AND r.account_name IN ("
    " '매출액(수익)', '매출총이익', '영업이익', '(지배주주지분)당기순이익',"
    " '법인세비용차감전계속사업이익', '법인세비용'))"
    " OR (r.category = 'balance' AND r.account_name IN ("
    " '자산총계', '지배주주지분', '부채총계', '유동자산', '유동부채',"
    " '현금및현금성자산', '단기차입금', '장기차입금', '사채', '유동성장기부채'))"
    " OR (r.category = 'cashflow' AND r.account_name = '영업활동으로인한현금흐름')"
    " OR (r.category = 'valuation_index' AND r.account_name IN ("
    " 'EPS', 'EBITDA', 'EV/EBITDA', 'CAPEX', 'FCF', '매출액'))"
    " OR (r.category = 'dividend' AND r.account_name = 'DPS')"
    " OR (r.category = 'valuation_index' AND r.period_scope = 'annual'"
    " AND r.account_name IN ('당기순이익(지배)', '자본총계(지배)')"
    f" AND {_BEFORE_MONTH})",
    committed=True,
)
_FNGUIDE_FINANCE = _facts_sql(
    "r.category IN ('income', 'balance') AND r.period_scope = 'annual'"
    " AND r.account_name = ANY(:finance_names)"
    f" AND {_BEFORE_MONTH}",
    committed=False,
)
_FLOW = text("""
    WITH visible AS (
        SELECT symbol, snapshot_date, close, foreign_net, institution_net, individual_net,
               GREATEST(created_at, collected_at, updated_at) AS known_at
        FROM public.investor_flow_snapshots
        WHERE market = 'kr' AND source = 'naver_finance' AND symbol = ANY(:symbols)
          AND (snapshot_date BETWEEN :flow_start AND :day OR snapshot_date = :previous_day)
          AND GREATEST(created_at, collected_at, updated_at) < :cutoff
    ), latest AS (
        SELECT max(snapshot_date) AS flow_day
        FROM visible
        WHERE snapshot_date >= :flow_start
          AND (foreign_net IS NOT NULL OR institution_net IS NOT NULL)
    )
    SELECT v.*, l.flow_day
    FROM visible v CROSS JOIN latest l
    WHERE v.snapshot_date = l.flow_day OR v.snapshot_date IN (:day, :previous_day)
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
_TECHNICAL_RATING = text("""
    SELECT symbol, rating_all, computed_at AS known_at
    FROM public.technical_rating
    WHERE market = 'kr' AND listing = 'KRX' AND session_date = :day
      AND definition_version = :rating_version AND computed_at < :cutoff
      AND input_basis_at < :cutoff AND symbol = ANY(:symbols)
      AND rating_all IS NOT NULL
""")
_VALUATION_METRICS = {
    "per",
    "pbr",
    "roe",
    "dividend_yield",
    "per_rev",
    "toss_per",
    "toss_pbr",
    "toss_dividend_yield",
}
_OFFICIAL_METRICS = {"market_cap", "price", "amount", "shares", "turnover"}
_FLOW_METRICS = {
    "frgn_net",
    "inst_net",
    "indv_net",
    "frgn_net_vol",
    "inst_net_vol",
    "frgn_net_delta",
    "inst_net_delta",
}
_FINANCIAL_METRICS = {
    key
    for key, metric in METRICS.items()
    if metric.status != "unavailable"
    and "financial_fundamentals_snapshots" in metric.source
} | {"psr_rev", "pcr_rev", "pgpr_rev", "por_rev"}

_FNGUIDE_METRICS = {
    key
    for key, metric in METRICS.items()
    if metric.status != "unavailable" and "financial_statement_values" in metric.source
} | {"per_rev", "psr_rev", "pcr_rev", "pgpr_rev", "por_rev"}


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
    load_raw_fnguide = bool(metric_keys & _FNGUIDE_METRICS)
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
            latest = max(row["known_at"] for row in rows)
            if source in basis:
                latest = max(latest, datetime.fromisoformat(basis[source]))
            basis[source] = latest.isoformat()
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

    if metric_keys & (_OFFICIAL_METRICS | _FINANCIAL_METRICS | _FNGUIDE_METRICS):
        for row in await read("krx_official_daily", _OFFICIAL):
            values = universe[row["symbol"]]
            for key in ("price", "market_cap", "shares", "amount"):
                _put(values, key, row[key])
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
            observed = universe[symbol]
            cap = observed.get("market_cap")
            for key, value in technical_metrics(
                history,
                sessions,
                bar_keys,
                market_cap=cap if isinstance(cap, Decimal) else None,
            ).items():
                observed.setdefault(key, value)
        if "rs_rank" in bar_keys:
            add_rs_rank(universe)

    if "technical_rating" in metric_keys:
        params["rating_version"] = TECHNICAL_RATING_VERSION
        for row in await read("technical_rating", _TECHNICAL_RATING):
            universe[row["symbol"]]["technical_rating"] = Decimal(
                str(row["rating_all"])
            )

    if metric_keys & _VALUATION_METRICS:
        for row in await read("market_valuation_snapshots", _VALUATION):
            values = universe[row["symbol"]]
            for key in ("per", "pbr", "roe"):
                _put(values, key, row[key])
            for key in ("per", "pbr"):
                _put(values, f"toss_{key}", row[key])
            if row["dividend_yield"] is not None:
                values["dividend_yield"] = row["dividend_yield"] * 100
                values["toss_dividend_yield"] = values["dividend_yield"]

    if metric_keys & _FLOW_METRICS:
        previous = previous_trading_session("kr", day)
        params.update(
            flow_start=day - timedelta(days=7),
            previous_day=previous,
        )
        flow_by_symbol: dict[str, dict[date, Mapping[str, Any]]] = defaultdict(dict)
        for row in await read("investor_flow_snapshots", _FLOW):
            flow_by_symbol[row["symbol"]][row["snapshot_date"]] = row
        for symbol, history in flow_by_symbol.items():
            values = universe[symbol]
            for flow_day, row in history.items():
                if flow_day != row["flow_day"]:
                    continue
                for key, column in (
                    ("frgn_net", "foreign_net"),
                    ("inst_net", "institution_net"),
                    ("indv_net", "individual_net"),
                ):
                    shares = row[column]
                    if shares is not None:
                        if key != "indv_net":
                            values[f"{key}_vol"] = Decimal(shares)
                        if row["close"] is not None:
                            values[key] = row["close"] * shares
            current, prior = history.get(day), history.get(previous)
            if current is not None and prior is not None:
                for key, column in (
                    ("frgn_net_delta", "foreign_net"),
                    ("inst_net_delta", "institution_net"),
                ):
                    if current[column] is not None and prior[column] is not None:
                        values[key] = Decimal(current[column] - prior[column])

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

    if "roe" in metric_keys:
        missing_roe = [
            symbol for symbol, values in universe.items() if "roe" not in values
        ]
        if missing_roe:
            params["symbols"] = missing_roe
            annual_roe: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
            for row in await read("financial_statement_values:roe", _FNGUIDE_ROE):
                annual_roe[row["symbol"]].append(row)
            for symbol, facts in annual_roe.items():
                _put(
                    universe[symbol],
                    "roe",
                    next(
                        (
                            roe
                            for series in reporting_series(facts)
                            if (roe := fnguide_annual_roe(series)) is not None
                        ),
                        None,
                    ),
                )
            params["symbols"] = list(universe)

    # hk 8615 v1 uses its original observations before new raw metrics.
    grade_inputs = (
        {symbol: values.copy() for symbol, values in universe.items()} if grades else {}
    )
    for values in grade_inputs.values():
        yield_ratio = values.get("dividend_yield")
        if isinstance(yield_ratio, Decimal):
            values["dividend_yield"] = yield_ratio / 100

    if load_raw_fnguide:
        by_symbol: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
        for row in await read("financial_statement_values:committed", _FNGUIDE):
            by_symbol[row["symbol"]].append(row)
        for symbol, facts in by_symbol.items():
            values = universe[symbol]
            cap = values.get("market_cap")
            values.update(
                fnguide_metrics(facts, day, cap if isinstance(cap, Decimal) else None)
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
        for row in await read("financial_statement_values:finance", _FNGUIDE_FINANCE):
            if (row["category"], row["account_name"]) in _FNGUIDE_GRADE_ACCOUNTS:
                finance[row["symbol"]].append(row)
        # Keep fallback observations local to grades. Raw screener metrics
        # retain their own source priority.
        for symbol, facts in finance.items():
            values = grade_inputs[symbol]
            cap = values.get("market_cap")
            for series in reporting_series(facts):
                for key, value in fnguide_grade_metrics(
                    series, cap if isinstance(cap, Decimal) else None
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


_INPUT_FRESHNESS = text("""
    SELECT
        (SELECT jsonb_object_agg(page, latest)
         FROM (
             SELECT page, max(observed_date) AS latest
             FROM public.collection_observations
             WHERE source = 'fnguide' AND dataset = 'financial_statements'
               AND page IN ('Finance', 'Invest') AND status = 'parsed'
               AND observed_date <= :day
               AND GREATEST(fetched_at, created_at) < COALESCE(:cutoff, statement_timestamp())
               AND CASE
                   WHEN CAST(:cutoff AS timestamptz) IS NULL THEN true
                   WHEN backfilled THEN source_committed_at < :cutoff
                   WHEN current_setting('track_commit_timestamp') = 'on'
                       THEN pg_xact_commit_timestamp(xmin) < :cutoff
                   ELSE false
               END
             GROUP BY page
         ) AS guide) AS fnguide_latest_observed_date,
        (SELECT jsonb_object_agg(market, completion)
         FROM (
             SELECT market, max(first_received_at) AS completion
             FROM public.krx_official_daily_market_completions
             WHERE session_date = :day AND row_count > 0 AND rejected_count = 0
               AND first_received_at < COALESCE(:cutoff, statement_timestamp())
             GROUP BY market
         ) AS krx) AS krx_official_completion
""")


async def read_input_freshness(
    db: AsyncSession, day: date, cutoff: datetime | None = None
) -> dict:
    row = (
        (await db.execute(_INPUT_FRESHNESS, {"day": day, "cutoff": cutoff}))
        .mappings()
        .one()
    )
    guide = row["fnguide_latest_observed_date"] or {}
    krx = row["krx_official_completion"] or {}
    return {
        "fnguide_latest_observed_date": {
            page: guide.get(page) for page in ("Finance", "Invest")
        },
        "krx_official_completion": {
            market: krx.get(market) for market in ("kospi", "kosdaq")
        },
    }
