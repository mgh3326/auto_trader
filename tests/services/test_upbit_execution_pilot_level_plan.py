"""hk 8442: Upbit P1 ``--level-plan-id`` — plan picks the market, waits for its trigger."""

from datetime import timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from app.services import upbit_execution_pilot as pilot
from app.services.upbit_execution_pilot_journal import Journal
from scripts import upbit_execution_pilot as cli
from tests.services.test_upbit_execution_pilot import NOW, FakeJournal


def _plan(**overrides):
    row = {
        "id": 77,
        "market": "upbit",
        "symbol": "KRW-ETH",
        "plan_version": 2,
        "state": "active",
        "side": "buy",
        "mock_only": False,
        "account_type": "live",
        "valid_until": NOW + timedelta(days=1),
        "batch_id": 5,
        "buy_limit_price": Decimal("4500000"),
        "invalidation_price": Decimal("4200000"),
        "stop_price": Decimal("4100000"),
        "scoring_run_id": "11111111-1111-4111-8111-111111111111",
        "observed_at": NOW,
    }
    row.update(overrides)
    return row


def _loader(row):
    async def load(plan_id):
        return row

    return load


@pytest.fixture
def live_env(monkeypatch):
    from app.mcp_server.tooling import order_execution
    from app.services import upbit_orderbook
    from app.services.brokers.upbit import client, orders
    from app.services.strategy_sleeves import account_binding

    monkeypatch.setenv(pilot.ENABLE, "true")
    monkeypatch.setattr(pilot, "now", lambda: NOW)
    monkeypatch.setattr(
        account_binding, "configured_upbit_account_ref", lambda: "account"
    )
    monkeypatch.setattr(
        client, "fetch_my_coins", AsyncMock(return_value=[{"currency": "KRW"}])
    )
    book = {
        "market": "KRW-ETH",
        "timestamp": int(NOW.timestamp() * 1000),
        "orderbook_units": [{"bid_price": 4499000, "ask_price": 4500000}],
    }
    fetch_book = AsyncMock(return_value=book)
    monkeypatch.setattr(upbit_orderbook, "fetch_orderbook", fetch_book)
    monkeypatch.setattr(orders, "fetch_pending_orders", AsyncMock(return_value=[]))
    lookup = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr(orders, "fetch_order_by_identifier", lookup)
    sent = []

    async def place(**kwargs):
        if kwargs["dry_run"]:
            return {"approval_hash": "synthetic-approval"}
        await kwargs["pre_send_hook"]()
        sent.append(kwargs)
        raise TimeoutError

    monkeypatch.setattr(order_execution, "_place_order_impl", place)
    return {"book": book, "fetch_book": fetch_book, "sent": sent, "lookup": lookup}


async def _journal():
    journal = FakeJournal()
    await journal.enroll("account", at=NOW)
    return journal


@pytest.mark.asyncio
async def test_plan_picks_the_market_and_tags_the_buy_claim(live_env):
    journal = await _journal()
    result = await pilot.run_once(
        journal,
        account="account",
        confirm=True,
        level_plan_id=77,
        plan_loader=_loader(_plan()),
    )
    assert result["kind"] == "uncertain"
    live_env["fetch_book"].assert_awaited_with("KRW-ETH")
    claim = next(row for row in await journal.events() if row["kind"] == "claim")
    assert claim["market"] == "KRW-ETH" and claim["side"] == "buy"
    assert Decimal(str(claim["price"])) <= Decimal("4500000")
    assert claim["level_plan_id"] == 77
    assert claim["level_plan_version"] == 2
    assert claim["level_plan_batch_id"] == 5
    assert claim["level_plan_buy_limit_price"] == "4500000"
    assert len(live_env["sent"]) == 1
    assert live_env["sent"][0]["symbol"] == "KRW-ETH"


@pytest.mark.asyncio
async def test_ask_above_the_plan_limit_writes_and_sends_nothing(live_env):
    live_env["book"]["orderbook_units"][0]["ask_price"] = 4501000
    journal = await _journal()
    before = list(await journal.events())
    result = await pilot.run_once(
        journal,
        account="account",
        confirm=True,
        level_plan_id=77,
        plan_loader=_loader(_plan()),
    )
    assert result["state"] == "above_plan_buy_limit"
    assert result["ask"] == "4501000"
    assert result["level_plan"]["level_plan_id"] == 77
    assert await journal.events() == before
    assert live_env["sent"] == []


@pytest.mark.asyncio
async def test_unknown_plan_limit_sends_nothing(live_env):
    journal = await _journal()
    result = await pilot.run_once(
        journal,
        account="account",
        confirm=True,
        level_plan_id=77,
        plan_loader=_loader(_plan(buy_limit_price=None)),
    )
    assert result["state"] == "plan_buy_limit_unknown"
    assert live_env["sent"] == []


@pytest.mark.parametrize(
    ("row", "reason"),
    [
        (None, "plan_not_found"),
        (_plan(market="binance"), "plan_market_mismatch"),
        (_plan(symbol="KRW-XRP"), "symbol_outside_pilot_set"),
        (_plan(mock_only=True, account_type="mock"), "plan_not_live"),
        (_plan(side="reduce"), "plan_not_buy"),
        (_plan(valid_until=NOW - timedelta(seconds=1)), "plan_expired"),
    ],
)
@pytest.mark.asyncio
async def test_refused_plan_writes_and_sends_nothing(live_env, row, reason):
    journal = await _journal()
    before = list(await journal.events())
    result = await pilot.run_once(
        journal,
        account="account",
        confirm=True,
        level_plan_id=77,
        plan_loader=_loader(row),
    )
    assert result == {"state": "level_plan_refused", "reason": reason}
    assert await journal.events() == before
    live_env["fetch_book"].assert_not_awaited()
    assert live_env["sent"] == []


@pytest.mark.asyncio
async def test_dry_run_never_reads_the_plan(monkeypatch):
    monkeypatch.delenv(pilot.ENABLE, raising=False)
    loader = AsyncMock()
    assert await pilot.run_once(
        FakeJournal(),
        account="account",
        confirm=True,
        level_plan_id=77,
        plan_loader=loader,
    ) == {"state": "dry_run"}
    loader.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_unresolved_plan_buy_is_never_reposted(live_env):
    """An ambiguous plan buy stays reserved; a later plan never re-sends it."""
    journal = await _journal()
    await pilot.run_once(
        journal,
        account="account",
        confirm=True,
        level_plan_id=77,
        plan_loader=_loader(_plan()),
    )
    # The ambiguous buy stays reserved and is never re-posted under any plan.
    again = await pilot.run_once(
        journal,
        account="account",
        confirm=True,
        level_plan_id=77,
        plan_loader=_loader(_plan(symbol="KRW-BTC")),
    )
    assert again["kind"] == "uncertain"
    assert len(live_env["sent"]) == 1


def test_cli_plan_id_only_for_run_once():
    assert cli.parse_args(["run-once", "--level-plan-id", "9"]).level_plan_id == 9
    assert cli.parse_args(["run-once"]).level_plan_id is None
    with pytest.raises(SystemExit):
        cli.parse_args(["status", "--level-plan-id", "9"])


def test_cli_dry_run_reports_the_pick(monkeypatch, capsys):
    import json

    from app.services.pilot_safety.level_plan_pick import check_plan

    monkeypatch.delenv(pilot.ENABLE, raising=False)

    async def pick(plan_id):
        return check_plan(
            _plan(),
            market="upbit",
            pilot_symbols=pilot.MARKETS,
            now=NOW,
            requested_id=plan_id,
        )

    monkeypatch.setattr(cli, "pick_level_plan", pick)
    assert cli.main(["run-once", "--level-plan-id", "77"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["state"] == "dry_run"
    assert out["market"] == "KRW-ETH"
    assert out["buy_limit_price"] == "4500000"
    assert out["level_plan"]["level_plan_id"] == 77


@pytest.mark.parametrize(
    ("ask", "bid", "overrides", "state"),
    [
        (4200000, 4199000, {}, "plan_invalidated"),
        (
            4101000,
            4100000,
            {"invalidation_price": Decimal("4000000")},
            ("plan_bid_at_or_below_stop"),
        ),
        (4500000, 4499000, {"stop_price": None}, "plan_levels_unknown"),
    ],
)
@pytest.mark.asyncio
async def test_broken_plan_levels_write_and_send_nothing(
    live_env, ask, bid, overrides, state
):
    live_env["book"]["orderbook_units"][0].update(ask_price=ask, bid_price=bid)
    journal = await _journal()
    before = list(await journal.events())
    result = await pilot.run_once(
        journal,
        account="account",
        confirm=True,
        level_plan_id=77,
        plan_loader=_loader(_plan(**overrides)),
    )
    assert result["state"] == state
    assert await journal.events() == before
    assert live_env["sent"] == []


@pytest.mark.asyncio
async def test_refused_plan_still_manages_an_unresolved_claim(live_env):
    """A refused plan blocks only a new entry; recovery of a sent order still runs."""
    journal = await _journal()
    await journal.append(
        "claim",
        at=NOW,
        key="p1-open",
        signal_id="signal",
        account_ref="account",
        market="KRW-ETH",
        side="buy",
        price="4500000",
        quantity="0.04",
    )
    await journal.append("send_entered", at=NOW, key="p1-open", signal_id="signal")
    result = await pilot.run_once(
        journal,
        account="account",
        confirm=True,
        level_plan_id=77,
        plan_loader=_loader(_plan(valid_until=NOW - timedelta(seconds=1))),
    )
    assert result["kind"] == "uncertain"
    live_env["lookup"].assert_awaited_once_with("p1-open")
    assert live_env["sent"] == []


@pytest.mark.asyncio
async def test_unreadable_plan_blocks_entry_but_still_manages_claims(live_env):
    journal = await _journal()

    async def broken(plan_id):
        raise TimeoutError

    assert await pilot.run_once(
        journal, account="account", confirm=True, level_plan_id=77, plan_loader=broken
    ) == {"state": "level_plan_refused", "reason": "plan_unreadable"}
    await journal.append(
        "claim",
        at=NOW,
        key="p1-open",
        signal_id="signal",
        account_ref="account",
        market="KRW-ETH",
        side="buy",
        price="4500000",
        quantity="0.04",
    )
    await journal.append("send_entered", at=NOW, key="p1-open", signal_id="signal")
    result = await pilot.run_once(
        journal, account="account", confirm=True, level_plan_id=77, plan_loader=broken
    )
    assert result["kind"] == "uncertain"
    live_env["lookup"].assert_awaited_once_with("p1-open")
    assert live_env["sent"] == []


@pytest.mark.asyncio
async def test_plan_expiring_before_the_claim_writes_and_sends_nothing(
    live_env, monkeypatch
):
    clock = iter([NOW, NOW + timedelta(seconds=2)])
    last = [NOW]

    def tick():
        last[0] = next(clock, last[0])
        return last[0]

    monkeypatch.setattr(pilot, "now", tick)
    journal = await _journal()
    before = list(await journal.events())
    result = await pilot.run_once(
        journal,
        account="account",
        confirm=True,
        level_plan_id=77,
        plan_loader=_loader(_plan(valid_until=NOW + timedelta(seconds=1))),
    )
    assert result == {"state": "level_plan_refused", "reason": "plan_expired"}
    assert await journal.events() == before
    assert live_env["sent"] == []


@pytest.mark.asyncio
async def test_plan_expiring_during_the_preview_writes_no_claim(live_env, monkeypatch):
    from app.mcp_server.tooling import order_execution

    current = [NOW]
    monkeypatch.setattr(pilot, "now", lambda: current[0])
    sent = []

    async def place(**kwargs):
        if kwargs["dry_run"]:
            current[0] = NOW + timedelta(seconds=2)
            return {"approval_hash": "synthetic-approval"}
        await kwargs["pre_send_hook"]()
        sent.append(kwargs)
        return {"broker_status": "accepted"}

    monkeypatch.setattr(order_execution, "_place_order_impl", place)
    journal = await _journal()
    before = list(await journal.events())
    result = await pilot.run_once(
        journal,
        account="account",
        confirm=True,
        level_plan_id=77,
        plan_loader=_loader(_plan(valid_until=NOW + timedelta(seconds=1))),
    )
    assert result == {"state": "level_plan_refused", "reason": "plan_expired"}
    assert await journal.events() == before
    assert sent == []


@pytest.mark.asyncio
async def test_plan_expiring_while_the_send_marker_commits_never_sends(
    live_env, monkeypatch
):
    from app.mcp_server.tooling import order_execution

    current = [NOW]
    monkeypatch.setattr(pilot, "now", lambda: current[0])
    transport = []
    seen = []

    async def place(**kwargs):
        if kwargs["dry_run"]:
            return {"approval_hash": "synthetic-approval"}
        try:
            await kwargs["pre_send_hook"]()
        except Exception:
            # The terminal is already durable when the hook refuses.
            seen.append((await journal.events())[-1]["kind"])
            return {"success": False, "error": "pre_send_refused"}
        transport.append(kwargs)
        return {"broker_status": "accepted"}

    monkeypatch.setattr(order_execution, "_place_order_impl", place)
    journal = await _journal()
    original = journal.append

    async def append(kind, *, at, **fields):
        event = await original(kind, at=at, **fields)
        if kind == "send_entered":
            current[0] = NOW + timedelta(seconds=2)
        return event

    journal.append = append
    result = await pilot.run_once(
        journal,
        account="account",
        confirm=True,
        level_plan_id=77,
        plan_loader=_loader(_plan(valid_until=NOW + timedelta(seconds=1))),
    )
    assert transport == []
    assert (result["kind"], result["state"], result["reason"]) == (
        "terminal",
        pilot.ABORTED_AFTER_MARKER,
        "plan_expired",
    )
    kinds = [row["kind"] for row in await journal.events()]
    assert kinds[-3:] == ["claim", "send_entered", "terminal"]
    assert seen == ["terminal"]


@pytest.mark.asyncio
async def test_abort_terminal_survives_cancellation_in_order_cleanup(
    live_env, monkeypatch
):
    import asyncio

    from app.mcp_server.tooling import order_execution

    current = [NOW]
    monkeypatch.setattr(pilot, "now", lambda: current[0])
    transport = []

    async def place(**kwargs):
        if kwargs["dry_run"]:
            return {"approval_hash": "synthetic-approval"}
        try:
            await kwargs["pre_send_hook"]()
        except Exception:
            # The runner is cancelled during the order layer's cleanup.
            raise asyncio.CancelledError from None
        transport.append(kwargs)
        return {"broker_status": "accepted"}

    monkeypatch.setattr(order_execution, "_place_order_impl", place)
    journal = await _journal()
    original = journal.append

    async def append(kind, *, at, **fields):
        event = await original(kind, at=at, **fields)
        if kind == "send_entered":
            current[0] = NOW + timedelta(seconds=2)
        return event

    journal.append = append
    with pytest.raises(asyncio.CancelledError):
        await pilot.run_once(
            journal,
            account="account",
            confirm=True,
            level_plan_id=77,
            plan_loader=_loader(_plan(valid_until=NOW + timedelta(seconds=1))),
        )
    assert transport == []
    last = (await journal.events())[-1]
    assert (last["kind"], last["state"]) == ("terminal", pilot.ABORTED_AFTER_MARKER)


class _FakeSession:
    def __init__(self, events):
        self.events = events

    def begin(self):
        session = self

        class _Tx:
            async def __aenter__(self):
                return session

            async def __aexit__(self, *exc):
                return False

        return _Tx()

    async def execute(self, statement, params=None):
        if "INSERT INTO" in str(statement):
            import json

            self.events.append(json.loads(params["event"]))

    async def scalar(self, statement, params=None):
        return False

    async def scalars(self, statement, params=None):
        return [e for e in self.events if e.get("key") == params["key"]]


def _journal_with(events):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def sessions():
        yield _FakeSession(events)

    return Journal(sessions=sessions)


def _abort():
    return {
        "state": pilot.ABORTED_AFTER_MARKER,
        "quantity": "0",
        "reason": "plan_expired",
    }


@pytest.mark.asyncio
async def test_journal_accepts_the_abort_only_right_after_the_marker():
    from app.services.upbit_execution_pilot_journal import PilotTransitionRefused

    claim = {"kind": "claim", "key": "k"}
    marker = {"kind": "send_entered", "key": "k"}
    ok = _journal_with([claim, marker])
    event = await ok.append("terminal", at=NOW, key="k", **_abort())
    assert event["state"] == pilot.ABORTED_AFTER_MARKER

    for bound, fields in (
        ([claim], _abort()),
        ([claim, marker, {"kind": "submitted", "key": "k"}], _abort()),
        ([claim, marker], {**_abort(), "reason": "other"}),
        ([claim, marker], {**_abort(), "quantity": "0.1"}),
    ):
        with pytest.raises(
            PilotTransitionRefused, match="pilot_abort_not_after_marker"
        ):
            await _journal_with(list(bound)).append(
                "terminal", at=NOW, key="k", **fields
            )


@pytest.mark.asyncio
async def test_cancellation_during_the_abort_write_waits_for_it(live_env, monkeypatch):
    import asyncio

    from app.mcp_server.tooling import order_execution

    current = [NOW]
    monkeypatch.setattr(pilot, "now", lambda: current[0])
    transport = []

    async def place(**kwargs):
        if kwargs["dry_run"]:
            return {"approval_hash": "synthetic-approval"}
        await kwargs["pre_send_hook"]()
        transport.append(kwargs)
        return {"broker_status": "accepted"}

    monkeypatch.setattr(order_execution, "_place_order_impl", place)
    journal = await _journal()
    original = journal.append
    writing = asyncio.Event()
    release = asyncio.Event()

    async def append(kind, *, at, **fields):
        if kind == "terminal" and fields.get("state") == pilot.ABORTED_AFTER_MARKER:
            writing.set()
            await release.wait()
        event = await original(kind, at=at, **fields)
        if kind == "send_entered":
            current[0] = NOW + timedelta(seconds=2)
        return event

    journal.append = append
    run = asyncio.ensure_future(
        pilot.run_once(
            journal,
            account="account",
            confirm=True,
            level_plan_id=77,
            plan_loader=_loader(_plan(valid_until=NOW + timedelta(seconds=1))),
        )
    )
    await writing.wait()
    run.cancel()
    await asyncio.sleep(0)
    assert not run.done()  # still waiting for the terminal write to settle
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await run
    assert transport == []
    last = (await journal.events())[-1]
    assert (last["kind"], last["state"]) == ("terminal", pilot.ABORTED_AFTER_MARKER)


@pytest.mark.asyncio
async def test_one_failed_abort_write_is_retried_inside_the_hook(live_env, monkeypatch):
    from app.mcp_server.tooling import order_execution

    current = [NOW]
    monkeypatch.setattr(pilot, "now", lambda: current[0])
    seen = []

    async def place(**kwargs):
        if kwargs["dry_run"]:
            return {"approval_hash": "synthetic-approval"}
        try:
            await kwargs["pre_send_hook"]()
        except Exception:
            seen.append((await journal.events())[-1].get("state"))
            return {"success": False}
        return {"broker_status": "accepted"}

    monkeypatch.setattr(order_execution, "_place_order_impl", place)
    journal = await _journal()
    original = journal.append
    failures = [1]

    async def append(kind, *, at, **fields):
        if kind == "terminal" and failures:
            failures.pop()
            raise ConnectionError
        event = await original(kind, at=at, **fields)
        if kind == "send_entered":
            current[0] = NOW + timedelta(seconds=2)
        return event

    journal.append = append
    result = await pilot.run_once(
        journal,
        account="account",
        confirm=True,
        level_plan_id=77,
        plan_loader=_loader(_plan(valid_until=NOW + timedelta(seconds=1))),
    )
    assert seen == [pilot.ABORTED_AFTER_MARKER]
    assert result["state"] == pilot.ABORTED_AFTER_MARKER


@pytest.mark.asyncio
async def test_abort_write_that_committed_before_its_error_is_not_repeated(
    live_env, monkeypatch
):
    from app.mcp_server.tooling import order_execution

    current = [NOW]
    monkeypatch.setattr(pilot, "now", lambda: current[0])

    async def place(**kwargs):
        if kwargs["dry_run"]:
            return {"approval_hash": "synthetic-approval"}
        try:
            await kwargs["pre_send_hook"]()
        except Exception:
            return {"success": False}
        return {"broker_status": "accepted"}

    monkeypatch.setattr(order_execution, "_place_order_impl", place)
    journal = await _journal()
    original = journal.append
    terminals = []

    async def append(kind, *, at, **fields):
        event = await original(kind, at=at, **fields)
        if kind == "send_entered":
            current[0] = NOW + timedelta(seconds=2)
        if kind == "terminal":
            terminals.append(event)
            if len(terminals) == 1:
                raise ConnectionError  # committed, then the connection dropped
        return event

    journal.append = append
    result = await pilot.run_once(
        journal,
        account="account",
        confirm=True,
        level_plan_id=77,
        plan_loader=_loader(_plan(valid_until=NOW + timedelta(seconds=1))),
    )
    assert len(terminals) == 1
    assert result["state"] == pilot.ABORTED_AFTER_MARKER


@pytest.mark.asyncio
async def test_cancellation_during_read_back_still_finishes_the_retry(
    live_env, monkeypatch
):
    import asyncio

    from app.mcp_server.tooling import order_execution

    current = [NOW]
    monkeypatch.setattr(pilot, "now", lambda: current[0])

    async def place(**kwargs):
        if kwargs["dry_run"]:
            return {"approval_hash": "synthetic-approval"}
        await kwargs["pre_send_hook"]()
        return {"broker_status": "accepted"}

    monkeypatch.setattr(order_execution, "_place_order_impl", place)
    journal = await _journal()
    original_append, original_events = journal.append, journal.events
    failures = [1]
    reading = asyncio.Event()
    release = asyncio.Event()
    armed = [False]

    async def append(kind, *, at, **fields):
        if kind == "terminal" and failures:
            failures.pop()
            armed[0] = True
            raise ConnectionError  # failed before commit
        event = await original_append(kind, at=at, **fields)
        if kind == "send_entered":
            current[0] = NOW + timedelta(seconds=2)
        return event

    async def events():
        if armed[0]:
            armed[0] = False
            reading.set()
            await release.wait()
        return await original_events()

    journal.append, journal.events = append, events
    run = asyncio.ensure_future(
        pilot.run_once(
            journal,
            account="account",
            confirm=True,
            level_plan_id=77,
            plan_loader=_loader(_plan(valid_until=NOW + timedelta(seconds=1))),
        )
    )
    await reading.wait()
    run.cancel()
    await asyncio.sleep(0)
    assert not run.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await run
    last = (await original_events())[-1]
    assert (last["kind"], last["state"]) == ("terminal", pilot.ABORTED_AFTER_MARKER)


@pytest.mark.asyncio
async def test_blocked_abort_settlement_is_bounded_and_keeps_the_reservation(
    live_env, monkeypatch
):
    import asyncio

    from app.mcp_server.tooling import order_execution

    current = [NOW]
    monkeypatch.setattr(pilot, "now", lambda: current[0])
    monkeypatch.setattr(pilot, "ABORT_SETTLE_DEADLINE", timedelta(seconds=0.05))

    async def place(**kwargs):
        if kwargs["dry_run"]:
            return {"approval_hash": "synthetic-approval"}
        await kwargs["pre_send_hook"]()
        return {"broker_status": "accepted"}

    monkeypatch.setattr(order_execution, "_place_order_impl", place)
    journal = await _journal()
    original_append, original_events = journal.append, journal.events
    blocked = [False]

    async def append(kind, *, at, **fields):
        if kind == "terminal":
            blocked[0] = True
            raise ConnectionError
        event = await original_append(kind, at=at, **fields)
        if kind == "send_entered":
            current[0] = NOW + timedelta(seconds=2)
        return event

    async def events():
        if blocked[0]:
            await asyncio.Event().wait()  # read-back blocked indefinitely
        return await original_events()

    journal.append, journal.events = append, events
    run = asyncio.ensure_future(
        pilot.run_once(
            journal,
            account="account",
            confirm=True,
            level_plan_id=77,
            plan_loader=_loader(_plan(valid_until=NOW + timedelta(seconds=1))),
        )
    )
    await asyncio.sleep(0.01)
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(run, 2)
    kinds = [row["kind"] for row in await original_events()]
    assert kinds[-2:] == ["claim", "send_entered"]  # reserved, never sent


@pytest.mark.asyncio
async def test_unproven_abort_settlement_appends_nothing_more(live_env, monkeypatch):
    """Settlement that times out returns unproven; no further append is tried."""
    import asyncio

    from app.mcp_server.tooling import order_execution

    current = [NOW]
    monkeypatch.setattr(pilot, "now", lambda: current[0])
    monkeypatch.setattr(pilot, "ABORT_SETTLE_DEADLINE", timedelta(seconds=0.05))

    async def place(**kwargs):
        if kwargs["dry_run"]:
            return {"approval_hash": "synthetic-approval"}
        try:
            await kwargs["pre_send_hook"]()
        except Exception:
            return {"success": False}
        return {"broker_status": "accepted"}

    monkeypatch.setattr(order_execution, "_place_order_impl", place)
    journal = await _journal()
    original_append, original_events = journal.append, journal.events
    blocked = [False]
    terminal_attempts = []

    async def append(kind, *, at, **fields):
        if kind == "terminal":
            terminal_attempts.append(fields)
            blocked[0] = True
            raise ConnectionError
        event = await original_append(kind, at=at, **fields)
        if kind == "send_entered":
            current[0] = NOW + timedelta(seconds=2)
        return event

    async def events():
        if blocked[0]:
            await asyncio.Event().wait()  # read-back blocked indefinitely
        return await original_events()

    journal.append, journal.events = append, events
    result = await asyncio.wait_for(
        pilot.run_once(
            journal,
            account="account",
            confirm=True,
            level_plan_id=77,
            plan_loader=_loader(_plan(valid_until=NOW + timedelta(seconds=1))),
        ),
        2,
    )
    assert result["state"] == "abort_terminal_unproven"
    assert result["reason"] == "plan_expired"
    assert len(terminal_attempts) == 1  # no append after the deadline
    kinds = [row["kind"] for row in await original_events()]
    assert kinds[-2:] == ["claim", "send_entered"]  # reserved, never sent


@pytest.mark.asyncio
async def test_plan_expiring_during_the_read_is_refused(live_env, monkeypatch):
    current = [NOW]
    monkeypatch.setattr(pilot, "now", lambda: current[0])

    async def load(plan_id):
        current[0] = NOW + timedelta(seconds=2)  # the SELECT took two seconds
        return _plan(valid_until=NOW + timedelta(seconds=1))

    with pytest.raises(pilot.LevelPlanRefused) as refused:
        await pilot.pick_level_plan(77, loader=load)
    assert refused.value.reason == "plan_expired"


@pytest.mark.asyncio
async def test_a_hung_plan_read_blocks_entry_only(live_env, monkeypatch):
    import asyncio

    monkeypatch.setattr(pilot, "PLAN_READ_DEADLINE", timedelta(seconds=0.05))

    async def hang(plan_id):
        await asyncio.Event().wait()

    journal = await _journal()
    before = list(await journal.events())
    result = await asyncio.wait_for(
        pilot.run_once(
            journal,
            account="account",
            confirm=True,
            level_plan_id=77,
            plan_loader=hang,
        ),
        2,
    )
    assert result == {"state": "level_plan_refused", "reason": "plan_unreadable"}
    assert await journal.events() == before
    assert live_env["sent"] == []


@pytest.mark.asyncio
async def test_plan_expiring_before_a_preview_refusal_writes_nothing(
    live_env, monkeypatch
):
    from app.mcp_server.tooling import order_execution

    current = [NOW]
    monkeypatch.setattr(pilot, "now", lambda: current[0])

    async def place(**kwargs):
        current[0] = NOW + timedelta(seconds=2)
        return {"success": False, "error": "preview refused"}

    monkeypatch.setattr(order_execution, "_place_order_impl", place)
    journal = await _journal()
    before = list(await journal.events())
    result = await pilot.run_once(
        journal,
        account="account",
        confirm=True,
        level_plan_id=77,
        plan_loader=_loader(_plan(valid_until=NOW + timedelta(seconds=1))),
    )
    assert result == {"state": "level_plan_refused", "reason": "plan_expired"}
    assert await journal.events() == before


def test_cli_dry_run_reports_an_unreadable_plan(monkeypatch, capsys):
    import asyncio

    async def broken(level_plan_id):
        raise ConnectionError("db down: secret-host")

    monkeypatch.setattr(cli, "pick_level_plan", broken)
    result = asyncio.run(cli._dry_run(77))
    assert result == {"state": "level_plan_refused", "reason": "plan_unreadable"}
