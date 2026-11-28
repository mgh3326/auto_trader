"""hk 7195: Alpaca paper ledger keeps 9-decimal crypto quantities exactly (pure).

Alpaca crypto quantities carry 9 decimals. The quantity and price columns were
``Numeric(20, 8)``, so a 0.000698249 BTC fill was stored as 0.00069825. These
tests pin the widened scale, the migration shape, and an exact (Decimal, no
float) write through the service. The DB round trip lives in
``test_alpaca_paper_ledger_qty_precision_db.py`` (CI).
"""

from __future__ import annotations

import importlib.util
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import Numeric

from app.models.review import AlpacaPaperOrderLedger

REPO = Path(__file__).parents[2]
MIGRATION_PATH = REPO / "alembic/versions/20261129_hk7195_alpaca_qty_scale.py"
WIDENED = (
    "requested_qty",
    "requested_price",
    "filled_qty",
    "filled_avg_price",
    "qty_delta",
)


def _load_migration():
    spec = importlib.util.spec_from_file_location("hk7195_alpaca_qty", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Recorder:
    """Stands in for ``alembic.op``: records ``execute`` and ``alter_column``."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def alter_column(self, table: str, column: str, **kwargs: Any) -> None:
        self.calls.append(("alter", {"table": table, "column": column, **kwargs}))

    def execute(self, sql: Any) -> None:
        self.calls.append(("execute", str(sql)))

    @property
    def alters(self) -> list[dict[str, Any]]:
        return [payload for kind, payload in self.calls if kind == "alter"]

    @property
    def executed(self) -> list[str]:
        return [payload for kind, payload in self.calls if kind == "execute"]


# ---------------------------------------------------------------------------
# ORM model scale
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("column", WIDENED)
def test_widened_column_is_numeric_38_18(column: str) -> None:
    col_type = AlpacaPaperOrderLedger.__table__.c[column].type
    assert isinstance(col_type, Numeric)
    assert (col_type.precision, col_type.scale) == (38, 18)


@pytest.mark.unit
def test_requested_notional_is_not_widened() -> None:
    # Money, not a quantity or price. Deliberately out of scope for hk 7195.
    col_type = AlpacaPaperOrderLedger.__table__.c["requested_notional"].type
    assert (col_type.precision, col_type.scale) == (20, 4)


# ---------------------------------------------------------------------------
# Migration shape
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_migration_revision_chain() -> None:
    module = _load_migration()
    assert module.revision == "20261129_hk7195_alpaca_qty"
    assert module.down_revision == "20261128_hk7119_loss_freeze"


@pytest.mark.unit
def test_upgrade_widens_exactly_the_quantity_and_price_columns(monkeypatch) -> None:
    module = _load_migration()
    recorder = _Recorder()
    monkeypatch.setattr(module, "op", recorder)

    module.upgrade()

    assert [a["column"] for a in recorder.alters] == list(WIDENED)
    for alter in recorder.alters:
        assert alter["table"] == "alpaca_paper_order_ledger"
        assert alter["schema"] == "review"
        assert alter["existing_type"].precision == 20
        assert alter["existing_type"].scale == 8
        assert alter["type_"].precision == 38
        assert alter["type_"].scale == 18


@pytest.mark.unit
def test_downgrade_guards_before_any_column_is_narrowed(monkeypatch) -> None:
    module = _load_migration()
    recorder = _Recorder()
    monkeypatch.setattr(module, "op", recorder)

    module.downgrade()

    # The guard is the first call: a refused downgrade aborts before narrowing.
    assert recorder.calls[0][0] == "execute"
    guard = recorder.executed[0]
    assert "RAISE EXCEPTION USING MESSAGE" in guard
    for column in WIDENED:
        assert f"round({column}, 8)" in guard
        assert f"abs({column}) >= 1000000000000" in guard
    assert [c[0] for c in recorder.calls[1:]] == ["alter"] * len(WIDENED)


@pytest.mark.unit
def test_downgrade_narrows_back_to_numeric_20_8(monkeypatch) -> None:
    module = _load_migration()
    recorder = _Recorder()
    monkeypatch.setattr(module, "op", recorder)

    module.downgrade()

    assert [a["column"] for a in recorder.alters] == list(WIDENED)
    for alter in recorder.alters:
        assert alter["existing_type"].precision == 38
        assert alter["existing_type"].scale == 18
        assert alter["type_"].precision == 20
        assert alter["type_"].scale == 8


@pytest.mark.unit
def test_migration_carries_the_expand_contract_marker_above_each_contract_op() -> None:
    lines = MIGRATION_PATH.read_text().splitlines()
    marker = "# expand-contract: contract-step 7195"
    for index, line in enumerate(lines):
        if line.lstrip().startswith(("op.alter_column(", "op.execute(")):
            assert lines[index - 1].strip() == marker, (index + 1, lines[index - 1])


# ---------------------------------------------------------------------------
# Service write stays exact (no float on the ledger path)
# ---------------------------------------------------------------------------


def _db_with_row(row: Any) -> AsyncMock:
    db = AsyncMock()

    class _Result:
        def scalar_one_or_none(self):
            return row

    db.execute = AsyncMock(return_value=_Result())
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    return db


def _execution_row() -> AlpacaPaperOrderLedger:
    # A transient ORM instance: every column not set here reads as None, which
    # is what record_submit sees for a fresh claim row.
    return AlpacaPaperOrderLedger(
        id=1,
        client_order_id="hk7195-coid",
        lifecycle_correlation_id="hk7195-coid",
        record_kind="execution",
        broker="alpaca",
        account_mode="alpaca_paper_crypto",
        lifecycle_state="submitted",
        execution_symbol="BTC/USD",
        execution_venue="alpaca_paper_crypto",
        instrument_type="crypto",
        side="sell",
        order_type="limit",
        currency="USD",
    )


def _compiled_params(db: AsyncMock) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for call in db.execute.call_args_list:
        stmt = call.args[0]
        try:
            out.append(stmt.compile().params)
        except Exception:  # pragma: no cover - non-DML calls
            continue
    return out


@pytest.mark.unit
@pytest.mark.asyncio
async def test_record_submit_hands_the_broker_decimal_to_the_writer_exactly() -> None:
    """The nine-decimal broker fill reaches the ON CONFLICT write as a Decimal.

    Regression for hk 7195: a float (or a Numeric(20, 8) column) would turn
    0.000698249 into 0.00069825. Here the writer input must equal the exact
    broker string, and must not be a float.
    """
    from app.services.alpaca_paper_ledger_service import AlpacaPaperLedgerService

    db = _db_with_row(_execution_row())
    svc = AlpacaPaperLedgerService(db)

    await svc.record_submit(
        "hk7195-coid",
        {
            "id": "broker-order-1",
            "status": "filled",
            "filled_qty": "0.000698249",
            "filled_avg_price": "65000.123456789",
        },
    )

    params = [p for p in _compiled_params(db) if "filled_qty" in p]
    assert params, "record_submit did not write filled_qty"
    written = params[-1]
    assert written["filled_qty"] == Decimal("0.000698249")
    assert written["filled_avg_price"] == Decimal("65000.123456789")
    assert not isinstance(written["filled_qty"], float)
    assert not isinstance(written["filled_avg_price"], float)


@pytest.mark.unit
def test_nine_decimal_open_fill_is_anomaly_without_float() -> None:
    from app.services.alpaca_paper_ledger_service import (
        LIFECYCLE_ANOMALY,
        LIFECYCLE_SUBMITTED,
        _derive_lifecycle_state,
    )

    # A 1e-9 fill on an open order is still a fill: the decimal comparison
    # must not round it to zero.
    assert _derive_lifecycle_state("new", Decimal("0.000000001")) == LIFECYCLE_ANOMALY
    assert _derive_lifecycle_state("new", Decimal("0")) == LIFECYCLE_SUBMITTED
    assert _derive_lifecycle_state("new", "0.000000001") == LIFECYCLE_ANOMALY
    assert _derive_lifecycle_state("new", "not-a-number") == LIFECYCLE_SUBMITTED
