"""Synthetic 2026-11-30 fixture for 000660 (hk 7589).

Not a capture of stored data: it reproduces the three facts the brief states
for SK hynix (16:31 NXT bar open 1,238,000; 1,245,000 reached at 19:39; close
1,249,000 at 19:58) around an otherwise invented history, so the replay's
behaviour on those facts is pinned. The real values come from the read-only
CLI run against the production reader.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

from app.services.kr_session_replay.model import (
    KRX,
    NTX,
    DailyBar,
    MinuteBar,
    OfficialClose,
)
from app.services.kr_session_replay.segments import KST, at_kst
from app.services.level_plans.rules import Plan

DAY = date(2026, 11, 30)
DECISION = at_kst(DAY, time(16, 30))
END = at_kst(DAY, time(20, 0))
D = Decimal


def daily_history(day: date = DAY, sessions: int = 40) -> list[DailyBar]:
    """Weekday bars before ``day`` oscillating around 1.20M with swings."""
    dates: list[date] = []
    cursor = day - timedelta(days=1)
    while len(dates) < sessions:
        if cursor.weekday() < 5:
            dates.append(cursor)
        cursor -= timedelta(days=1)
    dates.sort()
    out: list[DailyBar] = []
    pattern = [0, 8, 15, 6, -4, -12, -5, 4, 12, 20]
    for index, session in enumerate(dates):
        mid = D(1_200_000) + D(pattern[index % len(pattern)] * 1_000) + D(index * 500)
        written = datetime.combine(session + timedelta(days=1), time(7, 10), tzinfo=KST)
        out.append(
            DailyBar(
                time=datetime.combine(session, time(0), tzinfo=UTC),
                open=mid - D(4_000),
                high=mid + D(12_000),
                low=mid - D(13_000),
                close=mid,
                volume=D(1_000_000),
                ingested_at=written,
                first_received_at=written,
            )
        )
    return out


def bar(
    clock: time,
    venue: str,
    o: int,
    h: int,
    lo: int,
    c: int,
    *,
    volume: int = 100,
    segment: str = "UNKNOWN",
    retrieved: datetime | None = None,
    revised: tuple[int, int, int, int, int, datetime] | None = None,
    day: date = DAY,
) -> MinuteBar:
    start = at_kst(day, clock)
    extra = {}
    if revised is not None:
        ro, rh, rl, rc, rv, at = revised
        extra = {
            "revised_open": D(ro),
            "revised_high": D(rh),
            "revised_low": D(rl),
            "revised_close": D(rc),
            "revised_volume": D(rv),
            "revised_at": at,
        }
    return MinuteBar(
        start=start,
        venue=venue,
        segment=segment,
        open=D(o),
        high=D(h),
        low=D(lo),
        close=D(c),
        volume=D(volume),
        retrieved_at=retrieved or start + timedelta(minutes=1, seconds=20),
        source="KIS",
        batch_id="session-minutes-test",
        **extra,
    )


def minutes_000660(*, revised_at: datetime | None = None) -> list[MinuteBar]:
    revision_time = revised_at or at_kst(DAY, time(15, 36))
    rows = [
        bar(
            time(9, 0),
            KRX,
            1_221_000,
            1_226_000,
            1_219_000,
            1_224_000,
            segment="KRX_REGULAR",
        ),
        bar(
            time(11, 0),
            KRX,
            1_224_000,
            1_233_000,
            1_222_000,
            1_230_000,
            segment="KRX_REGULAR",
        ),
        bar(
            time(15, 19),
            KRX,
            1_236_000,
            1_238_000,
            1_235_000,
            1_237_000,
            segment="KRX_REGULAR",
        ),
        # 15:30 auction: the stored row is partial, the hk 6757 revision is the close.
        bar(
            time(15, 30),
            KRX,
            1_236_000,
            1_236_000,
            1_236_000,
            1_236_000,
            volume=10,
            revised=(1_240_000, 1_240_000, 1_240_000, 1_240_000, 90_000, revision_time),
        ),
        # KRX closing-price trade at the close.
        bar(time(15, 40), KRX, 1_240_000, 1_240_000, 1_240_000, 1_240_000),
        # NTX 15:40-16:00: one bar entirely at the close (ambiguous), one off it.
        bar(time(15, 40), NTX, 1_240_000, 1_240_000, 1_240_000, 1_240_000),
        bar(time(15, 41), NTX, 1_240_000, 1_241_000, 1_239_000, 1_239_000),
        # NXT after-market (NXT_POST).
        bar(
            time(16, 31),
            NTX,
            1_238_000,
            1_239_000,
            1_236_000,
            1_237_000,
            segment="NXT_POST",
        ),
        bar(
            time(17, 10),
            NTX,
            1_237_000,
            1_240_000,
            1_230_000,
            1_232_000,
            segment="NXT_POST",
        ),
        bar(
            time(19, 39),
            NTX,
            1_242_000,
            1_245_000,
            1_241_000,
            1_244_000,
            segment="NXT_POST",
        ),
        bar(
            time(19, 58),
            NTX,
            1_246_000,
            1_249_000,
            1_245_000,
            1_249_000,
            segment="NXT_POST",
        ),
    ]
    return rows


OFFICIAL_000660 = OfficialClose(
    close=D(1_240_000),
    first_received_at=datetime.combine(
        DAY + timedelta(days=1), time(8, 30), tzinfo=KST
    ),
)


def plan(
    *,
    limit: int = 1_230_000,
    qty: int = 2,
    target: int = 1_250_000,
    stop: int = 1_220_000,
) -> Plan:
    return Plan(
        market="kr_nxt",
        symbol="000660",
        state="active",
        reason_code=None,
        rationale_codes=("test",),
        quote_currency="KRW",
        buy_limit_price=D(limit),
        buy_max_price=D(limit + 10_000),
        quantity=D(qty),
        notional=D(limit * qty),
        sell_target_price=D(target),
        stop_price=D(stop),
        invalidation_price=D(stop - 5_000),
        valid_until=END,
        budget=D(1_500_000),
        budget_source="default",
        data_cutoff=DECISION,
        last_bar_at=DECISION,
        mock_only=True,
        atr=D(10_000),
        support_price=D(1_225_000),
        resistance_price=D(1_250_000),
    )
