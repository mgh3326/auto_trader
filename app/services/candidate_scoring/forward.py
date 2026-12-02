"""Read DB bars for fixed-horizon evaluation of an immutable scoring run."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.candidate_scoring.evaluation import diagnostics, net_returns
from app.services.candidate_scoring.inputs import (
    daily_bars,
    daily_settlement,
    equity_session_date,
)
from app.services.candidate_scoring.policy import Market
from app.services.candidate_scoring.price_factors import Bar
from app.services.market_events.session_calendar import next_trading_session


def closing_dates(market: Market, cutoff: datetime, horizon: int) -> list[datetime]:
    if market in ("kr", "us"):
        day = equity_session_date(market, cutoff)
        closes = []
        while len(closes) <= horizon:
            close = daily_settlement(market, day)
            if close is not None and close > cutoff:
                closes.append(close)
            following = next_trading_session(market, day)
            if following is None:
                break
            day = following
        return closes
    first = cutoff.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    if first <= cutoff:
        first += timedelta(days=1)
    return [first + timedelta(days=offset) for offset in range(horizon + 1)]


def _comparable(market: Market, entry: Bar, exit: Bar) -> bool:
    # The IEX collector requests split-adjusted bars and writes one fetched
    # symbol batch at a shared insert time. Older batches can predate a split.
    return market != "us" or (
        entry.source == exit.source == "alpaca_iex"
        and entry.first_observed_at == exit.first_observed_at
    )


def _metrics(
    rows: list[dict[str, Any]], returns: dict[str, Fraction]
) -> dict[str, Any]:
    columns: dict[str, dict[str, Fraction]] = {"composite": {}}
    for row in rows:
        score = (
            row.get("buy_strength")
            or row.get("reduce_basis")
            or row.get("short_strength")
        )
        if score is not None:
            columns["composite"][row["symbol"]] = Fraction(score)
        for name, factor in row["factors"].items():
            column = columns.setdefault(name, {})
            if factor["percentile"] is not None:
                column[row["symbol"]] = Fraction(factor["percentile"])
    metrics = {}
    for name, scores in columns.items():
        stats = diagnostics(scores, returns)
        metrics[name] = {
            "sample_size": stats.sample_size,
            "rank_ic": stats.rank_ic,
            "decile_spread": str(stats.decile_spread)
            if stats.decile_spread is not None
            else None,
        }
    return metrics


async def evaluate_run(
    db: AsyncSession, market: Market, run: dict[str, Any], as_of: datetime
) -> dict[str, Any]:
    cutoff = datetime.fromisoformat(run["cutoff_at"])
    if as_of.utcoffset() is None or as_of <= cutoff:
        raise ValueError("evaluation as_of must be timezone-aware and after the cutoff")
    horizons = run["horizons"]
    dates = closing_dates(market, cutoff, max(horizons))
    # Directional boards only. Funding order is not a forward-return bet, and
    # a futures short earns the price fall, so it is scored like a reduction.
    boards = {"buy": "buy", "sell": "sell", "futures_short": "sell"}
    rows_by_board = {
        board: run[board] for board in boards if isinstance(run.get(board), list)
    }
    add_ons = [
        row for row in rows_by_board.get("buy", []) if row.get("row_kind") == "add_on"
    ]
    if add_ons:
        rows_by_board["add_on"] = add_ons
        rows_by_board["buy"] = [
            row for row in rows_by_board["buy"] if row.get("row_kind") != "add_on"
        ]
        boards["add_on"] = "buy"
    ranked = {
        board: [row for row in rows if row["rank"] is not None]
        for board, rows in rows_by_board.items()
    }
    symbols = {row["symbol"] for rows in ranked.values() for row in rows}
    bars = await daily_bars(
        db,
        market,
        symbols,
        cutoff - timedelta(days=2),
        min(as_of, dates[-1]) if dates else as_of,
        as_of,
    )
    closes = {
        symbol: {bar.event_at: bar for bar in rows} for symbol, rows in bars.items()
    }
    evaluation: dict[str, Any] = {}
    for horizon in horizons:
        prices = {
            symbol: (series[dates[0]].close, series[dates[horizon]].close)
            for symbol, series in closes.items()
            if len(dates) > horizon
            and dates[0] in series
            and dates[horizon] in series
            and _comparable(market, series[dates[0]], series[dates[horizon]])
        }
        results = {}
        for board, side_rows in ranked.items():
            side_symbols = {row["symbol"] for row in side_rows}
            returns = net_returns(
                {
                    symbol: pair
                    for symbol, pair in prices.items()
                    if symbol in side_symbols
                },
                boards[board],
                Decimal(run["cost_bps"]),
            )
            results[board] = {
                "net_forward_returns": {
                    symbol: str(value) for symbol, value in returns.items()
                },
                "missing_symbols": sorted(side_symbols - returns.keys()),
                "metrics": _metrics(rows_by_board[board], returns),
            }
        evaluation[str(horizon)] = results
    return {"run_id": run["run_id"], "as_of": as_of.isoformat(), "horizons": evaluation}
