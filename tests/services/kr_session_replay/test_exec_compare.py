import json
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
        arm = cli.TrackedArm(row, cli.now(), order)
        assert await cli.preview_batch(journal, [arm], reconcile) == []
        cancel.assert_not_called()
        pending = await cli.preview_batch(journal, [arm], reconcile)
        assert await cli.cancel_arm(journal, pending[0], cancel, ack)
        assert await cli.preview_batch(journal, [arm], reconcile) == [arm]
        assert journal.execute("SELECT status FROM evidence").fetchall() == []
        assert not await cli.cancel_arm(journal, arm, cancel, ack)
        await cli.preview_batch(journal, [arm], reconcile)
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
            dry_run=False, preview_client_order_ids={"client-1"}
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

    start = at_kst(DAY, time(10))
    expiry = start + timedelta(seconds=2)
    await make_tick_pairs(tmp_path, monkeypatch, start, [(SYMBOL, expiry)])
    cancel = AsyncMock()
    reconcile = AsyncMock(
        side_effect=lambda **kw: pending_result(kw["preview_client_order_ids"])
    )
    with closing(cli.journal_at(tmp_path / "journal")) as journal:
        snapshots = iter([expiry - timedelta(microseconds=1), expiry])
        monkeypatch.setattr(cli, "now", lambda: next(snapshots, expiry))
        waiting = await cli.tick(
            None,
            journal,
            cancel=cancel,
            reconcile=reconcile,
            record_cancel_ack=AsyncMock(),
        )
        assert waiting == [{"deadline": expiry}, {"deadline": expiry}]
        reconcile.assert_not_awaited()
        monkeypatch.setattr(cli, "now", lambda: expiry + timedelta(days=1))
        waiting = await cli.tick(
            None,
            journal,
            cancel=cancel,
            reconcile=reconcile,
            record_cancel_ack=AsyncMock(),
        )
        assert len(waiting) == 2 and all("unresolved" in row for row in waiting)
        assert reconcile.await_count == 1
        cancel.assert_not_called()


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
            assert "execution_ledger.quarantined_at IS NULL" in str(stmt)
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
    monkeypatch.setattr(cli, "tick", scan)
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
    assert passive.status == "undeterminable"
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
        result = await cli.tick(
            None,
            journal,
            cancel=AsyncMock(),
            reconcile=AsyncMock(),
            record_cancel_ack=AsyncMock(),
        )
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
        arm = cli.TrackedArm(row, expiry, order)
        assert await cli.preview_batch(journal, [arm], reconcile) == []
        assert arm.settled
        assert journal.execute(
            "SELECT status, fill_price FROM evidence"
        ).fetchall() == [("fillable" if before_deadline else "undeterminable", "103")]


@pytest.mark.parametrize(
    "malformation", ["width_alias", "singleton_count", "torn", "bad_clock"]
)
def test_unreadable_nxt_line_preserves_market_wide_gap(tmp_path, malformation):
    start = at_kst(DAY, time(16))
    end = start + timedelta(minutes=5)
    first = record("005930", "160200", [(103, 1)], [(99, 1)])
    second = record(SYMBOL, "160200", [(103, 1)], [(99, 1)])
    first[3] = "bad"
    if malformation == "width_alias":
        damaged = book_line(
            time(16, 2),
            (),
            (),
            symbol="005930",
            raw="0|H0NXASP0|002|" + "^".join((first + second)[:-6]),
        )
    elif malformation == "singleton_count":
        damaged = book_line(
            time(16, 2),
            (),
            (),
            symbol="005930",
            raw="0|H0NXASP0|001|" + "^".join(first + second),
        )
    elif malformation == "torn":
        damaged = '{"kind":"book",'
    else:
        payload = json.loads(
            book_line(time(16, 2), [(103, 1)], [(99, 1)], symbol="005930")
        )
        payload["received_at"] = "bad clock"
        damaged = json.dumps(payload)
    directory = tmp_path / start.date().isoformat()
    directory.mkdir()
    (directory / "kr.jsonl").write_text(
        "\n".join(
            [
                book_line(time(16), [(103, 1)], [(99, 1)]),
                damaged,
                krx_line(time(16, 4, 30)),
                "",
            ]
        )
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


def pending_result(ids, verdict="pending"):
    return {
        "success": True,
        "reconciled": [
            {
                "client_order_id": key,
                "broker_order_id": f"broker-{key}",
                "verdict": verdict,
                **({"filled_qty": 1, "avg_price": 103} if verdict == "filled" else {}),
            }
            for key in ids
        ],
    }


async def make_tick_pairs(tmp_path, monkeypatch, start, plans):
    from contextlib import closing

    from app.services.kiwoom_mock_order_ledger_service import (
        KiwoomMockOrderLedgerService,
    )

    def get_order(key):
        return SimpleNamespace(
            client_order_id=key,
            broker_order_id=f"broker-{key}",
            status="accepted",
            trading_day=DAY.strftime("%Y%m%d"),
            account_mode="kiwoom_mock",
            operation_kind="place",
            symbol=symbol_by_key[key],
        )

    from app.services.kiwoom_mock_order_ledger_service import build_client_order_id

    symbol_by_key = {}
    monkeypatch.setattr(cli, "now", lambda: start)
    monkeypatch.setattr(
        KiwoomMockOrderLedgerService, "get_order", AsyncMock(side_effect=get_order)
    )
    with closing(cli.journal_at(tmp_path / "journal")) as journal:
        for index, (symbol, expiry) in enumerate(plans, start=1):
            plan = SimpleNamespace(
                id=index,
                symbol=symbol,
                price_lower=D(100),
                price_upper=D(105),
                valid_until=expiry,
                plan_version=1,
            )
            await cli.send_pair(
                journal, plan, D(103), start, expiry, AsyncMock(return_value={})
            )
        rows = [
            row
            for (payload,) in journal.execute("SELECT payload FROM pairs")
            for row in json.loads(payload)
        ]
        for row in rows:
            key = build_client_order_id(
                symbol=row["symbol"],
                side="buy",
                quantity=1,
                price=int(Decimal(row["limit"])),
                exchange="KRX",
                trading_day=DAY.strftime("%Y%m%d"),
                rung=row["correlation"],
            )
            symbol_by_key[key] = row["symbol"]
    return symbol_by_key


@pytest.mark.asyncio
async def test_tick_batches_and_cancels_expired_arms_before_second_scan(
    tmp_path, monkeypatch
):
    from contextlib import closing

    start = at_kst(DAY, time(9, 59))
    expired = at_kst(DAY, time(10))
    future = at_kst(DAY, time(10, 5))
    symbols = await make_tick_pairs(
        tmp_path, monkeypatch, start, [("000660", future), ("005930", expired)]
    )
    monkeypatch.setattr(cli, "now", lambda: expired)
    calls = []

    async def reconcile(**kwargs):
        ids = kwargs.get("preview_client_order_ids")
        if ids is None:
            ids = {kwargs["preview_client_order_id"]}
        calls.append(("scan", len(ids)))
        confirmations = sum(kind == "cancel" for kind, _ in calls)
        return pending_result(ids, "cancelled" if confirmations >= 2 else "pending")

    async def cancel(**kwargs):
        calls.append(("cancel", symbols[kwargs["order_id"].removeprefix("broker-")]))
        return {"success": True, "broker_response": {"ord_no": str(len(calls))}}

    with closing(cli.journal_at(tmp_path / "journal")) as journal:
        runner = getattr(cli, "tick", cli.observed_rows)
        waiting = await runner(
            None,
            journal,
            cancel=cancel,
            reconcile=reconcile,
            record_cancel_ack=AsyncMock(),
        )
    assert calls == [
        ("scan", 4),
        ("cancel", "005930"),
        ("cancel", "005930"),
        ("scan", 2),
    ]
    assert waiting == [{"deadline": future}, {"deadline": future}]


@pytest.mark.asyncio
async def test_periodic_tick_records_fill_after_first_look_and_before_expiry(
    tmp_path, monkeypatch
):
    from contextlib import closing

    start = at_kst(DAY, time(10))
    expiry = start + timedelta(minutes=5)
    await make_tick_pairs(tmp_path, monkeypatch, start, [(SYMBOL, expiry)])
    sequence = iter(["pending", "filled"])
    reconcile = AsyncMock(
        side_effect=lambda **kw: pending_result(
            kw["preview_client_order_ids"], next(sequence)
        )
    )
    cancel = AsyncMock()
    with closing(cli.journal_at(tmp_path / "journal")) as journal:
        waiting = await cli.tick(
            None,
            journal,
            cancel=cancel,
            reconcile=reconcile,
            record_cancel_ack=AsyncMock(),
        )
        assert waiting == [{"deadline": expiry}, {"deadline": expiry}]
        assert cli.next_wake(start, expiry) == start + timedelta(seconds=30)
        assert cli.next_wake(
            expiry - timedelta(seconds=15), expiry
        ) == expiry - timedelta(seconds=10)
        assert cli.next_wake(expiry - timedelta(seconds=10), expiry) == expiry
        monkeypatch.setattr(cli, "now", lambda: start + timedelta(minutes=1))
        waiting = await cli.tick(
            None,
            journal,
            cancel=cancel,
            reconcile=reconcile,
            record_cancel_ack=AsyncMock(),
        )
        assert waiting == []
        assert (
            journal.execute("SELECT status, fill_price FROM evidence").fetchall()
            == [("fillable", "103")] * 2
        )
    cancel.assert_not_called()


@pytest.mark.asyncio
async def test_timed_out_preview_leaves_no_evidence_and_expiry_tick_cancels(
    tmp_path, monkeypatch
):
    from asyncio import sleep
    from contextlib import closing

    start = at_kst(DAY, time(10))
    expiry = start + timedelta(minutes=1)
    await make_tick_pairs(tmp_path, monkeypatch, start, [(SYMBOL, expiry)])
    monkeypatch.setattr(cli, "now", lambda: expiry - timedelta(milliseconds=10))
    calls = []

    async def reconcile(**kwargs):
        calls.append("scan")
        ids = kwargs.get("preview_client_order_ids") or {
            kwargs["preview_client_order_id"]
        }
        if len(calls) == 1:
            await sleep(0.05)
            return pending_result(ids, "filled")
        return pending_result(ids, "cancelled" if "cancel" in calls else "pending")

    async def cancel(**_kwargs):
        calls.append("cancel")
        return {}

    with closing(cli.journal_at(tmp_path / "journal")) as journal:
        runner = getattr(cli, "tick", cli.observed_rows)
        waiting = await runner(
            None,
            journal,
            cancel=cancel,
            reconcile=reconcile,
            record_cancel_ack=AsyncMock(),
        )
        assert waiting == [{"deadline": expiry}, {"deadline": expiry}]
        assert journal.execute("SELECT status FROM evidence").fetchall() == []
        monkeypatch.setattr(cli, "now", lambda: expiry)
        assert (
            await cli.tick(
                None,
                journal,
                cancel=cancel,
                reconcile=reconcile,
                record_cancel_ack=AsyncMock(),
            )
            == []
        )
    assert calls == ["scan", "scan", "cancel", "cancel", "scan"]


@pytest.mark.asyncio
async def test_once_wakes_for_fill_evidence_before_expiry(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager, closing

    from app.core import db as db_module
    from app.services import kiwoom_mock_place, kiwoom_mock_reconcile
    from app.services.market_events import session_calendar

    start = at_kst(DAY, time(10))
    expiry = start + timedelta(minutes=5)
    await make_tick_pairs(tmp_path, monkeypatch, start, [(SYMBOL, expiry)])
    moment = start
    sleeps = []

    @asynccontextmanager
    async def db_session():
        yield None

    async def sleep(seconds):
        nonlocal moment
        sleeps.append(seconds)
        moment += timedelta(seconds=seconds)

    async def reconcile(**kwargs):
        ids = kwargs.get("preview_client_order_ids") or {
            kwargs["preview_client_order_id"]
        }
        verdict = "filled" if moment >= start + timedelta(minutes=1) else "pending"
        return pending_result(ids, verdict)

    monkeypatch.setattr(cli, "now", lambda: moment)
    monkeypatch.setattr(cli.asyncio, "sleep", sleep)
    monkeypatch.setattr(db_module, "AsyncSessionLocal", db_session)
    monkeypatch.setattr(kiwoom_mock_place, "mock_config_error", lambda: None)
    monkeypatch.setattr(kiwoom_mock_place, "new_kiwoom_mock_client", lambda: None)
    monkeypatch.setattr(session_calendar, "regular_session_bounds", lambda *_: None)
    monkeypatch.setattr(
        kiwoom_mock_reconcile, "kiwoom_mock_reconcile_orders_impl", reconcile
    )
    journal_path = tmp_path / "journal"
    args = SimpleNamespace(confirm=True, journal=journal_path, limit=1)
    result = await cli.once(args)
    assert result == 0
    assert sleeps == [30, 30]
    with closing(cli.journal_at(journal_path)) as journal:
        assert (
            journal.execute("SELECT status FROM evidence").fetchall()
            == [("fillable",)] * 2
        )


@pytest.mark.parametrize(
    "envelope",
    [
        "missing_venue",
        "wrong_tr",
        "wrong_venue",
        "no_identifiers",
        "unknown_identifiers",
        "wrong_market",
        "wrong_kind",
        "krx",
    ],
)
def test_nxt_identity_uncertainty_does_not_supply_coverage(tmp_path, envelope):
    start = at_kst(DAY, time(16))
    end = start + timedelta(minutes=5)
    payload = json.loads(book_line(time(16, 2), [(99, 1)], [(98, 1)]))
    if envelope == "missing_venue":
        del payload["venue"]
        payload["raw"] = "0|H0NXASP0|001|truncated"
    elif envelope == "wrong_tr":
        payload["tr"] = "H0STASP0"
    elif envelope == "wrong_venue":
        payload["venue"] = "KRX"
    elif envelope == "no_identifiers":
        for key in ("venue", "tr", "raw"):
            del payload[key]
    elif envelope == "unknown_identifiers":
        payload.update(venue="broken", tr="broken", raw="broken")
    elif envelope == "wrong_market":
        payload["market"] = "us"
    elif envelope == "wrong_kind":
        payload["kind"] = "trade"
    else:
        payload = json.loads(krx_line(time(16, 2)))
    write_tape(
        tmp_path,
        [
            book_line(time(16), [(103, 1)], [(99, 1)]),
            json.dumps(payload),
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
    assert passive.status == ("not_fillable" if envelope == "krx" else "undeterminable")
    group = aggregate(
        [{"venue": "nxt_after", "arm": "passive", "status": passive.status}]
    )[0]
    assert group["unfilled"] == int(envelope == "krx")
