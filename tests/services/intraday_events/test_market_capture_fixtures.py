"""Reported observations from hk:evidence/2026-12-01/toss-alert-captures-vs-at.

This file does not infer unavailable session_segment opens or closes from reported highs.
The synthetic detector thresholds are exercised in test_intraday_event_recorder.py.
"""

from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from app.services.intraday_events.detect import Bar, Policy, price_events
from app.services.intraday_events.inputs import disclosure_events
from app.services.intraday_events.model import KST
from app.services.intraday_events.recorder import _line

DAY = date(2026, 12, 1)
POLICY = Policy.load(Path("config/intraday_events_v1.toml"))
SCOPE = "replay:2026-12-01:reported-observations"


def clock(hour, minute, second=0):
    return datetime(2026, 12, 1, hour, minute, second, tzinfo=KST)


@pytest.mark.parametrize(
    (
        "symbol",
        "previous_close",
        "bar_start",
        "received",
        "venue",
        "session_segment",
        "close",
        "admitted",
        "expected",
    ),
    [
        (
            "034020",
            46800,
            clock(8, 12),
            clock(9, 10, 37),
            "NTX",
            "NXT_PRE",
            50100,
            clock(9, 10),
            "backfill_or_receipt_unproven_or_late",
        ),
        (
            "006400",
            470500,
            clock(9, 5),
            clock(9, 10, 32),
            "KRX",
            "KRX_REGULAR",
            494500,
            clock(9, 10),
            "backfill_or_receipt_unproven_or_late",
        ),
        (
            "105560",
            145400,
            clock(9, 15),
            clock(9, 17, 16),
            "KRX",
            "KRX_REGULAR",
            151800,
            clock(7, 21),
            "basis_unproven",
        ),
        ("454910", 56300, None, None, None, None, None, None, None),
        ("439260", 38700, None, None, None, None, None, None, None),
    ],
)
def test_reported_market_capture(
    symbol,
    previous_close,
    bar_start,
    received,
    venue,
    session_segment,
    close,
    admitted,
    expected,
):
    bars = []
    if bar_start:
        # A positive volume stands for the known existence of a closing trade.
        # Its actual size is immaterial to these production rules.
        bars.append(
            Bar(
                symbol,
                venue,
                session_segment,
                bar_start,
                received,
                "reported-research",
                f"{symbol}/{bar_start.isoformat()}",
                Decimal(0),
                Decimal(close),
                Decimal(1),
                None,
            )
        )
    events, revisions = price_events(
        bars,
        {},
        clock(9, 40),
        POLICY,
        scope=SCOPE,
        comparison_closes={symbol: Decimal(previous_close)},
        eligibility={symbol: [(admitted, None)]} if admitted else {},
    )
    assert not revisions
    if expected is None:
        assert not events
    else:
        (event,) = events
        assert event.reason == expected
        assert event.first_received_at == received
        assert event.payload["previous_krx_close"] == Decimal(previous_close)
        assert not event.payload["previous_close_basis_verified"]
        assert event.payload["session_open"] is None


def test_reported_dh_shipbuilding_disclosure_is_distinct_from_at_receipt():
    # DART dsac001 clock reported in hk evidence. AT's partition was pending,
    # so replaying the external observation cannot fill AT's receipt clock.
    dart_received = clock(8, 42)
    filing = {
        "id": 1,
        "source": "dart",
        "source_event_id": "20261201800134",
        "symbol": "439260",
        "title": "단일판매ㆍ공급계약체결",
        "category": "disclosure",
        "event_date": DAY,
        "published_at": None,
        "published_precision": "date",
        "first_received_at": None,
        "backfilled": False,
        "revenue": Decimal("1228100000000"),
        "revenue_id": 1,
        "raw_payload_json": {
            "dart_rcept_no": "20261201800134",
            "rcept_dt": dart_received.isoformat(timespec="minutes"),
            "contract_amount_krw": "250800000000",
        },
    }
    (event,) = disclosure_events([filing], SCOPE, clock(9, 47))
    assert event.event_time == dart_received
    assert event.precision == "minute"
    assert event.first_received_at is None
    assert event.payload["category"] == "order_win"
    assert event.payload["filing_kind"] == "new"
    assert round(event.payload["contract_pct_annual_revenue"], 2) == Decimal("20.42")
    assert "08:42:00+09:00 | unknown" in _line(event)
