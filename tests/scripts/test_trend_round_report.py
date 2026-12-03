"""Fixture tests for ``scripts.trend_round_report`` (hk 7270).

No database, no network, no archive files: the builder is pure and the CLI
is exercised only up to its usage/env checks. The static guard asserts the
module cannot write, so the read-only claim is enforced by the test suite.
"""

from __future__ import annotations

import ast
import datetime as dt
from decimal import Decimal
from pathlib import Path

import pytest

from scripts import trend_round_report as report_mod
from scripts.trend_round_report import (
    ArchiveEvidence,
    FundingSettlement,
    IncomeRow,
    IntentRow,
    MarkBar,
    SignalRow,
    build_report,
    fmt,
    main,
    mark_close_at,
    render_markdown,
    round_status,
)

pytestmark = pytest.mark.unit

ENTERED = dt.datetime(2026, 11, 20, 6, 30, tzinfo=dt.UTC)
EXITED = dt.datetime(2026, 11, 21, 10, 0, tzinfo=dt.UTC)
SIGNAL_KEY = "BTCUSDT|2026-11-20 15:30|BUY|60000.0"
ENTRY_ID = "tr-entry-0001"
EXIT_ID = "tr-exit-0001"


def _closed_signal(**overrides: object) -> SignalRow:
    base: dict[str, object] = {
        "signal_key": SIGNAL_KEY,
        "symbol": "BTCUSDT",
        "side": "BUY",
        "state": "closed",
        "entry_qty": Decimal("0.010"),
        "entry_price": Decimal("60000"),
        "entered_at": ENTERED,
        "closed_qty": Decimal("0.010"),
        "exit_reason": "time_exit",
        "exit_at": EXITED,
        "realized_pnl_usdt": Decimal("10.000000000000"),
        "fees_usdt": Decimal("1.230000000000"),
    }
    base.update(overrides)
    return SignalRow(**base)  # type: ignore[arg-type]


def _intents() -> list[IntentRow]:
    return [
        IntentRow(
            client_order_id=ENTRY_ID,
            leg_key="entry",
            side="BUY",
            qty=Decimal("0.010"),
            reduce_only=False,
            state="settled",
            broker_status="FILLED",
            executed_qty=Decimal("0.010"),
            avg_price=Decimal("60000"),
        ),
        IntentRow(
            client_order_id=EXIT_ID,
            leg_key="time_exit",
            side="SELL",
            qty=Decimal("0.010"),
            reduce_only=True,
            state="settled",
            broker_status="FILLED",
            executed_qty=Decimal("0.010"),
            avg_price=Decimal("61000"),
        ),
    ]


def _at(hour: int, day: int = 20) -> dt.datetime:
    return dt.datetime(2026, 11, day, hour, 0, tzinfo=dt.UTC)


SETTLEMENTS = [
    (_at(8, 20), "0.0001"),
    (_at(16, 20), "-0.0002"),
    (_at(0, 21), "0.0003"),
    (_at(8, 21), "0.0001"),
]


def _archive(
    *,
    skip_mark: dt.datetime | None = None,
    settlements: list[tuple[dt.datetime, str]] | None = None,
) -> ArchiveEvidence:
    marks = {
        dt.datetime(2026, 11, 20, 6, tzinfo=dt.UTC): "60000",
        _at(8, 20): "60500",
        _at(16, 20): "61000",
        _at(0, 21): "60800",
        _at(8, 21): "61200",
        dt.datetime(2026, 11, 21, 10, tzinfo=dt.UTC): "61100",
    }
    if skip_mark is not None:
        marks.pop(skip_mark.replace(minute=0, second=0, microsecond=0), None)
    rows = SETTLEMENTS if settlements is None else settlements
    return ArchiveEvidence(
        funding=tuple(FundingSettlement(calc_time=t, rate=Decimal(r)) for t, r in rows),
        marks=tuple(MarkBar(open_time=k, close=Decimal(v)) for k, v in marks.items()),
    )


def _income(*, drop: dt.datetime | None = None) -> list[IncomeRow]:
    funding = {
        _at(8, 20): Decimal("-0.0605"),
        _at(16, 20): Decimal("0.1200"),
        _at(0, 21): Decimal("-0.1824"),
        _at(8, 21): Decimal("-0.0612"),
    }
    rows = [
        IncomeRow("FUNDING_FEE", value, "USDT", when, f"f{i}")
        for i, (when, value) in enumerate(funding.items())
        if when != drop
    ]
    rows.append(IncomeRow("COMMISSION", Decimal("-0.61"), "USDT", EXITED, "c1"))
    rows.append(IncomeRow("COMMISSION", Decimal("-0.00002"), "BNB", ENTERED, "c2"))
    rows.append(IncomeRow("REALIZED_PNL", Decimal("9.80"), "USDT", EXITED, "r1"))
    return rows


def test_closed_round_keeps_price_mark_funding_and_fees_as_separate_fields() -> None:
    report = build_report(_closed_signal(), _intents(), _income(), _archive())

    assert report["status"] == "closed"
    assert report["round_closed"] is True
    assert report["price"] == {"entry_avg_price": "60000", "exit_avg_price": "61000"}
    assert report["realized_pnl"]["price_only_state"] == "10.000000000000"
    assert report["realized_pnl"]["broker_realized_by_asset"] == {"USDT": "9.80"}
    assert report["fees"]["state_estimate_usdt"] == "1.230000000000"
    assert report["fees"]["state_estimate_basis"] == "taker_rate_estimate_not_broker"
    assert report["fees"]["broker_commission_by_asset"] == {
        "BNB": "-0.00002",
        "USDT": "-0.61",
    }
    assert report["funding"]["broker_by_asset"] == {"USDT": "-0.1841"}


def test_legs_carry_trade_price_and_mark_separately() -> None:
    report = build_report(_closed_signal(), _intents(), _income(), _archive())
    entry, exit_leg = report["legs"]

    assert entry["role"] == "entry"
    assert entry["trade_price"] == "60000"
    assert entry["mark_price"] == "60000"
    assert entry["mark_time_basis"] == "entered_at_reservation"
    assert exit_leg["role"] == "exit"
    assert exit_leg["trade_price"] == "61000"
    assert exit_leg["mark_price"] == "61100"
    assert exit_leg["mark_time_basis"] == "exit_decision"


def test_funding_cross_check_is_exact_against_expected_formula() -> None:
    report = build_report(_closed_signal(), _intents(), _income(), _archive())
    check = report["funding"]["cross_check"]

    assert check["status"] == "ok"
    assert check["archive_settlements"] == 4
    assert check["broker_funding_events"] == 4
    assert check["missing_in_broker"] == []
    assert check["extra_in_broker"] == []
    # expected = -sign * qty * mark * rate; the 16:00 broker row is 0.002 off.
    assert Decimal(check["expected_matched_total"]) == Decimal("-0.1821")
    assert Decimal(check["broker_matched_total"]) == Decimal("-0.1841")
    assert Decimal(check["diff_total"]) == Decimal("-0.0020")
    by_time = {row["calc_time"]: row for row in check["per_settlement"]}
    assert Decimal(by_time[_at(16, 20).isoformat()]["expected_income"]) == Decimal(
        "0.1220"
    )
    assert Decimal(by_time[_at(16, 20).isoformat()]["diff"]) == Decimal("-0.0020")


def test_short_side_flips_the_funding_sign() -> None:
    short_signal = _closed_signal(side="SELL")
    report = build_report(short_signal, _intents(), _income(), _archive())
    row = report["funding"]["cross_check"]["per_settlement"][0]

    # Short position: income = +qty * mark * rate for the same settlement.
    assert Decimal(row["expected_income"]) == Decimal("0.010") * Decimal(
        "60500"
    ) * Decimal("0.0001")


def test_open_round_lists_pending_exit_and_archive_fields() -> None:
    open_signal = _closed_signal(
        state="holding",
        closed_qty=Decimal(0),
        exit_at=None,
        exit_reason=None,
        realized_pnl_usdt=Decimal(0),
    )
    report = build_report(open_signal, _intents()[:1], [])
    pending = {item["field"] for item in report["pending"]}

    assert report["status"] == "open"
    assert report["round_closed"] is False
    assert "exit_fill" in pending
    assert "mark_price" in pending
    assert "funding_cross_check" in pending
    assert "realized_pnl_broker" not in pending
    assert report["funding"]["cross_check"] == {
        "status": "pending",
        "reason": "archive_not_given",
    }


def test_partial_exit_marks_expected_funding_pending_not_zero() -> None:
    partial = _closed_signal(
        state="holding", closed_qty=Decimal("0.004"), exit_at=None, exit_reason=None
    )
    report = build_report(partial, _intents(), _income(), _archive())
    check = report["funding"]["cross_check"]

    assert all(row["expected_income"] is None for row in check["per_settlement"])
    assert all(
        row["reason"] == "partial_exit_timing_unknown"
        for row in check["per_settlement"]
    )
    assert check["diff_total"] is None
    assert check["status"] == "partial"


def test_missing_mark_bar_is_pending_for_that_settlement_only() -> None:
    report = build_report(
        _closed_signal(), _intents(), _income(), _archive(skip_mark=_at(16, 20))
    )
    by_time = {
        row["calc_time"]: row
        for row in report["funding"]["cross_check"]["per_settlement"]
    }

    assert by_time[_at(16, 20).isoformat()]["reason"] == "mark_bar_missing"
    assert by_time[_at(16, 20).isoformat()]["expected_income"] is None
    assert by_time[_at(8, 20).isoformat()]["expected_income"] is not None
    assert report["funding"]["cross_check"]["status"] == "partial"


def test_settlement_absent_from_broker_is_reported_not_zeroed() -> None:
    report = build_report(
        _closed_signal(), _intents(), _income(drop=_at(0, 21)), _archive()
    )
    check = report["funding"]["cross_check"]

    assert check["missing_in_broker"] == [_at(0, 21).isoformat()]
    assert check["broker_funding_events"] == 3
    assert check["status"] == "partial"


def test_not_entered_round_has_no_legs_and_no_funding_check() -> None:
    observed = _closed_signal(
        state="observed",
        entry_qty=Decimal(0),
        entered_at=None,
        exit_at=None,
        closed_qty=Decimal(0),
        realized_pnl_usdt=Decimal(0),
        fees_usdt=Decimal(0),
    )
    report = build_report(observed, [], [], _archive())

    assert report["status"] == "not_entered"
    assert report["legs"] == []
    assert report["funding"]["cross_check"] == {"status": "not_entered"}
    assert "commission_broker" not in {item["field"] for item in report["pending"]}


@pytest.mark.parametrize(
    ("state", "status"),
    [
        ("closed", "closed"),
        ("holding", "open"),
        ("uncertain", "uncertain"),
        ("entry_reserved", "entry_pending"),
        ("observed", "not_entered"),
        ("conflict_blocked", "not_entered"),
    ],
)
def test_round_status_maps_every_stored_state(state: str, status: str) -> None:
    assert round_status(_closed_signal(state=state)) == status


def test_fmt_is_exact_text_without_exponent() -> None:
    assert fmt(Decimal("1E+1")) == "10"
    assert fmt(Decimal("0.00000001")) == "0.00000001"
    assert fmt(None) is None


def test_mark_lookup_floors_to_the_containing_hour_and_says_why_not() -> None:
    marks = {dt.datetime(2026, 11, 21, 10, tzinfo=dt.UTC): Decimal("61100")}
    inside = dt.datetime(2026, 11, 21, 10, 59, 59, tzinfo=dt.UTC)

    assert mark_close_at(marks, inside) == (Decimal("61100"), None)
    assert mark_close_at(None, inside) == (None, "archive_not_given")
    assert mark_close_at(marks, None) == (None, "time_unknown")
    assert mark_close_at(marks, ENTERED) == (None, "mark_bar_missing")


def test_markdown_shows_separate_columns_and_pending_fields() -> None:
    open_signal = _closed_signal(
        state="holding",
        closed_qty=Decimal(0),
        exit_at=None,
        exit_reason=None,
        realized_pnl_usdt=Decimal(0),
    )
    text = render_markdown(build_report(open_signal, _intents()[:1], []))

    assert "| 펀딩 — 브로커 |" in text
    assert "| 수수료 — 상태 추정(테이커) |" in text
    assert "| 거래 가격 — 청산 평균 | pending |" in text
    assert "`exit_fill`" in text
    assert (
        "`funding_broker`" in text
    )  # no FUNDING_FEE rows yet, so the field is pending
    assert "`fill_timestamps`" in text


def test_module_is_read_only_by_static_inspection() -> None:
    source = Path(report_mod.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    forbidden_calls = {"add", "add_all", "commit", "flush", "delete", "merge"}
    forbidden_sqlalchemy = {"insert", "update", "delete"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if ast.unparse(func) == "sys.path.insert":
                continue  # import-path bootstrap, a list mutation, not a database write
            name = (
                func.attr
                if isinstance(func, ast.Attribute)
                else getattr(func, "id", None)
            )
            assert name not in forbidden_calls, (
                f"write-like call {name} in read-only report"
            )
            assert name not in forbidden_sqlalchemy, (
                f"write-like call {name} in read-only report"
            )
        if isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("app.services"), node.module
            assert not node.module.startswith("app.core.broker"), node.module
            if node.module == "sqlalchemy":
                assert not {a.name for a in node.names} & forbidden_sqlalchemy
    assert "SET TRANSACTION READ ONLY" in source


def test_cli_requires_exactly_one_round_selector(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as neither:
        main([])
    with pytest.raises(SystemExit) as both:
        main(["--signal-key", SIGNAL_KEY, "--latest"])

    assert neither.value.code == 2
    assert both.value.code == 2


def test_cli_refuses_without_a_postgres_url_and_never_echoes_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("TREND_REPORT_TEST_URL", "sqlite:///secret-path.db")

    code = main(["--latest", "--database-url-env", "TREND_REPORT_TEST_URL"])
    err = capsys.readouterr().err

    assert code == 2
    assert "PostgreSQL URL" in err
    assert "secret-path" not in err


def test_cli_missing_env_is_a_usage_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("TREND_REPORT_UNSET_URL", raising=False)

    code = main(
        ["--signal-key", SIGNAL_KEY, "--database-url-env", "TREND_REPORT_UNSET_URL"]
    )

    assert code == 2
    assert "TREND_REPORT_UNSET_URL" in capsys.readouterr().err
