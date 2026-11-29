"""DB-backed: the economic calendar writes revisions dated by the run that saw them (hk 7202).

Runs in CI against the run-owned test database. Not run locally (host rule).
The fixture is the twelve-row real-output sample used by the pure tests; run 1
clears the KR actual to model "not released yet", run 2 restores it.

``market_event_revisions`` is append-only (a trigger refuses DELETE for every
role), so these tests cannot clean revisions up. Each test therefore gives the
KR rate decision its own provider id; the revision log is keyed by that id.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from app.core.db import engine
from app.models.market_events import (
    MarketEvent,
    MarketEventIngestionPartition,
    MarketEventRevision,
    MarketEventValue,
)
from app.services.market_events import economic_calendar as ec
from tests._run_owned_database import validate_run_owned_database_url
from tests.market_events_test_helpers import market_events_test_lock

validate_run_owned_database_url(engine.url)

FIXTURE = (
    Path(__file__).resolve().parents[2]
    / "fixtures"
    / "tvscreener_economic_calendar"
    / "economic_calendar_2026-11-26_27.json"
)
KR_RATE_ID = "1001661147101"
RUN_1 = datetime(2026, 11, 26, 0, 0, tzinfo=UTC)  # before the 01:00 UTC release
RUN_2 = datetime(2026, 11, 27, 6, 0, tzinfo=UTC)
RUN_3 = datetime(2026, 11, 28, 6, 0, tzinfo=UTC)


@pytest.fixture
def rate_id() -> str:
    """A provider id no other test uses, so this test's revision log starts at 1."""
    return f"{KR_RATE_ID}-{uuid.uuid4().hex[:12]}"


@pytest_asyncio.fixture(autouse=True)
async def _market_events_lock():
    async with market_events_test_lock():
        yield


@pytest_asyncio.fixture(autouse=True)
async def _clean_economic_rows(db_session, _market_events_lock):
    # market_event_values rows cascade from their event. Revisions are
    # append-only and are never deleted; the per-test provider id keeps them apart.
    await db_session.execute(delete(MarketEvent).where(MarketEvent.source == ec.SOURCE))
    await db_session.execute(
        delete(MarketEventIngestionPartition).where(
            MarketEventIngestionPartition.source == ec.SOURCE
        )
    )
    await db_session.commit()
    yield


def _fixture_rows(*, kr_actual: float | None, rate_id: str) -> list[dict]:
    """The library's row shape, with the KR actual and id set as the test needs."""
    frame = pd.DataFrame(json.loads(FIXTURE.read_text(encoding="utf-8")))
    frame["date"] = pd.to_datetime(frame["date"], utc=True, format="ISO8601")
    frame["reference_date"] = pd.to_datetime(
        frame["reference_date"], utc=True, format="ISO8601"
    )
    for column in ("actual", "forecast", "previous"):
        frame[column] = frame[column].astype("float64")
    frame["id"] = frame["id"].astype(str)
    rows = ec.frame_to_rows(frame)
    for row in rows:
        if row["id"] == KR_RATE_ID:
            row["id"] = rate_id
            row["actual"] = float("nan") if kr_actual is None else kr_actual
    return rows


async def _collect_and_write(db_session, *, rows: list[dict], observed: datetime):
    async def fetch(from_date, to_date, countries):
        return rows

    report = await ec.collect_economic_calendar(
        date(2026, 11, 26),
        date(2026, 11, 27),
        ("KR", "US", "CN", "JP", "EU"),
        observed_at=observed,
        fetch_rows=fetch,
    )
    return await ec.write_economic_calendar(db_session, report)


async def _kr_rate(db_session, rate_id: str) -> MarketEvent:
    return (
        await db_session.execute(
            select(MarketEvent).where(
                MarketEvent.source == ec.SOURCE,
                MarketEvent.source_event_id == rate_id,
            )
        )
    ).scalar_one()


async def _revisions(db_session, rate_id: str) -> list[MarketEventRevision]:
    return list(
        (
            await db_session.execute(
                select(MarketEventRevision)
                .where(
                    MarketEventRevision.source == ec.SOURCE,
                    MarketEventRevision.source_event_id == rate_id,
                )
                .order_by(MarketEventRevision.revision_seq)
            )
        ).scalars()
    )


@pytest.mark.asyncio
@pytest.mark.integration
async def test_an_actual_that_appears_later_is_a_revision_dated_by_that_run(
    db_session, rate_id
):
    # Run 1: the rate decision has no actual yet.
    first = await _collect_and_write(
        db_session,
        rows=_fixture_rows(kr_actual=None, rate_id=rate_id),
        observed=RUN_1,
    )
    assert {p["status"] for p in first.partitions} == {"succeeded"}
    event = await _kr_rate(db_session, rate_id)
    assert event.first_received_at == RUN_1
    assert event.status == "scheduled"
    (revision_1,) = await _revisions(db_session, rate_id)
    assert revision_1.revision_seq == 1
    assert revision_1.observed_at == RUN_1

    # Run 2: the actual is present. That is a revision dated by run 2.
    await _collect_and_write(
        db_session,
        rows=_fixture_rows(kr_actual=3.25, rate_id=rate_id),
        observed=RUN_2,
    )
    revisions = await _revisions(db_session, rate_id)
    assert [r.revision_seq for r in revisions] == [1, 2]
    assert revisions[-1].observed_at == RUN_2
    event = await _kr_rate(db_session, rate_id)
    assert event.first_received_at == RUN_1  # insert-only
    assert event.status == "released"

    value = (
        await db_session.execute(
            select(MarketEventValue).where(
                MarketEventValue.event_id == event.id,
                MarketEventValue.metric_name == "actual",
            )
        )
    ).scalar_one()
    assert value.actual == Decimal("3.25")
    assert value.forecast == Decimal("3.25")
    assert value.previous == Decimal("3.0")
    details = value.value_details
    # The actual's first-observed time is run 2; the others were there on run 1.
    assert details["first_observed_at"]["actual"] == RUN_2.isoformat()
    assert details["first_observed_at"]["previous"] == RUN_1.isoformat()
    assert "actual" not in details["missing"]


@pytest.mark.asyncio
@pytest.mark.integration
async def test_an_identical_re_read_writes_no_revision_and_no_event_change(
    db_session, rate_id
):
    await _collect_and_write(
        db_session,
        rows=_fixture_rows(kr_actual=3.25, rate_id=rate_id),
        observed=RUN_1,
    )
    before = await _kr_rate(db_session, rate_id)
    updated_before = before.updated_at

    result = await _collect_and_write(
        db_session,
        rows=_fixture_rows(kr_actual=3.25, rate_id=rate_id),
        observed=RUN_3,
    )

    assert result.written.get("unchanged", 0) > 0
    assert result.written.get("revised", 0) == 0
    assert [r.revision_seq for r in await _revisions(db_session, rate_id)] == [1]
    after = await _kr_rate(db_session, rate_id)
    assert after.updated_at == updated_before


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_fetch_failure_marks_every_partition_failed_and_writes_nothing(
    db_session,
):
    async def broken(from_date, to_date, countries):
        raise TimeoutError("timed out")

    report = await ec.collect_economic_calendar(
        date(2026, 11, 26),
        date(2026, 11, 26),
        ("KR",),
        observed_at=RUN_1,
        fetch_rows=broken,
    )
    result = await ec.write_economic_calendar(db_session, report)

    assert [p["status"] for p in result.partitions] == ["failed"]
    partitions = (
        (
            await db_session.execute(
                select(MarketEventIngestionPartition).where(
                    MarketEventIngestionPartition.source == ec.SOURCE
                )
            )
        )
        .scalars()
        .all()
    )
    assert [p.status for p in partitions] == ["failed"]
    assert partitions[0].last_error == "economic_calendar_fetch_failed:TimeoutError"
    assert (
        await db_session.execute(
            select(MarketEvent).where(MarketEvent.source == ec.SOURCE)
        )
    ).first() is None
