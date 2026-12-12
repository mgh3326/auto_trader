"""hk 8730: writer, readers and append-only triggers against the CI database.

CI only (needs PostgreSQL); the local run deselects ``integration``. The tables are
insert-only, so every test works on a symbol of its own instead of cleaning up.
"""

from __future__ import annotations

import asyncio
import importlib.util
import random
import re
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.financial_data import (
    CollectionObservation,
    ConsensusEstimate,
    FinancialStatementConfirmation,
    FinancialStatementValue,
)
from app.models.fnguide import FnguideSnapshot, FnguideValue
from app.services.financial_data.backfill import BackfillReport, backfill_symbols
from app.services.financial_data.facts import EstimateFact, StatementFact
from app.services.financial_data.providers import dart_page
from app.services.financial_data.writer import FinancialDataWriter
from app.services.fnguide_consensus.parser import ParsedPage
from app.services.fnguide_consensus.query import (
    _facts_as_of,
    read_latest_consensus,
    read_latest_fundamentals,
)
from app.services.kr_screener.fnguide import fnguide_metrics
from app.services.kr_screener.inputs import _facts_sql, read_input_freshness
from tests.services.financial_data import _pages as pages

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "alembic/versions/20261211_hk8730_financial_data.py"
)
D1, D2, D3 = date(2089, 1, 5), date(2089, 1, 6), date(2089, 1, 7)
PERIOD = date(2088, 12, 31)


def _symbol() -> str:
    return str(random.SystemRandom().randrange(100000, 999999))


def _guarded_tables() -> list[str]:
    """The tables the production migration's own guard DDL puts a trigger on."""
    spec = importlib.util.spec_from_file_location("hk8730_guard", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    recorded: list[str] = []
    original = module.op.execute
    module.op.execute = lambda sql, *a, **k: recorded.append(str(sql))
    try:
        module.upgrade()
    finally:
        module.op.execute = original
    return sorted(
        match[1]
        for statement in recorded
        if (
            match := re.search(
                r"CREATE TRIGGER \w+\s+.*?ON public\.(\w+)", statement, re.S
            )
        )
    )


async def _count(session, model, symbol) -> int:
    return (
        await session.execute(
            select(func.count()).select_from(model).where(model.symbol == symbol)
        )
    ).scalar_one()


async def _write(session, symbol, page: str, text_: str, day: date | None = None):
    parsed = pages.parse(text_, symbol, page)
    if day is not None:
        parsed = replace(parsed, observed_date=day)
    outcome = await FinancialDataWriter(session).write_page(parsed)
    await session.commit()
    return outcome


def _fact(name: str, value: int | None, *, group: str = "") -> StatementFact:
    return StatementFact(
        category="income",
        account_code="",
        account_name=name,
        account_group=group,
        qualifier="",
        period_end=PERIOD,
        period_scope="annual",
        period_label="2088/12",
        value=None if value is None else Decimal(value),
        value_reason="missing" if value is None else None,
        unit=None,
        digit=None,
        line_level=None,
        parent_account_code=None,
        line_seq=None,
    )


async def _clock(session) -> datetime:
    return (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()


async def _page(session, symbol, observed, facts, *, fetched_at=None) -> ParsedPage:
    return ParsedPage(
        symbol=symbol,
        page="Finance",
        observed_date=observed,
        fetched_at=fetched_at or (await _clock(session)) - timedelta(minutes=1),
        source_url=f"https://wcomp.fnguide.com/CompanyInfo/Finance?cmp_cd={symbol}",
        page_title=None,
        company_name=None,
        status="parsed",
        reason=None,
        values=[],
        reports=[],
        statements=list(facts),
    )


async def _put(session, symbol, observed, amounts: dict[str, int], **kwargs):
    parsed = await _page(
        session, symbol, observed, [_fact(n, v) for n, v in amounts.items()]
    )
    outcome = await FinancialDataWriter(session).write_page(parsed, **kwargs)
    await session.commit()
    return outcome


async def _read(bind, symbol, day, cutoff, *, committed: bool) -> dict[str, Decimal]:
    """What a screener reader sees for one symbol, through a connection of its own."""
    async with AsyncSession(bind=bind) as reader:
        result = await reader.execute(
            _facts_sql("r.category = 'income'", committed=committed),
            {"day": day, "symbols": [symbol], "cutoff": cutoff},
        )
        return {row["account_name"]: row["value"] for row in result.mappings()}


async def _tracks_commits(bind) -> bool:
    async with AsyncSession(bind=bind) as reader:
        return (
            await reader.execute(
                text("SELECT current_setting('track_commit_timestamp')")
            )
        ).scalar_one() == "on"


def _as_of(rows) -> dict[str, Decimal | None]:
    return {row.account_name: row.value for row in rows}


async def test_a_same_day_rerun_adds_nothing_and_an_unchanged_day_adds_no_revision(
    db_session,
):
    code = _symbol()
    first = await _write(db_session, code, "Finance", pages.finance_page(code))
    facts = await _count(db_session, FinancialStatementValue, code)
    again = await _write(db_session, code, "Finance", pages.finance_page(code))
    next_day = await _write(
        db_session,
        code,
        "Finance",
        pages.finance_page(code),
        date.today() + timedelta(days=1),
    )
    assert first.inserted and first.statement_rows == facts > 0
    assert again.inserted is False
    assert next_day.inserted is True and next_day.statement_rows == 0
    assert next_day.statements_unchanged == facts
    assert await _count(db_session, FinancialStatementValue, code) == facts
    # An unchanged page still says what it saw: one confirmation per fact per page.
    assert next_day.confirmation_rows == facts
    confirmations = (
        await db_session.execute(
            select(func.count())
            .select_from(FinancialStatementConfirmation)
            .join(
                CollectionObservation,
                CollectionObservation.id
                == FinancialStatementConfirmation.observation_id,
            )
            .where(CollectionObservation.symbol == code)
        )
    ).scalar_one()
    assert confirmations == 2 * facts


async def test_consensus_round_trips_through_the_read_model(db_session):
    code = _symbol()
    await _write(db_session, code, "Consensus", pages.consensus_page(code))
    view = await read_latest_consensus(db_session, code)
    assert view is not None
    assert await _count(db_session, ConsensusEstimate, code) > 0
    fundamentals = await read_latest_fundamentals(db_session, code, date(2099, 1, 1))
    assert fundamentals[0]["page"] == "Consensus"


@pytest.mark.parametrize("table", _guarded_tables())
async def test_every_guarded_table_rejects_update_delete_and_truncate(
    db_session, table
):
    """The triggers come from the migration's own DDL (tests/_schema_bootstrap.py)."""
    code = _symbol()
    await _write(db_session, code, "Invest", pages.invest_page(code))
    for statement in (
        f"UPDATE public.{table} SET created_at = created_at",
        f"DELETE FROM public.{table}",
        # CASCADE: a table other tables reference is refused by TRUNCATE before any
        # trigger runs unless the referencing ones are included.
        f"TRUNCATE public.{table} CASCADE",
    ):
        with pytest.raises(Exception, match="append-only"):
            await db_session.execute(text(statement))
        await db_session.rollback()
    assert await _count(db_session, CollectionObservation, code) >= 1


async def test_a_backfilled_older_observation_never_outranks_a_later_live_value(
    db_session,
):
    code = _symbol()
    live = pages.parse(pages.finance_page(code), code, "Finance")
    await FinancialDataWriter(db_session).write_page(live)
    await db_session.commit()
    older_day = live.observed_date - timedelta(days=30)
    older = replace(
        live,
        observed_date=older_day,
        statements=[
            replace(f, value=None if f.value is None else f.value + 1)
            for f in live.statements
        ],
    )
    await FinancialDataWriter(db_session).write_page(older, backfilled=True)
    await db_session.commit()

    expected = {
        (f.category, f.account_name, f.period_end, f.account_group): f.value
        for f in live.statements
    }
    now = await _facts_as_of(db_session, code, ["income"], live.observed_date)
    then = await _facts_as_of(db_session, code, ["income"], older_day)
    assert now
    for row in now:
        key = (row.category, row.account_name, row.period_end, row.account_group)
        if expected.get(key) is not None:
            assert row.value == expected[key]
    assert {(r.category, r.account_name, r.period_end) for r in then} == {
        (r.category, r.account_name, r.period_end) for r in now
    }


async def test_a_late_middle_observation_cannot_erase_a_later_reversion(db_session):
    """day 1 = 100, day 3 = 100, then a late day 2 = 120 is imported."""
    code = _symbol()
    await _put(db_session, code, D1, {"영업이익": 100})
    await _put(db_session, code, D3, {"영업이익": 100})
    await _put(db_session, code, D2, {"영업이익": 120})  # imported last

    for day, expected in ((D1, 100), (D2, 120), (D3, 100)):
        assert _as_of(await _facts_as_of(db_session, code, ["income"], day)) == {
            "영업이익": Decimal(expected)
        }
    revisions = (
        await db_session.execute(
            select(
                FinancialStatementValue.observed_date,
                FinancialStatementValue.revision_seq,
                FinancialStatementValue.value,
            )
            .where(FinancialStatementValue.symbol == code)
            .order_by(FinancialStatementValue.revision_seq)
        )
    ).all()
    assert [(r[0], r[1], r[2]) for r in revisions] == [
        (D1, 1, Decimal(100)),
        (D2, 2, Decimal(120)),
    ]
    cutoff = await _clock(db_session)
    assert await _read(db_session.bind, code, D3, cutoff, committed=False) == {
        "영업이익": Decimal(100)
    }
    assert await _read(db_session.bind, code, D2, cutoff, committed=False) == {
        "영업이익": Decimal(120)
    }


async def test_an_unchanged_value_with_proof_is_visible_when_the_older_page_is_not(
    db_session,
):
    """The same 100 seen again by a provable page: the old unprovable page cannot hide it."""
    code = _symbol()
    tracks = await _tracks_commits(db_session.bind)
    old = (await _clock(db_session)) - timedelta(hours=2)
    # A backfilled page whose legacy commit time could not be proven.
    await _put(
        db_session,
        code,
        D1,
        {"영업이익": 100},
        backfilled=True,
        created_at=old,
        source_committed_at=None,
    )
    await _put(db_session, code, D3, {"영업이익": 100})
    cutoff = await _clock(db_session)

    assert await _read(db_session.bind, code, D1, cutoff, committed=False) == {
        "영업이익": Decimal(100)
    }
    assert await _read(db_session.bind, code, D1, cutoff, committed=True) == {}
    # Day 3's own commit is the proof, whatever the older revision's page could show.
    assert await _read(db_session.bind, code, D3, cutoff, committed=True) == (
        {"영업이익": Decimal(100)} if tracks else {}
    )
    # Same value: one revision, two confirmations.
    assert await _count(db_session, FinancialStatementValue, code) == 1
    confirmations = (
        await db_session.execute(
            select(func.count())
            .select_from(FinancialStatementConfirmation)
            .join(
                FinancialStatementValue,
                FinancialStatementValue.id == FinancialStatementConfirmation.value_id,
            )
            .where(FinancialStatementValue.symbol == code)
        )
    ).scalar_one()
    assert confirmations == 2


async def test_a_newer_unprovable_confirmation_does_not_hide_an_older_provable_one(
    db_session,
):
    code = _symbol()
    base = await _clock(db_session)
    await _put(
        db_session,
        code,
        D1,
        {"영업이익": 100},
        backfilled=True,
        created_at=base - timedelta(hours=3),
        source_committed_at=base - timedelta(hours=3),
    )
    await _put(
        db_session,
        code,
        D3,
        {"영업이익": 120},
        backfilled=True,
        created_at=base - timedelta(hours=2),
        source_committed_at=None,
    )
    cutoff = await _clock(db_session)
    # Eligibility is filtered before the newest confirmation is chosen.
    assert await _read(db_session.bind, code, D3, cutoff, committed=True) == {
        "영업이익": Decimal(100)
    }
    assert await _read(db_session.bind, code, D3, cutoff, committed=False) == {
        "영업이익": Decimal(120)
    }


async def test_a_foreign_legacy_cell_costs_only_its_own_fact_and_not_the_page(
    db_session,
):
    code = _symbol()
    base = await _clock(db_session)
    committed = base - timedelta(minutes=30)
    parsed = await _page(
        db_session,
        code,
        D1,
        [_fact("영업이익", 100), _fact("매출액(수익)", 900)],
        fetched_at=base - timedelta(minutes=50),
    )
    await FinancialDataWriter(db_session).write_page(
        parsed,
        backfilled=True,
        created_at=base - timedelta(minutes=40),
        source_committed_at=committed,
        source_snapshot_id=1,
        unproven_keys=frozenset({_fact("영업이익", 100).key}),
    )
    await db_session.commit()
    cutoff = await _clock(db_session)

    # Tracking on or off, the backfilled page's stored commit time decides.
    assert await _read(db_session.bind, code, D1, cutoff, committed=True) == {
        "매출액(수익)": Decimal(900)
    }
    async with AsyncSession(bind=db_session.bind) as reader:
        freshness = await read_input_freshness(reader, D1, cutoff)
    # The page itself is fresh: one mismatched sibling never invalidates it.
    assert freshness["fnguide_latest_observed_date"]["Finance"] == D1.isoformat()


async def test_two_pages_of_one_symbol_written_at_once_keep_every_fact(db_session):
    """Per-symbol serialization: neither page can read the other's revision state."""
    code = _symbol()
    base = await _clock(db_session)

    async def write(observed, amount):
        async with AsyncSession(bind=db_session.bind) as session:
            parsed = await _page(
                session,
                code,
                observed,
                [_fact("영업이익", amount)],
                fetched_at=base - timedelta(minutes=1),
            )
            await FinancialDataWriter(session).write_page(parsed)
            await session.commit()

    await asyncio.gather(write(D1, 10), write(D2, 20))

    assert sorted(
        (
            await db_session.execute(
                select(FinancialStatementValue.revision_seq).where(
                    FinancialStatementValue.symbol == code
                )
            )
        )
        .scalars()
        .all()
    ) == [1, 2]
    assert _as_of(await _facts_as_of(db_session, code, ["income"], D1)) == {
        "영업이익": Decimal(10)
    }
    assert _as_of(await _facts_as_of(db_session, code, ["income"], D2)) == {
        "영업이익": Decimal(20)
    }
    observations = (
        await db_session.execute(
            select(func.count())
            .select_from(CollectionObservation)
            .where(CollectionObservation.symbol == code)
        )
    ).scalar_one()
    confirmations = (
        await db_session.execute(
            select(func.count())
            .select_from(FinancialStatementConfirmation)
            .join(
                FinancialStatementValue,
                FinancialStatementValue.id == FinancialStatementConfirmation.value_id,
            )
            .where(FinancialStatementValue.symbol == code)
        )
    ).scalar_one()
    assert observations == confirmations == 2


async def _legacy_snapshot(
    session,
    code,
    observed,
    *,
    extra_value_later=False,
    page="Finance",
):
    """A legacy fnguide snapshot with its values, written like the old collector."""
    fixture = pages.finance_page if page == "Finance" else pages.consensus_page
    parsed = pages.parse(fixture(code), code, page)
    snapshot = FnguideSnapshot(
        symbol=code,
        page=page,
        observed_date=observed,
        fetched_at=parsed.fetched_at,
        source_url=parsed.source_url,
        status="parsed",
        raw_reason="test",
        value_count=len(parsed.values),
        report_count=0,
        skipped_items=0,
        unparsed_blocks=0,
        duplicate_keys=0,
    )
    session.add(snapshot)
    await session.flush()
    for cell in parsed.values:
        session.add(
            FnguideValue(
                snapshot_id=snapshot.id,
                section=cell.section,
                item_name=cell.item_name,
                item_code=cell.item_code,
                item_qualifier=cell.item_qualifier,
                column_key=cell.column_key,
                column_label=cell.column_label,
                value_text=cell.value_text,
                value_reason=cell.value_reason,
                unit=cell.unit,
                digit=cell.digit,
            )
        )
    await session.commit()
    if extra_value_later:
        # A value row written by another transaction than the snapshot's own.
        foreign = FnguideValue(
            snapshot_id=snapshot.id,
            section="finIncome",
            item_name="추가계정",
            item_code="",
            item_qualifier="",
            column_key="VAL3",
            column_label="2025/12",
            value_text="7",
            value_reason=None,
        )
        session.add(foreign)
        await session.commit()
    return snapshot.id


async def test_the_replay_is_verified_by_its_own_dry_run(db_session):
    code = _symbol()
    tracks = await _tracks_commits(db_session.bind)
    snapshot_id = await _legacy_snapshot(db_session, code, D1, extra_value_later=True)

    before = BackfillReport()
    await backfill_symbols(db_session, [code], commit=False, report=before)
    assert (before.snapshots, before.missing_in_target) == (1, 1)
    assert before.verified is False

    run = BackfillReport()
    await backfill_symbols(db_session, [code], commit=True, report=run)
    await db_session.commit()
    # The guarded lookup never raises with tracking off; it just proves nothing.
    assert run.commit_unproven == (0 if tracks else 1)
    assert run.cells_unproven == 1  # only the fact of the foreign value row

    after = BackfillReport()
    await backfill_symbols(db_session, [code], commit=False, report=after)
    assert after.verified is True
    assert (after.missing_in_target, after.conflicting_in_target) == (0, 0)
    assert (after.missing_confirmations, after.missing_estimates) == (0, 0)

    imported = (
        await db_session.execute(
            select(CollectionObservation.source_snapshot_id).where(
                CollectionObservation.symbol == code
            )
        )
    ).scalar_one()
    assert imported == snapshot_id
    proofs = (
        (
            await db_session.execute(
                select(FinancialStatementConfirmation.legacy_cell_proven)
                .join(
                    FinancialStatementValue,
                    FinancialStatementValue.id
                    == FinancialStatementConfirmation.value_id,
                )
                .where(FinancialStatementValue.symbol == code)
            )
        )
        .scalars()
        .all()
    )
    assert proofs.count(False) == 1 and proofs.count(True) == len(proofs) - 1
    # Running it again writes nothing and still verifies.
    rerun = BackfillReport()
    await backfill_symbols(db_session, [code], commit=True, report=rerun)
    await db_session.commit()
    assert rerun.already_present == 1 and rerun.statement_rows_written == 0


async def test_a_live_claim_of_the_page_day_is_a_conflict_not_a_replay(db_session):
    code = _symbol()
    await _legacy_snapshot(db_session, code, D1)
    # A live collector claimed the same page-day before the replay.
    live = replace(
        pages.parse(pages.finance_page(code), code, "Finance"), observed_date=D1
    )
    await FinancialDataWriter(db_session).write_page(live)
    await db_session.commit()
    rows_before = await _count(db_session, FinancialStatementValue, code)

    report = BackfillReport()
    await backfill_symbols(db_session, [code], commit=True, report=report)
    await db_session.commit()
    assert report.conflicting_in_target == 1
    assert report.verified is False
    assert report.already_present == 0
    assert await _count(db_session, FinancialStatementValue, code) == rows_before
    imported = (
        await db_session.execute(
            select(CollectionObservation.source_snapshot_id).where(
                CollectionObservation.symbol == code
            )
        )
    ).scalar_one()
    assert imported is None


async def test_statement_reader_prefers_opendart_only_after_its_receipt_and_write(
    db_session,
):
    code = _symbol()
    await _write(db_session, code, "Finance", pages.finance_page(code), D1)
    before = await _clock(db_session)

    async def read(cutoff):
        rows = await db_session.execute(
            _facts_sql(
                "r.account_name = '영업이익' AND r.period_end = DATE '2025-12-31' AND r.period_scope = 'annual'",
                committed=False,
            ),
            {"day": D2, "symbols": [code], "cutoff": cutoff},
        )
        return list(rows.mappings())

    old = await read(before)
    assert {(row["basis"], row["value"]) for row in old} == {("fnguide", Decimal(300))}
    assert fnguide_metrics(old, D2, None)["op_income"] == Decimal(300)
    parsed = await _page(
        db_session,
        code,
        D2,
        [
            replace(
                _fact("영업이익", 123_000_000),
                qualifier="CFS|IS|dart_OperatingIncomeLoss|-",
                period_end=date(2025, 12, 31),
                period_label="2025/12",
                unit="KRW",
            )
        ],
        fetched_at=before + timedelta(minutes=1),
    )
    await FinancialDataWriter(db_session, source="opendart").write_page(parsed)
    await db_session.commit()
    assert await read(before) == old
    after = await read(before + timedelta(minutes=2))
    assert {(row["basis"], row["value"]) for row in after} == {
        ("fnguide", Decimal(300)),
        ("CFS", Decimal("1.23")),
    }
    assert fnguide_metrics(after, D2, None)["op_income"] == Decimal("1.23")


def _dart_annual_eps(code, clock, receipt, amounts, currency="KRW"):
    current, prior, earlier = amounts
    return dart_page(
        code,
        2088,
        "11011",
        "CFS",
        [
            {
                "rcept_no": receipt,
                "sj_div": "IS",
                "account_id": "ifrs-full_BasicEarningsLossPerShare",
                "account_nm": "EPS",
                "currency": currency,
                "thstrm_amount": current,
                "frmtrm_amount": prior,
                "bfefrmtrm_amount": earlier,
            }
        ],
        clock,
    )


@pytest.mark.parametrize(
    ("amended_amount", "original_seen_later", "expected"),
    [(None, False, None), ("75", True, Decimal(75))],
    ids=["missing-current-period", "amendment-before-original-observation"],
)
async def test_opendart_eps_reader_preserves_the_winning_period(
    db_session, amended_amount, original_seen_later, expected
):
    code = _symbol()
    clock = await _clock(db_session)
    filings = [(D1, "20890104000002", amended_amount)]
    if original_seen_later:
        filings.append((D2, "20890103000001", "200"))
    for observed_date, receipt, amount in filings:
        page = _dart_annual_eps(code, clock, receipt, (amount, "150", "100"))
        await FinancialDataWriter(db_session, source="opendart").write_page(
            replace(page, observed_date=observed_date)
        )
    await db_session.commit()
    rows = await db_session.execute(
        _facts_sql("r.account_name = 'EPS'", committed=False),
        {"day": D2, "symbols": [code], "cutoff": await _clock(db_session)},
    )
    assert {row["period_end"]: row["value"] for row in rows.mappings()} == {
        date(2086, 12, 31): Decimal(100),
        date(2087, 12, 31): Decimal(150),
        PERIOD: expected,
    }


@pytest.mark.parametrize(
    (
        "original_currency",
        "amended_currency",
        "amended_amounts",
        "before_growth",
        "after_growth",
    ),
    [
        ("USD", "KRW", ("150", "100", "50"), None, Decimal(50)),
        ("KRW", "USD", ("150", "100", "50"), Decimal(50), None),
        ("KRW", None, ("-", "-", "-"), Decimal(50), None),
    ],
    ids=["amended-to-krw", "amended-away-from-krw", "all-missing-amendment"],
)
async def test_opendart_eps_reader_uses_the_amended_observation_at_its_cutoff(
    db_session,
    original_currency,
    amended_currency,
    amended_amounts,
    before_growth,
    after_growth,
):
    code = _symbol()
    writer = FinancialDataWriter(db_session, source="opendart")
    original = _dart_annual_eps(
        code,
        await _clock(db_session),
        "20890103000001",
        ("150", "100", "50"),
        original_currency,
    )
    await writer.write_page(replace(original, observed_date=D1))
    await db_session.commit()
    before = await _clock(db_session)
    amended = _dart_annual_eps(
        code,
        before + timedelta(minutes=1),
        "20890104000002",
        amended_amounts,
        amended_currency,
    )
    await writer.write_page(replace(amended, observed_date=D2))
    await db_session.commit()

    async def read(cutoff):
        result = await db_session.execute(
            _facts_sql("r.account_name = 'EPS'", committed=False),
            {"day": D2, "symbols": [code], "cutoff": cutoff},
        )
        return list(result.mappings())

    assert (
        fnguide_metrics(await read(before), D2, None).get("eps_growth") == before_growth
    )
    rows = await read(before + timedelta(minutes=2))
    assert len(rows) == 3
    assert fnguide_metrics(rows, D2, None).get("eps_growth") == after_growth
    if after_growth is None:
        assert all(row["value"] is None for row in rows)


async def test_consensus_uses_normalized_fnguide_before_cutoff_and_never_compares_across_providers(
    db_session,
):
    code = _symbol()
    await _write(db_session, code, "Consensus", pages.consensus_page(code), D1)
    before = await _clock(db_session)
    old = await read_latest_consensus(db_session, code, through=D2, cutoff=before)
    assert old is not None
    assert old["observed_date"] == D1.isoformat()
    parsed = replace(
        await _page(db_session, code, D2, [], fetched_at=before + timedelta(minutes=1)),
        page="Consensus",
        source_url="https://m.stock.naver.com",
        estimates=[
            EstimateFact(
                "목표주가", "current", None, Decimal(314159), None, "KRW", None
            )
        ],
    )
    await FinancialDataWriter(db_session, source="naver").write_page(parsed)
    await db_session.commit()
    assert (
        await read_latest_consensus(db_session, code, through=D2, cutoff=before) == old
    )
    new = await read_latest_consensus(
        db_session, code, through=D2, cutoff=before + timedelta(minutes=2)
    )
    assert new["observed_date"] == D2.isoformat()
    assert new["revision"]["목표주가"]["current"]["value"] == "314159"
    assert new["revision"]["목표주가"]["vs_previous_day"] is None
