"""hk 8495: conditions input, read-only snapshot and the report shape."""

import ast
import asyncio
import json
import subprocess
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from app.services.upbit_addon_arm_retro import reader, report

from ._series import T0, at, bar, series

ROOT = Path(__file__).resolve().parents[3]
EXAMPLE = ROOT / "docs/research/8495-upbit-addon-conditions-2026-12-05.json"
DECIDED = datetime.fromisoformat("2026-12-05T19:07:00+09:00")


def example() -> dict:
    return json.loads(EXAMPLE.read_text(encoding="utf-8"))


def conditions(**changes) -> report.Conditions:
    return report.Conditions.model_validate_json(json.dumps(example() | changes))


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def mappings(self):
        return self

    def all(self):
        return self._rows


class FakeSession:
    """Records every statement and answers the bar read with ``rows``."""

    def __init__(self, rows=()):
        self.rows = list(rows)
        self.statements: list[str] = []
        self.params: list[dict] = []

    def in_transaction(self):
        return False

    @asynccontextmanager
    async def begin(self):
        yield

    async def execute(self, statement, params=None):
        sql = str(statement)
        self.statements.append(sql)
        self.params.append(params or {})
        return _Result(self.rows if "crypto_candles_1m" in sql else [])

    async def scalars(self, statement):
        self.statements.append(str(statement.compile(dialect=postgresql.dialect())))
        return _Result([])


def _row(symbol, item):
    return {
        "symbol": symbol,
        "start": item.start,
        "received_at": item.received_at,
        "open": item.open,
        "high": item.high,
        "low": item.low,
        "close": item.close,
    }


def test_the_example_conditions_load_with_the_frozen_table():
    loaded = report.Conditions.model_validate_json(EXAMPLE.read_text("utf-8"))

    assert tuple(loaded.coins) == report.SYMBOLS
    assert loaded.decided_at == DECIDED
    sol = loaded.plan("KRW-SOL")
    assert (str(sol.recovery_line), str(sol.hold_off_line)) == ("78700", "77800")
    assert loaded.plan("KRW-BTC").hold_off_line is None


@pytest.mark.parametrize(
    "mutate",
    [
        lambda data: data["coins"].pop("KRW-BTC"),
        lambda data: data["coins"]["KRW-ETH"].update(amount_krw=100000),
        lambda data: data["coins"]["KRW-ETH"].update(day_low="0"),
        lambda data: data["coins"]["KRW-ETH"].update(unknown="1"),
        lambda data: data["coins"]["KRW-ETH"].update(
            first_zone={"low": "2", "high": "1"}
        ),
        lambda data: data.update(decided_at="2026-12-05T19:07:00"),
    ],
)
def test_conditions_are_refused_when_not_exact(mutate):
    data = example()
    mutate(data)

    with pytest.raises(ValidationError):
        report.Conditions.model_validate_json(json.dumps(data))


@pytest.mark.parametrize(
    ("start", "end", "message"),
    [
        (DECIDED - timedelta(minutes=1), DECIDED, "decided_at"),
        (DECIDED, DECIDED, "before --to"),
        (DECIDED.replace(tzinfo=None), DECIDED, "offset"),
    ],
)
def test_a_window_the_conditions_cannot_answer_is_refused(start, end, message):
    with pytest.raises(ValueError, match=message):
        conditions().window(start, end, DECIDED)


def _read(rows):
    db = FakeSession(rows)
    loaded = conditions(decided_at=T0.isoformat())
    view = loaded.window(at(0), at(30), at(3000))
    return db, asyncio.run(report.read_report(db, loaded, view))


def _sol(result):
    return next(c for c in result["coins"] if c["symbol"] == "KRW-SOL")["arms"]


def test_the_read_is_selects_inside_a_read_only_snapshot():
    db, _ = _read([])

    first, timeout, *queries = db.statements
    assert "REPEATABLE READ READ ONLY" in first
    assert "statement_timeout" in timeout
    assert len(queries) == 2
    for sql in queries:
        assert sql.lstrip().lower().startswith("select"), sql
    assert "greatest(c.ingested_at" in queries[0]
    assert "<= :evaluated_at" in queries[0]
    assert "quarantined_at IS NULL" in queries[1]
    assert db.params[2]["start"] == T0
    assert db.params[2]["end"] == at(30) + timedelta(hours=24)


def test_a_late_received_bar_read_from_storage_is_ignored():
    touch = {"m5": bar(5, 78200)}
    on_time = [
        _row("KRW-SOL", b) for b in series(range(0, 30), 79000, **touch).values()
    ]
    late = [
        _row("KRW-SOL", b)
        for b in series(
            range(0, 30), 79000, m5=bar(5, 78200, receipt=timedelta(hours=1))
        ).values()
    ]

    assert _sol(_read(on_time)[1])["price_touch"]["outcome"] == "virtual_fill"
    ignored = _sol(_read(late)[1])["price_touch"]
    assert ignored["outcome"] == "data_missing"
    assert ignored["fill_price"] is None


def test_the_report_keeps_unknowns_null_with_reasons():
    _, result = _read([])

    assert result["real_fills"] == {"state": "none", "rows": []}
    assert [c["symbol"] for c in result["coins"]] == list(report.SYMBOLS)
    arms = _sol(result)
    assert arms["price_touch"]["outcome"] == "data_missing"
    assert arms["recovery_retest"]["outcome"] == "data_missing"
    assert arms["cash"]["reason"] == "cash_arm_no_buy"
    for arm in arms.values():
        assert arm["fill_price"] is None
        assert arm["return_24h"] == {
            "value": None,
            "pnl_krw": None,
            "reason": "no_fill",
        }
    json.dumps(result)


def test_ledger_fills_are_listed_as_real_fills():
    fill = reader.RealFill(
        ledger_id=7,
        symbol="KRW-SOL",
        side="buy",
        filled_at=datetime(2026, 12, 5, 11, tzinfo=UTC),
        quantity=Decimal("1.5"),
        price=Decimal("78100"),
        notional_krw=Decimal("117150"),
        fee_krw=None,
        source="reconciler",
    )
    loaded = conditions(decided_at=T0.isoformat())

    result = report.build_report(
        loaded, loaded.window(at(0), at(30), at(40)), {}, [fill]
    )

    assert result["real_fills"]["state"] == "present"
    (row,) = result["real_fills"]["rows"]
    assert (row["outcome"], row["quantity"], row["fee_krw"]) == (
        "real_fill",
        "1.5",
        None,
    )
    assert row["fee_missing_reason"] == "not_provided"
    # A ledger fill is never attributed to an arm.
    outcomes = {arm["outcome"] for c in result["coins"] for arm in c["arms"].values()}
    assert "real_fill" not in outcomes


def test_the_import_closure_reaches_no_broker_or_mcp_surface():
    # app.models loads the order-proposal models, so only brokers, MCP and the
    # order execution paths are ruled out of the closure.
    code = (
        "import sys, scripts.upbit_addon_arm_retro, "
        "app.services.upbit_addon_arm_retro.report\n"
        "bad = [m for m in sys.modules if m.startswith(("
        "'app.services.brokers', 'app.mcp_server', "
        "'app.services.order_proposals.service', "
        "'app.services.execution_intent_gateway'))]\n"
        "assert not bad, bad\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr


def test_the_package_itself_names_no_order_or_broker_module():
    sources = [
        *(ROOT / "app/services/upbit_addon_arm_retro").glob("*.py"),
        ROOT / "scripts/upbit_addon_arm_retro.py",
    ]
    imported: set[str] = set()
    for path in sources:
        for node in ast.walk(ast.parse(path.read_text("utf-8"))):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.update(f"{node.module}.{a.name}" for a in node.names)
    forbidden = (
        "app.services.brokers",
        "app.services.order",
        "app.services.execution_intent",
        "app.services.level_plans",
        "app.services.candidate_scoring",
        "app.mcp_server",
    )
    assert imported
    assert not [name for name in imported if name.startswith(forbidden)]
    text = "".join(path.read_text("utf-8") for path in sources)
    for token in (".commit(", ".add(", "insert(", "delete("):
        assert token not in text, token
