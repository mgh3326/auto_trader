"""Unit tests for the KR short/lending/credit collector (hk 7288).

Fixtures are synthetic and shaped like the official Toss OpenAPI examples; they are
not provider captures. No network, no database.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from app.services.brokers.toss.dto import (
    TossTradingTrendPage,
    parse_credit_trades_page,
    parse_securities_lending_page,
    parse_short_selling_page,
)
from app.services.kr_short_credit.collector import collect
from app.services.kr_short_credit.fetch import (
    STATUS_FAILED,
    STATUS_OK,
    STATUS_TRUNCATED,
    RequestPacer,
    TrendPaginationError,
    fetch_symbol,
)
from app.services.kr_short_credit.rows import (
    REASON_NOT_PROVIDED,
    REASON_PROVIDER_NULL,
    SymbolRows,
    build_symbol_rows,
)

pytestmark = pytest.mark.unit
REPO_ROOT = Path(__file__).resolve().parents[2]

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "kr_short_credit"
RECEIVED = datetime(2026, 11, 29, 10, 0, tzinfo=UTC)


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FakeView:
    """Serves parsed pages keyed by (endpoint, until) and records every call."""

    def __init__(self, pages: dict[tuple[str, str | None], object]) -> None:
        self._pages = pages
        self.calls: list[tuple[str, str | None, int]] = []

    def _serve(self, endpoint: str, count: int, until: date | None):
        key = (endpoint, until.isoformat() if until else None)
        self.calls.append((endpoint, key[1], count))
        page = self._pages[key]
        if isinstance(page, Exception):
            raise page
        return page

    async def short_selling(self, symbol, *, count, until):
        return self._serve("short_selling", count, until)

    async def securities_lending(self, symbol, *, count, until):
        return self._serve("securities_lending", count, until)

    async def credit_trades(self, symbol, *, count, until):
        return self._serve("credit_trades", count, until)


def _default_pages(overrides: dict | None = None) -> dict:
    pages = {
        ("short_selling", None): parse_short_selling_page(
            _load("short_selling_page1.json")
        ),
        ("securities_lending", None): parse_securities_lending_page(
            _load("securities_lending_page1.json")
        ),
        ("credit_trades", None): parse_credit_trades_page(
            _load("credit_trades_page1.json")
        ),
    }
    pages.update(overrides or {})
    return pages


def _received() -> dict[str, datetime]:
    return dict.fromkeys(
        ("short_selling", "securities_lending", "credit_trades"), RECEIVED
    )


# --- row mapping -------------------------------------------------------------


def test_short_selling_rows_keep_exact_decimals_and_name_each_null() -> None:
    page = parse_short_selling_page(_load("short_selling_page1.json"))
    rows = build_symbol_rows(
        symbol="005930",
        short_selling=page.records,
        securities_lending=[],
        credit_trades=[],
        received_at=_received(),
    )
    latest, nulled = rows.short_selling
    assert latest["trade_date"] == date(2026, 7, 16)
    assert latest["short_selling_volume"] == Decimal("512300")
    assert latest["short_selling_volume_rate"] == Decimal("0.03215")
    assert latest["null_reasons"] == {}
    assert latest["first_received_at"] == RECEIVED
    assert latest["source"] == "toss_openapi"
    # provider null is NULL with a reason, and a zero denominator stays a real zero
    assert nulled["short_selling_volume_rate"] is None
    assert nulled["null_reasons"] == {"short_selling_volume_rate": REASON_PROVIDER_NULL}
    assert nulled["short_selling_amount_rate"] == Decimal("0")
    assert nulled["short_selling_volume"] == Decimal("0")


def test_credit_null_series_keeps_a_row_with_reason_and_no_zero_fill() -> None:
    page = parse_credit_trades_page(_load("credit_trades_page1.json"))
    rows = build_symbol_rows(
        symbol="005930",
        short_selling=[],
        securities_lending=[],
        credit_trades=page.records,
        received_at=_received(),
    )
    margin_latest, stock_latest, margin_null, stock_null = rows.credit_trades
    assert margin_latest["series"] == "margin_loan"
    assert margin_latest["new_quantity"] == Decimal("125300")
    assert stock_latest["series"] == "stock_loan"
    assert stock_latest["return_quantity"] is None
    assert stock_latest["null_reasons"] == {"return_quantity": REASON_PROVIDER_NULL}
    assert margin_null["new_quantity"] is None
    assert margin_null["null_reasons"] == {"series": REASON_PROVIDER_NULL}
    assert stock_null["null_reasons"] == {"series": REASON_PROVIDER_NULL}


def test_absent_rate_field_is_not_provided_not_null() -> None:
    record = dict(
        parse_short_selling_page(_load("short_selling_page1.json")).records[0]
    )
    del record["shortSellingAmountRate"]
    row = build_symbol_rows(
        symbol="005930",
        short_selling=[record],
        securities_lending=[],
        credit_trades=[],
        received_at=_received(),
    ).short_selling[0]
    assert row["short_selling_amount_rate"] is None
    assert row["null_reasons"] == {"short_selling_amount_rate": REASON_NOT_PROVIDED}


def test_symbol_rows_counts_match_table_names() -> None:
    rows = SymbolRows()
    assert rows.counts() == {
        "kr_short_selling_daily": 0,
        "kr_securities_lending_daily": 0,
        "kr_credit_trades_daily": 0,
    }


# --- fetch: pagination, pacing, truncation, failures -------------------------


@pytest.mark.asyncio
async def test_backfill_follows_until_cursor_to_the_end() -> None:
    page2 = parse_short_selling_page(_load("short_selling_page2.json"))
    view = FakeView(_default_pages({("short_selling", "2026-07-15"): page2}))
    fetched = await fetch_symbol(
        view,
        "005930",
        pacer=RequestPacer(0.0),
        count=100,
        max_pages=5,
        now=lambda: RECEIVED,
    )
    assert fetched.status == STATUS_OK
    assert len(fetched.endpoints["short_selling"].records) == 3
    assert fetched.endpoints["short_selling"].history_complete is True
    assert [call[1] for call in view.calls if call[0] == "short_selling"] == [
        None,
        "2026-07-15",
    ]


@pytest.mark.asyncio
async def test_latest_page_mode_reports_incomplete_history_not_truncation() -> None:
    view = FakeView(_default_pages())
    fetched = await fetch_symbol(
        view,
        "005930",
        pacer=RequestPacer(0.0),
        count=20,
        max_pages=1,
        now=lambda: RECEIVED,
    )
    # page1 names nextUntil 2026-07-15 but latest-page mode is not a truncation.
    assert fetched.status == STATUS_OK
    assert fetched.endpoints["short_selling"].history_complete is False
    assert fetched.endpoints["short_selling"].pages == 1


@pytest.mark.asyncio
async def test_backfill_cap_reached_marks_the_symbol_truncated_and_unwritable() -> None:
    page2 = parse_short_selling_page(_load("short_selling_page2.json"))
    # page2 still has history behind it, so a 2-page cap truncates short_selling
    still_more = TossTradingTrendPage(
        records=page2.records, next_until=date(2026, 7, 13)
    )
    view = FakeView(
        _default_pages({("short_selling", "2026-07-15"): still_more}),
    )
    fetched = await fetch_symbol(
        view,
        "005930",
        pacer=RequestPacer(0.0),
        count=100,
        max_pages=2,
        now=lambda: RECEIVED,
    )
    assert fetched.status == STATUS_TRUNCATED
    assert fetched.truncated_endpoints == ("short_selling",)
    assert fetched.writable is False


@pytest.mark.asyncio
async def test_non_advancing_cursor_is_a_failure_not_a_silent_stop() -> None:
    page1 = parse_short_selling_page(_load("short_selling_page1.json"))
    # the second page names the same cursor again, which cannot move backwards
    same = TossTradingTrendPage(records=page1.records, next_until=date(2026, 7, 15))
    view = FakeView(_default_pages({("short_selling", "2026-07-15"): same}))
    fetched = await fetch_symbol(
        view,
        "005930",
        pacer=RequestPacer(0.0),
        count=100,
        max_pages=5,
        now=lambda: RECEIVED,
    )
    assert fetched.status == STATUS_FAILED
    assert fetched.error_class == TrendPaginationError.__name__


@pytest.mark.asyncio
async def test_endpoint_exception_fails_the_symbol_by_class_name_only() -> None:
    view = FakeView(
        _default_pages({("securities_lending", None): RuntimeError("secret body")})
    )
    fetched = await fetch_symbol(
        view,
        "005930",
        pacer=RequestPacer(0.0),
        count=20,
        max_pages=1,
        now=lambda: RECEIVED,
    )
    assert fetched.status == STATUS_FAILED
    assert fetched.error_class == "RuntimeError"
    assert "secret" not in repr(fetched)


def test_pacer_keeps_request_starts_at_least_the_interval_apart() -> None:
    import asyncio

    clock = FakeClock()
    pacer = RequestPacer(0.25, clock=clock.clock, sleep=clock.sleep)

    async def run() -> None:
        for _ in range(4):
            await pacer.wait()

    asyncio.run(run())
    assert clock.sleeps == [0.25, 0.25, 0.25]


# --- collector: write policy -------------------------------------------------


@pytest.mark.asyncio
async def test_only_ok_symbols_are_written_and_failures_are_named() -> None:
    good = FakeView(_default_pages())
    bad = FakeView(_default_pages({("credit_trades", None): RuntimeError("boom")}))
    views = {"005930": good, "000660": bad}

    class Router:
        async def short_selling(self, symbol, *, count, until):
            return await views[symbol].short_selling(symbol, count=count, until=until)

        async def securities_lending(self, symbol, *, count, until):
            return await views[symbol].securities_lending(
                symbol, count=count, until=until
            )

        async def credit_trades(self, symbol, *, count, until):
            return await views[symbol].credit_trades(symbol, count=count, until=until)

    written: list[str] = []

    async def write(rows: SymbolRows) -> dict[str, int]:
        written.append(rows.short_selling[0]["symbol"])
        return {"kr_short_selling_daily": len(rows.short_selling)}

    summary = await collect(
        view=Router(),
        symbols=["005930", "000660"],
        pacer=RequestPacer(0.0),
        count=20,
        max_pages=1,
        write=write,
        now=lambda: RECEIVED,
    )
    assert written == ["005930"]
    assert summary["status"] == {STATUS_OK: 1, STATUS_TRUNCATED: 0, STATUS_FAILED: 1}
    assert summary["failures"] == [{"symbol": "000660", "error_class": "RuntimeError"}]
    assert summary["inserted"] == {"kr_short_selling_daily": 2}


@pytest.mark.asyncio
async def test_dry_run_reports_rows_without_any_write_callable() -> None:
    view = FakeView(_default_pages())
    summary = await collect(
        view=view,
        symbols=["005930"],
        pacer=RequestPacer(0.0),
        count=20,
        max_pages=1,
        write=None,
        now=lambda: RECEIVED,
    )
    assert summary["inserted"] is None
    assert summary["rows"]["kr_short_selling_daily"] == 2
    assert summary["rows"]["kr_credit_trades_daily"] == 4
    assert summary["latest_page_only"] is True


# --- review fixes (hk 7288 mergewake r4730416684/416689/416691) --------------


@pytest.mark.asyncio
async def test_empty_page_with_a_cursor_is_not_complete_history() -> None:
    """An empty page that still names nextUntil must keep paging, not end as complete."""
    empty_with_cursor = TossTradingTrendPage(records=[], next_until=date(2026, 7, 15))
    page_two = parse_short_selling_page(_load("short_selling_page2.json"))
    view = FakeView(
        _default_pages(
            {
                ("short_selling", None): empty_with_cursor,
                ("short_selling", "2026-07-15"): page_two,
            }
        )
    )
    fetched = await fetch_symbol(
        view,
        "005930",
        pacer=RequestPacer(0.0),
        count=100,
        max_pages=5,
        now=lambda: RECEIVED,
    )
    assert fetched.status == STATUS_OK
    assert [call[1] for call in view.calls if call[0] == "short_selling"] == [
        None,
        "2026-07-15",
    ]
    assert len(fetched.endpoints["short_selling"].records) == 1
    assert fetched.endpoints["short_selling"].history_complete is True


@pytest.mark.asyncio
async def test_empty_page_repeating_the_cursor_fails_instead_of_completing() -> None:
    page1 = parse_short_selling_page(_load("short_selling_page1.json"))
    empty_same_cursor = TossTradingTrendPage(records=[], next_until=date(2026, 7, 15))
    view = FakeView(
        _default_pages(
            {
                ("short_selling", None): page1,
                ("short_selling", "2026-07-15"): empty_same_cursor,
            }
        )
    )
    fetched = await fetch_symbol(
        view,
        "005930",
        pacer=RequestPacer(0.0),
        count=100,
        max_pages=5,
        now=lambda: RECEIVED,
    )
    assert fetched.status == STATUS_FAILED
    assert fetched.error_class == TrendPaginationError.__name__


@pytest.mark.asyncio
async def test_lending_row_is_read_without_a_null_reasons_column() -> None:
    """The lending model defines no null_reasons; reading the latest row must not raise."""
    from datetime import date as _date
    from types import SimpleNamespace

    from app.services.kr_short_credit.reader import read_latest_short_credit

    class _Result:
        def __init__(self, value):
            self._value = value

        def scalar_one_or_none(self):
            return self._value

    short = SimpleNamespace(
        trade_date=_date(2026, 7, 16),
        provider_updated_at=RECEIVED,
        null_reasons={},
        short_selling_volume=Decimal("512300"),
        short_selling_amount=Decimal("41250000000"),
        short_selling_volume_rate=None,
        short_selling_amount_rate=Decimal("0.0318"),
    )
    # no null_reasons attribute, exactly like KRSecuritiesLendingDaily
    lending = SimpleNamespace(
        trade_date=_date(2026, 7, 17),
        provider_updated_at=RECEIVED,
        execution_quantity=Decimal("210500"),
        repayment_quantity=Decimal("185300"),
        balance_quantity=Decimal("15234000"),
        balance_amount=Decimal("1218720000000"),
    )
    margin = SimpleNamespace(
        trade_date=_date(2026, 7, 16),
        provider_updated_at=RECEIVED,
        null_reasons={},
        new_quantity=None,
        return_quantity=None,
        balance_quantity=None,
        balance_rate=None,
        trading_rate=None,
    )
    stock = None
    queue = iter([short, lending, margin, stock])

    class FakeSession:
        async def execute(self, _statement):
            return _Result(next(queue))

    latest = await read_latest_short_credit(FakeSession(), "005930")
    assert latest["securities_lending"].values["balance_amount"] == "1218720000000"
    assert latest["securities_lending"].null_reasons == {}
    assert latest["short_selling"].values["short_selling_amount_rate"] == "0.0318"
    assert latest["credit_stock_loan"] is None


def test_models_declare_the_migrations_named_checks() -> None:
    """The project naming convention prefixes CHECK names (ck_<table>_<name>); match the suffix."""
    from app.models.kr_short_credit import (
        KRCreditTradesDaily,
        KRSecuritiesLendingDaily,
        KRShortSellingDaily,
    )

    def names(model) -> set[str]:
        return {c.name for c in model.__table__.constraints if c.name}

    for model in (KRShortSellingDaily, KRSecuritiesLendingDaily, KRCreditTradesDaily):
        assert any(n.endswith("symbol_format") for n in names(model)), (
            model.__tablename__
        )
    assert any(n.endswith("series_known") for n in names(KRCreditTradesDaily))


def test_latest_values_are_plain_notation_decimal_strings() -> None:
    """str(Decimal) may print exponent notation; the reader must emit plain decimal text."""
    from app.services.kr_short_credit.reader import _text

    assert _text(Decimal("4.125000E+10")) == "41250000000"
    assert _text(Decimal("0.03215")) == "0.03215"
    assert _text(Decimal("0")) == "0"
    assert _text(None) is None


def test_migration_guard_ddl_covers_every_table_and_is_loaded_by_the_bootstrap() -> (
    None
):
    import importlib.util

    path = REPO_ROOT / "alembic" / "versions" / "20261129_hk7288_short_credit.py"
    spec = importlib.util.spec_from_file_location("hk7288_guard_check", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    ddl = "\n".join(module.GUARD_DDL)
    for table in (
        "kr_short_selling_daily",
        "kr_securities_lending_daily",
        "kr_credit_trades_daily",
    ):
        assert f"CREATE TRIGGER trg_{table}_insert_only BEFORE UPDATE OR DELETE" in ddl
        assert f"CREATE TRIGGER trg_{table}_no_truncate BEFORE TRUNCATE" in ddl
