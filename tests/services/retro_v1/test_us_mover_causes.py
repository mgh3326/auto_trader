"""``us_mover_causes``: the pure cause join, the cutoff rules and a fake-session reader (hk 7189)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID

import pytest

from app.services.retro_v1 import RetroReadError, read_us_mover_causes
from app.services.retro_v1.retro_symbol_events import event_ref
from app.services.retro_v1.session_windows import UNKNOWN_WINDOW, Window, us_window
from app.services.retro_v1.us_mover_causes import (
    CAUSE_LOOKBACK,
    CauseFact,
    cause_facts,
    judge_row,
    parse_as_of,
    split_surface,
)
from tests.services.retro_v1.support import FakeSession, operational_error, validate

pytestmark = pytest.mark.unit

DAY = date(2026, 11, 20)  # a Friday: XNYS session, EST (UTC-5)
AS_OF = datetime(2026, 11, 20, 15, 0, tzinfo=UTC)
CAPTURED = datetime(2026, 11, 20, 14, 31, tzinfo=UTC)
REGULAR = us_window("US_REGULAR", DAY)  # 09:30-16:00 ET = 14:30Z-21:00Z


def at(hour: int, minute: int = 0, day: int = 20) -> datetime:
    return datetime(2026, 11, day, hour, minute, tzinfo=UTC)


def cause(
    *,
    provider: datetime | None = None,
    received: datetime | None = None,
    provider_date: date | None = None,
    precision: str | None = None,
) -> CauseFact:
    if precision is None and provider is not None:
        precision = "second"
    if provider_date is not None and precision is None:
        precision = "date"
    return CauseFact(
        source="benzinga",
        category="wiim",
        event_ref=event_ref(UUID(int=7)),
        received_at=received,
        provider_at=provider,
        provider_date=provider_date,
        precision=precision,
    )


def judge(causes, *, captured=CAPTURED, as_of=AS_OF, read_failed=False, window=REGULAR):
    return judge_row(
        captured_at=captured,
        window=window,
        as_of=as_of,
        causes=causes,
        read_failed=read_failed,
    )


# --------------------------------------------------------------------------
# state and window (pure)
# --------------------------------------------------------------------------
def test_a_cause_received_before_the_capture_attributes_the_mover() -> None:
    fact = cause(provider=at(14, 20), received=at(14, 25))
    result = judge([fact])
    assert result.state == "attributed"
    assert result.causes == (fact,)
    assert result.before_capture == (True,)
    assert result.late_causes == 0


def test_only_causes_received_after_the_capture_are_received_after_capture() -> None:
    fact = cause(provider=at(14, 40), received=at(14, 45))
    result = judge([fact])
    assert result.state == "received_after_capture"
    assert result.before_capture == (False,)


def test_no_cause_in_the_window_is_none_received() -> None:
    result = judge([])
    assert result.state == "none_received"
    assert result.causes == ()


def test_a_failed_read_is_unknown_not_none() -> None:
    assert judge([], read_failed=True).state == "unknown"


def test_a_cause_without_a_provider_time_makes_the_row_unknown() -> None:
    unplaced = cause(received=at(14, 25))
    assert judge([unplaced]).state == "unknown"


def test_a_cause_without_a_receipt_time_makes_the_row_unknown() -> None:
    unreceived = cause(provider=at(14, 20), received=None)
    assert judge([unreceived]).state == "unknown"


def test_an_attributed_cause_overrides_an_unplaced_one() -> None:
    attributed = cause(provider=at(14, 20), received=at(14, 25))
    unplaced = cause(received=at(14, 25))
    assert judge([attributed, unplaced]).state == "attributed"
    assert judge([attributed], read_failed=True).state == "attributed"


def test_a_cause_published_before_the_lookback_is_out_of_the_window() -> None:
    lo = REGULAR.start - CAUSE_LOOKBACK
    too_early = cause(provider=lo - timedelta(minutes=1), received=at(14, 25))
    result = judge([too_early])
    assert result.state == "none_received"


def test_the_lookback_edge_is_inclusive_and_the_session_end_exclusive() -> None:
    lo = REGULAR.start - CAUSE_LOOKBACK
    at_edge = cause(provider=lo, received=at(14, 25))
    assert judge([at_edge]).state == "attributed"
    at_end = cause(provider=REGULAR.end, received=at(14, 25))
    assert judge([at_end]).state == "none_received"


def test_a_date_only_publish_time_is_placed_by_its_et_date() -> None:
    dated = cause(provider_date=DAY, received=at(14, 25))
    assert judge([dated]).state == "attributed"
    other_day = cause(provider_date=DAY + timedelta(days=3), received=at(14, 25))
    assert judge([other_day]).state == "none_received"


def test_a_late_cause_is_excluded_and_counted_per_row() -> None:
    late = cause(provider=at(14, 50), received=at(15, 10))
    result = judge([late])
    assert result.causes == ()
    assert result.late_causes == 1
    assert result.state == "none_received"


def test_a_cause_published_after_the_cutoff_is_not_late() -> None:
    future = cause(provider=at(15, 30), received=at(15, 40))
    result = judge([future])
    assert result.late_causes == 0
    assert result.causes == ()


def test_a_cause_received_after_the_cutoff_is_not_shown() -> None:
    result = judge([cause(provider=at(14, 20), received=at(15, 5))])
    assert result.causes == ()
    assert result.late_causes == 1


def test_a_session_without_known_hours_is_unknown_and_shows_nothing() -> None:
    result = judge(
        [cause(provider=at(14, 20), received=at(14, 25))], window=UNKNOWN_WINDOW
    )
    assert result.state == "unknown"
    assert result.causes == ()
    assert judge([], window=Window(None, None)).state == "unknown"


def test_a_lone_attributed_cause_keeps_its_received_before_capture_flag() -> None:
    after = cause(provider=at(14, 40), received=at(14, 45))
    before = cause(provider=at(14, 20), received=at(14, 25))
    result = judge([after, before])
    assert result.state == "attributed"
    assert result.before_capture == (True, False)


# --------------------------------------------------------------------------
# revision cutoff (pure)
# --------------------------------------------------------------------------
def row(**kw):
    values = {
        "event_uuid": UUID(int=1),
        "source": "benzinga",
        "category": "wiim",
        "market": "us",
        "source_event_id": "w-1",
        "first_received_at": at(14, 25),
        "updated_at": at(14, 25),
        "published_at": None,
        "published_date": None,
        "published_precision": None,
        "provider_created_at": at(14, 20),
    }
    values.update(kw)
    return SimpleNamespace(**values)


def revision(seq: int, observed: datetime, provider: datetime | None):
    return SimpleNamespace(
        revision_seq=seq, observed_at=observed, provider_created_at=provider
    )


def test_a_row_written_before_the_cutoff_is_its_own_version() -> None:
    fact = cause_facts(row(), [], AS_OF)
    assert fact.provider_at == at(14, 20)
    assert fact.precision == "second"
    assert fact.received_at == at(14, 25)


def test_a_row_written_after_the_cutoff_takes_the_as_of_revision() -> None:
    later = row(updated_at=at(15, 30), provider_created_at=at(15, 20))
    revisions = [
        revision(1, at(14, 25), at(14, 20)),
        revision(2, at(15, 30), at(15, 20)),
    ]
    fact = cause_facts(later, revisions, AS_OF)
    assert fact.provider_at == at(14, 20)  # not the later revision's value
    assert fact.precision == "second"


def test_a_row_written_after_the_cutoff_without_an_as_of_revision_is_unproven() -> None:
    later = row(updated_at=at(15, 30))
    fact = cause_facts(later, [revision(2, at(15, 30), at(15, 20))], AS_OF)
    assert fact.provider_at is None
    assert fact.provider_date is None
    assert fact.precision is None
    assert judge([fact]).state == "unknown"


def test_a_stored_minute_or_date_precision_is_kept_as_stored() -> None:
    dated = row(
        published_precision="date",
        published_date=DAY,
        published_at=None,
        provider_created_at=None,
    )
    fact = cause_facts(dated, [], AS_OF)
    assert fact.provider_date == DAY
    assert fact.precision == "date"


def test_the_cutoff_string_must_be_rfc3339_utc() -> None:
    assert parse_as_of("2026-11-20T15:00:00Z") == AS_OF
    assert parse_as_of(None) is None
    for bad in ("2026-11-20", "2026-11-20T15:00:00", "2026-11-20T15:00:00+09:00"):
        with pytest.raises(RetroReadError):
            parse_as_of(bad)


def test_a_surface_names_its_session_and_side() -> None:
    assert split_surface("us:alpaca_screener:us_regular:up") == ("us_regular", "up")
    assert split_surface("stock:KRX:ALL:up") is None
    assert split_surface("us:alpaca_screener:regular:up") is None


# --------------------------------------------------------------------------
# fake-session reader
# --------------------------------------------------------------------------
def mover_row(**kw):
    values = {
        "symbol": "ABC",
        "surface": "us:alpaca_screener:us_regular:up",
        "order_type": "up",
        "rank": 3,
        "change_rate": Decimal("12.5000"),
        "trade_value": Decimal("2500000.00"),
        "asset_type": "common_stock",
        "source": "alpaca_screener",
        "first_received_at": CAPTURED,
        "field_reasons": None,
    }
    values.update(kw)
    return values


def event_row(id_: int, **kw):
    values = {
        "id": id_,
        "event_uuid": UUID(int=1000 + id_),
        "source": "benzinga",
        "category": "wiim",
        "market": "us",
        "source_event_id": f"w-{id_}",
        "symbol": "ABC",
        "symbols": None,
        "event_date": DAY,
        "first_received_at": at(14, 25),
        "updated_at": at(14, 25),
        "published_at": None,
        "published_date": None,
        "published_precision": None,
        "provider_created_at": at(14, 20),
    }
    values.update(kw)
    return SimpleNamespace(**values)


def reader_session(movers, events=(), revisions=()):
    return FakeSession(
        {
            "invest_momentum_event_snapshots": list(movers),
            "FROM market_events": list(events),
            "FROM market_event_revisions": list(revisions),
        }
    )


async def read(session, **kw):
    return await read_us_mover_causes(
        session, date=DAY.isoformat(), as_of="2026-11-20T15:00:00Z", **kw
    )


@pytest.mark.asyncio
async def test_reader_attributes_a_mover_to_its_wiim_cause() -> None:
    session = reader_session([mover_row()], [event_row(1)])
    response = await read(session)
    validate(response, "UsMoverCausesResponse")
    assert response["total"] == 1
    (item,) = response["data"]
    assert item["cause_state"] == "attributed"
    assert item["late_causes"] == 0
    assert item["causes"][0]["received_before_capture"] is True
    assert item["causes"][0]["published_precision"] == "second"
    assert item["best_rank"] == 3
    assert item["change_rate"] == "12.5000"
    assert item["dollar_volume"] == "2500000.00"
    assert response["data_as_of"] == "2026-11-20T14:31:00Z"
    assert "headline" not in str(response) and "title" not in str(response)


@pytest.mark.asyncio
async def test_reader_excludes_a_late_cause_and_counts_it() -> None:
    late = event_row(
        2,
        first_received_at=at(15, 10),
        published_at=at(14, 50),
        published_precision="second",
        provider_created_at=None,
    )
    response = await read(reader_session([mover_row()], [late]))
    validate(response, "UsMoverCausesResponse")
    (item,) = response["data"]
    assert item["cause_state"] == "none_received"
    assert item["late_causes"] == 1
    assert item["causes"] == []


@pytest.mark.asyncio
async def test_reader_marks_a_failed_cause_read_unknown() -> None:
    session = FakeSession(
        {
            "invest_momentum_event_snapshots": [mover_row()],
            "FROM market_events": operational_error(),
        }
    )
    response = await read(session)
    validate(response, "UsMoverCausesResponse")
    assert response["data"][0]["cause_state"] == "unknown"
    assert {"field": "source.causes", "reason": "upstream_error"} in response[
        "unknowns"
    ]
    assert response["total"] == 1


@pytest.mark.asyncio
async def test_reader_nulls_the_total_when_the_mover_read_fails() -> None:
    session = FakeSession({"invest_momentum_event_snapshots": operational_error()})
    response = await read(session)
    validate(response, "UsMoverCausesResponse")
    assert response["total"] is None
    assert response["data"] == []
    assert {"field": "total", "reason": "count_unavailable"} in response["unknowns"]


@pytest.mark.asyncio
async def test_reader_marks_the_total_unknown_at_the_row_cap() -> None:
    from app.services.retro_v1.envelope import MAX_SOURCE_ROWS

    many = [mover_row(symbol=f"S{i:04d}") for i in range(MAX_SOURCE_ROWS)]
    response = await read(reader_session(many))
    assert response["total"] is None
    assert {"field": "total", "reason": "count_unavailable"} in response["unknowns"]


@pytest.mark.asyncio
async def test_reader_filters_by_session_side_and_symbol() -> None:
    movers = [
        mover_row(),
        mover_row(
            symbol="XYZ", surface="us:alpaca_screener:us_post:down", order_type="down"
        ),
    ]
    session = reader_session(movers)
    only_post = await read(session, session_name="us_post")
    assert [r["symbol"] for r in only_post["data"]] == ["XYZ"]
    only_up = await read(reader_session(movers), side="up")
    assert [r["symbol"] for r in only_up["data"]] == ["ABC"]
    only_abc = await read(reader_session(movers), symbol="ABC")
    assert [r["symbol"] for r in only_abc["data"]] == ["ABC"]


@pytest.mark.asyncio
async def test_reader_takes_the_first_capture_and_its_best_rank() -> None:
    movers = [
        mover_row(
            source="alpaca_screener",
            rank=7,
            first_received_at=CAPTURED + timedelta(minutes=5),
            change_rate=Decimal("9.0"),
        ),
        mover_row(
            source="toss_rankings",
            rank=2,
            first_received_at=CAPTURED,
            change_rate=Decimal("12.5"),
        ),
    ]
    (item,) = (await read(reader_session(movers)))["data"]
    assert item["sources"] == ["alpaca_screener", "toss_rankings"]
    assert item["best_rank"] == 2
    assert item["change_rate"] == "12.5"
    assert item["first_captured_at"] == "2026-11-20T14:31:00Z"


@pytest.mark.asyncio
async def test_reader_lists_option_activity_of_the_session_date_only() -> None:
    options = [
        event_row(
            3,
            category="option_activity",
            source_event_id="o-3",
            event_date=DAY,
            published_precision="second",
            published_at=at(14, 5),
            first_received_at=at(14, 6),
        ),
        event_row(
            4,
            category="option_activity",
            source_event_id="o-4",
            event_date=DAY - timedelta(days=1),
            first_received_at=at(14, 6),
        ),
    ]
    (item,) = (await read(reader_session([mover_row()], options)))["data"]
    assert [o["event_date"] for o in item["options"]] == ["2026-11-20"]
    assert item["options"][0]["published_at"] == "2026-11-20T14:05:00Z"


@pytest.mark.asyncio
async def test_reader_rejects_bad_parameters_before_any_read() -> None:
    session = reader_session([])
    for kw in (
        {"session_name": "us_open"},
        {"side": "flat"},
        {"symbol": "A B"},
        {"bogus": "x"},
    ):
        with pytest.raises(RetroReadError):
            await read(session, **kw)
    assert session.statements == []  # refused before the snapshot opens


def test_the_session_order_and_sides_are_closed_for_the_contract() -> None:
    from app.services.retro_v1.us_mover_causes import CAUSE_STATES, SESSIONS, SIDES

    assert set(SESSIONS) == {"us_pre", "us_regular", "us_post"}
    assert SIDES == ("up", "down", "active")
    assert CAUSE_STATES == {
        "attributed",
        "received_after_capture",
        "none_received",
        "unknown",
    }
