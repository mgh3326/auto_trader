"""Build first-detection candidates from hk 7457 and label them later."""

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.candidate_scoring import early_store
from app.services.candidate_scoring.early_quotes import load_prices
from app.services.candidate_scoring.early_rules import features, outcome
from app.services.candidate_scoring.inputs import daily_bars, load_candidates
from app.services.candidate_scoring.policy import Market, Policy
from app.services.candidate_scoring.ranking import Board, Candidate
from app.services.candidate_scoring.runs import build_payload
from app.services.market_events.session_calendar import previous_trading_session

LABEL_KINDS = ("30", "60", "session")


async def lock_market(db: AsyncSession, market: Market) -> None:
    # Assign the detection clock only after any prior writer for this market
    # commits. A concurrent later cutoff cannot win first detection.
    await db.execute(
        text(
            "SELECT pg_advisory_xact_lock(hashtext('candidate_early_detection'), hashtext(:market))"
        ),
        {"market": market},
    )


async def with_intraday_features(
    db: AsyncSession,
    market: Market,
    cutoff: datetime,
    opened: datetime,
    closed: datetime,
    universe: Mapping[Board, Sequence[Candidate]],
    pair_minutes: int,
) -> tuple[dict[Board, list[Candidate]], dict[str, dict]]:
    symbols = {
        candidate.symbol for candidates in universe.values() for candidate in candidates
    }
    partners = (
        await early_store.load_pairs(db, cutoff) if symbols and market == "kr" else {}
    )
    minute_symbols = symbols | {
        p for symbol in symbols for p in partners.get(symbol, {})
    }
    minutes = await early_store.load_minutes(
        db, market, minute_symbols, opened, closed, cutoff
    )
    intraday = {
        symbol: features(symbol, minutes, partners, opened, cutoff, pair_minutes)
        for symbol in symbols
    }
    enriched = {
        side: [
            replace(
                candidate,
                factors={**candidate.factors, **intraday[candidate.symbol][0]},
            )
            for candidate in candidates
        ]
        for side, candidates in universe.items()
    }
    return enriched, {symbol: evidence for symbol, (_, evidence) in intraday.items()}


async def detection_rows(
    db: AsyncSession,
    market: Market,
    cutoff: datetime,
    policy: Policy,
    pair_minutes: int,
) -> list[dict]:
    day = early_store.session_date(market, cutoff)
    bounds = early_store.session_bounds(market, day)
    if bounds is None or not bounds[0] <= cutoff < bounds[1]:
        return []
    opened, closed = bounds
    universe, coverage, factor_sources = await load_candidates(db, market, cutoff)
    enriched, intraday = await with_intraday_features(
        db,
        market,
        cutoff,
        opened,
        closed,
        universe,
        pair_minutes,
    )
    if not intraday:
        return []
    payload = build_payload(enriched, cutoff, market, policy, coverage, factor_sources)
    priced, price_reason = await load_prices(db, market, intraday.keys(), cutoff)
    prior = (
        previous_trading_session(market, day)
        if market in ("kr", "us")
        else day - timedelta(days=1)
    )
    previous = await daily_bars(
        db, market, set(intraday), opened - timedelta(days=14), opened, cutoff
    )
    rows = []
    for side, score_field, book_side in (
        ("buy", "buy_strength", "ask"),
        ("sell", "reduce_basis", "bid"),
    ):
        for candidate in payload[side]:
            if candidate[score_field] is None:
                continue
            symbol = candidate["symbol"]
            prices = {
                field: priced.get(symbol, {}).get(field)
                or {"value": None, "reason": price_reason}
                for field in ("bid", "ask", "last_trade")
            }
            baseline = next(
                (
                    field
                    for field in (book_side, "last_trade")
                    if prices[field]["value"] is not None
                ),
                None,
            )
            prior_bars = previous.get(symbol, [])
            previous_close = None
            if prior_bars:
                bar = prior_bars[-1]
                # A UTC daily crypto settlement timestamp belongs to the day
                # whose candle just ended, whereas equity settles on session day.
                close_day = early_store.session_date(
                    market,
                    bar.event_at
                    - (
                        timedelta(microseconds=1)
                        if market in ("binance", "upbit")
                        else timedelta()
                    ),
                )
                if close_day == prior and bar.close.is_finite() and bar.close > 0:
                    previous_close = {
                        "value": str(bar.close),
                        "source": bar.source,
                        "event_at": bar.event_at.isoformat(),
                        "first_observed_at": bar.first_observed_at.isoformat(),
                    }
            rows.append(
                {
                    "market": market,
                    "session_date": day,
                    "symbol": symbol,
                    "rule": f"scored_{side}_v1",
                    "detected_at": cutoff,
                    "payload": {
                        "score": candidate[score_field],
                        "candidate": candidate,
                        "policy_version": payload["policy_version"],
                        "rules": payload["rules"][side],
                        "features": intraday[symbol],
                        "coverage": coverage,
                        "pair_minutes": pair_minutes,
                        "prices": prices,
                        "return_price_field": baseline,
                        "return_price": prices[baseline]["value"] if baseline else None,
                        "previous_close": previous_close,
                    },
                }
            )
    return rows


async def label_rows(
    db: AsyncSession, market: Market, day: date, as_of: datetime
) -> list[dict]:
    bounds = early_store.session_bounds(market, day)
    if bounds is None:
        return []
    opened, closed = bounds
    detections = await early_store.report(db, market, day)
    pending = [
        row
        for row in detections
        if not all(kind in row["labels"] for kind in LABEL_KINDS)
    ]
    minutes = await early_store.load_minutes(
        db, market, {row["symbol"] for row in pending}, opened, closed, as_of
    )
    rows = []
    for detection in pending:
        evidence = detection["payload"]
        reference = evidence["previous_close"]
        price = evidence["return_price"]
        for kind in LABEL_KINDS:
            if kind in detection["labels"]:
                continue
            payload = outcome(
                kind,
                minutes.get(detection["symbol"], []),
                detected_at=datetime.fromisoformat(detection["detected_at"]),
                opened=opened,
                closed=closed,
                label_at=as_of,
                price=Decimal(price) if price is not None else None,
                previous_close=Decimal(reference["value"])
                if reference is not None
                else None,
                kr_auction=market == "kr",
            )
            if payload is not None:
                rows.append(
                    {
                        "market": market,
                        "session_date": day,
                        "symbol": detection["symbol"],
                        "rule": detection["rule"],
                        "kind": kind,
                        "label_at": as_of,
                        "payload": payload,
                    }
                )
    return rows
