"""hk 6508: read model — revision math and the latest-consensus shape (pure)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from app.services.fnguide_consensus.query import (
    PreviousDay,
    SnapshotMeta,
    ValueMeta,
    build_consensus_view,
)
from tests.services.fnguide_consensus._helpers import FETCHED, OBSERVED, parse_fixture

pytestmark = pytest.mark.unit


def _meta(
    symbol: str, status: str = "parsed", reason: str | None = None
) -> SnapshotMeta:
    return SnapshotMeta(
        symbol=symbol,
        observed_date=OBSERVED,
        fetched_at=FETCHED,
        source_url=f"https://wcomp.fnguide.com/CompanyInfo/Consensus?cmp_cd={symbol}",
        company_name=None,
        status=status,
        reason=reason,
    )


def _consensus_values(symbol: str) -> list[ValueMeta]:
    parsed = parse_fixture(f"{symbol}_consensus.html", symbol=symbol)
    return [
        ValueMeta(
            item_name=v.item_name,
            unit=v.unit,
            digit=v.digit,
            column_key=v.column_key,
            column_label=v.column_label,
            value_text=v.value_text,
            value_reason=v.value_reason,
        )
        for v in parsed.values
        if v.section == "consensus"
    ]


def _target(view: dict, item: str) -> dict:
    return view["revision"][item]


def test_target_price_revision_against_each_earlier_column() -> None:
    view = build_consensus_view(_meta("724900"), _consensus_values("724900"), None)

    target = _target(view, "목표주가")
    assert target["current"]["value"] == "12345.67"
    by_key = {entry["column_key"]: entry for entry in target["vs_earlier"]}
    assert set(by_key) == {"VAL2", "VAL3", "VAL4", "VAL5"}
    assert by_key["VAL2"]["earlier_value"] == "12000.00"
    assert by_key["VAL2"]["delta"] == "345.67"
    assert by_key["VAL2"]["column_label"] == "1개월전"
    assert by_key["VAL2"]["delta_pct"] is not None
    assert by_key["VAL2"]["delta_pct"].startswith("2.8")
    assert target["vs_previous_day"] is None


def test_previous_stored_day_is_compared_and_its_date_is_shown() -> None:
    previous = PreviousDay(
        observed_date=date(2026, 11, 24),
        values=[
            ValueMeta("목표주가", "(원)", 0, "VAL1", "당기순이익", "400000.00", None),
            ValueMeta("EPS", "(원)", 0, "VAL1", "당기순이익", None, "missing"),
        ],
    )
    view = build_consensus_view(_meta("724900"), _consensus_values("724900"), previous)

    prev = _target(view, "목표주가")["vs_previous_day"]
    assert prev["observed_date"] == "2026-11-24"
    assert prev["value"] == "400000.00"
    assert prev["delta"] == "-387654.33"

    eps_prev = _target(view, "EPS")["vs_previous_day"]
    assert eps_prev["delta"] is None
    assert eps_prev["reason"] == "missing"
    assert _target(view, "EPS")["current"]["value"] == "1250.00"


def test_zero_base_gives_no_percentage_with_a_reason() -> None:
    values = [
        ValueMeta("목표주가", None, 0, "VAL1", "now", "100.00", None),
        ValueMeta("목표주가", None, 0, "VAL2", "1개월전", "0", None),
    ]
    view = build_consensus_view(_meta("000001"), values, None)
    entry = _target(view, "목표주가")["vs_earlier"][0]
    assert entry["delta"] == "100.00"
    assert entry["delta_pct"] is None


def test_missing_current_value_is_not_treated_as_zero() -> None:
    values = [
        ValueMeta("목표주가", None, 0, "VAL1", "now", None, "missing"),
        ValueMeta("목표주가", None, 0, "VAL2", "1개월전", "12000.00", None),
    ]
    view = build_consensus_view(_meta("000001"), values, None)
    target = _target(view, "목표주가")
    assert target["current"]["value"] is None
    assert target["vs_earlier"][0]["reason"] == "current_missing"
    assert target["vs_earlier"][0]["delta"] is None


def test_no_consensus_values_yields_a_reason_and_no_revision() -> None:
    view = build_consensus_view(
        _meta("724902", status="parsed", reason="all_consensus_values_null"),
        _consensus_values("724902"),
        None,
    )
    assert view["reason"] == "all_consensus_values_null"
    assert view["items"] == []
    assert view["revision"] == {}


@pytest.mark.asyncio
async def test_fundamentals_lists_every_stored_figure_with_page_dates(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.services.fnguide_consensus import query

    consensus = {"revision": {"EPS": {"current": {"value": "12.50"}}}}
    read_consensus = AsyncMock(return_value=consensus)
    monkeypatch.setattr(query, "read_latest_consensus", read_consensus)

    def observation(observed_date):
        return SimpleNamespace(
            observed_date=observed_date,
            fetched_at=FETCHED,
            source_url="https://wcomp.fnguide.com",
            company_name=None,
            status="parsed",
            reason=None,
        )

    def fact(category, name, value, reason=None, line_seq=None):
        return SimpleNamespace(
            category=category,
            account_name=name,
            account_code="",
            account_group="3",
            qualifier="",
            period_end=date(2024, 12, 31),
            period_scope="annual",
            period_label="2024/12",
            unit="(원)",
            digit=0,
            value=value,
            value_reason=reason,
            revision_seq=2,
            line_seq=line_seq,
        )

    older = date(2026, 11, 20)
    session = SimpleNamespace(
        execute=AsyncMock(
            side_effect=[
                SimpleNamespace(scalar_one_or_none=lambda: observation(OBSERVED)),
                SimpleNamespace(scalar_one_or_none=lambda: observation(older)),
            ]
        )
    )
    as_of: list[tuple[tuple[str, ...], date]] = []

    async def facts_as_of(_session, symbol, categories, observed_date):
        as_of.append((tuple(categories), observed_date))
        if "valuation_index" in categories:
            return [
                fact("valuation_index", "EPS", Decimal("12.50")),
                fact("price_range", "주가", Decimal("100")),
            ]
        return [fact("income", "영업이익", None, "missing")]

    monkeypatch.setattr(query, "_facts_as_of", facts_as_of)
    actual = await query.read_latest_fundamentals(session, "005930", OBSERVED)
    read_consensus.assert_awaited_once_with(session, "005930", through=OBSERVED)
    assert actual[0] == {"page": "Consensus", **consensus}
    assert [page["page"] for page in actual[1:]] == ["Invest", "Finance"]
    assert [page["observed_date"] for page in actual[1:]] == [
        "2026-11-25",
        "2026-11-20",
    ]
    # Every figure of the page is listed, including the ones no reader asks for.
    assert [(i["category"], i["account"]) for i in actual[1]["items"]] == [
        ("valuation_index", "EPS"),
        ("price_range", "주가"),
    ]
    assert actual[1]["items"][0] == {
        "category": "valuation_index",
        "account": "EPS",
        "account_code": "",
        "account_group": "3",
        "qualifier": "",
        "period_end": "2024-12-31",
        "period_scope": "annual",
        "period_label": "2024/12",
        "unit": "(원)",
        "digit": 0,
        "value": "12.50",
        "reason": None,
        "revision_seq": 2,
    }
    assert actual[2]["items"][0]["value"] is None
    assert actual[2]["items"][0]["reason"] == "missing"
    # Each page lists the facts as they stood on that page's own observation date.
    assert [d for _, d in as_of] == [OBSERVED, older]


@pytest.mark.asyncio
async def test_legacy_consensus_binds_child_transaction_to_snapshot():
    from types import SimpleNamespace

    from app.services.fnguide_consensus.query import _legacy_consensus

    class Rows(list):
        def all(self):
            return self

    class Reader:
        async def scalars(self, statement):
            query = str(statement)
            if "SELECT fnguide_snapshots." in query:
                return Rows([SimpleNamespace(id=1, **vars(_meta("724900")))])
            assert "fnguide_values.xmin = fnguide_snapshots.xmin" in query
            return Rows()

        async def scalar(self, statement):
            return None

    result = await _legacy_consensus(Reader(), "724900", OBSERVED, FETCHED)
    assert result["items"] == []


@pytest.mark.asyncio
async def test_target_specific_query_filters_pages_before_provider_selection():
    from app.services.fnguide_consensus.query import read_latest_consensus

    class Reader:
        async def scalar(self, statement):
            query = str(statement)
            assert "consensus_estimates.metric" in query
            assert "consensus_estimates.first_received_at" in query
            assert query.index("consensus_estimates.value") < query.index(
                "ORDER BY collection_observations"
            )
            return None

        async def scalars(self, statement):
            query = str(statement)
            assert "fnguide_values.item_name" in query
            assert "pg_xact_commit_timestamp(fnguide_values.xmin)" in query
            return type("Rows", (), {"all": lambda self: []})()

    assert (
        await read_latest_consensus(
            Reader(), "724900", through=OBSERVED, cutoff=FETCHED, require_target=True
        )
        is None
    )


def test_trimmed_consensus_can_use_independent_child_commit_time():
    from app.services.financial_data.legacy_visibility import legacy_cell_visible

    proof = legacy_cell_visible("v.xmin", "s.xmin", ":cutoff")
    assert "v.xmin = s.xmin OR (CASE" in proof
    assert "WHEN current_setting('track_commit_timestamp') = 'on'" in proof
    assert "pg_xact_commit_timestamp(v.xmin) END) < :cutoff" in proof
