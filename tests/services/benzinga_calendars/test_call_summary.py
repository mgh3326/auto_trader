"""Pure tests for the Benzinga transcript-summary collector (hk 7920)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "benzinga_calendars"

OBSERVED = datetime(2026, 12, 1, 14, 0, tzinfo=UTC)


def load_rows():
    return json.loads((FIXTURES / "call_summary_doc_example.json").read_text())["data"]


def test_fixture_rows_normalize_to_call_summary_events():
    from app.services.benzinga_calendars.normalizers import normalize_row

    rows = load_rows()
    assert len(rows) == 2
    normalized = [
        normalize_row(
            "call_summary", row, first_received_at=OBSERVED, fetched_at=OBSERVED
        )
        for row in rows
    ]
    for item in normalized:
        assert item is not None
        event = item.event
        assert event["source"] == "benzinga"
        assert event["category"] == "call_summary"
        assert event["market"] == "us"
        assert event["symbol"] == "ATZ"
        assert event["event_date"] == date(2026, 1, 9)
        assert event["status"] == "released"
        assert event["source_event_id"].startswith("benzinga:call_summary:")
        assert event["provider_created_at"] == datetime(
            2026, 1, 9, 13, 0, 29, 963428, tzinfo=UTC
        ) or event["provider_created_at"] == datetime(
            2026, 1, 9, 13, 0, 25, 721386, tzinfo=UTC
        )
        assert event["provider_created_raw"].endswith("Z")
        assert event["first_received_at"] == OBSERVED
        assert event["raw_payload_json"]
    assert normalized[0].event["source_event_id"] == (
        "benzinga:call_summary:4b0d7883-10fd-4212-9d59-d781bf5434d8"
    )
    for item in normalized:
        assert item.values == [
            {"metric_name": "sentiment", "actual": Decimal("0.85"), "unit": "score"}
        ]


def test_event_date_uses_the_et_calendar_day():
    """A summary stamped after 20:00 ET stays on that ET day (WIIM rule)."""
    from app.services.benzinga_calendars.normalizers import normalize_row

    row = {
        "summary_id": "s-et",
        "call_id": "c-et",
        "summary": "Late call.",
        "symbol": "NVDA",
        "sentiment": 0.1,
        "created_at": "2026-01-10T02:00:00Z",  # 21:00 ET on 2026-01-09
        "updated_at": "2026-01-10T02:00:00Z",
    }
    item = normalize_row(
        "call_summary", row, first_received_at=OBSERVED, fetched_at=OBSERVED
    )
    assert item is not None
    assert item.event["event_date"] == date(2026, 1, 9)


def test_missing_sentiment_keeps_the_summary_without_values():
    from app.services.benzinga_calendars.normalizers import normalize_row

    row = {
        "summary_id": "s-nosent",
        "summary": "No scored summary.",
        "symbol": "WMT",
        "created_at": "2026-11-20T15:00:00Z",
        "updated_at": "2026-11-20T15:00:00Z",
    }
    item = normalize_row(
        "call_summary", row, first_received_at=OBSERVED, fetched_at=OBSERVED
    )
    assert item is not None
    assert item.values == []


def test_non_numeric_sentiment_fails_the_row():
    from app.services.benzinga_calendars.normalizers import normalize_row

    row = {
        "summary_id": "s-bad",
        "summary": "Bad score.",
        "symbol": "WMT",
        "sentiment": "bullish",
        "created_at": "2026-11-20T15:00:00Z",
        "updated_at": "2026-11-20T15:00:00Z",
    }
    with pytest.raises(ValueError):
        normalize_row(
            "call_summary", row, first_received_at=OBSERVED, fetched_at=OBSERVED
        )


def test_missing_created_at_fails_the_row():
    from app.services.benzinga_calendars.normalizers import normalize_row

    row = {"summary_id": "s-nodate", "summary": "Dateless.", "symbol": "WMT"}
    with pytest.raises(ValueError):
        normalize_row(
            "call_summary", row, first_received_at=OBSERVED, fetched_at=OBSERVED
        )


def test_identity_falls_back_to_call_then_symbol_date():
    from app.services.benzinga_calendars.normalizers import normalize_row

    by_call = normalize_row(
        "call_summary",
        {
            "call_id": "c-only",
            "summary": "Call id only.",
            "symbol": "HD",
            "created_at": "2026-11-20T15:00:00Z",
        },
        first_received_at=OBSERVED,
        fetched_at=OBSERVED,
    )
    assert by_call is not None
    assert by_call.event["source_event_id"] == "benzinga:call_summary:c-only"

    by_symbol = normalize_row(
        "call_summary",
        {
            "summary": "No ids at all.",
            "symbol": "HD",
            "created_at": "2026-11-20T15:00:00Z",
        },
        first_received_at=OBSERVED,
        fetched_at=OBSERVED,
    )
    assert by_symbol is not None
    assert by_symbol.event["source_event_id"] == "benzinga:call_summary:HD:2026-11-20"


def test_delivery_paging_params_shift_page_and_filter_symbol():
    from app.services.benzinga_calendars.client import build_params
    from app.services.benzinga_calendars.spec import endpoint_for

    endpoint = endpoint_for("call_summary")
    bare = build_params(
        endpoint,
        page=0,
        from_date=date(2026, 11, 20),
        to_date=date(2026, 11, 25),
        symbols=None,
    )
    # The delivery API counts pages from 1; our pager counts from 0.
    assert bare["page"] == 1
    assert bare["page_size"] == endpoint.page_size
    # November is EST (UTC-5): the window covers whole ET days in UTC.
    assert bare["from"] == "2026-11-20T05:00:00Z"
    assert bare["to"] == "2026-11-26T04:59:59Z"
    assert bare["sort_by"] == "created_at"
    assert "symbol" not in bare

    filtered = build_params(
        endpoint,
        page=2,
        from_date=date(2026, 11, 20),
        to_date=date(2026, 11, 25),
        symbols="NVDA",
    )
    assert filtered["page"] == 3
    assert filtered["symbol"] == "NVDA"


def test_delivery_window_follows_dst():
    """July is EDT (UTC-4): the same ET day maps to a different UTC window."""
    from app.services.benzinga_calendars.client import build_params
    from app.services.benzinga_calendars.spec import endpoint_for

    endpoint = endpoint_for("call_summary")
    params = build_params(
        endpoint,
        page=0,
        from_date=date(2026, 7, 10),
        to_date=date(2026, 7, 10),
        symbols=None,
    )
    assert params["from"] == "2026-07-10T04:00:00Z"
    assert params["to"] == "2026-07-11T03:59:59Z"


def test_delivery_rejects_a_multi_ticker_filter():
    """`symbol=NVDA,AAPL` matches no ticker: refuse it instead of reading zero rows."""
    from app.services.benzinga_calendars.client import build_params
    from app.services.benzinga_calendars.spec import endpoint_for
    from app.services.benzinga_http import BenzingaContractError

    endpoint = endpoint_for("call_summary")
    with pytest.raises(BenzingaContractError):
        build_params(
            endpoint,
            page=0,
            from_date=date(2026, 11, 20),
            to_date=date(2026, 11, 25),
            symbols="NVDA,AAPL",
        )


def test_extract_rows_reads_the_data_list_and_rejects_envelopes():
    from app.services.benzinga_calendars.client import extract_rows
    from app.services.benzinga_calendars.spec import endpoint_for
    from app.services.benzinga_http import BenzingaContractError

    endpoint = endpoint_for("call_summary")
    payload = json.loads(
        (FIXTURES / "call_summary_doc_example.json").read_text(encoding="utf-8")
    )
    rows = extract_rows(endpoint, payload)
    assert len(rows) == 2
    assert rows[0]["summary_id"] == "4b0d7883-10fd-4212-9d59-d781bf5434d8"

    with pytest.raises(BenzingaContractError):
        extract_rows(endpoint, {"ok": False, "errors": [{"code": "x"}]})


def test_registry_covers_call_summary():
    from app.services.benzinga_calendars.spec import (
        endpoint_for,
        validate_registry,
    )

    validate_registry()
    endpoint = endpoint_for("call_summary")
    assert endpoint.path == "/api/v1/transcripts/summaries"
    assert endpoint.row_key == "data"
    with pytest.raises(ValueError):
        endpoint_for("nope")
