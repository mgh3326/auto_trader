"""Parsing and boundary contracts for the KOFIA FreeSIS collector (hk 8200)."""

from __future__ import annotations

import ast
from collections import deque
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from app.services.kofia_freesis.parse import (
    REASON_NOT_PROVIDED,
    REASON_PROVIDER_NULL,
    REASON_UNPARSABLE,
    ResponseShapeError,
    decode_body,
    parse_number,
    parse_rows,
)
from app.services.kofia_freesis.series import (
    ALL_SERIES,
    CREDIT_BALANCE,
    MARKET_FUNDS,
    SECURITIES_LENDING,
)

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "kofia_freesis"
RECEIVED = datetime(2030, 1, 5, 1, 2, 3, tzinfo=UTC)


def _parse(spec, name: str):
    payload = decode_body((FIXTURES / name).read_bytes())
    return parse_rows(spec, payload, received_at=RECEIVED)


def test_market_funds_rows_are_exact_decimals_with_provider_dates() -> None:
    parsed = _parse(MARKET_FUNDS, "market_funds.json")
    assert [r["trade_date"] for r in parsed.rows] == [
        date(2030, 1, 4),
        date(2030, 1, 3),
        date(2030, 1, 2),
    ]
    first = parsed.rows[0]
    assert first["investor_deposit_krw"] == Decimal("50000000000001")
    assert first["forced_liquidation_ratio_pct"] == Decimal("0.3")
    assert parsed.rows[1]["forced_liquidation_ratio_pct"] == Decimal("53.2")
    assert first["first_received_at"] == RECEIVED
    assert first["source"] == "kofia_freesis"
    assert first["null_reasons"] == {}
    assert not parsed.null_cells


def test_a_provider_zero_stays_zero_and_has_no_reason() -> None:
    row = _parse(MARKET_FUNDS, "market_funds.json").rows[2]
    assert row["forced_liquidation_krw"] == Decimal(0)
    assert row["forced_liquidation_ratio_pct"] == Decimal(0)
    assert row["null_reasons"] == {}


def test_credit_balance_maps_every_column_and_skips_rows_before_the_start() -> None:
    parsed = _parse(CREDIT_BALANCE, "credit_balance.json")
    assert parsed.before_history_start_skipped == 1
    assert [r["trade_date"] for r in parsed.rows] == [
        date(2030, 1, 3),
        date(2030, 1, 2),
    ]
    row = parsed.rows[0]
    assert row["margin_loan_total_krw"] == Decimal("30000000000000")
    assert row["margin_loan_kospi_krw"] + row["margin_loan_kosdaq_krw"] == Decimal(
        "30000000000000"
    )
    assert row["stock_loan_total_krw"] == Decimal("30000000000")
    assert row["subscription_loan_krw"] == Decimal(0)
    assert row["securities_collateral_loan_krw"] == Decimal("29000000000000")


def test_securities_lending_skips_summary_rows_and_requires_market_wide_scope() -> None:
    parsed = _parse(SECURITIES_LENDING, "securities_lending.json")
    assert parsed.summary_rows_skipped == 2
    assert [r["trade_date"] for r in parsed.rows] == [
        date(2030, 1, 4),
        date(2030, 1, 3),
    ]
    assert parsed.rows[0]["balance_amount_krw"] == Decimal("140000000000000")
    payload = decode_body(
        '{"ds1":[{"TMPV1":"20300104","TMPV2":"005930","TMPV3":1,"TMPV4":1,'
        '"TMPV5":1,"TMPV6":1}]}'
    )
    narrowed = parse_rows(SECURITIES_LENDING, payload, received_at=RECEIVED)
    assert narrowed.rows == []
    assert narrowed.rejected == {"scope_not_market_wide": 1}


def test_unusable_cells_become_null_with_a_closed_reason() -> None:
    parsed = _parse(MARKET_FUNDS, "mixed_cells.json")
    odd, short = parsed.rows
    assert odd["investor_deposit_krw"] is None
    assert odd["derivatives_deposit_krw"] is None
    assert odd["rp_balance_krw"] is None
    assert odd["unsettled_receivable_krw"] is None
    assert odd["forced_liquidation_krw"] == Decimal(0)
    assert odd["forced_liquidation_ratio_pct"] == Decimal("7.25")
    assert odd["null_reasons"] == {
        "investor_deposit_krw": REASON_PROVIDER_NULL,
        "derivatives_deposit_krw": REASON_UNPARSABLE,
        "rp_balance_krw": REASON_UNPARSABLE,
        "unsettled_receivable_krw": REASON_UNPARSABLE,
    }
    # a key the provider did not send at all
    assert short["forced_liquidation_ratio_pct"] is None
    assert short["null_reasons"] == {
        "forced_liquidation_ratio_pct": REASON_NOT_PROVIDED
    }
    assert parsed.null_cells == {
        REASON_PROVIDER_NULL: 1,
        REASON_UNPARSABLE: 3,
        REASON_NOT_PROVIDED: 1,
    }


def test_a_provider_zero_before_the_documented_coverage_start_is_unknown() -> None:
    payload = decode_body(
        '{"ds1":[{"TMPV1":"20060413","TMPV2":5,"TMPV6":0,"TMPV7":0},'
        '{"TMPV1":"20060414","TMPV2":5,"TMPV6":0,"TMPV7":0.0},'
        '{"TMPV1":"20060412","TMPV2":5,"TMPV6":9,"TMPV7":0}]}'
    )
    before, start, odd = parse_rows(MARKET_FUNDS, payload, received_at=RECEIVED).rows
    assert before["forced_liquidation_krw"] is None
    assert before["forced_liquidation_ratio_pct"] is None
    assert (
        before["null_reasons"]["forced_liquidation_krw"] == "before_provider_coverage"
    )
    assert before["investor_deposit_krw"] == Decimal(5)
    # on the start date a zero is a real zero
    assert start["forced_liquidation_krw"] == Decimal(0)
    assert "forced_liquidation_krw" not in start["null_reasons"]
    # a non-zero value before the start is data, not a placeholder
    assert odd["forced_liquidation_krw"] == Decimal(9)
    assert odd["forced_liquidation_ratio_pct"] is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, (Decimal(0), None)),
        (Decimal("0.1"), (Decimal("0.1"), None)),
        (" 12 ", (Decimal(12), None)),
        (None, (None, REASON_PROVIDER_NULL)),
        (True, (None, REASON_UNPARSABLE)),
        ("", (None, REASON_UNPARSABLE)),
        ("NaN", (None, REASON_UNPARSABLE)),
        ("Infinity", (None, REASON_UNPARSABLE)),
        ([], (None, REASON_UNPARSABLE)),
    ],
)
def test_parse_number(value, expected) -> None:
    assert parse_number(value) == expected


def test_bad_dates_and_duplicates_are_rejected_not_stored() -> None:
    payload = decode_body(
        '{"ds1":["x",{"TMPV1":"2030-01-02"},{"TMPV1":"20301340"},'
        '{"TMPV1":"20300102","TMPV2":1},{"TMPV1":"20300102","TMPV2":2}]}'
    )
    parsed = parse_rows(MARKET_FUNDS, payload, received_at=RECEIVED)
    assert len(parsed.rows) == 1
    assert parsed.rows[0]["investor_deposit_krw"] == Decimal(1)
    assert parsed.rejected == {
        "row_not_object": 1,
        "bad_date": 2,
        "duplicate_date": 1,
    }


def test_floats_are_decoded_as_exact_decimals() -> None:
    payload = decode_body('{"ds1":[{"TMPV1":"20300102","TMPV7":0.30000000000000004}]}')
    value = payload["ds1"][0]["TMPV7"]
    assert isinstance(value, Decimal)
    assert str(value) == "0.30000000000000004"


@pytest.mark.parametrize(
    "body",
    ["", "not json", "[]", '{"ds1":null}', '{"other":[]}', '{"ds1":[NaN]}'],
)
def test_malformed_bodies_raise_a_shape_error(body: str) -> None:
    with pytest.raises(ResponseShapeError):
        decode_body(body)


def test_series_columns_match_the_models() -> None:
    from app.models.kofia_freesis import (
        KofiaCreditBalanceDaily,
        KofiaMarketFundsDaily,
        KofiaSecuritiesLendingDaily,
    )

    models = {
        "market_funds": KofiaMarketFundsDaily,
        "credit_balance": KofiaCreditBalanceDaily,
        "securities_lending": KofiaSecuritiesLendingDaily,
    }
    assert set(models) == set(ALL_SERIES)
    common = {"trade_date", "null_reasons", "source", "first_received_at"}
    for name, spec in ALL_SERIES.items():
        model = models[name]
        assert model.__tablename__ == spec.table
        fields = [c.field for c in spec.columns]
        keys = [c.key for c in spec.columns]
        assert len(set(fields)) == len(fields) and len(set(keys)) == len(keys)
        assert {c.name for c in model.__table__.columns} == common | set(fields)


FORBIDDEN_PREFIXES = (
    "app.services.brokers",
    "app.services.order",
    "app.services.execution",
    "app.services.approval",
    "app.services.mandate",
    "app.services.strategy_sleeves",
    "app.services.order_proposals",
    "app.mcp_server",
    "app.routers",
    "app.tasks",
    "app.flows",
)
ENTRY_MODULES = (
    "app.services.kofia_freesis.client",
    "app.services.kofia_freesis.collector",
    "app.services.kofia_freesis.parse",
    "app.services.kofia_freesis.series",
    "app.services.kofia_freesis.store",
    "app.models.kofia_freesis",
    "scripts.collect_kofia_freesis",
)


def _module_file(name: str) -> Path | None:
    parts = name.split(".")
    for candidate in (
        REPO.joinpath(*parts).with_suffix(".py"),
        REPO.joinpath(*parts, "__init__.py"),
    ):
        if candidate.is_file():
            return candidate
    return None


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.add(node.module)
            found.update(f"{node.module}.{alias.name}" for alias in node.names)
    return {n for n in found if n.split(".")[0] in {"app", "scripts"}}


def test_collector_reaches_no_broker_order_approval_or_scheduler_module() -> None:
    seen: set[str] = set()
    queue = deque(ENTRY_MODULES)
    while queue:
        name = queue.popleft()
        if name in seen:
            continue
        seen.add(name)
        # Leaf packages and shared infrastructure are not traversed.
        if name in {"app.models", "app.services", "app.core"} or name.startswith(
            ("app.core.", "app.models.base")
        ):
            continue
        path = _module_file(name)
        if path is not None:
            queue.extend(_imports(path))
    hits = sorted(
        n
        for n in seen
        if any(n == p or n.startswith(p + ".") for p in FORBIDDEN_PREFIXES)
    )
    assert hits == []
