"""CI PostgreSQL check that every hk 7590 reader statement runs on the schema.

Everything runs inside one transaction that is rolled back.
"""

import importlib.util
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB

from app.services.candidate_scoring import arm_comparison as ac
from app.services.candidate_scoring import arm_rules as r

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_VERSIONS = Path(__file__).resolve().parents[3] / "alembic/versions"
_MIGRATIONS = (
    ("review.candidate_scoring_runs", "20261130_hk7457_candidate_scoring.py"),
    ("review.candidate_early_detections", "20261130_hk7545_candidate_early.py"),
)
CUTOFF = datetime(2026, 11, 27, 1, 0, tzinfo=UTC)


class _Rollback(Exception):
    pass


def _migrate(conn, name):
    path = _VERSIONS / name
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with Operations.context(MigrationContext.configure(conn)):
        module.upgrade()


async def test_reader_statements_run_and_write_nothing(db_session):
    factors = {name: {"percentile": "9/10"} for name in r.CORE_PRICE_FACTORS}
    payload = {
        "rules": {
            "buy": {
                name: {"weight": "1", "direction": 1} for name in r.CORE_PRICE_FACTORS
            },
            "sell": {},
        },
        "buy": [{"symbol": "005930", "buy_strength": "1", "factors": factors}],
        "sell": [],
    }
    with pytest.raises(_Rollback):
        async with db_session.begin():
            conn = await db_session.connection()
            for table, name in _MIGRATIONS:
                exists = (
                    await conn.execute(text("SELECT to_regclass(:t)"), {"t": table})
                ).scalar()
                if exists is None:
                    await conn.run_sync(_migrate, name)
            await conn.execute(
                text("""
                    INSERT INTO review.candidate_scoring_runs
                        (id, market, venue, session, cutoff_at, payload)
                    VALUES (gen_random_uuid(), 'kr', 'KRX', 'regular', :cutoff, :payload)
                """).bindparams(bindparam("payload", type_=JSONB)),
                {"cutoff": CUTOFF, "payload": payload},
            )
            start, end = CUTOFF - timedelta(hours=1), CUTOFF + timedelta(hours=1)
            stored, coverage = await ac.load_decisions(
                db_session, "kr", start, end, (r.SOURCE_RUN, r.SOURCE_DETECTION), 10
            )
            assert [(s.symbol, s.side) for s in stored] == [("005930", "buy")]
            assert not coverage[r.SOURCE_RUN].truncated
            await conn.execute(
                text("""
                    INSERT INTO public.market_events
                        (category, market, event_date, source, source_event_id,
                         symbol, status, first_received_at, raw_payload_json)
                    VALUES ('disclosure', 'kr', :day, 'dart', '20261127000999',
                            '005930', 'released', :received,
                            CAST(:raw AS jsonb))
                """),
                {
                    "day": date(2026, 11, 27),
                    "received": CUTOFF - timedelta(minutes=20),
                    "raw": '{"rcept_dt": "2026-11-27 09:30"}',
                },
            )
            records, news = await ac.load_inputs(
                db_session, "kr", {"005930"}, start, CUTOFF
            )
            [record] = records["005930"]
            assert (record.event.source_event_id, record.revisions) == (
                "20261127000999",
                (),
            )
            assert news == []
            assert await ac.load_inputs(
                db_session, "upbit", {"KRW-BTC"}, start, CUTOFF
            ) == ({}, [])
            assert (
                await ac.load_partitions(
                    db_session, "kr", date(2026, 11, 26), date(2026, 11, 27)
                )
                == []
            )
            state = await ac.load_account_state(db_session, "kr", CUTOFF)
            assert state.holdings_state == "unavailable"
            book = await ac.UpbitStoredBooks(db_session).next_quote(
                "KRW-BTC", "ask", CUTOFF
            )
            assert book.reason == "no_quote"
            comparison = await ac.compare(
                db_session, stored, ac.NoQuotes(), as_of=CUTOFF + timedelta(days=10)
            )
            body = ac.report(
                comparison,
                market="kr",
                start=start,
                end=end,
                as_of=CUTOFF + timedelta(days=10),
                sources=(r.SOURCE_RUN,),
                quote_source="none",
                include_trades=False,
            )
            json.dumps(body, default=str)
            [group] = [
                g for g in body["groups"] if g["arm"] == "A" and g["horizon"] == "1d"
            ]
            assert group["entry_outcomes"] == {r.OUT_FILL_UNKNOWN: 1}
            # The DART row was written now, after the decision: never usable.
            assert body["event_states"] == {"scoring_run": {r.STATE_REVISED: 1}}
            raise _Rollback
