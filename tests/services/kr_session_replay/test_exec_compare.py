from datetime import time, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.kr_session_replay.book_tape import read_book_tape
from app.services.kr_session_replay.exec_compare import (
    Entry,
    arm_prices,
    outcome,
    replay,
)
from app.services.kr_session_replay.segments import at_kst
from scripts import exec_compare_kr_mock as cli
from scripts.exec_compare_kr_report import aggregate
from tests.services.kr_session_replay.test_book_tape import (
    DAY,
    SYMBOL,
    book_line,
    krx_line,
    record,
    resync_line,
    write_tape,
)

pytestmark = pytest.mark.unit
D = Decimal


def test_pair_prices_share_one_plan_and_respect_cap():
    start = at_kst(DAY, time(16))
    entry = Entry(1, SYMBOL, D(100), D(105), start, start + timedelta(minutes=1))
    assert arm_prices(entry, D(103)) == (D(100), D(103))
    assert arm_prices(entry, D(106)) == (D(100), D(105))


@pytest.mark.parametrize("gap", [False, True])
def test_nxt_tape_replays_arms_and_preserves_unknown(tmp_path, gap):
    start = at_kst(DAY, time(16))
    end = at_kst(DAY, time(16, 5))
    lines = [book_line(time(16), [(103, 1)], [(99, 1)])]
    if gap:
        lines.append(resync_line(time(16, 2)))
    lines.append(krx_line(time(16, 4, 30)))
    write_tape(tmp_path, lines)
    tape = read_book_tape(tmp_path, DAY, [SYMBOL])[SYMBOL]
    ask, ((p_price, p), (m_price, m)) = replay(
        Entry(1, SYMBOL, D(100), D(105), start, end),
        tape,
        opens_at=start,
        closes_at=end,
        observed_at=end,
    )
    assert (ask, p_price, m_price) == (D(103), D(100), D(103))
    assert m.status == "fillable"
    assert m.fill.at == start
    assert m.fill.price == D(103)
    assert p.status == ("undeterminable" if gap else "not_fillable")
    groups = aggregate([{"venue": "nxt_after", "arm": "passive", "status": p.status}])
    assert groups[0]["unfilled"] == int(not gap)
    assert groups[0]["fill_rate"] == (None if gap else 0)


def test_outcomes_use_venue_minutes_and_leave_unknown_cost_empty():
    close = at_kst(DAY, time(15, 30))
    fill = close - timedelta(minutes=7)
    bars = [
        SimpleNamespace(venue="KRX", start=fill + timedelta(minutes=5), close=D(104)),
        SimpleNamespace(venue="NTX", start=close, close=D(999)),
        SimpleNamespace(
            venue="KRX",
            start=close,
            close=D(106),
            revised_close=D(107),
            revised_at=close + timedelta(minutes=1),
            retrieved_at=close,
        ),
    ]
    values = {
        "decision_price": D(100),
        "bars": bars,
        "venue": "KRX",
        "closes_at": close,
        "next_close": D(110),
    }
    filled = outcome(status="fillable", fill_at=fill, fill_price=D(102), **values)
    assert (filled["drift_5m"], filled["drift_30m"], filled["drift_close"]) == (
        2,
        None,
        5,
    )
    missed = outcome(status="not_fillable", fill_at=None, fill_price=None, **values)
    assert (missed["missed_close"], missed["missed_d1"]) == (7, 10)
    unknown = outcome(status="undeterminable", fill_at=None, fill_price=None, **values)
    assert all(value is None for value in unknown.values())


def test_refused_gate_and_preview_precede_network(monkeypatch):
    from app.services import kiwoom_mock_place

    monkeypatch.setattr(
        kiwoom_mock_place, "mock_config_error", lambda: {"success": False}
    )
    place = AsyncMock(side_effect=AssertionError("place reached"))
    quote = AsyncMock(side_effect=AssertionError("quote reached"))
    monkeypatch.setattr(kiwoom_mock_place, "place_kiwoom_mock_order", place)
    monkeypatch.setattr(cli, "fresh_ask", quote)
    assert cli.main(["--once", "--confirm"]) == 2
    assert cli.main(["--once", "--dry-run"]) == 0
    place.assert_not_called()
    quote.assert_not_called()


@pytest.mark.asyncio
async def test_claim_freezes_both_arms_on_restart(tmp_path, monkeypatch):
    from contextlib import closing

    start = at_kst(DAY, time(10))
    end = at_kst(DAY, time(15, 30))
    monkeypatch.setattr(cli, "now", lambda: start)
    plan = SimpleNamespace(
        id=1,
        symbol=SYMBOL,
        price_lower=D(100),
        price_upper=D(105),
        valid_until=end,
        plan_version=2,
    )
    place = AsyncMock(return_value={"success": True})
    with closing(cli.journal_at(tmp_path / "journal")) as journal:
        await cli.send_pair(journal, plan, D(103), start, end, place)
    with closing(cli.journal_at(tmp_path / "journal")) as journal:
        await cli.send_pair(journal, plan, D(104), start, end, place)
    calls = [call.kwargs for call in place.await_args_list]
    assert [(call["price"], call["quantity"]) for call in calls] == [(100, 1), (103, 1)]
    assert [call["strategy"].split(".")[-1] for call in calls] == [
        "passive",
        "marketable",
    ]
    assert calls[0]["rung"] != calls[1]["rung"]


def test_replay_cli_cannot_confirm_and_tape_is_offline(tmp_path, capsys):
    start = at_kst(DAY, time(16))
    end = at_kst(DAY, time(16, 5))
    write_tape(
        tmp_path,
        [book_line(time(16), [(103, 1)], [(99, 1)]), krx_line(time(16, 4, 30))],
    )
    plan = tmp_path / "plan.json"
    import json

    plan.write_text(
        json.dumps(
            {
                "plan_id": 1,
                "symbol": SYMBOL,
                "price": "100",
                "upper": "105",
                "decided_at": start.isoformat(),
                "expires_at": end.isoformat(),
            }
        )
    )
    args = [
        "--replay",
        "--session",
        "nxt_after",
        "--plan",
        str(plan),
        "--tape-root",
        str(tmp_path),
    ]
    with pytest.raises(SystemExit, match="2"):
        cli.main([*args, "--confirm"])
    assert cli.main(args) == 0
    assert [
        json.loads(line)["status"] for line in capsys.readouterr().out.splitlines()
    ] == [
        "not_fillable",
        "fillable",
    ]


@pytest.mark.asyncio
async def test_only_proven_pending_order_is_cancelled_once(tmp_path, monkeypatch):
    from contextlib import closing

    monkeypatch.setattr(cli, "now", lambda: at_kst(DAY, time(10)))
    order = SimpleNamespace(
        client_order_id="client-1",
        broker_order_id="1234567",
        trading_day=DAY.strftime("%Y%m%d"),
    )
    row = {"correlation": "plan-1:P", "symbol": SYMBOL}
    cancel = AsyncMock(
        return_value={"success": True, "broker_response": {"ord_no": "1234568"}}
    )
    reconcile = AsyncMock()
    ack = AsyncMock()

    def result(verdict, broker_id=order.broker_order_id):
        return {
            "success": True,
            "reconciled": [
                {
                    "client_order_id": order.client_order_id,
                    "broker_order_id": broker_id,
                    "verdict": verdict,
                }
            ],
        }

    reconcile.side_effect = [
        result("pending", "different-order"),
        result("pending"),
        result("pending"),
        result("cancelled"),
    ]
    with closing(cli.journal_at(tmp_path / "journal")) as journal:
        await cli.finish_order(journal, row, order, cancel, reconcile, ack)
        cancel.assert_not_called()
        await cli.finish_order(journal, row, order, cancel, reconcile, ack)
        assert journal.execute("SELECT status FROM evidence").fetchall() == []
        await cli.finish_order(journal, row, order, cancel, reconcile, ack)
        assert journal.execute("SELECT status FROM evidence").fetchall() == [
            ("not_fillable",)
        ]
    assert ack.await_args.kwargs == {
        "original_client_order_id": "client-1",
        "child_order_id": "1234568",
    }
    cancel.assert_awaited_once_with(
        order_id=order.broker_order_id, symbol=SYMBOL, cancel_quantity=1
    )


@pytest.mark.asyncio
async def test_preview_cancel_receipt_cannot_authorize_a_ledger_write():
    from app.services.kiwoom_mock_reconcile import kiwoom_mock_reconcile_orders_impl

    with pytest.raises(ValueError, match="KR dry-run only"):
        await kiwoom_mock_reconcile_orders_impl(
            dry_run=False, preview_client_order_id="client-1"
        )


@pytest.mark.asyncio
async def test_transport_wait_can_expire_the_quote_before_dispatch(
    tmp_path, monkeypatch
):
    from contextlib import closing

    import httpx

    from app.services.brokers.kiwoom import constants
    from app.services.brokers.kiwoom.client import (
        KiwoomMockClient,
        KiwoomPreDispatchError,
    )
    from app.services.kiwoom_mock_place import _post_with_edge_hook

    start = at_kst(DAY, time(10))
    moment = start
    end = start + timedelta(minutes=1)
    monkeypatch.setattr(cli, "now", lambda: moment)
    plan = SimpleNamespace(
        id=1,
        symbol=SYMBOL,
        price_lower=D(100),
        price_upper=D(105),
        valid_until=end,
        plan_version=1,
    )
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"return_code": 0})

    client = KiwoomMockClient(
        base_url=constants.MOCK_BASE_URL,
        app_key="test",
        app_secret="test",
        account_no="12345678",
    )
    client.set_transport_for_test(httpx.MockTransport(respond), token="test")

    async def wait(_api):
        nonlocal moment
        moment = start + timedelta(seconds=11)

    monkeypatch.setattr(client, "_before_api_dispatch", wait)

    async def place(*, pre_send_hook, **_kwargs):
        async def post():
            return await client.post_api(api_id="test", path="/api/dostk/ordr", body={})

        edge = (
            pre_send_hook
            if getattr(pre_send_hook, "run_at_transport_edge", False)
            else None
        )
        if edge is None:
            await pre_send_hook()
        try:
            return await _post_with_edge_hook(post, edge)
        except KiwoomPreDispatchError:
            return {"success": False}

    with closing(cli.journal_at(tmp_path / "journal")) as journal:
        await cli.send_pair(journal, plan, D(103), start, end, place)
    assert requests == []


def test_invalid_config_is_rejected_before_journal_or_book(tmp_path, monkeypatch):
    from app.core import db as db_module
    from app.services import kiwoom_mock_place
    from app.services.brokers.kiwoom.client import KiwoomEndpointError

    monkeypatch.setattr(kiwoom_mock_place, "mock_config_error", lambda: None)

    def invalid():
        raise KiwoomEndpointError("invalid")

    monkeypatch.setattr(kiwoom_mock_place, "new_kiwoom_mock_client", invalid)

    def refuse_db():
        raise AssertionError("DB session reached")

    monkeypatch.setattr(db_module, "AsyncSessionLocal", refuse_db)
    quote = AsyncMock(side_effect=AssertionError("book reached"))
    monkeypatch.setattr(cli, "fresh_ask", quote)
    journal = tmp_path / "journal"
    assert cli.main(["--once", "--confirm", "--journal", str(journal)]) == 2
    assert not journal.exists()
    quote.assert_not_called()


@pytest.mark.asyncio
async def test_expiry_snapshot_and_historical_read_only_cleanup(tmp_path, monkeypatch):
    from contextlib import closing

    from app.services.kiwoom_mock_order_ledger_service import (
        KiwoomMockOrderLedgerService,
    )

    start = at_kst(DAY, time(10))
    expiry = start + timedelta(seconds=2)
    tomorrow = expiry + timedelta(days=1)
    plan = SimpleNamespace(
        id=1,
        symbol=SYMBOL,
        price_lower=D(100),
        price_upper=D(105),
        valid_until=expiry,
        plan_version=1,
    )
    order = SimpleNamespace(
        account_mode="kiwoom_mock",
        operation_kind="place",
        trading_day=DAY.strftime("%Y%m%d"),
        symbol=SYMBOL,
        broker_order_id="1234567",
        status="accepted",
    )
    monkeypatch.setattr(
        KiwoomMockOrderLedgerService, "get_order", AsyncMock(return_value=order)
    )
    finish = AsyncMock(return_value=False)
    monkeypatch.setattr(cli, "finish_order", finish)
    db = SimpleNamespace(scalar=AsyncMock(return_value=None))
    cancel = AsyncMock()
    reconcile = AsyncMock()
    monkeypatch.setattr(cli, "now", lambda: start)
    with closing(cli.journal_at(tmp_path / "journal")) as journal:
        await cli.send_pair(
            journal, plan, D(103), start, expiry, AsyncMock(return_value={})
        )
        snapshots = iter(
            [expiry - timedelta(microseconds=1), expiry, expiry, expiry, expiry]
        )
        monkeypatch.setattr(cli, "now", lambda: next(snapshots))
        result = await cli.observed_rows(
            db, journal, cancel=cancel, reconcile=reconcile
        )
        assert result == [{"deadline": expiry}, {"deadline": expiry}]
        assert finish.await_count == 2
        assert all(
            call.args[3] is None and call.kwargs["expiry"] == expiry
            for call in finish.await_args_list
        )
        finish.reset_mock()
        monkeypatch.setattr(cli, "now", lambda: tomorrow)
        result = await cli.observed_rows(
            db, journal, cancel=cancel, reconcile=reconcile
        )
        assert len(result) == 2 and all("unresolved" in row for row in result)
        assert all(call.args[3] is None for call in finish.await_args_list)


@pytest.mark.asyncio
async def test_report_binds_mock_fill_and_excludes_late_or_untimed_fills(
    tmp_path, monkeypatch
):
    from contextlib import closing

    from app.services.kiwoom_execution_ledger import (
        build_kiwoom_execution_ledger_upsert,
    )
    from app.services.kiwoom_mock_order_ledger_service import (
        KiwoomMockOrderLedgerService,
    )
    from app.services.kr_session_replay import reader
    from app.services.market_events import session_calendar

    start = at_kst(DAY, time(10))
    expiry = start + timedelta(minutes=1)
    plan = SimpleNamespace(
        id=1,
        symbol=SYMBOL,
        price_lower=D(100),
        price_upper=D(105),
        valid_until=expiry,
        plan_version=1,
    )
    order = SimpleNamespace(
        account_mode="kiwoom_mock",
        operation_kind="place",
        trading_day=DAY.strftime("%Y%m%d"),
        symbol=SYMBOL,
        broker_order_id="1234567",
        status="accepted",
    )
    monkeypatch.setattr(
        KiwoomMockOrderLedgerService, "get_order", AsyncMock(return_value=order)
    )
    monkeypatch.setattr(reader, "minute_bars", AsyncMock(return_value={SYMBOL: []}))
    monkeypatch.setattr(reader, "official_closes", AsyncMock(return_value={}))
    monkeypatch.setattr(session_calendar, "next_trading_session", lambda *_: None)
    monkeypatch.setattr(cli, "now", lambda: start)

    def db_for(first, second):
        def fill_query(stmt):
            checked = stmt.compile()
            assert "execution_ledger.correlation_id" in str(stmt)
            assert "mock" in checked.params.values()
            assert "kiwoom_mock" not in checked.params.values()
            return next(fills)

        fills = iter((first, second))
        return SimpleNamespace(scalar=AsyncMock(side_effect=fill_query))

    def fill(at, basis):
        return SimpleNamespace(
            filled_qty=D(1), filled_price=D(103), filled_at=at, filled_at_basis=basis
        )

    observed = build_kiwoom_execution_ledger_upsert(
        ledger_id=1,
        broker_order_id="1234567",
        symbol=SYMBOL,
        side="buy",
        trading_day=order.trading_day,
        previous_filled_qty=D(0),
        filled_quantity=1,
        average_price=103,
        observed_at=start,
    )
    with closing(cli.journal_at(tmp_path / "journal")) as journal:
        await cli.send_pair(
            journal, plan, D(103), start, expiry, AsyncMock(return_value={})
        )
        rows = await cli.observed_rows(
            db_for(fill(expiry, "broker_fill_time"), observed), journal
        )
        assert [r["status"] for r in rows] == ["not_fillable", "undeterminable"]
        group = aggregate([rows[1], {**rows[0], "arm": rows[1]["arm"]}])[0]
        assert group["fill_rate"] is None
        assert rows[1]["fill_timing_unknown"] is True
        assert all(r["eventual_execution"] for r in rows)
        rows = await cli.observed_rows(
            db_for(fill(start, "broker_fill_time"), fill(start, "broker_fill_time")),
            journal,
        )
        assert [r["status"] for r in rows] == ["fillable", "fillable"]


@pytest.mark.asyncio
async def test_replay_report_omits_drift_when_earlier_fill_price_is_unknown(
    monkeypatch,
):
    from contextlib import asynccontextmanager

    from app.core import db as db_module
    from app.services.kr_session_replay import reader
    from app.services.market_events import session_calendar
    from scripts.exec_compare_kr_report import read_rows

    start = at_kst(DAY, time(16))
    close = at_kst(DAY, time(20))

    @asynccontextmanager
    async def session():
        yield None

    monkeypatch.setattr(db_module, "AsyncSessionLocal", session)
    monkeypatch.setattr(
        reader,
        "minute_bars",
        AsyncMock(
            return_value={
                SYMBOL: [
                    SimpleNamespace(
                        venue="NTX", start=close - timedelta(minutes=1), close=D(110)
                    ),
                ]
            }
        ),
    )
    monkeypatch.setattr(session_calendar, "next_trading_session", lambda *_: None)
    row = {
        "symbol": SYMBOL,
        "status": "fillable",
        "decided_at": start.isoformat(),
        "closes_at": close.isoformat(),
        "decision_price": "101",
        "fill_at": start.isoformat(),
        "fill_price": "102",
        "unobserved_before_fill": True,
    }
    args = SimpleNamespace(journal=None, with_minutes=True)
    rows = await read_rows(args, [row])
    assert rows[0]["status"] == "fillable"
    assert rows[0]["drift_close"] is None


@pytest.mark.asyncio
async def test_unresolved_expiry_retries_reads_then_returns_failure(
    tmp_path, monkeypatch
):
    from contextlib import asynccontextmanager

    from app.core import db as db_module
    from app.services import kiwoom_mock_place
    from app.services.market_events import session_calendar

    @asynccontextmanager
    async def session():
        yield None

    monkeypatch.setattr(db_module, "AsyncSessionLocal", session)
    monkeypatch.setattr(kiwoom_mock_place, "mock_config_error", lambda: None)
    monkeypatch.setattr(kiwoom_mock_place, "new_kiwoom_mock_client", lambda: None)
    monkeypatch.setattr(session_calendar, "regular_session_bounds", lambda *_: None)
    scan = AsyncMock(return_value=[{"unresolved": "plan:passive"}])
    sleep = AsyncMock()
    monkeypatch.setattr(cli, "observed_rows", scan)
    monkeypatch.setattr(cli.asyncio, "sleep", sleep)
    args = SimpleNamespace(confirm=True, journal=tmp_path / "journal", limit=1)
    assert await cli.once(args) == 3
    assert scan.await_count == 5
    assert sleep.await_count == 3


@pytest.mark.parametrize("affected", [True, False])
def test_rejected_nxt_frame_cannot_prove_a_missed_fill(tmp_path, affected):
    start = at_kst(DAY, time(16))
    end = start + timedelta(minutes=5)
    write_tape(
        tmp_path,
        [
            book_line(time(16), [(103, 1)], [(99, 1)]),
            book_line(
                time(16, 2),
                (),
                (),
                symbol=SYMBOL if affected else "005930",
                raw="0|H0NXASP0|001|truncated",
            ),
            krx_line(time(16, 4, 30)),
        ],
    )
    tape = read_book_tape(tmp_path, DAY, [SYMBOL])[SYMBOL]
    _, ((_, passive), (_, marketable)) = replay(
        Entry(1, SYMBOL, D(100), D(105), start, end),
        tape,
        opens_at=start,
        closes_at=end,
        observed_at=end,
    )
    assert marketable.status == "fillable"
    assert passive.status == ("undeterminable" if affected else "not_fillable")
    if affected:
        assert passive.reason == "rejected_book_in_window"


@pytest.mark.parametrize("truncated", [False, True])
def test_rejected_batch_marks_non_envelope_symbol(tmp_path, truncated):
    start = at_kst(DAY, time(16))
    end = start + timedelta(minutes=5)
    first = record("005930", "160200", [(103, 1)], [(99, 1)])
    second = record(SYMBOL, "160200", [(103, 1)], [(99, 1)])
    second[3] = "bad"
    payload = first + (second[:-1] if truncated else second)
    write_tape(
        tmp_path,
        [
            book_line(time(16), [(103, 1)], [(99, 1)]),
            book_line(
                time(16, 2),
                (),
                (),
                symbol="005930",
                raw="0|H0NXASP0|002|" + "^".join(payload),
            ),
            krx_line(time(16, 4, 30)),
        ],
    )
    tape = read_book_tape(tmp_path, DAY, [SYMBOL])[SYMBOL]
    _, ((_, passive), (_, marketable)) = replay(
        Entry(1, SYMBOL, D(100), D(105), start, end),
        tape,
        opens_at=start,
        closes_at=end,
        observed_at=end,
    )
    assert (passive.status, marketable.status) == ("undeterminable", "fillable")


@pytest.mark.asyncio
async def test_cleanup_remembers_proven_no_dispatch_but_keeps_ambiguous_arm(
    tmp_path, monkeypatch
):
    from contextlib import closing

    from app.services.kiwoom_mock_order_ledger_service import (
        KiwoomMockOrderLedgerService,
    )

    start = at_kst(DAY, time(10))
    expiry = start + timedelta(minutes=1)
    plan = SimpleNamespace(
        id=1,
        symbol=SYMBOL,
        price_lower=D(100),
        price_upper=D(105),
        valid_until=expiry,
        plan_version=1,
    )
    monkeypatch.setattr(
        KiwoomMockOrderLedgerService, "get_order", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(cli, "now", lambda: start)
    no_send = {
        "status": "not_submitted",
        "success": False,
        "dispatch_started": False,
        "reconcile_required": False,
    }
    ambiguous = {**no_send, "reconcile_required": True, "existing_ledger_status": None}
    path = tmp_path / "journal"
    with closing(cli.journal_at(path)) as journal:
        await cli.send_pair(
            journal,
            plan,
            D(103),
            start,
            expiry,
            AsyncMock(side_effect=[no_send, ambiguous]),
        )
    monkeypatch.setattr(cli, "now", lambda: expiry)
    with closing(cli.journal_at(path)) as journal:
        result = await cli.observed_rows(None, journal, reconcile=AsyncMock())
    assert len(result) == 1
    assert result[0]["unresolved"].endswith(":marketable")


@pytest.mark.asyncio
@pytest.mark.parametrize("before_deadline", [True, False])
async def test_fill_preview_requires_receipt_before_expiry(
    tmp_path, monkeypatch, before_deadline
):
    from contextlib import closing

    expiry = at_kst(DAY, time(10))
    order = SimpleNamespace(client_order_id="client-1", broker_order_id="order-1")
    row = {"correlation": "plan:passive", "symbol": SYMBOL}

    async def reconcile(**_kwargs):
        received = expiry - timedelta(seconds=1) if before_deadline else expiry
        monkeypatch.setattr(cli, "now", lambda: received)
        return {
            "success": True,
            "reconciled": [
                {
                    "client_order_id": order.client_order_id,
                    "broker_order_id": order.broker_order_id,
                    "verdict": "filled",
                    "filled_qty": 1,
                    "avg_price": 103,
                }
            ],
        }

    with closing(cli.journal_at(tmp_path / "journal")) as journal:
        assert await cli.finish_order(
            journal, row, order, None, reconcile, AsyncMock(), expiry=expiry
        )
        assert journal.execute(
            "SELECT status, fill_price FROM evidence"
        ).fetchall() == [("fillable" if before_deadline else "undeterminable", "103")]
