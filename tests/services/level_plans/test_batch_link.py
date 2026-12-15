"""hk 9129 — the batch/run link the draft generator and E1 issuance verify."""

from __future__ import annotations

import pytest

from app.services.execution_intent_gateway import level_plan_source
from app.services.execution_intent_gateway.level_plan_issuer import (
    LevelPlanRefused,
    check_reduce_row,
    check_row,
)
from app.services.level_plans.batch_link import LINK_ERRORS, BatchFacts, link_error
from tests.services.execution_intent_gateway.level_plan_support import NOW, plan_row
from tests.services.execution_intent_gateway.reduce_support import reduce_row

pytestmark = pytest.mark.unit

RUN = "22222222-2222-2222-2222-222222222222"


def facts(**overrides) -> BatchFacts:
    values = {
        "batch_id": 7,
        "market": "kr_nxt",
        "batch_run_id": RUN,
        "account": None,
        "mismatched_rows": 0,
        "run_market": "kr",
    }
    values.update(overrides)
    return BatchFacts(**values)


@pytest.mark.parametrize(
    ("overrides", "kwargs", "code"),
    [
        ({}, {}, None),
        ({}, {"expected_run_id": RUN.upper()}, None),
        ({"market": "kr"}, {}, "batch_market_mismatch"),
        ({"account": "kis_mock"}, {}, "batch_not_live"),
        ({"batch_run_id": None}, {}, "batch_unscored"),
        (
            {},
            {"expected_run_id": "33333333-3333-3333-3333-333333333333"},
            "run_id_mismatch",
        ),
        ({"mismatched_rows": 1}, {}, "plan_rows_mismatch"),
        ({"run_market": None}, {}, "run_missing"),
        ({"run_market": "us"}, {}, "run_market_mismatch"),
    ],
)
def test_link_error(overrides, kwargs, code) -> None:
    assert link_error(facts(**overrides), plan_market="kr_nxt", **kwargs) == code
    assert code is None or code in LINK_ERRORS


def test_missing_batch_and_unmapped_market() -> None:
    assert link_error(None, plan_market="kr") == "batch_not_found"
    assert (
        link_error(facts(market="binance"), plan_market="binance") == "market_unmapped"
    )
    # a mock-account set is a scoring batch for E1
    assert (
        link_error(facts(account="kis_mock"), plan_market="kr_nxt", live_only=False)
        is None
    )


def _source_row(**overrides):
    row = {
        "scoring_run_id": RUN,
        "batch_id": 7,
        "market": "kr",
        "batch_market": "kr",
        "batch_run_id": RUN,
        "batch_account": None,
        "batch_mismatched_rows": 0,
        "batch_run_market": "kr",
    }
    row.update(overrides)
    return row


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({}, None),
        ({"batch_run_id": None}, "batch_unscored"),
        ({"batch_run_id": "33333333-3333-3333-3333-333333333333"}, "run_id_mismatch"),
        ({"batch_mismatched_rows": 2}, "plan_rows_mismatch"),
        ({"batch_run_market": None}, "run_missing"),
        ({"batch_account": "kis_mock"}, None),
    ],
)
def test_the_issuance_read_judges_the_link(overrides, code) -> None:
    assert level_plan_source._scoring_link_error(_source_row(**overrides)) == code


@pytest.mark.parametrize(
    "make, check", [(plan_row, check_row), (reduce_row, check_reduce_row)]
)
def test_e1_issues_nothing_on_a_broken_link(make, check) -> None:
    row = make(scoring_link_error="run_missing")
    with pytest.raises(LevelPlanRefused) as refused:
        check(row, now=NOW)
    assert refused.value.code == "scoring_run_missing"
    assert refused.value.detail == {"batch_link": "run_missing"}


def test_the_market_mapping_is_the_scoring_one() -> None:
    from app.services.level_plans import batch_link, scoring

    assert batch_link.SCORING_MARKET == scoring.SCORING_MARKET


@pytest.mark.asyncio
async def test_a_reused_intent_needs_its_own_first_row_linked() -> None:
    """The restated row is fine, but the intent it reuses binds the first row,
    whose batch no longer proves its run: nothing is returned."""
    from dataclasses import replace

    from tests.services.execution_intent_gateway.test_level_plan_issuer import (
        Harness,
    )

    harness = Harness(plan_row(plan_id=90001, plan_version=3))
    await harness.issue(plan_id=90001)
    harness.table.add(plan_id=90007, plan_version=3, batch_id=4207)
    first = harness.table.rows[90001]
    harness.table.rows[90001] = replace(first, scoring_link_error="run_missing")

    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue(plan_id=90007)
    assert refused.value.detail == {"batch_link": "run_missing"}
