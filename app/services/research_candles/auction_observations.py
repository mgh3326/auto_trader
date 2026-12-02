"""Read stored KIS expected-execution observations by KRX session date."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.collection_usage import record_collection_reader_hits
from app.services.market_events.session_calendar import regular_session_bounds

AuctionPhase = Literal["open_auction", "close_auction", "other"]


@dataclass(frozen=True)
class AuctionObservation:
    symbol: str
    session_date: date
    phase: AuctionPhase
    venue: Literal["KRX", "NXT"]
    source: str
    tr_id: str
    frame_sha256: str
    provider_time_raw: str | None
    provider_time_utc: datetime | None
    first_received_at: datetime
    expected_price: Decimal | None
    expected_qty: Decimal | None
    expected_change_pct: Decimal | None
    best_bid_price: Decimal | None
    best_bid_qty: Decimal | None
    best_ask_price: Decimal | None
    best_ask_qty: Decimal | None
    batch_id: str
    field_reasons: dict[str, str]


@dataclass(frozen=True)
class AuctionObservationSeries:
    observations: tuple[AuctionObservation, ...]
    last_before_end: AuctionObservation | None


async def read_auction_observations(
    session: AsyncSession, symbol: str, session_date: date, phase: AuctionPhase
) -> AuctionObservationSeries:
    """Return receipt-ordered observations and the last KRX-attributed one in the window."""
    await record_collection_reader_hits("kr_auction_observations")
    result = await session.execute(
        text("""
            SELECT symbol, session_date, phase, venue, source, tr_id, frame_sha256,
                   provider_time_raw, provider_time_utc, first_received_at,
                   expected_price, expected_qty, expected_change_pct, best_bid_price,
                   best_bid_qty, best_ask_price, best_ask_qty, batch_id, field_reasons
            FROM research.kr_auction_observations
            WHERE symbol = :symbol AND session_date = :session_date AND phase = :phase
            ORDER BY first_received_at, provider_time_utc NULLS FIRST,
                     venue, tr_id, frame_sha256
        """),
        {"symbol": symbol, "session_date": session_date, "phase": phase},
    )
    observations = tuple(AuctionObservation(**row) for row in result.mappings())
    if phase == "other" or not observations:
        return AuctionObservationSeries(observations, None)
    bounds = regular_session_bounds("kr", session_date)
    if bounds is None:
        return AuctionObservationSeries(observations, None)

    if phase == "open_auction":
        end = bounds[0]
        start = end - timedelta(minutes=30)
    else:
        end = bounds[1]
        start = end - timedelta(minutes=10)
    last_before_end = next(
        (
            row
            for row in reversed(observations)
            if row.venue == "KRX"
            # Only the KRX feed proves KRX attribution; the integrated feed's
            # exchange is unverified, so `venue` alone cannot qualify a row.
            and row.tr_id == "H0STANC0"
            and start <= row.first_received_at < end
            and (row.provider_time_utc is None or start <= row.provider_time_utc < end)
        ),
        None,
    )
    return AuctionObservationSeries(observations, last_before_end)
