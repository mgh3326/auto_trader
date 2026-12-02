"""Orchestrate the three independent Naver market-wide daily sources."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

from app.services.kr_market_daily.client import (
    SOURCE,
    TRADE_TYPES,
    InvestorFetchError,
    NaverMarketDailyClient,
)
from app.services.kr_market_daily.revisions import CONFIRMED, basis_for
from app.services.kr_market_daily.store import (
    append_investor_revisions,
    insert_investor_intraday,
    insert_market_daily,
)

MARKETS = ("KOSPI", "KOSDAQ")


async def collect_market_daily(
    *,
    target_date: date,
    today: date,
    client: NaverMarketDailyClient,
    session: Any | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Fetch facts and optionally insert them; no source failure is an empty success."""
    breadth: list[dict[str, Any]] = []
    if target_date == today:
        from app.services.research_candles.session_segment import (
            KRX_AFTER,
            KRX_REGULAR,
            session_segment_of,
        )

        for market in ("KOSPI", "KOSDAQ"):
            started_at = now or datetime.now(UTC)
            segment = session_segment_of("kr", "KRX", started_at)
            label = {KRX_REGULAR: "intraday", KRX_AFTER: "after_close"}.get(segment)
            if label is not None:
                row = await client.fetch_breadth(market)
                observed_at = now or datetime.now(UTC)
                received_segment = session_segment_of("kr", "KRX", observed_at)
                received_label = {
                    KRX_REGULAR: "intraday",
                    KRX_AFTER: "after_close",
                }.get(received_segment)
                if received_label is None:
                    continue
                breadth.append(
                    {
                        **row,
                        "trade_date": target_date,
                        "session_label": received_label,
                        "observed_at": observed_at,
                        "source": SOURCE,
                        "first_received_at": observed_at,
                    }
                )

    investors: list[dict[str, Any]] = []
    for market in ("KOSPI", "KOSDAQ"):
        rows = await client.fetch_investors(market, target_date)
        received_at = now or datetime.now(UTC)
        investors.extend(
            {
                **row,
                "market": market,
                "trade_date": target_date,
                "source": SOURCE,
                "first_received_at": received_at,
            }
            for row in rows
        )

    rows = await client.fetch_deposits()
    received_at = now or datetime.now(UTC)
    deposits = [
        {**row, "source": SOURCE, "first_received_at": received_at} for row in rows
    ]
    inserted = None
    if session is not None:
        inserted = await insert_market_daily(
            session,
            breadth=breadth,
            investors=investors,
            deposits=deposits,
            first_received_at=received_at,
        )
        await session.commit()
    return {
        "trade_date": target_date.isoformat(),
        "breadth": breadth,
        "investor_groups": investors,
        "deposit_credit": deposits,
        "inserted": inserted,
    }


async def collect_investor_confirmation(
    *,
    today: date,
    client: NaverMarketDailyClient,
    session: Any | None = None,
    trade_date: date | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Recollect T-1's KRX daily investor rows and append revisions (hk 8034).

    ``trade_date`` defaults to the XKRX session before ``today`` and then ``today`` must
    itself be a session (a holiday run is a no-op); an explicit date skips that check.
    The basis follows the
    receipt time of each market's response (see ``revisions.basis_for``). A market
    whose daily row is absent is reported, never treated as unchanged.
    """
    from app.services.market_events.session_calendar import (
        is_trading_session,
        previous_trading_session,
    )

    if trade_date is None and not is_trading_session("kr", today):
        return {"status": "not_a_session", "today": today.isoformat(), "markets": {}}
    target = trade_date or previous_trading_session("kr", today)
    if target is None:
        return {"status": "calendar_unknown", "today": today.isoformat(), "markets": {}}

    markets: dict[str, dict[str, Any]] = {}
    for market in MARKETS:
        rows = await client.fetch_investors(market, target)
        received_at = now or datetime.now(UTC)
        if not rows:
            markets[market] = {"status": "daily_row_absent", "appended": []}
            continue
        basis = basis_for(target, received_at)
        observed = [{**row, "source": SOURCE} for row in rows]
        appended: list[dict[str, Any]] = []
        if session is not None:
            appended = await append_investor_revisions(
                session,
                market=market,
                trade_date=target,
                observed=observed,
                basis=basis,
                first_received_at=received_at,
            )
        markets[market] = {
            "status": "ok",
            "basis": basis,
            "observed": len(observed),
            "appended": appended if session is not None else None,
            "received_at": received_at,
        }
    if session is not None:
        await session.commit()
    ok = [m for m in markets.values() if m["status"] == "ok"]
    complete = len(ok) == len(MARKETS)
    return {
        "status": "ok" if complete else "daily_row_absent",
        "trade_date": target.isoformat(),
        "confirmed": complete and all(m["basis"] == CONFIRMED for m in ok),
        "markets": markets,
    }


async def collect_investor_intraday(
    *,
    today: date,
    client: NaverMarketDailyClient,
    session: Any | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Poll today's provisional cumulative investor series for KRX/NXT x KOSPI/KOSDAQ.

    One failing venue/market is recorded in ``errors`` and does not drop the others.
    Rows are provisional and cumulative; they never replace the daily rows.
    """
    from app.services.market_events.session_calendar import is_trading_session

    if not is_trading_session("kr", today):
        return {"status": "not_a_session", "today": today.isoformat(), "series": {}}
    series: dict[str, dict[str, Any]] = {}
    errors: list[dict[str, str]] = []
    for venue in TRADE_TYPES:
        for market in MARKETS:
            key = f"{venue}_{market}"
            try:
                rows = await client.fetch_investor_intraday(venue, market)
            except InvestorFetchError as exc:
                errors.append({"series": key, "error": str(exc)})
                continue
            received_at = now or datetime.now(UTC)
            stored = [
                {
                    **row,
                    "venue": venue,
                    "market": market,
                    "source": SOURCE,
                    "first_received_at": received_at,
                }
                for row in rows
            ]
            inserted = None
            if session is not None:
                inserted = await insert_investor_intraday(session, stored)
            times = sorted({row["provider_at"] for row in stored})
            series[key] = {
                "rows": len(stored),
                "inserted": inserted,
                "first_provider_at": times[0] if times else None,
                "last_provider_at": times[-1] if times else None,
                "received_at": received_at,
            }
    if session is not None:
        await session.commit()
    return {
        "status": "ok" if not errors else "partial",
        "today": today.isoformat(),
        "series": series,
        "errors": errors,
    }
