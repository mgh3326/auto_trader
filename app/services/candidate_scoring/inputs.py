"""Database-only point-in-time candidate inputs."""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from typing import Any, Literal
from zoneinfo import ZoneInfo

from sqlalchemy import bindparam, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.investor_flow_snapshot import InvestorFlowSnapshot
from app.models.kr_trading_flags import KRSymbolTradingFlag
from app.models.upbit_symbol_universe import UpbitSymbolUniverse
from app.models.us_symbol_universe import USSymbolUniverse
from app.services.account_value.identity import valid_account
from app.services.candidate_scoring.add_ons import AccountHoldings, AddOnInputs
from app.services.candidate_scoring.non_price import add_non_price
from app.services.candidate_scoring.policy import Market
from app.services.candidate_scoring.price_factors import Bar, price_factors
from app.services.candidate_scoring.provisional import (
    add_provisional_factors,
    attach_chart_patterns,
    read_chart_patterns,
)
from app.services.candidate_scoring.ranking import (
    BOARDS,
    AssetExclusionReason,
    Board,
    Candidate,
    Observation,
)
from app.services.collection_usage import record_collection_reader_hits
from app.services.daily_candles.settlement import KR_DAILY_SETTLEMENT
from app.services.invest_momentum_events.us_sources import (
    ASSET_LEVERAGED_ETF,
    SymbolMaster,
    derive_asset_type,
)
from app.services.kr_session_replay.reader import decision_closes
from app.services.kr_session_replay.segments import KRX_AUCTION_START, at_kst
from app.services.kr_trading_flags.vocabulary import (
    CATEGORIES,
    EXCLUDED_STATES,
    STATES_BY_CATEGORY,
)
from app.services.market_events.session_calendar import regular_session_bounds
from app.services.mechanical_loss_cut.rules import is_parking_instrument
from app.services.upbit_krw_strategy.universe import (
    base_of_krw_market,
    exclusion_reason,
)
from app.services.upbit_market_event import classify_market_event

_WATCHLIST = text("""
    SELECT symbol, allowed_side FROM (
        SELECT DISTINCT ON (symbol) symbol, allowed_side, removed
        FROM public.operator_watchlist_history
        WHERE market = :market AND recorded_at < :cutoff
        ORDER BY symbol, version DESC
    ) AS held WHERE NOT removed
""")
_MOMENTUM = text("""
    SELECT symbol FROM public.invest_momentum_event_snapshots
    WHERE market = :market AND snapshot_at >= :floor AND snapshot_at < :cutoff
      AND created_at < :cutoff AND updated_at < :cutoff
      AND (
          (market = 'kr' AND collected_at < :cutoff)
          OR (market = 'us' AND first_received_at < :cutoff)
      )
    GROUP BY symbol ORDER BY max(snapshot_at) DESC, min(rank), symbol LIMIT 200
""")
_HOLDINGS = text("""
    WITH eligible AS (
        SELECT id, account, market, holdings, cash,
               CASE WHEN holdings = '[]'::jsonb
                    THEN reasons || '["holdings_completeness_unknown"]'::jsonb
                    ELSE reasons END AS reasons,
               observed_at, 0 AS priority
        FROM review.account_value_snapshots
        WHERE market IN ('kr', 'us', 'crypto') AND observed_at < :cutoff
          AND CASE WHEN current_setting('track_commit_timestamp') = 'on'
                   THEN pg_xact_commit_timestamp(xmin) < :cutoff ELSE false END
        UNION ALL
        SELECT s.id, s.account, s.market, s.holdings, s.cash, s.reasons,
               s.observed_at, 1 AS priority
        FROM review.candidate_scoring_holdings AS s
        JOIN review.candidate_scoring_holdings_publications AS p
          ON p.snapshot_id = s.id
        WHERE s.observed_at < :cutoff AND p.published_at < :cutoff
    ), series AS (
        SELECT *, max(observed_at) FILTER (
            WHERE NOT jsonb_exists_any(reasons, CAST(:bad_reasons AS text[]))
        ) OVER (PARTITION BY account, market) AS last_good_snapshot_at
        FROM eligible
    )
    SELECT DISTINCT ON (account, market) account, market, holdings, cash, reasons,
                                         observed_at, last_good_snapshot_at
    FROM series
    ORDER BY account, market, observed_at DESC, priority DESC, id DESC
""")
_CRYPTO_SYMBOLS = text("""
    SELECT venue_symbol FROM (
        SELECT DISTINCT ON (i.venue_symbol) i.venue_symbol,
               coalesce(c.quote_volume, c.close * c.base_volume) AS turnover
        FROM public.crypto_instruments i
        JOIN public.crypto_candles_1d c ON c.instrument_id = i.id
        WHERE i.venue = :market AND i.product = :product AND i.quote_asset = :quote
          AND c.is_closed AND c.time >= :floor AND c.time + interval '1 day' < :cutoff
          AND c.ingested_at >= c.time + interval '1 day' AND c.ingested_at < :cutoff
        ORDER BY i.venue_symbol, c.time DESC
    ) AS latest
    ORDER BY turnover DESC NULLS LAST, venue_symbol LIMIT 200
""")
_BINANCE_BAR_SYMBOLS = text("""
    SELECT DISTINCT i.venue_symbol
    FROM public.crypto_instruments i
    JOIN public.crypto_candles_1d c ON c.instrument_id = i.id
    WHERE i.venue = 'binance' AND i.product = 'usdm_futures' AND i.quote_asset = 'USDT'
      AND c.time >= :floor AND c.time + interval '24 hours' < :cutoff
      AND coalesce(c.first_received_at, c.ingested_at) < :cutoff
""")
_BAR_LOOKBACK = timedelta(days=75)
_HOLDINGS_INCOMPLETE = frozenset(
    {
        "holdings_completeness_unknown",
        "invalid_broker_balance",
        "invalid_broker_holding",
        "duplicate_holding_symbol",
        "account_identity_unknown",
    }
)
_READ_FAILED = "holdings_read_failed"
_BAD_HOLDINGS_REASONS = sorted(_HOLDINGS_INCOMPLETE | {_READ_FAILED})
_HOLDINGS_PREFIXES = {
    "upbit": ("upbit:",),
    "kr": ("kis:", "toss:"),
    "us": ("kis:", "toss:"),
    "binance": ("binance-usdm:",),
}


def _account_ref(account: str) -> str:
    broker, _, _ = account.partition(":")
    return broker + ":" + sha256(account.encode()).hexdigest()[:16]


def _active_positions(rows, boards: dict[Board, set[str]]) -> dict[str, Any]:
    """Confirmed USD-M positions. Partial/failed reads never prove empty."""
    series = sorted(
        (
            row
            for row in rows
            if row["account"].startswith("binance-usdm:") and row["market"] == "binance"
        ),
        key=lambda row: (row["observed_at"], row["account"]),
        reverse=True,
    )
    identified = [
        row
        for row in series
        if valid_account(row["account"])
        and not row["account"].endswith(":identity_unknown")
        and "account_identity_unknown" not in row["reasons"]
    ]
    active = identified[0] if identified else None
    failure = next(
        (
            row
            for row in series
            if _READ_FAILED in row["reasons"] and row not in identified
        ),
        None,
    )
    unknown_failed = failure is not None and (
        active is None or failure["observed_at"] >= active["observed_at"]
    )
    if active is None and not unknown_failed:
        return {"positions": "snapshot_unavailable"}
    row = failure if unknown_failed else active
    assert row is not None
    if _READ_FAILED in row["reasons"]:
        return {"positions": "snapshot_unavailable"}
    symbols = {
        holding["symbol"]
        for holding in row["holdings"]
        if isinstance(holding, dict)
        and _holding_market(row["account"], holding) == "binance"
        and isinstance(holding.get("symbol"), str)
        and _positive_quantity(holding.get("quantity"))
    }
    boards["futures_close"].update(symbols)
    coverage: dict[str, Any] = {
        "positions": "confirmed_empty" if not symbols else "snapshot_available",
        "positions_oldest_observed_at": row["observed_at"].isoformat(),
    }
    return coverage


def _active_holdings(
    rows,
    market: Market,
    boards: dict[Board, set[str]],
    add_ons: AddOnInputs | None = None,
) -> dict[str, Any]:
    if market == "binance":
        return _active_positions(rows, boards)
    accounts = {}
    excluded = {}
    observed = []
    missing = []
    snapshot_market = "crypto" if market == "upbit" else market
    for prefix in _HOLDINGS_PREFIXES[market]:
        series = sorted(
            (row for row in rows if row["account"].startswith(prefix)),
            key=lambda row: (row["observed_at"], row["account"]),
            reverse=True,
        )
        identified = [
            row
            for row in series
            if valid_account(row["account"])
            and not row["account"].endswith(":identity_unknown")
            and "account_identity_unknown" not in row["reasons"]
        ]
        active_account = identified[0]["account"] if identified else None
        active = next(
            (
                row
                for row in identified
                if row["account"] == active_account and row["market"] == snapshot_market
            ),
            None,
        )
        for row in series:
            if row["account"] != active_account:
                excluded[_account_ref(row["account"])] = (
                    "retired" if row in identified else "unidentified"
                )
        failure = next(
            (
                row
                for row in series
                if _READ_FAILED in row["reasons"]
                and row not in identified
                and row["market"] == snapshot_market
            ),
            None,
        )
        unknown_failed = failure is not None and (
            active is None or failure["observed_at"] >= active["observed_at"]
        )
        if active is None and not unknown_failed:
            missing.append(
                _account_ref(active_account) if active_account else prefix[:-1]
            )
            continue
        row = failure if unknown_failed else active
        ref = (
            prefix + "unidentified"
            if active is None
            else _account_ref(active["account"])
        )
        last_good = active.get("last_good_snapshot_at") if active is not None else None
        if _READ_FAILED in row["reasons"]:
            state = "read_failed"
        else:
            symbols = {
                holding["symbol"]
                for holding in row["holdings"]
                if isinstance(holding, dict)
                and _holding_market(row["account"], holding) == market
                and isinstance(holding.get("symbol"), str)
                and _positive_quantity(holding.get("quantity"))
            }
            for symbol in symbols:
                boards["cash_raising" if is_parking(market, symbol) else "sell"].add(
                    symbol
                )
            if _HOLDINGS_INCOMPLETE.intersection(row["reasons"]):
                state = "partial"
            else:
                state = "ok" if symbols else "confirmed_empty"
                last_good = row["observed_at"]
            observed.append(row["observed_at"])
        if add_ons is not None:
            add_ons.accounts[ref] = AccountHoldings(
                row["observed_at"],
                state in {"ok", "confirmed_empty"},
                {
                    holding["symbol"]: holding
                    for holding in row["holdings"]
                    if state != "read_failed"
                    and isinstance(holding, dict)
                    and _holding_market(row["account"], holding) == market
                    and isinstance(holding.get("symbol"), str)
                    and _positive_quantity(holding.get("quantity"))
                },
                identity=row["account"],
                cash=row.get("cash") or {},
                reasons=tuple(row["reasons"]),
            )
        accounts[ref] = {
            "state": state,
            "observed_at": row["observed_at"].isoformat(),
            "last_good_snapshot_at": last_good.isoformat() if last_good else None,
        }
    coverage: dict[str, Any] = {"holdings": "snapshot_unavailable"}
    if accounts or excluded or missing:
        coverage.update(
            holdings_accounts=accounts,
            excluded_holdings_accounts=excluded,
            missing_holdings_accounts=missing,
        )
    if observed:
        coverage["holdings"] = (
            "snapshot_partial"
            if missing
            or any(
                item["state"] in {"partial", "read_failed"}
                for item in accounts.values()
            )
            else "snapshot_available"
        )
        coverage["holdings_oldest_observed_at"] = min(observed).isoformat()
    return coverage


_EQUITY_BARS = {
    "kr": """
        SELECT symbol, time, open, high, close, low, volume, value, source,
               ingested_at, first_received_at, venue
        FROM public.kr_candles_1d
        WHERE venue = 'KRX' AND symbol IN :symbols AND time >= :floor AND time < :ceiling
    """,
    "us": """
        SELECT symbol, time, open, high, close, low, adj_close, volume, value, source,
               ingested_at, first_received_at, exchange AS venue
        FROM public.us_candles_1d
        WHERE symbol IN :symbols AND time >= :floor AND time < :ceiling
    """,
}
_CRYPTO_BARS = """
    SELECT i.venue_symbol AS symbol, c.time, c.instrument_id, c.open, c.high, c.close, c.low,
           c.base_volume, c.quote_volume, c.is_closed,
           c.source, c.ingested_at, c.first_received_at, i.venue
    FROM public.crypto_candles_1d AS c
    JOIN public.crypto_instruments AS i ON i.id = c.instrument_id
    WHERE i.venue = :market AND i.product = :product
      AND (:market <> 'binance' OR i.quote_asset = 'USDT')
      AND i.venue_symbol IN :symbols AND c.time >= :floor AND c.time < :ceiling
"""


# Identity and all revisioned values from the daily-candle writer.
_BAR_VALUES = {
    "kr": ("open", "high", "low", "close", "volume", "value", "source"),
    "us": ("open", "high", "low", "close", "adj_close", "volume", "value", "source"),
    "crypto": (
        "open",
        "high",
        "low",
        "close",
        "base_volume",
        "quote_volume",
        "is_closed",
        "source",
    ),
}


def _bar_version(
    row: Mapping[str, Any],
    log: Sequence[Mapping[str, Any]],
    fields: tuple[str, ...],
    cutoff: datetime,
) -> tuple[dict[str, Any], datetime] | None:
    """Walk backwards from the current row through each post-cutoff write."""
    written = row["ingested_at"]
    first = row["first_received_at"]
    if first is not None and first > written:
        return None
    values = tuple(row[field] for field in fields)
    for revision in log:
        # READ COMMITTED can return revisions committed after we read the bar.
        # Limit replay to the version witnessed by that first statement.
        if revision["observed_at"] > row["ingested_at"]:
            continue
        if written < cutoff:
            break
        previous = revision["prev_ingested_at"]
        if (
            revision["observed_at"] != written
            or previous is None
            or previous > written
            or (first is not None and previous < first)
            or values != tuple(revision[f"new_{field}"] for field in fields)
        ):
            return None
        values = tuple(revision[f"prev_{field}"] for field in fields)
        written = previous
    if written >= cutoff:
        return None
    return dict(zip(fields, values, strict=True)), written


async def _bar_revisions(
    db: AsyncSession, market: Market, params: dict[str, Any]
) -> dict[tuple[str, datetime, Any], list[Mapping[str, Any]]]:
    if market in ("kr", "us"):
        table, key = (
            ("kr_candles_1d", "venue")
            if market == "kr"
            else ("us_candles_1d", "exchange")
        )
        identity = f"r.symbol, r.{key} AS bar_key"
        join = ""
        filters = "r.symbol IN :symbols"
        if market == "kr":
            filters += " AND r.venue = 'KRX'"
    else:
        table = "crypto_candles_1d"
        identity = "i.venue_symbol AS symbol, r.instrument_id AS bar_key"
        join = "JOIN public.crypto_instruments i ON i.id = r.instrument_id"
        filters = (
            "i.venue_symbol IN :symbols AND i.venue = :market AND i.product = :product"
        )
    statement = text(f"""
        SELECT {identity}, r.*
        FROM public.{table}_revisions r
        {join}
        WHERE {filters} AND r.time >= :floor AND r.time < :ceiling
          AND r.observed_at >= :known_at
        ORDER BY r.observed_at DESC, r.id DESC
    """).bindparams(bindparam("symbols", expanding=True))
    logs: dict[tuple[str, datetime, Any], list[Mapping[str, Any]]] = defaultdict(list)
    for entry in (await db.execute(statement, params)).mappings():
        logs[entry["symbol"], entry["time"], entry["bar_key"]].append(entry)
    return logs


def _holding_market(account: str, holding: dict[str, Any]) -> str | None:
    if account.startswith("upbit:"):
        return "upbit"
    if account.startswith("binance-usdm:"):
        return "binance"
    if account.startswith("binance:"):
        return "binance"
    currency = holding.get("currency")
    if currency == "USD":
        return "us"
    if currency == "KRW":
        return "kr"
    return None


@dataclass(frozen=True, slots=True)
class HeldAccount:
    """One active account's holdings as the scoring run read them (hk 8024)."""

    ref: str
    observed_at: datetime
    #: ``True`` when the stored read carries none of the incomplete/failed reasons.
    complete: bool
    quantities: dict[str, Decimal]


async def held_quantities(
    db: AsyncSession, market: Market, cutoff: datetime
) -> list[HeldAccount]:
    """Held quantities per active account, read exactly as ``symbols_at`` reads them.

    Same query, same cutoff and same active-account rule as the holdings the
    scoring run ranked its sell board from, so a run's board and these quantities
    describe one snapshot. Crypto futures positions are not holdings here
    (``binance`` returns nothing). A symbol is kept only with a positive finite
    quantity; a symbol the snapshot lists with no quantity is absent, not zero.
    """
    if market == "binance":
        return []
    rows = (
        (
            await db.execute(
                _HOLDINGS, {"cutoff": cutoff, "bad_reasons": _BAD_HOLDINGS_REASONS}
            )
        )
        .mappings()
        .all()
    )
    snapshot_market = "crypto" if market == "upbit" else market
    accounts: list[HeldAccount] = []
    for prefix in _HOLDINGS_PREFIXES[market]:
        series = sorted(
            (row for row in rows if row["account"].startswith(prefix)),
            key=lambda row: (row["observed_at"], row["account"]),
            reverse=True,
        )
        identified = [
            row
            for row in series
            if valid_account(row["account"])
            and not row["account"].endswith(":identity_unknown")
            and "account_identity_unknown" not in row["reasons"]
        ]
        if not identified:
            continue
        active_account = identified[0]["account"]
        active = next(
            (
                row
                for row in identified
                if row["account"] == active_account and row["market"] == snapshot_market
            ),
            None,
        )
        if active is None:
            continue
        quantities: dict[str, Decimal] = {}
        for holding in active["holdings"]:
            if (
                isinstance(holding, dict)
                and _holding_market(active["account"], holding) == market
                and isinstance(holding.get("symbol"), str)
                and _positive_quantity(holding.get("quantity"))
            ):
                symbol = holding["symbol"]
                quantities[symbol] = quantities.get(symbol, Decimal(0)) + Decimal(
                    str(holding["quantity"])
                )
        accounts.append(
            HeldAccount(
                ref=_account_ref(active["account"]),
                observed_at=active["observed_at"],
                complete=not _HOLDINGS_INCOMPLETE.intersection(active["reasons"])
                and _READ_FAILED not in active["reasons"],
                quantities=quantities,
            )
        )
    return accounts


def _positive_quantity(value: Any) -> bool:
    try:
        parsed = Decimal(str(value))
    except InvalidOperation:
        return False
    return parsed.is_finite() and parsed > 0


_PARKING_MARKET = {"kr": "equity_kr", "us": "equity_us"}


def is_parking(market: Market, symbol: str) -> bool:
    parking_market = _PARKING_MARKET.get(market)
    return parking_market is not None and is_parking_instrument(symbol, parking_market)


async def read_watchlist(db: AsyncSession, market: Market, cutoff: datetime):
    return (
        (
            await db.execute(
                _WATCHLIST,
                {"market": "us_day" if market == "us" else market, "cutoff": cutoff},
            )
        )
        .mappings()
        .all()
    )


async def symbols_at(
    db: AsyncSession,
    market: Market,
    cutoff: datetime,
    *,
    add_ons: AddOnInputs | None = None,
) -> tuple[dict[Board, set[str]], dict[str, Any]]:
    """Board membership known before the cutoff.

    Reduce (``sell``) and ``cash_raising`` rows come only from confirmed
    holdings; parking instruments appear only on ``cash_raising``.
    Binance ``futures_close`` comes from the confirmed USD-M position
    snapshot (P4 live pilot account); new shorts come from the futures
    universe and sell-side watchlist entries.
    """
    watchlist = await read_watchlist(db, market, cutoff)
    boards: dict[Board, set[str]] = {board: set() for board in BOARDS}
    buy = boards["buy"]
    buy.update(
        row["symbol"] for row in watchlist if row["allowed_side"] in ("buy", "both")
    )
    holdings = (
        (
            await db.execute(
                _HOLDINGS,
                {
                    "cutoff": cutoff,
                    "bad_reasons": _BAD_HOLDINGS_REASONS,
                },
            )
        )
        .mappings()
        .all()
    )
    if holdings and market in ("kr", "us", "upbit"):
        await record_collection_reader_hits(
            f"candidate_scoring_holdings:{market}", kind="strategy"
        )
    coverage = _active_holdings(holdings, market, boards, add_ons)
    if market in ("kr", "us"):
        buy.update(
            (
                await db.execute(
                    _MOMENTUM,
                    {
                        "market": market,
                        "floor": cutoff - timedelta(days=7),
                        "cutoff": cutoff,
                    },
                )
            ).scalars()
        )
    elif market == "binance":
        discovered = await _binance_buy_symbols(db, cutoff)
        buy.update(discovered)
        boards["futures_short"].update(discovered)
        boards["futures_short"].update(
            row["symbol"]
            for row in watchlist
            if row["allowed_side"] in ("sell", "both")
        )
    else:
        buy.update(
            (
                await db.execute(
                    _CRYPTO_SYMBOLS,
                    {
                        "market": market,
                        "product": "spot",
                        "quote": "KRW",
                        "floor": cutoff - timedelta(days=7),
                        "cutoff": cutoff,
                    },
                )
            ).scalars()
        )
    boards["buy"] = {symbol for symbol in buy if not is_parking(market, symbol)}
    return boards, coverage


def equity_session_date(market: Literal["kr", "us"], value: datetime) -> date:
    return value.astimezone(ZoneInfo("Asia/Seoul") if market == "kr" else UTC).date()


def equity_close(market: Literal["kr", "us"], day: date) -> datetime | None:
    bounds = regular_session_bounds(market, day)
    return bounds[1] if bounds else None


def daily_settlement(market: Literal["kr", "us"], day: date) -> datetime | None:
    close = equity_close(market, day)
    if close is not None and market == "kr":
        return datetime.combine(day, KR_DAILY_SETTLEMENT, ZoneInfo("Asia/Seoul"))
    return close


async def daily_bars(
    db: AsyncSession,
    market: Market,
    symbols: set[str],
    floor: datetime,
    ceiling: datetime,
    known_at: datetime,
) -> dict[str, list[Bar]]:
    if not symbols:
        return {}
    sql = _EQUITY_BARS.get(market, _CRYPTO_BARS)
    params = {
        "market": market,
        "product": "usdm_futures" if market == "binance" else "spot",
        "symbols": sorted(symbols),
        "floor": floor,
        "ceiling": ceiling,
        "known_at": known_at,
    }
    statement = text(sql).bindparams(bindparam("symbols", expanding=True))
    rows = (await db.execute(statement, params)).mappings().all()
    if rows:
        await record_collection_reader_hits(f"{market}_candles_1d", kind="strategy")
    logs = {}
    if any(row["ingested_at"] >= known_at for row in rows):
        logs = await _bar_revisions(db, market, params)
    fields = _BAR_VALUES[market if market in ("kr", "us") else "crypto"]
    selected: dict[tuple[str, datetime], Bar] = {}
    for row in rows:
        if market in ("kr", "us"):
            close_at = daily_settlement(
                market, equity_session_date(market, row["time"])
            )
        else:
            close_at = row["time"] + timedelta(days=1)
        key = (row["symbol"], row["time"], row.get("instrument_id", row["venue"]))
        version = _bar_version(row, logs.get(key, ()), fields, known_at)
        if version is None or close_at is None:
            continue
        values, observed = version
        if observed < close_at or values.get("is_closed") is False:
            continue
        close = values["close"]
        if market == "kr":
            turnover = values["value"]
        elif market == "us":
            turnover = close * values["volume"]
        else:
            turnover = values["quote_volume"]
            if turnover is None:
                turnover = close * values["base_volume"]
        candidate = Bar(
            close, values["low"], turnover, close_at, observed, values["source"]
        )
        previous = selected.get((row["symbol"], close_at))
        if previous is None or (observed, candidate.source) > (
            previous.first_observed_at,
            previous.source,
        ):
            selected[row["symbol"], close_at] = candidate
    result: dict[str, list[Bar]] = {}
    for (symbol, _), bar in sorted(selected.items()):
        result.setdefault(symbol, []).append(bar)
    return result


async def _binance_buy_symbols(db: AsyncSession, cutoff: datetime) -> list[str]:
    # The holdings feed has no Binance scope. Discover potential symbols from
    # the full price window, including bars since revised, then prove and sort
    # their last available turnover using the same replay as scoring.
    floor = cutoff - _BAR_LOOKBACK
    symbols = set(
        (
            await db.execute(_BINANCE_BAR_SYMBOLS, {"floor": floor, "cutoff": cutoff})
        ).scalars()
    )
    bars = await daily_bars(db, "binance", symbols, floor, cutoff, cutoff)

    def turnover_key(symbol: str) -> tuple[bool, Decimal, str]:
        turnover = bars[symbol][-1].turnover
        if turnover is None or not turnover.is_finite() or turnover < 0:
            return True, Decimal(0), symbol
        return False, -turnover, symbol

    return sorted(bars, key=turnover_key)[:200]


async def _kr_inputs(
    db: AsyncSession,
    values: dict[str, dict[str, Observation]],
    cutoff: datetime,
) -> dict[str, Observation]:
    flows = (
        await db.scalars(
            select(InvestorFlowSnapshot)
            .where(
                InvestorFlowSnapshot.symbol.in_(values),
                InvestorFlowSnapshot.market == "kr",
                InvestorFlowSnapshot.updated_at < cutoff,
                InvestorFlowSnapshot.collected_at < cutoff,
                InvestorFlowSnapshot.created_at < cutoff,
                InvestorFlowSnapshot.collected_at >= cutoff - timedelta(days=10),
            )
            .order_by(
                InvestorFlowSnapshot.snapshot_date.desc(),
                InvestorFlowSnapshot.id.desc(),
            )
        )
    ).all()
    if flows:
        await record_collection_reader_hits("investor_flow_snapshots", kind="strategy")
    for row in flows:
        event = equity_close("kr", row.snapshot_date)
        if row.foreign_net is not None and event is not None and event < cutoff:
            values[row.symbol].setdefault(
                "investor_flow",
                Observation(
                    Decimal(row.foreign_net),
                    event,
                    max(row.created_at, row.updated_at, row.collected_at),
                    row.source,
                ),
            )

    flags = (
        await db.scalars(
            select(KRSymbolTradingFlag)
            .where(
                KRSymbolTradingFlag.symbol.in_(values),
                KRSymbolTradingFlag.observed_at < cutoff,
                KRSymbolTradingFlag.updated_at < cutoff,
            )
            .order_by(KRSymbolTradingFlag.observed_at, KRSymbolTradingFlag.category)
        )
    ).all()
    by_symbol: dict[str, list[KRSymbolTradingFlag]] = {}
    for row in flags:
        by_symbol.setdefault(row.symbol, []).append(row)
    risk = {}
    for symbol, rows in by_symbol.items():
        adverse = [
            row for row in rows if row.state in EXCLUDED_STATES.get(row.category, ())
        ]
        if adverse:
            row = adverse[-1]
            risk[symbol] = Observation(
                Decimal(1),
                row.observed_at,
                max(row.observed_at, row.updated_at),
                f"{row.source}:{row.category}:{row.state}",
            )
        elif {
            row.category
            for row in rows
            if row.state != "unmapped"
            and row.state in STATES_BY_CATEGORY.get(row.category, ())
        } == set(CATEGORIES):
            risk[symbol] = Observation(
                Decimal(0),
                max(row.observed_at for row in rows),
                max(max(row.updated_at, row.observed_at) for row in rows),
                "kr_symbol_trading_flags",
            )
    return risk


async def _upbit_exclusions(
    db: AsyncSession, symbols: set[str], cutoff: datetime
) -> dict[str, Observation]:
    rows = (
        await db.scalars(
            select(UpbitSymbolUniverse).where(
                UpbitSymbolUniverse.market.in_(symbols),
                UpbitSymbolUniverse.market_event_observed_at < cutoff,
            )
        )
    ).all()
    await record_collection_reader_hits("upbit_symbol_universe", kind="strategy")
    exclusions = {}
    for row in rows:
        observed = row.market_event_observed_at
        if observed is None:
            continue
        event = classify_market_event(
            market=row.market,
            market_event=row.market_event,
            observed_at=observed,
            now=cutoff,
        )
        blocked = event.state == "warning" or event.caution_active
        if blocked or event.state == "none":
            exclusions[row.market] = Observation(
                Decimal(int(blocked)), observed, observed, f"upbit:{event.state}"
            )
    return exclusions


async def _asset_exclusions(
    db: AsyncSession, market: Market, symbols: set[str], cutoff: datetime
) -> dict[str, AssetExclusionReason]:
    if market == "upbit":
        return {
            symbol: "stablecoin"
            for symbol in symbols
            if (base := base_of_krw_market(symbol))
            and exclusion_reason(base) == "stable_list"
        }
    if market != "us" or not symbols:
        return {}
    rows = await db.scalars(
        select(USSymbolUniverse).where(
            USSymbolUniverse.symbol.in_(symbols),
            USSymbolUniverse.created_at < cutoff,
            USSymbolUniverse.updated_at < cutoff,
            USSymbolUniverse.toss_master_updated_at.is_(None)
            | (USSymbolUniverse.toss_master_updated_at < cutoff),
        )
    )
    return {
        row.symbol: "leveraged_or_inverse_etf"
        for row in rows
        if derive_asset_type(
            SymbolMaster(
                security_type=row.security_type,
                leverage_factor=row.leverage_factor,
                is_common_stock=row.is_common_stock,
                name_en=row.name_en,
            )
        )
        == ASSET_LEVERAGED_ETF
    }


async def load_candidates(
    db: AsyncSession,
    market: Market,
    cutoff: datetime,
    *,
    add_ons: AddOnInputs | None = None,
) -> tuple[dict[Board, list[Candidate]], dict[str, Any], dict[str, dict[str, Any]]]:
    if cutoff.utcoffset() is None or cutoff > datetime.now(UTC):
        raise ValueError("scoring cutoff must be a timezone-aware instant in the past")
    if add_ons is None:
        by_side, coverage = await symbols_at(db, market, cutoff)
    else:
        add_ons.market = market
        by_side, coverage = await symbols_at(db, market, cutoff, add_ons=add_ons)
    patterns, pattern_evidence = await read_chart_patterns(db, market, cutoff)
    held = (
        by_side.get("sell", set())
        | by_side.get("cash_raising", set())
        | by_side.get("futures_close", set())
    )
    pattern_candidates: dict[Board, dict[str, str]] = defaultdict(dict)
    for symbol, observation in patterns.items():
        if symbol in held or is_parking(market, symbol):
            continue
        if observation.value > 0:
            board: Board = "buy"
        elif market == "binance":
            board = "futures_short"
        else:
            continue
        by_side[board].add(symbol)
        pattern_candidates[board][symbol] = observation.source
    if pattern_candidates:
        coverage["candidate_sources"] = dict(pattern_candidates)
    if add_ons is not None:
        add_ons.discovered_buys.update(by_side["buy"])
        by_side["buy"].update(by_side["sell"])
    symbols = set().union(*by_side.values())
    bars = await daily_bars(db, market, symbols, cutoff - _BAR_LOOKBACK, cutoff, cutoff)
    # hk 7912: the intraday move measures from the previous settled close, so it
    # reads the settled daily bars, never the cutoff's own auction close the KR
    # block below appends for the price factors.
    price_bars = bars
    if market == "kr" and symbols:
        today = equity_session_date("kr", cutoff)
        closes = await decision_closes(db, sorted(symbols), cutoff)
        price_bars = dict(bars)
        for symbol in symbols:
            selected = closes.get(symbol)
            day = selected.bar.time.date() if selected is not None else today
            history = [
                row
                for row in bars.get(symbol, ())
                if equity_session_date("kr", row.event_at) < today
                and (selected is None or equity_session_date("kr", row.event_at) != day)
            ]
            if selected is not None:
                history.append(
                    Bar(
                        selected.bar.close,
                        selected.bar.low,
                        selected.turnover,
                        at_kst(day, KRX_AUCTION_START),
                        selected.observed_at,
                        selected.basis,
                    )
                )
            price_bars[symbol] = history
    values = {
        symbol: price_factors(price_bars.get(symbol, []), cutoff) for symbol in symbols
    }
    exclusions = {}
    factor_sources = await add_provisional_factors(db, market, cutoff, values, bars)
    attach_chart_patterns(values, patterns, pattern_evidence)
    factor_sources["chart_pattern"] = pattern_evidence
    pending_news = await add_non_price(db, market, cutoff, values) if symbols else {}
    if symbols and market == "kr":
        exclusions = await _kr_inputs(db, values, cutoff)
    if symbols and market == "upbit":
        exclusions = await _upbit_exclusions(db, symbols, cutoff)
    if add_ons is not None and by_side["sell"]:
        from app.services.candidate_scoring.add_ons import load_add_on_evidence

        await load_add_on_evidence(
            db, market, cutoff, by_side["sell"], price_bars, add_ons
        )
    asset_exclusions = await _asset_exclusions(db, market, by_side["buy"], cutoff)
    return (
        {
            side: [
                Candidate(
                    symbol,
                    values[symbol],
                    exclusions.get(symbol),
                    pending_news.get(symbol, 0),
                    asset_exclusions.get(symbol) if side == "buy" else None,
                )
                for symbol in sorted(universe)
            ]
            for side, universe in by_side.items()
        },
        coverage,
        factor_sources,
    )
