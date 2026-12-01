from __future__ import annotations

import ast
import json
import math
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from app.services.level_plans import rules as level_rules
from research.tradingview import compare_exports
from research.tradingview.bars import BarCsvError, BarRow, read_bars_csv
from research.tradingview.compare_exports import compare_trades
from research.tradingview.export_csv import (
    ExportFormatError,
    ExportTrades,
    TvTrade,
    read_trades_csv,
)
from research.tradingview.replay import (
    ReplayResult,
    ReplayTrade,
    replay_level_plan,
    replay_rsi_band,
    replay_trend_tsmom,
)

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[3]
PACKAGE_ROOT = REPO_ROOT / "research" / "tradingview"
_START = datetime(2026, 1, 1, 6, 30, tzinfo=UTC)
_TREND_START = datetime(2026, 1, 1, tzinfo=UTC)


def _q(value: float) -> Decimal:
    return Decimal(str(round(value, 2)))


def _level_bars(count: int = 170) -> list[BarRow]:
    bars: list[BarRow] = []
    for index in range(count):
        if index == 110:
            open_, high, low, close = 100.0, 101.0, 90.0, 96.0
        elif index == 111:
            open_, high, low, close = 96.0, 120.0, 95.0, 118.0
        else:
            base = 100 + 6 * math.sin(index / 4.0)
            open_ = base
            high = base + 2
            low = base - 2
            close = base + 1.5 * math.sin(index / 2.0)
        bars.append(
            BarRow(
                time=_START + timedelta(days=index),
                open=_q(open_),
                high=_q(high),
                low=_q(low),
                close=_q(close),
            )
        )
    return bars


def _flat_bars(count: int = 60) -> list[BarRow]:
    """Bars whose low never reaches the plan's limit (open = low = close)."""

    return [
        BarRow(
            time=_START + timedelta(days=index),
            open=Decimal("100"),
            high=Decimal("102"),
            low=Decimal("100"),
            close=Decimal("100"),
        )
        for index in range(count)
    ]


def _trend_bars(count: int = 420) -> list[BarRow]:
    bars: list[BarRow] = []
    price = 100.0
    for index in range(count):
        if index < 360:
            price = 100.0
        elif index < 390:
            price = 100.0 + 0.5 * (index - 359)
        else:
            price = 115.0 - 0.6 * (index - 389)
        bars.append(
            BarRow(
                time=_TREND_START + timedelta(hours=4 * index),
                open=_q(price),
                high=_q(price * 1.001),
                low=_q(price * 0.999),
                close=_q(price),
                volume=Decimal("1"),
            )
        )
    return bars


def _rsi_bars(*, skip: int | None = None) -> list[BarRow]:
    price = 100.0
    prices: list[float] = []
    for _ in range(70):
        price *= 1.008
        prices.append(price)
    for _ in range(14):
        price *= 0.99
        prices.append(price)
    for _ in range(40):
        price *= 1.004
        prices.append(price)
    bars: list[BarRow] = []
    previous = prices[0]
    for index, value in enumerate(prices):
        if skip is not None and index == skip:
            previous = value
            continue
        bars.append(
            BarRow(
                time=_START + timedelta(days=index),
                open=_q(previous),
                high=_q(max(previous, value) * 1.002),
                low=_q(min(previous, value) * 0.998),
                close=_q(value),
            )
        )
        previous = value
    return bars


def _write_bars(path: Path, bars: list[BarRow]) -> Path:
    lines = ["time,open,high,low,close,volume"]
    for bar in bars:
        lines.append(
            f"{bar.time.isoformat()},{bar.open},{bar.high},{bar.low},{bar.close}"
            f",{bar.volume if bar.volume is not None else ''}"
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _write_export(
    path: Path,
    result,
    *,
    exit_price_shift: Decimal = Decimal(0),
    exit_time_shift: timedelta = timedelta(0),
) -> Path:
    header = "Trade #,Type,Date and time,Signal,Price KRW,Contracts,Profit KRW,Profit %"
    lines = [header]
    for index, trade in enumerate(result.trades, start=1):
        shift = exit_price_shift if index == 1 else Decimal(0)
        time_shift = exit_time_shift if index == 1 else timedelta(0)
        # TradingView gives the entry and exit of one trade the same Trade #.
        lines.append(
            f"{index},Entry long,{trade.entry_time.strftime('%Y-%m-%d %H:%M')},"
            f"Long,{trade.entry_price},{trade.quantity},,"
        )
        lines.append(
            f"{index},Exit long,"
            f"{(trade.exit_time + time_shift).strftime('%Y-%m-%d %H:%M')},,"
            f"{trade.exit_price + shift},,{trade.pnl},"
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _run(capsys: pytest.CaptureFixture[str], argv: list[str]) -> tuple[int, str]:
    code = compare_exports.main(argv)
    captured = capsys.readouterr()
    return code, captured.out


def _summary(output: str) -> dict[str, Any]:
    return json.loads(output.strip().splitlines()[-1])


def _level_args(bars_path: Path, export_path: Path) -> list[str]:
    return [
        "--rule",
        "level_plan",
        "--symbol",
        "005930",
        "--market",
        "kr",
        "--bars",
        str(bars_path),
        "--export",
        str(export_path),
        "--export-tz",
        "UTC",
    ]


def _tv_trade(
    side: str,
    entry: datetime,
    exit_at: datetime,
    entry_price: str = "100",
    exit_price: str = "110",
) -> TvTrade:
    return TvTrade(
        side=side,
        entry_time=entry,
        entry_price=Decimal(entry_price),
        exit_time=exit_at,
        exit_price=Decimal(exit_price),
        quantity=Decimal("1"),
        profit=None,
        entry_row=1,
        exit_row=2,
    )


def _replay(*trades: ReplayTrade) -> ReplayResult:
    return ReplayResult(rule="level_plan", symbol="X", trades=trades, open_positions=())


def _replay_trade(entry: datetime, exit_at: datetime) -> ReplayTrade:
    return ReplayTrade(
        side="long",
        entry_time=entry,
        entry_price=Decimal("100"),
        exit_time=exit_at,
        exit_price=Decimal("110"),
        quantity=Decimal("1"),
        pnl=Decimal("10"),
        exit_reason="target",
    )


def test_level_plan_export_matches_the_at_replay(tmp_path, capsys) -> None:
    bars = _level_bars()
    result = replay_level_plan(bars, symbol="005930", market="kr")
    assert len(result.trades) == 2
    assert all(trade.exit_reason == "target" for trade in result.trades)
    for trade in result.trades:
        assert trade.quantity is not None
        assert trade.pnl == (trade.exit_price - trade.entry_price) * trade.quantity

    bars_path = _write_bars(tmp_path / "bars.csv", bars)
    export_path = _write_export(tmp_path / "trades.csv", result)

    code, output = _run(capsys, _level_args(bars_path, export_path))
    assert code == compare_exports.EXIT_OK
    report = _summary(output)
    assert report["report"] == compare_exports.REPORT
    assert report["matched"] == 2
    assert report["missing_in_export"] == 0
    assert report["extra_in_export"] == 0
    assert report["price_mismatches"] == 0
    assert report["time_mismatches"] == 0
    assert report["mismatches"] == 0
    for row in report["trades"]:
        assert row["entry_price_delta"] == "0"
        assert row["exit_price_delta"] == "0"


def test_shifted_exit_is_reported_as_a_price_and_time_delta(tmp_path, capsys) -> None:
    bars = _level_bars()
    result = replay_level_plan(bars, symbol="005930", market="kr")
    bars_path = _write_bars(tmp_path / "bars.csv", bars)
    export_path = _write_export(
        tmp_path / "trades.csv",
        result,
        exit_price_shift=Decimal("2"),
        exit_time_shift=timedelta(days=1),
    )

    code, output = _run(capsys, _level_args(bars_path, export_path))
    assert code == compare_exports.EXIT_OK
    report = _summary(output)
    assert report["matched"] == 2
    assert report["price_mismatches"] == 1
    # Exactly one day is the documented tolerance, so this is a price mismatch
    # only; the time delta is still reported.
    assert report["time_mismatches"] == 0
    assert report["mismatches"] == 1
    shifted = report["trades"][0]
    assert shifted["exit_price_delta"] == "2"
    assert shifted["exit_time_delta_seconds"] == 86400.0
    assert shifted["price_mismatch"] is True
    assert report["trades"][1]["price_mismatch"] is False


def test_unknown_export_header_fails_closed(tmp_path, capsys) -> None:
    bars_path = _write_bars(tmp_path / "bars.csv", _level_bars())
    export_path = tmp_path / "trades.csv"
    export_path.write_text(
        "Trade #,Type,Date and time,Signal,Price KRW,Volume\n"
        "1,Entry long,2026-02-12 06:30,Long,93,1\n"
        "2,Exit long,2026-02-13 06:30,,,1\n",
        encoding="utf-8",
    )

    code = compare_exports.main(_level_args(bars_path, export_path))
    captured = capsys.readouterr()
    assert code == compare_exports.EXIT_INPUT_ERROR
    assert "unknown export CSV column 'Volume'" in captured.err
    assert json.loads(captured.out.strip().splitlines()[-1])["error"]


def test_level_plan_replay_calls_the_at_rule_module(
    monkeypatch, tmp_path, capsys
) -> None:
    seen: list[level_rules.PlanRequest] = []
    original = level_rules.build_plan

    def spy(request: level_rules.PlanRequest):
        seen.append(request)
        return original(request)

    monkeypatch.setattr(level_rules, "build_plan", spy)
    bars = _level_bars()
    result = replay_level_plan(bars, symbol="005930", market="kr")

    assert seen, "the replay must build plans through app.services.level_plans.rules"
    assert len(result.trades) == 2
    for request in seen:
        assert request.market == "kr"
        assert request.symbol == "005930"
        assert request.bars
        assert request.bars[-1].time == request.cutoff
        assert all(bar.time <= request.cutoff for bar in request.bars)

    # The CLI path is the one the operator runs; it must use the same rule call.
    bars_path = _write_bars(tmp_path / "bars.csv", bars)
    export_path = _write_export(tmp_path / "trades.csv", result)
    before = len(seen)
    code, output = _run(capsys, _level_args(bars_path, export_path))
    assert code == compare_exports.EXIT_OK
    assert len(seen) > before
    assert _summary(output)["mismatches"] == 0


def test_level_plan_holds_a_plan_until_its_valid_until(monkeypatch) -> None:
    built: list[tuple[datetime, str]] = []
    original = level_rules.build_plan

    def spy(request: level_rules.PlanRequest):
        plan = original(request)
        built.append((request.cutoff, plan.state))
        return plan

    monkeypatch.setattr(level_rules, "build_plan", spy)
    result = replay_level_plan(_flat_bars(), symbol="005930", market="kr")

    assert result.trades == ()
    active = [cutoff for cutoff, state in built if state == "active"]
    assert len(active) >= 3, "the replay must keep evaluating plans while flat"
    gaps = {
        (right - left).days for left, right in zip(active[:-1], active[1:], strict=True)
    }
    assert gaps == {5}, "an unfilled plan owns the next five bars before a new one"


def test_export_groups_rows_by_trade_number(tmp_path) -> None:
    path = tmp_path / "grouped.csv"
    path.write_text(
        "Trade #,Type,Date and time,Signal,Price KRW,Profit KRW\n"
        "1,Exit long,2026-02-13 06:30,,96,300\n"
        "1,Entry long,2026-02-12 06:30,Long,93,\n"
        "2,Entry long,2026-02-14 06:30,Long,94,\n"
        "2,Exit long,2026-02-15 06:30,,97,250\n",
        encoding="utf-8",
    )
    export = read_trades_csv(path, export_tz=UTC)
    assert [(t.side, t.entry_price, t.exit_price, t.profit) for t in export.trades] == [
        ("long", Decimal("93"), Decimal("96"), Decimal("300")),
        ("long", Decimal("94"), Decimal("97"), Decimal("250")),
    ]
    assert export.open_entries == 0


def test_export_rejects_bad_trade_groups(tmp_path) -> None:
    duplicate = tmp_path / "duplicate.csv"
    duplicate.write_text(
        "Trade #,Type,Date and time,Signal,Price KRW\n"
        "1,Entry long,2026-02-12 06:30,Long,93\n"
        "1,Entry long,2026-02-12 07:30,Long,94\n",
        encoding="utf-8",
    )
    with pytest.raises(ExportFormatError, match="two entry rows"):
        read_trades_csv(duplicate, export_tz=UTC)

    exit_only = tmp_path / "exit_only.csv"
    exit_only.write_text(
        "Trade #,Type,Date and time,Signal,Price KRW\n"
        "1,Exit long,2026-02-13 06:30,,96\n",
        encoding="utf-8",
    )
    with pytest.raises(ExportFormatError, match="without an entry"):
        read_trades_csv(exit_only, export_tz=UTC)

    gap = tmp_path / "gap.csv"
    gap.write_text(
        "Trade #,Type,Date and time,Signal,Price KRW\n"
        "1,Entry long,2026-02-12 06:30,Long,93\n"
        "1,Exit long,2026-02-13 06:30,,96\n"
        "3,Entry long,2026-02-14 06:30,Long,94\n"
        "3,Exit long,2026-02-15 06:30,,97\n",
        encoding="utf-8",
    )
    with pytest.raises(ExportFormatError, match="ascend by one"):
        read_trades_csv(gap, export_tz=UTC)

    early_open = tmp_path / "early_open.csv"
    early_open.write_text(
        "Trade #,Type,Date and time,Signal,Price KRW\n"
        "1,Entry long,2026-02-12 06:30,Long,93\n"
        "2,Entry long,2026-02-12 07:30,Long,94\n"
        "2,Exit long,2026-02-13 06:30,,97\n",
        encoding="utf-8",
    )
    with pytest.raises(ExportFormatError, match="before later trades"):
        read_trades_csv(early_open, export_tz=UTC)

    wrong_side = tmp_path / "wrong_side.csv"
    wrong_side.write_text(
        "Trade #,Type,Date and time,Signal,Price KRW\n"
        "1,Entry long,2026-02-12 06:30,Long,93\n"
        "1,Exit short,2026-02-13 06:30,,96\n",
        encoding="utf-8",
    )
    with pytest.raises(ExportFormatError, match="closes an entry"):
        read_trades_csv(wrong_side, export_tz=UTC)


def test_export_ending_on_an_entry_is_an_open_trade(tmp_path) -> None:
    path = tmp_path / "open.csv"
    path.write_text(
        "Trade #,Type,Date and time,Signal,Price KRW\n"
        "1,Entry long,2026-02-12 06:30,Long,93\n",
        encoding="utf-8",
    )
    export = read_trades_csv(path, export_tz=UTC)
    assert export.trades == ()
    assert export.open_entries == 1


def test_profit_percent_is_never_monetary(tmp_path) -> None:
    only_percent = tmp_path / "percent.csv"
    only_percent.write_text(
        "Trade #,Type,Date and time,Signal,Price KRW,Profit %\n"
        "1,Entry long,2026-02-12 06:30,Long,93,\n"
        "1,Exit long,2026-02-13 06:30,,96,3.21\n",
        encoding="utf-8",
    )
    trade = read_trades_csv(only_percent, export_tz=UTC).trades[0]
    assert trade.profit is None

    percent_first = tmp_path / "percent_first.csv"
    percent_first.write_text(
        "Trade #,Type,Date and time,Signal,Price KRW,Profit %,Profit KRW\n"
        "1,Entry long,2026-02-12 06:30,Long,93,,\n"
        "1,Exit long,2026-02-13 06:30,,96,3.21,500\n",
        encoding="utf-8",
    )
    trade = read_trades_csv(percent_first, export_tz=UTC).trades[0]
    assert trade.profit == Decimal("500")


def test_unrelated_same_side_trade_is_not_matched() -> None:
    at = _replay(_replay_trade(_START, _START + timedelta(days=2)))
    export = ExportTrades(
        trades=(
            _tv_trade("long", _START + timedelta(days=30), _START + timedelta(days=32)),
        ),
        quote_currency="KRW",
        open_entries=0,
    )
    report = compare_trades(at, export)
    assert report["matched"] == 0
    assert report["missing_in_export"] == 1
    assert report["extra_in_export"] == 1
    assert report["mismatches"] == 2


def test_time_displaced_pair_counts_as_a_time_mismatch() -> None:
    at = _replay(_replay_trade(_START, _START + timedelta(days=2)))
    export = ExportTrades(
        trades=(
            _tv_trade("long", _START + timedelta(days=3), _START + timedelta(days=5)),
        ),
        quote_currency="KRW",
        open_entries=0,
    )
    report = compare_trades(at, export)
    assert report["matched"] == 1
    assert report["price_mismatches"] == 0
    assert report["time_mismatches"] == 1
    assert report["mismatches"] == 1


def test_trend_replay_flips_at_the_at_momentum_signal() -> None:
    result = replay_trend_tsmom(_trend_bars(), symbol="BTCUSDT")
    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.side == "long"
    assert trade.exit_reason == "signal_flip"
    assert trade.pnl is not None and trade.pnl < 0
    assert len(result.open_positions) == 1
    assert result.open_positions[0].side == "short"


def test_rsi_band_replay_enters_on_the_pullback_and_times_out() -> None:
    result = replay_rsi_band(_rsi_bars(), symbol="KRW-BTC")
    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.side == "long"
    assert trade.exit_reason == "time_stop"
    assert trade.quantity is not None and trade.quantity > 0


def test_rsi_band_manages_the_position_across_a_missing_day() -> None:
    result = replay_rsi_band(_rsi_bars(skip=86), symbol="KRW-BTC")
    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.exit_reason == "time_stop"
    assert result.open_positions == ()


FIXTURE_EXPORT = (
    Path(__file__).resolve().parent / "fixtures" / "tradingview_list_of_trades.csv"
)


def test_cli_consumes_an_unmodified_tradingview_export(tmp_path, capsys) -> None:
    """The fixture has TradingView's published headers and exit-first rows."""
    bars_path = _write_bars(tmp_path / "bars.csv", _level_bars())
    code, output = _run(capsys, _level_args(bars_path, FIXTURE_EXPORT))
    assert code == compare_exports.EXIT_OK
    report = _summary(output)
    assert report["tv_trades"] == 2
    assert report["matched"] == 2
    assert report["missing_in_export"] == 0
    assert report["extra_in_export"] == 0
    assert report["mismatches"] == 0
    # Monetary P&L came from the Profit KRW column.
    assert report["trades"][0]["tv_pnl"] == "241935"


def test_level_plan_resumes_at_the_first_close_after_expiry(monkeypatch) -> None:
    built: list[datetime] = []
    original = level_rules.build_plan

    def spy(request: level_rules.PlanRequest):
        plan = original(request)
        if plan.state == "active":
            built.append(request.cutoff)
        return plan

    monkeypatch.setattr(level_rules, "build_plan", spy)
    # The expiry close is not observed: closes on days 0..21 and 24..44.
    # The day-19 plan expires on day 22; the next observed close is day 24.
    days = list(range(22)) + list(range(24, 45))
    bars = [
        BarRow(
            time=_START + timedelta(days=day),
            open=Decimal("100"),
            high=Decimal("102"),
            low=Decimal("100"),
            close=Decimal("100"),
        )
        for day in days
    ]
    result = replay_level_plan(bars, symbol="KRW-BTC", market="upbit")

    assert result.trades == ()
    offsets = {(cutoff - _START).days for cutoff in built}
    assert 24 in offsets, "planning resumes at the first close at/after expiry"
    assert 21 not in offsets, "a plan must not be replaced before it expires"


def test_level_plan_resumes_on_the_observed_expiry_bar(monkeypatch) -> None:
    built: list[datetime] = []
    original = level_rules.build_plan

    def spy(request: level_rules.PlanRequest):
        plan = original(request)
        if plan.state == "active":
            built.append(request.cutoff)
        return plan

    monkeypatch.setattr(level_rules, "build_plan", spy)
    # The day-19 plan expires on day 22, and day 22 is observed while one row
    # of the crypto window is still free: the replacement belongs on day 22.
    days = list(range(20)) + [21, 22] + list(range(24, 41))
    bars = [
        BarRow(
            time=_START + timedelta(days=day),
            open=Decimal("100"),
            high=Decimal("102"),
            low=Decimal("100"),
            close=Decimal("100"),
        )
        for day in days
    ]
    replay_level_plan(bars, symbol="KRW-BTC", market="upbit")

    offsets = {(cutoff - _START).days for cutoff in built}
    assert 22 in offsets, "the observed expiry bar hosts the replacement plan"
    assert 24 not in offsets, "planning must not skip the expiry bar"


def test_cli_rejects_a_non_finite_match_window(tmp_path, capsys) -> None:
    bars_path = _write_bars(tmp_path / "bars.csv", _level_bars())
    code = compare_exports.main(
        [*_level_args(bars_path, FIXTURE_EXPORT), "--match-window-days", "1e308"]
    )
    captured = capsys.readouterr()
    assert code == compare_exports.EXIT_INPUT_ERROR
    assert "finite after conversion" in captured.err


def test_argparse_refuses_an_infinite_time_tolerance(tmp_path) -> None:
    bars_path = _write_bars(tmp_path / "bars.csv", _level_bars())
    with pytest.raises(SystemExit):
        compare_exports.main(
            [*_level_args(bars_path, FIXTURE_EXPORT), "--time-tolerance-seconds", "inf"]
        )


def test_bars_csv_rejects_an_unknown_column(tmp_path) -> None:
    path = tmp_path / "bars.csv"
    path.write_text(
        "time,open,high,low,close,extra\n2026-01-01T00:00:00+00:00,1,1,1,1,0\n",
        encoding="utf-8",
    )
    with pytest.raises(BarCsvError, match="unknown bars CSV column"):
        read_bars_csv(path)


def test_export_reader_requires_a_timezone_for_naive_dates(tmp_path) -> None:
    path = tmp_path / "trades.csv"
    path.write_text(
        "Trade #,Type,Date and time,Signal,Price KRW\n"
        "1,Entry long,2026-02-12 06:30,Long,93\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="--export-tz"):
        read_trades_csv(path)


def test_package_imports_no_database_broker_or_order_module() -> None:
    forbidden = (
        "sqlalchemy",
        "asyncpg",
        "app.models",
        "app.core.database",
        "app.routers",
        "app.tasks",
        "app.services.execution_intent_gateway",
        "app.services.order_proposals",
        "app.services.brokers.kis",
        "app.services.brokers.toss",
        "app.services.brokers.upbit",
        "app.services.brokers.binance.client",
        "app.services.brokers.binance.execution_client",
    )
    offenders: list[str] = []
    for path in sorted(PACKAGE_ROOT.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for name in names:
                if name.startswith(forbidden):
                    offenders.append(f"{path.name}: {name}")
    assert offenders == []
