"""CI-only PostgreSQL round trip for NewsQuantified ingestion (hk 7188)."""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select

from app.models.market_events import (
    MarketEvent,
    MarketEventIngestionPartition,
    MarketEventRevision,
    MarketEventValue,
)
from app.services.benzinga_news_quantified.ingestion import (
    ingest_news_reaction_window,
)
from app.services.market_events.query_service import MarketEventsQueryService
from app.services.market_events.repository import MarketEventsRepository
from app.services.retro_v1 import retro_symbol_events as rse
from app.services.retro_v1.market import select_market
from app.services.spike_attribution.materials import _load_market_event_evidence
from tests.services.spike_attribution.test_attribute import make_event

NOW = datetime(2026, 11, 29, 14, 0, tzinfo=UTC)
DAY = date(2019, 3, 8)  # a date no other test writes
ARTICLE = "redacted-db-article"
EVENT_ID = f"benzinga:news_reaction:{ARTICLE}:NVDA"

_BASE = json.loads(
    (
        Path(__file__).resolve().parents[2]
        / "fixtures"
        / "benzinga_news_quantified"
        / "newsquantified_doc_example.json"
    ).read_text(encoding="utf-8")
)[0]
ROW = {
    **_BASE,
    "_id": "redacted-db-record",
    "ResourceID": ARTICLE,
    "Symb": "NVDA",
    "Date": "3/8/2019",
    "PUBt": "2019-03-08 15:00:00.000",
    "RECt": "2019-03-08 15:00:00.000",
    "NewsSess": "Main",
}


class _StubClient:
    def __init__(self, rows):
        self._rows = rows

    async def fetch_pages(self, *, from_date, to_date, symbols=()):
        return [deepcopy(self._rows)]


async def _ingest(db, rows, *, at=NOW):
    return await ingest_news_reaction_window(
        None,
        DAY,
        DAY,
        client=_StubClient(rows),
        repo=MarketEventsRepository(db),
        fetched_at=at,
    )


async def _event(db) -> MarketEvent:
    return (
        await db.execute(
            select(MarketEvent)
            .where(MarketEvent.source_event_id == EVENT_ID)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def _revisions(db) -> list[MarketEventRevision]:
    return list(
        (
            await db.execute(
                select(MarketEventRevision)
                .where(MarketEventRevision.source_event_id == EVENT_ID)
                .order_by(MarketEventRevision.revision_seq)
            )
        )
        .scalars()
        .all()
    )


async def _values(db, event_id: int) -> dict[str, MarketEventValue]:
    rows = (
        (
            await db.execute(
                select(MarketEventValue)
                .where(MarketEventValue.event_id == event_id)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    return {row.metric_name: row for row in rows}


@pytest.mark.integration
@pytest.mark.asyncio
async def test_round_trip_idempotency_and_filled_reactions(db_session):
    first = await _ingest(db_session, [ROW])
    assert (first.status, first.written) == ("succeeded", 1)

    event = await _event(db_session)
    assert event.category == "news_reaction"
    assert event.symbol == "NVDA"
    assert event.event_date == DAY
    assert event.provider_created_at == datetime(2019, 3, 8, 15, 0, tzinfo=UTC)
    assert event.provider_created_raw == "2019-03-08 15:00:00.000"
    assert event.first_received_at == NOW
    assert event.raw_payload_json["RECt"] == "2019-03-08 15:00:00.000"
    values = await _values(db_session, event.id)
    assert len(values) == 18
    assert values["reaction_1m"].actual is None
    assert values["reaction_1m"].value_details == {"actual": None, "reason": "empty"}
    assert values["pre_vwap"].value_details == {
        "actual": "189.751854093609",
        "first_observed_at": NOW.isoformat(),
    }
    partition = (
        await db_session.execute(
            select(MarketEventIngestionPartition).where(
                MarketEventIngestionPartition.source == "benzinga",
                MarketEventIngestionPartition.category == "news_reaction",
                MarketEventIngestionPartition.partition_date == DAY,
            )
        )
    ).scalar_one()
    assert (partition.status, partition.event_count) == ("succeeded", 1)

    again = await _ingest(db_session, [ROW], at=NOW + timedelta(hours=1))
    assert (again.written, again.unchanged) == (0, 1)
    # An event upsert would have moved ``fetched_at`` to the later observation.
    assert (await _event(db_session)).fetched_at == NOW
    assert len(await _revisions(db_session)) == 1

    filled = {**ROW, "1_Minute%": "0.123456789012345"}
    third = await _ingest(db_session, [filled], at=NOW + timedelta(hours=2))
    assert third.written == 1
    assert [r.revision_seq for r in await _revisions(db_session)] == [1, 2]
    current = await _event(db_session)
    assert current.first_received_at == NOW
    assert current.fetched_at == NOW + timedelta(hours=2)
    values = await _values(db_session, current.id)
    assert len(values) == 18
    # The reaction that arrived on the third read is dated by that read; the
    # value present since the first read keeps the first time.
    assert values["reaction_1m"].value_details == {
        "actual": "0.123456789012345",
        "first_observed_at": (NOW + timedelta(hours=2)).isoformat(),
    }
    assert values["pre_vwap"].value_details["first_observed_at"] == NOW.isoformat()
    assert (await _revisions(db_session))[-1].observed_at == NOW + timedelta(hours=2)

    # The shared reader returns the exact decimal, not the rounded column.
    day = await MarketEventsQueryService(db_session).list_for_date(
        DAY, category="news_reaction", market="us", symbol="NVDA"
    )
    (response,) = day.events
    served = {value.metric_name: value for value in response.values}
    assert served["reaction_1m"].actual == Decimal("0.123456789012345")
    assert served["reaction_5m"].actual is None
    assert served["reaction_5m"].reason == "empty"

    # Category-less readers do not see the row.
    unfiltered = await MarketEventsQueryService(db_session).list_for_date(
        DAY, market="us", symbol="NVDA"
    )
    assert "news_reaction" not in {e.category for e in unfiltered.events}
    statement = rse.events_statement(
        select_market("NVDA", "us"), ("NVDA",), DAY, DAY, NOW + timedelta(days=1)
    )
    rows = (await db_session.execute(statement)).all()
    assert "news_reaction" not in {row.category for row in rows}
    spike = replace(
        make_event(),
        market="us",
        symbol="NVDA",
        window_start_exclusive=datetime(2019, 3, 7, 21, 0, tzinfo=UTC),
        window_end_inclusive=datetime(2019, 3, 8, 21, 0, tzinfo=UTC),
    )
    evidence, _availability = await _load_market_event_evidence(db_session, spike)
    assert [i for i in evidence if i.source.endswith(":news_reaction")] == []
