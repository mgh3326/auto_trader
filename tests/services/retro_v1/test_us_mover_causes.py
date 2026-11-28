"""``us_mover_causes``: the pure cause join, the cutoff rules and a fake-session reader (hk 7189)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from app.services.retro_v1 import RetroReadError, read_us_mover_causes
from app.services.retro_v1.envelope import MAX_SOURCE_ROWS, params_digest
from app.services.retro_v1.retro_symbol_events import event_ref
from app.services.retro_v1.session_windows import UNKNOWN_WINDOW, Window, us_window
from app.services.retro_v1.us_mover_causes import (
    _MOVER_SQL,
    CAUSE_LOOKBACK,
    CauseFact,
    _encode_paged_cursor,
    cause_fact,
    judge_row,
    parse_as_of,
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
    as_of_known: bool = True,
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
        as_of_known=as_of_known,
    )


def judge(
    causes,
    *,
    captured=CAPTURED,
    as_of=AS_OF,
    read_failed=False,
    window=REGULAR,
    link_unproven=False,
):
    return judge_row(
        captured_at=captured,
        window=window,
        as_of=as_of,
        causes=causes,
        read_failed=read_failed,
        link_unproven=link_unproven,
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
    assert judge([too_early]).state == "none_received"


def test_the_lookback_edge_is_inclusive_and_the_session_end_exclusive() -> None:
    lo = REGULAR.start - CAUSE_LOOKBACK
    assert judge([cause(provider=lo, received=at(14, 25))]).state == "attributed"
    assert judge([cause(provider=REGULAR.end, received=at(14, 25))]).state == (
        "none_received"
    )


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


def test_a_late_cause_does_not_make_the_row_unknown() -> None:
    late = cause(provider=at(14, 50), received=at(15, 10))
    attributed = cause(provider=at(14, 20), received=at(14, 25))
    assert judge([late, attributed]).state == "attributed"
    assert judge([late]).state == "none_received"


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


def test_a_cause_written_after_the_cutoff_is_unproven_when_received_before_it() -> None:
    rewritten = cause(provider=at(14, 20), received=at(14, 25), as_of_known=False)
    assert judge([rewritten]).state == "unknown"
    attributed = cause(provider=at(14, 20), received=at(14, 25))
    assert judge([rewritten, attributed]).state == "attributed"


def test_a_cause_written_after_the_cutoff_and_received_after_it_only_counts_late() -> (
    None
):
    later = cause(provider=at(14, 50), received=at(15, 10), as_of_known=False)
    result = judge([later])
    assert result.state == "none_received"
    assert result.late_causes == 1


# --------------------------------------------------------------------------
# stored row to fact (pure)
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


def test_a_row_written_before_the_cutoff_is_its_own_version() -> None:
    fact = cause_fact(row(), AS_OF)
    assert fact.provider_at == at(14, 20)
    assert fact.precision == "second"
    assert fact.received_at == at(14, 25)
    assert fact.as_of_known is True


def test_a_row_written_after_the_cutoff_is_not_known_as_of_it() -> None:
    fact = cause_fact(row(updated_at=at(15, 30)), AS_OF)
    assert fact.as_of_known is False
    assert fact.provider_at == at(14, 20)  # the provider publish instant is kept


def test_a_stored_minute_or_date_precision_is_kept_as_stored() -> None:
    dated = row(
        published_precision="date",
        published_date=DAY,
        published_at=None,
        provider_created_at=None,
    )
    fact = cause_fact(dated, AS_OF)
    assert fact.provider_date == DAY
    assert fact.precision == "date"


def test_the_cutoff_string_must_be_rfc3339_utc_and_a_real_instant() -> None:
    assert parse_as_of("2026-11-20T15:00:00Z") == AS_OF
    assert parse_as_of(None) is None
    for bad in (
        "2026-11-20",
        "2026-11-20T15:00:00",
        "2026-11-20T15:00:00+09:00",
        "2026-02-30T00:00:00Z",
        "2026-11-20T25:00:00Z",
    ):
        with pytest.raises(RetroReadError) as err:
            parse_as_of(bad)
        assert err.value.code == "validation_error"


# --------------------------------------------------------------------------
# fake-session reader
# --------------------------------------------------------------------------
def mover_row(**kw):
    """One database aggregate row per (symbol, session, side)."""
    values = {
        "symbol": "ABC",
        "session": "us_regular",
        "side": "up",
        "first_captured_at": CAPTURED,
        "best_rank": 3,
        "sources": ["alpaca_screener"],
        "change_rate": Decimal("12.5000"),
        "trade_value": Decimal("2500000.00"),
        "asset_type": "common_stock",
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


def reader_session(movers, events=()):
    """Fake database: the rewritten-cause read applies its updated_at predicate."""
    events = list(events)

    def market_events(sql):
        # Mirrors the SQL predicates the reader's statements use.
        if "market_events.updated_at >" in sql:
            return [e for e in events if e.updated_at > AS_OF]
        if "market_events.event_date = " in sql:
            return [e for e in events if e.event_date == DAY]
        return [
            e
            for e in events
            if DAY - timedelta(days=2) <= e.event_date <= DAY + timedelta(days=1)
        ]

    return FakeSession(
        {
            "invest_momentum_event_snapshots": list(movers),
            "FROM market_events": market_events,
        }
    )


async def read(session, **kw):
    kw.setdefault("as_of", "2026-11-20T15:00:00Z")
    return await read_us_mover_causes(session, date=DAY.isoformat(), **kw)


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
    assert response["rule_parameters"]["as_of_cutoff"] == "2026-11-20T15:00:00Z"
    assert response["data_as_of"] == "2026-11-20T14:31:00Z"
    assert "headline" not in str(response) and "title" not in str(response)


@pytest.mark.asyncio
async def test_the_response_as_of_is_the_generation_time_not_the_cutoff() -> None:
    response = await read(reader_session([mover_row()]))
    assert response["as_of"] != "2026-11-20T15:00:00Z"
    assert response["rule_parameters"]["as_of_cutoff"] == "2026-11-20T15:00:00Z"


@pytest.mark.asyncio
async def test_a_cutoff_later_than_generation_is_refused_before_any_read() -> None:
    session = reader_session([])
    with pytest.raises(RetroReadError) as err:
        await read(session, as_of="2999-01-01T00:00:00Z")
    assert err.value.code == "validation_error"
    assert session.statements == []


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
async def test_reader_marks_a_failed_cause_read_unknown_and_the_total_null() -> None:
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
    assert response["total"] is None
    assert {"field": "total", "reason": "count_unavailable"} in response["unknowns"]


@pytest.mark.asyncio
async def test_reader_nulls_the_total_when_the_mover_read_fails() -> None:
    session = FakeSession({"invest_momentum_event_snapshots": operational_error()})
    response = await read(session)
    validate(response, "UsMoverCausesResponse")
    assert response["total"] is None
    assert response["data"] == []
    assert {"field": "total", "reason": "count_unavailable"} in response["unknowns"]


@pytest.mark.asyncio
async def test_the_mover_query_aggregates_per_symbol_session_side_in_the_database() -> (
    None
):
    session = reader_session([mover_row()])
    await read(session)
    mover = [s for s in session.statements if "invest_momentum_event_snapshots" in s]
    assert mover, session.statements
    assert "GROUP BY" in mover[0]
    assert "min(first_received_at)" in mover[0]
    assert "LIMIT" in mover[0]
    assert "split_part(surface, ':', 3)" in mover[0]


@pytest.mark.asyncio
async def test_reader_marks_the_total_unknown_at_the_group_cap() -> None:
    many = [mover_row(symbol=f"S{i:04d}") for i in range(MAX_SOURCE_ROWS)]
    response = await read(reader_session(many))
    assert response["total"] is None
    assert {"field": "total", "reason": "count_unavailable"} in response["unknowns"]


@pytest.mark.asyncio
async def test_reader_filters_by_session_side_and_symbol() -> None:
    movers = [
        mover_row(),
        mover_row(symbol="XYZ", session="us_post", side="down"),
    ]
    only_post = await read(reader_session(movers), session_name="us_post")
    assert [r["symbol"] for r in only_post["data"]] == ["XYZ"]
    only_up = await read(reader_session(movers), side="up")
    assert [r["symbol"] for r in only_up["data"]] == ["ABC"]
    only_abc = await read(reader_session(movers), symbol="abc")
    assert [r["symbol"] for r in only_abc["data"]] == ["ABC"]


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
async def test_a_row_rewritten_after_the_cutoff_makes_the_mover_unknown() -> None:
    rewritten = event_row(5, updated_at=at(15, 30))
    response = await read(reader_session([mover_row()], [rewritten]))
    validate(response, "UsMoverCausesResponse")
    assert response["data"][0]["cause_state"] == "unknown"
    assert response["data"][0]["causes"] == []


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


def test_the_mover_sql_excludes_excluded_rows_and_cuts_on_groups() -> None:
    assert "order_type <> 'excluded'" in _MOVER_SQL
    assert "benzinga_pro" not in _MOVER_SQL.split("WHERE")[1].split("GROUP BY")[0]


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


@pytest.mark.asyncio
async def test_options_are_read_by_their_own_statement_for_the_session_date() -> None:
    session = reader_session([mover_row()])
    await read(session)
    compiled = [s for s in session.statements if "FROM market_events" in s]
    assert len(compiled) == 3, session.statements  # causes, rewritten causes, options
    assert any("event_date = " in s for s in compiled)


@pytest.mark.asyncio
async def test_default_cutoff_pages_through_the_whole_listing() -> None:
    movers = [mover_row(symbol=name) for name in ("AAA", "BBB", "CCC")]
    first = await read(reader_session(movers), as_of=None, limit=1)
    assert first["next_cursor"] is not None
    pinned = first["rule_parameters"]["as_of_cutoff"]
    seen = [first["data"][0]["symbol"]]
    cursor = first["next_cursor"]
    while cursor is not None:
        page = await read_us_mover_causes(
            reader_session(movers), date=DAY.isoformat(), limit=1, cursor=cursor
        )
        assert page["rule_parameters"]["as_of_cutoff"] == pinned
        seen += [r["symbol"] for r in page["data"]]
        cursor = page["next_cursor"]
    assert seen == ["AAA", "BBB", "CCC"]


@pytest.mark.asyncio
async def test_a_cursor_with_another_cutoff_is_refused() -> None:
    movers = [mover_row(symbol=name) for name in ("AAA", "BBB")]
    first = await read(reader_session(movers), limit=1)
    with pytest.raises(RetroReadError) as err:
        await read(
            reader_session(movers),
            limit=1,
            cursor=first["next_cursor"],
            as_of="2026-11-20T15:30:00Z",
        )
    assert err.value.code == "validation_error"


@pytest.mark.asyncio
async def test_a_late_cause_stored_later_changes_only_late_causes() -> None:
    late = event_row(
        2,
        first_received_at=at(15, 10),
        published_at=at(14, 50),
        published_precision="second",
        provider_created_at=None,
    )
    for base in ([], [event_row(1)]):
        before = await read(reader_session([mover_row()], base))
        after = await read(reader_session([mover_row()], [*base, late]))
        validate(after, "UsMoverCausesResponse")

        def without_late(response):
            return json.dumps(
                [
                    {k: v for k, v in r.items() if k != "late_causes"}
                    for r in response["data"]
                ],
                sort_keys=True,
            )

        assert without_late(before) == without_late(after)
        assert before["data"][0]["late_causes"] == 0
        assert after["data"][0]["late_causes"] == 1


def test_a_late_cause_never_changes_cause_state_or_causes() -> None:
    attributed = cause(provider=at(14, 20), received=at(14, 25))
    late = cause(provider=at(14, 50), received=at(15, 10))
    assert judge([late]).state == judge([]).state == "none_received"
    assert judge([attributed, late]).state == judge([attributed]).state == "attributed"
    assert judge([attributed, late]).causes == judge([attributed]).causes


def test_late_causes_is_read_by_no_scoring_or_research_code() -> None:
    root = Path(__file__).resolve().parents[3]
    hits = []
    for base in ("app", "research", "scripts"):
        for path in (root / base).rglob("*.py"):
            if path.name == "us_mover_causes.py":
                continue
            if "late_causes" in path.read_text():
                hits.append(str(path.relative_to(root)))
    assert hits == []


def test_a_rewritten_row_is_unproven_even_when_placed_outside_the_window() -> None:
    # Its as-of placement is unknown, so it may have been inside the window.
    outside_now = cause(provider=at(10, 0), received=at(14, 25), as_of_known=False)
    assert judge([outside_now]).state == "unknown"


def test_a_link_unproven_day_makes_an_unattributed_mover_unknown() -> None:
    attributed = cause(provider=at(14, 20), received=at(14, 25))
    assert judge([], link_unproven=True).state == "unknown"
    assert judge([attributed], link_unproven=True).state == "attributed"


@pytest.mark.asyncio
async def test_a_cause_moved_away_after_the_cutoff_makes_the_old_mover_unknown() -> (
    None
):
    moved = event_row(
        7,
        symbol="XYZ",
        first_received_at=at(14, 25),
        updated_at=at(15, 30),
    )
    response = await read(reader_session([mover_row()], [moved]))
    validate(response, "UsMoverCausesResponse")
    assert response["data"][0]["cause_state"] == "unknown"


@pytest.mark.asyncio
async def test_a_malformed_mover_group_makes_the_total_null() -> None:
    response = await read(reader_session([mover_row(session="us_open")]))
    validate(response, "UsMoverCausesResponse")
    assert response["total"] is None
    assert {"field": "total", "reason": "count_unavailable"} in response["unknowns"]


@pytest.mark.asyncio
async def test_an_option_without_a_receipt_time_notes_incomplete_options() -> None:
    option = event_row(
        8,
        category="option_activity",
        source_event_id="o-8",
        event_date=DAY,
        first_received_at=None,
    )
    response = await read(reader_session([mover_row()], [option]))
    validate(response, "UsMoverCausesResponse")
    assert response["data"][0]["options"] == []
    assert {"field": "source.options", "reason": "incomplete_evidence"} in response[
        "unknowns"
    ]


_DAY_DIGEST = params_digest(
    op="us_mover_causes", day=DAY, symbol="", session="", side=""
)


@pytest.mark.asyncio
async def test_a_forged_cursor_with_a_future_cutoff_is_refused() -> None:
    future = datetime(2999, 1, 1, tzinfo=UTC)
    cursor = _encode_paged_cursor(0, future, _DAY_DIGEST)
    with pytest.raises(RetroReadError) as err:
        await read_us_mover_causes(
            reader_session([mover_row()]), date=DAY.isoformat(), cursor=cursor
        )
    assert err.value.code == "validation_error"


@pytest.mark.asyncio
async def test_a_cursor_whose_cutoff_overflows_is_a_validation_error() -> None:
    cursor = f"o0a{'9' * 18}-{_DAY_DIGEST}"
    with pytest.raises(RetroReadError) as err:
        await read_us_mover_causes(
            reader_session([mover_row()]), date=DAY.isoformat(), cursor=cursor
        )
    assert err.value.code == "validation_error"


@pytest.mark.asyncio
async def test_a_cause_moved_to_another_date_after_the_cutoff_makes_the_mover_unknown() -> (
    None
):
    moved = event_row(
        9,
        event_date=DAY + timedelta(days=5),
        first_received_at=at(14, 25),
        updated_at=at(15, 30),
    )
    response = await read(reader_session([mover_row()], [moved]))
    validate(response, "UsMoverCausesResponse")
    assert response["data"][0]["cause_state"] == "unknown"


@pytest.mark.asyncio
async def test_a_provider_time_moved_out_of_the_window_after_the_cutoff_is_unknown() -> (
    None
):
    moved = event_row(
        10,
        provider_created_at=datetime(2026, 11, 19, 0, 0, tzinfo=UTC),
        first_received_at=at(14, 25),
        updated_at=at(15, 30),
    )
    response = await read(reader_session([mover_row()], [moved]))
    validate(response, "UsMoverCausesResponse")
    assert response["data"][0]["cause_state"] == "unknown"
